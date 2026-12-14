"""协同下载的请求键、子任务、事件，保存在 App 的历史数据库。"""
import hashlib
import json
import sqlite3
import time
from uuid import uuid4

from . import secure_store
from .history import DB_PATH


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class DownloadBook:
    def __init__(self, path=DB_PATH):
        self.db = sqlite3.connect(path, timeout=2)
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS codex_jobs(
                id TEXT PRIMARY KEY, request_key TEXT UNIQUE, digest TEXT NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS codex_items(
                id TEXT PRIMARY KEY, job TEXT NOT NULL, request BLOB NOT NULL, report TEXT NOT NULL,
                state TEXT NOT NULL, hidden INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS codex_job_items ON codex_items(job);
            CREATE TABLE IF NOT EXISTS codex_events(
                item TEXT NOT NULL, ts REAL NOT NULL, state TEXT NOT NULL, owner TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS codex_event_item ON codex_events(item);
        ''')

    def submit(self, items, key, capacity=40):
        key = _digest(key) if key else None
        digest = _digest(items)
        row = self.db.execute('SELECT id, digest FROM codex_jobs WHERE request_key=?', (key,)).fetchone()
        if row:
            if row[1] != digest:
                raise ValueError('request_key_conflict')
            return row[0], []
        if len(items) > capacity:
            raise ValueError('queue_full')
        job = 'job_' + uuid4().hex
        ids = []
        with self.db:
            self.db.execute('INSERT INTO codex_jobs VALUES (?,?,?,?)', (job, key, digest, time.time()))
            for item in items:
                uid = 'item_' + uuid4().hex
                ids.append(uid)
                report = dict(item_id=uid, source='Codex', owner='codex', site=item['site'], state='resolving',
                              title=item['site'], preview=item['preview'], updated=time.time())
                private = secure_store.protect(json.dumps(item).encode())
                self.db.execute('INSERT INTO codex_items(id,job,request,report,state) VALUES (?,?,?,?,?)',
                                (uid, job, private, json.dumps(report), report['state']))
                self._event(report)
        return job, ids

    def _event(self, report):
        self.db.execute('INSERT INTO codex_events VALUES (?,?,?,?)',
                        (report['item_id'], report['updated'], report['state'], report['owner']))

    def save(self, report):
        report['updated'] = time.time()
        with self.db:
            self.db.execute('UPDATE codex_items SET report=?, state=? WHERE id=?',
                            (json.dumps(report), report['state'], report['item_id']))
            self._event(report)

    def hide(self, uid):
        with self.db:
            self.db.execute('UPDATE codex_items SET hidden=1 WHERE id=?', (uid,))

    def request(self, uid):
        raw, = self.db.execute('SELECT request FROM codex_items WHERE id=?', (uid,)).fetchone()
        return json.loads(secure_store.unprotect(raw))

    def report(self, uid):
        row = self.db.execute('SELECT report FROM codex_items WHERE id=?', (uid,)).fetchone()
        return json.loads(row[0]) if row else None

    def items(self, job):
        return [json.loads(row[0]) for row in self.db.execute(
            'SELECT report FROM codex_items WHERE job=? ORDER BY rowid', (job,))]

    def recent(self, limit):
        return [row[0] for row in self.db.execute('SELECT id FROM codex_jobs ORDER BY created DESC LIMIT ?', (limit,))]

    def unfinished(self):
        return [json.loads(row[0]) for row in self.db.execute(
            "SELECT report FROM codex_items WHERE hidden=0 AND state NOT IN ('done','exists','duplicate','canceled')"
            " ORDER BY rowid")]

    def close(self):
        self.db.close()
