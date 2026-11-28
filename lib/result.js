// 结果页清单：把任务的执行进度、校验、导出文件、预览图和自评整理成一个 JSON，
// 放在 <dataDir>/results/<job_id>/<文档名>.cad.json。浏览器端（client.js）把这个文件当作"右侧结果页"的数据源，
// 用 Harness 自带的文件读取通道读它，所以这里只负责写，不碰网络。
//
// 清单随任务同步更新：建模中显示步骤进度，导出完成后带上校验数字、文件和预览。内容里没有时间戳，
// 同样的任务状态生成同样的文本，没有变化就不写文件，浏览器端才不会被无意义的刷新打扰。
// 清单里的文件路径都核对过：只允许 <fcDir>/models/ 下的 FCStd、STEP、STL、GLB、PNG。

import { mkdir, readFile, rename, stat, writeFile } from 'node:fs/promises'
import { randomBytes } from 'node:crypto'
import { basename, dirname, join } from 'node:path'
import { modelFilePath } from './freecad-store.js'
import { reviewGate, deriveProgress, repairsTotal, earlierPlans } from './progress.js'
import { pendingConfirmations } from './contracts.js'

export const RESULT_VERSION = 1
export const RESULT_SUFFIX = '.cad.json'

const EXPORT_EXTS = { FCStd: ['.fcstd'], STEP: ['.step', '.stp'], STL: ['.stl'], GLB: ['.glb'] }
const REIMPORT_COUNTS = ['reimport_objects', 'reimport_solids', 'reimport_facets', 'reimport_parts', 'reimport_open_edges', 'reimport_nonmanifold_edges', 'internal_facets_removed']
const MAX_GLB_PARTS = 200
const MAX_BAD_PARTS = 20
const REIMPORT_FLAGS = ['reimport_valid', 'reimport_closed']

const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : undefined)
const text = (v, max) => (typeof v === 'string' ? v.slice(0, max) : undefined)
const pick = (source, keys, check) => Object.fromEntries(keys.map((k) => [k, check(source?.[k])]).filter(([, v]) => v !== undefined))

/** 清单文件名来自 FreeCAD 文档名：只留安全字符，空了就用 model */
function documentName(job) {
  const raw = job.plan?.steps?.[0]?.arguments?.document
  if (typeof raw !== 'string') return null
  const safe = raw.replace(/[^\w.-]/g, '_').replace(/^\.+/, '').slice(0, 60)
  return safe || 'model'
}

/**
 * 清单的文件名（不含后缀）。新任务创建时就记下 result_stem（等于任务 ID），分析、确认、规划阶段还没有 FreeCAD 文档名也能写清单，
 * 文件名之后也不会变，右侧页不会因为换了文件而断开。旧任务没有 result_stem，沿用 FreeCAD 文档名。
 */
function stemOf(job) {
  const stem = job.result_stem
  if (typeof stem === 'string' && /^[\w.-]{1,80}$/.test(stem) && !stem.startsWith('.')) return stem
  return documentName(job)
}

/** 任务的结果页清单路径。旧任务还没有计划（不知道文档名）时返回 null */
export function resultFile(dataDir, job) {
  const stem = stemOf(job)
  return stem ? join(dataDir, 'results', job.job_id, `${stem}${RESULT_SUFFIX}`) : null
}

/** 清单路径，文件已经写出来才返回，否则 null（浏览器端不会去打开一个还不存在的文件） */
export async function existingResultFile(dataDir, job) {
  const file = resultFile(dataDir, job)
  if (!file) return null
  return (await stat(file).then((info) => info.isFile(), () => false)) ? file : null
}

const bbox = (v) => (v && num(v.x) !== undefined && num(v.y) !== undefined && num(v.z) !== undefined ? { x: v.x, y: v.y, z: v.z } : undefined)

function validationOf(row, record) {
  const r = record?.result
  if (!row || !r) return null
  return {
    stale: row.status === 'STALE',
    passed: r.passed === true,
    failures: Array.isArray(r.failures) ? r.failures.slice(0, 8).map((f) => text(typeof f === 'string' ? f : JSON.stringify(f), 200)) : [],
    valid: typeof r.valid === 'boolean' ? r.valid : undefined,
    solids: num(r.solids),
    volume_mm3: num(r.volume_mm3),
    bbox_mm: bbox(r.bbox_mm),
  }
}

