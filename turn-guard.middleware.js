// Xingchi 100-Turn Guard for Magpie Gateway (runs in-process on moejs).
// Automatically folds or hands off conversation context before an upstream
// provider with a per-conversation model-turn cap (e.g. Xingchi's 100-turn limit)
// rejects the request, keeping Codex / Claude / OpenCode tasks running seamlessly.

const DEFAULT_OPTIONS = {
  enabled: true,
  mode: "checkpoint", // "checkpoint" | "handoff" | "paused"
  maxTurns: 85,
  keepRecentTurns: 30,
  handoffKeepTurns: 12,
  openMindsTokenBudget: 260000,
  openMindsFoldStep: 50000,
  callGuardEnabled: true,
  callPolicyVersion: 3,
  callRotateMinutes: 0,
  callRotateTurns: 75,
  pirtenQualityAssistEnabled: true,
  pirtenRedactionEnabled: true,
  pirtenOutputLimitEnabled: true,
  callFoldEnabled: true,
  callFoldMaxTurns: 80,
  callFoldKeepTurns: 20,
  callFoldTokenBudget: 240000,
  tokenProviders: ["openminds"],
  callProviders: ["pirten"],
  providers: ["xingchiapi"],
  hostPatterns: ["xingchiapi.com"],
  rotateCacheKey: true,
  maxDigestChars: 18000,
  logCompactions: true,
}

const RESPONSES_MODEL_TYPES = new Set([
  "reasoning",
  "function_call",
  "custom_tool_call",
  "web_search_call",
  "tool_search_call",
  "local_shell_call",
  "image_generation_call",
  "mcp_call",
  "computer_call",
  "code_interpreter_call",
  "file_search_call",
])

const RESPONSES_CALL_TYPES = new Set([
  "function_call",
  "custom_tool_call",
  "tool_search_call",
  "local_shell_call",
  "mcp_call",
  "computer_call",
])

const RESPONSES_OUTPUT_TYPES = new Set([
  "function_call_output",
  "custom_tool_call_output",
  "tool_search_output",
  "local_shell_call_output",
  "mcp_call_output",
  "computer_call_output",
])

function estimateTokens(value) {
  if (typeof value === "string") {
    if (value.startsWith("data:image/")) return 2048
    const step = Math.max(1, Math.ceil(value.length / 128))
    let nonAscii = 0
    for (let pos = 0; pos < value.length; pos += step) {
      if (value.charCodeAt(pos) > 127) nonAscii++
    }
    return Math.ceil((value.length + 2 * Math.min(value.length, nonAscii * step)) / 3)
  }
  if (!value || typeof value !== "object") return 1
  let tokens = 2
  if (Array.isArray(value)) {
    for (const item of value) tokens += estimateTokens(item)
  } else {
    for (const key of Object.keys(value)) {
      tokens += 3 + Math.ceil(key.length / 3) + estimateTokens(value[key])
    }
  }
  return tokens
}

function estimateCallContextTokens(value, parentKey) {
  if (parentKey === "client_metadata") return 0
  if (typeof value === "string") {
    if (parentKey === "encrypted_content") {
      return Math.min(512, Math.ceil(value.length / 32))
    }
    if (value.startsWith("data:image/")) return 1600
    if (value.startsWith("data:application/")) return 512
    const len = value.length
    if (len === 0) return 0
    const step = Math.max(1, Math.ceil(len / 128))
    let nonAscii = 0
    for (let pos = 0; pos < len; pos += step) {
      if (value.charCodeAt(pos) > 127) nonAscii++
    }
    const estNonAscii = Math.min(len, nonAscii * step)
    const estAscii = len - estNonAscii
    return Math.ceil(estAscii / 4 + estNonAscii)
  }
  if (!value || typeof value !== "object") return 1
  let tokens = 1
  if (Array.isArray(value)) {
    for (let idx = 0; idx < value.length; idx++) {
      tokens += estimateCallContextTokens(value[idx], "")
    }
  } else {
    const keys = Object.keys(value)
    for (let idx = 0; idx < keys.length; idx++) {
      const key = keys[idx]
      if (key === "client_metadata") continue
      tokens += 1 + Math.ceil(key.length / 4) + estimateCallContextTokens(value[key], key)
    }
  }
  return tokens
}

function callTokenBudgetCut(body, turns, protectedItems, baseCutTurns, opts) {
  const { input, ...settings } = body
  const budget = opts.callFoldTokenBudget
  const stepTokens = 60000
  const minKeptTurns = Math.min(turns.length, 15)
  const maxAllowedCut = Math.max(0, turns.length - minKeptTurns)
  const startCut = Math.max(0, Math.min(baseCutTurns, maxAllowedCut))

  let remaining = estimateCallContextTokens(settings, "")
  const firstModel = turns[0].modelStart
  for (let index = 0; index < firstModel; index++) {
    remaining += estimateCallContextTokens(input[index], "")
  }
  for (const index of protectedItems) {
    remaining += estimateCallContextTokens(input[index], "")
  }
  let start = startCut > 0 ? turns[startCut - 1].afterToolsEnd + 1 : firstModel
  const estDigestTokens = Math.ceil(opts.maxDigestChars / 4)
  if (startCut > 0) remaining += estDigestTokens
  const costs = []
  for (let turnIdx = startCut; turnIdx < turns.length; turnIdx++) {
    const turn = turns[turnIdx]
    let cost = 0
    for (; start <= turn.afterToolsEnd; start++) {
      if (!protectedItems.has(start)) cost += estimateCallContextTokens(input[start], "")
    }
    remaining += cost
    costs.push(cost)
  }
  for (; start < input.length; start++) {
    if (!protectedItems.has(start)) remaining += estimateCallContextTokens(input[start], "")
  }
  if (remaining <= budget) return startCut

  let extraCut = 0
  const maxExtraCut = maxAllowedCut - startCut
  const initial = remaining
  if (startCut === 0) remaining += estDigestTokens
  while (remaining > budget && extraCut < maxExtraCut) {
    const target = remaining - stepTokens
    while (remaining > target && extraCut < maxExtraCut) {
      remaining -= costs[extraCut++]
    }
  }
  return remaining < initial ? startCut + extraCut : startCut
}

function tokenBudgetCut(body, turns, protectedItems, opts) {
  const { input, ...settings } = body
  const { openMindsTokenBudget, openMindsFoldStep } = opts
  let remaining = estimateTokens(settings)
  const firstModel = turns[0].modelStart
  for (let index = 0; index < firstModel; index++) remaining += estimateTokens(input[index])
  for (const index of protectedItems) remaining += estimateTokens(input[index])
  let start = firstModel
  const costs = []
  for (const turn of turns) {
    let cost = 0
    for (; start <= turn.afterToolsEnd; start++) {
      if (!protectedItems.has(start)) cost += estimateTokens(input[start])
    }
    remaining += cost
    costs.push(cost)
  }
  for (; start < input.length; start++) {
    if (!protectedItems.has(start)) remaining += estimateTokens(input[start])
  }
  if (remaining <= openMindsTokenBudget) return 0
  let cut = 0
  const initial = remaining
  remaining += opts.maxDigestChars
  while (remaining > openMindsTokenBudget && cut < costs.length - 1) {
    const target = remaining - openMindsFoldStep
    while (remaining > target && cut < costs.length - 1) {
      remaining -= costs[cut++]
    }
  }
  if (remaining > openMindsTokenBudget && opts.logCompactions && typeof console !== "undefined") {
    console.log(`[xingchi-turn-guard] ~${Math.min(initial, remaining)} tokens after budget check, latest turn and instructions preserved`)
  }
  return remaining < initial ? cut : 0
}

function clampInt(val, fallback, min, max) {
  const n = typeof val === "number" ? Math.trunc(val) : parseInt(String(val ?? ""), 10)
  if (!Number.isFinite(n)) return fallback
  return Math.max(min, Math.min(max, n))
}

