"""Bilibili video upload engine.

Uses bilibili-api-python (bilibili_api) for upload and submission.
Keeps the Credential class and upload_video_sync() signature for backward compatibility.
"""

import asyncio
import hashlib
import json
import math
import os
import random
import re
import subprocess
import time
import urllib.parse
from typing import Any, Optional

import httpx
import requests
from bilibili_api import Credential as BiliCredential
from bilibili_api import video_uploader
from bilibili_api.utils.picture import Picture

from loguru import logger


class BilibiliUploadError(RuntimeError):
    """A stage-aware upload failure safe for user-facing notifications."""

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        event: str,
        attempts: int,
        submit_started: bool,
    ):
        super().__init__(message)
        self.stage = stage
        self.event = event
        self.attempts = attempts
        self.submit_started = submit_started


class _UploadAttemptTracker:
    """Record the last uploader event without exposing credentials or payloads."""

    _STAGE_LABELS = {
        "STARTING": "启动上传",
        "PREUPLOAD": "获取上传信息",
        "PREUPLOAD_FAILED": "获取上传信息",
        "PRE_PAGE": "视频预上传",
        "PRE_CHUNK": "上传视频分片",
        "AFTER_CHUNK": "上传视频分片",
        "CHUNK_FAILED": "上传视频分片",
        "PRE_PAGE_SUBMIT": "合并视频分片",
        "PAGE_SUBMIT_FAILED": "合并视频分片",
        "AFTER_PAGE_SUBMIT": "视频分片已合并",
        "AFTER_PAGE": "视频分片上传完成",
        "PRE_COVER": "上传封面",
        "AFTER_COVER": "封面上传完成",
        "COVER_FAILED": "上传封面",
        "PRE_SUBMIT": "提交稿件",
        "SUBMIT_FAILED": "提交稿件",
        "AFTER_SUBMIT": "稿件提交响应已收到",
        "COMPLETE": "上传完成",
        "FAILED": "上传失败",
    }
    _MILESTONES = {
        "PREUPLOAD": "开始获取上传信息",
        "PRE_PAGE": "视频预上传完成",
        "PRE_PAGE_SUBMIT": "开始合并视频分片",
        "AFTER_PAGE_SUBMIT": "视频分片合并完成",
        "PRE_COVER": "开始上传封面",
        "AFTER_COVER": "封面上传完成",
        "PRE_SUBMIT": "开始提交稿件",
        "AFTER_SUBMIT": "已收到稿件提交响应",
        "COMPLETE": "上传完成",
    }

    def __init__(self, attempt: int, max_attempts: int):
        self.attempt = attempt
        self.max_attempts = max_attempts
        self.event = "STARTING"
        self.submit_started = False
        self.chunks_ok = 0
        self.chunks_failed = 0

    def record(self, payload=None, *args) -> None:
        # bilibili-api's __ALL__ event passes one
        # {"name": ..., "data": (...)} dictionary. Keep the fallback form for
        # callers that invoke the tracker directly in tests or tooling.
        if isinstance(payload, dict) and "name" in payload:
            name = payload.get("name")
        else:
            name = payload
        event = str(name or "").upper()
        if not event:
            return
        self.event = event
        if event == "PRE_SUBMIT":
            self.submit_started = True
        elif event == "AFTER_CHUNK":
            self.chunks_ok += 1
        elif event == "CHUNK_FAILED":
            self.chunks_failed += 1

        if event in self._MILESTONES:
            logger.info(
                "[B站上传] attempt={}/{} event={} stage={}",
                self.attempt,
                self.max_attempts,
                event,
                self.stage_label,
            )
        elif event == "CHUNK_FAILED":
            logger.warning(
                "[B站上传] attempt={}/{} 分片失败 ok={} failed={}",
                self.attempt,
                self.max_attempts,
                self.chunks_ok,
                self.chunks_failed,
            )

    @property
    def stage_label(self) -> str:
        return self._STAGE_LABELS.get(self.event, self.event or "未知阶段")

    def summary(self) -> str:
        return (
            f"event={self.event}, stage={self.stage_label}, "
            f"submit_started={self.submit_started}, "
            f"chunks_ok={self.chunks_ok}, chunks_failed={self.chunks_failed}"
        )


def _is_empty_json_response_error(exc: Exception) -> bool:
    message = str(exc)
    return (
        isinstance(exc, TypeError)
        and "NoneType" in message
        and "not subscriptable" in message
    )


