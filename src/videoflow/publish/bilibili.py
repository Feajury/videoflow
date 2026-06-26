"""Bilibili video upload engine.

Uses bilibili-api-python (bilibili_api) for upload and submission.
Keeps the Credential class and upload_video_sync() signature for backward compatibility.
"""

import asyncio
import json
import os
from typing import Any, Optional

from bilibili_api import Credential as BiliCredential
from bilibili_api import video_uploader
from bilibili_api.utils.picture import Picture
from bilibili_api.utils.network import Api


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
            c["SESSDATA"] = self.sessdata
        if self.bili_jct:
            c["bili_jct"] = self.bili_jct
        if self.buvid3:
            c["buvid3"] = self.buvid3
        if self.buvid4:
            c["buvid4"] = self.buvid4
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
    # 游戏子分区
    10081: 17,   # 单机游戏
    10082: 65,   # 网络游戏
    10083: 172,  # 手机游戏
    10084: 171,  # 电子竞技
    10085: 173,  # 桌游棋牌
    10086: 136,  # 音游
    10087: 121,  # GMV
    10088: 19,   # Mugen
}

# 子分区数据（从 pre API typelist 获取，按 type_id 分组）
_TYPE2_CHILDREN = {
    # 游戏 (type_id=1008) 的子分区
    1008: [
        {"type_id": 10081, "name": "单机游戏", "tid": 17},
        {"type_id": 10082, "name": "网络游戏", "tid": 65},
        {"type_id": 10083, "name": "手机游戏", "tid": 172},
        {"type_id": 10084, "name": "电子竞技", "tid": 171},
        {"type_id": 10085, "name": "桌游棋牌", "tid": 173},
        {"type_id": 10086, "name": "音游", "tid": 136},
        {"type_id": 10087, "name": "GMV", "tid": 121},
        {"type_id": 10088, "name": "Mugen", "tid": 19},
    ],
}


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
    """Return zone tree with type2 categories and their sub-categories.
    
    Each item: {"type_id": int, "name": str, "children": [{"type_id": int, "name": str, "tid": int}, ...]}
    """
    result = []
    for t in _TYPE2_LIST:
        children = _TYPE2_CHILDREN.get(t["type_id"], [])
        result.append({
            "type_id": t["type_id"],
            "name": t["name"],
            "children": children,
        })
    return result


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
    """Return all zones as a flat list (legacy, for backward compatibility)."""
    result = []
    for t in _TYPE2_LIST:
        result.append({"type_id": t["type_id"], "name": t["name"], "parent": ""})
        for c in _TYPE2_CHILDREN.get(t["type_id"], []):
            result.append({"type_id": c["type_id"], "name": c["name"], "parent": t["name"]})
    return result


async def get_available_topics(tid: int, credential: Credential) -> list[dict]:
    """Get available topics for a given tid."""
    bili_cred = credential.to_bili_api()
    return await video_uploader.get_available_topics(tid, bili_cred)


def get_available_topics_sync(tid: int, credential: Credential) -> list[dict]:
    """Synchronous wrapper for get_available_topics."""
    return asyncio.run(get_available_topics(tid, credential))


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


# ── Async upload (using bilibili_api) ───────────────────────────────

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
    meta = video_uploader.VideoMeta(
        tid=tid,
        title=title,
        desc=desc or title,
        cover=cover_path or "",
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
        cover=cover_path or "",
        line=line,
    )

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
