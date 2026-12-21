// 一轮建模对话：次数规则、静态拒绝、预览图只留最新、英文草稿不进页面和历史、节点失败结束这一轮。
// 不访问网络、不启动 FreeCAD：Kimi 用脚本化的假 chat，节点用假 backend。
import test from 'node:test'
import assert from 'node:assert/strict'
import { runTurn, REQUEST_LIMIT, MAX_FREE_REJECTIONS, ModelCodeFailed, RunCancelled, toolPayload, TOOL_NAME, viewsForModel } from '../../lib/codegen/loop.js'
import { computeChanges } from '../../lib/codegen/changes.js'
import { PLACEHOLDER, isPreviewMessage } from '../../lib/codegen/history.js'

const PNG = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 1, 2, 3])

function part(lo, hi, volume, extra = {}) {
  return { min: lo, max: hi, size: hi.map((h, i) => h - lo[i]), volume_mm3: volume, solids: 1, ...extra }
}

function goodResult(parts = { Body: part([0, 0, 0], [20, 10, 10], 2000) }) {
  return {
    ok: true, parts, stdout: 'hi', elapsed_s: 6,
    connectivity: { groups: [Object.keys(parts)], isolated: [] },
    exports: { FCStd: { ok: true }, STEP: { ok: true } },
    preview_error: null,
  }
}

const rejected = () => ({
  result: { ok: false, error: { type: 'ScriptRejected', message: '不允许 import Draft', where: { line: 1 }, hint: '可用 box(...)' }, stdout: '' },
  previews: {},
})
const ok = (parts, previews = { front: PNG, iso: PNG }) => ({ result: goodResult(parts), previews })

/** 按脚本依次返回运行结果的假 backend。codes 记录收到的代码，saved 记录落下的版本 */
function fakeBackend(outcomes) {
  const queue = [...outcomes]
  const b = {
    codes: [], indexes: [], saved: [],
    async run(code, attempt) {
      b.codes.push(code)
      b.indexes.push(attempt)
      const next = queue.shift()
      if (next instanceof Error) throw next
      return next
    },
    async saveVersion({ code, outcome, changes, replace }) {
      const version = replace ?? b.saved.length + 1
      b.saved[version - 1] = { code, changes, parts: outcome.result.parts }
      return { version }
    },
  }
  return b
}

/** script 的每一项是一次模型请求的回答：字符串是文字回复，{ run: code } 是调用 run_freecad，{ text, run } 是先说话再调用 */
function scriptedChat(script) {
  const seen = []
  let i = 0
  const chat = async (messages, options) => {
    seen.push({ messages: structuredClone(messages), options })
    const item = script[Math.min(i, script.length - 1)]
    i += 1
    const spec = typeof item === 'string' ? { text: item } : item
    const calls = spec.run !== undefined ? [{ id: `call${i}`, name: TOOL_NAME, arguments: JSON.stringify({ code: spec.run }) }] : (spec.calls ?? [])
    const text = spec.text ?? ''
    return {
      text, toolCalls: calls, finishReason: calls.length ? 'tool_calls' : 'stop', usage: { input_tokens: 10, output_tokens: 5 },
      message: { role: 'assistant', content: text, ...(calls.length ? { tool_calls: calls.map((c) => ({ id: c.id, type: 'function', function: { name: c.name, arguments: c.arguments } })) } : {}) },
    }
  }
  return { chat, seen }
}

async function turn(script, outcomes, options = {}) {
  const { chat, seen } = scriptedChat(script)
  const backend = fakeBackend(outcomes)
  const events = []
  const result = await runTurn({ backend, chat, emit: (e) => events.push(e), text: '做一个盒子', ...options })
  return { result, seen, backend, events }
}

// 工具返回里的 JSON，按出现顺序
const toolReturns = (seen) => seen.at(-1).messages.filter((m) => m.role === 'tool').map((m) => JSON.parse(m.content))

test('一轮建模：事件顺序、版本和最终回复', async () => {
  const { result, events } = await turn([{ run: "part('Body', box(20,10,10))" }, '建好了，尺寸是估的。'], [ok()])
  assert.equal(result.error, null)
  assert.equal(result.reply, '建好了，尺寸是估的。')
  assert.deepEqual(result.versions, [1])
  assert.equal(result.runs, 1)
  assert.deepEqual(events.map((e) => e.type), ['run_start', 'run_end', 'version', 'text'])
  assert.equal(events[0].n, 1)
  assert.equal(events[0].code, "part('Body', box(20,10,10))")
  assert.equal(events[1].ok, true)
  assert.equal(events[1].summary.version, 1)
  assert.equal(events[2].changes.first, true)
})

