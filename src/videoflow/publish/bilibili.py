"""Bilibili video upload engine.

Standalone uploader — only depends on aiohttp + Python stdlib.
No dependency on the bilibili-api package.
"""

import asyncio
import base64
import hashlib
import json
import os
import random
import re
import struct
import time
import uuid
from typing import Any, Optional
from urllib.parse import urlencode

import aiohttp

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
    ),
    "Referer": "https://www.bilibili.com",
}

LINES_INFO = {
    "bda2": {"os": "upos", "upcdn": "bda2", "probe_version": 20221109,
             "query": "probe_version=20221109&upcdn=bda2",
             "probe_url": "//upos-cs-upcdnbda2.bilivideo.com/OK"},
    "bldsa": {"os": "upos", "upcdn": "bldsa", "probe_version": 20221109,
              "query": "upcdn=bldsa&probe_version=20221109",
              "probe_url": "//upos-cs-upcdnbldsa.bilivideo.com/OK"},
    "qn": {"os": "upos", "upcdn": "qn", "probe_version": 20221109,
           "query": "probe_version=20221109&upcdn=qn",
           "probe_url": "//upos-cs-upcdnqn.bilivideo.com/OK"},
    "ws": {"os": "upos", "upcdn": "ws", "probe_version": 20221109,
           "query": "upcdn=ws&probe_version=20221109",
           "probe_url": "//upos-cs-upcdnws.bilivideo.com/OK"},
}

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


class Credential:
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


def _now_ms() -> int:
    return int(time.time() * 1000)


def _get_file_size(p: str) -> int:
    return os.path.getsize(p)


def _get_file_name(p: str) -> str:
    return os.path.basename(p)


def _gen_uuid() -> str:
    return str(uuid.uuid4()).replace("-", "")


def _gen_deviceid() -> str:
    tpl = ["xxxxxxxx", "xxxx", "4xxx", "yxxx", "xxxxxxxxxxxx"]
    parts = []
    for g in tpl:
        s = ""
        for k in g:
            r = int(16 * random.random())
            if k == "x":
                s += hex(r)[2:]
            elif k == "y":
                s += hex(3 & r | 8)[2:]
            else:
                s += "4"
        parts.append(s)
    return "-".join(parts).upper()


async def _get_buvid(session: aiohttp.ClientSession):
    url = "https://api.bilibili.com/x/frontend/finger/spi"
    try:
        async with session.get(url, headers=HEADERS) as resp:
            data = await resp.json()
            if data.get("code") == 0:
                d = data["data"]
                return d.get("b_3", ""), d.get("b_4", "")
    except Exception:
        pass
    return "", ""


# WBI sign
_OE = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 37, 12,
       52, 4, 7, 63, 44, 11, 22, 25, 24, 51, 40, 6, 34, 20, 55, 56, 0, 59, 13, 36, 1, 61, 54, 16, 30, 57, 39, 62, 41, 17,
       48, 38, 26, 21, 60]


async def _get_wbi_mixin_key(session: aiohttp.ClientSession, cred: Credential) -> str:
    url = "https://api.bilibili.com/x/web-interface/nav"
    async with session.get(url, headers=HEADERS, cookies=cred.get_cookies()) as resp:
        data = await resp.json()
    if data.get("code") != 0:
        return ""
    wbi_img = data["data"]["wbi_img"]

    def split(key: str) -> str:
        return wbi_img.get(key).split("/")[-1].split(".")[0]

    ae = split("img_url") + split("sub_url")
    le = "".join(ae[i] if i < len(ae) else "" for i in _OE)
    return le[:32]


def _enc_wbi(params: dict, mixin_key: str) -> dict:
    params.pop("w_rid", None)
    params["wts"] = int(time.time())
    if "web_location" not in params:
        params["web_location"] = 1550101
    sorted_qs = urlencode(sorted(params.items()))
    params["w_rid"] = hashlib.md5((sorted_qs + mixin_key).encode()).hexdigest()
    return params


