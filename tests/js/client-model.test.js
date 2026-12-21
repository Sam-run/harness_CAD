// 浏览器端的纯逻辑（client-src/model.js）和它与 Node 侧的约定：
// Node 写出的清单（lib/codegen/manifest.js）、cad_job_status 的文本，必须能被浏览器端解析。两边各改各的，这里会先报出来。
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, readFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { spawnSync } from 'node:child_process'
import { existsSync } from 'node:fs'
import {
  badgeOf, documentNameOf, elapsedSince, exportOf, formatBbox, formatBytes, formatElapsed, formatInt, formatMm, formatVolume, isResultFile, manifestText, meshOpen,
  parseManifest, parseSessionFileAddress, parseStatusText, phaseOf, pollInterval, sessionFileAddress, sortViews, stlFacets,
  colorsByIndex, groupColor, groupParts, parseGlb, partTitle, selectionTitle, PALETTE, SUPPORTED_SCHEMA,
} from '../../client-src/model.js'
import { makeT, DICTS } from '../../client-src/locale.js'
import { buildManifest, RESULT_VERSION } from '../../lib/codegen/manifest.js'
import { computeChanges } from '../../lib/codegen/changes.js'

// 一份有两个版本、一次失败运行的任务记录（字段与 lib/codegen/store.js 一致）
function sampleJob(extra = {}) {
  const part = (lo, hi, volume, solids = 1) => ({ min: lo, max: hi, size: hi.map((h, i) => h - lo[i]), volume_mm3: volume, solids })
  const v1 = { version: 1, turn: 1, at: '2026-01-01T00:00:00.000Z', document: 'job-0123456789ab-t1-1', parts: { Body: part([0, 0, 0], [20, 10, 10], 2000) }, changes: { first: true },
    files: { FCStd: { name: 'model.FCStd', bytes: 10 }, STEP: { name: 'model.step', bytes: 9 }, STL: { name: 'model.stl', bytes: 800 }, GLB: { name: 'model.glb', bytes: 700 } },
    exports: { FCStd: { ok: true, bytes: 10, objects: 1 }, STEP: { ok: true, bytes: 9, solids: 1 }, STL: { ok: true, bytes: 800, facets: 12, closed: true }, GLB: { ok: true, bytes: 700, parts: 1 } },
    views: ['iso', 'front'], overall: { size: [20, 10, 10] }, connectivity: { groups: [['Body']], isolated: [] }, notices: [] }
  const parts2 = { Body: part([0, 0, 0], [30, 10, 10], 3000), Lid: part([0, 0, 10], [30, 10, 12], 660) }
  const v2 = { ...v1, version: 2, turn: 2, document: 'job-0123456789ab-t2-1', parts: parts2, changes: computeChanges(v1.parts, parts2),
    files: { ...v1.files, GLB: { name: 'model.glb', bytes: 900 } }, overall: { size: [30, 10, 12] } }
  return {
    job_id: 'job-0123456789ab', state: 'DONE', updated_at: new Date().toISOString(), request: '做盒子', error: null, progress: null,
    turns: [
      { n: 1, request: '做盒子', process: [{ kind: 'run', n: 1, state: 'ok', elapsed_s: 3 }] },
      { n: 2, request: '再长一点，加盖子', process: [{ kind: 'run', n: 1, state: 'fail', error: 'NameError: x', elapsed_s: 1 }, { kind: 'run', n: 2, state: 'ok', elapsed_s: 4 }] },
    ],
    versions: [v1, v2], ...extra,
  }
}
const manifestOf = (job, fcDir = '/fc') => parseManifest(JSON.stringify(buildManifest(job, fcDir)))

// ---------------------------------------------------------------- 与 Node 侧的约定

