// MechanicalScene 与 CADPlan 的校验：先过 JSON Schema，再过语义规则。
// 语义规则只做确定性检查：引用完整、数值范围、尺寸来源可信度、机型相关的合理性。

import { readFileSync } from 'node:fs'
import { validate } from './schema.js'

const load = (name) => JSON.parse(readFileSync(new URL(`../contracts/${name}`, import.meta.url), 'utf8'))
export const SCENE_SCHEMA = load('mechanical-scene.schema.json')
export const PLAN_SCHEMA = load('cad-plan.schema.json')
export const REPAIR_SCHEMA = load('cad-repair.schema.json')
export const REVIEW_SCHEMA = load('cad-review.schema.json')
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
 * 避免模型把自己估的值冒充成用户给的值。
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
    // 每一步的 arguments 按该工具的参数契约校验，错误带上步骤 id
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

// ---------------------------------------------------------------- 计划规范化：由代码补齐 Kimi 容易漏掉的校验

/** 进入装配体、可以作为“部件”参与包含检查的步骤：创建几何或做阵列。每个组件只取最终进入装配的那一个（阵列优先于它的源） */
const GEOMETRY_TOOLS = new Set(['cad_create_primitive', 'cad_create_sweep', 'cad_create_blade', 'cad_create_pattern', 'cad_create_linear_pattern'])

/** 计划里每个场景组件 id 对应的 FreeCAD 组件名（只含装配步骤 components 里列出的，并排除被阵列取代的源组件） */
export function componentNamesById(plan) {
  const assembled = new Set(plan.steps.filter((s) => s.tool === 'cad_assemble').flatMap((s) => s.arguments?.components ?? []))
  const patternSources = new Set(plan.steps.filter((s) => s.tool === 'cad_create_pattern' || s.tool === 'cad_create_linear_pattern').map((s) => s.arguments?.source_component))
  const byId = new Map()
  for (const step of plan.steps) {
    if (!GEOMETRY_TOOLS.has(step.tool) || typeof step.component_id !== 'string') continue
    const name = step.arguments?.component_name ?? (step.tool === 'cad_create_pattern' ? `${step.arguments?.source_component}_Pattern` : undefined)
    if (typeof name !== 'string' || !assembled.has(name) || patternSources.has(name)) continue
    byId.set(step.component_id, [...(byId.get(step.component_id) ?? []), name])
  }
  return byId
}

/**
 * 按计划的步骤逐个推算组件的实体数：图元、扫掠件和叶片各 1 个；阵列是 count 乘以源组件的实体数；compound 装配是各组件之和。
 * fuse 融合后的实体数取决于几何是否相交，推算不了（值是 undefined）；中间出现 cad_modify_component 时数量可能被改，整张表都不推算（返回 undefined）。
 * 返回 { solids: 组件名 -> 实体数, final: 最后创建的组件, assembles: 装配名 -> { components, parts } }。
 */
function solidsTable(steps) {
  const solids = new Map()
  const assembles = new Map()
  let final
  for (const step of steps) {
    const a = step.arguments ?? {}
    if (step.tool === 'cad_modify_component') return undefined
    if (step.tool === 'cad_create_primitive' || step.tool === 'cad_create_sweep' || step.tool === 'cad_create_blade') {
      solids.set(a.component_name, 1)
      final = a.component_name
    } else if (step.tool === 'cad_create_pattern' || step.tool === 'cad_create_linear_pattern') {
      const suffix = step.tool === 'cad_create_pattern' ? '_Pattern' : '_LinearPattern'
      const name = a.component_name ?? `${a.source_component}${suffix}`
      const source = solids.get(a.source_component)
      solids.set(name, Number.isInteger(source) && Number.isInteger(a.count) ? source * a.count : undefined)
      final = name
    } else if (step.tool === 'cad_assemble') {
      const components = a.components ?? []
      const parts = components.map((name) => solids.get(name))
      const total = (a.mode ?? 'fuse') === 'compound' && parts.every(Number.isInteger) ? parts.reduce((sum, n) => sum + n, 0) : undefined
      solids.set(a.assembly_name, total)
      assembles.set(a.assembly_name, { components, parts })
      final = a.assembly_name
    }
  }
  return { solids, final, assembles }
}

/**
 * 按计划的步骤推算校验目标的实体数，没把握时返回 undefined（规则见 solidsTable）。
 * steps 只取校验之前的步骤。target 是校验的组件名，不填则取最后一个创建出来的组件（和 FreeCAD 侧“最终组件”的规则一致）。
 */
