// 预览自评闸门、计划规范化、新工具的契约：这些行为决定“完成”是否可信，所以单独成文件。
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { FakeFreecad } from './helpers/fake-freecad.js'
import { FAKE_ENV, makeFetch, GOOD_SCENE, GOOD_PLAN, FAN_REQUEST, PNG_BYTES } from './helpers/fake-kimi.js'
import { createJob, updateJob, loadJob, statePath } from '../../lib/jobs.js'
import { syncJob, reviewGate, deriveProgress } from '../../lib/progress.js'
import { checkPlan, checkRepair, normalizePlan, componentNamesById, expectedSolids, expectedPartSolids } from '../../lib/contracts.js'
import { validate } from '../../lib/schema.js'
import { makeReviewPreview, makeReviewDecision, makeJobStatus, statusText, planText } from '../../lib/tools.js'
import { buildResult } from '../../lib/result.js'
import { readRecords } from '../../lib/freecad-store.js'

const DOC = 'Gate'

// 新计划的顺序：建模、预览、校验、导出
const PLAN = {
  ...GOOD_PLAN,
  steps: [
    { step_id: 's1', tool: 'cad_create_document', arguments: { document: DOC } },
    { step_id: 's2', tool: 'cad_create_primitive', arguments: { document: DOC, component_name: 'Hub', primitive_type: 'cylinder', parameters: { radius: 250, height: 120 } }, depends_on: ['s1'] },
    { step_id: 's3', tool: 'cad_render_preview', arguments: { document: DOC }, depends_on: ['s2'] },
    { step_id: 's4', tool: 'cad_validate', arguments: { document: DOC, expect_solids: 1 }, depends_on: ['s3'] },
    { step_id: 's5', tool: 'cad_export', arguments: { document: DOC, formats: ['FCStd', 'STEP', 'STL', 'GLB'] }, depends_on: ['s4'] },
  ],
}
const GOOD_REVIEW = { matches: true, confidence: 0.8, observations: ['一个轮毂'], issues: [] }
const BAD_REVIEW = { matches: false, confidence: 0.9, observations: ['机匣挡住了内部'], issues: [{ view: 'all', severity: 'major', description: '机匣完全封闭，看不到内部结构' }] }

async function setup({ gate = true } = {}) {
  const dataDir = await mkdtemp(join(tmpdir(), 'aicad-gate-'))
  const fc = await FakeFreecad.create()
  const job = await createJob(dataDir, { request: FAN_REQUEST })
  await updateJob(dataDir, job.job_id, {}, { state: 'ANALYZING' })
  await updateJob(dataDir, job.job_id, { scene: structuredClone(GOOD_SCENE) }, { state: 'PLANNING' })
  await updateJob(dataDir, job.job_id, { plan: PLAN, plan_at: new Date(fc.clock * 1000 - 5000).toISOString(), review_gate: gate }, { state: 'MODELING' })
  const t = {
    dataDir, fc, jobId: job.job_id,
    sync: () => syncJob(dataDir, fc.root, job.job_id),
    load: () => loadJob(dataDir, job.job_id),
    cleanup: () => Promise.all([rm(dataDir, { recursive: true, force: true }), fc.cleanup()]),
    status: () => makeJobStatus({ dataDir, fcDir: fc.root }).execute({ job_id: job.job_id }),
    review: () => makeReviewPreview({ dataDir, fcDir: fc.root }),
    decide: (args) => makeReviewDecision({ dataDir, fcDir: fc.root }).execute({ job_id: job.job_id, ...args }),
  }
  return t
}

async function render(t, views = ['iso', 'top']) {
  const files = []
  for (const view of views) {
    const path = join(t.fc.root, 'models', 'previews', `${DOC}_${view}.png`)
    await writeFile(path, PNG_BYTES)
    files.push({ view, path })
  }
  return t.fc.done('cad_render_preview', PLAN.steps[2].arguments, { files })
}

async function build(t) {
  await t.fc.doneStep(PLAN.steps[0])
  await t.fc.doneStep(PLAN.steps[1])
  return render(t)
}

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

const validateOk = (t) => t.fc.done('cad_validate', PLAN.steps[3].arguments, { passed: true, failures: [], valid: true, solids: 1, volume_mm3: 1, bbox_mm: { x: 1, y: 1, z: 1 } })
const exportOk = (t) => t.fc.done('cad_export', PLAN.steps[4].arguments, { files: [] })

// ---------------------------------------------------------------- 状态机

test('statePath：REVIEWING 只在目标或起点是它时才出现，旧任务的历史不会多出没发生过的状态', () => {
  assert.deepEqual(statePath('MODELING', 'COMPLETED'), ['VALIDATING', 'EXPORTING', 'COMPLETED'])
  assert.deepEqual(statePath('VALIDATING', 'REVIEWING'), ['REVIEWING'])
  assert.deepEqual(statePath('REVIEWING', 'EXPORTING'), ['EXPORTING'])
  assert.deepEqual(statePath('REVIEWING', 'COMPLETED'), ['COMPLETED'])
  assert.deepEqual(statePath('EXPORTING', 'REVIEWING'), ['REVIEWING'])
  assert.deepEqual(statePath('COMPLETED', 'REVIEWING'), ['REVIEWING'])
})

// ---------------------------------------------------------------- 闸门

