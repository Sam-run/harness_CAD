// Kimi（OpenAI 兼容网关）客户端：只用 Node 内置 fetch，不引入依赖。
// 沿用 dsh-patent-3d 已验证的写法，并按本项目调整。
//
// 地址、模型名、密钥从环境变量读取（Harness 启动时会加载 ~/.dsh/.env），密钥不进配置文件、不进日志、不进错误信息。
// 变量名：llm_url、llm_model、llm_key。config/model.yaml 记录了这三个变量名与 KIMI_BASE_URL / KIMI_API_KEY / KIMI_MODEL_ID 的对应。
// 插件配置里的 kimiBaseUrl、kimiModel 优先于环境变量（见 setKimiOptions）。
// 这里不读取 Harness 当前会话的模型配置，Kimi 与会话模型完全解耦。

export const ENV_URL = 'llm_url'
export const ENV_MODEL = 'llm_model'
export const ENV_KEY = 'llm_key'
export const ENV_THINKING = 'ai_cad_thinking'

// 看图与结构分析：带图片，回答是一份 MechanicalScene JSON。关闭思考时通常数十秒，开启后明显更长
export const VISION_MAX_TOKENS = 8000
export const VISION_TIMEOUT_MS = 300_000
// CAD 规划：只读文本，回答是一份 CADPlan JSON
export const PLAN_MAX_TOKENS = 8000
export const PLAN_TIMEOUT_MS = 180_000
// 预览自评与修复：回答是一小段 JSON
export const REVIEW_MAX_TOKENS = 3000
export const REVIEW_TIMEOUT_MS = 180_000
// 未指定时的默认值
export const MODEL_MAX_TOKENS = VISION_MAX_TOKENS
export const MODEL_TIMEOUT_MS = VISION_TIMEOUT_MS
export class KimiConfigError extends Error {
  constructor(message) {
    super(message)
    this.name = 'KimiConfigError'
  }
}

// 调用失败。message 可以直接给模型和用户看：只含状态码和网关返回的简短错误，不含地址和密钥
export class KimiError extends Error {
  constructor(message, { truncated = false } = {}) {
    super(message)
    this.name = 'KimiError'
    this.truncated = truncated
  }
}

// 插件配置里的覆盖项。只接受 http(s) 地址和非空字符串，其余忽略，与 setMcpUrl 的处理一致
let urlOverride = ''
let modelOverride = ''
export function setKimiOptions({ kimiBaseUrl, kimiModel } = {}) {
  urlOverride = ''
  modelOverride = ''
  if (typeof kimiBaseUrl === 'string' && kimiBaseUrl.trim()) {
    try {
      const parsed = new URL(kimiBaseUrl.trim())
      if (parsed.protocol === 'http:' || parsed.protocol === 'https:') urlOverride = parsed.href
    } catch {
      // 地址无效：回退到环境变量
    }
  }
  if (typeof kimiModel === 'string' && kimiModel.trim()) modelOverride = kimiModel.trim()
}

// 读取连接配置。缺任一项就抛 KimiConfigError，列出缺的变量名（不含值）
export function kimiConfig(env = process.env) {
  const baseUrl = urlOverride || String(env[ENV_URL] ?? '').trim()
  const model = modelOverride || String(env[ENV_MODEL] ?? '').trim()
  const apiKey = String(env[ENV_KEY] ?? '').trim()
  const missing = []
  if (!baseUrl) missing.push(ENV_URL)
  if (!model) missing.push(ENV_MODEL)
  if (!apiKey) missing.push(ENV_KEY)
  if (missing.length) {
    throw new KimiConfigError(
      `缺少 Kimi 配置：${missing.join('、')}。请在启动 DeepSeek Harness 之前设置这些环境变量（密钥只从环境变量读取）`,
    )
  }
  return { baseUrl, model, apiKey }
}

// 是否开启深度思考。默认关闭，只有显式设为 enabled 才开启
export function thinkingEnabled(env = process.env) {
  return String(env[ENV_THINKING] ?? '').trim().toLowerCase() === 'enabled'
}

function chatUrl(baseUrl) {
  return `${baseUrl.replace(/\/+$/, '')}/chat/completions`
}

