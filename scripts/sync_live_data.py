#!/usr/bin/env python3
"""
Sync knowledge base live streaming activity data to side_data.py.

Supports two data sources:
  --source markdown (default legacy): Parses 直播执行计划.md
  --source json: Reads side_data_sync.json from bilibili_activity_agent

Merges with existing LIVE_DATA/POSTINGS_DATA, preserving expired activities
and human-curated statuses.
"""

import argparse
import ast
import json
import os
import re
import shutil
from datetime import date
from pathlib import Path

# === Paths ===
_REPO_ROOT = Path(__file__).resolve().parents[1]
SIDE_DATA_PATH = Path(os.environ.get("VIDEOFLOW_SIDE_DATA_PATH", str(_REPO_ROOT / "data" / "side_data.py")))
KNOWLEDGE_LIVE = Path(os.environ.get("KNOWLEDGE_MAP_DIR", str(_REPO_ROOT.parent / "knowledgeMap"))) / "副业" / "直播执行计划.md"
SIDE_DATA_SYNC_JSON = Path(os.environ.get("GOLIVE_DIR", str(_REPO_ROOT.parent / "golive"))) / "bilibili_activity_agent" / "ai_analysis_reports" / "side_data_sync.json"
BACKUP_SUFFIX = date.today().strftime("%Y-%m-%d")

# === Helpers: Extract game name from activity name ===


def extract_game_name(activity_name: str) -> str:
    """
    Extract game name from activity name.
    Rules:
    - Take the part before the first space
    - Remove trailing suffixes like "UP主应援计划", "创作者激励计划", "激励计划", "创作激励"
    """
    # Try to match common suffixes first
    suffixes = [
        "UP主应援计划", "创作者激励计划", "激励计划", "创作激励活动",
        "创作激励", "7月激励计划",
    ]
    # Remove suffix if present
    name = activity_name
    for suffix in suffixes:
        idx = name.find(suffix)
        if idx != -1:
            name = name[:idx]
            break

    # Take the first space-separated part
    first_part = name.split()[0] if name.split() else name
    # Clean up special characters at end
    first_part = first_part.rstrip("–-— ")

    if not first_part:
        # Fallback: take the whole name before first space
        first_part = activity_name.split()[0] if activity_name.split() else activity_name

    return first_part


# === Helper: Read existing side_data.py ===


def read_side_data(path: Path):
    """Read side_data.py, extract POSTINGS_DATA and LIVE_DATA as Python objects."""
    content = path.read_text(encoding="utf-8")

    def _extract_section(start_marker: str) -> str | None:
        """Extract a [...] section from content after start_marker."""
        start = content.find(start_marker)
        if start == -1:
            return None
        start += len(start_marker)
        depth = 1
        pos = start
        while depth > 0 and pos < len(content):
            if content[pos] == "[":
                depth += 1
            elif content[pos] == "]":
                depth -= 1
            pos += 1
        return content[start: pos - 1]

    postings_str = _extract_section("POSTINGS_DATA = [")
    postings_data = _parse_postings_str(postings_str) if postings_str else []

    live_str = _extract_section("LIVE_DATA = [")
    live_data = _parse_live_str(live_str) if live_str else []

    return postings_data, live_data


def _parse_postings_str(s: str) -> list[dict]:
    """Parse POSTINGS_DATA string into list of dicts."""
    items = []
    blocks = re.findall(r"\{\n(.*?)\n  \}", s, re.DOTALL)
    for block in blocks:
        item = {}
        for line in block.strip().split("\n"):
            line = line.strip()
            if not line or line == ",":
                continue
            m = re.match(r'"([^"]+)"\s*:\s*"([^"]*)"', line)
            if m:
                item[m.group(1)] = m.group(2)
                continue
            m = re.match(r'"([^"]+)"\s*:\s*([0-9.]+)', line)
            if m:
                val = m.group(2)
                if "." in val:
                    item[m.group(1)] = float(val)
                else:
                    item[m.group(1)] = int(val)
                continue
            m = re.match(r'"([^"]+)"\s*:\s*(None)', line)
            if m:
                item[m.group(1)] = None
                continue
        items.append(item)
    return items


