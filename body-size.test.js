import test from 'node:test'
import assert from 'node:assert/strict'
import { onProvider, onResponse, onEvent } from './turn-guard.middleware.js'

const bytes = value => Buffer.byteLength(JSON.stringify(value))
const user = content => ({ role: 'user', content })
const answer = content => ({ role: 'assistant', content })
const context = (id, options = {}, protocol = 'responses') => ({
  provider: { id }, protocol, state: {}, options: { providers: ['*'], logCompactions: false, ...options },
})
function tools(count, size) {
  return Array.from({ length: count }, (_, i) => [
    { type: 'function_call', name: 'check', call_id: String(i), arguments: '{}' },
    { type: 'function_call_output', call_id: String(i), output: 'a'.repeat(size) },
  ]).flat()
}

// Each provider receives the original request, including all history from the client.
test('switching from token to turn policy uses the destination byte budget on the first request (#16)', () => {
  const body = { model: 'group/demo', prompt_cache_key: 'sample', input: [user('check'), ...tools(12, 98304), user('continue')] }
  const original = structuredClone(body)
  const options = { providerBodyKiB: { ' Relay ': 512, wide: 0 } }
  for (const [id, ceiling] of [['openminds', 1024], ['other', 1024], ['RELAY', 512]]) {
    const result = onProvider(body, context(id, options))
    assert.ok(result && bytes(result) <= ceiling * 1024, id)
    assert.deepEqual(result.input.slice(-3), body.input.slice(-3))
    assert.equal(result.input[0], body.input[0])
    assert.notEqual(result.prompt_cache_key, body.prompt_cache_key)
    assert.deepEqual(result, onProvider(body, context(id, options)))
    assert.deepEqual(body, original)
  }
  for (const id of ['wide', 'xingchiapi']) assert.equal(onProvider(body, context(id, options)), undefined)
})

test('counts UTF-8 JSON bytes including escaped characters, non-BMP text, and settings at the exact boundary', () => {
  const body = { tools: [{ name: 'tool', description: '中😀\n"\\'.repeat(100) }], input: [user('task'), answer('答'.repeat(1200)), user('next'), answer('ok')] }
  const ctx = context('relay', { maxBodyKiB: 8, rotateCacheKey: false })
  body.prompt_cache_key = 'same'
  body.input[1].content += 'a'.repeat(8192 - bytes(body))
  assert.equal(bytes(body), 8192)
  assert.equal(onProvider(body, ctx), undefined)
  body.input[1].content += 'a'
  const result = onProvider(body, ctx)
  assert.ok(result && bytes(result) <= 8192)
  assert.equal(result.prompt_cache_key, 'same')
  assert.deepEqual(result.tools, body.tools)
  assert.deepEqual(result.input.slice(-2), body.input.slice(-2))
})

test('rechecks serialized output after an ordinary turn fold and keeps instructions and pending calls', () => {
  const instructions = { role: 'developer', content: 'do exactly this' }
  const latest = user('clarification')
  const pending = { type: 'function_call', call_id: 'pending', arguments: '{}', name: 'work' }
  const input = [user('goal'), instructions, ...tools(27, 9000), latest, ...tools(2, 100).map(it => ({ ...it, call_id: 'tail' + it.call_id })), pending]
  const body = { input, prompt_cache_key: 'sample' }
  for (const mode of ['checkpoint', 'handoff']) {
    const result = onProvider(body, context('relay', { maxTurns: 20, keepRecentTurns: 10, handoffKeepTurns: 10, maxBodyKiB: 28, mode }))
    assert.ok(bytes(result) <= 28 * 1024)
    assert.ok(result.input.some(it => it.content === instructions.content))
    assert.ok(result.input.includes(latest))
    assert.equal(result.input.at(-1), pending)
    assert.ok(result.input.some(item => item.content?.[0]?.text?.includes('folded_turns')))
    const ids = result.input.filter(it => it.call_id && it.call_id !== 'pending').map(it => it.call_id)
    for (const id of new Set(ids)) assert.equal(ids.filter(i => i === id).length, 2)
  }
})

test('byte trigger works below the token estimate for inline media, even with the global threshold disabled', () => {
  const image = 'data:image/png;base64,' + 'A'.repeat(40000)
  const body = { input: [user('hi'), answer('yes'), user([{ type: 'input_image', image_url: image }]), answer('read'), user('next'), answer('ok')] }
  const opts = { maxBodyKiB: 0, providerBodyKiB: { openminds: 16 } }
  const result = onProvider(body, context('openminds', opts))
  assert.ok(result && bytes(result) <= 16384)
  assert.deepEqual(result.input.slice(-2), body.input.slice(-2))
  assert.equal(onProvider(body, context('other', opts)), undefined)
})