// 把附图转成 OpenAI 的 image_url 内容块（data URI）
export function imagePart(mediaType, data) {
  return { type: 'image_url', image_url: { url: `data:${mediaType};base64,${Buffer.from(data).toString('base64')}` } }
}

function combine(a, b) {
  if (!b) return a
  if (!a) return b
  return AbortSignal.any([a, b])
}

// 网关错误体里取一句简短说明，最多 200 字，避免把整段响应带进错误信息
function briefError(text) {
  try {
    const body = JSON.parse(text)
    const message = body?.error?.message ?? body?.message ?? body?.error
    if (typeof message === 'string' && message) return message.slice(0, 200)
  } catch {
    // 不是 JSON
  }
  return String(text ?? '').replace(/\s+/g, ' ').trim().slice(0, 200)
}

// 网络层重试：只重试“请求很可能没有被处理”的失败，让一次网关抖动不会废掉两三分钟的规划。
// 可重试：连接失败、429（限流）、502、503、504。不重试：超时（已经等满了整个时限，再来一次只会更久）、
// 其他 4xx（密钥、参数有误，重试没用）、500（网关内部错误，重试多半同样失败且可能重复计费）、用户取消。
export const RETRY_STATUSES = new Set([429, 502, 503, 504])
export const MAX_NETWORK_RETRIES = 1
export const RETRY_BASE_DELAY_MS = 2000
export const RETRY_MAX_DELAY_MS = 15_000

// 等待 ms 毫秒，用户取消时立即结束（返回 false）
function pause(ms, signal) {
  if (signal?.aborted) return Promise.resolve(false)
  return new Promise((resolve) => {
    const done = (value) => {
      clearTimeout(timer)
      signal?.removeEventListener('abort', onAbort)
      resolve(value)
    }
    const onAbort = () => done(false)
    const timer = setTimeout(() => done(true), ms)
    signal?.addEventListener('abort', onAbort, { once: true })
  })
}

// 网关用 Retry-After（秒）告诉我们等多久；没有就指数退避。都限制在上限内，避免一次等太久
export function retryDelayMs(response, attempt, { baseMs = RETRY_BASE_DELAY_MS, maxMs = RETRY_MAX_DELAY_MS } = {}) {
  // 没有这个头时 get 返回 null，而 Number(null) 是 0：必须先排除，否则会被当成“等 0 秒”，退避形同虚设
  const raw = response?.headers?.get?.('retry-after')
  const header = typeof raw === 'string' && raw.trim() !== '' ? Number(raw) : Number.NaN
  const wanted = Number.isFinite(header) && header >= 0 ? header * 1000 : baseMs * 2 ** attempt
  return Math.min(wanted, maxMs)
}

