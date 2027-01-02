#!/usr/bin/env bash
set -euo pipefail

PLUGIN_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_NAME="magpie-turn-guard"
LEGACY_PLUGIN_NAME="xingchi-turn-guard"

resolve_magpie() {
  if command -v magpie >/dev/null 2>&1; then
    command -v magpie
  elif [ -x "/Applications/magpie.app/Contents/MacOS/magpie" ]; then
    printf '%s\n' "/Applications/magpie.app/Contents/MacOS/magpie"
  elif [ -x "$HOME/Applications/magpie.app/Contents/MacOS/magpie" ]; then
    printf '%s\n' "$HOME/Applications/magpie.app/Contents/MacOS/magpie"
  else
    echo "未找到 magpie 可执行文件，请确认已安装 magpie.app。" >&2
    exit 1
  fi
}

pirten_python() {
  if [[ -n "${MAGPIE_PIRTEN_PYTHON:-}" ]]; then
    printf '%s\n' "$MAGPIE_PIRTEN_PYTHON"
  elif [[ "${OS:-}" == Windows_NT ]] && command -v python >/dev/null; then
    command -v python
  elif command -v python3 >/dev/null; then
    command -v python3
  else
    command -v python
  fi
}

case "${1:-status}" in
  pirten-auto)
    shift
    exec "$(pirten_python)" "$PLUGIN_DIR/pirten-auto.py" "$@"
    ;;
  pack|pirten-handoff|help|-h|--help) ;;
  *) MAGPIE_BIN="$(resolve_magpie)" ;;
esac
MAGPIE_CFG_DIR="${MAGPIE_CONFIG_DIR:-$HOME/.config/magpie}"

usage() {
  cat <<EOF
百轮守护 (magpie-turn-guard) 管理工具

用法:
  ./ctl.sh pirten-auto [项目目录]  等待一次 Pirten 交接，自动新建 Codex CLI 会话续跑
  ./ctl.sh install               安装并启用插件（零侵入热加载，无需重启）
  ./ctl.sh enable  | on          启用插件
  ./ctl.sh disable | off         关闭插件（保留已存参数）
  ./ctl.sh status                查看插件当前状态与网关调用统计
  ./ctl.sh mode <checkpoint|handoff> [maxTurns] [keepTurns]
                                 快捷切换「锚点摘要压缩 (checkpoint)」或「轻量新会话交接 (handoff)」
  ./ctl.sh clear-headers [供应商ID...]
                                 清理旧版写入的 8 个会话轮换请求头模板（省略供应商 ID 时自动清理所有残留）
  ./ctl.sh pirten-handoff [--fix-config] [--claude] [--project [目录]] [--check] [--remove]
                                 安装/检查 Pirten 使用规则与 111 轮（上限 85%）HANDOFF.md 自动交接规则（零请求改写）
  ./ctl.sh pack [输出路径.zip]    打包生成干净无隐私残留的离线分享压缩包 (.zip)
  ./ctl.sh uninstall [--purge]   卸载插件并自动清理全部配置与缓存残留；
                                 加 --purge 会连同当前插件源码目录一并彻底删除
EOF
}

resolve_plugin_spec() {
  python3 - "$MAGPIE_BIN" "$PLUGIN_DIR" "$PLUGIN_NAME" "$LEGACY_PLUGIN_NAME" <<'PY'
import json, subprocess, sys

magpie_bin, plugin_dir, plugin_name, legacy_name = sys.argv[1:5]
dir_norm = plugin_dir.rstrip("/")
try:
    out = subprocess.check_output([magpie_bin, "plugin", "list", "--json"], text=True, stderr=subprocess.DEVNULL)
    data = json.loads(out)
    for p in data.get("plugins") or []:
        spec = str(p.get("spec", ""))
        s = spec.rstrip("/")
        base = s.split("#", 1)[0].split("@", 1)[0].rstrip("/")
        if (
            s == dir_norm
            or base == plugin_name
            or base == legacy_name
            or base.endswith("/" + plugin_name)
            or base.endswith("/" + legacy_name)
        ):
            print(spec)
            sys.exit(0)
except Exception:
    pass
print(plugin_name)
PY
}