test('闸门：校验通过后还没评过预览，任务停在 REVIEWING，不会进入导出或完成', async () => {
  const t = await setup()
  try {
    await build(t)
    await validateOk(t)
    const r = await t.sync()
    assert.equal(r.job.state, 'REVIEWING')
    assert.equal(reviewGate(r.job, r.derived.rows).status, 'not_reviewed')
    const status = await t.status()
    assert.match(status.hint, /cad_review_preview/)
    assert.match(status.hint, /不要导出/)
    assert.equal(status.review.open, false)
  } finally {
    await t.cleanup()
  }
})

test('闸门：自评通过就放行，导出完成后才是 COMPLETED', async () => {
  const t = await setup()
  try {
    await build(t)
    await validateOk(t)
    const out = await withGateway([JSON.stringify(GOOD_REVIEW)], () => t.review().execute({ job_id: t.jobId }, {}))
    assert.equal(out.ok, true, out.error)
    assert.equal(out.gate, 'passed')
    assert.equal(out.state, 'EXPORTING', '放行后任务进入导出阶段')
    assert.match(t.review().output.render({}, out)[0].text, /可以导出/)
    await exportOk(t)
    assert.equal((await t.sync()).job.state, 'COMPLETED')
  } finally {
    await t.cleanup()
  }
})

test('闸门：自评发现严重问题，任务停在 REVIEWING，提示问用户，导出之后也不会变成 COMPLETED', async () => {
  const t = await setup()
  try {
    await build(t)
    await validateOk(t)
    const out = await withGateway([JSON.stringify(BAD_REVIEW)], () => t.review().execute({ job_id: t.jobId }, {}))
    assert.equal(out.gate, 'blocked')
    assert.equal(out.state, 'REVIEWING')
    const text = t.review().output.render({}, out)[0].text
    assert.match(text, /机匣完全封闭/)
    assert.match(text, /已暂停导出/)
    assert.match(text, /cad_review_decision/)
    // 主模型无视提示照样导出：任务仍然不是 COMPLETED，并且有警告
    await exportOk(t)
    const r = await t.sync()
    assert.equal(r.job.state, 'REVIEWING')
    assert.match(statusText({ ok: true, ...(await t.status()) }), /预览自评闸门：blocked/)
  } finally {
    await t.cleanup()
  }
})

test('决定：用户接受问题后放行，状态走到完成，汇报提示里要求写明问题', async () => {
  const t = await setup()
  try {
    await build(t)
    await validateOk(t)
    await withGateway([JSON.stringify(BAD_REVIEW)], () => t.review().execute({ job_id: t.jobId }, {}))
    const decided = await t.decide({ decision: 'accepted', note: '先这样，继续导出' })
    assert.equal(decided.ok, true, decided.error)
    assert.equal(decided.state, 'EXPORTING')
    await exportOk(t)
    const r = await t.sync()
    assert.equal(r.job.state, 'COMPLETED')
    const status = await t.status()
    assert.equal(status.review.status, 'accepted')
    assert.match(status.hint, /用户接受|汇报时要写明/)
    assert.equal((await t.load()).review_decision.note, '先这样，继续导出')
  } finally {
    await t.cleanup()
  }
})

test('决定：没有被拦住就不能决定；还没自评时不能 accepted；accepted 必须有自评的问题可接受', async () => {
  const t = await setup()
  try {
    await build(t)
    await validateOk(t)
    const early = await t.decide({ decision: 'accepted' })
    assert.equal(early.ok, false)
    assert.match(early.error, /先调用 cad_review_preview/)
    await withGateway([JSON.stringify(GOOD_REVIEW)], () => t.review().execute({ job_id: t.jobId }, {}))
    const open = await t.decide({ decision: 'accepted' })
    assert.equal(open.ok, false)
    assert.match(open.error, /不需要决定/)
  } finally {
    await t.cleanup()
  }
})

test('决定：只对那一次预览有效，重新渲染后作废，要重新评', async () => {
  const t = await setup()
  try {
    await build(t)
    await validateOk(t)
    await withGateway([JSON.stringify(BAD_REVIEW)], () => t.review().execute({ job_id: t.jobId }, {}))
    await t.decide({ decision: 'accepted' })
    assert.equal((await t.sync()).job.state, 'EXPORTING')
    await render(t) // 重新渲染：新的 FreeCAD 任务
    const r = await t.sync()
    assert.equal(reviewGate(r.job, r.derived.rows).status, 'not_reviewed', '决定绑定在旧渲染上，换了渲染就不算数')
    assert.equal(r.job.state, 'REVIEWING', '重新渲染不改几何，校验仍然有效；只是预览要重新评，所以回到等自评')
  } finally {
    await t.cleanup()
  }
})

test('决定：渲染一直失败时，用户可以决定跳过，没有预览才能 skipped', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    await t.fc.doneStep(PLAN.steps[1])
    await t.fc.fail('cad_render_preview', PLAN.steps[2].arguments, '渲染失败')
    await validateOk(t)
    const r = await t.sync()
    assert.equal(r.job.state, 'REVIEWING')
    assert.equal(reviewGate(r.job, r.derived.rows).status, 'no_render')
    assert.match((await t.status()).hint, /渲染/)
    const accepted = await t.decide({ decision: 'accepted' })
    assert.equal(accepted.ok, false, '没有自评，不能“接受问题”')
    const skipped = await t.decide({ decision: 'skipped', note: '渲染有问题，不看了' })
    assert.equal(skipped.ok, true, skipped.error)
    assert.equal(skipped.state, 'EXPORTING')
    await exportOk(t)
    assert.equal((await t.sync()).job.state, 'COMPLETED')
    assert.equal((await t.status()).review.status, 'skipped')
  } finally {
    await t.cleanup()
  }
})

