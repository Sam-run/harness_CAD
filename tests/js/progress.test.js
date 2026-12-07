// Node 侧看到执行过程：从 FreeCAD 任务存储推导进度、状态，恢复任务，修复与预览自评。
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, mkdir, writeFile, readFile, rm, symlink } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createJob, loadJob, updateJob, listJobs, statePath, mutateJob } from '../../lib/jobs.js'
import { covers, deriveProgress, syncJob, syncActiveJobs, startRepair, approveRepair, MAX_REPAIRS } from '../../lib/progress.js'
import { readRecords, previewPath, resolveFreecadDir, verifyFreecadDir } from '../../lib/freecad-store.js'
import { makeCreatePlan, makeJobStatus, makeListJobs, makeProposeRepair, makeApproveRepair, makeReviewPreview, makeConfirmDimensions, makeAnalyzeImage, statusText } from '../../lib/tools.js'
import { checkRepair, checkReview } from '../../lib/contracts.js'
import { FAKE_ENV, makeFetch, GOOD_SCENE, GOOD_PLAN, FAN_REQUEST, PNG_BYTES } from './helpers/fake-kimi.js'
import { FakeFreecad } from './helpers/fake-freecad.js'

const DOC = 'FanRotor'

// 计划：文档、轮毂、校验、导出，可选的预览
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
  // 把 Scene 里估算的尺寸标成已确认
  const scene = structuredClone(GOOD_SCENE)
  scene.dimensions.find((d) => d.component_id === 'Shaft').source = 'user_input'
  await updateJob(dataDir, job.job_id, { scene, plan, plan_at: new Date(fc.clock * 1000 - 5000).toISOString() }, { state: 'MODELING' })
  return {
    dataDir,
    fc,
    jobId: job.job_id,
    sync: () => syncJob(dataDir, fc.root, job.job_id),
    load: () => loadJob(dataDir, job.job_id),
    cleanup: () => Promise.all([rm(dataDir, { recursive: true, force: true }), fc.cleanup()]),
  }
}

const statuses = (derived) => Object.fromEntries(derived.rows.map((r) => [r.step_id, r.status]))

test('covers：ignore 只对最外层生效，其余键仍然逐项比较', () => {
  const ignore = new Set(['root_chord'])
  assert.ok(covers({ a: 1, root_chord: 120 }, { a: 1, root_chord: 100 }, ignore))
  assert.ok(covers({ a: 1, root_chord: 120 }, { a: 1 }, ignore), '忽略的键在入参里缺失也算覆盖')
  assert.ok(!covers({ a: 1, root_chord: 120 }, { a: 2, root_chord: 120 }, ignore))
  assert.ok(!covers({ p: { root_chord: 120 } }, { p: { root_chord: 100 } }, ignore), '嵌套里的同名键不忽略')
  assert.ok(!covers({ root_chord: 120 }, { root_chord: 100 }), '默认不忽略任何键')
})

test('covers：计划参数是任务入参的子集，MCP 补的默认值不影响匹配', () => {
  assert.ok(covers({ a: 1, b: { c: 2 } }, { a: 1, b: { c: 2, d: 3 }, overwrite: false }))
  assert.ok(!covers({ a: 1 }, { a: 2 }))
  assert.ok(!covers({ a: 1 }, {}))
  assert.ok(covers({ x: [1, 2] }, { x: [1, 2] }))
  assert.ok(!covers({ x: [1, 2] }, { x: [1, 2, 3] }))
  assert.ok(!covers({ b: { c: 2 } }, { b: 5 }))
})

test('statePath：给出最短合法路径，到不了返回 null', () => {
  assert.deepEqual(statePath('MODELING', 'MODELING'), [])
  assert.deepEqual(statePath('MODELING', 'COMPLETED'), ['VALIDATING', 'EXPORTING', 'COMPLETED'])
  assert.deepEqual(statePath('COMPLETED', 'MODELING'), ['MODELING'])
  assert.deepEqual(statePath('FAILED', 'MODELING'), ['REPAIRING', 'MODELING'])
  assert.equal(statePath('COMPLETED', 'CREATED'), null)
})

test('Node 直接读到 FreeCAD 的执行过程：逐步推进 MODELING -> VALIDATING -> EXPORTING -> COMPLETED', async () => {
  const t = await setup()
  try {
    let r = await t.sync()
    assert.equal(r.job.state, 'MODELING')
    assert.equal(statuses(r.derived).s1, 'PENDING')

    await t.fc.doneStep(PLAN.steps[0])
    await t.fc.doneStep(PLAN.steps[1], { overwrite: false, position: { x: 0, y: 0, z: 0 } }) // MCP 会补默认值
    r = await t.sync()
    assert.deepEqual(statuses(r.derived), { s1: 'COMPLETED', s2: 'COMPLETED', s3: 'PENDING', s4: 'PENDING', s5: 'PENDING' })
    assert.equal(r.job.state, 'VALIDATING')

    await t.fc.doneStep(PLAN.steps[2])
    r = await t.sync()
    assert.equal(r.job.state, 'EXPORTING')

    await t.fc.doneStep(PLAN.steps[3])
    r = await t.sync()
    // 预览是可选步骤：没做也算完成
    assert.equal(r.job.state, 'COMPLETED')
    assert.equal(r.job.progress.s4.status, 'COMPLETED')
    assert.deepEqual((await t.load()).history.map((h) => h.state).slice(-3), ['VALIDATING', 'EXPORTING', 'COMPLETED'])
  } finally {
    await t.cleanup()
  }
})

test('进度不依赖模型上报：任务记录里没有的步骤不会被当成完成，正在执行的显示 RUNNING/QUEUED', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    await t.fc.running(PLAN.steps[1].tool, PLAN.steps[1].arguments)
    let r = await t.sync()
    assert.equal(statuses(r.derived).s2, 'RUNNING')
    assert.equal(r.job.state, 'MODELING')

    const t2 = await setup()
    try {
      await t2.fc.doneStep(PLAN.steps[0])
      await t2.fc.queued(PLAN.steps[1].tool, PLAN.steps[1].arguments)
      r = await t2.sync()
      assert.equal(statuses(r.derived).s2, 'QUEUED')
    } finally {
      await t2.cleanup()
    }
  } finally {
    await t.cleanup()
  }
})

test('失败步骤：任务转为 FAILED，error 带步骤和原因；重做成功后回到正常流程并清掉 error', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    await t.fc.fail(PLAN.steps[1].tool, PLAN.steps[1].arguments, '重新计算失败：Hub: Invalid')
    let r = await t.sync()
    assert.equal(r.job.state, 'FAILED')
    assert.match(r.job.error, /s2.*cad_create_primitive.*重新计算失败/)
    assert.equal(r.derived.rows.find((x) => x.step_id === 's2').error, '重新计算失败：Hub: Invalid')

    // 模型自行重做并成功
    await t.fc.doneStep(PLAN.steps[1])
    r = await t.sync()
    assert.equal(r.job.state, 'VALIDATING')
    assert.equal(r.job.error, null)
    assert.equal(statuses(r.derived).s2, 'COMPLETED')
    assert.equal(r.derived.rows.find((x) => x.step_id === 's2').attempts, 2)
  } finally {
    await t.cleanup()
  }
})

test('模型把校验期望改掉再提交，不算完成计划里的校验步骤', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    await t.fc.doneStep(PLAN.steps[1])
    // 去掉 expect_bbox_diameter_mm 的“放水”校验：入参不覆盖计划
    await t.fc.done('cad_validate', { document: DOC, expect_solids: 1 })
    const r = await t.sync()
    assert.equal(statuses(r.derived).s3, 'PENDING')
    assert.equal(r.derived.extra.length, 1)
    assert.equal(r.derived.extra[0].tool, 'cad_validate')
    assert.equal(r.job.state, 'VALIDATING')
    assert.equal(r.job.extra_jobs.length, 1)
  } finally {
    await t.cleanup()
  }
})

