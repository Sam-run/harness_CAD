import { test } from 'node:test'
import assert from 'node:assert/strict'
import { checkScene, checkPlan, pendingConfirmations, applyConfirmations } from '../../lib/contracts.js'
import { validate } from '../../lib/schema.js'

const REQUEST = '根据图片创建一个轴流风扇转子：风扇直径 1800 mm，轮毂直径 500 mm，叶片数量 24，叶片扭转角 25°'

const dim = (component_id, name, value, unit, source = 'user_input', confidence = 1) => ({ component_id, name, value, unit, source, confidence })

function goodScene() {
  return {
    machine_type: 'axial_fan_rotor',
    components: [
      { id: 'Hub', name: '轮毂', geometry_type: 'cylinder' },
      { id: 'Shaft', name: '主轴', geometry_type: 'cylinder' },
      { id: 'Blade', name: '叶片', geometry_type: 'blade', count: 24 },
    ],
    dimensions: [
      dim('assembly', 'fan_diameter', 1800, 'mm'),
      dim('Hub', 'diameter', 500, 'mm'),
      dim('Blade', 'count', 24, 'count'),
      dim('Blade', 'twist_angle', 25, 'deg'),
      dim('Shaft', 'diameter', 120, 'mm', 'estimated', 0.4),
    ],
    relations: [
      { type: 'coaxial', from: 'Hub', to: 'Shaft' },
      { type: 'pattern_of', from: 'Blade', to: 'Hub' },
    ],
    assumptions: ['主轴直径按轮毂比例估算'],
    unknowns: ['叶片弦长'],
  }
}

test('合法的风扇 Scene 通过校验', () => {
  const { errors, scene } = checkScene(goodScene(), REQUEST)
  assert.deepEqual(errors, [])
  assert.equal(scene.components.length, 3)
})

test('缺少必填字段被拒绝，并给出路径', () => {
  const bad = goodScene()
  delete bad.unknowns
  const { errors } = checkScene(bad, REQUEST)
  assert.ok(errors.some((e) => e.includes('unknowns')))
})

test('未知字段被拒绝，避免模型夹带多余内容', () => {
  const bad = goodScene()
  bad.components[0].script = 'import os'
  const { errors } = checkScene(bad, REQUEST)
  assert.ok(errors.some((e) => e.includes('script')))
})

test('非法尺寸被拒绝：负数、零、超大值', () => {
  for (const value of [-5, 0, 1e7]) {
    const bad = goodScene()
    bad.dimensions[1] = dim('Hub', 'diameter', value, 'mm')
    const { errors } = checkScene(bad, `轮毂直径 ${value}`)
    assert.ok(errors.length > 0, `value=${value}`)
  }
})

test('叶片数量必须是 1 到 1000 的整数', () => {
  const bad = goodScene()
  bad.dimensions[2] = dim('Blade', 'count', 24.5, 'count')
  assert.ok(checkScene(bad, '叶片数量 24.5').errors.length > 0)
})

test('轮毂不小于风扇直径时被拒绝', () => {
  const bad = goodScene()
  bad.dimensions[1] = dim('Hub', 'diameter', 2000, 'mm')
  const { errors } = checkScene(bad, '风扇直径 1800 轮毂直径 2000')
  assert.ok(errors.some((e) => e.includes('轮毂直径')))
})

test('user_input 的数字在用户原话里找不到时降级为 estimated', () => {
  const sneaky = goodScene()
  sneaky.dimensions[1] = dim('Hub', 'diameter', 480, 'mm', 'user_input')
  const { errors, scene, warnings } = checkScene(sneaky, REQUEST)
  assert.deepEqual(errors, [])
  const hub = scene.dimensions.find((d) => d.name === 'diameter' && d.component_id === 'Hub')
  assert.equal(hub.source, 'estimated')
  assert.ok(hub.confidence <= 0.5)
  assert.equal(warnings.length, 1)
})

test('用户后来确认的数值（不在原话里）通过 trusted 参数被承认，不会被再次降级', () => {
  const confirmed = goodScene()
  confirmed.dimensions[4] = dim('Shaft', 'diameter', 100, 'mm', 'user_input')
  assert.equal(checkScene(confirmed, REQUEST).scene.dimensions[4].source, 'estimated', '没有 trusted 时仍然降级')
  const r = checkScene(confirmed, REQUEST, [100])
  assert.equal(r.scene.dimensions[4].source, 'user_input')
  assert.deepEqual(r.warnings, [])
})

test('引用不存在的组件或重复 id 被拒绝', () => {
  const a = goodScene()
  a.relations.push({ type: 'connected', from: 'Hub', to: 'Ghost' })
  assert.ok(checkScene(a, REQUEST).errors.some((e) => e.includes('Ghost')))
  const b = goodScene()
  b.components.push({ id: 'Hub', name: '重复', geometry_type: 'box' })
  assert.ok(checkScene(b, REQUEST).errors.some((e) => e.includes('重复')))
})

