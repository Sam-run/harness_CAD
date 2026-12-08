"""SSE 探针（临时，docs/agent-chat-redesign.md 3.4、任务 T0）。

GET /api/_sse_probe 每秒输出一个事件，共 5 个，用来在生产入口（Caddy 带 encode zstd gzip）后面
确认事件是逐条到达，还是被压缩层攒到最后一起送出。每个事件的 data 里带服务端发出时刻，
客户端用它和自己收到的时刻对比。

验证完成后删除本文件，以及 app/main.py 里的注册，见 T0 的验收。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator

from fastapi import APIRouter
from fastapi.responses import StreamingResponse

router = APIRouter()

PROBE_EVENTS = 5
PROBE_INTERVAL_S = 1.0


async def _events() -> AsyncIterator[str]:
    for seq in range(1, PROBE_EVENTS + 1):
        payload = json.dumps({"seq": seq, "sent_at": round(time.time(), 3)})
        yield f"id: {seq}\nevent: tick\ndata: {payload}\n\n"
        if seq < PROBE_EVENTS:
            await asyncio.sleep(PROBE_INTERVAL_S)


@router.get("/api/_sse_probe", include_in_schema=False)
async def sse_probe() -> StreamingResponse:
    return StreamingResponse(
        _events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