/**
 * FreeCAD 组件名 -> 场景组件（id 和中文名）。依据计划步骤的 component_id：步骤创建或装配了哪个组件，就对应哪个场景组件。
 * 对不上的（装配出来的中间体、计划没写 component_id 的步骤）返回空对象，浏览器端退回用 FreeCAD 的组件名。
 */
function partLookup(job) {
  const names = new Map((job.scene?.components ?? []).map((c) => [c.id, c.name]))
  const byTarget = new Map()
  for (const step of job.plan?.steps ?? []) {
    const target = step.arguments?.component_name ?? step.arguments?.assembly_name
    if (typeof target === 'string' && typeof step.component_id === 'string' && names.has(step.component_id)) byTarget.set(target, step.component_id)
  }
  return (partName) => {
    const id = byTarget.get(partName)
    return id ? { component: text(id, 60), label: text(names.get(id), 80) } : {}
  }
}

function exportsOf(fcDir, record, labelOf = () => ({})) {
  const files = []
  for (const f of record?.result?.files ?? []) {
    const exts = EXPORT_EXTS[f?.format]
    const path = exts && modelFilePath(fcDir, f.path, exts)
    if (!path) continue
    files.push({
      format: f.format,
      name: basename(path),
      path,
      bytes: num(f.bytes),
      ...pick(f, REIMPORT_COUNTS, num),
      ...pick(f, REIMPORT_FLAGS, (v) => (typeof v === 'boolean' ? v : undefined)),
      // STL 不闭合时，异常边所在的部件名（能确定时才有）
      ...(Array.isArray(f.reimport_bad_parts)
        ? { reimport_bad_parts: f.reimport_bad_parts.slice(0, MAX_BAD_PARTS).map((n) => text(n, 64)).filter(Boolean) }
        : {}),
      // GLB 按部件导出：带上每个部件的名字、实体数和面片数，浏览器端据此给部件列表和统计
      ...(f.format === 'GLB' && Array.isArray(f.parts)
        ? { parts: f.parts.slice(0, MAX_GLB_PARTS).filter((p) => p && typeof p.name === 'string').map((p) => ({ name: text(p.name, 64), solids: num(p.solids), facets: num(p.facets), ...labelOf(p.name) })) }
        : {}),
    })
  }
  return files
}

function previewsOf(fcDir, record) {
  const out = []
  for (const f of record?.result?.files ?? []) {
    const path = modelFilePath(fcDir, f?.path, ['.png'])
    if (path && typeof f.view === 'string') out.push({ view: f.view.slice(0, 20), path, width: num(f.width), height: num(f.height) })
  }
  return out
}

// 规划最长耗时：每次请求最多 180 秒超时（lib/kimi.js），网络层最多重试一次（再加最长 15 秒退避），
// 输出没过校验时整个请求再来一轮，所以最坏是 2 × (180 + 15 + 180) = 750 秒，再留余量。
// 超过它还没结束，说明进程在规划途中退出了，残留的标记不能让页面一直显示“规划中”
const PLANNING_STALE_MS = 14 * 60 * 1000

function planningActive(job) {
  const since = Date.parse(job.planning_since ?? '')
  return Number.isFinite(since) && Date.now() - since < PLANNING_STALE_MS
}

// 规划之前的阶段：分析图片 -> 等用户确认尺寸 -> Kimi 规划。有计划之后阶段就是任务状态本身，client 按 state 显示
function stageOf(job) {
  if (job.state === 'FAILED') return 'failed'
  if (planningActive(job)) return 'planning'
  if (job.plan && !['CREATED', 'ANALYZING', 'PLANNING'].includes(job.state)) return 'modeling'
  if (job.state === 'CREATED' || job.state === 'ANALYZING') return 'analyzing'
  if (job.state === 'PLANNING') return job.scene && pendingConfirmations(job.scene).length === 0 ? 'ready_to_plan' : 'confirming'
  return 'modeling'
}

