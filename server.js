import { spawn } from 'node:child_process'
import { homedir } from 'node:os'
import { delimiter, isAbsolute, join, parse } from 'node:path'
import { fileURLToPath } from 'node:url'
import { createInterface } from 'node:readline'
import { publish } from './snapshot.js'

const discovery = Symbol('project discovery')
const workers = new Map()
const restartDelays = [2000, 5000, 15000, 30000, 60000]
let lastResult = 0
let resultTime = 0
let heartbeat

function listenerStatus(result) {
  if (result) {
    lastResult = result
    resultTime = Date.now()
  }
  let total = 0
  let ready = 0
  let interrupted = 0
  let latest
  for (const [key, watcher] of workers) {
    interrupted = Math.max(interrupted, watcher.interrupted || 0)
    if (key === discovery) continue
    total++
    if (watcher.ready) ready++
    if (watcher.metrics && (!latest || watcher.metrics.recorded > latest.recorded)) latest = watcher.metrics
  }
  // Restarting is a live worker state. Retiring a project must clear it without losing the last result.
  const recovering = interrupted > 0 && interrupted >= resultTime && lastResult !== 5
  const probe = workers.get(discovery)
  publish('listener', { ...latest, ready, total, discovery: probe?.status || 0, unmatched: probe?.unmatched || 0,
    trustProtected: probe?.protected || 0,
    result: recovering ? 8 : lastResult, resultTime: recovering ? interrupted : resultTime, heartbeat: Date.now() })
}

function markReady(entry) {
  entry.ready = true
  entry.interrupted = 0
}

function watcherMessage(entry, line) {
  if (/^PIRTEN_COUNT \d+ \d+ \d+ \d+(?: (?:250000|400000|1000000)(?: \d+)?)?$/.test(line)) {
    const [, recorded, counted, inputTokens, outstanding, reportedLimit, assistantTurns = -1] = line.split(' ').map(Number)
    // An experimental GPT watcher may still report 400K. Older ones omitted the limit.
    const inputLimit = reportedLimit === 1000000 ? 1000000 : 250000
    entry.metrics = { recorded, counted, inputTokens, outstanding, inputLimit, assistantTurns }
    listenerStatus()
    return
  }
  if (/^PIRTEN_RESULT (9|1[0-6])$/.test(line)) {
    const code = Number(line.split(' ')[1])
    const notice = code === 9 ? 'Pirten 已达会话上限，正在应急续接'
      : code === 10 ? '已到限，正在等待工具返回，收到结果后自动核对续接'
      : code === 14 ? 'Pirten 触发 429 限流，正在退避自动重试'
      : code === 15 ? 'Pirten 持续 429 限流未恢复，已停止自动重试'
      : code === 16 ? '上次 Pirten 续接有工具未返回，请核对原会话'
      : 'Pirten 已达会话上限，请在会话健康面板核对原因'
    console.log(entry.label, notice)
    listenerStatus(code)
    return
  }
  console.log(entry.label, line)
  if (line.includes('已开始监听')) {
    markReady(entry)
    listenerStatus()
  } else if (line.startsWith('新会话 ')) {
    entry.metrics = null
    listenerStatus()
  } else if (line.includes('续跑结束')) listenerStatus(1)
  else if (line.includes('已请求打开 Codex')) listenerStatus(2)
  else if (line.includes('启动失败')) listenerStatus(3)
  else if (line.includes('待核对')) listenerStatus(4)
  else if (line.includes('交接记录损坏')) listenerStatus(5)
  else if (line.includes('正在创建新的') || line.includes('正在重试续接') || line.includes('仍在运行')) listenerStatus(6)
  else if (line.includes('未匹配到有效')) listenerStatus(7)
}

function stopWorker(key) {
  const entry = workers.get(key)
  workers.delete(key)
  clearTimeout(entry.restart)
  entry.child?.stdin.end()
}

