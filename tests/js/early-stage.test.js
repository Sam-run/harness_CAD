// 规划之前的阶段（右侧页提前出现）和尺寸确认页的逻辑。
// 重点：页面对一个尺寸的结论必须和提交时 cad_confirm_dimensions 的校验一致，否则页面说可以、提交却被拒绝。
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, rm, readFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createJob, updateJob, loadJob } from '../../lib/jobs.js'
import { resultFile, saveStageResult } from '../../lib/result.js'
import { applyConfirmations, pendingConfirmations } from '../../lib/contracts.js'
import { makeAnalyzeImage, makeConfirmDimensions, makeCreatePlan, makeJobStatus } from '../../lib/tools.js'
import { FAKE_ENV, makeFetch, GOOD_SCENE, GOOD_PLAN, FAN_REQUEST, PNG_BYTES, sha256Id } from './helpers/fake-kimi.js'
import { FakeFreecad } from './helpers/fake-freecad.js'
import {
  adoptCandidates, confirmationText, crossErrors, dimensionRangeError, dimensionRows, dimensionSummary, earlyPhaseOf, formatElapsed,
  groupDimensions, parseManifest, planningElapsed,
} from '../../client-src/model.js'

const manifestOf = async (dataDir, jobId) => parseManifest(await readFile(resultFile(dataDir, await loadJob(dataDir, jobId)), 'utf8'))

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

// 一个尺寸都已确认、可以规划的任务：走真实的分析和确认调用，不手改 Scene（手改的值过不了 cad_create_plan 的来源核对）
async function readyJob(dataDir) {
  const analyze = makeAnalyzeImage({ getAttachments: () => undefined, dataDir })
  const made = await withGateway([JSON.stringify(GOOD_SCENE)], () => analyze.execute({ request: FAN_REQUEST }, {}))
  await makeConfirmDimensions({ dataDir }).execute({ job_id: made.job_id, confirmations: [{ component_id: 'Shaft', name: 'diameter', value: 120 }] })
  return loadJob(dataDir, made.job_id)
}

// ---------------------------------------------------------------- 规划之前的清单

test('分析、确认、规划各阶段都有清单，文件名不变，页面按 stage 显示', async () => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aicad-early-'))
  try {
    const analyze = makeAnalyzeImage({ getAttachments: () => undefined, dataDir })
    const first = await withGateway([JSON.stringify(GOOD_SCENE)], () => analyze.execute({ request: FAN_REQUEST }, {}))
    assert.equal(first.ok, true, first.error)
    const id = first.job_id
    const file = resultFile(dataDir, await loadJob(dataDir, id))

    let m = (await manifestOf(dataDir, id)).data
    assert.equal(m.stage, 'confirming', '分析完成、还有尺寸没确认')
    assert.equal(m.pending, 1)
    assert.equal(m.scene.dimensions.length, GOOD_SCENE.dimensions.length)
    assert.equal(earlyPhaseOf(m), 'confirming')

    const confirm = makeConfirmDimensions({ dataDir })
    await confirm.execute({ job_id: id, confirmations: [{ component_id: 'Shaft', name: 'diameter', value: 120 }] })
    m = (await manifestOf(dataDir, id)).data
    assert.equal(m.stage, 'ready_to_plan')
    assert.equal(m.pending, 0)
    assert.equal(m.scene.dimensions.find((d) => d.component_id === 'Shaft').source, 'user_input', '确认后页面看到的是用户输入')

    const plan = makeCreatePlan({ dataDir })
    const planned = await withGateway([JSON.stringify(GOOD_PLAN)], () => plan.execute({ job_id: id }, {}))
    assert.equal(planned.ok, true, planned.error)
    assert.equal(resultFile(dataDir, await loadJob(dataDir, id)), file, '规划前后是同一个文件，页面不会断开')
    m = (await manifestOf(dataDir, id)).data
    assert.equal(m.state, 'MODELING')
    assert.equal(m.stepsTotal, GOOD_PLAN.steps.length, '必做步骤数不含可选的预览步骤（代码补的预览步骤是可选的）')
    assert.ok(m.steps.some((x) => x.tool === 'cad_render_preview' && x.optional), '代码补了预览步骤')
    assert.equal(m.planningSince ?? null, null)
    assert.equal(earlyPhaseOf(m), 'modeling', '有计划之后走原来的建模页')
  } finally {
    await rm(dataDir, { recursive: true, force: true })
  }
})

