// 尺寸确认页（ui/）的逻辑测试：数据模型和关系图布局都是纯函数，不需要浏览器。
// 重点是页面的结论和提交时 lib/contracts.js 的校验一致，否则页面上显示"可以提交"，提交后却被拒绝。
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { existsSync, readFileSync } from 'node:fs'
import { applyConfirmations, pendingConfirmations, checkScene } from '../../lib/contracts.js'
import '../../ui/model.js'
import '../../ui/layout.js'

const M = globalThis.CadModel
const L = globalThis.CadLayout

const dim = (component_id, name, value, unit, source, confidence) => ({ component_id, name, value, unit, source, confidence })

function fanScene() {
  return {
    machine_type: 'axial_fan_rotor',
    components: [
      { id: 'Hub', name: '轮毂', geometry_type: 'cylinder' },
      { id: 'Blade', name: '叶片', geometry_type: 'blade', count: 24 },
    ],
    dimensions: [
      dim('assembly', 'fan_diameter', 1800, 'mm', 'user_input', 1),
      dim('Hub', 'diameter', 500, 'mm', 'estimated', 0.6),
      dim('Hub', 'height', 0, 'mm', 'unknown', 0),
      dim('Blade', 'count', 24, 'count', 'estimated', 0.9),
      dim('Blade', 'twist_angle', 0, 'deg', 'unknown', 0),
    ],
    relations: [],
    assumptions: [],
    unknowns: [],
  }
}
const job = (scene, confirmations = []) => ({ job_id: 'job-000000000000', scene, confirmations })
const rowsOf = (scene, opts) => M.buildRows(job(scene), opts)
const evalRows = (rows, scene) => M.evaluate(rows, { machine_type: scene.machine_type })
const find = (ev, key) => ev.items.find((i) => i.row.key === key)

// ---------------------------------------------------------------- 与 contracts.js 一致

test('页面的校验结论与 applyConfirmations 一致（单项范围）', () => {
  const unitCases = [
    ['mm', [-1, 0, 0.5, 100000, 100001, 1e9]],
    ['deg', [-361, -360, 0, 90, 360, 361]],
    ['count', [0, 1, 1.5, 24, 1000, 1001]],
  ]
  for (const [unit, values] of unitCases) {
    for (const value of values) {
      const scene = { machine_type: 'other', components: [{ id: 'X', name: 'x', geometry_type: 'other' }], dimensions: [dim('X', 'v', 1, unit, 'estimated', 0.5)], relations: [], assumptions: [], unknowns: [] }
      const real = applyConfirmations(scene, [{ component_id: 'X', name: 'v', value }]).errors
      const rows = rowsOf(scene)
      M.setDraft(rows[0], String(value))
      const ev = evalRows(rows, scene)
      assert.equal(ev.items[0].status === 'invalid', real.length > 0, `${unit} ${value}：页面 ${ev.items[0].status}，contracts 报错 ${JSON.stringify(real)}`)
      if (real.length) assert.deepEqual(ev.errors, real)
    }
  }
})

test('页面的校验结论与 applyConfirmations 一致（轮毂必须小于风扇直径、扭转角范围）', () => {
  const cases = [
    [{ 'Hub.diameter': 500 }, true],
    [{ 'Hub.diameter': 1800 }, false],
    [{ 'Hub.diameter': 2000 }, false],
    [{ 'Blade.twist_angle': 25 }, true],
    [{ 'Blade.twist_angle': 120 }, false],
    [{ 'Blade.twist_angle': -91 }, false],
  ]
  for (const [drafts, ok] of cases) {
    const scene = fanScene()
    const rows = rowsOf(scene)
    for (const [key, v] of Object.entries(drafts)) M.setDraft(rows.find((r) => r.key === key), String(v))
    const ev = evalRows(rows, scene)
    const confirmations = Object.entries(drafts).map(([key, value]) => ({ component_id: key.split('.')[0], name: key.split('.')[1], value }))
    const real = applyConfirmations(scene, confirmations).errors
    assert.equal(real.length === 0, ok, `用例本身：${JSON.stringify(drafts)}`)
    assert.equal(ev.summary.invalid === 0, ok, JSON.stringify(drafts))
    if (!ok) assert.deepEqual(ev.errors.sort(), [...real].sort())
  }
})

