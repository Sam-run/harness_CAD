// 任务进度：Node 侧直接读 FreeCAD 任务存储，把每个 FreeCAD 任务对应到 CADPlan 的步骤，推导状态。
//
// 为什么不让主模型上报：模型可能漏报、错报，也可能在会话中断时什么都没来得及报。FreeCAD 执行器写下的
// 任务记录（含入参、结果、错误）是事实来源，Node 只读它，所以：
//   - 步骤是否完成、失败在哪一步、失败原因，都不依赖模型的转述
//   - 会话中断后重新读一遍存储，就能恢复到真实进度
//   - 模型绕开计划做的事（追加的修改、修复动作）会被看到，并使旧的校验和导出作废
//
// 匹配规则：同一个工具，且计划步骤的 arguments 是任务入参的子集（MCP 会补默认值，如 overwrite=false、position 的 x/y）。
// 模型把校验期望去掉或放宽，入参就不再覆盖计划，该任务不算这一步完成。

import { loadJob, listJobs, mutateJob, statePath, JobError } from './jobs.js'
import { readRecords, verifyFreecadDir } from './freecad-store.js'
import { pendingConfirmations } from './contracts.js'
import { saveResult } from './result.js'

export const MAX_REPAIRS = 3
// 同一步骤的任务记录达到这个数，说明已经重试了很多次，提示模型停下来
export const MAX_ATTEMPTS_PER_STEP = MAX_REPAIRS + 1

// 预览只是辅助：它失败或没做，不阻塞任务完成，也不会让任务进入 FAILED
const OPTIONAL_TOOLS = new Set(['cad_render_preview'])
// 不改几何的工具。它们的结果依赖当时的几何，几何变了就作废；其余工具完成后就是几何变更
const READ_ONLY_TOOLS = new Set(['cad_validate', 'cad_export', 'cad_render_preview'])
// 需要 Node 同步状态的任务状态
const SYNCABLE = new Set(['MODELING', 'VALIDATING', 'EXPORTING', 'COMPLETED', 'FAILED', 'REPAIRING'])
const IN_FLIGHT = new Set(['QUEUED', 'RUNNING'])

export const isOptional = (step) => OPTIONAL_TOOLS.has(step.tool)
export const repairsLeft = (job) => Math.max(0, MAX_REPAIRS - (job.repairs ?? 0))

/** expected 的每一项都出现在 actual 里且相等（对象递归，数组要求等长逐项）。actual 可以有额外的键 */
export function covers(expected, actual) {
  if (Array.isArray(expected)) {
    return Array.isArray(actual) && expected.length === actual.length && expected.every((v, i) => covers(v, actual[i]))
  }
  if (expected !== null && typeof expected === 'object') {
    if (actual === null || typeof actual !== 'object' || Array.isArray(actual)) return false
    return Object.entries(expected).every(([key, value]) => key in actual && covers(value, actual[key]))
  }
  return expected === actual
}

/** 最近一次完成的几何变更（创建、阵列、装配、修改）的结束时间。没有则为 0 */
export function lastGeometryChangeMs(records) {
  return records
    .filter((r) => r.state === 'COMPLETED' && !READ_ONLY_TOOLS.has(r.tool))
    .reduce((latest, r) => Math.max(latest, r.finishedMs ?? r.submittedMs), 0)
}

/**
 * 把任务记录对应到计划步骤。纯函数，不读文件。records 按提交时间升序。
 * 返回 { rows, extra, warnings, lastChangeMs }。
 *   rows[i]：{ step_id, tool, optional, status, attempts, fc_job_id, error, submittedMs, finishedMs }
 *   status：COMPLETED | FAILED | RUNNING | QUEUED | STALE（做完后几何又变了，结果作废）| PENDING
 *   extra：不属于任何一步的任务（追加的修改、修复动作）
 */
