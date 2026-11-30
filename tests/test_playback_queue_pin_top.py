"""Tests for pinning a playback queue task to the top."""

import ast
from pathlib import Path
import unittest

from flask import Flask, jsonify, request


SOURCE = Path(__file__).resolve().parents[1] / "src/videoflow/manage/web.py"


class PlaybackQueuePinTopTests(unittest.TestCase):
    def make_client(self, tasks):
        node = next(
            item
            for item in ast.parse(SOURCE.read_text(encoding="utf-8")).body
            if isinstance(item, ast.FunctionDef)
            and item.name == "api_playback_queue_pin_top"
        )
        app = Flask(__name__)
        queue = {"tasks": tasks}
        saved = []
        namespace = {
            "app": app,
            "request": request,
            "jsonify": jsonify,
            "_load_playback_queue": lambda: queue,
            "_save_playback_queue": saved.append,
        }
        exec(
            compile(
                ast.Module(body=[node], type_ignores=[]),
                str(SOURCE),
                "exec",
            ),
            namespace,
        )
        return app.test_client(), queue, saved

    def test_pin_top_moves_task_to_first_and_renumbers_priorities(self):
        client, queue, saved = self.make_client([
            {"id": "t1", "bv": "BV1first", "priority": 1},
            {"id": "t2", "bv": "BV1second", "priority": 2},
            {"id": "t3", "bv": "BV1third", "priority": 3},
        ])

        response = client.post("/api/playback-queue/pin-top", json={"task_id": "t3"})

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["task_id"], "t3")
        self.assertEqual(payload["bv"], "BV1third")
        self.assertEqual([t["id"] for t in queue["tasks"]], ["t3", "t1", "t2"])
        self.assertEqual([t["priority"] for t in queue["tasks"]], [1, 2, 3])
        self.assertEqual(len(saved), 1)

    def test_pin_top_rejects_missing_or_unknown_task(self):
        client, queue, saved = self.make_client([
            {"id": "t1", "bv": "BV1first", "priority": 1},
        ])

        missing_resp = client.post("/api/playback-queue/pin-top", json={})
        self.assertEqual(missing_resp.status_code, 400)
        self.assertFalse(missing_resp.get_json()["ok"])

        not_found_resp = client.post(
            "/api/playback-queue/pin-top", json={"task_id": "unknown"}
        )
        self.assertEqual(not_found_resp.status_code, 404)
        self.assertFalse(not_found_resp.get_json()["ok"])
        self.assertEqual(saved, [])

    def test_web_ui_contains_pin_button_and_handler(self):
        text = SOURCE.read_text(encoding="utf-8")
        self.assertIn("pinQueueTaskToTop", text)
        self.assertIn("/api/playback-queue/pin-top", text)
        self.assertIn(">置顶</button>", text)


if __name__ == "__main__":
    unittest.main()
