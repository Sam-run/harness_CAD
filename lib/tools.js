// 主模型可调用的 Kimi 侧工具：
//   cad_analyze_image      图文 -> MechanicalScene（Kimi）
//   cad_confirm_dimensions 把用户确认的尺寸写回 Scene
//   cad_create_plan        已确认的 Scene -> CADPlan（Kimi）
// 工具定义是手写的普通对象，bundle 不 import DSH 包（与 dsh-patent-3d 相同）。
// 成功返回 { ok: true, ... }，失败返回 { ok: false, error }，不抛异常，让主模型读到原因。

import { readFile, stat } from 'node:fs/promises'
import { loadImages, sniffMediaType } from './images.js'
import { analyzeScene, createPlan, proposeRepair, reviewPreview, ModelOutputError } from './analysis.js'
import { KimiError, KimiConfigError, imagePart } from './kimi.js'
import { checkScene, checkPlan, pendingConfirmations, applyConfirmations, normalizePlan, diffPlans } from './contracts.js'
import { createJob, loadJob, updateJob, mutateJob, listJobs, JobError } from './jobs.js'
import { syncJob, jobSummary, startRepair, approveRepair, repairsLeft, reviewGate, archivePlan, MAX_PLAN_HISTORY, MAX_REPAIRS, limitMessage } from './progress.js'
import { readLogTail, readRecords, previewPath, MAX_PREVIEW_BYTES } from './freecad-store.js'
import { existingResultFile, saveStageResult } from './result.js'

function message(error) {
  if (error instanceof ModelOutputError) {
    const detail = error.errors?.length ? `：${error.errors.slice(0, 5).join('；')}` : ''
    return `${error.message}${detail}`
  }
  return error instanceof Error ? error.message : String(error)
}

const fail = (error) => ({ ok: false, error: message(error) })

// 规划之前和刚规划完的阶段，把任务当前的样子写进右侧页的清单。清单只是给页面看的，写失败不影响任务
const refreshStage = async (dataDir, jobId) => {
  try {
    await saveStageResult(dataDir, await loadJob(dataDir, jobId))
  } catch {
    // 忽略
  }
}

// 是否属于临时性失败（网络、超时、网关）
const isTransient = (error) => error instanceof KimiError && !(error instanceof KimiConfigError)

function pendingText(pending) {
  if (!pending.length) return '所有尺寸都已确认'
  return pending.map((p) => `${p.component_id}.${p.name}（${p.source === 'unknown' ? '未知' : `估算 ${p.value} ${p.unit}`}）`).join('；')
}

// 计划的文本形式：一行概要，后面逐步列出 tool 和 arguments（紧凑 JSON），再列校验和导出要求
export function planText(value) {
  const { plan } = value
  const steps = plan.steps.map((s, i) => `${i + 1}. ${s.step_id} | ${s.tool} | ${JSON.stringify(s.arguments)}${s.note ? ` | 备注：${s.note}` : ''}`)
  return [
    `任务 ${value.job_id} 的计划已生成：${plan.steps.length} 步，导出 ${plan.exports.join('、') || '无'}。`,
    ...(value.notes?.length ? [`代码已补充：${value.notes.join('；')}`] : []),
    ...(value.changes?.length ? [`与上一份计划相比的变化（请核对是否仍满足用户需求，并如实告诉用户）：${value.changes.join('；')}`] : []),
    '步骤（按顺序执行，arguments 原样传给 mcp__freecad__<tool>；步骤多时用 mcp__freecad__cad_run_steps 分批提交，每批不超过 60 步）：',
    ...steps,
    `校验：${JSON.stringify(plan.validation)}`,
    '校验通过后，导出要等预览自评放行：先 cad_review_preview，状态是 REVIEWING 时不要导出。',
  ].join('\n')
}

const jobIdProperty = { type: 'string', description: '任务 ID，形如 job-0123456789ab，由 cad_analyze_image 返回' }

// 这些状态下任务已经带着计划在执行，计划可以直接沿用。FAILED、REPAIRING 不在其中：它们走原来的重新规划流程。
// REVIEWING 必须在其中：它是预览自评闸门的等待状态，常停着等用户决定，这时再调用不能重新规划，
// 否则会清空 progress、reviews 和用户的决定，已完成的 FreeCAD 步骤全部“看不见”
const REUSABLE_STATES = new Set(['MODELING', 'VALIDATING', 'REVIEWING', 'EXPORTING', 'COMPLETED'])

// 计划的保存时间。旧任务记录没有 plan_at，退回用最近一次进入 MODELING 的时间
function planSavedAt(job) {
  if (job.plan_at) return job.plan_at
  return [...job.history].reverse().find((h) => h.state === 'MODELING')?.at ?? null
}

/**
 * 任务里已有、仍然有效的计划，没有则返回 null。
 * 计划保存之后又确认过尺寸，说明 Scene 变了，计划作废。判断不了保存时间时也按作废处理，宁可重新规划。
 */