test('导出之后又改了模型：旧的校验和导出作废，任务回到 VALIDATING，不会误报完成', async () => {
  const t = await setup()
  try {
    for (const s of PLAN.steps.slice(0, 4)) await t.fc.doneStep(s)
    let r = await t.sync()
    assert.equal(r.job.state, 'COMPLETED')

    // 用户要求改叶片数：追加一个修改
    await t.fc.done('cad_modify_component', { document: DOC, component_name: 'Params', parameters: { blade_count: 20 } })
    r = await t.sync()
    assert.deepEqual(statuses(r.derived), { s1: 'COMPLETED', s2: 'COMPLETED', s3: 'STALE', s4: 'STALE', s5: 'PENDING' })
    assert.equal(r.job.state, 'VALIDATING')
    assert.equal(r.derived.extra[0].tool, 'cad_modify_component')

    // 重新校验、导出后才完成
    await t.fc.doneStep(PLAN.steps[2])
    await t.fc.doneStep(PLAN.steps[3])
    r = await t.sync()
    assert.equal(r.job.state, 'COMPLETED')
  } finally {
    await t.cleanup()
  }
})

test('先导出后校验会给出警告', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    await t.fc.doneStep(PLAN.steps[1])
    await t.fc.doneStep(PLAN.steps[3])
    await t.fc.doneStep(PLAN.steps[2])
    const r = await t.sync()
    assert.ok(r.derived.warnings.some((w) => w.includes('导出发生在校验之前')))
  } finally {
    await t.cleanup()
  }
})

test('同一步骤失败超过上限，警告提示停止重试', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    for (let i = 0; i < MAX_REPAIRS + 1; i += 1) await t.fc.fail(PLAN.steps[1].tool, PLAN.steps[1].arguments, '几何无效')
    const r = await t.sync()
    assert.ok(r.derived.warnings.some((w) => w.includes('停止重试')))
    assert.match(statusText({ ok: true, ...(await makeJobStatus({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId })) }), /停止重试/)
  } finally {
    await t.cleanup()
  }
})

test('别的文档的任务、计划之前提交的任务都不算这个计划的进度', async () => {
  const t = await setup()
  try {
    await t.fc.done('cad_create_document', { document: 'Other' })
    const old = await t.load()
    // 计划之前的任务：提交时间早于 plan_at
    await writeFile(
      join(t.fc.root, 'jobs', 'results', 'fc-aaaaaaaaaaaa.json'),
      JSON.stringify({ job_id: 'fc-aaaaaaaaaaaa', tool: 'cad_create_document', state: 'COMPLETED', arguments: { document: DOC }, submitted_at: 1000, finished_at: 1001 }),
    )
    const r = await t.sync()
    assert.equal(statuses(r.derived).s1, 'PENDING')
    assert.equal(r.derived.extra.length, 0)
    assert.equal(old.state, 'MODELING')
  } finally {
    await t.cleanup()
  }
})

test('目录不存在：任务保持原样，明确告知看不到执行过程，并给出配置提示', async () => {
  const t = await setup()
  try {
    const status = makeJobStatus({ dataDir: t.dataDir, fcDir: join(t.fc.root, 'does-not-exist') })
    const r = await status.execute({ job_id: t.jobId })
    assert.equal(r.ok, true)
    assert.equal(r.monitoring, false)
    assert.match(r.monitor_problem, /freecadDataDir|AICAD_DATA_DIR/)
    assert.match(r.hint, /不可信/)
    assert.equal((await t.load()).state, 'MODELING')
    assert.match(statusText(r), /警告：看不到 FreeCAD 的执行过程/)
  } finally {
    await t.cleanup()
  }
})

// 之前的缺口：目录存在、里面也有 jobs/ 子目录，但不是 MCP 在写的那个。原先会显示 0/4 且没有任何提示
async function wrongDirectory() {
  const dir = await mkdtemp(join(tmpdir(), 'aicad-wrong-'))
  for (const d of ['queue', 'running', 'results', 'logs']) await mkdir(join(dir, 'jobs', d), { recursive: true })
  return dir
}

test('指错目录（存在但不是 MCP 在写的）：不再显示 0 步完成，而是明确报错并给出两边的路径', async () => {
  const t = await setup()
  const wrong = await wrongDirectory()
  try {
    // MCP 在 t.fc.root 里完成了全部步骤，Node 却被配置指向了 wrong
    for (const step of PLAN.steps.slice(0, 4)) await t.fc.doneStep(step)
    // wrong 里有一个别的 MCP 登记在写的是 t.fc.root：登记放在 wrong 之外，wrong 里没有任何登记
    const r = await makeJobStatus({ dataDir: t.dataDir, fcDir: wrong }).execute({ job_id: t.jobId })
    assert.equal(r.monitoring, false)
    assert.match(r.monitor_problem, /没有找到正在运行的 FreeCAD MCP 登记/)
    assert.ok(r.monitor_problem.includes(wrong), '提示里要有 Node 读的路径')
    assert.equal(r.steps_completed, 0)
    assert.match(r.hint, /不可信/)
    assert.match(r.hint, /不要重复提交/)
    // 任务状态没有被错误数据改写
    assert.equal((await t.load()).state, 'MODELING')
    assert.deepEqual((await t.load()).progress, {})
  } finally {
    await Promise.all([t.cleanup(), rm(wrong, { recursive: true, force: true })])
  }
})

test('登记的目录和 Node 读的目录不是同一个：reason=mismatch，提示里同时写出两边的路径', async () => {
  const mcpDir = await FakeFreecad.create()
  const nodeDir = await wrongDirectory()
  try {
    // 一个存活的 MCP 登记在 nodeDir 里，但它登记的是 mcpDir（比如有人把目录拷贝或配错了）
    const record = await mcpDir.register({ dir: mcpDir.root })
    await mkdir(join(nodeDir, 'instances'), { recursive: true })
    await writeFile(join(nodeDir, 'instances', `${process.pid}.json`), JSON.stringify(record))
    const v = await verifyFreecadDir(nodeDir)
    assert.equal(v.ok, false)
    assert.equal(v.reason, 'mismatch')
    assert.ok(v.message.includes(nodeDir) && v.message.includes(mcpDir.root))
    assert.deepEqual(v.detail.mcp_dirs, [mcpDir.root])
  } finally {
    await Promise.all([mcpDir.cleanup(), rm(nodeDir, { recursive: true, force: true })])
  }
})

test('同一个目录的不同写法（符号链接）通过核对：按 inode 判断，不是比较路径字符串', async () => {
  const t = await setup()
  const holder = await mkdtemp(join(tmpdir(), 'aicad-link-'))
  try {
    const link = join(holder, 'fc-link')
    await symlink(t.fc.root, link)
    const v = await verifyFreecadDir(link)
    assert.equal(v.ok, true, v.message)
    // 通过符号链接也能读到进度
    await t.fc.doneStep(PLAN.steps[0])
    const r = await makeJobStatus({ dataDir: t.dataDir, fcDir: link }).execute({ job_id: t.jobId })
    assert.equal(r.monitoring, true)
    assert.equal(r.steps_completed, 1)
  } finally {
    await Promise.all([t.cleanup(), rm(holder, { recursive: true, force: true })])
  }
})

test('MCP 进程已退出：残留的登记不算数，提示 MCP 没有运行', async () => {
  const t = await setup()
  try {
    assert.equal((await verifyFreecadDir(t.fc.root)).ok, true)
    const dead = await verifyFreecadDir(t.fc.root, { alive: () => false })
    assert.equal(dead.ok, false)
    assert.equal(dead.reason, 'no_instance')
    assert.equal(dead.detail.stale_registrations, 1)
    assert.match(dead.message, /没有启动|没有找到正在运行/)
  } finally {
    await t.cleanup()
  }
})

