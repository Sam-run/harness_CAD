"""腾讯云 COS 实连测试。默认跳过，设置 RUN_LIVE_TESTS=1 才会运行，并需要先加载 .env。

运行方式：
    set -a; . ./.env; set +a; RUN_LIVE_TESTS=1 .venv/bin/pytest tests/live/test_cos_live.py -q -s

只写入唯一的测试会话前缀 sessions/sess-<uuid>/ 下的对象，测试结束后逐个删除。
预签名地址只用于请求，不打印，断言消息里也不含地址。
"""

from __future__ import annotations

import os
import struct
import sys
import uuid
import zlib
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from qcloud_cos.cos_exception import CosServiceError

from app.config import get_settings
from app.storage.attachments import attachment_id, put_attachment
from app.storage.cos import CosStorage, _build_sdk_client
from app.storage.keys import model_file_key, session_attachment_key

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_LIVE_TESTS") != "1",
    reason="实连测试：设置 RUN_LIVE_TESTS=1 后才运行",
)


def _tiny_png() -> bytes:
    """生成一张 1x1 的合法 PNG，约 70 字节。"""

    def chunk(kind: bytes, body: bytes) -> bytes:
        return (
            struct.pack(">I", len(body))
            + kind
            + body
            + struct.pack(">I", zlib.crc32(kind + body))
        )

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x00\x00")
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


@pytest.fixture
def live():
    """返回 (存储, 原始 SDK 客户端, 会话 ID, 任务 ID, 已创建键的列表)。结束时删除所有已创建的键。"""
    settings = get_settings()
    session = "sess-" + uuid.uuid4().hex[:16]
    job = "job-" + uuid.uuid4().hex[:12]
    created: list[str] = []
    raw = _build_sdk_client(settings)
    storage = CosStorage()
    try:
        yield storage, raw, settings.cos_bucket, session, job, created
    finally:
        for key in created:
            try:
                raw.delete_object(Bucket=settings.cos_bucket, Key=key)
            except CosServiceError as exc:
                if exc.get_status_code() != 404:
                    raise


def test_live_写入_存在_读取_往返(live):
    storage, _raw, _bucket, session, job, created = live
    key = model_file_key(session, job, "live_probe", "STL")
    data = b"solid live_probe\nendsolid live_probe\n" * 4
    created.append(key)

    assert storage.exists(key) is False, "上传前对象不应存在"
    storage.put_bytes(key, data, "application/octet-stream")
    assert storage.exists(key) is True, "上传后对象应存在"
    assert storage.get_bytes(key) == data, "读回的内容与上传的不一致"


def test_live_预签名地址可以直接下载(live):
    storage, _raw, _bucket, session, job, created = live
    key = model_file_key(session, job, "live_presign", "GLB")
    data = b"glTF-probe-" + uuid.uuid4().bytes
    created.append(key)
    storage.put_bytes(key, data, "model/gltf-binary")

    url = storage.presigned_url(key)
    try:
        with urlopen(url, timeout=30) as response:
            status = response.status
            body = response.read()
    except HTTPError as exc:
        pytest.fail(f"预签名地址返回 HTTP {exc.code}")
    assert status == 200, f"预签名下载返回 HTTP {status}"
    assert body == data, "预签名下载的内容与上传的不一致"


def test_live_附件上传_去重_并能读回(live):
    storage, _raw, _bucket, session, _job, created = live
    png = _tiny_png()
    expected_id = attachment_id(png)
    key = session_attachment_key(session, expected_id.removeprefix("sha256:"))
    created.append(key)

    first = put_attachment(session, png, "image/png", storage=storage)
    assert first == expected_id, "附件 ID 与本地计算的 sha256 不一致"
    assert storage.exists(key) is True, "附件上传后应存在"

    second = put_attachment(session, png, "image/png", storage=storage)
    assert second == first, "重复上传应返回同一个附件 ID"
    assert storage.get_bytes(key) == png, "附件读回的内容与上传的不一致"
