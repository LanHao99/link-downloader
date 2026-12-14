"""Windows 离屏端到端测试。使用临时配置、FFmpeg 合成视频和只能访问本机的 HTTP 服务。"""
import asyncio
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@contextlib.contextmanager
def video_server(folder):
    video = folder / 'test.mp4'
    subprocess.run([ROOT / 'ffmpeg/ffmpeg.exe', '-loglevel', 'error', '-f', 'lavfi', '-i',
                    'testsrc2=size=480x270:rate=24', '-t', '12', '-c:v', 'mpeg4', '-b:v', '620k',
                    '-movflags', '+faststart', '-pix_fmt', 'yuv420p', video], check=True)
    content = video.read_bytes()
    requests = []

    class Files(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == '/redirect.mp4':
                self.send_response(302)
                self.send_header('Location', f'http://localhost:{self.server.server_port}/blocked.mp4')
                self.end_headers()
                return
            if self.path == '/delayed.mp4':
                time.sleep(0.8)
            if self.path == '/missing.mp4':
                self.send_error(404)
                return
            match = re.match(r'bytes=(\d+)-(\d*)', self.headers.get('Range', ''))
            start = int(match[1]) if match else 0
            end = min(int(match[2]) + 1, len(content)) if match and match[2] else len(content)
            requests.append((self.path, start))
            self.send_response(206 if match else 200)
            self.send_header('Content-Type', 'video/mp4')
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Content-Length', str(end - start))
            if match:
                self.send_header('Content-Range', f'bytes {start}-{end-1}/{len(content)}')
            self.end_headers()
            try:
                for i in range(start, end, 8192):
                    self.wfile.write(content[i:min(i + 8192, end)])
                    time.sleep(.06)
            except ConnectionError:
                pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Files)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}/', content, requests
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def run_test(folder, base, content, requests, make_client=None, capture=False):
    from app import desktop_profile
    desktop_profile.activate()
    from app import agent_pipe, config, core, download_service as service, gui, task_store
    assert Path(config.DATA).is_relative_to(folder)
    settings = config.Settings(download_dir=str(folder / 'files'), check_core_update=False,
                               check_app_update=False, tour_shown=True, hotkey='', notify_done=False,
                               notify_sound=False, auto_parse_clipboard=False, connections=1,
                               embed_cover=False, save_subs=False)
    legacy = {k: v for k, v in vars(settings).items() if not k.startswith(('mcp_', 'codex_'))}
    Path(config.CONFIG_PATH).write_text(json.dumps(legacy), encoding='utf8')
    assert Path(config.DATA) == folder / 'VideoDownloader'
    for bad in (base + 'video.mp4', 'file:///video.mp4', 'http://127.0.0.1/a',
                'http://localhost/a', 'https://u:p@example.org/vid.mp4'):
        try:
            service.site_name(bad)
        except ValueError:
            continue
        raise AssertionError(bad)
    for bad in ('../Downloads', 'D:\\', 'CON', 'a/b', '..', 'hidden.', 'a:b'):
        try:
            service.destination_path(settings.download_dir, bad)
        except ValueError:
            continue
        raise AssertionError(bad)
    opts = [core.QualityOption(str(x), str(x), str(x), 'video', x) for x in (2160, 1080, 480)]
    assert service.choose_option(opts, 720, strict=True).res == 480
    assert service.choose_option(opts, 360, strict=True) is None
    assert service.choose_option(opts, 360).res == 480
    for invalid in (dict(items=[]), dict(items=[{'url': 'https://example.org/a'}] * 11),
                    dict(url='https://example.org/a', if_exists='overwrite'),
                    dict(url='https://example.org/a', owner='manual'),
                    dict(url='https://example.org/a', kind='file')):
        try:
            service.normalize_items(invalid, False, settings.download_dir)
        except ValueError:
            continue
        raise AssertionError(invalid)
    print('PASS URL, destination, quality guards', flush=True)

    def fixture_url(url):
        if not url.startswith(base):
            raise ValueError('fixture_only')
        return '127.0.0.1'

    with (patch.object(service, 'check_public', fixture_url),
          patch.object(core, 'folder_cookies', side_effect=AssertionError('AI 读取了手动 Cookie')),
          core.new_ydl({'vd_public_only': True, 'quiet': True}) as ydl):
        from yt_dlp.networking.exceptions import RequestError
        try:
            ydl.urlopen(base + 'redirect.mp4')
        except RequestError:
            pass
        else:
            raise AssertionError('应当拦截重定向')
        assert not any(path == '/blocked.mp4' for path, _ in requests)
    print('PASS redirect and credential isolation', flush=True)

    errors = []
    def exception_hook(etype, value, tb):
        errors.append(value)
        sys.__excepthook__(etype, value, tb)

    app = gui.setup_app([])
    app.setQuitOnLastWindowClosed(False)
    if capture:
        from PySide6.QtGui import QFontDatabase
        for name in ('msyh.ttc', 'msyhbd.ttc'):
            QFontDatabase.addApplicationFont(str(Path(os.environ['WINDIR'], 'Fonts', name)))
    with (patch.object(service, 'site_name', fixture_url), patch.object(service, 'check_public', fixture_url),
          patch.object(gui.MainWindow, '_setup_tray', lambda w: setattr(w, 'tray', None)),
          patch.object(sys, 'excepthook', exception_hook), ThreadPoolExecutor(1) as pool):
        win = gui.MainWindow()
        win.show()
        client = None

        def wait(predicate, timeout=25):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                app.processEvents()
                if errors:
                    raise errors[0]
                if predicate():
                    return
                time.sleep(.01)
            raise AssertionError(([(t.video.title, t.status, t.error, t.downloaded) for t in win.manager.tasks],
                                  list(win.agent.cards.values()) if win.agent else [], [(r.url, r.state) for r in win.rows.values()]))

        def in_thread(fn, *a, **kw):
            future = pool.submit(fn, *a, **kw)
            wait(future.done, 75)
            return future.result()

        def call(method, **params):
            if client:
                return in_thread(client.call, method, **params)
            return in_thread(agent_pipe.call, method, params)

        def snapshot(name):
            if capture:
                win._refresh_status()
                app.processEvents()
                dest = ROOT / 'build'
                dest.mkdir(exist_ok=True)
                assert win.grab().save(str(dest / (name + '.png')))

        try:
            import codex_bridge
            from app import mcp_tools
            from PySide6.QtWidgets import QLabel
            app.processEvents()
            assert not win.settings.codex_enabled and win.agent is None
            assert win.windowTitle() == gui.APP_NAME and win.settings.download_dir == str(folder / 'files')
            assert not Path(agent_pipe.KEY_PATH).exists()
            assert win.history.conn.execute('PRAGMA user_version').fetchone()[0] == 9
            assert not win.history.conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'codex_%'").fetchall()
            assert not any(r[1] == 'origin' for r in win.history.conn.execute('PRAGMA table_info(downloads)'))
            win._open_settings('general')
            panel = win.settings_panel
            assert 'mcp' in panel.navs
            assert not any('MCP' in t.text() or 'Codex' in t.text() for t in panel.pages['general'].findChildren(QLabel))
            panel.navs['mcp'].click()
            wait(lambda: panel.pages['mcp'].isVisible())
            assert 'TCP' in panel.mcp_port.text()
            master, auto = panel._toggles['codex_enabled'], panel._toggles['codex_autostart']
            assert not master.isChecked() and not auto.isEnabled()
            assert not any(btn.isEnabled() for btn in panel.mcp_switches.values())
            assert set(panel.mcp_switches) == set(mcp_tools.TOOLS)
            assert call('list')['error'] == 'disabled'
            master.click()
            wait(lambda: win.agent and win.agent.server and win.agent.server.running, 4)
            assert '5 / 5' in panel.mcp_status.text() and auto.isEnabled()
            auto.click()
            assert not config.Settings.load().codex_autostart
            server = codex_bridge.create_server()

            def tools_available():
                return {t.name for t in asyncio.run(server.list_tools())}

            advertised = {'downloads_' + key for key in mcp_tools.TOOLS}
            assert tools_available() == advertised
            if capture:
                until = time.monotonic() + .25
                wait(lambda: time.monotonic() >= until)
                snapshot('mcp-settings')
                bar = panel.pages['mcp'].verticalScrollBar()
                bar.setValue(bar.maximum())
                snapshot('mcp-tools')
                bar.setValue(0)
            for method, switch in panel.mcp_switches.items():
                switch.click()
                assert config.Settings.load().mcp_disabled_tools == [method]
                assert tools_available() == advertised - {'downloads_' + method}
                assert call(method)['error'] == 'tool_disabled'
                assert win.agent.dispatch({'method': method, 'params': {}})['error'] == 'tool_disabled'
                switch.click()
            panel.mcp_switches['control'].click()
            master.click()
            assert not win.agent.server and not auto.isEnabled() and not tools_available()
            assert call('list')['error'] == 'disabled'
            master.click()
            assert not panel.mcp_switches['control'].isChecked()
            assert call('control')['error'] == 'tool_disabled'
            panel.mcp_switches['control'].click()
            assert win.agent.server.running and tools_available() == advertised
            sample = {'method': 'submit', 'params': {'url': base + 'sample.mp4'}}
            with patch.object(service, 'destination_path', side_effect=OSError):
                assert win.agent.dispatch(sample)['error'] == 'destination_unavailable'
            with patch.object(win.agent.book, 'submit', side_effect=OSError):
                assert win.agent.dispatch(sample)['error'] == 'storage_error'
            assert not win.agent.book.recent(1)
            print('PASS original defaults, separate MCP page, tool discovery, authorization and toggles', flush=True)
            if make_client:
                client = in_thread(make_client)
            report = call('list')
            assert report == {'jobs': []}, report
            panel.mcp_switches['submit'].click()
            assert call('submit', url=base + 'denied.mp4')['error'] == 'tool_disabled'
            assert call('list') == {'jobs': []}
            panel.mcp_switches['submit'].click()
            panel.close_panel()
            win._go('parse')
            win.composer.edit.setPlainText(base + 'manual.mp4')
            win._parse_input()
            wait(lambda: any(r.state == 'ok' and r.dl_btn for r in win.rows.values()))
            row = next(iter(win.rows.values()))
            row.dl_btn.click()
            wait(lambda: win.manager.tasks and win.manager.tasks[0].status == 'running')
            manual = win.manager.tasks[0]
            assert {'agent_id', 'manual_control', 'subtitle_mode'}.isdisjoint(task_store._snapshot([manual])[0])
            win.composer.edit.setPlainText('保留这段草稿')
            args = dict(url=base + 'codex.mp4', request_key='video-one', destination='示例', subtitles='off')
            reply = call('submit', **args)
            assert reply.get('state') == 'resolving', reply
            job, uid = reply['job_id'], reply['items'][0]['item_id']
            assert uid in win.agent_views or uid in win.agent.tasks
            assert call('submit', **args)['job_id'] == job
            assert call('submit', url=base + 'other.mp4', request_key='video-one')['error'] == 'request_key_conflict'
            assert win.composer.text() == '保留这段草稿' and win.page == 'parse'
            win._go('tasks')
            wait(lambda: uid in win.agent.tasks and win.agent.tasks[uid].downloaded > 0)
            ai = win.agent.tasks[uid]
            wait(lambda: ai.id in win.task_views and manual.id in win.task_views)
            assert manual.status == ai.status == 'running'
            assert win.task_views[manual.id].origin.text() == '手动'
            view = win.task_views[ai.id]
            assert view.origin.text() == 'AI · Codex' and view.take.isVisible()
            snapshot('shared-downloads')
            view.b1.click()
            wait(lambda: ai.status == 'paused')
            report = call('get', job_id=job)
            assert report['state'] == 'paused' and report['items'][0]['owner'] == 'user', report
            assert call('control', job_id=job, action='resume')['error'] == 'manual_control'
            assert view.take.text() == '交还 AI'
            snapshot('manual-takeover')
            print('PASS shared UI, preserved input, idempotency, pause and ownership', flush=True)
            duplicate = call('submit', url=base + 'manual.mp4')
            dup_id = duplicate['items'][0]['item_id']
            wait(lambda: win.agent.book.report(dup_id)['state'] != 'resolving')
            assert call('get', job_id=duplicate['job_id'])['state'] == 'duplicate'
            assert len(win.manager.tasks) == 2
            assert call('control', job_id=duplicate['job_id'], action='cancel').get('errors')
            assert not manual.manual_control
            wait(lambda: manual.status == 'done')
            wait(lambda: len(win.history.recent()) == 1)
            win._save_tasks()
            saved = task_store.load()
            assert len(saved) == 1 and saved[0].agent_id == uid and saved[0].manual_control
            win._really_quit = win._force_quit = True
            win.close()
            app.processEvents()
            win = gui.MainWindow()
            win.show()
            win._go('tasks')
            wait(lambda: win.agent.server and uid in win.agent.tasks)
            ai = win.agent.tasks[uid]
            wait(lambda: ai.id in win.task_views)
            report = call('get', job_id=job)
            assert report['state'] == 'paused' and report['items'][0]['item_id'] == uid
            assert call('control', job_id=job, action='resume')['error'] == 'manual_control'
            view = win.task_views[ai.id]
            view.take.click()
            assert not ai.manual_control
            assert 'error' not in call('control', job_id=job, action='resume')
            wait(lambda: ai.status == 'running')
            if client:
                closing, client = client, None
                in_thread(closing.close)
            wait(lambda: ai.status == 'done')
            wait(lambda: len(win.history.recent()) == 2)
            assert {h['origin'] for h in win.history.recent()} == {'manual', 'codex'}
            result = call('get', job_id=job)
            assert result['state'] == 'done', result
            assert Path(settings.download_dir, result['items'][0]['path']) == Path(ai.filepath)
            for task in (manual, ai):
                assert Path(task.filepath).read_bytes() == content, task.filepath
            assert any(path == '/codex.mp4' and n > 0 for path, n in requests)
            print('PASS restart, release, history, two identical files', len(content),
                  hashlib.sha256(content).hexdigest(), 'range', max(n for _, n in requests), flush=True)

            delayed = call('submit', url=base + 'delayed.mp4')
            delayed_id = delayed['items'][0]['item_id']
            win.agent_views[delayed_id].actions['pause'].click()
            assert call('control', job_id=delayed['job_id'], action='resume')['error'] == 'manual_control'
            win.agent_views[delayed_id].actions['cancel'].click()
            assert call('get', job_id=delayed['job_id'])['state'] == 'canceled'
            preview = call('inspect', url=base + 'preview.mp4')
            batch = call('submit', items=[{'url': base + 'codex.mp4', 'destination': '示例'},
                                          {'url': base + 'missing.mp4'}])
            wait(lambda: all(row['state'] != 'resolving' for row in win.agent.cards.values()))
            assert call('get', job_id=preview['job_id'])['state'] == 'ready'
            result = call('get', job_id=batch['job_id'])
            assert result['state'] == 'partial' and [r['state'] for r in result['items']] == ['exists', 'failed'], result
            time_end = time.monotonic() + 1
            wait(lambda: time.monotonic() > time_end)
            assert len(win.manager.tasks) == 1
            assert win.agent.book.report(delayed_id)['state'] == 'canceled'
            Path(ai.filepath).rename(folder / 'moved.mp4')
            assert call('get', job_id=job)['state'] == 'missing'
            win.settings.codex_enabled = False
            win.setting_changed('codex_enabled')
            win._save_settings()
            assert call('list')['error'] == 'disabled'
            print('PASS preview, cancel race, batch, missing file, disabled', flush=True)
        finally:
            if client:
                in_thread(client.close)
            win._force_quit = win._really_quit = True
            win.close()
            app.processEvents()


def main(make_client=None, capture=False):
    with (tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder,
          patch.dict(os.environ, APPDATA=folder, QT_QPA_PLATFORM='offscreen', NO_PROXY='localhost,127.0.0.1'),
          video_server(Path(folder)) as videos):
        run_test(Path(folder), *videos, make_client, capture)


if __name__ == '__main__':
    main(capture='--capture' in sys.argv)
