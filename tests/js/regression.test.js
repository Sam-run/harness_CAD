// 固定计划回归：同一份计划在真实 FreeCAD 里重复执行，核对实体数、开窗外径、导出和任务终态。
//
// 为什么要有它：R3 和 R4 用同一张参考图，但每轮重新估算尺寸、重新生成计划，两次的实体数（294 / 296）和
// 部件数（11 / 9）不能直接比较，看不出同一个几何输入有没有回归。这里的计划是固定的小样例（R4 涡扇的缩小版），
// 期望值写死在测试里：实体数、包围盒、导出读回都可重复验证。
//
// 链路是真的：tests/py/plan_runner.py 用 MCP 的参数模型和执行器逐步跑 freecadcmd，写出真实的任务记录；
// 这里再用 Node 的 syncJob、预览自评闸门和结果清单去读，所以任务状态推导也一并被覆盖。
// 需要本机有 FreeCAD 和 MCP 的 venv，缺了就跳过。
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { execFile } from 'node:child_process'
import { existsSync, readFileSync, realpathSync } from 'node:fs'
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { promisify } from 'node:util'
import { FakeFreecad } from './helpers/fake-freecad.js'
import { FAKE_ENV, GOOD_SCENE, FAN_REQUEST, makeFetch } from './helpers/fake-kimi.js'
import { createJob, updateJob, loadJob } from '../../lib/jobs.js'
import { syncJob, reviewGate } from '../../lib/progress.js'
import { checkPlan, normalizePlan, expectedSolids } from '../../lib/contracts.js'
import { makeReviewPreview } from '../../lib/tools.js'
import { resultFile } from '../../lib/result.js'

const ROOT = new URL('../..', import.meta.url).pathname
const PYTHON = join(ROOT, 'mcp/freecad-mcp/.venv/bin/python')
const FREECADCMD = process.env.AICAD_FREECADCMD || '/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd'
const RUNNER = join(ROOT, 'tests/py/plan_runner.py')
const SAMPLE = join(ROOT, 'tests/fixtures/mini_engine_plan.json')
const R4_PLAN = join(ROOT, 'data/plans/job-471dbf702324.json')
const NO_FREECAD = (!existsSync(PYTHON) && '没有 MCP 的 venv') || (!existsSync(FREECADCMD) && '本机没有安装 FreeCAD') || false

const DOC = 'MiniEngine'
const run = promisify(execFile)
const samplePlan = () => JSON.parse(readFileSync(SAMPLE, 'utf8'))
const stepOf = (plan, id) => plan.steps.find((s) => s.step_id === id)

// 样例的期望值。实体数 14 = 机匣 3 段 + 进气锥 + 主轴 + 尾锥 + 8 片叶片；
// 开窗的机匣窗口朝 -Y，所以 Y 向（373.205）比外径 400 小，X 向等于外径，这是正常的
const EXPECTED = {
  solids: 14,
  bbox: { x: 400, y: 373.205, z: 660 },
  volume: 2444007.08,
  stepParts: 5, // 机匣、进气锥、风扇、主轴、尾锥
  glbParts: 5,
  internalFacets: 336, // 三段机匣两个接合面上成对去掉的内部面片
}

/** 在 fcRoot 里按计划执行 from 到 to（含）的步骤，返回每一步的任务记录摘要 */
async function runPlan(fcRoot, plan, { from, to } = {}) {
  const planFile = join(fcRoot, `plan-${from ?? 'start'}-${to ?? 'end'}.json`)
  await writeFile(planFile, JSON.stringify(plan))
  const args = [RUNNER, fcRoot, planFile, ...(from ? ['--from', from] : []), ...(to ? ['--to', to] : [])]
  const { stdout } = await run(PYTHON, args, { cwd: ROOT, timeout: 600_000, maxBuffer: 16 * 1024 * 1024 })
  return JSON.parse(stdout.trim().split('\n').at(-1))
}

async function setup(plan) {
  const dataDir = await mkdtemp(join(tmpdir(), 'aicad-reg-'))
  const fc = await FakeFreecad.create() // 目录布局和登记与 MCP 一致，真实的 Python 执行器直接往里写
  // macOS 的临时目录 /var 是 /private/var 的别名。Python 记录的是解析后的真实路径，Node 侧的路径检查按字符串前缀比较，
  // 所以要用真实路径：MCP 的数据目录本来就是 resolve() 过的（server.py 的 DATA_DIR）
  fc.root = realpathSync(fc.root)
  const job = await createJob(dataDir, { request: FAN_REQUEST })
  await updateJob(dataDir, job.job_id, {}, { state: 'ANALYZING' })
  await updateJob(dataDir, job.job_id, { scene: structuredClone(GOOD_SCENE) }, { state: 'PLANNING' })
  await updateJob(dataDir, job.job_id, { plan, plan_at: new Date(Date.now() - 5000).toISOString(), review_gate: true }, { state: 'MODELING' })
  return {
    dataDir, fc, plan, jobId: job.job_id,
    sync: () => syncJob(dataDir, fc.root, job.job_id),
    load: () => loadJob(dataDir, job.job_id),
    manifest: async () => JSON.parse(await readFile(resultFile(dataDir, await loadJob(dataDir, job.job_id)), 'utf8')),
    cleanup: () => Promise.all([rm(dataDir, { recursive: true, force: true }), fc.cleanup()]),
  }
}

