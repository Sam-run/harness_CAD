"""模型写的建模代码的静态检查与受限执行环境。纯 Python，不依赖 FreeCAD，可以直接单元测试。

这一层只挡误用，不是安全边界：FreeCAD、Part 对象本身能读写文件。真正的边界是节点降权执行（目前还没有做）。
"""

from __future__ import annotations

import ast
import builtins

# 代码里不允许出现的名字（不论是调用还是被引用，防止 f = getattr 绕过）
FORBIDDEN_NAMES = frozenset({
    "open", "eval", "exec", "compile", "getattr", "setattr", "delattr", "globals", "locals", "vars",
    "__import__", "input", "breakpoint", "exit", "quit", "help", "memoryview", "type", "super", "object",
})

# 执行环境里保留的内置名。不含 open、__import__、eval、exec、compile、input、breakpoint
SAFE_BUILTIN_NAMES = (
    "range", "len", "min", "max", "sum", "abs", "round", "sorted", "enumerate", "zip", "list", "dict", "tuple", "set",
    "float", "int", "str", "bool", "print", "isinstance", "any", "all", "map", "filter", "reversed", "pow", "divmod",
    "slice", "repr", "Exception", "ValueError", "TypeError", "RuntimeError", "ArithmeticError", "ZeroDivisionError",
    "IndexError", "KeyError", "StopIteration", "True", "False", "None",
)


# 允许 import 的模块。它们本来就在执行环境里，模型习惯写 import math，一律拒绝只会让运行白白失败
ALLOWED_MODULES = frozenset({"math", "FreeCAD", "Part"})

# FreeCAD 的 C 层在某些调用里会临时 import 自己的内部模块（实测 Part.makeCompound 会 import PartEnums），
# 走的也是这个受限的 __import__。拒绝它时 C 代码不检查返回值，直接空指针崩溃（进程退出码 -11，没有任何结果）。
# 这些模块是 FreeCAD 自带的枚举表，放行没有风险；代码里自己写 import 仍由 check_source 的白名单拦住。
FREECAD_INTERNAL_MODULES = frozenset({"PartEnums"})


MAX_PROBLEMS = 8  # 一次最多报告几处，再多说明整份代码思路就不对，列长了只会淹没重点
IMPORT_TRAILER = "import 只能用于 FreeCAD、Part、math"


class ScriptRejected(Exception):
    """代码被静态检查拒绝。line 是第一处问题的行号（从 1 开始），可能为 None。

    problems 是全部问题 [(说明, 行号)]，按行号排序，已去重。explain_environment 为真时，调用方应在报错里附上"执行环境里有什么"
    （语法错误不需要，那是写法问题，和环境无关）。
    """

    def __init__(self, message: str, line: int | None = None, problems: list[tuple[str, int | None]] | None = None, explain_environment: bool = True):
        super().__init__(message)
        self.line = line
        self.problems = problems if problems is not None else [(message, line)]
        self.explain_environment = explain_environment


def _reject(problems: list[tuple[str, int | None]]) -> ScriptRejected:
    """把收集到的问题合成一个异常：按行号排序，同一句话只留最早一处（同一个被禁名字用了十次不必报十行）。"""
    ordered = sorted(problems, key=lambda p: (p[1] is None, p[1] or 0))
    unique: list[tuple[str, int | None]] = []
    seen: set[str] = set()
    for text, line in ordered:
        if text not in seen:
            seen.add(text)
            unique.append((text, line))
    shown = unique[:MAX_PROBLEMS]
    # import 的问题只在末尾说一次允许什么，不在每条里重复
    trailer = IMPORT_TRAILER if any(t.startswith(("不允许 import ", "不允许 from ")) for t, _ in shown) else ""
    if len(shown) == 1 and len(unique) == 1:
        text = shown[0][0] + (f"。{trailer}" if trailer else "")
    else:
        lines = [f"第 {line} 行：{t}" if line else t for t, line in shown]
        if len(unique) > len(shown):
            lines.append(f"另有 {len(unique) - len(shown)} 处问题未列出")
        if trailer:
            lines.append(f"{trailer}。")
        text = "\n".join(lines)
    return ScriptRejected(text, unique[0][1], unique)


def check_source(source: str) -> ast.Module:
    """解析并检查代码，通过时返回 AST，否则抛 ScriptRejected。

    一次把所有问题都找出来再报：只报第一处的话，模型每次只能改一个，改一处撞下一处，白白用掉运行次数。语法错误是例外，
    解析不出来就没有后面的检查可做。
    """
    try:
        tree = ast.parse(source, filename="model.py")
    except SyntaxError as exc:
        message = f"语法错误：{exc.msg}"
        raise ScriptRejected(message, exc.lineno, [(message, exc.lineno)], explain_environment=False) from exc
    problems: list[tuple[str, int | None]] = []
    for node in ast.walk(tree):
        line = getattr(node, "lineno", None)
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in ALLOWED_MODULES:
                    problems.append((f"不允许 import {alias.name}", line))
        if isinstance(node, ast.ImportFrom):
            if node.level or node.module not in ALLOWED_MODULES:
                problems.append((f"不允许 from {'.' * node.level}{node.module or ''} import", line))
            elif any(a.name == "*" or a.name.startswith("__") for a in node.names):
                problems.append(("不允许 import * 或双下划线名字", line))
        if isinstance(node, ast.ClassDef):
            problems.append(("不允许定义类，用函数和字典组织代码", line))
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            problems.append((f"不允许访问双下划线属性 {node.attr}", line))
        if isinstance(node, ast.Name):
            if node.id in FORBIDDEN_NAMES:
                problems.append((f"不允许使用 {node.id}", line))
            elif node.id.startswith("__"):
                problems.append((f"不允许使用双下划线名字 {node.id}", line))
        # str.format 可以通过字符串里的 {0.__class__} 绕过属性检查，所以含双下划线的字符串一律拒绝
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "__" in node.value:
            problems.append(("字符串里不能包含双下划线", line))
    if problems:
        raise _reject(problems)
    return tree


def _restricted_import(name, globals=None, locals=None, fromlist=(), level=0):  # noqa: A002
    """exec 里 import 语句走的入口：只放行白名单模块，作为 AST 检查之外的第二道。"""
    if not level and name in FREECAD_INTERNAL_MODULES:
        return builtins.__import__(name, globals, locals, fromlist, level)
    if level or name.split(".")[0] not in ALLOWED_MODULES:
        raise ImportError(f"不允许 import {name}")
    return builtins.__import__(name, globals, locals, fromlist, level)


def safe_builtins() -> dict:
    """受限的 __builtins__ 字典。没有 open、eval、exec、compile、input、breakpoint，__import__ 只放行白名单模块。"""
    table = {name: getattr(builtins, name) for name in SAFE_BUILTIN_NAMES if hasattr(builtins, name)}
    table["__import__"] = _restricted_import
    return table
