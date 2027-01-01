import errno
import io
import os
import subprocess
import sys
import json
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch


runner = runpy.run_path(str(Path(__file__).with_name("pirten-auto.py")))
PIRTEN_TURN_LIMIT = (
    'Pirten 开发者计划: 当前会话已达 80 轮上限，请新开会话继续。上限按历史助手轮数计算，'
    '工具调用也可能增加轮数。本次请求不计分，已有记录仍按会话质量判定。 (HTTP 400, invalid_request_error)'
)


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

    def test_open_completed_thread_after_exit_without_resubmitting(self):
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

    def test_reopen_after_writer_exits_even_if_desktop_was_opened_earlier(self):
        thread_id = "12345678-1234-1234-1234-123456789abc"
        for already_opened in (False, True):
            with self.subTest(already_opened=already_opened), patch('subprocess.Popen') as spawn:
                process = spawn.return_value.__enter__.return_value
                process.stdout = [json.dumps({'type': 'item.started', 'item': {'type': 'command_execution'}}),
                                  json.dumps({'type': 'turn.completed'})]
                process.wait.return_value = 0
                events = Mock()
                events.attach_mock(process.wait, 'exit')
                with patch.dict(runner['launch'].__globals__, show_thread=events.show):
                    runner['launch']('codex', '/tmp/demo', 'magpie', 'pirten/demo', managed=True,
                                     show=True, resume_thread=thread_id, already_opened=already_opened)
                early = [] if already_opened else [call.show(thread_id)]
                self.assertEqual(events.mock_calls, early + [call.exit(), call.show(thread_id)])
                spawn.assert_called_once()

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

    def test_find_handoff_bash_non_windows_uses_shutil_which(self):
        for platform in ("darwin", "linux"):
            with self.subTest(platform=platform), patch.object(sys, "platform", platform), \
                    patch("shutil.which", return_value="/usr/bin/bash") as which:
                self.assertEqual(runner["find_handoff_bash"](), "/usr/bin/bash")
                which.assert_called_once_with("bash")

    def test_is_wsl_bash_identifies_windows_wsl_stubs(self):
        env = {
            "SystemRoot": r"C:\Windows",
            "LOCALAPPDATA": r"C:\Users\alice\AppData\Local",
            "ProgramFiles": r"C:\Program Files",
        }
        wsl_paths = [
            r"C:\WINDOWS\system32\bash.EXE",
            r"C:/Windows/System32/bash.exe",
            r"C:\Windows\Sysnative\bash.exe",
            r"C:\Windows\SysWOW64\bash.exe",
            r"C:\Users\alice\AppData\Local\Microsoft\WindowsApps\bash.EXE",
            r"C:\Users\alice\AppData\Local\Microsoft\WindowsApps\MicrosoftCorporationII.WindowsSubsystemForLinux_8wekyb3d8bbwe\bash.exe",
            r"C:\Program Files\WSL\bash.exe",
        ]
        for path in wsl_paths:
            with self.subTest(wsl=path):
                self.assertTrue(runner["is_wsl_bash"](path, env))
        # App Execution Aliases in WindowsApps can raise OSError on resolve().
        with patch.object(Path, "resolve", side_effect=OSError("unresolvable reparse point")):
            self.assertTrue(runner["is_wsl_bash"](r"C:\Users\alice\AppData\Local\Microsoft\WindowsApps\bash.exe", env))
        for path in (
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
            r"C:\msys64\usr\bin\bash.exe",
            r"C:\cygwin64\bin\bash.exe",
        ):
            with self.subTest(valid=path):
                self.assertFalse(runner["is_wsl_bash"](path, env))

    def test_find_handoff_bash_skips_wsl_stubs_and_cwd_decoy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            win = root / "Windows"
            sys32 = win / "System32"
            apps = root / "LocalAppData" / "Microsoft" / "WindowsApps"
            msys = root / "msys64" / "usr" / "bin"
            cwd_dir = root / "cwd"
            for d in (sys32, apps, msys, cwd_dir):
                d.mkdir(parents=True)
            (sys32 / "bash.exe").write_bytes(b"")
            (apps / "bash.exe").write_bytes(b"")
            (cwd_dir / "bash.exe").write_bytes(b"")
            real_bash = msys / "bash.exe"
            real_bash.write_bytes(b"")
            env = {
                "SystemRoot": str(win),
                "LOCALAPPDATA": str(root / "LocalAppData"),
                "PATH": os.pathsep.join([str(sys32), str(sys32), str(apps), f'"{msys}"']),
                "PATHEXT": ".COM;.EXE;.BAT;.CMD",
            }
            old_cwd = os.getcwd()
            try:
                os.chdir(cwd_dir)
                with patch.object(sys, "platform", "win32"):
                    self.assertEqual(runner["find_handoff_bash"](env), str(real_bash))
            finally:
                os.chdir(old_cwd)

    def test_find_handoff_bash_derives_git_bash_from_git_layouts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            win = root / "Windows"
            sys32 = win / "System32"
            sys32.mkdir(parents=True)
            (sys32 / "bash.exe").write_bytes(b"")

            # 1. Standard Git\cmd\git.exe prefers Git\bin\bash.exe over Git\usr\bin\bash.exe.
            git_root = root / "CustomGit"
            (git_root / "cmd").mkdir(parents=True)
            (git_root / "bin").mkdir(parents=True)
            (git_root / "usr" / "bin").mkdir(parents=True)
            (git_root / "cmd" / "git.exe").write_bytes(b"")
            bin_bash = git_root / "bin" / "bash.exe"
            usr_bash = git_root / "usr" / "bin" / "bash.exe"
            bin_bash.write_bytes(b"")
            usr_bash.write_bytes(b"")
            shim_dir = root / "OtherShim"
            shim_dir.mkdir()
            (shim_dir / "git.exe").write_bytes(b"")

            env = {
                "SystemRoot": str(win),
                "PATH": os.pathsep.join([str(sys32), str(shim_dir), str(git_root / "cmd")]),
                "PATHEXT": ".EXE;.CMD",
            }
            with patch.object(sys, "platform", "win32"):
                self.assertEqual(runner["find_handoff_bash"](env), str(bin_bash))
                # Falls back to usr\bin\bash.exe if bin\bash.exe is absent.
                bin_bash.unlink()
                self.assertEqual(runner["find_handoff_bash"](env), str(usr_bash))

            # 2. Git\mingw64\bin\git.exe resolves back to Git\usr\bin\bash.exe.
            mingw_bin = git_root / "mingw64" / "bin"
            mingw_bin.mkdir(parents=True)
            (mingw_bin / "git.exe").write_bytes(b"")
            env["PATH"] = os.pathsep.join([str(sys32), str(mingw_bin)])
            with patch.object(sys, "platform", "win32"):
                self.assertEqual(runner["find_handoff_bash"](env), str(usr_bash))

            # 3. Scoop shim derives scoop\apps\git\current\bin\bash.exe.
            scoop = root / "scoop"
            (scoop / "shims").mkdir(parents=True)
            (scoop / "apps" / "git" / "current" / "bin").mkdir(parents=True)
            (scoop / "shims" / "git.exe").write_bytes(b"")
            scoop_bash = scoop / "apps" / "git" / "current" / "bin" / "bash.exe"
            scoop_bash.write_bytes(b"")
            env["PATH"] = os.pathsep.join([str(sys32), str(scoop / "shims")])
            with patch.object(sys, "platform", "win32"):
                self.assertEqual(runner["find_handoff_bash"](env), str(scoop_bash))

    def test_find_handoff_bash_falls_back_to_standard_git_installs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            win = root / "Windows"
            sys32 = win / "System32"
            sys32.mkdir(parents=True)
            (sys32 / "bash.exe").write_bytes(b"")
            prog64 = root / "ProgramFiles64"
            prog_bash = prog64 / "Git" / "bin" / "bash.exe"
            prog_bash.parent.mkdir(parents=True)
            prog_bash.write_bytes(b"")

            env = {
                "SystemRoot": str(win),
                "PATH": str(sys32),
                "ProgramW6432": str(prog64),
            }
            with patch.object(sys, "platform", "win32"):
                self.assertEqual(runner["find_handoff_bash"](env), str(prog_bash))

            # Per-user install under LOCALAPPDATA\Programs\Git when ProgramFiles has no Git.
            prog_bash.unlink()
            local_app = root / "LocalApp"
            local_bash = local_app / "Programs" / "Git" / "bin" / "bash.exe"
            local_bash.parent.mkdir(parents=True)
            local_bash.write_bytes(b"")
            env["LOCALAPPDATA"] = str(local_app)
            with patch.object(sys, "platform", "win32"):
                self.assertEqual(runner["find_handoff_bash"](env), str(local_bash))

    def test_watch_skips_rule_setup_when_only_wsl_bash_is_present(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project = root / "repo"
            (project / ".git").mkdir(parents=True)
            home = root / "codex_home"
            home.mkdir()
            (home / "config.toml").write_text(
                f'[projects.{json.dumps(str(project))}]\ntrust_level = "trusted"\n', encoding="utf-8")
            win = root / "Windows"
            sys32 = win / "System32"
            sys32.mkdir(parents=True)
            (sys32 / "bash.exe").write_bytes(b"")
            wsl_only_env = {"SystemRoot": str(win), "PATH": str(sys32)}
            polls = iter([True])
            with patch.object(sys, "platform", "win32"), \
                    patch.dict(os.environ, wsl_only_env, clear=True), \
                    patch.dict(runner["watch"].__globals__,
                               lock_file=lambda _: None,
                               watch_stdin=lambda: lambda timeout: next(polls) if timeout else False), \
                    patch("subprocess.run") as setup, \
                    patch("builtins.print") as report:
                runner["watch"](project, home, "codex", managed=True)
            setup.assert_not_called()
            printed = [c.args[0] for c in report.call_args_list if c.args]
            self.assertTrue(any("未找到 bash" in line for line in printed), printed)
            self.assertTrue(any("已开始监听 Pirten 交接" in line for line in printed), printed)

    def test_watch_appends_bash_dir_to_ctl_sh_path_on_windows(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            project = root / "repo"
            (project / ".git").mkdir(parents=True)
            home = root / "codex_home"
            home.mkdir()
            (home / "config.toml").write_text(
                f'[projects.{json.dumps(str(project))}]\ntrust_level = "trusted"\n', encoding="utf-8")
            usr_bin = root / "Git" / "usr" / "bin"
            usr_bin.mkdir(parents=True)
            bash_path = usr_bin / "bash.exe"
            bash_path.write_bytes(b"")
            polls = iter([True])
            with patch.object(sys, "platform", "win32"), \
                    patch.dict(os.environ, {"PATH": str(root / "other")}, clear=True), \
                    patch.dict(runner["watch"].__globals__,
                               lock_file=lambda _: None,
                               find_handoff_bash=lambda: str(bash_path),
                               watch_stdin=lambda: lambda timeout: next(polls) if timeout else False), \
                    patch("subprocess.run") as setup:
                runner["watch"](project, home, "codex", managed=True)
            setup.assert_called_once()
            self.assertEqual(setup.call_args.args[0][0], str(bash_path))
            passed_path = setup.call_args.kwargs["env"]["PATH"].split(os.pathsep)
            self.assertIn(str(usr_bin), passed_path)


class LaunchPipeTests(unittest.TestCase):
    def run_cli(self, after_completion):
        popen = subprocess.Popen
        source = "import subprocess, sys, time\nprint('{\"type\":\"turn.completed\"}', flush=True)\n" + after_completion

        def spawn(command, **options):
            if command[0] == 'test-codex':
                command = [sys.executable, '-u', '-c', source]
            return popen(command, **options)

        with patch('subprocess.Popen', side_effect=spawn):
            runner['launch']('test-codex', Path.cwd(), 'magpie', 'pirten/model', managed=True)

    def test_completed_turn_does_not_wait_for_descendant_pipe_eof(self):
        import time

        started = time.monotonic()
        self.run_cli("subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6)'], "
                     "stdout=sys.stdout, stderr=sys.stderr)")
        self.assertLess(time.monotonic() - started, 5)

    def test_nonzero_exit_after_completed_event_remains_uncertain(self):
        with self.assertRaises(runner['LaunchUncertain']):
            self.run_cli('sys.exit(7)')

    def test_exited_cli_drains_split_utf8_and_final_line_with_open_pipe(self):
        cli_lines = runner['cli_lines']
        process = Mock()
        process.poll.return_value = 0
        stream = Mock()
        stream.fileno.return_value = 10
        encoded = '完成\r\n{"type":"turn.completed"}'.encode('utf-8')
        read = Mock(side_effect=[encoded[:2], encoded[2:], None])
        with patch.dict(cli_lines.__globals__, read_pipe=read):
            self.assertEqual(list(cli_lines(process, stream)), [None, '完成', '{"type":"turn.completed"}'])

    def test_busy_descendant_cannot_keep_an_exited_cli_open(self):
        cli_lines = runner['cli_lines']
        process = Mock()
        process.poll.return_value = 0
        stream = Mock()
        stream.fileno.return_value = 10
        with patch.dict(cli_lines.__globals__, read_pipe=lambda fd: b'line\n'), \
                patch('time.monotonic', side_effect=[0, 0, 0.5, 1.1]):
            self.assertEqual(list(cli_lines(process, stream)), ['line', 'line'])

    def test_chatty_cli_is_stopped_after_completed_turn_grace_period(self):
        stop = Mock(wraps=runner['stop_process'])
        with patch.dict(runner['launch'].__globals__, CLI_EXIT_GRACE_SECONDS=0.2, stop_process=stop):
            self.run_cli("for _ in range(200):\n    print('diagnostic')\n    time.sleep(0.02)")
        stop.assert_called_once()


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

    def test_reconcile_starting_releases_stale_marker_without_live_session(self):
        history = {self.digest: 'starting'}
        runner['write_json_atomic'](self.path, history)
        cutoff = self.path.stat().st_mtime + runner['STARTING_STALE_SECONDS']
        runner['reconcile_starting'](self.path, history, [], cutoff - 1)
        self.assertEqual(self.history()[self.digest], 'starting')
        runner['reconcile_starting'](self.path, history, [], cutoff + 1)
        self.assertEqual(self.history()[self.digest], 'uncertain')

    def test_reconcile_starting_preserves_live_session(self):
        history = {self.digest: 'starting'}
        runner['write_json_atomic'](self.path, history)
        now = self.path.stat().st_mtime + runner['STARTING_STALE_SECONDS'] + 60
        live = Mock(active=True, last_activity=now - 1)
        runner['reconcile_starting'](self.path, history, [live], now)
        self.assertEqual(self.history()[self.digest], 'starting')


class ProjectDiscoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.config = self.home / 'config.toml'
        self.sessions = self.home / 'sessions/2026/12/31'
        self.sessions.mkdir(parents=True)
        self.project = self.home / '项目 A'
        self.other = self.home / 'other'
        for project in (self.project, self.other):
            (project / '.git').mkdir(parents=True)
        self.cache = {}
        self.now = self.sessions.stat().st_mtime

    def trust(self, *projects):
        self.config.write_text(''.join(f"[projects.'{p}']\ntrust_level = 'trusted'\n" for p in projects),
                               encoding='utf-8')

    def rollout(self, name, project, provider='magpie', model='pirten/demo', source='vscode', **extra):
        path = self.sessions / f'rollout-{name}.jsonl'
        meta = dict(cwd=str(project), model_provider=provider, source=source, **extra)
        context = dict(cwd=str(project), model=model)
        path.write_text(json.dumps(dict(type='session_meta', payload=meta)) + '\n' +
                        json.dumps(dict(type='turn_context', payload=context)) + '\n', encoding='utf-8')
        return path

    def scan(self):
        trusted = runner['trusted_projects'](self.home)
        return runner['discover_projects'](self.home, trusted, self.cache, self.now)

    def test_trust_is_explicit_and_scoped_to_git_roots(self):
        self.assertEqual(self.scan(), set())
        child = self.project / 'child'
        child.mkdir()
        self.trust(self.project, child, 'relative', self.home / 'missing')
        with self.config.open('a', encoding='utf-8') as stream:
            stream.write(f"[projects.'{self.other}']\ntrust_level = 'untrusted'\n")
        self.assertEqual(runner['trusted_projects'](self.home), {self.project})
        self.rollout('other', self.other)
        self.rollout('child', child)
        self.assertEqual(self.scan(), set())
        self.assertFalse((self.other / 'AGENTS.md').exists())
        self.config.write_text('[projects.unfinished', encoding='utf-8')
        with self.assertRaises(ValueError):
            self.scan()

    def test_discovers_only_native_routes_and_deduplicates_concurrent_sessions(self):
        self.trust(self.project, self.other)
        self.rollout('unrelated', self.project, model='another/model')
        self.rollout('alias', self.project, provider='mirror')
        self.rollout('agent', self.project, source={'subagent': {}})
        self.rollout('fork', self.other, forked_from_id='parent')
        (self.sessions / 'rollout-damaged.jsonl').write_text('not json\n', encoding='utf-8')
        self.assertEqual(self.scan(), set())
        self.rollout('native', self.project, provider='pirten', model='demo', source='cli')
        self.rollout('second', self.project, source='exec')
        self.rollout('magpie', self.other, source='appServer')
        self.assertEqual(self.scan(), {self.project, self.other})
        self.trust(self.other)
        self.assertEqual(self.scan(), {self.other})

    def test_incremental_discovery_waits_for_complete_matching_context_and_retires_idle_project(self):
        self.trust(self.project)
        path = self.rollout('partial', self.project, model='other')
        self.assertEqual(self.scan(), set())
        with path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(dict(type='turn_context', payload=dict(cwd=str(self.other), model='pirten/demo'))) + '\n')
            stream.write(json.dumps(dict(type='turn_context', payload=dict(cwd=str(self.project), model='pirten/demo'))))
        self.assertEqual(self.scan(), set())
        with path.open('a', encoding='utf-8') as stream:
            stream.write('\n')
        self.assertEqual(self.scan(), {self.project})
        self.now += 4000
        self.assertEqual(self.scan(), set())
        self.assertFalse(self.cache)

    def test_pending_retry_survives_without_recent_sessions_only_while_trusted(self):
        self.trust(self.project, self.other)
        state = self.home / 'magpie-turn-guard'
        state.mkdir()
        key = runner['project_key'](self.project)
        (state / (key + '.retry.json')).write_text('{}', encoding='utf-8')
        other = state / (runner['project_key'](self.other) + '.json')
        other.write_text(json.dumps({'a' * 64: 'starting'}), encoding='utf-8')
        self.assertEqual(self.scan(), {self.project, self.other})
        self.trust(self.other)
        other.write_text(json.dumps({'a' * 64: 'completed'}), encoding='utf-8')
        self.assertEqual(self.scan(), set())

    def test_revocation_before_watcher_setup_prevents_rule_writes_and_launch(self):
        self.trust(self.other)
        with patch.dict(runner['watch'].__globals__, watch_stdin=lambda: lambda _: False), \
                patch('subprocess.run') as setup, patch('subprocess.Popen') as launch:
            runner['watch'](self.project, self.home, 'codex', managed=True)
            setup.assert_not_called()
            launch.assert_not_called()


class LimitRecoveryTests(unittest.TestCase):
    def setUp(self):
        import time
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / 'project'
        self.project.mkdir()
        (self.project / ".git").mkdir()
        self.sessions = self.root / 'sessions/2026/12/30'
        self.sessions.mkdir(parents=True)
        self.file = self.sessions / 'rollout-current.jsonl'
        self.now = time.time()
        self.records = []
        self.add('session_meta', cwd=str(self.project), source='vscode', model_provider='magpie', id='primary')
        self.add('event_msg', type='task_started', turn_id='a')
        self.add('turn_context', model='pirten/demo', cwd=str(self.project), turn_id='a', effort='high')
        self.add('response_item', type='message', role='user', content='继续验证手机页面')
        self.add('response_item', type='custom_tool_call', call_id='tool')
        self.add('response_item', type='custom_tool_call_output', call_id='tool', output='ignored output')
        for _ in range(100):
            self.add('event_msg', type='token_count')
        self.add('event_msg', type='task_complete', turn_id='a', error={
            'message': 'Pirten 开发者计划: 本会话累计调用已达 100 次上限，HTTP 400, invalid_request_error'})

    def add(self, category, **payload):
        from datetime import datetime, timezone
        stamp = datetime.fromtimestamp(self.now - 10, timezone.utc).isoformat()
        self.records.append({'type': category, 'timestamp': stamp, 'payload': payload})

    def save(self, path=None):
        (path or self.file).write_text(''.join(json.dumps(r) + '\n' for r in self.records), encoding='utf-8')

    def read(self):
        self.save()
        session = runner['Session'](self.file, self.project)
        session.read()
        return session

    def test_usage_rebuild_partial_write_and_preemptive_notification(self):
        end = self.records.pop()
        session = self.read()
        with patch.dict(runner['progress'].__globals__, notify=Mock()) as scope:
            runner['progress'](session)
            runner['progress'](session)
            scope['notify'].assert_called_once_with(3)
        with self.file.open('ab') as stream:
            stream.write(json.dumps(end).encode())
        session.read()
        self.assertFalse(session.complete)
        with self.file.open('ab') as stream:
            stream.write(b'\n')
        session.read()
        self.assertEqual(session.calls, 100)
        self.assertTrue(session.limited)
        self.records.append(end)
        self.assertEqual(self.read().calls, 100)

    def test_wrapped_80_turn_failure_continues_once_with_different_local_usage_count(self):
        # The previous exec thread completed, then a new user turn hit the upstream limit.
        original = self.read().recovery()[1]
        self.records[0]['payload']['source'] = 'exec'
        self.records[3]['payload']['content'] = original
        self.records = self.records[:6]  # Through the completed tool call.
        self.add('event_msg', type='token_count')
        self.add('event_msg', type='task_complete', turn_id='a', last_agent_message='验证完成')
        self.add('event_msg', type='task_started', turn_id='b')
        self.add('turn_context', model='pirten/demo', cwd=str(self.project), turn_id='b', effort='persistent')
        self.add('response_item', type='message', role='user', content='再检查桌面布局')
        for _ in range(89):
            self.add('event_msg', type='token_count')
        self.assertFalse(self.read().limited)
        error = {'message': json.dumps({'error': {'type': 'invalid_request_error', 'message': PIRTEN_TURN_LIMIT}}),
                 'codex_error_info': 'other'}
        self.add('event_msg', type='task_complete', turn_id='b', error=error)
        session = self.read()
        self.assertTrue(session.limited)
        self.assertFalse(session.rate_limited)
        self.assertEqual(session.calls, 90)
        (self.root / 'config.toml').write_text(
            f'[projects.{json.dumps(str(self.project))}]\ntrust_level = "trusted"\n', encoding='utf-8')
        launch = Mock()
        for _ in range(2):
            polls = iter([False, False, True])
            with patch.dict(runner['watch'].__globals__, launch=launch, find_handoff_bash=lambda: None,
                            watch_stdin=lambda: lambda timeout: next(polls) if timeout else False):
                runner['watch'](self.project, self.root, 'mock', managed=True, show=True,
                                watch_since_ms=int((self.now - 20) * 1000))
        launch.assert_called_once()
        self.assertTrue(launch.call_args.kwargs['show'])
        self.assertEqual(launch.call_args.args[2:], ('magpie', 'pirten/demo', 'persistent'))
        self.assertEqual(launch.call_args.kwargs['recovery'],
                         runner['recovery_prompt'](90, ['继续验证手机页面', '再检查桌面布局']))

    def test_local_warnings_leave_time_to_finish_before_80_turns(self):
        self.records.pop()
        session = self.read()
        with patch.dict(runner['progress'].__globals__, notify=Mock()) as scope:
            for count, level in ((69, 0), (70, 1), (74, 1), (75, 2), (77, 2), (78, 3), (80, 3)):
                session.calls = count
                runner['progress'](session)
                self.assertEqual(session.level, level)
            self.assertEqual(scope['notify'].call_args_list, [call(1), call(2), call(3)])
        self.assertFalse(session.limited)

    def test_session_limit_is_specific_to_a_reported_turn_or_call_cap(self):
        for message in (PIRTEN_TURN_LIMIT, 'Pirten 本会话已达到 60 轮限制',
                        'Pirten 本会话累计调用已达 95 次上限', 'Pirten 本会话助手轮数已达上限。',
                        'Pirten 本会话累计调用次数已超过80次上限', 'Pirten 当前会话已达 100 轮上限'):
            self.assertTrue(runner['limit_error']({'message': message}), message)
            self.assertFalse(runner['rate_limit_error']({'message': message}), message)
        for message in ('Pirten 当前会话接近 80 轮上限', 'Pirten 当前会话已达 80K tokens 上限',
                        'Pirten 每分钟请求已达 80 次上限 (HTTP 429)', 'Pirten 当前会话已达 0 轮上限',
                        '当前会话已达 80 轮上限', 'Pirten 上限为 80 轮 (HTTP 400, invalid_request_error)'):
            self.assertFalse(runner['limit_error']({'message': message}), message)

    def test_structured_assistant_turn_limit_requires_a_terminal_error(self):
        code = 'assistant_turns_limit'
        self.records[-1]['payload']['error'] = {'message': json.dumps({'error': {'code': code}})}
        self.assertTrue(self.read().limited)
        self.assertTrue(runner['limit_error']({'type': code}))
        self.assertFalse(runner['limit_error']({'message': code}))
        for status in (401, 403, 429):
            error = {'http_status_code': status, 'message': PIRTEN_TURN_LIMIT}
            self.assertFalse(runner['limit_error'](error))
            self.assertEqual(runner['rate_limit_error'](error), status == 429)
        self.records[-1]['payload'].pop('error')
        self.records[-1]['payload']['last_agent_message'] = PIRTEN_TURN_LIMIT
        self.assertFalse(self.read().limited)

    def test_cli_reports_80_turn_limit_instead_of_generic_failure_or_429(self):
        for event in ({'type': 'error', 'message': PIRTEN_TURN_LIMIT},
                      {'type': 'turn.failed', 'error': {'message': PIRTEN_TURN_LIMIT}}):
            with patch('subprocess.Popen') as spawn:
                process = spawn.return_value.__enter__.return_value
                process.stdout = [json.dumps(event)]
                process.wait.return_value = 1
                with self.assertRaises(runner['SessionLimit']):
                    runner['launch']('codex', self.project, 'magpie', 'pirten/demo', managed=True)

    def test_stop_sensitive_missing_output_and_unrelated_errors(self):
        for text in ('停止当前操作', '密码需要确认', 'https://example.org'):
            self.records[3]['payload']['content'] = text
            self.assertIsNone(self.read().recovery()[1])
        self.records[3]['payload']['content'] = '验证页面'
        self.records.pop(5)
        self.assertEqual(self.read().recovery(), (10, None))
        self.records[-1]['payload']['error']['message'] = '429 retry later'
        self.assertFalse(self.read().limited)

    def insert_old_wait(self, **overrides):
        current = self.records[1:]
        self.records = self.records[:1]
        self.records[0]['payload']['source'] = 'exec'
        self.now -= 3600
        self.add('event_msg', type='task_started', turn_id='earlier')
        self.add('turn_context', model='pirten/demo', cwd=str(self.project), turn_id='earlier')
        self.add('response_item', type='message', role='user', content=runner['PROMPT'])
        self.add('response_item', type='custom_tool_call', name='exec', call_id='exec')
        self.add('response_item', type='custom_tool_call_output', call_id='exec',
                 output='Script running with cell ID 1:42\nWall time: 1.0 seconds')
        wait = dict(type='function_call', name='wait', call_id='poll', status='completed',
                    arguments=json.dumps({'cell_id': '1:42', 'yield_time_ms': 990000}))
        wait.update(overrides)
        self.add('response_item', **wait)
        self.add('event_msg', type='item_completed', turn_id='earlier',
                 item={'type': 'CommandExecution', 'status': 'completed'})
        self.now += 3600
        self.records.extend(current)

    def test_old_cell_wait_expires_on_new_user_progress_and_accepts_late_output_once(self):
        self.insert_old_wait()
        end = self.records.pop()
        self.add('event_msg', type='turn_aborted', turn_id='a')
        self.add('event_msg', type='task_started', turn_id='b')
        self.add('turn_context', model='pirten/demo', cwd=str(self.project), turn_id='b', effort='persistent')
        self.add('response_item', type='message', role='user', content='继续继续')
        self.add('event_msg', type='token_count')
        self.add('event_msg', type='task_complete', turn_id='b', error=end['payload']['error'])
        session = self.read()
        self.assertEqual(session.pending, {})
        self.assertFalse(session.unsafe)
        self.assertEqual(session.recovery(), (9, runner['recovery_prompt'](101, ['继续验证手机页面', '继续继续'])))
        self.add('response_item', type='function_call_output', call_id='poll', output='ignored result')
        self.save()
        session.read()
        self.assertEqual(session.recovery(), self.read().recovery())
        self.assertEqual(session.recovery()[0], 9)
        self.records.append(self.records[-1])
        self.assertIsNone(self.read().recovery()[1])

    def test_only_an_expired_non_terminating_poll_of_a_known_cell_can_be_retired(self):
        original = self.records
        for change in [dict(name='exec'), dict(name='wait_agent'), dict(namespace='other'), dict(status='in_progress'),
                       dict(arguments='{}'), dict(arguments='bad'), dict(arguments='[]'),
                       dict(arguments='{"cell_id":"another"}'), dict(arguments='{"cell_id":[]}'),
                       dict(arguments='{"cell_id":"1:42","terminate":true}'),
                       dict(arguments='{"cell_id":"1:42","yield_time_ms":7200000}')]:
            with self.subTest(change=change):
                self.records = original
                self.insert_old_wait(**change)
                self.assertEqual(self.read().recovery(), (10, None))
        self.records = original
        self.insert_old_wait()
        self.records.insert(7, dict(self.records[6], payload=dict(type='apply_patch_call', call_id='write')))
        self.assertIn('write', self.read().pending)
        self.assertIsNone(self.read().recovery()[1])

    def test_wait_in_current_turn_or_without_user_progress_still_blocks(self):
        self.insert_old_wait()
        self.records = self.records[:8] + self.records[-101:]
        self.records[-1]['payload']['turn_id'] = 'earlier'
        self.assertEqual(self.read().recovery(), (10, None))
        self.add('event_msg', type='task_started', turn_id='other')
        self.add('turn_context', model='pirten/demo', cwd=str(self.project), turn_id='other')
        self.add('event_msg', type='token_count')
        self.assertIn('poll', self.read().pending)
        self.add('response_item', type='message', role='user', content='先暂停')
        self.add('event_msg', type='token_count')
        self.assertIn('poll', self.read().pending)

    def test_late_output_must_match_the_pending_call_and_output_type(self):
        output = self.records.pop(5)
        session = self.read()
        self.assertEqual(session.recovery(), (10, None))
        self.records.append(output)
        self.save()
        session.read()
        self.assertEqual(session.recovery()[0], 9)
        output['payload']['type'] = 'function_call_output'
        self.assertIsNone(self.read().recovery()[1])
        output['payload']['call_id'] = 'unrelated'
        self.assertEqual(self.read().recovery(), (10, None))

    def test_recent_events_keep_an_open_rollout_visible_when_mtime_lags(self):
        root, cache = self.root / 'sessions', {}
        self.records.pop()
        self.save()
        old = self.now - 3700
        os.utime(self.file, (old, old))
        scan = runner['changed_sessions']
        self.assertTrue(scan(root, self.project, cache, old - 1)[0].active)
        self.assertTrue(scan(root, self.project, cache, self.now)[0].active)
        self.now += 4000
        self.add('event_msg', type='task_complete', turn_id='a',
                 last_agent_message='请新开会话，阅读 HANDOFF.md 继续执行。')
        with self.file.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(self.records[-1]) + '\n')
        os.utime(self.file, (old, old))
        self.assertTrue(scan(root, self.project, cache, self.now - 3600)[0].confirmed)
        self.assertEqual(scan(root, self.project, cache, self.now), [])

    def test_stale_file_never_overwritten_and_launch_once(self):
        stale = self.project / 'HANDOFF.md'
        stale.write_text('目标 已完成 验证 下一步 约束', encoding='utf-8')
        self.save()
        sleeps = Mock(side_effect=[False, False, False, True])
        launch = Mock()
        with patch.dict(runner['watch'].__globals__, launch=launch), patch('time.sleep', sleeps), patch('time.time', side_effect=[self.now - 20] + [self.now] * 20):
            runner['watch'](self.project, self.root, 'mock')
        launch.assert_called_once()
        prompt = launch.call_args.kwargs['recovery']
        self.assertIn('继续验证手机页面', prompt)
        self.assertNotIn('ignored output', prompt)
        self.assertEqual(stale.read_text(encoding='utf-8'), '目标 已完成 验证 下一步 约束')
        with patch.dict(runner['watch'].__globals__, launch=launch), patch('time.sleep', side_effect=[False, True]):
            runner['watch'](self.project, self.root, 'mock')
        launch.assert_called_once()

    def test_consecutive_limits_preserve_original_task_without_nesting(self):
        original = self.read().recovery()[1]
        self.records[0]['payload']['source'] = 'exec'
        self.records[3]['payload']['content'] = original
        child = self.read()
        self.assertEqual(child.recovery(), (9, original))
        child.calls = 0
        self.assertEqual(child.recovery(), (11, None))
        self.records[3]['payload']['content'] += ' tampered'
        self.assertIsNone(self.read().recovery()[1])

    def test_trusted_handoff_can_continue_after_limit(self):
        self.records[3]['payload']['content'] = runner['PROMPT']
        child = self.read()
        current = (child.started - 1, 'abc')
        self.assertEqual(child.recovery(current, {'abc': 'completed'}), (9, runner['PROMPT']))
        self.assertIsNone(child.recovery(current, {})[1])
        self.assertIsNone(child.recovery((child.started + 1, 'abc'), {'abc': 'completed'})[1])

    def test_handoff_confirmation_requires_a_clear_invitation_or_status(self):
        end = self.records[-1]['payload']
        end.pop('error')
        for message, expected in [
            ('请新开一个会话，首句直接发送：阅读 HANDOFF.md 继续执行，即可接续。', True),
            ('请在新会话中阅读 HANDOFF.md 接续', True),
            ('已更新 HANDOFF.md。\n持续任务：HANDOFF｜下一版为 25', True),
            ('已更新 HANDOFF.md。本次无需新开会话，稍后继续执行。', False),
            ('HANDOFF.md 中有一行持续任务：HANDOFF 的示例。', False),
            ('持续任务：HANDOFF｜缺少交接文件', False),
        ]:
            end['last_agent_message'] = message
            session = self.read()
            self.assertEqual(bool(session.candidate(session.finished)), expected, message)
        end['last_agent_message'] = '请新开会话，阅读 HANDOFF.md 继续执行。'
        self.records[3]['payload']['content'] = '先暂停'
        self.assertFalse(self.read().confirmed)
        self.records[3]['payload']['content'] = '继续工作'
        end['error'] = {'message': 'HTTP 429'}
        self.assertFalse(self.read().confirmed)

    def test_iteration_keeps_the_fixed_authorization_and_recovery_checks(self):
        prompt = runner['handoff_prompt']
        base = runner['PROMPT']
        title = '# 第 23 版已合入，下一版 24\n'
        self.assertEqual(prompt(title), '本次交接为第 24 版迭代。' + base)
        for heading in ('# 第 23 版已合入，下一版为第 24 版', '# 24 · 任务', '# 当前版 #24', '# 迭代 24'):
            self.assertEqual(prompt(heading), '本次交接为第 24 版迭代。' + base)
        self.assertEqual(prompt('# 2026-12-31 交接记录'), base)
        self.assertEqual(prompt(title, '25'), '本次交接为第 25 版迭代。' + base)
        self.assertEqual(prompt('# 未标注版号\n下一场开场白：\n第 27 版'), base)
        tagged = prompt(title + '- **下一场开场白**：继续第 26 版，示例文本不应进入提示。', '25')
        self.assertEqual(tagged, '本次交接为第 26 版迭代。' + base)
        self.records[3]['payload']['content'] = tagged
        child = self.read()
        current = (child.started - 1, 'abc')
        self.assertEqual(child.recovery(current, {'abc': 'completed'}), (9, base))
        self.assertIsNone(child.recovery(current, {})[1])
        self.records[3]['payload']['content'] += ' extra'
        self.assertIsNone(self.read().recovery(current, {'abc': 'completed'})[1])

    def test_watcher_uses_iteration_only_from_the_confirmed_turn(self):
        target = self.project / 'HANDOFF.md'
        self.records.pop()
        self.now += 5
        self.add('event_msg', type='task_complete', turn_id='a',
                 last_agent_message='已更新 HANDOFF.md。\n持续任务：HANDOFF｜已完成\n下一场开场白：继续第 25 版迭代')
        self.save()

        def write_handoff(seconds):
            if seconds:
                if target.exists():
                    return True
                target.write_text('# 第 24 版\n目标 已完成 验证 下一步 约束', encoding='utf-8')
                stamp = self.now - 12
                os.utime(target, (stamp, stamp))
            return False

        launch = Mock()
        with patch.dict(runner['watch'].__globals__, launch=launch), patch('time.sleep', side_effect=write_handoff), \
                patch('time.time', return_value=self.now - 20):
            runner['watch'](self.project, self.root, 'mock')
        launch.assert_called_once()
        self.assertEqual(launch.call_args.kwargs['recovery'], '本次交接为第 25 版迭代。' + runner['PROMPT'])

    def test_newer_session_blocks_auto_start(self):
        self.save()
        self.records = self.records[:4]
        self.records[0]['payload']['id'] = 'other'
        self.save(self.sessions / 'rollout-other.jsonl')
        with patch.dict(runner['watch'].__globals__, launch=Mock()) as scope, patch('time.sleep', side_effect=[False, True]), \
                patch('time.time', side_effect=[self.now - 20] + [self.now] * 20):
            with self.assertRaises(SystemExit):
                runner['watch'](self.project, self.root, 'mock')
            scope['launch'].assert_not_called()


class RateLimitRetryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / 'project'
        self.project.mkdir()
        (self.project / '.git').mkdir()
        (self.root / 'config.toml').write_text(
            f'[projects.{json.dumps(str(self.project), ensure_ascii=False)}]\ntrust_level = "trusted"\n', encoding='utf-8')
        self.sessions = self.root / 'sessions/2026/12/30'
        self.sessions.mkdir(parents=True)
        self.state_dir = self.root / 'magpie-turn-guard'
        self.now = 1798625000.0
        self.thread_id = '22222222-2222-4222-8222-222222222222'
        self.thread_id_2 = '33333333-3333-4333-8333-333333333333'
        self.source_file = self.sessions / 'rollout-2026-12-30T17-27-29-11111111-1111-4111-8111-111111111111.jsonl'
        self.write_limit_source()

    def iso(self, ts):
        from datetime import datetime, timezone
        return datetime.fromtimestamp(ts, timezone.utc).isoformat()

    def make_record(self, ts, category, **payload):
        return {'type': category, 'timestamp': self.iso(ts), 'payload': payload}

    def write_jsonl(self, path, records, mtime=None):
        path.write_text(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in records), encoding='utf-8')
        if mtime is not None:
            os.utime(path, (mtime, mtime))

    def write_limit_source(self):
        records = [
            self.make_record(self.now - 30, 'session_meta', cwd=str(self.project), source='vscode',
                             model_provider='magpie', id='11111111-1111-4111-8111-111111111111'),
            self.make_record(self.now - 30, 'event_msg', type='task_started', turn_id='turn-source'),
            self.make_record(self.now - 29, 'turn_context', model='pirten/demo', cwd=str(self.project),
                             turn_id='turn-source', effort='high'),
            self.make_record(self.now - 29, 'response_item', type='message', role='user', content='继续验证手机页面'),
        ]
        for idx in range(100):
            records.append(self.make_record(self.now - 25 + idx * 0.1, 'event_msg', type='token_count'))
        records.append(self.make_record(self.now - 10, 'event_msg', type='task_complete', turn_id='turn-source', error={
            'message': 'Pirten 开发者计划: 当前会话已达 100 轮上限，请新开会话继续 (HTTP 400, invalid_request_error)',
            'codex_error_info': 'other',
        }))
        self.write_jsonl(self.source_file, records, mtime=self.now - 10)

    def child_path(self, tid=None):
        return self.sessions / f'rollout-2026-12-30T18-00-00-{tid or self.thread_id}.jsonl'

    def state_paths(self):
        import hashlib
        key = hashlib.sha256(os.fsencode(self.project)).hexdigest()
        return self.state_dir / (key + '.json'), self.state_dir / (key + '.retry.json')

    def interrupted_watch(self, outcome):
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)
        prompt = source.recovery()[1]
        state, _ = self.state_paths()
        self.state_dir.mkdir(exist_ok=True)
        runner['record_status'](state, {}, digest, 'starting')
        os.utime(state, (self.now, self.now))
        runner['write_json_atomic'](runner['running_path'](state), {'digest': digest, 'thread_id': self.thread_id})
        records = [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='child'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='child'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=prompt),
            self.make_record(self.now + 1, 'event_msg', type='token_count'),
        ]
        if outcome == 'pending':
            records.extend([
                self.make_record(self.now + 2, 'response_item', type='function_call', name='wait', call_id='pending'),
                self.make_record(self.now + 999, 'event_msg', type='thread_settings_applied'),
            ])
        else:
            if outcome == 'manual':
                records.append(self.make_record(self.now + 2, 'response_item', type='message', role='user',
                                                content='接下来先检查其他修改'))
            payload = {'last_agent_message': '任务完成'} if outcome == 'success' else {
                'error': {'message': 'Pirten 当前会话已达 100 轮上限'}}
            records.append(self.make_record(self.now + 3, 'event_msg', type='task_complete', turn_id='child', **payload))
        self.write_jsonl(self.child_path(), records, mtime=self.now + 1000)
        return state, digest

    def restart_watcher(self, now):
        launch = Mock()
        show = Mock()
        polls = iter([False, False, True])
        with patch.dict(runner['watch'].__globals__, launch=launch, show_thread=show, find_handoff_bash=lambda: None,
                        watch_stdin=lambda: lambda timeout: next(polls) if timeout else False), \
                patch('time.time', return_value=now):
            runner['watch'](self.project, self.root, 'mock', managed=True, show=True)
        return launch, show

    def test_running_cli_publishes_only_its_own_incremental_progress_before_exit(self):
        path = self.child_path()
        cli = runner['launch']
        samples = []
        records = [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='child'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='child'),
            self.make_record(self.now, 'event_msg', type='token_count'),
        ]
        clock = [self.now]

        def events():
            yield json.dumps({'type': 'thread.started', 'thread_id': self.thread_id})
            yield None  # No rollout yet. The previous thread already has 100 usage events.
            self.assertFalse(samples)
            self.write_jsonl(path, records)
            clock[0] += 3
            yield None
            self.assertEqual(samples, [(1, 0)])
            with path.open('a', encoding='utf-8') as stream:
                cmd = self.make_record(self.now + 2, 'response_item', type='function_call', call_id='pending')
                stream.write(json.dumps(cmd) + '\n')
                stream.write(json.dumps(self.make_record(self.now + 3, 'event_msg', type='token_count')))
            clock[0] += 3
            yield None  # Partial line must not cause a spurious update.
            self.assertEqual(samples, [(1, 0)])
            with path.open('a', encoding='utf-8') as stream:
                stream.write('\n')
            clock[0] += 3
            yield None
            self.assertEqual(samples, [(1, 0), (2, 1)])
            clock[0] += 3
            yield json.dumps({'type': 'turn.completed'})

        def report(child):
            samples.append((child.calls, len(child.pending)))

        with patch('subprocess.Popen') as spawn, patch('time.monotonic', side_effect=lambda: clock[0]), \
                patch.dict(cli.__globals__, progress=report):
            process = spawn.return_value.__enter__.return_value
            process.stdout = events()
            process.wait.return_value = 0
            cli('codex', self.project, 'magpie', 'pirten/demo', managed=True, sessions=self.root / 'sessions')
            spawn.assert_called_once()
        self.assertEqual(samples, [(1, 0), (2, 1)])

    def test_restart_matches_completed_thread_without_relaunching(self):
        state, digest = self.interrupted_watch('success')
        launch, show = self.restart_watcher(self.now + 1000)
        launch.assert_not_called()
        show.assert_called_once_with(self.thread_id)
        self.assertEqual(json.loads(state.read_text())[digest], 'completed')
        self.assertFalse(runner['running_path'](state).exists())

    def test_restart_chains_exact_registered_limit_once(self):
        state, digest = self.interrupted_watch('limit')
        launch, show = self.restart_watcher(self.now + 1000)
        show.assert_not_called()
        launch.assert_called_once()
        self.assertIn('继续验证手机页面', launch.call_args.kwargs['recovery'])
        self.assertEqual(json.loads(state.read_text())[digest], 'completed')
        self.restart_watcher(self.now + 1010)[0].assert_not_called()

    def simulate_late_tool(self):
        records = [json.loads(line) for line in self.source_file.read_text(encoding='utf-8').splitlines()]
        records.insert(-1, self.make_record(self.now - 11, 'response_item', type='custom_tool_call',
                                            name='exec', call_id='last'))
        self.write_jsonl(self.source_file, records, self.now - 10)
        session = runner['Session'](self.source_file, self.project)
        session.read()
        return records, runner['recovery_id'](session)

    def test_watcher_rechecks_late_tool_output_and_claims_once_across_restarts(self):
        records, digest = self.simulate_late_tool()
        state, _ = self.state_paths()
        polls = iter([False, False, True])
        with patch.dict(runner['watch'].__globals__, launch=Mock(), find_handoff_bash=lambda: None,
                        watch_stdin=lambda: lambda timeout: next(polls) if timeout else False) as scope, \
                patch('time.time', return_value=self.now), \
                patch('builtins.print') as report:
            runner['watch'](self.project, self.root, 'mock', managed=True, watch_since_ms=(self.now - 60) * 1000)
            scope['launch'].assert_not_called()
            self.assertEqual(report.call_args_list.count(call('PIRTEN_RESULT', 10, flush=True)), 1)
        self.assertEqual(runner['load_history'](state)[digest], 'waiting_tools')
        self.restart_watcher(self.now + 1)[0].assert_not_called()
        records.append(self.make_record(self.now + 3, 'response_item', type='custom_tool_call_output',
                                        call_id='last', output='do not forward'))
        self.write_jsonl(self.source_file, records, self.now + 3)
        launch, _ = self.restart_watcher(self.now + 12)
        launch.assert_called_once()
        self.assertNotIn('do not forward', launch.call_args.kwargs['recovery'])
        self.assertEqual(runner['load_history'](state)[digest], 'completed')
        self.restart_watcher(self.now + 20)[0].assert_not_called()

    def test_never_replay_uncertain_launch_or_resume_after_takeover_or_timeout(self):
        records, digest = self.simulate_late_tool()
        state, _ = self.state_paths()
        self.state_dir.mkdir()
        records.append(self.make_record(self.now + 3, 'response_item', type='custom_tool_call_output',
                                        call_id='last', output='ok'))
        self.write_jsonl(self.source_file, records, self.now + 3)
        for status in ('uncertain', 'completed', 'draft', 'failed'):
            runner['record_status'](state, {}, digest, status)
            self.restart_watcher(self.now + 12)[0].assert_not_called()
        runner['record_status'](state, {}, digest, 'waiting_tools')
        self.restart_watcher(self.now + runner['MAX_RETRY_WINDOW'] + 1)[0].assert_not_called()
        self.assertEqual(runner['load_history'](state)[digest], 'uncertain')
        self.source_file.unlink()
        runner['record_status'](state, {}, digest, 'waiting_tools')
        os.utime(state, (self.now, self.now))
        self.restart_watcher(self.now + runner['MAX_RETRY_WINDOW'] + 1)[0].assert_not_called()
        self.assertEqual(runner['load_history'](state)[digest], 'uncertain')
        for change in [dict(type='message', role='user', content='暂停'),
                       dict(type='function_call', name='exec', call_id='new')]:
            self.write_jsonl(self.source_file, records + [self.make_record(self.now + 4, 'response_item', **change)])
            runner['record_status'](state, {}, digest, 'waiting_tools')
            self.restart_watcher(self.now + 12)[0].assert_not_called()
        self.write_jsonl(self.source_file, records, self.now + 3)
        runner['record_status'](state, {}, digest, 'waiting_tools')
        self.write_jsonl(self.child_path(), [
            self.make_record(self.now + 5, 'session_meta', cwd=str(self.project), source='vscode',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now + 5, 'event_msg', type='task_started', turn_id='new'),
        ], self.now + 5)
        self.restart_watcher(self.now + 12)[0].assert_not_called()
        self.assertEqual(runner['load_history'](state)[digest], 'uncertain')

    def test_restart_ignores_desktop_metadata_and_manual_takeover(self):
        for outcome in ('pending', 'manual'):
            with self.subTest(outcome=outcome):
                state, digest = self.interrupted_watch(outcome)
                with patch('builtins.print') as report:
                    launch, show = self.restart_watcher(self.now + 1000)
                self.assertEqual(call('PIRTEN_RESULT 16', flush=True) in report.call_args_list, outcome == 'pending')
                launch.assert_not_called()
                show.assert_not_called()
                self.assertEqual(json.loads(state.read_text())[digest], 'uncertain')

    def test_rate_limit_error_classification(self):
        classify = runner['rate_limit_error']
        for positive in (
            {'message': "exceeded retry limit, last status: 429 Too Many Requests. Try again later."},
            {'message': 'other', 'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}}},
            {'message': 'stream disconnected before completion: Concurrency limit exceeded for account, please retry later'},
            {'message': 'Pirten 开发者计划: 你今日的免费额度已用完，北京时间零点恢复'},
            {'message': 'Quota exceeded. Check your plan and billing details.', 'codex_error_info': 'usage_limit_exceeded'},
            {'code': 'rate_limit_exceeded', 'message': 'slow down'},
            {'http_status_code': 429, 'message': 'throttled'},
            {'message': 'rate limit exceeded: Pirten 开发者计划: 你今日的免费额度已用完，北京时间零点恢复 (HTTP 429, rate_limit_error)'},
            {'message': json.dumps({'error': {'type': 'rate_limit_error', 'message': 'Pirten 开发者计划: 你今日的免费额度已用完'}})},
        ):
            self.assertTrue(classify(positive), positive)
        for negative in (
            None,
            {'message': 'Pirten 开发者计划: 本会话累计调用已达 100 次上限 (HTTP 400, invalid_request_error)'},
            {'message': 'unexpected status 401 Unauthorized: invalid api key'},
            {'message': 'unexpected status 403 Forbidden: 百轮守护：发现需核实授权的内容'},
            {'message': 'stream disconnected: insufficient balance (HTTP 403, billing_error)'},
            {'message': 'unexpected status 403 Forbidden: 429 rate_limit_exceeded',
             'codex_error_info': {'http_connection_failed': {'http_status_code': 403}}},
            {'message': 'unexpected status 500 Internal Server Error'},
            {'message': 'response_too_many_failed_attempts without 429'},
            {'message': 'ordinary task failure'},
        ):
            self.assertFalse(classify(negative), negative)
        self.assertTrue(runner['limit_error']({
            'message': json.dumps({'error': {'type': 'invalid_request_error',
                                             'message': 'Pirten 开发者计划: 当前会话已达 100 轮上限'}}),
        }))

    def test_429_backoff_resumes_same_thread_and_survives_restart(self):
        clock = [self.now - 15]
        calls = []
        child_file = self.child_path()
        child_records = []

        def fake_popen(command, **kwargs):
            proc = Mock()
            proc.__enter__ = Mock(return_value=proc)
            proc.__exit__ = Mock(return_value=False)
            written = []
            proc.stdin = Mock()
            proc.stdin.__enter__ = Mock(return_value=proc.stdin)
            proc.stdin.__exit__ = Mock(return_value=False)
            proc.stdin.write.side_effect = written.append
            attempt_no = len(calls) + 1
            calls.append((list(command), written))

            def write_child_turn(ok):
                ts = clock[0]
                if not child_records:
                    child_records.append(self.make_record(ts, 'session_meta', cwd=str(self.project), source='exec',
                                                          model_provider='magpie', id=self.thread_id))
                turn_id = f'turn-{attempt_no}'
                child_records.append(self.make_record(ts, 'event_msg', type='task_started', turn_id=turn_id))
                child_records.append(self.make_record(ts, 'turn_context', model='pirten/demo', cwd=str(self.project),
                                                      turn_id=turn_id, effort='high'))
                prompt_text = ''.join(written).strip() or runner['PROMPT']
                child_records.append(self.make_record(ts, 'response_item', type='message', role='user', content=prompt_text))
                if ok:
                    child_records.append(self.make_record(ts + 1, 'event_msg', type='token_count'))
                    child_records.append(self.make_record(ts + 1, 'event_msg', type='task_complete', turn_id=turn_id,
                                                          last_agent_message='done'))
                else:
                    child_records.append(self.make_record(ts + 1, 'event_msg', type='task_complete', turn_id=turn_id, error={
                        'message': 'exceeded retry limit, last status: 429 Too Many Requests. Try again later.',
                        'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
                    }))
                self.write_jsonl(child_file, child_records, mtime=ts + 1)

            if attempt_no <= 2:
                proc.stdout = [
                    json.dumps({'type': 'thread.started', 'thread_id': self.thread_id}),
                    json.dumps({'type': 'turn.started'}),
                    json.dumps({'type': 'error', 'message': 'exceeded retry limit, last status: 429 Too Many Requests. Try again later.'}),
                    json.dumps({'type': 'turn.failed', 'error': {'message': 'exceeded retry limit, last status: 429 Too Many Requests. Try again later.'}}),
                ]
                proc.wait.side_effect = lambda: (write_child_turn(False), 1)[1]
            else:
                proc.stdout = [
                    json.dumps({'type': 'thread.started', 'thread_id': self.thread_id}),
                    json.dumps({'type': 'turn.started'}),
                    json.dumps({'type': 'turn.completed'}),
                ]
                proc.wait.side_effect = lambda: (write_child_turn(True), 0)[1]
            return proc

        # First watcher run: triggers limit -> attempt 1 hits 429 -> desktop appends metadata -> waits 15s -> attempt 2 hits 429 -> stops.
        step = [0]

        def disconnect_first(timeout):
            if timeout == 0:
                return False
            step[0] += 1
            if step[0] == 1:
                clock[0] = self.now
                return False
            if step[0] == 2:
                # Simulate Codex Desktop appending thread_settings_applied after opening the thread.
                child_records.append(self.make_record(self.now + 1.2, 'event_msg', type='thread_settings_applied',
                                                      thread_id=self.thread_id))
                self.write_jsonl(child_file, child_records, mtime=self.now + 1.2)
                clock[0] = self.now + 10
                return False
            if step[0] == 3:
                clock[0] = self.now + 16
                return False
            return True

        with patch('subprocess.Popen', side_effect=fake_popen), \
                patch.dict(runner['watch'].__globals__, watch_stdin=lambda: disconnect_first,
                           show_thread=Mock(), find_handoff_bash=lambda: None) as scope, \
                patch('time.time', side_effect=lambda: clock[0]):
            runner['watch'](self.project, self.root, 'mock', managed=True, desktop=False, show=True)
            scope['show_thread'].assert_not_called()

        self.assertEqual(len(calls), 2)
        self.assertNotIn('resume', calls[0][0])
        self.assertIn('resume', calls[1][0])
        self.assertEqual(calls[1][0][-2:], [self.thread_id, '-'])
        self.assertEqual(''.join(calls[1][1]).strip(), runner['RETRY_PROMPT'])

        state_path, retry_path = self.state_paths()
        history = json.loads(state_path.read_text(encoding='utf-8'))
        retry_data = json.loads(retry_path.read_text(encoding='utf-8'))
        self.assertEqual(list(history.values()), ['retrying'])
        self.assertEqual(retry_data['attempts'], 2)
        self.assertEqual(retry_data['thread_id'], self.thread_id)
        self.assertFalse(retry_data['opened'])
        self.assertNotIn('继续验证手机页面', retry_path.read_text(encoding='utf-8'))
        self.assertGreaterEqual(retry_data['next_retry_at'] - (self.now + 16), 30)

        # Second watcher run (simulated restart): waits until 30s backoff elapses, resumes same thread and completes.
        step2 = [0]

        def disconnect_second(timeout):
            if timeout == 0:
                return False
            step2[0] += 1
            if step2[0] == 1:
                clock[0] = self.now + 30
                return False
            if step2[0] == 2:
                clock[0] = self.now + 50
                return False
            return True

        with patch('subprocess.Popen', side_effect=fake_popen), \
                patch.dict(runner['watch'].__globals__, watch_stdin=lambda: disconnect_second,
                           show_thread=Mock(), find_handoff_bash=lambda: None) as scope, \
                patch('time.time', side_effect=lambda: clock[0]):
            runner['watch'](self.project, self.root, 'mock', managed=True, desktop=False, show=True)
            scope['show_thread'].assert_called_once_with(self.thread_id)

        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[2][0][-2:], [self.thread_id, '-'])
        self.assertFalse(retry_path.exists())
        self.assertEqual(list(json.loads(state_path.read_text(encoding='utf-8')).values()), ['completed'])

    def test_resumed_thread_hitting_limit_chains_without_nesting(self):
        source = runner['Session'](self.source_file, self.project)
        source.read()
        initial_prompt = source.recovery()[1]
        child_file = self.child_path()
        records = [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project),
                             turn_id='t1', effort='high'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=initial_prompt),
            self.make_record(self.now + 1, 'event_msg', type='task_complete', turn_id='t1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
        ]
        self.write_jsonl(child_file, records, mtime=self.now + 1)
        incremental = runner['Session'](child_file, self.project)
        incremental.read()
        self.assertTrue(incremental.rate_limited)
        self.assertFalse(incremental.limited)

        # Append Turn 2 (resume after 429) which reaches 100 calls and hits Pirten limit.
        records.extend([
            self.make_record(self.now + 20, 'event_msg', type='task_started', turn_id='t2'),
            self.make_record(self.now + 20, 'turn_context', model='pirten/demo', cwd=str(self.project),
                             turn_id='t2', effort='high'),
            self.make_record(self.now + 20, 'response_item', type='message', role='user', content=runner['RETRY_PROMPT']),
        ])
        for idx in range(100):
            records.append(self.make_record(self.now + 21 + idx * 0.1, 'event_msg', type='token_count'))
        records.append(self.make_record(self.now + 40, 'event_msg', type='task_complete', turn_id='t2', error={
            'message': 'Pirten 开发者计划: 本会话累计调用已达 100 次上限 (HTTP 400, invalid_request_error)',
            'codex_error_info': 'other',
        }))
        self.write_jsonl(child_file, records, mtime=self.now + 40)
        incremental.read()
        fresh = runner['Session'](child_file, self.project)
        fresh.read()
        for parsed in (incremental, fresh):
            self.assertTrue(parsed.limited)
            self.assertTrue(parsed.retried)
            self.assertEqual(parsed.requests, ['继续验证手机页面'])
            self.assertEqual(parsed.recovery(), (9, initial_prompt))

    def test_mid_session_429_resets_backoff_and_pending_tool_stops(self):
        state_path, retry_path = self.state_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)
        history = {}
        child_file = self.child_path()
        records = [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project),
                             turn_id='t1', effort='high'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=source.recovery()[1]),
            self.make_record(self.now + 1, 'event_msg', type='token_count'),
            self.make_record(self.now + 2, 'event_msg', type='task_complete', turn_id='t1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
        ]
        self.write_jsonl(child_file, records, mtime=self.now + 2)
        prev_retry = {
            'version': 1, 'digest': digest, 'kind': 'limit', 'provider': 'magpie', 'model': 'pirten/demo',
            'effort': 'high', 'thread_id': self.thread_id, 'thread_relpath': None, 'thread_state': None,
            'thread_calls': 0, 'source_session_id': source.session_id, 'source_relpath': None, 'source_state': None,
            'handoff_mtime': None, 'guard_since': source.started, 'attempts': 4,
            'first_failed_at': self.now - 500, 'next_retry_at': self.now, 'opened': True,
        }
        with patch('time.time', return_value=self.now + 3):
            next_retry = runner['schedule_rate_limit_retry'](
                state_path, retry_path, history, (source.finished, digest), self.project,
                ('magpie', 'pirten/demo', 'high'), True, source, self.root / 'sessions', prev_retry, 'limit',
                runner['RateLimit'](self.thread_id, True))
        self.assertIsNotNone(next_retry)
        self.assertEqual(next_retry['attempts'], 1)
        self.assertEqual(next_retry['thread_calls'], 1)
        self.assertEqual(next_retry['next_retry_at'], self.now + 18)

        # Pending unreturned tool call must NOT auto-retry.
        records.insert(4, self.make_record(self.now + 0.5, 'response_item', type='custom_tool_call', call_id='orphan'))
        self.write_jsonl(child_file, records, mtime=self.now + 4)
        runner['clear_retry'](retry_path)
        with patch('time.time', return_value=self.now + 5):
            blocked = runner['schedule_rate_limit_retry'](
                state_path, retry_path, history, (source.finished, digest), self.project,
                ('magpie', 'pirten/demo', 'high'), True, source, self.root / 'sessions', None, 'limit',
                runner['RateLimit'](self.thread_id, False))
        self.assertIsNone(blocked)
        self.assertEqual(history[digest], 'uncertain')
        self.assertFalse(retry_path.exists())

    def test_user_takeover_or_newer_session_cancels_retry(self):
        state_path, retry_path = self.state_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)
        child_file = self.child_path()
        child_records = [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project),
                             turn_id='t1', effort='high'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=source.recovery()[1]),
            self.make_record(self.now + 1, 'event_msg', type='task_complete', turn_id='t1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
        ]
        self.write_jsonl(child_file, child_records, mtime=self.now + 1)
        history = {}
        with patch('time.time', return_value=self.now + 2):
            saved = runner['schedule_rate_limit_retry'](
                state_path, retry_path, history, (source.finished, digest), self.project,
                ('magpie', 'pirten/demo', 'high'), True, source, self.root / 'sessions', None, 'limit',
                runner['RateLimit'](self.thread_id, True))
        self.assertIsNotNone(saved)

        # Case A: User starts a newer manual session while watcher was offline (> 1h before restart).
        manual_file = self.sessions / 'rollout-2026-12-30T19-30-00-manual.jsonl'
        manual_records = [
            self.make_record(self.now + 600, 'session_meta', cwd=str(self.project), source='vscode',
                             model_provider='magpie', id='manual-session'),
            self.make_record(self.now + 600, 'event_msg', type='task_started', turn_id='m1'),
            self.make_record(self.now + 601, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='m1'),
            self.make_record(self.now + 605, 'event_msg', type='task_complete', turn_id='m1', last_agent_message='ok'),
        ]
        self.write_jsonl(manual_file, manual_records, mtime=self.now + 605)
        restart_now = self.now + 5000
        launch = Mock()
        def one_poll():
            polls = [0]
            def _disc(timeout):
                if timeout == 0:
                    return False
                polls[0] += 1
                return polls[0] > 1
            return _disc
        with patch.dict(runner['watch'].__globals__, launch=launch, find_handoff_bash=lambda: None,
                        watch_stdin=one_poll), \
                patch('time.time', return_value=restart_now):
            runner['watch'](self.project, self.root, 'mock', managed=True)
        launch.assert_not_called()
        self.assertFalse(retry_path.exists())
        self.assertEqual(json.loads(state_path.read_text(encoding='utf-8'))[digest], 'uncertain')

        # Case B: User manually sends a follow-up turn inside the retried thread itself.
        manual_file.unlink()
        history = {}
        with patch('time.time', return_value=self.now + 2):
            runner['schedule_rate_limit_retry'](
                state_path, retry_path, history, (source.finished, digest), self.project,
                ('magpie', 'pirten/demo', 'high'), True, source, self.root / 'sessions', None, 'limit',
                runner['RateLimit'](self.thread_id, True))
        child_records.extend([
            self.make_record(self.now + 5, 'event_msg', type='task_started', turn_id='manual-turn'),
            self.make_record(self.now + 5, 'response_item', type='message', role='user', content='我手动继续'),
        ])
        self.write_jsonl(child_file, child_records, mtime=self.now + 5)
        with patch.dict(runner['watch'].__globals__, launch=launch, find_handoff_bash=lambda: None,
                        watch_stdin=one_poll), \
                patch('time.time', return_value=self.now + 30):
            runner['watch'](self.project, self.root, 'mock', managed=True)
        launch.assert_not_called()
        self.assertFalse(retry_path.exists())
        self.assertEqual(json.loads(state_path.read_text(encoding='utf-8'))[digest], 'completed')

    def test_non_transient_errors_window_expiry_and_corrupt_retry_state(self):
        state_path, retry_path = self.state_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)

        # Non-transient 401 stops immediately without scheduling retry.
        with patch('subprocess.Popen') as spawn:
            proc = spawn.return_value.__enter__.return_value
            proc.stdout = [
                json.dumps({'type': 'thread.started', 'thread_id': self.thread_id}),
                json.dumps({'type': 'turn.failed', 'error': {'message': 'unexpected status 401 Unauthorized: invalid api key'}}),
            ]
            proc.wait.return_value = 1
            history = {}
            pending = runner['resume_once'](
                state_path, history, (source.finished, digest), self.project, 'codex',
                ('magpie', 'pirten/demo', 'high'), True, False, False, lambda _: False,
                recovery=source.recovery()[1], session=source, sessions=self.root / 'sessions',
                retry_path=retry_path, kind='limit')
        self.assertIsNone(pending)
        self.assertEqual(history[digest], 'uncertain')
        self.assertFalse(retry_path.exists())

        # Rollout-only usage_limit_exceeded falls back to rollout inspection and schedules retry.
        child_file = self.child_path()
        self.write_jsonl(child_file, [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='t1'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=source.recovery()[1]),
            self.make_record(self.now + 1, 'event_msg', type='task_complete', turn_id='t1', error={
                'message': 'Quota exceeded. Check your plan and billing details.',
                'codex_error_info': 'usage_limit_exceeded',
            }),
        ], mtime=self.now + 1)
        with patch('subprocess.Popen') as spawn, patch('time.time', return_value=self.now + 2):
            proc = spawn.return_value.__enter__.return_value
            proc.stdout = [
                json.dumps({'type': 'thread.started', 'thread_id': self.thread_id}),
                json.dumps({'type': 'turn.failed', 'error': {'message': 'Quota exceeded. Check your plan and billing details.'}}),
            ]
            proc.wait.return_value = 1
            history = {}
            pending = runner['resume_once'](
                state_path, history, (source.finished, digest), self.project, 'codex',
                ('magpie', 'pirten/demo', 'high'), True, False, False, lambda _: False,
                recovery=source.recovery()[1], session=source, sessions=self.root / 'sessions',
                retry_path=retry_path, kind='limit')
        self.assertIsNotNone(pending)
        self.assertEqual(history[digest], 'retrying')

        # Exceeding MAX_RETRY_WINDOW stops cleanly.
        with patch('time.time', return_value=self.now + runner['MAX_RETRY_WINDOW'] + 100):
            expired = runner['schedule_rate_limit_retry'](
                state_path, retry_path, history, (source.finished, digest), self.project,
                ('magpie', 'pirten/demo', 'high'), True, source, self.root / 'sessions', pending, 'limit',
                runner['RateLimit'](self.thread_id, False))
        self.assertIsNone(expired)
        self.assertEqual(history[digest], 'uncertain')

        # Corrupt retry state is rejected and never overwritten.
        for bad in ('{', '{"version": 2}', json.dumps({'version': 1, 'digest': 'bad'})):
            retry_path.write_text(bad, encoding='utf-8')
            with self.assertRaises(ValueError):
                runner['load_retry'](retry_path)
            self.assertEqual(retry_path.read_text(encoding='utf-8'), bad)

    def test_handoff_429_resumes_same_thread_and_chains_on_limit(self):
        target = self.project / 'HANDOFF.md'
        target.write_text('目标 已完成 验证 下一步 约束', encoding='utf-8')
        os.utime(target, (self.now - 5, self.now - 5))
        current = runner['handoff'](target)
        child_file = self.child_path()
        records = [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='t1'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=runner['PROMPT']),
            self.make_record(self.now + 1, 'event_msg', type='task_complete', turn_id='t1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
            self.make_record(self.now + 20, 'event_msg', type='task_started', turn_id='t2'),
            self.make_record(self.now + 20, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='t2'),
            self.make_record(self.now + 20, 'response_item', type='message', role='user', content=runner['RETRY_PROMPT']),
        ]
        for idx in range(100):
            records.append(self.make_record(self.now + 21 + idx * 0.1, 'event_msg', type='token_count'))
        records.append(self.make_record(self.now + 40, 'event_msg', type='task_complete', turn_id='t2', error={
            'message': 'Pirten 开发者计划: 本会话累计调用已达 100 次上限 (HTTP 400, invalid_request_error)',
            'codex_error_info': 'other',
        }))
        self.write_jsonl(child_file, records, mtime=self.now + 40)
        parsed = runner['Session'](child_file, self.project)
        parsed.read()
        self.assertEqual(parsed.recovery(current, {current[1]: 'completed'}), (9, runner['PROMPT']))

    def test_handoff_iteration_survives_a_429_before_thread_creation(self):
        target = self.project / 'HANDOFF.md'
        target.write_text('# 第 23 版\n目标 已完成 验证 下一步 约束', encoding='utf-8')
        current = runner['handoff'](target)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        source.reply_iteration = '25'
        self.state_dir.mkdir()
        state_path, retry_path = self.state_paths()
        history = {}
        args = (state_path, history, current, self.project, 'codex', ('magpie', 'pirten/demo', 'high'),
                True, False, False, lambda _: False)
        launch = Mock(side_effect=[runner['RateLimit'](), None])
        with patch.dict(runner['resume_once'].__globals__, launch=launch):
            runner['resume_once'](*args, kind='handoff', session=source, retry_path=retry_path)
            retry = runner['load_retry'](retry_path)
            self.assertIsNone(retry['thread_id'])
            self.assertNotIn(runner['PROMPT'], retry_path.read_text(encoding='utf-8'))
            runner['resume_once'](*args, retry=retry, retry_path=retry_path)
        self.assertEqual([attempt.kwargs['recovery'] for attempt in launch.call_args_list],
                         ['本次交接为第 25 版迭代。' + runner['PROMPT']] * 2)
        self.assertEqual(history[current[1]], 'completed')
        self.assertFalse(retry_path.exists())

    def test_concurrent_watchers_respect_lock_on_persisted_retry(self):
        import time
        script = Path(__file__).with_name('pirten-auto.py')
        fake_codex = self.root / ('codex.cmd' if os.name == 'nt' else 'codex')
        calls_file = self.root / 'calls.log'
        if os.name == 'nt':
            fake_codex.write_text(
                f'@echo off\r\necho %*>>"{calls_file}"\r\n'
                f'echo {{"type":"thread.started","thread_id":"{self.thread_id}"}}\r\n'
                f'echo {{"type":"turn.completed"}}\r\n', encoding='utf-8')
        else:
            fake_codex.write_text(
                '#!/bin/sh\n'
                f'printf "%s\\n" "$*" >> "{calls_file}"\n'
                f'printf \'{{"type":"thread.started","thread_id":"{self.thread_id}"}}\\n\'\n'
                'printf \'{"type":"turn.completed"}\\n\'\n', encoding='utf-8')
            fake_codex.chmod(0o755)

        state_path, retry_path = self.state_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)
        now = time.time()
        runner['save_retry'](retry_path, {
            'version': 1, 'digest': digest, 'kind': 'limit', 'provider': 'magpie', 'model': 'pirten/demo',
            'effort': 'high', 'thread_id': self.thread_id, 'thread_relpath': None, 'thread_state': None,
            'thread_calls': 0, 'source_session_id': source.session_id, 'source_relpath': None, 'source_state': None,
            'handoff_mtime': None, 'guard_since': now - 20, 'attempts': 1,
            'first_failed_at': now - 5, 'next_retry_at': now + 0.5, 'opened': True,
        })
        history = {}
        runner['record_status'](state_path, history, digest, 'retrying')

        env = dict(os.environ, CODEX_HOME=str(self.root), PATH=str(self.root) + os.pathsep + os.environ.get('PATH', ''))
        cmd = [sys.executable, '-I', '-u', str(script), '--managed', str(self.project)]
        p1 = subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p2 = subprocess.Popen(cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.time() + 15
            while time.time() < deadline and not calls_file.exists():
                time.sleep(0.1)
            self.assertTrue(calls_file.exists(), 'expected persisted retry to run')
            time.sleep(0.6)
            p1.stdin.close()
            p1.wait(timeout=10)
            time.sleep(1.5)
            p2.stdin.close()
            p2.wait(timeout=10)
        finally:
            for proc in (p1, p2):
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None:
                        pipe.close()
        lines = calls_file.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(f'resume {self.thread_id} -', lines[0])
        self.assertFalse(retry_path.exists())
        self.assertEqual(json.loads(state_path.read_text(encoding='utf-8'))[digest], 'completed')

    def test_legacy_uncertain_429_migration_and_guards(self):
        state_path, retry_path = self.state_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)
        prompt = source.recovery()[1]
        child_file = self.child_path()
        base_child = [
            self.make_record(self.now - 4, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now - 4, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now - 4, 'turn_context', model='pirten/demo', cwd=str(self.project),
                             turn_id='t1', effort='persistent'),
            self.make_record(self.now - 4, 'response_item', type='message', role='user', content=prompt),
            self.make_record(self.now - 3, 'event_msg', type='task_complete', turn_id='t1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests. Try again later.',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
            self.make_record(self.now - 2.8, 'event_msg', type='thread_settings_applied', thread_id=self.thread_id),
        ]
        self.write_jsonl(child_file, base_child, mtime=self.now - 2.8)

        def try_recover(now_ts):
            runner['clear_retry'](retry_path)
            hist = {digest: 'uncertain'}
            runner['write_json_atomic'](state_path, hist)
            return runner['recover_legacy_rate_limit_retry'](
                state_path, retry_path, hist, self.root / 'sessions', self.project,
                self.project / 'HANDOFF.md', now_ts), hist

        # Expired (> 26h) must not migrate.
        rec, hist = try_recover(self.now - 3 + runner['MAX_RETRY_WINDOW'] + 10)
        self.assertIsNone(rec)
        self.assertEqual(hist[digest], 'uncertain')
        self.assertFalse(retry_path.exists())

        # Non-exec (manual) session must not migrate.
        manual_child = [dict(r) for r in base_child]
        manual_child[0] = dict(base_child[0], payload=dict(base_child[0]['payload'], source='vscode'))
        self.write_jsonl(child_file, manual_child, mtime=self.now - 2.8)
        rec, _ = try_recover(self.now + 3600)
        self.assertIsNone(rec)

        # Nonzero calls (potential side effects) must not migrate.
        with_calls = list(base_child)
        with_calls.insert(4, self.make_record(self.now - 3.5, 'event_msg', type='token_count'))
        self.write_jsonl(child_file, with_calls, mtime=self.now - 2.8)
        rec, _ = try_recover(self.now + 3600)
        self.assertIsNone(rec)

        # Newer session in project must block migration.
        self.write_jsonl(child_file, base_child, mtime=self.now - 2.8)
        newer_file = self.sessions / 'rollout-2026-12-30T19-00-00-newer.jsonl'
        self.write_jsonl(newer_file, [
            self.make_record(self.now + 100, 'session_meta', cwd=str(self.project), source='vscode',
                             model_provider='magpie', id='newer-manual'),
            self.make_record(self.now + 100, 'event_msg', type='task_started', turn_id='n1'),
            self.make_record(self.now + 101, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='n1'),
            self.make_record(self.now + 102, 'event_msg', type='task_complete', turn_id='n1', last_agent_message='done'),
        ], mtime=self.now + 102)
        rec, _ = try_recover(self.now + 3600)
        self.assertIsNone(rec)
        newer_file.unlink()

        # Desktop draft mode must not migrate inside watch().
        hist = {digest: 'uncertain'}
        runner['write_json_atomic'](state_path, hist)
        runner['clear_retry'](retry_path)
        launch = Mock()
        with patch.dict(runner['watch'].__globals__, launch=launch, find_handoff_bash=lambda: None,
                        watch_stdin=lambda: lambda timeout: timeout > 0), \
                patch('time.time', return_value=self.now + 3600):
            runner['watch'](self.project, self.root, 'mock', managed=True, desktop=True)
        launch.assert_not_called()
        self.assertFalse(retry_path.exists())
        self.assertEqual(json.loads(state_path.read_text(encoding='utf-8'))[digest], 'uncertain')

        # Eligible legacy v1.5.2 incident migrates cleanly in watch() and resumes the exact same thread.
        clock = [self.now + 10800]
        polls = [0]
        def step_disc(timeout):
            if timeout == 0:
                return False
            polls[0] += 1
            if polls[0] == 1:
                clock[0] += 20
                return False
            return True
        with patch.dict(runner['watch'].__globals__, launch=launch, find_handoff_bash=lambda: None,
                        watch_stdin=lambda: step_disc), \
                patch('time.time', side_effect=lambda: clock[0]):
            runner['watch'](self.project, self.root, 'mock', managed=True, desktop=False, show=True)
        launch.assert_called_once()
        self.assertEqual(launch.call_args.kwargs['resume_thread'], self.thread_id)
        self.assertEqual(launch.call_args.kwargs['recovery'], runner['RETRY_PROMPT'])
        self.assertTrue(launch.call_args.kwargs['show'])
        self.assertTrue(launch.call_args.kwargs['already_opened'])
        self.assertEqual(launch.call_args.args[4], 'persistent')
        self.assertFalse(retry_path.exists())
        self.assertEqual(json.loads(state_path.read_text(encoding='utf-8'))[digest], 'completed')

        # Legacy HANDOFF.md 429 incident also migrates cleanly and preserves handoff kind.
        handoff_file = self.project / 'HANDOFF.md'
        handoff_file.write_text('目标 已完成 验证 下一步 约束', encoding='utf-8')
        handoff_mtime = self.now + 50
        os.utime(handoff_file, (handoff_mtime, handoff_mtime))
        handoff_cur = runner['handoff'](handoff_file)
        handoff_source = self.sessions / 'rollout-2026-12-30T18-05-00-44444444-4444-4444-8444-444444444444.jsonl'
        self.write_jsonl(handoff_source, [
            self.make_record(self.now + 40, 'session_meta', cwd=str(self.project), source='vscode',
                             model_provider='magpie', id='44444444-4444-4444-8444-444444444444'),
            self.make_record(self.now + 40, 'event_msg', type='task_started', turn_id='h1'),
            self.make_record(self.now + 41, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='h1'),
            self.make_record(self.now + 60, 'event_msg', type='task_complete', turn_id='h1',
                             last_agent_message='已到交接点，请新开会话，阅读 HANDOFF.md 继续执行\n下一场开场白：第 25 版'),
        ], mtime=self.now + 60)
        handoff_child = self.child_path(self.thread_id_2)
        self.write_jsonl(handoff_child, [
            self.make_record(self.now + 62, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id_2),
            self.make_record(self.now + 62, 'event_msg', type='task_started', turn_id='hc1'),
            self.make_record(self.now + 62, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='hc1'),
            self.make_record(self.now + 62, 'response_item', type='message', role='user', content=runner['PROMPT']),
            self.make_record(self.now + 63, 'event_msg', type='task_complete', turn_id='hc1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
        ], mtime=self.now + 63)
        hist_h = {digest: 'completed', handoff_cur[1]: 'uncertain'}
        runner['write_json_atomic'](state_path, hist_h)
        rec_h = runner['recover_legacy_rate_limit_retry'](
            state_path, retry_path, hist_h, self.root / 'sessions', self.project,
            handoff_file, self.now + 200)
        self.assertIsNotNone(rec_h)
        self.assertEqual(rec_h['kind'], 'handoff')
        self.assertEqual(rec_h['reply_iteration'], '25')
        self.assertEqual(rec_h['digest'], handoff_cur[1])
        self.assertEqual(rec_h['thread_id'], self.thread_id_2)
        self.assertEqual(hist_h[handoff_cur[1]], 'retrying')

    def test_stale_rollout_does_not_loop_on_non_429_resume_failure(self):
        state_path, retry_path = self.state_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)
        child_file = self.child_path()
        self.write_jsonl(child_file, [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='t1'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=source.recovery()[1]),
            self.make_record(self.now + 1, 'event_msg', type='task_complete', turn_id='t1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
        ], mtime=self.now + 1)
        history = {}
        with patch('time.time', return_value=self.now + 2):
            saved = runner['schedule_rate_limit_retry'](
                state_path, retry_path, history, (source.finished, digest), self.project,
                ('magpie', 'pirten/demo', 'high'), True, source, self.root / 'sessions', None, 'limit',
                runner['RateLimit'](self.thread_id, True))
        self.assertIsNotNone(saved)

        # Retry crashes with exit code 2 without writing a new turn to child rollout.
        with patch('subprocess.Popen') as spawn:
            proc = spawn.return_value.__enter__.return_value
            proc.stdout = []
            proc.wait.return_value = 2
            res = runner['resume_once'](
                state_path, history, (source.finished, digest), self.project, 'codex',
                ('magpie', 'pirten/demo', 'high'), True, False, False, lambda _: False,
                recovery=runner['RETRY_PROMPT'], sessions=self.root / 'sessions',
                retry_path=retry_path, retry=saved, kind='limit')
        self.assertIsNone(res)
        self.assertEqual(history[digest], 'uncertain')
        self.assertFalse(retry_path.exists())

    def test_late_source_teardown_and_untracked_child_takeover(self):
        state_path, retry_path = self.state_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)
        history = {}
        # 429 before thread.started (thread_id=None).
        with patch('time.time', return_value=self.now):
            saved = runner['schedule_rate_limit_retry'](
                state_path, retry_path, history, (source.finished, digest), self.project,
                ('magpie', 'pirten/demo', 'high'), True, source, self.root / 'sessions', None, 'limit',
                runner['RateLimit'](None, False))
        self.assertIsNotNone(saved)
        # Append harmless late CommandExecution item_completed after task_complete (as seen in real rollout).
        with self.source_file.open('a', encoding='utf-8') as f:
            f.write(json.dumps(self.make_record(self.now + 5, 'event_msg', type='item_completed',
                                                item={'type': 'CommandExecution', 'id': 'bg-1'})) + '\n')
        action, prompt, src_obj, _ = runner['check_pending_retry'](
            saved, self.now + 20, [source], self.root / 'sessions', self.project,
            self.project / 'HANDOFF.md', None, history, False)
        self.assertEqual(action, 'ready')
        self.assertIn('继续验证手机页面', prompt)
        self.assertIsNotNone(src_obj)

        # Untracked child (thread_state=None) later completes manually -> must cancel retry.
        child_file = self.child_path()
        self.write_jsonl(child_file, [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='t1'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=source.recovery()[1]),
            self.make_record(self.now + 5, 'event_msg', type='task_complete', turn_id='t1', last_agent_message='done'),
        ], mtime=self.now + 5)
        untracked = dict(saved, thread_id=self.thread_id, thread_relpath=None, thread_state=None)
        action, code, status, _ = runner['check_pending_retry'](
            untracked, self.now + 20, [source], self.root / 'sessions', self.project,
            self.project / 'HANDOFF.md', None, history, False)
        self.assertEqual(action, 'cancel')
        self.assertEqual(code, 12)
        self.assertEqual(status, 'completed')

        # Updated HANDOFF.md cancels handoff retry even when thread_id is set and calls == 0.
        handoff_retry = dict(saved, kind='handoff', thread_id=self.thread_id, thread_state=None,
                             thread_calls=0, handoff_mtime=self.now - 5, digest='a' * 64)
        action, code, status, _ = runner['check_pending_retry'](
            handoff_retry, self.now + 2, [source], self.root / 'sessions', self.project,
            self.project / 'HANDOFF.md', (self.now + 1, 'b' * 64), history, False)
        self.assertEqual((action, code, status), ('cancel', 12, 'failed'))

    def test_show_thread_waits_for_real_progress_and_skips_config_warnings(self):
        with patch('subprocess.Popen') as spawn, patch('subprocess.run') as opener:
            proc = spawn.return_value.__enter__.return_value
            proc.stdout = [
                json.dumps({'type': 'thread.started', 'thread_id': self.thread_id}),
                json.dumps({'type': 'item.completed', 'item': {'id': 'item_0', 'type': 'error', 'severity': 'warning', 'message': 'deprecated setting'}}),
                json.dumps({'type': 'turn.started'}),
                json.dumps({'type': 'error', 'message': 'exceeded retry limit, last status: 429 Too Many Requests'}),
                json.dumps({'type': 'turn.failed', 'error': {'message': 'exceeded retry limit, last status: 429 Too Many Requests'}}),
            ]
            proc.stderr = io.StringIO('')
            proc.wait.return_value = 1
            with self.assertRaises(runner['RateLimit']) as raised:
                runner['launch']('codex', self.project, 'magpie', 'pirten/demo', 'high', managed=True, show=True)
            self.assertEqual(raised.exception.thread_id, self.thread_id)
            self.assertFalse(raised.exception.opened)
            opener.assert_not_called()

        # Non-managed show=True still prints agent_message even on the item that triggers show_thread.
        printed = []
        with patch('subprocess.Popen') as spawn, patch('subprocess.run') as opener, \
                patch('builtins.print', side_effect=lambda *args, **kw: printed.append(' '.join(map(str, args)))):
            proc = spawn.return_value.__enter__.return_value
            proc.stdout = [
                json.dumps({'type': 'thread.started', 'thread_id': self.thread_id}),
                json.dumps({'type': 'turn.started'}),
                json.dumps({'type': 'item.completed', 'item': {'id': 'item_1', 'type': 'agent_message', 'text': '已完成校验'}}),
                json.dumps({'type': 'turn.completed'}),
            ]
            proc.stderr = io.StringIO('')
            proc.wait.return_value = 0
            runner['launch']('codex', self.project, 'magpie', 'pirten/demo', 'high', managed=False, show=True)
            self.assertEqual(opener.call_count, 2)
            self.assertIn('已完成校验', printed)

    def test_locked_empty_thread_falls_back_to_fresh_thread_and_tracks_abandoned(self):
        state_path, retry_path = self.state_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)
        initial_prompt = source.recovery()[1]

        # Legacy thread T1 hit 429 at 0 calls and is now exclusively locked by Codex Desktop.
        locked_file = self.child_path(self.thread_id)
        self.write_jsonl(locked_file, [
            self.make_record(self.now - 5, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now - 5, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now - 5, 'turn_context', model='pirten/demo', cwd=str(self.project),
                             turn_id='t1', effort='high'),
            self.make_record(self.now - 5, 'response_item', type='message', role='user', content=initial_prompt),
            self.make_record(self.now - 4, 'event_msg', type='task_complete', turn_id='t1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
            self.make_record(self.now - 3.8, 'event_msg', type='thread_settings_applied', thread_id=self.thread_id),
        ], mtime=self.now - 3.8)
        runner['record_status'](state_path, {}, digest, 'uncertain')

        clock = [self.now]
        calls = []
        fresh_file = self.child_path(self.thread_id_2)
        fresh_records = []

        def fake_popen(command, **kwargs):
            proc = Mock()
            proc.__enter__ = Mock(return_value=proc)
            proc.__exit__ = Mock(return_value=False)
            written = []
            proc.stdin = Mock()
            proc.stdin.__enter__ = Mock(return_value=proc.stdin)
            proc.stdin.__exit__ = Mock(return_value=False)
            attempt_no = len(calls) + 1
            calls.append((list(command), written))

            if attempt_no == 1:
                # Simulate Codex Desktop holding thread-writer-locks/<T1>.lock and closing stdin early.
                proc.stdin.write.side_effect = BrokenPipeError()
                proc.stdout = []
                proc.stderr = io.StringIO(
                    f'ERROR codex_core::session: thread-store conflict: thread {self.thread_id} already has an active writer\n'
                    f'Error: thread/resume: thread/resume failed: thread {self.thread_id} already has an active writer (code -32600)\n'
                )
                proc.wait.return_value = 1
                return proc

            proc.stdin.write.side_effect = written.append
            proc.stderr = io.StringIO('')

            def write_fresh_turn(ok):
                ts = clock[0]
                if not fresh_records:
                    fresh_records.append(self.make_record(ts, 'session_meta', cwd=str(self.project), source='exec',
                                                          model_provider='magpie', id=self.thread_id_2))
                tid = f'fresh-turn-{attempt_no}'
                fresh_records.append(self.make_record(ts, 'event_msg', type='task_started', turn_id=tid))
                fresh_records.append(self.make_record(ts, 'turn_context', model='pirten/demo', cwd=str(self.project),
                                                      turn_id=tid, effort='high'))
                prompt_text = ''.join(written).strip() or runner['PROMPT']
                fresh_records.append(self.make_record(ts, 'response_item', type='message', role='user', content=prompt_text))
                if ok:
                    fresh_records.append(self.make_record(ts + 1, 'event_msg', type='token_count'))
                    fresh_records.append(self.make_record(ts + 1, 'event_msg', type='task_complete', turn_id=tid,
                                                          last_agent_message='done'))
                else:
                    fresh_records.append(self.make_record(ts + 1, 'event_msg', type='task_complete', turn_id=tid, error={
                        'message': 'exceeded retry limit, last status: 429 Too Many Requests',
                        'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
                    }))
                self.write_jsonl(fresh_file, fresh_records, mtime=ts + 1)

            if attempt_no == 2:
                # Fallback fresh thread T2 also hits 429 immediately; must stay unopened/unlocked.
                proc.stdout = [
                    json.dumps({'type': 'thread.started', 'thread_id': self.thread_id_2}),
                    json.dumps({'type': 'turn.started'}),
                    json.dumps({'type': 'error', 'message': 'exceeded retry limit, last status: 429 Too Many Requests'}),
                    json.dumps({'type': 'turn.failed', 'error': {'message': 'exceeded retry limit, last status: 429 Too Many Requests'}}),
                ]
                proc.wait.side_effect = lambda: (write_fresh_turn(False), 1)[1]
            else:
                # After restart, resuming T2 succeeds and opens T2 in Desktop once.
                proc.stdout = [
                    json.dumps({'type': 'thread.started', 'thread_id': self.thread_id_2}),
                    json.dumps({'type': 'turn.started'}),
                    json.dumps({'type': 'item.started', 'item': {'id': 'i1', 'type': 'reasoning'}}),
                    json.dumps({'type': 'turn.completed'}),
                ]
                proc.wait.side_effect = lambda: (write_fresh_turn(True), 0)[1]
            return proc

        step1 = [0]

        def disconnect_one(timeout):
            if timeout == 0:
                return False
            step1[0] += 1
            if step1[0] == 1:
                clock[0] = self.now + 16
                return False
            if step1[0] == 2:
                # Inside prepare_locked_thread_fallback's 2s safety wait.
                clock[0] = self.now + 18
                return False
            return True

        with patch('subprocess.Popen', side_effect=fake_popen), \
                patch.dict(runner['watch'].__globals__, watch_stdin=lambda: disconnect_one,
                           show_thread=Mock(), find_handoff_bash=lambda: None) as scope, \
                patch('time.time', side_effect=lambda: clock[0]):
            runner['watch'](self.project, self.root, 'mock', managed=True, desktop=False, show=True)
            scope['show_thread'].assert_not_called()

        self.assertEqual(len(calls), 2)
        self.assertIn('resume', calls[0][0])
        self.assertEqual(calls[0][0][-2:], [self.thread_id, '-'])
        self.assertNotIn('resume', calls[1][0])
        self.assertEqual(''.join(calls[1][1]).strip(), initial_prompt)

        retry_data = json.loads(retry_path.read_text(encoding='utf-8'))
        self.assertEqual(retry_data['thread_id'], self.thread_id_2)
        self.assertEqual(retry_data['attempts'], 2)
        self.assertFalse(retry_data['opened'])
        self.assertEqual([e['id'] for e in retry_data['abandoned_threads']], [self.thread_id])

        # Restart watcher: T1 stays excluded because unchanged; resumes T2 and succeeds.
        step2 = [0]

        def disconnect_two(timeout):
            if timeout == 0:
                return False
            step2[0] += 1
            if step2[0] == 1:
                clock[0] = self.now + 60
                return False
            return True

        with patch('subprocess.Popen', side_effect=fake_popen), \
                patch.dict(runner['watch'].__globals__, watch_stdin=lambda: disconnect_two,
                           show_thread=Mock(), find_handoff_bash=lambda: None) as scope, \
                patch('time.time', side_effect=lambda: clock[0]):
            runner['watch'](self.project, self.root, 'mock', managed=True, desktop=False, show=True)
            self.assertEqual(scope['show_thread'].call_args_list, [call(self.thread_id_2), call(self.thread_id_2)])

        self.assertEqual(len(calls), 3)
        self.assertIn('resume', calls[2][0])
        self.assertEqual(calls[2][0][-2:], [self.thread_id_2, '-'])
        self.assertEqual(''.join(calls[2][1]).strip(), runner['RETRY_PROMPT'])
        self.assertFalse(retry_path.exists())
        self.assertEqual(json.loads(state_path.read_text(encoding='utf-8'))[digest], 'completed')

    def test_locked_mid_session_thread_falls_back_and_chains_at_limit(self):
        state_path, retry_path = self.state_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)
        initial_prompt = source.recovery()[1]

        # T1 made 5 real calls before hitting 429 and being locked by Codex Desktop.
        locked_file = self.child_path(self.thread_id)
        records = [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project),
                             turn_id='t1', effort='high'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=initial_prompt),
        ]
        for idx in range(5):
            records.append(self.make_record(self.now + 1 + idx, 'event_msg', type='token_count'))
        records.append(self.make_record(self.now + 10, 'event_msg', type='task_complete', turn_id='t1', error={
            'message': 'exceeded retry limit, last status: 429 Too Many Requests',
            'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
        }))
        self.write_jsonl(locked_file, records, mtime=self.now + 10)

        history = {}
        with patch('time.time', return_value=self.now + 11):
            saved = runner['schedule_rate_limit_retry'](
                state_path, retry_path, history, (source.finished, digest), self.project,
                ('magpie', 'pirten/demo', 'high'), True, source, self.root / 'sessions', None, 'limit',
                runner['RateLimit'](self.thread_id, True))
        self.assertIsNotNone(saved)
        self.assertEqual(saved['thread_calls'], 5)

        sent = []

        def fake_popen(command, **kwargs):
            proc = Mock()
            proc.__enter__ = Mock(return_value=proc)
            proc.__exit__ = Mock(return_value=False)
            written = []
            proc.stdin = Mock()
            proc.stdin.__enter__ = Mock(return_value=proc.stdin)
            proc.stdin.__exit__ = Mock(return_value=False)
            proc.stdin.write.side_effect = written.append
            sent.append((list(command), written))
            if len(sent) == 1:
                proc.stdout = []
                proc.stderr = io.StringIO(
                    f'Error: thread/resume: thread {self.thread_id} already has an active writer (code -32600)\n')
                proc.wait.return_value = 1
            else:
                proc.stdout = [
                    json.dumps({'type': 'thread.started', 'thread_id': self.thread_id_2}),
                    json.dumps({'type': 'turn.started'}),
                    json.dumps({'type': 'turn.completed'}),
                ]
                proc.stderr = io.StringIO('')
                proc.wait.return_value = 0
            return proc

        with patch('subprocess.Popen', side_effect=fake_popen), patch('time.time', return_value=self.now + 30):
            res = runner['resume_once'](
                state_path, history, (source.finished, digest), self.project, 'codex',
                ('magpie', 'pirten/demo', 'high'), True, False, False, lambda _: False,
                recovery=runner['RETRY_PROMPT'], sessions=self.root / 'sessions',
                retry_path=retry_path, retry=saved, kind='limit')
        self.assertIsNone(res)
        self.assertEqual(history[digest], 'completed')
        self.assertEqual(len(sent), 2)
        fallback_prompt = ''.join(sent[1][1]).strip()
        self.assertEqual(fallback_prompt, runner['rate_limit_recovery_prompt'](5, ['继续验证手机页面']))

        # Verify Session parses rate_limit_recovery_prompt without nesting and chains if T2 later hits 100 calls.
        t2_file = self.child_path(self.thread_id_2)
        t2_records = [
            self.make_record(self.now + 31, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id_2),
            self.make_record(self.now + 31, 'event_msg', type='task_started', turn_id='t2-1'),
            self.make_record(self.now + 31, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='t2-1'),
            self.make_record(self.now + 31, 'response_item', type='message', role='user', content=fallback_prompt),
        ]
        for idx in range(100):
            t2_records.append(self.make_record(self.now + 32 + idx * 0.1, 'event_msg', type='token_count'))
        t2_records.append(self.make_record(self.now + 50, 'event_msg', type='task_complete', turn_id='t2-1', error={
            'message': 'Pirten 开发者计划: 当前会话已达 100 轮上限 (HTTP 400, invalid_request_error)',
            'codex_error_info': 'other',
        }))
        self.write_jsonl(t2_file, t2_records, mtime=self.now + 50)
        parsed = runner['Session'](t2_file, self.project)
        parsed.read()
        self.assertTrue(parsed.inherited)
        self.assertEqual(parsed.requests, ['继续验证手机页面'])
        status, next_prompt = parsed.recovery()
        self.assertEqual(status, 9)
        self.assertEqual(next_prompt, runner['recovery_prompt'](100, ['继续验证手机页面']))

    def test_locked_thread_fallback_guards_takeover_abandoned_edit_disconnect_and_cap(self):
        state_path, retry_path = self.state_paths()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        source = runner['Session'](self.source_file, self.project)
        source.read()
        digest = runner['recovery_id'](source)
        initial_prompt = source.recovery()[1]
        locked_file = self.child_path(self.thread_id)
        base_records = [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project),
                             turn_id='t1', effort='high'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=initial_prompt),
            self.make_record(self.now + 1, 'event_msg', type='task_complete', turn_id='t1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
        ]
        self.write_jsonl(locked_file, base_records, mtime=self.now + 1)
        history = {}
        with patch('time.time', return_value=self.now + 2):
            saved = runner['schedule_rate_limit_retry'](
                state_path, retry_path, history, (source.finished, digest), self.project,
                ('magpie', 'pirten/demo', 'high'), True, source, self.root / 'sessions', None, 'limit',
                runner['RateLimit'](self.thread_id, True))

        # 1. Host disconnect during 2s safety wait preserves retry file and 'retrying' status.
        with patch('subprocess.Popen') as spawn:
            proc = spawn.return_value.__enter__.return_value
            proc.stdout = []
            proc.stderr = io.StringIO(f'thread {self.thread_id} already has an active writer\n')
            proc.wait.return_value = 1
            res = runner['resume_once'](
                state_path, history, (source.finished, digest), self.project, 'codex',
                ('magpie', 'pirten/demo', 'high'), True, False, False, lambda _: True,
                recovery=runner['RETRY_PROMPT'], sessions=self.root / 'sessions',
                retry_path=retry_path, retry=saved, kind='limit')
        self.assertIsNotNone(res)
        self.assertTrue(retry_path.exists())
        self.assertEqual(history[digest], 'retrying')

        # 2. User completes T1 during the 2s wait -> cancels as completed without launching T2.
        def mutate_on_wait(_):
            updated = list(base_records) + [
                self.make_record(self.now + 20, 'event_msg', type='task_started', turn_id='t2'),
                self.make_record(self.now + 20, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='t2'),
                self.make_record(self.now + 20, 'response_item', type='message', role='user', content='我来继续'),
                self.make_record(self.now + 21, 'event_msg', type='task_complete', turn_id='t2', last_agent_message='done'),
            ]
            self.write_jsonl(locked_file, updated, mtime=self.now + 21)
            return False

        with patch('subprocess.Popen') as spawn, patch('time.time', return_value=self.now + 22):
            proc = spawn.return_value.__enter__.return_value
            proc.stdout = []
            proc.stderr = io.StringIO(f'thread {self.thread_id} already has an active writer\n')
            proc.wait.return_value = 1
            res = runner['resume_once'](
                state_path, history, (source.finished, digest), self.project, 'codex',
                ('magpie', 'pirten/demo', 'high'), True, False, False, mutate_on_wait,
                recovery=runner['RETRY_PROMPT'], sessions=self.root / 'sessions',
                retry_path=retry_path, retry=saved, kind='limit')
            self.assertEqual(spawn.call_count, 1)
        self.assertIsNone(res)
        self.assertEqual(history[digest], 'completed')
        self.assertFalse(retry_path.exists())

        # 3. Editing an abandoned thread cancels the active T2 retry.
        self.write_jsonl(locked_file, base_records, mtime=self.now + 1)
        t1_child = runner['Session'](locked_file, self.project)
        t1_child.read()
        t1_snap = runner['thread_snapshot'](locked_file, t1_child)
        t2_retry = dict(saved, thread_id=self.thread_id_2, thread_relpath=None, thread_state=None,
                        abandoned_threads=[{'id': self.thread_id, 'relpath': saved['thread_relpath'], 'state': t1_snap}])
        self.write_jsonl(locked_file, list(base_records) + [
            self.make_record(self.now + 30, 'event_msg', type='task_started', turn_id='t-edit'),
            self.make_record(self.now + 30, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='t-edit'),
            self.make_record(self.now + 30, 'response_item', type='message', role='user', content='手动接管'),
            self.make_record(self.now + 31, 'event_msg', type='task_complete', turn_id='t-edit', last_agent_message='ok'),
        ], mtime=self.now + 31)
        action, code, status, _ = runner['check_pending_retry'](
            t2_retry, self.now + 40, [source], self.root / 'sessions', self.project,
            self.project / 'HANDOFF.md', None, {digest: 'retrying'}, False)
        self.assertEqual((action, code, status), ('cancel', 12, 'uncertain'))

        # 4. Cap on abandoned_threads prevents unbounded fallback loops and load_retry rejects malformed entries.
        self.write_jsonl(locked_file, base_records, mtime=self.now + 1)
        capped = dict(saved, abandoned_threads=[
            {'id': f'44444444-4444-4444-8444-44444444444{i}', 'relpath': None, 'state': t1_snap}
            for i in range(runner['MAX_LOCK_FALLBACKS'])
        ])
        action, _, status, _ = runner['prepare_locked_thread_fallback'](
            capped, self.root / 'sessions', self.project, self.project / 'HANDOFF.md',
            {digest: 'starting'}, False, lambda _: False)
        self.assertEqual((action, status), ('cancel', 'uncertain'))

        bad_retry = dict(saved, abandoned_threads=[{'id': 'not-a-uuid', 'relpath': None, 'state': t1_snap}])
        retry_path.write_text(json.dumps(bad_retry), encoding='utf-8')
        with self.assertRaises(ValueError):
            runner['load_retry'](retry_path)

        # 5. Handoff-kind locked thread falls back to PROMPT when HANDOFF.md is unchanged.
        target = self.project / 'HANDOFF.md'
        target.write_text('目标 已完成 验证 下一步 约束', encoding='utf-8')
        os.utime(target, (self.now - 5, self.now - 5))
        cur_handoff = runner['handoff'](target)
        self.write_jsonl(locked_file, [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='h1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='h1'),
            self.make_record(self.now, 'response_item', type='message', role='user', content=runner['PROMPT']),
            self.make_record(self.now + 1, 'event_msg', type='task_complete', turn_id='h1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
        ], mtime=self.now + 1)
        h_child = runner['Session'](locked_file, self.project)
        h_child.read()
        h_retry = dict(saved, kind='handoff', digest=cur_handoff[1], handoff_mtime=cur_handoff[0],
                       thread_state=runner['thread_snapshot'](locked_file, h_child), thread_calls=0,
                       source_session_id='src-handoff', source_relpath=None, source_state=None,
                       guard_since=self.now - 5)
        action, fb_prompt, fb_retry, _ = runner['prepare_locked_thread_fallback'](
            h_retry, self.root / 'sessions', self.project, target, {cur_handoff[1]: 'starting'},
            False, lambda _: False)
        self.assertEqual(action, 'fallback')
        self.assertIsNone(fb_prompt)
        self.assertEqual([e['id'] for e in fb_retry['abandoned_threads']], [self.thread_id])

    def test_thread_locked_detection_survives_long_stderr_einval_and_partial_rollout(self):
        # 1. Early thread-store conflict on stderr followed by >10KB warnings and Windows EINVAL on stdin still raises ThreadLocked.
        long_warnings = ('2026-12-30T13:36:39Z WARN codex_core_plugins::startup_sync: ' + 'w' * 200 + '\n') * 60
        stderr_payload = (
            f'2026-12-30T13:36:38Z ERROR codex_core::session: Failed to create session: '
            f'thread-store conflict: thread {self.thread_id} already has an active writer\n'
            + long_warnings
        )
        with patch('subprocess.Popen') as spawn:
            proc = spawn.return_value.__enter__.return_value
            proc.stdin = Mock()
            proc.stdin.__enter__ = Mock(return_value=proc.stdin)
            proc.stdin.__exit__ = Mock(return_value=False)
            proc.stdin.write.side_effect = OSError(errno.EINVAL, 'Invalid argument')
            proc.stdout = [
                json.dumps({'type': 'item.completed', 'item': {'id': 'item_0', 'type': 'error', 'severity': 'warning', 'message': 'fallback metadata'}}),
            ]
            proc.stderr = io.StringIO(stderr_payload)
            proc.wait.return_value = 1
            with self.assertRaises(runner['ThreadLocked']) as raised:
                runner['launch']('mock', self.project, 'magpie', 'pirten/demo', 'high', managed=True,
                                 resume_thread=self.thread_id)
            self.assertEqual(raised.exception.thread_id, self.thread_id)
            self.assertFalse(raised.exception.opened)

        # 2. Once a turn has started, lock-like text in stderr must stay LaunchUncertain rather than replaying.
        with patch('subprocess.Popen') as spawn:
            proc = spawn.return_value.__enter__.return_value
            proc.stdin = Mock()
            proc.stdin.__enter__ = Mock(return_value=proc.stdin)
            proc.stdin.__exit__ = Mock(return_value=False)
            proc.stdout = [
                json.dumps({'type': 'thread.started', 'thread_id': self.thread_id}),
                json.dumps({'type': 'turn.started'}),
            ]
            proc.stderr = io.StringIO(f'ERROR subagent: thread {self.thread_id_2} already has an active writer\n')
            proc.wait.return_value = 1
            with self.assertRaises(runner['LaunchUncertain']):
                runner['launch']('mock', self.project, 'magpie', 'pirten/demo', 'high', managed=True,
                                 resume_thread=self.thread_id)

        # 3. should_show_thread rejects non-dict items and warning/user items, accepts progress items.
        self.assertFalse(runner['should_show_thread']({'type': 'item.started', 'item': None}))
        self.assertFalse(runner['should_show_thread']({'type': 'item.completed', 'item': {'type': 'user_message'}}))
        self.assertTrue(runner['should_show_thread']({'type': 'item.started', 'item': {'type': 'command_execution'}}))

        # 4. Mid-flush locked thread defers; mismatched-project rollout cancels immediately.
        locked_file = self.child_path(self.thread_id)
        base_records = [
            self.make_record(self.now, 'session_meta', cwd=str(self.project), source='exec',
                             model_provider='magpie', id=self.thread_id),
            self.make_record(self.now, 'event_msg', type='task_started', turn_id='t1'),
            self.make_record(self.now, 'turn_context', model='pirten/demo', cwd=str(self.project), turn_id='t1'),
            self.make_record(self.now, 'response_item', type='message', role='user', content='继续验证'),
            self.make_record(self.now + 1, 'event_msg', type='task_complete', turn_id='t1', error={
                'message': 'exceeded retry limit, last status: 429 Too Many Requests',
                'codex_error_info': {'response_too_many_failed_attempts': {'http_status_code': 429}},
            }),
        ]
        self.write_jsonl(locked_file, base_records, mtime=self.now + 1)
        child = runner['Session'](locked_file, self.project)
        child.read()
        snap = runner['thread_snapshot'](locked_file, child)
        rel = runner['safe_relpath'](self.root / 'sessions', locked_file)
        retry_entry = {
            'version': 1, 'digest': 'a' * 64, 'kind': 'limit', 'provider': 'magpie', 'model': 'pirten/demo',
            'effort': 'high', 'thread_id': self.thread_id, 'thread_relpath': rel, 'thread_state': snap,
            'thread_calls': 0, 'source_session_id': 'src-1', 'source_relpath': None, 'source_state': None,
            'handoff_mtime': None, 'guard_since': self.now - 10, 'attempts': 1, 'first_failed_at': self.now,
            'next_retry_at': self.now + 15, 'opened': False,
        }
        with locked_file.open('ab') as handle:
            handle.write(b'{"type":"event_msg","payload":{"type":"thread_settings_applied"')
        action, _, _, _ = runner['prepare_locked_thread_fallback'](
            retry_entry, self.root / 'sessions', self.project, self.project / 'HANDOFF.md',
            {'a' * 64: 'starting'}, False, lambda _: False)
        self.assertEqual(action, 'defer')

        self.write_jsonl(locked_file, [
            self.make_record(self.now, 'session_meta', cwd='/other/project', source='exec',
                             model_provider='magpie', id=self.thread_id),
        ], mtime=self.now + 2)
        action, _, status, _ = runner['prepare_locked_thread_fallback'](
            retry_entry, self.root / 'sessions', self.project, self.project / 'HANDOFF.md',
            {'a' * 64: 'starting'}, False, lambda _: False)
        self.assertEqual((action, status), ('cancel', 'uncertain'))