export function reusablePlan(job) {
  if (!job.plan || !REUSABLE_STATES.has(job.state)) return null
  const savedAt = planSavedAt(job)
  if (!savedAt) return null
  return job.confirmations.some((c) => c.at >= savedAt) ? null : job.plan
}

export function makeAnalyzeImage({ getAttachments, dataDir, getSessionId }) {
  return {
    name: 'cad_analyze_image',
    description:
      '用 AI CAD 专用的 Kimi 模型分析用户需求和机械图片，生成结构化的 MechanicalScene（组件、尺寸及其来源、关系、假设、未知项），并创建任务。' +
      'request 写用户原话；image_ids 填对话里用户上传图片的附件 ID（形如 sha256:<64 位十六进制>），没有图片就不填。' +
      '返回待确认的尺寸（来源为估算或未知）。这些尺寸必须经用户确认后，才能调用 cad_create_plan。',
    parameters: {
      type: 'object',
      properties: {
        request: { type: 'string', description: '用户的建模需求原话，不要改写，不要补充数字' },
        image_ids: { type: 'array', items: { type: 'string' }, description: '用户上传图片的附件 ID，最多 6 张' },
      },
      required: ['request'],
      additionalProperties: false,
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          ok: { type: 'boolean' },
          job_id: { type: 'string' },
          state: { type: 'string' },
          scene: { type: 'object' },
          pending: { type: 'array' },
          warnings: { type: 'array' },
          images: { type: 'integer' },
          attempts: { type: 'integer' },
          transient: { type: 'boolean' },
          error: { type: 'string' },
        },
        required: ['ok'],
      },
      render: (_args, value) => [{
        type: 'text',
        text: value.ok
          ? `任务 ${value.job_id} 已生成 Scene（${value.scene.components.length} 个组件，${value.scene.dimensions.length} 项尺寸，分析了 ${value.images} 张图片）。\n待确认尺寸：${pendingText(value.pending)}\n${value.warnings.length ? `警告：${value.warnings.join('；')}\n` : ''}假设：${value.scene.assumptions.join('；') || '无'}\n未知：${value.scene.unknowns.join('；') || '无'}${value.scene.limitations?.length ? `\n当前做不到或只能近似的要求（必须先告诉用户，让用户选方案，再往下走）：\n${value.scene.limitations.map((l) => `- ${l}`).join('\n')}` : ''}`
          : `分析失败：${value.error}`,
      }],
    },
    async execute(args, exec) {
      const request = typeof args.request === 'string' ? args.request.trim() : ''
      if (!request) return { ok: false, error: 'request 不能为空，需要用户的建模需求原话' }
      let job
      try {
        const images = await loadImages(args.image_ids ?? [], getAttachments())
        job = await createJob(dataDir, { sessionId: getSessionId?.(exec), request, imageIds: images.map((i) => i.id) })
        await updateJob(dataDir, job.job_id, {}, { state: 'ANALYZING' })
        await refreshStage(dataDir, job.job_id)
        const { scene, warnings, attempts } = await analyzeScene({ request, images, signal: exec?.signal })
        const pending = pendingConfirmations(scene)
        const saved = await updateJob(dataDir, job.job_id, { scene }, { state: 'PLANNING', note: `待确认 ${pending.length} 项` })
        await refreshStage(dataDir, saved.job_id)
        return { ok: true, job_id: saved.job_id, state: saved.state, scene, pending, warnings, images: images.length, attempts }
      } catch (error) {
        if (job) {
          await updateJob(dataDir, job.job_id, { error: message(error) }, { state: 'FAILED' }).catch(() => {})
          await refreshStage(dataDir, job.job_id)
        }
        return { ...fail(error), ...(job ? { job_id: job.job_id } : {}), transient: isTransient(error) }
      }
    },
  }
}

export function makeConfirmDimensions({ dataDir }) {
  return {
    name: 'cad_confirm_dimensions',
    description:
      '把用户确认或修改后的尺寸写回任务的 Scene，并标记为用户输入。confirmations 的每一项是 { component_id, name, value }，' +
      'value 必须是用户亲口给出或明确同意的数值。不要替用户决定数值。返回仍待确认的尺寸。',
    parameters: {
      type: 'object',
      properties: {
        job_id: jobIdProperty,
        confirmations: {
          type: 'array',
          items: {
            type: 'object',
            properties: { component_id: { type: 'string' }, name: { type: 'string' }, value: { type: 'number' } },
            required: ['component_id', 'name', 'value'],
            additionalProperties: false,
          },
        },
      },
      required: ['job_id', 'confirmations'],
      additionalProperties: false,
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: { ok: { type: 'boolean' }, job_id: { type: 'string' }, pending: { type: 'array' }, error: { type: 'string' } },
        required: ['ok'],
      },
      render: (_args, value) => [{ type: 'text', text: value.ok ? `已写回。${pendingText(value.pending)}` : `确认失败：${value.error}` }],
    },
    async execute(args) {
      try {
        const job = await loadJob(dataDir, args.job_id)
        if (!job.scene) throw new JobError(`任务 ${args.job_id} 还没有 Scene`)
        const { errors, scene } = applyConfirmations(job.scene, args.confirmations)
        if (errors.length) return { ok: false, error: errors.join('；') }
        const confirmations = [...job.confirmations, ...args.confirmations.map((c) => ({ ...c, at: new Date().toISOString() }))]
        await updateJob(dataDir, args.job_id, { scene, confirmations })
        await refreshStage(dataDir, args.job_id)
        return { ok: true, job_id: args.job_id, pending: pendingConfirmations(scene) }
      } catch (error) {
        return fail(error)
      }
    },
  }
}

