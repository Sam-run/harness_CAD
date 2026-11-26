// 用 Khronos 的 gltf-validator 校验一个 GLB，把错误、警告数量和消息以 JSON 打印到 stdout。
// 只给 tests/py/test_glb.py 用；没装 gltf-validator 时测试会跳过。
import { createRequire } from 'node:module'
import { readFileSync } from 'node:fs'

const require = createRequire(`${process.cwd()}/`)
const validator = require('gltf-validator')
const report = await validator.validateBytes(new Uint8Array(readFileSync(process.argv[2])))
console.log(JSON.stringify({
  errors: report.issues.numErrors,
  warnings: report.issues.numWarnings,
  messages: report.issues.messages.map((m) => `${m.severity} ${m.code} ${m.pointer}: ${m.message}`),
}))
