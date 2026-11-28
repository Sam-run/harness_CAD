import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, mkdir, writeFile, readFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createJob, loadJob, updateJob, listJobs, JobError } from '../../lib/jobs.js'
import { makeAnalyzeImage, makeConfirmDimensions, makeCreatePlan, reusablePlan } from '../../lib/tools.js'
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

// 建一个已经规划好的任务（状态 MODELING，带计划）
async function plannedJob(ws) {
  const analyze = makeAnalyzeImage({ getAttachments: () => ws.attachments, dataDir: ws.dataDir })
  const confirm = makeConfirmDimensions({ dataDir: ws.dataDir })
  const plan = makeCreatePlan({ dataDir: ws.dataDir })
  const { job_id } = await withFakeGateway([JSON.stringify(GOOD_SCENE)], () => analyze.execute({ request: FAN_REQUEST }, {}))
  await confirm.execute({ job_id, confirmations: [{ component_id: 'Shaft', name: 'diameter', value: 100 }] })
  const first = await withFakeGateway([JSON.stringify(GOOD_PLAN)], () => plan.execute({ job_id }, {}))
  assert.equal(first.ok, true, first.error)
  return { job_id, plan, confirm }
}

test('cad_create_plan：已有有效计划时直接返回，不再调用 Kimi，也不改计划和保存时间', async () => {
  const ws = await workspace()
  try {
    const { job_id, plan } = await plannedJob(ws)
    const before = await loadJob(ws.dataDir, job_id)
    const again = await withFakeGateway([], async (calls) => {
      const r = await plan.execute({ job_id }, {})
      assert.equal(calls.length, 0, '沿用计划不应该请求 Kimi')
      return r
    })
    assert.equal(again.ok, true, again.error)
    assert.equal(again.reused, true)
    assert.equal(again.state, 'MODELING')
    assert.deepEqual(again.plan, before.plan)
    const after = await loadJob(ws.dataDir, job_id)
    assert.equal(after.plan_at, before.plan_at)
    assert.equal(after.updated_at, before.updated_at)

    // 返回给模型的文本说明是沿用，并且仍带完整步骤，模型不需要为了拿步骤再规划一次
    const text = plan.output.render({}, again)[0].text
    assert.match(text, /直接沿用/)
    for (const step of GOOD_PLAN.steps) assert.ok(text.includes(step.step_id) && text.includes(step.tool), step.step_id)
  } finally {
    await ws.cleanup()
  }
})

test('cad_create_plan：replan 为 true 时丢弃已有计划重新规划，并清掉旧进度', async () => {
  const ws = await workspace()
  try {
    const { job_id, plan } = await plannedJob(ws)
    await updateJob(ws.dataDir, job_id, { progress: { s1: { status: 'COMPLETED', attempts: 1 } } })
    const newPlan = { ...GOOD_PLAN, plan_id: 'fan-2' }
    const r = await withFakeGateway([JSON.stringify(newPlan)], async (calls) => {
      const out = await plan.execute({ job_id, replan: true }, {})
      assert.equal(calls.length, 1)
      return out
    })
    assert.equal(r.ok, true, r.error)
    assert.equal(r.reused, undefined)
    const job = await loadJob(ws.dataDir, job_id)
    assert.equal(job.plan.plan_id, 'fan-2')
    assert.deepEqual(job.progress, {})
  } finally {
    await ws.cleanup()
  }
})

test('cad_create_plan：规划之后用户又确认了尺寸，旧计划作废，下次调用重新规划', async () => {
  const ws = await workspace()
  try {
    const { job_id, plan, confirm } = await plannedJob(ws)
    // 确认的时间戳要晚于计划保存时间
    await new Promise((resolve) => setTimeout(resolve, 5))
    const changed = await confirm.execute({ job_id, confirmations: [{ component_id: 'Shaft', name: 'diameter', value: 130 }] })
    assert.equal(changed.ok, true)
    assert.equal(reusablePlan(await loadJob(ws.dataDir, job_id)), null)

    const newPlan = { ...GOOD_PLAN, plan_id: 'fan-3' }
    const r = await withFakeGateway([JSON.stringify(newPlan)], async (calls) => {
      const out = await plan.execute({ job_id }, {})
      assert.equal(calls.length, 1, '尺寸变了必须重新规划')
      return out
    })
    assert.equal(r.ok, true, r.error)
    assert.equal((await loadJob(ws.dataDir, job_id)).plan.plan_id, 'fan-3')
  } finally {
    await ws.cleanup()
  }
})

