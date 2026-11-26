// 极小的 JSON Schema 校验器：只实现 contracts/ 里用到的关键字，不引入依赖。
// 支持：type、enum、required、properties、additionalProperties、items、minItems、
//       minLength、pattern、minimum、maximum、exclusiveMinimum、uniqueItems、maxItems、minProperties。
// 返回错误路径数组，空数组表示通过。

function typeOf(value) {
  if (value === null) return 'null'
  if (Array.isArray(value)) return 'array'
  if (Number.isInteger(value)) return 'integer'
  return typeof value
}

function matchesType(value, type) {
  if (type === 'number') return typeof value === 'number' && Number.isFinite(value)
  if (type === 'integer') return Number.isInteger(value)
  return typeOf(value) === type
}

export function validate(schema, value, path = '$') {
  const errors = []
  const fail = (message) => errors.push(`${path}: ${message}`)

  if (schema.type !== undefined && !matchesType(value, schema.type)) {
    fail(`类型应为 ${schema.type}，实际是 ${typeOf(value)}`)
    return errors
  }
  if (schema.enum !== undefined && !schema.enum.includes(value)) {
    fail(`必须是 ${schema.enum.join(' / ')} 之一，实际是 ${JSON.stringify(value)}`)
  }

  if (typeof value === 'string') {
    if (schema.minLength !== undefined && value.length < schema.minLength) fail(`长度不能小于 ${schema.minLength}`)
    if (schema.pattern !== undefined && !new RegExp(schema.pattern).test(value)) fail(`格式不符合 ${schema.pattern}`)
  }

  if (typeof value === 'number') {
    if (schema.minimum !== undefined && value < schema.minimum) fail(`不能小于 ${schema.minimum}`)
    if (schema.maximum !== undefined && value > schema.maximum) fail(`不能大于 ${schema.maximum}`)
    if (schema.exclusiveMinimum !== undefined && value <= schema.exclusiveMinimum) fail(`必须大于 ${schema.exclusiveMinimum}`)
  }

  if (Array.isArray(value)) {
    if (schema.minItems !== undefined && value.length < schema.minItems) fail(`至少要有 ${schema.minItems} 项`)
    if (schema.maxItems !== undefined && value.length > schema.maxItems) fail(`最多 ${schema.maxItems} 项`)
    if (schema.uniqueItems && new Set(value.map((v) => JSON.stringify(v))).size !== value.length) fail('不能有重复项')
    if (schema.items) value.forEach((item, i) => errors.push(...validate(schema.items, item, `${path}[${i}]`)))
  }

  if (value !== null && typeof value === 'object' && !Array.isArray(value)) {
    if (schema.minProperties !== undefined && Object.keys(value).length < schema.minProperties) fail(`至少要有 ${schema.minProperties} 个字段`)
    for (const key of schema.required ?? []) {
      if (!(key in value)) fail(`缺少必填字段 ${key}`)
    }
    const properties = schema.properties ?? {}
    for (const [key, child] of Object.entries(value)) {
      if (key in properties) {
        errors.push(...validate(properties[key], child, `${path}.${key}`))
      } else if (schema.additionalProperties === false) {
        fail(`不允许的字段 ${key}`)
      } else if (schema.additionalProperties && typeof schema.additionalProperties === 'object') {
        errors.push(...validate(schema.additionalProperties, child, `${path}.${key}`))
      }
    }
  }
  return errors
}