function normalizeHostPattern(raw) {
  if (typeof raw !== "string") return ""
  let s = raw.trim().toLowerCase()
  if (!s) return ""
  s = s.replace(/^https?:\/\//, "")
  s = s.replace(/[/?#].*$/, "")
  s = s.replace(/^\*\./, "")
  return s.trim()
}

function resolveOptions(raw) {
  const src = raw && typeof raw === "object" ? raw : {}
  const mode = src.mode === "handoff" || src.mode === "paused" ? src.mode : "checkpoint"
  const enabled = src.enabled !== false && mode !== "paused"
  const maxTurns = clampInt(src.maxTurns, DEFAULT_OPTIONS.maxTurns, 20, 98)
  const defaultKeep = mode === "handoff" ? DEFAULT_OPTIONS.handoffKeepTurns : DEFAULT_OPTIONS.keepRecentTurns
  const rawKeep = mode === "handoff" ? (src.handoffKeepTurns ?? src.keepRecentTurns) : src.keepRecentTurns
  const keepRecentTurns = clampInt(rawKeep, defaultKeep, 4, Math.max(4, maxTurns - 5))
  const providers = Array.isArray(src.providers)
    ? src.providers.filter((x) => typeof x === "string" && x.trim() !== "").map((x) => x.trim().toLowerCase())
    : DEFAULT_OPTIONS.providers
  const hostPatterns = Array.isArray(src.hostPatterns)
    ? src.hostPatterns.map(normalizeHostPattern).filter(Boolean)
    : DEFAULT_OPTIONS.hostPatterns
  const callPolicyVersion = clampInt(src.callPolicyVersion, 1, 1, 99)
  const isPreviousCallDefaults =
    callPolicyVersion === 2 &&
    clampInt(src.callRotateMinutes, DEFAULT_OPTIONS.callRotateMinutes, 0, 360) === 0 &&
    clampInt(src.callRotateTurns, -1, -1, 1000) === 60
  const isLegacyCallDefaults =
    !src.callPolicyVersion &&
    clampInt(src.callRotateMinutes, -1, -1, 1000) === 15 &&
    clampInt(src.callRotateTurns, -1, -1, 1000) === 20
  const rawCallRotateMinutes = isLegacyCallDefaults
    ? DEFAULT_OPTIONS.callRotateMinutes
    : src.callRotateMinutes
  const parsedCallRotateMinutes = clampInt(rawCallRotateMinutes, DEFAULT_OPTIONS.callRotateMinutes, 0, 360)
  const callRotateMinutes = parsedCallRotateMinutes === 0 ? 0 : Math.max(15, parsedCallRotateMinutes)
  const callRotateTurns = clampInt(
    isLegacyCallDefaults || isPreviousCallDefaults ? DEFAULT_OPTIONS.callRotateTurns : src.callRotateTurns,
    DEFAULT_OPTIONS.callRotateTurns,
    15,
    85
  )
  const callFoldMaxTurns = clampInt(src.callFoldMaxTurns, DEFAULT_OPTIONS.callFoldMaxTurns, 20, 200)
  const isLegacyFoldDefaults =
    isLegacyCallDefaults &&
    clampInt(src.callFoldKeepTurns, -1, -1, 1000) === 30 &&
    clampInt(src.callFoldTokenBudget, -1, -1, 1000000) === 200000
  const callFoldKeepTurns = clampInt(
    isLegacyFoldDefaults ? DEFAULT_OPTIONS.callFoldKeepTurns : src.callFoldKeepTurns,
    DEFAULT_OPTIONS.callFoldKeepTurns,
    15,
    Math.max(15, Math.min(45, callFoldMaxTurns - 10))
  )
  return {
    enabled,
    mode,
    maxTurns,
    keepRecentTurns,
    turnGuardEnabled: src.turnGuardEnabled !== false,
    openMindsEnabled: src.openMindsEnabled !== false,
    callGuardEnabled: src.callGuardEnabled !== false,
    tokenProviders: Array.isArray(src.tokenProviders)
      ? src.tokenProviders.filter(id => typeof id === "string" && id.trim()).map(id => id.trim().toLowerCase())
      : DEFAULT_OPTIONS.tokenProviders,
    callProviders: Array.isArray(src.callProviders)
      ? src.callProviders.filter(id => typeof id === "string" && id.trim()).map(id => id.trim().toLowerCase())
      : DEFAULT_OPTIONS.callProviders,
    openMindsTokenBudget: clampInt(src.openMindsTokenBudget, DEFAULT_OPTIONS.openMindsTokenBudget, 100000, 300000),
    openMindsFoldStep: clampInt(src.openMindsFoldStep, DEFAULT_OPTIONS.openMindsFoldStep, 10000, 80000),
    callPolicyVersion: isLegacyCallDefaults || isPreviousCallDefaults ? DEFAULT_OPTIONS.callPolicyVersion : callPolicyVersion,
    callRotateMinutes,
    callRotateTurns,
    pirtenQualityAssistEnabled: src.pirtenQualityAssistEnabled !== false,
    pirtenRedactionEnabled: src.pirtenRedactionEnabled !== false,
    pirtenOutputLimitEnabled: src.pirtenOutputLimitEnabled !== false,
    callFoldEnabled: src.callFoldEnabled !== false,
    callFoldMaxTurns,
    callFoldKeepTurns,
    callFoldTokenBudget: clampInt(
      isLegacyFoldDefaults ? DEFAULT_OPTIONS.callFoldTokenBudget : src.callFoldTokenBudget,
      DEFAULT_OPTIONS.callFoldTokenBudget,
      100000,
      320000
    ),
    providers,
    hostPatterns,
    rotateCacheKey: src.rotateCacheKey !== false,
    maxDigestChars: clampInt(src.maxDigestChars, DEFAULT_OPTIONS.maxDigestChars, 2000, 60000),
    logCompactions: src.logCompactions !== false,
  }
}

function resolvePolicy(ctx, opts) {
  const providerId = ctx && ctx.provider && typeof ctx.provider.id === "string"
    ? ctx.provider.id.trim().toLowerCase()
    : ""
  if (providerId && opts.tokenProviders.includes(providerId)) return "token"
  if (providerId && opts.callProviders.includes(providerId)) return "call"
  return "turn"
}

function hashStringBase36(text) {
  let hash = 2166136261
  for (let index = 0; index < text.length; index++) {
    hash ^= text.charCodeAt(index)
    hash = Math.imul(hash, 16777619)
  }
  return (hash >>> 0).toString(36)
}

function stripCallGuardSuffix(cacheKey) {
  return cacheKey.replace(/-cg2?-\d+(?:-[0-9a-z]+)?(?:-f\d+)?$/i, "")
}

function deriveResponsesCacheBase(body, firstModelIdx) {
  const parts = []
  if (typeof body.instructions === "string" && body.instructions) {
    parts.push(body.instructions.slice(0, 1000))
  }
  if (typeof body.input === "string" && body.input) {
    parts.push(cleanInlineText(body.input, 600))
  } else if (Array.isArray(body.input)) {
    const limit = firstModelIdx >= 0 ? firstModelIdx : body.input.length
    let firstUser = ""
    let firstOther = ""
    for (let index = 0; index < limit; index++) {
      const item = body.input[index]
      if (!item || typeof item !== "object") continue
      const text = extractPartsText(item.content, 600)
      if (!text) continue
      if (item.role === "user") {
        firstUser = `user:${text}`
        break
      }
      if (!firstOther) firstOther = `${item.role || item.type || ""}:${text}`
    }
    if (firstUser) parts.push(firstUser)
    else if (firstOther) parts.push(firstOther)
  }
  const seed = parts.join("\n") || String(body.model || "responses")
  return `tg-${hashStringBase36(seed)}`
}

function hash32Avalanche(text, seed) {
  let hash = (2166136261 ^ (seed >>> 0)) >>> 0
  for (let index = 0; index < text.length; index++) {
    hash ^= text.charCodeAt(index)
    hash = Math.imul(hash, 16777619) >>> 0
  }
  hash ^= hash >>> 16
  hash = Math.imul(hash, 0x85ebca6b) >>> 0
  hash ^= hash >>> 13
  hash = Math.imul(hash, 0xc2b2ae35) >>> 0
  hash ^= hash >>> 16
  return hash >>> 0
}

function buildRotatedSessionUuid(seedKey, bucketLabel, bucketStartMs) {
  const material = `tg-v1|${String(seedKey || "")}|${String(bucketLabel || "")}`
  const h1 = hash32Avalanche(material, 0x13579bdf)
  const h2 = hash32Avalanche(material, 0x2468ace1)
  const h3 = hash32Avalanche(material, 0x9e3779b9)
  const h4 = hash32Avalanche(material, 0x7f4a7c15)
  const baseMs = Number.isFinite(bucketStartMs) ? Math.floor(bucketStartMs) : 0
  const tsMs = Math.max(0, baseMs - (h1 & 0x3fff))
  const part1 = (Math.floor(tsMs / 0x10000) >>> 0).toString(16).padStart(8, "0")
  const part2 = ((tsMs >>> 0) & 0xffff).toString(16).padStart(4, "0")
  const part3 = (0x7000 | ((h1 >>> 14) & 0x0fff)).toString(16).padStart(4, "0")
  const part4 = (0x8000 | (h2 & 0x3fff)).toString(16).padStart(4, "0")
  const part5 =
    ((h3 >>> 16) & 0xffff).toString(16).padStart(4, "0") +
    (h4 >>> 0).toString(16).padStart(8, "0")
  return `${part1}-${part2}-${part3}-${part4}-${part5}`
}

function extractUuidV7TimestampMs(rawId) {
  if (typeof rawId !== "string") return null
  const match = /^([0-9a-f]{8})-([0-9a-f]{4})-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.exec(rawId.trim())
  if (!match) return null
  const ms = parseInt(match[1] + match[2], 16)
  if (!Number.isFinite(ms) || ms < 1577836800000 || ms > 4102444800000) return null
  return ms
}

function parseJsonObjectSafe(raw) {
  if (typeof raw !== "string" || !raw.trim()) return null
  try {
    const parsed = JSON.parse(raw)
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : null
  } catch {
    return null
  }
}

function extractClientMetadataIds(clientMetadata) {
  if (!clientMetadata || typeof clientMetadata !== "object" || Array.isArray(clientMetadata)) {
    return { threadId: "", sessionId: "" }
  }
  const turnMeta = parseJsonObjectSafe(clientMetadata["x-codex-turn-metadata"])
  const rawThread =
    (typeof clientMetadata.thread_id === "string" && clientMetadata.thread_id.trim()) ||
    (turnMeta && typeof turnMeta.thread_id === "string" && turnMeta.thread_id.trim()) ||
    ""
  const rawSession =
    (typeof clientMetadata.session_id === "string" && clientMetadata.session_id.trim()) ||
    (turnMeta && typeof turnMeta.session_id === "string" && turnMeta.session_id.trim()) ||
    ""
  return {
    threadId: rawThread ? stripCallGuardSuffix(rawThread) : "",
    sessionId: rawSession ? stripCallGuardSuffix(rawSession) : "",
  }
}

function buildCallSeedKey(rawCacheKey, clientMetadata, fallbackKey) {
  const cleanedCache = typeof rawCacheKey === "string" && rawCacheKey.trim()
    ? stripCallGuardSuffix(rawCacheKey.trim())
    : ""
  const metaIds = extractClientMetadataIds(clientMetadata)
  const primaryKey = cleanedCache || metaIds.threadId || metaIds.sessionId || fallbackKey
  const extraId =
    metaIds.threadId && metaIds.threadId !== primaryKey
      ? metaIds.threadId
      : metaIds.sessionId && metaIds.sessionId !== primaryKey
        ? metaIds.sessionId
        : ""
  return extraId ? `${primaryKey}|${extraId}` : primaryKey
}

function rewriteWindowId(rawWindowId, rotatedUuid) {
  if (typeof rawWindowId === "string") {
    const colonIdx = rawWindowId.lastIndexOf(":")
    if (colonIdx > 0 && colonIdx < rawWindowId.length - 1) {
      return `${rotatedUuid}${rawWindowId.slice(colonIdx)}`
    }
  }
  return `${rotatedUuid}:0`
}

function rewriteParentMetaFields(target, rotatedUuid, bucketLabel, bucketStartMs) {
  if (!target || typeof target !== "object") return
  if (typeof target.agent_thread_id === "string" && target.agent_thread_id.trim()) {
    target.agent_thread_id = rotatedUuid
  }
  const parentKeys = ["parent_session_id", "parent_thread_id", "forked_from_thread_id"]
  for (let idx = 0; idx < parentKeys.length; idx++) {
    const key = parentKeys[idx]
    const raw = target[key]
    if (typeof raw === "string" && raw.trim()) {
      const cleaned = stripCallGuardSuffix(raw.trim())
      target[key] = buildRotatedSessionUuid(`${cleaned}|parent`, bucketLabel, bucketStartMs)
    }
  }
}

function rewriteCallClientMetadata(body, rotatedUuid, rotatedCtxWinUuid, bucketLabel, bucketStartMs, ensureMinimal) {
  const existing = body && body.client_metadata && typeof body.client_metadata === "object" && !Array.isArray(body.client_metadata)
    ? body.client_metadata
    : null
  if (!existing && !ensureMinimal) return undefined
  const meta = existing ? { ...existing } : {}
  meta.session_id = rotatedUuid
  meta.thread_id = rotatedUuid
  if (typeof meta.conversation_id === "string") meta.conversation_id = rotatedUuid
  if (typeof meta["x-codex-session-id"] === "string") meta["x-codex-session-id"] = rotatedUuid
  if (typeof meta["x-client-request-id"] === "string") meta["x-client-request-id"] = rotatedUuid
  if (typeof meta["x-codex-window-id"] === "string") {
    meta["x-codex-window-id"] = rewriteWindowId(meta["x-codex-window-id"], rotatedUuid)
  }
  if (typeof meta.window_id === "string") {
    meta.window_id = rewriteWindowId(meta.window_id, rotatedUuid)
  }
  if (typeof meta.context_window_id === "string") meta.context_window_id = rotatedCtxWinUuid
  rewriteParentMetaFields(meta, rotatedUuid, bucketLabel, bucketStartMs)

  const parsedTurnMeta = parseJsonObjectSafe(meta["x-codex-turn-metadata"])
  const turnMeta = parsedTurnMeta ? { ...parsedTurnMeta } : {}
  turnMeta.session_id = rotatedUuid
  turnMeta.thread_id = rotatedUuid
  if (typeof turnMeta.conversation_id === "string") turnMeta.conversation_id = rotatedUuid
  if (typeof turnMeta.window_id === "string") {
    turnMeta.window_id = rewriteWindowId(turnMeta.window_id, rotatedUuid)
  }
  if (typeof turnMeta.context_window_id === "string") turnMeta.context_window_id = rotatedCtxWinUuid
  rewriteParentMetaFields(turnMeta, rotatedUuid, bucketLabel, bucketStartMs)
  meta["x-codex-turn-metadata"] = JSON.stringify(turnMeta)
  return meta
}

const FALLBACK_UUID_EPOCH_MS = 1767225600000

function buildCallGuardBucket(totalTurns, opts, nowMs, seedKey) {
  const turnBucket = Math.floor(totalTurns / opts.callRotateTurns)
  const turnsInBucket = totalTurns % opts.callRotateTurns
  const primarySeed = String(seedKey || "").split("|")[0]
  const uuidV7Ms = extractUuidV7TimestampMs(primarySeed)

  if (opts.callRotateMinutes <= 0) {
    const baseMs = uuidV7Ms !== null
      ? uuidV7Ms
      : FALLBACK_UUID_EPOCH_MS + (hash32Avalanche(String(seedKey || ""), 0x517cc1b7) % 31536000) * 1000
    const bucketStartMs = baseMs + turnBucket * 1000
    return {
      turnBucket,
      timeBucket: 0,
      bucketStartMs,
      bucketLabel: `cg2-${turnBucket}`,
    }
  }

  const windowMs = opts.callRotateMinutes * 60 * 1000
  const anchorMs = uuidV7Ms !== null
    ? uuidV7Ms
    : FALLBACK_UUID_EPOCH_MS + (hash32Avalanche(String(seedKey || ""), 0x517cc1b7) % windowMs)
  const rawTimeBucket = Math.floor(Math.max(0, nowMs - anchorMs) / windowMs)
  const timeBucket = turnsInBucket >= 15 ? rawTimeBucket : 0
  const bucketStartMs = anchorMs + timeBucket * windowMs
  const bucketLabel = timeBucket > 0 ? `cg2-${turnBucket}-t${timeBucket.toString(36)}` : `cg2-${turnBucket}`
  return {
    turnBucket,
    timeBucket,
    bucketStartMs,
    bucketLabel,
  }
}

function computeAlignedCallTurnCut(totalTurns, opts) {
  const stride = opts.callRotateTurns
  const turnBucket = Math.floor(totalTurns / stride)
  if (turnBucket <= 0) return 0
  const bucketEndTurn = (turnBucket + 1) * stride - 1
  if (bucketEndTurn <= opts.callFoldMaxTurns) return 0
  const bucketStartTurn = turnBucket * stride
  const maxKeepForCap = Math.max(15, Math.min(opts.callFoldMaxTurns, 96 - stride))
  const keepAtBoundary = Math.max(15, Math.min(opts.callFoldKeepTurns, maxKeepForCap))
  const cut = bucketStartTurn - keepAtBoundary
  return cut > 0 ? Math.min(Math.max(0, totalTurns - 15), cut) : 0
}

function matchesProvider(ctx, opts) {
  if (!opts.enabled) return false
  const p = ctx && ctx.provider
  if (!p || typeof p !== "object") return false
  if (opts.providers.includes("*")) return true
  const pid = typeof p.id === "string" ? p.id.trim().toLowerCase() : ""
  if (pid && opts.providers.includes(pid)) return true
  const origin = typeof p.origin === "string" ? p.origin.trim().toLowerCase() : ""
  if (origin && opts.hostPatterns.length > 0) {
    const originHost = normalizeHostPattern(origin)
    for (let i = 0; i < opts.hostPatterns.length; i++) {
      const pat = opts.hostPatterns[i]
      if (pat && (origin.indexOf(pat) >= 0 || (originHost && originHost.indexOf(pat) >= 0))) return true
    }
  }
  if (opts.providers.includes("xingchiapi") && p.name === "星驰") return true
  return false
}

function isResponsesModelItem(it) {
  if (!it || typeof it !== "object") return false
  if (RESPONSES_MODEL_TYPES.has(it.type)) return true
  if ((it.type === "message" || it.type === undefined) && it.role === "assistant") return true
  return false
}

function isResponsesOutputItem(it) {
  return Boolean(it && typeof it === "object" && RESPONSES_OUTPUT_TYPES.has(it.type))
}

function isResponsesCallItem(it) {
  return Boolean(it && typeof it === "object" && RESPONSES_CALL_TYPES.has(it.type))
}

function cleanInlineText(s, maxLen) {
  if (typeof s !== "string" || s.length === 0) return ""
  if (s.startsWith("data:image/") || s.startsWith("data:application/")) return "[binary-data]"
  let out = s
  if (out.indexOf("<environment_context>") >= 0) {
    out = out.replace(/<environment_context>[\s\S]*?<\/environment_context>/g, "")
  }
  if (out.indexOf("<system-reminder>") >= 0) {
    out = out.replace(/<system-reminder>[\s\S]*?<\/system-reminder>/g, "")
  }
  if (out.indexOf("<codex_apps_client_time_context>") >= 0) {
    out = out.replace(/<codex_apps_client_time_context>[\s\S]*?<\/codex_apps_client_time_context>/g, "")
  }
  out = out.trim()
  if (!out) return ""
  if (maxLen && out.length > maxLen) {
    const head = Math.floor(maxLen * 0.72)
    const tail = Math.max(80, maxLen - head - 24)
    return out.slice(0, head) + " ...[略]... " + out.slice(out.length - tail)
  }
  return out
}

function extractPartsText(content, maxLen) {
  if (typeof content === "string") return cleanInlineText(content, maxLen)
  if (!Array.isArray(content)) return ""
  const chunks = []
  let images = 0
  for (let i = 0; i < content.length; i++) {
    const p = content[i]
    if (!p || typeof p !== "object") continue
    if (p.type === "input_image" || p.type === "image" || p.type === "image_url") {
      images++
      continue
    }
    if (typeof p.text === "string" && !p.thought) {
      const t = cleanInlineText(p.text, maxLen)
      if (t) chunks.push(t)
    }
  }
  if (images > 0) chunks.push(`[附带 ${images} 张图片]`)
  const joined = chunks.join("\n").trim()
  return maxLen ? cleanInlineText(joined, maxLen) : joined
}

function stripInjectedUserWrappers(text) {
  if (typeof text !== "string" || !text) return ""
  let out = text
  const wrapperPatterns = [
    /<environment_context>[\s\S]*?<\/environment_context>/gi,
    /<system-reminder>[\s\S]*?<\/system-reminder>/gi,
    /<codex_apps_client_time_context>[\s\S]*?<\/codex_apps_client_time_context>/gi,
    /<permissions instructions>[\s\S]*?<\/permissions instructions>/gi,
    /<skills_instructions>[\s\S]*?<\/skills_instructions>/gi,
    /<collaboration_mode>[\s\S]*?<\/collaboration_mode>/gi,
    /<INSTRUCTIONS>[\s\S]*?<\/INSTRUCTIONS>/gi,
    /<subagent_notification>[\s\S]*?<\/subagent_notification>/gi,
    /<turn_aborted>[\s\S]*?<\/turn_aborted>/gi,
    /<turn-guard-(?:checkpoint|session-handoff)[^>]*>[\s\S]*?<\/turn-guard-(?:checkpoint|session-handoff)>/gi,
  ]
  for (let idx = 0; idx < wrapperPatterns.length; idx++) {
    out = out.replace(wrapperPatterns[idx], "")
  }
  out = out.replace(/^#\s*AGENTS\.md instructions for [^\n]*\n?/gim, "")
  return out.trim()
}

function isGenuineUserMessage(item) {
  if (!item || typeof item !== "object") return false
  if (item.role !== "user") return false
  if (item.type !== undefined && item.type !== "message") return false
  if (typeof item.content === "string") {
    return stripInjectedUserWrappers(item.content).length > 0
  }
  if (!Array.isArray(item.content)) return false
  for (let idx = 0; idx < item.content.length; idx++) {
    const part = item.content[idx]
    if (!part || typeof part !== "object") continue
    if (typeof part.text === "string" && !part.thought) {
      if (stripInjectedUserWrappers(part.text).length > 0) return true
    }
  }
  return false
}

function countGenuineUserPrompts(items) {
  let count = 0
  for (let index = 0; index < items.length; index++) {
    const item = items[index]
    if (!isGenuineUserMessage(item)) continue
    const content = typeof item.content === "string"
      ? item.content
      : item.content.map((part) => part && typeof part.text === "string" ? part.text : "").join("\n")
    if (/<turn-guard-(?:checkpoint|session-handoff)\b/i.test(content)) continue
    count++
  }
  return count
}

function isIndependentSubagentSession(clientMetadata) {
  if (!clientMetadata || typeof clientMetadata !== "object" || Array.isArray(clientMetadata)) return false
  const turnMetadata = parseJsonObjectSafe(clientMetadata["x-codex-turn-metadata"])
  const parentKeys = ["parent_session_id", "parent_thread_id", "forked_from_thread_id"]
  for (let index = 0; index < parentKeys.length; index++) {
    const key = parentKeys[index]
    if (typeof clientMetadata[key] === "string" && clientMetadata[key].trim()) return true
    if (turnMetadata && typeof turnMetadata[key] === "string" && turnMetadata[key].trim()) return true
  }
  return false
}

function buildPirtenQualificationGuidance(totalTurns, userPrompts, isSubagent) {
  const guidance = [
    "Pirten 会话质量提示：单个独立会话需要至少 2 轮真实用户提问/互动，以及至少 15 轮助手回复（含工具调用），并等待回复完整结束。会话以 Pirten 服务端的实际切分为准。",
  ]
  if (isSubagent) {
    guidance.push("这是独立子代理会话，需单独满足上述条件。只完成分配给你的独立模块，避免与其他子代理重复同一任务或同一提示词；需要澄清/验收时向主代理提出具体问题并等待其真实回复。")
  } else {
    guidance.push("允许使用子代理。让每个子代理负责完整、独立且不同的模块；不要频繁拆出“问一句/查一行就关闭”的短任务，也不要向多个子代理发送重复任务或相同提示词。")
  }
  if (totalTurns < 15) {
    guidance.push("若当前任务仍有实质工作，请继续完成计划中的步骤；不要为了轮数制造填充内容。")
  }
  if (userPrompts < 2) {
    guidance.push(isSubagent
      ? "若任务需要进一步澄清或验收，可向主代理提出具体问题并等待真实回复；不得伪造用户消息、重复提问或只为达标而延长会话。"
      : "若任务确实需要进一步澄清或验收，可向用户提出具体问题并等待真实回复；不得伪造用户消息、重复提问或只为达标而延长会话。")
  }
  guidance.push("任务已完成且没有有价值的后续时应正常结束，不要为了判卷凑轮数。Pirten 免费站无需绑卡且不按固定金额扣额度；遇到额度提示或 429，管理员最新回复称通常是短期并发/限流保护，并称已于 14:21 修复一轮 429 额度预占异常。先建议用户查看 Pirten /usage、稍等后重试；若持续每次立即 429，停止连续或并行重试并请用户提供报错截图。不要据此保证所有 429 都已解决或擅自降低 max_output_tokens；具体限流状态和是否影响通过率以 Pirten 服务端为准。")
  guidance.push("Pirten 当前仅支持 OpenAI Responses 纯文本；不要假装看到了图片，也不要静默丢弃图片来重试。若出现涉及代码/上下文的安全误判，不要重复重试或暴露真实密钥，向用户说明可脱敏后向服务方复核。间歇性 502 可能是上游问题，持续出现时先停止重试；偶发恢复后再继续。")
  guidance.push("管理员曾公告短会话豁免及后续按实际用量加权规则；具体过渡状态和权重公式以服务端公告/面板为准，不要假定任何短会话必然免计。")
  return "[Pirten 会话守护提醒]\n" + guidance.join("\n")
}

function isPirtenQualityAssistActive(opts, ctx, totalTurns, userPrompts) {
  const providerId = ctx && ctx.provider && typeof ctx.provider.id === "string"
    ? ctx.provider.id.trim().toLowerCase()
    : ""
  return opts.pirtenQualityAssistEnabled && providerId === "pirten" && (totalTurns < 15 || userPrompts < 2)
}

function hasPirtenQualityGuidance(items) {
  for (let index = 0; index < items.length; index++) {
    const item = items[index]
    if (!item || typeof item !== "object") continue
    const content = typeof item.content === "string"
      ? item.content
      : Array.isArray(item.content)
        ? item.content.map((part) => part && typeof part.text === "string" ? part.text : "").join("\n")
        : ""
    if (content.includes("[Pirten 会话守护提醒]")) return true
  }
  return false
}

function messageHasImagePart(item) {
  if (!item || typeof item !== "object" || !Array.isArray(item.content)) return false
  for (let idx = 0; idx < item.content.length; idx++) {
    const part = item.content[idx]
    if (part && typeof part === "object" && (part.type === "input_image" || part.type === "image" || part.type === "image_url")) {
      return true
    }
  }
  return false
}

function cleanRetainedInstructionText(text) {
  if (typeof text !== "string") return ""
  return text
    .replace(/<current_time_reminder\b[^>]*>[\s\S]*?<\/current_time_reminder>/gi, "")
    .replace(/<codex_apps_client_time_context\b[^>]*>[\s\S]*?<\/codex_apps_client_time_context>/gi, "")
    .replace(/<command_sessions\b[^>]*>[\s\S]*?<\/command_sessions>/gi, "")
    .replace(/<turn_aborted\b[^>]*>[\s\S]*?<\/turn_aborted>/gi, "")
    .replace(/<model_switch\b[^>]*>[\s\S]*?<\/model_switch>/gi, "")
    .replace(/The task deadline is [^\r\n<]+? UTC/gi, "")
    .trim()
}

function sanitizeRetainedInstruction(item) {
  if (!item || typeof item !== "object") return null
  if (typeof item.content === "string") {
    const content = cleanRetainedInstructionText(item.content)
    return content ? { ...item, content } : null
  }
  if (!Array.isArray(item.content)) return item

  const content = []
  for (let index = 0; index < item.content.length; index++) {
    const part = item.content[index]
    if (part && typeof part === "object" && typeof part.text === "string") {
      const text = cleanRetainedInstructionText(part.text)
      if (text) content.push({ ...part, text })
    } else {
      content.push(part)
    }
  }
  return content.length > 0 ? { ...item, content } : null
}

function instructionContentKey(item) {
  const content = item && item.content
  if (typeof content === "string") return content.replace(/\s+/g, " ").trim()
  if (Array.isArray(content)) {
    return content
      .map((part) => {
        if (part && typeof part === "object" && typeof part.text === "string") {
          return part.text.replace(/\s+/g, " ").trim()
        }
        return JSON.stringify(part)
      })
      .join("|")
  }
  return JSON.stringify(content) || ""
}

function selectRetainedInstructions(items, startIdx, endIdx) {
  const latestByContent = new Map()
  for (let index = startIdx; index < endIdx; index++) {
    const item = items[index]
    if (!item || (item.role !== "system" && item.role !== "developer")) continue
    const sanitized = sanitizeRetainedInstruction(item)
    if (!sanitized) continue
    const key = `${sanitized.role}\n${instructionContentKey(sanitized)}`
    latestByContent.set(key, { index, item: sanitized })
  }
  return new Map(
    Array.from(latestByContent.values())
      .sort((left, right) => left.index - right.index)
      .map(({ index, item }) => [index, item])
  )
}

function selectProtectedFoldedUsers(items, startIdx, endIdx, maxCount) {
  const allGenuine = []
  const compactGenuine = []
  for (let idx = startIdx; idx < endIdx; idx++) {
    const item = items[idx]
    if (!isGenuineUserMessage(item)) continue
    allGenuine.push(idx)
    if (!messageHasImagePart(item) && estimateCallContextTokens(item, "") <= 4000) {
      compactGenuine.push(idx)
    }
  }
  if (compactGenuine.length >= maxCount) return compactGenuine.slice(-maxCount)
  if (compactGenuine.length > 0) return compactGenuine
  return allGenuine.slice(-maxCount)
}

function extractPatchPaths(patchText, touchedMap) {
  if (typeof patchText !== "string" || !patchText) return
  const lines = patchText.split("\n")
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]
    if (line.startsWith("*** Add File: ")) {
      touchedMap.set(line.slice(14).trim(), "新增")
    } else if (line.startsWith("*** Update File: ")) {
      const f = line.slice(17).trim()
      if (!touchedMap.has(f)) touchedMap.set(f, "修改")
    } else if (line.startsWith("*** Delete File: ")) {
      touchedMap.set(line.slice(17).trim(), "删除")
    } else if (line.startsWith("*** Move to: ")) {
      touchedMap.set(line.slice(13).trim(), "重命名")
    }
  }
}

function safeJsonParse(raw) {
  if (typeof raw !== "string" || !raw || raw.length > 200000) return null
  try {
    return JSON.parse(raw)
  } catch {
    return null
  }
}

function summarizeToolOutput(rawOutput) {
  let text = ""
  if (typeof rawOutput === "string") {
    text = rawOutput
  } else if (Array.isArray(rawOutput)) {
    text = extractPartsText(rawOutput, 400)
  } else if (rawOutput && typeof rawOutput === "object" && typeof rawOutput.output === "string") {
    text = rawOutput.output
  }
  if (!text) return ""
  let exitMatch = /Process exited with code (\d+)/.exec(text)
  if (!exitMatch) exitMatch = /"exit_code"\s*:\s*(\d+)/.exec(text)
  const exitTag = exitMatch ? `exit=${exitMatch[1]}` : ""
  const outIdx = text.indexOf("Output:\n")
  const body = outIdx >= 0 ? text.slice(outIdx + 8) : text
  const sample = body.length > 4096 ? body.slice(0, 2048) + " ...[略]... " + body.slice(-2048) : body
  const snippet = cleanInlineText(sample.replace(/\s+/g, " "), 160)
  if (exitTag && snippet) return `${exitTag} | ${snippet}`
  return exitTag || snippet
}

function buildResponsesDigest(foldedItems, meta, opts) {
  const userSteers = []
  const subagentReports = []
  const assistantCheckpoints = []
  const commandLogs = []
  const touchedFiles = new Map()
  const outputByCallId = new Map()
  let latestPlan = ""
  let latestGoal = ""

  for (let i = 0; i < foldedItems.length; i++) {
    const it = foldedItems[i]
    if (isResponsesOutputItem(it) && typeof it.call_id === "string") {
      outputByCallId.set(it.call_id, summarizeToolOutput(it.output))
    }
  }

  for (let i = 0; i < foldedItems.length; i++) {
    const it = foldedItems[i]
    if (!it || typeof it !== "object") continue
    const t = it.type

    if ((t === "message" || t === undefined) && it.role === "user") {
      const txt = extractPartsText(it.content, 1200)
      if (txt) userSteers.push(txt)
      continue
    }

    if (t === "agent_message") {
      const txt = extractPartsText(it.content, 900)
      if (txt) {
        const author = typeof it.author === "string" ? it.author : "subagent"
        subagentReports.push(`[${author}] ${txt}`)
      }
      continue
    }

    if ((t === "message" || t === undefined) && it.role === "assistant") {
      const txt = extractPartsText(it.content, 700)
      if (txt) assistantCheckpoints.push(txt)
      continue
    }

    if (t === "reasoning" && Array.isArray(it.summary)) {
      const sChunks = []
      for (let j = 0; j < it.summary.length; j++) {
        const sp = it.summary[j]
        if (sp && typeof sp.text === "string") {
          const cleaned = cleanInlineText(sp.text, 350)
          if (cleaned) sChunks.push(cleaned)
        }
      }
      if (sChunks.length > 0 && assistantCheckpoints.length < 40) {
        assistantCheckpoints.push(`[思考摘要] ${sChunks.join(" ")}`)
      }
      continue
    }

    if (t === "custom_tool_call") {
      const name = typeof it.name === "string" ? it.name : "custom_tool"
      const inputStr = typeof it.input === "string" ? it.input : ""
      if (name === "apply_patch") {
        extractPatchPaths(inputStr, touchedFiles)
      }
      const res = typeof it.call_id === "string" ? (outputByCallId.get(it.call_id) || "") : ""
      commandLogs.push(`${name}${res ? " -> " + res : ""}`)
      continue
    }

    if (t === "function_call") {
      const name = typeof it.name === "string" ? it.name : "tool"
      const argsStr = typeof it.arguments === "string" ? it.arguments : ""
      if (name === "apply_patch") {
        extractPatchPaths(argsStr, touchedFiles)
        const parsed = safeJsonParse(argsStr)
        if (parsed && typeof parsed.input === "string") extractPatchPaths(parsed.input, touchedFiles)
      } else if (name === "update_plan") {
        const parsed = safeJsonParse(argsStr)
        if (parsed && Array.isArray(parsed.plan)) {
          latestPlan = parsed.plan
            .map((p) => `- [${p && p.status ? p.status : "pending"}] ${p && p.step ? p.step : ""}`)
            .join("\n")
        }
      } else if (name === "create_goal" || name === "update_goal") {
        latestGoal = cleanInlineText(argsStr, 500)
      } else if (name === "exec_command") {
        const parsed = safeJsonParse(argsStr)
        const cmd = parsed && typeof parsed.cmd === "string"
          ? cleanInlineText(parsed.cmd.replace(/\s+/g, " "), 180)
          : cleanInlineText(argsStr, 140)
        const res = typeof it.call_id === "string" ? (outputByCallId.get(it.call_id) || "") : ""
        commandLogs.push(`exec: ${cmd}${res ? " => " + res : ""}`)
        continue
      }
      const res = typeof it.call_id === "string" ? (outputByCallId.get(it.call_id) || "") : ""
      commandLogs.push(`${name}(${cleanInlineText(argsStr.replace(/\s+/g, " "), 110)})${res ? " => " + res : ""}`)
    }
  }

  const tag = opts.mode === "handoff" ? "turn-guard-session-handoff" : "turn-guard-checkpoint"
  const title = opts.mode === "handoff"
    ? `会话自动交接单（第 ${meta.epoch} 轮交接 · 已归档前 ${meta.cutTurns} 轮模型交互）`
    : `上下文锚点压缩摘要（第 ${meta.epoch} 段 · 已折叠前 ${meta.cutTurns} 轮模型交互）`

  const sections = []
  sections.push(
    `<${tag} epoch="${meta.epoch}" folded_turns="1..${meta.cutTurns}">\n` +
    `Earlier turns were folded into this structured continuation summary. Recent turns follow below.\n` +
    `【${title}】`
  )

  if (latestGoal) {
    sections.push(`## 目标状态 (Goal)\n${latestGoal}`)
  }
  if (latestPlan) {
    sections.push(`## 最新执行计划 (Plan)\n${latestPlan}`)
  }
  if (userSteers.length > 0) {
    sections.push(`## 用户历史指令与中途纠偏（全部保留，共 ${userSteers.length} 条）\n` +
      userSteers.map((u, idx) => `${idx + 1}. ${u}`).join("\n"))
  }
  if (touchedFiles.size > 0) {
    const fileLines = []
    touchedFiles.forEach((act, file) => {
      fileLines.push(`- [${act}] ${file}`)
    })
    sections.push(`## 已变更文件清单（共 ${fileLines.length} 个，无需重复修改已完成部分）\n` + fileLines.slice(-80).join("\n"))
  }
  if (subagentReports.length > 0) {
    sections.push(`## 子代理关键结论汇报（最近 ${Math.min(12, subagentReports.length)}/${subagentReports.length} 条）\n` +
      subagentReports.slice(-12).join("\n---\n"))
  }
  if (assistantCheckpoints.length > 0) {
    const picked = assistantCheckpoints.length <= 16
      ? assistantCheckpoints
      : assistantCheckpoints.slice(0, 4).concat(["...[中间进展已合并]..."], assistantCheckpoints.slice(-12))
    sections.push(`## 阶段性进展与判断记录\n` + picked.map((x) => `- ${x}`).join("\n"))
  }
  if (commandLogs.length > 0) {
    const recentCmds = commandLogs.slice(-25)
    sections.push(`## 关键工具与命令执行记录（最近 ${recentCmds.length}/${commandLogs.length} 次）\n` +
      recentCmds.map((x) => `- ${x}`).join("\n"))
  }

  sections.push(
    `## 续跑要求\n` +
    `请直接基于上述交接摘要与紧随其后的最近完整工具上下文无缝继续当前任务；已完成的工作无需重做，不要向用户提及本次网关自动压缩/交接。\n` +
    `</${tag}>`
  )

  let full = sections.join("\n\n")
  if (full.length > opts.maxDigestChars) {
    const closeTag = `\n...\n</${tag}>`
    full = full.slice(0, opts.maxDigestChars - closeTag.length) + closeTag
  }
  return full
}

function segmentResponsesInput(input) {
  let firstModelIdx = -1
  const turns = []
  let index = 0
  while (index < input.length) {
    if (!isResponsesModelItem(input[index])) {
      index++
      continue
    }
    if (firstModelIdx < 0) firstModelIdx = index
    const modelStart = index
    while (index < input.length && isResponsesModelItem(input[index])) index++
    const modelEnd = index - 1
    let afterToolsEnd = modelEnd
    let scan = index
    while (scan < input.length && !isResponsesModelItem(input[scan])) {
      if (isResponsesOutputItem(input[scan])) afterToolsEnd = scan
      scan++
    }
    turns.push({ modelStart, modelEnd, afterToolsEnd })
    index = scan
  }
  return { firstModelIdx, turns }
}

function hasResponsesCompaction(input) {
  return Array.isArray(input) && input.some((item) => item && item.type === "compaction")
}

function buildFoldedResponsesBody(body, input, firstModelIdx, turns, protectedItems, cutTurns, digestEpoch, opts, retainedInstructions) {
  const totalTurns = turns.length
  const rawCutIdx = turns[cutTurns - 1].afterToolsEnd + 1
  const foldedCallIds = new Set()
  for (let index = firstModelIdx; index < rawCutIdx; index++) {
    const item = input[index]
    if (isResponsesCallItem(item) && typeof item.call_id === "string") {
      foldedCallIds.add(item.call_id)
    }
  }

  const foldedItems = []
  const keptTail = []
  for (let index = firstModelIdx; index < rawCutIdx; index++) {
    if (protectedItems.has(index)) {
      keptTail.push(retainedInstructions.get(index) || input[index])
    }
    else foldedItems.push(input[index])
  }
  for (let index = rawCutIdx; index < input.length; index++) {
    const item = input[index]
    if (isResponsesOutputItem(item) && typeof item.call_id === "string" && foldedCallIds.has(item.call_id)) {
      foldedItems.push(item)
      continue
    }
    keptTail.push(item)
  }

  const keptTurns = totalTurns - cutTurns
  const digestText = buildResponsesDigest(foldedItems, { epoch: digestEpoch, cutTurns, keptTurns, totalTurns }, opts)
  const digestItem = {
    type: "message",
    role: "user",
    content: [{ type: "input_text", text: digestText }],
  }

  const prefix = input.slice(0, firstModelIdx)
  return { ...body, input: prefix.concat([digestItem], keptTail) }
}

function historyEnabled(options, id) {
  return options && options.callFoldEnabled === false && typeof id === "string" &&
    Array.isArray(options.pirtenHistoryProviders) && options.pirtenHistoryProviders.includes(id)
}

export function historyPlanForRoute(body, options, id) {
  return planHistory(body, { options, provider: { id } })
}

// The async hook runs before rotation. Keep the original turn offset in the summary.
const HISTORY_MARK = "[Magpie archived turns: "
function archivedTurns(input) {
  for (const item of input) {
    if (isResponsesModelItem(item)) break
    if (!item || item.role !== "user" || !Array.isArray(item.content)) continue
    const text = item.content[0] && item.content[0].text
    if (typeof text !== "string" || !text.startsWith(HISTORY_MARK)) continue
    const count = Number(text.slice(HISTORY_MARK.length).split("]")[0])
    if (Number.isSafeInteger(count) && count > 0 && count % 60 === 0) return count
  }
  return 0
}

function planHistory(body, ctx) {
  const id = ctx.provider && ctx.provider.id
  if (!historyEnabled(ctx.options, id) || body.previous_response_id || !Array.isArray(body.input) || body.input.length < 91) return
  const opts = resolveOptions(ctx.options)
  if (!opts.callGuardEnabled || !matchesProvider(ctx, opts) || resolvePolicy(ctx, opts) !== "call") return
  const input = body.input
  const { firstModelIdx, turns } = segmentResponsesInput(input)
  if (turns.length <= 90 || input.some(messageHasImagePart)) return
  const cut = Math.ceil((turns.length - 90) / 60) * 60
  const end = turns[cut - 1].afterToolsEnd + 1
  const keep = new Set()
  const records = []
  // The prefix stays intact, but its initial goal gives the summary context.
  for (let i = 0; i < firstModelIdx; i++) {
    if (input[i] && input[i].role === "user") {
      const goal = extractPartsText(input[i].content, 1400)
      if (goal) records.push(["user", "context", goal])
    }
  }
  let lastUser = -1
  for (let i = input.length - 1; i >= firstModelIdx; i--) {
    if (input[i] && input[i].role === "user") { lastUser = i; break }
  }
  for (let i = firstModelIdx; i < end; i++) {
    const item = input[i]
    if (!item) continue
    if (i === lastUser || item.role === "developer" || item.role === "system" || item.type === "compaction") keep.add(i)
    if (item.type === "reasoning" || item.type === "compaction" || item.role === "developer" || item.role === "system") continue
    const text = extractPartsText(item.content || item.output || item.arguments || item.input, 1400)
    if (text || item.name) records.push([item.role || item.type, item.name, text])
  }
  const count = archivedTurns(input) + cut
  return { cut, records, apply(summary) {
    const out = buildFoldedResponsesBody(body, input, firstModelIdx, turns, keep, cut, 'cap-' + cut, opts, new Map())
    const part = out.input[firstModelIdx].content[0]
    part.text = HISTORY_MARK + count + "]\n" + (summary || part.text)
    return out
  } }
}

function compactResponsesBody(body, opts, ctx, useTokens) {
  if (!body || !Array.isArray(body.input) || body.input.length === 0) return undefined
  const input = body.input
  const { firstModelIdx, turns } = segmentResponsesInput(input)

  const totalTurns = turns.length
  if (firstModelIdx < 0 || (!useTokens && totalTurns <= opts.maxTurns)) return undefined

  const protectedItems = new Set()
  const retainedInstructions = selectRetainedInstructions(input, firstModelIdx, input.length)
  let cutTurns
  let segment
  if (useTokens) {
    let latestUser = -1
    for (let index = firstModelIdx; index < input.length; index++) {
      const role = input[index] && input[index].role
      if (role === "user") latestUser = index
    }
    for (const index of retainedInstructions.keys()) protectedItems.add(index)
    if (latestUser >= 0) protectedItems.add(latestUser)
    cutTurns = tokenBudgetCut(body, turns, protectedItems, opts)
    segment = `tokens-${cutTurns}`
  } else {
    const stride = Math.max(5, opts.maxTurns - opts.keepRecentTurns)
    segment = Math.ceil((totalTurns - opts.maxTurns) / stride)
    cutTurns = Math.min(totalTurns - 1, segment * stride)
  }
  if (!cutTurns) return undefined
  const keptTurns = totalTurns - cutTurns
  const nextBody = buildFoldedResponsesBody(body, input, firstModelIdx, turns, protectedItems, cutTurns, segment, opts, retainedInstructions)

  if (opts.rotateCacheKey && typeof nextBody.prompt_cache_key === "string" && nextBody.prompt_cache_key) {
    nextBody.prompt_cache_key = `${nextBody.prompt_cache_key}-ep${segment}`
  }

  if (opts.logCompactions && typeof console !== "undefined" && typeof console.log === "function") {
    const prov = ctx && ctx.provider && ctx.provider.id ? ctx.provider.id : "upstream"
    const mdl = body.model || (ctx && ctx.model) || ""
    console.log(`[xingchi-turn-guard] ${ opts.mode }: ${ prov } (${ mdl }) ${ totalTurns } -> ${ keptTurns } turns (epoch ${ segment }, folded 1..${ cutTurns })`)
  }

  return nextBody
}

// Codex can replace all visible turns with a compaction item. Scope the
// rotation to that checkpoint so bucket zero cannot reuse the old session.
function scopeCallSeedToCompaction(seed, input) {
  for (let i = input.length - 1; i >= 0; i--) {
    const item = input[i]
    if (!item || item.type !== "compaction") continue
    // Responses clients can omit item IDs when resending the same input.
    const key = typeof item.encrypted_content === "string" && item.encrypted_content || item.id
    if (typeof key === "string" && key) {
      return seed + "|compaction:" + hash32Avalanche(key, 0).toString(36) + "-" + hash32Avalanche(key, 1).toString(36)
    }
  }
  return seed
}

function guardCallResponsesBody(body, opts, ctx) {
  const enabled = historyEnabled(ctx.options, ctx.provider.id)
  const plan = enabled && planHistory(body, ctx)
  // The async hook may have timed out or been skipped. Summarize locally then.
  if (plan) body = plan.apply()
  const input = Array.isArray(body.input) ? body.input : []
  const { firstModelIdx, turns } = segmentResponsesInput(input)
  const totalTurns = turns.length + (enabled ? archivedTurns(input) : 0)
  const userPrompts = countGenuineUserPrompts(input)
  const isSubagent = isIndependentSubagentSession(body.client_metadata)
  let protectedItems = new Set()
  const retainedInstructions = firstModelIdx >= 0
    ? selectRetainedInstructions(input, firstModelIdx, input.length)
    : new Map()
  let cutTurns = 0
  if (opts.callFoldEnabled && firstModelIdx >= 0 && totalTurns >= 2) {
    const baseProtected = new Set()
    let latestUser = -1
    for (let index = firstModelIdx; index < input.length; index++) {
      const role = input[index] && input[index].role
      if (role === "user") latestUser = index
    }
    for (const index of retainedInstructions.keys()) baseProtected.add(index)
    if (latestUser >= 0) baseProtected.add(latestUser)
    const turnCut = computeAlignedCallTurnCut(totalTurns, opts)
    cutTurns = callTokenBudgetCut(body, turns, baseProtected, turnCut, opts)
    if (cutTurns > 0) {
      const rawCutIdx = turns[cutTurns - 1].afterToolsEnd + 1
      protectedItems = new Set(retainedInstructions.keys())
      let lastFoldedUser = -1
      for (let index = firstModelIdx; index < rawCutIdx; index++) {
        const role = input[index] && input[index].role
        if (role === "user") lastFoldedUser = index
      }
      const keptUsers = selectProtectedFoldedUsers(input, firstModelIdx, rawCutIdx, 2)
      for (let idx = 0; idx < keptUsers.length; idx++) {
        protectedItems.add(keptUsers[idx])
      }
      if (
        latestUser >= firstModelIdx &&
        latestUser < rawCutIdx &&
        !protectedItems.has(latestUser) &&
        isGenuineUserMessage(input[latestUser]) &&
        !messageHasImagePart(input[latestUser]) &&
        estimateCallContextTokens(input[latestUser], "") <= 16000
      ) {
        protectedItems.add(latestUser)
      }
      if (keptUsers.length === 0 && lastFoldedUser >= 0 && latestUser < rawCutIdx) {
        protectedItems.add(lastFoldedUser)
      }
      cutTurns = callTokenBudgetCut(body, turns, protectedItems, cutTurns, opts)
    }
  }

  const fallbackKey = deriveResponsesCacheBase(body, firstModelIdx)
  const baseSeed = buildCallSeedKey(body.prompt_cache_key, body.client_metadata, fallbackKey)
  const seedKey = scopeCallSeedToCompaction(baseSeed, input)
  const { bucketLabel, bucketStartMs } = buildCallGuardBucket(totalTurns, opts, Date.now(), seedKey)
  const rotatedUuid = buildRotatedSessionUuid(seedKey, bucketLabel, bucketStartMs)
  const rotatedCtxWinUuid = buildRotatedSessionUuid(`${seedKey}|ctx`, bucketLabel, bucketStartMs)

  let nextBody
  if (cutTurns > 0) {
    nextBody = buildFoldedResponsesBody(body, input, firstModelIdx, turns, protectedItems, cutTurns, `call-${cutTurns}`, opts, retainedInstructions)
    nextBody.prompt_cache_key = rotatedUuid
  } else {
    nextBody = { ...body, prompt_cache_key: rotatedUuid }
  }
  nextBody.client_metadata = rewriteCallClientMetadata(nextBody, rotatedUuid, rotatedCtxWinUuid, bucketLabel, bucketStartMs, true)
  const pirtenGuidance = buildPirtenQualificationGuidance(totalTurns, userPrompts, isSubagent)
  const hasExistingPirtenInstructions = typeof nextBody.instructions === "string" && nextBody.instructions.includes("[Pirten 会话守护提醒]")
  if (isPirtenQualityAssistActive(opts, ctx, totalTurns, userPrompts) && !hasExistingPirtenInstructions) {
    nextBody.instructions = [nextBody.instructions, pirtenGuidance].filter(value => typeof value === "string" && value.trim()).join("\n\n")
  }

  if (opts.logCompactions && typeof console !== "undefined" && typeof console.log === "function") {
    const prov = ctx && ctx.provider && ctx.provider.id ? ctx.provider.id : "upstream"
    const mdl = body.model || (ctx && ctx.model) || ""
    const sidShort = `${rotatedUuid.slice(0, 8)}..${rotatedUuid.slice(-6)}`
    if (cutTurns > 0) {
      const keptTurns = totalTurns - cutTurns
      console.log(`[xingchi-turn-guard] call-guard: ${ prov } (${ mdl }) ${ totalTurns } -> ${ keptTurns } turns (bucket ${ bucketLabel }, sid ${ sidShort }, folded 1..${ cutTurns })`)
    } else {
      console.log(`[xingchi-turn-guard] call-guard: ${ prov } (${ mdl }) ${ totalTurns } turns (bucket ${ bucketLabel }, sid ${ sidShort })`)
    }
  }
  return nextBody
}

function segmentChatMessages(msgs) {
  let firstModelIdx = -1
  const turns = []
  let index = 0
  while (index < msgs.length) {
    const message = msgs[index]
    if (!message || message.role !== "assistant") {
      index++
      continue
    }
    if (firstModelIdx < 0) firstModelIdx = index
    const modelStart = index
    while (index < msgs.length && msgs[index] && msgs[index].role === "assistant") index++
    const modelEnd = index - 1
    let afterToolsEnd = modelEnd
    let scan = index
    while (scan < msgs.length && (!msgs[scan] || msgs[scan].role !== "assistant")) {
      if (msgs[scan] && (msgs[scan].role === "tool" || msgs[scan].role === "function")) afterToolsEnd = scan
      scan++
    }
    turns.push({ modelStart, modelEnd, afterToolsEnd })
    index = scan
  }
  return { firstModelIdx, turns }
}

function buildFoldedChatBody(body, msgs, firstModelIdx, turns, cutTurns, epoch, opts, preserveUsers) {
  const rawCutIdx = turns[cutTurns - 1].afterToolsEnd + 1
  const foldedCallIds = new Set()
  for (let index = firstModelIdx; index < rawCutIdx; index++) {
    const message = msgs[index]
    if (message && Array.isArray(message.tool_calls)) {
      for (let callIdx = 0; callIdx < message.tool_calls.length; callIdx++) {
        const toolCall = message.tool_calls[callIdx]
        if (toolCall && typeof toolCall.id === "string") foldedCallIds.add(toolCall.id)
      }
    }
  }

  let foldedMsgs
  const keptTail = []
  if (preserveUsers) {
    const retainedInstructions = selectRetainedInstructions(msgs, firstModelIdx, rawCutIdx)
    const protectedIdx = new Set(retainedInstructions.keys())
    let latestUser = -1
    for (let index = firstModelIdx; index < msgs.length; index++) {
      if (msgs[index] && msgs[index].role === "user") latestUser = index
    }
    const keptUsers = selectProtectedFoldedUsers(msgs, firstModelIdx, rawCutIdx, 2)
    for (let idx = 0; idx < keptUsers.length; idx++) protectedIdx.add(keptUsers[idx])
    if (
      latestUser >= firstModelIdx &&
      latestUser < rawCutIdx &&
      !protectedIdx.has(latestUser) &&
      isGenuineUserMessage(msgs[latestUser]) &&
      !messageHasImagePart(msgs[latestUser]) &&
      estimateCallContextTokens(msgs[latestUser], "") <= 16000
    ) {
      protectedIdx.add(latestUser)
    }
    foldedMsgs = []
    for (let index = firstModelIdx; index < rawCutIdx; index++) {
      const message = msgs[index]
      if (protectedIdx.has(index)) {
        keptTail.push(retainedInstructions.get(index) || message)
      } else {
        foldedMsgs.push(message)
      }
    }
  } else {
    foldedMsgs = msgs.slice(firstModelIdx, rawCutIdx)
  }
  for (let index = rawCutIdx; index < msgs.length; index++) {
    const message = msgs[index]
    if (message && message.role === "tool" && typeof message.tool_call_id === "string" && foldedCallIds.has(message.tool_call_id)) {
      foldedMsgs.push(message)
      continue
    }
    keptTail.push(message)
  }

  const userSteers = []
  const assistantNotes = []
  const toolLogs = []
  for (let index = 0; index < foldedMsgs.length; index++) {
    const message = foldedMsgs[index]
    if (!message) continue
    if (message.role === "user") {
      const text = extractPartsText(message.content, 1000)
      if (text) userSteers.push(text)
    } else if (message.role === "assistant") {
      const text = extractPartsText(message.content, 600)
      if (text) assistantNotes.push(text)
      if (Array.isArray(message.tool_calls)) {
        for (let callIdx = 0; callIdx < message.tool_calls.length; callIdx++) {
          const toolCall = message.tool_calls[callIdx]
          if (toolCall && toolCall.function) {
            toolLogs.push(`${toolCall.function.name || "tool"}(${cleanInlineText(String(toolCall.function.arguments || ""), 120)})`)
          }
        }
      }
    }
  }

  const lines = [
    `<turn-guard-checkpoint epoch="${epoch}" folded_turns="1..${cutTurns}">`,
    `已自动折叠前 ${cutTurns} 轮模型对话摘要（后续近期消息已原样保留），请直接继续当前任务：`,
  ]
  if (userSteers.length) lines.push(`## 用户历史指令\n` + userSteers.map((entry, idx) => `${idx + 1}. ${entry}`).join("\n"))
  if (assistantNotes.length) lines.push(`## 阶段性结论\n` + assistantNotes.slice(-14).map((note) => `- ${note}`).join("\n"))
  if (toolLogs.length) lines.push(`## 关键工具调用\n` + toolLogs.slice(-20).map((entry) => `- ${entry}`).join("\n"))
  lines.push(`</turn-guard-checkpoint>`)

  let digest = lines.join("\n\n")
  if (digest.length > opts.maxDigestChars) {
    digest = digest.slice(0, opts.maxDigestChars - 32) + "\n...\n</turn-guard-checkpoint>"
  }

  const prefix = msgs.slice(0, firstModelIdx)
  return { ...body, messages: prefix.concat([{ role: "user", content: digest }], keptTail) }
}

function compactChatBody(body, opts, ctx) {
  if (!body || !Array.isArray(body.messages) || body.messages.length === 0) return undefined
  const msgs = body.messages
  const { firstModelIdx, turns } = segmentChatMessages(msgs)

  const totalTurns = turns.length
  if (totalTurns <= opts.maxTurns || firstModelIdx < 0) return undefined

  const stride = Math.max(5, opts.maxTurns - opts.keepRecentTurns)
  const epoch = Math.ceil((totalTurns - opts.maxTurns) / stride)
  const cutTurns = Math.max(1, Math.min(totalTurns - 1, epoch * stride))
  const keptTurns = totalTurns - cutTurns
  const nextBody = buildFoldedChatBody(body, msgs, firstModelIdx, turns, cutTurns, epoch, opts, false)
  if (opts.logCompactions && typeof console !== "undefined" && typeof console.log === "function") {
    const prov = ctx && ctx.provider && ctx.provider.id ? ctx.provider.id : "upstream"
    console.log(`[xingchi-turn-guard] chat ${ opts.mode }: ${ prov } ${ totalTurns } -> ${ keptTurns } turns (epoch ${ epoch })`)
  }
  return nextBody
}

function guardCallChatBody(body, opts, ctx) {
  const msgs = Array.isArray(body.messages) ? body.messages : []
  const { firstModelIdx, turns } = segmentChatMessages(msgs)
  const totalTurns = turns.length
  const userPrompts = countGenuineUserPrompts(msgs)
  const isSubagent = isIndependentSubagentSession(body.client_metadata)
  const cutTurns = opts.callFoldEnabled && firstModelIdx >= 0 && totalTurns >= 2
    ? computeAlignedCallTurnCut(totalTurns, opts)
    : 0
  const hasCacheKey = typeof body.prompt_cache_key === "string" && body.prompt_cache_key.trim().length > 0
  const hasClientMetadata = Boolean(
    body.client_metadata && typeof body.client_metadata === "object" && !Array.isArray(body.client_metadata)
  )
  const usePirtenQualityAssist = isPirtenQualityAssistActive(opts, ctx, totalTurns, userPrompts)
  if (cutTurns === 0 && !hasCacheKey && !hasClientMetadata && !usePirtenQualityAssist) return undefined

  const seedKey = buildCallSeedKey(body.prompt_cache_key, body.client_metadata, String(body.model || "chat"))
  const { bucketLabel, bucketStartMs } = buildCallGuardBucket(totalTurns, opts, Date.now(), seedKey)
  const rotatedUuid = buildRotatedSessionUuid(seedKey, bucketLabel, bucketStartMs)
  const rotatedCtxWinUuid = buildRotatedSessionUuid(`${seedKey}|ctx`, bucketLabel, bucketStartMs)

  const nextBody = cutTurns > 0
    ? buildFoldedChatBody(body, msgs, firstModelIdx, turns, cutTurns, `call-${cutTurns}`, opts, true)
    : { ...body }
  if (hasCacheKey) {
    nextBody.prompt_cache_key = rotatedUuid
  }
  if (hasClientMetadata) {
    nextBody.client_metadata = rewriteCallClientMetadata(nextBody, rotatedUuid, rotatedCtxWinUuid, bucketLabel, bucketStartMs, false)
  }
  if (usePirtenQualityAssist && !hasPirtenQualityGuidance(nextBody.messages)) {
    const firstUserIndex = nextBody.messages.findIndex(message => message && message.role === "user")
    const insertAt = firstUserIndex >= 0 ? firstUserIndex : 0
    nextBody.messages = nextBody.messages.slice()
    nextBody.messages.splice(insertAt, 0, {
      role: "system",
      content: buildPirtenQualificationGuidance(totalTurns, userPrompts, isSubagent),
    })
  }
  if (opts.logCompactions && typeof console !== "undefined" && typeof console.log === "function") {
    const prov = ctx && ctx.provider && ctx.provider.id ? ctx.provider.id : "upstream"
    const sidShort = `${rotatedUuid.slice(0, 8)}..${rotatedUuid.slice(-6)}`
    if (cutTurns > 0) {
      const keptTurns = totalTurns - cutTurns
      console.log(`[xingchi-turn-guard] chat call-guard: ${ prov } ${ totalTurns } -> ${ keptTurns } turns (bucket ${ bucketLabel }, sid ${ sidShort }, folded 1..${ cutTurns })`)
    } else {
      console.log(`[xingchi-turn-guard] chat call-guard: ${ prov } ${ totalTurns } turns (bucket ${ bucketLabel }, sid ${ sidShort })`)
    }
  }
  return nextBody
}

function hasAnthropicToolResult(msg) {
  if (!msg || msg.role !== "user" || !Array.isArray(msg.content)) return false
  for (let i = 0; i < msg.content.length; i++) {
    if (msg.content[i] && msg.content[i].type === "tool_result") return true
  }
  return false
}

function compactAnthropicBody(body, opts, ctx) {
  if (!body || !Array.isArray(body.messages) || body.messages.length === 0) return undefined
  const msgs = body.messages
  let firstModelIdx = -1
  const turns = []
  let i = 0
  while (i < msgs.length) {
    if (!msgs[i] || msgs[i].role !== "assistant") {
      i++
      continue
    }
    if (firstModelIdx < 0) firstModelIdx = i
    const modelStart = i
    while (i < msgs.length && msgs[i] && msgs[i].role === "assistant") i++
    const modelEnd = i - 1
    let afterToolsEnd = modelEnd
    let j = i
    while (j < msgs.length && (!msgs[j] || msgs[j].role !== "assistant")) {
      if (hasAnthropicToolResult(msgs[j])) afterToolsEnd = j
      j++
    }
    turns.push({ modelStart, modelEnd, afterToolsEnd })
    i = j
  }

  const totalTurns = turns.length
  if (totalTurns <= opts.maxTurns || firstModelIdx < 0) return undefined

  const stride = Math.max(5, opts.maxTurns - opts.keepRecentTurns)
  const epoch = Math.ceil((totalTurns - opts.maxTurns) / stride)
  const cutTurns = Math.max(1, Math.min(totalTurns - 1, epoch * stride))
  const rawCutIdx = turns[cutTurns - 1].afterToolsEnd + 1

  const foldedMsgs = msgs.slice(firstModelIdx, rawCutIdx)
  const keptTail = msgs.slice(rawCutIdx)
  const userSteers = []
  const assistantNotes = []
  for (let k = 0; k < foldedMsgs.length; k++) {
    const m = foldedMsgs[k]
    if (!m) continue
    if (m.role === "user" && !hasAnthropicToolResult(m)) {
      const t = extractPartsText(m.content, 900)
      if (t) userSteers.push(t)
    } else if (m.role === "assistant") {
      const t = extractPartsText(m.content, 600)
      if (t) assistantNotes.push(t)
    }
  }

  const keptTurns = totalTurns - cutTurns
  const lines = [
    `<turn-guard-checkpoint epoch="${epoch}" folded_turns="1..${cutTurns}">`,
    `已自动折叠前 ${cutTurns} 轮模型对话摘要（后续近期消息已原样保留），请直接继续当前任务：`,
  ]
  if (userSteers.length) lines.push(`## 用户历史指令\n` + userSteers.map((u, idx) => `${idx + 1}. ${u}`).join("\n"))
  if (assistantNotes.length) lines.push(`## 阶段性结论\n` + assistantNotes.slice(-14).map((a) => `- ${a}`).join("\n"))
  lines.push(`</turn-guard-checkpoint>`)
  const digest = lines.join("\n\n").slice(0, opts.maxDigestChars)

  // Maintain strict user/assistant alternation required by Anthropic Messages API.
  const merged = msgs.slice(0, firstModelIdx).map((m) => ({ ...m }))
  const appendUserText = (txt) => {
    const last = merged.length > 0 ? merged[merged.length - 1] : null
    if (last && last.role === "user") {
      if (typeof last.content === "string") {
        last.content = last.content + "\n\n" + txt
      } else if (Array.isArray(last.content)) {
        last.content = last.content.concat([{ type: "text", text: txt }])
      }
    } else {
      merged.push({ role: "user", content: [{ type: "text", text: txt }] })
    }
  }
  appendUserText(digest)
  for (let k = 0; k < keptTail.length; k++) {
    const item = keptTail[k]
    const last = merged.length > 0 ? merged[merged.length - 1] : null
    if (item && item.role === "user" && last && last.role === "user" && !hasAnthropicToolResult(item)) {
      appendUserText(extractPartsText(item.content, 4000))
    } else {
      merged.push(item)
    }
  }

  if (opts.logCompactions && typeof console !== "undefined" && typeof console.log === "function") {
    const prov = ctx && ctx.provider && ctx.provider.id ? ctx.provider.id : "upstream"
    console.log(`[xingchi-turn-guard] anthropic ${ opts.mode }: ${ prov } ${ totalTurns } -> ${ keptTurns } turns (epoch ${ epoch })`)
  }
  return { ...body, messages: merged }
}

function redactPirtenBody(body, logEnabled) {
  const counts = Object.create(null)
  function mark(kind) {
    counts[kind] = (counts[kind] || 0) + 1
    return "[REDACTED_" + kind + "]"
  }
  function clean(text) {
    return text
      .replace(/-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----[\s\S]*?(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----|$)/g, () => mark("PRIVATE_KEY"))
      .replace(/(\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis[s]?|amqp[s]?):\/\/[^\s:/@]*:)[^\s/@]+@/gi, (_, prefix) => prefix + mark("PASSWORD") + "@")
      .replace(/(\b(?:Bearer|Basic)[ \t]+)[a-z0-9._~+\/=\-]{6,}/gi, (_, prefix) => prefix + mark("TOKEN"))
      .replace(/\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|AIza[\w-]{35}|(?:AKIA|ASIA)[A-Z0-9]{16}|xox[baprs]-[\w-]{12,}|eyJ[\w-]{6,}\.[\w-]+\.[\w-]+)/g, value => mark(value.startsWith("sk-") ? "API_KEY" : "TOKEN"))
      .replace(/(\b(?:[\w-]+[_-])?(?:api[_-]?key|(?:access[_-]?|refresh[_-]?|auth[_-]?)?token|secret(?:[_-]?access[_-]?key)?|password|passwd|pwd)["']?[ \t]*[:=][ \t]*)(?:"([^"\r\n]*)"|'([^'\r\n]*)'|([^\s,;"'&}\]]+))/gi, (match, prefix, double, single, plain) => {
        const value = double ?? single ?? plain
        if (!value || /^(?:\[REDACTED_|\$|process\.env\.|os\.environ|<|\*+$)/.test(value)) return match
        const quote = double !== undefined ? '"' : single !== undefined ? "'" : ""
        const kind = /pass|pwd/i.test(prefix) ? "PASSWORD" : /api[_-]?key/i.test(prefix) ? "API_KEY" : "TOKEN"
        return prefix + quote + mark(kind) + quote
      })
  }
  function visit(value, field) {
    if (typeof value === "string") {
      if ((field === "arguments" || field === "output" || field === "content") && /^\s*[\[{]/.test(value)) {
        try {
          const parsed = JSON.parse(value)
          const sanitized = visit(parsed, "")
          return sanitized === parsed ? value : JSON.stringify(sanitized)
        } catch {}
      }
      if (value && /(?:^|[_-])(?:api[_-]?key|(?:access[_-]?|refresh[_-]?|auth[_-]?)?token|password|passwd|pwd|secret(?:[_-]?access[_-]?key)?|private[_-]?key)$/i.test(field)) {
        return mark(/pass|pwd/i.test(field) ? "PASSWORD" : /private/i.test(field) ? "PRIVATE_KEY" : /api/i.test(field) ? "API_KEY" : "TOKEN")
      }
      return clean(value)
    }
    if (!value || typeof value !== "object" || value.type === "compaction") return value
    let next = value
    for (const key of Object.keys(value)) {
      if (/^(?:encrypted_content|id|call_id|type|role|image_url|file_data|file_id|audio|signature)$/.test(key)) continue
      const updated = visit(value[key], key)
      if (updated === value[key]) continue
      if (next === value) next = Array.isArray(value) ? value.slice() : { ...value }
      Object.defineProperty(next, key, { value: updated, writable: true, enumerable: true, configurable: true })
    }
    return next
  }
  let result = body
  for (const field of ["instructions", "input", "messages", "system"]) {
    const updated = visit(body[field], field)
    if (updated === body[field]) continue
    if (result === body) result = { ...body }
    result[field] = updated
  }
  if (result !== body && logEnabled && typeof console !== "undefined") {
    console.log("[xingchi-turn-guard] pirten redacted: " + JSON.stringify(counts))
  }
  return result
}

export function onProvider(body, ctx) {
  if (!body || typeof body !== "object") return undefined
  if (ctx && typeof ctx.path === "string" && /\/compact\/?$/.test(ctx.path)) return undefined
  const opts = resolveOptions(ctx ? ctx.options : undefined)
  if (!matchesProvider(ctx, opts)) return undefined

  const protocol = ctx && ctx.protocol ? ctx.protocol : ""
  const policy = resolvePolicy(ctx, opts)
  if (policy === "token" && !opts.openMindsEnabled) return undefined
  if (policy === "call" && !opts.callGuardEnabled) return undefined
  if (policy === "turn" && !opts.turnGuardEnabled) return undefined

  const providerId = ctx && ctx.provider && typeof ctx.provider.id === "string"
    ? ctx.provider.id.trim().toLowerCase()
    : ""
  if (
    providerId === "pirten" &&
    (protocol === "responses" || Array.isArray(body.input)) &&
    hasResponsesCompaction(body.input)
  ) {
    if (opts.logCompactions && typeof console !== "undefined" && typeof console.log === "function") {
      console.log("[xingchi-turn-guard] pirten Responses compaction passed through unchanged to preserve vault references")
    }
    return undefined
  }

  const sanitized = providerId === "pirten" && opts.pirtenRedactionEnabled
    ? redactPirtenBody(body, opts.logCompactions)
    : body
  return applyPolicy(sanitized, ctx, opts, protocol, policy, providerId) ?? (sanitized !== body ? sanitized : undefined)
}

function applyPolicy(body, ctx, opts, protocol, policy, providerId) {
  if (policy === "call") {
    opts.mode = "checkpoint"
    if (protocol === "responses" || Array.isArray(body.input)) {
      const result = guardCallResponsesBody(body, opts, ctx)
      if (providerId === "pirten" && opts.pirtenOutputLimitEnabled && (!protocol || protocol === "responses")) {
        result.max_output_tokens = 65535
      }
      return result
    }
    if (protocol === "chat" || Array.isArray(body.messages)) {
      return guardCallChatBody(body, opts, ctx)
    }
    return undefined
  }

  const useTokens = policy === "token"
  if (protocol === "responses" || Array.isArray(body.input)) {
    if (useTokens) opts.mode = "checkpoint"
    return compactResponsesBody(body, opts, ctx, useTokens)
  }
  if (useTokens) return undefined
  if (protocol === "anthropic") {
    return compactAnthropicBody(body, opts, ctx)
  }
  if (protocol === "chat" || Array.isArray(body.messages)) {
    return compactChatBody(body, opts, ctx)
  }
  return undefined
}
