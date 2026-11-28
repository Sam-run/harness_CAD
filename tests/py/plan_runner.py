"""按计划文件逐步执行 FreeCAD 任务，供回归验收用。

和真实流程一样：每一步先按 MCP 的参数模型校验并清理（TOOL_MODELS，和 server.py 的 cad_run_steps 一致），
整批入队，再逐个领取执行，每一步是独立的 freecadcmd 子进程。数据目录布局和 MCP 一致：
<数据目录>/jobs 是任务存储，<数据目录>/models 是模型文件、导出和预览。
Node 侧的测试（tests/js/regression.test.js）用命令行调用它，让 lib/progress.js 读到真实的任务记录：

    python plan_runner.py <数据目录> <计划.json> [--from 步骤ID] [--to 步骤ID]

--from、--to 都包含在内，用来把一份计划分成“建模到校验”和“导出”两段执行，中间插入预览自评。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "mcp" / "freecad-mcp"))

from freecad_mcp.executor import Executor  # noqa: E402
from freecad_mcp.jobs import JobStore  # noqa: E402
from freecad_mcp.schemas import TOOL_MODELS  # noqa: E402

PLAN_PATH = ROOT / "tests" / "fixtures" / "mini_engine_plan.json"


def load_plan(path: Path = PLAN_PATH) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def select(steps: list[dict], first: str | None = None, last: str | None = None) -> list[dict]:
    """取 first 到 last（含）之间的步骤，不填就是从头或到尾。"""
    ids = [s["step_id"] for s in steps]
    for name in (first, last):
        if name is not None and name not in ids:
            raise SystemExit(f"计划里没有步骤 {name}")
    start = ids.index(first) if first else 0
    end = ids.index(last) + 1 if last else len(steps)
    return steps[start:end]


def run_steps(data_dir: Path, steps: list[dict], timeout_s: float = 240) -> list[dict]:
    """整批提交并同步执行，返回每一步的任务记录（state、error、result 等），顺序和 steps 一致。

    某一步失败时，同一批里后面的步骤会变成 CANCELLED（没有执行），和真实批量执行一样。
    """
    data_dir = Path(data_dir)
    store = JobStore(data_dir / "jobs")
    executor = Executor(store, data_dir / "models", timeout_s=timeout_s)
    batch = [(s["tool"], TOOL_MODELS[s["tool"]](**s["arguments"]).model_dump(exclude_none=True)) for s in steps]
    _, jobs = store.submit_batch(batch)
    while (job := store.claim()) is not None:
        executor.run_job(job)
    return [{"step_id": step["step_id"], **store.get(job["job_id"])} for step, job in zip(steps, jobs)]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("data_dir")
    parser.add_argument("plan")
    parser.add_argument("--from", dest="first")
    parser.add_argument("--to", dest="last")
    args = parser.parse_args()
    steps = select(load_plan(Path(args.plan))["steps"], args.first, args.last)
    done = run_steps(Path(args.data_dir), steps)
    print(json.dumps([{k: r.get(k) for k in ("step_id", "job_id", "tool", "state", "error")} for r in done], ensure_ascii=False))


if __name__ == "__main__":
    main()
