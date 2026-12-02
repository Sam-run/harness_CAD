"""任务队列：原子领取、结果落盘、路径穿越、崩溃恢复。"""
import json
import threading
import time

import pytest
from freecad_mcp.jobs import JobStore, JobStoreError


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "fc")


def test_提交后在队列里_状态为QUEUED(store):
    job = store.submit("cad_create_document", {"document": "F"})
    assert store.get(job["job_id"])["state"] == "QUEUED"


def test_领取_完成_全流程(store):
    job = store.submit("cad_create_document", {"document": "F"})
    claimed = store.claim()
    assert claimed["job_id"] == job["job_id"] and claimed["state"] == "RUNNING"
    assert store.get(job["job_id"])["state"] == "RUNNING"
    store.finish(claimed, ok=True, result={"path": "x"})
    got = store.get(job["job_id"])
    assert got["state"] == "COMPLETED" and got["result"] == {"path": "x"} and got["error"] is None
    assert store.claim() is None


def test_失败任务带明确错误_不带结果(store):
    job = store.submit("cad_validate", {"document": "F"})
    store.finish(store.claim(), ok=False, error="实体数 3 不等于期望的 1")
    got = store.get(job["job_id"])
    assert got["state"] == "FAILED" and got["result"] is None and "实体数" in got["error"]


def test_查询结果不回显参数(store):
    job = store.submit("cad_create_document", {"document": "F", "parameters": {"secret_like": 1}})
    assert "arguments" not in store.get(job["job_id"])


def test_结果文件保留入参供Node侧对应计划步骤_但查询接口不回显(store):
    args = {"document": "F", "component_name": "Hub"}
    job = store.submit("cad_validate", args)
    claimed = store.claim()
    store.finish(claimed, ok=True, result={"passed": True})
    on_disk = json.loads((store.root / "results" / f"{job['job_id']}.json").read_text(encoding="utf-8"))
    assert on_disk["arguments"] == args
    assert "arguments" not in store.get(job["job_id"])
    failed = store.submit("cad_validate", args)
    store.finish(store.claim(), ok=False, error="x")
    assert json.loads((store.root / "results" / f"{failed['job_id']}.json").read_text(encoding="utf-8"))["arguments"] == args


def test_两个执行器并发领取_每个任务只被领一次(store):
    ids = {store.submit("cad_validate", {"document": "F"})["job_id"] for _ in range(20)}
    got: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker():
        try:
            while (job := store.claim()) is not None:
                with lock:
                    got.append(job["job_id"])
        except BaseException as exc:  # noqa: BLE001 线程里的异常不会让 pytest 失败，必须自己收集（包括 SystemExit 等）
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    assert sorted(got) == sorted(ids) and len(got) == len(set(got))


@pytest.mark.parametrize("bad", ["../../etc/passwd", "fc-xyz", "", None, "fc-0123456789ab/../x", "FC-0123456789ab"])
def test_非法任务ID被拒绝(store, bad):
    with pytest.raises(JobStoreError):
        store.get(bad)


def test_不存在的任务(store):
    with pytest.raises(JobStoreError, match="没有找到"):
        store.get("fc-000000000000")


def test_损坏的记录给出明确错误(store):
    job = store.submit("cad_validate", {"document": "F"})
    (store.root / "queue" / f"{job['job_id']}.json").write_text("{坏的", encoding="utf-8")
    with pytest.raises(JobStoreError, match="损坏"):
        store.get(job["job_id"])


def test_执行器崩溃后超时的任务被标记失败_已有结果的不动(store):
    stuck = store.submit("cad_validate", {"document": "F"})
    store.claim()
    done = store.submit("cad_validate", {"document": "G"})
    claimed_done = store.claim()
    store.finish(claimed_done, ok=True, result={})
    (store.root / "running" / f"{done['job_id']}.json").write_text(json.dumps(claimed_done), encoding="utf-8")  # 模拟没清理干净
    for p in (store.root / "running").glob("*.json"):
        old = time.time() - 1000
        import os
        os.utime(p, (old, old))
    failed = store.requeue_stale(older_than_s=300)
    assert failed == [stuck["job_id"]]
    assert store.get(stuck["job_id"])["state"] == "FAILED"
    assert store.get(done["job_id"])["state"] == "COMPLETED"


def test_日志读取有长度上限(store):
    job = store.submit("cad_validate", {"document": "F"})
    store.log_path(job["job_id"]).write_text("x" * 10_000, encoding="utf-8")
    assert len(store.read_log(job["job_id"], max_chars=100)) < 200
    assert store.read_log("fc-000000000000") == ""
