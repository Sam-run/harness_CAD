// 结果页的纯逻辑：清单解析、文件大小和数字格式、步骤文案、STL 面片数检查。
// 不依赖 three.js 和 React，可以直接在 Node 里测试（tests/js/client-model.test.js）。

export const RESULT_SUFFIX = '.cad.json'
export const SUPPORTED_SCHEMA = 1

/** 是不是结果页清单：路径以 .cad.json 结尾（不区分大小写） */
export const isResultFile = (path) => typeof path === 'string' && path.toLowerCase().endsWith(RESULT_SUFFIX)

const isObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v)
const arr = (v) => (Array.isArray(v) ? v : [])
const str = (v, fallback = '') => (typeof v === 'string' ? v : fallback)
const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : undefined)

/** 清单里的 Scene 摘要（尺寸确认页用）。缺字段、不是对象时返回 null，页面按“没有 Scene”处理 */
function parseScene(raw) {
  if (!isObject(raw)) return null
  return {
    machineType: str(raw.machine_type),
    components: arr(raw.components).filter(isObject).map((c) => ({ id: str(c.id), name: str(c.name), geometryType: str(c.geometry_type), count: num(c.count), note: str(c.note) })),
    dimensions: arr(raw.dimensions).filter(isObject).map((d) => ({ component_id: str(d.component_id), name: str(d.name), value: num(d.value) ?? 0, unit: str(d.unit), source: str(d.source), confidence: num(d.confidence) ?? 0 })),
    relations: arr(raw.relations).filter(isObject).map((r) => ({ type: str(r.type), from: str(r.from), to: str(r.to) })),
    assumptions: arr(raw.assumptions).filter((t) => typeof t === 'string'),
    unknowns: arr(raw.unknowns).filter((t) => typeof t === 'string'),
  }
}

/**
 * 解析并规整清单文本。写文件是原子替换，但仍可能读到旧版本或不认识的版本，所以逐项兜底。
 * 返回 { ok: true, data } 或 { ok: false, reason: 'parse' | 'version' }
 */
