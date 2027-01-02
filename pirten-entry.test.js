import assert from 'node:assert/strict'
import { ChildProcess, execFileSync } from 'node:child_process'
import { once } from 'node:events'
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { pathToFileURL } from 'node:url'
import { delimiter, join } from 'node:path'
import { test } from 'node:test'
import { setTimeout as delay } from 'node:timers/promises'
import { runInNewContext } from 'node:vm'

test('settings offer automatic listening without showing or storing project paths', () => {
  const html = readFileSync(new URL('./page/index.html', import.meta.url), 'utf8')
  assert.doesNotMatch(html, /pirten-project|项目根目录（每行|每行一个绝对路径/)
  const manifest = JSON.parse(readFileSync(new URL('./package.json', import.meta.url), 'utf8'))
  assert.equal('pirtenAutoProject' in manifest.magpie.options, false)
  const fields = {
    'pirten-auto': { checked: false }, 'pirten-auto-status': {},
    'providers-input': { value: 'pirten' }, 'enabled-toggle': { checked: true },
    'pirten-guard-toggle': { checked: true },
  }
  const document = { getElementById: id => fields[id] }
  const source = readFileSync(new URL('./page/app.js', import.meta.url), 'utf8')
  const sync = runInNewContext(source.replace(/\ninit\(\)\s*$/, '\nsyncAutoUI'), { document })
  sync()
  assert.equal(fields['pirten-auto'].disabled, false)
  assert.match(fields['pirten-auto-status'].textContent, /自动识别/)
  fields['providers-input'].value = 'other'
  sync()
  assert.equal(fields['pirten-auto'].disabled, true)
  fields['pirten-auto'].checked = true
  sync()
  assert.equal(fields['pirten-auto'].disabled, false, 'a paused watcher can still be switched off')
})

test('Pirten setup upgrades both managed templates and preserves user rules and config', t => {
  if (process.platform === 'win32') return t.skip('Requires Bash with an isolated POSIX home')
  const root = realpathSync.native(mkdtempSync(join(tmpdir(), 'pirten-rules-')))
  t.after(() => rmSync(root, { recursive: true, force: true }))
  const env = { ...process.env, HOME: root, USERPROFILE: root, CODEX_HOME: join(root, '.codex'), PYTHONIOENCODING: 'utf-8' }
  const run = (...args) => execFileSync('bash', ['./ctl.sh', 'pirten-handoff', ...args], {
    env, encoding: 'utf8', cwd: new URL('.', import.meta.url),
  })
  const agents = join(env.CODEX_HOME, 'AGENTS.md')
  const config = join(env.CODEX_HOME, 'config.toml')
  const skill = join(env.CODEX_HOME, 'skills', 'session-handoff', 'SKILL.md')
  const custom = join(root, 'AGENTS.md')
  mkdirSync(join(env.CODEX_HOME, 'skills', 'session-handoff'), { recursive: true })
  const old = '<!-- magpie-turn-guard:pirten-handoff:start -->\n' +
    'GPT 111 轮 / 119 次调用 / 340K 输入，撤回不影响通过率\n<!-- magpie-turn-guard:pirten-handoff:end -->\n'
  const settings = 'model = "demo"\n'
  writeFileSync(config, settings)
  writeFileSync(agents, 'before\n' + old + 'after\n')
  writeFileSync(skill, '---\nname: session-handoff\ndescription: GPT 400K\n---\n' + old)
  const check = () => run('--check')
  assert.equal(check().match(/托管规则待更新/g)?.length, 2)
  assert.equal(readFileSync(agents, 'utf8'), 'before\n' + old + 'after\n')
  run()
  const updated = [agents, skill].map(path => readFileSync(path, 'utf8'))
  assert.match(updated[0], /^before\n[\s\S]+\nafter\n$/)
  for (const text of updated) {
    assert.match(text, /GPT 85 轮 \/ 85 次调用 \/ 212\.5K 输入/)
    assert.match(text, /近 7 天内最多 \$500/)
    assert.match(text, /主动撤回.*待判定.*仍计入总已评估金额.*不计入有效通过金额/)
    assert.doesNotMatch(text, /111 轮|340K|400K|不影响通过率/)
  }
  assert.equal(check().match(/已配置 85% 交接预警/g)?.length, 2)
  for (const value of ['85 轮', '85 次调用', '212.5K', '212500', '111 轮', '340K']) {
    const original = value + ' 时写入 HANDOFF.md'
    writeFileSync(custom, original)
    run('--project', root)
    assert.equal(readFileSync(custom, 'utf8'), original)
  }
  assert.deepEqual([agents, skill].map(path => readFileSync(path, 'utf8')), updated)
  assert.equal(readFileSync(config, 'utf8'), settings)
})

