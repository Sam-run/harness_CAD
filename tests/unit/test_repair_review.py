"""预览自评与修复方案：路径核对、预览图读取、闸门语义，以及修复编排。

不访问节点和模型：模型调用用 monkeypatch 替换，节点读取用假函数替换。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.contracts import check_repair
from app.llm.agents import AgentResult, ImageInput
from app.services import node_review, repair_flow

DATA_ROOT = "/opt/freecad-node/data/freecad"


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------- 预览路径核对


@pytest.mark.parametrize(
    "path",
    [
        f"{DATA_ROOT}/models/previews/Turbo_iso.png",
        f"{DATA_ROOT}/models/previews/sub/Turbo_front.png",
    ],
)
def test_预览路径在数据根下且是png时通过(path: str) -> None:
    assert node_review.preview_path_ok(DATA_ROOT, path)


@pytest.mark.parametrize(
    "path",
    [
        None,
        42,
        f"{DATA_ROOT}/models/exports/Turbo.step",
        f"{DATA_ROOT}/models/previews/Turbo_iso.jpg",
        "/etc/passwd.png",
        f"{DATA_ROOT}/models/previews/../../../etc/shadow.png",
        f"{DATA_ROOT}/models/previewsX/Turbo.png",
    ],
)
def test_越界或非预览路径被拒绝(path: Any) -> None:
    assert not node_review.preview_path_ok(DATA_ROOT, path)


def test_读取预览图时跳过越界路径和非png内容() -> None:
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 32
    reads: list[str] = []

    async def read(path: str) -> bytes:
        reads.append(path)
        return png

    files = [
        {"view": "iso", "path": f"{DATA_ROOT}/models/previews/iso.png"},
        {"view": "front", "path": "/etc/passwd.png"},
        {"view": "side", "path": f"{DATA_ROOT}/models/previews/side.png"},
    ]

    def sniff(data: bytes) -> str | None:
        return "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else None

    images = run(node_review.load_preview_images(read, DATA_ROOT, files, sniff))

    assert [i.view for i in images] == ["iso", "side"]
    assert "/etc/passwd.png" not in reads


def test_预览图超过大小上限时跳过() -> None:
    big = b"\x89PNG\r\n\x1a\n" + b"0" * (node_review.MAX_PREVIEW_BYTES + 1)

    async def read(path: str) -> bytes:
        return big

    files = [{"view": "iso", "path": f"{DATA_ROOT}/models/previews/iso.png"}]
    images = run(node_review.load_preview_images(read, DATA_ROOT, files, lambda d: "image/png"))
    assert images == []


# ---------------------------------------------------------------- 闸门语义（与 lib/progress.js 的 reviewGate 对齐）


def review_of(matches: bool, *severities: str) -> dict[str, Any]:
    return {"matches": matches, "confidence": 0.9, "observations": [], "issues": [{"view": "iso", "severity": s, "description": "x"} for s in severities]}


def test_没有自评时闸门关闭() -> None:
    assert node_review.review_gate(None, None) == {"open": False, "status": "not_reviewed"}


def test_自评通过且没有严重问题时放行() -> None:
    assert node_review.review_gate(review_of(True, "minor"), None) == {"open": True, "status": "passed"}


def test_自评有严重问题时闸门关闭() -> None:
    gate = node_review.review_gate(review_of(False, "major"), None)
    assert gate == {"open": False, "status": "blocked"}


def test_用户接受后放行() -> None:
    assert node_review.review_gate(review_of(False, "major"), "accepted") == {"open": True, "status": "accepted"}


def test_没有自评结论时只有跳过才放行() -> None:
    """自评调用失败时没有结论：跳过放行；accepted 是接受自评发现的问题，没有自评就不放行。"""
    assert node_review.review_gate(None, "skipped") == {"open": True, "status": "skipped"}
    assert node_review.review_gate(None, "accepted") == {"open": False, "status": "not_reviewed"}


def test_用户跳过后放行() -> None:
    assert node_review.review_gate(review_of(False, "major"), "skipped") == {"open": True, "status": "skipped"}


def test_matches为真但有严重问题时不放行() -> None:
    gate = node_review.review_gate(review_of(True, "major"), None)
    assert gate["open"] is False


# ---------------------------------------------------------------- 修复编排


def plan_fixture() -> dict[str, Any]:
    return {
        "plan_id": "p1",
        "machine_type": "test",
        "units": "mm",
        "steps": [
            {"step_id": "S1", "tool": "cad_create_document", "arguments": {"document": "Turbo"}},
            {
                "step_id": "S2",
                "tool": "cad_create_primitive",
                "arguments": {
                    "document": "Turbo",
                    "component_name": "A",
                    "primitive_type": "cylinder",
                    "parameters": {"radius": 5, "height": 10},
                },
            },
        ],
    }


def failed_steps() -> list[dict[str, Any]]:
    return [
        {"index": 0, "tool": "cad_create_document", "state": "COMPLETED", "error": None},
        {"index": 1, "tool": "cad_create_primitive", "state": "FAILED", "error": "boom", "job_id": "fc-000000000001"},
    ]


def test_找到第一个失败步骤() -> None:
    assert repair_flow.find_failed_step(failed_steps())["index"] == 1
    assert repair_flow.find_failed_step([{"state": "COMPLETED"}]) is None


def test_修复次数到上限时拒绝() -> None:
    with pytest.raises(repair_flow.RepairLimit):
        run(
            repair_flow.propose(
                plan=plan_fixture(),
                steps=failed_steps(),
                request="做一个圆柱",
                repairs=node_review.MAX_REPAIRS,
                repair_log=[],
                log="",
                settings=None,
            )
        )


def test_没有失败步骤时拒绝() -> None:
    with pytest.raises(repair_flow.RepairRejected):
        run(
            repair_flow.propose(
                plan=plan_fixture(),
                steps=[{"index": 0, "state": "COMPLETED"}],
                request="做一个圆柱",
                repairs=0,
                repair_log=[],
                log="",
                settings=None,
            )
        )


def test_修复方案不能自动修复时不占用次数() -> None:
    assert repair_flow.consumes_repair({"can_auto_repair": True}) is True
    assert repair_flow.consumes_repair({"can_auto_repair": False}) is False


def test_预览之后模型又被修改时判为过期() -> None:
    steps = [
        {"index": 0, "tool": "cad_create_primitive", "state": "COMPLETED"},
        {"index": 1, "tool": "cad_render_preview", "state": "COMPLETED"},
        {"index": 2, "tool": "cad_modify_component", "state": "COMPLETED"},
    ]
    assert repair_flow.stale_render(steps, render_index=1) is True


def test_预览之后只有校验和导出时不算过期() -> None:
    steps = [
        {"index": 0, "tool": "cad_create_primitive", "state": "COMPLETED"},
        {"index": 1, "tool": "cad_render_preview", "state": "COMPLETED"},
        {"index": 2, "tool": "cad_validate", "state": "COMPLETED"},
        {"index": 3, "tool": "cad_export", "state": "COMPLETED"},
    ]
    assert repair_flow.stale_render(steps, render_index=1) is False


def test_未完成的后续步骤不算过期() -> None:
    steps = [
        {"index": 1, "tool": "cad_render_preview", "state": "COMPLETED"},
        {"index": 2, "tool": "cad_modify_component", "state": "CANCELLED"},
    ]
    assert repair_flow.stale_render(steps, render_index=1) is False

    with pytest.raises(repair_flow.RepairRejected):
        run(
            repair_flow.propose(
                plan=plan_fixture(),
                steps=[{"index": 0, "state": "COMPLETED"}],
                request="做一个圆柱",
                repairs=0,
                repair_log=[],
                log="",
                settings=None,
            )
        )


def fake_propose_returning(raw: dict[str, Any]) -> Any:
    """模拟真实的 propose_repair：模型原始输出先过 agent 内的 check_repair，返回规范化后的方案。

    规范化会补上 needs_user 和 reasons 字段，其中 reasons 不在 cad-repair.schema.json 里。
    """

    async def fake_propose(*, failed_step: dict[str, Any], document: str, **_: Any) -> AgentResult:
        checked = check_repair(raw, failed_step=failed_step, document=document)
        assert checked["errors"] == []
        return AgentResult(value=checked["repair"], warnings=(), attempts=1, input_tokens=0, output_tokens=0)

    return fake_propose


def test_修复方案通过校验后返回记录项(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = {
        "diagnosis": "参数不合法",
        "strategy": "parameter",
        "can_auto_repair": True,
        "needs_user": False,
        "actions": [],
        "retry_step": {
            "step_id": "S2",
            "arguments": {
                "document": "Turbo",
                "component_name": "A",
                "primitive_type": "cylinder",
                "parameters": {"radius": 5, "height": 12},
            },
        },
    }
    monkeypatch.setattr(repair_flow, "propose_repair", fake_propose_returning(raw))
    out = run(
        repair_flow.propose(
            plan=plan_fixture(),
            steps=failed_steps(),
            request="做一个圆柱",
            repairs=0,
            repair_log=[],
            log="",
            settings=None,
        )
    )
    assert out["step_id"] == "S2"
    assert out["entry"]["diagnosis"] == "参数不合法"
    assert out["entry"]["step_id"] == "S2"
    # 回归：agent 内已经校验并规范化过，propose 不能再按原始 schema 校验一次而拒绝多出的 reasons 字段
    assert len(out["repair"]["reasons"]) == 1
    assert out["repair"]["needs_user"] is True


def test_不能自动修复的方案也能返回(monkeypatch: pytest.MonkeyPatch) -> None:
    """截图里的场景：校验失败只能说明实体数量不符，没有可自动执行的修复，方案仍要原样交给用户。"""
    raw = {
        "diagnosis": "实体数量 10，期望 8，需要用户确认部件数量",
        "strategy": "none",
        "can_auto_repair": False,
        "needs_user": True,
        "user_question": "实体数量与计划不符，是否调整期望值？",
        "actions": [],
    }
    monkeypatch.setattr(repair_flow, "propose_repair", fake_propose_returning(raw))
    out = run(
        repair_flow.propose(
            plan=plan_fixture(),
            steps=failed_steps(),
            request="做一个圆柱",
            repairs=0,
            repair_log=[],
            log="",
            settings=None,
        )
    )
    assert out["repair"]["can_auto_repair"] is False
    assert out["repair"]["needs_user"] is True
    assert repair_flow.consumes_repair(out["repair"]) is False


def test_预览自评未通过校验时拒绝(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_review(**_: Any) -> AgentResult:
        # matches 为 true 却有 major 问题，两者矛盾
        value = {"matches": True, "confidence": 0.9, "observations": [], "issues": [{"view": "iso", "severity": "major", "description": "x"}]}
        return AgentResult(value=value, warnings=(), attempts=1, input_tokens=0, output_tokens=0)

    monkeypatch.setattr(repair_flow, "review_preview", fake_review)
    image = ImageInput(media_type="image/png", data=b"\x89PNG\r\n\x1a\n", view="iso")
    with pytest.raises(repair_flow.ReviewRejected):
        run(repair_flow.review(request="x", scene={"machine_type": "t", "components": [], "dimensions": []}, images=[image], settings=None))