test('多个 MCP 登记在同一目录：任意一个存活且目录一致就通过；格式不对或坏的登记被忽略', async () => {
  const t = await setup()
  try {
    await writeFile(join(t.fc.root, 'instances', '777.json'), '{ 坏的')
    await writeFile(join(t.fc.root, 'instances', '778.json'), JSON.stringify({ schema: 99, pid: 778, data_dir: '/x', dev: '1', ino: '1' }))
    await writeFile(join(t.fc.root, 'instances', '779.json'), JSON.stringify({ schema: 1, pid: 779, data_dir: '/x', dev: 1, ino: 1 })) // 数字类型：格式不对
    await t.fc.register({ pid: 4242 })
    const only4242 = await verifyFreecadDir(t.fc.root, { alive: (pid) => pid === 4242 })
    assert.equal(only4242.ok, true)
    const none = await verifyFreecadDir(t.fc.root, { alive: (pid) => ![process.pid, 4242].includes(pid) })
    assert.equal(none.ok, false)
  } finally {
    await t.cleanup()
  }
})

test('核对不通过时，修复和预览自评也拒绝，不调用 Kimi', async () => {
  const t = await setup(BLADE_PLAN)
  const wrong = await wrongDirectory()
  try {
    await t.fc.doneStep(BLADE_PLAN.steps[0])
    await t.fc.fail(BLADE_PLAN.steps[1].tool, BLADE_PLAN.steps[1].arguments, '叶片几何无效')
    await t.sync() // 在正确目录里同步一次，任务进入 FAILED
    assert.equal((await t.load()).state, 'FAILED')

    const repair = await withGateway([JSON.stringify(REPAIR)], async (calls) => {
      const r = await makeProposeRepair({ dataDir: t.dataDir, fcDir: wrong }).execute({ job_id: t.jobId }, {})
      assert.equal(calls.length, 0)
      return r
    })
    assert.equal(repair.ok, false)
    assert.match(repair.error, /没有找到正在运行的 FreeCAD MCP 登记/)
    assert.equal((await t.load()).repairs, 0, '没有消耗修复次数')

    const review = await withGateway([], async (calls) => {
      const r = await makeReviewPreview({ dataDir: t.dataDir, fcDir: wrong }).execute({ job_id: t.jobId }, {})
      assert.equal(calls.length, 0)
      return r
    })
    assert.equal(review.ok, false)
    assert.match(review.error, /无法确认预览图来自哪个模型/)
  } finally {
    await Promise.all([t.cleanup(), rm(wrong, { recursive: true, force: true })])
  }
})

test('后台同步：核对不通过时不改任何任务；核对只做一次', async () => {
  const t = await setup()
  const wrong = await wrongDirectory()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    const before = (await t.load()).updated_at
    assert.deepEqual(await syncActiveJobs(t.dataDir, wrong), [])
    assert.equal((await t.load()).updated_at, before)
    assert.deepEqual(await syncActiveJobs(t.dataDir, t.fc.root), [t.jobId])
  } finally {
    await Promise.all([t.cleanup(), rm(wrong, { recursive: true, force: true })])
  }
})

test('损坏的任务文件和格式不对的文件被跳过，不影响其他记录', async () => {
  const t = await setup()
  try {
    await writeFile(join(t.fc.root, 'jobs', 'results', 'fc-bbbbbbbbbbbb.json'), '{ 坏的')
    await writeFile(join(t.fc.root, 'jobs', 'results', 'not-a-job.json'), '{}')
    await t.fc.doneStep(PLAN.steps[0])
    const records = await readRecords(t.fc.root)
    assert.equal(records.length, 1)
    assert.equal((await t.sync()).job.progress.s1.status, 'COMPLETED')
  } finally {
    await t.cleanup()
  }
})

test('同步只在有变化时写文件；并发同步和工具写入不会互相覆盖', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    const first = await t.sync()
    const again = await t.sync()
    assert.equal(again.job.updated_at, first.job.updated_at, '没有变化不应改写')

    await Promise.all([
      t.sync(),
      t.sync(),
      mutateJob(t.dataDir, t.jobId, () => ({ patch: { reviews: [{ marker: 1 }] } })),
      t.sync(),
    ])
    const job = await t.load()
    assert.deepEqual(job.reviews, [{ marker: 1 }])
    assert.equal(job.progress.s1.status, 'COMPLETED')
  } finally {
    await t.cleanup()
  }
})

test('后台同步：syncActiveJobs 推进进行中的任务，已完成或没有计划的任务不动', async () => {
  const t = await setup()
  try {
    const idle = await createJob(t.dataDir, { request: 'x' })
    await t.fc.doneStep(PLAN.steps[0])
    const changed = await syncActiveJobs(t.dataDir, t.fc.root)
    assert.deepEqual(changed, [t.jobId])
    assert.equal((await loadJob(t.dataDir, idle.job_id)).state, 'CREATED')
    assert.equal((await t.load()).progress.s1.status, 'COMPLETED')
  } finally {
    await t.cleanup()
  }
})

test('会话中断后恢复：cad_list_jobs 找回任务，cad_job_status 给出真实进度和下一步', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    await t.fc.doneStep(PLAN.steps[1])
    const listed = await makeListJobs({ dataDir: t.dataDir }).execute({})
    assert.equal(listed.jobs[0].job_id, t.jobId)
    assert.match(listed.jobs[0].request, /轴流风扇/)

    const status = await makeJobStatus({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId })
    assert.equal(status.state, 'VALIDATING')
    assert.equal(status.steps_completed, 2)
    assert.equal(status.steps_total, 4)
    assert.equal(status.next_step.step_id, 's3')
    assert.deepEqual(status.next_step.arguments, PLAN.steps[2].arguments)
    const text = statusText(status)
    assert.match(text, /s1 \| cad_create_document \| COMPLETED/)
    assert.match(text, /下一步：s3 \| cad_validate/)
    assert.doesNotMatch(text, /Scene/)
  } finally {
    await t.cleanup()
  }
})

test('cad_create_plan 重新规划：记下 plan_at，旧计划的执行记录不再算数', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    assert.equal((await t.sync()).job.progress.s1.status, 'COMPLETED')
    await updateJob(t.dataDir, t.jobId, { error: 'x', confirmations: [{ component_id: 'Shaft', name: 'diameter', value: 120 }] }, { state: 'FAILED' })

    const oldFetch = globalThis.fetch
    const saved = Object.fromEntries(Object.keys(FAKE_ENV).map((k) => [k, process.env[k]]))
    Object.assign(process.env, FAKE_ENV)
    globalThis.fetch = makeFetch([JSON.stringify(GOOD_PLAN)]).fetchImpl
    try {
      const before = Date.now()
      const r = await makeCreatePlan({ dataDir: t.dataDir }).execute({ job_id: t.jobId }, {})
      assert.equal(r.ok, true, r.error)
      const job = await t.load()
      assert.ok(Date.parse(job.plan_at) >= before)
      assert.deepEqual(job.progress, {})
      assert.equal(job.repairs, 0)
    } finally {
      globalThis.fetch = oldFetch
      for (const [k, v] of Object.entries(saved)) (v === undefined ? delete process.env[k] : (process.env[k] = v))
    }
  } finally {
    await t.cleanup()
  }
})

// ---------------------------------------------------------------- 修复