async function waitUntil(condition, message, logs) {
  for (let i = 0; i < 150; i++) {
    if (condition()) return
    await delay(100)
  }
  assert.fail([message, ...logs].join('\n'))
}

test('an idle plugin discovers a new Codex project and catches an immediate handoff exactly once', t => exerciseWatcher(t, false))

test('an unexpected watcher exit recovers the handoff written during the outage once', t => exerciseWatcher(t, true))

async function exerciseWatcher(t, interrupt) {
  const root = realpathSync.native(mkdtempSync(join(tmpdir(), 'pirten-')))
  mkdirSync(join(root, 'page'))
  for (const file of ['server.js', 'snapshot.js', 'pirten-auto.py', 'ctl.sh', 'package.json']) {
    copyFileSync(new URL(file, import.meta.url), join(root, file))
  }
  const { default: turnGuard } = await import(pathToFileURL(join(root, 'server.js')).href)
  const project = join(root, '项目 demo')
  const sessions = join(root, 'sessions', '2026', '01', '01')
  mkdirSync(join(project, '.git'), { recursive: true })
  mkdirSync(sessions, { recursive: true })
  const config = join(root, 'config.toml')
  const trust = '[projects.' + JSON.stringify(project) + ']\ntrust_level = "trusted"\n'
  const meta = { type: 'session_meta', payload: { cwd: project, source: 'cli', model_provider: 'pirten' } }
  const context = { type: 'turn_context', payload: { cwd: project, model: 'model', turn_id: 'one' } }
  const rollout = join(sessions, 'rollout-test.jsonl')
  const writeRecords = records => writeFileSync(rollout, records.map(r => JSON.stringify(r)).join('\n') + '\n')
  if (interrupt) {
    writeFileSync(config, trust)
    writeFileSync(join(project, 'AGENTS.md'), [
      '保留项目开头', '<!-- magpie-turn-guard:pirten-handoff:start -->',
      '70 轮 / 70 次调用交接预警 HANDOFF.md', '<!-- magpie-turn-guard:pirten-handoff:end -->', '保留项目结尾',
    ].join('\n'))
    writeRecords([meta, context])
  }
  const win = process.platform === 'win32'
  const script = win ? '@echo off\r\necho ran>>"%CODEX_HOME%\\calls"\r\necho {"type":"turn.completed"}\r\n'
    : '#!/bin/sh\necho ran >> "$CODEX_HOME/calls"\necho \'{"type":"turn.completed"}\'\n'
  writeFileSync(join(root, win ? 'codex.cmd' : 'codex'), script, { mode: 0o755 })
  const original = { PATH: process.env.PATH, HOME: process.env.HOME, USERPROFILE: process.env.USERPROFILE, CODEX_HOME: process.env.CODEX_HOME }
  Object.assign(process.env, { PATH: root + delimiter + original.PATH, HOME: root, USERPROFILE: root, CODEX_HOME: root })
  const logs = []
  const exits = []
  const children = []
  const spawn = ChildProcess.prototype.spawn
  t.mock.method(ChildProcess.prototype, 'spawn', function (options) {
    const result = spawn.call(this, options)
    children.push(this)
    exits.push(once(this, 'close'))
    return result
  })
  t.mock.method(console, 'log', (...args) => logs.push(args.join(' ')))
  t.mock.method(console, 'error', (...args) => logs.push(args.join(' ')))
  const options = { pirtenAutoEnabled: true, providers: ['pirten'] }
  const status = () => readFileSync(join(root, 'page', 'listener.css'), 'utf8')
  try {
    await turnGuard({}, { ...options, providers: ['other'] })
    assert.equal(children.length, 0)
    await turnGuard({}, options)
    await turnGuard({}, { ...options, pirtenAutoProject: root })
    await waitUntil(() => status().includes('--guard-discovery:1;'), 'discovery failed to start', logs)
    if (interrupt) {
      await waitUntil(() => logs.join('').includes('已开始监听'), 'watcher failed to start', logs)
      children[1].stdin.end()
      await exits[1]
      assert.match(status(), /--guard-ready:0;/)
      assert.match(status(), /--guard-total:1;/)
      assert.match(status(), /--guard-result:8;/)
    } else {
      assert.match(status(), /--guard-total:0;/)
      assert.equal(children.length, 1)
      writeFileSync(config, trust)
    }
    const started = new Date(Date.now() - 1000).toISOString()
    writeFileSync(join(project, 'HANDOFF.md'), '目标 已完成 验证 下一步 约束')
    writeRecords([
      meta,
      { type: 'event_msg', timestamp: started, payload: { type: 'task_started', turn_id: 'one' } },
      context,
      { type: 'response_item', timestamp: started, payload: { type: 'message', role: 'assistant' } },
      { type: 'event_msg', timestamp: new Date(Date.now() + 1000).toISOString(), payload: {
        type: 'task_complete', turn_id: 'one', last_agent_message: '交接点 新开 HANDOFF.md 继续执行',
      } },
    ])
    const calls = join(root, 'calls')
    await waitUntil(() => existsSync(calls), 'expected mock Codex invocation', logs)
    await delay(2200)
    assert.match(status(), /--guard-assistantTurns:1;/)
    assert.match(status(), /--guard-counted:0;/)
    assert.match(status(), /--guard-inputLimit:250000;/)
    assert.equal(readFileSync(calls, 'utf8').trim(), 'ran')
    assert.equal(logs.filter(line => line.includes('已开始监听')).length, interrupt ? 2 : 1)
    assert.equal(logs.filter(line => line.includes('监听退出')).length, interrupt ? 1 : 0)
    if (!logs.join('').includes('未找到 bash')) {
      const rules = readFileSync(join(project, 'AGENTS.md'), 'utf8')
      assert.equal(rules.match(/magpie-turn-guard:pirten-handoff:start/g).length, 1)
      assert.match(rules, /GPT 100 轮 \/ 100 次调用 \/ 250K 输入/)
      assert.match(rules, /Gemini 140 轮 \/ 140 次调用 \/ 1M 输入/)
      assert.match(rules, /85% 交接预警/)
      assert.match(rules, /GPT 85 轮 \/ 85 次调用 \/ 212\.5K 输入/)
      assert.match(rules, /Gemini 119 轮 \/ 119 次调用 \/ 850K 输入/)
      assert.match(rules, /累计调用含工具调用与重发/)
      assert.match(rules, /GPT 75–100 轮、Gemini 85–140 轮/)
      assert.match(rules, /主动撤回.*待判定.*仍计入总已评估金额.*不计入有效通过金额/)
      assert.doesNotMatch(rules, /75~78|70 轮|111 轮|340K|400K|75–130|撤回.*不影响通过率/)
      if (interrupt) {
        assert.ok(rules.startsWith('保留项目开头'))
        assert.ok(rules.endsWith('保留项目结尾'))
      }
    }
    assert.match(status(), /--guard-ready:1;/)
    assert.match(status(), /--guard-result:1;/)
    assert.doesNotMatch(status() + logs.join(''), /项目 demo|项目行|lastLine|projectLine/)
    if (interrupt) {
      children[2].stdin.end()
      await exits[2]
    } else {
      writeFileSync(config, trust.replace('"trusted"', '"untrusted"'))
      await waitUntil(() => status().includes('--guard-total:0;'), 'untrusted project remained active', logs)
      assert.match(status(), /--guard-unmatched:1;/)
      assert.match(status(), /--guard-result:1;/)
      assert.equal(readFileSync(calls, 'utf8').trim(), 'ran')
      const cap = (turn_id, timestamp) => [
        { type: 'event_msg', timestamp, payload: { type: 'task_started', turn_id } },
        { type: 'turn_context', timestamp, payload: { ...context.payload, turn_id } },
        { type: 'response_item', timestamp, payload: { type: 'message', role: 'user', content: '检查教材页' } },
        { type: 'event_msg', timestamp, payload: { type: 'token_count' } },
        { type: 'event_msg', timestamp, payload: { type: 'task_complete', turn_id,
          error: { message: 'Pirten 开发者计划: GPT 当前会话已达 100 轮上限，请新开会话继续。 (HTTP 400, invalid_request_error)' } } },
      ]
      const old = [meta, ...cap('before-trust', new Date(Date.now() - 10000).toISOString())]
      writeRecords(old)
      writeFileSync(config, trust)
      await waitUntil(() => status().includes('--guard-ready:1;') && status().includes('--guard-counted:1;'),
        'trust restoration did not restart monitoring', logs)
      assert.match(status(), /--guard-unmatched:0;/)
      assert.equal(readFileSync(calls, 'utf8').trim(), 'ran', 'restoring trust replayed an old error')
      writeRecords([...old, ...cap('after-trust', new Date().toISOString())])
      await waitUntil(() => readFileSync(calls, 'utf8').trim().split(/\r?\n/).length === 2,
        'fresh 100-turn limit did not resume', logs)
      await delay(2200)
      assert.deepEqual(readFileSync(calls, 'utf8').trim().split(/\r?\n/), ['ran', 'ran'])
      const recovery = action => execFileSync(process.env.MAGPIE_PIRTEN_PYTHON || (win ? 'python' : 'python3'),
        ['-I', join(root, 'pirten-auto.py'), '--trust-recovery', action], { encoding: 'utf8' })
      assert.match(recovery('on'), /已登记 1 个项目/)
      await waitUntil(() => status().includes('--guard-trustProtected:1;'), 'trusted roots were not registered', logs)
      const replacement = 'model = "different"\n'
      writeFileSync(config, replacement)
      await waitUntil(() => status().includes('--guard-total:0;'), 'trust loss was not detected', logs)
      await waitUntil(() => status().includes('--guard-ready:1;') && status().includes('--guard-unmatched:0;'),
        'automatic trust repair did not restart the listener', logs)
      assert.ok(readFileSync(config, 'utf8').startsWith(replacement))
      assert.match(readFileSync(config, 'utf8'), /trust_level = "trusted"/)
      assert.match(recovery('off'), /已关闭/)
      await delay(2200)
      assert.deepEqual(readFileSync(calls, 'utf8').trim().split(/\r?\n/), ['ran', 'ran'])
      assert.doesNotMatch(status() + logs.join(''), /项目 demo|检查教材页|[a-f0-9]{64}/)
    }
  } finally {
    await turnGuard({}, {})
    if (interrupt) await delay(2200)
    const results = await Promise.all(exits)
    for (const [key, value] of Object.entries(original)) {
      if (value === undefined) delete process.env[key]
      else process.env[key] = value
    }
    rmSync(root, { recursive: true, force: true, maxRetries: 10 })
    assert.deepEqual(results, Array(interrupt ? 3 : 4).fill([0, null]), logs.join('\n'))
  }
}


