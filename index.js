// 插件入口：注册 Kimi 侧的三个工具和五个 CAD Skill（skill 每次加载都重新读文件）。
// 不 import 任何 DSH 包，所以从 Git 或 link 安装都不需要构建。
//
// FreeCAD 工具不在这里：它们由 mcp/freecad-mcp 提供，经 cordis.patch.yml 里的 dsh-mcp-client 挂到 preset，
// 模型看到的名字是 mcp__freecad__cad_*。
//
// 配置（cordis.patch.yml 的 config，均可选）：
//   dataDir        任务记录目录，默认 <bundle>/data。绝对路径原样使用
//   kimiBaseUrl    Kimi 网关地址，优先于环境变量 llm_url（只接受 http/https）
//   kimiModel      Kimi 模型名，优先于环境变量 llm_model
//                  密钥只从环境变量 llm_key 读取，不放配置文件
//   clientOnly     预留：只让浏览器端加载，不注册工具和 skill

import { dirname, join, isAbsolute } from 'node:path'
import { fileURLToPath } from 'node:url'
import { setKimiOptions } from './lib/kimi.js'
import { makeSkillProvider, parseSkill } from './lib/skill-provider.js'
import { makeAnalyzeImage, makeConfirmDimensions, makeCreatePlan } from './lib/tools.js'

export { parseSkill }

export const name = 'ai-cad'
export const inject = ['tools']

const ROOT = dirname(fileURLToPath(import.meta.url))
const SKILLS_ROOT = join(ROOT, 'skills')

export function resolveDataDir(value) {
  return typeof value === 'string' && value.trim() && isAbsolute(value.trim()) ? value.trim() : join(ROOT, 'data')
}

export function apply(ctx, config = {}) {
  if (config.clientOnly === true) return
  setKimiOptions(config)
  const dataDir = resolveDataDir(config.dataDir)

  // 图片要经附件服务读取，服务没挂载时 cad_analyze_image 会明确报错
  let attachments
  ctx.inject(['attachments'], (inner) => {
    attachments = inner.get('attachments')
  })

  const getSessionId = (exec) => exec?.agent?.sessionId ?? exec?.sessionId
  ctx.tools.register(makeAnalyzeImage({ getAttachments: () => attachments, dataDir, getSessionId }))
  ctx.tools.register(makeConfirmDimensions({ dataDir }))
  ctx.tools.register(makeCreatePlan({ dataDir }))

  // 用 provider 注册：每次加载 skill 都重新读 SKILL.md，改了规则不用重启或重装
  ctx.inject(['skills'], (inner) => {
    inner.skills.registerProvider(() => makeSkillProvider(SKILLS_ROOT))
  })
}