test('约定：Node 写出的清单，浏览器端能解析，字段对得上', () => {
  assert.equal(SUPPORTED_SCHEMA, RESULT_VERSION, '两边的清单版本号必须一致')
  const r = manifestOf(sampleJob())
  assert.equal(r.ok, true)
  const d = r.data
  assert.deepEqual([d.jobId, d.state, d.request, d.error, d.progress, d.version], ['job-0123456789ab', 'DONE', '再长一点，加盖子', null, null, 2])
  assert.equal(d.document, 'job-0123456789ab-t2-1')
  assert.deepEqual(d.parts.map((p) => [p.name, p.size, p.volumeMm3, p.solids]), [['Body', [30, 10, 10], 3000, 1], ['Lid', [30, 10, 2], 660, 1]])
  assert.equal(d.check.parts, 2)
  assert.deepEqual(d.check.isolated, [])
  assert.equal(d.changes.count, 2, 'Body 变长、新增 Lid')
  assert.match(d.changes.text, /Lid/)
  assert.deepEqual(d.exports.files.map((f) => f.format).sort(), ['FCStd', 'GLB', 'STEP', 'STL'])
  assert.equal(d.exports.rev, 'job-0123456789ab-t2-1')
  assert.ok(d.exports.files.every((f) => f.path.startsWith('/fc/models/job-0123456789ab-t2-1/')))
  assert.deepEqual(exportOf(d, 'GLB').parts.map((p) => [p.name, p.solids]), [['Body', 1], ['Lid', 1]])
  assert.equal(exportOf(d, 'STL').closed, true)
  assert.equal(exportOf(d, 'STL').facets, 12)
  assert.deepEqual(d.previews.files.map((f) => f.view), ['iso', 'front'])
  assert.deepEqual(d.versions.map((v) => [v.version, v.turn, v.parts]), [[1, 1, 1], [2, 2, 2]])
  assert.equal(d.versions[0].change, '')
  assert.match(d.versions[1].change, /Lid/)
  assert.deepEqual(d.process.map((p) => [p.n, p.state, p.error]), [[1, 'fail', 'NameError: x'], [2, 'ok', '']])
  assert.equal(phaseOf(d), 'ready')
  assert.deepEqual(badgeOf(d), { key: 'completed', tone: 'ok' })
  assert.equal(meshOpen(d), false)
})

test('约定：建模中、失败、没有版本的清单各自的阶段和徽标', () => {
  const running = manifestOf(sampleJob({ state: 'RUNNING', versions: [], turns: [{ n: 1, request: '做盒子', process: [{ kind: 'run', n: 1, state: 'running' }] }], progress: { stage: 'running', run: 1, since: '2026-01-01T00:00:00.000Z' } })).data
  assert.equal(running.version, null)
  assert.deepEqual(running.progress, { run: 1, since: '2026-01-01T00:00:00.000Z' })
  assert.equal(phaseOf(running), 'building')
  assert.deepEqual(badgeOf(running), { key: 'running', tone: 'active' })

  const failed = manifestOf(sampleJob({ state: 'FAILED', versions: [], error: '模型反复写出错误的代码' })).data
  assert.equal(failed.error, '模型反复写出错误的代码')
  assert.equal(phaseOf(failed), 'failed')
  assert.deepEqual(badgeOf(failed), { key: 'failed', tone: 'bad' })

  // 以前成功过、这一轮失败：仍显示上一个可用版本
  const kept = manifestOf(sampleJob({ state: 'FAILED', error: '这一轮失败了' })).data
  assert.equal(kept.version, 2)
  assert.equal(phaseOf(kept), 'ready')
  assert.deepEqual(badgeOf(kept), { key: 'failed', tone: 'bad' })

  // 正常结束但没有生成模型（只回答了问题）
  const none = manifestOf(sampleJob({ versions: [], turns: [{ n: 1, request: '这是什么', process: [] }] })).data
  assert.equal(phaseOf(none), 'empty')
  assert.deepEqual(badgeOf(none), { key: 'noModel', tone: 'warn' })
})

test('约定：STL 不闭合时给出提示条件；没有导出时不下结论', () => {
  const job = sampleJob()
  job.versions[1].exports.STL.closed = false
  assert.equal(meshOpen(manifestOf(job).data), true)
  job.versions[1].files = {}
  assert.equal(meshOpen(manifestOf(job).data), false)
})