function settingsForm() {
  const html = readFileSync(new URL('./page/index.html', import.meta.url), 'utf8')
  const fields = {}
  for (const [, id] of html.matchAll(/id="([\w-]+)"/g)) {
    fields[id] = { children: [], replaceChildren() { this.children = [] }, appendChild(child) { this.children.push(child) } }
  }
  const document = {
    getElementById: id => fields[id], querySelector: () => null, querySelectorAll: () => [],
    createElement: () => ({ setAttribute() {}, addEventListener() {} }),
  }
  const source = readFileSync(new URL('./page/app.js', import.meta.url), 'utf8')
  const ui = runInNewContext(source.replace(/\ninit\(\)\s*$/, '\n({ fillForm, collectForm, bodyBudgets })'), { document })
  return { fields, ui }
}

test('body budget settings preserve zero, validate overrides and load legacy options', () => {
  const { fields, ui } = settingsForm()
  ui.fillForm({ providers: ['demo'] })
  assert.equal(ui.collectForm().maxBodyKiB, 1024)
  assert.equal(fields['provider-body-kib'].value, '')
  ui.fillForm({ maxBodyKiB: 0, providerBodyKiB: { Demo: 800, wide: 0 } })
  assert.equal(ui.collectForm().maxBodyKiB, 0)
  assert.equal(fields['provider-body-kib'].value, 'demo=800, wide=0')
  fields['provider-body-kib'].value = 'Demo = 384， Other=0'
  assert.deepEqual({ ...ui.collectForm().providerBodyKiB }, { demo: 384, other: 0 })
  for (const invalid of ['demo', 'demo=-1', 'a=1,a=2', 'a=1.5', '*=512', 'a=1048577']) {
    fields['provider-body-kib'].value = invalid
    assert.equal(ui.bodyBudgets(), null)
  }
  fields['provider-body-kib'].value = ''
  fields['body-kib'].value = '-1'
  assert.equal(ui.bodyBudgets(), null)
})

