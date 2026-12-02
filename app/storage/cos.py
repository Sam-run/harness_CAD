"""腾讯云 COS 的薄封装（docs/web-migration.md 5、6.1、6.6）。

只提供四个操作：上传字节、读取字节、判断是否存在、生成预签名下载地址。
所有键先经过 keys.validate_key，所以只能写入文档定义的布局。

SDK 异常统一转为 StorageError。错误消息只含 HTTP 状态码和 COS 错误码，
不含密钥、存储桶名、对象键或签名 URL。转换时用 ``from None`` 切断异常链，
避免 SDK 异常里的请求地址被打印到日志。

SDK（cos-python-sdk-v5，导入名 qcloud_cos）在构造真实客户端时才导入，
测试和只读取配置的代码路径都不需要它。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache
from typing import Any, Protocol

from app.config import Settings, get_settings
from app.storage.errors import InvalidStorageInput, ObjectNotFound, StorageError
from app.storage.keys import validate_key

# 预签名地址的默认有效期（秒），与任务清单中的要求一致。
DEFAULT_PRESIGN_EXPIRES_S = 600

# 预签名有效期的上限（秒）。文档没有给出上限，1 小时是假设，待确认。
# 超过上限的请求会被截断到这个值，而不是报错。
MAX_PRESIGN_EXPIRES_S = 3600

# 读取对象时每块的大小。
_READ_CHUNK_BYTES = 64 * 1024

# Content-Type 的基本格式：type/subtype，不允许空白和控制字符，防止响应头注入。
_CONTENT_TYPE_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*"
)


class CosClient(Protocol):
    """这里用到的 SDK 方法。CosS3Client 满足这个协议；测试用假客户端满足它。"""

    def put_object(self, Bucket: str, Body: bytes, Key: str, **kwargs: Any) -> Any: ...

    def get_object(self, Bucket: str, Key: str, **kwargs: Any) -> Any: ...

    def object_exists(self, Bucket: str, Key: str) -> bool: ...

    def get_presigned_download_url(
        self, Bucket: str, Key: str, Expired: int = ...
    ) -> str: ...


def _missing_config(settings: Settings, names: Iterable[str]) -> list[str]:
    """返回为空的 COS 配置项的环境变量名。不返回值，所以不会泄露密钥。"""
    empty: list[str] = []
    for name in names:
        value = getattr(settings, name)
        text = value.get_secret_value() if hasattr(value, "get_secret_value") else value
        if not text:
            empty.append(name.upper())
    return empty


def _build_sdk_client(settings: Settings) -> CosClient:
    """按配置创建 SDK 客户端。缺配置或缺 SDK 时抛出 StorageError。"""
    missing = _missing_config(
        settings, ("cos_bucket", "cos_region", "cos_secret_id", "cos_secret_key")
    )
    if missing:
        raise StorageError(f"COS 配置不完整，未设置：{'、'.join(missing)}")
    try:
        from qcloud_cos import CosConfig, CosS3Client
    except ImportError as exc:
        raise StorageError("未安装 cos-python-sdk-v5，无法连接 COS") from exc
    config = CosConfig(
        Region=settings.cos_region,
        SecretId=settings.cos_secret_id.get_secret_value(),
        SecretKey=settings.cos_secret_key.get_secret_value(),
        Scheme="https",
    )
    return CosS3Client(config)


def _translate(exc: Exception) -> StorageError:
    """把 SDK 异常转为 StorageError。返回的消息不含 SDK 原始消息。

    SDK 的 CosServiceError 带有状态码和错误码，只取这两项。
    404 转为 ObjectNotFound，调用方可以据此区分“不存在”和其他失败。
    """
    status = getattr(exc, "get_status_code", None)
    code = getattr(exc, "get_error_code", None)
    if callable(status) and callable(code):
        status_code = status()
        error_code = code()
        if status_code == 404:
            return ObjectNotFound("COS 中没有这个对象")
        return StorageError(f"COS 请求失败（HTTP {status_code}，错误码 {error_code}）")
    return StorageError("COS 客户端错误，请检查网络和配置")


class CosStorage:
    """COS 存储。测试时通过 client 参数注入假客户端，此时不读取真实密钥。"""

    def __init__(
        self, client: CosClient | None = None, bucket: str | None = None
    ) -> None:
        # 注入了客户端和存储桶时完全不读取配置，所以测试不需要环境变量，也不会碰到真实密钥。
        if client is not None and bucket is not None:
            self._bucket = bucket
            self._client = client
            return
        settings = get_settings()
        self._bucket = settings.cos_bucket if bucket is None else bucket
        if not self._bucket:
            raise StorageError("COS 配置不完整，未设置：COS_BUCKET")
        self._client = client if client is not None else _build_sdk_client(settings)

    def put_bytes(self, key: str, data: bytes, content_type: str) -> None:
        """上传字节到 key。key 必须符合存储布局。"""
        validate_key(key)
        if not isinstance(data, (bytes, bytearray)):
            raise InvalidStorageInput("上传内容必须是字节")
        if not isinstance(content_type, str) or not _CONTENT_TYPE_RE.fullmatch(
            content_type
        ):
            raise InvalidStorageInput("Content-Type 格式不对")
        try:
            self._client.put_object(
                Bucket=self._bucket,
                Body=bytes(data),
                Key=key,
                ContentType=content_type,
            )
        except Exception as exc:  # noqa: BLE001 - 所有 SDK 异常都统一转换
            raise _translate(exc) from None

    def get_bytes(self, key: str) -> bytes:
        """读取 key 的全部内容。对象不存在时抛出 ObjectNotFound。"""
        validate_key(key)
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=key)
            body = response["Body"]
            return b"".join(body.get_stream(chunk_size=_READ_CHUNK_BYTES))
        except Exception as exc:  # noqa: BLE001
            raise _translate(exc) from None

    def exists(self, key: str) -> bool:
        """判断 key 是否存在。"""
        validate_key(key)
        try:
            return bool(self._client.object_exists(Bucket=self._bucket, Key=key))
        except Exception as exc:  # noqa: BLE001
            raise _translate(exc) from None

    def presigned_url(
        self, key: str, expires_s: int = DEFAULT_PRESIGN_EXPIRES_S
    ) -> str:
        """生成下载用的预签名地址。

        expires_s 必须是正整数。超过 MAX_PRESIGN_EXPIRES_S 时截断到上限。
        返回值含签名参数，调用方应只把它交给用户，不要写入日志。
        """
        validate_key(key)
        if (
            isinstance(expires_s, bool)
            or not isinstance(expires_s, int)
            or expires_s <= 0
        ):
            raise InvalidStorageInput("预签名有效期必须是正整数（秒）")
        expires = min(expires_s, MAX_PRESIGN_EXPIRES_S)
        try:
            return self._client.get_presigned_download_url(
                Bucket=self._bucket, Key=key, Expired=expires
            )
        except Exception as exc:  # noqa: BLE001
            raise _translate(exc) from None


@lru_cache(maxsize=1)
def get_storage() -> CosStorage:
    """进程内共用的 COS 存储，首次调用时按配置创建。"""
    return CosStorage()
