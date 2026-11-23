"""Process raw videos through the trimmer and record output segments."""

import argparse
import json
import os
import shutil
import threading
import time
from datetime import datetime, timezone

from loguru import logger

from .. import trimmer
from .config import (
    DATA_DIR,
    load_config,
    load_segments,
    save_segments,
    load_raw_videos,
    save_raw_videos,
    load_game_types,
    save_game_types,
    load_global_tags,
)


_LOG_DIR = os.path.join(DATA_DIR, "logs")
_TASKS: dict[str, dict] = {}


def _write_log(video_id: str, msg: str):
    os.makedirs(_LOG_DIR, exist_ok=True)
    path = os.path.join(_LOG_DIR, f"{video_id}.log")
    ts = datetime.now().strftime("%H:%M:%S")
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"[{ts}] {msg}\n")


def read_log(video_id: str) -> str:
    path = os.path.join(_LOG_DIR, f"{video_id}.log")
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            return f.read()
    return ""


def get_task_status(video_id: str) -> str:
    return _TASKS.get(video_id, {}).get("status", "unknown")


def process_raw_video_async(raw_video: dict):
    """Run processing in a background thread. Updates _TASKS dict for polling."""
    def _run():
        try:
            _TASKS[raw_video["id"]] = {"status": "running"}
            process_raw_video(raw_video)
            _TASKS[raw_video["id"]] = {"status": "done"}
        except Exception as e:
            _write_log(raw_video["id"], f"[ERROR] {e}")
            _TASKS[raw_video["id"]] = {"status": "failed", "error": str(e)}
            update_raw_video(raw_video["id"], {
                "status": "failed",
                "processed_at": datetime.now(timezone.utc).isoformat(),
            })

    t = threading.Thread(target=_run, daemon=True)
    t.start()


def process_raw_video(raw_video: dict) -> list[dict]:
    """Run the trimmer on a raw video and record all output segments.

    Returns the list of newly created segment records.
    """
    cfg = load_config()
    video_name = os.path.splitext(raw_video["file_name"])[0]
    video_src = raw_video["file_path"]

    # ── local working dir ────────────────────────────────────────────
    local_root = os.path.join(cfg.local_work_dir, video_name)
    local_video = os.path.join(local_root, "source", raw_video["file_name"])
    local_output = os.path.join(local_root, "output")

    # ── final network output dir ─────────────────────────────────────
    final_output_dir = os.path.join(cfg.output_dir, video_name)
    final_segment_dir = os.path.join(final_output_dir, "segments")

    def _log(msg: str):
        _write_log(raw_video["id"], msg)

    _log(f"开始处理: {raw_video['file_name']}")

    # 1. Copy raw video from network share to local SSD
    os.makedirs(os.path.dirname(local_video), exist_ok=True)
    _log(f"复制到本地缓存: {local_video}")
    shutil.copy2(video_src, local_video)
    _log(f"复制完成")

    # 2. Build trimmer args with local paths
    # Use segment_duration from raw_video record if set, otherwise fallback to config default
    segment_duration = raw_video.get("segment_duration") or cfg.trim_defaults.segment_duration
    parser = argparse.ArgumentParser()
    trimmer._build_parser(parser)
    args = parser.parse_args([
        local_video,
        "--output-dir", local_output,
        "--segment-duration", str(segment_duration),
        "--freeze-duration", str(cfg.trim_defaults.freeze_duration),
        "--black-duration", str(cfg.trim_defaults.black_duration),
        "--white-duration", str(cfg.trim_defaults.white_duration),
        "--low-motion-duration", str(cfg.trim_defaults.low_motion_duration),
        "--low-motion-noise", str(cfg.trim_defaults.low_motion_noise),
        "--ffmpeg-path", cfg.trim_defaults.ffmpeg_path,
    ])

    raw_video["status"] = "processing"
    update_raw_video(raw_video["id"], {"status": "processing"})

    # 3. Run trimmer
    log_path = os.path.join(_LOG_DIR, f"{raw_video['id']}.log")
    sink_id = logger.add(log_path, format="{message}", level="INFO", encoding="utf-8", enqueue=True)
    try:
        trimmer._execute(args)
    except SystemExit:
        pass
    finally:
        logger.remove(sink_id)

    # 4. Copy results back to network share
    local_report = os.path.join(local_output, "report.json")
    new_segments: list[dict] = []
    if os.path.isfile(local_report):
        with open(local_report, encoding="utf-8") as f:
            report = json.load(f)

        os.makedirs(final_segment_dir, exist_ok=True)

        # copy report.json
        shutil.copy2(local_report, os.path.join(final_output_dir, "report.json"))

        existing_segments = load_segments()
        now = datetime.now(timezone.utc).isoformat()

        for seg_info in report.get("output_segments", []):
            local_seg_path = seg_info.get("path", "")
            seg_filename = os.path.basename(local_seg_path)
            final_path = os.path.join(final_segment_dir, seg_filename)

            # copy segment to network share
            if os.path.isfile(local_seg_path):
                shutil.copy2(local_seg_path, final_path)
                _log(f"  复制片段到网络: {seg_filename}")
            else:
                _log(f"  segment not found: {local_seg_path}")
                continue

            seg: dict = {
                "id": f"seg_{int(time.time())}_{len(existing_segments) + len(new_segments)}",
                "raw_video_id": raw_video["id"],
                "raw_video_name": raw_video["file_name"],
                "file_name": seg_filename,
                "file_path": os.path.abspath(final_path),
                "duration": seg_info.get("duration", 0),
                "file_size": os.path.getsize(final_path),
                "game_type": "",
                "number": 0,
                "title": "",
                "full_name": "",
                "tags": [],
                "type_id": 1008,
                "topic_id": None,
                "mission_id": None,
                "status": "draft",
                "created_at": now,
                "upload_result": None,
            }
            new_segments.append(seg)

        # Save all segments first so assign_segment_info can find them
        existing_segments.extend(new_segments)
        save_segments(existing_segments)

        # Inherit game binding from raw video if available
        raw_game_type = raw_video.get("game_type", "")
        if raw_game_type:
            raw_game_title = raw_video.get("game_title", "")
            title = raw_game_title if raw_game_title else video_name
            for seg in new_segments:
                try:
                    assign_segment_info(
                        segment_id=seg["id"],
                        game_type=raw_game_type,
                        title=title,
                        title_source="manual_confirmed" if raw_game_title else "clip",
                    )
                    _log(f"  → 自动绑定游戏 [{raw_game_type}]，标题: {title}")
                except ValueError as e:
                    _log(f"  → 游戏绑定失败: {e}")

        _log(f"  → 生成 {len(new_segments)} 个片段")

    # 5. Clean up local work dir
    try:
        shutil.rmtree(local_root)
        _log(f"  清理本地缓存")
    except Exception as e:
        _log(f"  清理本地缓存失败: {e}")

    raw_video["status"] = "done"
    raw_video["processed_at"] = datetime.now(timezone.utc).isoformat()
    update_raw_video(raw_video["id"], {"status": "done", "processed_at": raw_video["processed_at"]})

    _log(f"处理完成: {raw_video['file_name']} → {len(new_segments)} 个片段")
    return new_segments


