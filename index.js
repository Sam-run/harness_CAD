// 插件入口：注册三个工具，建模由 cad_build_model 在里面完成。
// 不 import 任何 DSH 包，所以从 Git 或 link 安装都不需要构建。
//
// 一轮建模：cad_build_model 调 Kimi 看图写 FreeCAD 脚本，经任务队列交给本机的 FreeCAD 执行器运行，
// 按运行结果让 Kimi 修改，直到出模型。执行器（mcp/freecad-mcp/worker.py）由本插件自己拉起，
// 只依赖 Python 标准库和本机 FreeCAD；模型写出的代码以当前用户的权限在本机运行
// （静态检查只拦截误用，不是安全边界）。
//
// 配置（cordis.patch.yml 的 config，均可选）：
//   dataDir        任务记录目录，默认 ~/.dsh/ai-cad（不放在安装目录里，升级和只读安装都不影响）。绝对路径原样使用
//   freecadDataDir FreeCAD 执行器的数据根目录，默认 ~/.dsh/ai-cad/freecad，也可用环境变量 AICAD_DATA_DIR。绝对路径。
//                  模型文件和预览图都在它的 models/ 下，结果页清单里是它们的绝对路径
//   kimiBaseUrl    Kimi 网关地址，优先于环境变量 llm_url（只接受 http/https）
//   kimiModel      Kimi 模型名，优先于环境变量 llm_model
//                  密钥只从环境变量 llm_key 读取，不放配置文件，也不会传给 FreeCAD 执行器
//   clientOnly     只让浏览器端（右侧“AI CAD 结果”页、对话里的任务卡片）加载，不注册工具。
//                  浏览器端只会从主 Loader 的条目里被发现，嵌在 preset 里的条目扫描不到，
//                  所以 cordis.patch.yml 另外插一行全局的 clientOnly 条目；工具仍然只挂在 preset 里

import { dirname, isAbsolute } from 'node:path'
import { fileURLToPath } from 'node:url'
import { setKimiOptions } from './lib/kimi.js'
import { makeBuildModel, makeJobStatus, makeListJobs } from './lib/codegen/tools.js'
import { recoverInterrupted } from './lib/codegen/service.js'
import { stopExecutors } from './lib/codegen/executor.js'
import { defaultBaseDir, resolveFreecadDir } from './lib/freecad-store.js'

export const name = 'ai-cad'
export const inject = ['tools']

const ROOT = dirname(fileURLToPath(import.meta.url))

export function resolveDataDir(value, home) {
  return typeof value === 'string' && value.trim() && isAbsolute(value.trim()) ? value.trim() : defaultBaseDir(home)
}

export function apply(ctx, config = {}) {
  if (config.clientOnly === true) return
  setKimiOptions(config)
  const dataDir = resolveDataDir(config.dataDir)
  const fcDir = resolveFreecadDir(config.freecadDataDir)

  // 图片要经附件服务读取，服务没挂载时 cad_build_model 会明确报错
  let attachments
  ctx.inject(['attachments'], (inner) => {
    attachments = inner.get('attachments')
  })

  const getSessionId = (exec) => exec?.agent?.sessionId ?? exec?.sessionId
  ctx.tools.register(makeBuildModel({ getAttachments: () => attachments, dataDir, fcDir, root: ROOT, getSessionId }))
  ctx.tools.register(makeJobStatus({ dataDir, fcDir }))
  ctx.tools.register(makeListJobs({ dataDir }))

  // 上次 Harness 退出时还在建模的任务：改成失败，页面和追问都不再卡在“建模中”
  recoverInterrupted(dataDir, fcDir).catch(() => {})
  ctx.on?.('dispose', () => stopExecutors())
}
