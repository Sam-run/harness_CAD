"""附件缩略图：缩放规则、方向、透明度、坏图回退，以及 ?size=thumb 路由。

用 Pillow 生成真实图片；存储用内存假对象，不访问网络。
"""

from __future__ import annotations

import io
from collections.abc import Iterator

import pytest
from PIL import Image

from app.storage.attachments import attachment_id
from app.storage.errors import StorageError
from app.storage.keys import (
    session_attachment_key,
    session_attachment_thumb_key,
    validate_key,
)
from app.storage.thumbnails import (
    MAX_SOURCE_PIXELS,
    THUMB_MAX_EDGE,
    ThumbnailError,
    build_thumbnail,
    ensure_thumbnail,
    make_thumbnail,
)
from tests.unit.test_api import Harness, create_session, upload

SESSION = "sess-0123456789abcdef"
SHA = "a" * 64


def _image_bytes(fmt: str, size: tuple[int, int], mode: str = "RGB", **save_kwargs) -> bytes:
    out = io.BytesIO()
    # RGBA 用半透明像素：全不透明时 WebP 编码会丢掉 alpha 通道，测不出透明度是否保留
    color = (200, 30, 30, 128) if mode == "RGBA" else (200, 30, 30)
    Image.new(mode, size, color).save(out, fmt, **save_kwargs)
    return out.getvalue()


def _open(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data))


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    """与 test_api.py 的夹具相同：假数据库、假 COS，进入 TestClient 上下文。"""
    h = Harness(monkeypatch)
    with h.client:
        yield h


class MemStore:
    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.fail_put = False

    def exists(self, key: str) -> bool:
        return key in self.objects

    def put_bytes(self, key: str, data: bytes, content_type: str) -> None:
        if self.fail_put:
            raise StorageError("写入失败")
        self.objects[key] = (data, content_type)


# ---------------------------------------------------------------- 键

def test_缩略图键_布局和校验():
    key = session_attachment_thumb_key(SESSION, SHA)
    assert key == f"sessions/{SESSION}/thumbnails/{SHA}.webp"
    assert validate_key(key) == key


@pytest.mark.parametrize(
    "bad",
    [
        f"sessions/{SESSION}/thumbnails/{SHA}",
        f"sessions/{SESSION}/thumbnails/{SHA}.png",
        f"sessions/{SESSION}/thumbnails/{SHA}.webp/x",
        f"sessions/{SESSION}/thumbnails/../attachments/{SHA}.webp",
    ],
)
def test_缩略图键_布局之外被拒绝(bad):
    from app.storage.errors import InvalidStorageInput

    with pytest.raises(InvalidStorageInput):
        validate_key(bad)


# ---------------------------------------------------------------- 缩放

