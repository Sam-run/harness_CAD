// Kimi 工具调用的请求与响应、本机任务通道（queue/results/models）、任务记录。
// 不访问网络、不启动 FreeCAD：网关用假 fetch，执行器用测试里的一小段代码代替。
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, mkdir, readdir, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { chat, KimiError } from '../../lib/kimi.js'
import { runScript, submitJob, readResult, fetchPreviews, listModelFiles, removeDocument, ScriptRunFailed } from '../../lib/codegen/node-job.js'
import { createJob, loadJob, startTurn, noteProgress, saveVersion, finishTurn, effectiveState, currentVersion, listJobs, mutateJob, JobError, RUNNING_STALE_MS } from '../../lib/codegen/store.js'

const ENV = { llm_url: 'https://kimi.test/v1', llm_model: 'kimi-test', llm_key: 'sk-test-not-a-real-key' }
const reply = (message, finish = 'stop') =>
  new Response(JSON.stringify({ choices: [{ message, finish_reason: finish }], usage: { prompt_tokens: 7, completion_tokens: 3 } }), { status: 200, headers: { 'content-type': 'application/json' } })
const fetchOf = (...answers) => {
  const calls = []
  const queue = [...answers]
  return { calls, fetchImpl: async (url, init) => { calls.push(JSON.parse(init.body)); return queue.shift() } }
}

// ---------------------------------------------------------------- Kimi 工具调用

const TOOL = { name: 'run_freecad', description: '运行代码', parameters: { type: 'object', properties: { code: { type: 'string' } }, required: ['code'] } }

test('传 tools 时请求体带 function 定义和 tool_choice；不传时和原来一样', async () => {
  const { calls, fetchImpl } = fetchOf(reply({ role: 'assistant', content: 'ok' }), reply({ role: 'assistant', content: 'ok' }))
  await chat([{ role: 'user', content: 'x' }], { env: ENV, fetchImpl, tools: [TOOL] })
  await chat([{ role: 'user', content: 'x' }], { env: ENV, fetchImpl })
  assert.deepEqual(calls[0].tools, [{ type: 'function', function: { name: 'run_freecad', description: '运行代码', parameters: TOOL.parameters } }])
  assert.equal(calls[0].tool_choice, 'auto')
  assert.equal('tools' in calls[1], false)
  assert.equal('tool_choice' in calls[1], false)
  assert.deepEqual(calls[0].thinking, { type: 'disabled' })
})

test('响应里的 tool_calls：解析出 id、名字和原始参数，message 原样可追加进下一次请求；文字可以为空', async () => {
  const toolCalls = [{ id: 'call_9', type: 'function', function: { name: 'run_freecad', arguments: '{"code":"x = 1"}' } }]
  const { fetchImpl } = fetchOf(reply({ role: 'assistant', content: null, tool_calls: toolCalls }, 'tool_calls'))
  const r = await chat([{ role: 'user', content: 'x' }], { env: ENV, fetchImpl, tools: [TOOL] })
  assert.equal(r.text, '')
  assert.deepEqual(r.toolCalls, [{ id: 'call_9', name: 'run_freecad', arguments: '{"code":"x = 1"}' }])
  assert.deepEqual(r.message, { role: 'assistant', content: '', tool_calls: toolCalls })
  assert.deepEqual(r.usage, { input_tokens: 7, output_tokens: 3 })
})

test('网关没给 tool_call 的 id 时补一个；既没文字也没调用才算没有返回内容', async () => {
  const { fetchImpl } = fetchOf(reply({ role: 'assistant', content: '', tool_calls: [{ type: 'function', function: { name: 'run_freecad', arguments: '{}' } }] }))
  const r = await chat([{ role: 'user', content: 'x' }], { env: ENV, fetchImpl, tools: [TOOL] })
  assert.equal(r.toolCalls[0].id, 'call-0')
  const empty = fetchOf(reply({ role: 'assistant', content: '' }))
  await assert.rejects(chat([{ role: 'user', content: 'x' }], { env: ENV, fetchImpl: empty.fetchImpl }), (e) => e instanceof KimiError && /没有返回内容/.test(e.message))
  const cut = fetchOf(reply({ role: 'assistant', content: '' }, 'length'))
  await assert.rejects(chat([{ role: 'user', content: 'x' }], { env: ENV, fetchImpl: cut.fetchImpl }), (e) => e.truncated === true)
})

// ---------------------------------------------------------------- 本机任务通道

async function tmpDir() {
  return mkdtemp(join(tmpdir(), 'aicad-codegen-'))
}