export function parseManifest(text) {
  let raw
  try {
    raw = JSON.parse(text)
  } catch {
    return { ok: false, reason: 'parse' }
  }
  if (!isObject(raw)) return { ok: false, reason: 'parse' }
  if (raw.schema !== SUPPORTED_SCHEMA) return { ok: false, reason: 'version' }
  const validation = isObject(raw.validation) ? raw.validation : null
  const review = isObject(raw.review) ? raw.review : null
  return {
    ok: true,
    data: {
      jobId: str(raw.job_id),
      document: str(raw.document),
      state: str(raw.state),
      // 规划之前的阶段：analyzing / confirming / ready_to_plan / planning / failed。有计划之后是 modeling
      stage: str(raw.stage, 'modeling'),
      planningSince: typeof raw.planning_since === 'string' ? raw.planning_since : null,
      pending: num(raw.pending) ?? 0,
      scene: parseScene(raw.scene),
      request: str(raw.request),
      summary: str(raw.summary),
      error: typeof raw.error === 'string' ? raw.error : null,
      stepsTotal: num(raw.steps_total) ?? 0,
      stepsCompleted: num(raw.steps_completed) ?? 0,
      // 重新规划：repairs 只算当前计划，repairsTotal 是整个任务累计的，earlierPlans 是被替换的计划和它们的失败
      repairs: num(raw.repairs) ?? 0,
      repairsTotal: num(raw.repairs_total) ?? 0,
      replans: num(raw.replans) ?? 0,
      earlierPlans: arr(raw.earlier_plans).filter(isObject).map((p) => ({
        planId: str(p.plan_id),
        repairs: num(p.repairs) ?? 0,
        failedStep: typeof p.failed_step === 'string' ? p.failed_step : '',
        error: typeof p.error === 'string' ? p.error : '',
        parts: num(p.parts) ?? 0,
      })),
      steps: arr(raw.steps).filter(isObject).map((s) => ({
        id: str(s.step_id),
        tool: str(s.tool),
        target: str(s.target),
        status: str(s.status, 'PENDING'),
        attempts: num(s.attempts) ?? 0,
        optional: s.optional === true,
        error: str(s.error),
      })),
      validation: validation && {
        stale: validation.stale === true,
        passed: validation.passed === true,
        failures: arr(validation.failures).filter((f) => typeof f === 'string'),
        valid: typeof validation.valid === 'boolean' ? validation.valid : undefined,
        solids: num(validation.solids),
        volumeMm3: num(validation.volume_mm3),
        bbox: isObject(validation.bbox_mm) && ['x', 'y', 'z'].every((k) => num(validation.bbox_mm[k]) !== undefined) ? validation.bbox_mm : undefined,
      },
      exports: {
        stale: isObject(raw.exports) && raw.exports.stale === true,
        rev: typeof raw.exports?.rev === 'string' ? raw.exports.rev : '',
        files: arr(raw.exports?.files).filter((f) => isObject(f) && typeof f.path === 'string').map((f) => ({
          format: str(f.format),
          name: str(f.name),
          path: f.path,
          bytes: num(f.bytes),
          objects: num(f.reimport_objects),
          solids: num(f.reimport_solids),
          facets: num(f.reimport_facets),
          partCount: num(f.reimport_parts),
          parts: arr(f.parts).filter((p) => isObject(p) && typeof p.name === 'string').map((p) => ({ name: p.name, solids: num(p.solids), facets: num(p.facets), component: str(p.component), label: str(p.label) })),
          valid: typeof f.reimport_valid === 'boolean' ? f.reimport_valid : undefined,
          closed: typeof f.reimport_closed === 'boolean' ? f.reimport_closed : undefined,
          openEdges: num(f.reimport_open_edges),
          nonManifoldEdges: num(f.reimport_nonmanifold_edges),
          badParts: arr(f.reimport_bad_parts).filter((n) => typeof n === 'string' && n),
          internalRemoved: num(f.internal_facets_removed),
        })),
      },
      previews: {
        stale: isObject(raw.previews) && raw.previews.stale === true,
        rev: typeof raw.previews?.rev === 'string' ? raw.previews.rev : '',
        files: arr(raw.previews?.files).filter((f) => isObject(f) && typeof f.path === 'string').map((f) => ({ view: str(f.view), path: f.path })),
      },
      gate: isObject(raw.gate)
        ? { status: str(raw.gate.status, 'off'), open: raw.gate.open !== false, decision: typeof raw.gate.decision === 'string' ? raw.gate.decision : null, note: str(raw.gate.note) }
        : { status: 'off', open: true, decision: null, note: '' },
      limitations: arr(raw.limitations).filter((l) => typeof l === 'string' && l),
      review: review && {
        matches: review.matches === true,
        confidence: num(review.confidence),
        issues: arr(review.issues).filter(isObject).map((i) => ({ view: str(i.view), severity: i.severity === 'major' ? 'major' : 'minor', description: str(i.description) })),
      },
      components: arr(raw.components).filter(isObject).map((c) => ({ id: str(c.id), name: str(c.name), type: str(c.geometry_type), count: num(c.count) })),
    },
  }
}

