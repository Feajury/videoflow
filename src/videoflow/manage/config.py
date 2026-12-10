"""Configuration and data persistence for the video management system.

Platform-aware: Windows uses network share; macOS/Linux uses local project data/.
"""

import json
import os
import platform
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# ── platform-aware data root ─────────────────────────────────────────

def _is_windows() -> bool:
    return platform.system() == "Windows"


def _project_root() -> Path:
    """Resolve the project root (3 levels up from this file: src/videoflow/manage/config.py)."""
    return Path(__file__).resolve().parents[3]


def _default_data_root() -> str:
    """Data root for video storage (scan/watch/output)."""
    if _is_windows():
        return r"\\192.168.31.241\test"
    # macOS: use external drive if mounted
    external = Path("/Volumes/mycloud")
    if external.is_dir():
        return str(external)
    return str(_project_root() / "data")


def _default_local_work() -> str:
    """Local working directory for temporary processing."""
    if _is_windows():
        return r"D:\code\videoflow\temp"
    return str(_project_root() / "temp")


def _default_watch_dir() -> str:
    if _is_windows():
        return r"\\192.168.31.241\test\待剪辑"
    external = Path("/Volumes/mycloud")
    if external.is_dir():
        return str(external / "待剪辑")
    return str(_project_root() / "data" / "待剪辑")


def _default_output_dir() -> str:
    if _is_windows():
        return r"\\192.168.31.241\test\已剪辑"
    external = Path("/Volumes/mycloud")
    if external.is_dir():
        return str(external / "已剪辑")
    return str(_project_root() / "data" / "已剪辑")


def _default_archive_dir() -> str:
    """Root directory for published-video archives."""
    if _is_windows():
        return r"\\192.168.31.158\video\游戏记录"
    return "/Volumes/video/游戏记录"


_DEFAULT_SHARE = _default_data_root()
DATA_DIR = os.path.expanduser("~/.videoflow")  # data root no longer depends on external drive

CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
GAME_TYPES_PATH = os.path.join(DATA_DIR, "game_types.json")
RAW_VIDEOS_PATH = os.path.join(DATA_DIR, "raw_videos.json")
SEGMENTS_PATH = os.path.join(DATA_DIR, "segments.json")
GLOBAL_TAGS_PATH = os.path.join(DATA_DIR, "global_tags.json")


# ── config defaults ─────────────────────────────────────────────────

@dataclass
class TrimDefaults:
    segment_duration: float = 180.0
    freeze_duration: float = 5.0
    black_duration: float = 3.0
    white_duration: float = 3.0
    low_motion_duration: float = 5.0
    low_motion_noise: float = 0.01
    ffmpeg_path: str = "ffmpeg"


@dataclass
class Config:
    watch_dir: str = field(default_factory=_default_watch_dir)
    output_dir: str = field(default_factory=_default_output_dir)
    local_work_dir: str = field(default_factory=_default_local_work)
    download_dir: str = field(default_factory=lambda: os.path.expanduser("~/Downloads/Bilibili"))
    archive_dir: str = field(default_factory=_default_archive_dir)
    schedule_interval_hours: int = 3
    trim_defaults: TrimDefaults = field(default_factory=TrimDefaults)


def _ensure_data_dir():
    os.makedirs(DATA_DIR, exist_ok=True)


def _default_config() -> Config:
    """Create a Config with all platform-aware defaults."""
    return Config()


def load_config() -> Config:
    _ensure_data_dir()
    if not os.path.isfile(CONFIG_PATH):
        cfg = _default_config()
        save_config(cfg)
        return cfg
    with open(CONFIG_PATH, encoding="utf-8") as f:
        data = json.load(f)
    td = data.get("trim_defaults", {})
    defaults = _default_config()
    return Config(
        watch_dir=data.get("watch_dir", defaults.watch_dir),
        output_dir=data.get("output_dir", defaults.output_dir),
        local_work_dir=data.get("local_work_dir", defaults.local_work_dir),
        download_dir=data.get("download_dir", defaults.download_dir),
        archive_dir=data.get("archive_dir", defaults.archive_dir),
        schedule_interval_hours=data.get("schedule_interval_hours", defaults.schedule_interval_hours),
        trim_defaults=TrimDefaults(
            segment_duration=td.get("segment_duration", 180.0),
            freeze_duration=td.get("freeze_duration", 5.0),
            black_duration=td.get("black_duration", 3.0),
            white_duration=td.get("white_duration", 3.0),
            low_motion_duration=td.get("low_motion_duration", 5.0),
            low_motion_noise=td.get("low_motion_noise", 0.01),
            ffmpeg_path=td.get("ffmpeg_path", "ffmpeg"),
        ),
    )


