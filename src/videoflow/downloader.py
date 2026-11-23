"""Bilibili video download module.

Supports:
- Single video (BV号)
- Multi-P video (分P)
- Bangumi (番剧)
- Cheese (课程)
- Interactive video (互动视频)
- Channel series (合集)

Usage:
    from videoflow.downloader import BiliDownloader
    downloader = BiliDownloader(output_dir="/path", credential=cred)
    result = await downloader.download("https://b23.tv/xxx")
"""

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional

from bilibili_api import (
    HEADERS,
    ResourceType,
    channel_series,
    cheese,
    interactive_video,
    parse_link,
    video,
    bangumi,
    Credential,
    get_client,
)
from bilibili_api.channel_series import ChannelSeriesType
from bilibili_api.video import (
    AudioQuality,
    VideoDownloadURLDataDetecter,
    VideoQuality,
    VideoCodecs,
)
from loguru import logger


class DownloadError(Exception):
    """Raised when download fails."""


def _parse_lists_link(url: str, credential: Credential):
    """Parse the newer space ``/lists/<id>?type=season`` collection URL."""
    match = re.match(
        r"^https?://space\.bilibili\.com/(\d+)/lists/(\d+)(?:\?(.*))?$",
        (url or "").strip(),
        re.IGNORECASE,
    )
    if not match:
        return None

    query = {}
    for item in (match.group(3) or "").split("&"):
        if "=" in item:
            key, value = item.split("=", 1)
            query[key] = value
    collection_type = query.get("type", "season").lower()
    type_ = {
        "season": ChannelSeriesType.SEASON,
        "series": ChannelSeriesType.SERIES,
    }.get(collection_type)
    if type_ is None:
        return None

    return channel_series.ChannelSeries(
        int(match.group(1)), type_, int(match.group(2)), credential=credential
    )


async def _parse_bilibili_link(url: str, credential: Credential):
    """Parse normal bilibili links plus newer space collection URLs."""
    lists_obj = _parse_lists_link(url, credential)
    if lists_obj is not None:
        return lists_obj, ResourceType.CHANNEL_SERIES
    return await parse_link(url, credential)


def find_ffmpeg(custom_path: str = "") -> Optional[str]:
    """Find ffmpeg executable. Prefer shutil.which, never hardcode Windows paths."""
    if custom_path and os.path.isfile(custom_path):
        return custom_path
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        return ffmpeg
    return None


def _sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", name)