test('跨尺寸错误挂到涉及的两行上，改正任意一行后恢复', () => {
  const scene = fanScene()
  const rows = rowsOf(scene)
  M.setDraft(rows.find((r) => r.key === 'Hub.diameter'), '2000')
  let ev = evalRows(rows, scene)
  assert.equal(find(ev, 'Hub.diameter').status, 'invalid')
  assert.ok(find(ev, 'Hub.diameter').errors.some((e) => e.includes('必须小于')))
  // 风扇直径已经是确认过的值，错误也要提示在它那一行，但它自己没动，状态不变
  assert.ok(find(ev, 'assembly.fan_diameter').errors.some((e) => e.includes('必须小于')))
  assert.equal(find(ev, 'assembly.fan_diameter').status, 'confirmed')
  M.setDraft(rows.find((r) => r.key === 'Hub.diameter'), '600')
  ev = evalRows(rows, scene)
  assert.equal(find(ev, 'Hub.diameter').status, 'adopted')
  assert.deepEqual(ev.errors, [])
})

test('其他机型不套用风扇的合理性检查', () => {
  const scene = { ...fanScene(), machine_type: 'turbojet_engine' }
  const rows = rowsOf(scene)
  M.setDraft(rows.find((r) => r.key === 'Hub.diameter'), '2000')
  assert.deepEqual(evalRows(rows, scene).errors, [])
  assert.equal(applyConfirmations(scene, [{ component_id: 'Hub', name: 'diameter', value: 2000 }]).errors.length, 0)
})

// ---------------------------------------------------------------- 行的状态

test('行的来源决定初始状态：已有用户值已确认，估算待确认，未知需填写', () => {
  const ev = evalRows(rowsOf(fanScene()), fanScene())
  assert.equal(find(ev, 'assembly.fan_diameter').status, 'confirmed')
  assert.equal(find(ev, 'Hub.diameter').status, 'needs')
  assert.equal(find(ev, 'Hub.height').status, 'missing')
  assert.equal(find(ev, 'Hub.height').row.candidate, null, 'unknown 的数值不参与建模，不能当候选值')
  assert.deepEqual(ev.summary, { total: 5, confirmed: 1, adopted: 0, needs: 2, missing: 2, invalid: 0 })
})

test('image_label 来源不需要再确认，与 pendingConfirmations 的口径一致', () => {
  const scene = fanScene()
  scene.dimensions.push(dim('Hub', 'thickness', 20, 'mm', 'image_label', 0.9))
  const ev = evalRows(rowsOf(scene), scene)
  assert.equal(find(ev, 'Hub.thickness').status, 'confirmed')
  assert.equal(M.unresolved(ev.summary), pendingConfirmations(scene).length)
})

test('采用、撤销、输入非法值', () => {
  const scene = fanScene()
  const rows = rowsOf(scene)
  const hub = rows.find((r) => r.key === 'Hub.diameter')
  assert.equal(M.adopt(hub), true)
  assert.equal(hub.draft, '500')
  assert.equal(find(evalRows(rows, scene), 'Hub.diameter').status, 'adopted')
  M.reset(hub)
  assert.equal(find(evalRows(rows, scene), 'Hub.diameter').status, 'needs')
  assert.equal(M.adopt(rows.find((r) => r.key === 'Hub.height')), false, '没有候选值的行不能直接采用')
  for (const text of ['abc', '1e3', '12mm', '--3']) {
    M.setDraft(hub, text)
    assert.equal(find(evalRows(rows, scene), 'Hub.diameter').status, 'invalid', text)
  }
  M.setDraft(hub, '  ')
  assert.equal(find(evalRows(rows, scene), 'Hub.diameter').status, 'needs', '清空输入框回到待确认')
})

