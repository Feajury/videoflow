"""Offline workbench contracts: no provider, Bilibili requests or real sync."""
import ast
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from datetime import datetime, timedelta

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src/videoflow/manage"
spec = importlib.util.spec_from_file_location("contract", SOURCE / "biliac_contract.py")
contract = importlib.util.module_from_spec(spec)
spec.loader.exec_module(contract)


class ContractTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.reports = Path(temporary.name)
        self.payload = {"status": "success", "trace_id": "run_test", "summary": "offline",
                        "tool_results": [{"tool": name, "success": True} for name in contract.REQUIRED_TOOLS],
                        "artifacts": []}
        for name in contract.REQUIRED_FILES:
            content = b'{"postings": [], "live": []}' if name.endswith("json") else b'# offline report'
            path = self.reports / name
            path.write_bytes(content)
            self.payload["artifacts"].append({"run_id": "run_test", "tool_success": True,
                "relation": "updated", "source_path": str(path), "sha256": hashlib.sha256(content).hexdigest()})

    def test_full_run_and_verified_files_pass(self):
        self.assertIsNone(contract.validate_analysis_outputs(self.payload, self.reports))

    def test_missing_tool_or_failed_tool_rejects(self):
        self.payload["tool_results"].pop()
        self.assertIsNotNone(contract.validate_analysis_outputs(self.payload, self.reports))
        self.payload["tool_results"].append({"tool": "bili_login", "success": False})
        self.assertIsNotNone(contract.validate_analysis_outputs(self.payload, self.reports))

    def test_old_run_and_referenced_outputs_cannot_pass(self):
        for row in self.payload["artifacts"]:
            row["run_id"] = "old_run"
        self.assertIsNotNone(contract.validate_analysis_outputs(self.payload, self.reports))
        for row in self.payload["artifacts"]:
            row.update(run_id="run_test", relation="referenced")
        self.assertIsNotNone(contract.validate_analysis_outputs(self.payload, self.reports))

    def test_changed_outputs_and_malformed_sync_data_reject(self):
        path = self.reports / "side_data_sync.json"
        path.write_bytes(b'{"postings": []}')
        self.assertIsNotNone(contract.validate_analysis_outputs(self.payload, self.reports))
        for row in self.payload["artifacts"]:
            if row["source_path"] == str(path):
                row["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertIsNotNone(contract.validate_analysis_outputs(self.payload, self.reports))

    def run_task(self, payload, exit_code):
        # Extract the real payload coordinator without importing the server.
        source = (SOURCE / "web.py").read_text()
        tree = ast.parse(source)
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_apply_biliac_agent_payload")
        updates = []; sync = Mock(return_value={"ok": True, "output": "offline"})
        record = Mock(return_value="2026-10-05T10:00:00+08:00")
        namespace = {
            "json": json, "os": os, "datetime": datetime,
            "logger": Mock(),
            "_BILIAC_SYNC_JSON_PATH": str(self.reports / "side_data_sync.json"),
            "_set_biliac_state": lambda **values: updates.append(values),
            "validate_analysis_outputs": contract.validate_analysis_outputs,
            "_run_side_postings_sync": sync,
            "_parse_sync_delta": lambda output: {"postings_added": 0},
            "_workbench_sync_detail_names": lambda: {"new_postings": ["新活动"]},
            "_record_workbench_activity_apply": record,
        }
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE / "web.py"), "exec"), namespace)
        payload = dict(payload)
        if exit_code and payload.get("status") == "success":
            payload["status"] = "failed"
        namespace["_apply_biliac_agent_payload"](payload, "analyze")
        return updates, sync, record

    def test_partial_does_not_sync_and_remains_partial(self):
        self.payload.update(status="partial", error={"message": "permission denied"})
        updates, sync, record = self.run_task(self.payload, 1)
        self.assertEqual(updates[-1]["biliac_status"], "partial")
        sync.assert_not_called()
        record.assert_not_called()

    def test_success_without_verified_outputs_does_not_sync(self):
        self.payload["artifacts"] = []
        updates, sync, record = self.run_task(self.payload, 0)
        self.assertEqual(updates[-1]["biliac_status"], "partial")
        sync.assert_not_called()
        record.assert_not_called()

    def test_verified_success_auto_applies_and_binds_run(self):
        updates, sync, record = self.run_task(self.payload, 0)
        sync.assert_called_once_with(dry_run=False)
        record.assert_called_once_with({"postings_added": 0}, posting_names=["新活动"])
        self.assertEqual(updates[-1]["biliac_status"], "success")
        self.assertEqual(updates[-2]["sync_run_id"], "run_test")
        self.assertEqual(updates[-2]["sync_applied_at"], "2026-10-05T10:00:00+08:00")

    def test_today_count_sums_successful_syncs_and_resets_after_midnight(self):
        tree = ast.parse((SOURCE / "web.py").read_text())
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                    and n.name == "_today_workbench_activity_count")
        namespace = {"datetime": datetime}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "web.py", "exec"), namespace)
        state = {"activity_sync_history": [
            {"applied_at": "2026-10-05T09:00:00+08:00", "postings_added": 2},
            {"applied_at": "2026-10-05T15:00:00+08:00", "postings_added": 1},
            {"applied_at": "2026-10-04T23:00:00+08:00", "postings_added": 9},
        ]}
        now = datetime(2026, 10, 5, 18, 0).astimezone()
        self.assertEqual(namespace["_today_workbench_activity_count"](state, now=now), 3)
        tomorrow = datetime(2026, 10, 6, 0, 1).astimezone()
        self.assertEqual(namespace["_today_workbench_activity_count"](state, now=tomorrow), 0)

    def test_today_names_follow_count_and_legacy_fallback(self):
        tree = ast.parse((SOURCE / "web.py").read_text())
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                    and n.name == "_today_workbench_activity_names")
        namespace = {
            "datetime": datetime,
            "_activity_sync_posting_names_for_date": lambda date, limit: ["回退活动"][:limit],
        }
        exec(compile(ast.Module(body=[node], type_ignores=[]), "web.py", "exec"), namespace)
        state = {"activity_sync_history": [
            {"applied_at": "2026-10-05T09:00:00+08:00", "posting_names": ["活动 A", "活动 B"]},
            {"applied_at": "2026-10-05T15:00:00+08:00", "posting_names": ["活动 C"]},
        ]}
        now = datetime(2026, 10, 5, 18, 0).astimezone()
        self.assertEqual(
            namespace["_today_workbench_activity_names"](state, 3, now=now),
            ["活动 A", "活动 B", "活动 C"],
        )
        self.assertEqual(
            namespace["_today_workbench_activity_names"]({}, 1, now=now),
            ["回退活动"],
        )

    def test_dashboard_has_merged_activity_card_and_no_quick_actions(self):
        source = (SOURCE / "web.py").read_text()
        start = source.index("async function renderDashboard()")
        end = source.index("async function refreshWorkbenchCard", start)
        dashboard = source[start:end]
        self.assertIn("活动与投稿排期", dashboard)
        self.assertIn("本日新增活动", dashboard)
        self.assertIn("待规划活动", dashboard)
        self.assertIn("手动查询", dashboard)
        self.assertIn("showWorkbenchNewActivityNames()", dashboard)
        self.assertIn("/side-postings?filter=planning", dashboard)
        self.assertNotIn("快速操作", dashboard)
        self.assertNotIn("确认查看并加入投稿活动", dashboard)
        self.assertNotIn("当前列表", dashboard)
        self.assertNotIn("投稿活动 →", dashboard)
        self.assertNotIn("投稿排期 →", dashboard)

    def test_posting_plan_prompt_requests_a_valid_linked_game(self):
        tree = ast.parse((SOURCE / "web.py").read_text())
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                    and n.name == "_build_posting_plan_prompt")
        namespace = {"json": json}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "web.py", "exec"), namespace)
        prompt = namespace["_build_posting_plan_prompt"](
            {"id": "a1", "activity_id": "1", "name": "永劫无间赛事"},
            {"tougao_screening": {}, "activity_result": {"parsed_info": {}}, "ocr_text": ""},
            ["永劫无间"],
        )
        self.assertIn('"suggested_game"', prompt)
        self.assertIn('"available_games"', prompt)
        self.assertIn("永劫无间", prompt)
        self.assertIn("必须从 available_games 中原样选择", prompt)

    def test_plan_modal_auto_applies_suggestion_and_collapses_ai_details(self):
        source = (SOURCE / "web.py").read_text()
        render_start = source.index("function _renderAISuggestion")
        plan_start = source.index("async function showSidePostingPlan", render_start)
        plan_end = source.index("async function loadPlanningGameOptions", plan_start)
        render_block = source[render_start:plan_start]
        plan_block = source[plan_start:plan_end]
        self.assertIn("<details", render_block)
        self.assertNotIn("<details open", render_block)
        self.assertNotIn("复制建议到编辑区", render_block)
        self.assertIn("forceSuggestion || !hasSavedPlan", plan_block)
        self.assertIn("AI建议已自动填入编辑区", plan_block)
        self.assertIn("/api/side-postings/plan/suggested-game", plan_block)
        self.assertIn("a.ai_suggestion.suggested_game", plan_block)

    def test_game_analysis_normalizes_platform_tags_and_blocklist(self):
        tree = ast.parse((SOURCE / "web.py").read_text())
        names = {"_GAME_TAG_BLOCKLIST", "_normalize_game_analysis_payload"}
        body = [n for n in tree.body if (
            isinstance(n, ast.FunctionDef) and n.name in names
        ) or (
            isinstance(n, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id in names for target in n.targets
            )
        )]
        namespace = {"re": __import__("re")}
        exec(compile(ast.Module(body=body, type_ignores=[]), "web.py", "exec"), namespace)
        result = namespace["_normalize_game_analysis_payload"]("雾影猎人", {
            "platform": "PC 和手游",
            "description": "  黑暗奇幻  PvPvE 搜打撤游戏  ",
            "tags": ["#雾影猎人", "MistfallHunter", "游戏Vlog", "PvPvE", "搜打撤",
                     "黑暗奇幻", "游戏实况", "额外Tag", "第七个Tag"],
        })
        self.assertEqual(result["platform"], "端游/手游")
        self.assertEqual(result["description"], "黑暗奇幻 PvPvE 搜打撤游戏")
        self.assertEqual(result["tags"], [
            "雾影猎人", "MistfallHunter", "PvPvE", "搜打撤", "黑暗奇幻", "额外Tag",
        ])

    def test_planning_modal_contains_add_game_flow_and_immediate_picker_refresh(self):
        source = (SOURCE / "web.py").read_text()
        plan_start = source.index("async function showSidePostingPlan")
        plan_end = source.index("async function loadPlanningGameOptions", plan_start)
        plan_block = source[plan_start:plan_end]
        self.assertIn("planningAddGamePanel", plan_block)
        self.assertIn("_gameMetadataFieldsHTML('planningNewGame')", plan_block)
        self.assertIn("savePlanningNewGame", plan_block)
        refresh_start = source.index("function refreshAllGamePickers")
        refresh_end = source.index("function _normalizeTopicName", refresh_start)
        refresh_block = source[refresh_start:refresh_end]
        self.assertIn("setGamePickerOptions", refresh_block)
        self.assertIn("planningGameType", refresh_block)
        self.assertIn("/api/game-types/analyze", source)
        game_metadata_source = (SOURCE / "game_metadata.py").read_text()
        self.assertIn("游戏Vlog、老三带你玩、游戏实况", game_metadata_source)

    def test_new_attempt_clears_current_statistics_but_keeps_previous(self):
        import threading
        tree = ast.parse((SOURCE / "web.py").read_text())
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_set_biliac_state")
        state = {"sync_delta": {"expired": 60}, "sync_run_id": "old"}
        namespace = {"_WORKBENCH_STATE_LOCK": threading.RLock(),
                     "_load_workbench_state": lambda: state, "_save_workbench_state": Mock()}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "web.py", "exec"), namespace)
        namespace["_set_biliac_state"](biliac_status="running", sync_delta={}, sync_run_id="")
        self.assertEqual(state["sync_delta"], {})
        self.assertEqual(state["sync_run_id"], "")
        self.assertEqual(state["previous_sync_delta"], {"expired": 60})

    def test_diagnostics_after_json_do_not_hide_partial_result(self):
        value = {"status": "partial", "error": {"message": "denied"}}
        text = 'diagnostic\n' + json.dumps(value) + '\nlate native diagnostic\n'
        self.assertEqual(contract.parse_runner_output(text), value)
        self.assertIsNone(contract.parse_runner_output('not json\n{"unrelated":true}'))

    def test_runner_receipts_accept_mixed_message_types(self):
        source = ROOT / "scripts/run_biliac_agent.py"
        node = next(n for n in ast.parse(source.read_text()).body
                    if isinstance(n, ast.FunctionDef) and n.name == "execution_receipts")
        namespace = {}
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec"), namespace)
        loop = SimpleNamespace(history=[
            SimpleNamespace(to_dict=lambda: {"role": "assistant", "tool_calls": [
                {"id": "call", "function": {"name": "bili_fetch_activities"}}]}),
            {"role": "tool", "tool_call_id": "call", "content": "ok"}],
            last_tool_results=[SimpleNamespace(call_id="call", success=True, error_code=None)])
        self.assertEqual(namespace["execution_receipts"](loop),
            [{"tool": "bili_fetch_activities", "success": True, "error_code": None}])

    def test_runner_persists_terminal_payload_atomically(self):
        source = ROOT / "scripts/run_biliac_agent.py"
        tree = ast.parse(source.read_text())
        names = {"_now", "_atomic_write_json", "WorkbenchRunState"}
        body = [n for n in tree.body if (
            isinstance(n, ast.FunctionDef) and n.name in names
        ) or (
            isinstance(n, ast.ClassDef) and n.name in names
        )]
        namespace = {
            "os": os, "json": json, "threading": threading,
            "datetime": datetime,
        }
        exec(compile(ast.Module(body=body, type_ignores=[]), str(source), "exec"), namespace)
        path = self.reports / "run.json"
        state = namespace["WorkbenchRunState"](str(path), "token", "analyze")
        state.write()
        self.assertEqual(json.loads(path.read_text())["status"], "running")
        state.finish("success", {"status": "success", "trace_id": "run_test"})
        persisted = json.loads(path.read_text())
        self.assertEqual(persisted["status"], "success")
        self.assertEqual(persisted["payload"]["trace_id"], "run_test")

    def classify(self, state, record, active_pids, now):
        source = (SOURCE / "web.py").read_text()
        tree = ast.parse(source)
        names = {"_biliac_datetime", "_biliac_record_matches", "_classify_biliac_run"}
        body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
        namespace = {
            "datetime": datetime,
            "timedelta": timedelta,
            "_BILIAC_TOTAL_TIMEOUT_SECONDS": 3600,
            "_BILIAC_HEARTBEAT_STALE_SECONDS": 600,
            "_BILIAC_START_GRACE_SECONDS": 20,
        }
        exec(compile(ast.Module(body=body, type_ignores=[]), str(SOURCE / "web.py"), "exec"), namespace)
        return namespace["_classify_biliac_run"](state, record, active_pids, now)

    def test_stale_running_state_is_recovered_after_restart(self):
        now = datetime.now().astimezone()
        state = {"biliac_status": "running", "biliac_run_token": "token",
                 "biliac_pid": 123, "biliac_started_at": (now - timedelta(minutes=1)).isoformat()}
        self.assertEqual(self.classify(state, {}, [], now)["action"], "stale")

    def test_startup_grace_avoids_false_stale_state(self):
        now = datetime.now().astimezone()
        state = {"biliac_status": "running", "biliac_run_token": "token",
                 "biliac_pid": 0, "biliac_started_at": (now - timedelta(seconds=5)).isoformat()}
        self.assertEqual(self.classify(state, {}, [], now)["action"], "starting")

    def test_live_runner_and_stale_heartbeat_are_distinguished(self):
        now = datetime.now().astimezone()
        state = {"biliac_status": "running", "biliac_run_token": "token",
                 "biliac_pid": 123, "biliac_started_at": (now - timedelta(minutes=2)).isoformat()}
        live = {"token": "token", "pid": 123, "status": "running",
                "heartbeat_at": (now - timedelta(seconds=30)).isoformat()}
        self.assertEqual(self.classify(state, live, [123], now)["action"], "running")
        live["heartbeat_at"] = (now - timedelta(minutes=11)).isoformat()
        decision = self.classify(state, live, [123], now)
        self.assertEqual((decision["action"], decision["reason"]), ("timeout", "heartbeat"))

    def test_total_runtime_is_a_final_timeout(self):
        now = datetime.now().astimezone()
        state = {"biliac_status": "running", "biliac_run_token": "token",
                 "biliac_pid": 123, "biliac_started_at": (now - timedelta(minutes=61)).isoformat()}
        record = {"token": "token", "pid": 123, "status": "running",
                  "heartbeat_at": (now - timedelta(seconds=30)).isoformat()}
        decision = self.classify(state, record, [123], now)
        self.assertEqual((decision["action"], decision["reason"]), ("timeout", "total"))

    def test_terminal_record_is_finalized_after_runner_exit(self):
        now = datetime.now().astimezone()
        state = {"biliac_status": "running", "biliac_run_token": "token",
                 "biliac_pid": 123, "biliac_started_at": (now - timedelta(minutes=2)).isoformat()}
        record = {"token": "token", "pid": 123, "phase": "analyze", "status": "success",
                  "payload": {"status": "success", "trace_id": "run_test"}}
        decision = self.classify(state, record, [], now)
        self.assertEqual(decision["action"], "finalize")
        self.assertEqual(decision["payload"]["trace_id"], "run_test")

    def test_daily_scheduler_does_not_repeat_today_on_restart(self):
        tree = ast.parse((SOURCE / "web.py").read_text())
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_workbench_activity_sync_loop")
        start = Mock(return_value=True)
        def stop_sleep(seconds):
            raise KeyboardInterrupt
        namespace = {"datetime": SimpleNamespace(now=lambda: datetime(2026, 10, 5, 10)),
            "time": SimpleNamespace(sleep=stop_sleep), "logger": Mock(),
            "_load_workbench_state": lambda: {"biliac_started_at": "2026-10-05T09:41:54+08:00"},
            "_start_biliac_agent_task": start, "_reconcile_biliac_state": Mock()}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "web.py", "exec"), namespace)
        with self.assertRaises(KeyboardInterrupt):
            namespace["_workbench_activity_sync_loop"]()
        start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
