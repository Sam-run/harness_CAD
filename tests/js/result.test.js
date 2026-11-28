// 结果页清单（lib/result.js）：浏览器端右侧"AI CAD 结果"页的数据源。
// 重点：清单随任务同步生成；路径只允许 models/ 下的白名单扩展名；内容没变不重写；旧计划的记录不会写进新计划的清单。
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, mkdir, readFile, rm, stat, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { basename, dirname, join } from 'node:path'
import { createJob, updateJob, loadJob } from '../../lib/jobs.js'
import { syncJob } from '../../lib/progress.js'
import { modelFilePath } from '../../lib/freecad-store.js'
import { buildResult, resultFile, RESULT_VERSION } from '../../lib/result.js'
import { makeJobStatus, statusText } from '../../lib/tools.js'
import { GOOD_PLAN, GOOD_SCENE, FAN_REQUEST } from './helpers/fake-kimi.js'
import { FakeFreecad } from './helpers/fake-freecad.js'

const DOC = 'FanRotor'
const PLAN = {
  ...GOOD_PLAN,
  steps: [
    { step_id: 's1', tool: 'cad_create_document', arguments: { document: DOC } },
    { step_id: 's2', tool: 'cad_create_primitive', arguments: { document: DOC, component_name: 'Hub', primitive_type: 'cylinder', parameters: { radius: 250, height: 120 } }, depends_on: ['s1'] },
    { step_id: 's3', tool: 'cad_validate', arguments: { document: DOC, expect_solids: 1, expect_bbox_diameter_mm: 500 }, depends_on: ['s2'] },
    { step_id: 's4', tool: 'cad_export', arguments: { document: DOC, formats: ['FCStd', 'STEP', 'STL'] }, depends_on: ['s3'] },
    { step_id: 's5', tool: 'cad_render_preview', arguments: { document: DOC }, depends_on: ['s4'] },
  ],
}

async function setup(plan = PLAN) {
  const dataDir = await mkdtemp(join(tmpdir(), 'aicad-data-'))
  const fc = await FakeFreecad.create()
  const job = await createJob(dataDir, { request: FAN_REQUEST })
  await updateJob(dataDir, job.job_id, {}, { state: 'ANALYZING' })
  await updateJob(dataDir, job.job_id, { scene: structuredClone(GOOD_SCENE) }, { state: 'PLANNING' })
  await updateJob(dataDir, job.job_id, { plan, plan_at: new Date(fc.clock * 1000 - 5000).toISOString() }, { state: 'MODELING' })
  const models = join(fc.root, 'models')
  return {
    dataDir,
    fc,
    models,
    jobId: job.job_id,
    sync: () => syncJob(dataDir, fc.root, job.job_id),
    manifest: async () => JSON.parse(await readFile(resultFile(dataDir, await loadJob(dataDir, job.job_id)), 'utf8')),
    cleanup: () => Promise.all([rm(dataDir, { recursive: true, force: true }), fc.cleanup()]),
  }
}

const exportResult = (models) => ({
  files: [
    { format: 'FCStd', path: join(models, 'exports', `${DOC}.FCStd`), bytes: 117011, reimport_objects: 19 },
    { format: 'STEP', path: join(models, 'exports', `${DOC}.step`), bytes: 12035654, reimport_solids: 139, reimport_valid: true },
    { format: 'STL', path: join(models, 'exports', `${DOC}.stl`), bytes: 1253184, reimport_facets: 25062, reimport_closed: true },
  ],
})
const renderResult = (models) => ({
  files: ['iso', 'front'].map((view) => ({ view, path: join(models, 'previews', `${DOC}_${view}.png`), bytes: 100, width: 640, height: 640 })),
})
const validateResult = { passed: true, failures: [], valid: true, solids: 139, volume_mm3: 1.5e8, bbox_mm: { x: 700, y: 700, z: 2225 } }

