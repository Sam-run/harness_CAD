// 结果页的纯逻辑：清单解析、文件大小和数字格式、文件地址、部件分组、GLB 解析。
// 不依赖 three.js 和 React，可以直接在 Node 里测试（tests/js/client-model.test.js）。
// 清单由 lib/codegen/manifest.js 生成，两边的字段约定由那个测试核对。

export const RESULT_SUFFIX = '.cad.json'
export const SUPPORTED_SCHEMA = 2

/** 是不是结果页清单：路径以 .cad.json 结尾（不区分大小写） */
export const isResultFile = (path) => typeof path === 'string' && path.toLowerCase().endsWith(RESULT_SUFFIX)

const isObject = (v) => v !== null && typeof v === 'object' && !Array.isArray(v)
const arr = (v) => (Array.isArray(v) ? v : [])
const str = (v, fallback = '') => (typeof v === 'string' ? v : fallback)
const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : undefined)
const triple = (v) => (Array.isArray(v) && v.length === 3 && v.every((n) => num(n) !== undefined) ? v : undefined)
const strings = (v) => arr(v).filter((s) => typeof s === 'string' && s)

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
  const check = isObject(raw.check) ? raw.check : null
  const bbox = isObject(check?.bbox_mm) && ['x', 'y', 'z'].every((k) => num(check.bbox_mm[k]) !== undefined) ? check.bbox_mm : undefined
  return {
    ok: true,
    data: {
      jobId: str(raw.job_id),
      state: str(raw.state),
      request: str(raw.request),
      error: typeof raw.error === 'string' && raw.error ? raw.error : null,
      // 建模中：本轮正在跑第几次运行，和这一步开始的时间
      progress: isObject(raw.progress) ? { run: num(raw.progress.run) ?? 0, since: typeof raw.progress.since === 'string' ? raw.progress.since : null } : null,
      version: num(raw.version) ?? null,
      document: str(raw.document),
      parts: arr(raw.parts).filter((p) => isObject(p) && typeof p.name === 'string' && p.name).map((p) => ({ name: p.name, size: triple(p.size), volumeMm3: num(p.volume_mm3), solids: num(p.solids) ?? 1 })),
      check: check && {
        parts: num(check.parts) ?? 0,
        solids: num(check.solids),
        volumeMm3: num(check.volume_mm3),
        bbox,
        isolated: strings(check.isolated),
        unchecked: strings(check.unchecked),
        notices: strings(check.notices),
        previewError: typeof check.preview_error === 'string' && check.preview_error ? check.preview_error : '',
      },
      changes: isObject(raw.changes) ? { text: str(raw.changes.text), count: num(raw.changes.count) ?? 0 } : null,
      exports: {
        rev: typeof raw.exports?.rev === 'string' ? raw.exports.rev : '',
        files: arr(raw.exports?.files).filter((f) => isObject(f) && typeof f.path === 'string').map((f) => ({
          format: str(f.format),
          name: str(f.name),
          path: f.path,
          bytes: num(f.bytes),
          objects: num(f.objects),
          solids: num(f.solids),
          facets: num(f.facets),
          closed: typeof f.closed === 'boolean' ? f.closed : undefined,
          parts: arr(f.parts).filter((p) => isObject(p) && typeof p.name === 'string').map((p) => ({ name: p.name, solids: num(p.solids), facets: num(p.facets), component: str(p.component), label: str(p.label) })),
        })),
      },
      previews: {
        rev: typeof raw.previews?.rev === 'string' ? raw.previews.rev : '',
        files: arr(raw.previews?.files).filter((f) => isObject(f) && typeof f.path === 'string').map((f) => ({ view: str(f.view), path: f.path })),
      },
      versions: arr(raw.versions).filter((v) => isObject(v) && num(v.version) !== undefined).map((v) => ({ version: v.version, turn: num(v.turn) ?? 0, at: str(v.at), parts: num(v.parts) ?? 0, change: str(v.change) })),
      // 最近一轮每次运行的结果：running 运行中、ok 成功、fail 失败（代码报错或被静态检查拒绝）
      process: arr(raw.process).filter(isObject).map((p) => ({ n: num(p.n) ?? 0, state: ['running', 'ok', 'fail'].includes(p.state) ? p.state : 'running', notCounted: p.not_counted === true, elapsed: num(p.elapsed_s), error: str(p.error) })),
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

/** 轮询清单的间隔：建模中 2.5 秒；已结束 8 秒，只为捕捉之后追问带来的新版本 */
export const pollInterval = (state) => (state === 'DONE' || state === 'FAILED' ? 8000 : 2500)

/**
 * 整体阶段，决定页面主体显示什么。
 * ready：有 STL、GLB 或预览图可以看（失败时如果以前有过模型，仍显示 ready，并在顶部提示失败原因）
 * building：建模中，还没有可看的模型
 * failed：失败，也没有可看的模型
 * empty：这一轮正常结束，但没有生成模型（例如模型只回答了问题）
 */
export function phaseOf(data) {
  // STL 和 GLB 都能显示模型：可能只导出了其中一种
  if (data.exports.files.some((f) => f.format === 'STL' || f.format === 'GLB') || data.previews.files.length > 0) return 'ready'
  if (data.state === 'FAILED') return 'failed'
  return data.state === 'RUNNING' ? 'building' : 'empty'
}

/** 总览一行：状态徽标的文案键和色调 */
export function badgeOf(data) {
  if (data.state === 'FAILED') return { key: 'failed', tone: 'bad' }
  if (data.state === 'RUNNING') return { key: 'running', tone: 'active' }
  return data.version === null ? { key: 'noModel', tone: 'warn' } : { key: 'completed', tone: 'ok' }
}

/** 取某个格式的导出文件 */
export const exportOf = (data, format) => data.exports.files.find((f) => f.format === format)

/** STL 网格不闭合时为真。展示不受影响；要 3D 打印，这个文件需要先修复 */
export const meshOpen = (data) => exportOf(data, 'STL')?.closed === false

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

// ---------------------------------------------------------------- 工具结果文本（lib/codegen/tools.js 的 statusText）

/**
 * 解析 cad_build_model / cad_job_status 的结果文本，对话里的卡片用它。认不出格式时返回 { ok: false }。
 * 文本的首行：任务 job-xxx：DONE，当前版本 v2，……（没有版本时是“还没有可用版本”）；另有一行“结果页清单：路径”。
 */
export function parseStatusText(text) {
  const head = /^任务 (job-[0-9a-f]{12})：(RUNNING|DONE|FAILED)，(?:当前版本 v(\d+)|还没有可用版本)/m.exec(text)
  if (!head) return { ok: false }
  return {
    ok: true,
    jobId: head[1],
    state: head[2],
    version: head[3] === undefined ? null : Number(head[3]),
    resultFile: /^结果页清单：(.+)$/m.exec(text)?.[1]?.trim() ?? '',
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

// ---------------------------------------------------------------- 已用时

/** 从 since（ISO 时间）到 now 过了几秒。解析不了或在未来返回 0 */
export function elapsedSince(since, now = Date.now()) {
  const start = Date.parse(since ?? '')
  return Number.isFinite(start) && start <= now ? Math.floor((now - start) / 1000) : 0
}

/** 已用时的显示：不到一分钟写秒，之后写分秒 */
export function formatElapsed(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return ''
  if (seconds < 60) return `${seconds}s`
  return `${Math.floor(seconds / 60)}m ${String(seconds % 60).padStart(2, '0')}s`
}
