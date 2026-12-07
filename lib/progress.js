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
import { pendingConfirmations, planFacts, expectedSolids, TUNABLE_ARGUMENTS } from './contracts.js'
import { saveResult } from './result.js'

export const MAX_REPAIRS = 3
// 同一步骤的任务记录达到这个数，说明已经重试了很多次，提示模型停下来
export const MAX_ATTEMPTS_PER_STEP = MAX_REPAIRS + 1

// 预览只是辅助：它失败或没做，不阻塞任务完成，也不会让任务进入 FAILED
const OPTIONAL_TOOLS = new Set(['cad_render_preview'])
// 不改几何的工具。它们的结果依赖当时的几何，几何变了就作废；其余工具完成后就是几何变更
const READ_ONLY_TOOLS = new Set(['cad_validate', 'cad_export', 'cad_render_preview'])
// 需要 Node 同步状态的任务状态
const SYNCABLE = new Set(['MODELING', 'VALIDATING', 'REVIEWING', 'EXPORTING', 'COMPLETED', 'FAILED', 'REPAIRING'])
const IN_FLIGHT = new Set(['QUEUED', 'RUNNING'])

export const isOptional = (step) => OPTIONAL_TOOLS.has(step.tool)
export const repairsLeft = (job) => Math.max(0, MAX_REPAIRS - (job.repairs ?? 0))

// 保留多少份被替换掉的旧计划
export const MAX_PLAN_HISTORY = 10

/**
 * 重新规划之前，把正在被替换的计划存一份档。重新规划会清零 repairs、repair_log 和 progress，
 * 不存档的话，首次失败和它所属的计划就对不上了（任务显示“修复 0 次”，历史里却有 FAILED -> REPAIRING）。
 * 存档只含当时的事实：计划 ID、失败的步骤和错误、修复次数和方案、装配部件、校验期望。
 */
export function archivePlan(job, replacedAt) {
  const facts = planFacts(job.plan)
  const failures = Object.entries(job.progress ?? {})
    .filter(([, p]) => p?.status === 'FAILED')
    .slice(0, 3)
    .map(([step_id, p]) => ({ step_id, error: String(p.error ?? '').slice(0, 300) }))
  return {
    plan_id: job.plan.plan_id,
    plan_at: job.plan_at ?? null,
    replaced_at: replacedAt,
    state: job.state,
    repairs: job.repairs ?? 0,
    failures,
    error: job.error ? String(job.error).slice(0, 500) : null,
    repair_log: (job.repair_log ?? []).slice(-3).map((r) => ({ step_id: r.step_id, diagnosis: String(r.diagnosis ?? '').slice(0, 200), strategy: r.strategy })),
    parts: facts.parts,
    validation: facts.validation,
  }
}

/** 整个任务用掉的修复次数：当前计划的，加上被替换掉的旧计划的。repairs 只算当前计划 */
export const repairsTotal = (job) => (job.repairs ?? 0) + (job.plan_history ?? []).reduce((n, p) => n + (p.repairs ?? 0), 0)

/** 给人和主模型看的旧计划摘要：哪份计划、失败在哪一步、为什么、修了几次 */
export const earlierPlans = (job) =>
  (job.plan_history ?? []).map((p) => ({
    plan_id: p.plan_id,
    repairs: p.repairs ?? 0,
    failed_step: p.failures?.[0]?.step_id ?? null,
    error: p.failures?.[0]?.error || p.error || null,
    parts: p.parts?.length ?? 0,
  }))

const NO_KEYS = new Set()

/**
 * expected 的每一项都出现在 actual 里且相等（对象递归，数组要求等长逐项）。actual 可以有额外的键。
 * ignore：最外层对象里不比较的键。只对最外层生效，嵌套的对象仍然逐项比较
 */
