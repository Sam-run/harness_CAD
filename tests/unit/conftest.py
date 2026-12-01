"""Pytest setup for unit tests.

Put the repo root on sys.path so ``import app`` works without installing the
project. The root is inserted only once, and only when it is missing.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
