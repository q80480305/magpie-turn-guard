"""Exercise the installed Codex App Server against an isolated loopback Responses fixture."""
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4


guard = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'pirten-auto.py'))
model = 'pirten/demo'


class Responses(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_error(404)

    def do_POST(self):
        if self.path != '/v1/responses':
            self.send_error(404)
            return
        self.rfile.read(int(self.headers['Content-Length']))
        thread_id = self.headers.get('thread-id')
        self.server.pairs.append((thread_id, self.headers.get('session-id')))
        if thread_id == self.server.hold:
            self.server.ready.set()
            self.server.release.wait(60)
        text = 'ok'
        target = self.server.handoffs.get(thread_id)
        if target:
            target.write_text('目标\n已完成\n验证\n下一步\n约束', encoding='utf-8')
            text = f'请新开一个会话，阅读 {target.name} 继续执行。'
        response = dict(id='resp_' + uuid4().hex, object='response', created_at=int(time.time()),
                        model=model, status='in_progress', output=[])
        item = dict(type='message', role='assistant', id='msg_' + uuid4().hex, status='completed',
                    content=[dict(type='output_text', text=text, annotations=[])])
        events = []

        def add(kind, **fields):
            data = json.dumps(dict(type=kind, sequence_number=len(events), **fields))
            events.append(f'event: {kind}\ndata: {data}\n\n')

        add('response.created', response=response)
        add('response.output_item.added', output_index=0, item=dict(item, content=[], status='in_progress'))
        add('response.output_text.delta', item_id=item['id'], output_index=0, content_index=0, delta=text)
        add('response.output_item.done', output_index=0, item=item)
        usage = dict(input_tokens=32, output_tokens=1, total_tokens=33,
                     input_tokens_details=dict(cached_tokens=0), output_tokens_details=dict(reasoning_tokens=0))
        add('response.completed', response=dict(response, status='completed', output=[item], usage=usage))
        body = ''.join(events).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def smoke(root, server):
    binary = shutil.which('codex')
    assert binary, 'Codex CLI missing'
    home = root / 'codex-home'
    project = root / 'demo project'
    home.mkdir()
    project.mkdir()
    subprocess.run(['git', 'init', '--quiet'], cwd=project, check=True)
    (home / 'config.toml').write_text(f'''check_for_update_on_startup = false
[analytics]
enabled = false
[model_providers.magpie]
name = "magpie"
wire_api = "responses"
base_url = "http://127.0.0.1:{server.server_port}/v1"
[projects.{json.dumps(str(project))}]
trust_level = "trusted"
''', encoding='utf-8')
    env = {k: v for k, v in os.environ.items() if k.lower() in {
        'path', 'pathext', 'systemroot', 'windir', 'comspec', 'tmp', 'temp', 'tmpdir', 'lang'}}
    env.update(CODEX_HOME=str(home), HOME=str(root), USERPROFILE=str(root), NO_PROXY='127.0.0.1,localhost',
               HTTP_PROXY='http://127.0.0.1:1', HTTPS_PROXY='http://127.0.0.1:1')
    source = SimpleNamespace(project=project, model=model, effort='high', transport='magpie', session_id=str(uuid4()))
    with patch.dict(os.environ, env, clear=True):
        def start(task, target=None):
            tid, message = guard['start_turn'](binary, source, task, lambda: True, resume=target)
            assert message == 'ok'
            return tid

        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = pool.map(start, ['Check the columns', 'Check the parser'])
        assert a != b and start('Report the column results', a) == a
        assert sorted(server.pairs) == sorted([(a, a), (b, b), (a, a)])
        for tid in (a, b):
            _, session, _ = guard['inspect_child_thread'](home / 'sessions', project, tid)
            assert session.succeeded and session.source == 'vscode' and session.tree_id == session.session_id == tid
            assert session.turns == (2 if tid == a else 1)
        # Exercise the real watcher, including persisted terminal events and simultaneous handoffs.
        since = time.time() - 1
        server.handoffs = {tid: project / f'HANDOFF.{tid}.md' for tid in (a, b)}
        for tid, task in [(a, '请继续执行。旧 HANDOFF 中的暂停信息只作历史。'), (b, 'Finish the parser checks')]:
            resumed, answer = guard['start_turn'](binary, source, task, lambda: True, resume=tid)
            assert resumed == tid and server.handoffs[tid].name in answer
        history = {}
        journal = home / 'journal.json'
        deadline = time.monotonic() + 45

        def disconnected(timeout):
            time.sleep(min(timeout, 0.1))
            return time.monotonic() > deadline or (len(history) == 2 and 'starting' not in history.values())

        guard['watch_threads'](project, home, binary, False, True, since, journal, history, disconnected)
        assert len(history) == 2 and set(history.values()) == {'completed'}, history
        assert server.pairs[3:5] == [(a, a), (b, b)]
        children = server.pairs[5:]
        assert len(children) == 2 and len({a, b} | {t for t, _ in children}) == 4
        received = set()
        for tid, transport in children:
            _, session, _ = guard['inspect_child_thread'](home / 'sessions', project, tid)
            assert tid == transport == session.tree_id == session.session_id and session.succeeded
            assert session.from_handoff and session.turns == 1
            rollout = session.path.read_text(encoding='utf-8')
            matching = {doc.name for doc in server.handoffs.values() if doc.name in rollout}
            assert len(matching) == 1
            received.update(matching)
        assert received == {doc.name for doc in server.handoffs.values()}
        # Keep a real caller active while exercising the CLI's UTF-8 batch and follow-up commands.
        def register(tid):
            server.hold = tid

        def cli(text, *args):
            script = Path(__file__).resolve().parents[1] / 'pirten-auto.py'
            res = subprocess.run([sys.executable, '-I', '-B', str(script), *args], cwd=project,
                                 env=dict(env, CODEX_THREAD_ID=server.hold), input=text.encode(),
                                 capture_output=True, timeout=25, check=True)
            return json.loads(res.stdout)

        with ThreadPoolExecutor(max_workers=1) as pool:
            owner = pool.submit(guard['start_turn'], binary, source, 'Coordinate checks', lambda: True,
                                on_thread=register)
            try:
                assert server.ready.wait(12)
                replies = cli('\ufeff["检查字段", "检查序列化"]', '--new-threads')
                ids = [r['threadId'] for r in replies]
                assert len(set(ids + [server.hold])) == 3 and all(r['result'] == 'ok' for r in replies)
                assert cli('核对字段', '--message', ids[0]) == {'threadId': ids[0], 'result': 'ok'}
                assert server.pairs[-1] == (ids[0], ids[0])
            finally:
                server.release.set()
            assert owner.result() == (server.hold, 'ok')
    print('Independent threads, two scoped handoffs, CLI parallel dispatch and follow-up passed.')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(('127.0.0.1', 0), Responses) as server:
        server.pairs = []
        server.handoffs = {}
        server.hold = None
        server.ready = threading.Event()
        server.release = threading.Event()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            smoke(Path(tmp).resolve(), server)
        finally:
            server.shutdown()
