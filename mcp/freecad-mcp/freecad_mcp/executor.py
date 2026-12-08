"""任务执行器：领取队列里的任务，为每个任务启动一个 freecadcmd 子进程。

- 同一时刻只跑一个 FreeCAD 任务（文档是文件，并发写同一个 FCStd 会互相覆盖）。
- 子进程只拿到 PATH/HOME/TMPDIR、UTF-8 locale（LANG/LC_ALL）和三个任务路径变量，不继承父进程的其他环境（包括任何密钥）。
- 有超时：超时就终止子进程，把任务标记为失败。
- 子进程自己写结果文件；这里只在它没写出结果时（崩溃、被杀）补一个失败结果。
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path

from .jobs import JobStore

DEFAULT_FREECADCMD = "/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd"
RUNNER = Path(__file__).resolve().parents[3] / "runtime" / "freecad" / "runner.py"
DEFAULT_TIMEOUT_S = 600.0
# 个别任务类型用更短的超时：模型写的代码一次约 7 秒，超过两分钟几乎一定是死循环
DEFAULT_SCRIPT_TIMEOUT_S = 120.0


class Executor:
    def __init__(self, store: JobStore, workdir: Path, freecadcmd: str | None = None, timeout_s: float = DEFAULT_TIMEOUT_S, runner: Path | None = None, script_timeout_s: float | None = None):
        self.store = store
        self.workdir = Path(workdir).resolve()
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.freecadcmd = freecadcmd or os.environ.get("AICAD_FREECADCMD") or DEFAULT_FREECADCMD
        self.timeout_s = timeout_s
        self.tool_timeouts = {"cad_run_script": min(timeout_s, script_timeout_s if script_timeout_s is not None else float(os.environ.get("AICAD_SCRIPT_TIMEOUT") or DEFAULT_SCRIPT_TIMEOUT_S))}
        self.runner = Path(runner) if runner else RUNNER
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # --- 生命周期
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        # 上一次运行遗留在 running 里的任务不会再有进程处理它
        self.store.requeue_stale(older_than_s=0)
        self._thread = threading.Thread(target=self._loop, name="freecad-executor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)

    def notify(self) -> None:
        self._wake.set()

    def available(self) -> bool:
        return Path(self.freecadcmd).exists() and self.runner.exists()

    # --- 执行
    def _loop(self) -> None:
        while not self._stop.is_set():
            job = self.store.claim()
            if job is None:
                self._wake.wait(timeout=1.0)
                self._wake.clear()
                continue
            self.run_job(job)

    def run_job(self, job: dict) -> None:
        self._run(job)
        self._cancel_rest_if_failed(job)

    def _cancel_rest_if_failed(self, job: dict) -> None:
        """批量提交的任务失败后，同一批里还在排队的不再执行：后面的步骤依赖前面的结果，继续跑只会得到一串连锁的错误。"""
        batch = job.get("batch")
        if not batch:
            return
        try:
            record = json.loads((self.store.root / "results" / f"{job['job_id']}.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return
        if record.get("state") == "FAILED":
            self.store.cancel_batch(batch["id"], f"同一批里第 {batch['index'] + 1} 步（{job['tool']}）失败，后面的步骤已取消，没有执行")

    def _run(self, job: dict) -> None:
        job_id = job["job_id"]
        if not self.available():
            self.store.finish(job, ok=False, error=f"找不到 FreeCAD（{self.freecadcmd}）。请安装 FreeCAD，或设置环境变量 AICAD_FREECADCMD")
            return
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", ""),
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
            # FreeCAD 内嵌的 Python 在 ASCII locale 下无法处理中文路径（saveAs 报 surrogate 错误）。
            # 实测只有 LANG 生效，PYTHONUTF8 不生效。C.UTF-8 在 Linux 上是内置 locale，不需要额外安装。
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "AICAD_JOB_FILE": str(self.store.root / "running" / f"{job_id}.json"),
            "AICAD_STORE_ROOT": str(self.store.root),
            "AICAD_WORKDIR": str(self.workdir),
        }
        timeout_s = self.tool_timeouts.get(job["tool"], self.timeout_s)
        try:
            proc = subprocess.run(
                [self.freecadcmd, str(self.runner)],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=timeout_s,
                cwd=str(self.workdir),
                check=False,
            )
            output = proc.stdout.decode("utf-8", errors="replace")
        except subprocess.TimeoutExpired as exc:
            self._append_log(job_id, f"超时 {timeout_s:g} 秒，已终止 FreeCAD 进程")
            self._finish_if_missing(job, f"任务执行超过 {timeout_s:g} 秒，已终止", script_error=(
                "TimedOut", f"代码运行超过 {timeout_s:g} 秒被终止。检查有没有死循环，或者几何运算太重（点太多、布尔运算太多），简化后再运行"))
            return
        except OSError as exc:
            self.store.finish(job, ok=False, error=f"无法启动 FreeCAD：{exc}")
            return
        # 保留 FreeCAD 的原始输出，方便排查（去掉进度条）
        tail = "\n".join(line for line in output.splitlines() if line.strip() and "%)" not in line)[-3000:]
        if tail:
            self._append_log(job_id, "--- FreeCAD 输出 ---\n" + tail)
        self._finish_if_missing(job, f"FreeCAD 进程退出（代码 {proc.returncode}）但没有写出结果", script_error=(
            "ProcessCrashed",
            f"FreeCAD 进程崩溃了（退出码 {proc.returncode}），没有任何结果。通常是某个几何运算触发了内核错误：最常见的是对很多很短的棱倒圆角，"
            "其次是布尔运算或放样的输入形状有问题。把最近改动的那一步换个做法（不倒角、换更少的点、拆开做），不要原样重试"))

    def _finish_if_missing(self, job: dict, error: str, script_error: tuple[str, str] | None = None) -> None:
        """进程结束但没有结果文件时补一个。

        cad_run_script 是模型写的代码，崩溃和超时对模型来说和代码报错是一类事（它能改），所以写成"任务完成、ok 为 False"的
        结构化结果交给模型，不当作节点故障让整轮结束。其他任务（系统自己提交的固定步骤）仍然记为失败。
        """
        if (self.store.root / "results" / f"{job['job_id']}.json").exists():
            try:
                (self.store.root / "running" / f"{job['job_id']}.json").unlink()
            except FileNotFoundError:
                pass
            return
        if script_error is not None and job.get("tool") == "cad_run_script":
            kind, message = script_error
            result = {
                "ok": False, "error": {"type": kind, "message": message, "where": None}, "stdout": "",
                "parts": {}, "overall": None, "files": [], "preview_error": None,
            }
            self.store.finish(job, ok=True, result=result)
            return
        self.store.finish(job, ok=False, error=error)

    def _append_log(self, job_id: str, text: str) -> None:
        with self.store.log_path(job_id).open("a", encoding="utf-8") as fh:
            fh.write(text + "\n")
