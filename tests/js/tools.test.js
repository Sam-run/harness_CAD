import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, mkdir, writeFile, readFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createJob, loadJob, updateJob, listJobs, JobError } from '../../lib/jobs.js'
import { makeAnalyzeImage, makeConfirmDimensions, makeCreatePlan } from '../../lib/tools.js'
import { FAKE_ENV, PNG_BYTES, sha256Id, makeFetch, GOOD_SCENE, GOOD_PLAN, FAN_REQUEST } from './helpers/fake-kimi.js'

async function workspace() {
  const dataDir = await mkdtemp(join(tmpdir(), 'aicad-data-'))
  const attRoot = await mkdtemp(join(tmpdir(), 'aicad-att-'))
  const id = sha256Id(PNG_BYTES)
  const hex = id.slice(7)
  await mkdir(join(attRoot, hex.slice(0, 2)), { recursive: true })
  await writeFile(join(attRoot, hex.slice(0, 2), hex), PNG_BYTES)
  const attachments = { imageHostPath: (ref) => join(attRoot, String(ref.attachmentId).slice(7, 9), String(ref.attachmentId).slice(7)) }
  return { dataDir, attachments, id, cleanup: () => Promise.all([rm(dataDir, { recursive: true, force: true }), rm(attRoot, { recursive: true, force: true })]) }
}

// 让工具里的 chat 使用假网关：工具调用 analysis.js，后者默认读 process.env 和全局 fetch，这里临时替换
async function withFakeGateway(answers, run) {
  const { fetchImpl, calls } = makeFetch(answers)
  const oldFetch = globalThis.fetch
  const saved = Object.fromEntries(Object.keys(FAKE_ENV).map((k) => [k, process.env[k]]))
  Object.assign(process.env, FAKE_ENV)
  globalThis.fetch = fetchImpl
  try {
    return await run(calls)
  } finally {
    globalThis.fetch = oldFetch
    for (const [k, v] of Object.entries(saved)) {
      if (v === undefined) delete process.env[k]
      else process.env[k] = v
    }
  }
}

test('任务：创建、读取、状态合法转换并写入历史，Scene 另存一份', async () => {
  const { dataDir, cleanup } = await workspace()
  try {
    const job = await createJob(dataDir, { sessionId: 's1', request: FAN_REQUEST })
    assert.match(job.job_id, /^job-[0-9a-f]{12}$/)
    await updateJob(dataDir, job.job_id, {}, { state: 'ANALYZING' })
    await updateJob(dataDir, job.job_id, { scene: GOOD_SCENE }, { state: 'PLANNING' })
    const loaded = await loadJob(dataDir, job.job_id)
    assert.deepEqual(loaded.history.map((h) => h.state), ['CREATED', 'ANALYZING', 'PLANNING'])
    assert.equal(JSON.parse(await readFile(join(dataDir, 'scenes', `${job.job_id}.json`), 'utf8')).machine_type, 'axial_fan_rotor')
    assert.equal((await listJobs(dataDir)).length, 1)
  } finally {
    await cleanup()
  }
})

test('任务：非法状态转换被拒绝，失败可以走 REPAIRING 回到 MODELING', async () => {
  const { dataDir, cleanup } = await workspace()
  try {
    const { job_id } = await createJob(dataDir, { request: 'x' })
    await assert.rejects(updateJob(dataDir, job_id, {}, { state: 'COMPLETED' }), JobError)
    await updateJob(dataDir, job_id, {}, { state: 'ANALYZING' })
    await updateJob(dataDir, job_id, {}, { state: 'PLANNING' })
    await updateJob(dataDir, job_id, {}, { state: 'MODELING' })
    await updateJob(dataDir, job_id, { error: '叶片厚度为 0' }, { state: 'FAILED' })
    await updateJob(dataDir, job_id, {}, { state: 'REPAIRING' })
    await updateJob(dataDir, job_id, {}, { state: 'MODELING' })
    assert.equal((await loadJob(dataDir, job_id)).state, 'MODELING')
  } finally {
    await cleanup()
  }
})

