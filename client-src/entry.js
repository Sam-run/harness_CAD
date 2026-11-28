// 浏览器端入口。构建：npm run build:client（esbuild 打包成 ../client.js）。React 来自 DSH 的模块表，three.js 打进 bundle。
//
// 三件事：
//   1. 结果页：把 <文档名>.cad.json 注册为文档预览，在右侧栏显示 3D 模型、校验数字、导出文件、预览图和步骤进度。
//   2. cad_job_status 的对话卡片：运行中显示进度条，结果里有清单时给出"在右侧查看"按钮。
//   3. 自动展示：任务第一次出现可看的结果、或状态刚刚完成时，把清单在右侧栏打开（只对刚产生的结果，重新加载页面不会重放）。
import { createViewer } from './viewer.js'
import {
  badgeOf, colorsByIndex, componentName, documentNameOf, exportOf, formatBbox, meshIssue, formatBytes, formatInt, formatVolume, groupColor, groupParts,
  isResultFile, manifestText, parseManifest, parseSessionFileAddress, parseStatusText, phaseOf, pollInterval, partTitle, selectionTitle, sessionFileAddress, sortViews, stepKind, stepTone,
  adoptCandidates, confirmationText, dimensionRows, dimensionSummary, earlyPhaseOf, formatElapsed, graphLayout, groupDimensions, planningElapsed,
} from './model.js'
import { makeT } from './locale.js'
import { STYLE } from './style.js'

const BODY_ID = 'dsh-ai-cad/result'
const FRESH_MS = 30_000
const MAX_CHIPS = 8

// 由 apply 填入；组件在渲染时读取
const services = { locale: undefined, openResult: undefined, readBytes: undefined }
// 已经自动展示过的调用，避免卡片重新挂载时重复打开
const autoOpened = new Set()

