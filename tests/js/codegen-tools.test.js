// 三个工具（lib/codegen/tools.js）：参数、文本输出格式、与结果页卡片解析的约定。
// 不访问网络、不启动 FreeCAD：Kimi 用脚本化的假 chat，执行器用一小段代码代替。
import test from 'node:test'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { mkdtemp, mkdir, readdir, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { makeBuildModel, makeJobStatus, makeListJobs, statusText, buildText } from '../../lib/codegen/tools.js'
import { TOOL_NAME } from '../../lib/codegen/loop.js'
import { parseStatusText, isResultFile } from '../../client-src/model.js'

const PNG = Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), Buffer.from('preview-bytes')])
const IMAGE = Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), Buffer.from('user-image')])
const IMAGE_ID = `sha256:${createHash('sha256').update(IMAGE).digest('hex')}`
const ROOT = '/nonexistent-bundle'

async function workspace() {
  const dir = await mkdtemp(join(tmpdir(), 'aicad-tools-'))
  await mkdir(join(dir, 'att'), { recursive: true })
  await writeFile(join(dir, 'att', 'image.png'), IMAGE)
  const attachments = { imageHostPath: ({ attachmentId }) => (attachmentId === IMAGE_ID ? join(dir, 'att', 'image.png') : join(dir, 'att', 'missing.png')) }
  return { dir, dataDir: join(dir, 'data'), fcDir: join(dir, 'freecad'), attachments, cleanup: () => rm(dir, { recursive: true, force: true }) }
}

// 假执行器：领到任务就按 produce 写结果；成功时同时写出 models/<document>/ 下的产物
function fakeExecutor(fcDir, produce) {
  let stopped = false
  const loop = (async () => {
    while (!stopped) {
      let names = []
      try { names = (await readdir(join(fcDir, 'jobs', 'queue'))).filter((n) => /^fc-[0-9a-f]{12}\.json$/.test(n)) } catch { /* 还没有 queue */ }
      for (const name of names) {
        const job = JSON.parse(await readFile(join(fcDir, 'jobs', 'queue', name), 'utf8'))
        await rm(join(fcDir, 'jobs', 'queue', name))
        const record = produce(job)
        if (record.result?.ok) {
          const dir = join(fcDir, 'models', job.arguments.document)
          await mkdir(dir, { recursive: true })
          for (const file of ['model.step', 'model.stl', 'model.glb', 'model.FCStd']) await writeFile(join(dir, file), 'DATA')
          await writeFile(join(dir, 'preview_front.png'), PNG)
          await writeFile(join(dir, 'preview_iso.png'), PNG)
        }
        await mkdir(join(fcDir, 'jobs', 'results'), { recursive: true })
        await writeFile(join(fcDir, 'jobs', 'results', name), JSON.stringify({ job_id: job.job_id, tool: job.tool, ...record }))
      }
      await new Promise((r) => setTimeout(r, 5))
    }
  })()
  return { stop: async () => { stopped = true; await loop } }
}

const okRecord = () => ({
  state: 'COMPLETED',
  result: {
    ok: true, stdout: '', elapsed_s: 2,
    parts: { Body: { min: [0, 0, 0], max: [20, 10, 10], size: [20, 10, 10], volume_mm3: 2000, solids: 1 } },
    overall: { min: [0, 0, 0], max: [20, 10, 10], size: [20, 10, 10] },
    connectivity: { groups: [['Body']], isolated: [] },
    exports: { FCStd: { ok: true, bytes: 4, objects: 1 }, STEP: { ok: true, bytes: 4, solids: 1 }, STL: { ok: true, bytes: 4, facets: 12, closed: true }, GLB: { ok: true, bytes: 4, parts: 1 } },
  },
})
const badRecord = () => ({ state: 'COMPLETED', result: { ok: false, error: { type: 'NameError', message: 'x 没定义' }, stdout: '' } })

function scriptedChat(script) {
  let i = 0
  return async () => {
    const item = script[Math.min(i, script.length - 1)]
    i += 1
    const spec = typeof item === 'string' ? { text: item } : item
    if (spec.fail) throw spec.fail
    const calls = spec.run !== undefined ? [{ id: `call${i}`, name: TOOL_NAME, arguments: JSON.stringify({ code: spec.run }) }] : []
    const text = spec.text ?? ''
    return {
      text, toolCalls: calls, finishReason: calls.length ? 'tool_calls' : 'stop', usage: { input_tokens: 1, output_tokens: 1 },
      message: { role: 'assistant', content: text, ...(calls.length ? { tool_calls: calls.map((c) => ({ id: c.id, type: 'function', function: { name: c.name, arguments: c.arguments } })) } : {}) },
    }
  }
}

const deps = (chat) => ({ chat, ensure: async () => ({ ok: true, started: false }), check: async () => ({ ok: true }), pollMs: 5 })
const textOf = (tool, args, value) => tool.output.render(args, value)[0].text

