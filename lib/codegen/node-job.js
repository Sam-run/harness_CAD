// 本机的 FreeCAD 任务通道：往 <fcDir>/jobs/queue/ 写任务文件，轮询 <fcDir>/jobs/results/ 读结果，再读 models/<document>/ 下的产物。
//
// 对应 deploy 分支的 app/services/node_jobs.py，区别是节点就在本机，直接读写文件，不经 SSH。
// 任务文件格式与 mcp/freecad-mcp/freecad_mcp/jobs.py 一致：{ job_id, tool, arguments, state: 'QUEUED', submitted_at }，先写临时文件再 rename。
// 临时文件名以 . 开头、以 .tmp 结尾，执行器按 fc-*.json 领取任务，不会领到写了一半的文件。
// 路径都由 fcDir 和校验过的名字拼出，不使用结果里的任何路径。

import { mkdir, readFile, rename, rm, stat, writeFile } from 'node:fs/promises'
import { randomBytes } from 'node:crypto'
import { join } from 'node:path'
import { FC_JOB_ID, MAX_PREVIEW_BYTES } from '../freecad-store.js'

export const DOCUMENT_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/
export const TERMINAL_STATES = ['COMPLETED', 'FAILED', 'CANCELLED']

// cad_run_script 的轮询：节点上单任务超时 300 秒（AICAD_SCRIPT_TIMEOUT，默认值在 executor.py 的 DEFAULT_SCRIPT_TIMEOUT_S），再加排队时间。
// 两处要一起改：这里偏小会在节点还没超时前就放弃等待
export const POLL_INTERVAL_MS = 1000
export const SCRIPT_RUN_LIMIT_MS = 300_000
export const MAX_QUEUE_WAIT_MS = 600_000
// 任务提交后这么久还没被领取，就核对一下执行器是不是还活着，免得白等十分钟
export const EXECUTOR_CHECK_AFTER_MS = 15_000

// 版本目录下要读的文件。名字固定，与 script_runner 写出的一致
export const MODEL_FILES = { FCStd: 'model.FCStd', STEP: 'model.step', STL: 'model.stl', GLB: 'model.glb', DXF: 'model.dxf' }
export const PREVIEW_FILES = { front: 'preview_front.png', iso: 'preview_iso.png', side: 'preview_side.png', top: 'preview_top.png' }
const PNG_HEADER = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])

/** 节点任务本身失败（超时、被取消、执行器没运行、进程崩溃）。与模型代码报错（结果里 ok 为 false）不同，message 可直接展示给用户 */
export class ScriptRunFailed extends Error {
  constructor(message) {
    super(message)
    this.name = 'ScriptRunFailed'
  }
}

export const newFcJobId = () => `fc-${randomBytes(6).toString('hex')}`

let lastSubmit = 0
// 提交时间严格递增：执行器按它排队
function nextSubmitTime() {
  lastSubmit = Math.max(Date.now() / 1000, lastSubmit + 1e-6)
  return lastSubmit
}

async function writeJsonAtomic(path, value) {
  const tmp = join(path, '..', `.${randomBytes(4).toString('hex')}.tmp`)
  await writeFile(tmp, `${JSON.stringify(value, null, 2)}\n`, 'utf8')
  await rename(tmp, path)
}

/** 提交一个任务，返回任务 ID。队列目录不存在时创建（执行器没启动过的新数据目录） */
export async function submitJob(fcDir, tool, args) {
  const id = newFcJobId()
  await mkdir(join(fcDir, 'jobs', 'queue'), { recursive: true })
  await writeJsonAtomic(join(fcDir, 'jobs', 'queue', `${id}.json`), { job_id: id, tool, arguments: args, state: 'QUEUED', submitted_at: nextSubmitTime() })
  return id
}

/** 读一个任务的结果记录。还没写出来返回 null；写到一半（读到坏 JSON）按还没写出来处理，下一次轮询再读 */
export async function readResult(fcDir, id) {
  if (!FC_JOB_ID.test(id)) throw new ScriptRunFailed('任务 ID 格式不对')
  try {
    return JSON.parse(await readFile(join(fcDir, 'jobs', 'results', `${id}.json`), 'utf8'))
  } catch {
    return null
  }
}

const sleep = (ms, signal) =>
  new Promise((resolve) => {
    if (signal?.aborted) return resolve()
    const done = () => {
      clearTimeout(timer)
      signal?.removeEventListener('abort', done)
      resolve()
    }
    const timer = setTimeout(done, ms)
    signal?.addEventListener('abort', done, { once: true })
  })