window.__ModuleLoader__.load({
  id: 'dsh-ai-cad',
  factory(require) {
    const React = require('react')
    const h = React.createElement
    const { useState, useEffect, useRef, useMemo, useCallback, useSyncExternalStore } = React

    function useT() {
      const active = useSyncExternalStore(
        (notify) => services.locale?.subscribe(notify) ?? (() => {}),
        () => services.locale?.getSnapshot().active ?? globalThis.navigator?.language ?? 'en',
      )
      return useMemo(() => makeT(active), [active])
    }

    const Svg = (path, props) => h('svg', { viewBox: '0 0 16 16', width: 14, height: 14, fill: 'none', stroke: 'currentColor', strokeWidth: 1.5, strokeLinecap: 'round', strokeLinejoin: 'round', 'aria-hidden': true, ...props }, h('path', { d: path }))
    const ICON = {
      reset: 'M2.5 8a5.5 5.5 0 1 0 1.8-4.1M2.5 2.5v3h3',
      rotate: 'M13.5 8A5.5 5.5 0 0 1 3.2 10.7M2.5 8A5.5 5.5 0 0 1 12.8 5.3M13.5 2.5v3h-3M2.5 13.5v-3h3',
      wire: 'M8 1.5 14 4.8v6.4L8 14.5 2 11.2V4.8L8 1.5ZM2 4.8l6 3.3 6-3.3M8 8.1v6.4',
      outline: 'M2.5 2.5h11v11h-11zM5.5 5.5h5v5h-5z',
      chevron: 'M5.5 3.5 10 8l-4.5 4.5',
      check: 'M3 8.5 6.5 12 13 4.5',
      cross: 'M4 4l8 8M12 4l-8 8',
      dots: 'M4 8h.01M8 8h.01M12 8h.01',
      cube: 'M8 1.5 14 4.8v6.4L8 14.5 2 11.2V4.8L8 1.5ZM2 4.8l6 3.3 6-3.3M8 8.1v6.4',
      explode: 'M8 1.5v3M8 11.5v3M1.5 8h3M11.5 8h3M3.4 3.4l2 2M10.6 10.6l2 2M12.6 3.4l-2 2M5.4 10.6l-2 2',
      eye: 'M1.5 8S4 3.5 8 3.5 14.5 8 14.5 8 12 12.5 8 12.5 1.5 8 1.5 8ZM8 9.8a1.8 1.8 0 1 0 0-3.6 1.8 1.8 0 0 0 0 3.6Z',
      eyeOff: 'M2 2l12 12M6.4 3.8A6.3 6.3 0 0 1 8 3.5c4 0 6.5 4.5 6.5 4.5a11 11 0 0 1-2 2.5M9.8 9.8a1.8 1.8 0 0 1-2.6-2.6M4.2 5.3A11 11 0 0 0 1.5 8S4 12.5 8 12.5c.9 0 1.7-.2 2.4-.6',
    }

    const IconButton = ({ label, active, onClick, children }) =>
      h('button', { type: 'button', className: 'acad-btn', 'data-active': active ? 'true' : undefined, title: label, 'aria-label': label, 'aria-pressed': active === undefined ? undefined : active, onClick }, children)

    // 浏览器是否有 WebGL。没有时 3D 页签不可用，直接显示预览图
    const hasWebgl = (() => {
      try {
        const canvas = document.createElement('canvas')
        const gl = canvas.getContext('webgl2') || canvas.getContext('webgl')
        // 探测用的上下文立即释放：浏览器同时能持有的 WebGL 上下文有限
        gl?.getExtension('WEBGL_lose_context')?.loseContext()
        return !!gl
      } catch {
        return false
      }
    })()

    // ───────────────────────── 读文件 ─────────────────────────

    /**
     * 读一个文件的全部字节。返回 { status, data, current }：
     * current 表示 data 是不是当前 路径|rev 对应的内容。路径或 rev 变了之后，新内容到达前 data 仍是旧的（避免闪烁），
     * 调用方只在 current 为 true 时才使用它，否则会把上一个文件的字节当成新文件去解析。
     */
    function useBytes(path, sessionId, rev) {
      const want = path ? `${path}|${rev}` : ''
      const [state, setState] = useState({ status: 'loading', data: null, key: '' })
      useEffect(() => {
        if (!path || !sessionId || !services.readBytes) return undefined
        const controller = new AbortController()
        const failed = () => setState((old) => ({ status: 'failed', data: old.data, key: want }))
        services.readBytes(sessionId, path, controller.signal).then(
          (result) => {
            if (controller.signal.aborted) return
            if (result.ok) setState({ status: 'ready', data: result.value.data, key: want })
            else failed()
          },
          () => !controller.signal.aborted && failed(),
        )
        return () => controller.abort()
      }, [path, sessionId, want])
      return { ...state, current: want !== '' && state.key === want }
    }

    /**
     * 清单文本：初始用文档预览给的内容，之后自己轮询文件。
     * 文档预览只在用户打开"自动刷新"时才重读文件，而建模过程中进度要自己动起来，所以这里不依赖它。
     * 页面不可见时不读；任务结束后放慢间隔（stateRef 由调用方在解析后更新）。
     */
    function useManifest(address, initial, stateRef) {
      const [text, setText] = useState(initial)
      useEffect(() => {
        if (initial) setText(initial)
      }, [initial])
      const sessionId = address?.sessionId
      const path = address?.path
      useEffect(() => {
        if (!path || !sessionId) return undefined
        let stopped = false
        let timer = 0
        const controller = new AbortController()
        const tick = async () => {
          if (document.visibilityState !== 'hidden' && services.readBytes) {
            try {
              const result = await services.readBytes(sessionId, path, controller.signal)
              if (!stopped && result.ok) {
                const next = new TextDecoder().decode(result.value.data)
                setText((previous) => (previous === next ? previous : next))
              }
            } catch {
              // 读失败就保持现有内容，下次再试
            }
          }
          if (!stopped) timer = setTimeout(tick, pollInterval(stateRef.current))
        }
        timer = setTimeout(tick, 1500)
        return () => {
          stopped = true
          clearTimeout(timer)
          controller.abort()
        }
      }, [sessionId, path, stateRef])
      return text
    }

    // ───────────────────────── 结果页各部分 ─────────────────────────

    const Pill = ({ tone, children }) => h('span', { className: 'acad-pill', 'data-tone': tone }, children)
    const Card = ({ title, aside, stale, children }) => h('section', { className: 'acad-card', 'data-stale': stale ? 'true' : undefined },
      h('div', { className: 'acad-card-head' }, h('span', { className: 'acad-card-title' }, title), aside),
      children)
    const Stat = ({ label, value, wide }) => value === '' || value === undefined
      ? null
      : h('div', { className: 'acad-stat', 'data-wide': wide ? 'true' : undefined }, h('span', { className: 'acad-stat-label' }, label), h('span', { className: 'acad-stat-value', title: String(value) }, value))

    /**
     * 3D 查看器和部件列表。两者共用选中、悬停、隐藏和爆炸状态，所以放在一个组件里。
     * 有 GLB 就按部件显示（点选、隐藏、爆炸、分组配色）；GLB 读不出来时退回 STL 整体显示；
     * STL 也没有或浏览器没有 WebGL 时只显示预览图。
     */
    function ModelSection({ data, sessionId, t }) {
      const glb = exportOf(data, 'GLB')
      const stl = exportOf(data, 'STL')
      const rev = data.exports.rev
      const glbKey = glb ? `${glb.path}|${rev}` : ''
      const [broken, setBroken] = useState('')
      const useGlb = Boolean(glb) && broken !== glbKey
      const file = useGlb ? glb : stl
      const kind = useGlb ? 'glb' : 'stl'
      const bytes = useBytes(file?.path, sessionId, rev)
      const hostRef = useRef(null)
      const viewerRef = useRef(null)
      const [state, setState] = useState('loading')
      const [info, setInfo] = useState(null)
      const [wire, setWire] = useState(false)
      const [outline, setOutline] = useState(true)
      const [rotate, setRotate] = useState(false)
      const [explode, setExplode] = useState(0)
      const [view, setView] = useState('iso')
      const [hint, setHint] = useState(true)
      const [tab, setTab] = useState(hasWebgl ? '3d' : 'images')
      const [selected, setSelected] = useState(() => new Set())
      const [hover, setHover] = useState(null)
      const [hidden, setHidden] = useState(() => new Set())
      const [collapsed, setCollapsed] = useState(() => new Set())
      const previews = sortViews(data.previews.files)

      // 部件列表：查看器给出文件里的部件（名字和顺序），清单补上中文名、实体数、面片数
      const listParts = useMemo(() => {
        const meta = new Map((glb?.parts ?? []).map((p) => [p.name, p]))
        return (info?.parts ?? []).map((p) => ({ ...(meta.get(p.name) ?? {}), name: p.name }))
      }, [info, glb])
      const groups = useMemo(() => groupParts(listParts), [listParts])
      const colors = useMemo(() => colorsByIndex(groups), [groups])
      const hasParts = listParts.length > 0

      useEffect(() => {
        if (tab !== '3d' || !hostRef.current) return undefined
        setState('loading')
        setInfo(null)
        const viewer = createViewer(hostRef.current, {
          onState: setState,
          onReady: (next) => {
            setInfo(next)
            // 模型重新载入后，旧的部件下标已经没有意义
            setSelected(new Set())
            setHidden(new Set())
            setHover(null)
          },
          onSelect: (index, { additive }) => setSelected((previous) => {
            if (index === null) return additive ? previous : new Set()
            if (additive) {
              const next = new Set(previous)
              if (next.has(index)) next.delete(index)
              else next.add(index)
              return next
            }
            return previous.size === 1 && previous.has(index) ? new Set() : new Set([index])
          }),
          onHover: setHover,
          onInteract: () => {
            setHint(false)
            setRotate(false)
          },
        })
        viewerRef.current = viewer
        return () => {
          viewerRef.current = null
          viewer.dispose()
        }
      }, [tab])

      useEffect(() => {
        if (tab === '3d' && bytes.current && bytes.data && viewerRef.current) viewerRef.current.load(bytes.data, kind)
      }, [tab, bytes.current, bytes.data, kind])

      // GLB 读不出来（文件读不到、结构不对、解析失败）：有 STL 就退回整体显示，没有就显示错误
      const unreadable = kind === 'glb' && ((bytes.current && bytes.status === 'failed') || state === 'invalid' || state === 'failed')
      useEffect(() => {
        if (unreadable && stl) setBroken(glbKey)
      }, [unreadable, stl, glbKey])

      useEffect(() => viewerRef.current?.setWireframe(wire), [wire, state])
      useEffect(() => viewerRef.current?.setOutline(outline), [outline, state])
      useEffect(() => viewerRef.current?.setAutoRotate(rotate), [rotate, state])
      useEffect(() => viewerRef.current?.setColors(colors), [colors])
      useEffect(() => viewerRef.current?.setSelection([...selected]), [selected, info])
      useEffect(() => viewerRef.current?.setHidden([...hidden]), [hidden, info])
      useEffect(() => viewerRef.current?.setExplode(explode), [explode, info])

      // 多部件的组默认折叠，列表一组占一行；选中组里的某个部件时，这个组会自动展开
      useEffect(() => {
        if (!info) return
        setCollapsed(new Set(groupParts(listParts).filter((g) => g.ids.length > 1).map((g) => g.key)))
      }, [info])
      useEffect(() => {
        if (selected.size === 0) return
        setCollapsed((previous) => {
          const open = groups.filter((g) => g.ids.some((id) => selected.has(id))).map((g) => g.key).filter((key) => previous.has(key))
          if (open.length === 0) return previous
          const next = new Set(previous)
          for (const key of open) next.delete(key)
          return next
        })
      }, [selected, groups])

      const chooseView = (next) => {
        setView(next)
        viewerRef.current?.setView(next)
      }
      const choose = (ids) => {
        setSelected(new Set(ids))
        if (ids.length) viewerRef.current?.focusParts(ids)
      }
      const toggleRow = (id) => (selected.size === 1 && selected.has(id) ? setSelected(new Set()) : choose([id]))
      const toggleGroup = (group) => (group.ids.length === selected.size && group.ids.every((id) => selected.has(id)) ? setSelected(new Set()) : choose(group.ids))
      const toggleHidden = (ids) => setHidden((previous) => {
        const allHidden = ids.every((id) => previous.has(id))
        const next = new Set(previous)
        for (const id of ids) allHidden ? next.delete(id) : next.add(id)
        return next
      })
      const toggleCollapsed = (key) => setCollapsed((previous) => {
        const next = new Set(previous)
        next.has(key) ? next.delete(key) : next.add(key)
        return next
      })
      const hoverRow = (index) => {
        setHover(index)
        viewerRef.current?.setHover(index)
      }

      const ready = state === 'ready'
      const failed = (bytes.current && bytes.status === 'failed') || state === 'failed'
      const invalid = state === 'invalid'
      const chosen = selectionTitle(listParts, groups, selected)
      const viewButtons = ['iso', 'front', 'side', 'top']

      const stage = h('div', { className: 'acad-stage' },
        tab === '3d' && h('div', { ref: hostRef, className: 'acad-canvas' }),
        tab === '3d' && !ready && h('div', { className: 'acad-status', role: 'status' },
          invalid ? t('modelInvalid') : failed ? t('modelFailed') : [h('span', { key: 'sp', className: 'acad-spinner' }), t('loadingModel')]),
        tab === 'images' && h(ImageGallery, { previews, sessionId, t, notice: !hasWebgl ? t('noWebgl') : '' }),
        h('div', { className: 'acad-overlay acad-overlay-top' },
          h('div', { className: 'acad-pill-bar', role: 'toolbar', 'aria-label': t('viewer3d') },
            hasWebgl && h(IconButton, { label: t('viewer3d'), active: tab === '3d', onClick: () => setTab('3d') }, Svg(ICON.cube), h('span', null, t('viewer3d'))),
            previews.length > 0 && h(IconButton, { label: t('viewerImages'), active: tab === 'images', onClick: () => setTab('images') }, h('span', null, t('viewerImages')))),
          tab === '3d' && ready && h('div', { className: 'acad-pill-bar', role: 'toolbar', 'aria-label': t('resetView') },
            h(IconButton, { label: t('wireframe'), active: wire, onClick: () => setWire(!wire) }, Svg(ICON.wire)),
            h(IconButton, { label: t('outline'), active: outline, onClick: () => setOutline(!outline) }, Svg(ICON.outline)),
            hasParts && listParts.length > 1 && h(IconButton, { label: t('explode'), active: explode > 0, onClick: () => setExplode(explode > 0 ? 0 : 0.6) }, Svg(ICON.explode)),
            hasParts && explode > 0 && h('input', { className: 'acad-range', type: 'range', min: 0, max: 1, step: 0.01, value: explode, 'aria-label': t('explodeAmount'), onChange: (event) => setExplode(Number(event.target.value)) }),
            h(IconButton, { label: t('rotate'), active: rotate, onClick: () => setRotate(!rotate) }, Svg(ICON.rotate)),
            h(IconButton, { label: t('resetView'), onClick: () => chooseView('iso') }, Svg(ICON.reset)))),
        tab === '3d' && ready && info && h('div', { className: 'acad-overlay acad-overlay-bottom' },
          h('div', { className: 'acad-meta' },
            h('span', null, formatBbox({ x: info.size[0], y: info.size[1], z: info.size[2] })),
            h('span', null, t('modelFacets', { n: formatInt(info.facets) })),
            chosen
              ? h('span', { className: 'acad-sel' }, t('selectedPart', { title: chosen.count ? `${chosen.title} (${chosen.count})` : chosen.title }))
              : hint && h('span', { className: 'acad-hint' }, t(hasParts ? 'hintParts' : 'hint'))),
          h('div', { className: 'acad-pill-bar', role: 'toolbar', 'aria-label': t('viewIso') },
            viewButtons.map((v) => h(IconButton, { key: v, label: t(`view${v[0].toUpperCase()}${v.slice(1)}`), active: view === v, onClick: () => chooseView(v) }, h('span', null, t(`view${v[0].toUpperCase()}${v.slice(1)}`)))))))

      const onKeyDown = (event) => {
        if (event.key === 'Escape' && selected.size > 0) {
          event.stopPropagation()
          setSelected(new Set())
        }
      }
      return h(React.Fragment, null,
        h('div', { onKeyDown, style: { display: 'contents' } }, stage),
        // 部件列表只在按部件显示时出现；整体显示（STL）时退回成"组成部分"的标签
        hasParts && tab === '3d'
          ? h(PartList, { t, parts: listParts, groups, selected, hover, hidden, collapsed, chosen, onRow: toggleRow, onGroup: toggleGroup, onHidden: toggleHidden, onCollapse: toggleCollapsed, onHover: hoverRow, onClear: () => setSelected(new Set()), onKeyDown })
          : h(PartsCard, { data, t }))
    }

    function PartList({ t, parts, groups, selected, hover, hidden, collapsed, chosen, onRow, onGroup, onHidden, onCollapse, onHover, onClear, onKeyDown }) {
      const visibleCount = parts.length - hidden.size
      return h('section', { className: 'acad-card', onKeyDown },
        h('div', { className: 'acad-card-head' },
          h('span', { className: 'acad-card-title' }, t('sectionParts')),
          h('span', { className: 'acad-card-aside' }, t('partsShown', { shown: visibleCount, total: parts.length })),
          selected.size > 0 && h('button', { type: 'button', className: 'acad-link', onClick: onClear }, t('clearSelection'))),
        h('div', { className: 'acad-parts-list' }, groups.map((group, groupIndex) => {
          const multi = group.ids.length > 1
          const open = !collapsed.has(group.key)
          const groupHidden = group.ids.every((id) => hidden.has(id))
          const groupSelected = group.ids.every((id) => selected.has(id))
          const swatch = { '--sw': groupColor(groupIndex) }
          const row = (id, child) => {
            const part = parts[id]
            return h('div', { key: id, className: 'acad-row', 'data-child': child ? 'true' : undefined, 'data-selected': selected.has(id) ? 'true' : undefined, 'data-hover': hover === id ? 'true' : undefined, 'data-hidden': hidden.has(id) ? 'true' : undefined, onMouseEnter: () => onHover(id), onMouseLeave: () => onHover(null) },
              h('button', { type: 'button', className: 'acad-row-main', 'aria-pressed': selected.has(id), onClick: () => onRow(id) },
                h('span', { className: 'acad-swatch', style: swatch }),
                h('span', { className: 'acad-row-label', title: part.name }, child ? part.name : partTitle(part, group)),
                part.solids > 1 && h('span', { className: 'acad-row-count' }, `×${part.solids}`)),
              h(IconButton, { label: hidden.has(id) ? t('showPart') : t('hidePart'), active: hidden.has(id), onClick: () => onHidden([id]) }, Svg(hidden.has(id) ? ICON.eyeOff : ICON.eye)))
          }
          if (!multi) return row(group.ids[0], false)
          return h('div', { key: group.key },
            h('div', { className: 'acad-group-head', 'data-selected': groupSelected ? 'true' : undefined, 'data-hidden': groupHidden ? 'true' : undefined },
              h('button', { type: 'button', className: 'acad-chev-btn', 'aria-expanded': open, 'aria-label': group.title, onClick: () => onCollapse(group.key) },
                h('span', { className: 'acad-chev', 'data-open': open ? 'true' : undefined }, Svg(ICON.chevron, { width: 12, height: 12 }))),
              h('button', { type: 'button', className: 'acad-row-main', style: { paddingLeft: 0 }, 'aria-pressed': groupSelected, onClick: () => onGroup(group) },
                h('span', { className: 'acad-swatch', style: swatch }),
                h('span', { className: 'acad-row-label' }, group.title),
                h('span', { className: 'acad-row-count' }, `${group.ids.length}`)),
              h(IconButton, { label: groupHidden ? t('showGroup') : t('hideGroup'), active: groupHidden, onClick: () => onHidden(group.ids) }, Svg(groupHidden ? ICON.eyeOff : ICON.eye))),
            open && group.ids.map((id) => row(id, true)))
        })),
        chosen && h('div', { className: 'acad-detail', role: 'status' },
          h('div', { className: 'acad-detail-title' }, h('span', { className: 'acad-swatch', style: { '--sw': groupColor(groups.findIndex((g) => g.ids.some((id) => selected.has(id)))) } }), chosen.title, chosen.count ? h('span', { className: 'acad-card-aside' }, `${chosen.count}`) : null),
          chosen.detail && h('div', { className: 'acad-detail-sub' }, [chosen.detail, chosen.solids !== undefined ? t('partSolids', { n: formatInt(chosen.solids) }) : '', chosen.facets !== undefined ? t('facetsOf', { n: formatInt(chosen.facets) }) : ''].filter(Boolean).join(' · '))))
    }

    function ImageGallery({ previews, sessionId, t, notice }) {
      const [active, setActive] = useState(0)
      const current = previews[Math.min(active, previews.length - 1)]
      if (!current) return h('div', { className: 'acad-status' }, t('modelFailed'))
      return h('div', { className: 'acad-images' },
        notice && h('div', { className: 'acad-sub' }, notice),
        h('div', { className: 'acad-image-main' }, h(PreviewImage, { key: current.path, file: current, sessionId, t })),
        previews.length > 1 && h('div', { className: 'acad-thumbs' },
          previews.map((file, i) => h('button', { key: file.path, type: 'button', className: 'acad-thumb', 'data-active': i === active ? 'true' : undefined, title: file.view, 'aria-label': file.view, onClick: () => setActive(i) },
            h(PreviewImage, { file, sessionId, t, thumb: true })))))
    }

    /** 预览图经文件通道读成字节，再变成 blob URL 显示（页面里的 <img> 不能直接请求本机路径） */
    function PreviewImage({ file, sessionId, t, thumb }) {
      const bytes = useBytes(file.path, sessionId, file.path)
      const [url, setUrl] = useState('')
      useEffect(() => {
        if (!bytes.data) return undefined
        const next = URL.createObjectURL(new Blob([bytes.data], { type: 'image/png' }))
        setUrl(next)
        return () => URL.revokeObjectURL(next)
      }, [bytes.data])
      if (!url) return h('span', { className: bytes.status === 'failed' ? undefined : 'acad-spinner' }, bytes.status === 'failed' ? t('previewFallback') : null)
      return h('img', { src: url, alt: file.view, draggable: false })
    }

    // 规划之前的阶段徽标；有计划之后走 badgeOf
    const EARLY_BADGE = { analyzing: ['analyzing', 'active'], planning: ['planning', 'active'], confirming: ['confirming', 'warn'], ready_to_plan: ['readyToPlan', 'ok'], failed: ['failed', 'bad'] }

    /** 网格异常的一句话说明：异常边的数量，能确定部件时带上部件名 */
    function meshDetail(issue, t) {
      const bits = []
      if (issue.shared) bits.push(t('edgesShared', { n: formatInt(issue.shared) }))
      if (issue.open) bits.push(t('edgesOpen', { n: formatInt(issue.open) }))
      if (issue.parts.length) bits.push(t('edgesInParts', { parts: issue.parts.join(t('listSep')) }))
      return bits.join(t('listSep'))
    }

    /** 旧清单没有异常边计数，detail 为空时不带括号 */
    function meshBanner(issue, t) {
      const detail = meshDetail(issue, t)
      return detail ? t('meshIssue', { detail }) : t('meshIssueBare')
    }

    function Header({ data, t }) {
      const early = earlyPhaseOf(data)
      const badge = early !== 'modeling' ? { key: EARLY_BADGE[early]?.[0] ?? 'running', tone: EARLY_BADGE[early]?.[1] ?? 'active' } : badgeOf(data)
      return h('header', { className: 'acad-head' },
        h('div', { className: 'acad-head-row' },
          h('span', { className: 'acad-doc', title: data.document }, data.document || t('title')),
          h('span', { className: 'acad-badge', 'data-tone': badge.tone }, t(`badge${badge.key[0].toUpperCase()}${badge.key.slice(1)}`))),
        (data.summary || data.request) && h('div', { className: 'acad-sub', title: data.summary || data.request }, data.summary || data.request),
        (data.validation?.stale || data.exports.stale) && h('div', { className: 'acad-banner', 'data-tone': 'warn' }, t('staleNote')),
        !data.exports.stale && meshIssue(data) && h('div', { className: 'acad-banner', 'data-tone': 'warn' }, meshBanner(meshIssue(data), t)),
        data.state === 'REVIEWING' && h(GateBanner, { data, t }),
        data.gate.status === 'accepted' || data.gate.status === 'skipped' ? h(GateBanner, { data, t }) : null,
        (data.state === 'FAILED' || data.stage === 'failed') && data.error && h('div', { className: 'acad-banner', 'data-tone': 'bad' }, t('failedNote', { error: data.error })))
    }

    function CheckCard({ data, t }) {
      const v = data.validation
      if (!v) return null
      const tone = v.stale ? 'warn' : v.passed ? 'ok' : 'bad'
      const title = v.stale ? t('checkStale') : v.passed ? t('checkPassed') : t('checkFailedTitle')
      return h(Card, { title: t('sectionCheck'), stale: v.stale, aside: h(Pill, { tone }, title) },
        h('div', { className: 'acad-stats' },
          h(Stat, { label: t('solids'), value: v.solids !== undefined ? formatInt(v.solids) : '' }),
          h(Stat, { label: t('volume'), value: v.volumeMm3 !== undefined ? formatVolume(v.volumeMm3) : '' }),
          v.valid !== undefined && h('div', { className: 'acad-stat' },
            h('span', { className: 'acad-stat-label' }, t('geometry')),
            h('span', { className: 'acad-stat-value', style: { color: v.valid ? 'var(--acad-ok)' : 'var(--acad-bad)' } }, v.valid ? t('validGeometry') : t('invalidGeometry'))),
          h(Stat, { label: t('bbox'), value: formatBbox(v.bbox), wide: true })),
        v.failures.length > 0 && h('ul', { className: 'acad-list' }, v.failures.map((f, i) => h('li', { key: i, className: 'acad-issue' }, h(Pill, { tone: 'bad' }, '✗'), h('span', null, f)))))
    }

    function GateBanner({ data, t }) {
      const g = data.gate
      const key = { no_render: 'gateNoRender', not_reviewed: 'gateNotReviewed', blocked: 'gateBlocked', accepted: 'gateAccepted', skipped: 'gateSkipped' }[g.status]
      if (!key) return null
      return h('div', { className: 'acad-banner', 'data-tone': g.open ? 'warn' : g.status === 'blocked' ? 'bad' : 'warn' }, t(key), g.note && g.open ? ` “${g.note}”` : '')
    }

    function LimitsCard({ data, t }) {
      if (!data.limitations.length) return null
      return h(Card, { title: t('sectionLimits') },
        h('ul', { className: 'acad-list' }, data.limitations.map((l, i) => h('li', { key: i, className: 'acad-issue' }, h(Pill, { tone: 'warn' }, '!'), h('span', null, l)))))
    }

    function ReviewCard({ data, t }) {
      const r = data.review
      if (!r) return null
      const percent = r.confidence !== undefined ? Math.round(r.confidence * 100) : undefined
      return h(Card, { title: t('sectionReview'), aside: h(Pill, { tone: r.matches ? 'ok' : 'bad' }, r.matches ? t('reviewMatch') : t('reviewMismatch')) },
        percent !== undefined && h('div', { className: 'acad-sub' }, t('reviewConfidence', { n: percent }),
          h('div', { className: 'acad-bar', style: { '--c': r.matches ? 'var(--acad-ok)' : 'var(--acad-warn)' } }, h('i', { style: { width: `${percent}%` } }))),
        r.issues.length > 0 && h('ul', { className: 'acad-list' }, r.issues.map((i, n) => h('li', { key: n, className: 'acad-issue' },
          h(Pill, { tone: i.severity === 'major' ? 'bad' : 'muted' }, i.severity === 'major' ? t('reviewMajor') : t('reviewMinor')),
          h('span', null, i.description)))),
        h('div', { className: 'acad-note' }, t('reviewNote')))
    }

    /** 经文件通道读出字节，变成 blob 后触发浏览器下载。读失败返回 false */
    async function downloadFile(sessionId, file) {
      if (!sessionId || !services.readBytes) return false
      try {
        const result = await services.readBytes(sessionId, file.path, new AbortController().signal)
        if (!result.ok) return false
        const url = URL.createObjectURL(new Blob([result.value.data], { type: 'application/octet-stream' }))
        const link = document.createElement('a')
        link.href = url
        link.download = file.name
        link.style.display = 'none'
        document.body.appendChild(link)
        link.click()
        link.remove()
        // 给浏览器留出开始保存的时间，再释放 blob
        setTimeout(() => URL.revokeObjectURL(url), 30000)
        return true
      } catch {
        return false
      }
    }

    function FileRow({ file, sessionId, t }) {
      const [copy, setCopy] = useState('')
      const [saving, setSaving] = useState('')
      const done = useCallback((ok) => {
        setCopy(ok ? t('copied') : t('copyFailed'))
        setTimeout(() => setCopy(''), 1600)
      }, [t])
      const save = async () => {
        if (saving === 'busy') return
        setSaving('busy')
        const ok = await downloadFile(sessionId, file)
        setSaving(ok ? 'ok' : 'failed')
        setTimeout(() => setSaving(''), 2200)
      }
      const copyPath = () => {
        const write = globalThis.navigator?.clipboard?.writeText
        if (!write) return done(false)
        globalThis.navigator.clipboard.writeText(file.path).then(() => done(true), () => done(false))
      }
      const facts = []
      if (file.bytes !== undefined) facts.push(h('span', { key: 'b' }, formatBytes(file.bytes)))
      if (file.solids !== undefined) facts.push(h('span', { key: 's' }, t('entities', { n: formatInt(file.solids) })))
      if (file.objects !== undefined) facts.push(h('span', { key: 'o' }, t('objects', { n: formatInt(file.objects) })))
      if (file.partCount !== undefined) facts.push(h('span', { key: 'p' }, t('partsOfFile', { n: formatInt(file.partCount) })))
      if (file.facets !== undefined) facts.push(h('span', { key: 'f' }, t('facetsOf', { n: formatInt(file.facets) })))
      if (file.valid !== undefined) facts.push(h('span', { key: 'v', className: file.valid ? 'ok' : 'bad' }, file.valid ? t('reimportOk') : t('reimportBad')))
      if (file.closed !== undefined) facts.push(h('span', { key: 'c', className: file.closed ? 'ok' : 'bad' }, file.closed ? t('closedMesh') : t('openMesh')))
      const detail = file.closed === false ? meshDetail({ shared: file.nonManifoldEdges, open: file.openEdges, parts: file.badParts }, t) : ''
      if (detail) facts.push(h('span', { key: 'e', className: 'bad' }, detail))
      return h('div', { className: 'acad-file' },
        h('span', { className: 'acad-ext', 'data-format': file.format }, file.format === 'FCStd' ? 'FCStd' : file.format),
        h('div', { className: 'acad-file-main' },
          h('div', { className: 'acad-file-name', title: file.path }, file.name),
          h('div', { className: 'acad-file-meta' }, facts)),
        h('button', { type: 'button', className: 'acad-file-btn', disabled: saving === 'busy' || !sessionId, onClick: save },
          saving === 'busy' ? t('downloading') : saving === 'ok' ? t('downloaded') : saving === 'failed' ? t('downloadFailed') : t('download')),
        h('button', { type: 'button', className: 'acad-file-btn', onClick: copyPath }, copy || t('copyPath')))
    }

    function FilesCard({ data, sessionId, t }) {
      const files = data.exports.files
      if (files.length === 0) return null
      return h(Card, { title: t('sectionFiles'), stale: data.exports.stale, aside: data.exports.stale ? h(Pill, { tone: 'warn' }, t('filesStale')) : null },
        h('div', { className: 'acad-files' }, files.map((f) => h(FileRow, { key: f.path, file: f, sessionId, t }))))
    }

    function PartsCard({ data, t }) {
      if (data.components.length === 0) return null
      const shown = data.components.slice(0, MAX_CHIPS)
      const more = data.components.length - shown.length
      return h(Card, { title: t('sectionParts'), aside: h('span', { className: 'acad-card-aside' }, t('partsCount', { n: data.components.length })) },
        h('div', { className: 'acad-chips' },
          shown.map((c) => h('span', { key: c.id, className: 'acad-chip', title: c.id }, componentName(data, c.id), c.count > 1 && h('small', null, `×${c.count}`))),
          more > 0 && h('span', { className: 'acad-chip acad-chip-more' }, t('partsMore', { n: more }))))
    }

    function StepsCard({ data, t, defaultOpen }) {
      const [open, setOpen] = useState(defaultOpen)
      return h('section', { className: 'acad-card' },
        h('button', { type: 'button', className: 'acad-fold-head acad-step-head', 'aria-expanded': open, onClick: () => setOpen(!open) },
          h('span', { className: 'acad-chev', 'data-open': open ? 'true' : undefined }, Svg(ICON.chevron, { width: 12, height: 12 })),
          h('span', { className: 'acad-card-title' }, t('sectionSteps')),
          h('span', { className: 'acad-card-aside' }, t('stepsCount', { done: data.stepsCompleted, total: data.stepsTotal }))),
        open && h('ol', { className: 'acad-steps', style: { marginTop: 8 } }, data.steps.map((s) => {
          const tone = stepTone(s.status)
          const name = t(`tool_${s.tool}`)
          return h('li', { key: s.id, className: 'acad-step', 'data-tone': tone, 'data-kind': stepKind(s.tool) },
            h('span', { className: 'acad-dot', title: t(`step_${s.status}`) }, tone === 'done' ? Svg(ICON.check) : tone === 'failed' ? Svg(ICON.cross) : null),
            h('div', { className: 'acad-step-main' },
              h('div', { className: 'acad-step-line' },
                h('span', { className: 'acad-step-name' }, name === `tool_${s.tool}` ? s.tool : name),
                s.target && h('span', { className: 'acad-step-target' }, s.target),
                s.optional && h('span', { className: 'acad-step-tag' }, t('stepOptional')),
                s.attempts > 1 && h('span', { className: 'acad-step-tag' }, t('stepRetries', { n: s.attempts }))),
              s.error && h('div', { className: 'acad-step-err' }, s.error)))
        })))
    }

    // 重新规划过的任务：说明当前计划之前还有被替换的计划，它们失败在哪、修了几次。当前计划的修复次数不含这些
    function ReplanCard({ data, t }) {
      if (!data.replans) return null
      return h(Card, { title: t('sectionReplan'), aside: h('span', { className: 'acad-card-aside' }, t('replanCount', { n: data.replans, repairs: data.repairsTotal })) },
        h('ul', { className: 'acad-list' }, data.earlierPlans.map((p, i) => h('li', { key: i, className: 'acad-issue' },
          h(Pill, { tone: p.failedStep ? 'bad' : 'muted' }, p.failedStep || '–'),
          h('span', null, `${p.planId || t('replanUnnamed')}：${p.error || t('replanNoError')}`, h('small', null, ` · ${t('replanDetail', { repairs: p.repairs, parts: p.parts })}`))))),
        h('div', { className: 'acad-note' }, t('replanNote', { n: data.repairs })))
    }

    function BuildingPanel({ data, t }) {
      const total = Math.max(data.stepsTotal, 1)
      const pct = Math.min(data.stepsCompleted / total, 1)
      const R = 36
      const C = 2 * Math.PI * R
      return h('div', { className: 'acad-build' },
        h('div', { className: 'acad-ring', 'data-failed': data.state === 'FAILED' ? 'true' : undefined, role: 'img', 'aria-label': `${data.stepsCompleted}/${data.stepsTotal}` },
          h('svg', { viewBox: '0 0 84 84' }, h('circle', { className: 'bg', cx: 42, cy: 42, r: R }), h('circle', { className: 'fg', cx: 42, cy: 42, r: R, strokeDasharray: C, strokeDashoffset: C * (1 - pct) })),
          h('div', { className: 'acad-ring-num' }, `${data.stepsCompleted}/${data.stepsTotal}`)),
        h('div', { className: 'acad-build-title' }, data.stepsTotal === 0 ? t('noPlan') : data.state === 'FAILED' ? t('badgeFailed') : t('building')),
        h('div', { className: 'acad-sub', style: { textAlign: 'center' } }, data.stepsTotal === 0 ? '' : t(data.state === 'FAILED' ? 'failedSub' : 'buildingSub', { done: data.stepsCompleted, total: data.stepsTotal })))
    }

    // ───────────────────────── 规划之前：分析、规划、确认尺寸 ─────────────────────────

    /** 每秒走一次的当前时间，只在需要显示已用时的时候开着 */
    function useNow(active) {
      const [now, setNow] = useState(() => Date.now())
      useEffect(() => {
        if (!active) return undefined
        const timer = setInterval(() => setNow(Date.now()), 1000)
        return () => clearInterval(timer)
      }, [active])
      return now
    }

    function WaitPanel({ data, t, kind }) {
      const now = useNow(kind === 'planning')
      return h('section', { className: 'acad-card acad-wait', role: 'status' },
        h('span', { className: 'acad-spinner' }),
        h('div', { className: 'acad-wait-title' }, t(kind === 'planning' ? 'planningTitle' : 'analyzingTitle')),
        kind === 'planning' && data.planningSince && h('div', { className: 'acad-wait-timer' }, t('planningElapsed', { time: formatElapsed(planningElapsed(data.planningSince, now)) })),
        h('div', { className: 'acad-sub', style: { textAlign: 'center' } }, t(kind === 'planning' ? 'planningSub' : 'analyzingSub')))
    }

    const GLOSS_KEYS = { fan_diameter: '风扇直径', diameter: '直径', outer_diameter: '外径', base_diameter: '底径', height: '高度', length: '长度', overall_length: '总长', thickness: '厚度', wall_thickness: '壁厚', count: '数量', twist_angle: '扭转角', root_chord: '根部弦长', tip_chord: '梢部弦长', max_casing_diameter: '机匣最大外径' }
    const UNIT_TEXT = { mm: 'mm', deg: '°', count: '' }
    const fmtNum = (n) => (Number.isInteger(n) ? String(n) : String(Math.round(n * 1000) / 1000))
    const WORST = { confirmed: 0, adopted: 1, needs: 2, missing: 3, invalid: 4 }

    function RelationGraph({ scene, groups, selected, onSelect, t }) {
      const graph = useMemo(() => graphLayout(scene), [scene])
      if (!graph || !graph.nodes.length) return null
      const byId = new Map(groups.map((g) => [g.id, g]))
      const comp = new Map(scene.components.map((c) => [c.id, c]))
      const worst = (id) => {
        const rows = byId.get(id)?.rows ?? []
        return rows.length ? rows.reduce((w, r) => (WORST[r.status] > WORST[w] ? r.status : w), 'confirmed') : 'none'
      }
      const done = (id) => (byId.get(id)?.rows ?? []).filter((r) => r.status === 'confirmed' || r.status === 'adopted').length
      const total = (id) => (byId.get(id)?.rows ?? []).length
      const hit = (id, label, kids) => h('g', { key: id, className: `hit s-${worst(id)}${selected === id ? ' sel' : ''}`, tabIndex: 0, role: 'button', 'aria-label': label, onClick: () => onSelect(id), onKeyDown: (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onSelect(id) } } }, kids)
      const nodeAt = new Map(graph.nodes.map((n) => [n.id, n]))
      const wrap = (name) => (name.length <= 7 ? [name] : [name.slice(0, Math.ceil(name.length / 2)), name.length > 14 ? `${name.slice(Math.ceil(name.length / 2), 13)}…` : name.slice(Math.ceil(name.length / 2))])
      const children = []
      children.push(h('defs', { key: 'defs' }, h('marker', { id: 'acad-arr', viewBox: '0 0 10 10', refX: 9, refY: 5, markerWidth: 7, markerHeight: 7, orient: 'auto-start-reverse' }, h('path', { d: 'M 0 0 L 10 5 L 0 10 z', fill: 'var(--dsw-alias-label-secondary)' }))))
      if (graph.frame) children.push(h('rect', { key: 'frame', className: 'frame', x: graph.frame.x, y: graph.frame.y, width: graph.frame.w, height: graph.frame.h, rx: 12 }))
      graph.edges.forEach((e, i) => children.push(h('path', { key: `e${i}`, className: `edge ${e.type}`, d: e.d, markerEnd: e.type === 'pattern_of' ? undefined : 'url(#acad-arr)' })))
      if (graph.pill) {
        const c = comp.get(graph.pill.id)
        graph.dots.forEach((d) => { const n = nodeAt.get(d.id); children.push(h('line', { key: `s${d.id}`, className: 'stem', x1: d.x, y1: n.y + n.h, x2: d.x, y2: d.y }), h('circle', { key: `d${d.id}`, className: 'dot', cx: d.x, cy: d.y, r: 4 })) })
        children.push(hit(graph.pill.id, `${c.name}`, [h('rect', { key: 'r', className: 'pill', x: graph.pill.x, y: graph.pill.y, width: graph.pill.w, height: graph.pill.h, rx: 13 }), h('text', { key: 't', x: graph.pill.x + graph.pill.w / 2, y: graph.pill.y + 17, textAnchor: 'middle', fontSize: 12 }, `${c.name} · ${done(c.id)}/${total(c.id)}`)]))
      }
      if (graph.label) {
        const c = comp.get(graph.label.id)
        children.push(hit(graph.label.id, `${c.name}`, [h('rect', { key: 'r', className: 'tagbox', x: graph.label.x, y: graph.label.y, width: graph.label.w, height: graph.label.h, rx: 6, stroke: 'var(--c)' }), h('text', { key: 't', x: graph.label.x + 8, y: graph.label.y + 16, fontSize: 12 }, `${c.name} · ${done(c.id)}/${total(c.id)}`)]))
      }
      if (graph.chip) children.push(hit('assembly', t('wholeMachine'), [h('rect', { key: 'r', className: 'tagbox', x: graph.chip.x, y: graph.chip.y, width: graph.chip.w, height: graph.chip.h, rx: 6, stroke: 'var(--c)' }), h('text', { key: 't', x: graph.chip.x + 8, y: graph.chip.y + 17, fontSize: 12 }, `${t('wholeMachine')} · ${done('assembly')}/${total('assembly')}`)]))
      for (const n of graph.nodes) {
        const c = comp.get(n.id)
        const lines = wrap(c.name)
        const frac = total(n.id) ? done(n.id) / total(n.id) : 0
        children.push(h('g', { key: `n${n.id}`, transform: `translate(${n.x} ${n.y})` }, hit(n.id, `${c.name}，${done(n.id)}/${total(n.id)}`, [
          h('title', { key: 'ti' }, `${c.name}（${c.id}）`),
          h('rect', { key: 'b', className: 'nodebox', width: n.w, height: n.h, rx: 8, stroke: 'var(--c)' }),
          ...lines.map((line, i) => h('text', { key: `l${i}`, x: n.w / 2, y: 18 + i * 14, textAnchor: 'middle', fontSize: 12.5, fontWeight: 600 }, line)),
          h('text', { key: 'id', className: 'muted', x: n.w / 2, y: 18 + lines.length * 14 + 2, textAnchor: 'middle', fontSize: 10 }, c.id),
          h('rect', { key: 'tr', className: 'bartrack', x: 10, y: n.h - 12, width: n.w - 20, height: 4, rx: 2 }),
          h('rect', { key: 'fg', x: 10, y: n.h - 12, width: (n.w - 20) * frac, height: 4, rx: 2, fill: 'var(--acad-ok)' }),
          c.count ? h('text', { key: 'cn', className: 'muted', x: n.w - 8, y: 13, textAnchor: 'end', fontSize: 10.5 }, `×${c.count}`) : null,
        ])))
      }
      return h(Card, { title: t('sectionRelations'), aside: h('span', { className: 'acad-card-aside', title: t('graphHint') }, '?') },
        h('div', { className: 'acad-graph' }, h('svg', { viewBox: `0 0 ${graph.width} ${graph.height}`, width: graph.width, height: graph.height, role: 'group', 'aria-label': t('sectionRelations') }, children)))
    }

    function DimRow({ row, onDraft, t }) {
      const adopt = () => onDraft(row.key, String(row.candidate))
      const action = row.status === 'needs' && row.candidate !== null
        ? h('button', { type: 'button', className: 'acad-ghost', title: String(row.candidate), onClick: adopt }, t('dimAdopt'))
        : row.draft !== null && row.draft !== ''
          ? h('button', { type: 'button', className: 'acad-ghost', onClick: () => onDraft(row.key, null) }, t('dimUndo'))
          : null
      return h('div', { className: 'acad-dim', 'data-s': row.status },
        h('div', { className: 'acad-dim-l1' },
          h('span', { className: 'acad-dim-name' }, row.name),
          GLOSS_KEYS[row.name] && h('span', { className: 'acad-dim-gloss' }, GLOSS_KEYS[row.name]),
          h(Pill, { tone: 'muted' }, t(`dimKind_${row.source}`)),
          h(Pill, { tone: row.status === 'confirmed' ? 'ok' : row.status === 'needs' || row.status === 'adopted' ? 'warn' : 'bad' }, t(`dimStatus_${row.status}`))),
        h('div', { className: 'acad-dim-l2' },
          h('input', {
            type: 'text', inputMode: 'decimal', autoComplete: 'off', spellCheck: false, 'aria-label': `${row.componentId} ${row.name}`,
            placeholder: row.candidate === null ? t('dimRequired') : fmtNum(row.candidate),
            value: row.draft ?? (row.settled ? fmtNum(row.candidate) : ''),
            onChange: (e) => onDraft(row.key, e.target.value),
            onKeyDown: (e) => { if (e.key === 'Enter' && row.draft === null && row.candidate !== null && !row.settled) { e.preventDefault(); adopt() } },
          }),
          h('span', { className: 'acad-dim-unit' }, UNIT_TEXT[row.unit] ?? row.unit),
          action,
          row.confidence > 0 && !row.settled && h('span', { className: 'acad-conf' }, fmtNum(row.confidence))),
        row.error && h('p', { className: 'acad-dim-err' }, row.error))
    }

    function ConfirmPanel({ data, t }) {
      const scene = data.scene
      const [drafts, setDrafts] = useState({})
      const [selected, setSelected] = useState(null)
      const [message, setMessage] = useState('')
      const [copyState, setCopyState] = useState('')
      // 换了任务（清单换文件）时草稿作废；同一任务里 Scene 更新（用户在对话里确认了一部分）时保留草稿
      useEffect(() => { setDrafts({}); setMessage('') }, [data.jobId])

      const rows = useMemo(() => dimensionRows(scene, drafts), [scene, drafts])
      const summary = dimensionSummary(rows)
      const groups = useMemo(() => groupDimensions(scene, rows), [scene, rows])
      const setDraft = useCallback((key, value) => {
        setMessage('')
        setCopyState('')
        setDrafts((previous) => {
          const next = { ...previous }
          if (value === null) delete next[key]
          else next[key] = value
          return next
        })
      }, [])
      const asIs = rows.filter((r) => r.status === 'adopted' && r.parsed === r.candidate).length
      const candidates = rows.filter((r) => r.status === 'needs' && r.candidate !== null).length
      const high = rows.filter((r) => r.status === 'needs' && r.confidence >= 0.8).length
      const undoable = rows.filter((r) => r.status === 'adopted' || r.status === 'invalid').length
      const adoptedCount = rows.filter((r) => r.status === 'adopted').length
      const errorCount = new Set(rows.filter((r) => r.error).map((r) => r.error)).size

      const adoptAll = () => {
        const r = adoptCandidates(rows, drafts)
        setDrafts(r.drafts)
        setMessage(r.skipped ? t('adoptedSkipped', { n: r.adopted, skipped: r.skipped }) : t('adoptedMsg', { n: r.adopted }))
      }
      const adoptHigh = () => {
        const r = adoptCandidates(rows, drafts, (row) => row.confidence >= 0.8)
        setDrafts(r.drafts)
        setMessage(t('adoptedMsg', { n: r.adopted }))
      }
      const undo = () => {
        const keys = rows.filter((r) => r.status === 'adopted' || r.status === 'invalid').map((r) => r.key)
        setDrafts((previous) => Object.fromEntries(Object.entries(previous).filter(([k]) => !keys.includes(k))))
        setMessage(t('undoneMsg', { n: keys.length }))
      }
      const copy = async () => {
        const text = confirmationText(data.jobId, rows)
        try {
          await navigator.clipboard.writeText(text)
          setCopyState(t('copiedConfirm'))
        } catch {
          // 剪贴板不可用（权限或非安全上下文）：把内容放进页面，用户手动选中复制
          setCopyState(text)
        }
      }

      let note
      let tone = ''
      if (message) note = message
      else if (errorCount) { note = t('confirmErrors', { n: errorCount }); tone = 'warn' }
      else if (summary.left === 0) { note = t('confirmAllReady'); tone = 'ok' }
      else if (summary.missing) note = t('confirmMissing', { n: summary.missing })
      else note = t('confirmLeft', { n: summary.left })
      if (asIs) note += `。${t('adoptedAsIs', { n: asIs })}`
      const pct = (n) => `${(n / Math.max(summary.total, 1)) * 100}%`
      const asText = copyState && copyState !== t('copiedConfirm')

      return h(React.Fragment, null,
        h('div', { className: 'acad-confirm-bar' },
          h('div', { className: 'acad-card-head', style: { margin: 0 } },
            h('span', { className: 'acad-card-title' }, t('sectionConfirm')),
            h('span', { className: 'acad-card-aside' }, t('confirmProgress', { ready: summary.confirmed + summary.adopted, total: summary.total }))),
          h('div', { className: 'acad-meter', role: 'progressbar', 'aria-valuemin': 0, 'aria-valuemax': summary.total, 'aria-valuenow': summary.confirmed + summary.adopted },
            h('i', { className: 'ok', style: { width: pct(summary.confirmed) } }), h('i', { className: 'active', style: { width: pct(summary.adopted) } })),
          h('div', { className: 'acad-sub' }, t('confirmDetail', summary)),
          h('div', { className: 'acad-actions' },
            h('button', { type: 'button', className: 'acad-ghost', disabled: !candidates, onClick: adoptAll }, t('adoptAll', { n: candidates })),
            h('button', { type: 'button', className: 'acad-ghost', disabled: !high, onClick: adoptHigh }, t('adoptHigh', { n: high })),
            h('button', { type: 'button', className: 'acad-ghost', disabled: !undoable, onClick: undo }, t('undoDrafts', { n: undoable })),
            h('button', { type: 'button', className: 'acad-ghost', 'data-primary': 'true', disabled: !adoptedCount || summary.invalid > 0, onClick: copy }, t('copyConfirm', { n: adoptedCount }))),
          h('div', { className: 'acad-sub', role: 'status', 'aria-live': 'polite', style: tone === 'warn' ? { color: 'var(--acad-warn)' } : tone === 'ok' ? { color: 'var(--acad-ok)' } : undefined }, copyState && !asText ? copyState : note),
          asText && h('textarea', { readOnly: true, rows: 6, value: copyState, onFocus: (e) => e.target.select(), style: { width: '100%', font: '12px ui-monospace,Menlo,monospace' } }),
          h('div', { className: 'acad-note', style: { margin: 0 } }, t('confirmHowTo'))),
        h(RelationGraph, { scene, groups, selected, onSelect: (id) => setSelected((previous) => (previous === id ? null : id)), t }),
        groups.map((g) => {
          const worst = g.rows.reduce((w, r) => (WORST[r.status] > WORST[w] ? r.status : w), 'confirmed')
          const ready = g.rows.filter((r) => r.status === 'confirmed' || r.status === 'adopted').length
          return h('section', { key: g.id, className: 'acad-comp', 'data-s': worst, 'data-sel': selected === g.id ? 'true' : undefined },
            h('button', { type: 'button', className: 'acad-comp-head', onClick: () => setSelected((previous) => (previous === g.id ? null : g.id)) }, h('b', null, g.id === 'assembly' ? t('wholeMachine') : g.name), h('code', null, g.id), h('span', { className: 'acad-card-aside' }, `${ready}/${g.rows.length}`)),
            g.rows.map((row) => h(DimRow, { key: row.key, row, onDraft: setDraft, t })))
        }),
        (scene.assumptions.length > 0 || scene.unknowns.length > 0) && h(Card, { title: t('sectionAssumptions') },
          h('div', { className: 'acad-notes' },
            scene.assumptions.length > 0 && h('div', null, h('ul', null, scene.assumptions.map((a, i) => h('li', { key: i }, a)))),
            scene.unknowns.length > 0 && h('div', null, h('h4', null, t('sectionUnknowns')), h('ul', null, scene.unknowns.map((a, i) => h('li', { key: i }, a)))),
            h('div', { className: 'acad-note' }, t('notesHint')))))
    }

    // ───────────────────────── 结果页本体 ─────────────────────────

    function ResultBody({ content, resourceAddress }) {
      const t = useT()
      const address = parseSessionFileAddress(resourceAddress)
      const sessionId = address?.sessionId
      const stateRef = useRef('')
      const text = useManifest(address, useMemo(() => manifestText(content), [content]), stateRef)
      const parsed = useMemo(() => (text ? parseManifest(text) : null), [text])
      // 清单里 exports.rev 变了才重新读 STL；这里用路径加 rev 作为 key，避免每次清单更新（只是进度变了）都重读 1MB 以上的模型
      const data = parsed?.ok ? parsed.data : null
      stateRef.current = data?.state ?? ''

      if (!parsed) return h('div', { className: 'acad-root' }, h('style', null, STYLE), h('div', { className: 'acad-center' }, h('span', { className: 'acad-spinner' }), t('loadingManifest')))
      if (!parsed.ok) {
        return h('div', { className: 'acad-root' }, h('style', null, STYLE),
          h('div', { className: 'acad-center' }, parsed.reason === 'version' ? t('manifestVersion') : t('manifestParse')))
      }
      const early = earlyPhaseOf(data)
      if (early !== 'modeling') {
        // 规划之前：分析中、规划中、等用户确认、可以规划、失败。有计划之后才是下面的建模和结果页
        return h('div', { className: 'acad-root' }, h('style', null, STYLE),
          h(Header, { data, t }),
          early === 'analyzing' || early === 'planning' ? h(WaitPanel, { key: 'w', data, t, kind: early }) : null,
          early === 'ready_to_plan' ? h('div', { key: 'r', className: 'acad-banner', 'data-tone': 'ok' }, t('readyToPlanNote')) : null,
          data.scene && (early === 'confirming' || early === 'ready_to_plan' || early === 'planning') ? h(ConfirmPanel, { key: data.jobId, data, t }) : null,
          h(LimitsCard, { data, t }))
      }
      const phase = phaseOf(data)
      return h('div', { className: 'acad-root' }, h('style', null, STYLE),
        h(Header, { data, t }),
        phase === 'ready'
          ? h(ModelSection, { key: address?.path, data, sessionId, t })
          : [h(BuildingPanel, { key: 'b', data, t }), h(PartsCard, { key: 'p', data, t })],
        h(CheckCard, { data, t }),
        h(ReviewCard, { data, t }),
        h(LimitsCard, { data, t }),
        h(FilesCard, { data, sessionId, t }),
        h(ReplanCard, { data, t }),
        h(StepsCard, { data, t, defaultOpen: phase !== 'ready' }))
    }

    // ───────────────────────── 对话卡片：cad_job_status ─────────────────────────

    const textOf = (block) => (block.content ?? []).map((item) => (item?.type === 'text' ? item.text : '')).join('\n')

    function StatusCard(props) {
      const t = useT()
      const { phase, block, cwd } = props
      const parsed = useMemo(() => (phase === 'result' ? parseStatusText(textOf(block)) : null), [phase, block])
      const failed = phase === 'result' && (block.isError || !parsed?.ok)
      const open = useCallback(() => {
        if (parsed?.ok && parsed.resultFile) services.openResult?.(parsed.resultFile, cwd)
      }, [parsed, cwd])

      // 自动展示：一个任务第一次出现结果清单时就打开（建模中先看进度，完成后同一页变成结果）。
      // 只对刚产生的调用生效，重新加载页面时历史记录不会弹出
      const fresh = phase === 'result' && Date.now() - (block.time ?? 0) < FRESH_MS
      useEffect(() => {
        if (!fresh || failed || !parsed?.ok || !parsed.resultFile || autoOpened.has(parsed.jobId)) return
        autoOpened.add(parsed.jobId)
        open()
      }, [fresh, failed, parsed, open])

      // toolview 一旦命中就替换整行，所以每个阶段都要画出内容：查询中、失败、进行中、完成
      const line = (state, icon, title, sub, action) => h(React.Fragment, null, h('style', null, STYLE),
        h('div', { className: 'acad-msg', 'data-state': state },
          h('div', { className: 'acad-msg-head' },
            h('span', { className: 'acad-msg-icon' }, icon),
            h('div', { className: 'acad-msg-text' },
              h('div', { className: 'acad-msg-title' }, title),
              sub && h('div', { className: 'acad-msg-sub' }, sub)),
            action)))
      if (phase !== 'result') return line('running', h('span', { className: 'acad-spinner' }), t('statusChecking'))
      if (failed) {
        return line('error', Svg(ICON.cross, { width: 18, height: 18 }), t('statusFailed'), textOf(block).split('\n')[0].slice(0, 140))
      }
      const state = parsed.state
      const title = documentNameOf(parsed.resultFile) || parsed.jobId
      const sub = state === 'COMPLETED' ? t('badgeCompleted')
        : state === 'REVIEWING' ? `${t('badgeReviewing')} · ${parsed.done}/${parsed.total}`
        : state === 'FAILED' ? `${t('badgeFailed')} · ${parsed.done}/${parsed.total}`
        : `${t('badgeRunning')} · ${parsed.done}/${parsed.total}`
      return line(state === 'FAILED' ? 'error' : 'ok', Svg(state === 'FAILED' ? ICON.cross : ICON.cube, { width: 18, height: 18 }), title, sub,
        parsed.resultFile && h('button', { type: 'button', className: 'acad-primary', onClick: open }, t('openResult')))
    }

    return {
      inject: ['slots', 'documentPreviews', 'sidebarRight', 'locale', 'remote', 'remote.workspaceFiles'],
      apply(ctx) {
        services.locale = ctx.locale
        services.readBytes = (sessionId, path, signal) => ctx.remote.workspaceFiles.readBytes(sessionId, path, {}, signal)
        services.openResult = (path, cwd) => {
          // 当前显示的会话；卡片只在会话画面里渲染，两者一致
          const sessionId = ctx.sidebarRight.mounted.getSnapshot()
          if (!sessionId || !isResultFile(path)) return
          ctx.sidebarRight.openResource(sessionFileAddress(sessionId, cwd, path))
        }
        ctx.effect(() => () => {
          services.locale = undefined
          services.readBytes = undefined
          services.openResult = undefined
        }, 'ai-cad: services')
        ctx.effect(() => ctx.documentPreviews.register({
          id: BODY_ID,
          extensions: ['cad.json'],
          priority: 'extension',
          title: () => makeT(ctx.locale.getSnapshot().active)('title'),
          loading: 'text-pages',
        }), 'ai-cad: result metadata')
        ctx.effect(() => ctx.slots.inject('sidebar.right.tab.document', () => ctx.slots.register(
          { name: 'sidebar.right.tab.document', key: BODY_ID },
          ResultBody,
        )), 'ai-cad: result body')
        ctx.effect(() => ctx.slots.inject('tool.call.toolview', () => ctx.slots.register(
          { name: 'tool.call.toolview', key: 'cad_job_status' },
          StatusCard,
        )), 'ai-cad: status card')
      },
    }
  },
})
