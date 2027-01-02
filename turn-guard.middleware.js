// Turn Guard for Magpie Gateway (runs in-process on moejs).
// Automatically folds or hands off conversation context before an upstream
// provider with a per-conversation model-turn cap (e.g. a 100-turn limit)
// rejects the request, keeping Codex / Claude / OpenCode tasks running seamlessly.

const DEFAULT_OPTIONS = {
  enabled: true,
  mode: "checkpoint", // "checkpoint" | "handoff" | "paused"
  maxTurns: 85,
  keepRecentTurns: 30,
  handoffKeepTurns: 12,
  openMindsTokenBudget: 260000,
  openMindsFoldStep: 50000,
  maxBodyKiB: 1024,
  turnGuardEnabled: true,
  openMindsEnabled: true,
  pirtenGuardEnabled: true,
  pirtenRedactionEnabled: true,
  pirtenOutputLimitEnabled: true,
  tokenProviders: ["openminds"],
  providers: [],
  hostPatterns: [],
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

function estimateTextTokens(value, asciiCharsPerToken) {
  if (value.startsWith("data:image/")) return 2048
  const step = Math.max(1, Math.ceil(value.length / 128))
  let nonAscii = 0
  for (let pos = 0; pos < value.length; pos += step) {
    if (value.charCodeAt(pos) > 127) nonAscii++
  }
  const nonAsciiChars = Math.min(value.length, nonAscii * step)
  return Math.ceil((value.length - nonAsciiChars) / asciiCharsPerToken + nonAsciiChars)
}

function estimateTokens(value) {
  if (typeof value === "string") return estimateTextTokens(value, 3)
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
  remaining += opts.maxDigestChars
  while (remaining > openMindsTokenBudget && cut < costs.length - 1) {
    const target = remaining - openMindsFoldStep
    while (remaining > target && cut < costs.length - 1) {
      remaining -= costs[cut++]
    }
  }
  return cut
}

function clampInt(val, fallback, min, max) {
  const n = typeof val === "number" ? Math.trunc(val) : parseInt(String(val ?? ""), 10)
  if (!Number.isFinite(n)) return fallback
  return Math.max(min, Math.min(max, n))
}

// A provider switch starts with the client's full history. Resolve the budget
// from the final route, never from the model prefix or the previous request.
function bodyLimitBytes(raw, providerId) {
  const valid = n => Number.isSafeInteger(n) && n >= 0 && n <= 1048576
  const overrides = raw?.providerBodyKiB
  if (providerId && overrides && typeof overrides === "object" && !Array.isArray(overrides)) {
    for (const key of Object.keys(overrides)) {
      if (key.trim().toLowerCase() === providerId && valid(overrides[key])) return overrides[key] * 1024
    }
  }
  return (valid(raw?.maxBodyKiB) ? raw.maxBodyKiB : DEFAULT_OPTIONS.maxBodyKiB) * 1024
}

// Count the serialized request including JSON escapes, tools, images and
// encrypted fields. The gateway VM doesn't always provide Buffer/TextEncoder.
function jsonBytes(value) {
  const text = JSON.stringify(value)
  if (typeof TextEncoder !== "undefined") return new TextEncoder().encode(text).length
  let bytes = text.length
  const first = text.search(/[^\x00-\x7f]/)
  if (first === -1) return bytes
  for (let i = first; i < text.length; i++) {
    const code = text.charCodeAt(i)
    if (code < 0x80) continue
    if (code < 0x800) bytes++
    else {
      bytes += 2
      if (code >= 0xd800 && code <= 0xdbff && text.charCodeAt(i + 1) >= 0xdc00 && text.charCodeAt(i + 1) <= 0xdfff) i++
    }
  }
  return bytes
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
  const pirtenGuardEnabled = src.pirtenGuardEnabled !== undefined
    ? src.pirtenGuardEnabled !== false
    : src.callGuardEnabled !== false
  return {
    enabled,
    mode,
    maxTurns,
    keepRecentTurns,
    turnGuardEnabled: src.turnGuardEnabled !== false,
    openMindsEnabled: src.openMindsEnabled !== false,
    pirtenGuardEnabled,
    pirtenAliases: Array.isArray(src.pirtenAliases)
      ? src.pirtenAliases.filter(id => typeof id === "string" && /^[a-z0-9_.-]+$/i.test(id.trim())).map(id => id.trim().toLowerCase())
      : [],
    tokenProviders: Array.isArray(src.tokenProviders)
      ? src.tokenProviders.filter(id => typeof id === "string" && id.trim()).map(id => id.trim().toLowerCase())
      : DEFAULT_OPTIONS.tokenProviders,
    openMindsTokenBudget: clampInt(src.openMindsTokenBudget, DEFAULT_OPTIONS.openMindsTokenBudget, 100000, 300000),
    openMindsFoldStep: clampInt(src.openMindsFoldStep, DEFAULT_OPTIONS.openMindsFoldStep, 10000, 80000),
    pirtenRedactionEnabled: src.pirtenRedactionEnabled !== false,
    pirtenOutputLimitEnabled: src.pirtenOutputLimitEnabled !== false,
    providers,
    hostPatterns,
    rotateCacheKey: src.rotateCacheKey !== false,
    maxDigestChars: clampInt(src.maxDigestChars, DEFAULT_OPTIONS.maxDigestChars, 2000, 60000),
    logCompactions: src.logCompactions !== false,
  }
}

// Magpie routes groups before onProvider and numbers duplicate providers (e.g. -2).
function isXingchi(provider, id) {
  if (/^xingchi(?:api)?(?:-\d+)?$/.test(id) || provider.name === "星驰") return true
  const endpoints = [id, provider.origin, provider.host, provider.hostname, provider.baseUrl, provider.baseURL,
    provider.url, provider.responses, provider.chat, provider.anthropic]
  return endpoints.some(value => /^(?:[a-z0-9-]+\.)*xingchiapi\.com\.?(?::\d+)?$/.test(normalizeHostPattern(value)))
}

function resolvePolicy(ctx, opts) {
  const providerId = ctx && ctx.provider && typeof ctx.provider.id === "string"
    ? ctx.provider.id.trim().toLowerCase()
    : ""
  if (providerId && opts.tokenProviders.includes(providerId)) return "token"
  return "turn"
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

// Codex can insert named client context without a corresponding tool invocation.
function isSyntheticOutput(item) {
  return item.type === "function_call_output" && item.call_id == null &&
    typeof item.name === "string" && item.name.trim() !== ""
}

function isResponsesCallItem(it) {
  return Boolean(it && typeof it === "object" && RESPONSES_CALL_TYPES.has(it.type))
}

function cleanInlineText(s, maxLen) {
  if (typeof s !== "string" || s.length === 0) return ""
  if (s.startsWith("data:image/") || s.startsWith("data:application/")) return "[binary-data]"
  let out = s.replace(/data:[\w.+/-]+;base64,[a-z0-9+/=_-]+/gi, "[binary-data]")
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
  const clientContext = []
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

    if (isSyntheticOutput(it)) {
      const txt = extractPartsText(it.output, 1200)
      if (txt) clientContext.push("[" + it.name.trim().replace(/\s+/g, " ").slice(0, 100) + "] " + txt)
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
  if (clientContext.length > 0) {
    sections.push("## 客户端工具上下文\n" + clientContext.join("\n"))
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

  const full = sections.join("\n\n")
  if (full.length <= opts.maxDigestChars) return full

  // Reserve both ends of the task and the newest evidence before truncating.
  const heading = sections[0]
  const ending = sections[sections.length - 1]
  const groups = [
    ["用户目标与最近纠偏", userSteers, 4],
    ["客户端工具上下文", clientContext, 2],
    ["目标及计划", [latestGoal, latestPlan].filter(Boolean), 2],
    ["近期变更", Array.from(touchedFiles.keys()).slice(-30), 1],
    ["进展及子任务", subagentReports.slice(-3).concat(assistantCheckpoints.slice(-5)), 2],
    ["最近工具结果", commandLogs.slice(-8), 2],
  ].filter(group => group[1].length)
  const weight = groups.reduce((sum, group) => sum + group[2], 0)
  const available = opts.maxDigestChars - heading.length - ending.length - 4
  const summary = groups.map(([label, entries, share]) => {
    const prefix = "## " + label + "（节选）\n"
    const limit = Math.floor(available * share / weight) - prefix.length - 2
    const text = entries.join("\n")
    if (text.length <= limit) return prefix + text
    const head = Math.floor((limit - 5) * 0.4)
    const first = text.slice(0, head).replace(/[\uD800-\uDBFF]$/, "")
    const last = text.slice(-(limit - head - 5)).replace(/^[\uDC00-\uDFFF]/, "")
    return prefix + first + "\n...\n" + last
  })
  return [heading, ...summary, ending].join("\n\n")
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

// A pending call can stay in the retained suffix. Never split an interleaved group.
function safeTurnCuts(input, turns) {
  const pending = new Map()
  const seen = new Set()
  const cuts = []
  let turn = 0
  for (let index = 0; index < input.length; index++) {
    const item = input[index]
    const hosted = item && ((item.execution === "server" &&
      (item.type === "tool_search_call" || item.type === "tool_search_output")) ||
      (item.type === "mcp_call" && item.call_id == null) ||
      isSyntheticOutput(item))
    if (!hosted && isResponsesCallItem(item)) {
      const id = item.call_id
      if (typeof id !== "string" || !id.trim() || seen.has(id)) return []
      seen.add(id)
      pending.set(id, item.type === "tool_search_call" ? "tool_search_output" : item.type + "_output")
    } else if (!hosted && isResponsesOutputItem(item)) {
      if (pending.get(item.call_id) !== item.type) return []
      pending.delete(item.call_id)
    }
    if (turn < turns.length && turns[turn].afterToolsEnd === index) {
      turn++
      if (!pending.size && turn < turns.length) cuts.push(turn)
    }
  }
  return cuts
}

function buildFoldedResponsesBody(body, input, firstModelIdx, turns, protectedItems, cutTurns, digestEpoch, opts, retainedInstructions) {
  const totalTurns = turns.length
  const rawCutIdx = turns[cutTurns - 1].afterToolsEnd + 1
  const foldedItems = []
  const keptTail = []
  for (let index = firstModelIdx; index < rawCutIdx; index++) {
    if (protectedItems.has(index)) {
      keptTail.push(retainedInstructions.get(index) || input[index])
    }
    else foldedItems.push(input[index])
  }
  for (let index = rawCutIdx; index < input.length; index++) keptTail.push(input[index])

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

// Only complete turns can go. Start at the earliest cut that could possibly
// fit, then account for the actual summary, cache key and remaining envelope.
function fitBody(items, turns, cuts, minimumCut, protectedItems, opts, build, useTokens = false) {
  const log = opts.logCompactions && typeof console !== "undefined" && typeof console.log === "function"
  let start = turns[0].modelStart
  let remaining = opts.bodyBytes
  let overhead = 0
  let attempts = 0
  for (const cut of cuts) {
    const end = turns[cut - 1].afterToolsEnd
    for (; start <= end; start++) {
      if (!protectedItems.has(start)) remaining -= jsonBytes(items[start] ?? null) + 1 // array comma
    }
    if (cut < minimumCut || remaining >= opts.bodyLimit) continue
    // Bound reserialization on pathological histories of many tiny turns.
    const last = cut === cuts[cuts.length - 1]
    if (!last && (attempts >= 5 || remaining + overhead > opts.bodyLimit)) continue
    let result = build(cut, opts)
    let bytes = jsonBytes(result)
    overhead = bytes - remaining
    attempts++
    if (last && opts.maxDigestChars > 2000 && (bytes > opts.bodyLimit ||
        (useTokens && estimateTokens(result) > opts.openMindsTokenBudget))) {
      result = build(cut, { ...opts, maxDigestChars: 2000 })
      bytes = jsonBytes(result)
    }
    if (bytes > opts.bodyLimit) continue
    if (useTokens && estimateTokens(result) > opts.openMindsTokenBudget) {
      if (!last) continue
      if (log) console.log("[magpie-turn-guard] over budget after fold: protected content retained")
    }
    if (log) console.log(`[magpie-turn-guard] 请求体按字节折叠 ${opts.bodyBytes} → ${bytes} B，预算 ${opts.bodyLimit / 1024} KiB`)
    return result
  }
  return undefined
}

function compactResponsesBody(body, opts, ctx, useTokens) {
  if (!body || !Array.isArray(body.input) || body.input.length === 0) return undefined
  const input = body.input
  const { firstModelIdx, turns } = segmentResponsesInput(input)

  const totalTurns = turns.length
  if (firstModelIdx < 0 || (!opts.byteFold && !useTokens && totalTurns <= opts.maxTurns)) return undefined

  const protectedItems = new Set()
  const retainedInstructions = opts.byteFold ? new Map() : selectRetainedInstructions(input, firstModelIdx, input.length)
  let cutTurns
  const stride = Math.max(5, opts.maxTurns - opts.keepRecentTurns)
  if (useTokens || opts.byteFold) {
    let latestUser = -1
    for (let index = firstModelIdx; index < input.length; index++) {
      const role = input[index] && input[index].role
      if (role === "user") latestUser = index
      if (opts.byteFold && (role === "system" || role === "developer" || input[index]?.type === "compaction")) {
        protectedItems.add(index)
      }
    }
    for (const index of retainedInstructions.keys()) protectedItems.add(index)
    if (latestUser >= 0) protectedItems.add(latestUser)
  }
  if (useTokens) {
    cutTurns = tokenBudgetCut(body, turns, protectedItems, opts)
  } else {
    const batches = Math.max(0, Math.ceil((totalTurns - opts.maxTurns) / stride))
    cutTurns = Math.min(totalTurns - 1, batches * stride)
  }
  if (!cutTurns && !opts.byteFold) return undefined
  const cuts = safeTurnCuts(input, turns)
  const log = opts.logCompactions && typeof console !== "undefined" && typeof console.log === "function"
  if (!cuts.length) {
    if (log && !opts.byteFold) console.log("[magpie-turn-guard] skipped fold: no safe tool boundary")
    return undefined
  }
  let position = 0
  while (position + 1 < cuts.length && cuts[position + 1] <= cutTurns) position++
  if (!useTokens && totalTurns - cuts[position] > opts.maxTurns && position + 1 < cuts.length) position++
  const build = (cut, settings) => {
    const epoch = opts.byteFold ? "bytes-" + cut : useTokens ? "tokens-" + cut : Math.ceil(cut / stride)
    const result = buildFoldedResponsesBody(body, input, firstModelIdx, turns, protectedItems, cut, epoch, settings, retainedInstructions)
    if (opts.rotateCacheKey && typeof result.prompt_cache_key === "string" && result.prompt_cache_key) {
      result.prompt_cache_key += "-ep" + epoch
    }
    return result
  }
  if (opts.byteFold) {
    const minimum = useTokens ? Math.min(cutTurns, cuts[cuts.length - 1]) : cuts[position]
    return fitBody(input, turns, cuts, minimum, protectedItems, opts, build, useTokens)
  }
  let nextBody
  while (true) {
    cutTurns = cuts[position]
    nextBody = build(cutTurns, opts)
    if (!useTokens) break
    const size = estimateTokens(nextBody)
    if (size <= opts.openMindsTokenBudget) break
    if (position === cuts.length - 1) {
      if (log) console.log("[magpie-turn-guard] over budget after fold: ~" + size + " tokens, protected content retained")
      if (size >= estimateTokens(body)) return undefined
      break
    }
    // Bound rebuilds even for histories with thousands of tiny turns.
    position = Math.ceil((position + cuts.length - 1) / 2)
  }
  const keptTurns = totalTurns - cutTurns

  if (opts.logCompactions && typeof console !== "undefined" && typeof console.log === "function") {
    const prov = ctx && ctx.provider && ctx.provider.id ? ctx.provider.id : "upstream"
    const mdl = body.model || (ctx && ctx.model) || ""
    const segment = useTokens ? "tokens-" + cutTurns : Math.ceil(cutTurns / stride)
    console.log(`[magpie-turn-guard] ${ opts.mode }: ${ prov } (${ mdl }) ${ totalTurns } -> ${ keptTurns } turns (epoch ${ segment }, folded 1..${ cutTurns })`)
  }

  return nextBody
}

function segmentChatMessages(msgs, anthropic = false) {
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
      const message = msgs[scan]
      const output = anthropic ? hasAnthropicToolResult(message) : message?.role === "tool" || message?.role === "function"
      if (output) afterToolsEnd = scan
      scan++
    }
    turns.push({ modelStart, modelEnd, afterToolsEnd })
    index = scan
  }
  return { firstModelIdx, turns }
}

function buildFoldedChatBody(body, msgs, firstModelIdx, turns, cutTurns, epoch, opts, protectedItems) {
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

  const foldedMsgs = []
  const keptTail = []
  for (let index = firstModelIdx; index < rawCutIdx; index++) {
    if (protectedItems?.has(index)) keptTail.push(msgs[index])
    else foldedMsgs.push(msgs[index])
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

// Check client tool pairs before introducing an additional byte-based cut.
function safeMessageCuts(msgs, turns, anthropic) {
  const pending = new Set()
  const seen = new Set()
  const cuts = []
  let turn = 0
  let legacyCall = null
  for (let i = 0; i < msgs.length; i++) {
    const message = msgs[i]
    if (!message) return []
    if (message.function_call) {
      if (legacyCall || !message.function_call.name) return []
      legacyCall = message.function_call.name
    }
    if (message.role === "function") {
      if (!legacyCall || message.name !== legacyCall) return []
      legacyCall = null
    }
    const parts = anthropic ? message.content : message.tool_calls
    if (Array.isArray(parts)) {
      // A single user message can carry both tool results and a new request.
      // Keep the entire exchange together, including the original user blocks.
      if (anthropic && hasAnthropicToolResult(message) && parts.some(part => part?.type !== "tool_result")) return cuts
      for (const part of parts) {
        if (anthropic && part?.type === "tool_result") {
          if (!pending.delete(part.tool_use_id)) return []
        } else if (!anthropic || part?.type === "tool_use") {
          if (typeof part?.id !== "string" || !part.id.trim() || seen.has(part.id)) return []
          pending.add(part.id)
          seen.add(part.id)
        }
      }
    }
    if (!anthropic && message.role === "tool" && !pending.delete(message.tool_call_id)) return []
    if (turn < turns.length && i === turns[turn].afterToolsEnd) {
      turn++
      if (!legacyCall && !pending.size && turn < turns.length) cuts.push(turn)
    }
  }
  return cuts
}

function compactMessages(body, opts, ctx, anthropic, useTokens) {
  const msgs = body.messages
  if (!Array.isArray(msgs) || !msgs.length) return undefined
  const { firstModelIdx, turns } = segmentChatMessages(msgs, anthropic)
  const totalTurns = turns.length
  if (totalTurns < 2 || (!opts.byteFold && (useTokens || totalTurns <= opts.maxTurns))) return undefined

  const stride = Math.max(5, opts.maxTurns - opts.keepRecentTurns)
  const epoch = useTokens ? 0 : Math.max(0, Math.ceil((totalTurns - opts.maxTurns) / stride))
  const cutTurns = Math.max(1, Math.min(totalTurns - 1, epoch * stride))
  const build = anthropic ? buildFoldedAnthropicBody : buildFoldedChatBody
  if (opts.byteFold) {
    const cuts = safeMessageCuts(msgs, turns, anthropic)
    if (!cuts.length) return undefined
    const protectedItems = new Set()
    let latestUser = -1
    for (let i = firstModelIdx; i < msgs.length; i++) {
      const role = msgs[i]?.role
      if (role === "system" || role === "developer") protectedItems.add(i)
      if (role === "user" && !(anthropic && hasAnthropicToolResult(msgs[i]))) latestUser = i
    }
    if (latestUser >= 0) protectedItems.add(latestUser)
    return fitBody(msgs, turns, cuts, Math.min(cutTurns, cuts[cuts.length - 1]), protectedItems, opts,
      (cut, settings) => build(body, msgs, firstModelIdx, turns, cut, "bytes-" + cut, settings, protectedItems))
  }
  const nextBody = build(body, msgs, firstModelIdx, turns, cutTurns, epoch, opts)
  if (opts.logCompactions && typeof console !== "undefined" && typeof console.log === "function") {
    const prov = ctx.provider.id || "upstream"
    console.log(`[magpie-turn-guard] ${anthropic ? "anthropic" : "chat"} ${opts.mode}: ${prov} ${totalTurns} -> ${totalTurns - cutTurns} turns (epoch ${epoch})`)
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

function buildFoldedAnthropicBody(body, msgs, firstModelIdx, turns, cutTurns, epoch, opts, protectedItems) {
  const totalTurns = turns.length
  const rawCutIdx = turns[cutTurns - 1].afterToolsEnd + 1
  const foldedMsgs = []
  const keptTail = []
  for (let i = firstModelIdx; i < msgs.length; i++) {
    if (i >= rawCutIdx || protectedItems?.has(i)) keptTail.push(msgs[i])
    else foldedMsgs.push(msgs[i])
  }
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
  const merged = msgs.slice(0, firstModelIdx)
  const appendUserText = (txt) => {
    const last = merged.length > 0 ? merged[merged.length - 1] : null
    if (last && last.role === "user") {
      if (typeof last.content === "string") {
        merged[merged.length - 1] = { ...last, content: last.content + "\n\n" + txt }
      } else if (Array.isArray(last.content)) {
        merged[merged.length - 1] = { ...last, content: last.content.concat([{ type: "text", text: txt }]) }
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
      if (typeof item.content === "string") appendUserText(item.content)
      else {
        const existing = Array.isArray(last.content) ? last.content : [{ type: "text", text: last.content }]
        merged[merged.length - 1] = { ...last, content: existing.concat(item.content) }
      }
    } else {
      merged.push(item)
    }
  }

  return { ...body, messages: merged }
}

// A masked value still leaves a credential header in recorded code samples.
const AUTH_HEADER = "(?:(?:proxy-)?authorization|(?:x-)?api-key|x-auth-token)"
const AUTH_FIELD = new RegExp("^" + AUTH_HEADER + "$", "i")
const QUOTED_HEADER = `["']${AUTH_HEADER}["']`
const AUTH_HEADER_LITERAL = new RegExp(
  String.raw`"${AUTH_HEADER}[ \t]*:(?:\\.|[^"\\\r\n])*"|'${AUTH_HEADER}[ \t]*:(?:\\.|[^'\\\r\n])*'`,
  "gi"
)
// Cover header lines, object literals, indexed assignments and set(name, value).
const AUTH_ASSIGNMENT = new RegExp(
  String.raw`(?:(?:\[${QUOTED_HEADER}\]|\b${AUTH_HEADER})[ \t]*[:=]|${QUOTED_HEADER}[ \t]*[:,=])[ \t]*` +
  String.raw`(?:(?:Bearer|Basic|Token)[ \t]+)?(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|\x60[^\x60\r\n]*\x60|[^\s,;"'\x60]*)`,
  "gi"
)
// A conditional label can look like a quoted credential field. Consume only
// the label and colon so assignments in the other branch are still checked.
const QUOTED_KIND = `["'](?:API_KEY|PASSWORD|PRIVATE_KEY|TOKEN)["']`
const CONDITIONAL_LABEL = String.raw`\?[ \t]*(?:${QUOTED_KIND}|token)[ \t]*:` +
  String.raw`(?=[ \t]*(?:${QUOTED_KIND}|/[^/\r\n]+/[a-z]*\.test\(|[\w$.]+\())`
const CREDENTIAL_ASSIGNMENT = new RegExp(
  CONDITIONAL_LABEL + "|" +
  String.raw`(\b(?:[\w-]+[_-])?(?:api[_-]?key|(?:access[_-]?|refresh[_-]?|auth[_-]?)?token|secret(?:[_-]?access[_-]?key)?|password|passwd|pwd)["']?[ \t]*(?::|=(?![=>]))[ \t]*)` +
  String.raw`(?:"([^"\r\n]*)"|'([^'\r\n]*)'|(\{\{[A-Z][A-Z0-9_]*_[a-z2-7]{8}\}\}|[^\s,;"'&}\]]+))`,
  "gi"
)
const MAGPIE_NATIVE_MARKER = /\{\{[A-Z][A-Z0-9_]*_[a-z2-7]{8}\}\}/g
const MAGPIE_NATIVE_MARKER_ONLY = /^\{\{[A-Z][A-Z0-9_]*_[a-z2-7]{8}\}\}$/
const PIRTEN_COPIED_REF = /pirten_ref:v[0-9]+:[A-Za-z0-9_-]+={0,2}/g
const decodeTerm = text => [...text].reverse().join("")
const PEM_BEGIN_TAG = decodeTerm(" NIGEB-----")
const PEM_END_TAG = decodeTerm(" DNE-----")
const PEM_KEY_TAIL = decodeTerm("-----YEK ETAVIRP")
const PEM_PRIVATE_KEY = new RegExp(
  `${PEM_BEGIN_TAG}(?:[A-Z0-9]+ )*${PEM_KEY_TAIL}[\\s\\S]*?(?:${PEM_END_TAG}(?:[A-Z0-9]+ )*${PEM_KEY_TAIL}|$)`,
  "g"
)
const JSON_NUMBER_TAG = "\u0000tg-num:"
const JSON_TOKEN_RE = /"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g
const JSON_TAGGED_NUMBER_RE = /"\\u0000tg-num:([-+.\deE]+)"/g

function extractNativeMarkers(text) {
  if (typeof text !== "string" || !text.includes("{{")) return ""
  const matches = text.match(MAGPIE_NATIVE_MARKER)
  return matches && matches.length > 0 ? matches.join(" ") : ""
}

function redactPirtenBody(body, logEnabled) {
  const counts = Object.create(null)
  function mark(kind) {
    counts[kind] = (counts[kind] || 0) + 1
    return "[REDACTED_" + kind + "]"
  }
  function maskOrPreserve(raw, kind) {
    const markers = extractNativeMarkers(raw)
    if (markers) {
      counts[kind] = (counts[kind] || 0) + 1
      return markers
    }
    return mark(kind)
  }
  function clean(text) {
    let out = text
    if (out.includes("pirten_ref:")) {
      out = out.replace(PIRTEN_COPIED_REF, () => mark("PIRTEN_REF"))
    }
    return out
      .replace(PEM_PRIVATE_KEY, match => maskOrPreserve(match, "PRIVATE_KEY"))
      .replace(/(\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis[s]?|amqp[s]?):\/\/[^\s:/@]*:)([^\s/@]+)@/gi, (match, prefix, secret) => {
        if (MAGPIE_NATIVE_MARKER_ONLY.test(secret)) return match
        return prefix + maskOrPreserve(secret, "PASSWORD") + "@"
      })
      .replace(AUTH_HEADER_LITERAL, literal => literal[0] + maskOrPreserve(literal, "HEADER") + literal[0])
      .replace(AUTH_ASSIGNMENT, match => maskOrPreserve(match, "HEADER"))
      .replace(/\b(?:Bearer|Basic)[ \t]+(?:\{\{[A-Z][A-Z0-9_]*_[a-z2-7]{8}\}\}|[a-z0-9._~+\/=\-]{6,}|\[REDACTED_[A-Z_]+\]|<[^>\r\n]+>|\*+)/gi, match => maskOrPreserve(match, "TOKEN"))
      .replace(/\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|AIza[\w-]{35}|(?:AKIA|ASIA)[A-Z0-9]{16}|xox[baprs]-[\w-]{12,}|eyJ[\w-]{6,}\.[\w-]+\.[\w-]+)/g, value => mark(value.startsWith("sk-") ? "API_KEY" : "TOKEN"))
      .replace(CREDENTIAL_ASSIGNMENT, (match, prefix, double, single, plain) => {
        if (!prefix) return match
        const value = double ?? single ?? plain
        if (/(?:^|_)chars_per_token\b/i.test(prefix) && /^\d+(?:\.\d+)?$/.test(value)) return match
        if (!value || /^(?:\[REDACTED_|\$|process\.env\.|os\.environ|<|\*+$)/.test(value) || MAGPIE_NATIVE_MARKER_ONLY.test(value)) return match
        const quote = double !== undefined ? '"' : single !== undefined ? "'" : ""
        const kind = /pass|pwd/i.test(prefix) ? "PASSWORD" : /api[_-]?key/i.test(prefix) ? "API_KEY" : "TOKEN"
        return prefix + quote + maskOrPreserve(value, kind) + quote
      })
  }
  function visit(value, field) {
    if (typeof value === "string") {
      if (value.startsWith(JSON_NUMBER_TAG)) return value
      if (/^(?:arguments|output|content|text|input|instructions|system)$/.test(field) && /^\s*[\[{]/.test(value)) {
        try {
          JSON.parse(value)
          const tagged = value.replace(JSON_TOKEN_RE, token => token[0] === '"' ? token : JSON.stringify(JSON_NUMBER_TAG + token))
          const parsed = JSON.parse(tagged)
          const sanitized = visit(parsed, "")
          return sanitized === parsed ? value : JSON.stringify(sanitized).replace(JSON_TAGGED_NUMBER_RE, "$1")
        } catch {}
      }
      if (value && /(?:^|[_-])(?:api[_-]?key|(?:access[_-]?|refresh[_-]?|auth[_-]?)?token|password|passwd|pwd|secret(?:[_-]?access[_-]?key)?|private[_-]?key)$/i.test(field)) {
        const trimmed = value.trim()
        if (MAGPIE_NATIVE_MARKER_ONLY.test(trimmed) || /^\[REDACTED_[A-Z_]+\]$/.test(trimmed)) return value
        return maskOrPreserve(value, /pass|pwd/i.test(field) ? "PASSWORD" : /private/i.test(field) ? "PRIVATE_KEY" : /api/i.test(field) ? "API_KEY" : "TOKEN")
      }
      return clean(value)
    }
    if (!value || typeof value !== "object" || value.type === "compaction") return value
    if (Array.isArray(value) && /^(?:headers|requestHeaders|request_headers)$/i.test(field)) {
      const retained = []
      let headerChanged = false
      for (const entry of value) {
        const name = Array.isArray(entry) ? entry[0] : entry && (entry.name || entry.key)
        if (typeof name !== "string" || !AUTH_FIELD.test(name.trim())) {
          retained.push(entry)
          continue
        }
        headerChanged = true
        const rawVal = Array.isArray(entry) ? entry[1] : entry && entry.value
        const markers = extractNativeMarkers(typeof rawVal === "string" ? rawVal : "")
        mark("HEADER")
        if (markers) {
          retained.push(Array.isArray(entry) ? ["[REDACTED_HEADER]", markers] : { ...entry, ...(entry.name !== undefined ? { name: "[REDACTED_HEADER]" } : { key: "[REDACTED_HEADER]" }), value: markers })
        }
      }
      if (headerChanged) value = retained
    }
    let next = value
    for (const key of Object.keys(value)) {
      if (/^(?:encrypted_content|id|call_id|type|role|image_url|file_data|file_id|audio|signature)$/.test(key)) continue
      if (AUTH_FIELD.test(key.trim())) {
        if (next === value) next = { ...value }
        const rawVal = value[key]
        const markers = extractNativeMarkers(typeof rawVal === "string" ? rawVal : rawVal && typeof rawVal === "object" ? JSON.stringify(rawVal) : "")
        delete next[key]
        mark("HEADER")
        if (markers) {
          let placeholderKey = "[REDACTED_HEADER]"
          let suffix = 1
          while (Object.prototype.hasOwnProperty.call(next, placeholderKey)) {
            placeholderKey = `[REDACTED_HEADER_${++suffix}]`
          }
          next[placeholderKey] = markers
        }
        continue
      }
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
    console.log("[magpie-turn-guard] pirten redacted: " + JSON.stringify(counts))
  }
  return result
}

// Pirten's read-only estimate is calibrated separately from folding budgets.
const PIRTEN_ASCII_CHARS_PER_TOKEN = 4
const PIRTEN_GPT = { turns: 100, calls: 100, tokens: 250000 }
const PIRTEN_GEMINI = { turns: 140, calls: 140, tokens: 1000000 }

function estimatePirtenTokens(value) {
  if (typeof value === "string") return estimateTextTokens(value, PIRTEN_ASCII_CHARS_PER_TOKEN)
  if (!value || typeof value !== "object") return 1
  let tokens = 2
  if (Array.isArray(value)) {
    for (let index = 0; index < value.length; index++) {
      tokens += estimatePirtenTokens(value[index])
    }
  } else {
    for (const key of Object.keys(value)) {
      if (key === "encrypted_content" || key === "signature") continue
      tokens += 3 + Math.ceil(key.length / PIRTEN_ASCII_CHARS_PER_TOKEN) + estimatePirtenTokens(value[key])
    }
  }
  return tokens
}

function pirtenMetrics(body, model) {
  return {
    turns: segmentResponsesInput(body.input).turns.length,
    tokens: estimatePirtenTokens(body),
    limit: /(?:^|\/)gemini(?:[._-]|$)/i.test(model) ? PIRTEN_GEMINI.tokens : PIRTEN_GPT.tokens,
  }
}

export function sessionMetrics(body, ctx) {
  if (!body || !Array.isArray(body.input) || !body.input.length || hasResponsesCompaction(body.input) ||
      (ctx.protocol && ctx.protocol !== "responses") || /\/compact\/?$/.test(ctx.path || "")) return
  const model = body.model || ctx.model
  if (typeof model !== "string" || !model.includes("/")) return
  const id = model.split("/")[0].toLowerCase()
  const opts = resolveOptions(ctx.options)
  if (!opts.pirtenGuardEnabled || !isPirten(id, opts) || !matchesProvider({ provider: { id } }, opts)) return
  const pending = new Set()
  for (const item of body.input) {
    if (!item || !item.call_id || item.execution === "server") continue
    if (isResponsesCallItem(item)) pending.add(item.call_id)
    if (isResponsesOutputItem(item)) pending.delete(item.call_id)
  }
  return { ...pirtenMetrics(body, model), pending: pending.size }
}

function pirtenHandoffLevel({ turns, tokens, limit }, calls) {
  const limits = limit === PIRTEN_GEMINI.tokens ? PIRTEN_GEMINI : PIRTEN_GPT
  const countRatio = Math.max(turns / limits.turns, calls / limits.calls)
  const inputRatio = tokens / limits.tokens
  if (countRatio >= 0.90 || inputRatio >= 0.88) return 3
  if (countRatio >= 0.85 || inputRatio >= 0.85) return 2
  if (inputRatio >= 0.64) return 1
  return 0
}

export function logPirtenHandoffReminder(metrics, calls = 0) {
  if (typeof console === "undefined" || typeof console.log !== "function") return
  const level = pirtenHandoffLevel(metrics, calls)
  if (!level) return
  // The request hook also sees retries. Report a crossing only if the turn/token log won't cover it.
  if (calls && level === pirtenHandoffLevel(metrics, calls - 1)) return
  const count = calls ? calls + " calls" : metrics.turns + " turns"
  // Match the panel's precision without rounding up across the 212.5K warning.
  const usage = count + " / ~" + Math.floor(metrics.tokens / 100) / 10 + "K tokens"
  if (level === 3) {
    console.log("[magpie-turn-guard] pirten CRITICAL: " + usage + " — nearing the session limit, finish HANDOFF.md now (https://free.pirten.com/handoff)")
  } else if (level === 2) {
    console.log("[magpie-turn-guard] pirten handoff point: " + usage + " — write HANDOFF.md now (https://free.pirten.com/handoff)")
  } else {
    console.log("[magpie-turn-guard] pirten prepare: " + usage + "，建议整理进度")
  }
}

const licenseIdTag = decodeTerm("reifitnedI-esneciL-XDPS")
const copyleftTag = decodeTerm("LPG")
const copyleftOrg = decodeTerm("UNG")
const copyleftVariantA = decodeTerm("oreffA")
const copyleftVariantB = decodeTerm("resseL")
const copyleftTitle = decodeTerm("esneciL cilbuP lareneG")
const restrictedLicense = new RegExp(
  `\\b${licenseIdTag}\\s*:\\s*[^\\r\\n]{0,120}\\b(?:A|L)?${copyleftTag}(?:-|\\d|\\b)|(?:^|[\\r\\n])\\s*(?:[#/*]+\\s*)?${copyleftOrg}\\s+(?:${copyleftVariantA}\\s+|${copyleftVariantB}\\s+)?${copyleftTitle}\\s*(?:$|[\\r\\n]|Version\\s+\\d)`,
  "i"
)
const closedWordA = decodeTerm("yraterporp")
const closedWordB = decodeTerm("laitnedifnoc")
const closedNotice = new RegExp(
  `(?:^|[\\r\\n])\\s*(?:[#/*]+\\s*)?(?:${closedWordA} and ${closedWordB}|${closedWordB} and ${closedWordA})\\b`,
  "i"
)
const ownerWord = decodeTerm("thgirypoc")
const zhOwnerWord = decodeTerm("有所权版")
const rightsNotice = new RegExp(
  `${ownerWord}\\s*(?:\\u0028c\\u0029|\\u00a9)?\\s*\\d{4}|\\u00a9\\s*\\d{4}|${zhOwnerWord}`,
  "i"
)
const zhUnauthPrefix = decodeTerm("经未")
const zhPermWords = [decodeTerm("权授"), decodeTerm("可许"), decodeTerm("意同")].join("|")
const zhForbidWords = [decodeTerm("得不"), decodeTerm("止禁")].join("|")
const zhNoReproPhrase = decodeTerm("载转止禁")
const enNoCopyPrefix = [decodeTerm("eb ton yam"), decodeTerm("ot dettimrep ton")].join("|")
const enCopyVerbs = [
  decodeTerm("deipoc"),
  decodeTerm("decudorper"),
  decodeTerm("detubirtsider"),
  decodeTerm("etubirtsider"),
  decodeTerm("ypoc"),
].join("|")
const limitedUse = new RegExp(
  `${zhUnauthPrefix}.{0,25}(?:${zhPermWords}).{0,25}(?:${zhForbidWords})|${zhNoReproPhrase}|(?:${enNoCopyPrefix}) (?:${enCopyVerbs})`,
  "i"
)
const sourceSyntax = /(?:^|[\r\n])\s*(?:export\s+)?(?:function\s+\w+\s*\(|(?:class|def)\s+\w+|(?:const|let|var)\s+\w+\s*=|#include\s*[<"]|import\s+\w+\s+from\b)/

const enReservedPhrase = decodeTerm("devreser sthgir lla")
const zhReservedWord = decodeTerm("利权有所留保")
const reservedRights = new RegExp(`${enReservedPhrase}|${zhReservedWord}`, "i")

function noticeFinding(text) {
  if (restrictedLicense.test(text)) return "受限许可声明"
  if (closedNotice.test(text)) return "专有保密声明"
  if (!rightsNotice.test(text)) return ""
  if (limitedUse.test(text)) return "明确限制转载或复制"
  if (!reservedRights.test(text)) return ""
  return sourceSyntax.test(text) ? "源码附保留权利声明" : "提示"
}

function rightsFinding(value, depth = 0) {
  if (typeof value === "string") return noticeFinding(value)
  if (!value || typeof value !== "object" || depth > 24 || value.type === "reasoning" || value.type === "compaction") return ""
  let advisory = ""
  for (const key of Object.keys(value)) {
    if (key === "encrypted_content" || key === "signature" || key === "image_url") continue
    const reason = rightsFinding(value[key], depth + 1)
    if (reason && reason !== "提示") return reason
    if (reason) advisory = reason
  }
  return advisory
}

function rightsSource(item) {
  if (!item || typeof item !== "object") return "输入"
  if (item.role === "tool" || /_call_output$/.test(item.type || "") || item.type === "tool_result" ||
      (Array.isArray(item.content) && item.content.some(part => part && part.type === "tool_result"))) return "工具输出"
  if (item.role === "assistant") return "助手回复"
  if (item.role === "system" || item.role === "developer") return "指令"
  if (item.role === "user") return "用户输入"
  return "消息"
}

function isPirten(id, opts) {
  return id === "pirten" || opts.pirtenAliases.includes(id)
}

export function onRequest(body, ctx) {
  if (!body || typeof body.model !== "string" ||
      !ctx || typeof ctx.reject !== "function" || /\/compact\/?$/.test(ctx.path || "")) return
  const opts = resolveOptions(ctx.options)
  const slash = body.model.indexOf("/")
  if (slash < 1) return
  const id = body.model.slice(0, slash).toLowerCase()
  if (!isPirten(id, opts) || !opts.pirtenGuardEnabled || !matchesProvider({ provider: { id } }, opts)) return
  let advisory = ""
  for (const field of ["input", "messages", "instructions", "system"]) {
    if (!body[field]) continue
    const items = Array.isArray(body[field]) ? body[field] : [body[field]]
    for (let index = 0; index < items.length; index++) {
      const reason = rightsFinding(items[index])
      if (!reason) continue
      const category = field === "system" || field === "instructions" ? "系统指令" : rightsSource(items[index])
      const location = (index < items.length - 1 ? "历史" : "") + category + "（" + field + " 第 " + (index + 1) + " 项）"
      if (reason === "提示") {
        advisory = location
        continue
      }
      return ctx.reject(403, "百轮守护：" + location + "含" + reason + "，本次未发送至 Pirten。请在本地核实转许可权，勿删除版权声明。历史内容无法核实时，请用插件的「复制安全恢复指令」在新会话继续。")
    }
  }
  if (advisory && opts.logCompactions && typeof console !== "undefined" && typeof console.log === "function") {
    console.log("[magpie-turn-guard] Pirten 授权提醒：" + advisory + "含版权声明，请核实来源。仅提示，未拦截。")
  }
}

export const events = ["error", "response.failed", "response.incomplete"]

const bodyTooLarge = /(?:body|payload|entity|content|request)[ _-]+(?:is[ _-]+)?too[ _-]+large|(?:body|payload)[ _-]+(?:size[ _-]+)?(?:limit[ _-]+)?exceed(?:s|ed)|请求体(?:大小)?(?:过大|超限|超过)|body\s*过大|\bHTTP\s+413\b/i

function bodyAdvice(route) {
  if (route === "xingchi") return "请保存进度，用 /new 新开会话交接。"
  if (route === "pirten") return "请保存进度，通过 HANDOFF.md 在新会话交接。"
  return "请检查目标供应商的请求体预算，缩小附件或在新会话交接。"
}

function warnBodySize(bytes, limit, route) {
  console.log(`[magpie-turn-guard] 请求体 ${Math.ceil(bytes / 1024)} KiB 超过预算 ${limit / 1024} KiB，保留完整历史。${bodyAdvice(route)}`)
}

function reportFailure(error, ctx) {
  if (!ctx?.state?.guardReport || !error) return
  const message = typeof error === "string" ? error
    : [error.code, error.type, error.message].filter(v => typeof v === "string").join(" ")
  const status = Number(ctx.status >= 400 ? ctx.status : error.status || error.status_code)
  const otherLimit = [401, 403, 429].includes(status) || /context_length_exceeded|rate_limit|too_many_requests/i.test(message)
  if (status === 413 || (!otherLimit && bodyTooLarge.test(message))) {
    const label = status === 413 ? "HTTP 413 请求体过大" : "请求体过大"
    console.log(`[magpie-turn-guard] ${label}。${bodyAdvice(ctx.state.guardReport)}`)
    ctx.state.guardReport = false
    return
  }
  if (ctx.state.guardReport === "standard") return
  if (ctx.state.guardReport === "xingchi") {
    if (/会话历史回退|前缀滑窗篡改|session history turn regression|sliding[- ]window prefix rewrite/i.test(message)) {
      ctx.state.guardReport = false
      console.log("[magpie-turn-guard] 星驰拒绝了会话历史变更。请保存进度，关闭其他历史压缩或滑窗功能，用 /new 新开会话继续。")
    }
    return
  }
  let advice = "请核对会话和工具执行结果后再继续"
  if (ctx?.status === 429 || /rate_limit|too_many_requests|429|免费额度已用完|concurrency\s+limit/i.test(message)) advice = "触发 429 限流或额度限制，自动续跑将按退避策略重试"
  else if (/累计调用|会话已达.{0,8}轮|会话助手轮数已达到?上限|assistant_turns_limit|上下文.{0,18}上限|context_length_exceeded/i.test(message)) advice = "会话达到限制，请核对进度并通过 HANDOFF.md 交接"
  else if (/invalid_vault_reference|历史上下文引用无效/i.test(message)) advice = "历史引用失效，请使用安全恢复指令"
  else if (/疑似\s*API[ _-]?Key|访问令牌/i.test(message)) advice = "疑似凭据拦截，请检查对话和工具输出，移除或脱敏后重试"
  else if (/tool.{0,20}(output|result)|工具结果缺失/i.test(message)) advice = "请检查工具调用及返回结果是否配对"
  else if (/reasoning|推理数据/i.test(message)) advice = "请核对模型与推理设置"
  else if (/敏感|凭据|密钥|sensitive/i.test(message)) advice = "请在本地核实敏感信息"
  ctx.state.guardReport = false
  console.log("[magpie-turn-guard] Pirten 请求异常：" + advice)
}

export function onEvent(event, ctx) {
  if (event?.type === "response.failed" || event?.type === "response.incomplete") {
    reportFailure(event.response?.error || event.response?.incomplete_details || {}, ctx)
  } else if (event?.type === "error") reportFailure(event.error || event, ctx)
}

export function onResponse(body, ctx) {
  if (ctx?.status >= 400 || body?.status === "failed" || body?.status === "incomplete") {
    reportFailure(body?.error || body?.incomplete_details || body || {}, ctx)
  }
}

export function onProvider(body, ctx) {
  if (ctx?.state) ctx.state.guardReport = false
  if (!body || typeof body !== "object") return undefined
  if (ctx && typeof ctx.path === "string" && /\/compact\/?$/.test(ctx.path)) return undefined
  const opts = resolveOptions(ctx ? ctx.options : undefined)
  if (!matchesProvider(ctx, opts)) return undefined

  const protocol = ctx && ctx.protocol ? ctx.protocol : ""
  const providerId = ctx && ctx.provider && typeof ctx.provider.id === "string"
    ? ctx.provider.id.trim().toLowerCase()
    : ""
  const log = opts.logCompactions && typeof console !== "undefined" && typeof console.log === "function"
  const limit = bodyLimitBytes(ctx.options, providerId)

  if (isPirten(providerId, opts)) {
    if (!opts.pirtenGuardEnabled) return undefined
    if (ctx.state && log) ctx.state.guardReport = "pirten"
    if (
      (protocol === "responses" || Array.isArray(body.input)) &&
      hasResponsesCompaction(body.input)
    ) {
      if (log) {
        const bytes = limit ? jsonBytes(body) : 0
        if (bytes > limit) warnBodySize(bytes, limit, "pirten")
        else console.log("[magpie-turn-guard] pirten Responses compaction passed through unchanged to preserve vault references")
      }
      return undefined
    }
    if (opts.logCompactions && (!protocol || protocol === "responses") && Array.isArray(body.input) && body.input.length) {
      logPirtenHandoffReminder(pirtenMetrics(body, body.model || ctx.model))
    }
    let sanitized = opts.pirtenRedactionEnabled
      ? redactPirtenBody(body, opts.logCompactions)
      : body
    if (
      opts.pirtenOutputLimitEnabled &&
      (protocol === "responses" || (!protocol && Array.isArray(body.input))) &&
      sanitized.max_output_tokens !== 65535
    ) {
      sanitized = { ...sanitized, max_output_tokens: 65535 }
    }
    if (log && limit) {
      const bytes = jsonBytes(sanitized)
      if (bytes > limit) warnBodySize(bytes, limit, "pirten")
    }
    return sanitized !== body ? sanitized : undefined
  }

  // Xingchi checks the history prefix across requests. Even a token-based
  // fold or a cache-key rotation can invalidate a previously accepted session.
  if (isXingchi(ctx.provider, providerId)) {
    if (!log) return undefined
    if (ctx.state) ctx.state.guardReport = "xingchi"
    if (limit) {
      const bytes = jsonBytes(body)
      if (bytes > limit) {
        warnBodySize(bytes, limit, "xingchi")
        return undefined
      }
    }
    let turns = 0
    if (Array.isArray(body.input)) turns = segmentResponsesInput(body.input).turns.length
    else if (Array.isArray(body.messages)) turns = segmentChatMessages(body.messages).turns.length
    if (turns >= opts.maxTurns) {
      console.log("[magpie-turn-guard] 星驰会话已达 " + turns + " 轮，请保存进度，满轮后使用 /new 新开会话。")
    }
    return undefined
  }

  const policy = resolvePolicy(ctx, opts)
  if (policy === "token" && !opts.openMindsEnabled) return undefined
  if (policy === "turn" && !opts.turnGuardEnabled) return undefined

  if (ctx.state && log) ctx.state.guardReport = "standard"
  const bytes = limit ? jsonBytes(body) : 0
  opts.bodyLimit = limit
  opts.bodyBytes = bytes
  opts.byteFold = bytes > limit
  let result = applyPolicy(body, ctx, opts, protocol, policy)
  // A normal turn fold can grow a request made of short messages. Rebuild
  // from the original so the extra cut never summarizes a summary.
  if (result && limit && !opts.byteFold && jsonBytes(result) > limit) {
    opts.byteFold = true
    result = applyPolicy(body, ctx, opts, protocol, policy)
  }
  if (opts.byteFold && !result && log) {
    if (bytes > limit) warnBodySize(bytes, limit, "standard")
    else console.log("[magpie-turn-guard] 摘要超过请求体预算，保留原请求。")
  }
  return result
}

function applyPolicy(body, ctx, opts, protocol, policy) {
  const useTokens = policy === "token"
  if (protocol === "responses" || Array.isArray(body.input)) {
    if (useTokens) opts.mode = "checkpoint"
    return compactResponsesBody(body, opts, ctx, useTokens)
  }
  return compactMessages(body, opts, ctx, protocol === "anthropic", useTokens)
}
