#!/usr/bin/env python3
"""
Sync knowledge base posting activity data to side_data.py.

Parses 投稿执行计划.md and merges with existing POSTINGS_DATA,
preserving user-defined status/plan from side_postings_status.json.
"""

import json
import os
import re
import shutil
from datetime import date
from pathlib import Path

# === Paths ===
_REPO_ROOT = Path(__file__).resolve().parents[1]
SIDE_DATA_PATH = Path(os.environ.get("VIDEOFLOW_SIDE_DATA_PATH", str(_REPO_ROOT / "data" / "side_data.py")))
KNOWLEDGE_POSTINGS = Path(os.environ.get("KNOWLEDGE_MAP_DIR", str(_REPO_ROOT.parent / "knowledgeMap"))) / "副业" / "投稿执行计划.md"
STATUS_JSON_PATH = Path.home() / ".videoflow" / "side_postings_status.json"
BACKUP_SUFFIX = date.today().strftime("%Y-%m-%d")

# === Helper: Read existing side_data.py ===


def read_side_data(path):
    """Read side_data.py, extract POSTINGS_DATA and LIVE_DATA as Python objects."""
    content = path.read_text(encoding="utf-8")

    def _extract_section(start_marker):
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
        # content[pos-1] is the closing ]
        return content[start : pos - 1]

    postings_str = _extract_section("POSTINGS_DATA = [")
    postings_data = _parse_postings_str(postings_str) if postings_str else []

    live_str = _extract_section("LIVE_DATA = [")
    live_data = _parse_live_str(live_str) if live_str else []

    return postings_data, live_data


def _parse_postings_str(s):
    """Parse POSTINGS_DATA string into list of dicts."""
    items = []
    # Split by top-level "  {," patterns
    blocks = re.findall(r"\{\n(.*?)\n  \}", s, re.DOTALL)
    for block in blocks:
        item = {}
        for line in block.strip().split("\n"):
            line = line.strip()
            if not line or line == ",":
                continue
            # Parse "key": value, or "key": "value",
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


def _parse_live_str(s):
    """Parse LIVE_DATA string into list of dicts."""
    import ast
    # The content is inside the brackets already, wrap it back
    stripped = s.strip()
    if not stripped:
        return []
    # Wrap in brackets for literal_eval and remove trailing commas
    wrapped = "[" + stripped + "]"
    # ast.literal_eval doesn't allow trailing commas before close brackets
    cleaned = re.sub(r",(\s*[\]\}\)])", r"\1", wrapped)
    try:
        return ast.literal_eval(cleaned)
    except Exception as e:
        print(f"WARNING: Could not parse LIVE_DATA: {e}")
        return []


# === Helper: Parse knowledge base markdown ===


def parse_knowledge_postings(path):
    """Parse 投稿执行计划.md and return list of dicts."""
    content = path.read_text(encoding="utf-8")
    rows = []

    # Find the table - look for the separator line (|:---|:---|...|)
    table_start = content.find("|:---|:---|:---|:---|:---|:---|")
    if table_start == -1:
        print("WARNING: Could not find table in knowledge base file")
        return rows

    lines = content.split("\n")
    # Find the first data row after the separator
    in_table = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("|:---"):
            in_table = True
            continue
        if not in_table:
            continue
        if not stripped.startswith("|"):
            continue

        # Parse row: | col1 | col2 | col3 | col4 | col5 | col6 |
        parts = [p.strip() for p in stripped.split("|")]
        # parts[0] is empty (before first |), parts[1..6] are the columns
        if len(parts) < 7:
            continue

        activity_id = parts[1]
        name = parts[2]
        url = parts[3]
        value_str = parts[4]
        start_time = parts[5]
        deadline = parts[6]

        # Parse value
        try:
            value = float(value_str)
        except ValueError:
            value = 0.0

        rows.append(
            {
                "activity_id": activity_id,
                "name": name,
                "url": url,
                "value": value,
                "start_time": start_time,
                "deadline": deadline,
            }
        )

    return rows


