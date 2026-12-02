"""真实调用测试的 pytest 配置：把仓库根目录放进 sys.path，使 import app 可用。与 tests/unit/conftest.py 相同。"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