const MAX_SCENE_DIMS = 200
const MAX_SCENE_RELATIONS = 100
const MAX_NOTES = 30

/**
 * Scene 的摘要：尺寸确认页要的数据（组件、尺寸及来源、关系、假设、未知项、限制）。
 * 只带页面用得到的字段，文本截断。用户已确认的值在 Scene 里就是 user_input，页面据此显示“已确认”。
 */
function sceneOf(job) {
  const scene = job.scene
  if (!scene) return null
  const notes = (list) => (Array.isArray(list) ? list.slice(0, MAX_NOTES).map((t) => text(t, 300) ?? '').filter(Boolean) : [])
  return {
    machine_type: text(scene.machine_type, 60) ?? '',
    components: (scene.components ?? []).slice(0, 60).map((c) => ({ id: text(c.id, 60) ?? '', name: text(c.name, 80) ?? '', geometry_type: text(c.geometry_type, 30) ?? '', ...(num(c.count) !== undefined ? { count: c.count } : {}), ...(typeof c.note === 'string' ? { note: text(c.note, 200) } : {}) })),
    dimensions: (scene.dimensions ?? []).slice(0, MAX_SCENE_DIMS).map((d) => ({ component_id: text(d.component_id, 60) ?? '', name: text(d.name, 80) ?? '', value: num(d.value) ?? 0, unit: text(d.unit, 8) ?? '', source: text(d.source, 16) ?? '', confidence: num(d.confidence) ?? 0 })),
    relations: (scene.relations ?? []).slice(0, MAX_SCENE_RELATIONS).map((r) => ({ type: text(r.type, 20) ?? '', from: text(r.from, 60) ?? '', to: text(r.to, 60) ?? '' })),
    assumptions: notes(scene.assumptions),
    unknowns: notes(scene.unknowns),
  }
}

function gateOf(job, derived) {
  const gate = reviewGate(job, derived.rows)
  const decision = job.review_decision
  return {
    status: gate.status,
    open: gate.open,
    decision: decision && decision.fc_job_id === gate.render_id ? (text(decision.decision, 12) ?? null) : null,
    note: decision && decision.fc_job_id === gate.render_id ? (text(decision.note, 300) ?? '') : '',
  }
}

/**
 * 由任务记录和 FreeCAD 任务记录推导出清单。纯函数：同样的输入给出同样的结果。
 * derived 是 deriveProgress 的结果，records 是 readRecords 的结果。
 */
