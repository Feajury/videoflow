"""Bilibili video upload engine.

Uses bilibili-api-python (bilibili_api) for upload and submission.
Keeps the Credential class and upload_video_sync() signature for backward compatibility.
"""

import asyncio
import json
import math
import os
import subprocess
import urllib.parse
from typing import Any, Optional

import httpx
from bilibili_api import Credential as BiliCredential
from bilibili_api import video_uploader
from bilibili_api.utils.picture import Picture
from bilibili_api.utils.network import Api

from loguru import logger


# ── Local Credential (backward-compatible wrapper) ──────────────────

class Credential:
    """Backward-compatible credential holder.

    Internally converted to bilibili_api.Credential when uploading.
    """

    def __init__(self, sessdata: str = "", bili_jct: str = "", buvid3: str = "", buvid4: str = ""):
        self.sessdata = sessdata
        self.bili_jct = bili_jct
        self.buvid3 = buvid3
        self.buvid4 = buvid4

    def get_cookies(self) -> dict:
        c: dict[str, str] = {}
        if self.sessdata:
            c["SESSDATA"] = urllib.parse.unquote(self.sessdata)
        if self.bili_jct:
            c["bili_jct"] = urllib.parse.unquote(self.bili_jct)
        if self.buvid3:
            c["buvid3"] = urllib.parse.unquote(self.buvid3)
        if self.buvid4:
            c["buvid4"] = urllib.parse.unquote(self.buvid4)
        c["opus-goback"] = "1"
        return c

    def to_bili_api(self) -> BiliCredential:
        """Convert to bilibili_api.Credential."""
        return BiliCredential(
            sessdata=self.sessdata or None,
            bili_jct=self.bili_jct or None,
            buvid3=self.buvid3 or None,
            buvid4=self.buvid4 or None,
        )


# ── B站创作类型列表 (from type2/list API) ────────────────────────
# 对应官方上传页面使用的分类体系，type_id 可直接用于投稿提交
# 数据来源：https://member.bilibili.com/x/vupre/web/archive/human/type2/list

# type_id → tid 映射（用于向后兼容的需要 tid 的场景）
_TYPE2_TO_TID = {
    1001: 181,  # 影视
    1002: 5,    # 娱乐
    1003: 3,    # 音乐
    1004: 129,  # 舞蹈
    1005: 1,    # 动画
    1006: 162,  # 绘画
    1007: 119,  # 鬼畜
    1008: 4,    # 游戏
    1009: 202,  # 资讯
    1010: 36,   # 知识
    1011: 201,  # 人工智能
    1012: 95,   # 科技数码
    1013: 223,  # 汽车
    1014: 155,  # 时尚美妆
    1015: 239,  # 家装房产
    1016: 250,  # 户外潮流
    1017: 164,  # 健身
    1018: 234,  # 体育运动
    1019: 161,  # 手工
    1020: 211,  # 美食
    1021: 85,   # 小剧场
    1022: 250,  # 旅游出行
    1023: 251,  # 三农
    1024: 217,  # 动物
    1025: 254,  # 亲子
    1026: 266,  # 健康
    1027: 267,  # 情感
    1029: 21,   # vlog
    1030: 160,  # 生活兴趣
    1031: 209,  # 生活经验
}
# No sub-categories for type2 (B站官方 type2/list 无子分区)


# B站创作类型列表（静态数据，对应 type2/list API 返回）
_TYPE2_LIST = [
    {"type_id": 1001, "name": "影视"},
    {"type_id": 1002, "name": "娱乐"},
    {"type_id": 1003, "name": "音乐"},
    {"type_id": 1004, "name": "舞蹈"},
    {"type_id": 1005, "name": "动画"},
    {"type_id": 1006, "name": "绘画"},
    {"type_id": 1007, "name": "鬼畜"},
    {"type_id": 1008, "name": "游戏"},
    {"type_id": 1009, "name": "资讯"},
    {"type_id": 1010, "name": "知识"},
    {"type_id": 1011, "name": "人工智能"},
    {"type_id": 1012, "name": "科技数码"},
    {"type_id": 1013, "name": "汽车"},
    {"type_id": 1014, "name": "时尚美妆"},
    {"type_id": 1015, "name": "家装房产"},
    {"type_id": 1016, "name": "户外潮流"},
    {"type_id": 1017, "name": "健身"},
    {"type_id": 1018, "name": "体育运动"},
    {"type_id": 1019, "name": "手工"},
    {"type_id": 1020, "name": "美食"},
    {"type_id": 1021, "name": "小剧场"},
    {"type_id": 1022, "name": "旅游出行"},
    {"type_id": 1023, "name": "三农"},
    {"type_id": 1024, "name": "动物"},
    {"type_id": 1025, "name": "亲子"},
    {"type_id": 1026, "name": "健康"},
    {"type_id": 1027, "name": "情感"},
    {"type_id": 1029, "name": "vlog"},
    {"type_id": 1030, "name": "生活兴趣"},
    {"type_id": 1031, "name": "生活经验"},
]


