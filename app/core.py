"""解析与下载核心（与界面无关，通过回调汇报状态）。"""
import base64
import collections
import copy
import glob
import html
import os
import re
import shutil
import sys
import threading
import time
import types
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field


from . import bilibili, clip, collection, core_update, danmaku, explain, fastdl, fragfix, login_check, runtime_update, secure_store
from .config import DATA, FILENAME_TEMPLATES, ROOT, ffmpeg_dir

# yt-dlp 首次导入较慢（冷启动可达数秒），延迟到第一次使用或后台预加载时再导入，让窗口先显示出来
_yt = None
_yt_lock = threading.Lock()
startup_log = []        # 界面还没接上日志时产生的消息：[(级别, 文字)]，界面启动后取走


def yt():
    global _yt
    if _yt is None:
        with _yt_lock:
            if _yt is None:
                # 在线更新过的内核：导入前先核对文件（坏了就自动回到内置版本）
                core_update.verify_override(lambda level, msg: startup_log.append((level, msg)))
                import yt_dlp
                from yt_dlp.utils import DownloadCancelled, DownloadError

                from . import extractors
                _yt = types.SimpleNamespace(YoutubeDL=yt_dlp.YoutubeDL, DownloadCancelled=DownloadCancelled,
                                            DownloadError=DownloadError, extractors=extractors)
    return _yt


def preload():
    yt()

# ---------------------------------------------------------------- 链接提取

_URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", re.I)
# 链接，或者单独复制的 B站 BV 号（「BV1xx411c7mD」，不带网址）：BV 号补成视频链接。
# 现在的 BV 号都是 BV1 开头、一共 12 位；前后不能紧挨着字母数字（免得把长串里的一截认成 BV 号），区分大小写
_LINK_RE = re.compile(_URL_RE.pattern + r'|(?<![A-Za-z0-9])(?-i:(BV1[0-9A-Za-z]{9}))(?![A-Za-z0-9])', re.I)


def extract_urls(text):
    """从分享文本中提取所有链接（去重、保持顺序）。单独的 B站 BV 号也算，补成视频链接。"""
    urls, seen = [], set()
    for m in _LINK_RE.finditer(text or ''):
        if m.group(1):                                  # BV 号：同一个视频的完整链接已经在前面出现过就不重复
            bv = m.group(1)
            if any(bv in x for x in urls):
                continue
            u = f'https://www.bilibili.com/video/{bv}'
            if u not in seen:
                seen.add(u)
                urls.append(u)
            continue
        u = m.group(0)
        # 去掉结尾粘上的标点；括号只去不配对的那个（「…/movie_(cut)」是完整链接，「(见 https://a.com/x)」才要去）
        while u and u[-1] in '.,;:!?\'")]}':
            close = u[-1]
            pair = {')': '(', ']': '[', '}': '{'}.get(close)
            if pair and u.count(pair) >= u.count(close):
                break
            u = u[:-1]
        if len(u) > 10 and u not in seen:
            seen.add(u)
            urls.append(u)
    return urls


# 迅雷 / 快车 / QQ 旋风的专用链接：里面用 base64 包着真正的地址（可能是网址，也可能是磁力）
_WRAPPED_RE = re.compile(r'\b(thunder|flashget|qqdl)://([A-Za-z0-9+/=_%-]+)(?:&[^\s]*)?', re.I)
_BTIH = r'[0-9a-fA-F]{40}|[A-Za-z2-7]{32}'
# 只复制了特征码（一行里只有它，前面可以有「磁力：」「hash:」这样的说明）：40 位十六进制，或者 32 位 base32
_BARE_HASH_RE = re.compile(r'^[ \t]*(?:[^\s:：/]{0,12}[ \t]*[:：]?[ \t]*)?(?<![0-9A-Za-z])(' + _BTIH + r')[ \t]*$', re.M)
_MAGNET_HEAD_RE = re.compile(r'magnet[ \t]*[:：][ \t]*[?？][ \t]*', re.I)
_URN_RE = re.compile(r'(?<![=A-Za-z0-9&?])(?:xt=)?urn:(btih|btmh):([0-9A-Za-z]+)', re.I)


def _unwrap(kind, body):
    """thunder://… 里面真正的地址，解不出来返回空的"""
    body = urllib.parse.unquote(body).replace('-', '+').replace('_', '/').rstrip('=')
    try:
        raw = base64.b64decode(body + '=' * (-len(body) % 4))
    except ValueError:
        return ''
    for enc in ('utf-8', 'gb18030'):            # 迅雷里有的是 GBK 编码的中文文件名
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        return ''
    if kind == 'thunder':
        text = text[2:-2] if text.startswith('AA') and text.endswith('ZZ') else ''
    elif kind == 'flashget':
        text = text.replace('[FLASHGET]', '')
    text = text.strip()
    if re.match(r'https?://', text, re.I):
        return urllib.parse.quote(text, safe="%/:?#[]@!$&'()*+,;=~")      # 里面的中文、空格要编码才是完整的一个网址
    return text if re.match(r'(?:magnet:|ed2k:|ftp://)', text, re.I) else ''


def unwrap_links(text, bare=True):
    """解析之前先把各种写法的链接还原成普通的：迅雷 / 快车 / 旋风链接解开；磁力的冒号问号被输入法换成了全角；
    只有「urn:btih:…」或者只有特征码的，补成完整的磁力链接。别的文字原样不动。
    bare=False：不认只有特征码的（自动看剪贴板时用：程序员复制的 git 提交号也是 40 位，不能一复制就弹提示）。"""
    text = _WRAPPED_RE.sub(lambda m: f' {_unwrap(m.group(1).lower(), m.group(2))} ' if _unwrap(m.group(1).lower(), m.group(2))
                           else m.group(0), text or '')
    text = _MAGNET_HEAD_RE.sub('magnet:?', text)
    text = _URN_RE.sub(lambda m: f' magnet:?xt=urn:{m.group(1).lower()}:{m.group(2)} ', text)

    def full(m):
        h = m.group(1)
        # 32 位的还要像 base32：没有数字的多半是普通英文
        return m.group(0) if len(h) == 32 and not re.search('[2-7]', h) else f'magnet:?xt=urn:btih:{h}'
    return _BARE_HASH_RE.sub(full, text) if bare else text


def no_link_reason(text):
    """没找到能解析的链接时给用户看的话：电驴、FTP 链接是认得出但下不了，说清楚。"""
    text = unwrap_links(text)
    if re.search(r'\bed2k://', text, re.I):
        return '电驴（ed2k）链接这里下不了，这种网络现在也几乎没人用了。可以用迅雷、PikPak 这类有离线下载的试试'
    if re.search(r'\bftp://', text, re.I):
        return 'FTP 链接这里下不了，可以用迅雷或浏览器试试'
    return ''


PLATFORM_NAMES = {
    'Youtube': 'YouTube', 'YoutubeTab': 'YouTube', 'BiliBili': 'B站', 'BilibiliBangumi': 'B站番剧',
    'BiliBiliPlayer': 'B站', 'BilibiliSpaceVideo': 'B站', 'Twitter': 'X', 'TwitterBroadcast': 'X',
    'TikTok': 'TikTok', 'TikTokPhoto': 'TikTok', 'DouyinShare': '抖音', 'DouyinMix': '抖音', 'Douyin': '抖音', 'KuaishouShare': '快手',
    'XiaoHongShuNote': '小红书', 'WeixinChannels': '视频号',
    'Instagram': 'Instagram', 'Weibo': '微博', 'WeiboVideo': '微博', 'XiaoHongShu': '小红书',
    'Vimeo': 'Vimeo', 'Facebook': 'Facebook', 'Reddit': 'Reddit', 'Twitch': 'Twitch',
    'BiliLive': 'B站', 'HuyaLive': '虎牙', 'DouyuTV': '斗鱼', 'TwitchStream': 'Twitch', 'TwitchVod': 'Twitch', 'TwitchClips': 'Twitch',
    'Ixigua': '西瓜视频', 'Youku': '优酷', 'IqiyiIE': '爱奇艺', 'Generic': '网页', 'HTML5MediaEmbed': '网页',
}


def platform_name(info):
    key = info.get('extractor_key') or info.get('ie_key') or ''
    return PLATFORM_NAMES.get(key, key or '未知')


# ---------------------------------------------------------------- 错误提示

FORMAT_GONE = '所选清晰度已不可用，请重新解析'
FILE_LOCKED = '文件被别的程序占用（多半是杀毒软件在检查刚下好的文件，或者播放器开着它）：稍等一下再点重试'
NO_WRITE_ACCESS = '没有权限写入下载文件夹：换一个下载文件夹试试，或者看看文件是不是被设成了只读'

# YouTube 把当前的网络当成了机器人。后两种是真的限制了，马上再试没有用
YT_BLOCK = r'not a bot|rate-limited by YouTube|captcha challenge before playback'

_ERROR_HINTS = [
    (r'Unsupported URL', '暂不支持这个网站/链接'),
    (r'Requested format is not available', FORMAT_GONE),
    (r'(?:not|isn.t) (?:currently )?live|is offline', '现在没有在直播：等开播了再解析'),
    (r'live event will begin|Premieres? (?:in|will)|will begin (?:in|shortly)', '还没有开始播（预告）：等开播 / 首播以后再解析'),
    (r'live (?:event has ended|stream recording is not available)', '直播已经结束了，没有能下载的回放（有的要等网站处理一阵才出来）'),
    # 放在「网络连接失败」前面：yt-dlp 把改名失败包成「Unable to download video: [WinError 32] …」，会被当成网络问题
    (r'WinError 32|being used by another process|另一个程序正在使用此文件', FILE_LOCKED),
    (r'\[WinError 5\]|\[Errno 13\]', NO_WRITE_ACCESS),
    (YT_BLOCK,
     'YouTube 暂时拦截了当前网络（多半是代理 / VPN 节点被风控）：换一个节点后重试；'
     '经常出现的话，在 设置 → 网络与登录 里登录 YouTube'),
    (r'Log ?in|login|logged|sign in|cookies|authentication|premium member|会员',
     '该内容需要登录：在 设置 → 网络与登录 里登录这个网站'),
    (r'Private video', '视频为私密内容：需要用有权限的账号登录（设置 → 网络与登录）'),
    (r'geo.?restrict|not available in your (?:country|region)|in your country', '地区限制：请尝试更换代理节点'),
    (r'DRM', '这个视频加了密（DRM 版权保护），下不了'),
    (r'IP address is blocked', '网站不让当前的网络看这个视频：换一个代理 / VPN 节点再试（TikTok 用美国、日本、新加坡的，香港的不行）'),
    (r'Video unavailable|video is unavailable|has been removed|This video is not available|does not exist|已删除|不存在',
     '视频不可用（可能已删除、私密或地区限制）'),
    (r'bytes read, \d+ more expected|IncompleteRead',
     '服务器给的数据不完整（传到一半就断开），重试了多次还是这样：点重试会从断点接着下，一直这样就换一个清晰度'),
    (r'HTTP Error 403|Forbidden', '服务器拒绝访问 (403)：可以稍后重试，或在 设置 → 网络与登录 里登录这个网站'),
    (r'HTTP Error 404', '资源不存在 (404)'),
    (r'HTTP Error 429|Too Many Requests', '请求过于频繁 (429)，请稍后再试'),
    # 服务器回了话，只是不给看：不是网络问题（yt-dlp 的原话是「Unable to download …: HTTP Error 401」，以前被下面那条当成「网络连接失败」）
    (r'HTTP Error 401|\bUnauthorized\b', '该内容需要登录：在 设置 → 网络与登录 里登录这个网站'),
    (r'HTTP Error 412', '请求太频繁，被网站拦下了 (412)：等几分钟再重试'),
    (r'HTTP Error 5\d\d', '网站的服务器出错了：过一会儿再重试'),
    (r'HTTP Error 4\d\d', '网站不让访问：过一会儿再重试'),
    (r'timed out|Timeout|Connection|getaddrinfo|Network|SSL|EOF occurred|ProxyError|Unable to download',
     'NETWORK_FAIL'),
    (r'ffmpeg|ffprobe', 'ffmpeg 处理失败（请确认程序目录下的 ffmpeg 文件夹完整）'),
    (r'No space left|磁盘', '磁盘空间不足'),
]


NETWORK_FAIL = '网络连接失败：请检查网络或代理设置'
# 国内要开代理（VPN）才能连上的网站：连不上时直接这么说（以前只说「网络连接失败」，很多人不知道要开代理）
NEED_PROXY = ('网络连接失败：这个网站在国内要开代理（VPN）才能连上，请确认代理已打开、节点能用后重试'
              '（也可以在 设置 → 网络与登录 里填代理地址）')
_PROXY_HOST_RE = re.compile(
    r'(?:^|\.)(?:youtube\.com|youtu\.be|youtube-nocookie\.com|googlevideo\.com|google\.com|x\.com|twitter\.com|twimg\.com|'
    r'tiktok\.com|tiktokv\.com|instagram\.com|facebook\.com|fb\.watch|threads\.net|reddit\.com|redd\.it|'
    r'vimeo\.com|twitch\.tv|dailymotion\.com|soundcloud\.com|pixiv\.net|nicovideo\.jp|bilibili\.tv|'
    r't\.me|telegram\.org|telegram\.me|mega\.nz|mega\.io|mypikpak\.com|bsky\.app|tumblr\.com|pinterest\.com)$', re.I)
# X（推特）：「可能含有敏感内容」的推文没登录拿不到视频，yt-dlp 只说找不到视频 / 要登录（反馈里 3 人 7 条）
X_SENSITIVE = ('这条推文的视频要登录 X 才能看（多半是要点「显示敏感内容」的推文）：在 设置 → 网络与登录 里登录 X，'
               '并在 X 的「设置 → 隐私和安全 → 你看到的内容」里打开「显示可能含有敏感内容的媒体」，再重试')
_X_HOST_RE = re.compile(r'(?:^|\.)(?:x\.com|twitter\.com)$', re.I)
_X_HIDDEN_RE = re.compile(r'NSFW|sensitive|No video could be found|Video #\d+ is unavailable|requires authentication|'
                          r'age.?restrict|Log ?in|login', re.I)
HINTS = {h for _, h in _ERROR_HINTS} | {NETWORK_FAIL, NEED_PROXY, X_SENSITIVE}        # 按报错的字猜出来的提示（不是提取器自己说的）


def _url_host(url):
    try:
        return (urllib.parse.urlsplit(url or '').hostname or '').lower()
    except ValueError:
        return ''


YUANBAO_PAGE = '腾讯元宝网页'      # 视频号要先登录一次元宝（报错来自 extractors.WeixinChannelsIE）
_LOGIN_RE = re.compile(r"Log ?in|login|logged|sign in|cookies|authentication|premium member|会员|not a bot|"
                       r"confirm you.re not a bot|Private video|age.?restrict|members.only|HTTP Error 401|" + YUANBAO_PAGE, re.I)


def needs_login(raw):
    """这个报错是不是「要登录才能看」一类（卡片上给「去登录」按钮用）"""
    return bool(raw) and bool(_LOGIN_RE.search(raw))


def site_cookies_fresh(url, log=None, force=False):
    """解析 / 下载之前：这个网站是用内置浏览器登录的话，Cookie 有一阵没读了就从浏览器再读一次（见 site_login.py）。
    返回是否重新读了。只有 Windows 电脑版有内置浏览器。"""
    if os.name != 'nt':
        return False
    try:
        from . import site_login
        return site_login.ensure_fresh(url, force)
    except Exception as e:  # noqa: BLE001 - 刷新失败就用上次保存的
        if log:
            log('warning', f'从内置浏览器刷新登录信息失败：{e}')
        return False


def site_logged_in(url):
    if os.name != 'nt':
        return False
    try:
        from . import site_login
        site = site_login.for_url(url)
        return bool(site and site_login.logged_in(site.key))
    except Exception:  # noqa: BLE001
        return False


def login_saved(key):
    """保存过这个网站（主域名）的登录信息没有：浏览器 / App 里登录的、导入的、B站扫码的。只看有没有，不管还有没有效"""
    if key == 'bilibili.com':
        return bool(bilibili.load_cookies())
    names = cookie_file_names()
    return key in names or SITE_PREFIX + key in names


def friendly_error(exc, url=None):
    """把报错换成用户看得懂的话，返回 (提示, 原始报错)。给了链接时按网站补充说明（要代理的网站、X 敏感内容）。"""
    msg = re.sub(r'\x1b\[[0-9;]*m', '', str(exc)).strip()
    msg = re.sub(r'^ERROR:\s*', '', msg)
    raw = msg
    # 自定义提取器抛出的中文提示直接使用（「[DouyinShare] 编号: 中文提示」）。方括号里必须是提取器名：
    # 中文 Windows 的网络报错里有「[WinError 10061] 由于目标计算机积极拒绝，无法连接。」，不能当成提示原样显示
    m = re.search(r'\[[A-Za-z][\w:.-]*\]\s*(?:[A-Za-z0-9_-]+:)?\s*([^\x00-\x7f].*)$', msg)
    if m and re.search(r'[一-鿿]', m.group(1)):
        return m.group(1).split('; please report')[0].strip(), raw
    for text in (fragfix.TOO_MANY, fragfix.CHANGED, fastdl.PAGE_TEXT):
        if text in msg:
            return text, raw
    host = _url_host(url)
    if host and _X_HOST_RE.search(host) and _X_HIDDEN_RE.search(msg) and not re.search(r'timed out|getaddrinfo|ProxyError', msg):
        return X_SENSITIVE, raw
    for pattern, hint in _ERROR_HINTS:
        if re.search(pattern, msg, re.I):
            if hint == 'NETWORK_FAIL':
                hint = NEED_PROXY if host and _PROXY_HOST_RE.search(host) else NETWORK_FAIL
            return hint, raw
    return (msg[:120] + '…' if len(msg) > 120 else msg) or '未知错误', raw


