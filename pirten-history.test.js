import test from 'node:test'
import assert from 'node:assert/strict'
import { onProvider } from './turn-guard.middleware.js'
import { onRequest } from './pirten.hooks.mjs'

const options = {providers:['pirten','pirten-alt'],callProviders:['pirten','pirten-alt'],callRotateTurns:75,
  pirtenHistoryProviders:['pirten','pirten-alt'],pirtenHistoryModel:'test/summary',
  pirtenHistoryPort:3425,gatewayTimeoutMs:30000,
  callFoldEnabled:false,callRotateMinutes:0,logCompactions:false,pirtenQualityAssistEnabled:false}
const body = n => ({prompt_cache_key:'mock',input:Array.from({length:n},(_,i)=>[
  {role:'user',content:'q'+i},{role:'assistant',content:'a'+i}]).flat()})
const count = out => out.input.filter(i=>i.role==='assistant').length

test('rotation uses full history, summary uses fixed blocks, offline fallback stays bounded', async t=>{
  let calls=0
  t.mock.method(globalThis,'fetch',async()=>{
    calls++
    return Response.json({choices:[{message:{content:'synthetic summary for local test'}}]})
  })
  for (const id of options.providers) {
    const ctx={options,model:id+'/test',protocol:'responses',provider:{id},origin:'local'}
    const run=async n=>onProvider(await onRequest(body(n),ctx) || body(n),ctx)
    const before=await run(74), boundary=await run(90), after=await run(91)
    assert.notEqual(before.prompt_cache_key,boundary.prompt_cache_key)
    assert.equal(count(boundary),90)
    assert.equal(after.prompt_cache_key,boundary.prompt_cache_key)
    assert.equal(count(after),31)
    assert.match(after.input[1].content[0].text,/synthetic summary/)
    assert.equal(count(await run(92)),32)
    assert.equal(count(await run(150)),90)
    assert.equal(count(await run(151)),31)
    assert.notEqual((await run(150)).prompt_cache_key,after.prompt_cache_key)
    const local=onProvider(body(100),ctx)
    assert.equal(count(local),40)
    assert.equal(local.prompt_cache_key,after.prompt_cache_key)
    assert.equal(await onRequest(body(100),{...ctx,model:'test/summary'}),undefined)
  }
  assert.equal(calls,4)
})

test('opt-in, route, remote caller, image and timeout safeguards', async t=>{
  const ctx={options,model:'pirten/test',protocol:'responses',provider:{id:'pirten'},origin:'local'}
  let calls=0
  t.mock.method(globalThis,'fetch',async()=>{ calls++; throw new Error('offline') })
  const disabled={...ctx,options:{...options,pirtenHistoryProviders:[]}}
  assert.equal(count(onProvider(body(100),disabled)),100)
  assert.equal(await onRequest(body(100),disabled),undefined)
  assert.equal(await onRequest(body(100),{...ctx,origin:'remote'}),undefined)
  assert.equal(await onRequest(body(100),{...ctx,path:'/v1/responses/compact'}),undefined)
  const image=body(100)
  image.input[4].content=[{type:'input_image',image_url:'test'}]
  assert.equal(await onRequest(image,ctx),undefined)
  assert.equal(count(onProvider(image,ctx)),100)
  assert.equal(calls,0)
  assert.equal(await onRequest(body(100),{...ctx,session:'offline'}),undefined)
  assert.equal(calls,1)
  assert.equal(count(onProvider(body(100),ctx)),40)
})
