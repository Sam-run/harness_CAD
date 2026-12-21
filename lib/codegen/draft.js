// 模型把英文思考草稿写进正文时的识别。
//
// 线上出现过：关了思考（thinking: disabled），Moonshot 网关偶尔仍把思考内容放进 content，
// 页面收到几万字的英文（"I need respond in Chinese likely. Should build ..."），还被存进了对话历史。
// 分不清这段文字是思考还是回复，只能按内容判断：开头一小段里没有中文、英文字母很多，就当作草稿。
//
// 只处理“后面还有内容”的文字（后面接着工具调用）：最后一段是给用户的回复，即使是英文也要让用户看到。
// 这里不流式输出，所以不需要 deploy 分支里的 TextGate，只保留判断函数。
// 没有在真实模型上复现过这种泄漏，规则来自线上两轮样本，只有单元测试。

export const HEAD_CHARS = 80 // 只看开头这么多字符
export const MIN_LETTERS = 40 // 开头里至少这么多英文字母才算草稿，免得把代码、数字当成草稿
const CJK = /[一-鿿]/

/** 开头 HEAD_CHARS 个字符里没有中文，且英文字母不少于 MIN_LETTERS 个 */
export function looksLikeDraft(text) {
  const head = String(text ?? '').slice(0, HEAD_CHARS)
  if (CJK.test(head)) return false
  let letters = 0
  for (const c of head.toLowerCase()) if (c >= 'a' && c <= 'z') letters += 1
  return letters >= MIN_LETTERS
}