test('闸门：导出之后才发现预览有问题（先导出再自评），任务回到 REVIEWING，并警告导出绕过了检查', async () => {
  const t = await setup()
  try {
    // 假 FreeCAD 的时钟默认比真实时间超前几秒，这里整体放到一分钟前，让导出明确早于后面的自评
    t.fc.clock = Date.now() / 1000 - 60
    await updateJob(t.dataDir, t.jobId, { plan_at: new Date(t.fc.clock * 1000 - 5000).toISOString() })
    await build(t)
    await validateOk(t)
    await exportOk(t) // 绕过闸门直接导出
    let r = await t.sync()
    assert.equal(r.job.state, 'REVIEWING', '没评过就不能算完成')
    await withGateway([JSON.stringify(GOOD_REVIEW)], () => t.review().execute({ job_id: t.jobId }, {}))
    r = await t.sync()
    assert.equal(r.job.state, 'COMPLETED')
    assert.ok((await t.status()).warnings.some((w) => w.includes('导出发生在预览自评放行之前')))
  } finally {
    await t.cleanup()
  }
})

test('闸门：模型在预览之后又改了，预览作废，回到建模，重新来过', async () => {
  const t = await setup()
  try {
    await build(t)
    await validateOk(t)
    await withGateway([JSON.stringify(GOOD_REVIEW)], () => t.review().execute({ job_id: t.jobId }, {}))
    await t.fc.done('cad_move_component', { document: DOC, component_names: ['Hub'], offset: { z: 5 } }, {})
    const r = await t.sync()
    assert.equal(r.job.state, 'VALIDATING')
    assert.equal(reviewGate(r.job, r.derived.rows).status, 'no_render', '预览已过时')
  } finally {
    await t.cleanup()
  }
})

test('旧任务（没有启用闸门）完全不受影响：校验、导出、完成照旧', async () => {
  const t = await setup({ gate: false })
  try {
    await build(t)
    await validateOk(t)
    await exportOk(t)
    const r = await t.sync()
    assert.equal(r.job.state, 'COMPLETED')
    assert.equal(reviewGate(r.job, r.derived.rows).status, 'off')
    assert.ok(!r.job.history.some((h) => h.state === 'REVIEWING'))
    assert.equal((await t.status()).review, null)
  } finally {
    await t.cleanup()
  }
})

// ---------------------------------------------------------------- 批量取消的记录

test('CANCELLED 的记录不属于任何步骤，也不算追加的任务：步骤保持待做', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    const failed = await t.fc.fail('cad_create_primitive', PLAN.steps[1].arguments, '参数不合格')
    const tick = t.fc.tick()
    await t.fc.write('results', { job_id: t.fc.id(), tool: 'cad_render_preview', state: 'CANCELLED', arguments: PLAN.steps[2].arguments, result: null, error: '同一批里第 2 步失败', submitted_at: tick, started_at: null, finished_at: tick + 1 })
    const r = await t.sync()
    const rows = Object.fromEntries(r.derived.rows.map((x) => [x.step_id, x.status]))
    assert.equal(rows.s2, 'FAILED')
    assert.equal(rows.s3, 'PENDING', '被取消的步骤没执行过')
    assert.equal(r.derived.extra.length, 0)
    assert.ok(failed)
  } finally {
    await t.cleanup()
  }
})

// ---------------------------------------------------------------- 计划规范化

const TURBO_SCENE = {
  machine_type: 'simplified_turbofan_engine',
  components: ['IntakeCone', 'FanHub', 'Shaft', 'Casing'].map((id) => ({ id, name: id, geometry_type: 'cylinder' })),
  dimensions: [{ component_id: 'assembly', name: 'overall_length', value: 1500, unit: 'mm', source: 'user_input', confidence: 1 }],
  relations: [{ type: 'contains', from: 'Casing', to: 'FanHub' }, { type: 'contains', from: 'Casing', to: 'Shaft' }],
  assumptions: [], unknowns: [],
}
const prim = (id, name, z, extra = {}) => ({
  step_id: `make_${name}`, tool: 'cad_create_primitive', component_id: id,
  arguments: { document: 'E', component_name: name, primitive_type: 'cylinder', parameters: { radius: 10, height: 10 }, position: { z }, ...extra },
})
const TURBO_PLAN = {
  plan_id: 'p', machine_type: 'simplified_turbofan_engine', units: 'mm',
  steps: [
    { step_id: 'doc', tool: 'cad_create_document', arguments: { document: 'E' } },
    prim('IntakeCone', 'IntakeCone', -10), prim('FanHub', 'FanHub', 0), prim('Shaft', 'Shaft', 0), prim('Casing', 'Casing', 0),
    { step_id: 'asm', tool: 'cad_assemble', arguments: { document: 'E', assembly_name: 'Asm', components: ['IntakeCone', 'FanHub', 'Shaft', 'Casing'], mode: 'compound' } },
    { step_id: 'val', tool: 'cad_validate', arguments: { document: 'E', component_name: 'Asm', expect_solids: 4, expect_bbox_diameter_mm: 20, bbox_tolerance_ratio: 0.02 }, depends_on: ['asm'] },
    { step_id: 'exp', tool: 'cad_export', arguments: { document: 'E', component_name: 'Asm', formats: ['FCStd', 'STEP'] }, depends_on: ['val'] },
  ],
  validation: { expect_solids: 4, expect_bbox_diameter_mm: 20, bbox_tolerance_ratio: 0.02 },
  exports: ['FCStd', 'STEP'],
}

