// 把 bundle 内的 skills/<name>/SKILL.md 作为 skill provider 注册。
//
// 和 ctx.skills.register 的区别：register 在注册时把正文存进内存，改文件后要重新激活插件才生效；
// provider 的 get() 每次加载都重新读文件，所以编辑 SKILL.md 后下一次 skill 调用就是新内容，
// list() 也每次重读 frontmatter，改 description 同样生效。
//
// 不 import 任何 DSH 包：只构造 registry 约定的普通对象。

import { readFile, readdir } from 'node:fs/promises'
import { join } from 'node:path'

export const PROVIDER_NAME = 'ai-cad'
// registry 里 bundled 来源的排序值越小越优先。这里不抢占用户自己的同名 skill，取一个靠后的值
export const RANK = 900

// 只解析 name 和 description 两个单行字段，与 SKILL.md 约定一致
export function parseSkill(raw) {
  const match = /^---\r?\n([\s\S]*?)\r?\n---\r?\n?/.exec(raw)
  if (!match) throw new Error('ai-cad: SKILL.md 缺少 frontmatter')
  const field = (key) => new RegExp(`^${key}:\\s*(.+)$`, 'm').exec(match[1])?.[1].trim()
  const name = field('name')
  const description = field('description')
  if (!name || !description) throw new Error('ai-cad: SKILL.md 的 name 或 description 为空')
  return { name, description, content: raw.slice(match[0].length).trim() }
}

// 列出 skillsRoot 下每个含 SKILL.md 的子目录。读不了或格式不对的跳过，不影响其他 skill
async function listDirectories(skillsRoot) {
  let entries
  try {
    entries = await readdir(skillsRoot, { withFileTypes: true })
  } catch {
    return []
  }
  const found = []
  for (const entry of entries) {
    if (!entry.isDirectory()) continue
    const directory = join(skillsRoot, entry.name)
    const path = join(directory, 'SKILL.md')
    try {
      const parsed = parseSkill(await readFile(path, 'utf8'))
      if (parsed.name !== entry.name) continue // 目录名必须与 name 一致，与 SKILL.md 的 name 约定一致
      found.push({ directory, path, parsed })
    } catch {
      // 缺文件或 frontmatter 不合法：跳过
    }
  }
  return found
}

// 返回 registry 的 SkillProvider。调用方用 ctx.skills.registerProvider(() => makeSkillProvider(root))
export function makeSkillProvider(skillsRoot) {
  return {
    name: PROVIDER_NAME,
    async list() {
      const found = await listDirectories(skillsRoot)
      return found.map(({ directory, path, parsed }) => ({
        name: parsed.name,
        description: parsed.description,
        path,
        invocation: { modelInvocable: true, userInvocable: true },
        source: 'bundled',
        provider: PROVIDER_NAME,
        resourceBase: { kind: 'directory', path: directory },
        rank: RANK,
        locator: { directory, path },
      }))
    },
    async get(candidate) {
      // 每次加载都重新读。文件被删或改坏时返回 undefined，registry 会重新发现
      try {
        const parsed = parseSkill(await readFile(candidate.locator.path, 'utf8'))
        if (parsed.name !== candidate.name) return undefined
        return {
          name: parsed.name,
          description: parsed.description,
          content: parsed.content,
          path: candidate.locator.path,
          invocation: candidate.invocation,
          source: 'bundled',
          provider: PROVIDER_NAME,
          resourceBase: candidate.resourceBase,
        }
      } catch {
        return undefined
      }
    },
  }
}
