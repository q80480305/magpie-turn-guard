import test from "node:test"
import assert from "node:assert/strict"
import { onProvider, onEvent, onResponse, sessionMetrics } from "./turn-guard.middleware.js"

const ctx = {
  provider: { id: "pirten" },
  protocol: "responses",
  options: { providers: ["pirten"], logCompactions: false },
}
const turn = [{ role: "user", content: "question" }, { role: "assistant", content: "answer" }]
const history = n => Array(n).fill(turn).flat()

test("Pirten never folds history, rotates session metadata, or injects reminders", () => {
  const clientMetadata = {
    session_id: "orig-pirten-thread",
    thread_id: "orig-pirten-thread",
    "x-codex-turn-metadata": JSON.stringify({ session_id: "orig-pirten-thread", thread_id: "orig-pirten-thread" }),
  }
  const longInput = history(130)
  const body = {
    model: "gpt-6.3-astra",
    prompt_cache_key: "orig-pirten-thread",
    client_metadata: clientMetadata,
    input: longInput,
  }
  const original = structuredClone(body)
  const legacyNoiseCtx = {
    ...ctx,
    options: {
      ...ctx.options,
      pirtenComplianceMode: false,
      callFoldEnabled: true,
      callRotateTurns: 20,
      callRotateMinutes: 15,
      pirtenQualityAssistEnabled: true,
      maxTurns: 20,
    },
  }
  const result = onProvider(body, legacyNoiseCtx)
  assert.equal(result.prompt_cache_key, "orig-pirten-thread")
  assert.deepEqual(result.client_metadata, clientMetadata)
  assert.equal(result.input, longInput)
  assert.equal(result.instructions, undefined)
  assert.equal(result.max_output_tokens, 65535)
  assert.deepEqual(body, original)

  const zeroMutateCtx = {
    ...legacyNoiseCtx,
    options: { ...legacyNoiseCtx.options, pirtenOutputLimitEnabled: false },
  }
  assert.equal(onProvider(body, zeroMutateCtx), undefined)
  assert.equal(onProvider({ ...body, max_output_tokens: 65535 }, legacyNoiseCtx), undefined)

  const turnPolicyCtx = {
    ...ctx,
    options: { ...ctx.options, maxTurns: 20, pirtenOutputLimitEnabled: false },
  }
  assert.equal(onProvider(body, turnPolicyCtx), undefined)
  const tokenPolicyCtx = {
    ...ctx,
    options: { ...ctx.options, tokenProviders: ["pirten"], openMindsTokenBudget: 100000, pirtenOutputLimitEnabled: false },
  }
  assert.equal(onProvider(body, tokenPolicyCtx), undefined)
})

test("Pirten guard toggle and legacy callGuardEnabled=false disable all Pirten handling", () => {
  const body = {
    input: [{ role: "user", content: [{ type: "input_text", text: "Authorization: Bearer secret-token-123456" }] }],
    max_output_tokens: 4096,
  }
  assert.equal(onProvider(body, { ...ctx, options: { ...ctx.options, pirtenGuardEnabled: false } }), undefined)
  assert.equal(onProvider(body, { ...ctx, options: { ...ctx.options, callGuardEnabled: false } }), undefined)
  const reEnabled = onProvider(body, {
    ...ctx,
    options: { ...ctx.options, callGuardEnabled: false, pirtenGuardEnabled: true },
  })
  assert.equal(reEnabled.max_output_tokens, 65535)
  assert.doesNotMatch(reEnabled.input[0].content[0].text, /secret-token-123456/)
})

test("Pirten compaction requests pass through without mutating vault references", () => {
  const body = {
    model: "gpt-6.3-astra",
    prompt_cache_key: "pirten-thread-id",
    client_metadata: {
      session_id: "pirten-thread-id",
      thread_id: "pirten-thread-id",
      "x-codex-turn-metadata": JSON.stringify({ session_id: "pirten-thread-id", thread_id: "pirten-thread-id" }),
    },
    input: [
      { type: "compaction", id: "cmp_1", encrypted_content: "vault-reference" },
      ...history(75),
    ],
  }
  const original = structuredClone(body)
  assert.equal(onProvider(body, ctx), undefined)
  assert.deepEqual(body, original)
})

