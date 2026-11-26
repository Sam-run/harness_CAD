"""任务队列：MCP Server 与 FreeCAD 执行器之间的文件协议。

目录布局（root 默认为 <项目>/data/freecad）：
    queue/<job_id>.json     待执行的任务，由 MCP 原子写入
    running/<job_id>.json   执行器领取后移到这里
    results/<job_id>.json   执行器写入的结构化结果
    logs/<job_id>.log       执行日志

状态：QUEUED -> RUNNING -> COMPLETED | FAILED；批量提交的任务，前面的步骤失败时后面还在排队的会变成 CANCELLED（终态）。
任何状态变化都通过 rename 完成，读取方只会看到完整的 JSON。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

JOB_ID_RE = re.compile(r"^fc-[0-9a-f]{12}$")
STATES = ("QUEUED", "RUNNING", "COMPLETED", "FAILED", "CANCELLED")
BATCH_ID_RE = re.compile(r"^batch-[0-9a-f]{8}$")


class JobStoreError(Exception):
    """任务存储相关的错误，消息可以直接给用户看。"""


def new_job_id() -> str:
    return f"fc-{secrets.token_hex(6)}"


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    """先写临时文件再 rename，避免读到写了一半的 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class JobStore:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        for name in ("queue", "running", "results", "logs"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        # 批量提交和取消要互斥：失败的取消动作不能在一批还没入队完时执行
        self._lock = threading.RLock()
        self._last_submit = 0.0

    def _check_id(self, job_id: str) -> str:
        # job_id 来自模型，先校验格式再拼路径，防止路径穿越
        if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
            raise JobStoreError(f"任务 ID 格式不对：{str(job_id)[:40]!r}，应形如 fc-0123456789ab")
        return job_id

    def _next_submit_time(self) -> float:
        """提交时间严格递增：执行器按它排队，同一批里的步骤不能因为时钟精度相同而乱序。"""
        with self._lock:
            now = max(time.time(), self._last_submit + 1e-6)
            self._last_submit = now
            return now

    def submit(self, tool: str, arguments: dict[str, Any], batch: dict[str, Any] | None = None) -> dict[str, Any]:
        job_id = new_job_id()
        job = {
            "job_id": job_id,
            "tool": tool,
            "arguments": arguments,
            "state": "QUEUED",
            "submitted_at": self._next_submit_time(),
        }
        if batch:
            job["batch"] = batch
        _atomic_write(self.root / "queue" / f"{job_id}.json", job)
        return job

    def submit_batch(self, steps: list[tuple[str, dict[str, Any]]]) -> tuple[str, list[dict[str, Any]]]:
        """一次提交多个步骤，按顺序执行。返回 (批次 ID, 各任务)。整批入队期间不会被取消动作打断。"""
        batch_id = f"batch-{secrets.token_hex(4)}"
        with self._lock:
            jobs = [self.submit(tool, args, {"id": batch_id, "index": i, "size": len(steps)}) for i, (tool, args) in enumerate(steps)]
        return batch_id, jobs

    def cancel_batch(self, batch_id: str, reason: str) -> list[str]:
        """取消同一批里还在排队的任务（已经开始的不动）。返回被取消的任务 ID。"""
        if not BATCH_ID_RE.match(str(batch_id)):
            return []
        cancelled: list[tuple[int, str]] = []
        with self._lock:
            for path in sorted((self.root / "queue").glob("fc-*.json")):
                try:
                    job = json.loads(path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, FileNotFoundError):
                    continue
                if (job.get("batch") or {}).get("id") != batch_id:
                    continue
                target = self.root / "running" / path.name
                try:
                    os.rename(path, target)  # 先抢到手：执行器不会再领到它
                except FileNotFoundError:
                    continue
                record = {
                    "job_id": job["job_id"], "tool": job["tool"], "state": "CANCELLED", "submitted_at": job.get("submitted_at"),
                    "started_at": None, "arguments": job.get("arguments"), "finished_at": time.time(), "result": None, "error": reason,
                }
                _atomic_write(self.root / "results" / path.name, record)
                target.unlink(missing_ok=True)
                cancelled.append(((job.get("batch") or {}).get("index", 0), job["job_id"]))
        return [job_id for _, job_id in sorted(cancelled)]

    def claim(self) -> dict[str, Any] | None:
        """执行器领取最早的一个任务：queue -> running（rename 是原子的，两个执行器不会领到同一个）。"""
        # 排序时文件可能已被别的执行器领走，stat 失败的直接跳过
        timed: list[tuple[float, float, Path]] = []
        for path in (self.root / "queue").glob("fc-*.json"):
            try:
                mtime = path.stat().st_mtime
                # 优先按记录里的提交时间（严格递增）排，批量提交的步骤才不会乱序
                submitted = json.loads(path.read_text(encoding="utf-8")).get("submitted_at") or mtime
                timed.append((submitted, mtime, path))
            except (FileNotFoundError, json.JSONDecodeError):
                continue
        candidates = [path for _, _, path in sorted(timed)]
        for path in candidates:
            target = self.root / "running" / path.name
            try:
                os.rename(path, target)
            except FileNotFoundError:
                continue  # 被别的执行器领走了
            job = json.loads(target.read_text(encoding="utf-8"))
            job["state"] = "RUNNING"
            job["started_at"] = time.time()
            _atomic_write(target, job)
            return job
        return None

    def finish(self, job: dict[str, Any], *, ok: bool, result: dict[str, Any] | None = None, error: str | None = None) -> None:
        record = {
            "job_id": job["job_id"],
            "tool": job["tool"],
            "state": "COMPLETED" if ok else "FAILED",
            "submitted_at": job.get("submitted_at"),
            "started_at": job.get("started_at"),
            "arguments": job.get("arguments"),
            "finished_at": time.time(),
            "result": result if ok else None,
            "error": None if ok else (error or "未知错误"),
        }
        if job.get("batch"):
            record["batch"] = job["batch"]
        # 先写结果再删 running，崩溃时最多留下一个已有结果的 running 文件，不会丢结果
        _atomic_write(self.root / "results" / f"{job['job_id']}.json", record)
        try:
            (self.root / "running" / f"{job['job_id']}.json").unlink()
        except FileNotFoundError:
            pass

    def get(self, job_id: str) -> dict[str, Any]:
        job_id = self._check_id(job_id)
        for folder in ("results", "running", "queue"):
            path = self.root / folder / f"{job_id}.json"
            if path.exists():
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except json.JSONDecodeError as exc:
                    raise JobStoreError(f"任务 {job_id} 的记录已损坏") from exc
                data.setdefault("state", {"results": "COMPLETED", "running": "RUNNING", "queue": "QUEUED"}[folder])
                # 不把完整参数回显给模型，只给工具名和状态，日志另取
                data.pop("arguments", None)
                return data
        raise JobStoreError(f"没有找到任务 {job_id}")

    def log_path(self, job_id: str) -> Path:
        return self.root / "logs" / f"{self._check_id(job_id)}.log"

    def read_log(self, job_id: str, max_chars: int = 4000) -> str:
        path = self.log_path(job_id)
        if not path.exists():
            return ""
        text = path.read_text(encoding="utf-8", errors="replace")
        return text if len(text) <= max_chars else "…（前面省略）\n" + text[-max_chars:]

    def requeue_stale(self, older_than_s: float) -> list[str]:
        """执行器崩溃后，running 里长时间没动的任务标记为失败，避免调用方一直等。"""
        failed: list[str] = []
        now = time.time()
        for path in (self.root / "running").glob("fc-*.json"):
            if now - path.stat().st_mtime < older_than_s:
                continue
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            if (self.root / "results" / path.name).exists():
                path.unlink(missing_ok=True)  # 结果已写出，只是没来得及清理
                continue
            self.finish(job, ok=False, error=f"执行超过 {int(older_than_s)} 秒没有结果，执行器可能已崩溃")
            failed.append(job["job_id"])
        return failed
