// 一轮建模对话的完整流程（lib/codegen/service.js）和结果页清单（manifest.js）。
// 不访问网络、不启动 FreeCAD：Kimi 用脚本化的假 chat，执行器用测试里的一小段代码代替，图片附件用临时文件。
import test from 'node:test'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { mkdtemp, mkdir, readdir, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { buildModel, documentName, recoverInterrupted, INTERRUPTED_MESSAGE } from '../../lib/codegen/service.js'
import { loadJob, listJobs, startTurn, createJob, effectiveState } from '../../lib/codegen/store.js'
import { buildManifest, resultFile, existingResultFile, RESULT_VERSION } from '../../lib/codegen/manifest.js'
import { TOOL_NAME } from '../../lib/codegen/loop.js'

const PNG = Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), Buffer.from('preview-bytes')])
const IMAGE = Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), Buffer.from('user-image')])
const IMAGE_ID = `sha256:${createHash('sha256').update(IMAGE).digest('hex')}`
const ROOT = '/nonexistent-bundle'

const part = (lo, hi, volume, extra = {}) => ({ min: lo, max: hi, size: hi.map((h, i) => h - lo[i]), volume_mm3: volume, solids: 1, ...extra })

async function workspace() {
  const dir = await mkdtemp(join(tmpdir(), 'aicad-service-'))
  const dataDir = join(dir, 'data')
  const fcDir = join(dir, 'freecad')
  await mkdir(join(dir, 'att'), { recursive: true })
  await writeFile(join(dir, 'att', 'image.png'), IMAGE)
  const attachments = { imageHostPath: ({ attachmentId }) => (attachmentId === IMAGE_ID ? join(dir, 'att', 'image.png') : join(dir, 'att', 'missing.png')) }
  return { dir, dataDir, fcDir, attachments, cleanup: () => rm(dir, { recursive: true, force: true }) }
}

// 假执行器：领到 cad_run_script 任务就按 produce(job) 写结果；ok 的结果同时写出 models/<document>/ 下的产物
function fakeExecutor(fcDir, produce) {
  let stopped = false
  const seen = []
  const loop = (async () => {
    while (!stopped) {
      let names = []
      try { names = (await readdir(join(fcDir, 'jobs', 'queue'))).filter((n) => /^fc-[0-9a-f]{12}\.json$/.test(n)) } catch { /* 还没有 queue */ }
      for (const name of names) {
        const job = JSON.parse(await readFile(join(fcDir, 'jobs', 'queue', name), 'utf8'))
        await rm(join(fcDir, 'jobs', 'queue', name))
        seen.push(job.arguments)
        const record = await produce(job)
        if (record.state === 'COMPLETED' && record.result?.ok) {
          const dir = join(fcDir, 'models', job.arguments.document)
          await mkdir(dir, { recursive: true })
          await writeFile(join(dir, 'model.step'), 'STEP DATA')
          await writeFile(join(dir, 'model.stl'), 'STL DATA')
          await writeFile(join(dir, 'model.glb'), 'GLB DATA')
          await writeFile(join(dir, 'model.FCStd'), 'FCSTD DATA')
          await writeFile(join(dir, 'model.dxf'), 'DXF DATA')
          await writeFile(join(dir, 'preview_front.png'), PNG)
          await writeFile(join(dir, 'preview_iso.png'), PNG)
        }
        await mkdir(join(fcDir, 'jobs', 'results'), { recursive: true })
        await writeFile(join(fcDir, 'jobs', 'results', name), JSON.stringify({ job_id: job.job_id, tool: job.tool, ...record }))
      }
      await new Promise((r) => setTimeout(r, 5))
    }
  })()
  const stop = async () => { stopped = true; await loop }
  return { seen, stop }
}

