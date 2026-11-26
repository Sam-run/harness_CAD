#!/usr/bin/env python3
"""启动前检查：FreeCAD 能不能运行，FreeCAD MCP 能不能启动、现在有没有在运行。

只用标准库，用系统的 python3 就能跑（此时 MCP 的 venv 可能还没建好，这正是要检查的内容之一）。

    python3 scripts/check_env.py            # 全部检查，有失败项时退出码为 1
    python3 scripts/check_env.py --running  # 同时要求 MCP 正在运行（Harness 会话已经打开后用）

检查项：
  1. FreeCAD：freecadcmd 存在，并且 --version 能跑出结果。FreeCAD 没有常驻进程，每个建模任务才起一个，
     所以这里的"启动"指"能被拉起"。
  2. MCP 启动自检：用 venv 里的 Python 真正起一个 MCP 进程，走 stdio 握手并读工具列表，和契约对账。
     自检用临时数据目录，不会碰真实的任务队列和实例登记。
  3. cordis.patch.yml 里 mcp-freecad 的 command、args、cwd 路径是否存在、是否指向本仓库。
  4. MCP 运行状态：真实数据目录下 instances/ 里有没有存活进程的登记（MCP 由 Harness 在会话里拉起）。
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = ROOT / "mcp" / "freecad-mcp"
VENV_PYTHON = MCP_DIR / ".venv" / "bin" / "python"
SERVER = MCP_DIR / "server.py"
RUNNER = ROOT / "runtime" / "freecad" / "runner.py"
PATCH = ROOT / "cordis.patch.yml"
CONTRACT = ROOT / "contracts" / "cad-tools.json"
DEFAULT_FREECADCMD = "/Applications/FreeCAD.app/Contents/Resources/bin/freecadcmd"

OK, FAIL, INFO = "通过", "失败", "提示"
_VERSION_TIMEOUT_S = 90  # 首次启动会被 macOS 校验，可能要十几秒
_HANDSHAKE_TIMEOUT_S = 30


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


def _expected_tools() -> set[str] | None:
    try:
        return set(json.loads(CONTRACT.read_text(encoding="utf-8"))["tools"])
    except (OSError, ValueError, KeyError):
        return None


def _reader(stream, lines: "queue.Queue[str | None]") -> None:
    for line in stream:
        lines.put(line)
    lines.put(None)


def _wait_response(lines: "queue.Queue[str | None]", want_id: int, timeout_s: float) -> dict:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            line = lines.get(timeout=max(deadline - time.monotonic(), 0.01))
        except queue.Empty:
            raise TimeoutError(f"{timeout_s:.0f} 秒内没有收到响应")
        if line is None:
            raise EOFError("MCP 进程在握手完成前退出")
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict) and message.get("id") == want_id:
            return message


def list_mcp_tools(python: Path = VENV_PYTHON, server: Path = SERVER, timeout_s: float = _HANDSHAKE_TIMEOUT_S) -> set[str]:
    """起一个真实的 MCP 进程，走 stdio 握手后返回它的工具名集合。失败抛异常，异常信息里带 stderr 末尾。

    数据目录用临时目录：服务启动时会登记实例，并把"上次遗留在 running 里的任务"重新入队，
    指向真实数据目录会干扰正在运行的 MCP。
    """
    with tempfile.TemporaryDirectory(prefix="aicad-check-") as tmp:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", ""), "AICAD_DATA_DIR": tmp}
        if os.environ.get("AICAD_FREECADCMD"):
            env["AICAD_FREECADCMD"] = os.environ["AICAD_FREECADCMD"]
        err_path = Path(tmp) / "stderr.log"
        with err_path.open("w", encoding="utf-8") as err:
            proc = subprocess.Popen(
                [str(python), str(server)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                text=True, encoding="utf-8", cwd=str(ROOT), env=env,
            )
            lines: queue.Queue = queue.Queue()
            threading.Thread(target=_reader, args=(proc.stdout, lines), daemon=True).start()
            try:
                send = lambda m: (proc.stdin.write(json.dumps(m) + "\n"), proc.stdin.flush())  # noqa: E731
                send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "aicad-check", "version": "0"}}})
                _wait_response(lines, 1, timeout_s)
                send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
                reply = _wait_response(lines, 2, timeout_s)
                return {t["name"] for t in reply["result"]["tools"]}
            except (TimeoutError, EOFError, KeyError, BrokenPipeError, OSError) as exc:
                proc.kill()
                proc.wait()
                err.flush()
                tail = err_path.read_text(encoding="utf-8", errors="replace").strip()[-600:]
                raise RuntimeError(f"{exc}。{('MCP 的 stderr：' + tail) if tail else 'MCP 没有输出错误信息'}") from exc
            finally:
                try:
                    proc.stdin.close()  # stdin 关闭后服务正常退出
                    proc.wait(timeout=10)
                except (subprocess.TimeoutExpired, OSError):
                    proc.kill()
                    proc.wait()


def check_mcp_startup() -> list[tuple[str, str, str]]:
    if not VENV_PYTHON.is_file():
        return [(FAIL, "MCP 环境", f"找不到 {VENV_PYTHON}。执行：cd mcp/freecad-mcp && uv sync --python 3.12")]
    try:
        version = subprocess.run([str(VENV_PYTHON), "--version"], capture_output=True, text=True, timeout=15).stdout.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [(FAIL, "MCP 环境", f"venv 里的 Python 无法运行：{exc}。删掉 mcp/freecad-mcp/.venv 后重新执行 uv sync --python 3.12")]
    if not version.startswith("Python 3.12"):
        return [(FAIL, "MCP 环境", f"venv 的版本是“{version}”，需要 3.12。删掉 .venv 后执行 uv sync --python 3.12")]
    try:
        tools = list_mcp_tools()
    except RuntimeError as exc:
        return [(FAIL, "MCP 启动", f"{exc}。依赖缺失时执行：cd mcp/freecad-mcp && uv sync --python 3.12")]
    expected = _expected_tools()
    if expected is not None and tools != expected:
        diff = f"缺少 {sorted(expected - tools)}" if expected - tools else f"多出 {sorted(tools - expected)}"
        return [(FAIL, "MCP 启动", f"MCP 能启动，但工具列表与 contracts/cad-tools.json 不一致：{diff}")]
    return [(OK, "MCP 启动", f"{version}，stdio 握手成功，{len(tools)} 个工具")]


def _mcp_block(text: str) -> str:
    """cordis.patch.yml 里 mcp-freecad 条目的文本（去掉注释行）。"""
    body = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    start = body.find("id: mcp-freecad")
    if start < 0:
        return ""
    nxt = re.search(r"^\s*-\s+id:\s", body[start + 1:], re.M)
    return body[start: start + 1 + nxt.start()] if nxt else body[start:]


def parse_patch_paths(text: str) -> dict[str, str]:
    """取出 mcp-freecad 的 command、args（第一项）、cwd。缺哪项就没有哪个键。"""
    block = _mcp_block(text)
    found: dict[str, str] = {}
    for key in ("command", "cwd"):
        m = re.search(rf"^\s*{key}:\s*(\S+)\s*$", block, re.M)
        if m:
            found[key] = m.group(1)
    m = re.search(r"^\s*args:\s*\n\s*-\s*(\S+)\s*$", block, re.M)
    if m:
        found["args"] = m.group(1)
    return found


def check_patch_paths(patch: Path = PATCH) -> list[tuple[str, str, str]]:
    try:
        paths = parse_patch_paths(patch.read_text(encoding="utf-8"))
    except OSError as exc:
        return [(FAIL, "preset 路径", f"读不到 {patch}：{exc}")]
    expected = {"command": VENV_PYTHON, "args": SERVER, "cwd": ROOT}
    if set(paths) != set(expected):
        return [(FAIL, "preset 路径", f"{patch.name} 里没有找到 mcp-freecad 的 {sorted(set(expected) - set(paths))}")]
    results: list[tuple[str, str, str]] = []
    for key, want in expected.items():
        got = Path(paths[key])
        exists = got.is_dir() if key == "cwd" else got.is_file()
        if not exists:
            results.append((FAIL, f"preset 路径 {key}", f"{got} 不存在。把 {patch.name} 里 mcp-freecad 的 command、args、cwd 改成本机克隆路径 {ROOT}"))
        elif os.path.normpath(got) != os.path.normpath(want):
            results.append((INFO, f"preset 路径 {key}", f"{got} 存在，但不是本仓库的 {want}；Harness 会用它指向的那份"))
    return results or [(OK, "preset 路径", f"{patch.name} 里的 command、args、cwd 都存在并指向本仓库")]


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # 进程存在，只是不属于当前用户
    return True


def running_instances(data_dir: Path) -> list[dict]:
    """数据目录下登记过、且进程仍然存活的 MCP。"""
    out: list[dict] = []
    for path in sorted((data_dir / "instances").glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict) and isinstance(record.get("pid"), int) and _pid_alive(record["pid"]):
            out.append(record)
    return out


def check_mcp_running(data_dir: Path, require: bool) -> list[tuple[str, str, str]]:
    alive = running_instances(data_dir)
    if alive:
        pids = "、".join(str(r["pid"]) for r in alive)
        return [(OK, "MCP 运行状态", f"运行中，pid {pids}（数据目录 {data_dir}）")]
    if require:
        return [(FAIL, "MCP 运行状态", f"{data_dir} 下没有存活的 MCP 登记。确认 Harness 已重启、会话选了 AI CAD 设计师；仍不行就查 cordis.patch.yml 的路径")]
    return [(INFO, "MCP 运行状态", f"{data_dir} 下没有存活的 MCP。MCP 由 Harness 在会话里拉起，会话打开前这是正常的；打开后可用 --running 复查")]


def main(argv: list[str]) -> int:
    unknown = [a for a in argv if a != "--running"]
    if unknown:
        print(f"不认识的参数：{' '.join(unknown)}\n用法：python3 scripts/check_env.py [--running]", file=sys.stderr)
        return 2
    data_dir = Path(os.environ.get("AICAD_DATA_DIR") or ROOT / "data" / "freecad")
    results: list[tuple[str, str, str]] = []
    results += check_freecad()
    results += check_mcp_startup()
    results += check_patch_paths()
    results += check_mcp_running(data_dir, require="--running" in argv)
    for level, name, detail in results:
        print(f"[{level}] {name}：{detail}")
    failed = sum(1 for level, _, _ in results if level == FAIL)
    print("\n全部通过" if not failed else f"\n{failed} 项失败")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
