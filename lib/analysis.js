// CAD Model Service 的 Node 实现：看图并生成 MechanicalScene，再生成 CADPlan。
// 包含视觉分析、规划、修复和预览自评四类请求。第一版不做 codegen（不生成代码）。
//
// 每次请求：Kimi 的回答先提取 JSON，再过 Schema 和语义校验。校验失败时把具体错误回传给 Kimi 重试一次，
// 仍失败就抛出错误，由工具返回给主模型。主模型不写 Scene 和 Plan。

import { readFile } from 'node:fs/promises'
import { chat, thinkingEnabled, VISION_MAX_TOKENS, VISION_TIMEOUT_MS, PLAN_MAX_TOKENS, PLAN_TIMEOUT_MS, REVIEW_MAX_TOKENS, REVIEW_TIMEOUT_MS, KimiError } from './kimi.js'
import { checkScene, checkPlan, checkRepair, checkReview, CAD_TOOLS } from './contracts.js'

const prompt = (name) => readFile(new URL(`../prompts/${name}.md`, import.meta.url), 'utf8')

// 修正重试的上限：首次 + 1 次修正
export const MAX_ATTEMPTS = 2

export class ModelOutputError extends Error {
  constructor(message, { attempts = 0, errors = [] } = {}) {
    super(message)
    this.name = 'ModelOutputError'
    this.attempts = attempts
    this.errors = errors
  }
}

/** 从回答里取出 JSON 对象：兼容 ```json 代码块和前后多余的文字 */
export function extractJson(text) {
  const fenced = /```(?:json)?\s*([\s\S]*?)```/i.exec(text)
  const candidate = fenced ? fenced[1] : text
  const start = candidate.indexOf('{')
  const end = candidate.lastIndexOf('}')
  if (start === -1 || end <= start) throw new ModelOutputError('回答里没有 JSON 对象')
  try {
    return JSON.parse(candidate.slice(start, end + 1))
  } catch {
    throw new ModelOutputError('回答里的 JSON 无法解析')
  }
}

// 把校验错误整理成给 Kimi 的修正说明，最多列 12 条
function correction(errors) {
  const shown = errors.slice(0, 12).map((e) => `- ${e}`).join('\n')
  const more = errors.length > 12 ? `\n（另有 ${errors.length - 12} 条未列出）` : ''
  return `你上一次的输出没有通过校验：\n${shown}${more}\n请修正这些问题，重新只输出完整的 JSON 对象。`
}

// 通用的“请求、提取、校验、带错误重试”循环。check(raw) 返回 { errors, value, warnings }
async function generate({ messages, options, check }) {
  const conversation = [...messages]
  let lastErrors = []
  let usage = { input_tokens: 0, output_tokens: 0 }
  for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt += 1) {
    const result = await chat(conversation, options)
    usage = { input_tokens: usage.input_tokens + result.usage.input_tokens, output_tokens: usage.output_tokens + result.usage.output_tokens }
    if (result.truncated) {
      lastErrors = ['回答被长度上限截断，JSON 不完整']
    } else {
      try {
        const checked = check(extractJson(result.text))
        if (checked.errors.length === 0) return { value: checked.value, warnings: checked.warnings ?? [], attempts: attempt, usage }
        lastErrors = checked.errors
      } catch (error) {
        if (!(error instanceof ModelOutputError)) throw error
        lastErrors = [error.message]
      }
    }
    conversation.push({ role: 'assistant', content: result.text }, { role: 'user', content: correction(lastErrors) })
  }
  throw new ModelOutputError(`Kimi 连续 ${MAX_ATTEMPTS} 次输出都没有通过校验`, { attempts: MAX_ATTEMPTS, errors: lastErrors })
}

function baseOptions(overrides, env) {
  return { thinking: thinkingEnabled(env), env, ...overrides }
}

/**
 * 图文联合分析，生成 MechanicalScene。
 * request：用户原话。images：loadImages 的返回值，可以为空（只有文字时）。
 */
export async function analyzeScene({ request, images = [], signal, fetchImpl, env = process.env, chatOptions = {} }) {
  const system = await prompt('scene')
  const content = [{ type: 'text', text: `用户需求原文：\n${request}\n\n${images.length ? `附带 ${images.length} 张图片。` : '没有图片，只依据文字。'}` }, ...images.map((i) => i.part)]
  const messages = [{ role: 'system', content: system }, { role: 'user', content }]
  const { value, warnings, attempts, usage } = await generate({
    messages,
    options: baseOptions({ maxTokens: VISION_MAX_TOKENS, timeoutMs: VISION_TIMEOUT_MS, signal, fetchImpl, ...chatOptions }, env),
    check: (raw) => {
      const r = checkScene(raw, request)
      return { errors: r.errors, value: r.scene, warnings: r.warnings }
    },
  })
  return { scene: value, warnings, attempts, usage }
}