// withGateway 替换的是进程里唯一的 globalThis.fetch 和 process.env。两个任务并发时，后进来的会把先进来的假网关当成“原来的
// fetch”存下，先出去的还原后，后一个的请求就落到真实 fetch 上，连接失败，自评记不上，任务停在 REVIEWING。
// 所以进入假网关的调用排成队列，一次只有一个在替换。FreeCAD 的建模和导出仍然并行，耗时的是它们
let gatewayQueue = Promise.resolve()

function withGateway(answers, fn) {
  const turn = gatewayQueue.then(() => withGatewayNow(answers, fn))
  gatewayQueue = turn.catch(() => {})
  return turn
}

async function withGatewayNow(answers, fn) {
  const { fetchImpl } = makeFetch(answers)
  const oldFetch = globalThis.fetch
  const saved = Object.fromEntries(Object.keys(FAKE_ENV).map((k) => [k, process.env[k]]))
  Object.assign(process.env, FAKE_ENV)
  globalThis.fetch = fetchImpl
  try {
    return await fn()
  } finally {
    globalThis.fetch = oldFetch
    for (const [k, v] of Object.entries(saved)) (v === undefined ? delete process.env[k] : (process.env[k] = v))
  }
}

const GOOD_REVIEW = { matches: true, confidence: 0.8, observations: ['开窗的机匣里能看到叶片'], issues: [] }

/** 从清单里取出可重复比较的数字：校验、导出读回、部件数 */
function digest(manifest) {
  const files = Object.fromEntries(manifest.exports.files.map((f) => [f.format, f]))
  return {
    state: manifest.state,
    validation: manifest.validation && { passed: manifest.validation.passed, solids: manifest.validation.solids, volume: manifest.validation.volume_mm3, bbox: manifest.validation.bbox_mm },
    stepSolids: files.STEP?.reimport_solids,
    stepParts: files.STEP?.reimport_parts,
    stlClosed: files.STL?.reimport_closed,
    stlFacets: files.STL?.reimport_facets,
    stlRemoved: files.STL?.internal_facets_removed,
    glbParts: files.GLB?.reimport_parts,
    glbFacets: files.GLB?.reimport_facets,
    fcstdObjects: files.FCStd?.reimport_objects,
  }
}

/** 跑完整条正常路径：建模 -> 预览 -> 校验 -> 自评放行 -> 导出 -> 完成。返回每个阶段的观察 */
async function happyPath(t) {
  const modeled = await runPlan(t.fc.root, t.plan, { to: 'S12' })
  const afterValidate = await t.sync()
  const gate = reviewGate(afterValidate.job, afterValidate.derived.rows)
  const review = await withGateway([JSON.stringify(GOOD_REVIEW)], () => makeReviewPreview({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId }, {}))
  const exported = await runPlan(t.fc.root, t.plan, { from: 'S13' })
  const final = await t.sync()
  return { modeled, afterValidate, gate, review, exported, final, manifest: await t.manifest() }
}

// ---------------------------------------------------------------- 不需要 FreeCAD

test('样例计划本身合格：通过计划校验，规范化后不变，按计划推算的实体数与写的一致', () => {
  const { errors, plan } = checkPlan(samplePlan())
  assert.deepEqual(errors, [])
  const validateAt = plan.steps.findIndex((s) => s.tool === 'cad_validate')
  assert.equal(expectedSolids(plan.steps.slice(0, validateAt), 'MiniAssembly'), EXPECTED.solids)
  const normalized = normalizePlan(plan, undefined)
  assert.deepEqual(normalized.notes, [])
  assert.deepEqual(normalized.plan, plan)
})

test('R3 的错误写法：把装配的实体数写成组件个数，规范化按阵列展开后校正成真实的实体数', () => {
  const wrong = samplePlan()
  stepOf(wrong, 'S12').arguments.expect_solids = 5 // 装配里有 5 个组件，R3 就是把它当成了实体数
  wrong.validation.expect_solids = 5
  const fixed = normalizePlan(checkPlan(wrong).plan, undefined)
  assert.equal(stepOf(fixed.plan, 'S12').arguments.expect_solids, EXPECTED.solids)
  assert.match(fixed.notes.join('\n'), /校正实体数期望：5 -> 14/)
})

