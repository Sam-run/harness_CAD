"""版本相关的存储：COS 键布局、cad_versions 仓库、节点客户端 run_script、版本文件上传。全部用假对象，不连真实服务。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from app.db.pool import SCHEMA_PATH
from app.db.versions import VersionRepository
from app.sandbox.client import KIND_NOT_FOUND, KIND_SANDBOX, SandboxError
from app.services import node_jobs
from app.services.version_files import store_version_files
from app.storage.cos import CosStorage
from app.storage.errors import InvalidStorageInput
from app.storage.keys import validate_key, version_file_key, version_preview_key

SESSION = "sess-0123456789abcdef"
ROOT = "/opt/freecad-node/data/freecad"
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 20


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- 键布局


@pytest.mark.parametrize("ext", ["FCStd", "STEP", "STL", "GLB", "DXF"])
def test_版本文件键(ext):
    key = version_file_key(SESSION, 3, ext)
    assert key == f"sessions/{SESSION}/versions/3/model.{ext}"
    assert validate_key(key) == key


@pytest.mark.parametrize("view", ["iso", "front", "side", "top"])
def test_版本预览键(view):
    key = version_preview_key(SESSION, 12, view)
    assert key == f"sessions/{SESSION}/versions/12/preview_{view}.png"
    assert validate_key(key) == key


@pytest.mark.parametrize("bad", [0, -1, 1000000, "01", "1/2", "../1", "", None, True, 1.5])
def test_版本号不合法被拒绝(bad):
    with pytest.raises(InvalidStorageInput):
        version_file_key(SESSION, bad, "STEP")
    with pytest.raises(InvalidStorageInput):
        version_preview_key(SESSION, bad, "iso")


def test_版本键的扩展名和视角受限():
    with pytest.raises(InvalidStorageInput):
        version_file_key(SESSION, 1, "exe")
    with pytest.raises(InvalidStorageInput):
        version_preview_key(SESSION, 1, "left")
    with pytest.raises(InvalidStorageInput):
        version_file_key("sess-x", 1, "STEP")


@pytest.mark.parametrize(
    "bad",
    [
        f"sessions/{SESSION}/versions/0/model.STEP",
        f"sessions/{SESSION}/versions/1/model.exe",
        f"sessions/{SESSION}/versions/1/../model.STEP",
        f"sessions/{SESSION}/versions/1/preview_left.png",
        f"sessions/{SESSION}/versions/1/other.png",
        f"sessions/{SESSION}/versions/1/model.STEP/extra",
    ],
)
def test_validate_key_拒绝版本布局之外的键(bad):
    with pytest.raises(InvalidStorageInput):
        validate_key(bad)


# ---------------------------------------------------------------- 表结构


def test_schema_新增两张表且只追加():
    sql = SCHEMA_PATH.read_text(encoding="utf-8")
    for table in ("cad_versions", "turn_events"):
        assert f"CREATE TABLE IF NOT EXISTS {table} (" in sql
    assert "UNIQUE (session_id, version)" in sql
    assert "UNIQUE (turn_id, seq)" in sql
    assert "ON cad_versions (session_id) WHERE is_current" in sql
    assert "DROP " not in sql.upper()
    assert "DELETE " not in sql.upper()


# ---------------------------------------------------------------- 版本仓库


class _Tx:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        self.db.log.append(("tx", "BEGIN"))

    async def __aexit__(self, exc_type, exc, tb):
        self.db.log.append(("tx", "ROLLBACK" if exc_type else "COMMIT"))
        return False


class _Acq:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *a):
        return False


class FakeVersionDb:
    """用内存字典模拟 cad_versions 的几条语句，同时记录调用顺序。"""

    def __init__(self):
        self.log: list[tuple] = []
        self.rows: dict[int, dict[str, Any]] = {}

    def acquire(self):
        return _Acq(self)

    def transaction(self):
        return _Tx(self)

    async def execute(self, query, *args):
        self.log.append(("execute", query.strip(), args))
        if "SET is_current = false" in query:
            for row in self.rows.values():
                row["is_current"] = False
        return "OK"

    async def fetchval(self, query, *args):
        self.log.append(("fetchval", query.strip()[:30], args))
        return max(self.rows, default=0) + 1

    async def fetchrow(self, query, *args):
        self.log.append(("fetchrow", query.strip().split("\n")[0][:40], args))
        if "INSERT INTO cad_versions" in query:
            _, number, message_id, code, parts, changes, files, previews = args
            row = {
                "id": number, "session_id": args[0], "version": number, "message_id": message_id, "code": code,
                "parts": parts, "changes": changes, "files": files, "previews": previews, "is_current": True, "created_at": None,
            }
            self.rows[number] = row
            return row
        if "SET is_current = true" in query:
            self.rows[args[1]]["is_current"] = True
            return self.rows[args[1]]
        if "SET files" in query:
            row = self.rows.get(args[1])
            if row is not None:
                row.update(files=args[2], previews=args[3])
            return row
        if "AND is_current" in query:
            return next((r for r in self.rows.values() if r["is_current"]), None)
        return self.rows.get(args[1])

    async def fetch(self, query, *args):
        self.log.append(("fetch", query.strip()[:30], args))
        return [self.rows[k] for k in sorted(self.rows)]


def test_create_版本号递增且只有一个当前版本():
    db = FakeVersionDb()
    repo = VersionRepository(db)
    v1 = run(repo.create(SESSION, code="a", parts={"A": 1}, changes={}))
    v2 = run(repo.create(SESSION, code="b", parts={"A": 2}, changes={"added": ["B"]}, message_id=7))
    assert (v1["version"], v2["version"]) == (1, 2)
    assert v2["parts"] == {"A": 2} and v2["changes"] == {"added": ["B"]} and v2["message_id"] == 7
    assert [r["is_current"] for r in db.rows.values()] == [False, True]


def test_create_先锁会话行再取版本号():
    db = FakeVersionDb()
    run(VersionRepository(db).create(SESSION, code="a", parts={}, changes={}))
    assert db.log[0] == ("tx", "BEGIN") and db.log[-1] == ("tx", "COMMIT")
    assert db.log[1][0] == "execute" and "FROM sessions" in db.log[1][1] and "FOR UPDATE" in db.log[1][1]
    assert db.log[2][0] == "fetchval"  # 锁住会话行之后才取版本号


def test_set_files_写回键():
    db = FakeVersionDb()
    repo = VersionRepository(db)
    run(repo.create(SESSION, code="a", parts={}, changes={}))
    got = run(repo.set_files(SESSION, 1, {"STEP": "k1"}, {"iso": "k2"}))
    assert got["files"] == {"STEP": "k1"} and got["previews"] == {"iso": "k2"}
    assert run(repo.set_files(SESSION, 9, {}, {})) is None


def test_set_current_回退到旧版本():
    db = FakeVersionDb()
    repo = VersionRepository(db)
    run(repo.create(SESSION, code="a", parts={}, changes={}))
    run(repo.create(SESSION, code="b", parts={}, changes={}))
    got = run(repo.set_current(SESSION, 1))
    assert got["version"] == 1 and got["code"] == "a"
    assert [r["is_current"] for r in db.rows.values()] == [True, False]


def test_set_current_版本不存在时不改当前():
    db = FakeVersionDb()
    repo = VersionRepository(db)
    run(repo.create(SESSION, code="a", parts={}, changes={}))
    assert run(repo.set_current(SESSION, 5)) is None
    assert db.rows[1]["is_current"] is True


def test_get_current_list():
    db = FakeVersionDb()
    repo = VersionRepository(db)
    run(repo.create(SESSION, code="a", parts={}, changes={}))
    run(repo.create(SESSION, code="b", parts={}, changes={}))
    assert run(repo.current(SESSION))["version"] == 2
    assert run(repo.get(SESSION, 1))["code"] == "a"
    assert run(repo.get(SESSION, 9)) is None
    assert [v["version"] for v in run(repo.list(SESSION))] == [1, 2]


# ---------------------------------------------------------------- 节点客户端 run_script


class FakeNode:
    """假 SSH 客户端：write 把任务记下来，read 按脚本返回结果文件或产物，run 返回空队列。"""

    def __init__(self, *, result: dict | None = None, files: dict[str, bytes] | None = None, pending_polls: int = 0, read_errors: list[SandboxError] | None = None):
        self.written: list[tuple[str, dict]] = []
        self.result = result
        self.files = files or {}
        self.pending_polls = pending_polls
        self.read_errors = list(read_errors or [])

    async def write(self, ref, path, data):
        self.written.append((path, json.loads(data)))

    async def run(self, ref, cmd, *, timeout_s):
        from app.sandbox.client import CommandResult

        return CommandResult(0, "", "")

    async def read(self, ref, path):
        if path.endswith(".json") and "/results/" in path:
            if self.read_errors:
                raise self.read_errors.pop(0)
            if self.pending_polls > 0:
                self.pending_polls -= 1
                raise SandboxError("nf", kind=KIND_NOT_FOUND)
            if self.result is None:
                raise SandboxError("nf", kind=KIND_NOT_FOUND)
            return json.dumps(self.result).encode()
        if path in self.files:
            return self.files[path]
        raise SandboxError("nf", kind=KIND_NOT_FOUND)


def completed(result: dict) -> dict:
    return {"state": "COMPLETED", "result": result, "error": None}


def call(node, **kw):
    kw.setdefault("poll_interval_s", 0.001)
    return run(node_jobs.run_script(node, ROOT, "part('A', box(1,1,1))", "v1", **kw))


def test_run_script_提交任务并返回结果():
    node = FakeNode(result=completed({"ok": True, "parts": {"A": {}}}))
    out = call(node, views=("front",), ref_mask_png_b64="QUJD")
    assert out == {"ok": True, "parts": {"A": {}}}
    path, job = node.written[0]
    assert path.startswith(f"{ROOT}/jobs/queue/fc-") and job["tool"] == "cad_run_script"
    assert job["arguments"] == {"code": "part('A', box(1,1,1))", "document": "v1", "views": ["front"], "ref_mask_png": "QUJD"}


def test_run_script_模型代码报错也是正常返回():
    node = FakeNode(result=completed({"ok": False, "error": {"type": "ValueError", "message": "boom"}}))
    assert call(node)["ok"] is False


def test_run_script_排队中会继续轮询():
    node = FakeNode(result=completed({"ok": True}), pending_polls=3)
    assert call(node) == {"ok": True}


def test_run_script_节点任务失败抛_ScriptRunFailed():
    node = FakeNode(result={"state": "FAILED", "error": "任务执行超过 120 秒，已终止", "result": None})
    with pytest.raises(node_jobs.ScriptRunFailed, match="超过 120 秒"):
        call(node)


def test_run_script_被取消():
    node = FakeNode(result={"state": "CANCELLED", "result": None})
    with pytest.raises(node_jobs.ScriptRunFailed, match="取消"):
        call(node)


def test_run_script_等待超时():
    node = FakeNode(result=None)
    with pytest.raises(node_jobs.ScriptRunFailed, match="超时"):
        call(node, max_wait_s=0.02)


def test_run_script_偶发传输错误会重试_持续失败才抛出():
    ok = FakeNode(result=completed({"ok": True}), read_errors=[SandboxError("x", kind=KIND_SANDBOX)] * 2)
    assert call(ok) == {"ok": True}
    bad = FakeNode(result=completed({"ok": True}), read_errors=[SandboxError("x", kind=KIND_SANDBOX)] * 9)
    with pytest.raises(SandboxError):
        call(bad)


def test_run_script_非瞬时错误直接抛出():
    node = FakeNode(result=completed({}), read_errors=[SandboxError("x", kind="auth")])
    with pytest.raises(SandboxError):
        call(node)


def test_run_script_目录名不合法不提交():
    node = FakeNode()
    with pytest.raises(ValueError):
        run(node_jobs.run_script(node, ROOT, "x", "../v1"))
    assert node.written == []


def test_run_script_报告排队位置():
    node = FakeNode(result=completed({"ok": True}))
    seen: list[Any] = []
    call(node, on_queue=seen.append)
    assert seen[-1] is None


# ---------------------------------------------------------------- 读回产物并存 COS


def files_for(document: str, **names: bytes) -> dict[str, bytes]:
    return {f"{ROOT}/models/{document}/{name}": data for name, data in names.items()}


def test_fetch_script_files_只读导出成功的格式():
    node = FakeNode(files=files_for("v1", **{"model.step": b"S", "model.glb": b"G", "model.stl": b"L", "preview_front.png": PNG, "preview_iso.png": b"not png"}))
    result = {"exports": {"FCStd": {"ok": False}, "STEP": {"ok": True}, "STL": {"ok": False}, "GLB": {"ok": True}}}
    models, previews = run(node_jobs.fetch_script_files(node, ROOT, "v1", result))
    assert models == {"STEP": b"S", "GLB": b"G"}
    assert set(previews) == {"front"}  # iso 不是 PNG，跳过


def test_fetch_script_files_读平面_dxf():
    node = FakeNode(files=files_for("v1", **{"model.step": b"S", "model.dxf": b"D"}))
    result = {"exports": {"STEP": {"ok": True}, "DXF": {"ok": True}}}
    models, _ = run(node_jobs.fetch_script_files(node, ROOT, "v1", result))
    assert models == {"STEP": b"S", "DXF": b"D"}
    # 导出失败的不读：立式模型没有这项，失败的也不该把残缺文件存进版本
    node = FakeNode(files=files_for("v1", **{"model.dxf": b"D"}))
    models, _ = run(node_jobs.fetch_script_files(node, ROOT, "v1", {"exports": {"DXF": {"ok": False}}}))
    assert models == {}


def test_fetch_script_files_缺文件跳过_目录名校验():
    node = FakeNode()
    models, previews = run(node_jobs.fetch_script_files(node, ROOT, "v1", {"exports": {"STEP": {"ok": True}}}))
    assert models == {} and previews == {}
    with pytest.raises(ValueError):
        run(node_jobs.fetch_script_files(node, ROOT, "a/b", {}))


def test_fetch_script_files_过大文件跳过():
    node = FakeNode(files=files_for("v1", **{"model.step": b"x" * 10}))
    models, _ = run(node_jobs.fetch_script_files(node, ROOT, "v1", {"exports": {"STEP": {"ok": True}}}, max_bytes=5))
    assert models == {}


def test_fetch_script_files_只读预览时不读模型文件():
    class RecordingNode(FakeNode):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.reads: list[str] = []

        async def read(self, ref, path):
            self.reads.append(path)
            return await super().read(ref, path)

    node = RecordingNode(files=files_for("v1", **{"model.step": b"S", "model.glb": b"G", "preview_front.png": PNG, "preview_iso.png": PNG}))
    result = {"exports": {"STEP": {"ok": True}, "GLB": {"ok": True}}}
    models, previews = run(node_jobs.fetch_script_files(node, ROOT, "v1", result, with_models=False))
    assert models == {} and set(previews) == {"front", "iso"}
    assert all("/preview_" in p for p in node.reads), node.reads  # 一个模型文件都没读
    # 默认行为不变：模型文件照常读回
    models, _ = run(node_jobs.fetch_script_files(node, ROOT, "v1", result))
    assert models == {"STEP": b"S", "GLB": b"G"}


def test_store_version_files_按布局上传():
    from tests.unit.test_storage import FakeCos
    fake = FakeCos()
    storage = CosStorage(client=fake, bucket="b-1250000000")
    files, shots = run(store_version_files(storage, SESSION, 2, {"STEP": b"S", "GLB": b"G"}, {"iso": PNG}))
    assert files == {"STEP": f"sessions/{SESSION}/versions/2/model.STEP", "GLB": f"sessions/{SESSION}/versions/2/model.GLB"}
    assert shots == {"iso": f"sessions/{SESSION}/versions/2/preview_iso.png"}
    assert fake.objects[files["STEP"]] == b"S"
    assert {c["ContentType"] for c in fake.put_calls} == {"application/octet-stream", "model/gltf-binary", "image/png"}


def test_store_version_files_版本号不合法时抛异常():
    from tests.unit.test_storage import FakeCos
    storage = CosStorage(client=FakeCos(), bucket="b-1250000000")
    with pytest.raises(InvalidStorageInput):
        run(store_version_files(storage, SESSION, 0, {"STEP": b"S"}, {}))


# ---------------------------------------------------------------- 节点客户端 measure_image


def test_measure_image_提交任务并返回结果():
    node = FakeNode(result=completed({"ok": True, "measurement": {"overall": {"height": 100.0}}}))
    out = run(node_jobs.measure_image(node, ROOT, b"PNGDATA", poll_interval_s=0.001))
    assert out["ok"] is True
    path, job = node.written[0]
    assert path.startswith(f"{ROOT}/jobs/queue/fc-") and job["tool"] == "cad_measure_image"
    assert job["arguments"] == {"image": "UE5HREFUQQ=="}  # base64("PNGDATA")


def test_measure_image_图太大不提交():
    node = FakeNode(result=completed({"ok": True}))
    out = run(node_jobs.measure_image(node, ROOT, b"x" * (node_jobs.MEASURE_MAX_IMAGE_BYTES + 1), poll_interval_s=0.001))
    assert out["ok"] is False and "不量图" in out["reason"]
    assert node.written == []


def test_measure_image_节点不认识这个工具时抛_ScriptRunFailed():
    # 节点代码还没更新时，runner 会把 cad_measure_image 当未知工具，任务失败
    node = FakeNode(result={"state": "FAILED", "error": "未知的工具：cad_measure_image", "result": None})
    with pytest.raises(node_jobs.ScriptRunFailed, match="未知的工具"):
        run(node_jobs.measure_image(node, ROOT, b"x", poll_interval_s=0.001))


def test_measure_image_排队超时抛_ScriptRunFailed():
    node = FakeNode(result=None)  # 一直读不到结果
    with pytest.raises(node_jobs.ScriptRunFailed, match="超时"):
        run(node_jobs.measure_image(node, ROOT, b"x", poll_interval_s=0.001, max_wait_s=0.02))