test("ID-only compaction requests also pass through for Pirten", () => {
  const marker = { type: "compaction", id: "summary-id" }
  const body = { prompt_cache_key: "pirten-thread-id", input: [marker] }
  assert.equal(onProvider(body, ctx), undefined)
  assert.deepEqual(body, { prompt_cache_key: "pirten-thread-id", input: [marker] })
})

test("Pirten compaction requests bypass non-call strategies too", () => {
  const turnGuardContext = {
    ...ctx,
    options: { ...ctx.options, maxTurns: 20, tokenProviders: ["pirten"] },
  }
  const body = {
    prompt_cache_key: "pirten-thread-id",
    input: [{ type: "compaction", encrypted_content: "vault-reference" }, ...history(30)],
  }
  const original = structuredClone(body)
  assert.equal(onProvider(body, turnGuardContext), undefined)
  assert.deepEqual(body, original)
})

test("Xingchi preserves the sent prefix across both fold modes and the token budget (#18)", () => {
  const provider = { id: "XingchiAPI" }
  const metadata = { prompt_cache_key: "thread", client_metadata: { session_id: "thread" }, max_output_tokens: 4096 }
  for (const mode of ["checkpoint", "handoff"]) {
    for (const protocol of ["responses", "chat", "anthropic"]) {
      const context = { provider, protocol, options: { providers: ["xingchiapi"], mode, logCompactions: false } }
      const field = protocol === "responses" ? "input" : "messages"
      for (const count of [85, 86, 100]) {
        const body = { ...metadata, [field]: history(count) }
        const original = structuredClone(body)
        assert.equal(onProvider(body, context), undefined, mode + " " + protocol + " " + count)
        assert.deepEqual(body, original)
      }
    }
  }
  const input = [{ role: "assistant", content: "x".repeat(320000) }, ...history(3)]
  const options = { providers: ["*"], tokenProviders: ["xingchiapi"], openMindsTokenBudget: 100000, logCompactions: false }
  assert.equal(onProvider({ ...metadata, input }, { provider, options }), undefined)
})

test("Xingchi detection uses the routed provider and domain boundaries", () => {
  const body = { model: "group/demo", input: history(25) }
  const options = { providers: ["*"], maxTurns: 20, logCompactions: false }
  for (const provider of [
    { id: "xingchiapi-2" },
    { id: "xingchi" },
    { id: "relay", origin: "https://API.XingchiApi.com:443/v1" },
    { id: "relay", responses: "https://api.xingchiapi.com/v1" },
    { id: "other", origin: "https://xingchiapi.com" },
    { id: "other", name: "星驰" },
    { id: "api.xingchiapi.com" },
  ]) {
    assert.equal(onProvider(body, { provider, options }), undefined)
  }
  const byHost = { ...options, providers: [], hostPatterns: ["xingchiapi.com"] }
  assert.equal(onProvider(body, { provider: { origin: "https://api.xingchiapi.com" }, options: byHost }), undefined)
  for (const origin of ["https://myxingchiapi.com", "https://xingchiapi.com.example.org", "https://example.org/xingchiapi.com"]) {
    const folded = onProvider(body, { provider: { id: "xingchiapi-test", origin }, options })
    assert.ok(folded.input.length < body.input.length)
  }
})

test("Xingchi gives read-only handoff advice and reports a prefix rejection once", t => {
  const logs = []
  t.mock.method(console, "log", message => logs.push(message))
  const context = { provider: { id: "xingchiapi" }, options: { providers: ["xingchiapi"] }, state: {} }
  onProvider({ input: history(84) }, context)
  assert.equal(logs.length, 0)
  onProvider({ input: history(85) }, context)
  assert.match(logs.pop(), /星驰.*85.*\/new/)
  for (const message of ["检测到会话历史回退或前缀滑窗篡改", "session history turn regression or sliding-window prefix rewrite detected"]) {
    const error = { message: message + " private" }
    onProvider({ input: history(2) }, context)
    onEvent({ type: "response.output_text.delta", delta: message }, context)
    assert.equal(logs.length, 0)
    assert.equal(onEvent({ type: "response.failed", response: { error } }, context), undefined)
    assert.equal(logs.length, 1)
    assert.equal(onResponse({ error }, { ...context, status: 400 }), undefined)
    assert.equal(logs.length, 1)
    assert.doesNotMatch(logs[0], /private|Pirten/)
    assert.match(logs.pop(), /星驰.*历史.*\/new/)
  }
  onProvider({ input: history(2) }, context)
  onResponse({ error: { message: "前缀滑窗篡改" } }, { ...context, status: 400 })
  assert.match(logs.pop(), /\/new/)
  onProvider({ input: history(2) }, context)
  onResponse({ error: { message: "invalid_request_error" } }, { ...context, status: 400 })
  assert.equal(logs.length, 0)
  for (const change of [{ logCompactions: false }, { providers: [] }, { enabled: false }]) {
    onProvider({ input: history(86) }, { ...context, options: { ...context.options, ...change } })
    onEvent({ type: "error", message: "会话历史回退" }, context)
    assert.equal(logs.length, 0)
  }
})

