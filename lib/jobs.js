// 任务记录：Scene、Plan 和状态落盘到 data/，会话中断后可以恢复。
// 一个任务一个目录 data/jobs/<job_id>/job.json，Scene 和 Plan 另存一份到 data/scenes、data/plans 方便查看。
// 写文件一律先写临时文件再 rename，避免读到写了一半的 JSON。

import { mkdir, writeFile, rename, readFile, readdir } from 'node:fs/promises'
import { randomBytes } from 'node:crypto'
import { join, resolve, sep } from 'node:path'

// 任务状态
export const STATES = ['CREATED', 'ANALYZING', 'PLANNING', 'MODELING', 'VALIDATING', 'REVIEWING', 'EXPORTING', 'COMPLETED', 'FAILED', 'REPAIRING']

// 允许的转换。失败路径：MODELING/VALIDATING -> FAILED -> REPAIRING -> MODELING
// REVIEWING 是预览自评闸门：校验通过后，预览图还没有被评过（或评出了严重问题、用户还没决定）时停在这里，导出和“完成”都要等它放行。
// 回退：校验、导出或完成之后模型又被修改（用户要求改参数，或修复动作改了几何），旧的校验和导出结果作废，
// 任务回到 MODELING 重新走一遍，所以这几个状态可以回到 MODELING
const TRANSITIONS = {
  CREATED: ['ANALYZING', 'FAILED'],
  ANALYZING: ['PLANNING', 'FAILED'],
  PLANNING: ['MODELING', 'ANALYZING', 'FAILED'],
  MODELING: ['VALIDATING', 'FAILED'],
  VALIDATING: ['REVIEWING', 'EXPORTING', 'FAILED', 'MODELING'],
  REVIEWING: ['EXPORTING', 'COMPLETED', 'FAILED', 'MODELING', 'VALIDATING'],
  EXPORTING: ['COMPLETED', 'REVIEWING', 'FAILED', 'MODELING', 'VALIDATING'],
  COMPLETED: ['MODELING', 'VALIDATING', 'REVIEWING'],
  FAILED: ['REPAIRING', 'ANALYZING'],
  REPAIRING: ['MODELING', 'FAILED'],
}

// 执行相关字段的默认值。旧任务记录没有这些字段，loadJob 会补上
//   plan_at      计划保存时间。只有这之后提交的 FreeCAD 任务才算这个计划的执行过程
//   progress     步骤 ID -> 从 FreeCAD 任务记录推导出的状态（见 progress.js），不由模型上报
//   extra_jobs   不属于计划任何一步的 FreeCAD 任务（用户追加的修改、修复动作等）
//   repairs      已用掉的自动修复次数；repair_at 是最近一次修复开始的时间；repair_baseline 是修复开始时已经失败的
//                FreeCAD 任务 ID（只有出现不在其中的新失败，才算修复动作又失败了）；repair_log 是每次修复的方案
//   plan_history 被重新规划替换掉的旧计划的记录（最近 10 份）：计划 ID、保存时间、当时的修复次数和失败、装配部件、校验期望。
//                重新规划会把 repairs、repair_log、progress 清零，这里留下首次失败和它所属的计划，之后还能对上
//   reviews      预览自评结果
//   review_gate  这个计划是否启用预览自评闸门。只有新生成的计划才启用，旧任务记录没有这个字段，按不启用处理，不会被追溯改状态
//   planning_since   Kimi 开始规划的时间（ISO），规划结束或失败时清空。结果页据此显示“规划中，已用 N 秒”
//   result_stem      结果页清单的文件名（不含 .cad.json）。新任务创建时就定下来，等于任务 ID，这样分析、确认、规划阶段
//                    就有清单可写，右侧页提前出现，文件名之后也不会变。旧任务没有这个字段，仍按 FreeCAD 文档名
//   review_decision  用户对“预览自评有问题（或自评做不了）”的决定：{ fc_job_id, decision: 'accepted' | 'skipped', note, at }，
//                    只对它记录的那一次预览有效，重新渲染后作废
const EXECUTION_DEFAULTS = () => ({
  plan_at: null, progress: {}, extra_jobs: [], repairs: 0, repair_at: null, repair_baseline: [], repair_log: [], plan_history: [], reviews: [],
  review_gate: false, review_decision: null, planning_since: null,
})