run_pirten_handoff() {
  "$(pirten_python)" - "$@" <<'PY'
import os, re, sys, tempfile

args = sys.argv[1:]
mode_check = False
mode_remove = False
fix_config = False
with_claude = False
project_dirs = []
idx = 0
while idx < len(args):
    arg = args[idx]
    if arg == "--check":
        mode_check = True
    elif arg == "--remove":
        mode_remove = True
    elif arg == "--fix-config":
        fix_config = True
    elif arg == "--claude":
        with_claude = True
    elif arg == "--project":
        if idx + 1 < len(args) and not args[idx + 1].startswith("-"):
            project_dirs.append(os.path.abspath(args[idx + 1]))
            idx += 1
        else:
            project_dirs.append(os.getcwd())
    elif arg in ("-h", "--help"):
        print("用法: ./ctl.sh pirten-handoff [--fix-config] [--claude] [--project [目录]] [--check] [--remove]")
        sys.exit(0)
    else:
        print(f"未知参数: {arg}", file=sys.stderr)
        sys.exit(1)
    idx += 1

START = "<!-- magpie-turn-guard:pirten-handoff:start -->"
END = "<!-- magpie-turn-guard:pirten-handoff:end -->"

CODEX_BLOCK = f"""{START}
# Pirten 高通过率与多 Agent 避坑规则 + 111 轮（上限 85%）自动交接规则（https://free.pirten.com/handoff）

> **适用范围**：仅当当前会话使用 Pirten 供应商（例如模型为 `pirten/*` 或连接 `free.pirten.com` / `api.pirten.com`）时严格执行以下规则；使用其他供应商（如 OpenMinds、OmniAi 等）时忽略本段规则。

## 高通过率与多 Agent 避坑硬规则（7 条）

1. **在同一会话里完成开发和验证**。每个独立会话都要完成真实的端到端编程任务，从改代码到跑测试。至少 2 轮用户交互、至少 15 轮有效助手消息，并有实际工具调用及配对结果。历史助手轮数 75~130 轮为加分区，无需凑轮数。单轮问答、只查一行或不用工具的短活留在主会话，不要单独开会话。
2. **多 Agent 不重复派发**。并行时，每个会话负责独立的模块或子任务，范围互不重叠。不要把同一道题或完全相同的提示词发到多个会话反复跑。重复任务不计入通过奖励。
3. **不压缩上下文，不中途换模型**。关闭客户端的自动压缩，也不要手动压缩（`/compact`）。同一会话不要切到非本站模型继续开发。
4. **用官方编程客户端接入，自动续接单次失败即停止**。支持 Responses 的客户端请用 `/v1/responses`，避免循环创建短会话拉低通过率。新版 Codex 用户请在 `~/.codex/config.toml` 顶层设置 `approvals_reviewer = "user"`，改由用户审批，停用本站未开放的自动审批模型 `codex-auto-review`。
5. **保护密钥、凭据和私有代码**。提示词、命令行输出、日志、单元测试和交接文件中严禁出现真实 API Key、Token、PEM 私钥、个人敏感信息、公司私仓代码或公司和客户的保密资料。建议用隔离启动脚本（https://free.pirten.com/isolation），只开放当前项目目录。
6. **子代理约束**。子代理不会被自动交接监听，跑到轮数上限会被直接截断。派子代理时任务必须切到一个会话内能做完，各自负责独立模块、范围互不重叠，不重复派发同一任务或相同提示词；子代理不写 `HANDOFF.md`，只向主代理汇报进展与结论；主代理写交接时必须把各子代理的进展、结论与未完成事项写入 `HANDOFF.md`。走 Pirten 的子代理任务要足够完整，避免只跑几轮的短会话拉低通过率。禁止调用子代理：Pirten 调用上限 140 次与轮数上限先到先算，子代理每次请求都计调用数且不受交接监听覆盖，多线并行会在轮数档位触发前打满调用上限导致无交接中断。需要分派或并行任务时，一律新建当前项目里的新对话来承担，绝不用子代理分派。具体做法：用本机 Codex CLI 在当前项目目录执行 `codex exec "<独立任务说明，含目标、范围、验收、禁止子代理、里程碑更新 HANDOFF.md>"` 启动一个独立会话（每个新对话一个独立任务、各自按本规则交接）；桌面端有新建对话工具时也可用它在当前项目新建对话。协调方式：主会话在 `HANDOFF.md` 记录每个分派对话的任务与状态，分派对话把结果写回项目文件，主会话读文件汇总，不要靠子代理消息传递。确实无法新建对话时，把分派清单写进 `HANDOFF.md` 并停下说明，由监听器或用户开新对话。接近交接点时写 `HANDOFF.md` 并停下，由监听器开新对话续接。主代理每个里程碑后就更新项目根目录 `HANDOFF.md`（目标、已完成、验证、下一步、约束五节），不要等到交接点才写，保证任何中断都有可续接的交接文档。
7. **提前交接，别误点撤回**。调用次数、历史助手轮数或输入上下文达到各自上限的 85% 时（GPT 111 轮），按下方流程写好 `HANDOFF.md` 再开新会话；建议 105 轮左右开始准备。在「我的质量」页，撤回标有「不重复计奖」的合格会话不影响通过率；撤回其他已通过或待定的会话会记为未通过，拉低通过率。

## Pirten 本地授权预检（插件补充）

仅处理有权提交并授权商业训练及转许可的个人非涉密项目。执行命令前先检查来源及预计输出范围；查询部署状态优先只输出状态码、版本和验证结论，不返回网页正文。不要将第三方依赖源码、外部素材、课程原文或长日志带入工具输出和交接文件。交接只保留自写进度摘要和必要验证结果。授权不明确时停下确认，不删除版权声明、不伪造授权。详见 https://free.pirten.com/contribute 。

## 111 轮（上限 85%）自动交接硬规则

Pirten 按历史助手轮数计算上限，工具调用也可能增加轮数。历史助手轮数 75~130 轮为加分区、无需凑轮数；插件建议约 95 轮整理进度、105 轮开始写交接，111 轮（上限 85%）前完成交接。调用次数或输入上下文先达到上限 85% 时同样交接。

1. **主动计数与预警**：
   - 在连续开发与工具调用过程中，持续关注当前会话累计工具/助手轮次与上下文体积。
   - 正常阶段专注于端到端代码修改、命令验证与排查，无需提前打断任务。
2. **触发交接时机（满足任一条件即执行）**：
   - 当前会话助手/工具轮次达到 **105 轮**（111 轮为上限 85% 交接点）；
   - 或调用次数/自估输入上下文达到各自上限的 **85%**（上下文约 **304K~340K tokens**，长日志、大文件较多时提前触发）。
3. **交接动作（写入 `HANDOFF.md` 后停下）**：
   - 立刻将当前进行中的最小改动收尾到可编译/可定位状态，不要在临近上限时开启新的大重构。
   - 在项目根目录创建或覆盖写入 `HANDOFF.md`（严禁包含任何真实密钥、Token、密码或个人隐私），必须包含以下 5 节：
     1. **当前总目标与验收标准**（一句话说明最终要做成什么、怎么算通过）
     2. **已完成改动清单**（精确列出改过的文件路径、关键函数/符号与改动要点）
     3. **已运行验证与真实结果**（命令、通过项、当前仍存在的失败点与原样报错摘要）
     4. **未完成事项与下一步第一条指令**（按顺序写明新会话接手后立刻要做的 1~3 步）
     5. **关键约束与已排雷结论**（明确不能碰的边界、已经试过但行不通的方案）
   - 写完 `HANDOFF.md` 后停止继续发起工具调用，并在回复中明确提醒用户：
     > 「当前会话已到交接点，我已把进度、文件清单与下一步指令写入 `HANDOFF.md`。已开启全自动续接时，请查看新会话进度。手动模式请新开一个会话，发送 `阅读 HANDOFF.md 继续执行`。」
4. **新会话接手规则**：
   - 当用户要求阅读 `HANDOFF.md` 继续时，先完整读取 `HANDOFF.md` 与其中提到的关键文件，再从「下一步第一条指令」继续推进，不要重复做已完成的改动。
   - 全部任务验收完成后，可按需更新或清理 `HANDOFF.md`。
{END}
"""

SKILL_CONTENT = f"""---
name: session-handoff
description: >
  在 Pirten（free.pirten.com / api.pirten.com / pirten/*）开始编程任务或给多个 Agent 分工时，
  执行 Pirten 使用规则和插件的 111 轮（上限 85%）自动交接规则。
  当编程会话接近 105~111 轮或上下文接近 304K~340K tokens 时，自动整理项目进度与下一步指令写入 HANDOFF.md，
  并提示交接状态，为会话上限预留时间。
---

{CODEX_BLOCK}
"""

home = os.path.expanduser("~")
codex_agents = os.path.join(home, ".codex", "AGENTS.md")
codex_skill = os.path.join(home, ".codex", "skills", "session-handoff", "SKILL.md")
codex_config = os.path.join(home, ".codex", "config.toml")
claude_md = os.path.join(home, ".claude", "CLAUDE.md")

def atomic_write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    mode = None
    if os.path.exists(path):
        mode = os.stat(path).st_mode
    descriptor, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".pirten-")
    with os.fdopen(descriptor, "w", encoding="utf-8") as f:
        f.write(content)
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)

