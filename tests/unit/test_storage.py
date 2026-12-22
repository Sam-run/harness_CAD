"""对象存储层：键布局、输入校验、附件去重与大小/类型规则、预签名有效期、错误转换。

全部使用假客户端，不访问网络，不读取真实密钥。CosStorage 注入 client 和 bucket 时不读取配置。
"""

from __future__ import annotations

import hashlib

import pytest
from qcloud_cos.cos_exception import CosClientError, CosServiceError

from app.storage.attachments import (
    ALLOWED_MEDIA_TYPES,
    MAX_ATTACHMENT_BYTES,
    attachment_id,
    put_attachment,
    sniff_media_type,
)
from app.storage.cos import (
    DEFAULT_PRESIGN_EXPIRES_S,
    MAX_PRESIGN_EXPIRES_S,
    CosStorage,
)
from app.storage.errors import InvalidStorageInput, ObjectNotFound, StorageError
from app.storage.keys import (
    model_file_key,
    preview_key,
    session_attachment_key,
    shared_attachment_key,
    validate_key,
)

SESSION = "sess-0123456789abcdef"
JOB = "job-0123456789ab"
SHA = "a" * 64
SECRET_ID = "AKID-test-secret-id-value"
SECRET_KEY = "test-secret-key-value-xyz"
BUCKET = "test-bucket-1250000000"

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 16
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 8


class FakeBody:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def get_stream(self, chunk_size: int = 1024):
        for i in range(0, len(self._data), chunk_size):
            yield self._data[i : i + chunk_size]


class FakeCos:
    """记录每次调用，行为由测试设置。不发出任何网络请求。"""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.put_calls: list[dict] = []
        self.presign_calls: list[dict] = []
        self.raise_on: dict[str, Exception] = {}

    def _maybe_raise(self, name: str) -> None:
        if name in self.raise_on:
            raise self.raise_on[name]

    def put_object(self, Bucket, Body, Key, **kwargs):
        self._maybe_raise("put_object")
        self.put_calls.append(
            {"Bucket": Bucket, "Key": Key, "ContentType": kwargs.get("ContentType")}
        )
        self.objects[Key] = bytes(Body)
        return {}

    def get_object(self, Bucket, Key, **kwargs):
        self._maybe_raise("get_object")
        if Key not in self.objects:
            raise CosServiceError("GET", "<Error><Code>NoSuchKey</Code></Error>", 404)
        return {"Body": FakeBody(self.objects[Key])}

    def object_exists(self, Bucket, Key):
        self._maybe_raise("object_exists")
        return Key in self.objects

    def get_presigned_download_url(self, Bucket, Key, Expired=300):
        self._maybe_raise("get_presigned_download_url")
        self.presign_calls.append({"Bucket": Bucket, "Key": Key, "Expired": Expired})
        return f"https://{BUCKET}.cos.ap-guangzhou.myqcloud.com/{Key}?sign=abc&q-sign-time=1"


@pytest.fixture
def fake() -> FakeCos:
    return FakeCos()


@pytest.fixture
def storage(fake: FakeCos) -> CosStorage:
    return CosStorage(client=fake, bucket=BUCKET)


# ---------------------------------------------------------------- 键布局


def test_附件键_会话内布局():
    assert (
        session_attachment_key(SESSION, SHA) == f"sessions/{SESSION}/attachments/{SHA}"
    )


def test_附件键_共享布局():
    assert shared_attachment_key(SHA) == f"attachments/{SHA}"


@pytest.mark.parametrize("ext", ["FCStd", "STEP", "STL", "GLB", "DXF"])
def test_模型文件键_各种扩展名(ext):
    assert model_file_key(SESSION, JOB, "mini_engine", ext) == (
        f"sessions/{SESSION}/jobs/{JOB}/models/mini_engine.{ext}"
    )


def test_预览图键_四个视角():
    for view in ("iso", "front", "side", "top"):
        assert (
            preview_key(SESSION, JOB, view)
            == f"sessions/{SESSION}/jobs/{JOB}/previews/{view}.png"
        )


def test_生成的键都通过校验():
    keys = [
        session_attachment_key(SESSION, SHA),
        shared_attachment_key(SHA),
        model_file_key(SESSION, JOB, "part-1_a", "GLB"),
        preview_key(SESSION, JOB, "iso"),
    ]
    for key in keys:
        assert validate_key(key) == key


# ---------------------------------------------------------------- 输入拒绝


