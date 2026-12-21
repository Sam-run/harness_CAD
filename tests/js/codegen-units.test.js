// 建模对话的纯函数部分：变化清单、实体块数提示、英文草稿识别、系统提示、预览图占位。
import test from 'node:test'
import assert from 'node:assert/strict'
import { computeChanges, describeChanges, solidCountNotices } from '../../lib/codegen/changes.js'
import { looksLikeDraft } from '../../lib/codegen/draft.js'
import { systemPrompt, MAX_RUNS_PER_TURN } from '../../lib/codegen/prompt.js'
import { keepLatestPreview, previewMessage, PLACEHOLDER, PREVIEW_MARK } from '../../lib/codegen/history.js'

const part = (lo, hi, volume, extra = {}) => ({ min: lo, max: hi, size: hi.map((h, i) => h - lo[i]), volume_mm3: volume, ...extra })

// ---------------------------------------------------------------- 变化清单

test('第一版没有变化可言', () => {
  const c = computeChanges(null, { A: part([0, 0, 0], [1, 1, 1], 1) })
  assert.equal(c.first, true)
  assert.deepEqual(c.added, [])
  assert.deepEqual(c.unchanged, ['A'])
  assert.equal(describeChanges(c), '这是第一个版本，没有可比较的上一版。')
})

test('没有变化', () => {
  const p = { A: part([0, 0, 0], [10, 10, 10], 1000) }
  const c = computeChanges(p, structuredClone(p))
  assert.deepEqual(c, { first: false, added: [], removed: [], renamed: [], modified: {}, unchanged: ['A'] })
  assert.match(describeChanges(c), /1 个零件都没有变化/)
})

test('新增和删除', () => {
  const old = { A: part([0, 0, 0], [10, 10, 10], 1000), B: part([100, 0, 0], [110, 10, 10], 1000) }
  const next = { A: old.A, C: part([0, 100, 0], [10, 110, 10], 1000) }
  const c = computeChanges(old, next)
  assert.deepEqual(c.added, ['C'])
  assert.deepEqual(c.removed, ['B'])
  assert.match(describeChanges(c), /新增零件 C；删除零件 B/)
})

test('体积变化超过 2% 才算；位移超过 1 mm 才算', () => {
  const base = { A: part([0, 0, 0], [10, 10, 10], 1000) }
  assert.deepEqual(computeChanges(base, { A: part([0, 0, 0], [10, 10, 10], 1019) }).modified, {})
  assert.deepEqual(computeChanges(base, { A: part([0, 0, 0], [10, 10, 10], 1030) }).modified, { A: { volume_pct: 3 } })
  assert.deepEqual(computeChanges(base, { A: part([0.5, 0, 0], [10.5, 10, 10], 1000) }).modified, {})
  assert.deepEqual(computeChanges(base, { A: part([2, 0, 0], [12, 10, 10], 1000) }).modified, { A: { shift_mm: 2 } })
})

test('重命名按位置和体积配对，而不是算删除加新增', () => {
  const c = computeChanges({ Old: part([0, 0, 0], [10, 10, 10], 1000) }, { New: part([0, 0, 0], [10, 10, 10], 1000) })
  assert.deepEqual(c.renamed, [{ from: 'Old', to: 'New' }])
  assert.deepEqual([c.added, c.removed], [[], []])
  assert.match(describeChanges(c), /零件 Old 改名为 New/)
})

test('重命名同时变了形状也要报告；位置或体积差太多时不当作重命名', () => {
  const renamed = computeChanges({ Old: part([0, 0, 0], [10, 10, 10], 1000) }, { New: part([0, 0, 0], [10, 10, 10], 1400) })
  assert.deepEqual(renamed.renamed, [{ from: 'Old', to: 'New', volume_pct: 40 }])
  const far = computeChanges({ Old: part([0, 0, 0], [10, 10, 10], 1000) }, { New: part([500, 0, 0], [510, 10, 10], 1000) })
  assert.deepEqual([far.added, far.removed, far.renamed], [['New'], ['Old'], []])
  const big = computeChanges({ Old: part([0, 0, 0], [10, 10, 10], 1000) }, { New: part([0, 0, 0], [10, 10, 10], 2000) })
  assert.deepEqual([big.added, big.removed, big.renamed], [['New'], ['Old'], []])
})

test('同名优先于重命名配对', () => {
  const old = { A: part([0, 0, 0], [10, 10, 10], 1000), B: part([0, 0, 0], [10, 10, 10], 1000) }
  const next = { A: part([0, 0, 0], [10, 10, 10], 1000), C: part([0, 0, 0], [10, 10, 10], 1000) }
  const c = computeChanges(old, next)
  assert.deepEqual(c.unchanged, ['A'])
  assert.deepEqual(c.renamed, [{ from: 'B', to: 'C' }])
})

// ---------------------------------------------------------------- 实体块数

const solids = (p, n, gaps) => ({ ...p, solids: n, ...(gaps ? { solid_gaps: gaps } : {}) })
const base = part([0, 0, 0], [20, 10, 10], 1000)

test('零件实体块数变多时 notices 提示模型；变少也提示', () => {
  const up = solidCountNotices({ Ring: base }, { Ring: solids(base, 2) })
  assert.equal(up.length, 1)
  assert.match(up[0], /Ring 的实体块数从 1 变成 2/)
  const down = solidCountNotices({ Row: solids(base, 6) }, { Row: solids(base, 5) })
  assert.match(down[0], /从 6 变成 5，核对数量/)
})

test('实体块数没变时不提示，多块的零件也不每次都提示；第一次运行没有上一版也不提示', () => {
  assert.deepEqual(solidCountNotices({ Row: solids(base, 6) }, { Row: solids(base, 6) }), [])
  assert.deepEqual(solidCountNotices(null, { Row: solids(base, 6) }), [])
  assert.deepEqual(solidCountNotices({}, { Row: solids(base, 6) }), [])
})

