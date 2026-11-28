// three.js 查看器：加载 GLB（按部件）或 STL（整体），入场旋转展示，拖动旋转、滚轮缩放、双击复位。
// GLB 时每个部件可以点选、悬停高亮、隐藏，其余部件淡出，支持爆炸视图和相机飞向选中的部件。
// 不依赖 React。React 层通过 createViewer 返回的句柄和 hooks 回调通信。
//
// 网格只有三角面，没有法线：明暗靠"按折角平滑法线 + 环境光 + 一盏主光 + 轮廓线"做出层次。
// 导出的网格是 FreeCAD 的剖分结果，面片偏粗，直接用面法线会出现一块一块的棱面，折角平滑后圆柱、锥体才像圆的。
//
// 坐标：几何保持导出时的毫米和 Z 向上。GLB 的根节点带"毫米转米、Z 向上转 Y 向上"的变换，
// 这里加载后直接丢弃根节点，只取各部件网格的原始顶点，所以两种格式在查看器里用的是同一套坐标。
import {
  ACESFilmicToneMapping,
  AmbientLight,
  Box3,
  BufferAttribute,
  BufferGeometry,
  Color,
  DirectionalLight,
  EdgesGeometry,
  Group,
  LineBasicMaterial,
  LineSegments,
  Mesh,
  MeshStandardMaterial,
  PerspectiveCamera,
  PMREMGenerator,
  Raycaster,
  Scene,
  SRGBColorSpace,
  Vector2,
  Vector3,
  WebGLRenderer,
} from 'three'
import { STLLoader } from 'three/examples/jsm/loaders/STLLoader.js'
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js'
import { RoomEnvironment } from 'three/examples/jsm/environments/RoomEnvironment.js'
import { mergeVertices, toCreasedNormals } from 'three/examples/jsm/utils/BufferGeometryUtils.js'
import { parseGlb, stlFacets } from './model.js'
import { cameraUp, fitDistance, isAxial, viewBasis, viewDirection } from './views.js'

const INTRO_SECONDS = 1.6
// 折角平滑：夹角小于它的相邻面共用法线（圆面变圆），大于它的保持锐边（盖子边缘、台阶）
const CREASE_ANGLE = (38 * Math.PI) / 180
// 超过这个面片数就不做边缘轮廓线（EdgesGeometry 对大网格很慢）
const MAX_EDGE_FACETS = 400_000
const SELECT_COLOR = new Color(0x3b82f6)
const HOVER_COLOR = new Color(0x93c5fd)
const DEFAULT_COLOR = '#7a96b8'
// 爆炸时按"离整体中心越远移得越远"：基础位移占整体半径的比例，再加上部件到中心距离的一部分
const EXPLODE_BASE = 0.16
const EXPLODE_SPREAD = 0.4

const clamp01 = (v) => Math.min(Math.max(v, 0), 1)
const easeOut = (v) => 1 - (1 - v) ** 3
const easeInOut = (v) => (v < 0.5 ? 4 * v ** 3 : 1 - (-2 * v + 2) ** 3 / 2)

export function disposeObject(root) {
  root.traverse((node) => {
    if (!node.isMesh && !node.isLineSegments) return
    node.geometry?.dispose()
    for (const material of [].concat(node.material ?? [])) material.dispose()
  })
}

/** 三角网格 -> 折角平滑后的几何：先合并重复顶点，再按折角算法线 */
function smoothGeometry(geometry) {
  geometry.deleteAttribute('normal')
  const merged = mergeVertices(geometry, 1e-3)
  const smooth = toCreasedNormals(merged, CREASE_ANGLE)
  geometry.dispose()
  merged.dispose()
  smooth.computeBoundingBox()
  return smooth
}

function bodyMaterial(color) {
  return new MeshStandardMaterial({
    color: new Color(color),
    metalness: 0.35,
    roughness: 0.48,
    envMapIntensity: 0.9,
    polygonOffset: true,
    polygonOffsetFactor: 1,
    polygonOffsetUnits: 1,
  })
}

