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
        namespace = {
            "json": json, "os": os, "datetime": datetime,
            "_BILIAC_SYNC_JSON_PATH": str(self.reports / "side_data_sync.json"),
            "_set_biliac_state": lambda **values: updates.append(values),
            "validate_analysis_outputs": contract.validate_analysis_outputs,
            "_run_side_postings_sync": sync, "_parse_sync_delta": lambda output: {"postings_added": 0}}
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE / "web.py"), "exec"), namespace)
        payload = dict(payload)
        if exit_code and payload.get("status") == "success":
            payload["status"] = "failed"
        namespace["_apply_biliac_agent_payload"](payload, "analyze")
        return updates, sync

    def test_partial_does_not_sync_and_remains_partial(self):
        self.payload.update(status="partial", error={"message": "permission denied"})
        updates, sync = self.run_task(self.payload, 1)
        self.assertEqual(updates[-1]["biliac_status"], "partial")
        sync.assert_not_called()

    def test_success_without_verified_outputs_does_not_sync(self):
        self.payload["artifacts"] = []
        updates, sync = self.run_task(self.payload, 0)
        self.assertEqual(updates[-1]["biliac_status"], "partial")
        sync.assert_not_called()

    def test_verified_success_only_runs_dry_run_and_binds_run(self):
        updates, sync = self.run_task(self.payload, 0)
        sync.assert_called_once_with(dry_run=True)
        self.assertEqual(updates[-1]["biliac_status"], "success")
        self.assertEqual(updates[-2]["sync_run_id"], "run_test")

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
