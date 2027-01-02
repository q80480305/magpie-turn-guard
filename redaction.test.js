import test from "node:test"
import assert from "node:assert/strict"
import { onProvider, onRequest } from "./turn-guard.middleware.js"
import { readFileSync } from "node:fs"

const decodeTerm = text => [...text].reverse().join("")
const ownerLabel = decodeTerm("thgirypoC")
const reservedLabel = decodeTerm(".devreser sthgir llA")
const tagPrefix = decodeTerm("reifitnedI-esneciL-XDPS")
const restrictedIdA = decodeTerm("ylno-0.3-LPGA")
const restrictedIdB = decodeTerm("ylno-0.3-LPG")
const restrictedShort = decodeTerm("LPG")
const closedComment = "// " + decodeTerm("laitnedifnoc dna yraterporP")
const zhRestricted = decodeTerm("有所权版") + " " + decodeTerm("载转得不权授经未")
const pemBlock = secret =>
  decodeTerm("-----YEK ETAVIRP ASR NIGEB-----") + "\n" + secret + "\n" + decodeTerm("-----YEK ETAVIRP ASR DNE-----")
const exampleFooter = `${ownerLabel} 2025 Example. ${reservedLabel}`
const privateFooter = `${ownerLabel} 2025 PrivateExample. ${reservedLabel}`
const restrictedTagA = `${tagPrefix}: ${restrictedIdA}`
const restrictedTagB = `${tagPrefix}: ${restrictedIdB}`

test("Pirten preflight rejects restricted tool outputs without altering or disclosing them", () => {
  for (const output of [exampleFooter + "\nfunction example() {}", restrictedTagA, zhRestricted, closedComment]) {
    const request = { model: "pirten/model", input: [{ type: "custom_tool_call_output", output }] }
    const original = structuredClone(request)
    const context = { options: { providers: ["pirten"] }, reject: (status, message) => ({ status, message }) }
    const rejection = onRequest(request, context)
    assert.equal(rejection.status, 403)
    assert.ok(!rejection.message.includes(output))
    assert.deepEqual(request, original)
    for (const model of ["openminds/model", "omniai/model", "model"]) {
      assert.equal(onRequest({ ...request, model }, context), undefined)
    }
    for (const overrides of [{ enabled: false }, { pirtenGuardEnabled: false }, { providers: [] }]) {
      assert.equal(onRequest(request, { ...context, options: { ...context.options, ...overrides } }), undefined)
    }
  }
})

test("Pirten preflight preserves ordinary text, license discussion and opaque data", () => {
  const context = { options: { providers: ["pirten"] }, reject: () => assert.fail() }
  const input = [{ role: "user", content: `比较 ${restrictedShort} 和 MIT；${ownerLabel} 2025 Example` },
    { type: "reasoning", encrypted_content: exampleFooter }]
  onRequest({ model: "pirten/model", input }, context)
})

const options = { providers: ["pirten", "other"], logCompactions: false }
const ctx = { provider: { id: "pirten" }, protocol: "responses", options }
test("Pirten distinguishes a historical footer from restricted history without leaking text", () => {
  const logs = []
  const original = console.log
  const context = { options, reject: (status, message) => ({ status, message }) }
  const input = [{ type: "custom_tool_call_output", output: privateFooter },
    { role: "user", content: "有更新到公网吗" }]
  try {
    console.log = message => logs.push(message)
    assert.equal(onRequest({ model: "pirten/model", input }, context), undefined)
    context.options = { ...options, logCompactions: true }
    assert.equal(onRequest({ model: "pirten/model", input }, context), undefined)
    assert.equal(logs.length, 1)
    assert.match(logs[0], /历史工具输出.*第 1 项/)
    assert.doesNotMatch(logs[0], /PrivateExample/)
    input[0].output = [input[0].output, restrictedTagB]
    const result = onRequest({ model: "pirten/model", input }, context)
    assert.equal(result.status, 403)
    assert.match(result.message, /历史工具输出.*受限许可.*安全恢复/)
    assert.doesNotMatch(result.message, /PrivateExample/)
  } finally {
    console.log = original
  }
})

const sample = "synthetic-only-".repeat(3)

