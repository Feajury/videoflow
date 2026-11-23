"""Deadline-based playback queue scheduling and expiration tests."""

import ast
import datetime as datetime_module
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile
import types
import unittest
import uuid

from flask import Flask, jsonify, request


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src/videoflow/manage/web.py"
PLAYBACK_SCRIPT = ROOT / "scripts/bilibili_play.py"


def extract_functions(path, names, namespace):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    nodes = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    exec(
        compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"),
        namespace,
    )
    return namespace


class PlaybackQueueDeadlineSchedulingTests(unittest.TestCase):
    def make_queue_namespace(self, activities=None):
        namespace = {
            "datetime": datetime_module.datetime,
            "logger": types.SimpleNamespace(warning=lambda *_args, **_kwargs: None),
            "POSTINGS_DATA": activities or [],
            "_refresh_postings_data": lambda: None,
            "re": re,
        }
        return extract_functions(
            SOURCE,
            {
                "_normalize_playback_deadline",
                "_apply_playback_task_deadlines",
                "_playback_task_is_complete",
                "_playback_task_is_expired",
                "_mark_expired_playback_tasks",
                "_playback_task_sort_key",
                "_playback_task_priority_key",
                "_normalize_playback_queue_priorities",
                "_prepare_playback_queue_for_scheduling",
            },
            namespace,
        )

    def test_prepare_preserves_manual_order_and_expires_only_unfinished_tasks(self):
        namespace = self.make_queue_namespace([
            {"id": "activity_late", "deadline": "2026-11-20T23:59:59+08:00"},
        ])
        tasks = [
            {"id": "later", "target": 10, "completed": 0, "status": "pending", "deadline": "2026-11-20", "priority": 1},
            {"id": "today", "target": 10, "completed": 0, "status": "pending", "deadline": "2026-11-14", "priority": 8},
            {"id": "old", "target": 10, "completed": 3, "status": "pending", "activity_id": "activity_late", "priority": 2},
            {"id": "done", "target": 10, "completed": 10, "status": "done", "deadline": "2026-11-01", "priority": 3},
            {"id": "expired", "target": 10, "completed": 4, "status": "pending", "deadline": "2026-11-13", "priority": 4},
            {"id": "manual", "target": 10, "completed": 0, "status": "pending", "priority": 5},
        ]
        queue = {"tasks": tasks}

        changed = namespace["_prepare_playback_queue_for_scheduling"](
            queue,
            today="2026-11-14",
        )

        self.assertTrue(changed)
        self.assertEqual(
            [task["id"] for task in queue["tasks"]],
            ["later", "old", "done", "expired", "manual", "today"],
        )
        self.assertEqual(queue["tasks"][1]["deadline"], "2026-11-20")
        self.assertEqual(queue["tasks"][0]["status"], "pending")
        self.assertEqual(queue["tasks"][3]["status"], "expired")
        self.assertTrue(queue["tasks"][3]["expired_at"])
        self.assertEqual(queue["tasks"][2]["status"], "done")
        self.assertEqual(queue["tasks"][-1]["status"], "pending")
        self.assertEqual(
            [task["priority"] for task in queue["tasks"]],
            [1, 2, 3, 4, 5, 6],
        )

    def test_explicit_deadline_sort_changes_order_only_when_requested(self):
        namespace = self.make_queue_namespace([
            {"id": "activity_late", "deadline": "2026-11-20"},
        ])
        tasks = [
            {"id": "later", "target": 10, "completed": 0, "status": "pending", "deadline": "2026-11-20", "priority": 1},
            {"id": "today", "target": 10, "completed": 0, "status": "pending", "deadline": "2026-11-14", "priority": 2},
            {"id": "old", "target": 10, "completed": 0, "status": "pending", "activity_id": "activity_late", "priority": 3},
            {"id": "done", "target": 10, "completed": 10, "status": "done", "deadline": "2026-11-01", "priority": 4},
            {"id": "expired", "target": 10, "completed": 2, "status": "pending", "deadline": "2026-11-13", "priority": 5},
            {"id": "manual", "target": 10, "completed": 0, "status": "pending", "priority": 6},
        ]
        queue = {"tasks": tasks}
        saved = []
        namespace.update({
            "app": Flask(__name__),
            "jsonify": jsonify,
            "_load_playback_queue": lambda: queue,
            "_save_playback_queue": saved.append,
            "_queue_manager_log": lambda _message: None,
        })
        sort_function = next(
            node for node in ast.parse(SOURCE.read_text(encoding="utf-8")).body
            if isinstance(node, ast.FunctionDef)
            and node.name == "api_playback_queue_sort_by_deadline"
        )
        exec(
            compile(
                ast.Module(body=[sort_function], type_ignores=[]),
                str(SOURCE),
                "exec",
            ),
            namespace,
        )

        @namespace["app"].post("/sort")
        def sort_by_deadline():
            return namespace["api_playback_queue_sort_by_deadline"]()

        response = namespace["app"].test_client().post("/sort")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [task["id"] for task in queue["tasks"]],
            ["today", "later", "old", "manual", "done", "expired"],
        )
        self.assertEqual(
            [task["priority"] for task in queue["tasks"]],
            [1, 2, 3, 4, 5, 6],
        )
        self.assertEqual(saved[-1], queue)

    def test_archive_removes_completed_and_expired_tasks(self):
        namespace = self.make_queue_namespace()
        tasks = [
            {"id": "done", "target": 10, "completed": 10, "status": "done", "deadline": "2026-11-20", "priority": 1},
            {"id": "expired", "target": 10, "completed": 2, "status": "pending", "deadline": "2026-11-13", "priority": 2},
            {"id": "active", "target": 10, "completed": 2, "status": "pending", "deadline": "2026-11-14", "priority": 3},
        ]
        queue = {"tasks": tasks, "archived_tasks": []}
        saved = []
        namespace.update({
            "app": Flask(__name__),
            "jsonify": jsonify,
            "_load_playback_queue": lambda: queue,
            "_save_playback_queue": saved.append,
            "_queue_manager_log": lambda _message: None,
        })
        archive_function = next(
            node for node in ast.parse(SOURCE.read_text(encoding="utf-8")).body
            if isinstance(node, ast.FunctionDef)
            and node.name == "api_playback_queue_archive_done"
        )
        exec(
            compile(
                ast.Module(body=[archive_function], type_ignores=[]),
                str(SOURCE),
                "exec",
            ),
            namespace,
        )

        @namespace["app"].post("/archive")
        def archive():
            return namespace["api_playback_queue_archive_done"]()

        response = namespace["app"].test_client().post("/archive")
        payload = response.get_json()

        self.assertEqual(payload["archived"], 2)
        self.assertEqual(payload["archived_done"], 1)
        self.assertEqual(payload["archived_expired"], 1)
        self.assertEqual([task["id"] for task in queue["tasks"]], ["active"])
        self.assertEqual(
            {task["id"] for task in queue["archived_tasks"]},
            {"done", "expired"},
        )
        self.assertEqual(saved[-1], queue)


