const DEFAULTS = {
  enabled: true,
  turnGuardEnabled: true,
  openMindsEnabled: true,
  pirtenGuardEnabled: true,
  pirtenAliases: [],
  pirtenAutoEnabled: false,
  pirtenDesktop: false,
  pirtenDesktopAuto: false,
  tokenProviders: ["openminds"],
  mode: "checkpoint",
  maxTurns: 85,
  keepRecentTurns: 30,
  handoffKeepTurns: 12,
  openMindsTokenBudget: 260000,
  openMindsFoldStep: 50000,
  maxBodyKiB: 1024,
  providerBodyKiB: {},
  pirtenRedactionEnabled: true,
  pirtenOutputLimitEnabled: true,
  providers: [],
  hostPatterns: [],
  rotateCacheKey: true,
  maxDigestChars: 18000,
  logCompactions: true,
}

const LEGACY_OPTION_KEYS = [
  "callGuardEnabled",
  "callProviders",
  "callPolicyVersion",
  "callRotateMinutes",
  "callRotateTurns",
  "pirtenComplianceMode",
  "pirtenQualityAssistEnabled",
  "callFoldEnabled",
  "callFoldMaxTurns",
  "callFoldKeepTurns",
  "callFoldTokenBudget",
]

const MIN_SAVE_INTERVAL_MS = 1150
const INPUT_DEBOUNCE_MS = 650
const PIRTEN_SETUP_CMD = "./ctl.sh pirten-handoff --fix-config"
const PIRTEN_RESUME_PROMPT = "请先阅读项目根目录的 HANDOFF.md，核对当前代码与进度后，直接从「下一步」继续完成剩余任务。"

let knownProviders = []
let tokenProviders = new Set()
let currentMaxDigestChars = DEFAULTS.maxDigestChars
let lastSaveAt = 0
let saveTimer = null
let saveInFlight = false
let pendingReason = ""
let pendingNormalize = false
let lastSavedSerialized = ""
let toastTimer = null
let badgeTimer = null
let pirtenCopyTimer = null

function parseList(str, fallback = null) {
  const seen = new Set()
  const arr = []
  String(str || "")
    .split(/[,，\n]+/)
    .map((s) => s.trim())
    .filter(Boolean)
    .forEach((item) => {
      const key = item.toLowerCase()
      if (!seen.has(key)) {
        seen.add(key)
        arr.push(item)
      }
    })
  return arr.length || fallback === null ? arr : fallback
}

