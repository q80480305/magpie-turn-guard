import argparse
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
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
RETRY_PROMPT = "上一次请求触发 HTTP 429 限流中断。请按本会话初始任务要求，先核对当前 Git 状态与已有结果，禁止重放已执行的工具、提交、发布或付款，仅继续未完成且已授权的步骤。"
UUID_RE = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
VALID_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent")
BACKOFF_SECONDS = (15, 30, 60, 120, 300, 600, 900)
MAX_RETRY_WINDOW = 26 * 3600
MAX_LOCK_FALLBACKS = 4
STARTING_STALE_SECONDS = 15 * 60
CLI_EXIT_GRACE_SECONDS = 30
DETACH_THREAD_GRACE_SECONDS = 2
DESKTOP_ORIGINATOR = 'magpie_turn_guard'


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


def confirms_handoff(message):
    if not isinstance(message, str) or 'HANDOFF.md' not in message:
        return False
    if re.search(r'(?m)^[ \t]*(?:[-*] +)?持续任务[：:][ \t]*HANDOFF[ \t]*(?:[｜|]|\r?$)', message):
        return True
    if all(word in message for word in ('新开', '交接点', '继续执行')):
        return True
    # Require an explicit invitation, so a mention of a future handoff is insufficient.
    return bool(re.search(r'请(?:新开(?:一个)?会话|在新会话中?)[^。！？]{0,100}?'
                          r'(?:阅读|读取)\s*\x60?HANDOFF\.md\x60?[\s，,]*(?:继续执行|接续)', message))


def iteration_number(line):
    # Carry only a version number into the new prompt, never free-form instructions.
    match = (re.search(r'下一?版\s*[为是:：]?\s*[#第]?\s*([0-9]{1,6})(?![0-9])', line)
             or re.search(r'第\s*([0-9]{1,6})\s*版', line)
             or re.search(r'(?:本版|当前版|迭代|iteration)\s*#?\s*([0-9]{1,6})(?![0-9])', line, re.I)
             or re.match(r'^\s*#\s+([0-9]{1,6})\s*[·・:：—]', line))
    return match[1] if match else None


def opening_iteration(text):
    for line in text.splitlines():
        opening = re.match(r'^\s*(?:[-*]\s*)?(?:\*\*|__)?下一场开场白(?:\*\*|__)?\s*[:：](.+)', line)
        if opening:
            return iteration_number(opening[1])


def handoff_prompt(document, reply_iteration=None):
    heading = next((line for line in document.splitlines() if line.lstrip().startswith('# ')), '')
    number = opening_iteration(document) or reply_iteration or iteration_number(heading)
    return f'本次交接为第 {number} 版迭代。' + PROMPT if number else PROMPT


def same_project(cwd, project):
    if not isinstance(cwd, str):
        return False
    path = Path(cwd)
    try:
        return path == project or (path.is_absolute() and path.resolve() == project)
    except (OSError, ValueError, RuntimeError):
        return False


def supported_source(meta):
    return meta.get('source') in ('cli', 'vscode', 'exec', 'appServer') and not meta.get('forked_from_id')


def desktop_continuation(meta):
    return meta.get('source') in ('vscode', 'cli') and meta.get('originator') == DESKTOP_ORIGINATOR


# Pirten counts assistant turns or calls, independently of local token_count events.
# Match the reported session cap, never a threshold in the local counters.
LIMIT = re.compile(
    r"(?:本|当前)?会话累计调用(?:次数)?已(?:达到?|超过)\s*[1-9][0-9]*\s*次(?:上限|限制)"
    r"|(?:本|当前)会话已(?:达到?|超过)\s*[1-9][0-9]*\s*轮(?:上限|限制)"
    r"|(?:本|当前)会话助手轮数已达到?上限"
)
RATE_LIMIT = re.compile(
    r"(?:last status|unexpected status|http(?: status)?|status)\s*[:=]?\s*429\b"
    r"|\b429\s+too\s+many\s+requests\b"
    r"|\btoo_many_requests\b"
    r"|\brate[\s_-]+limit(?:_error|[\s_-]+exceeded)\b"
    r"|concurrency\s+limit\s+exceeded"
    r"|你今日的免费额度已用完",
    re.I,
)
NON_TRANSIENT_ERROR = re.compile(
    r"(?:last status|unexpected status|http(?: status)?|status)\s*[:=]?\s*(?:400|401|403|404)\b"
    r"|\b(?:401\s+unauthorized|403\s+forbidden|authentication_error|permission_error|billing_error|invalid_request_error)\b"
    r"|发现需核实授权",
    re.I,
)
THREAD_LOCKED = re.compile(
    r"already has an active writer|thread-store conflict",
    re.I,
)
PRIVATE = re.compile(r"[\x00-\x08\x0e-\x1f]|\x60\x60\x60|://|@|[/\\](?:Users|home|var|private|tmp)[/\\]|"
                     r"[a-z0-9_=-]{24,}|\d{7,}|密码|口令|密钥|凭据|私钥|保密|身份[证證]|手机号|"
                     r"authorization|bearer|cookie|token|passw|secret|api[ _-]?key|pirten_ref|-----BEGIN", re.I)
STOP_REQUEST = re.compile(r"暂停|停止|取消|先别|等我|不要继续|别继续|仅解释|只解释|先确认|\b(?:stop|cancel|pause|wait)\b", re.I)
TOOL_PAIRS = {name + "_call": name + "_call_output" for name in
              ("function", "custom_tool", "local_shell", "computer", "shell", "apply_patch")}
TOOL_PAIRS["tool_search_call"] = "tool_search_output"
MODEL_ITEMS = set(TOOL_PAIRS) | {"reasoning", "web_search_call", "image_generation_call", "mcp_call",
                                "code_interpreter_call", "file_search_call"}
RUNNING_CELL = re.compile(r'Script running with cell ID ([a-zA-Z0-9_.:-]{1,128})(?:\r?\n|$)')


def cell_wait_deadline(data, cells, started):
    """Recognize only a bounded, read-only Codex wait on a cell yielded by this turn."""
    args = data.get('arguments')
    if (data.get('status') != 'completed' or data.get('namespace') not in (None, 'functions')
            or not isinstance(args, str) or len(args) > 512):
        return None
    try:
        params = json.loads(args)
    except ValueError:
        return None
    if not isinstance(params, dict) or params.keys() - {'cell_id', 'yield_time_ms', 'max_tokens', 'terminate'}:
        return None
    cell = params.get('cell_id')
    timeout = params.get('yield_time_ms', 10000)
    if (not isinstance(cell, str) or cell not in cells or params.get('terminate', False) is not False
            or type(timeout) is not int or not 0 <= timeout <= 3600000):
        return None
    # A subsequent wait must be backed by another running-cell notification.
    cells.remove(cell)
    return started + timeout / 1000


def valid_thread_id(thread_id):
    return isinstance(thread_id, str) and bool(UUID_RE.fullmatch(thread_id))


def retry_delay(attempts):
    index = min(max(attempts - 1, 0), len(BACKOFF_SECONDS) - 1)
    return BACKOFF_SECONDS[index]


def error_candidates(error):
    if not isinstance(error, dict):
        return []
    items = [error]
    message = error.get("message")
    if isinstance(message, str) and message.lstrip().startswith("{"):
        try:
            parsed = json.loads(message)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            inner = parsed.get("error") if isinstance(parsed.get("error"), dict) else parsed
            items.append(inner)
    return items


def limit_error(error):
    # An explicit authentication or rate-limit status takes precedence over quoted messages.
    if error_http_status(error) in (401, 403, 429):
        return False
    for candidate in error_candidates(error):
        if 'assistant_turns_limit' in (candidate.get('code'), candidate.get('type')):
            return True
        message = candidate.get("message")
        if isinstance(message, str) and LIMIT.search(message) and (
                "Pirten" in message or "invalid_request_error" in message
                or candidate.get("code") == "invalid_request_error"
                or candidate.get("type") == "invalid_request_error"):
            return True
    return False


def error_http_status(error):
    if not isinstance(error, dict):
        return None
    for field in ("http_status_code", "status"):
        value = error.get(field)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    info = error.get("codex_error_info")
    if isinstance(info, dict):
        for details in info.values():
            if isinstance(details, dict):
                value = details.get("http_status_code")
                if isinstance(value, int) and not isinstance(value, bool):
                    return value
    return None


def non_transient_error(error):
    if not isinstance(error, dict):
        return False
    status = error_http_status(error)
    if status in (400, 401, 403, 404):
        return True
    for candidate in error_candidates(error):
        if candidate.get("code") in ("invalid_request_error", "authentication_error", "permission_error", "billing_error"):
            return True
        if candidate.get("type") in ("invalid_request_error", "authentication_error", "permission_error", "billing_error"):
            return True
        message = candidate.get("message")
        if isinstance(message, str) and NON_TRANSIENT_ERROR.search(message):
            return True
    return False


def rate_limit_error(error):
    if not isinstance(error, dict) or limit_error(error):
        return False
    status = error_http_status(error)
    if status is not None:
        return status == 429
    if non_transient_error(error):
        return False
    for candidate in error_candidates(error):
        if candidate.get("code") in ("rate_limit_exceeded", "too_many_requests") or candidate.get("type") == "rate_limit_error":
            return True
        if candidate.get("codex_error_info") in ("rate_limit_exceeded", "usage_limit_exceeded"):
            return True
        message = candidate.get("message")
        if isinstance(message, str) and RATE_LIMIT.search(message):
            return True
    return False


