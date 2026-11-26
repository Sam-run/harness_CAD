import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { analyzeScene, createPlan, extractJson, ModelOutputError } from '../../lib/analysis.js'
import { loadImages, sniffMediaType, ImageError } from '../../lib/images.js'
import { kimiConfig, KimiConfigError, chat } from '../../lib/kimi.js'
import { FAKE_ENV, PNG_BYTES, sha256Id, makeFetch, completion, GOOD_SCENE, GOOD_PLAN, FAN_REQUEST } from './helpers/fake-kimi.js'

// 假附件服务：把对象写到临时目录，imageHostPath 只依赖 attachmentId，和真实后端一致
async function fakeAttachments(bytes = PNG_BYTES) {
  const root = await mkdtemp(join(tmpdir(), 'aicad-att-'))
  const id = sha256Id(bytes)
  const hex = id.slice('sha256:'.length)
  await mkdir(join(root, hex.slice(0, 2)), { recursive: true })
  await writeFile(join(root, hex.slice(0, 2), hex), bytes)
  const attachments = { imageHostPath: (ref) => join(root, String(ref.attachmentId).slice(7, 9), String(ref.attachmentId).slice(7)) }
  return { id, attachments, cleanup: () => rm(root, { recursive: true, force: true }) }
}

test('配置缺失时只列变量名，不泄露值', () => {
  assert.throws(() => kimiConfig({}), (e) => e instanceof KimiConfigError && /llm_url/.test(e.message) && /llm_key/.test(e.message))
  assert.throws(() => kimiConfig({ llm_url: 'https://x', llm_model: 'm' }), (e) => /llm_key/.test(e.message) && !/https:\/\/x/.test(e.message))
})

test('请求不携带 temperature，除非显式传入；默认关闭思考', async () => {
  const { fetchImpl, calls } = makeFetch(['{}', '{}'])
  await chat([{ role: 'user', content: 'hi' }], { fetchImpl, env: FAKE_ENV })
  assert.equal('temperature' in calls[0].body, false)
  assert.deepEqual(calls[0].body.thinking, { type: 'disabled' })
  await chat([{ role: 'user', content: 'hi' }], { fetchImpl, env: FAKE_ENV, temperature: 0.2 })
  assert.equal(calls[1].body.temperature, 0.2)
})

test('密钥只出现在 Authorization 头，不进请求体和错误信息', async () => {
  const { fetchImpl, calls } = makeFetch([new Response(JSON.stringify({ error: { message: 'bad key' } }), { status: 401 })])
  await assert.rejects(chat([{ role: 'user', content: 'x' }], { fetchImpl, env: FAKE_ENV }), (e) => {
    assert.ok(!e.message.includes(FAKE_ENV.llm_key))
    assert.ok(!e.message.includes('kimi.test'))
    return /401/.test(e.message)
  })
  assert.equal(calls[0].headers.authorization, `Bearer ${FAKE_ENV.llm_key}`)
  assert.ok(!JSON.stringify(calls[0].body).includes(FAKE_ENV.llm_key))
})

test('图片内容（data URI）真的进入 Kimi 请求，而不是路径字符串', async () => {
  const { id, attachments, cleanup } = await fakeAttachments()
  try {
    const images = await loadImages([id], attachments)
    const { fetchImpl, calls } = makeFetch([JSON.stringify(GOOD_SCENE)])
    await analyzeScene({ request: FAN_REQUEST, images, fetchImpl, env: FAKE_ENV })
    const user = calls[0].body.messages.find((m) => m.role === 'user')
    const imagePart = user.content.find((p) => p.type === 'image_url')
    assert.ok(imagePart, '用户消息里必须有 image_url 内容块')
    assert.match(imagePart.image_url.url, /^data:image\/png;base64,/)
    assert.equal(Buffer.from(imagePart.image_url.url.split(',')[1], 'base64').equals(PNG_BYTES), true)
    assert.ok(!JSON.stringify(calls[0].body).includes('/objects/'), '请求里不能出现本地路径')
  } finally {
    await cleanup()
  }
})

test('loadImages：ID 格式、数量、缺失文件、内容被改动都会明确失败', async () => {
  const { id, attachments, cleanup } = await fakeAttachments()
  try {
    await assert.rejects(loadImages(['/tmp/a.png'], attachments), ImageError)
    await assert.rejects(loadImages(['sha256:abc'], attachments), /格式不对/)
    await assert.rejects(loadImages(Array.from({ length: 7 }, (_, i) => `sha256:${String(i).repeat(64)}`), attachments), /最多/)
    await assert.rejects(loadImages([`sha256:${'a'.repeat(64)}`], attachments), /没有找到/)
    await assert.rejects(loadImages([id], undefined), /附件服务未挂载/)
    assert.deepEqual(await loadImages([], attachments), [])
    assert.equal((await loadImages([id, id], attachments)).length, 1, '重复 ID 只读一次')
  } finally {
    await cleanup()
  }
  const bad = await fakeAttachments(Buffer.from('not an image at all'))
  try {
    await assert.rejects(loadImages([bad.id], bad.attachments), /不是支持的图片格式/)
  } finally {
    await bad.cleanup()
  }
})

