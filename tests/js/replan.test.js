// 重新规划：新旧计划的差异、被替换计划的存档，以及“最终计划的修复次数”和“整个任务的重试”分开显示。
// 对应《纯文字 CAD 端到端验收问题记录》的问题 3：重新规划悄悄换了装配部件和校验期望，repairs 清零后首次失败也看不见了。
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createJob, loadJob, updateJob } from '../../lib/jobs.js'
import { diffPlans, planFacts, checkPlan } from '../../lib/contracts.js'
import { archivePlan, repairsTotal, earlierPlans, MAX_PLAN_HISTORY } from '../../lib/progress.js'
import { makeCreatePlan, makeJobStatus, statusText, planText } from '../../lib/tools.js'
import { FAKE_ENV, makeFetch, GOOD_SCENE, GOOD_PLAN, FAN_REQUEST } from './helpers/fake-kimi.js'
import { FakeFreecad } from './helpers/fake-freecad.js'

const DOC = 'Turbo'

const prim = (id, name, extra = {}) => ({
  step_id: `make_${name}`, tool: 'cad_create_primitive', component_id: id,
  arguments: { document: DOC, component_name: name, primitive_type: 'cylinder', parameters: { radius: 10, height: 10 }, ...extra },
})

// 首次计划：9 个直接部件，含独立轮毂。compound 装配的实体数按阵列展开推算（normalizePlan 会校正），所以这里直接写推算值：8 个图元 + 12 片叶片 = 20
function firstPlan() {
  const parts = ['Casing', 'NoseCone', 'Shaft', 'FanHub', 'FanBladePattern', 'Compressor', 'Combustor', 'Turbine', 'TailCone']
  return {
    plan_id: 'p1', machine_type: 'simplified_turbofan_engine', units: 'mm',
    steps: [
      { step_id: 'doc', tool: 'cad_create_document', arguments: { document: DOC } },
      prim('Casing', 'Casing'), prim('NoseCone', 'NoseCone'), prim('Shaft', 'Shaft'), prim('FanHub', 'FanHub'),
      { step_id: 'blade', tool: 'cad_create_blade', component_id: 'FanBlade', arguments: { document: DOC, component_name: 'FanBlade', hub_radius: 10, tip_radius: 65, root_chord: 20, tip_chord: 14, thickness_ratio: 0.1, twist_deg: 25 } },
      { step_id: 'fan', tool: 'cad_create_pattern', component_id: 'FanBlade', arguments: { document: DOC, component_name: 'FanBladePattern', source_component: 'FanBlade', count: 12 } },
      prim('Compressor', 'Compressor'), prim('Combustor', 'Combustor'), prim('Turbine', 'Turbine'), prim('TailCone', 'TailCone'),
      { step_id: 'asm', tool: 'cad_assemble', arguments: { document: DOC, assembly_name: 'Asm', components: parts, mode: 'compound' } },
      { step_id: 'val', tool: 'cad_validate', arguments: { document: DOC, component_name: 'Asm', expect_solids: 20, expect_bbox_diameter_mm: 140, expect_length_mm: 300, bbox_tolerance_ratio: 0.02, expect_within: { container: ['Casing'], components: ['NoseCone', 'FanHub', 'FanBladePattern', 'Compressor', 'Combustor', 'Turbine', 'TailCone'] } }, depends_on: ['asm'] },
      { step_id: 'exp', tool: 'cad_export', arguments: { document: DOC, component_name: 'Asm', formats: ['FCStd', 'STEP'] }, depends_on: ['val'] },
    ],
    validation: { expect_solids: 20, expect_bbox_diameter_mm: 140, expect_length_mm: 300, bbox_tolerance_ratio: 0.02, expect_within: { container: ['Casing'], components: ['NoseCone', 'FanHub', 'FanBladePattern', 'Compressor', 'Combustor', 'Turbine', 'TailCone'] } },
    exports: ['FCStd', 'STEP'],
  }
}