test('把已确认的值改成另一个数是"已采用"，改回原值仍是已确认', () => {
  const scene = fanScene()
  const rows = rowsOf(scene)
  const fan = rows.find((r) => r.key === 'assembly.fan_diameter')
  M.setDraft(fan, '2000')
  assert.equal(find(evalRows(rows, scene), 'assembly.fan_diameter').status, 'adopted')
  M.setDraft(fan, '1800')
  assert.equal(find(evalRows(rows, scene), 'assembly.fan_diameter').status, 'confirmed')
})

test('批量采用：跳过没有候选值的行，候选值本身不合法的不采用', () => {
  const scene = fanScene()
  scene.dimensions.push(dim('Hub', 'thickness', 0, 'mm', 'estimated', 0.9))
  const rows = rowsOf(scene)
  const ev = evalRows(rows, scene)
  const r = M.adoptMany(ev.items)
  assert.deepEqual(r, { adopted: 2, skipped: 1 })
  const after = evalRows(rows, scene)
  assert.equal(after.summary.missing, 2)
  assert.equal(find(after, 'Hub.thickness').status, 'needs')
  // 只采用高置信度
  const rows2 = rowsOf(fanScene())
  M.adoptMany(evalRows(rows2, fanScene()).items, (row) => row.confidence >= 0.8)
  const ev2 = evalRows(rows2, fanScene())
  assert.equal(find(ev2, 'Blade.count').status, 'adopted')
  assert.equal(find(ev2, 'Hub.diameter').status, 'needs')
})

test('撤销只动采用和有误的行，不动已确认的行', () => {
  const scene = fanScene()
  const rows = rowsOf(scene)
  M.adoptMany(evalRows(rows, scene).items)
  M.setDraft(rows.find((r) => r.key === 'Blade.twist_angle'), '999')
  const ev = evalRows(rows, scene)
  assert.ok(ev.summary.adopted >= 1 && ev.summary.invalid === 1)
  M.undoAll(ev.items)
  const after = evalRows(rows, scene)
  assert.equal(after.summary.confirmed, 1)
  assert.equal(after.summary.adopted + after.summary.invalid, 0)
})

// ---------------------------------------------------------------- 提交

test('提交参数交给 applyConfirmations 后不再有待确认项（页面说"全部就绪"就真的就绪）', () => {
  const scene = fanScene()
  const rows = rowsOf(scene)
  M.adoptMany(evalRows(rows, scene).items)
  M.setDraft(rows.find((r) => r.key === 'Hub.height'), '120')
  M.setDraft(rows.find((r) => r.key === 'Blade.twist_angle'), '25')
  const ev = evalRows(rows, scene)
  assert.equal(M.unresolved(ev.summary), 0)
  const { errors, scene: next } = applyConfirmations(scene, ev.payload)
  assert.deepEqual(errors, [])
  assert.deepEqual(pendingConfirmations(next), [])
  assert.ok(ev.payload.every((p) => typeof p.value === 'number' && Object.keys(p).sort().join() === 'component_id,name,value'))
})

test('页面说还有未确认项时，对应的 Scene 确实还有待确认项', () => {
  const scene = fanScene()
  const rows = rowsOf(scene)
  M.adopt(rows.find((r) => r.key === 'Hub.diameter'))
  const ev = evalRows(rows, scene)
  const { scene: next } = applyConfirmations(scene, ev.payload)
  assert.equal(M.unresolved(ev.summary), pendingConfirmations(next).length)
})

test('模拟提交：采用的行变成已确认，置信度 1，与 applyConfirmations 的写法一致', () => {
  const scene = fanScene()
  const rows = rowsOf(scene)
  M.adoptMany(evalRows(rows, scene).items)
  const ev = evalRows(rows, scene)
  const n = M.commit(ev.items)
  assert.equal(n, 2)
  const after = evalRows(rows, scene)
  assert.equal(find(after, 'Hub.diameter').status, 'confirmed')
  assert.equal(rows.find((r) => r.key === 'Hub.diameter').confidence, 1)
  assert.equal(rows.find((r) => r.key === 'Hub.diameter').source, 'user_input')
})

