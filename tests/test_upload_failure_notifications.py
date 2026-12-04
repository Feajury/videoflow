"""Offline upload-failure notification checks; no real posts or messages."""
import ast
from datetime import datetime
from pathlib import Path
import re
from types import SimpleNamespace
import traceback
import unittest
from unittest.mock import Mock

from flask import Flask, jsonify, request

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src/videoflow/manage/web.py"


class UploadFailureNotificationTests(unittest.TestCase):
    def setUp(self):
        self.segment = {
            "id": "segment-test", "status": "ready", "game_type": "明日方舟终末地",
            "number": 35, "full_name": "private-file-title", "file_name": "private.mp4",
            "file_path": "/private/secret/video.mp4", "tags": ["终末地"],
            "type_id": 1008, "topic_id": 1325166, "mission_id": 4069834,
            "scheduled_at": "2026-10-07T09:24:12", "upload_result": None,
        }
        self.app = Flask(__name__)
        self.clock = Mock()
        self.clock.monotonic.return_value = 100.0
        self.env = {
            "datetime": datetime, "time": self.clock, "re": re, "traceback": traceback,
            "logger": Mock(),
            "_UPLOAD_FAILURE_NOTICES": {}, "_send_feishu": Mock(return_value=True),
            "_log_upload": Mock(), "app": self.app, "request": request, "jsonify": jsonify,
            "load_segments": Mock(side_effect=lambda: [self.segment]),
            "save_segments": Mock(), "_load_golive_cookies": Mock(return_value={
                "SESSDATA": "test-only", "bili_jct": "test-only"}),
            "os": SimpleNamespace(path=SimpleNamespace(isfile=Mock(return_value=True))),
            "type2_to_tid": Mock(return_value=4), "LocalCredential": Mock(),
            "resolve_upload_title": Mock(return_value=("推荐标题", "test")),
            "_ensure_scheduled_upload_cover": Mock(return_value="/test/cover.jpg"),
            "_resolve_topic_mission_id": Mock(return_value=4069834),
            "upload_video_sync": Mock(return_value={"bvid": "BV-test", "aid": 1}),
        }
        names = {"_notify_upload_failure", "api_upload", "_trigger_scheduled_upload"}
        nodes = []
        for node in ast.parse(SOURCE.read_text()).body:
            if isinstance(node, ast.FunctionDef) and node.name in names:
                node.decorator_list = []
                nodes.append(node)
        self.assertEqual(len(nodes), len(names))
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), self.env)

    def manual(self):
        with self.app.test_request_context("/api/upload", method="POST",
                                          json={"segment_id": "segment-test"}):
            return self.env["api_upload"]().get_json()

    def scheduled(self):
        self.env["_trigger_scheduled_upload"]("segment-test")

    def message(self):
        self.env["_send_feishu"].assert_called_once()
        return self.env["_send_feishu"].call_args.args[0]

    def test_failed_manual_and_scheduled_uploads_restore_state_and_notify(self):
        for source in ("manual", "scheduled"):
            with self.subTest(source=source):
                self.setUp()
                self.env["upload_video_sync"].side_effect = ValueError("tags 不合法或者多于 10 个")
                if source == "manual":
                    result = self.manual()
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["error"], "tags 不合法或者多于 10 个")
                else:
                    self.scheduled()
                text = self.message()
                self.assertIn("明日方舟终末地35", text)
                self.assertIn("标签为空、不合法或超过10个", text)
                self.assertIn("失败时间", text)
                self.assertIn("计划时间：2026-10-07T09:24:12", text)
                self.assertEqual(self.segment["status"], "ready")
                self.assertIsNone(self.segment["scheduled_at"])
                self.assertNotIn("upload_started_at", self.segment)
                self.env["save_segments"].assert_called()
                self.assertTrue(any(
                    "Traceback (most recent call last)" in str(call.args[0])
                    for call in self.env["_log_upload"].call_args_list
                ))

    def test_success_does_not_send_failure_notification(self):
        for source in ("manual", "scheduled"):
            with self.subTest(source=source):
                self.setUp()
                if source == "manual":
                    self.assertTrue(self.manual()["ok"])
                else:
                    self.scheduled()
                self.env["_send_feishu"].assert_not_called()
                self.assertEqual(self.segment["status"], "uploaded")

    def test_preflight_failures_do_not_upload_and_do_notify(self):
        for source in ("manual", "scheduled"):
            for failure in ("cookie", "file", "tags"):
                with self.subTest(source=source, failure=failure):
                    self.setUp()
                    if failure == "cookie":
                        self.env["_load_golive_cookies"].return_value = {}
                    elif failure == "file":
                        self.env["os"].path.isfile.return_value = False
                    else:
                        self.segment["tags"] = []
                    if source == "manual":
                        self.assertFalse(self.manual()["ok"])
                    else:
                        self.scheduled()
                    self.message()
                    self.env["upload_video_sync"].assert_not_called()

    def test_cover_failure_notifies(self):
        self.env["_ensure_scheduled_upload_cover"].side_effect = RuntimeError("ffmpeg failed")
        self.scheduled()
        self.assertIn("封面生成失败", self.message())
        self.env["upload_video_sync"].assert_not_called()

    def test_repeated_preflight_error_throttled_but_changed_error_notifies(self):
        self.env["_load_golive_cookies"].return_value = {}
        self.scheduled()
        self.scheduled()
        self.env["_send_feishu"].assert_called_once()
        self.env["_load_golive_cookies"].return_value = {"SESSDATA": "test", "bili_jct": "test"}
        self.env["os"].path.isfile.return_value = False
        self.scheduled()
        self.assertEqual(self.env["_send_feishu"].call_count, 2)
        self.clock.monotonic.return_value = 1901.0
        self.scheduled()
        self.assertEqual(self.env["_send_feishu"].call_count, 3)

    def test_each_new_upload_attempt_notifies(self):
        self.env["upload_video_sync"].side_effect = ValueError("tags error")
        self.scheduled()
        self.scheduled()
        self.assertEqual(self.env["_send_feishu"].call_count, 2)

    def test_notification_exception_does_not_replace_upload_error(self):
        self.env["_send_feishu"].side_effect = RuntimeError("notification unavailable")
        self.env["upload_video_sync"].side_effect = ValueError("tags error")
        self.assertEqual(self.manual()["error"], "tags error")
        self.assertEqual(self.segment["status"], "ready")

    def test_raw_errors_and_local_metadata_are_not_exported(self):
        self.env["_notify_upload_failure"](
            "segment-test", "tags error SESSDATA=secret https://private /private/secret/video.mp4",
            "定时上传", self.segment)
        text = self.message()
        for private in ("SESSDATA", "secret", "https://private", "private-file-title",
                        "/private/", "segment-test"):
            self.assertNotIn(private, text)

    def test_safe_error_categories(self):
        for error, category in (
            ("Cookie missing", "登录凭证"), ("Request timed out", "超时"),
            ("HTTP 429", "限流"), ("Connection refused", "网络连接"),
            ("B站上传接口返回空响应", "空响应"),
            ("code=-101 private details", "错误码：-101"),
        ):
            with self.subTest(error=error):
                self.env["_send_feishu"].reset_mock()
                self.env["_notify_upload_failure"]("segment-test", error, "定时上传", self.segment)
                self.assertIn(category, self.message())

    def test_stale_scheduler_call_does_not_notify(self):
        self.segment["status"] = "uploaded"
        self.scheduled()
        self.env["_send_feishu"].assert_not_called()
        self.env["upload_video_sync"].assert_not_called()


if __name__ == "__main__":
    unittest.main()
