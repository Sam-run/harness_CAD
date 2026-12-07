// 插件入口：注册 Kimi 侧的工具和五个 CAD Skill（skill 每次加载都重新读文件）。
// 不 import 任何 DSH 包，所以从 Git 或 link 安装都不需要构建。
//
// FreeCAD 工具不在这里：它们由 mcp/freecad-mcp 提供，经 cordis.patch.yml 里的 dsh-mcp-client 挂到 preset，
// 模型看到的名字是 mcp__freecad__cad_*。
//
// 配置（cordis.patch.yml 的 config，均可选）：
//   dataDir        任务记录目录，默认 <bundle>/data。绝对路径原样使用
//   freecadDataDir FreeCAD MCP 的数据根目录（与 MCP 的 AICAD_DATA_DIR 一致），默认 <bundle>/data/freecad。绝对路径。
//                  不一致时 Node 读进度前会核对 MCP 登记的目录，对不上就报告 monitoring=false，不会静默读错
//                  Node 侧只读它的 jobs/ 来获知执行进度
//   syncIntervalMs 后台同步执行进度的间隔，默认 5000，0 关闭（工具调用时仍会同步）
//   kimiBaseUrl    Kimi 网关地址，优先于环境变量 llm_url（只接受 http/https）
//   kimiModel      Kimi 模型名，优先于环境变量 llm_model
//                  密钥只从环境变量 llm_key 读取，不放配置文件
//   clientOnly     只让浏览器端（右侧“AI CAD 结果”页、cad_job_status 卡片）加载，不注册工具和 skill。
//                  浏览器端只会从主 Loader 的条目里被发现，嵌在 preset 里的条目扫描不到，
//                  所以 cordis.patch.yml 另外插一行全局的 clientOnly 条目；工具仍然只挂在 preset 里

import { dirname, join, isAbsolute } from 'node:path'
import { fileURLToPath } from 'node:url'
import { setKimiOptions } from './lib/kimi.js'
import { makeSkillProvider, parseSkill } from './lib/skill-provider.js'
import { makeAnalyzeImage, makeConfirmDimensions, makeCreatePlan, makeJobStatus, makeListJobs, makeProposeRepair, makeApproveRepair, makeReviewPreview, makeReviewDecision } from './lib/tools.js'
import { resolveFreecadDir } from './lib/freecad-store.js'
import { syncActiveJobs } from './lib/progress.js'

export { parseSkill }

export const name = 'ai-cad'
export const inject = ['tools']

const ROOT = dirname(fileURLToPath(import.meta.url))
const SKILLS_ROOT = join(ROOT, 'skills')

export function resolveDataDir(value) {
  return typeof value === 'string' && value.trim() && isAbsolute(value.trim()) ? value.trim() : join(ROOT, 'data')
}

export const DEFAULT_SYNC_INTERVAL_MS = 5000

export function resolveSyncInterval(value) {
  return Number.isFinite(value) && value >= 0 ? value : DEFAULT_SYNC_INTERVAL_MS
}

export function apply(ctx, config = {}) {
  if (config.clientOnly === true) return
  setKimiOptions(config)
  const dataDir = resolveDataDir(config.dataDir)
  const fcDir = resolveFreecadDir(config.freecadDataDir, { root: ROOT })

  // 图片要经附件服务读取，服务没挂载时 cad_analyze_image 会明确报错
  let attachments
  ctx.inject(['attachments'], (inner) => {
    attachments = inner.get('attachments')
  })

  const getSessionId = (exec) => exec?.agent?.sessionId ?? exec?.sessionId
  ctx.tools.register(makeAnalyzeImage({ getAttachments: () => attachments, dataDir, getSessionId }))
  ctx.tools.register(makeConfirmDimensions({ dataDir }))
  ctx.tools.register(makeCreatePlan({ dataDir }))
  ctx.tools.register(makeJobStatus({ dataDir, fcDir }))
  ctx.tools.register(makeListJobs({ dataDir }))
  ctx.tools.register(makeProposeRepair({ dataDir, fcDir }))
  ctx.tools.register(makeApproveRepair({ dataDir, fcDir }))
  ctx.tools.register(makeReviewPreview({ dataDir, fcDir }))
  ctx.tools.register(makeReviewDecision({ dataDir, fcDir }))

  // 后台定时读 FreeCAD 任务记录，让 job.json 跟上真实进度（会话中断后重新打开也是最新的）。unref 不阻止进程退出
  const interval = resolveSyncInterval(config.syncIntervalMs)
  if (interval > 0) {
    const timer = setInterval(() => syncActiveJobs(dataDir, fcDir).catch(() => {}), interval)
    timer.unref?.()
    ctx.on?.('dispose', () => clearInterval(timer))
  }

  // 用 provider 注册：每次加载 skill 都重新读 SKILL.md，改了规则不用重启或重装
  ctx.inject(['skills'], (inner) => {
    inner.skills.registerProvider(() => makeSkillProvider(SKILLS_ROOT))
  })
}
