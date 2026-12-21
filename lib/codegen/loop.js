// 一轮对话：Kimi 看图写 FreeCAD 代码，通过 run_freecad 工具运行，看返回的零件数据和预览图再改，直到结束。
//
// 对应 deploy 分支的 app/agent/{runner,tools}.py，规则保持一致：
//   - 每轮最多运行 MAX_RUNS_PER_TURN 次；被静态检查拒绝（一行都没运行）的前 MAX_FREE_REJECTIONS 次不计入
//   - 工具返回带 runs_left，剩 1 次和 0 次时附提醒
//   - 同一轮多次成功运行只留最后一次作为一个版本；给模型看的变化清单相对上一次运行，落库的相对本轮开始时的当前版本
//   - 英文思考草稿（网关把思考写进正文）不发给页面、不进历史
//   - 只保留最近一次预览图
// 这里不碰文件系统和网络：Kimi 调用（chat）和节点（backend）都由调用方传入，测试用假的。
//
// backend 接口：
//   run(code, attempt)   在节点上运行代码。返回 { result, previews }，result 是 script_runner 的结果字典，
//                        previews 是 { 视角: Buffer }。节点任务本身失败抛 ModelCodeFailed
//   saveVersion({ code, outcome, changes, replace })  把成功的运行落成一个版本，replace 不为空时覆盖这个版本号。返回 { version }

import { chat as kimiChat, thinkingEnabled, imagePart, KimiError, KimiConfigError } from '../kimi.js'
import { systemPrompt, MAX_RUNS_PER_TURN } from './prompt.js'
import { computeChanges, describeChanges, changedCount, solidCountNotices } from './changes.js'
import { looksLikeDraft } from './draft.js'
import { keepLatestPreview, previewMessage } from './history.js'

// N 次运行至少要 N+1 次模型请求（每次运行一次调用，最后一次收尾）。多出来的是余量：
// 工具参数不合格时的重试、次数用完后模型又去调用工具被拒绝、静态拒绝（最多 MAX_FREE_REJECTIONS 次不计运行次数），
// 这些都占请求但不占运行次数。跟着运行次数走，免得只改一边
export const REQUEST_LIMIT = MAX_RUNS_PER_TURN * 3
export const MAX_TOKENS = 12000
export const MODEL_TIMEOUT_MS = 300_000

// 被静态检查拒绝（代码一行都没运行）的调用，本轮前几次不占运行次数。超过这个数之后照常计数，
// 模型反复写同样的违规代码时不会无限免费重试
export const MAX_FREE_REJECTIONS = 3
export const REJECTED_NOTE = '这次代码被静态检查拒绝，一行都没有运行，不计入运行次数。按 error 里列出的问题和可用名字改好后再提交。'
export const REJECTED_COUNTED_NOTE = `这次代码被静态检查拒绝，没有运行。本轮已有 ${MAX_FREE_REJECTIONS} 次这样的拒绝不计次数，这次起照常计入运行次数，请对照 error 里的可用名字一次改对。`

// 返回给模型的预览视角顺序
export const VIEW_ORDER = ['front', 'iso']
export const VIEW_LABELS = { front: '正视图（front）', iso: '斜视图（iso）', top: '俯视图（top）' }
// 扁平模型（户型、底板）：节点多出一张俯视图 top。这时正视图只是一条细带，换成 top 加 iso
export const FLAT_VIEW_ORDER = ['top', 'iso']

/** 给模型看哪几张预览。节点判断模型扁平时才会产出 top，所以有 top 就按扁平模型处理，没有就保持原来的正视加斜视 */
export function viewsForModel(previews) {
  return previews?.top ? FLAT_VIEW_ORDER : VIEW_ORDER
}

export const TOOL_NAME = 'run_freecad'
export const RUN_TOOL = {
  name: TOOL_NAME,
  description: '运行一份完整的 FreeCAD 建模代码。返回每个零件的实测尺寸、零件连接情况、导出结果和与上一版的变化清单，成功时附预览图。',
  parameters: {
    type: 'object',
    properties: { code: { type: 'string', description: '完整的 FreeCAD Python 建模代码，每次都从头执行整份代码' } },
    required: ['code'],
    additionalProperties: false,
  },
}

