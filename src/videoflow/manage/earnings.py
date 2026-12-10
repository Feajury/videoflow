"""Local earnings attribution; amounts stay in integer cents."""

import hashlib
import json
import re
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher


def record_id(record):
    if record.get("orderNo"):
        return "order:" + str(record["orderNo"])
    identity = [record.get("time"), record.get("amount"), record.get("activity_name")]
    return "record:" + hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()


def normalize(text):
    return "".join(c for c in unicodedata.normalize("NFKC", str(text)).lower() if c.isalnum())


def _keywords(text):
    text = normalize(text)
    for generic in ("活动奖励", "up主应援计划", "创作者", "创作", "激励计划", "激励", "计划", "征稿", "投稿", "活动", "奖励", "瓜分", "基础", "额外"):
        text = text.replace(generic, "")
    return text


def match_activity(record, activities):
    """Prefer full-name matches, then distinctive keywords; leave ties unassigned."""
    name = normalize(record.get("activity_name", ""))
    if not name:
        return ""
    parts = [_keywords(p) for p in re.split(r"[-—|【】]", record.get("activity_name", ""))]
    parts = [p for p in parts if len(p) >= 4]
    day = datetime.fromtimestamp(record["time"]).strftime("%Y-%m-%d") if record.get("time") else ""
    scores = []
    for activity in activities:
        # A payout cannot belong to an activity which has not started yet.
        if day and str(activity.get("start_time") or "")[:10] > day:
            continue
        title = normalize(activity.get("name", ""))
        keywords = _keywords(activity.get("name", ""))
        if len(keywords) < 4:
            continue
        if title in name:
            score = 1.0
        else:
            score = max((SequenceMatcher(None, keywords, p, autojunk=False).ratio() for p in parts), default=0)
            # Conflicting months/versions are different campaigns, even for the same game.
            markers = r"\d+月|\d+\.\d+|20\d{2}年|s\d+"
            left = set(re.findall(markers, unicodedata.normalize("NFKC", activity.get("name", "")).lower()))
            right = set(re.findall(markers, unicodedata.normalize("NFKC", record.get("activity_name", "")).lower()))
            if left and right and not left.issubset(right):
                continue
        if score >= 0.88:
            scores.append((score, str(activity["id"])))
    scores.sort(reverse=True)
    if not scores or (len(scores) > 1 and scores[0][0] - scores[1][0] < 0.07):
        return ""
    return scores[0][1]


def attribute_earnings(records, activities, bindings):
    """Use explicit per-record choices (including blank) before automatic matching."""
    by_id = {str(a["id"]): a for a in activities}
    items, totals, counts = [], {}, {}
    for record in records:
        key = record_id(record)
        manual = key in bindings
        activity_id = bindings[key] if manual else match_activity(record, activities)
        activity = by_id.get(activity_id)
        item = dict(record, earning_id=key, linked_activity_id=activity_id,
                    linked_activity_name=activity["name"] if activity else "",
                    linked_activity_url=activity.get("url", "") if activity else "",
                    match_source="manual" if manual else ("auto" if activity else ""))
        items.append(item)
        if activity:
            totals[activity_id] = totals.get(activity_id, 0) + int(record.get("amount") or 0)
            counts[activity_id] = counts.get(activity_id, 0) + 1
    return items, totals, counts