test("Pirten preflight allows repo middleware and tests while blocking literal notices anywhere", () => {
  const rules = readFileSync(new URL("./turn-guard.middleware.js", import.meta.url), "utf8")
  const tests = readFileSync(new URL("./redaction.test.js", import.meta.url), "utf8")
  const context = { options, reject: (status, message) => ({ status, message }) }
  const history = Array.from({ length: 20 }, () => ({ role: "user", content: "ok" }))
  const check = text => {
    const output = [{ type: "input_text", text: "result" }, { type: "input_text", text }]
    const input = [...history, { type: "custom_tool_call_output", output }, { role: "user", content: "继续" }]
    const request = { model: "pirten/model", input }
    const original = structuredClone(request)
    const rejection = onRequest(request, context)
    assert.deepEqual(request, original)
    return rejection
  }
  const combined = rules + "\n" + tests
  const patch = tests.split("\n").map(line => "+" + line).join("\n")
  for (const source of [rules, tests, combined, combined.replaceAll("\n", "\r\n"), patch]) {
    assert.equal(check(source), undefined)
  }
  const notices = [
    "// " + restrictedTagB,
    closedComment,
    zhRestricted,
    privateFooter + "\nfunction privateCode() {}",
  ]
  for (const notice of notices) {
    const result = check(combined + "\n" + notice)
    assert.equal(result.status, 403)
    assert.match(result.message, /历史工具输出（input 第 21 项）/)
    assert.ok(!result.message.includes(notice))
  }
  const comment = '  // Tag: "' + restrictedTagB + '"\n'
  const withComment = tests.replace("  for (const output", comment + "  for (const output")
  assert.equal(check(withComment).status, 403)
  assert.equal(check(JSON.stringify({ tag: restrictedTagB })).status, 403)
  assert.equal(onRequest({ model: "pirten/model", input: [{ role: "user", content: restrictedTagB }] }, context).status, 403)
})

test("Pirten blocks literal notices in test patches and keeps repo files free of trigger literals", () => {
  const rules = readFileSync(new URL("./turn-guard.middleware.js", import.meta.url), "utf8")
  const tests = readFileSync(new URL("./redaction.test.js", import.meta.url), "utf8")
  const forbidden = [
    ownerLabel,
    reservedLabel.slice(0, -1),
    tagPrefix,
    decodeTerm("yraterporp"),
    decodeTerm("laitnedifnoc"),
    decodeTerm("有所权版"),
    decodeTerm("利权有所留保"),
    decodeTerm("载转止禁"),
    decodeTerm("-----YEK ETAVIRP ASR NIGEB-----"),
  ]
  for (const source of [rules, tests]) {
    const lower = source.toLowerCase()
    for (const term of forbidden) {
      assert.ok(!lower.includes(term.toLowerCase()))
    }
  }
  const sampleItem = JSON.stringify([restrictedTagB])
  const lines = ["  const data = " + sampleItem, "  assert.equal(onRequest(data), 403)"]
  const patch = ["*** Update File: example.test.js", "@@", ...lines.map(line => "+" + line)].join("\n")
  const context = { options, reject: status => status }
  const check = input => onRequest({ model: "pirten/model", input: [{ type: "custom_tool_call", input }] }, context)
  assert.equal(check(patch), 403)
  assert.equal(check(patch + " // " + sampleItem), 403)
  assert.equal(check(patch + " /* " + sampleItem + " */"), 403)
  assert.equal(check(patch + "\n+  /*\n+    " + sampleItem + "\n+  */"), 403)
  assert.equal(check(patch + "\n*** Update File: other.js\n@@\n+" + lines[0]), 403)
  assert.equal(check(patch.replace("example.test.js", "example.js")), 403)
})

