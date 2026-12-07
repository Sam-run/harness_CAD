// cordis.patch.yml 是"建模只走受控工具"的执行点：preset 里没有 shell、文件写入和子智能体类插件。
// 这里按文本检查，防止有人把它们加回来而不自知。
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, readdirSync, existsSync } from 'node:fs'
import { apply, inject, name, parseSkill, resolveDataDir } from '../../index.js'
import { PROVIDER_NAME } from '../../lib/skill-provider.js'

const root = new URL('../../', import.meta.url)
// skills/ 下的子目录名。只取目录：macOS 会在里面放 .DS_Store 这类文件，它们不是 skill
const skillDirs = () => readdirSync(new URL('skills/', root), { withFileTypes: true }).filter((e) => e.isDirectory()).map((e) => e.name).sort()
const patch = readFileSync(new URL('cordis.patch.yml', root), 'utf8')
const body = patch.split('\n').filter((line) => !line.trim().startsWith('#')).join('\n')
const pluginNames = [...body.matchAll(/^\s*name:\s*'?([^'\s]+)'?\s*$/gm)].map((m) => m[1])

test('只声明一个 preset，并挂载本 bundle', () => {
  assert.match(body, /id:\s*preset-ai-cad/)
  assert.match(body, /name:\s*'@deepseek-ai\/dsh-agent-preset'/)
  assert.match(body, /id:\s*ai-cad\s*\n\s*name:\s*dsh-ai-cad/)
  const rows = [...body.matchAll(/^\s{4}- id:\s*(\S+)/gm)].map((m) => m[1])
  // 全局条目只有一个 clientOnly 的浏览器端条目：它不注册工具，工具只能挂在 preset 里
  assert.deepEqual(rows, ['ai-cad-client', 'preset-ai-cad'])
  assert.match(body, /id:\s*ai-cad-client\s*\n\s*name:\s*dsh-ai-cad\s*\n\s*config:\s*\n\s*clientOnly:\s*true/)
})

test('preset 里没有 shell、终端、子智能体、工作流和插件管理类插件', () => {
  const forbidden = [/tool-bash/, /tool-pwsh/, /terminal/, /tool-subagent/, /tool-workflow/, /workflow-ptc/, /tool-ralph/, /tool-cordis/, /plugin-manager/, /tool-web/]
  for (const n of pluginNames) for (const p of forbidden) assert.doesNotMatch(n, p, `${n} 不能挂在 AI CAD preset 里`)
})

test('tool-fs 只开 read_image', () => {
  const block = /name:\s*'@deepseek-ai\/dsh-tool-fs'\s*\n\s*config:\s*\n((?:\s+\w+:.*\n)+)/.exec(`${body}\n`)
  assert.ok(block, 'tool-fs 配置存在')
  const config = Object.fromEntries([...block[1].matchAll(/(\w+):\s*(\w+)/g)].map((m) => [m[1], m[2]]))
  assert.deepEqual(config, { read: 'false', readImage: 'true', write: 'false', edit: 'false' })
})

test('只挂一个 MCP 服务 freecad，用 stdio 启动本项目 venv 里的 Python，且不通过 env 传密钥', () => {
  const mcpRows = body.match(/name:\s*'@deepseek-ai\/dsh-mcp-client'/g) ?? []
  assert.equal(mcpRows.length, 1)
  assert.match(body, /serverName:\s*freecad/)
  assert.match(body, /transport:\s*stdio/)
  assert.match(body, /command:\s*\/.*\/mcp\/freecad-mcp\/\.venv\/bin\/python/)
  assert.doesNotMatch(body, /\benv:/, 'MCP 不应显式传环境变量')
  assert.doesNotMatch(body, /llm_key|api[_-]?key|secret|token/i)
})