// 发一次对话请求，返回 { text, toolCalls, message, finishReason, truncated, usage }。
// messages 用 OpenAI 的格式：system / user / assistant / tool，content 可以是字符串或内容块数组（文字、image_url）。
// 传了 tools 时，模型可以返回 tool_calls：toolCalls 是 [{ id, name, arguments（原始字符串）}]，text 可以为空；
// message 是模型这一条回复的原样内容（role、content、tool_calls），调用方原样追加进下一次请求的 messages。
// 没传 tools 时行为和原来一样：没有文字内容就抛错。
// options: maxTokens、timeoutMs、thinking（true 才开启思考）、temperature（不传则不发送）、tools、signal、fetchImpl、env、
//          retries（网络层重试次数，默认 1）、retryBaseMs（退避基数，测试里设小）
export async function chat(messages, options = {}) {
  const {
    maxTokens = MODEL_MAX_TOKENS,
    timeoutMs = MODEL_TIMEOUT_MS,
    thinking = false,
    temperature,
    tools,
    signal,
    fetchImpl = globalThis.fetch,
    env = process.env,
    retries = MAX_NETWORK_RETRIES,
    retryBaseMs = RETRY_BASE_DELAY_MS,
  } = options
  const { baseUrl, model, apiKey } = kimiConfig(env)

  // 这个网关实测可用的是 max_completion_tokens（不是 max_tokens）
  const body = { model, messages, max_completion_tokens: maxTokens, stream: false }
  // 部分 Kimi 模型只接受固定的 temperature，发其他值会被网关拒绝，所以只在调用方显式传入时才发送
  if (typeof temperature === 'number') body.temperature = temperature
  // 推理模型默认长时间思考，关闭后响应明显更快
  if (!thinking) body.thinking = { type: 'disabled' }
  if (Array.isArray(tools) && tools.length) {
    body.tools = tools.map((t) => ({ type: 'function', function: { name: t.name, description: t.description, parameters: t.parameters } }))
    body.tool_choice = 'auto'
  }
  const payload = JSON.stringify(body)

  // 每次尝试各有完整的超时：重试不能挤占第一次的时限，否则一次慢请求之后的重试会立刻超时
  let response
  let raw = ''
  for (let attempt = 0; ; attempt += 1) {
    const retriesLeft = attempt < retries
    let wait // 要重试时的退避时间（毫秒），不重试为 undefined
    try {
      response = await fetchImpl(chatUrl(baseUrl), {
        method: 'POST',
        headers: { 'content-type': 'application/json', authorization: `Bearer ${apiKey}` },
        body: payload,
        signal: combine(AbortSignal.timeout(timeoutMs), signal),
      })
    } catch (error) {
      if (signal?.aborted) throw new KimiError('请求已取消')
      if (error?.name === 'TimeoutError') throw new KimiError(`Kimi 响应超时（${Math.round(timeoutMs / 1000)} 秒）`)
      if (!retriesLeft) throw new KimiError('Kimi 服务连接失败，请稍后重试')
      wait = retryDelayMs(undefined, attempt, { baseMs: retryBaseMs })
    }
    if (wait === undefined) {
      raw = await response.text().catch(() => '')
      if (signal?.aborted) throw new KimiError('请求已取消')
      if (response.ok || !RETRY_STATUSES.has(response.status) || !retriesLeft) break
      wait = retryDelayMs(response, attempt, { baseMs: retryBaseMs })
    }
    // 退避期间用户取消：立即结束，不再发请求，也不把上一次的 5xx 当成最终结果转述
    if (!(await pause(wait, signal))) throw new KimiError('请求已取消')
  }
  if (!response.ok) {
    const reason = briefError(raw)
    throw new KimiError(`Kimi 服务返回 HTTP ${response.status}${reason ? `：${reason}` : ''}`)
  }

  let data
  try {
    data = JSON.parse(raw)
  } catch {
    throw new KimiError('Kimi 服务返回的内容不是 JSON')
  }
  const choice = data?.choices?.[0]
  const text = typeof choice?.message?.content === 'string' ? choice.message.content : ''
  const finishReason = choice?.finish_reason ?? ''
  const toolCalls = (Array.isArray(choice?.message?.tool_calls) ? choice.message.tool_calls : [])
    .filter((c) => c?.function && typeof c.function.name === 'string')
    .map((c, i) => ({ id: typeof c.id === 'string' && c.id ? c.id : `call-${i}`, name: c.function.name, arguments: typeof c.function.arguments === 'string' ? c.function.arguments : '' }))
  if (!text.trim() && toolCalls.length === 0) {
    // 回答在输出任何内容前就用完了长度上限（常见于思考占满）
    if (finishReason === 'length') {
      throw new KimiError('Kimi 的回答超出长度上限，没有生成内容，请重试；如果反复出现，请缩小任务范围', { truncated: true })
    }
    throw new KimiError('Kimi 没有返回内容')
  }
  const usage = {
    input_tokens: Number(data?.usage?.prompt_tokens ?? 0) || 0,
    output_tokens: Number(data?.usage?.completion_tokens ?? 0) || 0,
  }
  // 原样带回 tool_calls 的 id，下一次请求里的 tool 消息要用同一个 id 对应
  const message = {
    role: 'assistant',
    content: text,
    ...(toolCalls.length ? { tool_calls: toolCalls.map((c) => ({ id: c.id, type: 'function', function: { name: c.name, arguments: c.arguments } })) } : {}),
  }
  return { text, toolCalls, message, finishReason, truncated: finishReason === 'length', usage }
}