test('请求里带 run_freecad 工具定义，系统提示在最前，用户消息带图', async () => {
  const image = { part: { type: 'image_url', image_url: { url: 'data:image/png;base64,AAAA' } } }
  const { seen } = await turn(['好了'], [], { images: [image] })
  const { messages, options } = seen[0]
  assert.equal(messages[0].role, 'system')
  assert.match(messages[0].content, /你是 CAD 建模助手/)
  assert.equal(options.tools[0].name, TOOL_NAME)
  assert.deepEqual(messages[1].content.map((c) => c.type), ['text', 'image_url'])
})

test('工具返回给模型：零件、连通性、导出、变化清单；预览图跟在工具返回之后，不夹在 assistant 和 tool 之间', async () => {
  const { seen } = await turn([{ run: 'code' }, '好了'], [ok()])
  const second = seen[1].messages
  const payload = JSON.parse(second.find((m) => m.role === 'tool').content)
  assert.ok(payload.ok && payload.version === 1 && 'Body' in payload.parts)
  assert.deepEqual(payload.isolated_parts, [])
  assert.deepEqual(payload.exports, { FCStd: true, STEP: true })
  assert.match(payload.changes, /第一个版本/)
  // 顺序：assistant(tool_calls) → tool → user(预览图)
  const roles = second.map((m) => m.role)
  assert.deepEqual(roles.slice(-3), ['assistant', 'tool', 'user'])
  const preview = second.at(-1)
  assert.ok(isPreviewMessage(preview))
  assert.equal(preview.content.filter((c) => c.type === 'image_url').length, 2)
})

test('扁平模型的预览是俯视图加斜视图，不给正视图；没有俯视图时仍是正视图加斜视图', async () => {
  assert.deepEqual(viewsForModel({ top: PNG, front: PNG, iso: PNG }), ['top', 'iso'])
  assert.deepEqual(viewsForModel({ front: PNG, iso: PNG }), ['front', 'iso'])
  assert.deepEqual(viewsForModel(undefined), ['front', 'iso'])

  const top = Buffer.concat([PNG, Buffer.from('TOP')])
  const front = Buffer.concat([PNG, Buffer.from('FRONT')])
  const { seen } = await turn([{ run: 'code' }, '好了'], [ok(undefined, { top, front, iso: PNG })])
  const preview = seen[1].messages.at(-1)
  assert.ok(isPreviewMessage(preview))
  assert.equal(preview.content[0].text, '预览图，依次为：俯视图（top）、斜视图（iso）。')
  const urls = preview.content.filter((c) => c.type === 'image_url').map((c) => c.image_url.url)
  assert.equal(urls.length, 2)
  assert.ok(urls[0].endsWith(top.toString('base64')) && !urls.some((u) => u.endsWith(front.toString('base64'))))

  const { seen: normal } = await turn([{ run: 'code' }, '好了'], [ok()])
  assert.equal(normal[1].messages.at(-1).content[0].text, '预览图，依次为：正视图（front）、斜视图（iso）。')
})

test('零件穿插的 notices 原样交给模型，和实体块数的提示并存', () => {
  const result = goodResult()
  result.notices = ['这些零件对互相穿插（体积重叠）：FloorA 和 FloorB：重叠 100 mm³。']
  const payload = toolPayload(result, computeChanges(null, result.parts), 1, null)
  assert.match(payload.notices[0], /互相穿插/)
})

test('连通性没检查完时告诉模型哪些零件未检查，不当作悬空', () => {
  const result = goodResult()
  result.connectivity = { groups: [['Body']], isolated: [], unchecked: ['Body'] }
  const payload = toolPayload(result, computeChanges(null, result.parts), 1, null)
  assert.deepEqual(payload.unchecked_parts, ['Body'])
  assert.match(payload.unchecked_note, /不代表悬空/)
  assert.deepEqual(payload.isolated_parts, [])
})

