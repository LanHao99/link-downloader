"""沿用 Windows 应用数据目录。已有独立配对的源码环境继续使用原来的数据。"""
import os
import sys


def home():
    # MSIX 会把 Roaming 下新建的文件重定向至应用缓存，桌面进程和 Codex 需要同一份数据。
    return os.path.join(os.path.expanduser('~'), '.link-downloader')


def is_desktop():
    if os.name != 'nt':
        return False
    import ctypes
    buf = ctypes.create_unicode_buffer(260)
    ctypes.windll.shell32.SHGetFolderPathW(None, 0x001a, None, 0, buf)
    base = os.path.normcase(os.environ.get('APPDATA', ''))
    return bool(base) and base in (os.path.normcase(buf.value), os.path.normcase(home()))


def activate():
    if not getattr(sys, 'frozen', False) and is_desktop() and os.path.isfile(
            os.path.join(home(), 'VideoDownloader', 'codex.bin')):
        os.environ['APPDATA'] = home()
