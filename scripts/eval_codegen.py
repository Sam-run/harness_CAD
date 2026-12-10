"""对话式建模的回归评估：固定原图、固定追问，输出成功率、剪影 IoU、追问的变化范围。

用的是和线上同一套 app/agent（提示词、工具、历史处理），节点用 SSH 连（本机替身或真实节点），
版本只落在输出目录，不写数据库、不上传 COS。会真实调用模型，每次建模约几分钟，请控制 --runs。

用法（本机替身节点，先启动 worker，环境变量见 ~/.config/harness_cad/local-node/local-node.env）：
    set -a; . ~/.config/harness_cad/local-node/local-node.env; set +a
    .venv/bin/python scripts/eval_codegen.py --runs 3 --tag base
输出：scratch/eval/<tag>/run<i>/（每个版本的代码、预览、叠图、result.json）和 scratch/eval/<tag>/summary.json。
对比两组做法时，用不同的 --tag 和 --prompt-file（替换系统提示词的“目标”之外的整段，见 --help），每组至少 5 次。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import secrets
import statistics
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 只取模型的配置，不读 .env 里的数据库和 COS
for _line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
    _k, _, _v = _line.partition("=")
    if _k in ("KIMI_BASE_URL", "KIMI_MODEL", "KIMI_API_KEY", "LLM_PROVIDER"):
        os.environ.setdefault(_k, _v.strip())

# 本地调试：存在本地模型配置时覆盖上面的 KIMI_*，与 scripts/local-app.sh 的做法一致。
# 配置文件在仓库之外；不想用时删除或改名它。只按行解析，不 source，密钥不打印。
_LOCAL_LLM_ENV = Path.home() / ".config/harness_cad/local-llm.env"
if _LOCAL_LLM_ENV.is_file():
    _local: dict[str, str] = {}
    for _line in _LOCAL_LLM_ENV.read_text(encoding="utf-8").splitlines():
        _k, _, _v = _line.partition("=")
        _local[_k.strip()] = _v.strip()
    for _src, _dst in (
        ("LOCAL_LLM_BASE_URL", "KIMI_BASE_URL"),
        ("LOCAL_LLM_MODEL", "KIMI_MODEL"),
        ("LOCAL_LLM_API_KEY", "KIMI_API_KEY"),
    ):
        if not _local.get(_src):
            raise SystemExit(f"{_LOCAL_LLM_ENV} 缺少 {_src}")
        os.environ[_dst] = _local[_src]
    print(f"本地调试：模型走本地服务 {os.environ['KIMI_BASE_URL']}，模型 {os.environ['KIMI_MODEL']}", file=sys.stderr)

from app.agent import prompt as prompt_module
from app.agent.deviation import attach_deviation
from app.agent.measure import measurement_text
from app.agent.runner import build_agent, run_turn
from app.agent.tools import ModelCodeFailed, RunOutcome, SavedVersion
from app.config import Settings
from app.llm.client import kimi_model, model_settings
from app.sandbox.ssh import SshSandboxClient, node_target_from_settings
from app.services import node_jobs

FIRST = "根据这张图片，帮我生成一个 CAD 内容"
MEASURE_SCRIPT = ROOT / "runtime/freecad/image_measure.py"
SCORE_SCRIPT = ROOT / "scripts/eval_image_score.py"
FREECAD_PY = "/Applications/FreeCAD.app/Contents/Resources/bin/python"

# 评估用的原图。edge_score 为真时，每次成功运行再算一次模型 front 预览和原图的边缘 F1（见 scripts/eval_image_score.py）：
# 它只在原图本身是同一个渲染器出的 CAD 预览图时才有意义，所以手绘线稿的耳机不开。
CASES: dict[str, dict[str, Any]] = {
    "earphone": {
        "image": ROOT / "scratch/codegen_spike/ref/ref.png",
        "mask": ROOT / "scratch/codegen_spike/ref/ref_mask.png",
        "followup": "耳挂再细一点，出音嘴做得圆润一些，像原图里的耳塞套。",
        "edge_score": False,
    },
    # 涡扇：原图是仓库里 TurbofanDisplayR5 模型（FreeCAD 构建）的 front 预览。机匣把内部结构都包住，外轮廓是一个矩形，
    # 剪影 IoU 只检查长宽比，所以靠边缘 F1 看内部结构（风扇叶片、压气机、燃烧室、涡轮、轴、锥体）。
    "turbofan": {
        "image": ROOT / "tests/fixtures/eval/turbofan/ref.png",
        "mask": ROOT / "tests/fixtures/eval/turbofan/ref_mask.png",
        "followup": "中间那个大圆柱（燃烧室）做粗一点，其余部分保持原样。",
        "edge_score": True,
    },
}


class EvalBackend:
    """把每次成功运行当成一个版本存到输出目录；记录每次运行的剪影 IoU。"""

    def __init__(self, out: Path, data_root: str, mask_b64: str | None, score_ref: Path | None = None) -> None:
        self.out, self.data_root, self.mask_b64, self.score_ref = out, data_root, mask_b64, score_ref
        self.client = SshSandboxClient(node_target_from_settings())
        self.tag = secrets.token_hex(3)
        self.versions: list[dict[str, Any]] = []
        self.runs: list[dict[str, Any]] = []  # 每次运行（含失败）的摘要
        self.ref_profile: dict[str, Any] | None = None  # 原图轮廓；有值时每次运行都对照原图（只在第一轮设置，见 one_run）
        self._pending: dict[str, Any] | None = None

    async def run(self, code: str, run_index: int) -> RunOutcome:
        doc = f"ev-{self.tag}-{len(self.versions)}-{run_index}"
        started = time.monotonic()
        try:
            result = await node_jobs.run_script(
                self.client, self.data_root, code, doc, ref_mask_png_b64=self.mask_b64, profile=self.ref_profile is not None
            )
            previews: dict[str, bytes] = {}
            overlay = None
            edge: dict[str, float] | None = None
            if result.get("ok"):
                attach_deviation(result, self.ref_profile)  # 和线上 NodeBackend.run 同一个函数
                _, previews = await node_jobs.fetch_script_files(self.client, self.data_root, doc, result)
                overlay = await node_jobs._read_optional(self.client, f"{self.data_root}/models/{doc}/overlay.png")
                if self.score_ref is not None and "front" in previews:
                    edge = await edge_score(self.score_ref, previews["front"], self.out)
        except (node_jobs.ScriptRunFailed, Exception) as exc:  # noqa: BLE001
            self.runs.append({"ok": False, "error": str(exc)[:200], "seconds": round(time.monotonic() - started, 1)})
            raise ModelCodeFailed(str(exc)) from None
        sil = result.get("silhouette") or {}
        self.runs.append({
            "ok": bool(result.get("ok")), "iou": sil.get("iou"), "seconds": round(time.monotonic() - started, 1),
            "error": None if result.get("ok") else (result.get("error") or {}).get("message", "")[:200],
            "isolated": (result.get("connectivity") or {}).get("isolated"),
            "edge_f1": (edge or {}).get("edge_f1"),
            "deviation": bool(result.get("deviation")),  # 这次运行的返回里是否带了对照原图的文字
        })
        self._pending = {"overlay": overlay, "iou": sil.get("iou"), "edge_f1": (edge or {}).get("edge_f1")}
        return RunOutcome(result, previews)

    async def save_version(self, code: str, outcome: RunOutcome, changes: dict[str, Any], replace: int | None = None) -> SavedVersion:
        n = replace if replace is not None else len(self.versions) + 1
        record = {"version": n, "code": code, "parts": outcome.result["parts"], "changes": changes, "iou": (self._pending or {}).get("iou")}
        if replace is None:
            self.versions.append(record)
        else:
            self.versions[n - 1] = record
        (self.out / f"v{n}.py").write_text(code, encoding="utf-8")
        for view, data in outcome.previews.items():
            (self.out / f"v{n}_{view}.png").write_bytes(data)
        if self._pending and self._pending["overlay"]:
            (self.out / f"v{n}_overlay.png").write_bytes(self._pending["overlay"])
        return SavedVersion(n, {}, {})


async def edge_score(ref: Path, preview: bytes, work: Path) -> dict[str, float] | None:
    """模型 front 预览和原图的边缘 F1。评估脚本自己的环境没有 numpy 和 PIL，所以交给 FreeCAD 自带 Python 算。

    算不出来（脚本报错、超时、图尺寸不同）返回 None，不让打分的问题变成建模运行失败。
    """
    tmp = work / ".score_front.png"
    try:
        tmp.write_bytes(preview)
        proc = await asyncio.create_subprocess_exec(
            FREECAD_PY, str(SCORE_SCRIPT), str(ref), str(tmp), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
        return json.loads(out) if proc.returncode == 0 else None
    except Exception:  # noqa: BLE001
        return None


def measure_text(image: Path) -> str:
    """量图试验：从原图量出布局数字，作为文字补充给模型。和线上用同一份节点代码、同一段文字（app/agent/measure.py）。

    本机用 FreeCAD 自带 Python 直接跑节点侧的 image_measure（它带 numpy/PIL/scipy，评估脚本自己的环境没有）。
    不用手工剪影 ref_mask.png（它只用来算 IoU）。图不满足量图前提时返回空串，这一轮退回不附数字。
    """
    import subprocess

    proc = subprocess.run([FREECAD_PY, str(MEASURE_SCRIPT), str(image)], check=False, capture_output=True, text=True, timeout=60)
    proc.check_returncode()
    reply = json.loads(proc.stdout)
    if not reply["ok"]:
        print(f"量图跳过：{reply['reason']}", file=sys.stderr)
        return ""
    return measurement_text(reply["measurement"])


def change_counts(changes: dict[str, Any]) -> dict[str, Any]:
    return {
        "added": len(changes.get("added", [])), "removed": len(changes.get("removed", [])), "renamed": len(changes.get("renamed", [])),
        "modified": sorted(changes.get("modified", {})), "unchanged": len(changes.get("unchanged", [])),
    }


async def one_turn(backend: EvalBackend, settings: Settings, text: str, images: list, history: str, cur: dict[str, Any], thinking: bool) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    started = time.monotonic()
    first_run = len(backend.runs)
    async with kimi_model(timeout_s=300.0, settings=settings) as model:
        result = await run_turn(
            model=model, model_settings=model_settings(max_tokens=12000, temperature=None, thinking=thinking),
            backend=backend, emit=events.append, text=text, images=images, history_json=history, agent=build_agent(), **cur,
        )
    runs = backend.runs[first_run:]
    ok_runs = [r for r in runs if r["ok"]]
    last_iou = next((r["iou"] for r in reversed(ok_runs) if r.get("iou") is not None), None)
    last_edge = next((r["edge_f1"] for r in reversed(ok_runs) if r.get("edge_f1") is not None), None)
    versions = [e for e in events if e["type"] == "version"]
    return {
        "seconds": round(time.monotonic() - started), "requests": (result.usage or {}).get("requests"),
        "runs": len(runs), "ok_runs": len(ok_runs), "ious": [r.get("iou") for r in ok_runs], "iou": last_iou,
        "edge_f1": last_edge,
        "version": result.versions[-1] if result.versions else None, "error": result.error, "reply": result.text[:600],
        "run_log": runs,  # 每次运行（含失败）的 ok、iou、耗时、错误，用来汇总失败原因
        "changes": change_counts(versions[-1]["changes"]) if versions else None,
        "history_json": result.history_json,
    }


async def one_run(index: int, args: argparse.Namespace, out_root: Path, settings: Settings) -> dict[str, Any]:
    out = out_root / f"run{index}"
    out.mkdir(parents=True, exist_ok=True)
    case = CASES[args.case]
    image, mask = case["image"], case["mask"]
    mask_b64 = base64.b64encode(mask.read_bytes()).decode() if mask.exists() and not args.no_mask else None
    backend = EvalBackend(out, os.environ["AICAD_NODE_DATA_DIR"], mask_b64, score_ref=image if case["edge_score"] else None)
    summary: dict[str, Any] = {"index": index, "case": args.case}
    if args.deviation:
        reply = await node_jobs.measure_image(backend.client, backend.data_root, image.read_bytes(), profile=True)
        backend.ref_profile = reply.get("profile") if reply.get("ok") else None
        summary["deviation_reference"] = "ok" if backend.ref_profile else f"跳过：{reply.get('reason') or '节点没有返回 profile'}"
    first = FIRST + (measure_text(image) if args.measure else "")
    build = await one_turn(backend, settings, first, [(image.read_bytes(), "image/png")], "[]", {}, args.thinking)
    history = build.pop("history_json")
    summary["build"] = build
    backend.ref_profile = None  # 追问不对照原图，和线上一致
    if args.followup and backend.versions and not build["error"]:
        cur = backend.versions[-1]
        follow = await one_turn(
            backend, settings, case["followup"], [], history,
            {"current_version": cur["version"], "current_code": cur["code"], "current_parts": cur["parts"]}, args.thinking,
        )
        follow.pop("history_json")
        summary["followup"] = follow
    summary["parts"] = len(backend.versions[-1]["parts"]) if backend.versions else 0
    (out / "result.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    return summary


def stats(values: list[float]) -> dict[str, float] | None:
    values = [v for v in values if v is not None]
    if not values:
        return None
    return {"mean": round(statistics.mean(values), 3), "min": min(values), "max": max(values), "n": len(values)}


def failure_kinds(results: list[dict[str, Any]]) -> dict[str, int]:
    """把失败运行的错误归类计数（取错误信息的前 40 个字，足够区分扫掠、几何无效、OCC 内核报错等）。"""
    counts: dict[str, int] = {}
    for r in results:
        for turn in ("build", "followup"):
            for run in (r.get(turn) or {}).get("run_log", []):
                if not run["ok"]:
                    key = (run.get("error") or "未知")[:40]
                    counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: -kv[1]))


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    builds = [r["build"] for r in results]
    follows = [r["followup"] for r in results if "followup" in r]
    return {
        "runs": len(results),
        "build_success": f"{sum(1 for b in builds if b['version'] and not b['error'])}/{len(builds)}",
        "build_iou": stats([b["iou"] for b in builds]),
        "build_edge_f1": stats([b.get("edge_f1") for b in builds]),
        "run_fail_rate": f"{sum(b['runs'] - b['ok_runs'] for b in builds)}/{sum(b['runs'] for b in builds)}",
        "build_seconds": stats([b["seconds"] for b in builds]),
        "failure_kinds": failure_kinds(results),
        "followup_success": f"{sum(1 for f in follows if f['version'] and not f['error'])}/{len(follows)}" if follows else None,
        "followup_iou": stats([f["iou"] for f in follows]),
        "followup_edge_f1": stats([f.get("edge_f1") for f in follows]),
        "followup_modified_parts": stats([len(f["changes"]["modified"]) for f in follows if f["changes"]]),
        "followup_removed_or_added": stats([f["changes"]["removed"] + f["changes"]["added"] for f in follows if f["changes"]]),
    }


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--case", choices=sorted(CASES), default="earphone", help="用哪张原图和对应的追问。turbofan 的原图是仓库里涡扇模型的 front 预览，额外输出边缘 F1")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--parallel", type=int, default=2, help="并行数。节点单任务串行、本机内存有限，别开太大")
    ap.add_argument("--followup", action="store_true", help="建模后再发一次固定追问")
    ap.add_argument("--thinking", action="store_true")
    ap.add_argument("--no-mask", action="store_true", help="不传原图剪影（不算 IoU）")
    ap.add_argument("--measure", action="store_true", help="量图试验：把从原图量出的布局数字（相对单位）附在第一条消息里，与线上 AICAD_MEASURE_IMAGE 相同")
    ap.add_argument("--deviation", action="store_true", help="P2：第一轮每次运行成功后，把模型正视轮廓和原图轮廓的逐高度对照附在工具返回里，与线上 AICAD_DEVIATION_FEEDBACK 相同")
    ap.add_argument("--tag", default="")
    ap.add_argument("--prompt-file", help="用这个文件的内容整体替换系统提示词（A/B 试验用，需含 {max_runs} 占位）")
    args = ap.parse_args()

    if args.prompt_file:
        prompt_module._SYSTEM = Path(args.prompt_file).read_text(encoding="utf-8")
    tag = args.tag or time.strftime("%m%d-%H%M%S")
    out_root = ROOT / "scratch/eval" / tag
    out_root.mkdir(parents=True, exist_ok=True)
    settings = Settings()
    sem = asyncio.Semaphore(args.parallel)

    async def guarded(i: int) -> dict[str, Any]:
        async with sem:
            try:
                r = await one_run(i, args, out_root, settings)
            except Exception as exc:  # noqa: BLE001  一次失败不拖垮整批
                r = {"index": i, "build": {"version": None, "error": f"{type(exc).__name__}: {str(exc)[:200]}", "runs": 0, "ok_runs": 0, "iou": None, "seconds": 0}}
            b = r["build"]
            line = f"[run {i}] 建模 {b['seconds']}s 运行 {b['ok_runs']}/{b['runs']} iou={b['iou']} 版本={b['version']} 错误={b['error']}"
            if "followup" in r:
                f = r["followup"]
                line += f"\n        追问 {f['seconds']}s 运行 {f['ok_runs']}/{f['runs']} iou={f['iou']} 改动零件={f['changes'] and f['changes']['modified']}"
            print(line, flush=True)
            return r

    results = await asyncio.gather(*(guarded(i + 1) for i in range(args.runs)))
    summary = summarize(list(results))
    (out_root / "summary.json").write_text(json.dumps({"args": vars(args), "summary": summary}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    print("输出目录：", out_root)


if __name__ == "__main__":
    asyncio.run(main())