test('任务：job_id 来自模型，路径穿越和乱码都被拒绝', async () => {
  const { dataDir, cleanup } = await workspace()
  try {
    for (const bad of ['../../etc/passwd', 'job-../x', '', 'job-ZZZZZZZZZZZZ', undefined]) {
      await assert.rejects(loadJob(dataDir, bad), JobError, String(bad))
    }
    await assert.rejects(loadJob(dataDir, 'job-000000000000'), /没有找到/)
  } finally {
    await cleanup()
  }
})

test('cad_analyze_image：读图、调 Kimi、落盘，并列出待确认尺寸', async () => {
  const ws = await workspace()
  try {
    const tool = makeAnalyzeImage({ getAttachments: () => ws.attachments, dataDir: ws.dataDir })
    const result = await withFakeGateway([JSON.stringify(GOOD_SCENE)], async (calls) => {
      const r = await tool.execute({ request: FAN_REQUEST, image_ids: [ws.id] }, {})
      assert.equal(calls.length, 1)
      assert.ok(calls[0].body.messages[1].content.some((p) => p.type === 'image_url'))
      return r
    })
    assert.equal(result.ok, true, result.error)
    assert.equal(result.images, 1)
    assert.deepEqual(result.pending.map((p) => `${p.component_id}.${p.name}`), ['Shaft.diameter'])
    const job = await loadJob(ws.dataDir, result.job_id)
    assert.equal(job.state, 'PLANNING')
    assert.deepEqual(job.image_ids, [ws.id])
    assert.match(tool.output.render({}, result)[0].text, /待确认尺寸：Shaft\.diameter/)
  } finally {
    await ws.cleanup()
  }
})

test('cad_analyze_image：Kimi 连续输出不合格 -> 返回错误，任务记为 FAILED', async () => {
  const ws = await workspace()
  try {
    const tool = makeAnalyzeImage({ getAttachments: () => ws.attachments, dataDir: ws.dataDir })
    const bad = JSON.stringify({ machine_type: 'x' })
    const result = await withFakeGateway([bad, bad], () => tool.execute({ request: FAN_REQUEST }, {}))
    assert.equal(result.ok, false)
    assert.match(result.error, /没有通过校验/)
    assert.equal((await loadJob(ws.dataDir, result.job_id)).state, 'FAILED')
  } finally {
    await ws.cleanup()
  }
})

test('cad_analyze_image：缺少 Kimi 配置和附件无效都返回清晰错误，不抛异常', async () => {
  const ws = await workspace()
  try {
    const tool = makeAnalyzeImage({ getAttachments: () => ws.attachments, dataDir: ws.dataDir })
    const saved = Object.fromEntries(['llm_url', 'llm_model', 'llm_key'].map((k) => [k, process.env[k]]))
    for (const k of Object.keys(saved)) delete process.env[k]
    try {
      const r = await tool.execute({ request: FAN_REQUEST }, {})
      assert.equal(r.ok, false)
      assert.match(r.error, /llm_url/)
      assert.ok(!r.error.includes('sk-'))
    } finally {
      for (const [k, v] of Object.entries(saved)) if (v !== undefined) process.env[k] = v
    }
    const r2 = await tool.execute({ request: FAN_REQUEST, image_ids: ['sha256:nope'] }, {})
    assert.equal(r2.ok, false)
    assert.match(r2.error, /格式不对/)
    assert.equal((await tool.execute({ request: '  ' }, {})).ok, false)
  } finally {
    await ws.cleanup()
  }
})