test('模型代码报错：返回给模型继续改，不产出版本，运行照常计数', async () => {
  const err = { type: 'NameError', message: "name 'doc' is not defined" }
  const { result, seen, backend } = await turn([{ run: 'a' }, { run: 'b' }, '好了'], [{ result: { ok: false, error: err, stdout: '' } }, ok()], { maxRuns: 2 })
  assert.equal(result.runs, 2)
  assert.deepEqual(result.versions, [1])
  assert.equal(backend.saved.length, 1)
  const first = JSON.parse(seen[1].messages.findLast((m) => m.role === 'tool').content)
  assert.equal(first.ok, false)
  assert.equal(first.error.type, 'NameError')
  assert.equal(first.runs_left, 1)
  assert.equal(first.note, undefined)
})

test('同一轮多次成功运行只留最后一个版本，变化清单相对本轮开始时的当前版本', async () => {
  const base = { Body: part([0, 0, 0], [20, 10, 10], 1000) }
  const first = { Body: part([0, 0, 0], [20, 10, 10], 2000) }
  const second = { Body: part([0, 0, 0], [20, 10, 10], 3000) }
  const { result, events, backend } = await turn([{ run: 'a' }, { run: 'b' }, '好了'], [ok(first, {}), ok(second, {})], { currentParts: base })
  const versions = events.filter((e) => e.type === 'version')
  assert.deepEqual(result.versions, [1])
  assert.deepEqual(versions.map((v) => v.version), [1, 1])
  // 两次运行落在同一个版本号上，第二次覆盖第一次
  assert.equal(backend.saved.length, 1)
  assert.equal(backend.saved[0].code, 'b')
  assert.deepEqual(versions[1].changes.modified, { Body: { volume_pct: 200 } })
})

test('给模型看的变化清单仍然是相对上一次运行', async () => {
  const first = { Body: part([0, 0, 0], [20, 10, 10], 2000) }
  const second = { Body: part([0, 0, 0], [20, 10, 10], 3000) }
  const { seen } = await turn([{ run: 'a' }, { run: 'b' }, '好了'], [ok(first, {}), ok(second, {})])
  const last = toolReturns(seen).at(-1)
  assert.match(last.changes, /体积 \+50%/)
})

test('超过运行次数上限：工具拒绝且不再执行', async () => {
  const { result, seen, backend, events } = await turn([{ run: 'a' }, { run: 'b' }, { run: 'c' }, '结束'], [ok(), ok()], { maxRuns: 2 })
  assert.equal(result.runs, 2)
  assert.equal(backend.codes.length, 2)
  assert.equal(result.error, null)
  assert.equal(events.filter((e) => e.type === 'run_start').length, 2)
  const refusal = JSON.parse(seen[3].messages.findLast((m) => m.role === 'tool' && m.tool_call_id === 'call3').content)
  assert.equal(refusal.ok, false)
  assert.match(refusal.error, /不能再运行/)
})

test('运行次数用完：回复末尾追加固定说明，有版本和没有版本两种', async () => {
  const withVersion = await turn([{ run: 'a' }, '收尾'], [ok()], { maxRuns: 1, currentVersion: 4 })
  assert.match(withVersion.result.reply, /本轮已用完 1 次运行。最新结果已保存为 v1/)
  assert.match(withVersion.result.reply, /^收尾\n\n/)
  const err = { type: 'NameError', message: 'x' }
  const none = await turn([{ run: 'a' }, '收尾'], [{ result: { ok: false, error: err, stdout: '' } }], { maxRuns: 1, currentVersion: 4 })
  assert.match(none.result.reply, /都没有成功，没有生成新版本，当前仍是 v4/)
})

test('次数没用完不追加说明', async () => {
  const { result } = await turn([{ run: 'a' }, '好了'], [ok()], { maxRuns: 3 })
  assert.equal(result.reply, '好了')
})

test('工具返回带剩余次数，最后一次附提醒', async () => {
  const { seen } = await turn([{ run: 'a' }, { run: 'b' }, '好了'], [ok(), ok()], { maxRuns: 2 })
  const returns = seen[1].messages.filter((m) => m.role === 'tool').map((m) => JSON.parse(m.content))
  assert.equal(returns[0].runs_left, 1)
  assert.match(returns[0].runs_hint, /最后 1 次/)
  const last = toolReturns(seen).at(-1)
  assert.equal(last.runs_left, 0)
  assert.match(last.runs_hint, /已用完/)
})