export function expectedSolids(steps, target) {
  const table = solidsTable(steps)
  if (!table) return undefined
  const count = table.solids.get(target ?? table.final)
  return Number.isInteger(count) && count >= 1 ? count : undefined
}

/**
 * 校验目标是装配体时，按计划推算它的每个部件应有的实体数（部件名 -> 个数）。
 * 校验失败时节点用它说明是哪个部件多了或少了。只含推算得出的部件；目标不是装配体、或一个部件都推算不出来时返回 undefined。
 * fuse 装配的总数推算不出来，但每个部件融合前的实体数仍然确定，所以 fuse 也有结果。
 */
export function expectedPartSolids(steps, target) {
  const table = solidsTable(steps)
  const assembly = table?.assembles.get(target ?? table.final)
  if (!assembly) return undefined
  const out = {}
  assembly.components.forEach((name, i) => {
    const n = assembly.parts[i]
    if (Number.isInteger(n) && n >= 1) out[name] = n
  })
  return Object.keys(out).length ? out : undefined
}

/**
 * 按 Scene 补齐计划里的校验，返回新计划和做了哪些补充（notes，给人看）。
 * 这些都是确定性的规则，不交给 Kimi 记得写：
 *   1. 总长：Scene 里 assembly.overall_length 是用户确认的整机长度，校验要核对轴向总长。
 *   2. 包含关系：Scene 里 contains 关系（容器包含若干组件）要核对落在容器范围内。部件放到机匣外面，包围盒外径和实体数都看不出来。
 *   3. 校验步骤的参数和计划级 validation 保持一致，Node 才能把任务记录对应到这一步（见 progress.js 的匹配规则）。
 *   4. 预览放在校验之前：校验通过后才进入预览自评闸门，预览要在它之前已经渲染好。
 *   5. 实体数：compound 装配的 expect_solids 按计划里的阵列展开后推算。Kimi 常把它写成组件个数，
 *      而一个阵列组件展开后有很多实体，照写会让一个正确的模型校验失败（见 expectedSolids）。
 */
