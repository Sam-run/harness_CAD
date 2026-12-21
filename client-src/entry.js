// 浏览器端入口。构建：npm run build:client（esbuild 打包成 ../client.js）。React 来自 DSH 的模块表，three.js 打进 bundle。
//
// 三件事：
//   1. 结果页：把 <任务 ID>.cad.json 注册为文档预览，在右侧栏显示 3D 模型、零件表、检查结果、导出文件、预览图和各次运行。
//   2. cad_build_model、cad_job_status 的对话卡片：显示任务状态和当前版本，给出"在右侧查看"按钮。
//   3. 自动展示：任务第一次出现结果清单时，把它在右侧栏打开（只对刚产生的结果，重新加载页面不会重放）。
import { createViewer } from './viewer.js'
import {
  badgeOf, colorsByIndex, documentNameOf, elapsedSince, exportOf, formatBbox, formatBytes, formatElapsed, formatInt, formatVolume, groupColor, groupParts,
  isResultFile, manifestText, meshOpen, parseManifest, parseSessionFileAddress, parseStatusText, phaseOf, pollInterval, partTitle, selectionTitle, sessionFileAddress, sortViews,
} from './model.js'
import { makeT } from './locale.js'
import { STYLE } from './style.js'

const BODY_ID = 'dsh-ai-cad/result'
const FRESH_MS = 30_000
// 显示结果卡片的工具：建模本身和查询进度
const TOOL_CARDS = ['cad_build_model', 'cad_job_status']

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
      const [tab, setTab] = useState(hasWebgl && file ? '3d' : 'images')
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
            hasWebgl && file && h(IconButton, { label: t('viewer3d'), active: tab === '3d', onClick: () => setTab('3d') }, Svg(ICON.cube), h('span', null, t('viewer3d'))),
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
        hasParts && tab === '3d' &&
          h(PartList, { t, parts: listParts, groups, selected, hover, hidden, collapsed, chosen, onRow: toggleRow, onGroup: toggleGroup, onHidden: toggleHidden, onCollapse: toggleCollapsed, onHover: hoverRow, onClear: () => setSelected(new Set()), onKeyDown }))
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


    // ───────────────────────── 结果页各部分 ─────────────────────────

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

    function Header({ data, t }) {
      const badge = badgeOf(data)
      return h('header', { className: 'acad-head' },
        h('div', { className: 'acad-head-row' },
          h('span', { className: 'acad-doc', title: data.jobId }, data.version !== null ? `${t('title')} · ${t('versionLabel', { n: data.version })}` : t('title')),
          h('span', { className: 'acad-badge', 'data-tone': badge.tone }, t(`badge${badge.key[0].toUpperCase()}${badge.key.slice(1)}`))),
        data.request && h('div', { className: 'acad-sub', title: data.request }, data.request),
        data.state === 'FAILED' && data.error && h('div', { className: 'acad-banner', 'data-tone': 'bad' }, t('failedNote', { error: data.error })),
        data.state === 'FAILED' && data.error && data.version !== null && h('div', { className: 'acad-banner', 'data-tone': 'warn' }, t('keptNote', { n: data.version })),
        meshOpen(data) && h('div', { className: 'acad-banner', 'data-tone': 'warn' }, t('meshIssue')))
    }

    /** 可折叠的卡片 */
    function Fold({ title, aside, defaultOpen, children }) {
      const [open, setOpen] = useState(defaultOpen)
      return h('section', { className: 'acad-card' },
        h('button', { type: 'button', className: 'acad-fold-head', 'aria-expanded': open, onClick: () => setOpen(!open) },
          h('span', { className: 'acad-chev', 'data-open': open ? 'true' : undefined }, Svg(ICON.chevron, { width: 12, height: 12 })),
          h('span', { className: 'acad-card-title' }, title),
          aside && h('span', { className: 'acad-card-aside' }, aside)),
        open && h('div', { style: { marginTop: 8 } }, children))
    }

    function CheckCard({ data, t }) {
      const c = data.check
      if (!c) return null
      const notes = [
        ...c.isolated.length ? [{ tone: 'warn', text: t('isolatedNote', { parts: c.isolated.join(t('listSep')) }) }] : [],
        ...c.unchecked.length ? [{ tone: 'muted', text: t('uncheckedNote', { parts: c.unchecked.join(t('listSep')) }) }] : [],
        ...c.notices.map((text) => ({ tone: 'warn', text })),
        ...c.previewError ? [{ tone: 'warn', text: t('previewErrorNote', { error: c.previewError }) }] : [],
      ]
      return h(Card, { title: t('sectionCheck'), aside: h(Pill, { tone: notes.some((n) => n.tone === 'warn') ? 'warn' : 'ok' }, notes.some((n) => n.tone === 'warn') ? t('checkNotes') : t('checkClean')) },
        h('div', { className: 'acad-stats' },
          h(Stat, { label: t('partsStat'), value: formatInt(c.parts) }),
          h(Stat, { label: t('solids'), value: c.solids !== undefined ? formatInt(c.solids) : '' }),
          h(Stat, { label: t('volume'), value: c.volumeMm3 !== undefined ? formatVolume(c.volumeMm3) : '' }),
          h(Stat, { label: t('bbox'), value: formatBbox(c.bbox), wide: true })),
        notes.length > 0 && h('ul', { className: 'acad-list' }, notes.map((n, i) => h('li', { key: i, className: 'acad-issue' }, h(Pill, { tone: n.tone }, '!'), h('span', null, n.text)))))
    }

    function ChangesCard({ data, t }) {
      if (!data.changes || !data.changes.text) return null
      return h(Card, { title: t('sectionChanges'), aside: h('span', { className: 'acad-card-aside' }, t('changesCount', { n: data.changes.count })) },
        h('div', { className: 'acad-sub', style: { display: 'block' } }, data.changes.text))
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
      if (file.parts.length > 0) facts.push(h('span', { key: 'p' }, t('partsOfFile', { n: formatInt(file.parts.length) })))
      if (file.facets !== undefined) facts.push(h('span', { key: 'f' }, t('facetsOf', { n: formatInt(file.facets) })))
      if (file.closed !== undefined) facts.push(h('span', { key: 'c', className: file.closed ? 'ok' : 'bad' }, file.closed ? t('closedMesh') : t('openMesh')))
      return h('div', { className: 'acad-file' },
        h('span', { className: 'acad-ext', 'data-format': file.format }, file.format),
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
      return h(Card, { title: t('sectionFiles') },
        h('div', { className: 'acad-files' }, files.map((f) => h(FileRow, { key: f.path, file: f, sessionId, t }))))
    }

    /** 零件表：每个零件的实测尺寸、体积和实体块数 */
    function PartsTable({ data, t }) {
      if (data.parts.length === 0) return null
      return h(Fold, { title: t('sectionParts'), aside: t('partsCount', { n: data.parts.length }), defaultOpen: false },
        h('div', { className: 'acad-table', role: 'table' }, data.parts.map((p) => h('div', { key: p.name, className: 'acad-trow', role: 'row' },
          h('span', { className: 'acad-tname', title: p.name }, p.name, p.solids > 1 && h('small', null, ` ×${p.solids}`)),
          h('span', { className: 'acad-tcell' }, p.size ? formatBbox({ x: p.size[0], y: p.size[1], z: p.size[2] }) : ''),
          h('span', { className: 'acad-tcell' }, p.volumeMm3 !== undefined ? formatVolume(p.volumeMm3) : '')))))
    }

    function VersionsCard({ data, t }) {
      if (data.versions.length < 2) return null
      return h(Fold, { title: t('sectionVersions'), aside: t('versionsCount', { n: data.versions.length }), defaultOpen: false },
        h('ul', { className: 'acad-list', style: { marginTop: 0 } }, [...data.versions].reverse().map((v) => h('li', { key: v.version, className: 'acad-issue' },
          h(Pill, { tone: v.version === data.version ? 'ok' : 'muted' }, t('versionLabel', { n: v.version })),
          h('span', null, v.change || t('versionFirst'), h('small', null, ` · ${t('partsCount', { n: v.parts })}`))))),
        h('div', { className: 'acad-note' }, t('versionsNote')))
    }

    /** 最近一轮每次运行的结果。建模中默认展开 */
    function RunsCard({ data, t }) {
      if (data.process.length === 0) return null
      const tone = { running: 'active', ok: 'ok', fail: 'bad' }
      return h(Fold, { title: t('sectionRuns'), aside: t('runsCount', { n: data.process.filter((p) => !p.notCounted).length }), defaultOpen: data.state === 'RUNNING' },
        h('ul', { className: 'acad-list', style: { marginTop: 0 } }, data.process.map((p, i) => h('li', { key: i, className: 'acad-issue' },
          h(Pill, { tone: tone[p.state] }, p.notCounted ? '–' : t('runLine', { n: p.n })),
          h('span', null, p.notCounted ? t('runRejected') : t(`run_${p.state}`), p.elapsed !== undefined && p.state !== 'running' && h('small', null, ` · ${formatElapsed(Math.round(p.elapsed))}`),
            p.state === 'fail' && p.error && h('small', { style: { display: 'block', color: 'var(--acad-bad)' } }, p.error))))))
    }

    function BuildingPanel({ data, t }) {
      const now = useNow(Boolean(data.progress?.since))
      return h('section', { className: 'acad-card acad-wait', role: 'status' },
        h('span', { className: 'acad-spinner' }),
        h('div', { className: 'acad-wait-title' }, t('buildingTitle')),
        data.progress?.since && h('div', { className: 'acad-wait-timer' }, t('buildingElapsed', { time: formatElapsed(elapsedSince(data.progress.since, now)) })),
        h('div', { className: 'acad-sub', style: { textAlign: 'center' } }, data.progress?.run > 0 ? t('buildingRun', { n: data.progress.run }) : t('buildingThinking')))
    }

    function EmptyPanel({ data, t }) {
      return h('section', { className: 'acad-card acad-wait' },
        h('div', { className: 'acad-wait-title' }, data.state === 'FAILED' ? t('badgeFailed') : t('emptyTitle')),
        h('div', { className: 'acad-sub', style: { textAlign: 'center' } }, t('emptySub')))
    }

    // ───────────────────────── 结果页本体 ─────────────────────────

    function ResultBody({ content, resourceAddress }) {
      const t = useT()
      const address = parseSessionFileAddress(resourceAddress)
      const sessionId = address?.sessionId
      const stateRef = useRef('')
      const text = useManifest(address, useMemo(() => manifestText(content), [content]), stateRef)
      const parsed = useMemo(() => (text ? parseManifest(text) : null), [text])
      const data = parsed?.ok ? parsed.data : null
      stateRef.current = data?.state ?? ''

      if (!parsed) return h('div', { className: 'acad-root' }, h('style', null, STYLE), h('div', { className: 'acad-center' }, h('span', { className: 'acad-spinner' }), t('loadingManifest')))
      if (!parsed.ok) {
        return h('div', { className: 'acad-root' }, h('style', null, STYLE),
          h('div', { className: 'acad-center' }, parsed.reason === 'version' ? t('manifestVersion') : t('manifestParse')))
      }
      const phase = phaseOf(data)
      return h('div', { className: 'acad-root' }, h('style', null, STYLE),
        h(Header, { data, t }),
        data.state === 'RUNNING' && h(BuildingPanel, { data, t }),
        phase === 'ready' && h(ModelSection, { key: address?.path, data, sessionId, t }),
        phase === 'failed' || phase === 'empty' ? h(EmptyPanel, { data, t }) : null,
        h(ChangesCard, { data, t }),
        h(CheckCard, { data, t }),
        h(FilesCard, { data, sessionId, t }),
        h(PartsTable, { data, t }),
        h(VersionsCard, { data, t }),
        h(RunsCard, { data, t }))
    }

    // ───────────────────────── 对话卡片：cad_build_model、cad_job_status ─────────────────────────

    const textOf = (block) => (block.content ?? []).map((item) => (item?.type === 'text' ? item.text : '')).join('\n')

    function StatusCard(props) {
      const t = useT()
      const { phase, block, cwd } = props
      const parsed = useMemo(() => (phase === 'result' ? parseStatusText(textOf(block)) : null), [phase, block])
      const failed = phase === 'result' && (block.isError || !parsed?.ok)
      const open = useCallback(() => {
        if (parsed?.ok && parsed.resultFile) services.openResult?.(parsed.resultFile, cwd)
      }, [parsed, cwd])

      // 自动展示：一个任务第一次出现结果清单时就打开。只对刚产生的调用生效，重新加载页面时历史记录不会弹出
      const fresh = phase === 'result' && Date.now() - (block.time ?? 0) < FRESH_MS
      useEffect(() => {
        if (!fresh || failed || !parsed?.ok || !parsed.resultFile || autoOpened.has(parsed.jobId)) return
        autoOpened.add(parsed.jobId)
        open()
      }, [fresh, failed, parsed, open])

      // toolview 一旦命中就替换整行，所以每个阶段都要画出内容：运行中、失败、完成
      const line = (state, icon, title, sub, action) => h(React.Fragment, null, h('style', null, STYLE),
        h('div', { className: 'acad-msg', 'data-state': state },
          h('div', { className: 'acad-msg-head' },
            h('span', { className: 'acad-msg-icon' }, icon),
            h('div', { className: 'acad-msg-text' },
              h('div', { className: 'acad-msg-title' }, title),
              sub && h('div', { className: 'acad-msg-sub' }, sub)),
            action)))
      if (phase !== 'result') return line('running', h('span', { className: 'acad-spinner' }), t('statusRunning'))
      if (failed) return line('error', Svg(ICON.cross, { width: 18, height: 18 }), t('statusFailed'), textOf(block).split('\n')[0].slice(0, 140))
      const state = parsed.state
      const title = parsed.version !== null ? `${t('title')} · ${t('versionLabel', { n: parsed.version })}` : t('title')
      const sub = state === 'FAILED' ? t('badgeFailed') : state === 'RUNNING' ? t('badgeRunning') : parsed.version === null ? t('badgeNoModel') : t('badgeCompleted')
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
        for (const key of TOOL_CARDS) {
          ctx.effect(() => ctx.slots.inject('tool.call.toolview', () => ctx.slots.register(
            { name: 'tool.call.toolview', key },
            StatusCard,
          )), `ai-cad: ${key} card`)
        }
      },
    }
  },
})