export function buildResult(job, derived, records, fcDir) {
  const byId = new Map(records.map((r) => [r.id, r]))
  const rowOf = (tool) => derived.rows.find((r) => r.tool === tool)
  const recordOf = (row) => (row?.fc_job_id ? byId.get(row.fc_job_id) : undefined)
  const exportRow = rowOf('cad_export')
  const renderRow = rowOf('cad_render_preview')
  const exportRecord = recordOf(exportRow)
  const renderRecord = recordOf(renderRow)
  const targets = new Map((job.plan?.steps ?? []).map((s) => [s.step_id, s.arguments?.component_name ?? s.arguments?.assembly_name ?? s.arguments?.document]))
  const required = derived.rows.filter((r) => !r.optional)
  // 只带和当前预览对应的自评：模型改过（预览作废）或重新渲染之后，旧自评评的不是当前模型，不能带出
  const review = renderRecord && renderRow.status === 'COMPLETED' ? [...(job.reviews ?? [])].reverse().find((r) => r.fc_job_id === renderRecord.id) : undefined

  return {
    schema: RESULT_VERSION,
    job_id: job.job_id,
    document: documentName(job),
    state: job.state,
    // 规划之前页面显示的阶段，和 Kimi 开始规划的时间（页面自己算已用时）
    stage: stageOf(job),
    planning_since: planningActive(job) ? job.planning_since : null,
    pending: job.scene ? pendingConfirmations(job.scene).length : 0,
    scene: sceneOf(job),
    request: text(job.request, 200) ?? '',
    summary: text(job.scene?.summary, 240) ?? '',
    machine_type: text(job.scene?.machine_type, 60) ?? '',
    error: text(job.error, 300) ?? null,
    steps_total: required.length,
    steps_completed: required.filter((r) => r.status === 'COMPLETED').length,
    // 重新规划会清零当前计划的修复次数。这里把“最终计划的修复次数”和“整个任务经历的重新规划、累计修复”分开写，
    // 并保留被替换计划的失败，首次失败和它所属的计划之后仍能对上
    repairs: job.repairs ?? 0,
    repairs_total: repairsTotal(job),
    replans: (job.plan_history ?? []).length,
    earlier_plans: earlierPlans(job).slice(-5).map((p) => ({ plan_id: text(p.plan_id, 60) ?? '', repairs: p.repairs, failed_step: text(p.failed_step, 60) ?? null, error: text(p.error, 200) ?? null, parts: p.parts })),
    steps: derived.rows.map((r) => ({
      step_id: r.step_id,
      tool: r.tool,
      target: text(targets.get(r.step_id), 60) ?? '',
      status: r.status,
      attempts: r.attempts,
      optional: r.optional,
      error: r.status === 'FAILED' ? (text(r.error, 200) ?? '') : '',
    })),
    validation: validationOf(rowOf('cad_validate'), recordOf(rowOf('cad_validate'))),
    // rev 是产生这批文件的 FreeCAD 任务 ID（不是时间戳）：重新导出后它会变，浏览器端据此重新读取模型
    exports: { stale: exportRow?.status === 'STALE', rev: exportRecord?.id ?? null, files: exportsOf(fcDir, exportRecord, partLookup(job)) },
    previews: { stale: renderRow?.status === 'STALE', rev: renderRecord?.id ?? null, files: previewsOf(fcDir, renderRecord) },
    // 预览自评闸门：REVIEWING 时页面要告诉用户在等什么。off 表示这个任务没有启用闸门（旧任务）
    gate: gateOf(job, derived),
    // 需求里做不到或只能近似的部分（Scene 的 limitations），页面上提示用户
    limitations: (job.scene?.limitations ?? []).slice(0, 10).map((l) => text(l, 300) ?? '').filter(Boolean),
    review: review
      ? {
          matches: review.matches === true,
          confidence: num(review.confidence),
          issues: (review.issues ?? []).slice(0, 6).map((i) => ({ view: text(i.view, 12) ?? '', severity: i.severity === 'major' ? 'major' : 'minor', description: text(i.description, 300) ?? '' })),
        }
      : null,
    components: (job.scene?.components ?? []).slice(0, 60).map((c) => ({ id: text(c.id, 60) ?? '', name: text(c.name, 80) ?? '', geometry_type: text(c.geometry_type, 30) ?? '', ...(num(c.count) !== undefined ? { count: c.count } : {}) })),
  }
}

const NO_PROGRESS = Object.freeze({ rows: [], extra: [], warnings: [] })

/**
 * 规划之前（或刚规划完、还没有任何 FreeCAD 任务）写清单：阶段、待确认尺寸、Scene 摘要。
 * 有计划之后的进度由 syncJob 按 FreeCAD 任务记录写，这里只在“还没有任何任务记录”的时刻调用。
 * 清单只是给右侧页看的，写失败不影响任务，所以调用方可以忽略错误。
 */
export async function saveStageResult(dataDir, job) {
  const derived = job.plan ? deriveProgress(job.plan, []) : NO_PROGRESS
  return saveResult(dataDir, null, job, derived, [])
}

/** 写清单。内容没变就不写（不改文件版本）。返回清单路径，没有计划时返回 null */
export async function saveResult(dataDir, fcDir, job, derived, records) {
  const file = resultFile(dataDir, job)
  if (!file) return null
  const body = `${JSON.stringify(buildResult(job, derived, records, fcDir), null, 1)}\n`
  let old
  try {
    old = await readFile(file, 'utf8')
  } catch {
    // 第一次写
  }
  if (old === body) return file
  await mkdir(dirname(file), { recursive: true })
  const tmp = `${file}.${randomBytes(4).toString('hex')}.tmp`
  await writeFile(tmp, body, 'utf8')
  await rename(tmp, file)
  return file
}
