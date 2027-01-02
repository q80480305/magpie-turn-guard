import { logPirtenHandoffReminder, sessionMetrics } from './turn-guard.middleware.js'
import { publish } from './snapshot.js'

const counts = new Map()

export async function onRequest(body, ctx) {
  const metrics = sessionMetrics(body, ctx)
  if (!metrics || ctx.signal?.aborted) return
  const session = typeof ctx.session === 'string' ? ctx.session : ctx.session?.id || body.client_metadata?.session_id
  let calls = -1
  if (typeof session === 'string' && session.length && session.length <= 512) {
    const key = JSON.stringify([ctx.key?.id, ctx.agent, session])
    calls = (counts.get(key) || 0) + 1
    counts.delete(key)
    counts.set(key, calls)
    if (counts.size > 256) counts.delete(counts.keys().next().value)
    if (ctx.options?.logCompactions !== false) logPirtenHandoffReminder(metrics, calls)
  }
  publish('session', { ...metrics, calls, observed: Date.now() })
}
