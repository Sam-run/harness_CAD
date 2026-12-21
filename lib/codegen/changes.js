// 两个版本之间的零件变化清单。纯函数，不依赖 FreeCAD 和文件系统。
//
// 判定用体积和包围盒，不用零件名，因为同一个零件可能被重命名。配对顺序：
// 1. 同名优先；
// 2. 剩下的按“包围盒中心距离最近且体积相近”贪心配对，配上的算重命名（再看有没有变化）；
// 3. 配不上的，旧版里的算删除，新版里的算新增。
// 变化阈值：体积变化超过 2%，或包围盒中心位移超过 1 mm。

export const VOLUME_TOLERANCE = 0.02
export const SHIFT_TOLERANCE_MM = 1.0
// 重命名配对的条件：体积比不超过 RENAME_VOLUME_RATIO，中心距离不超过 RENAME_MAX_DISTANCE_MM
export const RENAME_VOLUME_RATIO = 1.5
export const RENAME_MAX_DISTANCE_MM = 20.0
// 和 runtime/freecad/script_runner.py 的 CONTACT_MM 一致：块间距离不超过它，几乎是贴着的
export const GAP_TOUCH_MM = 0.5

const center = (part) => [0, 1, 2].map((i) => (part.min[i] + part.max[i]) / 2)

function distance(a, b) {
  const ca = center(a)
  const cb = center(b)
  return Math.sqrt(ca.reduce((sum, x, i) => sum + (x - cb[i]) ** 2, 0))
}

function volumeRatio(a, b) {
  const va = a.volume_mm3
  const vb = b.volume_mm3
  if (!(va > 0) || !(vb > 0)) return Infinity
  return Math.max(va, vb) / Math.min(va, vb)
}

const round1 = (x) => Math.round(x * 10) / 10

/** 新旧零件的差异。没有超过阈值的变化返回 null */
function delta(oldPart, newPart) {
  const out = {}
  if (oldPart.volume_mm3 > 0) {
    const pct = (newPart.volume_mm3 - oldPart.volume_mm3) / oldPart.volume_mm3
    if (Math.abs(pct) > VOLUME_TOLERANCE) out.volume_pct = round1(pct * 100)
  }
  const shift = distance(oldPart, newPart)
  if (shift > SHIFT_TOLERANCE_MM) out.shift_mm = round1(shift)
  return Object.keys(out).length ? out : null
}

const byCode = (a, b) => (a < b ? -1 : a > b ? 1 : 0)

/**
 * 返回 { first, added, removed, renamed, modified, unchanged }。
 * oldParts、newParts 是 { 零件名: { min, max, volume_mm3, ... } }。oldParts 为空表示没有上一版，
 * 此时返回 first: true，所有零件都不标记为新增（第一版没有“变化”可言）。
 */
export function computeChanges(oldParts, newParts) {
  if (!oldParts || Object.keys(oldParts).length === 0) {
    return { first: true, added: [], removed: [], renamed: [], modified: {}, unchanged: Object.keys(newParts).sort(byCode) }
  }
  const modified = {}
  const unchanged = []
  for (const name of Object.keys(oldParts).filter((n) => n in newParts).sort(byCode)) {
    const d = delta(oldParts[name], newParts[name])
    if (d) modified[name] = d
    else unchanged.push(name)
  }
  const oldLeft = Object.fromEntries(Object.entries(oldParts).filter(([n]) => !(n in newParts)))
  const newLeft = Object.fromEntries(Object.entries(newParts).filter(([n]) => !(n in oldParts)))

  const candidates = []
  for (const [on, op] of Object.entries(oldLeft)) {
    for (const [nn, np] of Object.entries(newLeft)) {
      const dist = distance(op, np)
      if (dist <= RENAME_MAX_DISTANCE_MM && volumeRatio(op, np) <= RENAME_VOLUME_RATIO) candidates.push([dist, on, nn])
    }
  }
  candidates.sort((a, b) => a[0] - b[0] || byCode(a[1], b[1]) || byCode(a[2], b[2]))
  const usedOld = new Set()
  const usedNew = new Set()
  const renamed = []
  for (const [, on, nn] of candidates) {
    if (usedOld.has(on) || usedNew.has(nn)) continue
    usedOld.add(on)
    usedNew.add(nn)
    renamed.push({ from: on, to: nn, ...(delta(oldLeft[on], newLeft[nn]) ?? {}) })
  }
  return {
    first: false,
    added: Object.keys(newLeft).filter((n) => !usedNew.has(n)).sort(byCode),
    removed: Object.keys(oldLeft).filter((n) => !usedOld.has(n)).sort(byCode),
    renamed: renamed.sort((a, b) => byCode(a.from, b.from)),
    modified,
    unchanged,
  }
}

