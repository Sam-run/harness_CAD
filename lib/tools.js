// 主模型可调用的 Kimi 侧工具：
//   cad_analyze_image      图文 -> MechanicalScene（Kimi）
//   cad_confirm_dimensions 把用户确认的尺寸写回 Scene
//   cad_create_plan        已确认的 Scene -> CADPlan（Kimi）
// 工具定义是手写的普通对象，bundle 不 import DSH 包（与 dsh-patent-3d 相同）。
// 成功返回 { ok: true, ... }，失败返回 { ok: false, error }，不抛异常，让主模型读到原因。

import { loadImages } from './images.js'
import { analyzeScene, createPlan, ModelOutputError } from './analysis.js'
import { KimiError, KimiConfigError } from './kimi.js'
import { checkScene, pendingConfirmations, applyConfirmations } from './contracts.js'
import { createJob, loadJob, updateJob, JobError } from './jobs.js'

function message(error) {
  if (error instanceof ModelOutputError) {
    const detail = error.errors?.length ? `：${error.errors.slice(0, 5).join('；')}` : ''
    return `${error.message}${detail}`
  }
  return error instanceof Error ? error.message : String(error)
}

const fail = (error) => ({ ok: false, error: message(error) })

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
    '步骤（按顺序执行，arguments 原样传给 mcp__freecad__<tool>）：',
    ...steps,
    `校验：${JSON.stringify(plan.validation)}`,
  ].join('\n')
}

const jobIdProperty = { type: 'string', description: '任务 ID，形如 job-0123456789ab，由 cad_analyze_image 返回' }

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
          ? `任务 ${value.job_id} 已生成 Scene（${value.scene.components.length} 个组件，${value.scene.dimensions.length} 项尺寸，分析了 ${value.images} 张图片）。\n待确认尺寸：${pendingText(value.pending)}\n${value.warnings.length ? `警告：${value.warnings.join('；')}\n` : ''}假设：${value.scene.assumptions.join('；') || '无'}\n未知：${value.scene.unknowns.join('；') || '无'}`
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
        const { scene, warnings, attempts } = await analyzeScene({ request, images, signal: exec?.signal })
        const pending = pendingConfirmations(scene)
        const saved = await updateJob(dataDir, job.job_id, { scene }, { state: 'PLANNING', note: `待确认 ${pending.length} 项` })
        return { ok: true, job_id: saved.job_id, state: saved.state, scene, pending, warnings, images: images.length, attempts }
      } catch (error) {
        if (job) await updateJob(dataDir, job.job_id, { error: message(error) }, { state: 'FAILED' }).catch(() => {})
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
      '如果还有估算或未知的尺寸，返回错误并列出它们，请先让用户确认并调用 cad_confirm_dimensions。计划里只含已注册的 CAD 工具调用，不含代码。',
    parameters: {
      type: 'object',
      properties: { job_id: jobIdProperty },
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
          transient: { type: 'boolean' },
          error: { type: 'string' },
        },
        required: ['ok'],
      },
      // 主模型要按步骤执行，所以文本里必须带完整的 steps 和 arguments，不能只给步骤数
      render: (_args, value) => [{ type: 'text', text: value.ok ? planText(value) : `生成计划失败：${value.error}` }],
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
        // 重新规划：FAILED 先回到 ANALYZING，再进入 PLANNING
        if (job.state === 'FAILED') await updateJob(dataDir, args.job_id, {}, { state: 'ANALYZING' })
        if (job.state === 'FAILED' || job.state === 'ANALYZING') await updateJob(dataDir, args.job_id, {}, { state: 'PLANNING' })
        const { plan, attempts } = await createPlan({ scene: checked.scene, request: job.request, signal: exec?.signal })
        // 规划成功后清掉之前失败留下的 error，避免任务记录里状态和错误互相矛盾
        const saved = await updateJob(dataDir, args.job_id, { plan, error: null }, { state: 'MODELING' })
        return { ok: true, job_id: saved.job_id, state: saved.state, plan, attempts }
      } catch (error) {
        await updateJob(dataDir, args.job_id, { error: message(error) }, { state: 'FAILED' }).catch(() => {})
        return { ...fail(error), transient: isTransient(error) }
      }
    },
  }
}