function normalizeHostPattern(raw) {
  let s = String(raw || "").trim().toLowerCase()
  if (!s) return ""
  s = s.replace(/^https?:\/\//, "")
  s = s.replace(/[/?#].*$/, "")
  s = s.replace(/^\*\./, "")
  return s.trim()
}

function isDomainLike(str) {
  const s = normalizeHostPattern(str)
  if (!s || /\s/.test(s)) return false
  const host = s.split(":")[0]
  return /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$/i.test(host)
}

function extractProviderHosts(provider) {
  if (!provider || typeof provider !== "object") return []
  const hosts = []
  const push = (val) => {
    const h = normalizeHostPattern(val)
    if (h && !hosts.includes(h)) hosts.push(h)
  }

  const candidates = [
    provider.origin,
    provider.host,
    provider.hostname,
    provider.url,
    provider.baseUrl,
    provider.baseURL,
    provider.responses,
    provider.chat,
    provider.anthropic,
    provider.gemini,
    provider.website,
  ]
  for (let i = 0; i < candidates.length; i++) {
    if (typeof candidates[i] === "string" && candidates[i].trim()) {
      push(candidates[i])
    }
  }

  if (typeof provider.name === "string" && isDomainLike(provider.name)) {
    push(provider.name)
  }

  const pid = typeof provider.id === "string" ? provider.id.trim().toLowerCase() : ""
  if (pid && isDomainLike(pid)) {
    push(pid)
  }

  return hosts
}

function syncHostsForProviderToggle(provider, selectedNow, activeProviderIds) {
  const hosts = extractProviderHosts(provider)
  if (!hosts.length) return
  const hostsInput = document.getElementById("hosts-input")
  const currentHosts = parseList(hostsInput.value)
  const currentNorm = new Set(currentHosts.map(normalizeHostPattern).filter(Boolean))

  if (selectedNow) {
    hosts.forEach((h) => {
      if (!currentNorm.has(h)) {
        currentHosts.push(h)
        currentNorm.add(h)
      }
    })
    hostsInput.value = currentHosts.join(", ")
    return
  }

  const stillCovered = new Set()
  knownProviders.forEach((item) => {
    if (!item || !item.id) return
    const idLower = item.id.trim().toLowerCase()
    if (!activeProviderIds.has("*") && !activeProviderIds.has(idLower)) return
    extractProviderHosts(item).forEach((h) => stillCovered.add(h))
  })

  const toRemove = new Set(hosts.filter((h) => !stillCovered.has(h)))
  if (!toRemove.size) return
  const nextHosts = currentHosts.filter((item) => !toRemove.has(normalizeHostPattern(item)))
  hostsInput.value = nextHosts.join(", ")
}

function setBadgeState(kind, text, autoResetMs = 0) {
  const badge = document.getElementById("autosave-badge")
  if (!badge) return
  if (badgeTimer) {
    clearTimeout(badgeTimer)
    badgeTimer = null
  }
  badge.textContent = text
  badge.className = kind ? `autosave-badge is-${kind}` : "autosave-badge"
  if (autoResetMs > 0) {
    badgeTimer = setTimeout(() => {
      badge.textContent = "更改自动保存"
      badge.className = "autosave-badge"
      badgeTimer = null
    }, autoResetMs)
  }
}

function syncModeUI() {
  const enabled = document.getElementById("enabled-toggle").checked
  const pill = document.getElementById("status-pill")
  pill.textContent = enabled ? "已启用" : "已暂停"
  pill.className = enabled ? "pill pill-on" : "pill pill-off"

  const selectedRadio = document.querySelector('input[name="mode"]:checked')
  const mode = selectedRadio ? selectedRadio.value : "checkpoint"
  document.querySelectorAll(".mode-card").forEach((card) => {
    card.classList.toggle("active", card.dataset.mode === mode)
  })
  document.getElementById("keep-checkpoint-wrap").hidden = mode !== "checkpoint"
  document.getElementById("keep-handoff-wrap").hidden = mode !== "handoff"

  const maxTurns = Math.max(20, Math.min(98, parseInt(document.getElementById("max-turns").value, 10) || 85))
  const keepTurns = Math.max(4, Math.min(maxTurns - 5, parseInt(document.getElementById("keep-recent").value, 10) || 30))
  const stride = Math.max(5, maxTurns - keepTurns)
  document.getElementById("keep-recent").max = maxTurns - 5
  document.getElementById("handoff-keep").max = maxTurns - 5
  document.getElementById("stride-hint").textContent =
    `每次折叠 ${stride} 轮，保留至少 ${keepTurns} 轮完整上下文。`
  const budget = tokenSetting("token-budget", DEFAULTS.openMindsTokenBudget)
  document.getElementById("token-hint").textContent =
    `以 OpenMinds 的 32 万上限为例，预留 ${(320000 - budget) / 10000} 万 token。`
}

function tokenSetting(id, fallback) {
  const input = document.getElementById(id)
  if (!input.value) return fallback
  return Math.min(Number(input.max), Math.max(Number(input.min), Number(input.value))) * 10000
}

function validBodyKiB(value) {
  return Number.isSafeInteger(value) && value >= 0 && value <= 1048576
}

function bodyBudgets() {
  const field = document.getElementById("body-kib")
  const maxBodyKiB = field.value === "" ? DEFAULTS.maxBodyKiB : Number(field.value)
  if (field.validity?.badInput || !validBodyKiB(maxBodyKiB)) return null
  const overrides = new Map()
  for (const entry of parseList(document.getElementById("provider-body-kib").value)) {
    const match = /^([a-z0-9_.-]+)\s*=\s*(\d+)$/i.exec(entry)
    if (!match || !validBodyKiB(Number(match[2]))) return null
    const id = match[1].toLowerCase()
    if (overrides.has(id)) return null
    overrides.set(id, Number(match[2]))
  }
  return { maxBodyKiB, providerBodyKiB: Object.fromEntries(overrides) }
}

function pirtenAliases() {
  return parseList(document.getElementById("pirten-aliases").value)
    .map(id => id.toLowerCase()).filter(id => id !== "pirten" && /^[a-z0-9_.-]+$/.test(id))
}

function getProviderPolicy(provider, aliases) {
  const key = provider.id.toLowerCase()
  if (key === "pirten" || aliases.includes(key)) return "pirten"
  // Match the gateway's isXingchi check even when an old token selection exists.
  if (/^xingchi(?:api)?(?:-\d+)?$/.test(key) || provider.name === "星驰") return "xingchi"
  const endpoints = [key, provider.origin, provider.host, provider.hostname, provider.baseUrl, provider.baseURL,
    provider.url, provider.responses, provider.chat, provider.anthropic]
  if (endpoints.some(value => /^(?:[a-z0-9-]+\.)*xingchiapi\.com\.?(?::\d+)?$/.test(normalizeHostPattern(value)))) return "xingchi"
  if (tokenProviders.has(key)) return "token"
  return "turn"
}

function selectProvider(provider, targetPolicy, selected, choices) {
  const field = document.getElementById("providers-input")
  const key = provider.id.toLowerCase()
  let ids = parseList(field.value)
  const active = ids.includes("*") || ids.some(id => id.toLowerCase() === key)
  if (selected) {
    if (ids.includes("*")) ids = choices.map(item => item.id)
    ids = ids.filter(id => id.toLowerCase() !== key)
  } else {
    if (!active) ids.push(provider.id)
    if (key !== "pirten") {
      tokenProviders.delete(key)
      if (targetPolicy === "token") tokenProviders.add(key)
    }
  }
  field.value = ids.join(", ")
  if (selected || !active) {
    syncHostsForProviderToggle(provider, !selected, new Set(ids.map(id => id.toLowerCase())))
  }
  renderProviderChips()
  const policyLabel = {
    token: "按 token 压缩",
    turn: "按轮数压缩",
    xingchi: "星驰交接提醒",
    pirten: "Pirten 合规保护",
  }[targetPolicy]
  const reason = selected
    ? `已移除 ${provider.id}`
    : targetPolicy === "pirten"
      ? "已启用 Pirten 合规保护"
      : `${provider.id} 已设为${policyLabel}`
  scheduleSave({ immediate: true, reason })
}

function renderProviderChips() {
  const ids = parseList(document.getElementById("providers-input").value)
  const active = new Set(ids.map(id => id.toLowerCase()))
  const byId = new Map()
  for (const provider of knownProviders) {
    if (!provider || typeof provider.id !== "string") continue
    const id = provider.id.trim()
    if (id && id !== "*") byId.set(id.toLowerCase(), { ...provider, id })
  }
  const aliases = pirtenAliases()
  for (const id of [...ids, "pirten", ...aliases]) {
    if (id !== "*" && !byId.has(id.toLowerCase())) byId.set(id.toLowerCase(), { id })
  }
  const allChoices = Array.from(byId.values())
  for (const provider of allChoices) provider.policy = getProviderPolicy(provider, aliases)
  const foldingChoices = allChoices.filter(provider => provider.policy === "token" || provider.policy === "turn")
  const xingchiChoices = allChoices.filter(provider => provider.policy === "xingchi")
  document.getElementById("xingchi-policy").hidden = xingchiChoices.length === 0
  const pirtenChoices = ["pirten", ...aliases].map(id => byId.get(id))
  const groups = [
    { policy: "token", boxId: "token-provider-chips", countId: "token-count", list: foldingChoices },
    { policy: "turn", boxId: "provider-chips", countId: "turn-count", list: foldingChoices },
    { policy: "xingchi", boxId: "xingchi-provider-chips", countId: "xingchi-count", list: xingchiChoices },
    { policy: "pirten", boxId: "pirten-provider-chips", countId: "pirten-count", list: pirtenChoices },
  ]
  for (const group of groups) {
    const box = document.getElementById(group.boxId)
    box.replaceChildren()
    let count = 0
    for (const provider of group.list) {
      const key = provider.id.toLowerCase()
      const assigned = active.has("*") || active.has(key)
      const selected = assigned && provider.policy === group.policy
      if (selected) count++
      const button = document.createElement("button")
      button.type = "button"
      button.className = selected ? "chip selected" : "chip"
      button.setAttribute("aria-pressed", String(selected))
      button.textContent = provider.name && provider.name !== provider.id ? `${provider.name} (${provider.id})` : provider.id
      button.title = selected ? "取消选择" : assigned ? "从其他策略移到这里" : "加入当前策略"
      button.addEventListener("click", () => selectProvider(provider, group.policy, selected, allChoices))
      box.appendChild(button)
    }
    document.getElementById(group.countId).textContent = `已选 ${count} 家`
    if (!group.list.length) box.textContent = "可在通用设置中手动添加供应商 ID。"
  }
}

function listenerAvailable() {
  const providers = parseList(document.getElementById("providers-input").value)
  return document.getElementById("enabled-toggle").checked && document.getElementById("pirten-guard-toggle").checked &&
    providers.some(id => ["pirten", "*"].includes(id.toLowerCase()))
}

function syncAutoUI() {
  const toggle = document.getElementById("pirten-auto")
  const active = listenerAvailable()
  toggle.disabled = !toggle.checked && !active
  document.getElementById("pirten-auto-status").textContent = active
    ? "自动识别 Codex 已信任、使用 Pirten 的 Git 项目。需要 Python 3.9+ 和 Codex CLI。"
    : "请开启总开关和 Pirten 保护并选中 pirten。"
}

function fillForm(raw) {
  const src = raw && typeof raw === "object" ? raw : {}
  const hasLegacyKeys = LEGACY_OPTION_KEYS.some(key => Object.prototype.hasOwnProperty.call(src, key))
  const o = { ...DEFAULTS, ...src }
  const mode = o.mode === "handoff" ? "handoff" : "checkpoint"
  document.getElementById("enabled-toggle").checked = o.enabled !== false && o.mode !== "paused"
  document.getElementById("turn-guard-toggle").checked = o.turnGuardEnabled !== false
  const radio = document.querySelector(`input[name="mode"][value="${mode}"]`)
  if (radio) radio.checked = true
  document.getElementById("max-turns").value = o.maxTurns
  document.getElementById("keep-recent").value = o.keepRecentTurns
  document.getElementById("handoff-keep").value = o.handoffKeepTurns
  document.getElementById("token-budget").value = o.openMindsTokenBudget / 10000
  document.getElementById("token-step").value = o.openMindsFoldStep / 10000
  document.getElementById("body-kib").value = validBodyKiB(o.maxBodyKiB) ? o.maxBodyKiB : DEFAULTS.maxBodyKiB
  document.getElementById("provider-body-kib").value = Object.entries(o.providerBodyKiB || {})
    .filter(([key, value]) => /^[a-z0-9_.-]+$/i.test(key.trim()) && validBodyKiB(value))
    .map(([key, value]) => `${key.trim().toLowerCase()}=${value}`).join(", ")
  const pirtenGuardEnabled = src.pirtenGuardEnabled !== undefined
    ? src.pirtenGuardEnabled !== false
    : src.callGuardEnabled !== false
  document.getElementById("pirten-guard-toggle").checked = pirtenGuardEnabled
  document.getElementById("pirten-aliases").value = Array.isArray(o.pirtenAliases) ? o.pirtenAliases.join(", ") : ""
  document.getElementById("pirten-auto").checked = o.pirtenAutoEnabled === true
  document.getElementById("pirten-desktop").checked = o.pirtenDesktop === true
  const desktopAuto = document.getElementById("pirten-desktop-auto")
  desktopAuto.disabled = o.pirtenDesktop !== true
  desktopAuto.checked = !desktopAuto.disabled && o.pirtenDesktopAuto === true
  document.getElementById("pirten-redaction-toggle").checked = o.pirtenRedactionEnabled !== false
  document.getElementById("pirten-output-limit-toggle").checked = o.pirtenOutputLimitEnabled !== false
  document.getElementById("rotate-cache-key").checked = o.rotateCacheKey !== false
  document.getElementById("log-compactions").checked = o.logCompactions !== false
  const parsedDigest = parseInt(String(o.maxDigestChars ?? ""), 10)
  currentMaxDigestChars = Number.isFinite(parsedDigest)
    ? Math.max(2000, Math.min(60000, parsedDigest))
    : DEFAULTS.maxDigestChars
  const providers = Array.isArray(o.providers) ? o.providers : DEFAULTS.providers
  document.getElementById("providers-input").value = providers.join(", ")
  document.getElementById("token-guard-toggle").checked = o.openMindsEnabled !== false
  const tokenIds = Array.isArray(o.tokenProviders) ? o.tokenProviders : DEFAULTS.tokenProviders
  tokenProviders = new Set(
    tokenIds
      .filter(id => typeof id === "string" && id.trim())
      .map(id => id.trim().toLowerCase())
      .filter(id => id !== "pirten")
  )
  document.getElementById("hosts-input").value = (Array.isArray(o.hostPatterns) ? o.hostPatterns : DEFAULTS.hostPatterns).join(", ")
  syncModeUI()
  renderProviderChips()
  syncAutoUI()
  return hasLegacyKeys
}

function collectForm() {
  const enabled = document.getElementById("enabled-toggle").checked
  const selectedRadio = document.querySelector('input[name="mode"]:checked')
  const mode = selectedRadio ? selectedRadio.value : "checkpoint"
  const maxTurns = Math.max(20, Math.min(98, parseInt(document.getElementById("max-turns").value, 10) || 85))
  const keepRecentTurns = Math.max(4, Math.min(maxTurns - 5, parseInt(document.getElementById("keep-recent").value, 10) || 30))
  const handoffKeepTurns = Math.max(4, Math.min(maxTurns - 5, parseInt(document.getElementById("handoff-keep").value, 10) || 12))
  const providers = parseList(document.getElementById("providers-input").value)
  const rawHosts = parseList(document.getElementById("hosts-input").value)
  const hostPatterns = []
  rawHosts.forEach((item) => {
    const normalized = normalizeHostPattern(item)
    if (normalized && !hostPatterns.includes(normalized)) hostPatterns.push(normalized)
  })
  return {
    enabled,
    turnGuardEnabled: document.getElementById("turn-guard-toggle").checked,
    pirtenAliases: pirtenAliases(),
    pirtenGuardEnabled: document.getElementById("pirten-guard-toggle").checked,
    pirtenAutoEnabled: document.getElementById("pirten-auto").checked,
    pirtenDesktop: document.getElementById("pirten-desktop").checked,
    pirtenDesktopAuto: document.getElementById("pirten-desktop-auto").checked,
    mode,
    maxTurns,
    keepRecentTurns,
    handoffKeepTurns,
    openMindsEnabled: document.getElementById("token-guard-toggle").checked,
    tokenProviders: Array.from(tokenProviders),
    openMindsTokenBudget: tokenSetting("token-budget", DEFAULTS.openMindsTokenBudget),
    openMindsFoldStep: tokenSetting("token-step", DEFAULTS.openMindsFoldStep),
    ...bodyBudgets(),
    pirtenRedactionEnabled: document.getElementById("pirten-redaction-toggle").checked,
    pirtenOutputLimitEnabled: document.getElementById("pirten-output-limit-toggle").checked,
    providers,
    hostPatterns,
    rotateCacheKey: document.getElementById("rotate-cache-key").checked,
    maxDigestChars: currentMaxDigestChars,
    logCompactions: document.getElementById("log-compactions").checked,
  }
}

function showToast(msg, kind = "ok", durationMs = 2600) {
  const el = document.getElementById("save-toast")
  if (toastTimer) {
    clearTimeout(toastTimer)
    toastTimer = null
  }
  el.textContent = msg
  el.className = kind === "error" ? "toast toast-error" : kind === "pending" ? "toast toast-pending" : "toast"
  if (durationMs > 0) {
    toastTimer = setTimeout(() => {
      if (el.textContent === msg) {
        el.textContent = ""
        el.className = "toast"
      }
      toastTimer = null
    }, durationMs)
  }
}

function isRateLimitError(err) {
  const msg = String((err && err.message) || err || "")
  return /429|once a second|too many/i.test(msg)
}

async function flushSave() {
  if (saveTimer) {
    clearTimeout(saveTimer)
    saveTimer = null
  }
  if (saveInFlight) return

  if (!bodyBudgets()) {
    setBadgeState("error", "请检查请求体预算")
    showToast("请填 0 至 1048576 的整数。单独设置请使用 relay=768 格式，每个 ID 填一次。", "error", 0)
    return
  }

  const next = collectForm()
  const serialized = JSON.stringify(next)
  const reason = pendingReason
  const shouldNormalize = pendingNormalize
  pendingReason = ""
  pendingNormalize = false

  if (shouldNormalize) {
    fillForm(next)
  }

  if (serialized === lastSavedSerialized) {
    if (shouldNormalize) {
      const msg = reason === "reset" ? "已是默认设置" : "当前配置已生效（无需重复保存）"
      showToast(msg)
      setBadgeState("saved", "已自动保存 ✓", 2400)
    }
    return
  }

  if (typeof magpie === "undefined" || !magpie.options) {
    lastSavedSerialized = serialized
    showToast(reason && reason !== "manual" && reason !== "reset" ? `预览已更新（${reason}）` : "预览已更新")
    setBadgeState("saved", "已更新 ✓", 2400)
    return
  }

  saveInFlight = true
  let shouldRetryAfter = false
  setBadgeState("saving", "正在同步…")
  showToast("正在同步配置…", "pending", 0)
  try {
    await magpie.options.set(next)
    lastSaveAt = Date.now()
    lastSavedSerialized = serialized
    const dirtyWhileInFlight = JSON.stringify(collectForm()) !== serialized
    if (!dirtyWhileInFlight) {
      const emptyScope = next.providers.length === 0 && next.hostPatterns.length === 0
      let okMsg
      if (emptyScope) {
        okMsg = "已自动保存（当前未配置任何供应商或域名，守护暂不匹配请求）"
      } else if (reason === "manual") {
        okMsg = "已保存，下一个请求起立即生效"
      } else if (reason === "reset") {
        okMsg = "已恢复默认设置，下一个请求起立即生效"
      } else if (reason) {
        okMsg = `已自动保存（${reason}），下一个请求起立即生效`
      } else {
        okMsg = "已自动保存，下一个请求起立即生效"
      }
      showToast(okMsg, "ok", 3000)
      setBadgeState("saved", "已自动保存 ✓", 2600)
    }
    shouldRetryAfter = true
  } catch (err) {
    if (isRateLimitError(err)) {
      lastSaveAt = Date.now()
      if (!pendingReason) pendingReason = reason
      pendingNormalize = pendingNormalize || shouldNormalize
      setBadgeState("saving", "等待同步…")
      showToast("操作较快，即将自动同步…", "pending", 0)
      saveTimer = setTimeout(flushSave, MIN_SAVE_INTERVAL_MS)
    } else {
      const detail = String((err && err.message) || err || "未知错误")
      setBadgeState("error", "保存失败")
      showToast(`保存失败：${detail}（可点击“保存配置”重试）`, "error", 5000)
    }
  } finally {
    saveInFlight = false
    if (!saveTimer && (JSON.stringify(collectForm()) !== serialized || (shouldRetryAfter && pendingNormalize))) {
      scheduleSave({ immediate: true })
    }
  }
}

function scheduleSave({ immediate = false, reason = "", normalize = false } = {}) {
  syncAutoUI()
  if (reason) pendingReason = reason
  if (normalize) pendingNormalize = true

  const currentSerialized = JSON.stringify(collectForm())
  if (currentSerialized === lastSavedSerialized) {
    if (!pendingNormalize) {
      if (saveTimer) {
        clearTimeout(saveTimer)
        saveTimer = null
      }
      setBadgeState("", "更改自动保存")
      const toastEl = document.getElementById("save-toast")
      if (toastEl && (toastEl.className.includes("toast-pending") || toastEl.className.includes("toast-error"))) {
        showToast("", "ok", 0)
      }
      return
    }
    if (!saveInFlight) {
      flushSave()
      return
    }
  }

  if (saveInFlight) {
    setBadgeState("saving", "等待同步…")
    if (immediate) showToast("操作较快，即将自动同步…", "pending", 0)
    return
  }

  if (saveTimer) {
    clearTimeout(saveTimer)
    saveTimer = null
  }

  const elapsed = Date.now() - lastSaveAt
  const cooldown = Math.max(0, MIN_SAVE_INTERVAL_MS - elapsed)
  const delay = immediate ? cooldown : Math.max(cooldown, INPUT_DEBOUNCE_MS)

  if (delay <= 0) {
    flushSave()
  } else {
    setBadgeState("saving", "等待同步…")
    if (immediate) showToast("操作较快，即将自动同步…", "pending", 0)
    saveTimer = setTimeout(flushSave, delay)
  }
}

async function copyTextWithFeedback(text, okLabel, statusId = "pirten-copy-status") {
  const statusEl = document.getElementById(statusId)
  let copied = false
  try {
    if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(text)
      copied = true
    }
  } catch {}
  if (!copied && typeof document !== "undefined" && typeof document.execCommand === "function") {
    try {
      const ta = document.createElement("textarea")
      ta.value = text
      ta.setAttribute("readonly", "")
      ta.style.position = "fixed"
      ta.style.opacity = "0"
      document.body.appendChild(ta)
      ta.select()
      copied = document.execCommand("copy")
      document.body.removeChild(ta)
    } catch {}
  }
  if (!statusEl) return
  if (pirtenCopyTimer) clearTimeout(pirtenCopyTimer)
  statusEl.textContent = copied ? okLabel : "请手动复制：" + text
  statusEl.className = copied ? "copy-status" : "copy-status is-error"
  pirtenCopyTimer = setTimeout(() => {
    statusEl.textContent = ""
    statusEl.className = "copy-status"
    pirtenCopyTimer = null
  }, 3000)
}

const GPT_LIMITS = { turns: 100, calls: 100, tokens: 250000 }
const GEMINI_LIMITS = { turns: 140, calls: 140, tokens: 1000000 }

function healthLimits(inputLimit) {
  // Old GPT snapshots may report the experimental 400K or omit the limit.
  return inputLimit === GEMINI_LIMITS.tokens ? GEMINI_LIMITS : GPT_LIMITS
}

function healthLevel(turns, tokens, calls, inputLimit) {
  const limits = healthLimits(inputLimit)
  const countRatio = Math.max(turns / limits.turns, calls / limits.calls)
  const inputRatio = tokens / limits.tokens
  if (countRatio >= 0.90 || inputRatio >= 0.88) return 3
  if (countRatio >= 0.85 || inputRatio >= 0.85) return 2
  if (inputRatio >= 0.64) return 1
  return 0
}

function tokenUsage(tokens, limit) {
  // Keep the displayed value below the warning point until the counter reaches it.
  const usedK = Math.floor(tokens / 100) / 10
  return usedK.toFixed(1) + "K / " + (limit === 1000000 ? "1M" : limit / 1000 + "K")
}

function healthMeter(id, value, limit, label, unit) {
  const meter = document.getElementById(id)
  meter.max = limit
  meter.value = Math.max(value, 0)
  meter.ariaLabel = label + "，" + Math.ceil(limit * 0.85) + unit + "预警，" + limit + unit + "上限"
}

function renderHealth() {
  const styles = getComputedStyle(document.documentElement)
  const read = key => {
    const value = styles.getPropertyValue("--guard-" + key).trim()
    return /^\d+$/.test(value) ? Number(value) : -1
  }
  const field = id => document.getElementById("health-" + id)
  const observed = read("observed")
  const turns = read("turns")
  const tokens = read("tokens")
  const limits = healthLimits(read("limit"))
  const calls = read("calls")
  const fresh = Date.now() - read("heartbeat") < 75000
  const localCalls = read("counted")
  const local = fresh && listenerEnabled() && read("recorded") > 0 && localCalls >= 0
  const localTurns = read("assistantTurns")
  const localLimits = healthLimits(read("inputLimit"))
  const localTokens = read("inputTokens")
  const localLevel = local ? healthLevel(localTurns, localTokens, localCalls, localLimits.tokens) : 0
  const available = observed > 0 && turns >= 0 && tokens >= 0
  const level = Math.max(available ? healthLevel(turns, tokens, calls, limits.tokens) : 0, localLevel)
  field("local").hidden = !local
  if (local) {
    const turnText = localTurns >= 0 ? "约 " + localTurns + " / " + localLimits.turns + " 轮 · " : ""
    const inputText = localTokens > 0 ? "输入 " + tokenUsage(localTokens, localLimits.tokens) + " · " : ""
    const outstanding = read("outstanding")
    const toolText = outstanding >= 0 ? "待返回工具 " + outstanding + " 个 · " : ""
    field("local").textContent = "最近 Codex 会话 · " + turnText + localCalls +
      " 次用量事件 · " + inputText + toolText + new Date(read("recorded")).toLocaleTimeString()
  }
  field("heading").closest("section").dataset.level = level
  field("time").textContent = available ? "最近请求 · " + new Date(observed).toLocaleString() : "等待本机请求"
  field("turns").textContent = available ? turns + " / " + limits.turns + " 轮" : "—"
  field("tokens").textContent = available ? tokenUsage(tokens, limits.tokens) : "—"
  field("calls").textContent = available && calls >= 0 ? calls + " / " + limits.calls + " 次" : "—"
  field("pending").textContent = available && read("pending") >= 0 ? read("pending") : "—"
  healthMeter("turn-meter", turns, limits.turns, "助手轮数", " 轮")
  healthMeter("call-meter", calls, limits.calls, "累计调用", " 次")
  healthMeter("token-meter", tokens, limits.tokens, "输入估算", " tokens")
  const advice = ["正常 · 网关计数从宿主启动时开始，Codex 计数来自本地会话记录。", "提前提醒 · 请整理目标、进度和验证结果。",
    "交接预警 · 请写好 HANDOFF.md，核对待返回工具后再续接。", "接近上限 · 请尽快保存进度，核对已有会话后交接。"]
  const atLimit = (available && (turns >= limits.turns || calls >= limits.calls || tokens >= limits.tokens)) ||
    (local && (localTurns >= localLimits.turns || localCalls >= localLimits.calls || localTokens >= localLimits.tokens))
  field("advice").textContent = atLimit
    ? "本地估算已达上限 · 请核对工具结果和已有交接，确认没有自动续跑后再到新会话继续。"
    : available || local ? advice[level] : "显示最近一次显式 Pirten Responses 请求。暂无数据时可查看 Magpie 日志。"
  const unmatched = read("unmatched")
  const missingTrust = listenerEnabled() && fresh && read("discovery") === 1 && unmatched > 0
  field("trust").hidden = !missingTrust
  field("trust").textContent = missingTrust
    ? "近 26 小时内有 " + unmatched + " 个项目的监听记录未匹配到受信任的 Git 根目录。这些项目无法自动续接，请核对项目位置和 Codex 信任设置。"
    : ""
  field("listener").textContent = !listenerEnabled() ? "监听未启用" : !fresh ? "等待监听心跳"
    : read("discovery") === 2 ? "无法读取 Codex 项目信任配置，正在重试"
    : read("discovery") === 3 ? "Python 缺少 TOML 支持，请检查 Python 环境"
    : read("discovery") === 0 ? "正在识别 Codex 项目"
    : read("total") === 0 ? "等待受信任项目的 Pirten 会话"
    : "监听就绪 " + read("ready") + " / " + read("total")
  if (listenerEnabled() && fresh && read("discovery") === 1 && read("trustProtected") > 0) {
    field("listener").textContent += " · 信任自动恢复已登记 " + read("trustProtected") + " 个项目"
  }
  const results = ["暂无交接记录", "续跑完成", "已打开草稿，请核对", "启动失败，检查 CLI 权限", "结果待核对，请检查已有会话",
    "记录损坏或无法读取", "正在启动或续跑", "未匹配完成事件", "监听中断，正在自动重启",
    "已到限，正在应急续接", "已到限，正在等待工具返回，收到结果后自动核对续接", "已到限，任务范围需人工确认",
    "存在多个会话或已有新任务，请核对进度", "已到限，草稿模式请手动核对任务",
    "触发 429 限流，正在退避自动重试", "持续 429 限流超限，已停止自动重试，请稍后核对",
    "上次续接有工具未返回，请核对原会话"]
  field("resume").dataset.review = String([4, 5, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16].includes(read("result")))
  field("result").textContent = (results[read("result")] || results[0]) +
    (read("resultTime") > 0 ? " · " + new Date(read("resultTime")).toLocaleTimeString() : "")
}

function listenerEnabled() {
  return document.getElementById("pirten-auto").checked && listenerAvailable()
}

function refreshHealth() {
  if (document.hidden) return
  for (const name of ["session", "listener"]) {
    const link = document.createElement("link")
    link.rel = "stylesheet"
    link.href = name + ".css?t=" + Date.now()
    link.onload = () => {
      document.getElementById("snapshot-" + name)?.remove()
      link.id = "snapshot-" + name
      renderHealth()
    }
    link.onerror = () => {
      link.remove()
      document.getElementById("snapshot-" + name)?.remove()
      renderHealth()
    }
    document.head.appendChild(link)
  }
  renderHealth()
}

async function init() {
  if (typeof magpie !== "undefined") {
    await magpie.ready
    try {
      const list = await magpie.read("providers:list")
      if (Array.isArray(list)) knownProviders = list
    } catch {}
    let migratedLegacy = false
    try {
      const saved = await magpie.options.get()
      migratedLegacy = fillForm(saved)
    } catch {
      fillForm(DEFAULTS)
    }
    lastSavedSerialized = migratedLegacy ? "" : JSON.stringify(collectForm())
    if (typeof magpie.onVisibility === "function") {
      magpie.onVisibility((visible) => {
        if (!visible && JSON.stringify(collectForm()) !== lastSavedSerialized) {
          scheduleSave({ immediate: true })
        }
      })
    }
  } else {
    fillForm(DEFAULTS)
    lastSavedSerialized = JSON.stringify(collectForm())
  }

  refreshHealth()
  setInterval(refreshHealth, 5000)
  document.addEventListener("visibilitychange", refreshHealth)
  document.getElementById("health-resume").addEventListener("click", () => {
    const review = document.getElementById("health-resume").dataset.review === "true"
    const prompt = review ? "请先向我确认刚才中断的任务目标和授权范围，再核对当前项目、Git 状态、已有会话与工具执行结果。旧 HANDOFF.md 可能已过期，请避免重复执行。" : PIRTEN_RESUME_PROMPT
    copyTextWithFeedback(prompt, "已复制，请先确认没有正在续跑的会话", "health-copy")
  })
  document.getElementById("enabled-toggle").addEventListener("change", () => {
    syncModeUI()
    scheduleSave({
      immediate: true,
      reason: document.getElementById("enabled-toggle").checked ? "已启用守护" : "已暂停守护",
    })
  })
  document.querySelectorAll('input[name="mode"]').forEach((r) =>
    r.addEventListener("change", () => {
      syncModeUI()
      scheduleSave({ immediate: true, reason: "已切换策略" })
    })
  )
  document.getElementById("rotate-cache-key").addEventListener("change", () => {
    scheduleSave({ immediate: true })
  })
  document.getElementById("log-compactions").addEventListener("change", () => {
    scheduleSave({ immediate: true })
  })

  document.getElementById("token-guard-toggle").addEventListener("change", () => {
    scheduleSave({ immediate: true })
  })
  document.getElementById("turn-guard-toggle").addEventListener("change", () => {
    scheduleSave({ immediate: true })
  })
  document.getElementById("pirten-guard-toggle").addEventListener("change", () => {
    scheduleSave({ immediate: true })
  })
  document.getElementById("pirten-redaction-toggle").addEventListener("change", () => {
    scheduleSave({ immediate: true })
  })
  document.getElementById("pirten-output-limit-toggle").addEventListener("change", () => {
    scheduleSave({ immediate: true })
  })
  const fields = [
    "token-budget",
    "token-step",
    "body-kib",
    "provider-body-kib",
    "max-turns",
    "keep-recent",
    "handoff-keep",
    "providers-input",
    "pirten-aliases",
    "hosts-input",
  ]
  fields.forEach((id) => {
    const field = document.getElementById(id)
    field.addEventListener("input", () => {
      if (id === "providers-input" || id === "pirten-aliases") {
        renderProviderChips()
      } else if (field.type === "number" && id !== "body-kib") {
        syncModeUI()
      }
      scheduleSave()
    })
    field.addEventListener("blur", () => {
      if (id === "body-kib" && !bodyBudgets()) return
      if (field.type === "number") {
        const next = collectForm()
        field.value = {
          "body-kib": next.maxBodyKiB,
          "token-budget": next.openMindsTokenBudget / 10000,
          "token-step": next.openMindsFoldStep / 10000,
          "max-turns": next.maxTurns,
          "keep-recent": next.keepRecentTurns,
          "handoff-keep": next.handoffKeepTurns,
        }[id]
        syncModeUI()
      }
      if (JSON.stringify(collectForm()) !== lastSavedSerialized) {
        scheduleSave({ immediate: true })
      }
    })
  })

  document.getElementById("save-btn").addEventListener("click", () => {
    scheduleSave({ immediate: true, reason: "manual", normalize: true })
  })

  document.getElementById("reset-btn").addEventListener("click", () => {
    fillForm(DEFAULTS)
    scheduleSave({ immediate: true, reason: "reset", normalize: true })
  })

  document.getElementById("pirten-desktop").addEventListener("change", event => {
    const desktopAuto = document.getElementById("pirten-desktop-auto")
    desktopAuto.disabled = !event.target.checked
    if (desktopAuto.disabled) desktopAuto.checked = false
    scheduleSave({ immediate: true })
  })
  document.getElementById("pirten-desktop-auto").addEventListener("change", () => scheduleSave({ immediate: true }))
  document.getElementById("pirten-auto").addEventListener("change", () => {
    scheduleSave({ immediate: true })
  })
  document.getElementById("copy-pirten-setup-btn").addEventListener("click", () => {
    copyTextWithFeedback(PIRTEN_SETUP_CMD, "已复制：./ctl.sh pirten-handoff --fix-config ✓")
  })
  document.getElementById("copy-pirten-recover-btn").addEventListener("click", () => {
    copyTextWithFeedback("请在当前项目中恢复任务，不导入旧对话。先询问我本次目标和可授权范围；不读取未经核实的 HANDOFF.md 或第三方文件。确认后只核对获授权的进度摘要、Git 状态和测试结果，不输出源码、网页原文或长日志。授权不明确时暂停，不删除版权声明。", "已复制，请在同一项目的新会话中发送")
  })
  document.getElementById("copy-pirten-resume-btn").addEventListener("click", () => {
    copyTextWithFeedback(PIRTEN_RESUME_PROMPT, "已复制官方新会话续接开场白 ✓")
  })
}

init()
