"""任务进度：从 FreeCAD 任务记录推导每个计划步骤的状态，并同步任务状态。

移植自 lib/progress.js。进度的事实来源仍是 FreeCAD 任务记录，模型不上报进度。

与 lib/progress.js 的差别：
- 任务记录通过注入的 FreecadReader 读取（沙箱内的任务存储），不读本地目录。
  FreecadReader 是鸭子类型：read_records(since_ms)、verify_dir()，由沙箱层实现。
- 任务通过 JobRepository 读写（见 app.services.jobs），函数第一个参数是 repo。
- 同步不再写结果清单文件（文档 6.1、6.6）。清单由 app.services.result.build_result 生成，API 直接返回。
- 时间统一用毫秒（字段名 submitted_ms、started_ms、finished_ms），与 JS 的 submittedMs 等对应。
"""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from app.contracts import (
    TUNABLE_ARGUMENTS,
    expected_solids,
    pending_confirmations,
    plan_facts,
)
from app.services.jobs import JobError, list_jobs, load_job, mutate_job, state_path

MAX_REPAIRS = 3
# 同一步骤的任务记录达到这个数，说明已经重试了很多次，提示模型停下来
MAX_ATTEMPTS_PER_STEP = MAX_REPAIRS + 1
# 保留多少份被替换掉的旧计划
MAX_PLAN_HISTORY = 10

# 预览只是辅助：它失败或没做，不阻塞任务完成，也不会让任务进入 FAILED
OPTIONAL_TOOLS = frozenset({"cad_render_preview"})
# 不改几何的工具。它们的结果依赖当时的几何，几何变了就作废；其余工具完成后就是几何变更
READ_ONLY_TOOLS = frozenset({"cad_validate", "cad_export", "cad_render_preview"})
# 需要同步状态的任务状态
SYNCABLE = frozenset({"MODELING", "VALIDATING", "REVIEWING", "EXPORTING", "COMPLETED", "FAILED", "REPAIRING"})
IN_FLIGHT = frozenset({"QUEUED", "RUNNING"})


class FreecadReader(Protocol):
    """读取 FreeCAD 任务存储的接口，由沙箱层实现（见 app.sandbox）。"""

    async def read_records(self, since_ms: float) -> list[dict[str, Any]] | None:
        """返回 since_ms 之后提交的任务记录，按提交时间升序。任务目录不存在时返回 None。"""
        ...

    async def verify_dir(self) -> dict[str, Any]:
        """核对 Node 侧看到的目录就是 FreeCAD 执行器写入的目录。返回 ok、reason、message、detail。"""
        ...


@dataclass
class Derived:
    """derive_progress 的结果。rows 每项：step_id、tool、optional、status、attempts、fc_job_id、error、
    submitted_ms、started_ms、finished_ms。status 为 COMPLETED、FAILED、RUNNING、QUEUED、STALE 或 PENDING。
    extra 是不属于任何一步的任务记录（追加的修改、修复动作）。"""

    rows: list[dict[str, Any]]
    extra: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    last_change_ms: float = 0.0


@dataclass
class ReviewGate:
    """预览自评闸门。status 为 off、no_render、not_reviewed、blocked、passed、accepted 或 skipped。"""

    enabled: bool
    open: bool
    status: str
    render_id: str | None
    review: dict[str, Any] | None


@dataclass
class SyncResult:
    job: dict[str, Any]
    derived: Derived | None
    available: bool
    problem: str | None
    records: list[dict[str, Any]] | None = None
    # 同步期间被重新规划：derived 和 records 属于旧计划，不能用来写结果清单
    replanned: bool = False
    # 这次同步是否写入了任务。JS 版用 updated_at 是否变化判断，毫秒精度下同一毫秒的两次写入会被误判为没变，这里直接记录
    changed: bool = False


def now_ms() -> float:
    return time.time() * 1000


def parse_iso_ms(value: Any) -> float | None:
    """解析 ISO 8601 时间为毫秒。无效或为空返回 None。没有时区的按 UTC 处理（JS 版按本地时间）。"""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp() * 1000


def _iso_from_ms(ms: float) -> str:
    # 与 JS Date.toISOString() 同格式
    return datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _now_iso() -> str:
    return _iso_from_ms(now_ms())


def _str_or_empty(value: Any) -> str:
    """JS 的 String(x ?? '')"""
    return "" if value is None else str(value)


def _or(first: Any, second: Any) -> Any:
    """JS 的 ??：first 为 None 时取 second"""
    return first if first is not None else second


def _args(step: Any) -> dict[str, Any]:
    arguments = step.get("arguments") if isinstance(step, dict) else None
    return arguments if isinstance(arguments, dict) else {}


def _text(value: Any, limit: int) -> str | None:
    """字符串截断到 limit；不是字符串返回 None（对应 JS 的 text()）"""
    return value[:limit] if isinstance(value, str) else None