export function makeCreatePlan({ dataDir }) {
  return {
    name: 'cad_create_plan',
    description:
      '用 Kimi 把已确认的 Scene 转换为 CADPlan（建模步骤、参数、校验和导出要求）。只有当任务里没有待确认尺寸时才能调用；' +
      '如果还有估算或未知的尺寸，返回错误并列出它们，请先让用户确认并调用 cad_confirm_dimensions。计划里只含已注册的 CAD 工具调用，不含代码。' +
      '任务已有有效计划时直接返回它，不再调用 Kimi（规划一次要两三分钟）；用户确认了新的尺寸会使计划作废，下次调用自动重新规划。' +
      '用户要求换一种做法（例如改导出格式）时，带 replan: true 强制重新规划。',
    parameters: {
      type: 'object',
      properties: {
        job_id: jobIdProperty,
        replan: { type: 'boolean', description: 'true 表示丢弃已有计划，重新规划。默认 false：已有有效计划就直接返回它' },
      },
      required: ['job_id'],
      additionalProperties: false,
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          ok: { type: 'boolean' },
          job_id: { type: 'string' },
          state: { type: 'string' },
          plan: { type: 'object' },
          pending: { type: 'array' },
          attempts: { type: 'integer' },
          reused: { type: 'boolean' },
          notes: { type: 'array' },
          changes: { type: 'array' },
          transient: { type: 'boolean' },
          error: { type: 'string' },
        },
        required: ['ok'],
      },
      // 主模型要按步骤执行，所以文本里必须带完整的 steps 和 arguments，不能只给步骤数
      render: (_args, value) => [{
        type: 'text',
        text: value.ok
          ? `${value.reused ? '任务已有有效计划，直接沿用，没有重新调用 Kimi。需要重新规划时带 replan: true。\n' : ''}${planText(value)}`
          : `生成计划失败：${value.error}`,
      }],
    },
    async execute(args, exec) {
      try {
        const job = await loadJob(dataDir, args.job_id)
        if (!job.scene) throw new JobError(`任务 ${args.job_id} 还没有 Scene，请先调用 cad_analyze_image`)
        // 保存的 Scene 可能被手工改过，重新校验一遍
        const checked = checkScene(job.scene, job.request, job.confirmations.map((c) => c.value))
        if (checked.errors.length) return { ok: false, error: `Scene 校验失败：${checked.errors.join('；')}` }
        const pending = pendingConfirmations(checked.scene)
        if (pending.length) {
          return { ok: false, job_id: args.job_id, pending, error: `还有 ${pending.length} 项尺寸未经用户确认：${pendingText(pending)}。请先让用户确认并调用 cad_confirm_dimensions` }
        }
        // 已有有效计划就沿用：重复调用不该再花一次 Kimi 的两三分钟，也不该因为中途被中止而弄坏任务状态
        if (args.replan !== true) {
          const existing = reusablePlan(job)
          if (existing) return { ok: true, job_id: job.job_id, state: job.state, plan: existing, attempts: 0, reused: true }
        }
        // 重新规划：FAILED 先回到 ANALYZING，再进入 PLANNING
        if (job.state === 'FAILED') await updateJob(dataDir, args.job_id, {}, { state: 'ANALYZING' })
        if (job.state === 'FAILED' || job.state === 'ANALYZING') await updateJob(dataDir, args.job_id, {}, { state: 'PLANNING' })
        // 规划要两三分钟：记下开始时间，右侧页据此显示“规划中，已用 N 秒”，不用等规划结束才有反馈
        await updateJob(dataDir, args.job_id, { planning_since: new Date().toISOString(), error: null })
        await refreshStage(dataDir, args.job_id)
        const planned = await createPlan({ scene: checked.scene, request: job.request, signal: exec?.signal })
        // 补齐 Kimi 容易漏的校验（总长、包含关系）、预览步骤和 GLB；补完必须重新通过计划校验
        const { plan, notes } = normalizePlan(planned.plan, checked.scene)
        const normalized = checkPlan(plan)
        if (normalized.errors.length) throw new JobError(`计划补充校验后没有通过：${normalized.errors.slice(0, 5).join('；')}`)
        const attempts = planned.attempts
        // 规划成功后清掉之前失败留下的 error，避免任务记录里状态和错误互相矛盾
        // 只有这个时刻之后提交的 FreeCAD 任务才算这份计划的执行过程；重新规划时上一轮的进度作废。
        // 清零之前把被替换的计划存档，并和新计划比一遍：装配部件和校验条件悄悄变了，操作人要能看到
        let changes = []
        const now = new Date().toISOString()
        const saved = await mutateJob(dataDir, args.job_id, (current) => {
          if (current.plan) changes = diffPlans(current.plan, plan)
          return {
            patch: {
              plan,
              plan_at: now,
              plan_history: current.plan ? [...current.plan_history, archivePlan(current, now)].slice(-MAX_PLAN_HISTORY) : current.plan_history,
              progress: {}, extra_jobs: [], repairs: 0, repair_at: null, repair_baseline: [], repair_log: [], reviews: [], review_gate: true, review_decision: null, planning_since: null, error: null,
            },
            states: ['MODELING'],
          }
        })
        await refreshStage(dataDir, saved.job_id)
        return { ok: true, job_id: saved.job_id, state: saved.state, plan, attempts, notes, ...(changes.length ? { changes } : {}) }
      } catch (error) {
        // 用户中止不是规划失败：任务保持原状态，已有的计划和执行进度不受影响。其他错误才记成 FAILED
        if (!exec?.signal?.aborted) await updateJob(dataDir, args.job_id, { error: message(error), planning_since: null }, { state: 'FAILED' }).catch(() => {})
        // 用户中止时任务保持原状态，但“规划中”的标记要清掉，页面不能一直显示规划中
        else await updateJob(dataDir, args.job_id, { planning_since: null }).catch(() => {})
        await refreshStage(dataDir, args.job_id)
        return { ...fail(error), transient: isTransient(error) }
      }
    },
  }
}