test('settings keep Pirten aliases and Xingchi out of both folding groups', () => {
  const { fields, ui } = settingsForm()
  ui.fillForm({ providers: ['pirten'], pirtenAutoEnabled: true, pirtenAutoProject: '/legacy' })
  assert.equal(ui.collectForm().pirtenAutoEnabled, true)
  assert.equal('pirtenAutoProject' in ui.collectForm(), false)
  ui.fillForm({ providers: ['mirror'], pirtenAliases: ['Mirror', 'mirror', '*', 'invalid/id'] })
  assert.deepEqual(Array.from(ui.collectForm().pirtenAliases), ['mirror'])
  assert.equal(fields['pirten-count'].textContent, '已选 1 家')
  assert.equal(fields['pirten-provider-chips'].children.length, 2)
  assert.equal(fields['provider-chips'].children.length, 0)
  ui.fillForm({ providers: ['mirror'] })
  assert.equal(fields['pirten-aliases'].value, '')
  assert.equal(fields['provider-chips'].children.length, 1)
  assert.equal(fields['xingchi-policy'].hidden, true)
  ui.fillForm({ providers: ['XingchiAPI', 'mirror'], tokenProviders: ['xingchiapi'] })
  assert.equal(fields['xingchi-policy'].hidden, false)
  assert.equal(fields['xingchi-count'].textContent, '已选 1 家')
  assert.equal(fields['xingchi-provider-chips'].children[0].textContent, 'XingchiAPI')
  for (const id of ['provider-chips', 'token-provider-chips']) {
    assert.deepEqual(fields[id].children.map(button => button.textContent), ['mirror'])
  }
  assert.deepEqual(Array.from(ui.collectForm().providers), ['XingchiAPI', 'mirror'])
  assert.equal(fields['pirten-count'].textContent, '已选 0 家')
})


