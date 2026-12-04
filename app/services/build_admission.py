"""建模准入：提交建模之前检查并发，超限时拒绝，避免队列无限增长。

FreeCAD 节点只有一个 worker，按提交时间先进先出，一批建模约十几步。没有登录限制时，任何人都能反复提交，
排在后面的人要等前面所有步骤跑完。这里按"正在运行的建模任务"数限制三层：

* 同一会话最多 1 个：同一个会话里同时跑两批没有意义，它们改的是同一份模型。返回 409。
* 同一客户端地址最多 max_per_client 个：防止一个人占满队列。返回 429。
* 全局最多 max_active 个：节点的总排队量上限。返回 503，让页面提示稍后再试。

计数来自 AnalysisTaskRegistry 里状态为 running 的建模任务，所以任务结束（成功、失败、超时）后名额自动释放，
不需要单独的释放步骤。计数只在当前进程内有效，与任务注册表的范围一致（见 app/services/analysis_jobs.py）。
同一个办公室的人共用一个出口地址时，会共用 max_per_client 个名额，人多时调高 BUILD_MAX_PER_CLIENT。
"""

from __future__ import annotations

from app.services.analysis_jobs import AnalysisTaskRegistry

SESSION_BUSY_MESSAGE = "这个会话已有建模在进行，请等它结束后再提交"
CLIENT_BUSY_MESSAGE = "你同时进行的建模太多了，请等其中一个结束后再提交"
NODE_BUSY_MESSAGE = "建模队列已满，请稍后再试"

# 全局和客户端超限时，建议页面等多久再试（秒）。一批建模通常不到一分钟，取保守值。
RETRY_AFTER_S = 30


class BuildRejected(Exception):
    """准入被拒绝。status_code 是应返回的 HTTP 状态码，detail 是给用户看的中文说明。"""

    def __init__(self, status_code: int, detail: str, retry_after_s: int | None = None) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.retry_after_s = retry_after_s


def check_build_admission(
    registry: AnalysisTaskRegistry,
    *,
    session_id: str,
    client: str,
    max_active: int,
    max_per_client: int,
) -> None:
    """检查能否再提交一个建模任务。不能时抛出 BuildRejected，可以时什么都不做。

    调用方必须在检查之后、registry.start 之前不插入 await，否则两个请求可能同时通过检查。
    """
    if registry.count_running("build", session_id=session_id) >= 1:
        raise BuildRejected(409, SESSION_BUSY_MESSAGE)
    if registry.count_running("build", client=client) >= max_per_client:
        raise BuildRejected(429, CLIENT_BUSY_MESSAGE, RETRY_AFTER_S)
    if registry.count_running("build") >= max_active:
        raise BuildRejected(503, NODE_BUSY_MESSAGE, RETRY_AFTER_S)