def _bilibili_space_headers(mid: int) -> dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": f"https://space.bilibili.com/{mid}/upload/video",
        "Origin": "https://space.bilibili.com",
    }


# B站当前 WBI mixin key 的官方混淆表。这里只用于投稿/合集查询，
# 上传、下载仍然继续由 bilibili-api-python 处理。
_WBI_MIXIN_KEY_TABLE = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)


def _bilibili_query_session(credential: BiliCredential) -> requests.Session:
    session = requests.Session()
    session.cookies.update(credential.get_cookies())
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "*/*",
    })
    return session


def _bilibili_wbi_mixin_key(session: requests.Session) -> tuple[str, dict]:
    response = session.get(
        "https://api.bilibili.com/x/web-interface/nav",
        headers={"Referer": "https://www.bilibili.com/"},
        timeout=30,
    )
    response.raise_for_status()
    body = response.json()
    if body.get("code") != 0:
        raise RuntimeError(f"B站 nav 接口错误: {body.get('message', body.get('code'))}")
    data = body.get("data") or {}
    wbi_img = data.get("wbi_img") or {}

    def image_name(key: str) -> str:
        return str(wbi_img.get(key, "")).rsplit("/", 1)[-1].split(".", 1)[0]

    raw_key = image_name("img_url") + image_name("sub_url")
    mixin_key = "".join(
        raw_key[index] for index in _WBI_MIXIN_KEY_TABLE if index < len(raw_key)
    )[:32]
    if not mixin_key:
        raise RuntimeError("B站 nav 接口未返回有效 WBI image key")
    return mixin_key, data


