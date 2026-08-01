"""Game recording smart trimmer.

Detects frozen frames (>5s), black screens (>3s), white screens (>3s),
low-motion / repetitive content (>5s), removes them, then splits the
clean video into segments (default 3 min).
"""

import argparse
import concurrent.futures
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import List

from loguru import logger


def _compute_concurrency(video_path: str, ffprobe_bin: str, total_segments: int) -> int:
    """Dynamically compute parallel concurrency based on available memory and video resolution."""
    try:
        import psutil
        available_mem = psutil.virtual_memory().available
        available_mb = available_mem / (1024 * 1024)
    except ImportError:
        logger.warning("psutil not available, using default concurrency=4")
        return min(4, total_segments)

    # Probe video resolution
    width, height = 1920, 1080  # default fallback
    try:
        cmd = [
            ffprobe_bin, "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "csv=p=0",
            video_path,
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stdout, _ = proc.communicate()
        if proc.returncode == 0:
            parts = stdout.decode("utf-8", errors="ignore").strip().split(",")
            if len(parts) == 2:
                width = int(parts[0])
                height = int(parts[1])
    except Exception:
        pass

    # Estimate per-segment memory: width * height * 4 bytes (RGBA) * 1.5 conservative factor
    per_segment_bytes = width * height * 4 * 1.5
    per_segment_mb = per_segment_bytes / (1024 * 1024)

    # Reserve 1GB for system + Python overhead
    usable_mb = max(0, available_mb - 1024)
    concurrency = max(1, int(usable_mb / per_segment_mb))
    concurrency = min(concurrency, total_segments, 12)

    logger.info(
        f"Concurrent trim: {concurrency} workers "
        f"(available_memory={available_mb:.0f}MB, "
        f"per_segment_estimate={per_segment_mb:.0f}MB, "
        f"video_resolution={width}x{height})"
    )
    return concurrency


@dataclass
class BadSegment:
    start: float
    end: float
    reason: str


@dataclass
class GoodSegment:
    start: float
    end: float


def _run_ffmpeg(ffmpeg_bin: str, cmd: list[str], action: str, timeout: int = 900) -> str:
    logger.debug(f"{action}: {' '.join(cmd)}")
    process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        stdout, stderr = process.communicate()
        logger.warning(f"{action} timed out after {timeout}s")
    stderr_text = stderr.decode("utf-8", errors="ignore")
    if process.returncode != 0:
        out_text = stdout.decode("utf-8", errors="ignore").strip()
        raise RuntimeError(f"{action} failed: {stderr_text[:500] or out_text[:500]}")
    return stderr_text


def _probe_duration(ffprobe_bin: str, video_path: str) -> float:
    cmd = [
        ffprobe_bin,
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        video_path,
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout, stderr = proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {stderr.decode('utf-8', errors='ignore')}")
    return float(stdout.decode("utf-8", errors="ignore").strip())


def _ffprobe_bin(ffmpeg_path: str) -> str:
    if ffmpeg_path and ffmpeg_path != "ffmpeg":
        candidate = os.path.join(os.path.dirname(ffmpeg_path), "ffprobe.exe")
        if os.path.exists(candidate):
            return candidate
    return "ffprobe"


def detect_frozen_frames(
    ffmpeg_bin: str,
    video_path: str,
    freeze_duration: float = 5.0,
    noise_threshold: float = 0.001,
    timeout: int = 900,
) -> List[BadSegment]:
    logger.info(f"Detecting frozen frames (threshold: {freeze_duration}s, noise: {noise_threshold})...")
    cmd = [
        ffmpeg_bin,
        "-i", video_path,
        "-vf", f"freezedetect=d=0.1:noise={noise_threshold}",
        "-f", "null",
        "-",
    ]
    stderr = _run_ffmpeg(ffmpeg_bin, cmd, "Frozen frame detection", timeout=timeout)

    segments: List[BadSegment] = []
    freeze_start: float | None = None
    for line in stderr.splitlines():
        line = line.strip()
        m_start = re.search(r"freeze_start:\s*([\d.]+)", line)
        if m_start:
            freeze_start = float(m_start.group(1))
            continue
        m_end = re.search(r"freeze_end:\s*([\d.]+)", line)
        if m_end and freeze_start is not None:
            end = float(m_end.group(1))
            total_freeze = end - freeze_start
            if total_freeze > freeze_duration:
                cut_start = freeze_start + freeze_duration
                segments.append(BadSegment(start=cut_start, end=end, reason="freeze"))
                logger.debug(f"  Freeze: {freeze_start:.2f}s -> {end:.2f}s (total {total_freeze:.2f}s), cut {cut_start:.2f}s -> {end:.2f}s")
            freeze_start = None
    return segments


def detect_black_screens(
    ffmpeg_bin: str,
    video_path: str,
    black_duration: float = 3.0,
    picture_black_ratio: float = 0.85,
    pixel_black_th: float = 0.1,
    timeout: int = 900,
) -> List[BadSegment]:
    logger.info(f"Detecting black screens (threshold: {black_duration}s)...")
    cmd = [
        ffmpeg_bin,
        "-i", video_path,
        "-vf", (
            f"blackdetect=d={black_duration}:"
            f"picture_black_ratio_th={picture_black_ratio}:"
            f"pixel_black_th={pixel_black_th}"
        ),
        "-f", "null",
        "-",
    ]
    stderr = _run_ffmpeg(ffmpeg_bin, cmd, "Black screen detection", timeout=timeout)

    segments: List[BadSegment] = []
    for line in stderr.splitlines():
        line = line.strip()
        m = re.search(
            r"black_start:\s*([\d.]+)\s+black_end:\s*([\d.]+)\s+black_duration:\s*([\d.]+)",
            line,
        )
        if m:
            start = float(m.group(1))
            end = float(m.group(2))
            duration = float(m.group(3))
            if duration >= black_duration:
                segments.append(BadSegment(start=start, end=end, reason="black"))
                logger.debug(f"  Black: {start:.2f}s -> {end:.2f}s (duration {duration:.2f}s)")
    return segments


def detect_white_screens(
    ffmpeg_bin: str,
    video_path: str,
    white_duration: float = 3.0,
    timeout: int = 900,
) -> List[BadSegment]:
    logger.info(f"Detecting white screens (threshold: {white_duration}s)...")
    cmd = [
        ffmpeg_bin,
        "-i", video_path,
        "-vf", f"negate,blackdetect=d={white_duration}:picture_black_ratio_th=0.98:pixel_black_th=0.1",
        "-f", "null",
        "-",
    ]
    stderr = _run_ffmpeg(ffmpeg_bin, cmd, "White screen detection", timeout=timeout)

    segments: List[BadSegment] = []
    for line in stderr.splitlines():
        line = line.strip()
        m = re.search(
            r"black_start:\s*([\d.]+)\s+black_end:\s*([\d.]+)\s+black_duration:\s*([\d.]+)",
            line,
        )
        if m:
            start = float(m.group(1))
            end = float(m.group(2))
            duration = float(m.group(3))
            if duration >= white_duration:
                segments.append(BadSegment(start=start, end=end, reason="white"))
                logger.debug(f"  White: {start:.2f}s -> {end:.2f}s (duration {duration:.2f}s)")
    return segments


def detect_low_motion(
    ffmpeg_bin: str,
    video_path: str,
    low_motion_duration: float = 5.0,
    low_motion_noise: float = 0.01,
    timeout: int = 900,
) -> List[BadSegment]:
    logger.info(f"Detecting low-motion content (duration: {low_motion_duration}s, noise: {low_motion_noise})...")
    cmd = [
        ffmpeg_bin,
        "-i", video_path,
        "-vf", f"freezedetect=d=0.1:noise={low_motion_noise}",
        "-f", "null",
        "-",
    ]
    stderr = _run_ffmpeg(ffmpeg_bin, cmd, "Low-motion detection", timeout=timeout)

    segments: List[BadSegment] = []
    freeze_start: float | None = None
    for line in stderr.splitlines():
        line = line.strip()
        m_start = re.search(r"freeze_start:\s*([\d.]+)", line)
        if m_start:
            freeze_start = float(m_start.group(1))
            continue
        m_end = re.search(r"freeze_end:\s*([\d.]+)", line)
        if m_end and freeze_start is not None:
            end = float(m_end.group(1))
            total_freeze = end - freeze_start
            if total_freeze > low_motion_duration:
                cut_start = freeze_start + low_motion_duration
                segments.append(BadSegment(start=cut_start, end=end, reason="low_motion"))
                logger.debug(f"  Low motion: {freeze_start:.2f}s -> {end:.2f}s (duration {total_freeze:.2f}s)")
            freeze_start = None
    return segments


def merge_bad_segments(segments: List[BadSegment], total_duration: float) -> List[BadSegment]:
    if not segments:
        return []
    sorted_segs = sorted(segments, key=lambda s: s.start)
    merged: List[BadSegment] = []
    current = sorted_segs[0]
    for seg in sorted_segs[1:]:
        if seg.start <= current.end + 0.5:
            current.end = max(current.end, seg.end)
            current.reason = f"{current.reason}+{seg.reason}"
        else:
            merged.append(current)
            current = seg
    merged.append(current)
    for seg in merged:
        seg.start = max(0.0, seg.start)
        seg.end = min(total_duration, seg.end)
        if seg.end - seg.start < 0.5:
            seg.end = seg.start + 0.5
    return merged


def compute_good_segments(
    bad_segments: List[BadSegment],
    total_duration: float,
) -> List[GoodSegment]:
    if not bad_segments:
        return [GoodSegment(start=0.0, end=total_duration)]
    good: List[GoodSegment] = []
    cursor = 0.0
    for bad in bad_segments:
        if bad.start > cursor + 0.3:
            good.append(GoodSegment(start=cursor, end=bad.start))
        cursor = max(cursor, bad.end)
    if total_duration - cursor > 0.3:
        good.append(GoodSegment(start=cursor, end=total_duration))
    return good


def trim_video_segment(
    ffmpeg_bin: str,
    input_path: str,
    output_path: str,
    start: float,
    end: float,
    timeout: int = 900,
) -> bool:
    duration = end - start
    if duration <= 0:
        return False
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    # Output seeking + re-encode to ensure frame-accurate cuts
    cmd = [
        ffmpeg_bin,
        "-y",
        "-i", input_path,
        "-ss", f"{start:.3f}",
        "-t", f"{duration:.3f}",
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-crf", "23",
        "-bf", "0",
        "-c:a", "aac",
        "-b:a", "192k",
        "-avoid_negative_ts", "make_zero",
        output_path,
    ]
    try:
        _run_ffmpeg(ffmpeg_bin, cmd, f"Trim segment {start:.1f}s-{end:.1f}s", timeout=timeout)
        return os.path.exists(output_path) and os.path.getsize(output_path) > 0
    except RuntimeError as e:
        logger.warning(f"  Re-encode failed, trying stream copy: {e}")
        cmd2 = [
            ffmpeg_bin,
            "-y",
            "-i", input_path,
            "-ss", f"{start:.3f}",
            "-t", f"{duration:.3f}",
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "192k",
            "-avoid_negative_ts", "make_zero",
            output_path,
        ]
        try:
            _run_ffmpeg(ffmpeg_bin, cmd2, f"Trim segment(copy) {start:.1f}s-{end:.1f}s", timeout=timeout)
            return os.path.exists(output_path) and os.path.getsize(output_path) > 0
        except RuntimeError:
            return False


def format_time(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _build_parser(parser: argparse.ArgumentParser | None = None) -> argparse.ArgumentParser:
    if parser is None:
        parser = argparse.ArgumentParser(
            description="Game recording smart trimmer - detect and remove frozen frames, black/white screens, low-motion content, then split into segments.",
        )
    parser.add_argument("video_path", help="Path to the input video file")
    parser.add_argument("--segment-duration", type=float, default=180.0,
                        help="Duration of each output segment in seconds (default: 180 = 3 min)")
    parser.add_argument("--freeze-duration", type=float, default=5.0,
                        help="Max allowed frozen frame duration in seconds (default: 5)")
    parser.add_argument("--black-duration", type=float, default=3.0,
                        help="Max allowed black screen duration in seconds (default: 3)")
    parser.add_argument("--white-duration", type=float, default=3.0,
                        help="Max allowed white screen duration in seconds (default: 3)")
    parser.add_argument("--low-motion-duration", type=float, default=5.0,
                        help="Min duration for low-motion / repetitive content to be cut (default: 5)")
    parser.add_argument("--low-motion-noise", type=float, default=0.01,
                        help="freezedetect noise tolerance for low-motion detection (default: 0.01, higher=more sensitive)")
    parser.add_argument("--output-dir", default="./output",
                        help="Output directory (default: ./output)")
    parser.add_argument("--ffmpeg-path", default="ffmpeg",
                        help="Path to ffmpeg executable (default: ffmpeg, searched in PATH)")
    parser.add_argument("--no-clean", action="store_true",
                        help="Skip all detection, only split by duration")
    return parser


def _execute(args: argparse.Namespace):
    if not os.path.exists(args.video_path):
        logger.error(f"Video file not found: {args.video_path}")
        sys.exit(1)

    ffmpeg_bin = args.ffmpeg_path
    ffprobe_bin = _ffprobe_bin(ffmpeg_bin)

    output_dir = os.path.abspath(args.output_dir)
    segments_dir = os.path.join(output_dir, "segments")
    os.makedirs(segments_dir, exist_ok=True)

    video_name = os.path.splitext(os.path.basename(args.video_path))[0]

    logger.info(f"Processing: {args.video_path}")
    logger.info(f"Output dir: {output_dir}")
    logger.info(f"Segment duration: {args.segment_duration}s")
    logger.info(f"Freeze threshold: {args.freeze_duration}s")
    logger.info(f"Black threshold: {args.black_duration}s")
    logger.info(f"White threshold: {args.white_duration}s")
    logger.info(f"Low-motion threshold: {args.low_motion_duration}s (noise: {args.low_motion_noise})")

    total_duration = _probe_duration(ffprobe_bin, args.video_path)
    logger.info(f"Total duration: {format_time(total_duration)} ({total_duration:.2f}s)")

    all_bad: List[BadSegment] = []

    # Compute ffmpeg detection timeout: video duration + 120s buffer (minimum 900s)
    detect_timeout = max(900, int(total_duration) + 120)

    if not args.no_clean:
        all_bad.extend(detect_frozen_frames(ffmpeg_bin, args.video_path, args.freeze_duration, timeout=detect_timeout))
        all_bad.extend(detect_black_screens(ffmpeg_bin, args.video_path, args.black_duration, timeout=detect_timeout))
        all_bad.extend(detect_white_screens(ffmpeg_bin, args.video_path, args.white_duration, timeout=detect_timeout))
        all_bad.extend(detect_low_motion(ffmpeg_bin, args.video_path, args.low_motion_duration, args.low_motion_noise, timeout=detect_timeout))

        if all_bad:
            logger.info(f"Merging {len(all_bad)} bad segments...")
            all_bad = merge_bad_segments(all_bad, total_duration)
            logger.info(f"Merged into {len(all_bad)} bad segments")
            for seg in all_bad:
                logger.info(f"  Bad: {format_time(seg.start)} -> {format_time(seg.end)} ({seg.end - seg.start:.1f}s, reason: {seg.reason})")
        else:
            logger.info("No bad segments detected")
    else:
        logger.info("Skipping detection (--no-clean)")

    good_segments = compute_good_segments(all_bad, total_duration)
    logger.info(f"Good segments: {len(good_segments)}")
    if not good_segments:
        logger.warning("No good segments to output!")
        return

    concat_file = os.path.join(output_dir, "concat.txt")
    temp_concat = os.path.join(output_dir, f"{video_name}_clean.mp4")
    temp_segments_dir = os.path.join(output_dir, "_temp_segments")
    report = {}
    try:
        # ── Step 1: Trim each good segment to temp files (parallel) ──
        os.makedirs(temp_segments_dir, exist_ok=True)
        concurrency = _compute_concurrency(args.video_path, ffprobe_bin, len(good_segments))

        def _trim_one_segment(i: int, seg: GoodSegment) -> str:
            temp_out = os.path.join(temp_segments_dir, f"seg_{i:04d}.mp4")
            dur = seg.end - seg.start
            # Use a generous timeout for re-encode: duration + 120s buffer, minimum 900s
            trim_timeout = max(900, int(dur) + 120)
            cmd = [
                ffmpeg_bin, "-y",
                "-ss", f"{seg.start:.3f}",
                "-i", args.video_path,
                "-t", f"{dur:.3f}",
                "-c:v", "libx264",
                "-preset", "ultrafast",
                "-crf", "23",
                "-bf", "0",
                "-c:a", "aac",
                "-b:a", "192k",
                "-avoid_negative_ts", "make_zero",
                temp_out,
            ]
            _run_ffmpeg(ffmpeg_bin, cmd, f"Trim segment {i+1}/{len(good_segments)}", timeout=trim_timeout)
            import gc; gc.collect()
            return temp_out

        temp_paths = [None] * len(good_segments)
        with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_map = {
                executor.submit(_trim_one_segment, i, seg): i
                for i, seg in enumerate(good_segments)
            }
            for future in concurrent.futures.as_completed(future_map):
                idx = future_map[future]
                try:
                    temp_paths[idx] = future.result()
                except Exception as e:
                    for f in future_map:
                        f.cancel()
                    raise RuntimeError(f"Trim segment {idx+1}/{len(good_segments)} failed: {e}")

        for i, tp in enumerate(temp_paths):
            if tp is None or not os.path.exists(tp):
                raise RuntimeError(f"Trim segment {i+1} output missing: {tp}")
        # ── Step 2: Concat temp files ──
        with open(concat_file, "w", encoding="utf-8") as f:
            for tp in temp_paths:
                f.write(f"file '{tp}'\n")

        cmd = [
            ffmpeg_bin, "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", concat_file,
            "-c", "copy",
            temp_concat,
        ]
        logger.info(f"Concatenating {len(good_segments)} good segments into clean video...")
        _run_ffmpeg(ffmpeg_bin, cmd, "Concat good segments", timeout=detect_timeout)

        clean_duration = _probe_duration(ffprobe_bin, temp_concat)
        seg_dur = args.segment_duration

        splits = [0.0]
        n = max(1, math.ceil(clean_duration / seg_dur))
        for _ in range(n - 1):
            base = splits[-1]
            dur = seg_dur + random.uniform(5, 10)
            splits.append(min(base + dur, clean_duration))

        if len(splits) >= 2 and clean_duration - splits[-1] < seg_dur:
            splits[-1] = clean_duration
        elif splits[-1] < clean_duration:
            splits.append(clean_duration)

        n_chunks = len(splits) - 1
        logger.info(f"Clean video: {format_time(clean_duration)} ({clean_duration:.2f}s), splitting into {n_chunks} segments")

        report = {
            "input": args.video_path,
            "total_duration": total_duration,
            "clean_duration": clean_duration,
            "segment_duration": seg_dur,
            "bad_segments": [
                {"start": s.start, "end": s.end, "reason": s.reason}
                for s in all_bad
            ],
            "output_segments": [],
        }

        for i in range(n_chunks):
            start = splits[i]
            end = splits[i + 1]
            output_filename = f"{video_name}_segment_{i + 1:03d}.mp4"
            output_path = os.path.join(segments_dir, output_filename)
            logger.info(f"[{i + 1}/{n_chunks}] Trimming {format_time(start)} -> {format_time(end)} ({end - start:.1f}s)")
            if trim_video_segment(ffmpeg_bin, temp_concat, output_path, start, end, timeout=detect_timeout):
                file_size = os.path.getsize(output_path)
                logger.success(f"  -> {output_path} ({file_size / 1024 / 1024:.1f} MB)")
                report["output_segments"].append({
                    "file": output_filename, "path": output_path,
                    "start": start, "end": end,
                    "duration": end - start, "size_bytes": file_size,
                })
            else:
                logger.error(f"  Failed to trim segment {i + 1}")

        report_path = os.path.join(output_dir, "report.json")
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, indent=2, ensure_ascii=False)
        logger.success(f"Report saved: {report_path}")

        timeline_path = os.path.join(output_dir, "timeline.txt")
        with open(timeline_path, "w", encoding="utf-8") as f:
            f.write(f"Input: {args.video_path}\n")
            f.write(f"Total duration: {format_time(total_duration)}\n\n")
            if all_bad:
                f.write("Removed segments:\n")
                for seg in all_bad:
                    f.write(f"  {format_time(seg.start)} - {format_time(seg.end)} [{seg.reason}]\n")
                f.write("\n")
            f.write(f"Clean video duration: {format_time(clean_duration)}\n\n")
            f.write("Output segments:\n")
            for seg in report["output_segments"]:
                f.write(f"  {seg['file']}: {format_time(seg['start'])} - {format_time(seg['end'])} ({seg['duration']:.1f}s)\n")
        logger.success(f"Timeline saved: {timeline_path}")

    finally:
        for _tmp in [concat_file, temp_concat]:
            if os.path.exists(_tmp):
                for _ in range(5):
                    try:
                        os.remove(_tmp)
                        break
                    except PermissionError:
                        time.sleep(0.2)
                    except Exception:
                        break
        # 清理 temp segments
        if os.path.isdir(temp_segments_dir):
            for _ in range(5):
                try:
                    shutil.rmtree(temp_segments_dir)
                    break
                except PermissionError:
                    time.sleep(0.2)

    logger.success(f"Done! {len(report['output_segments'])} segments saved to {segments_dir}")


def run(argv: list[str] | None = None):
    """Entry point for the trim subcommand."""
    args = _build_parser().parse_args(argv)
    _execute(args)


if __name__ == "__main__":
    run()
