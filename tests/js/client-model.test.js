// 浏览器端的纯逻辑（client-src/model.js）和它与 Node 侧的约定：
// Node 写出的清单、cad_job_status 的文本，必须能被浏览器端解析。两边各改各的，这里会先报出来。
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, readFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import {
  badgeOf, documentNameOf, exportOf, formatBbox, formatBytes, formatInt, formatMm, formatVolume, isResultFile, manifestText,
  parseManifest, parseSessionFileAddress, parseStatusText, phaseOf, pollInterval, sessionFileAddress, sortViews, stepTone, stlFacets,
  colorsByIndex, groupColor, groupParts, parseGlb, partTitle, selectionTitle, PALETTE, meshIssue,
} from '../../client-src/model.js'
import { makeT, DICTS } from '../../client-src/locale.js'
import { spawnSync } from 'node:child_process'
import { existsSync } from 'node:fs'
import { createJob, loadJob, updateJob } from '../../lib/jobs.js'
import { syncJob } from '../../lib/progress.js'
import { resultFile } from '../../lib/result.js'
import { makeJobStatus, statusText } from '../../lib/tools.js'
import { GOOD_PLAN, GOOD_SCENE, FAN_REQUEST } from './helpers/fake-kimi.js'
import { FakeFreecad } from './helpers/fake-freecad.js'

const DOC = 'FanRotor'
const PLAN = {
  ...GOOD_PLAN,
  steps: [
    { step_id: 's1', tool: 'cad_create_document', arguments: { document: DOC } },
    { step_id: 's2', tool: 'cad_create_primitive', arguments: { document: DOC, component_name: 'Hub', primitive_type: 'cylinder', parameters: { radius: 250, height: 120 } }, depends_on: ['s1'] },
    { step_id: 's3', tool: 'cad_validate', arguments: { document: DOC, expect_solids: 1, expect_bbox_diameter_mm: 500 }, depends_on: ['s2'] },
    { step_id: 's4', tool: 'cad_export', arguments: { document: DOC, formats: ['FCStd', 'STEP', 'STL'] }, depends_on: ['s3'] },
    { step_id: 's5', tool: 'cad_render_preview', arguments: { document: DOC }, depends_on: ['s4'] },
  ],
}

async function setup() {
  const dataDir = await mkdtemp(join(tmpdir(), 'aicad-data-'))
  const fc = await FakeFreecad.create()
  const job = await createJob(dataDir, { request: FAN_REQUEST })
  await updateJob(dataDir, job.job_id, {}, { state: 'ANALYZING' })
  await updateJob(dataDir, job.job_id, { scene: structuredClone(GOOD_SCENE) }, { state: 'PLANNING' })
  await updateJob(dataDir, job.job_id, { plan: PLAN, plan_at: new Date(fc.clock * 1000 - 5000).toISOString() }, { state: 'MODELING' })
  return { dataDir, fc, jobId: job.job_id, models: join(fc.root, 'models'), cleanup: () => Promise.all([rm(dataDir, { recursive: true, force: true }), fc.cleanup()]) }
}

// ---------------------------------------------------------------- 与 Node 侧的约定

test('约定：Node 写出的清单（建模中、完成）都能被浏览器端解析，字段对得上', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    await syncJob(t.dataDir, t.fc.root, t.jobId)
    const file = resultFile(t.dataDir, await loadJob(t.dataDir, t.jobId))
    let parsed = parseManifest(await readFile(file, 'utf8'))
    assert.equal(parsed.ok, true)
    assert.equal(parsed.data.document, DOC)
    assert.equal(parsed.data.stepsCompleted, 1)
    assert.equal(phaseOf(parsed.data), 'building')
    assert.deepEqual(badgeOf(parsed.data), { key: 'running', tone: 'active' })

    await t.fc.doneStep(PLAN.steps[1])
    await t.fc.done('cad_validate', PLAN.steps[2].arguments, { passed: true, failures: [], valid: true, solids: 1, volume_mm3: 2.4e7, bbox_mm: { x: 500, y: 500, z: 120 } })
    await t.fc.done('cad_export', PLAN.steps[3].arguments, {
      files: [{ format: 'STL', path: join(t.models, 'exports', `${DOC}.stl`), bytes: 5000, reimport_facets: 100, reimport_closed: true }],
    })
    await syncJob(t.dataDir, t.fc.root, t.jobId)
    parsed = parseManifest(await readFile(file, 'utf8'))
    assert.equal(parsed.ok, true)
    const d = parsed.data
    assert.equal(phaseOf(d), 'ready')
    assert.deepEqual(badgeOf(d), { key: 'completed', tone: 'ok' })
    assert.equal(d.validation.solids, 1)
    assert.equal(d.validation.bbox.x, 500)
    assert.equal(exportOf(d, 'STL').facets, 100)
    assert.equal(exportOf(d, 'STL').closed, true)
    assert.match(d.exports.rev, /^fc-[0-9a-f]{12}$/)
    assert.deepEqual(d.steps.map((s) => stepTone(s.status)), ['done', 'done', 'done', 'done', 'todo'])
    assert.deepEqual(d.components.map((c) => c.id), ['Hub', 'Shaft', 'Blade'])
    assert.equal(d.components.find((c) => c.id === 'Blade').count, 24)
  } finally {
    await t.cleanup()
  }
})

