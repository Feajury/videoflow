"""Flask web UI for video management system."""

import asyncio
import atexit
import base64
from collections import defaultdict
import difflib
import faulthandler
import fcntl
import importlib
import hashlib
import io
import json
import logging
import logging.handlers
import os
import random
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unicodedata
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import requests
from flask import Flask, Response, jsonify, render_template_string, request
from loguru import logger
from .biliac_contract import validate_analysis_outputs
from .earnings import attribute_earnings, record_id

from . import scanner, processor
from .config import (
    DATA_DIR,
    load_game_types, save_game_types,
    load_config, save_config,
    load_raw_videos, save_raw_videos, load_segments, save_segments,
    load_global_tags, save_global_tags,
)
from bilibili_api import Credential as BiliCredential
from ..publish.bilibili import (
    Credential as LocalCredential, upload_video_sync, get_zone_tree,
    get_available_topics_v2_sync, search_topics_sync, type2_to_tid,
    generate_screenshots, suggest_missing_collections_sync, scan_collection_bindings_sync,
    reconcile_collection_binding_relations,
)
from ..downloader import BiliDownloader, DownloadError, find_ffmpeg, parse_video_info, _remove_bilibili_watermark
from . import side_data as _side_data_module

POSTINGS_DATA = _side_data_module.POSTINGS_DATA
LIVE_DATA = _side_data_module.LIVE_DATA
_SIDE_DATA_PATH = _side_data_module.resolve_side_data_path()
_SIDE_DATA_MTIME_NS = os.stat(_SIDE_DATA_PATH).st_mtime_ns if _SIDE_DATA_PATH and os.path.isfile(_SIDE_DATA_PATH) else 0
_SIDE_DATA_LOCK = threading.RLock()
_DEFAULT_ADB_DEVICE = os.environ.get("VIDEOFLOW_ADB_DEVICE", "")
_DEFAULT_ADB_FALLBACK_DEVICE = os.environ.get("VIDEOFLOW_ADB_FALLBACK_DEVICE", "")


def _refresh_postings_data():
    """按运行时 side_data.py 修改时间热加载投稿活动，避免重启管理后台。"""
    global POSTINGS_DATA, LIVE_DATA, _SIDE_DATA_PATH, _SIDE_DATA_MTIME_NS
    resolved = _side_data_module.resolve_side_data_path()
    if not resolved:
        return
    try:
        mtime_ns = os.stat(resolved).st_mtime_ns
    except OSError as exc:
        logger.warning(f"[投稿活动] 读取活动数据文件时间失败: {resolved}: {exc}")
        return
    if resolved == _SIDE_DATA_PATH and mtime_ns == _SIDE_DATA_MTIME_NS:
        return
    with _SIDE_DATA_LOCK:
        try:
            # 二次检查，避免并发请求重复 reload。
            mtime_ns = os.stat(resolved).st_mtime_ns
            if resolved == _SIDE_DATA_PATH and mtime_ns == _SIDE_DATA_MTIME_NS:
                return
            postings, live = _side_data_module.load_side_data(resolved)
            POSTINGS_DATA = postings
            LIVE_DATA = live
            _SIDE_DATA_PATH = resolved
            _SIDE_DATA_MTIME_NS = mtime_ns
            logger.info(f"[投稿活动] 检测到 side_data.py 更新，已热加载 {len(POSTINGS_DATA)} 个活动")
        except Exception as exc:
            logger.exception(f"[投稿活动] 热加载活动数据失败: {exc}")
from .posting_agent import (
    DAILY_PLAYBACK_CAPACITY, _number, _segment_bvid, _tier_required_posts,
    _tier_required_views, build_llm_schedule_context,
    deterministic_review, expand_llm_schedule, plan_posting, resolve_upload_title,
    validate_llm_schedule, is_manual_scheduled, LLM_SCHEDULE_PROMPT,
)

# golive Cookie 路径
_GOLIVE_COOKIE_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "golive", "cookies.json")
_GOLIVE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "golive"))
_BILIAC_ACTIVITY_LIST_PATH = os.path.join(_GOLIVE_DIR, "bilibili_activity_agent", "activity_list.json")
_BILIAC_SYNC_JSON_PATH = os.path.join(_GOLIVE_DIR, "bilibili_activity_agent", "ai_analysis_reports", "side_data_sync.json")
_BILIAC_LOG_PATH = os.path.join(_GOLIVE_DIR, "bilibili_activity_agent", "logs", "bilibili_activity_agent.log")
_BILIAC_RUN_RECORD_PATH = os.path.join(_GOLIVE_DIR, "bilibili_activity_agent", ".videoflow-workbench-run.json")
_SCREENSHOTS_DIR = os.path.join(DATA_DIR, "screenshots")
_BILIBILI_COLLECTIONS_SCAN_PATH = os.path.join(DATA_DIR, "bilibili_collections_scan.json")
_BILIBILI_COLLECTIONS_PLAN_PATH = os.path.join(DATA_DIR, "bilibili_collections_plan.json")
_BILIBILI_COLLECTION_BINDINGS_SCAN_PATH = os.path.join(DATA_DIR, "bilibili_collection_bindings_scan.json")
_BILIBILI_COLLECTION_BINDINGS_PLAN_PATH = os.path.join(DATA_DIR, "bilibili_collection_bindings_plan.json")
_BILIBILI_COLLECTION_COVERS_DIR = os.path.join(DATA_DIR, "bilibili_collection_covers")
_BILIBILI_COLLECTION_CREATE_BACKOFF_BASE_SECONDS = 5


def _load_golive_cookies():
    """从 golive 项目读取 B站 Cookie"""
    path = os.path.abspath(_GOLIVE_COOKIE_PATH)
    if not os.path.isfile(path):
        return {}
    try:
        import json
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def _resolve_topic_mission_id(topic_id: int | str | None, topic_name: str = "") -> int | None:
    """Resolve the current B站 activity mission for a topic before upload."""
    try:
        topic_id = int(topic_id or 0)
    except (TypeError, ValueError):
        topic_id = 0
    if not topic_id or not str(topic_name or "").strip():
        return None
    cookies = _load_golive_cookies()
    if not cookies.get("SESSDATA") or not cookies.get("bili_jct"):
        return None
    try:
        credential = LocalCredential(
            sessdata=cookies["SESSDATA"],
            bili_jct=cookies["bili_jct"],
            buvid3=cookies.get("buvid3", ""),
        )
        topics = search_topics_sync(str(topic_name).strip(), credential=credential)
        match = next(
            (item for item in topics
             if _number(item.get("topic_id")) == topic_id and _number(item.get("mission_id"))),
            None,
        )
        return _number(match.get("mission_id")) if match else None
    except Exception as exc:
        logger.warning(f"[定时调度] 查询 mission_id 失败 topic_id={topic_id} topic={topic_name}: {exc}")
        return None


# ── Download metadata ──────────────────────────────────────────────────

_DOWNLOADED_META_PATH = os.path.join(DATA_DIR, "downloaded_videos.json")


def _load_downloaded_videos() -> list[dict]:
    """Load downloaded video metadata."""
    if not os.path.isfile(_DOWNLOADED_META_PATH):
        return []
    with open(_DOWNLOADED_META_PATH, encoding="utf-8") as f:
        return json.load(f)


def _save_downloaded_videos(videos: list[dict]):
    """Save downloaded video metadata."""
    os.makedirs(os.path.dirname(_DOWNLOADED_META_PATH), exist_ok=True)
    with open(_DOWNLOADED_META_PATH, "w", encoding="utf-8") as f:
        json.dump(videos, f, indent=2, ensure_ascii=False)


def _add_downloaded_video(file_path: str, title: str, source_url: str, quality: str = ""):
    """Add a downloaded video to metadata."""
    videos = _load_downloaded_videos()
    # Check if already exists
    for v in videos:
        if v["file_path"] == file_path:
            return
    videos.append({
        "file_name": os.path.basename(file_path),
        "file_path": file_path,
        "size": os.path.getsize(file_path) if os.path.isfile(file_path) else 0,
        "downloaded_at": datetime.now().isoformat(),
        "source_url": source_url,
        "quality": quality,
        "title": title,
    })
    _save_downloaded_videos(videos)


# ── Download task storage ───────────────────────────────────────────

_download_tasks: dict[str, dict] = {}

# ── Published video archive tasks ───────────────────────────────────

_ARCHIVE_JOBS_PATH = os.path.join(DATA_DIR, "archive_jobs.json")
_ARCHIVE_LOG_PATH = os.path.join(DATA_DIR, "logs", "archive.log")
_ARCHIVE_LOCK = threading.Lock()
_ARCHIVE_STOP = threading.Event()
_ARCHIVE_THREAD = None


def _archive_log(message: str):
    os.makedirs(os.path.dirname(_ARCHIVE_LOG_PATH), exist_ok=True)
    with open(_ARCHIVE_LOG_PATH, "a", encoding="utf-8") as f:
        f.write(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")


def _load_archive_state() -> dict:
    if not os.path.isfile(_ARCHIVE_JOBS_PATH):
        return {"jobs": [], "updated_at": None}
    try:
        with open(_ARCHIVE_JOBS_PATH, encoding="utf-8") as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {"jobs": [], "updated_at": None}
    except (OSError, json.JSONDecodeError):
        return {"jobs": [], "updated_at": None}


def _save_archive_state(state: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    state["updated_at"] = datetime.now().isoformat()
    tmp = _ARCHIVE_JOBS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp, _ARCHIVE_JOBS_PATH)


def _archive_root() -> str:
    return os.path.abspath(os.path.expanduser(load_config().archive_dir))


def _archive_game_dir(game_type: str) -> str:
    # Keep directory names portable between macOS and Windows.
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(game_type or "未分类")).strip(" .")
    return name or "未分类"


def _archive_snapshot() -> dict:
    state = _load_archive_state()
    jobs = state.get("jobs", [])
    counts = {key: 0 for key in ("pending", "copying", "archived", "failed", "paused")}
    for job in jobs:
        status = job.get("status", "pending")
        counts[status] = counts.get(status, 0) + 1
    return {"ok": True, "root": _archive_root(), "counts": counts, "jobs": jobs,
            "updated_at": state.get("updated_at")}


def _archive_scan() -> dict:
    state = _load_archive_state()
    jobs_by_segment = {str(j.get("segment_id")): j for j in state.get("jobs", [])}
    segments = [s for s in load_segments() if s.get("status") == "uploaded"]
    added = 0
    for seg in segments:
        segment_id = str(seg.get("id", ""))
        if not segment_id:
            continue
        existing = jobs_by_segment.get(segment_id)
        if existing and existing.get("status") in {"archived", "copying", "pending", "paused"}:
            continue
        if seg.get("archive_status") == "archived":
            continue
        source = str(seg.get("file_path") or "")
        game = str(seg.get("game_type") or "未分类")
        target = os.path.join(_archive_root(), _archive_game_dir(game), os.path.basename(source))
        job = existing or {"segment_id": segment_id, "attempts": 0}
        job.update({
            "status": "pending", "game_type": game,
            "title": seg.get("full_name") or seg.get("file_name") or segment_id,
            "file_name": os.path.basename(source), "source_path": source,
            "target_path": target, "size": os.path.getsize(source) if os.path.isfile(source) else 0,
            "copied_bytes": 0, "error": "", "updated_at": datetime.now().isoformat(),
        })
        jobs_by_segment[segment_id] = job
        added += 1
    state["jobs"] = list(jobs_by_segment.values())
    _save_archive_state(state)
    return {"added": added, **_archive_snapshot()}


def _archive_worker(job_id: str):
    global _ARCHIVE_THREAD
    active_segment_id = None
    try:
        while not _ARCHIVE_STOP.is_set():
            with _ARCHIVE_LOCK:
                state = _load_archive_state()
                job = next((j for j in state.get("jobs", [])
                            if j.get("job_id") == job_id and j.get("status") == "pending"), None)
                if not job or job.get("status") != "pending":
                    return
                active_segment_id = str(job.get("segment_id") or "")
                job["status"] = "copying"
                job["attempts"] = int(job.get("attempts", 0)) + 1
                job["copied_bytes"] = 0
                job["updated_at"] = datetime.now().isoformat()
                _save_archive_state(state)

            source, target = job.get("source_path", ""), job.get("target_path", "")
            _archive_log(f"开始复制: {job.get('title')} -> {target}")
            if not os.path.isfile(source):
                raise FileNotFoundError(f"源文件不存在: {source}")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.isfile(target) and os.path.getsize(target) == os.path.getsize(source):
                copied = os.path.getsize(source)
            else:
                part = target + ".part"
                copied = 0
                with open(source, "rb") as src, open(part, "wb") as dst:
                    while not _ARCHIVE_STOP.is_set():
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        dst.write(chunk)
                        copied += len(chunk)
                        if copied % (8 * 1024 * 1024) < len(chunk):
                            with _ARCHIVE_LOCK:
                                state = _load_archive_state()
                                current = next((j for j in state.get("jobs", [])
                                                if str(j.get("segment_id")) == active_segment_id), None)
                                if current:
                                    current["copied_bytes"] = copied
                                    current["updated_at"] = datetime.now().isoformat()
                                    _save_archive_state(state)
                    dst.flush()
                    if _ARCHIVE_STOP.is_set():
                        return
                if os.path.getsize(part) != os.path.getsize(source):
                    raise IOError("复制后文件大小校验失败")
                os.replace(part, target)

            with _ARCHIVE_LOCK:
                state = _load_archive_state()
                current = next((j for j in state.get("jobs", [])
                                if str(j.get("segment_id")) == active_segment_id), None)
                if current:
                    current.update({"status": "archived", "copied_bytes": copied, "size": copied,
                                    "error": "", "archived_at": datetime.now().isoformat(),
                                    "updated_at": datetime.now().isoformat()})
                    segs = load_segments()
                    seg = next((s for s in segs if str(s.get("id")) == str(current.get("segment_id"))), None)
                    if seg:
                        seg.update({"archive_status": "archived", "archive_path": target,
                                    "archived_at": current["archived_at"]})
                        save_segments(segs)
                    _save_archive_state(state)
                    _archive_log(f"归档完成: {job.get('title')} -> {target}")
            # Continue with the next pending item in the same job.
            with _ARCHIVE_LOCK:
                state = _load_archive_state()
                pending = [j for j in state.get("jobs", []) if j.get("status") == "pending"]
                if pending:
                    pending[0]["job_id"] = job_id
                    _save_archive_state(state)
                    continue
                return
    except Exception as exc:
        logger.exception("[视频归档] 任务失败 job=%s", job_id)
        _archive_log(f"归档失败: {exc}")
        with _ARCHIVE_LOCK:
            state = _load_archive_state()
            current = next((j for j in state.get("jobs", [])
                            if str(j.get("segment_id")) == str(active_segment_id)), None)
            if current:
                current.update({"status": "failed", "error": str(exc), "updated_at": datetime.now().isoformat()})
                _save_archive_state(state)
    finally:
        _ARCHIVE_THREAD = None


def _make_credential() -> BiliCredential:
    """Create bilibili_api.Credential from golive cookies."""
    cookies = _load_golive_cookies()
    return BiliCredential(
        sessdata=cookies.get("SESSDATA", "") or None,
        bili_jct=cookies.get("bili_jct", "") or None,
        buvid3=cookies.get("buvid3", "") or None,
        buvid4=cookies.get("buvid4", "") or None,
        dedeuserid=cookies.get("DedeUserID", "") or None,
        ac_time_value=cookies.get("ac_time_value", "") or None,
    )


# ── Upload file logger ────────────────────────────────────────────────

_upload_logger = logging.getLogger("videoflow.upload")
_upload_logger.setLevel(logging.DEBUG)
_UPLOAD_LOG_PATH = os.path.join(DATA_DIR, "logs", "upload.log")
try:
    os.makedirs(os.path.dirname(_UPLOAD_LOG_PATH), exist_ok=True)
    _upload_log_handler = logging.handlers.RotatingFileHandler(
        _UPLOAD_LOG_PATH,
        maxBytes=10 * 1024 * 1024,  # 10 MB
        backupCount=5,
        encoding="utf-8",
        delay=True,  # 启动时不立即打开文件，避免非关键日志阻断服务启动
    )
except OSError as e:
    # 日志不可写时不影响管理后台，上传日志降级为丢弃。
    logger.warning(f"上传日志不可写，已降级为不落盘: {_UPLOAD_LOG_PATH}: {e}")
    _upload_log_handler = logging.NullHandler()
_upload_log_handler.setFormatter(
    logging.Formatter("[%(asctime)s] %(levelname)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
)
_upload_logger.addHandler(_upload_log_handler)
_upload_logger.propagate = False  # 不传播到 root logger


def _log_upload(msg: str, level: str = "info"):
    """Write a message to the upload file log."""
    getattr(_upload_logger, level, _upload_logger.info)(msg)


_UPLOAD_FAILURE_NOTICES: dict[tuple[str, str], tuple[str, float]] = {}


def _notify_upload_failure(
    segment_id: str, error: str, source: str, segment: dict | None = None,
    *, deduplicate: bool = False,
) -> None:
    """Notify actual failures; throttle repeated scheduler preflight failures."""
    try:
        error = str(error)
        key = (source, segment_id)
        now = time.monotonic()
        previous = _UPLOAD_FAILURE_NOTICES.get(key)
        if deduplicate and previous and previous[0] == error and now - previous[1] < 1800:
            return
        segment = segment or {}
        # Do not export raw exceptions, paths, credentials or file titles.
        game = str(segment.get("game_type") or "未识别游戏").replace("\n", " ")[:40]
        number = segment.get("number")
        video = f"{game}{number}" if isinstance(number, int) else game
        lowered = error.lower()
        if "tags" in lowered or "标签" in error:
            reason = "标签为空、不合法或超过10个"
        elif "cookie" in lowered or "登录" in error or "sessdata" in lowered:
            reason = "登录凭证缺失或失效"
        elif "文件不存在" in error or "file not found" in lowered:
            reason = "视频文件不存在"
        elif "封面" in error:
            reason = "封面生成失败"
        elif "timeout" in lowered or "timed out" in lowered or "超时" in error:
            reason = "上传或网络请求超时"
        elif "429" in error or "限流" in error or "频繁" in error:
            reason = "接口限流或操作过于频繁"
        elif "空响应" in error or "empty response" in lowered:
            reason = "B站上传接口返回空响应"
        elif any(word in lowered for word in ("connect", "network", "dns", "网络")):
            reason = "网络连接失败"
        else:
            reason = "上传接口或参数处理失败"
        code = re.search(r"\bcode\s*[=:]\s*(-?\d{1,8})\b", error, re.IGNORECASE)
        if code:
            reason += f"（错误码：{code.group(1)}）"
        scheduled = segment.get("scheduled_at") or "未设置"
        message = (
            f"【VideoFlow 投稿失败】\n"
            f"视频：{video}\n方式：{source}\n"
            f"失败时间：{datetime.now().isoformat(timespec='seconds')}\n"
            f"计划时间：{scheduled}\n错误类别：{reason}\n"
            f"具体错误请查看 VideoFlow 本机上传日志；修正后重新投稿。"
        )
        if _send_feishu(message):
            if deduplicate:
                _UPLOAD_FAILURE_NOTICES[key] = (error, now)
            _log_upload(f"[失败通知] 飞书已发送 segment={segment_id} source={source}")
        else:
            _log_upload(f"[失败通知] 飞书发送失败 segment={segment_id} source={source}", level="warning")
    except Exception as exc:
        logger.warning(f"[失败通知] 通知异常 segment={segment_id}: {exc}")


# ── Download log file (loguru) ─────────────────────────────────────────

_DOWNLOAD_LOG_PATH = os.path.join(DATA_DIR, "logs", "download.log")
logger.add(
    _DOWNLOAD_LOG_PATH,
    format="{time:HH:mm:ss} | {level:<7} | {message}",
    level="DEBUG",
    encoding="utf-8",
    rotation="10 MB",
    retention=5,
    enqueue=True,
)

_MANAGE_LIFECYCLE_LOG_PATH = os.path.join(DATA_DIR, "logs", "manage_web.log")
try:
    logger.add(
        _MANAGE_LIFECYCLE_LOG_PATH,
        format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level:<8} | {message}",
        level="DEBUG",
        encoding="utf-8",
        rotation="10 MB",
        retention=10,
        enqueue=True,
    )
except Exception as exc:
    logger.warning(f"管理后台生命周期日志不可用: {_MANAGE_LIFECYCLE_LOG_PATH}: {exc}")

_MANAGE_FAULT_LOG_FILE = None
try:
    _MANAGE_FAULT_LOG_FILE = open(
        os.path.join(DATA_DIR, "logs", "manage_web_fault.log"),
        "a",
        encoding="utf-8",
    )
    faulthandler.enable(file=_MANAGE_FAULT_LOG_FILE, all_threads=True)
except Exception as exc:
    logger.warning(f"管理后台底层故障日志不可用: {exc}")

_manage_lifecycle_hooks_installed = False
_manage_previous_signal_handlers = {}


def _disconnect_adb_before_shutdown():
    """尽量在 macOS 重启/注销前关闭 TCP ADB 会话，避免 Android 7 留下坏 transport。"""
    targets = set()
    if _DEFAULT_ADB_FALLBACK_DEVICE:
        targets.add(_DEFAULT_ADB_FALLBACK_DEVICE)
    try:
        queue_path = os.path.join(DATA_DIR, "playback_queue.json")
        with open(queue_path, encoding="utf-8") as queue_file:
            queue = json.load(queue_file)
        for item in queue.get("devices", []) or []:
            if isinstance(item, dict) and _is_tcp_adb_device(item.get("id", "")):
                targets.add(item["id"])
    except (OSError, json.JSONDecodeError, NameError):
        pass
    for device in sorted(targets):
        try:
            result = subprocess.run(
                ["adb", "disconnect", device],
                capture_output=True, text=True, timeout=5,
            )
            logger.info(f"[管理后台] 重启前断开 ADB: {device} result={(result.stdout or result.stderr).strip()}")
        except Exception as exc:
            logger.warning(f"[管理后台] 重启前断开 ADB 失败: {device} error={exc}")


def _install_manage_lifecycle_logging():
    """记录管理后台退出原因；无法捕获 SIGKILL 或机器断电。"""
    global _manage_lifecycle_hooks_installed
    if _manage_lifecycle_hooks_installed:
        return
    _manage_lifecycle_hooks_installed = True

    previous_excepthook = sys.excepthook

    def manage_excepthook(exc_type, exc_value, exc_traceback):
        logger.opt(exception=(exc_type, exc_value, exc_traceback)).critical(
            f"[管理后台] 主线程未捕获异常 pid={os.getpid()}"
        )
        previous_excepthook(exc_type, exc_value, exc_traceback)

    sys.excepthook = manage_excepthook

    previous_threading_excepthook = getattr(threading, "excepthook", None)
    if previous_threading_excepthook:
        def manage_threading_excepthook(args):
            logger.opt(exception=(args.exc_type, args.exc_value, args.exc_traceback)).critical(
                f"[管理后台] 子线程未捕获异常 name={args.thread.name if args.thread else ''} pid={os.getpid()}"
            )
            previous_threading_excepthook(args)

        threading.excepthook = manage_threading_excepthook

    def manage_signal_handler(signum, frame):
        signal_name = signal.Signals(signum).name
        logger.warning(f"[管理后台] 收到退出信号 signal={signal_name} pid={os.getpid()}")
        _disconnect_adb_before_shutdown()
        # 给 Android 7 的 adbd 和 TCP 会话留出收尾时间，再退出管理进程。
        logger.info("[管理后台] ADB 已断开，等待 5 秒后退出")
        time.sleep(5)
        previous = _manage_previous_signal_handlers.get(signum)
        if callable(previous):
            previous(signum, frame)
        else:
            raise SystemExit(128 + signum)

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            _manage_previous_signal_handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, manage_signal_handler)
        except (OSError, RuntimeError, ValueError):
            # 信号只能在主线程注册，或平台不支持该信号时跳过。
            pass

    @atexit.register
    def log_manage_exit():
        logger.warning(f"[管理后台] 进程退出 pid={os.getpid()}")


app = Flask(__name__)


@app.after_request
def _disable_spa_html_cache(response):
    """管理后台是单页应用，代码更新后不能继续使用旧 HTML/脚本缓存。"""
    if response.mimetype == "text/html":
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response


@app.teardown_request
def _log_manage_request_exception(exc):
    if exc is not None:
        logger.opt(exception=exc).error(
            f"[管理后台] 请求处理异常 method={request.method} path={request.path} pid={os.getpid()}"
        )




# ── HTML template ───────────────────────────────────────────────────

_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>VideoFlow 管理</title>
<style>
  *{box-sizing:border-box;margin:0;padding:0}
  body{font-family:-apple-system,"Segoe UI",system-ui,sans-serif;background:#f0f2f5;color:#222;font-size:14px}
  .nav{background:#1a1a2e;color:#fff;padding:0 24px;display:flex;align-items:center;height:52px;gap:32px}
  .nav h1{font-size:17px;font-weight:600}
  .nav a{color:#a0aec0;text-decoration:none;font-size:13px;padding:4px 10px;border-radius:4px}
  .nav a:hover{color:#fff;background:rgba(255,255,255,.1)}
  .nav a.active{color:#fff;background:rgba(255,255,255,.15)}
  .container{max-width:1200px;margin:0 auto;padding:24px 16px}
  .page-title{font-size:20px;font-weight:600;margin-bottom:16px}
  .dl-page-list{max-height:240px;overflow-y:auto;border:1px solid #e0e0e0;border-radius:4px}
  .dl-page-item{display:flex;align-items:center;gap:6px;padding:4px 8px;border-bottom:1px solid #f0f0f0;font-size:12px}
  .dl-page-item:last-child{border-bottom:none}
  .dl-page-item:hover{background:#f8f9fa}
  .dl-page-item input[type=checkbox]{width:14px;height:14px;accent-color:#00a1d6;flex-shrink:0}
  .dl-page-num{color:#999;min-width:24px;flex-shrink:0}
  .dl-page-label{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;margin-bottom:24px}
  .stat-card{background:#fff;border-radius:8px;padding:16px;box-shadow:0 1px 3px rgba(0,0,0,.08)}
  .stat-card .num{font-size:28px;font-weight:700;color:#1a1a2e}
  .stat-card .label{font-size:12px;color:#888;margin-top:2px}
  .stat-card.clickable{cursor:pointer;transition:transform .1s,box-shadow .15s;border:1px solid transparent}
  .stat-card.clickable:hover{transform:translateY(-2px);box-shadow:0 4px 12px rgba(0,0,0,.12);border-color:#00a1d6}
  .card{background:#fff;border-radius:8px;padding:20px;box-shadow:0 1px 3px rgba(0,0,0,.08);margin-bottom:16px}
  .card h2{font-size:15px;font-weight:600;margin-bottom:12px}
  .wb-page-head{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;margin-bottom:16px;flex-wrap:wrap}
  .wb-page-head h1{font-size:24px;line-height:1.2;color:#101828;letter-spacing:-.02em}
  .wb-page-head p{color:#667085;font-size:12px;margin-top:5px}
  .wb-activity{position:relative;overflow:hidden;border:1px solid #e4e7ec;border-radius:14px;padding:0;background:#fff;box-shadow:0 2px 10px rgba(16,24,40,.05);margin-bottom:16px}
  .wb-activity::before{content:"";position:absolute;inset:0 auto 0 0;width:5px;background:linear-gradient(180deg,#00a1d6,#7f56d9)}
  .wb-activity-head{display:flex;align-items:flex-start;justify-content:space-between;gap:16px;padding:20px 22px 18px 26px;border-bottom:1px solid #eef2f6}
  .wb-activity-title{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
  .wb-activity-title h2{margin:0;font-size:17px;color:#101828}
  .wb-activity-sub{color:#667085;font-size:12px;margin-top:6px}
  .wb-activity-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap;justify-content:flex-end}
  .wb-status{display:inline-flex;align-items:center;gap:6px;white-space:nowrap;padding:5px 9px;border-radius:999px;background:#f2f4f7;color:#475467;font-size:11px;font-weight:600}
  .wb-status::before{content:"";width:7px;height:7px;border-radius:50%;background:#98a2b3}
  .wb-status.running{background:#fffaeb;color:#b54708}
  .wb-status.running::before{background:#f79009;box-shadow:0 0 0 3px #fef0c7}
  .wb-status.success{background:#ecfdf3;color:#087443}
  .wb-status.success::before{background:#12b76a}
  .wb-status.danger{background:#fef3f2;color:#b42318}
  .wb-status.danger::before{background:#f04438}
  .wb-activity-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:1px;background:#eef2f6}
  .wb-activity-metric{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;width:100%;min-height:126px;padding:22px 24px 20px 26px;border:0;background:#fff;color:inherit;font:inherit;text-align:left;text-decoration:none;cursor:pointer;transition:background .15s}
  .wb-activity-metric:hover{background:#f8fbff}
  .wb-activity-metric-label{display:block;color:#475467;font-size:13px;font-weight:600}
  .wb-activity-metric-hint{display:block;color:#98a2b3;font-size:11px;margin-top:7px;line-height:1.5}
  .wb-activity-number{font-size:42px;line-height:1;font-weight:750;letter-spacing:-.04em;color:#101828;white-space:nowrap}
  .wb-activity-number.accent{color:#0086b3}
  .wb-activity-foot{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:11px 20px 11px 26px;background:#fafbfc;border-top:1px solid #eef2f6;flex-wrap:wrap}
  .wb-activity-foot-links{display:flex;gap:6px;flex-wrap:wrap}
  .wb-link{display:inline-flex;align-items:center;gap:3px;border:0;background:transparent;color:#475467;text-decoration:none;font-size:12px;font-weight:600;cursor:pointer;padding:4px 2px}
  .wb-link:hover{color:#0086b3}
  .wb-alert{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;margin:0 20px 16px 26px;padding:11px 12px;border:1px solid #fedf89;background:#fffaeb;color:#93370d;border-radius:9px;font-size:12px;line-height:1.55}
  .wb-alert.danger{border-color:#fecdca;background:#fef3f2;color:#912018}
  .wb-support-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;margin-bottom:16px}
  .wb-support-grid>.card{margin:0;border:1px solid #e4e7ec;border-radius:12px;box-shadow:0 1px 4px rgba(16,24,40,.04)}
  .wb-section-label{display:flex;align-items:center;gap:8px;color:#98a2b3;font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;margin:24px 0 10px}
  .wb-section-label::after{content:"";height:1px;flex:1;background:#e4e7ec}
  .plan-ai-suggestion summary::-webkit-details-marker{display:none}
  .plan-ai-suggestion summary::after{content:"展开 ▾";float:right;color:#0086b3;font-weight:500}
  .plan-ai-suggestion[open] summary::after{content:"收起 ▴"}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th,td{padding:8px 10px;text-align:left;border-bottom:1px solid #eee}
  th{font-weight:600;color:#555;font-size:12px}
  tr:hover{background:#f8f9fa}
  .badge{display:inline-block;padding:2px 8px;border-radius:10px;font-size:11px;font-weight:500}
  .badge-pending{background:#fff3cd;color:#856404}
  .badge-processing{background:#cce5ff;color:#004085}
  .badge-done,.badge-ready{background:#d4edda;color:#155724}
  .badge-draft{background:#e2e3e5;color:#383d41}
  .badge-uploading{background:#cce5ff;color:#004085}
  .badge-uploaded{background:#d4edda;color:#155724}
  .badge-scheduled{display:inline-block;font-size:11px;padding:2px 6px;border-radius:4px;background:#e8f4fd;color:#0066cc;white-space:nowrap;margin-top:2px}
  .badge-failed{background:#f8d7da;color:#721c24}
  .badge-expired{background:#f8d7da;color:#842029;border:1px solid #f1aeb5}
  .btn{display:inline-flex;align-items:center;gap:4px;padding:6px 14px;font-size:13px;font-weight:500;border:none;border-radius:6px;cursor:pointer;transition:background .15s}
  .btn-primary{background:#00a1d6;color:#fff}
  .btn-primary:hover{background:#0088b3}
  .btn-primary:disabled{opacity:.5;cursor:not-allowed}
  .btn-success{background:#28a745;color:#fff}
  .btn-success:hover{background:#218838}
  .btn-danger{background:#dc3545;color:#fff}
  .btn-danger:hover{background:#c82333}
  .btn-sm{padding:4px 10px;font-size:12px}
  .mb-12{margin-bottom:12px}
  .mt-12{margin-top:12px}
  .ml-8{margin-left:8px}
  .flex{display:flex;gap:8px;flex-wrap:wrap}
  .field{margin-bottom:12px}
  .field label{display:block;font-size:12px;font-weight:500;color:#555;margin-bottom:3px}
  .field input,.field textarea,.field select{width:100%;padding:7px 10px;font-size:13px;border:1px solid #d0d5dd;border-radius:6px;outline:none;font-family:inherit}
  .field input:focus,.field textarea:focus,.field select:focus{border-color:#00a1d6;box-shadow:0 0 0 2px rgba(0,161,214,.15)}
  .field textarea{resize:vertical;min-height:50px}
  .row{display:flex;gap:12px}
  .row .field{flex:1}
  .msg{padding:10px 14px;border-radius:6px;font-size:13px;margin-bottom:12px;white-space:pre-wrap}
  .msg-success{background:#e6f7ee;color:#1a7d3a;border:1px solid #b7ebc8}
  .msg-error{background:#fef0ef;color:#c41e1e;border:1px solid #fccdcc}
  .msg-info{background:#e6f4ff;color:#0050b3;border:1px solid #b7e3fa}
  .log-box{background:#1e1e1e;color:#d4d4d4;font-family:"Cascadia Code","Fira Code",monospace;font-size:12px;padding:12px;border-radius:6px;max-height:300px;overflow-y:auto;white-space:pre-wrap;word-break:break-all;margin-top:8px;display:none}
  .modal-overlay{display:none;position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:999;justify-content:center;align-items:center}
  .modal-overlay.open{display:flex}
  .modal{background:#fff;border-radius:10px;padding:24px;max-width:520px;width:90%;max-height:80vh;overflow-y:auto}
  .modal-actions{position:sticky;bottom:0;z-index:2;display:flex;gap:8px;margin-top:16px;padding-top:12px;border-top:1px solid #eee;background:#fff}
  .modal h2{font-size:16px;font-weight:600;margin-bottom:16px}
  .tag-list{display:flex;flex-wrap:wrap;gap:4px;margin-top:4px}
  .tag{display:inline-block;padding:2px 8px;background:#e8f4fd;color:#005c8a;border-radius:4px;font-size:11px}
  .action-group{margin-top:16px;padding-top:12px;border-top:1px solid #eee}
  .text-muted{color:#888;font-size:12px}
  .full-name{font-size:15px;font-weight:600;color:#1a1a2e;padding:6px 10px;background:#f0f4ff;border-radius:6px;margin-top:8px}
  .combo-wrap{position:relative}
  .combo-trigger{display:flex;align-items:center;justify-content:space-between;width:100%;padding:7px 10px;font-size:13px;border:1px solid #d0d5dd;border-radius:6px;background:#fff;cursor:pointer;user-select:none;min-height:34px}
  .combo-trigger:hover{border-color:#00a1d6}
  .combo-trigger.disabled{background:#f5f5f5;cursor:not-allowed;color:#999}
  .combo-arrow{font-size:10px;color:#999;margin-left:6px;transition:transform .15s}
  .combo-dropdown{position:absolute;top:100%;left:0;right:0;z-index:100;background:#fff;border:1px solid #d0d5dd;border-radius:6px;box-shadow:0 4px 12px rgba(0,0,0,.12);margin-top:2px;max-height:250px;display:flex;flex-direction:column}
  .combo-dropdown .search{padding:8px 8px 0}
  .combo-dropdown input{width:100%;padding:6px 8px;font-size:13px;border:1px solid #d0d5dd;border-radius:4px;outline:none;font-family:inherit;box-sizing:border-box}
  .combo-dropdown input:focus{border-color:#00a1d6}
  .combo-options{overflow-y:auto;max-height:200px;padding:4px}
  .combo-option{padding:6px 10px;font-size:13px;border-radius:4px;cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .combo-option:hover{background:#e8f4fd;color:#005c8a}
  .combo-option.selected{background:#00a1d6;color:#fff}
  .combo-option.hidden{display:none}
  .game-picker{position:relative;min-width:0}
  .game-picker-input{width:100%;box-sizing:border-box;padding:7px 28px 7px 10px;font-size:13px;border:1px solid #d0d5dd;border-radius:6px;outline:none;font-family:inherit;background:#fff}
  .game-picker-input:focus{border-color:#00a1d6;box-shadow:0 0 0 2px rgba(0,161,214,.15)}
  .game-picker-input:disabled{background:#f5f5f5;color:#999;cursor:not-allowed}
  .game-picker-arrow{position:absolute;right:9px;top:8px;color:#999;font-size:11px;pointer-events:none}
  .game-picker-dropdown{position:absolute;top:100%;left:0;right:0;z-index:1200;background:#fff;border:1px solid #d0d5dd;border-radius:6px;box-shadow:0 4px 12px rgba(0,0,0,.12);margin-top:2px;max-height:240px;overflow-y:auto;padding:4px}
  .game-picker-option{padding:6px 8px;font-size:12px;border-radius:4px;cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .game-picker-option:hover,.game-picker-option.selected{background:#e8f4fd;color:#005c8a}
  .game-picker-empty{padding:6px 8px;font-size:12px;color:#999}
  .cover-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:6px;padding:4px 0;max-width:100%}
  .cover-item{position:relative;box-sizing:border-box;border:2px solid transparent;border-radius:6px;cursor:pointer;overflow:hidden;transition:border-color .15s}
  .cover-item:hover{border-color:#00a1d6}
  .cover-item.selected{border-color:#00a1d6;box-shadow:0 0 0 3px #00a1d666,0 0 10px 2px rgba(0,161,214,.4);z-index:2}
  .cover-item.selected img{filter:brightness(.78) saturate(1.15)}
  .cover-item.selected::after{content:'✓';position:absolute;top:3px;right:3px;width:20px;height:20px;font-size:13px;line-height:20px;text-align:center;color:#fff;font-weight:700;background:#00a1d6;border-radius:50%;box-shadow:0 1px 4px rgba(0,0,0,.45)}
  .cover-item img{width:100%;height:68px;object-fit:cover;display:block;border-radius:4px}
  .cover-item .ts{position:absolute;bottom:2px;left:2px;font-size:10px;color:#fff;background:rgba(0,0,0,.6);padding:1px 4px;border-radius:3px;line-height:1.4}
  .cover-item.custom{height:68px;display:flex;align-items:center;justify-content:center;font-size:11px;color:#999;background:#f5f5f5;border-radius:4px}
  .lightbox{position:fixed;top:0;left:0;right:0;bottom:0;background:rgba(0,0,0,.92);display:none;align-items:center;justify-content:center;z-index:10000}
  .lightbox img{max-width:92vw;max-height:88vh;object-fit:contain;border-radius:6px;box-shadow:0 4px 30px rgba(0,0,0,.6)}
  .lightbox .lb-arrow{position:absolute;top:50%;transform:translateY(-50%);font-size:44px;color:#fff;background:rgba(255,255,255,.12);border:none;border-radius:50%;width:52px;height:52px;cursor:pointer;line-height:1;user-select:none}
  .lightbox .lb-arrow:hover{background:rgba(255,255,255,.3)}
  .lightbox .lb-prev{left:18px}
  .lightbox .lb-next{right:18px}
  .lightbox .lb-close{position:absolute;top:16px;right:22px;font-size:32px;color:#fff;background:none;border:none;cursor:pointer}
  .lightbox .lb-counter{position:absolute;bottom:18px;left:50%;transform:translateX(-50%);color:#fff;font-size:14px;background:rgba(0,0,0,.6);padding:5px 16px;border-radius:20px}
  .nav-toggle{display:none;background:none;border:none;color:#fff;font-size:22px;cursor:pointer;padding:0;line-height:1}
  @media(max-width:768px){
    .nav{flex-wrap:wrap;gap:0;padding:0 16px;height:auto;min-height:52px}
    .nav h1{flex:1;padding:14px 0}
    .nav a{width:100%;padding:12px 16px;border-radius:0;border-top:1px solid rgba(255,255,255,.06)}
    .nav a:hover{background:rgba(255,255,255,.08)}
    .nav a.active{background:rgba(255,255,255,.12)}
    .nav-links{display:none;width:100%}
    .nav-links.open{display:block}
    .nav-toggle{display:block}
    .container{padding:16px 12px}
    .page-title{font-size:18px}
    .stats{grid-template-columns:repeat(2,1fr);gap:8px}
    .stat-card{padding:12px}
    .stat-card .num{font-size:22px}
    .card{padding:14px;overflow-x:auto}
    .card h2{font-size:14px}
    .wb-page-head{align-items:flex-start;margin-bottom:12px}
    .wb-page-head h1{font-size:20px}
    .wb-activity-head{padding:16px 14px 14px 18px;flex-direction:column;gap:12px}
    .wb-activity-actions{justify-content:flex-start;width:100%}
    .wb-activity-grid{grid-template-columns:1fr}
    .wb-activity-metric{min-height:104px;padding:16px 16px 14px 18px}
    .wb-activity-number{font-size:34px}
    .wb-activity-foot{padding:10px 14px 10px 18px}
    .wb-alert{margin:0 12px 12px 18px}
    .wb-support-grid{grid-template-columns:1fr;gap:12px;margin-bottom:12px}
    .wb-section-label{margin-top:20px}
    table{font-size:12px}
    th,td{padding:6px 8px}
    .table-wrap{overflow-x:auto;-webkit-overflow-scrolling:touch}
    .row{flex-direction:column;gap:0}
    .modal{padding:16px}
    .cover-item img{height:52px}
    .cover-item.custom{height:52px}
    .full-name{font-size:13px;padding:4px 8px}
    .btn{font-size:12px;padding:5px 10px}
    .log-box{font-size:11px;max-height:200px}
    .combo-dropdown{position:fixed;top:auto;left:12px;right:12px;bottom:12px;max-height:60vh;border-radius:10px}
    .msg{font-size:12px;padding:8px 12px}
    .tier-row{flex-wrap:wrap;gap:4px!important;padding:10px 8px!important}
    .tier-row input[type="number"]{width:46px!important;font-size:11px!important;padding:5px 6px!important}
    .tier-row .tier-name{width:100%!important;margin-bottom:4px}
    .tier-fields-normal,.tier-fields-periodic{flex-wrap:wrap;gap:4px}
    /* Download page mobile */
    .dl-page-list{max-height:180px;font-size:11px}
    .dl-page-item{padding:3px 6px;gap:4px}
    .dl-page-item input[type=checkbox]{width:13px;height:13px}
    .dl-page-num{min-width:20px;font-size:10px}
    .dl-page-label{font-size:11px}
    /* Download input stack on mobile */
    .card table tr{display:block;margin-bottom:8px}
    .card table td{display:block;width:100%!important;padding:4px 0!important}
    .card table td:first-child{font-size:12px;color:#666}
  }
  @media(max-width:480px){
    .dl-page-list{max-height:150px}
    .dl-page-item{padding:3px 4px;gap:3px;font-size:10px}
    .dl-page-label{font-size:10px}
  }
  .loading{display:inline-block;width:16px;height:16px;border:2px solid #ccc;border-top-color:#00a1d6;border-radius:50%;animation:spin .6s linear infinite;vertical-align:middle}
  @keyframes spin{to{transform:rotate(360deg)}}
  .queue-toolbar{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
  .queue-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
  .queue-switch{display:flex;align-items:center;gap:6px;color:#4b5563;font-size:13px;white-space:nowrap}
  .queue-switch input{accent-color:#00a1d6;width:16px;height:16px}
  .queue-device{display:flex;align-items:center;gap:8px;flex-wrap:wrap;color:#667085;font-size:12px}
  .queue-device input{width:190px}
  .queue-stat{border-left:3px solid #00a1d6}
  .queue-stat.running{border-left-color:#f59e0b}
  .queue-stat.pending{border-left-color:#98a2b3}
  .queue-stat.done{border-left-color:#12b76a}
  .queue-stat.expired{border-left-color:#dc3545}
  .queue-table td{vertical-align:middle}
  .queue-task-title{max-width:240px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .queue-progress{min-width:130px}
  .queue-progress-track{width:100%;min-width:120px;height:7px;background:#eef2f6;border-radius:8px;overflow:hidden}
  .queue-progress-bar{height:100%;background:#00a1d6;border-radius:8px;transition:width .25s ease}
  .queue-empty{text-align:center;padding:42px 20px;color:#667085}
  .queue-empty-icon{font-size:34px;margin-bottom:8px}
  .queue-log-list{max-height:62vh;overflow:auto;border:1px solid #e5e7eb;border-radius:8px;background:#f8fafc;padding:8px}
  .queue-log-item{background:#fff;border-left:4px solid #98a2b3;border-radius:6px;padding:8px 10px;margin-bottom:7px;box-shadow:0 1px 2px rgba(16,24,40,.05)}
  .queue-log-item:last-child{margin-bottom:0}
  .queue-log-item.success{border-left-color:#12b76a}.queue-log-item.danger{border-left-color:#f04438}.queue-log-item.info{border-left-color:#00a1d6}.queue-log-item.warning{border-left-color:#f79009}
  .queue-log-head{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:5px}.queue-log-time{color:#667085;font:11px/1.4 "SFMono-Regular","Cascadia Code",monospace}.queue-log-event{font-size:12px;font-weight:700;color:#344054;background:#f2f4f7;border-radius:10px;padding:2px 8px}.queue-log-item.success .queue-log-event{color:#087443;background:#ecfdf3}.queue-log-item.danger .queue-log-event{color:#b42318;background:#fef3f2}.queue-log-item.info .queue-log-event{color:#005c8a;background:#e8f4fd}.queue-log-item.warning .queue-log-event{color:#b54708;background:#fffaeb}
  .queue-log-fields{display:flex;gap:6px 12px;flex-wrap:wrap;line-height:1.5}.queue-log-field{display:flex;gap:4px;min-width:0;max-width:100%;font-size:12px}.queue-log-field b{color:#667085;font-weight:500;white-space:nowrap}.queue-log-field span{color:#101828;overflow-wrap:anywhere}.queue-log-empty{text-align:center;color:#98a2b3;padding:34px}
  @media(max-width:768px){.queue-toolbar{align-items:flex-start}.queue-actions{width:100%}.queue-device{width:100%}.queue-device input{flex:1;min-width:160px}.queue-task-title{max-width:150px}}
</style>
</head>
<body>

<div class="nav">
  <h1>🎬 VideoFlow</h1>
  <button class="nav-toggle" id="navToggle" onclick="toggleNav()">☰</button>
  <div class="nav-links" id="navLinks">
    <a href="/" class="active">工作台</a>
    <a href="/raw-videos">待剪辑</a>
    <a href="/segments">📤 发布管理</a>
    <a href="/archive">📦 视频归档</a>
    <a href="/download">📥 下载中心</a>
    <a href="/game-types">游戏管理</a>
    <a href="/settings">设置</a>
    <a href="/side-postings">📝 投稿活动</a>
    <a href="/posting-agent">🗓️ 投稿排期 Agent</a>
    <a href="/playback-queue">📋 刷播队列</a>
    <a href="/earnings">💰 收益</a>
    <a href="/bilibili-collections">📚 待创建合集</a>
    <a href="/bilibili-collection-bindings">🔗 投稿入合集</a>
  </div>
</div>

<div class="container" id="app"></div>

<script>
const $ = id=>document.getElementById(id);
const app = document.getElementById('app');

function render(html){app.innerHTML=html;closeNav()}

function toggleNav(){document.getElementById('navLinks').classList.toggle('open')}
function closeNav(){document.getElementById('navLinks').classList.remove('open')}

function e(tag,attrs={},...children){
  const el=document.createElement(tag);
  for(const[k,v]of Object.entries(attrs))typeof v==='function'?el.addEventListener(k.slice(2),v):el.setAttribute(k,v);
  for(const c of children)el.append(typeof c==='string'?document.createTextNode(c):c);
  return el
}

async function api(method,url,body){
  const opts={method,headers:{}};
  if(body){opts.headers['Content-Type']='application/json';opts.body=JSON.stringify(body)}
  const r=await fetch(url,opts);
  return r.json()
}

function badge(text,cls){return `<span class="badge badge-${cls}">${text}</span>`}

function fmtSize(s){if(!s)return'-';const u=['B','KB','MB','GB'];let i=0;let n=s;while(n>=1024&&i<3){n/=1024;i++}return n.toFixed(1)+u[i]}
function fmtDur(s){if(!s)return'-';const m=Math.floor(s/60),sec=Math.floor(s%60);return m+':'+String(sec).padStart(2,'0')}
function fmtTs(s){if(s==null)return'-';const h=Math.floor(s/3600),m=Math.floor((s%3600)/60),sec=Math.floor(s%60);return h>0?h+':'+String(m).padStart(2,'0')+':'+String(sec).padStart(2,'0'):m+':'+String(sec).padStart(2,'0')}
function fmtDate(d){if(!d)return'-';return new Date(d).toLocaleString('zh-CN')}

function workspaceTabs(items, active){
  return `<div class="workspace-tabs" style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px;padding-bottom:10px;border-bottom:1px solid #e5e7eb">${items.map(([href,label,key])=>`<a href="${href}" class="btn btn-sm ${key===active?'btn-primary':' '}">${label}</a>`).join('')}</div>`;
}

// ── Router ──
async function route(){
  const path=location.pathname;
  document.querySelectorAll('.nav a').forEach(a=>a.classList.toggle('active',a.getAttribute('href').split('?')[0]===path));
  if(path==='/')return renderDashboard();
  if(path==='/raw-videos')return renderRawVideos();
  if(path==='/segments')return renderSegments();
  if(path==='/published')return renderPublished();
  if(path==='/archive')return renderArchive();
  if(path==='/game-types')return renderGameTypes();
  if(path==='/settings')return renderSettings();
}

// ── Dashboard ──
let _workbenchTimer = null;
let _workbenchPlaybackItems = [];
let _workbenchPlaybackGroups = [];
let _workbenchActivityDetails = {new_postings:[], expired_live:[]};
let _workbenchPendingNames = [];
let _workbenchTodayNewNames = [];
let _workbenchLogTimer = null;

async function renderDashboard(){
  const [d, pa, wb] = await Promise.all([
    api('GET','/api/stats'),
    api('GET','/api/stats/posting-activities'),
    api('GET','/api/workbench'),
  ]);
  _workbenchPlaybackItems = wb.playback?.items || [];
  _workbenchPlaybackGroups = wb.playback?.groups || [];
  _workbenchActivityDetails = wb.activity?.detail_names || {new_postings:[], expired_live:[]};
  _workbenchPendingNames = wb.activity?.pending_analysis_names || [];
  _workbenchTodayNewNames = wb.activity?.today_new_names || [];
  const agentStatus=wb.activity.agent_status||'idle';
  const agentRunning=agentStatus==='running';
  const agentFailed=['failed','partial'].includes(agentStatus);
  const agentError=wb.activity.agent_error||(agentFailed?'Biliac 查询未完成，请手动重试或查看日志。':'');
  const statusText=agentRunning?'Biliac 查询中':agentStatus==='success'?'今日查询已完成':agentFailed?'Biliac 查询异常':agentStatus==='idle'?'每日 06:00 自动查询':'Biliac 状态待确认';
  const statusClass=agentRunning?'running':agentStatus==='success'?'success':agentFailed?'danger':'';
  const activityRefreshButton = agentRunning
    ? '<button class="btn btn-sm btn-primary" disabled>⏳ 查询中…</button>'
    : `<button class="btn btn-sm btn-primary" onclick="refreshWorkbenchCard('activity',this)">${agentFailed?'↻ 重新查询':'↻ 手动查询'}</button>`;
  const activityLogButton = agentFailed ? '<button class="btn btn-sm" onclick="showWorkbenchActivityLog()">查看日志</button>' : '';
  if(_workbenchTimer) clearInterval(_workbenchTimer);
  render(`
    <div class="wb-page-head">
      <div>
        <h1>工作台</h1>
        <p>每日自动查询活动，Biliac 分析通过后直接加入投稿活动列表</p>
      </div>
      <button class="btn btn-sm" onclick="renderDashboard()">↻ 刷新页面</button>
    </div>
    <section class="wb-activity">
      <div class="wb-activity-head">
        <div>
          <div class="wb-activity-title"><h2>活动与投稿排期</h2><span class="wb-status ${statusClass}">${statusText}</span></div>
          <div class="wb-activity-sub">Biliac 通过后自动进入活动列表，无需人工确认</div>
        </div>
        <div class="wb-activity-actions">${activityRefreshButton}${activityLogButton}</div>
      </div>
      <div class="wb-activity-grid">
        <button type="button" class="wb-activity-metric" onclick="showWorkbenchNewActivityNames()">
          <span><span class="wb-activity-metric-label">本日新增活动</span><span class="wb-activity-metric-hint">已自动加入活动列表</span></span>
          <strong class="wb-activity-number accent">${wb.activity.today_new_count||0}</strong>
        </button>
        <button type="button" class="wb-activity-metric" onclick="location.href='/side-postings?filter=planning'">
          <span><span class="wb-activity-metric-label">待规划活动</span><span class="wb-activity-metric-hint">等待制定投稿规划</span></span>
          <strong class="wb-activity-number">${wb.posting.planning_ready||0}</strong>
        </button>
      </div>
      ${agentError ? `<div class="wb-alert ${agentFailed?'danger':''}"><span>${_agentText(agentError)}</span>${agentFailed?'<button class="btn btn-sm" onclick="showWorkbenchActivityLog()">查看日志</button>':''}</div>` : ''}
      <div class="wb-activity-foot">
        <span class="text-muted">${agentRunning?'正在查询新活动，页面会自动更新':'工作台每 5 分钟自动刷新'}</span>
      </div>
    </section>
    <div class="wb-support-grid">
      <div class="card" style="border-left:4px solid #12b76a">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px"><h2 style="margin:0">素材准备</h2><button class="btn btn-sm" onclick="refreshWorkbenchCard('materials')">↻ 刷新</button></div>
        <p style="margin:10px 0">当前排期有 <b>${wb.materials.count}</b> 条素材缺口。</p>
        ${wb.materials.details?.length ? '<div style="max-height:170px;overflow:auto;font-size:12px;border-top:1px solid #eef0f3;border-bottom:1px solid #eef0f3;padding:4px 0">'+wb.materials.details.map(item=>'<div style="display:flex;justify-content:space-between;gap:8px;padding:4px 0"><span><b>'+_agentText(item.date)+'</b>｜'+_agentText(item.game)+'</span><b style="white-space:nowrap">'+item.count+'稿</b></div>').join('')+'</div>' : '<div class="text-muted" style="font-size:12px">暂无缺口</div>'}
        ${wb.materials.count ? '<div style="margin-top:12px"><button class="btn btn-sm" onclick="location.href=\'/raw-videos\'">查看待剪辑</button></div>' : ''}
      </div>
      <div class="card" style="border-left:4px solid #7f56d9">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px"><h2 style="margin:0">刷播准备</h2><div style="display:flex;gap:6px"><button class="btn btn-sm" onclick="refreshWorkbenchPlaybackViews(this)">🔄 刷新播放量</button><button class="btn btn-sm" onclick="refreshWorkbenchCard('playback',this)">↻ 刷新</button></div></div>
        <p style="margin:10px 0">投稿数量已完成、播放量仍不足且未加入刷播：<b>${wb.playback.count}</b> 个活动。</p>
        ${wb.playback.count ? '<div style="max-height:130px;overflow:auto;font-size:12px">'+_workbenchPlaybackGroups.map(g=>'<div style="padding:4px 0"><b>'+(g.activity_name||'-')+'</b>：已投稿 '+g.posts_done+'/'+g.posts_required+'，播放 '+Number(g.views_done||0).toLocaleString()+'/'+Number(g.views_required||0).toLocaleString()+'，待加入 '+g.video_count+' 条视频</div>').join('')+'</div><div style="margin-top:12px;display:flex;gap:8px"><button class="btn btn-primary btn-sm" onclick="confirmWorkbenchPlayback()">确认加入刷播</button><button class="btn btn-sm" onclick="location.href=\'/playback-queue\'">查看队列</button></div>' : '<div class="text-muted">暂无缺口</div>'}
      </div>
    </div>
    <div class="wb-section-label">视频进度</div>
    <div class="stats">
      <div class="stat-card"><div class="num">${d.raw_pending}</div><div class="label">待剪辑</div></div>
      <div class="stat-card"><div class="num">${d.raw_processing}</div><div class="label">剪辑中</div></div>
      <div class="stat-card clickable" onclick="showPendingUploadDetail()" title="点击查看按游戏统计明细"><div class="num">${d.seg_ready}</div><div class="label">待上传</div></div>
      <div class="stat-card"><div class="num">${d.seg_scheduled}</div><div class="label">定时发布</div></div>
      <div class="stat-card"><div class="num">${d.seg_uploaded}</div><div class="label">已发布</div></div>
    </div>
    <div class="wb-section-label">投稿概况</div>
    <div class="stats">
      <div class="stat-card"><div class="num">${pa.pending}</div><div class="label">待参加</div></div>
      <div class="stat-card"><div class="num">${pa.posted}</div><div class="label">已投稿</div></div>
      <div class="stat-card"><div class="num">${pa.no_plan}</div><div class="label">待规划</div></div>
      <div class="stat-card" title="关联收益累计金额大于 0 的活动，包含已过期活动"><div class="num">${pa.with_earnings}</div><div class="label">有收益的活动</div></div>
      <div class="stat-card" title="已投稿且已过期，关联收益累计金额尚未大于 0"><div class="num">${pa.expired_without_earnings}</div><div class="label">已投稿已过期但无收益</div></div>
    </div>
    <div class="wb-section-label">最近记录</div>
    <div class="card">
      <h2>最近剪辑</h2>
      <div id="recentRaw">${renderRecentRaw(d.raw_recent)}</div>
    </div>
    <div class="card">
      <h2>最近发布</h2>
      <div id="recentPub">${renderRecentPub(d.seg_recent)}</div>
    </div>
  `);
  _workbenchTimer=setInterval(()=>{if(location.pathname==='/')renderDashboard()},wb.activity.agent_status==='running'?10000:300000);
}

async function refreshWorkbenchCard(card,button){
  const original=button?.textContent||'↻ 刷新';
  if(button){button.disabled=true;button.textContent='⏳ 刷新中…';button.style.cursor='wait'}
  try{
    const r=await api('POST','/api/workbench/refresh/'+card);
    if(!r.ok){alert(r.error||'刷新失败');return}
    await renderDashboard();
  }catch(e){alert('刷新失败：'+(e.message||e));}
  finally{if(button&&document.body.contains(button)){button.disabled=false;button.textContent=original;button.style.cursor=''} }
}
async function refreshWorkbenchPlaybackViews(button){
  const original=button?.textContent||'🔄 刷新播放量';
  if(button){button.disabled=true;button.textContent='⏳ 查询中…';button.style.cursor='wait'}
  try{
    const r=await api('POST','/api/workbench/playback/refresh-views');
    if(!r.ok){alert(r.error||'刷新播放量失败');return}
    await renderDashboard();
  }catch(e){alert('刷新播放量失败：'+(e.message||e));}
  finally{if(button&&document.body.contains(button)){button.disabled=false;button.textContent=original;button.style.cursor=''} }
}
async function showWorkbenchActivityLog(){
  if(_workbenchLogTimer) clearTimeout(_workbenchLogTimer);
  const m=document.getElementById('gameModal');
  m.innerHTML=`<div class="modal" style="max-width:900px;width:calc(100vw - 32px)">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px"><h2>📋 Biliac 活动分析日志</h2><button class="btn btn-sm" onclick="closeGameModal()">关闭</button></div>
    <div id="workbenchLogMeta" class="text-muted" style="margin:8px 0;font-size:12px">读取中…</div>
    <pre id="workbenchLogText" style="max-height:60vh;overflow:auto;background:#101828;color:#d0d5dd;border-radius:8px;padding:12px;font:12px/1.55 SFMono-Regular,Menlo,monospace;white-space:pre-wrap">读取中…</pre>
  </div>`;
  m.classList.add('open');
  const update=async()=>{
    const d=await api('GET','/api/workbench/activity-log');
    const meta=document.getElementById('workbenchLogMeta');
    const text=document.getElementById('workbenchLogText');
    if(!meta||!text)return;
    meta.textContent=`状态：${d.status||'-'}  阶段：${d.phase||'-'}  开始：${d.started_at||'-'}${d.error?'  错误：'+d.error:''}`;
    text.textContent=(d.lines||[]).join('')||d.summary||'暂无日志';
    text.scrollTop=text.scrollHeight;
    if(d.status==='running')_workbenchLogTimer=setTimeout(update,5000);
  };
  update();
}
function showWorkbenchNewActivityNames(){
  const names=_workbenchTodayNewNames||[];
  const count=Number(document.querySelector('.wb-activity-number.accent')?.textContent||names.length||0);
  const list=names.length
    ? '<ol style="line-height:1.8;padding-left:24px">'+names.map(name=>'<li>'+_agentText(name)+'</li>').join('')+'</ol>'
    : '<div class="text-muted">'+(count?'该批次产生于名称明细记录上线前，暂无可用名称。':'今日暂无新增活动。')+'</div>';
  const missing=count>names.length ? `<div class="text-muted" style="margin-top:8px">另有 ${count-names.length} 个活动暂无名称记录。</div>` : '';
  const m=document.getElementById('gameModal');
  m.innerHTML='<div class="modal" style="max-width:620px;width:calc(100vw - 32px)">'+
    '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px"><h2>本日新增活动（'+count+'）</h2><button class="btn btn-sm" onclick="closeGameModal()">关闭</button></div>'+
    '<div style="max-height:60vh;overflow:auto;margin-top:10px">'+list+missing+'</div>'+
    '</div>';
  m.classList.add('open');
}
function showWorkbenchActivityDetails(kind){
  const titles={new_postings:'新增投稿活动',expired_live:'过期活动',pending_analysis:'待分析活动'};
  const names=kind==='pending_analysis' ? _workbenchPendingNames : (_workbenchActivityDetails[kind]||[]);
  const m=document.getElementById('gameModal');
  m.innerHTML='<div class="modal" style="max-width:620px;width:calc(100vw - 32px)">'+
    '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px"><h2>'+titles[kind]+'（'+names.length+'）</h2><button class="btn btn-sm" onclick="closeGameModal()">关闭</button></div>'+
    '<div style="max-height:60vh;overflow:auto;margin-top:10px">'+
    (names.length ? '<ol style="line-height:1.8;padding-left:24px">'+names.map(name=>'<li>'+_agentText(name)+'</li>').join('')+'</ol>' : '<div class="text-muted">暂无明细</div>')+
    '</div></div>';
  m.classList.add('open');
}
async function confirmWorkbenchActivities(){
  const r=await api('POST','/api/workbench/activities/confirm',{});
  if(!r.ok){alert(r.error||'确认失败');return}
  alert(`已确认并同步 ${r.confirmed_count||0} 个新增投稿活动`);
  await renderDashboard();
}
async function confirmWorkbenchPlayback(){
  const r=await api('POST','/api/workbench/playback/confirm',{videos:_workbenchPlaybackItems});
  if(!r.ok){alert(r.error||'加入刷播失败');return}
  alert(`已加入 ${r.added||0} 条刷播任务`);
  await renderDashboard();
}

function renderRecentRaw(list){
  if(!list||!list.length)return'<span class="text-muted">暂无</span>';
  return list.map(v=>`<div style="padding:4px 0;font-size:13px"><a href="javascript:void(0)" class="video-link" data-path="${v.file_path}">${v.file_name}</a> ${badge(v.status,v.status)}</div>`).join('');
}
async function showPendingUploadDetail(){
  const r=await api('GET','/api/stats/pending-upload');
  const rows=(r.items||[]).map(i=>`<tr><td>${i.game}</td><td style="text-align:right;font-weight:600">${i.count}</td></tr>`).join('');
  const m=document.getElementById('gameModal');
  m.innerHTML=`
    <div class="modal" style="max-width:420px">
      <h2>📤 待上传明细</h2>
      <p class="text-muted" style="margin:0 0 10px">按游戏统计（共 ${r.total} 个未定时稿件）</p>
      <table>
        <thead><tr><th>游戏</th><th style="text-align:right">数量</th></tr></thead>
        <tbody>${rows||'<tr><td colspan="2" class="text-muted">暂无</td></tr>'}</tbody>
      </table>
      <div style="margin-top:16px;text-align:right">
        <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
      </div>
    </div>
  `;
  m.classList.add('open');
}

function renderRecentPub(list){
  if(!list||!list.length)return'<span class="text-muted">暂无</span>';
  return list.map(v=>`<div style="padding:4px 0;font-size:13px"><a href="javascript:void(0)" class="video-link" data-path="${v.file_path}">${v.upload_result?.title||v.full_name||v.file_name}</a> ${badge(v.status,v.status)}</div>`).join('');
}

// ── Raw Videos ──
let _pollRawTimer = null;
let _processingId = null;
let _processingPoll = null;

async function renderRawVideos(){
  const d=await api('GET','/api/raw-videos');
  const games=await api('GET','/api/game-types');
  const gameNames=Object.keys(games);
  const hasProcessing = d.some(v=>v.status==='processing');
  render(`
    <div class="page-title">待剪辑视频</div>
    <div class="mb-12 flex">
      <button class="btn btn-primary" onclick="scanAndRefresh()">📂 扫描新视频</button>
    </div>
    <div id="scanResult" class="mb-12"></div>
    <div class="card">
      <table>
        <thead><tr><th>文件名</th><th>游戏</th><th>大小</th><th>发现时间</th><th>状态</th><th>操作</th></tr></thead>
        <tbody>
          ${d.map(v=>`<tr>
            <td><a href="javascript:void(0)" class="video-link" data-path="${v.file_path}">${v.file_name}</a></td>
            <td>${v.game_type||'-'}</td>
            <td>${fmtSize(v.file_size)}</td>
            <td>${fmtDate(v.discovered_at)}</td>
            <td>${badge(v.status,v.status)}</td>
            <td>
              ${v.status==='pending'?
                `<button class="btn btn-success btn-sm" onclick="processVideo('${v.id}')">✂️ 剪辑</button>`
              :v.status==='processing'?
                `<button class="btn btn-primary btn-sm" onclick="showLog('${v.id}')">📋 查看日志</button> <button class="btn btn-danger btn-sm" onclick="resetProcessingVideo('${v.id}')">🔄 重置</button>`
              :v.status==='done'?
                `<span class="text-muted">已完成</span> <button class="btn btn-sm" style="background:#eee" onclick="showLog('${v.id}')">📋 日志</button> <button class="btn btn-danger btn-sm" onclick="showReclipDialog('${v.id}')">🔄 重新剪辑</button>`
              :v.status==='failed'?
                `<span class="badge badge-failed">失败</span> <button class="btn btn-sm" style="background:#eee" onclick="showLog('${v.id}')">📋 日志</button> <button class="btn btn-danger btn-sm" onclick="resetProcessingVideo('${v.id}')">🔄 重置</button>`
              :''}
              <button class="btn btn-primary btn-sm" onclick="showBindGame('${v.id}','${(v.game_type||'').replace(/'/g,"\\'")}')">🎮 绑定游戏</button>
              <button class="btn btn-danger btn-sm" onclick="deleteRawVideo('${v.id}','${(v.file_name||'').replace(/'/g,"\\'")}')">🗑️ 删除</button>
            </td>
          </tr>`).join('')}
        </tbody>
      </table>
      ${d.length===0?'<div class="text-muted" style="padding:12px 0">没有视频，点击扫描按钮发现新视频</div>':''}
    </div>
    <div id="processLog" class="log-box"></div>
  `);

  // Auto-refresh if processing (but not during active processing by user)
  if(_pollRawTimer) clearTimeout(_pollRawTimer);
  if(hasProcessing && !_processingId){
    _pollRawTimer = setTimeout(()=>renderRawVideos(), 3000);
  }
}

// ── Bind Game Modal ──
function showBindGame(videoId, currentGame){
  api('GET','/api/game-types').then(games=>{
    const gameNames=Object.keys(games);
    const m=document.getElementById('gameModal');
    m.innerHTML=`
      <div class="modal">
        <h2>🎮 绑定游戏</h2>
        <div class="field">
          <label>游戏类型</label>
          ${gamePickerHTML('bindGameType', gameNames, currentGame, {emptyLabel:'-- 选择游戏 --', placeholder:'输入游戏名搜索'})}
        </div>
        <div class="field">
          <label>自定义标题（可选）</label>
          <input id="bindGameTitle" placeholder="留空则使用文件名">
        </div>
        <div class="flex" style="margin-top:16px">
          <button class="btn btn-primary" onclick="doBindGame('${videoId}')">保存</button>
          <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
        </div>
      </div>
    `;
    m.classList.add('open');
  });
}

async function doBindGame(videoId){
  const gameType=document.getElementById('bindGameType').value;
  const title=document.getElementById('bindGameTitle').value.trim();
  if(!gameType){alert('请选择游戏类型');return}
  const r=await api('POST','/api/raw-video/'+videoId+'/bind',{game_type:gameType,title:title});
  if(r.ok){
    closeGameModal();
    renderRawVideos();
  }else{
    alert('绑定失败：'+r.error);
  }
}

async function showLog(id){
  const raw=await api('GET','/api/task-log/'+id);
  const m=document.getElementById('gameModal');
  m.innerHTML=`
    <div class="modal" style="max-width:700px">
      <h2>处理日志</h2>
      <div class="log-box" style="display:block;max-height:400px">${(raw.log||'(无日志)').replace(/</g,'&lt;')}</div>
      <div class="flex" style="margin-top:12px">
        <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
        <button class="btn btn-primary" onclick="showLog('${id}')">刷新</button>
      </div>
    </div>
  `;
  m.classList.add('open');
}

// ── Segments ──
let _segFilterGame='';
async function renderSegments(){
  const d=await api('GET','/api/segments');
  const games=await api('GET','/api/game-types');
  window._segData=d;
  render(`
    ${workspaceTabs([['/segments','待发布','segments'],['/segments?tab=import-edited','导入已剪辑','import-edited'],['/segments?tab=published','已发布','published']],'segments')}
    <div class="page-title">待发布片段</div>
    <div class="card">
      <div style="margin-bottom:12px;display:flex;align-items:center;gap:8px">
        <label style="font-size:13px;color:#666">按游戏筛选：</label>
        <div style="width:180px">${gamePickerHTML('gf', Object.keys(games), _segFilterGame, {emptyLabel:'全部游戏', callback:'onSegmentFilterGamePickerChange', placeholder:'筛选游戏'})}</div>
        ${_segFilterGame?`<span style="font-size:12px;color:#999">已筛选：${_segFilterGame}</span>`:''}
      </div>
      <div id="stc">${segTbl(d,_segFilterGame)}</div>
    </div>
  `);
}
function segTbl(d,g){
  if(g)d=d.filter(v=>v.game_type===g);
  d=[...d].sort((a,b)=>(b.scheduled_at||"").localeCompare(a.scheduled_at||""));
  return`<table>
    <thead><tr><th>片段</th><th>来源</th><th>时长</th><th>大小</th><th>游戏</th><th>编号</th><th>标题</th><th>全名</th><th>状态</th><th>操作</th></tr></thead>
    <tbody>
      ${d.map(v=>`<tr>
        <td style="max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${v.file_name}"><a href="javascript:void(0)" class="video-link" data-path="${v.file_path}">${v.file_name}</a></td>
        <td style="max-width:100px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${v.raw_video_name||'-'}">${v.raw_video_name||'-'}</td>
        <td>${fmtDur(v.duration)}</td>
        <td>${fmtSize(v.file_size)}</td>
        <td>${v.game_type||'-'}</td>
        <td>${v.number||'-'}</td>
        <td style="max-width:120px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${v.title||'-'}">${v.title||'-'}</td>
        <td style="max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${(v.status==='uploaded'&&v.upload_result&&v.upload_result.title)||v.full_name||'-'}">${(v.status==='uploaded'&&v.upload_result&&v.upload_result.title)||v.full_name||'-'}</td>
        <td>${badge(v.status,v.status)}${v.scheduled_at?`<br><span class="badge badge-scheduled">⏰ ${fmtDate(v.scheduled_at)}</span>`:''}</td>
        <td>
          ${v.status==='draft'||v.status==='ready'?`<button class="btn btn-primary btn-sm" onclick="editSegment('${v.id}')">✏️ 编辑</button>`:''}
          ${v.status==='ready'&&!v.scheduled_at?`<button class="btn btn-success btn-sm" onclick="showUpload('${v.id}')">📤 上传</button>`:''}
          ${v.status==='ready'&&v.scheduled_at?`<span class="text-muted">⏰ 等待定时</span>`:''}
          ${v.status==='draft'?`<button class="btn btn-success btn-sm" onclick="showUpload('${v.id}')">📤 上传</button>`:''}
          ${v.status==='uploaded'?`<span class="text-muted">已发布</span>`:''}
          ${v.status==='uploading'?'上传中…':''}
        </td>
      </tr>`).join('')}
    </tbody>
  </table>
  ${d.length===0?'<div class="text-muted" style="padding:12px 0">暂无片段，请先剪辑视频</div>':''}`;
}
function renderSegTbl(){
  const g=document.getElementById('gf').value;
  _segFilterGame=g;
  document.getElementById('stc').innerHTML=segTbl(window._segData,g);
}

// ── Published ──
async function renderPublished(){
  const d=await api('GET','/api/published');
  render(`
    ${workspaceTabs([['/segments','待发布','segments'],['/segments?tab=import-edited','导入已剪辑','import-edited'],['/segments?tab=published','已发布','published']],'published')}
    <div class="page-title">已发布</div>
    <div class="card">
      <table>
        <thead><tr><th>全名</th><th>文件</th><th>游戏</th><th>编号</th><th>发布时间</th><th>BVID</th><th>操作</th></tr></thead>
        <tbody>
          ${d.map(v=>`<tr>
            <td><a href="javascript:void(0)" class="video-link" data-path="${v.file_path}">${(v.upload_result&&v.upload_result.title)||v.full_name||v.file_name}</a></td>
            <td style="max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${v.file_name}"><a href="javascript:void(0)" class="video-link" data-path="${v.file_path}">${v.file_name}</a></td>
            <td>${v.game_type||'-'}</td>
            <td>${v.number||'-'}</td>
            <td>${v.upload_result?fmtDate(v.upload_result.uploaded_at):'-'}</td>
            <td>${v.upload_result&&v.upload_result.bvid?`<a href="https://www.bilibili.com/video/${v.upload_result.bvid}" target="_blank">${v.upload_result.bvid}</a>`:'-'}</td>
            <td><button class="btn btn-primary btn-sm" onclick="reEditPublished('${v.id}')">🔄 重新编辑</button></td>
          </tr>`).join('')}
        </tbody>
      </table>
      ${d.length===0?'<div class="text-muted" style="padding:12px 0">暂无已发布的视频</div>':''}
    </div>
  `);
}

let _archiveTimer = null;
async function renderArchive(){
  render(`
    <div class="page-title">📦 视频归档</div>
    <div class="card">
      <div class="flex" style="align-items:center">
        <button class="btn btn-primary" onclick="archiveScan()">🔍 扫描已发布视频</button>
        <button class="btn btn-success" onclick="archiveStart()">▶️ 开始归档</button>
        <button class="btn btn-danger" onclick="archivePause()">⏸ 暂停</button>
        <span class="text-muted" id="archiveRoot"></span>
      </div>
      <div id="archiveMsg" class="mt-12"></div>
    </div>
    <div class="stats" id="archiveStats"></div>
    <div class="card"><div id="archiveTable"><span class="loading"></span> 加载中…</div></div>
    <div class="card"><h2>归档日志</h2><div id="archiveLog" class="log-box" style="display:block;max-height:260px">加载中…</div></div>
  `);
  await refreshArchive();
  if(_archiveTimer) clearInterval(_archiveTimer);
  _archiveTimer=setInterval(refreshArchive,2000);
}
async function refreshArchive(){
  const d=await api('GET','/api/archive/status');
  if(!d.ok)return;
  const c=d.counts||{};
  const root=document.getElementById('archiveRoot'); if(root)root.textContent='目标：'+d.root;
  const stats=document.getElementById('archiveStats');
  if(stats)stats.innerHTML=['pending','copying','archived','failed','paused'].map((s,i)=>`<div class="stat-card"><div class="num">${c[s]||0}</div><div class="label">${['待归档','归档中','已归档','失败','已暂停'][i]}</div></div>`).join('');
  const table=document.getElementById('archiveTable'); if(!table)return;
  const jobs=d.jobs||[];
  table.innerHTML=`<table><thead><tr><th>游戏</th><th>视频</th><th>目标位置</th><th>状态</th><th>进度</th><th>错误</th><th>操作</th></tr></thead><tbody>${jobs.map(j=>{
    const pct=j.size?Math.min(100,Math.floor((j.copied_bytes||0)*100/j.size)):0;
    const label={pending:'待归档',copying:'复制中',archived:'已完成',failed:'失败',paused:'已暂停'}[j.status]||j.status;
    return `<tr><td>${j.game_type||'-'}</td><td title="${j.title||''}" style="max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${j.title||j.file_name}</td><td style="max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${j.target_path||''}">${j.target_path||'-'}</td><td>${badge(label,j.status==='archived'?'done':j.status)}</td><td style="min-width:140px">${pct}%<div class="queue-progress-track"><div class="queue-progress-bar" style="width:${pct}%"></div></div></td><td class="text-muted">${j.error||''}</td><td>${j.status==='failed'?`<button class="btn btn-primary btn-sm" onclick="archiveRetry('${j.segment_id}')">重试</button>`:''}</td></tr>`;
  }).join('')}</tbody></table>${jobs.length?'':'<div class="text-muted" style="padding:12px 0">请先扫描已发布视频</div>'}`;
  const log=await api('GET','/api/archive/log');
  const logEl=document.getElementById('archiveLog');
  if(logEl) logEl.textContent=log.log||'暂无归档日志';
}
async function archiveScan(){
  const r=await api('POST','/api/archive/scan');
  const el=document.getElementById('archiveMsg'); if(el)el.innerHTML=r.ok?`<div class="msg msg-success">扫描完成，新增 ${r.added||0} 个待归档视频</div>`:`<div class="msg msg-error">扫描失败：${r.error}</div>`;
  refreshArchive();
}
async function archiveStart(){
  const r=await api('POST','/api/archive/start');
  const el=document.getElementById('archiveMsg'); if(el)el.innerHTML=r.ok?`<div class="msg msg-info">归档任务已启动；Windows 离线时会自动暂停</div>`:`<div class="msg msg-error">无法启动：${r.error}</div>`;
  refreshArchive();
}
async function archivePause(){
  const r=await api('POST','/api/archive/pause');
  const el=document.getElementById('archiveMsg'); if(el)el.innerHTML=`<div class="msg msg-info">${r.ok?'已请求暂停归档':r.error}</div>`;
}
async function archiveRetry(id){ await api('POST','/api/archive/retry/'+id); refreshArchive(); }

async function reEditPublished(id){
  if(!confirm('确认重新编辑？该视频将回到待发布状态，可以修改发布信息后重新上传。')) return;
  const r=await api('POST','/api/published/'+id+'/re-edit');
  if(r.ok){
    location.href='/segments';
  }else{
    alert('操作失败：'+r.error);
  }
}

// ── Game Types ──
async function renderGameTypes(){
  const d=await api('GET','/api/game-types');
  const list=Object.entries(d).map(([name,info])=>({name,...info}));
  render(`
    <div class="page-title">游戏类型管理</div>
    <div class="card">
      <div class="mb-12">
        <button class="btn btn-primary" onclick="showAddGame()">+ 添加游戏</button>
      </div>
      <table>
        <thead><tr><th>游戏名称</th><th>平台</th><th>简介</th><th>推荐 Tag</th><th>当前编号</th><th>操作</th></tr></thead>
        <tbody>
          ${list.map(g=>`<tr>
            <td><strong>${_escapeHtml(g.name)}</strong></td>
            <td>${_escapeHtml(g.platform||'待确认')}</td>
            <td style="max-width:320px;color:#667085">${_escapeHtml(g.description||'-')}</td>
            <td><div class="tag-list">${(g.default_tags||[]).map(t=>`<span class="tag">${_escapeHtml(t)}</span>`).join('')}</div></td>
            <td>${g.last_number}</td>
            <td><button class="btn btn-primary btn-sm" onclick="editGame('${g.name}')">编辑</button></td>
          </tr>`).join('')}
        </tbody>
      </table>
      ${list.length===0?'<div class="text-muted" style="padding:12px 0">暂无游戏类型</div>':''}
    </div>
  `);
}

function _gameMetadataFieldsHTML(prefix, info={}){
  const platform=String(info.platform||'待确认');
  const platformOptions=['端游','手游','端游/手游','待确认'].map(value=>
    `<option value="${value}" ${platform===value?'selected':''}>${value}</option>`
  ).join('');
  return `
    <div class="field"><label>游戏名称</label><input id="${prefix}Name" placeholder="如 明日方舟" value="${_escapeHtml(info.name||'')}"></div>
    <div class="field">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:3px">
        <label style="margin:0">平台 / 简介 / 推荐 Tag</label>
        <button class="btn btn-sm" id="${prefix}AnalyzeBtn" type="button" style="background:#e8f4fd;color:#005c8a" onclick="analyzeGameForm('${prefix}')">✨ AI 分析</button>
      </div>
      <div id="${prefix}Status" class="text-muted" style="font-size:12px;margin-bottom:8px">填写游戏名称后点击 AI 分析，自动生成平台、简介和最多 6 个推荐 Tag。</div>
    </div>
    <div class="field"><label>平台</label><select id="${prefix}Platform">${platformOptions}</select></div>
    <div class="field"><label>游戏简介</label><textarea id="${prefix}Description" placeholder="AI 分析后自动填写，也可以手动修改">${_escapeHtml(info.description||'')}</textarea></div>
    <div class="field"><label>推荐 Tag（英文逗号分隔，最多 6 个）</label><input id="${prefix}Tags" placeholder="游戏中文名,EnglishName,玩法机制,风格特征" value="${_escapeHtml((info.default_tags||[]).join(','))}"></div>
    <div class="field"><label>起始编号</label><input id="${prefix}Number" type="number" value="${Number(info.last_number||0)}"></div>`;
}

async function analyzeGameForm(prefix){
  const name=(document.getElementById(prefix+'Name')?.value||'').trim();
  const status=document.getElementById(prefix+'Status');
  const button=document.getElementById(prefix+'AnalyzeBtn');
  if(!name){alert('请先填写游戏名称');return}
  if(button){button.disabled=true;button.textContent='⏳ 分析中…'}
  if(status)status.textContent='正在联网搜索并让 LLM 核验游戏平台、简介和推荐 Tag…';
  try{
    const r=await api('POST','/api/game-types/analyze',{name});
    if(!r.ok)throw new Error(r.error||'分析失败');
    const platform=document.getElementById(prefix+'Platform');
    if(platform && ['端游','手游','端游/手游','待确认'].includes(r.platform))platform.value=r.platform;
    const description=document.getElementById(prefix+'Description');
    if(description)description.value=r.description||'';
    const tags=document.getElementById(prefix+'Tags');
    if(tags)tags.value=(r.tags||[]).join(',');
    const sourceCount=Array.isArray(r.sources)?r.sources.length:0;
    if(status)status.innerHTML=`<span style="color:#087443">AI 分析完成：已联网检索 ${sourceCount} 个来源，平台、简介和推荐 Tag 已自动填写，请核对后保存。</span>`;
  }catch(e){
    if(status)status.innerHTML='<span style="color:#b42318">分析失败：'+_escapeHtml(e.message||e)+'</span>';
  }finally{
    if(button){button.disabled=false;button.textContent='✨ AI 分析'}
  }
}

function showAddGame(){
  const m=document.getElementById('gameModal');
  m.innerHTML=`
    <div class="modal">
      <h2>添加游戏</h2>
      ${_gameMetadataFieldsHTML('game')}
      <div class="flex" style="margin-top:16px">
        <button class="btn btn-primary" onclick="saveGame()">保存游戏</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
      </div>
    </div>
  `;
  m.classList.add('open');
}

function editGame(name){
  api('GET','/api/game-types').then(d=>{
    const info=d[name];
    const m=document.getElementById('gameModal');
    m.innerHTML=`
      <div class="modal">
        <h2>编辑游戏</h2>
        ${_gameMetadataFieldsHTML('game',{...info,name})}
        <div class="flex" style="margin-top:16px">
          <button class="btn btn-primary" onclick="saveGame('${name}')">保存</button>
          <button class="btn btn-danger" onclick="deleteGame('${name}')">删除</button>
          <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
        </div>
      </div>
    `;
    m.classList.add('open');
  });
}

function closeGameModal(){
  if(_workbenchLogTimer) clearTimeout(_workbenchLogTimer);
  _workbenchLogTimer=null;
  const m=document.getElementById('gameModal');
  m.querySelectorAll('video').forEach(v=>v.pause());
  m.classList.remove('open');
}

async function saveGame(oldName){
  const name=document.getElementById('gameName').value.trim();
  const tags=document.getElementById('gameTags').value.split(',').map(s=>s.trim()).filter(Boolean);
  const number=parseInt(document.getElementById('gameNumber').value)||0;
  const platform=document.getElementById('gamePlatform').value||'待确认';
  const description=(document.getElementById('gameDescription').value||'').trim();
  if(!name){alert('请输入游戏名称');return}
  const r=await api('POST','/api/game-types',{old_name:oldName||'',name,tags,last_number:number,platform,description});
  if(!r.ok){alert(r.error||'保存失败');return}
  closeGameModal();
  renderGameTypes();
}

async function deleteGame(name){
  if(!confirm('确认删除游戏类型「'+name+'」？'))return;
  await api('DELETE','/api/game-types',{name});
  closeGameModal();
  renderGameTypes();
}

// ── Settings ──
async function renderSettings(){
  const cfg=await api('GET','/api/config');
  const globalTags=await api('GET','/api/global-tags');
  render(`
    <div class="page-title">设置</div>
    <div class="card">
      <h2>路径配置</h2>
      <div class="field"><label>待剪辑目录</label><input id="watchDir" value="${cfg.watch_dir}"></div>
      <div class="field"><label>已剪辑输出目录</label><input id="outputDir" value="${cfg.output_dir}"></div>
      <div class="field"><label>已发布视频归档目录</label><input id="archiveDir" value="${cfg.archive_dir||''}" placeholder="例如 /Volumes/video/游戏记录"></div>
      <div class="field"><label>本地缓存目录 (SSD)</label><input id="localWorkDir" value="${cfg.local_work_dir}"></div>
      <div class="field"><label>B站下载目录</label><input id="downloadDir" value="${cfg.download_dir}" placeholder="~/Downloads/Bilibili"></div>
    </div>
    <div class="card">
      <h2>剪辑默认参数</h2>
      <div class="row">
        <div class="field"><label>分段时长 (秒)</label><input id="segDur" type="number" value="${cfg.trim_defaults.segment_duration}"></div>
        <div class="field"><label>静帧阈值 (秒)</label><input id="freezeDur" type="number" value="${cfg.trim_defaults.freeze_duration}"></div>
      </div>
      <div class="row">
        <div class="field"><label>黑屏阈值 (秒)</label><input id="blackDur" type="number" value="${cfg.trim_defaults.black_duration}"></div>
        <div class="field"><label>白屏阈值 (秒)</label><input id="whiteDur" type="number" value="${cfg.trim_defaults.white_duration}"></div>
      </div>
      <div class="row">
        <div class="field"><label>低动态阈值 (秒)</label><input id="lowMotionDur" type="number" value="${cfg.trim_defaults.low_motion_duration}"></div>
        <div class="field"><label>低动态噪声</label><input id="lowMotionNoise" type="number" step="0.001" value="${cfg.trim_defaults.low_motion_noise}"></div>
      </div>
      <div class="field"><label>FFmpeg 路径</label><input id="ffmpegPath" value="${cfg.trim_defaults.ffmpeg_path}"></div>
      <button class="btn btn-primary" onclick="saveSettings()">保存设置</button>
      <div id="settingsResult" class="mt-12"></div>
    </div>
    <div class="card">
      <h2>发布时间配置</h2>
      <div class="field"><label>发布时间间隔 (小时)</label><input id="scheduleIntervalHours" type="number" value="${cfg.schedule_interval_hours}" min="1" max="24"></div>
      <button class="btn btn-primary" onclick="saveSettings()">保存设置</button>
      <div id="scheduleResult" class="mt-12"></div>
    </div>
    <div class="card">
      <h2>全局默认标签</h2>
      <p class="text-muted" style="margin-bottom:8px">所有视频发布时自动附加这些标签</p>
      <div class="field"><label>标签（英文逗号分隔）</label><input id="globalTags" value="${(globalTags||[]).join(',')}"></div>
      <button class="btn btn-primary" onclick="saveGlobalTags()">保存全局标签</button>
      <div id="globalTagsResult" class="mt-12"></div>
    </div>
  `);
}

async function saveSettings(){
  const body={
    watch_dir: document.getElementById('watchDir').value.trim(),
    output_dir: document.getElementById('outputDir').value.trim(),
    archive_dir: document.getElementById('archiveDir').value.trim(),
    local_work_dir: document.getElementById('localWorkDir').value.trim(),
    download_dir: document.getElementById('downloadDir').value.trim(),
    schedule_interval_hours: parseInt(document.getElementById('scheduleIntervalHours').value)||3,
    trim_defaults:{
      segment_duration: parseFloat(document.getElementById('segDur').value)||180,
      freeze_duration: parseFloat(document.getElementById('freezeDur').value)||5,
      black_duration: parseFloat(document.getElementById('blackDur').value)||3,
      white_duration: parseFloat(document.getElementById('whiteDur').value)||3,
      low_motion_duration: parseFloat(document.getElementById('lowMotionDur').value)||5,
      low_motion_noise: parseFloat(document.getElementById('lowMotionNoise').value)||0.01,
      ffmpeg_path: document.getElementById('ffmpegPath').value.trim()||'ffmpeg',
    }
  };
  const r=await api('POST','/api/config',body);
  document.getElementById('settingsResult').innerHTML=r.ok?`<div class="msg msg-success">设置已保存</div>`:`<div class="msg msg-error">保存失败</div>`;
}

async function saveGlobalTags(){
  const tags=document.getElementById('globalTags').value.split(',').map(s=>s.trim()).filter(Boolean);
  const r=await api('POST','/api/global-tags',{tags});
  document.getElementById('globalTagsResult').innerHTML=r.ok?`<div class="msg msg-success">全局标签已保存</div>`:`<div class="msg msg-error">保存失败</div>`;
}

// ── Video Player ──

function playVideo(path){
  const m=document.getElementById('gameModal');
  m.innerHTML=`
    <div class="modal" style="max-width:800px;width:90%">
      <video controls autoplay style="width:100%;max-height:70vh;border-radius:4px;background:#000">
        <source src="/api/video/play?path=${encodeURIComponent(path)}">
      </video>
      <div style="margin-top:12px;text-align:right">
        <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
      </div>
    </div>
  `;
  m.classList.add('open');
}

// Delegated click for all video-link elements
document.addEventListener('click',function(e){
  var el=e.target.closest('.video-link');
  if(el&&el.dataset.path){
    e.preventDefault();
    playVideo(el.dataset.path);
  }
});

// ── Actions ──

async function scanAndRefresh(){
  const r=await api('POST','/api/scan');
  const el=document.getElementById('scanResult');
  if(r.new&&r.new.length){
    el.innerHTML=`<div class="msg msg-success">发现 ${r.new.length} 个新视频：${r.new.map(v=>v.file_name).join('、')}</div>`;
  }else{
    el.innerHTML=`<div class="msg msg-info">没有新视频</div>`;
  }
  route();
}

async function processVideo(id){
  // Check if video has a game binding first
  const videoInfo=await api('GET','/api/raw-video/'+id);
  if(!videoInfo.game_type){
    // No game bound — ask user to choose one first
    const games=await api('GET','/api/game-types');
    const gameNames=Object.keys(games);
    if(gameNames.length===0){
      alert('请先在「游戏管理」中添加游戏类型后再剪辑');
      return;
    }
    const cfg = await api('GET','/api/config');
    const defaultDur = cfg.trim_defaults ? cfg.trim_defaults.segment_duration : 180;
    const m=document.getElementById('gameModal');
    m.innerHTML=`
      <div class="modal">
        <h2>🎮 请先绑定游戏</h2>
        <p class="text-muted" style="margin-bottom:12px">该视频未绑定游戏，剪辑后将自动继承游戏信息</p>
        <div class="field">
          <label>游戏类型</label>
          ${gamePickerHTML('bindGameType', gameNames, '', {allowEmpty:false, placeholder:'输入游戏名搜索'})}
        </div>
        <div class="field">
          <label>自定义标题（可选）</label>
          <input id="bindGameTitle" placeholder="留空则使用文件名">
        </div>
        <div class="field">
          <label>分段时长（秒）</label>
          <input id="bindSegDur" type="number" value="${defaultDur}">
        </div>
        <div class="flex" style="margin-top:16px">
          <button class="btn btn-success" onclick="bindAndProcess('${id}')">绑定并剪辑</button>
          <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
        </div>
      </div>
    `;
    m.classList.add('open');
    return;
  }

  // Video has game bound — show segment duration dialog
  const cfg = await api('GET','/api/config');
  const defaultDur = cfg.trim_defaults ? cfg.trim_defaults.segment_duration : 180;
  const m=document.getElementById('gameModal');
  m.innerHTML=`
    <div class="modal">
      <h2>✂️ 剪辑分段</h2>
      <p class="text-muted" style="margin-bottom:12px">设置分段参数后开始剪辑</p>
      <div class="field">
        <label>分段时长（秒）</label>
        <input id="processSegDur" type="number" value="${defaultDur}">
      </div>
      <div class="flex" style="margin-top:16px">
        <button class="btn btn-success" onclick="doProcessWithDuration('${id}')">开始剪辑</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
      </div>
    </div>
  `;
  m.classList.add('open');
}

async function doProcessWithDuration(id){
  const dur = parseFloat(document.getElementById('processSegDur').value) || 180;
  // Save segment_duration to the raw video via bind API (which supports segment_duration field)
  const r = await api('POST','/api/raw-video/'+id+'/bind',{segment_duration:dur});
  if(!r.ok){
    // If no game_type passed, bind might consider it invalid — try direct save via config
    // fallback: just continue with default
  }
  closeGameModal();
  _doProcess(id);
}

async function _doProcess(id){
  _processingId = id;
  const m=document.getElementById('gameModal');
  m.innerHTML=`
    <div class="modal" style="max-width:700px">
      <h2>✂️ 正在剪辑...</h2>
      <div class="log-box" style="display:block;max-height:400px" id="processLogModal"></div>
      <div class="flex" style="margin-top:12px">
        <button class="btn" style="background:#eee" onclick="closeGameModal();_processingId=null">后台运行</button>
      </div>
    </div>
  `;
  m.classList.add('open');

  await api('POST','/api/process/'+id);
  if(_processingPoll) clearInterval(_processingPoll);
  _processingPoll = setInterval(async()=>{
    const logEl=document.getElementById('processLogModal');
    if(!logEl){clearInterval(_processingPoll);return}
    const raw=await api('GET','/api/task-log/'+id);
    logEl.textContent=raw.log||'(等待开始...)';
    logEl.scrollTop=logEl.scrollHeight;
    if(raw.status==='done'){
      clearInterval(_processingPoll);
      _processingId=null;
      logEl.textContent+='\n[✓] 处理成功！';
      setTimeout(()=>{
        closeGameModal();
        route();
      },2000);
    }else if(raw.status==='failed'){
      clearInterval(_processingPoll);
      _processingId=null;
      logEl.textContent+='\n[✗] 处理失败';
      setTimeout(()=>{
        closeGameModal();
        route();
      },2000);
    }
  },1000);
}

async function bindAndProcess(id){
  const gameType=document.getElementById('bindGameType').value;
  const title=document.getElementById('bindGameTitle').value.trim();
  const segDur = parseFloat(document.getElementById('bindSegDur').value) || 180;
  if(!gameType){alert('请选择游戏类型');return}
  const r=await api('POST','/api/raw-video/'+id+'/bind',{game_type:gameType,title:title,segment_duration:segDur});
  if(!r.ok){alert('绑定失败：'+r.error);return}
  closeGameModal();
  _doProcess(id);
}

// ── Reclip Dialog ──
let _reclipId = null;

async function showReclipDialog(id){
  // Get current config for default segment duration
  const cfg = await api('GET','/api/config');
  const defaultDur = cfg.trim_defaults ? cfg.trim_defaults.segment_duration : 180;
  _reclipId = id;
  const m = document.getElementById('gameModal');
  m.innerHTML = `
    <div class="modal">
      <h2>🔄 重新剪辑</h2>
      <p class="text-muted" style="margin-bottom:12px">该操作将：</p>
      <ul class="text-muted" style="margin-bottom:16px;padding-left:20px;font-size:12px;line-height:1.8">
        <li>重置视频状态为「待剪辑」</li>
        <li>删除所有已生成的片段</li>
        <li>删除处理日志</li>
        <li>删除本地缓存</li>
      </ul>
      <div class="row">
        <div class="field">
          <label>分段时长（秒）</label>
          <input id="reclipDur" type="number" value="${defaultDur}">
        </div>
        <div class="field">
          <label>视频序号（必填）</label>
          <input id="reclipNumber" type="number" placeholder="如 1" min="1">
        </div>
      </div>
      <div class="flex" style="margin-top:16px">
        <button class="btn btn-danger" onclick="doReclip()">确认重置</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
      </div>
    </div>
  `;
  m.classList.add('open');
}

async function doReclip(){
  const dur = parseFloat(document.getElementById('reclipDur').value) || 180;
  const num = parseInt(document.getElementById('reclipNumber').value);
  if(!num || num < 1){
    alert('请输入有效的视频序号（大于0）');
    return;
  }
  if(!confirm('确认重新剪辑？此操作不可撤销！')) return;
  const r = await api('POST','/api/raw-video/'+_reclipId+'/reset',{
    segment_duration: dur,
    video_number: num
  });
  if(r.ok){
    closeGameModal();
    route();
  }else{
    alert('重置失败：'+r.error);
  }
}

// ── Custom Combobox ──
let _searchTimer = null;
const _selectedTopicId = {value: 0};
let _selectedTopicName = '';
let _selectedMissionId = 0;

function toggleCombo(){
  const dd = document.getElementById('segTopicDropdown');
  if(!dd) return;
  const trigger = document.getElementById('segTopicTrigger');
  if(trigger.classList.contains('disabled')) return;
  const opening = dd.style.display === 'none';
  dd.style.display = opening ? '' : 'none';
  if(opening){
    dd.querySelector('input').focus();
    dd.querySelector('input').value = '';
    searchTopics();
  }
}

async function searchTopics(q){
  const typeId = parseInt(document.getElementById('segTypeId').value);
  const keywords = (q || '').trim();
  if(!typeId && !keywords) return;
  const list = document.getElementById('segTopicOptions');
  const select = document.getElementById('segTopic');
  // show loading
  list.innerHTML = '<div class="combo-option" style="color:#999;cursor:default">搜索中…</div>';
  let topics;
  try{
    const url = '/api/topics?keywords='+encodeURIComponent(keywords)+'&type_id='+(typeId||'');
    const r = await fetch(url); // defaults to GET
    topics = await r.json();
    if(topics.error){ throw new Error(topics.error); }
  }catch(e){
    list.innerHTML = '<div class="combo-option" style="color:#999;cursor:default">加载失败</div>';
    return;
  }
  let optsHtml = '<div class="combo-option" data-value="" data-mission="" data-label="-- 不选择话题 --" onclick="selectTopic(this)">-- 不选择话题 --</div>';
  let selHtml = '<option value="">-- 不选择话题 --</option>';
  for(const t of topics){
    const sel = t.topic_id === _selectedTopicId.value;
    optsHtml += `<div class="combo-option${sel?' selected':''}" data-value="${t.topic_id}" data-mission="${t.mission_id||0}" data-label="${t.topic_name}" onclick="selectTopic(this)">${t.topic_name}</div>`;
    selHtml += `<option value="${t.topic_id}" ${sel?'selected':''}>${t.topic_name}</option>`;
  }
  list.innerHTML = optsHtml;
  select.innerHTML = selHtml;
  select.value = _selectedTopicId.value;
}

function onSearchInput(v){
  clearTimeout(_searchTimer);
  _searchTimer = setTimeout(() => searchTopics(v), 200);
}

function selectTopic(el){
  const value = el.dataset.value;
  const label = el.dataset.label || el.textContent;
  const mission = parseInt(el.dataset.mission) || 0;
  _selectedTopicId.value = parseInt(value) || 0;
  _selectedTopicName = label;
  _selectedMissionId = mission;
  const select = document.getElementById('segTopic');
  select.value = value;
  document.getElementById('segTopicText').textContent = label;
  document.getElementById('segTopicDropdown').style.display = 'none';
  document.querySelectorAll('#segTopicOptions .combo-option').forEach(o => o.classList.remove('selected'));
  el.classList.add('selected');
}

// close combo on outside click
document.addEventListener('click', function(e){
  const wrap = document.getElementById('segTopicWrap');
  if(wrap && !wrap.contains(e.target)){
    const dd = document.getElementById('segTopicDropdown');
    if(dd) dd.style.display = 'none';
  }
});

// ── Zone / Topic helpers ──
let _zoneTree = null;
let _cachedCred = null;

async function getZoneTree(){
  if(_zoneTree) return _zoneTree;
  _zoneTree = await api('GET','/api/zones');
  return _zoneTree;
}

function renderZoneOptions(zones, selectedTypeId){
  let html = '<option value="">-- 选择分区 --</option>';
  for(const zone of zones){
    html += `<option value="${zone.type_id}" ${zone.type_id===selectedTypeId?'selected':''}>${zone.name}</option>`;
  }
  return html;
}

async function onZoneChange(){
  const typeId = parseInt(document.getElementById('segTypeId').value);
  const trigger = document.getElementById('segTopicTrigger');
  const text = document.getElementById('segTopicText');
  const dd = document.getElementById('segTopicDropdown');

  if(!typeId){
    text.textContent = '-- 请先选择分区 --';
    _selectedTopicId.value = 0;
    _selectedTopicName = '';
    _selectedMissionId = 0;
    trigger.classList.add('disabled');
    if(dd) dd.style.display = 'none';
    return;
  }

  const hadTopic = _selectedTopicId.value > 0 && _selectedTopicName;
  trigger.classList.remove('disabled');
  if(dd) dd.style.display = 'none';
  if(!hadTopic){
    text.textContent = '选择活动/话题';
  }
  await searchTopics('');
}

// ── Edit Segment Modal ──
async function editSegment(id){
  const [segs, cfg]=await Promise.all([api('GET','/api/segments'), api('GET','/api/config')]);
  const seg=segs.find(s=>s.id===id);
  if(!seg)return;

  // 继承上一个片段的话题和定时时间
  const sorted=[...segs].filter(s=>s.created_at).sort((a,b)=>a.created_at.localeCompare(b.created_at));
  const idx=sorted.findIndex(s=>s.id===id);
  const prev=idx>0?sorted[idx-1]:null;
  const topicId=seg.topic_id||(prev?.topic_id||0);
  const topicName=seg.topic_name||(prev?.topic_name||'');
  const missionId=seg.mission_id||(prev?.mission_id||0);
  let scheduledAt=seg.scheduled_at||'';
  if(!scheduledAt){
    const hours=cfg.schedule_interval_hours||3;
    const pad=n=>String(n).padStart(2,'0');
    const fmt=d=>`${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
    if(prev?.scheduled_at){
      const d=new Date(prev.scheduled_at);
      d.setHours(d.getHours()+hours);
      scheduledAt=d<=new Date()?fmt(new Date(Date.now()+hours*3600000)):fmt(d);
    }else{
      scheduledAt=fmt(new Date(Date.now()+hours*3600000));
    }
  }

  const games=await api('GET','/api/game-types');
  const gameNames=Object.keys(games);
  const zones=await getZoneTree();
  const m=document.getElementById('gameModal');
  const zoneOpts=renderZoneOptions(zones, seg.type_id||1008);

  // Check if game_type was inherited from raw video
  const inheritedNote = seg.game_type ? `<div class="msg msg-info" style="font-size:12px">🎮 游戏信息来自原始视频，可手动修改</div>` : '';

  m.innerHTML=`
    <div class="modal" style="max-width:560px">
      <h2>编辑发布信息</h2>
      <div class="field">
        <label>视频封面（点击截图选择）</label>
        <div class="cover-grid" id="coverGrid"></div>
        <div style="margin-top:8px"><button class="btn btn-sm" style="background:#f0f0f0" onclick="loadScreenshots(_editSegmentId,_editCoverPath,true)">🔄 重新生成候选图</button></div>
      </div>
      <div class="row">
        <div class="field"><label>序号</label><input id="segNumber" type="number" value="${seg.number||''}"></div>
        <div class="field"><label>标题</label><input id="segTitle" value="${seg.title||''}" placeholder="如 绝杀" oninput="onSegTitleChange()"></div>
      </div>
      <div id="titleSuggestions" class="msg msg-info" style="display:none;font-size:12px;margin-top:-4px"></div>
      <div class="full-name" id="fullNamePreview">${seg.full_name||''}</div>
      <div class="field">
        <label>活动/话题</label>
        <div class="combo-wrap" id="segTopicWrap">
          <div class="combo-trigger disabled" id="segTopicTrigger" onclick="toggleCombo()">
            <span id="segTopicText">-- 请先选择分区 --</span>
            <span class="combo-arrow">▾</span>
          </div>
          <div class="combo-dropdown" id="segTopicDropdown" style="display:none">
            <div class="search"><input type="text" placeholder="搜索话题..." oninput="onSearchInput(this.value)" autocomplete="off"></div>
            <div class="combo-options" id="segTopicOptions"></div>
          </div>
          <select id="segTopic" style="display:none"></select>
        </div>
      </div>
      <div class="field">
        <label>B站分区</label>
        <select id="segTypeId" onchange="onZoneChange()">${zoneOpts}</select>
      </div>
      <div class="field">
        <label>投稿时间（选填，到点自动执行上传）</label>
        <input type="datetime-local" id="segScheduledAt" value="${scheduledAt}">
      </div>
      <div class="field">
        <label>游戏类型</label>
        ${inheritedNote}
        ${gamePickerHTML('segGameType', gameNames, seg.game_type || '', {emptyLabel:'-- 自定义 --', callback:'onSegmentGamePickerChange', placeholder:'输入游戏名搜索'})}
      </div>
      <div class="field"><label>标签（英文逗号分隔）</label><input id="segTags" value="${(seg.tags||[]).join(',')}"></div>
      <div class="modal-actions">
        <button class="btn btn-primary" onclick="saveSegment('${id}')">保存</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
      </div>
    </div>
  `;
  m.classList.add('open');
  _selectedTopicId.value = topicId;
  _selectedTopicName = topicName;
  _selectedMissionId = missionId;
  _selectedCoverIndex = -1;
  _selectedCoverPath = seg.cover_path || '';
  const topicSelect = document.getElementById('segTopic');
  topicSelect.value = topicId;
  const topicText = document.getElementById('segTopicText');
  if(topicName){
    topicText.textContent = topicName;
  }
  if(!seg.game_type&&gameNames.length) onGameChange();
  setTimeout(()=>onZoneChange(), 100);

  // Load screenshots
  _editSegmentId=id;
  _editCoverPath=seg.cover_path||'';
  loadScreenshots(id, seg.cover_path);
  // 标题只由后台队列生成；打开编辑页绝不发起新的模型请求。
  loadTitleSuggestions(seg.title_suggestions||[]);
}

let _editSegmentId='';
let _editCoverPath='';
let _selectedCoverIndex = -1;
let _selectedCoverPath = '';

async function loadScreenshots(segmentId, currentCover, force){
  const grid=document.getElementById('coverGrid');
  grid.innerHTML='<div style="color:#999">'+(force?'正在重新生成截图...':'正在生成截图...')+'</div>';
  try{
    const url=force?'/api/segment/'+segmentId+'/screenshots?force=1':'/api/segment/'+segmentId+'/screenshots';
    const res=await api('GET',url);
    if(!res.ok||!res.screenshots||res.screenshots.length===0){
      grid.innerHTML='<div style="color:#999">无法生成截图</div>';
      return;
    }
    grid.innerHTML='';
    _selectedCoverIndex = -1;
    res.screenshots.forEach((url,i)=>{
      const div=document.createElement('div');
      div.className='cover-item';
      div.dataset.index=i;
      div.dataset.url=url;
      div.dataset.localPath=res.local_paths[i];
      const img=document.createElement('img');
      img.src=url+(force?'?t='+Date.now():'');
      img.loading='lazy';
      div.appendChild(img);
      const t=document.createElement('span');
      t.className='ts';
      t.textContent=fmtTs(res.timestamps&&res.timestamps[i]?res.timestamps[i]:0);
      div.appendChild(t);
      if(currentCover && currentCover===res.local_paths[i]){
        div.classList.add('selected');
        _selectedCoverIndex=i;
        _selectedCoverPath=res.local_paths[i];
      }
      div.onclick=function(){
        document.querySelectorAll('.cover-item').forEach(el=>el.classList.remove('selected'));
        this.classList.add('selected');
        _selectedCoverIndex=parseInt(this.dataset.index);
        _selectedCoverPath=this.dataset.localPath;
      };
      div.ondblclick=function(){
        openCoverViewer(parseInt(this.dataset.index));
      };
      grid.appendChild(div);
    });
    if(currentCover && _selectedCoverIndex===-1){
      // Current cover is a custom path, show it
      const info=document.createElement('div');
      info.className='cover-item custom';
      info.textContent='当前封面（自定义路径）';
      info.title=currentCover;
      grid.prepend(info);
    }else if(!currentCover && _selectedCoverIndex===-1){
      // No cover selected, default to the first screenshot
      const first=grid.querySelector('.cover-item');
      if(first){
        first.classList.add('selected');
        _selectedCoverIndex=parseInt(first.dataset.index);
        _selectedCoverPath=first.dataset.localPath;
      }
    }
  }catch(e){
    grid.innerHTML='<div style="color:#999">截图加载失败</div>';
  }
}

function renderTitleSuggestions(box, titles, sampleCount){
  if(!titles.length){
    box.textContent='未生成可用标题，请手动填写。';
    return;
  }
  const buttons=titles.map((title,index)=>'<button class="btn btn-sm" style="margin:4px 6px 0 0;background:'+(index===0?'#dff7e7':'#eef7ff')+';color:'+(index===0?'#087443':'#006b9c')+'" onclick="useTitleSuggestion(this.dataset.title)" data-title="'+_escapeHtml(title)+'">'+(index===0?'⭐ 推荐　':'')+_escapeHtml(title)+'</button>').join('');
  box.innerHTML='<div>✨ 已按推荐度排序：</div>'+buttons;
}

function loadTitleSuggestions(savedTitles){
  const box=document.getElementById('titleSuggestions');
  if(!box)return;
  if(Array.isArray(savedTitles) && savedTitles.length){
    box.style.display='block';
    renderTitleSuggestions(box, savedTitles, 0);
    return;
  }
  box.style.display='none';
}

function useTitleSuggestion(title){
  const input=document.getElementById('segTitle');
  if(!input)return;
  input.value=title;
  onSegTitleChange();
}

// ── Cover Viewer (lightbox) ──
let _viewerIndex = -1;
let _viewerUrls = [];
let _viewerTimes = [];

function openCoverViewer(index){
  const items = [...document.querySelectorAll('#coverGrid .cover-item:not(.custom)')];
  _viewerUrls = items.map(el => el.dataset.url);
  _viewerTimes = items.map(el => (el.querySelector('.ts') ? el.querySelector('.ts').textContent : ''));
  if(!_viewerUrls.length || index < 0) return;
  _viewerIndex = index;
  _viewerRender();
  document.body.style.overflow = 'hidden';
}

function _viewerRender(){
  const idx = _viewerIndex;
  const url = _viewerUrls[idx];
  if(!url) return;
  let lb = document.getElementById('coverLightbox');
  if(!lb){
    lb = document.createElement('div');
    lb.id = 'coverLightbox';
    lb.className = 'lightbox';
    lb.onclick = function(e){ if(e.target === lb) closeCoverViewer(); };
    document.body.appendChild(lb);
  }
  lb.innerHTML = `
    <img src="${url}" alt="封面预览">
    <button class="lb-arrow lb-prev" onclick="moveCoverViewer(-1);event.stopPropagation()">‹</button>
    <button class="lb-arrow lb-next" onclick="moveCoverViewer(1);event.stopPropagation()">›</button>
    <button class="lb-close" onclick="closeCoverViewer()">✕</button>
    <div class="lb-counter">${idx + 1} / ${_viewerUrls.length} · ${_viewerTimes[idx] || ''}</div>
  `;
  lb.style.display = 'flex';
}

function moveCoverViewer(dir){
  _viewerIndex = (_viewerIndex + dir + _viewerUrls.length) % _viewerUrls.length;
  _viewerRender();
  const items = [...document.querySelectorAll('#coverGrid .cover-item:not(.custom)')];
  items.forEach(el => el.classList.remove('selected'));
  const el = items[_viewerIndex];
  if(el){
    el.classList.add('selected');
    _selectedCoverIndex = parseInt(el.dataset.index);
    _selectedCoverPath = el.dataset.localPath;
  }
}

function closeCoverViewer(){
  const lb = document.getElementById('coverLightbox');
  if(lb) lb.style.display = 'none';
  document.body.style.overflow = '';
}

document.addEventListener('keydown', function(e){
  const lb = document.getElementById('coverLightbox');
  if(!lb || lb.style.display === 'none') return;
  if(e.key === 'ArrowLeft'){ moveCoverViewer(-1); e.preventDefault(); }
  else if(e.key === 'ArrowRight'){ moveCoverViewer(1); e.preventDefault(); }
  else if(e.key === 'Escape'){ closeCoverViewer(); }
});

async function onGameChange(){
  const sel=document.getElementById('segGameType');
  const game=sel.value;
  if(!game)return;
  const [games,globalTags]=await Promise.all([
    api('GET','/api/game-types'),
    api('GET','/api/global-tags'),
  ]);
  const info=games[game];
  if(!info)return;
  const nextNum=await api('GET','/api/next-number?game_type='+encodeURIComponent(game));
  document.getElementById('segNumber').value=nextNum;
  const tags=[...new Set([...(info.default_tags||[]), ...(globalTags||[])])];
  document.getElementById('segTags').value=tags.join(',');
  onSegTitleChange();
}

function onSegTitleChange(){
  const game=document.getElementById('segGameType').value;
  const num=document.getElementById('segNumber').value;
  const title=document.getElementById('segTitle').value;
  const preview=document.getElementById('fullNamePreview');
  const padded=num?String(num).padStart(2,'0'):'';
  if(game&&padded&&title){
    preview.textContent=game+padded+'：'+title;
  }else if(game&&padded){
    preview.textContent=game+padded+'：';
  }else{
    preview.textContent='';
  }
}

async function saveSegment(id){
  const gameType=document.getElementById('segGameType').value;
  const number=parseInt(document.getElementById('segNumber').value)||0;
  const title=document.getElementById('segTitle').value.trim();
  const tags=document.getElementById('segTags').value.split(',').map(s=>s.trim()).filter(Boolean);
  const typeId=parseInt(document.getElementById('segTypeId').value)||1008;
  const topicId = _selectedTopicId.value || null;
  const topicName = topicId ? _selectedTopicName : '';
  const missionId = topicId ? (_selectedMissionId || null) : null;
  const scheduledAt = document.getElementById('segScheduledAt').value || '';
  if(!title){alert('请输入标题');return}
  // Save cover path if user selected a screenshot
  const coverPath = _selectedCoverIndex >= 0 ? _selectedCoverPath : null;
  const r=await api('POST','/api/segment/'+id,{
    game_type:gameType,number,title,tags,type_id:typeId,
    topic_id:topicId,topic_name:topicName,mission_id:missionId,cover_path:coverPath,
    scheduled_at:scheduledAt,schedule_source:'manual',title_source:'manual_confirmed'
  });
  if(!r.ok){alert('保存失败：'+(r.error||'未知错误'));return}
  closeGameModal();
  route();
}

// ── Upload Modal ──
async function showUpload(id){
  const segs=await api('GET','/api/segments');
  const seg=segs.find(s=>s.id===id);
  if(!seg)return;
  const zones=await getZoneTree();
  // Find zone name
  let zoneName = '游戏（默认）';
  const typeId = seg.type_id || 1008;
  for(const z of zones){
    if(z.type_id===typeId) { zoneName = z.name; break; }
  }
  const topicInfo = seg.topic_id ? `（话题ID: ${seg.topic_id}）` : '';
  const m=document.getElementById('gameModal');
  m.innerHTML=`
    <div class="modal">
      <h2>上传到B站</h2>
      <div class="msg msg-info">即将上传：${seg.full_name||seg.file_name}</div>
      <div class="msg msg-info" style="font-size:12px">📺 分区：${zoneName} (type_id=${typeId}) ${topicInfo}</div>
      <div class="msg msg-info" style="font-size:12px">🔑 使用 golive 已保存的 B站登录凭证</div>
      <div id="uploadResult"></div>
      <div class="flex" style="margin-top:16px">
        <button class="btn btn-success" onclick="doUpload('${id}')">开始上传</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
      </div>
    </div>
  `;
  m.classList.add('open');
}

async function doUpload(id){
  const btn=document.querySelector('#gameModal .btn-success');
  btn.disabled=true;
  btn.textContent='上传中…';
  // 不传 sessdata/bili_jct，由后端自动从 golive cookies.json 读取
  const body={
    segment_id: id,
  };
  const r=await api('POST','/api/upload',body);
  const el=document.getElementById('uploadResult');
  if(r.ok){
    el.innerHTML=`<div class="msg msg-success">上传成功！BVID: ${r.bvid}</div>`;
    setTimeout(()=>{closeGameModal();route()},1500);
  }else{
    el.innerHTML=`<div class="msg msg-error">上传失败：${r.error}</div>`;
    btn.disabled=false;
    btn.textContent='开始上传';
  }
}

// ── Download Page ──
let _parsedInfo = null;
let _selectedPages = [];
let _selectedQuality = null;
let _removeWatermark = true;
let _watermarkPosition = 'bottom-right';
let _pollTimers = {};

function updateWatermarkPositionUI(){
  const sel = document.getElementById('watermarkPositionSelector');
  if(sel) sel.style.display = _removeWatermark ? '' : 'none';
}

async function renderDownload(){
  render(`
    ${workspaceTabs([['/download','下载','download'],['/download?tab=downloaded','已下载','downloaded']],'download')}
    <div class="page-title">📥 B站视频下载</div>
    <div class="card">
      <table><tbody><tr>
        <td style="width:1%;white-space:nowrap;padding-right:8px"><strong>B站链接</strong></td>
        <td style="width:100%"><input id="urlInput" type="url" style="width:100%;padding:6px 10px;border:1px solid #d0d5dd;border-radius:4px;font-size:13px" placeholder="BV号 / b23.tv/xxx / 合集链接 / 番剧链接..." onkeydown="if(event.key==='Enter')parseUrl()"></td>
        <td style="width:1%;padding-left:8px"><button class="btn btn-primary btn-sm" id="parseBtn" onclick="parseUrl()">解析</button></td>
      </tr></tbody></table>
      <div id="parseResult" class="mt-12"></div>
    </div>
    <div id="infoSection"></div>
    <div class="card">
      <h2>下载任务</h2>
      <div id="taskList"></div>
    </div>
  `);
  refreshTasks();
}

async function parseUrl(){
  const url = document.getElementById('urlInput').value.trim();
  if(!url){alert('请输入B站链接');return}
  const btn = document.getElementById('parseBtn');
  btn.disabled = true;
  btn.innerHTML = '解析中...';
  document.getElementById('parseResult').innerHTML = '';

  const r = await api('POST','/api/download/parse',{url});
  btn.disabled = false;
  btn.textContent = '解析';

  if(r.error){
    document.getElementById('parseResult').innerHTML = '<div class="msg msg-error">'+r.error+'</div>';
    return;
  }

  _parsedInfo = r;
  _selectedPages = r.pages.map(p => p.index);
  _selectedQuality = r.available_qualities.length > 0 ? r.available_qualities[0].quality : null;
  renderInfo(r);
}

function renderInfo(info){
  const section = document.getElementById('infoSection');
  if(!section) return;

  const typeLabels = {video:'视频',bangumi:'番剧',cheese:'课程',interactive:'互动视频',series:'合集'};
  const typeLabel = typeLabels[info.type] || info.type;

  let html = '<div class="card">';
  html += '<table><tbody>';
  html += '<tr><td colspan="2" style="font-size:15px;font-weight:600;padding-bottom:8px">'+info.title+'</td></tr>';
  if(info.cover){
    html += '<tr><td colspan="2" style="padding-bottom:8px"><img src="'+info.cover+'" style="max-width:160px;max-height:90px;border-radius:4px" onerror="this.style.display=\'none\'"></td></tr>';
  }
  html += '<tr><td style="color:#666;width:80px;padding:4px 0">类型</td><td style="padding:4px 0">'+typeLabel+'</td></tr>';
  if(info.bvid) html += '<tr><td style="color:#666;padding:4px 0">BV号</td><td style="padding:4px 0">'+info.bvid+'</td></tr>';
  html += '<tr><td style="color:#666;padding:4px 0">分P数</td><td style="padding:4px 0">'+info.pages.length+'</td></tr>';
  html += '</tbody></table>';

  // Quality selection
  if(info.available_qualities.length > 0){
    html += '<div style="margin-top:8px"><table><tr><td style="color:#666;width:80px;padding:4px 0;vertical-align:top">画质</td><td style="padding:4px 0">';
    for(const q of info.available_qualities){
      const checked = q.quality === _selectedQuality ? 'checked' : '';
      html += '<label style="display:inline-flex;align-items:center;gap:3px;margin-right:12px;font-size:13px;cursor:pointer">';
      html += '<input type="radio" name="quality" value="'+q.quality+'" '+checked+' onchange="_selectedQuality='+q.quality+'"> '+q.name+'</label>';
    }
    html += '</td></tr></table></div>';
  }

  // Page selection
  if(info.pages.length > 0){
    html += '<div style="margin-top:8px">';
    html += '<table><tr><td style="color:#666;width:80px;padding:4px 0;vertical-align:top">分P</td><td style="padding:4px 0">';
    html += '<label style="font-size:12px;cursor:pointer;display:inline-flex;align-items:center;gap:4px;margin-bottom:4px"><input type="checkbox" onchange="toggleAllPages(this.checked)" checked> 全选/取消全选</label>';
    html += '<div class="dl-page-list" id="pageList">';
    for(const p of info.pages){
      var label = p.title || p.part || ('P' + (p.index+1));
      html += '<div class="dl-page-item">';
      html += '<input type="checkbox" data-index="'+p.index+'" onchange="togglePage('+p.index+')" checked>';
      html += '<span class="dl-page-num">'+(p.index+1)+'.</span>';
      html += '<span class="dl-page-label">'+label+'</span>';
      html += '</div>';
    }
    html += '</div></td></tr></table></div>';
  }

  // Watermark toggle
  html += '<div style="display:flex;align-items:center;gap:12px;margin-bottom:12px;flex-wrap:wrap">';
  html += '<div style="display:flex;align-items:center;gap:8px">';
  html += '<label class="switch" style="position:relative;display:inline-block;width:40px;height:22px">';
  html += '<input type="checkbox" onchange="_removeWatermark=this.checked;updateWatermarkPositionUI()" '+(true?'checked':'')+'>';
  html += '<span class="slider" style="position:absolute;cursor:pointer;inset:0;background:#ccc;border-radius:22px;transition:.3s"></span></label>';
  html += '<span style="font-size:13px">自动去水印</span></div>';
  html += '<div style="display:flex;align-items:center;gap:8px" id="watermarkPositionSelector">';
  html += '<label style="font-size:12px;color:#666">水印位置：</label>';
  html += '<select id="watermarkPosition" style="padding:5px 8px;border:1px solid #d0d5dd;border-radius:6px;font-size:12px" onchange="_watermarkPosition=this.value">';
  html += '<option value="bottom-right">右下角</option>';
  html += '<option value="top-right">右上角</option>';
  html += '</select></div></div>';

  // Download button
  html += '<div style="margin-top:12px"><button class="btn btn-success btn-sm" id="downloadBtn" onclick="startDownload()">开始下载 ('+_selectedPages.length+'个)</button></div>';
  html += '<div id="downloadResult" class="mt-12"></div>';
  html += '</div>';
  section.innerHTML = html;
  updateWatermarkPositionUI();
}

function togglePage(index){
  const cb = document.querySelector('.dl-page-item input[data-index="'+index+'"]');
  if(cb.checked){
    if(!_selectedPages.includes(index)) _selectedPages.push(index);
  }else{
    _selectedPages = _selectedPages.filter(i => i !== index);
  }
  _selectedPages.sort((a,b)=>a-b);
  const btn = document.getElementById('downloadBtn');
  if(btn) btn.textContent = '开始下载 ('+_selectedPages.length+'个)';
}

function toggleAllPages(checked){
  document.querySelectorAll('.dl-page-item input[type=checkbox]').forEach(cb => {
    cb.checked = checked;
    const idx = parseInt(cb.dataset.index);
    if(checked){
      if(!_selectedPages.includes(idx)) _selectedPages.push(idx);
    }else{
      _selectedPages = _selectedPages.filter(i => i !== idx);
    }
  });
  _selectedPages.sort((a,b)=>a-b);
  const btn = document.getElementById('downloadBtn');
  if(btn) btn.textContent = '开始下载 ('+_selectedPages.length+'个)';
}

async function startDownload(){
  if(!_parsedInfo || _selectedPages.length === 0){
    alert('请先选择要下载的视频');
    return;
  }

  const btn = document.getElementById('downloadBtn');
  btn.disabled = true;
  btn.innerHTML = '<span class="loading"></span> 准备中...';

  const r = await api('POST','/api/download/start',{
    url: document.getElementById('urlInput').value.trim(),
    pages: _selectedPages,
    quality: _selectedQuality,
    remove_watermark: _removeWatermark,
    watermark_position: _watermarkPosition,
  });

  btn.disabled = false;
  btn.textContent = '⬇️ 开始下载 ('+_selectedPages.length+'个)';

  if(r.error){
    document.getElementById('downloadResult').innerHTML = '<div class="msg msg-error">'+r.error+'</div>';
    return;
  }

  document.getElementById('downloadResult').innerHTML = '<div class="msg msg-success">已添加下载任务，共 '+r.task_count+' 个文件</div>';
  refreshTasks();
}

async function refreshTasks(){
  const el = document.getElementById('taskList');
  if(!el) return;

  const r = await api('GET','/api/download/tasks');
  const tasks = r.tasks || [];

  if(tasks.length === 0){
    el.innerHTML = '<div style="text-align:center;padding:40px 20px;color:#999"><div style="font-size:48px;margin-bottom:12px">📥</div><p style="font-size:13px">暂无下载任务</p><p class="text-muted">粘贴B站链接开始下载</p></div>';
    return;
  }

  let html = '<div style="display:flex;flex-direction:column;gap:8px">';
  for(const t of tasks){
    const statusClass = t.status;
    const statusLabel = {downloading:'下载中',done:'已完成',failed:'失败',cancelled:'已取消',waiting:'等待中'}[t.status] || t.status;
    const progress = t.progress || 0;

    html += '<div class="task-item" style="background:#f8f9fa;border-radius:8px;padding:12px 16px;border:1px solid #eee" id="task-'+t.id+'">';
    html += '<div style="display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:6px">';
    html += '<span style="font-size:13px;font-weight:500;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="'+t.title+'">'+t.title+'</span>';
    html += '<span class="task-status '+statusClass+'" style="font-size:11px;padding:2px 8px;border-radius:10px;white-space:nowrap;background:'+(statusClass==='downloading'?'#cce5ff':statusClass==='done'?'#d4edda':statusClass==='failed'?'#f8d7da':'#e2e3e5')+';color:'+(statusClass==='downloading'?'#004085':statusClass==='done'?'#155724':statusClass==='failed'?'#721c24':'#383d41')+'">'+statusLabel+'</span>';
    html += '</div>';
    if(t.status === 'downloading'){
      html += '<div class="progress-bar" style="height:4px;background:#e0e0e0;border-radius:2px;overflow:hidden;margin-bottom:4px"><div class="fill" style="height:100%;background:linear-gradient(90deg,#00a1d6,#fb7299);border-radius:2px;width:'+(progress*100)+'%;transition:width .3s"></div></div>';
      html += '<div class="progress-text" style="font-size:11px;color:#888">'+(progress*100).toFixed(1)+'%</div>';
    }
    if(t.status === 'done') html += '<div class="progress-text" style="font-size:11px;color:#888">✅ 完成于 '+fmtDate(t.completed_at)+'</div>';
    if(t.status === 'failed') html += '<div class="progress-text" style="font-size:11px;color:#888">❌ '+(t.error||'下载失败')+'</div>';
    html += '<div style="margin-top:6px;display:flex;gap:6px">';
    if(t.status === 'downloading' || t.status === 'waiting') html += '<button class="btn btn-danger btn-sm" onclick="cancelTask(\''+t.id+'\')">取消</button>';
    if(t.status === 'done' && t.file_path) html += '<button class="btn btn-sm" style="background:#eee" onclick="playVideo(\''+t.file_path+'\')">▶️ 播放</button>';
    if(t.status === 'failed') html += '<button class="btn btn-primary btn-sm" onclick="retryTask(\''+t.id+'\')">🔄 重试</button>';
    html += '</div></div>';
  }
  html += '</div>';
  el.innerHTML = html;

  // Start polling for downloading tasks
  for(const t of tasks){
    if(t.status === 'downloading' || t.status === 'waiting'){
      if(!_pollTimers[t.id]){
        _pollTimers[t.id] = setTimeout(() => pollTask(t.id), 1000);
      }
    }else{
      if(_pollTimers[t.id]){
        clearTimeout(_pollTimers[t.id]);
        delete _pollTimers[t.id];
      }
    }
  }
}

async function pollTask(taskId){
  const r = await api('GET','/api/download/task/'+taskId);
  if(r.task){
    const el = document.getElementById('task-'+taskId);
    if(el){
      const t = r.task;
      const statusClass = t.status;
      const statusLabel = {downloading:'下载中',done:'已完成',failed:'失败',cancelled:'已取消',waiting:'等待中'}[t.status] || t.status;
      const progress = t.progress || 0;

      const statusEl = el.querySelector('.task-status');
      if(statusEl){
        statusEl.textContent = statusLabel;
        statusEl.style.background = statusClass==='downloading'?'#cce5ff':statusClass==='done'?'#d4edda':statusClass==='failed'?'#f8d7da':'#e2e3e5';
        statusEl.style.color = statusClass==='downloading'?'#004085':statusClass==='done'?'#155724':statusClass==='failed'?'#721c24':'#383d41';
      }

      if(t.status === 'downloading'){
        const fill = el.querySelector('.fill');
        if(fill) fill.style.width = (progress*100)+'%';
        const pt = el.querySelector('.progress-text');
        if(pt) pt.textContent = (progress*100).toFixed(1)+'%';
      }

      if(t.status === 'done' || t.status === 'failed' || t.status === 'cancelled'){
        if(_pollTimers[taskId]){
          clearTimeout(_pollTimers[taskId]);
          delete _pollTimers[taskId];
        }
        const actions = el.querySelector('div:last-child');
        if(actions && t.status === 'done' && t.file_path){
          actions.innerHTML = '<button class="btn btn-sm" style="background:#eee" onclick="playVideo(\''+t.file_path+'\')">▶️ 播放</button>';
        }else if(actions && t.status === 'failed'){
          actions.innerHTML = '<button class="btn btn-primary btn-sm" onclick="retryTask(\''+t.id+'\')">🔄 重试</button>';
        }
        if(t.status === 'done'){
          const pt = el.querySelector('.progress-text');
          if(pt) pt.textContent = '✅ 完成于 '+fmtDate(t.completed_at);
        }else if(t.status === 'failed'){
          const pt = el.querySelector('.progress-text');
          if(pt) pt.textContent = '❌ '+(t.error||'下载失败');
        }
      }else{
        _pollTimers[taskId] = setTimeout(() => pollTask(taskId), 1000);
      }
    }else{
      delete _pollTimers[taskId];
    }
  }else{
    delete _pollTimers[taskId];
  }
}

async function cancelTask(taskId){
  await api('POST','/api/download/task/'+taskId+'/cancel');
  refreshTasks();
}

async function retryTask(taskId){
  await api('POST','/api/download/task/'+taskId+'/retry');
  refreshTasks();
}

// ── Downloaded Videos Page ──
async function renderDownloaded(){
  const videos = await api('GET','/api/downloaded');
  render(`
    ${workspaceTabs([['/download','下载','download'],['/download?tab=downloaded','已下载','downloaded']],'downloaded')}
    <div class="page-title">📂 已下载视频</div>
    <div class="card">
      <table>
        <thead><tr><th>文件名</th><th>大小</th><th>下载时间</th><th>来源</th><th>操作</th></tr></thead>
        <tbody>
          ${videos.map(v=>`<tr>
            <td style="max-width:250px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${v.file_name}"><a href="javascript:void(0)" class="video-link" data-path="${v.file_path}">${v.file_name}</a></td>
            <td>${fmtSize(v.size)}</td>
            <td>${fmtDate(v.downloaded_at)}</td>
            <td style="max-width:150px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"><a href="${v.source_url}" target="_blank" style="color:#00a1d6;text-decoration:none">${v.source_url||'-'}</a></td>
            <td>
              <button class="btn btn-primary btn-sm" onclick="playVideo('${v.file_path}')">▶️ 播放</button>
              <button class="btn btn-warning btn-sm" onclick="showWatermarkDialog('${v.file_path}',this)">去水印</button>
              <button class="btn btn-sm" style="background:#eee" onclick="showDownloadLog()">📋 日志</button>
              <button class="btn btn-danger btn-sm" onclick="deleteDownloaded('${v.file_path}')">🗑️ 删除</button>
            </td>
          </tr>`).join('')}
        </tbody>
      </table>
      ${videos.length===0?'<div class="text-muted" style="padding:12px 0">暂无已下载的视频</div>':''}
    </div>
  `);
}

async function deleteDownloaded(filePath){
  if(!confirm('确认删除此视频记录？')) return;
  const r = await api('POST','/api/downloaded/delete',{file_path: filePath, delete_file: true});
  if(r.ok) renderDownloaded();
}

// ── Watermark Dialog (Downloaded Videos) ──
let _wmBtn = null;
let _wmPath = '';
let _wmVideoW = 0;
let _wmVideoH = 0;
let _wmSel = null;
let _logTimer = null;

function showWatermarkDialog(filePath,btn){
  _stopLogPoll();
  _wmBtn = btn;
  _wmPath = filePath;
  const overlay = document.getElementById('watermarkDlg');
  if(overlay){overlay.remove()}
  const dlg = document.createElement('div');
  dlg.id = 'watermarkDlg';
  dlg.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.4);display:flex;align-items:center;justify-content:center;z-index:9999';
  dlg.innerHTML = `
    <div style="background:#fff;border-radius:8px;padding:20px;min-width:500px;box-shadow:0 4px 20px rgba(0,0,0,.15)">
      <h3 style="margin:0 0 12px;font-size:15px">框选水印位置</h3>
      <div style="position:relative;display:inline-block" id="wmImgWrap">
        <div style="text-align:center;padding:40px 0;color:#999" id="wmLoading">加载截图中...</div>
        <canvas id="wmCanvas" style="max-width:720px;max-height:60vh;display:none;cursor:crosshair"></canvas>
      </div>
      <div style="margin-top:8px;font-size:12px;color:#666" id="wmInfo"></div>
      <div style="margin-top:10px;display:flex;gap:12px;align-items:center;font-size:13px;flex-wrap:wrap">
        <label>开始：<input type="number" id="wmStart" value="0" min="0" style="width:70px;text-align:center"> 秒</label>
        <label>时长：<input type="number" id="wmDuration" value="0" min="0" style="width:70px;text-align:center"> 秒</label>
        <span style="color:#999;font-size:11px">（0=处理全部）</span>
      </div>
      <div style="margin-top:12px;display:flex;gap:8px;justify-content:space-between">
        <div>
          <button class="btn btn-sm" style="background:#f0f0f0" id="wmRefreshBtn">🔄 换一张</button>
        </div>
        <div style="display:flex;gap:8px">
          <button class="btn btn-sm" style="background:#f0f0f0" onclick="this.closest('#watermarkDlg').remove()">取消</button>
          <button class="btn btn-primary btn-sm" id="wmConfirmBtn" onclick="doRemoveWatermark()" disabled>开始去水印</button>
        </div>
      </div>
    </div>`;
  document.body.appendChild(dlg);
  loadWmScreenshot();
}

async function loadWmScreenshot(){
  const loading = document.getElementById('wmLoading');
  const canvas = document.getElementById('wmCanvas');
  const info = document.getElementById('wmInfo');
  const btn = document.getElementById('wmConfirmBtn');
  btn.disabled = true;
  _wmSel = null;
  loading.style.display = '';
  canvas.style.display = 'none';
  info.textContent = '加载中...';
  const r = await fetch('/api/downloaded/screenshot?path='+encodeURIComponent(_wmPath)).then(r=>r.json());
  if(r.error){ info.textContent = '截图失败：'+r.error; loading.style.display = 'none'; return; }
  _wmVideoW = r.video_width;
  _wmVideoH = r.video_height;
  const img = new Image();
  img.onload = function(){
    loading.style.display = 'none';
    canvas.style.display = 'block';
    const maxW = 720, maxH = Math.min(window.innerHeight * 0.6, 600);
    let cw = img.naturalWidth, ch = img.naturalHeight;
    if(cw > maxW){ch = ch * maxW / cw; cw = maxW}
    if(ch > maxH){cw = cw * maxH / ch; ch = maxH}
    canvas.width = cw;
    canvas.height = ch;
    const ctx = canvas.getContext('2d');
    ctx.drawImage(img, 0, 0, cw, ch);
    info.textContent = `视频分辨率: ${_wmVideoW}×${_wmVideoH} | 在截图上拖拽框选水印区域`;
    let drawing = false, sx=0, sy=0;
    function getPos(e){ const rect = canvas.getBoundingClientRect(); return {x: e.clientX - rect.left, y: e.clientY - rect.top}; }
    function redraw(){
      ctx.clearRect(0, 0, cw, ch);
      ctx.drawImage(img, 0, 0, cw, ch);
      if(!_wmSel) return;
      ctx.strokeStyle = '#ff0'; ctx.lineWidth = 2; ctx.setLineDash([5,3]);
      ctx.strokeRect(_wmSel.x, _wmSel.y, _wmSel.w, _wmSel.h);
      ctx.setLineDash([]);
      ctx.fillStyle = 'rgba(255,255,0,0.15)';
      ctx.fillRect(_wmSel.x, _wmSel.y, _wmSel.w, _wmSel.h);
      const scaleX = _wmVideoW / cw, scaleY = _wmVideoH / ch;
      const ox = Math.round(_wmSel.x * scaleX), oy = Math.round(_wmSel.y * scaleY);
      const ow = Math.round(_wmSel.w * scaleX), oh = Math.round(_wmSel.h * scaleY);
      info.textContent = `框选: ${ow}×${oh} @ (${ox}, ${oy}) | 视频: ${_wmVideoW}×${_wmVideoH}`;
      btn.disabled = false;
    }
    canvas.onmousedown = function(e){ const p = getPos(e); drawing = true; sx = p.x; sy = p.y; _wmSel = {x: sx, y: sy, w: 0, h: 0}; };
    canvas.onmousemove = function(e){ if(!drawing) return; const p = getPos(e); _wmSel = { x: Math.min(sx, p.x), y: Math.min(sy, p.y), w: Math.abs(p.x - sx), h: Math.abs(p.y - sy) }; redraw(); };
    canvas.onmouseup = function(){ drawing = false; };
    document.getElementById('wmRefreshBtn').onclick = loadWmScreenshot;
  };
  img.src = r.image;
}

async function doRemoveWatermark(){
  if(!_wmSel){ alert('请先框选水印区域'); return; }
  const canvas = document.getElementById('wmCanvas');
  const cw = canvas.width, ch = canvas.height;
  const scaleX = _wmVideoW / cw, scaleY = _wmVideoH / ch;
  const startTime = parseInt(document.getElementById('wmStart')?.value) || 0;
  const duration = parseInt(document.getElementById('wmDuration')?.value) || 0;
  const params = {
    file_path: _wmPath,
    x: Math.round(_wmSel.x * scaleX), y: Math.round(_wmSel.y * scaleY),
    w: Math.round(_wmSel.w * scaleX), h: Math.round(_wmSel.h * scaleY),
    start_time: Math.max(0, startTime), duration: Math.max(0, duration),
  };
  const dlg = document.getElementById('watermarkDlg');
  dlg.innerHTML = `
    <div style="background:#fff;border-radius:8px;padding:20px;min-width:600px;max-width:800px;box-shadow:0 4px 20px rgba(0,0,0,.15)">
      <h3 style="margin:0 0 12px;font-size:15px">⏳ 去水印中...</h3>
      <pre id="wmLogView" style="background:#1e1e1e;color:#d4d4d4;padding:12px;border-radius:4px;font-size:12px;line-height:1.5;max-height:400px;overflow:auto;white-space:pre-wrap;word-break:break-all;margin:0"></pre>
      <div style="margin-top:12px;display:flex;gap:8px;justify-content:flex-end">
        <button class="btn btn-sm" style="background:#f0f0f0" onclick="this.closest('#watermarkDlg').remove();if(_wmBtn){_wmBtn.disabled=false;_wmBtn.textContent='去水印'}">关闭</button>
      </div>
    </div>`;
  if(_wmBtn){_wmBtn.disabled=true;_wmBtn.textContent='去水印中...'}
  _pollLog();
  const r = await api('POST','/api/downloaded/watermark',params);
  if(r.ok){
    document.querySelector('#wmLogView + div')?.remove();
    document.getElementById('wmLogView')?.insertAdjacentText('beforeend','\n✅ 去水印完成！\n');
    renderDownloaded();
  }else{
    document.getElementById('wmLogView')?.insertAdjacentText('beforeend','\n❌ 去水印失败：'+r.error+'\n');
    if(_wmBtn){_wmBtn.disabled=false;_wmBtn.textContent='去水印'}
  }
  _stopLogPoll();
}

function _pollLog(){
  _stopLogPoll();
  _logTimer = setInterval(async ()=>{
    const r = await fetch('/api/log/download').then(r=>r.json());
    const view = document.getElementById('wmLogView');
    if(view && r.lines){ view.textContent = r.lines.join(''); view.scrollTop = view.scrollHeight; }
  }, 2000);
}
function _stopLogPoll(){ if(_logTimer){clearInterval(_logTimer);_logTimer=null} }

async function showDownloadLog(){
  const r = await fetch('/api/log/download').then(r=>r.json());
  const m=document.getElementById('gameModal');
  m.innerHTML='<div class="modal" style="max-width:800px;width:90%"><h3 style="margin:0 0 12px;font-size:15px">📋 下载日志</h3><pre style="background:#1e1e1e;color:#d4d4d4;padding:12px;border-radius:4px;font-size:12px;line-height:1.5;max-height:60vh;overflow:auto;white-space:pre-wrap;word-break:break-all;margin:0">'+(r.error?'加载失败：'+r.error:(r.lines?r.lines.join(''):'(空)'))+'</pre><div style="margin-top:12px;text-align:right"><button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button></div></div>';
  m.classList.add('open');
}

// ── Reset Processing Video ──
async function resetProcessingVideo(videoId){
  if(!confirm('确认重置该任务？\n当前处理进度将丢失，可重新开始剪辑。')) return;
  const r = await api('POST','/api/raw-video/'+videoId+'/reset',{});
  if(r.ok){ renderRawVideos(); }else{ alert('重置失败：'+r.error); }
}

// ── Delete Raw Video ──
async function deleteRawVideo(videoId, fileName){
  if(!confirm(`确认删除「${fileName}」及其所有分段？\n相关文件将从盘中永久删除。`)) return;
  if(!confirm(`⚠️ 再次确认：此操作不可撤销！`)) return;
  const r = await api('POST','/api/raw-video/'+videoId+'/delete');
  if(r.ok){ renderRawVideos(); }else{ alert('删除失败：'+r.error); }
}

// ── Router ──
const _origRoute = route;
route = async function(){
  const path=location.pathname;
  const tab=new URLSearchParams(location.search).get('tab');
  document.querySelectorAll('.nav a').forEach(a=>a.classList.toggle('active',a.getAttribute('href').split('?')[0]===path));
  if(path==='/')return renderDashboard();
  if(path==='/raw-videos')return renderRawVideos();
  if(path==='/segments')return tab==='published'?renderPublished():tab==='import-edited'?renderImportEdited():renderSegments();
  if(path==='/published')return renderPublished();
  if(path==='/download')return tab==='downloaded'?renderDownloaded():renderDownload();
  if(path==='/downloaded')return renderDownloaded();
  if(path==='/game-types')return renderGameTypes();
  if(path==='/settings')return renderSettings();
  if(path==='/side-postings')return renderSidePostings();
  if(path==='/posting-agent')return renderPostingAgent();
  if(path==='/playback')return renderPlayback();
  if(path==='/playback-queue')return renderPlaybackQueue();
  if(path==='/import-edited')return renderImportEdited();
  if(path==='/earnings')return renderEarnings();
  if(path==='/bilibili-collections')return renderBilibiliCollections();
  if(path==='/bilibili-collection-bindings')return renderBilibiliCollectionBindings();
};

// ── Posting Agent (确定性排期预览) ──
let _postingAgentPlan = null;
function _agentText(value){return String(value ?? '').replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function _renderPostingAgentPlan(plan){
  _postingAgentPlan=plan;
  const review=plan.review||{};
  const llmReview=plan.llm_review||{};
  const issues=plan.issues||[];
  const slots=plan.posting_slots||[];
  const playback=plan.playback_calendar||[];
  const grouped={};
  slots.forEach(s=>{(grouped[s.date]??=[]).push(s)});
  const slotDetail=s=>{
    const base=`${_agentText(s.activity_name)} · ${_agentText(s.topic_name||s.topic_id)} · ${_agentText(s.scheduled_at?.slice(11,16)||'-')}`;
    if(!s.segment_id) return `${base} · <span class="text-muted">待制作（未绑定稿件）</span>`;
    const title=_agentText(s.segment_title||'未生成标题');
    const playable=s.file_path
      ? `<a href="javascript:void(0)" class="video-link" data-path="${_agentText(s.file_path)}" title="点击播放">${title}</a>`
      : title;
    return `${base} · ${playable}`;
  };
  const rows=Object.keys(grouped).sort().map(day=>`<tr><td>${day}</td><td>${grouped[day].length}</td><td>${grouped[day].map(slotDetail).join('<br>')}</td></tr>`).join('');
  const issueHtml=issues.length ? issues.map(i=>`<li><b>${_agentText(i.code)}</b>：${_agentText(i.message)}${i.activity_id?`（${_agentText(i.activity_name||'未命名活动')} · ID ${_agentText(i.activity_id)}）`:''}</li>`).join('') : '<li>没有风险项</li>';
  const llmStatus={queued:'等待执行',running:'审核中',retrying:'重试中',done:'已完成',failed:'连续 5 次失败'}[llmReview.status]||'未创建';
  const llmIssues=(llmReview.issues||[]).map(i=>`<li><b>${_agentText(i.severity||'提示')}</b>：${_agentText(i.message||'')}</li>`).join('');
  const llmBody=llmReview.status==='done'
    ? `<p>结论：<b>${_agentText(llmReview.verdict||'-')}</b>${llmReview.summary?`；${_agentText(llmReview.summary)}`:''}</p>${llmIssues?`<ul style="line-height:1.8">${llmIssues}</ul>`:'<p class="text-muted">没有额外的合理性问题。</p>'}`
    : llmReview.status==='failed'
      ? `<p class="text-muted">${_agentText(llmReview.error||'大模型审核连续 5 次未成功。')}</p>`
      : `<p class="text-muted">${_agentText(llmReview.message||'大模型将对这份新排期做合理性复核。')}（第 ${_agentText(llmReview.attempt||0)}/5 次）</p>`;
  render(`<h2>🗓️ 投稿排期 Agent</h2>
    <div class="card"><div style="display:flex;justify-content:space-between;gap:12px;align-items:center;flex-wrap:wrap"><div>仅使用人工确认的活动规划。重新生成只创建预览；确认后才会写入活动话题和定时发布时间。<br><span class="text-muted">生成时间：${fmtDate(plan.generated_at)} · 播放数据：${plan.view_data_stale?'缓存':'已刷新'}</span></div><div><button class="btn" onclick="regeneratePostingAgentPlan()">↻ 重新生成排期</button> <button class="btn" onclick="generateLlmPostingPlan()">🤖 大模型生成建议</button> <button class="btn btn-success" onclick="applyPostingAgentPlan()">确认应用排期</button></div></div></div>
    <div class="stats"><div class="stat"><div class="num">${slots.length}</div><div>投稿预留槽</div></div><div class="stat"><div class="num">${playback.reduce((n,x)=>n+(x.views||0),0)}</div><div>计划刷播量</div></div><div class="stat"><div class="num">${issues.length}</div><div>风险/建议</div></div><div class="stat"><div class="num">${_agentText(review.verdict||'-')}</div><div>硬规则审核</div></div></div>
    <div class="card"><h3>投稿日历</h3><div class="table-wrap"><table><thead><tr><th>日期</th><th>稿数</th><th>活动 / 话题 / 时间 / 投稿标题</th></tr></thead><tbody>${rows||'<tr><td colspan="3" class="text-muted">没有可安排的投稿槽</td></tr>'}</tbody></table></div></div>
    <div class="card"><h3>🤖 大模型合理性复核 · ${_agentText(llmStatus)}</h3>${llmBody}</div>
    <div class="card"><h3>风险、缺失数据与建议不参加</h3><ul style="line-height:1.8">${issueHtml}</ul></div><div id="llmPostingResult"></div>`);
}
async function renderPostingAgent(){
  render('<h2>🗓️ 投稿排期 Agent</h2><div class="card">正在读取最近一次手工生成的排期…</div>');
  try{const r=await api('GET','/api/posting-agent');const plan=r.last_snapshot?.plan;if(plan)_renderPostingAgentPlan(plan);else render('<h2>🗓️ 投稿排期 Agent</h2><div class="card">还没有排期。<button class="btn" onclick="regeneratePostingAgentPlan()">生成排期</button></div>')}catch(e){render(`<h2>🗓️ 投稿排期 Agent</h2><div class="card">加载失败：${_agentText(e.message)}</div>`)}
}
async function regeneratePostingAgentPlan(){
  render('<h2>🗓️ 投稿排期 Agent</h2><div class="card">正在根据人工确认规则重新生成排期…</div>');
  try{const r=await api('POST','/api/posting-agent/preview',{});if(!r.ok)throw new Error(r.error||'生成失败');_renderPostingAgentPlan(r.plan)}catch(e){render(`<h2>🗓️ 投稿排期 Agent</h2><div class="card">生成失败：${_agentText(e.message)}</div>`)}
}
async function applyPostingAgentPlan(){
  if(!_postingAgentPlan?.snapshot_id){alert('请先重新生成排期');return}
  if(!confirm('确认应用这份排期？\n将调整所有未发布、可绑定 ready 稿件的活动话题和定时时间。'))return;
  const r=await api('POST','/api/posting-agent/apply',{snapshot_id:_postingAgentPlan.snapshot_id});
  if(!r.ok){alert(r.error||'应用失败');return} alert(r.plan.applied?'排期已应用。':'本次没有可绑定的 ready 稿件；待制作投稿槽已保留。');_renderPostingAgentPlan(r.plan);
}
async function generateLlmPostingPlan(){
  const target=document.getElementById('llmPostingResult');
  if(target) target.innerHTML='<div class="card">正在整理人工确认数据并调用大模型…</div>';
  const controller=new AbortController();
  const timeout=window.setTimeout(()=>controller.abort(),150000);
  try{
    const response=await fetch('/api/posting-agent/llm-preview',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}',signal:controller.signal});
    const r=await response.json();
    if(!r.ok) throw new Error(r.error||'大模型排期失败');
    const p=r.result||{}, v=p.validation||{};
    const slots=p.posting_slots||[], risks=p.risks||[];
    const byDay={}; slots.forEach(s=>(byDay[s.date]??=[]).push(s));
    const rows=Object.keys(byDay).sort().map(d=>`<tr><td>${d}</td><td>${byDay[d].length}</td><td>${byDay[d].map(s=>`${_agentText(s.activity_id)} · ${_agentText(s.topic_id)} · ${_agentText(s.scheduled_at||'待定')} · ${_agentText(s.status||'')}`).join('<br>')}</td></tr>`).join('');
    const notices=[...risks.map(x=>`风险：${_agentText(x.message)}`),...(v.errors||[]).map(x=>`校验错误：${_agentText(x)}`)];
    target.innerHTML=`<div class="card"><h3>🤖 大模型排期建议</h3><p>${_agentText(p.summary||'')}</p><p>校验结果：${v.ok?'通过':'未通过'}；模型建议 ${slots.length} 个投稿槽。模型必须覆盖计算层给出的全部未完成档位，不能自行放弃活动。</p><div class="table-wrap"><table><thead><tr><th>日期</th><th>稿数</th><th>活动 · 话题 · 时间 · 状态</th></tr></thead><tbody>${rows||'<tr><td colspan="3">模型未返回投稿槽</td></tr>'}</tbody></table></div>${notices.length?`<ul style="line-height:1.8">${notices.map(x=>`<li>${x}</li>`).join('')}</ul>`:''}<p class="text-muted">当前版本只展示建议，不会自动应用；确认后可根据建议调整人工规划或再接入应用。</p></div>`;
  }catch(e){
    const message=e.name==='AbortError'?'等待大模型超过 150 秒，已停止等待。请检查投稿 Agent 日志中的 LLM 排期记录。':e.message;
    if(target)target.innerHTML=`<div class="card">大模型排期失败：${_agentText(message)}</div>`;
  }finally{window.clearTimeout(timeout);}
}

// ── Side: Postings (投稿活动) ──
let _sidePostings = [];
let _publishedVideos = [];
let _publishedStats = {};
let _sidePostingGameTypes = {};
let _sidePostingZones = [];
const _STATS_CACHE_KEY = 'videoflow_published_stats';
try {
  const cachedStats = localStorage.getItem(_STATS_CACHE_KEY);
  if(cachedStats) _publishedStats = JSON.parse(cachedStats) || {};
} catch(e) {}
let _publishedBvids = [];  // 话题匹配到的 bvid 列表，供同步用
function _isVideoInActivity(v, activity){
  // 检查话题是否匹配
  if(!v.topic_id) return false;
  const topicIds = new Set((activity.plan||[]).filter(t=>t.topic_id).map(t=>t.topic_id));
  if(!topicIds.has(v.topic_id)) return false;
  // 检查投稿日期是否在活动区间内（用 uploaded_at）
  const pubDate = v.upload_result?.uploaded_at ? v.upload_result.uploaded_at.slice(0,10) : '';
  if(!pubDate) return false;
  const start = activity.start_time ? activity.start_time.slice(0,10) : '';
  const end = activity.deadline || '';
  if(start && pubDate < start) return false;
  if(end && pubDate > end) return false;
  return true;
}

let _sidePostingsSort = 'deadline'; // 'value' or 'deadline'
let _sidePostingsShowAll = false;
let _sidePostingsShowExpired = false;
let _sidePostingsShowPeriodic = false;
let _sidePostingsShowPlanning = false;
let _sidePostingsShowNoGame = false;
const _todayStr = (()=>{const d=new Date();return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;})();
let _statsSyncing = false;  // 同步状态锁

async function renderSidePostings(){
  if(new URLSearchParams(location.search).get('filter')==='planning'){
    _sidePostingsShowPlanning=true;
  }
  const [postings, published, gameTypes, zones] = await Promise.all([
    api('GET','/api/side-postings'),
    api('GET','/api/published'),
    api('GET','/api/game-types'),
    api('GET','/api/zones')
  ]);
  _sidePostings = postings.activities;
  _publishedVideos = published;
  _sidePostingGameTypes = gameTypes || {};
  _sidePostingZones = zones || [];

  // 自动将"待参加"状态改为"已投稿"
  for(const activity of _sidePostings){
    if(activity.status !== '待参加') continue;
    if(!activity.plan || activity.plan.length === 0) continue;
    const topicIds = new Set(activity.plan.filter(t=>t.topic_id).map(t=>t.topic_id));
    if(topicIds.size === 0) continue;
    const matched = _publishedVideos.some(v => _isVideoInActivity(v, activity));
    if(matched){
      activity.status = '已投稿';
      await api('POST','/api/side-postings/status',{id:activity.id,status:'已投稿'});
    }
  }

  // 提取所有匹配到的 bvid（去重），缓存供后续同步按钮使用
  const bvids = new Set();
  for(const activity of _sidePostings){
    if(!activity.plan || activity.plan.length === 0) continue;
    // 已过期的活动不再查询播放量（今天到期的仍更新）
    if(activity.deadline < _todayStr) continue;
    const matched = _publishedVideos.filter(v => _isVideoInActivity(v, activity));
    matched.forEach(v => {
      if(v.upload_result?.bvid) bvids.add(v.upload_result.bvid);
    });
  }
  _publishedBvids = Array.from(bvids);

  // 服务端缓存是共享来源；localStorage 仅作为离线兜底。
  try {
    const cached = localStorage.getItem(_STATS_CACHE_KEY);
    if(cached) Object.assign(_publishedStats, JSON.parse(cached));
  } catch(e) {}
  try {
    const shared = await api('GET','/api/published/stats');
    Object.assign(_publishedStats, shared.stats || {});
  } catch(e) {}
  _renderSidePostings();
}

async function calcRemaining(){
  const segments = await api('GET','/api/segments');
  const byDdl = {};
  for(const a of _sidePostings){
    if(a.status === '不参加' || a.status === '已完成') continue;
    if(a.deadline && a.deadline < _todayStr) continue; // 过滤已过期活动（今天到期仍计入）
    if(!a.plan || a.plan.length === 0) continue;
    const dl = a.deadline || '';
    if(!byDdl[dl]) byDdl[dl] = [];
    byDdl[dl].push(a);
  }
  const dls = Object.keys(byDdl).sort();
  let totalRemain = 0;
  let totalViewsRemain = 0;
  let html = '';
  for(const dl of dls){
    const items = byDdl[dl];
    const _now = new Date(); _now.setHours(0,0,0,0);
    const diff = dl > _todayStr ? Math.round((new Date(dl+'T00:00:00') - _now) / 86400000) : (dl === _todayStr ? 0 : -1);
    const label = diff >= 0 ? `${dl} (${diff}天后)` : `${dl} (已过期)`;
    let groupRemain = 0, groupViewsRemain = 0;
    let rows = '';
    for(const a of items){
      // 按话题分组计算，每个话题独立结算剩余量
      const groups = new Map();
      (a.plan||[]).forEach(t => {
        if(!t.topic_id) return;
        const key = t.topic_id;
        if(!groups.has(key)) groups.set(key, {topic_id: t.topic_id, tiers: []});
        groups.get(key).tiers.push(t);
      });
      let req = 0, remain = 0, requiredViews = 0, postedViews = 0, viewsRemain = 0, schedTotal = 0;
      for(const [,g] of groups){
        let gMax = 0, gMaxViews = 0;
        g.tiers.forEach(t => {
          const total = _tierRequiredPosts(t);
          if(total > gMax) gMax = total;
          gMaxViews = Math.max(gMaxViews, _tierRequiredViews(t));
        });
        const topicVideos = _publishedVideos.filter(v => _isInTopic(v, g.topic_id, a));
        const gPosted = topicVideos.length;
        const gPostedViews = topicVideos.reduce((sum, v) => {
          const bvid = v.upload_result?.bvid;
          return sum + (_publishedStats[bvid]?.view || 0);
        }, 0);
        const gSched = segments.filter(s => s.status==='ready' && s.scheduled_at && s.topic_id === g.topic_id).length;
        req += gMax;
        requiredViews += gMaxViews;
        postedViews += gPostedViews;
        schedTotal += gSched;
        remain += Math.max(0, gMax - gPosted - gSched);
        viewsRemain += Math.max(0, gMaxViews - gPostedViews);
      }
      const posted = _publishedVideos.filter(v => _isVideoInActivity(v, a)).length;
      groupRemain += remain;
      groupViewsRemain += viewsRemain;
      const icon = a.status === '待参加' ? '🆕' : '📹';
      const schedStr = schedTotal ? ` (+${schedTotal}定时)` : '';
      rows += `<tr><td style="padding:3px 6px;font-size:12px">${icon} ${a.name}</td>
        <td style="padding:3px 6px;font-size:12px;text-align:center">${posted}/${req}${schedStr}</td>
        <td style="padding:3px 6px;font-size:12px;text-align:center">${postedViews.toLocaleString()}/${requiredViews.toLocaleString()}</td>
        <td style="padding:3px 6px;font-size:12px;text-align:center;font-weight:600;color:${remain>0||viewsRemain>0?'#dc3545':'#28a745'}">${remain}稿 / ${viewsRemain.toLocaleString()}播放</td></tr>`;
    }
    totalRemain += groupRemain;
    totalViewsRemain += groupViewsRemain;
    if(rows){
      html += `<div style="margin-bottom:12px">
        <div style="font-weight:600;font-size:13px;margin-bottom:4px;color:#333">⏰ ${label}</div>
        <table style="width:100%;border-collapse:collapse">
          <thead><tr style="background:#f8f9fa"><th style="padding:4px 6px;font-size:11px;text-align:left">活动</th>
            <th style="padding:4px 6px;font-size:11px;text-align:center">已投/需</th>
            <th style="padding:4px 6px;font-size:11px;text-align:center">播放/需播放</th>
            <th style="padding:4px 6px;font-size:11px;text-align:center">还需</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
        <div style="font-size:12px;font-weight:600;color:#666;margin-top:4px;text-align:right">本组还需 ${groupRemain} 稿 / ${groupViewsRemain.toLocaleString()} 播放</div>
      </div>`;
    }
  }
  const m = document.getElementById('gameModal');
  m.innerHTML = `
    <div class="modal" style="max-width:500px">
      <h2>📊 待投稿计算</h2>
      ${html || '<div class="text-muted" style="padding:12px">暂无待投稿活动</div>'}
      <div style="margin-top:12px;padding-top:10px;border-top:2px solid #333;font-size:15px;font-weight:700;text-align:center">📊 还需投稿: ${totalRemain} 篇 / ${totalViewsRemain.toLocaleString()} 播放</div>
      <div class="flex" style="margin-top:16px">
        <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
      </div>
    </div>`;
  m.classList.add('open');
}

async function syncSideData(){
  const btn = document.getElementById('syncSideDataBtn');
  if(!btn) return;
  btn.disabled = true;
  btn.innerHTML = '<span class="loading"></span> 同步中...';
  try {
    const r = await api('POST','/api/side-postings/sync');
    if(r.ok){
      let msg = '✅ 同步成功！';
      if(r.summary) msg += '\n' + r.summary;
      alert(msg);
      location.reload();
    } else {
      alert('❌ 同步失败：' + (r.error || '未知错误'));
      btn.disabled = false;
      btn.innerHTML = '🔄 同步最新活动';
    }
  } catch(e) {
    alert('❌ 请求失败：' + e.message);
    btn.disabled = false;
    btn.innerHTML = '🔄 同步最新活动';
  }
}

async function syncPublishedStats(force){
  if(_statsSyncing) return;
  let bvids;
  if(force){
    // 强制同步：收集所有活动（含已过期）匹配到的 bvid
    bvids = new Set();
    for(const activity of _sidePostings){
      if(!activity.plan || activity.plan.length === 0) continue;
      const matched = _publishedVideos.filter(v => _isVideoInActivity(v, activity));
      matched.forEach(v => {
        if(v.upload_result?.bvid) bvids.add(v.upload_result.bvid);
      });
    }
    bvids = Array.from(bvids);
  } else {
    if(_publishedBvids.length === 0) return;
    bvids = _publishedBvids;
  }
  _statsSyncing = true;
  _renderSidePostings();  // 显示同步中状态
  const params = bvids.map(b => `bvid=${b}`).join('&');
  const statsResp = await api('GET', `/api/published/stats?refresh=1&${params}`);
  // 合并新数据，保留已过期活动的缓存播放量
  Object.assign(_publishedStats, statsResp.stats || {});
  _statsSyncing = false;
  // 缓存到 localStorage
  try { localStorage.setItem(_STATS_CACHE_KEY, JSON.stringify(_publishedStats)); } catch(e) {}
  _renderSidePostings();
}

function _renderSidePostings(){
  const showAll = _sidePostingsShowAll;
  const showExpired = _sidePostingsShowExpired;
  const showPeriodic = _sidePostingsShowPeriodic;
  const showPlanning = _sidePostingsShowPlanning;
  const showNoGame = _sidePostingsShowNoGame;
  let data = [..._sidePostings];
  if(!showExpired){
    data = data.filter(a => !a.deadline || a.deadline >= _todayStr);
  }
  if(!showAll){
    data = data.filter(a => a.status !== '不参加');
  }
  if(showPeriodic){
    data = data.filter(a => (a.plan||[]).some(t => t.type === 'daily' || t.type === 'periodic'));
  }
  if(showPlanning){
    data = data.filter(a => !(a.plan||[]).length);
  }
  if(showNoGame){
    data = data.filter(a => !a.game_type || a.game_type === '__any__');
  }
  if(_sidePostingsSort==='value'){
    data.sort((a,b)=>b.value - a.value);
  } else {
    data.sort((a,b)=>new Date(a.deadline)-new Date(b.deadline));
  }
  const btnVal = _sidePostingsSort==='value' ? 'btn-primary' : '';
  const btnDdl = _sidePostingsSort==='deadline' ? 'btn-primary' : '';
  render(`
    <div class="page-title">📝 投稿活动</div>
    <div class="mb-12 flex">
      <button class="btn ${btnDdl}" onclick="_sidePostingsSort='deadline';_renderSidePostings()">⏰ 按到期时间</button>
      <button class="btn ${btnVal}" onclick="_sidePostingsSort='value';_renderSidePostings()">💰 按性价比</button>
      <button class="btn ${_statsSyncing?'':'btn-primary'}" onclick="syncPublishedStats()" style="margin-left:12px" ${_statsSyncing?'disabled':''}>${_statsSyncing?'🔄 同步中...':'🔄 同步播放量'}</button>
      <button class="btn" onclick="syncPublishedStats(true)" style="margin-left:6px">📊 强制同步</button>
      <button class="btn btn-primary" id="syncSideDataBtn" onclick="syncSideData()" style="margin-left:6px">🔄 同步最新活动</button>
      <button class="btn" onclick="autoMatchSidePostingGames()" style="margin-left:6px">🎮 自动匹配游戏</button>
      <button class="btn" onclick="calcRemaining()" style="margin-left:6px">📊 待投稿计算</button>
      <label style="display:flex;align-items:center;gap:4px;margin-left:12px;font-size:13px;cursor:pointer">
        <input type="checkbox" onchange="_sidePostingsShowAll=this.checked;_renderSidePostings()" ${showAll?'checked':''}> 显示全部
      </label>
      <label style="display:flex;align-items:center;gap:4px;margin-left:6px;font-size:13px;cursor:pointer">
        <input type="checkbox" onchange="_sidePostingsShowExpired=this.checked;_renderSidePostings()" ${showExpired?'checked':''}> 显示已过期
      </label>
      <label style="display:flex;align-items:center;gap:4px;margin-left:6px;font-size:13px;cursor:pointer">
        <input type="checkbox" onchange="_sidePostingsShowPeriodic=this.checked;_renderSidePostings()" ${showPeriodic?'checked':''}> 只看有周期活动
      </label>
      <label style="display:flex;align-items:center;gap:4px;margin-left:6px;font-size:13px;cursor:pointer">
        <input type="checkbox" onchange="_sidePostingsShowPlanning=this.checked;_renderSidePostings()" ${showPlanning?'checked':''}> 只看待规划
      </label>
      <label style="display:flex;align-items:center;gap:4px;margin-left:6px;font-size:13px;cursor:pointer">
        <input type="checkbox" onchange="_sidePostingsShowNoGame=this.checked;_renderSidePostings()" ${showNoGame?'checked':''}> 只看无关联游戏/无要求
      </label>
    </div>
    <div class="card">
      <div class="table-wrap"><table>
        <thead><tr><th>活动名称</th><th>关联游戏</th><th>关联分区</th><th>💰 性价比</th><th>收益</th><th>⏰ 到期时间</th><th>状态</th><th>规划</th></tr></thead>
        <tbody>
          ${data.map(a=>{
            const _now = new Date(); _now.setHours(0,0,0,0);
            const diff = a.deadline > _todayStr
              ? Math.round((new Date(a.deadline+'T00:00:00') - _now) / 86400000)
              : a.deadline === _todayStr ? 0 : -1;
            let ddlStyle = '';
            if(diff >= 0 && diff < 3) ddlStyle = 'color:#dc3545;font-weight:600';
            else if(diff >= 0 && diff < 7) ddlStyle = 'color:#e67e22;font-weight:600';
            const statusOpts = ['不参加','待参加','已投稿','投稿条件已达标','刷播完成','已完成'].map(s=>
              `<option value="${s}" ${s===a.status?'selected':''}>${s}</option>`
            ).join('');
            const selectedGame = a.game_type || '';
            const zoneOpts = '<option value="">-- 未设置 --</option>' + _sidePostingZones.map(z =>
              `<option value="${z.type_id}" ${Number(a.type_id)===Number(z.type_id)?'selected':''}>${_escapeHtml(z.name)}</option>`
            ).join('');
            return `<tr>
              <td><a href="${a.url}" target="_blank" style="color:#00a1d6;text-decoration:none">${a.name}</a></td>
              <td style="min-width:150px">${gamePickerHTML('sidePostingGame_'+a.id, _sidePostingGameTypes, selectedGame, {emptyLabel:'-- 未设置 --', allowAny:true, callback:'onSidePostingGamePickerChange', context:a.id, placeholder:'搜索游戏'})}</td>
              <td><select onchange="updateSidePostingBinding('${a.id}',{type_id:this.value})" style="max-width:120px;padding:4px 6px;border-radius:4px;border:1px solid #d0d5dd;font-size:12px">${zoneOpts}</select></td>
              <td style="font-weight:600">¥${a.value.toLocaleString()}</td>
              <td style="font-weight:600;color:#28a745;white-space:nowrap" title="已归属 ${a.earnings_count||0} 笔收益">${fmtMoney(a.earnings_total||0)}</td>
              <td style="${ddlStyle}">${a.deadline}${diff>=0?` (${diff}天后)`:' (已过期)'}</td>
              <td><select onchange="updateSidePostingStatus('${a.id}',this.value)" style="padding:4px 8px;border-radius:4px;border:1px solid #d0d5dd;font-size:12px">${statusOpts}</select></td>
              <td>
                ${a.plan && a.plan.length>0?renderPlanBlock(a.plan, a):''}
                <button class="btn btn-primary btn-sm" onclick="showSidePostingPlan('${a.id}')" style="margin-top:${a.plan && a.plan.length>0?'4':'0'}px">📋 规划</button>
                <button type="button" class="btn btn-sm" style="background:#e8f4fd;color:#005c8a;margin-top:${a.plan && a.plan.length>0?'4':'0'}px" onclick="confirmAddFromPlan('${a.id}')">📊 加入刷播队列</button>
              </td>
            </tr>`;
          }).join('')}
        </tbody>
      </table></div>
      ${data.length===0?'<div class="text-muted" style="padding:12px 0">暂无匹配活动，勾选「显示全部」或「显示已过期」查看</div>':''}
    </div>
  `);
}

async function updateSidePostingStatus(id, status){
  await api('POST','/api/side-postings/status',{id,status});
  const item = _sidePostings.find(a=>a.id===id);
  if(item) item.status = status;
}

async function updateSidePostingBinding(id, binding){
  const result = await api('POST','/api/side-postings/binding',{id, ...binding});
  if(!result.ok){ alert(result.error || '保存关联失败'); await renderSidePostings(); return; }
  const item = _sidePostings.find(a=>a.id===id);
  if(item){
    if(Object.prototype.hasOwnProperty.call(binding,'game_type')) item.game_type = binding.game_type;
    if(Object.prototype.hasOwnProperty.call(binding,'type_id')) item.type_id = binding.type_id ? Number(binding.type_id) : null;
  }
}

async function autoMatchSidePostingGames(){
  if(!confirm('将根据 Biliac 已分析的活动描述，为“未设置”关联游戏的活动自动匹配。已有设置和无法唯一识别的活动不会修改。是否继续？')) return;
  const r = await api('POST','/api/side-postings/match-games',{});
  if(!r.ok){ alert(r.error || '自动匹配失败'); return; }
  const {matched=0, unchanged=0, ambiguous=0, no_evidence=0} = r.summary || {};
  alert(`自动匹配完成：已匹配 ${matched} 个；保留已有设置 ${unchanged} 个；多游戏/歧义 ${ambiguous} 个；缺少可用描述 ${no_evidence} 个。`);
  await renderSidePostings();
}

function renderPlanBlock(plan, activity){
  if(!plan || plan.length===0) return '';
  // 按话题分组，每个话题显示：要求档位 + 进度 + 投稿记录
  const groups = new Map();
  plan.forEach(t => {
    const key = t.topic_id || '';
    if(!groups.has(key)) groups.set(key, {topic_id: t.topic_id, topic_name: t.topic_name || '', mission_id: t.mission_id || 0, tiers: []});
    groups.get(key).tiers.push(t);
  });
  let html = '';
  for(const [, g] of groups){
    const topicName = g.topic_name || '未指定话题';
    const matchedVideos = g.topic_id
      ? _publishedVideos.filter(v => _isInTopic(v, g.topic_id, activity))
      : [];
    const postedCount = matchedVideos.length;
    const totalViews = matchedVideos.reduce((sum, v) => {
      const bvid = v.upload_result?.bvid;
      return sum + (_publishedStats[bvid]?.view || 0);
    }, 0);

    const lines = g.tiers.map(t => {
      const isPeriodic = _isPeriodicTier(t);
      const required = _tierRequiredPosts(t);
      const requiredViews = _tierRequiredViews(t);
      const perPostViews = _tierPerPostViews(t);
      const postsMet = required <= 0 || postedCount >= required;
      const viewsMet = (requiredViews <= 0 || totalViews >= requiredViews)
        && _tierPerPostMet(t, matchedVideos);
      const isComplete = postsMet && viewsMet;
      const viewLabel = (() => {
        const stored = Number(t?.views || 0);
        if(stored > 0 && perPostViews > 0) return ` / ${stored.toLocaleString()}总播 · 单稿≥${perPostViews.toLocaleString()}`;
        if(perPostViews > 0) return ` / 单稿≥${perPostViews.toLocaleString()}${requiredViews ? ` (共${requiredViews.toLocaleString()}播)` : ''}`;
        if(requiredViews > 0) return ` / ${requiredViews.toLocaleString()}播放`;
        return '';
      })();

      if(isPeriodic){
        const unit = t.period_unit || 'day';
        const unitLabels = {day:'天',week:'周',biweek:'双周',month:'月'};
        const unitLabel = unitLabels[unit] || '天';
        const count = t.period_count || t.days || 0;
        const bg = isComplete ? '#d4edda' : '#f8f9fa';
        const color = isComplete ? '#155724' : '#666';
        let desc = `${isComplete?'✅':'⬜'} ${t.name||'档位'} / ${count}${unitLabel}×${t.posts||0}稿/${unitLabel}`;
        if(required) desc += ` (共${required}稿)`;
        desc += viewLabel;
        if(t.reward) desc += ` / ¥${(t.reward||0).toLocaleString()}`;
        desc += _renderPlanRemark(t);
        return `<div style="padding:3px 6px;border-radius:4px;background:${bg};color:${color};margin:1px 0">${desc}</div>`;
      }
      let desc = `${isComplete?'✅':'⬜'} ${t.name||'档位'} / ${t.posts||0}稿`;
      desc += viewLabel;
      if(t.reward) desc += ` / ¥${(t.reward||0).toLocaleString()}`;
      desc += _renderPlanRemark(t);
      const bg = isComplete ? '#d4edda' : '#f8f9fa';
      const color = isComplete ? '#155724' : '#666';
      return `<div style="padding:3px 6px;border-radius:4px;background:${bg};color:${color};margin:1px 0">${desc}</div>`;
    }).join('');

    html += `<div style="font-size:11px;margin-bottom:8px;line-height:1.8">`;
    html += `<div style="font-size:11px;color:#005c8a;margin:4px 0 4px;font-weight:600">📌 话题: ${topicName}</div>`;
    html += lines;

    if(g.topic_id){
      let maxPosts = 0;
      let hasPeriodic = false;
      g.tiers.forEach(t => {
        const isPeriodic = _isPeriodicTier(t);
        const total = _tierRequiredPosts(t);
        if(total > maxPosts) maxPosts = total;
        if(isPeriodic) hasPeriodic = true;
      });
      const pct = maxPosts > 0 ? Math.min(postedCount / maxPosts * 100, 100) : 0;
      const barColor = pct >= 100 ? '#28a745' : pct >= 50 ? '#e67e22' : '#dc3545';

      if(maxPosts > 0) {
        html += `<div style="display:flex;align-items:center;gap:8px;margin:6px 0">
        <span style="font-size:11px;color:#666;white-space:nowrap">📊 ${postedCount}/${maxPosts}</span>
        <div style="flex:1;height:6px;background:#eee;border-radius:3px;overflow:hidden">
          <div style="height:100%;width:${pct}%;background:${barColor};border-radius:3px;transition:width .3s"></div>
        </div>
        <span style="font-size:11px;font-weight:600;color:${barColor}">${Math.round(pct)}%</span>
      </div>`;
      }

      if(hasPeriodic && activity.start_time && activity.deadline && maxPosts > 0) {
        const s = new Date(activity.start_time.slice(0,10));
        const e = new Date(activity.deadline.slice(0,10));
        const D = 86400000;
        const unitLabels = {day:'天',week:'周',biweek:'双周',month:'月'};
        g.tiers.forEach(t => {
          if(t.type !== 'daily' && t.type !== 'periodic') return;
          const unit = t.period_unit || 'day';
          if(unit === 'day') return; // 天粒度太细，不展示逐日卡片
          const ul = unitLabels[unit] || '天';
          const cnt = t.period_count || t.days || 0;
          const ppp = t.posts || 0;
          if(cnt <= 0 || ppp <= 0) return;

          const ranges = [];
          const endRef = new Date(e.getTime() + D);

          if(unit === 'month') {
            for(let i = 0; i < cnt; i++) {
              const pE = new Date(e.getFullYear(), e.getMonth() + 1 - i, 1);
              ranges.push({pS: new Date(pE.getFullYear(), pE.getMonth() - 1, 1), pE});
            }
            ranges.reverse();
          } else {
            const stepDays = unit === 'week' ? 7 : unit === 'biweek' ? 14 : 1;
            for(let i = 0; i < cnt; i++) {
              const pE = new Date(endRef.getTime() - stepDays * D * (cnt - 1 - i));
              ranges.push({pS: new Date(pE.getTime() - stepDays * D), pE});
            }
          }

          // clamp to activity start
          ranges.forEach(r => { if(r.pS < s) r.pS = s; });

          html += `<div style="margin:6px 0 4px;font-size:11px;font-weight:600;color:#555">📌 ${t.name||'档位'} ${cnt}${ul}×${ppp}稿/${ul}</div>`;
          html += `<div style="display:flex;gap:4px;flex-wrap:wrap">`;
          ranges.forEach((r, i) => {
            const pp = matchedVideos.filter(v => {
              const pd = v.upload_result?.uploaded_at ? new Date(v.upload_result.uploaded_at.slice(0,10)) : null;
              return pd && pd >= r.pS && pd < r.pE;
            });
            const n = pp.length;
            const perPost = _isPerPostViewTier(t);
            const cycleViewsRequired = perPost ? ppp * _tierStoredViews(t) : 0;
            const cycleViews = pp.reduce((sum, v) => {
              const bvid = v.upload_result?.bvid;
              return sum + (_publishedStats[bvid]?.view || 0);
            }, 0);
            const met = n >= ppp && (cycleViewsRequired <= 0 || cycleViews >= cycleViewsRequired);
            const bg = met ? '#d4edda' : n > 0 ? '#fff3cd' : '#f8f9fa';
            const bc = met ? '#28a745' : n > 0 ? '#ffc107' : '#dee2e6';
            html += `<div style="flex:1;min-width:70px;padding:6px 4px;background:${bg};border:1px solid ${bc};border-radius:6px;text-align:center;font-size:10px">
            <div style="font-weight:600;color:#555;margin-bottom:2px">第${i+1}${ul}</div>
            <div style="font-size:13px;font-weight:700;color:${met?'#28a745':n>0?'#e67e22':'#999'}">${n}/${ppp}</div>
            ${cycleViewsRequired ? `<div style="font-size:9px;color:#888">${cycleViews.toLocaleString()}/${cycleViewsRequired.toLocaleString()}播放</div>` : ''}
            <div style="font-size:9px;color:#888">${met?'✅':'⬜'}</div>
          </div>`;
          });
          html += `</div>`;
        });
      }

      if(matchedVideos.length > 0) {
        html += `<div style="margin-top:6px;max-height:80px;overflow-y:auto;font-size:11px;line-height:1.6;background:#f8f9fa;border-radius:6px;padding:4px 6px">`;
        for(const v of matchedVideos) {
          const bvid = v.upload_result?.bvid;
          const bvidLink = bvid ? `<a href="https://www.bilibili.com/video/${bvid}" target="_blank" style="color:#00a1d6">${bvid}</a>` : '-';
          const date = v.upload_result?.uploaded_at ? new Date(v.upload_result.uploaded_at).toLocaleDateString('zh-CN') : '-';
          const viewCount = bvid && _publishedStats[bvid]?.view;
          let viewText = '';
          if(viewCount != null){
            viewText = viewCount >= 1000
              ? `${(viewCount/1000).toFixed(1)}K播放`
              : `${viewCount}播放`;
            viewText = `<span style="color:#e67e22;flex-shrink:0;font-weight:500">${viewText}</span>`;
          } else if(_publishedStats[bvid] === null) {
            viewText = `<span style="color:#e74c3c;flex-shrink:0">查询失败</span>`;
          } else if(bvid && _statsSyncing) {
            viewText = `<span style="color:#999;flex-shrink:0">同步中...</span>`;
          }
          html += `<div style="display:flex;gap:6px;align-items:center;padding:2px 0">`;
          const publishedTitle = v.upload_result?.title || v.full_name || v.file_name;
          html += `<span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${publishedTitle}">${publishedTitle}</span>`;
          html += `<span style="color:#999;flex-shrink:0">${date}</span>`;
          html += viewText;
          html += `<span style="flex-shrink:0">${bvidLink}</span>`;
          html += `</div>`;
        }
        html += `</div>`;
      }
    }
    html += `</div>`;
  }
  return html;
}

// 仅供刷播队列的活动选择列表使用：判断投稿规划条件是否已达标。
// 不影响投稿活动页面的展示，也不依赖刷播任务是否完成。
function _isPostingConditionMet(activity, published){
  const plan = activity.plan || [];
  return plan.length > 0 && plan.every(t => {
    const matched = t.topic_id ? published.filter(v => _isInTopic(v, t.topic_id, activity)) : [];
    const requiredPosts = _tierRequiredPosts(t);
    const totalViews = matched.reduce((sum, v) => {
      const bvid = v.upload_result?.bvid;
      return sum + (_publishedStats[bvid]?.view || 0);
    }, 0);
    return (requiredPosts <= 0 || matched.length >= requiredPosts)
      && (_tierRequiredViews(t) <= 0 || totalViews >= _tierRequiredViews(t))
      && _tierPerPostMet(t, matched);
  });
}

// 判断视频是否属于指定话题且在该活动区间内
function _isInTopic(v, topic_id, activity){
  if(!v.topic_id || !topic_id) return false;
  if(v.topic_id !== topic_id) return false;
  const pubDate = v.upload_result?.uploaded_at ? v.upload_result.uploaded_at.slice(0,10) : '';
  if(!pubDate) return false;
  const start = activity.start_time ? activity.start_time.slice(0,10) : '';
  const end = activity.deadline || '';
  if(start && pubDate < start) return false;
  if(end && pubDate > end) return false;
  return true;
}

function _isPeriodicTier(t){
  const type = String(t?.type || 'normal').toLowerCase();
  return type === 'periodic' || type === 'daily';
}

function _tierPeriodCount(t){
  return _isPeriodicTier(t) ? Number(t?.period_count || t?.days || 0) : 1;
}

function _isPerPostViewTier(t){
  if(Number(t?.per_post_views || 0) > 0) return true;
  const scope = String(t?.views_scope || '').toLowerCase();
  if(scope === 'post') return true;
  if(scope === 'tier') return false;
  if(!_isPeriodicTier(t) && Number(t?.views || 0) > 0) return false;
  return /单稿|每稿|每条|单条|均播/.test(String(t?.remark || ''));
}

function _tierPerPostViews(t){
  const explicit = Number(t?.per_post_views || 0);
  if(explicit > 0) return explicit;
  if(!_isPerPostViewTier(t)) return 0;
  const remark = String(t?.remark || '');
  const perPostMatch = remark.match(/(?:单稿|每稿|每条|单条|均播)\s*(?:播放量?|播放)?\s*(\d+)/);
  if(perPostMatch) return Number(perPostMatch[1]) || 0;
  return Number(t?.views || 0);
}

function _tierPerPostMet(t, matchedVideos){
  const floor = _tierPerPostViews(t);
  if(floor <= 0) return true;
  const requiredPosts = _tierRequiredPosts(t);
  const needCount = requiredPosts > 0 ? requiredPosts : matchedVideos.length;
  if(needCount <= 0) return true;
  const qualified = matchedVideos.filter(v => {
    const bvid = v.upload_result?.bvid;
    return (_publishedStats[bvid]?.view || 0) >= floor;
  }).length;
  return qualified >= needCount;
}

function _tierStoredViews(t){
  const views = Number(t?.views || 0);
  if(views > 0) return views;
  const remark = String(t?.remark || '');
  const perPostMatch = remark.match(/(?:单稿|每稿|每条|单条|均播)\s*(?:播放量?|播放)?\s*(\d+)/);
  if(perPostMatch) return Number(perPostMatch[1]) || 0;
  if(_isPerPostViewTier(t)) return 0;
  const match = remark.match(/(?:总播放量?|累计播放量?|播放量?)\D{0,8}(\d+)/);
  return match ? Number(match[1]) || 0 : 0;
}

function _tierRequiredPosts(t){
  return Number(t?.posts || 0) * _tierPeriodCount(t);
}

function _tierRequiredViews(t){
  const explicitTotal = Number(t?.views || 0);
  const perPost = _tierPerPostViews(t);
  const perPostTotal = perPost > 0 ? _tierRequiredPosts(t) * perPost : 0;
  if(explicitTotal > 0 || perPostTotal > 0) return Math.max(explicitTotal, perPostTotal);
  return _tierStoredViews(t);
}

// ── Side Postings: Planning Modal ──
let _planningActivity = null;
let _planningEditPlan = null;

function _suggestionTiers(suggestion){
  const tiers = [];
  (suggestion && suggestion.topics || []).forEach(topic => {
    (topic.tiers || []).forEach(t => {
      const evidence = [topic.evidence, t.remark].filter(Boolean).join('\n');
      const remark = _compactPlanRemark(t.remark || '');
      tiers.push({...t,
        topic_id: t.topic_id || topic.topic_id || null,
        topic_name: topic.topic_name || topic.topic_keyword || '',
        remark,
        views_scope: 'tier',
        source_evidence: evidence
      });
    });
  });
  return tiers;
}

function _escapeHtml(value){
  return String(value || '').replace(/[&<>"']/g, c => ({
    '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'
  }[c]));
}

// 所有游戏选择都复用这个可搜索组件，保留原字段 id，调用方无需改保存逻辑。
function _gamePickerEntries(games, selected, config={}){
  const names = Array.isArray(games) ? games.slice() : Object.keys(games || {});
  const seen = new Set();
  const entries = [];
  const add = (value, label) => {
    value = String(value ?? '');
    if(seen.has(value)) return;
    seen.add(value); entries.push({value, label:String(label ?? value)});
  };
  if(config.allowEmpty !== false) add('', config.emptyLabel || '-- 选择游戏 --');
  if(config.allowAny) add('__any__', '无要求');
  names.sort((a,b)=>String(a).localeCompare(String(b),'zh-CN')).forEach(name => add(name, name));
  if(selected && !seen.has(String(selected))) add(selected, String(selected)+'（已删除）');
  return entries;
}

function _gamePickerOptionsHtml(games, selected, config={}){
  const entries = _gamePickerEntries(games, selected, config);
  if(!entries.length) return '<div class="game-picker-empty">暂无可选游戏</div>';
  return entries.map(item => `<div class="game-picker-option${String(item.value)===String(selected)?' selected':''}" data-value="${_escapeHtml(item.value)}" data-label="${_escapeHtml(item.label)}" onclick="selectGamePickerOption(this)">${_escapeHtml(item.label)}</div>`).join('');
}

function gamePickerHTML(id, games, selected='', config={}){
  const entries = _gamePickerEntries(games, selected, config);
  const selectedEntry = entries.find(item => String(item.value)===String(selected));
  const label = selectedEntry ? selectedEntry.label : (selected || '');
  const callback = config.callback || '';
  const context = config.context || '';
  const disabled = config.disabled ? ' disabled' : '';
  return `<div class="game-picker" id="${_escapeHtml(id)}Picker" data-picker-id="${_escapeHtml(id)}" data-callback="${_escapeHtml(callback)}" data-context="${_escapeHtml(context)}" data-empty-label="${_escapeHtml(config.emptyLabel || '-- 选择游戏 --')}" data-allow-any="${config.allowAny?'1':'0'}" data-allow-empty="${config.allowEmpty===false?'0':'1'}">
    <input type="hidden" id="${_escapeHtml(id)}" value="${_escapeHtml(selected || '')}">
    <input class="game-picker-input" type="text" value="${_escapeHtml(label)}" placeholder="${_escapeHtml(config.placeholder || '输入游戏名搜索')}" autocomplete="off"${disabled} onfocus="openGamePicker(this)" oninput="filterGamePicker(this)" onclick="event.stopPropagation()">
    <span class="game-picker-arrow">▾</span>
    <div class="game-picker-dropdown" style="display:none">${_gamePickerOptionsHtml(games, selected, config)}</div>
  </div>`;
}

function _gamePickerConfig(wrap){
  return {
    allowEmpty: wrap.dataset.allowEmpty !== '0',
    allowAny: wrap.dataset.allowAny === '1',
    emptyLabel: wrap.dataset.emptyLabel || '-- 选择游戏 --'
  };
}

function openGamePicker(input){
  const wrap = input.closest('.game-picker');
  if(!wrap || input.disabled) return;
  document.querySelectorAll('.game-picker-dropdown').forEach(dd => {
    if(dd.parentElement !== wrap) dd.style.display = 'none';
  });
  wrap.querySelector('.game-picker-dropdown').style.display = '';
  wrap.querySelectorAll('.game-picker-option').forEach(option => { option.style.display = ''; });
  const empty = wrap.querySelector('.game-picker-empty');
  if(empty) empty.style.display = 'none';
  input.select();
}

function filterGamePicker(input){
  const wrap = input.closest('.game-picker');
  if(!wrap) return;
  const query = (input.value || '').trim().toLowerCase();
  const dropdown = wrap.querySelector('.game-picker-dropdown');
  dropdown.style.display = '';
  let visible = 0;
  dropdown.querySelectorAll('.game-picker-option').forEach(option => {
    const matched = !query || option.dataset.label.toLowerCase().includes(query);
    option.style.display = matched ? '' : 'none';
    if(matched) visible++;
  });
  let empty = dropdown.querySelector('.game-picker-empty');
  if(!visible){
    if(!empty){ empty = document.createElement('div'); empty.className = 'game-picker-empty'; dropdown.appendChild(empty); }
    empty.textContent = '没有匹配的游戏'; empty.style.display = '';
  }else if(empty){ empty.style.display = 'none'; }
}

function selectGamePickerOption(option){
  const wrap = option.closest('.game-picker');
  if(!wrap) return;
  const value = option.dataset.value || '';
  const label = option.dataset.label || '';
  wrap.querySelector('input[type="hidden"]').value = value;
  const input = wrap.querySelector('.game-picker-input');
  input.value = label;
  wrap.querySelectorAll('.game-picker-option').forEach(item => item.classList.remove('selected'));
  option.classList.add('selected');
  wrap.querySelector('.game-picker-dropdown').style.display = 'none';
  const callback = wrap.dataset.callback;
  if(callback && typeof window[callback] === 'function') window[callback](value, wrap.dataset.context || '');
}

function setGamePickerOptions(id, games, selected, config={}){
  const wrap = document.getElementById(id+'Picker');
  if(!wrap) return;
  const merged = {..._gamePickerConfig(wrap), ...config};
  if(config.callback !== undefined) wrap.dataset.callback = config.callback || '';
  if(config.context !== undefined) wrap.dataset.context = config.context || '';
  if(config.emptyLabel !== undefined) wrap.dataset.emptyLabel = config.emptyLabel;
  wrap.dataset.allowAny = merged.allowAny ? '1' : '0';
  wrap.dataset.allowEmpty = merged.allowEmpty === false ? '0' : '1';
  wrap.querySelector('input[type="hidden"]').value = selected || '';
  const entries = _gamePickerEntries(games, selected, merged);
  const selectedEntry = entries.find(item => String(item.value)===String(selected));
  wrap.querySelector('.game-picker-input').value = selectedEntry ? selectedEntry.label : (selected || '');
  wrap.querySelector('.game-picker-dropdown').innerHTML = _gamePickerOptionsHtml(games, selected, merged);
}

function onSidePostingGamePickerChange(value, activityId){
  updateSidePostingBinding(activityId, {game_type:value});
}

function onSegmentGamePickerChange(){ onGameChange(); }
function onSegmentFilterGamePickerChange(){ renderSegTbl(); }

document.addEventListener('click', function(e){
  document.querySelectorAll('.game-picker-dropdown').forEach(dd => {
    if(!dd.parentElement.contains(e.target)) dd.style.display = 'none';
  });
});

function _compactPlanRemark(value){
  let text = String(value || '').replace(/\s+/g, ' ').trim();
  if(!text) return '';
  // posts/views 已经有独立字段，备注只保留单播、分区、Tag 等额外要求。
  text = text.replace(/\s*[（(][^）)]*[）)]\s*$/g, '');
  text = text.replace(/[，,。；;]\s*(可瓜分|瓜分|额外瓜分|奖励|奖池).*/i, '');
  text = text.split(/[，,。；;]+/)
    .map(part => part.trim())
    .filter(part => part && !/(投稿|稿件|累计播放|播放量|播放数|视频数)/.test(part))
    .join('，');
  return text.length > 80 ? text.slice(0, 77) + '…' : text;
}

function _renderPlanRemark(t){
  if(!t || !t.remark) return '';
  const compact = _compactPlanRemark(t.remark);
  const full = t.source_evidence || t.remark;
  const label = compact ? ' <span style="color:#666;font-style:italic">('+_escapeHtml(compact)+')</span>' : '';
  return label
    + '<span title="'+_escapeHtml(full)+'" style="display:inline-flex;align-items:center;justify-content:center;margin-left:3px;width:16px;height:16px;border-radius:50%;background:#e8f4fd;color:#006b9c;font-size:11px;cursor:help">ⓘ</span>';
}

async function analyzeSidePostingPlan(id){
  const a = _sidePostings.find(x=>x.id===id);
  if(!a) return;
  const m = document.getElementById('gameModal');
  m.innerHTML = `<div class="modal"><h2>🤖 AI辅助分析</h2><div class="msg msg-info">正在读取 Biliac 分析结果并整理规划建议，请稍候…</div></div>`;
  m.classList.add('open');
  const r = await api('POST','/api/side-postings/plan/analyze',{activity_id:a.id});
  if(!r.ok){ alert('AI辅助分析失败：'+(r.error||'未知错误')); closeGameModal(); return; }
  a.ai_suggestion = r.suggestion;
  await showSidePostingPlan(a.id, true);
}

function _renderAISuggestion(suggestion){
  if(!suggestion) return '';
  const topics = suggestion.topics || [];
  const source = suggestion.source || {};
  const warnings = (suggestion.conflicts || []).concat(suggestion.uncertain_items || []);
  const game = String(suggestion.suggested_game || '').trim();
  let html = '<details class="plan-ai-suggestion" style="font-size:12px;text-align:left;margin-bottom:8px;border:1px solid #b7e3fa;border-radius:6px;background:#f5fbff;overflow:hidden">';
  html += '<summary style="cursor:pointer;padding:9px 11px;font-weight:600;color:#005c8a">🤖 AI建议';
  html += '<span style="font-weight:400;color:#667085"> · 仅供参考'+(game?' · 建议关联游戏：'+_escapeHtml(game):'')+'</span></summary>';
  html += '<div style="padding:0 11px 10px">';
  html += '<div style="color:#344054">'+_escapeHtml(suggestion.reasoning || '基于 Biliac 投稿筛选结果和 OCR 整理')+'</div>';
  if(warnings.length) html += '<div style="margin-top:5px;color:#856404">'+warnings.map(x=>'⚠️ '+_escapeHtml(x)).join('<br>')+'</div>';
  if(!topics.length){
    html += '<div class="text-muted" style="margin-top:5px">AI没有识别出可直接转换的投稿规划，请继续手动填写。</div>';
  } else {
    topics.forEach(topic => {
      html += '<div style="margin:6px 0;padding:7px;background:#fff;border:1px solid #e3e8ef;border-radius:5px">';
      html += '<div style="font-weight:600">'+_escapeHtml(topic.topic_name || topic.topic_keyword || '未识别明确话题');
      html += ' <span class="text-muted">置信度 '+Math.round((topic.confidence || 0)*100)+'%</span></div>';
      html += '<div class="text-muted">建议搜索：'+_escapeHtml(topic.topic_keyword || '无')+'；依据：'+_escapeHtml(topic.evidence || '未提供')+'</div>';
      (topic.tiers || []).forEach(t => {
        const tierViews = _tierRequiredViews(t);
        const requirement = _isPeriodicTier(t)
          ? (t.period_count || 0)+(t.period_unit || 'day')+' × '+(t.posts || 0)+'稿'+(tierViews ? ' / '+tierViews.toLocaleString()+'播放' : '')
          : (t.posts || 0)+'稿 / '+tierViews.toLocaleString()+'播放';
        html += '<div style="font-size:12px;color:#555;margin:3px 0">'+_escapeHtml(t.name || '未命名档位')+'：'+requirement+(t.reward ? ' / ¥'+t.reward : '')+'</div>';
      });
      html += '</div>';
    });
  }
  html += '<div class="text-muted" style="margin-top:5px">Biliac分析时间：'+_escapeHtml(source.screened_at || source.analyzed_at || '未知')+'</div>';
  return html+'</div></details>';
}

async function showSidePostingPlan(id, forceSuggestion=false){
  const a = _sidePostings.find(x=>x.id===id);
  if(!a) return;
  _planningActivity = a;
  const hasSavedPlan = Boolean((a.plan || []).length);
  const useSuggestion = Boolean(a.ai_suggestion && (forceSuggestion || !hasSavedPlan));
  let selectedGame = a.game_type || '';
  let suggestionApplied = false;
  let suggestionNotice = '';
  const m = document.getElementById('gameModal');
  if(useSuggestion){
    m.innerHTML = '<div class="modal"><h2>📋 投稿规划</h2><div class="msg msg-info">正在整理 AI 建议并填入编辑区，请稍候…</div></div>';
    m.classList.add('open');
  }
  if(a.ai_suggestion && !a.ai_suggestion.suggested_game){
    try{
      const gameResult = await api('POST','/api/side-postings/plan/suggested-game',{activity_id:a.id});
      if(gameResult.ok && gameResult.game_type){
        a.ai_suggestion.suggested_game = gameResult.game_type;
        a.ai_suggestion.suggested_game_source = gameResult.source || '';
      }
    }catch(e){}
  }
  if(useSuggestion){
    const unresolved = await _resolveAISuggestionTopics(a.ai_suggestion);
    const suggested = _suggestionTiers(a.ai_suggestion);
    if(suggested.length){
      _planningEditPlan = suggested;
      suggestionApplied = true;
      selectedGame = String(a.game_type || a.ai_suggestion.suggested_game || '');
    }else{
      _planningEditPlan = JSON.parse(JSON.stringify(a.plan || []));
    }
    if(unresolved.length){
      suggestionNotice = '以下话题未能唯一匹配，请在编辑区手动选择：'+unresolved.join('、');
    }
  }else{
    _planningEditPlan = JSON.parse(JSON.stringify(a.plan || []));
  }
  const plan = _planningEditPlan;
  m.innerHTML = `
    <div class="modal" style="max-width:680px">
      <h2>📋 投稿规划</h2>
      <div class="msg msg-info" style="font-size:13px">${a.name}</div>
      ${_renderAISuggestion(a.ai_suggestion)}
      ${suggestionNotice ? `<div class="msg msg-error" style="font-size:12px;margin-bottom:8px">${_escapeHtml(suggestionNotice)}</div>` : ''}
      <div class="msg" style="font-size:12px;margin-bottom:8px">${suggestionApplied?'AI建议已自动填入编辑区，请核对后保存。':a.ai_suggestion?'现有正式规划已保留；AI建议默认折叠，可展开核对。':'先「添加话题」，再在每个话题下「添加档位」。一个活动可关联多个话题。'}</div>
      <div id="planTopicGroups">
      </div>
      <div style="margin-bottom:12px">
        <button class="btn btn-sm" style="background:#e8f4fd;color:#005c8a" onclick="addPlanTopicGroup(null)">+ 添加话题</button>
      </div>
      <div class="msg msg-info" style="font-size:13px;text-align:center" id="totalSummary">暂无档位</div>
      <div class="row" style="margin-top:14px">
        <div class="field" style="margin:0;flex:1">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:3px">
            <label style="margin:0">关联游戏</label>
            <button class="btn btn-sm" type="button" style="background:#e8f4fd;color:#005c8a" onclick="togglePlanningAddGame()">＋ 新增游戏</button>
          </div>
          ${gamePickerHTML('planningGameType', {}, selectedGame, {emptyLabel:'加载游戏列表中…', allowAny:true, disabled:true, placeholder:'输入游戏名搜索'})}
          <div class="text-muted" style="font-size:12px;margin-top:3px">“无要求”表示不限制游戏。</div>
        </div>
        <div class="field" style="margin:0;flex:1">
          <label>关联分区</label>
          <select id="planningZoneId">
            <option value="">-- 未设置 --</option>
            ${_sidePostingZones.map(z=>`<option value="${z.type_id}" ${Number(a.type_id)===Number(z.type_id)?'selected':''}>${_escapeHtml(z.name)}</option>`).join('')}
          </select>
        </div>
      </div>
      <div id="planningAddGamePanel" style="display:none;margin-top:10px;padding:12px;border:1px solid #d6e4f0;border-radius:8px;background:#f8fbff">
        <div style="font-size:13px;font-weight:600;color:#344054;margin-bottom:8px">新增游戏</div>
        ${_gameMetadataFieldsHTML('planningNewGame')}
        <div class="flex" style="margin-top:4px">
          <button class="btn btn-primary btn-sm" type="button" onclick="savePlanningNewGame()">保存并选用</button>
          <button class="btn btn-sm" type="button" style="background:#eee" onclick="togglePlanningAddGame(false)">收起</button>
        </div>
      </div>
      <div class="row" style="margin-top:10px">
        <div class="field" style="margin:0;flex:1">
          <label>标题前缀（选填）</label>
          <input id="planningTitlePrefix" type="text" placeholder="如：【活动名】" value="${_escapeHtml(a.title_prefix || '')}">
        </div>
        <div class="field" style="margin:0;flex:1">
          <label>标题后缀（选填）</label>
          <input id="planningTitleSuffix" type="text" placeholder="如：【B站笑点大赛】" value="${_escapeHtml(a.title_suffix || '')}">
        </div>
      </div>
      <div class="text-muted" style="font-size:12px;margin-top:4px">留空则不追加；自动投稿时会自动拼到视频标题前后（已有相同前后缀不会重复追加）。</div>
      <div class="flex" style="margin-top:16px">
        <button class="btn btn-primary" onclick="saveSidePostingPlan()">💾 保存规划</button>
        <button class="btn" style="background:#e8f4fd;color:#005c8a" onclick="analyzeSidePostingPlan('${a.id}')">🤖 AI辅助分析</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
      </div>
    </div>
  `;
  m.classList.add('open');
  loadPlanningGameOptions(selectedGame);
  // 按话题分组恢复已保存的规划，再展开成「话题组 + 档位」结构
  const groups = new Map();
  plan.forEach(t => {
    const key = t.topic_id || ('draft:' + (t.topic_name || '未指定话题'));
    if(!groups.has(key)) groups.set(key, {topic_id: t.topic_id, topic_name: t.topic_name || '', tiers: []});
    groups.get(key).tiers.push(t);
  });
  if(groups.size === 0){
    const g = addPlanTopicGroup(null);
    addTierRowTo(g, null);
  } else {
    for(const [, grp] of groups){
      const g = addPlanTopicGroup({topic_id: grp.topic_id, topic_name: grp.topic_name, mission_id: grp.mission_id});
      if(grp.tiers.length === 0) addTierRowTo(g, null);
      grp.tiers.forEach(t => addTierRowTo(g, t));
    }
  }
  updateTotalSummary();
}

async function loadPlanningGameOptions(selectedGame){
  const picker = document.getElementById('planningGameTypePicker');
  if(!picker) return;
  try{
    const games = await api('GET','/api/game-types');
    _sidePostingGameTypes = games || {};
    setGamePickerOptions('planningGameType', games || {}, selectedGame, {emptyLabel:'-- 请选择关联游戏 --', allowAny:true});
  }catch(e){
    setGamePickerOptions('planningGameType', {}, selectedGame, {emptyLabel:'-- 请选择关联游戏 --', allowAny:true});
  }
  const input = picker.querySelector('.game-picker-input');
  if(input) input.disabled = false;
}

function refreshAllGamePickers(games, preferredPickerId='', preferredValue=''){
  const normalized = games || {};
  document.querySelectorAll('.game-picker').forEach(wrap => {
    const pickerId = wrap.dataset.pickerId;
    if(!pickerId) return;
    const hidden = wrap.querySelector('input[type="hidden"]');
    const selected = pickerId === preferredPickerId ? preferredValue : (hidden?.value || '');
    setGamePickerOptions(pickerId, normalized, selected, {});
  });
}

function togglePlanningAddGame(show){
  const panel=document.getElementById('planningAddGamePanel');
  if(!panel)return;
  const visible=typeof show==='boolean'?show:panel.style.display==='none';
  panel.style.display=visible?'block':'none';
  if(visible)setTimeout(()=>document.getElementById('planningNewGameName')?.focus(),0);
}

async function savePlanningNewGame(){
  const name=(document.getElementById('planningNewGameName')?.value||'').trim();
  const tags=(document.getElementById('planningNewGameTags')?.value||'').split(',').map(s=>s.trim()).filter(Boolean);
  const number=parseInt(document.getElementById('planningNewGameNumber')?.value||'0')||0;
  const platform=document.getElementById('planningNewGamePlatform')?.value||'待确认';
  const description=(document.getElementById('planningNewGameDescription')?.value||'').trim();
  if(!name){alert('请输入游戏名称');return}
  const r=await api('POST','/api/game-types',{name,tags,last_number:number,platform,description});
  if(!r.ok){alert(r.error||'新增游戏失败');return}
  const games=await api('GET','/api/game-types');
  _sidePostingGameTypes=games||{};
  refreshAllGamePickers(_sidePostingGameTypes,'planningGameType',name);
  togglePlanningAddGame(false);
}

function _normalizeTopicName(value){
  return String(value || '').replace(/[＃#]/g, '').replace(/\s+/g, '').toLowerCase();
}

async function _resolveAISuggestionTopics(suggestion){
  const unresolved = [];
  const topics = suggestion && suggestion.topics || [];
  for(const topic of topics){
    if(topic.topic_id) continue;
    const keyword = (topic.topic_keyword || topic.topic_name || '').trim();
    if(!keyword){
      unresolved.push(topic.topic_name || '未命名话题');
      continue;
    }
    try{
      const r = await fetch('/api/topics?keywords='+encodeURIComponent(keyword));
      const results = await r.json();
      if(!Array.isArray(results)) throw new Error(results.error || '话题搜索失败');
      const target = _normalizeTopicName(topic.topic_name || topic.topic_keyword);
      const exact = results.filter(item =>
        _normalizeTopicName(item.topic_name) === target
        || _normalizeTopicName(item.topic_name) === _normalizeTopicName(keyword)
      );
      if(exact.length === 1){
        topic.topic_id = exact[0].topic_id;
        topic.topic_name = exact[0].topic_name;
      }else{
        unresolved.push(topic.topic_name || keyword);
      }
    }catch(e){
      unresolved.push(topic.topic_name || keyword);
    }
  }
  return unresolved;
}

function addPlanTopicGroup(data){
  const container = document.getElementById('planTopicGroups');
  const group = document.createElement('div');
  group.className = 'plan-topic-group';
  group.style.cssText = 'margin:8px 0;padding:8px;background:#f8f9fa;border-radius:6px;border:1px solid #e3e8ef';
  group.innerHTML = `
    <div style="display:flex;gap:6px;align-items:center;margin-bottom:6px;flex-wrap:wrap">
      <span style="font-size:12px;color:#666;flex-shrink:0">话题</span>
      <div class="combo-wrap plan-topic" data-id="${data&&data.topic_id?data.topic_id:''}" data-name="${data&&data.topic_name?data.topic_name:''}" data-mission="${data&&data.mission_id?data.mission_id:''}" style="flex:1;min-width:170px">
        <div class="combo-trigger" onclick="togglePlanTopic(this)">
          <span class="combo-topic-text">${data&&data.topic_id?data.topic_name:(data&&data.topic_name?'⚠️ '+data.topic_name+'（待选择）':'-- 选择话题 --')}</span>
          <span class="combo-arrow">▾</span>
        </div>
        <div class="combo-dropdown" style="display:none">
          <div class="search"><input type="text" placeholder="搜索话题..." oninput="onPlanTopicSearch(this)" autocomplete="off"></div>
          <div class="combo-options"></div>
        </div>
      </div>
      <button class="btn btn-sm btn-danger" onclick="removePlanTopicGroup(this)" style="padding:4px 8px">✕ 移除话题</button>
    </div>
    <div class="plan-group-tiers"></div>
    <div style="margin-top:6px">
      <button class="btn btn-sm" style="background:#e8f4fd;color:#005c8a" onclick="addTierRow(this)">+ 添加档位</button>
    </div>`;
  container.appendChild(group);
  return group;
}

function removePlanTopicGroup(btn){
  const groups = document.querySelectorAll('#planTopicGroups .plan-topic-group');
  if(groups.length <= 1) return;
  btn.closest('.plan-topic-group').remove();
  updateTotalSummary();
}

function addTierRow(btn){
  const groupEl = btn.closest('.plan-topic-group');
  addTierRowTo(groupEl, null);
}

function addTierRowTo(groupEl, data){
  const container = groupEl.querySelector('.plan-group-tiers');
  const row = document.createElement('div');
  row.className = 'tier-row';
  const isPeriodic = data && (data.type === 'daily' || data.type === 'periodic');
  row.style.cssText = 'display:flex;gap:6px;align-items:center;margin-bottom:8px;padding:8px;background:#fff;border:1px solid #e3e8ef;border-radius:6px;flex-wrap:wrap';
  const unit = data && data.period_unit ? data.period_unit : 'day';
  const unitLabels = {day:'天',week:'周',biweek:'双周',month:'月'};
  const unitOpts = ['day','week','biweek','month'].map(u =>
    `<option value="${u}" ${unit===u?'selected':''}>${unitLabels[u]}</option>`
  ).join('');
  const compactRemark = data && data.remark ? _compactPlanRemark(data.remark) : '';
  const sourceEvidence = data && data.source_evidence
    ? data.source_evidence
    : (data && data.remark && compactRemark !== data.remark ? data.remark : '');
  const normalViews = data && !isPeriodic ? Number(data.views || 0) : 0;
  const normalPerPostViews = data && !isPeriodic ? _tierPerPostViews(data) : 0;
  const periodicViews = isPeriodic && data ? Number(data.views || 0) : 0;
  const periodicPerPostViews = isPeriodic && data ? _tierPerPostViews(data) : 0;
  row.innerHTML = `
    <input class="tier-name" style="width:80px;padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px" placeholder="档位名称" value="${data&&data.name?data.name:''}">
    <select class="tier-type" onchange="onTierTypeChange(this)" style="padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px;background:#fff">
      <option value="normal" ${isPeriodic?'':'selected'}>📄 投稿</option>
      <option value="periodic" ${isPeriodic?'selected':''}>📅 周期投稿</option>
    </select>
    <span class="tier-fields-normal" style="display:${isPeriodic?'none':'flex'};gap:6px;align-items:center">
      <input class="tier-posts" type="number" min="0" style="width:52px;padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px" placeholder="稿数" oninput="updateTotalSummary()" value="${data&&!isPeriodic?data.posts||'':''}">
      <span style="font-size:11px;color:#888">稿</span>
      <input class="tier-views" type="number" min="0" style="width:62px;padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px" placeholder="总播放" oninput="updateTotalSummary()" value="${normalViews||''}">
      <span style="font-size:11px;color:#888">总播</span>
      <input class="tier-per-post-views" type="number" min="0" style="width:68px;padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px" placeholder="单稿(选填)" oninput="updateTotalSummary()" value="${normalPerPostViews||''}">
      <span style="font-size:11px;color:#888">单稿</span>
    </span>
    <span class="tier-fields-periodic" style="display:${isPeriodic?'flex':'none'};gap:6px;align-items:center">
      <input class="tier-period-count" type="number" min="0" style="width:52px;padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px" placeholder="周期数" oninput="updateTotalSummary()" value="${isPeriodic?data.days||data.period_count||'':''}">
      <span style="font-size:11px;color:#888">个</span>
      <select class="tier-period-unit" onchange="updateTotalSummary()" style="padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px;background:#fff">${unitOpts}</select>
      <input class="tier-posts" type="number" min="0" style="width:52px;padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px" placeholder="稿数" oninput="updateTotalSummary()" value="${isPeriodic?data.posts||'':''}">
      <span style="font-size:11px;color:#888">稿/周期</span>
      <input class="tier-period-views" type="number" min="0" style="width:64px;padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px" placeholder="总播放" oninput="updateTotalSummary()" value="${periodicViews||''}">
      <span style="font-size:11px;color:#888">总播</span>
      <input class="tier-period-per-post-views" type="number" min="0" style="width:68px;padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px" placeholder="单稿(选填)" oninput="updateTotalSummary()" value="${periodicPerPostViews||''}">
      <span style="font-size:11px;color:#888">单稿</span>
    </span>
    <input class="tier-reward" type="number" min="0" style="width:70px;padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px" placeholder="瓜分金额" oninput="updateTotalSummary()" value="${data&&data.reward?data.reward:''}">
    <span style="font-size:11px;color:#888">¥</span>
    <input class="tier-remark" style="width:120px;padding:6px 8px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px" placeholder="备注" value="${compactRemark}">
    ${sourceEvidence?'<span title="'+_escapeHtml(sourceEvidence)+'" style="display:inline-flex;align-items:center;justify-content:center;width:18px;height:18px;border-radius:50%;background:#e8f4fd;color:#006b9c;font-size:12px;cursor:help">ⓘ</span>':''}
    <button class="btn btn-sm btn-danger" onclick="removeTierRow(this)" style="padding:4px 8px">✕</button>
  `;
  if(sourceEvidence) row.dataset.sourceEvidence = sourceEvidence;
  container.appendChild(row);
  updateTotalSummary();
}

function removeTierRow(btn){
  const groupEl = btn.closest('.plan-topic-group');
  if(!groupEl) return;
  const rows = groupEl.querySelectorAll('.tier-row');
  if(rows.length <= 1) return;
  btn.closest('.tier-row').remove();
  updateTotalSummary();
}

function onTierTypeChange(sel){
  const row = sel.closest('.tier-row');
  const isPeriodic = sel.value === 'periodic';
  row.querySelector('.tier-fields-normal').style.display = isPeriodic ? 'none' : 'flex';
  row.querySelector('.tier-fields-periodic').style.display = isPeriodic ? 'flex' : 'none';
  updateTotalSummary();
}

function updateTotalSummary(){
  const rows = document.querySelectorAll('.tier-row');
  let normalPosts = 0, normalViews = 0, normalPerPost = 0, normalReward = 0;
  let periodicCount = 0, periodicPosts = 0, periodicViews = 0, periodicPerPost = 0, periodicReward = 0;
  let periodicUnit = 'day';
  const unitLabels = {day:'天',week:'周',biweek:'双周',month:'月'};
  rows.forEach(r => {
    const type = r.querySelector('.tier-type').value;
    const reward = parseInt(r.querySelector('.tier-reward').value) || 0;
    if(type === 'periodic'){
      const count = parseInt(r.querySelector('.tier-period-count').value) || 0;
      const posts = parseInt(r.querySelector('.tier-fields-periodic .tier-posts').value) || 0;
      const views = parseInt(r.querySelector('.tier-period-views').value) || 0;
      const perPost = parseInt(r.querySelector('.tier-period-per-post-views')?.value) || 0;
      const unit = r.querySelector('.tier-period-unit').value;
      periodicCount = Math.max(periodicCount, count);
      periodicPosts = Math.max(periodicPosts, posts);
      periodicViews = Math.max(periodicViews, views, count * posts * perPost);
      periodicPerPost = Math.max(periodicPerPost, perPost);
      periodicReward += reward;
      periodicUnit = unit;
    } else {
      const posts = parseInt(r.querySelector('.tier-fields-normal .tier-posts').value) || 0;
      const views = parseInt(r.querySelector('.tier-views').value) || 0;
      const perPost = parseInt(r.querySelector('.tier-per-post-views')?.value) || 0;
      normalPosts = Math.max(normalPosts, posts);
      normalViews = Math.max(normalViews, views, posts * perPost);
      normalPerPost = Math.max(normalPerPost, perPost);
      normalReward += reward;
    }
  });
  const parts = [];
  if(normalPosts || normalViews || normalPerPost || normalReward){
    parts.push(`📄 ${normalPosts}稿 / ${normalViews.toLocaleString()}总播${normalPerPost?` (单稿≥${normalPerPost.toLocaleString()})`:''} / ¥${normalReward.toLocaleString()}`);
  }
  if(periodicCount || periodicPosts || periodicViews || periodicPerPost || periodicReward){
    const unitLabel = unitLabels[periodicUnit] || '天';
    const total = periodicCount * periodicPosts;
    parts.push(`📅 ${periodicCount}${unitLabel}×${periodicPosts}稿/${unitLabel}${total?` (共${total}稿)`:''}${periodicViews?` / ${periodicViews.toLocaleString()}总播`:''}${periodicPerPost?` (单稿≥${periodicPerPost.toLocaleString()})`:''} / ¥${periodicReward.toLocaleString()}`);
  }
  document.getElementById('totalSummary').innerHTML = parts.join('<br>') || '暂无档位';
}

// ── Plan Topic Selector: 每个话题组一个选择器（多话题） ──

function togglePlanTopic(el){
  const wrap = el.closest('.combo-wrap');
  const dd = wrap.querySelector('.combo-dropdown');
  const opening = dd.style.display === 'none';
  const all = document.querySelectorAll('#planTopicGroups .combo-dropdown');
  all.forEach(d => { if(d !== dd) d.style.display = 'none'; });
  dd.style.display = opening ? '' : 'none';
  if(opening){
    const input = dd.querySelector('input');
    input.value = '';
    input.focus();
    searchPlanTopic(input);
  }
}

async function searchPlanTopic(input){
  const keywords = (input.value || '').trim();
  const wrap = input.closest('.combo-wrap');
  const list = wrap.querySelector('.combo-options');
  if(!keywords){
    list.innerHTML = '<div class="combo-option" style="color:#999;cursor:default">请输入关键词搜索</div>';
    return;
  }
  list.innerHTML = '<div class="combo-option" style="color:#999;cursor:default">搜索中…</div>';
  let topics;
  try{
    const url = '/api/topics?keywords='+encodeURIComponent(keywords);
    const r = await fetch(url);
    topics = await r.json();
    if(topics.error){ throw new Error(topics.error); }
  }catch(e){
    list.innerHTML = '<div class="combo-option" style="color:#999;cursor:default">加载失败</div>';
    return;
  }
  const curId = parseInt(wrap.dataset.id) || 0;
  let optsHtml = '<div class="combo-option" data-value="" data-label="" onclick="selectPlanTopic(this)">-- 不选择话题 --</div>';
  for(const t of topics){
    const sel = t.topic_id === curId;
    optsHtml += `<div class="combo-option${sel?' selected':''}" data-value="${t.topic_id}" data-mission="${t.mission_id||0}" data-label="${t.topic_name}" onclick="selectPlanTopic(this)">${t.topic_name}</div>`;
  }
  list.innerHTML = optsHtml;
}

function onPlanTopicSearch(input){
  clearTimeout(input._planTopicTimer);
  input._planTopicTimer = setTimeout(() => searchPlanTopic(input), 200);
}

function selectPlanTopic(el){
  const wrap = el.closest('.combo-wrap');
  const value = el.dataset.value || '';
  const label = el.dataset.label || '';
  const mission = parseInt(el.dataset.mission) || 0;
  wrap.dataset.id = value;
  wrap.dataset.name = label;
  wrap.dataset.mission = mission || '';
  wrap.querySelector('.combo-topic-text').textContent = value ? label : '-- 选择话题 --';
  wrap.querySelector('.combo-dropdown').style.display = 'none';
  wrap.querySelectorAll('.combo-option').forEach(o => o.classList.remove('selected'));
  el.classList.add('selected');
}

// close plan topic combo on outside click
document.addEventListener('click', function(e){
  document.querySelectorAll('#planTopicGroups .combo-dropdown').forEach(dd => {
    if(dd.style.display !== 'none' && !dd.closest('.combo-wrap').contains(e.target)){
      dd.style.display = 'none';
    }
  });
});

async function saveSidePostingPlan(){
  const a = _planningActivity;
  if(!a) return;
  const groups = document.querySelectorAll('#planTopicGroups .plan-topic-group');
  const tiers = [];
  groups.forEach(g => {
    const tWrap = g.querySelector('.plan-topic');
    const topic_id = tWrap ? (parseInt(tWrap.dataset.id) || null) : null;
    const topic_name = tWrap ? (tWrap.dataset.name || '') : '';
    const mission_id = tWrap ? (parseInt(tWrap.dataset.mission) || null) : null;
    const rows = g.querySelectorAll('.tier-row');
    rows.forEach(r => {
      const type = r.querySelector('.tier-type').value;
      const name = r.querySelector('.tier-name').value.trim();
      const remark = r.querySelector('.tier-remark').value.trim();
      const reward = parseInt(r.querySelector('.tier-reward').value) || 0;
      let days = 0, posts = 0, views = 0, per_post_views = 0, period_count = 0, period_unit = 'day';
      if(type === 'periodic'){
        period_count = parseInt(r.querySelector('.tier-period-count').value) || 0;
        period_unit = r.querySelector('.tier-period-unit').value;
        posts = parseInt(r.querySelector('.tier-fields-periodic .tier-posts').value) || 0;
        views = parseInt(r.querySelector('.tier-period-views').value) || 0;
        per_post_views = parseInt(r.querySelector('.tier-period-per-post-views')?.value) || 0;
        days = period_count;  // keep days for backward compat
      } else {
        posts = parseInt(r.querySelector('.tier-fields-normal .tier-posts').value) || 0;
        views = parseInt(r.querySelector('.tier-views').value) || 0;
        per_post_views = parseInt(r.querySelector('.tier-per-post-views')?.value) || 0;
      }
      if(name || posts || views || per_post_views || period_count || reward){
        const source_evidence = r.dataset.sourceEvidence || '';
        const tier = {
          name, type, posts, views, per_post_views, days: period_count, period_count, period_unit,
          views_scope: 'tier',
          reward, remark, topic_id, topic_name, mission_id
        };
        if(source_evidence) tier.source_evidence = source_evidence;
        tiers.push(tier);
      }
    });
  });
  if(tiers.length === 0){
    alert('请至少填写一个档位');
    return;
  }
  const game_type = document.getElementById('planningGameType')?.value || '';
  const type_id = document.getElementById('planningZoneId')?.value || '';
  const title_prefix = (document.getElementById('planningTitlePrefix')?.value || '').trim();
  const title_suffix = (document.getElementById('planningTitleSuffix')?.value || '').trim();
  const result = await api('POST', '/api/side-postings/plan', {activity_id:a.id, tiers, game_type, type_id, title_prefix, title_suffix});
  if(!result.ok){ alert(result.error || '保存失败'); return; }
  // Update local data
  a.plan = tiers;
  a.game_type = game_type;
  a.type_id = type_id ? Number(type_id) : null;
  a.title_prefix = title_prefix;
  a.title_suffix = title_suffix;
  closeGameModal();
  _renderSidePostings();
}

let _playbackActivityId = '';

async function showPlaybackDialog(activityId){
  _playbackActivityId = activityId;
  const a = _sidePostings.find(x=>x.id===activityId);
  if(!a) return;

  // 获取已发布的视频列表
  const published = await api('GET','/api/published');
  const matched = published.filter(v => _isVideoInActivity(v, a));

  // 取当前保存的刷播配置
  const pb = await api('GET','/api/side-postings/playback/'+activityId);
  const savedTasks = pb.tasks || [];

  const m = document.getElementById('gameModal');
  let html = `
    <div class="modal" style="max-width:600px">
      <h2>▶️ 刷播管理</h2>
      <div class="msg msg-info" style="font-size:13px">${a.name}</div>`;

  if(matched.length === 0){
    html += `<div class="msg msg-warning" style="background:#fff3cd;color:#856404;border:1px solid #ffc107;border-radius:6px;padding:10px 14px;font-size:13px">该活动尚未关联到已发布的视频，请先在规划中设置话题</div>`;
  } else {
    let totalView = 0, totalTarget = 0;
    html += `<table><thead><tr><th>视频</th><th>BV号</th><th>当前播放</th><th>目标次数</th></tr></thead><tbody>`;
    for(const v of matched){
      const bvid = v.upload_result?.bvid || '';
      const saved = savedTasks.find(t=>t.bv===bvid);
      const target = saved ? saved.target : 0;
      const viewCount = _publishedStats[bvid]?.view || 0;
      totalView += viewCount;
      totalTarget += target;
      html += `<tr>
        <td style="max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${v.upload_result?.title||v.full_name||v.file_name}">${v.upload_result?.title||v.full_name||v.file_name}</td>
        <td><a href="https://www.bilibili.com/video/${bvid}" target="_blank" style="color:#00a1d6">${bvid}</a></td>
        <td>${viewCount.toLocaleString()}</td>
        <td><input class="pb-target" data-bv="${bvid}" type="number" min="0" value="${target}" style="width:70px;padding:4px 6px;border:1px solid #d0d5dd;border-radius:4px;font-size:12px"></td>
      </tr>`;
    }
    html += `</tbody>
      <tfoot><tr style="background:#f7f9fc;font-weight:700">
        <td colspan="2">📊 播放总数</td>
        <td>${totalView.toLocaleString()}</td>
        <td>${totalTarget.toLocaleString()}</td>
      </tr></tfoot></table>`;
  }

  html += `
      <div class="field" style="margin-top:12px">
        <label>设备</label>
        <input id="pbDevice" value="" style="width:200px;padding:6px 10px;border:1px solid #d0d5dd;border-radius:6px;font-size:13px" placeholder="设备ID 或 IP:端口 (如 192.168.x.x:5555)">
      </div>
      <div style="margin-top:8px;display:flex;gap:12px;flex-wrap:wrap">
        <div class="field" style="flex:0 0 auto">
          <label>最小播放时间(秒)</label>
          <input id="pbPlayMin" type="number" min="1" placeholder="留空=默认15" style="width:150px;padding:6px 10px;border:1px solid #d0d5dd;border-radius:6px;font-size:13px">
        </div>
        <div class="field" style="flex:0 0 auto">
          <label>base等待时间(秒)</label>
          <input id="pbBaseRest" type="number" min="1" placeholder="留空=自动" style="width:150px;padding:6px 10px;border:1px solid #d0d5dd;border-radius:6px;font-size:13px">
        </div>
      </div>
      <div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap">
        <button class="btn btn-primary" onclick="saveAndStartPlayback()" id="pbStartBtn">▶️ 开始刷播</button>
        <button class="btn btn-danger" onclick="stopPlayback()" id="pbStopBtn" style="display:none">⏹ 停止刷播</button>
        <button class="btn" style="background:#eee" onclick="showPlaybackLog()" id="pbLogBtn">📋 日志</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
      </div>
    </div>`;
  m.innerHTML = html;
  m.classList.add('open');

  // 检查是否正在运行
  const st = await api('GET','/api/side-postings/playback/'+activityId+'/status');
  if(st.running){
    document.getElementById('pbStartBtn').style.display = 'none';
    document.getElementById('pbStopBtn').style.display = '';
  }
}

function savePlaybackTasks(){
  const inputs = document.querySelectorAll('.pb-target');
  const tasks = [];
  inputs.forEach(inp => {
    const bv = inp.dataset.bv;
    const target = parseInt(inp.value) || 0;
    if(bv && target > 0){
      tasks.push({bv, target, completed: 0, status: 'pending'});
    }
  });
  return api('POST','/api/side-postings/playback/'+_playbackActivityId, {tasks});
}

async function saveAndStartPlayback(){
  const r = await savePlaybackTasks();
  if(!r.ok){ alert('保存失败'); return; }
  const device = document.getElementById('pbDevice').value.trim();
  const playMin = parseInt(document.getElementById('pbPlayMin').value) || 0;
  const baseRest = parseInt(document.getElementById('pbBaseRest').value) || 0;
  const startR = await api('POST','/api/side-postings/playback/'+_playbackActivityId+'/start', {device, play_min: playMin, base_rest: baseRest});
  if(startR.ok){
    document.getElementById('pbStartBtn').style.display = 'none';
    document.getElementById('pbStopBtn').style.display = '';
  }else{
    alert('启动失败：'+startR.error);
  }
}

async function stopPlayback(){
  await api('POST','/api/side-postings/playback/'+_playbackActivityId+'/stop');
  document.getElementById('pbStartBtn').style.display = '';
  document.getElementById('pbStopBtn').style.display = 'none';
}

async function showPlaybackLog(){
  const r = await api('GET','/api/side-postings/playback/'+_playbackActivityId+'/log');
  const m = document.getElementById('gameModal');
  m.innerHTML = `
    <div class="modal" style="max-width:800px;width:90%">
      <h3 style="margin:0 0 12px;font-size:15px">📋 刷播日志</h3>
      <pre style="background:#1e1e1e;color:#d4d4d4;padding:12px;border-radius:4px;font-size:12px;line-height:1.7;max-height:60vh;overflow:auto;white-space:pre;word-break:normal;margin:0">${(r.lines?r.lines.join('\n'):'(空)').replace(/</g,'&lt;')}</pre>
      <div style="margin-top:12px;display:flex;gap:8px;justify-content:flex-end">
        <button class="btn" style="background:#eee" onclick="showPlaybackLog()">🔄 刷新</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
        <button class="btn btn-primary" onclick="showPlaybackDialog('${_playbackActivityId}')">← 返回</button>
      </div>
    </div>`;
  m.classList.add('open');
}

function _stopPlaybackPoll(){
  if(_playbackPollTimer){ clearInterval(_playbackPollTimer); _playbackPollTimer = null; }
}

// ── Playback (手动刷播) ──
let _manualPlayback = {running:false, bvs:[], target:30, device:'', last_started:null};
let _manualPlaybackPollTimer = null;
let _manualActivities = [];   // 投稿活动列表（用于按活动填入 BV）
let _manualPublished = [];    // 已发布视频列表

async function renderPlayback(){
  const [st, postings, published] = await Promise.all([
    api('GET','/api/manual-playback/status'),
    api('GET','/api/side-postings'),
    api('GET','/api/published')
  ]);
  _manualPlayback = st;
  _manualActivities = postings.activities || [];
  _manualPublished = published;
  const bvsText = (st.bvs||[]).join('\n');
  const onlineCls = st.device_online ? 'badge-done' : 'badge-failed';
  const onlineTxt = st.device_online ? '✅ 在线' : '❌ 离线';
  const batteryTxt = st.battery_level!=null ? `${st.battery_level}%${st.battery_charging?' ⚡充电中':''}` : '—';
  render(`
    <div class="page-title">▶️ 刷播
      <button class="btn" style="background:#eee;vertical-align:middle;margin-left:12px" onclick="showManualPlaybackLog()">📋 日志</button>
    </div>
    <div class="msg msg-info" style="font-size:13px" id="mpStatus">${st.running?'⏳ 刷播运行中'+(st.is_manual===false?'（活动刷播）':'')+'（启动于 '+(st.last_started||'')+'）':'未在运行'}</div>
    <div class="card">
      <h2>🎯 视频列表</h2>
      <div class="field">
        <label>从活动批量填入 BV（可多选，填入已发布视频的 BV）</label>
        <div id="mpActList" style="max-height:150px;overflow:auto;border:1px solid #d0d5dd;border-radius:6px;padding:6px;margin-bottom:6px">
          ${(_manualActivities||[])
            .map(a=>({a, cnt:_manualPublished.filter(v=>_isVideoInActivity(v,a) && v.upload_result?.bvid).length}))
            .filter(x=>x.cnt>0)
            .filter(x=>!x.a.deadline || x.a.deadline >= _todayStr)
            .sort((x,y)=>(x.a.deadline||'9999').localeCompare(y.a.deadline||'9999'))
            .map(({a,cnt})=>`<label style="display:flex;align-items:center;gap:6px;padding:3px 6px;font-size:12px;cursor:pointer;border-bottom:1px solid #f2f2f2">
              <input type="checkbox" class="mp-act-cb" value="${a.id}" style="width:14px;height:14px;accent-color:#00a1d6;flex-shrink:0">
              <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${a.name}">${a.name}</span>
              <span style="color:#999;flex-shrink:0">${a.deadline||'无期限'} · ${cnt} BV</span>
            </label>`).join('')}
        </div>
        <div class="flex" style="gap:6px">
          <button class="btn btn-sm" style="background:#e8f4fd;color:#005c8a" onclick="fillActivityBvs()">📥 填入所选活动的 BV</button>
          <button class="btn btn-sm" style="background:#eee" onclick="toggleAllActivityCb(this)">全选</button>
        </div>
      </div>
      <div class="field">
        <label>BV 码（每行一个，或逗号分隔，支持多个）</label>
        <textarea id="mpBVs" rows="6" placeholder="BV1xx411c7mD&#10;BV1yy441w7eN, BV1zz441w7eN">${bvsText}</textarea>
      </div>
      <div style="margin-top:8px;display:flex;gap:16px;flex-wrap:wrap">
        <div class="field" style="flex:0 0 auto">
          <label>每个视频刷播次数</label>
          <input id="mpTarget" type="number" min="1" value="${st.target||30}" style="width:160px">
        </div>
        <div class="field" style="flex:0 0 auto">
          <label>最小播放时间(秒)</label>
          <input id="mpPlayMin" type="number" min="1" placeholder="留空=默认15" style="width:160px">
        </div>
        <div class="field" style="flex:0 0 auto">
          <label>base等待时间(秒)</label>
          <input id="mpBaseRest" type="number" min="1" placeholder="留空=自动" style="width:160px">
        </div>
        <div class="field" style="flex:0 0 auto;display:flex;align-items:flex-end">
          <label style="display:flex;align-items:center;gap:4px;cursor:pointer;margin:0">
            <input type="checkbox" id="mpDebug"> Debug 日志
          </label>
        </div>
      </div>
      <div class="text-muted" style="margin-top:4px">最小播放时间默认 15s；base等待时间留空则自动计算（兜底 20s）。直接使用刷播队列页面「设备连接」中保存的设备（当前：<code>${st.device||'未设置'}</code>），无需再填设备。</div>
      <div style="margin-top:12px;display:flex;gap:8px">
        <button class="btn btn-primary" onclick="startManualPlayback()" id="mpStartBtn">▶️ 开始刷播</button>
        <button class="btn btn-danger" onclick="stopManualPlayback()" id="mpStopBtn" style="display:none">⏹ 停止刷播</button>
      </div>
    </div>
    <div class="card">
      <h2>📊 任务进度</h2>
      <div id="mpTaskTable"><div class="text-muted">开始刷播后显示进度</div></div>
    </div>
  `);
  if(st.running){
    document.getElementById('mpStartBtn').style.display = 'none';
    document.getElementById('mpStopBtn').style.display = '';
    // 初始化初始播放次数
    _initialViews = st.initial_views || {};
    startManualPlaybackPoll();
  }
}

function toggleAllActivityCb(btn){
  const cbs = document.querySelectorAll('.mp-act-cb');
  const allOn = Array.from(cbs).every(cb=>cb.checked);
  cbs.forEach(cb=>cb.checked=!allOn);
  btn.textContent = allOn ? '全选' : '全不选';
}

function fillActivityBvs(){
  const selIds = Array.from(document.querySelectorAll('.mp-act-cb:checked')).map(cb=>cb.value);
  if(selIds.length===0){ alert('请先勾选活动'); return; }
  const bvs = new Set();
  for(const a of _manualActivities||[]){
    if(!selIds.includes(a.id)) continue;
    _manualPublished.filter(v=>_isVideoInActivity(v,a)).forEach(v=>{
      if(v.upload_result?.bvid) bvs.add(v.upload_result.bvid);
    });
  }
  if(bvs.size===0){ alert('所选活动没有匹配到已发布视频的 BV'); return; }
  const ta = document.getElementById('mpBVs');
  const existing = ta.value.split(/[\n,，;；]+/).map(s=>s.trim()).filter(Boolean);
  const merged = Array.from(new Set([...existing, ...bvs]));
  ta.value = merged.join('\n');
}

async function connectPlaybackDevice(){
  const ip = document.getElementById('pbConnIp').value.trim();
  const port = document.getElementById('pbConnPort').value.trim();
  if(!ip){ alert('请填写设备 IP'); return; }
  if(!port){ alert('请填写无线调试端口'); return; }
  const btn = document.getElementById('pbConnBtn');
  const msg = document.getElementById('pbConnMsg');
  btn.disabled = true;
  msg.style.display = '';
  msg.className = 'msg msg-info';
  msg.textContent = '⏳ 正在连接 '+ip+':'+port+' 并转为 5555...';
  try{
    const r = await api('POST','/api/manual-playback/connect',{device: ip, wire_port: port});
    if(r.ok){
      msg.className = 'msg msg-success';
      msg.textContent = '✅ 连接成功，已保存设备：'+r.device;
      setTimeout(()=>renderPlaybackQueue(), 800);
    }else{
      msg.className = 'msg msg-error';
      msg.textContent = '❌ '+r.error;
    }
  }catch(e){
    msg.className = 'msg msg-error';
    msg.textContent = '❌ 请求失败：'+e.message;
  }finally{
    btn.disabled = false;
  }
}

async function connectPlaybackDeviceUsb(){
  const ip = document.getElementById('pbConnIp').value.trim();
  const serial = document.getElementById('pbUsbSerial').value.trim();
  const btn = document.getElementById('pbUsbConnBtn');
  const msg = document.getElementById('pbConnMsg');
  btn.disabled = true;
  msg.style.display = '';
  msg.className = 'msg msg-info';
  msg.textContent = '⏳ 正在通过 USB 执行 adb tcpip 5555...';
  try{
    const r = await api('POST','/api/manual-playback/connect-usb',{ip, serial});
    if(r.ok){
      msg.className = 'msg msg-success';
      msg.textContent = '✅ USB 转换成功，已连接设备：'+r.device+'（USB：'+r.serial+'）';
      setTimeout(()=>renderPlaybackQueue(), 800);
    }else{
      msg.className = 'msg msg-error';
      msg.textContent = '❌ '+r.error;
    }
  }catch(e){
    msg.className = 'msg msg-error';
    msg.textContent = '❌ 请求失败：'+e;
  }finally{
    btn.disabled = false;
  }
}

async function loadUsbPlaybackDevices(){
  const select = document.getElementById('pbUsbSerial');
  if(!select) return;
  try{
    const r = await api('GET','/api/manual-playback/usb-devices');
    if(!r.ok){ throw new Error(r.error || '读取失败'); }
    if(!r.devices || r.devices.length===0){
      select.innerHTML = '<option value="">未发现 USB 设备</option>';
      return;
    }
    select.innerHTML = '<option value="">请选择 USB 设备</option>' + r.devices.map(d=>
      `<option value="${d.serial}" ${d.status!=='device'?'disabled':''}>${d.serial}（${d.status}）</option>`
    ).join('');
  }catch(e){
    select.innerHTML = `<option value="">读取 adb 设备失败：${e.message}</option>`;
  }
}

async function startManualPlayback(){
  const bvsRaw = document.getElementById('mpBVs').value.trim();
  const bvs = bvsRaw.split(/[\n,，;；]+/).map(s=>s.trim()).filter(Boolean);
  if(bvs.length===0){ alert('请填写至少一个 BV 码'); return; }
  const target = parseInt(document.getElementById('mpTarget').value) || 30;
  const playMin = parseInt(document.getElementById('mpPlayMin').value) || 0;
  const baseRest = parseInt(document.getElementById('mpBaseRest').value) || 0;
  const debug = document.getElementById('mpDebug').checked;
  const device = _manualPlayback.device || '';
  const startR = await api('POST','/api/manual-playback/start',{bvs, target, device, play_min: playMin, base_rest: baseRest, debug});
  if(!startR.ok){ alert('启动失败：'+startR.error); return; }
  document.getElementById('mpStartBtn').style.display = 'none';
  document.getElementById('mpStopBtn').style.display = '';
  document.getElementById('mpStatus').textContent = '⏳ 刷播启动中（设备连接准备：'+startR.device+'）...';
  renderManualPlaybackTasks();
  startManualPlaybackPoll();
}

async function stopManualPlayback(){
  await api('POST','/api/manual-playback/stop');
  document.getElementById('mpStartBtn').style.display = '';
  document.getElementById('mpStopBtn').style.display = 'none';
  document.getElementById('mpStatus').textContent = '⏹ 已停止';
  _stopManualPlaybackPoll();
}

function _stopManualPlaybackPoll(){
  if(_manualPlaybackPollTimer){ clearInterval(_manualPlaybackPollTimer); _manualPlaybackPollTimer = null; }
}

function startManualPlaybackPoll(){
  _stopManualPlaybackPoll();
  _manualPlaybackPollTimer = setInterval(async ()=>{
    const st = await api('GET','/api/manual-playback/status');
    if(!st.running){
      _stopManualPlaybackPoll();
      document.getElementById('mpStartBtn').style.display = '';
      document.getElementById('mpStopBtn').style.display = 'none';
      document.getElementById('mpStatus').textContent = '⏹ 刷播已结束';
      return;
    }
    document.getElementById('mpStatus').textContent = '⏳ 刷播运行中'+(st.is_manual===false?'（活动刷播）':'')+'（启动于 '+(st.last_started||'')+'）';
    if(st.tasks && st.tasks.length) renderManualPlaybackTaskTable(st.tasks, st.initial_views);
  }, 10000);  // 10秒轮询一次，减少请求频率
}

function renderManualPlaybackTasks(){
  document.getElementById('mpTaskTable').innerHTML = '<span class="loading"></span> <span class="text-muted">查询中...</span>';
}

let _initialViews = {};  // 刷播前的播放次数

function renderManualPlaybackTaskTable(tasks, initialViews){
  const el = document.getElementById('mpTaskTable');
  if(!el) return;
  if(initialViews) _initialViews = initialViews;
  const total = tasks.reduce((s,t)=>s+t.target,0);
  const done = tasks.reduce((s,t)=>s+t.completed,0);
  el.innerHTML = `
    <div class="stats" style="grid-template-columns:repeat(auto-fit,minmax(120px,1fr));margin-bottom:12px">
      <div class="stat-card"><div class="num">${tasks.length}</div><div class="label">视频数</div></div>
      <div class="stat-card"><div class="num">${total}</div><div class="label">目标次数</div></div>
      <div class="stat-card"><div class="num">${done}</div><div class="label">已完成</div></div>
      <div class="stat-card"><div class="num">${total-done}</div><div class="label">剩余</div></div>
    </div>
    <div style="margin-bottom:8px">
      <button class="btn btn-sm" style="background:#e8f4fd;color:#005c8a" onclick="refreshPlaybackViews()">🔄 刷新B站播放量</button>
      <span class="text-muted" style="font-size:12px;margin-left:8px">（手动刷新，避免频繁调用限流）</span>
    </div>
    <div class="table-wrap"><table>
      <thead><tr><th>BV号</th><th>目标</th><th>已完成</th><th>B站播放量</th><th>增量</th><th>状态</th></tr></thead>
      <tbody>${tasks.map(t=>{
        const initV = _initialViews[t.bv];
        const curV = window._currentViews && window._currentViews[t.bv];
        const delta = (initV!=null && curV!=null) ? curV - initV : '-';
        return `<tr>
          <td><a href="https://www.bilibili.com/video/${t.bv}" target="_blank" style="color:#00a1d6">${t.bv}</a></td>
          <td>${t.target}</td>
          <td>${t.completed}</td>
          <td>${initV!=null ? (curV!=null ? curV : initV+'+') : '—'}</td>
          <td>${delta}</td>
          <td>${t.status==='running'?'<span class="badge badge-processing">运行中</span>':t.status==='done'?'<span class="badge badge-done">已完成</span>':'<span class="badge badge-pending">等待中</span>'}</td>
        </tr>`;
      }).join('')}</tbody>
    </table></div>`;
}

async function refreshPlaybackViews(){
  const r = await api('GET','/api/manual-playback/views');
  if(r.views){
    window._currentViews = r.views;
    // 重新渲染表格
    const st = await api('GET','/api/manual-playback/status');
    if(st.tasks && st.tasks.length) renderManualPlaybackTaskTable(st.tasks, st.initial_views);
  }
}

async function showManualPlaybackLog(){
  const r = await api('GET','/api/manual-playback/log');
  const m = document.getElementById('gameModal');
  m.innerHTML = `
    <div class="modal" style="max-width:800px;width:90%">
      <h3 style="margin:0 0 12px;font-size:15px">📋 刷播日志</h3>
      <pre id="mpLogPre" style="background:#1e1e1e;color:#d4d4d4;padding:12px;border-radius:4px;font-size:12px;line-height:1.5;max-height:60vh;overflow:auto;white-space:pre-wrap;word-break:break-all;margin:0">${(r.lines?r.lines.join(''):'(空)').replace(/</g,'&lt;')}</pre>
      <div style="margin-top:12px;display:flex;gap:8px;justify-content:flex-end">
        <button class="btn" style="background:#eee" onclick="showManualPlaybackLog()">🔄 刷新</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
        <button class="btn btn-primary" onclick="renderPlayback()">← 返回</button>
      </div>
    </div>`;
  m.classList.add('open');
  if(_mpLogTimer) clearInterval(_mpLogTimer);
  _mpLogTimer = setInterval(async()=>{
    if(!m.classList.contains('open')){ clearInterval(_mpLogTimer); _mpLogTimer=null; return; }
    const r2 = await api('GET','/api/manual-playback/log');
    const pre = document.getElementById('mpLogPre');
    if(pre && r2.lines) pre.textContent = r2.lines.join('') || '(空)';
  }, 3000);
}

// ── Playback Queue (统一刷播队列) ──
let _queuePollTimer = null;
let _queueDragSrc = null;
let _queueViewsRefreshing = false;

async function renderPlaybackQueue(){
  const [queue, status, deviceStatus] = await Promise.all([
    api('GET','/api/playback-queue'),
    api('GET','/api/playback-queue/status'),
    api('GET','/api/manual-playback/status')
  ]);

  const tasks = [...(queue.tasks || [])].sort((a,b) => (a.priority||999) - (b.priority||999));
  const autoEnabled = queue.auto_enabled !== false;
  const isRunning = queue.running || false;
  const onlineCls = deviceStatus.device_online ? 'badge-done' : 'badge-failed';
  const onlineTxt = deviceStatus.device_online ? '✅ 在线' : '❌ 离线';
  const batteryTxt = deviceStatus.battery_level != null
    ? `${deviceStatus.battery_level}%${deviceStatus.battery_charging?' ⚡充电中':''}` : '—';

  const stat = (value, label, cls) => `<div class="stat-card queue-stat ${cls}"><div class="num">${value||0}</div><div class="label">${label}</div></div>`;
  let html = `<div class="page-title">📋 刷播队列</div>
    <div class="card">
      <h2>🔌 设备连接</h2>
      <div class="row">
        <div class="field">
          <label>设备 IP（USB 转换时自动从设备读取）</label>
          <input id="pbConnIp" value="${deviceStatus.device?deviceStatus.device.split(':')[0]:''}" placeholder="USB 转换可留空，自动查询" style="width:100%">
        </div>
        <div class="field">
          <label>无线调试端口（随机端口，自动转 5555）</label>
          <input id="pbConnPort" placeholder="如 37417" style="width:100%">
        </div>
        <div class="field" style="flex:0 0 auto;min-width:180px">
          <label>&nbsp;</label>
          <button class="btn btn-primary" onclick="connectPlaybackDevice()" id="pbConnBtn" style="width:100%">🔌 连接并转 5555</button>
        </div>
      </div>
      <div class="row" style="margin-top:8px">
        <div class="field">
          <label>USB 设备序列号（可留空自动选择）</label>
          <select id="pbUsbSerial" style="width:100%">
            <option value="">⏳ 正在读取 adb USB 设备...</option>
          </select>
        </div>
        <div class="field" style="flex:0 0 auto;min-width:180px">
          <label>&nbsp;</label>
          <button class="btn btn-warning" onclick="connectPlaybackDeviceUsb()" id="pbUsbConnBtn" style="width:100%">🔌 USB 有线转 5555</button>
        </div>
      </div>
      <div class="msg msg-info" style="font-size:13px;margin-bottom:8px">
        设备状态：<span class="badge ${onlineCls}">${onlineTxt}</span>
        ${deviceStatus.device?` 当前设备：<code>${deviceStatus.device}</code>`:''}
        <span style="margin-left:12px">电量：<b>${batteryTxt}</b></span>
      </div>
      <div id="pbConnMsg" class="msg" style="display:none"></div>
      <div class="text-muted">每 30 分钟自动检测连接，断连会自动重连并飞书提醒；每 30 分钟检测电量（<30% 未充电 / >80% 仍在充电时飞书提醒）。</div>
    </div>
    <div class="card">
      <div class="queue-toolbar">
        <div>
          <h2 style="margin-bottom:4px">队列控制</h2>
          <div class="text-muted">设备池中的消费者共同维护 ${queue.active_task_limit||5} 个任务，按轮询方式交替刷播；任务完成或限流后会动态补位。</div>
        </div>
        <div class="queue-actions">
          <label class="queue-switch"><input type="checkbox" ${autoEnabled?'checked':''} onchange="toggleAutoPlay(this.checked)"> 自动刷播</label>
          ${isRunning ? '<button class="btn btn-danger" onclick="stopQueue()">⏹ 停止</button>' : '<button class="btn btn-primary" onclick="startQueue()">▶️ 启动队列</button>'}
          <button class="btn" style="background:#eee" onclick="showQueueLog()">📋 日志</button>
        </div>
      </div>
      <div class="queue-device" style="margin-top:14px">
        <span>活动任务数</span>
        <input id="queueTaskLimit" type="number" min="1" value="${queue.active_task_limit||5}" style="width:70px">
        <button class="btn btn-sm" onclick="saveQueueConfig()">保存配置</button>
        <button class="btn btn-sm" style="background:#e8f4fd;color:#005c8a" onclick="loadQueueDevicePool()">刷新设备状态</button>
      </div>
      <div id="queueDevicePool" style="margin-top:12px"><span class="loading"></span> 正在读取设备状态...</div>
    </div>
    <div class="stats" style="margin-bottom:16px">
      ${stat(status.total,'总任务','')}${stat(status.running_count,'运行中','running')}${stat(status.pending_count,'等待中','pending')}${stat(status.done_count,'已完成','done')}${stat(status.expired_count,'已过期','expired')}
    </div>
    <div class="card">
      <div class="queue-toolbar" style="margin-bottom:12px">
        <div><h2 style="margin-bottom:4px">任务列表</h2><div class="text-muted">拖动左侧手柄手动排序；只有点击“按到期日排序”时才会重排。</div></div>
        <div class="queue-actions"><button class="btn btn-primary" onclick="showAddManualBVDialog()">➕ 添加 BV</button><button class="btn" style="background:#e8f4fd;color:#005c8a" onclick="showAddFromPlanDialog()">📝 从活动规划添加</button><button class="btn" style="background:#fff7ed;color:#9a3412" onclick="sortQueueByDeadline()">⏱ 按到期日排序</button><button class="btn" style="background:#eee" onclick="refreshQueueViews(this)" ${_queueViewsRefreshing?'disabled':''}>${_queueViewsRefreshing?'⏳ 刷新中…':'🔄 刷新播放量'}</button><button class="btn" style="background:#ecfdf3;color:#087443" onclick="archiveCompletedQueueTasks()">📦 归档已完成/已过期</button></div>
      </div>`;

  if(tasks.length === 0){
    html += '<div class="queue-empty"><div class="queue-empty-icon">📭</div><div>队列还是空的</div><div class="text-muted" style="margin-top:4px">添加 BV 或从活动规划导入任务后，就可以开始刷播。</div></div>';
    } else {
    html += `<div class="table-wrap"><table id="queueTable" class="queue-table"><thead><tr><th style="width:36px"></th><th>任务 / 活动</th><th>到期日</th><th>目标</th><th>已完成</th><th>进度</th><th>状态</th><th style="width:180px">操作</th></tr></thead><tbody id="queueTableBody">`;
    for(const [idx, task] of tasks.entries()){
      const progress = task.target > 0 ? Math.round((task.completed / task.target) * 100) : 0;
      const statusCls = {'pending':'badge-pending','running':'badge-running','done':'badge-done','stopped':'badge-stopped','rate_limited':'badge-stopped','expired':'badge-expired'}[task.status] || 'badge-pending';
      const statusTxt = {'pending':'等待','running':'运行中','done':'已完成','stopped':'已停止','rate_limited':'24小时限流','expired':'已过期'}[task.status] || task.status;
      const deadlineTxt = task.deadline || '—';
      const deadlineStyle = task.status === 'expired' ? 'color:#b42318;font-weight:600' : '';
      const unlockButton = task.status === 'rate_limited'
        ? `<button class="btn btn-sm queue-unlock-btn" style="background:#fff3e8;color:#b54708;margin-right:4px" onclick="manualUnlockRateLimit('${task.id}')">解除限流</button>`
        : '';
      const pinButton = idx === 0
        ? `<button class="btn btn-sm queue-pin-btn" style="background:#eef4ff;color:#1d4ed8;margin-right:4px;opacity:0.45;cursor:default" disabled title="已在列表最上方">置顶</button>`
        : `<button class="btn btn-sm queue-pin-btn" style="background:#eef4ff;color:#1d4ed8;margin-right:4px" onclick="pinQueueTaskToTop('${task.id}')">置顶</button>`;
      html += `<tr draggable="true" data-id="${task.id}" ondragstart="onQueueDragStart(event)" ondragover="onQueueDragOver(event)" ondrop="onQueueDrop(event)" ondragend="onQueueDragEnd(event)" style="cursor:move">
        <td style="color:#98a2b3;font-size:18px">≡</td>
        <td><div class="queue-task-title" title="${task.activity_name||''}"><a href="https://www.bilibili.com/video/${task.bv}" target="_blank" style="color:#00a1d6">${task.bv}</a></div><div class="text-muted queue-task-title">${task.activity_name||'手动添加'}</div></td>
        <td style="${deadlineStyle}">${deadlineTxt}</td>
        <td>${task.target.toLocaleString()}</td><td>${task.completed.toLocaleString()}</td>
        <td class="queue-progress"><div class="queue-progress-track"><div class="queue-progress-bar" style="width:${Math.min(progress,100)}%;background:${progress>=100?'#12b76a':'#00a1d6'}"></div></div><span class="queue-progress-text text-muted" style="font-size:11px">${progress}%</span></td>
        <td class="queue-status"><span class="badge ${statusCls}">${statusTxt}</span></td><td style="white-space:nowrap">${unlockButton}${pinButton}<button class="btn btn-sm btn-danger" onclick="removeFromQueue('${task.id}')">删除</button></td>
      </tr>`;
    }
    html += '</tbody></table></div>';
  }
  html += '</div>';

  render(html);
  loadUsbPlaybackDevices();
  loadQueueDevicePool();

  // 启动轮询
  startQueuePoll();
}

function startQueuePoll(){
  if(_queuePollTimer) clearInterval(_queuePollTimer);
  _queuePollTimer = setInterval(async()=>{
    if(!document.getElementById('queueTableBody')){ clearInterval(_queuePollTimer); _queuePollTimer=null; return; }
    const st = await api('GET','/api/playback-queue/status');
    const queue = await api('GET','/api/playback-queue');
    // 更新统计
    const stats = document.querySelectorAll('.queue-stat .num');
    if(stats.length >= 5){
      stats[0].textContent = st.total||0;
      stats[1].textContent = st.running_count||0;
      stats[2].textContent = st.pending_count||0;
      stats[3].textContent = st.done_count||0;
      stats[4].textContent = st.expired_count||0;
    }
    // 更新表格
    const tbody = document.getElementById('queueTableBody');
    if(tbody && queue.tasks){
      const rows = tbody.querySelectorAll('tr');
      rows.forEach(row=>{
        const id = row.dataset.id;
        const task = queue.tasks.find(t=>t.id===id);
        if(!task) return;
        const progress = task.target > 0 ? Math.round((task.completed / task.target) * 100) : 0;
        const tds = row.querySelectorAll('td');
        if(tds.length >= 8){
          tds[2].textContent = task.deadline || '—';
          tds[2].style.cssText = task.status === 'expired' ? 'color:#b42318;font-weight:600' : '';
          tds[3].textContent = task.target.toLocaleString();
          tds[4].textContent = task.completed.toLocaleString();
          const progressBar = row.querySelector('.queue-progress-bar');
          const progressText = row.querySelector('.queue-progress-text');
          if(progressBar){
            progressBar.style.width = Math.min(progress,100)+'%';
            progressBar.style.background = progress>=100 ? '#12b76a' : '#00a1d6';
          }
          if(progressText) progressText.textContent = progress+'%';
          const statusCls = {'pending':'badge-pending','running':'badge-running','done':'badge-done','stopped':'badge-stopped','rate_limited':'badge-stopped','expired':'badge-expired'}[task.status] || 'badge-pending';
          const statusTxt = {'pending':'等待','running':'运行中','done':'已完成','stopped':'已停止','rate_limited':'24小时限流','expired':'已过期'}[task.status] || task.status;
          const statusCell = row.querySelector('.queue-status');
          if(statusCell) statusCell.innerHTML = `<span class="badge ${statusCls}">${statusTxt}</span>`;
          let unlockButton = row.querySelector('.queue-unlock-btn');
          if(task.status === 'rate_limited' && !unlockButton){
            tds[7].insertAdjacentHTML('afterbegin', `<button class="btn btn-sm queue-unlock-btn" style="background:#fff3e8;color:#b54708;margin-right:4px" onclick="manualUnlockRateLimit('${task.id}')">解除限流</button>`);
          } else if(task.status !== 'rate_limited' && unlockButton){
            unlockButton.remove();
          }
        }
      });
    }
  }, 10000);
}

async function startQueue(){
  const r = await api('POST','/api/playback-queue/start',{});
  if(r.ok){
    renderPlaybackQueue();
  } else {
    alert(r.error||'启动失败');
  }
}

async function saveQueueConfig(){
  const active_task_limit = parseInt(document.getElementById('queueTaskLimit')?.value || '5', 10);
  const r = await api('POST','/api/playback-queue/config',{active_task_limit});
  if(r.ok){
    alert('队列配置已保存');
    loadQueueDevicePool();
    renderPlaybackQueue();
  } else {
    alert(r.error || '配置保存失败');
  }
}

async function loadQueueDevicePool(){
  const el = document.getElementById('queueDevicePool');
  if(!el) return;
  const r = await api('GET','/api/playback-queue/devices');
  if(!r.ok){ el.innerHTML = `<div class="msg msg-error">❌ ${r.error||'设备状态读取失败'}</div>`; return; }
  if(!r.devices || !r.devices.length){
    el.innerHTML = r.tags_available===false ? '<div class="text-muted">无法读取 5100 设备标签，请检查设备池服务。</div>' : '<div class="text-muted">当前没有带“刷播”标签的在线设备，请在 5100 设备池设置标签。</div>';
    return;
  }
  el.innerHTML = `<div class="table-wrap"><table><thead><tr><th>设备</th><th>连接状态</th><th>电量</th><th>分辨率</th><th>开机密码</th></tr></thead><tbody>
    ${r.devices.map(d=>`<tr data-device="${d.id}">
      <td><code>${d.id}</code></td>
      <td>${d.status==='device'?'<span class="badge badge-done">✅ 在线</span>':`<span class="badge badge-failed">❌ ${d.status||'离线'}</span>`}${d.message?`<div class="text-muted" style="font-size:11px">${d.message}</div>`:''}</td>
      <td>${d.battery_level==null?'—':d.battery_level+'%'+(d.charging?' ⚡':'')}</td>
      <td>${d.resolution||'自动获取失败'}</td>
      <td><input class="queue-device-password" data-device="${d.id}" type="password" placeholder="${d.has_password?'已保存，留空保持':'未设置'}" style="width:150px"></td>
    </tr>`).join('')}</tbody></table></div>
    <div style="margin-top:8px"><button class="btn btn-sm btn-primary" onclick="saveQueueDevicePool()">保存设备池配置</button><span class="text-muted" style="margin-left:8px">分辨率、电量和连接状态由 ADB 自动读取。</span></div>`;
}

async function saveQueueDevicePool(){
  const devices = Array.from(document.querySelectorAll('.queue-device-password')).map(input=>({
    id: input.dataset.device,
    enabled: true,
    unlock_password: input.value.trim()
  }));
  const r = await api('POST','/api/playback-queue/devices',{devices});
  if(!r.ok){ alert(r.error||'设备池保存失败'); return; }
  alert('设备池配置已保存');
  loadQueueDevicePool();
}

async function stopQueue(){
  await api('POST','/api/playback-queue/stop');
  renderPlaybackQueue();
}

async function toggleAutoPlay(enabled){
  await api('POST','/api/playback-queue/toggle-auto',{auto_enabled:enabled});
}

async function removeFromQueue(taskId){
  if(!confirm('确定删除该任务？')) return;
  await api('DELETE','/api/playback-queue/remove/'+taskId);
  renderPlaybackQueue();
}

async function pinQueueTaskToTop(taskId){
  const r = await api('POST','/api/playback-queue/pin-top',{task_id:taskId});
  if(!r.ok){ alert(r.error||'置顶失败'); return; }
  await renderPlaybackQueue();
}

async function manualUnlockRateLimit(taskId){
  if(!confirm('确定手动解除该视频的 24 小时限流？\\n\\n这会清空它当前 24 小时内的刷播计数，冷却结束后系统会重新正常限流。')) return;
  const r = await api('POST','/api/playback-queue/manual-unlock/'+encodeURIComponent(taskId),{});
  if(!r.ok){ alert(r.error||'解除限流失败'); return; }
  alert(`已解除 ${r.bv} 的 24 小时限流，任务已恢复为等待执行`);
  renderPlaybackQueue();
}

async function archiveCompletedQueueTasks(){
  if(!confirm('确定归档所有已完成和已过期任务？归档后任务将从当前队列隐藏，但历史记录会保留。')) return;
  const r = await api('POST','/api/playback-queue/archive-done',{});
  if(!r.ok){ alert(r.error||'归档失败'); return; }
  alert(r.archived
    ? `已归档 ${r.archived} 个任务（完成 ${r.archived_done||0}，过期 ${r.archived_expired||0}）`
    : '当前没有可归档的已完成或已过期任务');
  renderPlaybackQueue();
}

async function sortQueueByDeadline(){
  const r = await api('POST','/api/playback-queue/sort-by-deadline',{});
  if(!r.ok){ alert(r.error||'按到期日排序失败'); return; }
  alert(`已按到期日更新 ${r.sorted||0} 个任务的优先级；之后可继续拖动手动排序`);
  renderPlaybackQueue();
}

async function refreshQueueViews(button){
  if(_queueViewsRefreshing) return;
  _queueViewsRefreshing = true;
  const original = button?.textContent || '🔄 刷新播放量';
  if(button){
    button.disabled = true;
    button.textContent = '⏳ 刷新中…';
    button.style.cursor = 'wait';
  }
  let shouldRender = false;
  try {
    const r = await api('GET','/api/playback-queue/views');
    if(!r.views) throw new Error(r.error || '接口未返回播放量');
    Object.entries(r.views).forEach(([bv, view])=>{
      _publishedStats[bv] = { ...(_publishedStats[bv] || {}), view };
    });
    try { localStorage.setItem(_STATS_CACHE_KEY, JSON.stringify(_publishedStats)); } catch(e) {}
    await api('POST','/api/published/stats/cache',{stats:r.views});
    alert(`播放量已刷新，校正 ${r.updated||0} 个任务的已完成次数`);
    shouldRender = true;
  } catch(e) {
    alert('刷新播放量失败：'+(e.message||e));
  } finally {
    _queueViewsRefreshing = false;
    if(shouldRender){
      await renderPlaybackQueue();
    } else if(button && document.body.contains(button)){
      button.disabled = false;
      button.textContent = original;
      button.style.cursor = '';
    }
  }
}

// 拖拽排序
function onQueueDragStart(e){
  _queueDragSrc = e.target.closest('tr');
  e.dataTransfer.effectAllowed = 'move';
  e.dataTransfer.setData('text/plain', _queueDragSrc.dataset.id);
  _queueDragSrc.style.opacity = '0.4';
}

function onQueueDragOver(e){
  e.preventDefault();
  e.dataTransfer.dropEffect = 'move';
  const tr = e.target.closest('tr');
  if(tr && tr !== _queueDragSrc){
    tr.style.borderTop = '2px solid #00a1d6';
  }
}

function onQueueDrop(e){
  e.preventDefault();
  const tr = e.target.closest('tr');
  if(!tr || tr === _queueDragSrc) return;
  tr.style.borderTop = '';

  const tbody = document.getElementById('queueTableBody');
  const rows = Array.from(tbody.querySelectorAll('tr'));
  const srcId = _queueDragSrc.dataset.id;
  const dstId = tr.dataset.id;
  const srcIdx = rows.findIndex(r=>r.dataset.id===srcId);
  const dstIdx = rows.findIndex(r=>r.dataset.id===dstId);

  if(srcIdx < dstIdx){
    tbody.insertBefore(_queueDragSrc, tr.nextSibling);
  } else {
    tbody.insertBefore(_queueDragSrc, tr);
  }

  // 保存新顺序
  const newOrder = Array.from(tbody.querySelectorAll('tr')).map(r=>r.dataset.id);
  api('POST','/api/playback-queue/reorder',{task_ids:newOrder});
}

function onQueueDragEnd(e){
  if(_queueDragSrc) _queueDragSrc.style.opacity = '1';
  _queueDragSrc = null;
  document.querySelectorAll('#queueTableBody tr').forEach(r=>r.style.borderTop='');
}

async function showAddManualBVDialog(){
  const m = document.getElementById('gameModal');
  m.innerHTML = `
    <div class="modal" style="max-width:400px">
      <h3>➕ 添加BV到队列</h3>
      <div class="field">
        <label>BV号</label>
        <input id="addBvInput" placeholder="BV1xx..." style="width:100%">
      </div>
      <div class="field">
        <label>目标刷播次数</label>
        <input id="addTargetInput" type="number" value="30" min="1" style="width:100%">
        <div class="text-muted" style="font-size:12px;margin-top:4px">本次需要新增的播放次数，不按 B 站当前总播放量抵扣。</div>
      </div>
      <div style="margin-top:12px;display:flex;gap:8px">
        <button class="btn btn-primary" onclick="confirmAddManualBV()">添加</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
      </div>
    </div>`;
  m.classList.add('open');
}

async function confirmAddManualBV(){
  const bv = document.getElementById('addBvInput').value.trim();
  const target = parseInt(document.getElementById('addTargetInput').value)||30;
  if(!bv){ alert('请填写BV号'); return; }
  const r = await api('POST','/api/playback-queue/add',{bv,target});
  if(r.ok){
    closeGameModal();
    alert(`已添加 ${bv}，目标刷播 ${r.actual_target} 次`);
    renderPlaybackQueue();
  } else {
    alert(r.error||'添加失败');
  }
}

async function showAddFromPlanDialog(){
  const m = document.getElementById('gameModal');
  m.innerHTML = `<div class="modal" style="max-width:500px"><h3>📝 从活动规划添加</h3><span class="loading"></span> 加载中...</div>`;
  m.classList.add('open');

  const [postings, published] = await Promise.all([
    api('GET','/api/side-postings'),
    api('GET','/api/published')
  ]);
  try {
    const shared = await api('GET','/api/published/stats');
    Object.assign(_publishedStats, shared.stats || {});
  } catch(e) {}

  const today = new Date().toISOString().slice(0,10);
  // 播放量采用缓存；查询由用户通过“手动刷新播放量”触发。

  // 过滤：有规划、不是"不参加"、未过期、有关联BV的活动
  const activities = (postings.activities||[]).filter(a=>{
    if(!a.plan || a.plan.length===0) return false;
    if(a.status==='不参加') return false;
    if(a.status==='已完成') return false;
    if(a.deadline && a.deadline < today) return false;
    // 检查是否有匹配的已发布视频
    const matched = published.filter(v=>{
      if(!v.topic_id || !v.upload_result?.bvid) return false;
      const topicIds = new Set((a.plan||[]).filter(t=>t.topic_id).map(t=>t.topic_id));
      if(!topicIds.has(v.topic_id)) return false;
      const pubDate = v.upload_result?.uploaded_at ? v.upload_result.uploaded_at.slice(0,10) : '';
      if(!pubDate) return false;
      const start = a.start_time ? a.start_time.slice(0,10) : '';
      const end = a.deadline || '';
      if(start && pubDate < start) return false;
      if(end && pubDate > end) return false;
      return true;
    });
    // 只在此选择列表中隐藏已满足投稿条件的活动；不依赖刷播任务状态。
    if(_isPostingConditionMet(a, matched)) return false;
    return matched.length > 0;
  });

  // 按截止日期升序排序（紧急的在前面）
  activities.sort((a,b)=>{
    const da = a.deadline || '9999-12-31';
    const db = b.deadline || '9999-12-31';
    return da < db ? -1 : da > db ? 1 : 0;
  });

  let html = `<div class="modal" style="max-width:500px">
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
      <h3 style="margin:0">📝 从活动规划添加</h3>
      <button class="btn btn-sm" style="background:#e8f4fd;color:#005c8a" onclick="refreshQueuePlanStats()">🔄 刷新播放量</button>
    </div>
    <p class="text-muted" style="font-size:13px">使用已缓存播放量判断投稿条件；需要最新数据时手动刷新。</p>
    <div style="max-height:400px;overflow:auto">`;

  for(const a of activities){
    const statusCls = a.status==='已完成' ? 'badge-done' : (a.status==='已投稿' ? 'badge-running' : 'badge-pending');
    const daysLeft = Math.ceil((new Date(a.deadline) - new Date()) / 86400000);
    const urgency = daysLeft <= 3 ? 'color:#dc3545;font-weight:600' : (daysLeft <= 7 ? 'color:#fd7e14' : '');
    html += `
      <div class="card" style="margin-bottom:8px;cursor:pointer" onclick="confirmAddFromPlan('${a.id}')">
        <div style="display:flex;justify-content:space-between;align-items:center">
          <div style="font-weight:600;font-size:14px">${a.name}</div>
          <span class="badge ${statusCls}" style="font-size:11px">${a.status}</span>
        </div>
        <div style="font-size:12px;color:#666;margin-top:4px">
          <span style="${urgency}">截止: ${a.deadline} (剩余${daysLeft}天)</span>
        </div>
      </div>`;
  }

  if(activities.length === 0){
    html += '<div class="msg msg-info">没有可添加的活动（已过滤不参加/过期/无关联BV的活动）</div>';
  }

  html += `</div>
    <div style="margin-top:12px">
      <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
    </div>
  </div>`;
  m.innerHTML = html;
}

async function refreshQueuePlanStats(){
  const m = document.getElementById('gameModal');
  m.innerHTML = `<div class="modal" style="max-width:500px"><h3>🔄 刷新播放量</h3><span class="loading"></span> 查询相关视频播放量...</div>`;
  try {
    const [postings, published] = await Promise.all([
      api('GET','/api/side-postings'),
      api('GET','/api/published')
    ]);
    const bvids = new Set();
    for(const a of (postings.activities||[])){
      for(const v of published){
        if(v.upload_result?.bvid && (a.plan||[]).some(t => t.topic_id && _isInTopic(v, t.topic_id, a))) bvids.add(v.upload_result.bvid);
      }
    }
    const list = Array.from(bvids);
    for(let i=0; i<list.length; i+=50){
      const batch = list.slice(i, i+50);
      const params = batch.map(bv => `bvid=${encodeURIComponent(bv)}`).join('&');
      const statsResp = await api('GET', `/api/published/stats?refresh=1&${params}`);
      Object.assign(_publishedStats, statsResp.stats || {});
    }
    try { localStorage.setItem(_STATS_CACHE_KEY, JSON.stringify(_publishedStats)); } catch(e) {}
    await showAddFromPlanDialog();
  } catch(e) {
    m.innerHTML = `<div class="modal" style="max-width:500px"><h3>❌ 刷新失败</h3><p>${e.message||'无法查询播放量'}</p><button class="btn" onclick="showAddFromPlanDialog()">返回</button></div>`;
  }
}

async function confirmAddFromPlan(activityId){
  const m = document.getElementById('gameModal');
  m.innerHTML = `<div class="modal" style="max-width:600px"><h3>⏳ 计算中</h3><span class="loading"></span> 正在读取播放量并按活动规划分配刷播数量...</div>`;
  m.classList.add('open');

  let r;
  try {
    r = await api('POST','/api/playback-queue/add-from-plan',{activity_id:activityId});
  } catch(e) {
    m.innerHTML = `<div class="modal" style="max-width:500px"><h3>❌ 计算失败</h3><p>${e.message}</p><button class="btn" onclick="closeGameModal()">关闭</button></div>`;
    return;
  }
  if(!r.ok){
    m.innerHTML = `<div class="modal" style="max-width:400px"><h3>❌ 失败</h3><p>${r.error}</p><button class="btn" onclick="closeGameModal()">关闭</button></div>`;
    return;
  }

  // 展示按活动规划播放目标计算出的确认弹窗
  const existingBvs = new Set(r.existing_bvs || []);
  let html = `<div class="modal" style="max-width:650px">
    <h3>📊 规划播放分配结果</h3>
    <div class="msg msg-info" style="font-size:13px;margin-bottom:12px">${r.reasoning||''}</div>
    ${existingBvs.size ? `<div class="msg msg-warning" style="font-size:13px;margin-bottom:12px">以下 BV 已在刷播队列中，本次确认不会重复添加：${Array.from(existingBvs).join('、')}</div>` : ''}
    <table>
      <thead><tr><th>BV号</th><th>当前播放</th><th>建议目标</th><th>修改</th></tr></thead>
      <tbody>`;

  for(const v of r.videos){
    const current = r.current_views[v.bv]||0;
    const alreadyQueued = existingBvs.has(v.bv);
    html += `
      <tr>
        <td><a href="https://www.bilibili.com/video/${v.bv}" target="_blank" style="color:#00a1d6">${v.bv}</a>${alreadyQueued ? ' <span style="color:#d97706;font-size:12px">（已在队列）</span>' : ''}</td>
        <td>${current.toLocaleString()}</td>
        <td>${v.target.toLocaleString()}</td>
        <td><input class="plan-target" data-bv="${v.bv}" data-current="${current}" type="number" min="0" value="${v.target}" ${alreadyQueued ? 'disabled' : ''} style="width:80px;padding:4px;border:1px solid #d0d5dd;border-radius:4px"></td>
      </tr>`;
  }

  html += `</tbody></table>
    <div style="margin-top:12px;display:flex;gap:8px">
      <button class="btn btn-primary" onclick="confirmPlanTargets('${activityId}','${r.activity_name||''}')">✅ 确认添加</button>
      <button class="btn" style="background:#eee" onclick="closeGameModal()">取消</button>
    </div>
  </div>`;
  m.innerHTML = html;
}

async function confirmPlanTargets(activityId, activityName){
  const inputs = document.querySelectorAll('.plan-target');
  const videos = [];
  inputs.forEach(inp=>{
    videos.push({bv:inp.dataset.bv, target:parseInt(inp.value)||0, baseline_views:parseInt(inp.dataset.current)||0});
  });

  const r = await api('POST','/api/playback-queue/confirm-from-plan',{
    activity_id:activityId,
    activity_name:activityName,
    videos
  });

  if(r.ok){
    if(r.skipped && r.skipped.length){
      alert(`已添加 ${r.added||0} 个任务；以下 BV 已在刷播队列中，已跳过：\n${r.skipped.join('\n')}`);
    } else {
      alert(`已添加 ${r.added||0} 个刷播任务`);
    }
    closeGameModal();
    renderPlaybackQueue();
  } else {
    alert(r.error||'添加失败');
  }
}

function escapeQueueLogHtml(value){
  return String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
}

function formatQueueLogLine(line){
  const raw = String(line || '').trim();
  const match = raw.match(/^\[([^\]]+)\]\s*(?:【([^】]+)】\s*)?(.*)$/);
  const time = match ? match[1] : '';
  const event = match?.[2] || '系统信息';
  const body = match ? match[3] : raw;
  const fields = [];
  body.split('|').forEach(part => {
    const text = part.trim();
    const field = text.match(/^([^=：:]+)[=：:](.*)$/);
    if(field) fields.push({name:field[1].trim(), value:field[2].trim()});
    else if(text) fields.push({name:'信息', value:text});
  });
  const eventText = `${event} ${body}`;
  const tone = eventText.includes('失败') || eventText.includes('停止') ? 'danger'
    : eventText.includes('完成') || eventText.includes('恢复成功') ? 'success'
    : eventText.includes('启动') || eventText.includes('重连') ? 'info'
    : eventText.includes('休息') ? 'warning' : 'muted';
  return `<div class="queue-log-item ${tone}">
    <div class="queue-log-head"><span class="queue-log-time">${escapeQueueLogHtml(time)}</span><span class="queue-log-event">${escapeQueueLogHtml(event)}</span></div>
    <div class="queue-log-fields">${fields.map(f=>`<span class="queue-log-field"><b>${escapeQueueLogHtml(f.name)}</b><span>${escapeQueueLogHtml(f.value)}</span></span>`).join('')}</div>
  </div>`;
}

async function showQueueLog(){
  const r = await api('GET','/api/playback-queue/log');
  const m = document.getElementById('gameModal');
  const lines = r.lines || [];
  const formatted = lines.length ? lines.map(formatQueueLogLine).join('') : '<div class="queue-log-empty">暂无日志</div>';
  const raw = escapeQueueLogHtml(lines.join(''));
  m.innerHTML = `
    <div class="modal" style="max-width:1100px;width:94%">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:12px"><h3 style="margin:0;font-size:15px">📋 队列日志</h3><span class="text-muted" style="font-size:12px">最近 ${lines.length} 条</span></div>
      <div class="queue-log-list">${formatted}</div>
      <details style="margin-top:12px"><summary class="text-muted" style="cursor:pointer">查看原始日志</summary><pre style="background:#1e1e1e;color:#d4d4d4;padding:12px;border-radius:4px;font-size:11px;line-height:1.5;max-height:260px;overflow:auto;white-space:pre-wrap;word-break:break-all;margin:8px 0 0">${raw || '(空)'}</pre></details>
      <div style="margin-top:12px;display:flex;gap:8px;justify-content:flex-end">
        <button class="btn" style="background:#eee" onclick="showQueueLog()">🔄 刷新</button>
        <button class="btn" style="background:#eee" onclick="closeGameModal()">关闭</button>
      </div>
    </div>`;
  m.classList.add('open');
}

// ── Import Edited ──
async function renderImportEdited(){
  render(`
    ${workspaceTabs([['/segments','待发布','segments'],['/segments?tab=import-edited','导入已剪辑','import-edited'],['/segments?tab=published','已发布','published']],'import-edited')}
    <div class="page-title">📥 导入已剪辑</div>
    <div class="card">
      <p class="text-muted" style="margin-bottom:12px">扫描「已剪辑」目录下手动放入的成品视频，将其导入为待发布片段。</p>
      <button class="btn btn-success" onclick="doImportEdited()" id="importBtn">🔍 扫描并导入</button>
      <div id="importResult" class="mt-12" style="display:none"></div>
    </div>
  `);
}

async function doImportEdited(){
  const btn = document.getElementById('importBtn');
  btn.disabled = true;
  btn.innerHTML = '<span class="loading"></span> 扫描中...';
  const el = document.getElementById('importResult');
  el.style.display = '';
  el.innerHTML = '';

  const r = await api('POST','/api/import-edited');
  btn.disabled = false;
  btn.textContent = '🔍 扫描并导入';

  if(r.error){
    el.innerHTML = '<div class="msg msg-error">❌ 导入失败：'+r.error+'</div>';
    return;
  }

  let html = '<div class="msg msg-success">✅ 导入完成！共发现 '+r.total_found+' 个视频，新增 '+r.total_imported+' 个片段。</div>';
  html += '<div style="margin-top:12px;margin-bottom:8px"><a href="/segments" class="btn btn-primary">📤 前往待发布页面编辑</a></div>';

  for(const group of r.groups){
    const dirName = group.directory;
    const count = group.files.length;
    const imported = group.files.filter(f=>f.imported).length;
    html += '<div class="card" style="margin-top:8px">';
    html += '<h2 style="font-size:15px;font-weight:600;margin-bottom:8px">📁 '+dirName+'（'+imported+'/'+count+' 已导入）</h2>';
    html += '<table><thead><tr><th>文件名</th><th>大小</th><th>推测游戏</th><th>状态</th></tr></thead><tbody>';
    for(const f of group.files){
      const statusBadge = f.imported ? '<span class="badge badge-done">已导入</span>' : '<span class="badge badge-pending">已存在</span>';
      html += '<tr><td style="max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="'+f.file_name+'">'+f.file_name+'</td><td>'+fmtSize(f.file_size)+'</td><td>'+f.game_type+'</td><td>'+statusBadge+'</td></tr>';
    }
    html += '</tbody></table></div>';
  }

  el.innerHTML = html;
}

// ── B站投稿加入合集 ──
let _bilibiliCollectionBindingsScan=null, _bilibiliCollectionBindingsPlan=null;
function renderBilibiliCollectionBindings(){
  render(`<div class="page-title">🔗 投稿入合集
    <button class="btn btn-primary" onclick="scanBilibiliCollectionBindings('incremental')">⚡ 增量扫描</button>
    <button class="btn" onclick="scanBilibiliCollectionBindings('full')">🔍 全量扫描所有投稿</button>
    <button class="btn btn-success" onclick="applyBilibiliCollectionBindings()">🚀 确认并批量加入</button>
  </div><div class="card"><div style="color:#667085;line-height:1.7">按投稿标题中第一个数字前的名称匹配现有合集，并排除已经在合集中的投稿。首次建议执行「全量扫描所有投稿」，后续可用增量扫描前两页。扫描结果会缓存，加入前可人工审核；不需要的合集可直接整组忽略。</div></div>
  <div class="card"><div id="biliBindingSummary"><span class="text-muted">正在读取上次扫描记录...</span></div><div id="biliBindingResult"></div></div><div class="card"><h3>🚫 已忽略投稿</h3><div id="biliBindingBlacklist"><span class="text-muted">暂无黑名单。</span></div></div>`);
  loadSavedBilibiliCollectionBindings();
}
function _bindingSelected(){return Array.from(document.querySelectorAll('.bili-binding-check:checked')).map(x=>x.value)}
function renderBilibiliCollectionBindingsResult(scan,plan){
  const el=document.getElementById('biliBindingResult'), sum=document.getElementById('biliBindingSummary'); if(!el)return;
  plan=plan||{selected:[],blacklist:[],blacklist_collections:[],applied:[]}; _bilibiliCollectionBindingsPlan=plan;
  if(!scan.has_scan){el.innerHTML='<div class="msg msg-info">尚未扫描，请选择增量或全量扫描。</div>';renderBiliBindingBlacklist(scan,plan);return}
  if(!scan.ok){el.innerHTML='<div class="msg msg-error">❌ 扫描失败：'+_collectionText(scan.error||'未知错误')+'</div>';return}
  const blocked=new Set((plan.blacklist||[])), blockedCollections=new Set((plan.blacklist_collections||[]).map(String)), applied=new Set(plan.applied||[]);
  const rows=(scan.relations||[]).filter(x=>!blocked.has(x.key)&&!blockedCollections.has(String(x.season_id))&&!applied.has(x.key));
  const joined=(scan.collections||[]).flatMap(x=>(x.episodes||[]).map(ep=>({...ep,collection_name:x.name,season_id:x.season_id})));
  if(sum)sum.innerHTML='<div class="stats"><div class="stat-card"><div class="num">'+Number(scan.videos_count||0)+'</div><div class="label">全部投稿</div></div><div class="stat-card"><div class="num">'+Number(scan.collections_count||0)+'</div><div class="label">合集</div></div><div class="stat-card"><div class="num">'+rows.length+'</div><div class="label">待加入投稿</div></div><div class="stat-card"><div class="num">'+joined.length+'</div><div class="label">已加入投稿</div></div></div>';
  if(!rows.length && !joined.length){el.innerHTML='<div class="msg msg-success">✅ 没有投稿关联数据，请先执行全量扫描。</div>';renderBiliBindingBlacklist(scan,plan);return}
  const selected=new Set(plan.selected||[]);
  const bindingNumber=x=>{const m=String(x.title||'').match(/\d+/);return m?Number(m[0]):Number.MAX_SAFE_INTEGER};
  const groups={}; rows.forEach(x=>{const k=x.season_id+'|'+x.collection_name;(groups[k]||(groups[k]=[])).push(x)});
  Object.values(groups).forEach(g=>g.sort((a,b)=>bindingNumber(a)-bindingNumber(b)||String(a.title).localeCompare(String(b.title),'zh-CN')));
  const collectionMap={}; (scan.collections||[]).forEach(x=>{collectionMap[String(x.season_id)]=x});
  const grouped={};
  (scan.collections||[]).forEach(c=>{const k=c.season_id+'|'+c.name;grouped[k]={season_id:c.season_id,collection_name:c.name,pending:[],members:c.episodes||[]}});
  rows.forEach(x=>{const k=x.season_id+'|'+x.collection_name;(grouped[k]||(grouped[k]={season_id:x.season_id,collection_name:x.collection_name,pending:[],members:[]})).pending.push(x)});
  const collectionGroups=Object.values(grouped).filter(g=>g.pending.length>0).sort((a,b)=>{const av=a.pending[0]||{};const bv=b.pending[0]||{};return bindingNumber(av)-bindingNumber(bv)||String(a.collection_name).localeCompare(String(b.collection_name),'zh-CN')});
  let html='<div class="text-muted" style="margin:10px 0">上次扫描：'+_collectionText(scan.scanned_at||'未知')+'；每个合集内左侧为待加入，右侧为已加入。</div><div class="mb-12 flex"><button class="btn" onclick="toggleBiliBindingChecks(true)">全部选中</button><button class="btn" onclick="toggleBiliBindingChecks(false)">全部取消</button><button class="btn" onclick="blacklistBiliBindings()">忽略选中</button></div>';
  collectionGroups.forEach((group,gi)=>{
    const groupId='binding_group_'+gi;
    const pending=group.pending.sort((a,b)=>bindingNumber(a)-bindingNumber(b)||String(a.title).localeCompare(String(b.title),'zh-CN'));
    const members=group.members.sort((a,b)=>bindingNumber(a)-bindingNumber(b));
    html+='<div class="card" style="margin:14px 0;padding:12px;border:1px solid #e4e7ec"><div class="flex" style="align-items:center;justify-content:space-between"><div><strong>📚 '+_collectionText(group.collection_name)+'</strong><span class="text-muted" style="margin-left:8px">待加入 '+pending.length+' 个 · 已加入 '+members.length+' 个</span></div>'+(pending.length?'<div><button class="btn" onclick="toggleBiliBindingGroup(\''+groupId+'\',true)">全选本组</button><button class="btn" onclick="toggleBiliBindingGroup(\''+groupId+'\',false)">取消本组</button><button class="btn btn-danger" data-season-id="'+_collectionText(group.season_id)+'" data-collection-name="'+_collectionText(group.collection_name)+'" onclick="blacklistBiliBindingCollection(this.dataset.seasonId,this.dataset.collectionName)">忽略整个合集</button></div>':'')+'</div><div style="display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:14px;margin-top:10px"><div><h4 style="margin:4px 0 8px">⏳ 待加入</h4><div style="max-height:420px;overflow-y:auto">'+(pending.length?'<table><thead><tr><th>选择</th><th>投稿标题</th><th>BV号</th></tr></thead><tbody>'+pending.map(x=>'<tr><td><input class="bili-binding-check" data-group="'+groupId+'" type="checkbox" value="'+_collectionText(x.key)+'" '+(selected.has(x.key)?'checked':'')+' onchange="saveBiliBindingSelection()"></td><td>'+_collectionText(x.title)+'</td><td>'+_collectionText(x.bvid)+'</td></tr>').join('')+'</tbody></table>':'<span class="text-muted">暂无待加入投稿</span>')+'</div></div><div><h4 style="margin:4px 0 8px">✅ 已加入</h4><div style="max-height:420px;overflow-y:auto">'+(members.length?members.map(x=>'<div style="padding:5px 0;font-size:13px;border-bottom:1px solid #f2f4f7"><span class="badge badge-done">已加入</span> '+_collectionText(x.title||x.archiveTitle||x.videoTitle||'')+' <span class="text-muted">'+_collectionText(x.bvid||'')+'</span></div>').join(''):'<span class="text-muted">暂无已加入投稿</span>')+'</div></div></div></div>';
  });
  el.innerHTML=html;
  renderBiliBindingBlacklist(scan,plan);
}
async function loadSavedBilibiliCollectionBindings(){const [scan,plan]=await Promise.all([api('GET','/api/bilibili/collection-bindings/scan'),api('GET','/api/bilibili/collection-bindings/plan')]);_bilibiliCollectionBindingsScan=scan;_bilibiliCollectionBindingsPlan=plan;renderBilibiliCollectionBindingsResult(scan,plan)}
async function scanBilibiliCollectionBindings(mode){const el=document.getElementById('biliBindingResult');if(el)el.innerHTML='<span class="loading"></span> 扫描投稿与合集，请稍候...';const scan=await api('POST','/api/bilibili/collection-bindings/scan',{mode});const plan=await api('GET','/api/bilibili/collection-bindings/plan');_bilibiliCollectionBindingsScan=scan;_bilibiliCollectionBindingsPlan=plan;renderBilibiliCollectionBindingsResult(scan,plan)}
function toggleBiliBindingChecks(v){document.querySelectorAll('.bili-binding-check').forEach(x=>x.checked=v);saveBiliBindingSelection()}
function toggleBiliBindingGroup(groupId,v){document.querySelectorAll('.bili-binding-check').forEach(x=>{if(x.dataset.group===groupId)x.checked=v});saveBiliBindingSelection()}
function renderBiliBindingBlacklist(scan,plan){const el=document.getElementById('biliBindingBlacklist');if(!el)return;const map={},collectionMap={};(scan.relations||[]).forEach(x=>map[x.key]=x);(scan.collections||[]).forEach(x=>collectionMap[String(x.season_id)]=x);const collectionIds=(plan.blacklist_collections||[]).map(String),blockedCollections=new Set(collectionIds);const collectionBadges=collectionIds.map(id=>{const c=collectionMap[id]||{},pending=(scan.relations||[]).filter(x=>String(x.season_id)===id).length;return '<span class="badge badge-pending" style="margin:4px;display:inline-block">📚 整个合集：'+_collectionText(c.name||id)+'（待加入 '+pending+' 个） <button class="btn" style="padding:1px 5px;margin-left:4px" data-season-id="'+_collectionText(id)+'" onclick="restoreBiliBindingCollection(this.dataset.seasonId)">恢复</button></span>'});const names=(plan.blacklist||[]).filter(k=>!blockedCollections.has(String((map[k]||{}).season_id)));const relationBadges=names.map(k=>{const x=map[k]||{};return '<span class="badge badge-pending" style="margin:4px;display:inline-block">'+_collectionText(x.title||k)+' → '+_collectionText(x.collection_name||'未知合集')+' <button class="btn" style="padding:1px 5px;margin-left:4px" data-key="'+_collectionText(k)+'" onclick="restoreBiliBinding(this.dataset.key)">恢复</button></span>'});const badges=collectionBadges.concat(relationBadges);el.innerHTML=badges.length?badges.join(''):'<span class="text-muted">暂无黑名单。</span>'}
async function restoreBiliBinding(key){const r=await api('POST','/api/bilibili/collection-bindings/plan',{blacklist_remove:[key]});if(r.ok){_bilibiliCollectionBindingsPlan=r;renderBilibiliCollectionBindingsResult(_bilibiliCollectionBindingsScan,r)}}
async function blacklistBiliBindingCollection(seasonId,name){if(!seasonId)return;if(!confirm('确认忽略合集「'+name+'」？该合集当前及后续扫描出的待加入投稿都不会再显示或加入。'))return;const r=await api('POST','/api/bilibili/collection-bindings/plan',{blacklist_collections_add:[seasonId]});if(r.ok){_bilibiliCollectionBindingsPlan=r;renderBilibiliCollectionBindingsResult(_bilibiliCollectionBindingsScan,r)}}
async function restoreBiliBindingCollection(seasonId){const r=await api('POST','/api/bilibili/collection-bindings/plan',{blacklist_collections_remove:[seasonId]});if(r.ok){_bilibiliCollectionBindingsPlan=r;renderBilibiliCollectionBindingsResult(_bilibiliCollectionBindingsScan,r)}}
async function saveBiliBindingSelection(){const r=await api('POST','/api/bilibili/collection-bindings/plan',{selected:_bindingSelected()});if(r.ok)_bilibiliCollectionBindingsPlan=r}
async function blacklistBiliBindings(){const keys=_bindingSelected();if(!keys.length){alert('请先选择要忽略的关系');return}const r=await api('POST','/api/bilibili/collection-bindings/plan',{blacklist_add:keys,selected:[]});if(r.ok){_bilibiliCollectionBindingsPlan=r;renderBilibiliCollectionBindingsResult(_bilibiliCollectionBindingsScan,r)}}
async function applyBilibiliCollectionBindings(){const keys=_bindingSelected().length?_bindingSelected():((_bilibiliCollectionBindingsPlan||{}).selected||[]);if(!keys.length){alert('请先选择要加入的投稿');return}if(!confirm('确认将 '+keys.length+' 个投稿加入对应合集？'))return;const r=await api('POST','/api/bilibili/collection-bindings/apply',{keys});alert((r.results||[]).map(x=>x.title+' → '+(x.status==='added'?'成功':'失败：'+(x.error||''))).join('\n'));const plan=await api('GET','/api/bilibili/collection-bindings/plan');_bilibiliCollectionBindingsPlan=plan;renderBilibiliCollectionBindingsResult(_bilibiliCollectionBindingsScan,plan)}

// ── B站投稿合集 ──
let _bilibiliCollectionsScan = null;
let _bilibiliCollectionsPlan = null;

function _collectionText(value){
  return String(value ?? '').replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function _biliNameKey(value){return String(value??'').trim().replace(/\s+/g,' ').toLowerCase()}

async function renderBilibiliCollections(){
  render(`
    <div class="page-title">📚 待创建合集
      <button class="btn btn-primary" onclick="scanBilibiliCollections('incremental')" style="vertical-align:middle;margin-left:12px" id="biliCollectionsIncrementalBtn">⚡ 增量扫描</button>
      <button class="btn" onclick="scanBilibiliCollections('full')" style="vertical-align:middle;margin-left:8px" id="biliCollectionsFullBtn">🔍 全量扫描</button>
      <button class="btn btn-success" onclick="prepareBilibiliCollectionCovers()" style="vertical-align:middle;margin-left:8px" id="biliCollectionsCoverBtn">🖼️ 获取选中封面</button>
      <button class="btn btn-primary" onclick="createBilibiliCollections()" style="vertical-align:middle;margin-left:8px" id="biliCollectionsCreateBtn">🚀 确认并批量创建</button>
    </div>
    <div class="card">
      <div style="color:#667085;line-height:1.7">
        根据 B站投稿标题提取合集名称：取标题中第一个数字前的内容，并过滤已经存在的合集。
        扫描会分页读取投稿列表，可能需要一些时间。
      </div>
    </div>
    <div class="card" id="biliCollectionsSummary" style="display:none">
      <div class="stats" id="biliCollectionsSummaryInner"></div>
    </div>
    <div class="card">
      <h2>1. 选择要创建的合集</h2>
      <div id="biliCollectionsResult"><span class="text-muted">正在读取上次扫描记录...</span></div>
    </div>
    <div class="card">
      <h2>2. 封面确认</h2>
      <div id="biliCollectionsCovers"><span class="text-muted">先选择合集并获取投稿封面。</span></div>
    </div>
    <div class="card">
      <h2>黑名单</h2>
      <div id="biliCollectionsBlacklist"><span class="text-muted">暂无黑名单。</span></div>
    </div>
  `);
  loadSavedBilibiliCollections();
}

function _biliSelectedNames(){
  return Array.from(document.querySelectorAll('.bili-collection-check:checked')).map(x=>x.value);
}

function renderBilibiliCollectionResult(r, plan){
  const result=document.getElementById('biliCollectionsResult');
  const summary=document.getElementById('biliCollectionsSummary');
  if(!result)return;
  _bilibiliCollectionsPlan=plan||{selected:[],blacklist:[],items:{}};
  if(!r.has_scan){
    if(summary)summary.style.display='none';
    result.innerHTML='<div class="msg msg-info">尚未扫描。请手动选择「增量扫描」或「全量扫描」。</div>';
    return;
  }
  if(!r.ok){
    result.innerHTML='<div class="msg msg-error">❌ 扫描失败：'+_collectionText(r.error||'未知错误')+'</div>';
    return;
  }
  const blacklist=new Set((_bilibiliCollectionsPlan.blacklist||[]).map(_collectionText));
  const created=new Set(Object.values(_bilibiliCollectionsPlan.items||{}).filter(x=>x.status==='created'&&x.season_id).map(x=>_biliNameKey(x.name)));
  const suggestions=(Array.isArray(r.suggestions)?r.suggestions:[]).filter(x=>!blacklist.has(_collectionText(x))&&!created.has(_biliNameKey(x)));
  const existing=Array.isArray(r.existing)?r.existing:[];
  if(summary){
    summary.style.display='';
    document.getElementById('biliCollectionsSummaryInner').innerHTML=
      '<div class="stat-card"><div class="num">'+Number(r.titles_scanned||0)+'</div><div class="label">本次扫描投稿</div></div>'+
      '<div class="stat-card"><div class="num">'+existing.length+'</div><div class="label">现有合集</div></div>'+
      '<div class="stat-card"><div class="num">'+suggestions.length+'</div><div class="label">待创建合集</div></div>';
  }
  const mode=r.scan_mode==='full'?'全量':'增量';
  const time=r.scanned_at?_collectionText(r.scanned_at):'未知时间';
  const tip='<div class="text-muted" style="margin-bottom:12px">上次扫描：'+mode+' · '+time+' · 投稿第 '+Number(r.video_pages_scanned||0)+' 页</div>';
  if(!suggestions.length){
    result.innerHTML=tip+'<div class="msg msg-success">✅ 没有发现需要创建的新合集。</div>';
    renderBilibiliCollectionBlacklist(_bilibiliCollectionsPlan);
    return;
  }
  const selected=new Set((_bilibiliCollectionsPlan.selected||[]).map(_collectionText));
  result.innerHTML=tip+`<div class="mb-12 flex"><button class="btn" onclick="toggleBiliCollectionChecks(true)">全选</button><button class="btn" onclick="toggleBiliCollectionChecks(false)">全不选</button><button class="btn" onclick="ignoreBiliSelected()">加入黑名单</button></div>`+
    '<table><thead><tr><th>选择</th><th>合集名称</th><th>状态</th></tr></thead><tbody>'+suggestions.map(name=>{
      const item=(_bilibiliCollectionsPlan.items||{})[_biliNameKey(name)]||{};
      const status=item.status==='created'?'已创建':item.status==='ready'?'封面已确认':'待处理';
      return '<tr><td><input class="bili-collection-check" type="checkbox" value="'+_collectionText(name)+'" '+(selected.has(_collectionText(name))?'checked':'')+' onchange="saveBiliSelected()"></td><td>'+_collectionText(name)+'</td><td>'+status+'</td></tr>';
    }).join('')+'</tbody></table>';
  renderBilibiliCollectionBlacklist(_bilibiliCollectionsPlan);
}

function toggleBiliCollectionChecks(checked){document.querySelectorAll('.bili-collection-check').forEach(x=>x.checked=checked);saveBiliSelected()}

async function saveBiliSelected(){
  const r=await api('POST','/api/bilibili/collections/plan',{selected:_biliSelectedNames()});
  if(r.ok)_bilibiliCollectionsPlan=r;
}

async function ignoreBiliSelected(){
  const names=_biliSelectedNames();
  if(!names.length){alert('请先选择要加入黑名单的合集');return}
  const r=await api('POST','/api/bilibili/collections/plan',{blacklist_add:names,selected:[]});
  if(r.ok){_bilibiliCollectionsPlan=r;renderBilibiliCollectionResult(_bilibiliCollectionsScan,r)}
}

function renderBilibiliCollectionBlacklist(plan){
  const el=document.getElementById('biliCollectionsBlacklist'); if(!el)return;
  const names=plan.blacklist||[];
  el.innerHTML=names.length?names.map(name=>'<span class="badge badge-pending" style="margin:4px;display:inline-block">'+_collectionText(name)+' <button class="btn" style="padding:1px 5px;margin-left:4px" onclick="removeBiliBlacklist(\''+_collectionText(name).replace(/'/g,"\\'")+ '\')">恢复</button></span>').join(''):'<span class="text-muted">暂无黑名单。</span>';
}

async function removeBiliBlacklist(name){
  const r=await api('POST','/api/bilibili/collections/plan',{blacklist_remove:[name]});
  if(r.ok){_bilibiliCollectionsPlan=r;renderBilibiliCollectionResult(_bilibiliCollectionsScan,r)}
}

async function loadSavedBilibiliCollections(){
  const result=document.getElementById('biliCollectionsResult');
  try{
    const [r,plan]=await Promise.all([api('GET','/api/bilibili/missing-collections'),api('GET','/api/bilibili/collections/plan')]);
    _bilibiliCollectionsScan=r; _bilibiliCollectionsPlan=plan;
    renderBilibiliCollectionResult(r,plan);
    renderBilibiliCollectionCovers(plan);
  }catch(e){
    if(result)result.innerHTML='<div class="msg msg-error">❌ 读取上次记录失败：'+_collectionText(e.message)+'</div>';
  }
}

async function scanBilibiliCollections(mode){
  const buttons=[document.getElementById('biliCollectionsIncrementalBtn'),document.getElementById('biliCollectionsFullBtn')];
  const result=document.getElementById('biliCollectionsResult');
  if(!result)return;
  buttons.forEach(btn=>{if(btn){btn.disabled=true;}});
  result.innerHTML='<span class="loading"></span> <span class="text-muted">正在执行'+(mode==='full'?'全量':'增量')+'扫描，请稍候...</span>';
  try{
    const r=await api('POST','/api/bilibili/missing-collections',{mode});
    const plan=await api('GET','/api/bilibili/collections/plan');
    _bilibiliCollectionsScan=r; _bilibiliCollectionsPlan=plan;
    renderBilibiliCollectionResult(r,plan); renderBilibiliCollectionCovers(plan);
  }catch(e){
    result.innerHTML='<div class="msg msg-error">❌ 请求失败：'+_collectionText(e.message)+'</div>';
  }finally{
    buttons.forEach(btn=>{if(btn){btn.disabled=false;}});
  }
}

function renderBilibiliCollectionCovers(plan){
  const el=document.getElementById('biliCollectionsCovers'); if(!el)return;
  const items=Object.values((plan||{}).items||{}).filter(x=>(plan.selected||[]).includes(x.name));
  if(!items.length){el.innerHTML='<span class="text-muted">先选择合集并获取投稿封面。</span>';return}
  el.innerHTML='<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px">'+items.map(x=>
    '<div class="card" style="margin:0;padding:10px"><div style="font-weight:600;margin-bottom:8px">'+_collectionText(x.name)+'</div>'+((x.cover_url||x.source_local_cover||x.cover_path)?'<img src="/api/bilibili/collections/cover?name='+encodeURIComponent(x.name)+'&v='+encodeURIComponent(x.source_local_cover||x.cover_path||x.cover_url||'')+'" alt="'+_collectionText(x.name)+'封面" style="width:100%;aspect-ratio:1146/717;object-fit:cover;border-radius:5px">':'<div class="msg msg-error">❌ '+_collectionText(x.error||'没有封面')+'</div>')+'<div class="text-muted" style="margin-top:6px;font-size:12px">来源：'+_collectionText(x.source_title||'无')+' '+_collectionText(x.source_bvid||'')+'</div><div style="margin-top:6px"><button class="btn" style="margin-left:6px" data-name="'+_collectionText(x.name)+'" onclick="chooseBilibiliCollectionCover(this.dataset.name)">选择封面</button></div><div id="biliCoverOptions_'+encodeURIComponent(x.name).replace(/%/g,'_')+'" style="margin-top:8px"></div></div>'
  ).join('')+'</div>';
}

async function chooseBilibiliCollectionCover(name){
  const id='biliCoverOptions_'+encodeURIComponent(name).replace(/%/g,'_');
  const el=document.getElementById(id); if(!el)return;
  el.innerHTML='<span class="text-muted">读取本地截图...</span>';
  const r=await api('GET','/api/bilibili/collections/cover-options?name='+encodeURIComponent(name));
  if(!r.ok){el.innerHTML='<div class="msg msg-error">❌ '+_collectionText(r.error||'没有找到本地截图')+'</div>';return}
  el.innerHTML='<div class="text-muted" style="margin-bottom:6px">选择一张本地截图：</div><div style="display:grid;grid-template-columns:repeat(5,1fr);gap:6px">'+(r.options||[]).map((x,i)=>'<button class="btn" style="padding:2px;border:'+(x.selected?'2px solid #00aeec':'1px solid #ddd')+'" title="第'+(i+1)+'张" data-name="'+_collectionText(name)+'" data-index="'+i+'" onclick="selectBilibiliCollectionCover(this.dataset.name,Number(this.dataset.index))"><img src="'+x.url+'" style="width:100%;aspect-ratio:1;object-fit:cover;display:block"><span style="font-size:11px">第'+(i+1)+'张</span></button>').join('')+'</div>';
}

async function selectBilibiliCollectionCover(name,index){
  const r=await api('POST','/api/bilibili/collections/cover-select',{name,index});
  if(!r.ok){alert(r.error||'封面选择失败');return}
  const plan=await api('GET','/api/bilibili/collections/plan'); _bilibiliCollectionsPlan=plan; renderBilibiliCollectionCovers(plan); renderBilibiliCollectionResult(_bilibiliCollectionsScan,plan);
}

async function prepareBilibiliCollectionCovers(){
  const names=_biliSelectedNames();
  if(!names.length){alert('请先选择要创建的合集');return}
  const btn=document.getElementById('biliCollectionsCoverBtn'); if(btn){btn.disabled=true;btn.textContent='准备封面中...'}
  try{
    const r=await api('POST','/api/bilibili/collections/covers/prepare',{names});
    if(!r.ok){alert(r.error||'封面准备失败');return}
    const plan=await api('GET','/api/bilibili/collections/plan'); _bilibiliCollectionsPlan=plan; renderBilibiliCollectionCovers(plan); renderBilibiliCollectionResult(_bilibiliCollectionsScan,plan);
  }finally{if(btn){btn.disabled=false;btn.textContent='🖼️ 获取选中封面'}}
}

async function createBilibiliCollections(){
  const names=_biliSelectedNames().length?_biliSelectedNames():((_bilibiliCollectionsPlan||{}).selected||[]);
  if(!names.length){alert('请先选择要创建的合集');return}
  if(!confirm('确认创建 '+names.length+' 个合集？\n封面确认后将实际修改 B站账号内容。'))return;
  const btn=document.getElementById('biliCollectionsCreateBtn'); if(btn){btn.disabled=true;btn.textContent='创建中...'}
  try{
    const r=await api('POST','/api/bilibili/collections/create-batch',{names});
    if(!r.ok){alert(r.error||'批量创建失败');return}
    alert((r.results||[]).map(x=>x.name+'：'+(x.status==='created'?'创建成功':'失败 '+x.error)).join('\n'));
    const plan=await api('GET','/api/bilibili/collections/plan'); _bilibiliCollectionsPlan=plan; renderBilibiliCollectionResult(_bilibiliCollectionsScan,plan); renderBilibiliCollectionCovers(plan);
  }finally{if(btn){btn.disabled=false;btn.textContent='🚀 确认并批量创建'}}
}

// ── B站收益 ──
let _earnData = null;
let _earnSort = 'time';
let _earnFilter = '';
let _earnPicker = null;

async function renderEarnings(){
  render(`
    <div class="page-title">💰 B站收益
      <button class="btn btn-primary" onclick="loadEarnings()" style="vertical-align:middle;margin-left:12px" id="earnRefreshBtn">🔄 加载收益</button>
    </div>
    <div class="card" id="earnSummary" style="display:none">
      <h2>汇总</h2>
      <div class="stats" id="earnSummaryInner"></div>
    </div>
    <div class="card">
      <div class="mb-12 flex" id="earnFilters" style="display:none">
        <input id="earnSearch" placeholder="搜索收益或关联活动..." style="padding:6px 10px;border:1px solid #d0d5dd;border-radius:6px;font-size:13px;width:220px" oninput="_earnFilter=this.value;renderEarnTable()">
        <button class="btn ${_earnSort==='time'?'btn-primary':''}" onclick="_earnSort='time';renderEarnTable()">⏰ 按时间</button>
        <button class="btn ${_earnSort==='amount'?'btn-primary':''}" onclick="_earnSort='amount';renderEarnTable()">💰 按金额</button>
      </div>
      <p class="text-muted" style="font-size:12px;margin-bottom:10px">按收益名称关键词自动匹配活动；输入关键词可模糊搜索全部活动（含已过期），选择后自动保存。手动选择优先于自动匹配。</p>
      <div class="table-wrap" id="earnTable"><div class="text-muted" style="padding:12px">点击「🔄 加载收益」从 B站拉取活动收益明细</div></div>
    </div>
  `);
  if(_earnData) renderEarnUI(_earnData);
  else {
    try {
      const cached = await api('GET','/api/earnings/shell');
      if(cached.ok && cached.items.length){ _earnData=cached; renderEarnUI(cached); }
      else await loadEarnings();
    } catch(e){ await loadEarnings(); }
  }
}

async function loadEarnings(){
  const btn = document.getElementById('earnRefreshBtn');
  if(btn) btn.disabled = true;
  const table = document.getElementById('earnTable');
  if(table) table.innerHTML = '<span class="loading"></span> <span class="text-muted">拉取中...</span>';
  try{
    const r = await api('POST','/api/earnings/shell',{limit:100});
    if(r.error){
      if(table) table.innerHTML = '<div class="msg msg-error">❌ 拉取失败：'+r.error+'</div>';
      return;
    }
    _earnData = r;
    renderEarnUI(r);
  }catch(e){
    if(table) table.innerHTML = '<div class="msg msg-error">❌ 请求失败：'+e.message+'</div>';
  }finally{
    if(btn){ btn.disabled = false; btn.textContent = '🔄 加载收益'; }
  }
}

function fmtMoney(n){ return '¥' + (Number(n)/100).toLocaleString('zh-CN'); }

function _dayStr(ts){
  const d=new Date(ts*1000);
  return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');
}
function _monthStr(ts){
  const d=new Date(ts*1000);
  return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0');
}

function renderEarnUI(d){
  const filters = document.getElementById('earnFilters');
  const summary = document.getElementById('earnSummary');
  if(filters) filters.style.display = '';
  if(summary) summary.style.display = '';

  // 汇总：今日 / 昨日 / 本月 / 上月 / 累计（与正常收益页一致）
  const items = d.items || [];
  const total = items.reduce((s,x)=>s+(x.amount||0),0);
  const now = new Date();
  const today = now.getFullYear()+'-'+String(now.getMonth()+1).padStart(2,'0')+'-'+String(now.getDate()).padStart(2,'0');
  const prev = new Date(now.getFullYear(), now.getMonth()-1, 1);
  const thisMonth = now.getFullYear()+'-'+String(now.getMonth()+1).padStart(2,'0');
  const lastMonth = prev.getFullYear()+'-'+String(prev.getMonth()+1).padStart(2,'0');
  const yesterday = _dayStr(Date.now()/1000 - 86400);

  let todayAmt=0, yesterdayAmt=0, thisMonthAmt=0, lastMonthAmt=0;
  for(const x of items){
    const ds=_dayStr(x.time), ms=_monthStr(x.time);
    if(ds===today) todayAmt+=x.amount;
    if(ds===yesterday) yesterdayAmt+=x.amount;
    if(ms===thisMonth) thisMonthAmt+=x.amount;
    if(ms===lastMonth) lastMonthAmt+=x.amount;
  }

  const sumEl = document.getElementById('earnSummaryInner');
  if(sumEl){
    sumEl.innerHTML = `
      <div class="stat-card"><div class="num" style="font-size:24px">${fmtMoney(total)}</div><div class="label">累计收益</div></div>
      <div class="stat-card"><div class="num">${fmtMoney(thisMonthAmt)}</div><div class="label">本月收益</div></div>
      <div class="stat-card"><div class="num">${fmtMoney(lastMonthAmt)}</div><div class="label">上月收益</div></div>
      <div class="stat-card"><div class="num">${fmtMoney(todayAmt)}</div><div class="label">今日收益</div></div>
      <div class="stat-card"><div class="num">${fmtMoney(yesterdayAmt)}</div><div class="label">昨日收益</div></div>
      <div class="stat-card"><div class="num">${items.length}</div><div class="label">收益笔数</div></div>
    `;
  }
  renderEarnTable();
}

function renderEarnTable(){
  closeEarnPicker();
  const table = document.getElementById('earnTable');
  if(!table || !_earnData) return;
  let items = [..._earnData.items];
  const kw = (_earnFilter||'').trim().toLowerCase();
  if(kw) items = items.filter(x=>(x.activity_name+' '+x.linked_activity_name).toLowerCase().includes(kw));
  if(_earnSort==='amount') items.sort((a,b)=>(b.amount||0)-(a.amount||0));
  else items.sort((a,b)=>(b.time||0)-(a.time||0));
  table.innerHTML = `
    <table>
      <thead><tr><th>活动名称</th><th>关联活动</th><th>收益时间</th><th>收益金额</th></tr></thead>
      <tbody>
        ${items.map(x=>`<tr>
          <td>${_escapeHtml(x.activity_name)}</td>
          <td style="min-width:280px;max-width:380px">
            <div class="game-picker" data-earning-id="${_escapeHtml(x.earning_id)}">
              <input class="game-picker-input" aria-label="关联活动" value="${_escapeHtml(x.linked_activity_name || (x.linked_activity_id?'活动已移除：'+x.linked_activity_id:''))}" placeholder="未关联，输入关键词搜索活动" autocomplete="off" onfocus="openEarnPicker(this)" oninput="filterEarnPicker(this)">
              <span class="game-picker-arrow">▾</span>
            </div>
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-top:4px">
              <span class="text-muted" style="font-size:11px">${x.match_source==='manual'?'手动选择':x.match_source==='auto'?'关键词自动匹配':'未匹配'}</span>
              ${_earnActivityLink(x)}
            </div>
          </td>
          <td>${fmtDate(new Date(x.time*1000))}</td>
          <td style="font-weight:600;color:#28a745">${fmtMoney(x.amount)}</td>
        </tr>`).join('')}
      </tbody>
    </table>
    ${items.length===0?'<div class="text-muted" style="padding:12px 0">暂无数据</div>':''}
  `;
}

function _earnActivityLink(item){
  try{
    const url=new URL(String(item.linked_activity_url||''));
    if(!['http:','https:'].includes(url.protocol)) return '';
    return `<a href="${_escapeHtml(url.href)}" target="_blank" rel="noopener noreferrer" style="color:#0086b3;font-size:11px;font-weight:600;text-decoration:none;white-space:nowrap">打开 B站活动 ↗</a>`;
  }catch(e){
    return '';
  }
}

function closeEarnPicker(){
  if(!_earnPicker) return;
  const {input, dropdown} = _earnPicker;
  const item = (_earnData?.items||[]).find(x=>x.earning_id===input.parentElement.dataset.earningId);
  input.value = item?.linked_activity_name || (item?.linked_activity_id?'活动已移除：'+item.linked_activity_id:'');
  dropdown.remove(); _earnPicker=null;
}

function openEarnPicker(input){
  closeEarnPicker();
  const dropdown=document.createElement('div');
  dropdown.className='game-picker-dropdown';
  const rect=input.getBoundingClientRect();
  const below=window.innerHeight-rect.bottom;
  Object.assign(dropdown.style,{position:'fixed',left:rect.left+'px',width:Math.max(rect.width,300)+'px',boxSizing:'border-box',top:below>=180?rect.bottom+'px':'auto',bottom:below>=180?'auto':(window.innerHeight-rect.top)+'px',maxHeight:Math.max(80,Math.min(260,below>=180?below-12:rect.top-12))+'px'});
  document.body.appendChild(dropdown);
  _earnPicker={input,dropdown};
  input.select(); fillEarnOptions('');
}

function _earnNormalize(value){return String(value||'').normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{N}]/gu,'');}
function _earnSearchScore(label, query){
  const text=_earnNormalize(label), kw=_earnNormalize(query);
  if(!kw) return 1;
  if(text.includes(kw)) return 3;
  let i=0; for(const c of text){if(c===kw[i]) i++;}
  if(i===kw.length) return 2;
  if(kw.length<3) return 0;
  let hits=0;
  for(let j=0;j<kw.length-1;j++){if(text.includes(kw.slice(j,j+2))) hits++;}
  return hits/(kw.length-1)>=0.5 ? hits/(kw.length-1) : 0;
}
function filterEarnPicker(input){
  if(!_earnPicker || _earnPicker.input!==input) openEarnPicker(input);
  fillEarnOptions(input.value);
}
function fillEarnOptions(query){
  const {dropdown,input}=_earnPicker;
  const options=(_earnData.activities||[]).map(a=>({...a,score:_earnSearchScore(a.name,query)})).filter(a=>a.score>0).sort((a,b)=>b.score-a.score||a.name.localeCompare(b.name,'zh-CN'));
  dropdown.replaceChildren();
  const add=(label,id)=>{
    const option=document.createElement('div'); option.className='game-picker-option';
    option.textContent=label; option.title=label; option.setAttribute('role','option');
    option.addEventListener('mousedown',event=>event.preventDefault());
    option.addEventListener('click',()=>saveEarnActivity(input,id)); dropdown.appendChild(option);
  };
  add('-- 不关联活动 --','');
  for(const a of options) add(a.name+(a.deadline?' · '+a.deadline:''),a.id);
  if(!options.length){const empty=document.createElement('div');empty.className='game-picker-empty';empty.textContent='没有匹配的活动';dropdown.appendChild(empty);}
}
async function saveEarnActivity(input,activityId){
  const earningId=input.parentElement.dataset.earningId;
  closeEarnPicker(); input.disabled=true;
  try{
    const r=await api('POST','/api/earnings/binding',{earning_id:earningId,activity_id:activityId});
    if(!r.ok) throw new Error(r.error||'保存失败');
    const index=_earnData.items.findIndex(x=>x.earning_id===earningId);
    if(index>=0) _earnData.items[index]=r.item;
    renderEarnTable();
  }catch(e){alert('关联活动保存失败：'+e.message);input.disabled=false;}
}
document.addEventListener('click',event=>{
  if(_earnPicker && event.target!==_earnPicker.input && !_earnPicker.dropdown.contains(event.target)) closeEarnPicker();
});
document.addEventListener('keydown',event=>{if(event.key==='Escape')closeEarnPicker();});
window.addEventListener('resize',closeEarnPicker);
document.addEventListener('scroll',event=>{if(_earnPicker && !_earnPicker.dropdown.contains(event.target))closeEarnPicker();},true);

// ── Init ──
route();
window.addEventListener('popstate',route);
</script>
<div id="gameModal" class="modal-overlay"></div>
</body>
</html>"""


# ── API routes ──────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template_string(_HTML)


# Redirect for SPA
@app.route("/raw-videos")
@app.route("/segments")
@app.route("/published")
@app.route("/archive")
@app.route("/download")
@app.route("/downloaded")
@app.route("/game-types")
@app.route("/settings")
@app.route("/side-postings")
@app.route("/posting-agent")
@app.route("/playback")
@app.route("/playback-queue")
@app.route("/import-edited")
@app.route("/earnings")
@app.route("/bilibili-collections")
@app.route("/bilibili-collection-bindings")
def spa_fallback():
    if request.path == "/archive":
        # Keep a visible server-rendered fallback for embedded browsers that
        # temporarily block the large inline SPA script.
        snapshot = _archive_snapshot()
        counts = snapshot["counts"]
        try:
            with open(_ARCHIVE_LOG_PATH, encoding="utf-8") as f:
                log_text = "".join(f.readlines()[-100:])
        except OSError:
            log_text = "暂无归档日志"
        log_text = log_text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        fallback = f'''<meta http-equiv="refresh" content="5">
        <div class="page-title">📦 视频归档</div>
        <div class="card"><h2>归档状态</h2>
        <p class="text-muted">目标目录：{snapshot["root"]}</p>
        <div class="flex" style="margin-top:12px">
          <form method="post" action="/archive/action/scan"><button class="btn btn-primary">🔍 扫描已发布视频</button></form>
          <form method="post" action="/archive/action/start"><button class="btn btn-success">▶️ 开始归档</button></form>
          <form method="post" action="/archive/action/pause"><button class="btn btn-danger">⏸ 暂停</button></form>
        </div>
        <div class="stats" style="margin-top:12px">
          <div class="stat-card"><div class="num">{counts.get("pending", 0)}</div><div class="label">待归档</div></div>
          <div class="stat-card"><div class="num">{counts.get("copying", 0)}</div><div class="label">归档中</div></div>
          <div class="stat-card"><div class="num">{counts.get("archived", 0)}</div><div class="label">已归档</div></div>
          <div class="stat-card"><div class="num">{counts.get("failed", 0)}</div><div class="label">失败</div></div>
        </div>
        <p class="msg msg-info">页面每 5 秒自动刷新。Windows 开机并挂载共享目录后，可直接点击上方按钮开始操作。</p>
        <h2 style="margin-top:16px">归档日志</h2>
        <pre class="log-box" style="display:block;max-height:260px">{log_text}</pre>
        </div>'''
        return render_template_string(_HTML.replace('<div class="container" id="app"></div>',
                                                     f'<div class="container" id="app">{fallback}</div>'))
    return render_template_string(_HTML)


@app.route("/archive/action/<action>", methods=["POST"])
def archive_html_action(action):
    """No-JavaScript fallback actions for the archive page."""
    if action == "scan":
        result = api_archive_scan()
    elif action == "start":
        result = api_archive_start()
    elif action == "pause":
        result = api_archive_pause()
    else:
        return "未知归档操作", 400
    return Response("", status=303, headers={"Location": "/archive"})


# ── API: Stats ──────────────────────────────────────────────────────

@app.route("/api/stats")
def api_stats():
    raws = load_raw_videos()
    segs = load_segments()
    raw_pending = sum(1 for v in raws if v["status"] == "pending")
    raw_processing = sum(1 for v in raws if v["status"] == "processing")
    seg_ready = sum(1 for s in segs if s["status"] == "ready" and not s.get("scheduled_at"))
    seg_scheduled = sum(1 for s in segs if s["status"] == "ready" and s.get("scheduled_at"))
    seg_uploaded = sum(1 for s in segs if s["status"] == "uploaded")
    raw_recent = sorted(raws, key=lambda v: v.get("discovered_at", ""), reverse=True)[:5]
    seg_recent = sorted(segs, key=lambda s: s.get("created_at", ""), reverse=True)[:5]
    return jsonify({
        "raw_pending": raw_pending,
        "raw_processing": raw_processing,
        "seg_ready": seg_ready,
        "seg_scheduled": seg_scheduled,
        "seg_uploaded": seg_uploaded,
        "raw_recent": raw_recent,
        "seg_recent": seg_recent,
    })


@app.route("/api/stats/pending-upload")
def api_stats_pending_upload():
    segs = load_segments()
    by_game = {}
    for s in segs:
        if s["status"] == "ready" and not s.get("scheduled_at"):
            g = s.get("game_type") or "未分类"
            by_game[g] = by_game.get(g, 0) + 1
    items = sorted(by_game.items(), key=lambda kv: (-kv[1], kv[0]))
    return jsonify({
        "total": sum(c for _, c in items),
        "items": [{"game": g, "count": c} for g, c in items],
    })


@app.route("/api/stats/posting-activities")
def api_stats_posting_activities():
    _refresh_postings_data()
    saved_status = _load_side_postings_status()
    _, earnings_totals, _ = _attributed_earnings(_earnings_cache_load())
    today = datetime.now().strftime("%Y-%m-%d")

    pending = 0      # 待参加
    posted = 0       # 已投稿
    expired = 0      # 已投稿且已过期
    no_plan = 0      # 待规划（待参加但无规划）
    with_earnings = 0
    expired_without_earnings = 0
    posted_statuses = {"已投稿", "投稿条件已达标", "刷播完成", "已完成"}

    for act in POSTINGS_DATA:
        act_id = str(act["id"])
        status_info = saved_status.get(act_id, {})
        if isinstance(status_info, str):
            status = status_info
            has_plan = False
        else:
            status = status_info.get("status", act.get("status", "待参加"))
            plan = status_info.get("plan", [])
            has_plan = len(plan) > 0

        deadline = str(act.get("deadline") or "")[:10]
        is_expired = deadline and deadline < today
        has_posted = status in posted_statuses
        has_earnings = earnings_totals.get(act_id, 0) > 0
        if has_earnings:
            with_earnings += 1

        if is_expired:
            if has_posted:
                expired += 1
                if not has_earnings:
                    expired_without_earnings += 1
        elif status == "待参加":
            pending += 1
            if not has_plan:
                no_plan += 1
        elif has_posted:
            posted += 1

    return jsonify({
        "pending": pending,
        "posted": posted,
        "expired": expired,
        "no_plan": no_plan,
        "with_earnings": with_earnings,
        "expired_without_earnings": expired_without_earnings,
    })


def _workbench_playback_candidates(activities: list[dict], saved_status: dict, segments: list[dict]) -> tuple[list[dict], list[dict]]:
    """Use the 投稿活动页's completion rules, then group queue gaps by activity."""
    today = datetime.now().strftime("%Y-%m-%d")
    queue_bvs = {
        str(task.get("bv") or "")
        for task in _load_playback_queue().get("tasks", [])
        if task.get("bv")
    }
    published = [
        segment for segment in segments
        if segment.get("status") == "uploaded" and segment.get("upload_result", {}).get("bvid")
    ]
    view_counts = _posting_agent_view_counts()
    result = []
    groups = []
    for activity in activities:
        activity_id = str(activity.get("id") or "")
        entry = saved_status.get(activity_id, {})
        if isinstance(entry, str) or not isinstance(entry, dict):
            continue
        if entry.get("status") != "已投稿":
            continue
        deadline = str(activity.get("deadline") or "")[:10]
        if deadline and deadline < today:
            continue
        plan = entry.get("plan") or []
        if not plan:
            continue
        topic_ids = {item.get("topic_id") for item in plan if item.get("topic_id")}
        start = str(activity.get("start_time") or "")[:10]
        end = str(activity.get("deadline") or "")[:10]
        matched = []
        for segment in published:
            if segment.get("topic_id") not in topic_ids:
                continue
            uploaded_at = str(segment.get("upload_result", {}).get("uploaded_at") or "")[:10]
            if not uploaded_at or (start and uploaded_at < start) or (end and uploaded_at > end):
                continue
            matched.append(segment)
        # 刷播准备按活动整体提示：只要该活动已有任意 BV 在当前刷播队列中，
        # 就不再重复提示活动的其他视频，避免同一活动被重复安排。
        matched_bvs = {
            str(segment.get("upload_result", {}).get("bvid") or "")
            for segment in matched
        }
        if matched_bvs & queue_bvs:
            continue
        # 投稿活动页按话题结算：同一话题的多个档位是累计档位，取最高要求，
        # 不能把同一批视频和多个档位分别计数后再相加。
        topic_stats = []
        for topic_id in topic_ids:
            topic_tiers = [tier for tier in plan if tier.get("topic_id") == topic_id]
            topic_videos = [segment for segment in matched if segment.get("topic_id") == topic_id]
            required_posts = max((_tier_required_posts(tier) for tier in topic_tiers), default=0)
            required_views = max((_tier_required_views(tier) for tier in topic_tiers), default=0)
            views_done = sum(
                view_counts.get(str(segment.get("upload_result", {}).get("bvid") or ""), 0)
                for segment in topic_videos
            )
            topic_stats.append((required_posts, len(topic_videos), required_views, views_done))
        # This mirrors _isPostingConditionMet on the 投稿活动 page: all
        # topic-level posting quotas must be complete, but at least one view quota remains.
        if not topic_stats or any(posted < required for required, posted, _, _ in topic_stats):
            continue
        # 投稿页按话题结算播放目标：同一话题多个档位同时校验总播放与单稿最低播放。
        calculated_gap = _calculate_playback_targets_from_plan(plan, matched, view_counts)
        views_remaining = sum(int(v.get("target") or 0) for v in calculated_gap.get("videos", []))
        if views_remaining <= 0:
            continue
        missing = [
            segment for segment in matched
            if str(segment.get("upload_result", {}).get("bvid") or "") not in queue_bvs
        ]
        if not missing:
            continue
        target = max((_tier_required_views(item) for item in plan), default=0)
        if target <= 0:
            continue
        group_items = []
        for segment in missing:
            item = {
                "bv": segment.get("upload_result", {}).get("bvid", ""),
                "title": segment.get("upload_result", {}).get("title") or segment.get("full_name") or segment.get("file_name", ""),
                "activity_id": activity_id,
                "activity_name": activity.get("name", ""),
                "target": target,
            }
            result.append(item)
            group_items.append(item)
        groups.append({
            "activity_id": activity_id,
            "activity_name": activity.get("name", ""),
            "videos": group_items,
            "video_count": len(group_items),
            "posts_done": sum(posted for _, posted, _, _ in topic_stats),
            "posts_required": sum(required for required, _, _, _ in topic_stats),
            "views_done": sum(done for _, _, _, done in topic_stats),
            "views_required": sum(required for _, _, required, _ in topic_stats),
            "views_remaining": views_remaining,
        })
    return result, groups


def _refresh_workbench_playback_views() -> int:
    """Refresh Bilibili views used by the workbench playback decision."""
    _refresh_postings_data()
    today = datetime.now().strftime("%Y-%m-%d")
    saved_status = _load_side_postings_status()
    segments = load_segments()
    bvids = set()
    for activity in POSTINGS_DATA:
        deadline = str(activity.get("deadline") or "")[:10]
        if deadline and deadline < today:
            continue
        entry = saved_status.get(str(activity.get("id") or ""), {})
        if not isinstance(entry, dict) or not entry.get("plan"):
            continue
        topic_ids = {item.get("topic_id") for item in entry["plan"] if item.get("topic_id")}
        start = str(activity.get("start_time") or "")[:10]
        end = deadline
        for segment in segments:
            upload_result = segment.get("upload_result") or {}
            bvid = str(upload_result.get("bvid") or "")
            uploaded_at = str(upload_result.get("uploaded_at") or "")[:10]
            if (
                segment.get("status") == "uploaded" and bvid
                and segment.get("topic_id") in topic_ids
                and uploaded_at
                and (not start or uploaded_at >= start)
                and (not end or uploaded_at <= end)
            ):
                bvids.add(bvid)
    if not bvids:
        return 0
    current_views = _get_bilibili_view_counts(sorted(bvids))
    cache = _load_published_stats_cache()
    now = datetime.now().isoformat(timespec="seconds")
    for bvid, view in current_views.items():
        cache[bvid] = {**(cache.get(bvid) or {}), "view": int(view), "refreshed_at": now}
    _save_published_stats_cache(cache)
    logger.info("[工作台刷播] 已刷新播放量 bvids=%s success=%s", len(bvids), len(current_views))
    return len(current_views)


_BILIAC_AGENT_LOCK = threading.Lock()
_DEFAULT_BILIAC_PYTHON = os.path.expanduser("~/miniconda3/envs/golive/bin/python")
_BILIAC_PYTHON = os.environ.get(
    "VIDEOFLOW_BILIAC_PYTHON",
    _DEFAULT_BILIAC_PYTHON if os.path.isfile(_DEFAULT_BILIAC_PYTHON) else sys.executable,
)
_BILIAC_RUNNER_PATH = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "scripts", "run_biliac_agent.py"))
_BILIAC_TOTAL_TIMEOUT_SECONDS = 60 * 60
_BILIAC_HEARTBEAT_STALE_SECONDS = 10 * 60
_BILIAC_START_GRACE_SECONDS = 20


def _active_biliac_runner_pids() -> list[int]:
    """Find runner processes that can outlive a restarted management service."""
    try:
        result = subprocess.run(
            ["ps", "-axo", "pid=,command="],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    current_pid = os.getpid()
    pids = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line or _BILIAC_RUNNER_PATH not in line:
            continue
        try:
            pid = int(line.split(None, 1)[0])
        except (ValueError, IndexError):
            continue
        if pid != current_pid:
            pids.append(pid)
    return pids


def _biliac_datetime(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.astimezone()


def _load_biliac_run_record() -> dict:
    try:
        with open(_BILIAC_RUN_RECORD_PATH, encoding="utf-8") as run_file:
            record = json.load(run_file)
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    return record if isinstance(record, dict) else {}


def _biliac_record_matches(state: dict, record: dict) -> bool:
    token = str(state.get("biliac_run_token") or "")
    return bool(token) and str(record.get("token") or "") == token


def _classify_biliac_run(state: dict, record: dict, active_pids: list[int], now: datetime) -> dict:
    """Decide whether a persisted running state is live, recoverable or stale."""
    if state.get("biliac_status") != "running":
        return {"action": "settled"}

    record_matches = _biliac_record_matches(state, record)
    started_at = _biliac_datetime(state.get("biliac_started_at"))
    try:
        state_pid = int(state.get("biliac_pid") or 0)
    except (TypeError, ValueError):
        state_pid = 0
    try:
        record_pid = int(record.get("pid") or 0) if record_matches else 0
    except (TypeError, ValueError):
        record_pid = 0
    active = {int(pid) for pid in active_pids}
    runner_pid = state_pid if state_pid in active else (record_pid if record_pid in active else 0)

    if not runner_pid and active and not state_pid:
        return {"action": "running", "pid": 0}
    if runner_pid:
        if started_at and now - started_at >= timedelta(seconds=_BILIAC_TOTAL_TIMEOUT_SECONDS):
            return {"action": "timeout", "pid": runner_pid, "reason": "total"}
        if record_matches:
            heartbeat_at = _biliac_datetime(record.get("heartbeat_at"))
            if heartbeat_at and now - heartbeat_at >= timedelta(seconds=_BILIAC_HEARTBEAT_STALE_SECONDS):
                return {"action": "timeout", "pid": runner_pid, "reason": "heartbeat"}
        return {"action": "running", "pid": runner_pid}

    if record_matches and record.get("status") in {"success", "partial", "failed"}:
        payload = record.get("payload")
        if isinstance(payload, dict):
            return {"action": "finalize", "payload": payload, "phase": record.get("phase") or state.get("biliac_phase")}
        return {"action": "stale", "reason": "missing_payload"}
    if not started_at or now - started_at >= timedelta(seconds=_BILIAC_START_GRACE_SECONDS):
        return {"action": "stale", "reason": "runner_missing"}
    return {"action": "starting"}


def _stop_biliac_runner(pid: int) -> None:
    """Stop one timed-out runner and any descendants it started."""
    if not pid:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(int(pid), sig)
        except (ProcessLookupError, PermissionError, ValueError, OSError):
            try:
                os.kill(int(pid), sig)
            except (ProcessLookupError, PermissionError, ValueError, OSError):
                return
        if sig == signal.SIGTERM:
            deadline = time.time() + 5
            while time.time() < deadline and _pid_alive(pid):
                time.sleep(0.2)


def _apply_biliac_agent_payload(payload: dict, phase: str) -> None:
    """Validate and commit one Biliac protocol payload."""
    finished_at = datetime.now().astimezone().isoformat(timespec="seconds")
    status = payload.get("status")
    if status != "success":
        error = payload.get("error") or {}
        _set_biliac_state(
            biliac_status="partial" if status == "partial" else "failed",
            biliac_run_id=payload.get("trace_id", ""),
            biliac_phase=phase,
            biliac_summary=payload.get("summary") or "Biliac 任务未完成",
            biliac_error=str(error.get("message") or payload.get("summary") or "未知错误"),
            biliac_pid=0,
            biliac_heartbeat_at="",
            biliac_finished_at=finished_at,
        )
        return

    summary = payload.get("summary") or "Biliac 任务完成"
    if phase == "analyze":
        validation_error = validate_analysis_outputs(payload, os.path.dirname(_BILIAC_SYNC_JSON_PATH))
        if validation_error:
            _set_biliac_state(
                biliac_status="partial", biliac_phase=phase,
                biliac_run_id=payload.get("trace_id", ""), biliac_summary=summary,
                biliac_error=validation_error,
                biliac_pid=0, biliac_heartbeat_at="", biliac_finished_at=finished_at,
            )
            return
        new_posting_names = _workbench_sync_detail_names().get("new_postings", [])
        sync_result = _run_side_postings_sync(dry_run=False)
        if not sync_result.get("ok"):
            _set_biliac_state(
                biliac_status="failed", biliac_phase=phase,
                biliac_summary=summary, biliac_error=sync_result.get("error", "同步失败"),
                biliac_pid=0, biliac_heartbeat_at="", biliac_finished_at=finished_at,
            )
            return
        sync_delta = _parse_sync_delta(sync_result.get("output", ""))
        try:
            applied_at = _record_workbench_activity_apply(
                sync_delta, posting_names=new_posting_names,
            )
        except Exception as exc:
            logger.exception("[工作台] Biliac 结果已通过校验，但活动同步状态记录失败")
            _set_biliac_state(
                biliac_status="failed", biliac_phase=phase,
                biliac_summary=summary,
                biliac_error=f"活动已同步，但工作台状态记录失败：{type(exc).__name__}: {exc}",
                biliac_pid=0, biliac_heartbeat_at="", biliac_finished_at=finished_at,
            )
            return
        _set_biliac_state(
            sync_delta=sync_delta,
            sync_run_id=payload.get("trace_id", ""),
            sync_applied_at=applied_at,
        )
    _set_biliac_state(
        biliac_status="success", biliac_phase=phase,
        biliac_run_id=payload.get("trace_id", ""),
        biliac_artifacts=payload.get("artifacts", []),
        biliac_tool_results=payload.get("tool_results", []),
        biliac_summary=summary, biliac_error="",
        biliac_pid=0, biliac_heartbeat_at="", biliac_finished_at=finished_at,
    )


def _reconcile_biliac_state() -> dict:
    """Recover a runner result or close a stale running state after restarts."""
    with _WORKBENCH_STATE_LOCK:
        state = _load_workbench_state()
    if state.get("biliac_status") != "running":
        return state

    record = _load_biliac_run_record()
    decision = _classify_biliac_run(
        state, record, _active_biliac_runner_pids(), datetime.now().astimezone(),
    )
    action = decision.get("action")
    if action in {"running", "starting", "settled"}:
        return state
    if action == "finalize":
        phase = str(decision.get("phase") or state.get("biliac_phase") or "analyze")
        _apply_biliac_agent_payload(decision["payload"], phase)
        logger.info("[工作台] 已从持久化 runner 结果恢复 Biliac 状态 phase={}", phase)
        with _WORKBENCH_STATE_LOCK:
            return _load_workbench_state()

    reason = str(decision.get("reason") or "")
    if action == "timeout":
        _stop_biliac_runner(int(decision.get("pid") or 0))
        error = (
            "Biliac 心跳超过 10 分钟，已停止执行进程，请重新运行分析。"
            if reason == "heartbeat"
            else "Biliac 运行超过 60 分钟，已停止执行进程，请重新运行分析。"
        )
    elif reason == "missing_payload":
        error = "Biliac runner 已结束，但没有可恢复的结果回执，请重新运行分析。"
    else:
        error = "Biliac 执行进程已中断：管理后台重启后未找到 runner，请重新运行分析。"
    _set_biliac_state(
        biliac_status="failed",
        biliac_error=error,
        biliac_pid=0,
        biliac_heartbeat_at="",
        biliac_finished_at=datetime.now().astimezone().isoformat(timespec="seconds"),
    )
    logger.warning("[工作台] Biliac 运行状态已失联并自动回收：action={} reason={}", action, reason)
    with _WORKBENCH_STATE_LOCK:
        return _load_workbench_state()


def _load_biliac_activity_list() -> list[dict]:
    if not os.path.isfile(_BILIAC_ACTIVITY_LIST_PATH):
        return []
    try:
        with open(_BILIAC_ACTIVITY_LIST_PATH, encoding="utf-8") as f:
            data = json.load(f)
        activities = data.get("activities", []) if isinstance(data, dict) else []
        return activities if isinstance(activities, list) else []
    except (OSError, ValueError, json.JSONDecodeError):
        return []


def _set_biliac_state(**updates) -> None:
    with _WORKBENCH_STATE_LOCK:
        state = _load_workbench_state()
        if not state.get("activity_sync_history") and state.get("sync_applied_at"):
            delta = state.get("sync_delta") or {}
            try:
                postings_added = max(int(delta.get("postings_added") or 0), 0)
            except (TypeError, ValueError):
                postings_added = 0
            state["activity_sync_history"] = [{
                "applied_at": state["sync_applied_at"],
                "postings_added": postings_added,
                "expired": 0,
                "posting_names": _activity_sync_posting_names_for_date(
                    str(state["sync_applied_at"])[:10], postings_added,
                ),
            }]
        if updates.get("biliac_status") == "running" and state.get("sync_delta"):
            state["previous_sync_delta"] = state["sync_delta"]
        state.update(updates)
        _save_workbench_state(state)


def _parse_sync_delta(output: str) -> dict:
    """Extract the existing sync_live_data.py change summary for the dashboard."""
    text = str(output or "")

    def count(pattern: str) -> int:
        match = re.search(pattern, text)
        return int(match.group(1)) if match else 0

    return {
        "postings_added": count(r"新增投稿活动\s*\((\d+)\)"),
        "postings_updated": count(r"更新投稿活动\s*\((\d+)\)"),
        "live_added": count(r"新增直播活动\s*\((\d+)\)"),
        "expired": count(r"保留过期直播活动\s*\((\d+)\)"),
    }


def _workbench_sync_detail_names() -> dict[str, list[str]]:
    """Resolve the pending sync counts to names without changing side_data."""
    if not os.path.isfile(_BILIAC_SYNC_JSON_PATH):
        return {"new_postings": [], "expired_live": []}
    try:
        with open(_BILIAC_SYNC_JSON_PATH, encoding="utf-8") as f:
            incoming = json.load(f)
        posting_ids = {str(item.get("activity_id") or "") for item in POSTINGS_DATA}
        new_postings = [
            str(item.get("name") or "") for item in incoming.get("postings", [])
            if str(item.get("activity_id") or "") not in posting_ids and item.get("name")
        ]
        live_names = {str(item.get("name") or "") for item in incoming.get("live", [])}
        expired_live = [
            str(item.get("name") or "") for item in LIVE_DATA
            if item.get("name") and str(item.get("name")) not in live_names
        ]
        return {"new_postings": new_postings, "expired_live": expired_live}
    except (OSError, ValueError, TypeError):
        return {"new_postings": [], "expired_live": []}


def _activity_sync_posting_names_for_date(date_text: str, limit: int = 50) -> list[str]:
    """Read synced posting names for a date, used to recover legacy daily counts."""
    if not date_text or limit <= 0 or not os.path.isfile(_BILIAC_SYNC_JSON_PATH):
        return []
    try:
        with open(_BILIAC_SYNC_JSON_PATH, encoding="utf-8") as f:
            incoming = json.load(f)
        postings = incoming.get("postings", []) if isinstance(incoming, dict) else []
        names = []
        seen = set()
        for posting in postings:
            if not isinstance(posting, dict):
                continue
            if str(posting.get("start_time") or "")[:10] != date_text:
                continue
            name = str(posting.get("name") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            names.append(name)
            if len(names) >= limit:
                break
        return names
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return []


def _run_biliac_agent_task(process, phase: str, run_token: str) -> None:
    """Wait for one runner and reconcile its persisted result."""
    timed_out = False
    stdout = stderr = ""
    try:
        try:
            stdout, stderr = process.communicate(timeout=_BILIAC_TOTAL_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            timed_out = True
            _stop_biliac_runner(process.pid)
            try:
                stdout, stderr = process.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                stdout, stderr = "", ""

        if timed_out:
            _set_biliac_state(
                biliac_status="failed",
                biliac_phase=phase,
                biliac_error="Biliac 运行超过 60 分钟，已停止执行进程，请重新运行分析。",
                biliac_pid=0,
                biliac_heartbeat_at="",
                biliac_finished_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            )
            return

        _reconcile_biliac_state()
        with _WORKBENCH_STATE_LOCK:
            state = _load_workbench_state()
        if state.get("biliac_status") == "running" and state.get("biliac_run_token") == run_token:
            detail = (stderr or stdout or "无输出").strip()[-1200:]
            _set_biliac_state(
                biliac_status="failed",
                biliac_phase=phase,
                biliac_error="Biliac runner 已退出，但未写回有效结果：" + detail,
                biliac_pid=0,
                biliac_heartbeat_at="",
                biliac_finished_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            )
    except Exception as exc:
        logger.exception("[工作台] Biliac 任务协调失败：{}", exc)
        with _WORKBENCH_STATE_LOCK:
            state = _load_workbench_state()
        if state.get("biliac_status") == "running" and state.get("biliac_run_token") == run_token:
            _set_biliac_state(
                biliac_status="failed", biliac_phase=phase,
                biliac_summary="", biliac_error=f"{type(exc).__name__}: {exc}",
                biliac_pid=0, biliac_heartbeat_at="",
                biliac_finished_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            )
    finally:
        _BILIAC_AGENT_LOCK.release()


def _start_biliac_agent_task(*, phase: str) -> bool:
    _reconcile_biliac_state()
    if not _BILIAC_AGENT_LOCK.acquire(blocking=False):
        return False
    active_pids = _active_biliac_runner_pids()
    if active_pids:
        _BILIAC_AGENT_LOCK.release()
        logger.info("[工作台] 已有 Biliac runner 运行，跳过重复启动：{}", active_pids)
        return False
    if phase == "fetch":
        objective = "只获取最新的 B站活动列表，调用 bili_fetch_activities；不要分析活动、不要筛选投稿、不要生成执行计划。"
        allowed_tools = ["bili_fetch_activities"]
    else:
        objective = (
            "分析刚刚获取的 B站活动，完成活动详情分析、投稿和直播活动筛选，生成执行计划。"
            "不要清理已有缓存。"
        )
        allowed_tools = [
            "bili_fetch_activities", "bili_mark_expired", "bili_analyze_activity",
            "bili_analyze_tougao", "bili_analyze_zhibo", "bili_generate_execution_plan",
        ]
    run_token = uuid.uuid4().hex
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    _set_biliac_state(
        biliac_status="running", biliac_phase=phase, biliac_error="",
        biliac_summary="", biliac_run_id="", biliac_artifacts=[], biliac_tool_results=[],
        sync_delta={}, sync_run_id="", sync_applied_at="",
        biliac_started_at=started_at, biliac_finished_at="",
        biliac_run_token=run_token, biliac_pid=0, biliac_heartbeat_at=started_at,
    )
    command = [
        _BILIAC_PYTHON, _BILIAC_RUNNER_PATH,
        "--objective", objective,
        "--allowed-tools", json.dumps(allowed_tools),
        "--phase", phase,
        "--run-token", run_token,
        "--run-state-path", _BILIAC_RUN_RECORD_PATH,
    ]
    try:
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, cwd=_GOLIVE_DIR, start_new_session=True,
        )
    except Exception as exc:
        _set_biliac_state(
            biliac_status="failed", biliac_phase=phase,
            biliac_error=f"无法启动 Biliac runner：{type(exc).__name__}: {exc}",
            biliac_pid=0, biliac_heartbeat_at="",
            biliac_finished_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        )
        _BILIAC_AGENT_LOCK.release()
        return False
    _set_biliac_state(biliac_pid=process.pid)
    threading.Thread(
        target=_run_biliac_agent_task,
        args=(process, phase, run_token),
        name=f"biliac-{phase}", daemon=True,
    ).start()
    return True


def _workbench_snapshot() -> dict:
    _reconcile_biliac_state()
    _refresh_postings_data()
    activities = [dict(activity) for activity in POSTINGS_DATA]
    saved_status = _load_side_postings_status()
    segments = load_segments()
    current_ids = [str(activity.get("id") or "") for activity in activities if activity.get("id")]
    fetched_activities = _load_biliac_activity_list()
    fetched_ids = [str(activity.get("id") or activity.get("activity_id") or "") for activity in fetched_activities]
    known_activity_ids = {str(activity.get("activity_id") or "") for activity in activities if activity.get("activity_id")}
    pending_analysis_ids = [activity_id for activity_id in fetched_ids if activity_id not in known_activity_ids]
    pending_analysis_names = [
        str(activity.get("name") or activity.get("activity_id") or activity.get("id") or "")
        for activity in fetched_activities
        if str(activity.get("id") or activity.get("activity_id") or "") not in known_activity_ids
    ]
    with _WORKBENCH_STATE_LOCK:
        state = _load_workbench_state()
        previous_fetched_ids = {str(item) for item in state.get("activity_list_ids", [])}
        today_new_count = _today_workbench_activity_count(state)
        today_new_names = _today_workbench_activity_names(state, today_new_count)
    new_ids = [activity_id for activity_id in fetched_ids if activity_id not in previous_fetched_ids]
    sync_available = bool(state.get("sync_run_id")) and state.get("sync_run_id") == state.get("biliac_run_id")
    sync_delta = (state.get("sync_delta") or {}) if sync_available else {}
    sync_details = _workbench_sync_detail_names() if sync_available else {"new_postings": [], "expired_live": []}
    sync_pending = (
        state.get("biliac_status") == "success"
        and state.get("biliac_phase") == "analyze"
        and sync_available
        and not state.get("sync_applied_at")
    )

    analysis_running = analysis_done = planning_ready = 0
    for activity in activities:
        entry = saved_status.get(str(activity.get("id") or ""), {})
        if not isinstance(entry, dict):
            continue
        if entry.get("ai_analysis_status") == "running":
            analysis_running += 1
        if entry.get("ai_suggestion") is not None:
            analysis_done += 1
            if not entry.get("plan") and entry.get("status") not in {"不参加", "已完成"}:
                planning_ready += 1

    planning_ai_running = sum(
        1 for entry in saved_status.values()
        if isinstance(entry, dict) and entry.get("ai_analysis_status") == "running"
    )
    planning_ai_failed = sum(
        1 for entry in saved_status.values()
        if isinstance(entry, dict) and entry.get("ai_analysis_status") == "failed"
    )
    planning_ai_pending = len(_side_posting_ai_candidates())

    posting_state = _load_posting_agent_state()
    latest_snapshot = posting_state.get("snapshots", [])[-1] if posting_state.get("snapshots") else None
    latest_plan = (latest_snapshot or {}).get("plan", {}) if isinstance(latest_snapshot, dict) else {}
    schedule_pending = bool(latest_snapshot and not latest_plan.get("applied"))
    material_slots = [
        slot for slot in latest_plan.get("posting_slots", [])
        if not slot.get("segment_id") and slot.get("activity_id")
    ] if latest_plan.get("applied") else []
    material_groups = {}
    for slot in material_slots:
        prepare_date = str(slot.get("date") or slot.get("scheduled_at") or "")[:10] or "未排日期"
        game_type = str(slot.get("game_type") or "")
        game_name = "无要求" if game_type == "__any__" else (game_type or str(slot.get("activity_name") or "未指定"))
        key = (prepare_date, game_name)
        group = material_groups.setdefault(key, {"date": prepare_date, "game": game_name, "count": 0, "activities": set()})
        group["count"] += 1
        if slot.get("activity_name"):
            group["activities"].add(str(slot.get("activity_name")))
    raw_material_details = [{**group, "activities": sorted(group["activities"])} for group in material_groups.values()]
    material_by_game = defaultdict(list)
    for item in raw_material_details:
        material_by_game[item["game"]].append(item)
    material_details = []
    for game, items in material_by_game.items():
        mergeable = [item for item in items if item["count"] <= 5]
        unmerged = [item for item in items if item["count"] > 5]
        if mergeable:
            total = sum(item["count"] for item in mergeable)
            dates = [item["date"] for item in mergeable]
            material_details.append({
                "date": min(dates, key=lambda value: (value == "未排日期", value)),
                "game": game,
                "count": total,
                "activities": sorted({name for item in mergeable for name in item["activities"]}),
            })
        # 单个日期分组超过 5 稿时保留原分组，不人为拆分。
        material_details.extend(unmerged)
    material_details.sort(key=lambda item: (item["date"] == "未排日期", item["date"], item["game"]))
    playback_candidates, playback_groups = _workbench_playback_candidates(activities, saved_status, segments)
    return {
        "activity": {
            "new_count": today_new_count,
            "today_new_count": today_new_count,
            "today_new_names": today_new_names,
            "expired_count": int(sync_delta.get("expired") or 0),
            "detail_names": sync_details,
            "pending_analysis_names": pending_analysis_names,
            "sync_pending": sync_pending,
            "sync_available": sync_available,
            "previous_sync_delta": state.get("previous_sync_delta") or (state.get("sync_delta") if not sync_available else None),
            "pending_analysis_count": len(pending_analysis_ids),
            "fetched_count": len(fetched_ids),
            "agent_status": state.get("biliac_status", "idle"),
            "agent_phase": state.get("biliac_phase", ""),
            "agent_error": state.get("biliac_error", ""),
            "agent_summary": state.get("biliac_summary", ""),
            "agent_started_at": state.get("biliac_started_at", ""),
            "agent_finished_at": state.get("biliac_finished_at", ""),
            "analysis_running": analysis_running,
            "analysis_done": analysis_done,
            "planning_ready": planning_ready,
            "last_refresh": state.get("last_activity_sync_at", ""),
            "auto_schedule": {"time": "06:00", "enabled": True},
            "new_ids": pending_analysis_ids,
        },
        "posting": {
            "planning_ready": planning_ready,
            "schedule_pending": schedule_pending,
            "schedule_snapshot_id": (latest_snapshot or {}).get("id", "") if isinstance(latest_snapshot, dict) else "",
            "ai_running": planning_ai_running,
            "ai_pending": planning_ai_pending,
            "ai_done": analysis_done,
            "ai_failed": planning_ai_failed,
        },
        "materials": {
            "count": len(material_slots),
            "games": sorted({
                "无要求" if str(slot.get("game_type") or "") == "__any__"
                else str(slot.get("game_type") or slot.get("activity_name") or "未指定")
                for slot in material_slots
            }),
            "details": material_details,
        },
        "playback": {
            "count": len(playback_groups),
            "video_count": len(playback_candidates),
            "items": playback_candidates,
            "groups": playback_groups,
        },
    }


@app.route("/api/workbench")
def api_workbench():
    return jsonify({"ok": True, **_workbench_snapshot()})


@app.route("/api/workbench/activity-log")
def api_workbench_activity_log():
    _reconcile_biliac_state()
    with _WORKBENCH_STATE_LOCK:
        state = _load_workbench_state()
    lines = []
    try:
        with open(_BILIAC_LOG_PATH, encoding="utf-8", errors="replace") as log_file:
            lines = log_file.readlines()[-250:]
    except OSError as exc:
        lines = [f"日志暂不可用：{exc}"]
    return jsonify({
        "ok": True,
        "status": state.get("biliac_status", "idle"),
        "phase": state.get("biliac_phase", ""),
        "started_at": state.get("biliac_started_at", ""),
        "finished_at": state.get("biliac_finished_at", ""),
        "summary": state.get("biliac_summary", ""),
        "error": state.get("biliac_error", ""),
        "lines": lines,
    })


@app.route("/api/workbench/refresh/<card>", methods=["POST"])
def api_workbench_refresh(card):
    if card not in {"activity", "posting", "materials", "playback"}:
        return jsonify({"ok": False, "error": "未知工作台卡片"}), 400
    if card == "activity":
        if not _start_biliac_agent_task(phase="analyze"):
            with _WORKBENCH_STATE_LOCK:
                state = _load_workbench_state()
            if state.get("biliac_status") == "failed" and state.get("biliac_error"):
                return jsonify({"ok": False, "error": state["biliac_error"]}), 500
            return jsonify({"ok": False, "error": "Biliac Agent 正在运行，请稍候"}), 409
        return jsonify({"ok": True, "started": True, **_workbench_snapshot()}), 202
    return jsonify({"ok": True, **_workbench_snapshot()})


@app.route("/api/workbench/playback/refresh-views", methods=["POST"])
def api_workbench_playback_refresh_views():
    try:
        refreshed_count = _refresh_workbench_playback_views()
        return jsonify({"ok": True, "refreshed_count": refreshed_count, **_workbench_snapshot()})
    except Exception as exc:
        logger.exception("[工作台刷播] 刷新播放量失败")
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/workbench/activities/confirm", methods=["POST"])
def api_workbench_confirm_activities():
    snapshot = _workbench_snapshot()
    activity = snapshot["activity"]
    if activity.get("agent_status") != "success" or activity.get("agent_phase") != "analyze":
        return jsonify({"ok": False, "error": "Biliac 分析尚未完成，暂不能同步活动"}), 400
    if not activity.get("sync_pending"):
        return jsonify({"ok": False, "error": "当前没有待确认的活动变更"}), 400
    with _WORKBENCH_STATE_LOCK:
        state = _load_workbench_state()
    validation_error = validate_analysis_outputs({
        "trace_id": state.get("biliac_run_id"), "artifacts": state.get("biliac_artifacts", []),
        "tool_results": state.get("biliac_tool_results", []),
    }, os.path.dirname(_BILIAC_SYNC_JSON_PATH))
    if validation_error:
        return jsonify({"ok": False, "error": validation_error}), 400
    new_posting_names = _workbench_sync_detail_names().get("new_postings", [])
    sync_result = _run_side_postings_sync(dry_run=False)
    if not sync_result.get("ok"):
        return jsonify({"ok": False, "error": sync_result.get("error", "同步活动失败")}), 500
    sync_delta = _parse_sync_delta(sync_result.get("output", ""))
    applied_at = _record_workbench_activity_apply(
        sync_delta, posting_names=new_posting_names,
    )
    _set_biliac_state(sync_delta=sync_delta, sync_applied_at=applied_at)
    return jsonify({
        "ok": True,
        "confirmed_count": int((activity.get("new_count") or 0)),
        "expired_count": int((activity.get("expired_count") or 0)),
    })


@app.route("/api/workbench/playback/confirm", methods=["POST"])
def api_workbench_confirm_playback():
    videos = (request.get_json(force=True) or {}).get("videos") or []
    if not videos:
        return jsonify({"ok": False, "error": "没有待加入刷播的视频"}), 400
    queue = _load_playback_queue()
    existing = {str(task.get("bv") or "") for task in queue.get("tasks", [])}
    _refresh_postings_data()
    activity_ids = {str(video.get("activity_id") or "") for video in videos if video.get("activity_id")}
    activities_by_id = {str(activity.get("id") or ""): activity for activity in POSTINGS_DATA}
    saved_status = _load_side_postings_status()
    segments = load_segments()
    published = [
        segment for segment in segments
        if segment.get("status") == "uploaded" and segment.get("upload_result", {}).get("bvid")
    ]
    activity_matches = {}
    all_bvs = set()
    for activity_id in activity_ids:
        activity = activities_by_id.get(activity_id)
        entry = saved_status.get(activity_id, {})
        if not activity or not isinstance(entry, dict) or not entry.get("plan"):
            continue
        topic_ids = {item.get("topic_id") for item in entry.get("plan", []) if item.get("topic_id")}
        start = str(activity.get("start_time") or "")[:10]
        end = str(activity.get("deadline") or "")[:10]
        matched = [
            segment for segment in published
            if segment.get("topic_id") in topic_ids
            and str((segment.get("upload_result") or {}).get("uploaded_at") or "")[:10]
            and (not start or str((segment.get("upload_result") or {}).get("uploaded_at") or "")[:10] >= start)
            and (not end or str((segment.get("upload_result") or {}).get("uploaded_at") or "")[:10] <= end)
        ]
        if matched:
            activity_matches[activity_id] = (activity, entry, matched)
            all_bvs.update(str(segment.get("upload_result", {}).get("bvid")) for segment in matched)
    current_views = _get_bilibili_view_counts(sorted(all_bvs)) if all_bvs else {}
    added = 0
    skipped = 0
    for activity_id, (activity, entry, matched) in activity_matches.items():
        # 同一话题内按最高档位计算，不同话题的播放要求相加。
        plan = entry.get("plan", [])
        calculated = _calculate_playback_targets_from_plan(plan, matched, current_views)
        for video in calculated.get("videos", []):
            bv = str(video.get("bv") or "").strip()
            target = int(video.get("target") or 0)
            if not bv or bv in existing or target <= 0:
                skipped += 1
                continue
            queue["tasks"].append({
                "id": _generate_task_id(), "bv": bv, "target": target, "completed": 0,
                "baseline_views": int(current_views.get(bv, 0) or 0), "status": "pending",
                "activity_id": activity_id, "activity_name": activity.get("name", ""),
                "priority": len(queue["tasks"]) + 1, "created_at": datetime.now().isoformat(),
                "started_at": None, "finished_at": None,
            })
            existing.add(bv)
            added += 1
    _save_playback_queue(queue)
    return jsonify({"ok": True, "added": added, "skipped": skipped, "calculated_views": current_views})


# ── API: Scan ───────────────────────────────────────────────────────

@app.route("/api/scan", methods=["POST"])
def api_scan():
    try:
        new = scanner.scan_raw_folder()
        return jsonify({"ok": True, "new": new})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


# ── API: Raw Videos ─────────────────────────────────────────────────

@app.route("/api/raw-videos")
def api_raw_videos():
    videos = load_raw_videos()
    videos.sort(key=lambda v: v.get("discovered_at", ""), reverse=True)
    return jsonify(videos)


@app.route("/api/raw-video/<video_id>")
def api_raw_video(video_id):
    """Get a single raw video by ID."""
    raws = load_raw_videos()
    for v in raws:
        if v["id"] == video_id:
            return jsonify(v)
    return jsonify({"ok": False, "error": "视频不存在"}), 404


@app.route("/api/raw-video/<video_id>/bind", methods=["POST"])
def api_raw_video_bind(video_id):
    """Bind a game type to a raw video, and optionally set segment duration."""
    data = request.get_json(force=True) or {}
    game_type = data.get("game_type", "").strip()
    title = data.get("title", "").strip()
    title_source = str(data.get("title_source") or "").strip()
    segment_duration = data.get("segment_duration")

    # If segment_duration is provided, save it to the raw video
    if segment_duration is not None:
        raws = load_raw_videos()
        for v in raws:
            if v["id"] == video_id:
                v["segment_duration"] = int(segment_duration)
                save_raw_videos(raws)
                break

    if not game_type:
        if segment_duration is not None:
            # Only updating segment_duration, return success
            return jsonify({"ok": True, "video": {"id": video_id}})
        return jsonify({"ok": False, "error": "游戏类型不能为空"})

    updated = scanner.bind_game(video_id, game_type, title)
    if updated:
        return jsonify({"ok": True, "video": updated})
    return jsonify({"ok": False, "error": "视频不存在"}), 404


# ── API: Process ────────────────────────────────────────────────────

@app.route("/api/raw-video/<video_id>/reset", methods=["POST"])
def api_raw_video_reset(video_id):
    """Reset a video back to pending for re-clipping."""
    data = request.get_json(force=True) or {}
    segment_duration = data.get("segment_duration")
    video_number = data.get("video_number")

    # 1. Update raw_videos.json
    raws = load_raw_videos()
    raw = None
    for v in raws:
        if v["id"] == video_id:
            raw = v
            break
    if not raw:
        return jsonify({"ok": False, "error": "视频不存在"}), 404

    # Allow resetting from done, processing, or failed status
    allowed_statuses = {"done", "processing", "failed"}
    if raw["status"] not in allowed_statuses:
        return jsonify({"ok": False, "error": f"当前状态无法重置: {raw['status']}"})

    video_name = os.path.splitext(raw["file_name"])[0]
    raw_status = raw["status"]  # save original status before modifying

    # For done status (full reset), require video_number and clear game info
    if raw["status"] == "done":
        if not video_number:
            return jsonify({"ok": False, "error": "视频序号不能为空"})
        raw["game_type"] = ""
        raw["game_title"] = ""
        if segment_duration is not None:
            raw["segment_duration"] = int(segment_duration)

    raw["status"] = "pending"
    raw["processed_at"] = None
    save_raw_videos(raws)

    # 2. Remove all segments for this raw_video_id (only if was done - segments exist)
    if raw_status == "done":
        segs = load_segments()
        remaining_segs = []
        for s in segs:
            if s.get("raw_video_id") == video_id:
                file_path = s.get("file_path", "")
                if file_path and os.path.isfile(file_path):
                    try:
                        os.remove(file_path)
                        logger.info(f"删除 segment 文件: {file_path}")
                    except Exception as e:
                        logger.warning(f"删除 segment 文件失败: {file_path}: {e}")
            else:
                remaining_segs.append(s)
        save_segments(remaining_segs)

    # 3. Delete log file
    log_path = os.path.join(DATA_DIR, "logs", f"{video_id}.log")
    if os.path.isfile(log_path):
        try:
            os.remove(log_path)
            logger.info(f"删除日志文件: {log_path}")
        except Exception as e:
            logger.warning(f"删除日志文件失败: {log_path}: {e}")

    # 4. Delete local cache directory
    cfg = load_config()
    local_cache = os.path.join(cfg.local_work_dir, video_name)
    if os.path.isdir(local_cache):
        try:
            import shutil
            shutil.rmtree(local_cache)
            logger.info(f"删除本地缓存目录: {local_cache}")
        except Exception as e:
            logger.warning(f"删除本地缓存目录失败: {local_cache}: {e}")

    # 5. Update game_types.json last_number if game_type was set (only for done)
    if raw_status == "done" and raw.get("game_type"):
        game_types = load_game_types()
        gt_name = raw["game_type"]
        if gt_name in game_types:
            game_types[gt_name]["last_number"] = video_number - 1
            save_game_types(game_types)
            logger.info(f"更新游戏 [{gt_name}] last_number 为 {video_number - 1}")

    return jsonify({"ok": True})


@app.route("/api/process/<video_id>", methods=["POST"])
def api_process(video_id):
    raws = load_raw_videos()
    raw = None
    for v in raws:
        if v["id"] == video_id:
            raw = v
            break
    if not raw:
        return jsonify({"ok": False, "error": "视频不存在"})
    if raw["status"] != "pending":
        return jsonify({"ok": False, "error": f"当前状态无法处理: {raw['status']}"})

    processor.process_raw_video_async(raw)
    return jsonify({"ok": True})


@app.route("/api/task-log/<video_id>")
def api_task_log(video_id):
    log = processor.read_log(video_id)
    status = processor.get_task_status(video_id)
    return jsonify({"log": log, "status": status})


# ── API: Segments ───────────────────────────────────────────────────

@app.route("/api/segments")
def api_segments():
    segs = load_segments()
    return jsonify(segs)


@app.route("/api/segment/<segment_id>", methods=["POST"])
def api_update_segment(segment_id):
    data = request.get_json(force=True) or {}
    game_type = data.get("game_type", "")
    title = data.get("title", "").strip()
    title_source = str(data.get("title_source") or "").strip()
    tags = data.get("tags", [])
    number = data.get("number")
    type_id = data.get("type_id")
    topic_id = data.get("topic_id")
    topic_name = data.get("topic_name")
    mission_id = data.get("mission_id")
    cover_path = data.get("cover_path")
    scheduled_at = data.get("scheduled_at")

    if not title:
        return jsonify({"ok": False, "error": "标题不能为空"})

    try:
        seg = processor.assign_segment_info(
            segment_id=segment_id,
            game_type=game_type,
            title=title,
            tags=tags,
            number=number,
            title_source="manual_confirmed" if title_source == "manual_confirmed" else "clip",
        )
        if seg:
            # Save zone/topic/cover info separately
            segs = load_segments()
            for s in segs:
                if s["id"] == segment_id:
                    if type_id is not None:
                        s["type_id"] = type_id
                    if topic_id is not None:
                        s["topic_id"] = topic_id
                    if topic_name is not None:
                        s["topic_name"] = topic_name
                    if mission_id is not None:
                        s["mission_id"] = mission_id
                    if cover_path is not None:
                        s["cover_path"] = cover_path
                    if "scheduled_at" in data:
                        s["scheduled_at"] = scheduled_at or None
                        if scheduled_at:
                            # Saving from the editor is an explicit creator
                            # decision, even when it started as an Agent draft.
                            s["schedule_source"] = "manual"
                            s.pop("agent_scheduled_at", None)
                            s.pop("agent_schedule_cancelled_at", None)
                        else:
                            s.pop("schedule_source", None)
                    save_segments(segs)
                    break
            return jsonify({"ok": True, "segment": seg})
        return jsonify({"ok": False, "error": "片段不存在"})
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)})


# ── API: Screenshots ────────────────────────────────────────────────

@app.route("/api/segment/<segment_id>/screenshots")
def api_segment_screenshots(segment_id):
    """Generate (if needed) and return screenshot URLs for a segment.
    Query param ?force=1 discards existing screenshots and regenerates
    with a random time offset for variety.
    """
    segs = load_segments()
    seg = next((s for s in segs if s["id"] == segment_id), None)
    if not seg:
        return jsonify({"ok": False, "error": "片段不存在"})
    video_path = seg.get("file_path", "")
    if not video_path or not os.path.isfile(video_path):
        return jsonify({"ok": False, "error": "视频文件不存在"})

    out_dir = os.path.join(_SCREENSHOTS_DIR, segment_id)
    force = request.args.get("force", "0") == "1"

    existing = sorted(
        [f for f in os.listdir(out_dir) if f.endswith(".jpg")] if os.path.isdir(out_dir) else []
    )

    if force:
        if existing:
            for f in existing:
                os.remove(os.path.join(out_dir, f))
            existing = []
        offset_ratio = random.uniform(0, 0.9)
        generate_screenshots(video_path, out_dir, offset_ratio=offset_ratio)
    elif not existing:
        generate_screenshots(video_path, out_dir)

    existing = sorted(f for f in os.listdir(out_dir) if f.endswith(".jpg"))
    urls = [f"/api/screenshots/{segment_id}/{f}" for f in existing]
    local_paths = [os.path.join(out_dir, f) for f in existing]

    # Read timestamps from sidecar file
    ts_path = os.path.join(out_dir, "timestamps.json")
    timestamps = []
    if os.path.isfile(ts_path):
        with open(ts_path) as f:
            timestamps = json.load(f)

    # Recompute for legacy screenshots (no sidecar yet)
    if not timestamps or len(timestamps) != len(existing):
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", video_path],
            capture_output=True, text=True,
        )
        duration = float(result.stdout.strip())
        count = len(existing)
        interval = duration / (count + 1)
        timestamps = [interval * (i + 1) for i in range(count)]
        with open(ts_path, "w") as f:
            json.dump(timestamps, f)

    return jsonify({"ok": True, "screenshots": urls, "local_paths": local_paths, "timestamps": timestamps})


@app.route("/api/screenshots/<segment_id>/<filename>")
def api_serve_screenshot(segment_id, filename):
    """Serve a screenshot image file."""
    from flask import send_from_directory
    out_dir = os.path.join(_SCREENSHOTS_DIR, segment_id)
    return send_from_directory(out_dir, filename)


_TITLE_OCR_SAMPLE_COUNT = 3
_TITLE_HISTORY_LIMIT = 60
# Keep title generation aligned with GoLive Context Agent's text-analysis
# budget.  Its configured Ark provider may legitimately take longer than 30s.
_TITLE_MODEL_TIMEOUT_SECONDS = 120
_TITLE_SUGGESTION_JOBS: dict[str, dict] = {}
_TITLE_SUGGESTION_JOBS_LOCK = threading.Lock()
_TITLE_GENERATION_LOCK = threading.Lock()
_AUTO_TITLE_INTERVAL_SECONDS = 30
_AUTO_TITLE_RETRY_SECONDS = 30 * 60
# The provider owns its network timeout/retry policy.  This only lets a task
# abandoned by a process restart re-enter the queue eventually.
_AUTO_TITLE_STALE_RUNNING_SECONDS = 10 * 60
_AUTO_TITLE_STARTED = False


def _save_title_suggestions(
    segment_id: str,
    titles: list[str],
    sample_count: int,
    *,
    source: str,
    error: str | None = None,
) -> None:
    """Persist advisory titles without changing the user's chosen title."""
    segments = load_segments()
    segment = next((item for item in segments if item.get("id") == segment_id), None)
    if not segment:
        return
    now = datetime.now().isoformat()
    segment["title_suggestions_status"] = "done" if titles else "failed"
    segment["title_suggestions"] = titles
    segment["title_suggestions_generated_at"] = now
    segment["title_suggestions_source"] = source
    segment["title_suggestions_ocr_samples"] = sample_count
    segment["title_suggestions_error"] = error
    segment.pop("title_suggestions_next_retry_at", None)
    save_segments(segments)


def _mark_auto_title_failure(segment_id: str, error: str) -> None:
    segments = load_segments()
    segment = next((item for item in segments if item.get("id") == segment_id), None)
    if not segment:
        return
    segment["title_suggestions_status"] = "failed"
    segment["title_suggestions_error"] = error
    segment["title_suggestions_next_retry_at"] = (
        datetime.now() + timedelta(seconds=_AUTO_TITLE_RETRY_SECONDS)
    ).isoformat()
    segment["title_suggestions_attempts"] = int(segment.get("title_suggestions_attempts") or 0) + 1
    save_segments(segments)


def _ensure_title_screenshots(segment: dict) -> list[str]:
    """Return local title-analysis screenshots, creating the cache when needed."""
    segment_id = str(segment.get("id") or "")
    video_path = str(segment.get("file_path") or "")
    if not segment_id or not video_path or not os.path.isfile(video_path):
        raise RuntimeError("视频文件不存在")
    screenshot_dir = os.path.join(_SCREENSHOTS_DIR, segment_id)
    screenshots = sorted(
        os.path.join(screenshot_dir, filename)
        for filename in os.listdir(screenshot_dir)
        if filename.lower().endswith(".jpg")
    ) if os.path.isdir(screenshot_dir) else []
    if not screenshots:
        generate_screenshots(video_path, screenshot_dir)
        screenshots = sorted(
            os.path.join(screenshot_dir, filename)
            for filename in os.listdir(screenshot_dir)
            if filename.lower().endswith(".jpg")
        ) if os.path.isdir(screenshot_dir) else []
    if not screenshots:
        raise RuntimeError("截图生成失败")
    return screenshots


def _normalize_title_for_comparison(title: str) -> str:
    """Normalize presentation-only differences before comparing video titles."""
    title = unicodedata.normalize("NFKC", str(title or "")).lower()
    title = re.sub(r"[\s\W_]+", "", title, flags=re.UNICODE)
    return re.sub(r"^第\d+[期集篇]", "", title)


def _is_title_too_similar(candidate: str, existing_titles: list[str]) -> bool:
    normalized = _normalize_title_for_comparison(candidate)
    if not normalized:
        return True
    for title in existing_titles:
        other = _normalize_title_for_comparison(title)
        if not other:
            continue
        if normalized == other:
            return True
        # Avoid near duplicates such as “这波操作太秀了” and “这操作也太秀了”,
        # without rejecting ordinary titles that happen to share a short word.
        if min(len(normalized), len(other)) >= 6 and difflib.SequenceMatcher(
            None, normalized, other
        ).ratio() >= 0.85:
            return True
    return False


def _parse_title_suggestion_response(raw_text: str) -> list[str]:
    """Extract a short title list from a model response, tolerating code fences."""
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if not match:
            return []
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return []
    titles = data.get("titles", []) if isinstance(data, dict) else []
    if not isinstance(titles, list):
        return []
    return [str(title).strip() for title in titles if isinstance(title, str)]


def _ocr_screenshot_text(image_path: str) -> str:
    """Reuse GoLive Context Agent's local OCR: RapidOCR first, Tesseract second."""
    if _GOLIVE_DIR not in sys.path:
        sys.path.insert(0, _GOLIVE_DIR)
    from content_context_agent.vision import run_ocr

    return "\n".join(run_ocr(image_path))


def _generate_title_suggestions(
    segment: dict,
    screenshots: list[str],
    progress_callback=None,
) -> tuple[list[str], int]:
    """OCR random screenshots, then ask the normal text model for title choices."""
    if _LLM_CALLER_SRC not in sys.path:
        sys.path.insert(0, _LLM_CALLER_SRC)
    from llm_caller import call_text_llm, load_config

    config = load_config()
    sample = random.sample(screenshots, min(_TITLE_OCR_SAMPLE_COUNT, len(screenshots)))
    ocr_texts = []
    for index, path in enumerate(sample, start=1):
        if progress_callback:
            progress_callback("ocr", f"正在识别截图 {index}/{len(sample)}…")
        text = _ocr_screenshot_text(path)
        if text:
            ocr_texts.append(text)
    ocr_texts = [text for text in ocr_texts if text]
    if not ocr_texts:
        raise RuntimeError("随机截图未识别出清晰文字，请重新打开编辑页再试")

    game_type = str(segment.get("game_type") or "游戏")
    all_segments = load_segments()
    history = [
        str(item.get("title") or "").strip()
        for item in all_segments
        if item.get("id") != segment.get("id")
        and item.get("game_type") == game_type
        and item.get("status") in {"draft", "ready", "uploading", "uploaded"}
        and str(item.get("title") or "").strip()
    ]
    history = history[-_TITLE_HISTORY_LIMIT:]
    prompt = f"""你是资深 B 站游戏区标题编辑。根据 OCR 文字，为一条{game_type}视频写 5 个可直接投稿的标题候选。

OCR 文字：{json.dumps(ocr_texts, ensure_ascii=False)}
已有标题（绝不能重复或改写得过于相似）：{json.dumps(history, ensure_ascii=False)}

标题风格：简洁、口语、有画面感和一点梗，让人想点开，但不要标题党。两字标题优先，信息不足时可用 3～8 字补足语义。
硬规则：
1. 每条 2～8 个汉字，标题只写内容主体；不要游戏名、序号、“第几期”、话题标签、引号或 Emoji。
2. 不能编造 OCR 里没有的具体角色、地图、战绩、剧情或机制；OCR 信息不足时写泛化但真实的现场感，不要硬凑专有名词。
3. 禁用“震惊”“必看”“史上最”“不看后悔”等低质标题党；不要重复同一种句式。
4. 必须参考“已有标题”：不能与其中任何标题重复，也不能仅替换近义词或语序形成近重复；5 条彼此也要有差异。
5. 按最推荐、最适合投稿的顺序排列，第一条必须是最佳推荐。
6. 只返回严格 JSON，不要 Markdown 或解释：{{"titles":["最佳标题","标题2","标题3","标题4","标题5"]}}。"""
    if progress_callback:
        progress_callback("generating", "OCR 完成，正在生成标题…")
    enabled_providers = [
        f"{item.get('name', item.get('type', 'unknown'))}/{item.get('model', '')}"
        for item in config.get("llm_providers", [])
        if item.get("enabled")
    ]
    logger.info(
        "[标题建议] LLM请求开始 segment={} thread={} prompt_chars={} history_count={} "
        "ocr_samples={} max_tokens={} timeout={} providers={}",
        segment.get("id"),
        threading.current_thread().name,
        len(prompt),
        len(history),
        len(ocr_texts),
        500,
        _TITLE_MODEL_TIMEOUT_SECONDS,
        enabled_providers,
    )
    llm_started = time.monotonic()
    try:
        # Call the provider synchronously.  It has its own timeout/failover
        # policy; wrapping it in asyncio.wait_for only cancels the wrapper,
        # leaving the actual request alive and breaking the serial queue.
        result = call_text_llm(
            [{"role": "user", "content": prompt}],
            config,
            temperature=0.7,
            max_tokens=500,
        )
    except Exception as exc:
        logger.exception(
            "[标题建议] LLM请求异常 segment={} thread={} elapsed={:.1f}s "
            "prompt_chars={} providers={} error_type={} error={}",
            segment.get("id"),
            threading.current_thread().name,
            time.monotonic() - llm_started,
            len(prompt),
            enabled_providers,
            type(exc).__name__,
            exc,
        )
        raise
    logger.info(
        "[标题建议] LLM请求返回 segment={} thread={} elapsed={:.1f}s success={} provider={} "
        "fail_reasons={}",
        segment.get("id"),
        threading.current_thread().name,
        time.monotonic() - llm_started,
        result.get("success"),
        result.get("provider_name"),
        result.get("fail_reasons", []),
    )
    if not result.get("success"):
        raise RuntimeError("标题生成不可用：" + "; ".join(result.get("fail_reasons", [])))

    titles: list[str] = []
    for title in _parse_title_suggestion_response(result.get("text", "")):
        if 2 <= len(title) <= 8 and not _is_title_too_similar(title, history + titles):
            titles.append(title)
    return titles[:5], len(sample)


@app.route("/api/segment/<segment_id>/title-suggestions", methods=["POST"])
def api_segment_title_suggestions(segment_id):
    """Start a title-suggestion job so the browser can show genuine progress."""
    seg = next((item for item in load_segments() if item.get("id") == segment_id), None)
    if not seg:
        return jsonify({"ok": False, "error": "片段不存在"}), 404
    job_id = uuid.uuid4().hex
    with _TITLE_SUGGESTION_JOBS_LOCK:
        _TITLE_SUGGESTION_JOBS[job_id] = {
            "segment_id": segment_id,
            "status": "queued",
            "message": "正在随机抽取截图…",
            "created_at": time.monotonic(),
        }

    def update_progress(status: str, message: str) -> None:
        with _TITLE_SUGGESTION_JOBS_LOCK:
            job = _TITLE_SUGGESTION_JOBS.get(job_id)
            if job:
                job.update({"status": status, "message": message})
        logger.info(f"[标题建议] job={job_id[:8]} segment={segment_id} {message}")

    def generate() -> None:
        started = time.monotonic()
        try:
            with _TITLE_GENERATION_LOCK:
                screenshots = _ensure_title_screenshots(seg)
                titles, sample_count = _generate_title_suggestions(seg, screenshots, update_progress)
            _save_title_suggestions(segment_id, titles, sample_count, source="manual")
            with _TITLE_SUGGESTION_JOBS_LOCK:
                job = _TITLE_SUGGESTION_JOBS.get(job_id)
                if job:
                    job.update({
                        "status": "done",
                        "message": f"已生成 {len(titles)} 个标题候选",
                        "titles": titles,
                        "ocr_sample_count": sample_count,
                    })
            logger.info(f"[标题建议] job={job_id[:8]} segment={segment_id} done elapsed={time.monotonic() - started:.1f}s titles={len(titles)}")
        except Exception as exc:
            logger.warning(f"[标题建议] job={job_id[:8]} segment={segment_id} failed elapsed={time.monotonic() - started:.1f}s: {exc}")
            with _TITLE_SUGGESTION_JOBS_LOCK:
                job = _TITLE_SUGGESTION_JOBS.get(job_id)
                if job:
                    job.update({"status": "failed", "error": str(exc), "message": "标题生成失败"})

    threading.Thread(target=generate, name=f"title-suggestion-{job_id[:8]}", daemon=True).start()
    return jsonify({"ok": True, "job_id": job_id})


@app.route("/api/segment/title-suggestions/<job_id>")
def api_segment_title_suggestion_status(job_id):
    with _TITLE_SUGGESTION_JOBS_LOCK:
        # Drop expired completed jobs opportunistically, keeping current jobs intact.
        cutoff = time.monotonic() - 15 * 60
        for stale_id, stale_job in list(_TITLE_SUGGESTION_JOBS.items()):
            if stale_job.get("created_at", 0) < cutoff and stale_job.get("status") in {"done", "failed"}:
                _TITLE_SUGGESTION_JOBS.pop(stale_id, None)
        job = _TITLE_SUGGESTION_JOBS.get(job_id)
        if not job:
            return jsonify({"ok": False, "error": "标题任务不存在或已过期"}), 404
        return jsonify({"ok": True, **{key: value for key, value in job.items() if key != "created_at"}})


def _next_auto_title_segment() -> dict | None:
    """Pick one ready segment that has no usable persisted recommendation."""
    now = datetime.now()
    candidates = []
    for segment in load_segments():
        if segment.get("status") != "ready":
            continue
        if segment.get("title_suggestions"):
            continue
        if segment.get("title_suggestions_status") == "running":
            try:
                started_at = datetime.fromisoformat(
                    str(segment.get("title_suggestions_started_at") or "")
                )
                if (now - started_at).total_seconds() < _AUTO_TITLE_STALE_RUNNING_SECONDS:
                    continue
                logger.warning(
                    "[自动标题] 检测到过期运行状态，重新入队 segment={} started_at={}",
                    segment.get("id"), started_at.isoformat(),
                )
            except ValueError:
                # Older/incomplete records may not have a timestamp; recover
                # them rather than leaving a video permanently unprocessed.
                logger.warning("[自动标题] 检测到无效运行状态，重新入队 segment={}", segment.get("id"))
        retry_at = segment.get("title_suggestions_next_retry_at")
        if retry_at:
            try:
                if datetime.fromisoformat(str(retry_at)) > now:
                    continue
            except ValueError:
                pass
        candidates.append(segment)
    # Preserve the user's clip ordering where numbers are available.
    candidates.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")))
    return candidates[0] if candidates else None


def _run_auto_title_for_segment(segment: dict) -> None:
    segment_id = str(segment.get("id") or "")
    if not segment_id:
        return
    # Mark it first so a service loop cannot enqueue it again while OCR/model
    # generation is in progress.
    segments = load_segments()
    stored = next((item for item in segments if item.get("id") == segment_id), None)
    if not stored or stored.get("status") != "ready" or stored.get("title_suggestions"):
        return
    stored["title_suggestions_status"] = "running"
    stored["title_suggestions_started_at"] = datetime.now().isoformat()
    save_segments(segments)
    started = time.monotonic()
    logger.info("[自动标题] 开始 segment={}", segment_id)
    try:
        with _TITLE_GENERATION_LOCK:
            screenshots = _ensure_title_screenshots(stored)
            titles, sample_count = _generate_title_suggestions(stored, screenshots)
        _save_title_suggestions(segment_id, titles, sample_count, source="auto")
        logger.info(
            "[自动标题] 完成 segment={} elapsed={:.1f}s titles={}",
            segment_id, time.monotonic() - started, len(titles),
        )
    except Exception as exc:
        _mark_auto_title_failure(segment_id, str(exc))
        logger.warning(
            "[自动标题] 失败 segment={} elapsed={:.1f}s retry_in={}s error={}",
            segment_id, time.monotonic() - started, _AUTO_TITLE_RETRY_SECONDS, exc,
        )


def _auto_title_suggestion_loop() -> None:
    """Serially generate title recommendations for ready-to-publish videos."""
    logger.info("[自动标题] 后台队列已启动（串行，每 {} 秒扫描）", _AUTO_TITLE_INTERVAL_SECONDS)
    while True:
        try:
            segment = _next_auto_title_segment()
            if segment:
                _run_auto_title_for_segment(segment)
                continue
        except Exception as exc:
            logger.exception("[自动标题] 队列扫描异常: {}", exc)
        time.sleep(_AUTO_TITLE_INTERVAL_SECONDS)


# ── API: Next number ────────────────────────────────────────────────

@app.route("/api/next-number")
def api_next_number():
    game_type = request.args.get("game_type", "")
    n = processor.get_next_number(game_type)
    return jsonify(n)


# ── API: Published ───────────────────────────────────────────────────

@app.route("/api/published")
def api_published():
    segs = load_segments()
    published = [s for s in segs if s["status"] == "uploaded"]
    published.sort(key=lambda s: s.get("upload_result", {}).get("uploaded_at", ""), reverse=True)
    return jsonify(published)


def _load_bilibili_collections_scan() -> dict:
    if not os.path.isfile(_BILIBILI_COLLECTIONS_SCAN_PATH):
        return {"has_scan": False, "suggestions": [], "existing": []}
    try:
        with open(_BILIBILI_COLLECTIONS_SCAN_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {"has_scan": False, "suggestions": [], "existing": []}
    except (OSError, json.JSONDecodeError):
        return {"has_scan": False, "suggestions": [], "existing": []}


def _save_bilibili_collections_scan(data: dict):
    os.makedirs(os.path.dirname(_BILIBILI_COLLECTIONS_SCAN_PATH), exist_ok=True)
    tmp_path = _BILIBILI_COLLECTIONS_SCAN_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, _BILIBILI_COLLECTIONS_SCAN_PATH)


def _collection_key(name: str) -> str:
    return re.sub(r"\s+", " ", str(name or "")).strip().casefold()


def _load_bilibili_collections_plan() -> dict:
    if not os.path.isfile(_BILIBILI_COLLECTIONS_PLAN_PATH):
        return {"selected": [], "blacklist": [], "items": {}, "updated_at": None}
    try:
        with open(_BILIBILI_COLLECTIONS_PLAN_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {"selected": [], "blacklist": [], "items": {}, "updated_at": None}
    except (OSError, json.JSONDecodeError):
        return {"selected": [], "blacklist": [], "items": {}, "updated_at": None}


def _save_bilibili_collections_plan(data: dict):
    os.makedirs(os.path.dirname(_BILIBILI_COLLECTIONS_PLAN_PATH), exist_ok=True)
    data["updated_at"] = datetime.now().isoformat(timespec="seconds")
    tmp_path = _BILIBILI_COLLECTIONS_PLAN_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, _BILIBILI_COLLECTIONS_PLAN_PATH)


def _load_bilibili_collection_bindings_scan() -> dict:
    if not os.path.isfile(_BILIBILI_COLLECTION_BINDINGS_SCAN_PATH):
        return {"has_scan": False, "relations": [], "collections": [], "videos": []}
    try:
        with open(_BILIBILI_COLLECTION_BINDINGS_SCAN_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {"has_scan": False, "relations": []}
    except (OSError, json.JSONDecodeError):
        return {"has_scan": False, "relations": []}


def _save_bilibili_collection_bindings_scan(data: dict):
    os.makedirs(os.path.dirname(_BILIBILI_COLLECTION_BINDINGS_SCAN_PATH), exist_ok=True)
    tmp_path = _BILIBILI_COLLECTION_BINDINGS_SCAN_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, _BILIBILI_COLLECTION_BINDINGS_SCAN_PATH)


def _load_bilibili_collection_bindings_plan() -> dict:
    defaults = {
        "selected": [],
        "blacklist": [],
        "blacklist_collections": [],
        "applied": [],
        "updated_at": None,
    }
    if not os.path.isfile(_BILIBILI_COLLECTION_BINDINGS_PLAN_PATH):
        return defaults
    try:
        with open(_BILIBILI_COLLECTION_BINDINGS_PLAN_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return defaults
        for key, value in defaults.items():
            data.setdefault(key, value)
        return data
    except (OSError, json.JSONDecodeError):
        return defaults


def _collection_binding_is_blacklisted(relation: dict, plan: dict) -> bool:
    """Check both legacy per-video and stable per-collection blacklist entries."""
    if str(relation.get("key") or "") in {str(key) for key in plan.get("blacklist") or []}:
        return True
    collection_ids = {str(value) for value in plan.get("blacklist_collections") or []}
    return str(relation.get("season_id") or "") in collection_ids


def _save_bilibili_collection_bindings_plan(data: dict):
    os.makedirs(os.path.dirname(_BILIBILI_COLLECTION_BINDINGS_PLAN_PATH), exist_ok=True)
    data["updated_at"] = datetime.now().isoformat(timespec="seconds")
    tmp_path = _BILIBILI_COLLECTION_BINDINGS_PLAN_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, _BILIBILI_COLLECTION_BINDINGS_PLAN_PATH)


def _bilibili_manage_session() -> tuple[requests.Session, str]:
    cookies = _load_golive_cookies()
    session = requests.Session()
    session.cookies.update(cookies)
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/152 Safari/537.36",
        "Origin": "https://member.bilibili.com",
        "Referer": "https://member.bilibili.com/platform/upload/video/frame",
    })
    return session, str(cookies.get("bili_jct") or "")


def _find_local_bilibili_covers(source: dict) -> list[str]:
    """Find all local upload screenshots for a submission BV号."""
    bvid = str(source.get("bvid") or "").strip()
    if not bvid:
        return []
    try:
        segments = load_segments()
    except Exception:
        segments = []
    for segment in segments:
        result = segment.get("upload_result") or {}
        if str(result.get("bvid") or "").strip() != bvid:
            continue
        selected = str(segment.get("cover_path") or "").strip()
        segment_id = str(segment.get("id") or "").strip()
        if segment_id:
            screenshot_dir = os.path.join(_SCREENSHOTS_DIR, segment_id)
            paths = [str(path) for path in sorted(Path(screenshot_dir).glob("*.jpg")) if path.is_file()]
            if paths:
                return paths
        if selected and os.path.isfile(selected):
            return [selected]
    return []


def _find_local_bilibili_cover(source: dict) -> str:
    """Find the selected upload screenshot, falling back to the first screenshot."""
    paths = _find_local_bilibili_covers(source)
    selected = str(source.get("cover_path") or "").strip()
    if selected and selected in paths:
        return selected
    return paths[0] if paths else ""


def _resolve_bilibili_video_cid(session: requests.Session, bvid: str) -> int:
    response = session.get("https://api.bilibili.com/x/player/pagelist", params={"bvid": bvid}, timeout=60)
    response.raise_for_status()
    body = response.json()
    pages = body.get("data") or []
    return int((pages[0] or {}).get("cid") or 0) if pages else 0


def _bilibili_binding_number(title: str) -> int:
    match = re.search(r"\d+", str(title or ""))
    return int(match.group()) if match else 2**63 - 1


def _prepare_bilibili_cover(session: requests.Session, csrf: str, source: dict) -> dict:
    from PIL import Image

    pic = str(source.get("pic") or "")
    if pic.startswith("//"):
        pic = "https:" + pic
    local_source = _find_local_bilibili_cover(source)
    if local_source:
        logger.info("[B站合集] 使用本地投稿截图作为封面 source_bvid={} path={}", source.get("bvid"), local_source)
        image = Image.open(local_source).convert("RGB")
    else:
        if not pic:
            raise RuntimeError("匹配投稿没有本地截图或封面地址")
        logger.info("[B站合集] 本地没有投稿截图，回退读取 B站封面 source_bvid={}", source.get("bvid"))
        response = session.get(pic, timeout=60)
        response.raise_for_status()
        image = Image.open(io.BytesIO(response.content)).convert("RGB")
    target_ratio = 1146 / 717
    width, height = image.size
    if width / height > target_ratio:
        crop_width = int(height * target_ratio)
        left = (width - crop_width) // 2
        image = image.crop((left, 0, left + crop_width, height))
    else:
        crop_height = int(width / target_ratio)
        top = (height - crop_height) // 2
        image = image.crop((0, top, width, top + crop_height))
    image = image.resize((1146, 717), Image.Resampling.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=90, optimize=True)
    image_bytes = buffer.getvalue()
    cover_data = "data:image/jpeg;base64," + base64.b64encode(image_bytes).decode()
    os.makedirs(_BILIBILI_COLLECTION_COVERS_DIR, exist_ok=True)
    cache_key = hashlib.sha256(str(source.get("bvid") or pic).encode("utf-8")).hexdigest()
    local_path = os.path.join(_BILIBILI_COLLECTION_COVERS_DIR, f"{cache_key}.jpg")
    with open(local_path, "wb") as cached:
        cached.write(image_bytes)
    upload = session.post(
        "https://member.bilibili.com/x/vu/web/cover/up",
        params={"ts": int(time.time() * 1000)},
        data={"csrf": csrf, "cover": cover_data},
        timeout=120,
    )
    upload.raise_for_status()
    body = upload.json()
    if body.get("code") != 0 or not (body.get("data") or {}).get("url"):
        raise RuntimeError(f"B站封面上传失败：{body.get('message', body.get('code'))}")
    return {
        "cover_url": body["data"]["url"],
        "cover_path": local_path,
        "source_title": source.get("title", ""),
        "source_bvid": source.get("bvid", ""),
        "source_pic": pic,
        "source_local_cover": local_source,
        "width": 1146,
        "height": 717,
        "format": "jpeg",
    }


@app.route("/api/bilibili/collections/plan", methods=["GET", "POST"])
def api_bilibili_collections_plan():
    if request.method == "GET":
        return jsonify({"ok": True, **_load_bilibili_collections_plan()})
    payload = request.get_json(silent=True) or {}
    plan = _load_bilibili_collections_plan()
    blacklist = {_collection_key(x): str(x).strip() for x in plan.get("blacklist", []) if str(x).strip()}
    for name in payload.get("blacklist_add", []) or []:
        if str(name).strip():
            blacklist[_collection_key(name)] = str(name).strip()
    for name in payload.get("blacklist_remove", []) or []:
        blacklist.pop(_collection_key(name), None)
    selected = [str(x).strip() for x in payload.get("selected", plan.get("selected", [])) if str(x).strip()]
    selected = [x for x in selected if _collection_key(x) not in blacklist]
    plan.update({"selected": selected, "blacklist": list(blacklist.values())})
    _save_bilibili_collections_plan(plan)
    return jsonify({"ok": True, **plan})


@app.route("/api/bilibili/collections/covers/prepare", methods=["POST"])
def api_bilibili_collections_prepare_covers():
    payload = request.get_json(silent=True) or {}
    scan = _load_bilibili_collections_scan()
    plan = _load_bilibili_collections_plan()
    names = [str(x).strip() for x in payload.get("names", plan.get("selected", [])) if str(x).strip()]
    sources = scan.get("sources") or {}
    session, csrf = _bilibili_manage_session()
    if not csrf:
        return jsonify({"ok": False, "error": "缺少 B站 bili_jct"}), 400
    results = dict(plan.get("items") or {})
    for name in names:
        key = _collection_key(name)
        source = sources.get(key)
        if not source:
            results[key] = {"name": name, "status": "needs_manual", "error": "没有找到匹配投稿封面"}
            continue
        try:
            chosen = (results.get(key) or {}).get("source_local_cover")
            prepare_source = {**source, "cover_path": chosen} if chosen else source
            results[key] = {"name": name, "status": "ready", **_prepare_bilibili_cover(session, csrf, prepare_source)}
        except Exception as exc:
            logger.exception("[B站合集] 准备封面失败 name={}", name)
            results[key] = {"name": name, "status": "cover_failed", "error": str(exc)}
    plan.update({"selected": names, "items": results})
    _save_bilibili_collections_plan(plan)
    return jsonify({"ok": True, "items": [results[_collection_key(x)] for x in names]})


@app.route("/api/bilibili/collection-bindings/scan", methods=["GET", "POST"])
def api_bilibili_collection_bindings_scan():
    if request.method == "GET":
        return jsonify({"ok": True, **_load_bilibili_collection_bindings_scan()})
    payload = request.get_json(silent=True) or {}
    mode = payload.get("mode", "incremental")
    if mode not in {"full", "incremental"}:
        return jsonify({"ok": False, "error": "扫描模式必须是 full 或 incremental"}), 400
    credential = _make_credential()
    if not credential.sessdata:
        return jsonify({"ok": False, "error": "未找到本地 B站登录凭证"}), 400
    try:
        result = scan_collection_bindings_sync(credential, None if mode == "full" else 2)
        previous = _load_bilibili_collection_bindings_scan()
        if mode == "incremental" and previous.get("has_scan"):
            result["relations"] = reconcile_collection_binding_relations(
                result, previous.get("relations", [])
            )
        result.update({"ok": True, "has_scan": True, "scan_mode": mode,
                       "scanned_at": datetime.now().isoformat(timespec="seconds")})
        _save_bilibili_collection_bindings_scan(result)
        return jsonify(result)
    except Exception as exc:
        logger.exception("[B站合集关联] 扫描失败")
        return jsonify({"ok": False, "error": str(exc)}), 502


@app.route("/api/bilibili/collection-bindings/plan", methods=["GET", "POST"])
def api_bilibili_collection_bindings_plan():
    if request.method == "GET":
        return jsonify({"ok": True, **_load_bilibili_collection_bindings_plan()})
    payload = request.get_json(silent=True) or {}
    plan = _load_bilibili_collection_bindings_plan()
    blacklist = set(plan.get("blacklist") or [])
    blacklist.update(str(x) for x in (payload.get("blacklist_add") or []) if str(x).strip())
    blacklist.difference_update(str(x) for x in (payload.get("blacklist_remove") or []) if str(x).strip())
    blacklist_collections = {str(value) for value in plan.get("blacklist_collections") or [] if str(value).strip()}
    blacklist_collections.update(
        str(value) for value in (payload.get("blacklist_collections_add") or []) if str(value).strip()
    )
    blacklist_collections.difference_update(
        str(value) for value in (payload.get("blacklist_collections_remove") or []) if str(value).strip()
    )
    selected = [str(x) for x in payload.get("selected", plan.get("selected", [])) if str(x).strip()]
    relation_map = {
        str(item.get("key")): item
        for item in _load_bilibili_collection_bindings_scan().get("relations", [])
        if item.get("key")
    }
    selected = [
        key for key in selected
        if key not in blacklist
        and str((relation_map.get(key) or {}).get("season_id") or "") not in blacklist_collections
    ]
    plan.update({
        "selected": selected,
        "blacklist": sorted(blacklist),
        "blacklist_collections": sorted(blacklist_collections),
    })
    _save_bilibili_collection_bindings_plan(plan)
    return jsonify({"ok": True, **plan})


@app.route("/api/bilibili/collection-bindings/apply", methods=["POST"])
def api_bilibili_collection_bindings_apply():
    payload = request.get_json(silent=True) or {}
    scan = _load_bilibili_collection_bindings_scan()
    plan = _load_bilibili_collection_bindings_plan()
    keys = [str(x) for x in payload.get("keys", plan.get("selected", [])) if str(x).strip()]
    relation_map = {item.get("key"): item for item in scan.get("relations", [])}
    relations = [
        relation_map[key]
        for key in keys
        if key in relation_map and not _collection_binding_is_blacklisted(relation_map[key], plan)
    ]
    if not relations:
        return jsonify({"ok": False, "error": "没有可加入的投稿关系"}), 400
    session, csrf = _bilibili_manage_session()
    if not csrf:
        return jsonify({"ok": False, "error": "缺少 B站 bili_jct"}), 400
    groups = {}
    for item in relations:
        groups.setdefault((item["season_id"], item["section_id"], item["collection_name"]), []).append(item)
    applied = set(plan.get("applied") or [])
    results = []
    ordered_groups = sorted(
        groups.items(),
        key=lambda pair: (
            min(_bilibili_binding_number(item.get("title")) for item in pair[1]),
            pair[0][2].casefold(),
        ),
    )
    for (season_id, section_id, collection_name), group in ordered_groups:
        group.sort(key=lambda item: (_bilibili_binding_number(item.get("title")), item.get("title", "")))
        logger.info(
            "[B站合集关联] 按集数顺序加入：合集={} 顺序={}",
            collection_name, "、".join(item.get("title", "") for item in group),
        )
        episodes = []
        for item in group:
            cid = int(item.get("cid") or 0)
            if not cid:
                cid = _resolve_bilibili_video_cid(session, item["bvid"])
            if not cid:
                results.extend({"key": item["key"], "title": item["title"], "status": "failed", "error": "无法获取视频 cid"} for item in [item])
                continue
            episodes.append({"aid": item["aid"], "cid": cid, "title": item["title"], "charging_pay": 0})
        if not episodes:
            continue
        try:
            response = session.post(
                "https://member.bilibili.com/x2/creative/web/season/section/episodes/add",
                params={"csrf": csrf},
                json={"sectionId": section_id, "episodes": episodes},
                timeout=120,
            )
            response.raise_for_status()
            body = response.json()
            if body.get("code") != 0:
                raise RuntimeError(body.get("message", body.get("code")))
            for item in group:
                if any(ep.get("aid") == item["aid"] for ep in episodes):
                    applied.add(item["key"])
                    results.append({"key": item["key"], "title": item["title"], "collection_name": collection_name, "status": "added"})
            logger.info("[B站合集关联] 批量加入成功：合集={} season_id={} 投稿 {} 条", collection_name, season_id, len(episodes))
        except Exception as exc:
            logger.exception("[B站合集关联] 批量加入失败：合集={}", collection_name)
            results.extend({"key": item["key"], "title": item["title"], "collection_name": collection_name, "status": "failed", "error": str(exc)} for item in group)
        if len(groups) > 1:
            time.sleep(5 + random.uniform(0, 2))
    plan.update({"applied": sorted(applied), "selected": [key for key in plan.get("selected", []) if key not in applied]})
    _save_bilibili_collection_bindings_plan(plan)
    return jsonify({"ok": all(item["status"] == "added" for item in results), "results": results})


@app.route("/api/bilibili/collections/cover-options")
def api_bilibili_collection_cover_options():
    name = str(request.args.get("name") or "").strip()
    plan = _load_bilibili_collections_plan()
    item = (plan.get("items") or {}).get(_collection_key(name)) or {}
    paths = _find_local_bilibili_covers({"bvid": item.get("source_bvid")})
    if not paths:
        return jsonify({"ok": False, "error": "没有找到该投稿的本地截图"}), 404
    selected = str(item.get("source_local_cover") or item.get("cover_path") or "")
    return jsonify({
        "ok": True,
        "options": [
            {"index": i, "name": os.path.basename(path), "selected": path == selected,
             "url": f"/api/bilibili/collections/cover-option?name={requests.utils.quote(name)}&index={i}"}
            for i, path in enumerate(paths)
        ],
    })


@app.route("/api/bilibili/collections/cover-option")
def api_bilibili_collection_cover_option():
    name = str(request.args.get("name") or "").strip()
    try:
        index = int(request.args.get("index", "-1"))
    except ValueError:
        index = -1
    plan = _load_bilibili_collections_plan()
    item = (plan.get("items") or {}).get(_collection_key(name)) or {}
    paths = _find_local_bilibili_covers({"bvid": item.get("source_bvid")})
    if index < 0 or index >= len(paths):
        return jsonify({"ok": False, "error": "截图序号无效"}), 404
    with open(paths[index], "rb") as image_file:
        return Response(image_file.read(), mimetype="image/jpeg", headers={"Cache-Control": "public, max-age=3600"})


@app.route("/api/bilibili/collections/cover-select", methods=["POST"])
def api_bilibili_collection_cover_select():
    payload = request.get_json(silent=True) or {}
    name = str(payload.get("name") or "").strip()
    try:
        index = int(payload.get("index", -1))
    except (TypeError, ValueError):
        index = -1
    plan = _load_bilibili_collections_plan()
    items = plan.get("items") or {}
    key = _collection_key(name)
    item = items.get(key) or {}
    paths = _find_local_bilibili_covers({"bvid": item.get("source_bvid")})
    if index < 0 or index >= len(paths):
        return jsonify({"ok": False, "error": "截图序号无效"}), 400
    item.update({"name": name, "source_local_cover": paths[index], "cover_path": paths[index]})
    item["cover_url"] = ""
    item.pop("error", None)
    items[key] = item
    plan["items"] = items
    _save_bilibili_collections_plan(plan)
    logger.info("[B站合集] 已选择本地封面 name={} path={}", name, paths[index])
    return jsonify({"ok": True, "name": name, "path": paths[index]})


@app.route("/api/bilibili/collections/cover")
def api_bilibili_collection_cover():
    """Serve a prepared cover from the local cache, with a legacy remote fallback."""
    name = str(request.args.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "缺少合集名称"}), 400
    item = (_load_bilibili_collections_plan().get("items") or {}).get(_collection_key(name)) or {}
    local_path = str(item.get("cover_path") or "")
    if not local_path:
        local_path = _find_local_bilibili_cover({"bvid": item.get("source_bvid")})
    if local_path and os.path.isfile(local_path):
        return Response(
            open(local_path, "rb").read(),
            mimetype="image/jpeg",
            headers={"Cache-Control": "public, max-age=3600"},
        )
    cover_url = str(item.get("cover_url") or "").strip()
    if not cover_url:
        return jsonify({"ok": False, "error": "没有可用封面"}), 404
    try:
        response = requests.get(cover_url, timeout=30)
        response.raise_for_status()
        content_type = response.headers.get("Content-Type", "image/jpeg").split(";", 1)[0]
        return Response(
            response.content,
            mimetype=content_type,
            headers={"Cache-Control": "public, max-age=3600"},
        )
    except Exception as exc:
        logger.warning("[B站合集] 读取封面失败 name={} error={}", name, exc)
        return jsonify({"ok": False, "error": "封面读取失败"}), 502


@app.route("/api/bilibili/collections/create-batch", methods=["POST"])
def api_bilibili_collections_create_batch():
    payload = request.get_json(silent=True) or {}
    plan = _load_bilibili_collections_plan()
    names = [str(x).strip() for x in payload.get("names", plan.get("selected", [])) if str(x).strip()]
    items = plan.get("items") or {}
    session, csrf = _bilibili_manage_session()
    if not csrf:
        return jsonify({"ok": False, "error": "缺少 B站 bili_jct"}), 400
    sources = _load_bilibili_collections_scan().get("sources") or {}
    for name in names:
        key = _collection_key(name)
        item = items.get(key) or {}
        # 选择本地截图后 cover_path 会等于 source_local_cover；即使旧计划里还留着旧
        # cover_url，也要先把新选择的截图上传，再创建合集。
        if item.get("cover_url") and item.get("cover_path") != item.get("source_local_cover"):
            continue
        source = sources.get(key)
        if not source:
            return jsonify({"ok": False, "error": "以下合集没有可用封面：" + name}), 400
        chosen = item.get("source_local_cover") or item.get("cover_path")
        prepare_source = {**source, "cover_path": chosen} if chosen else source
        try:
            logger.info("[B站合集] 创建前自动上传封面 name={}", name)
            items[key] = {"name": name, "status": "ready", **_prepare_bilibili_cover(session, csrf, prepare_source)}
        except Exception as exc:
            logger.exception("[B站合集] 创建前上传封面失败 name={}", name)
            return jsonify({"ok": False, "error": f"{name} 封面上传失败：{exc}"}), 502
    plan["items"] = items
    _save_bilibili_collections_plan(plan)
    results = []
    for name in names:
        existing_item = items.get(_collection_key(name)) or {}
        if existing_item.get("status") == "created" and existing_item.get("season_id"):
            results.append({
                "name": name,
                "status": "already_created",
                "season_id": existing_item.get("season_id"),
                "cover_url": existing_item.get("cover_url", ""),
            })
            logger.info("[B站合集] 跳过已创建合集 name={} season_id={}", name, existing_item.get("season_id"))
            continue
        item = items[_collection_key(name)]
        try:
            body = None
            for attempt in range(1, 4):
                response = session.post(
                    "https://member.bilibili.com/x2/creative/web/season/add",
                    data={"title": name, "desc": f"{name}投稿合集", "cover": item["cover_url"], "season_price": 0, "csrf": csrf},
                    timeout=90,
                )
                response.raise_for_status()
                body = response.json()
                if body.get("code") == 0:
                    break
                message = str(body.get("message", body.get("code")))
                if "过于频繁" not in message and "频繁" not in message:
                    raise RuntimeError(message)
                if attempt >= 3:
                    raise RuntimeError(message)
                logger.warning(
                    "[B站合集] 创建过于频繁 name={}，指数退避等待后重试 ({}/3)",
                    name, attempt,
                )
                backoff = _BILIBILI_COLLECTION_CREATE_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
                time.sleep(backoff + random.uniform(0, 2))
            result = {"name": name, "status": "created", "season_id": body.get("data"), "cover_url": item["cover_url"]}
        except Exception as exc:
            logger.exception("[B站合集] 创建失败 name={}", name)
            result = {"name": name, "status": "failed", "error": str(exc)}
        results.append(result)
        items[_collection_key(name)] = {**item, **result}
        if name != names[-1] and result["status"] == "created":
            wait_seconds = _BILIBILI_COLLECTION_CREATE_BACKOFF_BASE_SECONDS + random.uniform(0, 2)
            logger.info("[B站合集] 批量创建间隔等待约 {:.1f} 秒", wait_seconds)
            time.sleep(wait_seconds)
    plan["items"] = items
    _save_bilibili_collections_plan(plan)
    return jsonify({"ok": all(x["status"] in {"created", "already_created"} for x in results), "results": results})


@app.route("/api/bilibili/missing-collections", methods=["GET", "POST"])
def api_bilibili_missing_collections():
    """Read the cached result or trigger a full/incremental B站 scan."""
    if request.method == "GET":
        scan = _load_bilibili_collections_scan()
        plan = _load_bilibili_collections_plan()
        created = {
            _collection_key(item.get("name"))
            for item in (plan.get("items") or {}).values()
            if item.get("status") == "created" and item.get("season_id")
        }
        if created:
            scan["suggestions"] = [
                name for name in (scan.get("suggestions") or [])
                if _collection_key(name) not in created
            ]
        return jsonify({"ok": True, **scan})

    payload = request.get_json(silent=True) or {}
    scan_mode = payload.get("mode", "incremental")
    if scan_mode not in {"full", "incremental"}:
        return jsonify({"ok": False, "error": "扫描模式必须是 full 或 incremental"}), 400

    logger.info("[管理后台] 收到 B站合集{}扫描请求", "全量" if scan_mode == "full" else "增量")
    credential = _make_credential()
    if not credential.sessdata:
        return jsonify({
            "ok": False,
            "error": "未找到本地 B站登录凭证（golive/cookies.json）",
        }), 400
    try:
        page_limit = None if scan_mode == "full" else 2
        result = suggest_missing_collections_sync(credential, video_page_limit=page_limit)
        if scan_mode == "incremental":
            previous = _load_bilibili_collections_scan()
            previous_suggestions = previous.get("suggestions") if previous.get("has_scan") else []
            previous_sources = previous.get("sources") if previous.get("has_scan") else {}
            existing_keys = {
                re.sub(r"^合集[·\s：:]", "", str(name or "")).strip().casefold()
                for name in result.get("existing", [])
            }
            merged = []
            seen = set()
            for name in [*(previous_suggestions or []), *(result.get("suggestions") or [])]:
                key = re.sub(r"\s+", " ", str(name or "")).strip().casefold()
                if not key or key in seen or key in existing_keys:
                    continue
                seen.add(key)
                merged.append(str(name).strip())
            result["suggestions"] = merged
            result["sources"] = {**(previous_sources or {}), **(result.get("sources") or {})}
        result.update({
            "ok": True,
            "has_scan": True,
            "scan_mode": scan_mode,
            "scanned_at": datetime.now().isoformat(timespec="seconds"),
        })
        plan = _load_bilibili_collections_plan()
        created = {
            _collection_key(item.get("name"))
            for item in (plan.get("items") or {}).values()
            if item.get("status") == "created" and item.get("season_id")
        }
        if created:
            result["suggestions"] = [
                name for name in (result.get("suggestions") or [])
                if _collection_key(name) not in created
            ]
        _save_bilibili_collections_scan(result)
        logger.info(
            "[管理后台] B站合集{}扫描成功：投稿 {} 条，待创建 {} 个",
            "全量" if scan_mode == "full" else "增量",
            result.get("titles_scanned", 0), len(result.get("suggestions", [])),
        )
        return jsonify(result)
    except Exception as exc:
        logger.exception("读取 B站投稿合集建议失败")
        error_text = str(exc)
        if "状态码：412" in error_text or "code=412" in error_text:
            error_text = "B站返回 412 风控：浏览器页面接口可用，但当前服务端请求被安全策略拒绝，请稍后重试或直接使用浏览器会话。"
        return jsonify({"ok": False, "error": error_text}), 502


# ── API: Published video archive ────────────────────────────────────

@app.route("/api/archive/status")
def api_archive_status():
    return jsonify(_archive_snapshot())


@app.route("/api/archive/log")
def api_archive_log():
    try:
        with open(_ARCHIVE_LOG_PATH, encoding="utf-8") as f:
            lines = f.readlines()[-300:]
    except OSError:
        lines = []
    return jsonify({"ok": True, "log": "".join(lines)})


@app.route("/api/archive/scan", methods=["POST"])
def api_archive_scan():
    try:
        root = _archive_root()
        if not os.path.isdir(root):
            return jsonify({"ok": False, "error": f"归档目录不可访问: {root}"}), 400
        return jsonify(_archive_scan())
    except Exception as exc:
        logger.exception("[视频归档] 扫描失败")
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/archive/start", methods=["POST"])
def api_archive_start():
    global _ARCHIVE_THREAD
    root = _archive_root()
    if not os.path.isdir(root):
        return jsonify({"ok": False, "error": f"归档目录不可访问: {root}"}), 400
    with _ARCHIVE_LOCK:
        state = _load_archive_state()
        pending = [j for j in state.get("jobs", []) if j.get("status") in {"pending", "paused", "failed"}]
        if not pending:
            return jsonify({"ok": False, "error": "没有待归档或可重试的视频，请先扫描"}), 400
        if _ARCHIVE_THREAD and _ARCHIVE_THREAD.is_alive():
            return jsonify({"ok": False, "error": "归档任务已经在运行"}), 400
        # A service restart can leave records in copying even though no worker
        # exists anymore. Requeue them safely; completed target files are
        # skipped by the size check in the worker.
        stale_copying = 0
        for job in state.get("jobs", []):
            if job.get("status") == "copying":
                job["status"] = "pending"
                job["error"] = ""
                stale_copying += 1
        if stale_copying:
            pending = [j for j in state.get("jobs", []) if j.get("status") in {"pending", "paused", "failed"}]
            _archive_log(f"检测到 {stale_copying} 个中断状态，已重新排队")
        run_id = uuid.uuid4().hex
        for job in pending:
            if job.get("status") in {"paused", "failed"}:
                job["status"] = "pending"
                job["error"] = ""
            job.pop("job_id", None)
        pending[0]["job_id"] = run_id
        _ARCHIVE_STOP.clear()
        _save_archive_state(state)
        _ARCHIVE_THREAD = threading.Thread(target=_archive_worker, args=(run_id,), name="video-archive", daemon=True)
        _ARCHIVE_THREAD.start()
    logger.info("[视频归档] 启动 job=%s pending=%s", run_id, len(pending))
    return jsonify({"ok": True, "job_id": run_id})


@app.route("/api/archive/pause", methods=["POST"])
def api_archive_pause():
    _ARCHIVE_STOP.set()
    with _ARCHIVE_LOCK:
        state = _load_archive_state()
        for job in state.get("jobs", []):
            if job.get("status") in {"pending", "copying"}:
                job["status"] = "paused"
                job["updated_at"] = datetime.now().isoformat()
        _save_archive_state(state)
    return jsonify({"ok": True})


@app.route("/api/archive/retry/<segment_id>", methods=["POST"])
def api_archive_retry(segment_id):
    with _ARCHIVE_LOCK:
        state = _load_archive_state()
        job = next((j for j in state.get("jobs", []) if str(j.get("segment_id")) == str(segment_id)), None)
        if not job:
            return jsonify({"ok": False, "error": "归档记录不存在"}), 404
        job.update({"status": "pending", "error": "", "copied_bytes": 0,
                    "updated_at": datetime.now().isoformat()})
        _save_archive_state(state)
    return jsonify({"ok": True})


# ── API: Re-edit published ────────────────────────────────────────────

@app.route("/api/published/<segment_id>/re-edit", methods=["POST"])
def api_published_re_edit(segment_id):
    """Re-edit a published video: set status back to 'ready', clear upload_result and scheduled_at."""
    segs = load_segments()
    seg = None
    for s in segs:
        if s["id"] == segment_id:
            seg = s
            break
    if not seg:
        return jsonify({"ok": False, "error": "片段不存在"}), 404
    if seg["status"] != "uploaded":
        return jsonify({"ok": False, "error": f"当前状态无法重新编辑: {seg['status']}"}), 400

    seg["status"] = "ready"
    seg["upload_result"] = None
    seg["scheduled_at"] = None
    save_segments(segs)

    _log_upload(f"[重新编辑] segment={segment_id} 已从 uploaded 改为 ready")
    return jsonify({"ok": True})


# ── API: Upload ─────────────────────────────────────────────────────

@app.route("/api/upload", methods=["POST"])
def api_upload():
    data = request.get_json(force=True) or {}
    segment_id = data.get("segment_id", "")
    segs = load_segments()
    seg = next((s for s in segs if s["id"] == segment_id), None)

    # 优先使用请求中传入的凭证，否则从 golive cookies.json 读取
    sessdata = (data.get("sessdata") or "").strip()
    bili_jct = (data.get("bili_jct") or "").strip()
    buvid3 = (data.get("buvid3") or "").strip()

    if not sessdata or not bili_jct:
        golive_cookies = _load_golive_cookies()
        sessdata = golive_cookies.get("SESSDATA", "")
        bili_jct = golive_cookies.get("bili_jct", "")
        buvid3 = golive_cookies.get("buvid3", "")

    if not sessdata or not bili_jct:
        _log_upload(f"[手动上传] segment={segment_id} 凭证缺失，跳过")
        _notify_upload_failure(segment_id, "golive Cookie 缺失，请先登录 B站", "手动上传", seg)
        return jsonify({"ok": False, "error": "SESSDATA 和 BILI_JCT 不能为空，请先通过 golive 登录 B站"})

    if not seg:
        _log_upload(f"[手动上传] segment={segment_id} 片段不存在")
        _notify_upload_failure(segment_id, "片段不存在", "手动上传")
        return jsonify({"ok": False, "error": "片段不存在"})
    if seg["status"] not in ("ready", "draft"):
        _log_upload(f"[手动上传] segment={segment_id} 状态无法上传: {seg['status']}")
        return jsonify({"ok": False, "error": f"当前状态无法上传: {seg['status']}"})

    file_path = seg["file_path"]
    if not os.path.isfile(file_path):
        _log_upload(f"[手动上传] segment={segment_id} 视频文件不存在: {file_path}")
        _notify_upload_failure(segment_id, f"视频文件不存在: {file_path}", "手动上传", seg)
        return jsonify({"ok": False, "error": f"视频文件不存在: {file_path}"})

    title = seg.get("full_name") or seg.get("file_name", "untitled")
    tags = seg.get("tags", [])
    if not tags:
        _log_upload(f"[手动上传] segment={segment_id} 标签为空")
        _notify_upload_failure(segment_id, "至少需要一个标签，请先编辑", "手动上传", seg)
        return jsonify({"ok": False, "error": "至少需要一个标签，请先编辑"})

    type_id = seg.get("type_id", 1008)
    topic_id = seg.get("topic_id")
    mission_id = seg.get("mission_id")
    # 转换为传统 tid 供 bilibili_api 使用
    upload_tid = type2_to_tid(type_id)

    cred = LocalCredential(sessdata=sessdata, bili_jct=bili_jct, buvid3=buvid3)
    seg["status"] = "uploading"
    seg["upload_started_at"] = datetime.now().isoformat()
    save_segments(segs)

    _log_upload(f"[手动上传] 开始上传 segment={segment_id} file={file_path} title={title} type_id={type_id} upload_tid={upload_tid} topic_id={topic_id} mission_id={mission_id}")
    logger.info(f"[上传] segment={segment_id} file={file_path} type_id={type_id} upload_tid={upload_tid} topic_id={topic_id} mission_id={mission_id}")

    try:
        _log_upload(f"[手动上传] segment={segment_id} 调用 B站 preupload / 分片上传 / 封面上传 / submit API")
        result = upload_video_sync(
            cred=cred,
            file_path=file_path,
            title=title,
            desc=title,
            tid=upload_tid,
            tags=tags,
            topic_id=topic_id,
            mission_id=mission_id,
            type_id=type_id,
            cover_path=seg.get("cover_path"),
            page_title=title,
        )
        seg["status"] = "uploaded"
        seg["scheduled_at"] = None
        seg.pop("upload_started_at", None)
        seg["upload_result"] = {
            "bvid": result.get("bvid", ""),
            "aid": result.get("aid", ""),
            "title": title,
            "uploaded_at": __import__("datetime").datetime.now().isoformat(),
        }
        save_segments(segs)
        bvid = seg["upload_result"]["bvid"]
        _log_upload(f"[手动上传] 成功 segment={segment_id} bvid={bvid} result={result}")
        logger.info(f"[上传] 成功 segment={segment_id} bvid={bvid}")
        return jsonify({"ok": True, "bvid": bvid, "aid": seg["upload_result"]["aid"]})
    except Exception as e:
        failed_segment = dict(seg)
        seg["status"] = "ready"
        seg["scheduled_at"] = None  # 清空定时，避免调度器无限重试
        seg.pop("upload_started_at", None)
        save_segments(segs)
        stack = traceback.format_exc()
        _log_upload(
            f"[手动上传] 失败 segment={segment_id}: {e}\n{stack}",
            level="error",
        )
        logger.opt(exception=e).error(f"[上传] 失败 segment={segment_id}: {e}")
        _notify_upload_failure(segment_id, str(e), "手动上传", failed_segment)
        return jsonify({"ok": False, "error": str(e)})


# ── API: Import Edited ────────────────────────────────────────────

_EDITED_DIR = None


def _get_edited_dir() -> str:
    """Get the edited videos directory from config."""
    global _EDITED_DIR
    if _EDITED_DIR is None:
        cfg = load_config()
        _EDITED_DIR = cfg.output_dir
    return _EDITED_DIR


@app.route("/api/import-edited", methods=["POST"])
def api_import_edited():
    """Scan /Volumes/mycloud/已剪辑/ for manually placed video files
    and import them as segments."""
    edited_dir = _get_edited_dir()
    if not os.path.isdir(edited_dir):
        return jsonify({"ok": False, "error": f"已剪辑目录不存在: {edited_dir}"}), 400

    existing_segs = load_segments()
    existing_paths = {s["file_path"] for s in existing_segs}

    groups = []
    total_found = 0
    total_imported = 0
    counter = 0
    now_utc = datetime.utcnow().isoformat() + "+00:00"

    # Find ffprobe for optional duration extraction
    ffprobe_path = shutil.which("ffprobe")

    for entry in sorted(os.scandir(edited_dir), key=lambda e: e.name):
        if not entry.is_dir():
            continue
        dir_name = entry.name
        group_files = []

        for file_entry in sorted(os.scandir(entry.path), key=lambda e: e.name):
            if not file_entry.is_file():
                continue
            if not file_entry.name.lower().endswith(".mp4"):
                continue

            file_path = file_entry.path
            file_size = file_entry.stat().st_size
            total_found += 1

            if file_path in existing_paths:
                group_files.append({
                    "file_name": file_entry.name,
                    "file_size": file_size,
                    "game_type": dir_name,
                    "imported": False,
                })
                continue

            # Optional: extract duration via ffprobe
            duration = 0
            if ffprobe_path:
                try:
                    result = subprocess.run(
                        [ffprobe_path, "-v", "error", "-show_entries", "format=duration",
                         "-of", "default=noprint_wrappers=1:nokey=1", file_path],
                        capture_output=True, text=True, timeout=30,
                    )
                    if result.returncode == 0 and result.stdout.strip():
                        duration = float(result.stdout.strip())
                except Exception:
                    pass

            seg_id = f"seg_ed_{int(time.time())}_{counter}"
            counter += 1

            new_seg = {
                "id": seg_id,
                "raw_video_id": "",
                "raw_video_name": f"{dir_name}.mp4",
                "file_name": file_entry.name,
                "file_path": file_path,
                "duration": duration,
                "file_size": file_size,
                "game_type": dir_name,
                "number": 0,
                "title": "",
                "full_name": "",
                "tags": [],
                "status": "draft",
                "created_at": now_utc,
                "upload_result": None,
            }

            existing_segs.append(new_seg)
            existing_paths.add(file_path)
            total_imported += 1

            group_files.append({
                "file_name": file_entry.name,
                "file_size": file_size,
                "game_type": dir_name,
                "imported": True,
            })

        if group_files:
            groups.append({
                "directory": dir_name,
                "files": group_files,
            })

    if counter > 0:
        save_segments(existing_segs)

    return jsonify({
        "ok": True,
        "total_found": total_found,
        "total_imported": total_imported,
        "groups": groups,
    })


# ── API: Zone / Topic ──────────────────────────────────────────────

@app.route("/api/zones")
def api_zones():
    """Return the Bilibili zone/tid tree."""
    return jsonify(get_zone_tree())


@app.route("/api/topics")
def api_topics():
    """Get B站 topics.  ?type_id=xxx (list all) or ?keywords=xxx&type_id=xxx (search)
    Uses golive saved cookies automatically.
    """
    keywords = request.args.get("keywords", "").strip()
    type_id = request.args.get("type_id", type=int)

    if not type_id and not keywords:
        return jsonify([])

    # Auto-load credentials from golive cookies.json
    golive_cookies = _load_golive_cookies()
    sessdata = golive_cookies.get("SESSDATA", "")
    bili_jct = golive_cookies.get("bili_jct", "")
    if not sessdata or not bili_jct:
        return jsonify({"ok": False, "error": "请先通过 golive 登录 B站"})

    try:
        cred = LocalCredential(sessdata=sessdata, bili_jct=bili_jct)
        if keywords:
            topics = search_topics_sync(keywords=keywords, credential=cred)
        else:
            # no keywords: use v2 list API to get ALL activities
            type_pid = type_id
            tid = type2_to_tid(type_id)
            topics = get_available_topics_v2_sync(type_id=tid, type_pid=type_pid, credential=cred)
        # 只保留官方活动
        topics = [t for t in topics if t.get("show_activity_icon")]
        return jsonify(topics)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})


# ── API: Game Types ─────────────────────────────────────────────────

_GAME_TAG_BLOCKLIST = {"游戏vlog", "老三带你玩", "游戏实况"}


def _normalize_game_analysis_payload(name: str, payload: dict) -> dict:
    """Normalize LLM game metadata and enforce the B站 tag generation rules."""
    raw_platform = str(payload.get("platform") or "").strip().lower()
    has_pc = any(term in raw_platform for term in ("端游", "pc", "客户端", "电脑"))
    has_mobile = any(term in raw_platform for term in ("手游", "mobile", "手机"))
    if has_pc and has_mobile:
        platform = "端游/手游"
    elif has_mobile:
        platform = "手游"
    elif has_pc:
        platform = "端游"
    else:
        platform = "待确认"

    description = re.sub(r"\s+", " ", str(payload.get("description") or "")).strip()
    if len(description) > 300:
        description = description[:297].rstrip() + "…"

    raw_tags = payload.get("tags") or []
    if isinstance(raw_tags, str):
        raw_tags = re.split(r"[,，]", raw_tags)
    tags = []
    seen = set()
    for raw_tag in raw_tags if isinstance(raw_tags, list) else []:
        tag = str(raw_tag or "").strip().lstrip("#＃").strip()
        normalized = re.sub(r"\s+", "", tag).lower()
        if not tag or not normalized or normalized in _GAME_TAG_BLOCKLIST or normalized in seen:
            continue
        seen.add(normalized)
        tags.append(tag)
        if len(tags) >= 6:
            break
    if not tags and name:
        tags = [name]
    return {"platform": platform, "description": description, "tags": tags}


def _analyze_game_metadata(name: str) -> dict:
    """Let the LLM search public sources, then generate grounded game metadata."""
    if _LLM_CALLER_SRC not in sys.path:
        sys.path.insert(0, _LLM_CALLER_SRC)
    from .game_metadata import analyze_game_metadata

    analysis = analyze_game_metadata(
        name,
        llm_caller_src=_LLM_CALLER_SRC,
        golive_dir=_GOLIVE_DIR,
        parse_json=_parse_llm_json,
    )
    normalized = _normalize_game_analysis_payload(name, analysis)
    normalized["sources"] = analysis.get("_sources", [])
    normalized["search_used"] = bool(analysis.get("_search_used"))
    normalized["search_mode"] = analysis.get("_search_mode") or "none"
    return normalized


@app.route("/api/game-types/analyze", methods=["POST"])
def api_game_types_analyze():
    data = request.get_json(force=True) or {}
    name = str(data.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "error": "请先填写游戏名称"}), 400
    try:
        analysis = _analyze_game_metadata(name)
        return jsonify({"ok": True, "name": name, **analysis})
    except Exception as exc:
        logger.exception("[游戏管理] LLM 分析失败 name={}", name)
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/game-types", methods=["GET", "POST", "DELETE"])
def api_game_types():
    if request.method == "GET":
        return jsonify(load_game_types())

    data = request.get_json(force=True) or {}

    if request.method == "POST":
        old_name = data.get("old_name", "")
        name = data.get("name", "").strip()
        tags = data.get("tags", [])
        last_number = int(data.get("last_number", 0))

        if not name:
            return jsonify({"ok": False, "error": "名称不能为空"})

        types = load_game_types()
        existing = {}
        if old_name and old_name != name:
            existing = types.pop(old_name, {}) or {}
        existing = {**existing, **(types.get(name) or {})}
        entry = {
            **existing,
            "default_tags": tags,
            "last_number": last_number,
        }
        if "platform" in data:
            entry["platform"] = str(data.get("platform") or "").strip()
        if "description" in data:
            entry["description"] = str(data.get("description") or "").strip()
        types[name] = entry
        save_game_types(types)
        return jsonify({"ok": True, "game": entry})

    if request.method == "DELETE":
        name = data.get("name", "")
        types = load_game_types()
        types.pop(name, None)
        save_game_types(types)
        return jsonify({"ok": True})


# ── API: Config ─────────────────────────────────────────────────────

@app.route("/api/config", methods=["GET", "POST"])
def api_config():
    if request.method == "GET":
        cfg = load_config()
        return jsonify({
            "watch_dir": cfg.watch_dir,
            "output_dir": cfg.output_dir,
            "local_work_dir": cfg.local_work_dir,
            "download_dir": cfg.download_dir,
            "archive_dir": cfg.archive_dir,
            "trim_defaults": {
                "segment_duration": cfg.trim_defaults.segment_duration,
                "freeze_duration": cfg.trim_defaults.freeze_duration,
                "black_duration": cfg.trim_defaults.black_duration,
                "white_duration": cfg.trim_defaults.white_duration,
                "low_motion_duration": cfg.trim_defaults.low_motion_duration,
                "low_motion_noise": cfg.trim_defaults.low_motion_noise,
                "ffmpeg_path": cfg.trim_defaults.ffmpeg_path,
            },
        })

    data = request.get_json(force=True) or {}
    td = data.get("trim_defaults", {})
    cfg = load_config()
    cfg.watch_dir = data.get("watch_dir", cfg.watch_dir)
    cfg.output_dir = data.get("output_dir", cfg.output_dir)
    cfg.local_work_dir = data.get("local_work_dir", cfg.local_work_dir)
    cfg.download_dir = data.get("download_dir", cfg.download_dir)
    cfg.archive_dir = data.get("archive_dir", cfg.archive_dir)
    cfg.trim_defaults.segment_duration = float(td.get("segment_duration", cfg.trim_defaults.segment_duration))
    cfg.trim_defaults.freeze_duration = float(td.get("freeze_duration", cfg.trim_defaults.freeze_duration))
    cfg.trim_defaults.black_duration = float(td.get("black_duration", cfg.trim_defaults.black_duration))
    cfg.trim_defaults.white_duration = float(td.get("white_duration", cfg.trim_defaults.white_duration))
    cfg.trim_defaults.low_motion_duration = float(td.get("low_motion_duration", cfg.trim_defaults.low_motion_duration))
    cfg.trim_defaults.low_motion_noise = float(td.get("low_motion_noise", cfg.trim_defaults.low_motion_noise))
    cfg.trim_defaults.ffmpeg_path = td.get("ffmpeg_path", cfg.trim_defaults.ffmpeg_path)
    save_config(cfg)
    return jsonify({"ok": True})


# ── API: Global Tags ────────────────────────────────────────────────

@app.route("/api/global-tags", methods=["GET", "POST"])
def api_global_tags():
    if request.method == "GET":
        return jsonify(load_global_tags())

    data = request.get_json(force=True) or {}
    tags = data.get("tags", [])
    save_global_tags(tags)
    return jsonify({"ok": True})


# ── API: Video Play ─────────────────────────────────────────────────

@app.route("/api/video/play")
def api_video_play():
    """Stream a video file with Range support for browser playback."""
    video_path = request.args.get("path", "")

    # Security: only serve files under the configured watch/output directories
    cfg = load_config()
    allowed_prefixes = [os.path.dirname(cfg.watch_dir), os.path.dirname(cfg.output_dir)]
    if not any(video_path.startswith(p) for p in allowed_prefixes):
        return jsonify({"error": "Forbidden"}), 403

    if not os.path.isfile(video_path):
        return jsonify({"error": "File not found"}), 404

    file_size = os.path.getsize(video_path)
    range_header = request.headers.get("Range", "")

    if range_header:
        # Parse Range header: "bytes=start-end"
        byte_range = range_header.strip().split("=")[1]
        start_str, end_str = byte_range.split("-", 1)
        start = int(start_str) if start_str else 0
        end = int(end_str) if end_str else file_size - 1
        length = end - start + 1

        def _stream_range():
            with open(video_path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        resp = Response(_stream_range(), status=206, mimetype="video/mp4")
        resp.headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
        resp.headers["Accept-Ranges"] = "bytes"
        resp.headers["Content-Length"] = str(length)
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    # Full file (no Range header)
    def _stream_full():
        with open(video_path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                yield chunk

    resp = Response(_stream_full(), status=200, mimetype="video/mp4")
    resp.headers["Content-Length"] = str(file_size)
    resp.headers["Accept-Ranges"] = "bytes"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


# ── API: Download ────────────────────────────────────────────────────


@app.route("/api/download/parse", methods=["POST"])
def api_download_parse():
    """Parse a Bilibili URL and return video info."""
    data = request.get_json(force=True) or {}
    url = data.get("url", "").strip()

    if not url:
        return jsonify({"error": "链接不能为空"})

    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            cred = _make_credential()
            info = loop.run_until_complete(parse_video_info(url, cred))
            cfg = load_config()
            info["download_dir"] = cfg.download_dir
            return jsonify(info)
        finally:
            loop.close()
    except DownloadError as e:
        return jsonify({"error": str(e)})
    except Exception as e:
        logger.error(f"解析失败: {e}")
        return jsonify({"error": f"解析失败: {str(e)}"})


@app.route("/api/download/start", methods=["POST"])
def api_download_start():
    """Start a download task."""
    data = request.get_json(force=True) or {}
    url = data.get("url", "").strip()
    pages = data.get("pages", None)
    quality = data.get("quality", None)
    remove_watermark = data.get("remove_watermark", True)
    watermark_position = data.get("watermark_position", "bottom-right")
    download_dir = data.get("download_dir", "").strip()

    if not url:
        return jsonify({"error": "链接不能为空"})

    cfg = load_config()
    output_dir = download_dir or cfg.download_dir
    os.makedirs(output_dir, exist_ok=True)

    try:
        cred = _make_credential()

        # Parse to get info
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            info = loop.run_until_complete(parse_video_info(url, cred))
        finally:
            loop.close()

        if pages is None:
            pages = [p["index"] for p in info["pages"]]

        # Create a task group
        import uuid
        task_group_id = str(uuid.uuid4())
        task_count = len(pages)

        _download_tasks[task_group_id] = {
            "id": task_group_id,
            "url": url,
            "title": info["title"],
            "status": "waiting",
            "progress": 0,
            "speed": 0,
            "eta": 0,
            "pages": pages,
            "quality": quality,
            "remove_watermark": remove_watermark,
            "watermark_position": watermark_position,
            "download_dir": output_dir,
            "created_at": datetime.now().isoformat(),
            "completed_at": None,
            "error": None,
            "file_path": None,
            "task_count": task_count,
            "completed_count": 0,
            "sub_tasks": [],
        }

        # Start download in background thread
        t = threading.Thread(
            target=_run_download_task,
            args=(task_group_id, url, cred, output_dir, pages, quality, remove_watermark, watermark_position),
            daemon=True,
        )
        t.start()

        return jsonify({
            "ok": True,
            "task_id": task_group_id,
            "task_count": task_count,
        })

    except Exception as e:
        logger.error(f"启动下载失败: {e}")
        return jsonify({"error": f"启动下载失败: {str(e)}"})


@app.route("/api/download/tasks")
def api_download_tasks():
    """Return all download tasks."""
    tasks_list = []
    for t in _download_tasks.values():
        tasks_list.append({
            "id": t["id"],
            "title": t["title"],
            "status": t["status"],
            "progress": t["progress"],
            "speed": t.get("speed", 0),
            "eta": t.get("eta", 0),
            "error": t.get("error"),
            "file_path": t.get("file_path"),
            "completed_at": t.get("completed_at"),
            "created_at": t.get("created_at"),
            "task_count": t.get("task_count", 0),
            "completed_count": t.get("completed_count", 0),
        })
    tasks_list.sort(key=lambda t: t.get("created_at", ""), reverse=True)
    return jsonify({"tasks": tasks_list})


@app.route("/api/download/task/<task_id>")
def api_download_task(task_id):
    """Return a single download task status."""
    t = _download_tasks.get(task_id)
    if not t:
        return jsonify({"error": "任务不存在"}), 404
    return jsonify({
        "task": {
            "id": t["id"],
            "title": t["title"],
            "status": t["status"],
            "progress": t["progress"],
            "speed": t.get("speed", 0),
            "eta": t.get("eta", 0),
            "error": t.get("error"),
            "file_path": t.get("file_path"),
            "completed_at": t.get("completed_at"),
            "created_at": t.get("created_at"),
            "task_count": t.get("task_count", 0),
            "completed_count": t.get("completed_count", 0),
        }
    })


@app.route("/api/download/task/<task_id>/cancel", methods=["POST"])
def api_download_cancel(task_id):
    """Cancel a download task."""
    t = _download_tasks.get(task_id)
    if not t:
        return jsonify({"error": "任务不存在"}), 404
    t["status"] = "cancelled"
    t["completed_at"] = datetime.now().isoformat()
    return jsonify({"ok": True})


@app.route("/api/download/task/<task_id>/retry", methods=["POST"])
def api_download_retry(task_id):
    """Retry a failed download task."""
    t = _download_tasks.get(task_id)
    if not t:
        return jsonify({"error": "任务不存在"}), 404
    if t["status"] != "failed":
        return jsonify({"error": "只能重试失败的任务"})

    t["status"] = "waiting"
    t["progress"] = 0
    t["speed"] = 0
    t["eta"] = 0
    t["error"] = None
    t["completed_at"] = None

    cred = _make_credential()
    thread = threading.Thread(
        target=_run_download_task,
        args=(
            task_id, t["url"], cred, t["download_dir"],
            t["pages"], t["quality"], t["remove_watermark"],
            t.get("watermark_position", "bottom-right"),
        ),
        daemon=True,
    )
    thread.start()

    return jsonify({"ok": True})


# ── API: Downloaded Videos ──────────────────────────────────────────


@app.route("/api/downloaded")
def api_downloaded():
    """Return list of downloaded videos."""
    videos = _load_downloaded_videos()
    videos.sort(key=lambda v: v.get("downloaded_at", ""), reverse=True)
    return jsonify(videos)


@app.route("/api/downloaded/delete", methods=["POST"])
def api_downloaded_delete():
    """Delete a downloaded video (remove metadata and optionally file)."""
    data = request.get_json(force=True) or {}
    file_path = data.get("file_path", "")
    delete_file = data.get("delete_file", False)

    if not file_path:
        return jsonify({"ok": False, "error": "file_path required"})

    videos = _load_downloaded_videos()
    videos = [v for v in videos if v["file_path"] != file_path]
    _save_downloaded_videos(videos)

    if delete_file and os.path.isfile(file_path):
        try:
            os.remove(file_path)
        except Exception as e:
            logger.error(f"删除文件失败: {e}")

    return jsonify({"ok": True})


@app.route("/api/downloaded/screenshot", methods=["GET"])
def api_downloaded_screenshot():
    file_path = request.args.get("path", "")
    if not file_path or not os.path.isfile(file_path):
        return jsonify({"error": "文件不存在"}), 404
    ffmpeg_path = find_ffmpeg()
    if not ffmpeg_path:
        return jsonify({"error": "未找到 ffmpeg"}), 500
    ffprobe_path = shutil.which("ffprobe") or ffmpeg_path
    try:
        probe = subprocess.run(
            [ffprobe_path, "-v", "quiet", "-print_format", "json", "-show_streams", file_path],
            capture_output=True, text=True, timeout=30,
        )
        info = json.loads(probe.stdout)
        width = height = 0
        for s in info.get("streams", []):
            if s.get("codec_type") == "video":
                width = s.get("width", 0)
                height = s.get("height", 0)
        dur_info = json.loads(subprocess.run(
            [ffprobe_path, "-v", "quiet", "-print_format", "json", "-show_format", file_path],
            capture_output=True, text=True, timeout=30,
        ).stdout)
        duration = float(dur_info.get("format", {}).get("duration", 0))
        ts = random.uniform(duration * 0.05, duration * 0.95) if duration > 0 else 5
        fd, shot_path = tempfile.mkstemp(suffix=".jpg")
        os.close(fd)
        subprocess.run(
            [ffmpeg_path, "-ss", str(ts), "-i", file_path, "-vframes", "1", "-q:v", "2", "-y", shot_path],
            check=True, capture_output=True, timeout=60,
        )
        with open(shot_path, "rb") as f:
            img_data = f.read()
        os.remove(shot_path)
        import base64
        b64 = base64.b64encode(img_data).decode()
        return jsonify({"ok": True, "image": f"data:image/jpeg;base64,{b64}", "video_width": width, "video_height": height})
    except Exception as e:
        logger.error(f"截图失败: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/downloaded/watermark", methods=["POST"])
def api_downloaded_watermark():
    """Remove watermark from an already-downloaded video.
    If start_time+duration are set, produces a trimmed clip added to watch_dir.
    """
    data = request.get_json(force=True) or {}
    file_path = data.get("file_path", "")
    watermark_position = data.get("watermark_position", "bottom-right")
    custom_x = data.get("x")
    custom_y = data.get("y")
    custom_w = data.get("w")
    custom_h = data.get("h")
    start_time = float(data.get("start_time", 0))
    duration = float(data.get("duration", 0))

    if not file_path or not os.path.isfile(file_path):
        return jsonify({"ok": False, "error": "文件不存在"})
    ffmpeg_path = find_ffmpeg()
    if not ffmpeg_path:
        return jsonify({"ok": False, "error": "未找到 ffmpeg"})

    is_trim = start_time > 0 or duration > 0
    fd, clean_file = tempfile.mkstemp(suffix=".mp4")
    os.close(fd)

    try:
        success = _remove_bilibili_watermark(
            file_path, clean_file, ffmpeg_path,
            watermark_position=watermark_position,
            delogo_x=custom_x, delogo_y=custom_y,
            delogo_w=custom_w, delogo_h=custom_h,
            start_time=start_time, duration=duration,
        )
        if success:
            if is_trim:
                watch_dir = load_config().watch_dir
                os.makedirs(watch_dir, exist_ok=True)
                out_name = f"{Path(file_path).stem}_clip_{int(start_time)}_{int(start_time + duration)}{Path(file_path).suffix}"
                out_path = str(Path(watch_dir) / out_name)
                shutil.move(clean_file, out_path)
                raws = load_raw_videos()
                st = os.stat(out_path)
                raws.append({
                    "id": f"rv_{int(time.time())}_{len(raws)}",
                    "file_name": Path(out_path).name,
                    "file_path": out_path,
                    "file_size": st.st_size,
                    "status": "pending",
                    "discovered_at": datetime.now().isoformat(),
                    "processed_at": None,
                    "game_type": "",
                    "game_number": 0,
                    "game_title": "",
                })
                save_raw_videos(raws)
                logger.info(f"去水印+截取完成，已添加到待剪辑: {out_path}")
            else:
                os.remove(file_path)
                shutil.move(clean_file, file_path)
                logger.info(f"去水印完成（原地替换）: {file_path}")
            return jsonify({"ok": True})
        else:
            if os.path.isfile(clean_file):
                os.remove(clean_file)
            return jsonify({"ok": False, "error": "去水印失败，请查看服务端日志"})
    except Exception as e:
        if os.path.isfile(clean_file):
            os.remove(clean_file)
        logger.error(f"去水印接口异常: {e}")
        return jsonify({"ok": False, "error": str(e)})


@app.route("/api/log/download")
def api_log_download():
    """Return recent download log content."""
    if not os.path.isfile(_DOWNLOAD_LOG_PATH):
        return jsonify({"lines": []})
    try:
        with open(_DOWNLOAD_LOG_PATH, encoding="utf-8") as f:
            all_lines = f.readlines()
        return jsonify({"lines": all_lines[-200:], "total": len(all_lines)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/raw-video/<video_id>/delete", methods=["POST"])
def api_raw_video_delete(video_id):
    """Delete a raw video and all its related segments from disk and metadata."""
    raws = load_raw_videos()
    raw = None
    for v in raws:
        if v["id"] == video_id:
            raw = v
            break
    if not raw:
        return jsonify({"ok": False, "error": "视频不存在"}), 404
    raw_path = raw.get("file_path", "")
    if raw_path and os.path.isfile(raw_path):
        try:
            os.remove(raw_path)
        except Exception as e:
            logger.warning(f"删除原视频文件失败: {e}")
    segs = load_segments()
    remaining_segs = []
    deleted_count = 0
    for s in segs:
        if s.get("raw_video_id") == video_id:
            seg_path = s.get("file_path", "")
            if seg_path and os.path.isfile(seg_path):
                try:
                    os.remove(seg_path)
                    deleted_count += 1
                except Exception as e:
                    logger.warning(f"删除分段文件失败: {e}")
        else:
            remaining_segs.append(s)
    save_segments(remaining_segs)
    raw_name = os.path.splitext(raw.get("file_name", ""))[0]
    if raw_name:
        output_dir = load_config().output_dir
        seg_dir = os.path.join(output_dir, raw_name, "segments")
        if os.path.isdir(seg_dir):
            try:
                if not os.listdir(seg_dir):
                    os.rmdir(seg_dir)
                    parent_dir = os.path.dirname(seg_dir)
                    if os.path.isdir(parent_dir) and not os.listdir(parent_dir):
                        os.rmdir(parent_dir)
            except Exception as e:
                logger.warning(f"清理空目录失败: {e}")
    raws = [v for v in raws if v["id"] != video_id]
    save_raw_videos(raws)
    logger.info(f"已删除待剪辑视频 {raw.get('file_name', video_id)} 及 {deleted_count} 个分段")
    return jsonify({"ok": True, "deleted_segments": deleted_count})


# ── API: Side Postings (投稿活动) ────────────────────────────────────

_SIDE_POSTINGS_STATUS_PATH = os.path.join(DATA_DIR, "side_postings_status.json")
_SIDE_POSTINGS_STATUS_LOCK = threading.RLock()
_SIDE_POSTINGS_AI_LOCK = threading.Lock()
_SIDE_POSTINGS_AI_INTERVAL = 30 * 60
_SIDE_POSTINGS_AI_FIRST_DELAY = 10
_WORKBENCH_STATE_PATH = os.path.join(DATA_DIR, "workbench_state.json")
_WORKBENCH_STATE_LOCK = threading.RLock()


def _load_workbench_state() -> dict:
    if not os.path.isfile(_WORKBENCH_STATE_PATH):
        return {
            "version": 1,
            "activity_ids": [],
            "activity_list_ids": [],
            "analysis_confirmed_ids": [],
            "last_activity_sync_at": "",
            "biliac_status": "idle",
            "biliac_phase": "",
            "biliac_summary": "",
            "biliac_error": "",
            "biliac_started_at": "",
            "biliac_finished_at": "",
            "biliac_run_token": "",
            "biliac_pid": 0,
            "biliac_heartbeat_at": "",
            "sync_delta": {"postings_added": 0, "postings_updated": 0, "live_added": 0, "expired": 0},
            "sync_applied_at": "",
            "activity_sync_history": [],
        }
    try:
        with open(_WORKBENCH_STATE_PATH, encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise ValueError("invalid workbench state")
    except (OSError, ValueError, json.JSONDecodeError):
        state = {}
    state.setdefault("version", 1)
    state.setdefault("activity_ids", [])
    state.setdefault("activity_list_ids", [])
    state.setdefault("analysis_confirmed_ids", [])
    state.setdefault("last_activity_sync_at", "")
    state.setdefault("biliac_status", "idle")
    state.setdefault("biliac_phase", "")
    state.setdefault("biliac_summary", "")
    state.setdefault("biliac_error", "")
    state.setdefault("biliac_started_at", "")
    state.setdefault("biliac_finished_at", "")
    state.setdefault("biliac_run_token", "")
    state.setdefault("biliac_pid", 0)
    state.setdefault("biliac_heartbeat_at", "")
    state.setdefault("sync_delta", {"postings_added": 0, "postings_updated": 0, "live_added": 0, "expired": 0})
    state.setdefault("sync_applied_at", "")
    state.setdefault("activity_sync_history", [])
    return state


def _save_workbench_state(state: dict) -> None:
    os.makedirs(os.path.dirname(_WORKBENCH_STATE_PATH), exist_ok=True)
    tmp = _WORKBENCH_STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, _WORKBENCH_STATE_PATH)


def _record_workbench_activity_apply(
    delta: dict, *, applied_at: str = "", posting_names: list[str] | None = None,
) -> str:
    """Persist one successful automatic activity sync for daily workbench counts."""
    applied_at = applied_at or datetime.now().astimezone().isoformat(timespec="seconds")
    _refresh_postings_data()
    with _WORKBENCH_STATE_LOCK:
        state = _load_workbench_state()
        history = [
            dict(entry) for entry in state.get("activity_sync_history", [])
            if isinstance(entry, dict)
        ][-99:]
        if not history and state.get("sync_applied_at"):
            legacy_delta = state.get("sync_delta") or {}
            try:
                legacy_added = max(int(legacy_delta.get("postings_added") or 0), 0)
            except (TypeError, ValueError):
                legacy_added = 0
            history.append({
                "applied_at": state["sync_applied_at"],
                "postings_added": legacy_added,
                "expired": 0,
                "posting_names": _activity_sync_posting_names_for_date(
                    str(state["sync_applied_at"])[:10], legacy_added,
                ),
            })
        try:
            postings_added = max(int(delta.get("postings_added") or 0), 0)
        except (TypeError, ValueError):
            postings_added = 0
        try:
            expired = max(int(delta.get("expired") or 0), 0)
        except (TypeError, ValueError):
            expired = 0
        if posting_names is None:
            posting_names = _activity_sync_posting_names_for_date(
                applied_at[:10], postings_added,
            )
        normalized_names = []
        seen_names = set()
        for raw_name in posting_names:
            name = str(raw_name or "").strip()
            if not name or name in seen_names:
                continue
            seen_names.add(name)
            normalized_names.append(name)
            if len(normalized_names) >= postings_added:
                break
        history.append({
            "applied_at": applied_at,
            "postings_added": postings_added,
            "expired": expired,
            "posting_names": normalized_names,
        })
        state["activity_sync_history"] = history
        state["sync_applied_at"] = applied_at
        state["last_activity_sync_at"] = applied_at
        state["activity_list_ids"] = [
            str(activity.get("id") or activity.get("activity_id") or "")
            for activity in _load_biliac_activity_list()
            if activity.get("id") or activity.get("activity_id")
        ]
        if not state.get("activity_ids"):
            state["activity_ids"] = [str(activity.get("id")) for activity in POSTINGS_DATA if activity.get("id")]
        _save_workbench_state(state)
    return applied_at


def _today_workbench_activity_count(state: dict, *, now: datetime | None = None) -> int:
    """Return activities added by Biliac today, including multiple manual runs."""
    today = (now or datetime.now().astimezone()).date().isoformat()
    history = state.get("activity_sync_history", [])
    if isinstance(history, list) and history:
        total = 0
        for entry in history:
            if not isinstance(entry, dict) or str(entry.get("applied_at") or "")[:10] != today:
                continue
            try:
                total += max(int(entry.get("postings_added") or 0), 0)
            except (TypeError, ValueError):
                continue
        return total

    # Compatibility for state written before the daily history was introduced.
    if str(state.get("sync_applied_at") or "")[:10] == today:
        delta = state.get("sync_delta") or {}
        try:
            return max(int(delta.get("postings_added") or 0), 0)
        except (TypeError, ValueError):
            return 0
    return 0


def _today_workbench_activity_names(
    state: dict, count: int, *, now: datetime | None = None,
) -> list[str]:
    """Return names for today's newly synced activities, including legacy recovery."""
    if count <= 0:
        return []
    today = (now or datetime.now().astimezone()).date().isoformat()
    names = []
    seen = set()
    history = state.get("activity_sync_history", [])
    if isinstance(history, list):
        for entry in history:
            if not isinstance(entry, dict) or str(entry.get("applied_at") or "")[:10] != today:
                continue
            for raw_name in entry.get("posting_names", []) if isinstance(entry.get("posting_names"), list) else []:
                name = str(raw_name or "").strip()
                if name and name not in seen:
                    seen.add(name)
                    names.append(name)
    if len(names) < count:
        for name in _activity_sync_posting_names_for_date(today, count):
            if name and name not in seen and len(names) < count:
                seen.add(name)
                names.append(name)
    return names[:count]


def _record_workbench_activity_sync() -> None:
    """Record sync time and establish the first baseline without false alerts."""
    _refresh_postings_data()
    with _WORKBENCH_STATE_LOCK:
        state = _load_workbench_state()
        if not state.get("activity_ids"):
            state["activity_ids"] = [str(activity.get("id")) for activity in POSTINGS_DATA if activity.get("id")]
        state["last_activity_sync_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        _save_workbench_state(state)


def _load_side_postings_status() -> dict:
    if not os.path.isfile(_SIDE_POSTINGS_STATUS_PATH):
        return {}
    try:
        with open(_SIDE_POSTINGS_STATUS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_side_postings_status(status: dict):
    os.makedirs(os.path.dirname(_SIDE_POSTINGS_STATUS_PATH), exist_ok=True)
    with open(_SIDE_POSTINGS_STATUS_PATH, "w", encoding="utf-8") as f:
        json.dump(status, f, indent=2, ensure_ascii=False)


# ── Activity posting agent ────────────────────────────────────────────
# Kept separate from the old activity-AI fields.  This state is the durable
# daily-run audit trail and is safe to inspect or replay without an LLM.
_POSTING_AGENT_STATE_PATH = os.path.join(DATA_DIR, "posting_agent_state.json")
_POSTING_AGENT_LOCK = threading.RLock()


def _load_posting_agent_state() -> dict:
    if not os.path.isfile(_POSTING_AGENT_STATE_PATH):
        return {"version": 1, "config": {"daily_playback_capacity": DAILY_PLAYBACK_CAPACITY, "llm_review_enabled": False}, "snapshots": []}
    try:
        with open(_POSTING_AGENT_STATE_PATH, encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise ValueError("invalid state")
    except Exception:
        state = {}
    state.setdefault("version", 1)
    state.setdefault("config", {})
    state["config"].setdefault("daily_playback_capacity", DAILY_PLAYBACK_CAPACITY)
    # Every newly generated calendar receives an advisory review in the
    # background.  It never delays or changes the deterministic schedule.
    state["config"]["llm_review_enabled"] = True
    state.setdefault("snapshots", [])
    return state


def _save_posting_agent_state(state: dict):
    os.makedirs(os.path.dirname(_POSTING_AGENT_STATE_PATH), exist_ok=True)
    tmp = _POSTING_AGENT_STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, _POSTING_AGENT_STATE_PATH)


def _posting_agent_activities() -> list[dict]:
    """Return immutable activity basics; human plans live in saved status."""
    _refresh_postings_data()
    return [dict(activity) for activity in POSTINGS_DATA]


def _posting_activity_type_ids(saved_status: dict | None = None) -> dict[str, int]:
    """Return only explicitly maintained activity-zone bindings.

    An activity without a saved zone must not overwrite the segment's own
    default game zone. The management UI writes ``type_id`` only after the
    creator selects a zone for that activity.
    """
    saved_status = saved_status if saved_status is not None else _load_side_postings_status()
    result: dict[str, int] = {}
    for activity_id, saved in saved_status.items():
        if not isinstance(saved, dict):
            continue
        value = saved.get("type_id")
        if value in (None, ""):
            continue
        try:
            type_id = int(value)
        except (TypeError, ValueError):
            continue
        if type_id > 0:
            result[str(activity_id)] = type_id
    return result


def _posting_activity_mission_ids(
    saved_status: dict | None = None,
    segments: list[dict] | None = None,
    *, resolve_remote: bool = False,
) -> dict[tuple[str, int], int]:
    """Resolve the B站 mission belonging to an activity topic.

    New plans persist the mission returned together with the selected topic.
    For older plans, reuse a mission already stored on another segment with
    the same topic so scheduled uploads behave like manual uploads.
    """
    saved_status = saved_status if saved_status is not None else _load_side_postings_status()
    result: dict[tuple[str, int], int] = {}
    for activity_id, saved in saved_status.items():
        if not isinstance(saved, dict):
            continue
        for tier in saved.get("plan", []) if isinstance(saved.get("plan"), list) else []:
            if not isinstance(tier, dict):
                continue
            try:
                topic_id = int(tier.get("topic_id") or 0)
                mission_id = int(tier.get("mission_id") or 0)
            except (TypeError, ValueError):
                continue
            if topic_id and mission_id:
                result[(str(activity_id), topic_id)] = mission_id

    # Backward-compatible inference for plans saved before mission_id was
    # persisted in the activity tier.
    topic_missions: dict[int, int] = {}
    for segment in segments or []:
        try:
            topic_id = int(segment.get("topic_id") or 0)
            mission_id = int(segment.get("mission_id") or 0)
        except (TypeError, ValueError):
            continue
        if topic_id and mission_id:
            topic_missions.setdefault(topic_id, mission_id)
    for activity_id, saved in saved_status.items():
        if not isinstance(saved, dict):
            continue
        for tier in saved.get("plan", []) if isinstance(saved.get("plan"), list) else []:
            try:
                topic_id = int(tier.get("topic_id") or 0)
            except (TypeError, ValueError):
                continue
            if topic_id and (str(activity_id), topic_id) not in result and topic_id in topic_missions:
                result[(str(activity_id), topic_id)] = topic_missions[topic_id]

    if resolve_remote:
        # Plans saved before mission_id was added need a current B站 lookup.
        # Prefer the exact topic match over a mission inferred from an older
        # uploaded segment, because campaign missions can rotate over time.
        cookies = _load_golive_cookies()
        sessdata = cookies.get("SESSDATA", "")
        bili_jct = cookies.get("bili_jct", "")
        if sessdata and bili_jct:
            credential = LocalCredential(sessdata=sessdata, bili_jct=bili_jct)
            searched: dict[str, list[dict]] = {}
            for activity_id, saved in saved_status.items():
                if not isinstance(saved, dict):
                    continue
                for tier in saved.get("plan", []) if isinstance(saved.get("plan"), list) else []:
                    if not isinstance(tier, dict):
                        continue
                    try:
                        topic_id = int(tier.get("topic_id") or 0)
                    except (TypeError, ValueError):
                        continue
                    topic_name = str(tier.get("topic_name") or "").strip()
                    if not topic_id or not topic_name:
                        continue
                    if topic_name not in searched:
                        try:
                            searched[topic_name] = search_topics_sync(topic_name, credential=credential)
                        except Exception as exc:
                            logger.warning(f"[投稿Agent] 查询话题 mission_id 失败 topic={topic_name}: {exc}")
                            searched[topic_name] = []
                    match = next(
                        (item for item in searched[topic_name]
                         if _number(item.get("topic_id")) == topic_id and _number(item.get("mission_id"))),
                        None,
                    )
                    if match:
                        result[(str(activity_id), topic_id)] = _number(match.get("mission_id"))
    return result


def _posting_agent_view_counts() -> dict[str, int]:
    cache = _load_published_stats_cache()
    return {str(bvid): _number(entry.get("view")) for bvid, entry in cache.items() if isinstance(entry, dict)}


def _posting_agent_llm_review_payload(plan: dict) -> dict:
    """Build the minimum human-readable context needed to audit a calendar."""
    requirements = plan.get("requirements", [])
    slots = plan.get("posting_slots", [])
    requirement_ids_in_calendar = {
        str(requirement_id)
        for slot in slots if isinstance(slot, dict)
        for requirement_id in (slot.get("requirement_ids") or [])
    }
    playback_by_requirement: dict[str, int] = {}
    for item in plan.get("playback_calendar", []):
        if not isinstance(item, dict):
            continue
        requirement_id = str(item.get("requirement_id") or "")
        playback_by_requirement[requirement_id] = (
            playback_by_requirement.get(requirement_id, 0) + _number(item.get("views"))
        )

    activity_context: dict[str, dict] = {}
    compact_requirements = []
    requirement_columns = [
        "requirement_id", "activity_id", "topic_id", "period_start", "period_end",
        "kind", "posts_remaining", "per_post_views", "views_remaining", "policy",
    ]
    playback_feasibility = []
    for requirement in requirements:
        if not isinstance(requirement, dict):
            continue
        requirement_id = str(requirement.get("id") or "")
        posts_remaining = _number(requirement.get("posts_remaining"))
        views_remaining = _number(requirement.get("views_remaining"))
        # Completed historical tiers do not help audit the forward calendar.
        if not posts_remaining and not views_remaining and requirement_id not in requirement_ids_in_calendar:
            continue
        activity_id = str(requirement.get("activity_id") or "")
        activity = activity_context.setdefault(activity_id, {
            "name": requirement.get("activity_name"),
            "game": requirement.get("game_type"),
            "topics": {},
        })
        if requirement.get("topic_id"):
            activity["topics"][str(requirement["topic_id"])] = requirement.get("topic_name")
        compact_requirements.append([
            requirement.get("id"), requirement.get("activity_id"), requirement.get("topic_id"),
            requirement.get("start"), requirement.get("end"), requirement.get("kind"),
            posts_remaining, requirement.get("per_post_views", False), views_remaining,
            requirement.get("policy"),
        ])
        if views_remaining:
            allocated_before_deadline = min(
                views_remaining, playback_by_requirement.get(requirement_id, 0),
            )
            playback_feasibility.append([
                len(compact_requirements) - 1, requirement.get("end"), views_remaining,
                allocated_before_deadline, max(0, views_remaining - allocated_before_deadline),
                allocated_before_deadline >= views_remaining,
            ])

    requirement_index = {
        str(row[0]): index for index, row in enumerate(compact_requirements)
    }
    calendar_by_day: dict[str, list[list]] = {}
    calendar_segment_ids = set()
    for slot in slots:
        if not isinstance(slot, dict):
            continue
        video_title = slot.get("segment_title") or slot.get("segment_name") or ""
        if slot.get("segment_id"):
            calendar_segment_ids.add(str(slot["segment_id"]))
        activity_id = str(slot.get("activity_id") or "")
        activity = activity_context.setdefault(activity_id, {
            "name": slot.get("activity_name"),
            "game": slot.get("game_type"),
            "topics": {},
        })
        if slot.get("topic_id"):
            activity["topics"][str(slot["topic_id"])] = slot.get("topic_name")
        day = str(slot.get("date") or "")
        calendar_by_day.setdefault(day, []).append([
            str(slot.get("scheduled_at") or "").split("T", 1)[-1][:8],
            slot.get("activity_id"), slot.get("topic_id"),
            [requirement_index[str(req_id)] for req_id in (slot.get("requirement_ids") or [])
             if str(req_id) in requirement_index],
            video_title,
        ])

    # schedule_updates also contains immutable manual reservations and already
    # published posts. The movable ready assignments are already represented
    # above, so only add missing commitments and compact the rest to daily counts.
    protected_slots = []
    committed_by_day: dict[str, int] = {}
    requirements_by_topic = {
        str(item.get("topic_id")): item
        for item in requirements if isinstance(item, dict) and item.get("topic_id")
    }
    for item in plan.get("schedule_updates", []):
        if not isinstance(item, dict):
            continue
        day = str(item.get("date") or str(item.get("scheduled_at") or "")[:10])
        if item.get("existing"):
            committed_by_day[day] = committed_by_day.get(day, 0) + 1
        segment_id = str(item.get("segment_id") or "")
        if item.get("existing") and not item.get("published") and segment_id not in calendar_segment_ids:
            requirement = requirements_by_topic.get(str(item.get("topic_id")), {})
            protected_slots.append([
                day, str(item.get("scheduled_at") or "").split("T", 1)[-1][:8],
                requirement.get("activity_id"), item.get("topic_id"), segment_id,
            ])

    return {
        "today": plan.get("today"),
        "generated_at": plan.get("generated_at"),
        "rules": {
            "only_human_confirmed_activity_requirements": True,
            "one_video_one_topic": True,
            "periodic_tiers_must_be_completed_inside_their_own_period": True,
            "periods_are_independent_and_may_be_skipped": True,
            "manual_publish_times_are_immutable_and_take_priority": True,
            "game_bound_videos_should_match_the_activity_game_before_unrestricted_activities": True,
            "prefer_nearer_deadlines_first": True,
            "ordinary_posting_blocks_should_be_adjacent_periodic_posts_may_interleave": True,
            "daily_post_target": 8,
            "over_10_posts_is_high_workload_risk_not_a_hard_limit": True,
            "natural_views": 0,
            "daily_playback_capacity": DAILY_PLAYBACK_CAPACITY,
            "playback_check": "only whether each requirement can be completed by its deadline; no per-day playback schedule review",
            "same_day_post_times_should_be_distributed_across_the_day": True,
            "today_slots_must_not_be_in_the_past": True,
            "preparation_notice_hours": 72,
        },
        "activities": activity_context,
        "reference_indexes_are_zero_based": True,
        "requirements_columns": requirement_columns,
        "requirements": compact_requirements,
        "posting_calendar_columns": [
            "per-day map: date -> rows; each row is [time, activity_id, topic_id, requirement_indexes, video_title_or_empty_if_unbound]",
        ],
        "posting_calendar": {
            day: sorted(rows, key=lambda row: row[0])
            for day, rows in sorted(calendar_by_day.items())
        },
        "creator_fixed_slots_columns": ["date", "time", "activity_id", "topic_id", "video_id"],
        "creator_fixed_slots": protected_slots,
        "already_published_posts_by_day": committed_by_day,
        "playback_feasibility_columns": [
            "requirement_index", "deadline", "views_needed", "views_allocated_before_deadline",
            "views_short", "feasible",
        ],
        "playback_feasibility_by_deadline": playback_feasibility,
        "deterministic_review": plan.get("review") or {},
        "known_issues": [
            {key: issue.get(key) for key in ("activity_name", "code", "message") if key in issue}
            for issue in plan.get("issues", []) if isinstance(issue, dict)
        ],
    }


def _posting_agent_llm_review(plan: dict) -> dict:
    """Advisory review for one saved calendar; it never changes the schedule."""
    if _LLM_CALLER_SRC not in sys.path:
        sys.path.insert(0, _LLM_CALLER_SRC)
    import llm_caller
    from llm_caller import call_text_llm, load_config
    review_payload = _posting_agent_llm_review_payload(plan)
    prompt = """你是投稿排期审计员。仅检查下列确定性排期是否明显不合理，不得改写排期、不得补充活动规则。
    请重点检查：自然日截止、周期是否在周期内、一个稿件一个话题、截止前刷播是否可完成、同日投稿是否均匀分布、待制作是否至少提前72小时提示、是否违反人工排期保护、游戏稿件匹配和普通投稿相邻性。
    只返回 JSON：{\"verdict\":\"pass|warning|fail\",\"summary\":\"...\",\"issues\":[{\"severity\":\"warning|error\",\"rule_id\":\"...\",\"message\":\"...\",\"action\":\"recalculate\"}]}。
    请只基于下列精简后的人工确认规则、活动要求和投稿日历进行复核。不要重新排期；已提供的确定性复核结果和刷播截止前可行性摘要是计算结果，只需检查日历是否与其冲突。
    以下是排期：\n""" + json.dumps(review_payload, ensure_ascii=False, default=str)
    config = load_config()
    provider_chain = [
        f"{provider.get('name', 'unknown')}/{provider.get('type', 'unknown')}:{'on' if provider.get('enabled') else 'off'}"
        for provider in config.get("llm_providers", [])
    ]
    logger.info(
        "[投稿Agent] LLM审核请求 snapshot_id={} prompt_chars={} calendar_days={} slots={} requirements={} playback_checks={} llm_caller={} providers={}",
        plan.get("snapshot_id", ""), len(prompt), len(review_payload.get("posting_calendar", {})),
        sum(len(day) for day in review_payload.get("posting_calendar", {}).values()),
        len(review_payload.get("requirements", [])),
        len(review_payload.get("playback_feasibility_by_deadline", [])),
        getattr(llm_caller, "__file__", "unknown"), provider_chain,
    )
    # Keep this synchronous inside the dedicated review worker.  The provider
    # owns timeout/fallback; cancelling a to_thread wrapper leaves a live
    # request behind and makes retry accounting inaccurate.
    result = call_text_llm(
        [{"role": "user", "content": prompt}], config, temperature=0.0, max_tokens=800,
    )
    if not result.get("success"):
        raise RuntimeError(str(result.get("fail_reasons") or "LLM review failed"))
    text = str(result.get("text") or "").strip()
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    review = json.loads(match.group(0) if match else text)
    if not isinstance(review, dict) or review.get("verdict") not in {"pass", "warning", "fail"}:
        raise ValueError("LLM review returned invalid JSON")
    return review


_POSTING_AGENT_LLM_REVIEW_MAX_ATTEMPTS = 5


def _update_posting_agent_llm_review(snapshot_id: str, review: dict) -> None:
    """Write one background review status without changing its calendar."""
    with _POSTING_AGENT_LOCK:
        state = _load_posting_agent_state()
        for snapshot in reversed(state.get("snapshots", [])):
            if snapshot.get("id") == snapshot_id:
                snapshot.setdefault("plan", {})["llm_review"] = review
                _save_posting_agent_state(state)
                return
    logger.warning("[投稿Agent] LLM审核结果找不到排期快照 snapshot_id={}", snapshot_id)


def _run_posting_agent_llm_review_job(snapshot_id: str, plan: dict) -> None:
    """Retry a saved calendar's advisory review without blocking new plans."""
    for attempt in range(1, _POSTING_AGENT_LLM_REVIEW_MAX_ATTEMPTS + 1):
        _update_posting_agent_llm_review(snapshot_id, {
            "status": "running", "attempt": attempt,
            "max_attempts": _POSTING_AGENT_LLM_REVIEW_MAX_ATTEMPTS,
            "message": "正在由大模型复核投稿日历…",
            "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        })
        started = time.monotonic()
        try:
            review = _posting_agent_llm_review(plan)
            review.update({
                "status": "done", "attempt": attempt,
                "max_attempts": _POSTING_AGENT_LLM_REVIEW_MAX_ATTEMPTS,
                "completed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            })
            _update_posting_agent_llm_review(snapshot_id, review)
            logger.info(
                "[投稿Agent] LLM审核完成 snapshot_id={} attempt={} elapsed={:.1f}s verdict={}",
                snapshot_id, attempt, time.monotonic() - started, review.get("verdict"),
            )
            return
        except Exception as exc:
            logger.warning(
                "[投稿Agent] LLM审核失败 snapshot_id={} attempt={}/{} elapsed={:.1f}s error={}",
                snapshot_id, attempt, _POSTING_AGENT_LLM_REVIEW_MAX_ATTEMPTS,
                time.monotonic() - started, exc,
            )
            if attempt == _POSTING_AGENT_LLM_REVIEW_MAX_ATTEMPTS:
                _update_posting_agent_llm_review(snapshot_id, {
                    "status": "failed", "attempt": attempt,
                    "max_attempts": _POSTING_AGENT_LLM_REVIEW_MAX_ATTEMPTS,
                    "error": f"大模型审核连续 {attempt} 次失败：{exc}",
                    "completed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                })
                return
            _update_posting_agent_llm_review(snapshot_id, {
                "status": "retrying", "attempt": attempt,
                "max_attempts": _POSTING_AGENT_LLM_REVIEW_MAX_ATTEMPTS,
                "message": f"第 {attempt} 次审核失败，稍后重试。",
                "error": str(exc),
            })
            time.sleep(15 * attempt)


async def _posting_agent_generate_schedule_async(context: dict) -> dict:
    """Ask the configured model for a schedule over the curated context."""
    if _LLM_CALLER_SRC not in sys.path:
        sys.path.insert(0, _LLM_CALLER_SRC)
    from llm_caller import call_text_llm, load_config
    # The model needs the calculated contract and available unpublished
    # segments, not a second copy of every raw tier.  Keeping the request
    # compact materially reduces provider timeouts while the full ``context``
    # remains available to the local hard-rule validator and audit endpoint.
    model_input = {
        "today": context["today"],
        "rules": context["rules"],
        "mandatory_requirements": [{
            key: requirement.get(key) for key in (
                "requirement_id", "activity_id", "topic_id", "start_date", "end_date",
                "kind", "posts_remaining", "views_remaining", "per_post_views",
            )
        } for requirement in context.get("mandatory_requirements", [])],
        "segments": [{
            key: segment.get(key) for key in (
                "segment_id", "number", "status", "topic_id", "scheduled_at",
            )
        } for segment in context.get("segments", [])],
        "published_topic_stats": [{
            key: stat.get(key) for key in ("topic_id", "uploaded_count", "current_views")
        } for stat in context.get("published_topic_stats", [])],
    }
    prompt = LLM_SCHEDULE_PROMPT + "\n输入数据：\n" + json.dumps(model_input, ensure_ascii=False, default=str)
    started = time.monotonic()
    logger.info(
        "[投稿Agent] LLM排期请求开始 requirements=%s segments=%s prompt_chars=%s",
        len(model_input["mandatory_requirements"]), len(model_input["segments"]), len(prompt),
    )
    # Provider 顺序、fallback、重试全部交给 llm_caller；这里不复制一套
    # provider 调度逻辑，和 golive 各 Agent 保持同一调用方式。
    result = await asyncio.to_thread(
        call_text_llm,
        [{"role": "user", "content": prompt}],
        load_config(),
        temperature=0.1,
    )
    if not result.get("success"):
        raise RuntimeError("所有 LLM provider 均失败：" + "; ".join(result.get("fail_reasons", [])))
    logger.info("[投稿Agent] LLM排期请求返回 elapsed=%.1fs provider=%s", time.monotonic() - started, result.get("provider_name") or "unknown")
    text = str(result.get("text") or "").strip()
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    parsed = json.loads(match.group(0) if match else text)
    return validate_llm_schedule(expand_llm_schedule(parsed, context), context)


def _run_posting_agent(*, apply: bool, refresh_views: bool, reason: str) -> dict:
    """Run the deterministic planner and optionally write movable schedules.

    This is intentionally the only write path.  A preview has no side effects;
    daily automatic runs are the only runs that refresh B站 view counts.
    """
    review_snapshot_id = ""
    with _POSTING_AGENT_LOCK:
        segments = load_segments()
        views = _posting_agent_view_counts()
        if refresh_views:
            bvids = [_segment_bvid(segment) for segment in segments if segment.get("status") == "uploaded" and _segment_bvid(segment)]
            fresh = _get_bilibili_view_counts(bvids)
            if fresh:
                cache = _load_published_stats_cache()
                for bvid, count in fresh.items():
                    cache[bvid] = {**(cache.get(bvid) or {}), "view": count, "refreshed_at": datetime.now().isoformat()}
                _save_published_stats_cache(cache)
                views.update(fresh)
        plan = plan_posting(_posting_agent_activities(), _load_side_postings_status(), segments, views)
        review = deterministic_review(plan)
        state = _load_posting_agent_state()
        plan["review"] = review
        plan["reason"] = reason
        plan["view_data_stale"] = not refresh_views
        if apply:
            # Only hard calendar failures are auto-skipped.  The reason is
            # persisted for the management UI and sent once to Feishu.
            auto_skip_reasons = {}
            for issue in plan.get("issues", []):
                if issue.get("code") in {"expired_activity", "playback_infeasible"} and issue.get("activity_id"):
                    auto_skip_reasons.setdefault(str(issue["activity_id"]), issue["message"])
            if auto_skip_reasons:
                with _SIDE_POSTINGS_STATUS_LOCK:
                    saved = _load_side_postings_status()
                    for activity_id, skip_reason in auto_skip_reasons.items():
                        entry = saved.get(activity_id, {})
                        if not isinstance(entry, dict):
                            entry = {"status": entry}
                        if entry.get("agent_policy") == "force_join":
                            continue
                        if entry.get("status") != "不参加" or entry.get("agent_auto_reason") != skip_reason:
                            entry["status"] = "不参加"
                            entry["agent_auto_reason"] = skip_reason
                            entry["agent_auto_skipped_at"] = datetime.now().isoformat()
                            _send_feishu(f"【VideoFlow 投稿活动不参加】\n活动ID：{activity_id}\n原因：{skip_reason}")
                        saved[activity_id] = entry
                    _save_side_postings_status(saved)
            # The full plan is recalculated only at midnight.  At that run,
            # notify once for every unbound production reservation entering its
            # next-72-hour window; no event-driven rescheduling is performed.
            notified = state.setdefault("preparation_notified", {})
            now = datetime.now()
            for slot in plan.get("posting_slots", []):
                if slot.get("segment_id") or not slot.get("scheduled_at"):
                    continue
                try:
                    scheduled_for = datetime.fromisoformat(slot["scheduled_at"])
                except (TypeError, ValueError):
                    continue
                hours = (scheduled_for - now).total_seconds() / 3600
                notice_key = f"{slot.get('activity_id')}:{slot.get('topic_id')}:{slot.get('scheduled_at')}"
                if 0 < hours <= 72 and notice_key not in notified:
                    _send_feishu(
                        f"【VideoFlow 投稿准备提醒】\n活动：{slot.get('activity_name')}\n"
                        f"计划投稿：{slot.get('scheduled_at')}\n话题：{slot.get('topic_name') or slot.get('topic_id')}\n"
                        "当前还没有可绑定的 ready 稿件，请准备视频。"
                    )
                    notified[notice_key] = datetime.now().isoformat()
        if apply and review["verdict"] != "fail":
            by_id = {str(segment.get("id")): segment for segment in segments}
            saved_status = _load_side_postings_status()
            activity_type_ids = _posting_activity_type_ids(saved_status)
            # Old plans without mission_id are resolved lazily immediately
            # before their actual upload, avoiding a slow bulk query here.
            activity_mission_ids = _posting_activity_mission_ids(saved_status, segments)
            changed = False
            for slot in plan["schedule_updates"]:
                segment = by_id.get(str(slot.get("segment_id") or ""))
                if not segment or segment.get("status") != "ready":
                    continue
                if is_manual_scheduled(segment):
                    # A creator-saved publish time is immutable to the Agent.
                    continue
                if slot.get("activity_id"):
                    segment["topic_id"] = slot["topic_id"]
                    segment["topic_name"] = slot["topic_name"]
                    segment["agent_activity_id"] = slot["activity_id"]
                    type_id = activity_type_ids.get(str(slot["activity_id"]))
                    if type_id:
                        segment["type_id"] = type_id
                    mission_id = activity_mission_ids.get((str(slot["activity_id"]), _number(slot.get("topic_id"))))
                    if mission_id:
                        segment["mission_id"] = mission_id
                    act_saved = saved_status.get(str(slot["activity_id"]))
                    if isinstance(act_saved, dict):
                        segment["title_prefix"] = str(act_saved.get("title_prefix") or "").strip()
                        segment["title_suffix"] = str(act_saved.get("title_suffix") or "").strip()
                segment["scheduled_at"] = slot["scheduled_at"]
                segment["schedule_source"] = "agent"
                segment["agent_scheduled_at"] = datetime.now().isoformat()
                changed = True
            if changed:
                save_segments(segments)
            plan["applied"] = changed
        else:
            plan["applied"] = False
        review_snapshot_id = uuid.uuid4().hex
        plan["snapshot_id"] = review_snapshot_id
        plan["llm_review"] = {
            "status": "queued", "attempt": 0,
            "max_attempts": _POSTING_AGENT_LLM_REVIEW_MAX_ATTEMPTS,
            "message": "排期已生成，等待后台大模型复核。",
        }
        snapshot = {
            "id": review_snapshot_id,
            "at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "reason": reason, "plan": plan,
        }
        state["snapshots"].append(snapshot)
        state["snapshots"] = state["snapshots"][-90:]
        state["preparation_notified"] = dict(list(state.get("preparation_notified", {}).items())[-1000:])
        _save_posting_agent_state(state)
    threading.Thread(
        target=_run_posting_agent_llm_review_job,
        args=(review_snapshot_id, plan),
        name=f"posting-agent-review-{review_snapshot_id[:8]}",
        daemon=True,
    ).start()
    return plan


def _apply_saved_posting_plan(snapshot_id: str) -> dict:
    """Apply exactly one manually generated plan, without recalculating it."""
    with _POSTING_AGENT_LOCK:
        state = _load_posting_agent_state()
        snapshot = next(
            (item for item in reversed(state.get("snapshots", [])) if item.get("id") == snapshot_id),
            None,
        )
        if not snapshot or not isinstance(snapshot.get("plan"), dict):
            raise ValueError("排期不存在或已过期，请重新生成")
        plan = snapshot["plan"]
        if (plan.get("review") or {}).get("verdict") == "fail":
            raise ValueError("硬规则审核未通过，不能应用此排期")
        segments = load_segments()
        by_id = {str(segment.get("id")): segment for segment in segments}
        saved_status = _load_side_postings_status()
        activity_type_ids = _posting_activity_type_ids(saved_status)
        activity_mission_ids = _posting_activity_mission_ids(saved_status, segments)
        changed = False
        for slot in plan.get("schedule_updates", []):
            segment = by_id.get(str(slot.get("segment_id") or ""))
            if not segment or segment.get("status") != "ready":
                continue
            if is_manual_scheduled(segment):
                # Applying a new draft must never replace an editor-saved
                # timestamp or its topic binding, even if a stale snapshot
                # happened to include it.
                continue
            if slot.get("activity_id"):
                segment["topic_id"] = slot.get("topic_id")
                segment["topic_name"] = slot.get("topic_name")
                segment["agent_activity_id"] = slot.get("activity_id")
                type_id = activity_type_ids.get(str(slot.get("activity_id")))
                if type_id:
                    segment["type_id"] = type_id
                mission_id = activity_mission_ids.get((str(slot.get("activity_id")), _number(slot.get("topic_id"))))
                if mission_id:
                    segment["mission_id"] = mission_id
                act_saved = saved_status.get(str(slot.get("activity_id")))
                if isinstance(act_saved, dict):
                    segment["title_prefix"] = str(act_saved.get("title_prefix") or "").strip()
                    segment["title_suffix"] = str(act_saved.get("title_suffix") or "").strip()
            segment["scheduled_at"] = slot.get("scheduled_at")
            segment["schedule_source"] = "agent"
            segment["agent_scheduled_at"] = datetime.now().isoformat()
            changed = True
        if changed:
            save_segments(segments)
        plan["applied"] = changed
        plan["applied_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        _save_posting_agent_state(state)
        return plan


def _clear_agent_scheduled_times(run_date: str | None = None) -> dict:
    """Clear only future timestamps written by a selected automatic plan run.

    Topic bindings are intentionally retained as draft plan context; this only
    prevents the upload scheduler from publishing a ready segment.
    """
    selected_date = run_date or datetime.now().date().isoformat()
    segments = load_segments()
    cleared: list[str] = []
    for segment in segments:
        if (
            segment.get("status") == "ready"
            and segment.get("scheduled_at")
            and (str(segment.get("schedule_source") or "").lower() == "agent"
                 or segment.get("agent_scheduled_at"))
            and str(segment.get("agent_scheduled_at") or "").startswith(selected_date)
        ):
            cleared.append(str(segment.get("id") or ""))
            segment["scheduled_at"] = None
            segment.pop("schedule_source", None)
            segment["agent_schedule_cancelled_at"] = datetime.now().isoformat()
    if cleared:
        save_segments(segments)
    logger.info(
        "[投稿Agent] 已取消自动定时 run_date={} count={} segment_ids={}",
        selected_date,
        len(cleared),
        cleared,
    )
    return {"run_date": selected_date, "cleared_count": len(cleared), "segment_ids": cleared}


@app.route("/api/posting-agent", methods=["GET", "POST"])
def api_posting_agent():
    if request.method == "GET":
        state = _load_posting_agent_state()
        return jsonify({"config": state["config"], "last_snapshot": state["snapshots"][-1] if state["snapshots"] else None})
    data = request.get_json(force=True) or {}
    with _POSTING_AGENT_LOCK:
        state = _load_posting_agent_state()
        for key in ("llm_review_enabled",):
            if key in data:
                state["config"][key] = bool(data[key])
        _save_posting_agent_state(state)
    return jsonify({"ok": True, "config": state["config"]})


@app.route("/api/posting-agent/clear-auto-schedules", methods=["POST"])
def api_posting_agent_clear_auto_schedules():
    """Cancel future schedule timestamps produced by one midnight agent run."""
    data = request.get_json(force=True) or {}
    run_date = str(data.get("run_date") or "").strip() or None
    if run_date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", run_date):
        return jsonify({"ok": False, "error": "run_date 必须是 YYYY-MM-DD"}), 400
    with _POSTING_AGENT_LOCK:
        result = _clear_agent_scheduled_times(run_date)
    return jsonify({"ok": True, **result})


@app.route("/api/posting-agent/preview", methods=["POST"])
def api_posting_agent_preview():
    # New calendars are generated only from this explicit manual action.
    return jsonify({"ok": True, "plan": _run_posting_agent(apply=False, refresh_views=False, reason="manual_preview")})


@app.route("/api/posting-agent/llm-preview", methods=["POST"])
def api_posting_agent_llm_preview():
    """Generate a model schedule from curated data; never changes local state."""
    try:
        segments = load_segments()
        context = build_llm_schedule_context(
            _posting_agent_activities(), _load_side_postings_status(), segments, _posting_agent_view_counts()
        )
        logger.info(
            "[投稿Agent] 收到 LLM 排期请求 activities=%s requirements=%s segments=%s",
            len(context["activities"]), len(context["mandatory_requirements"]), len(context["segments"]),
        )
        result = asyncio.run(_posting_agent_generate_schedule_async(context))
        state = _load_posting_agent_state()
        state["last_llm_preview"] = {
            "at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "context": context, "result": result,
        }
        _save_posting_agent_state(state)
        return jsonify({"ok": True, "context_summary": {"activities": len(context["activities"]), "mandatory_requirements": len(context["mandatory_requirements"]), "segments": len(context["segments"]), "excluded": len(context["excluded"])}, "result": result})
    except Exception as exc:
        logger.exception(f"[投稿Agent] LLM排期失败: {exc}")
        return jsonify({"ok": False, "error": f"大模型排期失败：{type(exc).__name__}: {exc}"}), 502


@app.route("/api/posting-agent/llm-context", methods=["GET"])
def api_posting_agent_llm_context():
    """Inspect the sanitized data package before it is sent to a model."""
    segments = load_segments()
    context = build_llm_schedule_context(
        _posting_agent_activities(), _load_side_postings_status(), segments, _posting_agent_view_counts()
    )
    return jsonify({"prompt": LLM_SCHEDULE_PROMPT, "context": context})


@app.route("/api/posting-agent/apply", methods=["POST"])
def api_posting_agent_apply():
    snapshot_id = str((request.get_json(force=True) or {}).get("snapshot_id") or "").strip()
    if not snapshot_id:
        return jsonify({"ok": False, "error": "请先重新生成排期"}), 400
    try:
        return jsonify({"ok": True, "plan": _apply_saved_posting_plan(snapshot_id)})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.route("/api/posting-agent/policy", methods=["POST"])
def api_posting_agent_policy():
    data = request.get_json(force=True) or {}
    activity_id = str(data.get("activity_id") or "")
    policy = str(data.get("policy") or "auto")
    if not activity_id or policy not in {"auto", "force_join", "force_skip", "paused"}:
        return jsonify({"ok": False, "error": "activity_id 或 policy 无效"}), 400
    with _SIDE_POSTINGS_STATUS_LOCK:
        saved = _load_side_postings_status()
        entry = saved.get(activity_id, {})
        if not isinstance(entry, dict):
            entry = {"status": entry}
        entry["agent_policy"] = policy
        saved[activity_id] = entry
        _save_side_postings_status(saved)
    return jsonify({"ok": True, "activity_id": activity_id, "policy": policy})


@app.route("/api/side-postings")
def api_side_postings():
    _refresh_postings_data()
    saved_status = _load_side_postings_status()
    _, earnings_totals, earnings_counts = _attributed_earnings(_earnings_cache_load())
    activities = []
    for a in POSTINGS_DATA:
        act = dict(a)
        act["earnings_total"] = earnings_totals.get(str(act["id"]), 0)
        act["earnings_count"] = earnings_counts.get(str(act["id"]), 0)
        act["game_type"] = ""
        # 投稿活动默认按游戏区投稿；用户显式保存的分区仍优先。
        act["type_id"] = 1008
        act["title_prefix"] = ""
        act["title_suffix"] = ""
        saved = saved_status.get(act["id"], {})
        if isinstance(saved, str):
            act["status"] = saved
        else:
            act["status"] = saved.get("status", act.get("status", "待参加"))
            act["plan"] = saved.get("plan", [])
            act["game_type"] = saved.get("game_type", "")
            act["type_id"] = saved.get("type_id", 1008)
            act["title_prefix"] = str(saved.get("title_prefix") or "")
            act["title_suffix"] = str(saved.get("title_suffix") or "")
            act["ai_suggestion"] = saved.get("ai_suggestion")
            act["ai_analysis_status"] = saved.get("ai_analysis_status", "")
            act["ai_analysis_error"] = saved.get("ai_analysis_error", "")
        activities.append(act)
    return jsonify({"activities": activities})


@app.route("/api/side-postings/status", methods=["POST"])
def api_side_postings_status():
    data = request.get_json(force=True) or {}
    activity_id = data.get("id", "")
    status = data.get("status", "待参加")
    with _SIDE_POSTINGS_STATUS_LOCK:
        saved = _load_side_postings_status()
        if isinstance(saved.get(activity_id), dict):
            saved[activity_id]["status"] = status
        else:
            saved[activity_id] = status
        _save_side_postings_status(saved)
    return jsonify({"ok": True})


@app.route("/api/side-postings/binding", methods=["POST"])
def api_side_postings_binding():
    """Update the activity-level game and Bilibili zone bindings."""
    _refresh_postings_data()
    data = request.get_json(force=True) or {}
    activity_id = str(data.get("id") or "").strip()
    if not any(str(a.get("id") or "") == activity_id for a in POSTINGS_DATA):
        return jsonify({"ok": False, "error": "投稿活动不存在"}), 404

    has_game = "game_type" in data
    has_zone = "type_id" in data
    if not has_game and not has_zone:
        return jsonify({"ok": False, "error": "缺少要更新的关联字段"}), 400

    game_type = str(data.get("game_type") or "").strip()
    if has_game and game_type and game_type != "__any__" and game_type not in load_game_types():
        return jsonify({"ok": False, "error": "关联游戏不存在，请刷新后重试"}), 400

    type_id = None
    if has_zone and str(data.get("type_id") or "").strip():
        try:
            type_id = int(data.get("type_id"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "分区无效，请刷新后重试"}), 400
        if type_id not in {int(z["type_id"]) for z in get_zone_tree()}:
            return jsonify({"ok": False, "error": "分区不存在，请刷新后重试"}), 400

    with _SIDE_POSTINGS_STATUS_LOCK:
        saved = _load_side_postings_status()
        entry = saved.get(activity_id, {})
        if isinstance(entry, str):
            entry = {"status": entry}
        if not isinstance(entry, dict):
            entry = {}
        if has_game:
            entry["game_type"] = game_type
            entry.pop("game_match_source", None)
        if has_zone:
            entry["type_id"] = type_id
        saved[activity_id] = entry
        _save_side_postings_status(saved)
    return jsonify({"ok": True, "game_type": entry.get("game_type", ""), "type_id": entry.get("type_id")})


@app.route("/api/side-postings/plan", methods=["POST"])
def api_side_postings_plan():
    data = request.get_json(force=True) or {}
    activity_id = data.get("activity_id", "")
    tiers = data.get("tiers", [])
    if not isinstance(tiers, list):
        return jsonify({"ok": False, "error": "规划档位格式无效"}), 400
    clean_tiers = []
    for raw_tier in tiers:
        if not isinstance(raw_tier, dict):
            return jsonify({"ok": False, "error": "规划档位格式无效"}), 400
        tier = dict(raw_tier)
        tier_type = str(tier.get("type") or "normal").strip().lower()
        tier["type"] = "periodic" if tier_type in {"daily", "periodic"} else "normal"
        tier["posts"] = _number(tier.get("posts"))
        tier["views"] = _number(tier.get("views"))
        tier["per_post_views"] = _number(tier.get("per_post_views"))
        tier["reward"] = _number(tier.get("reward"))
        if tier["type"] == "periodic":
            tier["period_count"] = _number(tier.get("period_count") or tier.get("days"))
            tier["days"] = tier["period_count"]
            tier["period_unit"] = str(tier.get("period_unit") or "day")
            tier["views_scope"] = "tier"
        else:
            tier["period_count"] = 0
            tier["days"] = 0
            tier["period_unit"] = "day"
            tier["views_scope"] = "post" if str(tier.get("views_scope") or "").strip().lower() == "post" else "tier"
        clean_tiers.append(tier)
    game_type = str(data.get("game_type") or "").strip()
    if game_type and game_type != "__any__" and game_type not in load_game_types():
        return jsonify({"ok": False, "error": "关联游戏不存在，请刷新后重试"}), 400
    raw_type_id = str(data.get("type_id") or "").strip()
    type_id = None
    if raw_type_id:
        try:
            type_id = int(raw_type_id)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "分区无效，请刷新后重试"}), 400
        if type_id not in {int(z["type_id"]) for z in get_zone_tree()}:
            return jsonify({"ok": False, "error": "分区不存在，请刷新后重试"}), 400
    title_prefix = str(data.get("title_prefix") or "").strip()
    title_suffix = str(data.get("title_suffix") or "").strip()
    with _SIDE_POSTINGS_STATUS_LOCK:
        saved = _load_side_postings_status()
        if activity_id not in saved:
            saved[activity_id] = {}
        if isinstance(saved[activity_id], str):
            saved[activity_id] = {"status": saved[activity_id]}
        saved[activity_id]["plan"] = clean_tiers
        saved[activity_id]["game_type"] = game_type
        saved[activity_id]["type_id"] = type_id
        saved[activity_id]["title_prefix"] = title_prefix
        saved[activity_id]["title_suffix"] = title_suffix
        # A manual save takes ownership away from the bulk description matcher.
        saved[activity_id].pop("game_match_source", None)
        saved[activity_id].pop("ai_analysis_error", None)
        _save_side_postings_status(saved)
    return jsonify({"ok": True})


@app.route("/api/side-postings/match-games", methods=["POST"])
def api_side_postings_match_games():
    """Fill only blank activity game bindings from Biliac's saved descriptions."""
    _refresh_postings_data()
    refresh_auto_matches = bool((request.get_json(silent=True) or {}).get("refresh_auto_matches"))
    game_names = set(load_game_types())
    summary = {"matched": 0, "unchanged": 0, "ambiguous": 0, "no_evidence": 0}
    with _SIDE_POSTINGS_STATUS_LOCK:
        saved = _load_side_postings_status()
        changed = False
        for activity in POSTINGS_DATA:
            activity_id = str(activity.get("id") or "")
            entry = saved.get(activity_id, {})
            if isinstance(entry, str):
                entry = {"status": entry}
            if not isinstance(entry, dict):
                entry = {}
            if str(entry.get("game_type") or "").strip() and not refresh_auto_matches:
                summary["unchanged"] += 1
                continue
            game_type, reason = _match_activity_game(activity, game_names)
            if not game_type:
                summary[reason] += 1
                if refresh_auto_matches:
                    entry.pop("game_type", None)
                    entry.pop("game_match_source", None)
                    saved[activity_id] = entry
                    changed = True
                continue
            entry["game_type"] = game_type
            entry["game_match_source"] = "description"
            saved[activity_id] = entry
            summary["matched"] += 1
            changed = True
        if changed:
            _save_side_postings_status(saved)
    return jsonify({"ok": True, "summary": summary})


_BILIAC_AGENT_DIR = os.path.join(_GOLIVE_DIR, "bilibili_activity_agent")
_BILIAC_RESULTS_DIR = os.path.join(_BILIAC_AGENT_DIR, "results")


def _load_biliac_activity(activity_id: str) -> dict:
    """读取 Biliac 已完成的分析结果，不触发新的活动分析。"""
    activity_id = str(activity_id or "").strip()
    if not activity_id:
        raise ValueError("缺少活动ID")
    result_dir = os.path.join(_BILIAC_RESULTS_DIR, activity_id)
    if not os.path.isdir(result_dir):
        # 过期活动可能被 Biliac 重命名，但仍可作为只读分析依据。
        expired = f"{result_dir}_过期"
        if os.path.isdir(expired):
            result_dir = expired
    paths = {
        "tougao_screening": os.path.join(result_dir, "tougao_screening.json"),
        "activity_result": os.path.join(result_dir, "activity_result.json"),
    }
    if not any(os.path.isfile(path) for path in paths.values()):
        raise FileNotFoundError(f"Biliac 未找到活动 {activity_id} 的分析结果")

    result = {"activity_id": activity_id, "source_dir": result_dir}
    for key, path in paths.items():
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                result[key] = json.load(f)
    parsed = result.get("activity_result", {}).get("parsed_info", {})
    result["ocr_text"] = parsed.get("OCR文本", "")
    result["analysis_meta"] = {
        "screened_at": result.get("tougao_screening", {}).get("screened_at", ""),
        "analyzed_at": parsed.get("analyzed_at", result.get("activity_result", {}).get("processed_at", "")),
    }
    return result


_GAME_MATCH_ALIASES = {
    "APEX": ("Apex英雄",),
    "战地6-": ("战地6",),
    "激战大牌英雄": ("激战：大牌英雄",),
    "碧蓝幻想relink": ("碧蓝幻想 Relink",),
}


def _normalize_game_match_text(value: object) -> str:
    """Normalize punctuation only; do not attempt fuzzy semantic matching."""
    return re.sub(r"[\s\W_]+", "", str(value or "").lower(), flags=re.UNICODE)


def _match_activity_game(activity: dict, game_names: set[str]) -> tuple[str, str]:
    """Return (game_type, reason), accepting only a unique longest name match."""
    evidence = str(activity.get("name") or "")
    try:
        biliac = _load_biliac_activity(str(activity.get("activity_id") or activity.get("id") or ""))
        parsed = (biliac.get("activity_result") or {}).get("parsed_info") or {}
        description = parsed.get("活动描述") or ""
        if not description and parsed.get("raw_analysis"):
            raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", str(parsed["raw_analysis"]).strip(), flags=re.IGNORECASE)
            description = (json.loads(raw) if raw else {}).get("活动描述") or ""
        evidence += "\n" + str(description)
    except (FileNotFoundError, ValueError, OSError, json.JSONDecodeError, TypeError):
        pass
    haystack = _normalize_game_match_text(evidence)
    matches: list[tuple[int, str]] = []
    for game_name in game_names:
        terms = (game_name,) + _GAME_MATCH_ALIASES.get(game_name, ())
        matched_length = max((len(_normalize_game_match_text(term)) for term in terms
                              if _normalize_game_match_text(term) in haystack), default=0)
        if matched_length:
            matches.append((matched_length, game_name))
    if not matches:
        return "", "no_evidence"
    longest = max(length for length, _ in matches)
    candidates = sorted(name for length, name in matches if length == longest)
    return (candidates[0], "matched") if len(candidates) == 1 else ("", "ambiguous")


def _canonical_suggested_game(value: object, game_names: set[str]) -> str:
    """Validate a model-suggested game without accepting a list-external value."""
    raw = str(value or "").strip()
    if not raw or raw == "__any__":
        return ""
    if raw in game_names:
        return raw
    normalized = _normalize_game_match_text(raw)
    matches = [
        name for name in game_names
        if _normalize_game_match_text(name) == normalized
        or any(_normalize_game_match_text(alias) == normalized
               for alias in _GAME_MATCH_ALIASES.get(name, ()))
    ]
    return matches[0] if len(matches) == 1 else ""


def _enrich_posting_plan_suggestion(activity: dict, suggestion: dict) -> dict:
    """Add one validated linked game to a posting-plan suggestion."""
    enriched = dict(suggestion or {})
    game_names = set(load_game_types())
    for key in ("suggested_game", "game_type"):
        game = _canonical_suggested_game(enriched.get(key), game_names)
        if game:
            enriched["suggested_game"] = game
            enriched["suggested_game_source"] = "ai"
            return enriched
    game, reason = _match_activity_game(activity, game_names)
    enriched["suggested_game"] = game
    enriched["suggested_game_source"] = "biliac_description" if game else reason
    return enriched


def _build_posting_plan_prompt(
    activity: dict, biliac: dict, game_names: list[str] | set[str] | None = None,
) -> str:
    available_games = sorted(game_names if game_names is not None else load_game_types())
    source = {
        "activity": {k: activity.get(k) for k in ("id", "activity_id", "name", "url", "value", "start_time", "deadline")},
        "tougao_screening": biliac.get("tougao_screening", {}),
        "activity_analysis": biliac.get("activity_result", {}).get("parsed_info", {}),
        "ocr_text": biliac.get("ocr_text", ""),
        "available_games": available_games,
    }
    return f"""你是 VideoFlow 的投稿规划辅助助手。Biliac 已经完成了活动分析和投稿筛选，你只负责把已有信息整理成可供人工编辑的规划建议，不要重新判断活动是否值得参加，也不要臆造规则。

Biliac完整资料：
{json.dumps(source, ensure_ascii=False, indent=2)[:50000]}

只返回严格合法的 JSON，不要 Markdown、不要代码块、不要 JSON 前后的解释文字。
JSON 语法要求：字符串内部出现双引号时必须写成 \\\"；例如规则中的“可参加的子活动”必须写成 \\\"可参加的子活动\\\"，不能直接使用未转义的双引号。reasoning、evidence、remark 等字符串也必须遵守此规则。

返回格式：
{{
  "reasoning": "简短说明整理依据",
  "suggested_game": "从 available_games 中选择最相关的关联游戏；无法判断时为空字符串",
  "confidence": 0.0,
  "uncertain_items": [],
  "conflicts": [],
  "topics": [{{
    "topic_keyword": "建议搜索的话题关键词，没有明确话题则为空",
    "topic_name": "识别出的官方话题名，没有则为空",
    "confidence": 0.0,
    "evidence": "来自Biliac结构化结果或OCR的原文依据",
    "tiers": [{{
      "name": "档位名称",
      "type": "normal 或 periodic",
      "posts": 0,
      "views": 0,
      "period_count": 0,
      "period_unit": "day",
      "reward": 0,
      "remark": "规则原文、无法映射的任务或不确定性"
    }}]
  }}]
}}

要求：
1. 优先使用 tougao_screening.json 的“可参加的子活动”和“奖励档位”。
2. 使用 activity_result 的结构化分析和 OCR 文本补充、校验，发现冲突就写入 conflicts。
3. 不确定的数字填 0，并写入 uncertain_items，不能猜测。
4. “每周/每日投稿”才转换为 periodic；收藏、评论、点赞、分享等非投稿任务放入 remark，不要伪装成 posts。
5. periodic 档位的 views 是整个档位在活动期的累计播放目标，不是每个周期都要重复的播放量；例如“5天×1稿/天，累计播放≥1000”应填写 period_count=5、posts=1、views=1000。
6. 话题只输出名称和搜索关键词，不要编造 topic_id。
7. suggested_game 必须从 available_games 中原样选择一个与活动最相关的游戏；优先依据活动名称、投稿要求、话题、分区和 OCR 中的明确游戏信息。只有活动确实不限定游戏时才返回空字符串，不能编造列表外的游戏。
8. remark 必须是短备注，只写结构化字段之外的额外执行要求，例如“单播”“指定分区”“必须带某 Tag”。posts/views 已经单独展示，严禁在 remark 重复写“X稿”“X播放”“累计播放量”等数量条件；也不要写奖励金额、奖池说明、档位解释或 OCR 原文。若没有额外要求，remark 返回空字符串。完整依据放在 evidence 字段。"""


def _parse_llm_json(raw_text: str) -> dict:
    raw_text = (raw_text or "").strip()
    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.IGNORECASE)
    decoder = json.JSONDecoder()
    for index, char in enumerate(raw_text):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(raw_text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise ValueError("LLM 未返回有效 JSON")


async def _analyze_posting_plan_async(activity: dict, biliac: dict) -> dict:
    if _LLM_CALLER_SRC not in sys.path:
        sys.path.insert(0, _LLM_CALLER_SRC)
    from llm_caller import call_text_llm, load_config

    config_path = _resolve_llm_config_path()
    config = load_config()
    result = await asyncio.to_thread(
        call_text_llm,
        [{"role": "user", "content": _build_posting_plan_prompt(activity, biliac)}],
        config,
        temperature=0.1,
    )
    if not result.get("success"):
        raise RuntimeError(f"LLM调用失败: {result.get('fail_reasons', [])}")
    text = result.get("text", "") or ""
    try:
        return _enrich_posting_plan_suggestion(activity, _parse_llm_json(text))
    except ValueError as parse_error:
        # 模型偶尔会返回带代码块或未正确转义引号的 JSON。复用刷播规划的
        # 容错策略，让模型只修复格式，不重新推断业务规则。
        logger.warning(f"投稿规划 LLM JSON 解析失败，将请求格式修复: {parse_error}; response={text[:2000]}")
        repair_prompt = (
            "请严格修复上一条回复的 JSON 格式，只返回一个合法 JSON 对象。"
            "不要 Markdown、不要代码块、不要解释文字。"
            "保持上一条回复的所有业务字段、数字和含义不变；"
            "所有字符串内部的双引号必须转义为 \\\"，换行必须写成 \\n。"
            "对象必须包含 reasoning、confidence、uncertain_items、conflicts、topics 字段。"
        )
        retry = await asyncio.to_thread(
            call_text_llm,
            [
                {"role": "user", "content": _build_posting_plan_prompt(activity, biliac)},
                {"role": "assistant", "content": text},
                {"role": "user", "content": repair_prompt},
            ],
            config,
            temperature=0.0,
        )
        if not retry.get("success"):
            raise RuntimeError(f"LLM JSON修复失败: {retry.get('fail_reasons', [])}") from parse_error
        try:
            return _enrich_posting_plan_suggestion(activity, _parse_llm_json(retry.get("text", "")))
        except ValueError as retry_error:
            logger.error(f"投稿规划 LLM JSON 修复后仍无法解析: {retry_error}; response={(retry.get('text', '') or '')[:2000]}")
            raise RuntimeError("LLM返回格式无法解析，请重试") from retry_error


def _side_posting_ai_candidates() -> list[dict]:
    """返回需要自动分析的活动；只读状态，不修改正式规划。"""
    _refresh_postings_data()
    today = datetime.now().strftime("%Y-%m-%d")
    with _SIDE_POSTINGS_STATUS_LOCK:
        saved_status = _load_side_postings_status()

    candidates = []
    for activity in POSTINGS_DATA:
        activity_id = str(activity.get("id", ""))
        saved = saved_status.get(activity_id, {})
        if isinstance(saved, str):
            status = saved
            plan = []
            ai_suggestion = None
            next_retry_at = ""
        else:
            status = saved.get("status", activity.get("status", "待参加"))
            plan = saved.get("plan", [])
            ai_suggestion = saved.get("ai_suggestion")
            next_retry_at = saved.get("ai_analysis_next_retry_at", "")

        deadline = str(activity.get("deadline", ""))[:10]
        if deadline and deadline < today:
            continue
        if status in {"不参加", "已完成"} or plan:
            continue
        # 投稿活动进入本地列表后，自动扫描已经由 Biliac 分析完成的活动。
        # 不要求工作台额外维护确认 ID，避免同步后的新活动被过滤掉。
        try:
            _load_biliac_activity(activity.get("activity_id", ""))
        except (FileNotFoundError, ValueError, OSError, json.JSONDecodeError, TypeError):
            continue
        # 已经有 AI 建议的活动等待人工处理，不在后台重复调用 LLM。
        if ai_suggestion is not None:
            continue
        if next_retry_at and next_retry_at > datetime.now().isoformat(timespec="seconds"):
            continue
        candidates.append(activity)
    return candidates


def _claim_side_posting_ai(activity: dict) -> bool:
    """标记一个活动进入分析中，避免人工操作或重复扫描并发处理。"""
    activity_id = str(activity.get("id", ""))
    today = datetime.now().strftime("%Y-%m-%d")
    with _SIDE_POSTINGS_STATUS_LOCK:
        saved = _load_side_postings_status()
        item = saved.get(activity_id, {})
        if isinstance(item, str):
            item = {"status": item}
        status = item.get("status", activity.get("status", "待参加"))
        deadline = str(activity.get("deadline", ""))[:10]
        if deadline and deadline < today:
            return False
        if status in {"不参加", "已完成"} or item.get("plan"):
            return False
        if item.get("ai_suggestion") is not None or item.get("ai_analysis_status") == "running":
            return False
        item["ai_analysis_status"] = "running"
        item["ai_analysis_started_at"] = datetime.now().isoformat(timespec="seconds")
        item.pop("ai_analysis_error", None)
        saved[activity_id] = item
        _save_side_postings_status(saved)
    return True


def _run_side_posting_ai_once(activity: dict) -> None:
    """串行分析一个活动，并仅保存 AI 建议。"""
    activity_id = str(activity.get("id", ""))
    try:
        biliac = _load_biliac_activity(activity.get("activity_id", ""))
        with _SIDE_POSTINGS_AI_LOCK:
            suggestion = asyncio.run(_analyze_posting_plan_async(activity, biliac))
        now = datetime.now().isoformat(timespec="seconds")
        with _SIDE_POSTINGS_STATUS_LOCK:
            saved = _load_side_postings_status()
            item = saved.get(activity_id, {})
            if isinstance(item, str):
                item = {"status": item}
            item["ai_suggestion"] = {**suggestion, "source": biliac["analysis_meta"]}
            item["ai_analysis_status"] = "success"
            item["ai_analyzed_at"] = now
            item.pop("ai_analysis_error", None)
            item.pop("ai_analysis_next_retry_at", None)
            saved[activity_id] = item
            _save_side_postings_status(saved)
        logger.info(f"[投稿规划AI] 分析完成 activity={activity_id} name={activity.get('name', '')}")
    except Exception as exc:
        now = datetime.now()
        retry_at = (now + timedelta(seconds=_SIDE_POSTINGS_AI_INTERVAL)).isoformat(timespec="seconds")
        with _SIDE_POSTINGS_STATUS_LOCK:
            saved = _load_side_postings_status()
            item = saved.get(activity_id, {})
            if isinstance(item, str):
                item = {"status": item}
            item["ai_analysis_status"] = "failed"
            item["ai_analysis_error"] = str(exc)
            item["ai_analysis_failed_at"] = now.isoformat(timespec="seconds")
            item["ai_analysis_next_retry_at"] = retry_at
            saved[activity_id] = item
            _save_side_postings_status(saved)
        logger.exception(f"[投稿规划AI] 分析失败 activity={activity_id} name={activity.get('name', '')}")


def _start_workbench_activity_analysis(activity_ids: list[str]) -> None:
    """Start the confirmed batch immediately; the periodic worker remains the retry path."""
    def worker():
        for activity_id in activity_ids:
            activity = _find_activity(activity_id)
            if activity and _claim_side_posting_ai(activity):
                _run_side_posting_ai_once(activity)
    if activity_ids:
        threading.Thread(target=worker, name="workbench-activity-analysis", daemon=True).start()


def _side_postings_ai_loop():
    """后台串行分析未规划投稿活动。"""
    logger.info("[投稿规划AI] 自动分析线程已启动（串行，每30分钟扫描）")
    # 服务重启会中断旧线程，清理遗留的 running 状态，允许下轮重新分析。
    with _SIDE_POSTINGS_STATUS_LOCK:
        saved = _load_side_postings_status()
        recovered = 0
        for item in saved.values():
            if isinstance(item, dict) and item.get("ai_analysis_status") == "running":
                item["ai_analysis_status"] = "failed"
                item["ai_analysis_error"] = "服务重启，中断了上一次自动分析"
                item["ai_analysis_next_retry_at"] = ""
                recovered += 1
        if recovered:
            _save_side_postings_status(saved)
            logger.warning(f"[投稿规划AI] 已恢复 {recovered} 个中断任务")
    time.sleep(_SIDE_POSTINGS_AI_FIRST_DELAY)
    while True:
        try:
            candidates = _side_posting_ai_candidates()
            if candidates:
                logger.info(f"[投稿规划AI] 本轮待分析 {len(candidates)} 个活动")
            for activity in candidates:
                if _claim_side_posting_ai(activity):
                    _run_side_posting_ai_once(activity)
        except Exception as exc:
            logger.exception(f"[投稿规划AI] 扫描异常: {exc}")
        time.sleep(_SIDE_POSTINGS_AI_INTERVAL)


@app.route("/api/side-postings/plan/analyze", methods=["POST"])
def api_side_postings_plan_analyze():
    data = request.get_json(force=True) or {}
    activity = _find_activity(str(data.get("activity_id", "")))
    if not activity:
        return jsonify({"ok": False, "error": "活动不存在"}), 404
    try:
        biliac = _load_biliac_activity(activity.get("activity_id", ""))
        with _SIDE_POSTINGS_AI_LOCK:
            suggestion = asyncio.run(_analyze_posting_plan_async(activity, biliac))
        with _SIDE_POSTINGS_STATUS_LOCK:
            saved = _load_side_postings_status()
            item = saved.get(str(activity["id"]), {})
            if isinstance(item, str):
                item = {"status": item}
            item["ai_suggestion"] = {**suggestion, "source": biliac["analysis_meta"]}
            item["ai_analysis_status"] = "success"
            item["ai_analyzed_at"] = datetime.now().isoformat(timespec="seconds")
            item.pop("ai_analysis_error", None)
            item.pop("ai_analysis_next_retry_at", None)
            saved[str(activity["id"])] = item
            _save_side_postings_status(saved)
        return jsonify({"ok": True, "suggestion": item["ai_suggestion"]})
    except Exception as exc:
        logger.exception("投稿规划分析失败")
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/side-postings/plan/suggested-game", methods=["POST"])
def api_side_postings_plan_suggested_game():
    """Resolve a linked game for an existing or newly generated plan suggestion."""
    data = request.get_json(force=True) or {}
    activity = _find_activity(str(data.get("activity_id", "")))
    if not activity:
        return jsonify({"ok": False, "error": "活动不存在"}), 404
    with _SIDE_POSTINGS_STATUS_LOCK:
        saved = _load_side_postings_status()
        item = saved.get(str(activity["id"]), {})
        if isinstance(item, str):
            item = {"status": item}
        if not isinstance(item, dict):
            item = {}
        suggestion = item.get("ai_suggestion")
        game_names = set(load_game_types())
        saved_game = _canonical_suggested_game(item.get("game_type"), game_names)
        if saved_game:
            game_type = saved_game
            source = "saved"
        else:
            enriched = _enrich_posting_plan_suggestion(
                activity, suggestion if isinstance(suggestion, dict) else {},
            )
            game_type = str(enriched.get("suggested_game") or "")
            source = str(enriched.get("suggested_game_source") or "")
            if isinstance(suggestion, dict) and game_type:
                item["ai_suggestion"] = enriched
                saved[str(activity["id"])] = item
                _save_side_postings_status(saved)
    return jsonify({"ok": True, "game_type": game_type, "source": source})


# ── API: Sync side data from knowledge base ──────────────────────────


def _run_side_postings_sync(*, dry_run: bool = False) -> dict:
    """Refresh local activity data from the installed Biliac sync export."""
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    script_path = os.path.join(repo_root, "scripts", "sync_live_data.py")
    python_path = sys.executable
    if not os.path.isfile(script_path):
        return {"ok": False, "error": f"同步脚本不存在: {script_path}"}
    if not os.path.isfile(python_path):
        return {"ok": False, "error": f"Python 解释器不存在: {python_path}"}
    try:
        command = [python_path, script_path, "--source", "json"]
        if dry_run:
            command.append("--dry-run")
        result = subprocess.run(
            command,
            capture_output=True, text=True, timeout=120, cwd=os.path.dirname(script_path),
        )
        if result.returncode != 0:
            return {"ok": False, "error": result.stderr.strip() or result.stdout.strip() or f"脚本退出码: {result.returncode}"}
        return {"ok": True, "summary": result.stdout.strip(), "output": result.stdout.strip()}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "脚本执行超时（120秒）"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


@app.route("/api/side-postings/sync", methods=["POST"])
def api_side_postings_sync():
    """
    Execute scripts/sync_live_data.py --source json to sync activity data from
    bilibili_activity_agent's side_data_sync.json.
    Returns summary of changes.
    """
    result = _run_side_postings_sync()
    return jsonify(result), 200 if result.get("ok") else 500


# ── API: Published Stats (播放量实时查询) ─────────────────────────────

_PUBLISHED_STATS_CACHE_PATH = os.path.join(DATA_DIR, "published_stats.json")


def _load_published_stats_cache() -> dict:
    if not os.path.isfile(_PUBLISHED_STATS_CACHE_PATH):
        return {}
    try:
        with open(_PUBLISHED_STATS_CACHE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_published_stats_cache(stats: dict):
    os.makedirs(os.path.dirname(_PUBLISHED_STATS_CACHE_PATH), exist_ok=True)
    tmp_path = _PUBLISHED_STATS_CACHE_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(stats, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, _PUBLISHED_STATS_CACHE_PATH)


@app.route("/api/published/stats")
def api_published_stats():
    """
    批量查询已发布视频的实时播放量。
    GET /api/published/stats?bvid=BV1xxx&bvid=BV2xxx&bvid=BV3xxx
    返回：{ "stats": { "BV1xxx": {"view": 1234, "danmaku": 56, "like": 78}, ... } }
    使用 B 站公开 API：https://api.bilibili.com/x/web-interface/view?bvid=...
    """
    import requests
    bvids = request.args.getlist("bvid")
    cache = _load_published_stats_cache()
    if request.args.get("refresh") != "1":
        if not bvids:
            return jsonify({"stats": cache})
        return jsonify({"stats": {bv: cache[bv] for bv in bvids if bv in cache}})
    if not bvids:
        return jsonify({"stats": cache})

    def fetch_one(bvid):
        try:
            resp = requests.get(
                f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}",
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=5
            )
            data = resp.json()
            if data.get("code") == 0 and data.get("data"):
                vdata = data["data"].get("stat", {})
                stats[bvid] = {
                    "view": vdata.get("view", 0),
                    "danmaku": vdata.get("danmaku", 0),
                    "like": vdata.get("like", 0),
                }
            else:
                stats[bvid] = None
        except Exception:
            stats[bvid] = None

    # 批量并发查询，避免活动选择弹窗因逐个串行请求长时间卡住。
    from concurrent.futures import ThreadPoolExecutor
    stats = {}
    with ThreadPoolExecutor(max_workers=min(12, len(bvids))) as executor:
        list(executor.map(fetch_one, bvids))

    cache.update(stats)
    _save_published_stats_cache(cache)

    return jsonify({"stats": stats})


@app.route("/api/published/stats/cache", methods=["POST"])
def api_published_stats_cache_save():
    """保存其他手动查询入口得到的播放量，不触发网络请求。"""
    data = request.get_json(silent=True) or {}
    incoming = data.get("stats", {})
    if not isinstance(incoming, dict):
        return jsonify({"ok": False, "error": "stats 参数无效"}), 400
    cache = _load_published_stats_cache()
    for bvid, view in incoming.items():
        if isinstance(bvid, str) and isinstance(view, (int, float)):
            cache[bvid] = {**(cache.get(bvid) or {}), "view": int(view)}
    _save_published_stats_cache(cache)
    return jsonify({"ok": True, "count": len(incoming)})


_view_count_logger = logging.getLogger("videoflow.view-count")
_view_count_logger.setLevel(logging.DEBUG)
if not _view_count_logger.handlers:
    _view_count_handler = logging.handlers.RotatingFileHandler(
        os.path.join(DATA_DIR, "logs", "view_count.log"),
        maxBytes=10 * 1024 * 1024,  # 10 MB
        backupCount=5,
        encoding="utf-8",
    )
    _view_count_handler.setFormatter(
        logging.Formatter("[%(asctime)s] %(levelname)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    )
    _view_count_logger.addHandler(_view_count_handler)
    _view_count_logger.propagate = False


def _log_view_count(level: str, msg: str):
    getattr(_view_count_logger, level, _view_count_logger.info)(msg)


def _truncate_text(text: str, limit: int = 500) -> str:
    """截断文本到 limit 字符，超长时标注已截断，避免日志被超长响应撑爆。"""
    text = str(text or "").strip()
    if len(text) <= limit:
        return text
    return f"{text[:limit]}...(已截断, 原文{len(text)}字符)"


def _get_bilibili_view_counts(bvids: list[str]) -> dict[str, int]:
    """查询B站视频播放次数，返回 {bvid: view_count}。失败返回空dict。

    三类日志：
      - 网络异常 (level=error)  : bvid + 异常类型/信息
      - 业务错误 (level=warning): bvid + 返回 code/message
      - 成功     (level=debug)  : bvid + view 值
    """
    import requests
    result = {}
    ok = 0
    fail = 0
    for bvid in bvids:
        try:
            resp = requests.get(
                f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}",
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=5
            )
            data = resp.json()
            if data.get("code") == 0 and data.get("data"):
                view = data["data"].get("stat", {}).get("view", 0)
                result[bvid] = view
                ok += 1
                _log_view_count("debug", f"[B站播放量] 成功 bvid={bvid} view={view}")
            else:
                code = data.get("code")
                message = data.get("message") or data.get("msg") or ""
                fail += 1
                _log_view_count(
                    "warning",
                    f"[B站播放量] 业务错误 bvid={bvid} code={code} message={message} "
                    f"resp={_truncate_text(resp.text)}",
                )
        except Exception as e:
            fail += 1
            # 网络异常最常见为 resp.json() 解析失败（非 JSON 响应），此时 resp 可能已定义。
            # 安全获取 resp 的状态码与原始文本，防止 resp 未定义引发二次异常。
            resp_status = resp_info = ""
            try:
                resp_status = f"status={resp.status_code}"
                resp_info = f"resp={_truncate_text(resp.text)}"
            except Exception:
                resp_status = resp_info = ""
            _log_view_count(
                "error",
                f"[B站播放量] 网络异常 bvid={bvid} type={type(e).__name__} error={e} "
                f"{resp_status} {resp_info}".rstrip(),
            )
    _log_view_count("info", f"[B站播放量] 查询完成 共{len(bvids)}条 成功{ok}条 失败{fail}条")
    return result


# ── Playback tasks ──────────────────────────────────────────────────

_PLAYBACK_TASKS_PATH = os.path.join(DATA_DIR, "playback_tasks.json")
_playback_processes: dict[str, subprocess.Popen] = {}
_queue_worker_processes: dict[str, subprocess.Popen] = {}

# ── Playback queue (unified task queue) ────────────────────────────────

_PLAYBACK_QUEUE_PATH = os.path.join(DATA_DIR, "playback_queue.json")
_PLAYBACK_LOG_DIR = os.path.join(DATA_DIR, "logs")
_PLAYBACK_QUEUE_MANAGER_LOG = os.path.join(_PLAYBACK_LOG_DIR, "playback_queue_manager.log")
_PLAYBACK_RATE_LIMIT_PATH = os.path.join(DATA_DIR, "playback_rate_limit.json")
_PLAYBACK_RATE_LIMIT_MAX = 200
_PLAYBACK_RATE_LIMIT_WINDOW = 24 * 60 * 60
_PLAYBACK_VIEW_MONITOR_INTERVAL = 1800  # 30 minutes（播放量 API 仍按低频轮询）
_PLAYBACK_WORKER_STALE_SECONDS = 180  # 超过 3 分钟没有 worker 心跳，视为卡死
_playback_view_monitor_started = False
_queue_auto_play_thread_started = False
_queue_start_lock = threading.Lock()
_queue_log_lock = threading.Lock()


def _queue_manager_log(message: str):
    """写入任务池专用日志；设备播放器输出写入各自日志。"""
    os.makedirs(_PLAYBACK_LOG_DIR, exist_ok=True)
    line = f"[{datetime.now().astimezone().isoformat(timespec='seconds')}] {message}\n"
    with _queue_log_lock:
        with open(_PLAYBACK_QUEUE_MANAGER_LOG, "a", encoding="utf-8") as log_file:
            log_file.write(line)
            log_file.flush()


def _queue_device_summary(queue: dict) -> str:
    """返回便于人工阅读的消费者状态摘要。"""
    online = []
    for device, worker in (queue.get("workers", {}) or {}).items():
        if isinstance(worker, dict) and worker.get("status") == "running":
            online.append(device)
    return f"{len(online)}台运行中" + (f"（{', '.join(online)}）" if online else "")


def _worker_heartbeat_path(device: str) -> str:
    safe_device = re.sub(r"[^A-Za-z0-9_.-]+", "_", device)
    return os.path.join(_PLAYBACK_LOG_DIR, f"playback_worker_{safe_device}.heartbeat")


def _stop_worker_pid(pid: int) -> None:
    """停止 worker；新 worker 使用独立进程组，连同卡住的 adb 子进程一起清理。"""
    try:
        os.killpg(int(pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, ValueError, OSError):
        try:
            os.kill(int(pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, ValueError, OSError):
            return
    deadline = time.time() + 5
    while time.time() < deadline and _pid_alive(pid):
        time.sleep(0.2)
    if _pid_alive(pid):
        try:
            os.killpg(int(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, ValueError, OSError):
            try:
                os.kill(int(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, ValueError, OSError):
                pass


def _recover_stale_workers(queue: dict) -> bool:
    """回收 PID 仍存活但长期没有心跳的卡死 worker。"""
    changed = False
    now = time.time()
    for device, worker in (queue.get("workers", {}) or {}).items():
        if not isinstance(worker, dict) or worker.get("status") != "running":
            continue
        pid = worker.get("pid")
        if not pid or not _pid_alive(pid):
            continue
        heartbeat_path = _worker_heartbeat_path(device)
        try:
            with open(heartbeat_path, encoding="utf-8") as heartbeat_file:
                heartbeat = json.load(heartbeat_file)
            heartbeat_at = float(heartbeat.get("at", 0))
            phase = heartbeat.get("phase", "unknown")
            heartbeat_bv = heartbeat.get("bv", "")
        except (OSError, ValueError, json.JSONDecodeError):
            heartbeat_at = 0
            phase = "missing"
            heartbeat_bv = ""
        age = now - heartbeat_at if heartbeat_at else now - os.path.getmtime(heartbeat_path) if os.path.isfile(heartbeat_path) else now
        if age <= _PLAYBACK_WORKER_STALE_SECONDS:
            continue

        _queue_manager_log(
            f"【消费者卡死回收】设备={device} | PID={pid} | 无心跳={int(age)}秒 | "
            f"阶段={phase} | BV={heartbeat_bv or '未知'}"
        )
        _stop_worker_pid(int(pid))
        worker["status"] = "stale"
        worker["return_code"] = None
        worker["stopped_at"] = datetime.now().isoformat()
        worker["stale_reason"] = f"heartbeat_age={int(age)}"
        changed = True
        for task in queue.get("tasks", []):
            if task.get("status") == "running":
                task["status"] = "stopped"
    return changed


def _load_playback_queue() -> dict:
    """加载刷播队列数据"""
    if not os.path.isfile(_PLAYBACK_QUEUE_PATH):
        return {
            "auto_enabled": True,
            "max_bv_per_run": 5,
            "active_task_limit": 5,
            "playback_events": [],
            "devices": [],
            "workers": {},
            "tasks": [],
            "archived_tasks": [],
            "running": False,
            "pid": None,
            "active_task_id": None,
            "active_task_ids": [],
            "active_task_initial_completed": 0,
            "active_task_initial_completed_by_id": {},
            "session_completed": 0,
            "consumer_batch_ids": [],
            "device": None,
            "last_started": None,
            "initial_views": {},
            "batch_initial_completed": {},
        }
    with open(_PLAYBACK_QUEUE_PATH, encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("auto_enabled", True)
    data.setdefault("max_bv_per_run", 5)
    data.setdefault("active_task_limit", 5)
    data.setdefault("playback_events", [])
    data.setdefault("devices", [])
    data.setdefault("workers", {})
    data.setdefault("tasks", [])
    data.setdefault("archived_tasks", [])
    data.setdefault("running", False)
    data.setdefault("pid", None)
    data.setdefault("active_task_id", None)
    data.setdefault("active_task_ids", [])
    data.setdefault("active_task_initial_completed", 0)
    data.setdefault("active_task_initial_completed_by_id", {})
    data.setdefault("session_completed", 0)
    data.setdefault("consumer_batch_ids", [])
    data.setdefault("device", None)
    data.setdefault("last_started", None)
    data.setdefault("initial_views", {})
    data.setdefault("batch_initial_completed", {})
    return data


def _normalize_playback_deadline(value) -> str:
    """Return an ISO date for queue scheduling, or an empty string."""
    match = re.match(r"^\s*(\d{4}-\d{2}-\d{2})", str(value or ""))
    if not match:
        return ""
    deadline = match.group(1)
    try:
        datetime.strptime(deadline, "%Y-%m-%d")
    except ValueError:
        return ""
    return deadline


def _apply_playback_task_deadlines(queue: dict, activity_deadlines: dict | None = None) -> bool:
    """Fill activity deadlines on old tasks and keep changed activity dates current."""
    tasks = queue.get("tasks")
    if not isinstance(tasks, list):
        return False
    if activity_deadlines is None:
        activity_deadlines = {}
        try:
            _refresh_postings_data()
            activity_deadlines = {
                str(activity.get("id")): _normalize_playback_deadline(activity.get("deadline"))
                for activity in POSTINGS_DATA
                if activity.get("id") is not None
            }
        except Exception as exc:
            logger.warning(f"[刷播队列] 读取活动到期日失败: {exc}")

    changed = False
    for task in tasks:
        if not isinstance(task, dict):
            continue
        activity_id = str(task.get("activity_id") or "")
        if activity_id and activity_id in activity_deadlines:
            activity_deadline = activity_deadlines[activity_id]
            if task.get("deadline") != activity_deadline:
                task["deadline"] = activity_deadline
                changed = True
        elif "deadline" in task:
            normalized = _normalize_playback_deadline(task.get("deadline"))
            if task.get("deadline") != normalized:
                task["deadline"] = normalized
                changed = True
    return changed


def _playback_task_is_complete(task: dict) -> bool:
    if task.get("status") == "done":
        return True
    try:
        return int(task.get("target", 0)) > 0 and int(task.get("completed", 0)) >= int(task.get("target", 0))
    except (TypeError, ValueError):
        return False


def _playback_task_is_expired(task: dict, today: str | None = None) -> bool:
    if _playback_task_is_complete(task):
        return False
    deadline = _normalize_playback_deadline(task.get("deadline"))
    if not deadline:
        return False
    today = today or datetime.now().astimezone().date().isoformat()
    return deadline < today


def _mark_expired_playback_tasks(queue: dict, today: str | None = None) -> bool:
    """Stop unfinished tasks after their inclusive activity deadline."""
    today = today or datetime.now().astimezone().date().isoformat()
    changed = False
    for task in queue.get("tasks", []):
        if not isinstance(task, dict) or _playback_task_is_complete(task):
            continue
        expired = _playback_task_is_expired(task, today)
        if expired and task.get("status") != "expired":
            task["status"] = "expired"
            task["expired_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
            task["last_error"] = f"活动已于 {task.get('deadline')} 到期，队列已停止刷播"
            changed = True
        elif not expired and task.get("status") == "expired":
            # 活动日期被延后时，允许未完成任务重新进入队列。
            task["status"] = "pending"
            task["expired_at"] = None
            task["last_error"] = None
            changed = True
    return changed


def _playback_task_sort_key(task: dict) -> tuple:
    """One-shot sorting key for the explicit deadline-priority action."""
    deadline = _normalize_playback_deadline(task.get("deadline"))
    expired = task.get("status") == "expired"
    complete = _playback_task_is_complete(task)
    group = 2 if expired else (1 if complete else 0)
    try:
        manual_priority = int(task.get("priority", 999999))
    except (TypeError, ValueError):
        manual_priority = 999999
    return group, deadline or "9999-12-31", manual_priority


def _playback_task_priority_key(task: dict) -> int:
    try:
        return int(task.get("priority", 999999))
    except (TypeError, ValueError):
        return 999999


def _normalize_playback_queue_priorities(queue: dict) -> None:
    """Preserve manual order while renumbering priorities from one."""
    tasks = queue.get("tasks")
    if not isinstance(tasks, list):
        queue["tasks"] = []
        return
    ordered = sorted(
        enumerate(tasks),
        key=lambda pair: (_playback_task_priority_key(pair[1]), pair[0]),
    )
    queue["tasks"] = [task for _, task in ordered]
    for index, task in enumerate(queue["tasks"], 1):
        task["priority"] = index


def _prepare_playback_queue_for_scheduling(queue: dict, today: str | None = None) -> bool:
    """Refresh deadlines and expire unfinished work without changing manual order."""
    changed = _apply_playback_task_deadlines(queue)
    changed = _mark_expired_playback_tasks(queue, today=today) or changed
    _normalize_playback_queue_priorities(queue)
    return changed


def _save_playback_queue(queue: dict):
    """以跨进程锁和唯一临时文件原子保存刷播队列数据。

    播放 Worker 和管理服务会同时更新同一个 JSON 文件；不能直接写目标文件，
    否则两个进程可能互相覆盖临时文件并产生 ``Extra data`` 损坏。
    """
    lock_path = _PLAYBACK_QUEUE_PATH + ".lock"
    with open(lock_path, "a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            _write_playback_queue_unlocked(queue)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _write_playback_queue_unlocked(queue: dict):
    """在调用方已持有队列锁时原子写入队列。"""
    _normalize_playback_queue_priorities(queue)
    os.makedirs(os.path.dirname(_PLAYBACK_QUEUE_PATH), exist_ok=True)
    temp_path = f"{_PLAYBACK_QUEUE_PATH}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(queue, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, _PLAYBACK_QUEUE_PATH)
    finally:
        try:
            os.unlink(temp_path)
        except FileNotFoundError:
            pass


def _clear_playback_rate_limit_state(bv: str) -> int:
    """清空指定 BV 的 24 小时预约和冷却，返回清除的预约数。"""
    lock_path = _PLAYBACK_RATE_LIMIT_PATH + ".lock"
    temp_path = f"{_PLAYBACK_RATE_LIMIT_PATH}.{os.getpid()}.{threading.get_ident()}.tmp"
    os.makedirs(os.path.dirname(_PLAYBACK_RATE_LIMIT_PATH), exist_ok=True)
    with open(lock_path, "a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            try:
                with open(_PLAYBACK_RATE_LIMIT_PATH, encoding="utf-8") as f:
                    state = json.load(f)
            except (OSError, json.JSONDecodeError):
                state = {"reservations": [], "cooldowns": {}}
            reservations = [
                item for item in state.get("reservations", [])
                if str(item.get("bv") or "") != bv
            ]
            cleared = len(state.get("reservations", [])) - len(reservations)
            cooldowns = {
                str(key): value
                for key, value in state.get("cooldowns", {}).items()
                if str(key) != bv
            }
            try:
                with open(temp_path, "w", encoding="utf-8") as f:
                    json.dump(
                        {"reservations": reservations, "cooldowns": cooldowns},
                        f,
                        ensure_ascii=False,
                    )
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(temp_path, _PLAYBACK_RATE_LIMIT_PATH)
            finally:
                try:
                    os.unlink(temp_path)
                except FileNotFoundError:
                    pass
            return cleared
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _restore_expired_rate_limited_tasks(queue: dict) -> bool:
    """仅在 BV 的固定 24 小时冷却结束后恢复限流任务。"""
    rate_limited_tasks = [
        task for task in queue.get("tasks", [])
        if task.get("status") == "rate_limited" and task.get("bv")
    ]
    if not rate_limited_tasks:
        return False
    try:
        with open(_PLAYBACK_RATE_LIMIT_PATH, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, json.JSONDecodeError):
        return False

    reservations = state.get("reservations", [])
    cooldowns = state.get("cooldowns", {})
    now = time.time()
    changed = False
    for task in rate_limited_tasks:
        bv = task.get("bv")
        current = [item for item in reservations if item.get("bv") == bv]
        cooldown_at = cooldowns.get(bv)
        if cooldown_at:
            expired = now - float(cooldown_at) >= _PLAYBACK_RATE_LIMIT_WINDOW
        elif len(current) >= _PLAYBACK_RATE_LIMIT_MAX:
            latest = max(float(item.get("at", 0)) for item in current)
            expired = now - latest >= _PLAYBACK_RATE_LIMIT_WINDOW
        else:
            # 旧版只保存滚动记录，无法从不足 200 条记录反推出第 200 次
            # 的时间；没有任务侧锁定时间时宁可继续保持限流，避免提前放行。
            try:
                limited_at = datetime.fromisoformat(task.get("rate_limited_at", "")).timestamp()
            except (TypeError, ValueError):
                limited_at = 0
            expired = bool(limited_at and now - limited_at >= _PLAYBACK_RATE_LIMIT_WINDOW)
        if expired:
            task["status"] = "pending"
            task["last_error"] = None
            task["rate_limited_at"] = None
            changed = True
    return changed


def _update_queue_progress_from_log(queue: dict) -> bool:
    """按刷播脚本的成功日志更新统一队列进度。"""
    log_path = _PLAYBACK_QUEUE_MANAGER_LOG
    tasks = queue.get("tasks", [])
    if not os.path.isfile(log_path) or not tasks:
        return False
    try:
        with open(log_path, encoding="utf-8", errors="ignore") as f:
            content = f.read()
        progress = {}
        task_progress = {}
        # 每次进程启动时脚本的 played 都会从 0 重新计数，因此按启动段累计。
        # 新队列段带 task_id，优先按任务计数；旧日志没有 task_id 时再按 BV 兼容解析。
        for segment in re.split(r"(?=^=== 启动 )", content, flags=re.MULTILINE):
            if not segment.strip():
                continue
            header = segment.splitlines()[0] if segment.splitlines() else ""
            task_match = re.search(r"task_id=([^\s]+)", header)
            task_id = task_match.group(1) if task_match else None
            tasks_match = re.search(r"tasks=([^\s]+)", header)
            task_by_bv = {}
            if tasks_match:
                for item in tasks_match.group(1).split(","):
                    if ":" in item:
                        item_task_id, item_bv = item.split(":", 1)
                        task_by_bv[item_bv] = item_task_id
            for line in segment.splitlines():
                # 只匹配成功行，不能匹配“准备播放”的启动行。
                m = re.search(r"完成\s*[—-]\s*(?:视频:\s*)?(BV\w+)\s+\((\d+)/(\d+)\)", line)
                if m:
                    bv = m.group(1)
                    progress[bv] = progress.get(bv, 0) + 1
                    event_task_id = task_by_bv.get(bv) or task_id
                    if event_task_id:
                        task_progress[event_task_id] = task_progress.get(event_task_id, 0) + 1
                    else:
                        progress[bv] = progress.get(bv, 0) + 1

        changed = False
        for task in tasks:
            bv = task.get("bv", "")
            task_id = task.get("id")
            if task_id in task_progress:
                progress_count = task_progress[task_id]
            elif bv in progress:
                progress_count = progress[bv]
            else:
                continue
            completed = min(
                task.get("target", 0),
                progress_count,
            )
            # 播放量刷新可能已经校正出比日志更高的进度，日志补齐时不能把它覆盖回去。
            completed = max(task.get("completed", 0), completed)
            if completed != task.get("completed", 0):
                task["completed"] = completed
                changed = True
            if completed >= task.get("target", 0) and task.get("status") != "done":
                task["status"] = "done"
                task["finished_at"] = datetime.now().isoformat()
                changed = True
            elif completed < task.get("target", 0) and task.get("status") == "done":
                # 兼容旧逻辑曾用播放量差值误标完成的任务。
                task["status"] = "stopped"
                task["finished_at"] = None
                changed = True
        return changed
    except Exception as e:
        logger.warning(f"[刷播队列] 读取成功进度日志失败: {e}")
        return False


def _generate_task_id() -> str:
    """生成唯一的任务ID"""
    import uuid
    return f"task_{uuid.uuid4().hex[:8]}"


# 投稿规划分析仍与 golive Web 共用 llm_caller 的配置解析。
_LLM_CALLER_SRC = os.path.abspath(os.path.join(_GOLIVE_DIR, "..", "runoobThings", "llm_caller", "src"))


def _resolve_llm_config_path() -> str:
    if _LLM_CALLER_SRC not in sys.path:
        sys.path.insert(0, _LLM_CALLER_SRC)
    from llm_caller import get_config_path
    return str(get_config_path())


def _find_activity(activity_id: str) -> dict | None:
    """根据ID查找活动"""
    _refresh_postings_data()
    for a in POSTINGS_DATA:
        if str(a.get("id")) == str(activity_id):
            return a
    return None


def _is_video_in_activity(video: dict, activity: dict) -> bool:
    """检查视频是否属于某个活动"""
    # 检查话题是否匹配
    topic_id = video.get("topic_id")
    if not topic_id:
        return False

    # 从动态状态中获取plan数据
    activity_id = str(activity.get("id"))
    side_postings = _load_side_postings_status()
    activity_status = side_postings.get(activity_id, {})
    plan = activity_status.get("plan", [])

    topic_ids = {t.get("topic_id") for t in plan if t.get("topic_id")}
    if topic_id not in topic_ids:
        return False
    # 检查投稿日期是否在活动区间内
    uploaded_at = video.get("upload_result", {}).get("uploaded_at", "")
    if not uploaded_at:
        return False
    pub_date = uploaded_at[:10]
    start = activity.get("start_time", "")[:10]
    end = activity.get("deadline", "")
    if start and pub_date < start:
        return False
    if end and pub_date > end:
        return False
    return True


# ── Playback queue view monitor ─────────────────────────────────────────

def _notify_task_completed(task: dict):
    """飞书通知任务完成"""
    activity_name = task.get("activity_name", "未知活动")
    bv = task.get("bv", "")
    target = task.get("target", 0)
    completed = task.get("completed", 0)
    _send_feishu(f"【刷播完成】活动: {activity_name}\n视频: {bv}\n目标: {target}次\n实际完成: {completed}次")


def _finalize_queue_process(queue: dict, return_code: int | None):
    """统一收尾队列进程，保证 watcher 和页面轮询使用同一套状态规则。"""
    active_task_ids = queue.get("active_task_ids") or ([queue.get("active_task_id")] if queue.get("active_task_id") else [])
    initial_by_id = queue.get("active_task_initial_completed_by_id", {})
    active_tasks = [
        task for task in queue.get("tasks", [])
        if task.get("id") in active_task_ids
    ]
    rate_limited_bvs = set()
    rate_limited_at = {}
    if active_task_ids:
        log_path = _PLAYBACK_QUEUE_MANAGER_LOG
        try:
            with open(log_path, encoding="utf-8", errors="ignore") as log_file:
                content = log_file.read()
            for segment in re.split(r"(?=^=== 启动 )", content, flags=re.MULTILINE):
                lines = segment.splitlines()
                header = lines[0] if lines else ""
                if not any(f"{task_id}:" in header for task_id in active_task_ids):
                    continue
                for task in active_tasks:
                    bv = task.get("bv")
                    for line in lines:
                        if bv and f"{bv} 已达到 24 小时刷播上限" in line:
                            rate_limited_bvs.add(bv)
                            timestamp_match = re.search(r"^\[([^\]]+)\]", line)
                            if timestamp_match:
                                rate_limited_at[bv] = timestamp_match.group(1)
        except OSError:
            pass
    for active_task in active_tasks:
        task_id = active_task.get("id")
        active_initial = int(initial_by_id.get(task_id, queue.get("active_task_initial_completed", 0)))
        delta = max(0, int(active_task.get("completed", 0)) - active_initial)
        queue["session_completed"] = int(queue.get("session_completed", 0)) + delta
        if active_task.get("completed", 0) >= active_task.get("target", 0):
            active_task["status"] = "done"
            active_task["finished_at"] = datetime.now().isoformat()
        elif active_task.get("bv") in rate_limited_bvs:
            active_task["status"] = "rate_limited"
            active_task["last_error"] = "该 BV 已达到 24 小时刷播上限"
            active_task["rate_limited_at"] = rate_limited_at.get(
                active_task.get("bv"),
                datetime.now().astimezone().isoformat(timespec="seconds"),
            )
        elif active_task.get("status") == "running":
            active_task["status"] = "stopped"
    queue["consumer_batch_ids"] = [
        task_id for task_id in queue.get("consumer_batch_ids", [])
        if task_id not in active_task_ids
    ]
    queue["running"] = False
    queue["pid"] = None
    queue["active_task_id"] = None
    queue["active_task_ids"] = []
    queue["active_task_initial_completed"] = 0
    queue["active_task_initial_completed_by_id"] = {}
    _save_playback_queue(queue)
    _playback_processes.pop("queue", None)


def _watch_queue_process(proc: subprocess.Popen):
    """等待队列进程结束，及时落盘最终状态，避免短任务被 API 误判为 stopped。"""
    return_code = proc.wait()
    try:
        queue = _load_playback_queue()
        if queue.get("pid") != proc.pid:
            return
        _finalize_queue_process(queue, return_code)
    except Exception as e:
        logger.warning(f"[刷播队列] 进程结束状态保存失败: {e}")


def _playback_view_monitor_loop():
    """30分钟定时获取播放量，更新completed"""
    logger.info("[刷播队列] 播放量监控线程已启动（每30分钟）")
    while True:
        time.sleep(_PLAYBACK_VIEW_MONITOR_INTERVAL)

        try:
            queue = _load_playback_queue()
            if not queue.get("running"):
                continue

            # 只获取running状态的任务
            running_tasks = [t for t in queue["tasks"] if t["status"] == "running"]
            if not running_tasks:
                continue

            bvids = [t["bv"] for t in running_tasks]
            if not bvids:
                continue

            # 获取当前播放量
            current_views = _get_bilibili_view_counts(bvids)
            initial_views = queue.get("initial_views", {})

            # 播放量只做观测，不参与任务完成数计算；完成数只认刷播脚本成功日志。
            for t in running_tasks:
                bv = t["bv"]
                initial = initial_views.get(bv, 0)
                current = current_views.get(bv, 0)
                delta = current - initial
                logger.info(f"[刷播队列] 播放量观测 bv={bv} initial={initial} current={current} delta={delta}")

            completed_before = {t["id"]: t.get("status") for t in running_tasks}
            completed_tasks = [
                t for t in running_tasks
                if completed_before.get(t["id"]) != "done" and t.get("status") == "done"
            ]

            # 检查是否全部完成
            still_running = [t for t in queue["tasks"] if t["status"] == "running"]
            if not still_running:
                queue["running"] = False
                # 停止刷播进程
                proc = _playback_processes.pop("queue", None)
                if proc and proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        proc.kill()

            _save_playback_queue(queue)

            # 发送完成通知
            for t in completed_tasks:
                _notify_task_completed(t)

            logger.info(f"[刷播队列] 播放量更新完成 running={len(still_running)} completed={len(completed_tasks)}")

        except Exception as e:
            logger.warning(f"[刷播队列] 播放量监控异常: {e}")


def _start_playback_view_monitor_thread():
    """启动播放量监控后台线程（幂等，只启动一次）"""
    global _playback_view_monitor_started
    if _playback_view_monitor_started:
        return
    _playback_view_monitor_started = True
    threading.Thread(target=_playback_view_monitor_loop, daemon=True).start()


# ── Auto play from queue ────────────────────────────────────────────────

def _start_queue_task(queue: dict, tasks: list[dict], device: str | None = None, source: str = "auto"):
    """在锁内领取并启动最多 5 个独立任务，按 round-robin 轮询执行。"""
    with _queue_start_lock:
        latest_queue = _load_playback_queue()
        task_ids = [task.get("id") for task in tasks]
        latest_tasks = [
            item for item in latest_queue.get("tasks", [])
            if item.get("id") in task_ids
        ]
        if not latest_tasks:
            return None, "队列任务不存在"
        return _start_queue_task_locked(latest_queue, latest_tasks, device=device, source=source)


def _start_queue_task_locked(queue: dict, tasks: list[dict], device: str | None = None, source: str = "auto"):
    """启动最多 5 个任务；任务独立保存，脚本只负责轮询播放。"""
    if queue.get("running"):
        return None, "队列已有任务正在运行"
    if _prepare_playback_queue_for_scheduling(queue):
        _save_playback_queue(queue)
    runnable = [
        task for task in tasks
        if task.get("status") in ("pending", "stopped")
        and int(task.get("target", 0)) > int(task.get("completed", 0))
        and not _playback_task_is_expired(task)
    ]
    if not runnable:
        return None, "没有可执行的队列任务"
    runnable.sort(key=_playback_task_priority_key)
    runnable = runnable[:max(1, int(queue.get("active_task_limit", 5)))]

    project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    playback_script = os.path.join(project_root, "scripts", "bilibili_play.py")
    if not os.path.isfile(playback_script):
        return None, f"刷播程序不存在: {playback_script}"

    device = device or queue.get("device") or _load_manual_playback().get("device") or _DEFAULT_ADB_DEVICE
    tagged_devices = _homebase_playback_devices()
    if tagged_devices is None:
        return None, "无法读取 5100 设备标签，请稍后重试"
    if device not in tagged_devices:
        return None, "该设备没有刷播标签，请在 5100 设备池设置"
    queue["device"] = device
    task_ids = [task.get("id") for task in runnable]
    remaining_by_id = {
        task.get("id"): int(task.get("target", 0)) - int(task.get("completed", 0))
        for task in runnable
    }
    rest_offset = int(queue.get("session_completed", 0)) % 100
    cmd = [
        sys.executable, "-u", playback_script,
        "--urls", ",".join(f"{task['bv']}:{remaining_by_id[task.get('id')]}" for task in runnable),
        "--mode", "round-robin",
        "--device", device,
        "--rest-offset", str(rest_offset),
        "--dynamic-queue", _PLAYBACK_QUEUE_PATH,
    ]

    log_dir = _PLAYBACK_LOG_DIR
    os.makedirs(log_dir, exist_ok=True)
    device_log_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", device)
    log_file = open(os.path.join(log_dir, f"playback_worker_{device_log_name}.log"), "a", encoding="utf-8")
    task_header = ",".join(f"{task.get('id')}:{task.get('bv')}" for task in runnable)
    log_file.write(
        f"\n=== 启动 {datetime.now().isoformat()} tasks={task_header} ===\n"
    )
    _queue_manager_log(f"legacy worker 启动 device={device} tasks={task_header}")
    try:
        proc = subprocess.Popen(
            cmd, stdout=log_file, stderr=subprocess.STDOUT, text=True, start_new_session=True
        )
        log_file.close()
    except Exception as e:
        log_file.close()
        return None, f"启动失败: {e}"

    _playback_processes["queue"] = proc
    queue["running"] = True
    queue["pid"] = proc.pid
    queue["active_task_ids"] = task_ids
    queue["active_task_id"] = task_ids[0]
    queue["active_task_initial_completed_by_id"] = {
        task.get("id"): int(task.get("completed", 0)) for task in runnable
    }
    queue["active_task_initial_completed"] = int(runnable[0].get("completed", 0))
    queue["last_started"] = datetime.now().isoformat()
    for task in runnable:
        task["status"] = "running"
        task["started_at"] = datetime.now().isoformat()
    _save_playback_queue(queue)
    threading.Thread(target=_watch_queue_process, args=(proc,), daemon=True).start()
    logger.info(
        f"[刷播队列] {source}启动消费者 pid={proc.pid} "
        f"task_count={len(runnable)} bvs={','.join(task.get('bv', '') for task in runnable)}"
    )
    return proc, None


def _recover_stale_queue_process(queue: dict) -> bool:
    """服务重启后把失效的活动任务恢复为可重试状态。"""
    if not queue.get("running"):
        return False
    # 多设备模式由 workers 保存各自 PID，queue.pid 保持空值是正常状态。
    if queue.get("workers") and any(
        worker.get("status") == "running" and _pid_alive(worker.get("pid"))
        for worker in queue.get("workers", {}).values()
    ):
        return False
    pid = queue.get("pid")
    if pid and _pid_alive(pid):
        return False
    # 当前服务仍持有 Popen 对象时，优先使用进程退出码收尾，避免页面轮询
    # 抢在 watcher 前把限流退出误记成普通 stopped。
    proc = _playback_processes.get("queue")
    if proc and proc.pid == pid and proc.poll() is not None:
        _finalize_queue_process(queue, proc.returncode)
        return True
    logger.warning(f"[刷播队列] 检测到失效刷播进程 pid={pid}，自动恢复队列")
    active_ids = set(queue.get("active_task_ids") or ([queue.get("active_task_id")] if queue.get("active_task_id") else []))
    for task in queue.get("tasks", []):
        if task.get("id") in active_ids or task.get("status") == "running":
            if task.get("status") == "running":
                task["status"] = "stopped"
    queue["running"] = False
    queue["pid"] = None
    queue["active_task_id"] = None
    queue["active_task_ids"] = []
    queue["active_task_initial_completed"] = 0
    queue["active_task_initial_completed_by_id"] = {}
    _save_playback_queue(queue)
    return True


def _homebase_playback_devices() -> set[str] | None:
    """读取 5100 设备池中带刷播标签的连接地址；不可用时返回 None。"""
    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.get("http://127.0.0.1:5100/api/device-tags", timeout=15)
            response.raise_for_status()
            records = response.json().get("devices")
        if not isinstance(records, list):
            raise ValueError("设备标签数据格式错误")
        devices = set()
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get("tags"), list) or not isinstance(record.get("aliases"), list):
                raise ValueError("设备标签记录格式错误")
            if "刷播" in record["tags"]:
                devices.update(alias for alias in record["aliases"] if isinstance(alias, str))
        return devices
    except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
        logger.warning(f"[刷播队列] 无法读取 5100 设备标签：{exc}")
        return None


def _queue_devices(queue: dict, tagged_devices: set[str] | None = None) -> list[str]:
    """返回当前在线的 TCP/IP 设备。

    USB serial 只用于把低版本手机切换到 TCP/IP 5555，不作为刷播消费者；
    否则 USB 和同一手机的 IP 会被误认为两台设备，导致重复消费。
    """
    excluded = {str(device).strip() for device in queue.get("excluded_devices", []) or []}
    if tagged_devices is None:
        tagged_devices = _homebase_playback_devices()
    if tagged_devices is None:
        return []
    return [
        item["id"] for item in _adb_list_devices()
        if item.get("status") == "device"
        and _is_tcp_adb_device(item.get("id", ""))
        and item.get("id") in tagged_devices
        and item.get("id") not in excluded
    ]


def _adb_device_ips(device: str) -> set[str]:
    """读取在线设备的 IPv4 地址，用于识别 USB 与旧 TCP 会话是否为同一台手机。"""
    output = _adb_exec(["-s", device, "shell", "ip", "-o", "-4", "addr", "show"])
    return set(re.findall(r"\binet\s+(\d{1,3}(?:\.\d{1,3}){3})/", output))


def _is_tcp_adb_device(device: str) -> bool:
    """判断设备是否是可以通过 adb connect 自动恢复的 TCP/IP 设备。"""
    if not isinstance(device, str) or ":" not in device:
        return False
    host, port = device.rsplit(":", 1)
    return bool(host.strip() and port.isdigit())


def _reconnect_queue_devices(queue: dict, tagged_devices: set[str] | None = None) -> None:
    """主动恢复配置中的 TCP/IP 设备连接。

    设备池页面只展示 adb 当前在线设备，但队列调度不能只依赖这个列表：
    无线 ADB 会话断开后，设备仍然保存在配置中，应由调度器主动执行
    ``adb connect``，恢复后下一轮即可重新加入消费者。
    """
    if tagged_devices is None:
        tagged_devices = _homebase_playback_devices()
    if tagged_devices is None:
        return
    configured = [
        item.get("id")
        for item in queue.get("devices", []) or []
        if isinstance(item, dict)
        and item.get("enabled", True)
        and _is_tcp_adb_device(item.get("id", ""))
        and item.get("id") in tagged_devices
        and item.get("id") not in {str(device).strip() for device in queue.get("excluded_devices", []) or []}
    ]
    adb_status = {item.get("id"): item.get("status") for item in _adb_list_devices()}
    online = {device for device, status in adb_status.items() if status == "device"}
    # USB 接入后，手机可能同时留下一个同 IP 的旧 TCP ADB offline 会话。
    # 此时 USB 身份才是当前可用连接，不能再次 adb connect 旧地址把 offline 条目刷回来。
    online_ips: dict[str, str] = {}
    for online_device in online:
        if not _is_tcp_adb_device(online_device):
            for ip in _adb_device_ips(online_device):
                online_ips.setdefault(ip, online_device)
    for device in configured:
        if device in online:
            continue
        host = device.rsplit(":", 1)[0]
        usb_device = online_ips.get(host)
        if usb_device:
            _queue_manager_log(
                f"【跳过旧无线会话】地址={device} | USB设备={usb_device} | 原因=同一手机已通过USB在线"
            )
            continue
        previous_status = adb_status.get(device, "未发现")
        # offline/unauthorized 会让 adb connect 返回“already connected”，但实际仍不可用。
        # 先断开客户端残留，再进行有限重试，避免把假连接交给 worker。
        if previous_status in {"offline", "unauthorized"}:
            _adb_exec(["disconnect", device])
        attempts = []
        connected = False
        for attempt in range(1, 4):
            out = _adb_exec(["connect", device]).strip()
            current_status = {
                item.get("id"): item.get("status") for item in _adb_list_devices()
            }.get(device, "未发现")
            attempts.append(f"第{attempt}次:{current_status}:{out[:100] if out else '无输出'}")
            if current_status == "device":
                connected = True
                break
            if attempt < 3:
                time.sleep(2)
        if connected:
            _queue_manager_log(f"【设备重连成功】设备={device} | {' | '.join(attempts)}")
        else:
            _queue_manager_log(
                f"【设备重连失败】设备={device} | 原状态={previous_status} | {' | '.join(attempts)}"
            )


def _startup_check_adb_devices():
    """管理后台启动后立即检查配置中的 TCP ADB 设备，避免等待首轮定时扫描。"""
    try:
        queue = _load_playback_queue()
        configured = {
            item.get("id")
            for item in queue.get("devices", []) or []
            if isinstance(item, dict) and _is_tcp_adb_device(item.get("id", ""))
        }
        if _DEFAULT_ADB_FALLBACK_DEVICE:
            configured.add(_DEFAULT_ADB_FALLBACK_DEVICE)
        queue["devices"] = [
            item for item in queue.get("devices", []) or []
            if isinstance(item, dict)
        ]
        if _DEFAULT_ADB_FALLBACK_DEVICE and not any(item.get("id") == _DEFAULT_ADB_FALLBACK_DEVICE for item in queue["devices"]):
            queue["devices"].append({"id": _DEFAULT_ADB_FALLBACK_DEVICE, "enabled": False})
        if not configured:
            return
        logger.info(f"[刷播监控] 启动时检查 ADB 设备: {', '.join(sorted(configured))}")
        original = next((item for item in queue["devices"] if _DEFAULT_ADB_FALLBACK_DEVICE and item.get("id") == _DEFAULT_ADB_FALLBACK_DEVICE), None)
        original_enabled = original.get("enabled", True) if original is not None else None
        if original is not None:
            original["enabled"] = True
        _reconnect_queue_devices(queue)
        if original is not None:
            original["enabled"] = original_enabled
    except Exception as exc:
        logger.warning(f"[刷播监控] 启动时 ADB 检查失败: {exc}")


def _queue_device_password(queue: dict, device: str) -> str | None:
    for item in queue.get("devices", []) or []:
        if isinstance(item, dict) and item.get("id") == device:
            return item.get("unlock_password") or item.get("password")
    return None


def _start_queue_worker(queue: dict, device: str, source: str = "自动"):
    """为一台设备启动共享活动任务池 Worker。"""
    with _queue_start_lock:
        if _prepare_playback_queue_for_scheduling(queue):
            _save_playback_queue(queue)
        tagged_devices = _homebase_playback_devices()
        if tagged_devices is None or device not in tagged_devices:
            return None, "设备未配置刷播标签或标签服务不可用"
        if not _adb_device_online(device):
            _queue_manager_log(f"【消费者跳过】设备={device} | 原因=启动前 ADB 状态不是 device")
            return None, "设备未在线"
        existing = _queue_worker_processes.get(device)
        if existing and existing.poll() is None:
            return existing, None
        task_limit = max(1, int(queue.get("active_task_limit", 5)))
        tasks = sorted(
            [
                task for task in queue.get("tasks", [])
                if task.get("status") in ("pending", "running", "stopped")
                and int(task.get("target", 0)) > int(task.get("completed", 0))
                and not _playback_task_is_expired(task)
            ],
            key=_playback_task_priority_key,
        )[:task_limit]
        if not tasks:
            return None, "没有可执行的队列任务"
        playback_script = os.path.join(
            os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")),
            "scripts", "bilibili_play.py",
        )
        remaining = [
            f"{task.get('bv')}:{max(0, int(task.get('target', 0)) - int(task.get('completed', 0)))}"
            for task in tasks
        ]
        cmd = [
            sys.executable, "-u", playback_script,
            "--urls", ",".join(remaining),
            "--mode", "round-robin",
            "--device", device,
            "--rest-offset", str(int(queue.get("session_completed", 0)) % 100),
            "--dynamic-queue", _PLAYBACK_QUEUE_PATH,
        ]
        unlock_password = _queue_device_password(queue, device)
        if unlock_password:
            cmd.extend(["--unlock-password", str(unlock_password)])
        log_dir = _PLAYBACK_LOG_DIR
        os.makedirs(log_dir, exist_ok=True)
        device_log_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", device)
        log_file = open(os.path.join(log_dir, f"playback_worker_{device_log_name}.log"), "a", encoding="utf-8")
        task_header = ",".join(f"{task.get('id')}:{task.get('bv')}" for task in tasks)
        log_file.write(
            f"\n=== 启动 {datetime.now().isoformat()} device={device} tasks={task_header} ===\n"
        )
        _queue_manager_log(
            f"worker 启动 device={device} pid=pending task_count={len(tasks)} tasks={task_header}"
        )
        try:
            proc = subprocess.Popen(
                cmd, stdout=log_file, stderr=subprocess.STDOUT, text=True, start_new_session=True
            )
        except Exception as exc:
            log_file.close()
            return None, f"启动失败: {exc}"
        log_file.close()
        _queue_worker_processes[device] = proc
        queue["running"] = True
        queue["workers"][device] = {"pid": proc.pid, "status": "running", "started_at": datetime.now().isoformat()}
        queue["active_task_ids"] = [task.get("id") for task in tasks]
        queue["consumer_batch_ids"] = [task.get("id") for task in tasks]
        for task in tasks:
            if task.get("status") in ("pending", "stopped"):
                task["status"] = "running"
            task["started_at"] = task.get("started_at") or datetime.now().isoformat()
        _save_playback_queue(queue)
        current_bvs = ", ".join(task.get("bv", "") for task in tasks)
        threading.Thread(target=_watch_queue_worker, args=(device, proc), daemon=True).start()
        logger.info(
            f"[刷播队列] {source}启动设备 Worker device={device} pid={proc.pid} "
            f"task_count={len(tasks)}"
        )
        _queue_manager_log(
            f"【消费者启动】设备={device} | PID={proc.pid} | 当前刷播BV={current_bvs} | "
            f"任务数={len(tasks)} | {_queue_device_summary(queue)}"
        )
        return proc, None


def _watch_queue_worker(device: str, proc: subprocess.Popen):
    return_code = proc.wait()
    _queue_worker_processes.pop(device, None)
    try:
        queue = _load_playback_queue()
        worker = queue.get("workers", {}).get(device, {})
        if worker.get("pid") != proc.pid:
            return
        worker["status"] = "stopped"
        worker["return_code"] = return_code
        worker["stopped_at"] = datetime.now().isoformat()
        queue.setdefault("workers", {})[device] = worker
        alive = any(
            item.get("status") == "running" and _pid_alive(item.get("pid"))
            for item in queue.get("workers", {}).values()
        )
        queue["running"] = alive
        _save_playback_queue(queue)
        _queue_manager_log(
            f"【消费者停止】设备={device} | PID={proc.pid} | 返回码={return_code} | "
            f"其他消费者状态={'仍有运行' if alive else '全部停止'}"
        )
    except Exception as exc:
        logger.warning(f"[刷播队列] Worker 收尾失败 device={device}: {exc}")


def _auto_play_from_queue():
    """启动多台设备 Worker，共享可配置数量的活动任务池。"""
    # Mac 重启后先给网络、adb server 和手机端 adbd 留出启动时间。
    time.sleep(10)
    while True:
        time.sleep(60)
        try:
            queue = _load_playback_queue()
            if _prepare_playback_queue_for_scheduling(queue):
                _save_playback_queue(queue)
            tagged_devices = _homebase_playback_devices()
            if tagged_devices is None:
                continue
            for device, worker in (queue.get("workers", {}) or {}).items():
                if not isinstance(worker, dict) or worker.get("status") != "running" or device in tagged_devices:
                    continue
                pid = worker.get("pid")
                if not pid or not _pid_alive(pid):
                    continue
                owned = _queue_worker_processes.get(device)
                if not (owned and owned.pid == int(pid) and owned.poll() is None):
                    result = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=3)
                    if result.returncode != 0 or "bilibili_play.py" not in result.stdout or device not in result.stdout:
                        logger.warning(f"[刷播队列] 标签已移除但无法确认 worker 身份，未停止 device={device} pid={pid}")
                        continue
                _queue_manager_log(f"【设备标签移除】设备={device} | 停止刷播消费者 PID={pid}")
                _stop_worker_pid(int(pid))
                latest = _load_playback_queue()
                current = latest.get("workers", {}).get(device, {})
                if current.get("pid") == pid:
                    current.update(status="stopped", stopped_at=datetime.now().isoformat())
                    _save_playback_queue(latest)
            queue = _load_playback_queue()
            if _prepare_playback_queue_for_scheduling(queue):
                _save_playback_queue(queue)
            _reconnect_queue_devices(queue, tagged_devices)
            if _recover_stale_workers(queue):
                _save_playback_queue(queue)
            if not queue.get("auto_enabled"):
                continue
            if _restore_expired_rate_limited_tasks(queue):
                _save_playback_queue(queue)
            for device in _queue_devices(queue, tagged_devices):
                worker = queue.get("workers", {}).get(device, {})
                # 旧 worker 退出后 PID 可能被系统其他进程复用；必须同时确认状态仍为 running。
                if worker.get("status") == "running" and worker.get("pid") and _pid_alive(worker.get("pid")):
                    continue
                _start_queue_worker(queue, device)
        except Exception as e:
            logger.warning(f"[刷播队列] 自动刷播异常: {e}")


def _start_auto_play_thread():
    """启动自动刷播后台线程（幂等，只启动一次）"""
    global _queue_auto_play_thread_started
    if _queue_auto_play_thread_started:
        return
    _queue_auto_play_thread_started = True
    queue = _load_playback_queue()
    if _prepare_playback_queue_for_scheduling(queue):
        _save_playback_queue(queue)
    threading.Thread(target=_auto_play_from_queue, daemon=True).start()


# ── Playback queue API ──────────────────────────────────────────────────

@app.route("/api/playback-queue")
def api_playback_queue_get():
    """获取队列状态"""
    queue = _load_playback_queue()
    _prepare_playback_queue_for_scheduling(queue)
    _recover_stale_queue_process(queue)
    return jsonify(queue)


@app.route("/api/playback-queue/add", methods=["POST"])
def api_playback_queue_add():
    """手动添加 BV 到队列。

    手动入口的 target 表示本次要执行的刷播次数，不能减去视频已有播放量。
    活动规划入口会先自行计算缺口，再把缺口写入任务 target。
    """
    data = request.get_json(force=True) or {}
    bv = data.get("bv", "").strip()
    try:
        target = int(data.get("target") or 0)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "目标播放次数必须是正整数"}), 400
    if target <= 0:
        return jsonify({"ok": False, "error": "目标刷播次数必须是正整数"}), 400
    activity_id = data.get("activity_id", "")
    activity_name = data.get("activity_name", "")

    if not bv:
        return jsonify({"ok": False, "error": "请填写BV号"}), 400

    queue = _load_playback_queue()

    # 检查是否已存在
    for t in queue["tasks"]:
        if t["bv"] == bv:
            return jsonify({"ok": False, "error": f"BV {bv} 已在队列中"}), 400

    # 当前播放量仅作基线观测，不参与手动任务的执行次数计算。
    current_views = _get_bilibili_view_counts([bv])
    initial = current_views.get(bv, 0)

    task_id = _generate_task_id()
    queue["tasks"].append({
        "id": task_id,
        "bv": bv,
        "target": target,
        "completed": 0,
        "baseline_views": initial,
        "status": "pending",
        "activity_id": activity_id,
        "activity_name": activity_name,
        "priority": len(queue["tasks"]) + 1,
        "created_at": datetime.now().isoformat(),
        "started_at": None,
        "finished_at": None,
    })

    _save_playback_queue(queue)
    return jsonify({
        "ok": True,
        "task_id": task_id,
        "initial_views": initial,
        "actual_target": target,
    })


@app.route("/api/playback-queue/manual-unlock/<task_id>", methods=["POST"])
def api_playback_queue_manual_unlock(task_id: str):
    """手动清空指定任务的 24 小时刷播额度并恢复任务。"""
    queue = _load_playback_queue()
    task = next((item for item in queue.get("tasks", []) if item.get("id") == task_id), None)
    if not task:
        return jsonify({"ok": False, "error": "任务不存在"}), 404
    if task.get("status") == "expired":
        return jsonify({"ok": False, "error": "任务已过期，不能继续刷播"}), 409
    bv = str(task.get("bv") or "")
    if not bv:
        return jsonify({"ok": False, "error": "任务缺少 BV 号"}), 400

    try:
        cleared = _clear_playback_rate_limit_state(bv)
        lock_path = _PLAYBACK_QUEUE_PATH + ".lock"
        with open(lock_path, "a+") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                queue = _load_playback_queue()
                task = next(
                    (item for item in queue.get("tasks", []) if item.get("id") == task_id),
                    None,
                )
                if not task:
                    return jsonify({"ok": False, "error": "任务已被删除"}), 404
                task["status"] = "pending"
                task["rate_limited_at"] = None
                task["last_error"] = None
                task["manual_unlock_at"] = datetime.now().astimezone().isoformat(
                    timespec="seconds"
                )
                task["manual_unlock_count"] = int(task.get("manual_unlock_count", 0)) + 1
                _write_playback_queue_unlocked(queue)
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    except OSError as exc:
        logger.exception(f"[刷播队列] 手动解除限流失败 task={task_id}: {exc}")
        return jsonify({"ok": False, "error": f"解除限流失败: {exc}"}), 500

    _queue_manager_log(
        f"【手动解除限流】BV={bv} | task={task_id} | "
        f"清除24小时预约={cleared}条 | 任务恢复为等待执行"
    )
    return jsonify({"ok": True, "bv": bv, "cleared": cleared})


def _calculate_playback_targets_from_plan(plan: dict | list, matched_videos: list, current_views: dict) -> dict:
    """按规划计算刷播目标。

    同一话题可能有多个档位，仍取该话题的最高总播放要求；如果档位设置了
    ``per_post_views``（单稿最低播放），先按当前播放从高到低补齐对应稿数
    的单稿缺口，再把剩余的总播放缺口平均补齐到该话题所有视频上。
    不同话题是独立的投稿条件，播放要求分别计算后相加。
    """
    plan_items = plan if isinstance(plan, list) else [plan]
    plan_items = [item for item in plan_items if isinstance(item, dict)]

    # 先按话题归组：保留该话题的全部档位，便于同时校验总播放与单稿最低播放。
    tiers_by_topic: dict[str, list[dict]] = {}
    for item in plan_items:
        topic_id = str(item.get("topic_id") or "__all__")
        tiers_by_topic.setdefault(topic_id, []).append(item)

    # 没有规划时保持安全默认值；兼容旧接口传入单个空档位。
    if not tiers_by_topic:
        tiers_by_topic = {"__all__": [{}]}

    videos_by_topic: dict[str, list[dict]] = {}
    for video in matched_videos:
        bv = str((video.get("upload_result") or {}).get("bvid") or "").strip()
        if not bv:
            continue
        topic_id = str(video.get("topic_id") or "__all__")
        videos_by_topic.setdefault(topic_id, []).append(video)

    allocations: dict[str, int] = {}
    details = []
    total_required = 0
    total_current = 0
    total_needed = 0
    total_allocated = 0

    for topic_id, topic_tiers in tiers_by_topic.items():
        # 无 topic_id 的旧规划是全局目标；有话题的规划只使用对应话题的视频。
        if topic_id == "__all__":
            topic_videos = [
                video for videos in videos_by_topic.values() for video in videos
            ]
        else:
            topic_videos = videos_by_topic.get(topic_id, [])

        topic_bvs = [
            str((video.get("upload_result") or {}).get("bvid") or "").strip()
            for video in topic_videos
        ]
        topic_bvs = [bv for bv in topic_bvs if bv]
        required = max((_tier_required_views(t) for t in topic_tiers), default=0)
        current = sum(max(0, int(current_views.get(bv, 0) or 0)) for bv in topic_bvs)

        # 第一步：满足所有单稿最低播放约束（优先选当前播放最高的 N 条视频补齐，最小化额外刷播量）。
        per_post_add: dict[str, int] = {bv: 0 for bv in topic_bvs}
        per_post_floors: list[tuple[int, int]] = []
        for t in topic_tiers:
            ppv = max(0, int(float(t.get("per_post_views") or 0)))
            if ppv <= 0:
                continue
            tier_type = str(t.get("type") or "normal").strip().lower()
            cycles = max(1, int(float(t.get("period_count") or t.get("days") or 0))) if tier_type in {"periodic", "daily"} else 1
            posts_cnt = max(0, int(float(t.get("posts") or 0))) * cycles
            per_post_floors.append((posts_cnt, ppv))

        max_ppv = 0
        if per_post_floors and topic_bvs:
            sorted_bvs = sorted(
                topic_bvs,
                key=lambda bv: max(0, int(current_views.get(bv, 0) or 0)),
                reverse=True,
            )
            bv_floor: dict[str, int] = {bv: 0 for bv in topic_bvs}
            for posts_cnt, ppv in per_post_floors:
                max_ppv = max(max_ppv, ppv)
                need_cnt = min(len(sorted_bvs), posts_cnt) if posts_cnt > 0 else len(sorted_bvs)
                for bv in sorted_bvs[:need_cnt]:
                    if ppv > bv_floor[bv]:
                        bv_floor[bv] = ppv
            for bv in topic_bvs:
                cur_v = max(0, int(current_views.get(bv, 0) or 0))
                per_post_add[bv] = max(0, bv_floor[bv] - cur_v)

        # 第二步：若补齐单稿后总播放仍低于总目标，将剩余缺口平均分摊到本话题所有视频。
        projected_total = current + sum(per_post_add.values())
        remaining_total_needed = max(0, required - projected_total)
        extra_per_video = (
            (remaining_total_needed + len(topic_bvs) - 1) // len(topic_bvs)
            if remaining_total_needed > 0 and topic_bvs else 0
        )

        topic_allocated = 0
        for bv in topic_bvs:
            bv_target = per_post_add[bv] + extra_per_video
            allocations[bv] = allocations.get(bv, 0) + bv_target
            topic_allocated += bv_target

        needed = max(max(0, required - current), sum(per_post_add.values()))
        total_required += required
        total_current += current
        total_needed += needed
        total_allocated += topic_allocated
        label = "全部话题" if topic_id == "__all__" else f"话题 {topic_id}"
        if max_ppv > 0:
            details.append(
                f"{label}: 目标 {required:,}（含单稿≥{max_ppv:,}），匹配 {len(topic_bvs)} 个视频，"
                f"当前 {current:,}，单稿补齐 {sum(per_post_add.values()):,}，"
                f"总播再均摊 {extra_per_video:,}/条（本话题分配 {topic_allocated:,}）"
            )
        else:
            details.append(
                f"{label}: 目标 {required:,}，匹配 {len(topic_bvs)} 个视频，"
                f"当前 {current:,}，需补 {needed:,}，每个 {extra_per_video:,}（本话题分配 {topic_allocated:,}）"
            )

    videos = [{"bv": bv, "target": target} for bv, target in allocations.items()]
    return {
        "reasoning": (
            f"按话题分别计算后相加：{'；'.join(details)}。"
            f"合计目标 {total_required:,} 次，当前合计 {total_current:,} 次，"
            f"还需补 {total_needed:,} 次，实际分配 {total_allocated:,} 次"
            f"（先满足单稿最低播放，再平均补足总播放，向上取整，确保不低于目标）。"
        ),
        "videos": videos,
    }


@app.route("/api/playback-queue/add-from-plan", methods=["POST"])
def api_playback_queue_add_from_plan():
    """从活动规划自动添加到队列"""
    data = request.get_json(force=True) or {}
    activity_id = data.get("activity_id")

    if not activity_id:
        return jsonify({"ok": False, "error": "请指定活动ID"}), 400

    # 读取plan
    side_postings = _load_side_postings_status()
    activity_status = side_postings.get(activity_id, {})
    plan = activity_status.get("plan", [{}])
    if not plan:
        return jsonify({"ok": False, "error": "请先设置活动规划"}), 400
    # 获取匹配的已发布视频（使用segments数据）
    segs = load_segments()
    published = [s for s in segs if s["status"] == "uploaded"]
    activity = _find_activity(activity_id)
    if not activity:
        return jsonify({"ok": False, "error": "未找到活动"}), 400

    # 调试日志
    logger.info(f"[刷播队列] 活动: {activity_id} name={activity.get('name')}")
    logger.info(f"[刷播队列] plan(按话题计算): {plan}")
    logger.info(f"[刷播队列] 已发布视频数: {len(published)}")

    matched = [v for v in published if v.get("upload_result", {}).get("bvid") and _is_video_in_activity(v, activity)]

    # 更多调试日志
    for v in published:
        bvid = v.get("upload_result", {}).get("bvid", "")
        topic_id = v.get("topic_id")
        uploaded_at = v.get("upload_result", {}).get("uploaded_at", "")
        logger.info(f"[刷播队列] 视频 bvid={bvid} topic_id={topic_id} uploaded_at={uploaded_at}")

    if not matched:
        return jsonify({"ok": False, "error": "未找到匹配的已发布视频"}), 400

    # 获取当前播放量
    bvids = [v.get("upload_result", {}).get("bvid", "") for v in matched]
    bvids = [bv for bv in bvids if bv]
    logger.info(f"[刷播计算] 开始读取 B 站播放量 activity={activity_id} videos={len(bvids)}")
    current_views = _get_bilibili_view_counts(bvids)
    logger.info(f"[刷播计算] B 站播放量读取完成 activity={activity_id} success={len(current_views)}/{len(bvids)}")
    existing_bvs = sorted({
        t.get("bv") for t in _load_playback_queue().get("tasks", [])
        if t.get("bv") in bvids
    })

    # 直接按活动规划中的播放目标计算，不再调用 LLM。
    plan_result = _calculate_playback_targets_from_plan(plan, matched, current_views)

    return jsonify({
        "ok": True,
        "activity_id": activity_id,
        "activity_name": activity.get("name", ""),
        "reasoning": plan_result.get("reasoning", ""),
        "videos": plan_result.get("videos", []),
        "current_views": current_views,
        "existing_bvs": existing_bvs,
    })


@app.route("/api/playback-queue/confirm-from-plan", methods=["POST"])
def api_playback_queue_confirm_from_plan():
    """确认从规划添加的任务"""
    data = request.get_json(force=True) or {}
    activity_id = data.get("activity_id")
    activity_name = data.get("activity_name", "")
    videos = data.get("videos", [])

    if not videos:
        return jsonify({"ok": False, "error": "没有要添加的视频"}), 400

    queue = _load_playback_queue()
    activity = _find_activity(activity_id)
    deadline = _normalize_playback_deadline((activity or {}).get("deadline"))

    added = 0
    skipped = []
    for v in videos:
        bv = v.get("bv", "").strip()
        target = int(v.get("target") or 0)
        if not bv or target <= 0:
            continue

        # 检查是否已存在
        exists = False
        for t in queue["tasks"]:
            if t["bv"] == bv:
                exists = True
                break
        if exists:
            skipped.append(bv)
            continue

        task_id = _generate_task_id()
        queue["tasks"].append({
            "id": task_id,
            "bv": bv,
            "target": target,
            "completed": 0,
            "baseline_views": max(0, int(v.get("baseline_views") or 0)),
            "status": "pending",
            "activity_id": activity_id,
            "activity_name": activity_name,
            "deadline": deadline,
            "priority": len(queue["tasks"]) + 1,
            "created_at": datetime.now().isoformat(),
            "started_at": None,
            "finished_at": None,
        })
        added += 1

    _save_playback_queue(queue)
    return jsonify({"ok": True, "added": added, "skipped": sorted(set(skipped))})


@app.route("/api/playback-queue/remove/<task_id>", methods=["DELETE"])
def api_playback_queue_remove(task_id):
    """删除任务"""
    queue = _load_playback_queue()
    original_len = len(queue["tasks"])
    queue["tasks"] = [t for t in queue["tasks"] if t["id"] != task_id]
    if len(queue["tasks"]) == original_len:
        return jsonify({"ok": False, "error": "任务不存在"}), 404
    _save_playback_queue(queue)
    return jsonify({"ok": True})


@app.route("/api/playback-queue/archive-done", methods=["POST"])
def api_playback_queue_archive_done():
    """Archive completed and expired tasks while preserving their history."""
    queue = _load_playback_queue()
    changed = _prepare_playback_queue_for_scheduling(queue)
    active_tasks = []
    archived = []
    archived_done = 0
    archived_expired = 0
    archived_at = datetime.now().isoformat()
    for task in queue.get("tasks", []):
        is_done = _playback_task_is_complete(task)
        is_expired = task.get("status") == "expired"
        if not is_done and not is_expired:
            active_tasks.append(task)
            continue
        if is_done:
            task["status"] = "done"
            task["archive_reason"] = "done"
            archived_done += 1
        else:
            task["status"] = "expired"
            task["archive_reason"] = "expired"
            archived_expired += 1
        task["archived_at"] = archived_at
        archived.append(task)

    if not archived:
        if changed:
            _save_playback_queue(queue)
        return jsonify({
            "ok": True,
            "archived": 0,
            "archived_done": 0,
            "archived_expired": 0,
            "remaining": len(active_tasks),
        })

    queue["tasks"] = active_tasks
    queue.setdefault("archived_tasks", []).extend(archived)
    _save_playback_queue(queue)
    _queue_manager_log(
        f"【任务归档】已完成={archived_done} 个 | 已过期={archived_expired} 个 | "
        f"当前队列剩余={len(active_tasks)} 个"
    )
    return jsonify({
        "ok": True,
        "archived": len(archived),
        "archived_done": archived_done,
        "archived_expired": archived_expired,
        "remaining": len(active_tasks),
    })


@app.route("/api/playback-queue/reorder", methods=["POST"])
def api_playback_queue_reorder():
    """拖拽调整优先级"""
    data = request.get_json(force=True) or {}
    task_ids = data.get("task_ids", [])

    if not task_ids:
        return jsonify({"ok": False, "error": "无效的任务列表"}), 400

    queue = _load_playback_queue()
    task_map = {t["id"]: t for t in queue["tasks"]}

    # 同时保存任务数组顺序和 priority，避免刷新时恢复成原始插入顺序。
    ordered = [task_map[tid] for tid in task_ids if tid in task_map]
    ordered_ids = {task.get("id") for task in ordered}
    ordered.extend(task for task in queue["tasks"] if task.get("id") not in ordered_ids)
    for i, task in enumerate(ordered, 1):
        task["priority"] = i
    queue["tasks"] = ordered

    _save_playback_queue(queue)
    return jsonify({"ok": True})


@app.route("/api/playback-queue/pin-top", methods=["POST"])
def api_playback_queue_pin_top():
    """将指定任务一键置顶到队列最上方，优先刷播。"""
    data = request.get_json(force=True) or {}
    task_id = str(data.get("task_id") or "").strip()
    if not task_id:
        return jsonify({"ok": False, "error": "缺少 task_id"}), 400

    queue = _load_playback_queue()
    tasks = queue.get("tasks", [])
    target = next((t for t in tasks if t.get("id") == task_id), None)
    if target is None:
        return jsonify({"ok": False, "error": "任务不存在"}), 404

    ordered = [target] + [t for t in tasks if t.get("id") != task_id]
    for i, task in enumerate(ordered, 1):
        task["priority"] = i
    queue["tasks"] = ordered

    _save_playback_queue(queue)
    return jsonify({"ok": True, "task_id": task_id, "bv": target.get("bv", "")})


@app.route("/api/playback-queue/sort-by-deadline", methods=["POST"])
def api_playback_queue_sort_by_deadline():
    """Apply deadline priority once; later manual order remains unchanged."""
    queue = _load_playback_queue()
    changed = _prepare_playback_queue_for_scheduling(queue)
    ordered = sorted(
        enumerate(queue.get("tasks", [])),
        key=lambda pair: (*_playback_task_sort_key(pair[1]), pair[0]),
    )
    queue["tasks"] = [task for _, task in ordered]
    for index, task in enumerate(queue["tasks"], 1):
        task["priority"] = index
    _save_playback_queue(queue)
    _queue_manager_log(
        f"【到期日排序】已按一次性操作重排 {len(queue['tasks'])} 个任务，后续保留手动顺序"
    )
    return jsonify({
        "ok": True,
        "sorted": len(queue["tasks"]),
        "state_changed": changed,
    })


@app.route("/api/playback-queue/start", methods=["POST"])
def api_playback_queue_start():
    """手动启动队列中的下一条任务。"""
    data = request.get_json(silent=True) or {}
    queue = _load_playback_queue()
    if _prepare_playback_queue_for_scheduling(queue):
        _save_playback_queue(queue)
    if _restore_expired_rate_limited_tasks(queue):
        _save_playback_queue(queue)

    if queue.get("running"):
        if not _recover_stale_queue_process(queue):
            return jsonify({"ok": False, "error": "队列已有任务正在运行"}), 400

    pending = [
        t for t in queue["tasks"]
        if t["status"] in ("pending", "stopped")
        and t.get("target", 0) > t.get("completed", 0)
        and not _playback_task_is_expired(t)
    ]
    if not pending:
        return jsonify({"ok": False, "error": "没有待刷播的任务"}), 400

    # 手动启动也按优先级取最多 5 条，由一个消费者进行 round-robin 轮询。
    pending.sort(key=_playback_task_priority_key)
    tasks = pending[:max(1, int(queue.get("active_task_limit", 5)))]
    proc, error = _start_queue_task(queue, tasks, device=data.get("device"), source="手动")
    if error:
        return jsonify({"ok": False, "error": error}), 500
    return jsonify({"ok": True, "task_ids": [task.get("id") for task in tasks], "pid": proc.pid})


@app.route("/api/playback-queue/stop", methods=["POST"])
def api_playback_queue_stop():
    """停止队列刷播"""
    queue = _load_playback_queue()
    stopped_pids = set()
    for device, worker_proc in list(_queue_worker_processes.items()):
        if worker_proc and worker_proc.poll() is None:
            worker_proc.terminate()
            stopped_pids.add(worker_proc.pid)
        _queue_worker_processes.pop(device, None)
    # 服务重启后内存中没有 Popen 对象，仍需按队列持久化的 Worker PID 停止遗留消费者。
    for worker in queue.get("workers", {}).values():
        worker_pid = worker.get("pid") if isinstance(worker, dict) else None
        if worker_pid and worker_pid not in stopped_pids and _pid_alive(worker_pid):
            try:
                os.kill(int(worker_pid), 15)
                stopped_pids.add(int(worker_pid))
            except (ProcessLookupError, PermissionError, ValueError):
                pass
    proc = _playback_processes.pop("queue", None)
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()

    # 服务重启后内存中没有 Popen 对象，只停止队列自己记录的 PID，
    # 不再通过 pgrep 误杀手动刷播或其他任务。
    queue_pid = queue.get("pid")
    if (not proc or proc.poll() is not None) and queue_pid and _pid_alive(queue_pid):
        try:
            os.kill(int(queue_pid), 15)
        except (ProcessLookupError, PermissionError, ValueError):
            pass

    queue["running"] = False
    queue["pid"] = None
    queue["active_task_id"] = None
    queue["active_task_initial_completed"] = 0
    for worker in queue.get("workers", {}).values():
        worker["status"] = "stopped"
    for t in queue.get("tasks", []):
        if t.get("status") == "running":
            t["status"] = "stopped"
    _save_playback_queue(queue)
    _queue_manager_log("队列停止，已请求停止全部 Worker")
    return jsonify({"ok": True})


@app.route("/api/playback-queue/toggle-auto", methods=["POST"])
def api_playback_queue_toggle_auto():
    """开关自动刷播"""
    data = request.get_json(force=True) or {}
    auto_enabled = data.get("auto_enabled", True)

    queue = _load_playback_queue()
    queue["auto_enabled"] = auto_enabled
    _save_playback_queue(queue)

    if auto_enabled:
        _start_auto_play_thread()

    return jsonify({"ok": True, "auto_enabled": auto_enabled})


@app.route("/api/playback-queue/config", methods=["POST"])
def api_playback_queue_config():
    """更新共享活动任务数和队列设备池。"""
    data = request.get_json(silent=True) or {}
    queue = _load_playback_queue()
    if "active_task_limit" in data:
        try:
            queue["active_task_limit"] = max(1, int(data["active_task_limit"]))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "active_task_limit 必须是正整数"}), 400
    if "devices" in data:
        old_devices = {
            item.get("id"): item
            for item in queue.get("devices", []) or []
            if isinstance(item, dict) and item.get("id")
        }
        devices = []
        for item in data.get("devices") or []:
            device = item.get("id") if isinstance(item, dict) else str(item).strip()
            if not device:
                continue
            entry = {
                "id": device,
                "enabled": item.get("enabled", True) if isinstance(item, dict) else True,
            }
            if isinstance(item, dict) and (item.get("unlock_password") or item.get("password")):
                entry["unlock_password"] = item.get("unlock_password") or item.get("password")
            elif device in old_devices:
                old_password = old_devices[device].get("unlock_password") or old_devices[device].get("password")
                if old_password:
                    entry["unlock_password"] = old_password
            devices.append(entry)
        queue["devices"] = devices
        if devices:
            queue["device"] = devices[0]["id"]
    _save_playback_queue(queue)
    _queue_manager_log(
        f"队列配置更新 active_task_limit={queue['active_task_limit']} "
        f"devices={','.join(item.get('id', '') for item in queue.get('devices', []))}"
    )
    return jsonify({"ok": True, "active_task_limit": queue["active_task_limit"], "devices": queue["devices"]})


@app.route("/api/playback-queue/devices", methods=["GET", "POST"])
def api_playback_queue_devices():
    """读取 adb 在线设备并刷新设备池配置、电量和分辨率信息。"""
    queue = _load_playback_queue()
    # 清理历史上误保存的 USB serial；设备池只保存可长期使用的 TCP/IP 地址。
    queue["devices"] = [
        item for item in queue.get("devices", []) or []
        if isinstance(item, dict) and _is_tcp_adb_device(item.get("id", ""))
    ]
    excluded = {str(device).strip() for device in queue.get("excluded_devices", []) or []}
    tagged_devices = _homebase_playback_devices()
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        old_devices = {
            item.get("id"): item for item in queue.get("devices", []) or []
            if isinstance(item, dict) and item.get("id")
        }
        devices = list(queue.get("devices", []) or [])
        for item in data.get("devices") or []:
            device = str(item.get("id") or "").strip()
            if not device:
                continue
            entry = {"id": device, "enabled": item.get("enabled", True)}
            password = item.get("unlock_password") or item.get("password")
            if password:
                entry["unlock_password"] = password
            else:
                old_password = old_devices.get(device, {}).get("unlock_password") or old_devices.get(device, {}).get("password")
                if old_password:
                    entry["unlock_password"] = old_password
            existing = next((old for old in devices if isinstance(old, dict) and old.get("id") == device), None)
            if existing:
                existing.update(entry)
            else:
                devices.append(entry)
        queue["devices"] = devices

    discovered = _adb_list_devices()
    # USB serial 只作为转 TCP/IP 的临时控制通道，不进入刷播设备池。
    discovered_ids = {
        item["id"] for item in discovered
        if item.get("status") == "device" and _is_tcp_adb_device(item.get("id", ""))
        and item.get("id") not in excluded
        and tagged_devices is not None and item.get("id") in tagged_devices
    }
    configured = {
        item.get("id"): item for item in queue.get("devices", []) or []
        if isinstance(item, dict) and item.get("id")
    }
    result = []
    # 设备池只展示 adb 当前在线的设备；离线设备仅保留密码等配置，不参与消费。
    for device in discovered_ids:
        item = configured.get(device) or {"id": device, "enabled": True}
        # USB serial 与旧 TCP 地址是同一台手机时，沿用 TCP 配置中的开机密码。
        # 这样切换连接方式不会导致刷播 worker 无法自动解锁。
        if device not in configured and not _is_tcp_adb_device(device):
            device_ips = _adb_device_ips(device)
            inherited = next(
                (
                    old for old_id, old in configured.items()
                    if _is_tcp_adb_device(old_id)
                    and old_id.rsplit(":", 1)[0] in device_ips
                    and (old.get("unlock_password") or old.get("password"))
                ),
                None,
            )
            if inherited:
                item["unlock_password"] = inherited.get("unlock_password") or inherited.get("password")
        battery_level, charging = _get_battery_info(device)
        resolution = _get_device_resolution(device)
        item.update({
            "last_status": "device",
            "battery_level": battery_level,
            "charging": charging,
            "resolution": resolution,
            "last_checked_at": datetime.now().isoformat(),
        })
        result.append({
            "id": device,
            "enabled": item.get("enabled", True),
            "status": item["last_status"],
            "battery_level": battery_level,
            "charging": charging,
            "resolution": resolution,
            "has_password": bool(item.get("unlock_password") or item.get("password")),
            "message": "可用于刷播",
        })
        configured[device] = item
    queue["devices"] = list(configured.values())
    _save_playback_queue(queue)
    return jsonify({"ok": True, "devices": result, "tags_available": tagged_devices is not None})


@app.route("/api/playback-queue/exclude-device", methods=["POST"])
def api_playback_queue_exclude_device():
    """将设备加入刷播队列排除名单，并停止其现有消费者。"""
    data = request.get_json(silent=True) or {}
    device = str(data.get("device") or data.get("id") or "").strip()
    if not device:
        return jsonify({"ok": False, "error": "设备地址不能为空"}), 400
    queue = _load_playback_queue()
    excluded = queue.setdefault("excluded_devices", [])
    if device not in excluded:
        excluded.append(device)
    queue["devices"] = [
        item for item in queue.get("devices", []) or []
        if not isinstance(item, dict) or item.get("id") != device
    ]
    worker = (queue.get("workers", {}) or {}).get(device)
    if isinstance(worker, dict):
        pid = worker.get("pid")
        if pid and _pid_alive(pid):
            _stop_worker_pid(int(pid))
        worker["status"] = "excluded"
        worker["stopped_at"] = datetime.now().isoformat()
        worker["exclude_reason"] = "手动加入刷播设备排除名单"
    _save_playback_queue(queue)
    _queue_manager_log(f"【设备排除】设备={device} | 已从刷播设备池移除，后续不再自动加入")
    return jsonify({"ok": True, "device": device, "excluded_devices": excluded})


@app.route("/api/playback-queue/status")
def api_playback_queue_status():
    """获取运行状态和进度"""
    queue = _load_playback_queue()
    _prepare_playback_queue_for_scheduling(queue)
    _recover_stale_queue_process(queue)

    # 计算统计信息
    total = len(queue["tasks"])
    running = len([t for t in queue["tasks"] if t["status"] == "running"])
    pending = len([t for t in queue["tasks"] if t["status"] in ("pending", "stopped")])
    done = len([t for t in queue["tasks"] if t["status"] == "done"])
    expired = len([t for t in queue["tasks"] if t["status"] == "expired"])

    return jsonify({
        "running": queue.get("running", False),
        "auto_enabled": queue.get("auto_enabled", True),
        "total": total,
        "running_count": running,
        "pending_count": pending,
        "done_count": done,
        "expired_count": expired,
    })


@app.route("/api/playback-queue/log")
def api_playback_queue_log():
    """获取刷播日志"""
    log_path = _PLAYBACK_QUEUE_MANAGER_LOG
    if not os.path.isfile(log_path):
        return jsonify({"lines": []})
    try:
        with open(log_path, encoding="utf-8") as f:
            all_lines = f.readlines()
        return jsonify({"lines": all_lines[-100:]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/playback-queue/views")
def api_playback_queue_views():
    """刷新播放量并按基准播放量校正队列完成数。"""
    queue = _load_playback_queue()
    changed = _prepare_playback_queue_for_scheduling(queue)
    tasks = [t for t in queue["tasks"] if t.get("bv")]
    bvids = [t["bv"] for t in tasks]
    if not bvids:
        return jsonify({"views": {}})
    views = _get_bilibili_view_counts(bvids)
    updated = 0
    for task in tasks:
        if task.get("status") == "expired":
            continue
        bv = task.get("bv")
        current = views.get(bv)
        if current is None:
            continue

        # 老任务没有基准播放量：用当前播放量反推基准，保证首次迁移不跳变；
        # 后续刷新即可按播放量增量校正完成数。
        if "baseline_views" not in task:
            task["baseline_views"] = max(0, int(current) - int(task.get("completed", 0)))

        baseline = max(0, int(task.get("baseline_views") or 0))
        view_completed = min(
            int(task.get("target", 0)),
            max(0, int(current) - baseline),
        )
        # 日志成功数和播放量校正数取较大值，避免 B 站播放量接口延迟造成进度倒退。
        completed = max(int(task.get("completed", 0)), view_completed)
        if completed != task.get("completed", 0):
            task["completed"] = completed
            updated += 1
        if task.get("target", 0) > 0 and completed >= task.get("target", 0):
            task["status"] = "done"
            task["finished_at"] = task.get("finished_at") or datetime.now().isoformat()

    if changed or updated or any("baseline_views" in t for t in tasks):
        _save_playback_queue(queue)
    return jsonify({"views": views, "updated": updated})


def _pid_alive(pid) -> bool:
    """检查 PID 对应的进程是否存活（服务重启后用来感知仍在运行的刷播）。"""
    if not pid:
        return False
    try:
        r = subprocess.run(["ps", "-p", str(pid), "-o", "comm="], capture_output=True, text=True, timeout=5)
        return bool(r.stdout.strip())
    except Exception:
        return False


def _find_orphan_playback_pid() -> int | None:
    """扫描孤儿刷播进程（bilibili_play_v6 或 bilibili_play.py），返回 PID 或 None。"""
    try:
        r = subprocess.run(
            ["pgrep", "-f", "bilibili_play"],
            capture_output=True, text=True, timeout=5
        )
        for line in r.stdout.strip().splitlines():
            pid = int(line.strip())
            if _pid_alive(pid):
                return pid
    except Exception:
        pass
    return None


def _any_running_playback() -> tuple[str, dict] | None:
    """返回当前正在运行的刷播任务 (key, tasks)，手动或活动刷播都算。

    优先看内存中的进程对象；服务重启后内存丢失，则回退到持久化的 pid 判断；
    若持久化 pid 也丢失，则扫描孤儿 bilibili_play_v6 进程来感知。
    """
    # 1) 内存中正在运行的进程
    for key, proc in list(_playback_processes.items()):
        if proc is not None and proc.poll() is None:
            if key == _MANUAL_PLAYBACK_ID:
                state = _load_manual_playback()
                return key, state.get("tasks", [])
            tasks = _load_playback_tasks()
            entry = tasks.get(key, {})
            return key, entry.get("tasks", [])

    # 2) 服务重启后回退：检查持久化的 pid
    state = _load_manual_playback()
    if state.get("running") and _pid_alive(state.get("pid")):
        return _MANUAL_PLAYBACK_ID, state.get("tasks", [])
    saved_tasks = _load_playback_tasks()
    for key, entry in saved_tasks.items():
        if entry.get("running") and _pid_alive(entry.get("pid")):
            return key, entry.get("tasks", [])

    # 3) 最终回退：pid 也丢了（状态文件被覆盖），扫描孤儿进程
    orphan_pid = _find_orphan_playback_pid()
    if orphan_pid:
        # 修复状态：把 pid 写回去，避免下次再走这条路径
        if state.get("bvs"):
            state["running"] = True
            state["pid"] = orphan_pid
            _save_manual_playback(state)
            return _MANUAL_PLAYBACK_ID, state.get("tasks", [])

    return None


def _playback_log_path(key: str) -> str:
    if key == _MANUAL_PLAYBACK_ID:
        return os.path.join(DATA_DIR, "logs", "playback_manual.log")
    return os.path.join(DATA_DIR, "logs", f"playback_{key}.log")


def _update_progress_from_log(tasks: list[dict], key: str) -> list[dict]:
    """从刷播日志解析每个 BV 的已完成次数，更新 tasks 的 completed。只解析最近一次启动之后的日志。"""
    log_path = _playback_log_path(key)
    if not os.path.isfile(log_path) or not tasks:
        return tasks
    try:
        progress = {}
        with open(log_path, encoding="utf-8", errors="ignore") as f:
            content = f.read()
        # 只保留最近一次 "=== 启动" 之后的日志，避免把上次刷播的进度算进来
        marker = "=== 启动 "
        idx = content.rfind(marker)
        if idx != -1:
            content = content[idx:]
        for line in content.splitlines():
            m = re.search(r"视频:\s*(BV\w+)\s+\((\d+)/(\d+)\)", line)
            if m:
                bv = m.group(1)
                done = int(m.group(2))
                if done > progress.get(bv, 0):
                    progress[bv] = done
        for t in tasks:
            bv = t.get("bv", "")
            if bv in progress:
                t["completed"] = progress[bv]
                if t["completed"] >= t.get("target", 0):
                    t["status"] = "done"
                elif t.get("status") != "done":
                    t["status"] = "running"
    except Exception:
        pass
    return tasks


def _load_playback_tasks() -> dict:
    if not os.path.isfile(_PLAYBACK_TASKS_PATH):
        return {}
    try:
        with open(_PLAYBACK_TASKS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_playback_tasks(tasks: dict):
    os.makedirs(os.path.dirname(_PLAYBACK_TASKS_PATH), exist_ok=True)
    with open(_PLAYBACK_TASKS_PATH, "w", encoding="utf-8") as f:
        json.dump(tasks, f, indent=2, ensure_ascii=False)


@app.route("/api/side-postings/playback/<activity_id>", methods=["GET", "POST"])
def api_playback_tasks(activity_id):
    tasks = _load_playback_tasks()
    if request.method == "GET":
        return jsonify(tasks.get(activity_id, {"tasks": [], "running": False, "last_started": None}))
    data = request.get_json(force=True) or {}
    entry = tasks.setdefault(activity_id, {"tasks": [], "running": False, "last_started": None})
    if "tasks" in data:
        entry["tasks"] = data["tasks"]
    if "running" in data:
        entry["running"] = data["running"]
    _save_playback_tasks(tasks)
    return jsonify({"ok": True})


@app.route("/api/side-postings/playback/<activity_id>/start", methods=["POST"])
def api_playback_start(activity_id):
    tasks = _load_playback_tasks()
    entry = tasks.get(activity_id)
    if not entry or not entry.get("tasks"):
        return jsonify({"ok": False, "error": "请先配置刷播任务"}), 400
    if entry.get("running"):
        return jsonify({"ok": False, "error": "刷播任务已在运行"}), 400

    data = request.get_json(force=True) or {}
    device = data.get("device") or _DEFAULT_ADB_DEVICE

    pending = [t for t in entry["tasks"] if t.get("status") != "done" or (t.get("completed", 0) < t.get("target", 0))]
    if not pending:
        return jsonify({"ok": False, "error": "没有待刷播的视频"}), 400

    urls_parts = []
    for t in pending:
        remaining = t.get("target", 0) - t.get("completed", 0)
        if remaining > 0:
            urls_parts.append(f"{t['bv']}:{remaining}")

    urls_str = ",".join(urls_parts)
    _project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    _playback_script = os.path.join(_project_root, "scripts", "bilibili_play.py")
    if not os.path.isfile(_playback_script):
        return jsonify({"ok": False, "error": f"刷播程序不存在: {_playback_script}"}), 500

    cmd = [
        sys.executable, "-u", _playback_script,
        "--urls", urls_str,
        "--mode", "round-robin",
        "--device", device,
    ]

    play_min = data.get("play_min") or 0
    base_rest = data.get("base_rest") or 0
    try:
        play_min = int(play_min)
    except (TypeError, ValueError):
        play_min = 0
    try:
        base_rest = int(base_rest)
    except (TypeError, ValueError):
        base_rest = 0
    if play_min > 0:
        cmd += ["--play-min", str(play_min)]
    if base_rest > 0:
        cmd += ["--base-rest", str(base_rest)]

    for t in entry["tasks"]:
        if t["bv"] in [p["bv"] for p in pending]:
            t["status"] = "running"

    entry["running"] = True
    entry["last_started"] = datetime.now().isoformat()
    _save_playback_tasks(tasks)

    log_dir = os.path.join(DATA_DIR, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_file = open(os.path.join(log_dir, f"playback_{activity_id}.log"), "a", encoding="utf-8")
    log_file.write(f"\n=== 启动 {datetime.now().isoformat()} ===\n")

    try:
        proc = subprocess.Popen(cmd, stdout=log_file, stderr=subprocess.STDOUT, text=True)
        _playback_processes[activity_id] = proc
        entry["pid"] = proc.pid
        _save_playback_tasks(tasks)
        logger.info(f"刷播启动 activity={activity_id} pid={proc.pid} cmd={' '.join(cmd)}")
    except Exception as e:
        log_file.close()
        entry["running"] = False
        for t in entry["tasks"]:
            if t.get("status") == "running":
                t["status"] = "pending"
        _save_playback_tasks(tasks)
        return jsonify({"ok": False, "error": f"启动失败: {e}"}), 500

    return jsonify({"ok": True, "bv_count": len(pending), "urls": urls_str})


@app.route("/api/side-postings/playback/<activity_id>/stop", methods=["POST"])
def api_playback_stop(activity_id):
    proc = _playback_processes.pop(activity_id, None)
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    # 如果内存中没找到进程，尝试杀孤儿进程
    if not proc or proc.poll() is not None:
        orphan_pid = _find_orphan_playback_pid()
        if orphan_pid:
            try:
                os.kill(orphan_pid, 15)
            except ProcessLookupError:
                pass
    tasks = _load_playback_tasks()
    entry = tasks.get(activity_id)
    if entry:
        entry["running"] = False
        entry["pid"] = None
        for t in entry.get("tasks", []):
            if t.get("status") == "running":
                t["status"] = "stopped"
        _save_playback_tasks(tasks)
    return jsonify({"ok": True})


@app.route("/api/side-postings/playback/<activity_id>/status")
def api_playback_status(activity_id):
    proc = _playback_processes.get(activity_id)
    running = proc is not None and proc.poll() is None
    if not running:
        saved = _load_playback_tasks()
        entry = saved.get(activity_id, {})
        running = entry.get("running") and _pid_alive(entry.get("pid"))
    tasks = _load_playback_tasks()
    entry = tasks.get(activity_id, {"tasks": []})
    if entry.get("running") != running:
        entry["running"] = running
        if not running:
            entry["pid"] = None
        _save_playback_tasks(tasks)
    task_list = []
    for t in entry.get("tasks", []):
        bv = t.get("bv", "")
        target = t.get("target", 0)
        completed = t.get("completed", 0)
        status = t.get("status", "pending")
        task_list.append({"bv": bv, "target": target, "completed": completed, "status": status})
    task_list = _update_progress_from_log(task_list, activity_id)
    return jsonify({"running": running, "tasks": task_list, "last_started": entry.get("last_started")})


@app.route("/api/side-postings/playback/<activity_id>/log")
def api_playback_log(activity_id):
    log_path = os.path.join(DATA_DIR, "logs", f"playback_{activity_id}.log")
    if not os.path.isfile(log_path):
        return jsonify({"lines": []})
    try:
        with open(log_path, encoding="utf-8") as f:
            all_lines = f.readlines()
        return jsonify({"lines": all_lines[-100:]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── API: Manual Playback (手动刷播) ─────────────────────────────────

_MANUAL_PLAYBACK_ID = "__manual__"
_MANUAL_PLAYBACK_PATH = os.path.join(DATA_DIR, "manual_playback.json")
_manual_playback_state: dict = {"running": False, "bvs": [], "target": 30, "device": "", "tasks": [], "last_started": None}


def _adb_exec(args: list[str]) -> str:
    """执行 adb 命令，返回合并输出。"""
    try:
        r = subprocess.run(["adb"] + args, capture_output=True, text=True, timeout=30)
        return (r.stdout or "") + (r.stderr or "")
    except FileNotFoundError:
        return "未找到 adb 命令"
    except Exception as e:
        return str(e)


def _adb_exec_with_status(args: list[str]) -> tuple[int, str]:
    """执行 adb 命令并保留退出码，便于展示低版本设备的真实错误。"""
    try:
        r = subprocess.run(["adb"] + args, capture_output=True, text=True, timeout=30)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except FileNotFoundError:
        return 127, "未找到 adb 命令"
    except subprocess.TimeoutExpired:
        return 124, "adb 命令超时（30秒）"
    except Exception as e:
        return 1, str(e)


def _usb_device_ipv4(serial: str) -> str:
    """从 USB 设备自身查询当前 WLAN IPv4，避免使用页面中可能过期的 IP。"""
    # Android 常见输出：default via ... src 192.168.x.x；优先取路由实际源地址。
    for args in (["-s", serial, "shell", "ip", "route"],
                 ["-s", serial, "shell", "ip", "-4", "addr", "show"]):
        return_code, output = _adb_exec_with_status(args)
        if return_code != 0:
            continue
        candidates = re.findall(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3})(?![\d.])", output)
        for candidate in candidates:
            if candidate.startswith(("127.", "169.254.")):
                continue
            if args[-1] == "route" and "src " in output:
                src_match = re.search(r"\bsrc\s+((?:\d{1,3}\.){3}\d{1,3})", output)
                if src_match:
                    candidate = src_match.group(1)
            return candidate
    return ""


def _convert_wire_port_to_5555(device: str, wire_port: str) -> tuple[str, str]:
    """将无线调试随机端口转换为固定 5555 端口。

    流程：adb connect IP:port → adb -s IP:port tcpip 5555 → adb connect IP:5555
    返回 (目标设备, 错误信息)
    """
    ip = device.split(":")[0].strip()
    if not ip:
        return "", "设备 IP 无效"
    if not wire_port or not wire_port.isdigit():
        return "", "无线调试端口无效"

    random_addr = f"{ip}:{wire_port}"
    fixed_addr = f"{ip}:5555"

    out = _adb_exec(["connect", random_addr])
    logger.info(f"adb connect {random_addr}: {out.strip()}")
    if "connected" not in out.lower() and "failed" in out.lower():
        return "", f"连接 {random_addr} 失败: {out.strip()}"

    out = _adb_exec(["-s", random_addr, "tcpip", "5555"])
    logger.info(f"adb -s {random_addr} tcpip 5555: {out.strip()}")
    time.sleep(3)

    out = _adb_exec(["connect", fixed_addr])
    logger.info(f"adb connect {fixed_addr}: {out.strip()}")
    return fixed_addr, ""


def _convert_usb_to_5555(ip: str, serial: str = "") -> tuple[str, str, str]:
    """通过 USB 设备执行 adb tcpip 5555，再连接到 IP:5555。"""
    ip = (ip or "").strip()

    devices_output = _adb_exec(["devices"])
    usb_devices = []
    for line in devices_output.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device" and ":" not in parts[0]:
            usb_devices.append(parts[0])
    serial = serial.strip() or (usb_devices[0] if usb_devices else "")
    if not serial:
        return "", "", "未发现可用 USB 设备，请检查数据线和 USB 调试授权"
    if serial not in usb_devices:
        return "", serial, f"USB 设备 {serial} 不在 adb devices 列表中"

    detected_ip = _usb_device_ipv4(serial)
    if detected_ip:
        logger.info(f"USB 设备 IP 查询成功: serial={serial} ip={detected_ip}")
        ip = detected_ip
    if not ip:
        return "", serial, f"无法从 USB 设备 {serial} 查询 IPv4，请确认手机已连接 Wi-Fi"

    fixed_addr = f"{ip}:5555"
    return_code, out = _adb_exec_with_status(["-s", serial, "tcpip", "5555"])
    logger.info(f"adb -s {serial} tcpip 5555: {out.strip()}")
    if return_code != 0:
        detail = out.strip() or f"adb 退出码={return_code}（无额外输出）"
        return "", serial, f"USB 设备切换 TCP/IP 失败: {detail}"
    # tcpip 会重启手机端 adbd，旧的客户端会话可能短暂残留为 offline。
    # 清掉旧会话后重试，并以 adb devices 的 device 状态作为唯一成功标准。
    time.sleep(3)
    _adb_exec(["disconnect", fixed_addr])
    attempts = []
    for attempt in range(1, 4):
        return_code, out = _adb_exec_with_status(["connect", fixed_addr])
        current_status = next(
            (
                item.get("status") for item in _adb_list_devices()
                if item.get("id") == fixed_addr
            ),
            "未发现",
        )
        detail = out.strip().replace("\n", " ")[:160]
        attempts.append(f"第{attempt}次 status={current_status} {detail}")
        logger.info(f"adb connect {fixed_addr}: {attempts[-1]}")
        if return_code == 0 and current_status == "device":
            return fixed_addr, serial, ""
        if attempt < 3:
            time.sleep(2)
    return "", serial, f"已执行 tcpip 5555，但连接 {fixed_addr} 失败: {' | '.join(attempts)}"


def _load_manual_playback() -> dict:
    if os.path.isfile(_MANUAL_PLAYBACK_PATH):
        try:
            with open(_MANUAL_PLAYBACK_PATH, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return _manual_playback_state


def _save_manual_playback(state: dict):
    os.makedirs(os.path.dirname(_MANUAL_PLAYBACK_PATH), exist_ok=True)
    with open(_MANUAL_PLAYBACK_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


@app.route("/api/manual-playback/status")
def api_manual_playback_status():
    running_info = _any_running_playback()
    running = running_info is not None
    state = _load_manual_playback()
    device = state.get("device", "")
    online = False
    level = None
    charging = False
    if device:
        online = _adb_device_online(device)
        level = _pb_device_status.get("level")
        charging = _pb_device_status.get("charging", False)

    if running_info:
        key, tasks = running_info
        tasks = _update_progress_from_log(list(tasks), key)
        last_started = state.get("last_started")
        if key != _MANUAL_PLAYBACK_ID:
            saved = _load_playback_tasks()
            entry = saved.get(key, {})
            last_started = entry.get("last_started")
        return jsonify({
            "running": True,
            "source_key": key,
            "is_manual": key == _MANUAL_PLAYBACK_ID,
            "bvs": state.get("bvs", []),
            "target": state.get("target", 30),
            "device": device,
            "device_online": online,
            "battery_level": level,
            "battery_charging": charging,
            "tasks": tasks,
            "last_started": last_started,
            "initial_views": state.get("initial_views", {}),
        })

    return jsonify({
        "running": False,
        "source_key": None,
        "is_manual": True,
        "bvs": state.get("bvs", []),
        "target": state.get("target", 30),
        "device": device,
        "device_online": online,
        "battery_level": level,
        "battery_charging": charging,
        "tasks": state.get("tasks", []),
        "last_started": state.get("last_started"),
        "initial_views": state.get("initial_views", {}),
    })


@app.route("/api/manual-playback/views")
def api_manual_playback_views():
    """查询当前播放次数（手动触发，避免频繁调用限流）"""
    state = _load_manual_playback()
    bvs = state.get("bvs", [])
    if not bvs:
        return jsonify({"views": {}})
    views = _get_bilibili_view_counts(bvs)
    _log_view_count("info", f"[B站播放量] api_manual_playback_views 请求 {len(bvs)} 条 成功 {len(views)} 条 失败 {len(bvs) - len(views)} 条")
    return jsonify({"views": views})


@app.route("/api/manual-playback/start", methods=["POST"])
def api_manual_playback_start():
    if _any_running_playback():
        return jsonify({"ok": False, "error": "已有刷播任务在运行，请先停止"}), 400

    data = request.get_json(force=True) or {}
    bvs = data.get("bvs", [])
    target = int(data.get("target") or 30)
    device = (data.get("device") or "").strip()
    wire_port = (data.get("wire_port") or "").strip()

    bvs = [b.strip() for b in bvs if b.strip()]
    if not bvs:
        return jsonify({"ok": False, "error": "请填写至少一个 BV 码"}), 400

    if not device:
        device = _DEFAULT_ADB_DEVICE

    tagged_devices = _homebase_playback_devices()
    if tagged_devices is None:
        return jsonify({"ok": False, "error": "无法读取 5100 设备标签，请稍后重试"}), 503
    host = device.split(":", 1)[0]
    tag_device = f"{host}:5555" if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", host) else device
    if tag_device not in tagged_devices:
        return jsonify({"ok": False, "error": "该设备没有刷播标签，请在 5100 设备池设置"}), 400

    # 解析最终设备地址
    final_device = device
    if wire_port:
        # 显式填写了无线调试端口，优先使用：连接随机端口 → tcpip 5555
        final_device, err = _convert_wire_port_to_5555(device, wire_port)
        if err:
            return jsonify({"ok": False, "error": err}), 400
    elif ":" in device:
        ip, port = device.rsplit(":", 1)
        if port == "5555":
            # 已是固定端口，直接尝试连接
            out = _adb_exec(["connect", device])
            logger.info(f"adb connect {device}: {out.strip()}")
        else:
            # IP:随机端口，自动转为 5555
            final_device, err = _convert_wire_port_to_5555(device, str(port))
            if err:
                return jsonify({"ok": False, "error": err}), 400
    else:
        # 无冒号：纯 IP 或串号。纯 IP 视为固定端口，串号直接使用
        if device.replace(".", "").isdigit():
            final_device = f"{device}:5555"
            out = _adb_exec(["connect", final_device])
            logger.info(f"adb connect {final_device}: {out.strip()}")

    urls_parts = [f"{bv}:{target}" for bv in bvs]
    urls_str = ",".join(urls_parts)

    _project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    _playback_script = os.path.join(_project_root, "scripts", "bilibili_play.py")
    if not os.path.isfile(_playback_script):
        return jsonify({"ok": False, "error": f"刷播程序不存在: {_playback_script}"}), 500

    cmd = [
        sys.executable, "-u", _playback_script,
        "--urls", urls_str,
        "--mode", "round-robin",
        "--device", final_device,
    ]
    if data.get("debug"):
        cmd.append("--debug")

    play_min = data.get("play_min") or 0
    base_rest = data.get("base_rest") or 0
    try:
        play_min = int(play_min)
    except (TypeError, ValueError):
        play_min = 0
    try:
        base_rest = int(base_rest)
    except (TypeError, ValueError):
        base_rest = 0
    if play_min > 0:
        cmd += ["--play-min", str(play_min)]
    if base_rest > 0:
        cmd += ["--base-rest", str(base_rest)]

    state = _load_manual_playback()
    state["bvs"] = bvs
    state["target"] = target
    state["device"] = final_device
    state["tasks"] = [{"bv": bv, "target": target, "completed": 0, "status": "pending"} for bv in bvs]
    state["running"] = True
    state["last_started"] = datetime.now().isoformat()
    # 记录刷播前的播放次数
    try:
        state["initial_views"] = _get_bilibili_view_counts(bvs)
        _log_view_count("info", f"[B站播放量] api_manual_playback_start 记录 initial_views 请求 {len(bvs)} 条 成功 {len(state['initial_views'])} 条 失败 {len(bvs) - len(state['initial_views'])} 条")
    except Exception as e:
        state["initial_views"] = {}
        _log_view_count("error", f"[B站播放量] api_manual_playback_start 记录 initial_views 异常 type={type(e).__name__} error={e}")
    _save_manual_playback(state)

    log_dir = os.path.join(DATA_DIR, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_file = open(os.path.join(log_dir, "playback_manual.log"), "a", encoding="utf-8")
    log_file.write(f"\n=== 启动 {datetime.now().isoformat()} ===\n")

    try:
        proc = subprocess.Popen(cmd, stdout=log_file, stderr=subprocess.STDOUT, text=True)
        _playback_processes[_MANUAL_PLAYBACK_ID] = proc
        state["pid"] = proc.pid
        _save_manual_playback(state)
        logger.info(f"手动刷播启动 device={final_device} pid={proc.pid} cmd={' '.join(cmd)}")
    except Exception as e:
        log_file.close()
        state["running"] = False
        _save_manual_playback(state)
        return jsonify({"ok": False, "error": f"启动失败: {e}"}), 500

    return jsonify({"ok": True, "device": final_device, "bv_count": len(bvs), "urls": urls_str})


@app.route("/api/manual-playback/stop", methods=["POST"])
def api_manual_playback_stop():
    stopped = []
    for key, proc in list(_playback_processes.items()):
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
            stopped.append(key)

    # 如果内存中没找到进程，尝试杀孤儿进程
    if not stopped:
        orphan_pid = _find_orphan_playback_pid()
        if orphan_pid:
            try:
                os.kill(orphan_pid, 15)  # SIGTERM
                stopped.append(_MANUAL_PLAYBACK_ID)
            except ProcessLookupError:
                pass

    state = _load_manual_playback()
    state["running"] = False
    state["pid"] = None
    for t in state.get("tasks", []):
        if t.get("status") == "running":
            t["status"] = "stopped"
    _save_manual_playback(state)
    return jsonify({"ok": True, "stopped": stopped})


@app.route("/api/manual-playback/log")
def api_manual_playback_log():
    log_path = os.path.join(DATA_DIR, "logs", "playback_manual.log")
    if not os.path.isfile(log_path):
        return jsonify({"lines": []})
    try:
        with open(log_path, encoding="utf-8") as f:
            all_lines = f.readlines()
        return jsonify({"lines": all_lines[-100:]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/manual-playback/connect", methods=["POST"])
def api_manual_playback_connect():
    """独立设备连接：填写无线调试随机端口，自动转为固定 5555 并建立 adb 连接。

    流程：adb connect IP:随机端口 → adb tcpip 5555 → adb connect IP:5555
    """
    data = request.get_json(force=True) or {}
    device = (data.get("device") or "").strip()
    wire_port = (data.get("wire_port") or "").strip()
    if not device:
        return jsonify({"ok": False, "error": "请填写设备地址"}), 400
    if not wire_port:
        return jsonify({"ok": False, "error": "请填写无线调试端口"}), 400

    final_device, err = _convert_wire_port_to_5555(device, wire_port)
    if err:
        return jsonify({"ok": False, "error": err}), 400

    # 保存设备，供断连监控与电量检测使用
    state = _load_manual_playback()
    state["device"] = final_device
    _save_manual_playback(state)
    logger.info(f"[刷播监控] 设备连接成功并保存: {final_device}")
    return jsonify({"ok": True, "device": final_device})


@app.route("/api/manual-playback/connect-usb", methods=["POST"])
def api_manual_playback_connect_usb():
    """通过 USB 将低版本 Android 设备切换为 TCP/IP 5555。"""
    data = request.get_json(force=True) or {}
    ip = (data.get("ip") or data.get("device") or "").strip()
    serial = (data.get("serial") or "").strip()
    final_device, selected_serial, err = _convert_usb_to_5555(ip, serial)
    if err:
        return jsonify({"ok": False, "error": err, "serial": selected_serial}), 400

    # 有线转换成功后立即登记 TCP 地址，避免等待页面刷新才进入队列设备配置。
    queue = _load_playback_queue()
    queue_devices = queue.setdefault("devices", [])
    if not any(isinstance(item, dict) and item.get("id") == final_device for item in queue_devices):
        queue_devices.append({"id": final_device, "enabled": True})
        _save_playback_queue(queue)
        _queue_manager_log(f"【USB转TCP入池】设备={final_device} | USB={selected_serial}")

    state = _load_manual_playback()
    state["device"] = final_device
    _save_manual_playback(state)
    logger.info(f"[刷播监控] USB 设备已转 TCP/IP 并保存: serial={selected_serial} device={final_device}")
    return jsonify({"ok": True, "device": final_device, "serial": selected_serial})


@app.route("/api/manual-playback/usb-devices")
def api_manual_playback_usb_devices():
    """读取 adb devices 中的 USB 设备，供有线转 TCP/IP 下拉框选择。"""
    output = _adb_exec(["devices"])
    if output.startswith("未找到 adb"):
        return jsonify({"ok": False, "error": output}), 500
    devices = []
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 2 and ":" not in parts[0]:
            devices.append({"serial": parts[0], "status": parts[1]})
    return jsonify({"ok": True, "devices": devices})


@app.route("/api/manual-playback/device-status")
def api_manual_playback_device_status():
    """返回当前刷播设备的连接与电量状态（由后台监控线程缓存）。"""
    return jsonify(dict(_pb_device_status))


# ── 刷播设备监控：断连检测 + 电量检测 + 飞书提醒 ─────────────────────

_GOLIVE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "..", "golive"))

_pb_device_status: dict = {"online": False, "level": None, "charging": False, "last_check": None}
_pb_monitor_state: dict = {"offline_notified": False}
_pb_battery_state: dict = {"low_notified": False, "high_notified": False}
_queue_battery_state: dict[str, dict] = {}
_pb_monitor_started = False

_PLAYBACK_MONITOR_INTERVAL = 1800   # 连接检查间隔（秒，30 分钟一次）
_PLAYBACK_BATTERY_INTERVAL = 1800   # 电量检测间隔（30 分钟）


def _send_feishu(content: str) -> bool:
    """复用 golive 的 feishu_utils 发送飞书通知。失败仅记录日志，不抛异常。"""
    try:
        sys.path.insert(0, _GOLIVE_DIR)
        from feishu_utils import send_feishu_notification as _send
        return _send(content)
    except Exception as e:
        logger.warning(f"[刷播监控] 飞书通知发送失败: {e}")
        return False


def _get_playback_device() -> str:
    """返回当前保存的刷播设备地址（IP:端口）。"""
    try:
        state = _load_manual_playback()
        return (state.get("device") or "").strip()
    except Exception:
        return ""


def _adb_device_online(device: str) -> bool:
    """检查设备是否处于 adb device 状态。"""
    try:
        r = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=15)
        for line in (r.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] == device and parts[1] == "device":
                return True
    except Exception:
        pass
    return False


def _adb_list_devices() -> list[dict]:
    """读取 adb devices，返回序列号和状态。"""
    try:
        r = subprocess.run(["adb", "devices"], capture_output=True, text=True, timeout=15)
        devices = []
        for line in (r.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0] != "List":
                devices.append({"id": parts[0], "status": parts[1]})
        return devices
    except Exception:
        return []


def _get_battery_info(device: str):
    """读取设备电量。返回 (level, charging)。失败返回 (None, False)。"""
    try:
        r = subprocess.run(
            ["adb", "-s", device, "shell", "dumpsys", "battery"],
            capture_output=True, text=True, timeout=15,
        )
        out = r.stdout or ""
        level = None
        status = None
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("level:"):
                level = int(line.split(":")[1].strip())
            elif line.startswith("status:"):
                status = int(line.split(":")[1].strip())
        # status: 1=unknown, 2=charging, 3=discharging, 4=not charging, 5=full
        charging = status in (2, 5)
        return level, charging
    except Exception:
        return None, False


def _get_device_resolution(device: str) -> str | None:
    """读取设备物理/覆盖分辨率，优先返回当前生效尺寸。"""
    try:
        r = subprocess.run(
            ["adb", "-s", device, "shell", "wm", "size"],
            capture_output=True, text=True, timeout=15,
        )
        matches = re.findall(r"(?:Override size|Physical size):\s*(\d+x\d+)", r.stdout or "")
        return matches[0] if matches else None
    except Exception:
        return None


def _playback_device_monitor_loop():
    """后台线程：每 30 秒检查刷播设备连接。断连时自动重连并飞书提醒。"""
    logger.info("[刷播监控] 设备连接监控线程已启动（每 30 分钟检查）")
    while True:
        try:
            device = _get_playback_device()
            if device:
                online = _adb_device_online(device)
                if online:
                    # 恢复连接，重置提醒状态
                    if _pb_monitor_state.get("offline_notified"):
                        logger.info(f"[刷播监控] 设备 {device} 已恢复连接")
                    _pb_monitor_state["offline_notified"] = False
                    _pb_device_status.update({"online": True, "last_check": datetime.now().isoformat()})
                else:
                    # 尝试自动重连（仅对 IP:端口 设备）
                    if ":" in device:
                        _adb_exec(["connect", device])
                        time.sleep(3)
                        online = _adb_device_online(device)
                    _pb_device_status.update({"online": online, "last_check": datetime.now().isoformat()})
                    if not online and not _pb_monitor_state.get("offline_notified"):
                        _send_feishu(f"【刷播监控】设备 {device} 连接断开且重连失败！请检查手机网络/无线调试设置。")
                        logger.warning(f"[刷播监控] 设备 {device} 断连，已发送飞书提醒")
                        _pb_monitor_state["offline_notified"] = True
        except Exception as e:
            logger.warning(f"[刷播监控] 连接检查异常（已捕获）: {e}")
        time.sleep(_PLAYBACK_MONITOR_INTERVAL)


def _playback_battery_loop():
    """后台线程：每 30 分钟检测手动和队列设备电量，按设备独立飞书提醒。"""
    logger.info("[刷播监控] 电量检测线程已启动（每 30 分钟）")
    time.sleep(60)  # 首次延迟，避开服务启动
    while True:
        try:
            queue = _load_playback_queue()
            devices = set(_queue_devices(queue))
            manual_device = _get_playback_device()
            if manual_device:
                devices.add(manual_device)
            queue_changed = False
            for device in sorted(devices):
                if not _adb_device_online(device):
                    continue
                level, charging = _get_battery_info(device)
                checked_at = datetime.now().isoformat()
                if device == manual_device:
                    _pb_device_status.update({
                        "level": level, "charging": charging, "last_check": checked_at,
                    })
                if level is None:
                    logger.warning(f"[刷播监控] 设备 {device} 电量读取失败")
                    continue

                # 队列设备的电量写回共享 JSON，其他设备/页面可看到最近一次读数。
                for item in queue.get("devices", []) or []:
                    if isinstance(item, dict) and item.get("id") == device:
                        if item.get("battery_level") != level or item.get("charging") != charging:
                            item.update({
                                "battery_level": level,
                                "charging": charging,
                                "last_checked_at": checked_at,
                            })
                            queue_changed = True
                        break

                state = _queue_battery_state.setdefault(
                    device, {"low_notified": False, "high_notified": False}
                )
                if level < 30 and not charging and not state.get("low_notified"):
                    _send_feishu(
                        f"【刷播监控】设备 {device} 电量过低：{level}%，当前未充电！请尽快充电。"
                    )
                    logger.info(f"[刷播监控] 电量过低提醒 device={device} level={level}%")
                    state["low_notified"] = True
                elif level >= 30 or charging:
                    state["low_notified"] = False
                if level > 80 and charging and not state.get("high_notified"):
                    _send_feishu(
                        f"【刷播监控】设备 {device} 电量已达 {level}%，仍处于充电状态，可拔掉充电器。"
                    )
                    logger.info(f"[刷播监控] 电量充足提醒 device={device} level={level}%")
                    state["high_notified"] = True
                elif level <= 80 or not charging:
                    state["high_notified"] = False
            if queue_changed:
                _save_playback_queue(queue)
        except Exception as e:
            logger.warning(f"[刷播监控] 电量检查异常（已捕获）: {e}")
        time.sleep(_PLAYBACK_BATTERY_INTERVAL)


def _start_playback_monitor_thread():
    """启动刷播设备监控后台线程（幂等，只启动一次）。"""
    global _pb_monitor_started
    if _pb_monitor_started:
        return
    _pb_monitor_started = True
    threading.Thread(target=_playback_device_monitor_loop, daemon=True).start()
    threading.Thread(target=_playback_battery_loop, daemon=True).start()


def _start_queue_monitor_threads():
    """启动刷播队列监控后台线程（幂等，只启动一次）。"""
    queue = _load_playback_queue()
    _start_playback_view_monitor_thread()
    if queue.get("auto_enabled"):
        _start_auto_play_thread()


# ── API: B站活动收益 ──────────────────────────────────────────────


def _earnings_session():
    import requests as _rq

    cookies = _load_golive_cookies()
    if not cookies.get("SESSDATA"):
        return None
    sess = _rq.Session()
    for k, v in cookies.items():
        sess.cookies.set(k, v)
    sess.headers.update({
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Referer": "https://pay.bilibili.com/",
        "Origin": "https://pay.bilibili.com",
    })
    return sess


def _fetch_earnings_records(sess, limit):
    """从「贝壳交易记录-转入」接口分页拉取收益记录。
    返回 (items, total)，items 为列表[{activity_name, amount, time}]。
    """
    import requests as _rq
    import datetime as _dt

    page_size = 20
    current_page = 1
    total_count = None
    items = []

    now = _dt.datetime.now()
    begin_time = "2020-01-01 00:00:00"
    end_time = now.strftime("%Y-%m-%d %H:%M:%S")

    while True:
        ts_ms = int(_dt.datetime.now().timestamp() * 1000)
        payload = {
            "currentPage": current_page,
            "pageSize": page_size,
            "traceId": ts_ms,
            "timestamp": ts_ms,
            "sdkVersion": "1.0.0",
            "beginTime": begin_time,
            "endTime": end_time,
        }
        resp = sess.post(
            "https://pay.bilibili.com/bk/brokerage/v2/listForRechargeRecord",
            json=payload,
            timeout=15,
        )
        body = resp.json()
        if body.get("code") != 0:
            raise RuntimeError(body.get("message", "B站接口返回错误"))
        data = body.get("data") or {}
        page = data.get("page") or {}
        total_count = page.get("totalCount", total_count)
        result = data.get("result") or []
        for r in result:
            try:
                brokerage = float(r.get("brokerage") or 0)
                create_time = int(r.get("createTime") or 0)
            except (TypeError, ValueError):
                continue
            items.append({
                "activity_name": r.get("productName", ""),
                "amount": int(round(brokerage * 100)),
                "time": int(create_time // 1000),
            })
        total_page = page.get("totalPage") or 1
        # 达到目标条数或没有更多数据则停止翻页
        if len(items) >= limit:
            break
        if not result or current_page >= total_page:
            break
        current_page += 1

    return items, total_count


# ── 收益缓存：首次全量 + 后续增量同步 ─────────────────────────────


_EARNINGS_CACHE_PATH = os.path.join(DATA_DIR, "earnings_cache.json")
_EARNINGS_BINDINGS_PATH = os.path.join(DATA_DIR, "earnings_bindings.json")
_EARNINGS_BINDINGS_LOCK = threading.RLock()
_EARNINGS_INCREMENTAL_MAX_PAGES = 200   # 单次增量最多翻 200 页（4000 条），防止异常死循环


def _earnings_bindings_load():
    try:
        with open(_EARNINGS_BINDINGS_PATH, encoding="utf-8") as f:
            bindings = json.load(f)
        if not isinstance(bindings, dict):
            raise ValueError("收益关联文件格式错误")
        return bindings
    except FileNotFoundError:
        return {}


def _attributed_earnings(records):
    _refresh_postings_data()
    with _EARNINGS_BINDINGS_LOCK:
        bindings = _earnings_bindings_load()
    return attribute_earnings(records, POSTINGS_DATA, bindings)


def _earnings_response(records):
    items, _, _ = _attributed_earnings(records)
    return {"ok": True, "total": len(items), "items": items,
            "activities": [{k: a.get(k, "") for k in ("id", "name", "deadline", "url")} for a in POSTINGS_DATA],
            "fetched_at": int(time.time())}


@app.route("/api/earnings/binding", methods=["POST"])
def api_earnings_binding():
    data = request.get_json(force=True) or {}
    earning_id = data.get("earning_id")
    activity_id = str(data.get("activity_id") or "")
    if not isinstance(earning_id, str) or "activity_id" not in data:
        return jsonify({"ok": False, "error": "缺少收益或活动编号"}), 400
    _refresh_postings_data()
    if activity_id and not any(str(a["id"]) == activity_id for a in POSTINGS_DATA):
        return jsonify({"ok": False, "error": "活动不存在"}), 404
    record = next((r for r in _earnings_cache_load() if record_id(r) == earning_id), None)
    if record is None:
        return jsonify({"ok": False, "error": "收益记录不存在，请刷新收益"}), 404
    with _EARNINGS_BINDINGS_LOCK:
        bindings = _earnings_bindings_load()
        bindings[earning_id] = activity_id
        os.makedirs(os.path.dirname(_EARNINGS_BINDINGS_PATH), exist_ok=True)
        tmp_path = _EARNINGS_BINDINGS_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(bindings, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, _EARNINGS_BINDINGS_PATH)
    items, _, _ = attribute_earnings([record], POSTINGS_DATA, bindings)
    return jsonify({"ok": True, "item": items[0]})


def _earnings_cache_load():
    """读取收益缓存文件；不存在或解析失败返回空列表。"""
    try:
        with open(_EARNINGS_CACHE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return data
    except (OSError, ValueError):
        pass
    return []


def _earnings_cache_save(records):
    """原子写回缓存文件：先写临时文件再 os.replace，避免写坏。"""
    os.makedirs(os.path.dirname(_EARNINGS_CACHE_PATH), exist_ok=True)
    tmp_path = _EARNINGS_CACHE_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False)
    os.replace(tmp_path, _EARNINGS_CACHE_PATH)


def _record_to_cache_entry(r):
    """把接口 result 单条记录转为缓存条目结构。"""
    brokerage = float(r.get("brokerage") or 0)
    create_time = int(r.get("createTime") or 0)
    return {
        "orderNo": r.get("orderNo", ""),
        "activity_name": r.get("productName", ""),
        "amount": int(round(brokerage * 100)),
        "time": int(create_time // 1000),
        "brokerage": brokerage,
        "createTime": create_time,
        "ctime": r.get("ctime", ""),
        "customerName": r.get("customerName", ""),
    }


def _entry_is_empty(entry):
    """判断是否为完全为空的脏条目（接口末尾可能返回占位记录）。"""
    return (
        not entry.get("orderNo")
        and not entry.get("activity_name")
        and not entry.get("amount")
        and not entry.get("time")
    )


def _earnings_merge(cache, new_records):
    """把新记录按 orderNo 去重合并进缓存，保持按 time 降序。
    已有 orderNo 的条目以新数据覆盖（字段更新）。返回合并后的新列表。
    """
    by_no = {}
    for rec in cache:
        no = rec.get("orderNo") or ""
        if no:
            by_no[no] = rec
    # 无 orderNo 的已存在记录
    no_no_records = [rec for rec in cache if not (rec.get("orderNo") or "")]

    for rec in new_records:
        no = rec.get("orderNo") or ""
        if no:
            by_no[no] = rec
        else:
            # 无 orderNo：按 (time, amount, activity_name) 判重，避免与已有无 orderNo 记录重复
            key = (rec.get("time"), rec.get("amount"), rec.get("activity_name"))
            if not any(
                (x.get("time"), x.get("amount"), x.get("activity_name")) == key
                for x in no_no_records
            ):
                no_no_records.append(rec)

    merged = list(by_no.values()) + no_no_records
    merged.sort(key=lambda x: (x.get("time") or 0), reverse=True)
    return merged


def _earnings_full_sync(sess):
    """首次全量同步：翻页拉取全部原始记录，写入缓存。返回 (merged_cache, total_count)。"""
    import datetime as _dt

    page_size = 20
    current_page = 1
    total_count = None
    raw_records = []

    now = _dt.datetime.now()
    begin_time = "2020-01-01 00:00:00"
    end_time = now.strftime("%Y-%m-%d %H:%M:%S")

    while True:
        ts_ms = int(_dt.datetime.now().timestamp() * 1000)
        payload = {
            "currentPage": current_page,
            "pageSize": page_size,
            "traceId": ts_ms,
            "timestamp": ts_ms,
            "sdkVersion": "1.0.0",
            "beginTime": begin_time,
            "endTime": end_time,
        }
        resp = sess.post(
            "https://pay.bilibili.com/bk/brokerage/v2/listForRechargeRecord",
            json=payload,
            timeout=15,
        )
        body = resp.json()
        if body.get("code") != 0:
            raise RuntimeError(body.get("message", "B站接口返回错误"))
        data = body.get("data") or {}
        page = data.get("page") or {}
        total_count = page.get("totalCount", total_count)
        result = data.get("result") or []
        raw_records.extend(result)
        total_page = page.get("totalPage") or 1
        if not result or current_page >= total_page or len(raw_records) >= (total_count or 0):
            break
        current_page += 1

    cache = []
    for r in raw_records:
        entry = _record_to_cache_entry(r)
        # 跳过完全为空的脏记录（如接口末尾的占位条目）
        if _entry_is_empty(entry):
            continue
        cache.append(entry)
    cache = _earnings_merge([], cache)
    _earnings_cache_save(cache)
    return cache, total_count


def _earnings_incremental_sync(sess, cache):
    """后续增量同步：翻页直到出现与缓存重复的记录，合并新记录。
    返回 (merged_cache, total_count)。
    """
    import datetime as _dt

    cache_by_no = {rec.get("orderNo"): rec for rec in cache if rec.get("orderNo")}
    merged = list(cache)
    page_size = 20
    current_page = 1
    total_count = None

    now = _dt.datetime.now()
    begin_time = "2020-01-01 00:00:00"
    end_time = now.strftime("%Y-%m-%d %H:%M:%S")

    while current_page <= _EARNINGS_INCREMENTAL_MAX_PAGES:
        ts_ms = int(_dt.datetime.now().timestamp() * 1000)
        payload = {
            "currentPage": current_page,
            "pageSize": page_size,
            "traceId": ts_ms,
            "timestamp": ts_ms,
            "sdkVersion": "1.0.0",
            "beginTime": begin_time,
            "endTime": end_time,
        }
        resp = sess.post(
            "https://pay.bilibili.com/bk/brokerage/v2/listForRechargeRecord",
            json=payload,
            timeout=15,
        )
        body = resp.json()
        if body.get("code") != 0:
            raise RuntimeError(body.get("message", "B站接口返回错误"))
        data = body.get("data") or {}
        page = data.get("page") or {}
        total_count = page.get("totalCount", total_count)
        result = data.get("result") or []

        # 本页所有条目（含重复，用于合并时字段覆盖）
        page_entries = []
        has_duplicate = False
        for r in result:
            entry = _record_to_cache_entry(r)
            if _entry_is_empty(entry):
                continue
            no = entry.get("orderNo") or ""
            if no and no in cache_by_no:
                has_duplicate = True
            if not no:
                # 无 orderNo：按 (time, amount, activity_name) 判重，避免重复插入
                key = (entry.get("time"), entry.get("amount"), entry.get("activity_name"))
                if any(
                    (x.get("time"), x.get("amount"), x.get("activity_name")) == key
                    for x in merged
                ):
                    continue
            page_entries.append(entry)

        # 合并本页条目（_earnings_merge 会按 orderNo 去重并以新数据覆盖）
        if page_entries:
            merged = _earnings_merge(merged, page_entries)

        # 出现重复 → 停止
        if has_duplicate:
            break
        # 本页为空或已是最后一页 → 停止
        total_page = page.get("totalPage") or 1
        if not result or current_page >= total_page:
            break
        current_page += 1

    _earnings_cache_save(merged)
    return merged, total_count


@app.route("/api/earnings/shell", methods=["GET", "POST"])
def api_earnings_shell():
    """
    拉取 B站活动收益明细（首次全量 + 后续增量同步）。
    请求体可选：{ "limit": 100, "full": true }
      - full=true 强制执行全量同步（重建缓存）
    返回：{ "ok": true, "total": 92, "items": [ {activity_name, amount, time}, ... ] }
    """
    import requests as _rq

    if request.method == "GET":
        return jsonify(_earnings_response(_earnings_cache_load()))

    sess = _earnings_session()
    if sess is None:
        return jsonify({"ok": False, "error": "未找到本地 B站登录凭证（golive/cookies.json）"}), 400

    data = request.get_json(force=True) or {}
    full = bool(data.get("full", False))
    try:
        cache = _earnings_cache_load()
        if full or not cache:
            items, total = _earnings_full_sync(sess)
        else:
            items, total = _earnings_incremental_sync(sess, cache)
    except _rq.RequestException as e:
        return jsonify({"ok": False, "error": f"网络请求失败: {e}"}), 500
    except Exception as e:
        return jsonify({"ok": False, "error": f"解析失败: {e}"}), 500

    # 返回结构不变：items=完整缓存列表，total=len(items)
    return jsonify(_earnings_response(items))



# ── Download Background Runner ──────────────────────────────────────


def _run_download_task(
    task_id: str,
    url: str,
    cred: Credential,
    output_dir: str,
    pages: list[int],
    quality: int | None,
    remove_watermark: bool,
    watermark_position: str = "bottom-right",
):
    """Run download in a background thread."""
    task = _download_tasks.get(task_id)
    if not task:
        return

    ffmpeg_path = find_ffmpeg()
    downloader = BiliDownloader(
        output_dir=output_dir,
        credential=cred,
        ffmpeg_path=ffmpeg_path,
        remove_watermark=remove_watermark,
        watermark_position=watermark_position,
    )

    task["status"] = "downloading"
    start_time = time.time()
    last_progress = 0
    last_time = start_time
    page_count = len(pages)
    page_index = [0]  # mutable counter for current page

    def on_progress(status):
        nonlocal last_progress, last_time
        if task_id not in _download_tasks:
            downloader.cancel()
            return

        t = _download_tasks[task_id]
        if status["type"] == "progress":
            now = time.time()
            # Overall progress = (completed pages + current page progress) / total pages
            p = (page_index[0] + status["value"]) / page_count if page_count > 0 else status["value"]
            t["progress"] = p
            dt = now - last_time
            if dt > 0.5:
                dp = p - last_progress
                if dp > 0:
                    t["speed"] = int(dp * 1024 * 1024 / dt)
                if t.get("speed", 0) > 0:
                    remaining = (1 - p)
                    t["eta"] = int(remaining * (dt / dp)) if dp > 0 else 0
                last_progress = p
                last_time = now
        elif status["type"] == "status":
            t["message"] = status["message"]
        elif status["type"] == "page_complete":
            page_index[0] += 1
            t["completed_count"] = page_index[0]

    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            results = loop.run_until_complete(
                downloader.download(
                    url=url,
                    page_indices=pages,
                    quality=quality,
                    on_progress=on_progress,
                )
            )
        finally:
            loop.close()

        task["status"] = "done"
        task["progress"] = 1.0
        task["completed_at"] = datetime.now().isoformat()
        task["completed_count"] = len(results)
        if results:
            task["file_path"] = results[0]["file"]
        task["sub_tasks"] = results

        # Record to downloaded metadata
        for r in results:
            _add_downloaded_video(r["file"], r["title"], url, str(quality or ""))

    except DownloadError as e:
        task["status"] = "failed"
        task["error"] = str(e)
        task["completed_at"] = datetime.now().isoformat()
    except Exception as e:
        task["status"] = "failed"
        task["error"] = str(e)
        task["completed_at"] = datetime.now().isoformat()
        logger.error(f"下载任务 {task_id} 失败: {e}")


# ── Scheduler: 定时上传 ─────────────────────────────────────────────

_scheduler_started = False
_side_postings_ai_started = False
_shell_income_started = False
_UPLOAD_TIMEOUT_SECONDS = 10 * 60


_SHELL_INCOME_INTERVAL = 1800        # 每 30 分钟检查一次贝壳收益到账
_SHELL_INCOME_FIRST_DELAY = 10       # 服务启动后延迟 10s 再跑第一次，避免启动瞬间抢资源


def _shell_income_check_once():
    """执行一次贝壳收益到账检查（复用 scripts/check_shell_income.py 的 run_check）。
    任何异常仅打印日志，不抛出，不影响主服务。返回新增条数（无新增为 0）。
    """
    try:
        script_dir = os.path.join(os.path.dirname(__file__), "..", "..", "..", "scripts")
        sys.path.insert(0, os.path.abspath(script_dir))
        import check_shell_income as _m
        has_new, count, _reason = _m.run_check()
        return count if has_new else 0
    except Exception as e:
        logger.warning(f"[贝壳收益] 检查异常: {e}")
        return 0


def _shell_income_loop():
    """后台线程：每 30 分钟调用一次贝壳收益到账检查。
    线程内捕获所有异常，保证不会导致主服务崩溃。
    """
    global _shell_income_started
    logger.info("[贝壳收益] 定时检查线程已启动（每 30 分钟）")
    # 首次延迟，避开服务启动瞬间的资源竞争
    time.sleep(_SHELL_INCOME_FIRST_DELAY)
    while True:
        try:
            n = _shell_income_check_once()
            if n:
                logger.info(f"[贝壳收益] 新增 {n} 条到账，已发送飞书通知")
        except Exception as e:
            logger.warning(f"[贝壳收益] 定时检查异常（已捕获，不影响主服务）: {e}")
        time.sleep(_SHELL_INCOME_INTERVAL)


def _start_shell_income_thread():
    """启动贝壳收益定时检查后台线程（幂等，只启动一次）。"""
    global _shell_income_started
    if _shell_income_started:
        return
    _shell_income_started = True
    t = threading.Thread(target=_shell_income_loop, daemon=True)
    t.start()

# 截图清理计数器：每次循环加 1，满 120 次（约 1 小时，循环间隔 30 秒）执行一次清理
_scheduler_cleanup_counter = 0


def _cleanup_old_screenshots():
    """删除已上传超过 5 天的视频的截图缓存。"""
    try:
        segs = load_segments()
        now = datetime.now()
        cutoff = now - timedelta(days=5)
        cleaned_count = 0

        for s in segs:
            # 只处理已上传的 segment
            upload_result = s.get("upload_result")
            if not upload_result:
                continue
            uploaded_at_str = upload_result.get("uploaded_at")
            if not uploaded_at_str:
                continue

            try:
                uploaded_at = datetime.fromisoformat(uploaded_at_str)
            except (ValueError, TypeError):
                continue

            if uploaded_at >= cutoff:
                continue  # 未超过 5 天

            segment_id = s.get("id")
            if not segment_id:
                continue

            screenshot_dir = os.path.join(_SCREENSHOTS_DIR, segment_id)
            if not os.path.isdir(screenshot_dir):
                continue

            try:
                shutil.rmtree(screenshot_dir)
                _log_upload(f"[截图清理] 已删除 segment={segment_id} 的截图目录: {screenshot_dir}")
                logger.info(f"[截图清理] 已删除 segment={segment_id} 的截图目录: {screenshot_dir}")

                # 清理后更新 cover_path 为空
                if s.get("cover_path") and s["cover_path"].startswith(screenshot_dir):
                    s["cover_path"] = ""

                cleaned_count += 1
            except Exception as e:
                _log_upload(f"[截图清理] 删除异常 segment={segment_id}: {e}", level="error")
                logger.error(f"[截图清理] 删除异常 segment={segment_id}: {e}")

        if cleaned_count > 0:
            save_segments(segs)
            _log_upload(f"[截图清理] 本次清理了 {cleaned_count} 个视频的截图缓存")
            logger.info(f"[截图清理] 本次清理了 {cleaned_count} 个视频的截图缓存")
        else:
            logger.debug("[截图清理] 本次无需清理")

    except Exception as e:
        _log_upload(f"[截图清理] 清理过程异常: {e}", level="error")
        logger.error(f"[截图清理] 清理过程异常: {e}")


def _scheduler_loop():
    """Background thread: every 30s, check for segments with scheduled_at ≤ now and auto-upload.
    Also runs screenshot cleanup every ~120 iterations (≈1 hour).
    """
    global _scheduler_cleanup_counter
    _log_upload("[定时调度] 调度器已启动")
    logger.info("[定时] 调度器已启动")
    while True:
        try:
            segs = load_segments()
            now_dt = datetime.now()
            now = now_dt.isoformat(timespec="seconds")
            changed = False
            for s in segs:
                if s.get("status") == "uploading":
                    started_at = s.get("upload_started_at")
                    if not started_at:
                        # 兼容旧版本遗留的 uploading 状态，从本次发现时开始计时。
                        s["upload_started_at"] = now_dt.isoformat()
                        changed = True
                        started_at = s["upload_started_at"]
                        _log_upload(f"[定时调度] 发现旧上传状态，开始计时 segment={s['id']}")
                    if started_at:
                        try:
                            elapsed = (now_dt - datetime.fromisoformat(started_at)).total_seconds()
                        except (TypeError, ValueError):
                            elapsed = 0
                        if elapsed >= _UPLOAD_TIMEOUT_SECONDS:
                            s["status"] = "ready"
                            s["scheduled_at"] = None
                            s.pop("upload_started_at", None)
                            changed = True
                            _log_upload(
                                f"[定时调度] 上传超时，已重置 segment={s['id']} "
                                f"elapsed={int(elapsed)}s"
                            )
                            logger.warning(f"[定时] 上传超时，已重置 segment={s['id']}")
                            _send_feishu(
                                f"【VideoFlow 上传超时】\n"
                                f"视频：{s.get('full_name') or s.get('file_name', s['id'])}\n"
                                f"片段：{s['id']}\n"
                                f"已超过 10 分钟未完成，已自动重置为 ready，请重新上传。"
                            )
                            continue
                scheduled = s.get("scheduled_at")
                if s["status"] == "ready" and scheduled and scheduled <= now:
                    _log_upload(f"[定时调度] 触发上传 segment={s['id']} scheduled={scheduled}")
                    logger.info(f"[定时] 触发上传 segment={s['id']} scheduled={scheduled}")
                    _trigger_scheduled_upload(s["id"])

            if changed:
                save_segments(segs)

            # 截图清理：每循环 120 次（约 1 小时）执行一次
            _scheduler_cleanup_counter += 1
            if _scheduler_cleanup_counter >= 120:
                _scheduler_cleanup_counter = 0
                _cleanup_old_screenshots()

        except Exception as e:
            _log_upload(f"[定时调度] 调度器异常: {e}", level="error")
            logger.error(f"[定时] 调度器异常: {e}")
        time.sleep(30)


def _workbench_activity_sync_loop():
    """Run the daily activity refresh once after 06:00 local time."""
    # Preserve today's attempt across service restarts; do not silently rerun a
    # failed/partial/manual task just because the management process restarted.
    last_run_date = str(_load_workbench_state().get("biliac_started_at") or "")[:10]
    while True:
        try:
            _reconcile_biliac_state()
            now = datetime.now()
            today = now.date().isoformat()
            if now.hour >= 6 and last_run_date != today:
                if _start_biliac_agent_task(phase="analyze"):
                    last_run_date = today
                else:
                    logger.info("[工作台] Biliac Agent 正在运行，跳过本次每日刷新")
        except Exception as exc:
            logger.exception("[工作台] 每日活动刷新异常：{}", exc)
        time.sleep(60)


def _ensure_scheduled_upload_cover(segment: dict, segments: list[dict]) -> str:
    """Create the standard ten cover screenshots and select the first one."""
    selected = str(segment.get("cover_path") or "").strip()
    if selected and os.path.isfile(selected):
        return selected

    segment_id = str(segment.get("id") or "")
    video_path = str(segment.get("file_path") or "")
    if not segment_id or not video_path or not os.path.isfile(video_path):
        raise RuntimeError("视频文件不存在，无法生成默认封面")

    output_dir = os.path.join(_SCREENSHOTS_DIR, segment_id)
    _log_upload(f"[定时调度] segment={segment_id} 未选择封面，正在生成 10 张截图")
    screenshots = generate_screenshots(video_path, output_dir, count=10)
    cover_path = next((path for path in screenshots if os.path.isfile(path)), "")
    if not cover_path:
        raise RuntimeError("默认封面截图生成失败")

    segment["cover_path"] = cover_path
    save_segments(segments)
    _log_upload(f"[定时调度] segment={segment_id} 已自动选择第一张截图为封面: {cover_path}")
    logger.info(f"[定时] 已自动选择默认封面 segment={segment_id} cover={cover_path}")
    return cover_path


def _resolve_segment_title_affixes(seg: dict) -> tuple[str, str]:
    """Look up optional activity title prefix/suffix for a scheduled upload."""
    saved_status = _load_side_postings_status()
    act_id = str(seg.get("agent_activity_id") or "").strip()
    if act_id and isinstance(saved_status.get(act_id), dict):
        entry = saved_status[act_id]
        return (
            str(entry.get("title_prefix") or "").strip(),
            str(entry.get("title_suffix") or "").strip(),
        )
    topic_id = _number(seg.get("topic_id"))
    if topic_id:
        for entry in saved_status.values():
            if not isinstance(entry, dict) or entry.get("status") == "不参加":
                continue
            prefix = str(entry.get("title_prefix") or "").strip()
            suffix = str(entry.get("title_suffix") or "").strip()
            if not prefix and not suffix:
                continue
            if any(
                isinstance(t, dict) and _number(t.get("topic_id")) == topic_id
                for t in (entry.get("plan") or [])
            ):
                return prefix, suffix
    return (
        str(seg.get("title_prefix") or "").strip(),
        str(seg.get("title_suffix") or "").strip(),
    )


def _trigger_scheduled_upload(segment_id: str):
    """Call api_upload logic for a scheduled segment (skip credential lookup, use golive cookies)."""
    segs = load_segments()
    seg = next((s for s in segs if s["id"] == segment_id), None)
    if not seg or seg["status"] != "ready":
        return

    golive_cookies = _load_golive_cookies()
    sessdata = golive_cookies.get("SESSDATA", "")
    bili_jct = golive_cookies.get("bili_jct", "")
    buvid3 = golive_cookies.get("buvid3", "")
    if not sessdata or not bili_jct:
        _log_upload(f"[定时调度] segment={segment_id} golive Cookie 缺失")
        logger.error(f"[定时] 无法上传 {segment_id}：golive Cookie 缺失")
        _notify_upload_failure(segment_id, "golive Cookie 缺失，请先登录 B站", "定时上传", seg, deduplicate=True)
        return

    file_path = seg["file_path"]
    if not os.path.isfile(file_path):
        seg["status"] = "ready"
        save_segments(segs)
        _log_upload(f"[定时调度] segment={segment_id} 文件不存在: {file_path}")
        logger.error(f"[定时] 文件不存在: {file_path}")
        _notify_upload_failure(segment_id, f"视频文件不存在: {file_path}", "定时上传", seg, deduplicate=True)
        return

    title_prefix, title_suffix = _resolve_segment_title_affixes(seg)
    title, title_source = resolve_upload_title(
        seg, title_prefix=title_prefix, title_suffix=title_suffix,
    )
    tags = seg.get("tags", [])
    if not tags:
        _log_upload(f"[定时调度] segment={segment_id} 标签为空")
        logger.error(f"[定时] 标签为空 segment={segment_id}")
        _notify_upload_failure(segment_id, "标签为空", "定时上传", seg, deduplicate=True)
        return

    try:
        _ensure_scheduled_upload_cover(seg, segs)
    except Exception as exc:
        _log_upload(f"[定时调度] segment={segment_id} 自动生成默认封面失败: {exc}", level="error")
        logger.error(f"[定时] 自动生成默认封面失败 segment={segment_id}: {exc}")
        _notify_upload_failure(segment_id, f"自动生成默认封面失败: {exc}", "定时上传", seg, deduplicate=True)
        return

    type_id = seg.get("type_id", 1008)
    topic_id = seg.get("topic_id")
    mission_id = seg.get("mission_id")
    if topic_id and not mission_id:
        mission_id = _resolve_topic_mission_id(topic_id, seg.get("topic_name") or "")
        if mission_id:
            seg["mission_id"] = mission_id
            save_segments(segs)
            _log_upload(
                f"[定时调度] segment={segment_id} 已补齐活动 mission_id={mission_id} topic_id={topic_id}"
            )
    upload_tid = type2_to_tid(type_id)

    cred = LocalCredential(sessdata=sessdata, bili_jct=bili_jct, buvid3=buvid3)
    seg["status"] = "uploading"
    seg["upload_started_at"] = datetime.now().isoformat()
    save_segments(segs)

    _log_upload(f"[定时调度] 开始上传 segment={segment_id} file={file_path} title={title} title_source={title_source} type_id={type_id} upload_tid={upload_tid} topic_id={topic_id} mission_id={mission_id}")

    try:
        _log_upload(f"[定时调度] segment={segment_id} 调用 B站 preupload / 分片上传 / 封面上传 / submit API")
        result = upload_video_sync(
            cred=cred,
            file_path=file_path,
            title=title,
            desc=title,
            tid=upload_tid,
            tags=tags,
            topic_id=topic_id,
            mission_id=mission_id,
            type_id=type_id,
            cover_path=seg.get("cover_path"),
            page_title=title,
        )
        seg["status"] = "uploaded"
        seg["scheduled_at"] = None
        seg.pop("upload_started_at", None)
        seg["upload_result"] = {
            "bvid": result.get("bvid", ""),
            "aid": result.get("aid", ""),
            "title": title,
            "uploaded_at": datetime.now().isoformat(),
        }
        save_segments(segs)
        bvid = seg["upload_result"]["bvid"]
        _log_upload(f"[定时调度] 成功 segment={segment_id} bvid={bvid} result={result}")
        logger.info(f"[定时] 上传成功 segment={segment_id} bvid={bvid}")
    except Exception as e:
        failed_segment = dict(seg)
        seg["status"] = "ready"
        seg["scheduled_at"] = None  # 清空定时，避免调度器无限重试
        seg.pop("upload_started_at", None)
        save_segments(segs)
        stack = traceback.format_exc()
        _log_upload(
            f"[定时调度] 失败 segment={segment_id}: {e}\n{stack}",
            level="error",
        )
        logger.opt(exception=e).error(f"[定时] 上传失败 segment={segment_id}: {e}")
        _notify_upload_failure(segment_id, str(e), "定时上传", failed_segment)


# ── Entry point ─────────────────────────────────────────────────────

def run(host: str = "127.0.0.1", port: int = 5001, debug: bool = True):
    global _scheduler_started, _side_postings_ai_started, _AUTO_TITLE_STARTED
    _install_manage_lifecycle_logging()
    logger.info(
        f"[管理后台] 启动 pid={os.getpid()} ppid={os.getppid()} host={host} port={port} debug={debug}"
    )
    # Flask debug 模式会先启动一个重载器父进程，再启动真正处理请求的子进程。
    # 后台线程只能在子进程中启动，否则父子进程都会启动刷播队列，导致同一批
    # BV 被重复拉起。生产运行（debug=False）则直接由当前进程启动。
    is_worker_process = not debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true"
    if is_worker_process and not _scheduler_started:
        _scheduler_started = True
        t = threading.Thread(target=_scheduler_loop, daemon=True)
        t.start()
    if is_worker_process and not _side_postings_ai_started:
        _side_postings_ai_started = True
        t = threading.Thread(target=_side_postings_ai_loop, daemon=True)
        t.start()
        threading.Thread(target=_workbench_activity_sync_loop, name="workbench-activity-sync", daemon=True).start()
    if is_worker_process and not _AUTO_TITLE_STARTED:
        _AUTO_TITLE_STARTED = True
        t = threading.Thread(target=_auto_title_suggestion_loop, daemon=True)
        t.start()
    if is_worker_process:
        # 贝壳收益到账定时检查：每 30 分钟一次（daemon 后台线程）
        _start_shell_income_thread()
        # 刷播设备监控：断连检测 + 电量检测 + 飞书提醒（daemon 后台线程）
        _start_playback_monitor_thread()
        # 刷播队列监控：播放量获取 + 自动刷播（daemon 后台线程）
        _start_queue_monitor_threads()
        # 启动后立即检查一次 128，避免等待队列监控首轮 60 秒扫描。
        threading.Thread(target=_startup_check_adb_devices, daemon=True).start()
    print(f"VideoFlow 管理系统: http://{host}:{port}")
    app.run(host=host, port=port, debug=debug)