test('块数变多且有块间距离时写出是哪一块、离主体多远；距离接近零时说明是贴着', () => {
  const far = solidCountNotices({ R: base }, { R: solids(base, 2, [{ center: [10.4, 5, 30.2], volume_pct: 3.5, gap_mm: 2.3 }]) })
  assert.match(far[0], /中心在 \(10, 5, 30\)，体积占 3\.5%，离最大一块 2\.3 mm（中间有缝）/)
  const touch = solidCountNotices({ R: base }, { R: solids(base, 2, [{ center: [0, 0, 0], volume_pct: 1, gap_mm: 0.2 }]) })
  assert.match(touch[0], /几乎贴着（距离 0\.2 mm，多半只是点接触或共面/)
  const none = solidCountNotices({ R: base }, { R: solids(base, 2) })
  assert.doesNotMatch(none[0], /其中/)
})

// ---------------------------------------------------------------- 草稿识别

test('英文思考草稿：开头没有中文且英文字母多', () => {
  assert.equal(looksLikeDraft('I need respond in Chinese likely. Should build a box with the given size.'), true)
  assert.equal(looksLikeDraft('好的，我先用基本体搭出位置。'), false)
  assert.equal(looksLikeDraft('H = 160\nhandle_width = 8'), false)
  assert.equal(looksLikeDraft('OK'), false)
  assert.equal(looksLikeDraft(''), false)
  assert.equal(looksLikeDraft(undefined), false)
  // 开头 80 个字符里有中文就不算，即使后面全是英文
  assert.equal(looksLikeDraft(`先看图。${'a'.repeat(200)}`), false)
})

// ---------------------------------------------------------------- 系统提示

test('提示词包含运行次数；有当前版本时附上它的代码，没有时没有这一节', () => {
  const first = systemPrompt()
  assert.match(first, new RegExp(`每轮对话最多运行 ${MAX_RUNS_PER_TURN} 次`))
  assert.doesNotMatch(first, /\{max_runs\}/)
  // 正文里本来就提到“当前版本代码”，只有这一节的标题才表示附加了代码
  assert.doesNotMatch(first, /## 当前版本代码（v/)
  const follow = systemPrompt(3, "part('Body', box(1,1,1))")
  assert.match(follow, /## 当前版本代码（v3）/)
  assert.match(follow, /part\('Body', box\(1,1,1\)\)\n```$/)
  assert.match(systemPrompt(1, 'x', { maxRuns: 5 }), /最多运行 5 次/)
})

test('提示词里代码里的 $ 和 {} 不被当作替换符号', () => {
  const code = 'price = "$&"\nd = {"a": 1}\n# {version} {code}'
  const text = systemPrompt(2, code)
  assert.ok(text.includes(code))
})

test('提示词的要求：用户给的尺寸以用户为准；先列结构与比例表；结束前逐项核对含实体块数；mirror 的 offset 是对称面位置', () => {
  const text = systemPrompt()
  assert.match(text, /用户在消息里给了尺寸.*以用户为准/s)
  assert.match(text, /结构与比例表/)
  assert.match(text, /## 结束前核对/)
  assert.match(text, /每个零件的实体块数符合预期/)
  assert.match(text, /offset 是对称面的位置/)
  assert.match(text, /给用户看的文字一律用中文/)
})

test('提示词有建筑平面一节：房间表、真实墙高、按俯视图核对，且位置在机械结构和坐标两节之间', () => {
  const text = systemPrompt(null, null)
  assert.match(text, /## 建筑平面/)
  assert.match(text, /房间表/)
  assert.match(text, /不重叠、不留缝/)
  assert.match(text, /2800/)
  assert.match(text, /不要为了让家具在斜视图里看得见而压低/)
  assert.match(text, /屏幕向右是 \+X，向上是 \+Y/)
  assert.ok(text.indexOf('## 机械结构类产品') < text.indexOf('## 建筑平面') && text.indexOf('## 建筑平面') < text.indexOf('## 坐标与单位'))
})

// ---------------------------------------------------------------- 预览图

const image = (mediaType, data) => ({ type: 'image_url', image_url: { url: `data:${mediaType};base64,${Buffer.from(data).toString('base64')}` } })
const LABELS = { front: '正视图（front）', iso: '斜视图（iso）' }

test('预览图消息：按视角顺序，只含有的视角；一张都没有返回 null', () => {
  const msg = previewMessage({ iso: Buffer.from('i'), front: Buffer.from('f') }, ['front', 'iso'], LABELS, image.bind(null, 'image/png'))
  assert.equal(msg.role, 'user')
  assert.equal(msg.content[0].text, `${PREVIEW_MARK}，依次为：正视图（front）、斜视图（iso）。`)
  assert.equal(msg.content.length, 3)
  assert.equal(previewMessage({}, ['front', 'iso'], LABELS, image), null)
})

test('只保留最近一次预览图，更早的换成占位；不改入参；没有预览图时原样返回', () => {
  const preview = (n) => previewMessage({ front: Buffer.from(String(n)) }, ['front'], LABELS, image.bind(null, 'image/png'))
  const messages = [{ role: 'user', content: '做个盒子' }, preview(1), { role: 'assistant', content: 'x' }, preview(2), preview(3)]
  const out = keepLatestPreview(messages)
  assert.deepEqual(out.map((m) => m.content === PLACEHOLDER), [false, true, false, true, false])
  assert.equal(out[4], messages[4])
  assert.notEqual(messages[1].content, PLACEHOLDER)
  const plain = [{ role: 'user', content: 'a' }]
  assert.deepEqual(keepLatestPreview(plain), plain)
})
