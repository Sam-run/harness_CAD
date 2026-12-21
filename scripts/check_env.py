#!/usr/bin/env python3
"""启动前检查：FreeCAD 能不能运行，FreeCAD 执行器（worker.py）能不能启动、现在有没有在运行。

只用标准库，用系统的 python3 就能跑。

    python3 scripts/check_env.py            # 全部检查，有失败项时退出码为 1
    python3 scripts/check_env.py --running  # 同时要求执行器正在运行（Harness 会话里建过一次模型后用）

检查项：
  1. FreeCAD：freecadcmd 存在，并且 --version 能跑出结果。FreeCAD 没有常驻进程，每个建模任务才起一个，
     所以这里的"启动"指"能被拉起"。
  2. 执行器启动自检：用临时数据目录真正起一个 worker.py，等它打印就绪信息再让它退出。
     不会碰真实的任务队列和实例登记。Python 用 AICAD_PYTHON，其次是 mcp/freecad-mcp/.venv，其次是系统的 python3。
  3. 执行器运行状态：真实数据目录下 instances/ 里有没有存活进程的登记
     （执行器由 Harness 在第一次建模时拉起，会话打开前没有是正常的）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = ROOT / "mcp" / "freecad-mcp"
VENV_PYTHON = MCP_DIR / ".venv" / "bin" / "python"
WORKER = MCP_DIR / "worker.py"
RUNNER = ROOT / "runtime" / "freecad" / "runner.py"
DEFAULT_FREECADCMD = "/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd"

OK, FAIL, INFO = "通过", "失败", "提示"
_VERSION_TIMEOUT_S = 90  # 首次启动会被 macOS 校验，可能要十几秒
_READY_TIMEOUT_S = 30


def check_freecad(freecadcmd: str | None = None) -> list[tuple[str, str, str]]:
    path = freecadcmd or os.environ.get("AICAD_FREECADCMD") or DEFAULT_FREECADCMD
    if not Path(path).is_file():
        return [(FAIL, "FreeCAD", f"找不到 {path}。安装：brew install --cask freecad，或用环境变量 AICAD_FREECADCMD 指定路径")]
    if not os.access(path, os.X_OK):
        return [(FAIL, "FreeCAD", f"{path} 没有执行权限")]
    try:
        proc = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=_VERSION_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return [(FAIL, "FreeCAD", f"{path} --version 超过 {_VERSION_TIMEOUT_S} 秒没有返回。被 macOS 拦截时先手动打开一次 FreeCAD.app")]
    except OSError as exc:
        return [(FAIL, "FreeCAD", f"无法启动 {path}：{exc}")]
    lines = (proc.stdout or "").strip().splitlines()
    if proc.returncode != 0 or not lines:
        tail = (proc.stderr or proc.stdout or "").strip()[-300:]
        return [(FAIL, "FreeCAD", f"{path} --version 退出码 {proc.returncode}。{tail}")]
    results = [(OK, "FreeCAD", f"{lines[0]}（{path}）")]
    if not RUNNER.is_file():
        results.append((FAIL, "FreeCAD 执行脚本", f"缺少 {RUNNER}，建模任务无法执行"))
    return results


def resolve_python() -> Path | str:
    """和 lib/codegen/executor.js 的 resolvePython 一致：AICAD_PYTHON > 项目 venv > 系统 python3。"""
    env = (os.environ.get("AICAD_PYTHON") or "").strip()
    if env:
        return env
    return VENV_PYTHON if VENV_PYTHON.is_file() else "python3"


def check_worker_startup(python: Path | str | None = None, worker: Path = WORKER, timeout_s: float = _READY_TIMEOUT_S) -> list[tuple[str, str, str]]:
    """起一个真实的 worker，等它的就绪行。数据目录用临时目录，不碰真实的任务队列和实例登记。"""
    python = python or resolve_python()
    try:
        version = subprocess.run([str(python), "--version"], capture_output=True, text=True, timeout=15).stdout.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [(FAIL, "执行器环境", f"{python} 无法运行：{exc}。可用环境变量 AICAD_PYTHON 指定 Python")]
    if not worker.is_file():
        return [(FAIL, "执行器启动", f"找不到 {worker}")]
    with tempfile.TemporaryDirectory(prefix="aicad-check-") as tmp:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", ""), "AICAD_DATA_DIR": tmp}
        if os.environ.get("AICAD_FREECADCMD"):
            env["AICAD_FREECADCMD"] = os.environ["AICAD_FREECADCMD"]
        out_path = Path(tmp) / "output.log"
        with out_path.open("w", encoding="utf-8") as out:
            proc = subprocess.Popen([str(python), str(worker)], stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=str(ROOT), env=env)
            try:
                deadline = time.monotonic() + timeout_s
                while time.monotonic() < deadline:
                    text = out_path.read_text(encoding="utf-8", errors="replace")
                    if "executor ready" in text:
                        return [(OK, "执行器启动", f"{version}，worker.py 启动成功")]
                    if proc.poll() is not None:
                        break
                    time.sleep(0.1)
                text = out_path.read_text(encoding="utf-8", errors="replace").strip()[-600:]
                reason = f"worker 启动后退出（代码 {proc.returncode}）" if proc.poll() is not None else f"{timeout_s:.0f} 秒内没有就绪"
                return [(FAIL, "执行器启动", f"{reason}。{('输出：' + text) if text else 'worker 没有输出'}")]
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # 进程存在，只是不属于当前用户
    return True


def running_instances(data_dir: Path) -> list[dict]:
    """数据目录下登记过、且进程仍然存活的执行器。"""
    out: list[dict] = []
    for path in sorted((data_dir / "instances").glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and isinstance(record.get("pid"), int) and _pid_alive(record["pid"]):
            out.append(record)
    return out


def check_worker_running(data_dir: Path, require: bool) -> list[tuple[str, str, str]]:
    alive = running_instances(data_dir)
    if alive:
        pids = "、".join(str(r["pid"]) for r in alive)
        return [(OK, "执行器运行状态", f"运行中，pid {pids}（数据目录 {data_dir}）")]
    if require:
        return [(FAIL, "执行器运行状态", f"{data_dir} 下没有存活的执行器登记。执行器在第一次建模时才会启动：确认 Harness 已重启、会话选了 AI CAD 设计师并建过一次模型")]
    return [(INFO, "执行器运行状态", f"{data_dir} 下没有存活的执行器。它在第一次建模时由 Harness 拉起，这时没有是正常的；建过一次模型后可用 --running 复查")]


def main(argv: list[str]) -> int:
    unknown = [a for a in argv if a != "--running"]
    if unknown:
        print(f"不认识的参数：{' '.join(unknown)}\n用法：python3 scripts/check_env.py [--running]", file=sys.stderr)
        return 2
    data_dir = Path(os.environ.get("AICAD_DATA_DIR") or Path.home() / ".dsh" / "ai-cad" / "freecad")
    results: list[tuple[str, str, str]] = []
    results += check_freecad()
    results += check_worker_startup()
    results += check_worker_running(data_dir, require="--running" in argv)
    for level, name, detail in results:
        print(f"[{level}] {name}：{detail}")
    failed = sum(1 for level, _, _ in results if level == FAIL)
    print("\n全部通过" if not failed else f"\n{failed} 项失败")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