export function deriveProgress(plan, allRecords) {
  const steps = plan.steps
  // 同一个 FreeCAD 存储里可能还有别的任务在建别的文档，不属于这个计划
  const documents = new Set(steps.map((s) => s.arguments?.document).filter((d) => typeof d === 'string'))
  const records = documents.size ? allRecords.filter((r) => documents.has(r.arguments?.document)) : allRecords
  const assigned = steps.map(() => [])
  const extra = []
  for (const record of records) {
    const candidates = steps.map((s, i) => i).filter((i) => steps[i].tool === record.tool && covers(steps[i].arguments, record.arguments))
    // 计划里有完全相同的两步（例如两次校验）时，按顺序各认领一条已完成的记录
    const open = candidates.find((i) => !assigned[i].some((r) => r.state === 'COMPLETED'))
    const target = open ?? candidates[0]
    if (target === undefined) extra.push(record)
    else assigned[target].push(record)
  }

  const lastChangeMs = lastGeometryChangeMs(records)
  const fresh = (r) => !READ_ONLY_TOOLS.has(r.tool) || (r.startedMs ?? r.submittedMs) >= lastChangeMs

  const rows = steps.map((step, i) => {
    const recs = assigned[i]
    // 完成过且仍然有效的记录优先：之后重复提交同一步骤失败（如“组件已存在”）不会破坏已有结果，处理器失败时不改文件
    const done = [...recs].reverse().find((r) => r.state === 'COMPLETED' && fresh(r))
    const last = recs.at(-1)
    let status = 'PENDING'
    let record
    if (done) [status, record] = ['COMPLETED', done]
    else if (last && IN_FLIGHT.has(last.state)) [status, record] = [last.state, last]
    else if (last?.state === 'FAILED') [status, record] = ['FAILED', last]
    else if (last) [status, record] = ['STALE', last]
    return {
      step_id: step.step_id,
      tool: step.tool,
      optional: isOptional(step),
      status,
      attempts: recs.length,
      fc_job_id: record?.id ?? null,
      error: status === 'FAILED' ? record.error : null,
      submittedMs: record?.submittedMs ?? null,
      finishedMs: record?.finishedMs ?? null,
      startedMs: record?.startedMs ?? null,
    }
  })

  const warnings = []
  const validated = rows.find((r) => r.tool === 'cad_validate' && r.status === 'COMPLETED')
  const exported = rows.find((r) => r.tool === 'cad_export' && r.status === 'COMPLETED')
  if (exported && validated && (exported.startedMs ?? exported.submittedMs) < (validated.startedMs ?? validated.submittedMs)) {
    warnings.push('导出发生在校验之前，导出的文件没有经过几何检查')
  }
  const overTried = rows.filter((r) => !r.optional && r.status === 'FAILED' && r.attempts >= MAX_ATTEMPTS_PER_STEP)
  for (const r of overTried) warnings.push(`步骤 ${r.step_id} 已经尝试 ${r.attempts} 次仍然失败，应停止重试并向用户报告`)
  return { rows, extra, warnings, lastChangeMs }
}

// 失败步骤 -> 状态：由下一个没完成的必做步骤决定任务处在哪个阶段
function stageOf(rows) {
  const next = rows.find((r) => !r.optional && r.status !== 'COMPLETED')
  if (!next) return 'COMPLETED'
  if (next.tool === 'cad_validate') return 'VALIDATING'
  if (next.tool === 'cad_export') return 'EXPORTING'
  return 'MODELING'
}

/**
 * 根据推导结果决定任务应处的状态。
 * 修复中的任务：失败的还是修复开始前就已经记录的那个 FreeCAD 任务，说明修复还没动手，保持 REPAIRING；
 * 出现了新的失败任务才回到 FAILED。按任务 ID 判断，不比较时间，Node 与 FreeCAD 的时钟不必一致。
 */
export function targetState(job, rows) {
  const failed = rows.find((r) => !r.optional && r.status === 'FAILED')
  if (failed) {
    if (job.state === 'REPAIRING' && failed.fc_job_id && (job.repair_baseline ?? []).includes(failed.fc_job_id)) return 'REPAIRING'
    return 'FAILED'
  }
  return stageOf(rows)
}

const compact = (row) => ({
  status: row.status,
  attempts: row.attempts,
  ...(row.fc_job_id ? { fc_job_id: row.fc_job_id } : {}),
  ...(row.error ? { error: row.error.slice(0, 500) } : {}),
  ...(row.finishedMs ? { at: new Date(row.finishedMs).toISOString() } : {}),
})
const compactExtra = (r) => ({ fc_job_id: r.id, tool: r.tool, state: r.state, ...(r.error ? { error: r.error.slice(0, 300) } : {}) })

/**
 * 同步一个任务：读 FreeCAD 任务存储，推导每一步的状态，更新 job.json。没有变化时不写文件。
 * 读之前先确认这个目录就是 MCP 正在写的目录；核对不通过时任务保持原样，不推导任何进度。
 * 返回 { job, derived, available, problem }。available 为 false 时 problem 是给模型和用户看的原因，调用方要如实转告。
 * check：已经核对过的结果，后台同步多个任务时只核对一次。
 */