// 假执行器：每隔一会儿看一眼 queue，领到任务就按 produce 写结果和产物
function fakeExecutor(fcDir, produce) {
  let stopped = false
  const loop = (async () => {
    while (!stopped) {
      let names = []
      try { names = (await readdir(join(fcDir, 'jobs', 'queue'))).filter((n) => /^fc-[0-9a-f]{12}\.json$/.test(n)) } catch { /* 还没有 queue */ }
      for (const name of names) {
        const job = JSON.parse(await readFile(join(fcDir, 'jobs', 'queue', name), 'utf8'))
        await rm(join(fcDir, 'jobs', 'queue', name))
        const record = await produce(job)
        await mkdir(join(fcDir, 'jobs', 'results'), { recursive: true })
        await writeFile(join(fcDir, 'jobs', 'results', name), JSON.stringify({ job_id: job.job_id, tool: job.tool, ...record }))
      }
      await new Promise((r) => setTimeout(r, 5))
    }
  })()
  return async () => { stopped = true; await loop }
}

test('submitJob：队列文件格式与 MCP 的 JobStore 一致，提交时间严格递增', async () => {
  const fcDir = await tmpDir()
  try {
    const a = await submitJob(fcDir, 'cad_run_script', { code: 'x', document: 'd1', views: ['front'] })
    const b = await submitJob(fcDir, 'cad_run_script', { code: 'y', document: 'd2' })
    const ra = JSON.parse(await readFile(join(fcDir, 'jobs', 'queue', `${a}.json`), 'utf8'))
    const rb = JSON.parse(await readFile(join(fcDir, 'jobs', 'queue', `${b}.json`), 'utf8'))
    assert.deepEqual(Object.keys(ra).sort(), ['arguments', 'job_id', 'state', 'submitted_at', 'tool'])
    assert.match(a, /^fc-[0-9a-f]{12}$/)
    assert.equal(ra.state, 'QUEUED')
    assert.deepEqual(ra.arguments, { code: 'x', document: 'd1', views: ['front'] })
    assert.ok(rb.submitted_at > ra.submitted_at)
    // 临时文件不能留在队列里，否则执行器可能领到写了一半的文件
    assert.deepEqual((await readdir(join(fcDir, 'jobs', 'queue'))).filter((n) => !/^fc-[0-9a-f]{12}\.json$/.test(n)), [])
  } finally {
    await rm(fcDir, { recursive: true, force: true })
  }
})

test('runScript：提交、轮询到 COMPLETED，返回脚本结果', async () => {
  const fcDir = await tmpDir()
  const stop = fakeExecutor(fcDir, async (job) => ({ state: 'COMPLETED', result: { ok: true, parts: {}, echo: job.arguments.document } }))
  try {
    const result = await runScript(fcDir, { code: 'x', document: 'doc-1' }, { pollMs: 5 })
    assert.deepEqual(result, { ok: true, parts: {}, echo: 'doc-1' })
  } finally {
    await stop()
    await rm(fcDir, { recursive: true, force: true })
  }
})

test('runScript：模型代码报错（ok 为 false）原样返回；任务 FAILED、CANCELLED、结果不可识别抛 ScriptRunFailed', async () => {
  const fcDir = await tmpDir()
  const modes = ['codeError', 'failed', 'cancelled', 'garbage']
  let n = 0
  const stop = fakeExecutor(fcDir, async () => {
    const mode = modes[n++]
    if (mode === 'codeError') return { state: 'COMPLETED', result: { ok: false, error: { type: 'NameError', message: 'x' } } }
    if (mode === 'failed') return { state: 'FAILED', error: '无法启动 FreeCAD' }
    if (mode === 'cancelled') return { state: 'CANCELLED', error: '被取消' }
    return { state: 'COMPLETED', result: null }
  })
  try {
    assert.deepEqual((await runScript(fcDir, { code: 'x', document: 'd' }, { pollMs: 5 })).error.type, 'NameError')
    await assert.rejects(runScript(fcDir, { code: 'x', document: 'd' }, { pollMs: 5 }), /建模节点执行失败：无法启动 FreeCAD/)
    await assert.rejects(runScript(fcDir, { code: 'x', document: 'd' }, { pollMs: 5 }), /建模任务被取消/)
    await assert.rejects(runScript(fcDir, { code: 'x', document: 'd' }, { pollMs: 5 }), /无法识别的结果/)
  } finally {
    await stop()
    await rm(fcDir, { recursive: true, force: true })
  }
})