def worth_retry(msg, raw):
    """解析失败：多半再试一次就好了（偶发的超时、断连，服务器一时出错）"""
    return msg.startswith('网络连接失败') or bool(re.search(r'HTTP Error 5\d\d', raw or ''))


def retry_reason(text):
    """正在重试时给用户看的原因（卡片上「服务器没响应，正在重试（3/10）」）"""
    m = re.search(r'HTTP Error (\d{3})', text or '')
    if m:
        return {'429': '请求太频繁'}.get(m.group(1), f'服务器出错（{m.group(1)}）' if m.group(1) >= '500' else f'服务器拒绝（{m.group(1)}）')
    if re.search(r'more expected|IncompleteRead', text or ''):
        return '传到一半断开'
    if re.search(r'Read timed out|read operation timed out|Operation timed out', text or '', re.I):
        return '服务器没响应'
    return '连接断开'


OUTDATED_TEXT = '网站可能改版了：更新解析内核后才能解析'
OUTDATED_LATEST_TEXT = '网站可能改版了，最新的解析内核也还解析不了，过几天再试'     # 手机卡片上最多 3 行


def parse_message(msg, raw):
    """解析失败时卡片上的话。解析时还没选清晰度，「所选清晰度已不可用」说不通：解析时报
    Requested format is not available，多半是内核过期、网站只给了几张预览图。报错像是内核过期、
    又没有更具体的中文提示（要登录、403、网络…）时，直接说要更新内核。"""
    if looks_outdated(raw) and (msg == FORMAT_GONE or not re.search(r'[一-鿿]', msg)):
        return OUTDATED_TEXT
    return msg


# ---------------------------------------------------------------- yt-dlp 参数

_ALREADY_RE = re.compile(r'\[download\] (.+) has already been downloaded')
_FRAG_FILE_RE = re.compile(r'\.part-Frag\d+ has already been downloaded')     # 接着下时已经下好、还没合并的分片
_RETRY_RE = re.compile(r'Retrying(?: fragments?(?: \d+)?)? \((\d+)/(\d+)\)')


class _Logger:
    def __init__(self, sink=None, prefix='', stream_ids=()):
        self.sink, self.prefix = sink, prefix
        self.on_retry = None            # (报错, 第几次, 一共几次)：yt-dlp 在重试一片 / 一条连接（下载卡片上显示「正在重试」）
        self.already_downloaded = False
        self.locked_formats = ''
        self.warnings = []              # 内核的警告（最多留几条）：解析失败时和原始报错一起写进日志
        # 分开下载再合并的视频，每一路先存成「标题.f编号.mp4」。暂停后继续时，已经下完的那一路 yt-dlp 也会说
        # 「has already been downloaded」：那不是整个视频本来就有，不能因此显示「已存在」
        ids = sorted({x for x in stream_ids if x}, key=len, reverse=True)
        self._stream_re = re.compile(r'\.f(?:%s)\.\w+$' % '|'.join(map(re.escape, ids))) if ids else None

    def _emit(self, level, msg):
        if 'has already been downloaded' in msg:
            if _FRAG_FILE_RE.search(msg):       # 不是「视频本来就有」；几千片的视频每片写一行，日志也没法看
                return
            m = _ALREADY_RE.search(msg)
            if not (m and self._stream_re and self._stream_re.search(m.group(1).strip())):
                self.already_downloaded = True
        if self.on_retry and 'Retrying' in msg:
            m = _RETRY_RE.search(msg)
            if m:
                self.on_retry(msg, int(m.group(1)), int(m.group(2)))
        m = re.search(r'Format\(s\) (.+?) are missing; you have to become a premium member', msg)
        if m:
            self.locked_formats = m.group(1)
        if self.sink:
            self.sink(level, f'{self.prefix}{msg}')

    def debug(self, msg):
        if not msg.startswith('[debug] '):
            self._emit('info', msg)

    def info(self, msg):
        self._emit('info', msg)

    def warning(self, msg):
        if len(self.warnings) < 12:
            self.warnings.append(msg)
        self._emit('warning', msg)

    def error(self, msg):
        self._emit('error', msg)


def _find_js_runtimes(verify=True):
    """电脑上能用的 JS 运行时（YouTube 的验证要用）。优先级：数据目录里按需下载的 Deno > 程序目录 > 系统 PATH。
    verify=False：只看有没有，不核对 deno.exe 的哈希（界面线程里显示状态用，核对要读 100 多 MB）。"""
    runtimes = {}
    deno = None
    if runtime_update.supported():
        deno = runtime_update.deno_path() if verify else (os.path.isfile(runtime_update.DENO) and runtime_update.DENO)
    if deno:
        runtimes['deno'] = {'path': deno}
    for name in ('deno', 'node', 'bun'):
        if name in runtimes:
            continue
        bundled = os.path.join(ROOT, 'runtime', f'{name}.exe')
        if os.path.isfile(bundled):
            runtimes[name] = {'path': bundled}
        elif shutil.which(name):
            runtimes[name] = {}
    return runtimes


def _js_runtimes():
    return _find_js_runtimes() or {'deno': {}}


_NEEDS_JS_RE = re.compile(r'https?://(?:[\w-]+\.)*(?:youtube\.com|youtu\.be|youtube-nocookie\.com)/', re.I)
JS_RUNTIME_TEXT = '正在准备 YouTube 组件（约 40MB，只需一次）'


def ensure_js_runtime(url, settings, status=None, log=None):
    """解析 YouTube 之前：电脑上没有任何 JS 运行时就先下载 Deno（只有第一次需要）。
    下载失败不拦着解析（只是可能少清晰度），原因写进日志。"""
    if not _NEEDS_JS_RE.match(url or '') or not runtime_update.supported() or _find_js_runtimes():
        return
    if status:
        status(JS_RUNTIME_TEXT)
    last = [0.0]

    def progress(p):
        now = time.monotonic()
        if status and (now - last[0] >= 0.3 or p >= 1):
            last[0] = now
            status(f'{JS_RUNTIME_TEXT} {p * 100:.0f}%')
    try:
        runtime_update.ensure(progress, (settings.proxy or '').strip())
    except Exception as e:  # noqa: BLE001
        if log:
            log('warning', f'YouTube 组件（Deno）下载失败：{e}。这次先不用它解析，YouTube 可能缺清晰度或失败；'
                           '可以检查网络 / 代理后重新解析')
    if status:
        status('')


# 这些报错多半是网站改版、解析内核跟不上了（YouTube 最常见）：更新内核通常就能好
_OUTDATED_RE = re.compile(
    r'nsig|n-sig|signature|Requested format is not available|Unable to extract|No video formats found|'
    r'Failed to (?:parse|extract)|please report this issue|challenge solving failed|player response', re.I)


def looks_outdated(raw):
    return bool(raw) and bool(_OUTDATED_RE.search(raw)) and not re.search(r'not a bot|Sign in to confirm', raw, re.I)


def _retry_sleep(n):
    """下载断了以后第 n+1 次重试前等几秒：1、2、4、8，之后每次 10 秒（10 次重试一共能撑一分钟左右）。
    以前不等、立刻连试 10 次：电脑刚从睡眠中醒来、Wi-Fi 还没连上时一两秒就试完了，任务直接变成「失败」。
    最多等 10 秒：等的时候点「暂停」要等这一下过去才生效。"""
    return min(10, 2 ** n)


# 下载完把「xxx.part」改成正式文件名、删掉临时文件时，Windows 上常被杀毒软件 / 搜索索引 / 资源管理器生成缩略图
# 短暂占着（WinError 32）。yt-dlp 默认只是立刻再试 3 次（中间不等），一下就失败了：改成等一会儿再试，一共十秒左右
_FILE_RETRY_WAIT = (0.3, 0.7, 1.5, 3, 5)


def _file_retry_sleep(n):
    return _FILE_RETRY_WAIT[min(n, len(_FILE_RETRY_WAIT) - 1)]


def base_options(settings, logger):
    opts = {
        'quiet': True,
        'no_warnings': False,
        'noprogress': True,
        'logger': logger,
        'color': {'stdout': 'no_color', 'stderr': 'no_color'},
        'noplaylist': True,
        'playlistend': 200,
        'socket_timeout': 20,
        'retries': 10,
        'fragment_retries': 10,
        'retry_sleep_functions': {'http': _retry_sleep, 'fragment': _retry_sleep},
        'extractor_retries': 2,
        'js_runtimes': _js_runtimes(),
        'windowsfilenames': True,
    }
    if os.name == 'nt':      # 手机上「没有权限」是真的没权限，等也没用
        opts['file_access_retries'] = len(_FILE_RETRY_WAIT)
        opts['retry_sleep_functions']['file_access'] = _file_retry_sleep
    ff = ffmpeg_dir()
    if ff:
        opts['ffmpeg_location'] = ff
        # yt-dlp 的片段下载只在 PATH 里找 ffmpeg（不认 ffmpeg_location），把自带的加到本进程 PATH 前面
        if ff not in os.environ.get('PATH', '').split(os.pathsep):
            os.environ['PATH'] = ff + os.pathsep + os.environ.get('PATH', '')
    if settings.proxy.strip():
        opts['proxy'] = settings.proxy.strip()
    if settings.cookie_mode == 'browser' and settings.cookie_browser:
        # 不把 cookiesfrombrowser 交给 yt-dlp：那样每创建一个 YoutubeDL（解析、下载、字幕、过期重试各一个）
        # 都要重新读一遍浏览器的 Cookie 数据库，又慢，浏览器开着时还常被锁。改成读一次缓存 10 分钟（new_ydl 里加进去）。
        opts[_BROWSER_KEY] = (settings.cookie_browser, logger)
    elif settings.cookie_mode == 'file' and settings.cookie_file and os.path.isfile(settings.cookie_file):
        opts['cookiefile'] = settings.cookie_file
    return opts


_BROWSER_KEY = '_vd_cookies_from_browser'
_browser_cookies = {}       # 浏览器名 -> (读取时间, Cookie 列表)
_browser_lock = threading.Lock()
BROWSER_COOKIE_TTL = 600


def browser_mode_cookies(name, logger=None):
    """「从浏览器读取」模式：读出这个浏览器的 Cookie，10 分钟内重复用同一份。读不出来返回空（1 分钟后再试）。"""
    with _browser_lock:
        cached = _browser_cookies.get(name)
        now = time.monotonic()
        if cached and now - cached[0] < (BROWSER_COOKIE_TTL if cached[1] else 60):
            return cached[1]
        try:
            from yt_dlp.cookies import extract_cookies_from_browser
            cookies = list(extract_cookies_from_browser(name, logger=logger))
        except Exception as e:  # noqa: BLE001
            cookies = []
            if logger:
                logger.warning(f'从浏览器 {name} 读取 cookies 失败：{e}（新版 Chrome / Edge 读不出来，建议在 设置 → 网络与登录 里用内置浏览器登录）')
        _browser_cookies[name] = (now, cookies)
        return cookies


COOKIE_DIR = os.path.join(DATA, 'cookies')
imported_plain = []     # 刚刚自动加密的明文 cookies 文件名（界面取走后提示用户一次）
_not_cookies = {}       # 路径 -> 修改时间：放在 cookies 文件夹里、但不是 cookies 的 .txt，不反复去读


def _encrypt_plain_cookies():
    """用户手动放进 cookies 文件夹的 .txt（浏览器扩展导出的）：加密存成同名 .bin，再删掉明文文件。
    登录信息在磁盘上不留明文（数据文件夹被别的程序读走、或发给别人排查问题时不会把账号交出去）。"""
    try:
        names = [n for n in os.listdir(COOKIE_DIR) if n.lower().endswith('.txt')]
    except OSError:
        return
    for name in names:
        path = os.path.join(COOKIE_DIR, name)
        if name.lower() == 'bilibili.txt':       # 很早的版本把 B站登录放在这里：交给 bilibili.py 处理
            bilibili.adopt_plain(path)
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if _not_cookies.get(path) == mtime:
            continue
        try:
            n = secure_store.import_plain_cookies(path, os.path.splitext(path)[0] + '.bin')
        except OSError:
            n = -1
        if n > 0:
            imported_plain.append(name)
        else:
            _not_cookies[path] = mtime


def folder_cookies():
    """cookies 文件夹里保存的网站登录信息（加密的 .bin：内置浏览器登录的、导入的 cookies.txt）和 B站扫码登录都自动生效。
    只解密到内存里。浏览器登录得到的（文件名就是网站域名）比手动导入的新，后加载、同名时以它为准。"""
    cookies = list(bilibili.load_cookies())     # B站扫码登录（保存在用户数据目录）
    _encrypt_plain_cookies()
    for name in cookie_file_names():
        cookies.extend(secure_store.load_cookies(os.path.join(COOKIE_DIR, name + '.bin')))
    return cookies


def cookie_file_names():
    """已保存登录信息的名字（不带扩展名）。手动导入的在前，内置浏览器登录的（site_ 开头）在后。"""
    try:
        names = [n[:-4] for n in os.listdir(COOKIE_DIR) if n.lower().endswith('.bin')]
    except OSError:
        return []
    return sorted(names, key=lambda n: (n.startswith(SITE_PREFIX), n.lower()))


SITE_PREFIX = 'site_'       # 内置浏览器登录的网站：cookies\site_youtube.com.bin


def adopt_stray_cookie_files(folder=DATA):
    """直接放在数据文件夹里（没放进 cookies 子文件夹）的 cookies.txt：挪进 cookies 文件夹，下次读取时会自动加密。
    只认文件开头写着「Netscape HTTP Cookie File」的，别的 .txt 不动。返回挪了哪些。"""
    moved = []
    try:
        names = [n for n in os.listdir(folder) if n.lower().endswith('.txt')]
    except OSError:
        return moved
    for name in names:
        path = os.path.join(folder, name)
        if name.lower() == 'bilibili.txt' or not os.path.isfile(path):
            continue
        try:
            with open(path, 'rb') as f:
                head = f.read(200)
        except OSError:
            continue
        if b'HTTP Cookie File' not in head:
            continue
        try:
            os.makedirs(COOKIE_DIR, exist_ok=True)
            os.replace(path, os.path.join(COOKIE_DIR, name))
            moved.append(name)
        except OSError:
            pass
    return moved


def ydl_opener(ydl):
    """给 fastdl 用的 urlopen(url, headers)：走 yt-dlp 的网络层（代理、Cookie 和解析时一致）。"""
    from yt_dlp.networking import Request

    def urlopen(url, headers):
        return ydl.urlopen(Request(url, headers=headers))
    return urlopen


def pick_fast_urls(info, format_ids, ydl, is_cancelled=None):
    """有多个候选地址的格式（目前是 B站）：并行测速，把最快的地址设为下载地址。返回选中的域名列表。"""
    from urllib.parse import urlparse

    fmts = {f.get('format_id'): f for f in info.get('formats') or []}
    chosen, known = [], {}
    for fid in format_ids:
        f = fmts.get(fid)
        cands = (f or {}).get('url_candidates') or []
        if len(cands) < 2:
            continue
        headers = {k: v for k, v in (f.get('http_headers') or info.get('http_headers') or {}).items()
                   if k.lower() != 'cookie'}
        try:
            ranked = fastdl.rank_urls(cands, headers, ydl_opener(ydl), is_cancelled=is_cancelled, known=known)
        except Exception:  # noqa: BLE001 - 测速失败就用原来的顺序
            continue
        f['url_candidates'] = ranked
        f['url'] = ranked[0]
        chosen.append(urlparse(ranked[0]).hostname)
    return chosen


page_fetch = None       # 用真的浏览器打开网页拿源码的函数（见 extractors.page_fetch），启动时由界面放进来


def new_ydl(opts, cookies=()):
    """cookies：只给这一次用的额外 Cookie（网页嗅探到的资源，带着浏览器里那个页面的 Cookie）。"""
    y = yt()
    y.extractors.page_fetch = page_fetch
    from_browser = opts.pop(_BROWSER_KEY, None)
    no_login = opts.pop(_NO_LOGIN_KEY, ())
    public_only = opts.pop('vd_public_only', False)
    if public_only:
        opts.pop('cookiefile', None)
    ydl = y.YoutubeDL(opts, auto_init=False)
    if public_only:
        from .download_service import public_director
        ydl._request_director = public_director(ydl)
    _patch_urlopen(ydl)
    y.extractors.register(ydl)
    if public_only:
        return ydl
    extra = (browser_mode_cookies(*from_browser) if from_browser else []) + folder_cookies() + list(cookies)
    if extra:
        jar = ydl.cookiejar
        for c in extra:
            jar.set_cookie(c)
    if no_login:
        for c in _site_cookies(ydl, no_login):
            ydl.cookiejar.clear(c.domain, c.path, c.name)
    return ydl


