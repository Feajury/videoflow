"""Manual playback targets represent new plays, not the final Bilibili total."""

import ast
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import unittest

from flask import Flask, jsonify, request


SOURCE = Path(__file__).resolve().parents[1] / "src/videoflow/manage/web.py"
PLAYBACK_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/bilibili_play.py"


class ManualPlaybackTargetTests(unittest.TestCase):
    def make_client(self, initial_views):
        node = next(
            item
            for item in ast.parse(SOURCE.read_text()).body
            if isinstance(item, ast.FunctionDef)
            and item.name == "api_playback_queue_add"
        )
        app = Flask(__name__)
        queue = {"tasks": []}
        saved = []
        namespace = {
            "app": app,
            "request": request,
            "jsonify": jsonify,
            "datetime": __import__("datetime").datetime,
            "_load_playback_queue": lambda: queue,
            "_save_playback_queue": saved.append,
            "_get_bilibili_view_counts": lambda _bvids: initial_views,
            "_generate_task_id": lambda: "task_test",
        }
        exec(
            compile(
                ast.Module(body=[node], type_ignores=[]),
                str(SOURCE),
                "exec",
            ),
            namespace,
        )

        @app.post("/api/playback-queue/add")
        def add_playback_task():
            return namespace["api_playback_queue_add"]()

        return app.test_client(), queue, saved

    def test_manual_target_is_not_reduced_by_existing_views(self):
        client, queue, saved = self.make_client({"BV1existing": 279})

        response = client.post(
            "/api/playback-queue/add",
            json={"bv": "BV1existing", "target": 30},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["actual_target"], 30)
        self.assertEqual(queue["tasks"][0]["target"], 30)
        self.assertEqual(queue["tasks"][0]["completed"], 0)
        self.assertEqual(queue["tasks"][0]["baseline_views"], 279)
        self.assertEqual(queue["tasks"][0]["status"], "pending")
        self.assertEqual(saved, [queue])

    def test_zero_target_is_rejected_instead_of_using_default(self):
        client, queue, saved = self.make_client({})

        response = client.post(
            "/api/playback-queue/add",
            json={"bv": "BV1invalid", "target": 0},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(queue["tasks"], [])
        self.assertEqual(saved, [])


class ManualRateLimitUnlockTests(unittest.TestCase):
    def test_manual_unlock_clears_rate_state_and_restores_queue_task(self):
        task_id = "task_limit"
        bv = "BV1limited"
        with tempfile.TemporaryDirectory() as temp_dir:
            queue_path = os.path.join(temp_dir, "playback_queue.json")
            rate_path = os.path.join(temp_dir, "playback_rate_limit.json")
            queue_state = {
                "tasks": [{
                    "id": task_id,
                    "bv": bv,
                    "target": 393,
                    "completed": 275,
                    "status": "rate_limited",
                    "rate_limited_at": "2026-11-09T12:37:03+08:00",
                    "last_error": "该 BV 已达到 24 小时刷播上限",
                    "priority": 1,
                }],
            }
            rate_state = {
                "reservations": [
                    {"id": f"r{i}", "bv": bv, "at": 1000 + i}
                    for i in range(200)
                ] + [{"id": "other", "bv": "BV1other", "at": 1200}],
                "cooldowns": {bv: 1199, "BV1other": 1200},
            }
            Path(queue_path).write_text(json.dumps(queue_state), encoding="utf-8")
            Path(rate_path).write_text(json.dumps(rate_state), encoding="utf-8")

            tree = ast.parse(SOURCE.read_text())
            function_names = {
                "_normalize_playback_deadline",
                "_playback_task_is_complete",
                "_playback_task_is_expired",
                "_playback_task_sort_key",
                "_playback_task_priority_key",
                "_normalize_playback_queue_priorities",
                "_write_playback_queue_unlocked",
                "_clear_playback_rate_limit_state",
                "api_playback_queue_manual_unlock",
            }
            nodes = [
                node for node in tree.body
                if isinstance(node, ast.FunctionDef) and node.name in function_names
            ]
            app = Flask(__name__)
            namespace = {
                "app": app,
                "fcntl": fcntl,
                "json": json,
                "jsonify": jsonify,
                "os": os,
                "re": re,
                "tempfile": tempfile,
                "threading": threading,
                "datetime": datetime.datetime,
                "_PLAYBACK_QUEUE_PATH": queue_path,
                "_PLAYBACK_RATE_LIMIT_PATH": rate_path,
                "_load_playback_queue": lambda: json.loads(
                    Path(queue_path).read_text(encoding="utf-8")
                ),
                "_queue_manager_log": lambda _message: None,
            }
            exec(
                compile(
                    ast.Module(body=nodes, type_ignores=[]),
                    str(SOURCE),
                    "exec",
                ),
                namespace,
            )

            @app.post("/api/playback-queue/manual-unlock/<task_id>")
            def manual_unlock(task_id):
                return namespace["api_playback_queue_manual_unlock"](task_id)

            response = app.test_client().post(
                f"/api/playback-queue/manual-unlock/{task_id}"
            )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json()["cleared"], 200)
            saved_queue = json.loads(Path(queue_path).read_text(encoding="utf-8"))
            saved_task = saved_queue["tasks"][0]
            self.assertEqual(saved_task["status"], "pending")
            self.assertEqual(saved_task["completed"], 275)
            self.assertIsNone(saved_task["rate_limited_at"])
            self.assertTrue(saved_task["manual_unlock_at"])
            saved_rate = json.loads(Path(rate_path).read_text(encoding="utf-8"))
            self.assertEqual(
                saved_rate["reservations"],
                [{"id": "other", "bv": "BV1other", "at": 1200}],
            )
            self.assertEqual(saved_rate["cooldowns"], {"BV1other": 1200})

    def test_worker_removes_local_block_after_manual_unlock(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            queue_path = os.path.join(temp_dir, "playback_queue.json")
            Path(queue_path).write_text(
                json.dumps({
                    "active_task_limit": 5,
                    "tasks": [{
                        "id": "task_limit",
                        "bv": "BV1limited",
                        "target": 393,
                        "completed": 275,
                        "status": "pending",
                        "manual_unlock_at": "2026-11-09T14:30:00+08:00",
                        "priority": 1,
                    }],
                }),
                encoding="utf-8",
            )
            node = next(
                item
                for item in ast.parse(PLAYBACK_SCRIPT.read_text()).body
                if isinstance(item, ast.FunctionDef)
                and item.name == "refresh_dynamic_entries"
            )
            helper_nodes = [
                item
                for item in ast.parse(PLAYBACK_SCRIPT.read_text()).body
                if isinstance(item, ast.FunctionDef)
                and item.name in {
                    "normalize_task_deadline",
                    "task_deadline_passed",
                    "playback_task_sort_key",
                }
            ]

            class Entry:
                def __init__(self, url, bv, target):
                    self.url = url
                    self.bv = bv
                    self.target = target
                    self.played = 0
                    self.task_id = None
                    self.queue_completed = 0

            blocked = {"BV1limited"}
            namespace = {
                "datetime": datetime.datetime,
                "json": json,
                "re": re,
                "VideoEntry": Entry,
                "normalize_url": lambda bv: f"https://example.test/{bv}",
            }
            exec(
                compile(
                    ast.Module(body=[*helper_nodes, node], type_ignores=[]),
                    str(PLAYBACK_SCRIPT),
                    "exec",
                ),
                namespace,
            )
            entries = namespace["refresh_dynamic_entries"](
                [],
                queue_path,
                blocked_bvs=blocked,
            )

            self.assertEqual(blocked, set())
            self.assertEqual([entry.bv for entry in entries], ["BV1limited"])
            self.assertEqual(entries[0].target, 118)


if __name__ == "__main__":
    unittest.main()
