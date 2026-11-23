#!/usr/bin/env python3
"""Compare isolated title calls with the running VideoFlow title endpoint."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor


def run_isolated(runs: int) -> list[dict]:
    rows = []
    for index in range(1, runs + 1):
        started = time.monotonic()
        proc = subprocess.run(
            [sys.executable, "scripts/test_llm_connection.py", "--title"],
            capture_output=True,
            text=True,
            timeout=240,
        )
        elapsed = time.monotonic() - started
        output = (proc.stdout + proc.stderr).strip()
        rows.append({"run": index, "elapsed": round(elapsed, 1), "ok": proc.returncode == 0, "output": output[-500:]})
        print(f"isolated {index}/{runs}: {elapsed:.1f}s {'PASS' if proc.returncode == 0 else 'FAIL'}", flush=True)
    return rows


def run_isolated_concurrent(runs: int) -> list[dict]:
    def one(index: int) -> dict:
        started = time.monotonic()
        proc = subprocess.run(
            [sys.executable, "scripts/test_llm_connection.py", "--title"],
            capture_output=True,
            text=True,
            timeout=240,
        )
        elapsed = time.monotonic() - started
        row = {"run": index, "elapsed": round(elapsed, 1), "ok": proc.returncode == 0,
               "output": (proc.stdout + proc.stderr).strip()[-500:]}
        print(f"concurrent {index}/{runs}: {elapsed:.1f}s {'PASS' if row['ok'] else 'FAIL'}", flush=True)
        return row
    with ThreadPoolExecutor(max_workers=runs) as pool:
        return list(pool.map(one, range(1, runs + 1)))


def request_json(url: str, method: str = "GET") -> dict:
    request = urllib.request.Request(url, method=method, data=b"{}" if method == "POST" else None)
    request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))


def run_system(segment_id: str, runs: int) -> list[dict]:
    rows = []
    base = "http://127.0.0.1:5001"
    for index in range(1, runs + 1):
        started = time.monotonic()
        try:
            launch = request_json(f"{base}/api/segment/{segment_id}/title-suggestions", "POST")
            job_id = launch["job_id"]
            result = None
            while time.monotonic() - started < 240:
                time.sleep(2)
                result = request_json(f"{base}/api/segment/title-suggestions/{job_id}")
                if result.get("status") in {"done", "failed"}:
                    break
            ok = bool(result and result.get("status") == "done")
            elapsed = time.monotonic() - started
            rows.append({"run": index, "elapsed": round(elapsed, 1), "ok": ok, "job_id": job_id, "result": result})
            print(f"system   {index}/{runs}: {elapsed:.1f}s {'PASS' if ok else 'FAIL'} job={job_id[:8]}", flush=True)
        except Exception as exc:
            elapsed = time.monotonic() - started
            rows.append({"run": index, "elapsed": round(elapsed, 1), "ok": False, "error": str(exc)})
            print(f"system   {index}/{runs}: {elapsed:.1f}s ERROR {exc}", flush=True)
    return rows


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--segment", default="seg_1783626980_45")
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--isolated-only", action="store_true")
    parser.add_argument("--concurrent-isolated", action="store_true")
    parser.add_argument("--output", default="/tmp/videoflow-title-latency.json")
    args = parser.parse_args()
    isolated = run_isolated_concurrent(args.runs) if args.concurrent_isolated else run_isolated(args.runs)
    system = [] if args.isolated_only else run_system(args.segment, args.runs)
    payload = {"segment": args.segment, "runs": args.runs, "isolated": isolated, "system": system}
    with open(args.output, "w", encoding="utf-8") as output:
        json.dump(payload, output, ensure_ascii=False, indent=2)
    print(f"results={args.output}")
    return 0 if all(row.get("ok") for row in isolated + system) else 1


if __name__ == "__main__":
    raise SystemExit(main())
