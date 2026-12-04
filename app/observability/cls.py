"""腾讯云 CLS 日志上报。

把结构化事件（Kimi 请求与响应、FreeCAD 任务结果）经 tencentcloud-cls-sdk-python 写入 CLS 日志主题。

设计原则：
* 未配置 CLS 时完全不做任何事，不影响本地日志和业务流程。
* 上报在后台线程里执行，失败只写本地 logging，绝不抛出到业务代码。
* 上报内容里不放密钥、数据库连接串、完整的 Kimi 请求头或网关地址。
* 内容过长时截断，避免单条日志超过 CLS 的单条大小限制。

写入走官方云 API 的 UploadLog（tencentcloud-sdk-python-cls）。body 是 pb 的 LogGroupList，不压缩。
没有用 tencentcloud-cls-sdk-python 的 put_log_raw：它发送的 /structuredlog 请求体在服务端解析失败
（Decompress failed / Content parse error），官方 UploadLog 已验证可写入。
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

# 单个字段的最大长度（字符）。Kimi 原始输出和 FreeCAD 日志可能很长，超过部分截断。
FIELD_LIMIT = 8000
# 后台队列长度。队列满时丢弃新事件并计数，防止内存无限增长。
QUEUE_SIZE = 5000
# 每批最多上报的条数。
BATCH_SIZE = 100

_FLUSH_INTERVAL_S = 2.0
_SENTINEL = object()


def _clip(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= FIELD_LIMIT else text[:FIELD_LIMIT] + f"…（已截断，原长 {len(text)} 字符）"


class CLSReporter:
    """把事件放进后台队列，由后台线程批量写入 CLS。"""

    def __init__(self, *, client: Any, topic_id: str, source: str) -> None:
        self._client = client
        self._topic_id = topic_id
        self._source = source
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=QUEUE_SIZE)
        self._dropped = 0
        self._thread = threading.Thread(target=self._run, name="cls-reporter", daemon=True)
        self._thread.start()

    def emit(self, event: str, **fields: Any) -> None:
        """记录一个事件。不阻塞，不抛异常。"""
        record = {"event": event, **{k: _clip(v) for k, v in fields.items()}}
        try:
            self._queue.put_nowait((time.time(), record))
        except queue.Full:
            self._dropped += 1

    def close(self, timeout_s: float = 5.0) -> None:
        """进程退出前调用，尽量把队列里的事件发完。"""
        try:
            self._queue.put_nowait(_SENTINEL)
        except queue.Full:
            return
        self._thread.join(timeout=timeout_s)

    def _run(self) -> None:
        while True:
            batch: list[tuple[float, dict[str, str]]] = []
            done = False
            try:
                item = self._queue.get(timeout=_FLUSH_INTERVAL_S)
            except queue.Empty:
                continue
            if item is _SENTINEL:
                done = True
            else:
                batch.append(item)
            while len(batch) < BATCH_SIZE and not done:
                try:
                    nxt = self._queue.get_nowait()
                except queue.Empty:
                    break
                if nxt is _SENTINEL:
                    done = True
                else:
                    batch.append(nxt)
            if batch:
                self._send(batch)
            if done:
                return

    def _send(self, batch: list[tuple[float, dict[str, str]]]) -> None:
        try:
            from app.observability.harness_cad_cls_pb2 import LogGroup, LogGroupList

            group = LogGroup()
            group.source = self._source
            group.filename = "harness-cad"
            for ts, record in batch:
                log = group.logs.add()
                log.time = int(ts)
                for key, value in record.items():
                    content = log.contents.add()
                    content.key = key
                    content.value = value
            glist = LogGroupList()
            glist.logGroupList.append(group)
            if self._dropped:
                logger.warning("CLS 队列已满，丢弃 %d 条事件", self._dropped)
                self._dropped = 0
            from tencentcloud.cls.v20201016 import models

            req = models.UploadLogRequest()
            req.TopicId = self._topic_id
            self._client.UploadLog(req, glist.SerializeToString())
        except Exception as exc:  # noqa: BLE001 — 上报失败只记本地，不影响业务
            logger.warning("CLS 上报失败：%s", type(exc).__name__)


_reporter: CLSReporter | None = None


def configure(settings: Any) -> CLSReporter | None:
    """根据配置创建上报器。缺少任一必需项时返回 None。

    cls_endpoint 取地域，例如 ap-beijing。官方 UploadLog 走 cls.tencentcloudapi.com 并用 TC3 签名。
    """
    global _reporter
    if _reporter is not None:
        return _reporter
    region = getattr(settings, "cls_region", "").strip()
    topic_id = getattr(settings, "cls_topic_id", "").strip()
    secret_id = settings.cls_secret_id.get_secret_value().strip()
    secret_key = settings.cls_secret_key.get_secret_value().strip()
    if not (region and topic_id and secret_id and secret_key):
        return None
    try:
        from tencentcloud.cls.v20201016 import cls_client
        from tencentcloud.common import credential
        from tencentcloud.common.profile.client_profile import ClientProfile
        from tencentcloud.common.profile.http_profile import HttpProfile

        cred = credential.Credential(secret_id, secret_key)
        http = HttpProfile(endpoint="cls.tencentcloudapi.com")
        client = cls_client.ClsClient(cred, region, ClientProfile(httpProfile=http))
    except Exception as exc:  # noqa: BLE001 — 启动时失败只记本地，服务照常运行
        logger.warning("CLS 客户端初始化失败：%s", type(exc).__name__)
        return None
    _reporter = CLSReporter(client=client, topic_id=topic_id, source="harness-cad")
    return _reporter


def get_reporter() -> CLSReporter | None:
    return _reporter


def emit(event: str, **fields: Any) -> None:
    """全局事件入口。未配置 CLS 时什么也不做。"""
    if _reporter is not None:
        _reporter.emit(event, **fields)