def _remove_bilibili_watermark(
    input_path: str,
    output_path: str,
    ffmpeg_path: str,
    progress_callback: Optional[Callable] = None,
    watermark_position: str = "bottom-right",
    delogo_x: Optional[int] = None,
    delogo_y: Optional[int] = None,
    delogo_w: Optional[int] = None,
    delogo_h: Optional[int] = None,
    start_time: float = 0,
    duration: float = 0,
) -> bool:
    try:
        if delogo_x is not None and delogo_y is not None and delogo_w is not None and delogo_h is not None:
            x, y, w, h = delogo_x, delogo_y, delogo_w, delogo_h
            width, height = 0, 0
            msg = f"去水印: 自定义坐标 x={x} y={y} w={w} h={h}"
            if duration > 0:
                msg += f" (截取 {start_time:.0f}s ~ {start_time + duration:.0f}s)"
            logger.info(msg)
        else:
            ffprobe_path = shutil.which("ffprobe")
            if not ffprobe_path and ffmpeg_path:
                candidate = ffmpeg_path.replace("ffmpeg", "ffprobe")
                if candidate != ffmpeg_path and os.path.isfile(candidate):
                    ffprobe_path = candidate
            if not ffprobe_path:
                ffprobe_path = ffmpeg_path

            probe = subprocess.run(
                [
                    ffprobe_path, "-v", "quiet",
                    "-print_format", "json",
                    "-show_streams",
                    input_path,
                ],
                capture_output=True, text=True, timeout=30,
            )
            info = json.loads(probe.stdout)
            width, height = 1920, 1080
            for stream in info.get("streams", []):
                if stream.get("codec_type") == "video":
                    width = stream.get("width", 1920)
                    height = stream.get("height", 1080)
                    break

            wm_w = min(150, width // 4)
            wm_h = min(30, height // 20)

            if watermark_position == "top-right":
                x = width - wm_w - 50
                y = 55
            else:
                x = width - wm_w - 10
                y = height - wm_h - 10

            msg = f"去水印: pos={watermark_position}, resolution={width}x{height}, delogo=x={x}:y={y}:w={wm_w}:h={wm_h}"
            if duration > 0:
                msg += f" (截取 {start_time:.0f}s ~ {start_time + duration:.0f}s)"
            logger.info(msg)

        delogo_filter = f"delogo=x={x}:y={y}:w={w}:h={h}"

        # Detect hardware encoder (Apple Silicon)
        enc_test = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=10,
        )
        if "h264_videotoolbox" in enc_test.stdout:
            vcodec = "h264_videotoolbox"
            vopts = ["-b:v", "5000k"]
        else:
            vcodec = "libx264"
            vopts = ["-preset", "ultrafast"]

        cmd = [ffmpeg_path]
        if start_time > 0:
            cmd += ["-ss", str(start_time)]
        cmd += ["-i", input_path]
        if duration > 0:
            cmd += ["-t", str(duration)]
        cmd += [
            "-vf", delogo_filter,
            "-c:v", vcodec, *vopts,
            "-c:a", "copy",
            "-y",
            output_path,
        ]

        if progress_callback:
            progress_callback({"type": "status", "message": "正在去除水印..."})

        logger.info(f"ffmpeg 编码器: {vcodec}, 命令: {' '.join(cmd)}")

        proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )

        def _pipe_stderr():
            for line in proc.stderr:
                line = line.rstrip("\n\r")
                if line:
                    logger.info(f"[ffmpeg] {line}")

        import threading
        t = threading.Thread(target=_pipe_stderr, daemon=True)
        t.start()
        t.join(timeout=600)

        if t.is_alive():
            proc.kill()
            t.join()
            logger.error("去水印超时（>600s）")
            return False

        ret = proc.wait()
        if ret != 0:
            logger.error(f"去水印失败，exit code={ret}")
            return False

        logger.info(f"去水印成功: {output_path}")
        return True
    except Exception as e:
        logger.error(f"去水印异常: {e}")
        return False


async def _download_file(url: str, out: str, on_progress: Optional[Callable] = None) -> bool:
    """Download a single file from URL to local path with progress."""
    try:
        dwn_id = await get_client().download_create(url, HEADERS)
        total = get_client().download_content_length(dwn_id)
        downloaded = 0
        last_report = 0

        with open(out, "wb") as f:
            while True:
                try:
                    chunk = await get_client().download_chunk(dwn_id)
                except StopAsyncIteration:
                    # bilibili_api's download_chunk raises StopAsyncIteration
                    # when the download is complete (aiohttp compatibility quirk).
                    # Treat this as normal completion, not a failure.
                    break
                if not chunk:
                    break
                downloaded += f.write(chunk)
                if on_progress and total:
                    pct = downloaded / total
                    # Report at most every 2% to avoid flooding
                    if pct - last_report >= 0.02 or pct >= 1.0:
                        last_report = pct
                        on_progress(pct)
        return True
    except Exception as e:
        import traceback
        logger.error(f"下载文件失败 {out}: {e}\n{traceback.format_exc()}")
        return False