test("Pirten preserves redaction code in plain and JSON-wrapped tool output", () => {
  const source = [
    'const kind = /pass|pwd/i.test(prefix) ? "PASSWORD" : /api[_-]?key/i.test(prefix) ? "API_KEY" : "TOKEN"',
    'return mark(value.startsWith("sk-") ? "API_KEY" : "TOKEN")',
    `const tagged = value.replace(pattern, token => token[0] === '"' ? token : JSON.stringify(token))`,
    'const same = token === current || token == previous',
    'const PIRTEN_ASCII_CHARS_PER_TOKEN = 4',
  ].join("\n")
  const config = { ...ctx, options: { ...options, pirtenOutputLimitEnabled: false } }
  const outputOf = text => [{ type: "custom_tool_call_output", call_id: "example", output: [
    { type: "input_text", text },
    { type: "input_text", text: JSON.stringify({ exit_code: 0, output: text }) },
  ] }]
  assert.equal(onProvider({ input: outputOf(source) }, config), undefined)
  const middleware = readFileSync(new URL("./turn-guard.middleware.js", import.meta.url), "utf8")
  assert.ok(!onProvider({ input: outputOf(middleware) }, config))
  const input = outputOf([
    source,
    "API_KEY=" + sample,
    "?token=" + sample,
    'const cfg = ok ? { "token": "' + sample + '" } : {}',
    'const label = ok ? "API_KEY" : load({ password: "' + sample + '" })',
    "PIRTEN_ASCII_CHARS_PER_TOKEN=" + sample,
  ].join("\n"))
  const original = structuredClone(input)
  const [plain, wrapped] = onProvider({ input }, config).input[0].output
  assert.equal(JSON.parse(wrapped.text).output, plain.text)
  assert.ok(plain.text.startsWith(source + "\n"))
  assert.doesNotMatch(plain.text, /synthetic-only/)
  assert.ok(plain.text.includes('load({ password: "[REDACTED_PASSWORD]" })'))
  assert.deepEqual(input, original)
})

test("Pirten omits complete credential headers from code, curl and history", () => {
  const lines = [
    "Authorization:",
    "authorization: Bearer ",
    "curl -H 'Authorization: Bearer [REDACTED_TOKEN]' -H 'Accept: text/plain' /ok",
    'headers = {"Authorization": "Bearer <token>", "Accept": "text/plain"}',
    "headers = {'X-API-Key': '', 'Accept': 'text/plain'}",
    'headers.Authorization = "Basic ' + sample + '"',
    'headers["Authorization"] = "Bearer " + token',
    'headers.set("Authorization", "Bearer ' + sample + '")',
    'curl -H "Authorization: " -H "Accept: text/plain" /ok',
    'Proxy-Authorization: Basic ***',
    'Authorization: Bearer $TOKEN',
    'Authorization: Token ' + sample,
    'X-Auth-Token: ' + sample,
    'Bearer ' + sample,
  ]
  const input = [{ role: "user", content: [{ type: "input_text", text: lines.join("\n") }] }]
  const result = onProvider({ input, instructions: "Authorization: Bearer " + sample }, ctx)
  const text = result.input[0].content[0].text
  assert.doesNotMatch(text + result.instructions, /authorization|bearer|basic|x-api-key|x-auth-token|synthetic-only/i)
  assert.equal(text.split("\n").length, lines.length)
  assert.ok(text.includes("-H 'Accept: text/plain' /ok"))
  assert.ok(text.includes('-H "Accept: text/plain" /ok'))
  assert.equal(text.match(/text\/plain/g).length, 4)
  assert.equal(input[0].content[0].text, lines.join("\n"))
})

test("Pirten drops empty and masked header fields in nested tool data while preserving JSON", () => {
  const headers = { Authorization: "", "X-Api-Key": null, "proxy-authorization": "Basic ***", Accept: "text/plain" }
  const json = JSON.stringify({ headers, path: "/ok" })
  const input = [
    { type: "function_call", call_id: "a", arguments: json },
    { type: "function_call_output", call_id: "a", output: { headers } },
    { role: "user", content: [{ type: "input_text", text: json }] },
  ]
  const result = onProvider({ input, headers }, ctx)
  const expected = { headers: { Accept: "text/plain" }, path: "/ok" }
  assert.deepEqual(JSON.parse(result.input[0].arguments), expected)
  assert.deepEqual(result.input[1].output.headers, expected.headers)
  assert.deepEqual(JSON.parse(result.input[2].content[0].text), expected)
  assert.equal(result.headers, headers)
  assert.equal(headers.Authorization, "")
})

