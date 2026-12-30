import errno
import os
import subprocess
import sys
import json
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


runner = runpy.run_path(str(Path(__file__).with_name("pirten-auto.py")))


def setUpModule():
    runner["use_utf8_stdio"]()


class DesktopTests(unittest.TestCase):
    def test_handoff_effort_is_per_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            path = project / "rollout.jsonl"
            for level in ("persistent", "medium", None, "unknown"):
                records = []

                def add(kind, **payload):
                    records.append(json.dumps(dict(type=kind, payload=payload,
                                                   timestamp=f"1970-01-01T00:00:0{len(records)}Z")))

                add("session_meta", cwd=directory, source="vscode", model_provider="magpie")
                add("event_msg", type="task_started", turn_id="old")
                add("turn_context", cwd=directory, model="pirten/model", effort="ultra", turn_id="old")
                add("event_msg", type="turn_aborted", turn_id="old")
                add("event_msg", type="task_started", turn_id="new")
                add("turn_context", cwd=directory, model="pirten/model", effort=level, turn_id="new")
                add("event_msg", type="task_complete", turn_id="new",
                    last_agent_message="已到交接点，请新开会话，阅读 HANDOFF.md 继续执行")
                path.write_text("\n".join(records) + "\n")
                result = runner["completed_session"](path, project, 5.5)
                self.assertEqual(result, ("magpie", "pirten/model", None if level == "unknown" else level))

    def test_open_same_thread_once_without_resubmitting(self):
        thread_id = "12345678-1234-1234-1234-123456789abc"
        for show, failure in ((False, None), (True, None), (True, OSError())):
            with patch("subprocess.Popen") as spawn, patch("subprocess.run", side_effect=failure) as opener:
                process = spawn.return_value.__enter__.return_value
                process.wait.return_value = 0
                process.stdout = [json.dumps({"type": kind, "thread_id": thread_id}) for kind in
                                  ("thread.started", "turn.started", "item.started", "turn.completed")]
                runner["launch"]("codex", "/tmp/demo", "magpie", "pirten/model", "persistent", managed=True, show=show)
                command = spawn.call_args.args[0]
                self.assertEqual(command[command.index("--effort") + 1], "persistent")
                spawn.assert_called_once()
                if show:
                    opener.assert_called_once()
                    self.assertEqual(opener.call_args.args[0][-1], "codex://threads/" + thread_id)
                else:
                    opener.assert_not_called()

    def test_invalid_thread_id_never_opens_url(self):
        with patch("subprocess.run") as opener:
            runner["show_thread"]("new?prompt=unexpected")
            opener.assert_not_called()


