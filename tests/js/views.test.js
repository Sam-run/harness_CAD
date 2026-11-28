// 标准视角的相机约定（client-src/views.js）：同轴细长模型转轴水平、进气端在左、窗口朝向观察者。
// 静态预览（runtime/freecad/geometry/views.py）用同一套约定，这里逐项核对两边一致。
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { PerspectiveCamera, Vector3 } from 'three'
import {
  AXIAL_ISO_AZIMUTH, AXIAL_ISO_ELEVATION, AXIAL_RATIO, AXIAL_SIDE_NUDGE, cameraUp, fitDistance, isAxial, viewBasis, viewDirection,
} from '../../client-src/views.js'

const VIEWS = ['iso', 'front', 'side', 'top']
const near = (a, b, eps = 1e-9) => a.length === b.length && a.every((v, i) => Math.abs(v - b[i]) <= eps)

test('isAxial：R4 和喷气发动机的包围盒是同轴细长，风扇转子和短粗的不是', () => {
  assert.equal(isAxial([700, 660, 1500]), true) // R4，Z/径 = 2.14
  assert.equal(isAxial([700, 700, 2225]), true)
  assert.equal(isAxial([1800, 1800, 120]), false) // 风扇转子
  assert.equal(isAxial([500, 500, 600]), false)
  assert.equal(isAxial([700, 700, 700 * AXIAL_RATIO]), true) // 刚好在阈值上算细长
  assert.equal(isAxial([700, 700, 700 * AXIAL_RATIO - 1]), false)
  assert.equal(isAxial([0, 0, 0]), false)
})

test('同轴模型的默认视角：进气端（Z 小）在屏幕左、窗口（-Y）朝向观察者、转轴大体水平', () => {
  for (const view of VIEWS) {
    const { right, up, toward } = viewBasis(view, true)
    // top 沿转轴看（Z 是景深），不涉及进气端在左；side 的相机在 +X 侧，也不要求在 -Y 侧
    if (view !== 'top') assert.ok(right[2] > 0.4, `${view}：Z 轴要朝屏幕右，实际 right=${right}`) // Z 越大越靠右 = 进气端在左
    if (view === 'iso' || view === 'front') assert.ok(toward[1] < 0, `${view}：相机要在 -Y 一侧，窗口才正对观察者`)
    assert.ok(Math.abs(right[0]) < 1e-9, `${view}：X 不会出现在屏幕横向`)
    // 三个向量两两垂直、都是单位向量
    for (const v of [right, up, toward]) assert.ok(Math.abs(Math.hypot(...v) - 1) < 1e-9)
    assert.ok(Math.abs(right[0] * up[0] + right[1] * up[1] + right[2] * up[2]) < 1e-9)
    assert.ok(Math.abs(up[0] * toward[0] + up[1] * toward[1] + up[2] * toward[2]) < 1e-9)
  }
  // iso 里 Z 轴在屏幕上几乎水平：转轴的屏幕纵向分量远小于横向分量
  const iso = viewBasis('iso', true)
  assert.ok(Math.abs(iso.up[2]) < 0.2 * iso.right[2])
  // 正视图里转轴正好水平、-X 在上
  assert.deepEqual(viewBasis('front', true).right, [0, 0, 1])
  assert.deepEqual(viewBasis('front', true).up, [-1, 0, 0])
})

test('同轴模型：front、side、top 的相机位置和扁平模型相同，只有 iso 不同', () => {
  for (const view of ['front', 'top']) assert.ok(near(viewDirection(view, true), viewDirection(view, false), 2e-3), view)
  assert.ok(near(viewDirection('side', true), viewDirection('side', false), 2e-3))
  assert.ok(!near(viewDirection('iso', true), viewDirection('iso', false), 0.1))
})

