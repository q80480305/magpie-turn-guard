import argparse
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from urllib.parse import quote, urlencode

if sys.platform == "win32":
    import msvcrt
    import threading
else:
    import fcntl
    import select


PROMPT = "请先阅读项目根目录的 HANDOFF.md，核对当前代码与进度后，直接从「下一步」继续完成剩余任务。仅执行原任务授权范围内的工作，遇到需要用户确认的操作请停下说明。"
CONTINUE = (
    "这是已授权的持续任务，当前版本只是接续起点：请按项目 AGENTS.md 的接续流程阅读项目规则、MISSION.md（如有）与 HANDOFF.md，"
    "核对当前代码与进度后，从「下一步」继续完成剩余任务。"
    "一版或一个子任务完成、交接清单写完都不代表整体完成；只要项目整体目标（见 MISSION.md，如有）尚未达成、用户未暂停且没有授权内无法解决的阻塞，"
    "就按顺序继续推进下一项授权工作，不要停在阶段成果。"
    "上下文预算比轮数更紧：你看不到确切的 token 数，而读大文件或长命令输出会让上下文每轮涨数千到上万 tokens——这类含大文件读取的迭代会话实测 40 轮就超过 200K、55 轮直接撞上 250K 硬上限被中断。"
    "所以请自己数你已发出的模型回复轮次（只带工具调用的也算一轮）：到第 25 轮就应开始收尾，最迟到第 30 轮必须停止开新工作，先按 AGENTS.md 的交接规则写好 HANDOFF.md 并用最后一条消息收尾。"
    "78～80 轮 / 180K～200K tokens 是官方上限提示，不是要等到的目标；上下文增长快时以上面的轮数为准。"
    "交接时在 HANDOFF.md 第四节第一条指令之前单独写一行「下一场开场白：…」（写明下一版的迭代编号或要处理的具体模块，"
    "说明这是已授权的持续任务、按 MISSION.md 继续推进且不要停在阶段成果），收尾消息中也附上这一行，并提示新开一个会话阅读 HANDOFF.md 继续执行。"
    "仅执行原任务授权范围内的工作，遇到需要用户确认的操作请停下说明。"
)

NEXT_ITERATION = re.compile(r"下一?版\s*#?\s*(\d+)")
ITERATION = re.compile(
    r"第\s*(\d+)\s*版"
    r"|(?:本|当前)?版\s*#?\s*(\d+)"
    r"|迭代\s*#?\s*(\d+)"
    r"|iteration\s*#?\s*(\d+)"
    r"|^(\d+)\s*[·・:：\-—]",
    re.IGNORECASE,
)


def clip(text, limit=48):
    return text if len(text) <= limit else text[:limit - 1] + "…"


def handoff_subject(text):
    """Name the iteration the handoff leads into, taken from its first heading, or None when it has none."""
    heading = next((line.strip()[2:].strip() for line in text.splitlines() if line.strip().startswith("# ")), "")
    if not heading:
        return None
    heading = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    match = NEXT_ITERATION.search(heading) or ITERATION.search(heading)
    if not match:
        return f"「{clip(heading)}」"
    number = next(group for group in match.groups() if group)
    topic = re.sub(r"^[\s·・:：\-—,，、]+|[·・:：\-—,，、\s]+$", "", heading[match.end():])
    topic = re.sub(r"^(?:迭代|iteration)[\s·・:：\-—,，、]+", "", topic, flags=re.IGNORECASE)
    return f"第 {number} 版迭代（{clip(topic)}）" if topic else f"第 {number} 版迭代"


OPENING = re.compile(r"^\s*(?:[-*]\s*)?(?:\*\*|__)?下一场开场白(?:\*\*|__)?\s*[:：]\s*(.+?)\s*$", re.MULTILINE)


def handoff_opening(text):
    """Return the next session opening written as '下一场开场白：…' in a handoff or reply, or None."""
    match = OPENING.search(text or "")
    if not match:
        return None
    opening = match.group(1).strip().strip("`").strip()
    opening = opening.strip("“”\"")
    return opening if opening and len(opening) <= 500 else None


