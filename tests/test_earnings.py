"""Offline attribution and persistence checks; never fetch platform earnings."""

import ast
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from flask import Flask

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from videoflow.manage.earnings import attribute_earnings, match_activity, record_id


class AttributionTests(unittest.TestCase):
    activities = [
        {"id": "a", "name": "燕云十六声8月激励征稿", "start_time": "2026-08-01",
         "url": "https://www.bilibili.com/blackboard/era/a.html"},
        {"id": "b", "name": "燕云十六声9月激励计划", "start_time": "2026-09-01",
         "url": "https://www.bilibili.com/blackboard/era/b.html"},
    ]

    def test_keywords_punctuation_and_fuzzy_typo(self):
        self.assertEqual(match_activity({"activity_name": "活动奖励-《燕云十六声》8月激励征稿-瓜分1"}, self.activities), "a")
        activities = [{"id": "x", "name": "蛋仔派对跟着蛋仔浪一夏创作激励计划"}]
        self.assertEqual(match_activity({"activity_name": "蛋仔派对跟着蛋仔浪一厦激励计划-勤奋奖"}, activities), "x")

    def test_other_campaigns_and_ambiguous_matches_stay_blank(self):
        activities = [{"id": "x", "name": "明日方舟终末地UP主应援计划-向渊行"}]
        self.assertEqual(match_activity({"activity_name": "明日方舟终末地UP主应援计划-春晓时-基础奖"}, activities), "")
        self.assertEqual(match_activity({"activity_name": "明日方舟—7月丛林症结—直播基础奖"}, [{"id": "x", "name": "明日方舟仙术杯"}]), "")
        duplicate = [dict(self.activities[0], id="x"), dict(self.activities[0], id="y")]
        self.assertEqual(match_activity({"activity_name": self.activities[0]["name"]}, duplicate), "")
        self.assertEqual(match_activity({"activity_name": "燕云十六声7月激励计划"}, self.activities), "")

    def test_future_activity_does_not_receive_old_payout(self):
        self.assertEqual(match_activity({"activity_name": self.activities[0]["name"], "time": 1}, self.activities), "")

    def test_manual_choice_blank_and_cent_totals(self):
        records = [dict(orderNo="1", activity_name=self.activities[0]["name"], amount=101),
                   dict(orderNo="2", activity_name=self.activities[0]["name"], amount=202),
                   dict(orderNo="3", activity_name=self.activities[0]["name"], amount=10)]
        bindings = {record_id(records[1]): "b", record_id(records[2]): ""}
        items, totals, counts = attribute_earnings(records, self.activities, bindings)
        self.assertEqual(totals, {"a": 101, "b": 202})
        self.assertEqual(counts, {"a": 1, "b": 1})
        self.assertEqual(items[2]["match_source"], "manual")
        self.assertEqual(items[2]["linked_activity_id"], "")
        self.assertEqual(items[0]["linked_activity_url"], self.activities[0]["url"])
        refreshed = dict(records[1], amount=999, activity_name="平台修正名称")
        self.assertEqual(attribute_earnings([refreshed], self.activities, bindings)[0][0]["linked_activity_id"], "b")

    def test_fallback_identity_and_removed_activity(self):
        record = dict(activity_name="无订单号", amount=123, time=456)
        self.assertEqual(record_id(record), record_id(dict(record, unrelated=True)))
        self.assertNotEqual(record_id(record), record_id(dict(record, amount=124)))
        items, totals, _ = attribute_earnings([record], [], {record_id(record): "removed"})
        self.assertEqual(items[0]["linked_activity_id"], "removed")
        self.assertEqual(totals, {})


class EarningsApiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.record = {"orderNo": "test", "activity_name": "燕云十六声8月激励征稿-参与奖", "amount": 123}
        cache = root / "cache.json"
        cache.write_text(json.dumps([self.record]), encoding="utf-8")
        self.bindings = root / "bindings.json"
        self.session = Mock(return_value=object())
        # Compile the real routes without importing server logging or background services.
        source = Path(__file__).resolve().parents[1] / "src/videoflow/manage/web.py"
        names = {"_earnings_bindings_load", "_attributed_earnings", "_earnings_response", "api_earnings_binding",
                 "_earnings_cache_load", "api_earnings_shell", "api_side_postings"}
        nodes = [n for n in ast.parse(source.read_text()).body if isinstance(n, ast.FunctionDef) and n.name in names]
        from flask import jsonify, request
        self.namespace = {"app": Flask(__name__), "jsonify": jsonify, "request": request,
                          "os": os, "json": json, "time": time, "record_id": record_id,
                          "attribute_earnings": attribute_earnings, "_refresh_postings_data": Mock(),
                          "_load_side_postings_status": Mock(return_value={}), "_earnings_session": self.session,
                          "_EARNINGS_BINDINGS_LOCK": threading.RLock(), "POSTINGS_DATA": AttributionTests.activities,
                          "_EARNINGS_CACHE_PATH": str(cache), "_EARNINGS_BINDINGS_PATH": str(self.bindings)}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), self.namespace)
        self.client = self.namespace["app"].test_client()

    def test_cached_read_save_unlink_and_activity_totals(self):
        response = self.client.get("/api/earnings/shell").get_json()
        self.assertEqual(response["items"][0]["linked_activity_id"], "a")
        self.assertEqual(response["items"][0]["linked_activity_url"], AttributionTests.activities[0]["url"])
        self.assertEqual(response["activities"][0]["url"], AttributionTests.activities[0]["url"])
        self.session.assert_not_called()
        key = response["items"][0]["earning_id"]
        for activity_id, expected in (("b", {"a": 0, "b": 123}), ("", {"a": 0, "b": 0})):
            saved = self.client.post("/api/earnings/binding", json={"earning_id": key, "activity_id": activity_id})
            self.assertEqual(saved.status_code, 200)
            self.assertEqual(json.loads(self.bindings.read_text())[key], activity_id)
            reread = self.client.get("/api/earnings/shell").get_json()
            self.assertEqual(reread["items"][0]["linked_activity_id"], activity_id)
            expected_url = AttributionTests.activities[1]["url"] if activity_id == "b" else ""
            self.assertEqual(reread["items"][0]["linked_activity_url"], expected_url)
            activities = self.client.get("/api/side-postings").get_json()["activities"]
            self.assertEqual({a["id"]: a["earnings_total"] for a in activities}, expected)

    def test_invalid_ids_do_not_write(self):
        for body, status in (({}, 400), ({"earning_id": "order:test", "activity_id": "invalid"}, 404),
                             ({"earning_id": "missing", "activity_id": "a"}, 404)):
            self.assertEqual(self.client.post("/api/earnings/binding", json=body).status_code, status)
        self.assertFalse(self.bindings.exists())

    def test_earnings_table_exposes_safe_activity_link(self):
        source = (Path(__file__).resolve().parents[1] / "src/videoflow/manage/web.py").read_text()
        self.assertIn("linked_activity_url", source)
        self.assertIn("function _earnActivityLink", source)
        self.assertIn("打开 B站活动", source)
        self.assertIn("rel=\"noopener noreferrer\"", source)

    def test_full_platform_refresh_keeps_manual_choice(self):
        key = record_id(self.record)
        self.client.post("/api/earnings/binding", json={"earning_id": key, "activity_id": "b"})
        updated = dict(self.record, activity_name="平台更正名称", amount=321)
        sync = Mock(return_value=([updated], 1))
        with patch.dict(self.namespace, {"_earnings_full_sync": sync}):
            response = self.client.post("/api/earnings/shell", json={"full": True}).get_json()
        self.assertTrue(response["ok"])
        self.assertEqual(response["items"][0]["linked_activity_id"], "b")
        self.assertEqual(response["items"][0]["amount"], 321)


if __name__ == "__main__":
    unittest.main()
