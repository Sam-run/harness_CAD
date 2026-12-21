// 建模任务记录：<dataDir>/jobs/<job_id>/job.json。一个任务对应一次对话式建模：第一轮看图建模，之后每一轮是用户的修改要求。
//
// 记录里有：每一轮的用户原话和原图附件 ID、模型的最终回复、过程条目；每个版本的代码、零件表、变化清单和产物位置。
// 建模代码、工具返回和预览图不进对话历史（见 history.js），当前版本的代码由版本记录提供。
// 写文件一律先写临时文件再 rename，避免读到写了一半的 JSON。同一个任务的读改写串行执行。

import { mkdir, readFile, readdir, rename, writeFile } from 'node:fs/promises'
import { randomBytes } from 'node:crypto'
import { join, resolve, sep } from 'node:path'

export const JOB_ID_PATTERN = /^job-[0-9a-f]{12}$/
// 任务状态：RUNNING 正在建模，DONE 这一轮正常结束，FAILED 这一轮出错结束（已有的版本不受影响，可以继续追问）
export const STATES = ['RUNNING', 'DONE', 'FAILED']
// 进程在建模途中退出时，RUNNING 会一直留着。超过这个时间没有更新就当作已经没有在跑：
// 一轮最多 12 次运行，每次最长约 10 分钟（Kimi 5 分钟 + 节点 5 分钟），再留余量
export const RUNNING_STALE_MS = 90 * 60 * 1000
export const MAX_PROCESS_ITEMS = 60

export class JobError extends Error {
  constructor(message) {
    super(message)
    this.name = 'JobError'
  }
}

export const newJobId = () => `job-${randomBytes(6).toString('hex')}`

// 任务目录必须落在 dataDir 之内；job_id 来自模型，先校验格式再拼路径
function jobDir(dataDir, jobId) {
  if (!JOB_ID_PATTERN.test(String(jobId))) throw new JobError(`任务 ID 格式不对：${String(jobId).slice(0, 40)}`)
  const base = resolve(dataDir, 'jobs')
  const dir = resolve(base, jobId)
  if (!dir.startsWith(base + sep)) throw new JobError('任务路径越界')
  return dir
}

async function writeJson(path, value) {
  const tmp = `${path}.${randomBytes(4).toString('hex')}.tmp`
  await writeFile(tmp, `${JSON.stringify(value, null, 2)}\n`, 'utf8')
  await rename(tmp, path)
}

export async function createJob(dataDir, { sessionId, request, imageIds = [] }) {
  const id = newJobId()
  const dir = jobDir(dataDir, id)
  await mkdir(dir, { recursive: true })
  const now = new Date().toISOString()
  const job = {
    job_id: id,
    session_id: sessionId ?? null,
    state: 'DONE',
    created_at: now,
    updated_at: now,
    request,
    image_ids: imageIds,
    turns: [],
    versions: [],
    progress: null,
    error: null,
  }
  await writeJson(join(dir, 'job.json'), job)
  return job
}

export async function loadJob(dataDir, jobId) {
  const dir = jobDir(dataDir, jobId)
  let raw
  try {
    raw = await readFile(join(dir, 'job.json'), 'utf8')
  } catch (error) {
    if (error?.code === 'ENOENT') throw new JobError(`没有找到任务 ${jobId}`)
    throw new JobError(`读取任务 ${jobId} 失败`)
  }
  try {
    return JSON.parse(raw)
  } catch {
    throw new JobError(`任务 ${jobId} 的记录已损坏`)
  }
}

export async function listJobs(dataDir) {
  let names
  try {
    names = await readdir(join(dataDir, 'jobs'))
  } catch {
    return []
  }
  const jobs = []
  for (const name of names.filter((n) => JOB_ID_PATTERN.test(n))) {
    try {
      const j = await loadJob(dataDir, name)
      jobs.push({ job_id: j.job_id, state: effectiveState(j), updated_at: j.updated_at, request: String(j.request ?? '').slice(0, 60), versions: j.versions.length })
    } catch {
      // 损坏的记录跳过
    }
  }
  return jobs.sort((a, b) => b.updated_at.localeCompare(a.updated_at))
}

// 同一个任务的读改写必须串行：建模过程中的进度更新和工具调用会同时改 job.json，不加锁会互相覆盖
const locks = new Map()
function serialize(key, task) {
  const run = (locks.get(key) ?? Promise.resolve()).then(task)
  const tail = run.catch(() => {})
  locks.set(key, tail)
  tail.then(() => {
    if (locks.get(key) === tail) locks.delete(key)
  })
  return run
}

