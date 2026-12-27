import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, writeFile, appendFile, rename, unlink, rmdir } from 'node:fs/promises'
import { join, resolve } from 'node:path'
import { onRequest as probe } from './pirten-probe.hooks.mjs'
import { probeTarget, onRequest, onProvider } from './turn-guard.middleware.js'

test('probe counts attempts independently of visible turns and stops before the cap', async t => {
  const dir = await mkdtemp(resolve('test-logs-'))
  const log = join(dir, 'app.log'), old = join(dir, 'app.old.log')
  t.after(async () => {
    for (const file of [log, old]) await unlink(file).catch(() => {})
    await rmdir(dir)
  })
  const options = { providers: ['pirten', '2pirten'], callProviders: ['pirten', '2pirten'],
    pirtenProbeEnabled: true, pirtenProbeLogDirectory: dir, callFoldEnabled: false }
  const ctx = { protocol: 'responses', origin: 'local', model: '2pirten/test', provider: { id: '2pirten' }, options }
  const body = { prompt_cache_key: 'example', input: Array.from({ length: 22 }, (_, i) => [
    { role: 'user', content: 'question ' + i }, { role: 'assistant', content: 'answer ' + i }
  ]).flat() }
  const { sid } = probeTarget(body, ctx)
  const line = '[xingchi-turn-guard] call-guard: 2pirten (test) 0 turns (bucket cg2-0, sid ' + sid + ')\n'
  await writeFile(log, line.repeat(89) + line.replace('2pirten', 'pirten'))
  assert.equal(await probe(body, ctx), undefined)
  await rename(log, old)
  await writeFile(log, line.replace('0 turns', '22 -> 15 turns').replace(sid, sid + ', folded 1..7'))
  const early = await probe(body, ctx)
  assert.equal(early._pirtenProbe.calls, 90)
  const folded = onProvider(early, ctx)
  assert.equal(folded.input.filter(i => i.role === 'assistant').length, 15)
  assert.equal(folded.prompt_cache_key, onProvider(body, ctx).prompt_cache_key)
  assert.equal(folded._pirtenProbe, undefined)
  await appendFile(log, line.repeat(8))
  assert.match(onProvider(await probe(body, ctx), ctx).instructions, /接手/)
  await appendFile(log, line)
  let status
  const clean = onRequest(await probe(body, ctx), { ...ctx, reject: code => { status = code } })
  assert.equal(status, 409)
  assert.deepEqual(clean, body)
  assert.equal(await probe(body, { ...ctx, options: { ...options, pirtenProbeEnabled: false } }), undefined)
  assert.equal(await probe(body, { ...ctx, model: 'group/test' }), undefined)
  assert.equal(await probe(body, { ...ctx, path: '/v1/responses/compact' }), undefined)
})
