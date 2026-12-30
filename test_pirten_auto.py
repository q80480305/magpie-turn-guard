import datetime
import errno
import os
import queue
import subprocess
import sys
import json
import runpy
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


runner = runpy.run_path(str(Path(__file__).with_name("pirten-auto.py")))


def fake_pump(*lines):
    def pump(process, events, stop):
        for line in lines:
            events.put(line)
        events.put(None)
    return pump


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
        lines = [json.dumps({"type": kind, "thread_id": thread_id}) for kind in
                 ("thread.started", "turn.started", "item.started", "turn.completed")]
        for show, failure in ((False, None), (True, None), (True, OSError())):
            with patch("subprocess.Popen") as spawn, patch("subprocess.run", side_effect=failure) as opener, \
                    patch.dict(runner["launch"].__globals__, {"pump_stdout": fake_pump(*lines)}):
                process = spawn.return_value.__enter__.return_value
                process.wait.return_value = 0
                process.stdout = Mock()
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
        with patch("subprocess.Popen") as spawn, \
                patch.dict(runner["launch"].__globals__, {"pump_stdout": fake_pump(json.dumps({"type": "turn.completed"}))}):
            process = spawn.return_value.__enter__.return_value
            process.wait.return_value = 0
            process.stdout = Mock()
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
        with patch('subprocess.Popen') as spawn, \
                patch.dict(runner['launch'].__globals__, {'pump_stdout': fake_pump(json.dumps({'type': 'turn.completed'}))}):
            child = spawn.return_value
            proc = child.__enter__.return_value
            proc.stdout = Mock()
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
        with patch('subprocess.Popen') as spawn, \
                patch.dict(runner['launch'].__globals__, {'pump_stdout': fake_pump(json.dumps({'type': 'thread.started', 'thread_id': 'demo'}))}):
            self.lock.write_text(self.digest)
            self.resume()
            spawn.assert_not_called()
            self.lock.write_text('')
            proc = spawn.return_value.__enter__.return_value
            proc.stdout = Mock()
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