test('工具定义：名字、必填参数、输出 schema 只用 Harness 支持的子集', () => {
  const ws = { dataDir: '/d', fcDir: '/f', root: ROOT }
  const tools = [makeBuildModel({ ...ws, getAttachments: () => undefined }), makeJobStatus(ws), makeListJobs(ws)]
  assert.deepEqual(tools.map((t) => t.name), ['cad_build_model', 'cad_job_status', 'cad_list_jobs'])
  assert.deepEqual(tools[0].parameters.required, ['request'])
  assert.deepEqual(tools[1].parameters.required, ['job_id'])
  assert.equal('timeoutMs' in tools[0], false, '一轮建模要几分钟，不声明超时')
  const allowed = new Set(['type', 'oneOf', 'properties', 'required', 'additionalProperties', 'items', 'enum', 'const', 'description', 'title', 'default', 'examples'])
  const walk = (node, path) => {
    if (Array.isArray(node)) return node.forEach((n, i) => walk(n, `${path}[${i}]`))
    if (!node || typeof node !== 'object') return
    for (const [key, value] of Object.entries(node)) {
      if (path.endsWith('.properties')) { walk(value, `${path}.${key}`); continue }
      assert.ok(allowed.has(key), `${path}.${key} 不在支持的子集里`)
      if (key === 'type') assert.equal(typeof value, 'string', `${path}.type 必须是单个字符串`)
      walk(value, `${path}.${key}`)
    }
  }
  for (const tool of tools) walk(tool.output.schema, tool.name)
})

test('cad_build_model：一轮成功后，返回的文本第一行能被结果页卡片解析，带检查结果、输出目录和清单路径', async () => {
  const ws = await workspace()
  const ex = fakeExecutor(ws.fcDir, okRecord)
  try {
    const tool = makeBuildModel({ ...ws, root: ROOT, getAttachments: () => ws.attachments, getSessionId: () => 's1', deps: deps(scriptedChat([{ run: 'box()' }, '做好了。'])) })
    const args = { request: '做一个小盒子', image_ids: [IMAGE_ID] }
    const value = await tool.execute(args, {})
    assert.equal(value.ok, true)
    assert.equal(value.version, 1)
    assert.deepEqual(value.versions, [1])
    assert.equal(value.reply, '做好了。')
    assert.equal(isResultFile(value.result_file), true)

    const text = textOf(tool, args, value)
    const parsed = parseStatusText(text)
    assert.deepEqual([parsed.ok, parsed.jobId, parsed.state, parsed.version, parsed.resultFile], [true, value.job_id, 'DONE', 1, value.result_file])
    assert.match(text, /本轮（第 1 轮）：运行 1 次，保存了版本 v1/)
    assert.match(text, /包围盒 20 × 10 × 10 mm/)
    assert.match(text, new RegExp(`输出目录：${join(ws.fcDir, 'models', `${value.job_id}-t1-1`).replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`))
    assert.match(text, /导出文件：.*STEP model\.step/)
    assert.match(text, /建模模型的回复：\n做好了。/)
    assert.match(text, /不要自己估算/)
  } finally {
    await ex.stop()
    await ws.cleanup()
  }
})

test('cad_build_model：追问时传 job_id，同一个任务多出一个版本；cad_job_status 看到的是最新状态', async () => {
  const ws = await workspace()
  const ex = fakeExecutor(ws.fcDir, okRecord)
  try {
    // 每一轮各用一份脚本：先写代码并运行，再给文字回复
    const build = (script) => makeBuildModel({ ...ws, root: ROOT, getAttachments: () => ws.attachments, deps: deps(scriptedChat(script)) })
    const first = await build([{ run: 'box()' }, '好了']).execute({ request: '做盒子' }, {})
    const second = await build([{ run: 'box(30)' }, '改好了']).execute({ request: '再大一点', job_id: first.job_id }, {})
    assert.equal(second.ok, true)
    assert.equal(second.job_id, first.job_id)
    assert.equal(second.turn, 2)
    assert.equal(second.version, 2)

    const status = makeJobStatus(ws)
    const value = await status.execute({ job_id: first.job_id })
    assert.equal(value.ok, true)
    assert.deepEqual([value.state, value.version], ['DONE', 2])
    const text = textOf(status, {}, value)
    const parsed = parseStatusText(text)
    assert.deepEqual([parsed.ok, parsed.state, parsed.version], [true, 'DONE', 2])
    assert.equal(parsed.resultFile, value.result_file)
    assert.match(text, /历史版本：v1（第 1 轮）、v2（第 2 轮）/)
  } finally {
    await ex.stop()
    await ws.cleanup()
  }
})