/** 字节数转成易读的大小 */
export function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return ''
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${+(bytes / 1024).toFixed(bytes < 10 * 1024 ? 1 : 0)} KB`
  return `${+(bytes / 1024 / 1024).toFixed(1)} MB`
}

/** 毫米长度：1000 mm 以上用米 */
export function formatMm(mm) {
  if (!Number.isFinite(mm)) return ''
  const abs = Math.abs(mm)
  if (abs >= 1000) return `${+(mm / 1000).toFixed(2)} m`
  return `${+mm.toFixed(abs >= 100 ? 0 : 1)} mm`
}

/** 体积：立方毫米换成合适的单位 */
export function formatVolume(mm3) {
  if (!Number.isFinite(mm3)) return ''
  if (mm3 >= 1e9) return `${+(mm3 / 1e9).toFixed(2)} m³`
  if (mm3 >= 1e6) return `${+(mm3 / 1e6).toFixed(1)} L`
  return `${Math.round(mm3)} mm³`
}

/** 带千分位的整数 */
export const formatInt = (n) => (Number.isFinite(n) ? Math.round(n).toLocaleString('en-US') : '')

/** 包围盒的 x、y、z 排成"长 × 宽 × 高"，按最长边降序不合适（z 通常是轴向），保持 FreeCAD 的轴顺序 */
export function formatBbox(b) {
  if (!b) return ''
  const dims = [b.x, b.y, b.z]
  // 三个边用同一个单位：混着 mm 和 m 读起来很吃力。CAD 里习惯读毫米，超过 10 m 才换成米
  if (Math.max(...dims.map(Math.abs)) >= 10000) return `${dims.map((v) => +(v / 1000).toFixed(2)).join(' × ')} m`
  return `${dims.map((v) => +v.toFixed(Math.abs(v) >= 100 ? 0 : 1)).join(' × ')} mm`
}

/** 轮询清单的间隔：任务进行中 2.5 秒；已结束（完成或失败）8 秒，只为捕捉之后的修改和重新导出 */
export const pollInterval = (state) => (state === 'COMPLETED' || state === 'FAILED' ? 8000 : 2500)

/** 步骤的显示分类：用于步骤条的分组图标 */
const STEP_KIND = {
  cad_create_document: 'doc',
  cad_create_primitive: 'build',
  cad_create_sweep: 'build',
  cad_create_blade: 'build',
  cad_create_pattern: 'build',
  cad_create_linear_pattern: 'build',
  cad_assemble: 'assemble',
  cad_modify_component: 'build',
  cad_move_component: 'build',
  cad_rotate_component: 'build',
  cad_validate: 'check',
  cad_export: 'export',
  cad_render_preview: 'preview',
}
export const stepKind = (tool) => STEP_KIND[tool] ?? 'build'

/** 状态归并：进度条上只区分 完成 / 进行中 / 失败 / 待做 / 过时 */
export function stepTone(status) {
  if (status === 'COMPLETED') return 'done'
  if (status === 'RUNNING' || status === 'QUEUED') return 'active'
  if (status === 'FAILED') return 'failed'
  if (status === 'STALE') return 'stale'
  return 'todo'
}

/**
 * 整体阶段，决定页面主体显示什么。
 * building：还没有可看的模型（建模中、或刚失败还没有导出）
 * ready：有 STL 或 GLB 可以看
 * 失败时如果以前导出过模型，仍显示 ready，并在顶部提示失败原因。
 */
export function phaseOf(data) {
  // STL 和 GLB 都能显示模型：用户可能只导出了其中一种
  const hasMesh = data.exports.files.some((f) => f.format === 'STL' || f.format === 'GLB')
  if (hasMesh) return 'ready'
  return data.state === 'FAILED' ? 'failed' : 'building'
}

/** 总览一行：状态徽标的文案键和色调 */
export function badgeOf(data) {
  if (data.state === 'FAILED') return { key: 'failed', tone: 'bad' }
  // 等预览自评或等用户决定：不是“完成”，也不是“建模中”
  if (data.state === 'REVIEWING') return data.gate?.status === 'blocked' ? { key: 'needsDecision', tone: 'warn' } : { key: 'reviewing', tone: 'active' }
  if (data.validation?.stale || data.exports.stale) return { key: 'stale', tone: 'warn' }
  if (data.state === 'COMPLETED') return { key: data.validation && !data.validation.passed ? 'checkFailed' : 'completed', tone: data.validation && !data.validation.passed ? 'bad' : 'ok' }
  return { key: 'running', tone: 'active' }
}

/** 取某个格式的导出文件 */
export const exportOf = (data, format) => data.exports.files.find((f) => f.format === format)

/**
 * 导出文件的质量提示：目前只有 STL 网格不闭合。返回 { shared 被 3 个以上面共用的边数, open 只有一个面的边数, parts 部件名 }，没有问题返回 null。
 * 展示用的任务仍然可以交付；要 3D 打印的话，这一项不过就不能用。
 */
export function meshIssue(data) {
  const stl = exportOf(data, 'STL')
  if (!stl || stl.closed !== false) return null
  return { shared: stl.nonManifoldEdges ?? 0, open: stl.openEdges ?? 0, parts: stl.badParts }
}

/** 视角在 UI 里的显示顺序 */
const VIEW_ORDER = ['iso', 'front', 'side', 'top']
export const sortViews = (files) => [...files].sort((a, b) => (VIEW_ORDER.indexOf(a.view) + 1 || 99) - (VIEW_ORDER.indexOf(b.view) + 1 || 99))

/**
 * 二进制 STL 的面片数检查：头部 80 字节 + 4 字节面片数 + 每片 50 字节。
 * 大小对不上说明文件被截断或是 ASCII STL（这个流程只会导出二进制 STL），查看器要给出明确错误而不是画出乱码。
 * 返回面片数，不合法返回 -1。
 */
export function stlFacets(bytes) {
  if (!bytes || bytes.byteLength < 84) return -1
  const count = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength).getUint32(80, true)
  return 84 + count * 50 === bytes.byteLength ? count : -1
}

/** 点击/悬停时用的组件名映射：组件 id 到中文名 */
export const componentName = (data, id) => data.components.find((c) => c.id === id)?.name || id

// ---------------------------------------------------------------- 文件地址
// 与 DSH 的 sessionFileAddress / parseFileAddress 一致：工作目录内的绝对路径转成相对路径，其余保持绝对路径，都挂在会话下。

const FILE_PREFIX = 'dsh-resource://file/session/'
const encodeSegment = (segment) => encodeURIComponent(segment).replace(/%3A/gi, ':')

export function sessionFileAddress(sessionId, cwd, path) {
  const normalized = path.replace(/\\/g, '/').replace(/^(?:\.\/)+/, '')
  const root = typeof cwd === 'string' ? cwd.replace(/\\/g, '/').replace(/\/+$/, '') : ''
  const relative = root && normalized.startsWith(`${root}/`) ? normalized.slice(root.length + 1) : normalized
  return `${FILE_PREFIX}${encodeSegment(sessionId)}/${relative.split('/').map(encodeSegment).join('/')}`
}

/** 解析会话文件地址，格式不对返回 undefined */
export function parseSessionFileAddress(address) {
  if (typeof address !== 'string' || !address.startsWith(FILE_PREFIX)) return undefined
  try {
    const end = address.search(/[?#]/)
    const [id, ...segments] = address.slice(FILE_PREFIX.length, end === -1 ? undefined : end).split('/')
    if (!id || segments.length === 0) return undefined
    return { sessionId: decodeURIComponent(id), path: segments.map(decodeURIComponent).join('/') }
  } catch {
    return undefined
  }
}

/** 标签页标题用：文档名（去掉 .cad.json），取不到时用文件名 */
export function documentNameOf(path) {
  const base = String(path).replace(/\\/g, '/').split('/').pop() ?? ''
  return base.toLowerCase().endsWith(RESULT_SUFFIX) ? base.slice(0, -RESULT_SUFFIX.length) : base
}

// ---------------------------------------------------------------- cad_job_status 的结果文本（lib/tools.js 的 statusText）

/**
 * 解析 cad_job_status 的结果文本，对话里的进度卡片用它。认不出格式时返回 { ok: false }。
 * 文本的首行：任务 job-xxx：STATE，必做步骤 a/b 已完成。
 */
export function parseStatusText(text) {
  const head = /^任务 (job-[0-9a-f]{12})：([A-Z]+)，必做步骤 (\d+)\/(\d+) 已完成/m.exec(text)
  if (!head) return { ok: false }
  const failed = /^失败：(\S+?)（(\w+)）(?:：(.*))?$/m.exec(text)
  return {
    ok: true,
    jobId: head[1],
    state: head[2],
    done: Number(head[3]),
    total: Number(head[4]),
    resultFile: /^结果页清单：(.+)$/m.exec(text)?.[1]?.trim() ?? '',
    failed: failed ? { step: failed[1], tool: failed[2], error: (failed[3] ?? '').trim() } : null,
  }
}

/** text-pages 内容是否已经读完整：没读完时解析 JSON 会得到半截内容，要等 eof */
export const manifestText = (content) => (content?.kind === 'text' && content.eof ? content.text : content?.kind === 'bytes' ? new TextDecoder().decode(content.data) : '')

// ---------------------------------------------------------------- 部件分组和配色

/**
 * 把 GLB 的部件分组：对应同一个场景组件的部件成一组（CompressorStage01..08 -> 多级轴流压气机转子），
 * 对不上场景组件的部件各自成组。按首次出现的顺序。parts 每项至少有 name，可有 component 和 label。
 * 返回 [{ key, title, ids }]，ids 是 parts 里的下标。
 */
export function groupParts(parts) {
  const groups = new Map()
  parts.forEach((part, index) => {
    const key = part.component ? `c:${part.component}` : `n:${part.name}`
    let group = groups.get(key)
    if (!group) groups.set(key, (group = { key, title: part.label || part.name, ids: [] }))
    group.ids.push(index)
  })
  return [...groups.values()]
}

/** 列表里一行的主标题：组里只有一个部件时用中文名，多个部件时用各自的组件名区分 */
export const partTitle = (part, group) => (group.ids.length > 1 ? part.name : part.label || part.name)

/** 部件配色：每一组一个颜色，同组的部件同色。颜色偏柔和，深浅主题下都能看清 */
export const PALETTE = ['#6f95c4', '#d99a5e', '#6dbb94', '#b78ccb', '#cdb85c', '#5eb7c9', '#cc7487', '#92a56b', '#7f88d1', '#c99a76']
export const groupColor = (groupIndex) => PALETTE[groupIndex % PALETTE.length]

/** 部件下标 -> 颜色：同一组的部件同色。查看器按下标上色 */
export function colorsByIndex(groups) {
  const colors = {}
  groups.forEach((group, groupIndex) => {
    for (const id of group.ids) colors[id] = groupColor(groupIndex)
  })
  return colors
}

/** 选中集合的一行说明：选中一个部件显示它的名字，选中一组显示组名和数量 */
export function selectionTitle(parts, groups, selected) {
  if (selected.size === 0) return null
  const ids = [...selected]
  if (ids.length === 1) {
    const part = parts[ids[0]]
    if (!part) return null
    const group = groups.find((g) => g.ids.includes(ids[0]))
    return { title: group ? partTitle(part, group) : part.name, detail: part.name, solids: part.solids, facets: part.facets }
  }
  const group = groups.find((g) => g.ids.length === ids.length && g.ids.every((id) => selected.has(id)))
  return { title: group?.title ?? '', detail: '', count: ids.length }
}

// ---------------------------------------------------------------- GLB 解析
// 与 runtime/freecad/geometry/glb.py 对称：只认那里写出的结构（单个内嵌缓冲区、每个节点一个三角形图元、
// 位置是紧密排列的 32 位浮点、索引是 16 或 32 位无符号整数）。认不出的结构返回 { ok: false }，不抛错。
// 返回的顶点是文件里的原始值（毫米、Z 向上），根节点的单位和朝向变换被丢弃，和 STL 用同一套坐标。

const GLB_MAGIC = 0x46546c67
const CHUNK_JSON = 0x4e4f534a
const CHUNK_BIN = 0x004e4942
const FLOAT = 5126
const U16 = 5123
const U32 = 5125

function accessorData(doc, bin, index, wantType, componentTypes) {
  const a = doc.accessors?.[index]
  if (!a || a.type !== wantType || !componentTypes.includes(a.componentType) || a.sparse || a.normalized) return null
  const view = doc.bufferViews?.[a.bufferView]
  if (!view || (view.buffer ?? 0) !== 0) return null
  const size = a.componentType === U16 ? 2 : 4
  const width = wantType === 'VEC3' ? 3 : 1
  if (view.byteStride !== undefined && view.byteStride !== size * width) return null
  const start = (view.byteOffset ?? 0) + (a.byteOffset ?? 0)
  const count = a.count * width
  const end = start + count * size
  // 偏移必须按元素宽度对齐才能直接建类型化数组视图；越界的范围一律拒绝
  if (!(a.count >= 1) || start % size || end > bin.byteLength || end > (view.byteOffset ?? 0) + view.byteLength) return null
  const buffer = bin.buffer.slice(bin.byteOffset + start, bin.byteOffset + end)
  return a.componentType === FLOAT ? new Float32Array(buffer) : a.componentType === U16 ? new Uint16Array(buffer) : new Uint32Array(buffer)
}

/**
 * 解析 GLB。成功返回 { ok: true, parts: [{ name, positions: Float32Array, indices: Uint16Array|Uint32Array, extras }] }，
 * parts 按场景里节点的顺序，下标就是部件下标（和清单里 exports 的 parts 顺序一致）。
 */
export function parseGlb(bytes) {
  try {
    if (!bytes || bytes.byteLength < 20) return { ok: false }
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength)
    if (view.getUint32(0, true) !== GLB_MAGIC || view.getUint32(4, true) !== 2 || view.getUint32(8, true) !== bytes.byteLength) return { ok: false }
    let offset = 12
    let json = null
    let bin = null
    while (offset + 8 <= bytes.byteLength) {
      const size = view.getUint32(offset, true)
      const kind = view.getUint32(offset + 4, true)
      offset += 8
      if (size % 4 || offset + size > bytes.byteLength) return { ok: false }
      const body = new Uint8Array(bytes.buffer, bytes.byteOffset + offset, size)
      if (kind === CHUNK_JSON && json === null) json = JSON.parse(new TextDecoder().decode(body))
      else if (kind === CHUNK_BIN && bin === null) bin = body
      offset += size
    }
    if (!json || !bin) return { ok: false }

    const order = []
    const seen = new Set()
    const walk = (index) => {
      if (seen.has(index)) throw new Error('节点树有环')
      seen.add(index)
      const node = json.nodes[index]
      if (node.mesh !== undefined) order.push(node)
      for (const child of node.children ?? []) walk(child)
    }
    for (const root of json.scenes[json.scene ?? 0].nodes) walk(root)

    const parts = []
    for (const node of order) {
      const primitives = json.meshes[node.mesh].primitives
      const p = primitives.length === 1 ? primitives[0] : null
      if (!p || (p.mode ?? 4) !== 4) return { ok: false }
      const positions = accessorData(json, bin, p.attributes.POSITION, 'VEC3', [FLOAT])
      const indices = accessorData(json, bin, p.indices, 'SCALAR', [U16, U32])
      if (!positions || !indices || indices.length % 3) return { ok: false }
      const vertexCount = positions.length / 3
      for (let i = 0; i < indices.length; i += 1) if (indices[i] >= vertexCount) return { ok: false }
      parts.push({ name: typeof node.name === 'string' ? node.name : '', positions, indices, extras: node.extras ?? {} })
    }
    return parts.length ? { ok: true, parts } : { ok: false }
  } catch {
    return { ok: false }
  }
}

// ---------------------------------------------------------------- 规划之前的阶段和尺寸确认

/** 规划之前页面显示什么：分析、规划中、等确认、可以规划。有计划之后 stage 是 modeling，走原来的结果页 */
export const earlyPhaseOf = (data) => (data.stepsTotal === 0 && data.stage !== 'modeling' ? data.stage : 'modeling')

/** 规划已用时（秒）。planningSince 是 ISO 时间；解析不了或在未来返回 0 */
export function planningElapsed(planningSince, now = Date.now()) {
  const since = Date.parse(planningSince ?? '')
  return Number.isFinite(since) && since <= now ? Math.floor((now - since) / 1000) : 0
}

/** 已用时的显示：不到一分钟写秒，之后写分秒 */
export function formatElapsed(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return ''
  if (seconds < 60) return `${seconds}s`
  return `${Math.floor(seconds / 60)}m ${String(seconds % 60).padStart(2, '0')}s`
}

const ASSEMBLY = 'assembly'
const DIM_NUMBER = /^-?\d+(\.\d+)?$/

/**
 * 尺寸范围检查，与 lib/contracts.js 的 rangeError 保持一致（tests/js/client-model.test.js 逐条对照）。
 * 用户在页面里输入时实时提示，结论必须和提交时 cad_confirm_dimensions 一致，否则页面说可以、提交却被拒绝。
 */
export function dimensionRangeError(dim) {
  const label = `${dim.component_id}.${dim.name}`
  if (dim.source === 'unknown') return undefined
  if (dim.unit === 'mm' && !(dim.value > 0 && dim.value <= 100_000)) return `${label} = ${dim.value} mm 不合理，应大于 0 且不超过 100000`
  if (dim.unit === 'deg' && !(Math.abs(dim.value) <= 360)) return `${label} = ${dim.value}° 超出 ±360°`
  if (dim.unit === 'count' && !(Number.isInteger(dim.value) && dim.value >= 1 && dim.value <= 1000)) return `${label} = ${dim.value} 不是 1 到 1000 的整数`
  return undefined
}

/**
 * 跨尺寸的规则，与 lib/contracts.js 的 sanityErrors 保持一致。目前只有轴流风扇转子：轮毂直径小于风扇直径，扭转角不超过 ±90°。
 * dims 是“采用草稿之后”的尺寸清单。返回 [{ message, keys }]，keys 是涉及的尺寸，用来把提示挂到对应的行上。
 */
export function crossErrors(machineType, dims) {
  if (machineType !== 'axial_fan_rotor') return []
  const find = (componentId, name) => dims.find((d) => d.component_id === componentId && d.name === name)
  const errors = []
  const fan = find(ASSEMBLY, 'fan_diameter')
  const hub = find('Hub', 'diameter')
  if (fan && hub && fan.source !== 'unknown' && hub.source !== 'unknown' && !(hub.value < fan.value)) {
    errors.push({ message: `轮毂直径 ${hub.value} mm 必须小于风扇直径 ${fan.value} mm`, keys: [`${fan.component_id}.${fan.name}`, `${hub.component_id}.${hub.name}`] })
  }
  const twist = find('Blade', 'twist_angle')
  if (twist && twist.source !== 'unknown' && Math.abs(twist.value) > 90) {
    errors.push({ message: `叶片扭转角 ${twist.value}° 超出 ±90°`, keys: [`${twist.component_id}.${twist.name}`] })
  }
  return errors
}

/**
 * Scene 的尺寸变成确认页的行。状态：
 *   confirmed  用户确认过或图上标注了，不需要再确认
 *   needs      有候选值（模型估算），等用户采用或修改
 *   missing    没有候选值，必须由用户填写
 *   adopted    草稿里填了有效值，等用户把它发给对话
 *   invalid    草稿没通过校验
 * drafts：{ '组件.名称': '文本' }。草稿只在页面里，不写任何文件，关掉页面就没了。
 */
export function dimensionRows(scene, drafts = {}) {
  const rows = scene.dimensions.map((d) => {
    const key = `${d.component_id}.${d.name}`
    const settled = d.source === 'user_input' || d.source === 'image_label'
    const candidate = d.source === 'unknown' ? null : d.value
    const text = Object.hasOwn(drafts, key) ? String(drafts[key]).trim() : null
    let status
    let error = null
    let parsed = null
    if (text === null || text === '') {
      status = settled ? 'confirmed' : candidate !== null ? 'needs' : 'missing'
    } else if (!DIM_NUMBER.test(text)) {
      status = 'invalid'
      error = '请输入数字'
    } else {
      parsed = Number(text)
      error = dimensionRangeError({ component_id: d.component_id, name: d.name, unit: d.unit, value: parsed, source: 'user_input' }) ?? null
      status = error ? 'invalid' : settled && parsed === d.value ? 'confirmed' : 'adopted'
    }
    return { key, componentId: d.component_id, name: d.name, unit: d.unit, source: d.source, confidence: d.confidence, candidate, settled, status, parsed, error, draft: text }
  })
  // 跨尺寸的规则：按提交时的校验方式，把已采用的值写进尺寸清单副本再查，涉及的行标为有误
  const applied = scene.dimensions.map((d, i) => (rows[i].status === 'adopted' ? { ...d, value: rows[i].parsed, source: 'user_input' } : d))
  const byKey = new Map(rows.map((r) => [r.key, r]))
  for (const e of crossErrors(scene.machineType ?? scene.machine_type, applied)) {
    for (const key of e.keys) {
      const row = byKey.get(key)
      if (!row) continue
      row.error = row.error ? `${row.error}；${e.message}` : e.message
      if (row.status === 'adopted') row.status = 'invalid'
    }
  }
  return rows
}

/** 汇总：每种状态多少项，以及还没确认的数量（needs + missing + invalid，规划要求它为 0） */
export function dimensionSummary(rows) {
  const summary = { total: rows.length, confirmed: 0, adopted: 0, needs: 0, missing: 0, invalid: 0 }
  for (const r of rows) summary[r.status] += 1
  return { ...summary, left: summary.needs + summary.missing + summary.invalid }
}

/** 按组件分组，保持 Scene 里的顺序；整机尺寸（assembly）放最前 */
export function groupDimensions(scene, rows) {
  const names = new Map(scene.components.map((c) => [c.id, c.name]))
  const order = [...(rows.some((r) => r.componentId === ASSEMBLY) ? [ASSEMBLY] : []), ...scene.components.map((c) => c.id)]
  return order
    .map((id) => ({ id, name: id === ASSEMBLY ? '整机' : (names.get(id) ?? id), rows: rows.filter((r) => r.componentId === id) }))
    .filter((g) => g.rows.length)
}

/** 采用全部候选值：把还在等确认、有候选值且候选值本身合法的行写进草稿。返回新草稿和采用、跳过的数量 */
export function adoptCandidates(rows, drafts, only = () => true) {
  const next = { ...drafts }
  let adopted = 0
  let skipped = 0
  for (const r of rows) {
    if (r.status !== 'needs' || r.candidate === null || !only(r)) continue
    const bad = dimensionRangeError({ component_id: r.componentId, name: r.name, unit: r.unit, value: r.candidate, source: 'user_input' })
    if (bad) skipped += 1
    else {
      next[r.key] = String(r.candidate)
      adopted += 1
    }
  }
  return { drafts: next, adopted, skipped }
}

/**
 * 把草稿整理成一段给对话的文字：用户复制后发给助手，助手照着调用 cad_confirm_dimensions。
 * 每一项都写明组件、名称、数值，并区分“你改过的”和“照用估算值的”，让用户在发送前就看清楚自己确认了什么。
 * 没有可发送的草稿返回空字符串。
 */
export function confirmationText(jobId, rows) {
  const adopted = rows.filter((r) => r.status === 'adopted')
  if (!adopted.length) return ''
  const changed = adopted.filter((r) => r.parsed !== r.candidate)
  const asIs = adopted.filter((r) => r.parsed === r.candidate)
  const line = (r) => `- ${r.componentId}.${r.name} = ${r.parsed} ${r.unit === 'deg' ? '°' : r.unit === 'count' ? '个' : r.unit}`
  return [
    `我确认任务 ${jobId} 的下列尺寸，请用 cad_confirm_dimensions 写回：`,
    ...(changed.length ? ['我修改或填写的：', ...changed.map(line)] : []),
    ...(asIs.length ? ['照用模型估算值的：', ...asIs.map(line)] : []),
  ].join('\n')
}

// ---------------------------------------------------------------- 组件关系图

import '../ui/layout.js'

/**
 * 关系图布局。ui/layout.js 是纯函数（输入 Scene，输出节点位置和连线），原型页和这里共用同一份，不重写。
 * scene 是清单里的 Scene 摘要（dimensionRows 吃的同一个对象）。
 */
export function graphLayout(scene) {
  const layout = globalThis.CadLayout?.layoutGraph
  if (!layout) return null
  const hasAssembly = scene.dimensions.some((d) => d.component_id === ASSEMBLY)
  return layout({ components: scene.components.map((c) => ({ id: c.id, name: c.name, geometry_type: c.geometryType, count: c.count })), relations: scene.relations }, { hasAssembly })
}