class HandoffPhrasingTests(unittest.TestCase):
    def test_handoff_summary_without_literal_checkpoint_word(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            path = project / "rollout.jsonl"
            records = []

            def add(kind, **payload):
                records.append(json.dumps(dict(type=kind, payload=payload,
                                               timestamp=f"1970-01-01T00:00:0{len(records)}Z")))

            add("session_meta", cwd=directory, source="vscode", model_provider="magpie")
            add("event_msg", type="task_started", turn_id="t1")
            add("turn_context", cwd=directory, model="pirten/gpt-6.3-astra", effort="xhigh", turn_id="t1")
            add("event_msg", type="task_complete", turn_id="t1",
                last_agent_message="已按 AGENTS.md 第五节完成收尾，五节交接记录已写入 HANDOFF.md。\n"
                                   "请新开一个会话，首句直接发送：`阅读 HANDOFF.md 继续执行`，即可接续。\n"
                                   "持续任务：HANDOFF｜第 13 版待提交合入。")
            path.write_text("\n".join(records) + "\n")
            self.assertEqual(runner["completed_session"](path, project, 2.5),
                             ("magpie", "pirten/gpt-6.3-astra", "xhigh"))


class StartupHandoffTests(unittest.TestCase):
    def test_touched_since_reads_last_timestamp_when_mtime_is_stale(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rollout.jsonl"
            path.write_text(
                json.dumps({"type": "session_meta", "payload": {}, "timestamp": "1970-01-01T00:00:01Z"}) + "\n"
                + json.dumps({"type": "event_msg", "payload": {}, "timestamp": "1970-01-01T00:00:04Z"}) + "\n",
                encoding="utf-8")
            os.utime(path, (1, 1))
            self.assertLess(path.stat().st_mtime, 3.5)
            self.assertTrue(runner["touched_since"](path, 3.5))
            self.assertFalse(runner["touched_since"](path, 4.5))

    def test_watch_resumes_handoff_written_before_it_started(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = root / "home"
            project = root / "project"
            day = home / "sessions" / "2026" / "12" / "30"
            day.mkdir(parents=True)
            project.mkdir()
            now = time.time()

            def iso(stamp):
                return datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%S.%fZ")

            records = [
                {"type": "session_meta", "payload": {
                    "cwd": str(project), "source": "vscode", "model_provider": "magpie"},
                 "timestamp": iso(now - 12)},
                {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t1"},
                 "timestamp": iso(now - 10)},
                {"type": "turn_context", "payload": {
                    "cwd": str(project), "model": "pirten/gpt-6.3-astra",
                    "effort": "xhigh", "turn_id": "t1"}, "timestamp": iso(now - 9)},
                {"type": "event_msg", "payload": {
                    "type": "task_complete", "turn_id": "t1",
                    "last_agent_message": "交接已写入 HANDOFF.md。请新开会话，阅读 HANDOFF.md 继续执行。"},
                 "timestamp": iso(now - 1)},
            ]
            rollout = day / "rollout-x.jsonl"
            rollout.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")
            handoff_path = project / "HANDOFF.md"
            handoff_path.write_text("目标 已完成 验证 下一步 约束", encoding="utf-8")
            past = now - 5
            os.utime(handoff_path, (past, past))
            with patch("time.sleep"), patch("subprocess.Popen") as spawn, \
                    patch.dict(runner["launch"].__globals__, {"pump_stdout": fake_pump(json.dumps({"type": "turn.completed"}))}):
                process = spawn.return_value.__enter__.return_value
                process.wait.return_value = 0
                process.stdout = Mock()
                runner["watch"](project, home, "codex", managed=False)
                self.assertTrue(spawn.called)
                command = spawn.call_args.args[0]
                self.assertEqual(command[:2], ["codex", "exec"])
                self.assertEqual(command[command.index("--model") + 1], "pirten/gpt-6.3-astra")


class CodexBinaryTests(unittest.TestCase):
    def test_skips_binary_without_required_exec_flags(self):
        old = "C:/fake/old/codex.exe"
        new = "C:/fake/new/codex.exe"

        def fake_run(command, **kwargs):
            text = "--approvals-reviewer --effort" if command[0] == new else "--sandbox"
            return subprocess.CompletedProcess(command, 0, stdout=text)

        with patch("subprocess.run", side_effect=fake_run):
            self.assertEqual(runner["codex_binary"]([old, new]), new)
            self.assertEqual(runner["codex_binary"]([old]), old)
            self.assertIsNone(runner["codex_binary"]([]))

    def test_launch_uses_full_access_sandbox(self):
        with patch("subprocess.Popen") as spawn, \
                patch.dict(runner["launch"].__globals__, {"pump_stdout": fake_pump(json.dumps({"type": "turn.completed"}))}):
            process = spawn.return_value.__enter__.return_value
            process.wait.return_value = 0
            process.stdout = Mock()
            runner["launch"]("codex", "C:/demo", "magpie", "pirten/model", managed=True)
            command = spawn.call_args.args[0]
            self.assertEqual(command[command.index("--sandbox") + 1], "danger-full-access")


class RelabelledProviderTests(unittest.TestCase):
    def test_route_accepts_openai_provider_only_for_pirten_models(self):
        self.assertTrue(runner["route"]("openai", "pirten/gpt-6.3-astra"))
        self.assertFalse(runner["route"]("openai", "gpt-5.1-codex"))

    def test_completed_session_accepts_relabelled_openai_session(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            path = project / "rollout.jsonl"
            records = []

            def add(kind, **payload):
                records.append(json.dumps(dict(type=kind, payload=payload,
                                               timestamp=f"1970-01-01T00:00:0{len(records)}Z")))

            add("session_meta", cwd=directory, source="exec", model_provider="openai")
            add("event_msg", type="task_started", turn_id="t1")
            add("turn_context", cwd=directory, model="pirten/gpt-6.3-astra", effort="xhigh", turn_id="t1")
            add("event_msg", type="task_complete", turn_id="t1",
                last_agent_message="交接已写入 HANDOFF.md。请新开会话，阅读 HANDOFF.md 继续执行。")
            path.write_text("\n".join(records) + "\n")
            self.assertEqual(runner["completed_session"](path, project, 2.5),
                             ("openai", "pirten/gpt-6.3-astra", "xhigh"))

    def test_launch_maps_relabelled_openai_to_magpie(self):
        with patch("subprocess.Popen") as spawn, \
                patch.dict(runner["launch"].__globals__, {"pump_stdout": fake_pump(json.dumps({"type": "turn.completed"}))}):
            process = spawn.return_value.__enter__.return_value
            process.wait.return_value = 0
            process.stdout = Mock()
            runner["launch"]("codex", "C:/demo", "openai", "pirten/gpt-6.3-astra", "xhigh", managed=True)
            command = spawn.call_args.args[0]
            self.assertEqual(command[command.index("-c") + 1], 'model_provider="magpie"')
            self.assertEqual(command[command.index("--model") + 1], "pirten/gpt-6.3-astra")


class LaunchExitTests(unittest.TestCase):
    def test_launch_ends_child_that_never_closes_stdout_after_turn_completed(self):
        def stuck_pump(process, events, stop):
            events.put(json.dumps({"type": "turn.completed"}) + "\n")
            stop.wait(60)

        stop = Mock()
        with patch("subprocess.Popen") as spawn, \
                patch.dict(runner["launch"].__globals__,
                           {"EXIT_GRACE": 0.3, "stop_process": stop, "pump_stdout": stuck_pump}):
            process = spawn.return_value.__enter__.return_value
            process.poll.return_value = None
            process.wait.side_effect = subprocess.TimeoutExpired("codex", 1)
            process.stdout = Mock()
            started = time.time()
            runner["launch"]("codex", "C:/demo", "magpie", "pirten/model", managed=True)
            self.assertLess(time.time() - started, 10)
            stop.assert_called_once_with(process)

    def test_launch_treats_completed_turn_as_finished_even_if_child_exits_nonzero(self):
        with patch("subprocess.Popen") as spawn, \
                patch.dict(runner["launch"].__globals__, {"pump_stdout": fake_pump(json.dumps({"type": "turn.completed"}))}):
            process = spawn.return_value.__enter__.return_value
            process.wait.return_value = 1
            process.stdout = Mock()
            runner["launch"]("codex", "C:/demo", "magpie", "pirten/model", managed=True)

    def test_launch_fails_without_turn_completed(self):
        with patch("subprocess.Popen") as spawn, \
                patch.dict(runner["launch"].__globals__, {"pump_stdout": fake_pump("not json\n")}):
            process = spawn.return_value.__enter__.return_value
            process.stdout = Mock()
            with self.assertRaises(SystemExit):
                runner["launch"]("codex", "C:/demo", "magpie", "pirten/model", managed=True)

    def test_pump_stdout_exits_while_child_keeps_pipe_open(self):
        script = "import json, time; print(json.dumps({'type': 'turn.completed'}), flush=True); time.sleep(30)"
        process = subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
        self.addCleanup(lambda: runner["stop_process"](process))
        events = queue.Queue()
        stop = threading.Event()
        reader = threading.Thread(target=runner["pump_stdout"], args=(process, events, stop), daemon=True)
        reader.start()
        line = events.get(timeout=10)
        self.assertEqual(json.loads(line)["type"], "turn.completed")
        stop.set()
        reader.join(timeout=3)
        self.assertFalse(reader.is_alive())
        process.stdout.close()

    def test_stop_process_terminates_running_child(self):
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        runner["stop_process"](process)
        self.assertIsNotNone(process.poll())