def has_handoff_rule(path):
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except Exception:
        return False
    return START in text or ("HANDOFF.md" in text and ("111 轮" in text or "78~80" in text or "75~78" in text))

def upsert_block(path, block):
    existing = ""
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            existing = f.read()
    pattern = re.compile(re.escape(START) + r"[\s\S]*?" + re.escape(END) + r"\n?", re.M)
    if pattern.search(existing):
        updated = pattern.sub(block, existing, count=1)
        action = "已更新"
    elif "HANDOFF.md" in existing and ("111 轮" in existing or "78~80" in existing or "75~78" in existing):
        print(f"✓ 跳过 {path}（检测到已手工配置 HANDOFF.md 交接规则，未覆盖）")
        return
    else:
        sep = "" if not existing.strip() else ("\n\n" if not existing.endswith("\n\n") else "")
        updated = (existing.rstrip() + sep + block) if existing.strip() else block
        action = "已写入"
    atomic_write(path, updated)
    print(f"✓ {action} {path}")

def remove_block(path):
    if not os.path.isfile(path):
        return
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        existing = f.read()
    pattern = re.compile(r"\n*" + re.escape(START) + r"[\s\S]*?" + re.escape(END) + r"\n*", re.M)
    if not pattern.search(existing):
        return
    cleaned = pattern.sub("\n", existing).strip()
    atomic_write(path, (cleaned + "\n") if cleaned else "")
    print(f"✓ 已从 {path} 移除托管的 Pirten 官方交接规则块")