export const JOB_ID_PATTERN = /^job-[0-9a-f]{12}$/

export class JobError extends Error {
  constructor(message) {
    super(message)
    this.name = 'JobError'
  }
}

export function newJobId() {
  return `job-${randomBytes(6).toString('hex')}`
}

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
    state: 'CREATED',
    created_at: now,
    updated_at: now,
    request,
    result_stem: id,
    image_ids: imageIds,
    scene: null,
    plan: null,
    confirmations: [],
    ...EXECUTION_DEFAULTS(),
    history: [{ at: now, state: 'CREATED' }],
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
    return { ...EXECUTION_DEFAULTS(), ...JSON.parse(raw) }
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
      jobs.push({ job_id: j.job_id, state: j.state, updated_at: j.updated_at, request: String(j.request ?? '').slice(0, 60) })
    } catch {
      // 损坏的记录跳过
    }
  }
  return jobs.sort((a, b) => b.updated_at.localeCompare(a.updated_at))
}

// 同一个任务的读改写必须串行：后台同步和工具调用会同时改 job.json，不加锁会互相覆盖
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

/**
 * 从 from 到 to 的最短合法状态路径（不含起点）。同一状态返回 []，到不了返回 null。
 * REVIEWING 只有两种情况才会出现在路径里：目标就是它，或起点就是它。其余路径绕开它：
 * 没有启用预览自评闸门的任务（旧任务）不应该在历史里多出一个没发生过的状态。
 */
export function statePath(from, to) {
  if (from === to) return []
  const previous = new Map([[from, null]])
  const queue = [from]
  while (queue.length) {
    const current = queue.shift()
    for (const next of TRANSITIONS[current] ?? []) {
      if (previous.has(next)) continue
      if (next === 'REVIEWING' && to !== 'REVIEWING') continue
      previous.set(next, current)
      if (next === to) {
        const path = []
        for (let at = to; at !== from; at = previous.get(at)) path.unshift(at)
        return path
      }
      queue.push(next)
    }
  }
  return null
}

/**
 * 原子地读取、修改并保存任务。fn(job) 返回 { patch, states, note }，返回 undefined 表示不改。
 * states 是要依次经过的状态，每一步都必须符合转换表。patch 里的 scene、plan 同时另存一份。
 */
export async function mutateJob(dataDir, jobId, fn) {
  const dir = jobDir(dataDir, jobId)
  return serialize(dir, async () => {
    const job = await loadJob(dataDir, jobId)
    const change = await fn(job)
    if (!change) return job
    const { patch = {}, states = [], note } = change
    const now = new Date().toISOString()
    for (const state of states) {
      if (state === job.state) continue
      if (!TRANSITIONS[job.state]?.includes(state)) throw new JobError(`任务 ${jobId} 不能从 ${job.state} 转到 ${state}`)
      job.state = state
      job.history.push({ at: now, state, ...(note ? { note } : {}) })
    }
    Object.assign(job, patch, { updated_at: now })
    await writeJson(join(dir, 'job.json'), job)
    if (patch.scene) {
      await mkdir(join(dataDir, 'scenes'), { recursive: true })
      await writeJson(join(dataDir, 'scenes', `${jobId}.json`), patch.scene)
    }
    if (patch.plan) {
      await mkdir(join(dataDir, 'plans'), { recursive: true })
      await writeJson(join(dataDir, 'plans', `${jobId}.json`), patch.plan)
    }
    return job
  })
}

/** 保存任务。state 变化必须符合转换表；与当前相同的 state 视为不变 */
export function updateJob(dataDir, jobId, patch = {}, { state, note } = {}) {
  return mutateJob(dataDir, jobId, (job) => ({ patch, states: state !== undefined && state !== job.state ? [state] : [], note }))
}