test('preserves protocol-specific tools and the complete latest user content for Chat and Anthropic', () => {
  for (const protocol of ['chat', 'anthropic']) {
    const call = protocol === 'chat'
      ? { role: 'assistant', tool_calls: [{ id: 'one', type: 'function', function: { name: 'read', arguments: '{}' } }] }
      : answer([{ type: 'tool_use', id: 'one', name: 'read', input: {} }])
    const output = protocol === 'chat'
      ? { role: 'tool', tool_call_id: 'one', content: 'a'.repeat(30000) }
      : user([{ type: 'tool_result', tool_use_id: 'one', content: 'a'.repeat(30000) }])
    const last = user([{ type: 'text', text: '我'.repeat(4300) }])
    const body = { messages: [user('start'), call, output, answer('done'), last] }
    for (const id of ['relay', 'openminds']) {
      const result = onProvider(body, context(id, { maxBodyKiB: 16 }, protocol))
      assert.ok(result && bytes(result) <= 16384, protocol + '/' + id)
      assert.deepEqual(result.messages.slice(-2), body.messages.slice(-2))
      assert.ok(!JSON.stringify(result).includes('"one"'))
    }
  }
})

test('no unsafe byte cut or oversized rewrite when current content or an unpaired tool dominates', t => {
  const logs = []
  t.mock.method(console, 'log', line => logs.push(line))
  const big = 'PRIVATE'.repeat(2000)
  for (const input of [
    [user(big)], [user('start'), answer('ok'), user(big), answer('last')],
    [user('task'), { type: 'function_call', call_id: 'pending', arguments: big }, user('next'), answer('ok')],
    [user('task'), answer(big), { type: 'function_call_output', call_id: 'orphan', output: 'ok' }, answer('last')],
  ]) {
    const body = { input }
    const before = structuredClone(body)
    assert.equal(onProvider(body, context('relay', { maxBodyKiB: 8, logCompactions: true })), undefined)
    assert.deepEqual(body, before)
    assert.match(logs.pop(), /请求体.*KiB.*交接/)
    assert.equal(logs.length, 0)
  }
})

test('a normal fold growing a near-limit request is rechecked against the original input', () => {
  const input = Array.from({ length: 21 }, () => [user(''), answer('')]).flat()
  const body = { input, tools: [{ description: '' }] }
  body.tools[0].description = 'x'.repeat(4096 - bytes(body))
  const result = onProvider(body, context('test', { maxTurns: 20, keepRecentTurns: 15, maxBodyKiB: 4 }))
  assert.ok(result && bytes(result) <= 4096)
  assert.deepEqual(result.tools, body.tools)
  assert.equal(result.input.filter(item => item.content?.[0]?.text?.includes('folded_turns')).length, 1)
})

test('legacy function pairs can fold, but malformed pairs and mixed Anthropic user blocks stay together', () => {
  const call = { role: 'assistant', function_call: { name: 'read', arguments: '{}' } }
  const result = { role: 'function', name: 'read', content: 'x'.repeat(20000) }
  const messages = [user('start'), call, result, answer('done'), user('next')]
  const ctx = context('chat', { maxBodyKiB: 8 }, 'chat')
  assert.ok(bytes(onProvider({ messages }, ctx)) <= 8192)
  assert.equal(onProvider({ messages: messages.map(item => item === result ? { ...item, name: 'another' } : item) }, ctx), undefined)
  const request = { messages: [user('start'), answer([{ type: 'tool_use', id: 't' }]), user([
    { type: 'tool_result', tool_use_id: 't', content: 'a'.repeat(16000) },
    { type: 'text', text: 'new instructions' },
  ]), answer('ok')] }
  assert.equal(onProvider(request, context('relay', { maxBodyKiB: 8 }, 'anthropic')), undefined)
})

test('the byte warning counts encrypted data independently of Pirten token estimates', t => {
  const logs = []
  t.mock.method(console, 'log', line => logs.push(line))
  const ctx = context('pirten', { logCompactions: true, pirtenOutputLimitEnabled: false })
  for (const type of ['reasoning', 'compaction']) {
    const item = { type, encrypted_content: 'PRIVATE'.repeat(160000) }
    const body = { input: [user('task'), item, answer('ok')] }
    assert.equal(onProvider(body, ctx), undefined)
    assert.equal(logs.length, 1)
    assert.match(logs[0], /请求体.*1024 KiB.*HANDOFF/)
    assert.doesNotMatch(logs.pop(), /PRIVATE|tokens/)
  }
})