def check_top_level_approvals_reviewer(cfg_path):
    if not os.path.isfile(cfg_path):
        return "missing-file"
    with open(cfg_path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    for line in lines:
        s = line.strip()
        if s.startswith("[") and not s.startswith("[["):
            break
        m = re.match(r'^approvals_reviewer\s*=\s*"([^"]+)"', s)
        if m:
            return f"set:{m.group(1)}"
    return "unset"

def ensure_top_level_approvals_reviewer(cfg_path):
    status = check_top_level_approvals_reviewer(cfg_path)
    if status == "set:user":
        print(f'✓ {cfg_path} 顶层已设置 approvals_reviewer = "user"')
        return
    if status == "missing-file":
        atomic_write(cfg_path, 'approvals_reviewer = "user"\n')
        os.chmod(cfg_path, 0o600)
        print(f'✓ 已新建 {cfg_path} 并设置 approvals_reviewer = "user"')
        return
    with open(cfg_path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines(keepends=True)
    out = []
    replaced = False
    inserted = False
    in_top = True
    for line in lines:
        s = line.strip()
        if in_top and s.startswith("["):
            if not replaced and not inserted:
                out.append('approvals_reviewer = "user"\n')
                inserted = True
            in_top = False
        if in_top and re.match(r'^approvals_reviewer\s*=', s):
            out.append('approvals_reviewer = "user"\n')
            replaced = True
            continue
        out.append(line)
    if in_top and not replaced and not inserted:
        if out and not out[-1].endswith("\n"):
            out[-1] += "\n"
        out.append('approvals_reviewer = "user"\n')
    atomic_write(cfg_path, "".join(out))
    print(f'✓ 已在 {cfg_path} 顶层写入 approvals_reviewer = "user"（停用 Pirten 未开放的 codex-auto-review）')

if mode_check:
    a_ok = has_handoff_rule(codex_agents)
    s_ok = has_handoff_rule(codex_skill)
    c_st = check_top_level_approvals_reviewer(codex_config)
    print(f"Codex 全局规则 (~/.codex/AGENTS.md): {'✓ 已配置交接规则' if a_ok else '✗ 未配置'}")
    print(f"Codex 官方 Skill (~/.codex/skills/session-handoff/SKILL.md): {'✓ 已安装' if s_ok else '✗ 未安装'}")
    if c_st == "set:user":
        print('Codex config.toml (approvals_reviewer): ✓ 已设为 "user"')
    else:
        print(f'Codex config.toml (approvals_reviewer): ⚠ 未设为 "user"（当前: {c_st}）')
    if os.path.isfile(claude_md):
        print(f"Claude 全局规则 (~/.claude/CLAUDE.md): {'✓ 已配置' if has_handoff_rule(claude_md) else '未配置'}")
    sys.exit(0)

if mode_remove:
    remove_block(codex_agents)
    remove_block(claude_md)
    for pdir in project_dirs:
        remove_block(os.path.join(pdir, "AGENTS.md"))
    if os.path.isfile(codex_skill):
        with open(codex_skill, "r", encoding="utf-8", errors="replace") as f:
            txt = f.read()
        if START in txt:
            os.remove(codex_skill)
            print(f"✓ 已移除托管的 {codex_skill}")
    sys.exit(0)

if os.environ.get("MAGPIE_PIRTEN_PROJECT_ONLY") == "1" and len(project_dirs) == 1:
    path = os.path.join(project_dirs[0], "AGENTS.md")
    if not has_handoff_rule(codex_agents) and not has_handoff_rule(path):
        if os.path.islink(path):
            sys.exit("无法写入符号链接")
        upsert_block(path, CODEX_BLOCK)
    sys.exit(0)

upsert_block(codex_agents, CODEX_BLOCK)
if os.path.isfile(codex_skill):
    with open(codex_skill, "r", encoding="utf-8", errors="replace") as f:
        cur_skill = f.read()
    if START in cur_skill:
        atomic_write(codex_skill, SKILL_CONTENT)
        print(f"✓ 已更新 {codex_skill}")
    else:
        print(f"✓ 跳过 {codex_skill}（已存在自定义 session-handoff skill，未覆盖）")
else:
    atomic_write(codex_skill, SKILL_CONTENT)
    print(f"✓ 已安装 {codex_skill}")

if with_claude:
    upsert_block(claude_md, CODEX_BLOCK)
for pdir in project_dirs:
    upsert_block(os.path.join(pdir, "AGENTS.md"), CODEX_BLOCK)

if fix_config:
    ensure_top_level_approvals_reviewer(codex_config)
else:
    c_st = check_top_level_approvals_reviewer(codex_config)
    if c_st != "set:user":
        print('提示: ~/.codex/config.toml 顶层尚未设置 approvals_reviewer = "user"，可加 --fix-config 自动补齐。')

print("完成：请新开会话或重启 Codex 使全局 AGENTS.md 与 session-handoff Skill 生效。")
print("新会话续接开场白：请先阅读项目根目录的 HANDOFF.md，核对当前代码与进度后，直接从「下一步」继续完成剩余任务。")
PY
}

clear_provider_headers() {
  local pid="$1"
  "$MAGPIE_BIN" provider set "$pid" \
    'header.Session-Id=' \
    'header.Session_id=' \
    'header.Conversation_id=' \
    'header.Thread-Id=' \
    'header.X-Codex-Session-Id=' \
    'header.X-Client-Request-Id=' \
    'header.X-Codex-Window-Id=' \
    'header.X-Codex-Turn-Metadata='
  echo "✓ 已清理供应商 ${pid} 的 8 个会话轮换请求头。"
}

clean_synced_headers_only() {
  local verbose="${1:-0}"
  python3 - "$MAGPIE_BIN" "$MAGPIE_CFG_DIR" "$verbose" <<'PY'
import json, os, subprocess, sys

magpie_bin, cfg_dir, verbose = sys.argv[1:4]
prov_file = os.path.join(cfg_dir, "providers.json")
if not os.path.isfile(prov_file):
    if verbose == "1":
        print("✓ 未发现旧版会话轮换请求头残留。")
    sys.exit(0)

EXPECTED_HEADERS = {
    "Session-Id": "${threadId}",
    "Session_id": "${threadId}",
    "Conversation_id": "${threadId}",
    "Thread-Id": "${threadId}",
    "X-Codex-Session-Id": "${threadId}",
    "X-Client-Request-Id": "${threadId}",
    "X-Codex-Window-Id": "${threadId}:0",
    "X-Codex-Turn-Metadata": '{"session_id":"${threadId}","thread_id":"${threadId}","window_id":"${threadId}:0"}',
}
EXPECTED_CI = {k.lower(): v for k, v in EXPECTED_HEADERS.items()}

try:
    with open(prov_file, "r", encoding="utf-8") as f:
        pdata = json.load(f)
    raw_provs = pdata.get("providers") if isinstance(pdata, dict) else pdata
    items = []
    if isinstance(raw_provs, list):
        items = [x for x in raw_provs if isinstance(x, dict)]
    elif isinstance(raw_provs, dict):
        for k, v in raw_provs.items():
            if isinstance(v, dict):
                item = dict(v)
                item.setdefault("id", k)
                items.append(item)
    cleaned = False
    for item in items:
        pid = str(item.get("id") or "").strip()
        hdrs = item.get("headers") if isinstance(item.get("headers"), dict) else {}
        if not pid or not hdrs:
            continue
        args = []
        for hk, hv in hdrs.items():
            if isinstance(hk, str) and EXPECTED_CI.get(hk.lower()) == hv:
                args.append(f"header.{hk}=")
        if args:
            subprocess.run([magpie_bin, "provider", "set", pid, *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if verbose == "1":
                print(f"✓ 已清理供应商 {pid} 残留的 {len(args)} 个旧版会话轮换请求头。")
            cleaned = True
    if verbose == "1" and not cleaned:
        print("✓ 未发现旧版会话轮换请求头残留。")
except Exception:
    pass
PY
}

clean_magpie_traces() {
  python3 - "$MAGPIE_CFG_DIR" "$PLUGIN_DIR" "$PLUGIN_NAME" "$LEGACY_PLUGIN_NAME" <<'PY'
import json, os, shutil, sys

cfg_dir, plugin_dir, plugin_name, legacy_name = sys.argv[1:5]
names = (plugin_name, legacy_name)

def matches(spec: str) -> bool:
    if not isinstance(spec, str):
        return False
    s = spec.rstrip("/")
    if s == plugin_dir.rstrip("/"):
        return True
    base = s.split("#", 1)[0].split("@", 1)[0].rstrip("/")
    return any(base == n or base.endswith("/" + n) for n in names)

for fname in ("plugins.json", "plugins.json.bak", "plugin-loaded.json"):
    fpath = os.path.join(cfg_dir, fname)
    if not os.path.isfile(fpath):
        continue
    try:
        with open(fpath, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("plugins"), list):
            before = len(data["plugins"])
            data["plugins"] = [
                p for p in data["plugins"]
                if not (isinstance(p, dict) and matches(p.get("spec", "")))
            ]
            if len(data["plugins"]) != before:
                tmp = fpath + ".tmp-clean"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                    f.write("\n")
                os.replace(tmp, fpath)
    except Exception:
        pass

icons_path = os.path.join(cfg_dir, "plugin-icons.json")
if os.path.isfile(icons_path):
    try:
        with open(icons_path, "r", encoding="utf-8") as f:
            icons = json.load(f)
        if isinstance(icons, dict):
            keys_to_drop = [k for k in icons if matches(k) or any(n in k for n in names)]
            if keys_to_drop:
                for k in keys_to_drop:
                    icons.pop(k, None)
                tmp = icons_path + ".tmp-clean"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(icons, f, ensure_ascii=False, indent=2)
                    f.write("\n")
                os.replace(tmp, icons_path)
    except Exception:
        pass

for extra in (
    os.path.join(cfg_dir, "plugins", "node_modules", plugin_name),
    os.path.join(cfg_dir, "local-plugins", plugin_name),
    os.path.join(cfg_dir, "plugins", "node_modules", legacy_name),
    os.path.join(cfg_dir, "local-plugins", legacy_name),
):
    if os.path.exists(extra):
        shutil.rmtree(extra, ignore_errors=True)
PY
}

cmd="${1:-status}"
case "$cmd" in
  install)
    "$MAGPIE_BIN" plugin add "$PLUGIN_DIR"
    target="$(resolve_plugin_spec)"
    "$MAGPIE_BIN" plugin on "$target" >/dev/null 2>&1 || true
    echo "✓ 已安装并启用百轮守护 (${PLUGIN_NAME})，网关已热加载生效（无需重启 Magpie 或 Codex）。"
    ;;
  enable|on)
    target="$(resolve_plugin_spec)"
    "$MAGPIE_BIN" plugin on "$target"
    ;;
  disable|off)
    target="$(resolve_plugin_spec)"
    "$MAGPIE_BIN" plugin off "$target"
    ;;
  mode)
    target_mode="${2:-checkpoint}"
    if [ "$target_mode" != "checkpoint" ] && [ "$target_mode" != "handoff" ]; then
      echo "模式仅支持 checkpoint 或 handoff" >&2
      exit 1
    fi
    max_t="${3:-85}"
    keep_t="${4:-}"
    target="$(resolve_plugin_spec)"
    python3 - "$MAGPIE_BIN" "$target" "$target_mode" "$max_t" "$keep_t" <<'PY'
