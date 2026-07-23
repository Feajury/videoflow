#!/usr/bin/env python3
"""
Sync knowledge base live streaming activity data to side_data.py.

Parses 直播执行计划.md and merges with existing LIVE_DATA,
preserving expired activities that are not in the knowledge base.
"""

import ast
import os
import re
import shutil
from datetime import date
from pathlib import Path

# === Paths ===
SIDE_DATA_PATH = Path("/Users/springmac/code/videoflow/src/videoflow/manage/side_data.py")
KNOWLEDGE_LIVE = Path("/Users/springmac/code/knowledgeMap/副业/直播执行计划.md")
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
    print("=" * 60)
    print("Sync live data from knowledge base")
    print("=" * 60)

    # 1. Backup
    if SIDE_DATA_PATH.exists():
        backup_path = SIDE_DATA_PATH.with_name(f"side_data.py.bak.{BACKUP_SUFFIX}")
        original_size = SIDE_DATA_PATH.stat().st_size
        shutil.copy2(SIDE_DATA_PATH, backup_path)
        print(f"\n[1] Backup created: {backup_path}")
        print(f"    Original file size: {original_size} bytes")
    else:
        print(f"\n[1] No existing side_data.py found, skipping backup")

    # 2. Read existing data
    existing_postings, existing_live = read_side_data(SIDE_DATA_PATH)
    print(f"\n[2] Existing LIVE_DATA: {len(existing_live)} activities")
    print(f"    Existing POSTINGS_DATA: {len(existing_postings)} activities")

    # 3. Parse knowledge base
    if not KNOWLEDGE_LIVE.exists():
        print(f"ERROR: {KNOWLEDGE_LIVE} not found")
        return
    knowledge_activities = parse_knowledge_live(KNOWLEDGE_LIVE)
    print(f"    Knowledge base activities: {len(knowledge_activities)}")

    # 4. Build new LIVE_DATA
    # Build lookup by activity_id
    existing_by_id = {}
    for item in existing_live:
        # LIVE_DATA items don't have activity_id, so we match by name
        existing_by_id[item["name"]] = item

    knowledge_by_id = {a["activity_id"]: a for a in knowledge_activities}
    knowledge_by_name = {a["name"]: a for a in knowledge_activities}

    new_live = []
    added = []
    updated = []
    retained_expired = []

    # Track which names are in knowledge base
    knowledge_names = set(knowledge_by_name.keys())
    existing_names = set(existing_by_id.keys())

    # a) Activities in knowledge base
    for activity in knowledge_activities:
        act_id = activity["activity_id"]
        act_name = activity["name"]

        if act_name in existing_by_id:
            # Update existing
            existing_item = existing_by_id[act_name]

            # Check what changed
            changes = []
            old_game = existing_item.get("game", "")
            old_url = existing_item.get("url", "")
            old_period_start = existing_item.get("period_start", "")
            old_period_end = existing_item.get("period_end", "")
            old_tiers = existing_item.get("tiers", [])

            if old_game != activity["game"]:
                changes.append("game")
            if old_url != activity["url"]:
                changes.append("url")
            if old_period_start != activity["period_start"]:
                changes.append("period_start")
            if old_period_end != activity["period_end"]:
                changes.append("period_end")

            # Check if tiers changed
            tiers_changed = False
            if len(old_tiers) != len(activity["tiers"]):
                tiers_changed = True
            else:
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

            merged = {
                "game": activity["game"],
                "name": activity["name"],
                "url": activity["url"],
                "period_start": activity["period_start"],
                "period_end": activity["period_end"],
                "tiers": activity["tiers"],
            }
            new_live.append(merged)

            if changes:
                updated.append({
                    "name": activity["name"],
                    "changes": changes,
                })
        else:
            # New activity
            new_live.append({
                "game": activity["game"],
                "name": activity["name"],
                "url": activity["url"],
                "period_start": activity["period_start"],
                "period_end": activity["period_end"],
                "tiers": activity["tiers"],
            })
            added.append({"name": activity["name"]})

    # b) Expired/removed activities (in existing but not in knowledge base)
    removed_names = existing_names - knowledge_names
    for name in removed_names:
        existing_item = existing_by_id[name]
        new_live.append(existing_item)
        retained_expired.append({"name": name})

    # 5. Write output
    write_side_data(SIDE_DATA_PATH, existing_postings, new_live)
    new_size = SIDE_DATA_PATH.stat().st_size

    print(f"\n[3] Writing new side_data.py ({new_size} bytes)")

    # 6. Summary
    print("\n" + "=" * 60)
    print("变更摘要")
    print("=" * 60)

    if added:
        print(f"\n✅ 新增活动 ({len(added)}):")
        for a in added:
            print(f"   • {a['name']}")
    else:
        print("\n✅ 新增活动: 0")

    if updated:
        print(f"\n📝 更新活动 ({len(updated)}):")
        for u in updated:
            print(f"   • {u['name']} - 变更: {', '.join(u['changes'])}")
    else:
        print("\n📝 更新活动: 0")

    if retained_expired:
        print(f"\n⏳ 保留过期活动 ({len(retained_expired)}):")
        for r in retained_expired:
            print(f"   • {r['name']}")
    else:
        print("\n⏳ 保留过期活动: 0")

    if SIDE_DATA_PATH.exists():
        backup_path = SIDE_DATA_PATH.with_name(f"side_data.py.bak.{BACKUP_SUFFIX}")
        print(f"\n💾 备份文件: {backup_path}")
    print(f"📄 新文件: {SIDE_DATA_PATH} ({new_size} bytes)")
    print(f"📊 总计: {len(new_live)} 个活动")
    print("\n✅ 同步完成!")


if __name__ == "__main__":
    main()