test('persona 要求：不写脚本、尺寸必须确认、已提交不等于成功', () => {
  assert.match(body, /不写 Scene 和 Plan，也不写任何 CAD 脚本/)
  assert.match(body, /estimated 或 unknown/)
  assert.match(body, /已提交.*不等于建模成功/)
  assert.match(body, /覆盖已有文件前先用 ask_user/)
})

test('五个 Skill 都存在，frontmatter 合法，目录名与 name 一致，并在 preset 里启用 skill 工具', () => {
  const dirs = skillDirs()
  assert.deepEqual(dirs, ['cad-planning', 'cad-validation', 'mechanical-analysis', 'mechanical-vision', 'parametric-modeling'])
  for (const dir of dirs) {
    const skill = parseSkill(readFileSync(new URL(`skills/${dir}/SKILL.md`, root), 'utf8'))
    assert.equal(skill.name, dir)
    assert.ok(skill.description.length > 20)
    assert.ok(skill.content.length > 200, `${dir} 不能是空壳`)
  }
  assert.ok(pluginNames.includes('@deepseek-ai/dsh-tool-skill'))
})

test('Kimi 的提示词放在 prompts/，不在 skills/ 下，主模型加载不到', () => {
  for (const f of ['scene.md', 'plan.md', 'repair.md', 'review.md']) {
    const text = readFileSync(new URL(`prompts/${f}`, root), 'utf8')
    assert.ok(text.length > 300)
    assert.doesNotMatch(text, /^---\n/)
  }
  assert.ok(!existsSync(new URL('skills/scene', root)))
})

test('Skill 里引用的 FreeCAD 工具名带 mcp__freecad__ 前缀，且都是已定义的工具', () => {
  const tools = Object.keys(JSON.parse(readFileSync(new URL('contracts/cad-tools.json', root), 'utf8')).tools)
  const text = skillDirs().map((d) => readFileSync(new URL(`skills/${d}/SKILL.md`, root), 'utf8')).join('\n')
  const used = new Set([...text.matchAll(/mcp__freecad__(\w+)/g)].map((m) => m[1]))
  assert.ok(used.size > 0)
  for (const t of used) assert.ok(tools.includes(t), `${t} 不在 contracts/cad-tools.json`)
})

test('package.json 随包发布运行所需目录，并锁定 dsh 版本范围', () => {
  const pkg = JSON.parse(readFileSync(new URL('package.json', root), 'utf8'))
  for (const entry of ['lib', 'contracts', 'prompts', 'skills', 'mcp', 'cordis.patch.yml', 'index.js']) assert.ok(pkg.files.includes(entry), `files 缺少 ${entry}`)
  assert.equal(pkg.dsh.bundle.patch, './cordis.patch.yml')
  assert.match(pkg.engines.dsh, /0\.2\.2-rc\.5/)
  assert.equal(pkg.dependencies, undefined, 'Node 侧不引入依赖')
})

function fakeCtx({ withAttachments = true } = {}) {
  const tools = []
  const providers = []
  const make = () => ({ get: (k) => (k === 'attachments' ? { imageHostPath: () => '/x' } : undefined), tools: { register: (t) => tools.push(t) } })
  const ctx = {
    ...make(),
    inject(keys, cb) {
      if (keys[0] === 'attachments' && withAttachments) cb(make())
      if (keys[0] === 'skills') cb({ skills: { registerProvider: (create) => providers.push(create({})) } })
    },
  }
  return { ctx, tools, providers }
}

test('插件注册九个 Node 侧工具和一个 skill provider，工具名不冲突 MCP 前缀', async () => {
  assert.equal(name, 'ai-cad')
  assert.deepEqual(inject, ['tools'])
  const { ctx, tools, providers } = fakeCtx()
  apply(ctx, { syncIntervalMs: 0 })
  assert.deepEqual(
    tools.map((t) => t.name).sort(),
    ['cad_analyze_image', 'cad_approve_repair', 'cad_confirm_dimensions', 'cad_create_plan', 'cad_job_status', 'cad_list_jobs', 'cad_propose_repair', 'cad_review_decision', 'cad_review_preview'],
  )
  for (const t of tools) assert.doesNotMatch(t.name, /^mcp__/)
  assert.equal(providers.length, 1)
  assert.equal(providers[0].name, PROVIDER_NAME)
  const list = await providers[0].list({})
  assert.equal(list.length, 5)
  const def = await providers[0].get(list.find((s) => s.name === 'cad-planning'), {})
  assert.match(def.content, /cad_create_plan/)
})