test('建模中：清单只有步骤进度，没有校验、文件和预览', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    await t.sync()
    const m = await t.manifest()
    assert.equal(m.schema, RESULT_VERSION)
    assert.equal(m.document, DOC)
    assert.equal(m.state, 'MODELING')
    assert.equal(m.steps_completed, 1)
    assert.equal(m.steps_total, 4)
    assert.deepEqual(m.steps.map((s) => s.status), ['COMPLETED', 'PENDING', 'PENDING', 'PENDING', 'PENDING'])
    assert.equal(m.steps[1].target, 'Hub')
    assert.equal(m.validation, null)
    assert.deepEqual(m.exports, { stale: false, rev: null, files: [] })
    assert.deepEqual(m.previews, { stale: false, rev: null, files: [] })
    assert.equal(m.review, null)
    assert.deepEqual(m.components.map((c) => c.id), ['Hub', 'Shaft', 'Blade'])
  } finally {
    await t.cleanup()
  }
})

test('全部完成：带上校验数字、导出文件（含重新导入结果）和预览图，路径都在 models/ 下', async () => {
  const t = await setup()
  try {
    for (const step of PLAN.steps.slice(0, 2)) await t.fc.doneStep(step)
    await t.fc.done('cad_validate', PLAN.steps[2].arguments, validateResult)
    await t.fc.done('cad_export', { ...PLAN.steps[3].arguments }, exportResult(t.models))
    await t.fc.done('cad_render_preview', PLAN.steps[4].arguments, renderResult(t.models))
    await t.sync()
    const m = await t.manifest()
    assert.equal(m.state, 'COMPLETED')
    assert.equal(m.steps_completed, 4)
    assert.deepEqual(m.validation, { stale: false, passed: true, failures: [], valid: true, solids: 139, volume_mm3: 1.5e8, bbox_mm: { x: 700, y: 700, z: 2225 } })
    assert.deepEqual(m.exports.files.map((f) => [f.format, f.name]), [['FCStd', `${DOC}.FCStd`], ['STEP', `${DOC}.step`], ['STL', `${DOC}.stl`]])
    const stl = m.exports.files.find((f) => f.format === 'STL')
    assert.equal(stl.reimport_facets, 25062)
    assert.equal(stl.reimport_closed, true)
    assert.equal(m.exports.files.find((f) => f.format === 'STEP').reimport_solids, 139)
    assert.deepEqual(m.previews.files.map((f) => f.view), ['iso', 'front'])
    for (const f of [...m.exports.files, ...m.previews.files]) assert.ok(f.path.startsWith(`${t.models}/`), f.path)
  } finally {
    await t.cleanup()
  }
})

test('STL 不闭合：清单带上异常边数、被去掉的内部面片数和部件名；闭合的 STL 不带这些字段', async () => {
  const t = await setup()
  try {
    for (const step of PLAN.steps.slice(0, 2)) await t.fc.doneStep(step)
    await t.fc.done('cad_validate', PLAN.steps[2].arguments, validateResult)
    const stl = (extra) => ({ format: 'STL', path: join(t.models, 'exports', `${DOC}.stl`), bytes: 5000, reimport_facets: 100, ...extra })
    await t.fc.done('cad_export', { ...PLAN.steps[3].arguments }, {
      files: [stl({ reimport_closed: false, reimport_nonmanifold_edges: 450, reimport_open_edges: 0, reimport_bad_parts: ['CasingSegments', 7, ''], internal_facets_removed: 0 })],
    })
    await t.sync()
    const bad = (await t.manifest()).exports.files[0]
    assert.equal(bad.reimport_closed, false)
    assert.equal(bad.reimport_nonmanifold_edges, 450)
    assert.equal(bad.reimport_open_edges, 0)
    assert.deepEqual(bad.reimport_bad_parts, ['CasingSegments'])  // 不是字符串或为空的名字丢掉

    await t.fc.done('cad_export', { ...PLAN.steps[3].arguments, overwrite: true }, { files: [stl({ reimport_closed: true, internal_facets_removed: 448 })] })
    await t.sync()
    const ok = (await t.manifest()).exports.files[0]
    assert.equal(ok.internal_facets_removed, 448)
    for (const key of ['reimport_bad_parts', 'reimport_nonmanifold_edges', 'reimport_open_edges']) assert.ok(!(key in ok), key)
  } finally {
    await t.cleanup()
  }
})

