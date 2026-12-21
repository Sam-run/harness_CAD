// FreeCAD 执行器的启动和复用。不真的起进程：spawn 和目录核对都用假的。
import test from 'node:test'
import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { ensureExecutor, checkExecutor, workerEnv, resolvePython, stopExecutors } from '../../lib/codegen/executor.js'

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..', '..')

function fakeChild() {
  const child = new EventEmitter()
  child.stdout = new EventEmitter()
  child.stderr = new EventEmitter()
  child.stdout.resume = () => {}
  child.stderr.resume = () => {}
  child.killed = []
  child.kill = (signal) => child.killed.push(signal)
  return child
}

// 假 spawn：记录调用，把子进程交给测试控制
function fakeSpawn() {
  const calls = []
  const spawnImpl = (command, args, options) => {
    const child = fakeChild()
    calls.push({ command, args, options, child })
    return child
  }
  return { calls, spawnImpl }
}

const notRunning = async () => ({ ok: false, reason: 'no_instance', message: '没有登记' })
const running = async () => ({ ok: true, reason: 'ok', message: '' })

test('已有存活的执行器登记：直接复用，不启动', async () => {
  const { calls, spawnImpl } = fakeSpawn()
  const r = await ensureExecutor('/tmp/fc-reuse', { root: ROOT, spawnImpl, verify: running })
  assert.deepEqual(r, { ok: true, started: false })
  assert.equal(calls.length, 0)
})

test('没有执行器：启动 worker.py，打印就绪信息后返回；环境里只有白名单变量和 AICAD_*', async () => {
  const { calls, spawnImpl } = fakeSpawn()
  const env = { PATH: '/usr/bin', HOME: '/home/u', llm_key: 'sk-secret', ANTHROPIC_API_KEY: 'x', AICAD_FREECADCMD: '/opt/freecadcmd', AICAD_PYTHON: '/opt/py' }
  const pending = ensureExecutor('/tmp/fc-start', { root: ROOT, env, spawnImpl, verify: notRunning })
  await new Promise((r) => setImmediate(r))
  assert.equal(calls.length, 1)
  calls[0].child.stdout.emit('data', Buffer.from('executor ready: data=/tmp/fc-start freecadcmd=/opt/freecadcmd\n'))
  assert.deepEqual(await pending, { ok: true, started: true })
  const { command, args, options } = calls[0]
  assert.equal(command, '/opt/py')
  assert.equal(args[0], join(ROOT, 'mcp', 'freecad-mcp', 'worker.py'))
  assert.equal(options.env.AICAD_DATA_DIR, '/tmp/fc-start')
  assert.equal(options.env.AICAD_PARENT_PID, String(process.pid))
  assert.equal(options.env.AICAD_FREECADCMD, '/opt/freecadcmd')
  assert.equal(options.env.PATH, '/usr/bin')
  assert.equal('llm_key' in options.env, false)
  assert.equal('ANTHROPIC_API_KEY' in options.env, false)
  assert.equal(JSON.stringify(options.env).includes('sk-secret'), false)
  stopExecutors()
  assert.deepEqual(calls[0].child.killed, ['SIGTERM'])
})

test('同一个目录并发启动：共用一次启动', async () => {
  const { calls, spawnImpl } = fakeSpawn()
  const options = { root: ROOT, spawnImpl, verify: notRunning }
  const a = ensureExecutor('/tmp/fc-concurrent', options)
  const b = ensureExecutor('/tmp/fc-concurrent', options)
  await new Promise((r) => setImmediate(r))
  assert.equal(calls.length, 1)
  calls[0].child.stderr.emit('data', 'executor ready')
  assert.deepEqual(await a, await b)
  stopExecutors()
})

test('启动后马上退出：返回失败，带上它最后的输出', async () => {
  const { calls, spawnImpl } = fakeSpawn()
  const pending = ensureExecutor('/tmp/fc-exit', { root: ROOT, spawnImpl, verify: notRunning })
  await new Promise((r) => setImmediate(r))
  calls[0].child.stderr.emit('data', 'error: freecadcmd not found\n')
  calls[0].child.emit('exit', 3)
  const r = await pending
  assert.equal(r.ok, false)
  assert.match(r.message, /退出（代码 3）/)
  assert.match(r.message, /freecadcmd not found/)
})

test('一直不就绪：超时后失败并结束子进程', async () => {
  const { calls, spawnImpl } = fakeSpawn()
  const r = await ensureExecutor('/tmp/fc-timeout', { root: ROOT, spawnImpl, verify: notRunning, readyTimeoutMs: 20 })
  assert.equal(r.ok, false)
  assert.match(r.message, /没有就绪/)
  assert.deepEqual(calls[0].child.killed, ['SIGTERM'])
})

test('找不到 python：给出明确说明', async () => {
  const { calls, spawnImpl } = fakeSpawn()
  const pending = ensureExecutor('/tmp/fc-nopy', { root: ROOT, spawnImpl, verify: notRunning })
  await new Promise((r) => setImmediate(r))
  calls[0].child.emit('error', Object.assign(new Error('spawn python3 ENOENT'), { code: 'ENOENT' }))
  const r = await pending
  assert.equal(r.ok, false)
  assert.match(r.message, /找不到 python3/)
})

test('启动失败后可以重试：失败的启动不会一直占着', async () => {
  const { calls, spawnImpl } = fakeSpawn()
  const first = ensureExecutor('/tmp/fc-retry', { root: ROOT, spawnImpl, verify: notRunning, readyTimeoutMs: 10 })
  assert.equal((await first).ok, false)
  const second = ensureExecutor('/tmp/fc-retry', { root: ROOT, spawnImpl, verify: notRunning })
  await new Promise((r) => setImmediate(r))
  assert.equal(calls.length, 2)
  calls[1].child.stdout.emit('data', 'executor ready')
  assert.equal((await second).ok, true)
  stopExecutors()
})

test('worker.py 不存在：不启动，说明路径', async () => {
  const { calls, spawnImpl } = fakeSpawn()
  const r = await ensureExecutor('/tmp/fc-noworker', { root: '/nonexistent-root', spawnImpl, verify: notRunning })
  assert.equal(r.ok, false)
  assert.match(r.message, /worker\.py/)
  assert.equal(calls.length, 0)
})

test('checkExecutor：登记还在返回 ok，否则带原因', async () => {
  assert.deepEqual(await checkExecutor('/tmp/x', { verify: running }), { ok: true })
  const r = await checkExecutor('/tmp/x', { verify: notRunning })
  assert.equal(r.ok, false)
  assert.match(r.message, /执行器没有在运行：没有登记/)
})

test('workerEnv 和 resolvePython', () => {
  const env = workerEnv('/d', { PATH: 'p', llm_key: 'k', AICAD_JOB_TIMEOUT: '900', HOME: '' }, 42)
  assert.deepEqual(env, { PATH: 'p', AICAD_JOB_TIMEOUT: '900', AICAD_DATA_DIR: '/d', AICAD_PARENT_PID: '42' })
  assert.equal(resolvePython('/r', { AICAD_PYTHON: ' /x/python ' }, () => true), '/x/python')
  assert.equal(resolvePython('/r', {}, () => true), '/r/mcp/freecad-mcp/.venv/bin/python')
  assert.equal(resolvePython('/r', {}, () => false), 'python3')
})