test('规划期间清单带 planning_since，页面据此显示规划中和已用时；规划失败或被中止后清掉', async () => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aicad-early-'))
  try {
    const job = await readyJob(dataDir)

    // 规划进行中：Kimi 一直不返回，这时读清单
    let release
    const hold = new Promise((resolve) => { release = resolve })
    const plan = makeCreatePlan({ dataDir })
    const running = withGateway([() => hold.then(() => new Response(JSON.stringify({ choices: [{ message: { content: JSON.stringify(GOOD_PLAN) }, finish_reason: 'stop' }], usage: {} }), { status: 200 }))], () => plan.execute({ job_id: job.job_id }, {}))
    await new Promise((r) => setTimeout(r, 80))
    const during = (await manifestOf(dataDir, job.job_id)).data
    assert.equal(during.stage, 'planning')
    assert.ok(during.planningSince, '带规划开始时间')
    assert.ok(planningElapsed(during.planningSince) >= 0)
    release()
    assert.equal((await running).ok, true)

    // 规划失败：标记被清掉，阶段是 failed
    const job2 = await readyJob(dataDir)
    const bad = await withGateway(['不是 JSON', '还是不是'], () => makeCreatePlan({ dataDir }).execute({ job_id: job2.job_id }, {}))
    assert.equal(bad.ok, false)
    const after = await loadJob(dataDir, job2.job_id)
    assert.equal(after.planning_since, null)
    assert.equal((await manifestOf(dataDir, job2.job_id)).data.stage, 'failed')
  } finally {
    await rm(dataDir, { recursive: true, force: true })
  }
})

test('规划标记残留（进程在规划途中退出）超过上限后不再显示规划中', async () => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aicad-early-'))
  try {
    const job = await readyJob(dataDir)
    await updateJob(dataDir, job.job_id, { planning_since: new Date(Date.now() - 30 * 60 * 1000).toISOString() })
    await saveStageResult(dataDir, await loadJob(dataDir, job.job_id))
    const m = (await manifestOf(dataDir, job.job_id)).data
    assert.notEqual(m.stage, 'planning')
    assert.equal(m.planningSince ?? null, null)
  } finally {
    await rm(dataDir, { recursive: true, force: true })
  }
})

test('分析失败：清单阶段是 failed，页面能显示错误', async () => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aicad-early-'))
  try {
    const analyze = makeAnalyzeImage({ getAttachments: () => undefined, dataDir })
    const r = await withGateway(['坏的', '还是坏的'], () => analyze.execute({ request: FAN_REQUEST }, {}))
    assert.equal(r.ok, false)
    const m = (await manifestOf(dataDir, r.job_id)).data
    assert.equal(m.stage, 'failed')
    assert.ok(m.error)
  } finally {
    await rm(dataDir, { recursive: true, force: true })
  }
})

test('cad_job_status 在分析之后就给出清单路径，页面可以提前打开', async () => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aicad-early-'))
  const fc = await FakeFreecad.create()
  try {
    const analyze = makeAnalyzeImage({ getAttachments: () => undefined, dataDir })
    const r = await withGateway([JSON.stringify(GOOD_SCENE)], () => analyze.execute({ request: FAN_REQUEST }, {}))
    const status = await makeJobStatus({ dataDir, fcDir: fc.root }).execute({ job_id: r.job_id })
    assert.equal(status.result_file, resultFile(dataDir, await loadJob(dataDir, r.job_id)))
  } finally {
    await Promise.all([rm(dataDir, { recursive: true, force: true }), fc.cleanup()])
  }
})

