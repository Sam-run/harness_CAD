"""FreeCAD 侧入口：由 `freecadcmd runner.py` 启动，执行一个任务并把结果写回任务存储。

通过环境变量传入（freecadcmd 会把命令行里的多余参数当作文件名处理，所以不用 argv）：
    AICAD_JOB_FILE   running/<job_id>.json 的路径
    AICAD_STORE_ROOT 任务存储根目录（含 results、logs）
    AICAD_WORKDIR    FCStd 和导出文件所在目录

只执行 ops.HANDLERS 里登记的操作，任务里的参数只是数据，不会被当作代码执行。
结果直接写 results/<job_id>.json（先写临时文件再 rename），这样即使进程在退出时崩溃，结果也已落盘。
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "geometry"))


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def main() -> int:
    job_file = Path(os.environ["AICAD_JOB_FILE"])
    store_root = Path(os.environ["AICAD_STORE_ROOT"])
    workdir = Path(os.environ["AICAD_WORKDIR"])
    job = json.loads(job_file.read_text(encoding="utf-8"))
    log_lines: list[str] = []

    def log(message: str) -> None:
        log_lines.append(f"[{time.strftime('%H:%M:%S')}] {message}")

    record = {
        "job_id": job["job_id"],
        "tool": job["tool"],
        "submitted_at": job.get("submitted_at"),
        "started_at": job.get("started_at"),
        # 结果里保留入参：Node 侧据此把任务对应到 CADPlan 的步骤。MCP 的 cad_get_job 不会把它回显给模型
        "arguments": job.get("arguments"),
    }
    try:
        import ops  # noqa: PLC0415  需要先把 geometry 放进 sys.path

        handler = ops.HANDLERS.get(job["tool"])
        if handler is None:
            raise ops.CadError(f"未知的工具：{job['tool']}")
        log(f"开始 {job['tool']}")
        result = handler(workdir, job["arguments"])
        log("完成")
        record.update(state="COMPLETED", result=result, error=None)
    except Exception as exc:  # noqa: BLE001  任何失败都要变成结构化结果
        user_facing = type(exc).__name__ == "CadError"
        log(f"失败：{exc}")
        if not user_facing:
            log(traceback.format_exc())
        message = str(exc) if user_facing else f"内部错误（{type(exc).__name__}）：{exc}"
        record.update(state="FAILED", result=None, error=message)
    record["finished_at"] = time.time()
    (store_root / "logs").mkdir(parents=True, exist_ok=True)
    (store_root / "logs" / f"{job['job_id']}.log").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
    _atomic_write(store_root / "results" / f"{job['job_id']}.json", record)
    return 0 if record["state"] == "COMPLETED" else 1


# freecadcmd 把脚本当作模块执行，__name__ 不一定是 __main__，所以直接运行
main()