export function covers(expected, actual, ignore = NO_KEYS) {
  if (Array.isArray(expected)) {
    return Array.isArray(actual) && expected.length === actual.length && expected.every((v, i) => covers(v, actual[i]))
  }
  if (expected !== null && typeof expected === 'object') {
    if (actual === null || typeof actual !== 'object' || Array.isArray(actual)) return false
    return Object.entries(expected).every(([key, value]) => ignore.has(key) || (key in actual && covers(value, actual[key])))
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
  // CANCELLED：同一批里前面的步骤失败，它根本没有执行。当作没有提交过，步骤保持待做，重新提交即可
  const records = (documents.size ? allRecords.filter((r) => documents.has(r.arguments?.document)) : allRecords).filter((r) => r.state !== 'CANCELLED')
  const assigned = steps.map(() => [])
  const extra = []
  for (const record of records) {
    // 修复可以自行调整的参数（见 TUNABLE_ARGUMENTS）不参与认领：重做用了新值，仍然是计划里的这一步。
    // 校验期望、尺寸、数量这些不在名单里，仍然要和计划一致
    const candidates = steps.map((s, i) => i).filter((i) => steps[i].tool === record.tool && covers(steps[i].arguments, record.arguments, TUNABLE_ARGUMENTS))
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

/**
 * 预览自评闸门：校验之后、导出之前，预览图要先被评过，评出严重问题的要等用户决定。
 * 只对新计划启用（job.review_gate），旧任务不受影响。返回 { enabled, open, status, render_id, review }。
 * status：off | no_render（没有可用的预览）| not_reviewed（有预览，还没评）| blocked（评出问题，用户还没决定）
 *         | passed（评过，没有严重问题）| accepted（用户接受了已知问题）| skipped（用户决定跳过预览检查）
 * 自评和决定都绑定在某一次渲染上（FreeCAD 任务 ID）：模型改过或重新渲染后，旧的自评和决定不再算数。
 */
export function reviewGate(job, rows) {
  if (job.review_gate !== true) return { enabled: false, open: true, status: 'off', render_id: null, review: null }
  const render = rows.find((r) => r.tool === 'cad_render_preview')
  const renderId = render?.status === 'COMPLETED' ? (render.fc_job_id ?? null) : null
  const decision = job.review_decision ?? null
  if (!renderId) {
    // 没有可用的预览（没渲染、渲染失败、渲染之后模型又改了）：只有用户明确决定跳过才放行
    if (decision?.decision === 'skipped' && (decision.fc_job_id ?? null) === null) return { enabled: true, open: true, status: 'skipped', render_id: null, review: null }
    return { enabled: true, open: false, status: 'no_render', render_id: null, review: null }
  }
  const review = [...(job.reviews ?? [])].reverse().find((r) => r.fc_job_id === renderId) ?? null
  const hasMajor = (review?.issues ?? []).some((i) => i.severity === 'major')
  if (review && review.matches === true && !hasMajor) return { enabled: true, open: true, status: 'passed', render_id: renderId, review }
  if (decision && decision.fc_job_id === renderId && (decision.decision === 'accepted' || decision.decision === 'skipped')) {
    return { enabled: true, open: true, status: decision.decision, render_id: renderId, review }
  }
  return { enabled: true, open: false, status: review ? 'blocked' : 'not_reviewed', render_id: renderId, review }
}

// 失败步骤 -> 状态：由下一个没完成的必做步骤决定任务处在哪个阶段。
// 导出和“完成”都要等预览自评闸门放行，没放行时停在 REVIEWING
function stageOf(rows, job) {
  const next = rows.find((r) => !r.optional && r.status !== 'COMPLETED')
  const held = !reviewGate(job, rows).open
  if (!next) return held ? 'REVIEWING' : 'COMPLETED'
  if (next.tool === 'cad_validate') return 'VALIDATING'
  if (next.tool === 'cad_export') return held ? 'REVIEWING' : 'EXPORTING'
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
  return stageOf(rows, job)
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
    const note =
      target === 'FAILED' && failed ? `${failed.step_id} 失败` : target === 'COMPLETED' ? '所有步骤已完成' : target === 'REVIEWING' ? '等待预览自评通过，或用户决定' : '按 FreeCAD 任务记录同步'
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
 * 把 retry_step 的参数写进计划里对应的步骤，返回 { plan, notes }（plan 是副本，原计划不改）。找不到步骤时返回 null。
 * 装配方式（cad_assemble 的 mode）变了，最终实体数跟着变：校验的期望实体数按新计划重新推算，规则和 normalizePlan 相同。
 * 推算不出来（融合装配的实体数取决于几何）时保持原值，notes 写明，不悄悄放宽也不删除
 */
function withRepairedStep(plan, retry) {
  const index = plan?.steps?.findIndex((s) => s.step_id === retry.step_id) ?? -1
  if (index < 0) return null
  const next = structuredClone(plan)
  const step = next.steps[index]
  const [from, to] = [step.arguments?.mode ?? 'fuse', retry.arguments.mode ?? 'fuse']
  step.arguments = structuredClone(retry.arguments)
  const notes = []
  const validateIdx = next.steps.findIndex((s) => s.tool === 'cad_validate')
  if (step.tool === 'cad_assemble' && from !== to && validateIdx >= 0) {
    const validate = next.steps[validateIdx]
    const written = validate.arguments.expect_solids ?? next.validation?.expect_solids
    const derived = expectedSolids(next.steps.slice(0, validateIdx), validate.arguments.component_name)
    if (derived !== undefined) {
      validate.arguments.expect_solids = derived
      if (next.validation) next.validation.expect_solids = derived
      if (written !== derived) notes.push(`装配方式 ${from} -> ${to}，实体数期望 ${written ?? '未写'} -> ${derived}`)
    } else {
      notes.push(`装配方式 ${from} -> ${to}，新的实体数推算不出来（融合后的实体数取决于几何），校验仍按期望 ${written ?? '未写'} 检查；不符时要用户确认期望，不要自行放宽`)
    }
  }
  return { plan: next, notes }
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
    // 不需要用户确认的方案会直接执行，计划里这一步的参数随之改成重做用的那一组。
    // 需要确认的方案还没有获批，不动计划
    const written = entry.retry_step && entry.needs_user !== true ? withRepairedStep(job.plan, entry.retry_step) : null
    return {
      patch: {
        repairs: (job.repairs ?? 0) + 1,
        repair_at: now,
        repair_baseline: baseline,
        repair_log: [...job.repair_log, { at: now, ...entry }].slice(-10),
        ...(written ? { plan: written.plan } : {}),
      },
      states: ['REPAIRING'],
      note: `第 ${(job.repairs ?? 0) + 1} 次修复`,
    }
  })
}

/**
 * 用户同意了需要确认的修复方案：把方案里重做步骤的参数写回计划，并在修复记录里留下同意的时间和原话。
 * 返回 { job, step_id, notes }：step_id 是写回的步骤（方案没有重做步骤或找不到时为 null），notes 是对校验期望做的调整。
 * 只有停在 REPAIRING、最近一次方案需要确认且还没批准过时才能调用。不需要确认的方案在 startRepair 里已经写回
 */
export async function approveRepair(dataDir, jobId, note = '') {
  let result = { step_id: null, notes: [] }
  const job = await mutateJob(dataDir, jobId, (current) => {
    if (current.state !== 'REPAIRING') throw new JobError(`任务 ${jobId} 当前是 ${current.state}，只有等待执行修复方案的任务（REPAIRING）才能记录用户的同意`)
    const entry = current.repair_log.at(-1)
    if (!entry || entry.can_auto_repair !== true || entry.needs_user !== true) throw new JobError('最近一次修复方案不需要用户确认，直接按方案执行')
    if (entry.approved_at) throw new JobError('最近一次修复方案已经记录过用户的同意')
    const written = entry.retry_step ? withRepairedStep(current.plan, entry.retry_step) : null
    result = { step_id: written ? entry.retry_step.step_id : null, notes: written?.notes ?? [] }
    const log = [...current.repair_log.slice(0, -1), { ...entry, approved_at: new Date().toISOString(), approval_note: String(note ?? '').slice(0, 300) }]
    return { patch: { repair_log: log, ...(written ? { plan: written.plan } : {}) } }
  })
  return { job, ...result }
}

export const limitMessage = () =>
  `已达到自动修复上限（${MAX_REPAIRS} 次）。请停止重试，把失败的步骤、错误信息和已尝试的修复如实告诉用户，由用户决定下一步`

function reviewingHint(status) {
  switch (status) {
    case 'no_render':
      return '建模和校验已完成，但没有可用的预览图。先调用 mcp__freecad__cad_render_preview 渲染，再调用 cad_review_preview 检查。渲染一直失败时，如实告诉用户，由用户决定是否跳过预览检查（同意后调用 cad_review_decision，decision 为 skipped）。通过之前不要导出'
    case 'not_reviewed':
      return '预览图已渲染，调用 cad_review_preview 让 Kimi 检查。通过之前不要导出。检查本身一直失败时，如实告诉用户，由用户决定是否跳过（cad_review_decision，decision 为 skipped）'
    case 'blocked':
      return '预览自评发现问题，已暂停导出。把问题如实告诉用户，用 ask_user 让用户选：修改模型（按用户的要求改，改完重新渲染、校验、检查），或接受现状继续导出（用户明确同意后调用 cad_review_decision，decision 为 accepted）。不要替用户选，不要自行改动用户给定的尺寸'
    default:
      return '等待预览自评放行'
  }
}

// 没有计划的 FAILED 任务：看有没有 Scene 判断失败在分析还是规划
function failedBeforePlanHint(job, summary) {
  const reason = job.error ? `失败原因：${String(job.error).slice(0, 200)}。` : ''
  if (!job.scene) {
    return `${reason}分析阶段失败，任务里还没有 Scene，没有可修复的建模步骤，不要调用 cad_propose_repair。临时性错误（超时、网关错误）可以重新调用 cad_analyze_image 重试；配置或图片问题要先如实告诉用户。重试会新建一个任务，这个任务不再使用`
  }
  if (summary.pending) {
    return `${reason}规划之前的阶段失败，还有 ${summary.pending} 项尺寸待确认。不要调用 cad_propose_repair：先让用户确认尺寸并调用 cad_confirm_dimensions，再调用 cad_create_plan`
  }
  return `${reason}规划阶段失败，Scene 和尺寸都已确认，没有可修复的建模步骤，不要调用 cad_propose_repair。临时性错误（超时、网关错误）可以直接重新调用 cad_create_plan，不必重新分析或重新确认尺寸`
}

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
      // 还没有计划：失败发生在分析或规划阶段（Kimi 超时、网关错误、输出没过校验），没有 FreeCAD 步骤可修，
      // cad_propose_repair 会直接拒绝。按失败发生的位置给出该重做的那一步
      if (!job.plan) return failedBeforePlanHint(job, summary)
      if (summary.warnings.some((w) => w.includes('停止重试'))) return '同一步骤已多次失败，停止重试，向用户报告失败的步骤、错误和已尝试的修复'
      return repairsLeft(job) > 0
        ? `原因明确就调用 cad_propose_repair（剩余 ${repairsLeft(job)} 次）。文件已存在这类需要用户确认的，先问用户`
        : '自动修复次数已用完，停止重试，向用户报告失败的步骤、错误和已尝试的修复'
    case 'REPAIRING':
      // 方案是“没有可行的自动修复”（旧版本会让任务停在这里）：没有动作可执行，不要等
      if (summary.last_repair && summary.last_repair.can_auto_repair === false) {
        return '最近一次修复没有可行的方案，没有动作可执行。停止重试，向用户报告失败的步骤、错误和诊断，由用户决定下一步'
      }
      // 方案要用户确认而还没记录同意：先问用户。执行和重做都要等同意之后
      if (summary.last_repair?.needs_user === true && !summary.last_repair.approved_at) {
        return '最近一次修复方案需要用户确认，还没有记录同意。先用 ask_user 把 last_repair 的 diagnosis 和要改的内容告诉用户；同意后调用 cad_approve_repair，再按方案执行；不同意就停止并报告。用户同意前不要执行任何动作'
      }
      return '先按最近一次修复方案（last_repair）依次执行动作，再重做失败的步骤。重做后再调用 cad_job_status 确认'
    case 'REVIEWING':
      return reviewingHint(summary.review?.status)
    case 'COMPLETED':
      return `所有步骤已完成。${summary.review?.status === 'accepted' ? '预览自评发现的问题已由用户接受，汇报时要写明这些问题。' : summary.review?.status === 'skipped' ? '预览检查被用户跳过，汇报时要写明没有做过视觉检查。' : summary.review ? '' : '想看效果可调用 cad_review_preview。'}向用户汇报校验数字和导出文件，以及 Scene 里的限制和假设。右侧的“AI CAD 结果”页会自动展示模型、校验和文件，回复里只需简要说明，不要把长路径逐条列出`
    default:
      if (running) return `步骤 ${running.step_id} 正在执行，用 mcp__freecad__cad_get_job 等它结束，不要重复提交`
      return summary.next_step ? '按 next_step 继续：把它的 arguments 原样传给对应的 FreeCAD 工具' : '没有待执行的步骤'
  }
}

