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


# ── Zone list (from bilibili_api.data.video_zone.json) ─────────────
# Source: bilibili_api/data/video_zone.json

BILIBILI_ZONES = [
    {"tid": 217, "name": "动物圈", "children": [{"tid": 218, "name": "喵星人"}, {"tid": 219, "name": "汪星人"}, {"tid": 222, "name": "小宠异宠"}, {"tid": 221, "name": "野生动物"}, {"tid": 220, "name": "动物二创"}, {"tid": 75, "name": "动物综合"}]},
    {"tid": 13, "name": "番剧", "children": [{"tid": 33, "name": "连载动画"}, {"tid": 32, "name": "完结动画"}, {"tid": 51, "name": "资讯"}, {"tid": 152, "name": "官方延伸"}]},
    {"tid": 223, "name": "汽车", "children": [{"tid": 258, "name": "汽车知识科普"}, {"tid": 227, "name": "购车攻略"}, {"tid": 247, "name": "新能源车"}, {"tid": 245, "name": "赛车"}, {"tid": 246, "name": "改装玩车"}, {"tid": 240, "name": "摩托车"}, {"tid": 248, "name": "房车"}, {"tid": 176, "name": "汽车生活"}]},
    {"tid": 181, "name": "影视", "children": [{"tid": 182, "name": "影视杂谈"}, {"tid": 183, "name": "影视剪辑"}, {"tid": 260, "name": "影视整活"}, {"tid": 259, "name": "AI影像"}, {"tid": 184, "name": "预告·资讯"}, {"tid": 85, "name": "小剧场"}, {"tid": 256, "name": "短片"}, {"tid": 261, "name": "影视综合"}]},
    {"tid": 129, "name": "舞蹈", "children": [{"tid": 20, "name": "宅舞"}, {"tid": 198, "name": "街舞"}, {"tid": 199, "name": "明星舞蹈"}, {"tid": 200, "name": "国风舞蹈"}, {"tid": 255, "name": "颜值·网红舞"}, {"tid": 154, "name": "舞蹈综合"}, {"tid": 156, "name": "舞蹈教程"}]},
    {"tid": 177, "name": "纪录片", "children": []},
    {"tid": 1, "name": "动画", "children": [{"tid": 24, "name": "MAD·AMV"}, {"tid": 25, "name": "MMD·3D"}, {"tid": 47, "name": "同人·手书"}, {"tid": 257, "name": "配音"}, {"tid": 210, "name": "模玩·周边"}, {"tid": 86, "name": "特摄"}, {"tid": 253, "name": "动漫杂谈"}, {"tid": 27, "name": "综合"}]},
    {"tid": 5, "name": "娱乐", "children": [{"tid": 241, "name": "娱乐杂谈"}, {"tid": 262, "name": "CP安利"}, {"tid": 263, "name": "颜值安利"}, {"tid": 242, "name": "娱乐粉丝创作"}, {"tid": 264, "name": "娱乐资讯"}, {"tid": 137, "name": "明星综合"}, {"tid": 71, "name": "综艺"}]},
    {"tid": 155, "name": "时尚", "children": [{"tid": 157, "name": "美妆护肤"}, {"tid": 252, "name": "仿妆cos"}, {"tid": 158, "name": "穿搭"}, {"tid": 159, "name": "时尚潮流"}]},
    {"tid": 211, "name": "美食", "children": [{"tid": 76, "name": "美食制作"}, {"tid": 212, "name": "美食侦探"}, {"tid": 213, "name": "美食测评"}, {"tid": 214, "name": "田园美食"}, {"tid": 215, "name": "美食记录"}]},
    {"tid": 138, "name": "搞笑", "children": []},
    {"tid": 4, "name": "游戏", "children": [{"tid": 17, "name": "单机游戏"}, {"tid": 171, "name": "电子竞技"}, {"tid": 172, "name": "手机游戏"}, {"tid": 65, "name": "网络游戏"}, {"tid": 173, "name": "桌游棋牌"}, {"tid": 121, "name": "GMV"}, {"tid": 136, "name": "音游"}, {"tid": 19, "name": "Mugen"}]},
    {"tid": 167, "name": "国创", "children": [{"tid": 153, "name": "国产动画"}, {"tid": 168, "name": "国产原创相关"}, {"tid": 169, "name": "布袋戏"}, {"tid": 195, "name": "动态漫·广播剧"}, {"tid": 170, "name": "资讯"}]},
    {"tid": 202, "name": "资讯", "children": [{"tid": 203, "name": "热点"}, {"tid": 204, "name": "环球"}, {"tid": 205, "name": "社会"}, {"tid": 206, "name": "综合"}]},
    {"tid": 119, "name": "鬼畜", "children": [{"tid": 22, "name": "鬼畜调教"}, {"tid": 26, "name": "音MAD"}, {"tid": 126, "name": "人力VOCALOID"}, {"tid": 216, "name": "鬼畜剧场"}, {"tid": 127, "name": "教程演示"}]},
    {"tid": 36, "name": "知识", "children": [{"tid": 201, "name": "科学科普"}, {"tid": 124, "name": "社科·法律·心理"}, {"tid": 228, "name": "人文历史"}, {"tid": 207, "name": "财经商业"}, {"tid": 208, "name": "校园学习"}, {"tid": 209, "name": "职业职场"}, {"tid": 229, "name": "设计·创意"}, {"tid": 122, "name": "野生技能协会"}]},
    {"tid": 160, "name": "生活", "children": [{"tid": 138, "name": "搞笑"}, {"tid": 254, "name": "亲子"}, {"tid": 250, "name": "出行"}, {"tid": 251, "name": "三农"}, {"tid": 239, "name": "家居房产"}, {"tid": 161, "name": "手工"}, {"tid": 162, "name": "绘画"}, {"tid": 21, "name": "日常"}]},
    {"tid": 23, "name": "电影", "children": []},
    {"tid": 3, "name": "音乐", "children": [{"tid": 28, "name": "原创音乐"}, {"tid": 29, "name": "音乐现场"}, {"tid": 31, "name": "翻唱"}, {"tid": 59, "name": "演奏"}, {"tid": 243, "name": "乐评盘点"}, {"tid": 30, "name": "VOCALOID·UTAU"}, {"tid": 193, "name": "MV"}, {"tid": 266, "name": "音乐粉丝饭拍"}, {"tid": 265, "name": "AI音乐"}, {"tid": 267, "name": "电台"}, {"tid": 244, "name": "音乐教学"}, {"tid": 130, "name": "音乐综合"}]},
    {"tid": 234, "name": "运动", "children": [{"tid": 235, "name": "篮球"}, {"tid": 249, "name": "足球"}, {"tid": 164, "name": "健身"}, {"tid": 236, "name": "竞技体育"}, {"tid": 237, "name": "运动文化"}, {"tid": 238, "name": "运动综合"}]},
    {"tid": 17, "name": "单机游戏", "children": []},
    {"tid": 188, "name": "科技", "children": [{"tid": 95, "name": "数码"}, {"tid": 230, "name": "软件应用"}, {"tid": 231, "name": "计算机技术"}, {"tid": 232, "name": "科工机械"}, {"tid": 233, "name": "极客DIY"}]},
    {"tid": 11, "name": "电视剧", "children": []},
]


def get_zone_list() -> list[dict]:
    """Return the full zone list as a flat list with parent info."""
    result = []
    for zone in BILIBILI_ZONES:
        result.append({"tid": zone["tid"], "name": zone["name"], "parent": ""})
        for child in zone.get("children", []):
            result.append({"tid": child["tid"], "name": child["name"], "parent": zone["name"]})
    return result


def get_zone_tree() -> list[dict]:
    """Return the full zone list as a tree structure."""
    return BILIBILI_ZONES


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