import json, subprocess, sys
magpie_bin, name, mode, max_t, keep_t = sys.argv[1:6]
opts = json.loads(subprocess.check_output([magpie_bin, "plugin", "options", name], text=True)) or {}
opts.update(mode=mode, maxTurns=int(max_t))
if keep_t:
    opts["keepRecentTurns" if mode == "checkpoint" else "handoffKeepTurns"] = int(keep_t)
subprocess.run([magpie_bin, "plugin", "options", name, json.dumps(opts, ensure_ascii=False)], check=True)
PY
    ;;
  sync-headers)
    echo "✗ sync-headers 已在 v1.3.12 移除（Pirten 官方不建议篡改会话请求头）。" >&2
    echo "  如旧版曾同步过轮换请求头，请执行 ./ctl.sh clear-headers 清理。" >&2
    exit 1
    ;;
  clear-headers)
    shift || true
    if [ "$#" -gt 0 ]; then
      for pid in "$@"; do
        clear_provider_headers "$pid"
      done
    else
      clean_synced_headers_only 1
    fi
    ;;
  pirten-handoff)
    shift || true
    run_pirten_handoff "$@"
    ;;
  status)
    python3 - "$MAGPIE_BIN" "$PLUGIN_DIR" "$PLUGIN_NAME" "$LEGACY_PLUGIN_NAME" "$MAGPIE_CFG_DIR" <<'PY'