def is_optional(step: dict[str, Any]) -> bool:
    return step.get("tool") in OPTIONAL_TOOLS


def repairs_left(job: dict[str, Any]) -> int:
    return max(0, MAX_REPAIRS - (job.get("repairs") or 0))


def _same(expected: Any, actual: Any) -> bool:
    """JS 的 ===：布尔值不等于 1 或 0，None 只等于 None。"""
    if isinstance(expected, bool) or isinstance(actual, bool) or expected is None or actual is None:
        return expected is actual
    return expected == actual


def covers(expected: Any, actual: Any, ignore: frozenset[str] = frozenset()) -> bool:
    """expected 的每一项都出现在 actual 里且相等（对象递归，数组要求等长逐项）。actual 可以有额外的键。

    用来判断计划步骤的参数是否被某次 FreeCAD 任务覆盖：MCP 会补默认值（如 overwrite=false），这些额外键不影响匹配。
    ignore 是最外层对象里不比较的键，只对最外层生效，嵌套的对象仍然逐项比较。
    """
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(expected) == len(actual)
            and all(covers(value, actual[index]) for index, value in enumerate(expected))
        )
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        return all(key in ignore or (key in actual and covers(value, actual[key])) for key, value in expected.items())
    return _same(expected, actual)


def last_geometry_change_ms(records: list[dict[str, Any]]) -> float:
    """最近一次完成的几何变更（创建、阵列、装配、修改）的结束时间。没有则为 0"""
    latest = 0.0
    for record in records:
        if record.get("state") == "COMPLETED" and record.get("tool") not in READ_ONLY_TOOLS:
            latest = max(latest, _or(record.get("finished_ms"), record.get("submitted_ms")) or 0.0)
    return latest


def derive_progress(plan: dict[str, Any], all_records: list[dict[str, Any]]) -> Derived:
    """把任务记录对应到计划步骤，推导每一步的状态。纯函数，不读任何文件。records 按提交时间升序。"""
    steps = plan["steps"]
    # 同一个 FreeCAD 存储里可能还有别的任务在建别的文档，不属于这个计划
    documents = {d for d in (_args(s).get("document") for s in steps) if isinstance(d, str)}
    records = all_records
    if documents:
        records = [r for r in records if isinstance(_args(r).get("document"), str) and _args(r)["document"] in documents]
    # CANCELLED：同一批里前面的步骤失败，它根本没有执行。当作没有提交过，步骤保持待做，重新提交即可
    records = [r for r in records if r.get("state") != "CANCELLED"]

    assigned: list[list[dict[str, Any]]] = [[] for _ in steps]
    extra: list[dict[str, Any]] = []
    for record in records:
        # 修复可以自行调整的参数（见 TUNABLE_ARGUMENTS）不参与认领：重做用了新值，仍然是计划里的这一步。
        # 校验期望、尺寸、数量这些不在名单里，仍然要和计划一致
        candidates = [
            index
            for index, step in enumerate(steps)
            if step.get("tool") == record.get("tool")
            and covers(step.get("arguments"), record.get("arguments"), TUNABLE_ARGUMENTS)
        ]
        # 计划里有完全相同的两步（例如两次校验）时，按顺序各认领一条已完成的记录
        open_index = next(
            (i for i in candidates if not any(r.get("state") == "COMPLETED" for r in assigned[i])),
            None,
        )
        target = open_index if open_index is not None else (candidates[0] if candidates else None)
        if target is None:
            extra.append(record)
        else:
            assigned[target].append(record)

    last_change = last_geometry_change_ms(records)

    def fresh(record: dict[str, Any]) -> bool:
        if record.get("tool") not in READ_ONLY_TOOLS:
            return True
        return (_or(record.get("started_ms"), record.get("submitted_ms")) or 0.0) >= last_change

    rows: list[dict[str, Any]] = []
    for index, step in enumerate(steps):
        recs = assigned[index]
        # 完成过且仍然有效的记录优先：之后重复提交同一步骤失败（如“组件已存在”）不会破坏已有结果
        done = next((r for r in reversed(recs) if r.get("state") == "COMPLETED" and fresh(r)), None)
        last = recs[-1] if recs else None
        if done is not None:
            status, record = "COMPLETED", done
        elif last is not None and last.get("state") in IN_FLIGHT:
            status, record = last["state"], last
        elif last is not None and last.get("state") == "FAILED":
            status, record = "FAILED", last
        elif last is not None:
            status, record = "STALE", last
        else:
            status, record = "PENDING", None
        rows.append(
            {
                "step_id": step.get("step_id"),
                "tool": step.get("tool"),
                "optional": is_optional(step),
                "status": status,
                "attempts": len(recs),
                "fc_job_id": record.get("id") if record is not None else None,
                "error": record.get("error") if status == "FAILED" else None,
                "submitted_ms": record.get("submitted_ms") if record is not None else None,
                "finished_ms": record.get("finished_ms") if record is not None else None,
                "started_ms": record.get("started_ms") if record is not None else None,
            }
        )

    warnings: list[str] = []
    validated = next((r for r in rows if r["tool"] == "cad_validate" and r["status"] == "COMPLETED"), None)
    exported = next((r for r in rows if r["tool"] == "cad_export" and r["status"] == "COMPLETED"), None)
    if exported is not None and validated is not None:
        exported_at = _or(exported["started_ms"], exported["submitted_ms"])
        validated_at = _or(validated["started_ms"], validated["submitted_ms"])
        if exported_at is not None and validated_at is not None and exported_at < validated_at:
            warnings.append("导出发生在校验之前，导出的文件没有经过几何检查")
    over_tried = [
        r
        for r in rows
        if not r["optional"] and r["status"] == "FAILED" and r["attempts"] >= MAX_ATTEMPTS_PER_STEP
    ]
    for row in over_tried:
        warnings.append(f"步骤 {row['step_id']} 已经尝试 {row['attempts']} 次仍然失败，应停止重试并向用户报告")
    return Derived(rows=rows, extra=extra, warnings=warnings, last_change_ms=last_change)


