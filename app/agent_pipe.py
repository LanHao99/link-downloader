"""同一 Windows 登录会话中的双向认证管道。一条连接承载一次 JSON 调用。"""
import hashlib
import hmac
import json
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from concurrent.futures import Future

from . import mcp_tools, secure_store

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(os.environ.get('APPDATA') or os.path.expanduser('~'), 'VideoDownloader')
KEY_PATH = os.path.join(DATA, 'codex.bin')
MAX_PACKET = 256 * 1024
log = logging.getLogger('app')


def pairing_key(create=False):
    key = secure_store.read(KEY_PATH)
    if create and not key:
        if not secure_store.available():
            raise RuntimeError('Windows 用户密钥不可用')
        key = secrets.token_bytes(32)
        secure_store.write(KEY_PATH, key)
    return key


def _name(key):
    return r'\\.\pipe\LinkDownloader.' + hashlib.sha256(key).hexdigest()[:32]


def _security():
    import pywintypes
    import win32api
    import win32con
    import win32security as sec
    token = sec.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        groups = sec.GetTokenInformation(token, sec.TokenGroups)
        sid = next(s for s, attr in groups if attr & 0xc0000000 == 0xc0000000)
    finally:
        token.Close()
    acl = sec.ACL()
    acl.AddAccessAllowedAce(sec.ACL_REVISION, win32con.GENERIC_READ | win32con.GENERIC_WRITE, sid)
    sa = pywintypes.SECURITY_ATTRIBUTES()
    sa.SECURITY_DESCRIPTOR.SetSecurityDescriptorDacl(True, acl, False)
    return sa


def _json(value):
    raw = json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()
    if len(raw) > MAX_PACKET - 32:
        raise ValueError('消息过大')
    return raw


def _read(handle, seconds=4):
    import win32file
    import win32pipe
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        _, available, _ = win32pipe.PeekNamedPipe(handle, 0)
        if available:
            if available > MAX_PACKET:
                raise ValueError('消息过大')
            return win32file.ReadFile(handle, MAX_PACKET)[1]
        time.sleep(0.01)
    raise TimeoutError('连接超时')


def _write(handle, data):
    import win32file
    win32file.WriteFile(handle, data)


def _send(handle, key, nonce, body):
    data = _json(body)
    _write(handle, hmac.digest(key, nonce + data, 'sha256') + data)


def _receive(handle, key, nonce, seconds):
    raw = _read(handle, seconds)
    if not hmac.compare_digest(raw[:32], hmac.digest(key, nonce + raw[32:], 'sha256')):
        raise ValueError('连接凭据无效')
    return json.loads(raw[32:])


def _open(name):
    import win32file
    import win32con
    return win32file.CreateFile(name, win32con.GENERIC_READ | win32con.GENERIC_WRITE, 0, None,
                                win32con.OPEN_EXISTING, 0x00100000, None)  # SECURITY_SQOS_PRESENT，匿名


class PipeServer:
    def __init__(self, post, dispatch):
        import win32pipe as pipe
        self.post = post
        self.dispatch = dispatch
        self.key = pairing_key(create=True)
        self.closed = threading.Event()
        self.handle = pipe.CreateNamedPipe(
            _name(self.key), pipe.PIPE_ACCESS_DUPLEX | 0x00080000,   # FILE_FLAG_FIRST_PIPE_INSTANCE
            pipe.PIPE_TYPE_MESSAGE | pipe.PIPE_READMODE_MESSAGE | pipe.PIPE_WAIT | pipe.PIPE_REJECT_REMOTE_CLIENTS,
            1, MAX_PACKET, MAX_PACKET, 5000, _security())
        self.thread = threading.Thread(target=self._listen, name='codex-pipe', daemon=True)
        self.thread.start()

    @property
    def running(self):
        return not self.closed.is_set() and self.thread.is_alive()

    def _dispatch(self, body, future):
        if self.closed.is_set() or not future.set_running_or_notify_cancel():
            return
        try:
            result = self.dispatch(body)
        except Exception:
            log.exception('协同下载请求失败')
            result = {'error': 'internal_error', 'message': '请在下载器内查看任务状态'}
        future.set_result(result)

    def _exchange(self):
        h = self.handle
        nonce = secrets.token_bytes(32)
        _write(h, nonce + hmac.digest(self.key, b'server' + nonce, 'sha256'))
        body = _receive(h, self.key, b'call' + nonce, 3)
        future = Future()
        self.post(lambda: self._dispatch(body, future))
        try:
            result = future.result(timeout=8)
        except TimeoutError:
            future.cancel()
            result = {'error': 'app_busy', 'message': '主窗口忙，请按原请求键重试'}
        try:
            _send(h, self.key, b'reply' + nonce, result)
        except ValueError:
            _send(h, self.key, b'reply' + nonce, {'error': 'response_too_large', 'message': '请减小查询条数'})
        _read(h, 1)  # 客户端确认已读，随后再断开

    def _listen(self):
        import pywintypes
        import win32pipe as pipe
        try:
            while not self.closed.is_set():
                try:
                    try:
                        pipe.ConnectNamedPipe(self.handle, None)
                    except pywintypes.error as e:
                        if e.winerror != 535:  # ERROR_PIPE_CONNECTED
                            raise
                    if not self.closed.is_set():
                        self._exchange()
                except (OSError, ValueError, pywintypes.error, RuntimeError) as exc:
                    if not self.closed.is_set():
                        log.debug('本机管道已断开 %s', type(exc).__name__)
                finally:
                    try:
                        pipe.DisconnectNamedPipe(self.handle)
                    except pywintypes.error:
                        pass
        finally:
            self.handle.Close()

    def stop(self):
        self.closed.set()
        try:
            _open(_name(self.key)).Close()
        except Exception:
            pass
        self.thread.join(timeout=0.15)