test('GLB 导出：带上部件清单（名字、实体数、面片数）和读回的部件数；不是 GLB 的记录不带 parts', async () => {
  const t = await setup()
  try {
    for (const step of PLAN.steps.slice(0, 2)) await t.fc.doneStep(step)
    await t.fc.done('cad_validate', PLAN.steps[2].arguments, validateResult)
    const glb = {
      format: 'GLB', path: join(t.models, 'exports', `${DOC}.glb`), bytes: 312084, reimport_parts: 2, reimport_facets: 1108,
      parts: [{ name: 'Hub', solids: 1, facets: 108 }, { name: 'BladeArray', solids: 24, facets: 1000 }, null, { name: 7 }],
    }
    const stl = { format: 'STL', path: join(t.models, 'exports', `${DOC}.stl`), bytes: 5, parts: [{ name: 'X' }] }
    await t.fc.done('cad_export', PLAN.steps[3].arguments, { files: [stl, glb] })
    await t.sync()
    const { exports } = await t.manifest()
    const g = exports.files.find((f) => f.format === 'GLB')
    assert.equal(g.name, `${DOC}.glb`)
    assert.equal(g.reimport_parts, 2)
    assert.deepEqual(g.parts, [{ name: 'Hub', solids: 1, facets: 108 }, { name: 'BladeArray', solids: 24, facets: 1000 }])
    assert.equal(exports.files.find((f) => f.format === 'STL').parts, undefined)
  } finally {
    await t.cleanup()
  }
})

test('GLB 部件对应到场景组件：按计划步骤的 component_id 带上场景里的 id 和中文名，对不上的不带', async () => {
  const plan = {
    ...PLAN,
    steps: PLAN.steps.map((s) => (s.step_id === 's2' ? { ...s, component_id: 'Hub' } : s)),
  }
  const t = await setup(plan)
  try {
    for (const step of plan.steps.slice(0, 2)) await t.fc.doneStep(step)
    await t.fc.done('cad_validate', plan.steps[2].arguments, validateResult)
    await t.fc.done('cad_export', plan.steps[3].arguments, {
      files: [{ format: 'GLB', path: join(t.models, 'exports', `${DOC}.glb`), bytes: 9, parts: [{ name: 'Hub', solids: 1, facets: 5 }, { name: 'Mystery', solids: 1, facets: 5 }] }],
    })
    await t.sync()
    const g = (await t.manifest()).exports.files[0]
    assert.deepEqual(g.parts[0], { name: 'Hub', solids: 1, facets: 5, component: 'Hub', label: '轮毂' })
    assert.deepEqual(g.parts[1], { name: 'Mystery', solids: 1, facets: 5 })
  } finally {
    await t.cleanup()
  }
})

test('GLB 的扩展名白名单：只认 .glb，目录外和别的扩展名不进清单', async () => {
  const t = await setup()
  try {
    for (const step of PLAN.steps.slice(0, 2)) await t.fc.doneStep(step)
    await t.fc.done('cad_validate', PLAN.steps[2].arguments, validateResult)
    await t.fc.done('cad_export', PLAN.steps[3].arguments, {
      files: [
        { format: 'GLB', path: join(t.models, 'exports', 'a.gltf'), bytes: 1 },
        { format: 'GLB', path: '/tmp/outside.glb', bytes: 1 },
        { format: 'GLB', path: join(t.models, 'exports', 'ok.GLB'), bytes: 1 },
      ],
    })
    await t.sync()
    assert.deepEqual((await t.manifest()).exports.files.map((f) => f.name), ['ok.GLB'])
  } finally {
    await t.cleanup()
  }
})

test('rev 是产生这批文件的 FreeCAD 任务 ID：重新导出后变化，浏览器端据此重读模型', async () => {
  const t = await setup()
  try {
    for (const step of PLAN.steps.slice(0, 2)) await t.fc.doneStep(step)
    await t.fc.done('cad_validate', PLAN.steps[2].arguments, validateResult)
    const first = await t.fc.done('cad_export', PLAN.steps[3].arguments, exportResult(t.models))
    await t.sync()
    assert.equal((await t.manifest()).exports.rev, first)
    assert.match(first, /^fc-[0-9a-f]{12}$/)
    const second = await t.fc.done('cad_export', PLAN.steps[3].arguments, exportResult(t.models))
    await t.sync()
    assert.equal((await t.manifest()).exports.rev, second)
    assert.notEqual(first, second)
  } finally {
    await t.cleanup()
  }
})