import json, os, subprocess, sys
magpie_bin, plugin_dir, plugin_name, legacy_name, cfg_dir = sys.argv[1:6]
out = subprocess.check_output([magpie_bin, "plugin", "list", "--json"], text=True)
data = json.loads(out)
found = None
for p in data.get("plugins") or []:
    spec = str(p.get("spec", ""))
    s = spec.rstrip("/")
    base = s.split("#", 1)[0].split("@", 1)[0].rstrip("/")
    if (
        s == plugin_dir.rstrip("/")
        or base == plugin_name
        or base == legacy_name
        or base.endswith("/" + plugin_name)
        or base.endswith("/" + legacy_name)
    ):
        found = p
        break
if not found:
    print("状态: 未安装")
    sys.exit(0)
spec = found["spec"]
mw = (data.get("middleware") or {}).get(spec)
is_on = not found.get("off", False)
print(f"插件标识: {spec}")
print(f"运行状态: {'已启用 (ON)' if is_on else '已关闭 (OFF)'}")
if mw:
    print(f"挂载钩子: {', '.join(mw.get('hooks', []))}")
    print(f"调用统计: 累计触发检查 {mw.get('calls', 0)} 次 · 平均耗时 {mw.get('avgMicros', 0)} μs · 失败 {mw.get('failures', 0)} 次")
