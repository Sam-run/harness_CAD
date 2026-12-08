"""SSE 探针的测试（临时，随探针一起删除）。"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from app.api import sse_probe
from app.main import create_app


def test_probe_emits_five_events_with_sse_headers(monkeypatch) -> None:
    # 测试里不真的等一秒。
    monkeypatch.setattr(sse_probe, "PROBE_INTERVAL_S", 0.0)
    client = TestClient(create_app())

    response = client.get("/api/_sse_probe")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    blocks = [b for b in response.text.split("\n\n") if b]
    assert len(blocks) == 5
    seqs = []
    for block in blocks:
        fields = dict(line.split(": ", 1) for line in block.split("\n"))
        assert fields["event"] == "tick"
        seqs.append(json.loads(fields["data"])["seq"])
    assert seqs == [1, 2, 3, 4, 5]