// ---------------------------------------------------------------- 执行过程：状态、恢复、修复、预览自评

const stepLine = (s) => `${s.status === 'COMPLETED' ? '✓' : s.status === 'FAILED' ? '✗' : s.status === 'PENDING' ? '·' : '…'} ${s.step_id} | ${s.tool} | ${s.status}${s.attempts > 1 ? `（尝试 ${s.attempts} 次）` : ''}${s.fc_job_id ? ` | ${s.fc_job_id}` : ''}${s.optional ? ' | 可选' : ''}`

export function statusText(value) {
  if (!value.ok) return `查询失败：${value.error}`
  const lines = [
    `任务 ${value.job_id}：${value.state}，必做步骤 ${value.steps_completed}/${value.steps_total} 已完成。${value.request ? `需求：${value.request}` : ''}`,
  ]
  if (value.monitoring === false) lines.push(`警告：看不到 FreeCAD 的执行过程，以下进度来自上次同步，不可信。${value.monitor_problem}`)
  if (value.steps.length) lines.push(...value.steps.map(stepLine))
  if (value.failed_step) lines.push(`失败：${value.failed_step.step_id}（${value.failed_step.tool}）${value.failed_step.error ? `：${value.failed_step.error}` : ''}`)
  if (value.next_step) lines.push(`下一步：${value.next_step.step_id} | ${value.next_step.tool} | ${JSON.stringify(value.next_step.arguments)}`)
  if (value.extra_jobs.length) lines.push(`计划之外的 FreeCAD 任务：${value.extra_jobs.map((j) => `${j.tool} ${j.state} ${j.fc_job_id}`).join('；')}`)
  for (const w of value.warnings) lines.push(`注意：${w}`)
  if (value.last_repair) lines.push(`最近的修复方案：${JSON.stringify(value.last_repair)}`)
  if (value.review?.status && value.review.status !== 'off' && value.state === 'REVIEWING') lines.push(`预览自评闸门：${value.review.status}${value.review.issues?.length ? `；问题：${value.review.issues.map((i) => `[${i.severity}] ${i.description}`).join('；')}` : ''}`)
  if (value.result_file) lines.push(`结果页清单：${value.result_file}`)
  // 重新规划会清零当前计划的修复次数。整个任务经历过的失败和重建单独列出，汇报时不能只报最终计划的 0 次
  if (value.replans) {
    const earlier = value.earlier_plans.map((p) => `${p.plan_id}${p.failed_step ? `：${p.failed_step} 失败，${p.error ?? '原因未记录'}` : ''}（修复 ${p.repairs} 次，装配 ${p.parts} 个部件）`)
    lines.push(`整个任务重新规划过 ${value.replans} 次，累计自动修复 ${value.repairs_total} 次。被替换的计划：${earlier.join('；')}`)
  }
  lines.push(`修复次数 ${value.repairs}/${MAX_REPAIRS}（仅当前计划）。下一步建议：${value.hint}`)
  return lines.join('\n')
}

// Harness 的工具输出 Schema 只支持单一 type，不支持 type 数组。可为 null 的字段用 oneOf 表达
const nullable = (type) => ({ oneOf: [{ type }, { type: 'null' }] })

