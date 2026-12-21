// 读取 FreeCAD MCP 的任务存储（只读）。
//
// MCP Server 把每个 FreeCAD 任务落在 <fcDir>/jobs/{queue,running,results,logs}/<fc_job_id>.*（见 mcp/freecad-mcp/freecad_mcp/jobs.py）。
// Node 侧直接读这些文件，就能看到真实的执行过程，不必依赖主模型转述。这里不写任何文件，也不向 MCP 发请求。

import { readdir, readFile, stat } from 'node:fs/promises'
import { homedir } from 'node:os'
import { join, isAbsolute, resolve, sep, extname } from 'node:path'

export const FC_JOB_ID = /^fc-[0-9a-f]{12}$/
const FILE_PATTERN = /^fc-[0-9a-f]{12}\.json$/
const MAX_LOG_CHARS = 1500
// 单个预览文件读入内存的上限
export const MAX_PREVIEW_BYTES = 3 * 1024 * 1024

/**
 * 默认数据根目录 ~/.dsh/ai-cad。不放在插件安装目录里：安装目录可能只读，升级时也可能被整个换掉，
 * 任务记录和模型文件会跟着丢。
 */
export function defaultBaseDir(home = homedir()) {
  return join(home, '.dsh', 'ai-cad')
}

/**
 * FreeCAD 数据根目录，和 MCP Server 的 AICAD_DATA_DIR 对应。
 * 优先级：插件配置 freecadDataDir > 环境变量 AICAD_DATA_DIR > ~/.dsh/ai-cad/freecad。只接受绝对路径。
 */
export function resolveFreecadDir(value, { env = process.env, home } = {}) {
  for (const candidate of [value, env.AICAD_DATA_DIR]) {
    if (typeof candidate === 'string' && candidate.trim() && isAbsolute(candidate.trim())) return resolve(candidate.trim())
  }
  return join(defaultBaseDir(home), 'freecad')
}

// ---------------------------------------------------------------- 目录核对

/**
 * 进程是否存活。signal 0 不发送信号，只检查进程存在；EPERM 表示进程存在但不属于当前用户。
 * 可以注入以便测试。
 */
export function pidAlive(pid) {
  try {
    process.kill(pid, 0)
    return true
  } catch (error) {
    return error?.code === 'EPERM'
  }
}

/** 读出 MCP 登记的实例。坏文件、格式不对的文件跳过 */
async function readInstances(fcDir) {
  let names
  try {
    names = await readdir(join(fcDir, 'instances'))
  } catch {
    return []
  }
  const out = []
  for (const name of names.filter((n) => /^\d+\.json$/.test(n))) {
    try {
      const raw = JSON.parse(await readFile(join(fcDir, 'instances', name), 'utf8'))
      if (raw?.schema !== 1 || !Number.isInteger(raw.pid) || typeof raw.data_dir !== 'string') continue
      if (typeof raw.dev !== 'string' || typeof raw.ino !== 'string') continue
      out.push(raw)
    } catch {
      // 读到一半被替换或已损坏：跳过
    }
  }
  return out
}

/** 把目录的设备号和 inode 转成字符串，和 MCP 的登记比较。bigint 避免 64 位 inode 丢精度 */
async function directoryIdentity(path) {
  const st = await stat(path, { bigint: true })
  return { dev: String(st.dev), ino: String(st.ino) }
}

/**
 * 确认 fcDir 就是 MCP 正在写入的目录。
 *
 * 只比较路径字符串不可靠：macOS 默认不区分大小写，符号链接也会让同一个目录有多种写法。
 * MCP 在启动时登记自己实际使用的目录的设备号和 inode，这里取 fcDir 的 inode 对比，相同才是同一个目录。
 *
 * 返回 { ok, reason, message, detail }：
 *   reason: 'ok' | 'no_directory' | 'no_instance' | 'mismatch'
 *   ok 为 true 时 message 为空。失败时 message 是可以直接给模型和用户看的说明，不含密钥。
 */
export async function verifyFreecadDir(fcDir, { alive = pidAlive } = {}) {
  let mine
  try {
    mine = await directoryIdentity(fcDir)
  } catch {
    return {
      ok: false,
      reason: 'no_directory',
      message: `读不到 FreeCAD 数据目录 ${fcDir}。检查插件配置 freecadDataDir（或环境变量 AICAD_DATA_DIR）是否与 MCP 使用的目录一致`,
      detail: { node_dir: fcDir },
    }
  }
  const all = await readInstances(fcDir)
  const instances = all.filter((i) => alive(i.pid))
  if (instances.some((i) => i.dev === mine.dev && i.ino === mine.ino)) return { ok: true, reason: 'ok', message: '', detail: { node_dir: fcDir } }

  if (instances.length === 0) {
    // 这个目录里没有存活的 MCP 登记：MCP 没启动，指向了别的目录，或 MCP 是不带登记的旧版本
    return {
      ok: false,
      reason: 'no_instance',
      message:
        `在 ${fcDir} 里没有找到正在运行的 FreeCAD MCP 登记，Node 侧无法确认这里就是 MCP 写入的目录。` +
        '可能是：MCP 没有启动（先调用任意 mcp__freecad__ 工具触发启动）、插件配置 freecadDataDir 指向了别的目录、或 MCP 版本过旧没有登记功能。' +
        '确认 freecadDataDir 与 MCP 的 AICAD_DATA_DIR 一致',
      detail: { node_dir: fcDir, stale_registrations: all.length },
    }
  }
  // 登记里的目录和 fcDir 不是同一个目录：把 MCP 实际在用的路径告诉调用方
  const theirs = [...new Set(instances.map((i) => i.data_dir))]
  return {
    ok: false,
    reason: 'mismatch',
    message: `Node 侧读的目录（${fcDir}）不是 FreeCAD MCP 实际写入的目录（${theirs.join('、')}）。把插件配置 freecadDataDir 改成 MCP 实际使用的目录，或让 MCP 的 AICAD_DATA_DIR 指向 ${fcDir}`,
    detail: { node_dir: fcDir, mcp_dirs: theirs },
  }
}

