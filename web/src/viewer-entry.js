// 网页版 3D 查看器的入口。打包成 web/static/viewer.js（IIFE），挂到 window.AiCadViewer。
// 查看器本体复用 client-src/viewer.js，与 DSH 右侧结果页用的是同一份代码。
// 这里不依赖 DSH 的模块加载器（window.__ModuleLoader__）。
import { createViewer, disposeObject } from '../../client-src/viewer.js'
import { parseGlb, stlFacets, groupParts, colorsByIndex, formatBbox, formatVolume, formatInt, formatBytes } from '../../client-src/model.js'
import { cameraUp, fitDistance, isAxial, viewBasis, viewDirection } from '../../client-src/views.js'

globalThis.AiCadViewer = {
  createViewer,
  disposeObject,
  parseGlb,
  stlFacets,
  groupParts,
  colorsByIndex,
  formatBbox,
  formatVolume,
  formatInt,
  formatBytes,
  cameraUp,
  fitDistance,
  isAxial,
  viewBasis,
  viewDirection,
}