const statusOutput = {
  schema: {
    type: 'object',
    additionalProperties: false,
    properties: {
      ok: { type: 'boolean' },
      job_id: { type: 'string' },
      state: { type: 'string' },
      request: { type: 'string' },
      updated_at: { type: 'string' },
      error: nullable('string'),
      monitoring: { type: 'boolean' },
      monitor_problem: nullable('string'),
      steps: { type: 'array' },
      steps_total: { type: 'integer' },
      steps_completed: { type: 'integer' },
      failed_step: nullable('object'),
      next_step: nullable('object'),
      extra_jobs: { type: 'array' },
      warnings: { type: 'array' },
      repairs: { type: 'integer' },
      repairs_left: { type: 'integer' },
      replans: { type: 'integer' },
      repairs_total: { type: 'integer' },
      earlier_plans: { type: 'array' },
      last_repair: nullable('object'),
      pending: { type: 'integer' },
      review: nullable('object'),
      hint: { type: 'string' },
      result_file: nullable('string'),
    },
    required: ['ok'],
  },
  render: (_args, value) => [{ type: 'text', text: statusText(value) }],
}

export function makeJobStatus({ dataDir, fcDir }) {
  return {
    name: 'cad_job_status',
    description:
      '查看任务的真实执行进度：Node 侧直接读取 FreeCAD 的任务记录，把每个 FreeCAD 任务对应到计划步骤，给出每步状态、失败原因、下一步和建议。' +
      '这是权威进度，不依赖你的记忆。每次提交一批 FreeCAD 步骤、遇到失败、或会话恢复后都先调用它。',
    parameters: { type: 'object', properties: { job_id: jobIdProperty }, required: ['job_id'], additionalProperties: false },
    output: statusOutput,
    async execute(args) {
      try {
        const { job, derived, available, problem } = await syncJob(dataDir, fcDir, args.job_id)
        return { ok: true, ...jobSummary(job, derived, { available, problem }), result_file: await existingResultFile(dataDir, job) }
      } catch (error) {
        return fail(error)
      }
    },
  }
}

export function makeListJobs({ dataDir }) {
  return {
    name: 'cad_list_jobs',
    description: '列出最近的建模任务（任务 ID、状态、需求摘要），用于会话中断后找回任务。找到后用 cad_job_status 看进度并继续。',
    parameters: {
      type: 'object',
      properties: { limit: { type: 'integer', minimum: 1, maximum: 20, description: '最多返回几个，默认 10' } },
      additionalProperties: false,
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: { ok: { type: 'boolean' }, jobs: { type: 'array' }, error: { type: 'string' } },
        required: ['ok'],
      },
      render: (_args, value) => [{
        type: 'text',
        text: value.ok
          ? value.jobs.length
            ? value.jobs.map((j) => `${j.job_id} | ${j.state} | ${j.updated_at} | ${j.request}`).join('\n')
            : '没有任何任务'
          : `列出失败：${value.error}`,
      }],
    },
    async execute(args) {
      try {
        const limit = Number.isInteger(args?.limit) ? Math.min(Math.max(args.limit, 1), 20) : 10
        return { ok: true, jobs: (await listJobs(dataDir)).slice(0, limit) }
      } catch (error) {
        return fail(error)
      }
    },
  }
}

const repairText = (value) => {
  if (!value.ok) return `修复方案生成失败：${value.error}`
  const r = value.repair
  const head = r.can_auto_repair
    ? `任务 ${value.job_id} 第 ${value.repairs}/${MAX_REPAIRS} 次修复，针对 ${value.step_id}：${r.diagnosis}`
    : `任务 ${value.job_id} 针对 ${value.step_id} 的修复诊断（已用 ${value.repairs}/${MAX_REPAIRS} 次）：${r.diagnosis}`
  if (!r.can_auto_repair) return `${head}\n没有可行的自动修复，任务保持 FAILED，没有消耗修复次数。停止重试：向用户如实报告失败的步骤、错误和这个诊断，由用户决定下一步（例如校验期望本身有误时，要用户确认后才能改期望）。`
  if (r.needs_user) return `${head}\n需要用户确认：${r.user_question}\n用户同意前不要执行任何动作；用户拒绝就停止并报告。`
  const steps = [...r.actions.map((a, i) => `${i + 1}. ${a.tool} ${JSON.stringify(a.arguments)}${a.note ? `（${a.note}）` : ''}`)]
  if (r.retry_step) steps.push(`${steps.length + 1}. 重做 ${r.retry_step.step_id}，参数：${JSON.stringify(r.retry_step.arguments)}`)
  return `${head}\n按顺序执行（每个 FreeCAD 工具加 mcp__freecad__ 前缀，提交后等它完成）：\n${steps.join('\n')}\n做完后调用 cad_job_status 确认，再继续剩余步骤。`
}