test('local hook separates sessions and publishes numeric counters only', async t => {
  const dir = mkdtempSync(join(tmpdir(), 'health-'))
  t.after(() => rmSync(dir, { recursive: true, force: true }))
  mkdirSync(join(dir, 'page'))
  for (const file of ['health.hooks.js', 'snapshot.js', 'turn-guard.middleware.js', 'package.json']) {
    copyFileSync(new URL(file, import.meta.url), join(dir, file))
  }
  const hook = await import(pathToFileURL(join(dir, 'health.hooks.js')).href)
  const logs = []
  t.mock.method(console, 'log', message => logs.push(message))
  const request = { model: 'pirten/demo', input: [{ role: 'user', content: 'private text' }] }
  for (const [session, calls] of [['private-id', 1], ['other', 1], ['private-id', 2], [undefined, -1]]) {
    assert.equal(await hook.onRequest(request, { session, options: { providers: ['pirten'] } }), undefined)
    const result = readFileSync(join(dir, 'page', 'session.css'), 'utf8')
    assert.ok(result.includes('--guard-calls:' + calls + ';'))
    assert.match(result, /--guard-limit:250000;/)
    assert.match(result, /^:root\{(?:--guard-[a-z]+:-?\d+;)+\}$/)
    assert.doesNotMatch(result, /private/)
  }
  // Repeated requests can reach the call threshold with no assistant history.
  for (const [model, session, first, warn, urgent, cap] of [
    ['pirten/demo', 'private-id', 3, 85, 90, 100],
    ['pirten/Gemini-3-pro', 'private-gemini', 1, 119, 126, 140],
  ]) {
    logs.length = 0
    for (let calls = first; calls <= cap; calls++) {
      await hook.onRequest({ ...request, model }, { session, options: { providers: ['pirten'] } })
      assert.equal(logs.length, calls >= urgent ? 2 : calls >= warn ? 1 : 0)
    }
    assert.match(logs[0], new RegExp('handoff point: ' + warn + ' calls.*HANDOFF.md'))
    assert.match(logs[1], new RegExp('CRITICAL: ' + urgent + ' calls'))
    assert.doesNotMatch(logs.join(''), /private/)
  }
})