class PlaybackWorkerDeadlineTests(unittest.TestCase):
    class Entry:
        def __init__(self, url, bv, target=10):
            self.url = url
            self.bv = bv
            self.target = target
            self.played = 0
            self.task_id = bv
            self.queue_completed = 0
            self.blocked = False

    def make_script_namespace(self, queue_path):
        namespace = {
            "datetime": datetime_module.datetime,
            "json": json,
            "os": os,
            "re": re,
            "fcntl": fcntl,
            "uuid": uuid,
            "VideoEntry": self.Entry,
            "normalize_url": lambda bv: f"https://example.test/{bv}",
            "device_id": "test-device",
            "queue_manager_log": lambda _message: None,
            "refresh_dynamic_entries": None,
            "record_queue_success": None,
            "_queue_path": queue_path,
        }
        return extract_functions(
            PLAYBACK_SCRIPT,
            {
                "normalize_task_deadline",
                "task_deadline_passed",
                "playback_task_sort_key",
                "refresh_dynamic_entries",
                "record_queue_success",
            },
            namespace,
        )

    def test_worker_refresh_excludes_expired_and_follows_manual_priority(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            queue_path = os.path.join(temp_dir, "playback_queue.json")
            Path(queue_path).write_text(
                json.dumps({
                    "active_task_limit": 5,
                    "tasks": [
                        {"id": "later", "bv": "BV1later", "target": 10, "completed": 0, "status": "pending", "deadline": "2030-01-20", "priority": 1},
                        {"id": "today", "bv": "BV1today", "target": 10, "completed": 0, "status": "pending", "deadline": datetime_module.datetime.now().astimezone().date().isoformat(), "priority": 9},
                        {"id": "old", "bv": "BV1old", "target": 10, "completed": 0, "status": "pending", "deadline": "2020-01-01", "priority": 2},
                        {"id": "expired", "bv": "BV1expired", "target": 10, "completed": 0, "status": "expired", "deadline": "2030-01-01", "priority": 3},
                    ],
                }),
                encoding="utf-8",
            )
            namespace = self.make_script_namespace(queue_path)

            entries = namespace["refresh_dynamic_entries"]([], queue_path)

            self.assertEqual([entry.bv for entry in entries], ["BV1later", "BV1today"])

    def test_success_after_deadline_marks_expired_without_incrementing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            queue_path = os.path.join(temp_dir, "playback_queue.json")
            Path(queue_path).write_text(
                json.dumps({
                    "tasks": [{
                        "id": "task_old",
                        "bv": "BV1old",
                        "target": 10,
                        "completed": 3,
                        "status": "running",
                        "deadline": "2020-01-01",
                    }],
                }),
                encoding="utf-8",
            )
            namespace = self.make_script_namespace(queue_path)
            entry = self.Entry("https://example.test/BV1old", "BV1old")
            entry.task_id = "task_old"

            namespace["record_queue_success"](queue_path, entry)

            saved = json.loads(Path(queue_path).read_text(encoding="utf-8"))
            task = saved["tasks"][0]
            self.assertEqual(task["completed"], 3)
            self.assertEqual(task["status"], "expired")
            self.assertEqual(saved.get("playback_events", []), [])


if __name__ == "__main__":
    unittest.main()