export function makeProposeRepair({ dataDir, fcDir }) {
  return {
    name: 'cad_propose_repair',
    description:
      '任务处于 FAILED 时，让 Kimi 根据失败步骤、错误和日志给出修复方案：先调整的参数（cad_modify_component）和失败步骤改用的参数。' +
      `每次调用消耗一次自动修复机会，最多 ${MAX_REPAIRS} 次，用完后必须停止并向用户报告。方案要求用户确认时，先问用户，同意后才能执行。` +
      '方案只含已登记工具的参数，由你按顺序调用，不含代码。',
    parameters: { type: 'object', properties: { job_id: jobIdProperty }, required: ['job_id'], additionalProperties: false },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          ok: { type: 'boolean' },
          job_id: { type: 'string' },
          state: { type: 'string' },
          step_id: { type: 'string' },
          repair: { type: 'object' },
          repairs: { type: 'integer' },
          repairs_left: { type: 'integer' },
          attempts: { type: 'integer' },
          limit_reached: { type: 'boolean' },
          transient: { type: 'boolean' },
          error: { type: 'string' },
        },
        required: ['ok'],
      },
      render: (_args, value) => [{ type: 'text', text: repairText(value) }],
    },
    async execute(args, exec) {
      try {
        // 先同步：失败原因以 FreeCAD 任务记录为准，不是模型的转述
        const synced = await syncJob(dataDir, fcDir, args.job_id)
        const job = synced.job
        if (!job.plan) throw new JobError(`任务 ${args.job_id} 还没有计划`)
        if (job.state !== 'FAILED') {
          return { ok: false, job_id: job.job_id, state: job.state, error: `任务当前是 ${job.state}，只有 FAILED 的任务才需要修复。用 cad_job_status 查看进度` }
        }
        if (!synced.available) return { ok: false, job_id: job.job_id, error: `${synced.problem}。无法确认失败原因，不能修复` }
        if ((job.repairs ?? 0) >= MAX_REPAIRS) return { ok: false, job_id: job.job_id, limit_reached: true, error: limitMessage() }

        const failed = synced.derived.rows.find((r) => !r.optional && r.status === 'FAILED')
        if (!failed) throw new JobError('任务标记为失败，但找不到失败的步骤。用 cad_job_status 查看')
        const planStep = job.plan.steps.find((s) => s.step_id === failed.step_id)
        const records = (await readRecords(fcDir, { sinceMs: Date.parse(job.plan_at ?? '') || 0 })) ?? []
        const record = records.find((r) => r.id === failed.fc_job_id)
        const log = failed.fc_job_id ? await readLogTail(fcDir, failed.fc_job_id) : ''
        // 失败时实际使用的参数（可能是上一次修复后的版本），比计划里的更准
        const currentStep = { step_id: planStep.step_id, tool: planStep.tool, arguments: record?.arguments ?? planStep.arguments }
        const document = planStep.arguments.document ?? job.plan.steps[0].arguments.document
        const { repair, attempts } = await proposeRepair({
          request: job.request,
          failedStep: currentStep,
          error: failed.error ?? job.error ?? '',
          log,
          attempts: job.repair_log,
          document,
          signal: exec?.signal,
        })
        // 没有可行的自动修复：没有任何动作可做，不占用修复机会，任务保持 FAILED（进入 REPAIRING 只会等一个不存在的方案）。
        // 方案记进 repair_log，下一次提修复时 Kimi 能看到这条路已经走不通
        if (!repair.can_auto_repair) {
          const logged = await mutateJob(dataDir, job.job_id, (current) => ({
            patch: { repair_log: [...current.repair_log, { at: new Date().toISOString(), step_id: failed.step_id, diagnosis: repair.diagnosis, strategy: repair.strategy, can_auto_repair: false, needs_user: false, actions: [], retry_step: null }].slice(-10) },
          }))
          return { ok: true, job_id: logged.job_id, state: logged.state, step_id: failed.step_id, repair, repairs: logged.repairs, repairs_left: repairsLeft(logged), attempts }
        }
        // 方案通过校验之后才占用一次修复机会
        const baseline = synced.derived.rows.filter((r) => r.status === 'FAILED' && r.fc_job_id).map((r) => r.fc_job_id)
        const saved = await startRepair(
          dataDir,
          job.job_id,
          {
            step_id: failed.step_id,
            diagnosis: repair.diagnosis,
            strategy: repair.strategy,
            can_auto_repair: repair.can_auto_repair,
            needs_user: repair.needs_user,
            actions: repair.actions,
            retry_step: repair.retry_step ?? null,
          },
          baseline,
        )
        return {
          ok: true,
          job_id: saved.job_id,
          state: saved.state,
          step_id: failed.step_id,
          repair,
          repairs: saved.repairs,
          repairs_left: repairsLeft(saved),
          attempts,
        }
      } catch (error) {
        return { ...fail(error), transient: isTransient(error) }
      }
    },
  }
}

// ---------------------------------------------------------------- 用户对修复方案的同意