test('约定：cad_job_status 的文本能被浏览器端解析出任务、进度和清单路径', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    const status = await makeJobStatus({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId })
    const parsed = parseStatusText(statusText(status))
    assert.equal(parsed.ok, true)
    assert.equal(parsed.jobId, t.jobId)
    assert.equal(parsed.state, 'MODELING')
    assert.equal(parsed.done, 1)
    assert.equal(parsed.total, 4)
    assert.equal(parsed.resultFile, status.result_file)
    assert.equal(parsed.failed, null)
    assert.equal(isResultFile(parsed.resultFile), true)
  } finally {
    await t.cleanup()
  }
})

test('约定：失败的任务，状态文本里的失败步骤和原因被解析出来', async () => {
  const t = await setup()
  try {
    await t.fc.doneStep(PLAN.steps[0])
    await t.fc.fail(PLAN.steps[1].tool, PLAN.steps[1].arguments, '几何无效')
    const status = await makeJobStatus({ dataDir: t.dataDir, fcDir: t.fc.root }).execute({ job_id: t.jobId })
    const parsed = parseStatusText(statusText(status))
    assert.equal(parsed.state, 'FAILED')
    assert.deepEqual(parsed.failed, { step: 's2', tool: 'cad_create_primitive', error: '几何无效' })
  } finally {
    await t.cleanup()
  }
})

test('约定：查询失败的文本不会被误判成状态', () => {
  assert.equal(parseStatusText('查询失败：没有找到任务 job-000000000000').ok, false)
  assert.equal(parseStatusText('').ok, false)
})

// ---------------------------------------------------------------- 清单解析

test('parseManifest：GLB 文件的部件清单被解析，缺字段的部件被丢弃', () => {
  const r = parseManifest(JSON.stringify({
    schema: 1,
    exports: { files: [{ format: 'GLB', path: '/m/a.glb', reimport_parts: 2, reimport_facets: 30, parts: [{ name: 'Hub', solids: 1, facets: 10 }, { name: 'Arr', solids: 24 }, { solids: 3 }, 'x', null] }, { format: 'STL', path: '/m/a.stl' }] },
  }))
  const glb = exportOf(r.data, 'GLB')
  assert.equal(glb.partCount, 2)
  assert.deepEqual(glb.parts, [
    { name: 'Hub', solids: 1, facets: 10, component: '', label: '' },
    { name: 'Arr', solids: 24, facets: undefined, component: '', label: '' },
  ])
  assert.deepEqual(exportOf(r.data, 'STL').parts, [])
  assert.equal(exportOf(r.data, 'STL').partCount, undefined)
})

test('parseManifest：坏 JSON、不是对象、版本不对分别给出原因', () => {
  assert.deepEqual(parseManifest('{ 坏的'), { ok: false, reason: 'parse' })
  assert.deepEqual(parseManifest('[1,2]'), { ok: false, reason: 'parse' })
  assert.deepEqual(parseManifest('null'), { ok: false, reason: 'parse' })
  assert.deepEqual(parseManifest('{"schema":2}'), { ok: false, reason: 'version' })
  assert.deepEqual(parseManifest('{}'), { ok: false, reason: 'version' })
})