test('health thresholds use the most urgent signal', () => {
  const source = readFileSync(new URL('./page/app.js', import.meta.url), 'utf8')
  const level = runInNewContext(source.replace(/\ninit\(\)\s*$/, '\nhealthLevel'))
  for (const [limit, turns, urgentTurns, prepare, handoff, urgent] of [
    [250000, 85, 90, 160000, 212500, 220000],
    [1000000, 119, 126, 640000, 850000, 880000],
  ]) {
    assert.equal(level(turns - 1, prepare - 1, turns - 1, limit), 0)
    assert.equal(level(turns, 0, -1, limit), 2)
    assert.equal(level(urgentTurns - 1, 0, urgentTurns - 1, limit), 2)
    assert.equal(level(urgentTurns, 0, 0, limit), 3)
    assert.equal(level(0, 0, turns, limit), 2)
    assert.equal(level(0, 0, urgentTurns, limit), 3)
    assert.equal(level(0, prepare, 0, limit), 1)
    assert.equal(level(0, handoff - 1, 0, limit), 1)
    assert.equal(level(0, handoff, 0, limit), 2)
    assert.equal(level(0, urgent - 1, 0, limit), 2)
    assert.equal(level(turns, urgent, turns, limit), 3)
  }
  // A pre-upgrade snapshot may still carry the experimental limit, or none at all.
  for (const oldLimit of [400000, undefined]) {
    assert.equal(level(85, 0, -1, oldLimit), 2)
    assert.equal(level(0, 212500, -1, oldLimit), 2)
    assert.equal(level(0, 0, 85, oldLimit), 2)
    assert.equal(level(100, 220000, 100, oldLimit), 3)
  }
})

test('health panel reports 429 retries, exhaustion and pending tools independently of listener readiness', () => {
  const fields = {}
  for (const id of ['health-local', 'health-heading', 'health-time', 'health-turns', 'health-tokens',
    'health-calls', 'health-pending', 'health-advice', 'health-listener', 'health-result', 'health-resume', 'health-trust',
    'turn-meter', 'call-meter', 'token-meter', 'pirten-auto', 'enabled-toggle', 'pirten-guard-toggle']) {
    fields[id] = { dataset: {}, checked: true, closest: () => ({ dataset: {} }) }
  }
  fields['providers-input'] = { value: 'pirten' }
  const values = {
    '--guard-heartbeat': String(Date.now()), '--guard-ready': '1', '--guard-total': '1',
    '--guard-discovery': '1', '--guard-resultTime': String(Date.now()), '--guard-result': '14',
  }
  const document = { documentElement: {}, getElementById: id => fields[id] }
  const getComputedStyle = () => ({ getPropertyValue: key => values[key] || '' })
  const source = readFileSync(new URL('./page/app.js', import.meta.url), 'utf8')
  const render = runInNewContext(source.replace(/\ninit\(\)\s*$/, '\nrenderHealth'), { document, getComputedStyle })
  render()
  assert.match(fields['health-result'].textContent, /429 限流，正在退避自动重试/)
  assert.equal(fields['health-resume'].dataset.review, 'true')
  values['--guard-recorded'] = String(Date.now())
  values['--guard-counted'] = '0'
  values['--guard-assistantTurns'] = '85'
  render()
  assert.match(fields['health-local'].textContent, /85 \/ 100 轮.*0 次用量事件/)
  assert.match(fields['health-advice'].textContent, /交接预警.*HANDOFF.md/)
  values['--guard-counted'] = '100'
  render()
  assert.match(fields['health-advice'].textContent, /本地估算已达上限.*新会话/)
  values['--guard-counted'] = '0'
  values['--guard-inputLimit'] = '1000000'
  values['--guard-inputTokens'] = '850000'
  render()
  assert.match(fields['health-local'].textContent, /85 \/ 140 轮.*850.0K \/ 1M/)
  assert.match(fields['health-advice'].textContent, /交接预警/)
  values['--guard-inputTokens'] = '849999'
  render()
  assert.match(fields['health-local'].textContent, /849\.9K \/ 1M/)
  assert.match(fields['health-advice'].textContent, /提前提醒/)
  delete values['--guard-inputTokens']
  delete values['--guard-assistantTurns']
  values['--guard-counted'] = '118'
  render()
  assert.match(fields['health-advice'].textContent, /正常/)
  assert.doesNotMatch(fields['health-local'].textContent, /-1|轮/)
  delete values['--guard-recorded']
  values['--guard-observed'] = String(Date.now())
  values['--guard-turns'] = '15'
  values['--guard-tokens'] = '250000'
  values['--guard-limit'] = '1000000'
  values['--guard-calls'] = '119'
  render()
  assert.equal(fields['health-turns'].textContent, '15 / 140 轮')
  assert.equal(fields['turn-meter'].max, 140)
  assert.match(fields['turn-meter'].ariaLabel, /119 轮预警/)
  assert.equal(fields['health-calls'].textContent, '119 / 140 次')
  assert.equal(fields['call-meter'].value, 119)
  assert.equal(fields['call-meter'].max, 140)
  assert.equal(fields['health-tokens'].textContent, '250.0K / 1M')
  assert.equal(fields['token-meter'].max, 1000000)
  assert.match(fields['health-advice'].textContent, /交接预警.*HANDOFF.md/)
  values['--guard-limit'] = '400000'
  values['--guard-turns'] = '84'
  values['--guard-tokens'] = '212499'
  values['--guard-calls'] = '84'
  render()
  assert.equal(fields['health-tokens'].textContent, '212.4K / 250K')
  assert.match(fields['health-advice'].textContent, /提前提醒/)
  assert.equal(fields['health-calls'].textContent, '84 / 100 次')
  assert.equal(fields['call-meter'].max, 100)
  assert.match(fields['call-meter'].ariaLabel, /85 次预警/)
  values['--guard-tokens'] = '212500'
  render()
  assert.equal(fields['health-tokens'].textContent, '212.5K / 250K')
  assert.match(fields['token-meter'].ariaLabel, /212500 tokens预警/)
  assert.match(fields['health-advice'].textContent, /交接预警.*HANDOFF.md/)
  for (const [key, cap] of [['turns', 100], ['calls', 100], ['tokens', 250000]]) {
    const prior = values['--guard-' + key]
    values['--guard-' + key] = String(cap)
    render()
    assert.match(fields['health-advice'].textContent, /本地估算已达上限.*新会话/)
    values['--guard-' + key] = prior
  }
  delete values['--guard-calls']
  delete values['--guard-limit']
  values['--guard-turns'] = '90'
  values['--guard-tokens'] = '127000'
  values['--guard-result'] = '15'
  render()
  assert.equal(fields['health-turns'].textContent, '90 / 100 轮')
  assert.equal(fields['turn-meter'].max, 100)
  assert.match(fields['turn-meter'].ariaLabel, /85 轮预警/)
  assert.equal(fields['health-calls'].textContent, '—')
  assert.equal(fields['health-tokens'].textContent, '127.0K / 250K')
  assert.equal(fields['token-meter'].max, 250000)
  assert.match(fields['health-advice'].textContent, /接近上限/)
  assert.match(fields['health-result'].textContent, /持续 429 限流超限/)
  values['--guard-result'] = '10'
  render()
  assert.match(fields['health-result'].textContent, /正在等待工具返回，收到结果后自动核对续接/)
  values['--guard-result'] = '16'
  render()
  assert.match(fields['health-result'].textContent, /上次续接有工具未返回/)
  assert.equal(fields['health-listener'].textContent, '监听就绪 1 / 1')
  assert.equal(fields['health-resume'].dataset.review, 'true')
  assert.equal(fields['health-trust'].hidden, true)
  values['--guard-trustProtected'] = '13'
  render()
  assert.match(fields['health-listener'].textContent, /信任自动恢复已登记 13 个项目/)
  delete values['--guard-trustProtected']
  values['--guard-unmatched'] = '2'
  render()
  assert.match(fields['health-trust'].textContent, /2 个项目.*受信任的 Git 根目录/)
  assert.equal(fields['health-trust'].hidden, false)
  assert.equal(fields['health-listener'].textContent, '监听就绪 1 / 1')
  values['--guard-heartbeat'] = '1'
  render()
  assert.equal(fields['health-trust'].hidden, true)
  values['--guard-heartbeat'] = String(Date.now())
  values['--guard-total'] = '0'
  render()
  assert.match(fields['health-listener'].textContent, /等待受信任项目/)
  assert.equal(fields['health-trust'].hidden, false)
  values['--guard-discovery'] = '2'
  render()
  assert.match(fields['health-listener'].textContent, /信任配置/)
  assert.equal(fields['health-trust'].hidden, true)
})

