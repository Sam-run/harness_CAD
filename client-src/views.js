// 标准视角的相机约定。纯逻辑，不依赖 three.js，可以直接在 Node 里测试（tests/js/views.test.js）。
//
// 沿 Z 轴细长的同轴模型（发动机、机匣）在参考图里转轴是水平的、进气端在左。这类模型按下面的约定观察：
// - 转轴水平：Z 小端（进气端）在左，Z 大端（尾锥）在右。
// - 相机在 -Y 一侧。开窗的管体窗口朝 -Y，所以窗口正对观察者，内部结构看得见。
// - 屏幕朝上的方向取 -X。相机在 -Y 侧、Z 向右时，朝上只能是 -X：取 +X 会让进气端跑到右边。
// - front、side、top 的相机位置和扁平模型相同，只是画面转了个角度；iso 抬高并转向进气端一侧。
// 扁平的模型（风扇转子）仍然是 Z 轴向上。
//
// 静态预览（runtime/freecad/geometry/views.py）用同一套约定，tests/js/views.test.js 会逐项核对两边一致。

/** Z 向长度不小于 max(X 向, Y 向) 的这么多倍，才算同轴细长模型 */
export const AXIAL_RATIO = 1.5
/** 等轴测：从屏幕朝上方向抬高的角度，和从 -Y 正视方向朝进气端转开的角度（度） */
export const AXIAL_ISO_ELEVATION = 16
export const AXIAL_ISO_AZIMUTH = 24
export const AXIAL_UP = [-1, 0, 0]
/** 侧视的相机在 +X 侧，和屏幕朝上方向反向平行，朝向会退化。沿 -Y 偏一点，Z 仍向右 */
export const AXIAL_SIDE_NUDGE = 0.001

const UPRIGHT_UP = [0, 0, 1]
// 扁平模型的视角方向（目标指向相机）。top 沿 -Y 偏一点：正俯视时 up 与视线平行，lookAt 会退化
const UPRIGHT_TOWARD = {
  iso: [1.0, -1.15, 0.62],
  front: [0, -1, 0],
  side: [1, 0, 0],
  top: [0, -0.001, 1],
}

const unit = (v) => {
  const length = Math.hypot(...v)
  return v.map((c) => c / length)
}
const cross = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]

/** size 是包围盒的 [X 向, Y 向, Z 向] 尺寸 */
export const isAxial = (size) => {
  const [x, y, z] = size
  return z > 0 && z >= AXIAL_RATIO * Math.max(x, y)
}

/** 相机的朝上方向，也是 OrbitControls 的旋转轴 */
export const cameraUp = (axial) => (axial ? AXIAL_UP : UPRIGHT_UP)

/** 从目标指向相机的单位向量 */
export function viewDirection(view, axial) {
  if (!axial) return unit(UPRIGHT_TOWARD[view] ?? UPRIGHT_TOWARD.iso)
  const e = (AXIAL_ISO_ELEVATION * Math.PI) / 180
  const a = (AXIAL_ISO_AZIMUTH * Math.PI) / 180
  const towards = {
    iso: [-Math.sin(e), -Math.cos(e) * Math.cos(a), -Math.cos(e) * Math.sin(a)],
    front: [0, -1, 0],
    side: [1, -AXIAL_SIDE_NUDGE, 0],
    top: [0, 0, 1],
  }
  return unit(towards[view] ?? towards.iso)
}

/** 相机的 { right, up, toward }，都是单位向量。和 Python 侧的 axial_basis 同一个算法 */
export function viewBasis(view, axial) {
  const toward = viewDirection(view, axial)
  const forward = toward.map((c) => -c)
  const right = unit(cross(forward, cameraUp(axial)))
  const up = cross(right, forward)
  return { right, up, toward }
}

/**
 * 让包围盒（中心在目标点，尺寸 size）完整落在画面里所需的相机距离。
 * 透视下近处的角比远处的角投影得大，所以逐个角算：角在相机坐标里的深度 t（朝相机为正）、横向偏移 r，
 * 要求 |r| / (距离 - t) 不超过水平半视角的正切，纵向同理。fov 是垂直视角（度），aspect 是宽高比。
 */
export function fitDistance(size, basis, fov, aspect, margin = 1.1) {
  const tanV = Math.tan((fov * Math.PI) / 360)
  const tanH = tanV * Math.max(aspect, 1e-3)
  const dot = (p, b) => p[0] * b[0] + p[1] * b[1] + p[2] * b[2]
  let need = 0
  for (const sx of [-1, 1]) for (const sy of [-1, 1]) for (const sz of [-1, 1]) {
    const corner = [(sx * size[0]) / 2, (sy * size[1]) / 2, (sz * size[2]) / 2]
    const depth = dot(corner, basis.toward)
    need = Math.max(need, depth + Math.abs(dot(corner, basis.right)) / tanH, depth + Math.abs(dot(corner, basis.up)) / tanV)
  }
  return need * margin
}