test('parseManifest：字段缺失或类型不对时逐项兜底，不抛错', () => {
  const r = parseManifest(JSON.stringify({
    schema: 1,
    document: 7,
    steps: [null, 'x', { step_id: 's1', tool: 'cad_validate', status: 3, attempts: 'many' }],
    validation: { solids: 'many', volume_mm3: null, bbox_mm: { x: 1 }, failures: [1, 'ok'] },
    exports: { files: [{ path: 5 }, { format: 'STL', path: '/a/b.stl', bytes: 'big' }, null] },
    previews: { files: 'nope' },
    review: { issues: [{ severity: 'major' }, 3] },
    components: [{ id: 'A' }, 4],
  }))
  assert.equal(r.ok, true)
  const d = r.data
  assert.equal(d.document, '')
  assert.deepEqual(d.steps.map((s) => [s.id, s.status, s.attempts]), [['s1', 'PENDING', 0]])
  assert.equal(d.validation.solids, undefined)
  assert.equal(d.validation.bbox, undefined)
  assert.deepEqual(d.validation.failures, ['ok'])
  assert.deepEqual(d.exports.files.map((f) => [f.path, f.bytes]), [['/a/b.stl', undefined]])
  assert.deepEqual(d.previews.files, [])
  assert.equal(d.review.issues[0].severity, 'major')
  assert.deepEqual(d.components.map((c) => c.id), ['A'])
})

test('manifestText：text-pages 没读完（eof 为 false）时不解析，避免拿到半截 JSON', () => {
  assert.equal(manifestText({ kind: 'text', text: '{"sche', eof: false }), '')
  assert.equal(manifestText({ kind: 'text', text: '{"a":1}', eof: true }), '{"a":1}')
  assert.equal(manifestText({ kind: 'bytes', data: new TextEncoder().encode('{"a":2}') }), '{"a":2}')
  assert.equal(manifestText(undefined), '')
})

test('phaseOf / badgeOf：有 STL 就显示模型；失败但没导出过显示失败页；过时和校验未通过各有徽标', () => {
  const base = { state: 'MODELING', validation: null, exports: { stale: false, files: [] } }
  assert.equal(phaseOf(base), 'building')
  assert.equal(phaseOf({ ...base, state: 'FAILED' }), 'failed')
  const withStl = { ...base, exports: { stale: false, files: [{ format: 'STL' }] } }
  assert.equal(phaseOf({ ...withStl, state: 'FAILED' }), 'ready', '以前导出过模型，失败了也还能看')
  assert.deepEqual(badgeOf({ ...withStl, state: 'FAILED' }), { key: 'failed', tone: 'bad' })
  assert.deepEqual(badgeOf({ ...withStl, state: 'COMPLETED', validation: { stale: false, passed: false } }), { key: 'checkFailed', tone: 'bad' })
  assert.deepEqual(badgeOf({ ...withStl, state: 'COMPLETED', validation: { stale: true, passed: true } }), { key: 'stale', tone: 'warn' })
  assert.deepEqual(badgeOf({ ...withStl, state: 'COMPLETED', exports: { stale: true, files: [{ format: 'STL' }] } }), { key: 'stale', tone: 'warn' })
})

