"""Bilibili video upload engine.

Uses bilibili-api-python (bilibili_api) for upload and submission.
Keeps the Credential class and upload_video_sync() signature for backward compatibility.
"""

import asyncio
import json
import os
from typing import Any, Optional

from bilibili_api import Credential as BiliCredential
from bilibili_api import video_uploader, video_zone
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


# ── Video zone list (from bilibili_api.video_zone) ──────────────────

def _build_zone_tree():
    """Build zone tree from bilibili_api.video_zone.get_zone_list()."""
    raw = video_zone.get_zone_list()
    # Collect top-level zones (those without 'father')
    tops = {}
    for z in raw:
        tid = z.get("tid")
        if tid is None or tid == 0:
            continue
        if "father" not in z:
            tops[tid] = {"tid": tid, "name": z["name"], "children": []}
    # Assign children
    for z in raw:
        if "father" in z:
            ftid = z["father"].get("tid")
            if ftid and ftid in tops:
                tid = z.get("tid")
                if tid is not None:
                    tops[ftid]["children"].append({"tid": tid, "name": z["name"]})
    return list(tops.values())


# Cached zone tree (built once at import time)
BILIBILI_ZONES = _build_zone_tree()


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