test('模型改过之后：校验、导出、预览标为过时，旧自评不再带出', async () => {
  const t = await setup()
  try {
    for (const step of PLAN.steps.slice(0, 2)) await t.fc.doneStep(step)
    await t.fc.done('cad_validate', PLAN.steps[2].arguments, validateResult)
    await t.fc.done('cad_export', PLAN.steps[3].arguments, exportResult(t.models))
    const render = await t.fc.done('cad_render_preview', PLAN.steps[4].arguments, renderResult(t.models))
    await updateJob(t.dataDir, t.jobId, { reviews: [{ at: 'x', fc_job_id: render, views: ['iso'], matches: true, confidence: 0.8, issues: [] }] })
    await t.sync()
    assert.equal((await t.manifest()).review.matches, true, '模型没改时带出自评')

    // 之后再改一个组件
    await t.fc.done('cad_modify_component', { document: DOC, component_name: 'Hub', parameters: { radius: 260 } }, {})
    await t.sync()
    const m = await t.manifest()
    assert.equal(m.state, 'VALIDATING')
    assert.equal(m.validation.stale, true)
    assert.equal(m.exports.stale, true)
    assert.equal(m.previews.stale, true)
    assert.equal(m.review, null, '预览作废后旧自评不再带出')
  } finally {
    await t.cleanup()
  }
})

test('自评：只带和当前预览对应的那一条，问题按严重程度保留，过长文本被截断', async () => {
  const t = await setup()
  try {
    for (const step of PLAN.steps.slice(0, 2)) await t.fc.doneStep(step)
    await t.fc.done('cad_validate', PLAN.steps[2].arguments, validateResult)
    await t.fc.done('cad_export', PLAN.steps[3].arguments, exportResult(t.models))
    const render = await t.fc.done('cad_render_preview', PLAN.steps[4].arguments, renderResult(t.models))
    const issues = [{ view: 'iso', severity: 'major', description: '长'.repeat(500) }, { view: 'all', severity: 'minor', description: '细节不足' }]
    await updateJob(t.dataDir, t.jobId, {
      reviews: [
        { at: 'a', fc_job_id: 'fc-000000000000', views: ['iso'], matches: false, confidence: 0.1, issues: [] },
        { at: 'b', fc_job_id: render, views: ['iso'], matches: false, confidence: 0.6, issues },
      ],
    })
    await t.sync()
    const { review } = await t.manifest()
    assert.equal(review.matches, false)
    assert.equal(review.confidence, 0.6)
    assert.deepEqual(review.issues.map((i) => i.severity), ['major', 'minor'])
    assert.equal(review.issues[0].description.length, 300)
  } finally {
    await t.cleanup()
  }
})

test('失败的步骤带上错误，状态为 FAILED', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    await t.fc.fail(PLAN.steps[1].tool, PLAN.steps[1].arguments, '几何无效')
    await t.sync()
    const m = await t.manifest()
    assert.equal(m.state, 'FAILED')
    assert.equal(m.steps[1].status, 'FAILED')
    assert.equal(m.steps[1].error, '几何无效')
    assert.match(m.error, /s2/)
  } finally {
    await t.cleanup()
  }
})

test('路径白名单：models/ 之外、扩展名不对、不是字符串的路径都不进清单', async () => {
  const t = await setup()
  try {
    for (const step of PLAN.steps.slice(0, 2)) await t.fc.doneStep(step)
    await t.fc.done('cad_validate', PLAN.steps[2].arguments, validateResult)
    await t.fc.done('cad_export', PLAN.steps[3].arguments, {
      files: [
        { format: 'STL', path: '/etc/passwd', bytes: 1 },
        { format: 'STL', path: join(t.models, '..', 'secret.stl'), bytes: 1 },
        { format: 'STL', path: join(t.models, 'exports', 'a.txt'), bytes: 1 },
        { format: 'STEP', path: join(t.models, 'exports', 'ok.STEP'), bytes: 3 },
        { format: 'EXE', path: join(t.models, 'exports', 'x.exe'), bytes: 3 },
        { format: 'STL', path: 42, bytes: 1 },
        { format: 'FCStd', path: join(t.models, 'exports', 'm.stl'), bytes: 1 },
      ],
    })
    await t.sync()
    const { exports } = await t.manifest()
    assert.deepEqual(exports.files.map((f) => f.name), ['ok.STEP'])
  } finally {
    await t.cleanup()
  }
})