test('规范化：按 Scene 补总长和包含检查，校验步骤的参数同步更新，结果仍通过计划校验', () => {
  const { plan, notes } = normalizePlan(TURBO_PLAN, TURBO_SCENE)
  assert.equal(plan.validation.expect_length_mm, 1500)
  assert.deepEqual(plan.validation.expect_within, { container: ['Casing'], components: ['FanHub', 'Shaft'] })
  const val = plan.steps.find((s) => s.tool === 'cad_validate')
  assert.equal(val.arguments.expect_length_mm, 1500)
  assert.deepEqual(val.arguments.expect_within, plan.validation.expect_within)
  assert.equal(notes.length >= 3, true)
  assert.deepEqual(checkPlan(plan).errors, [])
})

// 复现真实任务：compound 装配 3 个组件，其中一个是 24 片叶片的阵列。Kimi 把 expect_solids 写成组件个数 3，真实实体数是 1 + 24 + 1
const PATTERN_PLAN = {
  plan_id: 'p', machine_type: 'simplified_turbofan_engine', units: 'mm',
  steps: [
    { step_id: 'doc', tool: 'cad_create_document', arguments: { document: 'E' } },
    { step_id: 'hub', tool: 'cad_create_primitive', component_id: 'FanHub', arguments: { document: 'E', component_name: 'FanHub', primitive_type: 'cylinder', parameters: { radius: 10, height: 10 } } },
    { step_id: 'blade', tool: 'cad_create_blade', arguments: { document: 'E', component_name: 'Blade', hub_radius: 10, tip_radius: 50, root_chord: 5, tip_chord: 3, thickness_ratio: 0.12, twist_deg: 20 } },
    { step_id: 'blades', tool: 'cad_create_pattern', arguments: { document: 'E', source_component: 'Blade', count: 24, component_name: 'Blades' } },
    { step_id: 'shaft', tool: 'cad_create_primitive', component_id: 'Shaft', arguments: { document: 'E', component_name: 'Shaft', primitive_type: 'cylinder', parameters: { radius: 3, height: 40 } } },
    { step_id: 'asm', tool: 'cad_assemble', arguments: { document: 'E', assembly_name: 'Asm', components: ['FanHub', 'Blades', 'Shaft'], mode: 'compound' } },
    { step_id: 'val', tool: 'cad_validate', arguments: { document: 'E', component_name: 'Asm', expect_solids: 3, expect_bbox_diameter_mm: 100, bbox_tolerance_ratio: 0.02 }, depends_on: ['asm'] },
    { step_id: 'exp', tool: 'cad_export', arguments: { document: 'E', component_name: 'Asm', formats: ['FCStd'] }, depends_on: ['val'] },
  ],
  validation: { expect_solids: 3, expect_bbox_diameter_mm: 100, bbox_tolerance_ratio: 0.02 },
  exports: ['FCStd'],
}

test('expectedSolids：阵列按 count 乘源组件展开，compound 装配取各组件之和', () => {
  const upto = (id) => PATTERN_PLAN.steps.slice(0, PATTERN_PLAN.steps.findIndex((s) => s.step_id === id))
  assert.equal(expectedSolids(upto('val'), 'Asm'), 26)
  assert.equal(expectedSolids(upto('val')), 26, '不写 component_name 时取最后创建的组件')
  assert.equal(expectedSolids(upto('val'), 'Blades'), 24)
  assert.equal(expectedSolids(upto('val'), 'FanHub'), 1)
  // 线性阵列的默认名是 <源>_LinearPattern，阵列的阵列逐层相乘
  const stages = [
    { tool: 'cad_create_primitive', arguments: { component_name: 'Seg' } },
    { tool: 'cad_create_linear_pattern', arguments: { source_component: 'Seg', count: 4, spacing_mm: 1 } },
    { tool: 'cad_create_pattern', arguments: { source_component: 'Seg_LinearPattern', count: 3, component_name: 'Ring' } },
  ]
  assert.equal(expectedSolids(stages, 'Ring'), 12)
})

test('expectedPartSolids：装配体按部件给出实体数，阵列按展开后算；目标不是装配体返回 undefined', () => {
  const upto = (id) => PATTERN_PLAN.steps.slice(0, PATTERN_PLAN.steps.findIndex((s) => s.step_id === id))
  assert.deepEqual(expectedPartSolids(upto('val'), 'Asm'), { FanHub: 1, Blades: 24, Shaft: 1 })
  assert.deepEqual(expectedPartSolids(upto('val')), { FanHub: 1, Blades: 24, Shaft: 1 }, '不写 component_name 时取最后创建的组件')
  assert.equal(expectedPartSolids(upto('val'), 'Blades'), undefined, '阵列不是装配体')
  assert.equal(expectedPartSolids(upto('val'), 'FanHub'), undefined)
})