const okResult = (parts) => ({
  state: 'COMPLETED',
  result: {
    ok: true, parts, stdout: '', elapsed_s: 3,
    overall: { min: [0, 0, 0], max: [20, 10, 10], size: [20, 10, 10] },
    connectivity: { groups: [Object.keys(parts)], isolated: [] },
    exports: { FCStd: { ok: true, bytes: 10, objects: 1 }, STEP: { ok: true, bytes: 9, solids: 1 }, STL: { ok: true, bytes: 8, facets: 12, closed: true }, GLB: { ok: true, bytes: 8, parts: 1 }, DXF: { ok: true, bytes: 8, entities: 4, layers: 1 } },
    preview_error: null,
  },
})
const codeError = (message) => ({ state: 'COMPLETED', result: { ok: false, error: { type: 'NameError', message }, stdout: '' } })

/** 假 Kimi：script 的每一项是一次回答。字符串是文字回复，{ run: code } 是调用 run_freecad */
function scriptedChat(script) {
  const seen = []
  let i = 0
  const chat = async (messages, options) => {
    seen.push({ messages: structuredClone(messages), options })
    const item = script[Math.min(i, script.length - 1)]
    i += 1
    const spec = typeof item === 'string' ? { text: item } : item
    if (spec.fail) throw spec.fail
    const calls = spec.run !== undefined ? [{ id: `call${i}`, name: TOOL_NAME, arguments: JSON.stringify({ code: spec.run }) }] : []
    const text = spec.text ?? ''
    return {
      text, toolCalls: calls, finishReason: calls.length ? 'tool_calls' : 'stop', usage: { input_tokens: 10, output_tokens: 5 },
      message: { role: 'assistant', content: text, ...(calls.length ? { tool_calls: calls.map((c) => ({ id: c.id, type: 'function', function: { name: c.name, arguments: c.arguments } })) } : {}) },
    }
  }
  return { chat, seen }
}

const BODY = { Body: part([0, 0, 0], [20, 10, 10], 2000) }
const ensureOk = async () => ({ ok: true, started: false })
const checkOk = async () => ({ ok: true })

function args(ws, extra) {
  return { dataDir: ws.dataDir, fcDir: ws.fcDir, root: ROOT, attachments: ws.attachments, sessionId: 's1', ensure: ensureOk, check: checkOk, pollMs: 5, ...extra }
}

