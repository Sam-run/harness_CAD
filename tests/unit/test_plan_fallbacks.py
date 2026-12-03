"""plan_fallbacks 的单元测试：每次建模使用唯一的文档名，避免覆盖节点上已有的 FCStd。"""

from __future__ import annotations

import copy

from app.services.plan_fallbacks import with_unique_document


def _plan(name: str = "Turbo") -> dict:
    return {
        "steps": [
            {"step_id": "S1", "tool": "cad_create_document", "arguments": {"document": name}},
            {"step_id": "S2", "tool": "cad_create_primitive", "arguments": {"document": name, "component_name": "A"}},
            {"step_id": "S3", "tool": "cad_export", "arguments": {"document": name, "formats": ["FCStd"]}},
        ]
    }


def test_所有步骤使用同一个新文档名() -> None:
    out, name = with_unique_document(_plan())
    documents = {s["arguments"]["document"] for s in out["steps"]}
    assert documents == {name}


def test_新名字以原名开头并带随机后缀() -> None:
    _, name = with_unique_document(_plan("Turbo"))
    assert name.startswith("Turbo_")
    assert len(name) == len("Turbo_") + 8


def test_两次调用得到不同的名字() -> None:
    _, first = with_unique_document(_plan())
    _, second = with_unique_document(_plan())
    assert first != second


def test_原计划不被修改() -> None:
    plan = _plan("Turbo")
    snapshot = copy.deepcopy(plan)
    with_unique_document(plan)
    assert plan == snapshot


def test_原名不合法或缺失时使用默认名() -> None:
    _, name = with_unique_document({"steps": [{"tool": "cad_create_document", "arguments": {"document": "../bad"}}]})
    assert name.startswith("Model_")


def test_原名超长时截断到64字符以内() -> None:
    _, name = with_unique_document(_plan("A" * 60))
    assert len(name) <= 64
    assert name.endswith(tuple("0123456789abcdef"))