// 修复用例用叶片计划：叶片有可自行调整的内部参数（sections、overlap_into_hub）
const BLADE_ARGS = { document: DOC, component_name: 'Blade', hub_radius: 250, tip_radius: 900, root_chord: 120, tip_chord: 80, thickness_ratio: 0.12, twist_deg: 25 }
const BLADE_PLAN = {
  ...PLAN,
  steps: [
    PLAN.steps[0],
    { step_id: 's2', tool: 'cad_create_blade', arguments: BLADE_ARGS, depends_on: ['s1'] },
    { step_id: 's3', tool: 'cad_validate', arguments: { document: DOC, expect_solids: 1 }, depends_on: ['s2'] },
    { step_id: 's4', tool: 'cad_export', arguments: { document: DOC, formats: ['FCStd'] }, depends_on: ['s3'] },
  ],
}
const REPAIR = {
  diagnosis: '放样截面太少，叶片自交',
  strategy: 'geometry',
  can_auto_repair: true,
  needs_user: false,
  actions: [],
  retry_step: { step_id: 's2', arguments: { ...BLADE_ARGS, sections: 8 } },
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

test('checkRepair：用户给定尺寸、全局参数、覆盖文件、放宽校验都强制要求用户确认，不信任模型的 needs_user', () => {
  const failedStep = { step_id: 's2', tool: 'cad_create_blade', arguments: { document: DOC, component_name: 'Blade', hub_radius: 250, tip_radius: 900, root_chord: 120, tip_chord: 80, thickness_ratio: 0.12, twist_deg: 25 } }
  const base = (retryArgs) => ({ diagnosis: 'd', strategy: 'parameter', can_auto_repair: true, needs_user: false, actions: [], retry_step: { step_id: 's2', arguments: { ...failedStep.arguments, ...retryArgs } } })

  const ok = checkRepair(base({ sections: 8 }), { failedStep, document: DOC })
  assert.deepEqual(ok.errors, [])
  assert.equal(ok.repair.needs_user, false)

  for (const [label, retry] of [['改叶尖半径', { tip_radius: 800 }], ['改扭转角', { twist_deg: 10 }]]) {
    const r = checkRepair(base(retry), { failedStep, document: DOC })
    assert.deepEqual(r.errors, [], label)
    assert.equal(r.repair.needs_user, true, label)
    assert.ok(r.repair.user_question, label)
  }

  const params = checkRepair({ diagnosis: 'd', strategy: 'parameter', can_auto_repair: true, actions: [{ tool: 'cad_modify_component', arguments: { document: DOC, component_name: 'Params', parameters: { blade_count: 12 } } }] }, { failedStep, document: DOC })
  assert.equal(params.repair.needs_user, true)

  const exportStep = { step_id: 's4', tool: 'cad_export', arguments: { document: DOC, formats: ['FCStd'] } }
  const overwrite = checkRepair({ diagnosis: 'd', strategy: 'parameter', can_auto_repair: true, actions: [], retry_step: { step_id: 's4', arguments: { ...exportStep.arguments, overwrite: true } } }, { failedStep: exportStep, document: DOC })
  assert.deepEqual(overwrite.errors, [])
  assert.equal(overwrite.repair.needs_user, true)
  assert.ok(overwrite.repair.reasons.some((r) => r.includes('覆盖')))

  const tunable = checkRepair({ diagnosis: 'd', strategy: 'geometry', can_auto_repair: true, actions: [{ tool: 'cad_modify_component', arguments: { document: DOC, component_name: 'Blade', parameters: { Sections: 8 } } }] }, { failedStep, document: DOC })
  assert.equal(tunable.repair.needs_user, false)
})

test('checkRepair：拒绝未登记的工具、带代码的参数、别的文档、没有变化的重试、自相矛盾的方案', () => {
  const failedStep = { step_id: 's2', tool: 'cad_create_primitive', arguments: PLAN.steps[1].arguments }
  const check = (r) => checkRepair({ diagnosis: 'd', strategy: 'parameter', can_auto_repair: true, ...r }, { failedStep, document: DOC }).errors
  assert.ok(check({ actions: [{ tool: 'run_python', arguments: {} }] }).length)
  assert.ok(check({ actions: [{ tool: 'cad_modify_component', arguments: { document: DOC, component_name: 'Hub', parameters: { Radius: 1 }, code: 'import os' } }] }).some((e) => e.includes('code')))
  assert.ok(check({ actions: [{ tool: 'cad_modify_component', arguments: { document: 'Other', component_name: 'Hub', parameters: { Radius: 1 } } }] }).some((e) => e.includes('document')))
  assert.ok(check({ actions: [], retry_step: { step_id: 's2', arguments: PLAN.steps[1].arguments } }).some((e) => e.includes('完全相同')))
  assert.ok(check({ actions: [], retry_step: { step_id: 's9', arguments: PLAN.steps[1].arguments } }).some((e) => e.includes('s2')))
  assert.ok(check({ actions: [] }).some((e) => e.includes('actions 或 retry_step')))
  assert.ok(checkRepair({ diagnosis: 'd', strategy: 'none', can_auto_repair: false, actions: [{ tool: 'cad_modify_component', arguments: { document: DOC, component_name: 'Hub', parameters: { a: 1 } } }] }, { failedStep, document: DOC }).errors.length)
})

async function failedJob() {
  const t = await setup(BLADE_PLAN)
  await t.fc.doneStep(BLADE_PLAN.steps[0])
  await t.fc.fail(BLADE_PLAN.steps[1].tool, BLADE_PLAN.steps[1].arguments, '叶片几何无效：solids=0', '[10:00:01] 失败：叶片几何无效')
  await t.sync()
  return t
}

test('cad_propose_repair：失败原因取自 FreeCAD 记录，方案通过校验后才消耗修复次数，状态进入 REPAIRING', async () => {
  const t = await failedJob()
  try {
    const repair = makeProposeRepair({ dataDir: t.dataDir, fcDir: t.fc.root })
    // 方案不合法（缺必填字段）：重试仍不合法就失败，不消耗次数
    const bad = await withGateway([JSON.stringify({ diagnosis: 'x' }), JSON.stringify({ diagnosis: 'x' })], () => repair.execute({ job_id: t.jobId }, {}))
    assert.equal(bad.ok, false)
    let job = await t.load()
    assert.equal(job.repairs, 0)
    assert.equal(job.state, 'FAILED')

    const r = await withGateway([JSON.stringify(REPAIR)], async (calls) => {
      const out = await repair.execute({ job_id: t.jobId }, {})
      const prompt = calls[0].body.messages.at(-1).content
      assert.match(prompt, /叶片几何无效：solids=0/, '错误信息来自 FreeCAD 任务记录')
      assert.match(prompt, /\[10:00:01\]/, '带上日志末尾')
      return out
    })
    assert.equal(r.ok, true, r.error)
    assert.equal(r.state, 'REPAIRING')
    assert.equal(r.step_id, 's2')
    assert.equal(r.repairs, 1)
    assert.equal(r.repairs_left, MAX_REPAIRS - 1)
    job = await t.load()
    assert.equal(job.repair_log.length, 1)
    assert.equal(job.repair_log[0].step_id, 's2')
    assert.ok(job.repair_at)
  } finally {
    await t.cleanup()
  }
})

test('修复流程：REPAIRING 下重做成功回到正常流程；再次失败回到 FAILED，修复次数用尽后拒绝', async () => {
  const t = await failedJob()
  try {
    const repair = makeProposeRepair({ dataDir: t.dataDir, fcDir: t.fc.root })
    // 每一轮换一个截面数：重复相同的参数会被 checkRepair 拒绝，这里用不同的方案
    let current = BLADE_ARGS
    for (let round = 1; round <= MAX_REPAIRS; round += 1) {
      const next = { ...BLADE_ARGS, sections: 4 + round }
      const plan = { ...REPAIR, diagnosis: `方案 ${round}`, retry_step: { step_id: 's2', arguments: next } }
      const r = await withGateway([JSON.stringify(plan)], () => repair.execute({ job_id: t.jobId }, {}))
      assert.equal(r.ok, true, `第 ${round} 次：${r.error}`)
      assert.equal(r.repairs, round)
      assert.equal((await t.load()).state, 'REPAIRING')
      // 按方案重做，仍然失败
      await t.fc.fail('cad_create_blade', next, `还是失败 ${round}`)
      assert.equal((await t.sync()).job.state, 'FAILED')
      current = next
    }
    assert.equal(current.sections, 4 + MAX_REPAIRS)
    const last = await withGateway([], () => repair.execute({ job_id: t.jobId }, {}))
    assert.equal(last.ok, false)
    assert.equal(last.limit_reached, true)
    assert.match(last.error, /修复上限/)
    assert.equal((await t.load()).repairs, MAX_REPAIRS)
    // 提示里不再建议修复，而是停止并报告
    assert.match((await makeJobStatus({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId })).hint, /停止|用完/)
  } finally {
    await t.cleanup()
  }
})

test('修复成功：REPAIRING 下重做通过，状态继续推进并清掉 error；之前的失败不会让任务卡在 REPAIRING', async () => {
  const t = await failedJob()
  try {
    await withGateway([JSON.stringify(REPAIR)], () => makeProposeRepair({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId }, {}))
    // 修复开始后，旧的失败记录仍在，但它早于 repair_at，任务保持 REPAIRING 而不是回到 FAILED
    assert.equal((await t.sync()).job.state, 'REPAIRING')
    // 按修复方案用新参数重做
    await t.fc.done('cad_create_blade', REPAIR.retry_step.arguments)
    const r = await t.sync()
    assert.equal(r.job.state, 'VALIDATING')
    assert.equal(r.job.error, null)
    assert.equal(r.job.repairs, 1)
  } finally {
    await t.cleanup()
  }
})


// 装配计划：三个单实体部件。compound 时最终实体数是 3；fuse 时取决于几何，推算不出来
function assemblyPlan(mode, expectSolids) {
  const prim = (name) => ({ step_id: `p_${name}`, tool: 'cad_create_primitive', arguments: { document: DOC, component_name: name, primitive_type: 'cylinder', parameters: { radius: 5, height: 10 } }, depends_on: ['s1'] })
  return {
    ...GOOD_PLAN,
    steps: [
      PLAN.steps[0],
      prim('A'), prim('B'), prim('C'),
      { step_id: 'asm', tool: 'cad_assemble', arguments: { document: DOC, assembly_name: 'Asm', components: ['A', 'B', 'C'], mode }, depends_on: ['p_A', 'p_B', 'p_C'] },
      { step_id: 'val', tool: 'cad_validate', arguments: { document: DOC, component_name: 'Asm', expect_solids: expectSolids }, depends_on: ['asm'] },
    ],
    validation: { expect_solids: expectSolids },
  }
}

// 装配计划跑到校验失败：返回任务和失败的 FreeCAD 任务 ID
async function failedAssembly(mode, expectSolids) {
  const plan = assemblyPlan(mode, expectSolids)
  const t = await setup(plan)
  for (const step of plan.steps.slice(0, 5)) await t.fc.doneStep(step)
  const failId = await t.fc.fail('cad_validate', plan.steps[5].arguments, `几何检查未通过：实体数量 ${mode === 'fuse' ? 3 : 1}，期望 ${expectSolids}`)
  await t.sync()
  return { t, plan, failId }
}

// 修复允许调 root_chord、tip_chord、thickness_ratio，它们在 cad_create_blade 里都是必填，计划一定写了值。
// 重做用了新值，记录和计划步骤的参数就不再相等；认领不上，s2 一直是 FAILED，任务卡在 REPAIRING
test('修复成功：重做改了计划里已写的参数（root_chord），重做被认领，校验作废后回到 VALIDATING', async () => {
  const t = await failedJob()
  try {
    const retry = { ...BLADE_ARGS, root_chord: 100 } // 计划里是 120
    const plan = { ...REPAIR, retry_step: { step_id: 's2', arguments: retry } }
    await withGateway([JSON.stringify(plan)], () => makeProposeRepair({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId }, {}))
    await t.fc.done('cad_create_blade', retry)
    const r = await t.sync()
    assert.deepEqual(r.derived.rows.filter((row) => row.step_id === 's2').map((row) => row.status), ['COMPLETED'], '重做没有被认领到 s2')
    assert.deepEqual(r.derived.extra, [])
    assert.equal(r.job.state, 'VALIDATING')
    assert.equal(r.job.error, null)
  } finally {
    await t.cleanup()
  }
})

test('cad_propose_repair：不需要确认的方案把重做参数写回计划，需要确认的不动计划', async () => {
  const retry = { ...BLADE_ARGS, root_chord: 100 }
  const propose = async (t, plan) => withGateway([JSON.stringify(plan)], () => makeProposeRepair({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId }, {}))

  const t1 = await failedJob()
  const t2 = await failedJob()
  try {
    const original = (await t1.load()).plan
    // 方案要用户确认：还没获批，计划保持原样
    const asked = await propose(t1, { ...REPAIR, needs_user: true, user_question: '要改叶根弦长吗？', retry_step: { step_id: 's2', arguments: retry } })
    assert.equal(asked.ok, true, asked.error)
    assert.deepEqual((await t1.load()).plan, original)

    // 不需要确认：s2 改成重做用的参数，其他步骤不变
    const done = await propose(t2, { ...REPAIR, retry_step: { step_id: 's2', arguments: retry } })
    assert.equal(done.ok, true, done.error)
    const plan = (await t2.load()).plan
    assert.deepEqual(plan.steps[1].arguments, retry)
    assert.deepEqual(plan.steps.filter((_, i) => i !== 1), original.steps.filter((_, i) => i !== 1))
  } finally {
    await Promise.all([t1.cleanup(), t2.cleanup()])
  }
})

test('修复：方案里的步骤不在计划里，计划保持原样也不报错', async () => {
  const t = await failedJob()
  try {
    const original = (await t.load()).plan
    await startRepair(t.dataDir, t.jobId, { ...REPAIR, step_id: 's2', retry_step: { step_id: 's99', arguments: BLADE_ARGS } }, [])
    assert.deepEqual((await t.load()).plan, original)
  } finally {
    await t.cleanup()
  }
})

test('修复：不在可调名单里的参数（tip_radius）改了，重做不被认领，不会绕过用户确认', async () => {
  const t = await failedJob()
  try {
    const failId = (await t.load()).progress.s2.fc_job_id // 修复开始前已经失败的那次任务
    await startRepair(t.dataDir, t.jobId, { ...REPAIR, step_id: 's2' }, [failId])
    await t.fc.done('cad_create_blade', { ...BLADE_ARGS, tip_radius: 800 })
    const r = await t.sync()
    assert.deepEqual(r.derived.rows.filter((row) => row.step_id === 's2').map((row) => row.status), ['FAILED'])
    assert.equal(r.derived.extra.length, 1)
    assert.equal(r.job.state, 'REPAIRING')
  } finally {
    await t.cleanup()
  }
})

test('修复：认领放宽可调参数，方案没写回计划时重做也被认领', async () => {
  const t = await failedJob()
  try {
    await startRepair(t.dataDir, t.jobId, { ...REPAIR, step_id: 's2', needs_user: true }, []) // 不写回
    assert.equal((await t.load()).plan.steps[1].arguments.root_chord, 120)
    await t.fc.done('cad_create_blade', { ...BLADE_ARGS, root_chord: 100 })
    const r = await t.sync()
    assert.deepEqual(r.derived.rows.filter((row) => row.step_id === 's2').map((row) => row.status), ['COMPLETED'])
    assert.equal(r.job.state, 'VALIDATING')
  } finally {
    await t.cleanup()
  }
})

test('checkRepair：装配方式改了要用户确认，缺省和显式 fuse 视为相同', () => {
  const asmArgs = assemblyPlan('fuse', 1).steps[4].arguments
  const check = (original, retry) => checkRepair(
    { diagnosis: 'd', strategy: 'parameter', can_auto_repair: true, needs_user: false, actions: [], retry_step: { step_id: 'asm', arguments: retry } },
    { failedStep: { step_id: 'asm', tool: 'cad_assemble', arguments: original }, document: DOC },
  )
  const out = check(asmArgs, { ...asmArgs, mode: 'compound' })
  assert.deepEqual(out.errors, [])
  assert.equal(out.repair.needs_user, true)
  assert.ok(out.repair.reasons.some((r) => r.includes('fuse') && r.includes('compound') && r.includes('实体数')))
  assert.equal(check({ ...asmArgs, mode: 'compound' }, asmArgs).repair.needs_user, true)
  const { mode: _drop, ...noMode } = asmArgs
  const explicit = check(noMode, { ...asmArgs, mode: 'fuse', assembly_name: 'Asm2' })
  assert.ok(!explicit.repair.reasons.some((r) => r.includes('装配方式')))
})

test('装配方式改了：同意后回写，实体数期望按新计划重算；同意之前计划不动，提示要先问用户', async () => {
  const { t, plan, failId } = await failedAssembly('fuse', 1)
  try {
    const newArgs = { ...plan.steps[4].arguments, mode: 'compound' }
    await startRepair(t.dataDir, t.jobId, { ...REPAIR, step_id: 'asm', needs_user: true, retry_step: { step_id: 'asm', arguments: newArgs } }, [failId])
    const before = await t.load()
    assert.equal(before.plan.steps[4].arguments.mode, 'fuse')
    assert.equal(before.plan.steps[5].arguments.expect_solids, 1)
    const status = await makeJobStatus({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId })
    assert.match(status.hint, /ask_user/)
    assert.match(status.hint, /cad_approve_repair/)

    const done = await approveRepair(t.dataDir, t.jobId, '同意改成 compound')
    assert.equal(done.step_id, 'asm')
    assert.deepEqual(done.notes, ['装配方式 fuse -> compound，实体数期望 1 -> 3'])
    assert.deepEqual(done.job.plan.steps[4].arguments, newArgs)
    assert.equal(done.job.plan.steps[5].arguments.expect_solids, 3)
    assert.equal(done.job.plan.validation.expect_solids, 3)
    const logged = done.job.repair_log.at(-1)
    assert.equal(logged.approval_note, '同意改成 compound')
    assert.ok(logged.approved_at)
    assert.doesNotMatch((await makeJobStatus({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId })).hint, /ask_user/)

    // 按新参数重做 asm，仍然是计划里的 asm 步骤
    await t.fc.done('cad_assemble', newArgs)
    const r = await t.sync()
    assert.deepEqual(r.derived.rows.filter((row) => row.step_id === 'asm').map((row) => row.status), ['COMPLETED'])
    assert.equal(r.job.state, 'VALIDATING')
  } finally {
    await t.cleanup()
  }
})

test('装配方式改成 fuse：实体数推算不出来，期望保持原值并写明，不悄悄放宽', async () => {
  const { t, plan, failId } = await failedAssembly('compound', 3)
  try {
    const newArgs = { ...plan.steps[4].arguments, mode: 'fuse' }
    await startRepair(t.dataDir, t.jobId, { ...REPAIR, step_id: 'asm', needs_user: true, retry_step: { step_id: 'asm', arguments: newArgs } }, [failId])
    const done = await approveRepair(t.dataDir, t.jobId)
    assert.equal(done.job.plan.steps[5].arguments.expect_solids, 3)
    assert.equal(done.notes.length, 1)
    assert.match(done.notes[0], /推算不出来/)
    assert.match(done.notes[0], /期望 3/)
  } finally {
    await t.cleanup()
  }
})

test('同意修复：状态不对、方案不需要确认、重复同意都被拒绝，不改计划', async () => {
  const t = await failedJob()
  const t2 = await failedJob()
  try {
    // 不在 REPAIRING
    await assert.rejects(() => approveRepair(t.dataDir, t.jobId), /REPAIRING/)
    // 方案不需要确认：不能用同意来改计划
    const failId = (await t.load()).progress.s2.fc_job_id
    await startRepair(t.dataDir, t.jobId, { ...REPAIR, step_id: 's2' }, [failId])
    const afterStart = (await t.load()).plan
    await assert.rejects(() => approveRepair(t.dataDir, t.jobId), /不需要用户确认/)
    assert.deepEqual((await t.load()).plan, afterStart)
    // 需要确认的方案：同意一次之后不能再同意
    const failId2 = (await t2.load()).progress.s2.fc_job_id
    await startRepair(t2.dataDir, t2.jobId, { ...REPAIR, step_id: 's2', needs_user: true }, [failId2])
    await approveRepair(t2.dataDir, t2.jobId)
    await assert.rejects(() => approveRepair(t2.dataDir, t2.jobId), /已经记录过/)
  } finally {
    await Promise.all([t.cleanup(), t2.cleanup()])
  }
})

test('同意修复：方案没有重做步骤，只记录同意不改计划；需要确认的方案写回的是同意的那一组参数', async () => {
  const t = await failedJob()
  const t2 = await failedJob()
  try {
    const original = (await t.load()).plan
    const failId = (await t.load()).progress.s2.fc_job_id
    await startRepair(t.dataDir, t.jobId, { ...REPAIR, step_id: 's2', needs_user: true, retry_step: null }, [failId])
    const done = await approveRepair(t.dataDir, t.jobId, '好')
    assert.equal(done.step_id, null)
    assert.deepEqual(done.notes, [])
    assert.deepEqual(done.job.plan, original)
    assert.ok(done.job.repair_log.at(-1).approved_at)

    const retry = { ...BLADE_ARGS, tip_radius: 800 } // 用户给定的尺寸，要确认
    const original2 = (await t2.load()).plan
    const failId2 = (await t2.load()).progress.s2.fc_job_id
    await startRepair(t2.dataDir, t2.jobId, { ...REPAIR, step_id: 's2', needs_user: true, retry_step: { step_id: 's2', arguments: retry } }, [failId2])
    assert.deepEqual((await t2.load()).plan, original2)
    const done2 = await approveRepair(t2.dataDir, t2.jobId)
    assert.deepEqual(done2.job.plan.steps[1].arguments, retry)
    assert.deepEqual(done2.job.plan.steps.filter((_, i) => i !== 1), original2.steps.filter((_, i) => i !== 1))
    await t2.fc.done('cad_create_blade', retry)
    const r = await t2.sync()
    assert.deepEqual(r.derived.rows.filter((row) => row.step_id === 's2').map((row) => row.status), ['COMPLETED'])
    assert.equal(r.job.state, 'VALIDATING')
  } finally {
    await Promise.all([t.cleanup(), t2.cleanup()])
  }
})

test('cad_approve_repair：用户同意后写回计划，返回里写明调整；状态不对时返回错误而不是抛异常', async () => {
  const { t, plan, failId } = await failedAssembly('fuse', 1)
  try {
    const approve = makeApproveRepair({ dataDir: t.dataDir, fcDir: t.fc.root })
    const early = await approve.execute({ job_id: t.jobId }, {})
    assert.equal(early.ok, false)
    assert.match(early.error, /REPAIRING/)

    const newArgs = { ...plan.steps[4].arguments, mode: 'compound' }
    await startRepair(t.dataDir, t.jobId, { ...REPAIR, step_id: 'asm', needs_user: true, retry_step: { step_id: 'asm', arguments: newArgs } }, [failId])
    const ok = await approve.execute({ job_id: t.jobId, note: '同意' }, {})
    assert.equal(ok.ok, true, ok.error)
    assert.equal(ok.step_id, 'asm')
    assert.equal(ok.state, 'REPAIRING')
    const text = approve.output.render({}, ok)[0].text
    assert.match(text, /asm 的参数已改成方案里重做用的那一组/)
    assert.match(text, /实体数期望 1 -> 3/)
    assert.equal((await t.load()).plan.steps[5].arguments.expect_solids, 3)
  } finally {
    await t.cleanup()
  }
})

// Kimi 判断没有可行的自动修复（例如校验期望本身有误）：没有动作可做，任务不能进入 REPAIRING，也不能白白消耗修复次数
const NO_REPAIR = { diagnosis: '期望的实体数与计划的阵列不符，改期望需要用户确认', strategy: 'none', can_auto_repair: false, needs_user: false, actions: [] }

test('cad_propose_repair：没有可行的自动修复时任务保持 FAILED，不消耗修复次数，方案记入日志，提示停止并报告', async () => {
  const t = await failedJob()
  try {
    const repair = makeProposeRepair({ dataDir: t.dataDir, fcDir: t.fc.root })
    const r = await withGateway([JSON.stringify(NO_REPAIR)], () => repair.execute({ job_id: t.jobId }, {}))
    assert.equal(r.ok, true, r.error)
    assert.equal(r.state, 'FAILED')
    assert.equal(r.repairs, 0)
    assert.equal(r.repairs_left, MAX_REPAIRS)
    const job = await t.load()
    assert.equal(job.state, 'FAILED')
    assert.equal(job.repairs, 0)
    assert.equal(job.repair_log.length, 1)
    assert.equal(job.repair_log[0].can_auto_repair, false)
    assert.equal(job.repair_log[0].step_id, 's2')
    const text = repair.output.render({}, r)[0].text
    assert.match(text, /保持 FAILED/)
    assert.match(text, /没有消耗修复次数/)
    assert.doesNotMatch(text, /第 \d+\/\d+ 次修复/, '没有发生修复，不能说成第几次修复')
    // 任务还是 FAILED，所以下次提修复仍然被允许，并且 Kimi 能看到上一次这条路走不通
    const next = await withGateway([JSON.stringify(REPAIR)], async (calls) => {
      const out = await repair.execute({ job_id: t.jobId }, {})
      assert.match(calls[0].body.messages.at(-1).content, /期望的实体数与计划的阵列不符/)
      return out
    })
    assert.equal(next.ok, true, next.error)
    assert.equal(next.repairs, 1)
    assert.equal((await t.load()).state, 'REPAIRING')
  } finally {
    await t.cleanup()
  }
})

test('任务已经停在 REPAIRING 而修复方案是“没有可行的方案”（旧版本留下的）：提示停止并报告，不再让模型执行不存在的动作', async () => {
  const t = await failedJob()
  try {
    await withGateway([JSON.stringify(REPAIR)], () => makeProposeRepair({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId }, {}))
    await mutateJob(t.dataDir, t.jobId, (job) => ({ patch: { repair_log: [{ ...job.repair_log.at(-1), can_auto_repair: false, actions: [], retry_step: null }] } }))
    const status = await makeJobStatus({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId })
    assert.equal(status.state, 'REPAIRING')
    assert.match(status.hint, /没有可行的方案/)
    assert.match(status.hint, /向用户报告/)
    assert.doesNotMatch(status.hint, /按最近一次修复方案/)
  } finally {
    await t.cleanup()
  }
})

// 分析或规划阶段失败（Kimi 超时、网关错误）：任务还没有计划，没有 FreeCAD 步骤可修，cad_propose_repair 只会报“还没有计划”
const failedBeforePlan = async (scene) => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aicad-data-'))
  const job = await createJob(dataDir, { request: FAN_REQUEST })
  await updateJob(dataDir, job.job_id, {}, { state: 'ANALYZING' })
  if (scene) await updateJob(dataDir, job.job_id, { scene }, { state: 'PLANNING' })
  await updateJob(dataDir, job.job_id, { error: 'Kimi 响应超时（300 秒）' }, { state: 'FAILED' })
  return { dataDir, jobId: job.job_id, cleanup: () => rm(dataDir, { recursive: true, force: true }) }
}
const hintOf = (t) => makeJobStatus({ dataDir: t.dataDir, fcDir: '/nonexistent' }).execute({ job_id: t.jobId }).then((r) => r.hint)