test('提交后再改一个值，跨尺寸校验按已提交的值（user_input）计算', () => {
  const scene = fanScene()
  const rows = rowsOf(scene)
  M.adopt(rows.find((r) => r.key === 'Hub.diameter'))
  M.commit(evalRows(rows, scene).items)
  M.setDraft(rows.find((r) => r.key === 'assembly.fan_diameter'), '400')
  const ev = evalRows(rows, scene)
  assert.equal(find(ev, 'assembly.fan_diameter').status, 'invalid')
  assert.ok(ev.errors.some((e) => e.includes('必须小于')))
})

// ---------------------------------------------------------------- 回放

test('回放确认前：被确认过的尺寸还原成提案，取最后一次确认的值，置信度未知', () => {
  const scene = fanScene()
  scene.dimensions = scene.dimensions.map((d) => (d.name === 'diameter' ? dim('Hub', 'diameter', 520, 'mm', 'user_input', 1) : d))
  const j = job(scene, [{ component_id: 'Hub', name: 'diameter', value: 480 }, { component_id: 'Hub', name: 'diameter', value: 520 }])
  assert.equal(M.canReplay(j), true)
  const rows = M.buildRows(j, { replay: true })
  const hub = rows.find((r) => r.key === 'Hub.diameter')
  assert.equal(hub.kind, 'proposed')
  assert.equal(hub.candidate, 520)
  assert.equal(hub.confidence, null)
  // 用户原话里的数值不在确认记录里，保持已确认
  assert.equal(rows.find((r) => r.key === 'assembly.fan_diameter').kind, 'confirmed')
  assert.equal(M.buildRows(j, { replay: false }).find((r) => r.key === 'Hub.diameter').kind, 'confirmed')
})

test('没有确认记录的任务不能回放', () => {
  assert.equal(M.canReplay(job(fanScene())), false)
})

// ---------------------------------------------------------------- 关系图布局

function engineScene() {
  const ids = ['Nacelle', 'Spinner', 'FanDisk', 'FanBlade', 'CompressorDrum', 'CompressorBlade', 'Combustor', 'Shaft', 'TurbineDisk', 'TurbineBlade', 'ExhaustNozzle', 'TailCone']
  const rel = (type, from, to) => ({ type, from, to })
  return {
    machine_type: 'turbojet_engine',
    components: ids.map((id) => ({ id, name: id, geometry_type: 'other' })),
    dimensions: [],
    relations: [
      ...['FanDisk', 'CompressorDrum', 'Combustor', 'TurbineDisk', 'Spinner', 'TailCone'].map((t) => rel('coaxial', 'Shaft', t)),
      rel('pattern_of', 'FanBlade', 'FanDisk'), rel('pattern_of', 'CompressorBlade', 'CompressorDrum'), rel('pattern_of', 'TurbineBlade', 'TurbineDisk'),
      rel('contains', 'Nacelle', 'Shaft'), rel('contains', 'Nacelle', 'Combustor'),
      rel('connected', 'Spinner', 'FanDisk'), rel('connected', 'FanDisk', 'CompressorDrum'), rel('connected', 'CompressorDrum', 'Combustor'),
      rel('adjacent', 'Combustor', 'TurbineDisk'), rel('adjacent', 'TurbineDisk', 'ExhaustNozzle'), rel('connected', 'ExhaustNozzle', 'TailCone'),
      rel('rotates_about', 'FanDisk', 'Shaft'), rel('rotates_about', 'CompressorDrum', 'Shaft'), rel('rotates_about', 'TurbineDisk', 'Shaft'),
    ],
    assumptions: [],
    unknowns: [],
  }
}

function assertGraphSound(scene, g) {
  const ids = scene.components.map((c) => c.id)
  assert.deepEqual(g.nodes.map((n) => n.id).sort(), [...ids, ...[]].filter((id) => id !== g.pill?.id && id !== g.label?.id).sort(), '每个组件恰好出现一次，轴和容器单独画')
  const rects = [...g.nodes, ...(g.pill ? [g.pill] : []), ...(g.chip ? [g.chip] : [])]
  for (let i = 0; i < rects.length; i += 1) {
    const a = rects[i]
    assert.ok(a.x >= 0 && a.y >= 0 && a.x + a.w <= g.width && a.y + a.h <= g.height, `${a.id} 在画布内`)
    for (let j = i + 1; j < rects.length; j += 1) {
      const b = rects[j]
      const overlap = a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h
      assert.equal(overlap, false, `${a.id} 与 ${b.id} 重叠`)
    }
  }
  if (g.label) assert.ok(g.nodes.every((n) => n.y >= g.label.y + g.label.h), '节点不压住容器标签')
  const known = new Set(ids)
  for (const e of g.edges) assert.ok(known.has(e.from) && known.has(e.to), `${e.from}->${e.to} 引用了存在的组件`)
}