# === Helper: Read status JSON ===


def read_status_json(path):
    """Read side_postings_status.json, return dict keyed by activity_id."""
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        # Convert keys: status JSON keys are videoflow IDs (like "1", "2"),
        # but we need to map by activity_id. We'll handle this after we have
        # the existing data.
        return raw
    except (json.JSONDecodeError, IOError) as e:
        print(f"WARNING: Could not read {path}: {e}")
        return {}


# === Helper: Build mapping from videoflow id -> activity_id ===


def build_id_to_activity_map(postings_data):
    """Return dict: videoflow_id -> activity_id."""
    return {item["id"]: item["activity_id"] for item in postings_data}


# === Helper: Build activity_id -> videoflow data map ===


def build_activity_to_data_map(postings_data):
    """Return dict: activity_id -> full item dict."""
    return {item["activity_id"]: item for item in postings_data}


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


def write_side_data(path, postings_data, live_data):
    """Write side_data.py with POSTINGS_DATA and LIVE_DATA."""
    # Format POSTINGS_DATA
    # Format POSTINGS_DATA
    postings_lines = ["POSTINGS_DATA = ["]
    for item in postings_data:
        postings_lines.append("  {")
        for key, value in item.items():
            if isinstance(value, str):
                # Escape quotes in strings
                escaped = value.replace("\\", "\\\\").replace("'", "\\'")
                postings_lines.append(f"    \"{key}\": \"{escaped}\",")
            elif isinstance(value, (int, float)):
                postings_lines.append(f"    \"{key}\": {value},")
            elif value is None:
                postings_lines.append(f"    \"{key}\": None,")
            else:
                postings_lines.append(f"    \"{key}\": {json.dumps(value)},")
        postings_lines.append("  },")
    postings_lines.append("]")

    postings_str = "\n".join(postings_lines)

    # Format LIVE_DATA (reuse existing as-is)
    # Use repr to get Python-compatible format, then pretty-print
    import ast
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
    print("Sync side_data.py from knowledge base")
    print("=" * 60)

    # 1. Backup
    if SIDE_DATA_PATH.exists():
        backup_path = SIDE_DATA_PATH.with_name(
            f"side_data.py.bak.{BACKUP_SUFFIX}"
        )
        original_size = SIDE_DATA_PATH.stat().st_size
        shutil.copy2(SIDE_DATA_PATH, backup_path)
        print(f"\n[1] Backup created: {backup_path}")
        print(f"    Original file size: {original_size} bytes")
    else:
        print(f"\n[1] No existing side_data.py found, skipping backup")

    # 2. Read existing data
    existing_postings, live_data = read_side_data(SIDE_DATA_PATH)
    print(f"\n[2] Existing POSTINGS_DATA: {len(existing_postings)} activities")

    # 3. Read status JSON
    status_raw = read_status_json(STATUS_JSON_PATH)
    # Build mapping: videoflow_id -> activity_id
    id_to_activity = build_id_to_activity_map(existing_postings)
    # Build reverse mapping: activity_id -> videoflow_id
    activity_to_id = {v: k for k, v in id_to_activity.items()}
    print(f"    Status JSON entries: {len(status_raw)}")

    # 4. Parse knowledge base
    if not KNOWLEDGE_POSTINGS.exists():
        print(f"ERROR: {KNOWLEDGE_POSTINGS} not found")
        return
    knowledge_rows = parse_knowledge_postings(KNOWLEDGE_POSTINGS)
    print(f"    Knowledge base activities: {len(knowledge_rows)}")

    # 5. Build new POSTINGS_DATA
    existing_by_activity = build_activity_to_data_map(existing_postings)
    knowledge_by_activity = {r["activity_id"]: r for r in knowledge_rows}

    new_postings = []
    added = []
    updated = []
    retained_expired = []

    # Generate new IDs starting from max existing + 1
    max_id = 0
    for item in existing_postings:
        try:
            max_id = max(max_id, int(item["id"]))
        except (ValueError, KeyError):
            pass
    next_id = max_id + 1

    # Track which activity_ids are in knowledge base
    knowledge_ids = set(knowledge_by_activity.keys())
    existing_ids = set(existing_by_activity.keys())

    # a) Activities in knowledge base (new + existing)
    for row in knowledge_rows:
        activity_id = row["activity_id"]
        if activity_id in existing_by_activity:
            # Update existing
            existing_item = existing_by_activity[activity_id]
            vid = existing_item["id"]

            # Check if anything changed
            changes = []
            for field in ["name", "url", "value", "deadline", "start_time"]:
                old_val = existing_item.get(field)
                new_val = row.get(field)
                if old_val != new_val:
                    changes.append(field)

            # Preserve existing fields
            merged = dict(existing_item)
            merged["name"] = row["name"]
            merged["url"] = row["url"]
            merged["value"] = row["value"]
            merged["start_time"] = row["start_time"]
            merged["deadline"] = row["deadline"]

            new_postings.append(merged)

            if changes:
                updated.append(
                    {
                        "name": row["name"],
                        "value": row["value"],
                        "changes": changes,
                    }
                )
        else:
            # New activity
            # Check status JSON for user data by activity_id
            merged = {
                "id": str(next_id),
                "activity_id": activity_id,
                "name": row["name"],
                "url": row["url"],
                "value": row["value"],
                "start_time": row["start_time"],
                "deadline": row["deadline"],
                "status": "待参加",
            }
            next_id += 1
            new_postings.append(merged)
            added.append({"name": row["name"], "value": row["value"]})

    # b) Expired/removed activities (in existing but not in knowledge base)
    removed_ids = existing_ids - knowledge_ids
    for activity_id in removed_ids:
        existing_item = existing_by_activity[activity_id]
        # Keep it, don't change anything
        new_postings.append(existing_item)
        retained_expired.append(
            {"name": existing_item.get("name", "?"), "value": existing_item.get("value", 0)}
        )

    # 6. Apply user status from side_postings_status.json
    # The status JSON is keyed by videoflow ID (e.g., "1", "2")
    for item in new_postings:
        vid = item["id"]
        item.pop("plan", None)  # Remove plan from side_data.py
        if vid in status_raw:
            user_data = status_raw[vid]
            if isinstance(user_data, dict):
                # Only set status if it exists
                if "status" in user_data:
                    item["status"] = user_data["status"]
            elif isinstance(user_data, str):
                item["status"] = user_data

    # 7. Write output
    write_side_data(SIDE_DATA_PATH, new_postings, live_data)
    new_size = SIDE_DATA_PATH.stat().st_size

    print(f"\n[3] Writing new side_data.py ({new_size} bytes)")

    # 8. Summary
    print("\n" + "=" * 60)
    print("变更摘要")
    print("=" * 60)

    if added:
        print(f"\n✅ 新增活动 ({len(added)}):")
        for a in added:
            print(f"   • {a['name']} (性价比: {a['value']})")
    else:
        print("\n✅ 新增活动: 0")

    if updated:
        print(f"\n📝 更新活动 ({len(updated)}):")
        for u in updated:
            print(f"   • {u['name']} - 变更字段: {', '.join(u['changes'])}")
    else:
        print("\n📝 更新活动: 0")

    if retained_expired:
        print(f"\n⏳ 保留过期活动 ({len(retained_expired)}):")
        for r in retained_expired:
            print(f"   • {r['name']} (性价比: {r['value']})")
    else:
        print("\n⏳ 保留过期活动: 0")

    if SIDE_DATA_PATH.exists():
        backup_path = SIDE_DATA_PATH.with_name(f"side_data.py.bak.{BACKUP_SUFFIX}")
        print(f"\n💾 备份文件: {backup_path}")
    print(f"📄 新文件: {SIDE_DATA_PATH} ({new_size} bytes)")
    print(f"📊 总计: {len(new_postings)} 个活动")
    print("\n✅ 同步完成!")


if __name__ == "__main__":
    main()