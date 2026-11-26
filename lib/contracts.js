// MechanicalScene 与 CADPlan 的校验：先过 JSON Schema，再过语义规则。
// 语义规则只做确定性检查：引用完整、数值范围、尺寸来源可信度、机型相关的合理性。

import { readFileSync } from 'node:fs'
import { validate } from './schema.js'

const load = (name) => JSON.parse(readFileSync(new URL(`../contracts/${name}`, import.meta.url), 'utf8'))
export const SCENE_SCHEMA = load('mechanical-scene.schema.json')
export const PLAN_SCHEMA = load('cad-plan.schema.json')
export const CAD_TOOLS = load('cad-tools.json').tools

// 全局尺寸挂在这个虚拟组件下，例如风扇整体直径
export const ASSEMBLY_ID = 'assembly'

// 需要用户确认后才能建模的来源
const NEEDS_CONFIRMATION = new Set(['estimated', 'unknown'])

// 取出文本里出现的所有数字，用来核对 user_input 尺寸
function numbersIn(text) {
  return [...String(text ?? '').matchAll(/\d+(?:\.\d+)?/g)].map((m) => Number(m[0]))
}

function rangeError(dim) {
  const label = `${dim.component_id}.${dim.name}`
  if (dim.source === 'unknown') return undefined // unknown 的数值不参与建模
  if (dim.unit === 'mm' && !(dim.value > 0 && dim.value <= 100_000)) return `${label} = ${dim.value} mm 不合理，应大于 0 且不超过 100000`
  if (dim.unit === 'deg' && !(Math.abs(dim.value) <= 360)) return `${label} = ${dim.value}° 超出 ±360°`
  if (dim.unit === 'count' && !(Number.isInteger(dim.value) && dim.value >= 1 && dim.value <= 1000)) return `${label} = ${dim.value} 不是 1 到 1000 的整数`
  return undefined
}

function dimension(scene, componentId, name) {
  return scene.dimensions.find((d) => d.component_id === componentId && d.name === name)
}

// 机型相关的合理性检查。目前只有轴流风扇转子
function sanityErrors(scene) {
  const errors = []
  if (scene.machine_type !== 'axial_fan_rotor') return errors
  const fan = dimension(scene, ASSEMBLY_ID, 'fan_diameter')
  const hub = dimension(scene, 'Hub', 'diameter')
  if (fan && hub && fan.source !== 'unknown' && hub.source !== 'unknown' && !(hub.value < fan.value)) {
    errors.push(`轮毂直径 ${hub.value} mm 必须小于风扇直径 ${fan.value} mm`)
  }
  const twist = dimension(scene, 'Blade', 'twist_angle')
  if (twist && twist.source !== 'unknown' && Math.abs(twist.value) > 90) errors.push(`叶片扭转角 ${twist.value}° 超出 ±90°`)
  return errors
}

/**
 * 校验 MechanicalScene。
 * request 是用户原话：source 为 user_input 的尺寸必须能在其中找到对应数字，找不到就降级为 estimated，
 * 避免模型把自己估的值冒充成用户给的值（设计文档 6.3）。
 * trusted 是用户在对话中后来确认过的数值（任务里的 confirmations），同样视为用户给出的数字。
 * 返回 { errors, scene, warnings }。errors 非空时 scene 不可用。
 */
export function checkScene(raw, request = '', trusted = []) {
  const errors = validate(SCENE_SCHEMA, raw)
  if (errors.length) return { errors, scene: undefined, warnings: [] }

  const scene = structuredClone(raw)
  const warnings = []
  const ids = new Set()
  for (const c of scene.components) {
    if (ids.has(c.id)) errors.push(`组件 id 重复：${c.id}`)
    ids.add(c.id)
  }
  if (ids.has(ASSEMBLY_ID)) errors.push(`组件 id 不能使用保留字 ${ASSEMBLY_ID}`)

  const seen = new Set()
  const typed = [...numbersIn(request), ...trusted.filter((n) => typeof n === 'number')]
  for (const dim of scene.dimensions) {
    if (dim.component_id !== ASSEMBLY_ID && !ids.has(dim.component_id)) errors.push(`尺寸 ${dim.name} 引用了不存在的组件 ${dim.component_id}`)
    const key = `${dim.component_id}.${dim.name}`
    if (seen.has(key)) errors.push(`尺寸重复：${key}`)
    seen.add(key)
    const problem = rangeError(dim)
    if (problem) errors.push(problem)
    if (dim.source === 'user_input' && !typed.some((n) => Math.abs(n - dim.value) < 1e-9)) {
      dim.source = 'estimated'
      dim.confidence = Math.min(dim.confidence, 0.5)
      warnings.push(`${key} = ${dim.value} 标记为用户输入，但在用户原话里找不到这个数字，已降级为估算，需要确认`)
    }
  }
  for (const r of scene.relations) {
    for (const end of [r.from, r.to]) if (!ids.has(end)) errors.push(`关系 ${r.type} 引用了不存在的组件 ${end}`)
  }
  errors.push(...sanityErrors(scene))
  return { errors, scene: errors.length ? undefined : scene, warnings }
}