# Probe & Choose Line
async def _probe_line(session: aiohttp.ClientSession):
    min_cost = 30.0
    fastest = None
    for line in LINES_INFO.values():
        start = time.perf_counter()
        data = bytes(int(1024 * 0.1 * 1024))
        try:
            async with session.post(
                f"https:{line['probe_url']}",
                data=data,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                await resp.read()
            cost = time.perf_counter() - start
        except Exception:
            cost = 30.0
        if cost < min_cost:
            min_cost = cost
            fastest = line
    return fastest or list(LINES_INFO.values())[0]


async def _choose_line(session: aiohttp.ClientSession, line_name: str | None = None):
    if line_name and line_name in LINES_INFO:
        return LINES_INFO[line_name]
    return await _probe_line(session)


# Preupload
async def _preupload(session: aiohttp.ClientSession, cred: Credential, file_path: str, line: dict):
    params = {
        "profile": "ugcfr/pc3",
        "name": _get_file_name(file_path),
        "size": str(_get_file_size(file_path)),
        "r": "upos",
        "ssl": "0",
        "version": "2.10.4",
        "build": "2100400",
        "upcdn": line["upcdn"],
        "probe_version": "20211012",
    }
    async with session.get(
        "https://member.bilibili.com/preupload",
        params=params,
        headers=HEADERS,
        cookies=cred.get_cookies(),
    ) as resp:
        data = await resp.json()
    if data.get("OK") != 1:
        raise Exception(f"Preupload failed: {json.dumps(data)}")
    return data


# Upload chunk
async def _upload_chunk(
    session: aiohttp.ClientSession,
    file_path: str,
    offset: int,
    chunk_number: int,
    total_chunks: int,
    preupload: dict,
    line: dict,
) -> bool:
    chunk_size = preupload["chunk_size"]
    with open(file_path, "rb") as f:
        f.seek(offset)
        chunk = f.read(chunk_size)
    real_chunk_size = len(chunk)
    endpoint = preupload["endpoint"]
    m = re.match(r"//upos-(sz|cs)-upcdn(bda2|qn|ws)\.bilivideo\.com", endpoint)
    if m and line:
        endpoint = re.sub(r"upcdn(bda2|qn|ws)", f"upcdn{line['upcdn']}", endpoint)
    upos_uri = preupload["upos_uri"].removeprefix("upos://")
    upload_url = f"https:{endpoint}/{upos_uri}"
    params = {
        "partNumber": str(chunk_number + 1),
        "uploadId": str(preupload["upload_id"]),
        "chunk": str(chunk_number),
        "chunks": str(total_chunks),
        "size": str(real_chunk_size),
        "start": str(offset),
        "end": str(offset + real_chunk_size),
        "total": str(_get_file_size(file_path)),
    }
    try:
        async with session.put(
            upload_url,
            data=chunk,
            params=params,
            headers={"x-upos-auth": preupload["auth"]},
            timeout=aiohttp.ClientTimeout(total=600),
        ) as resp:
            text = await resp.text()
            if resp.status >= 400:
                return False
            if text not in ("MULTIPART_PUT_SUCCESS", ""):
                return False
    except Exception:
        return False
    return True


# Complete page
async def _complete_page(
    session: aiohttp.ClientSession,
    file_path: str,
    chunks: int,
    preupload: dict,
    line: dict,
) -> dict:
    data = {"parts": [{"partNumber": i, "eTag": "etag"} for i in range(1, chunks + 1)]}
    endpoint = preupload["endpoint"]
    m = re.match(r"//upos-(sz|cs)-upcdn(bda2|qn|ws)\.bilivideo\.com", endpoint)
    if m and line:
        endpoint = re.sub(r"upcdn(bda2|qn|ws)", f"upcdn{line['upcdn']}", endpoint)
    upos_uri = preupload["upos_uri"].removeprefix("upos://")
    upload_url = f"https:{endpoint}/{upos_uri}"
    params = {
        "output": "json",
        "name": _get_file_name(file_path),
        "profile": "ugcfx/bup",
        "uploadId": preupload["upload_id"],
        "biz_id": preupload["biz_id"],
    }
    async with session.post(
        upload_url,
        data=json.dumps(data),
        params=params,
        headers={
            "x-upos-auth": preupload["auth"],
            "Content-Type": "application/json; charset=UTF-8",
        },
    ) as resp:
        result = await resp.json()
    if result.get("OK") != 1:
        raise Exception(f"Complete page failed: {json.dumps(result)}")
    return {
        "filename": os.path.splitext(result["key"].removeprefix("/"))[0],
        "cid": preupload["biz_id"],
    }


# Upload cover
async def _upload_cover(session: aiohttp.ClientSession, cred: Credential, cover_path: str) -> str:
    with open(cover_path, "rb") as f:
        pic_data = f.read()
    b64 = base64.b64encode(pic_data).decode("utf-8")
    data = {"cover": f"data:image/png;base64,{b64}"}
    async with session.post(
        "https://member.bilibili.com/x/vu/web/cover/up",
        data=data,
        headers=HEADERS,
        cookies=cred.get_cookies(),
    ) as resp:
        result = await resp.json()
    if result.get("code") != 0:
        raise Exception(f"Cover upload failed: {json.dumps(result)}")
    return result["data"]["url"]


# Submit video
async def _submit_video(
    session: aiohttp.ClientSession,
    cred: Credential,
    meta: dict,
    videos: list,
    cover_url: str,
    mixin_key: str,
):
    submit_data = {
        "copyright": 1 if meta.get("original", True) else 2,
        "source": meta.get("source", ""),
        "cover": cover_url,
        "desc": meta.get("desc", ""),
        "desc_format_id": 0,
        "dynamic": meta.get("dynamic", ""),
        "interactive": 0,
        "no_reprint": 1 if meta.get("no_reprint", False) else 0,
        "open_elec": 1 if meta.get("open_elec", False) else 0,
        "origin_state": 0,
        "subtitle": {"lan": "", "open": 0},
        "tag": ",".join(meta.get("tags", [])),
        "tid": meta.get("tid", 4),
        "title": meta.get("title", ""),
        "up_close_danmaku": 1 if meta.get("up_close_danmu", False) else 0,
        "up_close_reply": 1 if meta.get("up_close_reply", False) else 0,
        "up_selection_reply": 1 if meta.get("up_selection_reply", False) else 0,
        "videos": videos,
        "act_reserve_create": 0,
        "web_os": 1,
    }
    if meta.get("topic_id"):
        submit_data["topic_id"] = meta["topic_id"]
        submit_data["mission_id"] = meta.get("mission_id", 0)
        submit_data["topic_detail"] = {
            "from_topic_id": meta["topic_id"],
            "from_source": "arc.web.recommend",
        }
    if meta.get("delay_time"):
        submit_data["dtime"] = meta["delay_time"]
    if meta.get("recreate"):
        submit_data["recreate"] = 1
    else:
        submit_data["recreate"] = -1
    if meta.get("lossless_music"):
        submit_data["lossless_music"] = 1
    if meta.get("dolby"):
        submit_data["dolby"] = 1
    if meta.get("watermark"):
        submit_data["watermark"] = {"state": 1}
    if meta.get("neutral_mark"):
        submit_data["neutral_mark"] = meta["neutral_mark"]
    submit_data = {k: v for k, v in submit_data.items() if v is not None}

    url = "https://member.bilibili.com/x/vu/web/add/v3"
    cookies = cred.get_cookies()
    params = {"csrf": cred.bili_jct, "t": _now_ms()}
    params = _enc_wbi(params, mixin_key)
    headers = {**HEADERS, "Content-Type": "application/json"}
    async with session.post(
        url, params=params, data=json.dumps(submit_data), headers=headers, cookies=cookies
    ) as resp:
        result = await resp.json()
    if result.get("code") != 0:
        raise Exception(f"Submit failed: {json.dumps(result)}")
    return result.get("data", result)


# Upload a single page
async def _upload_page(
    session: aiohttp.ClientSession,
    cred: Credential,
    file_path: str,
    line: dict,
) -> dict:
    preupload = await _preupload(session, cred, file_path, line)
    file_size = _get_file_size(file_path)
    chunk_size = preupload["chunk_size"]
    offsets = list(range(0, file_size, chunk_size))
    total_chunks = len(offsets)
    threads = preupload.get("threads", 3)

    pending = [(offset, i) for i, offset in enumerate(offsets)]
    failed: list = []
    while pending:
        batch = []
        while len(batch) < threads and pending:
            batch.append(pending.pop(0))
        tasks = []
        for offset, chunk_num in batch:
            tasks.append(
                _upload_chunk(session, file_path, offset, chunk_num, total_chunks, preupload, line)
            )
        results = await asyncio.gather(*tasks)
        for (offset, chunk_num), ok in zip(batch, results):
            if not ok:
                failed.append((offset, chunk_num))
        if failed:
            pending = failed + pending
            failed = []

    result = await _complete_page(session, file_path, total_chunks, preupload, line)
    return result


# Full upload flow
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
    if not os.path.isfile(file_path):
        raise FileNotFoundError(f"Video file not found: {file_path}")
    tags = tags or []
    if not tags:
        raise ValueError("At least one tag is required")

    async with aiohttp.ClientSession() as session:
        if not cred.buvid3:
            b3, b4 = await _get_buvid(session)
            cred.buvid3 = b3 or cred.buvid3
            cred.buvid4 = b4 or cred.buvid4

        line = await _choose_line(session, line_name)
        mixin_key = await _get_wbi_mixin_key(session, cred)

        page_result = await _upload_page(session, cred, file_path, line)
        videos = [
            {
                "title": page_title or os.path.splitext(os.path.basename(file_path))[0],
                "desc": desc,
                "filename": page_result["filename"],
            }
        ]

        cover_url = ""
        if cover_path and os.path.isfile(cover_path):
            cover_url = await _upload_cover(session, cred, cover_path)

        meta = {
            "title": title,
            "desc": desc or title,
            "tid": tid,
            "tags": tags,
            "original": original,
            "source": source,
            "no_reprint": no_reprint,
            "open_elec": open_elec,
            "up_selection_reply": up_selection_reply,
            "up_close_danmu": up_close_danmu,
            "up_close_reply": up_close_reply,
            "lossless_music": lossless_music,
            "dolby": dolby,
            "dynamic": dynamic,
            "recreate": recreate,
            "watermark": watermark,
            "neutral_mark": neutral_mark,
        }
        if topic_id:
            meta["topic_id"] = topic_id
            meta["mission_id"] = mission_id or 0
        if delay_time:
            meta["delay_time"] = delay_time

        result = await _submit_video(session, cred, meta, videos, cover_url, mixin_key)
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
