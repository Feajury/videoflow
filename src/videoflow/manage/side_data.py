"""Runtime activity dataset loader for VideoFlow.

To keep the repository free of personal/runtime activity records, this module
ships with empty defaults and dynamically loads local runtime data when present.

Lookup order (first existing file wins):
  1. Path configured via the ``VIDEOFLOW_SIDE_DATA_PATH`` environment variable
  2. ``~/.videoflow/side_data.py``
  3. ``<repo_root>/data/side_data.py`` (gitignored)
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from typing import Tuple

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_LOCAL_CANDIDATES = (
    Path.home() / ".videoflow" / "side_data.py",
    _REPO_ROOT / "data" / "side_data.py",
)


def resolve_side_data_path() -> str | None:
    """Return the active external runtime side_data.py path, or None if using empty defaults."""
    env_path = os.environ.get("VIDEOFLOW_SIDE_DATA_PATH", "").strip()
    if env_path and os.path.isfile(env_path):
        return os.path.abspath(env_path)
    for candidate in _DEFAULT_LOCAL_CANDIDATES:
        if candidate.is_file():
            return str(candidate.resolve())
    return None


def load_side_data(path: str | None = None) -> Tuple[list[dict], list[dict]]:
    """Load (POSTINGS_DATA, LIVE_DATA) from the given or resolved runtime file."""
    target = path or resolve_side_data_path()
    if not target or not os.path.isfile(target):
        return [], []
    spec = importlib.util.spec_from_file_location("videoflow_runtime_side_data", target)
    if spec is None or spec.loader is None:
        return [], []
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    postings = list(getattr(module, "POSTINGS_DATA", []) or [])
    live = list(getattr(module, "LIVE_DATA", []) or [])
    return postings, live


POSTINGS_DATA: list[dict]
LIVE_DATA: list[dict]
POSTINGS_DATA, LIVE_DATA = load_side_data()
