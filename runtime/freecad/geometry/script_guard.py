"""模型写的建模代码的静态检查与受限执行环境。纯 Python，不依赖 FreeCAD，可以直接单元测试。

这一层只挡误用，不是安全边界：FreeCAD、Part 对象本身能读写文件。真正的边界是节点降权执行（见开发文档 7.3）。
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


class ScriptRejected(Exception):
    """代码被静态检查拒绝。line 是出问题的行号（从 1 开始），可能为 None。"""

    def __init__(self, message: str, line: int | None = None):
        super().__init__(message)
        self.line = line


def check_source(source: str) -> ast.Module:
    """解析并检查代码，通过时返回 AST，否则抛 ScriptRejected。"""
    try:
        tree = ast.parse(source, filename="model.py")
    except SyntaxError as exc:
        raise ScriptRejected(f"语法错误：{exc.msg}", exc.lineno) from exc
    for node in ast.walk(tree):
        line = getattr(node, "lineno", None)
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in ALLOWED_MODULES:
                    raise ScriptRejected(f"不允许 import {alias.name}。只能 import {'、'.join(sorted(ALLOWED_MODULES))}，其余能力已经直接可用", line)
        if isinstance(node, ast.ImportFrom):
            if node.level or node.module not in ALLOWED_MODULES:
                raise ScriptRejected(f"不允许 from {'.' * node.level}{node.module or ''} import。只能从 {'、'.join(sorted(ALLOWED_MODULES))} 导入", line)
            if any(a.name == "*" or a.name.startswith("__") for a in node.names):
                raise ScriptRejected("不允许 import * 或双下划线名字", line)
        if isinstance(node, ast.ClassDef):
            raise ScriptRejected("不允许定义类，用函数和字典组织代码", line)
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            raise ScriptRejected(f"不允许访问双下划线属性 {node.attr}", line)
        if isinstance(node, ast.Name):
            if node.id in FORBIDDEN_NAMES:
                raise ScriptRejected(f"不允许使用 {node.id}", line)
            if node.id.startswith("__"):
                raise ScriptRejected(f"不允许使用双下划线名字 {node.id}", line)
        # str.format 可以通过字符串里的 {0.__class__} 绕过属性检查，所以含双下划线的字符串一律拒绝
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "__" in node.value:
            raise ScriptRejected("字符串里不能包含双下划线", line)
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