class Session:
    def __init__(self, path, project):
        self.path = path
        self.project = project
        self.offset = 0
        self.mtime = 0
        self.identity = None
        self.provider = None
        self.source = None
        self.cli_continuation = False
        self.desktop_continuation = False
        self.turn = self.model = self.effort = None
        self.started = self.finished = self.observed = self.last_activity = 0
        self.calls = self.tokens = self.level = 0
        self.assistant_turns = self.metrics_at = 0
        self.in_model_group = False
        self.turns = self.user_messages = 0
        self.pending = {}
        self.cells = set()
        self.wait_deadlines = {}
        self.retired_waits = set()
        self.requests = []
        self.request_count = 0
        self.inherited = self.from_handoff = self.retried = False
        self.manual_input = False
        self.inherited_prompt = None
        self.reply_iteration = None
        self.unsafe = self.mixed = self.limited = self.confirmed = self.rate_limited = False
        self.failed = self.stopped = self.limit_event = self.rate_limit_event = False
        self.active = False
        self.succeeded = False
        self.complete = False
        self.session_id = ''

    def read(self):
        self.complete = False
        with self.path.open('rb') as stream:
            stat = os.fstat(stream.fileno())
            if self.identity != stat.st_ino or stat.st_size < self.offset:
                self.__init__(self.path, self.project)
                self.identity = stat.st_ino
            stream.seek(self.offset)
            if not self.offset:
                first = stream.readline()
                if not first.endswith(b'\n'):
                    return
                record = json.loads(first)
                meta = record.get('payload') or {}
                if record.get('type') != 'session_meta' or not same_project(meta.get('cwd'), self.project):
                    return
                self.session_id = meta.get('id') or self.path.name
                if supported_source(meta):
                    self.provider = meta.get('model_provider')
                    self.source = meta.get('source')
                    self.desktop_continuation = desktop_continuation(meta)
                    self.cli_continuation = self.source == 'exec' or self.desktop_continuation
                self.offset = stream.tell()
            for line in stream:
                if not line.endswith(b'\n'):
                    return
                self.consume(json.loads(line))
                self.offset += len(line)
            self.mtime = stat.st_mtime_ns
            self.complete = True

    def consume(self, record):
        data = record.get('payload') or {}
        kind = data.get('type')
        category = record.get('type')
        if category == 'event_msg' and kind == 'task_started':
            self.turn = data.get('turn_id')
            self.started = self.last_activity = timestamp(record)
            self.turns += 1
            self.in_model_group = False
            self.active = bool(self.turn)
            self.succeeded = False
            self.finished = 0
            self.reply_iteration = None
            self.model = self.effort = None
            self.limited = self.confirmed = self.rate_limited = False
            self.failed = self.stopped = self.retried = False
            self.limit_event = self.rate_limit_event = False
            self.cells.clear()
            if self.pending.keys() - self.wait_deadlines.keys():
                self.unsafe = True
            self.request_count = len(self.requests)
            return
        # A terminal event can reach the rollout before the final tool result.
        if (category == 'response_item' and kind in TOOL_PAIRS.values() and data.get('execution') != 'server'
                and (self.active or self.limited)):
            self.in_model_group = False
            self.tool_output(data)
            if record.get('timestamp'):
                self.last_activity = timestamp(record)
            return
        if not self.active:
            if self.limited and category == 'response_item' and (kind in TOOL_PAIRS or data.get('role') == 'user'):
                self.unsafe = True
            if category == 'event_msg' and kind == 'turn_aborted':
                self.limited = self.confirmed = self.rate_limited = False
            return
        # Desktop settings can be appended hours after exec has stopped.
        if record.get('timestamp') and (category == 'response_item' or (
                category == 'event_msg' and kind in ('token_count', 'item_completed', 'error'))):
            self.last_activity = timestamp(record)
        if category == 'turn_context':
            if self.turn != data.get('turn_id'):
                return
            if (not same_project(data.get('cwd'), self.project) or not route(self.provider, data.get('model'))
                    or (self.model and self.model != data['model'])):
                self.mixed = True
                self.model = None
                return
            self.model = data['model']
            if data.get('effort') in VALID_EFFORTS:
                self.effort = data['effort']
        elif category == 'response_item':
            # Group adjacent model items like the gateway. A Codex task can span many turns.
            model_item = kind in MODEL_ITEMS or (kind == 'message' and data.get('role') == 'assistant')
            if self.model and model_item and not self.in_model_group:
                self.assistant_turns += 1
                self.metrics_at = self.last_activity
            self.in_model_group = model_item
            if kind == 'message' and data.get('role') == 'user' and self.provider in ('pirten', 'magpie'):
                self.user_message(data.get('content'))
            elif data.get('execution') != 'server' and kind in TOOL_PAIRS:
                key = data.get('call_id')
                if not key or key in self.pending or key in self.retired_waits:
                    self.unsafe = True
                    return
                self.pending[key] = (TOOL_PAIRS[kind], data.get('name'))
                if kind == 'function_call' and data.get('name') == 'wait':
                    deadline = cell_wait_deadline(data, self.cells, timestamp(record))
                    if deadline is not None:
                        self.wait_deadlines[key] = (self.turn, deadline)
        elif category == 'event_msg':
            if kind == 'token_count' and self.model:
                usage = (data.get('info') or {}).get('last_token_usage') or {}
                self.calls += 1
                self.tokens = int(usage.get('input_tokens') or 0)
                self.observed = self.metrics_at = timestamp(record)
                if self.wait_deadlines and len(self.requests) > self.request_count and not self.stopped:
                    self.retire_old_waits()
            elif kind == 'turn_aborted':
                self.active = False
                self.limited = False
                self.rate_limited = False
            elif kind == 'error':
                err = data.get('error') if isinstance(data.get('error'), dict) else data
                if limit_error(err) or limit_error(data):
                    self.limit_event = True
                elif rate_limit_error(err):
                    self.rate_limit_event = True
                else:
                    self.failed = True
            elif kind == 'task_complete' and self.turn == data.get('turn_id'):
                self.active = False
                self.finished = timestamp(record)
                message = data.get('last_agent_message') or ''
                self.limited = bool(self.model and (limit_error(data.get('error')) or
                                    (self.limit_event and not data.get('error') and not message)))
                self.rate_limited = bool(self.model and not self.limited and (
                                    rate_limit_error(data.get('error')) or
                                    (self.rate_limit_event and not data.get('error') and not message)))
                self.succeeded = bool(self.model and message and not data.get('error') and not self.failed
                                      and not self.mixed and not self.stopped)
                self.confirmed = self.succeeded and confirms_handoff(message)
                if self.confirmed:
                    self.reply_iteration = opening_iteration(message)

    def retire_old_waits(self):
        # Only retire the poll after a later user turn has actually progressed.
        for key, (turn, deadline) in list(self.wait_deadlines.items()):
            if turn != self.turn and self.observed >= deadline:
                del self.pending[key]
                del self.wait_deadlines[key]
                self.retired_waits.add(key)

    def tool_output(self, data):
        key = data.get('call_id')
        kind = data['type']
        if key in self.retired_waits and kind == 'function_call_output':
            self.retired_waits.remove(key)
            return
        expected, name = self.pending.get(key, (None, None))
        if not key or expected != kind:
            self.unsafe = True
            return
        del self.pending[key]
        poll = self.wait_deadlines.pop(key, None)
        output = data.get('output')
        if (name == 'exec' and kind == 'custom_tool_call_output') or (poll and poll[0] == self.turn):
            cell = RUNNING_CELL.match(output) if isinstance(output, str) else None
            if cell:
                self.cells.add(cell[1])

    def user_message(self, content):
        if isinstance(content, str):
            content = [{'type': 'input_text', 'text': content}]
        if not isinstance(content, list) or not content:
            self.unsafe = True
            return
        parts = [p.get('text', '').strip() for p in content if p.get('type') == 'input_text']
        if parts and all(p.startswith(('# AGENTS.md instructions', '<environment_context>', '<current_time_reminder>')) for p in parts):
            return
        text = ' '.join(parts).strip()
        self.user_messages += 1
        if self.provider and len(parts) == len(content) == 1 and text == RETRY_PROMPT and (
                self.inherited or self.from_handoff or self.requests):
            self.retried = True
            return
        if self.provider and not self.requests and len(parts) == len(content) == 1:
            if text == PROMPT or re.fullmatch(r'本次交接为第 [0-9]{1,6} 版迭代。' + re.escape(PROMPT), text):
                self.from_handoff = True
                return
            match = re.match(
                r'(?:原会话因 Pirten 累计调用到限而中断|原续接会话因 Pirten HTTP 429 限流中断且原会话已被占用)。本地记录 (\d{1,6}) 次',
                text)
            if match and len(text) <= 6000:
                try:
                    tasks = json.loads(text.partition('\n')[2])
                except (ValueError, RecursionError):
                    tasks = None
                if (isinstance(tasks, list) and 0 < len(tasks) <= 32 and all(isinstance(t, str) for t in tasks)
                        and text in (recovery_prompt(int(match[1]), tasks), rate_limit_recovery_prompt(int(match[1]), tasks))):
                    self.inherited = True
                    self.inherited_prompt = text
                    for task in tasks:
                        self.add_request(task)
                    return
        if len(parts) != len(content):
            self.unsafe = True
            return
        self.manual_input = True
        self.add_request(text)

    def add_request(self, text):
        # Never trim away a qualification, include tool text or relay a mixed-media request.
        if (not text or len(text) > 400 or PRIVATE.search(text)
                or text.startswith(('<', '#', '原会话因 Pirten', '原续接会话因 Pirten',
                                    '请先阅读项目根目录的 HANDOFF.md', '本次交接为第 ', '上一次请求触发 HTTP 429'))):
            self.unsafe = True
            return
        if STOP_REQUEST.search(text):
            self.stopped = True
        if len(self.requests) >= 32:
            self.unsafe = True
            return
        self.requests.append(text)

    def candidate(self, modified):
        if self.complete and self.confirmed and not self.pending and self.started <= modified <= self.finished:
            return self.provider, self.model, self.effort

    def recovery(self, current=None, history=None):
        if self.pending:
            return 10, None
        if (not self.limited or self.failed or self.stopped or self.unsafe or self.mixed or not self.complete
                or not self.model or ((self.inherited or self.from_handoff) and not self.calls)):
            return 11, None
        if self.from_handoff and not self.requests and current and current[0] <= self.started:
            if history and history.get(current[1]) in ('completed', 'uncertain', 'starting', 'retrying'):
                return 9, PROMPT
        # A managed desktop continuation may hit the provider cap during an
        # internal follow-up task without receiving a fresh user message. Its
        # inherited prompt already authorizes the same unfinished task, so the
        # equality check must not strand that continuation at `uncertain`.
        # Ordinary sessions still require progress after the current task to
        # avoid replaying a request that may already have run.
        managed_continuation = self.desktop_continuation and self.inherited and self.calls > 0
        if (not self.requests
                or (len(self.requests) == self.request_count and not self.retried and not managed_continuation)
                or sum(map(len, self.requests)) > 900):
            return 11, None
        return 9, recovery_prompt(self.calls, self.requests)


def recovery_prompt(calls, requests):
    return (f'原会话因 Pirten 累计调用到限而中断。本地记录 {calls} 次用量事件，未发现待返回工具。以下是同项目用户任务记录，按顺序核对目标与授权，'
                   '以最后的纠偏为准。旧 HANDOFF.md 可能过期。先检查当前 Git 状态、已有结果和正在运行的操作。'
                   '仅继续可核实、已授权且未完成的步骤，禁止重放已执行的工具、提交、发布或付款；'
                   '目标、进度或授权不清楚时先请用户确认。\n' + json.dumps(requests, ensure_ascii=False))


def rate_limit_recovery_prompt(calls, requests):
    return (f'原续接会话因 Pirten HTTP 429 限流中断且原会话已被占用。本地记录 {calls} 次用量事件，未发现待返回工具。以下是同项目用户任务记录，按顺序核对目标与授权，'
            '以最后的纠偏为准。旧 HANDOFF.md 可能过期。先检查当前 Git 状态、已有结果和正在运行的操作。'
            '仅继续可核实、已授权且未完成的步骤，禁止重放已执行的工具、提交、发布或付款；'
            '目标、进度或授权不清楚时先请用户确认。\n' + json.dumps(requests, ensure_ascii=False))


def completed_session(path, project, modified):
    session = Session(path, project)
    session.read()
    return session.candidate(modified)


def session_files(root, cache, since):
    resolved = root.resolve()
    for path in root.glob('*/*/*/rollout-*.jsonl'):
        try:
            stat = path.stat()
            if stat.st_mtime < since and path not in cache:
                continue
            if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(resolved):
                continue
            yield path, (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        except (OSError, ValueError, RuntimeError):
            cache.pop(path, None)


def changed_sessions(root, project, cache, since):
    found = []
    # Windows may defer updating mtime while Codex holds the rollout open.
    # Keep following a known session while its events are still recent.
    for cached, (key, session) in list(cache.items()):
        if not session.active and key[2] < since * 1e9 and max(session.observed, session.finished) < since:
            del cache[cached]
    for path, key in session_files(root, cache, since):
        try:
            old, session = cache.get(path, (None, None))
            if old != key:
                if not session or old[1] >= key[1]:
                    session = Session(path, project)
                session.read()
                cache[path] = (key, session)
            if session.session_id:
                found.append(session)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            cache.pop(path, None)
    return found


def parse_config(data):
    # Magpie may use Python 3.9/3.10, before tomllib joined the standard library.
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib
        except ImportError:
            from pip._vendor import tomli as tomllib
    parsed = tomllib.loads(data.decode('utf-8-sig'))
    if not isinstance(parsed.get('projects', {}), dict):
        raise ValueError('invalid Codex projects')
    return parsed


def trusted_projects(home):
    try:
        projects = parse_config((home / 'config.toml').read_bytes()).get('projects', {})
    except FileNotFoundError:
        return set()
    trusted, excluded = set(), set()
    for raw, settings in projects.items():
        path = Path(raw)
        if not path.is_absolute():
            continue
        try:
            project = path.resolve(strict=True)
            marker = project / '.git'
            if project == project.parent or marker.is_symlink() or not (marker.is_dir() or marker.is_file()):
                continue
        except (OSError, ValueError, RuntimeError):
            continue
        if isinstance(settings, dict) and settings.get('trust_level') == 'trusted':
            trusted.add(project)
        else:
            excluded.add(project)
    return trusted - excluded


def owned_entry(path, directory=False, private=False):
    info = path.lstat()
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
        raise ValueError('unexpected file type')
    if os.name == 'posix' and (info.st_uid != os.getuid() or info.st_mode & (0o077 if private else 0o022)):
        raise ValueError('unsafe owner or permissions')
    return info


def trust_identity(raw):
    """Pin the original directory and Git marker, never infer trust from a session."""
    project = Path(raw)
    if (not project.is_absolute() or project == project.parent or project == Path.home()
            or project.resolve(strict=True) != project or not project.is_dir()):
        raise ValueError('invalid project root')
    def identity(info):
        if not info.st_ino:
            raise ValueError('no stable file identity')
        birth = getattr(info, 'st_birthtime_ns', int(getattr(info, 'st_birthtime', 0) * 1e9))
        return [info.st_dev, info.st_ino, birth]
    root = identity(owned_entry(project, directory=True))
    marker = project / '.git'
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return [root, None]
    is_dir = stat.S_ISDIR(info.st_mode)
    info = owned_entry(marker, directory=is_dir)
    return [root, identity(info) + ([] if is_dir else [info.st_mtime_ns, info.st_size])]


def trust_decisions(projects):
    # Any non-trusted entry, including an alias, overrides the saved grant.
    grants, blocked = {}, set()
    for raw, settings in projects.items():
        path = Path(raw)
        if not path.is_absolute():
            continue
        resolved = path.resolve()
        if isinstance(settings, dict) and settings.get('trust_level') == 'trusted':
            grants[raw] = resolved
        else:
            blocked.add(path)
            blocked.add(resolved)
    return grants, blocked


class TrustRecovery:
    """Opt-in, local allowlist. The discovery process is the sole repair writer."""
    def __init__(self, home):
        self.home = home
        self.state = home / 'magpie-turn-guard'
        self.path = self.state / 'trust-recovery.json'
        self.config = home / 'config.toml'
        self.pending = None

    def read(self):
        owned_entry(self.state, directory=True, private=True)
        if owned_entry(self.path, private=True).st_size > 1048576:
            raise ValueError('oversized trust file')
        data = json.loads(self.path.read_bytes())
        if not isinstance(data, dict) or data.get('version') != 1 or not isinstance(data.get('projects'), dict):
            raise ValueError('invalid trust file')
        return data['projects']

    def save(self, entries):
        write_json_atomic(self.path, {'version': 1, 'projects': entries})

    def locked(self):
        owned_entry(self.home, directory=True)
        owned_entry(self.state, directory=True, private=True)
        path = self.state / 'trust-recovery.lock'
        if path.is_symlink():
            raise ValueError('invalid lock')
        stream = path.open('a+b')
        try:
            lock_file(stream)
            return stream
        except Exception:
            stream.close()
            raise

    def configure(self, action):
        if action == 'status':
            if not self.path.exists():
                print('项目信任自动恢复未开启。')
            else:
                print(f'项目信任自动恢复已开启，已登记 {len(self.read())} 个项目。')
            return
        self.state.mkdir(mode=0o700, exist_ok=True)
        with self.locked():
            if action == 'off':
                self.path.unlink(missing_ok=True)
                print('项目信任自动恢复已关闭，Codex 配置未更改。')
                return
            if action != 'on' or self.path.is_symlink():
                raise ValueError('invalid trust recovery option')
            owned_entry(self.config)
            config = self.config.read_bytes()
            grants, blocked = trust_decisions(parse_config(config).get('projects', {}))
            entries = {}
            for raw, project in grants.items():
                if project in blocked or project != Path(raw):
                    continue
                try:
                    entries[raw] = trust_identity(raw)
                except (OSError, ValueError, RuntimeError):
                    continue
            if not entries or self.config.read_bytes() != config:
                raise ValueError('no stable trusted projects')
            self.save(entries)
            print(f'项目信任自动恢复已开启，已登记 {len(entries)} 个项目。')

    def poll(self):
        if not self.path.exists():
            self.pending = None
            return 0
        try:
            with self.locked():
                entries = self.read()
                info = owned_entry(self.config)
                original = self.config.read_bytes()
                config = parse_config(original)
                if not config:
                    raise ValueError('empty config')
                projects = config.get('projects', {})
                grants, blocked = trust_decisions(projects)
                retained = {k: v for k, v in entries.items() if Path(k) not in blocked}
                if len(retained) != len(entries):
                    # Forget an observed revocation even if the next profile omits it.
                    self.save(retained)
                missing = set(map(Path, retained)) - set(grants.values())
                fingerprint = (info.st_dev, info.st_ino, info.st_mtime_ns, hashlib.sha256(original).digest(),
                               hashlib.sha256(self.path.read_bytes()).digest())
                previous = self.pending
                self.pending = fingerprint if missing else None
                if missing and previous == fingerprint:
                    additions = {}
                    for raw, expected in retained.items():
                        if Path(raw) not in missing or raw in projects:
                            continue
                        try:
                            if trust_identity(raw) == expected:
                                additions[raw] = {'trust_level': 'trusted'}
                        except (OSError, ValueError, RuntimeError):
                            continue
                    if additions:
                        self.restore(original, config, additions, info)
                        self.pending = None
                return len(retained)
        except (OSError, ValueError, ImportError, RuntimeError):
            self.pending = None
            return -1

    def restore(self, original, config, additions, info):
        newline = '\r\n' if b'\r\n' in original else '\n'
        extra = ''.join(f'{newline}[projects.{json.dumps(raw, ensure_ascii=False)}]{newline}'
                        f'trust_level = "trusted"{newline}' for raw in additions)
        updated = original + extra.encode('utf-8')
        expected = {**config, 'projects': {**config.get('projects', {}), **additions}}
        if parse_config(updated) != expected:
            raise ValueError('unexpected configuration change')
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.home, prefix='.trust-', delete=False) as out:
                temp = Path(out.name)
                out.write(updated)
                out.flush()
                os.fsync(out.fileno())
            current = owned_entry(self.config)
            if ((info.st_dev, info.st_ino, info.st_mtime_ns) != (current.st_dev, current.st_ino, current.st_mtime_ns)
                    or self.config.read_bytes() != original):
                return
            os.replace(temp, self.config)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)