test('没有计划的 FAILED：分析阶段失败，提示重新分析，不指向 cad_propose_repair', async () => {
  const t = await failedBeforePlan(null)
  try {
    const hint = await hintOf(t)
    assert.match(hint, /分析阶段失败/)
    assert.match(hint, /cad_analyze_image/)
    assert.match(hint, /不要调用 cad_propose_repair/)
    assert.match(hint, /Kimi 响应超时/, '带上失败原因')
    assert.doesNotMatch(hint, /剩余 \d 次/)
  } finally {
    await t.cleanup()
  }
})

test('没有计划的 FAILED：规划阶段失败（尺寸都已确认），提示直接重新规划，不必重新分析', async () => {
  const confirmed = structuredClone(GOOD_SCENE)
  confirmed.dimensions.find((d) => d.component_id === 'Shaft').source = 'user_input'
  const t = await failedBeforePlan(confirmed)
  try {
    const hint = await hintOf(t)
    assert.match(hint, /规划阶段失败/)
    assert.match(hint, /cad_create_plan/)
    assert.match(hint, /不必重新分析/)
    assert.match(hint, /不要调用 cad_propose_repair/)
  } finally {
    await t.cleanup()
  }
})

test('没有计划的 FAILED：还有待确认的尺寸时，先确认再规划', async () => {
  const t = await failedBeforePlan(structuredClone(GOOD_SCENE)) // Shaft.diameter 还是 estimated
  try {
    const hint = await hintOf(t)
    assert.match(hint, /待确认/)
    assert.match(hint, /cad_confirm_dimensions/)
    assert.match(hint, /不要调用 cad_propose_repair/)
  } finally {
    await t.cleanup()
  }
})

