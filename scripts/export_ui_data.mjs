// 把任务记录里页面要用的字段导出到 data/ui/jobs.js，供 ui/confirm-dimensions.html 直接用 <script> 载入。
// 用法：node scripts/export_ui_data.mjs [数据目录]    默认 <项目>/data
// 只读 job.json，不写任务记录。导出内容含真实任务数据，所以 data/ui/ 在 .gitignore 里。

import { mkdir, writeFile } from 'node:fs/promises'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { listJobs, loadJob } from '../lib/jobs.js'

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const dataDir = resolve(process.argv[2] ?? join(ROOT, 'data'))

const jobs = []
for (const { job_id } of await listJobs(dataDir)) {
  const job = await loadJob(dataDir, job_id)
  if (!job.scene) continue // 还没分析出 Scene 的任务没有尺寸可确认
  jobs.push({
    job_id: job.job_id,
    state: job.state,
    updated_at: job.updated_at,
    request: String(job.request ?? '').slice(0, 200),
    scene: job.scene,
    confirmations: job.confirmations ?? [],
    history: job.history ?? [],
  })
}

const out = join(ROOT, 'data', 'ui', 'jobs.js')
await mkdir(dirname(out), { recursive: true })
await writeFile(out, `window.__JOBS__ = ${JSON.stringify(jobs, null, 1)}\n`, 'utf8')
console.log(`已导出 ${jobs.length} 个任务 -> ${out}`)