// Harness 的 ctx.tools.register 会拒绝子集之外的输出 Schema（例如 type 数组），拒绝后插件激活失败，
// preset 会被标成 broken 并从下拉里消失。上面的假 ctx 不做这项检查，所以在这里按 Harness 的规则（见
// @deepseek-ai/dsh-tools 的 json-schema）复核：只允许 type / oneOf / properties / required /
// additionalProperties / items / enum / const 和注释类关键字，type 必须是单个字符串。
const ALLOWED_KEYS = new Set(['type', 'oneOf', 'properties', 'required', 'additionalProperties', 'items', 'enum', 'const', 'description', 'title', 'default', 'examples'])
const SCHEMA_TYPES = new Set(['object', 'array', 'string', 'number', 'integer', 'boolean', 'null'])

function schemaViolations(node, path = 'schema') {
  if (node === null || typeof node !== 'object' || Array.isArray(node)) return [`${path} 必须是对象`]
  const out = []
  for (const key of Object.keys(node)) if (!ALLOWED_KEYS.has(key)) out.push(`${path}.${key} 不在 Harness 支持的关键字里`)
  if ('type' in node && !(typeof node.type === 'string' && SCHEMA_TYPES.has(node.type))) out.push(`${path}.type 必须是单个类型字符串（不支持数组）`)
  if ('type' in node && 'oneOf' in node) out.push(`${path} 不能同时有 type 和 oneOf`)
  if ('oneOf' in node) {
    if (!Array.isArray(node.oneOf) || node.oneOf.length < 2) out.push(`${path}.oneOf 至少要有两个分支`)
    else node.oneOf.forEach((branch, i) => out.push(...schemaViolations(branch, `${path}.oneOf[${i}]`)))
  }
  for (const [key, child] of Object.entries(node.properties ?? {})) out.push(...schemaViolations(child, `${path}.properties.${key}`))
  if (node.items !== undefined) out.push(...schemaViolations(node.items, `${path}.items`))
  for (const key of node.required ?? []) if (!(key in (node.properties ?? {}))) out.push(`${path}.required 里的 ${key} 不在 properties 中`)
  return out
}

test('所有 Node 侧工具的输出 Schema 都在 Harness 支持的子集内，否则 preset 激活失败、下拉里看不到', () => {
  const { ctx, tools } = fakeCtx()
  apply(ctx, { syncIntervalMs: 0 })
  assert.equal(tools.length, 9)
  for (const t of tools) {
    assert.equal(typeof t.output?.render, 'function', `${t.name} 缺少 output.render`)
    assert.deepEqual(schemaViolations(t.output.schema), [], t.name)
  }
  // 校验器本身要能抓到出事的写法
  assert.ok(schemaViolations({ type: 'object', properties: { error: { type: ['string', 'null'] } } }).length > 0)
  assert.deepEqual(schemaViolations({ type: 'object', properties: { error: { oneOf: [{ type: 'string' }, { type: 'null' }] } } }), [])
})

test('clientOnly 时不注册任何工具', () => {
  const { ctx, tools } = fakeCtx()
  apply(ctx, { clientOnly: true })
  assert.equal(tools.length, 0)
})

test('dataDir 只接受绝对路径，其余回退到 bundle 内的 data 目录', () => {
  assert.equal(resolveDataDir('/var/aicad'), '/var/aicad')
  for (const v of [undefined, '', '  ', 'relative/dir', '~/x', 7]) assert.match(resolveDataDir(v), /harness_CAD\/data$/)
})
