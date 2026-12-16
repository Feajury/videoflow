"""Configuration loader for external platform API endpoints and default parameters.

All concrete endpoint URLs, headers, and static request parameters are loaded
from an external JSON config file (gitignored in the repository):

Lookup order:
  1. Path set in ``VIDEOFLOW_BILIBILI_ENDPOINTS_PATH``
  2. ``~/.videoflow/bilibili_endpoints.json``
  3. ``<repo_root>/config/bilibili_endpoints.json``

Copy ``config/bilibili_endpoints.example.json`` to ``config/bilibili_endpoints.json``
and populate your endpoints before running platform API features.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_CANDIDATES = (
    Path.home() / ".videoflow" / "bilibili_endpoints.json",
    _REPO_ROOT / "config" / "bilibili_endpoints.json",
)


def resolve_endpoints_config_path() -> str | None:
    env_path = os.environ.get("VIDEOFLOW_BILIBILI_ENDPOINTS_PATH", "").strip()
    if env_path and os.path.isfile(env_path):
        return os.path.abspath(env_path)
    for candidate in _DEFAULT_CANDIDATES:
        if candidate.is_file():
            return str(candidate.resolve())
    return None


@lru_cache(maxsize=1)
def load_endpoints_config() -> dict[str, Any]:
    path = resolve_endpoints_config_path()
    if not path:
        return {}
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def reload_endpoints_config() -> dict[str, Any]:
    load_endpoints_config.cache_clear()
    return load_endpoints_config()


def get_endpoint_spec(name: str) -> dict[str, Any]:
    cfg = load_endpoints_config()
    endpoints = cfg.get("endpoints") or {}
    spec = endpoints.get(name)
    if not isinstance(spec, dict) or not spec.get("url"):
        raise RuntimeError(
            f"Missing endpoint configuration for '{name}'. "
            "Copy config/bilibili_endpoints.example.json to config/bilibili_endpoints.json "
            "or set VIDEOFLOW_BILIBILI_ENDPOINTS_PATH."
        )
    return spec


def get_endpoint_url(name: str) -> str:
    return str(get_endpoint_spec(name)["url"])


def get_endpoint_params(name: str, **overrides: Any) -> dict[str, Any]:
    spec = get_endpoint_spec(name)
    params = dict(spec.get("default_params") or {})
    params.update(overrides)
    return params


def get_endpoint_headers(name: str, **format_kwargs: Any) -> dict[str, str]:
    spec = get_endpoint_spec(name)
    raw = spec.get("headers") or {}
    return {
        str(k): (str(v).format(**format_kwargs) if format_kwargs else str(v))
        for k, v in raw.items()
    }


def get_header_group(group_name: str, **format_kwargs: Any) -> dict[str, str]:
    cfg = load_endpoints_config()
    groups = cfg.get("headers") or {}
    raw = groups.get(group_name) or {}
    return {
        str(k): (str(v).format(**format_kwargs) if format_kwargs else str(v))
        for k, v in raw.items()
    }


def get_upos_endpoint_fallbacks() -> dict[str, str]:
    cfg = load_endpoints_config()
    raw = cfg.get("upos_endpoint_fallbacks") or {}
    return {str(k): str(v) for k, v in raw.items()}