test('门禁：有估算尺寸时 cad_create_plan 拒绝；确认后才放行', async () => {
  const ws = await workspace()
  try {
    const analyze = makeAnalyzeImage({ getAttachments: () => ws.attachments, dataDir: ws.dataDir })
    const confirm = makeConfirmDimensions({ dataDir: ws.dataDir })
    const plan = makeCreatePlan({ dataDir: ws.dataDir })

    const { job_id } = await withFakeGateway([JSON.stringify(GOOD_SCENE)], () => analyze.execute({ request: FAN_REQUEST }, {}))

    // 未确认：不会调用 Kimi
    const blocked = await withFakeGateway([], async (calls) => {
      const r = await plan.execute({ job_id }, {})
      assert.equal(calls.length, 0)
      return r
    })
    assert.equal(blocked.ok, false)
    assert.match(blocked.error, /Shaft\.diameter/)
    assert.equal(blocked.pending.length, 1)

    // 非法确认被拒绝，不改变状态
    const bad = await confirm.execute({ job_id, confirmations: [{ component_id: 'Shaft', name: 'diameter', value: -3 }] })
    assert.equal(bad.ok, false)
    assert.equal((await confirm.execute({ job_id, confirmations: [{ component_id: 'Shaft', name: 'nope', value: 3 }] })).ok, false)

    // 合法确认
    const ok = await confirm.execute({ job_id, confirmations: [{ component_id: 'Shaft', name: 'diameter', value: 100 }] })
    assert.equal(ok.ok, true)
    assert.equal(ok.pending.length, 0)

    const planned = await withFakeGateway([JSON.stringify(GOOD_PLAN)], () => plan.execute({ job_id }, {}))
    assert.equal(planned.ok, true, planned.error)
    assert.equal(planned.state, 'MODELING')
    const job = await loadJob(ws.dataDir, job_id)
    assert.equal(job.plan.plan_id, 'fan-1')
    assert.equal(job.confirmations.length, 1)
    assert.equal(job.scene.dimensions.find((d) => d.name === 'diameter' && d.component_id === 'Shaft').source, 'user_input')
  } finally {
    await ws.cleanup()
  }
})

test('cad_create_plan：返回给模型的文本带完整步骤；重新规划成功后清掉旧的 error', async () => {
  const ws = await workspace()
  try {
    const analyze = makeAnalyzeImage({ getAttachments: () => ws.attachments, dataDir: ws.dataDir })
    const confirm = makeConfirmDimensions({ dataDir: ws.dataDir })
    const plan = makeCreatePlan({ dataDir: ws.dataDir })
    const { job_id } = await withFakeGateway([JSON.stringify(GOOD_SCENE)], () => analyze.execute({ request: FAN_REQUEST }, {}))
    await confirm.execute({ job_id, confirmations: [{ component_id: 'Shaft', name: 'diameter', value: 100 }] })
    // 模拟上一次规划失败留下的错误
    await updateJob(ws.dataDir, job_id, { error: '上一次规划失败' }, { state: 'FAILED' })

    const planned = await withFakeGateway([JSON.stringify(GOOD_PLAN)], () => plan.execute({ job_id }, {}))
    assert.equal(planned.ok, true, planned.error)
    assert.equal((await loadJob(ws.dataDir, job_id)).error, null)

    // render 的文本是主模型唯一能读到的内容：必须有每一步的 tool 和 arguments，以及导出格式
    const text = plan.output.render({}, planned)[0].text
    for (const step of GOOD_PLAN.steps) {
      assert.ok(text.includes(step.step_id) && text.includes(step.tool), step.step_id)
    }
    assert.ok(text.includes(JSON.stringify(GOOD_PLAN.steps[1].arguments)))
    assert.match(text, /导出 FCStd、STEP、STL/)
    assert.match(text, /"expect_bbox_diameter_mm":1800/)
  } finally {
    await ws.cleanup()
  }
})

test('cad_create_plan：任务不存在、没有 Scene、Scene 被改坏都返回错误', async () => {
  const ws = await workspace()
  try {
    const plan = makeCreatePlan({ dataDir: ws.dataDir })
    assert.match((await plan.execute({ job_id: 'job-000000000000' }, {})).error, /没有找到/)
    const job = await createJob(ws.dataDir, { request: 'x' })
    assert.match((await plan.execute({ job_id: job.job_id }, {})).error, /还没有 Scene/)
    const broken = { ...GOOD_SCENE, components: [] }
    await updateJob(ws.dataDir, job.job_id, { scene: broken }, { state: 'ANALYZING' })
    const r = await plan.execute({ job_id: job.job_id }, {})
    assert.equal(r.ok, false)
    assert.match(r.error, /Scene 校验失败/)
  } finally {
    await ws.cleanup()
  }
})

test('工具定义不含任何接受代码或脚本的参数', () => {
  const tools = [makeAnalyzeImage({ getAttachments: () => undefined, dataDir: '/tmp' }), makeConfirmDimensions({ dataDir: '/tmp' }), makeCreatePlan({ dataDir: '/tmp' })]
  for (const t of tools) {
    const names = Object.keys(t.parameters.properties)
    for (const n of names) assert.doesNotMatch(n, /script|code|python|command|path/i, `${t.name}.${n}`)
    assert.equal(t.parameters.additionalProperties, false)
  }
})