def last_reply(path):
    """Return the last completed turn's final message from a rollout, or None."""
    try:
        with path.open("rb") as stream:
            stream.readline()
            message = None
            for line in stream:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if record.get("type") == "event_msg":
                    payload = record.get("payload") or {}
                    if payload.get("type") == "task_complete":
                        message = payload.get("last_agent_message") or ""
            return message
    except (OSError, ValueError, UnicodeError):
        return None


def resume_prompt(path, base=PROMPT, reply=None):
    """Use the handoff's own 下一场开场白 line first, then the last reply's, then the title, else base."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        text = ""
    opening = handoff_opening(text) or handoff_opening(reply or "")
    if opening:
        return opening if CONTINUE in opening else f"{opening}\n\n{CONTINUE}"
    subject = handoff_subject(text)
    return f"继续{subject}：{CONTINUE}" if subject else base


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
    return provider == "pirten" or (provider == "magpie" and model.startswith("pirten/"))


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
        if provider not in ("pirten", "magpie"):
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
                        and ("持续任务：HANDOFF" in message
                             or ("新开" in message and "交接点" in message and "继续执行" in message))):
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


def open_desktop(project, model, opening=None):
    prompt = f"本次交接使用 Pirten 的 {model}。请先核对当前项目。" + (opening or resume_prompt(Path(project) / "HANDOFF.md"))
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


class LaunchFailed(OSError):
    """Popen failed before the CLI could accept a task."""


def launch(binary, project, provider, model, effort=None, managed=False, show=False, prompt=None):
    command = [binary, "exec", "--cd", str(project), "--sandbox", "workspace-write",
               "--approvals-reviewer", "user", "-c", 'model_provider="' + provider + '"',
               "--model", model, "--json"]
    if effort:
        command.extend(["--effort", effort])
    command.append(prompt or resume_prompt(Path(project) / "HANDOFF.md"))
    print("已确认 Pirten 交接，正在创建新的 Codex CLI 会话。", flush=True)
    try:
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
                                 encoding="utf-8", errors="replace",
                                 stderr=subprocess.DEVNULL if managed else None)
    except OSError as exc:
        raise LaunchFailed("Codex 进程未能启动。") from exc
    with child as process:
        completed = False
        thread_id = None
        for line in process.stdout:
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
        if process.wait() or not completed:
            raise SystemExit("续跑未正常结束，请检查 Codex 输出和项目状态。为避免重复执行，已停止监听。")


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


def resume_once(path, history, current, project, binary, candidate, managed, desktop, show, disconnected, prompt=None):
    digest = current[1]
    if history.get(digest) not in (None, "failed"):
        return
    for attempt in range(2):
        record_status(path, history, digest, "starting")
        try:
            if desktop:
                open_desktop(project, candidate[1], prompt)
            else:
                launch(binary, project, *candidate, managed=managed, show=show, prompt=prompt)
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
        since = time.time()
        previous = handoff(target)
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
            if not current or current[0] < since or (previous and previous[1] == current[1]):
                continue
            modified, digest = current
            candidates = []
            for path in sessions.glob("*/*/*/rollout-*.jsonl"):
                try:
                    if path.is_symlink() or path.stat().st_mtime < modified:
                        continue
                    candidate = completed_session(path, project, modified)
                    if candidate:
                        candidates.append((candidate, path))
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
            candidate, source = candidates[0]
            prompt = resume_prompt(target, reply=last_reply(source))
            previous = current
            resume_once(state_path, history, current, project, binary, candidate,
                        managed, desktop, show, disconnected, prompt=prompt)
            if not managed:
                return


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
    binary = shutil.which("codex")
    if (args.desktop or args.show_thread) and sys.platform != "darwin":
        print("桌面交接需要 macOS。")
        sys.exit(1)
    if not binary and not args.desktop:
        parser.error("请先安装 Codex CLI 并加入 PATH")
    try:
        watch(project, Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex"), binary, args.managed, args.desktop, args.show_thread)
    except KeyboardInterrupt:
        sys.exit(130)