def review_gate(job: dict[str, Any], rows: list[dict[str, Any]]) -> ReviewGate:
    """预览自评闸门：校验之后、导出之前，预览图要先被评过，评出严重问题的要等用户决定。

    只对新计划启用（job.review_gate 为 True），旧任务不受影响。
    自评和决定都绑定在某一次渲染上（FreeCAD 任务 ID）：模型改过或重新渲染后，旧的自评和决定不再算数。
    """
    if job.get("review_gate") is not True:
        return ReviewGate(enabled=False, open=True, status="off", render_id=None, review=None)
    render = next((r for r in rows if r["tool"] == "cad_render_preview"), None)
    render_id = render.get("fc_job_id") if render is not None and render["status"] == "COMPLETED" else None
    decision = job.get("review_decision")
    if not render_id:
        # 没有可用的预览（没渲染、渲染失败、渲染之后模型又改了）：只有用户明确决定跳过才放行
        if decision is not None and decision.get("decision") == "skipped" and decision.get("fc_job_id") is None:
            return ReviewGate(enabled=True, open=True, status="skipped", render_id=None, review=None)
        return ReviewGate(enabled=True, open=False, status="no_render", render_id=None, review=None)

    review = next(
        (r for r in reversed(job.get("reviews") or []) if r.get("fc_job_id") == render_id),
        None,
    )
    has_major = any(i.get("severity") == "major" for i in ((review or {}).get("issues") or []))
    if review is not None and review.get("matches") is True and not has_major:
        return ReviewGate(enabled=True, open=True, status="passed", render_id=render_id, review=review)
    if (
        decision is not None
        and decision.get("fc_job_id") == render_id
        and decision.get("decision") in ("accepted", "skipped")
    ):
        return ReviewGate(enabled=True, open=True, status=decision["decision"], render_id=render_id, review=review)
    return ReviewGate(
        enabled=True,
        open=False,
        status="blocked" if review is not None else "not_reviewed",
        render_id=render_id,
        review=review,
    )


def _stage_of_rows(rows: list[dict[str, Any]], job: dict[str, Any]) -> str:
    """没有失败时，由下一个没完成的必做步骤决定任务处在哪个阶段。
    导出和“完成”都要等预览自评闸门放行，没放行时停在 REVIEWING。"""
    nxt = next((r for r in rows if not r["optional"] and r["status"] != "COMPLETED"), None)
    held = not review_gate(job, rows).open
    if nxt is None:
        return "REVIEWING" if held else "COMPLETED"
    if nxt["tool"] == "cad_validate":
        return "VALIDATING"
    if nxt["tool"] == "cad_export":
        return "REVIEWING" if held else "EXPORTING"
    return "MODELING"


