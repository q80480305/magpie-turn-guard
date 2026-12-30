import argparse
import codecs
import errno
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from urllib.parse import quote, urlencode

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl
    import select


PROMPT = "请先阅读项目根目录的 HANDOFF.md，核对当前代码与进度后，直接从「下一步」继续完成剩余任务。仅执行原任务授权范围内的工作，遇到需要用户确认的操作请停下说明。"


def use_utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def timestamp(record):
    return datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp()


def route(provider, model):
    if not isinstance(model, str) or not re.fullmatch(r"(?:pirten/)?[A-Za-z0-9_.-]+", model):
        return False
    if provider in ("magpie", "openai"):
        return model.startswith("pirten/")
    return provider == "pirten"


def same_project(cwd, project):
    if not isinstance(cwd, str):
        return False
    if sys.platform == "win32":
        path = Path(cwd)
        return path == project or (path.is_absolute() and path.resolve() == project)
    return cwd == str(project)


def completed_session(path, project, modified):
    with path.open("rb") as stream:
        first = json.loads(stream.readline())
        if first.get("type") != "session_meta":
            return None
        meta = first["payload"]
        if not same_project(meta.get("cwd"), project) or meta.get("source") not in ("cli", "vscode", "exec", "appServer"):
            return None
        provider = meta.get("model_provider")
        if provider not in ("pirten", "magpie", "openai"):
            return None
        active = model = effort = result = None
        context_ready = False
        for line in stream:
            if not line.endswith(b"\n"):
                return None
            record = json.loads(line)
            data = record.get("payload") or {}
            if record.get("type") == "turn_context":
                if not active or data.get("turn_id") != active:
                    continue
                if (not same_project(data.get("cwd"), project) or not route(provider, data.get("model"))
                        or (model and model != data["model"])):
                    active = None
                    continue
                model = data["model"]
                level = data.get("effort")
                if level in ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"):
                    effort = level
                context_ready = True
                continue
            if record.get("type") != "event_msg":
                continue
            kind = data.get("type")
            if kind == "task_started":
                result = None
                model = None
                effort = None
                active = data.get("turn_id")
                started = timestamp(record)
                context_ready = False
            elif kind in ("turn_aborted", "error"):
                active = result = None
            elif kind == "task_complete" and active and data.get("turn_id") == active:
                active = None
                message = data.get("last_agent_message") or ""
                if (context_ready and model and started <= modified <= timestamp(record)
                        and "HANDOFF.md" in message
                        and ("新开" in message or "新会话" in message)
                        and ("继续执行" in message or "接续" in message)):
                    result = (provider, model, effort)
        return result