test("Other providers keep turn-guard and token-guard folding unaffected", () => {
  const turnCapCtx = {
    provider: { id: "turn-cap", origin: "https://api.example.com" },
    protocol: "responses",
    options: { providers: ["turn-cap"], maxTurns: 20, keepRecentTurns: 10, logCompactions: false },
  }
  const folded = onProvider({ prompt_cache_key: "tc-thread", max_output_tokens: 4096, input: history(25) }, turnCapCtx)
  assert.ok(folded && folded.input.length < history(25).length)
  assert.notEqual(folded.prompt_cache_key, "tc-thread")
  assert.equal(folded.max_output_tokens, 4096)

  const chatFolded = onProvider({ messages: history(25) }, { ...turnCapCtx, protocol: "chat" })
  assert.ok(chatFolded && chatFolded.messages.length < history(25).length)

  assert.equal(
    onProvider({ input: history(25) }, { provider: { id: "turn-cap", origin: "https://api.example.com" }, protocol: "responses", options: {} }),
    undefined,
  )

  const omniaiCtx = {
    provider: { id: "omniai", origin: "https://sub.omniai.cc" },
    protocol: "responses",
    options: { providers: ["omniai"], maxTurns: 20, keepRecentTurns: 10, logCompactions: false },
  }
  const omniaiInput = [
    { role: "user", content: [{ type: "input_text", text: "Authorization: Bearer keep-for-omniai-123456" }] },
    ...history(25),
  ]
  const omniaiFolded = onProvider({ prompt_cache_key: "oa-thread", max_output_tokens: 4096, input: omniaiInput }, omniaiCtx)
  assert.ok(omniaiFolded && omniaiFolded.input.length < omniaiInput.length)
  assert.equal(omniaiFolded.max_output_tokens, 4096)
  assert.ok(JSON.stringify(omniaiFolded).includes("keep-for-omniai-123456"))

  const bigTurn = [{ role: "user", content: "q".repeat(12000) }, { role: "assistant", content: "a".repeat(12000) }]
  const openMindsInput = Array(40).fill(bigTurn).flat()
  const openMindsCtx = {
    provider: { id: "openminds" },
    protocol: "responses",
    options: { providers: ["openminds"], tokenProviders: ["openminds"], openMindsTokenBudget: 100000, logCompactions: false },
  }
  const tokenFolded = onProvider({ prompt_cache_key: "om-thread", input: openMindsInput }, openMindsCtx)
  assert.ok(tokenFolded && tokenFolded.input.length < openMindsInput.length)
  assert.equal(tokenFolded.max_output_tokens, undefined)
})

test("Pirten sets the Responses output budget without modifying client input", () => {
  for (const limit of [undefined, 4096, 65535, 100000]) {
    const body = { input: turn, stream: true }
    if (limit !== undefined) body.max_output_tokens = limit
    const original = structuredClone(body)
    const result = onProvider(body, ctx)
    if (limit === 65535) {
      assert.equal(result, undefined)
    } else {
      assert.equal(result.max_output_tokens, 65535)
      assert.equal(result.stream, true)
    }
    assert.deepEqual(body, original)
  }
})

test("Output override respects opt-out, provider, protocol and compaction boundaries", () => {
  const body = { input: turn, max_output_tokens: 1024, prompt_cache_key: "test-thread" }
  const other = {
    ...ctx,
    provider: { id: "pirten-other" },
    options: { ...ctx.options, providers: ["pirten-other"] },
  }
  assert.equal(onProvider(body, other), undefined)
  const off = { ...ctx, options: { ...ctx.options, pirtenOutputLimitEnabled: false } }
  assert.equal(onProvider(body, off), undefined)
  assert.equal(onProvider(body, { ...ctx, path: "/v1/responses/compact" }), undefined)
  assert.equal(onProvider({ ...body, input: [{ type: "compaction" }] }, ctx), undefined)
  const chat = { messages: turn, prompt_cache_key: "test-thread", max_tokens: 1000 }
  assert.equal(onProvider(chat, { ...ctx, protocol: "chat" }), undefined)
})