test('expectedPartSolids：fuse 装配的总数推算不出来，但融合前各部件的实体数是确定的；推算不出的部件不写', () => {
  const steps = PATTERN_PLAN.steps.slice(0, 6).map((s) => structuredClone(s))
  steps[5].arguments.mode = 'fuse'
  assert.equal(expectedSolids(steps, 'Asm'), undefined)
  assert.deepEqual(expectedPartSolids(steps, 'Asm'), { FanHub: 1, Blades: 24, Shaft: 1 })
  // 引用了不存在的组件：那一项推算不出来，其余照常
  steps[5].arguments.components = ['FanHub', 'Ghost', 'Shaft']
  assert.deepEqual(expectedPartSolids(steps, 'Asm'), { FanHub: 1, Shaft: 1 })
  steps[5].arguments.components = ['Ghost', 'Phantom']
  assert.equal(expectedPartSolids(steps, 'Asm'), undefined, '一个都推算不出来')
  // 中途改过参数：数量可能被改，整张表都不推算
  const modified = [...PATTERN_PLAN.steps.slice(0, 5), { tool: 'cad_modify_component', arguments: {} }, PATTERN_PLAN.steps[5]]
  assert.equal(expectedPartSolids(modified, 'Asm'), undefined)
})

test('规范化：校验步骤带上部件实体数；推算不出来就去掉模型自己写的，不信它', () => {
  const planned = normalizePlan(structuredClone(PATTERN_PLAN), undefined).plan
  assert.deepEqual(planned.steps.find((s) => s.tool === 'cad_validate').arguments.expect_part_solids, { FanHub: 1, Blades: 24, Shaft: 1 })
  const forged = structuredClone(PATTERN_PLAN)
  forged.steps.find((s) => s.tool === 'cad_validate').arguments.expect_part_solids = { FanHub: 99 }
  assert.deepEqual(normalizePlan(forged, undefined).plan.steps.find((s) => s.tool === 'cad_validate').arguments.expect_part_solids, { FanHub: 1, Blades: 24, Shaft: 1 }, '推算得出时以推算为准')
  forged.steps.find((s) => s.tool === 'cad_assemble').arguments.components = ['Ghost', 'Phantom']
  assert.equal(normalizePlan(forged, undefined).plan.steps.find((s) => s.tool === 'cad_validate').arguments.expect_part_solids, undefined, '推算不出来就去掉')
})

test('expectedSolids：没把握时返回 undefined，不乱猜（fuse 融合、中途改过参数、引用不存在的组件）', () => {
  const fused = structuredClone(PATTERN_PLAN.steps.slice(0, 6))
  fused[5].arguments.mode = 'fuse'
  assert.equal(expectedSolids(fused, 'Asm'), undefined, 'fuse 的实体数取决于几何是否相交')
  delete fused[5].arguments.mode
  assert.equal(expectedSolids(fused, 'Asm'), undefined, 'mode 缺省按 fuse 算')
  const modified = [...PATTERN_PLAN.steps.slice(0, 6), { tool: 'cad_modify_component', arguments: { component_name: 'Blade', parameters: { Sections: 6 } } }]
  assert.equal(expectedSolids(modified, 'Asm'), undefined)
  const missing = structuredClone(PATTERN_PLAN.steps.slice(0, 6))
  missing[5].arguments.components = ['FanHub', 'Ghost']
  assert.equal(expectedSolids(missing, 'Asm'), undefined)
  assert.equal(expectedSolids([], 'Asm'), undefined)
})

test('规范化：compound 装配里有阵列时，把 Kimi 写成组件个数的 expect_solids 校正成展开后的实体数', () => {
  const { plan, notes } = normalizePlan(PATTERN_PLAN, TURBO_SCENE)
  const val = plan.steps.find((s) => s.tool === 'cad_validate')
  assert.equal(val.arguments.expect_solids, 26)
  assert.equal(plan.validation.expect_solids, 26, '计划级 validation 和步骤参数一致，Node 才能把任务记录对应到这一步')
  assert.ok(notes.some((n) => n.includes('3 -> 26')), notes.join('；'))
  assert.deepEqual(checkPlan(plan).errors, [])
  assert.equal(PATTERN_PLAN.steps.find((s) => s.tool === 'cad_validate').arguments.expect_solids, 3, '不修改入参')
  // 已经对了就不改、不加说明；再跑一遍结果不变
  const again = normalizePlan(plan, TURBO_SCENE)
  assert.deepEqual(again.plan, plan)
  assert.equal(again.notes.some((n) => n.includes('实体数')), false)
})

test('规范化：fuse 装配推算不了实体数，保留 Kimi 写的值', () => {
  const p = structuredClone(PATTERN_PLAN)
  p.steps.find((s) => s.tool === 'cad_assemble').arguments.mode = 'fuse'
  p.validation.expect_solids = 1
  p.steps.find((s) => s.tool === 'cad_validate').arguments.expect_solids = 1
  const { plan, notes } = normalizePlan(p, TURBO_SCENE)
  assert.equal(plan.steps.find((s) => s.tool === 'cad_validate').arguments.expect_solids, 1)
  assert.equal(plan.validation.expect_solids, 1)
  assert.equal(notes.some((n) => n.includes('实体数')), false)
})

test('规范化：预览步骤放到校验之前并让校验依赖它；没有预览时补一个；GLB 总是追加；输入不被修改；幂等', () => {
  const before = structuredClone(TURBO_PLAN)
  const { plan } = normalizePlan(TURBO_PLAN, TURBO_SCENE)
  assert.deepEqual(TURBO_PLAN, before, '不修改入参')
  const tools = plan.steps.map((s) => s.tool)
  assert.ok(tools.indexOf('cad_render_preview') < tools.indexOf('cad_validate'))
  assert.ok(plan.steps.find((s) => s.tool === 'cad_validate').depends_on.includes('render_preview'))
  assert.deepEqual(plan.steps.find((s) => s.tool === 'cad_export').arguments.formats, ['FCStd', 'STEP', 'GLB'])
  assert.deepEqual(plan.exports, ['FCStd', 'STEP', 'GLB'])
  const again = normalizePlan(plan, TURBO_SCENE)
  assert.deepEqual(again.plan, plan)
  assert.deepEqual(again.notes, [])
})