test('reusablePlan：只有带计划且正在执行的任务可以沿用；FAILED、没有计划、保存时间不明的都不行', () => {
  const base = { plan: GOOD_PLAN, plan_at: '2026-01-01T00:00:10.000Z', confirmations: [], history: [] }
  // REVIEWING 是预览自评闸门的等待状态，要等用户决定，停留最久；在这里重新规划会清空进度和用户的决定
  for (const state of ['MODELING', 'VALIDATING', 'REVIEWING', 'EXPORTING', 'COMPLETED']) assert.equal(reusablePlan({ ...base, state }), GOOD_PLAN, state)
  for (const state of ['CREATED', 'ANALYZING', 'PLANNING', 'FAILED', 'REPAIRING']) assert.equal(reusablePlan({ ...base, state }), null, state)
  assert.equal(reusablePlan({ ...base, state: 'MODELING', plan: null }), null)
  // 计划保存之前的确认不影响计划，之后的才会让它作废
  const early = { component_id: 'Shaft', name: 'diameter', value: 1, at: '2026-01-01T00:00:05.000Z' }
  const late = { ...early, at: '2026-01-01T00:00:20.000Z' }
  assert.equal(reusablePlan({ ...base, state: 'MODELING', confirmations: [early] }), GOOD_PLAN)
  assert.equal(reusablePlan({ ...base, state: 'MODELING', confirmations: [early, late] }), null)
  // 旧记录没有 plan_at：用最近一次进入 MODELING 的时间；也没有就保守地重新规划
  const old = { ...base, plan_at: null, state: 'MODELING' }
  assert.equal(reusablePlan({ ...old, history: [{ at: '2026-01-01T00:00:10.000Z', state: 'MODELING' }] }), GOOD_PLAN)
  assert.equal(reusablePlan(old), null)
})

test('cad_create_plan：任务停在 REVIEWING 等用户决定时再调用，沿用计划，不请求 Kimi，不清掉进度、自评和用户的决定', async () => {
  const ws = await workspace()
  try {
    const { job_id, plan } = await plannedJob(ws)
    const kept = {
      progress: { s1: { status: 'COMPLETED', attempts: 1 } },
      reviews: [{ at: '2026-01-01T00:00:00.000Z', fc_job_id: 'fc-aaaaaaaaaaaa', matches: false, confidence: 0.8, issues: [{ view: 'iso', severity: 'major', description: '缺叶片' }] }],
      review_gate: true,
      review_decision: { fc_job_id: 'fc-aaaaaaaaaaaa', decision: 'accepted', note: '先这样', at: '2026-01-01T00:00:01.000Z' },
    }
    await updateJob(ws.dataDir, job_id, kept, { state: 'VALIDATING' })
    await updateJob(ws.dataDir, job_id, {}, { state: 'REVIEWING' })
    const before = await loadJob(ws.dataDir, job_id)
    const again = await withFakeGateway([], async (calls) => {
      const r = await plan.execute({ job_id }, {})
      assert.equal(calls.length, 0, 'REVIEWING 下不能重新规划')
      return r
    })
    assert.equal(again.ok, true, again.error)
    assert.equal(again.reused, true)
    assert.equal(again.state, 'REVIEWING')
    const after = await loadJob(ws.dataDir, job_id)
    assert.equal(after.state, 'REVIEWING')
    assert.equal(after.plan_at, before.plan_at)
    for (const key of Object.keys(kept)) assert.deepEqual(after[key], kept[key], key)
  } finally {
    await ws.cleanup()
  }
})

test('cad_create_plan：用户中止时任务保持原状态，已有的计划不丢；其他失败仍然记成 FAILED', async () => {
  const ws = await workspace()
  try {
    const { job_id, plan } = await plannedJob(ws)
    // 重新规划到一半被用户中止：网关请求被取消
    const controller = new AbortController()
    const hang = (init) => new Promise((_resolve, reject) => init.signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError'))))
    const oldFetch = globalThis.fetch
    const saved = Object.fromEntries(Object.keys(FAKE_ENV).map((k) => [k, process.env[k]]))
    Object.assign(process.env, FAKE_ENV)
    globalThis.fetch = (_url, init) => {
      setTimeout(() => controller.abort(), 5)
      return hang(init)
    }
    let r
    try {
      r = await plan.execute({ job_id, replan: true }, { signal: controller.signal })
    } finally {
      globalThis.fetch = oldFetch
      for (const [k, v] of Object.entries(saved)) (v === undefined ? delete process.env[k] : (process.env[k] = v))
    }
    assert.equal(r.ok, false)
    assert.match(r.error, /请求已取消/)
    const job = await loadJob(ws.dataDir, job_id)
    assert.equal(job.state, 'MODELING')
    assert.equal(job.error, null)
    assert.equal(job.plan.plan_id, 'fan-1')

    // 没有被中止的失败（这里是网关返回 500）照旧记成 FAILED
    const broken = await withFakeGateway([new Response('boom', { status: 500 })], () => plan.execute({ job_id, replan: true }, {}))
    assert.equal(broken.ok, false)
    assert.equal((await loadJob(ws.dataDir, job_id)).state, 'FAILED')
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
