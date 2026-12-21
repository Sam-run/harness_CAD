#!/usr/bin/env python3
"""FreeCAD 执行器（不带 MCP）：领取 <AICAD_DATA_DIR>/jobs/queue 里的任务，用 freecadcmd 执行，把结果写进 results/。

由 Node 侧（lib/codegen/executor.js）在第一次建模时拉起，父进程退出时自己结束。也可以手动运行，作为常驻服务。
只用标准库：不需要 mcp、pydantic，系统自带的 python3 就能跑。
和 server.py 用同一套 JobStore、Executor，并登记数据目录（freecad_mcp/identity.py），Node 据此确认读的是同一个目录。

环境变量：
    AICAD_DATA_DIR       数据根目录（必填，Node 侧会传）
    AICAD_FREECADCMD     freecadcmd 路径，默认 /Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd
    AICAD_JOB_TIMEOUT    单个任务的超时秒数，默认 600
    AICAD_SCRIPT_TIMEOUT cad_run_script 的超时秒数，默认 300
    AICAD_PARENT_PID     父进程 ID。设了就定期检查，父进程不在了就退出（Node 被强杀时不留孤儿进程）
"""

from __future__ import annotations

import os
import signal
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from freecad_mcp.executor import Executor  # noqa: E402
from freecad_mcp.identity import pid_alive, register, unregister  # noqa: E402
from freecad_mcp.jobs import JobStore  # noqa: E402

PARENT_CHECK_S = 3.0


def main() -> int:
    data_dir = os.environ.get("AICAD_DATA_DIR")
    if not data_dir:
        print("需要设置 AICAD_DATA_DIR", file=sys.stderr)
        return 2
    data_root = Path(data_dir).resolve()
    timeout_s = float(os.environ.get("AICAD_JOB_TIMEOUT") or 600)
    parent = int(os.environ.get("AICAD_PARENT_PID") or 0)

    store = JobStore(data_root / "jobs")
    executor = Executor(store, data_root / "models", timeout_s=timeout_s)
    if not executor.available():
        print(f"找不到 FreeCAD（{executor.freecadcmd}）。请安装 FreeCAD，或设置 AICAD_FREECADCMD", file=sys.stderr)
        return 3

    stop = threading.Event()

    def request_stop(signum, frame):  # noqa: ARG001
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    register(data_root)
    # 一行就绪信息，Node 侧据此知道执行器已经起来
    print(f"executor ready: data={data_root} freecadcmd={executor.freecadcmd}", flush=True)
    try:
        executor.start()
        while not stop.wait(PARENT_CHECK_S):
            if parent and not pid_alive(parent):
                break
    finally:
        executor.stop()
        unregister(data_root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