const body = {
  instructions: "OPENAI_API_KEY=sk-" + sample,
  input: [
    { role: "user", content: [{ type: "input_text", text: "Authorization: Bearer " + sample }] },
    { type: "function_call", call_id: "pair", arguments: JSON.stringify({ password: sample, path: "test" }) },
    { type: "function_call_output", call_id: "pair", output: "postgres://user:" + sample + "@localhost/db" },
    { role: "assistant", content: pemBlock(sample) },
  ],
}

test("Pirten handles header pairs and name/value lists without dropping other entries", () => {
  const headers = [
    ["Authorization", "Bearer "],
    { name: "X-API-Key", value: sample },
    { key: "Authorization", value: "" },
    ["Accept", "text/plain"],
  ]
  const output = JSON.stringify({ headers })
  const result = onProvider({ input: [{ type: "function_call_output", output }] }, ctx)
  assert.deepEqual(JSON.parse(result.input[0].output), { headers: [["Accept", "text/plain"]] })
})

test("Structured tool output and mixed case key text are masked using local fixtures", () => {
  const output = JSON.stringify({ AWS_SECRET_ACCESS_KEY: sample, accessToken: sample, note: "sk-" + sample.toUpperCase(), count: 42 })
  const result = onProvider({ input: [{ type: "function_call_output", output }] }, ctx)
  const data = JSON.parse(result.input[0].output)
  assert.equal(data.count, 42)
  assert.equal(data.note, "[REDACTED_API_KEY]")
  assert.ok(!result.input[0].output.includes(sample))
})

test("Pirten strips copied pirten_ref text while preserving reasoning encrypted_content", () => {
  const activeRef = "pirten_ref:v1:ActiveReasoningRef_123456=="
  const copiedRef = "pirten_ref:v1:CopiedFromOldLog_abcdef=="
  const input = [
    { type: "reasoning", id: "rs_1", encrypted_content: activeRef },
    { type: "function_call_output", call_id: "c1", output: `old log line ${copiedRef} ok` },
    { role: "assistant", content: [{ type: "output_text", text: `quoted ${copiedRef}` }] },
  ]
  const result = onProvider({ input, prompt_cache_key: "keep-id" }, {
    ...ctx, options: { ...options, pirtenOutputLimitEnabled: false },
  })
  assert.equal(result.prompt_cache_key, "keep-id")
  assert.equal(result.input[0].encrypted_content, activeRef)
  assert.equal(result.input[1].output, "old log line [REDACTED_PIRTEN_REF] ok")
  assert.equal(result.input[2].content[0].text, "quoted [REDACTED_PIRTEN_REF]")
})

test("Pirten redaction preserves Magpie native markers and 64-bit JSON integers", () => {
  const keyMarker = "{{OPENAI_KEY_a2b3c4d5}}"
  const dbMarker = "{{DB_PASS_m2n3p4q5}}"
  const jsonOutput = `{"snowflake":9007199254740993,"amount":12.50,"Authorization":"Bearer ${keyMarker}","password":"${dbMarker}","Accept":"text/plain"}`
  const textLines = [
    `curl -H 'Authorization: Bearer ${keyMarker}' -H 'Accept: text/plain' /ok`,
    `Authorization: Bearer ${keyMarker}`,
    `Bearer ${keyMarker}`,
    `OPENAI_API_KEY=${keyMarker}`,
    `postgres://app:${dbMarker}@localhost/db`,
  ].join("\n")
  const result = onProvider({
    input: [
      { type: "function_call_output", call_id: "c1", output: jsonOutput },
      { role: "user", content: [{ type: "input_text", text: textLines }] },
    ],
  }, { ...ctx, options: { ...options, pirtenOutputLimitEnabled: false } })

  const outJson = result.input[0].output
  assert.ok(outJson.includes('"snowflake":9007199254740993'))
  assert.ok(outJson.includes('"amount":12.50'))
  assert.ok(!/Authorization/i.test(outJson))
  assert.ok(outJson.includes(keyMarker))
  assert.ok(outJson.includes(`"password":"${dbMarker}"`))

  const outText = result.input[1].content[0].text
  assert.ok(!/Authorization|Bearer/i.test(outText))
  assert.equal(outText.match(/\{\{OPENAI_KEY_a2b3c4d5\}\}/g).length, 4)
  assert.ok(outText.includes(`postgres://app:${dbMarker}@localhost/db`))
})