/** 节点任务本身失败（不是模型代码的错）。message 可以直接展示给用户，会结束这一轮 */
export class ModelCodeFailed extends Error {
  constructor(message) {
    super(message)
    this.name = 'ModelCodeFailed'
  }
}

/** 用户取消。向上传递，不转成错误说明 */
export class RunCancelled extends Error {
  constructor(message = '已取消') {
    super(message)
    this.name = 'RunCancelled'
  }
}

class LoopLimit extends Error {}

// ---------------------------------------------------------------- 工具返回的整理

function summarizePart(p) {
  const out = { size: p.size, min: p.min, max: p.max, volume_mm3: p.volume_mm3 }
  if ((p.solids ?? 1) > 1) {
    out.solids = p.solids
    if (p.solid_gaps?.length) out.solid_gaps = p.solid_gaps // 各小块到最大一块的距离和位置，节点算的
  }
  const aligned = [...p.size].sort((a, b) => b - a)
  const oriented = p.oriented_size
  if (oriented && aligned.some((a, i) => oriented[i] > 0 && Math.abs(a - oriented[i]) / oriented[i] > 0.02)) out.oriented_size = oriented
  return out
}

/** 在返回给模型的结果里写上本轮还剩几次运行。快用完时附一句提醒，免得模型在最后一次做大改、改坏了又没机会修 */
function withRunsLeft(payload, deps) {
  const left = Math.max(deps.maxRuns - deps.runs, 0)
  payload.runs_left = left
  if (left === 0) payload.runs_hint = '本轮运行次数已用完，不能再运行。请直接结束，说明做到了哪些、还有哪些没改到。'
  else if (left === 1) payload.runs_hint = '本轮只剩最后 1 次运行。只做有把握的小改动；已有版本可用时也可以直接结束。'
  return payload
}

/** 次数用完后再调用时的回复。写明本轮有没有保存版本，免得模型误说“无法生成可下载的模型” */
function refusal(deps) {
  const saved = deps.versions.length
    ? `本轮最后一次成功运行的结果已保存为 v${deps.versions.at(-1)}，用户可以直接下载。`
    : '本轮没有成功的运行，没有生成新版本。'
  return `这一轮已经运行了 ${deps.maxRuns} 次，不能再运行。${saved}请直接结束，说明做到了哪些、还有哪些没改到。`
}

/** 成功运行返回给模型的事实。previousParts 是用来比实体块数的上一次运行（或当前版本）的零件 */
export function toolPayload(result, changes, version, previousParts) {
  const conn = result.connectivity ?? { groups: [], isolated: [], unchecked: [] }
  const payload = {
    ok: true,
    version,
    parts: Object.fromEntries(Object.entries(result.parts).map(([n, p]) => [n, summarizePart(p)])),
    connected_groups: conn.groups,
    isolated_parts: conn.isolated,
    exports: Object.fromEntries(Object.entries(result.exports ?? {}).map(([k, v]) => [k, v?.ok])),
    changes: describeChanges(changes),
    stdout: result.stdout ?? '',
  }
  if (conn.unchecked?.length) {
    // 连通性检查超出时间预算时，这些零件和别的零件是否相接没有算完。不说明的话，模型会把它们当成悬空去改代码
    payload.unchecked_parts = conn.unchecked
    payload.unchecked_note = '零件太多或太复杂，这些零件的连接没有检查完，不代表悬空，不需要为此改代码。'
  }
  // 运行时自动调整过的地方（比如扫掠截面被缩小），模型要知道，才不会误以为尺寸原样生效；再加上实体块数的变化
  const notices = [...(result.notices ?? []), ...solidCountNotices(previousParts, result.parts)]
  if (notices.length) payload.notices = notices
  if (result.preview_error) payload.preview_error = result.preview_error
  return payload
}

// ---------------------------------------------------------------- 一次 run_freecad 调用

const seconds = (since) => Math.round((Date.now() - since) / 100) / 10

