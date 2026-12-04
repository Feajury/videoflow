"""Offline checks for empty-response recovery in Bilibili uploads."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bilibili_api.utils.AsyncEvent import AsyncEvent

from videoflow.publish import bilibili


class FakeUploader:
    def __init__(self, behavior):
        self.behavior = behavior
        self.listener = None

    def add_event_listener(self, name, handler):
        self.listener = handler

    async def start(self):
        return await self.behavior(self)

    def dispatch(self, name):
        self.listener({"name": name, "data": ()})


class BilibiliUploadRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def credential(self):
        return bilibili.Credential(sessdata="sess", bili_jct="csrf", buvid3="bv")

    def test_tracker_accepts_real_async_event_all_payload(self):
        event = AsyncEvent()
        tracker = bilibili._UploadAttemptTracker(attempt=1, max_attempts=2)
        event.add_event_listener("__ALL__", tracker.record)

        event.dispatch("PREUPLOAD", {"page": "synthetic"})
        event.dispatch("PRE_SUBMIT", {"title": "synthetic"})

        self.assertEqual(tracker.event, "PRE_SUBMIT")
        self.assertTrue(tracker.submit_started)

    async def test_empty_response_before_submit_retries_with_fresh_uploader(self):
        async def fail_preupload(uploader):
            uploader.dispatch("PREUPLOAD")
            raise TypeError("'NoneType' object is not subscriptable")

        async def succeed(_uploader):
            return {"bvid": "BV-test", "aid": 1}

        factory = Mock(side_effect=[
            FakeUploader(fail_preupload),
            FakeUploader(succeed),
        ])
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "video.mp4"
            video.write_bytes(b"synthetic")
            with patch.object(bilibili, "_FallbackVideoUploader", factory), \
                 patch.object(bilibili.asyncio, "sleep", new=AsyncMock()):
                result = await bilibili.upload_video(
                    cred=self.credential(),
                    file_path=str(video),
                    title="测试投稿",
                    tags=["测试"],
                )

        self.assertEqual(result["bvid"], "BV-test")
        self.assertEqual(factory.call_count, 2)

    async def test_empty_submit_response_is_not_replayed(self):
        async def ambiguous_submit(uploader):
            uploader.dispatch("PRE_SUBMIT")
            raise TypeError("'NoneType' object is not subscriptable")

        factory = Mock(return_value=FakeUploader(ambiguous_submit))
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "video.mp4"
            video.write_bytes(b"synthetic")
            with patch.object(bilibili, "_FallbackVideoUploader", factory):
                with self.assertRaises(bilibili.BilibiliUploadError) as raised:
                    await bilibili.upload_video(
                        cred=self.credential(),
                        file_path=str(video),
                        title="测试投稿",
                        tags=["测试"],
                    )

        self.assertEqual(factory.call_count, 1)
        self.assertTrue(raised.exception.submit_started)
        self.assertIn("未自动重试以避免重复投稿", str(raised.exception))

    async def test_non_empty_response_error_keeps_real_stage_and_is_not_retried(self):
        async def chunk_failure(uploader):
            uploader.dispatch("CHUNK_FAILED")
            raise RuntimeError("network reset")

        factory = Mock(return_value=FakeUploader(chunk_failure))
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "video.mp4"
            video.write_bytes(b"synthetic")
            with patch.object(bilibili, "_FallbackVideoUploader", factory):
                with self.assertRaises(bilibili.BilibiliUploadError) as raised:
                    await bilibili.upload_video(
                        cred=self.credential(),
                        file_path=str(video),
                        title="测试投稿",
                        tags=["测试"],
                    )

        self.assertEqual(factory.call_count, 1)
        self.assertEqual(raised.exception.event, "CHUNK_FAILED")
        self.assertIn("上传视频分片", str(raised.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