class ProjectRoute:
    """Follow routing metadata without retaining prompts or tool output."""

    def __init__(self):
        self.offset = 0
        self.project = None
        self.provider = None
        self.pirten = False
        self.updated = 0

    def read(self, path, trusted):
        with path.open('rb') as stream:
            if not self.offset:
                first = stream.readline()
                if not first.endswith(b'\n'):
                    return
                record = json.loads(first)
                meta = record.get('payload') or {}
                cwd = meta.get('cwd')
                if (record.get('type') != 'session_meta' or not supported_source(meta)
                        or meta.get('model_provider') not in ('magpie', 'pirten')
                        or not isinstance(cwd, str) or not Path(cwd).is_absolute()):
                    return
                project = Path(cwd).resolve(strict=True)
                if project not in trusted:
                    return
                self.project = project
                self.provider = meta['model_provider']
                self.offset = stream.tell()
            else:
                stream.seek(self.offset)
            for line in stream:
                if not line.endswith(b'\n'):
                    break
                self.offset += len(line)
                if b'"turn_context"' not in line:
                    continue
                record = json.loads(line)
                if record.get('type') == 'turn_context':
                    data = record.get('payload') or {}
                    self.pirten = route(self.provider, data.get('model')) and same_project(data.get('cwd'), self.project)


def project_key(project):
    return hashlib.sha256(os.fsencode(project)).hexdigest()


def has_pending_work(home, project, now):
    # A persisted 429 or interrupted launch can outlive the one-hour activity window.
    state = home / 'magpie-turn-guard'
    key = project_key(project)
    if (state / (key + '.retry.json')).is_file():
        return True
    path = state / (key + '.json')
    try:
        if path.stat().st_mtime >= now - MAX_RETRY_WINDOW:
            history = load_history(path)
            return any(status in ('starting', 'retrying', 'uncertain', 'waiting_tools') for status in history.values())
    except (OSError, ValueError):
        pass
    return False


def discover_projects(home, trusted, cache, now):
    selected = set()
    recent = {}
    since = now - 3600
    for path, key in session_files(home / 'sessions', cache, since):
        old, probe = cache.get(path, (None, None))
        if key != old:
            if not old or old[0] != key[0] or old[1] >= key[1]:
                probe = ProjectRoute()
            try:
                probe.read(path, trusted)
            except (OSError, ValueError, RuntimeError, TypeError, AttributeError):
                continue
            probe.updated = now if old else key[2] / 1e9
        if probe.updated >= since:
            recent[path] = (key, probe)
            if probe.pirten and probe.project in trusted:
                selected.add(probe.project)
    cache.clear()
    cache.update(recent)
    selected.update(project for project in trusted - selected if has_pending_work(home, project, now))
    return selected


def unmatched_watchers(home, trusted, selected, seen, now):
    """Report missing trust without opening untrusted projects or granting access."""
    # A config replacement can drop every project, even across a host restart.
    # Only remember opaque project keys. A lock can predate its current watcher.
    cutoff = now - MAX_RETRY_WINDOW
    for project in selected:
        seen[project_key(project)] = now
    state = home / 'magpie-turn-guard'
    try:
        if not state.is_symlink():
            for path in state.iterdir():
                match = re.fullmatch(r'([0-9a-f]{64})(?:\.(?:retry\.)?json)?', path.name)
                if not match:
                    continue
                try:
                    if path.is_symlink() or not path.is_file():
                        continue
                    modified = path.stat().st_mtime
                except OSError:
                    continue
                if cutoff < modified <= now:
                    key = match[1]
                    seen[key] = max(seen.get(key, 0), modified)
    except OSError:
        pass  # A missing state directory must not interrupt project discovery.
    for key in list(seen):
        if seen[key] <= cutoff:
            del seen[key]
    return len(seen.keys() - {project_key(project) for project in trusted})


def discover(home, enabled_ms):
    disconnected = watch_stdin()
    recovery = TrustRecovery(home)
    cache = {}
    seen = {}
    trusted_since = {}
    previous = None
    while not disconnected(0):
        try:
            protected = recovery.poll()
            trusted = trusted_projects(home)
            if trusted != trusted_since.keys():
                cache.clear()
                # Include handoffs between polls, but only after trust and activation.
                changed_ms = (home / 'config.toml').stat().st_mtime_ns // 1_000_000 if trusted else 0
                trusted_since = {p: trusted_since.get(p, max(enabled_ms, changed_ms)) for p in trusted}
            now = time.time()
            selected = discover_projects(home, trusted, cache, now) if trusted else set()
            snapshot = {'status': 1, 'protected': protected,
                        'projects': [[str(p), trusted_since[p]] for p in sorted(selected)],
                        'unmatched': unmatched_watchers(home, trusted, selected, seen, now)}
        except (OSError, ValueError, ImportError) as exc:
            trusted_since.clear()
            cache.clear()
            snapshot = {'status': 3 if isinstance(exc, ImportError) else 2, 'projects': []}
        if snapshot != previous:
            # Private pipe to the plugin host, never forwarded to Magpie logs or the settings page.
            print(json.dumps(snapshot), flush=True)
            previous = snapshot
        if disconnected(3):
            return


def running_path(state_path):
    return state_path.with_suffix('.running.json')


def read_running_meta(state_path, digest):
    path = running_path(state_path)
    try:
        if path.is_symlink() or path.stat().st_size > 16384:
            return None
        saved = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(saved, dict) or saved.get('digest') != digest or not valid_thread_id(saved.get('thread_id')):
        return None
    return saved


def starting_thread(state_path, digest, recent, started):
    saved = read_running_meta(state_path, digest)
    if saved is None:
        return None
    matches = [s for s in recent if s.session_id == saved['thread_id'] and s.cli_continuation
               and s.complete and s.model and (s.from_handoff or s.inherited) and s.started >= started - 1
               and not (s.unsafe or s.stopped or s.mixed or s.manual_input)]
    if len(matches) != 1:
        return None
    child = matches[0]
    if any(s is not child and (s.started >= child.started or s.finished >= child.started
                               or s.active and s.observed >= child.started) for s in recent):
        return None
    return child


def reconcile_starting(state_path, history, recent, now, show=False, allow_rate_limit=False):
    """Only the lock owner can reconcile work left behind by a previous watcher."""
    pending = [digest for digest, status in history.items() if status == 'starting']
    if not pending:
        return None
    started = state_path.stat().st_mtime
    child = starting_thread(state_path, pending[0], recent, started) if len(pending) == 1 else None
    if child and (child.succeeded or child.limited) and not child.pending and unchanged(child):
        record_status(state_path, history, pending[0], 'completed')
        if show:
            show_thread(child.session_id)
        if not child.limited:
            print('已核对上次交接，续跑结束。', flush=True)
        return child
    if allow_rate_limit and child and child.rate_limited and not child.pending and unchanged(child):
        return child
    if now - started < STARTING_STALE_SECONDS or any(
            s.active and now - s.last_activity < STARTING_STALE_SECONDS for s in recent):
        return None
    for digest in pending:
        record_status(state_path, history, digest, 'uncertain')
    if any(s.cli_continuation and (s.inherited or s.from_handoff) and s.pending
           and s.started >= started - 1 for s in recent):
        print('PIRTEN_RESULT 16', flush=True)
    else:
        print('上次交接长时间没有进展，执行结果待核对。', flush=True)
    return None


