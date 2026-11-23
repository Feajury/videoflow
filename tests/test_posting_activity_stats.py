"""Offline dashboard counts use saved posting state and attributed earnings."""

import ast
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from flask import Flask, jsonify


class PostingActivityStatsTests(unittest.TestCase):
    def stats(self, activities, saved, earnings):
        source = Path(__file__).resolve().parents[1] / "src/videoflow/manage/web.py"
        node = next(n for n in ast.parse(source.read_text()).body
                    if isinstance(n, ast.FunctionDef) and n.name == "api_stats_posting_activities")
        app = Flask(__name__)
        namespace = {"app": app, "jsonify": jsonify, "POSTINGS_DATA": activities,
                     "datetime": SimpleNamespace(now=lambda: datetime(2026, 11, 4, 12)),
                     "_refresh_postings_data": Mock(), "_load_side_postings_status": lambda: saved,
                     "_earnings_cache_load": Mock(return_value=[]),
                     "_attributed_earnings": Mock(return_value=([], earnings, {}))}
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec"), namespace)
        return app.test_client().get("/api/stats/posting-activities").get_json()

    def test_expired_requires_posting_and_counts_activities_once(self):
        activities = [{"id": str(i), "deadline": "2026-11-03"} for i in range(6)]
        saved = {"0": "不参加", "1": "待参加", "2": "已投稿", "3": "投稿条件已达标",
                 "4": {"status": "刷播完成"}, "5": {"status": "已完成"}}
        stats = self.stats(activities, saved, {"0": 10, "2": 200, "4": 1, "removed": 999})
        self.assertEqual(stats["expired"], 4)
        self.assertEqual(stats["with_earnings"], 3)
        self.assertEqual(stats["expired_without_earnings"], 2)
        self.assertEqual(stats["posted"], 0)

    def test_today_and_undated_activities_are_not_expired(self):
        activities = [{"id": "today", "deadline": "2026-11-04"},
                      {"id": "future", "deadline": "2026-11-05"}, {"id": "undated"}]
        saved = {a["id"]: {"status": "已投稿"} for a in activities}
        stats = self.stats(activities, saved, {"today": 100})
        self.assertEqual(stats, {"pending": 0, "posted": 3, "expired": 0, "no_plan": 0,
                                 "with_earnings": 1, "expired_without_earnings": 0})

    def test_missing_zero_and_negative_earnings_are_no_earnings(self):
        activities = [{"id": str(i), "deadline": "2026-11-01"} for i in range(3)]
        stats = self.stats(activities, {str(i): "已投稿" for i in range(3)}, {"1": 0, "2": -1})
        self.assertEqual(stats["with_earnings"], 0)
        self.assertEqual(stats["expired_without_earnings"], 3)

    def test_pending_planning_and_legacy_status_still_work(self):
        activities = [{"id": str(i), "deadline": "2026-11-10"} for i in range(4)]
        saved = {"0": "待参加", "1": {"status": "待参加", "plan": [{"topic_id": 1}]},
                 "2": "不参加", "3": "已投稿"}
        stats = self.stats(activities, saved, {})
        self.assertEqual(stats["pending"], 2)
        self.assertEqual(stats["no_plan"], 1)
        self.assertEqual(stats["posted"], 1)


if __name__ == "__main__":
    unittest.main()
