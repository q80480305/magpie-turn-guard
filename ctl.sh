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
  ./ctl.sh pirten-auto [项目目录]  等待一次 Pirten 交接，自动新建 Codex 独立对话续跑
  ./ctl.sh install               安装并启用插件（零侵入热加载，无需重启）
  ./ctl.sh enable  | on          启用插件
  ./ctl.sh disable | off         关闭插件（保留已存参数）
  ./ctl.sh status                查看插件当前状态与网关调用统计
  ./ctl.sh mode <checkpoint|handoff> [maxTurns] [keepTurns]
                                 快捷切换「锚点摘要压缩 (checkpoint)」或「轻量新会话交接 (handoff)」
  ./ctl.sh clear-headers [供应商ID...]
                                 清理旧版写入的 8 个会话轮换请求头模板（省略供应商 ID 时自动清理所有残留）
  ./ctl.sh pirten-handoff [--fix-config] [--claude] [--project [目录]] [--check] [--remove]
                                 安装/检查 Pirten 85% 交接预警与 HANDOFF.md 规则
                                 GPT 111 轮 / 119 次调用 / 340K 输入，Gemini 119 轮 / 119 次调用 / 850K 输入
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
  "$(pirten_python)" -I -B "$PLUGIN_DIR/pirten-rules.py" "$@"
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
    "maxBodyKiB": 1024,
    "providerBodyKiB": {},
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
    sys.stdout.flush()
    subprocess.run(["bash", os.path.join(plugin_dir, "ctl.sh"), "pirten-handoff", "--check"], check=True)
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
            if fname in ("session.css", "listener.css") or fname.endswith(".tmp") or (
                    fname.startswith("HANDOFF.") and fname.endswith(".md")):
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