test('待确认清单只含 estimated 和 unknown', () => {
  const { scene } = checkScene(goodScene(), REQUEST)
  const pending = pendingConfirmations(scene)
  assert.deepEqual(pending.map((p) => `${p.component_id}.${p.name}`), ['Shaft.diameter'])
})

test('用户确认后尺寸变为 user_input，且仍受范围检查', () => {
  const { scene } = checkScene(goodScene(), REQUEST)
  const ok = applyConfirmations(scene, [{ component_id: 'Shaft', name: 'diameter', value: 100 }])
  assert.deepEqual(ok.errors, [])
  assert.equal(pendingConfirmations(ok.scene).length, 0)
  const bad = applyConfirmations(scene, [{ component_id: 'Shaft', name: 'diameter', value: -1 }])
  assert.ok(bad.errors.length > 0)
  const missing = applyConfirmations(scene, [{ component_id: 'Shaft', name: 'nope', value: 1 }])
  assert.ok(missing.errors.some((e) => e.includes('不在尺寸清单')))
})

function goodPlan() {
  return {
    plan_id: 'p1',
    machine_type: 'axial_fan_rotor',
    units: 'mm',
    parameters: { fan_diameter: 1800 },
    steps: [
      { step_id: 's1', tool: 'cad_create_document', arguments: { document: 'FanRotor' } },
      { step_id: 's2', tool: 'cad_create_primitive', arguments: { document: 'FanRotor', component_name: 'Hub', primitive_type: 'cylinder', parameters: { radius: 250, height: 120 } }, depends_on: ['s1'] },
      { step_id: 's3', tool: 'cad_validate', arguments: { document: 'FanRotor' }, depends_on: ['s2'] },
      { step_id: 's4', tool: 'cad_export', arguments: { document: 'FanRotor', formats: ['FCStd', 'STEP', 'STL'] }, depends_on: ['s3'] },
    ],
    validation: { expect_solids: 1 },
    exports: ['FCStd', 'STEP', 'STL'],
  }
}

test('合法的 Plan 通过', () => {
  assert.deepEqual(checkPlan(goodPlan()).errors, [])
})

test('Plan 里不能出现 Schema 之外的工具名（例如任意代码执行）', () => {
  const bad = goodPlan()
  bad.steps[1].tool = 'run_python'
  assert.ok(checkPlan(bad).errors.length > 0)
})

test('Plan 的依赖必须指向前面的步骤，第一步必须是建文档', () => {
  const a = goodPlan()
  a.steps[1].depends_on = ['s9']
  assert.ok(checkPlan(a).errors.some((e) => e.includes('s9')))
  const b = goodPlan()
  b.steps.reverse()
  assert.ok(checkPlan(b).errors.length > 0)
})

test('Plan 每一步的参数按工具契约校验：缺字段、未知字段、非法枚举', () => {
  const missing = goodPlan()
  delete missing.steps[1].arguments.primitive_type
  assert.ok(checkPlan(missing).errors.some((e) => e.includes('s2.arguments') && e.includes('primitive_type')))
  const extra = goodPlan()
  extra.steps[1].arguments.code = 'import os'
  assert.ok(checkPlan(extra).errors.some((e) => e.includes('code')))
  const badEnum = goodPlan()
  badEnum.steps[3].arguments.formats = ['EXE']
  assert.ok(checkPlan(badEnum).errors.length > 0)
})

test('Plan 的 exports 不能为空：否则不会生成任何 STEP 或 STL', () => {
  const empty = goodPlan()
  empty.exports = []
  empty.steps = empty.steps.filter((s) => s.tool !== 'cad_export')
  assert.ok(checkPlan(empty).errors.some((e) => e.includes('exports')))
})

test('Plan 必须先校验再导出', () => {
  const a = goodPlan()
  a.steps = a.steps.filter((s) => s.tool !== 'cad_validate')
  assert.ok(checkPlan(a).errors.some((e) => e.includes('cad_validate')))
  const b = goodPlan()
  ;[b.steps[2], b.steps[3]] = [b.steps[3], b.steps[2]]
  assert.ok(checkPlan(b).errors.length > 0)
})

test('校验器：枚举、必填、额外字段、minItems', () => {
  const schema = { type: 'object', required: ['a'], additionalProperties: false, properties: { a: { type: 'array', minItems: 1, items: { type: 'string', enum: ['x'] } } } }
  assert.deepEqual(validate(schema, { a: ['x'] }), [])
  assert.ok(validate(schema, { a: [] }).length)
  assert.ok(validate(schema, { a: ['y'] }).length)
  assert.ok(validate(schema, { a: ['x'], b: 1 }).length)
  assert.ok(validate(schema, {}).length)
})
