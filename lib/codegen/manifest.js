// 结果页清单：把任务记录整理成一份 JSON，放在 <dataDir>/results/<job_id>/<job_id>.cad.json。
// 浏览器端（client.js）把这个文件当作右侧“AI CAD 结果”页的数据源，用 Harness 自带的文件读取通道读它，所以这里只写不读网络。
//
// 清单随任务更新：建模中带运行进度，有了版本之后带当前版本的零件表、检查结果、导出文件和预览图。
// 内容里没有时间戳之外的随机量，同样的任务记录生成同样的文本，没有变化就不写文件，浏览器端不会被无意义的刷新打扰。
// 文件路径都由 <fcDir>/models/<版本目录>/ 拼出并核对过：只允许 FCStd、STEP、STL、GLB 和 PNG。

import { mkdir, readFile, rename, stat, writeFile } from 'node:fs/promises'
import { randomBytes } from 'node:crypto'
import { basename, dirname, join } from 'node:path'
import { modelFilePath } from '../freecad-store.js'
import { effectiveState, currentVersion, JOB_ID_PATTERN } from './store.js'
import { describeChanges, changedCount } from './changes.js'
import { DOCUMENT_PATTERN, MODEL_FILES, PREVIEW_FILES } from './node-job.js'

export const RESULT_VERSION = 2
export const RESULT_SUFFIX = '.cad.json'

const EXPORT_EXTS = { FCStd: ['.fcstd'], STEP: ['.step', '.stp'], STL: ['.stl'], GLB: ['.glb'] }
const MAX_PARTS = 200
const MAX_LIST = 30

const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : undefined)
const text = (v, max) => (typeof v === 'string' ? v.slice(0, max) : undefined)
const strings = (list, max, each) => (Array.isArray(list) ? list.slice(0, max).map((s) => text(s, each) ?? '').filter(Boolean) : [])

/** 任务的清单路径。job_id 已经校验过格式，清单文件名就是任务 ID */
export function resultFile(dataDir, jobId) {
  if (!JOB_ID_PATTERN.test(String(jobId))) return null
  return join(dataDir, 'results', jobId, `${jobId}${RESULT_SUFFIX}`)
}

/** 清单路径，文件已经写出来才返回，否则 null（浏览器端不会去打开一个还不存在的文件） */
export async function existingResultFile(dataDir, jobId) {
  const file = resultFile(dataDir, jobId)
  if (!file) return null
  return (await stat(file).then((info) => info.isFile(), () => false)) ? file : null
}

function partRows(parts) {
  return Object.entries(parts ?? {}).slice(0, MAX_PARTS).map(([name, p]) => ({
    name: text(name, 64) ?? '',
    size: Array.isArray(p?.size) && p.size.length === 3 && p.size.every((v) => num(v) !== undefined) ? p.size : undefined,
    volume_mm3: num(p?.volume_mm3),
    solids: num(p?.solids) ?? 1,
  }))
}

/** 一个版本的导出文件。文件名取固定名（不用记录里存的名字），路径由 <fcDir>/models/<document>/<文件名> 拼出，再用 modelFilePath 核对 */
function exportFiles(fcDir, version) {
  if (!version || !DOCUMENT_PATTERN.test(String(version.document ?? ''))) return []
  const reports = version.exports ?? {}
  const rows = partRows(version.parts)
  const out = []
  for (const [format, file] of Object.entries(version.files ?? {})) {
    const exts = EXPORT_EXTS[format]
    const path = exts && MODEL_FILES[format] ? modelFilePath(fcDir, join(fcDir, 'models', version.document, MODEL_FILES[format]), exts) : undefined
    if (!path) continue
    const r = reports[format] ?? {}
    out.push({
      format,
      name: basename(path),
      path,
      bytes: num(file.bytes),
      objects: format === 'FCStd' ? num(r.objects) : undefined,
      solids: format === 'STEP' ? num(r.solids) : undefined,
      facets: format === 'STL' ? num(r.facets) : undefined,
      closed: format === 'STL' && typeof r.closed === 'boolean' ? r.closed : undefined,
      // GLB 的部件名和实体数：页面据此给部件列表标出实体块数。名字与 GLB 里的节点名一致
      parts: format === 'GLB' ? rows.map((p) => ({ name: p.name, solids: p.solids })) : undefined,
    })
  }
  return out
}

