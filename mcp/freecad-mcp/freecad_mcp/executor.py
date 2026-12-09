"""任务执行器：领取队列里的任务，为每个任务启动一个 freecadcmd 子进程。

- 同一时刻只跑一个 FreeCAD 任务（文档是文件，并发写同一个 FCStd 会互相覆盖）。
- 子进程只拿到 PATH/HOME/TMPDIR、UTF-8 locale（LANG/LC_ALL）和三个任务路径变量，不继承父进程的其他环境（包括任何密钥）。
- 有超时：超时就终止子进程，把任务标记为失败。
- 子进程自己写结果文件；这里只在它没写出结果时（崩溃、被杀）补一个失败结果。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from pathlib import Path

from .jobs import JobStore

DEFAULT_FREECADCMD = "/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd"
RUNNER = Path(__file__).resolve().parents[3] / "runtime" / "freecad" / "runner.py"
DEFAULT_TIMEOUT_S = 600.0
# 个别任务类型用更短的超时（受总超时限制）。模型写的代码一般几秒到几十秒，户型这类零件多的模型会更久，
# 线上出现过 120 秒不够的情况，所以放宽到 5 分钟；真正的死循环仍会被终止。
# 改这个值时，app/services/node_jobs.py 的 SCRIPT_RUN_LIMIT_S 要同步（后端据此算最长等待时间）。
DEFAULT_SCRIPT_TIMEOUT_S = 300.0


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
                "TimedOut", self._timeout_message(job, timeout_s)))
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

    def _timeout_message(self, job: dict, timeout_s: float) -> str:
        """超时提示。script_runner 每进入一个阶段就把进度写到 <document>/progress.json，这里据此告诉模型卡在哪一步。

        读不到进度（没来得及写、文件损坏、不是 cad_run_script）时退回通用提示。进度内容来自节点上的 FreeCAD 进程，
        只当数据用：取出的字段先转成数字或截断后的字符串再拼文字。
        """
        generic = f"代码运行超过 {timeout_s:g} 秒被终止。检查有没有死循环，或者几何运算太重（点太多、布尔运算太多），简化后再运行"
        document = (job.get("arguments") or {}).get("document")
        if not isinstance(document, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", document):
            return generic
        try:
            progress = json.loads((self.workdir / document / "progress.json").read_text(encoding="utf-8"))
            stage = str(progress["stage"])[:20]
            elapsed = float(progress["stage_elapsed_s"])
            done = {str(k)[:20]: float(v) for k, v in progress.get("done", {}).items()}
            total, finished = int(progress.get("parts_total", 0)), int(progress.get("parts_done", 0))
            current = str(progress.get("current_part", ""))[:64]
            slow = [(str(x["name"])[:64], float(x["seconds"])) for x in progress.get("slow_parts", [])][:3]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return generic
        used = "，".join(f"{name} {sec:.0f} 秒" for name, sec in done.items())
        text = f"代码运行超过 {timeout_s:g} 秒被终止。被终止时在“{stage}”阶段，这一阶段已经过 {elapsed:.0f} 秒"
        if used:
            text += f"；之前各阶段：{used}"
        text += "。"
        if stage == "运行代码":
            text += "时间花在你的建模代码里：检查有没有死循环、点太多的扫掠，或布尔运算（fuse/cut）太多太复杂，简化后再运行。"
        elif stage == "零件报告":
            # 零件报告是建模代码跑完之后，系统逐个量零件尺寸的阶段，不是布尔运算的问题。
            text += f"建模代码本身已经跑完，慢在逐个测量零件（{finished}/{total} 个已完成）"
            if current:
                text += f"，卡在零件 {current}"
            if slow:
                text += "；最慢的零件：" + "、".join(f"{n} {t:.0f} 秒" for n, t in slow)
            text += "。精简布尔运算帮不上忙。常见原因是单个零件的曲面太复杂，例如很大的 ellipsoid（它是 B 样条曲面）：改用 sphere、cylinder 或 cone 这类解析曲面，或把它做小、拆成几个小零件。"
        else:
            text += f"建模代码已经跑完，慢在{stage}阶段，通常是零件太多或单个零件的网格太细。减少零件数量，或把很小的细节合并进相邻零件。"
        return text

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
