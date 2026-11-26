// 把模型传来的附件 ID 变成 Kimi 能收的图片内容块。
//
// 模型在对话里看到的是 `Image "name" (sha256:...)`，MCP 工具拿不到字节，所以由本 bundle 的 Node 侧读取。
// 读取方式：attachments.imageHostPath(ref) 只依赖 attachmentId 推出对象路径，读出字节后自己核对 sha256，
// 再从文件头识别格式。这样模型只需要传 ID，不必知道宽高和字节数。

import { readFile } from 'node:fs/promises'
import { createHash } from 'node:crypto'
import { imagePart } from './kimi.js'

const ID_PATTERN = /^sha256:([a-f0-9]{64})$/
export const MAX_IMAGES = 6
// 单张图片读入内存的上限。附件服务入库时已规范化到约 4 MiB，这里留出余量
export const MAX_IMAGE_BYTES = 12 * 1024 * 1024

export class ImageError extends Error {
  constructor(message) {
    super(message)
    this.name = 'ImageError'
  }
}

// 从文件头识别格式，不信任扩展名和声明
export function sniffMediaType(bytes) {
  const b = bytes
  if (b.length >= 8 && b[0] === 0x89 && b[1] === 0x50 && b[2] === 0x4e && b[3] === 0x47) return 'image/png'
  if (b.length >= 3 && b[0] === 0xff && b[1] === 0xd8 && b[2] === 0xff) return 'image/jpeg'
  if (b.length >= 12 && b.toString('latin1', 0, 4) === 'RIFF' && b.toString('latin1', 8, 12) === 'WEBP') return 'image/webp'
  if (b.length >= 6 && (b.toString('latin1', 0, 6) === 'GIF87a' || b.toString('latin1', 0, 6) === 'GIF89a')) return 'image/gif'
  return undefined
}

/**
 * 读取附件并转成 Kimi 的 image_url 内容块。
 * ids: 附件 ID 数组。attachments: 附件服务（需要 imageHostPath）。
 * 返回 [{ id, mediaType, bytes, part }]。任何一张失败都整体失败，不静默跳过，避免只分析了部分图片。
 */
export async function loadImages(ids, attachments) {
  if (!Array.isArray(ids) || ids.length === 0) return []
  if (ids.length > MAX_IMAGES) throw new ImageError(`一次最多分析 ${MAX_IMAGES} 张图片，收到 ${ids.length} 张`)
  if (attachments === undefined || typeof attachments.imageHostPath !== 'function') {
    throw new ImageError('附件服务未挂载，无法读取图片。请确认已启用图片附件')
  }
  const seen = new Set()
  const loaded = []
  for (const id of ids) {
    const match = typeof id === 'string' ? ID_PATTERN.exec(id) : null
    if (!match) throw new ImageError(`附件 ID 格式不对：${String(id).slice(0, 80)}。应为对话里 Image 描述中的 sha256:<64 位十六进制>`)
    if (seen.has(id)) continue
    seen.add(id)
    let path
    try {
      path = attachments.imageHostPath({ attachmentId: id })
    } catch {
      throw new ImageError(`附件 ${id.slice(0, 15)}… 的引用无效`)
    }
    if (typeof path !== 'string') throw new ImageError('当前附件后端不是本地文件存储，无法读取图片')
    let data
    try {
      data = await readFile(path)
    } catch (error) {
      if (error?.code === 'ENOENT') throw new ImageError(`没有找到附件 ${id.slice(0, 15)}…，请确认图片已上传到当前会话`)
      throw new ImageError(`读取附件 ${id.slice(0, 15)}… 失败`)
    }
    if (data.byteLength > MAX_IMAGE_BYTES) throw new ImageError(`附件 ${id.slice(0, 15)}… 超过 ${MAX_IMAGE_BYTES / 1024 / 1024} MB`)
    if (createHash('sha256').update(data).digest('hex') !== match[1]) throw new ImageError(`附件 ${id.slice(0, 15)}… 校验失败，文件已损坏`)
    const mediaType = sniffMediaType(data)
    if (mediaType === undefined) throw new ImageError(`附件 ${id.slice(0, 15)}… 不是支持的图片格式`)
    loaded.push({ id, mediaType, bytes: data.byteLength, part: imagePart(mediaType, data) })
  }
  return loaded
}
