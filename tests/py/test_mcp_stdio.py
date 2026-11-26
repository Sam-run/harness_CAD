"""用真实的 MCP 客户端走 stdio，和 Harness 的 dsh-mcp-client 同一条路径。"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from conftest import needs_freecad

ROOT = Path(__file__).resolve().parents[2] / "mcp" / "freecad-mcp"
EXPECTED = {"cad_create_document", "cad_create_primitive", "cad_create_blade", "cad_create_pattern", "cad_create_linear_pattern",
            "cad_assemble", "cad_modify_component", "cad_move_component", "cad_validate", "cad_export", "cad_render_preview",
            "cad_run_steps", "cad_get_job"}


def run(coro):
    return asyncio.run(coro)


async def _session(data_dir, body):
    # 模拟 Harness 的环境：只给 PATH 和 HOME，不带任何密钥
    env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "AICAD_DATA_DIR": str(data_dir)}
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], env=env, cwd=str(ROOT))
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            return await body(s)


async def call(s, name, **args):
    r = await s.call_tool(name, args)
    return json.loads(r.content[0].text)


async def wait(s, job_id, timeout_s=240):
    for _ in range(int(timeout_s * 2)):
        j = await call(s, "cad_get_job", job_id=job_id)
        if j["state"] in ("COMPLETED", "FAILED"):
            return j
        await asyncio.sleep(0.5)
    raise TimeoutError(job_id)


def test_工具集合固定_没有任意执行类工具(tmp_path):
    async def body(s):
        return {t.name for t in (await s.list_tools()).tools}

    names = run(_session(tmp_path, body))
    assert names == EXPECTED
    assert not any(k in n for n in names for k in ("python", "exec", "script", "eval", "shell"))


def test_启动后在数据目录登记自己_退出后注销(tmp_path):
    seen = {}

    async def body(s):
        # 会话还开着：MCP 进程存活，登记应该已经写好
        files = sorted((tmp_path / "instances").glob("*.json"))
        seen["files"] = files
        seen["records"] = [json.loads(f.read_text(encoding="utf-8")) for f in files]

    run(_session(tmp_path, body))
    assert len(seen["files"]) == 1
    record = seen["records"][0]
    st = tmp_path.stat()
    assert seen["files"][0].name == f"{record['pid']}.json"
    assert record["data_dir"] == str(tmp_path.resolve())
    assert (record["dev"], record["ino"]) == (str(st.st_dev), str(st.st_ino))
    assert record["pid"] != os.getpid(), "登记的是 MCP 子进程，不是测试进程"
    # 会话结束、MCP 正常退出后，登记被注销
    assert list((tmp_path / "instances").glob("*.json")) == []


def test_非法参数在提交前被拒绝_不创建任务(tmp_path):
    async def body(s):
        bad = await call(s, "cad_create_primitive", document="E", component_name="Hub", primitive_type="cylinder", parameters={"radius": -5, "height": 10})
        extra = await call(s, "cad_create_document", document="E", parameters={"a": 1})  # 合法，作对照
        evil = await call(s, "cad_get_job", job_id="../../etc/passwd")
        return bad, extra, evil

    bad, ok, evil = run(_session(tmp_path, body))
    assert bad["ok"] is False and "job_id" not in bad and "radius" in bad["error"]
    assert ok["ok"] is True and ok["state"] == "QUEUED" and "COMPLETED" in ok["note"]
    assert evil["ok"] is False and "格式不对" in evil["error"]


@needs_freecad
def test_提交_轮询_成功与失败(tmp_path):
    async def body(s):
        sub = await call(s, "cad_create_document", document="E", parameters={"fan_diameter": 1800})
        doc = await wait(s, sub["job_id"])
        sub = await call(s, "cad_create_primitive", document="E", component_name="Hub", primitive_type="cylinder", parameters={"radius": 250, "height": 120})
        prim = await wait(s, sub["job_id"])
        sub = await call(s, "cad_validate", document="E", expect_solids=2)
        failed = await wait(s, sub["job_id"])
        return doc, prim, failed

    doc, prim, failed = run(_session(tmp_path, body))
    assert doc["state"] == "COMPLETED" and prim["state"] == "COMPLETED" and prim["result"]["solids"] == 1
    assert failed["state"] == "FAILED" and "实体数量" in failed["error"] and failed["log"]
    assert "arguments" not in failed
