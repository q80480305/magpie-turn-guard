import { open } from "node:fs/promises"
import { isAbsolute, join } from "node:path"
import { probeTarget } from "./turn-guard.middleware.js"

const counts = new Map()
const cuts = new Map()
let fileId, offset = 0, pending = "", serial = Promise.resolve()
const linePattern = /\[xingchi-turn-guard\] call-guard: (2?pirten) .* turns \(bucket [^,]+, sid ([a-f0-9]{8}\.\.[a-f0-9]{6})[),]/i

async function readMore(handle, start, end) {
  if (start === end) return start
  const chunk = Buffer.alloc(65536)
  while (start < end) {
    const { bytesRead } = await handle.read(chunk, 0, Math.min(chunk.length, end - start), start)
    if (!bytesRead) throw new Error("Log truncated")
    const lines = (pending + chunk.toString("utf8", 0, bytesRead)).split("\n")
    pending = lines.pop().slice(-2048)
    for (const line of lines) {
      const match = linePattern.exec(line)
      if (!match) continue
      const key = (match[1] + "/" + match[2]).toLowerCase()
      counts.set(key, (counts.get(key) || 0) + 1)
    }
    start += bytesRead
  }
  return start
}

// Rebuild from the two retained files on rotation, truncation or directory change.
async function observedCalls(directory, key) {
  const active = await open(join(directory, "app.log"), "r")
  try {
    const info = await active.stat()
    const identity = [directory, info.ino, info.birthtimeMs].join("/")
    if (fileId !== identity || offset > info.size) {
      counts.clear()
      cuts.clear()
      offset = 0
      pending = ""
      const old = await open(join(directory, "app.old.log"), "r").catch(() => null)
      if (old) {
        try { await readMore(old, 0, (await old.stat()).size) } finally { await old.close() }
      }
      pending = ""
      fileId = identity
    }
    offset = await readMore(active, offset, info.size)
    return counts.get(key) || 0
  } catch (error) {
    fileId = undefined
    throw error
  } finally { await active.close() }
}

export async function onRequest(body, ctx) {
  const target = probeTarget(body, ctx)
  if (!target) return
  const directory = ctx.options.pirtenProbeLogDirectory
  if (typeof directory !== "string" || !isAbsolute(directory)) return
  const { id, sid, threshold, visible } = target
  const key = id + "/" + sid
  const task = serial.then(() => observedCalls(directory, key)).catch(() => undefined)
  serial = task
  const calls = await task
  if (calls === undefined || calls < threshold) return
  // Keep a stable archive prefix as new turns arrive, retaining at least 15.
  let cut = cuts.get(key) || 0
  if (!cut || visible - cut < 15) {
    cut = Math.max(0, visible - 15)
    cuts.set(key, cut)
  }
  if (!cut && calls < 98) return
  return { ...body, _pirtenProbe: { id, sid, calls, cut } }
}