export async function syncJob(dataDir, fcDir, jobId, { check } = {}) {
  const peek = await loadJob(dataDir, jobId)
  if (!peek.plan || !SYNCABLE.has(peek.state)) return { job: peek, derived: null, available: true, problem: null }
  const verified = check ?? (await verifyFreecadDir(fcDir))
  if (!verified.ok) return { job: peek, derived: null, available: false, problem: verified.message }
  const sinceMs = Date.parse(peek.plan_at ?? '') || Date.parse(peek.created_at ?? '') || 0
  const records = await readRecords(fcDir, { sinceMs })
  if (records === null) {
    return { job: peek, derived: null, available: false, problem: `读不到 FreeCAD 任务目录 ${fcDir}/jobs` }
  }
  const derived = deriveProgress(peek.plan, records)

  const job = await mutateJob(dataDir, jobId, (current) => {
    // 同步期间被重新规划了：这批记录对应的是旧计划，丢弃
    if (current.plan_at !== peek.plan_at || !SYNCABLE.has(current.state)) return undefined
    const progress = Object.fromEntries(derived.rows.filter((r) => r.status !== 'PENDING').map((r) => [r.step_id, compact(r)]))
    const extraJobs = derived.extra.map(compactExtra)
    const target = targetState(current, derived.rows)
    const states = statePath(current.state, target) ?? []
    const failed = derived.rows.find((r) => !r.optional && r.status === 'FAILED')
    // 修复中保留被修复的那次错误作为上下文；其他非失败状态清掉
    const error =
      target === 'FAILED' && failed ? `步骤 ${failed.step_id}（${failed.tool}）失败：${failed.error}`.slice(0, 1000) : target === 'REPAIRING' ? current.error : null
    const same =
      states.length === 0 &&
      JSON.stringify(progress) === JSON.stringify(current.progress) &&
      JSON.stringify(extraJobs) === JSON.stringify(current.extra_jobs) &&
      error === current.error
    if (same) return undefined
    const note = target === 'FAILED' && failed ? `${failed.step_id} 失败` : target === 'COMPLETED' ? '所有步骤已完成' : '按 FreeCAD 任务记录同步'
    return { patch: { progress, extra_jobs: extraJobs, error }, states, note }
  })
  // 结果页清单跟着同步更新。写失败不影响任务本身（清单只是给右侧结果页看的）。
  // 同步期间被重新规划时，derived 属于旧计划，不能用它写清单
  if (job.plan_at === peek.plan_at) await saveResult(dataDir, fcDir, job, derived, records).catch(() => {})
  return { job, derived, available: true, problem: null }
}

/** 同步所有还在进行中的任务（后台定时调用）。单个任务出错不影响其他任务 */
export async function syncActiveJobs(dataDir, fcDir, { limit = 5 } = {}) {
  const jobs = (await listJobs(dataDir)).filter((j) => SYNCABLE.has(j.state)).slice(0, limit)
  if (!jobs.length) return []
  const check = await verifyFreecadDir(fcDir) // 同一轮只核对一次
  const changed = []
  for (const j of jobs) {
    try {
      const before = j.updated_at
      const { job } = await syncJob(dataDir, fcDir, j.job_id, { check })
      if (job.updated_at !== before) changed.push(job.job_id)
    } catch {
      // 记录损坏或被删除：跳过
    }
  }
  return changed
}

/**
 * FAILED -> REPAIRING，修复次数加一，并记录这次的修复方案。
 * 只有失败的任务能修复；达到上限时抛 JobError，任务保持 FAILED。
 */
export async function startRepair(dataDir, jobId, entry, baseline = []) {
  return mutateJob(dataDir, jobId, (job) => {
    if (job.state !== 'FAILED') throw new JobError(`任务 ${jobId} 当前是 ${job.state}，只有失败的任务才能修复`)
    if ((job.repairs ?? 0) >= MAX_REPAIRS) throw new JobError(limitMessage())
    const now = new Date().toISOString()
    return {
      patch: { repairs: (job.repairs ?? 0) + 1, repair_at: now, repair_baseline: baseline, repair_log: [...job.repair_log, { at: now, ...entry }].slice(-10) },
      states: ['REPAIRING'],
      note: `第 ${(job.repairs ?? 0) + 1} 次修复`,
    }
  })
}

export const limitMessage = () =>
  `已达到自动修复上限（${MAX_REPAIRS} 次）。请停止重试，把失败的步骤、错误信息和已尝试的修复如实告诉用户，由用户决定下一步`

