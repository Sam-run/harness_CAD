"""对话式建模接口（app/api/agent_chat.py）：SSE、重放与续传、互斥、取消、版本接口、文件下载。

全部用假对象：内存数据库、内存 COS、假模型（FunctionModel）、假节点客户端。不访问网络。
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

import app.main as app_main
from app.agent import service as agent_service
from app.api import agent_chat
from app.config import Settings
from app.main import create_app
from app.sandbox.client import SandboxError
from app.services import node_jobs
from app.storage.errors import ObjectNotFound

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
SESSION_RE = re.compile(r"^sess-[0-9a-f]{16}$")


def part(lo, hi, volume):
    return {"min": list(lo), "max": list(hi), "volume_mm3": volume, "size": [hi[i] - lo[i] for i in range(3)], "solids": 1}


def good_result(volume: float = 2000.0) -> dict[str, Any]:
    parts = {"Body": part((0, 0, 0), (20, 10, 10), volume)}
    return {
        "ok": True, "parts": parts, "stdout": "", "elapsed_s": 5.0,
        "connectivity": {"groups": [["Body"]], "isolated": []},
        "exports": {k: {"ok": True} for k in ("FCStd", "STEP", "STL", "GLB", "DXF")},
    }


# ---------------------------------------------------------------- 假对象


class Tx:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return None

    async def __aexit__(self, *a):
        return False


class Acq:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *a):
        return False


class FakeDb:
    """按 SQL 片段分派的内存库：会话、消息、附件、对话状态、版本、轮次事件。"""

    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.messages: list[dict[str, Any]] = []
        self.attachments: dict[str, dict[str, Any]] = {}
        self.chat: dict[str, str] = {}
        self.versions: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.fail_events = False
        self._mid = 0

    def acquire(self):
        return Acq(self)

    def transaction(self):
        return Tx(self)

    @staticmethod
    def _pub(row):
        return {k: v for k, v in row.items() if k != "owner_id"}

    def _vers(self, sid):
        return [v for v in self.versions if v["session_id"] == sid]

    async def fetchval(self, query, *args):
        if "UPDATE sessions SET deleted_at" in query:
            return None
        if "MAX(version)" in query:
            return max((v["version"] for v in self._vers(args[0])), default=0) + 1
        raise AssertionError(f"未处理的 fetchval：{query[:60]}")

    async def fetchrow(self, query, *args):
        if "INSERT INTO sessions" in query:
            sid, owner, title, tool = args
            row = {"id": sid, "owner_id": owner, "title": title, "sandbox_id": None, "sandbox_tool": tool, "sandbox_state": None, "created_at": NOW, "deleted_at": None}
            self.sessions[sid] = row
            return self._pub(row)
        if "FROM sessions WHERE id = $1 AND owner_id = $2" in query:
            row = self.sessions.get(args[0])
            return self._pub(row) if row and row["owner_id"] == args[1] else None
        if "INSERT INTO messages" in query:
            sid, role, content, tool_calls, att = args
            self._mid += 1
            row = {"id": self._mid, "session_id": sid, "role": role, "content": content, "tool_calls": tool_calls, "attachment_ids": json.loads(att) if att else None, "created_at": NOW}
            self.messages.append(row)
            return dict(row)
        if "FROM chat_states" in query:
            text = self.chat.get(args[0])
            return None if text is None else {"history": text, "waiting_call_ids": "[]", "waiting_questions": "[]"}
        if "INSERT INTO cad_versions" in query:
            sid, number, mid, code, parts, changes, files, previews = args
            row = {"id": len(self.versions) + 1, "session_id": sid, "version": number, "message_id": mid, "code": code, "parts": parts, "changes": changes, "files": files, "previews": previews, "is_current": True, "created_at": NOW}
            self.versions.append(row)
            return dict(row)
        if "UPDATE cad_versions SET files" in query:
            row = next((v for v in self._vers(args[0]) if v["version"] == args[1]), None)
            if row:
                row.update(files=args[2], previews=args[3])
            return dict(row) if row else None
        if "UPDATE cad_versions SET is_current = true" in query:
            row = next(v for v in self._vers(args[0]) if v["version"] == args[1])
            row["is_current"] = True
            return dict(row)
        if "FROM cad_versions" in query and "AND is_current" in query:
            row = next((v for v in self._vers(args[0]) if v["is_current"]), None)
            return dict(row) if row else None
        if "FROM cad_versions" in query:
            row = next((v for v in self._vers(args[0]) if v["version"] == args[1]), None)
            return dict(row) if row else None
        if "FROM turn_events" in query and "ORDER BY id DESC" in query:
            rows = [e for e in self.events if e["session_id"] == args[0]]
            return {"turn_id": rows[-1]["turn_id"]} if rows else None
        raise AssertionError(f"未处理的 fetchrow：{query[:70]}")

    async def fetch(self, query, *args):
        if "FROM sessions" in query and "deleted_at IS NULL" in query:
            return [self._pub(r) for r in self.sessions.values() if r["deleted_at"] is None and r["owner_id"] == args[0]]
        if "FROM messages" in query:
            return [dict(m) for m in self.messages if m["session_id"] == args[0]]
        if "FROM async_tasks" in query:
            return []
        if "FROM cad_versions" in query:
            return [dict(v) for v in sorted(self._vers(args[0]), key=lambda v: v["version"])]
        if "DISTINCT turn_id" in query:
            return [{"turn_id": t} for t in {e["turn_id"] for e in self.events if e["session_id"] == args[0]}]
        if "SELECT turn_id, event FROM turn_events" in query:
            return [{"turn_id": e["turn_id"], "event": e["event"]} for e in self.events if e["session_id"] == args[0]]
        if "seq > $2" in query:
            return [{"seq": e["seq"], "event": e["event"]} for e in sorted(self.events, key=lambda e: e["seq"]) if e["turn_id"] == args[0] and e["seq"] > args[1]]
        if "HAVING NOT bool_or" in query:
            out = []
            for tid in {e["turn_id"] for e in self.events}:
                evs = [e for e in self.events if e["turn_id"] == tid]
                if not any(json.loads(e["event"])["type"] in ("done", "error") for e in evs):
                    out.append({"session_id": evs[0]["session_id"], "turn_id": tid, "last_seq": max(e["seq"] for e in evs)})
            return out
        raise AssertionError(f"未处理的 fetch：{query[:70]}")

    async def execute(self, query, *args):
        if "INSERT INTO attachments" in query:
            self.attachments.setdefault(args[0], {"id": args[0]})
            return "OK"
        if "INSERT INTO chat_states" in query:
            self.chat[args[0]] = args[1]
            return "OK"
        if "INSERT INTO turn_events" in query:
            if self.fail_events:
                raise RuntimeError("db down postgresql://secret")
            self.events.append({"session_id": args[0], "turn_id": args[1], "seq": args[2], "event": args[3]})
            return "OK"
        if "UPDATE async_tasks" in query:
            return "UPDATE 0"
        if "SET is_current = false" in query:
            for v in self._vers(args[0]):
                v["is_current"] = False
            return "OK"
        if "UPDATE cad_versions SET message_id" in query:
            for v in self._vers(args[0]):
                if v["version"] in args[1]:
                    v["message_id"] = args[2]
            return "OK"
        if "FROM sessions WHERE id = $1 FOR UPDATE" in query:
            return "OK"
        raise AssertionError(f"未处理的 execute：{query[:70]}")

    async def close(self):
        pass


class FakeStorage:
    def __init__(self):
        self.objects: dict[str, tuple[bytes, str]] = {}

    def exists(self, key):
        return key in self.objects

    def put_bytes(self, key, data, content_type):
        self.objects[key] = (bytes(data), content_type)

    def get_bytes(self, key):
        if key not in self.objects:
            raise ObjectNotFound("x")
        return self.objects[key][0]


class FakeNode:
    """代替 node_jobs 的三个函数：run_script、fetch_script_files。results 是按运行顺序的脚本。"""

    def __init__(self):
        self.results: list[Any] = []
        self.calls: list[str] = []
        self.delay = 0.0

    async def run_script(self, client, data_root, code, document, views=("front", "iso"), **kw):
        self.calls.append(code)
        if self.delay:
            await asyncio.sleep(self.delay)
        item = self.results.pop(0) if self.results else good_result()
        if isinstance(item, Exception):
            raise item
        return item

    async def fetch_script_files(self, client, data_root, document, result, **kw):
        return {"STEP": b"STEPDATA", "GLB": b"GLBDATA", "FCStd": b"FCDATA", "STL": b"STLDATA", "DXF": b"DXFDATA"}, {"front": PNG, "iso": PNG}


def scripted_model(script: list[Any], gate: threading.Event | None = None) -> FunctionModel:
    state = {"i": 0}

    async def stream(messages, info):
        item = script[min(state["i"], len(script) - 1)]
        state["i"] += 1
        if gate is not None and state["i"] == 2:
            while not gate.is_set():
                await asyncio.sleep(0.01)
        if isinstance(item, tuple):
            yield {0: DeltaToolCall(name="run_freecad", json_args=json.dumps({"code": item[1]}), tool_call_id=f"c{state['i']}")}
        else:
            yield item

    return FunctionModel(stream_function=stream)


class Harness:
    def __init__(self, monkeypatch: pytest.MonkeyPatch):
        self.db = FakeDb()
        self.storage = FakeStorage()
        self.node = FakeNode()
        self.model: FunctionModel = scripted_model(["好的"])
        monkeypatch.setattr(app_main, "apply_schema", lambda pool: asyncio.sleep(0))
        monkeypatch.setattr(node_jobs, "run_script", self.node.run_script)
        monkeypatch.setattr(node_jobs, "fetch_script_files", self.node.fetch_script_files)

        @asynccontextmanager
        async def fake_model(*, timeout_s, settings):
            yield self.model

        monkeypatch.setattr(agent_service, "kimi_model", fake_model)
        settings = Settings.model_construct(
            llm_base_url="https://kimi.example.invalid/v1", llm_model="m", llm_api_key=SecretStr("sk-fake"),
            database_url=SecretStr("postgresql://u:p@h/d"), freecad_node_host="node.test", freecad_node_key_path="/k",
            freecad_node_known_hosts="/h", freecad_node_user="root",
        )

        async def pool_factory(dsn):
            return self.db

        self.app = create_app(settings, pool_factory=pool_factory, storage_factory=lambda: self.storage)
        self.client = TestClient(self.app)

    def session(self) -> str:
        r = self.client.post("/api/sessions", json={"title": "t"})
        assert r.status_code == 201
        return r.json()["id"]

    def upload(self, sid: str, data: bytes = PNG) -> str:
        r = self.client.post(f"/api/sessions/{sid}/attachments", content=data, headers={"Content-Type": "image/png"})
        assert r.status_code == 201, r.text
        return r.json()["id"]


@pytest.fixture
def h(monkeypatch) -> Iterator[Harness]:
    harness = Harness(monkeypatch)
    with harness.client:
        yield harness


def parse_sse(text: str) -> list[dict[str, Any]]:
    """把 SSE 文本解析成 [{id, event, data}]，忽略注释行和 retry。"""
    out = []
    for block in text.split("\n\n"):
        item: dict[str, Any] = {}
        for line in block.split("\n"):
            if line.startswith("id: "):
                item["id"] = int(line[4:])
            elif line.startswith("event: "):
                item["event"] = line[7:]
            elif line.startswith("data: "):
                item["data"] = json.loads(line[6:])
        if "event" in item:
            out.append(item)
    return out


def send(h: Harness, sid: str, text: str = "做一个盒子", attachments: list[str] | None = None, **kw):
    return h.client.post(f"/api/sessions/{sid}/messages", json={"text": text, "attachment_ids": attachments or []}, **kw)


# ---------------------------------------------------------------- 发消息与事件流


def test_发消息_返回_SSE_事件流_并落版本和消息(h):
    sid = h.session()
    aid = h.upload(sid)
    h.model = scripted_model([("tool", "part('Body', box(20,10,10))"), "建好了"])
    r = send(h, sid, "", [aid])
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"] == "no-cache" and r.headers["x-accel-buffering"] == "no"
    items = parse_sse(r.text)
    assert [i["event"] for i in items] == ["tool_start", "tool_result", "version", "text", "done"]
    assert [i["id"] for i in items] == [1, 2, 3, 4, 5]
    assert items[2]["data"]["version"] == 1 and items[2]["data"]["files"] == ["DXF", "FCStd", "GLB", "STEP", "STL"]
    assert items[4]["data"]["message_id"] == h.db.messages[-1]["id"]
    roles = [(m["role"], m["content"], m["attachment_ids"]) for m in h.db.messages]
    assert roles == [("user", "", [aid]), ("assistant", "建好了", None)]
    assert len(h.db.versions) == 1 and h.db.versions[0]["message_id"] == h.db.messages[-1]["id"]
    keys = [k for k in h.storage.objects if "/versions/" in k]
    assert len(keys) == 7 and all(k.startswith(f"sessions/{sid}/versions/1/") for k in keys)  # 5 种格式 + 2 张预览
    assert len(h.db.events) == 5  # 事件写库


def test_响应带_ping_保活注释和_retry(h):
    sid = h.session()
    r = send(h, sid)
    assert r.text.startswith("retry: 3000\n")


def test_空消息被拒绝_不启动轮次(h):
    sid = h.session()
    assert send(h, sid, "").status_code == 422
    assert h.db.messages == []


@pytest.mark.parametrize("bad", ["sha256:xyz", "x", "sha256:" + "A" * 64])
def test_附件ID格式不对_422(h, bad):
    sid = h.session()
    assert send(h, sid, "hi", [bad]).status_code == 422


def test_附件读不到_422_不写消息(h):
    sid = h.session()
    missing = "sha256:" + "a" * 64
    r = send(h, sid, "hi", [missing])
    assert r.status_code == 422 and h.db.messages == []


def test_会话不存在_404(h):
    assert send(h, "sess-" + "0" * 16).status_code == 404


def test_别人的会话_404(h):
    sid = h.session()
    other = TestClient(h.app)
    assert other.post(f"/api/sessions/{sid}/messages", json={"text": "hi"}).status_code == 404


def test_模型未配置_503(h):
    h.app.state.settings = Settings.model_construct(llm_base_url="", llm_model="", llm_api_key=SecretStr(""), database_url=SecretStr("x"), freecad_node_host="n", freecad_node_key_path="/k", freecad_node_known_hosts="/h", freecad_node_user="root")
    sid = h.session()
    r = send(h, sid)
    assert r.status_code == 503 and "KIMI" in r.json()["detail"]


def test_节点未配置_503(h):
    sid = h.session()
    h.app.state.settings = Settings.model_construct(
        llm_base_url="https://k/v1", llm_model="m", llm_api_key=SecretStr("sk"), database_url=SecretStr("x"),
        freecad_node_host="", freecad_node_key_path="", freecad_node_known_hosts="", freecad_node_user="root",
    )
    r = send(h, sid)
    assert r.status_code == 503 and "FREECAD_NODE_HOST" in r.json()["detail"]


# ---------------------------------------------------------------- 失败路径


def test_节点任务失败_给中文说明_不含堆栈_轮次以_error_结束(h):
    sid = h.session()
    h.model = scripted_model([("tool", "a"), "不会到这里"])
    h.node.results = [node_jobs.ScriptRunFailed("建模节点执行失败：任务执行超过 120 秒，已终止")]
    items = parse_sse(send(h, sid).text)
    assert items[-1]["event"] == "error" and "超过 120 秒" in items[-1]["data"]["message"]
    assert "Traceback" not in json.dumps(items, ensure_ascii=False)
    assert h.db.versions == [] and h.db.chat == {}  # 历史没有保存，用户可以重发


def test_节点连不上_给固定文案_不含地址(h):
    sid = h.session()
    h.model = scripted_model([("tool", "a"), "x"])
    h.node.results = [SandboxError("ssh root@10.0.0.1 refused", kind="sandbox")]
    items = parse_sse(send(h, sid).text)
    assert items[-1]["event"] == "error" and "10.0.0.1" not in items[-1]["data"]["message"] and "节点" in items[-1]["data"]["message"]


def test_COS_上传失败_给固定文案_不含存储桶信息(h, monkeypatch):
    sid = h.session()
    h.model = scripted_model([("tool", "a"), "x"])

    def boom(key, data, content_type):
        raise RuntimeError("https://bucket-1250000000.cos.myqcloud.com?sign=SECRET")

    monkeypatch.setattr(h.storage, "put_bytes", boom)
    items = parse_sse(send(h, sid).text)
    assert items[-1]["event"] == "error" and "SECRET" not in json.dumps(items) and "保存模型文件失败" in items[-1]["data"]["message"]


def test_事件写库失败不影响实时推送(h):
    sid = h.session()
    h.db.fail_events = True
    items = parse_sse(send(h, sid).text)
    assert items[-1]["event"] == "done" and h.db.events == []


# ---------------------------------------------------------------- 互斥、取消


def test_同会话进行中再发消息_409(h):
    sid = h.session()
    gate = threading.Event()
    h.model = scripted_model([("tool", "a"), "好了"], gate=gate)
    h.node.delay = 0.0
    registry = agent_chat.get_registry(type("R", (), {"app": h.app})())
    first: dict[str, Any] = {}

    def run_first():
        first["r"] = send(h, sid)

    t = threading.Thread(target=run_first)
    t.start()
    for _ in range(200):
        if registry.active(sid) is not None:
            break
        time.sleep(0.01)
    r = send(h, sid, "再来一条")
    assert r.status_code == 409 and "还在处理" in r.json()["detail"]
    other = h.session()
    gate.set()
    t.join(10)
    assert parse_sse(first["r"].text)[-1]["event"] == "done"
    assert other  # 另一个会话不受影响
    assert send(h, sid, "第三条").status_code == 200  # 结束后可以再发


def test_不同会话可以同时进行(h):
    a, b = h.session(), h.session()
    gate = threading.Event()
    h.model = scripted_model([("tool", "a"), "好了"], gate=gate)
    registry = agent_chat.get_registry(type("R", (), {"app": h.app})())
    out: dict[str, Any] = {}
    t = threading.Thread(target=lambda: out.setdefault("a", send(h, a)))
    t.start()
    for _ in range(200):
        if registry.active(a):
            break
        time.sleep(0.01)
    started = {"ok": False}

    def second():
        started["ok"] = registry.active(b) is None

    second()
    gate.set()
    t.join(10)
    assert started["ok"]


def test_取消进行中的轮次_已产出的版本保留(h):
    sid = h.session()
    gate = threading.Event()
    h.model = scripted_model([("tool", "a"), "好了"], gate=gate)
    registry = agent_chat.get_registry(type("R", (), {"app": h.app})())
    out: dict[str, Any] = {}
    t = threading.Thread(target=lambda: out.setdefault("r", send(h, sid)))
    t.start()
    for _ in range(300):
        turn = registry.active(sid)
        if turn is not None and turn.seq >= 3:  # 版本已产出，模型正卡在第二次请求
            break
        time.sleep(0.01)
    r = h.client.post(f"/api/sessions/{sid}/turns/{turn.turn_id}/cancel")
    assert r.status_code == 202
    t.join(10)
    items = parse_sse(out["r"].text)
    assert items[-1]["event"] == "error" and items[-1]["data"].get("cancelled") is True and items[-1]["data"]["message"] == "已停止"
    assert [i["event"] for i in items].count("version") == 1 and len(h.db.versions) == 1
    assert h.db.chat == {}  # 被取消的一轮不保存历史
    assert h.client.post(f"/api/sessions/{sid}/turns/{turn.turn_id}/cancel").status_code == 409  # 已结束
    gate.set()


def test_取消别的会话的轮次_不生效(h):
    a, b = h.session(), h.session()
    r = h.client.post(f"/api/sessions/{b}/turns/turn-{'0' * 16}/cancel")
    assert r.status_code == 409
    assert a


# ---------------------------------------------------------------- 重放与续传


def finished_turn(h) -> tuple[str, str]:
    sid = h.session()
    h.model = scripted_model([("tool", "a"), "好了"])
    send(h, sid)
    return sid, h.db.events[0]["turn_id"]


def test_重放_从头取全部事件(h):
    sid, tid = finished_turn(h)
    r = h.client.get(f"/api/sessions/{sid}/turns/{tid}/stream")
    items = parse_sse(r.text)
    assert [i["id"] for i in items] == [1, 2, 3, 4, 5] and items[-1]["event"] == "done"


def test_Last_Event_ID_从断点续传_不重复(h):
    sid, tid = finished_turn(h)
    r = h.client.get(f"/api/sessions/{sid}/turns/{tid}/stream", headers={"Last-Event-ID": "3"})
    assert [i["id"] for i in parse_sse(r.text)] == [4, 5]
    r = h.client.get(f"/api/sessions/{sid}/turns/{tid}/stream", headers={"Last-Event-ID": "5"})
    assert parse_sse(r.text) == []


def test_after_参数等价于_Last_Event_ID(h):
    sid, tid = finished_turn(h)
    r = h.client.get(f"/api/sessions/{sid}/turns/{tid}/stream?after=4")
    assert [i["id"] for i in parse_sse(r.text)] == [5]


def test_断线后重连_接上正在进行的轮次_不丢不重(h):
    sid = h.session()
    gate = threading.Event()
    h.model = scripted_model([("tool", "a"), "好了"], gate=gate)
    registry = agent_chat.get_registry(type("R", (), {"app": h.app})())
    t = threading.Thread(target=lambda: send(h, sid))
    t.start()
    for _ in range(300):
        turn = registry.active(sid)
        if turn is not None and turn.seq >= 3:
            break
        time.sleep(0.01)
    got: dict[str, Any] = {}
    t2 = threading.Thread(target=lambda: got.setdefault("r", h.client.get(f"/api/sessions/{sid}/turns/{turn.turn_id}/stream", headers={"Last-Event-ID": "2"})))
    t2.start()
    time.sleep(0.2)
    gate.set()
    t.join(10)
    t2.join(10)
    assert [i["id"] for i in parse_sse(got["r"].text)] == [3, 4, 5]


def test_轮询兜底_按_after_取事件(h):
    sid, tid = finished_turn(h)
    body = h.client.get(f"/api/sessions/{sid}/turns/{tid}/events").json()
    assert [e["seq"] for e in body["events"]] == [1, 2, 3, 4, 5] and body["finished"] is True
    assert body["events"][0]["type"] == "tool_start"
    body = h.client.get(f"/api/sessions/{sid}/turns/{tid}/events?after=3").json()
    assert [e["seq"] for e in body["events"]] == [4, 5]


def test_别的会话的轮次读不到(h):
    sid, tid = finished_turn(h)
    other = h.session()
    assert h.client.get(f"/api/sessions/{other}/turns/{tid}/events").status_code == 404
    assert h.client.get(f"/api/sessions/{other}/turns/{tid}/stream").status_code == 404
    assert h.client.get(f"/api/sessions/{sid}/turns/turn-{'f' * 16}/events").status_code == 404
    assert h.client.get(f"/api/sessions/{sid}/turns/bad/events").status_code == 422


def test_重启后重放_内存里没有轮次时从库里取(h):
    sid, tid = finished_turn(h)
    h.app.state.turns = None
    body = h.client.get(f"/api/sessions/{sid}/turns/{tid}/events").json()
    assert body["finished"] is True and len(body["events"]) == 5
    assert [i["id"] for i in parse_sse(h.client.get(f"/api/sessions/{sid}/turns/{tid}/stream", headers={"Last-Event-ID": "4"}).text)] == [5]


def test_服务重启时进行中的轮次被标为中断(h):
    sid = h.session()
    h.db.events.append({"session_id": sid, "turn_id": "turn-" + "1" * 16, "seq": 1, "event": json.dumps({"type": "tool_start"})})
    h.db.events.append({"session_id": sid, "turn_id": "turn-" + "2" * 16, "seq": 1, "event": json.dumps({"type": "done"})})
    asyncio.run(app_main._close_interrupted_turns(h.app))
    tail = [e for e in h.db.events if e["turn_id"] == "turn-" + "1" * 16][-1]
    last = json.loads(tail["event"])
    assert tail["seq"] == 2 and last["type"] == "error" and last["interrupted"] and "中断" in last["message"]
    assert len([e for e in h.db.events if e["turn_id"] == "turn-" + "2" * 16]) == 1  # 已结束的不动


# ---------------------------------------------------------------- 版本接口


def make_versions(h, n: int = 2) -> str:
    sid = h.session()
    h.model = scripted_model([("tool", "code-1"), "好了"])
    send(h, sid)
    for i in range(2, n + 1):
        h.node.results = [good_result(2000.0 * i)]
        h.model = scripted_model([("tool", f"code-{i}"), "好了"])
        send(h, sid, "改一下")
    return sid


def test_过程接口_失败重试的每次运行都在_最终回复不重复(h):
    sid = h.session()
    h.node.results = [{"ok": False, "error": {"type": "TimedOut", "message": "代码运行超过 120 秒被终止"}, "stdout": ""}, good_result()]
    h.model = scripted_model([("tool", "code-1"), ("tool", "code-2"), "建好了"])
    send(h, sid)
    detail = h.client.get(f"/api/sessions/{sid}").json()
    final = next(m for m in detail["messages"] if m["role"] == "assistant")
    body = h.client.get(f"/api/sessions/{sid}/process").json()
    [turn] = body["turns"]
    assert turn["message_id"] == final["id"]
    tools = [i for i in turn["items"] if i["kind"] == "tool"]
    assert [(t["n"], t["state"], t["code"]) for t in tools] == [(1, "fail", "code-1"), (2, "ok", "code-2")]
    assert tools[0]["error"]["type"] == "TimedOut"
    assert "建好了" not in json.dumps(turn["items"], ensure_ascii=False)


def test_过程接口_会话不存在_404(h):
    assert h.client.get("/api/sessions/sess-" + "0" * 16 + "/process").status_code == 404


def test_过程接口_别人的会话_404(h):
    sid = h.session()
    assert TestClient(h.app).get(f"/api/sessions/{sid}/process").status_code == 404


def test_版本列表_不含代码(h):
    sid = make_versions(h)
    body = h.client.get(f"/api/sessions/{sid}/versions").json()
    assert body["current"] == 2 and [v["version"] for v in body["versions"]] == [1, 2]
    assert all("code" not in v for v in body["versions"])
    assert body["versions"][1]["files"] == ["DXF", "FCStd", "GLB", "STEP", "STL"] and body["versions"][1]["previews"] == ["front", "iso"]
    assert body["versions"][1]["changes"]["modified"]["Body"]["volume_pct"] == 100.0


def test_版本详情含代码(h):
    sid = make_versions(h)
    v = h.client.get(f"/api/sessions/{sid}/versions/1").json()
    assert v["code"] == "code-1" and v["is_current"] is False
    assert h.client.get(f"/api/sessions/{sid}/versions/9").status_code == 404
    assert h.client.get(f"/api/sessions/{sid}/versions/0").status_code == 422


def test_设为当前版本_后续追问基于它的代码(h):
    sid = make_versions(h)
    r = h.client.post(f"/api/sessions/{sid}/versions/1/restore")
    assert r.status_code == 200 and r.json()["version"] == 1 and r.json()["is_current"] is True
    assert h.client.get(f"/api/sessions/{sid}/versions").json()["current"] == 1
    seen: list[str] = []

    async def stream(messages, info):
        seen.append(info.instructions)
        yield "好"

    h.model = FunctionModel(stream_function=stream)
    send(h, sid, "再改")
    assert "code-1" in seen[0] and "code-2" not in seen[0] and "v1" in seen[0]
    assert h.client.post(f"/api/sessions/{sid}/versions/9/restore").status_code == 404
    assert h.client.get(f"/api/sessions/{sid}/versions").json()["current"] == 1  # 失败不改当前


def test_别的使用者读不到版本(h):
    sid = make_versions(h)
    other = TestClient(h.app)
    assert other.get(f"/api/sessions/{sid}/versions").status_code == 404
    assert other.post(f"/api/sessions/{sid}/versions/1/restore").status_code == 404
    assert other.get(f"/api/sessions/{sid}/versions/1/files/STEP").status_code == 404


# ---------------------------------------------------------------- 下载


@pytest.mark.parametrize("fmt,ctype,data,ext", [("STEP", "application/step", b"STEPDATA", "step"), ("GLB", "model/gltf-binary", b"GLBDATA", "glb"), ("STL", "model/stl", b"STLDATA", "stl"), ("FCStd", "application/octet-stream", b"FCDATA", "FCStd"), ("DXF", "application/dxf", b"DXFDATA", "dxf")])
def test_下载版本文件(h, fmt, ctype, data, ext):
    sid = make_versions(h, 1)
    r = h.client.get(f"/api/sessions/{sid}/versions/1/files/{fmt}")
    assert r.status_code == 200 and r.content == data and r.headers["content-type"].startswith(ctype)
    short = sid[5:13]
    assert r.headers["content-disposition"] == f'attachment; filename="cad_{short}_v1.{ext}"'


def test_下载预览图_可选视角(h):
    sid = make_versions(h, 1)
    r = h.client.get(f"/api/sessions/{sid}/versions/1/files/PNG?view=front")
    assert r.status_code == 200 and r.content == PNG and r.headers["content-disposition"].endswith('_v1_front.png"')
    assert h.client.get(f"/api/sessions/{sid}/versions/1/files/PNG?view=left").status_code == 422
    assert h.client.get(f"/api/sessions/{sid}/versions/1/files/PNG?view=side").status_code == 404  # 没有这个视角


def test_下载_格式不在白名单或版本不存在(h):
    sid = make_versions(h, 1)
    assert h.client.get(f"/api/sessions/{sid}/versions/1/files/EXE").status_code == 422
    assert h.client.get(f"/api/sessions/{sid}/versions/2/files/STEP").status_code == 404


def test_下载_库里的键被改坏时不读别处(h):
    sid = make_versions(h, 1)
    h.storage.objects[f"sessions/{sid}/attachments/{'a' * 64}"] = (b"SECRET", "image/png")
    row = h.db.versions[0]
    row["files"] = json.dumps({"STEP": f"sessions/{sid}/attachments/{'a' * 64}"})
    assert h.client.get(f"/api/sessions/{sid}/versions/1/files/STEP").status_code == 404


def test_下载_对象已不在存储里_404(h):
    sid = make_versions(h, 1)
    h.storage.objects.clear()
    assert h.client.get(f"/api/sessions/{sid}/versions/1/files/STEP").status_code == 404


# ---------------------------------------------------------------- 会话详情带版本和进行中的轮次


def test_会话详情带版本_当前版本_和进行中的轮次(h):
    sid = h.session()
    empty = h.client.get(f"/api/sessions/{sid}").json()
    assert empty["versions"] == [] and empty["current_version"] is None and empty["active_turn"] is None

    sid = make_versions(h)
    detail = h.client.get(f"/api/sessions/{sid}").json()
    assert [v["version"] for v in detail["versions"]] == [1, 2] and detail["current_version"] == 2
    assert all("code" not in v for v in detail["versions"])
    assert detail["active_turn"] is None and [m["role"] for m in detail["messages"]][:2] == ["user", "assistant"]

    h.client.post(f"/api/sessions/{sid}/versions/1/restore")
    assert h.client.get(f"/api/sessions/{sid}").json()["current_version"] == 1


def test_会话详情在轮次进行中给出_active_turn(h):
    sid = h.session()
    gate = threading.Event()
    h.model = scripted_model([("tool", "a"), "好了"], gate=gate)
    registry = agent_chat.get_registry(type("R", (), {"app": h.app})())
    t = threading.Thread(target=lambda: send(h, sid))
    t.start()
    for _ in range(300):
        turn = registry.active(sid)
        if turn is not None and turn.seq >= 3:
            break
        time.sleep(0.01)
    assert h.client.get(f"/api/sessions/{sid}").json()["active_turn"] == turn.turn_id
    gate.set()
    t.join(10)
    assert h.client.get(f"/api/sessions/{sid}").json()["active_turn"] is None


# ---------------------------------------------------------------- 量图接入（AICAD_MEASURE_IMAGE）


MEASURED = {
    "ok": True,
    "measurement": {
        "units_per_px": 0.13, "overall": {"width": 150.5, "height": 100.0},
        "bodies": [{"side": "左", "x": [-75.2, -1.5], "z": [0.0, 100.0], "profile": [{"z": 50.0, "segments_x": [[-63.0, -39.0]]}]}],
    },
}


def capture_model(seen: list[str]) -> FunctionModel:
    """记录模型每次请求里所有用户文字，然后直接回复。"""

    async def stream(messages, info):
        for m in messages:
            for p in getattr(m, "parts", []):
                if type(p).__name__ == "UserPromptPart":
                    content = p.content if isinstance(p.content, list) else [p.content]
                    seen.extend(c for c in content if isinstance(c, str))
        yield "好的"

    return FunctionModel(stream_function=stream)


def enable_measure(h: Harness, monkeypatch, reply: Any = MEASURED) -> list[bytes]:
    """打开量图开关，并让节点客户端的 measure_image 返回 reply（异常则抛出）。返回收到的图片字节。"""
    h.app.state.settings = h.app.state.settings.model_copy(update={"aicad_measure_image": "enabled"})
    images: list[bytes] = []

    async def fake_measure(client, data_root, image, **kw):
        images.append(image)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    monkeypatch.setattr(node_jobs, "measure_image", fake_measure)
    return images


def test_量图开启_第一轮模型收到数字_库里的用户消息不含数字(h, monkeypatch):
    images = enable_measure(h, monkeypatch)
    seen: list[str] = []
    h.model = capture_model(seen)
    sid = h.session()
    aid = h.upload(sid)
    r = send(h, sid, "根据这张图生成 CAD", [aid])
    assert [i["event"] for i in parse_sse(r.text)][-1] == "done"
    assert images == [PNG]
    assert any("程序自动量图" in t and t.startswith("根据这张图生成 CAD") for t in seen)
    assert h.db.messages[0]["content"] == "根据这张图生成 CAD"  # 用户原话入库，不带数字


def test_量图开关默认关闭_不调用节点(h, monkeypatch):
    called: list[bytes] = []

    async def fake_measure(client, data_root, image, **kw):
        called.append(image)
        return MEASURED

    monkeypatch.setattr(node_jobs, "measure_image", fake_measure)
    seen: list[str] = []
    h.model = capture_model(seen)
    sid = h.session()
    send(h, sid, "hi", [h.upload(sid)])
    assert called == [] and not any("程序自动量图" in t for t in seen)


def test_第二轮不再量图(h, monkeypatch):
    images = enable_measure(h, monkeypatch)
    seen: list[str] = []
    h.model = capture_model(seen)
    sid = h.session()
    aid = h.upload(sid)
    send(h, sid, "第一轮", [aid])
    send(h, sid, "第二轮追问", [aid])  # 追问里再带图也不重复量
    assert len(images) == 1


def test_没有图片时不量图(h, monkeypatch):
    images = enable_measure(h, monkeypatch)
    h.model = capture_model([])
    sid = h.session()
    send(h, sid, "做一个盒子")
    assert images == []


@pytest.mark.parametrize("failure", [node_jobs.ScriptRunFailed("未知的工具：cad_measure_image"), SandboxError("连不上节点"), {"ok": False, "reason": "不是线稿"}])
def test_量图失败时这一轮照常完成(h, monkeypatch, failure):
    enable_measure(h, monkeypatch, failure)
    seen: list[str] = []
    h.model = capture_model(seen)
    sid = h.session()
    r = send(h, sid, "生成", [h.upload(sid)])
    items = parse_sse(r.text)
    assert items[-1]["event"] == "done" and not any(i["event"] == "error" for i in items)
    assert not any("程序自动量图" in t for t in seen)