def _parse_live_str(s: str) -> list[dict]:
    """Parse LIVE_DATA string into list of dicts using ast.literal_eval."""
    stripped = s.strip()
    if not stripped:
        return []
    wrapped = "[" + stripped + "]"
    cleaned = re.sub(r",(\s*[\]\}\)])", r"\1", wrapped)
    try:
        return ast.literal_eval(cleaned)
    except Exception as e:
        print(f"WARNING: Could not parse LIVE_DATA: {e}")
        return []


# === Helper: Parse knowledge base markdown ===


def parse_knowledge_live(path: Path) -> list[dict]:
    """
    Parse 直播执行计划.md and return list of activity dicts.

    Markdown format:
    ## 活动名称
    **活动ID**：4068030 | **链接**：https://...
    **活动周期**：2026-07-10 12:00:00 ~ 2026-07-31 23:59:59
    | 子活动 | 天数要求 | 时长要求 | 瓜分金额 | 性价比 |
    |:---|:---|:---|:---|:---|
    | 直播基础奖 | ≥5天 | ≥10小时 | 60000 | 6000.00 |
    """
    content = path.read_text(encoding="utf-8")
    lines = content.split("\n")
    activities = []

    i = 0
    while i < len(lines):
        line = lines[i].strip()

        # Find activity name (## line)
        if not line.startswith("## "):
            i += 1
            continue

        activity_name = line[3:].strip()

        # Collect activity block lines
        block_lines = []
        i += 1
        while i < len(lines) and not lines[i].strip().startswith("## "):
            block_lines.append(lines[i])
            i += 1
        # Don't increment i here - the outer while will handle the next iteration

        block_text = "\n".join(block_lines)

        # Parse activity ID
        activity_id = None
        m = re.search(r'\*\*活动ID\*\*\s*：\s*(\d+)', block_text)
        if m:
            activity_id = m.group(1)

        # Parse URL
        url = ""
        m = re.search(r'\*\*链接\*\*\s*：\s*(https?://\S+)', block_text)
        if m:
            url = m.group(1)

        # Parse period
        period_start = ""
        period_end = ""
        m = re.search(r'\*\*活动周期\*\*\s*：\s*([\d\- :]+)\s*~\s*([\d\- :]+)', block_text)
        if m:
            period_start = m.group(1).strip()
            period_end = m.group(2).strip()

        # Parse tiers from table
        tiers = []
        in_table = False
        for bline in block_lines:
            stripped = bline.strip()

            # Detect table separator line
            if stripped.startswith("|:---") and "|" in stripped:
                in_table = True
                continue

            if not in_table:
                continue

            if not stripped.startswith("|"):
                continue

            parts = [p.strip() for p in stripped.split("|")]
            # parts[0] is empty, parts[1..5] are the columns
            if len(parts) < 6:
                continue

            tier_name = parts[1]
            days_str = parts[2]
            hours_str = parts[3]
            reward_str = parts[4]
            value_str = parts[5]

            # Parse days: "≥5天" or ">7天" or "≥3天" etc.
            days_required = 0
            m = re.search(r"(\d+)", days_str.replace(">", "≥"))
            if m:
                days_required = int(m.group(1))

            # Parse hours: "≥10小时" or "≥10小时" etc.
            hours_required = 0
            m = re.search(r"(\d+)", hours_str)
            if m:
                hours_required = int(m.group(1))

            # Parse reward
            try:
                reward = int(float(reward_str))
            except ValueError:
                reward = 0

            # Parse value
            try:
                value = float(value_str)
            except ValueError:
                value = 0.0

            tiers.append({
                "name": tier_name,
                "days_required": days_required,
                "hours_required": hours_required,
                "reward": reward,
                "value": value,
            })

        if activity_id:
            game = extract_game_name(activity_name)
            activities.append({
                "activity_id": activity_id,
                "game": game,
                "name": activity_name,
                "url": url,
                "period_start": period_start,
                "period_end": period_end,
                "tiers": tiers,
            })

    return activities


# === Helper: Parse side_data_sync.json ===