_old_tls = set()        # 只会老式加密的服务器（主机名）
_FRAG_TIMEOUTS = (10, 20, 30)


def _patch_urlopen(ydl):
    """1. 有的服务器（斗鱼直播、一些小网站的 CDN）只会老式加密：浏览器连得上，yt-dlp 默认不肯，报「Try using --legacy-server-connect」。
    碰到了就换兼容的方式再连一次，并记住它。只对这一个服务器这样，证书照样检查。
    2. 下载时（有 vd_frag 参数）连接卡死：第一次 10 秒没有数据就重来，同一片再卡住才多等。一律等 20 秒的话，
    分片的视频碰上不稳的网络，进度条窜一节、停 20 秒、再窜一节。"""
    from yt_dlp.networking import Request
    from yt_dlp.networking.exceptions import RequestError
    send = ydl.urlopen
    asked = collections.Counter()
    downloading = ydl.params.get('vd_frag') is not None

    def urlopen(req):
        req = Request(req) if isinstance(req, str) else req
        if not isinstance(req, Request):
            return send(req)
        if downloading and 'timeout' not in req.extensions:
            key = (req.url, req.headers.get('Range'))
            req.extensions['timeout'] = _FRAG_TIMEOUTS[min(asked[key], len(_FRAG_TIMEOUTS) - 1)]
            asked[key] += 1
        host = urllib.parse.urlsplit(req.url).hostname
        known = host in _old_tls
        if known:
            req.extensions['legacy_ssl'] = True
        try:
            return send(req)
        except RequestError as e:
            if known or 'legacy-server-connect' not in str(e):
                raise
        _old_tls.add(host)
        ydl.write_debug(f'{host} 只支持老式加密，换兼容的方式连')
        req.extensions['legacy_ssl'] = True
        return send(req)
    ydl.urlopen = urlopen


_NO_LOGIN_KEY = '_vd_no_login'          # 这一次不带哪些网站的登录信息（域名）
_YT_LOGIN = ('youtube.com', 'google.com')
_NO_PICTURE_RE = re.compile(r'Requested format is not available|Only images are available|No video formats found|'
                            r'page needs to be reloaded|player response', re.I)


def _site_cookies(ydl, domains):
    return [c for c in ydl.cookiejar if ('.' + c.domain.lstrip('.')).endswith(tuple('.' + d for d in domains))]


def _endless(ydl, info):
    """地址直接是 .flv 的（抖音这类直播间的网页里找到的就是这种）：服务器不说有多大的，是还在播的直播，不是文件"""
    from yt_dlp.networking import Request
    fs = info.get('formats') or []
    if info.get('is_live') or not info.get('direct') or len(fs) != 1 or fs[0].get('ext') != 'flv':
        return False
    try:
        with ydl.urlopen(Request(fs[0]['url'], headers={**(fs[0].get('http_headers') or {}), 'Range': 'bytes=0-1'})) as r:
            return r.status == 200 and not r.headers.get('Content-Length')
    except Exception as e:  # noqa: BLE001 - 问不到就当成普通文件
        ydl.write_debug(f'没问到这个 .flv 有多大：{e}')
        return False


def tidy_live(info, ydl=None):
    """正在直播的：yt-dlp 在标题后面加了现在的时间，开始录的时候还会再加一次（文件名里就有两个），这里先去掉。
    先录成 TS（随时断开都能放，MP4 没写完就打不开），录完再转成 MP4。"""
    if info.get('extractor_key') == 'HuyaLive' or ydl is not None and _endless(ydl, info):
        info['is_live'] = True          # 解析器没有标明（虎牙也是）：不按直播录的话会一直下、停了也存不下来
    if info.get('is_live'):
        info['title'] = info['vd_title'] = re.sub(r' \d{4}-\d\d-\d\d \d\d:\d\d$', '', info.get('title') or '')
        for f in info.get('formats') or []:
            if f.get('vcodec') != 'none' and f.get('ext') in ('flv', 'fmp4', 'mp4'):
                f['ext'] = 'ts'
    return info


def name_hls_audio(ydl, info):
    """HLS 把声音单独放时，yt-dlp 给的声音没写编码。有的网站放了好几条（普通的 AAC，加上杜比 AC-3、E-AC-3），选错了手机上合并不了。
    主播放列表里其实写着：每个清晰度配哪一组声音、那一组是什么编码（CODECS）。读出来补上（有写明编码的声音时不用多读这一次）"""
    from yt_dlp.networking import Request
    from yt_dlp.utils import parse_m3u8_attributes
    audios = [f for f in info.get('formats') or [] if _is_audio(f)]
    if not audios or any(f.get('acodec') for f in audios):
        return info
    for url in {f['manifest_url']: 0 for f in audios if f.get('manifest_url') and (f.get('protocol') or '').startswith('m3u8')}:
        try:
            with_headers = Request(url, headers=audios[0].get('http_headers') or {})
            resp = ydl.urlopen(with_headers)
            base, text = getattr(resp, 'url', None) or url, resp.read().decode('utf-8', 'ignore')
        except Exception as e:  # noqa: BLE001 - 读不到就算了：当成最常见的 AAC
            ydl.write_debug(f'没读到主播放列表：{e}')
            continue
        codec, where = {}, {}
        for line in text.splitlines():
            a = parse_m3u8_attributes(line.partition(':')[2]) if line.startswith(('#EXT-X-STREAM-INF:', '#EXT-X-MEDIA:')) else {}
            if line.startswith('#EXT-X-MEDIA:') and a.get('TYPE') == 'AUDIO' and a.get('URI'):
                where[urllib.parse.urljoin(base, a['URI'])] = a.get('GROUP-ID')
            elif a.get('AUDIO'):
                c = next((c.strip() for c in a.get('CODECS', '').split(',') if c.strip().lower().startswith(_AUDIO_CODECS)), None)
                if c:
                    codec.setdefault(a['AUDIO'], c)
        for f in audios:
            c = codec.get(where.get(f.get('url')))
            if c:
                f['acodec'] = c
    return info


_AUDIO_CODECS = ('mp4a', 'aac', 'opus', 'ac-3', 'ec-3', 'ac-4', 'flac', 'alac', 'mp3', 'vorbis')


def one_list(info):
    """播放列表里套着播放列表（YouTube 频道主页：视频、Shorts、直播各是一个）：拆成一层，选集窗口里一起列出来。
    网页里只有一个视频时，yt-dlp 也给标题加上「(1)」：去掉"""
    if info.get('extractor_key') == 'HTML5MediaEmbed' and (info.get('title') or '').endswith(' (1)'):
        info['title'] = info['title'][:-4]
    if info.get('_type') == 'playlist' and any((e or {}).get('_type') == 'playlist' for e in info.get('entries') or []):
        out = []
        for e in info['entries']:
            if (e or {}).get('_type') == 'playlist':
                out += one_list(e).get('entries') or []
            elif e:
                out.append(e)
        info['entries'] = out
    return info


# YouTube 说「Sign in to confirm you're not a bot」：同一个代理节点、同一个视频，这一次拦、下一次又不拦。2026-12-12 量过两轮，
# 每次有一到四成被拦，过几秒重来多半就过了。所以自动再试两次（隔几秒），不用用户自己点「重试」
_BOT_RE = re.compile(r'not a bot', re.I)
_BOT_WAIT = (2, 4)
# 30 秒里接连被拦 8 次、一次都没过：这个节点现在就是不行。后面的先不多试了：一次粘贴很多条时不用每条都白等，也少打扰 YouTube
_BOT_HOPELESS, _BOT_FORGET = 8, 30
_bot_blocks = [0, 0.0]          # 接连被拦了几次，最后一次的时间


def past_bot_check(run, again=None, log=None):
    """run() 被 YouTube 当成机器人拦下时自动再试（见上面）。
    again(给用户看的话)：等着再试的时候每半秒叫一次，返回 False 就不试了（卡片移除了、点了暂停）"""
    total = len(_BOT_WAIT) + 1
    for n, wait in enumerate((*_BOT_WAIT, None), 2):
        try:
            result = run()
            _bot_blocks[0] = 0
            return result
        except Exception as e:
            if not _BOT_RE.search(str(e)):
                raise
            now = time.monotonic()
            _bot_blocks[0] = _bot_blocks[0] + 1 if now - _bot_blocks[1] < _BOT_FORGET else 1
            _bot_blocks[1] = now
            if wait is None or _bot_blocks[0] >= _BOT_HOPELESS:
                raise
            if log:
                log('info', f'YouTube 把这次请求当成了机器人，{wait} 秒后自动再试（第 {n} 次，共 {total} 次）')
            while time.monotonic() < now + wait:
                if again and again(f'YouTube 拦了一下，自动再试（{n}/{total}）…') is False:
                    raise
                time.sleep(0.5)


def extract(opts, url, cookies=(), log=None, again=None):
    """解析一个链接，返回 sanitize_info 过的结果。again 见 past_bot_check"""
    return past_bot_check(lambda: _extract(opts, url, cookies, log), again, log)


def _extract(opts, url, cookies, log):
    """YouTube 登录以后只给网页那条路，要先算一道 JS 验证才有视频地址。验证算不出来时（YouTube 改版了、手机系统的 JS 引擎缺函数、
    电脑上的 Deno 没下载好）只剩封面图，报「Requested format is not available」。公开视频不登录也能看，
    走的是不用算验证的另一条路：所以这时不带登录信息再试一次。还不行（会员视频、年龄限制）就报原来的错。

    别的网站：保存的登录早就失效了，网站连公开的内容也不给看（X 说「Could not authenticate you」）。失败时问一下登录还认不认，
    不认就不带登录再试一次；还不行就报这一次的错：说的才是这个链接本身的问题。"""
    def run(o):
        with new_ydl(dict(o), cookies) as ydl:
            state['login'] = bool(_site_cookies(ydl, _YT_LOGIN))
            had = bool(login_check.login_cookies(login_check.key_of(url), ydl.cookiejar))
            # X 的个人主页、抖音首页……没有专门的解析器，通用的那个有时会在网页里随便抓到一个视频，看着像解析成功了。
            # 不去解析，直接说复制错了（explain.wrong_page）
            if explain.page_kind(url) and not any(ie.suitable(url) for key, ie in ydl._ies.items() if key != 'Generic'):
                raise yt().DownloadError(f'Unsupported URL: {url}')
            try:
                return one_list(tidy_live(name_hls_audio(ydl, ydl.sanitize_info(ydl.extract_info(url, download=False))), ydl))
            except Exception as e:
                if had and not friendly_error(e, url)[0].startswith('网络连接失败'):
                    state['dead'] = login_check.dead_login(url, ydl, had, str(e), log)
                raise

    state = {}
    try:
        return run(opts)
    except Exception as e:
        if state.get('login') and _NEEDS_JS_RE.match(url) and _NO_PICTURE_RE.search(str(e)):
            if log:
                log('warning', f'YouTube 带着登录信息解析不出视频（{str(e)[:160]}），不带登录再试一次')
            try:
                return run({**opts, _NO_LOGIN_KEY: _YT_LOGIN})
            except Exception:  # noqa: BLE001
                raise e from None
        if not state.get('dead'):
            raise
        if log:
            log('warning', f'保存的登录信息已经失效（{str(e)[:160]}），不带登录再试一次')
    return run({**opts, _NO_LOGIN_KEY: state['dead']})


# ---------------------------------------------------------------- 清晰度选项

@dataclass
class QualityOption:
    label: str             # 下拉框显示
    tag: str               # 写入文件名，如 1080p60
    format: str            # yt-dlp 格式选择器
    kind: str              # video / audio / image
    res: int = 0           # 短边像素，用于排序和「全部设为」
    size: int = 0          # 预估字节数
    streams: list = field(default_factory=list)   # [(format_id, 预估大小)]
    convert: str = ''      # 下载后转换成：mp3 / flac（音频）、gif（X 的动图）
    limit: int = 0         # 存成 GIF 时压到多少字节以内，0 = 不压


_STD_RES = (144, 240, 360, 480, 540, 576, 720, 1080, 1440, 2160, 4320)
_CODEC_FAMILY = (('avc', 'h264'), ('h264', 'h264'), ('hvc', 'h265'), ('hev', 'h265'), ('h265', 'h265'),
                 ('vp09', 'vp9'), ('vp9', 'vp9'), ('vp8', 'vp8'), ('av01', 'av1'), ('av1', 'av1'))
_CODEC_LABEL = {'h264': 'H.264', 'h265': 'H.265', 'vp9': 'VP9', 'vp8': 'VP8', 'av1': 'AV1'}
_CODEC_RANK = {
    'compat': {'h264': 0, None: 0, 'vp9': 1, 'vp8': 2, 'h265': 2, 'av1': 3},
    'quality': {'av1': 0, 'vp9': 1, 'h265': 1, 'h264': 2, None: 2, 'vp8': 3},
}
# 指定编码：这个清晰度有这种编码就选它，没有的按兼容优先的顺序选
_CODEC_RANK.update({fam: {**_CODEC_RANK['compat'], fam: -1} for fam in ('h264', 'h265', 'av1', 'vp9')})
CODEC_PREFS = ('best', *_CODEC_RANK)      # best 画质优先：不看编码，同一清晰度选码率最高的


def codec_family(vcodec):
    v = (vcodec or '').lower()
    for prefix, fam in _CODEC_FAMILY:
        if v.startswith(prefix):
            return fam
    return None


_HINT_VCODEC = {'H.265': 'hvc1', 'H.264': 'avc1', 'AV1': 'av01', 'VP9': 'vp09'}


def _apply_sniff_hint(info, extra):
    """网页嗅探时从播放列表 / 初始化段读到的编码和分辨率：yt-dlp 自己看不出来时（只有一个没写分辨率的格式）补上。"""
    formats = info.get('formats') or []
    if len(formats) != 1:
        return
    f = formats[0]
    if extra.get('height') and not (f.get('height') or f.get('width')):
        f['height'] = int(extra['height'])
    codec = _HINT_VCODEC.get(extra.get('codec') or '')
    if codec and f.get('vcodec') in (None, '', 'unknown'):
        f['vcodec'] = codec


def short_side(f):
    w, h = f.get('width'), f.get('height')
    s = min(w, h) if w and h else (h or w or 0)
    for std in _STD_RES:
        if abs(s - std) <= std * 0.015:
            return std
    return s


def fmt_size(n):
    if not n:
        return '未知'
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f'{n:.0f} {unit}' if unit in ('B', 'KB') else f'{n:.1f} {unit}'
        n /= 1024


def _size(f, duration=None):
    s = f.get('filesize') or f.get('filesize_approx')
    if not s and f.get('tbr') and duration:
        s = f['tbr'] * 1000 / 8 * duration
    if not s and duration and _is_audio(f) and not _special_audio(f):
        # HLS 里单独放的声音不写码率：按最常见的 128 kbps 估。不估的话选项里只算了画面（TED 标 30 MB，存下来 43 MB）
        s = 16000 * duration
    return int(s or 0)


def _is_video(f):
    if f.get('format_note') == 'storyboard' or f.get('ext') == 'mhtml' or f.get('protocol') == 'mhtml':
        return False
    vc = f.get('vcodec')
    if vc == 'none':
        return False
    return vc is not None or bool(f.get('height') or f.get('width')) or f.get('ext') in ('mp4', 'webm', 'flv', 'mkv', 'mov')


def _has_audio(f):
    return f.get('acodec') != 'none'


def _is_audio(f):
    """单独的一条声音。HLS 把声音单独放时（EXT-X-MEDIA:TYPE=AUDIO），播放列表里常常不写编码，yt-dlp 给的 acodec 是空的：
    也要算，不然视频和声音分开的网站下下来没有声音"""
    return f.get('vcodec') == 'none' and f.get('acodec') != 'none' and f.get('ext') not in ('mhtml', 'jpg', 'jpeg', 'png', 'webp')


def _special_audio(f):
    return (f.get('acodec') or '').lower().startswith(('flac', 'alac', 'ec-3', 'ac-3', 'eac3'))


def _audio_name(f, info=None):
    """音轨的编码名：AAC / Opus / FLAC 无损 / 杜比全景声 …"""
    a = (f.get('acodec') or '').lower()
    if a.startswith('flac'):
        return 'FLAC 无损'
    if a.startswith('alac'):
        return 'ALAC 无损'
    if a.startswith(('ec-3', 'eac3')):
        # B站的杜比音轨是杜比全景声（Dolby Atmos，E-AC-3 JOC）
        bili = ((info or {}).get('extractor_key') or '').startswith('BiliBili')
        return '杜比全景声' if bili or 'atmos' in (f.get('format_note') or '').lower() else '杜比数字+'
    if a.startswith('ac-3'):
        return '杜比数字'
    for prefix, name in (('mp4a', 'AAC'), ('aac', 'AAC'), ('opus', 'Opus'), ('vorbis', 'Vorbis'), ('mp3', 'MP3')):
        if a.startswith(prefix):
            return name
    return (f.get('ext') or '音频').upper() if a else '原始音轨'


