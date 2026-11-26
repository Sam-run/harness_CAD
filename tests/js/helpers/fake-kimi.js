// 测试用的假 Kimi 网关。不访问网络，不使用任何真实密钥。
import { Buffer } from 'node:buffer'
import { createHash } from 'node:crypto'

export const FAKE_ENV = {
  llm_url: 'https://kimi.test/v1',
  llm_model: 'kimi-test',
  llm_key: 'sk-test-not-a-real-key',
}

// 一个最小的合法 PNG 头加若干字节。内容不重要，只要文件头能被识别
export const PNG_BYTES = Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), Buffer.from('fake-image-body')])
export const sha256Id = (bytes) => `sha256:${createHash('sha256').update(bytes).digest('hex')}`

export function completion(content, { finishReason = 'stop', usage = { prompt_tokens: 10, completion_tokens: 5 } } = {}) {
  return new Response(JSON.stringify({
    choices: [{ message: { role: 'assistant', content }, finish_reason: finishReason }],
    usage,
  }), { status: 200, headers: { 'content-type': 'application/json' } })
}

// 按顺序返回 answers 的 fetch，同时记录每次请求体
export function makeFetch(answers) {
  const calls = []
  const queue = [...answers]
  const fetchImpl = async (url, init = {}) => {
    const body = JSON.parse(init.body)
    calls.push({ url: String(url), headers: init.headers, body })
    if (!queue.length) throw new Error('假网关没有更多回答了')
    const next = queue.shift()
    if (typeof next === 'function') return next(body)
    return next instanceof Response ? next : completion(next)
  }
  return { fetchImpl, calls }
}

export const GOOD_SCENE = {
  machine_type: 'axial_fan_rotor',
  components: [
    { id: 'Hub', name: '轮毂', geometry_type: 'cylinder' },
    { id: 'Shaft', name: '主轴', geometry_type: 'cylinder' },
    { id: 'Blade', name: '叶片', geometry_type: 'blade', count: 24 },
  ],
  dimensions: [
    { component_id: 'assembly', name: 'fan_diameter', value: 1800, unit: 'mm', source: 'user_input', confidence: 1 },
    { component_id: 'Hub', name: 'diameter', value: 500, unit: 'mm', source: 'user_input', confidence: 1 },
    { component_id: 'Blade', name: 'count', value: 24, unit: 'count', source: 'user_input', confidence: 1 },
    { component_id: 'Blade', name: 'twist_angle', value: 25, unit: 'deg', source: 'user_input', confidence: 1 },
    { component_id: 'Shaft', name: 'diameter', value: 120, unit: 'mm', source: 'estimated', confidence: 0.4 },
  ],
  relations: [{ type: 'coaxial', from: 'Hub', to: 'Shaft' }],
  assumptions: ['主轴直径按轮毂比例估算'],
  unknowns: ['叶片弦长'],
}

export const FAN_REQUEST = '根据图片创建一个轴流风扇转子：风扇直径 1800 mm，轮毂直径 500 mm，叶片数量 24，叶片扭转角 25°，输出 FCStd、STEP、STL'

export const GOOD_PLAN = {
  plan_id: 'fan-1',
  machine_type: 'axial_fan_rotor',
  units: 'mm',
  parameters: { fan_diameter: 1800, hub_diameter: 500, blade_count: 24 },
  steps: [
    { step_id: 's1', tool: 'cad_create_document', arguments: { document: 'FanRotor' } },
    { step_id: 's2', tool: 'cad_create_primitive', arguments: { document: 'FanRotor', component_name: 'Hub', primitive_type: 'cylinder', parameters: { radius: 250, height: 120 } }, depends_on: ['s1'] },
    { step_id: 's3', tool: 'cad_validate', arguments: { document: 'FanRotor' }, depends_on: ['s2'] },
    { step_id: 's4', tool: 'cad_export', arguments: { document: 'FanRotor', formats: ['FCStd', 'STEP', 'STL'] }, depends_on: ['s3'] },
  ],
  validation: { expect_solids: 1, expect_bbox_diameter_mm: 1800, bbox_tolerance_ratio: 0.02 },
  exports: ['FCStd', 'STEP', 'STL'],
}