class WindowsCompatTests(unittest.TestCase):
    def test_stdin_pipe_detects_host_shutdown(self):
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as reader, patch("sys.stdin", reader):
            with os.fdopen(write_fd, "wb"):
                disconnected = runner["watch_stdin"]()
                self.assertFalse(disconnected(0))
            self.assertTrue(disconnected(5))
            self.assertTrue(disconnected(0))

    def test_invalid_project_exits_with_stdin_open(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(__file__).with_name("pirten-auto.py")
            env = dict(os.environ, CODEX_HOME=directory)
            fake = Path(directory) / ("codex.exe" if os.name == "nt" else "codex")
            fake.touch(mode=0o755)
            env["PATH"] = directory
            with subprocess.Popen([sys.executable, "-I", "-u", str(script), "--managed", directory],
                                  env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as proc:
                try:
                    self.assertEqual(proc.wait(timeout=10), 1)
                    self.assertIn("Git 项目", proc.stdout.read().decode("utf-8"))
                    self.assertNotIn(b"Fatal Python error", proc.stderr.read())
                finally:
                    if proc.poll() is None:
                        proc.kill()

    def test_lock_contention_and_release(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "lock"
            with path.open("a+") as second:
                with path.open("a+") as first:
                    runner["lock_file"](first)
                    with self.assertRaises(BlockingIOError):
                        runner["lock_file"](second)
                runner["lock_file"](second)

    def test_io_error_is_not_lock_contention(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            (project / "sessions").mkdir()
            error = OSError(errno.EIO, "disk error")
            with patch.dict(runner["watch"].__globals__, lock_file=Mock(side_effect=error)):
                with self.assertRaises(OSError) as raised:
                    runner["watch"](project, project, "codex")
                self.assertEqual(raised.exception.errno, errno.EIO)

    def test_launch_decodes_child_stdout_as_utf8(self):
        with patch("subprocess.Popen") as spawn:
            process = spawn.return_value.__enter__.return_value
            process.wait.return_value = 0
            process.stdout = [json.dumps({"type": "turn.completed"})]
            runner["launch"]("codex", "/tmp/demo", "magpie", "pirten/model", managed=True)
            self.assertEqual(spawn.call_args.kwargs.get("encoding"), "utf-8")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.project = Path(folder.name)
        self.path = self.project / 'state.json'
        self.lock = self.project / 'lock'
        self.lock.touch()
        self.target = self.project / 'HANDOFF.md'
        self.target.write_text('目标 已完成 验证 下一步 约束', encoding='utf-8')
        self.current = runner['handoff'](self.target)
        self.digest = self.current[1]

    def history(self):
        with self.lock.open() as lock:
            return runner['load_history'](self.path, lock)

    def resume(self, wait=lambda seconds: False):
        runner['resume_once'](self.path, self.history(), self.current, self.project, 'codex',
                              ('pirten', 'model', None), True, False, False, wait)

    def test_start_failure_retries_once_and_records_success(self):
        with patch('subprocess.Popen') as spawn:
            child = spawn.return_value
            proc = child.__enter__.return_value
            proc.stdout = [json.dumps({'type': 'turn.completed'})]
            proc.wait.return_value = 0
            spawn.side_effect = [OSError(), child]
            self.resume()
            self.resume()
            self.assertEqual(spawn.call_count, 2)
            self.assertEqual(self.history()[self.digest], 'completed')

    def test_bounded_retry_and_changed_file(self):
        with patch('subprocess.Popen', side_effect=OSError()) as spawn:
            self.resume()
            self.assertEqual(spawn.call_count, 2)
            self.assertEqual(self.history()[self.digest], 'failed')
            self.resume(lambda seconds: self.target.unlink())
            self.assertEqual(spawn.call_count, 3)

    def test_no_replay_after_uncertain_execution_or_old_digest(self):
        with patch('subprocess.Popen') as spawn:
            self.lock.write_text(self.digest)
            self.resume()
            spawn.assert_not_called()
            self.lock.write_text('')
            proc = spawn.return_value.__enter__.return_value
            proc.stdout = [json.dumps({'type': 'thread.started', 'thread_id': 'demo'})]
            proc.wait.return_value = 1
            self.resume()
            self.resume()
            self.assertEqual(self.history()[self.digest], 'uncertain')
            spawn.assert_called_once()

    def test_atomic_failure_preserves_last_record(self):
        history = {}
        runner['record_status'](self.path, history, self.digest, 'starting')
        with patch('os.replace', side_effect=OSError()), self.assertRaises(OSError):
            runner['record_status'](self.path, history, self.digest, 'completed')
        self.assertEqual(history, self.history())
        self.assertEqual(history[self.digest], 'starting')
        with patch('subprocess.Popen') as spawn:
            self.resume()
            spawn.assert_not_called()
        self.assertEqual(set(self.project.iterdir()), {self.path, self.lock, self.target})

    def test_corrupt_record_is_not_overwritten(self):
        for data in ('{', '[]', '{"bad": "completed"}'):
            self.path.write_text(data)
            with self.assertRaises(ValueError):
                self.resume()
            self.assertEqual(self.path.read_text(), data)


class HandoffPromptTests(unittest.TestCase):
    def handoff(self, text):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / 'HANDOFF.md'
        path.write_text(text, encoding='utf-8')
        return path

    def test_opening_names_next_iteration_from_heading(self):
        path = self.handoff('# 支付双后端对照 · 01～23 已合入，下一版 24 交班前查在途款\n\n## 1. 当前总目标\n目标 已完成 验证 下一步 约束\n')
        prompt = runner['resume_prompt'](path)
        self.assertEqual(prompt, '继续第 24 版迭代（交班前查在途款）：' + runner['CONTINUE'])
        for phrase in ('MISSION.md', '不要停在阶段成果', '250K', '下一场开场白', '新开一个会话', '继续执行', '仅执行原任务授权范围内的工作',
                       '第 30 轮'):
            self.assertIn(phrase, prompt)

    def test_opening_prefers_next_iteration_over_completed_one(self):
        path = self.handoff('# 支付双后端对照 · 第 24 版已合入并复验，下一版 25 支付轨迹\n目标 已完成 验证 下一步 约束\n')
        self.assertEqual(runner['resume_prompt'](path),
                         '继续第 25 版迭代（支付轨迹）：' + runner['CONTINUE'])

    def test_opening_names_ordinal_iteration_and_drops_separator(self):
        path = self.handoff('# 第 25 版迭代：修复结算清单分页与筛选条件\n目标 已完成 验证 下一步 约束\n')
        self.assertEqual(runner['resume_prompt'](path),
                         '继续第 25 版迭代（修复结算清单分页与筛选条件）：' + runner['CONTINUE'])

    def test_opening_accepts_iteration_word_and_leading_number(self):
        for heading in ('# 迭代 26 · 在途款清单续查', '# 26 · 在途款清单续查'):
            path = self.handoff(heading + '\n目标 已完成 验证 下一步 约束\n')
            self.assertEqual(runner['resume_prompt'](path),
                             '继续第 26 版迭代（在途款清单续查）：' + runner['CONTINUE'])

    def test_opening_uses_heading_when_it_has_no_iteration_number(self):
        path = self.handoff('# 在途款分页修复\n目标 已完成 验证 下一步 约束\n')
        self.assertEqual(runner['resume_prompt'](path), '继续「在途款分页修复」：' + runner['CONTINUE'])

    def test_opening_keeps_base_prompt_without_heading_or_file(self):
        path = self.handoff('目标 已完成 验证 下一步 约束\n')
        self.assertEqual(runner['resume_prompt'](path), runner['PROMPT'])
        self.assertEqual(runner['resume_prompt'](path.with_name('missing.md')), runner['PROMPT'])

    def test_opening_prefers_the_line_the_handoff_wrote(self):
        opening = '继续第 25 版迭代（支付轨迹）：请先读 AGENTS.md、MISSION.md 与 HANDOFF.md，核对现状后从下一步继续，不要停在阶段成果。'
        path = self.handoff('# 支付双后端对照 · 第 24 版已合入，下一版 25 支付轨迹\n\n## 4. 未完成事项与下一步第一条指令\n\n**下一场开场白**：' + opening + '\n\n1. 下一步\n\n目标 已完成 验证 下一步 约束\n')
        self.assertEqual(runner['resume_prompt'](path), opening + '\n\n' + runner['CONTINUE'])

    def test_opening_uses_last_reply_when_handoff_has_no_line(self):
        path = self.handoff('# 支付双后端对照 · 第 24 版已合入，下一版 25 支付轨迹\n目标 已完成 验证 下一步 约束\n')
        reply = '已收尾。\n下一场开场白：继续第 25 版迭代（支付轨迹）\n持续任务：HANDOFF｜第 25 版待做'
        self.assertEqual(runner['resume_prompt'](path, reply=reply),
                         '继续第 25 版迭代（支付轨迹）\n\n' + runner['CONTINUE'])

    def test_last_reply_reads_the_latest_completed_message(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        rollout = Path(folder.name) / 'rollout.jsonl'
        records = [
            {'type': 'session_meta', 'payload': {}},
            {'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': '旧回复'}},
            {'type': 'event_msg', 'payload': {'type': 'task_complete', 'last_agent_message': '下一场开场白：继续第 25 版迭代（支付轨迹）'}},
        ]
        rollout.write_text('\n'.join(json.dumps(record) for record in records) + '\n', encoding='utf-8')
        self.assertEqual(runner['last_reply'](rollout), '下一场开场白：继续第 25 版迭代（支付轨迹）')
        self.assertIsNone(runner['last_reply'](rollout.with_name('missing.jsonl')))

    def test_launch_gives_child_the_iteration_prompt(self):
        path = self.handoff('# 第 24 版 · 在途款\n目标 已完成 验证 下一步 约束\n')
        with patch('subprocess.Popen') as spawn:
            process = spawn.return_value.__enter__.return_value
            process.wait.return_value = 0
            process.stdout = [json.dumps({'type': 'turn.completed'})]
            runner['launch']('codex', str(path.parent), 'magpie', 'pirten/model', managed=True)
            command = spawn.call_args.args[0]
            self.assertEqual(command[-1], '继续第 24 版迭代（在途款）：' + runner['CONTINUE'])

    def test_completed_session_accepts_handoff_status_marker(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        directory = folder.name
        project = Path(directory)
        path = project / 'rollout.jsonl'
        records = []

        def add(kind, **payload):
            records.append(json.dumps(dict(type=kind, payload=payload,
                                           timestamp=f"1970-01-01T00:00:0{len(records)}Z")))

        add("session_meta", cwd=directory, source="vscode", model_provider="magpie")
        add("event_msg", type="task_started", turn_id="t1")
        add("turn_context", cwd=directory, model="pirten/gpt-6.3-astra", effort="xhigh", turn_id="t1")
        add("event_msg", type="task_complete", turn_id="t1",
            last_agent_message="已更新 HANDOFF.md。\n持续任务：HANDOFF｜第 24 版已验收，下一版为 25")
        path.write_text("\n".join(records) + "\n", encoding="utf-8")
        self.assertEqual(runner["completed_session"](path, project, 2.5), ("magpie", "pirten/gpt-6.3-astra", "xhigh"))