test('文件头识别 png、jpeg、webp、gif，其他返回 undefined', () => {
  assert.equal(sniffMediaType(PNG_BYTES), 'image/png')
  assert.equal(sniffMediaType(Buffer.from([0xff, 0xd8, 0xff, 0xe0, 0, 0])), 'image/jpeg')
  assert.equal(sniffMediaType(Buffer.from('RIFF\0\0\0\0WEBPVP8 ')), 'image/webp')
  assert.equal(sniffMediaType(Buffer.from('GIF89a....')), 'image/gif')
  assert.equal(sniffMediaType(Buffer.from('<svg></svg>')), undefined)
})

test('extractJson 兼容代码块和前后文字，坏内容抛 ModelOutputError', () => {
  assert.deepEqual(extractJson('```json\n{"a":1}\n```'), { a: 1 })
  assert.deepEqual(extractJson('好的：{"a":{"b":2}} 以上'), { a: { b: 2 } })
  assert.throws(() => extractJson('没有 JSON'), ModelOutputError)
  assert.throws(() => extractJson('{"a":'), ModelOutputError)
})

test('Scene 校验失败时带着具体错误让 Kimi 重试一次，随后成功', async () => {
  const broken = { ...GOOD_SCENE, unknowns: undefined }
  const { fetchImpl, calls } = makeFetch([JSON.stringify(broken), JSON.stringify(GOOD_SCENE)])
  const result = await analyzeScene({ request: FAN_REQUEST, fetchImpl, env: FAKE_ENV })
  assert.equal(result.attempts, 2)
  assert.equal(calls.length, 2)
  const retry = calls[1].body.messages.at(-1)
  assert.equal(retry.role, 'user')
  assert.match(retry.content, /unknowns/)
  assert.equal(result.scene.machine_type, 'axial_fan_rotor')
})

test('连续两次不合格就报错，并保留校验错误', async () => {
  const bad = JSON.stringify({ machine_type: 'x' })
  const { fetchImpl } = makeFetch([bad, bad])
  await assert.rejects(analyzeScene({ request: FAN_REQUEST, fetchImpl, env: FAKE_ENV }), (e) => e instanceof ModelOutputError && e.attempts === 2 && e.errors.length > 0)
})

test('回答被长度截断时按失败处理并重试', async () => {
  const { fetchImpl, calls } = makeFetch([completion('{"machine_type":', { finishReason: 'length' }), JSON.stringify(GOOD_SCENE)])
  const result = await analyzeScene({ request: FAN_REQUEST, fetchImpl, env: FAKE_ENV })
  assert.equal(result.attempts, 2)
  assert.match(calls[1].body.messages.at(-1).content, /截断/)
})

test('用户原话里没有的数字被标成 user_input 时，Scene 里降级为 estimated 并给出警告', async () => {
  const sneaky = structuredClone(GOOD_SCENE)
  sneaky.dimensions[1].value = 480
  const { fetchImpl } = makeFetch([JSON.stringify(sneaky)])
  const { scene, warnings } = await analyzeScene({ request: FAN_REQUEST, fetchImpl, env: FAKE_ENV })
  assert.equal(scene.dimensions[1].source, 'estimated')
  assert.equal(warnings.length, 1)
})

test('规划：Plan 通过校验；提示词里包含工具契约，且不暴露 cad_get_job', async () => {
  const { fetchImpl, calls } = makeFetch([JSON.stringify(GOOD_PLAN)])
  const { plan } = await createPlan({ scene: GOOD_SCENE, request: FAN_REQUEST, fetchImpl, env: FAKE_ENV })
  assert.equal(plan.steps.length, 4)
  const system = calls[0].body.messages[0].content
  assert.match(system, /cad_create_blade/)
  assert.doesNotMatch(system, /### cad_get_job/)
  assert.doesNotMatch(system, /\{\{TOOLS\}\}/)
})

test('规划：Kimi 返回未注册工具（如 run_python）会被拒绝并要求重试', async () => {
  const evil = structuredClone(GOOD_PLAN)
  evil.steps[1].tool = 'run_python'
  const { fetchImpl, calls } = makeFetch([JSON.stringify(evil), JSON.stringify(GOOD_PLAN)])
  const { attempts } = await createPlan({ scene: GOOD_SCENE, request: FAN_REQUEST, fetchImpl, env: FAKE_ENV })
  assert.equal(attempts, 2)
  assert.match(calls[1].body.messages.at(-1).content, /run_python/)
})