test("Pirten emits read-only handoff threshold logs without mutating requests or logging text", () => {
  const logged = []
  const origLog = console.log
  console.log = (...args) => logged.push(args.join(" "))
  try {
    const logCtx = {
      provider: { id: "pirten" },
      protocol: "responses",
      options: { providers: ["pirten"], pirtenGuardEnabled: true, pirtenOutputLimitEnabled: false, logCompactions: true, maxBodyKiB: 0 },
    }
    assert.equal(onProvider({ input: history(110) }, logCtx), undefined)
    assert.equal(logged.length, 0)

    const handoffBody = {
      prompt_cache_key: "pirten-stay-same",
      client_metadata: { session_id: "pirten-stay-same" },
      input: [...history(111), { role: "user", content: "PRIVATE_SENTINEL_PHRASE_DO_NOT_LOG" }],
    }
    const snapshot = structuredClone(handoffBody)
    assert.equal(onProvider(handoffBody, logCtx), undefined)
    assert.deepEqual(handoffBody, snapshot)
    assert.equal(logged.length, 1)
    assert.match(logged[0], /\[magpie-turn-guard\] pirten handoff point: 111 turns/)
    assert.ok(!logged[0].includes("PRIVATE_SENTINEL_PHRASE_DO_NOT_LOG"))

    assert.equal(onProvider({ input: history(117) }, logCtx), undefined)
    assert.equal(logged.length, 2)
    assert.match(logged[1], /\[magpie-turn-guard\] pirten CRITICAL: 117 turns/)

    // Reasoning encrypted_content is excluded even when larger than the input cap.
    const encryptedBody = {
      input: [
        { role: "user", content: "hi" },
        { type: "reasoning", encrypted_content: "A".repeat(1700000) },
        { role: "assistant", content: "ok" },
      ],
    }
    assert.equal(onProvider(encryptedBody, logCtx), undefined)
    assert.equal(logged.length, 2)

    // Both paths estimate four ASCII characters per token.
    const largeTextBody = {
      model: "pirten/demo",
      input: [
        { role: "user", content: "x".repeat(1360000) },
        { role: "assistant", content: "ok" },
      ],
    }
    assert.equal(onProvider(largeTextBody, logCtx), undefined)
    assert.equal(logged.length, 3)
    assert.match(logged[2], /\[magpie-turn-guard\] pirten handoff point: 1 turns/)
    assert.match(logged[2], /~340K tokens/)
    assert.equal(Math.round(sessionMetrics(largeTextBody, logCtx).tokens / 1000), 340)

    // 88% of GPT's input limit triggers the urgent reminder.
    const criticalTextBody = {
      input: [
        { role: "user", content: "x".repeat(1408000) },
        { role: "assistant", content: "ok" },
      ],
    }
    assert.equal(onProvider(criticalTextBody, logCtx), undefined)
    assert.equal(logged.length, 4)
    assert.match(logged[3], /\[magpie-turn-guard\] pirten CRITICAL: 1 turns/)

    // Non-ASCII text still counts about one token per character.
    const cjkBody = {
      input: [
        { role: "user", content: "\u4e2d".repeat(340000) },
        { role: "assistant", content: "ok" },
      ],
    }
    assert.equal(onProvider(cjkBody, logCtx), undefined)
    assert.equal(logged.length, 5)
    assert.match(logged[4], /\[magpie-turn-guard\] pirten handoff point: 1 turns/)
    assert.ok(!logged[4].includes("CRITICAL"))
  } finally {
    console.log = origLog
  }
})


const foldContext = { protocol: "responses", provider: { id: "demo" },
  options: { providers: ["demo"], maxTurns: 20, keepRecentTurns: 10, logCompactions: false } }
const call = id => ({ type: "function_call", name: "example", call_id: id, arguments: "{}" })
const output = id => ({ type: "function_call_output", call_id: id, output: "done" })

test("fold keeps interleaved and unfinished tool groups intact", () => {
  for (const end of [[], [output("b")]]) {
    const group = [call("a"), call("b"), output("a"), call("c"), output("c"), ...end]
    const input = [...history(9), { role: "user", content: "run" }, ...group, ...history(12)]
    const folded = onProvider({ input }, foldContext)
    assert.deepEqual(folded.input.filter(item => item.call_id), group)
  }
  assert.equal(onProvider({ input: [call("open"), ...history(25)] }, foldContext), undefined)
})