test('发动机关系图：12 个组件各出现一次，不重叠，连线只引用存在的组件', () => {
  const scene = engineScene()
  const g = L.layoutGraph(scene, { hasAssembly: true })
  assertGraphSound(scene, g)
  assert.equal(g.pill.id, 'Shaft', '主轴被识别为轴')
  assert.equal(g.label.id, 'Nacelle', '机匣被识别为容器')
  assert.ok(g.chip)
  assert.deepEqual(g.columns.map((c) => c.length), [1, 1, 1, 1, 1, 1, 1], '主链按气流方向排成 7 列')
  assert.deepEqual(g.columns.flat(), ['Spinner', 'FanDisk', 'CompressorDrum', 'Combustor', 'TurbineDisk', 'ExhaustNozzle', 'TailCone'])
  const kids = g.nodes.filter((n) => n.role === 'child').map((n) => n.id).sort()
  assert.deepEqual(kids, ['CompressorBlade', 'FanBlade', 'TurbineBlade'])
  const x = (id) => g.nodes.find((n) => n.id === id).x
  assert.ok(Math.abs(x('FanBlade') - x('FanDisk')) < L.constants.nodeW, '叶片排在各自轮盘下方')
  assert.deepEqual(g.rotating, { FanDisk: 'Shaft', CompressorDrum: 'Shaft', TurbineDisk: 'Shaft' })
  assert.equal(g.dots.length, 6)
})

test('关系图：没有关系或有环时也能布局', () => {
  const none = { components: [{ id: 'A', name: 'a' }, { id: 'B', name: 'b' }], relations: [] }
  assertGraphSound(none, L.layoutGraph(none))
  const loop = { components: ['A', 'B', 'C'].map((id) => ({ id, name: id })), relations: [{ type: 'connected', from: 'A', to: 'B' }, { type: 'connected', from: 'B', to: 'C' }, { type: 'connected', from: 'C', to: 'A' }] }
  const g = L.layoutGraph(loop)
  assertGraphSound(loop, g)
  assert.equal(g.nodes.length, 3)
})

test('关系图：关系里引用不存在的组件时忽略，不崩溃', () => {
  const scene = { components: [{ id: 'A', name: 'a' }, { id: 'B', name: 'b' }], relations: [{ type: 'connected', from: 'A', to: 'Ghost' }, { type: 'connected', from: 'A', to: 'B' }, { type: 'connected', from: 'A', to: 'A' }] }
  const g = L.layoutGraph(scene)
  assertGraphSound(scene, g)
  assert.equal(g.edges.length, 1)
})

test('分层：最长路径，有环时去掉回边', () => {
  const layer = L.layering(['A', 'B', 'C', 'D'], [{ from: 'A', to: 'B' }, { from: 'B', to: 'C' }, { from: 'A', to: 'C' }, { from: 'C', to: 'A' }])
  assert.equal(layer.get('A'), 0)
  assert.equal(layer.get('B'), 1)
  assert.equal(layer.get('C'), 2)
  assert.equal(layer.get('D'), 0)
})

// ---------------------------------------------------------------- 真实任务（data/ 不进 git，没有就跳过）

