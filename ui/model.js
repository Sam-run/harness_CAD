// 尺寸确认页的数据模型：每个尺寸一行，状态由输入推导。纯函数，不碰 DOM。
// 浏览器用 <script> 载入（挂到 globalThis.CadModel），Node 测试用 import 载入。
//
// 校验规则（rangeError、sanityErrors）复制自 lib/contracts.js。页面要在用户输入时实时提示，
// 结论必须和提交时 cad_confirm_dimensions 的校验一致，tests/js/ui.test.js 逐条核对。改规则时两处一起改。
//
// 行的状态：
//   confirmed  已经是用户确认的值，且没改动
//   needs      有候选值（模型估算或提案），等用户采用或修改
//   missing    没有候选值，必须由用户填写
//   adopted    用户采用或填写了有效值，等待提交
//   invalid    用户填的值没通过校验
// 是否"采用"只由输入框内容决定：row.draft 为 null 表示没动过，有内容且有效就是采用。

;(function (root) {
  'use strict'

  const ASSEMBLY_ID = 'assembly'
  const keyOf = (componentId, name) => `${componentId}.${name}`

  // ---------------------------------------------------------------- 校验（对应 lib/contracts.js）

  function rangeError(dim) {
    const label = keyOf(dim.component_id, dim.name)
    if (dim.source === 'unknown') return undefined
    if (dim.unit === 'mm' && !(dim.value > 0 && dim.value <= 100000)) return `${label} = ${dim.value} mm 不合理，应大于 0 且不超过 100000`
    if (dim.unit === 'deg' && !(Math.abs(dim.value) <= 360)) return `${label} = ${dim.value}° 超出 ±360°`
    if (dim.unit === 'count' && !(Number.isInteger(dim.value) && dim.value >= 1 && dim.value <= 1000)) return `${label} = ${dim.value} 不是 1 到 1000 的整数`
    return undefined
  }

  /** 机型相关的合理性检查。返回 [{ message, keys }]，keys 是涉及的尺寸，用来把提示挂到对应的行上 */
  function sanityErrors(scene) {
    const errors = []
    if (scene.machine_type !== 'axial_fan_rotor') return errors
    const find = (componentId, name) => scene.dimensions.find((d) => d.component_id === componentId && d.name === name)
    const fan = find(ASSEMBLY_ID, 'fan_diameter')
    const hub = find('Hub', 'diameter')
    if (fan && hub && fan.source !== 'unknown' && hub.source !== 'unknown' && !(hub.value < fan.value)) {
      errors.push({ message: `轮毂直径 ${hub.value} mm 必须小于风扇直径 ${fan.value} mm`, keys: [keyOf(fan.component_id, fan.name), keyOf(hub.component_id, hub.name)] })
    }
    const twist = find('Blade', 'twist_angle')
    if (twist && twist.source !== 'unknown' && Math.abs(twist.value) > 90) {
      errors.push({ message: `叶片扭转角 ${twist.value}° 超出 ±90°`, keys: [keyOf(twist.component_id, twist.name)] })
    }
    return errors
  }

  /** 模拟 applyConfirmations：把确认值写进 scene 副本后校验。返回 [{ message, keys }] */
  function checkConfirmations(scene, confirmations) {
    const next = structuredClone(scene)
    const errors = []
    for (const c of confirmations) {
      const key = keyOf(c.component_id, c.name)
      const existing = next.dimensions.find((d) => d.component_id === c.component_id && d.name === c.name)
      if (!existing) {
        errors.push({ message: `确认项 ${key} 不在尺寸清单里。需要新增尺寸时请先重新分析，或在需求里写明`, keys: [key] })
        continue
      }
      existing.value = c.value
      existing.source = 'user_input'
      existing.confidence = 1
      const problem = rangeError(existing)
      if (problem) errors.push({ message: problem, keys: [key] })
    }
    errors.push(...sanityErrors(next))
    return errors
  }

  // ---------------------------------------------------------------- 行

  const NUMBER = /^-?\d+(\.\d+)?$/

  function parseText(text) {
    const t = String(text).trim()
    if (!t) return { empty: true }
    if (!NUMBER.test(t)) return { error: '请输入数字' }
    return { value: Number(t) }
  }

  /** 任务里有没有可以回放的确认记录：确认过的尺寸现在是 user_input */
  function canReplay(job) {
    const confirmed = new Set((job.confirmations ?? []).map((c) => keyOf(c.component_id, c.name)))
    return (job.scene?.dimensions ?? []).some((d) => d.source === 'user_input' && confirmed.has(keyOf(d.component_id, d.name)))
  }

  /**
   * 把 Scene 的尺寸变成行。
   * replay 为 true 时还原"确认前"：被 confirmations 确认过的尺寸，原始来源和置信度已经被覆盖、没有留存，
   * 所以记为 proposed（模型提案），候选值取最后一次确认的值，置信度未知。
   */
  function buildRows(job, { replay = false } = {}) {
    const latest = new Map()
    for (const c of job.confirmations ?? []) latest.set(keyOf(c.component_id, c.name), c.value)
    return job.scene.dimensions.map((d) => {
      const key = keyOf(d.component_id, d.name)
      const row = { key, component_id: d.component_id, name: d.name, unit: d.unit, draft: null }
      // source 是行在 Scene 里的来源，校验时按它还原。proposed 的候选值当作估算处理
      if (replay && d.source === 'user_input' && latest.has(key)) return { ...row, kind: 'proposed', source: 'estimated', candidate: latest.get(key), confidence: null }
      // 用户输入和图中标注都不需要再确认（NEEDS_CONFIRMATION 只有 estimated、unknown）
      if (d.source === 'user_input' || d.source === 'image_label') return { ...row, kind: 'confirmed', source: d.source, candidate: d.value, confidence: d.confidence }
      if (d.source === 'estimated') return { ...row, kind: 'estimated', source: 'estimated', candidate: d.value, confidence: d.confidence }
      // unknown 的数值不参与建模，也没有候选值
      return { ...row, kind: 'unknown', source: 'unknown', candidate: null, confidence: null }
    })
  }

  function setDraft(row, text) {
    row.draft = text
  }

  /** 采用候选值：把它写进输入框。没有候选值的行不处理 */
  function adopt(row) {
    if (row.candidate === null) return false
    row.draft = String(row.candidate)
    return true
  }

  function reset(row) {
    row.draft = null
  }

  /**
   * 计算每行的状态和提示，并汇总。
   * meta 需要 machine_type。返回 { items, summary, errors, payload }。
   * items[i] = { row, status, parsed, errors: [string] }。payload 是 cad_confirm_dimensions 的 confirmations 参数。
   */
  function evaluate(rows, meta) {
    const items = rows.map((row) => {
      const text = row.draft === null ? null : row.draft.trim()
      let parsed = null
      let error = null
      if (text) {
        const p = parseText(text)
        if (p.error) error = p.error
        else {
          parsed = p.value
          error = rangeError({ component_id: row.component_id, name: row.name, unit: row.unit, value: parsed, source: 'user_input' }) ?? null
        }
      }
      let status
      if (text === null) status = row.kind === 'confirmed' ? 'confirmed' : row.candidate !== null ? 'needs' : 'missing'
      else if (text === '') status = row.candidate !== null ? 'needs' : 'missing'
      else if (error) status = 'invalid'
      else if (row.kind === 'confirmed' && parsed === row.candidate) status = 'confirmed'
      else status = 'adopted'
      return { row, status, parsed, errors: error ? [error] : [] }
    })

    // 跨尺寸的规则：按提交时的校验方式，把已采用的值写进 Scene 副本再查
    const base = {
      machine_type: meta.machine_type,
      dimensions: rows.map((r) => ({
        component_id: r.component_id,
        name: r.name,
        unit: r.unit,
        value: r.candidate ?? 0,
        source: r.source,
        confidence: r.confidence ?? 0,
      })),
    }
    const adopted = items.filter((i) => i.status === 'adopted')
    const crossErrors = checkConfirmations(
      base,
      adopted.map((i) => ({ component_id: i.row.component_id, name: i.row.name, value: i.parsed })),
    )
    const byKey = new Map(items.map((i) => [i.row.key, i]))
    for (const e of crossErrors) {
      for (const key of e.keys) {
        const item = byKey.get(key)
        if (!item) continue
        if (!item.errors.includes(e.message)) item.errors.push(e.message)
        if (item.status === 'adopted') item.status = 'invalid'
      }
    }

    const summary = { total: items.length, confirmed: 0, adopted: 0, needs: 0, missing: 0, invalid: 0 }
    for (const i of items) summary[i.status] += 1
    const errors = [...new Set(items.flatMap((i) => i.errors))]
    const payload = items.filter((i) => i.status === 'adopted').map((i) => ({ component_id: i.row.component_id, name: i.row.name, value: i.parsed }))
    return { items, summary, errors, payload }
  }

  /** 还没确认的数量：规划（cad_create_plan）要求它为 0 */
  const unresolved = (summary) => summary.needs + summary.missing + summary.invalid

  /**
   * 批量采用候选值。items 是 evaluate 的结果，only 过滤哪些行参与。
   * 候选值本身没通过范围校验的不采用，计入 skipped。
   */
  function adoptMany(items, only = () => true) {
    let adopted = 0
    let skipped = 0
    for (const i of items) {
      if (i.status !== 'needs' || i.row.candidate === null || !only(i.row)) continue
      const bad = rangeError({ component_id: i.row.component_id, name: i.row.name, unit: i.row.unit, value: i.row.candidate, source: 'user_input' })
      if (bad) skipped += 1
      else if (adopt(i.row)) adopted += 1
    }
    return { adopted, skipped }
  }

  /** 撤销所有"已采用"（不动已确认的行）。返回撤销的行数 */
  function undoAll(items) {
    let n = 0
    for (const i of items) {
      if (i.status === 'adopted' || i.status === 'invalid') {
        reset(i.row)
        n += 1
      }
    }
    return n
  }

  /** 模拟提交成功：已采用的行变成已确认，与 applyConfirmations 的写法一致（置信度 1）。返回提交的行数 */
  function commit(items) {
    let n = 0
    for (const i of items) {
      if (i.status !== 'adopted') continue
      i.row.kind = 'confirmed'
      i.row.source = 'user_input'
      i.row.candidate = i.parsed
      i.row.confidence = 1
      i.row.draft = null
      n += 1
    }
    return n
  }

  // 常见尺寸名的中文释义，没有收录的只显示原名
  const GLOSS = {
    diameter: '直径',
    outer_diameter: '外径',
    base_diameter: '底径',
    inlet_diameter: '入口直径',
    outlet_diameter: '出口直径',
    hole_diameter: '孔径',
    fan_diameter: '风扇直径',
    max_casing_diameter: '机匣最大外径',
    overall_length: '总长',
    length: '长度',
    thickness: '厚度',
    wall_thickness: '壁厚',
    height: '高度',
    count: '数量',
    root_chord: '根部弦长',
    tip_chord: '梢部弦长',
    twist_angle: '扭转角',
  }
  const gloss = (name) => GLOSS[name] ?? ''

  /**
   * 判断 assumptions、unknowns 里的一条文字是否提到某个组件，用来在点选组件时高亮相关条目。
   * 按 id、完整名称、名称里的 2 字片段匹配；出现在 3 个以上组件名里的片段（如"叶片"）没有区分度，不用。
   * 只是提示，不代表严格对应。返回 (text, componentId) => boolean。
   */
  function mentionMatcher(scene) {
    const grams = (name) => {
      const found = new Set()
      for (let i = 0; i + 2 <= name.length; i += 1) {
        const g = name.slice(i, i + 2)
        if (/^[一-龥]{2}$/.test(g)) found.add(g)
      }
      return found
    }
    const df = new Map()
    for (const c of scene.components) for (const g of grams(c.name)) df.set(g, (df.get(g) ?? 0) + 1)
    const byId = new Map(scene.components.map((c) => [c.id, { id: c.id.toLowerCase(), name: c.name, grams: [...grams(c.name)].filter((g) => df.get(g) <= 2) }]))
    return (text, componentId) => {
      const c = byId.get(componentId)
      if (!c) return false
      return text.toLowerCase().includes(c.id) || text.includes(c.name) || c.grams.some((g) => text.includes(g))
    }
  }

  root.CadModel = { ASSEMBLY_ID, keyOf, rangeError, sanityErrors, checkConfirmations, parseText, canReplay, buildRows, setDraft, adopt, reset, evaluate, unresolved, adoptMany, undoAll, commit, gloss, mentionMatcher }
})(globalThis)