test('旧清单（没有 stage、scene 字段）按建模处理，不会让页面崩', () => {
  const parsed = parseManifest(JSON.stringify({ schema: 1, state: 'COMPLETED', steps_total: 4, steps_completed: 4 }))
  assert.equal(parsed.ok, true)
  assert.equal(parsed.data.scene, null)
  assert.equal(earlyPhaseOf(parsed.data), 'modeling')
  assert.equal(parsed.data.pending, 0)
})

// ---------------------------------------------------------------- 尺寸确认逻辑

const dim = (component_id, name, value, unit, source = 'user_input', confidence = 1) => ({ component_id, name, value, unit, source, confidence })
const fanScene = () => ({
  machine_type: 'axial_fan_rotor',
  components: [{ id: 'Hub', name: '轮毂', geometry_type: 'cylinder' }, { id: 'Blade', name: '叶片', geometry_type: 'blade', count: 24 }],
  dimensions: [
    dim('assembly', 'fan_diameter', 1800, 'mm'),
    dim('Hub', 'diameter', 500, 'mm', 'estimated', 0.6),
    dim('Hub', 'height', 0, 'mm', 'unknown', 0),
    dim('Blade', 'count', 24, 'count', 'estimated', 0.9),
    dim('Blade', 'twist_angle', 25, 'deg', 'estimated', 0.5),
  ],
  relations: [], assumptions: [], unknowns: [],
})

test('确认行的状态与汇总', () => {
  const scene = fanScene()
  let rows = dimensionRows(scene)
  assert.deepEqual(rows.map((r) => r.status), ['confirmed', 'needs', 'missing', 'needs', 'needs'])
  assert.deepEqual(dimensionSummary(rows), { total: 5, confirmed: 1, adopted: 0, needs: 3, missing: 1, invalid: 0, left: 4 })
  const adopted = adoptCandidates(rows, {})
  assert.equal(adopted.adopted, 3)
  rows = dimensionRows(scene, { ...adopted.drafts, 'Hub.height': '120' })
  assert.equal(dimensionSummary(rows).left, 0, '候选值全采用、缺的填上，就没有未确认项')
  assert.equal(adoptCandidates(rows, {}, (r) => r.confidence >= 0.8).adopted, 0, '已经采用的不重复采用')
  assert.equal(adoptCandidates(dimensionRows(scene), {}, (r) => r.confidence >= 0.8).adopted, 1, '只采用高置信度')
})

test('确认逻辑：页面对每个值的结论和提交时的 cad_confirm_dimensions 一致', () => {
  const scene = fanScene()
  const cases = [
    ['Hub.diameter', '500'], ['Hub.diameter', '0'], ['Hub.diameter', '-5'], ['Hub.diameter', '100001'], ['Hub.diameter', '2000'], ['Hub.diameter', 'abc'], ['Hub.diameter', '1800'],
    ['Blade.count', '20'], ['Blade.count', '20.5'], ['Blade.count', '0'], ['Blade.count', '1001'],
    ['Blade.twist_angle', '45'], ['Blade.twist_angle', '95'], ['Blade.twist_angle', '-95'], ['Blade.twist_angle', '361'],
    ['Hub.height', '120'], ['Hub.height', '0'],
  ]
  for (const [key, text] of cases) {
    const [component_id, name] = key.split('.')
    const row = dimensionRows(scene, { [key]: text }).find((r) => r.key === key)
    const pageOk = row.status === 'adopted' || row.status === 'confirmed'
    const value = Number(text)
    // 提交时的校验：非数字根本发不出去，数字交给 applyConfirmations
    const submitOk = /^-?\d+(\.\d+)?$/.test(text) && applyConfirmations(scene, [{ component_id, name, value }]).errors.length === 0
    assert.equal(pageOk, submitOk, `${key} = ${text}：页面 ${row.status}，提交${submitOk ? '通过' : '被拒绝'}`)
  }
})