@pytest.mark.parametrize(
    "bad_session",
    [
        "",
        "sess-",
        "sess-0123456789ABCDEF",  # 大写
        "sess-0123456789abcdef\n",  # 结尾换行（fullmatch 应拒绝）
        "sess-0123456789abcdef/../x",
        "../sess-0123456789abcdef",
        "sessions/sess-0123456789abcdef",
        "sess-0123456789abcdef/",
        None,
        123,
    ],
)
def test_会话_ID_格式错误被拒绝(bad_session):
    with pytest.raises(InvalidStorageInput):
        session_attachment_key(bad_session, SHA)


@pytest.mark.parametrize(
    "bad_job",
    [
        "",
        "job-",
        "job-0123456789AB",
        "job-0123456789ab\n",
        "job-0123456789ab/../../x",
        "../job-0123456789ab",
    ],
)
def test_任务_ID_格式错误被拒绝(bad_job):
    with pytest.raises(InvalidStorageInput):
        model_file_key(SESSION, bad_job, "part", "STEP")


@pytest.mark.parametrize(
    "bad_sha",
    [
        "",
        "a" * 63,
        "a" * 65,
        "A" * 64,
        "g" * 64,
        "a" * 63 + "/",
        "../" + "a" * 61,
        "a" * 64 + "\n",
    ],
)
def test_sha256_格式错误被拒绝(bad_sha):
    with pytest.raises(InvalidStorageInput):
        shared_attachment_key(bad_sha)
    with pytest.raises(InvalidStorageInput):
        session_attachment_key(SESSION, bad_sha)


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "..",
        "../etc",
        "a/b",
        "a\\b",
        ".hidden",
        "name.with.dot",
        "-leading",
        "x" * 65,
        "a\x00b",
        "中文",
    ],
)
def test_模型文件名_不合法被拒绝(bad_name):
    with pytest.raises(InvalidStorageInput):
        model_file_key(SESSION, JOB, bad_name, "STEP")


@pytest.mark.parametrize(
    "bad_ext", ["", "step", "FCSTD", "exe", "png", "STEP.exe", "../STEP", "GLB/x"]
)
def test_模型文件扩展名_不在允许列表被拒绝(bad_ext):
    with pytest.raises(InvalidStorageInput):
        model_file_key(SESSION, JOB, "part", bad_ext)


@pytest.mark.parametrize("bad_view", ["", "ISO", "left", "../iso", "iso.png", "iso/x"])
def test_预览视角_不在允许列表被拒绝(bad_view):
    with pytest.raises(InvalidStorageInput):
        preview_key(SESSION, JOB, bad_view)


def test_validate_key_拒绝布局之外的键():
    bad_keys = [
        "",
        "/attachments/" + SHA,
        "attachments/" + SHA + "/extra",
        f"sessions/{SESSION}/attachments/{SHA}/../../secret",
        f"sessions/{SESSION}/jobs/{JOB}/models/../../x.STEP",
        f"sessions/{SESSION}/jobs/{JOB}/models/part.exe",
        f"sessions/{SESSION}/jobs/{JOB}/previews/iso.jpg",
        f"other/{SESSION}/x",
        None,
    ]
    for key in bad_keys:
        with pytest.raises(InvalidStorageInput):
            validate_key(key)


def test_CosStorage_拒绝布局之外的键且不发请求(storage, fake):
    with pytest.raises(InvalidStorageInput):
        storage.put_bytes("../escape", b"x", "image/png")
    with pytest.raises(InvalidStorageInput):
        storage.get_bytes("sessions/../x")
    with pytest.raises(InvalidStorageInput):
        storage.exists("x/y")
    with pytest.raises(InvalidStorageInput):
        storage.presigned_url("bad key")
    assert fake.put_calls == []
    assert fake.presign_calls == []


# ---------------------------------------------------------------- COS 操作


def test_put_bytes_与_get_bytes_往返(storage, fake):
    key = session_attachment_key(SESSION, SHA)
    storage.put_bytes(key, b"hello", "image/png")
    assert fake.put_calls == [
        {"Bucket": BUCKET, "Key": key, "ContentType": "image/png"}
    ]
    assert storage.get_bytes(key) == b"hello"


def test_get_bytes_分块读取大对象(storage, fake):
    key = model_file_key(SESSION, JOB, "big", "STL")
    data = bytes(range(256)) * 1000
    storage.put_bytes(key, data, "application/octet-stream")
    assert storage.get_bytes(key) == data


def test_get_bytes_不存在时抛出_ObjectNotFound(storage):
    with pytest.raises(ObjectNotFound):
        storage.get_bytes(session_attachment_key(SESSION, SHA))