export function normalizePlan(plan, scene) {
  const next = structuredClone(plan)
  const notes = []
  const byId = componentNamesById(next)
  const validateIdx = next.steps.findIndex((s) => s.tool === 'cad_validate')
  const validateStep = next.steps[validateIdx]

  const overall = scene?.dimensions?.find((d) => d.component_id === ASSEMBLY_ID && d.name === 'overall_length' && d.unit === 'mm' && d.source !== 'unknown')
  if (overall && validateStep && next.validation.expect_length_mm === undefined) {
    next.validation.expect_length_mm = overall.value
    validateStep.arguments.expect_length_mm = overall.value
    notes.push(`补充总长校验：${overall.value} mm`)
  }

  // contains 关系：容器的每个组件名合并算容器；被包含的组件取它们的 FreeCAD 名字
  const containers = new Map()
  for (const r of scene?.relations ?? []) {
    if (r.type !== 'contains') continue
    containers.set(r.from, [...(containers.get(r.from) ?? []), r.to])
  }
  if (validateStep && !next.validation.expect_within) {
    for (const [containerId, inside] of containers) {
      const container = byId.get(containerId)
      const components = [...new Set(inside.flatMap((id) => byId.get(id) ?? []))]
      if (!container?.length || !components.length) continue
      const spec = { container, components }
      next.validation.expect_within = spec
      validateStep.arguments.expect_within = spec
      notes.push(`补充包含检查：${components.length} 个部件必须在 ${container.join('、')} 范围内`)
      break // 目前只支持一个容器（机匣）
    }
  }
  if (validateStep) {
    const derivedSolids = expectedSolids(next.steps.slice(0, validateIdx), validateStep.arguments.component_name)
    if (derivedSolids !== undefined) {
      const written = validateStep.arguments.expect_solids ?? next.validation.expect_solids
      if (written !== derivedSolids) notes.push(`校正实体数期望：${written ?? '未写'} -> ${derivedSolids}（按计划的阵列展开后推算）`)
      next.validation.expect_solids = derivedSolids
      validateStep.arguments.expect_solids = derivedSolids
    }
    // 部件明细只用来在实体数不符时说明是哪个部件多了或少了，不参与通过与否。推算得出才写，推算不出来就去掉，不信模型自己写的
    const partSolids = expectedPartSolids(next.steps.slice(0, validateIdx), validateStep.arguments.component_name)
    if (partSolids) validateStep.arguments.expect_part_solids = partSolids
    else delete validateStep.arguments.expect_part_solids
    if (next.validation.expect_solids !== undefined && validateStep.arguments.expect_solids === undefined) validateStep.arguments.expect_solids = next.validation.expect_solids
    if (next.validation.expect_bbox_diameter_mm !== undefined && validateStep.arguments.expect_bbox_diameter_mm === undefined) validateStep.arguments.expect_bbox_diameter_mm = next.validation.expect_bbox_diameter_mm
    if (next.validation.bbox_tolerance_ratio !== undefined && validateStep.arguments.bbox_tolerance_ratio === undefined) validateStep.arguments.bbox_tolerance_ratio = next.validation.bbox_tolerance_ratio
  }

  // 预览放到校验之前，并让校验依赖预览
  const renderIdx = next.steps.findIndex((s) => s.tool === 'cad_render_preview')
  if (renderIdx > validateIdx && validateIdx >= 0) {
    const [render] = next.steps.splice(renderIdx, 1)
    const before = next.steps[validateIdx - 1]
    render.depends_on = before ? [before.step_id] : []
    next.steps.splice(validateIdx, 0, render)
    const moved = next.steps.find((s) => s.tool === 'cad_validate')
    moved.depends_on = [...new Set([...(moved.depends_on ?? []).filter((d) => d !== render.step_id), render.step_id])]
    notes.push('预览调整到校验之前')
  }
  // 没有预览步骤时补一个：预览自评闸门需要图。放在校验之前，目标是装配体
  if (!next.steps.some((s) => s.tool === 'cad_render_preview') && validateIdx >= 0) {
    const document = next.steps[0].arguments.document
    let step_id = 'render_preview'
    while (next.steps.some((s) => s.step_id === step_id)) step_id += '_'
    const before = next.steps[validateIdx - 1]
    next.steps.splice(validateIdx, 0, { step_id, tool: 'cad_render_preview', arguments: { document, views: ['iso', 'front', 'side', 'top'] }, depends_on: before ? [before.step_id] : [], note: '预览自评需要的图（代码补充）' })
    const moved = next.steps.find((s) => s.tool === 'cad_validate')
    moved.depends_on = [...new Set([...(moved.depends_on ?? []), step_id])]
    notes.push('补充预览步骤')
  }

  // GLB 是查看器用的，不是交付物：总是追加
  const exportStep = next.steps.find((s) => s.tool === 'cad_export')
  if (exportStep && !exportStep.arguments.formats.includes('GLB')) {
    exportStep.arguments.formats = [...exportStep.arguments.formats, 'GLB']
    notes.push('追加 GLB（右侧按部件查看用）')
  }
  if (!next.exports.includes('GLB')) next.exports = [...next.exports, 'GLB']
  return { plan: next, notes }
}

// ---------------------------------------------------------------- 重新规划：新旧计划的差异

/** 步骤产出的 FreeCAD 组件名。阵列没写 component_name 时用工具的默认名 */
function producedName(step) {
  const a = step.arguments ?? {}
  if (typeof a.component_name === 'string') return a.component_name
  if (step.tool === 'cad_create_pattern') return `${a.source_component}_Pattern`
  if (step.tool === 'cad_create_linear_pattern') return `${a.source_component}_LinearPattern`
  return undefined
}

// 重新规划时要对比的校验期望（数值型）
const VALIDATION_FIELDS = [
  ['expect_solids', '实体数期望'],
  ['expect_bbox_diameter_mm', '外径期望（mm）'],
  ['expect_length_mm', '总长期望（mm）'],
  ['bbox_tolerance_ratio', '容差比例'],
]

/**
 * 计划里决定“最终模型是什么、按什么标准验收”的事实：最后一次装配的直接部件、校验步骤实际使用的期望。
 * keyOf 把 FreeCAD 组件名换成场景组件 id（同一个组件在新旧计划里改了名不算增删），没有 id 的用名字本身。
 */