// 重新规划后的计划：没有独立轮毂，机匣改名为 CasingPattern，实体数期望 19，包含检查少了 FanHub
function secondPlan() {
  const plan = structuredClone(firstPlan())
  plan.plan_id = 'p2'
  plan.steps = plan.steps.filter((s) => s.step_id !== 'make_FanHub')
  const casing = plan.steps.find((s) => s.step_id === 'make_Casing')
  casing.arguments.component_name = 'CasingPattern'
  const asm = plan.steps.find((s) => s.step_id === 'asm')
  asm.arguments.components = ['CasingPattern', 'NoseCone', 'Shaft', 'FanBladePattern', 'Compressor', 'Combustor', 'Turbine', 'TailCone']
  const within = { container: ['CasingPattern'], components: ['NoseCone', 'FanBladePattern', 'Compressor', 'Combustor', 'Turbine', 'TailCone'] }
  for (const v of [plan.validation, plan.steps.find((s) => s.step_id === 'val').arguments]) Object.assign(v, { expect_solids: 19, expect_within: within })
  return plan
}

test('diffPlans：部件减少、实体数期望变化、包含检查的部件和容器变化都能列出来', () => {
  const lines = diffPlans(firstPlan(), secondPlan())
  assert.deepEqual(lines, [
    '装配部件 9 -> 8 个：减少 FanHub',
    '实体数期望：20 -> 19',
    '包含检查的部件 7 -> 6 个：减少 FanHub',
  ])
  assert.deepEqual(checkPlan(secondPlan()).errors, [])
})

test('diffPlans：同一个部件只是换了名字不算增删，容器换名也按场景组件 id 对应', () => {
  const next = structuredClone(firstPlan())
  // 阵列改名，场景组件 id 不变
  next.steps.find((s) => s.step_id === 'fan').arguments.component_name = 'FanRing'
  next.steps.find((s) => s.step_id === 'asm').arguments.components[4] = 'FanRing'
  next.steps.find((s) => s.step_id === 'val').arguments.expect_within.components[2] = 'FanRing'
  assert.deepEqual(diffPlans(firstPlan(), next), [])
})

test('diffPlans：没有 component_id 的部件按名字对比；阵列没写 component_id 时沿用源组件的 id', () => {
  const before = firstPlan()
  before.steps.find((s) => s.step_id === 'fan').component_id = undefined // 阵列没写 id，沿用 FanBlade
  const after = structuredClone(before)
  after.steps.find((s) => s.step_id === 'fan').arguments.component_name = 'FanRing'
  after.steps.find((s) => s.step_id === 'asm').arguments.components[4] = 'FanRing'
  after.steps.find((s) => s.step_id === 'val').arguments.expect_within.components[2] = 'FanRing'
  assert.deepEqual(diffPlans(before, after), [])

  const renamedNoId = structuredClone(before)
  renamedNoId.steps.find((s) => s.step_id === 'asm').arguments.components.push('Extra')
  assert.deepEqual(diffPlans(before, renamedNoId), ['装配部件 9 -> 10 个：增加 Extra'])
})

test('diffPlans：校验条件被取消或新增，外径、总长、容差的变化都列出', () => {
  const before = firstPlan()
  const after = structuredClone(before)
  const val = after.steps.find((s) => s.step_id === 'val').arguments
  delete val.expect_within
  delete val.expect_length_mm
  val.expect_bbox_diameter_mm = 130
  val.bbox_tolerance_ratio = 0.05
  delete after.validation.expect_within
  delete after.validation.expect_length_mm
  after.validation.expect_bbox_diameter_mm = 130
  after.validation.bbox_tolerance_ratio = 0.05
  const lines = diffPlans(before, after)
  assert.ok(lines.includes('外径期望（mm）：140 -> 130'))
  assert.ok(lines.includes('总长期望（mm）：300 -> 未设'))
  assert.ok(lines.includes('容差比例：0.02 -> 0.05'))
  assert.ok(lines.includes('包含检查：新计划取消了'))
  assert.deepEqual(diffPlans(after, before).filter((l) => l.startsWith('包含检查')), ['包含检查：新计划新增'])
})

