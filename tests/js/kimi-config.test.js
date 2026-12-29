import test from 'node:test'
import assert from 'node:assert/strict'
import { kimiConfig, setKimiOptions, KimiConfigError, ENV_URL, ENV_MODEL, ENV_KEY, DEFAULT_MODEL } from '../../lib/kimi.js'

// 密钥变量名取自代码常量，测试里的值只是占位
const base = { [ENV_URL]: 'https://gw.test/v1', [ENV_KEY]: 'placeholder' }

test('没配 llm_model 时用默认模型名', () => {
  setKimiOptions({})
  assert.equal(DEFAULT_MODEL, 'kimi-k3.1-pro-highspeed')
  assert.equal(kimiConfig(base).model, DEFAULT_MODEL)
  assert.equal(kimiConfig({ ...base, [ENV_MODEL]: '   ' }).model, DEFAULT_MODEL)
})

test('配了 llm_model 就用配的值，插件配置 kimiModel 优先', () => {
  setKimiOptions({})
  assert.equal(kimiConfig({ ...base, [ENV_MODEL]: 'my-model' }).model, 'my-model')
  setKimiOptions({ kimiModel: 'cfg-model' })
  assert.equal(kimiConfig({ ...base, [ENV_MODEL]: 'my-model' }).model, 'cfg-model')
  setKimiOptions({})
})

test('地址和密钥仍然必填，缺项里不含 llm_model', () => {
  setKimiOptions({})
  assert.throws(
    () => kimiConfig({}),
    (err) => err instanceof KimiConfigError && err.message.includes(ENV_URL) && err.message.includes(ENV_KEY) && !err.message.includes(ENV_MODEL),
  )
})