async function runFreecad(deps, code, callId) {
  if (deps.runs >= deps.maxRuns) {
    // 不计入运行次数，也不发页面事件：没有真的运行
    return { content: JSON.stringify({ ok: false, error: refusal(deps), runs_left: 0 }) }
  }
  deps.runs += 1
  deps.attempts += 1
  // 先按计入处理；若是不计次的静态拒绝，结果事件里会标出，页面不显示这个编号
  deps.emit({ type: 'run_start', call_id: callId, n: deps.runs, code })
  const started = Date.now()
  let outcome
  try {
    outcome = await deps.backend.run(code, deps.attempts)
  } catch (error) {
    deps.emit({ type: 'run_end', call_id: callId, ok: false, error: { type: 'NodeError', message: error?.message ?? '' }, elapsed_s: seconds(started) })
    throw error
  }
  const { result } = outcome
  if (!result?.ok) {
    const err = result?.error ?? {}
    let note
    let notCounted = false
    if (err.type === 'ScriptRejected') {
      if (deps.freeRejections < MAX_FREE_REJECTIONS) {
        deps.freeRejections += 1
        deps.runs -= 1 // 代码没有运行，把上面预先加的一次还回去
        notCounted = true
        note = REJECTED_NOTE
      } else {
        note = REJECTED_COUNTED_NOTE
      }
    }
    deps.emit({ type: 'run_end', call_id: callId, ok: false, not_counted: notCounted, error: err, elapsed_s: seconds(started) })
    const payload = { ok: false, error: err, stdout: result?.stdout ?? '' }
    if (note) payload.note = note
    return { content: JSON.stringify(withRunsLeft(payload, deps)) }
  }

  // 给模型看的是相对上一次运行的变化，便于判断刚才这次改动的效果；落库和给页面的是相对本轮开始时当前版本的变化，
  // 因为一轮只留最后一次成功的结果作为一个版本，用户关心的是这一版相对他之前看到的那一版改了什么
  const baseline = deps.lastParts ?? deps.previousParts
  const changes = computeChanges(baseline, result.parts)
  const stored = computeChanges(deps.previousParts, result.parts)
  const saved = await deps.backend.saveVersion({ code, outcome, changes: stored, replace: deps.versions.at(-1) ?? null })
  if (!deps.versions.includes(saved.version)) deps.versions.push(saved.version)
  deps.lastParts = result.parts
  deps.emit({
    type: 'run_end', call_id: callId, ok: true, elapsed_s: seconds(started),
    summary: { parts: Object.keys(result.parts).length, isolated: result.connectivity?.isolated ?? [], version: saved.version, changed: changedCount(changes) },
  })
  deps.emit({ type: 'version', version: saved.version, parts: result.parts, changes: stored })

  const payload = withRunsLeft(toolPayload(result, changes, saved.version, baseline), deps)
  return { content: JSON.stringify(payload), preview: previewMessage(outcome.previews ?? {}, viewsForModel(outcome.previews), VIEW_LABELS, imagePart) }
}

// ---------------------------------------------------------------- 一轮对话

/** 用户消息：文字加图片。images 是 loadImages 的返回（[{ part }]，part 是 image_url 内容块） */
export function userMessage(text, images = []) {
  if (!images.length) return { role: 'user', content: text }
  return { role: 'user', content: [...(text ? [{ type: 'text', text }] : []), ...images.map((i) => i.part)] }
}

export function requestLimitMessage(versions) {
  const saved = versions.length ? `本轮已保存的 v${versions.at(-1)} 不受影响，可以直接下载。` : '本轮没有生成新版本。'
  return `这一轮的模型请求次数达到上限（${REQUEST_LIMIT} 次），已停止。${saved}可以再发一次消息继续。`
}

/** 运行次数用完时追加在回复末尾的固定说明：这一轮留下了哪个版本、怎么继续 */
export function runsExhaustedNote(maxRuns, versions, currentVersion) {
  if (versions.length) return `本轮已用完 ${maxRuns} 次运行。最新结果已保存为 v${versions.at(-1)}，可以直接下载；想继续调整，回复“继续”或说明要改的地方。`
  const kept = currentVersion != null ? `当前仍是 v${currentVersion}` : '还没有可下载的模型'
  return `本轮已用完 ${maxRuns} 次运行，都没有成功，没有生成新版本，${kept}。可以回复“继续”让我接着改，或换个说法描述要改的地方。`
}

/**
 * 运行一轮对话。失败（模型错误、节点失败）时不抛异常，返回带 error 的结果，已产出的版本不受影响。取消（RunCancelled）向上传递。
 * history 是之前各轮的 OpenAI 消息（用户原话和原图、模型说过的话），不含工具调用。
 * 返回 { reply（给用户的最后一段话）, transcript（这一轮模型说过的所有非草稿文字，存进历史）, versions, runs, error, usage }
 */