test('有计划的 FAILED 提示不受影响：仍然指向 cad_propose_repair', async () => {
  const t = await failedJob()
  try {
    const hint = (await makeJobStatus({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId })).hint
    assert.match(hint, /cad_propose_repair/)
    assert.match(hint, /剩余 3 次/)
  } finally {
    await t.cleanup()
  }
})

test('cad_propose_repair：任务没有失败、读不到存储时拒绝，不调用 Kimi、不消耗次数', async () => {
  const t = await setup()
  try {
    const repair = makeProposeRepair({ dataDir: t.dataDir, fcDir: t.fc.root })
    const notFailed = await withGateway([], async (calls) => {
      const r = await repair.execute({ job_id: t.jobId }, {})
      assert.equal(calls.length, 0)
      return r
    })
    assert.equal(notFailed.ok, false)
    assert.match(notFailed.error, /只有 FAILED/)
    assert.equal((await t.load()).repairs, 0)
  } finally {
    await t.cleanup()
  }
})

test('需要用户确认的修复方案：返回 needs_user 和问题，文字里明确要求先问用户', async () => {
  const t = await failedJob()
  try {
    const risky = { ...REPAIR, retry_step: { step_id: 's2', arguments: { ...BLADE_ARGS, tip_radius: 800 } } }
    const r = await withGateway([JSON.stringify(risky)], () => makeProposeRepair({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId }, {}))
    assert.equal(r.ok, true, r.error)
    assert.equal(r.repair.needs_user, true)
    const text = makeProposeRepair({ dataDir: t.dataDir, fcDir: t.fc.root }).output.render({}, r)[0].text
    assert.match(text, /需要用户确认/)
    assert.match(text, /不要执行任何动作/)
  } finally {
    await t.cleanup()
  }
})

