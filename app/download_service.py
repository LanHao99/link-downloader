"""手动和协同任务共用的选质、去重、任务构造及入队规则。"""
import ipaddress
import os
import re
import socket
import urllib.parse

from . import core, logsafe
from .history import video_key

ACTIVE = (core.QUEUED, core.RUNNING, core.MERGING, core.PAUSED)
# 用户系统代理使用合成地址时，限于可识别的公开站点。
PUBLIC_SITES = ('bilibili.com', 'b23.tv', 'bili2233.cn', 'youtube.com', 'youtu.be', 'youtube-nocookie.com',
                'douyin.com', 'kuaishou.com', 'x.com', 'twitter.com', 'tiktok.com', 'instagram.com',
                'xiaohongshu.com', 'xhslink.com', 'weibo.com', 'vimeo.com', 'mdn.mozilla.net',
                'developer.mozilla.org', 'w3.org', 'w3schools.com', 'wikimedia.org',
                'bilivideo.com', 'bilivideo.cn', 'hdslb.com', 'biliapi.net', 'googlevideo.com',
                'youtubei.googleapis.com', 'ytimg.com', 'twimg.com', 'cdninstagram.com', 'vimeocdn.com',
                'douyinvod.com', 'douyinpic.com', 'byteimg.com', 'xhscdn.com', 'tiktokcdn.com')
MEDIA_EXTENSIONS = {'mp4', 'webm', 'mkv', 'mov', 'flv', 'm4v', 'ts', 'avi', '3gp', 'm3u8', 'mpd', 'm4s'}


def safe_text(text):
    return re.sub(r'https?://\S+', '[链接]', logsafe.redact(str(text or '')), flags=re.I).strip()[:160]


def site_name(url):
    if not isinstance(url, str) or len(url) > 4096 or re.search(r'[\s\\\x00-\x1f]', url):
        raise ValueError('invalid_url')
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or '').strip('.').lower()
    if (parsed.scheme not in ('http', 'https') or parsed.username is not None or not host or len(host) > 253 or
            parsed.port not in (None, 80, 443) or '.' not in host or
            not re.fullmatch('[a-z0-9.-]+', host) or host.endswith(('.localhost', '.local', '.internal', '.lan'))):
        raise ValueError('invalid_url')
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not ip.is_global or ip.is_multicast:
            raise ValueError('private_address')
    return host


def check_public(url):
    host = site_name(url)
    known = any(host == s or host.endswith('.' + s) for s in PUBLIC_SITES)
    for row in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM):
        ip = ipaddress.ip_address(row[4][0])
        if not ip.is_global or ip.is_multicast:
            if known and ip in ipaddress.ip_network('198.18.0.0/15'):
                continue
            raise ValueError('private_address')


def public_director(ydl):
    """AI 实例使用独立的请求处理器。每次连接（包括重定向和媒体分片）都校验目标。"""
    from requests.exceptions import InvalidURL
    from yt_dlp.networking._requests import RequestsRH

    class PublicRH(RequestsRH):
        def _create_instance(self, *args, **kwargs):
            session = super()._create_instance(*args, **kwargs)
            original = session.send

            def send(request, **options):
                try:
                    check_public(request.url)
                except (ValueError, OSError) as exc:
                    raise InvalidURL('视频服务地址不可用，请核对网址或使用手动下载') from exc
                return original(request, **options)

            session.send = send
            return session

    return ydl.build_request_director([PublicRH])


def destination_path(root, name):
    if not isinstance(name, str) or (name and (
            not re.fullmatch(r'[\w ()（）.·-]{1,64}', name) or name.startswith('.') or
            name.rstrip(' .') != name or os.path.isreserved(name))):
        raise ValueError('invalid_destination')
    root = os.path.realpath(root)
    target = os.path.realpath(os.path.join(root, name))
    if os.path.commonpath([root, target]) != root:
        raise ValueError('invalid_destination')
    return target


def normalize_items(params, preview, root):
    item_keys = {'url', 'kind', 'max_short_edge', 'subtitles', 'destination'}
    if set(params) - item_keys - {'items', 'request_key', 'if_exists'}:
        raise ValueError('invalid_request')
    values = params.get('items')
    if values is None:
        values = [{'url': params.get('url')}]
    if not isinstance(values, list) or not 1 <= len(values) <= 10:
        raise ValueError('invalid_count')
    if params.get('if_exists', 'skip') != 'skip' or (params.get('url') and params.get('items')):
        raise ValueError('invalid_request')
    key = params.get('request_key')
    if key is not None and (not isinstance(key, str) or not key.strip() or len(key) > 128):
        raise ValueError('invalid_request_key')
    result = []
    for value in values:
        if not isinstance(value, dict) or value.get('kind', params.get('kind', 'video')) != 'video':
            raise ValueError('video_only')
        if set(value) - item_keys:
            raise ValueError('invalid_request')
        args = {**params, **value}
        url = value.get('url')
        site = site_name(url)
        cap = args.get('max_short_edge')
        if cap is not None and (type(cap) is not int or not 144 <= cap <= 8640):
            raise ValueError('invalid_resolution')
        subs = args.get('subtitles', 'default')
        if subs == ['zh']:
            subs = 'zh'
        if subs not in ('default', 'zh', 'all', 'zh_orig', 'off'):
            raise ValueError('invalid_subtitles')
        name = args.get('destination', '')
        destination_path(root, name)
        result.append(dict(url=url, site=site, cap=cap, subs=subs, dest=name, preview=preview))
    return result, key


def choose_option(options, preset, strict=False):
    if not options:
        return None
    if options[0].convert == 'gif' and not strict:
        return options[0]
    if preset == 'mp3':
        return next((o for o in options if o.convert == 'mp3'), options[0])
    if preset == 'audio':
        audio = [o for o in options if o.kind == 'audio']
        return (next((o for o in audio if o.convert == 'flac'), None) or
                next((o for o in audio if o.tag == '音频'), None) or (audio or options)[0])
    videos = [o for o in options if o.kind == 'video']
    if isinstance(preset, int):
        fit = [o for o in videos if o.res and o.res <= preset]
        if fit:
            return fit[0]
        if strict:
            return None
        if videos:
            return videos[-1]
    if strict:
        return videos[0] if videos else None
    return options[0]


def matches(task, video, option, pick):
    return (not task.section and task.pick == pick and task.option.format == option.format and
            video_key(task.video.info) == video_key(video.info))


def active_duplicate(manager, video, option, pick=None):
    return next((t for t in manager.tasks if t.status in ACTIVE and matches(t, video, option, pick)), None)


def enqueue(manager, settings, video, option, out_dir, *, agent_id='', control=False,
            subtitles='default', pick=None, cloud=False, overwrite=False, before_add=None):
    if active_duplicate(manager, video, option, pick):
        return None
    task = core.DownloadTask(video, option, out_dir, save_cover=settings.save_cover)
    task.pick = pick
    task.agent_id = agent_id
    task.manual_control = control
    task.overwrite = False if agent_id else overwrite
    task.cloud = False if agent_id else cloud
    task.save_danmaku = False if agent_id else settings.save_danmaku
    task.save_subs = settings.save_subs if subtitles == 'default' else subtitles != 'off'
    task.subtitle_mode = subtitles if subtitles not in ('default', 'off') else None
    if before_add:
        before_add(task)
    manager.add(task)
    return task
