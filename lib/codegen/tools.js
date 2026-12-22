// 主模型可调用的三个工具：
//   cad_build_model  一轮建模：Kimi 看图、写 FreeCAD 代码、运行、按结果修改，直到出模型或放弃（同步，要几分钟）
//   cad_job_status   查看任务当前的版本、检查结果和输出文件
//   cad_list_jobs    列出最近的任务，会话中断后用来找回 job_id
// 工具定义是手写的普通对象，bundle 不 import DSH 包。成功返回 { ok: true, ... }，失败返回 { ok: false, error }，不抛异常。
// 文本输出的第一行固定是「任务 <job_id>：<状态>，当前版本 v<N>…」，结果页的对话卡片靠它解析（client-src/model.js 的 parseStatusText）。

import { join } from 'node:path'
import { buildModel } from './service.js'
import { loadJob, listJobs, effectiveState, currentVersion, JobError } from './store.js'
import { buildManifest, existingResultFile } from './manifest.js'

// 意料之外的错误只给类型，不回显原文：原文可能带路径或网关返回的内容
const fail = (error) => ({ ok: false, error: error instanceof JobError ? error.message : `内部错误（${error?.name ?? 'Error'}）` })

const nullable = (type) => ({ oneOf: [{ type }, { type: 'null' }] })