test('规范化：Kimi 把预览写在导出之后，会被挪到校验之前', () => {
  const p = structuredClone(TURBO_PLAN)
  p.steps.push({ step_id: 'prev', tool: 'cad_render_preview', arguments: { document: 'E' }, depends_on: ['exp'] })
  const { plan, notes } = normalizePlan(p, TURBO_SCENE)
  const tools = plan.steps.map((s) => s.tool)
  assert.equal(tools.filter((x) => x === 'cad_render_preview').length, 1)
  assert.ok(tools.indexOf('cad_render_preview') < tools.indexOf('cad_validate'))
  assert.ok(notes.includes('预览调整到校验之前'))
  assert.deepEqual(checkPlan(plan).errors, [])
})

test('规范化：用户给的格式不含 GLB 也追加；没有总长、没有 contains 关系就不乱补', () => {
  const scene = { ...TURBO_SCENE, dimensions: [], relations: [] }
  const { plan } = normalizePlan(TURBO_PLAN, scene)
  assert.equal(plan.validation.expect_length_mm, undefined)
  assert.equal(plan.validation.expect_within, undefined)
  assert.ok(plan.exports.includes('GLB'))
})

test('componentNamesById：阵列取阵列结果名，排除被阵列取代的源组件和没进装配的组件', () => {
  const plan = {
    steps: [
      { step_id: 'a', tool: 'cad_create_blade', component_id: 'Blade', arguments: { document: 'E', component_name: 'Blade' } },
      { step_id: 'b', tool: 'cad_create_pattern', component_id: 'Blade', arguments: { document: 'E', source_component: 'Blade', count: 6, component_name: 'Blades' } },
      { step_id: 'c', tool: 'cad_create_primitive', component_id: 'Hub', arguments: { document: 'E', component_name: 'Hub' } },
      { step_id: 'd', tool: 'cad_create_primitive', component_id: 'Spare', arguments: { document: 'E', component_name: 'Spare' } },
      { step_id: 'e', tool: 'cad_assemble', arguments: { document: 'E', assembly_name: 'A', components: ['Blades', 'Hub'] } },
    ],
  }
  assert.deepEqual([...componentNamesById(plan)], [['Blade', ['Blades']], ['Hub', ['Hub']]])
})

// ---------------------------------------------------------------- 契约：新工具和修复方案

const TOOLS = (await import('../../lib/contracts.js')).CAD_TOOLS
const args = (tool, value) => validate(TOOLS[tool].arguments, value)

test('契约：线性阵列、移动、批量执行的参数校验', () => {
  assert.deepEqual(args('cad_create_linear_pattern', { document: 'E', source_component: 'S', count: 4, spacing_mm: 325 }), [])
  assert.ok(args('cad_create_linear_pattern', { document: 'E', source_component: 'S', count: 4 }).some((e) => e.includes('spacing_mm')))
  assert.ok(args('cad_create_linear_pattern', { document: 'E', source_component: 'S', count: 1, spacing_mm: 1 }).length)
  assert.deepEqual(args('cad_move_component', { document: 'E', component_names: ['A'], offset: { z: 10 } }), [])
  assert.ok(args('cad_move_component', { document: 'E', component_names: ['A'], offset: {} }).length, '全空位移被拒绝')
  assert.ok(args('cad_move_component', { document: 'E', component_names: ['A', 'A'], offset: { z: 1 } }).length, '重复组件被拒绝')
  assert.ok(args('cad_move_component', { document: 'E', component_names: ['A'], offset: { z: 1, w: 2 } }).length, '多余字段被拒绝')
  assert.deepEqual(args('cad_run_steps', { steps: [{ tool: 'cad_create_document', arguments: { document: 'E' } }] }), [])
  assert.ok(args('cad_run_steps', { steps: [{ tool: 'cad_run_steps', arguments: {} }] }).length, '不能嵌套')
  assert.ok(args('cad_run_steps', { steps: [{ tool: 'run_python', arguments: {} }] }).length, '不能放未登记的工具')
  assert.ok(args('cad_run_steps', { steps: [] }).length)
  assert.ok(args('cad_run_steps', { steps: Array.from({ length: 61 }, () => ({ tool: 'cad_validate', arguments: {} })) }).length, '一批最多 60 步')
})

test('契约：校验工具接受总长和包含关系，且字段必须齐全', () => {
  assert.deepEqual(args('cad_validate', { document: 'E', expect_length_mm: 1500, expect_within: { container: ['C'], components: ['A'] } }), [])
  assert.ok(args('cad_validate', { document: 'E', expect_within: { container: ['C'] } }).some((e) => e.includes('components')))
  assert.ok(args('cad_validate', { document: 'E', expect_length_mm: 0 }).length)
})

test('计划里不能写 cad_run_steps 和 cad_get_job（它们不是计划步骤）', () => {
  for (const tool of ['cad_run_steps', 'cad_get_job']) {
    const bad = structuredClone(PLAN)
    bad.steps[1].tool = tool
    assert.ok(checkPlan(bad).errors.length, tool)
  }
})

