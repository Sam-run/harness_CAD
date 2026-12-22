// cordis.patch.yml 是"建模只走受控工具"的执行点：preset 里没有 shell、文件写入和子智能体类插件。
// 这里按文本检查，防止有人把它们加回来而不自知。
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, existsSync } from 'node:fs'
import { execFileSync, spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import { homedir } from 'node:os'
import { join } from 'node:path'
import { resolveFreecadDir } from '../../lib/freecad-store.js'
import { apply, inject, name, resolveDataDir } from '../../index.js'
import { MAX_NETWORK_RETRIES } from '../../lib/kimi.js'

const root = new URL('../../', import.meta.url)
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

test('preset 里不挂 MCP：FreeCAD 执行器由本 bundle 自己拉起，主模型看不到它的工具；配置里没有密钥', () => {
  assert.doesNotMatch(body, /dsh-mcp-client/)
  assert.doesNotMatch(body, /mcp-freecad|serverName|transport:|\benv:/)
  assert.doesNotMatch(body, /llm_key|api[_-]?key|secret|token/i)
  // 声明里不能再写死某台机器上的绝对路径
  assert.doesNotMatch(body, /\/Users\//)
})

test('persona 要求：只传图片也直接建模，不先反问、不先查任务，尺寸是估的要如实告诉用户', () => {
  // 来自一次真实使用：只上传了户型图、没有文字，主模型先去查已有任务，再反问“要不要建模”，多绕了一轮
  assert.match(body, /哪怕没有写任何文字，也直接调用 cad_build_model/)
  assert.match(body, /不要先反问/)
  assert.match(body, /不要先查已有任务/)
  assert.match(body, /只有用户明确说“不要重复建模”或提到之前的任务时，才先用 cad_list_jobs/)
  // 只有图片时 request 不能是空串：buildModel 对空 request 直接返回“request 不能为空”
  assert.match(body, /request 填“根据图片建立三维模型”/)
  // 不先追问尺寸，但转述时要告诉用户尺寸是估的，并说明可以给实际尺寸后修改
  assert.match(body, /更不要为此先追问/)
  assert.match(body, /尺寸是估的/)
  // 工具描述和 persona 说的占位文字必须是同一句，否则两边会各说各的
  const tools = readFileSync(new URL('lib/codegen/tools.js', root), 'utf8')
  assert.match(tools, /request 填“根据图片建立三维模型”/)
  // 这句占位文字本身要能通过 buildModel 的非空检查
  assert.ok('根据图片建立三维模型'.trim().length > 0)
})

test('persona 要求：建模走 cad_build_model、不写脚本、尺寸不替用户定、只转述工具返回的数字', () => {
  assert.match(body, /调用 cad_build_model 建模/)
  assert.match(body, /你不写任何 CAD 脚本/)
  assert.match(body, /不要替用户决定/)
  assert.match(body, /不要自己估算或补充/)
  assert.match(body, /覆盖已有文件前先用 ask_user/)
  // 旧流程（Scene、Plan、尺寸确认、预览自评闸门、修复审批）的说法不能留在声明里
  assert.doesNotMatch(body, /Scene|Plan|cad_analyze_image|cad_create_plan|cad_confirm_dimensions|cad_review|cad_propose_repair|mcp__freecad__|estimated 或 unknown/)
})

test('旧的提示词和 skill 目录已删除，不再随包发布，preset 也不再挂 skill 工具', () => {
  for (const dir of ['prompts', 'skills', 'ui']) assert.equal(existsSync(new URL(`${dir}/`, root)), false, `${dir}/ 应该已删除`)
  assert.equal(pluginNames.includes('@deepseek-ai/dsh-tool-skill'), false)
})

test('config/model.yaml 与实现一致：模型直接写代码、重试次数与 kimi.js 相同', () => {
  const yaml = readFileSync(new URL('config/model.yaml', root), 'utf8')
  assert.match(yaml, /code_generation:\s*true/)
  assert.match(yaml, /python_generation:\s*true/)
  assert.match(yaml, /code_repair:\s*true/)
  assert.doesNotMatch(yaml, /code_generation:\s*false|python_generation:\s*false/)
  assert.equal(Number(/max_retries:\s*(\d+)/.exec(yaml)?.[1]), MAX_NETWORK_RETRIES)
  assert.match(yaml, /api_key_env:\s*llm_key/)
  // 声明里提到的静态检查文件必须真的存在
  for (const text of [yaml, patch]) for (const [, path] of text.matchAll(/(runtime\/freecad\/[\w/]+\.py)/g)) assert.ok(existsSync(new URL(path, root)), `${path} 不存在`)
  assert.equal(yaml, readFileSync(new URL('config/model.example.yaml', root), 'utf8'), '示例配置和实际配置保持一致')
})

test('contracts/cad-tools.json 仍存在：MCP 服务和环境检查脚本用它', () => {
  const tools = JSON.parse(readFileSync(new URL('contracts/cad-tools.json', root), 'utf8')).tools
  assert.ok(Object.keys(tools).length > 0)
})

test('package.json 随包发布运行所需目录，并锁定 dsh 版本范围', () => {
  const pkg = JSON.parse(readFileSync(new URL('package.json', root), 'utf8'))
  for (const entry of ['lib', 'contracts', 'config', 'mcp', 'runtime', 'client.js', 'cordis.patch.yml', 'index.js']) assert.ok(pkg.files.includes(entry), `files 缺少 ${entry}`)
  assert.equal(pkg.dsh.bundle.patch, './cordis.patch.yml')
  assert.match(pkg.engines.dsh, /0\.2\.2-rc\.5/)
  for (const gone of ['prompts', 'skills']) assert.equal(pkg.files.includes(gone), false, `files 不应再有 ${gone}`)
  assert.equal(pkg.dependencies, undefined, 'Node 侧不引入依赖')
})

test('许可证：package.json 声明 MIT，LICENSE 和 three.js 声明随包发布', () => {
  const pkg = JSON.parse(readFileSync(new URL('package.json', root), 'utf8'))
  assert.equal(pkg.license, 'MIT')
  for (const f of ['LICENSE', 'THIRD_PARTY_NOTICES.md']) assert.ok(pkg.files.includes(f), `files 缺少 ${f}`)
  assert.match(readFileSync(new URL('LICENSE', root), 'utf8'), /^MIT License\n\nCopyright \(c\) \d{4} \S+/)
  // client.js 里打包了 three.js，压缩时它的版权声明被去掉，MIT 要求保留，所以放在 THIRD_PARTY_NOTICES.md 里
  const notices = readFileSync(new URL('THIRD_PARTY_NOTICES.md', root), 'utf8')
  assert.match(notices, /three\.js authors/)
  assert.match(notices, /Permission is hereby granted/)
  const threeVersion = JSON.parse(readFileSync(new URL('node_modules/three/package.json', root), 'utf8')).version
  assert.match(notices, new RegExp(`three\\.js ${threeVersion.replace(/\./g, '\\.')}`), 'three 升级后要同步更新声明里的版本')
})

test('打包清单带齐运行文件，不带 pyc、虚拟环境、依赖和本机数据', () => {
  // npm pack --dry-run 只列清单，不联网、不写文件
  let packed
  try {
    packed = JSON.parse(execFileSync('npm', ['pack', '--dry-run', '--json'], { cwd: fileURLToPath(root), encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }))[0]
  } catch {
    return // 没有 npm 的环境不检查
  }
  const files = packed.files.map((f) => f.path)
  for (const need of ['index.js', 'client.js', 'cordis.patch.yml', 'mcp/freecad-mcp/worker.py', 'runtime/freecad/runner.py', 'runtime/freecad/geometry/script_guard.py', 'install.sh', 'scripts/check_env.py']) {
    assert.ok(files.includes(need), `包里缺少 ${need}`)
  }
  const bad = files.filter((f) => /__pycache__|\.pyc$|(^|\/)\.venv\/|node_modules|^data\/|^tests\/|^client-src\//.test(f))
  assert.deepEqual(bad, [])
})

test('install.sh：语法正确，密钥不进命令行参数，不带任何写死的地址或密钥', () => {
  const script = readFileSync(new URL('install.sh', root), 'utf8')
  try {
    execFileSync('bash', ['-n', fileURLToPath(new URL('install.sh', root))], { stdio: 'ignore' })
  } catch {
    assert.fail('install.sh 语法错误')
  }
  // 密钥只能经环境变量或交互输入进来：不能有 --key 这类把密钥放进命令行（会出现在 ps 和 shell 历史里）的参数
  assert.doesNotMatch(script, /--(llm[-_]?key|api[-_]?key|key|token)\b/i)
  // 不回显：交互读密钥必须用 read -s
  assert.match(script, /read -rs/)
  // 写 .env 前先建好 600 权限的文件，密钥不会在默认权限下短暂可读
  assert.match(script, /chmod 600/)
  assert.doesNotMatch(script, /sk-[A-Za-z0-9]{16,}/)
  // 一行命令（curl | bash）：脚本从管道进来，$0 和 BASH_SOURCE 都没有文件；交互输入要改读 /dev/tty
  assert.match(script, /\/dev\/tty/)
  assert.match(script, /github:\$\{REPO\}#\$\{REF\}/)
  assert.doesNotMatch(script, /sed -n [^\n]*"\$0"/, '帮助文字不能读 $0：管道方式下它不是脚本文件')
  // 真的经管道跑一遍：从管道进来时 BASH_SOURCE[0] 不存在，裸用会在 set -u 下报 unbound variable
  const piped = spawnSync('bash', ['-c', 'cat "$1" | bash -s -- --help', 'x', fileURLToPath(new URL('install.sh', root))], { encoding: 'utf8' })
  assert.doesNotMatch(piped.stderr, /unbound variable/)
  assert.match(piped.stdout, /一键安装/)
  assert.equal(piped.status, 0)
  assert.doesNotMatch(script, /https?:\/\/(?!www\.freecad\.org|gw\.example)[^\s'"]*(moonshot|kimi|patsnap)/i)
})

test('会话主模型和建模模型的区别写进安装收尾提示和 README，缺配置的提示文案与代码一致', () => {
  const script = readFileSync(new URL('install.sh', root), 'utf8')
  const readme = readFileSync(new URL('README.md', root), 'utf8')
  // “当前模型不支持图片”是 Harness 检查会话主模型的结果，请求到不了插件；用户容易误以为是 llm_* 没配
  assert.match(script, /会话主模型/)
  assert.match(script, /当前模型不支持图片/)
  assert.match(readme, /会话里有两个模型/)
  assert.match(readme, /当前模型不支持图片/)
  // 两处说的“缺少 Kimi 配置”必须和 lib/kimi.js 真正抛出的文案一致，改了文案要同步
  const kimi = readFileSync(new URL('lib/kimi.js', root), 'utf8')
  assert.match(kimi, /缺少 Kimi 配置/)
  assert.match(script, /缺少 Kimi 配置/)
  assert.match(readme, /缺少 Kimi 配置/)
  // preset 不能指定会话主模型：README 里“插件不能指定会话主模型”依赖这一点，一旦加了模型字段，说明要改
  const patch = readFileSync(new URL('cordis.patch.yml', root), 'utf8')
  const presetBlock = patch.slice(patch.indexOf('id: preset-ai-cad'))
  assert.doesNotMatch(presetBlock, /^\s{0,10}(model|provider)\s*:/m, 'preset 配置里出现了 model/provider 字段，README 关于会话主模型的说明需要同步')
})

function fakeCtx({ withAttachments = true } = {}) {
  const tools = []
  const injected = []
  const disposers = []
  const make = () => ({ get: (k) => (k === 'attachments' ? { imageHostPath: () => '/x' } : undefined), tools: { register: (t) => tools.push(t) } })
  const ctx = {
    ...make(),
    inject(keys, cb) {
      injected.push(keys[0])
      if (keys[0] === 'attachments' && withAttachments) cb(make())
    },
    on: (event, fn) => { if (event === 'dispose') disposers.push(fn) },
  }
  return { ctx, tools, injected, disposers }
}

// 用一个不存在的数据目录：apply 会恢复被中断的任务，不能碰到真实目录
const CONFIG = { dataDir: '/nonexistent-aicad-test/data', freecadDataDir: '/nonexistent-aicad-test/freecad' }

test('插件注册三个 Node 侧工具，不再注册 skill，工具名不冲突 MCP 前缀', () => {
  assert.equal(name, 'ai-cad')
  assert.deepEqual(inject, ['tools'])
  const { ctx, tools, injected, disposers } = fakeCtx()
  apply(ctx, CONFIG)
  assert.deepEqual(tools.map((t) => t.name).sort(), ['cad_build_model', 'cad_job_status', 'cad_list_jobs'])
  for (const t of tools) assert.doesNotMatch(t.name, /^mcp__/)
  assert.deepEqual(injected, ['attachments'], '只用附件服务，不再用 skills')
  assert.equal(disposers.length, 1, '退出时停掉自己拉起的 FreeCAD 执行器')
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
  apply(ctx, CONFIG)
  assert.equal(tools.length, 3)
  for (const t of tools) {
    assert.equal(typeof t.output?.render, 'function', `${t.name} 缺少 output.render`)
    assert.deepEqual(schemaViolations(t.output.schema), [], t.name)
  }
  // 校验器本身要能抓到出事的写法
  assert.ok(schemaViolations({ type: 'object', properties: { error: { type: ['string', 'null'] } } }).length > 0)
  assert.deepEqual(schemaViolations({ type: 'object', properties: { error: { oneOf: [{ type: 'string' }, { type: 'null' }] } } }), [])
})

test('clientOnly 时不注册任何工具', () => {
  const { ctx, tools, disposers } = fakeCtx()
  apply(ctx, { clientOnly: true })
  assert.equal(tools.length, 0)
  assert.equal(disposers.length, 0)
})

test('数据目录只接受绝对路径，默认放用户目录而不是安装目录', () => {
  assert.equal(resolveDataDir('/var/aicad'), '/var/aicad')
  assert.equal(resolveDataDir(undefined, '/home/u'), '/home/u/.dsh/ai-cad')
  for (const v of ['', '  ', 'relative/dir', '~/x', 7]) assert.equal(resolveDataDir(v, '/home/u'), '/home/u/.dsh/ai-cad')
  assert.equal(resolveDataDir(undefined), join(homedir(), '.dsh', 'ai-cad'))
  // 优先级：配置 > 环境变量 AICAD_DATA_DIR > 默认；相对路径一律忽略
  assert.equal(resolveFreecadDir('/a', { env: { AICAD_DATA_DIR: '/b' }, home: '/h' }), '/a')
  assert.equal(resolveFreecadDir(undefined, { env: { AICAD_DATA_DIR: '/b' }, home: '/h' }), '/b')
  assert.equal(resolveFreecadDir('rel', { env: { AICAD_DATA_DIR: 'rel2' }, home: '/h' }), '/h/.dsh/ai-cad/freecad')
  // 默认值不能落在包目录里
  assert.equal(resolveFreecadDir(undefined, { env: {} }).startsWith(fileURLToPath(root)), false)
})