test('modelFilePath：目录前缀相同的兄弟目录不算在 models/ 内', () => {
  assert.equal(modelFilePath('/d/fc', '/d/fc/models/exports/a.stl', ['.stl']), '/d/fc/models/exports/a.stl')
  assert.equal(modelFilePath('/d/fc', '/d/fc/models-evil/a.stl', ['.stl']), undefined)
  assert.equal(modelFilePath('/d/fc', '/d/fc/models/a.stl/../../x.stl', ['.stl']), undefined)
  assert.equal(modelFilePath('/d/fc', '/d/fc/models/A.STL', ['.stl']), '/d/fc/models/A.STL')
  assert.equal(modelFilePath('/d/fc', '', ['.stl']), undefined)
  assert.equal(modelFilePath('/d/fc', undefined, ['.stl']), undefined)
})

test('内容没变就不重写文件；有变化才写', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    await t.sync()
    const file = resultFile(t.dataDir, await loadJob(t.dataDir, t.jobId))
    const first = await stat(file)
    await new Promise((r) => setTimeout(r, 15))
    await t.sync()
    assert.equal((await stat(file)).mtimeMs, first.mtimeMs, '没有变化时不写')
    await t.fc.doneStep(PLAN.steps[1])
    await new Promise((r) => setTimeout(r, 15))
    await t.sync()
    assert.ok((await stat(file)).mtimeMs > first.mtimeMs, '有新步骤时重写')
  } finally {
    await t.cleanup()
  }
})

test('清单内容不含时间戳，同样的状态得到同样的文本', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    await t.sync()
    const job = await loadJob(t.dataDir, t.jobId)
    const text = await readFile(resultFile(t.dataDir, job), 'utf8')
    assert.doesNotMatch(text, /\d{4}-\d{2}-\d{2}T/)
    assert.doesNotMatch(text, /submitted|finished|started|updated_at/)
  } finally {
    await t.cleanup()
  }
})

test('文档名里的路径字符被替换，清单不会写到 results/ 之外', async () => {
  const evil = { ...PLAN, steps: PLAN.steps.map((s, i) => (i === 0 ? { ...s, arguments: { document: '../../evil' } } : s)) }
  const t = await setup(evil)
  try {
    // 旧任务没有 result_stem，文件名取 FreeCAD 文档名，必须被净化
    const job = { ...(await loadJob(t.dataDir, t.jobId)), result_stem: undefined }
    const file = resultFile(t.dataDir, job)
    assert.ok(file.startsWith(join(t.dataDir, 'results', t.jobId) + '/'), file)
    assert.match(file, /\.\._\.\._evil\.cad\.json$|_+evil\.cad\.json$/)
    assert.equal(file.includes('/../'), false)
    // 新任务的文件名来自 result_stem，被篡改成路径时同样不能越界
    for (const stem of ['../../evil', '/etc/passwd', '.hidden', 'a/b', '']) {
      const bad = resultFile(t.dataDir, { ...job, result_stem: stem })
      assert.ok(bad === null || dirname(bad) === join(t.dataDir, 'results', t.jobId), `${stem} -> ${bad}`)
      assert.ok(bad === null || !basename(bad).includes('/'), `${stem} -> ${bad}`)
    }
  } finally {
    await t.cleanup()
  }
})

test('新任务一创建就有清单路径（文件名是任务 ID）；旧任务没有计划时没有路径，同步不会写任何文件', async () => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aicad-data-'))
  try {
    const job = await createJob(dataDir, { request: 'x' })
    assert.equal(resultFile(dataDir, job), join(dataDir, 'results', job.job_id, `${job.job_id}.cad.json`))
    assert.equal(resultFile(dataDir, { ...job, result_stem: undefined }), null, '旧任务：没有计划就不知道文档名')
  } finally {
    await rm(dataDir, { recursive: true, force: true })
  }
})