def handoff(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 131072:
        return None
    content = path.read_bytes()
    text = content.decode("utf-8")
    if not all(word in text for word in ("目标", "已完成", "验证", "下一步", "约束")):
        return None
    return path.stat().st_mtime, hashlib.sha256(content).hexdigest()


def open_desktop(project, model):
    prompt = f"本次交接使用 Pirten 的 {model}。请先核对当前项目。" + PROMPT
    query = urlencode({"path": str(project), "prompt": prompt}, quote_via=quote)
    subprocess.run(["/usr/bin/open", "-b", "com.openai.codex", "codex://threads/new?" + query],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=10, check=True)
    print("已请求打开 Codex 桌面新对话，请核对项目和 Pirten 模型后发送。", flush=True)


def show_thread(thread_id):
    if not isinstance(thread_id, str) or not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", thread_id):
        print("会话 ID 无效，未打开桌面。请勿重复发送。", flush=True)
        return
    try:
        subprocess.run(["/usr/bin/open", "-b", "com.openai.codex", "codex://threads/" + thread_id],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        print("桌面打开失败，CLI 仍在运行，请勿重复发送。", flush=True)


EXIT_GRACE = 30.0
POLL_INTERVAL = 1.0


def stop_process(process):
    if process.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        else:
            process.terminate()
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass


class LaunchFailed(OSError):
    """Popen failed before the CLI could accept a task."""


def pump_stdout(process, events, stop):
    fd = process.stdout.fileno()
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    pending = ""

    def feed(text):
        nonlocal pending
        pending += text
        while "\n" in pending:
            line, pending = pending.split("\n", 1)
            events.put(line.rstrip("\r"))

    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.windll.kernel32
            kernel32.PeekNamedPipe.argtypes = [
                wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                wintypes.LPVOID, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
            ]
            kernel32.PeekNamedPipe.restype = wintypes.BOOL
            handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
            while not stop.is_set():
                available = wintypes.DWORD(0)
                if not kernel32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(available), None):
                    break
                if not available.value:
                    stop.wait(0.2)
                    continue
                chunk = os.read(fd, min(available.value, 65536))
                if not chunk:
                    break
                feed(decoder.decode(chunk))
        else:
            while not stop.is_set():
                ready, _, _ = select.select([fd], [], [], 0.2)
                if not ready:
                    continue
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                feed(decoder.decode(chunk))
        feed(decoder.decode(b"", final=True))
        if pending:
            events.put(pending)
    except (OSError, ValueError):
        pass
    finally:
        events.put(None)


def launch(binary, project, provider, model, effort=None, managed=False, show=False):
    if provider == "openai" and isinstance(model, str) and model.startswith("pirten/"):
        provider = "magpie"
    command = [binary, "exec", "--cd", str(project), "--sandbox", "danger-full-access",
               "--approvals-reviewer", "user", "-c", 'model_provider="' + provider + '"',
               "--model", model, "--json"]
    if effort:
        command.extend(["--effort", effort])
    command.append(PROMPT)
    print("已确认 Pirten 交接，正在创建新的 Codex CLI 会话。", flush=True)
    try:
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
                                 encoding="utf-8", errors="replace",
                                 stderr=subprocess.DEVNULL if managed else None)
    except OSError as exc:
        raise LaunchFailed("Codex 进程未能启动。") from exc
    with child as process:
        events = queue.Queue()
        stop = threading.Event()
        reader = threading.Thread(target=pump_stdout, args=(process, events, stop), daemon=True)
        reader.start()
        completed = False
        completed_at = 0.0
        thread_id = None
        try:
            while True:
                try:
                    line = events.get(timeout=POLL_INTERVAL)
                except queue.Empty:
                    if completed and time.time() - completed_at >= EXIT_GRACE:
                        break
                    if process.poll() is None:
                        continue
                    reader.join(timeout=1.0)
                    try:
                        line = events.get_nowait()
                    except queue.Empty:
                        break
                if line is None:
                    break
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("type") == "thread.started" and not thread_id:
                    thread_id = event.get("thread_id")
                    print("新会话", thread_id, flush=True)
                elif show and thread_id and event.get("type") in ("turn.started", "item.started", "item.completed", "turn.completed"):
                    show = False
                    show_thread(thread_id)
                elif event.get("type") == "item.completed":
                    item = event.get("item", {})
                    if not managed and item.get("type") == "agent_message":
                        print(item.get("text", ""), flush=True)
                if event.get("type") == "turn.completed":
                    completed = True
                    completed_at = time.time()
            if completed:
                try:
                    process.wait(timeout=max(1.0, EXIT_GRACE - (time.time() - completed_at)))
                except subprocess.TimeoutExpired:
                    pass
                if process.poll() is None:
                    print("Codex 已发出 turn.completed 但进程未退出，正在结束它。", flush=True)
                    stop_process(process)
            else:
                stop_process(process)
                raise SystemExit("续跑未正常结束，请检查 Codex 输出和项目状态。为避免重复执行，已停止监听。")
        finally:
            stop.set()
            reader.join(timeout=2.0)
            if not reader.is_alive():
                process.stdout.close()
            process.stdout = None


def watch_stdin():
    fd = sys.stdin.fileno()
    if sys.platform != "win32":
        return lambda timeout: bool(select.select([fd], [], [], timeout)[0])

    closed = threading.Event()

    def probe():
        # The host only closes this pipe. Avoid holding a buffered reader lock at shutdown.
        try:
            os.read(fd, 1)
        except OSError:
            pass
        finally:
            closed.set()

    threading.Thread(target=probe, daemon=True).start()
    return closed.wait