def notify(level):
    text = {1: '请整理任务进度，准备交接。', 2: '已到交接点，请现在保存 HANDOFF.md。',
            3: '接近会话上限，请立即保存进度并交接。'}[level]
    print('Pirten 提醒：' + text, flush=True)
    if sys.platform == 'darwin':
        try:
            subprocess.run(['/usr/bin/osascript', '-e', 'display notification "' + text + '" with title "百轮守护"'],
                           timeout=3, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass


def progress(session):
    gemini = re.search(r'(?:^|/)gemini(?:[._-]|$)', session.model or '', re.I)
    turn_limit, call_limit, input_limit = (140, 140, 1000000) if gemini else (100, 100, 250000)
    count_ratio = max(session.assistant_turns / turn_limit, session.calls / call_limit)
    input_ratio = session.tokens / input_limit
    if count_ratio >= 0.90 or input_ratio >= 0.88:
        level = 3
    elif count_ratio >= 0.85 or input_ratio >= 0.85:
        level = 2
    else:
        level = int(input_ratio >= 0.64)
    if session.active and level > session.level:
        notify(level)
    session.level = max(level, session.level)
    print('PIRTEN_COUNT', int(session.metrics_at * 1000), session.calls, session.tokens, len(session.pending),
          input_limit, session.assistant_turns, flush=True)


def recovery_id(session):
    identity = json.dumps(['limit', session.session_id, session.turn])
    return hashlib.sha256(identity.encode()).hexdigest()


def unchanged(session):
    try:
        stat = session.path.stat()
        return (not session.path.is_symlink() and stat.st_ino == session.identity
                and stat.st_size == session.offset and stat.st_mtime_ns == session.mtime)
    except OSError:
        return False


def read_handoff(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 131072:
        return None, ''
    content = path.read_bytes()
    text = content.decode("utf-8")
    if not all(word in text for word in ("目标", "已完成", "验证", "下一步", "约束")):
        return None, ''
    return (path.stat().st_mtime, hashlib.sha256(content).hexdigest()), text


def handoff(path):
    return read_handoff(path)[0]


def open_desktop(project, model, opening=PROMPT):
    prompt = f"本次交接使用 Pirten 的 {model}。请先核对当前项目。" + opening
    query = urlencode({"path": str(project), "prompt": prompt}, quote_via=quote)
    subprocess.run(["/usr/bin/open", "-b", "com.openai.codex", "codex://threads/new?" + query],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=10, check=True)
    print("已请求打开 Codex 桌面新对话，请核对项目和 Pirten 模型后发送。", flush=True)


def show_thread(thread_id):
    if not valid_thread_id(thread_id):
        print("会话 ID 无效，未打开桌面。请勿重复发送。", flush=True)
        return False
    try:
        subprocess.run(["/usr/bin/open", "-b", "com.openai.codex", "codex://threads/" + thread_id],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=10, check=True)
        return True
    except (OSError, subprocess.SubprocessError):
        print("桌面打开失败，请按会话 ID 核对进度，避免重复发送。", flush=True)
        return False


class SessionLimit(Exception):
    """CLI reached its session cap. The watcher will validate the corresponding rollout."""


class LaunchFailed(OSError):
    """Popen failed before the CLI could accept a task."""

    def __init__(self, prepared_thread=None):
        super().__init__('Codex 进程未能启动。')
        self.prepared_thread = prepared_thread


class RateLimit(Exception):
    """CLI ended with HTTP 429 rate limiting and may be retried after backoff."""

    def __init__(self, thread_id=None, opened=False):
        super().__init__("rate_limit")
        self.thread_id = thread_id
        self.opened = opened


class ThreadLocked(Exception):
    """CLI could not resume the continuation thread because another writer holds its lock."""

    def __init__(self, thread_id=None, opened=False):
        super().__init__("thread_locked")
        self.thread_id = thread_id
        self.opened = opened


class LaunchUncertain(SystemExit):
    """CLI ended abnormally without a confirmed recoverable signal on stdout."""

    def __init__(self, message, thread_id=None, opened=False, non_transient=False):
        super().__init__(message)
        self.thread_id = thread_id
        self.opened = opened
        self.non_transient = non_transient


class WatcherDisconnected(Exception):
    """Host closed the watcher pipe while a detached continuation CLI is still running."""

    def __init__(self, launched=True):
        super().__init__('watcher_disconnected')
        self.launched = launched


def should_show_thread(event):
    kind = event.get("type")
    if kind in ("item.started", "item.completed"):
        item = event.get("item")
        return isinstance(item, dict) and item.get("type") not in (None, "error", "user_message")
    return False


def read_pipe(fd):
    """Read available bytes, returning None on timeout and empty bytes at EOF."""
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
        available = wintypes.DWORD(0)
        if not kernel32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(available), None):
            return b""
        if not available.value:
            time.sleep(0.2)
            return None
        return os.read(fd, min(available.value, 65536))

    ready, _, _ = select.select([fd], [], [], 0.2)
    return os.read(fd, 65536) if ready else None


def close_detached_streams(fds=(), readers=(), paths=()):
    """Close handles before unlinking so Windows can remove temporary stream files."""
    for reader in readers:
        if reader is not None:
            try:
                reader.close()
            except OSError:
                pass
    for fd in fds:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def open_detached_streams():
    """Back managed CLI stdout/stderr with private files so watcher exit never triggers SIGPIPE."""
    if sys.platform == 'win32':
        cutoff = time.time() - 3600
        temp_dir = Path(tempfile.gettempdir())
        for pattern in ('magpie-turn-guard-*.out', 'magpie-turn-guard-*.err'):
            for stale in temp_dir.glob(pattern):
                try:
                    if not stale.is_symlink() and stale.is_file() and stale.stat().st_mtime < cutoff:
                        stale.unlink(missing_ok=True)
                except OSError:
                    pass
    paths = []
    writers = []
    readers = []
    try:
        for suffix in ('.out', '.err'):
            fd, name = tempfile.mkstemp(prefix='magpie-turn-guard-', suffix=suffix)
            writers.append(fd)
            paths.append(Path(name))
            readers.append(open(name, 'rb'))
    except OSError:
        close_detached_streams(writers, readers, paths)
        raise
    return writers[0], writers[1], readers[0], readers[1], paths


def cli_lines(process, stream, regular_file=False, stop=None):
    """Read JSONL or diagnostics without waiting for descendants to close the pipe."""
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        fd = None
    if not isinstance(fd, int):
        # In-memory text streams already yield complete lines.
        if hasattr(stream, '__iter__'):
            for line in stream:
                if stop is not None and stop.is_set():
                    return
                yield line
        return

    pending = bytearray()
    drain_until = None
    exit_size = 0
    while True:
        if stop is not None and stop.is_set():
            return
        # Drain queued bytes after exit, even if another writer keeps the pipe busy.
        if drain_until is None and process.poll() is not None:
            drain_until = time.monotonic() + 1
            if regular_file:
                try:
                    exit_size = os.fstat(fd).st_size
                except OSError:
                    exit_size = 0
        if drain_until is not None and time.monotonic() >= drain_until:
            if regular_file:
                try:
                    pos = os.lseek(fd, 0, os.SEEK_CUR)
                except OSError:
                    pos = exit_size
                if pos >= exit_size:
                    break
            else:
                break
        if regular_file:
            chunk = os.read(fd, 65536)
            if chunk == b'':
                if process.poll() is not None:
                    # Re-read once after observing exit to catch the final flushed write.
                    chunk = os.read(fd, 65536)
                    if chunk == b'':
                        break
                else:
                    if stop is not None:
                        if stop.wait(0.1):
                            return
                    else:
                        time.sleep(0.1)
                    yield None
                    continue
        else:
            chunk = read_pipe(fd)
            if chunk == b'' or (chunk is None and drain_until is not None):
                break
            if chunk is None:
                yield None
                continue
        parts = chunk.split(b'\n')
        for part in parts[:-1]:
            pending.extend(part)
            yield pending.decode('utf-8', errors='replace').rstrip('\r')
            pending.clear()
        pending.extend(parts[-1])
        if len(parts) == 1:
            yield None
    if pending:
        yield pending.decode('utf-8', errors='replace')


def drain_stderr(process, mirror=False, stream=None, regular_file=False, stop=None):
    signals = {"thread_locked": False}
    if stream is None:
        stream = getattr(process, 'stderr', None)
    if stream is None:
        return None, signals

    def reader():
        try:
            for line in cli_lines(process, stream, regular_file=regular_file, stop=stop):
                if line is None:
                    continue
                if THREAD_LOCKED.search(line):
                    signals["thread_locked"] = True
                if mirror:
                    print(line.rstrip('\r\n'), file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    return thread, signals


def stop_process(process):
    if process.poll() is not None:
        return False
    sent = False
    try:
        if sys.platform == "win32":
            result = subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            sent = result.returncode == 0
        else:
            process.terminate()
            sent = True
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
            sent = True
        except OSError:
            pass
    return sent


def desktop_project_id(request, project):
    """Only attach a new thread when exactly one Codex project owns this root."""
    matches = set()
    params = {'limit': 100}
    while True:
        page = request('project/list', params)
        for item in page['data']:
            if any(same_project(root['path'], project) for root in item['roots']):
                matches.add(item['id'])
                if len(matches) > 1:
                    return None
        cursor = page.get('nextCursor')
        if not cursor:
            return next(iter(matches), None)
        if cursor == params.get('cursor'):
            raise ValueError('Repeated project cursor')
        params = {'limit': 100, 'cursor': cursor}


def create_desktop_thread(process, project, provider, model):
    # Local app-server creates interactive threads. Plain exec threads are filtered
    # out of the default desktop list. Never send a task through this connection.
    lines = cli_lines(process, process.stdout)
    deadline = time.monotonic() + 10
    request_id = 0

    def send(message):
        process.stdin.write(json.dumps(message) + '\n')
        process.stdin.flush()

    def request(method, params):
        nonlocal request_id
        request_id += 1
        send({'id': request_id, 'method': method, 'params': params})
        for line in lines:
            if time.monotonic() >= deadline:
                raise TimeoutError('Codex app-server timeout')
            if line is None:
                continue
            reply = json.loads(line)
            if 'method' in reply or reply.get('id') != request_id:
                continue
            # Older app-servers can create interactive threads without the projects API.
            if method == 'project/list' and (reply.get('error') or {}).get('code') == -32601:
                return {'data': []}
            if not isinstance(reply.get('result'), dict):
                raise ValueError('Codex app-server rejected request')
            return reply['result']
        raise EOFError('Codex app-server closed')

    request('initialize', {'clientInfo': {'name': DESKTOP_ORIGINATOR, 'version': '1'},
                           'capabilities': {'experimentalApi': True}})
    send({'method': 'initialized'})
    project_id = desktop_project_id(request, project)
    params = {'cwd': str(project), 'modelProvider': provider, 'model': model,
              'sandbox': 'workspace-write', 'approvalPolicy': 'on-request', 'approvalsReviewer': 'user'}
    if project_id:
        params['projectId'] = project_id
    started = request('thread/start', params)
    thread = started['thread']
    thread_id = thread['id']
    if (not valid_thread_id(thread_id) or not same_project(thread.get('cwd'), project)
            or not desktop_continuation(thread) or started.get('model') != model
            or thread.get('modelProvider') != provider or thread.get('projectId') != project_id
            or thread.get('ephemeral') or thread.get('turns') != [] or thread.get('forkedFromId')
            or thread.get('parentThreadId') or thread.get('attachedToThreadId')):
        raise ValueError('Unexpected desktop thread')
    # Naming persists the otherwise empty thread so exec resume can take its writer lock.
    name = datetime.now().strftime('交接续跑 · %m-%d %H:%M:%S')
    request('thread/name/set', {'threadId': thread_id, 'name': name})
    return thread_id


def prepare_desktop_thread(binary, project, provider, model):
    try:
        with subprocess.Popen([binary, 'app-server', '--stdio'], cwd=project, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                              encoding='utf-8', errors='replace') as process:
            try:
                return create_desktop_thread(process, Path(project), provider, model)
            finally:
                # Release the writer before the single CLI task is allowed to start.
                try:
                    process.communicate(timeout=3)
                except subprocess.TimeoutExpired:
                    stop_process(process)
    except (OSError, EOFError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError):
        print('Codex 桌面会话预建不可用，将由 CLI 创建会话。可按会话 ID 查看进度。', flush=True)
        return None


def follow_cli_progress(sessions, project, thread_id, child):
    # The main watcher is blocked in launch until the CLI exits. Only follow its registered thread.
    try:
        if child is None:
            path = find_session_file(sessions, project, thread_id)
            if path is None:
                return None
            child = Session(path, project)
        elif unchanged(child):
            return child
        elif not safe_relpath(sessions, child.path):
            return None
        child.read()
        if child.complete and child.session_id == thread_id and child.cli_continuation and child.model and child.metrics_at:
            progress(child)
        return child
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        # A partial or unavailable rollout must not change the CLI's actual outcome.
        return None


def launch(binary, project, provider, model, effort=None, managed=False, show=False, recovery=None,
           resume_thread=None, already_opened=False, on_thread=None, sessions=None, prepared_thread=None,
           host_disconnected=None):
    if any(value is not None and not valid_thread_id(value) for value in (resume_thread, prepared_thread)):
        raise ValueError("invalid thread_id")
    detached = bool(managed)

    def is_pipe_closed(exc):
        return isinstance(exc, BrokenPipeError) or (isinstance(exc, OSError) and exc.errno == errno.EPIPE)

    def emit_before_launch(*args):
        try:
            print(*args, flush=True)
        except OSError as exc:
            if detached and is_pipe_closed(exc):
                raise WatcherDisconnected(launched=False) from exc
            raise

    command = [binary, "exec", "--cd", str(project), "--sandbox", "workspace-write",
               "--approvals-reviewer", "user", "-c", 'model_provider="' + provider + '"',
               "--model", model, "--json"]
    if effort:
        command.extend(["--effort", effort])
    if detached and host_disconnected is not None and host_disconnected(0):
        raise WatcherDisconnected(launched=False)
    if resume_thread:
        stdin_text = recovery or RETRY_PROMPT
        emit_before_launch("触发限流后正在重试续接，继续使用原 Codex CLI 会话。")
    else:
        emit_before_launch("已确认 Pirten 交接，正在创建新的 Codex CLI 会话。")
        if show and not prepared_thread:
            prepared_thread = prepare_desktop_thread(binary, project, provider, model)
            if detached and host_disconnected is not None and host_disconnected(0):
                raise WatcherDisconnected(launched=False)
        stdin_text = recovery or (PROMPT if prepared_thread else None)
    expected_thread = resume_thread or prepared_thread
    if expected_thread:
        command.extend(["resume", expected_thread, "-"])
    else:
        command.append("-" if stdin_text else PROMPT)
    out_fd = err_fd = None
    out_reader = err_reader = None
    stream_paths = []
    popen_kwargs = {}
    if detached:
        try:
            out_fd, err_fd, out_reader, err_reader, stream_paths = open_detached_streams()
        except OSError as exc:
            raise LaunchFailed(prepared_thread) from exc
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True
    try:
        child = subprocess.Popen(command, stdin=subprocess.PIPE if stdin_text else subprocess.DEVNULL,
                                 stdout=out_fd if detached else subprocess.PIPE,
                                 stderr=err_fd if detached else subprocess.PIPE,
                                 text=True, encoding="utf-8", errors="replace", **popen_kwargs)
    except Exception as exc:
        close_detached_streams((out_fd, err_fd), (out_reader, err_reader), stream_paths)
        if isinstance(exc, OSError):
            raise LaunchFailed(prepared_thread) from exc
        raise
    close_detached_streams((out_fd, err_fd), (), stream_paths if sys.platform != "win32" else ())
    process = None
    detached_exit = False
    stop_stderr = threading.Event()
    stderr_thread = None
    try:
        process = child.__enter__()

        def emit_live(*args):
            nonlocal detached_exit
            try:
                print(*args, flush=True)
            except OSError as exc:
                if detached and is_pipe_closed(exc):
                    if process.poll() is None:
                        detached_exit = True
                        raise WatcherDisconnected(launched=True) from exc
                    return
                raise

        use_detached_streams = detached and process.stdout is None and process.stderr is None
        stdout_stream = out_reader if use_detached_streams else process.stdout
        stderr_stream = err_reader if use_detached_streams else process.stderr
        stderr_thread, stderr_signals = drain_stderr(
            process, mirror=not managed, stream=stderr_stream, regular_file=use_detached_streams, stop=stop_stderr)
        if stdin_text:
            try:
                with process.stdin:
                    process.stdin.write(stdin_text + "\n")
            except OSError as exc:
                if not isinstance(exc, BrokenPipeError) and exc.errno not in (errno.EPIPE, errno.EINVAL):
                    raise
        completed = False
        limited = False
        saw_turn_started = False
        last_error = None
        turn_failed_error = None
        thread_id = expected_thread
        thread_started = False
        thread_mismatch = False
        opened = already_opened
        show_progress = show and not opened and not prepared_thread
        exit_deadline = None
        detach_deadline = None
        tracked = None
        next_poll = 0
        for line in cli_lines(process, stdout_stream, regular_file=use_detached_streams):
            if exit_deadline is not None and time.monotonic() >= exit_deadline:
                break
            if detached and host_disconnected is not None and process.poll() is None and host_disconnected(0):
                if thread_started:
                    detached_exit = True
                    raise WatcherDisconnected(launched=True)
                if detach_deadline is None:
                    detach_deadline = time.monotonic() + DETACH_THREAD_GRACE_SECONDS
                elif time.monotonic() >= detach_deadline:
                    detached_exit = True
                    raise WatcherDisconnected(launched=True)
            if managed and sessions and not completed and valid_thread_id(thread_id) and time.monotonic() >= next_poll:
                tracked = follow_cli_progress(sessions, project, thread_id, tracked)
                next_poll = time.monotonic() + 2
            if line is None:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            etype = event.get("type")
            if etype == "thread.started":
                started_id = event.get("thread_id")
                if thread_id and started_id != thread_id:
                    thread_mismatch = True
                    show_progress = False
                if thread_mismatch or thread_started or not valid_thread_id(started_id):
                    continue
                thread_started = True
                thread_id = started_id
                if on_thread:
                    on_thread(thread_id)
                if not resume_thread:
                    emit_live("新会话", thread_id)
                # The host can close its pipe from inside on_thread after it has
                # received the identifier. Detach immediately instead of waiting
                # for the next stdout poll, which can be delayed by a quiet CLI.
                if host_disconnected is not None and host_disconnected(0) and process.poll() is None:
                    detached_exit = True
                    raise WatcherDisconnected(launched=True)
                if detach_deadline is not None and process.poll() is None:
                    detached_exit = True
                    raise WatcherDisconnected(launched=True)
            progress_item = should_show_thread(event)
            if etype in ("turn.started", "turn.failed", "turn.completed") or progress_item:
                saw_turn_started = True
            if show_progress and thread_id and progress_item:
                show_progress = False
                # Older clients support opening during execution. A deep link on a
                # single-writer client tries to resume and fails while exec is active.
                if not sessions or not (sessions.parent / 'thread-writer-locks' / (thread_id + '.lock')).exists():
                    opened = show_thread(thread_id)
            if etype == "item.completed" and not managed:
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message":
                    print(item.get("text", ""), flush=True)
            if etype == "turn.failed":
                err = event.get("error") if isinstance(event.get("error"), dict) else event
                turn_failed_error = err
                limited = limited or limit_error(err) or limit_error(event)
            elif etype == "error":
                err = event.get("error") if isinstance(event.get("error"), dict) else event
                last_error = err
                limited = limited or limit_error(err) or limit_error(event)
            if etype == "turn.completed" and not completed:
                completed = True
                exit_deadline = time.monotonic() + CLI_EXIT_GRACE_SECONDS
        if completed and process.poll() is None:
            # Some clients close stdout before exiting, others leave it open indefinitely.
            try:
                code = process.wait(timeout=max(0, exit_deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                emit_live("Codex 已报告完成，正在结束超时未退出的 CLI。")
                stopped = stop_process(process)
                code = process.wait()
                if stopped:
                    code = 0
        else:
            code = process.wait()
        if stderr_thread is not None:
            stderr_thread.join(timeout=1)
        if thread_mismatch:
            raise LaunchUncertain("Codex 返回的会话与指定的续接会话不一致，请核对进度。")
        final_error = turn_failed_error if turn_failed_error is not None else last_error
        # A capped continuation also needs to appear before the watcher chains to the next one.
        if show and thread_id and (limited or (completed and not code)):
            show_thread(thread_id)
        if limited and not completed:
            raise SessionLimit()
        if not completed and rate_limit_error(final_error):
            raise RateLimit(thread_id, opened)
        locked_stdout = (isinstance(final_error, dict) and isinstance(final_error.get("message"), str)
                         and THREAD_LOCKED.search(final_error["message"]))
        if code and not completed and resume_thread and not saw_turn_started and (
                stderr_signals["thread_locked"] or locked_stdout):
            raise ThreadLocked(thread_id, opened)
        if code or not completed:
            raise LaunchUncertain("续跑未正常结束，请检查 Codex 输出和项目状态。为避免重复执行，已停止监听。",
                                  thread_id=thread_id, opened=opened, non_transient=non_transient_error(final_error))
    finally:
        stop_stderr.set()
        if stderr_thread is not None:
            stderr_thread.join(timeout=1)
        if detached_exit:
            if process is not None:
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
        elif process is not None:
            child.__exit__(*sys.exc_info())
        close_detached_streams((), (out_reader, err_reader), stream_paths)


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


def load_history(path, lock=None):
    # Keep the original lock inode stable and import the pre-1.4.4 digest.
    if path.is_symlink():
        raise ValueError("invalid state path")
    if not path.exists():
        if lock is None:
            return {}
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
                "starting", "failed", "uncertain", "completed", "draft", "retrying", "waiting_tools"):
            raise ValueError("invalid state entry")
    return history


def write_json_atomic(path, payload):
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as stream:
            temp = Path(stream.name)
            json.dump(payload, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def record_status(path, history, digest, status):
    updated = history.copy()
    updated.pop(digest, None)
    updated[digest] = status
    if len(updated) > 128:
        del updated[next(iter(updated))]
    write_json_atomic(path, updated)
    if status == 'starting' or history.get(digest) == 'starting':
        try:
            running_path(path).unlink(missing_ok=True)
        except OSError:
            print('无法清理续接会话标记。', flush=True)
    history.clear()
    history.update(updated)


def safe_relpath(sessions_root, path):
    if sessions_root is None or path is None:
        return None
    try:
        resolved_root = sessions_root.resolve()
        resolved_path = path.resolve()
        if path.is_symlink() or not path.is_file() or not resolved_path.is_relative_to(resolved_root):
            return None
        return resolved_path.relative_to(resolved_root).as_posix()
    except OSError:
        return None


def resolve_relpath(sessions_root, relpath):
    if sessions_root is None or not isinstance(relpath, str) or not relpath:
        return None
    if relpath.startswith("/") or "\\" in relpath or ".." in Path(relpath).parts:
        return None
    candidate = sessions_root / Path(relpath)
    try:
        resolved_root = sessions_root.resolve()
        resolved_candidate = candidate.resolve()
        if candidate.is_symlink() or not candidate.is_file() or not resolved_candidate.is_relative_to(resolved_root):
            return None
        return candidate
    except OSError:
        return None


def file_fingerprint(path):
    if path is None:
        return None
    try:
        if path.is_symlink() or not path.is_file():
            return None
        stat = path.stat()
        return [stat.st_ino, stat.st_size, stat.st_mtime_ns]
    except OSError:
        return None


def thread_snapshot(path, child):
    stat_info = file_fingerprint(path)
    if stat_info is None or child is None:
        return None
    return {
        "ino": stat_info[0],
        "size": stat_info[1],
        "turns": child.turns,
        "turn": child.turn or "",
        "calls": child.calls,
        "users": child.user_messages,
        "finished": child.finished,
        "limited": bool(child.limited),
        "rate_limited": bool(child.rate_limited),
    }


def valid_thread_snapshot(value):
    if not isinstance(value, dict):
        return False
    return (
        isinstance(value.get("ino"), int) and not isinstance(value.get("ino"), bool) and value["ino"] >= 0
        and isinstance(value.get("size"), int) and not isinstance(value.get("size"), bool) and value["size"] >= 0
        and isinstance(value.get("turns"), int) and not isinstance(value.get("turns"), bool) and value["turns"] >= 0
        and isinstance(value.get("turn"), str) and len(value["turn"]) <= 256
        and isinstance(value.get("calls"), int) and not isinstance(value.get("calls"), bool) and value["calls"] >= 0
        and isinstance(value.get("users"), int) and not isinstance(value.get("users"), bool) and value["users"] >= 0
        and valid_number(value.get("finished"))
        and isinstance(value.get("limited"), bool)
        and isinstance(value.get("rate_limited"), bool)
    )


def thread_unchanged(path, child, saved, expect_limited=False):
    current = thread_snapshot(path, child)
    if current is None or saved is None:
        return False
    if current["ino"] != saved["ino"] or current["size"] < saved["size"]:
        return False
    if (not child.complete or child.active or child.pending or child.stopped
            or child.unsafe or child.mixed or child.confirmed):
        return False
    if expect_limited:
        if not current["limited"]:
            return False
    else:
        if current["limited"]:
            return False
        if saved["rate_limited"] and not current["rate_limited"]:
            return False
    return (
        current["turns"] == saved["turns"]
        and current["turn"] == saved["turn"]
        and current["calls"] == saved["calls"]
        and current["users"] == saved["users"]
        and abs(current["finished"] - saved["finished"]) < 1e-6
    )


def find_session_file(sessions_root, project, thread_id, relpath=None):
    if relpath:
        path = resolve_relpath(sessions_root, relpath)
        if path is not None:
            return path
    if not valid_thread_id(thread_id) or sessions_root is None or not sessions_root.is_dir():
        return None
    matches = [path for path in sessions_root.glob(f"*/*/*/rollout-*-{thread_id}.jsonl")
               if safe_relpath(sessions_root, path)]
    if len(matches) == 1:
        return matches[0]
    for path in matches:
        try:
            session = Session(path, project)
            session.read()
            if session.session_id == thread_id:
                return path
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return None


def valid_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def valid_relpath_value(value):
    return (isinstance(value, str) and bool(value) and len(value) <= 512
            and not value.startswith("/") and "\\" not in value and ".." not in Path(value).parts)


def valid_abandoned_threads(abandoned):
    if not isinstance(abandoned, list) or len(abandoned) > MAX_LOCK_FALLBACKS:
        return False
    for entry in abandoned:
        if not isinstance(entry, dict):
            return False
        if not valid_thread_id(entry.get("id")):
            return False
        if entry.get("relpath") is not None and not valid_relpath_value(entry.get("relpath")):
            return False
        if not valid_thread_snapshot(entry.get("state")):
            return False
    return True


def load_retry(path):
    if path.is_symlink():
        raise ValueError("invalid retry state path")
    if not path.exists():
        return None
    if path.stat().st_size > 16384:
        raise ValueError("oversized retry state")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("invalid retry state")
    digest = data.get("digest")
    kind = data.get("kind")
    provider = data.get("provider")
    model = data.get("model")
    effort = data.get("effort")
    thread_id = data.get("thread_id")
    thread_relpath = data.get("thread_relpath")
    thread_state = data.get("thread_state")
    thread_calls = data.get("thread_calls")
    source_session_id = data.get("source_session_id")
    source_relpath = data.get("source_relpath")
    source_state = data.get("source_state")
    handoff_mtime = data.get("handoff_mtime")
    guard_since = data.get("guard_since")
    attempts = data.get("attempts")
    first_failed_at = data.get("first_failed_at")
    next_retry_at = data.get("next_retry_at")
    opened = data.get("opened")
    if not (isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest)):
        raise ValueError("invalid retry digest")
    if kind not in ("limit", "handoff") or not route(provider, model):
        raise ValueError("invalid retry route")
    if effort is not None and effort not in VALID_EFFORTS:
        raise ValueError("invalid retry effort")
    if thread_id is not None and not valid_thread_id(thread_id):
        raise ValueError("invalid retry thread_id")
    if thread_relpath is not None and not valid_relpath_value(thread_relpath):
        raise ValueError("invalid retry thread_relpath")
    if thread_state is not None and not valid_thread_snapshot(thread_state):
        raise ValueError("invalid retry thread_state")
    if not (isinstance(thread_calls, int) and not isinstance(thread_calls, bool) and thread_calls >= 0):
        raise ValueError("invalid retry thread_calls")
    if not isinstance(source_session_id, str) or len(source_session_id) > 256:
        raise ValueError("invalid retry source_session_id")
    if source_relpath is not None and not valid_relpath_value(source_relpath):
        raise ValueError("invalid retry source_relpath")
    if source_state is not None and not valid_thread_snapshot(source_state):
        raise ValueError("invalid retry source_state")
    if handoff_mtime is not None and not valid_number(handoff_mtime):
        raise ValueError("invalid retry handoff_mtime")
    iteration = data.get('reply_iteration')
    if iteration is not None and (not isinstance(iteration, str) or not re.fullmatch(r'[0-9]{1,6}', iteration)):
        raise ValueError("invalid handoff iteration")
    if not (valid_number(guard_since) and valid_number(first_failed_at) and valid_number(next_retry_at)):
        raise ValueError("invalid retry timestamps")
    if not (isinstance(attempts, int) and not isinstance(attempts, bool) and 1 <= attempts <= 1000):
        raise ValueError("invalid retry attempts")
    if not isinstance(opened, bool):
        raise ValueError("invalid retry opened flag")
    abandoned = data.get("abandoned_threads")
    if abandoned is not None:
        if not valid_abandoned_threads(abandoned):
            raise ValueError("invalid retry abandoned_threads")
    return data


def save_retry(path, data):
    if path.is_symlink():
        raise ValueError("invalid retry state path")
    write_json_atomic(path, data)


def clear_retry(path):
    if path is None:
        return
    if path.is_symlink():
        raise ValueError("invalid retry state path")
    path.unlink(missing_ok=True)


def default_retry_path(state_path):
    return state_path.with_name(state_path.stem + ".retry.json")


def inspect_child_thread(sessions, project, thread_id, relpath=None):
    if not valid_thread_id(thread_id) or sessions is None:
        return None, None, None
    thread_file = find_session_file(sessions, project, thread_id, relpath)
    if thread_file is None:
        return None, None, None
    try:
        child = Session(thread_file, project)
        child.read()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return thread_file, None, None
    return thread_file, child, file_fingerprint(thread_file)


def schedule_rate_limit_retry(path, retry_path, history, current, project, candidate, managed,
                              session, sessions, retry, kind, exc):
    digest = current[1]
    now = time.time()
    thread_id = exc.thread_id if valid_thread_id(exc.thread_id) else (retry.get("thread_id") if retry else None)
    thread_relpath = retry.get("thread_relpath") if retry else None
    thread_state = None
    prev_calls = retry["thread_calls"] if retry else 0
    thread_calls = prev_calls
    if thread_id and sessions is not None:
        thread_file, child, _ = inspect_child_thread(sessions, project, thread_id, thread_relpath)
        if thread_file is not None:
            if (child is None or not child.complete or child.active or child.pending
                    or child.stopped or child.unsafe or child.mixed):
                record_status(path, history, digest, "uncertain")
                print("交接结果待核对，请检查 Codex 会话，避免重复执行。", flush=True)
                if not managed:
                    raise SystemExit(1)
                return None
            thread_relpath = safe_relpath(sessions, thread_file)
            thread_state = thread_snapshot(thread_file, child)
            thread_calls = child.calls
    if retry and thread_calls > prev_calls:
        attempts = 1
        first_failed_at = now
    else:
        attempts = (retry["attempts"] if retry else 0) + 1
        first_failed_at = retry["first_failed_at"] if retry else now
    delay = retry_delay(attempts)
    next_retry_at = now + delay
    if now - first_failed_at >= MAX_RETRY_WINDOW or next_retry_at - first_failed_at > MAX_RETRY_WINDOW:
        record_status(path, history, digest, "uncertain")
        print("PIRTEN_RESULT 15", flush=True)
        print("持续触发 HTTP 429 限流已超过自动重试窗口，已停止自动重试，请稍后核对。", flush=True)
        if not managed:
            raise SystemExit(1)
        return None
    entry_kind = retry["kind"] if retry else (kind or ("limit" if session and session.limited else "handoff"))
    next_retry = {
        "version": 1,
        "digest": digest,
        "kind": entry_kind,
        "provider": candidate[0],
        "model": candidate[1],
        "effort": candidate[2],
        "thread_id": thread_id,
        "thread_relpath": thread_relpath,
        "thread_state": thread_state,
        "thread_calls": thread_calls,
        "source_session_id": retry["source_session_id"] if retry else (session.session_id if session else ""),
        "source_relpath": retry["source_relpath"] if retry else (
            safe_relpath(sessions, session.path) if session and sessions else None),
        "source_state": retry["source_state"] if retry else (thread_snapshot(session.path, session) if session else None),
        "handoff_mtime": retry["handoff_mtime"] if retry else (current[0] if entry_kind == "handoff" else None),
        "guard_since": retry["guard_since"] if retry else (
            session.started if (entry_kind == "limit" and session) else (
                session.finished if session else current[0])),
        "attempts": attempts,
        "first_failed_at": first_failed_at,
        "next_retry_at": next_retry_at,
        "opened": bool((retry and retry.get("opened")) or exc.opened),
    }
    abandoned = list(retry.get("abandoned_threads") or []) if retry else []
    if entry_kind == 'handoff':
        next_retry['reply_iteration'] = retry.get('reply_iteration') if retry else getattr(session, 'reply_iteration', None)
    if abandoned:
        next_retry["abandoned_threads"] = abandoned
    save_retry(retry_path, next_retry)
    record_status(path, history, digest, "retrying")
    print("PIRTEN_RESULT 14", flush=True)
    mode_note = "复用原续接会话" if thread_id else "重新创建续接会话"
    print(f"触发 HTTP 429 限流，将在 {delay} 秒后自动重试（第 {attempts} 次，{mode_note}）。", flush=True)
    return next_retry


def verify_abandoned_threads(retry, sessions, project):
    excluded = set()
    for entry in retry.get("abandoned_threads") or []:
        ab_file, ab_child, _ = inspect_child_thread(sessions, project, entry["id"], entry.get("relpath"))
        if ab_file is None:
            return ("cancel", 12, "uncertain", "原续接会话文件已移除，已取消 429 自动重试。")
        if ab_child is not None and not ab_child.complete and ab_child.offset > 0:
            return ("wait", None, None, None)
        if not thread_unchanged(ab_file, ab_child, entry["state"]):
            return ("cancel", 12, "uncertain", "检测到旧续接会话已有更新，已取消 429 自动重试。")
        excluded.add(entry["id"])
    return ("ok", excluded, None, None)


def prepare_locked_thread_fallback(retry, sessions, project, target, history, desktop, disconnected):
    if disconnected(2):
        return ("disconnected", None, None, None)
    if (retry is None or sessions is None or desktop
            or not (project / ".git").exists() or project.resolve() != project):
        return ("cancel", None, "uncertain", "原续接会话正被占用，交接结果待核对，请检查 Codex 会话，避免重复执行。")
    abandoned = list(retry.get("abandoned_threads") or [])
    if len(abandoned) >= MAX_LOCK_FALLBACKS:
        return ("cancel", None, "uncertain", "原续接会话多次被占用，交接结果待核对，请检查 Codex 会话，避免重复执行。")
    thread_id = retry.get("thread_id")
    thread_file, child, _ = inspect_child_thread(sessions, project, thread_id, retry.get("thread_relpath"))
    if thread_file is None or child is None:
        return ("cancel", None, "uncertain", "原续接会话正被占用且状态无法核对，交接结果待核对，请检查 Codex 会话，避免重复执行。")
    if not child.complete:
        if child.offset > 0:
            return ("defer", None, None, None)
        return ("cancel", None, "uncertain", "原续接会话正被占用且状态无法核对，交接结果待核对，请检查 Codex 会话，避免重复执行。")
    saved_state = retry.get("thread_state")
    if saved_state is not None:
        if not thread_unchanged(thread_file, child, saved_state):
            status = ("completed" if not child.active and not child.pending and not child.stopped
                      and not child.unsafe and not child.mixed and not child.failed
                      and not child.limited and not child.rate_limited else "uncertain")
            return ("cancel", 12, status, "检测到原续接会话已有更新，已取消 429 自动重试。")
    elif (child.active or child.pending or child.stopped or child.unsafe or child.mixed
            or child.confirmed or child.limited or not child.rate_limited):
        status = ("completed" if not child.active and not child.pending and not child.stopped
                  and not child.unsafe and not child.mixed and not child.failed
                  and not child.limited and not child.rate_limited else "uncertain")
        return ("cancel", 12, status, "原续接会话状态已变化，已取消 429 自动重试。")
    ab_action, ab_first, ab_second, ab_third = verify_abandoned_threads(retry, sessions, project)
    if ab_action == "wait":
        return ("defer", None, None, None)
    if ab_action != "ok":
        return ("cancel", ab_first or 12, ab_second or "uncertain",
                ab_third or "旧续接会话状态已变化，交接结果待核对，请检查 Codex 会话，避免重复执行。")
    now = time.time()
    scan_since = min(now - 3600, max(retry["guard_since"], now - MAX_RETRY_WINDOW - 3600))
    recent = changed_sessions(sessions, project, {}, scan_since)
    excluded = ({retry["source_session_id"], thread_id} | ab_first) - {None, ""}
    guard_since = retry["guard_since"]
    if any(s.session_id not in excluded and (
            s.started >= guard_since or s.finished >= guard_since
            or (s.active and s.observed >= guard_since)) for s in recent):
        return ("cancel", 12, "uncertain", "检测到项目已有更新会话，已取消 429 自动重试。")
    try:
        current = handoff(target)
    except (OSError, UnicodeError):
        current = None
    fallback_source = None
    if retry["kind"] == "handoff":
        if current != (retry["handoff_mtime"], retry["digest"]):
            status = "failed" if child.calls == 0 else "uncertain"
            return ("cancel", 12, status, "HANDOFF.md 已更新，已取消旧的 429 自动重试。")
        fallback_prompt = None
    elif child.calls == 0:
        source_file = resolve_relpath(sessions, retry["source_relpath"])
        if source_file is None and retry.get("source_session_id"):
            source_file = find_session_file(sessions, project, retry["source_session_id"])
        if source_file is None:
            return ("cancel", 12, "uncertain", "原会话记录已变化，已取消 429 自动重试。")
        try:
            source = Session(source_file, project)
            source.read()
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return ("cancel", 11, "uncertain", "原会话记录无法读取，已取消 429 自动重试。")
        if retry["source_state"] is not None and not thread_unchanged(
                source_file, source, retry["source_state"], expect_limited=True):
            return ("cancel", 12, "uncertain", "原会话记录已变化，已取消 429 自动重试。")
        status, fallback_prompt = source.recovery(current, history)
        if status != 9 or not fallback_prompt or (fallback_prompt == PROMPT and current != handoff(target)):
            return ("cancel", status or 11, "uncertain", "原会话不再满足自动续接条件，已取消 429 自动重试。")
        fallback_source = source
    else:
        if child.from_handoff and not child.requests and current and current[0] <= child.started:
            if history and history.get(current[1]) in ("completed", "uncertain", "starting", "retrying"):
                fallback_prompt = PROMPT
                fallback_source = child
            else:
                return ("cancel", 11, "uncertain", "原续接会话不再满足自动续接条件，已取消 429 自动重试。")
        elif child.requests and sum(map(len, child.requests)) <= 900:
            fallback_prompt = rate_limit_recovery_prompt(child.calls, child.requests)
            fallback_source = child
        else:
            return ("cancel", 11, "uncertain", "原续接会话不再满足自动续接条件，已取消 429 自动重试。")
    locked_snapshot = thread_snapshot(thread_file, child)
    if locked_snapshot is None:
        return ("cancel", None, "uncertain", "原续接会话状态无法快照，交接结果待核对，请检查 Codex 会话，避免重复执行。")
    if valid_thread_id(thread_id) and not any(entry["id"] == thread_id for entry in abandoned):
        abandoned.append({
            "id": thread_id,
            "relpath": safe_relpath(sessions, thread_file),
            "state": locked_snapshot,
        })
    fallback_retry = dict(retry)
    fallback_retry.update({
        "thread_id": None,
        "thread_relpath": None,
        "thread_state": None,
        "thread_calls": 0,
        "opened": False,
        "abandoned_threads": abandoned,
    })
    return ("fallback", fallback_prompt, fallback_retry, fallback_source)


def resume_once(path, history, current, project, binary, candidate, managed, desktop, show, disconnected,
                recovery=None, session=None, sessions=None, retry_path=None, retry=None, kind=None,
                host_disconnected=None):
    digest = current[1]
    if retry is None:
        waiting = managed and kind == 'limit' and history.get(digest) == 'waiting_tools'
        if not waiting and history.get(digest) not in (None, "failed"):
            return None
    elif history.get(digest) not in ("retrying", "starting"):
        return None
    retry_file = retry_path or default_retry_path(path)
    entry_kind = retry["kind"] if retry else (kind or ("limit" if recovery else "handoff"))
    resume_thread = retry.get("thread_id") if retry else None
    prepared_thread = None
    locked_fallback_used = False
    launch_failures = 0

    def remember_thread(thread_id):
        payload = {'digest': digest, 'thread_id': thread_id, 'kind': entry_kind}
        source_id = retry.get('source_session_id') if retry else (session.session_id if session else '')
        if isinstance(source_id, str) and source_id:
            payload['source_session_id'] = source_id
        source_rel = retry.get('source_relpath') if retry else (
            safe_relpath(sessions, session.path) if session and sessions else None)
        if source_rel:
            payload['source_relpath'] = source_rel
        source_state = retry.get('source_state') if retry else (
            thread_snapshot(session.path, session) if session else None)
        if valid_thread_snapshot(source_state):
            payload['source_state'] = source_state
        if entry_kind == 'handoff':
            handoff_mtime = retry.get('handoff_mtime') if retry else current[0]
            if valid_number(handoff_mtime):
                payload['handoff_mtime'] = handoff_mtime
            reply_iter = retry.get('reply_iteration') if retry else getattr(session, 'reply_iteration', None)
            if isinstance(reply_iter, str) and re.fullmatch(r'[0-9]{1,6}', reply_iter):
                payload['reply_iteration'] = reply_iter
        guard_since = retry.get('guard_since') if retry else (
            session.started if (entry_kind == 'limit' and session) else (
                session.finished if session else current[0]))
        if valid_number(guard_since):
            payload['guard_since'] = guard_since
        payload['opened'] = bool((retry and retry.get('opened')) or show)
        if retry:
            attempts = retry.get('attempts')
            if isinstance(attempts, int) and not isinstance(attempts, bool) and 1 <= attempts <= 1000:
                payload['attempts'] = attempts
            if valid_number(retry.get('first_failed_at')):
                payload['first_failed_at'] = retry['first_failed_at']
            thread_calls = retry.get('thread_calls')
            if isinstance(thread_calls, int) and not isinstance(thread_calls, bool) and thread_calls >= 0:
                payload['thread_calls'] = thread_calls
            abandoned = retry.get('abandoned_threads')
            if abandoned and valid_abandoned_threads(abandoned):
                payload['abandoned_threads'] = abandoned
        try:
            write_json_atomic(running_path(path), payload)
        except OSError:
            try:
                print('无法保存续接会话标记，CLI 仍在运行。', flush=True)
            except OSError:
                pass

    while True:
        if entry_kind == 'handoff' and not resume_thread:
            try:
                verified, document = read_handoff(project / 'HANDOFF.md')
            except (OSError, UnicodeError):
                verified = None
            if verified != current:
                if retry:
                    clear_retry(retry_file)
                    record_status(path, history, digest, 'uncertain')
                return None
            reply_iteration = retry.get('reply_iteration') if retry else getattr(session, 'reply_iteration', None)
            prompt = handoff_prompt(document, reply_iteration)
            recovery = prompt if prompt != PROMPT else None
        if managed and host_disconnected is not None and host_disconnected(0):
            return retry
        prev_status = history.get(digest)
        saved_retry = dict(retry) if retry is not None else None
        if retry_file.exists():
            clear_retry(retry_file)
        record_status(path, history, digest, "starting")
        try:
            if desktop:
                open_desktop(project, candidate[1], recovery or PROMPT)
            elif resume_thread:
                launch(binary, project, *candidate, managed=managed, show=show,
                       recovery=RETRY_PROMPT, resume_thread=resume_thread, already_opened=retry["opened"],
                       on_thread=remember_thread, sessions=sessions, host_disconnected=host_disconnected)
            else:
                launch(binary, project, *candidate, managed=managed, show=show, recovery=recovery,
                       on_thread=remember_thread, sessions=sessions, prepared_thread=prepared_thread,
                       host_disconnected=host_disconnected)
        except WatcherDisconnected as exc:
            if not exc.launched:
                if saved_retry is not None:
                    save_retry(retry_file, saved_retry)
                    record_status(path, history, digest, "retrying")
                    return saved_retry
                if prev_status is None:
                    updated = history.copy()
                    updated.pop(digest, None)
                    write_json_atomic(path, updated)
                    history.clear()
                    history.update(updated)
                else:
                    record_status(path, history, digest, prev_status)
                return None
            return None
        except SessionLimit:
            record_status(path, history, digest, "completed")
            print("续接会话到限，正在自动核对下一次交接。", flush=True)
            return None
        except RateLimit as exc:
            return schedule_rate_limit_retry(path, retry_file, history, current, project, candidate, managed,
                                             session, sessions, retry, entry_kind, exc)
        except ThreadLocked:
            if locked_fallback_used or not resume_thread or retry is None:
                record_status(path, history, digest, "uncertain")
                print("原续接会话正被占用，交接结果待核对，请检查 Codex 会话，避免重复执行。", flush=True)
                if not managed:
                    raise SystemExit(1)
                return None
            action, first, second, third = prepare_locked_thread_fallback(
                retry, sessions, project, project / "HANDOFF.md", history, desktop, disconnected)
            if action in ("disconnected", "defer"):
                save_retry(retry_file, retry)
                record_status(path, history, digest, "retrying")
                return retry
            if action != "fallback":
                record_status(path, history, digest, second or "uncertain")
                if first:
                    print("PIRTEN_RESULT", first, flush=True)
                print(third or "原续接会话正被占用，交接结果待核对，请检查 Codex 会话，避免重复执行。", flush=True)
                if not managed:
                    raise SystemExit(1)
                return None
            locked_fallback_used = True
            retry = second
            resume_thread = None
            recovery = first
            if third is not None:
                session = third
            print("原续接会话正被桌面端占用，正在新建 Codex 会话继续重试。", flush=True)
            continue
        except LaunchFailed as exc:
            launch_failures += 1
            record_status(path, history, digest, "failed")
            if launch_failures >= 2:
                print("Codex 启动失败，请检查安装和权限后手动续接。", flush=True)
                if not managed:
                    raise SystemExit(1)
                return None
            print("Codex 进程未启动，2 秒后重试一次。", flush=True)
            if disconnected(2):
                return None
            if resume_thread:
                if retry and retry.get("thread_state") is not None and sessions is not None:
                    thread_file, child, _ = inspect_child_thread(
                        sessions, project, resume_thread, retry.get("thread_relpath"))
                    if thread_file is None or not thread_unchanged(thread_file, child, retry["thread_state"]):
                        return None
            else:
                if session is not None and not unchanged(session):
                    return None
                if entry_kind == "handoff" and handoff(project / "HANDOFF.md") != current:
                    return None
                # A failed exec spawn may have left a named, visible desktop thread.
                # Reuse it only while it is still empty and owned by this handoff.
                prepared_thread = exc.prepared_thread
                if prepared_thread:
                    _, child, _ = inspect_child_thread(sessions, project, prepared_thread)
                    if (not child or not child.complete or child.session_id != prepared_thread or child.turns
                            or not child.cli_continuation or child.provider != candidate[0] or not unchanged(child)):
                        record_status(path, history, digest, 'uncertain')
                        print('桌面会话状态待核对，请检查 Codex 会话，避免重复执行。', flush=True)
                        return None
            continue
        except LaunchUncertain as exc:
            if not exc.non_transient and exc.thread_id and sessions is not None:
                _, child, _ = inspect_child_thread(sessions, project, exc.thread_id,
                                                   retry.get("thread_relpath") if retry else None)
                saved_state = retry.get("thread_state") if retry else None
                advanced = (saved_state is None or (
                    child is not None and (child.turns > saved_state["turns"]
                                           or child.finished > saved_state["finished"])))
                if advanced and child is not None and child.complete and child.rate_limited:
                    return schedule_rate_limit_retry(path, retry_file, history, current, project, candidate, managed,
                                                     session, sessions, retry, entry_kind,
                                                     RateLimit(exc.thread_id, exc.opened))
            record_status(path, history, digest, "uncertain")
            print("交接结果待核对，请检查 Codex 会话，避免重复执行。", flush=True)
            if not managed:
                raise SystemExit(1)
            return None
        except (SystemExit, OSError, subprocess.SubprocessError):
            record_status(path, history, digest, "uncertain")
            print("交接结果待核对，请检查 Codex 会话，避免重复执行。", flush=True)
            if not managed:
                raise SystemExit(1)
            return None
        record_status(path, history, digest, "draft" if desktop else "completed")
        if managed and not desktop:
            print("续跑结束，继续等待新交接。", flush=True)
        return None


def check_pending_retry(retry, now, recent, sessions, project, target, current, history, desktop):
    if not (project / ".git").exists() or project.resolve() != project:
        return ("cancel", 11, "uncertain", "项目目录状态变化，已取消 429 自动重试。")
    if desktop:
        return ("cancel", 13, "uncertain", "已切换为草稿模式，已取消 429 自动重试。")
    if now - retry["first_failed_at"] >= MAX_RETRY_WINDOW:
        return ("cancel", 15, "uncertain", "持续触发 HTTP 429 限流已超过自动重试窗口，已停止自动重试，请稍后核对。")
    ab_action, ab_first, ab_second, ab_third = verify_abandoned_threads(retry, sessions, project)
    if ab_action != "ok":
        return (ab_action, ab_first, ab_second, ab_third)
    excluded = ({retry["source_session_id"], retry["thread_id"]} | ab_first) - {None, ""}
    guard_since = retry["guard_since"]
    if retry["kind"] == "handoff" and retry["thread_calls"] == 0:
        if current != (retry["handoff_mtime"], retry["digest"]):
            return ("cancel", 12, "failed", "HANDOFF.md 已更新，已取消旧的 429 自动重试。")
    thread_id = retry["thread_id"]
    thread_file = None
    thread_child = None
    if thread_id:
        thread_file, thread_child, _ = inspect_child_thread(sessions, project, thread_id, retry["thread_relpath"])
        if retry["thread_state"] is not None:
            if thread_file is None:
                return ("cancel", 12, "uncertain", "原续接会话文件已移除，已取消 429 自动重试。")
            if thread_child is not None and not thread_child.complete and thread_child.offset > 0:
                return ("wait", None, None, None)
            if not thread_unchanged(thread_file, thread_child, retry["thread_state"]):
                return ("cancel", 12, "completed", "检测到原续接会话已有更新，已取消 429 自动重试。")
        elif thread_file is not None:
            if thread_child is not None and not thread_child.complete:
                return ("wait", None, None, None)
            if (thread_child is None or thread_child.active or thread_child.pending or thread_child.stopped
                    or thread_child.unsafe or thread_child.mixed or thread_child.confirmed
                    or thread_child.limited or not thread_child.rate_limited):
                status = ("completed" if thread_child is not None and not thread_child.active and not thread_child.pending
                          and not thread_child.stopped and not thread_child.unsafe and not thread_child.mixed
                          and not thread_child.failed and not thread_child.limited else "uncertain")
                return ("cancel", 12, status, "原续接会话状态已变化，已取消 429 自动重试。")
        # A retry can be restarted after the host goes down. Older attempts in
        # the same continuation chain remain in the rollout directory and have
        # timestamps inside guard_since. Treat them as already-accounted-for
        # failures instead of mistaking them for a new user session. The match
        # uses the sanitized continuation prompt or handoff iteration, so an
        # unrelated Pirten session still cancels the retry as before.
        if thread_child is not None:
            for prior in recent:
                if (prior is thread_child or prior.session_id in excluded or not prior.complete
                        or not prior.rate_limited or prior.finished > thread_child.finished):
                    continue
                same_limit_chain = (thread_child.inherited and prior.inherited
                                    and isinstance(thread_child.inherited_prompt, str)
                                    and thread_child.inherited_prompt == prior.inherited_prompt)
                same_handoff_chain = (thread_child.from_handoff and prior.from_handoff
                                      and thread_child.reply_iteration == prior.reply_iteration)
                if same_limit_chain or same_handoff_chain:
                    excluded.add(prior.session_id)
    if any(s.session_id not in excluded and (
            s.started >= guard_since or s.finished >= guard_since
            or (s.active and s.observed >= guard_since)) for s in recent):
        return ("cancel", 12, "uncertain", "检测到项目已有更新会话，已取消 429 自动重试。")
    if now < retry["next_retry_at"]:
        return ("wait", None, None, None)
    if thread_id:
        if thread_file is not None:
            if (thread_child is None or not thread_child.complete or thread_child.active or thread_child.pending
                    or thread_child.stopped or thread_child.unsafe or thread_child.mixed or thread_child.confirmed
                    or thread_child.limited or not thread_child.rate_limited):
                return ("cancel", 12, "uncertain", "原续接会话状态已变化，已取消 429 自动重试。")
        return ("ready", RETRY_PROMPT, None, None)
    if retry["kind"] == "handoff":
        if current != (retry["handoff_mtime"], retry["digest"]):
            return ("cancel", 12, "failed", "HANDOFF.md 已更新，已取消旧的 429 自动重试。")
        return ("ready", None, None, None)
    source_file = resolve_relpath(sessions, retry["source_relpath"])
    if source_file is None:
        return ("cancel", 12, "uncertain", "原会话记录已变化，已取消 429 自动重试。")
    try:
        source = Session(source_file, project)
        source.read()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ("cancel", 11, "uncertain", "原会话记录无法读取，已取消 429 自动重试。")
    if retry["source_state"] is not None and not thread_unchanged(source_file, source, retry["source_state"], expect_limited=True):
        return ("cancel", 12, "uncertain", "原会话记录已变化，已取消 429 自动重试。")
    status, prompt = source.recovery(current, history)
    if not prompt or (prompt == PROMPT and current != handoff(target)):
        return ("cancel", status or 11, "uncertain", "原会话不再满足自动续接条件，已取消 429 自动重试。")
    return ("ready", prompt, source, None)


def recover_legacy_rate_limit_retry(state_path, retry_path, history, sessions, project, target, now):
    if (sessions is None or not sessions.is_dir() or not (project / ".git").exists()
            or project.resolve() != project or not any(status == "uncertain" for status in history.values())):
        return None
    try:
        current = handoff(target)
    except (OSError, UnicodeError):
        current = None
    recent = changed_sessions(sessions, project, {}, now - MAX_RETRY_WINDOW - 3600)
    matches = []
    for child in recent:
        if (not child.complete or child.active or child.pending or not child.rate_limited
                or child.limited or child.confirmed or child.stopped or child.unsafe or child.mixed):
            continue
        if (not child.cli_continuation or not (child.inherited or child.from_handoff)
                or child.calls != 0 or child.turns != 1 or child.user_messages != 1):
            continue
        if not valid_thread_id(child.session_id) or not child.model or not route(child.provider, child.model):
            continue
        if child.finished <= 0 or now - child.finished >= MAX_RETRY_WINDOW:
            continue
        if child.inherited:
            for source in recent:
                if source is child or not source.complete or not source.limited or source.active or source.pending:
                    continue
                digest = recovery_id(source)
                if history.get(digest) != "uncertain" or source.finished > child.started:
                    continue
                status, expected = source.recovery(current, history)
                if status != 9 or not expected or expected != child.inherited_prompt:
                    continue
                if any(other is not source and other is not child and (
                        other.started >= source.started or other.finished >= source.started
                        or (other.active and other.observed >= source.started)) for other in recent):
                    continue
                matches.append((digest, "limit", source, child, source.started, None))
        elif child.from_handoff:
            if current and history.get(current[1]) == "uncertain" and current[0] <= child.started:
                sources = [s for s in recent if s is not child and s.candidate(current[0]) is not None
                           and s.finished <= child.started]
                if len(sources) == 1:
                    source = sources[0]
                    if not any(other is not source and other is not child and (
                            other.started >= source.finished or other.finished >= source.finished
                            or (other.active and other.observed >= source.finished)) for other in recent):
                        matches.append((current[1], "handoff", source, child, source.finished, current[0]))
            for source in recent:
                if source is child or not source.complete or not source.limited or source.active or source.pending:
                    continue
                digest = recovery_id(source)
                if history.get(digest) != "uncertain" or source.finished > child.started:
                    continue
                if source.recovery(current, history) != (9, PROMPT):
                    continue
                if any(other is not source and other is not child and (
                        other.started >= source.started or other.finished >= source.started
                        or (other.active and other.observed >= source.started)) for other in recent):
                    continue
                matches.append((digest, "limit", source, child, source.started, None))
    if len(matches) != 1:
        return None
    digest, kind, source, child, guard_since, handoff_mtime = matches[0]
    delay = retry_delay(1)
    next_retry_at = now + delay
    if next_retry_at - child.finished > MAX_RETRY_WINDOW:
        return None
    recovered = {
        "version": 1,
        "digest": digest,
        "kind": kind,
        "provider": child.provider,
        "model": child.model,
        "effort": child.effort,
        "thread_id": child.session_id,
        "thread_relpath": safe_relpath(sessions, child.path),
        "thread_state": thread_snapshot(child.path, child),
        "thread_calls": 0,
        "source_session_id": source.session_id,
        "source_relpath": safe_relpath(sessions, source.path),
        "source_state": thread_snapshot(source.path, source),
        "handoff_mtime": handoff_mtime,
        "guard_since": guard_since,
        "attempts": 1,
        "first_failed_at": child.finished,
        "next_retry_at": next_retry_at,
        "opened": True,
    }
    if kind == 'handoff':
        recovered['reply_iteration'] = source.reply_iteration
    save_retry(retry_path, recovered)
    record_status(state_path, history, digest, "retrying")
    return recovered


def recover_legacy_limit_continuation(state_path, history, sessions, project, target, now):
    """Requeue a managed limit continuation stranded by the old request-count gate.

    Older listeners marked a managed inherited continuation as ``uncertain``
    when its final internal task had no fresh user message. Such a session is
    safe to retry only when it is complete, unchanged, has no pending tool, and
    is the newest continuation in the project. Ambiguous or manually updated
    histories remain uncertain and require inspection.
    """
    if (sessions is None or not sessions.is_dir() or not (project / ".git").exists()
            or project.resolve() != project or not any(status == "uncertain" for status in history.values())):
        return None
    try:
        current = handoff(target)
    except (OSError, UnicodeError):
        current = None
    recent = changed_sessions(sessions, project, {}, now - MAX_RETRY_WINDOW - 3600)
    matches = []
    for child in recent:
        digest = recovery_id(child)
        if (history.get(digest) != "uncertain" or not child.desktop_continuation
                or not child.inherited or not child.complete or child.active or child.pending
                or not child.limited or child.rate_limited or child.calls <= 0
                or child.stopped or child.unsafe or child.mixed or child.confirmed
                or child.finished <= 0 or now - child.finished >= MAX_RETRY_WINDOW):
            continue
        status, prompt = child.recovery(current, history)
        if status != 9 or not prompt:
            continue
        if any(other is not child and (
                other.started >= child.finished or other.finished >= child.finished
                or (other.active and other.observed >= child.finished)) for other in recent):
            continue
        matches.append(child)
    return matches[0] if len(matches) == 1 else None


def reconcile_rate_limit(state_path, retry_path, history, project, sessions, target, child, managed, show):
    pending = [digest for digest, status in history.items() if status == 'starting']
    if len(pending) != 1:
        return None
    digest = pending[0]
    if child.finished <= 0 or time.time() - child.finished >= MAX_RETRY_WINDOW:
        record_status(state_path, history, digest, 'uncertain')
        print('PIRTEN_RESULT 15', flush=True)
        print('持续触发 HTTP 429 限流已超过自动重试窗口，已停止自动重试，请稍后核对。', flush=True)
        if not managed:
            raise SystemExit(1)
        return None
    saved = read_running_meta(state_path, digest) or {}
    kind = saved.get('kind') if saved.get('kind') in ('limit', 'handoff') else (
        'handoff' if child.from_handoff else 'limit')
    try:
        current_handoff = handoff(target)
    except (OSError, UnicodeError):
        current_handoff = None
    handoff_mtime = saved.get('handoff_mtime') if valid_number(saved.get('handoff_mtime')) else None
    if kind == 'handoff':
        if handoff_mtime is None and current_handoff and current_handoff[1] == digest:
            handoff_mtime = current_handoff[0]
        if child.calls == 0 and (handoff_mtime is None or current_handoff != (handoff_mtime, digest)):
            record_status(state_path, history, digest, 'failed' if current_handoff is not None else 'uncertain')
            print('PIRTEN_RESULT 12', flush=True)
            print('HANDOFF.md 已更新，已取消旧的 429 自动重试。', flush=True)
            return None
    guard_since = saved.get('guard_since') if valid_number(saved.get('guard_since')) else child.started
    source_session_id = saved.get('source_session_id') if isinstance(saved.get('source_session_id'), str) else ''
    source_relpath = saved.get('source_relpath') if valid_relpath_value(saved.get('source_relpath')) else None
    source_state = saved.get('source_state') if valid_thread_snapshot(saved.get('source_state')) else None
    if source_state is None and source_relpath:
        source_file = resolve_relpath(sessions, source_relpath)
        if source_file is not None:
            try:
                source = Session(source_file, project)
                source.read()
                if source.complete:
                    source_state = thread_snapshot(source_file, source)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                source_state = None
    prev_attempts = saved.get('attempts')
    attempts = prev_attempts if isinstance(prev_attempts, int) and not isinstance(prev_attempts, bool) and 1 <= prev_attempts <= 1000 else 0
    first_failed_at = saved.get('first_failed_at') if valid_number(saved.get('first_failed_at')) else child.finished
    prev_calls = saved.get('thread_calls')
    thread_calls = prev_calls if isinstance(prev_calls, int) and not isinstance(prev_calls, bool) and prev_calls >= 0 else child.calls
    opened = bool(saved.get('opened') or show)
    retry_seed = {
        'kind': kind, 'thread_id': child.session_id, 'thread_relpath': safe_relpath(sessions, child.path),
        'thread_calls': thread_calls, 'source_session_id': source_session_id,
        'source_relpath': source_relpath, 'source_state': source_state,
        'handoff_mtime': handoff_mtime if kind == 'handoff' else None, 'guard_since': guard_since,
        'attempts': attempts, 'first_failed_at': first_failed_at, 'opened': opened,
    }
    if valid_abandoned_threads(saved.get('abandoned_threads')):
        retry_seed['abandoned_threads'] = saved['abandoned_threads']
    if kind == 'handoff' and isinstance(saved.get('reply_iteration'), str) and re.fullmatch(r'[0-9]{1,6}', saved['reply_iteration']):
        retry_seed['reply_iteration'] = saved['reply_iteration']
    return schedule_rate_limit_retry(
        state_path, retry_path, history, (handoff_mtime or guard_since, digest), project,
        (child.provider, child.model, child.effort), managed, None, sessions, retry_seed, kind,
        RateLimit(child.session_id, opened=opened))


def project_status(project, home):
    """Read-only diagnosis for one project. Never print content, paths or identifiers."""
    try:
        trusted = trusted_projects(home)
    except (OSError, ValueError, ImportError):
        print('无法读取 Codex 项目信任配置，请检查 config.toml 和 Python 的 TOML 支持。')
        return 1
    if project not in trusted:
        print('未匹配到受信任的 Git 根目录，无法自动续接。请核对项目位置和 Codex 信任设置。')
        return 1
    now = time.time()
    since = now - MAX_RETRY_WINDOW
    state = home / 'magpie-turn-guard' / (project_key(project) + '.json')
    try:
        history = load_history(state)
    except (OSError, ValueError):
        print('项目已受信任，但无法读取交接记录。请核对记录和已有会话，避免重复执行。')
        return 1
    eligible = project in discover_projects(home, {project}, {}, now)
    print('已匹配受信任的 Git 根目录。' + ('符合监听条件。' if eligible else '当前未匹配近期活动或待恢复记录。'))
    recent = changed_sessions(home / 'sessions', project, {}, since)
    routed = [s for s in recent if s.model and s.complete and not s.mixed]
    stamp = lambda t: datetime.fromtimestamp(t).strftime('%Y-%m-%d %H:%M:%S')
    limited = max((s for s in routed if s.limited and s.finished >= since),
                  key=lambda s: s.finished, default=None)
    if limited:
        labels = {'starting': '已登记启动', 'completed': '已处理该次到限，请查看后续会话',
                  'failed': '启动失败', 'draft': '已打开草稿', 'uncertain': '结果待核对',
                  'retrying': '等待限流重试', 'waiting_tools': '等待工具返回'}
        result = labels.get(history.get(recovery_id(limited)), '未找到该次到限的续接记录')
        print(f'最近一次到限 {stamp(limited.finished)}，{result}。')
    else:
        print('近 26 小时未匹配到 Pirten 到限终止事件。')
    latest = max((s for s in routed if max(s.started, s.finished, s.last_activity) >= since),
                 key=lambda s: max(s.started, s.finished, s.last_activity), default=None)
    if latest:
        status = ('仍在运行' if latest.active else '已到限' if latest.limited else
                  '已完成' if latest.succeeded else '限流' if latest.rate_limited else '结果待核对')
        label = '桌面续接会话' if latest.desktop_continuation else 'Pirten 会话'
        print(f'最近的{label} {stamp(max(latest.started, latest.finished, latest.last_activity))}，'
              f'最后一轮{status}，待返回工具 {len(latest.pending)} 个。')
    return 0


def watch(project, home, binary, managed=False, desktop=False, show=False, watch_since_ms=None):
    wait = watch_stdin() if managed else time.sleep

    def disconnected(timeout):
        if wait(timeout):
            return True
        if not managed:
            return False
        # Trust may change between discovery and the next CLI launch, including during a retry.
        try:
            return project not in trusted_projects(home)
        except (OSError, ValueError, ImportError):
            return True

    if managed and (project == project.parent or not (project / '.git').exists()):
        print('请选择已信任的 Git 项目根目录')
        raise SystemExit(1)
    sessions = home / "sessions"
    if not managed and not sessions.is_dir():
        raise SystemExit("找不到本地 Codex 会话目录。")
    state = home / "magpie-turn-guard"
    state.mkdir(mode=0o700, exist_ok=True)
    key = project_key(project)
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
        retry_path = state / (key + ".retry.json")
        try:
            history = load_history(state_path, lock)
            pending_retry = load_retry(retry_path)
        except (ValueError, OSError):
            print("交接记录损坏或无法读取，请人工核对后恢复记录。", flush=True)
            raise SystemExit(1)
        if pending_retry is not None:
            pending_digest = pending_retry["digest"]
            if history.get(pending_digest) == "starting":
                record_status(state_path, history, pending_digest, "retrying")
            elif history.get(pending_digest) != "retrying":
                clear_retry(retry_path)
                pending_retry = None
        for digest_key, status_val in list(history.items()):
            if status_val == "retrying" and (pending_retry is None or pending_retry["digest"] != digest_key):
                record_status(state_path, history, digest_key, "uncertain")
        if managed:
            if disconnected(0):
                return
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
        target = project / 'HANDOFF.md'
        since = time.time()
        if managed and watch_since_ms is not None:
            # The host keeps the start of the outage across failed restarts.
            since = min(since, max(since - MAX_RETRY_WINDOW, watch_since_ms / 1000))
            previous = None
        else:
            try:
                previous = handoff(target)
            except (OSError, UnicodeError):
                previous = None
        cache = {}
        recovered_id = None
        had_starting = 'starting' in history.values()
        bootstrap = []
        reconciled_retry = False
        if had_starting:
            bootstrap = changed_sessions(sessions, project, cache, since - MAX_RETRY_WINDOW)
            recovered = reconcile_starting(state_path, history, bootstrap, since, show,
                                           allow_rate_limit=not desktop and sessions.is_dir())
            if recovered and recovered.rate_limited:
                pending_retry = reconcile_rate_limit(
                    state_path, retry_path, history, project, sessions, target, recovered, managed, show)
                reconciled_retry = pending_retry is not None
                recovered_id = None
            elif recovered:
                recovered_id = recovered.session_id
        if pending_retry is None and not desktop and sessions.is_dir():
            pending_retry = recover_legacy_rate_limit_retry(
                state_path, retry_path, history, sessions, project, target, since)
        if pending_retry is None and not desktop and sessions.is_dir():
            stranded_limit = recover_legacy_limit_continuation(
                state_path, history, sessions, project, target, since)
            if stranded_limit is not None:
                # Remove only the matched uncertain digest. The normal limit
                # path will write ``starting`` immediately before launching,
                # while unrelated uncertain results remain available for review.
                stranded_digest = recovery_id(stranded_limit)
                updated = history.copy()
                updated.pop(stranded_digest, None)
                write_json_atomic(state_path, updated)
                history.clear()
                history.update(updated)
                recovered_id = stranded_limit.session_id
                print('PIRTEN_RESULT 9', flush=True)
        latest_status = next(reversed(history.values()), None)
        if not had_starting and latest_status == 'uncertain':
            print("存在结果待核对的交接，请在 Codex 检查历史会话。", flush=True)
        if latest_status == 'waiting_tools':
            print('PIRTEN_RESULT 10', flush=True)
        reported = None
        print('已开始监听 Pirten 交接。' if managed else '等待本项目下一次 Pirten 交接，Ctrl+C 取消。', flush=True)
        announced_running = False
        if managed and 'starting' in history.values():
            pending_digests = [digest for digest, status in history.items() if status == 'starting']
            active_child = (starting_thread(state_path, pending_digests[0], bootstrap, state_path.stat().st_mtime)
                            if len(pending_digests) == 1 else None)
            if active_child and active_child.active:
                print('检测到上次续接会话仍在运行，正在继续跟踪进度。', flush=True)
                announced_running = True
        if pending_retry is not None:
            if desktop:
                clear_retry(retry_path)
                record_status(state_path, history, pending_retry["digest"], "uncertain")
                pending_retry = None
                print("PIRTEN_RESULT 13", flush=True)
                print("已切换为草稿模式，已取消 429 自动重试。", flush=True)
            elif not reconciled_retry:
                wait_left = max(0, int(pending_retry["next_retry_at"] - time.time()))
                print("PIRTEN_RESULT 14", flush=True)
                print(f"恢复待重试的 Pirten 交接任务，将在 {wait_left} 秒后继续重试（第 {pending_retry['attempts']} 次）。",
                      flush=True)
        # Discovery retires revoked projects. Validate trust again immediately before taking action.
        while not wait(2):
            now = time.time()
            scan_since = min(since, now - 3600) if reported is None else now - 3600
            # Only a pre-launch tool hold can be retried. An uncertain CLI outcome is never a hold.
            waiting = None
            if managed and next(reversed(history.values()), None) == 'waiting_tools':
                digest = next(reversed(history))
                if now - state_path.stat().st_mtime >= MAX_RETRY_WINDOW:
                    record_status(state_path, history, digest, 'uncertain')
                    print('到限后等待工具返回已超时，结果待核对。', flush=True)
                else:
                    waiting = digest
                    scan_since = min(scan_since, now - MAX_RETRY_WINDOW)
            if recovered_id or 'starting' in history.values():
                scan_since = min(scan_since, since - MAX_RETRY_WINDOW)
            if pending_retry is not None:
                scan_since = min(scan_since, max(pending_retry["guard_since"], now - MAX_RETRY_WINDOW - 3600))
            # Old errors are eligible only through an explicitly tracked recovery.
            recent = changed_sessions(sessions, project, cache, scan_since)
            if 'starting' in history.values():
                child = reconcile_starting(state_path, history, recent, now, show,
                                           allow_rate_limit=not desktop and sessions.is_dir())
                if child and child.rate_limited:
                    pending_retry = reconcile_rate_limit(
                        state_path, retry_path, history, project, sessions, target, child, managed, show)
                    recovered_id = None
                elif child:
                    recovered_id = child.session_id
                elif managed and not announced_running and 'starting' in history.values():
                    pending_digests = [digest for digest, status in history.items() if status == 'starting']
                    active_child = (starting_thread(state_path, pending_digests[0], recent, state_path.stat().st_mtime)
                                    if len(pending_digests) == 1 else None)
                    if active_child and active_child.active:
                        print('检测到上次续接会话仍在运行，正在继续跟踪进度。', flush=True)
                        announced_running = True
            relevant = [s for s in recent if s.complete and s.model and s.metrics_at]
            if relevant:
                latest = max(relevant, key=lambda s: s.metrics_at)
                snapshot = (latest.metrics_at, latest.assistant_turns, latest.calls, len(latest.pending))
                if snapshot != reported:
                    progress(latest)
                    reported = snapshot
            try:
                current = handoff(target)
            except (OSError, UnicodeError):
                current = None
            if pending_retry is not None:
                action, first, second, third = check_pending_retry(
                    pending_retry, now, recent, sessions, project, target, current, history, desktop)
                if action == "cancel":
                    clear_retry(retry_path)
                    record_status(state_path, history, pending_retry["digest"], second)
                    pending_retry = None
                    print("PIRTEN_RESULT", first, flush=True)
                    print(third, flush=True)
                    if not managed:
                        raise SystemExit(third)
                    continue
                if action == "wait":
                    continue
                if disconnected(0):
                    continue
                retry_candidate = (pending_retry["provider"], pending_retry["model"], pending_retry["effort"])
                retry_stamp = pending_retry["handoff_mtime"] if pending_retry["handoff_mtime"] is not None else pending_retry["guard_since"]
                pending_retry = resume_once(
                    state_path, history, (retry_stamp, pending_retry["digest"]), project, binary, retry_candidate,
                    managed, desktop, show, disconnected, recovery=first, session=second,
                    sessions=sessions, retry_path=retry_path, retry=pending_retry, kind=pending_retry["kind"],
                    host_disconnected=wait if managed else None)
                if managed and wait(0):
                    return
                if not managed and pending_retry is None:
                    return
                continue
            fresh = current and current[0] >= since and (not previous or previous[1] != current[1])
            candidates = [s for s in recent if current and current[1] not in history
                          and (fresh or (recovered_id and s.session_id == recovered_id)) and s.candidate(current[0])]
            limits = []
            for session in recent:
                if not session.complete or not session.limited:
                    continue
                digest = recovery_id(session)
                if digest == waiting:
                    if now - session.finished >= MAX_RETRY_WINDOW:
                        record_status(state_path, history, digest, 'uncertain')
                        print('到限后等待工具返回已超时，结果待核对。', flush=True)
                    elif not session.pending:
                        limits.append(session)
                elif digest not in history and (session.finished >= since or (recovered_id and session.session_id == recovered_id)):
                    limits.append(session)
            if recovered_id and not any(s.session_id == recovered_id for s in candidates) and not any(
                    s.session_id == recovered_id for s in limits):
                recovered_id = None
            if not candidates and not limits:
                if fresh and time.time() - current[0] > 300:
                    previous = current
                    print('未匹配到有效的 Pirten 完成事件，继续等待下一份交接。', flush=True)
                continue
            if len(candidates) + len(limits) > 1:
                recovered_id = None
                print('PIRTEN_RESULT 12', flush=True)
                for session in limits:
                    record_status(state_path, history, recovery_id(session), 'uncertain')
                if fresh:
                    previous = current
                continue
            if candidates:
                session = candidates[0]
                if any(s is not session and (s.started >= session.finished or s.finished >= session.finished
                       or (s.active and s.observed >= session.finished)) for s in recent):
                    recovered_id = None
                    previous = current
                    print('PIRTEN_RESULT 12', flush=True)
                    continue
                if not unchanged(session) or disconnected(0):
                    continue
                recovered_id = None
                previous = current
                pending_retry = resume_once(
                    state_path, history, current, project, binary, session.candidate(current[0]),
                    managed, desktop, show, disconnected, session=session,
                    sessions=sessions, retry_path=retry_path, kind="handoff",
                    host_disconnected=wait if managed else None)
                if managed and wait(0):
                    return
            else:
                session = limits[0]
                # Wait for late tool results, an abort, or a manual follow-up before claiming the turn.
                if now - max(session.finished, session.last_activity) < 5:
                    continue
                digest = recovery_id(session)
                status, prompt = session.recovery(current, history)
                if any(s is not session and (s.started >= session.started or s.finished >= session.started
                       or (s.active and s.observed >= session.started)) for s in recent):
                    status, prompt = 12, None
                if desktop:
                    status, prompt = 13, None
                if not (project / '.git').exists() or project.resolve() != project:
                    status, prompt = 11, None
                if not prompt:
                    recovered_id = None
                    status_name = 'waiting_tools' if managed and status == 10 else 'uncertain'
                    record_status(state_path, history, digest, status_name)
                    print('PIRTEN_RESULT', status, flush=True)
                    if not managed:
                        raise SystemExit('达到会话上限，请核对原任务与项目后手动续接。')
                    continue
                if prompt == PROMPT and handoff(target) != current:
                    continue
                if disconnected(0) or not unchanged(session):
                    continue
                recovered_id = None
                print('PIRTEN_RESULT 9', flush=True)
                candidate = (session.provider, session.model, session.effort)
                pending_retry = resume_once(
                    state_path, history, (session.finished, digest), project, binary, candidate,
                    managed, desktop, show, disconnected, prompt, session,
                    sessions=sessions, retry_path=retry_path, kind="limit",
                    host_disconnected=wait if managed else None)
                if managed and wait(0):
                    return
            if not managed and pending_retry is None:
                return


if __name__ == "__main__":
    use_utf8_stdio()
    parser = argparse.ArgumentParser(description="一次性监听 Pirten 交接并新建 Codex CLI 会话")
    parser.add_argument("project", nargs="?", default=".")
    parser.add_argument("--prompt-project", action="store_true")
    parser.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--discover", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--watch-since-ms", type=int, help=argparse.SUPPRESS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--trust-recovery", choices=['on', 'off', 'status'],
                      help="登记当前已信任的项目以静默恢复缺失记录、关闭或查看状态")
    mode.add_argument("--status", action="store_true", help="只读检查本项目信任、监听条件及近期到限和续接记录")
    mode.add_argument("--desktop", action="store_true", help="在 macOS 打开 Codex 新对话草稿，确认后发送")
    mode.add_argument("--show-thread", action="store_true", help="自动续跑并在 macOS 打开同一会话")
    args = parser.parse_args()
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    if args.trust_recovery:
        try:
            TrustRecovery(home).configure(args.trust_recovery)
        except (OSError, ValueError, ImportError, RuntimeError):
            sys.exit('无法配置项目信任恢复，请核对 Codex 目录权限、信任记录和配置文件。')
        sys.exit(0)
    if args.discover:
        discover(home, args.watch_since_ms or int(time.time() * 1000))
        sys.exit(0)
    directory = input("请输入需要续跑的项目根目录：").strip() if args.prompt_project else args.project
    project = Path(directory).expanduser().resolve()
    if not directory or not project.is_dir():
        parser.error("项目目录无效")
    if args.status:
        sys.exit(project_status(project, home))
    binary = shutil.which("codex")
    if (args.desktop or args.show_thread) and sys.platform != "darwin":
        print("桌面交接需要 macOS。")
        sys.exit(1)
    if not binary and not args.desktop:
        parser.error("请先安装 Codex CLI 并加入 PATH")
    try:
        watch(project, home, binary, args.managed, args.desktop, args.show_thread, args.watch_since_ms)
    except KeyboardInterrupt:
        sys.exit(130)