def _desktop_launcher():
    """请求当前 Windows 桌面打开本应用，下载窗口的生命周期独立于 MCP 客户端。"""
    import pythoncom
    from win32com.client import VARIANT, dynamic
    from win32com.shell import shell, shellcon
    windows = dynamic.Dispatch('Shell.Application').Windows()
    hwnd = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    desktop = windows.FindWindowSW(shellcon.CSIDL_DESKTOP, None, shellcon.SWC_DESKTOP, hwnd,
                                   shellcon.SWFO_NEEDDISPATCH)
    provider = desktop._oleobj_.QueryInterface(pythoncom.IID_IServiceProvider)
    browser = provider.QueryService(shell.SID_STopLevelBrowser, shell.IID_IShellBrowser)
    view = browser.QueryActiveShellView()
    folder = view.GetItemObject(shellcon.SVGIO_BACKGROUND, pythoncom.IID_IDispatch)
    return dynamic.Dispatch(folder).Application


def _start_app():
    import pythoncom
    from .desktop_profile import is_desktop
    python = os.path.join(os.path.dirname(sys.executable), 'pythonw.exe')
    args = [os.path.join(ROOT, 'main.py'), '--from-codex']
    if is_desktop():
        pythoncom.CoInitialize()
        try:
            _desktop_launcher().ShellExecute(python, subprocess.list2cmdline(args), ROOT, 'open', 1)
            return
        finally:
            pythoncom.CoUninitialize()
    # 便携目录、离屏测试需要继承当前进程的 APPDATA 和 Qt 环境。
    subprocess.Popen([python, *args], cwd=ROOT, close_fds=True,
                     creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)


def call(method, params):
    import pywintypes
    settings = mcp_tools.read_settings()
    key = pairing_key()
    if settings.get('codex_enabled') is not True or not key:
        return {'error': 'disabled', 'message': '请在下载器的设置 → MCP 中开启「启用 MCP」'}
    if not mcp_tools.enabled(settings, method):
        return {'error': 'tool_disabled', 'tool': 'downloads_' + method, 'message': '工具已在设置 → MCP 中关闭'}
    name = _name(key)
    end = time.monotonic() + 8
    started = False
    while True:
        try:
            handle = _open(name)
            break
        except pywintypes.error as exc:
            if exc.winerror not in (2, 231):
                return {'error': 'connection_denied'}
            if exc.winerror == 2 and not started:
                if method not in ('submit', 'inspect') or settings.get('codex_autostart') is not True:
                    return {'error': 'app_not_running', 'message': '请启动链接解析下载器'}
                try:
                    _start_app()
                except (OSError, AttributeError, pywintypes.error, pywintypes.com_error):
                    return {'error': 'launch_failed', 'message': 'Windows 未能启动下载器，请打开项目的启动.bat'}
                started = True
                end = time.monotonic() + 25
            if time.monotonic() > end:
                return {'error': 'app_not_ready', 'message': '请打开下载器，在设置 → MCP 中检查本机服务状态'}
            time.sleep(0.08)
    try:
        greeting = _read(handle)
        nonce = greeting[:32]
        if len(greeting) != 64 or not hmac.compare_digest(greeting[32:], hmac.digest(key, b'server' + nonce, 'sha256')):
            raise ValueError('服务身份验证失败')
        _send(handle, key, b'call' + nonce, {'method': method, 'params': params})
        answer = _receive(handle, key, b'reply' + nonce, 12)
        _write(handle, b'ok')
        return answer
    finally:
        handle.Close()