test('runScript：文档名不合格不提交；等待超时；取消；任务久未领取时核对执行器，没在运行就直接报告', async () => {
  const fcDir = await tmpDir()
  try {
    await assert.rejects(runScript(fcDir, { code: 'x', document: '../evil' }), ScriptRunFailed)
    await assert.rejects(readdir(join(fcDir, 'jobs', 'queue')), { code: 'ENOENT' }, '文档名不合格时不应创建任务')

    await assert.rejects(runScript(fcDir, { code: 'x', document: 'd' }, { pollMs: 5, maxWaitMs: 40 }), /等待建模节点超时/)

    const controller = new AbortController()
    setTimeout(() => controller.abort(), 30)
    await assert.rejects(runScript(fcDir, { code: 'x', document: 'd' }, { pollMs: 5, signal: controller.signal }), /已取消/)

    let checked = 0
    await assert.rejects(
      runScript(fcDir, { code: 'x', document: 'd' }, { pollMs: 5, checkAfterMs: 20, checkExecutor: async () => { checked += 1; return { ok: false, message: 'FreeCAD 执行器没有运行' } } }),
      /FreeCAD 执行器没有运行/,
    )
    assert.equal(checked, 1)
  } finally {
    await rm(fcDir, { recursive: true, force: true })
  }
})

test('readResult：任务 ID 格式不对抛错；还没写出来或写到一半返回 null', async () => {
  const fcDir = await tmpDir()
  try {
    await assert.rejects(readResult(fcDir, '../x'), ScriptRunFailed)
    assert.equal(await readResult(fcDir, 'fc-000000000000'), null)
    await mkdir(join(fcDir, 'jobs', 'results'), { recursive: true })
    await writeFile(join(fcDir, 'jobs', 'results', 'fc-000000000001.json'), '{"state": "COMP')
    assert.equal(await readResult(fcDir, 'fc-000000000001'), null)
  } finally {
    await rm(fcDir, { recursive: true, force: true })
  }
})

const PNG = Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), Buffer.from('body')])

test('fetchPreviews 和 listModelFiles：只读固定文件名；不是 PNG、导出失败、不存在的跳过', async () => {
  const fcDir = await tmpDir()
  try {
    const dir = join(fcDir, 'models', 'doc-1')
    await mkdir(dir, { recursive: true })
    await writeFile(join(dir, 'preview_front.png'), PNG)
    await writeFile(join(dir, 'preview_iso.png'), 'not a png')
    await writeFile(join(dir, 'model.step'), 'STEP DATA')
    await writeFile(join(dir, 'model.stl'), 'STL DATA')
    await writeFile(join(dir, 'model.glb'), '')
    await writeFile(join(dir, 'model.dxf'), 'DXF DATA')
    const previews = await fetchPreviews(fcDir, 'doc-1')
    assert.deepEqual(Object.keys(previews), ['front'])
    const result = { exports: { STEP: { ok: true }, STL: { ok: false }, GLB: { ok: true }, FCStd: { ok: true } } }
    assert.deepEqual(await listModelFiles(fcDir, 'doc-1', result), { STEP: { name: 'model.step', bytes: 9 } })
    // DXF 同样要导出成功才读；立式模型没有这一项
    assert.deepEqual(await listModelFiles(fcDir, 'doc-1', { exports: { DXF: { ok: true } } }), { DXF: { name: 'model.dxf', bytes: 8 } })
    assert.deepEqual(await listModelFiles(fcDir, 'doc-1', { exports: { DXF: { ok: false } } }), {})
    await assert.rejects(fetchPreviews(fcDir, '../x'), ScriptRunFailed)
    await removeDocument(fcDir, 'doc-1')
    await assert.rejects(readdir(dir), { code: 'ENOENT' })
    await removeDocument(fcDir, '../..') // 名字不合格：什么都不删
    assert.ok((await readdir(fcDir)).includes('models'))
  } finally {
    await rm(fcDir, { recursive: true, force: true })
  }
})

// ---------------------------------------------------------------- 任务记录

