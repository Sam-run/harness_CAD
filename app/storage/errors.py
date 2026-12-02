"""对象存储的异常类型。

消息面向用户（中文），且不含密钥、存储桶名、对象键或签名 URL。
"""

from __future__ import annotations


class StorageError(Exception):
    """COS 操作失败，或存储层的配置不完整。"""


class ObjectNotFound(StorageError):
    """对象不存在（COS 返回 404）。"""


class InvalidStorageInput(StorageError, ValueError):
    """输入不符合对象键、附件或预签名有效期的规则。调用前就会拒绝，不会发出任何请求。"""
