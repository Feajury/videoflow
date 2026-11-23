#!/usr/bin/env python3
"""Run one headless Biliac Agent task for the VideoFlow workbench."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import sys
from dataclasses import asdict


GOLIVE_DIR = "/Users/springmac/code/golive"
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--objective", required=True)
    parser.add_argument("--allowed-tools", required=True)
    args = parser.parse_args()

    os.makedirs(AGENT_DIR, exist_ok=True)
    with open(LOCK_PATH, "w", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({
                "status": "failed",
                "summary": "已有 Biliac 活动分析正在运行",
                "error": {"message": "Biliac workbench lock is already held"},
            }, ensure_ascii=False))
            return 2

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
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if result.status == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