test('diffPlans：同样的计划没有差异；校验步骤的参数优先于计划级 validation', () => {
  assert.deepEqual(diffPlans(firstPlan(), firstPlan()), [])
  const plan = firstPlan()
  plan.validation.expect_solids = 99 // 计划级和步骤不一致：步骤参数才是实际执行的
  assert.equal(planFacts(plan).validation.expect_solids, 20)
})

test('archivePlan：记下计划 ID、失败的步骤和错误、修复次数和方案、装配部件、校验期望', () => {
  const job = {
    plan: firstPlan(), plan_at: '2026-11-28T11:00:00.000Z', state: 'FAILED', repairs: 1, error: '步骤 val 失败',
    progress: { doc: { status: 'COMPLETED' }, val: { status: 'FAILED', error: '几何检查未通过：FanBladePattern 在 Casing 之外' } },
    repair_log: [{ step_id: 'val', diagnosis: '风扇太大', strategy: 'parameter', actions: [] }],
  }
  const a = archivePlan(job, '2026-11-28T11:30:00.000Z')
  assert.equal(a.plan_id, 'p1')
  assert.equal(a.repairs, 1)
  assert.deepEqual(a.failures, [{ step_id: 'val', error: '几何检查未通过：FanBladePattern 在 Casing 之外' }])
  assert.equal(a.parts.length, 9)
  assert.equal(a.validation.expect_solids, 20)
  assert.equal(a.repair_log[0].diagnosis, '风扇太大')
  assert.equal(a.replaced_at, '2026-11-28T11:30:00.000Z')
})

test('repairsTotal 和 earlierPlans：整个任务的修复次数是当前计划加被替换计划的', () => {
  const job = { repairs: 1, plan_history: [{ plan_id: 'a', repairs: 2, failures: [{ step_id: 'val', error: 'x' }], parts: [1, 2] }, { plan_id: 'b', repairs: 0, failures: [], error: 'y', parts: [] }] }
  assert.equal(repairsTotal(job), 3)
  assert.deepEqual(earlierPlans(job), [
    { plan_id: 'a', repairs: 2, failed_step: 'val', error: 'x', parts: 2 },
    { plan_id: 'b', repairs: 0, failed_step: null, error: 'y', parts: 0 },
  ])
  assert.equal(repairsTotal({ repairs: 1 }), 1)
  assert.deepEqual(earlierPlans({}), [])
})

// ---------------------------------------------------------------- 经过 cad_create_plan 的完整流程

async function withGateway(answers, run) {
  const { fetchImpl, calls } = makeFetch(answers)
  const oldFetch = globalThis.fetch
  const saved = Object.fromEntries(Object.keys(FAKE_ENV).map((k) => [k, process.env[k]]))
  Object.assign(process.env, FAKE_ENV)
  globalThis.fetch = fetchImpl
  try {
    return await run(calls)
  } finally {
    globalThis.fetch = oldFetch
    for (const [k, v] of Object.entries(saved)) (v === undefined ? delete process.env[k] : (process.env[k] = v))
  }
}

