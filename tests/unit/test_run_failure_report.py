"""建模运行失败时上报 CLS：页面不再显示报错，排查靠 model_run_failed 事件。全部用假对象，不连节点和 CLS。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.agent import service
from app.agent.service import NodeBackend
from app.agent.tools import ModelCodeFailed
from app.services import node_jobs


class FakeReporter:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def emit(self, event: str, **fields: Any) -> None:
        self.events.append((event, fields))


@pytest.fixture
def reporter(monkeypatch: pytest.MonkeyPatch) -> FakeReporter:
    fake = FakeReporter()
    monkeypatch.setattr(service.cls_log, "_reporter", fake)
    return fake


def make_backend() -> NodeBackend:
    return NodeBackend(client=None, data_root="/data", storage=None, versions=None, session_id="s1", turn_id="turn-12345678")  # type: ignore[arg-type]


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def patch_run_script(monkeypatch: pytest.MonkeyPatch, result: Any) -> None:
    async def fake(*args: Any, **kwargs: Any) -> Any:
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(node_jobs, "run_script", fake)


def test_代码报错_上报错误类型_行号_源码_和完整代码(monkeypatch: pytest.MonkeyPatch, reporter: FakeReporter) -> None:
    err = {"type": "NameError", "message": "name 'foo' is not defined", "where": {"line": 3, "source": "foo()"}, "hint": "用 box()"}
    patch_run_script(monkeypatch, {"ok": False, "error": err, "stdout": "打印内容"})
    outcome = run(make_backend().run("a = 1\nb = 2\nfoo()", 2))
    assert outcome.result["ok"] is False  # 仍然返回给模型，让它继续修
    [(name, fields)] = reporter.events
    assert name == "model_run_failed"
    assert fields["session_id"] == "s1" and fields["turn_id"] == "turn-12345678" and fields["run_index"] == 2
    assert fields["error_type"] == "NameError"
    assert fields["error_message"] == "name 'foo' is not defined"
    assert fields["where"] == {"line": 3, "source": "foo()"}
    assert fields["hint"] == "用 box()"
    assert fields["stdout"] == "打印内容"
    assert fields["code"] == "a = 1\nb = 2\nfoo()"


def test_静态拒绝也上报(monkeypatch: pytest.MonkeyPatch, reporter: FakeReporter) -> None:
    patch_run_script(monkeypatch, {"ok": False, "error": {"type": "ScriptRejected", "message": "不允许 import os", "where": None}})
    run(make_backend().run("import os", 1))
    [(name, fields)] = reporter.events
    assert name == "model_run_failed" and fields["error_type"] == "ScriptRejected"
    assert "where" not in fields  # 空值不上报


def test_节点任务失败_上报并仍然抛_ModelCodeFailed(monkeypatch: pytest.MonkeyPatch, reporter: FakeReporter) -> None:
    patch_run_script(monkeypatch, node_jobs.ScriptRunFailed("建模超时"))
    with pytest.raises(ModelCodeFailed):
        run(make_backend().run("a = 1", 1))
    [(name, fields)] = reporter.events
    assert name == "model_run_failed"
    assert fields["error_type"] == "NodeError" and fields["error_message"] == "建模超时" and fields["code"] == "a = 1"


def test_没配置_CLS_时失败路径照常工作(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service.cls_log, "_reporter", None)
    patch_run_script(monkeypatch, {"ok": False, "error": {"type": "NameError", "message": "x"}})
    assert run(make_backend().run("x", 1)).result["ok"] is False