def get_type2_list() -> list[dict]:
    """Return the type2 category list (flat)."""
    return _TYPE2_LIST


def get_zone_tree() -> list[dict]:
    """Return zone tree with type2 categories (flat, no sub-categories).
    
    Matches B站官方 type2/list API.
    """
    return [{"type_id": t["type_id"], "name": t["name"]} for t in _TYPE2_LIST]


def type2_to_tid(type_id: int) -> int:
    """Convert type2 type_id to traditional tid (fallback for backward compatibility)."""
    # 先查精确映射，如果找不到则查父级 type_id（去掉最后一位）
    tid = _TYPE2_TO_TID.get(type_id)
    if tid is not None:
        return tid
    # 尝试父级 type_id（如 10083 → 1008）
    parent = type_id // 10
    return _TYPE2_TO_TID.get(parent, 4)


def get_zone_list() -> list[dict]:
    """Return all zones as a flat list (same as type2/list)."""
    return [{"type_id": t["type_id"], "name": t["name"]} for t in _TYPE2_LIST]


async def get_available_topics(tid: int, credential: Credential) -> list[dict]:
    """Get available topics for a given tid (v1 API)."""
    bili_cred = credential.to_bili_api()
    return await video_uploader.get_available_topics(tid, bili_cred)


def get_available_topics_sync(tid: int, credential: Credential) -> list[dict]:
    """Synchronous wrapper for get_available_topics (v1)."""
    return asyncio.run(get_available_topics(tid, credential))


async def get_available_topics_v2(type_id: int, type_pid: int, credential: Credential) -> list[dict]:
    """Get available topics using the v2 API, which includes activity flags.

    Calls https://member.bilibili.com/x/vupre/web/topic/type/v2
    """
    url = "https://member.bilibili.com/x/vupre/web/topic/type/v2"
    params = {
        "type_id": type_id,
        "type_pid": type_pid,
        "pn": 0,
        "ps": 200,
        "platform": "pc",
    }
    cookies = credential.get_cookies()
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": "https://member.bilibili.com/",
    }
    async with httpx.AsyncClient(cookies=cookies) as client:
        resp = await client.get(url, params=params, headers=headers)
        data = resp.json()
    if data.get("code") != 0:
        raise Exception(f"B站 topic v2 API error: {data.get('message', 'unknown')}")
    return data["data"]["topics"]


def get_available_topics_v2_sync(type_id: int, type_pid: int, credential: Credential) -> list[dict]:
    """Synchronous wrapper for get_available_topics_v2."""
    return asyncio.run(get_available_topics_v2(type_id, type_pid, credential))


async def search_topics(keywords: str, credential: Credential) -> list[dict]:
    """Search topics by keywords using B站 topic search API.

    Calls https://member.bilibili.com/x/vupre/web/topic/search
    Returns topics with fields: topic_id, topic_name, show_activity_icon
    """
    url = "https://member.bilibili.com/x/vupre/web/topic/search"
    params = {"keywords": keywords, "page_size": 50, "offset": 0}
    cookies = credential.get_cookies()
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": "https://member.bilibili.com/",
    }
    async with httpx.AsyncClient(cookies=cookies) as client:
        resp = await client.get(url, params=params, headers=headers)
        data = resp.json()
    if data.get("code") != 0:
        raise Exception(f"B站 topic search API error: {data.get('message', 'unknown')}")
    raw_topics = data["data"]["result"]["topics"]
    # normalize field names to match frontend expectations
    return [
        {
            "topic_id": t["id"],
            "topic_name": t["name"],
            "show_activity_icon": t.get("show_activity_icon", False),
            "mission_id": t.get("mission_id", 0),
        }
        for t in raw_topics
    ]