// 工具契约给 Kimi 看的简短版本：名称、用途和参数 Schema
function toolsText() {
  return Object.entries(CAD_TOOLS)
    .filter(([name]) => name !== 'cad_get_job' && name !== 'cad_run_steps') // 这两个不进计划：一个只查询，一个是主模型提交步骤的方式
    .map(([name, t]) => `### ${name}\n${t.description}\n参数 Schema：${JSON.stringify(t.arguments)}`)
    .join('\n\n')
}

/** 把已确认的 Scene 转成 CADPlan */
export async function createPlan({ scene, request, signal, fetchImpl, env = process.env, chatOptions = {} }) {
  const system = (await prompt('plan')).replace('{{TOOLS}}', toolsText())
  const messages = [
    { role: 'system', content: system },
    { role: 'user', content: `用户需求原文：\n${request}\n\nScene：\n${JSON.stringify(scene)}` },
  ]
  const { value, warnings, attempts, usage } = await generate({
    messages,
    options: baseOptions({ maxTokens: PLAN_MAX_TOKENS, timeoutMs: PLAN_TIMEOUT_MS, signal, fetchImpl, ...chatOptions }, env),
    check: (raw) => {
      const r = checkPlan(raw)
      return { errors: r.errors, value: r.plan, warnings: [] }
    },
  })
  return { plan: value, warnings, attempts, usage }
}

// 日志和错误信息进入提示词前限长，避免把整段输出带给网关
const clip = (text, max) => (String(text ?? '').length <= max ? String(text ?? '') : `…${String(text).slice(-max)}`)

/**
 * 针对一次失败生成修复方案（只输出参数补丁，不生成代码）。
 * failedStep：{ step_id, tool, arguments }，arguments 是当前生效的参数。
 * attempts：之前的修复尝试 [{ diagnosis, strategy }]，避免重复同一个方案。
 */
export async function proposeRepair({ request, failedStep, error, log = '', attempts = [], document, signal, fetchImpl, env = process.env, chatOptions = {} }) {
  const system = await prompt('repair')
  const modifyContract = CAD_TOOLS.cad_modify_component
  const user = [
    `用户需求原文：\n${request}`,
    `模型文档名：${document}`,
    `失败的步骤：\n${JSON.stringify({ step_id: failedStep.step_id, tool: failedStep.tool, arguments: failedStep.arguments })}`,
    `该工具的参数 Schema：${JSON.stringify(CAD_TOOLS[failedStep.tool]?.arguments ?? {})}`,
    `错误信息：\n${clip(error, 1000)}`,
    `执行日志末尾：\n${clip(log, 1500) || '（无）'}`,
    `之前的修复尝试：\n${attempts.length ? attempts.map((a, i) => `${i + 1}. ${a.diagnosis}（${a.strategy}）`).join('\n') : '（无）'}`,
    `cad_modify_component 的参数 Schema：${JSON.stringify(modifyContract.arguments)}`,
    `cad_move_component 的参数 Schema：${JSON.stringify(CAD_TOOLS.cad_move_component.arguments)}`,
  ].join('\n\n')
  const messages = [{ role: 'system', content: system }, { role: 'user', content: user }]
  const { value, attempts: tries, usage } = await generate({
    messages,
    options: baseOptions({ maxTokens: REVIEW_MAX_TOKENS, timeoutMs: REVIEW_TIMEOUT_MS, signal, fetchImpl, ...chatOptions }, env),
    check: (raw) => {
      const r = checkRepair(raw, { failedStep, document })
      return { errors: r.errors, value: r.repair, warnings: [] }
    },
  })
  return { repair: value, attempts: tries, usage }
}

/**
 * 看渲染出的预览图，判断模型是否符合需求（截图反馈）。
 * images：loadImages 风格的数组，每项 { view, part }，part 是 image_url 内容块。
 * sceneSummary：Scene 的组件和尺寸摘要文本。
 */
export async function reviewPreview({ request, sceneSummary, images, signal, fetchImpl, env = process.env, chatOptions = {} }) {
  if (!images.length) throw new ModelOutputError('没有可供检查的预览图')
  const system = await prompt('review')
  const labels = images.map((i) => i.view).join('、')
  const content = [
    { type: 'text', text: `用户需求原文：\n${request}\n\nScene 摘要：\n${sceneSummary}\n\n下面依次是 ${images.length} 张预览图，视角：${labels}。` },
    ...images.map((i) => i.part),
  ]
  const messages = [{ role: 'system', content: system }, { role: 'user', content }]
  const { value, attempts, usage } = await generate({
    messages,
    options: baseOptions({ maxTokens: REVIEW_MAX_TOKENS, timeoutMs: REVIEW_TIMEOUT_MS, signal, fetchImpl, ...chatOptions }, env),
    check: (raw) => {
      const r = checkReview(raw)
      return { errors: r.errors, value: r.review, warnings: [] }
    },
  })
  return { review: value, attempts, usage }
}

export { KimiError }