test('server clears the previous count on a new thread and reports 429 retries', async t => {
  const dir = realpathSync.native(mkdtempSync(join(tmpdir(), 'server-429-')))
  t.after(() => rmSync(dir, { recursive: true, force: true }))
  const project = join(dir, 'proj')
  mkdirSync(join(project, '.git'), { recursive: true })
  mkdirSync(join(dir, 'page'))
  copyFileSync(new URL('server.js', import.meta.url), join(dir, 'server.js'))
  copyFileSync(new URL('snapshot.js', import.meta.url), join(dir, 'snapshot.js'))
  copyFileSync(new URL('package.json', import.meta.url), join(dir, 'package.json'))
  writeFileSync(join(dir, 'pirten-auto.py'), [
    'import json, sys, time',
    // Match use_utf8_stdio() when Windows redirects stdout to the listener pipe.
    'sys.stdout.reconfigure(encoding="utf-8", errors="replace")',
    'if "--discover" in sys.argv:',
    '    print(json.dumps({"status": 1, "projects": [[' + JSON.stringify(project) + ', 1]]}), flush=True)',
    '    sys.stdin.read()',
    '    sys.exit(0)',
    'print("已开始监听 Pirten 交接。", flush=True)',
    'print("PIRTEN_COUNT 100000 100 188332 0", flush=True)',
    'print("新会话 22222222-2222-4222-8222-222222222222", flush=True)',
    'print("PIRTEN_RESULT 14", flush=True)',
    'time.sleep(0.15)',
    'print("触发限流后正在重试续接，继续使用原 Codex CLI 会话。", flush=True)',
    'time.sleep(0.15)',
    'print("PIRTEN_RESULT 15", flush=True)',
    'sys.stdin.read()',
  ].join('\n'), 'utf8')
  const logs = []
  t.mock.method(console, 'log', (...args) => logs.push(args.join(' ')))
  t.mock.method(console, 'error', (...args) => logs.push(args.join(' ')))
  const { default: isolatedGuard } = await import(pathToFileURL(join(dir, 'server.js')).href)
  try {
    await isolatedGuard({}, { pirtenAutoEnabled: true, providers: ['pirten'] })
    await waitUntil(() => logs.some(l => l.includes('持续 429 限流未恢复')), 'expected 429 status logs', logs)
    const css = readFileSync(join(dir, 'page', 'listener.css'), 'utf8')
    assert.doesNotMatch(css, /--guard-(counted|recorded|inputTokens|outstanding|inputLimit|assistantTurns):/)
    assert.match(css, /--guard-result:15;/)
    assert.ok(logs.some(l => l.includes('触发 429 限流，正在退避自动重试')), logs.join('\n'))
    assert.ok(logs.some(l => l.includes('正在重试续接')), logs.join('\n'))
  } finally {
    await isolatedGuard({}, {})
  }
})