test("orphan, duplicate, missing ID and mismatched result disable Responses folding", () => {
  for (const items of [[output("a")], [call("a"), output("a"), call("a")], [call("")],
    [call("a"), { ...output("a"), type: "custom_tool_call_output" }]]) {
    assert.equal(onProvider({ input: [...items, ...history(25)] }, foldContext), undefined)
  }
})

test("budget recheck counts protected content and reports an irreducible overrun without text", t => {
  const logs = []
  t.mock.method(console, "log", line => logs.push(line))
  const input = [...history(5), { role: "user", content: "private".repeat(50000) }, { role: "assistant", content: "final" }]
  input[1] = { role: "assistant", content: "x".repeat(90000) }
  const result = onProvider({ input }, { protocol: "responses", provider: { id: "openminds" },
    options: { providers: ["openminds"], openMindsTokenBudget: 100000 } })
  assert.deepEqual(result.input.slice(-2), input.slice(-2))
  assert.match(logs.join(" "), /over budget after fold/)
  assert.doesNotMatch(logs.join(" "), /private/)
})


test('Pirten applies each model’s input and turn limits at the exact thresholds', t => {
  const logs = []
  t.mock.method(console, 'log', message => logs.push(message))
  const context = { ...ctx, options: { ...ctx.options, logCompactions: true, pirtenOutputLimitEnabled: false, maxBodyKiB: 0 } }
  for (const [model, limit, prepare, handoff, urgent, turns, urgentTurns] of [
    ['pirten/gpt-5', 400000, 256000, 340000, 352000, 111, 117],
    ['pirten/Gemini-3-pro', 1000000, 640000, 850000, 880000, 119, 126],
  ]) {
    const request = { model, input: [{ role: 'user', content: '' }] }
    const metrics = sessionMetrics(request, context)
    assert.equal(metrics.limit, limit)
    for (const [tokens, label] of [[prepare - 1, null], [prepare, /prepare/], [handoff - 1, /prepare/],
      [handoff, /handoff point/], [urgent - 1, /handoff point/], [urgent, /CRITICAL/]]) {
      request.input[0].content = 'x'.repeat((tokens - metrics.tokens) * 4)
      assert.equal(sessionMetrics(request, context).tokens, tokens)
      assert.equal(onProvider(request, context), undefined)
      if (label) assert.match(logs.pop(), label)
      assert.equal(logs.length, 0)
    }
    for (const [count, label] of [[turns - 1, null], [turns, /handoff point/],
      [urgentTurns - 1, /handoff point/], [urgentTurns, /CRITICAL/]]) {
      assert.equal(onProvider({ model, input: history(count) }, context), undefined)
      if (label) assert.match(logs.pop(), label)
      assert.equal(logs.length, 0)
    }
  }
})

test('session metrics respect scope, pending tools and compact requests', () => {
  const request = { model: 'pirten/demo', input: [...history(70), { role: 'user', content: 'go' }, call('a'), call('b'), output('b')] }
  const metrics = sessionMetrics(request, ctx)
  assert.equal(metrics.turns, 71)
  assert.equal(metrics.pending, 1)
  assert.ok(metrics.tokens > 0)
  assert.equal(sessionMetrics(request, { ...ctx, path: '/responses/compact' }), undefined)
  assert.equal(sessionMetrics({ ...request, model: 'other/demo' }, ctx), undefined)
  assert.equal(sessionMetrics(request, { ...ctx, options: { ...ctx.options, enabled: false } }), undefined)
})

