import { readFile } from 'node:fs/promises'
import { createHash } from 'node:crypto'
import { historyPlanForRoute } from './turn-guard.middleware.js'

const cache = new Map()
const template = new URL('./pirten-summary.md', import.meta.url)

async function summarize(port, model, prompt, records, signal) {
  const response = await fetch('http://127.0.0.1:' + port + '/v1/chat/completions', {
    method: 'POST', redirect: 'error', signal,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ model, stream: false, max_tokens: 2600,
      messages: [{ role: 'system', content: prompt }, { role: 'user', content: records }] })
  })
  if (!response.ok) throw new Error('summary unavailable')
  const choice = (await response.json()).choices?.[0]
  const text = choice?.message?.content
  if (choice?.finish_reason === 'length' || typeof text !== 'string' || text.trim().length < 12) throw new Error('empty summary')
  return text.trim().slice(0, 12000)
}

export async function onRequest(body, ctx) {
  if (!['local', 'magpie-key'].includes(ctx.origin)) return
  if (ctx.protocol !== 'responses' || ctx.path?.includes('/compact') || body.previous_response_id) return
  const id = (ctx.model || body.model || '').split('/')[0]
  const { pirtenHistoryModel: model, pirtenHistoryPort: port, gatewayTimeoutMs } = ctx.options || {}
  if (typeof model !== 'string' || !model.trim() || !Number.isInteger(port) || port < 1 || port > 65535) return
  if (!Number.isInteger(gatewayTimeoutMs) || gatewayTimeoutMs < 2000) return
  const timeout = Math.min(30000, gatewayTimeoutMs) - 1000
  const plan = historyPlanForRoute(body, ctx.options, id)
  if (!plan) return
  try {
    const prompt = await readFile(template, 'utf8')
    const rows = plan.records.map(row => JSON.stringify(row))
    const budget = Math.max(100, Math.floor(110000 / Math.max(1, rows.length)))
    const records = rows.map(r => r.length > budget ? r.slice(0, Math.floor(budget * .65)) + ' … ' + r.slice(-Math.floor(budget * .35)) : r).join('\n').slice(0, 115000)
    if (!records.trim()) return
    const key = createHash('sha256').update(JSON.stringify([port, model, id, ctx.session, body.prompt_cache_key, plan.cut, prompt, records])).digest('hex')
    let entry = cache.get(key)
    if (!entry || entry.until < Date.now()) {
      const signal = AbortSignal.timeout(timeout)
      const pending = summarize(port, model, prompt, records, ctx.signal ? AbortSignal.any([ctx.signal, signal]) : signal)
      entry = { pending, until: Date.now() + 6 * 3600000 }
      cache.set(key, entry)
      if (cache.size > 96) cache.delete(cache.keys().next().value)
      pending.catch(() => { entry.until = Date.now() + 60000 })
    }
    return plan.apply(await entry.pending)
  } catch {
    // The provider middleware applies its local fallback if this hook fails.
    ctx.report?.('unavailable')
  }
}