@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP"])
def test_大图缩到最长边_保持比例(fmt):
    thumb = make_thumbnail(_image_bytes(fmt, (2000, 1000)))

    image = _open(thumb)
    assert image.format == "WEBP"
    assert image.size == (THUMB_MAX_EDGE, THUMB_MAX_EDGE // 2)


def test_竖图按最长边缩放():
    image = _open(make_thumbnail(_image_bytes("PNG", (600, 1800))))

    assert image.size == (THUMB_MAX_EDGE // 3, THUMB_MAX_EDGE)


def test_小图不放大():
    image = _open(make_thumbnail(_image_bytes("PNG", (100, 80))))

    assert image.size == (100, 80)


def test_缩略图比大图小得多():
    noisy = Image.effect_noise((3000, 2000), 60).convert("RGB")
    out = io.BytesIO()
    noisy.save(out, "JPEG", quality=95)

    assert len(make_thumbnail(out.getvalue())) < len(out.getvalue()) / 10


def test_EXIF方向被应用():
    """手机竖拍的照片像素是横的，方向写在 EXIF 里。缩略图不带 EXIF，所以必须先转正。"""
    source = Image.new("RGB", (1200, 600), (10, 200, 10))
    exif = Image.Exif()
    exif[0x0112] = 6  # 顺时针转 90 度显示
    out = io.BytesIO()
    source.save(out, "JPEG", exif=exif)

    image = _open(make_thumbnail(out.getvalue()))

    assert image.size[0] < image.size[1]


def test_透明通道保留():
    image = _open(make_thumbnail(_image_bytes("PNG", (800, 800), "RGBA")))

    assert image.mode == "RGBA"


def test_损坏的图片抛_ThumbnailError():
    broken = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

    with pytest.raises(ThumbnailError):
        make_thumbnail(broken)


def test_像素过多的图片不生成(monkeypatch):
    monkeypatch.setattr("app.storage.thumbnails.MAX_SOURCE_PIXELS", 100 * 100 - 1)

    with pytest.raises(ThumbnailError):
        make_thumbnail(_image_bytes("PNG", (100, 100)))
    assert MAX_SOURCE_PIXELS > 100 * 100


# ---------------------------------------------------------------- 写入存储

def test_build_thumbnail_写入存储():
    store = MemStore()

    thumb = build_thumbnail(store, SESSION, SHA, _image_bytes("PNG", (900, 900)))

    assert store.objects[session_attachment_thumb_key(SESSION, SHA)] == (thumb, "image/webp")


def test_build_thumbnail_写入失败仍返回缩略图():
    store = MemStore()
    store.fail_put = True

    thumb = build_thumbnail(store, SESSION, SHA, _image_bytes("PNG", (900, 900)))

    assert _open(thumb).format == "WEBP"


def test_ensure_thumbnail_已存在不重复生成():
    store = MemStore()
    key = session_attachment_thumb_key(SESSION, SHA)
    store.objects[key] = (b"old", "image/webp")

    ensure_thumbnail(store, SESSION, SHA, _image_bytes("PNG", (900, 900)))

    assert store.objects[key] == (b"old", "image/webp")


def test_ensure_thumbnail_坏图不抛异常():
    store = MemStore()

    ensure_thumbnail(store, SESSION, SHA, b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

    assert store.objects == {}


# ---------------------------------------------------------------- 路由

def _png(size: tuple[int, int] = (1600, 1200)) -> bytes:
    return _image_bytes("PNG", size)


def test_上传后生成缩略图(harness: Harness) -> None:
    client = harness.client
    sid = create_session(client)
    data = _png()

    aid = upload(client, sid, data).json()["id"]

    key = session_attachment_thumb_key(sid, aid.removeprefix("sha256:"))
    assert key in harness.storage.objects
    assert harness.storage.objects[key][1] == "image/webp"


def test_size_thumb_返回缩略图(harness: Harness) -> None:
    client = harness.client
    sid = create_session(client)
    data = _png()
    aid = upload(client, sid, data).json()["id"]

    response = client.get(f"/api/sessions/{sid}/attachments/{aid}?size=thumb")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/webp"
    assert _open(response.content).size == (THUMB_MAX_EDGE, THUMB_MAX_EDGE * 3 // 4)
    assert len(response.content) < len(data)


def test_不带参数仍返回原图(harness: Harness) -> None:
    client = harness.client
    sid = create_session(client)
    data = _png()
    aid = upload(client, sid, data).json()["id"]

    response = client.get(f"/api/sessions/{sid}/attachments/{aid}")

    assert response.headers["content-type"] == "image/png"
    assert response.content == data


def test_缺缩略图时现场生成并写回(harness: Harness) -> None:
    """上线前已有的历史图片没有缩略图，第一次请求时生成，之后直接读。"""
    client = harness.client
    sid = create_session(client)
    data = _png()
    aid = attachment_id(data)
    harness.storage.objects[session_attachment_key(sid, aid.removeprefix("sha256:"))] = (data, "image/png")
    thumb_key = session_attachment_thumb_key(sid, aid.removeprefix("sha256:"))
    assert thumb_key not in harness.storage.objects

    response = client.get(f"/api/sessions/{sid}/attachments/{aid}?size=thumb")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/webp"
    assert thumb_key in harness.storage.objects


def test_原图无法缩小时回退原图(harness: Harness) -> None:
    from tests.unit.test_api import PNG

    client = harness.client
    sid = create_session(client)
    aid = upload(client, sid, PNG).json()["id"]  # 文件头合法但内容不是真图片

    response = client.get(f"/api/sessions/{sid}/attachments/{aid}?size=thumb")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.content == PNG


def test_缩略图写回失败仍能返回(harness: Harness) -> None:
    client = harness.client
    sid = create_session(client)
    data = _png()
    aid = attachment_id(data)
    harness.storage.objects[session_attachment_key(sid, aid.removeprefix("sha256:"))] = (data, "image/png")
    harness.storage.fail_put = StorageError("写入失败")

    response = client.get(f"/api/sessions/{sid}/attachments/{aid}?size=thumb")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/webp"


def test_缩略图不能跨会话读取(harness: Harness) -> None:
    client = harness.client
    sid_a = create_session(client)
    sid_b = create_session(client)
    aid = upload(client, sid_a, _png()).json()["id"]

    assert client.get(f"/api/sessions/{sid_b}/attachments/{aid}?size=thumb").status_code == 422


def test_size_参数只接受_thumb(harness: Harness) -> None:
    client = harness.client
    sid = create_session(client)
    aid = upload(client, sid, _png()).json()["id"]

    assert client.get(f"/api/sessions/{sid}/attachments/{aid}?size=huge").status_code == 422
