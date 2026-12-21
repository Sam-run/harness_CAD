// FreeCAD 执行器的生命周期：第一次建模时拉起 mcp/freecad-mcp/worker.py，之后复用。
//
// 以前执行器只在 MCP 的 stdio 会话里运行。新的建模流程不再经过 MCP，所以由这里负责：
//   1. 先看数据目录里有没有存活的执行器登记（MCP 或另一个 worker 留下的）。有就直接用，不重复启动
//   2. 没有就 spawn worker.py，等它打印就绪信息；父进程退出时 worker 自己结束（AICAD_PARENT_PID）
// 子进程的环境只带 PATH、HOME、TMPDIR、语言变量和 AICAD_* 配置，不继承 Kimi 密钥等其他环境变量。
// worker 只用标准库，用系统的 python3 就能跑，不依赖 mcp/freecad-mcp/.venv。

import { spawn } from 'node:child_process'
import { existsSync } from 'node:fs'
import { join } from 'node:path'
import { verifyFreecadDir } from '../freecad-store.js'

export const READY_TIMEOUT_MS = 15_000
export const DEFAULT_FREECADCMD = '/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd'

// 随任务传给 worker 的环境变量。其余环境变量一律不传
const PASS_THROUGH = ['PATH', 'HOME', 'TMPDIR', 'LANG', 'LC_ALL', 'AICAD_FREECADCMD', 'AICAD_JOB_TIMEOUT', 'AICAD_SCRIPT_TIMEOUT']

export function workerEnv(fcDir, env = process.env, parentPid = process.pid) {
  const out = {}
  for (const key of PASS_THROUGH) if (typeof env[key] === 'string' && env[key]) out[key] = env[key]
  return { ...out, AICAD_DATA_DIR: fcDir, AICAD_PARENT_PID: String(parentPid) }
}

/** 选 python：环境变量 AICAD_PYTHON > 项目 venv > 系统 python3。worker 只用标准库，哪个都行 */
export function resolvePython(root, env = process.env, exists = existsSync) {
  if (typeof env.AICAD_PYTHON === 'string' && env.AICAD_PYTHON.trim()) return env.AICAD_PYTHON.trim()
  const venv = join(root, 'mcp', 'freecad-mcp', '.venv', 'bin', 'python')
  return exists(venv) ? venv : 'python3'
}

// 同一个数据目录只启动一次：并发的两轮建模同时进来时共用同一个启动过程
const starting = new Map()
const children = new Map()

/**
 * 确认有执行器在处理 fcDir 的队列，没有就启动一个。成功返回 { ok: true, started }，
 * 失败返回 { ok: false, message }，message 可以直接给用户看。
 * options: root（bundle 根目录）、env、spawnImpl、verify（测试用）、readyTimeoutMs
 */
export function ensureExecutor(fcDir, options = {}) {
  const pending = starting.get(fcDir)
  if (pending) return pending
  const run = start(fcDir, options).finally(() => starting.delete(fcDir))
  starting.set(fcDir, run)
  return run
}

async function start(fcDir, { root, env = process.env, spawnImpl = spawn, verify = verifyFreecadDir, readyTimeoutMs = READY_TIMEOUT_MS } = {}) {
  const existing = await verify(fcDir)
  if (existing.ok) return { ok: true, started: false }

  const worker = join(root, 'mcp', 'freecad-mcp', 'worker.py')
  if (!existsSync(worker)) return { ok: false, message: `找不到 FreeCAD 执行器脚本 ${worker}` }
  const child = spawnImpl(resolvePython(root, env), [worker], { env: workerEnv(fcDir, env), stdio: ['ignore', 'pipe', 'pipe'], detached: false })
  children.set(fcDir, child)
  let output = ''
  const outcome = await new Promise((resolve) => {
    const timer = setTimeout(() => resolve({ ok: false, message: `FreeCAD 执行器 ${readyTimeoutMs / 1000} 秒内没有就绪${tail(output)}` }), readyTimeoutMs)
    const finish = (value) => {
      clearTimeout(timer)
      resolve(value)
    }
    const onData = (chunk) => {
      output += String(chunk)
      if (output.includes('executor ready')) finish({ ok: true, started: true })
    }
    child.stdout?.on('data', onData)
    child.stderr?.on('data', onData)
    child.once('error', (error) => finish({ ok: false, message: `无法启动 FreeCAD 执行器：${error.code === 'ENOENT' ? '找不到 python3' : error.message}` }))
    child.once('exit', (code) => finish({ ok: false, message: `FreeCAD 执行器启动后退出（代码 ${code}）${tail(output)}` }))
  })
  if (outcome.ok) {
    // 就绪之后不再需要读它的输出，但管道要排空，否则 worker 写满管道会卡住
    child.stdout?.resume()
    child.stderr?.resume()
    child.once('exit', () => {
      if (children.get(fcDir) === child) children.delete(fcDir)
    })
  } else {
    child.kill('SIGTERM')
    children.delete(fcDir)
  }
  return outcome
}

// 启动失败时把 worker 最后的输出带给用户（找不到 FreeCAD 等原因在里面）
const tail = (output) => (output.trim() ? `：${output.trim().split('\n').slice(-2).join(' ').slice(0, 300)}` : '')

/** 给 runScript 的 checkExecutor 用：任务久未被领取时，确认执行器还在 */
export async function checkExecutor(fcDir, options = {}) {
  const verified = await (options.verify ?? verifyFreecadDir)(fcDir)
  return verified.ok ? { ok: true } : { ok: false, message: `FreeCAD 执行器没有在运行：${verified.message}` }
}

/** 测试和关闭时用：结束这个 Node 进程启动的执行器 */
export function stopExecutors() {
  for (const child of children.values()) child.kill('SIGTERM')
  children.clear()
}