const REAL = new URL('../../data/jobs/job-91f9402d8bd7/job.json', import.meta.url)
test('真实任务 job-91f9402d8bd7：34 项尺寸，回放后全部是待确认，采用全部后可提交并通过 contracts 校验', { skip: !existsSync(REAL) }, () => {
  const real = JSON.parse(readFileSync(REAL, 'utf8'))
  assert.equal(M.canReplay(real), true)

  const now = M.buildRows(real)
  assert.equal(evalRows(now, real.scene).summary.confirmed, 34, '现在的记录里全部已确认')

  const rows = M.buildRows(real, { replay: true })
  const ev = evalRows(rows, real.scene)
  assert.equal(ev.summary.total, 34)
  assert.equal(ev.summary.needs, 34, '确认前的来源没有保存，34 项都还原为提案')
  assert.equal(M.adoptMany(ev.items).adopted, 34)
  const all = evalRows(rows, real.scene)
  assert.equal(M.unresolved(all.summary), 0)
  assert.deepEqual(all.errors, [])
  // 候选值取自确认记录，提交参数与现有 Scene 的尺寸完全一致
  const current = Object.fromEntries(real.scene.dimensions.map((d) => [`${d.component_id}.${d.name}`, d.value]))
  assert.deepEqual(Object.fromEntries(all.payload.map((p) => [`${p.component_id}.${p.name}`, p.value])), current)

  const g = L.layoutGraph(real.scene, { hasAssembly: true })
  assertGraphSound(real.scene, g)
  assert.equal(checkScene(real.scene, real.request, real.confirmations.map((c) => c.value)).errors.length, 0, 'Scene 本身仍然合法')
})

// ---------------------------------------------------------------- 点选组件时的相关条目、标签宽度

test('名称匹配：用 2 字片段，但"叶片"这类出现在多个组件名里的片段不算', () => {
  const scene = { components: [{ id: 'FanBlade', name: '风扇叶片' }, { id: 'TurbineBlade', name: '涡轮叶片' }, { id: 'CompressorBlade', name: '压气机叶片' }, { id: 'FanDisk', name: '风扇轮盘' }] }
  const hit = M.mentionMatcher(scene)
  assert.equal(hit('风扇叶片约20片', 'FanBlade'), true, '完整名称')
  assert.equal(hit('风扇叶片约20片', 'TurbineBlade'), false, '"叶片"出现在 3 个组件名里，不能让涡轮叶片也命中')
  assert.equal(hit('风扇叶片约20片', 'CompressorBlade'), false)
  assert.equal(hit('缺少风扇的精确级数', 'FanDisk'), true, '2 字片段"风扇"在两个组件名里，仍有区分度')
  assert.equal(hit('turbineblade 数量不明', 'TurbineBlade'), true, '按 id 匹配，忽略大小写')
  assert.equal(hit('任何文字', 'NotExist'), false)
})

test('容器标签宽度随名称变长，文字不会溢出框', () => {
  const scene = { components: [{ id: 'Case', name: '一个名字非常非常长的分段透明机匣组件' }, { id: 'A', name: 'a' }, { id: 'B', name: 'b' }], relations: [{ type: 'contains', from: 'Case', to: 'A' }, { type: 'connected', from: 'A', to: 'B' }] }
  const g = L.layoutGraph(scene)
  assert.equal(g.label.id, 'Case')
  assert.ok(g.label.w > L.constants.labelW, `长名字时标签宽 ${g.label.w} 应大于默认 ${L.constants.labelW}`)
  assert.ok(g.label.x + g.label.w <= g.frame.x + g.frame.w, '标签在框内')
  const short = L.layoutGraph({ components: [{ id: 'Case', name: '机匣' }, { id: 'A', name: 'a' }, { id: 'B', name: 'b' }], relations: scene.relations })
  assert.equal(short.label.w, L.constants.labelW, '短名字保持默认宽度')
})

test('真实任务：点选风扇轮盘时能命中相关的假设或未知', { skip: !existsSync(REAL) }, () => {
  const real = JSON.parse(readFileSync(REAL, 'utf8'))
  const hit = M.mentionMatcher(real.scene)
  const texts = [...real.scene.assumptions, ...real.scene.unknowns]
  const count = (id) => texts.filter((t) => hit(t, id)).length
  assert.ok(count('FanDisk') >= 1, '风扇轮盘至少命中一条')
  assert.ok(count('Nacelle') >= 1)
  assert.ok(count('FanBlade') < texts.length, '不能所有条目都命中')
})