def target_state(job: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    """根据推导结果决定任务应处的状态。
    修复中的任务：失败的还是修复开始前就已经记录的那个 FreeCAD 任务，说明修复还没动手，保持 REPAIRING；
    出现了新的失败任务才回到 FAILED。按任务 ID 判断，不比较时间，Node 与 FreeCAD 的时钟不必一致。
    """
    failed = next((r for r in rows if not r["optional"] and r["status"] == "FAILED"), None)
    if failed is not None:
        baseline = job.get("repair_baseline") or []
        if job.get("state") == "REPAIRING" and failed.get("fc_job_id") and failed["fc_job_id"] in baseline:
            return "REPAIRING"
        return "FAILED"
    return _stage_of_rows(rows, job)


def _js_text(value: Any) -> str:
    """模板字符串里的值：None 显示为 "null"，与 JS 一致"""
    return "null" if value is None else str(value)


def _compact_row(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"status": row["status"], "attempts": row["attempts"]}
    if row.get("fc_job_id"):
        out["fc_job_id"] = row["fc_job_id"]
    if row.get("error"):
        out["error"] = str(row["error"])[:500]
    if row.get("finished_ms"):
        out["at"] = _iso_from_ms(row["finished_ms"])
    return out


def _compact_extra(record: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"fc_job_id": record.get("id"), "tool": record.get("tool"), "state": record.get("state")}
    if record.get("error"):
        out["error"] = str(record["error"])[:300]
    return out


async def sync_job(
    repo: Any,
    reader: FreecadReader,
    job_id: str,
    *,
    check: dict[str, Any] | None = None,
) -> SyncResult:
    """同步一个任务：读 FreeCAD 任务记录，推导每一步的状态，更新任务记录。没有变化时不写。

    读之前先核对目录（reader.verify_dir）。核对不通过时任务保持原样，不推导任何进度。
    available 为 False 时 problem 是给模型和用户看的原因，调用方要如实转告。
    check 是已经核对过的结果，后台同步多个任务时只核对一次。
    """
    peek = await load_job(repo, job_id)
    if peek.get("plan") is None or peek.get("state") not in SYNCABLE:
        return SyncResult(job=peek, derived=None, available=True, problem=None)
    verified = check if check is not None else await reader.verify_dir()
    if not verified.get("ok"):
        return SyncResult(job=peek, derived=None, available=False, problem=verified.get("message"))
    since_ms = parse_iso_ms(peek.get("plan_at")) or parse_iso_ms(peek.get("created_at")) or 0.0
    records = await reader.read_records(since_ms)
    if records is None:
        return SyncResult(job=peek, derived=None, available=False, problem="读不到 FreeCAD 任务目录 jobs/")
    derived = derive_progress(peek["plan"], records)

    wrote = [False]

    def change(current: dict[str, Any]) -> dict[str, Any] | None:
        # 同步期间被重新规划了：这批记录对应的是旧计划，丢弃
        if current.get("plan_at") != peek.get("plan_at") or current.get("state") not in SYNCABLE:
            return None
        progress = {r["step_id"]: _compact_row(r) for r in derived.rows if r["status"] != "PENDING"}
        extra_jobs = [_compact_extra(r) for r in derived.extra]
        target = target_state(current, derived.rows)
        states = state_path(current["state"], target) or []
        failed = next((r for r in derived.rows if not r["optional"] and r["status"] == "FAILED"), None)
        if target == "FAILED" and failed is not None:
            error: str | None = f"步骤 {failed['step_id']}（{failed['tool']}）失败：{_js_text(failed['error'])}"[:1000]
        elif target == "REPAIRING":
            # 修复中保留被修复的那次错误作为上下文；其他非失败状态清掉
            error = current.get("error")
        else:
            error = None
        same = (
            not states
            and progress == current.get("progress")
            and extra_jobs == current.get("extra_jobs")
            and error == current.get("error")
        )
        if same:
            return None
        if target == "FAILED" and failed is not None:
            note = f"{failed['step_id']} 失败"
        elif target == "COMPLETED":
            note = "所有步骤已完成"
        elif target == "REVIEWING":
            note = "等待预览自评通过，或用户决定"
        else:
            note = "按 FreeCAD 任务记录同步"
        wrote[0] = True
        return {
            "patch": {"progress": progress, "extra_jobs": extra_jobs, "error": error},
            "states": states,
            "note": note,
        }

    job = await mutate_job(repo, job_id, change)
    # 同步期间被重新规划：derived 和 records 属于旧计划。调用方据此跳过清单，不能用它们写结果
    replanned = job.get("plan_at") != peek.get("plan_at")
    return SyncResult(
        job=job, derived=derived, available=True, problem=None, records=records, replanned=replanned, changed=wrote[0]
    )


async def sync_active_jobs(repo: Any, reader: FreecadReader, *, limit: int = 5) -> list[str]:
    """同步所有还在进行中的任务（后台定时调用）。返回记录有变化的任务 ID。单个任务出错不影响其他任务。"""
    jobs = [j for j in await list_jobs(repo) if j["state"] in SYNCABLE][:limit]
    if not jobs:
        return []
    check = await reader.verify_dir()  # 同一轮只核对一次
    changed: list[str] = []
    for summary in jobs:
        try:
            result = await sync_job(repo, reader, summary["job_id"], check=check)
            if result.changed:
                changed.append(summary["job_id"])
        except Exception:  # noqa: BLE001, S112 记录损坏或被删除：跳过，与 JS 版一致。保持原行为，不记日志
            continue
    return changed


def limit_message() -> str:
    return (
        f"已达到自动修复上限（{MAX_REPAIRS} 次）。请停止重试，把失败的步骤、错误信息和已尝试的修复如实告诉用户，"
        "由用户决定下一步"
    )


def _with_repaired_step(plan: dict[str, Any] | None, retry: dict[str, Any]) -> tuple[dict[str, Any], list[str]] | None:
    """把 retry_step 的参数写进计划里对应的步骤，返回 (计划副本, 说明)，原计划不改。找不到步骤时返回 None。

    装配方式（cad_assemble 的 mode）变了，最终实体数跟着变：校验的期望实体数按新计划重新推算，规则和 normalize_plan 相同。
    推算不出来（融合装配的实体数取决于几何）时保持原值，说明里写明，不悄悄放宽也不删除。
    """
    steps = (plan or {}).get("steps") or []
    index = next((i for i, s in enumerate(steps) if s.get("step_id") == retry.get("step_id")), None)
    if index is None:
        return None
    nxt = copy.deepcopy(plan)
    step = nxt["steps"][index]
    old_mode = _or(_args(step).get("mode"), "fuse")
    new_mode = _or(retry["arguments"].get("mode"), "fuse")
    step["arguments"] = copy.deepcopy(retry["arguments"])
    notes: list[str] = []
    validate_idx = next((i for i, s in enumerate(nxt["steps"]) if s.get("tool") == "cad_validate"), -1)
    if step.get("tool") == "cad_assemble" and old_mode != new_mode and validate_idx >= 0:
        validate = nxt["steps"][validate_idx]
        validation = nxt.get("validation")
        written = _or(_args(validate).get("expect_solids"), (validation or {}).get("expect_solids"))
        derived = expected_solids(nxt["steps"][:validate_idx], _args(validate).get("component_name"))
        if derived is not None:
            validate["arguments"]["expect_solids"] = derived
            if isinstance(validation, dict):
                validation["expect_solids"] = derived
            if written != derived:
                notes.append(f"装配方式 {old_mode} -> {new_mode}，实体数期望 {_or(written, '未写')} -> {derived}")
        else:
            notes.append(
                f"装配方式 {old_mode} -> {new_mode}，新的实体数推算不出来（融合后的实体数取决于几何），"
                f"校验仍按期望 {_or(written, '未写')} 检查；不符时要用户确认期望，不要自行放宽"
            )
    return nxt, notes


async def start_repair(
    repo: Any,
    job_id: str,
    entry: dict[str, Any],
    baseline: list[str] | None = None,
) -> dict[str, Any]:
    """FAILED -> REPAIRING，修复次数加一，并记录这次的修复方案。

    只有失败的任务能修复；达到上限时抛出 JobError，任务保持 FAILED。
    baseline 是修复开始时已经失败的 FreeCAD 任务 ID。
    """

    def change(job: dict[str, Any]) -> dict[str, Any]:
        if job["state"] != "FAILED":
            raise JobError(f"任务 {job_id} 当前是 {job['state']}，只有失败的任务才能修复")
        repairs = job.get("repairs") or 0
        if repairs >= MAX_REPAIRS:
            raise JobError(limit_message())
        now = _now_iso()
        # 不需要用户确认的方案会直接执行，计划里这一步的参数随之改成重做用的那一组。
        # 需要确认的方案还没有获批，不动计划
        retry = entry.get("retry_step")
        written = _with_repaired_step(job.get("plan"), retry) if retry and entry.get("needs_user") is not True else None
        return {
            "patch": {
                "repairs": repairs + 1,
                "repair_at": now,
                "repair_baseline": list(baseline or []),
                "repair_log": [*job.get("repair_log", []), {"at": now, **entry}][-10:],
                **({"plan": written[0]} if written is not None else {}),
            },
            "states": ["REPAIRING"],
            "note": f"第 {repairs + 1} 次修复",
        }

    return await mutate_job(repo, job_id, change)


async def approve_repair(repo: Any, job_id: str, note: str = "") -> dict[str, Any]:
    """用户同意了需要确认的修复方案：把方案里重做步骤的参数写回计划，并在修复记录里留下同意的时间和原话。

    返回 {"job", "step_id", "notes"}：step_id 是写回的步骤（方案没有重做步骤或找不到时为 None），notes 是对校验期望做的调整。
    只有停在 REPAIRING、最近一次方案需要确认且还没批准过时才能调用。不需要确认的方案在 start_repair 里已经写回。
    """
    outcome: dict[str, Any] = {"step_id": None, "notes": []}

    def change(current: dict[str, Any]) -> dict[str, Any]:
        if current["state"] != "REPAIRING":
            raise JobError(f"任务 {job_id} 当前是 {current['state']}，只有等待执行修复方案的任务（REPAIRING）才能记录用户的同意")
        log = current.get("repair_log") or []
        entry = log[-1] if log else None
        if not entry or entry.get("can_auto_repair") is not True or entry.get("needs_user") is not True:
            raise JobError("最近一次修复方案不需要用户确认，直接按方案执行")
        if entry.get("approved_at"):
            raise JobError("最近一次修复方案已经记录过用户的同意")
        retry = entry.get("retry_step")
        written = _with_repaired_step(current.get("plan"), retry) if retry else None
        outcome["step_id"] = retry["step_id"] if written is not None else None
        outcome["notes"] = written[1] if written is not None else []
        approved = {**entry, "approved_at": _now_iso(), "approval_note": str(note or "")[:300]}
        return {"patch": {"repair_log": [*log[:-1], approved], **({"plan": written[0]} if written is not None else {})}}

    job = await mutate_job(repo, job_id, change)
    return {"job": job, **outcome}


def repairs_total(job: dict[str, Any]) -> int:
    """整个任务用掉的修复次数：当前计划的，加上被替换掉的旧计划的。repairs 只算当前计划"""
    return (job.get("repairs") or 0) + sum((p.get("repairs") or 0) for p in (job.get("plan_history") or []))


def earlier_plans(job: dict[str, Any]) -> list[dict[str, Any]]:
    """给人和主模型看的旧计划摘要：哪份计划、失败在哪一步、为什么、修了几次"""
    out = []
    for plan in job.get("plan_history") or []:
        failures = plan.get("failures") or []
        first = failures[0] if failures else None
        parts = plan.get("parts")
        out.append(
            {
                "plan_id": plan.get("plan_id"),
                "repairs": plan.get("repairs") or 0,
                "failed_step": first.get("step_id") if first is not None and first.get("step_id") is not None else None,
                "error": (first or {}).get("error") or plan.get("error") or None,
                "parts": len(parts) if isinstance(parts, list) else 0,
            }
        )
    return out


def archive_plan(job: dict[str, Any], replaced_at: str) -> dict[str, Any]:
    """重新规划之前，把正在被替换的计划存一份档。

    重新规划会清零 repairs、repair_log 和 progress。不存档的话，首次失败和它所属的计划就对不上了。
    存档只含当时的事实：计划 ID、失败的步骤和错误、修复次数和方案、装配部件、校验期望。
    """
    facts = plan_facts(job["plan"])
    failures = [
        {"step_id": step_id, "error": _str_or_empty(p.get("error"))[:300]}
        for step_id, p in (job.get("progress") or {}).items()
        if isinstance(p, dict) and p.get("status") == "FAILED"
    ][:3]
    error = job.get("error")
    return {
        "plan_id": job["plan"].get("plan_id"),
        "plan_at": job.get("plan_at"),
        "replaced_at": replaced_at,
        "state": job.get("state"),
        "repairs": job.get("repairs") or 0,
        "failures": failures,
        "error": str(error)[:500] if error else None,
        "repair_log": [
            {
                "step_id": r.get("step_id"),
                "diagnosis": _str_or_empty(r.get("diagnosis"))[:200],
                "strategy": r.get("strategy"),
            }
            for r in (job.get("repair_log") or [])[-3:]
        ],
        "parts": facts["parts"],
        "validation": facts["validation"],
    }


def _summary_step_rows(job: dict[str, Any], derived: Derived | None) -> list[dict[str, Any]]:
    if derived is not None:
        return derived.rows
    progress = job.get("progress") or {}
    rows = []
    for step in (job.get("plan") or {}).get("steps") or []:
        step_id = step.get("step_id")
        entry = progress.get(step_id)
        if entry is None:
            entry = {"status": "PENDING", "attempts": 0}
        rows.append({"step_id": step_id, "tool": step.get("tool"), "optional": is_optional(step), **entry})
    return rows


def _exported_before_gate(job: dict[str, Any], rows: list[dict[str, Any]], gate: ReviewGate) -> str | None:
    """闸门放行的时间：自评通过取自评时间，用户决定取决定时间。导出发生在它之前，说明导出绕过了预览检查"""
    if not gate.enabled or not gate.open:
        return None
    exported = next((r for r in rows if r["tool"] == "cad_export" and r["status"] == "COMPLETED"), None)
    if gate.status == "passed":
        opened_at = (gate.review or {}).get("at")
    else:
        opened_at = (job.get("review_decision") or {}).get("at")
    opened = parse_iso_ms(opened_at)
    exported_at = _or(exported.get("started_ms"), exported.get("submitted_ms")) if exported is not None else None
    if exported is None or opened is None or not exported_at or exported_at >= opened:
        return None
    return "导出发生在预览自评放行之前，导出的文件没有经过预览检查。以后要等任务状态不是 REVIEWING 再导出"


def _reviewing_hint(status: str | None) -> str:
    if status == "no_render":
        return (
            "建模和校验已完成，但没有可用的预览图。先调用 mcp__freecad__cad_render_preview 渲染，再调用 cad_review_preview 检查。"
            "渲染一直失败时，如实告诉用户，由用户决定是否跳过预览检查（同意后调用 cad_review_decision，decision 为 skipped）。通过之前不要导出"
        )
    if status == "not_reviewed":
        return (
            "预览图已渲染，调用 cad_review_preview 让 Kimi 检查。通过之前不要导出。检查本身一直失败时，如实告诉用户，"
            "由用户决定是否跳过（cad_review_decision，decision 为 skipped）"
        )
    if status == "blocked":
        return (
            "预览自评发现问题，已暂停导出。把问题如实告诉用户，用 ask_user 让用户选：修改模型（按用户的要求改，改完重新渲染、校验、检查），"
            "或接受现状继续导出（用户明确同意后调用 cad_review_decision，decision 为 accepted）。不要替用户选，不要自行改动用户给定的尺寸"
        )
    return "等待预览自评放行"


def _failed_before_plan_hint(job: dict[str, Any], summary: dict[str, Any]) -> str:
    reason = f"失败原因：{str(job['error'])[:200]}。" if job.get("error") else ""
    if job.get("scene") is None:
        return (
            f"{reason}分析阶段失败，任务里还没有 Scene，没有可修复的建模步骤，不要调用 cad_propose_repair。"
            "临时性错误（超时、网关错误）可以重新调用 cad_analyze_image 重试；配置或图片问题要先如实告诉用户。重试会新建一个任务，这个任务不再使用"
        )
    if summary["pending"]:
        return (
            f"{reason}规划之前的阶段失败，还有 {summary['pending']} 项尺寸待确认。不要调用 cad_propose_repair："
            "先让用户确认尺寸并调用 cad_confirm_dimensions，再调用 cad_create_plan"
        )
    return (
        f"{reason}规划阶段失败，Scene 和尺寸都已确认，没有可修复的建模步骤，不要调用 cad_propose_repair。"
        "临时性错误（超时、网关错误）可以直接重新调用 cad_create_plan，不必重新分析或重新确认尺寸"
    )


def _hint(job: dict[str, Any], summary: dict[str, Any]) -> str:
    """各状态下给主模型的提示"""
    if not summary["monitoring"]:
        return (
            f"Node 侧看不到执行过程，下面的进度不可信：{summary['monitor_problem']}。"
            "在修好之前，用 mcp__freecad__cad_get_job 逐个核对每一步，不要重复提交已经提交过的步骤"
        )
    running = next(
        (s for s in summary["steps"] if not s["optional"] and s["status"] in ("RUNNING", "QUEUED")),
        None,
    )
    state = job["state"]
    if state in ("CREATED", "ANALYZING"):
        return "分析没有完成，重新调用 cad_analyze_image"
    if state == "PLANNING":
        if summary["pending"]:
            return f"还有 {summary['pending']} 项尺寸待确认，先让用户确认并调用 cad_confirm_dimensions"
        return "尺寸已确认，调用 cad_create_plan"
    if state == "FAILED":
        # 还没有计划：失败发生在分析或规划阶段，没有 FreeCAD 步骤可修，cad_propose_repair 会直接拒绝
        if job.get("plan") is None:
            return _failed_before_plan_hint(job, summary)
        if any("停止重试" in w for w in summary["warnings"]):
            return "同一步骤已多次失败，停止重试，向用户报告失败的步骤、错误和已尝试的修复"
        left = repairs_left(job)
        if left > 0:
            return f"原因明确就调用 cad_propose_repair（剩余 {left} 次）。文件已存在这类需要用户确认的，先问用户"
        return "自动修复次数已用完，停止重试，向用户报告失败的步骤、错误和已尝试的修复"
    if state == "REPAIRING":
        # 方案是“没有可行的自动修复”（旧版本会让任务停在这里）：没有动作可执行，不要等
        last = summary["last_repair"]
        if last is not None and last.get("can_auto_repair") is False:
            return "最近一次修复没有可行的方案，没有动作可执行。停止重试，向用户报告失败的步骤、错误和诊断，由用户决定下一步"
        # 方案要用户确认而还没记录同意：先问用户。执行和重做都要等同意之后
        if last is not None and last.get("needs_user") is True and not last.get("approved_at"):
            return (
                "最近一次修复方案需要用户确认，还没有记录同意。先用 ask_user 把 last_repair 的 diagnosis 和要改的内容告诉用户；"
                "同意后调用 cad_approve_repair，再按方案执行；不同意就停止并报告。用户同意前不要执行任何动作"
            )
        return "先按最近一次修复方案（last_repair）依次执行动作，再重做失败的步骤。重做后再调用 cad_job_status 确认"
    if state == "REVIEWING":
        return _reviewing_hint((summary["review"] or {}).get("status"))
    if state == "COMPLETED":
        review = summary["review"]
        status = review.get("status") if review is not None else None
        if status == "accepted":
            middle = "预览自评发现的问题已由用户接受，汇报时要写明这些问题。"
        elif status == "skipped":
            middle = "预览检查被用户跳过，汇报时要写明没有做过视觉检查。"
        elif review is not None:
            middle = ""
        else:
            middle = "想看效果可调用 cad_review_preview。"
        return (
            f"所有步骤已完成。{middle}向用户汇报校验数字和导出文件，以及 Scene 里的限制和假设。"
            "右侧的“AI CAD 结果”页会自动展示模型、校验和文件，回复里只需简要说明，不要把长路径逐条列出"
        )
    if running is not None:
        return f"步骤 {running['step_id']} 正在执行，用 mcp__freecad__cad_get_job 等它结束，不要重复提交"
    if summary["next_step"]:
        return "按 next_step 继续：把它的 arguments 原样传给对应的 FreeCAD 工具"
    return "没有待执行的步骤"


def job_summary(
    job: dict[str, Any],
    derived: Derived | None,
    *,
    available: bool = True,
    problem: str | None = None,
) -> dict[str, Any]:
    """给主模型和用户看的任务概况。不含 Scene 和完整计划。

    derived 为 None（读不到存储，或任务还没有计划）时，用任务记录里上次同步的进度。
    """
    plan_steps = (job.get("plan") or {}).get("steps") or []
    rows = _summary_step_rows(job, derived)
    steps = []
    for row in rows:
        entry: dict[str, Any] = {
            "step_id": row.get("step_id"),
            "tool": row.get("tool"),
            "optional": row.get("optional"),
            "status": row.get("status"),
            "attempts": row.get("attempts") or 0,
        }
        if row.get("fc_job_id"):
            entry["fc_job_id"] = row["fc_job_id"]
        steps.append(entry)
    required = [r for r in rows if not r.get("optional")]
    next_row = next((r for r in rows if not r.get("optional") and r.get("status") != "COMPLETED"), None)
    next_step = (
        next((s for s in plan_steps if s.get("step_id") == next_row["step_id"]), None) if next_row is not None else None
    )
    failed_row = next((r for r in rows if not r.get("optional") and r.get("status") == "FAILED"), None)
    gate = review_gate(job, rows)
    warnings = list(derived.warnings) if derived is not None else []
    exported_early = _exported_before_gate(job, rows, gate)
    if exported_early is not None:
        warnings.append(exported_early)

    failed_step = None
    if failed_row is not None:
        progress_error = ((job.get("progress") or {}).get(failed_row["step_id"]) or {}).get("error")
        failed_step = {
            "step_id": failed_row["step_id"],
            "tool": failed_row["tool"],
            "error": _or(failed_row.get("error"), progress_error),
            "attempts": failed_row.get("attempts"),
            "fc_job_id": failed_row.get("fc_job_id"),
        }

    summary: dict[str, Any] = {
        "job_id": job["job_id"],
        "state": job["state"],
        "request": ("" if job.get("request") is None else str(job["request"]))[:120],
        "updated_at": job.get("updated_at"),
        "error": job.get("error"),
        "monitoring": available,
        "monitor_problem": None if available else (problem if problem is not None else "读不到 FreeCAD 任务目录"),
        "steps": steps,
        "steps_total": len(required),
        "steps_completed": sum(1 for r in required if r.get("status") == "COMPLETED"),
        "failed_step": failed_step,
        "next_step": (
            {
                "step_id": next_step["step_id"],
                "tool": next_step.get("tool"),
                "status": next_row["status"],
                "arguments": next_step.get("arguments"),
            }
            if next_step is not None
            else None
        ),
        "extra_jobs": [_compact_extra(r) for r in derived.extra] if derived is not None else (job.get("extra_jobs") or []),
        "warnings": warnings,
        # repairs 只算当前计划。重新规划会清零它，所以另给整个任务的数字和旧计划的失败记录
        "repairs": job.get("repairs") or 0,
        "repairs_left": repairs_left(job),
        "replans": len(job.get("plan_history") or []),
        "repairs_total": repairs_total(job),
        "earlier_plans": earlier_plans(job),
        "last_repair": (job.get("repair_log") or [])[-1] if job["state"] == "REPAIRING" and job.get("repair_log") else None,
        "pending": len(pending_confirmations(job["scene"])) if job.get("scene") is not None else 0,
        "review": (
            {
                "status": gate.status,
                "open": gate.open,
                "issues": ((gate.review or {}).get("issues") or [])[:6],
                "decision": (job.get("review_decision") or {}).get("decision"),
            }
            if gate.enabled
            else None
        ),
    }
    return {**summary, "hint": _hint(job, summary)}