test('确认逻辑：范围检查与 lib/contracts.js 一致', () => {
  const probes = [
    ['mm', 0], ['mm', 1], ['mm', 100000], ['mm', 100001], ['mm', -1],
    ['deg', 0], ['deg', 360], ['deg', 361], ['deg', -360], ['deg', -361],
    ['count', 0], ['count', 1], ['count', 1000], ['count', 1001], ['count', 2.5],
  ]
  for (const [unit, value] of probes) {
    const d = { component_id: 'X', name: 'n', unit, value, source: 'user_input', confidence: 1 }
    const scene = { machine_type: 'other', components: [{ id: 'X', name: 'x', geometry_type: 'other' }], dimensions: [{ ...d, source: 'estimated', value: 1 }] }
    const server = applyConfirmations(scene, [{ component_id: 'X', name: 'n', value }]).errors.length > 0
    assert.equal(Boolean(dimensionRangeError(d)), server, `${unit} ${value}`)
  }
  assert.equal(dimensionRangeError({ component_id: 'X', name: 'n', unit: 'mm', value: 0, source: 'unknown' }), undefined)
  assert.deepEqual(crossErrors('other', []), [])
})

test('跨尺寸规则：轮毂不能大于风扇，草稿让它违规时两行都标为有误', () => {
  const rows = dimensionRows(fanScene(), { 'Hub.diameter': '2000' })
  assert.equal(rows.find((r) => r.key === 'Hub.diameter').status, 'invalid')
  assert.equal(rows.find((r) => r.key === 'assembly.fan_diameter').status, 'confirmed', '已确认的行保持已确认，只在错误里提示')
  assert.match(rows.find((r) => r.key === 'Hub.diameter').error, /必须小于风扇直径/)
})

test('确认文字：区分“我改的”和“照用估算值的”，只含已采用的行', () => {
  const rows = dimensionRows(fanScene(), { 'Hub.diameter': '500', 'Hub.height': '120', 'Blade.count': '20', 'Blade.twist_angle': 'x' })
  const text = confirmationText('job-aaaaaaaaaaaa', rows)
  assert.match(text, /任务 job-aaaaaaaaaaaa/)
  assert.match(text, /cad_confirm_dimensions/)
  assert.match(text, /我修改或填写的：\n- Hub\.height = 120 mm\n- Blade\.count = 20 个/)
  assert.match(text, /照用模型估算值的：\n- Hub\.diameter = 500 mm/)
  assert.doesNotMatch(text, /twist_angle/, '有误的行不会进入文字')
  assert.equal(confirmationText('job-aaaaaaaaaaaa', dimensionRows(fanScene())), '', '没有采用任何值就没有文字')
})

test('按组件分组：整机在前，没有尺寸的组件不出现', () => {
  const scene = fanScene()
  scene.components.push({ id: 'Shaft', name: '主轴', geometry_type: 'cylinder' })
  const groups = groupDimensions(scene, dimensionRows(scene))
  assert.deepEqual(groups.map((g) => g.id), ['assembly', 'Hub', 'Blade'])
  assert.equal(groups[0].name, '整机')
  assert.equal(groups[1].rows.length, 2)
})

test('已用时的计算和显示', () => {
  const now = Date.parse('2026-01-01T00:10:00.000Z')
  assert.equal(planningElapsed('2026-01-01T00:09:00.000Z', now), 60)
  assert.equal(planningElapsed('2026-01-01T00:11:00.000Z', now), 0, '在未来按 0')
  assert.equal(planningElapsed('坏的', now), 0)
  assert.equal(planningElapsed(null, now), 0)
  assert.equal(formatElapsed(7), '7s')
  assert.equal(formatElapsed(185), '3m 05s')
  assert.equal(formatElapsed(-1), '')
})