def test_exists_返回布尔值(storage):
    key = preview_key(SESSION, JOB, "top")
    assert storage.exists(key) is False
    storage.put_bytes(key, b"png", "image/png")
    assert storage.exists(key) is True


@pytest.mark.parametrize(
    "ctype", ["", "image/png\r\nX-Evil: 1", "png", "image/png; charset=utf-8", None]
)
def test_put_bytes_拒绝不合格的_Content_Type(storage, fake, ctype):
    with pytest.raises(InvalidStorageInput):
        storage.put_bytes(session_attachment_key(SESSION, SHA), b"x", ctype)
    assert fake.put_calls == []


def test_put_bytes_拒绝非字节内容(storage, fake):
    with pytest.raises(InvalidStorageInput):
        storage.put_bytes(session_attachment_key(SESSION, SHA), "text", "image/png")
    assert fake.put_calls == []


# ---------------------------------------------------------------- 预签名有效期


def test_预签名_默认有效期_600_秒(storage, fake):
    url = storage.presigned_url(model_file_key(SESSION, JOB, "p", "GLB"))
    assert DEFAULT_PRESIGN_EXPIRES_S == 600
    assert fake.presign_calls[-1]["Expired"] == 600
    assert url.startswith("https://")


def test_预签名_超过上限时截断(storage, fake):
    storage.presigned_url(model_file_key(SESSION, JOB, "p", "GLB"), expires_s=10**6)
    assert fake.presign_calls[-1]["Expired"] == MAX_PRESIGN_EXPIRES_S


def test_预签名_上限以内原样使用(storage, fake):
    storage.presigned_url(model_file_key(SESSION, JOB, "p", "GLB"), expires_s=120)
    assert fake.presign_calls[-1]["Expired"] == 120


@pytest.mark.parametrize("bad", [0, -1, 1.5, "600", None, True])
def test_预签名_非正整数被拒绝(storage, fake, bad):
    with pytest.raises(InvalidStorageInput):
        storage.presigned_url(model_file_key(SESSION, JOB, "p", "GLB"), expires_s=bad)
    assert fake.presign_calls == []


# ---------------------------------------------------------------- 错误转换与脱敏


def test_SDK_服务端错误转为_StorageError_且消息不含密钥和签名(storage, fake):
    leak = f"https://{BUCKET}.cos.ap-guangzhou.myqcloud.com/k?q-sign-algorithm=sha1&q-ak={SECRET_ID}&sign=deadbeef"
    fake.raise_on["get_presigned_download_url"] = CosServiceError(
        "GET", f"<Error><Message>{leak}</Message><Code>AccessDenied</Code></Error>", 403
    )
    with pytest.raises(StorageError) as info:
        storage.presigned_url(model_file_key(SESSION, JOB, "p", "GLB"))
    text = str(info.value)
    assert SECRET_ID not in text
    assert SECRET_KEY not in text
    assert BUCKET not in text
    assert "sign=" not in text
    assert "https://" not in text
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__ is True


def test_SDK_客户端错误转为_StorageError_且消息不含细节(storage, fake):
    fake.raise_on["put_object"] = CosClientError(
        f"timeout connecting to {BUCKET} with {SECRET_KEY}"
    )
    with pytest.raises(StorageError) as info:
        storage.put_bytes(session_attachment_key(SESSION, SHA), b"x", "image/png")
    assert SECRET_KEY not in str(info.value)
    assert BUCKET not in str(info.value)
    assert info.value.__cause__ is None


def test_404_转为_ObjectNotFound_不是普通_StorageError(storage, fake):
    fake.raise_on["object_exists"] = CosServiceError("HEAD", "", 404)
    with pytest.raises(ObjectNotFound):
        storage.exists(session_attachment_key(SESSION, SHA))


def test_错误消息包含状态码和错误码(storage, fake):
    fake.raise_on["get_object"] = CosServiceError(
        "GET", "<Error><Code>AccessDenied</Code></Error>", 403
    )
    with pytest.raises(StorageError) as info:
        storage.get_bytes(session_attachment_key(SESSION, SHA))
    assert "403" in str(info.value)


def test_配置缺失时构造失败且不泄露配置值(monkeypatch):
    monkeypatch.setenv("COS_BUCKET", "")
    monkeypatch.setenv("COS_REGION", "ap-guangzhou")
    monkeypatch.setenv("COS_SECRET_ID", SECRET_ID)
    monkeypatch.setenv("COS_SECRET_KEY", SECRET_KEY)
    from app.config import get_settings

    get_settings.cache_clear()
    try:
        with pytest.raises(StorageError) as info:
            CosStorage(client=object())
        assert "COS_BUCKET" in str(info.value)
        assert SECRET_ID not in str(info.value)
    finally:
        get_settings.cache_clear()