def search_topics_sync(keywords: str, credential: Credential) -> list[dict]:
    """Synchronous wrapper for search_topics."""
    return asyncio.run(search_topics(keywords, credential))


async def get_missions(tid: int = 0, credential: Credential | None = None) -> dict:
    """Get mission/activity info for a given tid."""
    bili_cred = credential.to_bili_api() if credential else None
    return await video_uploader.get_missions(tid, bili_cred)


# ── Zone loading (kept for backward compatibility) ─────────────────

ZONES_CACHE: list[dict] = []


def load_zones(zone_json_path: str | None = None) -> list[dict]:
    global ZONES_CACHE
    if ZONES_CACHE:
        return ZONES_CACHE
    if zone_json_path and os.path.isfile(zone_json_path):
        with open(zone_json_path, encoding="utf-8") as f:
            data = json.load(f)
        for z in data:
            if z.get("tid") == 0:
                continue
            ZONES_CACHE.append({"tid": z["tid"], "name": z["name"], "parent": ""})
            for sub in z.get("sub", []):
                if "tid" in sub:
                    ZONES_CACHE.append({"tid": sub["tid"], "name": sub["name"], "parent": z["name"]})
    return ZONES_CACHE


# ── Screenshots ─────────────────────────────────────────────────────

def generate_screenshots(video_path: str, output_dir: str, count: int = 10, offset_ratio: float = 0) -> list[str]:
    """Extract evenly-spaced frames from a video using ffmpeg.

    Args:
        offset_ratio: fractional interval shift (0~1) to vary frame positions.
                      Applied after the base evenly-spaced positions.

    Returns:
        list of output file paths.
    """
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", video_path],
        capture_output=True, text=True,
    )
    duration = float(result.stdout.strip())
    os.makedirs(output_dir, exist_ok=True)

    interval = duration / (count + 1)
    shift = interval * offset_ratio
    paths = []
    timestamps = []
    for i in range(count):
        t = interval * (i + 1) + shift
        if t >= duration:
            t = duration * 0.95
        timestamps.append(t)
        out = os.path.join(output_dir, f"{i+1:02d}.jpg")
        subprocess.run(
            ["ffmpeg", "-y", "-ss", str(t), "-i", video_path,
             "-vframes", "1", "-q:v", "2", out],
            check=True, capture_output=True,
        )
        paths.append(out)

    # Write timestamps sidecar for frontend display
    with open(os.path.join(output_dir, "timestamps.json"), "w") as f:
        json.dump(timestamps, f)

    return paths


# ── Async upload (using bilibili_api) ───────────────────────────────

_DEFAULT_COVER: Picture | None = None


def _default_cover() -> Picture:
    global _DEFAULT_COVER
    if _DEFAULT_COVER is None:
        import base64

        png_b64 = (
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADUlEQVR4nGNoYGBgAAACBQCB8"
            "ZBOHwAAAABJRU5ErkJggg=="
        )
        _DEFAULT_COVER = Picture.from_content(base64.b64decode(png_b64), "png")
    return _DEFAULT_COVER