def parse_json_side_data(json_path: Path):
    """
    Read side_data_sync.json and return (postings_data, live_data).

    postings_data: list of dicts matching POSTINGS_DATA format
    live_data: list of dicts matching LIVE_DATA format (with tiers)
    """
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    # postings: 直接映射
    postings_data = []
    for p in data.get("postings", []):
        postings_data.append({
            "activity_id": p.get("activity_id", ""),
            "name": p.get("name", ""),
            "url": p.get("url", ""),
            "value": p.get("value", 0),
            "start_time": p.get("start_time", ""),
            "deadline": p.get("deadline", ""),
        })

    # live: game 需要从 name 提取
    live_data = []
    for lv in data.get("live", []):
        live_data.append({
            "activity_id": lv.get("activity_id", ""),
            "game": lv.get("game", extract_game_name(lv.get("name", ""))),
            "name": lv.get("name", ""),
            "url": lv.get("url", ""),
            "period_start": lv.get("period_start", ""),
            "period_end": lv.get("period_end", ""),
            "tiers": lv.get("tiers", []),
        })

    return postings_data, live_data


def merge_postings(existing_postings, new_postings):
    """
    Merge new POSTINGS_DATA into existing, preserving human-curated fields.

    - Match by activity_id
    - Keep existing id, status for matched activities
    - New activities get next sequential id and default status "待参加"
    """
    existing_by_id = {p["activity_id"]: p for p in existing_postings if p.get("activity_id")}
    existing_ids = {p.get("id") for p in existing_postings if p.get("id")}

    # Find max existing id number
    max_id = 0
    for pid in existing_ids:
        try:
            num = int(pid)
            if num > max_id:
                max_id = num
        except (ValueError, TypeError):
            pass

    merged = []
    added = []
    updated = []
    seen_ids = set()

    for new_item in new_postings:
        aid = new_item.get("activity_id", "")
        if aid in existing_by_id:
            # Update existing: preserve id and status
            old = existing_by_id[aid]
            merged.append({
                "id": old.get("id", ""),
                "activity_id": aid,
                "name": new_item.get("name", old.get("name", "")),
                "url": new_item.get("url", old.get("url", "")),
                "value": new_item.get("value", old.get("value", 0)),
                "start_time": new_item.get("start_time", old.get("start_time", "")),
                "deadline": new_item.get("deadline", old.get("deadline", "")),
                "status": old.get("status", "待参加"),
            })
            seen_ids.add(old.get("id"))
            # Check if data changed
            changes = []
            if old.get("name") != new_item.get("name"):
                changes.append("name")
            if old.get("url") != new_item.get("url"):
                changes.append("url")
            if old.get("value") != new_item.get("value"):
                changes.append("value")
            if old.get("deadline") != new_item.get("deadline"):
                changes.append("deadline")
            if changes:
                updated.append({"name": new_item.get("name", ""), "changes": changes})
        else:
            # New activity
            max_id += 1
            merged.append({
                "id": str(max_id),
                "activity_id": aid,
                "name": new_item.get("name", ""),
                "url": new_item.get("url", ""),
                "value": new_item.get("value", 0),
                "start_time": new_item.get("start_time", ""),
                "deadline": new_item.get("deadline", ""),
                "status": "待参加",
            })
            added.append({"name": new_item.get("name", "")})

    # Append any existing items not in new data (preserved as-is)
    for old in existing_postings:
        if old.get("activity_id") not in {p.get("activity_id") for p in new_postings}:
            merged.append(old)

    return merged, added, updated


# === Helper: Write side_data.py ===


def _format_python_structure(obj, indent=0, indent_step=2):
    """Format a Python object as a pretty-printed Python literal string."""
    sp = " " * indent
    sp2 = " " * (indent + indent_step)

    if isinstance(obj, dict):
        if not obj:
            return "{}"
        items = []
        for k, v in obj.items():
            val_str = _format_python_structure(v, indent + indent_step, indent_step)
            items.append(f"{sp2}\"{k}\": {val_str}")
        return "{\n" + ",\n".join(items) + f"\n{sp}}}"
    elif isinstance(obj, list):
        if not obj:
            return "[]"
        items = []
        for item in obj:
            val_str = _format_python_structure(item, indent + indent_step, indent_step)
            items.append(f"{sp2}{val_str}")
        return "[\n" + ",\n".join(items) + f"\n{sp}]"
    elif isinstance(obj, str):
        escaped = obj.replace("\\", "\\\\").replace("\"", "\\\"")
        return f"\"{escaped}\""
    elif isinstance(obj, bool):
        return "True" if obj else "False"
    elif obj is None:
        return "None"
    elif isinstance(obj, (int, float)):
        return str(obj)
    else:
        return repr(obj)


