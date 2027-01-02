import io
import json
import os
import runpy
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4


guard = runpy.run_path(str(Path(__file__).with_name('pirten-auto.py')))
BRIDGE = '''openai_base_url = "http://127.0.0.1:3425/backend-api/codex"
[model_providers.magpie]
base_url = "http://127.0.0.1:3425/v1"
wire_api = "responses"
'''
CAP = {'code': 'assistant_turns_limit'}
CONFIRM = '请新开一个会话，阅读 HANDOFF.md 继续执行。'


class DesktopAgentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.project = self.home / 'repo'
        (self.project / '.git').mkdir(parents=True)
        self.sessions = self.home / 'sessions/2026/12/31'
        self.sessions.mkdir(parents=True)
        self.now = int(self.sessions.stat().st_mtime)
        self.trust()
        self.history = self.home / 'magpie-turn-guard' / (guard['project_key'](self.project) + '.json')
        self.target = self.project / 'HANDOFF.md'
        self.launch = Mock(return_value=(str(uuid4()), 'done'))
        self.tid = str(uuid4())
        self.cache = {}

    def trust(self, bridge=BRIDGE):
        (self.home / 'config.toml').write_text(
            bridge + f"[projects.'{self.project}']\ntrust_level = 'trusted'\n", encoding='utf-8')

    def record(self, category, offset, **payload):
        stamp = datetime.fromtimestamp(self.now + offset, timezone.utc).isoformat()
        return json.dumps(dict(type=category, timestamp=stamp, payload=payload)) + '\n'

    def write(self, name='main', end='limit', model='pirten/demo', prompt='验证本地修改',
              checkpoint=False, provider='openai', source='vscode', **extra):
        name = self.tid if name == 'main' else name
        event = self.record
        lines = [event('session_meta', -50, source=source, cwd=str(self.project), id=name, session_id=name,
                       model_provider=provider, **extra),
                 event('event_msg', -45, type='task_started', turn_id=name),
                 event('turn_context', -34, turn_id=name, model=model, cwd=str(self.project), effort='high'),
                 event('response_item', -33, type='message', role='user', content=prompt)]
        lines.extend([event('event_msg', -30, type='token_count', info={'last_token_usage': {
            'input_tokens': 120000}})])
        if checkpoint:
            lines.append(event('response_item', -18, type='message', role='assistant', status='completed',
                               phase='commentary', content=[{'type': 'output_text', 'text': guard['CHECKPOINT']}]))
        if end:
            payload = {'error': CAP} if end == 'limit' else {'last_agent_message': end}
            lines.append(event('event_msg', -10, type='task_complete', turn_id=name, **payload))
        path = self.sessions / ('rollout-' + name + '.jsonl')
        path.write_text(''.join(lines), encoding='utf-8')
        os.utime(path, (self.now, self.now))
        return path

    def handoff(self, offset=-20):
        self.target.write_text('目标\n已完成\n验证\n下一步\n约束', encoding='utf-8')
        os.utime(self.target, (self.now + offset, self.now + offset))

    def scan(self):
        return guard['discover_projects'](self.home, {self.project}, self.cache, self.now)

    def test_goal_controller_has_exclusive_handoff_ownership(self):
        self.handoff()
        self.write(end=CONFIRM, originator='magpie_project_goals')
        self.write(name=str(uuid4()), end='limit', originator='magpie_project_goals')
        self.assertFalse(self.scan())
        self.watch()
        self.launch.assert_not_called()
        self.write(name=str(uuid4()), prompt='magpie_project_goals', originator='codex_cli_rs')
        self.assertTrue(self.scan())

    def watch(self, restart=False):
        polls = iter([False, False, True])
        out = io.StringIO()
        with patch.dict(guard['watch'].__globals__, start_turn=self.launch, notify=Mock(), show_thread=Mock(),
                        watch_stdin=lambda: lambda timeout: next(polls) if timeout else False), \
                patch('shutil.which', return_value=None), patch('time.time', return_value=self.now), \
                redirect_stdout(out):
            guard['watch'](self.project, self.home, 'codex', managed=True, show=True, stop_on_failure=True,
                           watch_since_ms=None if restart else (self.now - 60) * 1000)
        return out.getvalue()

    def test_only_explicit_pirten_on_a_matching_local_bridge(self):
        self.write('agent', source={'subagent': {'thread_spawn': {'parent_thread_id': 'missing'}}})
        self.write('fork', forked_from_id='main')
        for model in ['gpt-6', 'auto/pirten', 'group/demo', 'mirror/demo', 'pirten/a/b']:
            self.write(model=model)
            self.assertFalse(self.scan())
        self.write()
        for config in ['', BRIDGE.replace('3425/v1', '3426/v1'), BRIDGE.replace('127.0.0.1', 'example.org'),
                       BRIDGE.replace('responses', 'chat'), BRIDGE.replace('/backend-api/codex', '/other')]:
            self.trust(config)
            self.assertFalse(self.scan())
        self.trust()
        self.assertEqual(self.scan(), {self.project})
        self.trust('')
        self.assertFalse(self.scan())
        self.watch()
        self.launch.assert_not_called()

    def test_checkpoint_requires_real_limit_and_uses_only_the_checked_file(self):
        self.handoff()
        self.write(checkpoint=True, prompt='较长任务' * 200, end=None)
        self.watch()
        self.launch.assert_not_called()
        self.write(checkpoint=True, prompt='较长任务' * 200)
        self.watch()
        self.watch(restart=True)
        self.launch.assert_called_once()
        self.assertEqual(self.launch.call_args.args[2], guard['PROMPT'])
        self.assertNotIn('较长任务', self.history.read_text(encoding='utf-8'))

    def test_changed_checkpoint_cannot_resume_long_input(self):
        self.handoff(offset=-14)
        self.write(checkpoint=True, prompt='较长任务' * 200)
        self.watch()
        self.launch.assert_not_called()

    def test_single_failure_does_not_schedule_retries_even_after_restart(self):
        self.write(end=CONFIRM)
        self.handoff()
        self.launch.side_effect = guard['ThreadError']('HTTP 429')
        self.assertIn('PIRTEN_RESULT 18', self.watch())
        self.watch(restart=True)
        self.launch.assert_called_once()
        self.assertFalse(guard['default_retry_path'](self.history).exists())
        self.assertEqual(list(guard['load_history'](self.history).values()), ['stopped'])

    def test_two_independent_dialogs_handoff_only_their_own_files(self):
        ids = [self.tid, str(uuid4())]
        for tid in ids:
            name = 'HANDOFF.' + tid + '.md'
            self.write(tid, end=CONFIRM.replace('HANDOFF.md', name))
            self.handoff()
            self.target.rename(self.project / name)
        self.watch()
        self.watch(restart=True)
        self.assertCountEqual([c.args[1].session_id for c in self.launch.call_args_list], ids)
        for c in self.launch.call_args_list:
            self.assertIn(c.args[1].own_file, c.args[2])
            self.assertNotIn('HANDOFF.md', c.args[2])
            self.assertEqual(c.args[1].transport, 'openai')
            self.assertEqual(c.args[1].calls, 1)

    def test_cannot_claim_shared_or_foreign_handoff(self):
        self.write(end=CONFIRM)
        other = str(uuid4())
        self.write(other, end=CONFIRM.replace('HANDOFF.md', 'HANDOFF.' + self.tid + '.md'))
        self.handoff()
        self.assertIn('PIRTEN_RESULT 12', self.watch())
        self.launch.assert_not_called()

    def test_no_shared_session_or_fork_and_no_stopped_work(self):
        self.handoff()
        path = self.write(end=CONFIRM)
        with path.open('r+', encoding='utf-8') as f:
            lines = f.readlines()
            meta = json.loads(lines[0])
            meta['payload']['session_id'] = str(uuid4())
            f.seek(0)
            f.write(json.dumps(meta) + '\n' + ''.join(lines[1:]))
            f.truncate()
        self.assertFalse(self.scan())
        self.watch()
        self.write(prompt='请暂停，等待确认', checkpoint=True)
        self.watch()
        self.launch.assert_not_called()

    def test_user_steering_after_checkpoint_invalidates_it(self):
        self.handoff()
        path = self.write(prompt='答复' * 300, checkpoint=True)
        lines = path.read_text(encoding='utf-8').splitlines(keepends=True)
        lines.insert(-1, self.record('response_item', -15, type='message', role='user', content='请暂停'))
        path.write_text(''.join(lines), encoding='utf-8')
        self.watch()
        self.launch.assert_not_called()

    def test_explicit_restart_distinguishes_a_historical_note_from_a_pause(self):
        previous = '旧 HANDOFF 中的暂停信息只作历史。'
        restart = '用户已重新要求继续。' + previous
        self.handoff()
        for prompt in (previous, restart + '这次先暂停。', '等我确认。' + restart,
                       restart + '取消任务', '请继续执行。旧交接文件里的暂停说明仍然生效。'):
            with self.subTest(prompt=prompt):
                self.write(prompt=prompt, end=CONFIRM)
                self.watch()
                self.launch.assert_not_called()
        self.write(prompt=restart, end=CONFIRM)
        self.watch()
        self.launch.assert_called_once()
        self.assertEqual(self.launch.call_args.args[2], guard['PROMPT'])

    def test_an_old_pause_never_authorizes_raw_relay_or_clears_current_stop(self):
        restart = '请继续执行。旧交接文件里的暂停记录仅供参考。'
        path = self.write(prompt=restart)
        session = guard['Session'](path, self.project, True)
        session.read()
        self.assertFalse(session.stopped)
        self.assertIsNone(session.recovery()[1])
        session.add_request('暂停')
        session.add_request(restart)
        self.assertTrue(session.stopped)

    def test_windows_opens_only_a_valid_codex_uri(self):
        with patch('sys.platform', 'win32'), patch('os.startfile', create=True) as op:
            self.assertFalse(guard['show_thread']('new?prompt=bad'))
            self.assertTrue(guard['show_thread'](self.tid))
            op.assert_called_once_with('codex://threads/' + self.tid)

    def test_windows_uses_a_sandbox_compatible_shell_without_changing_system_path(self):
        choose = guard['windows_shell_path']
        store = r'C:\Users\test\AppData\Local\Microsoft\WindowsApps'
        shell = r'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
        original = 'C:\\Tools;"' + store.lower() + '";C:\\Windows\\system32'
        self.assertEqual(choose(original, store + r'\pwsh.exe', shell), r'C:\Tools;C:\Windows\system32')
        self.assertEqual(choose(original, store + r'\pwsh.exe', None), original)
        self.assertEqual(choose(original, r'C:\Tools\pwsh.exe', shell), original)
        self.assertEqual(choose(original, None, shell), original)

    def rpc(self, overrides=None, resume=False, validate=lambda: True):
        session = guard['Session'](self.write(end=None), self.project, True)
        session.read()
        tid = str(uuid4())
        thread = dict(id=tid, sessionId=tid, source='vscode', cwd=str(self.project), ephemeral=False, turns=[])
        thread.update(overrides or {})
        result = dict(thread=thread, model=session.model, modelProvider='openai', sandbox={'type': 'workspaceWrite'},
                      approvalPolicy='on-request', approvalsReviewer='user')
        events = [dict(id=1, result={}), dict(id=2, result=result), dict(id=3, result={'turn': {'id': 'real'}}),
                  dict(method='turn/completed', params={'threadId': 'other', 'turn': {'id': 'real', 'status': 'failed'}}),
                  dict(method='item/completed', params={'threadId': tid, 'turnId': 'real',
                                                        'item': {'type': 'agentMessage', 'text': 'ok'}}),
                  dict(method='turn/completed', params={'threadId': tid, 'turn': {'id': 'real', 'status': 'completed'}})]
        with patch('subprocess.Popen') as spawn:
            proc = spawn.return_value.__enter__.return_value
            proc.stdout = [json.dumps(e) for e in events]
            self.sent = proc.stdin.write
            answer = guard['start_turn']('codex', session, 'task', validate, resume=tid if resume else None)
            self.assertEqual(answer, (tid, 'ok'))
            command = spawn.call_args.args[0]
            self.assertEqual(command[1:3], ['app-server', '--stdio'])
            self.assertNotIn('task', command)
            self.assertNotIn('exec', command)
            self.assertEqual(command[3:], ['--disable', 'multi_agent', '--disable', 'multi_agent_v2'])
        return [json.loads(c.args[0]) for c in self.sent.call_args_list]

    def test_api_starts_new_thread_and_follows_up_only_by_id(self):
        for resume in (False, True):
            sent = self.rpc(resume=resume)
            self.assertEqual([s['method'] for s in sent], ['initialize', 'initialized',
                             'thread/resume' if resume else 'thread/start', 'turn/start'])
            opts = sent[2]['params']
            self.assertEqual(opts['modelProvider'], 'openai')
            self.assertEqual(opts['model'], 'pirten/demo')
            self.assertNotIn('sessionId', opts)
            self.assertNotIn('history', opts)
            self.assertEqual('threadId' in opts, resume)
            turn = sent[3]['params']
            self.assertEqual(turn['effort'], 'high')
            if resume:
                self.assertEqual(opts['threadId'], turn['threadId'])

    def test_reject_ambiguous_targets_before_any_turn(self):
        for override in [dict(sessionId=self.tid), dict(forkedFromId=self.tid), dict(parentThreadId=self.tid),
                         dict(cwd=str(self.home)), dict(source='exec'), dict(turns=[{}]), dict(ephemeral=True)]:
            with self.subTest(override=override), self.assertRaises(guard['ThreadError']):
                self.rpc(override)
            self.assertEqual(self.sent.call_count, 3)
        with self.assertRaises(guard['ThreadError']):
            self.rpc(validate=Mock(side_effect=[True, False]))
        self.assertEqual(self.sent.call_count, 3)

    def test_batch_validates_all_tasks_before_launching_any(self):
        invoke = guard['parallel_conversations']
        with patch.dict(invoke.__globals__, converse=self.launch):
            for bad in ('task', ['one'], ['one', '  '], ['one', 2], ['ok', '包含密钥'],
                        ['Alpha  One', ' alpha one '], [str(i) for i in range(10)]):
                with self.subTest(bad=bad), self.assertRaises(guard['ThreadError']):
                    invoke('codex', self.home, self.project, bad)
            self.launch.assert_not_called()

    def test_batch_keeps_order_and_checks_all_nine_distinct_sessions_even_if_one_fails(self):
        self.write(end=None).rename(self.sessions / ('rollout-test-' + self.tid + '.jsonl'))
        jobs = {str(i): str(uuid4()) for i in range(9)}
        barrier = threading.Barrier(len(jobs), timeout=8)
        seen = []

        def start(binary, source, task, validate, **kwargs):
            self.assertTrue(validate())
            kwargs['on_thread'](jobs[task])
            seen.append(task)
            barrier.wait()
            if task == '3':
                raise guard['ThreadError']('approval')
            return jobs[task], 'ok ' + task

        invoke = guard['parallel_conversations']
        with patch.dict(os.environ, CODEX_THREAD_ID=self.tid), patch.dict(invoke.__globals__, start_turn=start):
            replies = invoke('codex', self.home, self.project, list(jobs))
        self.assertCountEqual(seen, list(jobs))
        self.assertEqual([r['threadId'] for r in replies], list(jobs.values()))
        for i, item in enumerate(replies):
            self.assertEqual(item['status'], 'unconfirmed' if i == 3 else 'completed')
            self.assertEqual(item.get('result'), None if i == 3 else 'ok ' + str(i))

    def test_cancel_during_dispatch_prevents_first_or_later_turn(self):
        path = self.write(end=None).rename(self.sessions / ('rollout-test-' + self.tid + '.jsonl'))
        def start(binary, source, task, validate, **kwargs):
            self.assertTrue(validate())
            with path.open('a', encoding='utf-8') as doc:
                doc.write(self.record('event_msg', -1, type='turn_aborted'))
            self.assertFalse(validate())
            raise guard['ThreadError']('already stopped')
        invoke = guard['converse']
        with patch.dict(os.environ, CODEX_THREAD_ID=self.tid), patch.dict(invoke.__globals__, start_turn=start):
            with self.assertRaisesRegex(guard['ThreadError'], 'already stopped'):
                invoke('codex', self.home, self.project, 'test')

    def test_follow_up_allows_only_codex_settings_for_the_same_thread(self):
        settings = self.record('event_msg', 0, type='thread_settings_applied', thread_id=self.tid)
        for suffix, valid in [(settings, True), (settings[:-1], False), (settings + settings, False),
                              (settings.replace(self.tid, str(uuid4())), False),
                              (settings + self.record('event_msg', 0, type='turn_aborted'), False),
                              (self.record('response_item', 0, type='message', role='user'), False),
                              (self.record('response_item', 0, type='function_call'), False)]:
            with self.subTest(suffix=suffix):
                path = self.write(end='ok')
                target = guard['Session'](path, self.project, True)
                target.read()
                with path.open('ab') as stream:
                    stream.write(suffix.encode())
                self.assertEqual(guard['resume_settings_only'](target), valid)

    def test_cli_link_does_not_authorize_an_unrelated_conversation(self):
        self.write(end=None).rename(self.sessions / ('rollout-test-' + self.tid + '.jsonl'))
        peer = str(uuid4())
        self.write(peer, end='ok').rename(self.sessions / ('rollout-test-' + peer + '.jsonl'))
        def fake(binary, session, prompt, validate, **options):
            self.assertTrue(validate())
            options['on_thread'](peer)
            return peer, 'ok'
        with patch.dict(os.environ, CODEX_THREAD_ID=self.tid), \
                patch.dict(guard['converse'].__globals__, start_turn=fake):
            call = lambda resume: guard['converse']('codex', self.home, self.project, '同项目验证', resume)
            with self.assertRaises(guard['ThreadError']):
                call(peer)
            self.assertEqual(call(None), (peer, 'ok'))
            self.assertEqual(call(peer), (peer, 'ok'))
            os.environ['CODEX_THREAD_ID'] = peer
            with self.assertRaises(guard['ThreadError']):
                call(None)