export function makeApproveRepair({ dataDir, fcDir }) {
  return {
    name: 'cad_approve_repair',
    description:
      '记录用户同意了需要确认的修复方案（cad_propose_repair 返回 needs_user 为 true 的那种），并把方案里重做步骤的参数写回计划。' +
      '只在用户明确同意后才能调用，不要替用户决定；用户不同意就不要调用，停止并报告。调用之后再按方案执行动作、重做失败的步骤。note 写用户的原话或简述。',
    parameters: {
      type: 'object',
      properties: { job_id: jobIdProperty, note: { type: 'string', description: '用户的同意和理由，原话或简述' } },
      required: ['job_id'],
      additionalProperties: false,
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: { ok: { type: 'boolean' }, job_id: { type: 'string' }, state: { type: 'string' }, step_id: { type: 'string' }, notes: { type: 'array', items: { type: 'string' } }, error: { type: 'string' } },
        required: ['ok'],
      },
      render: (_args, value) => [{
        type: 'text',
        text: value.ok
          ? `已记录用户的同意${value.step_id ? `，计划里 ${value.step_id} 的参数已改成方案里重做用的那一组` : ''}。${value.notes?.length ? `校验期望的调整：${value.notes.join('；')}。` : ''}现在按方案执行动作、重做失败的步骤，做完调用 cad_job_status 确认。`
          : `记录失败：${value.error}`,
      }],
    },
    async execute(args) {
      try {
        const synced = await syncJob(dataDir, fcDir, args.job_id) // 先同步，状态以 FreeCAD 任务记录为准
        if (!synced.available) throw new JobError(`${synced.problem}。无法确认任务当前的状态`)
        const done = await approveRepair(dataDir, args.job_id, args.note)
        return { ok: true, job_id: args.job_id, state: done.job.state, ...(done.step_id ? { step_id: done.step_id } : {}), notes: done.notes }
      } catch (error) {
        return fail(error)
      }
    },
  }
}

// ---------------------------------------------------------------- 用户对预览自评的决定

export function makeReviewDecision({ dataDir, fcDir }) {
  return {
    name: 'cad_review_decision',
    description:
      '记录用户对预览自评的决定，让停在 REVIEWING 的任务继续。只在用户明确说了才能调用，不要替用户决定。' +
      'accepted：用户看过自评指出的问题，接受现状继续导出。skipped：预览检查做不了（渲染或自评一直失败），用户决定跳过。' +
      '决定只对当前这一次预览有效；模型改过或重新渲染后作废，要重新评。note 写用户的原话或简述。',
    parameters: {
      type: 'object',
      properties: {
        job_id: jobIdProperty,
        decision: { type: 'string', enum: ['accepted', 'skipped'] },
        note: { type: 'string', description: '用户的决定和理由，原话或简述' },
      },
      required: ['job_id', 'decision'],
      additionalProperties: false,
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: { ok: { type: 'boolean' }, job_id: { type: 'string' }, state: { type: 'string' }, decision: { type: 'string' }, error: { type: 'string' } },
        required: ['ok'],
      },
      render: (_args, value) => [{
        type: 'text',
        text: value.ok ? `已记录用户的决定（${value.decision === 'accepted' ? '接受预览自评指出的问题' : '跳过预览检查'}）。任务状态 ${value.state}。继续导出，汇报时要写明这一点。` : `记录失败：${value.error}`,
      }],
    },
    async execute(args) {
      try {
        const synced = await syncJob(dataDir, fcDir, args.job_id)
        const job = synced.job
        if (!job.plan) throw new JobError(`任务 ${args.job_id} 还没有计划`)
        if (job.review_gate !== true) throw new JobError('这个任务没有启用预览自评闸门，不需要记录决定')
        if (!synced.available) throw new JobError(`${synced.problem}。无法确认当前预览对应哪个模型`)
        const gate = reviewGate(job, synced.derived.rows)
        if (gate.open) throw new JobError(`任务当前不需要决定（预览自评状态：${gate.status}）`)
        if (args.decision === 'accepted' && gate.status !== 'blocked') {
          throw new JobError(gate.status === 'not_reviewed' ? '还没有做预览自评，先调用 cad_review_preview。自评做不了时才能选 skipped' : '没有可用的预览图，先渲染预览。渲染做不了时才能选 skipped')
        }
        const entry = { fc_job_id: gate.render_id, decision: args.decision, note: String(args.note ?? '').slice(0, 300), at: new Date().toISOString() }
        await mutateJob(dataDir, args.job_id, () => ({ patch: { review_decision: entry } }))
        const after = await syncJob(dataDir, fcDir, args.job_id)
        return { ok: true, job_id: args.job_id, state: after.job.state, decision: args.decision }
      } catch (error) {
        return fail(error)
      }
    },
  }
}

const SUMMARY_MAX_COMPONENTS = 30
const sceneSummary = (scene) => {
  const dims = scene.dimensions.slice(0, 60).map((d) => `${d.component_id}.${d.name}=${d.value}${d.unit}`)
  const parts = scene.components.slice(0, SUMMARY_MAX_COMPONENTS).map((c) => `${c.id}（${c.name}，${c.geometry_type}${c.count ? ` ×${c.count}` : ''}）`)
  return `类型：${scene.machine_type}\n组件：${parts.join('；')}\n尺寸：${dims.join('；')}`
}

const GATE_NOTE = {
  passed: '预览检查通过，可以导出。',
  blocked: '预览自评发现问题，已暂停导出，任务停在 REVIEWING。把问题如实告诉用户，用 ask_user 让用户选：修改模型（按用户要求改，改完重新渲染、校验、检查），或接受现状继续导出（用户明确同意后调用 cad_review_decision，decision 为 accepted）。不要替用户选，不要自行改动用户给定的尺寸。',
  accepted: '用户已接受这些问题，可以导出。',
  skipped: '用户已决定跳过预览检查，可以导出。',
}