export function planFacts(plan) {
  const idByName = new Map()
  for (const step of plan.steps) {
    const name = producedName(step)
    if (typeof name !== 'string') continue
    // 阵列没写 component_id 时沿用源组件的：同一个部件在新旧计划里换了阵列名，不算增删
    const id = step.component_id ?? idByName.get(step.arguments?.source_component)
    if (typeof id === 'string') idByName.set(name, id)
  }
  const assemble = [...plan.steps].reverse().find((s) => s.tool === 'cad_assemble')
  const validateStep = plan.steps.find((s) => s.tool === 'cad_validate')
  return {
    keyOf: (name) => idByName.get(name) ?? name,
    parts: assemble?.arguments?.components ?? [],
    // 校验步骤的参数才是实际执行的，计划级 validation 只作补充
    validation: { ...plan.validation, ...(validateStep?.arguments ?? {}) },
  }
}

/**
 * 新旧计划的差异，每条一行中文，没有差异返回空数组。
 * 重新规划会悄悄换掉装配部件和校验条件（部件少了一个、实体数期望变了），操作人需要据此判断模型是否仍满足需求。
 */
export function diffPlans(before, after) {
  const a = planFacts(before)
  const b = planFacts(after)
  const compare = (listA, listB) => ({
    removed: listA.filter((n) => !listB.some((m) => b.keyOf(m) === a.keyOf(n))),
    added: listB.filter((m) => !listA.some((n) => a.keyOf(n) === b.keyOf(m))),
  })
  const change = ({ removed, added }) => [removed.length && `减少 ${removed.join('、')}`, added.length && `增加 ${added.join('、')}`].filter(Boolean).join('；')
  const lines = []

  const parts = compare(a.parts, b.parts)
  if (parts.removed.length || parts.added.length) lines.push(`装配部件 ${a.parts.length} -> ${b.parts.length} 个：${change(parts)}`)
  for (const [field, label] of VALIDATION_FIELDS) {
    if (!Object.is(a.validation[field], b.validation[field])) lines.push(`${label}：${a.validation[field] ?? '未设'} -> ${b.validation[field] ?? '未设'}`)
  }
  const [withinA, withinB] = [a.validation.expect_within, b.validation.expect_within]
  if (withinA && !withinB) lines.push('包含检查：新计划取消了')
  else if (!withinA && withinB) lines.push('包含检查：新计划新增')
  else if (withinA && withinB) {
    const container = compare(withinA.container, withinB.container)
    if (container.removed.length || container.added.length) lines.push(`包含检查的容器：${withinA.container.join('、')} -> ${withinB.container.join('、')}`)
    const inside = compare(withinA.components, withinB.components)
    if (inside.removed.length || inside.added.length) lines.push(`包含检查的部件 ${withinA.components.length} -> ${withinB.components.length} 个：${change(inside)}`)
  }
  return lines
}

// ---------------------------------------------------------------- 修复方案与预览自评

// 修复时可以自行调整的参数：不是用户给定的工程尺寸。其余任何改动都要先问用户
// 装配方式 mode 不在其中：它决定最终实体数，校验的期望要跟着变，改它要问用户
export const TUNABLE_ARGUMENTS = new Set(['sections', 'overlap_into_hub', 'thickness_ratio', 'root_chord', 'tip_chord'])
// cad_modify_component 里可以自行调整的组件属性（叶片的内部参数）
export const TUNABLE_PROPERTIES = new Set(['Sections', 'OverlapIntoHub', 'ThicknessRatio', 'RootChord', 'TipChord'])
export const MAX_REPAIR_ACTIONS = 5
// 修复动作里 cad_move_component 自行挪动的最大距离（mm）。再大就是在重新布局，要问用户
export const MAX_AUTO_MOVE_MM = 2000

const sameValue = (a, b) => JSON.stringify(a) === JSON.stringify(b)

// retry_step 相对原参数改了哪些键，不在白名单里的要用户确认
function guardedChanges(original, next, tunable) {
  const reasons = []
  for (const key of new Set([...Object.keys(original), ...Object.keys(next)])) {
    if (sameValue(original[key], next[key])) continue
    if (key === 'overwrite' && next[key] === true) reasons.push('要覆盖已有文件，需要用户确认')
    else if (key === 'mode') {
      const [from, to] = [original.mode ?? 'fuse', next.mode ?? 'fuse'] // 缺省就是 fuse，写不写 fuse 不算改动
      if (from !== to) reasons.push(`要把装配方式从 ${from} 改成 ${to}：最终实体数会变，校验的期望实体数要一起调整，需要用户确认`)
    } else if (!tunable.has(key)) reasons.push(`改动了 ${key}（${JSON.stringify(original[key])} -> ${JSON.stringify(next[key])}），这不是可以自行调整的内部参数`)
  }
  return reasons
}