function bytesText(n) {
  if (!Number.isFinite(n) || n < 0) return ''
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`
  return `${(n / 1024 / 1024).toFixed(1)} MB`
}

const mm = (v) => (Math.abs(v) >= 100 ? Math.round(v) : Math.round(v * 10) / 10)

/** 任务的概况，逐行。第一行是固定格式的标题 */
export function jobLines(job, fcDir, resultFile) {
  const state = effectiveState(job)
  const manifest = buildManifest(job, fcDir)
  const current = currentVersion(job)
  const lines = [`任务 ${job.job_id}：${state}，${current ? `当前版本 v${current.version}，${manifest.check.parts} 个零件` : '还没有可用版本'}`]
  if (manifest.request) lines.push(`最近一次请求：${manifest.request}`)
  if (state === 'RUNNING') lines.push(`正在建模${manifest.progress?.run ? `（第 ${manifest.progress.run} 次运行）` : ''}。同一任务建模结束前不能追问，稍后再用 cad_job_status 查看。`)
  if (state === 'FAILED' && manifest.error) lines.push(`失败原因：${manifest.error}`)
  if (current) {
    const check = manifest.check
    const size = check.bbox_mm ? `${mm(check.bbox_mm.x)} × ${mm(check.bbox_mm.y)} × ${mm(check.bbox_mm.z)} mm` : ''
    lines.push(`检查结果：${[size && `包围盒 ${size}`, `${check.solids} 个实体块`, check.volume_mm3 ? `总体积 ${Math.round(check.volume_mm3)} mm³` : ''].filter(Boolean).join('，')}`)
    if (check.isolated.length) lines.push(`没有和别的零件相接：${check.isolated.join('、')}`)
    if (check.unchecked.length) lines.push(`连接没有检查完（不代表悬空）：${check.unchecked.join('、')}`)
    for (const notice of check.notices) lines.push(`提示：${notice}`)
    if (check.preview_error) lines.push(`预览图渲染出错：${check.preview_error}`)
    if (manifest.changes?.text) lines.push(manifest.changes.text)
    if (manifest.document) lines.push(`输出目录：${join(fcDir, 'models', manifest.document)}`)
    if (manifest.exports.files.length) lines.push(`导出文件：${manifest.exports.files.map((f) => `${f.format} ${f.name}${f.bytes !== undefined ? `（${bytesText(f.bytes)}）` : ''}`).join('；')}`)
  }
  if (manifest.versions.length > 1) lines.push(`历史版本：${manifest.versions.map((v) => `v${v.version}（第 ${v.turn} 轮）`).join('、')}`)
  if (resultFile) lines.push(`结果页清单：${resultFile}`)
  return lines
}

/** cad_job_status 的文本 */
export function statusText(value) {
  if (!value.ok) return `查询失败：${value.error}`
  return [...value.lines, value.hint].filter(Boolean).join('\n')
}

/** cad_build_model 的文本。有任务号时第一行仍是标题，失败也一样，卡片据此显示状态 */
export function buildText(value) {
  if (!value.job_id) return `建模没有开始：${value.error}`
  const lines = [...value.lines]
  const turn = `本轮（第 ${value.turn ?? '?'} 轮）：运行 ${value.runs} 次${value.versions.length ? `，保存了版本 ${value.versions.map((v) => `v${v}`).join('、')}` : '，没有保存新版本'}`
  lines.splice(1, 0, turn)
  if (value.cancelled) lines.push('这一轮已被取消。')
  else if (value.error) lines.push(`这一轮没有完成：${value.error}`)
  if (value.reply) lines.push(`建模模型的回复：\n${value.reply}`)
  if (value.hint) lines.push(value.hint)
  return lines.join('\n')
}

const HINT_DONE = '以上数据来自实际运行结果。转述给用户时用这里的数字，不要自己估算或补充；用户要修改时，用同一个 job_id 再调用 cad_build_model。'
const HINT_KEPT = '这一轮失败，但上面的当前版本没有受影响。可以把原因告诉用户，让用户补充信息或换个说法，再用同一个 job_id 追问。'
const HINT_FAILED = '没有生成任何模型。把原因告诉用户，让用户补充信息或换个说法后重新调用 cad_build_model。'

const jobIdProperty = { type: 'string', description: '任务 ID，形如 job-0123456789ab，由 cad_build_model 返回' }

// deps 只给测试用：换掉 Kimi 的 chat、执行器的启动和检查、轮询间隔
export function makeBuildModel({ getAttachments, dataDir, fcDir, root, getSessionId, deps = {} }) {
  return {
    name: 'cad_build_model',
    description:
      '根据用户的需求和图片生成 3D 模型：AI CAD 专用的建模模型会自己看图、写 FreeCAD 脚本、运行、检查结果并反复修改，最后导出 FCStd、STEP、STL、GLB 和预览图（户型这类扁平的建筑模型再多一份平面图 DXF），并更新右侧的结果页。' +
      '这一次调用会在里面完整做完一轮，通常要几分钟，调用期间结果页还打不开，请耐心等它返回。' +
      'request 写用户这一轮的原话，包括用户给出的尺寸、数量、材质等；不要改写，也不要自己补数字。用户只发了图片、没有文字时，request 填“根据图片建立三维模型”。' +
      'image_ids 填对话里用户上传图片的附件 ID（形如 sha256:<64 位十六进制>），最多 6 张，没有图片就不填。' +
      '用户想修改已有模型时，传上一次返回的 job_id，request 写这一轮要改什么；不传 job_id 就新建任务。',
    parameters: {
      type: 'object',
      properties: {
        request: { type: 'string', description: '用户这一轮的话，原样传入' },
        image_ids: { type: 'array', items: { type: 'string' }, description: '用户上传图片的附件 ID，最多 6 张' },
        job_id: { ...jobIdProperty, description: '要继续修改的任务 ID。新建模型时不填' },
      },
      required: ['request'],
      additionalProperties: false,
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          ok: { type: 'boolean' },
          job_id: nullable('string'),
          turn: nullable('integer'),
          state: nullable('string'),
          version: nullable('integer'),
          versions: { type: 'array', items: { type: 'integer' } },
          runs: { type: 'integer' },
          reply: { type: 'string' },
          error: nullable('string'),
          cancelled: { type: 'boolean' },
          output_dir: nullable('string'),
          files: { type: 'array' },
          result_file: nullable('string'),
          lines: { type: 'array', items: { type: 'string' } },
          hint: { type: 'string' },
        },
        required: ['ok'],
      },
      render: (_args, value) => [{ type: 'text', text: buildText(value) }],
    },
    async execute(args, exec) {
      const request = typeof args?.request === 'string' ? args.request : ''
      const result = await buildModel({
        dataDir, fcDir, root,
        attachments: getAttachments(),
        sessionId: getSessionId?.(exec),
        jobId: typeof args?.job_id === 'string' && args.job_id ? args.job_id : undefined,
        request,
        imageIds: Array.isArray(args?.image_ids) ? args.image_ids : [],
        signal: exec?.signal,
        ...deps,
      })
      let lines = []
      if (result.job_id) {
        try {
          lines = jobLines(await loadJob(dataDir, result.job_id), fcDir, result.result_file)
        } catch {
          lines = [`任务 ${result.job_id}：${result.state ?? 'FAILED'}，还没有可用版本`]
        }
      }
      const kept = result.version !== null && result.version !== undefined
      return {
        ok: result.ok === true,
        job_id: result.job_id ?? null,
        turn: result.turn ?? null,
        state: result.state ?? null,
        version: result.version ?? null,
        versions: result.versions ?? [],
        runs: result.runs ?? 0,
        reply: result.reply ?? '',
        error: result.error ?? null,
        cancelled: result.cancelled === true,
        output_dir: result.output_dir ?? null,
        files: result.files ?? [],
        result_file: result.result_file ?? null,
        lines,
        hint: !result.job_id ? '' : result.ok ? HINT_DONE : kept ? HINT_KEPT : HINT_FAILED,
      }
    },
  }
}

export function makeJobStatus({ dataDir, fcDir }) {
  return {
    name: 'cad_job_status',
    description: '查看建模任务现在的样子：状态、当前版本、检查结果（包围盒、实体块、没和别的零件相接的零件）、输出文件和结果页清单。会话恢复后，或需要核对数字再回答用户时调用。',
    parameters: { type: 'object', properties: { job_id: jobIdProperty }, required: ['job_id'], additionalProperties: false },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          ok: { type: 'boolean' },
          job_id: { type: 'string' },
          state: { type: 'string' },
          version: nullable('integer'),
          result_file: nullable('string'),
          lines: { type: 'array', items: { type: 'string' } },
          hint: { type: 'string' },
          error: { type: 'string' },
        },
        required: ['ok'],
      },
      render: (_args, value) => [{ type: 'text', text: statusText(value) }],
    },
    async execute(args) {
      try {
        const job = await loadJob(dataDir, args?.job_id)
        const resultFile = await existingResultFile(dataDir, job.job_id)
        const state = effectiveState(job)
        return {
          ok: true,
          job_id: job.job_id,
          state,
          version: currentVersion(job)?.version ?? null,
          result_file: resultFile,
          lines: jobLines(job, fcDir, resultFile),
          hint: state === 'DONE' ? '用户要修改时，用同一个 job_id 调用 cad_build_model。' : '',
        }
      } catch (error) {
        return fail(error)
      }
    },
  }
}

export function makeListJobs({ dataDir }) {
  return {
    name: 'cad_list_jobs',
    description: '列出最近的建模任务（任务 ID、状态、版本数、请求摘要），用于会话中断后找回任务。找到后用 cad_job_status 查看，或用 cad_build_model 继续修改。',
    parameters: {
      type: 'object',
      properties: { limit: { type: 'integer', minimum: 1, maximum: 20, description: '最多返回几个，默认 10' } },
      additionalProperties: false,
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: { ok: { type: 'boolean' }, jobs: { type: 'array' }, error: { type: 'string' } },
        required: ['ok'],
      },
      render: (_args, value) => [{
        type: 'text',
        text: value.ok
          ? value.jobs.length
            ? value.jobs.map((j) => `${j.job_id} | ${j.state} | ${j.versions} 个版本 | ${j.updated_at} | ${j.request}`).join('\n')
            : '没有任何任务'
          : `列出失败：${value.error}`,
      }],
    },
    async execute(args) {
      try {
        const limit = Number.isInteger(args?.limit) ? Math.min(Math.max(args.limit, 1), 20) : 10
        return { ok: true, jobs: (await listJobs(dataDir)).slice(0, limit) }
      } catch (error) {
        return fail(error)
      }
    },
  }
}