opts = found.get("options") or {
    "mode": "checkpoint (默认)",
    "maxTurns": 85,
    "keepRecentTurns": 30,
    "pirtenGuardEnabled": True,
    "pirtenRedactionEnabled": True,
    "pirtenOutputLimitEnabled": True,
    "tokenProviders": ["openminds"],
    "providers": [],
}
print(f"当前配置: {json.dumps(opts, ensure_ascii=False)}")

EXPECTED_HEADERS = {
    "Session-Id": "${threadId}",
    "Session_id": "${threadId}",
    "Conversation_id": "${threadId}",
    "Thread-Id": "${threadId}",
    "X-Codex-Session-Id": "${threadId}",
    "X-Client-Request-Id": "${threadId}",
    "X-Codex-Window-Id": "${threadId}:0",
    "X-Codex-Turn-Metadata": '{"session_id":"${threadId}","thread_id":"${threadId}","window_id":"${threadId}:0"}',
}
pirten_guard = opts.get("pirtenGuardEnabled")
if pirten_guard is None:
    pirten_guard = opts.get("callGuardEnabled", True)
pirten_guard = pirten_guard is not False
providers = [str(p).strip().lower() for p in (opts.get("providers") or []) if isinstance(p, str)]
pirten_selected = "*" in providers or "pirten" in providers
prov_file = os.path.join(cfg_dir, "providers.json")
residual = []
if os.path.isfile(prov_file):
    try:
        with open(prov_file, "r", encoding="utf-8") as f:
            pdata = json.load(f)
        raw_provs = pdata.get("providers") if isinstance(pdata, dict) else pdata
        items = []
        if isinstance(raw_provs, list):
            items = [x for x in raw_provs if isinstance(x, dict)]
        elif isinstance(raw_provs, dict):
            for k, item in raw_provs.items():
                if isinstance(item, dict):
                    entry = dict(item)
                    entry.setdefault("id", k)
                    items.append(entry)
        total = len(EXPECTED_HEADERS)
        for item in items:
            pid = str(item.get("id") or "").strip()
            hdrs = item.get("headers") if isinstance(item.get("headers"), dict) else {}
            hdrs_ci = {k.lower(): v for k, v in hdrs.items() if isinstance(k, str)}
            matched = sum(1 for hk, hv in EXPECTED_HEADERS.items() if hdrs_ci.get(hk.lower()) == hv)
            if pid and matched > 0:
                residual.append(f"{pid} ({matched}/{total})")
    except Exception:
        pass
if residual:
    print("旧请求头残留: ⚠ " + "、".join(residual) + "，请执行 ./ctl.sh clear-headers 清理")
elif pirten_selected and pirten_guard:
    red = "开" if opts.get("pirtenRedactionEnabled", True) is not False else "关"
    out_lim = "开" if opts.get("pirtenOutputLimitEnabled", True) is not False else "关"
    print(f"Pirten 状态: ✓ 合规保护已启用（不折叠/不轮换/无旧请求头残留；脱敏={red}，65535输出上限={out_lim}）")
else:
    print("Pirten 状态: 未启用（无旧请求头残留）")