/** 还需要用户确认的尺寸：来源是 estimated 或 unknown */
export function pendingConfirmations(scene) {
  return scene.dimensions
    .filter((d) => NEEDS_CONFIRMATION.has(d.source))
    .map((d) => ({ component_id: d.component_id, name: d.name, unit: d.unit, value: d.source === 'unknown' ? null : d.value, source: d.source }))
}

/**
 * 把用户确认的尺寸写回 Scene，并标记为 user_input。
 * confirmations: [{ component_id, name, value }]。找不到对应尺寸时新增一项（用户补充了模型没列出的参数）。
 * 返回 { errors, scene }。
 */
export function applyConfirmations(scene, confirmations = []) {
  const next = structuredClone(scene)
  const errors = []
  for (const c of confirmations) {
    const key = `${c?.component_id}.${c?.name}`
    if (typeof c?.component_id !== 'string' || typeof c?.name !== 'string' || typeof c?.value !== 'number' || !Number.isFinite(c.value)) {
      errors.push(`确认项 ${key} 格式不对，需要 component_id、name 和数值 value`)
      continue
    }
    const existing = dimension(next, c.component_id, c.name)
    if (existing) {
      existing.value = c.value
      existing.source = 'user_input'
      existing.confidence = 1
    } else {
      errors.push(`确认项 ${key} 不在尺寸清单里。需要新增尺寸时请先重新分析，或在需求里写明`)
      continue
    }
    const problem = rangeError(existing)
    if (problem) errors.push(problem)
  }
  errors.push(...sanityErrors(next))
  return { errors, scene: errors.length ? undefined : next }
}

/** 校验 CADPlan：Schema、步骤引用、依赖顺序、起止步骤 */
export function checkPlan(raw) {
  const errors = validate(PLAN_SCHEMA, raw)
  if (errors.length) return { errors, plan: undefined }
  const plan = structuredClone(raw)
  const done = new Set()
  plan.steps.forEach((step, index) => {
    if (done.has(step.step_id)) errors.push(`步骤 id 重复：${step.step_id}`)
    for (const dep of step.depends_on ?? []) {
      if (!done.has(dep)) errors.push(`步骤 ${step.step_id} 依赖 ${dep}，但它不在前面的步骤里`)
    }
    done.add(step.step_id)
    // 每一步的 arguments 按该工具的参数契约校验，错��带上步骤 id
    const contract = CAD_TOOLS[step.tool]
    if (contract) {
      for (const e of validate(contract.arguments, step.arguments, `${step.step_id}.arguments`)) errors.push(e)
    }
    if (index === 0 && step.tool !== 'cad_create_document') errors.push('第一步必须是 cad_create_document')
    if (index > 0 && step.tool === 'cad_create_document') errors.push(`步骤 ${step.step_id}：cad_create_document 只能出现一次，且必须是第一步`)
  })
  const tools = plan.steps.map((s) => s.tool)
  if (!tools.includes('cad_validate')) errors.push('计划必须包含 cad_validate 步骤')
  if (plan.exports.length && !tools.includes('cad_export')) errors.push('计划声明了导出格式，但没有 cad_export 步骤')
  if (tools.lastIndexOf('cad_validate') > (tools.includes('cad_export') ? tools.indexOf('cad_export') : Infinity)) {
    errors.push('cad_validate 必须在 cad_export 之前')
  }
  return { errors, plan: errors.length ? undefined : plan }
}