def _rate(f):
    """码率 kbps（总码率，没有就用视频 / 音频码率）"""
    return f.get('tbr') or f.get('vbr') or f.get('abr') or 0


def fmt_rate(kbps):
    if not kbps:
        return ''
    return f'{kbps / 1000:.1f} Mbps' if kbps >= 1000 else f'{kbps:.0f} kbps'


def _proto_rank(f):
    p = f.get('protocol') or ''
    if p in ('https', 'http'):
        return 0
    if 'dash' in p:
        return 1
    if 'm3u8' in p:
        return 2
    return 3


def _fair_rate(f, duration=None):
    """同一清晰度的几种格式比码率用：列表里没写码率的按文件大小算；HLS / DASH 写的码率带着余量（HLS 的还含音频），
    同一个版本会比直链的高一点，打九折再比。不知道时是 0。"""
    rate = f.get('tbr') or f.get('vbr') or 0
    if not rate and duration and f.get('filesize'):
        rate = f['filesize'] * 8 / duration / 1000
    return rate * (0.9 if _proto_rank(f) else 1)


def pick_format(formats, codec_pref, duration=None):
    """同一个清晰度有几种格式时选哪个"""
    if codec_pref == 'best' and all(_fair_rate(f, duration) for f in formats):
        # 画质优先只看码率：不看编码，也不看协议（YouTube 的「高码率版」只有 HLS，先看协议会被普通版盖掉）
        return max(formats, key=lambda f: (_fair_rate(f, duration), -_proto_rank(f)))
    rank = {} if codec_pref == 'best' else _CODEC_RANK.get(codec_pref, _CODEC_RANK['compat'])
    return min(formats, key=lambda f: (rank.get(codec_family(f.get('vcodec')), 3), _proto_rank(f),
                                       -(f.get('tbr') or 0), -_size(f, duration)))


HDR_ONLY_MSG = '这个视频只有 HDR / 杜比视界版本：打开输入框下方的「HDR」开关（或 设置 → 下载 里的「显示 HDR / 杜比视界版本」）后可以下载'


def hdr_only(info):
    """视频只有 HDR 版本（没有普通 SDR 画面）"""
    vids = [f for f in info.get('formats') or [] if _is_video(f)]
    return bool(vids) and all((f.get('dynamic_range') or 'SDR').upper() != 'SDR' for f in vids)


def _res_name(res):
    return '8K' if res >= 4320 else '4K' if res >= 2160 else '2K' if res >= 1440 else f'{res}P'


GALLERY_TAG = '图文'


def is_gallery(info):
    """图文帖（见 extractors.gallery_info）"""
    return bool((info or {}).get('vd_gallery'))


def gallery_summary(info):
    """卡片 / 解析记录上的一句话：「17 张图片」「4 张图片 · 2 段实况」"""
    imgs = (info or {}).get('vd_gallery') or []
    lives = sum(1 for i in imgs if i.get('live'))
    return f'{len(imgs)} 张图片' + (f' · {lives} 段实况' if lives else '')


def short_summary(info, options, length=''):
    """卡片 / 解析记录上的一句话：「12:34 · 最高 1080P」「17 张图片」「GIF 动图」。length：时长文字"""
    if is_gallery(info):
        return gallery_summary(info)
    if (info or {}).get('vd_gif'):
        return 'GIF 动图'
    best = next((o.tag for o in options if o.kind == 'video'), '')
    if (info or {}).get('is_live'):
        length = '正在直播'
    return ' · '.join(x for x in (length, f'最高 {best}' if best else '') if x)


def gallery_options(info, codec_pref='compat', merge_audio=None, hdr=True):
    """图文帖的选项：有实况图时「图片 + 实况视频」排第一（帖子里的东西全要），再是「只要图片」；
    背景音乐是普通的音频格式，照常列在后面。"""
    imgs = info.get('vd_gallery') or []
    n = len(imgs)
    exts = [(i.get('ext') or 'jpg').upper() for i in imgs]
    ext = max(set(exts), key=exts.count) if exts else 'JPG'
    big = max(imgs, key=lambda i: (i.get('width') or 0) * (i.get('height') or 0)) if imgs else {}
    dim = f'{big["width"]}×{big["height"]}' if big.get('width') and big.get('height') else ''
    lives = sum(1 for i in imgs if i.get('live'))
    pics = f'全部 {n} 张图片' if n > 1 else '图片'
    opts = []
    if lives:
        opts.append(QualityOption(label=' · '.join(x for x in (f'{pics} + {lives} 段实况视频', ext) if x),
                                  tag=GALLERY_TAG, format='gallery+live', kind='gallery', streams=[('gallery', 0)]))
    opts.append(QualityOption(label=' · '.join(x for x in (pics + ('（不要实况视频）' if lives else ''), ext,
                                                          (f'最大 {dim}' if n > 1 else dim) if dim else '') if x),
                              tag=GALLERY_TAG, format='gallery', kind='gallery', streams=[('gallery', 0)]))
    rest = [f for f in info.get('formats') or [] if f.get('format_id') != 'gallery']
    if rest:
        more = build_options({**info, 'formats': rest, 'vd_gallery': None}, codec_pref, merge_audio, hdr)
        opts += [o for o in more if o.kind == 'audio']
    return opts


GIF_LIMIT = 1_000_000      # QQ、微信里太大的 GIF 别人看到的只是静图：默认压到 1 MB 以内


def gif_options(info):
    """X 的动图：X 在上传时就把 GIF 转成了 MP4（原来的 GIF 没有留），下载后再转回 GIF，想要 MP4 的也能直接存"""
    f = (info.get('formats') or [info])[0]
    fid, size, res = f.get('format_id') or 'best', _size(f, info.get('duration')), short_side(f)
    dim = f'{f["width"]}×{f["height"]}' if f.get('width') and f.get('height') else ''
    streams = [(fid, size)]
    return [
        QualityOption(label='GIF 动图 · 压到 1 MB 以内（QQ、微信里能动）', tag='GIF', format=fid, kind='image', res=res,
                      streams=streams, convert='gif', limit=GIF_LIMIT),
        QualityOption(label=' · '.join(x for x in ('GIF 动图', '原尺寸', dim) if x) + '（更清楚，文件大一些）', tag='GIF原尺寸',
                      format=fid, kind='image', res=res, streams=streams, convert='gif'),
        QualityOption(label=' · '.join(x for x in ('MP4 视频', dim, fmt_size(size) if size else '大小未知') if x), tag='动图',
                      format=fid, kind='video', res=res, size=size, streams=streams)]


def build_options(info, codec_pref='compat', merge_audio=None, hdr=True):
    """merge_audio：限制哪些音轨可以和视频合并（手机版：MP4 只能配 AAC）；所有音轨仍会列在「仅音频」里。
    hdr=False：不列 HDR / 杜比视界版本（设置里关掉「解析 HDR 版本」）。"""
    if info.get('vd_gallery'):
        return gallery_options(info, codec_pref, merge_audio, hdr)
    if info.get('vd_gif'):
        return gif_options(info)
    formats = info.get('formats') or ([info] if info.get('url') else [])
    duration = info.get('duration')

    images = [f for f in formats if f.get('vcodec') == 'none' and f.get('acodec') == 'none'
              and f.get('ext') in ('jpg', 'jpeg', 'png', 'webp')]
    if images:
        f = images[-1]
        return [QualityOption(label=f'图片 · {f["ext"].upper()}', tag='图片', format=f.get('format_id') or 'best',
                              kind='image', streams=[(f.get('format_id'), 0)])]

    audios = [f for f in formats if _is_audio(f)]
    # 无损 / 杜比音轨只作为单独的音频选项，合并视频时用兼容性好的 AAC/Opus
    special_audios = [f for f in audios if _special_audio(f)]
    merge_audios = [f for f in audios if not _special_audio(f)] or audios
    if merge_audio:
        merge_audios = [f for f in merge_audios if merge_audio(f)]

    def audio_key(f):
        is_aac = (f.get('acodec') or '').startswith('mp4a') or f.get('ext') == 'm4a'
        rate = f.get('abr') or f.get('tbr') or 0
        return (-(f.get('language_preference') or 0) if (f.get('language_preference') or 0) > -1 else 99,
                'drc' in (f.get('format_id') or ''),
                0 if (is_aac or codec_pref in ('quality', 'best')) else 1,
                -rate,
                0 if rate else -formats.index(f))           # 没写码率的（HLS 里单独放的声音）：yt-dlp 把好的排在后面
    best_audio = min(merge_audios, key=audio_key) if merge_audios else None

    # B站的清晰度是官方档位（1080P 高码率 / 1080P 60帧 / 4K / HDR / 杜比视界…），同分辨率也要分开列
    tiered = (info.get('extractor_key') or '').startswith('BiliBili') and any(
        isinstance(f.get('quality'), int) and f.get('format') and _is_video(f) for f in formats)

    groups = {}
    for f in formats:
        if not _is_video(f):
            continue
        res = short_side(f)
        fps = f.get('fps') or 0
        fps_tag = round(fps) if fps and fps > 32 else 0
        # HDR 和普通版本分开列（同分辨率同帧率，不然 HDR 会被合并掉）；B站的 HDR 本来就是单独的档位
        dr = (f.get('dynamic_range') or 'SDR').upper()
        if not hdr and dr != 'SDR':
            continue
        # 抖音的「原画」是作者上传的原始文件，常常比同分辨率的网页版大十倍：单独列一行，两种都能选
        note = '原画' if f.get('format_note') == '原画' else ''
        level = fps_tag
        if not res and isinstance(f.get('quality'), int) and f.get('format_note'):
            # 只给档位名、不给分辨率的（B站直播：超清 / 蓝光 / 原画…）：一个档位一行，从高到低
            note, level = f['format_note'], f['quality']
        key = (f.get('quality') or 0, 0, '', '') if tiered else (res, level, '' if dr == 'SDR' else dr, note)
        groups.setdefault(key, []).append(f)
    groups = {k: pick_format(fs, codec_pref, duration) for k, fs in groups.items()}

    options = []
    for (_, fps_tag, dr, _note), f in sorted(
            groups.items(), key=lambda kv: (kv[0][0], kv[0][1], bool(kv[0][2]), kv[0][3]), reverse=True):
        fam = codec_family(f.get('vcodec'))
        res = short_side(f)
        note = f.get('format_note') if f.get('format_note') in ('原画',) else ''
        note_raw = f.get('format_note') or ''
        fid_txt = f.get('format_id') or ''
        if not fid_txt or fid_txt.isdigit() or fid_txt.startswith(('hls', 'dash', 'http')):
            fid_txt = '原画质'           # 看不出分辨率的（如网页嗅探到的单一播放列表）：yt-dlp 给的编号没有意义
        res_txt = f'{res}p{fps_tag or ""}' if res else (
            '带水印版' if 'watermark' in note_raw.lower() else (note_raw or fid_txt))
        if dr:
            res_txt += ' HDR' if dr == 'HDR10' else f' {dr}'      # HDR10 / HLG / DV（杜比视界）
        tag = f'原画 {res_txt}' if note and note != res_txt else res_txt
        if tiered:
            # B站的档位名：「杜比视界」「HDR 真彩」看不出分辨率，补上；高帧率也标出来（如「4K 超高清 120帧」）
            tag = f['format']
            if not any(ch.isdigit() for ch in tag) and res:
                tag += f' {_res_name(res)}'
            fps = f.get('fps') or 0
            if fps > 32 and '帧' not in tag:
                tag += f' {round(fps)}帧'
        fid = f.get('format_id')
        streams = [(fid, _size(f, duration))]
        rate = _rate(f)
        if _has_audio(f) or not best_audio:
            selector = fid
        else:
            selector = f'{fid}+{best_audio["format_id"]}'
            streams.append((best_audio['format_id'], _size(best_audio, duration)))
            rate = rate + _rate(best_audio) if rate else 0
        total = sum(s for _, s in streams)
        if not rate and total and duration:
            rate = total * 8 / duration / 1000
        parts = [tag]
        if fam:
            parts.append(_CODEC_LABEL.get(fam, fam))
        if rate:
            parts.append(fmt_rate(rate))
        if total or not info.get('is_live'):
            parts.append(fmt_size(total) if total else '大小未知')
        if not _has_audio(f) and not best_audio:
            parts.append('无音轨')
        options.append(QualityOption(label=' · '.join(parts), tag=tag.replace(' ', ''), format=selector,
                                     kind='video', res=res, size=total, streams=streams))

    # 仅音频：每条音轨都列出来（编码 · 码率 · 大小），无损 / 杜比放最前；同编码同码率的只留一个
    def audio_label(a, sz, ext=None):
        rate = fmt_rate(a.get('abr') or a.get('tbr'))
        ext = a.get('ext', '').upper() if ext is None else ext
        guess = '' if any(a.get(k) for k in ('filesize', 'filesize_approx', 'tbr')) else '约 '        # 见 _size
        size = guess + fmt_size(sz) if sz else '' if info.get('is_live') else '大小未知'
        name = _audio_name(a, info)
        return ' · '.join(x for x in ('仅音频', name, rate, ext if ext != name else '', size) if x)      # 网页里的 .mp3：编码和格式是同一个词

    for a in sorted(special_audios, key=lambda f: -(f.get('tbr') or 0)):
        sz = _size(a, duration)
        lossless = (a.get('acodec') or '').lower().startswith(('flac', 'alac'))
        tag = 'FLAC' if lossless else _audio_name(a, info)
        # 无损音轨下载后转存成 .flac（电脑版用 ffmpeg，不重新编码）
        options.append(QualityOption(label=audio_label(a, sz, 'FLAC' if lossless else None), tag=tag,
                                     format=a['format_id'], kind='audio', size=sz, streams=[(a['format_id'], sz)],
                                     convert='flac' if lossless else ''))
    # 合并视频用的那条（best_audio）排第一；可以和视频合并的音轨受 merge_audio 限制，单独下载不受限
    seen = set()
    plain = [a for a in audios if not _special_audio(f=a)]
    plain.sort(key=lambda f: (f is not best_audio, audio_key(f)))
    for a in plain:
        k = (_audio_name(a, info), round((a.get('abr') or a.get('tbr') or 0) / 8))
        if k in seen:
            continue
        seen.add(k)
        sz = _size(a, duration)
        abr = a.get('abr') or a.get('tbr')
        tag = '音频' if a is best_audio else f'{_audio_name(a, info)}{abr:.0f}k' if abr else _audio_name(a, info)
        options.append(QualityOption(label=audio_label(a, sz), tag=tag, format=a['format_id'], kind='audio', size=sz,
                                     streams=[(a['format_id'], sz)]))
    if formats:
        src = best_audio or (min(groups.values(), key=lambda f: _size(f, duration)) if groups else None)
        if src is not None:
            sz = _size(src, duration)
            options.append(QualityOption(label='仅音频 · 转为 MP3', tag='MP3', format=src.get('format_id') or 'best',
                                         kind='audio', size=sz, streams=[(src.get('format_id'), sz)],
                                         convert='mp3'))
    if not options:
        options.append(QualityOption(label='默认', tag='默认', format='best', kind='video'))
    return options


# ---------------------------------------------------------------- 字幕

# 语言代码各网站写法不一样（zh-CN / zh-cn / zh_CN，TED 全是小写）：一律按小写、用「-」连接来认
SUB_ZH = ('zh-hans', 'zh-cn', 'zh-hans-cn', 'cmn-hans', 'chs', 'zh', 'zh-sg', 'zho', 'chi', 'cmn', 'ai-zh',
          'zh-hant', 'zh-tw', 'zh-hk', 'zh-hant-tw', 'zh-hant-hk', 'cmn-hant', 'cht')
SUB_NAMES = {'zh-hans': '简中', 'zh-cn': '简中', 'zh-hans-cn': '简中', 'cmn-hans': '简中', 'chs': '简中', 'zh': '中文', 'zh-sg': '简中',
             'zho': '中文', 'chi': '中文', 'cmn': '中文', 'ai-zh': 'AI中文', 'zh-hant': '繁中', 'zh-tw': '繁中', 'zh-hk': '繁中',
             'zh-hant-tw': '繁中', 'zh-hant-hk': '繁中', 'cmn-hant': '繁中', 'cht': '繁中',
             'en': '英文', 'ja': '日文', 'ko': '韩文', 'fr': '法文', 'de': '德文', 'es': '西文', 'ru': '俄文', 'pt': '葡文', 'it': '意文',
             'ar': '阿拉伯文', 'th': '泰文', 'vi': '越南文', 'id': '印尼文', 'ms': '马来文', 'tr': '土耳其文', 'hi': '印地文',
             'pl': '波兰文', 'nl': '荷兰文', 'uk': '乌克兰文'}
_ALL_SUBS = 20              # 「全部」最多下几种（TED 一个视频有 60 多种）


def _lang_key(lang):
    return lang.lower().replace('_', '-')


def _zh_sub(langs):
    """这些语言里最合适的中文（简体优先），没有返回 None"""
    by_key = {_lang_key(k): k for k in langs}
    return next((by_key[z] for z in SUB_ZH if z in by_key), None)