/**
 * 在 host 里创建查看器。
 * hooks：onState('loading' | 'ready' | 'failed' | 'invalid')、onReady({ facets, size, parts })、
 *        onSelect(Set<number>)、onHover(number | null)、onInteract()
 * parts 是 GLB 的部件（[{ name }]），STL 时为空数组。size 是 [x, y, z]，毫米。
 * 部件用下标标识，下标就是 GLB 里节点的顺序。
 */
export function createViewer(host, hooks) {
  const reducedMotion = globalThis.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false

  const renderer = new WebGLRenderer({ antialias: true, alpha: true })
  renderer.setPixelRatio(Math.min(globalThis.devicePixelRatio || 1, 2))
  renderer.outputColorSpace = SRGBColorSpace
  renderer.toneMapping = ACESFilmicToneMapping
  renderer.setClearAlpha(0)
  const dom = renderer.domElement
  dom.style.cssText = 'display:block;width:100%;height:100%;outline:none;touch-action:none'
  host.appendChild(dom)

  const scene = new Scene()
  const pmrem = new PMREMGenerator(renderer)
  const environment = pmrem.fromScene(new RoomEnvironment(), 0.04)
  scene.environment = environment.texture
  scene.add(new AmbientLight(0xffffff, 0.35))
  const key = new DirectionalLight(0xffffff, 1.6)
  scene.add(key, key.target)

  const camera = new PerspectiveCamera(36, 1, 0.1, 100000)
  // 相机 up 就是 OrbitControls 的旋转轴。FreeCAD 的 Z 是轴向：扁平的模型（风扇）取 Z，从斜上方看；
  // 沿 Z 细长的同轴模型（发动机）转轴要水平、进气端在左，取 -X，见 views.js
  camera.up.set(...cameraUp(false))
  let axial = false
  const makeControls = () => {
    const created = new OrbitControls(camera, dom)
    created.enableDamping = true
    created.dampingFactor = 0.09
    created.autoRotateSpeed = 1.6
    created.zoomToCursor = true
    // 用户一动手就结束入场动画
    created.addEventListener('start', () => {
      if (introActive) introTime = INTRO_SECONDS
      hooks.onInteract()
    })
    return created
  }
  let controls = makeControls()
  /** 切换相机的朝上方向。OrbitControls 在构造时记下旋转轴，之后不跟着 camera.up 变，所以要重新创建 */
  const useAxial = (next) => {
    if (next === axial) return
    axial = next
    camera.up.set(...cameraUp(next))
    const autoRotate = controls.autoRotate
    controls.dispose()
    controls = makeControls()
    controls.autoRotate = autoRotate
  }

  const raycaster = new Raycaster()
  const pointer = new Vector2()

  let model = null // Group：所有部件网格（和 STL 时的轮廓线）
  let parts = [] // [{ index, name, mesh, edges, color, origin, offset, delay }]
  let byMesh = new Map()
  let wholeMesh = null // STL：整体网格
  let wholeEdges = null
  let frame = 0
  let last = 0
  let disposed = false
  let visible = true
  let home = null
  let introTime = 0
  let introActive = false
  let tween = null
  let wireframe = false
  let outline = true
  let selected = new Set()
  let hover = null
  let hidden = new Set()
  let explodeTarget = 0
  let explodeCurrent = 0
  let laidOut = -1

  const resize = () => {
    const width = Math.max(host.clientWidth, 1)
    const height = Math.max(host.clientHeight, 1)
    renderer.setSize(width, height, false)
    camera.aspect = width / height
    camera.updateProjectionMatrix()
  }
  const resizeObserver = new ResizeObserver(resize)
  resizeObserver.observe(host)
  resize()

  const introCamera = (progress) => {
    // 入场时镜头从稍远处绕一小段弧推近到默认视角
    const ease = easeOut(progress)
    const offset = home.position.clone().sub(home.target)
    offset.multiplyScalar(1 + 0.5 * (1 - ease))
    offset.applyAxisAngle(camera.up, (1 - ease) * -1.1)
    camera.position.copy(home.target).add(offset)
    camera.lookAt(home.target)
  }

  /** 按当前爆炸程度摆放部件：每个部件从原位沿"整体中心指向部件中心"的方向外移 */
  const layout = (amount) => {
    for (const part of parts) part.mesh.position.lerpVectors(part.origin, part.exploded, amount)
  }

  const tick = (now) => {
    frame = 0
    if (disposed || !visible) return
    const dt = Math.min((now - last) / 1000, 0.1)
    last = now
    if (model && introActive) {
      introTime += dt
      introCamera(clamp01(introTime / INTRO_SECONDS))
      if (introTime >= INTRO_SECONDS) {
        introActive = false
        controls.enabled = true
        controls.target.copy(home.target)
      }
    }
    if (parts.length > 0 && !introActive) {
      const next = explodeCurrent + (explodeTarget - explodeCurrent) * (1 - Math.exp(-dt * 7))
      explodeCurrent = Math.abs(next - explodeTarget) < 5e-4 ? explodeTarget : next
      if (explodeCurrent !== laidOut) {
        layout(easeInOut(explodeCurrent))
        laidOut = explodeCurrent
      }
    }
    if (tween) {
      const progress = clamp01((now - tween.start) / tween.duration)
      const ease = 1 - (1 - progress) ** 3
      controls.target.lerpVectors(tween.fromTarget, tween.toTarget, ease)
      camera.position.lerpVectors(tween.fromPosition, tween.toPosition, ease)
      if (progress >= 1) tween = null
    }
    if (!introActive) controls.update()
    renderer.render(scene, camera)
    frame = requestAnimationFrame(tick)
  }
  const start = () => {
    if (frame || disposed || !visible) return
    last = performance.now()
    frame = requestAnimationFrame(tick)
  }
  const visibilityObserver = new IntersectionObserver((entries) => {
    visible = entries[entries.length - 1].isIntersecting
    if (visible) start()
  })
  visibilityObserver.observe(host)
  start()

  const clearModel = () => {
    if (model) {
      scene.remove(model)
      disposeObject(model)
    }
    model = wholeMesh = wholeEdges = null
    parts = []
    byMesh = new Map()
    selected = new Set()
    hover = null
    hidden = new Set()
    tween = null
    laidOut = -1
  }

  const frameModel = (box) => {
    const size = box.getSize(new Vector3())
    const center = box.getCenter(new Vector3())
    const radius = Math.max(size.length() / 2, 1e-3)
    useAxial(isAxial([size.x, size.y, size.z]))
    const distance = radius / Math.sin((camera.fov * Math.PI) / 360)
    const direction = new Vector3(...viewDirection('iso', axial))
    // 细长模型的包围球比它的投影大得多（转轴水平时画面上下一大半是空的），按投影轮廓取景才铺得满
    const homeDistance = axial ? fitDistance([size.x, size.y, size.z], viewBasis('iso', true), camera.fov, camera.aspect) : distance * 1.05
    camera.near = distance / 200
    camera.far = distance * 200
    camera.updateProjectionMatrix()
    controls.minDistance = radius * 0.05
    controls.maxDistance = distance * 5
    home = { target: center.clone(), position: center.clone().addScaledVector(direction, homeDistance), radius, size, center }
    if (axial) {
      // 主光从相机的左上前方打过来。固定在世界坐标的话，转轴水平后光会从画面下方来
      const { right, up, toward } = viewBasis('iso', true)
      const offset = new Vector3()
      for (const [vector, weight] of [[toward, 1.8], [up, 1.8], [right, -1.0]]) offset.addScaledVector(new Vector3(...vector), weight * radius)
      key.position.copy(center).add(offset)
    } else {
      key.position.copy(center).add(new Vector3(radius * 1.4, -radius * 1.8, radius * 2.4))
    }
    key.target.position.copy(center)
  }

  const edgesFor = (geometry) => new LineSegments(
    new EdgesGeometry(geometry, 40),
    new LineBasicMaterial({ color: 0x0f1b2e, transparent: true, opacity: 0.34 }),
  )

  /** 部件的明暗状态：选中发光加描边，悬停轻微发光，有选中时其余部件淡出 */
  const styleOf = (part) => {
    const isSelected = selected.has(part.index)
    const isHover = hover === part.index
    const dimmed = selected.size > 0 && !isSelected
    const fade = dimmed ? (isHover ? 0.5 : 0.13) : 1
    const material = part.mesh.material
    material.opacity = fade
    material.transparent = fade < 1
    material.depthWrite = fade >= 1
    if (isSelected) {
      material.emissive.copy(SELECT_COLOR)
      material.emissiveIntensity = 0.4
    } else if (isHover) {
      material.emissive.copy(HOVER_COLOR)
      material.emissiveIntensity = 0.28
    } else {
      material.emissive.setRGB(0, 0, 0)
      material.emissiveIntensity = 1
    }
    if (part.edges) {
      part.edges.visible = outline && !wireframe && !part.mesh.userData.hidden
      part.edges.material.opacity = dimmed ? 0.08 : isSelected ? 0.7 : 0.34
      part.edges.material.color.set(isSelected ? SELECT_COLOR : 0x0f1b2e)
    }
  }
  const restyle = () => {
    for (const part of parts) styleOf(part)
  }

  const finishLoad = (box, facets) => {
    scene.add(model)
    frameModel(box)
    introTime = 0
    introActive = !reducedMotion
    controls.enabled = !introActive
    controls.target.copy(home.target)
    camera.position.copy(home.position)
    if (introActive) introCamera(0)
    hooks.onReady({ facets, size: [home.size.x, home.size.y, home.size.z], parts: parts.map(({ name }) => ({ name })) })
    hooks.onState('ready')
    start()
  }

  /** 计算爆炸位置：沿整体中心指向部件中心的方向外移，离中心越远移得越远 */
  const computeExplosion = () => {
    const center = home.center
    const total = parts.length
    for (const part of parts) {
      const box = new Box3().setFromObject(part.mesh)
      const middle = box.getCenter(new Vector3())
      const away = middle.clone().sub(center)
      const length = away.length()
      // 部件正好在中心（比如贯通主轴）：沿轴向（Z）外移一点，不至于原地不动
      const direction = length < home.radius * 1e-3 ? new Vector3(0, 0, 1) : away.clone().divideScalar(length)
      part.origin = part.mesh.position.clone()
      part.exploded = part.origin.clone().add(direction.multiplyScalar(home.radius * EXPLODE_BASE + length * EXPLODE_SPREAD))
      part.box = box // 原位时的包围盒，爆炸后整体取景用
    }
    return total
  }

  /** 爆炸到目标程度时整体的包围盒：每个部件的原位包围盒平移到它的爆炸位置 */
  const explodedBox = (amount) => {
    const box = new Box3()
    const k = easeInOut(amount)
    for (const part of parts) {
      box.union(part.box.clone().translate(part.exploded.clone().sub(part.origin).multiplyScalar(k)))
    }
    return box
  }

  /** 爆炸程度变了：保持当前观察方向，按展开后的整体重新取景，否则外侧的部件会跑出画面 */
  const fitExplosion = () => {
    if (!home) return
    const box = explodedBox(explodeTarget)
    const center = box.getCenter(new Vector3())
    const radius = Math.max(box.getSize(new Vector3()).length() / 2, 1e-3)
    // 比整体取景多留一些边：展开后的模型又细又长，顶端容易被顶部的工具栏挡住
    const distance = (radius / Math.sin((camera.fov * Math.PI) / 360)) * 1.22
    const direction = camera.position.clone().sub(controls.target).normalize()
    controls.maxDistance = Math.max(controls.maxDistance, distance * 3)
    tween = {
      start: performance.now(),
      duration: reducedMotion ? 1 : 520,
      fromTarget: controls.target.clone(),
      toTarget: center,
      fromPosition: camera.position.clone(),
      toPosition: center.clone().addScaledVector(direction, distance),
    }
  }

  const handle = {
    /** data 是 Uint8Array。kind 是 'glb'（按部件）或 'stl'（整体） */
    load(data, kind = 'stl') {
      hooks.onState('loading')
      try {
        if (kind === 'glb') return handle.loadGlb(data)
        return handle.loadStl(data)
      } catch {
        hooks.onState('failed')
      }
    },

    loadStl(data) {
      const facets = stlFacets(data)
      if (facets < 0) return hooks.onState('invalid')
      const buffer = data.buffer.slice(data.byteOffset, data.byteOffset + data.byteLength)
      const geometry = new STLLoader().parse(buffer)
      if (disposed) return geometry.dispose()
      clearModel()
      const smooth = smoothGeometry(geometry)
      wholeMesh = new Mesh(smooth, bodyMaterial(DEFAULT_COLOR))
      model = new Group()
      model.add(wholeMesh)
      if (facets <= MAX_EDGE_FACETS) {
        wholeEdges = edgesFor(smooth)
        model.add(wholeEdges)
      }
      const box = new Box3().setFromObject(model)
      wholeEdges && (wholeEdges.visible = outline && !wireframe)
      wholeMesh.material.wireframe = wireframe
      return finishLoad(box, facets)
    },

    loadGlb(data) {
      const decoded = parseGlb(data)
      if (!decoded.ok) return hooks.onState('invalid')
      if (disposed) return undefined
      clearModel()
      model = new Group()
      let facets = 0
      decoded.parts.forEach((source, index) => {
        const geometry = new BufferGeometry()
        geometry.setAttribute('position', new BufferAttribute(source.positions, 3))
        geometry.setIndex(new BufferAttribute(source.indices, 1))
        const smooth = smoothGeometry(geometry.toNonIndexed())
        geometry.dispose()
        const mesh = new Mesh(smooth, bodyMaterial(source.color ?? DEFAULT_COLOR))
        mesh.userData.hidden = false
        const part = { index, name: source.name, mesh, edges: null, color: source.color ?? DEFAULT_COLOR }
        const count = source.indices.length / 3
        facets += count
        if (count <= MAX_EDGE_FACETS) {
          part.edges = edgesFor(smooth)
          mesh.add(part.edges)
        }
        mesh.material.wireframe = wireframe
        model.add(mesh)
        parts.push(part)
        byMesh.set(mesh, index)
      })
      const box = new Box3().setFromObject(model)
      frameModel(box)
      computeExplosion()
      restyle()
      return finishLoad(box, facets)
    },

    /** 部件上色：colors 是 部件下标 -> 颜色。只对 GLB 有效 */
    setColors(colors) {
      for (const part of parts) {
        const color = colors[part.index]
        if (!color) continue
        part.color = color
        part.mesh.material.color.set(color)
      }
    },
    setSelection(ids) {
      selected = new Set(ids)
      restyle()
    },
    setHover(index) {
      hover = index
      restyle()
    },
    setHidden(ids) {
      hidden = new Set(ids)
      for (const part of parts) {
        part.mesh.visible = !hidden.has(part.index)
        part.mesh.userData.hidden = hidden.has(part.index)
      }
    },
    setExplode(amount) {
      const next = clamp01(amount)
      // 程度没变（比如模型刚加载时同步一次初始值）不要动相机，否则会盖掉默认视角和入场动画
      if (next === explodeTarget) return
      explodeTarget = next
      if (introActive) introTime = INTRO_SECONDS
      if (parts.length > 0) fitExplosion()
    },
    setWireframe(on) {
      wireframe = on
      if (wholeMesh) wholeMesh.material.wireframe = on
      for (const part of parts) part.mesh.material.wireframe = on
      if (wholeEdges) wholeEdges.visible = outline && !on
      restyle()
    },
    setOutline(on) {
      outline = on
      if (wholeEdges) wholeEdges.visible = on && !wireframe
      restyle()
    },
    setAutoRotate(on) {
      controls.autoRotate = on && !reducedMotion
    },
    /** 相机飞向一组部件：目标是它们合起来的包围盒中心，距离按包围盒大小取 */
    focusParts(ids) {
      const targets = parts.filter((part) => ids.includes(part.index))
      if (targets.length === 0 || !home) return
      const box = new Box3()
      for (const part of targets) box.union(new Box3().setFromObject(part.mesh))
      const target = box.getCenter(new Vector3())
      const radius = Math.max(box.getSize(new Vector3()).length() / 2, 1e-3)
      const distance = Math.max(radius / Math.sin((camera.fov * Math.PI) / 360) * 1.25, controls.minDistance * 1.5)
      const direction = camera.position.clone().sub(controls.target).normalize()
      tween = {
        start: performance.now(),
        duration: reducedMotion ? 1 : 520,
        fromTarget: controls.target.clone(),
        toTarget: target,
        fromPosition: camera.position.clone(),
        toPosition: target.clone().addScaledVector(direction, Math.min(distance, controls.maxDistance)),
      }
      if (introActive) introTime = INTRO_SECONDS
    },
    /** 切换到标准视角：'iso' | 'front' | 'side' | 'top' */
    setView(view) {
      if (!home) return
      const direction = new Vector3(...viewDirection(view, axial))
      // 按这个视角看到的投影轮廓取景：俯视只需要装下圆，不必按整根轴的长度留空
      const { x, y, z } = home.size
      let distance
      if (axial) {
        distance = fitDistance([x, y, z], viewBasis(view, true), camera.fov, camera.aspect)
      } else {
        const span = { iso: Math.hypot(x, y, z), front: Math.hypot(x, z), side: Math.hypot(y, z), top: Math.hypot(x, y) }[view] ?? Math.hypot(x, y, z)
        distance = Math.max(span / 2 / Math.sin((camera.fov * Math.PI) / 360), home.radius * 0.3) * 1.08
      }
      tween = {
        start: performance.now(),
        duration: reducedMotion ? 1 : 520,
        fromTarget: controls.target.clone(),
        toTarget: home.target.clone(),
        fromPosition: camera.position.clone(),
        toPosition: home.target.clone().addScaledVector(direction, distance),
      }
      if (introActive) introTime = INTRO_SECONDS
    },
    reset() {
      handle.setView('iso')
    },
    dispose() {
      disposed = true
      cancelAnimationFrame(frame)
      resizeObserver.disconnect()
      visibilityObserver.disconnect()
      controls.dispose()
      dom.removeEventListener('pointerdown', onPointerDown)
      dom.removeEventListener('pointerup', onPointerUp)
      dom.removeEventListener('pointermove', onPointerMove)
      dom.removeEventListener('pointerleave', onPointerLeave)
      dom.removeEventListener('dblclick', onDoubleClick)
      clearModel()
      environment.dispose()
      pmrem.dispose()
      renderer.dispose()
      dom.remove()
    },
  }

  // ───────────── 点选和悬停 ─────────────

  const pick = (event) => {
    if (parts.length === 0) return undefined
    const rect = dom.getBoundingClientRect()
    pointer.set(((event.clientX - rect.left) / rect.width) * 2 - 1, -((event.clientY - rect.top) / rect.height) * 2 + 1)
    raycaster.setFromCamera(pointer, camera)
    const targets = parts.filter((part) => part.mesh.visible).map((part) => part.mesh)
    // 线段不参与拾取；淡出的部件仍可点（点到的是最近的那个），所以不按透明度过滤
    const hit = raycaster.intersectObjects(targets, false)[0]
    return hit ? byMesh.get(hit.object) : undefined
  }

  let down = null
  let hoverQueued = false
  const onPointerDown = (event) => {
    down = { x: event.clientX, y: event.clientY, button: event.button }
    if (introActive) introTime = INTRO_SECONDS
  }
  const onPointerUp = (event) => {
    if (!down || down.button !== 0 || parts.length === 0) return
    const moved = Math.hypot(event.clientX - down.x, event.clientY - down.y)
    down = null
    // 拖动旋转不算点击
    if (moved > 4) return
    const index = pick(event)
    hooks.onSelect(index === undefined ? null : index, { additive: event.shiftKey || event.metaKey || event.ctrlKey })
  }
  const onPointerMove = (event) => {
    if (event.buttons !== 0 || parts.length === 0 || hoverQueued) return
    hoverQueued = true
    requestAnimationFrame(() => {
      hoverQueued = false
      if (disposed) return
      const index = pick(event) ?? null
      dom.style.cursor = index === null ? '' : 'pointer'
      if (index === hover) return
      hover = index
      restyle()
      hooks.onHover(index)
    })
  }
  const onPointerLeave = () => {
    if (hover === null) return
    hover = null
    dom.style.cursor = ''
    restyle()
    hooks.onHover(null)
  }
  const onDoubleClick = (event) => {
    if (parts.length === 0) return handle.reset()
    const index = pick(event)
    if (index === undefined) handle.reset()
    else handle.focusParts([index])
  }
  dom.addEventListener('pointerdown', onPointerDown)
  dom.addEventListener('pointerup', onPointerUp)
  dom.addEventListener('pointermove', onPointerMove)
  dom.addEventListener('pointerleave', onPointerLeave)
  dom.addEventListener('dblclick', onDoubleClick)

  return handle
}
