import argparse
import errno
import hashlib
import json
import math
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.parse import quote, urlencode, urlsplit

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
CHECKPOINT = '已更新 HANDOFF.md，若本轮到限请自动续接。'


def use_utf8_stdio():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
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
    # A persistent GOAL controller owns these App Server threads, including its
    # one-shot workers. Launching a second successor here would lose the goal
    # and the controller's concurrency accounting. Never infer this from a prompt.
    return (meta.get('originator') != 'magpie_project_goals'
            and meta.get('source') in ('cli', 'vscode', 'exec', 'appServer')
            and not meta.get('forked_from_id') and not meta.get('parent_thread_id')
            and not meta.get('subagent_history_start_ordinal')
            and (not meta.get('session_id') or meta.get('session_id') == meta.get('id')))


def session_provider(meta, desktop):
    provider = meta.get('model_provider')
    # Desktop records the OpenAI transport. route() still requires an explicit pirten/ model.
    if provider == 'openai' and desktop:
        return 'magpie'
    return provider if provider in ('pirten', 'magpie') else None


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
# In a new instruction an explicitly superseded pause may describe an old handoff.
# Only exempt that reference, never another stop in the same message or turn.
HISTORICAL_PAUSE = re.compile(
    r'旧\s*(?:HANDOFF(?:\.md)?|交接(?:文档|文件|记录))\s*[中里]的暂停(?:信息|记录|说明)'
    r'(?:只作历史|仅作历史|仅供参考)', re.I)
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
    def __init__(self, path, project, desktop=False):
        self.path = path
        self.project = project
        self.desktop = desktop
        self.checkpoint_at = 0
        self.scoped = False
        self.transport = self.tree_id = None
        self.offset = 0
        self.mtime = 0
        self.identity = None
        self.provider = None
        self.source = None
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
        self.no_relay = False
        self.inherited_prompt = None
        self.reply_iteration = None
        self.malformed = self.mixed = self.limited = self.confirmed = self.rate_limited = False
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
                self.__init__(self.path, self.project, self.desktop)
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
                self.session_id = meta.get('id') if isinstance(meta.get('id'), str) and meta['id'] else self.path.name
                self.tree_id = meta.get('session_id')
                if supported_source(meta):
                    self.transport = meta.get('model_provider')
                    self.provider = session_provider(meta, self.desktop)
                    self.source = meta.get('source')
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
            self.checkpoint_at = 0
            self.scoped = False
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
                self.malformed = True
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
                self.malformed = True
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
            if kind == 'message' and data.get('role') == 'user' and self.provider:
                self.user_message(data.get('content'))
            elif (self.model and kind == 'message' and data.get('role') == 'assistant'
                  and data.get('phase') == 'commentary' and data.get('status') == 'completed'):
                parts = data.get('content')
                if (isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], dict)
                        and parts[0].get('type') == 'output_text'
                        and isinstance(parts[0].get('text'), str)
                        and self.normalize_file(parts[0]['text'].strip()) == CHECKPOINT):
                    self.scoped = self.own_file in parts[0]['text']
                    self.checkpoint_at = timestamp(record)
            elif data.get('execution') != 'server' and kind in TOOL_PAIRS:
                key = data.get('call_id')
                if not key or key in self.pending or key in self.retired_waits:
                    self.malformed = True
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
                self.confirmed = self.succeeded and confirms_handoff(self.normalize_file(message))
                if self.confirmed:
                    self.scoped = self.own_file in message
                    self.reply_iteration = opening_iteration(message)

    @property
    def own_file(self):
        return 'HANDOFF.' + self.session_id + '.md'

    def normalize_file(self, message):
        if (isinstance(message, str) and valid_thread_id(self.session_id)
                and self.tree_id == self.session_id and 'HANDOFF.md' not in message):
            return message.replace(self.own_file, 'HANDOFF.md')
        return message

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
            self.malformed = True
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
            self.malformed = True
            return
        parts = [p.get('text', '').strip() for p in content if p.get('type') == 'input_text']
        if parts and all(p.startswith(('# AGENTS.md instructions', '<environment_context>', '<current_time_reminder>')) for p in parts):
            return
        self.checkpoint_at = 0
        self.scoped = False
        text = ' '.join(parts).strip()
        self.user_messages += 1
        if self.provider and len(parts) == len(content) == 1 and text == RETRY_PROMPT and (
                self.inherited or self.from_handoff or self.requests):
            self.retried = True
            return
        if self.provider and not self.requests and len(parts) == len(content) == 1:
            opening = re.sub(r'HANDOFF\.' + UUID_RE.pattern + r'\.md', 'HANDOFF.md', text)
            if opening == PROMPT or re.fullmatch(r'本次交接为第 [0-9]{1,6} 版迭代。' + re.escape(PROMPT), opening):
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
            self.malformed = True
            return
        self.manual_input = True
        self.add_request(text)

    def add_request(self, text):
        if STOP_REQUEST.search(text):
            # The old note itself must never become an automatically relayed user prompt.
            self.no_relay = True
            if not re.search(r'已(?:重新|明确)要求继续|请继续执行', text) or STOP_REQUEST.search(
                    HISTORICAL_PAUSE.sub('', text)):
                self.stopped = True
        # Never trim away a qualification, include tool text or relay a mixed-media request.
        if (not text or len(text) > 400 or PRIVATE.search(text)
                or text.startswith(('<', '#', '原会话因 Pirten', '原续接会话因 Pirten',
                                    '请先阅读项目根目录的 HANDOFF.md', '本次交接为第 ', '上一次请求触发 HTTP 429'))):
            self.no_relay = True
            return
        if len(self.requests) >= 32:
            self.malformed = True
            return
        self.requests.append(text)

    @property
    def unsafe(self):
        return self.malformed or self.no_relay

    def candidate(self, modified, native=False):
        if self.scoped and not native:
            return None
        # A pre-flight checkpoint alone never ends a turn. Require an actual terminal cap and
        # an unchanged file written within that turn, before the main assistant's explicit signal.
        checkpoint = (native and self.limited and not self.failed and not self.mixed and not self.stopped and not self.malformed
                      and modified <= self.checkpoint_at <= self.finished)
        if (self.complete and (self.confirmed or checkpoint) and not self.pending
                and self.started <= modified <= self.finished):
            return self.provider, self.model, self.effort

    def recovery(self, current=None, history=None):
        if self.pending:
            return 10, None
        if (not self.limited or self.failed or self.stopped or self.unsafe or self.mixed or not self.complete
                or self.checkpoint_at
                or not self.model or ((self.inherited or self.from_handoff) and not self.calls)):
            return 11, None
        if self.from_handoff and not self.requests and current and current[0] <= self.started:
            if history and history.get(current[1]) in ('completed', 'uncertain', 'starting', 'retrying'):
                return 9, PROMPT
        if (not self.requests or (len(self.requests) == self.request_count and not self.retried)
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
    desktop = desktop_gateway(root.parent)
    # Windows may defer updating mtime while Codex holds the rollout open.
    # Keep following a known session while its events are still recent.
    for cached, (key, session) in list(cache.items()):
        if not session.active and key[2] < since * 1e9 and max(session.observed, session.finished) < since:
            del cache[cached]
    for path, key in session_files(root, cache, since):
        try:
            old, session = cache.get(path, (None, None))
            if old != key or session.desktop != desktop:
                if not session or old[1] >= key[1] or session.desktop != desktop:
                    session = Session(path, project, desktop)
                session.read()
                cache[path] = (key, session)
            if session.session_id:
                found.append(session)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            cache.pop(path, None)
    return found


def codex_config(home):
    # Magpie may use Python 3.9/3.10, before tomllib joined the standard library.
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib
        except ImportError:
            from pip._vendor import tomli as tomllib
    try:
        text = (home / 'config.toml').read_text(encoding='utf-8-sig')
        return tomllib.loads(text)
    except FileNotFoundError:
        return {}


def desktop_gateway(home):
    """Recognize Magpie's local Desktop bridge without trusting the openai label on its own."""
    try:
        config = codex_config(home)
        provider = config['model_providers']['magpie']
        if provider.get('wire_api', 'responses') != 'responses':
            return False
        desktop = urlsplit(config['openai_base_url'])
        cli = urlsplit(provider['base_url'])
        return (desktop.scheme == cli.scheme and desktop.scheme in ('http', 'https')
                and desktop.hostname == cli.hostname and desktop.hostname in ('127.0.0.1', '::1', 'localhost')
                and desktop.port is not None and desktop.port == cli.port
                and desktop.path.rstrip('/') == '/backend-api/codex' and cli.path.rstrip('/') == '/v1'
                and all(not (url.username or url.password or url.query or url.fragment) for url in (desktop, cli)))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ImportError):
        return False


