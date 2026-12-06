#!/usr/bin/env python3
"""Long-running FreeCAD executor for the FreeCAD node (host set by FREECAD_NODE_HOST).

The MCP server starts the executor only while its stdio session is open. On the node the executor
has to run as a service, so this worker starts the same JobStore and Executor without MCP. It also
registers the data directory the way server.py does, so the web app's verify_dir check passes.

Environment:
    AICAD_DATA_DIR    data root, e.g. /opt/freecad-node/data/freecad (required)
    AICAD_FREECADCMD  freecadcmd path (required)
    AICAD_JOB_TIMEOUT per-job timeout in seconds (default 600)
    AICAD_PROJECT     checkout root that contains mcp/ and runtime/ (default: this file's parent's parent)
"""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path

# The node installs the code as /opt/freecad-node/{mcp,runtime,deploy}. In the repo the package is
# under mcp/freecad-mcp/. AICAD_MCP_DIR points at the directory that contains the freecad_mcp package.
_DEFAULT_MCP = Path(__file__).resolve().parents[2] / "mcp" / "freecad-mcp"
_MCP_DIR = Path(os.environ.get("AICAD_MCP_DIR") or _DEFAULT_MCP)
if not (_MCP_DIR / "freecad_mcp").is_dir():
    _MCP_DIR = Path(__file__).resolve().parents[1] / "mcp"
sys.path.insert(0, str(_MCP_DIR))

from freecad_mcp.executor import Executor  # noqa: E402
from freecad_mcp.identity import register, unregister  # noqa: E402
from freecad_mcp.jobs import JobStore  # noqa: E402


def main() -> int:
    data_dir = os.environ.get("AICAD_DATA_DIR")
    if not data_dir:
        print("AICAD_DATA_DIR is required", file=sys.stderr)
        return 2
    data_root = Path(data_dir).resolve()
    timeout_s = float(os.environ.get("AICAD_JOB_TIMEOUT") or 600)

    store = JobStore(data_root / "jobs")
    # The runner path is computed from executor.py's location, which differs between the repo layout
    # and the node layout. Pass it explicitly so the node does not depend on the checkout shape.
    runner = Path(os.environ.get("AICAD_RUNNER") or (_MCP_DIR.parent / "runtime" / "freecad" / "runner.py")).resolve()
    executor = Executor(store, data_root / "models", timeout_s=timeout_s, runner=runner)
    if not executor.available():
        print(f"FreeCAD not found at {executor.freecadcmd}", file=sys.stderr)
        return 3

    # Same registration as the MCP server, so the web app can confirm it reads the right directory.
    register(data_root)

    stop = {"flag": False}

    def request_stop(signum, frame):  # noqa: ARG001
        stop["flag"] = True
        executor.stop()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    print(f"executor ready: data={data_root} freecadcmd={executor.freecadcmd} timeout={timeout_s:g}s", flush=True)
    try:
        executor.start()
        while not stop["flag"]:
            signal.pause()
    finally:
        executor.stop()
        unregister(data_root)
    return 0


if __name__ == "__main__":
    sys.exit(main())
