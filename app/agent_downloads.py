"""Codex 请求在 Qt 主线程入队，解析和下载由 App 原有工作线程执行。"""
import logging
import os
import sqlite3

from PySide6.QtCore import QObject, Qt, Signal, Slot

from . import core, download_service as service, mcp_tools
from .download_book import DownloadBook

log = logging.getLogger('app')
FINISHED = ('done', 'exists', 'duplicate', 'canceled')
WAITING = ('resolving', 'paused', 'ready', 'failed', 'interrupted', 'needs_choice')


class AgentDownloads(QObject):
    post = Signal(object)
    pending = Signal(dict)
    removed = Signal(str)

    def __init__(self, win):
        super().__init__(win)
        self.win = win
        self.book = DownloadBook()
        self.server = None
        self.tasks = {}
        self.cards = {}
        self.attempts = {}
        self.closed = False
        self.post.connect(self._run, Qt.QueuedConnection)

    @Slot(object)
    def _run(self, fn):
        if not self.closed:
            fn()

    def enable(self, enabled):
        if self.server and not self.server.running:
            self.server = None
        if self.server and not enabled:
            self.server.stop()
            self.server = None
            for uid in list(self.attempts):
                self.user_control(uid, 'pause')
        if enabled and not self.server:
            from .agent_pipe import PipeServer
            self.server = PipeServer(self.post.emit, self.dispatch)

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.attempts.clear()
        if self.server:
            self.server.stop()
        self.book.close()

    def restore(self, tasks):
        for task in tasks:
            if task.agent_id:
                row = self.book.report(task.agent_id)
                if row and row['state'] in FINISHED:
                    continue
                task.manual_control = not row or row['owner'] == 'user'
                if row:
                    self.tasks[task.agent_id] = task
            self.win.manager.restore(task)
        for row in self.book.unfinished():
            uid = row['item_id']
            if uid in self.tasks:
                continue
            if row['state'] in ('resolving', 'running', 'queued', 'merging', 'pausing', 'canceling'):
                row.update(state='interrupted', message='下载器曾退出，点重试继续')
                self.book.save(row)
            self._card(row)

    def _card(self, row):
        self.cards[row['item_id']] = row
        self.pending.emit(row)

    def _set(self, uid, state, message='', **fields):
        row = self.book.report(uid)
        row.update(state=state, message=message, **fields)
        self.book.save(row)
        self._card(row)

    def _remove_card(self, uid):
        self.cards.pop(uid, None)
        self.removed.emit(uid)

    def forget(self, uid):
        self.attempts.pop(uid, None)
        self.tasks.pop(uid, None)
        self.book.hide(uid)
        self._remove_card(uid)

    def _resolve(self, uid):
        row = self.book.report(uid)
        try:
            req = self.book.request(uid)
        except (ValueError, OSError):
            self._set(uid, 'failed', '本机凭据已变更，请重新提交链接')
            return
        attempt = object()
        self.attempts[uid] = attempt
        if row['state'] != 'resolving':
            self._set(uid, 'resolving')
        else:
            self._card(row)
        # 单次解析可能回调多次。收到结束通知后再判断是否为单个视频。
        results, errors = [], []

        def result(url, video):
            if len(results) < 2:
                results.append(video)

        def complete():
            if not self.closed and self.attempts.get(uid) is attempt:
                self.post.emit(lambda: self._parsed(uid, attempt, req, results, errors))

        self.win.parser.submit(req['url'], result,
                               lambda url, why, raw: errors.append(service.safe_text(why.head)),
                               lambda url, col: result(url, None), probe=False,
                               wanted=lambda: self.attempts.get(uid) is attempt,
                               on_finished=complete, public_only=True)

    def _parsed(self, uid, attempt, req, videos, errors):
        if self.attempts.get(uid) is not attempt:
            return
        if errors or not videos:
            self.attempts.pop(uid)
            self._set(uid, 'failed', errors[0] if errors else '链接未返回视频')
            return
        video = videos[0]
        if len(videos) != 1 or video is None or video.info.get('is_live') or core.is_gallery(video.info):
            self.attempts.pop(uid)
            self._set(uid, 'needs_choice', '合集、图集或直播需要在「解析新链接」中手动选择')
            return
        opts = [o for o in video.options if o.kind == 'video']
        details = dict(title=service.safe_text(video.title), platform=service.safe_text(video.platform),
                       options=[{'quality': service.safe_text(o.tag), 'short_edge': o.res,
                                 'estimated_bytes': o.size} for o in opts[:20]])
        if (not opts or video.info.get('has_drm') or
                (video.info.get('extractor_key') == 'Generic' and
                 (video.info.get('ext') or '').lower() not in service.MEDIA_EXTENSIONS)):
            self.attempts.pop(uid)
            self._set(uid, 'failed', '需要可访问的普通视频链接', **details)
            return
        if req['preview']:
            self.attempts.pop(uid)
            self._set(uid, 'ready', '仅预览 · ' + '、'.join(o.tag for o in opts[:6]), **details)
            return
        opt = service.choose_option(opts, req['cap'], strict=True)
        if not opt:
            self.attempts.pop(uid)
            self._set(uid, 'needs_choice', '没有符合上限的清晰度，请手动选择', **details)
            return

        def checked():
            records = self.win._history_of(video)
            if not self.closed:
                self.post.emit(lambda: self._enqueue(uid, attempt, req, video, opt, details, records))
        self.win._io.submit(checked)

    def _enqueue(self, uid, attempt, req, video, opt, details, records):
        if self.attempts.get(uid) is not attempt:
            return
        self.attempts.pop(uid)
        settings = self.win.settings
        try:
            target = service.destination_path(settings.download_dir, req['dest'])
        except (OSError, ValueError):
            self._set(uid, 'failed', '保存位置不可用', **details)
            return
        details.pop('options')
        details['quality'] = service.safe_text(opt.tag)
        manager = self.win.manager
        if service.active_duplicate(manager, video, opt):
            self._set(uid, 'duplicate', '已有同一视频和清晰度的任务', **details)
            return
        # 历史写入在后台进行。刚结束的任务也参与检查，避免同时提交时的间隙。
        paths = [r['filepath'] for r in records if r['exists'] and r['quality'] == opt.tag]
        paths += [t.filepath for t in manager.tasks if t.status in (core.DONE, core.EXISTS)
                  and service.matches(t, video, opt, None)]
        for path in paths:
            if path and self._relative(path, target) and os.path.isfile(path):
                self._set(uid, 'exists', '文件已存在，已跳过', **details, path=self._relative(path), progress=1)
                return
        row = self.book.report(uid)
        row.update(details, state='queued', message='')
        self.book.save(row)
        self._remove_card(uid)
        service.enqueue(manager, settings, video, opt, target, agent_id=uid, control=row['owner'] == 'user',
                        subtitles=req['subs'], before_add=lambda t: self.tasks.__setitem__(uid, t))
        self.win._save_tasks(wait=False)

    def _relative(self, path, root=None):
        try:
            base = os.path.realpath(root or self.win.settings.download_dir)
            path = os.path.realpath(path)
            if os.path.commonpath([base, path]) == base:
                return os.path.relpath(path, base)
        except (OSError, ValueError):
            pass
        return ''

    def _fields(self, task):
        state = task.status
        if state in (core.RUNNING, core.MERGING) and task._stop in ('pause', 'cancel'):
            state = 'pausing' if task._stop == 'pause' else 'canceling'
        return dict(state=state, owner='user' if task.manual_control else 'codex',
                    progress=round(task.progress, 4), downloaded_bytes=task.downloaded,
                    total_bytes=task.total, speed=task.speed, quality=service.safe_text(task.option.tag))

    def updated(self, task):
        uid = task.agent_id
        if self.closed or not uid or self.tasks.get(uid) is not task:
            return
        fields = self._fields(task)
        stamp = (fields['state'], fields['owner'])
        if getattr(task, '_agent_stamp', None) == stamp:
            return
        row = self.book.report(uid)
        row.update(fields, message='', path='')
        if task.status in (core.DONE, core.EXISTS):
            if not core._file_size(task.filepath) or not os.path.isfile(task.filepath):
                row.update(state='failed', message='下载已结束，但目标文件不存在')
            else:
                row.update(path=self._relative(task.filepath), subtitles=task.extras, embedded=task.subs_embedded,
                           message=service.safe_text(task.note))
        elif task.status == core.FAILED:
            row['message'] = service.safe_text(task.error)
        self.book.save(row)
        task._agent_stamp = stamp

    def _job(self, job):
        rows = self.book.items(job)
        if not rows:
            return {'error': 'not_found'}
        for row in rows:
            task = self.tasks.get(row['item_id'])
            if task and task.status in service.ACTIVE:
                row.update(self._fields(task))
            if row['state'] in ('done', 'exists') and row.get('path'):
                path = os.path.join(self.win.settings.download_dir, row['path'])
                if not self._relative(path) or not os.path.isfile(path):
                    row.update(path='', state='missing', message='文件已移走或下载目录已变更')
        states = {r['state'] for r in rows}
        if len(states) == 1:
            state = next(iter(states))
        elif states & {'resolving', 'queued', 'running', 'merging', 'pausing', 'canceling'}:
            state = 'active'
        elif states <= {'done', 'exists'}:
            state = 'done'
        else:
            state = 'partial'
        return {'job_id': job, 'state': state, 'items': rows}

    def claim(self, uid, take=True):
        task = self.tasks.get(uid)
        if task:
            if task.manual_control == take:
                return
            task.manual_control = take
            self.win._on_task_updated(task)
            self.win._save_tasks(wait=False)
        else:
            row = self.book.report(uid)
            owner = 'user' if take else 'codex'
            if not row or row['owner'] == owner:
                return
            row['owner'] = owner
            self.book.save(row)
            self._card(row)

    def user_control(self, uid, action):
        if action == 'remove':
            self.forget(uid)
            return
        if action == 'release':
            self.claim(uid, False)
            return
        self.claim(uid)
        if action == 'take':
            return
        if action == 'manual':
            try:
                url = self.book.request(uid)['url']
            except (ValueError, OSError):
                self.win.notify('原链接无法解密，请重新粘贴链接', 'error')
                return
            self._control(uid, 'cancel')
            self.win._submit_urls([url], force=True)
            return
        self._control(uid, action)

    def _control(self, uid, action):
        task = self.tasks.get(uid)
        if task:
            allowed = {'pause': ('running', 'queued'), 'resume': ('paused',), 'retry': ('failed', 'canceled'),
                       'cancel': ('running', 'paused', 'queued', 'failed')}
            if task.status not in allowed[action] or (task._stop and task.status == 'running'):
                return 'invalid_state'
            if action in ('resume', 'retry'):
                if service.active_duplicate(self.win.manager, task.video, task.option) not in (None, task):
                    return 'duplicate'
                if not self._relative(task.out_dir):
                    return 'destination_changed'
            fn = {'pause': self.win.manager.pause, 'resume': self.win.manager.resume,
                  'retry': self.win.manager.resume, 'cancel': self.win.manager.cancel}[action]
            fn(task)
            self.updated(task)
            return None
        row = self.cards.get(uid)
        if not row:
            return 'invalid_state'
        state = row['state']
        if action == 'cancel' and state in WAITING:
            self.attempts.pop(uid, None)
            self._set(uid, 'canceled')
        elif action == 'pause' and state == 'resolving':
            self.attempts.pop(uid, None)
            self._set(uid, 'paused', '解析已暂停')
        elif (action == 'resume' and state == 'paused') or (action == 'retry' and state in ('failed', 'interrupted')):
            self._resolve(uid)
        else:
            return 'invalid_state'
        return None

    def dispatch(self, message):
        if self.closed or not self.win.settings.codex_enabled:
            return {'error': 'disabled'}
        if not isinstance(message, dict) or not isinstance(message.get('params'), dict):
            return {'error': 'invalid_request'}
        method, p = message.get('method'), message['params']
        if not isinstance(method, str) or method not in mcp_tools.TOOLS:
            return {'error': 'invalid_request'}
        if not mcp_tools.enabled(vars(self.win.settings), method):
            return {'error': 'tool_disabled', 'tool': 'downloads_' + method}
        if method in ('submit', 'inspect'):
            try:
                items, key = service.normalize_items(p, method == 'inspect', self.win.settings.download_dir)
            except OSError:
                return {'error': 'destination_unavailable', 'message': '请检查设置中的下载目录是否可用'}
            except ValueError as exc:
                reason = str(exc)
                return {'error': reason if reason.replace('_', '').isalpha() else 'invalid_request'}
            try:
                job, ids = self.book.submit(items, key, capacity=40 - len(self.attempts))
            except ValueError as exc:
                return {'error': str(exc) if str(exc) in ('request_key_conflict', 'queue_full') else 'invalid_request'}
            except (OSError, sqlite3.Error) as exc:
                log.warning('协同任务保存失败 %s', type(exc).__name__)
                return {'error': 'storage_error', 'message': '无法加密或保存任务，请检查本机用户凭据和历史数据库'}
            for uid in ids:
                self._resolve(uid)
            return self._job(job)
        if method == 'list':
            limit = p.get('limit', 10)
            if type(limit) is not int or not 1 <= limit <= 20:
                return {'error': 'invalid_count'}
            jobs = []
            for job in self.book.recent(limit):
                item = self._job(job)
                for report in item['items']:
                    report.pop('options', None)
                jobs.append(item)
            return {'jobs': jobs}
        if method not in ('get', 'control') or not isinstance(p.get('job_id'), str):
            return {'error': 'invalid_request'}
        job = p['job_id']
        if method == 'control':
            action = p.get('action')
            if action not in ('pause', 'resume', 'retry', 'cancel'):
                return {'error': 'invalid_action'}
            rows = [r for r in self.book.items(job) if p.get('item_id') is None or r['item_id'] == p['item_id']]
            if not rows:
                return {'error': 'not_found'}
            if any(r['owner'] == 'user' for r in rows):
                return {'error': 'manual_control', **self._job(job)}
            errors = {}
            for row in rows:
                uid = row['item_id']
                problem = self._control(uid, action)
                if problem:
                    errors[uid] = problem
            if errors:
                return {'errors': errors, **self._job(job)}
        return self._job(job)