async function setup({ withPlan = true } = {}) {
  const dataDir = await mkdtemp(join(tmpdir(), 'aicad-data-'))
  const fc = await FakeFreecad.create()
  const job = await createJob(dataDir, { request: FAN_REQUEST })
  await updateJob(dataDir, job.job_id, {}, { state: 'ANALYZING' })
  // 估算的尺寸经用户确认之后，Scene 里是 user_input，任务里留着确认记录（cad_create_plan 会拿它重新校验 Scene）
  const confirmation = { component_id: 'Shaft', name: 'diameter', value: 120, at: new Date(fc.clock * 1000 - 9000).toISOString() }
  const scene = structuredClone(GOOD_SCENE)
  Object.assign(scene.dimensions.find((d) => d.component_id === 'Shaft' && d.name === 'diameter'), { value: 120, source: 'user_input' })
  await updateJob(dataDir, job.job_id, { scene, confirmations: [confirmation] }, { state: 'PLANNING' })
  if (withPlan) await updateJob(dataDir, job.job_id, { plan: firstPlan(), plan_at: new Date(fc.clock * 1000 - 5000).toISOString() }, { state: 'MODELING' })
  return { dataDir, fc, jobId: job.job_id, load: () => loadJob(dataDir, job.job_id), cleanup: () => Promise.all([rm(dataDir, { recursive: true, force: true }), fc.cleanup()]) }
}

// 让 cad_create_plan 返回 secondPlan：Scene 里没有这些组件，所以直接用假网关给出计划
const replan = (t, plan) => withGateway([JSON.stringify(plan)], () => makeCreatePlan({ dataDir: t.dataDir }).execute({ job_id: t.jobId, replan: true }, {}))

test('重新规划：失败任务的首次失败存档，当前计划的修复次数清零，整个任务的数字另算，并列出部件和校验的变化', async () => {
  const t = await setup()
  try {
    // 首次计划：校验失败，已用掉一次修复
    await updateJob(t.dataDir, t.jobId, {
      progress: { val: { status: 'FAILED', attempts: 1, error: '几何检查未通过：FanBladePattern 在 Casing 之外' } },
      repairs: 1,
      repair_log: [{ at: '2026-11-28T11:10:00.000Z', step_id: 'val', diagnosis: '风扇超出机匣', strategy: 'parameter', can_auto_repair: true, needs_user: true, actions: [], retry_step: null }],
      error: '步骤 val（cad_validate）失败：几何检查未通过',
    }, { state: 'FAILED' })

    const r = await replan(t, secondPlan())
    assert.equal(r.ok, true, r.error)
    assert.deepEqual(r.changes, ['装配部件 9 -> 8 个：减少 FanHub', '实体数期望：20 -> 19', '包含检查的部件 7 -> 6 个：减少 FanHub'])

    const job = await t.load()
    assert.equal(job.plan.plan_id, 'p2')
    assert.equal(job.repairs, 0, '当前计划的修复次数清零')
    assert.deepEqual(job.repair_log, [])
    assert.equal(job.plan_history.length, 1)
    const old = job.plan_history[0]
    assert.equal(old.plan_id, 'p1')
    assert.equal(old.repairs, 1)
    assert.deepEqual(old.failures, [{ step_id: 'val', error: '几何检查未通过：FanBladePattern 在 Casing 之外' }])
    assert.equal(old.parts.length, 9)
    assert.equal(old.validation.expect_solids, 20)
    assert.equal(old.repair_log[0].diagnosis, '风扇超出机匣')

    // 给主模型的文本要带差异，让它如实转告用户
    const text = makeCreatePlan({ dataDir: t.dataDir }).output.render({}, r)[0].text
    assert.match(text, /与上一份计划相比的变化/)
    assert.match(text, /减少 FanHub/)
    assert.match(text, /实体数期望：20 -> 19/)

    // 任务摘要：最终计划 0 次修复，整个任务重新规划 1 次、累计修复 1 次，并写出被替换计划的失败
    const status = await makeJobStatus({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId })
    assert.equal(status.repairs, 0)
    assert.equal(status.replans, 1)
    assert.equal(status.repairs_total, 1)
    assert.deepEqual(status.earlier_plans, [{ plan_id: 'p1', repairs: 1, failed_step: 'val', error: '几何检查未通过：FanBladePattern 在 Casing 之外', parts: 9 }])
    const statusLine = statusText({ ok: true, ...status })
    assert.match(statusLine, /整个任务重新规划过 1 次，累计自动修复 1 次/)
    assert.match(statusLine, /p1：val 失败，几何检查未通过：FanBladePattern 在 Casing 之外（修复 1 次，装配 9 个部件）/)
    assert.match(statusLine, /修复次数 0\/3（仅当前计划）/)
  } finally {
    await t.cleanup()
  }
})