test('修复：校验的新期望（总长、包含检查）不能被自动放宽或删除', () => {
  const failed = { step_id: 'val', tool: 'cad_validate', arguments: { document: 'E', expect_length_mm: 1500, expect_within: { container: ['C'], components: ['A'] } } }
  const base = { diagnosis: 'd', strategy: 'parameter', can_auto_repair: true, needs_user: false, actions: [] }
  const check = (retryArgs) => checkRepair({ ...base, retry_step: { step_id: 'val', arguments: retryArgs } }, { failedStep: failed, document: 'E' })
  assert.equal(check({ ...failed.arguments, expect_length_mm: 1800 }).repair.needs_user, true)
  const { expect_within: _drop, ...without } = failed.arguments
  assert.equal(check(without).repair.needs_user, true)
})

test('修复：挪动部件可以自动做，但位移很大或挪离轴线要用户确认', () => {
  const failed = { step_id: 'val', tool: 'cad_validate', arguments: { document: 'E' } }
  const move = (offset) => checkRepair({ diagnosis: 'd', strategy: 'parameter', can_auto_repair: true, actions: [{ tool: 'cad_move_component', arguments: { document: 'E', component_names: ['Hub'], offset } }] }, { failedStep: failed, document: 'E' })
  assert.equal(move({ z: 210 }).repair.needs_user, false)
  assert.equal(move({ z: 2500 }).repair.needs_user, true)
  assert.equal(move({ x: 20 }).repair.needs_user, true)
  assert.ok(move({}).errors.length, '空位移是格式错误')
  const other = checkRepair({ diagnosis: 'd', strategy: 'parameter', can_auto_repair: true, actions: [{ tool: 'cad_move_component', arguments: { document: 'Other', component_names: ['Hub'], offset: { z: 1 } } }] }, { failedStep: failed, document: 'E' })
  assert.ok(other.errors.some((e) => e.includes('document')), '不能动别的文档')
})

// ---------------------------------------------------------------- 结果清单

test('结果清单：带闸门状态和限制说明；旧任务是 off', async () => {
  const t = await setup()
  try {
    await updateJob(t.dataDir, t.jobId, { scene: { ...GOOD_SCENE, limitations: ['透明机匣做不到，改为开窗'] } })
    await build(t)
    await validateOk(t)
    await withGateway([JSON.stringify(BAD_REVIEW)], () => t.review().execute({ job_id: t.jobId }, {}))
    const job = await t.load()
    const records = await readRecords(t.fc.root)
    const m = buildResult(job, deriveProgress(job.plan, records), records, join(t.fc.root))
    assert.equal(m.state, 'REVIEWING')
    assert.deepEqual(m.gate, { status: 'blocked', open: false, decision: null, note: '' })
    assert.deepEqual(m.limitations, ['透明机匣做不到，改为开窗'])
    assert.equal(m.review.matches, false)
  } finally {
    await t.cleanup()
  }
})

test('规划结果的文本：说明代码补充了什么，并提示导出要等预览自评', () => {
  const text = planText({ job_id: 'job-000000000000', plan: PLAN, notes: ['补充总长校验：1500 mm'] })
  assert.match(text, /代码已补充：补充总长校验/)
  assert.match(text, /cad_run_steps/)
  assert.match(text, /REVIEWING/)
})

// ---------------------------------------------------------------- 契约：旋转与沿路径扫掠

const PATH = [{ x: 0, y: 0, z: 0 }, { x: 0, y: 0, z: 20 }, { x: 10, y: 0, z: 36 }]

test('契约：cad_create_primitive 的 rotation 范围和必填', () => {
  const prim = (rotation) => args('cad_create_primitive', { document: 'E', component_name: 'C', primitive_type: 'cylinder', parameters: { radius: 1, height: 5 }, rotation })
  assert.deepEqual(prim({ x: 90 }), [])
  assert.deepEqual(prim({ x: -360, y: 360, z: 0 }), [])
  assert.ok(prim({}).some((e) => e.includes('至少')), '一个轴都没写被拒绝（minProperties）')
  assert.ok(prim({ x: 361 }).length && prim({ y: -361 }).length, '超出 ±360 被拒绝')
  assert.ok(prim({ w: 1 }).length, '多余字段被拒绝')
  assert.deepEqual(args('cad_create_primitive', { document: 'E', component_name: 'C', primitive_type: 'cylinder', parameters: { radius: 1, height: 5 } }), [], '不写 rotation 照常通过')
})

test('契约：cad_rotate_component', () => {
  const rot = (value) => args('cad_rotate_component', { document: 'E', component_names: ['A'], rotation: { z: 30 }, ...value })
  assert.deepEqual(rot({}), [])
  assert.deepEqual(rot({ pivot: { x: 5, y: 0, z: 0 } }), [])
  assert.ok(rot({ component_names: [] }).length)
  assert.ok(rot({ component_names: ['A', 'A'] }).length, '重复组件被拒绝')
  assert.ok(rot({ rotation: {} }).length, '空旋转被拒绝')
  assert.ok(rot({ rotation: { z: 400 } }).length)
  assert.ok(rot({ extra: 1 }).length, '多余字段被拒绝')
  assert.ok(args('cad_rotate_component', { document: 'E', component_names: ['A'] }).some((e) => e.includes('rotation')), 'rotation 必填')
})