def lock_file(stream):
    if sys.platform == "win32":
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            # The Windows CRT reports a conflicting byte-range lock as EACCES.
            if exc.errno != errno.EACCES:
                raise
            raise BlockingIOError(errno.EAGAIN, "project locked") from exc
    else:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def load_history(path, lock):
    # Keep the original lock inode stable and import the pre-1.4.4 digest.
    if path.is_symlink():
        raise ValueError("invalid state path")
    if not path.exists():
        lock.seek(0)
        digest = lock.read(65).strip()
        history = {digest: "completed"} if digest else {}
    else:
        if path.stat().st_size > 16384:
            raise ValueError("oversized state")
        history = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(history, dict) or len(history) > 128:
        raise ValueError("invalid state")
    for digest, status in history.items():
        if not re.fullmatch(r"[a-f0-9]{64}", digest) or status not in (
                "starting", "failed", "uncertain", "completed", "draft"):
            raise ValueError("invalid state entry")
    return history


def record_status(path, history, digest, status):
    updated = history.copy()
    updated.pop(digest, None)
    updated[digest] = status
    if len(updated) > 128:
        del updated[next(iter(updated))]
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as stream:
            temp = Path(stream.name)
            json.dump(updated, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    history.clear()
    history.update(updated)


def resume_once(path, history, current, project, binary, candidate, managed, desktop, show, disconnected):
    digest = current[1]
    if history.get(digest) not in (None, "failed"):
        return
    for attempt in range(2):
        record_status(path, history, digest, "starting")
        try:
            if desktop:
                open_desktop(project, candidate[1])
            else:
                launch(binary, project, *candidate, managed=managed, show=show)
        except LaunchFailed:
            record_status(path, history, digest, "failed")
            if attempt:
                print("Codex 启动失败，请检查安装和权限后手动续接。", flush=True)
                if not managed:
                    raise SystemExit(1)
                return
            print("Codex 进程未启动，2 秒后重试一次。", flush=True)
            if disconnected(2) or handoff(project / "HANDOFF.md") != current:
                return
            continue
        except (SystemExit, OSError, subprocess.SubprocessError):
            record_status(path, history, digest, "uncertain")
            print("交接结果待核对，请检查 Codex 会话，避免重复执行。", flush=True)
            if not managed:
                raise SystemExit(1)
            return
        record_status(path, history, digest, "draft" if desktop else "completed")
        if managed and not desktop:
            print("续跑结束，继续等待新交接。", flush=True)
        return


def touched_since(path, modified):
    try:
        info = path.stat()
    except OSError:
        return False
    if info.st_mtime >= modified:
        return True
    if not info.st_size:
        return False
    with path.open("rb") as stream:
        stream.seek(max(0, info.st_size - 65536))
        tail = stream.read()
    for line in reversed(tail.splitlines()):
        try:
            return timestamp(json.loads(line)) >= modified
        except (ValueError, KeyError, TypeError):
            continue
    return True


def watch(project, home, binary, managed=False, desktop=False, show=False):
    disconnected = watch_stdin() if managed else time.sleep
    sessions = home / "sessions"
    if not managed and not sessions.is_dir():
        raise SystemExit("找不到本地 Codex 会话目录。")
    state = home / "magpie-turn-guard"
    state.mkdir(mode=0o700, exist_ok=True)
    key = hashlib.sha256(os.fsencode(project)).hexdigest()
    with (state / key).open("a+") as lock:
        while True:
            try:
                lock_file(lock)
                break
            except BlockingIOError:
                if not managed:
                    raise SystemExit("此项目已有交接监听或续跑任务。")
                if disconnected(1):
                    return
        state_path = state / (key + ".json")
        try:
            history = load_history(state_path, lock)
        except (ValueError, OSError):
            print("交接记录损坏或无法读取，请人工核对后恢复记录。", flush=True)
            raise SystemExit(1)
        if any(status in ("starting", "uncertain") for status in history.values()):
            print("存在结果待核对的交接，请在 Codex 检查历史会话。", flush=True)
        if managed:
            if disconnected(0):
                return
            if project == project.parent or not (project / '.git').exists():
                print('请选择已信任的 Git 项目根目录')
                sys.exit(1)
            bash = shutil.which('bash')
            if bash:
                env = {**os.environ, "MAGPIE_PIRTEN_PROJECT_ONLY": "1",
                       "MAGPIE_PIRTEN_PYTHON": Path(sys.executable).as_posix(), "PYTHONIOENCODING": "utf-8"}
                script = Path(__file__).with_name("ctl.sh").as_posix()
                try:
                    subprocess.run([bash, script, "pirten-handoff", "--project", str(project)],
                                   env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=True)
                except (OSError, subprocess.CalledProcessError):
                    print("项目交接规则配置失败，请检查 Bash、Python 和项目写入权限。", flush=True)
                    sys.exit(1)
            else:
                print('未找到 bash，跳过写入项目交接规则；请手动为项目配置 Pirten 交接规则。', flush=True)
        target = project / "HANDOFF.md"
        previous = None
        print("已开始监听 Pirten 交接。" if managed else "等待本项目下一次 Pirten 交接，Ctrl+C 取消。", flush=True)
        while True:
            if managed:
                if disconnected(2):
                    return
            else:
                time.sleep(2)
            try:
                current = handoff(target)
            except (FileNotFoundError, UnicodeError):
                continue
            if not current or (previous and previous[1] == current[1]):
                continue
            modified, digest = current
            candidates = []
            for path in sessions.glob("*/*/*/rollout-*.jsonl"):
                try:
                    if path.is_symlink() or not touched_since(path, modified):
                        continue
                    candidate = completed_session(path, project, modified)
                    if candidate:
                        candidates.append(candidate)
                except (OSError, ValueError, KeyError, TypeError, AttributeError):
                    continue
            if len(candidates) > 1:
                raise SystemExit("多个会话同时交接，请核对 HANDOFF.md 后手动续接。")
            if not candidates:
                if time.time() - modified > 300:
                    previous = current
                    print("未匹配到有效的 Pirten 完成事件，继续等待下一份交接。", flush=True)
                continue
            if handoff(target) != current or (managed and disconnected(0)):
                continue
            previous = current
            resume_once(state_path, history, current, project, binary, candidates[0],
                        managed, desktop, show, disconnected)
            if not managed:
                return


def codex_candidates():
    candidates = [shutil.which("codex")]
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        runtime = Path(os.environ["LOCALAPPDATA"]) / "Codey" / "codex-runtime"
        candidates += sorted(runtime.glob("*/codex.exe"), key=lambda path: path.stat().st_mtime, reverse=True)
    return [candidate for candidate in candidates if candidate]


def codex_binary(candidates=None):
    if candidates is None:
        candidates = codex_candidates()
    for candidate in candidates:
        try:
            help_text = subprocess.run([candidate, "exec", "--help"], capture_output=True, text=True,
                                       encoding="utf-8", errors="replace", timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        if "--approvals-reviewer" in help_text and "--effort" in help_text:
            return candidate
    return candidates[0] if candidates else None


if __name__ == "__main__":
    use_utf8_stdio()
    parser = argparse.ArgumentParser(description="一次性监听 Pirten 交接并新建 Codex CLI 会话")
    parser.add_argument("project", nargs="?", default=".")
    parser.add_argument("--prompt-project", action="store_true")
    parser.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--desktop", action="store_true", help="在 macOS 打开 Codex 新对话草稿，确认后发送")
    mode.add_argument("--show-thread", action="store_true", help="自动续跑并在 macOS 打开同一会话")
    args = parser.parse_args()
    directory = input("请输入需要续跑的项目根目录：").strip() if args.prompt_project else args.project
    project = Path(directory).expanduser().resolve()
    if not directory or not project.is_dir():
        parser.error("项目目录无效")
    binary = codex_binary()
    if (args.desktop or args.show_thread) and sys.platform != "darwin":
        print("桌面交接需要 macOS。")
        sys.exit(1)
    if not binary and not args.desktop:
        parser.error("请先安装 Codex CLI 并加入 PATH")
    try:
        watch(project, Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex"), binary, args.managed, args.desktop, args.show_thread)
    except KeyboardInterrupt:
        sys.exit(130)