test('重新规划：计划没有变化时不返回 changes，但被替换的计划仍存档', async () => {
  const t = await setup()
  try {
    const same = await replan(t, firstPlan())
    assert.equal(same.ok, true, same.error)
    assert.equal(same.changes, undefined)
    assert.equal(makeCreatePlan({ dataDir: t.dataDir }).output.render({}, same)[0].text.includes('与上一份计划相比'), false)
    assert.equal((await t.load()).plan_history.length, 1)
  } finally {
    await t.cleanup()
  }
})

test('第一次规划：没有旧计划，不存档、没有 changes，状态文本不提重新规划', async () => {
  const t = await setup({ withPlan: false })
  try {
    assert.equal((await t.load()).plan, null)
    const first = await withGateway([JSON.stringify(firstPlan())], () => makeCreatePlan({ dataDir: t.dataDir }).execute({ job_id: t.jobId }, {}))
    assert.equal(first.ok, true, first.error)
    assert.equal(first.changes, undefined)
    const job = await t.load()
    assert.deepEqual(job.plan_history, [])
    const status = await makeJobStatus({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId })
    assert.equal(status.replans, 0)
    assert.equal(status.repairs_total, 0)
    assert.deepEqual(status.earlier_plans, [])
    assert.doesNotMatch(statusText({ ok: true, ...status }), /重新规划过/)
    assert.match(statusText({ ok: true, ...status }), /修复次数 0\/3（仅当前计划）/)
  } finally {
    await t.cleanup()
  }
})

test('重新规划：旧计划存档只保留最近 MAX_PLAN_HISTORY 份', async () => {
  const t = await setup()
  try {
    for (let i = 0; i < MAX_PLAN_HISTORY + 2; i++) {
      const plan = structuredClone(secondPlan())
      plan.plan_id = `round-${i}`
      const r = await replan(t, plan)
      assert.equal(r.ok, true, r.error)
    }
    const job = await t.load()
    assert.equal(job.plan_history.length, MAX_PLAN_HISTORY)
    assert.equal(job.plan_history.at(-1).plan_id, `round-${MAX_PLAN_HISTORY}`)
    assert.equal(job.plan_history[0].plan_id, 'round-1', '最早的两份被丢弃：p1 和 round-0')
  } finally {
    await t.cleanup()
  }
})

test('旧任务记录没有 plan_history 字段也能读取和重新规划', async () => {
  const t = await setup()
  try {
    const { readFile, writeFile } = await import('node:fs/promises')
    const path = join(t.dataDir, 'jobs', t.jobId, 'job.json')
    const raw = JSON.parse(await readFile(path, 'utf8'))
    delete raw.plan_history
    await writeFile(path, JSON.stringify(raw))
    assert.deepEqual((await t.load()).plan_history, [])
    const r = await replan(t, secondPlan())
    assert.equal(r.ok, true, r.error)
    assert.equal((await t.load()).plan_history.length, 1)
  } finally {
    await t.cleanup()
  }
})

test('planText：有变化时列在步骤之前，没有时不出现', () => {
  const plan = secondPlan()
  const withChanges = planText({ job_id: 'job-000000000000', plan, notes: [], changes: ['装配部件 9 -> 8 个：减少 FanHub'] })
  assert.match(withChanges, /与上一份计划相比的变化.*减少 FanHub/)
  assert.ok(withChanges.indexOf('与上一份计划相比') < withChanges.indexOf('步骤（按顺序执行'))
  assert.doesNotMatch(planText({ job_id: 'job-000000000000', plan, notes: [] }), /与上一份计划相比/)
})
