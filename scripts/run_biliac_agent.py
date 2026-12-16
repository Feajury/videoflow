#!/usr/bin/env python3
"""Run one headless Biliac Agent task for the VideoFlow workbench."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import sys
import threading
from dataclasses import asdict
from datetime import datetime


GOLIVE_DIR = os.environ.get(
    "GOLIVE_DIR",
    os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "golive")),
)
AGENT_DIR = os.path.join(GOLIVE_DIR, "bilibili_activity_agent")
LOCK_PATH = os.path.join(AGENT_DIR, ".videoflow-workbench.lock")
for path in (GOLIVE_DIR, AGENT_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

from agent_protocol import TaskEnvelope
from bilibili_activity_agent.agent import BilibiliActivityAgent


def execution_receipts(loop):
    # Tool messages are dictionaries; assistant/user messages may be dataclasses.
    messages = [m.to_dict() if hasattr(m, "to_dict") else m for m in loop.history]
    names = {call["id"]: call["function"]["name"]
             for message in messages for call in (message.get("tool_calls") or [])}
    return [{"tool": names.get(row.call_id), "success": row.success,
             "error_code": row.error_code} for row in loop.last_tool_results]


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _atomic_write_json(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = f"{path}.{os.getpid()}.tmp"
    with open(temporary, "w", encoding="utf-8") as output:
        json.dump(payload, output, ensure_ascii=False)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)


class WorkbenchRunState:
    """Persist runner heartbeats and the final result across service restarts."""

    def __init__(self, path: str, token: str, phase: str):
        self.path = path
        self.token = token
        self.phase = phase
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        self.data = {
            "version": 1,
            "token": token,
            "pid": os.getpid(),
            "phase": phase,
            "status": "running",
            "started_at": _now(),
            "heartbeat_at": _now(),
            "finished_at": "",
            "payload": None,
        }

    def write(self) -> None:
        with self.lock:
            _atomic_write_json(self.path, dict(self.data))

    def start_heartbeat(self, interval: float = 30) -> None:
        self.write()

        def heartbeat() -> None:
            while not self.stop.wait(interval):
                with self.lock:
                    if self.data.get("status") != "running":
                        return
                    self.data["heartbeat_at"] = _now()
                    _atomic_write_json(self.path, dict(self.data))

        self.thread = threading.Thread(target=heartbeat, name="biliac-heartbeat", daemon=True)
        self.thread.start()

    def finish(self, status: str, payload: dict | None = None) -> None:
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=2)
        self.data.update({
            "status": status,
            "heartbeat_at": _now(),
            "finished_at": _now(),
            "payload": payload,
        })
        self.write()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--objective", required=True)
    parser.add_argument("--allowed-tools", required=True)
    parser.add_argument("--phase", required=True)
    parser.add_argument("--run-token", required=True)
    parser.add_argument("--run-state-path", required=True)
    args = parser.parse_args()

    os.makedirs(AGENT_DIR, exist_ok=True)
    run_state = WorkbenchRunState(args.run_state_path, args.run_token, args.phase)
    run_state.start_heartbeat()
    with open(LOCK_PATH, "w", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            payload = {
                "status": "failed",
                "summary": "已有 Biliac 活动分析正在运行",
                "error": {"message": "Biliac workbench lock is already held"},
            }
            run_state.finish("failed", payload)
            print(json.dumps(payload, ensure_ascii=False))
            return 2

        try:
            agent = BilibiliActivityAgent()
            result = asyncio.run(
                agent.run_task(
                    TaskEnvelope(
                        objective=args.objective,
                        target_agent="bilibili_activity",
                        interaction_mode="delegated",
                        allowed_tools=json.loads(args.allowed_tools),
                    )
                )
            )
            payload = asdict(result)
            payload["tool_results"] = execution_receipts(agent.runtime.agent)
        except Exception as exc:
            payload = {
                "status": "failed",
                "summary": "Biliac runner 异常退出",
                "error": {"message": f"{type(exc).__name__}: {exc}"},
            }
            run_state.finish("failed", payload)
            raise
        run_state.finish(str(payload.get("status") or "failed"), payload)
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if result.status == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