test('badgeOf：等预览自评或等用户决定时不是“已完成”；清单里没有闸门字段（旧清单）按 off 处理', () => {
  const base = { state: 'REVIEWING', validation: { stale: false, passed: true }, exports: { stale: false, files: [] } }
  assert.deepEqual(badgeOf({ ...base, gate: { status: 'not_reviewed', open: false } }), { key: 'reviewing', tone: 'active' })
  assert.deepEqual(badgeOf({ ...base, gate: { status: 'blocked', open: false } }), { key: 'needsDecision', tone: 'warn' })
  assert.deepEqual(badgeOf({ ...base, state: 'COMPLETED', gate: { status: 'accepted', open: true } }), { key: 'completed', tone: 'ok' })
  const parsed = parseManifest(JSON.stringify({ schema: 1, state: 'COMPLETED' }))
  assert.deepEqual(parsed.data.gate, { status: 'off', open: true, decision: null, note: '' })
  assert.deepEqual(parsed.data.limitations, [])
  const withGate = parseManifest(JSON.stringify({ schema: 1, state: 'REVIEWING', gate: { status: 'blocked', open: false, decision: null, note: '' }, limitations: ['透明机匣做不到', 7] }))
  assert.equal(withGate.data.gate.status, 'blocked')
  assert.equal(withGate.data.gate.open, false)
  assert.deepEqual(withGate.data.limitations, ['透明机匣做不到'], '非字符串的条目被丢弃')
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

test('pollInterval：进行中的任务快，结束后的任务慢；sortViews 按等轴测、正、侧、俯排序，未知视角排最后', () => {
  assert.ok(pollInterval('MODELING') < pollInterval('COMPLETED'))
  assert.equal(pollInterval('COMPLETED'), pollInterval('FAILED'))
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

test('parseManifest：重新规划的历史字段，旧清单没有时给默认值，脏数据被丢弃或兜底', () => {
  const old = parseManifest(JSON.stringify({ schema: 1, state: 'COMPLETED' })).data
  assert.deepEqual([old.repairs, old.repairsTotal, old.replans, old.earlierPlans], [0, 0, 0, []])

  const m = parseManifest(JSON.stringify({
    schema: 1, state: 'COMPLETED', repairs: 0, repairs_total: 2, replans: 1,
    earlier_plans: [{ plan_id: 'p1', repairs: 2, failed_step: 'val', error: '超出机匣', parts: 9 }, 'junk', { plan_id: 5, repairs: 'x', failed_step: null, error: null }],
  })).data
  assert.deepEqual([m.repairs, m.repairsTotal, m.replans], [0, 2, 1])
  assert.deepEqual(m.earlierPlans, [
    { planId: 'p1', repairs: 2, failedStep: 'val', error: '超出机匣', parts: 9 },
    { planId: '', repairs: 0, failedStep: '', error: '', parts: 0 },
  ])
})

// ---------------------------------------------------------------- 文案

test('文案：中英文键一致，占位符一致；界面用到的步骤工具名都有译文', () => {
  assert.deepEqual(Object.keys(DICTS.zh).sort(), Object.keys(DICTS.en).sort())
  const holes = (s) => [...s.matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort().join(',')
  for (const key of Object.keys(DICTS.zh)) assert.equal(holes(DICTS.zh[key]), holes(DICTS.en[key]), `占位符不一致：${key}`)
  // cad_get_job 只查询，cad_run_steps 只是提交方式，两者都不会作为计划步骤出现在界面里
  const tools = Object.keys(JSON.parse(readFileSyncText('../../contracts/cad-tools.json')).tools).filter((n) => n !== 'cad_get_job' && n !== 'cad_run_steps')
  for (const tool of tools) assert.ok(`tool_${tool}` in DICTS.zh, `缺少 ${tool} 的译文`)
  for (const status of ['PENDING', 'QUEUED', 'RUNNING', 'COMPLETED', 'FAILED', 'STALE']) assert.ok(`step_${status}` in DICTS.zh)
})

test('meshIssue：STL 不闭合才有提示，带异常边数和部件名；闭合、没有 STL、旧清单没有计数时的表现', () => {
  const manifest = (files) => parseManifest(JSON.stringify({ schema: 1, state: 'COMPLETED', exports: { files } })).data
  const stl = (extra) => ({ format: 'STL', path: '/x/models/exports/A.stl', reimport_facets: 10, ...extra })
  assert.equal(meshIssue(manifest([])), null)
  assert.equal(meshIssue(manifest([stl({ reimport_closed: true })])), null)
  assert.equal(meshIssue(manifest([stl({})])), null)  // 没有读回结果：不下结论
  assert.deepEqual(
    meshIssue(manifest([stl({ reimport_closed: false, reimport_nonmanifold_edges: 450, reimport_open_edges: 2, reimport_bad_parts: ['CasingSegments'] })])),
    { shared: 450, open: 2, parts: ['CasingSegments'] })
  // 旧版本写的清单只有 reimport_closed:false，没有计数
  assert.deepEqual(meshIssue(manifest([stl({ reimport_closed: false })])), { shared: 0, open: 0, parts: [] })
})

test('makeT：缺的键回退为键名，占位符缺值时留空，zh 开头走中文，其余走英文', () => {
  assert.equal(makeT('zh-CN')('title'), 'AI CAD 结果')
  assert.equal(makeT('fr')('title'), 'AI CAD result')
  assert.equal(makeT(undefined)('title'), 'AI CAD result')
  assert.equal(makeT('zh')('不存在的键'), '不存在的键')
  assert.equal(makeT('zh')('failedNote', {}), '任务失败：')
  assert.equal(makeT('zh')('stepsCount', { done: 3, total: 9 }), '3 / 9')
})

import { readFileSync } from 'node:fs'
function readFileSyncText(rel) {
  return readFileSync(new URL(rel, import.meta.url), 'utf8')
}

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

test('phaseOf：只有 GLB（没有 STL）也能显示模型', () => {
  const data = { state: 'COMPLETED', validation: null, exports: { stale: false, files: [{ format: 'GLB' }] } }
  assert.equal(phaseOf(data), 'ready')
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