const reviewText = (value) => {
  if (!value.ok) return `预览检查失败：${value.error}`
  const r = value.review
  const issues = r.issues.map((i) => `- [${i.severity}] ${i.view}：${i.description}`)
  return [
    `任务 ${value.job_id} 预览检查（${value.views.join('、')}）：${r.matches ? '符合需求' : '不符合需求'}，把握 ${r.confidence}。`,
    r.observations.length ? `看到：${r.observations.join('；')}` : '',
    ...issues,
    r.suggestion ? `建议：${r.suggestion}` : '',
    GATE_NOTE[value.gate] || (r.issues.some((i) => i.severity === 'major') || !r.matches ? '有严重问题：如实告诉用户，并问是否需要修改。不要自行改动用户给定的尺寸。' : ''),
    '这是视觉判断，不替代几何校验的数字。如实转告用户。',
  ].filter(Boolean).join('\n')
}

export function makeReviewPreview({ dataDir, fcDir }) {
  return {
    name: 'cad_review_preview',
    description:
      '读取已渲染的预览图（mcp__freecad__cad_render_preview 生成），交给 Kimi 判断模型结构是否符合需求和 Scene。' +
      '先用 cad_job_status 确认预览步骤已完成。结论只是视觉判断，不替代几何校验。它是导出前的闸门：通过就放行；发现严重问题时任务停在 REVIEWING，不能导出，要如实告诉用户，由用户决定修改还是接受。',
    parameters: { type: 'object', properties: { job_id: jobIdProperty }, required: ['job_id'], additionalProperties: false },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          ok: { type: 'boolean' },
          job_id: { type: 'string' },
          state: { type: 'string' },
          views: { type: 'array' },
          review: { type: 'object' },
          gate: { type: 'string' },
          attempts: { type: 'integer' },
          transient: { type: 'boolean' },
          error: { type: 'string' },
        },
        required: ['ok'],
      },
      render: (_args, value) => [{ type: 'text', text: reviewText(value) }],
    },
    async execute(args, exec) {
      try {
        const synced = await syncJob(dataDir, fcDir, args.job_id)
        const job = synced.job
        if (!job.scene || !job.plan) throw new JobError(`任务 ${args.job_id} 还没有计划`)
        if (!synced.available) throw new JobError(`${synced.problem}。无法确认预览图来自哪个模型`)
        const records = (await readRecords(fcDir, { sinceMs: Date.parse(job.plan_at ?? '') || 0 })) ?? []
        const document = job.plan.steps[0].arguments.document
        // 取最近一次成功的预览任务，只用它的文件
        const render = [...records].reverse().find((r) => r.tool === 'cad_render_preview' && r.state === 'COMPLETED' && r.arguments.document === document)
        if (!render) throw new JobError('还没有渲染过预览。先调用 mcp__freecad__cad_render_preview 并等它完成')
        // 预览之后几何又变了：这些图已经过时
        const changedAfter = records.some((r) => r.state === 'COMPLETED' && !['cad_validate', 'cad_export', 'cad_render_preview'].includes(r.tool) && (r.finishedMs ?? 0) > (render.finishedMs ?? 0))
        if (changedAfter) throw new JobError('预览之后模型又被修改过，这些图已经过时。请重新渲染预览')

        const images = []
        for (const file of render.result?.files ?? []) {
          const path = previewPath(fcDir, file.path)
          if (!path) continue
          const info = await stat(path).catch(() => undefined)
          if (!info || info.size > MAX_PREVIEW_BYTES) continue
          const bytes = await readFile(path)
          if (sniffMediaType(bytes) !== 'image/png') continue
          images.push({ view: file.view, part: imagePart('image/png', bytes) })
        }
        if (!images.length) throw new JobError('预览文件读不到或不是有效的 PNG。请重新渲染预览')

        const { review, attempts } = await reviewPreview({ request: job.request, sceneSummary: sceneSummary(job.scene), images, signal: exec?.signal })
        const entry = { at: new Date().toISOString(), fc_job_id: render.id, views: images.map((i) => i.view), matches: review.matches, confidence: review.confidence, issues: review.issues }
        // 只记录结论，不改任务状态：自评是视觉判断，不是某个步骤失败。是否修改模型由用户决定
        const saved = await mutateJob(dataDir, args.job_id, (current) => ({ patch: { reviews: [...current.reviews, entry].slice(-10) } }))
        // 自评写进了任务记录，立刻同步一次：闸门据此放行或停在 REVIEWING，右侧结果页也马上带上它
        const after = await syncJob(dataDir, fcDir, args.job_id).catch(() => null)
        const gate = after?.derived ? reviewGate(after.job, after.derived.rows).status : 'off'
        return { ok: true, job_id: saved.job_id, state: after?.job.state ?? saved.state, views: entry.views, review, gate, attempts }
      } catch (error) {
        return { ...fail(error), transient: isTransient(error) }
      }
    },
  }
}