test('静态拒绝不占运行次数，模型有机会改对', async () => {
  const { result, seen } = await turn([{ run: 'a' }, { run: 'b' }, { run: 'c' }, '好了'], [rejected(), rejected(), ok()], { maxRuns: 2 })
  assert.equal(result.runs, 1)
  assert.deepEqual(result.versions, [1])
  const returns = seen.at(-1).messages.filter((m) => m.role === 'tool').map((m) => JSON.parse(m.content))
  assert.equal(returns[0].runs_left, 2)
  assert.match(returns[0].note, /不计入运行次数/)
  assert.equal(returns[1].runs_left, 2)
  assert.equal(returns[2].runs_left, 1)
  assert.equal(returns[2].note, undefined)
  assert.ok(returns[2].runs_hint)
})

test('静态拒绝不占页面编号，节点目录名用的尝试序号不重复', async () => {
  const { events, backend } = await turn([{ run: 'a' }, { run: 'b' }, { run: 'c' }, '好了'], [rejected(), rejected(), ok()], { maxRuns: 2 })
  const ends = events.filter((e) => e.type === 'run_end')
  assert.deepEqual(ends.map((e) => e.not_counted ?? false), [true, true, false])
  assert.deepEqual(backend.indexes, [1, 2, 3])
})

test('静态拒绝的免费次数有上限，之后照常计入', async () => {
  const total = MAX_FREE_REJECTIONS + 2
  const script = [...Array.from({ length: total }, (_, i) => ({ run: `c${i}` })), '放弃']
  const { result, seen, backend } = await turn(script, Array.from({ length: total }, rejected), { maxRuns: 2 })
  assert.equal(result.runs, 2)
  assert.equal(backend.codes.length, total)
  const returns = seen.at(-1).messages.filter((m) => m.role === 'tool').map((m) => JSON.parse(m.content))
  assert.match(returns[0].note, /不计入运行次数/)
  assert.match(returns[MAX_FREE_REJECTIONS].note, /照常计入/)
  assert.equal(returns[MAX_FREE_REJECTIONS].runs_left, 1)
  assert.equal(returns.at(-1).runs_left, 0)
})

test('次数用完的判断只看计入的运行', async () => {
  const { result } = await turn([{ run: 'a' }, { run: 'b' }, '收尾'], [rejected(), ok()], { maxRuns: 1 })
  assert.equal(result.runs, 1)
  assert.deepEqual(result.versions, [1])
  assert.match(result.reply, /本轮已用完 1 次运行/)
})

test('节点任务失败：结束这一轮，错误原文给用户，已有版本不受影响', async () => {
  const { result, events } = await turn([{ run: 'a' }, '不会到这里'], [new ModelCodeFailed('建模节点执行失败：任务执行超过 300 秒，已终止')])
  assert.equal(result.error, '建模节点执行失败：任务执行超过 300 秒，已终止')
  assert.deepEqual(result.versions, [])
  assert.deepEqual(events.map((e) => e.type), ['run_start', 'run_end'])
  assert.equal(events[1].ok, false)
})

test('模型请求失败：给中文说明，不含地址和堆栈', async () => {
  const { KimiError } = await import('../../lib/kimi.js')
  const chat = async () => {
    throw new KimiError('Kimi 服务返回 HTTP 500：boom')
  }
  const result = await runTurn({ backend: fakeBackend([]), chat, text: 'x' })
  assert.equal(result.error, 'Kimi 服务返回 HTTP 500：boom')
  const unknown = await runTurn({ backend: fakeBackend([]), chat: async () => { throw new TypeError('secret path /a/b') }, text: 'x' })
  assert.equal(unknown.error, '建模过程出现内部错误（TypeError）')
})

test('模型请求次数超过上限：给出中文说明，说明已保存的版本', async () => {
  // 模型永远只调用工具，不收尾
  const script = [{ run: 'a' }]
  const { result, seen } = await turn(script, Array.from({ length: 40 }, () => ok()), { maxRuns: 100 })
  assert.equal(seen.length, REQUEST_LIMIT)
  assert.match(result.error, new RegExp(`请求次数达到上限（${REQUEST_LIMIT} 次）`))
  assert.match(result.error, /已保存的 v1/)
})

