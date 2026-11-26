// 组件关系图的布局。纯函数：输入 Scene，输出每个节点的位置和连线，不碰 DOM。
// 浏览器用 <script> 载入（挂到 globalThis.CadLayout），Node 测试用 import 载入。
//
// 布局沿机器轴线展开，关系类型决定画法，不对每条关系都连线（12 个组件 20 条关系全连会变成一团）：
//   connected / adjacent   主链：按先后顺序从左到右排成一行，实线或虚线箭头
//   pattern_of             阵列：叶片之类的子组件放在被阵列的组件正下方，点线相连
//   coaxial / rotates_about  同轴：多个组件共用同一个轴组件时，画成贯穿它们的轴条，成员上方标圆点；
//                          绕轴旋转的组件用 rotating 标出，不连线
//   contains               包含：容器组件画成虚线框，框住整张图
// 其余没有位置信息的组件放在最下面一行。

;(function (root) {
  'use strict'

  const C = Object.freeze({
    nodeW: 112,
    nodeH: 68,
    gapX: 30,
    gapY: 12,
    left: 8,
    framePad: 14,
    chipH: 26,
    chipW: 132,
    bandGap: 8,
    labelH: 24,
    labelW: 176,
    pillH: 26,
    pillGap: 16,
    bladeGap: 46,
  })

  // 估算 12px 文字的宽度：CJK 字符约 12，其余约 6。偏大一点没关系，只用来给标签留够空间
  const textWidth = (text) => [...text].reduce((w, ch) => w + (ch.charCodeAt(0) >= 0x2e80 ? 12 : 6), 0)

  const CHAIN = new Set(['connected', 'adjacent'])
  const AXIS = new Set(['coaxial', 'rotates_about'])
  const round = (n) => Math.round(n * 10) / 10

  /**
   * 最长路径分层：每个节点的层号 = 所有前驱的最大层号 + 1。
   * 先用深度优先去掉回边，保证有环时也能得到结果。
   */
  function layering(nodes, edges) {
    const out = new Map(nodes.map((n) => [n, []]))
    for (const e of edges) out.get(e.from).push(e.to)
    const state = new Map()
    const forward = []
    const visit = (n) => {
      state.set(n, 1)
      for (const m of out.get(n)) {
        if (state.get(m) === 1) continue
        forward.push([n, m])
        if (!state.has(m)) visit(m)
      }
      state.set(n, 2)
    }
    for (const n of nodes) if (!state.has(n)) visit(n)
    const preds = new Map(nodes.map((n) => [n, []]))
    for (const [a, b] of forward) preds.get(b).push(a)
    const layer = new Map()
    const depth = (n) => {
      if (!layer.has(n)) layer.set(n, preds.get(n).reduce((max, p) => Math.max(max, depth(p) + 1), 0))
      return layer.get(n)
    }
    for (const n of nodes) depth(n)
    return layer
  }

  /** 贪心排一行：按期望位置从左到右，保证相邻节点间距不小于 gapX */
  function packRow(entries, startX) {
    let cursor = startX
    const placed = new Map()
    for (const { id, desired } of [...entries].sort((a, b) => a.desired - b.desired)) {
      const x = Math.max(desired, cursor)
      placed.set(id, x)
      cursor = x + C.nodeW + C.gapX
    }
    return placed
  }

  function layoutGraph(scene, { hasAssembly = false } = {}) {
    const order = scene.components.map((c) => c.id)
    const known = new Set(order)
    const rels = scene.relations.filter((r) => known.has(r.from) && known.has(r.to) && r.from !== r.to)

    // 主链
    const chainEdges = rels.filter((r) => CHAIN.has(r.type))
    const inChain = new Set(chainEdges.flatMap((r) => [r.from, r.to]))
    const chainIds = order.filter((id) => inChain.has(id))
    const layer = layering(chainIds, chainEdges)
    const columns = []
    for (const id of chainIds) (columns[layer.get(id)] ??= []).push(id)

    // 阵列子组件：from 是子组件，to 是被阵列的主链组件
    const childrenOf = new Map()
    const isChild = new Set()
    for (const r of rels) {
      if (r.type !== 'pattern_of' || inChain.has(r.from) || !inChain.has(r.to) || isChild.has(r.from)) continue
      isChild.add(r.from)
      if (!childrenOf.has(r.to)) childrenOf.set(r.to, [])
      childrenOf.get(r.to).push(r.from)
    }

    // 轴组件：主链之外、与至少两个主链组件同轴或绕它旋转的组件
    const free = order.filter((id) => !inChain.has(id) && !isChild.has(id))
    let axis = null
    for (const id of free) {
      const members = new Set()
      for (const r of rels) {
        if (!AXIS.has(r.type)) continue
        const other = r.from === id ? r.to : r.to === id ? r.from : null
        if (other && inChain.has(other)) members.add(other)
      }
      if (members.size >= 2 && (!axis || members.size > axis.members.size)) axis = { id, members }
    }

    // 容器：包含了主链组件或轴组件的组件
    let container = null
    for (const id of free) {
      if (id === axis?.id) continue
      const members = rels.filter((r) => r.type === 'contains' && r.from === id && (inChain.has(r.to) || r.to === axis?.id)).map((r) => r.to)
      if (members.length && (!container || members.length > container.members.length)) container = { id, members }
    }
    const leftover = free.filter((id) => id !== axis?.id && id !== container?.id)

    // ---- 放置
    const topBand = hasAssembly ? C.chipH + C.bandGap : 0
    const frameTop = topBand
    const chainY = container ? frameTop + 6 + C.labelH + 10 : topBand
    const x0 = C.left + (container ? C.framePad : 0)
    const nodes = []
    const at = new Map()
    const put = (id, x, y, role) => {
      const node = { id, x: round(x), y: round(y), w: C.nodeW, h: C.nodeH, role }
      nodes.push(node)
      at.set(id, node)
    }

    let chainRows = 0
    columns.forEach((ids, col) => {
      chainRows = Math.max(chainRows, ids.length)
      ids.forEach((id, row) => put(id, x0 + col * (C.nodeW + C.gapX), chainY + row * (C.nodeH + C.gapY), 'chain'))
    })
    const chainBottom = chainRows ? chainY + chainRows * C.nodeH + (chainRows - 1) * C.gapY : chainY

    // 轴条：从最左到最右的成员
    let pill = null
    let rowTop = chainBottom
    if (axis) {
      const members = [...axis.members].map((id) => at.get(id))
      const x1 = Math.min(...members.map((n) => n.x))
      const x2 = Math.max(...members.map((n) => n.x + n.w))
      pill = { id: axis.id, x: round(x1), y: round(chainBottom + C.pillGap), w: round(x2 - x1), h: C.pillH }
      rowTop = pill.y + pill.h
    }

    // 第二行：阵列子组件，再接上没有位置信息的组件。没有主链时，它们直接排在第一行
    const secondY = chainIds.length ? rowTop + C.bladeGap : chainY
    const entries = []
    for (const [base, kids] of childrenOf) for (const id of kids) entries.push({ id, desired: at.get(base).x })
    const packed = packRow(entries, x0)
    for (const [id, x] of packed) put(id, x, secondY, 'child')
    let cursor = Math.max(x0, ...[...packed.values()].map((x) => x + C.nodeW + C.gapX))
    for (const id of leftover) {
      put(id, cursor, secondY, 'other')
      cursor += C.nodeW + C.gapX
    }

    // ---- 范围、框和标签
    const rects = [...nodes, ...(pill ? [pill] : [])]
    const right = rects.length ? Math.max(...rects.map((r) => r.x + r.w)) : 0
    const bottom = rects.length ? Math.max(...rects.map((r) => r.y + r.h)) : 0
    let frame = null
    let label = null
    if (container) {
      const fx = C.left
      // 标签文字是"名称 id · 包含 · 已就绪/总数"，宽度按字符估算（中文约 12px，其余约 6px），名字长时框跟着变宽
      const name = scene.components.find((c) => c.id === container.id)?.name ?? ''
      const labelW = Math.max(C.labelW, textWidth(`${name} ${container.id} · 包含 · 00/00`) + 16)
      const fw = Math.max(right + C.framePad - fx, labelW + 16)
      frame = { id: container.id, x: fx, y: frameTop, w: round(fw), h: round(bottom + C.framePad - frameTop) }
      label = { id: container.id, x: fx + 8, y: frameTop + 6, w: round(labelW), h: C.labelH }
    }
    const chip = hasAssembly ? { id: 'assembly', x: C.left, y: 0, w: C.chipW, h: C.chipH } : null
    const width = round(Math.max(frame ? frame.x + frame.w : right, right) + C.left)
    const height = round((frame ? frame.y + frame.h : bottom) + 4)

    // ---- 连线
    const edges = []
    for (const r of chainEdges) {
      const a = at.get(r.from)
      const b = at.get(r.to)
      const sameRowNext = layer.get(r.to) === layer.get(r.from) + 1
      let d
      if (sameRowNext) {
        d = `M ${a.x + a.w} ${round(a.y + a.h / 2)} L ${b.x} ${round(b.y + b.h / 2)}`
      } else {
        // 跨列、同列或回边：从上方绕过去，跨得越远绕得越高
        const lift = 18 + 8 * Math.abs(layer.get(r.to) - layer.get(r.from))
        const top = Math.min(a.y, b.y) - lift
        d = `M ${round(a.x + a.w / 2)} ${a.y} C ${round(a.x + a.w / 2)} ${top}, ${round(b.x + b.w / 2)} ${top}, ${round(b.x + b.w / 2)} ${b.y}`
      }
      edges.push({ type: r.type, from: r.from, to: r.to, d })
    }
    for (const [base, kids] of childrenOf) {
      for (const id of kids) {
        const a = at.get(base)
        const b = at.get(id)
        edges.push({ type: 'pattern_of', from: id, to: base, d: `M ${round(a.x + a.w / 2)} ${a.y + a.h} L ${round(b.x + b.w / 2)} ${b.y}` })
      }
    }
    const dots = pill ? [...axis.members].map((id) => ({ id, x: round(at.get(id).x + C.nodeW / 2), y: pill.y })) : []
    const rotating = {}
    for (const r of rels) if (r.type === 'rotates_about') rotating[r.from] = r.to

    return { width, height, nodes, pill, frame, label, chip, edges, dots, rotating, columns }
  }

  root.CadLayout = { layoutGraph, layering, constants: C }
})(globalThis)