const signed = (x) => `${x >= 0 ? '+' : ''}${x}`

function deltaText(d) {
  const bits = []
  if ('volume_pct' in d) bits.push(`体积 ${signed(d.volume_pct)}%`)
  if ('shift_mm' in d) bits.push(`位移 ${d.shift_mm} mm`)
  return bits.join('，')
}

/** 给模型看的一段中文，逐零件列出变化。没有上一版时说明这是第一版 */
export function describeChanges(changes) {
  if (changes.first) return '这是第一个版本，没有可比较的上一版。'
  const lines = []
  for (const name of changes.added) lines.push(`新增零件 ${name}`)
  for (const name of changes.removed) lines.push(`删除零件 ${name}`)
  for (const r of changes.renamed) {
    const extra = deltaText(r)
    lines.push(`零件 ${r.from} 改名为 ${r.to}${extra ? `（${extra}）` : ''}`)
  }
  for (const [name, d] of Object.entries(changes.modified)) lines.push(`零件 ${name}：${deltaText(d)}`)
  if (!lines.length) return `与上一版相比，${changes.unchanged.length} 个零件都没有变化（体积变化不超过 2%，位移不超过 1 mm）。`
  lines.push(`其余 ${changes.unchanged.length} 个零件没有变化。`)
  return `与上一版相比：${lines.join('；')}`
}

/** 变化清单里被动过的零件总数（页面显示用） */
export function changedCount(changes) {
  return Object.keys(changes.modified).length + changes.added.length + changes.removed.length + changes.renamed.length
}

/** 把节点算出的块间距离写成一句话：哪一块、占多大、离最大一块多远。没有就返回空串 */
function gapText(gaps) {
  if (!Array.isArray(gaps) || gaps.length === 0) return ''
  const pieces = gaps.map((g) => {
    const [x, y, z] = g.center.map((v) => Math.round(v))
    const where = `中心在 (${x}, ${y}, ${z})，体积占 ${g.volume_pct}%`
    if (g.gap_mm <= GAP_TOUCH_MM) return `${where}，和最大一块几乎贴着（距离 ${g.gap_mm} mm，多半只是点接触或共面，没有真正熔合）`
    return `${where}，离最大一块 ${g.gap_mm} mm（中间有缝）`
  })
  return `其中${pieces.join('；')}。`
}

/**
 * 零件的实体块数和上一次比变了的提示。
 *
 * 只报变化，不报现状：一排杆、一对按键本来就是多块，每次都提示会变成噪音，模型学会忽略。
 * 块数变多通常是轮廓留了缝或布尔运算的几块没有重叠，工具的连通性检查看不出来：断开的几块只要各自碰到别的零件，
 * 整个零件就仍算“连上”。没有上一版（第一次运行）时没有可比的，不提示。
 */
export function solidCountNotices(oldParts, newParts) {
  if (!oldParts || Object.keys(oldParts).length === 0) return []
  const notices = []
  for (const name of Object.keys(oldParts).filter((n) => n in newParts).sort(byCode)) {
    const before = oldParts[name].solids ?? 1
    const after = newParts[name].solids ?? 1
    if (after > before) {
      notices.push(
        `零件 ${name} 的实体块数从 ${before} 变成 ${after}，现在由 ${after} 块分开的实体组成。${gapText(newParts[name].solid_gaps)}` +
          '如果它本该是一整块（一块板、一个环），检查轮廓有没有留缝、布尔运算的几块有没有重叠；如果是有意拆成几块，可以忽略。',
      )
    } else if (after < before) {
      notices.push(`零件 ${name} 的实体块数从 ${before} 变成 ${after}，核对数量是否符合预期（成排的根数、左右两侧）。`)
    }
  }
  return notices
}