test('cad_build_model：这一轮失败时，文本第一行仍是任务标题，说明原因，并保留上一个可用版本', async () => {
  const ws = await workspace()
  let calls = 0
  const ex = fakeExecutor(ws.fcDir, () => (++calls === 1 ? okRecord() : badRecord()))
  try {
    const first = await makeBuildModel({ ...ws, root: ROOT, getAttachments: () => ws.attachments, deps: deps(scriptedChat([{ run: 'box()' }, '好了'])) }).execute({ request: '做盒子' }, {})
    const failing = makeBuildModel({ ...ws, root: ROOT, getAttachments: () => ws.attachments, deps: deps(scriptedChat([{ run: 'bad()' }])) })
    const args = { request: '加个孔', job_id: first.job_id }
    const value = await failing.execute(args, {})
    assert.equal(value.ok, false)
    assert.equal(value.version, 1, '上一个可用版本不受影响')
    const text = textOf(failing, args, value)
    const parsed = parseStatusText(text)
    assert.deepEqual([parsed.ok, parsed.state, parsed.version], [true, 'FAILED', 1])
    assert.match(text, /这一轮没有完成：/)
    assert.match(text, /上面的当前版本没有受影响/)
  } finally {
    await ex.stop()
    await ws.cleanup()
  }
})

test('cad_build_model：任务没建出来时给出原因，不会让对话卡片误以为有任务', async () => {
  const ws = await workspace()
  try {
    const tool = makeBuildModel({ ...ws, root: ROOT, getAttachments: () => ws.attachments, deps: deps(scriptedChat(['x'])) })
    const empty = await tool.execute({ request: '   ' }, {})
    assert.equal(empty.ok, false)
    assert.equal(empty.job_id, null)
    assert.match(textOf(tool, {}, empty), /^建模没有开始：request 不能为空/)
    assert.equal(parseStatusText(textOf(tool, {}, empty)).ok, false)

    const missing = await tool.execute({ request: '追问', job_id: 'job-000000000000' }, {})
    assert.equal(missing.ok, false)
    assert.match(missing.error, /没有找到任务/)

    const badImage = await tool.execute({ request: '看图', image_ids: ['sha256:' + '0'.repeat(64)] }, {})
    assert.equal(badImage.ok, false)
    assert.equal(badImage.job_id, null)

    const noService = makeBuildModel({ ...ws, root: ROOT, getAttachments: () => undefined, deps: deps(scriptedChat(['x'])) })
    const result = await noService.execute({ request: '看图', image_ids: [IMAGE_ID] }, {})
    assert.equal(result.ok, false)
  } finally {
    await ws.cleanup()
  }
})

test('cad_job_status：任务号格式不对、任务不存在都返回 ok:false，文本不会被卡片当成状态', async () => {
  const ws = await workspace()
  try {
    const status = makeJobStatus(ws)
    for (const job_id of ['../etc', 'job-nope', undefined]) {
      const value = await status.execute({ job_id })
      assert.equal(value.ok, false)
      assert.equal(parseStatusText(statusText(value)).ok, false)
    }
    assert.match(statusText({ ok: false, error: '没有找到任务 job-000000000000' }), /^查询失败：/)
  } finally {
    await ws.cleanup()
  }
})

test('cad_list_jobs：按更新时间倒序，limit 生效，没有任务时有说明', async () => {
  const ws = await workspace()
  const ex = fakeExecutor(ws.fcDir, okRecord)
  try {
    const list = makeListJobs(ws)
    const none = await list.execute({})
    assert.deepEqual(none.jobs, [])
    assert.equal(textOf(list, {}, none), '没有任何任务')

    const build = () => makeBuildModel({ ...ws, root: ROOT, getAttachments: () => ws.attachments, deps: deps(scriptedChat([{ run: 'box()' }, '好了'])) })
    const a = await build().execute({ request: '第一个' }, {})
    await new Promise((r) => setTimeout(r, 20))
    const b = await build().execute({ request: '第二个' }, {})
    const all = await list.execute({})
    assert.deepEqual(all.jobs.map((j) => j.job_id), [b.job_id, a.job_id])
    assert.equal((await list.execute({ limit: 1 })).jobs.length, 1)
    assert.match(textOf(list, {}, all), new RegExp(`${b.job_id} \\| DONE \\| 1 个版本 \\|`))
  } finally {
    await ex.stop()
    await ws.cleanup()
  }
})

test('buildText / statusText：建模中的任务提示稍后再查，不能追问', () => {
  const lines = ['任务 job-0123456789ab：RUNNING，还没有可用版本', '正在建模（第 2 次运行）。']
  const text = statusText({ ok: true, lines, hint: '' })
  assert.deepEqual(parseStatusText(text).state, 'RUNNING')
  assert.equal(parseStatusText(text).version, null)
  assert.match(buildText({ job_id: 'job-0123456789ab', turn: 1, runs: 0, versions: [], lines, reply: '', error: '已取消', cancelled: true, hint: '' }), /这一轮已被取消/)
})
