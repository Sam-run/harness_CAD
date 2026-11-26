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
import { reviewGate } from './progress.js'

export const RESULT_VERSION = 1
export const RESULT_SUFFIX = '.cad.json'

const EXPORT_EXTS = { FCStd: ['.fcstd'], STEP: ['.step', '.stp'], STL: ['.stl'], GLB: ['.glb'] }
const REIMPORT_COUNTS = ['reimport_objects', 'reimport_solids', 'reimport_facets', 'reimport_parts']
const MAX_GLB_PARTS = 200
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

/** 任务的结果页清单路径。还没有计划（不知道文档名）时返回 null */
export function resultFile(dataDir, job) {
  const doc = documentName(job)
  return doc ? join(dataDir, 'results', job.job_id, `${doc}${RESULT_SUFFIX}`) : null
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
    request: text(job.request, 200) ?? '',
    summary: text(job.scene?.summary, 240) ?? '',
    machine_type: text(job.scene?.machine_type, 60) ?? '',
    error: text(job.error, 300) ?? null,
    steps_total: required.length,
    steps_completed: required.filter((r) => r.status === 'COMPLETED').length,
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