async def upload_video(
    cred: Credential,
    file_path: str,
    title: str,
    desc: str = "",
    tid: int = 4,
    tags: list[str] | None = None,
    cover_path: str | None = None,
    page_title: str | None = None,
    topic_id: int | None = None,
    mission_id: int | None = None,
    type_id: int | None = None,
    original: bool = True,
    source: str = "",
    no_reprint: bool = False,
    open_elec: bool = False,
    up_selection_reply: bool = False,
    up_close_danmu: bool = False,
    up_close_reply: bool = False,
    lossless_music: bool = False,
    dolby: bool = False,
    dynamic: str = "",
    delay_time: int | None = None,
    recreate: bool = False,
    watermark: bool = False,
    neutral_mark: str = "",
    line_name: str | None = None,
) -> Any:
    """Upload a video to Bilibili using bilibili-api-python.

    Returns:
        dict with keys ``bvid`` and ``aid``.
    """
    if not os.path.isfile(file_path):
        raise FileNotFoundError(f"Video file not found: {file_path}")
    tags = tags or []
    if not tags:
        raise ValueError("At least one tag is required")

    # Convert credential
    bili_cred = cred.to_bili_api()

    # Build page list
    page = video_uploader.VideoUploaderPage(
        path=file_path,
        title=page_title or os.path.splitext(os.path.basename(file_path))[0],
        description=desc,
    )

    # Build meta
    if cover_path:
        cover = cover_path
    else:
        cover = _default_cover()
    meta = video_uploader.VideoMeta(
        tid=tid,
        title=title,
        desc=desc or title,
        cover=cover,
        tags=tags,
        topic=topic_id,
        mission_id=mission_id,
        original=original,
        source=source or None,
        recreate=recreate,
        no_reprint=no_reprint,
        open_elec=open_elec,
        up_selection_reply=up_selection_reply,
        up_close_danmu=up_close_danmu,
        up_close_reply=up_close_reply,
        lossless_music=lossless_music,
        dolby=dolby,
        dynamic=dynamic or None,
        delay_time=delay_time,
        watermark=watermark,
    )
    if neutral_mark:
        meta.neutral_mark = neutral_mark

    # B站 v3 submit API uses human_type2 (type2 system) alongside tid.
    # bilibili_api's VideoMeta.__dict__() only emits tid, not human_type2.
    # Patch it to include human_type2 so the partition is correct.
    if type_id is not None:
        _orig_dict = type(meta).__dict__["__dict__"]

        def _patched_dict(self) -> dict:
            d = _orig_dict(self)
            d["human_type2"] = type_id
            return d

        import types
        meta.__dict__ = types.MethodType(_patched_dict, meta)

    # Choose line
    line = None
    if line_name:
        try:
            line = video_uploader.Lines(line_name)
        except ValueError:
            pass

    # Create uploader and start
    uploader = video_uploader.VideoUploader(
        pages=[page],
        meta=meta,
        credential=bili_cred,
        line=line,
    )

    # Log the submit payload for debugging
    try:
        payload = dict(meta.__dict__())
        payload.pop("videos", None)  # remove bulky video list
        logger.info(f"[上传提交] type_id={type_id} human_type2={payload.get('human_type2')} tid={payload.get('tid')}")
        logger.info(f"[上传提交] payload keys: {list(payload.keys())}")
    except Exception as e:
        logger.warning(f"[上传提交] 无法记录提交数据: {e}")

    result = await uploader.start()
    return result


def upload_video_sync(
    cred: Credential,
    file_path: str,
    title: str,
    desc: str = "",
    tid: int = 4,
    tags: list[str] | None = None,
    cover_path: str | None = None,
    page_title: str | None = None,
    topic_id: int | None = None,
    mission_id: int | None = None,
    type_id: int | None = None,
    original: bool = True,
    source: str = "",
    no_reprint: bool = False,
    open_elec: bool = False,
    up_selection_reply: bool = False,
    up_close_danmu: bool = False,
    up_close_reply: bool = False,
    lossless_music: bool = False,
    dolby: bool = False,
    dynamic: str = "",
    delay_time: int | None = None,
    recreate: bool = False,
    watermark: bool = False,
    neutral_mark: str = "",
    line_name: str | None = None,
) -> Any:
    """Synchronous wrapper around upload_video."""
    return asyncio.run(
        upload_video(
            cred=cred,
            file_path=file_path,
            title=title,
            desc=desc,
            tid=tid,
            tags=tags,
            cover_path=cover_path,
            page_title=page_title,
            topic_id=topic_id,
            mission_id=mission_id,
            type_id=type_id,
            original=original,
            source=source,
            no_reprint=no_reprint,
            open_elec=open_elec,
            up_selection_reply=up_selection_reply,
            up_close_danmu=up_close_danmu,
            up_close_reply=up_close_reply,
            lossless_music=lossless_music,
            dolby=dolby,
            dynamic=dynamic,
            delay_time=delay_time,
            recreate=recreate,
            watermark=watermark,
            neutral_mark=neutral_mark,
            line_name=line_name,
        )
    )