test('约定：cad_job_status 文本的第一行和清单行能被解析出任务、状态、版本和清单路径', () => {
  const text = [
    '任务 job-0123456789ab：DONE，当前版本 v2，3 个零件',
    '请求：再长一点',
    '结果页清单：/Users/me/data/results/job-0123456789ab/job-0123456789ab.cad.json',
  ].join('\n')
  const parsed = parseStatusText(text)
  assert.deepEqual(parsed, { ok: true, jobId: 'job-0123456789ab', state: 'DONE', version: 2, resultFile: '/Users/me/data/results/job-0123456789ab/job-0123456789ab.cad.json' })
  assert.equal(isResultFile(parsed.resultFile), true)
  const none = parseStatusText('任务 job-0123456789ab：RUNNING，还没有可用版本\n结果页清单：/x/a.cad.json')
  assert.deepEqual([none.ok, none.state, none.version], [true, 'RUNNING', null])
  assert.equal(parseStatusText('任务 job-0123456789ab：FAILED，还没有可用版本').resultFile, '')
})

test('约定：查询失败的文本不会被误判成状态', () => {
  assert.equal(parseStatusText('查询失败：没有找到任务 job-000000000000').ok, false)
  assert.equal(parseStatusText('任务 job-xyz：DONE，当前版本 v1').ok, false)
  assert.equal(parseStatusText('任务 job-0123456789ab：PAUSED，当前版本 v1').ok, false)
  assert.equal(parseStatusText('').ok, false)
})

// ---------------------------------------------------------------- 清单解析

test('parseManifest：GLB 文件的部件清单被解析，缺字段的部件被丢弃', () => {
  const r = parseManifest(JSON.stringify({
    schema: 2,
    exports: { files: [{ format: 'GLB', path: '/m/a.glb', parts: [{ name: 'Hub', solids: 1, facets: 10 }, { name: 'Arr', solids: 24 }, { solids: 3 }, 'x', null] }, { format: 'STL', path: '/m/a.stl' }] },
  }))
  assert.deepEqual(exportOf(r.data, 'GLB').parts, [
    { name: 'Hub', solids: 1, facets: 10, component: '', label: '' },
    { name: 'Arr', solids: 24, facets: undefined, component: '', label: '' },
  ])
  assert.deepEqual(exportOf(r.data, 'STL').parts, [])
})

test('parseManifest：坏 JSON、不是对象、版本不对分别给出原因（旧版本的清单也算版本不对）', () => {
  assert.deepEqual(parseManifest('{ 坏的'), { ok: false, reason: 'parse' })
  assert.deepEqual(parseManifest('[1,2]'), { ok: false, reason: 'parse' })
  assert.deepEqual(parseManifest('null'), { ok: false, reason: 'parse' })
  assert.deepEqual(parseManifest('{"schema":1}'), { ok: false, reason: 'version' })
  assert.deepEqual(parseManifest('{"schema":99}'), { ok: false, reason: 'version' })
  assert.deepEqual(parseManifest('{}'), { ok: false, reason: 'version' })
})

test('parseManifest：字段缺失或类型不对时逐项兜底，不抛错', () => {
  const r = parseManifest(JSON.stringify({
    schema: 2,
    document: 7,
    version: 'x',
    progress: { run: 'a', since: 5 },
    parts: [null, 'x', { name: '' }, { name: 'A', size: [1, 2], volume_mm3: 'big', solids: 'many' }, { name: 'B', size: [1, 2, 3], volume_mm3: 9, solids: 4 }],
    check: { parts: 'x', bbox_mm: { x: 1 }, isolated: [1, 'Lid'], notices: 'n', preview_error: 3 },
    changes: { text: 5, count: 'x' },
    exports: { files: [{ path: 5 }, { format: 'STL', path: '/a/b.stl', bytes: 'big', closed: 'yes' }, null] },
    previews: { files: 'nope' },
    versions: [null, { version: 'x' }, { version: 3 }],
    process: [null, { n: 'a', state: 'weird', not_counted: 1 }, { n: 4, state: 'ok', elapsed_s: 2, error: 9 }],
  }))
  assert.equal(r.ok, true)
  const d = r.data
  assert.equal(d.document, '')
  assert.equal(d.version, null)
  assert.deepEqual(d.progress, { run: 0, since: null })
  assert.deepEqual(d.parts, [{ name: 'A', size: undefined, volumeMm3: undefined, solids: 1 }, { name: 'B', size: [1, 2, 3], volumeMm3: 9, solids: 4 }])
  assert.deepEqual([d.check.parts, d.check.bbox, d.check.isolated, d.check.notices, d.check.previewError], [0, undefined, ['Lid'], [], ''])
  assert.deepEqual(d.changes, { text: '', count: 0 })
  assert.deepEqual(d.exports.files.map((f) => [f.path, f.bytes, f.closed]), [['/a/b.stl', undefined, undefined]])
  assert.deepEqual(d.previews.files, [])
  assert.deepEqual(d.versions, [{ version: 3, turn: 0, at: '', parts: 0, change: '' }])
  assert.deepEqual(d.process.map((p) => [p.n, p.state, p.notCounted, p.elapsed, p.error]), [[0, 'running', false, undefined, ''], [4, 'ok', false, 2, '']])
})

