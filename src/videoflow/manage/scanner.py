"""Scan watch folders for new/unprocessed raw videos."""

import os
import time
from datetime import datetime, timezone

from .config import load_config, load_raw_videos, save_raw_videos

VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".avi", ".flv", ".wmv", ".ts", ".m4v"}


def _is_video_file(name: str) -> bool:
    _, ext = os.path.splitext(name)
    return ext.lower() in VIDEO_EXTS


def scan_raw_folder(game_type: str = "") -> list[dict]:
    """Scan the watch directory for new video files not yet in the database.

    Args:
        game_type: Optional game name to bind to all newly discovered videos.

    Returns the list of newly discovered video records.
    """
    cfg = load_config()
    watch_dir = cfg.watch_dir

    if not os.path.isdir(watch_dir):
        raise NotADirectoryError(f"Watch directory not found: {watch_dir}")

    existing = load_raw_videos()
    existing_paths = {v["file_path"] for v in existing}

    now = datetime.now(timezone.utc).isoformat()
    new_videos: list[dict] = []

    for entry in os.scandir(watch_dir):
        if not entry.is_file():
            continue
        if not _is_video_file(entry.name):
            continue

        abspath = os.path.abspath(entry.path)
        if abspath in existing_paths:
            continue

        vid: dict = {
            "id": f"rv_{int(time.time())}_{len(existing) + len(new_videos)}",
            "file_name": entry.name,
            "file_path": abspath,
            "file_size": entry.stat().st_size,
            "status": "pending",
            "discovered_at": now,
            "processed_at": None,
            "game_type": game_type,
            "game_number": 0,
            "game_title": "",
        }
        new_videos.append(vid)

    if new_videos:
        existing.extend(new_videos)
        save_raw_videos(existing)

    return new_videos


def get_all_raw_videos() -> list[dict]:
    return load_raw_videos()


def get_pending_raw_videos() -> list[dict]:
    return [v for v in load_raw_videos() if v["status"] == "pending"]


def update_raw_video(video_id: str, updates: dict) -> dict | None:
    videos = load_raw_videos()
    for v in videos:
        if v["id"] == video_id:
            v.update(updates)
            save_raw_videos(videos)
            return v
    return None


def bind_game(raw_video_id: str, game_type: str, title: str = "") -> dict | None:
    """Bind a game type to an existing raw video.

    Args:
        raw_video_id: The ID of the raw video to update.
        game_type: The game name (e.g. "明日方舟").
        title: Optional custom title for the video.

    Returns the updated video record, or None if not found.
    """
    return update_raw_video(raw_video_id, {
        "game_type": game_type,
        "game_title": title,
    })