// ---------------------------------------------------------------- 真实 FreeCAD

test('固定计划：从头到尾一次通过，原计划校验首次通过、预览放行、四格式导出读回、任务到 COMPLETED', { skip: NO_FREECAD }, async () => {
  const t = await setup(samplePlan())
  try {
    const r = await happyPath(t)

    // 建模到校验：每一步都是 COMPLETED，没有失败和修复
    assert.deepEqual(r.modeled.map((s) => s.state), Array(12).fill('COMPLETED'))
    assert.equal(r.afterValidate.job.state, 'REVIEWING', '校验通过后要等预览自评放行，不会直接导出')
    assert.equal(r.gate.status, 'not_reviewed')
    assert.equal(r.afterValidate.job.repairs, 0)
    assert.equal(r.review.ok, true, r.review.error)
    assert.equal(r.review.gate, 'passed')
    assert.equal(r.review.state, 'EXPORTING')

    // 导出之后完成；步骤全部 COMPLETED，没有追加的任务
    assert.deepEqual(r.exported.map((s) => s.state), ['COMPLETED'])
    assert.equal(r.final.job.state, 'COMPLETED')
    assert.deepEqual(r.final.derived.rows.map((row) => row.status), Array(13).fill('COMPLETED'))
    assert.deepEqual(r.final.derived.extra, [])
    assert.deepEqual(r.final.derived.warnings, [])

    // 清单里的数字：实体数、开窗外径、总长、包含关系
    const m = r.manifest
    assert.equal(m.state, 'COMPLETED')
    assert.equal(m.steps_completed, m.steps_total)
    assert.equal(m.validation.passed, true)
    assert.deepEqual(m.validation.failures, [])
    assert.equal(m.validation.solids, EXPECTED.solids)
    assert.ok(Math.abs(m.validation.volume_mm3 - EXPECTED.volume) / EXPECTED.volume < 1e-3, `体积 ${m.validation.volume_mm3}`)
    assert.ok(Math.abs(m.validation.bbox_mm.x - EXPECTED.bbox.x) < 0.01, `X 向 ${m.validation.bbox_mm.x}`)
    assert.ok(Math.abs(m.validation.bbox_mm.z - EXPECTED.bbox.z) < 0.01, `总长 ${m.validation.bbox_mm.z}`)
    // R3 的第二个错误：要求开窗机匣 X、Y 两向都等于外径。窗口一侧被切掉，Y 向必须比外径小
    assert.ok(Math.abs(m.validation.bbox_mm.y - EXPECTED.bbox.y) < 0.01 && m.validation.bbox_mm.y < EXPECTED.bbox.x - 1, `Y 向 ${m.validation.bbox_mm.y}`)

    // 导出读回：STEP 实体数和部件数、STL 闭合、GLB 部件数；STL 与 GLB 的面片数只差被去掉的内部面片
    const d = digest(m)
    assert.equal(d.stepSolids, EXPECTED.solids)
    assert.equal(d.stepParts, EXPECTED.stepParts)
    assert.equal(d.glbParts, EXPECTED.glbParts)
    assert.equal(d.stlClosed, true, '三段机匣的接合面不能再留下非流形边')
    assert.equal(d.stlRemoved, EXPECTED.internalFacets)
    assert.equal(d.glbFacets, d.stlFacets + d.stlRemoved)
    assert.ok(d.fcstdObjects > 0)
    const stl = m.exports.files.find((f) => f.format === 'STL')
    for (const key of ['reimport_open_edges', 'reimport_nonmanifold_edges', 'reimport_bad_parts']) assert.ok(!(key in stl), `STL 闭合时不该带 ${key}`)
    assert.deepEqual(m.exports.files.map((f) => f.format).sort(), ['FCStd', 'GLB', 'STEP', 'STL'])
    assert.equal(m.exports.stale, false)
  } finally {
    await t.cleanup()
  }
})

test('固定计划可重复：两个独立目录各跑一遍，清单里的数字完全一致，并等于写死的期望值', { skip: NO_FREECAD }, async () => {
  const [a, b] = await Promise.all([setup(samplePlan()), setup(samplePlan())])
  try {
    const [ra, rb] = await Promise.all([happyPath(a), happyPath(b)])
    const da = digest(ra.manifest)
    const db = digest(rb.manifest)
    assert.deepEqual(da, db)
    assert.equal(da.state, 'COMPLETED')
    assert.equal(da.validation.solids, EXPECTED.solids)
    assert.deepEqual(ra.final.derived.rows.map((row) => row.status), rb.final.derived.rows.map((row) => row.status))
    // 两个目录互不相干：任务 ID 不会重复
    assert.notEqual(a.fc.root, b.fc.root)
    const ids = (r) => r.final.derived.rows.map((row) => row.fc_job_id)
    assert.equal(new Set([...ids(ra), ...ids(rb)]).size, 26)
  } finally {
    await Promise.all([a.cleanup(), b.cleanup()])
  }
})

