#!/usr/bin/env python3
"""计算每个活动的待投稿件数，按到期日分组。

用法:
  python3 scripts/calc_remaining.py                         # 3天内到期
  python3 scripts/calc_remaining.py --days 7                # 7天内
  python3 scripts/calc_remaining.py --all                   # 所有活动
  python3 scripts/calc_remaining.py --deadline 2026-08-31   # 指定截止
  python3 scripts/calc_remaining.py --no-bar                # 不带进度条
  python3 scripts/calc_remaining.py --summary               # 只汇总
"""

import json
import os
import sys
from datetime import datetime, date, timedelta
from collections import defaultdict
from urllib.request import urlopen
from urllib.error import URLError

API_BASE = "http://127.0.0.1:5001"


def api_get(path):
    try:
        with urlopen(f"{API_BASE}{path}", timeout=5) as r:
            return json.loads(r.read())
    except URLError as e:
        print(f"❌ 无法连接管理后台 ({API_BASE}): {e}", file=sys.stderr)
        sys.exit(1)


def main():
    args = sys.argv[1:]
    show_all = "--all" in args
    summary_only = "--summary" in args
    no_bar = "--no-bar" in args
    custom_deadline = None
    days_ahead = 3

    for i, a in enumerate(args):
        if a == "--deadline" and i + 1 < len(args):
            custom_deadline = args[i + 1]
        elif a == "--days" and i + 1 < len(args):
            days_ahead = int(args[i + 1])

    today = date.today()
    today_str = today.isoformat()

    if custom_deadline:
        max_deadline = custom_deadline
    elif show_all:
        max_deadline = "9999-12-31"
    else:
        max_deadline = (today + timedelta(days=days_ahead)).isoformat()

    postings = api_get("/api/side-postings")
    published = api_get("/api/published")
    segments = api_get("/api/segments")

    def in_activity(v, a):
        if not v.get("topic_id"):
            return False
        tids = set(
            t.get("topic_id") for t in (a.get("plan") or []) if t.get("topic_id")
        )
        if v["topic_id"] not in tids:
            return False
        pub_date = ((v.get("upload_result") or {}).get("uploaded_at") or "")[:10]
        if not pub_date:
            return False
        start = (a.get("start_time") or "")[:10]
        end = a.get("deadline") or ""
        if start and pub_date < start:
            return False
        if end and pub_date > end:
            return False
        return True

    def in_topic(v, tid, a):
        if not v.get("topic_id") or v["topic_id"] != tid:
            return False
        pub_date = ((v.get("upload_result") or {}).get("uploaded_at") or "")[:10]
        if not pub_date:
            return False
        start = (a.get("start_time") or "")[:10]
        end = a.get("deadline") or ""
        if start and pub_date < start:
            return False
        if end and pub_date > end:
            return False
        return True

    activities = postings.get("activities", [])

    filtered = []
    for a in activities:
        dl = a.get("deadline", "")
        if dl > max_deadline:
            continue
        if dl < today_str:
            continue
        if a.get("status") in ("不参加", "已完成"):
            continue
        if not a.get("plan"):
            continue
        filtered.append(a)

    if not filtered:
        print("📭 没有符合条件的待投稿活动")
        return

    by_deadline = defaultdict(list)
    for a in filtered:
        by_deadline[a["deadline"]].append(a)

    total_remain = 0

    for idx, dl in enumerate(sorted(by_deadline.keys())):
        items = by_deadline[dl]
        dl_date = datetime.strptime(dl, "%Y-%m-%d").date()
        diff = (dl_date - today).days
        ddl_label = f"{dl} ({diff}天后)" if diff >= 0 else f"{dl} (已过期)"

        if not summary_only and idx > 0:
            print()

        if not summary_only:
            print(f"  ⏰ {ddl_label}")
            print(f"  {'─' * 50}")

        dl_remain = 0
        for a in items:
            plan = a.get("plan") or []
            # 按话题分组，每个话题独立结算剩余量
            groups = {}
            for t in plan:
                tid = t.get("topic_id")
                if not tid:
                    continue
                groups.setdefault(tid, []).append(t)

            req = 0
            remain = 0
            n_sched = 0
            for tid, tiers in groups.items():
                g_max = 0
                for t in tiers:
                    if t.get("type") in ("daily", "periodic"):
                        cnt = t.get("period_count") or t.get("days") or 0
                        total = cnt * (t.get("posts") or 0)
                    else:
                        total = t.get("posts") or 0
                    if total > g_max:
                        g_max = total
                g_posted = sum(1 for v in published if in_topic(v, tid, a))
                g_sched = [
                    s
                    for s in segments
                    if s.get("status") == "ready"
                    and s.get("scheduled_at")
                    and s.get("topic_id") == tid
                ]
                req += g_max
                n_sched += len(g_sched)
                remain += max(0, g_max - g_posted - len(g_sched))

            posted = sum(1 for v in published if in_activity(v, a))
            dl_remain += remain

            if not summary_only:
                icon = "🆕" if a["status"] == "待参加" else "📹"
                sched_str = f" (+{n_sched}定时)" if n_sched else ""

                posted_display = min(posted, req) if req > 0 else posted
                if no_bar:
                    print(
                        f"  {icon} {a['name']:<28} {posted}/{req}{sched_str}  还需 {remain}"
                    )
                else:
                    bar_len = 15
                    filled = round(posted_display / req * bar_len) if req > 0 else 0
                    bar = "█" * filled + "░" * (bar_len - filled)
                    print(
                        f"  {icon} {a['name']:<26} {bar} {posted}/{req}{sched_str}  还需 {remain}"
                    )

        if not summary_only:
            print(f"  {'─' * 50}")
            print(f"  本组还需 {dl_remain} 稿")

        total_remain += dl_remain

    print(f"\n  📊 总计还需投稿: {total_remain} 篇")


if __name__ == "__main__":
    main()