def save_config(cfg: Config):
    _ensure_data_dir()
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        data = {
            "watch_dir": cfg.watch_dir,
            "output_dir": cfg.output_dir,
            "local_work_dir": cfg.local_work_dir,
            "download_dir": cfg.download_dir,
            "archive_dir": cfg.archive_dir,
            "schedule_interval_hours": cfg.schedule_interval_hours,
            "trim_defaults": asdict(cfg.trim_defaults),
        }
        # auto-detect ffmpeg before saving
        if data["trim_defaults"]["ffmpeg_path"] == "ffmpeg":
            if _is_windows():
                candidates = [
                    r"D:\soft\ffmpeg-2026-03-18-git-106616f13d-full_build\bin\ffmpeg.exe",
                    r"D:\soft\ffmpeg\bin\ffmpeg.exe",
                    r"C:\ffmpeg\bin\ffmpeg.exe",
                ]
                for c in candidates:
                    if os.path.isfile(c):
                        data["trim_defaults"]["ffmpeg_path"] = c
                        cfg.trim_defaults.ffmpeg_path = c
                        break
        json.dump(data, f, indent=2, ensure_ascii=False)


# ── game types ──────────────────────────────────────────────────────

def load_game_types() -> dict:
    """Return {game_name: {default_tags, last_number, platform, description}}."""
    _ensure_data_dir()
    if not os.path.isfile(GAME_TYPES_PATH):
        base = {
            "明日方舟": {"default_tags": ["明日方舟", "Arknights", "攻略", "塔防"], "last_number": 0},
            "原神": {"default_tags": ["原神", "Genshin", "开放世界", "冒险"], "last_number": 0},
            "绝区零": {"default_tags": ["绝区零", "Zenless Zone Zero", "动作"], "last_number": 0},
            "崩坏：星穹铁道": {"default_tags": ["崩坏：星穹铁道", "Honkai Star Rail", "回合制"], "last_number": 0},
            "穿越火线": {"default_tags": ["穿越火线", "CF", "FPS", "射击游戏", "游戏实况"], "last_number": 0},
        }
        save_game_types(base)
        return base
    with open(GAME_TYPES_PATH, encoding="utf-8") as f:
        return json.load(f)


def save_game_types(types: dict):
    _ensure_data_dir()
    with open(GAME_TYPES_PATH, "w", encoding="utf-8") as f:
        json.dump(types, f, indent=2, ensure_ascii=False)


# ── raw videos ──────────────────────────────────────────────────────

def load_raw_videos() -> list[dict]:
    _ensure_data_dir()
    if not os.path.isfile(RAW_VIDEOS_PATH):
        return []
    with open(RAW_VIDEOS_PATH, encoding="utf-8") as f:
        return json.load(f)


def save_raw_videos(videos: list[dict]):
    _ensure_data_dir()
    with open(RAW_VIDEOS_PATH, "w", encoding="utf-8") as f:
        json.dump(videos, f, indent=2, ensure_ascii=False)


# ── segments ────────────────────────────────────────────────────────

def load_segments() -> list[dict]:
    _ensure_data_dir()
    if not os.path.isfile(SEGMENTS_PATH):
        return []
    with open(SEGMENTS_PATH, encoding="utf-8") as f:
        return json.load(f)


def save_segments(segments: list[dict]):
    _ensure_data_dir()
    with open(SEGMENTS_PATH, "w", encoding="utf-8") as f:
        json.dump(segments, f, indent=2, ensure_ascii=False)


# ── global default tags ────────────────────────────────────────────────

def load_global_tags() -> list[str]:
    """Return list of global default tags applied to all published videos."""
    _ensure_data_dir()
    if not os.path.isfile(GLOBAL_TAGS_PATH):
        default = ["游戏实况", "老三带你玩"]
        save_global_tags(default)
        return default
    with open(GLOBAL_TAGS_PATH, encoding="utf-8") as f:
        return json.load(f)


def save_global_tags(tags: list[str]):
    _ensure_data_dir()
    with open(GLOBAL_TAGS_PATH, "w", encoding="utf-8") as f:
        json.dump(tags, f, indent=2, ensure_ascii=False)