function previewFiles(fcDir, version) {
  if (!version || !DOCUMENT_PATTERN.test(String(version.document ?? ''))) return []
  const out = []
  for (const view of version.views ?? []) {
    const name = PREVIEW_FILES[view]
    const path = name && modelFilePath(fcDir, join(fcDir, 'models', version.document, name), ['.png'])
    if (path) out.push({ view, path })
  }
  return out
}

/** 检查结果：零件、实体块、总体积、包围盒，以及没和别的零件相接的零件和运行时自动调整过的地方 */
function checkOf(version) {
  if (!version) return null
  const parts = partRows(version.parts)
  const size = version.overall?.size
  return {
    parts: parts.length,
    solids: parts.reduce((n, p) => n + p.solids, 0),
    volume_mm3: parts.reduce((n, p) => n + (p.volume_mm3 ?? 0), 0),
    bbox_mm: Array.isArray(size) && size.length === 3 && size.every((v) => num(v) !== undefined) ? { x: size[0], y: size[1], z: size[2] } : undefined,
    isolated: strings(version.connectivity?.isolated, MAX_LIST, 64),
    unchecked: strings(version.connectivity?.unchecked, MAX_LIST, 64),
    notices: strings(version.notices, 10, 400),
    preview_error: text(version.preview_error, 300),
  }
}

function processOf(turn) {
  return (turn?.process ?? []).filter((i) => i?.kind === 'run').slice(-20).map((i) => ({
    n: num(i.n) ?? 0,
    state: ['running', 'ok', 'fail'].includes(i.state) ? i.state : 'running',
    not_counted: i.not_counted === true,
    elapsed_s: num(i.elapsed_s),
    error: text(i.error, 200) ?? '',
  }))
}

/** 由任务记录推导清单。纯函数 */
export function buildManifest(job, fcDir) {
  const current = currentVersion(job)
  const last = job.turns.at(-1)
  const state = effectiveState(job)
  return {
    schema: RESULT_VERSION,
    job_id: job.job_id,
    state,
    request: text(job.request, 200) ?? '',
    error: text(state === 'FAILED' ? (job.error ?? last?.error ?? '建模没有完成') : null, 400) ?? null,
    // 建模中显示的进度：第几次运行、从什么时候开始（页面自己算已用时）
    progress: state === 'RUNNING' && job.progress ? { run: num(job.progress.run) ?? 0, since: text(job.progress.since, 40) ?? null } : null,
    version: current?.version ?? null,
    document: current ? (text(current.document, 64) ?? null) : null,
    parts: partRows(current?.parts),
    check: checkOf(current),
    // 当前版本相对它上一版的变化；第一个版本没有
    changes: current && !current.changes?.first ? { text: text(describeChanges(current.changes), 1200) ?? '', count: changedCount(current.changes) } : null,
    // rev 随版本目录变：同一个版本被后来的运行替换后，页面据此重新读取模型
    exports: { rev: current?.document ?? '', files: exportFiles(fcDir, current) },
    previews: { rev: current?.document ?? '', files: previewFiles(fcDir, current) },
    versions: job.versions.slice(-20).map((v) => ({
      version: v.version,
      turn: v.turn,
      at: text(v.at, 40) ?? '',
      parts: Object.keys(v.parts ?? {}).length,
      change: v.changes && !v.changes.first ? (text(describeChanges(v.changes), 300) ?? '') : '',
    })),
    // 每一轮用户说了什么、模型怎么回复的；只带最近几轮
    turns: job.turns.slice(-6).map((t) => ({
      n: t.n,
      request: text(t.request, 300) ?? '',
      reply: text(t.reply, 1500) ?? '',
      error: text(t.error, 300) ?? null,
      runs: t.runs ?? 0,
      versions: t.versions ?? [],
    })),
    // 最近一轮每次运行的结果
    process: processOf(last),
  }
}

/** 写清单。内容没变就不写（不改文件版本）。返回清单路径 */
export async function saveManifest(dataDir, fcDir, job) {
  const file = resultFile(dataDir, job.job_id)
  if (!file) return null
  const body = `${JSON.stringify(buildManifest(job, fcDir), null, 1)}\n`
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