// ---------------------------------------------------------------- 预览自评

const GOOD_REVIEW = { matches: true, confidence: 0.8, observations: ['一个轮毂'], issues: [] }

async function withPreview(t, views = ['iso', 'top']) {
  const files = []
  for (const view of views) {
    const path = join(t.fc.root, 'models', 'previews', `${DOC}_${view}.png`)
    await writeFile(path, PNG_BYTES)
    files.push({ view, path })
  }
  for (const s of PLAN.steps.slice(0, 4)) await t.fc.doneStep(s)
  return t.fc.done('cad_render_preview', { document: DOC }, { files })
}

test('checkReview：结论与问题清单必须自洽', () => {
  assert.deepEqual(checkReview(GOOD_REVIEW).errors, [])
  assert.ok(checkReview({ ...GOOD_REVIEW, issues: [{ view: 'top', severity: 'major', description: '缺叶片' }] }).errors.some((e) => e.includes('矛盾')))
  assert.ok(checkReview({ ...GOOD_REVIEW, matches: false }).errors.some((e) => e.includes('issues')))
  assert.ok(checkReview({ ...GOOD_REVIEW, confidence: 3 }).errors.length)
})

test('cad_review_preview：读取预览图以图片形式发给 Kimi，结果记录在任务里，不改任务状态', async () => {
  const t = await setup()
  try {
    await withPreview(t)
    const review = makeReviewPreview({ dataDir: t.dataDir, fcDir: t.fc.root })
    const r = await withGateway([JSON.stringify(GOOD_REVIEW)], async (calls) => {
      const out = await review.execute({ job_id: t.jobId }, {})
      const content = calls[0].body.messages[1].content
      const images = content.filter((c) => c.type === 'image_url')
      assert.equal(images.length, 2, '两张预览图都以 image_url 内容块发送')
      assert.match(images[0].image_url.url, /^data:image\/png;base64,/)
      assert.match(content[0].text, /iso、top/)
      return out
    })
    assert.equal(r.ok, true, r.error)
    assert.deepEqual(r.views, ['iso', 'top'])
    const job = await t.load()
    assert.equal(job.reviews.length, 1)
    assert.equal(job.reviews[0].matches, true)
    assert.equal(job.state, 'COMPLETED', '自评不改变任务状态')
  } finally {
    await t.cleanup()
  }
})