// 各状态下对主模型的提示
function hint(job, summary) {
  if (!summary.monitoring) return `Node 侧看不到执行过程，下面的进度不可信：${summary.monitor_problem}。在修好之前，用 mcp__freecad__cad_get_job 逐个核对每一步，不要重复提交已经提交过的步骤`
  const running = summary.steps.find((s) => !s.optional && (s.status === 'RUNNING' || s.status === 'QUEUED'))
  switch (job.state) {
    case 'CREATED':
    case 'ANALYZING':
      return '分析没有完成，重新调用 cad_analyze_image'
    case 'PLANNING':
      return summary.pending ? `还有 ${summary.pending} 项尺寸待确认，先让用户确认并调用 cad_confirm_dimensions` : '尺寸已确认，调用 cad_create_plan'
    case 'FAILED':
      if (summary.warnings.some((w) => w.includes('停止重试'))) return '同一步骤已多次失败，停止重试，向用户报告失败的步骤、错误和已尝试的修复'
      return repairsLeft(job) > 0
        ? `原因明确就调用 cad_propose_repair（剩余 ${repairsLeft(job)} 次）。文件已存在这类需要用户确认的，先问用户`
        : '自动修复次数已用完，停止重试，向用户报告失败的步骤、错误和已尝试的修复'
    case 'REPAIRING':
      return '先按最近一次修复方案（last_repair）依次执行动作，再重做失败的步骤。重做后再调用 cad_job_status 确认'
    case 'COMPLETED':
      return '所有步骤已完成。向用户汇报校验数字和导出文件；想看效果可调用 cad_review_preview。右侧的“AI CAD 结果”页会自动展示模型、校验和文件，回复里只需简要说明，不要把长路径逐条列出'
    default:
      if (running) return `步骤 ${running.step_id} 正在执行，用 mcp__freecad__cad_get_job 等它结束，不要重复提交`
      return summary.next_step ? '按 next_step 继续：把它的 arguments 原样传给对应的 FreeCAD 工具' : '没有待执行的步骤'
  }
}

/**
 * 给主模型和用户看的任务概况。不含 Scene 和完整计划。
 * derived 为 null（读不到存储，或任务还没有计划）时，用 job.json 里上次同步的进度。
 */
export function jobSummary(job, derived, { available = true, problem = null } = {}) {
  const planSteps = job.plan?.steps ?? []
  const rows = derived
    ? derived.rows
    : planSteps.map((s) => ({ step_id: s.step_id, tool: s.tool, optional: isOptional(s), ...(job.progress?.[s.step_id] ?? { status: 'PENDING', attempts: 0 }) }))
  const steps = rows.map((r) => ({
    step_id: r.step_id,
    tool: r.tool,
    optional: r.optional,
    status: r.status,
    attempts: r.attempts ?? 0,
    ...(r.fc_job_id ? { fc_job_id: r.fc_job_id } : {}),
  }))
  const required = rows.filter((r) => !r.optional)
  const nextRow = rows.find((r) => !r.optional && r.status !== 'COMPLETED')
  const nextStep = nextRow ? planSteps.find((s) => s.step_id === nextRow.step_id) : null
  const failedRow = rows.find((r) => !r.optional && r.status === 'FAILED')
  const summary = {
    job_id: job.job_id,
    state: job.state,
    request: String(job.request ?? '').slice(0, 120),
    updated_at: job.updated_at,
    error: job.error ?? null,
    monitoring: available,
    monitor_problem: available ? null : (problem ?? '读不到 FreeCAD 任务目录'),
    steps,
    steps_total: required.length,
    steps_completed: required.filter((r) => r.status === 'COMPLETED').length,
    failed_step: failedRow ? { step_id: failedRow.step_id, tool: failedRow.tool, error: failedRow.error ?? job.progress?.[failedRow.step_id]?.error ?? null, attempts: failedRow.attempts, fc_job_id: failedRow.fc_job_id } : null,
    next_step: nextStep ? { step_id: nextStep.step_id, tool: nextStep.tool, status: nextRow.status, arguments: nextStep.arguments } : null,
    extra_jobs: derived ? derived.extra.map(compactExtra) : (job.extra_jobs ?? []),
    warnings: derived?.warnings ?? [],
    repairs: job.repairs ?? 0,
    repairs_left: repairsLeft(job),
    last_repair: job.state === 'REPAIRING' ? (job.repair_log.at(-1) ?? null) : null,
    pending: job.scene ? pendingConfirmations(job.scene).length : 0,
  }
  return { ...summary, hint: hint(job, summary) }
}