def write_side_data(path: Path, postings_data: list[dict], live_data: list[dict]):
    """Write side_data.py with POSTINGS_DATA and LIVE_DATA."""
    # Format POSTINGS_DATA
    postings_lines = ["POSTINGS_DATA = ["]
    for item in postings_data:
        postings_lines.append("  {")
        for key, value in item.items():
            if isinstance(value, str):
                escaped = value.replace("\\", "\\\\").replace("'", "\\'")
                postings_lines.append(f"    \"{key}\": \"{escaped}\",")
            elif isinstance(value, (int, float)):
                postings_lines.append(f"    \"{key}\": {value},")
            elif value is None:
                postings_lines.append(f"    \"{key}\": None,")
            else:
                import json
                postings_lines.append(f"    \"{key}\": {json.dumps(value)},")
        postings_lines.append("  },")
    postings_lines.append("]")

    postings_str = "\n".join(postings_lines)
    live_str = "LIVE_DATA = " + _format_python_structure(live_data, indent=0)

    full_content = f"""# Auto-generated from knowledge base Markdown files
# Do not edit manually. Regenerate by running the parser.

{postings_str}

{live_str}
"""
    path.write_text(full_content, encoding="utf-8")


# === Main ===


def main():
    parser = argparse.ArgumentParser(description="Sync activity data to side_data.py")
    parser.add_argument(
        "--source", choices=["json", "markdown"], default="json",
        help="Data source: json=bilibili_activity_agent JSON (default), markdown=knowledgeMap markdown"
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="只计算并输出变更摘要，不写入 side_data.py"
    )
    args = parser.parse_args()

    print("=" * 60)
    print(f"Sync live data (source: {args.source})")
    print("=" * 60)

    # 1. Backup
    if SIDE_DATA_PATH.exists() and not args.dry_run:
        backup_path = SIDE_DATA_PATH.with_name(f"side_data.py.bak.{BACKUP_SUFFIX}")
        original_size = SIDE_DATA_PATH.stat().st_size
        shutil.copy2(SIDE_DATA_PATH, backup_path)
        print(f"\n[1] Backup created: {backup_path}")
        print(f"    Original file size: {original_size} bytes")
    elif args.dry_run:
        print("\n[1] Dry-run: 不创建备份，不写入 side_data.py")
    else:
        print(f"\n[1] No existing side_data.py found, skipping backup")

    # 2. Read existing data
    existing_postings, existing_live = read_side_data(SIDE_DATA_PATH)
    print(f"\n[2] Existing LIVE_DATA: {len(existing_live)} activities")
    print(f"    Existing POSTINGS_DATA: {len(existing_postings)} activities")

    # 3. Parse source data
    if args.source == "json":
        if not SIDE_DATA_SYNC_JSON.exists():
            print(f"ERROR: {SIDE_DATA_SYNC_JSON} not found")
            print("Run bili_export_side_data in bilibili_activity_agent first.")
            return
        new_postings, knowledge_activities = parse_json_side_data(SIDE_DATA_SYNC_JSON)
        print(f"    JSON postings: {len(new_postings)} activities")
        print(f"    JSON live: {len(knowledge_activities)} activities")
    else:
        if not KNOWLEDGE_LIVE.exists():
            print(f"ERROR: {KNOWLEDGE_LIVE} not found")
            return
        knowledge_activities = parse_knowledge_live(KNOWLEDGE_LIVE)
        new_postings = None  # markdown mode doesn't sync postings
        print(f"    Knowledge base activities: {len(knowledge_activities)}")

    # 4. Merge POSTINGS_DATA (only in JSON mode)
    postings_added = []
    postings_updated = []
    if args.source == "json" and new_postings is not None:
        existing_postings, postings_added, postings_updated = merge_postings(
            existing_postings, new_postings
        )
        print(f"\n[3] POSTINGS_DATA merge: +{len(postings_added)} new, ~{len(postings_updated)} updated")

    # 5. Build new LIVE_DATA (same logic for both sources)
    existing_by_id = {}
    for item in existing_live:
        existing_by_id[item["name"]] = item

    knowledge_by_id = {a["activity_id"]: a for a in knowledge_activities}
    knowledge_by_name = {a["name"]: a for a in knowledge_activities}

    new_live = []
    added = []
    updated = []
    retained_expired = []

    knowledge_names = set(knowledge_by_name.keys())
    existing_names = set(existing_by_id.keys())

    for activity in knowledge_activities:
        act_name = activity["name"]

        if act_name in existing_by_id:
            existing_item = existing_by_id[act_name]

            changes = []
            if existing_item.get("game", "") != activity["game"]:
                changes.append("game")
            if existing_item.get("url", "") != activity["url"]:
                changes.append("url")
            if existing_item.get("period_start", "") != activity["period_start"]:
                changes.append("period_start")
            if existing_item.get("period_end", "") != activity["period_end"]:
                changes.append("period_end")

            old_tiers = existing_item.get("tiers", [])
            tiers_changed = len(old_tiers) != len(activity["tiers"])
            if not tiers_changed:
                for ot, nt in zip(old_tiers, activity["tiers"]):
                    if ot.get("name") != nt["name"] or \
                       ot.get("days_required") != nt["days_required"] or \
                       ot.get("hours_required") != nt["hours_required"] or \
                       ot.get("reward") != nt["reward"] or \
                       ot.get("value") != nt["value"]:
                        tiers_changed = True
                        break
            if tiers_changed:
                changes.append("tiers")

            new_live.append({
                "game": activity["game"],
                "name": activity["name"],
                "url": activity["url"],
                "period_start": activity["period_start"],
                "period_end": activity["period_end"],
                "tiers": activity["tiers"],
            })

            if changes:
                updated.append({"name": activity["name"], "changes": changes})
        else:
            new_live.append({
                "game": activity["game"],
                "name": activity["name"],
                "url": activity["url"],
                "period_start": activity["period_start"],
                "period_end": activity["period_end"],
                "tiers": activity["tiers"],
            })
            added.append({"name": activity["name"]})

    # Expired/removed activities
    removed_names = existing_names - knowledge_names
    for name in removed_names:
        new_live.append(existing_by_id[name])
        retained_expired.append({"name": name})

    # 6. Write output
    if args.dry_run:
        new_size = SIDE_DATA_PATH.stat().st_size if SIDE_DATA_PATH.exists() else 0
    else:
        write_side_data(SIDE_DATA_PATH, existing_postings, new_live)
        new_size = SIDE_DATA_PATH.stat().st_size

    print(f"\n[4] Writing new side_data.py ({new_size} bytes)")

    # 7. Summary
    print("\n" + "=" * 60)
    print("变更摘要")
    print("=" * 60)

    if postings_added:
        print(f"\n✅ 新增投稿活动 ({len(postings_added)}):")
        for a in postings_added:
            print(f"   • {a['name']}")
    if postings_updated:
        print(f"\n📝 更新投稿活动 ({len(postings_updated)}):")
        for u in postings_updated:
            print(f"   • {u['name']} - 变更: {', '.join(u['changes'])}")

    if added:
        print(f"\n✅ 新增直播活动 ({len(added)}):")
        for a in added:
            print(f"   • {a['name']}")
    else:
        print("\n✅ 新增直播活动: 0")

    if updated:
        print(f"\n📝 更新直播活动 ({len(updated)}):")
        for u in updated:
            print(f"   • {u['name']} - 变更: {', '.join(u['changes'])}")
    else:
        print("\n📝 更新直播活动: 0")

    if retained_expired:
        print(f"\n⏳ 保留过期直播活动 ({len(retained_expired)}):")
        for r in retained_expired:
            print(f"   • {r['name']}")
    else:
        print("\n⏳ 保留过期直播活动: 0")

    if SIDE_DATA_PATH.exists() and not args.dry_run:
        backup_path = SIDE_DATA_PATH.with_name(f"side_data.py.bak.{BACKUP_SUFFIX}")
        print(f"\n💾 备份文件: {backup_path}")
    print(f"📄 新文件: {SIDE_DATA_PATH} ({new_size} bytes)")
    print(f"📊 总计: POSTINGS={len(existing_postings)}, LIVE={len(new_live)}")
    print("\n✅ 同步完成!")


if __name__ == "__main__":
    main()