def _bilibili_wbi_params(params: dict, mixin_key: str, dm: bool = True) -> dict:
    signed = {
        key: int(value) if isinstance(value, bool) else value
        for key, value in params.items()
        if value is not None
    }
    if dm:
        signed.update({
            "dm_img_list": "[]",
            "dm_img_str": "".join(random.sample("ABCDEFGHIJK", 2)),
            "dm_cover_img_str": "".join(random.sample("ABCDEFGHIJK", 2)),
            "dm_img_inter": '{"ds":[],"wh":[0,0,0],"of":[0,0,0]}',
        })
    signed["wts"] = int(time.time())
    query = urllib.parse.urlencode(sorted(signed.items()))
    signed["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return signed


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


def extract_collection_name(title: str) -> str | None:
    """Extract the collection name from the text before the first digit."""
    if not isinstance(title, str):
        return None
    match = re.search(r"[0-9]", title)
    if not match:
        return None
    prefix = title[:match.start()]
    # "王者荣耀-01" -> "王者荣耀".
    prefix = re.sub(r"[\s\-_—–:：|·.]+$", "", prefix).strip()
    return prefix or None


def _collection_compare_name(name: str) -> str:
    """Normalize old/new B站 collection names for comparison."""
    name = re.sub(r"^合集[·\s：:]", "", name or "")
    return re.sub(r"\s+", " ", name).strip().casefold()


def _collection_name_variants(name: str) -> set[str]:
    """Return comparable names for a collection and its common suffix variants."""
    normalized = _collection_compare_name(name)
    if not normalized:
        return set()
    variants = {normalized}
    # Existing B站合集经常带“记录/剧情体验/转职觉醒”等栏目后缀；投稿标题
    # 则可能把这些后缀放在编号前。它们应视为同一游戏合集族。
    for suffix in ("记录", "剧情体验", "转职觉醒"):
        if normalized.endswith(suffix):
            variants.add(normalized[:-len(suffix)].rstrip(" -_:："))
    # “重返未来1999”与“重返未来”、“洛克王国:世界”与“洛克王国”属于
    # 同一基础名称；只移除末尾数字或冒号后的限定词。
    variants.add(re.sub(r"\d+$", "", normalized).rstrip(" -_"))
    variants.add(normalized.split(":", 1)[0].split("：", 1)[0].rstrip(" -_"))
    return {item for item in variants if item}


def _collection_matches_existing(candidate: str, existing_names: list[str]) -> bool:
    candidate_variants = _collection_name_variants(candidate)
    existing_variants = set().union(*(_collection_name_variants(item) for item in existing_names)) if existing_names else set()
    if candidate_variants & existing_variants:
        return True
    # 允许已有合集在基础名后增加栏目限定词，但不把“明日方舟终末地”
    # 错误归并到“明日方舟”。
    for current in existing_names:
        current_name = _collection_compare_name(current)
        if current_name.startswith(_collection_compare_name(candidate)):
            suffix = current_name[len(_collection_compare_name(candidate)):]
            if suffix and re.fullmatch(r"[\d\s:_：\-—]*(记录|世界|剧情体验|转职觉醒)?", suffix):
                return True
    return False


async def _paced_bilibili_call(operation, state: dict, label: str, refresh_wbi=None):
    """Run one read request with pacing and exponential backoff."""
    delays = (0, 2, 5, 10)
    for attempt, retry_delay in enumerate(delays):
        if retry_delay:
            await asyncio.sleep(retry_delay)
        elapsed = time.monotonic() - state.get("last_request", 0.0)
        if elapsed < 1.5:
            await asyncio.sleep(1.5 - elapsed)
        try:
            result = await operation()
            state["last_request"] = time.monotonic()
            return result
        except Exception as exc:
            state["last_request"] = time.monotonic()
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            error_text = str(exc)
            is_wbi_error = status_code in (403, 412) or "code=-403" in error_text
            if refresh_wbi and is_wbi_error:
                await refresh_wbi()
                logger.warning("B站请求触发 WBI/风控，已刷新签名 key label={} status={}", label, status_code)
            if attempt == len(delays) - 1:
                raise
            logger.warning(
                "[B站合集扫描] 请求失败，{} 秒后重试：阶段={}，第 {}/{} 次尝试，原因={}",
                delays[attempt + 1], label, attempt + 1, len(delays) - 1,
                repr(exc),
            )


async def _get_submitted_videos(session: requests.Session, mixin_key: str, mid: int, page: int, page_size: int) -> dict:
    """Fetch one submission page with the project's own requests.Session WBI client."""
    params = {
        "pn": page,
        "ps": page_size,
        "tid": 0,
        "special_type": "",
        "order": "pubdate",
        "mid": mid,
        "index": 0,
        "keyword": "",
        "order_avoided": True,
        "platform": "web",
        "web_location": 333.1387,
    }
    response = await asyncio.to_thread(
        session.get,
        "https://api.bilibili.com/x/space/wbi/arc/search",
        params=_bilibili_wbi_params(params, mixin_key),
        headers=_bilibili_space_headers(mid),
        timeout=90,
    )
    response.raise_for_status()
    body = response.json()
    if body.get("code") != 0:
        raise RuntimeError(f"B站投稿列表接口错误: {body.get('message', body.get('code'))}")
    return body


async def _get_user_collections(session: requests.Session, mixin_key: str, mid: int, page: int) -> dict:
    """Fetch one seasons/series page with the project's own requests.Session WBI client."""
    params = {
        "mid": mid,
        "page_num": page,
        "page_size": 20,
        "web_location": 333.1387,
    }
    response = await asyncio.to_thread(
        session.get,
        "https://api.bilibili.com/x/polymer/web-space/seasons_series_list",
        params=_bilibili_wbi_params(params, mixin_key),
        headers=_bilibili_space_headers(mid),
        timeout=90,
    )
    response.raise_for_status()
    body = response.json()
    if body.get("code") != 0:
        raise RuntimeError(f"B站合集列表接口错误: {body.get('message', body.get('code'))}")
    return body.get("data") or {}


async def suggest_missing_collections(
    credential: BiliCredential,
    video_page_limit: int | None = None,
) -> dict:
    """Suggest missing collections from all videos or a limited recent prefix.

    ``video_page_limit=None`` performs a complete submission scan. For the
    normal incremental pass, callers can use ``video_page_limit=2`` because
    new submissions are ordered by publication date.
    """
    # This read-only scan is deliberately patient because B站 may respond
    # slowly while its anti-bot checks run.
    scan_started = time.monotonic()
    scan_mode = "全量" if video_page_limit is None else f"增量（前 {video_page_limit} 页）"
    logger.info("[B站合集扫描] 开始{}扫描：投稿每页 {} 条", scan_mode, 40)
    state = {"last_request": 0.0}
    try:
        session = _bilibili_query_session(credential)
        mixin_key, nav_data = await asyncio.to_thread(_bilibili_wbi_mixin_key, session)
        mid = int(nav_data.get("mid") or getattr(credential, "dedeuserid", 0) or 0)
        if not mid:
            raise RuntimeError("B站 nav 接口未返回当前用户 mid")
        logger.info("[B站合集扫描] 已获取 WBI 签名和用户信息：mid={}", mid)

        async def refresh_wbi():
            nonlocal mixin_key
            mixin_key, _ = await asyncio.to_thread(_bilibili_wbi_mixin_key, session)

        titles: list[str] = []
        video_records: list[dict] = []
        page = 1
        # The browser currently requests 40 records per page, reducing the
        # number of signed requests needed for a complete scan.
        page_size = 40
        while True:
            page_started = time.monotonic()
            logger.info("[B站合集扫描] 读取投稿列表：第 {} 页", page)
            result = await _paced_bilibili_call(
                lambda page=page: _get_submitted_videos(session, mixin_key, mid, page, page_size),
                state, f"videos-page-{page}", refresh_wbi,
            )
            # Api.result unwraps the top-level API ``data`` field for us.
            data = result.get("data") if isinstance(result, dict) and "data" in result else result
            data = data or {}
            items = ((data.get("list") or {}).get("vlist") or [])
            titles.extend(
                item.get("title", "") for item in items if isinstance(item, dict)
            )
            video_records.extend(
                {
                    "title": item.get("title", ""),
                    "bvid": item.get("bvid", ""),
                    "aid": item.get("aid", 0),
                    "pic": item.get("pic", ""),
                    "pubdate": item.get("pubdate", 0),
                }
                for item in items if isinstance(item, dict)
            )
            page_info = data.get("page") or {}
            total = int(page_info.get("count") or 0)
            logger.info(
                "[B站合集扫描] 投稿列表第 {} 页完成：本页 {} 条，累计 {} 条，总数 {} 条，耗时 {:.1f} 秒",
                page, len(items), len(titles), total or "未知", time.monotonic() - page_started,
            )
            if (
                not items
                or len(titles) >= total
                or len(items) < page_size
                or (video_page_limit and page >= video_page_limit)
            ):
                break
            page += 1

        logger.info("[B站合集扫描] 投稿列表读取完成：共 {} 条，实际读取 {} 页", len(titles), page)
        existing: list[str] = []
        channel_page = 1
        while True:
            page_started = time.monotonic()
            existing_before_page = len(existing)
            logger.info("[B站合集扫描] 读取现有合集：第 {} 页", channel_page)
            channel_data = await _paced_bilibili_call(
                lambda page=channel_page: _get_user_collections(session, mixin_key, mid, page),
                state, f"collections-page-{channel_page}", refresh_wbi,
            )
            items_lists = (channel_data or {}).get("items_lists") or {}
            for group_name in ("seasons_list", "series_list"):
                for item in items_lists.get(group_name) or []:
                    meta = item.get("meta") or {}
                    name = meta.get("name") or meta.get("title")
                    if name:
                        existing.append(str(name).strip())
            page_info = items_lists.get("page") or {}
            total = int(page_info.get("total") or 0)
            current = int(page_info.get("page_size") or 0)
            logger.info(
                "[B站合集扫描] 现有合集第 {} 页完成：累计 {} 个，分页进度 {}/{}，耗时 {:.1f} 秒",
                channel_page, len(existing), current or "未知", total or "未知", time.monotonic() - page_started,
            )
            # B站这里的 page_size 是每页容量，不是当前页码；用累计数量
            # 判断结束，否则 total=22、page_size=20 时会无限翻页。
            # 若接口重复返回同一页，也立即停止，避免异常分页字段导致死循环。
            if not current or len(existing) >= total or len(existing) == existing_before_page:
                break
            channel_page += 1

        suggestions: list[str] = []
        seen: set[str] = set()
        sources: dict[str, dict] = {}
        for title in titles:
            name = extract_collection_name(title)
            if not name:
                continue
            key = _collection_compare_name(name)
            if key in seen or _collection_matches_existing(name, existing):
                continue
            seen.add(key)
            suggestions.append(name)
            source = next(
                (item for item in video_records
                 if extract_collection_name(item.get("title", "")) == name and item.get("pic")),
                None,
            )
            if source:
                sources[key] = source

        result = {
            "mid": mid,
            "scan_mode": "full" if video_page_limit is None else "incremental",
            "video_pages_scanned": page,
            "titles_scanned": len(titles),
            "existing": existing,
            "suggestions": suggestions,
            "sources": sources,
        }
        logger.info(
            "[B站合集扫描] 扫描完成：投稿 {} 条，现有合集 {} 个，待创建 {} 个，总耗时 {:.1f} 秒",
            len(titles), len(existing), len(suggestions), time.monotonic() - scan_started,
        )
        return result
    except Exception:
        logger.exception(
            "[B站合集扫描] 扫描失败：已读取投稿 {} 条，当前阶段耗时 {:.1f} 秒",
            len(locals().get("titles", [])), time.monotonic() - scan_started,
        )
        raise
    finally:
        pass


def suggest_missing_collections_sync(
    credential: BiliCredential,
    video_page_limit: int | None = None,
) -> dict:
    """Synchronous wrapper for :func:`suggest_missing_collections`."""
    return asyncio.run(suggest_missing_collections(credential, video_page_limit))


async def scan_collection_bindings(
    credential: BiliCredential,
    video_page_limit: int | None = None,
) -> dict:
    """Scan submissions and existing seasons, returning unbound name relations."""
    started = time.monotonic()
    session = _bilibili_query_session(credential)
    mixin_key, nav_data = await asyncio.to_thread(_bilibili_wbi_mixin_key, session)
    mid = int(nav_data.get("mid") or getattr(credential, "dedeuserid", 0) or 0)
    if not mid:
        raise RuntimeError("B站 nav 接口未返回当前用户 mid")
    state = {"last_request": 0.0}

    async def refresh_wbi():
        nonlocal mixin_key
        mixin_key, _ = await asyncio.to_thread(_bilibili_wbi_mixin_key, session)

    videos = []
    page = 1
    while True:
        logger.info("[B站合集关联] 读取投稿列表：第 {} 页", page)
        result = await _paced_bilibili_call(
            lambda page=page: _get_submitted_videos(session, mixin_key, mid, page, 40),
            state, f"binding-videos-page-{page}", refresh_wbi,
        )
        data = result.get("data") if isinstance(result, dict) and "data" in result else result
        data = data or {}
        items = ((data.get("list") or {}).get("vlist") or [])
        videos.extend({
            "title": item.get("title", ""), "bvid": item.get("bvid", ""),
            "aid": int(item.get("aid") or 0), "pic": item.get("pic", ""),
            "pubdate": item.get("pubdate", 0),
        } for item in items if isinstance(item, dict))
        total = int((data.get("page") or {}).get("count") or 0)
        logger.info("[B站合集关联] 投稿第 {} 页完成：本页 {} 条，累计 {} 条", page, len(items), len(videos))
        if not items or len(videos) >= total or len(items) < 40 or (video_page_limit and page >= video_page_limit):
            break
        page += 1

    collections = []
    page = 1
    while True:
        logger.info("[B站合集关联] 读取合集列表：第 {} 页", page)
        response = await asyncio.to_thread(
            session.get, "https://member.bilibili.com/x2/creative/web/seasons",
            params={"pn": page, "ps": 30, "order": "mtime", "sort": "desc"},
            headers={"Referer": "https://member.bilibili.com/platform/upload/video/frame"},
            timeout=90,
        )
        response.raise_for_status()
        body = response.json()
        if body.get("code") != 0:
            raise RuntimeError(f"B站合集列表接口错误: {body.get('message', body.get('code'))}")
        data = body.get("data") or {}
        batch = data.get("seasons") or []
        for raw in batch:
            season = raw.get("season") or {}
            if not season.get("id") or int(season.get("mid") or mid) != mid:
                continue
            sections = (raw.get("sections") or {}).get("sections") or []
            section = sections[0] if sections else {}
            episodes = raw.get("part_episodes") or []
            collections.append({
                "season_id": int(season["id"]), "name": str(season.get("title") or "").strip(),
                "section_id": int(section.get("id") or 0),
                "section_title": section.get("title") or "正片",
                "episodes": [{"aid": int(ep.get("aid") or 0), "bvid": ep.get("bvid", ""),
                              "cid": int(ep.get("cid") or 0), "title": ep.get("title") or ep.get("archiveTitle") or ""}
                             for ep in episodes],
            })
        total = int(data.get("total") or 0)
        logger.info("[B站合集关联] 合集第 {} 页完成：本页 {} 个，累计 {} 个", page, len(batch), len(collections))
        if not batch or len(collections) >= total or len(batch) < 30:
            break
        page += 1

    # seasons 接口的 part_episodes 可能只返回摘要；再按每个真实 section_id
    # 拉取完整明细，确保页面右侧的“已加入投稿”是全量数据。
    for collection in collections:
        section_id = int(collection.get("section_id") or 0)
        if not section_id:
            continue
        response = await asyncio.to_thread(
            session.get,
            "https://member.bilibili.com/x2/creative/web/season/section",
            params={"id": section_id},
            headers={"Referer": "https://member.bilibili.com/platform/upload/video/frame"},
            timeout=90,
        )
        response.raise_for_status()
        body = response.json()
        if body.get("code") != 0:
            raise RuntimeError(f"B站合集明细接口错误: {body.get('message', body.get('code'))}")
        episodes = (body.get("data") or {}).get("episodes")
        if episodes is not None:
            collection["episodes"] = [{
                "aid": int(ep.get("aid") or 0), "bvid": ep.get("bvid", ""),
                "cid": int(ep.get("cid") or 0),
                "title": ep.get("title") or ep.get("archiveTitle") or ep.get("videoTitle") or "",
            } for ep in episodes if isinstance(ep, dict)]
        logger.info("[B站合集关联] 合集明细完成：合集={} section_id={} 已加入 {} 条",
                    collection.get("name"), section_id, len(collection.get("episodes") or []))

    relations = []
    for video in videos:
        name = extract_collection_name(video.get("title", ""))
        if not name:
            continue
        target = next((item for item in collections if _collection_matches_existing(name, [item["name"]])), None)
        already_joined = target and any(
            (video.get("bvid") and ep.get("bvid") == video.get("bvid"))
            or (video.get("aid") and ep.get("aid") == video.get("aid"))
            for ep in target["episodes"]
        )
        if not target or already_joined:
            continue
        relations.append({
            "key": f"{target['season_id']}:{video['aid']}",
            "season_id": target["season_id"], "collection_name": target["name"],
            "section_id": target["section_id"], "section_title": target["section_title"],
            "aid": video["aid"], "bvid": video["bvid"], "title": video["title"],
            "pic": video["pic"], "pubdate": video["pubdate"],
        })
    logger.info("[B站合集关联] 扫描完成：投稿 {} 条，合集 {} 个，待加入关系 {} 条，耗时 {:.1f} 秒",
                len(videos), len(collections), len(relations), time.monotonic() - started)
    return {"mid": mid, "videos_count": len(videos), "collections_count": len(collections),
            "videos": videos, "collections": collections, "relations": relations,
            "scan_mode": "full" if video_page_limit is None else "incremental"}


def reconcile_collection_binding_relations(result: dict, previous_relations: list[dict]) -> list[dict]:
    """Merge incremental relations and discard entries already present in a collection.

    An incremental scan only refreshes recent submissions, but still refreshes all
    collection membership. Previous pending relations therefore have to be checked
    again against the current membership before they are exposed in the UI.
    """
    collection_map = {
        str(item.get("season_id")): item
        for item in result.get("collections", [])
        if item.get("season_id")
    }
    merged = {
        str(item.get("key")): item
        for item in [*previous_relations, *result.get("relations", [])]
        if item.get("key")
    }

    reconciled = {}
    for relation in merged.values():
        collection = collection_map.get(str(relation.get("season_id")))
        if not collection:
            continue

        relation_bvid = str(relation.get("bvid") or "")
        relation_aid = int(relation.get("aid") or 0)
        already_joined = False
        for episode in collection.get("episodes", []):
            episode_bvid = str(episode.get("bvid") or "")
            episode_aid = int(episode.get("aid") or 0)
            if relation_bvid and relation_bvid == episode_bvid:
                already_joined = True
                break
            if relation_aid and relation_aid == episode_aid:
                already_joined = True
                break
        if already_joined:
            continue

        reconciled[str(relation["key"])] = {
            **relation,
            "season_id": collection["season_id"],
            "collection_name": collection.get("name", relation.get("collection_name", "")),
            "section_id": collection.get("section_id", relation.get("section_id", 0)),
            "section_title": collection.get("section_title", relation.get("section_title", "")),
        }
    return list(reconciled.values())


def scan_collection_bindings_sync(credential: BiliCredential, video_page_limit: int | None = None) -> dict:
    return asyncio.run(scan_collection_bindings(credential, video_page_limit))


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

# B站偶尔会为 bda2 线路下发不存在的 upos-jd 节点。这里只修复已确认
# 无法解析的精确 host，保留平台返回的路径、查询参数和 x-upos-auth。
_BILIBILI_UPOS_ENDPOINT_FALLBACKS = {
    "//upos-jd-upcdnbda2.bilivideo.com": "//upos-cs-upcdnbda2.bilivideo.com",
}


def _fallback_bilibili_upload_endpoint(endpoint: str) -> str:
    """Replace known-invalid Bilibili UPOS hosts without changing the URI."""
    endpoint = str(endpoint or "")
    for broken, fallback in _BILIBILI_UPOS_ENDPOINT_FALLBACKS.items():
        if endpoint == broken or re.match(rf"^{re.escape(broken)}(?:[/?]|$)", endpoint):
            return fallback + endpoint[len(broken):]
    return endpoint


class _FallbackVideoUploader(video_uploader.VideoUploader):
    """Bilibili uploader that avoids known-broken dynamic UPOS endpoints."""

    @staticmethod
    def _switch_upload_endpoint(preupload: dict, line: dict = None) -> dict:
        preupload = video_uploader.VideoUploader._switch_upload_endpoint(preupload, line)
        endpoint = str(preupload.get("endpoint") or "")
        fallback = _fallback_bilibili_upload_endpoint(endpoint)
        if fallback != endpoint:
            logger.warning(
                "[B站上传] UPOS 节点不可用，已切换节点：{} -> {}",
                endpoint,
                fallback,
            )
            preupload["endpoint"] = fallback
        return preupload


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

    def build_uploader():
        page = video_uploader.VideoUploaderPage(
            path=file_path,
            title=page_title or os.path.splitext(os.path.basename(file_path))[0],
            description=desc,
        )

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
        if type_id is not None:
            _orig_dict = type(meta).__dict__["__dict__"]

            def _patched_dict(self) -> dict:
                d = _orig_dict(self)
                d["human_type2"] = type_id
                return d

            import types
            meta.__dict__ = types.MethodType(_patched_dict, meta)

        line = None
        if line_name:
            try:
                line = video_uploader.Lines(line_name)
            except ValueError:
                pass

        uploader = _FallbackVideoUploader(
            pages=[page],
            meta=meta,
            credential=bili_cred,
            line=line,
        )
        try:
            payload = dict(meta.__dict__())
            payload.pop("videos", None)
            logger.info(
                "[上传提交] type_id={} human_type2={} tid={}",
                type_id,
                payload.get("human_type2"),
                payload.get("tid"),
            )
            logger.info("[上传提交] payload keys: {}", list(payload.keys()))
        except Exception as exc:
            logger.warning("[上传提交] 无法记录提交数据: {}", exc)
        return uploader

    max_attempts = 2
    last_exc: Exception | None = None
    last_tracker: _UploadAttemptTracker | None = None
    for attempt in range(1, max_attempts + 1):
        tracker = _UploadAttemptTracker(attempt, max_attempts)
        uploader = build_uploader()
        uploader.add_event_listener("__ALL__", tracker.record)
        try:
            result = await uploader.start()
            if not isinstance(result, dict) or not result.get("bvid"):
                raise RuntimeError("B站稿件提交返回空结果或缺少 bvid")
            return result
        except Exception as exc:
            last_exc = exc
            last_tracker = tracker
            logger.opt(exception=exc).error(
                "[B站上传] attempt={}/{} 失败 {}",
                attempt,
                max_attempts,
                tracker.summary(),
            )
            can_retry = (
                attempt < max_attempts
                and _is_empty_json_response_error(exc)
                and not tracker.submit_started
            )
            if can_retry:
                logger.warning(
                    "[B站上传] {}阶段收到空响应，尚未提交稿件；"
                    "丢弃本次上传会话并自动重试一次",
                    tracker.stage_label,
                )
                await asyncio.sleep(2)
                continue
            break

    assert last_exc is not None and last_tracker is not None
    if last_tracker.submit_started:
        outcome = "投稿提交阶段结果不明，未自动重试以避免重复投稿"
    elif _is_empty_json_response_error(last_exc):
        outcome = "B站上传接口返回空响应，自动重试后仍失败"
    else:
        outcome = f"{type(last_exc).__name__}: {last_exc}"
    raise BilibiliUploadError(
        f"B站上传失败（阶段：{last_tracker.stage_label}，"
        f"事件：{last_tracker.event}，尝试：{last_tracker.attempt} 次）：{outcome}",
        stage=last_tracker.stage_label,
        event=last_tracker.event,
        attempts=last_tracker.attempt,
        submit_started=last_tracker.submit_started,
    ) from last_exc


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