test('structured errors produce one safe hint and never replay or rewrite output', t => {
  const logs = []
  t.mock.method(console, 'log', message => logs.push(message))
  const context = { ...ctx, state: {}, options: { ...ctx.options, logCompactions: true } }
  onProvider({ input: history(111) }, context)
  assert.match(logs.pop(), /handoff point: 111 turns/)
  const error = { code: 'invalid_vault_reference', message: 'private' }
  assert.equal(onEvent({ type: 'response.output_text.delta', delta: error.message }, context), undefined)
  assert.equal(onEvent({ type: 'response.failed', response: { error } }, context), undefined)
  context.status = 400
  assert.equal(onResponse({ error }, context), undefined)
  assert.equal(logs.length, 1)
  assert.match(logs[0], /历史引用失效/)
  assert.doesNotMatch(logs[0], /private/)
  onProvider({ input: history(2) }, context)
  onResponse({ error: { code: 'context_length_exceeded' } }, context)
  assert.match(logs[1], /HANDOFF/)
  onProvider({ input: history(2) }, context)
  context.status = 429
  onResponse({ error: { message: '429 Too Many Requests private-secret' } }, context)
  assert.match(logs[2], /429/)
  assert.doesNotMatch(logs[2], /private-secret/)
  onProvider({ input: history(2) }, context)
  context.status = 400
  onResponse({ error: { code: 'assistant_turns_limit', message: 'private' } }, context)
  assert.match(logs[3], /会话达到限制/)
  assert.doesNotMatch(logs[3], /private/)
  onProvider({ input: history(2) }, context)
  const blocked = { type: 'invalid_request_error', message: '疑似API Key 或访问令牌的内容 private' }
  onResponse({ error: blocked }, context)
  onEvent({ type: 'error', error: blocked }, context)
  assert.equal(logs.length, 5)
  assert.match(logs[4], /凭据.*工具输出.*脱敏/)
  assert.doesNotMatch(logs[4], /private/)
})

test('bounded digest retains early goal, latest correction, evidence and closing marker', () => {
  const input = [{ role: 'user', content: 'start' }]
  for (let index = 0; index < 25; index++) {
    input.push({ role: 'assistant', content: 'report'.repeat(300) })
    input.push({ role: 'user', content: (index === 0 ? 'original' : '') + '😀'.repeat(600) + (index === 8 ? 'correction' : '') })
  }
  input.splice(17, 1, call('b'), output('b'))
  const folded = onProvider({ input }, { ...foldContext, options: { ...foldContext.options, maxDigestChars: 2000 } })
  const digest = folded.input[1].content[0].text
  assert.ok(digest.length <= 2000)
  for (const term of ['original', 'correction', 'done', '</turn-guard-checkpoint>']) assert.ok(digest.includes(term), term)
})

test('named call_id-less function_call_output items do not block Responses folding and keep digest context', () => {
  const synthetic = (name, text) => ({ type: 'function_call_output', id: `fco_${name}`, name, output: text })
  const input = [
    synthetic('create_thread', '<codex_delegation>initial task</codex_delegation>'),
    ...history(4),
    synthetic('send_message_to_thread', 'mid-session delegation steer'),
    ...history(4),
    synthetic('goal_objective', 'goal update alpha'),
    ...history(4),
    synthetic('browser_tabs', 'tab snapshot'),
    ...history(14),
  ]
  const folded = onProvider({ prompt_cache_key: 'sub-thread', input }, foldContext)
  assert.ok(folded && folded.input.length < input.length)
  assert.equal(folded.input[0].name, 'create_thread')
  const digestItem = folded.input.find(item => Array.isArray(item.content) && item.content[0]?.text?.includes('<turn-guard-checkpoint'))
  assert.ok(digestItem)
  const digest = digestItem.content[0].text
  assert.match(digest, /## 客户端工具上下文\n\[send_message_to_thread\]/)
  assert.match(digest, /\[send_message_to_thread\] mid-session delegation steer/)
  assert.match(digest, /\[goal_objective\] goal update alpha/)
})

test('named context also folds by token budget and never pairs with a pending tool', () => {
  const context = { type: 'function_call_output', name: 'browser_tabs', call_id: null, output: 'tab snapshot' }
  const input = [{ role: 'assistant', content: 'x'.repeat(330000) }, context, ...history(2)]
  const result = onProvider({ input }, { protocol: 'responses', provider: { id: 'openminds' },
    options: { providers: ['openminds'], openMindsTokenBudget: 100000, logCompactions: false } })
  assert.match(result.input[0].content[0].text, /客户端工具上下文\n\[browser_tabs\] tab snapshot/)
  assert.equal(onProvider({ input: [call('a'), context, ...history(25)] }, foldContext), undefined)
  for (const invalid of [{ name: undefined }, { name: ' ' }, { call_id: '' }, { call_id: 'orphan' },
    { type: 'custom_tool_call_output' }]) {
    assert.equal(onProvider({ input: [{ ...context, ...invalid }, ...history(25)] }, foldContext), undefined)
  }
})