def update_raw_video(video_id: str, updates: dict) -> dict | None:
    videos = load_raw_videos()
    for v in videos:
        if v["id"] == video_id:
            v.update(updates)
            save_raw_videos(videos)
            return v
    return None


def get_segments(status: str | None = None, raw_video_id: str | None = None) -> list[dict]:
    segs = load_segments()
    if status:
        segs = [s for s in segs if s["status"] == status]
    if raw_video_id:
        segs = [s for s in segs if s["raw_video_id"] == raw_video_id]
    return segs


def update_segment(segment_id: str, updates: dict) -> dict | None:
    segs = load_segments()
    for s in segs:
        if s["id"] == segment_id:
            s.update(updates)
            save_segments(segs)
            return s
    return None


def assign_segment_info(
    segment_id: str,
    game_type: str,
    title: str,
    tags: list[str] | None = None,
    number: int | None = None,
    title_source: str = "clip",
) -> dict | None:
    """Assign game type, title, tags, and auto-number to a segment.

    If number is None, auto-increment from game_types.json.
    Returns the updated segment.
    """
    game_types = load_game_types()
    if game_type not in game_types:
        raise ValueError(f"Unknown game type: {game_type}")

    segs = load_segments()
    segment = None
    for s in segs:
        if s["id"] == segment_id:
            segment = s
            break
    if not segment:
        return None

    # determine number
    if number is not None:
        final_number = number
    else:
        last_number = game_types[game_type].get("last_number", 0)
        # also check if any existing segment of this game type has a higher number
        existing_max = last_number
        for s in segs:
            if s.get("game_type") == game_type and s.get("id") != segment_id:
                sn = s.get("number", 0)
                if isinstance(sn, int) and sn > existing_max:
                    existing_max = sn
        final_number = last_number if last_number > existing_max else existing_max
        final_number += 1

    # update game type counter
    game_types[game_type]["last_number"] = final_number
    save_game_types(game_types)

    # assign tags
    final_tags = tags if tags is not None else list(game_types[game_type].get("default_tags", []))

    # merge global default tags, deduplicate
    global_tags = load_global_tags()
    for gt in global_tags:
        if gt not in final_tags:
            final_tags.append(gt)

    full_name = f"{game_type}{final_number:02d}:{title}"

    segment["game_type"] = game_type
    segment["number"] = final_number
    segment["title"] = title
    # Auto binding inherits a clip/raw title; only the edit page marks a title
    # as explicitly confirmed by the creator.
    segment["title_source"] = title_source
    segment["tags"] = final_tags
    segment["full_name"] = full_name
    segment["status"] = "ready"

    save_segments(segs)
    return segment


def get_next_number(game_type: str) -> int:
    """Get the next auto-increment number for a game type (without saving)."""
    game_types = load_game_types()
    if game_type not in game_types:
        return 1
    last = game_types[game_type].get("last_number", 0)
    segs = load_segments()
    for s in segs:
        if s.get("game_type") == game_type:
            sn = s.get("number", 0)
            if isinstance(sn, int) and sn > last:
                last = sn
    return last + 1