const seconds = (value) => (typeof value === 'number' && Number.isFinite(value) ? Math.round(value * 1000) : null)

// 文件里没写 state 时按所在目录推断（与 JobStore.get 一致）
const DEFAULT_STATE = { results: 'COMPLETED', running: 'RUNNING', queue: 'QUEUED' }

/**
 * 读出 sinceMs 之后提交的任务记录，按提交时间升序。results 里的记录优先于 running（崩溃时两处可能都有）。
 * 损坏的文件、ID 格式不对的文件、没有 arguments 的旧记录会被跳过，其余才返回。
 * 返回 [{ id, tool, state, arguments, result, error, submittedMs, startedMs, finishedMs }]
 */
export async function readRecords(fcDir, { sinceMs = 0 } = {}) {
  // 任务目录不存在（路径配错，或 MCP 还没启动过）时返回 null，调用方不能把它当成“没有执行过任何步骤”
  try {
    if (!(await stat(join(fcDir, 'jobs'))).isDirectory()) return null
  } catch {
    return null
  }
  const byId = new Map()
  for (const folder of ['results', 'running', 'queue']) {
    const dir = join(fcDir, 'jobs', folder)
    let names
    try {
      names = await readdir(dir)
    } catch {
      continue
    }
    for (const name of names.filter((n) => FILE_PATTERN.test(n))) {
      const id = name.slice(0, -'.json'.length)
      if (byId.has(id)) continue
      try {
        const path = join(dir, name)
        // 结果文件的修改时间一定晚于提交时间，早于 sinceMs 的肯定不属于当前计划，不用解析
        if (folder === 'results' && sinceMs && (await stat(path)).mtimeMs < sinceMs) continue
        const raw = JSON.parse(await readFile(path, 'utf8'))
        if (raw?.job_id !== id || typeof raw.tool !== 'string' || !raw.arguments || typeof raw.arguments !== 'object') continue
        const submittedMs = seconds(raw.submitted_at) ?? 0
        if (submittedMs < sinceMs) continue
        byId.set(id, {
          id,
          tool: raw.tool,
          state: raw.state ?? DEFAULT_STATE[folder],
          arguments: raw.arguments,
          result: raw.result ?? null,
          error: typeof raw.error === 'string' ? raw.error : null,
          submittedMs,
          startedMs: seconds(raw.started_at),
          finishedMs: seconds(raw.finished_at),
        })
      } catch {
        // 读到一半被替换或已损坏：跳过，下次同步会再读
      }
    }
  }
  return [...byId.values()].sort((a, b) => a.submittedMs - b.submittedMs)
}

/** 任务日志的末尾，失败时用来给出原因和修复依据 */
export async function readLogTail(fcDir, id, max = MAX_LOG_CHARS) {
  if (!FC_JOB_ID.test(String(id))) return ''
  try {
    const text = await readFile(join(fcDir, 'jobs', 'logs', `${id}.log`), 'utf8')
    return text.length <= max ? text.trim() : `…${text.slice(-max).trim()}`
  } catch {
    return ''
  }
}

/** 预览图只能在 <fcDir>/models/previews/ 下，且是 .png。路径来自任务记录，仍然要核对，防止越界读文件 */
export function previewPath(fcDir, path) {
  if (typeof path !== 'string') return undefined
  const base = resolve(fcDir, 'models', 'previews') + sep
  const full = resolve(path)
  return full.startsWith(base) && full.endsWith('.png') ? full : undefined
}

/**
 * 导出文件和预览图只能在 <fcDir>/models/ 下，且扩展名在 exts 里（小写、带点）。
 * 结果页清单里的路径会让浏览器端去读文件，路径来自任务记录，所以同样要核对。
 */
export function modelFilePath(fcDir, path, exts) {
  if (typeof path !== 'string' || !path) return undefined
  const base = resolve(fcDir, 'models') + sep
  const full = resolve(path)
  return full.startsWith(base) && exts.includes(extname(full).toLowerCase()) ? full : undefined
}
