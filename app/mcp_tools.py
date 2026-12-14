"""桌面设置和 stdio 服务共用的工具清单与权限。"""
import json
import os

TOOLS = {
    'inspect': ('预览视频', '查看标题、清晰度和估算大小'),
    'submit': ('提交下载', '将视频加入下载队列'),
    'get': ('查询任务', '按任务号查看进度和文件位置'),
    'list': ('列出任务', '查看最近的 AI 任务'),
    'control': ('控制任务', '暂停、继续、重试或取消。手动接管后 AI 只能查询'),
}

SERVER_NAME = 'link_downloader'


def enabled(settings, method):
    return (settings.get('codex_enabled') is True and method in TOOLS
            and method not in settings.get('mcp_disabled_tools', []))


def read_settings():
    """桥接进程只读开关，不启动 App 的数据导入与迁移。"""
    root = os.environ.get('APPDATA') or os.path.expanduser('~')
    try:
        with open(os.path.join(root, 'VideoDownloader', 'config.json'), encoding='utf-8') as f:
            settings = json.load(f)
        if isinstance(settings, dict) and isinstance(settings.get('mcp_disabled_tools', []), list):
            return settings
    except (ValueError, OSError):
        pass
    return {}


def command(python, script):
    def quote(value):
        return "'" + value.replace("'", "''") + "'"

    return f'codex mcp add {SERVER_NAME} -- {quote(python)} -B -X utf8 {quote(script)} mcp'