test('protected history, aliases, scope and /compact stay intact, with private preflight hints only when enabled', t => {
  const logs = []
  t.mock.method(console, 'log', line => logs.push(line))
  const body = { input: [user('PRIVATE'), ...tools(3, 9000)], prompt_cache_key: 'same' }
  const before = structuredClone(body)
  const options = { maxBodyKiB: 8, pirtenOutputLimitEnabled: false, pirtenAliases: ['mirror'], logCompactions: true }
  for (const id of ['pirten', 'mirror', 'xingchiapi']) {
    assert.equal(onProvider(body, context(id, options)), undefined)
    const hint = logs.pop()
    assert.match(hint, /请求体.*KiB.*交接/)
    assert.doesNotMatch(hint, /PRIVATE|same|\/compact/)
    assert.equal(logs.length, 0)
  }
  for (const change of [{enabled:false}, {mode:'paused'}, {providers:[]}, {maxBodyKiB:0}, {turnGuardEnabled:false}]) {
    assert.equal(onProvider(body, context('relay', { ...options, ...change })), undefined)
  }
  assert.equal(onProvider(body, context('openminds', { ...options, openMindsEnabled:false })), undefined)
  assert.equal(onProvider(body, { ...context('relay', options), path: '/v1/responses/compact' }), undefined)
  assert.equal(onProvider(body, context('pirten', { ...options, logCompactions: false })), undefined)
  assert.deepEqual(logs, [])
  assert.deepEqual(body, before)
})

test('recognizes HTTP 413 and structured size errors once per request without replay or disclosure', t => {
  const logs = []
  t.mock.method(console, 'log', line => logs.push(line))
  for (const id of ['relay', 'pirten', 'xingchiapi']) {
    const ctx = context(id, { logCompactions: true })
    for (const error of [{ code: 'request_entity_too_large' }, { type: 'payload_too_large' }, { message: 'request body too large PRIVATE' }, { message: '请求体过大 PRIVATE' }]) {
      onProvider({ input: [user('tiny')] }, ctx)
      assert.equal(onEvent({ type: 'response.failed', response: { error } }, ctx), undefined)
      assert.equal(onResponse({ error }, { ...ctx, status: 413 }), undefined)
      assert.equal(logs.length, 1)
      assert.match(logs[0], /请求体过大/)
      assert.doesNotMatch(logs.pop(), /PRIVATE/)
    }
    onProvider({ input: [user('tiny')] }, ctx)
    onResponse(null, { ...ctx, status: 413 })
    assert.match(logs.pop(), /413/)
    onProvider({ input: [user('tiny')] }, { ...ctx, options: { ...ctx.options, logCompactions: false } })
    onResponse({ error: { message: 'body too large' } }, { ...ctx, status: 413 })
    assert.deepEqual(logs, [])
  }
})

test('the gateway fallback counts UTF-8 bytes without TextEncoder, including escaped lone surrogates', () => {
  const body = { input: [user('Añ中😀\n\ud800'.repeat(100)), answer('old'), user('next'), answer('ok')] }
  body.input[1].content += 'x'.repeat(8192 - bytes(body))
  const ctx = context('relay', { maxBodyKiB: 8 })
  const encoder = globalThis.TextEncoder
  try {
    globalThis.TextEncoder = undefined
    assert.equal(onProvider(body, ctx), undefined)
    body.input[1].content += 'x'
    assert.ok(bytes(onProvider(body, ctx)) <= 8192)
  } finally {
    globalThis.TextEncoder = encoder
  }
})

test('context, authentication and rate-limit failures do not trigger request size advice', t => {
  const logs = []
  t.mock.method(console, 'log', line => logs.push(line))
  for (const status of [400, 401, 403, 429]) {
    const ctx = context('relay', { logCompactions: true })
    onProvider({ input: [user('tiny')] }, ctx)
    const message = status === 400 ? 'context_length_exceeded' : 'proxy rejected request body too large'
    onResponse({ error: { message } }, { ...ctx, status })
  }
  for (const code of ['context_length_exceeded', 'rate_limit_exceeded']) {
    const ctx = context('relay', { logCompactions: true })
    onProvider({ input: [user('tiny')] }, ctx)
    onEvent({ type: 'error', error: { code, message: 'Request too large for this model' } }, ctx)
  }
  assert.deepEqual(logs, [])
})

test('Anthropic digest attempts never mutate consecutive user messages in the original history', () => {
  const body = { messages: [user('start'), answer('x'.repeat(16000)), user('next'), answer('last'), user('one'), user('two')] }
  const original = structuredClone(body)
  const result = onProvider(body, context('relay', { maxBodyKiB: 8 }, 'anthropic'))
  assert.ok(bytes(result) <= 8192)
  assert.equal(result.messages.at(-1).content, 'one\n\ntwo')
  assert.deepEqual(body, original)
})