test('cad_review_preview：发现严重问题时如实返回并记录，状态不变，文字里提示问用户', async () => {
  const t = await setup()
  try {
    await withPreview(t)
    const bad = { matches: false, confidence: 0.9, observations: ['只看到轮毂'], issues: [{ view: 'top', severity: 'major', description: '没有叶片' }] }
    const review = makeReviewPreview({ dataDir: t.dataDir, fcDir: t.fc.root })
    const r = await withGateway([JSON.stringify(bad)], () => review.execute({ job_id: t.jobId }, {}))
    assert.equal(r.ok, true, r.error)
    assert.equal(r.review.matches, false)
    const text = review.output.render({}, r)[0].text
    assert.match(text, /不符合需求/)
    assert.match(text, /没有叶片/)
    assert.match(text, /问是否需要修改/)
    assert.equal((await t.load()).state, 'COMPLETED')
  } finally {
    await t.cleanup()
  }
})

test('cad_review_preview：没渲染过、预览之后模型又改了、文件不是 PNG 都拒绝，且不调用 Kimi', async () => {
  const t = await setup()
  try {
    const review = makeReviewPreview({ dataDir: t.dataDir, fcDir: t.fc.root })
    const none = await withGateway([], async (calls) => {
      const r = await review.execute({ job_id: t.jobId }, {})
      assert.equal(calls.length, 0)
      return r
    })
    assert.match(none.error, /还没有渲染过预览/)

    await withPreview(t)
    await t.fc.done('cad_modify_component', { document: DOC, component_name: 'Params', parameters: { blade_count: 20 } })
    const stale = await withGateway([], () => review.execute({ job_id: t.jobId }, {}))
    assert.match(stale.error, /过时/)

    const t2 = await setup()
    try {
      const id = await withPreview(t2, ['iso'])
      await writeFile(join(t2.fc.root, 'models', 'previews', `${DOC}_iso.png`), 'not a png')
      const bad = await withGateway([], () => makeReviewPreview({ dataDir: t2.dataDir, fcDir: t2.fc.root }).execute({ job_id: t2.jobId }, {}))
      assert.match(bad.error, /PNG/)
      assert.ok(id)
    } finally {
      await t2.cleanup()
    }
  } finally {
    await t.cleanup()
  }
})

test('previewPath：只接受 models/previews 下的 png，路径穿越和别的目录都拒绝', () => {
  const root = '/data/fc'
  assert.equal(previewPath(root, '/data/fc/models/previews/A_iso.png'), '/data/fc/models/previews/A_iso.png')
  for (const bad of ['/etc/passwd', '/data/fc/models/previews/../../../etc/passwd.png', '/data/fc/models/A.png', '/data/fc/models/previews/A.step', undefined, 7]) {
    assert.equal(previewPath(root, bad), undefined, String(bad))
  }
})

test('resolveFreecadDir：配置 > 环境变量 > 默认，只接受绝对路径', () => {
  assert.equal(resolveFreecadDir('/a/fc', { env: { AICAD_DATA_DIR: '/b' }, root: '/r' }), '/a/fc')
  assert.equal(resolveFreecadDir(undefined, { env: { AICAD_DATA_DIR: '/b' }, root: '/r' }), '/b')
  assert.equal(resolveFreecadDir('rel', { env: { AICAD_DATA_DIR: 'also/rel' }, root: '/r' }), '/r/data/freecad')
})

test('旧任务记录（没有执行字段）也能读取和同步', async () => {
  const dataDir = await mkdtemp(join(tmpdir(), 'aicad-old-'))
  const fc = await FakeFreecad.create()
  try {
    const job = await createJob(dataDir, { request: 'old' })
    const path = join(dataDir, 'jobs', job.job_id, 'job.json')
    const raw = JSON.parse(await readFile(path, 'utf8'))
    for (const k of ['progress', 'extra_jobs', 'repairs', 'repair_at', 'repair_log', 'reviews', 'plan_at']) delete raw[k]
    await writeFile(path, JSON.stringify(raw))
    const loaded = await loadJob(dataDir, job.job_id)
    assert.deepEqual(loaded.progress, {})
    assert.equal(loaded.repairs, 0)
    assert.equal((await listJobs(dataDir))[0].request, 'old')
    const { job: synced } = await syncJob(dataDir, fc.root, job.job_id)
    assert.equal(synced.state, 'CREATED')
  } finally {
    await Promise.all([rm(dataDir, { recursive: true, force: true }), fc.cleanup()])
  }
})

test('新工具的定义不含任何接受代码、脚本或路径的参数，且不重复注册 MCP 前缀', () => {
  const tools = [
    makeJobStatus({ dataDir: '/tmp', fcDir: '/tmp' }),
    makeListJobs({ dataDir: '/tmp' }),
    makeProposeRepair({ dataDir: '/tmp', fcDir: '/tmp' }),
    makeReviewPreview({ dataDir: '/tmp', fcDir: '/tmp' }),
  ]
  for (const tool of tools) {
    assert.doesNotMatch(tool.name, /^mcp__/)
    for (const n of Object.keys(tool.parameters.properties)) assert.doesNotMatch(n, /script|code|python|command|path/i, `${tool.name}.${n}`)
    assert.equal(tool.parameters.additionalProperties, false)
  }
})