test('扁平模型保持原来的 Z 向上和斜上方默认视角', () => {
  assert.deepEqual(cameraUp(false), [0, 0, 1])
  assert.ok(near(viewDirection('iso', false), (() => { const v = [1.0, -1.15, 0.62]; const n = Math.hypot(...v); return v.map((c) => c / n) })(), 1e-12))
  assert.ok(viewDirection('top', false)[2] > 0.999)
})

test('每个视角的相机朝向都不退化：视线与 up 的夹角不小于刻意留的偏移（侧视、俯视各偏 0.001）', () => {
  for (const axial of [true, false]) {
    for (const view of VIEWS) {
      const t = viewDirection(view, axial)
      const up = cameraUp(axial)
      const cos = t[0] * up[0] + t[1] * up[1] + t[2] * up[2]
      const sin = Math.sqrt(1 - cos * cos)
      assert.ok(sin > AXIAL_SIDE_NUDGE / 2, `${view} axial=${axial}：视线几乎与 up 平行，sin=${sin}`)
    }
  }
})

test('fitDistance：按 three 的真实相机投影，包围盒八个角都在画面内，而且贴得比较紧', () => {
  const size = [700, 660, 1500]
  for (const aspect of [0.8, 1, 1.4, 2]) {
    for (const view of VIEWS) {
      const basis = viewBasis(view, true)
      const distance = fitDistance(size, basis, 36, aspect)
      const camera = new PerspectiveCamera(36, aspect, 1, 1e6)
      camera.up.set(...cameraUp(true))
      camera.position.set(...basis.toward.map((c) => c * distance))
      camera.lookAt(0, 0, 0)
      camera.updateMatrixWorld()
      camera.updateProjectionMatrix()
      let worst = 0
      for (const sx of [-1, 1]) for (const sy of [-1, 1]) for (const sz of [-1, 1]) {
        const p = new Vector3((sx * size[0]) / 2, (sy * size[1]) / 2, (sz * size[2]) / 2).project(camera)
        worst = Math.max(worst, Math.abs(p.x), Math.abs(p.y))
      }
      assert.ok(worst <= 1, `${view} aspect=${aspect}：有角落出画面 ${worst.toFixed(3)}`)
      assert.ok(worst >= 0.8, `${view} aspect=${aspect}：留白太多 ${worst.toFixed(3)}`)
    }
  }
})

test('和 Python 侧一致：常量和四个视角的 right、up、toward', (t) => {
  const code = `
import json, sys
sys.path.insert(0, 'runtime/freecad/geometry')
import views
print(json.dumps({
  'constants': [views.AXIAL_RATIO, views.AXIAL_ISO_ELEVATION, views.AXIAL_ISO_AZIMUTH, views.AXIAL_SIDE_NUDGE, list(views.AXIAL_UP)],
  'bases': {v: dict(zip(('right', 'up', 'toward'), views.axial_basis(v))) for v in ('iso', 'front', 'side', 'top')},
  'axial': [views.is_axial(s) for s in ([700, 660, 1500], [1800, 1800, 120], [700, 700, 1049], [700, 700, 1050])],
}))`
  const run = spawnSync('python3', ['-c', code], { cwd: new URL('../..', import.meta.url).pathname, encoding: 'utf8' })
  if (run.error || run.status !== 0) return t.skip(`没有可用的 python3：${run.error?.message ?? run.stderr}`)
  const py = JSON.parse(run.stdout)
  assert.deepEqual(py.constants, [AXIAL_RATIO, AXIAL_ISO_ELEVATION, AXIAL_ISO_AZIMUTH, AXIAL_SIDE_NUDGE, cameraUp(true)])
  for (const view of VIEWS) {
    const js = viewBasis(view, true)
    for (const key of ['right', 'up', 'toward']) assert.ok(near(js[key], py.bases[view][key], 1e-9), `${view}.${key}：JS ${js[key]} / Python ${py.bases[view][key]}`)
  }
  assert.deepEqual(py.axial, [true, false, false, true])
})