def sub_name(lang, auto=False):
    base = _lang_key(lang[:-5] if lang.endswith('-orig') else lang)
    name = SUB_NAMES.get(base) or SUB_NAMES.get(base.split('-')[0]) or lang
    return name + ('(自动)' if auto else '')


def _orig_lang(info):
    """视频原来说的是什么语言（en、ja…），不知道返回空的。有的网站只写在声音那条格式上，选中的格式不是它时 info 里就没有"""
    lang = info.get('language')
    if not lang:
        marked = [f for f in info.get('formats') or [] if f.get('language')]
        top = max((f.get('language_preference') or -1 for f in marked), default=-1)
        langs = {_lang_key(f['language']).split('-')[0] for f in marked if (f.get('language_preference') or -1) == top}
        lang = langs.pop() if len(langs) == 1 else ''           # 好几种语言的配音、没说哪个是原声：不猜
    return _lang_key(lang).split('-')[0]


def pick_subtitles(info, mode='zh_orig'):
    """按设置挑选要下载的字幕：返回 (人工字幕语言, 自动/机翻字幕语言)。"""
    subs = {k: v for k, v in (info.get('subtitles') or {}).items() if k not in ('danmaku', 'live_chat')}
    auto = info.get('automatic_captions') or {}
    zh = _zh_sub(subs)
    orig = _orig_lang(info)
    if mode == 'all':           # 太多的时候先保证有中文和原语言
        first = [zh, next((x for x in subs if _lang_key(x).split('-')[0] == orig), None),
                 next((x for x in subs if _lang_key(x).split('-')[0] == 'en'), None)]
        return list(dict.fromkeys([x for x in first if x] + list(subs)))[:_ALL_SUBS], []
    human, autos = [], []
    if zh:
        human.append(zh)
    else:
        a = next((lang for lang in ('zh-Hans', 'zh-CN', 'zh-Hant') if lang in auto), None)
        if a:
            autos.append(a)
    if (mode == 'zh_orig' or not (human or autos)) and orig and orig != 'zh':
        o = next((lang for lang in subs if _lang_key(lang) == orig), None) \
            or next((lang for lang in subs if _lang_key(lang).split('-')[0] == orig), None)
        if o:
            human.append(o)
        else:
            a = next((lang for lang in (f'{orig}-orig', orig) if lang in auto), None)
            if a:
                autos.append(a)
    if not (human or autos) and subs:
        human.append(next(iter(subs)))
    return human, autos


_CUE_RE = re.compile(r'((?:\d+:)?\d{2}:\d{2}[.,]\d{3})[ \t]+-->[ \t]+((?:\d+:)?\d{2}:\d{2}[.,]\d{3})[^\n]*\n(.*?)(?=\n\s*\n|\Z)', re.S)


def _hls_srt(playlist, fetch, offset):
    """一段一段的 HLS 字幕拼成 SRT。offset：每个断点后面的字幕时间要不要加上断点的位置。
    不是这种情况（没有断点、自己写了时间对照）返回 None，交给 yt-dlp"""
    if '#EXT-X-DISCONTINUITY' not in playlist.replace('#EXT-X-DISCONTINUITY-SEQUENCE', '') or '#EXT-X-STREAM-INF' in playlist:
        return None
    t = base = dur = 0.0
    segs = []                           # (地址, 这一段的时间从哪算起)
    for line in playlist.splitlines():
        line = line.strip()
        if line.startswith('#EXTINF:'):
            dur = float(re.match(r'#EXTINF:\s*([\d.]+)', line).group(1))
        elif line == '#EXT-X-DISCONTINUITY':
            base = t
        elif line.startswith('#EXT-X-KEY') and 'METHOD=NONE' not in line:
            return None
        elif line and not line.startswith('#'):
            segs.append((line, base))
            t += dur

    def sec(x):
        h, m, s = ('0:' + x if x.count(':') == 1 else x).replace(',', '.').split(':')
        return int(h) * 3600 + int(m) * 60 + float(s)

    def stamp(x):
        ms = round(x * 1000)
        return f'{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}'

    with ThreadPoolExecutor(6) as pool:
        texts = list(pool.map(lambda s: fetch(s[0]), segs))
    if any('X-TIMESTAMP-MAP' in x for x in texts):
        return None
    cues = {}                           # 跨两段的字幕两段里都有，只留一条
    for text, (_, base) in zip(texts, segs):
        for a, b, body in _CUE_RE.findall(text.replace('\r\n', '\n').replace('\r', '\n')):
            body = html.unescape(re.sub(r'</?(?!/?[ibu]>)[^>\n]*>', '', body)).replace('\xa0', ' ').strip()
            a, b = sec(a), sec(b)
            if body and b - a > 0.01:
                cues[(a + (base if offset else 0), b + (base if offset else 0), body)] = None
    return ''.join(f'{i}\n{stamp(a)} --> {stamp(b)}\n{body}\n\n' for i, (a, b, body) in enumerate(sorted(cues), 1)) or None


def fix_hls_subs(ydl, info, langs, option):
    """片头和正片分开做、拼在一起放的网站（TED 全站都是）：正片的字幕从正片开头算时间，yt-dlp 照原样拼起来，
    结果片头多长、字幕就早多久，第一句还会和占位的空字幕粘在一起。这种字幕自己拼好，换成现成的内容。
    TED 的 MP4 直链没有片头：下的是直链时不往后挪。返回 info（要改时是新的一份）"""
    from yt_dlp.networking import Request
    subs = info.get('subtitles') or {}
    fmt = next((f for f in info.get('formats') or [] if option.streams and f.get('format_id') == option.streams[0][0]), {})
    hls = (fmt.get('protocol') or '').startswith('m3u8')
    fixed = {}
    for lang in langs:
        e = (subs.get(lang) or [{}])[-1]
        if not (e.get('protocol') or '').startswith('m3u8') or e.get('ext') != 'vtt' or any(x.get('ext') == 'srt' for x in subs[lang]):
            continue
        try:
            def fetch(url):
                return ydl.urlopen(Request(url, headers=e.get('http_headers') or {})).read().decode('utf-8-sig', 'replace')
            text = _hls_srt(fetch(e['url']), lambda u, e=e, fetch=fetch: fetch(urllib.parse.urljoin(e['url'], u)), hls)
        except Exception as ex:  # noqa: BLE001 - 拼不成就还是交给 yt-dlp
            ydl.write_debug(f'字幕 {lang} 没拼成：{ex}')
            continue
        if text:
            fixed[lang] = [{'ext': 'srt', 'data': text}]
    return {**info, 'subtitles': {**subs, **fixed}} if fixed else info


BURNED_MARK = ' [弹幕版]'          # 弹幕版的文件名最后加的


def has_danmaku(info):
    return 'danmaku' in (info.get('subtitles') or {})


# ---------------------------------------------------------------- 解析

@dataclass
class ParsedVideo:
    url: str
    info: dict
    title: str
    platform: str
    duration: float
    uploader: str
    options: list
    locked: str = ''       # 需要登录/会员才能获取的清晰度（B站）
    collection: dict = None    # 所属的合集/分P/播放列表（见 collection.py）


def needs_queue(url):
    """这个链接要单独排队慢慢解析（抖音，见 extractors.needs_queue）。解析内核还没加载时不为了这个去加载它。"""
    if 'douyin.com' not in url:
        return False
    ex = sys.modules.get(f'{__package__}.extractors')
    return ex is None or ex.needs_queue(url)


class Parser:
    """在线程池里解析链接；播放列表会展开成多个视频。"""

    def __init__(self, get_settings, log, workers=4):
        self.get_settings = get_settings
        self.log = log
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='parse')
        self.slow = ThreadPoolExecutor(max_workers=2, thread_name_prefix='parse-slow')

    def submit(self, url, on_result, on_error, on_expand=None, probe=True, on_status=None, extra=None, wanted=None,
               on_finished=None, public_only=False):
        """on_status(url, 文字)：解析前要等一会儿的准备工作（如第一次解析 YouTube 时下载组件）显示在卡片上。
        wanted()：轮到它时还要不要（卡片可能已经被移除了）。on_error(链接, explain.Why, 原始报错)。
        extra：网页嗅探到的资源地址，解析 / 下载时要带上浏览器里那个页面的东西：
               {'headers': 请求头, 'cookies': [Cookie], 'title': 页面标题, 'page': 页面地址, 'id': 稳定的 ID}"""
        slow = needs_queue(url)
        if slow and on_status:
            on_status(url, '排队中（抖音不能解析得太快）')

        def fail(url, msg, raw):
            msg = parse_message(msg, raw)
            if public_only:
                on_error(url, explain.Why(msg), raw)
                return
            try:
                why = explain.explain(url, msg, raw, self.get_settings(), login_saved, self.log)
            except Exception as e:  # noqa: BLE001 - 说明没拼出来：至少把报错告诉用户，不能让卡片一直停在「正在解析」
                self.log('warning', f'整理失败原因时出错：{e!r}')
                why = explain.Why(msg)
            on_error(url, why, raw)

        def run():
            if wanted and not wanted():
                return
            if slow and on_status:
                on_status(url, '')
            try:
                if public_only:
                    from .download_service import check_public
                    try:
                        check_public(url)
                    except (ValueError, OSError):
                        on_error(url, explain.Why('来源未解析到可访问的公网地址，请检查网址或代理'), '')
                        return
                self._run(url, on_result, fail, on_expand, probe, on_status, extra, wanted, public_only)
            except Exception as e:  # noqa: BLE001 - 没料到的错误也要告诉用户，不能让卡片一直停在「正在解析」
                fail(url, *friendly_error(e, url))
            finally:
                if on_finished:
                    on_finished()
        (self.slow if slow else self.pool).submit(run)

    def _run(self, url, on_result, on_error, on_expand, probe=True, on_status=None, extra=None, wanted=None,
             public_only=False):
        settings = self.get_settings()
        logger = _Logger(self.log)
        extra = extra or {}
        if not public_only and not extra and self._bili_list(url, settings, on_expand, on_error, on_status):
            return
        ensure_js_runtime(url, settings, (lambda text: on_status(url, text)) if on_status else None, self.log)
        if not public_only:
            site_cookies_fresh(url, self.log)
        opts = base_options(settings, logger)
        if public_only:
            opts.update(vd_public_only=True, playlistend=2)
        opts['extract_flat'] = 'in_playlist'
        opts['writesubtitles'] = True      # 只取字幕/弹幕列表，不会下载
        if extra.get('headers'):
            # 防盗链的网站要看 Referer / Origin：这些请求头会被 yt-dlp 记进每个格式里，下载时也带着
            opts['http_headers'] = dict(extra['headers'])
        refreshed = False

        def again(text):
            """YouTube 拦了一下，要再试了：卡片上说一声。在内置浏览器里登录过的，先重新读一次 Cookie（旧的可能已经被换掉了）"""
            nonlocal refreshed
            if wanted and not wanted():
                return False
            if on_status:
                on_status(url, text)
            if not public_only and not refreshed and site_logged_in(url):
                refreshed = True
                site_cookies_fresh(url, self.log, force=True)
            return True
        for attempt in (1, 2, 3):
            try:
                info = extract(opts, url, extra.get('cookies') or (), self.log, again)
                break
            except Exception as e:  # noqa: BLE001 - 任何异常都要回到界面
                if wanted and not wanted():
                    return
                msg, raw = friendly_error(e, url)
                # 网络偶发超时 / 断连、服务器一时出错：自动再试一次
                if attempt == 1 and worth_retry(msg, raw):
                    self.log('warning', f'解析 {url} 网络错误，重试中：{raw[:120]}')
                    time.sleep(1.5)
                    continue
                # 报「需要登录」而这个网站登录过：从内置浏览器重新读一次 Cookie 再试；还不行就去问网站登录还有没有效（explain.py）
                if not public_only and (needs_login(raw) or msg == X_SENSITIVE) and not refreshed and site_logged_in(url):
                    refreshed = True
                    self.log('info', f'解析 {url} 提示需要登录，从内置浏览器刷新登录信息后重试')
                    if site_cookies_fresh(url, self.log, force=True):
                        continue
                on_error(url, msg, raw)
                return
        if info.get('_type') == 'playlist':
            entries = [e for e in (info.get('entries') or []) if e]
            if not entries:
                on_error(url, '播放列表为空', '')
                return
            refs = []
            for e in entries:
                if e.get('formats') or (e.get('url') and e.get('_type', 'video') == 'video'):
                    # 已经是完整视频（如一条推文里的多个视频、抖音图集）：直接作为结果
                    on_result(url, self._make(url, yt().YoutubeDL.sanitize_info(e, True), settings))
                elif e.get('url'):
                    refs.append(e)
            col = collection.from_playlist(dict(info, entries=refs)) if refs else None
            if col:
                col['platform'] = platform_name(info)
            if col and on_expand:
                on_expand(url, col)         # 交给界面弹出选集窗口，用户勾选后再逐个解析
            elif not refs and not any(e.get('formats') for e in entries):
                on_error(url, '无法展开播放列表', '')
            return
        if extra:
            # 直接给地址解析出来的标题是文件名（index、master…），ID 也容易撞：换成页面标题和按地址算的稳定 ID
            info = dict(info, **{k: v for k, v in (('title', extra.get('title')), ('id', extra.get('id')),
                                                 ('webpage_url', extra.get('page'))) if v})
            if info.get('is_live'):
                info['vd_title'] = info['title']
            _apply_sniff_hint(info, extra)
        video = self._make(url, yt().YoutubeDL.sanitize_info(info, True), settings, logger.locked_formats)
        if not settings.show_hdr and not any(o.kind == 'video' for o in video.options) and hdr_only(video.info):
            on_error(url, HDR_ONLY_MSG, '')
            return
        if probe:      # 从选集里加入的视频不用再查一遍所属合集
            video.collection = collection.probe(info, url, lambda u: self._flat(u, settings))
        on_result(url, video)

    def _bili_list(self, url, settings, on_expand, on_error, on_status=None):
        """B站 UP 主主页 / 收藏夹 / 合集 / 系列 / 稍后再看：自己读列表、弹选集窗口（yt-dlp 的这几个提取器慢、
        容易被风控，也看不到私密收藏夹）。返回 True 表示这个链接已经处理了。"""
        if on_expand is None or 'bilibili.com' not in url and 'b23.tv' not in url and 'bili2233.cn' not in url:
            return False
        from . import bili_lists
        m = bili_lists.match(url)
        if m is None and bili_lists.is_short(url):
            m = bili_lists.match(bili_lists.resolve_short(url, settings.proxy))
        if m is None:
            return False
        if on_status:
            on_status(url, '正在读取 B站 列表…')
        try:
            col = bili_lists.collection(m, settings.proxy)
        except Exception as e:  # noqa: BLE001
            self.log('warning', f'读取 B站 列表失败 {url}：{e}')
            on_error(url, f'读取 B站 列表失败：{e}', str(e))
            return True
        if not col.get('entries') and len(col.get('sources') or []) <= 1:
            on_error(url, '这个列表是空的（或者全是音频 / 课程，不是视频）', '')
            return True
        on_expand(url, col)
        return True

    @staticmethod
    def _flat(url, settings):
        opts = {**base_options(settings, _Logger()), 'extract_flat': True, 'noplaylist': False,
                'playlistend': collection.MAX_ENTRIES}
        with new_ydl(opts) as ydl:
            return ydl.extract_info(url, download=False)

    @staticmethod
    def _make(url, info, settings, locked=''):
        return ParsedVideo(
            url=url, info=info,
            title=info.get('title') or info.get('id') or url,
            platform=platform_name(info),
            duration=info.get('duration') or 0,
            uploader=info.get('uploader') or info.get('channel') or '',
            options=build_options(info, settings.codec_preference, hdr=settings.show_hdr),
            locked=locked,
        )


# ---------------------------------------------------------------- 下载

QUEUED, RUNNING, MERGING, PAUSED, DONE, EXISTS, FAILED, CANCELED = (
    'queued', 'running', 'merging', 'paused', 'done', 'exists', 'failed', 'canceled')
STATUS_TEXT = {QUEUED: '等待中', RUNNING: '下载中', MERGING: '处理中', PAUSED: '已暂停', DONE: '已完成',
               EXISTS: '已存在', FAILED: '失败', CANCELED: '已取消'}


def _now_name():
    return time.strftime('%Y-%m-%d %H_%M_%S')