export async function runTurn({
  backend, text, images = [], history = [], currentVersion = null, currentCode = null, currentParts = null,
  maxRuns = MAX_RUNS_PER_TURN, signal, emit = () => {}, chat = kimiChat, chatOptions = {},
}) {
  const deps = { backend, emit, previousParts: currentParts, maxRuns, runs: 0, attempts: 0, freeRejections: 0, versions: [], lastParts: null }
  const messages = [
    { role: 'system', content: systemPrompt(currentVersion, currentCode, { maxRuns }) },
    ...history,
    userMessage(text, images),
  ]
  const out = { reply: '', transcript: '', versions: [], runs: 0, error: null, usage: { requests: 0, input_tokens: 0, output_tokens: 0 } }
  const pieces = []
  try {
    for (let requests = 0; ; requests += 1) {
      if (signal?.aborted) throw new RunCancelled()
      if (requests >= REQUEST_LIMIT) throw new LoopLimit(requestLimitMessage(deps.versions))
      const response = await chat(keepLatestPreview(messages), {
        tools: [RUN_TOOL], maxTokens: MAX_TOKENS, timeoutMs: MODEL_TIMEOUT_MS, thinking: thinkingEnabled(), signal, ...chatOptions,
      })
      out.usage.requests += 1
      out.usage.input_tokens += response.usage?.input_tokens ?? 0
      out.usage.output_tokens += response.usage?.output_tokens ?? 0
      const calls = response.toolCalls ?? []
      const said = response.text ?? ''
      // 后面还接着工具调用的文字，开头是英文思考草稿的丢掉（不发给页面、不进历史、也不再发回给模型）；
      // 最后一段是给用户的回复，即使是英文也要让用户看到
      const draft = calls.length > 0 && looksLikeDraft(said)
      messages.push(draft ? { ...response.message, content: '' } : response.message)
      if (said.trim() && !draft) {
        pieces.push(said.trim())
        emit({ type: 'text', text: said })
      }
      if (calls.length === 0) {
        out.reply = said.trim()
        break
      }
      const previews = []
      for (const call of calls) {
        const reply = await answerCall(deps, call)
        messages.push({ role: 'tool', tool_call_id: call.id, content: reply.content })
        if (reply.preview) previews.push(reply.preview)
      }
      // 预览图是一条 user 消息，必须放在这一批工具返回之后：assistant 的 tool_calls 后面要紧跟对应的 tool 消息
      messages.push(...previews)
    }
  } catch (error) {
    if (error instanceof RunCancelled || signal?.aborted) throw error instanceof RunCancelled ? error : new RunCancelled()
    if (error instanceof ModelCodeFailed || error instanceof KimiError || error instanceof KimiConfigError || error instanceof LoopLimit) out.error = error.message
    else out.error = `建模过程出现内部错误（${error?.name ?? 'Error'}）`
  }
  out.versions = [...deps.versions]
  out.runs = deps.runs
  out.transcript = pieces.join('\n\n')
  if (!out.error && deps.runs >= deps.maxRuns) {
    // 次数用完时模型的收尾说法不可靠（曾说“无法生成可下载模型”，其实已有版本），由这里补一句固定说明
    const note = runsExhaustedNote(deps.maxRuns, deps.versions, currentVersion)
    const delta = out.reply ? `\n\n${note}` : note
    out.reply += delta
    out.transcript += out.transcript ? `\n\n${note}` : note
    emit({ type: 'text', text: delta })
  }
  return out
}

/** 处理模型的一次工具调用，返回要放进 tool 消息的内容。参数不合格也只是一条错误返回，让模型改 */
async function answerCall(deps, call) {
  const fail = (error) => ({ content: JSON.stringify({ ok: false, error }) })
  if (call.name !== TOOL_NAME) return fail(`没有这个工具：${String(call.name).slice(0, 40)}。只有 ${TOOL_NAME}`)
  let args
  try {
    args = JSON.parse(call.arguments || '{}')
  } catch {
    return fail('参数不是合法的 JSON，可能是代码太长被截断了。请重新提交完整的 code 字符串')
  }
  if (typeof args?.code !== 'string' || !args.code.trim()) return fail('参数里缺少 code，需要一份完整的建模代码字符串')
  return runFreecad(deps, args.code, call.id)
}