test('第一轮：看图写代码、运行成功、保存版本；清单里有零件、导出文件、预览图，路径都在 models/ 下', async () => {
  const ws = await workspace()
  const ex = fakeExecutor(ws.fcDir, async () => okResult(BODY))
  try {
    const { chat, seen } = scriptedChat([{ run: 'box()' }, '做好了，尺寸是估的。'])
    const r = await buildModel(args(ws, { request: '做一个小盒子', imageIds: [IMAGE_ID], chat }))
    assert.equal(r.ok, true)
    assert.equal(r.state, 'DONE')
    assert.equal(r.reply, '做好了，尺寸是估的。')
    assert.deepEqual(r.versions, [1])
    assert.equal(r.version, 1)
    assert.equal(r.runs, 1)
    assert.deepEqual(r.files.map((f) => f.format).sort(), ['DXF', 'FCStd', 'GLB', 'STEP', 'STL'])

    // 第一次请求带着用户的话和原图
    const first = seen[0].messages
    assert.equal(first[0].role, 'system')
    assert.doesNotMatch(first[0].content, /## 当前版本代码（v/)
    assert.equal(first.at(-1).role, 'user')
    assert.equal(first.at(-1).content[0].text, '做一个小盒子')
    assert.equal(first.at(-1).content[1].type, 'image_url')
    // 运行后，预览图以 user 消息的形式跟在工具返回之后
    assert.ok(seen[1].messages.some((m) => m.role === 'user' && JSON.stringify(m.content).includes('预览图')))

    const job = await loadJob(ws.dataDir, r.job_id)
    assert.equal(job.turns[0].reply, '做好了，尺寸是估的。')
    assert.equal(job.versions[0].document, documentName(r.job_id, 1, 1))
    assert.equal(job.versions[0].code, 'box()')
    assert.equal(ex.seen[0].document, `${r.job_id}-t1-1`)

    const file = await existingResultFile(ws.dataDir, r.job_id)
    assert.equal(file, resultFile(ws.dataDir, r.job_id))
    const manifest = JSON.parse(await readFile(file, 'utf8'))
    assert.equal(manifest.schema, RESULT_VERSION)
    assert.equal(manifest.state, 'DONE')
    assert.equal(manifest.version, 1)
    assert.deepEqual(manifest.parts, [{ name: 'Body', size: [20, 10, 10], volume_mm3: 2000, solids: 1 }])
    assert.deepEqual(manifest.check.bbox_mm, { x: 20, y: 10, z: 10 })
    const base = join(ws.fcDir, 'models', documentName(r.job_id, 1, 1))
    assert.deepEqual(manifest.exports.files.map((f) => f.path).sort(), ['model.FCStd', 'model.dxf', 'model.glb', 'model.step', 'model.stl'].map((n) => join(base, n)).sort())
    assert.deepEqual(manifest.exports.files.find((f) => f.format === 'GLB').parts, [{ name: 'Body', solids: 1 }])
    assert.equal(manifest.exports.files.find((f) => f.format === 'STL').closed, true)
    assert.equal(manifest.exports.files.find((f) => f.format === 'DXF').name, 'model.dxf')
    assert.deepEqual(manifest.previews.files, [{ view: 'front', path: join(base, 'preview_front.png') }, { view: 'iso', path: join(base, 'preview_iso.png') }])
    assert.equal(manifest.process[0].state, 'ok')
    assert.equal(JSON.stringify(manifest).includes('box()'), false, '清单里不带建模代码')
  } finally {
    await ex.stop()
    await ws.cleanup()
  }
})

test('同一轮两次成功运行只留最后一次作为一个版本，前一次的目录被删掉', async () => {
  const ws = await workspace()
  const ex = fakeExecutor(ws.fcDir, async () => okResult(BODY))
  try {
    const { chat } = scriptedChat([{ run: 'v1' }, { run: 'v2' }, '好了'])
    const r = await buildModel(args(ws, { request: '做盒子', chat }))
    assert.deepEqual(r.versions, [1])
    const job = await loadJob(ws.dataDir, r.job_id)
    assert.equal(job.versions.length, 1)
    assert.equal(job.versions[0].code, 'v2')
    assert.equal(job.versions[0].document, documentName(r.job_id, 1, 2))
    assert.deepEqual((await readdir(join(ws.fcDir, 'models'))).sort(), [documentName(r.job_id, 1, 2)])
  } finally {
    await ex.stop()
    await ws.cleanup()
  }
})

test('代码报错的运行：错误交还给模型，没有产物目录，改对后保存版本', async () => {
  const ws = await workspace()
  let n = 0
  const ex = fakeExecutor(ws.fcDir, async () => (n++ === 0 ? codeError("name 'foo' is not defined") : okResult(BODY)))
  try {
    const { chat, seen } = scriptedChat([{ run: 'foo()' }, { run: 'box()' }, '好了'])
    const r = await buildModel(args(ws, { request: '做盒子', chat }))
    assert.equal(r.ok, true)
    assert.equal(r.runs, 2)
    const toolMessage = seen[1].messages.findLast((m) => m.role === 'tool')
    assert.match(toolMessage.content, /name 'foo' is not defined/)
    assert.deepEqual((await readdir(join(ws.fcDir, 'models'))).sort(), [documentName(r.job_id, 1, 2)])
    const manifest = JSON.parse(await readFile(resultFile(ws.dataDir, r.job_id), 'utf8'))
    assert.deepEqual(manifest.process.map((p) => p.state), ['fail', 'ok'])
  } finally {
    await ex.stop()
    await ws.cleanup()
  }
})

test('追问：系统提示带当前版本代码，历史里有上一轮的用户原话、原图和模型说过的话；版本号递增，变化写进清单', async () => {
  const ws = await workspace()
  let n = 0
  const ex = fakeExecutor(ws.fcDir, async () => okResult(n++ === 0 ? BODY : { Body: part([0, 0, 0], [30, 10, 10], 3000) }))
  try {
    const first = await buildModel(args(ws, { request: '做盒子', imageIds: [IMAGE_ID], chat: scriptedChat([{ text: '先说明一下。', run: 'box(20)' }, '第一版好了。']).chat }))
    const { chat, seen } = scriptedChat([{ run: 'box(30)' }, '加长了。'])
    const second = await buildModel(args(ws, { jobId: first.job_id, request: '再长一点', chat }))
    assert.equal(second.ok, true)
    assert.equal(second.job_id, first.job_id)
    assert.equal(second.turn, 2)
    assert.equal(second.version, 2)

    const messages = seen[0].messages
    assert.match(messages[0].content, /## 当前版本代码（v1）/)
    assert.match(messages[0].content, /box\(20\)/)
    assert.equal(messages[1].role, 'user')
    assert.equal(messages[1].content[0].text, '做盒子')
    assert.equal(messages[1].content[1].type, 'image_url')
    assert.deepEqual(messages[2], { role: 'assistant', content: '先说明一下。\n\n第一版好了。' })
    assert.equal(messages[3].content, '再长一点')
    // 工具调用、工具返回和预览图不进历史
    assert.equal(messages.some((m) => m.role === 'tool' || m.tool_calls), false)

    const job = await loadJob(ws.dataDir, first.job_id)
    assert.equal(job.versions.length, 2)
    assert.equal(job.state, 'DONE')
    const manifest = JSON.parse(await readFile(resultFile(ws.dataDir, first.job_id), 'utf8'))
    assert.equal(manifest.version, 2)
    assert.match(manifest.changes.text, /Body/)
    assert.equal(manifest.changes.count, 1)
    assert.deepEqual(manifest.versions.map((v) => v.version), [1, 2])
    assert.equal(manifest.request, '再长一点')
    // 两个版本各有目录，旧版本的产物还在
    assert.equal((await readdir(join(ws.fcDir, 'models'))).length, 2)
  } finally {
    await ex.stop()
    await ws.cleanup()
  }
})

test('出错的上一轮不进追问的历史；上一轮留下的版本仍是当前版本', async () => {
  const ws = await workspace()
  const ex = fakeExecutor(ws.fcDir, async () => okResult(BODY))
  try {
    const first = await buildModel(args(ws, { request: '做盒子', chat: scriptedChat([{ run: 'box()' }, '好了']).chat }))
    const failing = await buildModel(args(ws, { jobId: first.job_id, request: '乱改', chat: scriptedChat([{ fail: Object.assign(new Error('网关挂了'), { name: 'KimiError' }) }]).chat }))
    assert.equal(failing.ok, false)
    assert.equal(failing.state, 'FAILED')
    assert.equal(failing.version, 1)
    const { chat, seen } = scriptedChat(['好的'])
    await buildModel(args(ws, { jobId: first.job_id, request: '继续', chat }))
    const users = seen[0].messages.filter((m) => m.role === 'user').map((m) => (typeof m.content === 'string' ? m.content : m.content[0].text))
    assert.deepEqual(users, ['做盒子', '继续'])
  } finally {
    await ex.stop()
    await ws.cleanup()
  }
})

test('节点任务失败：这一轮 FAILED，错误说明可直接展示，清单里带错误；已有版本不受影响', async () => {
  const ws = await workspace()
  let n = 0
  const ex = fakeExecutor(ws.fcDir, async () => (n++ === 0 ? okResult(BODY) : { state: 'FAILED', error: '无法启动 FreeCAD' }))
  try {
    const first = await buildModel(args(ws, { request: '做盒子', chat: scriptedChat([{ run: 'box()' }, '好了']).chat }))
    const second = await buildModel(args(ws, { jobId: first.job_id, request: '改一下', chat: scriptedChat([{ run: 'box(2)' }]).chat }))
    assert.equal(second.ok, false)
    assert.match(second.error, /建模节点执行失败：无法启动 FreeCAD/)
    assert.equal(second.state, 'FAILED')
    assert.equal(second.version, 1)
    const manifest = JSON.parse(await readFile(resultFile(ws.dataDir, first.job_id), 'utf8'))
    assert.equal(manifest.state, 'FAILED')
    assert.match(manifest.error, /无法启动 FreeCAD/)
    assert.equal(manifest.version, 1)
    assert.equal(manifest.exports.files.length, 5, '失败之后上一个版本的文件仍在清单里')
  } finally {
    await ex.stop()
    await ws.cleanup()
  }
})

test('执行器起不来：不建任务，把原因告诉调用方', async () => {
  const ws = await workspace()
  try {
    const r = await buildModel(args(ws, { request: '做盒子', ensure: async () => ({ ok: false, message: '找不到 FreeCAD' }), chat: scriptedChat(['x']).chat }))
    assert.equal(r.ok, false)
    assert.equal(r.error, '找不到 FreeCAD')
    assert.deepEqual(await listJobs(ws.dataDir), [])
  } finally {
    await ws.cleanup()
  }
})

test('参数问题：没有需求、图片读不到、任务不存在、任务正在建模中，都不调用 Kimi', async () => {
  const ws = await workspace()
  const { chat, seen } = scriptedChat(['x'])
  try {
    assert.match((await buildModel(args(ws, { request: '  ', chat }))).error, /request 不能为空/)
    assert.match((await buildModel(args(ws, { request: '做盒子', imageIds: [`sha256:${'0'.repeat(64)}`], chat }))).error, /没有找到附件/)
    assert.match((await buildModel(args(ws, { jobId: 'job-000000000000', request: '改', chat }))).error, /没有找到任务/)
    const job = await createJob(ws.dataDir, { request: '做盒子' })
    await startTurn(ws.dataDir, job.job_id, { request: '做盒子' })
    const busy = await buildModel(args(ws, { jobId: job.job_id, request: '再改', chat }))
    assert.equal(busy.ok, false)
    assert.match(busy.error, /正在建模中/)
    assert.equal(seen.length, 0)
  } finally {
    await ws.cleanup()
  }
})

test('取消：不再往下运行，这一轮记为已取消，已保存的版本不受影响', async () => {
  const ws = await workspace()
  const ex = fakeExecutor(ws.fcDir, async () => okResult(BODY))
  try {
    const controller = new AbortController()
    const chat = async () => {
      controller.abort()
      return { text: '', toolCalls: [{ id: 'c1', name: TOOL_NAME, arguments: JSON.stringify({ code: 'box()' }) }], finishReason: 'tool_calls', usage: {}, message: { role: 'assistant', content: '', tool_calls: [] } }
    }
    const r = await buildModel(args(ws, { request: '做盒子', chat, signal: controller.signal }))
    assert.equal(r.ok, false)
    assert.equal(r.cancelled, true)
    assert.equal(r.error, '已取消')
    const job = await loadJob(ws.dataDir, r.job_id)
    assert.equal(job.state, 'FAILED')
    assert.equal(job.versions.length, 0)
  } finally {
    await ex.stop()
    await ws.cleanup()
  }
})

test('清单：路径只由版本目录和固定文件名拼出，记录里被篡改的名字和目录都不起作用；没有版本时只有进度和请求', () => {
  const job = {
    job_id: 'job-0123456789ab', state: 'RUNNING', updated_at: new Date().toISOString(), request: '做盒子', error: null,
    progress: { stage: 'running', run: 2, since: '2026-01-01T00:00:00.000Z' }, turns: [{ n: 1, request: '做盒子', process: [{ kind: 'run', n: 2, state: 'running' }] }], versions: [],
  }
  const empty = buildManifest(job, '/fc')
  assert.equal(empty.version, null)
  assert.deepEqual(empty.exports.files, [])
  assert.deepEqual(empty.progress, { run: 2, since: '2026-01-01T00:00:00.000Z' })
  assert.deepEqual(empty.process, [{ n: 2, state: 'running', not_counted: false, elapsed_s: undefined, error: '' }])

  const version = {
    version: 1, turn: 1, at: 'x', document: 'job-0123456789ab-t1-1', parts: { Body: part([0, 0, 0], [1, 1, 1], 1) }, changes: { first: true },
    files: { STEP: { name: '../../etc/passwd.step', bytes: 3 }, STL: { name: 'model.stl', bytes: 3 }, OBJ: { name: 'model.obj', bytes: 3 } }, views: ['front', '../x'],
  }
  const m = buildManifest({ ...job, state: 'DONE', progress: null, versions: [version] }, '/fc')
  // 文件名取固定名，记录里存的名字不参与拼路径；不认识的格式丢弃
  assert.deepEqual(m.exports.files.map((f) => f.path), ['/fc/models/job-0123456789ab-t1-1/model.step', '/fc/models/job-0123456789ab-t1-1/model.stl'])
  assert.deepEqual(m.previews.files, [{ view: 'front', path: '/fc/models/job-0123456789ab-t1-1/preview_front.png' }])
  assert.equal(m.changes, null)

  const evil = buildManifest({ ...job, state: 'DONE', versions: [{ ...version, document: '../outside' }] }, '/fc')
  assert.deepEqual(evil.exports.files, [])
  assert.deepEqual(evil.previews.files, [])
})

test('进程重启后：上次停在 RUNNING 的任务被改成 FAILED 并写出清单，可以继续追问；没有在跑的任务不受影响', async () => {
  const ws = await workspace()
  const ex = fakeExecutor(ws.fcDir, async () => okResult(BODY))
  try {
    const done = await buildModel(args(ws, { request: '做盒子', chat: scriptedChat([{ run: 'box()' }, '好了']).chat }))
    const stuck = await createJob(ws.dataDir, { request: '做另一个' })
    await startTurn(ws.dataDir, stuck.job_id, { request: '做另一个' })
    assert.equal(effectiveState(await loadJob(ws.dataDir, stuck.job_id)), 'RUNNING')

    assert.equal(await recoverInterrupted(ws.dataDir, ws.fcDir), 1)
    const job = await loadJob(ws.dataDir, stuck.job_id)
    assert.equal(job.state, 'FAILED')
    assert.equal(job.turns[0].error, INTERRUPTED_MESSAGE)
    const manifest = JSON.parse(await readFile(resultFile(ws.dataDir, stuck.job_id), 'utf8'))
    assert.equal(manifest.state, 'FAILED')
    assert.equal(manifest.error, INTERRUPTED_MESSAGE)
    assert.equal((await loadJob(ws.dataDir, done.job_id)).state, 'DONE')
    assert.equal(await recoverInterrupted(ws.dataDir, ws.fcDir), 0)

    const again = await buildModel(args(ws, { jobId: stuck.job_id, request: '重来', chat: scriptedChat([{ run: 'box()' }, '好了']).chat }))
    assert.equal(again.ok, true)
  } finally {
    await ex.stop()
    await ws.cleanup()
  }
})

test('Kimi 之外的意外错误也会结束这一轮，任务不会一直停在 RUNNING', async () => {
  const ws = await workspace()
  try {
    const chat = async () => { throw new Error('boom: sk-secret-value') }
    const r = await buildModel(args(ws, { request: '做盒子', chat }))
    assert.equal(r.ok, false)
    assert.equal(r.state, 'FAILED')
    assert.doesNotMatch(r.error, /sk-secret-value/)
    assert.equal(effectiveState(await loadJob(ws.dataDir, r.job_id)), 'FAILED')
  } finally {
    await ws.cleanup()
  }
})