test('server publishes running status when watcher resumes tracking an active continuation after restart', async t => {
  const dir = realpathSync.native(mkdtempSync(join(tmpdir(), 'server-running-')))
  t.after(() => rmSync(dir, { recursive: true, force: true }))
  const project = join(dir, 'proj')
  mkdirSync(join(project, '.git'), { recursive: true })
  mkdirSync(join(dir, 'page'))
  copyFileSync(new URL('server.js', import.meta.url), join(dir, 'server.js'))
  copyFileSync(new URL('snapshot.js', import.meta.url), join(dir, 'snapshot.js'))
  copyFileSync(new URL('package.json', import.meta.url), join(dir, 'package.json'))
  writeFileSync(join(dir, 'pirten-auto.py'), [
    'import json, sys, time',
    'sys.stdout.reconfigure(encoding="utf-8", errors="replace")',
    'if "--discover" in sys.argv:',
    '    print(json.dumps({"status": 1, "projects": [[' + JSON.stringify(project) + ', 1]]}), flush=True)',
    '    sys.stdin.read()',
    '    sys.exit(0)',
    'print("已开始监听 Pirten 交接。", flush=True)',
    'print("PIRTEN_COUNT 100000 85 212500 0 400000 84", flush=True)',
    'print("检测到上次续接会话仍在运行，正在继续跟踪进度。", flush=True)',
    'time.sleep(0.2)',
    'print("已核对上次交接，续跑结束。", flush=True)',
    'sys.stdin.read()',
  ].join('\n'), 'utf8')
  const logs = []
  t.mock.method(console, 'log', (...args) => logs.push(args.join(' ')))
  t.mock.method(console, 'error', (...args) => logs.push(args.join(' ')))
  const { default: isolatedGuard } = await import(pathToFileURL(join(dir, 'server.js')).href)
  try {
    await isolatedGuard({}, { pirtenAutoEnabled: true, providers: ['pirten'] })
    await waitUntil(() => logs.some(l => l.includes('仍在运行')), 'expected active continuation status', logs)
    const runningCss = readFileSync(join(dir, 'page', 'listener.css'), 'utf8')
    assert.match(runningCss, /--guard-result:6;/)
    assert.match(runningCss, /--guard-inputLimit:250000;/)
    assert.match(runningCss, /--guard-assistantTurns:84;/)
    await waitUntil(() => logs.some(l => l.includes('续跑结束')), 'expected reconciled completion log', logs)
    const doneCss = readFileSync(join(dir, 'page', 'listener.css'), 'utf8')
    assert.match(doneCss, /--guard-result:1;/)
  } finally {
    await isolatedGuard({}, {})
  }
})