# ---------------------------------------------------------------- 附件


def test_附件_ID_由本地_sha256_计算():
    assert attachment_id(PNG) == "sha256:" + hashlib.sha256(PNG).hexdigest()


def test_附件_put_返回_sha256_ID_并写入布局键(storage, fake):
    attachment = put_attachment(SESSION, PNG, "image/png", storage=storage)
    digest = hashlib.sha256(PNG).hexdigest()
    assert attachment == f"sha256:{digest}"
    key = f"sessions/{SESSION}/attachments/{digest}"
    assert fake.objects[key] == PNG
    assert fake.put_calls == [
        {"Bucket": BUCKET, "Key": key, "ContentType": "image/png"}
    ]


def test_附件_相同内容只上传一次_去重(storage, fake):
    first = put_attachment(SESSION, JPEG, "image/jpeg", storage=storage)
    second = put_attachment(SESSION, JPEG, "image/jpeg", storage=storage)
    assert first == second
    assert len(fake.put_calls) == 1


def test_附件_不同会话各自上传(storage, fake):
    other = "sess-ffffffffffffffff"
    put_attachment(SESSION, WEBP, "image/webp", storage=storage)
    put_attachment(other, WEBP, "image/webp", storage=storage)
    assert len(fake.put_calls) == 2


def test_附件_支持三种图片类型(storage, fake):
    assert ALLOWED_MEDIA_TYPES == frozenset({"image/png", "image/jpeg", "image/webp"})
    put_attachment(SESSION, PNG, "image/png", storage=storage)
    put_attachment(SESSION, JPEG, "image/jpeg", storage=storage)
    put_attachment(SESSION, WEBP, "image/webp", storage=storage)


@pytest.mark.parametrize(
    "media_type",
    [
        "image/gif",
        "image/svg+xml",
        "application/octet-stream",
        "image/bmp",
        "",
        "IMAGE/PNG",
        "image/png; x=1",
    ],
)
def test_附件_不允许的媒体类型被拒绝(storage, fake, media_type):
    with pytest.raises(InvalidStorageInput):
        put_attachment(SESSION, PNG, media_type, storage=storage)
    assert fake.put_calls == []


def test_附件_声明与文件头不符被拒绝(storage, fake):
    with pytest.raises(InvalidStorageInput):
        put_attachment(SESSION, PNG, "image/jpeg", storage=storage)
    with pytest.raises(InvalidStorageInput):
        put_attachment(SESSION, b"not an image at all", "image/png", storage=storage)
    assert fake.put_calls == []


def test_附件_空内容被拒绝(storage, fake):
    with pytest.raises(InvalidStorageInput):
        put_attachment(SESSION, b"", "image/png", storage=storage)
    assert fake.put_calls == []


def test_附件_大小上限_12_MiB_与_lib_images_js_一致(storage, fake):
    assert MAX_ATTACHMENT_BYTES == 12 * 1024 * 1024
    exact = PNG + b"\x00" * (MAX_ATTACHMENT_BYTES - len(PNG))
    put_attachment(SESSION, exact, "image/png", storage=storage)
    assert len(fake.put_calls) == 1

    over = exact + b"\x00"
    with pytest.raises(InvalidStorageInput):
        put_attachment(SESSION, over, "image/png", storage=storage)
    assert len(fake.put_calls) == 1


def test_附件_非法会话_ID_被拒绝(storage, fake):
    with pytest.raises(InvalidStorageInput):
        put_attachment("../../etc", PNG, "image/png", storage=storage)
    assert fake.put_calls == []


def test_附件_非字节输入被拒绝(storage, fake):
    with pytest.raises(InvalidStorageInput):
        put_attachment(SESSION, "not bytes", "image/png", storage=storage)  # type: ignore[arg-type]


def test_sniff_media_type_识别三种格式():
    assert sniff_media_type(PNG) == "image/png"
    assert sniff_media_type(JPEG) == "image/jpeg"
    assert sniff_media_type(WEBP) == "image/webp"
    assert sniff_media_type(b"GIF89a" + b"\x00" * 10) is None
    assert sniff_media_type(b"") is None


def test_InvalidStorageInput_是_StorageError_和_ValueError():
    assert issubclass(InvalidStorageInput, StorageError)
    assert issubclass(InvalidStorageInput, ValueError)