class DownloadTask:
    _next_id = 1

    def __init__(self, video: ParsedVideo, option: QualityOption, out_dir, save_cover=False):
        self.id = DownloadTask._next_id
        DownloadTask._next_id += 1
        self.agent_id = ''          # 对应历史库中的协同下载子任务
        self.manual_control = False
        self.subtitle_mode = None
        self.video = video
        self.option = option
        self.out_dir = out_dir
        self.status = QUEUED
        self.progress = 0.0
        self.speed = 0
        self.eta = None
        self.downloaded = 0
        self.total = option.size
        self.filepath = ''
        self.error = ''
        self.error_raw = ''
        self.stage = ''
        self._stop = None          # None / 'pause' / 'cancel' / 'finish'（录直播时点了「结束录制」，录到的要存好）
        self._stream_progress = {}
        self._expected_name = ''
        self.save_cover = save_cover and bool(video.info.get('thumbnail'))
        self.pick = None           # 图文：只下其中几张（第几张，从 1 起，排好序的元组）；None = 全部
        self.overwrite = False     # 用户确认「重新下载」时覆盖已有文件
        self.save_subs = True
        self.save_danmaku = True
        self.extras = []
        self.subs_embedded = False  # 字幕已经放进视频文件里了
        self.burned_path = ''
        self.danmaku_xml = ''
        self.section = None        # (开始秒, 结束秒)：只下载这一段
        self.precise = False       # 精确剪切（切点附近重新编码）
        self.retry = ''            # 一直没收到数据、正在重试时的说明（「服务器没响应，正在重试（3/10）」）
        self.hint = ''             # 第一次下到弹幕版（burned）、字幕（subs）：界面在任务下面说明一下（gui.TaskHint）
        self.note = ''             # 下完后要告诉用户的话（「服务器上缺了 2 片视频（约 4 秒），已跳过」）
        self._frag = fragfix.FragState()       # 分片下载（HLS / DASH）里哪几片下不下来、跳过了哪几片
        self._last_data = 0.0      # 上次收到数据的时间
        self.recorded = 0.0        # 直播：录了多少秒
        self.ended = False         # 直播：用户点了「结束录制」（不是对方下播、断网）
        self.began = ''            # 直播：什么时候开始录的（写进文件名）
        self._covers = None        # 开始下之前就有的同名图片：取消时只删这次新存的封面

    @property
    def live(self):
        """正在直播的：没有总大小，一直录到点「结束录制」或者下播；不能暂停了再接着录"""
        return bool(self.video.info.get('is_live'))

    @property
    def tag(self):
        """清晰度标签；片段任务带上起止时间（写进文件名、历史记录）。精确剪切的也写明：同一段已经有快速剪的，
        再下一份精确的是另一个文件，名字一样的话会被当成「已存在」，同时下还会互相覆盖"""
        if not self.section:
            return self.option.tag
        return f'{self.option.tag}] [片段 {clip.label(self.section)}' + (' 精确' if self.precise else '')

    @property
    def active(self):
        return self.status in (QUEUED, RUNNING, MERGING)

    def estimated_size(self):
        """预估大小。清晰度选项里的大小是整个视频的：片段任务按片段占整个视频的比例折算"""
        size = self.option.size or 0
        dur = self.video.duration or self.video.info.get('duration') or 0
        if self.section and dur and size:
            a, b = self.section
            size = int(size * max(0.0, min(1.0, (b - a) / dur)))
        return size


LIVE_CUT = '直播断开了（对方下播，或者网络断了），录到的已经存好'
LIVE_REFUSED = '刚录了几秒服务器就断开了：可能正好下播，也可能这个网站不让别的软件录（虎牙、斗鱼就是这样）'
_EMBED_EXTS = {'mp4', 'm4a', 'm4v', 'mov', 'mp3', 'mkv', 'mka', 'ogg', 'opus', 'flac'}

# 重新解析后要沿用原来的：这些决定了文件名（标题、作者、ID）和它是哪个视频（下载记录、分区）。
# 文件名一变，已经下了一半的 .part 就续不上了，只能从头下（比如 YouTube 给同一个视频轮流试几个标题）
_IDENTITY_KEYS = ('title', 'fulltitle', 'id', 'display_id', 'uploader', 'uploader_id', 'channel', 'channel_id',
                  'creator', 'extractor', 'extractor_key', 'webpage_url', 'original_url')


def _stream_ids(option):
    return [fid for fid, _ in option.streams or []] + [x for x in re.split(r'[+/]', option.format or '') if x]


def _file_size(path):
    try:
        return os.path.getsize(path) if path else 0
    except OSError:
        return 0


def _sniffed(info):
    """网页嗅探到的资源（见 page_sniff.extra_for）：webpage_url 是网页地址，拿它重新解析没有用"""
    return str(info.get('id') or '').startswith('sniff_')


def _final_ext(task):
    """下载完成后文件的扩展名（用来判断能不能嵌入封面）。"""
    if task.option.convert:
        return task.option.convert
    if '+' in task.option.format or task.live:
        return 'mp4'
    fmt = next((f for f in task.video.info.get('formats') or [] if f.get('format_id') == task.option.format),
               task.video.info)
    return (fmt.get('ext') or '').lower()


class _Stopped(Exception):
    """图文下载中途被暂停 / 取消"""


def gallery_items(info):
    """图文的每张图（选图片的网格用）：[{'i': 第几张（从 1 起）, 'thumb': 小图地址, 'url': 原图, 'headers': 请求头,
    'live': 有没有实况视频, 'width', 'height'}]"""
    out = []
    for i, img in enumerate((info or {}).get('vd_gallery') or [], 1):
        out.append({'i': i, 'thumb': img.get('thumb') or img['url'], 'url': img['url'],
                    'headers': img.get('http_headers') or info.get('http_headers') or {},
                    'live': bool((img.get('live') or {}).get('url')),
                    'width': img.get('width') or 0, 'height': img.get('height') or 0})
    return out


def picked_label(label, info, pick):
    """图文只选了几张时，清晰度框里跟着写「所选 2 张图片」（原来是「全部 17 张图片」），实况视频也只数选中的。
    手机版是 MainViewModel.kt 的 pickedLabel，改这里要一起改。"""
    if not pick:
        return label
    lives = sum(1 for it in gallery_items(info) if it['live'] and it['i'] in pick)
    label = re.sub(r'^全部 \d+ 张图片', f'所选 {len(pick)} 张图片', label)
    return re.sub(r' \+ \d+ 段实况视频', f' + {lives} 段实况视频' if lives else '（都没有实况视频）', label)


def gallery_files(info, with_live=True, pick=None, codec_pref='compat'):
    """图文要下载的文件：[(第几张, [地址, 备用地址…], 请求头, 扩展名, 是不是实况视频)]。
    pick：只要这几张（第几张，从 1 起）；None = 全部。codec_pref：实况有 H.264 版本时，看重兼容就用它，否则用原片"""
    out = []
    pick = set(pick) if pick else None
    for i, img in enumerate((info or {}).get('vd_gallery') or [], 1):
        if pick is not None and i not in pick:
            continue
        headers = img.get('http_headers') or info.get('http_headers') or {}
        out.append((i, [img['url'], *(img.get('alt_urls') or [])], headers, img.get('ext') or 'jpg', False))
        live = img.get('live') or {}
        if with_live and live.get('url'):
            urls = [live['url'], *(live.get('alt_urls') or [])]
            if live.get('h264'):
                urls.insert(0 if codec_pref in ('compat', 'h264') else 1, live['h264'])
            out.append((i, urls, live.get('http_headers') or headers, live.get('ext') or 'mp4', True))
    return out


def gallery_paths(ydl, info, title, outtmpl, jobs):
    """图文的保存位置。返回 (每个文件的路径, 任务的「文件」)：
    帖子里只有一张图（没有实况）→ 和视频一样按文件名模板存成一个文件；
    多张 → 按文件名模板建一个文件夹，里面是「标题_01.jpg」「标题_01.mp4」（实况视频和它那张图同名）。
    只选了其中几张时也放进文件夹、保留原来的序号（标题_07.jpg），以后再补下别的几张不会冲突"""
    from yt_dlp.utils import sanitize_filename
    base = ydl.prepare_filename({**info, 'ext': 'jpg'}, outtmpl=outtmpl)
    base = base[:-4] if base.lower().endswith('.jpg') else os.path.splitext(base)[0]
    count = len((info or {}).get('vd_gallery') or []) or len(jobs)
    if len(jobs) == 1 and count == 1:
        path = f'{base}.{jobs[0][3]}'
        return [path], path
    width = max(2, len(str(count)))
    short = sanitize_filename(title or info.get('id') or 'image')[:40].strip(' .') or 'image'
    return [os.path.join(base, f'{short}_{i:0{width}d}.{ext}') for i, _u, _h, ext, _live in jobs], base


IMAGE_EXTS = ('jpg', 'png', 'webp', 'gif', 'heic', 'avif', 'jpeg')
VIDEO_EXTS = ('mp4', 'mov', 'webm')


def sniff_ext(head):
    """按文件开头的几个字节认出真正的格式（网站给的扩展名常常不对：小红书原图可能是 HEIC / PNG）。认不出返回 ''"""
    if head[:3] == b'\xff\xd8\xff':
        return 'jpg'
    if head[:8] == b'\x89PNG\r\n\x1a\n':
        return 'png'
    if head[:4] == b'GIF8':
        return 'gif'
    if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
        return 'webp'
    if head[4:8] == b'ftyp':
        brand = head[8:12]
        if brand in (b'heic', b'heix', b'hevc', b'heim', b'heis', b'mif1', b'msf1'):
            return 'heic'
        if brand in (b'avif', b'avis'):
            return 'avif'
        if brand == b'qt  ':
            return 'mov'
        return 'mp4'
    if head[:4] == b'\x1a\x45\xdf\xa3':
        return 'webm'
    return ''


def existing_variant(path, video=False):
    """同名但扩展名可能被纠正过的已下载文件（续传时判断这张图下过没有）"""
    stem = os.path.splitext(path)[0]
    for ext in (os.path.splitext(path)[1].lstrip('.'), *(VIDEO_EXTS if video else IMAGE_EXTS)):
        p = f'{stem}.{ext}'
        if ext and _file_size(p) > 0:
            return p
    return ''


def fetch_file(ydl, urls, headers, dest, on_bytes=None, should_stop=None, chunk=256 * 1024):
    """下载一个小文件（图片 / 实况视频）：先写 dest.part，下完改名。地址依次试，网站返回网页（不是图片 / 视频）也算失败。
    扩展名和文件真实格式不符时按真实格式改名。on_bytes(增加的字节数)：失败时会把这个地址已经报过的字节数减回去。
    返回 (文件大小, 最终路径)。"""
    from yt_dlp.networking import Request
    tmp = dest + '.part'
    clean = {k: v for k, v in (headers or {}).items() if k.lower() not in ('cookie', 'range')}
    last = None
    for url in urls:
        n = 0
        try:
            resp = ydl.urlopen(Request(url, headers=clean))
            try:
                ctype = (resp.headers.get('Content-Type') or '').lower()
                if 'text/html' in ctype or 'application/json' in ctype:
                    raise OSError(f'网站返回的不是文件（{ctype}）')
                with open(tmp, 'wb') as f:
                    while True:
                        if should_stop and should_stop():
                            raise _Stopped()
                        block = resp.read(chunk)
                        if not block:
                            break
                        f.write(block)
                        n += len(block)
                        if on_bytes:
                            on_bytes(len(block))
            finally:
                resp.close()
            if not n:
                raise OSError('下载到的文件是空的')
            with open(tmp, 'rb') as f:
                real = sniff_ext(f.read(16))
            cur = os.path.splitext(dest)[1].lstrip('.').lower().replace('jpeg', 'jpg')
            if real and real != cur:
                dest = f'{os.path.splitext(dest)[0]}.{real}'
            os.replace(tmp, dest)
            return n, dest
        except _Stopped:
            raise
        except Exception as e:  # noqa: BLE001 - 换下一个地址
            last = e
            if n and on_bytes:
                on_bytes(-n)
    try:
        os.remove(tmp)
    except OSError:
        pass
    raise last or OSError('没有下载地址')


