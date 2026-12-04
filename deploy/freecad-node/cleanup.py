"""FreeCAD 节点的定期清理：删除已经没有人读取的旧执行记录和备份文件。

节点上每个建模步骤会留下 jobs/results/<id>.json 和 jobs/logs/<id>.log，FreeCAD 每次覆盖保存
模型时还会在旁边留下 <文档>.<时间戳>.FCBak。没有任何东西会删除它们，所以只增不减。

只清理三类文件，其余一律不碰：

* jobs/results/fc-<12 位十六进制>.json  默认 7 天前的
* jobs/logs/fc-<12 位十六进制>.log      默认 7 天前的
* models/<文档>.<YYYYMMDD-HHMMSS>.FCBak 默认 3 天前的

保留的原因：

* 结果和日志只在一次建模的轮询期间被读取（web 端最长等 1 小时，见 app/api/build.py 的
  BUILD_MAX_WAIT_S）。失败步骤的日志末尾已经复制进 web 端的任务记录。修复功能读取更早的日志时
  读不到会按空日志处理，不会报错。
* 模型文件（.FCStd）、导出文件和预览图（models/previews/）不删：历史会话的结果页还要读 3D 模型
  和预览图，删了页面就看不到。
* queue/ 和 running/ 不删，里面是排队和正在执行的步骤。

只处理真实文件：符号链接、目录和文件名不符合上面模式的条目都跳过。保留天数不能小于 1 天，避免误填
0 把刚写出的结果删掉。

用法：
    AICAD_DATA_DIR=/opt/freecad-node/data/freecad python3 cleanup.py [--dry-run]

--dry-run 只统计，不删除。有文件删除失败时退出码为 1，数据目录不对时为 2。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_DATA_ROOT = "/opt/freecad-node/data/freecad"
DAY_S = 86400.0
MIN_DAYS = 1.0

RESULT_NAME = re.compile(r"fc-[0-9a-f]{12}\.json")
LOG_NAME = re.compile(r"fc-[0-9a-f]{12}\.log")
BACKUP_NAME = re.compile(r".+\.\d{8}-\d{6}\.FCBak")

EXIT_ERRORS = 1
EXIT_BAD_ROOT = 2


@dataclass
class Summary:
    """一次清理的结果。removed 按类别统计删除（dry-run 时是将要删除）的文件数。"""

    removed: dict[str, int] = field(default_factory=lambda: {"results": 0, "logs": 0, "backups": 0})
    freed_bytes: int = 0
    errors: int = 0


def sweep(
    directory: Path,
    name: re.Pattern[str],
    *,
    label: str,
    max_age_s: float,
    now: float,
    dry_run: bool,
    summary: Summary,
) -> None:
    """删除 directory 下文件名完全匹配 name、且修改时间早于 max_age_s 的真实文件。目录不存在时什么也不做。"""
    try:
        entries = list(os.scandir(directory))
    except FileNotFoundError:
        return
    for entry in entries:
        if not name.fullmatch(entry.name):
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            info = entry.stat(follow_symlinks=False)
            if now - info.st_mtime < max_age_s:
                continue
            if not dry_run:
                os.unlink(entry.path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            summary.errors += 1
            print(f"cleanup: 无法删除 {entry.path}：{exc}", file=sys.stderr)
            continue
        summary.removed[label] += 1
        summary.freed_bytes += info.st_size


def cleanup(
    root: Path,
    *,
    results_days: float = 7.0,
    logs_days: float = 7.0,
    backup_days: float = 3.0,
    dry_run: bool = False,
    now: float | None = None,
) -> Summary:
    """按保留天数清理数据根 root。now 默认取当前时间，测试时可以指定。"""
    moment = time.time() if now is None else now
    summary = Summary()
    plan = (
        (root / "jobs" / "results", RESULT_NAME, "results", results_days),
        (root / "jobs" / "logs", LOG_NAME, "logs", logs_days),
        (root / "models", BACKUP_NAME, "backups", backup_days),
    )
    for directory, pattern, label, days in plan:
        sweep(directory, pattern, label=label, max_age_s=days * DAY_S, now=moment, dry_run=dry_run, summary=summary)
    return summary


def _days(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"不是数字：{text}") from None
    if value < MIN_DAYS:
        raise argparse.ArgumentTypeError(f"保留天数不能小于 {MIN_DAYS:g} 天")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="清理 FreeCAD 节点上过期的执行记录和备份文件")
    parser.add_argument("--data-dir", default=os.environ.get("AICAD_DATA_DIR", DEFAULT_DATA_ROOT))
    parser.add_argument("--results-days", type=_days, default=7.0)
    parser.add_argument("--logs-days", type=_days, default=7.0)
    parser.add_argument("--backup-days", type=_days, default=3.0)
    parser.add_argument("--dry-run", action="store_true", help="只统计，不删除")
    args = parser.parse_args(argv)

    root = Path(args.data_dir)
    if not (root / "jobs" / "results").is_dir():
        print(f"cleanup: {root} 不是 FreeCAD 数据目录（找不到 jobs/results），没有删除任何东西", file=sys.stderr)
        return EXIT_BAD_ROOT

    summary = cleanup(
        root,
        results_days=args.results_days,
        logs_days=args.logs_days,
        backup_days=args.backup_days,
        dry_run=args.dry_run,
    )
    verb = "将删除" if args.dry_run else "已删除"
    counts = " ".join(f"{label}={count}" for label, count in summary.removed.items())
    print(f"cleanup: {verb} {counts}，释放 {summary.freed_bytes} 字节，失败 {summary.errors}")
    return EXIT_ERRORS if summary.errors else 0


if __name__ == "__main__":
    sys.exit(main())