// 负例：几何检查必须还能拦住错误的输入。每个负例只改计划里的一处，校验失败后导出被取消，任务停在 FAILED
const NEGATIVES = [
  {
    name: '实体数写成组件个数（R3 的错误）',
    mutate: (plan) => { stepOf(plan, 'S12').arguments.expect_solids = 5 },
    message: /实体数量 14，期望 5。各部件实体数都与计划一致（5 个部件）/,
  },
  {
    name: '叶尖半径 260 超出机匣内径 196（越界）',
    mutate: (plan) => { stepOf(plan, 'S06').arguments.tip_radius = 260 },
    message: /FanRotor 在 CasingSegments 之外/,
  },
  {
    name: '外径期望写成 500（比实际大）',
    mutate: (plan) => { stepOf(plan, 'S12').arguments.expect_bbox_diameter_mm = 500 },
    message: /小于期望 500 mm/,
  },
]

test('负例：计数错误、部件越界、外径写错，校验都拦得住，导出被取消，任务是 FAILED 而不是 COMPLETED', { skip: NO_FREECAD }, async () => {
  const cases = await Promise.all(NEGATIVES.map(async (n) => {
    const plan = samplePlan()
    n.mutate(plan)
    return { ...n, t: await setup(plan) }
  }))
  try {
    await Promise.all(cases.map(async (c) => {
      c.records = await runPlan(c.t.fc.root, c.t.plan)
      c.synced = await c.t.sync()
    }))
    for (const c of cases) {
      const byStep = Object.fromEntries(c.records.map((r) => [r.step_id, r]))
      assert.equal(byStep.S12.state, 'FAILED', c.name)
      assert.match(byStep.S12.error, c.message, c.name)
      assert.equal(byStep.S13.state, 'CANCELLED', `${c.name}：后面的导出没有执行`)
      assert.equal(c.synced.job.state, 'FAILED', c.name)
      assert.match(c.synced.job.error, /S12/, c.name)
      const exported = c.synced.derived.rows.find((r) => r.step_id === 'S13')
      assert.equal(exported.status, 'PENDING', `${c.name}：被取消的步骤保持待做`)
      assert.ok(!existsSync(join(c.t.fc.root, 'models', 'exports', `${DOC}.stl`)), `${c.name}：不该有导出文件`)
    }
  } finally {
    await Promise.all(cases.map((c) => c.t.cleanup()))
  }
})

// ---------------------------------------------------------------- 完整 R4 计划（可选）

// R4 的计划是真实任务内容，在 data/plans/ 下，被 .gitignore 排除，克隆出来的仓库里没有，缺了就跳过。
// 整份计划在本机约 45 秒（7 级压气机、5 级涡轮的叶片阵列最耗时）。
test('完整 R4 计划：历史对照值 296 个实体、外径 700、总长 1500、包围盒 700×660×1500、9 个 GLB 部件', {
  skip: NO_FREECAD || (!existsSync(R4_PLAN) && '本机没有 R4 的计划（data/plans/ 不随 Git 分发）') || false,
  timeout: 600_000,
}, async () => {
  const plan = JSON.parse(readFileSync(R4_PLAN, 'utf8'))
  const normalized = normalizePlan(checkPlan(plan).plan, undefined)
  const t = await setup(normalized.plan)
  try {
    const last = normalized.plan.steps.find((s) => s.tool === 'cad_export').step_id
    const validateId = normalized.plan.steps.find((s) => s.tool === 'cad_validate').step_id
    await runPlan(t.fc.root, normalized.plan, { to: validateId })
    await t.sync()
    const review = await withGateway([JSON.stringify(GOOD_REVIEW)], () => makeReviewPreview({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId }, {}))
    assert.equal(review.gate, 'passed', review.error)
    await runPlan(t.fc.root, normalized.plan, { from: last })
    const final = await t.sync()
    assert.equal(final.job.state, 'COMPLETED')
    const m = await t.manifest()
    assert.equal(m.validation.passed, true)
    assert.equal(m.validation.solids, 296)
    assert.ok(Math.abs(m.validation.bbox_mm.x - 700) < 0.5 && Math.abs(m.validation.bbox_mm.y - 660) < 1 && Math.abs(m.validation.bbox_mm.z - 1500) < 0.5, JSON.stringify(m.validation.bbox_mm))
    const d = digest(m)
    assert.equal(d.glbParts, 9)
    assert.equal(d.stepSolids, 296)
    assert.equal(d.stlClosed, true)
    assert.equal(d.glbFacets, d.stlFacets + d.stlRemoved)
  } finally {
    await t.cleanup()
  }
})