class DownloadManager:
    def __init__(self, get_settings, on_update, log):
        self.get_settings = get_settings
        self.on_update = on_update      # 回调(task)，在下载线程中调用
        self.log = log
        self.tasks = []
        self._lock = threading.Lock()
        self._running = 0

    # 队列控制 ----------------------------------------------------------
    def add(self, task):
        if not task.downloaded:
            task.total = task.estimated_size()
        with self._lock:
            self.tasks.append(task)
        self.on_update(task)
        self._schedule()

    def restore(self, task):
        """恢复上次未完成的任务（已暂停，不自动开始）。"""
        if task.section and not task.downloaded:
            task.total = task.estimated_size()
        with self._lock:
            self.tasks.append(task)
        self.on_update(task)

    def pause(self, task):
        if task.status == QUEUED:
            task.status = PAUSED
            self.on_update(task)
        elif task.status == RUNNING:
            task._stop = 'finish' if task.live else 'pause'
            self.on_update(task)        # 服务器一直没响应时要等一会儿才停得下来：先显示「正在停下来…」

    def resume(self, task):
        if task.status in (PAUSED, FAILED, CANCELED):
            task.status, task._stop, task.error = QUEUED, None, ''
            self.on_update(task)
            self._schedule()

    def cancel(self, task):
        if task.status in (RUNNING, MERGING):
            task._stop = 'cancel'
            self.on_update(task)
        elif task.status in (QUEUED, PAUSED, FAILED):
            task.status = CANCELED
            self._cleanup_partial(task)
            self.on_update(task)

    def remove(self, task):
        with self._lock:
            if task in self.tasks and task.status not in (RUNNING, MERGING):
                self.tasks.remove(task)
                return True
        return False

    def _schedule(self):
        limit = self.get_settings().max_concurrent
        started = []
        with self._lock:
            while True:
                # 录直播的马上开始、不占名额：等别的下完再录就错过了，而它一录可能好几个小时，别的也不能干等着
                task = next((t for t in self.tasks if t.status == QUEUED and (t.live or self._running < limit)), None)
                if not task:
                    break
                task.status = RUNNING
                task._slot = not task.live      # 录的中途可能重新解析出「已经下播」的信息：开始时怎么算，结束时就怎么还
                self._running += task._slot
                started.append(task)
        for task in started:
            self.on_update(task)
            threading.Thread(target=self._worker, args=(task,), daemon=True, name=f'dl-{task.id}').start()

    def _worker(self, task):
        try:
            self._download(task)
        finally:
            with self._lock:
                self._running -= task._slot
            self.on_update(task)
            self._schedule()

    # 实际下载 ----------------------------------------------------------
    @staticmethod
    def _outtmpl(task, s):
        """输出文件名模板（完整路径，yt-dlp 格式）：下载目录 [/平台[/作者]]/文件名模板"""
        tmpl = FILENAME_TEMPLATES[s.filename_template][1].replace('{quality}', task.tag.replace('%', '%%'))
        if task.live:
            # yt-dlp 会在标题后面加上现在的时间，但是只到分钟，标题太长时还会被截掉，再录一次就和上次的重名：自己加
            tmpl = re.sub(r'%\(title\)(\.\d+s)', lambda m: f'%(vd_title){m.group(1)} {task.began or _now_name()}', tmpl)
        # 自动分文件夹：平台名是我们自己的中文名，作者交给 yt-dlp 模板（会自动去掉非法字符）
        platform_dir = re.sub(r'[\\/:*?"<>|]+', ' ', task.video.platform or '其它').strip().replace('%', '%%')
        if s.subfolder == 'platform':
            tmpl = os.path.join(platform_dir, tmpl)
        elif s.subfolder == 'platform_uploader':
            tmpl = os.path.join(platform_dir, '%(uploader,channel,creator|未知作者).40s', tmpl)
        return os.path.join(task.out_dir, tmpl)

    def _build_opts(self, task, logger):
        s = self.get_settings()
        opts = base_options(s, logger)
        if getattr(task, 'agent_id', ''):
            opts['vd_public_only'] = True
        os.makedirs(task.out_dir, exist_ok=True)
        opts.update({
            'format': task.option.format,
            'outtmpl': {'default': self._outtmpl(task, s)},
            'concurrent_fragment_downloads': s.fragment_threads,
            'vd_connections': s.connections,                # 直链格式多连接下载（见 fastfd.py）
            'vd_should_stop': lambda: bool(task._stop),     # 多连接下载时暂停 / 取消马上生效
            'vd_on_stall': lambda: self._stalled(task),
            'continuedl': True,
            'progress_hooks': [lambda d: self._on_progress(task, d)],
            'postprocessor_hooks': [lambda d: self._on_postprocess(task, d)],
            'merge_output_format': 'mp4',
            # 杜比视界的标记要加 -strict unofficial 才会写进 MP4；不加的话 ffmpeg 悄悄丢掉它，存下来只是普通 HDR
            'postprocessor_args': {k: ['-strict', 'unofficial'] for k in ('merger+ffmpeg_o', 'embedthumbnail+ffmpeg_o')},
            'external_downloader_args': {'ffmpeg_o': ['-strict', 'unofficial']},      # 只下一段时是 ffmpeg 直接下载
            'vd_frag': task._frag,                           # 分片下不下来时怎么办，见 fragfix.py
        })
        if task.overwrite:
            opts['overwrites'] = True
        if task.section:
            # 只下载一段：yt-dlp 交给 ffmpeg 按时间跳转读取，不用下完整视频
            from yt_dlp.utils import download_range_func
            opts['download_ranges'] = download_range_func(None, [tuple(task.section)])
            opts['force_keyframes_at_cuts'] = task.precise
        if task.section or task.live:
            from . import ffdl
            ffdl.install()              # 这两种由 ffmpeg 直接下载：有进度，随时能停
        if task.live:
            opts.update(external_downloader={'http': 'ffmpeg'}, nopart=True, merge_output_format='ts',
                        vd_finish=lambda: self._finishing(task))
        embed = s.embed_cover and bool(task.video.info.get('thumbnail')) and task.option.kind != 'image' \
            and _final_ext(task) in _EMBED_EXTS
        pps = []
        if task.live and not task.option.convert:
            pps.append({'key': 'FFmpegVideoRemuxer', 'preferedformat': 'mp4'})
        if task.save_cover or embed:
            # 封面先转成 JPG（yt-dlp 负责请求头/代理，ffmpeg 负责把 webp 等转成 jpg）
            opts['writethumbnail'] = True
            pps.append({'key': 'FFmpegThumbnailsConvertor', 'format': 'jpg', 'when': 'before_dl'})
        if task.option.convert and task.option.kind == 'audio':
            pps.append({'key': 'FFmpegExtractAudio', 'preferredcodec': task.option.convert, 'preferredquality': '0'})
        if embed:
            # 写进 MP4/MP3 后，资源管理器的缩略图和播放器里都能看到封面；勾选了「保存封面」时保留 JPG
            pps.append({'key': 'EmbedThumbnail', 'already_have_thumbnail': task.save_cover})
        if pps:
            opts['postprocessors'] = pps
        if task.option.convert and task.option.kind == 'audio':
            opts['final_ext'] = task.option.convert
        return opts

    @staticmethod
    def _finishing(task):
        """录直播时点了「结束录制」没有。只回答一次「是」：之后就是正常的收尾，不算用户要停下来"""
        if task._stop != 'finish':
            return False
        task._stop, task.stage, task.ended = None, '正在保存', True
        return True

    # 下载地址过期（403 / 404 / expired）就用原网址重新解析、接着下。几十 GB 的 8K 视频要下好几个小时，
    # YouTube 的地址几个小时就失效，一次下载里会遇到好几回：中间下到了新数据就不算次数；
    # 一直下不动的话最多连着重新解析 2 次，一个任务总共最多 20 次
    REPARSE_IDLE, REPARSE_MAX = 2, 20
    _EXPIRED_RE = re.compile(r'HTTP Error 4(?:03|04|10)|(?<!certificate has )expired|Requested format|'
                             + re.escape(fastdl.PAGE_TEXT) + '|' + re.escape(fragfix.CHANGED), re.I)
    _LOCKED_RE = re.compile(r'WinError 32|being used by another process|另一个程序正在使用此文件', re.I)

    def _download(self, task):
        task.stage, task.error, task._stream_progress = '', '', {}
        task.speed, task.eta = 0, None
        task.recorded, task.ended, task.began = 0.0, False, _now_name()       # 中途重新解析、重试时名字不变，不会留下两份封面
        if task.option.kind == 'gallery':
            return self._download_gallery(task)
        if not task.live:
            task.stage = '正在连接'         # 选下载节点、连服务器要一两秒到十几秒：别只显示一个 0%
        logger = _Logger(self.log, f'[任务{task.id}] ', _stream_ids(task.option))
        info = task.video.info
        y = yt()
        site_cookies_fresh(info.get('webpage_url') or task.video.url, self.log)
        reparsed = idle = locked = 0
        mark = -1
        first_name = ''
        # 「已存在」只认第一次尝试、而且之前没下过：接着下 / 重试时 yt-dlp 说「已经下载过」的，是这个任务自己
        # 刚下好的部分（比如 .part 下完了、改名时被占用，重试时 yt-dlp 发现它是完整的）
        resumed = bool(task.downloaded)
        task.retry = task.note = ''

        def on_retry(text, n, total):
            if task._stop:               # 一直收不到数据时没有进度回调，暂停 / 取消靠这里马上停下来
                raise y.DownloadCancelled
            # 别的分片还在下的时候不显示（一闪而过）：有一会儿没收到数据了才说
            if time.monotonic() - task._last_data > 2:
                task.retry = f'{retry_reason(text)}，正在重试（{n}/{total}）'
                task.speed, task.eta = 0, None
                self.on_update(task)
        logger.on_retry = on_retry
        while True:
            t0 = time.monotonic()
            task._frag.next_round()      # 上一轮一直下不下来的分片，这一轮再不行就跳过（见 fragfix.py）
            try:
                with new_ydl(self._build_opts(task, logger)) as ydl:
                    task._expected_name = ydl.prepare_filename(info)
                    first_name = first_name or task._expected_name
                    if task._covers is None:
                        task._covers = self._cover_files(task)
                    job = copy.deepcopy(info)
                    for host in pick_fast_urls(job, [fid for fid, _ in task.option.streams], ydl):
                        self.log('info', f'[任务{task.id}] 已选用较快的下载节点 {host}')
                    result = ydl.process_ie_result(job, download=True)
                path = (result.get('requested_downloads') or [{}])[0].get('filepath') or result.get('filepath')
                if path:
                    task.filepath = path
                task.retry = ''
                if task.live:
                    task.note = '' if task.ended else LIVE_CUT if time.monotonic() - t0 > 20 else LIVE_REFUSED
                else:
                    task.note = task._frag.note(task.video.duration or info.get('duration'))
                if task.note and not task.live:
                    self.log('warning', f'[任务{task.id}] {task.note}（跳过的分片：'
                                        f'{"、".join(str(n) for _s, n in sorted(task._frag.missing))}）')
                self._drop_old_partials(task, first_name)
                if info.get('extractor_key') == 'Twitter' and task.filepath.lower().endswith('.mp4'):
                    from . import extractors
                    if extractors.fix_mp4_ctts(task.filepath):
                        self.log('info', f'[任务{task.id}] 已修正 X 视频文件里的一处格式错误（不改的话安卓手机的相册放不了）')
                if task.option.convert == 'gif':
                    self._make_gif(task)
                self._download_extras(task, logger)
                self._finish(task, logger.already_downloaded and not (resumed or locked or reparsed))
                return
            except y.DownloadCancelled:
                break
            except Exception as e:  # noqa: BLE001 - 任何异常都要回到界面
                error = e
                # 直播录好了、只是没能转成 MP4：TS 一样能放，不能算失败（没法重录）。正好断开时点了「结束录制」的也算
                if task.live and task._stop != 'cancel' and _file_size(task._expected_name):
                    self.log('warning', f'[任务{task.id}] 录好的直播没有转成 MP4：{e}')
                    try:
                        os.remove(os.path.splitext(task._expected_name)[0] + '.mp4')        # 转了一半的，放不了
                    except OSError:
                        pass
                    task.filepath, task.note = task._expected_name, '没能转成 MP4，存成了 .ts 文件（PotPlayer、VLC 能放）'
                    self._finish(task)
                    return
                if task._stop:
                    break
                # 只是封面嵌入失败时视频本身已经下好了，不算失败
                if 'Thumbnail' in str(e) and task.filepath and os.path.exists(task.filepath):
                    self.log('warning', f'[任务{task.id}] 封面嵌入失败（视频已下载）：{e}')
                    self._finish(task)
                    return
            text = str(error)
            # 文件被别的程序短暂占着（杀毒软件在检查刚写完的文件之类）：等一下再试，已经下好的部分不会重下
            if locked < 2 and self._LOCKED_RE.search(text):
                locked += 1
                self.log('warning', f'[任务{task.id}] 文件被别的程序占用，{3 * locked} 秒后重试：{text[:160]}')
                if self._wait(task, 3 * locked):
                    break
                continue
            if task.downloaded > mark:
                idle = 0
            mark = task.downloaded
            if (isinstance(error, y.DownloadError) or fastdl.PAGE_TEXT in text) and self._EXPIRED_RE.search(text) and info.get('webpage_url'):
                if _sniffed(info):
                    # 网页里找到的地址：webpage_url 是网页本身，拿它重新解析没有用，要回到网页重新找一次
                    # （只是某几片没有的话，先跳过它们试试：下面的 can_skip）
                    if not task._frag.can_skip():
                        task.status = FAILED
                        task.error, task.error_raw = '下载地址可能已经过期：回到网页重新找一次视频（重新嗅探）', text
                        task.speed, task.eta = 0, None
                        return
                elif idle < self.REPARSE_IDLE and reparsed < self.REPARSE_MAX:
                    idle += 1
                    reparsed += 1
                    self.log('warning', f'[任务{task.id}] 下载地址可能已过期，重新解析后接着下'
                                        f'（第 {reparsed} 次）：{text[:160]}')
                    try:
                        info = self._reparse(task, info, logger)
                    except Exception as e:  # noqa: BLE001
                        error = e
                        if task._stop:
                            break
                    else:
                        if task._stop:
                            break
                        continue
            if isinstance(error, y.DownloadError) and task._frag.can_skip():
                # 就差这几片一直下不下来（拿新地址试过了，或者是网页里找到的地址、没法换）：再来一轮，还是不行就跳过它们，把视频下完
                self.log('warning', f'[任务{task.id}] 分片 {task._frag.dead_text()} 一直下不下来，再试一次，'
                                    f'还是不行就跳过：{text[:160]}')
                continue
            task.status = FAILED
            task.retry = ''
            task.error, task.error_raw = friendly_error(error, task.video.url)
            task.speed, task.eta = 0, None
            return
        # 被暂停或取消
        if task._stop == 'cancel':
            task.status = CANCELED
            self._cleanup_partial(task)
            self._drop_old_partials(task, first_name)
        else:
            task.status = PAUSED
        task.speed, task.eta = 0, None

    GALLERY_WORKERS = 4

    def _download_gallery(self, task):
        """图文：几张图同时下（不经过 yt-dlp 的格式选择），存进以标题命名的文件夹（只有一张图时直接存成一个文件）。
        已经下好的跳过：暂停后继续 = 接着下还没下的；取消 = 删掉这次下的。"""
        info = task.video.info
        s = self.get_settings()
        logger = _Logger(self.log, f'[任务{task.id}] ')
        jobs = gallery_files(info, task.option.format == 'gallery+live', task.pick, s.codec_preference)
        if not jobs:
            task.status, task.error, task.error_raw = FAILED, '这个图文里没有找到图片', ''
            return
        site_cookies_fresh(info.get('webpage_url') or task.video.url, self.log)
        lock = threading.Lock()
        got = {'bytes': 0, 'done': 0, 'new': 0, 'last': 0.0}
        created, errors, pending = [], [], []
        t0 = time.monotonic()
        try:
            with new_ydl(base_options(s, logger)) as ydl:
                paths, target = gallery_paths(ydl, info, task.video.title, self._outtmpl(task, s), jobs)
                task._expected_name = target
                for job, path in zip(jobs, paths):
                    have = '' if task.overwrite else existing_variant(path, video=job[4])
                    if have:
                        got['bytes'] += _file_size(have)
                        got['done'] += 1
                    else:
                        pending.append((job, path))
                os.makedirs(os.path.dirname(paths[0]), exist_ok=True)

                def report(force=False):
                    now = time.monotonic()
                    if not force and now - got['last'] < 0.25:
                        return
                    got['last'] = now
                    n = len(jobs)
                    task.progress = got['done'] / n
                    task.downloaded = got['bytes']
                    task.total = int(got['bytes'] * n / got['done']) if got['done'] else 0
                    task.speed = int(got['new'] / max(now - t0, 0.5))
                    task.stage = f'{got["done"]}/{n} 个文件'
                    self.on_update(task)

                def on_bytes(k):
                    with lock:
                        got['bytes'] += k
                        got['new'] += k
                    report()

                def one(job, path):
                    _i, urls, headers, _ext, _live = job
                    _n, final = fetch_file(ydl, urls, headers, path, on_bytes, lambda: bool(task._stop))
                    with lock:
                        got['done'] += 1
                        created.append(final)
                    report()

                report(force=True)
                if pending:
                    with ThreadPoolExecutor(max_workers=self.GALLERY_WORKERS, thread_name_prefix=f'gal-{task.id}') as pool:
                        futures = [pool.submit(one, job, path) for job, path in pending]
                        for fut in futures:
                            try:
                                fut.result()
                            except _Stopped:
                                pass
                            except Exception as e:  # noqa: BLE001 - 一张失败不影响别的，最后一起报
                                errors.append(e)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
        task.speed, task.eta = 0, None
        if task._stop:
            for _job, p in pending:         # 下了一半的那几张（图片小，下次从头下）
                try:
                    os.remove(p + '.part')
                except OSError:
                    pass
            if task._stop == 'cancel':
                for p in created:           # 取消：这次下的删掉，文件夹空了也删掉
                    try:
                        os.remove(p)
                    except OSError:
                        pass
                if task._expected_name and os.path.isdir(task._expected_name):
                    try:
                        os.rmdir(task._expected_name)
                    except OSError:
                        pass
                task.status = CANCELED
            else:
                task.status = PAUSED
            return
        if errors:
            msg, raw = friendly_error(errors[0], task.video.url)
            task.status = FAILED
            task.error = f'{len(errors)} 个文件下载失败：{msg}（点重试会接着下没下好的）' if got['done'] else msg
            task.error_raw = raw
            self.log('warning', f'[任务{task.id}] 图文有 {len(errors)} 个文件下载失败：{raw[:200]}')
            return
        task.filepath = task._expected_name
        if len(jobs) == 1:      # 只有一个文件：扩展名可能按真实格式改过
            task.filepath = (created[0] if created else existing_variant(task.filepath, video=jobs[0][4])) \
                or task.filepath
        task.progress, task.stage = 1.0, ''
        task.downloaded = task.total = got['bytes']
        task.status = DONE if got['new'] or not got['done'] else EXISTS
        self.log('info', f'[任务{task.id}] 图文已保存 {len(jobs)} 个文件 → {task.filepath}')

    def _reparse(self, task, old, logger):
        """直链过期：用原网址重新解析，换上新的下载地址。标题、作者、ID 这些沿用原来的（见 _IDENTITY_KEYS）：
        文件名不变，才能接着已经下了一半的 .part 下。新地址也给字幕、弹幕、封面用。"""
        y = yt()
        url = old['webpage_url']
        settings = self.get_settings()
        ensure_js_runtime(url, settings, None, self.log)
        opts = base_options(settings, logger)
        if getattr(task, 'agent_id', ''):
            opts['vd_public_only'] = True
        opts['writesubtitles'] = True      # 和解析时一样把字幕 / 弹幕列表也取回来（不会下载）

        def again(text):
            task.retry = text
            self.on_update(task)
            return not task._stop
        new = y.YoutubeDL.sanitize_info(extract(opts, url, log=self.log, again=again), True)
        if new.get('_type') == 'playlist' or not (new.get('formats') or new.get('url')):
            raise y.DownloadError(f'重新解析 {url} 没有拿到下载地址')
        new.update({k: old[k] for k in _IDENTITY_KEYS if k in old})
        task.video.info = new
        return new

    @staticmethod
    def _wait(task, seconds):
        """等几秒（随时可以暂停 / 取消）。返回 True 表示等的时候被暂停或取消了"""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if task._stop:
                return True
            time.sleep(0.2)
        return bool(task._stop)

    @staticmethod
    def _finish(task, exists=False):
        task.progress, task.speed, task.eta, task.stage = 1.0, 0, None, ''
        size = _file_size(task.filepath)
        if size:
            # 显示实际的文件大小：清晰度选项里的大小只是预估，片段任务的预估更是整个视频的
            task.downloaded = task.total = size
        task.status = EXISTS if exists else DONE

    def _download_extras(self, task, logger):
        """字幕和弹幕单独下载：失败只记警告，不影响已经下好的视频。"""
        s = self.get_settings()
        info = task.video.info
        if task.option.kind == 'image' or not task.filepath:
            return
        mode = getattr(task, 'subtitle_mode', None)
        save_subs = task.save_subs and (mode is not None or s.save_subs)
        human, autos = pick_subtitles(info, mode or s.sub_langs) if save_subs and not task.section \
            else ([], [])
        want_dm = s.save_danmaku and task.save_danmaku and has_danmaku(info)
        if not (human or autos or want_dm):
            return
        task.status, task.stage = MERGING, '下载字幕/弹幕'
        self.on_update(task)
        base = os.path.splitext(task.filepath)[0]
        opts = base_options(s, logger)
        if getattr(task, 'agent_id', ''):
            opts['vd_public_only'] = True
        opts.update({
            'skip_download': True, 'writesubtitles': True, 'writeautomaticsub': bool(autos),
            'subtitleslangs': human + autos + (['danmaku'] if want_dm else []),
            'subtitlesformat': 'srt/best', 'ignoreerrors': True, 'overwrites': True,
            'format': task.option.format,
            'outtmpl': {'default': base.replace('%', '%%') + '.%(ext)s'},
        })
        try:
            with new_ydl(opts) as ydl:
                ydl.process_ie_result(copy.deepcopy(fix_hls_subs(ydl, info, human, task.option)), download=True)
        except Exception as e:  # noqa: BLE001
            self.log('warning', f'[任务{task.id}] 字幕/弹幕下载失败：{e}')
        got = [lang for lang in human + autos
               if glob.glob(glob.escape(f'{base}.{lang}.') + '*')]
        if got:
            self.log('info', f'[任务{task.id}] 已保存字幕：' + '、'.join(sub_name(lang, lang in autos) for lang in got))
        xml = base + '.danmaku.xml'
        if os.path.exists(xml):
            fmt = next((f for f in info.get('formats') or [] if f.get('format_id') == task.option.streams[0][0]),
                       info) if task.option.streams else info
            try:
                n = danmaku.convert_file(xml, base + '.danmaku.ass', fmt.get('width'), fmt.get('height'),
                                         section=task.section, area=s.danmaku_area)
                task.danmaku_xml = self._stash_danmaku_xml(xml, base, task.section)
                self.log('info', f'[任务{task.id}] 已保存弹幕 {n} 条 → {os.path.basename(base)}.danmaku.ass')
            except Exception as e:  # noqa: BLE001
                self.log('warning', f'[任务{task.id}] 弹幕转换失败（保留原始 XML）：{e}')
        task.extras = got + (['danmaku'] if os.path.exists(base + '.danmaku.ass') else [])
        if 'danmaku' in task.extras and s.burn_danmaku and task.option.kind == 'video':
            self._burn_danmaku(task, base, s)
        if got and s.embed_subs and task.option.kind == 'video':
            self._embed_subs(task, got, autos)
        task.stage = ''

    # MKV 不嵌：它的封面是附件，重新封装后会变成一条普通的画面轨道（合并出来的都是 MP4，MKV 只有个别网站直接给）
    _SUB_CODEC = {'.mp4': 'mov_text', '.m4v': 'mov_text', '.mov': 'mov_text', '.webm': 'webvtt'}
    # 播放器认的是三个字母的语言代码
    _LANG3 = {'zh': 'chi', 'ai-zh': 'chi', 'en': 'eng', 'ja': 'jpn', 'ko': 'kor', 'fr': 'fre', 'de': 'ger', 'es': 'spa', 'ru': 'rus',
              'pt': 'por', 'it': 'ita', 'ar': 'ara', 'th': 'tha', 'vi': 'vie', 'id': 'ind'}

    def _embed_subs(self, task, langs, autos):
        """把下载好的字幕放进视频文件（不重新编码），放好后删掉单独的字幕文件；失败时字幕文件原样留着。
        第一条（中文优先，见 pick_subtitles）设为默认，播放器打开就显示。"""
        from .proc_job import run_ffmpeg
        ff = os.path.join(ffmpeg_dir() or '', 'ffmpeg.exe')
        videos = [p for p in dict.fromkeys((task.filepath, task.burned_path)) if p and os.path.isfile(p)]
        bases = [os.path.splitext(p)[0] for p in videos]
        files = []                      # 字幕文件和其中一个视频同名（只留弹幕版时已经改成和弹幕版同名）
        for lang in langs:
            hit = next((p for b in bases for p in glob.glob(glob.escape(f'{b}.{lang}.') + '*')), None)
            if hit:
                files.append((lang, hit))
        videos = [p for p in videos if os.path.splitext(p)[1].lower() in self._SUB_CODEC]
        if not files or not videos or not os.path.isfile(ff):
            return
        task.stage = '把字幕放进视频'
        self.on_update(task)
        try:
            for path in videos:
                stem, ext = os.path.splitext(path)
                tmp = f'{stem}.temp{ext}'
                cmd = [ff, '-hide_banner', '-v', 'error', '-y', '-i', path]
                for _, f in files:
                    cmd += ['-i', f]
                cmd += ['-map', '0:v', '-map', '0:a?']      # 视频（连同嵌在里面的封面）和声音；以前放过的字幕不要，免得重复
                for i in range(len(files)):
                    cmd += ['-map', str(i + 1)]
                cmd += ['-c', 'copy', '-c:s', self._SUB_CODEC[ext.lower()]]
                for i, (lang, _) in enumerate(files):
                    base = _lang_key(lang[:-5] if lang.endswith('-orig') else lang)
                    name = sub_name(lang, lang in autos)
                    code = self._LANG3.get(base) or self._LANG3.get(base.split('-')[0]) or 'und'
                    cmd += [f'-metadata:s:s:{i}', f'language={code}', f'-metadata:s:s:{i}', f'title={name}',
                            f'-metadata:s:s:{i}', f'handler_name={name}', f'-disposition:s:{i}', '0' if i else 'default']
                try:
                    run_ffmpeg([*cmd, '-strict', 'unofficial', '-movflags', '+faststart', tmp], should_stop=lambda: bool(task._stop))
                    os.replace(tmp, path)
                finally:
                    if os.path.exists(tmp):
                        os.remove(tmp)
        except InterruptedError:
            raise yt().DownloadCancelled() from None
        except Exception as e:  # noqa: BLE001 - 放不进去就留着单独的字幕文件
            self.log('warning', f'[任务{task.id}] 字幕没能放进视频，保留单独的字幕文件：{e}')
            return
        for _, f in files:
            try:
                os.remove(f)
            except OSError:
                pass
        task.subs_embedded = True
        self.log('info', f'[任务{task.id}] 字幕已放进视频文件：{"、".join(sub_name(x, x in autos) for x, _ in files)}')

    def _make_gif(self, task):
        """X 的动图：把下载下来的 MP4 转成 GIF，转好后删掉 MP4（想要 MP4 的可以选「MP4 视频」）"""
        from . import gif
        src = task.filepath
        out = os.path.splitext(src)[0] + '.gif'
        task.status, task.stage = MERGING, '转成 GIF'
        task.speed, task.eta = 0, None
        self.on_update(task)
        t0 = time.monotonic()
        try:
            w, h, size, task.note = gif.make(os.path.join(ffmpeg_dir() or '', 'ffmpeg.exe'), src, out, task.option.limit,
                                             should_stop=lambda: bool(task._stop))
        except InterruptedError:
            if task._stop == 'cancel':
                os.remove(src)
            raise yt().DownloadCancelled() from None
        self.log('info', f'[任务{task.id}] 已转成 GIF：{w}×{h}，{fmt_size(size)}，用时 {time.monotonic() - t0:.1f} 秒')
        task.filepath = out
        try:
            os.remove(src)
        except OSError as e:
            self.log('warning', f'[任务{task.id}] 没删掉转换前的 MP4：{e}')
        task.stage = ''

    def _burn_danmaku(self, task, base, s):
        """生成「弹幕版」：弹幕画进视频并升到 60/120 帧，VLC 等任何播放器里都和网页版一样顺滑。"""
        out = f'{base}{BURNED_MARK}.mp4'
        if os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(task.filepath) and not task.overwrite:
            task.burned_path = out
            task.extras.append('burned')
            return
        ff = os.path.join(ffmpeg_dir() or '', 'ffmpeg.exe')
        if not os.path.isfile(ff):
            return
        fps = s.danmaku_fps if s.danmaku_fps in (60, 120) else 60
        if fps > 60 and s.danmaku_4k_60:
            # 4K 120 帧：软件编码非常慢，而且生成的是 H.264 Level 6，很多手机、电视的硬件解码器放不了
            fmt = next((f for f in task.video.info.get('formats') or []
                        if task.option.streams and f.get('format_id') == task.option.streams[0][0]), task.video.info)
            if min(fmt.get('width') or 0, fmt.get('height') or 0) >= 2160:
                fps = 60
                self.log('info', f'[任务{task.id}] 4K 视频的弹幕版按 60 帧生成：4K 120 帧编码非常慢，生成的文件很多手机、电视也放不了'
                                 '（想要 120 帧可以在 设置 → 字幕与弹幕 里关掉「4K 视频的弹幕版最高 60 帧」）')
        task.stage = f'弹幕版{fps}帧'
        self.on_update(task)
        last = [0.0]

        def progress(p):
            now = time.monotonic()
            if now - last[0] >= 0.3:
                last[0] = now
                task.stage = f'弹幕版{fps}帧 {p * 100:.0f}%'
                self.on_update(task)
        t0 = time.monotonic()
        try:
            dur = (task.section[1] - task.section[0]) if task.section else task.video.info.get('duration')
            danmaku.burn(ff, task.filepath, base + '.danmaku.ass', out, fps=fps,
                         duration=dur, on_progress=progress,
                         should_stop=lambda: bool(task._stop))
            task.burned_path = out
            task.extras.append('burned')
            self.log('info', f'[任务{task.id}] 已生成弹幕版（{fps}帧，用时 {time.monotonic() - t0:.0f} 秒）→ '
                             f'{os.path.basename(out)}')
            if not s.keep_original:
                self._keep_only_burned(task, base, out)
        except InterruptedError:
            raise yt().DownloadCancelled()
        except Exception as e:  # noqa: BLE001 - 弹幕版失败不影响原视频
            self.log('warning', f'[任务{task.id}] 生成弹幕版失败：{e}')

    DANMAKU_DIR = '弹幕数据'

    @classmethod
    def _stash_danmaku_xml(cls, xml, base, section=None):
        """原始弹幕数据单独存到视频旁边的「弹幕数据」文件夹（文件名与视频相同），留给以后的播放器做弹幕开关。
        片段任务只保留片段时间内的弹幕，并把时间平移到从 0 开始，和片段视频对齐。"""
        folder = os.path.join(os.path.dirname(base), cls.DANMAKU_DIR)
        os.makedirs(folder, exist_ok=True)
        target = os.path.join(folder, os.path.basename(base) + '.xml')
        if section:
            danmaku.write_xml_section(xml, target, section)
            os.remove(xml)
        else:
            os.replace(xml, target)
        return target

    def _keep_only_burned(self, task, base, out):
        """只保留弹幕版：删掉原视频和外挂弹幕，字幕改名配给弹幕版（播放器才会自动加载）。"""
        new_base = os.path.splitext(out)[0]
        for path in (task.filepath, base + '.danmaku.ass'):
            try:
                os.remove(path)
            except OSError:
                pass
        for sub in glob.glob(glob.escape(base) + '.*.srt') + glob.glob(glob.escape(base) + '.*.vtt'):
            try:
                os.replace(sub, new_base + sub[len(base):])
            except OSError:
                pass
        if task.danmaku_xml and os.path.exists(task.danmaku_xml):
            # 弹幕数据跟着改名，和弹幕版视频同名
            new_xml = os.path.join(os.path.dirname(task.danmaku_xml), os.path.basename(new_base) + '.xml')
            try:
                os.replace(task.danmaku_xml, new_xml)
                task.danmaku_xml = new_xml
            except OSError:
                pass
        task.filepath = out
        self.log('info', f'[任务{task.id}] 已删除原视频，只保留弹幕版（原始弹幕数据在「{self.DANMAKU_DIR}」文件夹）')

    def _stalled(self, task):
        """一点数据都没有了，正在重新连接：在卡片上说一声，不然像是软件卡住了。来了数据 _on_progress 会去掉"""
        task.retry, task.speed, task.eta = '网络没有反应，正在重新连接', 0, None
        self.on_update(task)

    def _on_progress(self, task, d):
        if task._stop and task._stop != 'finish':
            raise yt().DownloadCancelled()
        status = d.get('status')
        fid = (d.get('info_dict') or {}).get('format_id') or '?'
        if status == 'downloading':
            if task.status == MERGING:      # 下载前的封面转换等结束后回到「下载中」
                task.status, task.stage = RUNNING, ''
            done = d.get('downloaded_bytes') or 0
            total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
            if done > task._stream_progress.get(fid, (0, 0))[0]:
                task._last_data, task.retry = time.monotonic(), ''
            task._stream_progress[fid] = (done, total)
            task.speed = d.get('speed') or 0
            task.eta = d.get('eta')
            if task.live:
                task.recorded = d.get('vd_seconds') or task.recorded
        elif status == 'finished':
            total = d.get('total_bytes') or d.get('downloaded_bytes') or 0
            task._stream_progress[fid] = (total, total)
        else:
            return
        if task.live:
            task._expected_name = d.get('filename') or task._expected_name      # 实际写的是 .ts，和解析时算的名字不一样
        self._recalc(task)
        now = time.monotonic()
        if status == 'finished' or now - getattr(task, '_last_emit', 0) >= 0.25:
            task._last_emit = now
            self.on_update(task)

    @staticmethod
    def _recalc(task):
        streams = task.option.streams or [('?', 0)]
        prog = task._stream_progress
        # 片段任务：清晰度选项里的预估大小是整个视频的，按片段的长短折算
        scale = task.estimated_size() / task.option.size if task.section and task.option.size else 1
        pairs = [(prog.get(fid, (0, 0))[0], prog.get(fid, (0, 0))[1] or int(est * scale)) for fid, est in streams]
        together = bool(prog) and not any(fid in prog for fid, _ in streams)
        if together:
            # 进度里的格式编号和清晰度选项里的对不上：片段下载时 ffmpeg 一次下完音视频（编号是「视频+音频」），
            # 或者只有一路、编号写法不同。直接用进度里报的
            pairs = list(prog.values())
        done_sum = sum(d for d, _ in pairs)
        total_sum = sum(t for _, t in pairs)
        if all(t for _, t in pairs):
            now = min(done_sum / total_sum, 1.0)
        else:
            now = sum(min(d / t, 1.0) if t else 0 for d, t in pairs) / len(pairs)
        # HLS / DASH 的总大小是边下边估的，算出来的百分比会来回跳：数据没变少就不往回退（从头重下时数据会变少，照实写）
        task.progress = max(now, task.progress) if done_sum >= task.downloaded else now
        task.downloaded, task.total = done_sum, total_sum
        if len(streams) > 1 and not together:
            idx = max(1, sum(1 for fid, _ in streams if fid in task._stream_progress))
            task.stage = f'{"视频" if idx == 1 else "音频"} {idx}/{len(streams)}'
        elif not task.live:
            task.stage = ''

    # 后处理器名字是 yt-dlp 的 pp_key()（类名去掉 FFmpeg 前缀和 PP 后缀）
    _PP_NAMES = {'Merger': '合并音视频', 'ExtractAudio': '转换音频', 'FixupM3u8': '修复封装',
                 'FixupDuplicateMoov': '修复封装', 'FixupStretched': '修复封装', 'FixupTimestamp': '修复封装',
                 'VideoConvertor': '转换格式', 'VideoRemuxer': '转换格式', 'EmbedThumbnail': '写入封面'}
    # 下载开始前就会跑、而且很快的后处理器：只显示阶段，不改状态
    _PRE_DL_PPS = {'ThumbnailsConvertor', 'MoveFiles'}

    def _on_postprocess(self, task, d):
        pp = d.get('postprocessor') or ''
        if pp in self._PRE_DL_PPS:
            return
        if d.get('status') == 'started':
            task.status = MERGING
            task.stage = self._PP_NAMES.get(pp, '处理中')
            task.speed, task.eta = 0, None
            self.on_update(task)
        elif d.get('status') == 'finished':
            path = (d.get('info_dict') or {}).get('filepath')
            if path:
                task.filepath = path

    @staticmethod
    def _cover_files(task):
        """和视频同名的图片（嵌进视频里用的封面，下载视频之前先存成单独的文件）"""
        base = os.path.splitext(task._expected_name)[0] if task._expected_name else ''
        return {p for x in ('jpg', 'jpeg', 'png', 'webp') for p in glob.glob(f'{glob.escape(base)}.{x}')} if base else set()

    def _cleanup_partial(self, task):
        base = os.path.splitext(task._expected_name)[0] if task._expected_name else ''
        if not base:
            return
        esc = glob.escape(base)
        left = [p for pattern in (esc + '*.part', esc + '*.part-Frag*', esc + '*.ytdl', esc + '.f*.*', esc + '.temp.*',
                                  esc + '*.part.vdstate*') for p in glob.glob(pattern)]
        if task._covers is not None:
            left += self._cover_files(task) - task._covers
        if task.live:
            left.append(task._expected_name)        # 录直播时直接写成最后的文件，没有 .part
        for p in left:
            try:
                os.remove(p)
            except OSError:
                pass

    def _drop_old_partials(self, task, old_name):
        """重新解析后文件名变了：旧名字下了一半的临时文件续不上了，删掉（不然几 GB 的 .part 一直留在下载文件夹里）。
        只删这个任务自己的临时文件：旧名字的 .part / .ytdl / .temp，和这个任务各路格式的「.f编号」文件"""
        base = os.path.splitext(old_name)[0] if old_name else ''
        if not base or base == os.path.splitext(task._expected_name or '')[0]:
            return
        esc = glob.escape(base)
        # 旧名字后面紧跟「.」：「标题 2.mp4.part」这类别的视频的临时文件不会被当成这个任务的
        patterns = [esc + '.*.part', esc + '.*.part-Frag*', esc + '.*.ytdl', esc + '.temp.*', esc + '.*.part.vdstate*']
        patterns += [esc + '.f' + glob.escape(fid) + '.*' for fid in set(_stream_ids(task.option))]
        removed = 0
        for pattern in patterns:
            for p in glob.glob(pattern):
                try:
                    os.remove(p)
                    removed += 1
                except OSError:
                    pass
        if removed:
            self.log('info', f'[任务{task.id}] 文件名变了，删掉了旧名字下了一半的 {removed} 个临时文件')

    def running_count(self):
        return sum(1 for t in self.tasks if t.status in (RUNNING, MERGING))
