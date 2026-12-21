// 本轮对话里图片的处理。
//
// 工具返回里的预览图每次约几十 KB，一轮最多运行 12 次，全带上会撑爆输入。每次请求模型前，只保留最近一次预览图，
// 更早的换成占位文字（只作用于本轮内，不改入参）。
// 落库的历史不在这里处理：Node 侧每个任务只存每一轮的用户原话、原图附件 ID 和模型的最终回复（见 store.js），
// 建模代码、工具返回和预览图从来不进历史，所以不需要 deploy 分支里的 strip_for_storage。
// 当前版本的代码、零件和变化清单由系统提示提供，不依赖历史。

export const PREVIEW_MARK = '预览图'
export const PLACEHOLDER = '（较早一次运行的预览图已省略）'

/** 预览图跟在工具返回后面，是一条 user 消息：第一段文字以“预览图”开头，后面是若干图片 */
export function isPreviewMessage(message) {
  return (
    message?.role === 'user' &&
    Array.isArray(message.content) &&
    message.content.some((part) => part?.type === 'text' && typeof part.text === 'string' && part.text.startsWith(PREVIEW_MARK))
  )
}

/** 只保留最近一次预览图，更早的换成占位。返回新数组，不改入参 */
export function keepLatestPreview(messages) {
  let last = -1
  messages.forEach((m, i) => {
    if (isPreviewMessage(m)) last = i
  })
  return messages.map((m, i) => (i !== last && isPreviewMessage(m) ? { role: 'user', content: PLACEHOLDER } : m))
}

/** 构造预览图消息。previews 是 { 视角: Buffer }，按 order 的顺序取 */
export function previewMessage(previews, order, labels, imagePart) {
  const shown = order.filter((v) => previews[v])
  if (!shown.length) return null
  return {
    role: 'user',
    content: [
      { type: 'text', text: `${PREVIEW_MARK}，依次为：${shown.map((v) => labels[v]).join('、')}。` },
      ...shown.map((v) => imagePart('image/png', previews[v])),
    ],
  }
}
