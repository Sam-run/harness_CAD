// 一轮建模对话的完整流程：读图 -> 确认执行器在 -> 记录这一轮 -> Kimi 写代码并运行（loop.js）-> 保存版本和结果页清单。
//
// 对应 deploy 分支的 app/agent/service.py 的 execute_turn。区别：
//   - 没有数据库和对象存储。任务记录在 <dataDir>/jobs/<job_id>/job.json，模型产物在 <fcDir>/models/<版本目录>/，都在本机
//   - 没有量图和轮廓对照（deploy 上默认关闭的两个实验开关）
//   - 追问时历史由各轮的用户原话、原图附件和模型说过的话重建，不依赖 Kimi 的原始消息
// 失败不抛异常，返回带 error 的结果：模型错误、节点失败都会让这一轮 FAILED，已保存的版本不受影响。取消时同样不抛。

import { loadImages, ImageError } from '../images.js'
import { chat as kimiChat } from '../kimi.js'
import { ensureExecutor, checkExecutor } from './executor.js'
import { runTurn, userMessage, ModelCodeFailed, RunCancelled, VIEW_ORDER } from './loop.js'
import { runScript, fetchPreviews, listModelFiles, removeDocument, ScriptRunFailed } from './node-job.js'
import { createJob, loadJob, listJobs, startTurn, noteProgress, saveVersion, finishTurn, currentVersion, effectiveState, JobError } from './store.js'
import { saveManifest, existingResultFile } from './manifest.js'
import { join } from 'node:path'

// 这个进程里正在建模的任务。进程重启后它是空的：记录里还写着 RUNNING 的任务，就是上次被中断的
const active = new Set()

export const INTERRUPTED_MESSAGE = '上次建模被中断（Harness 重启或崩溃），已保存的版本不受影响，可以继续追问。'

/**
 * 把上次被中断的任务从 RUNNING 改成 FAILED，否则它们会一直占着，要等很久才能追问。
 * 在插件加载时调用一次。返回处理了几个任务。只处理当前进程没有在跑的任务
 */
export async function recoverInterrupted(dataDir, fcDir) {
  let fixed = 0
  for (const row of await listJobs(dataDir)) {
    if (row.state !== 'RUNNING' || active.has(row.job_id)) continue
    try {
      const job = await loadJob(dataDir, row.job_id)
      const turn = job.turns.at(-1)
      if (!turn) continue
      const done = await finishTurn(dataDir, row.job_id, turn.n, { reply: turn.reply, transcript: turn.transcript, runs: turn.runs, error: INTERRUPTED_MESSAGE, usage: turn.usage })
      await saveManifest(dataDir, fcDir, done).catch(() => {})
      fixed += 1
    } catch {
      // 记录损坏或被别的进程改了：跳过
    }
  }
  return fixed
}

/** 这次运行在节点上的目录名。任务、轮次、本轮第几次运行都在里面，不会和别的运行重名 */
export const documentName = (jobId, turn, attempt) => `${jobId}-t${turn}-${attempt}`

const PICK = ['ok', 'bytes', 'objects', 'solids', 'facets', 'closed']

/** 保存进版本记录的导出报告：只留数字和布尔，丢掉节点写的长文本 */
function exportSummary(exports) {
  const out = {}
  for (const [format, report] of Object.entries(exports ?? {})) {
    out[format] = Object.fromEntries(PICK.filter((k) => ['number', 'boolean'].includes(typeof report?.[k])).map((k) => [k, report[k]]))
  }
  return out
}

/** 追问时的历史：之前各轮正常结束的用户原话、原图和模型说过的话。出错的轮次不进历史（与 deploy 一致） */
async function buildHistory(job, attachments) {
  const history = []
  for (const turn of job.turns) {
    if (!turn.finished_at || turn.error) continue
    let images = []
    let note = ''
    if (turn.image_ids?.length) {
      try {
        images = await loadImages(turn.image_ids, attachments)
      } catch (error) {
        // 旧图读不到（附件被清掉、服务没挂载）不让追问失败，只告诉模型这一轮原本有图
        if (!(error instanceof ImageError)) throw error
        note = `（这一轮原本附了 ${turn.image_ids.length} 张图，现在读不到了）`
      }
    }
    history.push(userMessage(`${turn.request}${note}`, images))
    const said = (turn.transcript ?? turn.reply ?? '').trim()
    if (said) history.push({ role: 'assistant', content: said })
  }
  return history
}

/**
 * 运行一轮。jobId 为空时新建任务（第一轮），否则在这个任务上追问。
 * 返回 { ok, job_id, turn, state, reply, error, runs, versions, version, files, result_file, usage }；
 * 任务本身都没建起来（参数错误、图读不到、执行器起不来、任务正在建模中）时 ok 为 false 且没有 job_id 以外的内容。
 * options: chat（测试用）、ensure、check（执行器，测试用）、pollMs
 */