test('取消：向上传递，不转成错误说明', async () => {
  const controller = new AbortController()
  const { chat } = scriptedChat([{ run: 'a' }, '好了'])
  const backend = fakeBackend([ok()])
  backend.run = async () => {
    controller.abort()
    return ok()
  }
  await assert.rejects(runTurn({ backend, chat, text: 'x', signal: controller.signal }), RunCancelled)
})

test('模型参数不是 JSON、缺 code、工具名不存在：返回错误让模型改，不执行、不占次数', async () => {
  const calls = [
    { id: 'a', name: TOOL_NAME, arguments: '{"code": "part(' },
    { id: 'b', name: TOOL_NAME, arguments: '{}' },
    { id: 'c', name: 'bash', arguments: '{"cmd":"ls"}' },
  ]
  const { result, seen, backend } = await turn([{ calls }, '好了'], [])
  assert.equal(result.runs, 0)
  assert.equal(backend.codes.length, 0)
  const returns = seen[1].messages.filter((m) => m.role === 'tool').map((m) => JSON.parse(m.content))
  assert.equal(returns.length, 3)
  assert.ok(returns.every((r) => r.ok === false))
  assert.match(returns[0].error, /不是合法的 JSON/)
  assert.match(returns[1].error, /缺少 code/)
  assert.match(returns[2].error, /没有这个工具/)
})

test('多轮后历史里的预览图不累积：每次请求只带最近一次的图，更早的换成占位', async () => {
  const { seen } = await turn([{ run: 'a' }, { run: 'b' }, { run: 'c' }, '好了'], [ok(), ok(), ok()])
  const last = seen.at(-1).messages
  const previews = last.filter((m) => m.role === 'user' && Array.isArray(m.content) && m.content.some((c) => c.type === 'image_url'))
  assert.equal(previews.length, 1)
  assert.equal(last.filter((m) => m.content === PLACEHOLDER).length, 2)
})

test('英文思考草稿：后面接着工具调用的不发给页面、不进历史、也不再发回给模型；最后一段回复不拦', async () => {
  const draft = 'I need respond in Chinese likely. Should build a box with the given size then check the preview image.'
  const { result, events, seen } = await turn([{ text: draft, run: 'a' }, 'Done, the model is built.'], [ok()])
  const texts = events.filter((e) => e.type === 'text').map((e) => e.text)
  assert.deepEqual(texts, ['Done, the model is built.'])
  assert.equal(result.reply, 'Done, the model is built.')
  assert.equal(result.transcript, 'Done, the model is built.')
  const assistant = seen[1].messages.find((m) => m.role === 'assistant')
  assert.equal(assistant.content, '')
  assert.ok(assistant.tool_calls)
})

test('中文说明在工具调用之前：发给页面，记进 transcript', async () => {
  const { result, events } = await turn([{ text: '先用基本体搭出位置。', run: 'a' }, '建好了。'], [ok()])
  assert.deepEqual(events.filter((e) => e.type === 'text').map((e) => e.text), ['先用基本体搭出位置。', '建好了。'])
  assert.equal(result.transcript, '先用基本体搭出位置。\n\n建好了。')
  assert.equal(result.reply, '建好了。')
})

test('追问：当前版本代码进入系统提示，不进历史；变化清单与当前版本比对', async () => {
  const current = { Body: part([0, 0, 0], [20, 10, 10], 1000) }
  const history = [{ role: 'user', content: '做一个盒子' }, { role: 'assistant', content: '建好了。' }]
  const { seen, events } = await turn([{ run: 'b' }, '改好了'], [ok({ Body: part([0, 0, 0], [20, 10, 10], 2000) }, {})], {
    history, currentVersion: 3, currentCode: "part('Body', box(20,10,10))", currentParts: current, text: '再长一点',
  })
  const first = seen[0].messages
  assert.match(first[0].content, /当前版本代码（v3）/)
  assert.match(first[0].content, /box\(20,10,10\)/)
  assert.deepEqual(first.slice(1, 3), history)
  assert.equal(first.at(-1).content, '再长一点')
  assert.ok(!JSON.stringify(first.slice(1)).includes('box(20,10,10)'))
  assert.deepEqual(events.find((e) => e.type === 'version').changes.modified, { Body: { volume_pct: 100 } })
})

test('用量按请求累计', async () => {
  const { result } = await turn([{ run: 'a' }, '好了'], [ok()])
  assert.deepEqual(result.usage, { requests: 2, input_tokens: 20, output_tokens: 10 })
})