def trusted_projects(home):
    projects = codex_config(home).get('projects', {})
    if not isinstance(projects, dict):
        raise ValueError('invalid Codex projects')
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


class ProjectRoute:
    """Follow routing metadata without retaining prompts or tool output."""

    def __init__(self, desktop=False):
        self.desktop = desktop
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
                provider = session_provider(meta, self.desktop)
                if (record.get('type') != 'session_meta' or not supported_source(meta) or not provider
                        or not isinstance(cwd, str) or not Path(cwd).is_absolute()):
                    return
                project = Path(cwd).resolve(strict=True)
                if project not in trusted:
                    return
                self.project = project
                self.provider = provider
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
    desktop = desktop_gateway(home)
    recent = {}
    since = now - 3600
    for path, key in session_files(home / 'sessions', cache, since):
        old, probe = cache.get(path, (None, None))
        if key != old or probe.desktop != desktop:
            if not old or old[0] != key[0] or old[1] >= key[1] or probe.desktop != desktop:
                probe = ProjectRoute(desktop)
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


def discover(home, enabled_ms):
    disconnected = watch_stdin()
    cache = {}
    trusted_since = {}
    previous = None
    while not disconnected(0):
        try:
            trusted = trusted_projects(home)
            if trusted != trusted_since.keys():
                cache.clear()
                # Include handoffs between polls, but only after trust and activation.
                changed_ms = (home / 'config.toml').stat().st_mtime_ns // 1_000_000 if trusted else 0
                trusted_since = {p: trusted_since.get(p, max(enabled_ms, changed_ms)) for p in trusted}
            selected = discover_projects(home, trusted, cache, time.time()) if trusted else set()
            snapshot = {'status': 1, 'projects': [[str(p), trusted_since[p]] for p in sorted(selected)]}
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