test('manifestText：text-pages 没读完（eof 为 false）时不解析，避免拿到半截 JSON', () => {
  assert.equal(manifestText({ kind: 'text', text: '{"sche', eof: false }), '')
  assert.equal(manifestText({ kind: 'text', text: '{"a":1}', eof: true }), '{"a":1}')
  assert.equal(manifestText({ kind: 'bytes', data: new TextEncoder().encode('{"a":2}') }), '{"a":2}')
  assert.equal(manifestText(undefined), '')
})

test('phaseOf：只有 GLB（没有 STL）、只有预览图都能显示模型', () => {
  const base = { state: 'DONE', exports: { files: [] }, previews: { files: [] } }
  assert.equal(phaseOf({ ...base, exports: { files: [{ format: 'GLB' }] } }), 'ready')
  assert.equal(phaseOf({ ...base, previews: { files: [{ view: 'iso' }] } }), 'ready')
  assert.equal(phaseOf({ ...base, exports: { files: [{ format: 'STEP' }] } }), 'empty', '只有 STEP 浏览器里没法看')
})

test('已用时：从开始时间算到现在；解析不了或在未来按 0；一分钟内写秒，之后写分秒', () => {
  const now = Date.parse('2026-01-01T00:02:05.000Z')
  assert.equal(elapsedSince('2026-01-01T00:00:00.000Z', now), 125)
  assert.equal(elapsedSince('乱写', now), 0)
  assert.equal(elapsedSince(null, now), 0)
  assert.equal(elapsedSince('2026-01-02T00:00:00.000Z', now), 0)
  assert.equal(formatElapsed(7), '7s')
  assert.equal(formatElapsed(125), '2m 05s')
  assert.equal(formatElapsed(-1), '')
})

// ---------------------------------------------------------------- 格式和小工具

test('格式：字节、毫米、体积、包围盒、千分位', () => {
  assert.equal(formatBytes(512), '512 B')
  assert.equal(formatBytes(117011), '114 KB')
  assert.equal(formatBytes(1253184), '1.2 MB')
  assert.equal(formatBytes(12035654), '11.5 MB')
  assert.equal(formatBytes(-1), '')
  assert.equal(formatBytes(undefined), '')
  assert.equal(formatMm(700), '700 mm')
  assert.equal(formatMm(12.34), '12.3 mm')
  assert.equal(formatMm(2225), '2.23 m')
  assert.equal(formatVolume(183686495), '183.7 L')
  assert.equal(formatVolume(2.4e9), '2.4 m³')
  assert.equal(formatVolume(900), '900 mm³')
  assert.equal(formatBbox({ x: 700, y: 700, z: 2225 }), '700 × 700 × 2225 mm')
  assert.equal(formatBbox({ x: 5.5, y: 20, z: 120 }), '5.5 × 20 × 120 mm')
  assert.equal(formatBbox({ x: 12000, y: 8000, z: 3000 }), '12 × 8 × 3 m')
  assert.equal(formatBbox(undefined), '')
  assert.equal(formatInt(25062), '25,062')
  assert.equal(formatInt(NaN), '')
})

test('pollInterval：建模中快，结束后慢；sortViews 按等轴测、正、侧、俯排序，未知视角排最后', () => {
  assert.ok(pollInterval('RUNNING') < pollInterval('DONE'))
  assert.equal(pollInterval('DONE'), pollInterval('FAILED'))
  assert.deepEqual(sortViews([{ view: 'top' }, { view: 'weird' }, { view: 'iso' }, { view: 'side' }, { view: 'front' }]).map((f) => f.view), ['iso', 'front', 'side', 'top', 'weird'])
})