test('契约：cad_create_sweep 的必填、枚举、路径点数和点坐标', () => {
  const sweep = (value) => args('cad_create_sweep', { document: 'E', component_name: 'Hook', path: PATH, width: 8, thickness: 5, ...value })
  assert.deepEqual(sweep({}), [])
  assert.deepEqual(sweep({ profile: 'rect', corner_radius: 1.2, end_width: 4, end_thickness: 3, thickness_direction: { x: 0, y: 1, z: 0 } }), [])
  assert.ok(sweep({ path: [PATH[0]] }).length, '一个点不够')
  assert.ok(sweep({ path: Array.from({ length: 41 }, (_, i) => ({ x: i, y: 0, z: 0 })) }).length, '最多 40 个点')
  assert.ok(sweep({ path: [{ x: 0, y: 0 }, { x: 1, y: 1, z: 1 }] }).some((e) => e.includes('z')), '点缺坐标被拒绝')
  assert.ok(sweep({ profile: 'circle' }).length, '截面形状不在枚举里')
  assert.ok(sweep({ width: 0 }).length && sweep({ thickness: -1 }).length && sweep({ end_width: 0 }).length, '截面尺寸必须为正')
  assert.ok(sweep({ corner_radius: -1 }).length)
  assert.ok(sweep({ script: 'x' }).length, '多余字段被拒绝')
  for (const key of ['path', 'width', 'thickness']) {
    const { [key]: _, ...rest } = { document: 'E', component_name: 'Hook', path: PATH, width: 8, thickness: 5 }
    assert.ok(args('cad_create_sweep', rest).some((e) => e.includes(key)), `${key} 必填`)
  }
})

test('契约：两个新工具能出现在批量步骤和计划里', () => {
  const steps = [
    { tool: 'cad_create_sweep', arguments: { document: 'E', component_name: 'H', path: PATH, width: 4, thickness: 4 } },
    { tool: 'cad_rotate_component', arguments: { document: 'E', component_names: ['H'], rotation: { z: 30 } } },
  ]
  assert.deepEqual(args('cad_run_steps', { steps }), [])
})

test('计划：扫掠和旋转步骤通过 checkPlan，且被当作几何步骤推算实体数', () => {
  const plan = {
    ...GOOD_PLAN,
    steps: [
      { step_id: 's1', tool: 'cad_create_document', arguments: { document: 'E' } },
      { step_id: 's2', tool: 'cad_create_sweep', component_id: 'Hook', arguments: { document: 'E', component_name: 'Hook', path: PATH, width: 8, thickness: 5 } },
      { step_id: 's3', tool: 'cad_create_primitive', component_id: 'Tip', arguments: { document: 'E', component_name: 'Tip', primitive_type: 'cone', parameters: { radius1: 6, radius2: 3, height: 10 }, rotation: { x: 90, y: 20 } } },
      { step_id: 's4', tool: 'cad_rotate_component', arguments: { document: 'E', component_names: ['Tip'], rotation: { z: 180 } } },
      { step_id: 's5', tool: 'cad_assemble', arguments: { document: 'E', assembly_name: 'Asm', components: ['Hook', 'Tip'], mode: 'compound' } },
      { step_id: 's6', tool: 'cad_validate', arguments: { document: 'E' } },
      { step_id: 's7', tool: 'cad_export', arguments: { document: 'E', formats: ['FCStd'] } },
    ],
    exports: ['FCStd'],
    validation: { expect_solids: 2 },
  }
  const checked = checkPlan(plan)
  assert.deepEqual(checked.errors, [])
  const steps = checked.plan.steps
  assert.equal(expectedSolids(steps.slice(0, 5), 'Asm'), 2, '扫掠件和旋转过的圆锥各 1 个实体')
  assert.deepEqual(expectedPartSolids(steps.slice(0, 5), 'Asm'), { Hook: 1, Tip: 1 })
  assert.deepEqual([...componentNamesById(checked.plan)], [['Hook', ['Hook']], ['Tip', ['Tip']]], '扫掠件按组件 id 归到装配的部件里')
})

test('计划：扫掠步骤缺 path 被拒绝，错误带步骤号', () => {
  const plan = {
    ...GOOD_PLAN,
    steps: [
      { step_id: 's1', tool: 'cad_create_document', arguments: { document: 'E' } },
      { step_id: 's2', tool: 'cad_create_sweep', arguments: { document: 'E', component_name: 'Hook', width: 8, thickness: 5 } },
      { step_id: 's3', tool: 'cad_validate', arguments: { document: 'E' } },
      { step_id: 's4', tool: 'cad_export', arguments: { document: 'E', formats: ['FCStd'] } },
    ],
    exports: ['FCStd'],
  }
  assert.ok(checkPlan(plan).errors.some((e) => e.includes('s2') && e.includes('path')))
})

test('修复方案：可以用 cad_rotate_component 吗——不可以，只允许改参数和平移', () => {
  const failed = { step_id: 's2', tool: 'cad_create_primitive', arguments: { document: 'E', component_name: 'Hub', primitive_type: 'cylinder', parameters: { radius: 1, height: 1 } } }
  const rotate = { diagnosis: 'd', strategy: 'parameter', can_auto_repair: true, actions: [{ tool: 'cad_rotate_component', arguments: { document: 'E', component_names: ['Hub'], rotation: { z: 30 } } }] }
  assert.ok(checkRepair(rotate, { failedStep: failed, document: 'E' }).errors.length, '修复动作的枚举里没有 cad_rotate_component')
})