def _merge_with_ffmpeg(
    ffmpeg_path: str,
    temp_video: str,
    temp_audio: Optional[str],
    output_file: str,
):
    """Merge video and audio streams using ffmpeg."""
    if temp_audio and os.path.isfile(temp_audio):
        subprocess.run(
            [ffmpeg_path, "-i", temp_video, "-i", temp_audio, "-c", "copy", output_file, "-y"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
    else:
        subprocess.run(
            [ffmpeg_path, "-i", temp_video, "-c", "copy", output_file, "-y"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )


async def _download_streams(
    download_data: dict,
    output_file: str,
    ffmpeg_path: Optional[str],
    on_progress: Optional[Callable] = None,
):
    """Download video/audio streams and merge."""
    detecter = VideoDownloadURLDataDetecter(data=download_data)
    streams = detecter.detect_best_streams(
        video_max_quality=VideoQuality._1080P_PLUS,
        audio_max_quality=AudioQuality._192K,
    )

    if detecter.check_flv_mp4_stream():
        temp_file = tempfile.mktemp(suffix=".flv")
        ok = await _download_file(streams[0].url, temp_file, on_progress)
        if not ok:
            raise DownloadError("FLV/MP4 流下载失败")
        if ffmpeg_path:
            subprocess.run(
                [ffmpeg_path, "-i", temp_file, "-c", "copy", output_file, "-y"],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )
            os.remove(temp_file)
        else:
            os.rename(temp_file, output_file)
        return

    video_url = streams[0].url if streams[0] else None
    audio_url = streams[1].url if streams[1] else None

    if not video_url:
        raise DownloadError("无法获取视频流")

    temp_video = tempfile.mktemp(suffix=".m4s")
    temp_audio = tempfile.mktemp(suffix=".m4s") if audio_url else None

    ok = await _download_file(video_url, temp_video, on_progress)
    if not ok:
        raise DownloadError("视频流下载失败")

    if audio_url:
        ok = await _download_file(audio_url, temp_audio, on_progress)
        if not ok:
            if os.path.isfile(temp_video):
                os.remove(temp_video)
            raise DownloadError("音频流下载失败")

    if ffmpeg_path:
        try:
            _merge_with_ffmpeg(ffmpeg_path, temp_video, temp_audio, output_file)
            for f in [temp_video, temp_audio]:
                if f and os.path.isfile(f):
                    os.remove(f)
        except subprocess.CalledProcessError:
            raise DownloadError("FFmpeg 合并失败")
    else:
        if audio_url:
            raise DownloadError("未安装 FFmpeg，无法合并音视频")
        os.rename(temp_video, output_file)


async def _download_single_video(
    v: video.Video,
    credential: Credential,
    output_file: str,
    ffmpeg_path: Optional[str],
    page_idx: int = 0,
    on_progress: Optional[Callable] = None,
):
    """Download a single video page."""
    download_data = await v.get_download_url(page_index=page_idx)
    await _download_streams(download_data, output_file, ffmpeg_path, on_progress)


async def parse_video_info(url: str, credential: Optional[Credential] = None) -> dict:
    """Parse a Bilibili URL and return structured info.

    Returns:
        {
            "type": "video" | "bangumi" | "cheese" | "interactive" | "series",
            "title": str,
            "cover": str | None,
            "pages": [{"index": int, "title": str, "part": str, "cid": int}, ...],
            "available_qualities": [{"quality": int, "name": str}, ...],
            "bvid": str | None,
            "aid": int | None,
        }
    """
    if credential is None:
        credential = Credential()

    obj, res_type = await _parse_bilibili_link(url, credential)

    if res_type == ResourceType.FAILED:
        raise DownloadError("无法识别的链接")

    result = {
        "type": res_type.value,
        "title": "",
        "cover": None,
        "pages": [],
        "available_qualities": [],
        "bvid": None,
        "aid": None,
    }

    if res_type == ResourceType.VIDEO:
        v: video.Video = obj
        info = await v.get_info()
        result["title"] = info.get("title", "未知标题")
        result["cover"] = info.get("pic")
        result["bvid"] = info.get("bvid")
        result["aid"] = info.get("aid")
        pages = info.get("pages", [])
        for i, p in enumerate(pages):
            result["pages"].append({
                "index": i,
                "title": p.get("part", f"P{i + 1}"),
                "part": p.get("part", ""),
                "cid": p.get("cid", 0),
            })
        # Get available qualities from first page
        try:
            download_data = await v.get_download_url(page_index=0)
            detecter = VideoDownloadURLDataDetecter(data=download_data)
            for q in detecter.get_video_quality_selection():
                name = VideoQuality(q).name if hasattr(VideoQuality, q) else str(q)
                result["available_qualities"].append({"quality": q, "name": name})
        except Exception:
            pass

    elif res_type == ResourceType.EPISODE:
        ep: bangumi.Episode = obj
        info = await ep.get_info()
        result["title"] = info.get("long_title", "") or info.get("title", "未知")
        result["cover"] = info.get("cover")
        result["pages"] = [{"index": 0, "title": result["title"], "part": "", "cid": info.get("cid", 0)}]
        try:
            download_data = await ep.get_download_url()
            detecter = VideoDownloadURLDataDetecter(data=download_data)
            for q in detecter.get_video_quality_selection():
                name = VideoQuality(q).name if hasattr(VideoQuality, q) else str(q)
                result["available_qualities"].append({"quality": q, "name": name})
        except Exception:
            pass

    elif res_type == ResourceType.CHEESE_VIDEO:
        cv: cheese.CheeseVideo = obj
        info = await cv.get_info()
        result["title"] = info.get("title", "未知课程")
        result["cover"] = info.get("cover")
        result["pages"] = [{"index": 0, "title": result["title"], "part": "", "cid": info.get("cid", 0)}]
        try:
            download_data = await cv.get_download_url()
            detecter = VideoDownloadURLDataDetecter(data=download_data)
            for q in detecter.get_video_quality_selection():
                name = VideoQuality(q).name if hasattr(VideoQuality, q) else str(q)
                result["available_qualities"].append({"quality": q, "name": name})
        except Exception:
            pass

    elif res_type == ResourceType.INTERACTIVE_VIDEO:
        iv: interactive_video.InteractiveVideo = obj
        info = await iv.get_info()
        result["title"] = info.get("title", "互动视频")
        result["cover"] = info.get("pic")
        result["bvid"] = info.get("bvid")
        result["pages"] = [{"index": 0, "title": result["title"], "part": "", "cid": info.get("cid", 0)}]

    elif res_type == ResourceType.CHANNEL_SERIES:
        cs: channel_series.ChannelSeries = obj
        meta = await cs.get_meta()
        result["title"] = meta.get("title", meta.get("name", "合集"))
        result["cover"] = meta.get("cover")
        videos_data = await cs.get_videos()
        videos_list = videos_data.get("archives", videos_data.get("list", {}).get("archives", []))
        for i, v_info in enumerate(videos_list):
            result["pages"].append({
                "index": i,
                "title": v_info.get("title", f"视频{i + 1}"),
                "part": v_info.get("title", ""),
                "bvid": v_info.get("bvid"),
                "cid": v_info.get("cid", 0),
            })

    return result


class BiliDownloader:
    """Bilibili video downloader with progress tracking and watermark removal."""

    def __init__(
        self,
        output_dir: str = "",
        credential: Optional[Credential] = None,
        ffmpeg_path: Optional[str] = None,
        remove_watermark: bool = True,
        watermark_position: str = "bottom-right",
    ):
        self.output_dir = output_dir
        self.credential = credential or Credential()
        self.ffmpeg_path = find_ffmpeg(ffmpeg_path)
        self.remove_watermark = remove_watermark
        self.watermark_position = watermark_position
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    async def download(
        self,
        url: str,
        page_indices: Optional[list[int]] = None,
        quality: Optional[int] = None,
        on_progress: Optional[Callable] = None,
    ) -> list[dict]:
        """Download video(s) from a Bilibili URL.

        Args:
            url: Bilibili URL (BV, b23.tv, series, etc.)
            page_indices: List of page indices to download (None = all)
            quality: Video quality (None = best available)
            on_progress: Callback(status_dict)

        Returns:
            List of {file: str, title: str} dicts.
        """
        self._cancelled = False
        output_path = Path(self.output_dir)
        output_path.mkdir(parents=True, exist_ok=True)

        if on_progress:
            on_progress({"type": "status", "message": "正在解析链接..."})

        obj, res_type = await _parse_bilibili_link(url, self.credential)

        if res_type == ResourceType.FAILED:
            raise DownloadError("无法识别的链接")

        results = []

        if res_type == ResourceType.VIDEO:
            results = await self._download_video(obj, output_path, page_indices, quality, on_progress)
        elif res_type == ResourceType.EPISODE:
            results = await self._download_episode(obj, output_path, quality, on_progress)
        elif res_type == ResourceType.CHEESE_VIDEO:
            results = await self._download_cheese(obj, output_path, quality, on_progress)
        elif res_type == ResourceType.INTERACTIVE_VIDEO:
            results = await self._download_interactive(obj, output_path, on_progress)
        elif res_type == ResourceType.CHANNEL_SERIES:
            results = await self._download_series(obj, output_path, page_indices, quality, on_progress)
        else:
            raise DownloadError(f"暂不支持下载此类型: {res_type.value}")

        if on_progress:
            on_progress({"type": "complete", "results": results})

        return results

    async def _download_video(
        self,
        v: video.Video,
        output_path: Path,
        page_indices: Optional[list[int]],
        quality: Optional[int],
        on_progress: Optional[Callable],
    ) -> list[dict]:
        info = await v.get_info()
        title = _sanitize_filename(info.get("title", "未知标题"))
        pages = info.get("pages", [])

        if page_indices is not None:
            pages_to_download = [(i, pages[i]) for i in page_indices if i < len(pages)]
        else:
            pages_to_download = list(enumerate(pages))

        results = []
        for idx, p in pages_to_download:
            if self._cancelled:
                break
            part_title = p.get("part", f"P{idx + 1}")
            safe_part = _sanitize_filename(part_title)
            if len(pages_to_download) > 1:
                out_name = f"{title}_P{idx + 1:02d}_{safe_part}.mp4"
            else:
                out_name = f"{title}.mp4"

            out_file = str(output_path / out_name)

            if on_progress:
                on_progress({"type": "status", "message": f"正在下载: {part_title or title}"})

            await _download_single_video(
                v, self.credential, out_file, self.ffmpeg_path, idx,
                on_progress=lambda p: on_progress({"type": "progress", "value": p}) if on_progress else None,
            )

            # Watermark removal
            if self.remove_watermark and self.ffmpeg_path:
                clean_file = str(output_path / f"clean_{Path(out_file).name}")
                success = _remove_bilibili_watermark(
                    out_file, clean_file, self.ffmpeg_path, on_progress,
                    watermark_position=self.watermark_position,
                )
                if success:
                    os.remove(out_file)
                    os.rename(clean_file, out_file)
                elif os.path.isfile(clean_file):
                    os.remove(clean_file)

            results.append({"file": out_file, "title": part_title or title})
            if on_progress:
                on_progress({"type": "page_complete"})
                on_progress({"type": "status", "message": f"完成: {part_title or title}"})

        return results

    async def _download_episode(
        self,
        ep: bangumi.Episode,
        output_path: Path,
        quality: Optional[int],
        on_progress: Optional[Callable],
    ) -> list[dict]:
        info = await ep.get_info()
        ep_title = _sanitize_filename(info.get("long_title", "") or info.get("title", "未知"))
        index = info.get("title", "")
        display_title = info.get("long_title", "") or info.get("title", "未知")
        out_file = str(output_path / f"{index}_{ep_title}.mp4")

        if on_progress:
            on_progress({"type": "status", "message": f"正在下载番剧: {display_title}"})

        download_data = await ep.get_download_url()
        await _download_streams(
            download_data, out_file, self.ffmpeg_path,
            lambda p: on_progress({"type": "progress", "value": p}) if on_progress else None,
        )

        # Watermark removal
        if self.remove_watermark and self.ffmpeg_path:
            clean_file = str(output_path / f"clean_{Path(out_file).name}")
            success = _remove_bilibili_watermark(
                out_file, clean_file, self.ffmpeg_path, on_progress,
                watermark_position=self.watermark_position,
            )
            if success:
                os.remove(out_file)
                os.rename(clean_file, out_file)
            elif os.path.isfile(clean_file):
                os.remove(clean_file)

        return [{"file": out_file, "title": display_title}]

    async def _download_cheese(
        self,
        cv: cheese.CheeseVideo,
        output_path: Path,
        quality: Optional[int],
        on_progress: Optional[Callable],
    ) -> list[dict]:
        info = await cv.get_info()
        ch_title = _sanitize_filename(info.get("title", "未知"))
        out_file = str(output_path / f"{ch_title}.mp4")

        if on_progress:
            on_progress({"type": "status", "message": f"正在下载课程: {info.get('title', '')}"})

        download_data = await cv.get_download_url()
        await _download_streams(
            download_data, out_file, self.ffmpeg_path,
            lambda p: on_progress({"type": "progress", "value": p}) if on_progress else None,
        )

        if self.remove_watermark and self.ffmpeg_path:
            clean_file = str(output_path / f"clean_{Path(out_file).name}")
            success = _remove_bilibili_watermark(
                out_file, clean_file, self.ffmpeg_path, on_progress,
                watermark_position=self.watermark_position,
            )
            if success:
                os.remove(out_file)
                os.rename(clean_file, out_file)
            elif os.path.isfile(clean_file):
                os.remove(clean_file)

        return [{"file": out_file, "title": info.get("title", "未知")}]

    async def _download_interactive(
        self,
        iv: interactive_video.InteractiveVideo,
        output_path: Path,
        on_progress: Optional[Callable],
    ) -> list[dict]:
        info = await iv.get_info()
        iv_title = _sanitize_filename(info.get("title", "互动视频"))
        out_file = str(output_path / f"{iv_title}.ivi")

        if on_progress:
            on_progress({"type": "status", "message": f"正在下载互动视频: {info.get('title', '')}"})

        downloader = interactive_video.InteractiveVideoDownloader(
            iv, out_file,
            stream_detecting_params={"codecs": [VideoCodecs.AVC]},
        )

        @downloader.on("START")
        async def on_start(data):
            if on_progress:
                on_progress({"type": "status", "message": "开始下载互动视频..."})

        @downloader.on("DOWNLOAD_PART")
        async def on_part(data):
            if on_progress:
                done = data["done"]
                total = data["total"]
                on_progress({"type": "progress", "value": done / total if total else 0})

        try:
            await downloader.start()
            return [{"file": out_file, "title": info.get("title", "互动视频")}]
        except Exception as e:
            raise DownloadError(f"互动视频下载失败: {e}")

    async def _download_series(
        self,
        cs: channel_series.ChannelSeries,
        output_path: Path,
        page_indices: Optional[list[int]],
        quality: Optional[int],
        on_progress: Optional[Callable],
    ) -> list[dict]:
        meta = await cs.get_meta()
        series_title = _sanitize_filename(meta.get("title", meta.get("name", "合集")))
        videos_data = await cs.get_videos()
        videos_list = videos_data.get("archives", videos_data.get("list", {}).get("archives", []))

        if not videos_list:
            raise DownloadError("合集为空或获取失败")

        if page_indices is not None:
            target_videos = [(i, videos_list[i]) for i in page_indices if i < len(videos_list)]
        else:
            target_videos = list(enumerate(videos_list))

        if len(target_videos) > 1:
            series_dir = output_path / series_title
            series_dir.mkdir(parents=True, exist_ok=True)
        else:
            series_dir = output_path

        results = []
        for idx, v_info in target_videos:
            if self._cancelled:
                break
            bvid = v_info.get("bvid")
            v_title = _sanitize_filename(v_info.get("title", f"视频{idx + 1}"))

            if len(target_videos) > 1:
                out_file = str(series_dir / f"{idx + 1:02d}_{v_title}.mp4")
            else:
                out_file = str(output_path / f"{series_title}_{idx + 1:02d}_{v_title}.mp4")

            if on_progress:
                on_progress({"type": "status", "message": f"[{idx + 1}/{len(target_videos)}] {v_title}"})

            sv = video.Video(bvid=bvid, credential=self.credential)
            download_data = await sv.get_download_url(0)
            await _download_streams(
                download_data, out_file, self.ffmpeg_path,
                lambda p: on_progress({"type": "progress", "value": p}) if on_progress else None,
            )

            # Watermark removal
            if self.remove_watermark and self.ffmpeg_path:
                clean_file = str(output_path / f"clean_{Path(out_file).name}")
                success = _remove_bilibili_watermark(
                    out_file, clean_file, self.ffmpeg_path, on_progress,
                    watermark_position=self.watermark_position,
                )
                if success:
                    os.remove(out_file)
                    os.rename(clean_file, out_file)
                elif os.path.isfile(clean_file):
                    os.remove(clean_file)

            results.append({"file": out_file, "title": v_title})

        return results
