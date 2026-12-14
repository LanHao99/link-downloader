"""通过本机已注册的 Codex MCP 工具运行协同下载测试。仅启动临时协议会话，不发起模型请求。"""
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading


class CodexClient:
    def __init__(self):
        exe = shutil.which('codex.exe')
        npm = shutil.which('codex.cmd')
        if not exe and npm:
            packages = Path(npm).parent / 'node_modules/@openai/codex/node_modules/@openai'
            exe = next(packages.glob('codex-win32-*/vendor/*/bin/codex.exe'), None)
        if not exe:
            raise RuntimeError('请将 Codex CLI 的 codex.exe 加入 PATH')
        self.messages = queue.Queue()
        self.seq = 0
        self.proc = subprocess.Popen([exe, 'app-server', '--listen', 'stdio://'],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True, encoding='utf-8')
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        try:
            self.rpc('initialize', {'clientInfo': {'name': 'link_download_check', 'version': '1.0'},
                                    'capabilities': {'experimentalApi': True}})
            self._write({'method': 'initialized'})
            result = self.rpc('thread/start', {'ephemeral': True, 'cwd': os.getcwd()})
            self.thread_id = result['thread']['id']
        except Exception:
            self.close()
            raise

    def _read(self):
        try:
            for line in self.proc.stdout:
                self.messages.put(json.loads(line))
        finally:
            self.messages.put(None)

    def _write(self, obj):
        self.proc.stdin.write(json.dumps(obj) + '\n')
        self.proc.stdin.flush()

    def rpc(self, method, params):
        self.seq += 1
        self._write(dict(id=self.seq, method=method, params=params))
        while True:
            data = self.messages.get(timeout=50)
            if data is None:
                raise RuntimeError('Codex app-server 已退出')
            if 'method' in data and 'id' in data:
                self._write(dict(id=data['id'], error={'code': -32601, 'message': 'Unsupported'}))
                continue
            if data.get('id') != self.seq:
                continue
            if 'error' in data:
                raise RuntimeError(str(data['error'])[:600])
            return data['result']

    def call(self, method, **params):
        response = self.rpc('mcpServer/tool/call', {
            'threadId': self.thread_id, 'server': 'link_downloader', 'tool': 'downloads_' + method,
            'arguments': params})
        if response.get('structuredContent') is not None:
            return response['structuredContent']
        return json.loads(response['content'][0]['text'])

    def close(self):
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        self.reader.join(timeout=2)
        if not self.reader.is_alive():
            self.proc.stdout.close()


if __name__ == '__main__':
    from test_agent_downloads import main
    main(CodexClient, capture=True)