/** 原子地读取、修改并保存任务。fn(job) 直接改传入的 job 对象，返回 false 表示不保存。返回最新的 job */
export async function mutateJob(dataDir, jobId, fn) {
  const dir = jobDir(dataDir, jobId)
  return serialize(dir, async () => {
    const job = await loadJob(dataDir, jobId)
    if ((await fn(job)) === false) return job
    job.updated_at = new Date().toISOString()
    await writeJson(join(dir, 'job.json'), job)
    return job
  })
}

/** 进程中途退出留下的 RUNNING 不能一直算在跑：超过 RUNNING_STALE_MS 没更新就当作失败 */
export function effectiveState(job, now = Date.now()) {
  if (job.state !== 'RUNNING') return job.state
  const updated = Date.parse(job.updated_at ?? '')
  return Number.isFinite(updated) && now - updated < RUNNING_STALE_MS ? 'RUNNING' : 'FAILED'
}

/** 当前版本（最新的一个）。没有版本返回 null */
export function currentVersion(job) {
  return job.versions.length ? job.versions[job.versions.length - 1] : null
}

/**
 * 开始新的一轮：任务必须不在建模中。返回 { job, turn }，turn 是这一轮的序号（从 1 起）。
 * 追问时 request 是用户这一轮的话，imageIds 是这一轮新传的图（可以为空）。
 */
export async function startTurn(dataDir, jobId, { request, imageIds = [] }) {
  let turn = 0
  const job = await mutateJob(dataDir, jobId, (j) => {
    if (effectiveState(j) === 'RUNNING') throw new JobError(`任务 ${jobId} 正在建模中，等它结束再追问`)
    turn = j.turns.length + 1
    const now = new Date().toISOString()
    j.turns.push({ n: turn, request, image_ids: imageIds, started_at: now, finished_at: null, reply: '', versions: [], runs: 0, error: null, process: [] })
    j.image_ids = [...new Set([...j.image_ids, ...imageIds])]
    j.state = 'RUNNING'
    j.error = null
    j.progress = { stage: 'thinking', run: 0, since: now }
  })
  return { job, turn }
}

/** 更新这一轮的进度和过程条目。item 为空时只改 progress */
export function noteProgress(dataDir, jobId, turn, { progress, item, updateItem }) {
  return mutateJob(dataDir, jobId, (j) => {
    const t = j.turns.find((x) => x.n === turn)
    if (!t) return false
    if (progress) j.progress = { ...progress, since: new Date().toISOString() }
    if (item) {
      t.process.push(item)
      if (t.process.length > MAX_PROCESS_ITEMS) t.process.splice(0, t.process.length - MAX_PROCESS_ITEMS)
    }
    if (updateItem) {
      const target = [...t.process].reverse().find((i) => i.kind === 'run' && i.call_id === updateItem.call_id)
      if (target) Object.assign(target, updateItem.patch)
    }
    return true
  })
}

/**
 * 写入或替换一个版本。replace 为版本号时覆盖它（同一轮里后来的成功运行替换前面的），否则新建。返回 { job, version, previous }。
 * entry 是版本的内容：code、parts、changes、document（产物目录名）、files、previews，以及 connectivity、exports、notices 等
 */
export async function saveVersion(dataDir, jobId, turn, { replace = null, ...entry }) {
  let version = 0
  let previous = null
  const job = await mutateJob(dataDir, jobId, (j) => {
    entry = { ...entry, turn, at: new Date().toISOString() }
    const index = replace == null ? -1 : j.versions.findIndex((v) => v.version === replace)
    if (index >= 0) {
      version = replace
      previous = j.versions[index]
      j.versions[index] = { version, ...entry }
    } else {
      version = (j.versions.at(-1)?.version ?? 0) + 1
      j.versions.push({ version, ...entry })
    }
    const t = j.turns.find((x) => x.n === turn)
    if (t && !t.versions.includes(version)) t.versions.push(version)
  })
  return { job, version, previous }
}

/** 结束这一轮。error 为空表示正常结束 */
export function finishTurn(dataDir, jobId, turn, { reply, transcript, runs, error, usage }) {
  return mutateJob(dataDir, jobId, (j) => {
    const t = j.turns.find((x) => x.n === turn)
    if (t) {
      t.finished_at = new Date().toISOString()
      t.reply = reply ?? ''
      // 这一轮模型说过的所有话（含建模前的说明），追问时作为历史里模型的发言
      t.transcript = transcript ?? reply ?? ''
      t.runs = runs ?? 0
      t.error = error ?? null
      t.usage = usage
      // 轮次已经结束却没有结果的运行，不让页面一直转圈
      for (const item of t.process) if (item.kind === 'run' && item.state === 'running') item.state = 'fail'
    }
    j.state = error ? 'FAILED' : 'DONE'
    j.error = error ?? null
    j.progress = null
  })
}