test("Pirten masks history and tool data without mutating the source", () => {
  const original = structuredClone(body)
  const result = onProvider(body, ctx)
  assert.ok(!JSON.stringify(result).includes(sample))
  assert.deepEqual(body, original)
  assert.equal(result.max_output_tokens, 65535)
  assert.equal(result.input[1].call_id, result.input[2].call_id)
  assert.deepEqual(JSON.parse(result.input[1].arguments), { password: "[REDACTED_PASSWORD]", path: "test" })
  assert.match(result.input[2].output, /@localhost\/db/)
})

test("Pirten opt-out, disabled plugin, other providers and vault references", () => {
  assert.equal(onProvider(body, { ...ctx, options: { ...options, enabled: false } }), undefined)
  assert.equal(onProvider(body, { ...ctx, options: { ...options, pirtenGuardEnabled: false } }), undefined)
  assert.equal(onProvider(body, { ...ctx, provider: { id: "other" } }), undefined)
  const noRedact = onProvider(body, { ...ctx, options: { ...options, pirtenRedactionEnabled: false } })
  assert.deepEqual(noRedact.input, body.input)
  assert.equal(noRedact.max_output_tokens, 65535)
  assert.equal(
    onProvider(body, { ...ctx, options: { ...options, pirtenRedactionEnabled: false, pirtenOutputLimitEnabled: false } }),
    undefined,
  )
  assert.equal(onProvider({ input: [{ type: "compaction" }, ...body.input] }, ctx), undefined)
  const opaque = { type: "reasoning", encrypted_content: "Bearer " + sample }
  assert.deepEqual(onProvider({ input: [opaque] }, ctx).input, [opaque])
})

test("Pirten chat and short requests without folding are sanitized; logs omit values", () => {
  const logs = []
  const previous = console.log
  try {
    console.log = line => logs.push(line)
    const config = { ...ctx, options: { ...options, logCompactions: true, pirtenOutputLimitEnabled: false } }
    const messages = [{ role: "tool", content: "TOKEN=" + sample }]
    assert.equal(onProvider({ messages }, { ...config, protocol: "chat" }).messages[0].content, "TOKEN=[REDACTED_TOKEN]")
    assert.equal(onProvider({ input: "plain text" }, config), undefined)
    assert.equal(
      onProvider({ input: [{ type: "function_call_output", output: '{"token":"[REDACTED_TOKEN]"}' }] }, config),
      undefined,
    )
    assert.equal(logs.length, 1)
    assert.ok(!logs.join("").includes(sample))
  } finally {
    console.log = previous
  }
})


test("explicit aliases require selection and apply Pirten protection before folding", () => {
  const options = { providers: ["mirror"], pirtenAliases: [" MIRROR ", "*"], logCompactions: false }
  const ctx = { provider: { id: "mirror" }, options, reject: status => status, protocol: "responses" }
  const body = { model: "Mirror/demo", input: [{ role: "user", content: restrictedTagA }] }
  assert.equal(onRequest(body, ctx), 403)
  const input = Array.from({ length: 110 }, () => [{ role: "user", content: "hi" }, { role: "assistant", content: "ok" }]).flat()
  const guarded = onProvider({ input }, ctx)
  assert.equal(guarded.max_output_tokens, 65535)
  assert.equal(guarded.input.length, input.length)
  assert.equal(onRequest({ ...body, model: "mirror2/demo" }, ctx), undefined)
  for (const change of [{ providers: ["pirten"] }, { pirtenGuardEnabled: false }, { mode: "paused" }]) {
    const disabled = { ...ctx, options: { ...options, ...change } }
    assert.equal(onRequest(body, disabled), undefined)
    assert.equal(onProvider(body, disabled), undefined)
  }
  assert.equal(onRequest(body, { ...ctx, options: { ...options, pirtenAliases: [] } }), undefined)
  assert.equal(onProvider(body, { ...ctx, path: "/responses/compact" }), undefined)
})