/**
 * 校验修复方案。failedStep 是失败的计划步骤（含当前生效的 arguments），document 是模型所在的文档名。
 * 除 Schema 之外：动作必须通过工具契约校验；放宽校验期望、改用户给定的尺寸、覆盖文件这类改动不能自动执行，
 * 它们由代码判定并强制 needs_user，不依赖模型自己声明。
 * 返回 { errors, repair }，repair.reasons 是需要用户确认的原因。
 */
export function checkRepair(raw, { failedStep, document }) {
  const errors = validate(REPAIR_SCHEMA, raw)
  if (errors.length) return { errors, repair: undefined }
  const repair = structuredClone(raw)
  const retry = repair.retry_step
  if (repair.actions.length > MAX_REPAIR_ACTIONS) errors.push(`actions 最多 ${MAX_REPAIR_ACTIONS} 项`)
  const hasAction = repair.actions.length > 0 || retry !== undefined
  if (repair.can_auto_repair && !hasAction) errors.push('can_auto_repair 为 true 时必须给出 actions 或 retry_step')
  if (!repair.can_auto_repair && hasAction) errors.push('can_auto_repair 为 false 时不能给出 actions 和 retry_step，原因写在 diagnosis 里')

  const reasons = []
  if (retry) {
    if (retry.step_id !== failedStep.step_id) errors.push(`retry_step.step_id 必须是失败的步骤 ${failedStep.step_id}，实际是 ${retry.step_id}`)
    const contract = CAD_TOOLS[failedStep.tool]
    errors.push(...validate(contract.arguments, retry.arguments, 'retry_step.arguments'))
    if (retry.arguments.document !== undefined && retry.arguments.document !== document) errors.push(`retry_step.arguments.document 必须是 ${document}`)
    if (!errors.length) {
      if (sameValue(retry.arguments, failedStep.arguments)) errors.push('retry_step 的参数与失败时完全相同，等于没有修复')
      else reasons.push(...guardedChanges(failedStep.arguments, retry.arguments, TUNABLE_ARGUMENTS))
    }
  }
  repair.actions.forEach((action, i) => {
    const path = `actions[${i}].arguments`
    errors.push(...validate(CAD_TOOLS[action.tool].arguments, action.arguments, path))
    if (action.arguments.document !== document) errors.push(`${path}.document 必须是 ${document}`)
    if (action.tool === 'cad_move_component') {
      // 挪位置不改用户给定的尺寸，可以自行做；但位移很大的改动会明显改变布局，超过整体尺寸的一半就让用户确认
      const o = action.arguments.offset ?? {}
      const distance = Math.hypot(o.x ?? 0, o.y ?? 0, o.z ?? 0)
      if (distance > MAX_AUTO_MOVE_MM) reasons.push(`要把组件挪动 ${Math.round(distance)} mm，位移太大，需要用户确认`)
      if (Math.abs(o.x ?? 0) > 0 || Math.abs(o.y ?? 0) > 0) reasons.push('要把组件挪离轴线（X 或 Y 方向），破坏同轴，需要用户确认')
      return
    }
    if (action.arguments.component_name === 'Params') reasons.push('要改全局参数（Params），其中可能有用户给定的尺寸')
    for (const key of Object.keys(action.arguments.parameters ?? {})) {
      if (action.arguments.component_name !== 'Params' && !TUNABLE_PROPERTIES.has(key)) reasons.push(`要改组件 ${action.arguments.component_name} 的 ${key}，这不是可以自行调整的内部参数`)
    }
  })
  if (errors.length) return { errors, repair: undefined }

  const needsUser = repair.needs_user === true || reasons.length > 0
  repair.needs_user = needsUser
  repair.reasons = [...new Set(reasons)]
  if (needsUser && !repair.user_question) repair.user_question = `修复需要你确认：${repair.reasons.join('；') || repair.diagnosis}。是否同意？`
  return { errors, repair }
}

/** 校验预览自评：Schema，并检查结论与问题清单是否自洽 */
export function checkReview(raw) {
  const errors = validate(REVIEW_SCHEMA, raw)
  if (errors.length) return { errors, review: undefined }
  const major = raw.issues.filter((i) => i.severity === 'major')
  if (raw.matches && major.length) errors.push('matches 为 true，但 issues 里有 major 问题，两者矛盾')
  if (!raw.matches && raw.issues.length === 0) errors.push('matches 为 false 时必须在 issues 里写明问题')
  return { errors, review: errors.length ? undefined : structuredClone(raw) }
}