/**
 * 提交一个 cad_run_script 任务并轮询到终态，返回脚本结果字典（含 ok、parts、exports 等）。
 * 模型代码出错时 ok 为 false，结果里有 error，调用方把它交还给模型。节点任务本身失败（超时、取消、执行器没运行）抛 ScriptRunFailed。
 * 取消（signal）时抛 ScriptRunFailed('已取消')，已提交的任务仍会在节点上跑完，产物留在 models/ 下。
 * options: pollMs、maxWaitMs、checkExecutor（async () => { ok, message }，任务久未被领取时调用）、signal
 */
export async function runScript(fcDir, { code, document, views = ['front', 'iso'] }, options = {}) {
  if (!DOCUMENT_PATTERN.test(document)) throw new ScriptRunFailed('版本目录名格式不对')
  const { pollMs = POLL_INTERVAL_MS, maxWaitMs = SCRIPT_RUN_LIMIT_MS + MAX_QUEUE_WAIT_MS, checkExecutor, signal, checkAfterMs = EXECUTOR_CHECK_AFTER_MS } = options
  const id = await submitJob(fcDir, 'cad_run_script', { code, document, views })
  const started = Date.now()
  let checked = false
  for (;;) {
    if (signal?.aborted) throw new ScriptRunFailed('已取消')
    const record = await readResult(fcDir, id)
    if (record && TERMINAL_STATES.includes(record.state)) {
      if (record.state === 'COMPLETED') {
        if (!record.result || typeof record.result !== 'object') throw new ScriptRunFailed('建模节点返回了无法识别的结果')
        return record.result
      }
      if (record.state === 'CANCELLED') throw new ScriptRunFailed('建模任务被取消')
      throw new ScriptRunFailed(`建模节点执行失败：${String(record.error ?? '未知原因').slice(0, 300)}`)
    }
    const waited = Date.now() - started
    if (!checked && !record && waited >= checkAfterMs && checkExecutor) {
      // 只在任务还没有结果时查一次：执行器领取任务后文件会从 queue 挪到 running，这里不区分，只看执行器进程在不在
      checked = true
      const status = await checkExecutor()
      if (!status.ok) throw new ScriptRunFailed(status.message)
    }
    if (waited > maxWaitMs) throw new ScriptRunFailed('等待建模节点超时')
    await sleep(pollMs, signal)
  }
}

async function readIfFile(path, maxBytes) {
  try {
    const info = await stat(path)
    if (!info.isFile() || info.size > maxBytes) return null
    return await readFile(path)
  } catch {
    return null
  }
}

/** 读出一个版本目录里的预览图，返回 { 视角: Buffer }。不是 PNG 或太大的跳过 */
export async function fetchPreviews(fcDir, document) {
  if (!DOCUMENT_PATTERN.test(document)) throw new ScriptRunFailed('版本目录名格式不对')
  const out = {}
  for (const [view, name] of Object.entries(PREVIEW_FILES)) {
    const data = await readIfFile(join(fcDir, 'models', document, name), MAX_PREVIEW_BYTES)
    if (data && data.subarray(0, 8).equals(PNG_HEADER)) out[view] = data
  }
  return out
}

/**
 * 一次成功运行产出的模型文件：{ 格式: { name, bytes } }。导出失败的格式（result.exports[格式].ok 不为真）和不存在的文件跳过。
 * 只返回名字和大小，不读内容：文件可能有几十 MB，页面按路径自己读。
 */
export async function listModelFiles(fcDir, document, result) {
  if (!DOCUMENT_PATTERN.test(document)) throw new ScriptRunFailed('版本目录名格式不对')
  const out = {}
  for (const [format, name] of Object.entries(MODEL_FILES)) {
    if (!result?.exports?.[format]?.ok) continue
    try {
      const info = await stat(join(fcDir, 'models', document, name))
      if (info.isFile() && info.size > 0) out[format] = { name, bytes: info.size }
    } catch {
      // 文件不存在：跳过
    }
  }
  return out
}

/** 删掉一个版本目录（被后来的运行替换掉的、或运行失败的）。只删 models/ 下名字合格的目录 */
export async function removeDocument(fcDir, document) {
  if (!DOCUMENT_PATTERN.test(document)) return
  await rm(join(fcDir, 'models', document), { recursive: true, force: true })
}