function discoveryMessage(entry, line) {
  // This private stream carries paths. Never forward it to logs or snapshots.
  let data
  try {
    data = JSON.parse(line)
  } catch {
    return
  }
  if (![1, 2, 3].includes(data?.status) || !Array.isArray(data.projects)) return
  const selected = new Map()
  for (const pair of data.projects) {
    if (!Array.isArray(pair)) continue
    const [path, since] = pair
    if (typeof path === 'string' && isAbsolute(path) && path !== parse(path).root && Number.isSafeInteger(since)) {
      selected.set(path, Math.max(entry.since, since))
    }
  }
  markReady(entry)
  entry.status = data.status
  entry.protected = data.status === 1 && Number.isSafeInteger(data.protected) && data.protected > 0
    ? data.protected : 0
  entry.unmatched = data.status === 1 && Number.isSafeInteger(data.unmatched) && data.unmatched > 0
    ? data.unmatched : 0
  for (const key of workers.keys()) {
    if (key !== discovery && !selected.has(key)) stopWorker(key)
  }
  for (const [project, since] of selected) {
    if (!workers.has(project)) addWorker(project, entry.desktop, since)
  }
  listenerStatus()
}

function addWorker(project, desktop, since) {
  const label = project === discovery ? '[magpie-turn-guard] 项目识别' : '[magpie-turn-guard] Pirten'
  const entry = { label, desktop, since, ready: false, failures: 0 }
  workers.set(project, entry)
  startWatcher(project, entry)
}

function startWatcher(project, entry) {
  const extra = process.platform === 'win32' ? [] : ['/opt/homebrew/bin', '/usr/local/bin', '/usr/bin', '/bin', join(homedir(), '.local/bin'),
    '/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS', '/Applications/Codex.app/Contents/Resources']
  const script = fileURLToPath(new URL('./pirten-auto.py', import.meta.url))
  const args = ['-I', '-u', script, '--watch-since-ms', String(entry.since)]
  if (project === discovery) args.push('--discover')
  else {
    args.push('--managed')
    if (entry.desktop) args.push(entry.desktop)
    args.push(project)
  }
  // Windows 安装的 Python 通常是 python.exe，而不是 python3。
  const python = process.env.MAGPIE_PIRTEN_PYTHON || (process.platform === 'win32' ? 'python' : 'python3')
  const started = Date.now()
  let child
  try {
    child = spawn(python, args, {
      cwd: homedir(), env: { ...process.env, PATH: [process.env.PATH, ...extra].filter(Boolean).join(delimiter) },
      stdio: ['pipe', 'pipe', 'ignore'],
    })
  } catch {
    restartWatcher(project, entry)
    return
  }
  entry.child = child
  child.stdout.setEncoding('utf8')
  createInterface({ input: child.stdout }).on('line', line => {
    if (workers.get(project) !== entry || entry.child !== child) return
    if (project === discovery) discoveryMessage(entry, line)
    else watcherMessage(entry, line)
  })
  child.once('error', () => console.error(entry.label, '启动失败，请检查 Python 3 和 Codex CLI'))
  child.once('close', () => {
    if (workers.get(project) !== entry) return
    if (entry.ready && Date.now() - started >= 60000) {
      entry.failures = 0
      if (project !== discovery) entry.since = started
    }
    restartWatcher(project, entry)
  })
}

function restartWatcher(project, entry) {
  entry.child = null
  entry.ready = false
  entry.status = 0
  entry.unmatched = 0
  entry.protected = 0
  const delay = restartDelays[Math.min(entry.failures++, restartDelays.length - 1)]
  entry.interrupted = Date.now()
  listenerStatus()
  console.error(entry.label, '自动续跑监听退出，' + delay / 1000 + ' 秒后自动重启')
  entry.restart = setTimeout(() => {
    if (workers.get(project) === entry) startWatcher(project, entry)
  }, delay)
  entry.restart.unref()
}

export default async function turnGuard(input, options = {}) {
  const enabled = options?.pirtenAutoEnabled === true && options.enabled !== false && options.mode !== 'paused' &&
    options.pirtenGuardEnabled !== false && Array.isArray(options.providers) &&
    options.providers.some(id => typeof id === 'string' && ['pirten', '*'].includes(id.trim().toLowerCase()))
  const desktop = options?.pirtenDesktop !== true ? null : options.pirtenDesktopAuto === true ? '--show-thread' : '--desktop'
  if (enabled && workers.get(discovery)?.desktop === desktop) return {}
  for (const key of workers.keys()) stopWorker(key)
  clearInterval(heartbeat)
  lastResult = resultTime = 0
  if (enabled) {
    addWorker(discovery, desktop, Date.now())
    heartbeat = setInterval(listenerStatus, 30000)
    heartbeat.unref()
  }
  listenerStatus()
  return {}
}