test('任务记录：创建、开始一轮、记录进度和过程、写版本、结束这一轮', async () => {
  const dataDir = await tmpDir()
  try {
    const job = await createJob(dataDir, { sessionId: 's1', request: '做一个盒子', imageIds: ['sha256:a'] })
    assert.match(job.job_id, /^job-[0-9a-f]{12}$/)
    assert.equal(currentVersion(await loadJob(dataDir, job.job_id)), null)

    const { turn } = await startTurn(dataDir, job.job_id, { request: '做一个盒子', imageIds: ['sha256:a'] })
    assert.equal(turn, 1)
    assert.equal((await loadJob(dataDir, job.job_id)).state, 'RUNNING')
    await assert.rejects(startTurn(dataDir, job.job_id, { request: '再改' }), /正在建模中/)

    await noteProgress(dataDir, job.job_id, 1, { progress: { stage: 'running', run: 1 }, item: { kind: 'run', call_id: 'c1', n: 1, state: 'running' } })
    await noteProgress(dataDir, job.job_id, 1, { updateItem: { call_id: 'c1', patch: { state: 'ok', elapsed_s: 3 } } })
    const parts = { Body: { min: [0, 0, 0], max: [1, 1, 1], volume_mm3: 1 } }
    const first = await saveVersion(dataDir, job.job_id, 1, { code: 'a', parts, changes: { first: true }, document: 'doc-1', files: {}, previews: {} })
    assert.equal(first.version, 1)
    assert.equal(first.previous, null)
    // 同一轮后来的成功运行替换同一个版本，并带回被替换的那一版（调用方据此清理旧产物）
    const second = await saveVersion(dataDir, job.job_id, 1, { code: 'b', parts, changes: { first: true }, document: 'doc-2', files: {}, previews: {}, replace: 1 })
    assert.equal(second.version, 1)
    assert.equal(second.previous.document, 'doc-1')
    await finishTurn(dataDir, job.job_id, 1, { reply: '建好了', runs: 2, error: null, usage: { requests: 3 } })

    const done = await loadJob(dataDir, job.job_id)
    assert.equal(done.state, 'DONE')
    assert.equal(done.progress, null)
    assert.equal(done.versions.length, 1)
    assert.equal(currentVersion(done).code, 'b')
    assert.deepEqual(done.turns[0].versions, [1])
    assert.equal(done.turns[0].reply, '建好了')
    assert.equal(done.turns[0].process[0].state, 'ok')

    // 追问：新的一轮新建版本 2
    const next = await startTurn(dataDir, job.job_id, { request: '再长一点' })
    assert.equal(next.turn, 2)
    const v2 = await saveVersion(dataDir, job.job_id, 2, { code: 'c', parts, changes: {}, document: 'doc-3', files: {}, previews: {} })
    assert.equal(v2.version, 2)
    assert.deepEqual((await listJobs(dataDir)).map((j) => [j.job_id, j.state, j.versions]), [[job.job_id, 'RUNNING', 2]])
  } finally {
    await rm(dataDir, { recursive: true, force: true })
  }
})

test('任务记录：这一轮出错时状态是 FAILED，已有版本保留，可以继续追问；任务 ID 不合格抛错', async () => {
  const dataDir = await tmpDir()
  try {
    const job = await createJob(dataDir, { request: 'x' })
    await startTurn(dataDir, job.job_id, { request: 'x' })
    await noteProgress(dataDir, job.job_id, 1, { item: { kind: 'run', call_id: 'c1', state: 'running' } })
    await finishTurn(dataDir, job.job_id, 1, { reply: '', runs: 1, error: '建模节点执行失败：超时' })
    const failed = await loadJob(dataDir, job.job_id)
    assert.equal(failed.state, 'FAILED')
    assert.equal(failed.error, '建模节点执行失败：超时')
    assert.equal(failed.turns[0].process[0].state, 'fail', '没有结果的运行不能一直转圈')
    assert.equal((await startTurn(dataDir, job.job_id, { request: '重试' })).turn, 2)
    await assert.rejects(loadJob(dataDir, '../x'), JobError)
    await assert.rejects(loadJob(dataDir, 'job-000000000000'), /没有找到任务/)
  } finally {
    await rm(dataDir, { recursive: true, force: true })
  }
})

test('进程中途退出留下的 RUNNING：超过时限就当作失败，允许重新开始一轮', async () => {
  const dataDir = await tmpDir()
  try {
    const job = await createJob(dataDir, { request: 'x' })
    await startTurn(dataDir, job.job_id, { request: 'x' })
    const running = await loadJob(dataDir, job.job_id)
    assert.equal(effectiveState(running), 'RUNNING')
    assert.equal(effectiveState(running, Date.parse(running.updated_at) + RUNNING_STALE_MS + 1), 'FAILED')
    await mutateJob(dataDir, job.job_id, (j) => { j.updated_at = new Date(Date.now() - RUNNING_STALE_MS - 1000).toISOString() })
    // mutateJob 会刷新 updated_at，所以直接改文件来模拟“很久没更新”
    const path = join(dataDir, 'jobs', job.job_id, 'job.json')
    const stale = JSON.parse(await readFile(path, 'utf8'))
    stale.updated_at = new Date(Date.now() - RUNNING_STALE_MS - 1000).toISOString()
    await writeFile(path, JSON.stringify(stale))
    assert.equal((await listJobs(dataDir))[0].state, 'FAILED')
    assert.equal((await startTurn(dataDir, job.job_id, { request: '继续' })).turn, 2)
  } finally {
    await rm(dataDir, { recursive: true, force: true })
  }
})