test('同步期间被重新规划：旧计划的进度不写进清单', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    await t.sync()
    const before = await t.manifest()
    assert.equal(before.steps_completed, 1)
    // 模拟：读完记录之后、写回之前，计划被换掉（plan_at 变了）。syncJob 内部用 peek.plan_at 比较
    const { plan_at } = await loadJob(t.dataDir, t.jobId)
    await updateJob(t.dataDir, t.jobId, { plan_at: new Date(Date.parse(plan_at) + 60_000).toISOString(), progress: {} })
    const after = await t.sync()
    // 新 plan_at 在所有记录之后：旧记录都不属于新计划
    assert.equal(after.derived.rows.filter((r) => r.status === 'COMPLETED').length, 0)
    assert.equal((await t.manifest()).steps_completed, 0)
  } finally {
    await t.cleanup()
  }
})

test('cad_job_status 返回清单路径，状态文本里带出它', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    const status = await makeJobStatus({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId })
    assert.equal(status.result_file, join(t.dataDir, 'results', t.jobId, `${t.jobId}.cad.json`))
    assert.match(statusText(status), new RegExp(`结果页清单：${status.result_file.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`))
    // 清单文件确实写出来了
    assert.equal(JSON.parse(await readFile(status.result_file, 'utf8')).job_id, t.jobId)
  } finally {
    await t.cleanup()
  }
})

test('清单还没写出来时 cad_job_status 的 result_file 是 null，不让页面去打开不存在的文件', async () => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aicad-data-'))
  const fc = await FakeFreecad.create()
  try {
    const job = await createJob(dataDir, { request: 'x' })
    await updateJob(dataDir, job.job_id, {}, { state: 'ANALYZING' })
    const status = await makeJobStatus({ dataDir, fcDir: fc.root }).execute({ job_id: job.job_id })
    assert.equal(status.result_file, null)
    assert.doesNotMatch(statusText(status), /结果页清单/)
  } finally {
    await Promise.all([rm(dataDir, { recursive: true, force: true }), fc.cleanup()])
  }
})

test('buildResult 对缺字段的记录不抛错：没有 result 的任务当作没有数据', () => {
  const job = { job_id: 'job-000000000000', state: 'MODELING', request: 'x', plan: PLAN, scene: GOOD_SCENE, reviews: [] }
  const rows = PLAN.steps.map((s) => ({ step_id: s.step_id, tool: s.tool, optional: s.tool === 'cad_render_preview', status: 'COMPLETED', attempts: 1, fc_job_id: 'fc-aaaaaaaaaaaa' }))
  const records = [{ id: 'fc-aaaaaaaaaaaa', tool: 'cad_validate', state: 'COMPLETED', arguments: {}, result: null }]
  const m = buildResult(job, { rows, extra: [], warnings: [] }, records, '/d/fc')
  assert.equal(m.validation, null)
  assert.deepEqual(m.exports.files, [])
  assert.deepEqual(m.previews.files, [])
})

test('清单：最终计划的修复次数和整个任务的重新规划、累计修复分开写，并带上被替换计划的失败', async () => {
  const t = await setup()
  try {
    await updateJob(t.dataDir, t.jobId, {
      repairs: 0,
      plan_history: [{ plan_id: 'old-plan', repairs: 2, failures: [{ step_id: 's3', error: '几何检查未通过：Fan 在 Casing 之外' }], parts: ['A', 'B', 'C'] }],
    })
    const m = JSON.parse(JSON.stringify(buildResult(await loadJob(t.dataDir, t.jobId), { rows: [], extra: [], warnings: [] }, [], t.fc.root)))
    assert.equal(m.repairs, 0)
    assert.equal(m.replans, 1)
    assert.equal(m.repairs_total, 2)
    assert.deepEqual(m.earlier_plans, [{ plan_id: 'old-plan', repairs: 2, failed_step: 's3', error: '几何检查未通过：Fan 在 Casing 之外', parts: 3 }])
  } finally {
    await t.cleanup()
  }
})

test('清单：没有重新规划过时，replans 和 repairs_total 为 0，earlier_plans 为空', async () => {
  const t = await setup()
  try {
    const m = JSON.parse(JSON.stringify(buildResult(await loadJob(t.dataDir, t.jobId), { rows: [], extra: [], warnings: [] }, [], t.fc.root)))
    assert.deepEqual([m.repairs, m.replans, m.repairs_total, m.earlier_plans], [0, 0, 0, []])
  } finally {
    await t.cleanup()
  }
})
