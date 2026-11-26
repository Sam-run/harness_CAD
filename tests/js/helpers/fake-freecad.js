// 测试用的假 FreeCAD 任务存储：按 mcp/freecad-mcp/freecad_mcp/jobs.py 的目录和文件格式写任务记录，
// 模拟执行器在不同阶段的状态。不启动 FreeCAD。
import { mkdir, writeFile, rm, stat } from 'node:fs/promises'
import { mkdtemp } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { randomBytes } from 'node:crypto'

export class FakeFreecad {
  constructor(root) {
    this.root = root
    this.clock = Date.now() / 1000
    this.count = 0
  }

  static async create() {
    const root = await mkdtemp(join(tmpdir(), 'aicad-fc-'))
    for (const d of ['queue', 'running', 'results', 'logs']) await mkdir(join(root, 'jobs', d), { recursive: true })
    await mkdir(join(root, 'models', 'previews'), { recursive: true })
    const fc = new FakeFreecad(root)
    await fc.register()
    return fc
  }

  /** 像真实 MCP 那样登记自己实际使用的目录（设备号和 inode 用字符串）。pid 默认是测试进程自己，一定存活 */
  async register({ pid = process.pid, dir = this.root } = {}) {
    const st = await stat(dir, { bigint: true })
    await mkdir(join(this.root, 'instances'), { recursive: true })
    const record = { schema: 1, pid, started_at: Date.now() / 1000, data_dir: dir, dev: String(st.dev), ino: String(st.ino) }
    await writeFile(join(this.root, 'instances', `${pid}.json`), JSON.stringify(record))
    return record
  }

  unregister(pid = process.pid) {
    return rm(join(this.root, 'instances', `${pid}.json`), { force: true })
  }

  cleanup() {
    return rm(this.root, { recursive: true, force: true })
  }

  // 每个任务的时间递增 1 秒，保证“之后”的比较确定
  tick() {
    this.clock += 1
    return this.clock
  }

  id() {
    this.count += 1
    return `fc-${randomBytes(6).toString('hex')}`
  }

  async write(folder, record) {
    await writeFile(join(this.root, 'jobs', folder, `${record.job_id}.json`), JSON.stringify(record))
    return record.job_id
  }

  /** 提交并完成一个任务 */
  async done(tool, args, result = {}) {
    const t = this.tick()
    return this.write('results', { job_id: this.id(), tool, state: 'COMPLETED', arguments: args, result, error: null, submitted_at: t, started_at: t, finished_at: t + 0.5 })
  }

  /** 提交并失败一个任务，可附日志 */
  async fail(tool, args, error, log = '') {
    const t = this.tick()
    const id = await this.write('results', { job_id: this.id(), tool, state: 'FAILED', arguments: args, result: null, error, submitted_at: t, started_at: t, finished_at: t + 0.5 })
    if (log) await writeFile(join(this.root, 'jobs', 'logs', `${id}.log`), log)
    return id
  }

  /** 正在执行的任务 */
  async running(tool, args) {
    const t = this.tick()
    return this.write('running', { job_id: this.id(), tool, state: 'RUNNING', arguments: args, submitted_at: t, started_at: t })
  }

  /** 还在队列里的任务 */
  async queued(tool, args) {
    const t = this.tick()
    return this.write('queue', { job_id: this.id(), tool, state: 'QUEUED', arguments: args, submitted_at: t })
  }

  /** 把计划里的第 index 步当作成功执行（参数原样，加上 MCP 会补的默认值） */
  async doneStep(step, extraArgs = {}) {
    return this.done(step.tool, { ...step.arguments, ...extraArgs })
  }
}
