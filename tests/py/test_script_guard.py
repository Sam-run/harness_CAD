"""模型代码的静态检查与受限内置名。纯 Python，不需要 FreeCAD。"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / "runtime" / "freecad" / "geometry"))
from script_guard import ScriptRejected, check_source, safe_builtins  # noqa: E402

FIXTURES = sorted((Path(__file__).parents[1] / "fixtures" / "codegen").glob("*.py"))

REJECTED = {
    "import os": "import os",
    "import subprocess": "import subprocess",
    "from os import path": "from os import",
    "from . import x": "from . import",
    "open('/etc/passwd')": "open",
    "x = ().__class__": "双下划线",
    "eval('1')": "eval",
    "exec('x=1')": "exec",
    "f = getattr\nf(math, 'x')": "getattr",
    "globals()": "globals",
    "__import__('os')": "__import__",
    "'{0.__class__}'.format(1)": "双下划线",
    "from math import *": "import *",
    "class A: pass": "类",
    "x = (": "语法错误",
}


@pytest.mark.parametrize("source,keyword", REJECTED.items())
def test_恶意或越界代码被拒绝(source, keyword):
    with pytest.raises(ScriptRejected) as exc:
        check_source(source)
    assert keyword in str(exc.value)


def test_拒绝时带行号():
    with pytest.raises(ScriptRejected) as exc:
        check_source("a = 1\nb = 2\nopen('x')\n")
    assert exc.value.line == 3


@pytest.mark.parametrize("source", ["import math", "from FreeCAD import Vector", "import FreeCAD, Part", "x = math.sqrt(2)\nprint(x)"])
def test_白名单模块可以导入(source):
    check_source(source)


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
def test_已验证的建模代码通过检查(path):
    check_source(path.read_text(encoding="utf-8"))


def test_内置名里没有危险项():
    names = safe_builtins()
    for banned in ("open", "eval", "exec", "compile", "input", "breakpoint", "getattr", "globals"):
        assert banned not in names
    assert {"range", "len", "print", "isinstance", "float"} <= set(names)


def test_受限导入只放行白名单():
    imp = safe_builtins()["__import__"]
    assert imp("math").pi
    with pytest.raises(ImportError):
        imp("os")
    with pytest.raises(ImportError):
        imp("math", level=1)