def starting_thread(state_path, digest, recent, started):
    path = running_path(state_path)
    try:
        if path.is_symlink() or path.stat().st_size > 512:
            return None
        saved = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(saved, dict) or saved.get('digest') != digest or not valid_thread_id(saved.get('thread_id')):
        return None
    matches = [s for s in recent if s.session_id == saved['thread_id'] and s.source == 'exec'
               and s.complete and s.model and (s.from_handoff or s.inherited) and s.started >= started - 1
               and not (s.unsafe or s.stopped or s.mixed or s.manual_input)]
    if len(matches) != 1:
        return None
    child = matches[0]
    if any(s is not child and (s.started >= child.started or s.finished >= child.started
                               or s.active and s.observed >= child.started) for s in recent):
        return None
    return child


def reconcile_starting(state_path, history, recent, now, show=False):
    """Only the lock owner can reconcile work left behind by a previous watcher."""
    pending = [digest for digest, status in history.items() if status == 'starting']
    if not pending:
        return None
    started = state_path.stat().st_mtime
    child = starting_thread(state_path, pending[0], recent, started) if len(pending) == 1 else None
    if child and (child.succeeded or child.limited) and not child.pending and unchanged(child):
        record_status(state_path, history, pending[0], 'completed')
        if child.limited:
            return child
        if show:
            show_thread(child.session_id)
        print('已核对上次交接，续跑结束。', flush=True)
        return child
    if now - started < STARTING_STALE_SECONDS or any(
            s.active and now - s.last_activity < STARTING_STALE_SECONDS for s in recent):
        return None
    for digest in pending:
        record_status(state_path, history, digest, 'uncertain')
    if any(s.source == 'exec' and (s.inherited or s.from_handoff) and s.pending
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
    count_limit, input_limit = (140, 1000000) if gemini else (100, 250000)
    count_ratio = max(session.assistant_turns / count_limit, session.calls / count_limit)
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


def open_link(url):
    if sys.platform == 'win32':
        os.startfile(url)
    else:
        subprocess.run(['/usr/bin/open', '-b', 'com.openai.codex', url], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=True)


def open_desktop(project, model, opening=PROMPT):
    prompt = f"本次交接使用 Pirten 的 {model}。请先核对当前项目。" + opening
    query = urlencode({"path": str(project), "prompt": prompt}, quote_via=quote)
    open_link('codex://threads/new?' + query)
    print("已请求打开 Codex 桌面新对话，请核对项目和 Pirten 模型后发送。", flush=True)


def show_thread(thread_id):
    if not valid_thread_id(thread_id):
        print("会话 ID 无效，未打开桌面。请勿重复发送。", flush=True)
        return False
    try:
        open_link('codex://threads/' + thread_id)
        return True
    except (OSError, subprocess.SubprocessError):
        print("桌面打开失败，请在 Codex 历史中查看原会话，勿重复发送。", flush=True)
        return False


class SessionLimit(Exception):
    """CLI reached its session cap. The watcher will validate the corresponding rollout."""


class LaunchFailed(OSError):
    """Popen failed before the CLI could accept a task."""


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


def cli_lines(process, stream):
    """Read JSONL or diagnostics without waiting for descendants to close the pipe."""
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        fd = None
    if not isinstance(fd, int):
        # In-memory text streams already yield complete lines.
        if hasattr(stream, '__iter__'):
            yield from stream
        return

    pending = bytearray()
    drain_until = None
    while True:
        # Drain queued bytes after exit, even if another writer keeps the pipe busy.
        if drain_until is None and process.poll() is not None:
            drain_until = time.monotonic() + 1
        if drain_until is not None and time.monotonic() >= drain_until:
            break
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


def drain_stderr(process, mirror=False):
    signals = {"thread_locked": False}
    stream = getattr(process, 'stderr', None)
    if stream is None:
        return None, signals

    def reader():
        try:
            for line in cli_lines(process, stream):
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


def follow_cli_progress(sessions, project, thread_id, child):
    # The main watcher is blocked in launch until the CLI exits. Only follow its registered thread.
    try:
        if child is None:
            path = find_session_file(sessions, project, thread_id)
            if path is None:
                return None
            child = Session(path, project, desktop_gateway(sessions.parent))
        elif unchanged(child):
            return child
        elif not safe_relpath(sessions, child.path):
            return None
        child.read()
        if child.complete and child.session_id == thread_id and child.source == 'exec' and child.model and child.metrics_at:
            progress(child)
        return child
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        # A partial or unavailable rollout must not change the CLI's actual outcome.
        return None


def launch(binary, project, provider, model, effort=None, managed=False, show=False, recovery=None,
           resume_thread=None, already_opened=False, on_thread=None, sessions=None):
    if resume_thread is not None and not valid_thread_id(resume_thread):
        raise ValueError("invalid thread_id")
    command = [binary, "exec", "--cd", str(project), "--sandbox", "workspace-write",
               "--approvals-reviewer", "user", "-c", 'model_provider="' + provider + '"',
               "--model", model, "--json"]
    if effort:
        command.extend(["--effort", effort])
    if resume_thread:
        stdin_text = recovery or RETRY_PROMPT
        command.extend(["resume", resume_thread, "-"])
        print("触发限流后正在重试续接，继续使用原 Codex CLI 会话。", flush=True)
    else:
        stdin_text = recovery
        command.append("-" if stdin_text else PROMPT)
        print("已确认 Pirten 交接，正在创建新的 Codex CLI 会话。", flush=True)
    try:
        child = subprocess.Popen(command, stdin=subprocess.PIPE if stdin_text else subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 encoding="utf-8", errors="replace")
    except OSError as exc:
        raise LaunchFailed("Codex 进程未能启动。") from exc
    with child as process:
        stderr_thread, stderr_signals = drain_stderr(process, mirror=not managed)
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
        thread_id = resume_thread
        opened = already_opened
        show_progress = show and not opened
        exit_deadline = None
        tracked = None
        next_poll = 0
        for line in cli_lines(process, process.stdout):
            if exit_deadline is not None and time.monotonic() >= exit_deadline:
                break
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
                if not thread_id:
                    thread_id = event.get("thread_id")
                    print("新会话", thread_id, flush=True)
                if on_thread and valid_thread_id(thread_id) and event.get("thread_id") == thread_id:
                    on_thread(thread_id)
            progress_item = should_show_thread(event)
            if etype in ("turn.started", "turn.failed", "turn.completed") or progress_item:
                saw_turn_started = True
            if show_progress and thread_id and progress_item:
                show_progress = False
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
                print("Codex 已报告完成，正在结束超时未退出的 CLI。", flush=True)
                stopped = stop_process(process)
                code = process.wait()
                if stopped:
                    code = 0
        else:
            code = process.wait()
        if stderr_thread is not None:
            stderr_thread.join(timeout=1)
        final_error = turn_failed_error if turn_failed_error is not None else last_error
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
        # The desktop may have been unable to load the thread while exec held its writer lock.
        if show and thread_id:
            show_thread(thread_id)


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
                "starting", "failed", "uncertain", "completed", "draft", "retrying", "stopped", "waiting_tools"):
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
            session = Session(path, project, desktop_gateway(sessions_root.parent))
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
        if not isinstance(abandoned, list) or len(abandoned) > MAX_LOCK_FALLBACKS:
            raise ValueError("invalid retry abandoned_threads")
        for entry in abandoned:
            if not isinstance(entry, dict):
                raise ValueError("invalid retry abandoned thread entry")
            if not valid_thread_id(entry.get("id")):
                raise ValueError("invalid retry abandoned thread id")
            if entry.get("relpath") is not None and not valid_relpath_value(entry.get("relpath")):
                raise ValueError("invalid retry abandoned thread relpath")
            if not valid_thread_snapshot(entry.get("state")):
                raise ValueError("invalid retry abandoned thread state")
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
        child = Session(thread_file, project, desktop_gateway(sessions.parent))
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
            source = Session(source_file, project, desktop_gateway(sessions.parent))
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
                recovery=None, session=None, sessions=None, retry_path=None, retry=None, kind=None):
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
    locked_fallback_used = False
    launch_failures = 0

    def remember_thread(thread_id):
        try:
            write_json_atomic(running_path(path), {'digest': digest, 'thread_id': thread_id})
        except OSError:
            print('无法保存续接会话标记，CLI 仍在运行。', flush=True)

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
        if retry_file.exists():
            clear_retry(retry_file)
        record_status(path, history, digest, "starting")
        try:
            if desktop:
                open_desktop(project, candidate[1], recovery or PROMPT)
            elif resume_thread:
                launch(binary, project, *candidate, managed=managed, show=show,
                       recovery=RETRY_PROMPT, resume_thread=resume_thread, already_opened=retry["opened"],
                       on_thread=remember_thread, sessions=sessions)
            else:
                launch(binary, project, *candidate, managed=managed, show=show, recovery=recovery,
                       on_thread=remember_thread, sessions=sessions)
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
        except LaunchFailed:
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
    if any(s.session_id not in excluded and (
            s.started >= guard_since or s.finished >= guard_since
            or (s.active and s.observed >= guard_since)) for s in recent):
        return ("cancel", 12, "uncertain", "检测到项目已有更新会话，已取消 429 自动重试。")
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
        source = Session(source_file, project, desktop_gateway(sessions.parent))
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
        if (child.source != "exec" or not (child.inherited or child.from_handoff)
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


class ThreadError(Exception):
    """A failed or unconfirmed turn must never be resubmitted automatically."""


def windows_shell_path(path, pwsh, powershell):
    """The WindowsApps execution alias cannot be launched in the unelevated sandbox."""
    if not pwsh or not powershell:
        return path
    alias_dir = PureWindowsPath(pwsh).parent
    if alias_dir.name.casefold() != 'windowsapps' or PureWindowsPath(powershell).parent == alias_dir:
        return path
    # Keep the system PATH untouched. Codex can use another pwsh or Windows PowerShell.
    return ';'.join(part for part in path.split(';') if PureWindowsPath(part.strip('"')) != alias_dir)


def start_turn(binary, session, prompt, validate, show=False, resume=None, on_thread=None):
    """Use Codex's local JSONL API. No fork, inherited transcript or caller-supplied session id."""
    command = [binary, 'app-server', '--stdio', '--disable', 'multi_agent', '--disable', 'multi_agent_v2']
    env = None
    if sys.platform == 'win32':
        env = os.environ.copy()
        env['PATH'] = windows_shell_path(env.get('PATH', ''), shutil.which('pwsh.exe'), shutil.which('powershell.exe'))
    with subprocess.Popen(command, cwd=session.project, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, encoding='utf-8', errors='replace') as process:
        lines = cli_lines(process, process.stdout)

        def send(method, params, request=None):
            msg = {'method': method, 'params': params}
            if request is not None:
                msg['id'] = request
            process.stdin.write(json.dumps(msg) + '\n')
            process.stdin.flush()

        def receive(request=None):
            deadline = time.monotonic() + 45
            for line in lines:
                if request is not None and time.monotonic() > deadline:
                    raise ThreadError('Codex 未确认请求')
                if line is None:
                    continue
                event = json.loads(line)
                if 'method' in event and 'id' in event:
                    # No authority to answer a permission or user-input request on someone's behalf.
                    raise ThreadError('请在 Codex 中处理审批或补充输入')
                if request is None:
                    return event
                if event.get('id') == request:
                    if not isinstance(event.get('result'), dict):
                        raise ThreadError('Codex 拒绝了请求')
                    return event['result']
            raise ThreadError('Codex 连接已关闭')

        try:
            send('initialize', {'clientInfo': {'name': 'magpie_turn_guard', 'title': 'Magpie Turn Guard',
                                               'version': '1.5.11'}}, 1)
            receive(1)
            send('initialized', {})
            params = {'cwd': str(session.project), 'model': session.model, 'modelProvider': session.transport,
                      'sandbox': 'workspace-write', 'approvalPolicy': 'on-request', 'approvalsReviewer': 'user'}
            if resume:
                if not valid_thread_id(resume):
                    raise ThreadError('无效对话')
                params['threadId'] = resume
            if sys.platform == 'win32':
                # Without a configured Windows sandbox, Codex may downgrade workspace-write.
                params['config'] = {'windows.sandbox': 'unelevated'}
            if not validate():
                raise ThreadError('交接条件已变化')
            send('thread/resume' if resume else 'thread/start', params, 2)
            result = receive(2)
            thread = result['thread']
            tid = thread['id']
            if (not valid_thread_id(tid) or thread.get('sessionId') != tid or tid == session.session_id
                    or (resume and tid != resume) or thread.get('forkedFromId') or thread.get('parentThreadId')
                    or thread.get('source') not in ('vscode', 'appServer', 'cli') or thread.get('ephemeral')
                    or (not resume and thread.get('turns'))):
                raise ThreadError('无法确认独立对话')
            if not same_project(thread.get('cwd'), session.project):
                raise ThreadError('对话项目不匹配')
            if result.get('model') != session.model or result.get('modelProvider') != session.transport:
                raise ThreadError('对话模型或供应商不匹配')
            if result.get('sandbox', {}).get('type') != 'workspaceWrite':
                raise ThreadError('Codex 未启用工作区写入沙箱')
            if result.get('approvalPolicy') != 'on-request' or result.get('approvalsReviewer') != 'user':
                raise ThreadError('Codex 未启用用户审批')
            if not validate():
                raise ThreadError('交接条件已变化')
            if on_thread:
                on_thread(tid)
            turn = {'threadId': tid, 'input': [{'type': 'text', 'text': prompt}]}
            if session.effort:
                turn['effort'] = session.effort
            send('turn/start', turn, 3)
            turn_id = receive(3)['turn']['id']
            answer = ''
            opened = False
            while True:
                event = receive()
                data = event.get('params') or {}
                if data.get('threadId') != tid:
                    continue
                if event.get('method') == 'item/completed' and data.get('turnId') == turn_id:
                    item = data.get('item') or {}
                    if show and not opened and item.get('type') != 'userMessage':
                        opened = True
                        show_thread(tid)
                    if item.get('type') == 'agentMessage':
                        answer = item.get('text', '')
                if event.get('method') == 'turn/completed' and data['turn']['id'] == turn_id:
                    if data['turn']['status'] != 'completed':
                        raise ThreadError('对话未正常完成')
                    return tid, answer
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                stop_process(process)


def resume_settings_only(session):
    """thread/resume itself can append settings between the two preflight checks."""
    fp = file_fingerprint(session.path)
    if not fp or fp[0] != session.identity or not 0 < fp[1] - session.offset <= 65536:
        return False
    try:
        with session.path.open('rb') as stream:
            stream.seek(session.offset)
            line = stream.read(65537)
        if not line.endswith(b'\n') or len(line) != fp[1] - session.offset:
            return False
        record = json.loads(line)
        data = record['payload']
        return (record['type'] == 'event_msg' and data['type'] == 'thread_settings_applied'
                and data['thread_id'] == session.session_id and file_fingerprint(session.path) == fp)
    except (OSError, ValueError, TypeError, KeyError):
        return False


def converse(binary, home, project, prompt, resume=None, show=False, on_thread=None):
    """An explicit CLI request from a trusted Codex conversation, never a watched inbox."""
    caller = os.environ.get('CODEX_THREAD_ID')
    if (not valid_thread_id(caller) or (resume is not None and not valid_thread_id(resume))
            or not prompt or PRIVATE.search(prompt) or project not in trusted_projects(home)):
        raise ThreadError('请核对调用对话、项目信任与输入范围')
    sessions = home / 'sessions'
    _, source, _ = inspect_child_thread(sessions, project, caller)
    if (not source or not source.complete or source.session_id != caller or source.tree_id != caller
            or not source.active or not source.model or source.mixed or source.stopped):
        raise ThreadError('需要活动的顶层 Pirten 对话')
    links = home / 'magpie-turn-guard' / 'dialogs'
    links.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (links / caller).exists():
        raise ThreadError('独立对话不能递归分工')
    target = None
    if resume:
        link = links / resume
        if link.is_symlink() or not link.is_file() or link.stat().st_size > 128 or json.loads(link.read_text()) != caller:
            raise ThreadError('只能追问本对话发起的独立任务')
        _, target, _ = inspect_child_thread(sessions, project, resume)
        if (not target or not target.complete or target.tree_id != resume or target.session_id != resume
                or target.active or target.pending or not target.succeeded or target.confirmed
                or target.model != source.model or target.transport != source.transport):
            raise ThreadError('目标对话未就绪或路由不同')

    checked = False

    def validate():
        nonlocal checked
        if not unchanged(source):
            # The parent may have received a cancellation while peers were starting.
            _, latest, _ = inspect_child_thread(sessions, project, caller)
            if (not latest or not latest.complete or not latest.active or latest.stopped or latest.mixed
                    or latest.turn != source.turn or latest.tree_id != caller or latest.session_id != caller
                    or latest.model != source.model or latest.transport != source.transport):
                return False
        if target and not unchanged(target) and not (checked and resume_settings_only(target)):
            return False
        checked = True
        return (project in trusted_projects(home) and (project / '.git').exists() and not (links / caller).exists()
                and (source.transport != 'openai' or desktop_gateway(home)))

    def remember(tid):
        if on_thread:
            on_thread(tid)
        if not resume:
            write_json_atomic(links / tid, caller)

    return start_turn(binary, source, prompt, validate, show=show, resume=resume, on_thread=remember)


DIALOG_ERRORS = (ThreadError, OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError)


def parallel_conversations(binary, home, project, prompts, show=False):
    """Only run the explicitly supplied, distinct tasks. Never retry a partial batch."""
    if (not isinstance(prompts, list) or not 2 <= len(prompts) <= 9
            or any(not isinstance(p, str) or not p.strip() or PRIVATE.search(p) for p in prompts)
            or len({' '.join(p.split()).casefold() for p in prompts}) != len(prompts)):
        raise ThreadError('请提供 2 至 9 条互不重复、无敏感信息的独立任务')

    def run(prompt):
        entry = {'threadId': None, 'status': 'unconfirmed'}
        try:
            tid, answer = converse(binary, home, project, prompt.strip(), show=show,
                                   on_thread=lambda value: entry.update(threadId=value))
        except DIALOG_ERRORS:
            return entry
        return dict(threadId=tid, status='completed', result=answer)

    with ThreadPoolExecutor(max_workers=len(prompts)) as pool:
        return list(pool.map(run, prompts))


def read_checked(path):
    try:
        return read_handoff(path)
    except (OSError, UnicodeError):
        return None, ''


def thread_plan(session, recent, since):
    """Bind the file, consent and terminal event to one real top-level thread."""
    if (not session.complete or not session.model or session.mixed or session.failed or session.stopped
            or not (session.confirmed or session.limited) or not session.finished or session.finished < since):
        return None
    if session.malformed or not valid_thread_id(session.session_id) or session.session_id != session.tree_id:
        return 11
    if session.limited and time.time() - max(session.finished, session.last_activity) < 5:
        return None
    if session.pending:
        return 10
    others = [s for s in recent if s is not session and (s.started >= session.started
              or s.finished >= session.started or (s.active and s.last_activity >= session.started))]
    if any(s.tree_id and s.tree_id == session.tree_id for s in others):
        return 12
    if not session.scoped and others:
        return 12
    if session.confirmed or session.checkpoint_at:
        path = session.project / (session.own_file if session.scoped else 'HANDOFF.md')
        checked, document = read_checked(path)
        if not checked or checked[0] < since or not session.candidate(checked[0], native=True):
            return 11
        prompt = handoff_prompt(document, session.reply_iteration).replace('HANDOFF.md', path.name)
        return prompt, path, checked
    # A hard cap alone never authorizes forwarding a private or ambiguous task.
    status, prompt = session.recovery()
    if not prompt:
        return status
    return prompt, None, None


def watch_threads(project, home, binary, show, managed, since, state_path, history, disconnected):
    """The project lock owns the journal. Only the I/O for unrelated conversations runs concurrently."""
    sessions = home / 'sessions'
    cache, running, seen = {}, {}, set()
    reported = None
    for digest, status in list(history.items()):
        if status in ('starting', 'retrying'):
            record_status(state_path, history, digest, 'uncertain')
            print('上次交接已中断，结果待核对。', flush=True)
    print('已开始监听 Pirten 交接。' if managed else '等待 Pirten 独立对话交接。', flush=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        while not disconnected(1):
            for digest, future in list(running.items()):
                if not future.done():
                    continue
                del running[digest]
                try:
                    tid, _ = future.result()
                except (ThreadError, OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
                    record_status(state_path, history, digest, 'stopped')
                    print('PIRTEN_RESULT 18', flush=True)
                    if not managed:
                        raise SystemExit('本次续接未确认完成，请核对 Codex 对话。')
                else:
                    record_status(state_path, history, digest, 'completed')
                    if show:
                        show_thread(tid)
                    print('续跑结束，继续等待新交接。', flush=True)
                    if not managed:
                        return
            now = time.time()
            recent = changed_sessions(sessions, project, cache, max(now - MAX_RETRY_WINDOW, min(since, now - 3600)))
            for session in sorted((s for s in recent if s.complete and s.model and s.metrics_at),
                                  key=lambda s: s.metrics_at):
                if session.metrics_at > (reported or 0):
                    progress(session)
                    reported = session.metrics_at
            for session in recent:
                if len(running) >= (4 if managed else 1):
                    break
                if not session.confirmed and not session.limited:
                    continue
                digest = recovery_id(session)
                if digest in seen or history.get(digest) not in (None, 'waiting_tools'):
                    seen.add(digest)
                    continue
                cutoff = now - MAX_RETRY_WINDOW if history.get(digest) == 'waiting_tools' else since
                plan = thread_plan(session, recent, cutoff)
                if plan is None:
                    continue
                if isinstance(plan, int):
                    status = 'waiting_tools' if plan == 10 and now - session.finished < MAX_RETRY_WINDOW else 'uncertain'
                    if history.get(digest) != status:
                        record_status(state_path, history, digest, status)
                        print('PIRTEN_RESULT', plan if status == 'waiting_tools' else max(11, plan), flush=True)
                    continue
                prompt, target, stamp = plan
                # Recheck the exact bytes and rollout after initialization, before sending the first turn.
                def validate(source=session, path=target, checked=stamp, identity=digest):
                    return (not disconnected(0) and unchanged(source) and recovery_id(source) == identity
                            and project.resolve() == project and (project / '.git').exists()
                            and (source.transport != 'openai' or desktop_gateway(home))
                            and (not path or read_checked(path)[0] == checked))

                if not validate():
                    continue
                record_status(state_path, history, digest, 'starting')
                seen.add(digest)
                print('正在创建新的 Pirten 独立对话。', flush=True)
                running[digest] = pool.submit(start_turn, binary, session, prompt, validate, show,
                                              on_thread=lambda tid: print('新会话', tid, flush=True))
                if len(running) > 1:
                    print('PIRTEN_RESULT 17', flush=True)


def watch(project, home, binary, managed=False, desktop=False, show=False, watch_since_ms=None,
          stop_on_failure=False):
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
            env = {**os.environ, 'MAGPIE_PIRTEN_PROJECT_ONLY': '1', 'CODEX_HOME': str(home),
                   'MAGPIE_PIRTEN_NATIVE': '1' if stop_on_failure and not desktop else '0'}
            try:
                subprocess.run([sys.executable, '-I', '-B', str(Path(__file__).with_name('pirten-rules.py')),
                                '--project', str(project)], env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, check=True)
            except (OSError, subprocess.CalledProcessError):
                raise SystemExit('项目交接规则配置失败，请检查 Python 和项目写入权限。')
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
        if stop_on_failure and not desktop:
            if pending_retry:
                record_status(state_path, history, pending_retry['digest'], 'stopped')
                clear_retry(retry_path)
            return watch_threads(project, home, binary, show, managed, since, state_path, history, disconnected)
        recovered = None
        had_starting = 'starting' in history.values()
        if had_starting:
            bootstrap = changed_sessions(sessions, project, cache, since - MAX_RETRY_WINDOW)
            recovered = reconcile_starting(state_path, history, bootstrap, since, show)
        if pending_retry is None and not desktop and sessions.is_dir():
            pending_retry = recover_legacy_rate_limit_retry(
                state_path, retry_path, history, sessions, project, target, since)
        latest_status = next(reversed(history.values()), None)
        if not had_starting and latest_status == 'uncertain':
            print("存在结果待核对的交接，请在 Codex 检查历史会话。", flush=True)
        if latest_status == 'waiting_tools':
            print('PIRTEN_RESULT 10', flush=True)
        reported = None
        print('已开始监听 Pirten 交接。' if managed else '等待本项目下一次 Pirten 交接，Ctrl+C 取消。', flush=True)
        if pending_retry is not None:
            if desktop:
                clear_retry(retry_path)
                record_status(state_path, history, pending_retry["digest"], "uncertain")
                pending_retry = None
                print("PIRTEN_RESULT 13", flush=True)
                print("已切换为草稿模式，已取消 429 自动重试。", flush=True)
            else:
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
            if recovered or 'starting' in history.values():
                scan_since = min(scan_since, since - MAX_RETRY_WINDOW)
            if pending_retry is not None:
                scan_since = min(scan_since, max(pending_retry["guard_since"], now - MAX_RETRY_WINDOW - 3600))
            # Old errors are eligible only through an explicitly tracked recovery.
            recent = changed_sessions(sessions, project, cache, scan_since)
            if 'starting' in history.values():
                recovered = reconcile_starting(state_path, history, recent, now, show)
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
                    sessions=sessions, retry_path=retry_path, retry=pending_retry, kind=pending_retry["kind"])
                if not managed and pending_retry is None:
                    return
                continue
            fresh = current and current[0] >= since and (not previous or previous[1] != current[1])
            candidates = [s for s in recent if current and current[1] not in history
                          and (fresh or s is recovered) and s.candidate(current[0])]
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
                elif digest not in history and (session.finished >= since or session is recovered):
                    limits.append(session)
            if recovered and (not limits or now - recovered.finished >= 5):
                recovered = None
            if not candidates and not limits:
                if fresh and time.time() - current[0] > 300:
                    previous = current
                    print('未匹配到有效的 Pirten 完成事件，继续等待下一份交接。', flush=True)
                continue
            if len(candidates) + len(limits) > 1:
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
                    previous = current
                    print('PIRTEN_RESULT 12', flush=True)
                    continue
                if not unchanged(session) or disconnected(0):
                    continue
                previous = current
                pending_retry = resume_once(
                    state_path, history, current, project, binary, session.candidate(current[0]),
                    managed, desktop, show, disconnected, session=session,
                    sessions=sessions, retry_path=retry_path, kind="handoff")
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
                print('PIRTEN_RESULT 9', flush=True)
                candidate = (session.provider, session.model, session.effort)
                pending_retry = resume_once(
                    state_path, history, (session.finished, digest), project, binary, candidate,
                    managed, desktop, show, disconnected, prompt, session,
                    sessions=sessions, retry_path=retry_path, kind="limit")
            if not managed and pending_retry is None:
                return


if __name__ == "__main__":
    use_utf8_stdio()
    parser = argparse.ArgumentParser(description="一次性监听 Pirten 交接并新建独立 Codex 对话")
    parser.add_argument("project", nargs="?", default=".")
    parser.add_argument("--prompt-project", action="store_true")
    parser.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--legacy-cli", action="store_true", help="使用旧版后台 CLI 与 429 退避重试")
    dialog = parser.add_mutually_exclusive_group()
    dialog.add_argument('--new-thread', action='store_true', help='按用户授权，从标准输入创建同项目独立任务')
    dialog.add_argument('--new-threads', action='store_true', help='从标准输入读取已授权的 JSON 字符串数组，并行启动 2 至 9 个独立任务')
    dialog.add_argument('--message', metavar='ID', help='从标准输入追问本对话已创建的独立任务')
    parser.add_argument("--discover", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--watch-since-ms", type=int, help=argparse.SUPPRESS)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--desktop", action="store_true", help="在 macOS 或 Windows 打开 Codex 新对话草稿，确认后发送")
    mode.add_argument("--show-thread", action="store_true", help="自动续跑并在 macOS 或 Windows 打开同一对话")
    args = parser.parse_args()
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    if args.discover:
        discover(home, args.watch_since_ms or int(time.time() * 1000))
        sys.exit(0)
    directory = input("请输入需要续跑的项目根目录：").strip() if args.prompt_project else args.project
    project = Path(directory).expanduser().resolve()
    if not directory or not project.is_dir():
        parser.error("项目目录无效")
    binary = shutil.which("codex")
    if (args.desktop or args.show_thread) and sys.platform not in ("darwin", "win32"):
        print("桌面交接需要 macOS 或 Windows。")
        sys.exit(1)
    if not binary and not args.desktop:
        parser.error("请先安装 Codex CLI 并加入 PATH")
    if args.new_thread or args.new_threads or args.message is not None:
        if args.managed or args.legacy_cli or args.desktop or args.prompt_project:
            parser.error('对话命令不能与监听或草稿选项合用')
        try:
            text = sys.stdin.read().lstrip('\ufeff').strip()
            if args.new_threads:
                results = parallel_conversations(binary, home, project, json.loads(text), args.show_thread)
                print(json.dumps(results, ensure_ascii=False))
                sys.exit(0 if all(r['status'] == 'completed' for r in results) else 1)
            tid, result = converse(binary, home, project, text, args.message, args.show_thread)
        except DIALOG_ERRORS:
            sys.exit('对话未确认完成，请核对项目、授权及 Codex 历史，勿重复派发。')
        print(json.dumps({'threadId': tid, 'result': result}, ensure_ascii=False))
        sys.exit(0)
    try:
        watch(project, home, binary, args.managed, args.desktop, args.show_thread, args.watch_since_ms,
              args.show_thread or not args.legacy_cli)
    except KeyboardInterrupt:
        sys.exit(130)