test('stlFacets：只认大小和面片数一致的二进制 STL', () => {
  const stl = (n, extra = 0) => {
    const buf = new Uint8Array(84 + n * 50 + extra)
    new DataView(buf.buffer).setUint32(80, n, true)
    return buf
  }
  assert.equal(stlFacets(stl(3)), 3)
  assert.equal(stlFacets(stl(0)), 0)
  assert.equal(stlFacets(stl(3, 1)), -1, '多出的字节说明不是这个格式')
  assert.equal(stlFacets(stl(3).slice(0, 200)), -1, '被截断')
  assert.equal(stlFacets(new TextEncoder().encode('solid x\nfacet normal 0 0 1\n')), -1, 'ASCII STL')
  assert.equal(stlFacets(new Uint8Array(10)), -1)
  assert.equal(stlFacets(undefined), -1)
  // 视图是 subarray 时偏移要算对
  const whole = new Uint8Array(10 + 84 + 50)
  new DataView(whole.buffer).setUint32(10 + 80, 1, true)
  assert.equal(stlFacets(whole.subarray(10)), 1)
})

test('文件地址：与 DSH 的规则一致，含空格、井号、中文、工作目录内外的路径都能往返', () => {
  const cwd = '/Users/me/work'
  for (const path of ['/Users/me/work/data/a b.cad.json', '/other/#1/模型.cad.json', 'rel/x.cad.json', '/Users/me/work/x.cad.json']) {
    const address = sessionFileAddress('sess-1', cwd, path)
    assert.doesNotMatch(address, /[#?]/, '特殊字符必须被编码')
    const parsed = parseSessionFileAddress(address)
    assert.equal(parsed.sessionId, 'sess-1')
    const inside = path.startsWith(`${cwd}/`)
    assert.equal(parsed.path, inside ? path.slice(cwd.length + 1) : path)
  }
  assert.equal(parseSessionFileAddress('dsh-resource://file/absolute/a'), undefined)
  assert.equal(parseSessionFileAddress('dsh-resource://file/session/%E0%A4%A/x'), undefined, '坏的编码不抛错')
  assert.equal(parseSessionFileAddress('dsh-resource://file/session/s1'), undefined)
  assert.equal(parseSessionFileAddress(undefined), undefined)
})

test('documentNameOf / isResultFile：只认 .cad.json，不区分大小写', () => {
  assert.equal(documentNameOf('/a/b/Turbojet.cad.json'), 'Turbojet')
  assert.equal(documentNameOf('C:\\x\\Fan.CAD.JSON'), 'Fan')
  assert.equal(documentNameOf('/a/plain.json'), 'plain.json')
  assert.equal(isResultFile('/a/Fan.CAD.JSON'), true)
  assert.equal(isResultFile('/a/fan.json'), false)
  assert.equal(isResultFile(undefined), false)
})

// ---------------------------------------------------------------- 重新规划记录

// ---------------------------------------------------------------- 文案

test('文案：中英文键一致，占位符一致；每一轮运行状态、每种徽标都有译文', () => {
  assert.deepEqual(Object.keys(DICTS.zh).sort(), Object.keys(DICTS.en).sort())
  const holes = (s) => [...s.matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort().join(',')
  for (const key of Object.keys(DICTS.zh)) assert.equal(holes(DICTS.zh[key]), holes(DICTS.en[key]), `占位符不一致：${key}`)
  for (const state of ['running', 'ok', 'fail']) assert.ok(`run_${state}` in DICTS.zh, `缺少运行状态 ${state} 的译文`)
  for (const key of ['running', 'completed', 'failed', 'noModel']) assert.ok(`badge${key[0].toUpperCase()}${key.slice(1)}` in DICTS.zh, `缺少徽标 ${key} 的译文`)
  for (const view of ['Iso', 'Front', 'Side', 'Top']) assert.ok(`view${view}` in DICTS.zh, `缺少视角 ${view} 的译文`)
})

test('文案：界面代码里用到的每个键都在词典里（动态拼出来的键也算）', async () => {
  const source = await readFile(new URL('../../client-src/entry.js', import.meta.url), 'utf8')
  const keys = new Set([...source.matchAll(/\bt\('([A-Za-z0-9_]+)'/g)].map((m) => m[1]))
  for (const ignore of ['a', 'canvas', 'webgl', 'webgl2']) keys.delete(ignore) // 不是文案：标签名和 canvas 上下文名
  const missing = [...keys].filter((k) => !(k in DICTS.zh))
  assert.deepEqual(missing, [])
})

test('makeT：缺的键回退为键名，占位符缺值时留空，zh 开头走中文，其余走英文', () => {
  assert.equal(makeT('zh-CN')('title'), 'AI CAD 结果')
  assert.equal(makeT('fr')('title'), 'AI CAD result')
  assert.equal(makeT(undefined)('title'), 'AI CAD result')
  assert.equal(makeT('zh')('不存在的键'), '不存在的键')
  assert.equal(makeT('zh')('failedNote', {}), '任务失败：')
  assert.equal(makeT('zh')('buildingElapsed', { time: '1m 05s' }), '已用 1m 05s')
})

// ---------------------------------------------------------------- 部件分组、配色、选中说明

const SAMPLE = [
  { name: 'Spinner', component: 'Spinner', label: '进口整流锥' },
  { name: 'CompressorStage01', component: 'Comp', label: '压气机' },
  { name: 'CompressorStage02', component: 'Comp', label: '压气机' },
  { name: 'FanBladePattern', component: 'Blade', label: '风扇叶片', solids: 20, facets: 3920 },
  { name: 'Unmapped' },
]

test('groupParts：对应同一个场景组件的部件成组，对不上的各自成组，保持首次出现的顺序', () => {
  const groups = groupParts(SAMPLE)
  assert.deepEqual(groups.map((g) => [g.title, g.ids]), [['进口整流锥', [0]], ['压气机', [1, 2]], ['风扇叶片', [3]], ['Unmapped', [4]]])
  assert.deepEqual(groupParts([]), [])
  // 同名组件不会因为标签相同而被并到一起：成组只看场景组件 id
  const twin = groupParts([{ name: 'A', component: 'X', label: '同名' }, { name: 'B', component: 'Y', label: '同名' }])
  assert.equal(twin.length, 2)
})

test('partTitle：一组里只有一个部件用中文名，多个部件用各自的组件名区分', () => {
  const groups = groupParts(SAMPLE)
  assert.equal(partTitle(SAMPLE[0], groups[0]), '进口整流锥')
  assert.equal(partTitle(SAMPLE[1], groups[1]), 'CompressorStage01')
  assert.equal(partTitle(SAMPLE[4], groups[3]), 'Unmapped')
})

test('配色：同组同色，不同组不同色，颜色用完循环；每个颜色都是合法的十六进制', () => {
  const groups = groupParts(SAMPLE)
  const colors = colorsByIndex(groups)
  assert.equal(colors[1], colors[2])
  assert.notEqual(colors[0], colors[1])
  assert.equal(Object.keys(colors).length, SAMPLE.length)
  assert.equal(groupColor(0), groupColor(PALETTE.length))
  assert.equal(new Set(PALETTE).size, PALETTE.length)
  for (const c of PALETTE) assert.match(c, /^#[0-9a-f]{6}$/)
})

test('selectionTitle：没选中是 null；选一个给出名字和实体数；选整组给出组名和数量；越界下标不抛错', () => {
  const groups = groupParts(SAMPLE)
  assert.equal(selectionTitle(SAMPLE, groups, new Set()), null)
  assert.deepEqual(selectionTitle(SAMPLE, groups, new Set([3])), { title: '风扇叶片', detail: 'FanBladePattern', solids: 20, facets: 3920 })
  assert.deepEqual(selectionTitle(SAMPLE, groups, new Set([1, 2])), { title: '压气机', detail: '', count: 2 })
  assert.deepEqual(selectionTitle(SAMPLE, groups, new Set([0, 4])), { title: '', detail: '', count: 2 }, '跨组的多选没有组名')
  assert.equal(selectionTitle(SAMPLE, groups, new Set([99])), null)
})


// ---------------------------------------------------------------- parseGlb：和 Python 写出的文件对得上

const WRITER = new URL('../../runtime/freecad/geometry/glb.py', import.meta.url).pathname
const PYTHON = new URL('../../mcp/freecad-mcp/.venv/bin/python', import.meta.url).pathname

// 用 glb.py 真实写一个 GLB（两个部件：立方体、三角形），再用浏览器端的解析器读回
function writeSample(path) {
  const code = `
import sys
sys.path.insert(0, ${JSON.stringify(WRITER.replace(/\/glb\.py$/, ''))})
import glb
cube_v = [(dx * 10.0, dy * 10.0, dz * 10.0) for dx in (0, 1) for dy in (0, 1) for dz in (0, 1)]
cube_f = [(0,1,2),(1,3,2),(4,6,5),(5,6,7),(0,4,1),(1,4,5),(2,3,6),(3,7,6),(0,2,4),(2,6,4),(1,5,3),(3,5,7)]
glb.write_glb(${JSON.stringify(path)}, [
  {"name": "Cube", "vertices": cube_v, "faces": cube_f, "extras": {"solids": 1}},
  {"name": "Tri", "vertices": [(0, 0, 0), (5, 0, 0), (0, 5, 0)], "faces": [(0, 1, 2)]},
], root_name="demo")
`
  const run = spawnSync(PYTHON, ['-c', code], { encoding: 'utf8' })
  assert.equal(run.status, 0, run.stderr)
}

test('parseGlb：读回 Python 写出的 GLB，部件顺序、名字、顶点和索引都对', { skip: !existsSync(PYTHON) && '没有 MCP 的 venv' }, async () => {
  const dir = await mkdtemp(join(tmpdir(), 'aicad-glb-'))
  try {
    const path = join(dir, 'm.glb')
    writeSample(path)
    const bytes = new Uint8Array(await readFile(path))
    const r = parseGlb(bytes)
    assert.equal(r.ok, true)
    assert.deepEqual(r.parts.map((p) => p.name), ['Cube', 'Tri'])
    assert.deepEqual(r.parts.map((p) => p.indices.length / 3), [12, 1])
    assert.deepEqual([...r.parts[0].positions.slice(0, 9)], [0, 0, 0, 0, 0, 10, 0, 10, 0])
    assert.deepEqual([...r.parts[1].positions], [0, 0, 0, 5, 0, 0, 0, 5, 0], '坐标保持毫米和 Z 向上，不套用根节点的变换')
    assert.deepEqual(r.parts[0].extras, { solids: 1 })
    assert.ok(r.parts[0].indices instanceof Uint16Array)
    // 作为 Uint8Array 的子视图传入（偏移不为 0）也能读
    const padded = new Uint8Array(bytes.length + 7)
    padded.set(bytes, 7)
    assert.equal(parseGlb(padded.subarray(7)).ok, true)
  } finally {
    await rm(dir, { recursive: true, force: true })
  }
})

test('parseGlb：被截断、头部不对、长度声明不符、索引越界、空输入都返回 ok:false 而不是抛错', { skip: !existsSync(PYTHON) && '没有 MCP 的 venv' }, async () => {
  const dir = await mkdtemp(join(tmpdir(), 'aicad-glb-'))
  try {
    const path = join(dir, 'm.glb')
    writeSample(path)
    const good = new Uint8Array(await readFile(path))
    assert.equal(parseGlb(good).ok, true)
    assert.equal(parseGlb(good.slice(0, good.length - 8)).ok, false, '截断')
    assert.equal(parseGlb(good.slice(0, 15)).ok, false, '太短')
    const wrongMagic = good.slice()
    wrongMagic[0] = 0x58
    assert.equal(parseGlb(wrongMagic).ok, false)
    const wrongVersion = good.slice()
    wrongVersion[4] = 1
    assert.equal(parseGlb(wrongVersion).ok, false)
    const wrongLength = good.slice()
    new DataView(wrongLength.buffer).setUint32(8, good.length + 4, true)
    assert.equal(parseGlb(wrongLength).ok, false)
    // 把末尾的二进制数据（索引）全部改成 0xff：索引指向不存在的顶点
    const badIndex = good.slice()
    badIndex.fill(0xff, badIndex.length - 24)
    assert.equal(parseGlb(badIndex).ok, false)
    assert.equal(parseGlb(new Uint8Array(0)).ok, false)
    assert.equal(parseGlb(undefined).ok, false)
    assert.equal(parseGlb(null).ok, false)
  } finally {
    await rm(dir, { recursive: true, force: true })
  }
})
