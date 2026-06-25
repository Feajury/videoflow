"""Configuration and data persistence for the management system.

Data is stored as JSON files under the network share's .videoflow/ directory.
"""

import json
import os
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Optional

# ── data root on the network share ──────────────────────────────────
DEFAULT_SHARE = r"\\192.168.31.241\test"
DATA_DIR = os.path.join(DEFAULT_SHARE, ".videoflow")

CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
GAME_TYPES_PATH = os.path.join(DATA_DIR, "game_types.json")
RAW_VIDEOS_PATH = os.path.join(DATA_DIR, "raw_videos.json")
SEGMENTS_PATH = os.path.join(DATA_DIR, "segments.json")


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
    watch_dir: str = os.path.join(DEFAULT_SHARE, "待剪辑")
    output_dir: str = os.path.join(DEFAULT_SHARE, "已剪辑")
    local_work_dir: str = r"D:\code\videoflow\temp"
    trim_defaults: TrimDefaults = field(default_factory=TrimDefaults)


def _ensure_data_dir():
    os.makedirs(DATA_DIR, exist_ok=True)


def load_config() -> Config:
    _ensure_data_dir()
    if not os.path.isfile(CONFIG_PATH):
        cfg = Config()
        save_config(cfg)
        return cfg
    with open(CONFIG_PATH, encoding="utf-8") as f:
        data = json.load(f)
    td = data.get("trim_defaults", {})
    return Config(
        watch_dir=data.get("watch_dir", Config.watch_dir),
        output_dir=data.get("output_dir", Config.output_dir),
        local_work_dir=data.get("local_work_dir", Config.local_work_dir),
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
            "trim_defaults": asdict(cfg.trim_defaults),
        }
        # auto-detect ffmpeg before saving
        if data["trim_defaults"]["ffmpeg_path"] == "ffmpeg":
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
    """Return {game_name: {"default_tags": [...], "last_number": int}}."""
    _ensure_data_dir()
    if not os.path.isfile(GAME_TYPES_PATH):
        base = {
            "明日方舟": {"default_tags": ["明日方舟", "Arknights", "攻略", "塔防"], "last_number": 0},
            "原神": {"default_tags": ["原神", "Genshin", "开放世界", "冒险"], "last_number": 0},
            "绝区零": {"default_tags": ["绝区零", "Zenless Zone Zero", "动作"], "last_number": 0},
            "崩坏：星穹铁道": {"default_tags": ["崩坏：星穹铁道", "Honkai Star Rail", "回合制"], "last_number": 0},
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
