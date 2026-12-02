"""批量提交：入队顺序、失败后取消同批后续步骤、提交前整批校验。队列部分不需要 FreeCAD。"""
import json

import pytest
from freecad_mcp.jobs import JobStore


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "fc")


def _steps(n):
    return [("cad_validate", {"document": "D", "i": i}) for i in range(n)]


def test_批量提交_按顺序领取_即使提交时间相同(store):
    store.submit_batch(_steps(40))
    got = []
    while (job := store.claim()) is not None:
        got.append(job["arguments"]["i"])
        store.finish(job, ok=True, result={})
    assert got == list(range(40))


def test_提交时间严格递增(store):
    times = [store.submit("cad_validate", {"document": "D"})["submitted_at"] for _ in range(200)]
    assert times == sorted(set(times))


def test_批内失败_取消后面排队的_已完成的不动(store):
    batch_id, jobs = store.submit_batch(_steps(5))
    first = store.claim()
    store.finish(first, ok=True, result={})
    second = store.claim()
    store.finish(second, ok=False, error="boom")
    cancelled = store.cancel_batch(batch_id, "第 2 步失败")
    assert cancelled == [j["job_id"] for j in jobs[2:]]
    assert store.get(jobs[0]["job_id"])["state"] == "COMPLETED"
    assert store.get(jobs[1]["job_id"])["state"] == "FAILED"
    c = store.get(jobs[3]["job_id"])
    assert c["state"] == "CANCELLED" and c["error"] == "第 2 步失败" and c["result"] is None
    assert store.claim() is None  # 队列里没有残留
    assert not list((store.root / "running").glob("fc-*.json"))  # running 里也没有残留


def test_取消只影响同一批(store):
    a, _ = store.submit_batch(_steps(3))
    _b, jobs_b = store.submit_batch(_steps(3))
    other = store.submit("cad_validate", {"document": "D"})
    assert len(store.cancel_batch(a, "x")) == 3
    assert store.get(other["job_id"])["state"] == "QUEUED"
    assert all(store.get(j["job_id"])["state"] == "QUEUED" for j in jobs_b)


def test_取消非法批次ID什么也不做(store):
    store.submit_batch(_steps(2))
    assert store.cancel_batch("../../etc", "x") == []
    assert store.cancel_batch("batch-zzzzzzzz", "x") == []
    assert store.claim() is not None


def test_记录里保留批次信息_Node侧可以看到(store):
    batch_id, _jobs = store.submit_batch(_steps(2))
    job = store.claim()
    store.finish(job, ok=True, result={})
    on_disk = json.loads((store.root / "results" / f"{job['job_id']}.json").read_text(encoding="utf-8"))
    assert on_disk["batch"] == {"id": batch_id, "index": 0, "size": 2}


def test_MCP入口_整批提交前逐项校验_有一项不合格就整批不入队(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path

    monkeypatch.setenv("AICAD_DATA_DIR", str(tmp_path / "data"))
    root = Path(__file__).resolve().parents[2] / "mcp" / "freecad-mcp"
    spec = importlib.util.spec_from_file_location("srv_batch", root / "server.py")
    srv = importlib.util.module_from_spec(spec)
    import sys

    sys.path.insert(0, str(root))
    spec.loader.exec_module(srv)
    good = {"tool": "cad_create_document", "arguments": {"document": "X"}}
    bad = {"tool": "cad_create_primitive", "arguments": {"document": "X", "component_name": "A", "primitive_type": "cylinder", "parameters": {"radius": -1, "height": 1}}}
    r = json.loads(srv.cad_run_steps([good, bad]))
    assert r["ok"] is False and "第 2 步" in r["error"] and "整批都没有提交" in r["error"]
    assert not list((tmp_path / "data" / "jobs" / "queue").glob("fc-*.json"))
    nested = json.loads(srv.cad_run_steps([{"tool": "cad_run_steps", "arguments": {}}]))
    assert nested["ok"] is False
    ok = json.loads(srv.cad_run_steps([good, {"tool": "cad_create_linear_pattern", "arguments": {"document": "X", "source_component": "A", "count": 3, "spacing_mm": 10}}]))
    assert ok["ok"] is True and [j["tool"] for j in ok["jobs"]] == ["cad_create_document", "cad_create_linear_pattern"]
    assert len(list((tmp_path / "data" / "jobs" / "queue").glob("fc-*.json"))) == 2
    too_many = json.loads(srv.cad_run_steps([good] * 61))
    assert too_many["ok"] is False and "最多 60" in too_many["error"]