if pirten_selected:
    home = os.path.expanduser("~")
    agents_path = os.path.join(home, ".codex", "AGENTS.md")
    skill_path = os.path.join(home, ".codex", "skills", "session-handoff", "SKILL.md")
    cfg_path = os.path.join(home, ".codex", "config.toml")
    def _has_rule(path):
        if not os.path.isfile(path):
            return False
        try:
            txt = open(path, "r", encoding="utf-8", errors="replace").read()
            return "magpie-turn-guard:pirten-handoff:start" in txt or ("HANDOFF.md" in txt and ("111 轮" in txt or "78~80" in txt or "75~78" in txt))
        except Exception:
            return False
    has_agents = _has_rule(agents_path)
    has_skill = _has_rule(skill_path)
    has_reviewer = False
    if os.path.isfile(cfg_path):
        try:
            for line in open(cfg_path, "r", encoding="utf-8", errors="replace"):
                s = line.strip()
                if s.startswith("["):
                    break
                if s.replace(" ", "") == 'approvals_reviewer="user"':
                    has_reviewer = True
                    break
        except Exception:
            pass
    if has_agents and has_skill and has_reviewer:
        print('Pirten 官方交接: ✓ 已就绪（~/.codex/AGENTS.md + session-handoff Skill + approvals_reviewer="user"）')
    else:
        missing = []
        if not has_agents:
            missing.append("~/.codex/AGENTS.md")
        if not has_skill:
            missing.append("session-handoff Skill")
        if not has_reviewer:
            missing.append('approvals_reviewer="user"')
        print("Pirten 官方交接: ⚠ 尚未完整配置（缺少: " + "、".join(missing) + "），建议执行 ./ctl.sh pirten-handoff --fix-config")
PY
    ;;
  pack)
    python3 - "$PLUGIN_DIR" "$PLUGIN_NAME" "${2:-}" <<'PY'
import json, os, sys, zipfile

plugin_dir, plugin_name, output = sys.argv[1:4]
with open(os.path.join(plugin_dir, "package.json"), encoding="utf-8") as manifest:
    version = json.load(manifest)["version"]
out_zip = os.path.abspath(output or os.path.join(os.path.dirname(plugin_dir), f"{plugin_name}-v{version}.zip"))
SKIP_NAMES = {".DS_Store", "Thumbs.db", ".git", "node_modules", "dist", "__pycache__"}
SKIP_EXTS = {".zip", ".tgz", ".log"}

os.makedirs(os.path.dirname(out_zip), exist_ok=True)
count = 0
with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for root, dirs, files in os.walk(plugin_dir):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_NAMES and not d.startswith("."))
        for fname in sorted(files):
            if fname in ("session.css", "listener.css") or fname.endswith(".tmp"):
                continue
            if fname in SKIP_NAMES or any(fname.endswith(ext) for ext in SKIP_EXTS):
                continue
            if fname.startswith(".") and fname != ".gitignore":
                continue
            full_path = os.path.join(root, fname)
            if os.path.abspath(full_path) == out_zip:
                continue
            rel_path = os.path.relpath(full_path, plugin_dir)
            arcname = os.path.join(plugin_name, rel_path)
            zf.write(full_path, arcname)
            count += 1
print(f"✓ 已打包 {count} 个文件 -> {out_zip}")
PY
    ;;
  uninstall|rm|remove)
    purge="${2:-}"
    clean_synced_headers_only
    target="$(resolve_plugin_spec)"
    "$MAGPIE_BIN" plugin rm "$target" >/dev/null 2>&1 || "$MAGPIE_BIN" plugin rm "$PLUGIN_NAME" >/dev/null 2>&1 || "$MAGPIE_BIN" plugin rm "$LEGACY_PLUGIN_NAME" >/dev/null 2>&1 || "$MAGPIE_BIN" plugin rm "$PLUGIN_DIR" >/dev/null 2>&1 || true
    clean_magpie_traces
    echo "✓ 已从 Magpie 卸载 ${PLUGIN_NAME}，并清理全部配置、备份引用与缓存记录（无任何残留）。"
    if [ "$purge" = "--purge" ]; then
      python3 - "$PLUGIN_DIR" <<'PY'
import shutil, sys
shutil.rmtree(sys.argv[1], ignore_errors=True)
PY
      echo "✓ 已连同插件目录 ${PLUGIN_DIR} 彻底删除。"
    else
      echo "提示: 插件源码目录仍保留在 ${PLUGIN_DIR} 以便日后重装；如需连源码目录一起删除，请加 --purge。"
    fi
    ;;
  -h|--help|help)
    usage
    ;;
  *)
    echo "未知命令: $cmd" >&2
    usage >&2
    exit 1
    ;;
esac