// 闸门放行的时间：自评通过取自评时间，用户决定取决定时间。导出发生在它之前，说明导出绕过了预览检查
function exportedBeforeGate(job, rows, gate) {
  if (!gate.enabled || !gate.open) return null
  const exported = rows.find((r) => r.tool === 'cad_export' && r.status === 'COMPLETED')
  const openedAt = gate.status === 'passed' ? gate.review?.at : job.review_decision?.at
  const opened = Date.parse(openedAt ?? '')
  const exportedAt = exported?.startedMs ?? exported?.submittedMs
  if (!exported || !Number.isFinite(opened) || !exportedAt || exportedAt >= opened) return null
  return '导出发生在预览自评放行之前，导出的文件没有经过预览检查。以后要等任务状态不是 REVIEWING 再导出'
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
  const gate = reviewGate(job, rows)
  const warnings = [...(derived?.warnings ?? [])]
  const exportedEarly = exportedBeforeGate(job, rows, gate)
  if (exportedEarly) warnings.push(exportedEarly)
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
    warnings,
    // repairs 只算当前计划。重新规划会清零它，所以另给整个任务的数字和旧计划的失败记录
    repairs: job.repairs ?? 0,
    repairs_left: repairsLeft(job),
    replans: (job.plan_history ?? []).length,
    repairs_total: repairsTotal(job),
    earlier_plans: earlierPlans(job),
    last_repair: job.state === 'REPAIRING' ? (job.repair_log.at(-1) ?? null) : null,
    pending: job.scene ? pendingConfirmations(job.scene).length : 0,
    review: gate.enabled ? { status: gate.status, open: gate.open, issues: (gate.review?.issues ?? []).slice(0, 6), decision: job.review_decision?.decision ?? null } : null,
  }
  return { ...summary, hint: hint(job, summary) }
}