export async function buildModel({ dataDir, fcDir, root, attachments, sessionId, jobId, request, imageIds = [], signal, chat = kimiChat, ensure = ensureExecutor, check = checkExecutor, pollMs }) {
  const text = typeof request === 'string' ? request.trim() : ''
  if (!text) return { ok: false, error: 'request 不能为空，需要用户这一轮的原话' }

  let images
  let job
  try {
    images = await loadImages(imageIds, attachments)
    // 先确认执行器，再建任务：起不来时不留下一个空任务
    const executor = await ensure(fcDir, { root })
    if (!executor.ok) return { ok: false, error: executor.message }
    job = jobId ? await loadJob(dataDir, jobId) : await createJob(dataDir, { sessionId, request: text, imageIds: images.map((i) => i.id) })
  } catch (error) {
    return { ok: false, error: error instanceof ImageError || error instanceof JobError ? error.message : `无法开始建模（${error?.name ?? 'Error'}）` }
  }
  const id = job.job_id
  if (jobId && effectiveState(job) === 'RUNNING') return { ok: false, job_id: id, error: `任务 ${id} 正在建模中，等它结束再追问` }

  let history
  let turn
  try {
    history = await buildHistory(job, attachments)
    turn = (await startTurn(dataDir, id, { request: text, imageIds: images.map((i) => i.id) })).turn
  } catch (error) {
    return { ok: false, job_id: id, error: error instanceof JobError ? error.message : `无法开始建模（${error?.name ?? 'Error'}）` }
  }
  const before = currentVersion(job)
  active.add(id)

  // 清单和进度的写入排成一队：按事件发生的顺序执行，每次都从最新的任务记录生成清单，不会用旧快照覆盖新内容。
  // 清单只是给右侧页看的，写失败不影响这一轮
  let queue = Promise.resolve()
  const enqueue = (fn) => {
    queue = queue.then(fn).catch(() => {})
  }
  const writeManifest = async () => saveManifest(dataDir, fcDir, await loadJob(dataDir, id))
  enqueue(writeManifest)

  const emit = (event) => {
    if (event.type === 'run_start') {
      enqueue(() => noteProgress(dataDir, id, turn, { progress: { stage: 'running', run: event.n }, item: { kind: 'run', call_id: event.call_id, n: event.n, state: 'running' } }))
    } else if (event.type === 'run_end') {
      const error = event.ok ? '' : String(event.error?.message ?? event.error?.type ?? '').slice(0, 300)
      enqueue(() => noteProgress(dataDir, id, turn, {
        progress: { stage: 'thinking', run: 0 },
        updateItem: { call_id: event.call_id, patch: { state: event.ok ? 'ok' : 'fail', not_counted: event.not_counted === true, elapsed_s: event.elapsed_s, error } },
      }))
    } else {
      return
    }
    enqueue(writeManifest)
  }

  const backend = {
    async run(code, attempt) {
      const document = documentName(id, turn, attempt)
      let result
      try {
        result = await runScript(fcDir, { code, document }, { signal, pollMs, checkExecutor: () => check(fcDir) })
      } catch (error) {
        if (error instanceof ScriptRunFailed) {
          if (signal?.aborted) throw new RunCancelled()
          throw new ModelCodeFailed(error.message)
        }
        throw error
      }
      if (!result?.ok) {
        // 代码出错的运行没有可用的产物，目录不留
        await removeDocument(fcDir, document).catch(() => {})
        return { result, previews: {}, document }
      }
      return { result, previews: await fetchPreviews(fcDir, document), document }
    },

    async saveVersion({ code, outcome, changes, replace }) {
      const { result, previews, document } = outcome
      const files = await listModelFiles(fcDir, document, result)
      const saved = await saveVersion(dataDir, id, turn, {
        replace,
        code,
        document,
        parts: result.parts,
        overall: result.overall ?? null,
        connectivity: result.connectivity ?? null,
        notices: result.notices ?? [],
        preview_error: result.preview_error ?? null,
        exports: exportSummary(result.exports),
        changes,
        files,
        views: VIEW_ORDER.filter((v) => previews[v]).concat(Object.keys(previews).filter((v) => !VIEW_ORDER.includes(v))),
      })
      // 同一轮后来的成功运行覆盖了前面的版本：前一次运行的目录没人再用了
      if (saved.previous?.document && saved.previous.document !== document) await removeDocument(fcDir, saved.previous.document).catch(() => {})
      enqueue(writeManifest)
      return { version: saved.version }
    },
  }

  let outcome
  try {
    outcome = await runTurn({
      backend, text, images, history,
      currentVersion: before?.version ?? null, currentCode: before?.code ?? null, currentParts: before?.parts ?? null,
      signal, emit, chat,
    })
  } catch (error) {
    // 取消和意料之外的错误都要结束这一轮，不能让任务一直停在 RUNNING
    outcome = { reply: '', transcript: '', versions: [], runs: 0, usage: { requests: 0, input_tokens: 0, output_tokens: 0 } }
    if (error instanceof RunCancelled) Object.assign(outcome, { error: '已取消', cancelled: true })
    else outcome.error = `建模过程出现内部错误（${error?.name ?? 'Error'}）`
  }

  let done
  try {
    await queue
    done = await finishTurn(dataDir, id, turn, outcome)
    enqueue(writeManifest)
    await queue
  } finally {
    active.delete(id)
  }

  const current = currentVersion(done)
  return {
    ok: !outcome.error,
    job_id: id,
    turn,
    state: done.state,
    reply: outcome.reply,
    error: outcome.error,
    cancelled: outcome.cancelled === true,
    runs: outcome.runs,
    // 本轮保存的版本号和当前（最新）版本。本轮没有成功运行时，当前版本还是上一轮的
    versions: outcome.versions,
    version: current?.version ?? null,
    output_dir: current?.document ? join(fcDir, 'models', current.document) : null,
    files: current ? Object.entries(current.files ?? {}).map(([format, f]) => ({ format, name: f.name, bytes: f.bytes })) : [],
    result_file: await existingResultFile(dataDir, id),
    usage: outcome.usage,
  }
}
