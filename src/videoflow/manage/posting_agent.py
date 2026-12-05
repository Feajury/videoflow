"""Deterministic activity-posting planner.

This module deliberately knows nothing about the old activity-AI output.  Its
only rule source is the manually saved ``plan`` tiers, activity dates and the
actual segment state.  Keeping the solver here (rather than in the Flask view)
makes each daily run reproducible and easy to audit.
"""

from __future__ import annotations

from collections import defaultdict
import copy
from dataclasses import dataclass, asdict
from datetime import date, datetime, timedelta
from typing import Any
import hashlib
import math
import os
import random
import re
import json


DAILY_PLAYBACK_CAPACITY = 1800
# Preferred daily fill level.  It intentionally leaves later capacity for
# newly added activities; this is not a hard limit.
DAILY_POSTING_TARGET = 8
HIGH_WORKLOAD_POSTS = 10
ANY_GAME_TYPE = "__any__"


def _normalized_game_type(value: Any) -> str:
    """Compare manually associated game names without punctuation drift."""
    return re.sub(r"[\s\W_]+", "", str(value or "").lower(), flags=re.UNICODE)


def _same_game_type(left: Any, right: Any) -> bool:
    normalized_left = _normalized_game_type(left)
    return bool(normalized_left) and normalized_left == _normalized_game_type(right)


def is_manual_scheduled(segment: dict[str, Any]) -> bool:
    """Whether a future timestamp is an explicit creator commitment.

    ``schedule_source`` distinguishes new records. The fallback preserves the
    meaning of existing data: prior Agent-written schedules carry
    ``agent_scheduled_at`` while older hand-saved timestamps do not.
    """
    if not segment.get("scheduled_at"):
        return False
    source = str(segment.get("schedule_source") or "").strip().lower()
    if source in {"manual", "manual_confirmed"}:
        return True
    if source == "agent":
        return False
    return not bool(segment.get("agent_scheduled_at"))


def _date(value: Any) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None


def _number(value: Any) -> int:
    try:
        return max(0, int(float(value or 0)))
    except (TypeError, ValueError):
        return 0


def _policy(saved: dict[str, Any]) -> str:
    value = str(saved.get("agent_policy", "auto"))
    return value if value in {"auto", "force_join", "force_skip", "paused"} else "auto"


def _per_post_views(tier: dict[str, Any]) -> bool:
    """Whether a tier enforces a per-video minimum view threshold.

    Explicit ``per_post_views`` > 0 always enables per-post enforcement.
    Otherwise, ``views_scope='post'`` enables it, ``views_scope='tier'`` or a
    normal tier with an explicit total ``views`` disables remark inference, and
    legacy records with ``views == 0`` fall back to remark wording.
    """
    if _number(tier.get("per_post_views")) > 0:
        return True
    scope = str(tier.get("views_scope") or "").strip().lower()
    if scope == "post":
        return True
    if scope == "tier":
        return False
    if not _is_periodic_tier(tier) and _number(tier.get("views")) > 0:
        return False
    remark = str(tier.get("remark") or "")
    return any(word in remark for word in ("单稿", "每稿", "每条", "单条", "均播"))


def _per_post_threshold(tier: dict[str, Any]) -> int:
    """Return the per-video minimum view threshold for one tier."""
    explicit = _number(tier.get("per_post_views"))
    if explicit > 0:
        return explicit
    remark = str(tier.get("remark") or "")
    match = re.search(r"(?:单稿|每稿|每条|单条|均播)\s*(?:播放量?|播放)?\s*(\d+)", remark)
    if match:
        return _number(match.group(1))
    # Older manually entered plans may have marked the scope but omitted the
    # number in the remark; in that case keep the stored field as fallback.
    return _number(tier.get("views"))


def _is_periodic_tier(tier: dict[str, Any]) -> bool:
    return str(tier.get("type") or "normal").strip().lower() in {"periodic", "daily"}


def _tier_period_count(tier: dict[str, Any]) -> int:
    return _number(tier.get("period_count") or tier.get("days")) if _is_periodic_tier(tier) else 1


def _tier_required_posts(tier: dict[str, Any]) -> int:
    """Return the total post count represented by one saved tier."""
    cycles = _tier_period_count(tier) if _is_periodic_tier(tier) else 1
    return _number(tier.get("posts")) * cycles


def _tier_required_views(tier: dict[str, Any]) -> int:
    """Return the tier-level cumulative view target.

    A tier may specify a total ``views`` target, a ``per_post_views`` floor, or
    both; the effective cumulative target is the larger of the explicit total
    and ``posts * per_post_views``.
    """
    explicit_total = _number(tier.get("views"))
    per_post_total = (
        _tier_required_posts(tier) * _per_post_threshold(tier)
        if _per_post_views(tier) else 0
    )
    if explicit_total or per_post_total:
        return max(explicit_total, per_post_total)
    # Preserve older manually saved plans which recorded a cumulative target
    # in the remark before the dedicated periodic view field existed.
    remark = str(tier.get("remark") or "")
    match = re.search(r"(?:总播放量?|累计播放量?|播放量?)\D{0,8}(\d+)", remark)
    return _number(match.group(1)) if match else 0


def _period_days(unit: str) -> int:
    return {"day": 1, "week": 7, "biweek": 14, "month": 30}.get(str(unit), 1)


def _segment_date(segment: dict[str, Any]) -> date | None:
    return _date((segment.get("upload_result") or {}).get("uploaded_at"))


def _segment_bvid(segment: dict[str, Any]) -> str:
    return str((segment.get("upload_result") or {}).get("bvid") or "")


def _view(segment: dict[str, Any], view_counts: dict[str, int]) -> int:
    return _number(view_counts.get(_segment_bvid(segment)))


def apply_title_affixes(title: str, prefix: str = "", suffix: str = "") -> str:
    """Prepend/append optional activity title prefix and suffix without duplicating."""
    result = str(title or "").strip()
    clean_prefix = str(prefix or "").strip()
    clean_suffix = str(suffix or "").strip()
    if clean_prefix and not result.startswith(clean_prefix):
        result = f"{clean_prefix}{result}"
    if clean_suffix and not result.endswith(clean_suffix):
        result = f"{result}{clean_suffix}"
    return result


def resolve_upload_title(
    segment: dict[str, Any],
    *,
    title_prefix: str = "",
    title_suffix: str = "",
) -> tuple[str, str]:
    """Return the timed-upload title and its source, preserving human choices."""
    prefix = str(title_prefix or segment.get("title_prefix") or "").strip()
    suffix = str(title_suffix or segment.get("title_suffix") or "").strip()

    source = str(segment.get("title_source") or "").strip()
    if source in {"manual", "manual_confirmed"}:
        title = str(segment.get("full_name") or segment.get("title") or "").strip()
        if title:
            return apply_title_affixes(title, prefix, suffix), "人工确认"

    suggestions = segment.get("title_suggestions")
    if isinstance(suggestions, list):
        suggestion = next((str(item).strip() for item in suggestions if str(item).strip()), "")
        if suggestion:
            game_type = str(segment.get("game_type") or "").strip()
            number = _number(segment.get("number"))
            title = f"{game_type}{number:02d}：{suggestion}" if game_type and number else suggestion
            return apply_title_affixes(title, prefix, suffix), "大模型推荐"

    file_name = str(segment.get("file_name") or segment.get("file_path") or "untitled")
    clip_title = str(segment.get("title") or "").strip()
    clip_title = clip_title or os.path.splitext(os.path.basename(file_name))[0] or "untitled"
    game_type = str(segment.get("game_type") or "").strip()
    number = _number(segment.get("number"))
    title = f"{game_type}{number:02d}：{clip_title}" if game_type and number else clip_title
    return apply_title_affixes(title, prefix, suffix), "剪辑文件名"


@dataclass
class Requirement:
    id: str
    activity_id: str
    activity_name: str
    topic_id: int
    topic_name: str
    start: date
    end: date
    posts_required: int
    views_required: int
    per_post_views: bool
    reward: float
    kind: str
    policy: str
    game_type: str
    posts_done: int = 0
    views_done: int = 0

    @property
    def posts_remaining(self) -> int:
        return max(0, self.posts_required - self.posts_done)

    @property
    def views_remaining(self) -> int:
        return max(0, self.views_required - self.views_done)

    @property
    def complete(self) -> bool:
        return self.posts_remaining == 0 and self.views_remaining == 0

    @property
    def score(self) -> float:
        # A no-view requirement is deliberately first; then reward per required view.
        return float("inf") if self.views_remaining == 0 else self.reward / self.views_remaining


def confirmed_requirements(
    activities: list[dict[str, Any]],
    saved_status: dict[str, Any],
    segments: list[dict[str, Any]],
    view_counts: dict[str, int],
    today: date,
) -> tuple[list[Requirement], list[dict[str, str]]]:
    """Build requirements from human-confirmed plan fields only.

    ``source_evidence``, ``ai_suggestion`` and all raw activity value fields are
    intentionally not read here.
    """
    result: list[Requirement] = []
    issues: list[dict[str, str]] = []
    for activity in activities:
        activity_id = str(activity.get("id") or "")
        saved = saved_status.get(activity_id, {})
        if not isinstance(saved, dict):
            saved = {"status": saved}
        # A manually selected "不参加" is a hard exclusion.  It takes
        # precedence over any older Agent policy left on the activity, so the
        # calendar, playback calculation and model context cannot revive it.
        manual_status = str(saved.get("status") or activity.get("status") or "").strip()
        if manual_status == "不参加":
            continue
        policy = _policy(saved)
        # Activity-to-game association is optional.  The confirmed scheduling
        # rules bind videos by their ordered segment number; an absent mapping
        # must not silently remove an otherwise manually confirmed activity.
        game_type = str(saved.get("game_type") or ANY_GAME_TYPE).strip() or ANY_GAME_TYPE
        if policy in {"force_skip", "paused"}:
            continue
        end = _date(activity.get("deadline"))
        # Check the available deadline first.  Old records often have no
        # start_time, but an already elapsed deadline is enough to exclude them
        # silently from the live planner.
        if end and end < today:
            continue
        start = _date(activity.get("start_time"))
        if not start or not end:
            issues.append({"activity_id": activity_id, "activity_name": str(activity.get("name") or ""), "code": "missing_dates", "message": "缺少人工可用的活动日期"})
            continue
        plan = saved.get("plan")
        if not isinstance(plan, list) or not plan:
            continue
        by_topic: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for tier in plan:
            if not isinstance(tier, dict):
                continue
            topic_id = _number(tier.get("topic_id"))
            if not topic_id:
                issues.append({"activity_id": activity_id, "activity_name": str(activity.get("name") or ""), "code": "missing_topic", "message": "人工规划档位缺少话题 ID，不能自动投稿"})
                continue
            by_topic[topic_id].append(tier)

        uploaded = [
            segment for segment in segments
            if segment.get("status") == "uploaded" and start <= (_segment_date(segment) or date.min) <= end
        ]
        for topic_id, tiers in by_topic.items():
            topic_name = next((str(t.get("topic_name") or "") for t in tiers if t.get("topic_name")), "")
            periodic_view_target = 0
            # A ready video which already has a concrete future publish time
            # is a committed contribution, not an unplanned spare.  Count it
            # for post thresholds so a preview does not create duplicate slots
            # for manually timed work.  If a previous agent run explicitly
            # attached it to another activity, that attachment takes priority
            # even when two activities happen to share a topic.
            committed = [
                segment for segment in segments
                if segment.get("status") == "ready"
                and _number(segment.get("topic_id")) == topic_id
                and is_manual_scheduled(segment)
                and (when := _date(segment.get("scheduled_at"))) is not None
                and start <= when <= end
                and not (segment.get("agent_activity_id") and str(segment.get("agent_activity_id")) != activity_id)
            ]
            topic_videos = [s for s in uploaded if _number(s.get("topic_id")) == topic_id] + committed
            normal = [t for t in tiers if str(t.get("type") or "normal") != "periodic"]
            if normal:
                # Same-topic normal tiers accumulate reward, while the highest
                # post/view thresholds are the actual target.
                posts = max((_number(t.get("posts")) for t in normal), default=0)
                per_post_tiers = [t for t in normal if _per_post_views(t)]
                per_post = bool(per_post_tiers)
                total_views_required = max((_number(t.get("views")) for t in normal), default=0)
                total_views_done = sum(_view(s, view_counts) for s in topic_videos)
                total_deficit = max(0, total_views_required - total_views_done)
                if per_post:
                    # Evaluate per-video floors on the highest-view videos so a
                    # post-only higher tier is not multiplied by a lower tier's
                    # per-video threshold, while still honouring any explicit
                    # total-view requirement alongside the per-video floor.
                    sorted_views = sorted((_view(s, view_counts) for s in topic_videos), reverse=True)
                    max_per_post_count = max((_number(t.get("posts")) for t in per_post_tiers), default=0)
                    slot_floors = [0] * max_per_post_count
                    for t in per_post_tiers:
                        cnt = _number(t.get("posts"))
                        floor = _per_post_threshold(t)
                        for idx in range(cnt):
                            if floor > slot_floors[idx]:
                                slot_floors[idx] = floor
                    per_post_required = sum(slot_floors)
                    per_post_deficit = sum(
                        max(0, floor - (sorted_views[idx] if idx < len(sorted_views) else 0))
                        for idx, floor in enumerate(slot_floors)
                    )
                    views_required = max(total_views_required, per_post_required)
                    views_remaining = max(total_deficit, per_post_deficit)
                    views_done = max(0, views_required - views_remaining)
                else:
                    views_required = total_views_required
                    views_done = total_views_done
                result.append(Requirement(
                    id=f"{activity_id}:{topic_id}:normal", activity_id=activity_id,
                    activity_name=str(activity.get("name") or ""), topic_id=topic_id,
                    topic_name=topic_name, start=start, end=end, posts_required=posts,
                    views_required=views_required, per_post_views=per_post,
                    reward=sum(float(_number(t.get("reward"))) for t in normal), kind="normal",
                    policy=policy, game_type=game_type, posts_done=len(topic_videos), views_done=views_done,
                ))
            for tier_index, tier in enumerate(tiers):
                if str(tier.get("type") or "normal") != "periodic":
                    continue
                cycles = _number(tier.get("period_count") or tier.get("days"))
                posts = _number(tier.get("posts"))
                if not cycles or not posts:
                    continue
                period = _period_days(str(tier.get("period_unit") or "day"))
                per_cycle_reward = _number(tier.get("reward")) / cycles
                # A periodic tier asks for N independently selectable cycles,
                # not necessarily the last N cycles before the deadline.  Build
                # every activity-local cycle (still anchored backwards from the
                # deadline), credit already completed cycles anywhere in that
                # range, then reserve only as many future cycles as remain.
                # This is what lets a creator complete 15 daily cycles earlier
                # in a long activity without being forced to repeat the last
                # 15 days.
                all_cycles: list[tuple[int, date, date, list[dict[str, Any]], int, int]] = []
                per_post = _per_post_views(tier)
                # The human-entered remark is authoritative for an explicit
                # per-video target.  Older saved plans often leave `views` at
                # zero even though they say e.g. “单稿100”.
                views = _per_post_threshold(tier) if per_post else _tier_required_views(tier)
                if not per_post:
                    periodic_view_target = max(periodic_view_target, views)
                for cycle in range(max(0, ((end - start).days // period) + 1)):
                    cycle_end = end - timedelta(days=period * cycle)
                    cycle_start = cycle_end - timedelta(days=period - 1)
                    if cycle_end < start:
                        break
                    cycle_start = max(cycle_start, start)
                    videos = [s for s in topic_videos if cycle_start <= (_segment_date(s) or date.min) <= cycle_end]
                    views_required = posts * views if per_post else 0
                    views_done = (
                        sum(min(_view(s, view_counts), views) for s in videos)
                        if per_post else 0
                    )
                    all_cycles.append((cycle, cycle_start, cycle_end, videos, views_required, views_done))

                completed_cycles = sum(
                    1 for _, _, _, videos, views_required, views_done in all_cycles
                    if len(videos) >= posts and views_done >= views_required
                )
                cycles_remaining = max(0, cycles - completed_cycles)
                for cycle, cycle_start, cycle_end, videos, views_required, views_done in all_cycles:
                    if not cycles_remaining:
                        break
                    # Past incomplete cycles are independently skippable; they
                    # cannot be repaired, so choose the remaining future cycles
                    # nearest the activity end first.
                    if cycle_end < today:
                        continue
                    if len(videos) >= posts and views_done >= views_required:
                        continue
                    result.append(Requirement(
                        id=f"{activity_id}:{topic_id}:period:{tier_index}:{cycle}", activity_id=activity_id,
                        activity_name=str(activity.get("name") or ""), topic_id=topic_id,
                        topic_name=topic_name, start=cycle_start, end=cycle_end, posts_required=posts,
                        views_required=views_required, per_post_views=per_post, reward=per_cycle_reward,
                        kind="periodic", policy=policy, game_type=game_type, posts_done=len(videos), views_done=views_done,
                    ))
                    cycles_remaining -= 1
            # An aggregate playback target applies across the tier's whole
            # activity window, not separately to every posting cycle.  Keep it
            # as a view-only requirement so the posting calendar is unchanged.
            if periodic_view_target:
                result.append(Requirement(
                    id=f"{activity_id}:{topic_id}:periodic_views",
                    activity_id=activity_id,
                    activity_name=str(activity.get("name") or ""),
                    topic_id=topic_id,
                    topic_name=topic_name,
                    start=start,
                    end=end,
                    posts_required=0,
                    views_required=periodic_view_target,
                    per_post_views=False,
                    reward=0,
                    kind="periodic_views",
                    policy=policy,
                    game_type=game_type,
                    views_done=sum(_view(segment, view_counts) for segment in topic_videos),
                ))
    return result, issues


def _slot_time(
    day: date, index: int, count: int, seed: str,
    *, not_before: datetime | None = None,
) -> str:
    """Spread N posts over the usable portion of a natural day.

    On the real current day, ``not_before`` prevents a newly generated plan
    from producing timestamps that have already passed while the page was
    open. Future dates still use the whole 00:00–24:00 interval.
    """
    day_start = datetime.combine(day, datetime.min.time())
    day_end = day_start + timedelta(days=1)
    window_start = max(day_start, not_before) if not_before else day_start
    window_seconds = max(1, int((day_end - window_start).total_seconds()))
    second = (index * window_seconds) // max(1, count)
    rng = random.Random(hashlib.sha256(f"{seed}:{day.isoformat()}:{index}".encode()).hexdigest())
    # A reproducible random minute/second keeps posts from landing on exact
    # anchors. Bound the jitter to this slot's own interval, including when a
    # late-day plan has only a short usable window left.
    next_second = ((index + 1) * window_seconds) // max(1, count)
    jitter_limit = max(0, min(3599, next_second - second - 1))
    # Today's first new post should start at the one-hour lead-time anchor,
    # rather than adding another arbitrary hour of random-minute jitter.
    if not_before is not None and index == 0:
        jitter_limit = min(59, jitter_limit)
    second += rng.randrange(jitter_limit + 1)
    moment = window_start + timedelta(seconds=second)
    return moment.isoformat(timespec="seconds")


def _allocate_playback(
    requirements: list[Requirement],
    scheduled: list[dict[str, Any]],
    had_uploaded_posts: dict[str, bool],
    committed_first_day: dict[str, date],
    today: date,
    daily_playback_capacity: int,
) -> tuple[list[dict[str, Any]], dict[str, int], list[dict[str, str]]]:
    """Allocate daily playback in deadline order and report unmet view deficits."""
    first_post_day: dict[str, date] = {}
    for item in scheduled:
        day = _date(item.get("date"))
        if not day:
            continue
        for requirement_id in item.get("requirement_ids") or []:
            previous = first_post_day.get(str(requirement_id))
            if previous is None or day < previous:
                first_post_day[str(requirement_id)] = day
    playback: list[dict[str, Any]] = []
    capacity: dict[date, int] = defaultdict(int)
    unmet: dict[str, int] = {}
    playback_issues: list[dict[str, str]] = []
    for req in sorted(requirements, key=lambda r: (r.end, r.start, r.activity_id, r.topic_id, r.id)):
        need = req.views_remaining
        if not need:
            continue
        if had_uploaded_posts.get(req.id):
            first_day = today
        else:
            fallback_day = today if req.posts_required == 0 else req.end
            first_day = min(
                first_post_day.get(req.id, fallback_day),
                committed_first_day.get(req.id, fallback_day),
            )
        playback_start = max(today, req.start, first_day)
        for day_offset in range(max(0, (req.end - playback_start).days) + 1):
            day = playback_start + timedelta(days=day_offset)
            take = min(need, daily_playback_capacity - capacity[day])
            if take:
                capacity[day] += take
                need -= take
                playback.append({
                    "activity_id": req.activity_id, "activity_name": req.activity_name, "topic_id": req.topic_id,
                    "requirement_id": req.id, "date": day.isoformat(), "views": take,
                })
            if not need:
                break
        if need:
            unmet[req.id] = need
            code = "force_join_infeasible" if req.policy == "force_join" else "playback_infeasible"
            suffix = "强制参加，保留风险" if req.policy == "force_join" else "建议不参加"
            playback_issues.append({
                "activity_id": req.activity_id, "activity_name": req.activity_name, "code": code,
                "message": f"{req.id} 到期前仍缺 {need} 播放；{suffix}",
            })
    return playback, unmet, playback_issues


def plan_posting(
    activities: list[dict[str, Any]], saved_status: dict[str, Any], segments: list[dict[str, Any]],
    view_counts: dict[str, int], today: date | None = None,
    *, daily_playback_capacity: int = DAILY_PLAYBACK_CAPACITY,
) -> dict[str, Any]:
    """Produce a deterministic, side-effect-free daily posting and playback plan."""
    today = today or date.today()
    # A plan is often generated partway through today. New Agent slots need a
    # one-hour lead time so the creator can review and prepare the next post.
    planning_now = datetime.now()
    today_not_before = planning_now + timedelta(hours=1)
    live_today = today == planning_now.date()
    requirements, issues = confirmed_requirements(activities, saved_status, segments, view_counts, today)
    # Preserve actual publishing evidence separately from committed future
    # schedules.  Only an uploaded video permits playback from today; a ready
    # video with a future `scheduled_at` must wait until that calendar date.
    had_uploaded_posts: dict[str, bool] = {}
    committed_first_day: dict[str, date] = {}
    for req in requirements:
        had_uploaded_posts[req.id] = any(
            segment.get("status") == "uploaded"
            and _number(segment.get("topic_id")) == req.topic_id
            and req.start <= (_segment_date(segment) or date.min) <= req.end
            for segment in segments
        )
        committed_days = [
            when for segment in segments
            if segment.get("status") == "ready"
            and _number(segment.get("topic_id")) == req.topic_id
            and is_manual_scheduled(segment)
            and (when := _date(segment.get("scheduled_at"))) is not None
            and req.start <= when <= req.end
            and not (segment.get("agent_activity_id") and str(segment.get("agent_activity_id")) != req.activity_id)
        ]
        if committed_days:
            committed_first_day[req.id] = min(committed_days)
    scheduled: list[dict[str, Any]] = []
    reserved_days: dict[date, list[dict[str, Any]]] = defaultdict(list)
    committed_calendar_days: list[date] = []
    # Published videos already consumed a daily posting slot. They must count
    # toward the soft eight-post target just like a ready scheduled post;
    # otherwise a late-day regeneration can add another eight slots after
    # seven videos have already gone live.
    for segment in segments:
        published_day = _segment_date(segment)
        if segment.get("status") != "uploaded" or not published_day or published_day < today:
            continue
        reserved_days[published_day].append({
            "segment_id": segment.get("id"),
            "topic_id": _number(segment.get("topic_id")),
            "date": published_day.isoformat(),
            "scheduled_at": str((segment.get("upload_result") or {}).get("uploaded_at") or ""),
            "existing": True,
            "published": True,
        })
    # Only timestamps explicitly saved by the creator are commitments. Agent
    # timestamps are a previous draft and must be movable on the next run.
    for segment in segments:
        when = _date(segment.get("scheduled_at"))
        if (segment.get("status") == "ready" and is_manual_scheduled(segment)
                and when and when >= today and _number(segment.get("topic_id"))):
            reserved_days[when].append({
                "segment_id": segment.get("id"), "topic_id": _number(segment.get("topic_id")),
                "date": when.isoformat(), "scheduled_at": str(segment.get("scheduled_at")),
                "existing": True,
            })
            committed_calendar_days.append(when)

    # A creator's manually timed posts are the calendar anchor. Generated
    # reservations may fill remaining capacity around them, but must never
    # invent earlier publishing days ahead of the first configured position.
    manual_calendar_anchor = min(committed_calendar_days) if committed_calendar_days else today

    # Posting is scheduled before playback.  The latter must begin no earlier
    # than the actual first post date, so computing it up front would retain a
    # stale calendar whenever posting order changes.
    #
    # Periodic requirements are placed first inside their own independent
    # windows so their fixed-window slots are accounted for in daily capacity
    # (and automatically credit any same-activity/topic normal requirement).
    # Normal requirements then stream sequentially in deadline order across
    # remaining daily capacity (<= DAILY_POSTING_TARGET), flowing continuously
    # across midnight rather than jumping ahead to hunt for a single-day whole
    # block.  Carryover slots are placed at the front of the next day so
    # adjacent posts belong to the same activity without unnecessary switching.
    # Playback-only requirements will later enter the playback calendar but do not need
    # another upload reservation.  In particular, a fully committed set of
    # scheduled posts may still need views after publication.
    remaining = [r for r in requirements if r.posts_remaining > 0]
    carryover_insert_pos: dict[date, int] = defaultdict(int)

    def _earliest_day_for(req: Requirement) -> date:
        earliest = max(today, manual_calendar_anchor, req.start)
        if live_today and earliest == today and today_not_before.date() > today:
            earliest += timedelta(days=1)
        return earliest

    def _record_slot(req: Requirement, day: date, *, is_carryover: bool = False) -> None:
        entry = {
            "activity_id": req.activity_id, "activity_name": req.activity_name, "topic_id": req.topic_id,
            "topic_name": req.topic_name, "date": day.isoformat(), "segment_id": None, "status": "待制作投稿",
            "requirement_ids": [req.id], "game_type": req.game_type,
        }
        if is_carryover:
            pos = carryover_insert_pos[day]
            reserved_days[day].insert(pos, entry)
            carryover_insert_pos[day] = pos + 1
        else:
            reserved_days[day].append(entry)
        scheduled.append(entry)
        for other in list(remaining):
            if other.activity_id == req.activity_id and other.topic_id == req.topic_id and other.start <= day <= other.end:
                other.posts_done += 1
                if other.id != req.id:
                    entry["requirement_ids"].append(other.id)
                if other.posts_remaining == 0:
                    remaining.remove(other)
        if req in remaining and req.posts_remaining == 0:
            remaining.remove(req)

    # Pass 1: Periodic requirements stay spread inside their exact independent
    # windows.  Placing them first ensures normal streaming respects periodic
    # capacity usage and avoids over-scheduling when an activity has both a
    # periodic tier and a normal tier on the same topic.
    while True:
        periodic_remaining = [r for r in remaining if r.kind != "normal"]
        if not periodic_remaining:
            break
        req = min(
            periodic_remaining,
            key=lambda r: (r.end, r.start, r.activity_id, r.topic_id, r.id),
        )
        earliest_day = _earliest_day_for(req)
        candidate_days = ([] if earliest_day > req.end else [
            earliest_day + timedelta(days=i)
            for i in range((req.end - earliest_day).days + 1)
        ])
        if not candidate_days:
            issues.append({"activity_id": req.activity_id, "activity_name": req.activity_name, "code": "expired_requirement", "message": f"{req.id} 已无可投稿自然日"})
            remaining.remove(req)
            continue
        day = min(candidate_days, key=lambda candidate: (len(reserved_days[candidate]), candidate))
        _record_slot(req, day)

    # Pass 2: Normal requirements stream sequentially in deadline order.
    # Each activity/topic fills remaining daily slots (< DAILY_POSTING_TARGET)
    # continuously across adjacent days so posts stay contiguous without
    # bouncing between activities.
    while remaining:
        req = min(
            remaining,
            key=lambda r: (r.end, r.start, r.activity_id, r.topic_id, r.id),
        )
        earliest_day = _earliest_day_for(req)
        candidate_days = ([] if earliest_day > req.end else [
            earliest_day + timedelta(days=i)
            for i in range((req.end - earliest_day).days + 1)
        ])
        if not candidate_days:
            issues.append({"activity_id": req.activity_id, "activity_name": req.activity_name, "code": "expired_requirement", "message": f"{req.id} 已无可投稿自然日"})
            remaining.remove(req)
            continue

        # One upload can fulfil every normal requirement for the same
        # activity/topic, so use the largest remaining count as the number of
        # physical posts in this batch.
        batch_posts = max(
            (other.posts_remaining for other in remaining
             if other.kind == "normal" and other.activity_id == req.activity_id
             and other.topic_id == req.topic_id),
            default=req.posts_remaining,
        )
        # Playback completion takes priority over the 8-post daily soft target:
        # if placing the first post after `playback_deadline` would leave too
        # few days to finish playback before `end`, anchor the first post in
        # `[earliest_day .. playback_deadline]` even if that exceeds 8 posts.
        effective_capacity = max(1, daily_playback_capacity)
        latest_playback_first_days = []
        for other in remaining:
            if (
                other.kind == "normal"
                and other.activity_id == req.activity_id
                and other.topic_id == req.topic_id
                and other.views_remaining > 0
                and not had_uploaded_posts.get(other.id)
            ):
                days_needed = math.ceil(other.views_remaining / effective_capacity)
                req_latest = other.end - timedelta(days=max(0, days_needed - 1))
                committed_day = committed_first_day.get(other.id)
                if committed_day is None or committed_day > req_latest:
                    latest_playback_first_days.append(req_latest)
        if latest_playback_first_days:
            playback_deadline = max(earliest_day, min(latest_playback_first_days))
            first_post_window = [d for d in candidate_days if d <= playback_deadline] or candidate_days
        else:
            first_post_window = candidate_days

        under_soft_in_first = [d for d in first_post_window if len(reserved_days[d]) < DAILY_POSTING_TARGET]
        planned_days: list[date] = []
        posts_left = batch_posts

        if under_soft_in_first:
            start_day = under_soft_in_first[0]
        else:
            # Every day before playback_deadline (or in the whole window) is
            # already at/above the soft target.  Anchor at least one post on
            # the least-loaded day in `first_post_window` so playback starts on
            # time, then continue streaming into remaining days.
            start_day = min(first_post_window, key=lambda d: (len(reserved_days[d]), d))
            planned_days.append(start_day)
            posts_left -= 1

        stream_window = [d for d in candidate_days if d >= start_day]
        # Track tentative load so multi-day streaming and overload balancing
        # account for slots already assigned within this batch.
        projected_load = {d: len(reserved_days[d]) for d in stream_window}
        for d in planned_days:
            projected_load[d] += 1

        for d in stream_window:
            if posts_left <= 0:
                break
            free = max(0, DAILY_POSTING_TARGET - projected_load[d])
            take = min(posts_left, free)
            if take > 0:
                planned_days.extend([d] * take)
                projected_load[d] += take
                posts_left -= take

        # No hard daily post cap: if the window's remaining <8 capacity is
        # exhausted, balance the leftover posts across `stream_window` by
        # lowest load (tie-break earliest date) so the batch stays contiguous
        # without an unnecessary last-day spike.
        while posts_left > 0:
            day_pick = min(stream_window, key=lambda d: (projected_load[d], d))
            planned_days.append(day_pick)
            projected_load[day_pick] += 1
            posts_left -= 1

        planned_days.sort()
        first_batch_day = planned_days[0]
        for day in planned_days:
            _record_slot(req, day, is_carryover=(day > first_batch_day))

    # Playback completion takes priority over the 8-post daily soft target.
    # If global playback contention still leaves a requirement short of views
    # before its deadline, pull its earliest movable slot earlier (breaking the
    # 8-post soft limit if needed) whenever doing so reduces the view deficit.
    _, unmet, _ = _allocate_playback(
        requirements, scheduled, had_uploaded_posts, committed_first_day, today, daily_playback_capacity
    )
    if unmet:
        for req in sorted(requirements, key=lambda r: (r.end, r.start, r.activity_id, r.topic_id, r.id)):
            if req.id not in unmet or had_uploaded_posts.get(req.id):
                continue
            earliest_allowed = max(today, manual_calendar_anchor, req.start)
            if live_today and earliest_allowed == today and today_not_before.date() > today:
                earliest_allowed += timedelta(days=1)
            req_slots = [s for s in scheduled if req.id in (s.get("requirement_ids") or [])]
            if not req_slots:
                continue
            earliest_slot = min(req_slots, key=lambda s: str(s.get("date") or ""))
            cur_day = _date(earliest_slot.get("date"))
            if not cur_day or cur_day <= earliest_allowed:
                continue
            best_day: date | None = None
            best_score: tuple[int, int, int, date] | None = None
            cur_req_unmet = unmet.get(req.id, 0)
            cur_total_unmet = sum(unmet.values())
            for offset in range((cur_day - earliest_allowed).days):
                cand = earliest_allowed + timedelta(days=offset)
                earliest_slot["date"] = cand.isoformat()
                _, trial_unmet, _ = _allocate_playback(
                    requirements, scheduled, had_uploaded_posts, committed_first_day, today, daily_playback_capacity
                )
                trial_req_unmet = trial_unmet.get(req.id, 0)
                trial_total_unmet = sum(trial_unmet.values())
                if trial_req_unmet < cur_req_unmet and trial_total_unmet <= cur_total_unmet:
                    score = (trial_req_unmet, trial_total_unmet, len(reserved_days[cand]), cand)
                    if best_score is None or score < best_score:
                        best_score = score
                        best_day = cand
            earliest_slot["date"] = cur_day.isoformat()
            if best_day is not None:
                if earliest_slot in reserved_days[cur_day]:
                    reserved_days[cur_day].remove(earliest_slot)
                earliest_slot["date"] = best_day.isoformat()
                reserved_days[best_day].append(earliest_slot)
                _, unmet, _ = _allocate_playback(
                    requirements, scheduled, had_uploaded_posts, committed_first_day, today, daily_playback_capacity
                )

    # Bind ready segments in numeric order.  No ready segment does not erase a
    # reservation: it remains a 72-hour production reminder candidate.
    ready = sorted(
        [s for s in segments if s.get("status") == "ready"
         and (not s.get("scheduled_at") or not is_manual_scheduled(s))],
        key=lambda s: (_number(s.get("number")), str(s.get("id") or "")),
    )
    unused_ready = list(ready)

    def attach_segment(item: dict[str, Any], segment: dict[str, Any]) -> None:
        """Attach display fields for one compatible ready segment to a slot."""
        item["segment_id"] = segment.get("id")
        # Calendar consumers need presentation/playback fields without
        # reloading the whole segment library.  Match the timed uploader's
        # exact title-selection priority, rather than always showing the
        # older clip title.
        saved_entry = saved_status.get(str(item.get("activity_id") or ""))
        prefix = str(saved_entry.get("title_prefix") or "").strip() if isinstance(saved_entry, dict) else ""
        suffix = str(saved_entry.get("title_suffix") or "").strip() if isinstance(saved_entry, dict) else ""
        item["segment_name"] = str(segment.get("file_name") or segment.get("id") or "")
        item["segment_title"], item["segment_title_source"] = resolve_upload_title(
            segment, title_prefix=prefix, title_suffix=suffix,
        )
        if prefix:
            item["title_prefix"] = prefix
        if suffix:
            item["title_suffix"] = suffix
        item["file_path"] = str(segment.get("file_path") or "")
        item["status"] = "ready"

    def bind(
        items: list[dict[str, Any]], *, require_game_match: bool,
        excluded_game_types: set[str] | None = None,
    ) -> None:
        for item in items:
            required_game = str(item.get("game_type") or "")
            match_index = next(
                (i for i, segment in enumerate(unused_ready)
                 if (
                     (_same_game_type(segment.get("game_type"), required_game) if require_game_match else True)
                     and (not excluded_game_types or _normalized_game_type(segment.get("game_type")) not in excluded_game_types)
                 )),
                None,
            )
            if match_index is None:
                continue
            segment = unused_ready.pop(match_index)
            attach_segment(item, segment)

    # A concretely bound game owns first claim to its ready clips.  Generic
    # activities must not borrow from any game with a bound activity, even if
    # a generic calendar slot is earlier; otherwise a later numbered episode
    # can publish before the episode reserved for its own game activity.
    calendar_order = [
        item
        for day in sorted(reserved_days)
        for item in reserved_days[day]
        if not item.get("existing")
    ]
    constrained_items = [item for item in calendar_order if str(item.get("game_type") or "") != ANY_GAME_TYPE]
    protected_game_types = {
        _normalized_game_type(item.get("game_type")) for item in constrained_items
        if _normalized_game_type(item.get("game_type"))
    }
    bind(constrained_items, require_game_match=True)
    bind(
        [item for item in calendar_order if str(item.get("game_type") or "") == ANY_GAME_TYPE],
        require_game_match=False,
        excluded_game_types=protected_game_types,
    )

    # Existing posts consume daily capacity, but their timestamps are already
    # fixed. Only the new posts share the remaining publishing window; using
    # published/manual entries as indexes would push the first new post back.
    for day, entries in reserved_days.items():
        not_before = today_not_before if live_today and day == today else None
        new_entries = [item for item in entries if not item.get("existing")]
        for index, item in enumerate(new_entries):
            item["scheduled_at"] = _slot_time(
                day, index, len(new_entries),
                str(item.get("segment_id") or item.get("activity_id")),
                not_before=not_before,
            )
        if len(entries) > HIGH_WORKLOAD_POSTS:
            issues.append({"activity_id": "", "code": "high_workload", "message": f"{day.isoformat()} 计划 {len(entries)} 稿，超过 10 稿高负荷阈值"})

    # Allocate playback after the posting calendar is final.  Deadline order
    # is deliberate: a high reward or a historical score must not use today's
    # capacity ahead of a nearer deadline.  Partial feasible allocation is
    # retained even when the remaining amount is reported as a risk.
    playback, _, playback_issues = _allocate_playback(
        requirements, scheduled, had_uploaded_posts, committed_first_day, today, daily_playback_capacity
    )
    issues.extend(playback_issues)

    # `scheduled` is assembled requirement-by-requirement, while a normal
    # batch may insert its after-midnight half at the front of the next day.
    # Return chronological slots so the calendar reads in the same order as
    # the actual timestamps.
    scheduled.sort(key=lambda item: str(item.get("scheduled_at") or ""))

    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "today": today.isoformat(), "posting_slots": scheduled,
        # Includes protected manually scheduled posts plus the Agent's new
        # movable assignments. Manual records retain their exact timestamp.
        "schedule_updates": [entry for entries in reserved_days.values() for entry in entries if entry.get("segment_id")],
        # JSON has no Infinity value.  ``null`` means the internally highest
        # priority: this requirement has no remaining view requirement.
        "playback_calendar": playback, "requirements": [asdict(r) | {"start": r.start.isoformat(), "end": r.end.isoformat(), "posts_remaining": r.posts_remaining, "views_remaining": r.views_remaining, "score": None if r.views_remaining == 0 else r.score} for r in requirements],
        "issues": issues,
    }


def deterministic_review(plan: dict[str, Any]) -> dict[str, Any]:
    """The mandatory hard-rule reviewer; an optional LLM can only add advice."""
    errors = []
    by_segment: dict[str, int] = defaultdict(int)
    for slot in plan.get("posting_slots", []):
        if slot.get("segment_id"):
            by_segment[str(slot["segment_id"])] += 1
        if not slot.get("topic_id"):
            errors.append("投稿槽缺少话题 ID")
    # Skipped/expired/missing-topic activities are reported as risks, not a
    # reason to reject the independent feasible schedule.  A forced join that
    # cannot meet the playback calendar remains a blocking error.
    errors.extend(issue["message"] for issue in plan.get("issues", []) if issue.get("code") in {"force_join_infeasible"})
    errors.extend(f"稿件 {segment_id} 被安排多次" for segment_id, count in by_segment.items() if count > 1)
    return {"verdict": "fail" if errors else "pass", "issues": errors}


def build_llm_schedule_context(
    activities: list[dict[str, Any]],
    saved_status: dict[str, Any],
    segments: list[dict[str, Any]],
    view_counts: dict[str, int],
    today: date | None = None,
) -> dict[str, Any]:
    """Build the only data the LLM is allowed to use for scheduling.

    AI analysis fields, activity value rankings, OCR/source evidence and other
    unconfirmed metadata are intentionally omitted.  This is also useful for
    auditing exactly what was sent to a configured model.
    """
    today = today or date.today()
    # This is the program-derived contract for the model.  The model may decide
    # dates/times and content bindings, but it must cover every unresolved
    # requirement below; it is not asked to choose which activity to abandon.
    computed_requirements, requirement_issues = confirmed_requirements(
        activities, saved_status, segments, view_counts, today
    )
    mandatory_requirements = [
        {
            "requirement_id": requirement.id,
            "activity_id": requirement.activity_id,
            "activity_name": requirement.activity_name,
            "topic_id": requirement.topic_id,
            "topic_name": requirement.topic_name,
            "start_date": requirement.start.isoformat(),
            "end_date": requirement.end.isoformat(),
            "kind": requirement.kind,
            "posts_remaining": requirement.posts_remaining,
            "views_remaining": requirement.views_remaining,
            "per_post_views": requirement.per_post_views,
            "reward": requirement.reward,
        }
        for requirement in computed_requirements
        if not requirement.complete
    ]
    clean_activities: list[dict[str, Any]] = []
    excluded: list[dict[str, str]] = []
    for activity in activities:
        activity_id = str(activity.get("id") or "")
        end = _date(activity.get("deadline"))
        start = _date(activity.get("start_time"))
        if end and end < today:
            continue
        saved = saved_status.get(activity_id, {})
        if not isinstance(saved, dict):
            saved = {"status": saved}
        if str(saved.get("status") or activity.get("status") or "").strip() == "不参加":
            continue
        clean_plan = []
        for tier in saved.get("plan", []) if isinstance(saved.get("plan"), list) else []:
            if not isinstance(tier, dict) or not _number(tier.get("topic_id")):
                continue
            clean_plan.append({
                "name": str(tier.get("name") or ""),
                "type": str(tier.get("type") or "normal"),
                "topic_id": _number(tier.get("topic_id")),
                "topic_name": str(tier.get("topic_name") or ""),
                "posts": _number(tier.get("posts")),
                "views": _number(tier.get("views")),
                "views_scope": str(tier.get("views_scope") or ""),
                "period_count": _number(tier.get("period_count") or tier.get("days")),
                "period_unit": str(tier.get("period_unit") or "day"),
                "remark": str(tier.get("remark") or ""),
                "reward": _number(tier.get("reward")),
            })
        if not start or not end:
            excluded.append({"activity_id": activity_id, "activity_name": str(activity.get("name") or ""), "reason": "missing_dates"})
            continue
        if not clean_plan:
            continue
        clean_activities.append({
            "activity_id": activity_id,
            "activity_name": str(activity.get("name") or ""),
            "start_date": start.isoformat(),
            "deadline": end.isoformat(),
            "manual_status": str(saved.get("status") or activity.get("status") or ""),
            "agent_policy": _policy(saved),
            "tiers": clean_plan,
        })

    clean_segments = []
    published_topic_stats: dict[str, dict[str, Any]] = {}
    for segment in sorted(segments, key=lambda item: (_number(item.get("number")), str(item.get("id") or ""))):
        bvid = _segment_bvid(segment)
        current_views = _number(view_counts.get(bvid)) if bvid else 0
        clean_segment = {
            "segment_id": str(segment.get("id") or ""),
            "number": _number(segment.get("number")),
            "status": str(segment.get("status") or ""),
            "title": str(segment.get("full_name") or segment.get("file_name") or ""),
            "game_type": str(segment.get("game_type") or "游戏"),
            "topic_id": _number(segment.get("topic_id")) or None,
            "topic_name": str(segment.get("topic_name") or ""),
            # Prior Agent drafts are deliberately presented as movable. The
            # model sees only manually saved timestamps as fixed commitments.
            "scheduled_at": segment.get("scheduled_at") if is_manual_scheduled(segment) else None,
            "schedule_source": "manual" if is_manual_scheduled(segment) else (
                "agent" if segment.get("scheduled_at") else None
            ),
        }
        if segment.get("status") == "uploaded":
            topic_key = str(_number(segment.get("topic_id")))
            if topic_key != "0":
                summary = published_topic_stats.setdefault(topic_key, {"topic_id": _number(segment.get("topic_id")), "topic_name": str(segment.get("topic_name") or ""), "uploaded_count": 0, "current_views": 0})
                summary["uploaded_count"] += 1
                summary["current_views"] += current_views
            # Individual published BV/title data is not needed for a posting
            # schedule; keeping it would make the model prompt unnecessarily huge.
            continue
        clean_segments.append(clean_segment)
    return {
        "today": today.isoformat(),
        "rules": {
            "daily_playback_capacity": DAILY_PLAYBACK_CAPACITY,
            "natural_day": "00:00-23:59",
            "posts_same_day_evenly_spaced": True,
            "random_minute_is_allowed": True,
            "one_video_one_topic": True,
            "period_ends_must_be_inside_activity": True,
            "periods_are_independently_selectable": True,
            "daily_posting_target": DAILY_POSTING_TARGET,
            "high_workload_threshold": HIGH_WORKLOAD_POSTS,
            "view_data_is_currently_cached": True,
        },
        "activities": clean_activities,
        "mandatory_requirements": mandatory_requirements,
        "segments": clean_segments,
        "published_topic_stats": list(published_topic_stats.values()),
        "excluded": excluded + requirement_issues,
    }


LLM_SCHEDULE_PROMPT = """你是 VideoFlow 投稿排期 Agent。请根据提供的人工确认活动规则、稿件状态和播放量，生成未来投稿与刷播排期。

数据约束：只能使用输入里的 mandatory_requirements、segments、published_topic_stats 和 rules。mandatory_requirements 已由程序从人工确认活动规划计算得出；不要使用或猜测任何 AI 分析、source_evidence、活动价值排序、OCR 或外部活动信息；不要编造 topic_id。一个视频只能绑定一个话题。

规划要求：
1. 只安排今天及以后、且在活动 start_date 到 deadline（含首尾）的投稿。
2. 普通档同一 topic_id 的奖励可以累积，但稿数条件取各自档位的最高要求；“单条/单稿/每条/均播 N”表示对应档位是 N 播放/稿，不要把无播放要求的稿数档乘上播放档的播放量。
3. 周期档从 deadline 倒推，每个周期独立可选；每个周期的稿件必须落在该周期内。周期奖励按总 reward / period_count 计算。
4. 周期档的 views 是该档位在整个活动期的累计播放目标，不按周期重复；kind=periodic_views 的 requirement 只安排刷播，不额外安排投稿。
5. 刷播完成优先级高于每天 8 稿上限：默认每天按 8 稿装载并尽量优先填满更早日期，但若按每天 8 稿会导致刷播无法在活动截止日前完成，允许提前投稿并突破每天 8 稿上限；每天超过 10 稿时标记 high_workload 风险。你只需返回每天的稿数；系统会按全天均匀分布生成具体时间和随机分钟，并按稿件 number 顺序绑定 ready 稿件。
6. mandatory_requirements 是程序计算出的必须完成清单。你必须为其中每个未完成 requirement 安排足够投稿和刷播；不得基于奖励、工作量或主观判断跳过活动。
7. 总刷播不超过每天 1800，必须在活动截止日前完成。没有 ready 稿件时可以输出待制作预留槽。
8. missing topic_id、缺日期、已过期活动不要安排。只有输入明确标记为 excluded 的活动不需安排。

为控制输出长度，不要展开每一条投稿槽，也不要返回 scheduled_at 或 segment_id。只返回 JSON，不要 Markdown：
{
  "summary": "简短说明",
  "posting_batches": [{"activity_id":"","topic_id":0,"requirement_ids":[""],"daily_post_counts":{"YYYY-MM-DD":1}}],
  "playback_batches": [{"date":"YYYY-MM-DD","allocations":[{"requirement_id":"","views":0}]}],
  "risks": [{"severity":"warning|error","activity_id":"","message":""}]
}
"""


def expand_llm_schedule(result: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """Expand compact LLM batches into auditable per-post/per-playback rows.

    Models decide dates and quantities only.  Exact posting times and ready
    bindings are deterministic system work, keeping an otherwise very large
    schedule below the model's output-token budget.
    """
    if not isinstance(result, dict) or "posting_batches" not in result:
        return result
    expanded = copy.deepcopy(result)
    slots: list[dict[str, Any]] = []
    for batch in expanded.get("posting_batches", []) or []:
        if not isinstance(batch, dict):
            continue
        requirement_ids = batch.get("requirement_ids") if isinstance(batch.get("requirement_ids"), list) else []
        for raw_day, raw_count in (batch.get("daily_post_counts") or {}).items():
            day = _date(raw_day)
            count = _number(raw_count)
            if not day or not count:
                continue
            for _ in range(count):
                slots.append({
                    "date": day.isoformat(), "activity_id": str(batch.get("activity_id") or ""),
                    "topic_id": _number(batch.get("topic_id")), "segment_id": "",
                    "status": "待制作投稿", "requirement_ids": requirement_ids,
                })

    # A ready item is always assigned in its existing numeric order. Only
    # explicitly manual timestamps are commitments; an Agent draft is movable.
    ready = sorted(
        [item for item in context.get("segments", []) if item.get("status") == "ready" and not item.get("scheduled_at")],
        key=lambda item: (_number(item.get("number")), str(item.get("segment_id") or "")),
    )
    slots.sort(key=lambda item: (item["date"], str(item.get("activity_id")), _number(item.get("topic_id"))))
    for slot, segment in zip(slots, ready):
        slot["segment_id"] = str(segment.get("segment_id") or "")
        slot["status"] = "ready"

    by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for slot in slots:
        by_day[slot["date"]].append(slot)
    for day_text, entries in by_day.items():
        day = _date(day_text)
        for index, slot in enumerate(entries):
            slot["scheduled_at"] = _slot_time(day, index, len(entries), str(slot.get("segment_id") or slot.get("requirement_ids")))

    requirement_map = {str(item.get("requirement_id")): item for item in context.get("mandatory_requirements", [])}
    playback: list[dict[str, Any]] = []
    for batch in expanded.get("playback_batches", []) or []:
        if not isinstance(batch, dict):
            continue
        for allocation in batch.get("allocations", []) or []:
            if not isinstance(allocation, dict):
                continue
            requirement_id = str(allocation.get("requirement_id") or "")
            requirement = requirement_map.get(requirement_id, {})
            playback.append({
                "date": str(batch.get("date") or ""), "requirement_id": requirement_id,
                "activity_id": str(requirement.get("activity_id") or ""),
                "topic_id": _number(requirement.get("topic_id")), "views": _number(allocation.get("views")),
                "reason": str(allocation.get("reason") or ""),
            })
    expanded["posting_slots"] = slots
    expanded["playback_calendar"] = playback
    return expanded


def validate_llm_schedule(result: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """Reject invented IDs/dates and hard-rule violations before showing output."""
    if not isinstance(result, dict):
        return {"ok": False, "errors": ["LLM 返回不是对象"]}
    activity_map = {str(item["activity_id"]): item for item in context.get("activities", [])}
    segment_map = {str(item["segment_id"]): item for item in context.get("segments", [])}
    topic_map = {str(item["activity_id"]): {str(t["topic_id"]) for t in item.get("tiers", [])} for item in context.get("activities", [])}
    requirement_map = {str(item["requirement_id"]): item for item in context.get("mandatory_requirements", [])}
    published_topics = {str(item.get("topic_id")) for item in context.get("published_topic_stats", []) if _number(item.get("uploaded_count"))}
    errors: list[str] = []
    per_day: dict[str, int] = defaultdict(int)
    used_segments: set[str] = set()
    post_coverage: dict[str, int] = defaultdict(int)
    view_coverage: dict[str, int] = defaultdict(int)
    first_post_day: dict[str, date] = {}
    scheduled_times_by_day: dict[str, list[datetime]] = defaultdict(list)
    for slot in result.get("posting_slots", []) or []:
        if not isinstance(slot, dict):
            errors.append("posting_slots 含非对象")
            continue
        aid, sid = str(slot.get("activity_id") or ""), str(slot.get("segment_id") or "")
        topic = str(_number(slot.get("topic_id")))
        if aid not in activity_map:
            errors.append(f"投稿槽使用了未知活动 {aid}")
            continue
        if topic not in topic_map.get(aid, set()):
            errors.append(f"活动 {aid} 使用了未在人工规划中的话题 {topic}")
        day = _date(slot.get("date") or slot.get("scheduled_at"))
        if not day:
            errors.append(f"活动 {aid} 的投稿日期无效")
        else:
            start = _date(activity_map[aid]["start_date"])
            end = _date(activity_map[aid]["deadline"])
            if day < start or day > end:
                errors.append(f"活动 {aid} 的投稿日期超出活动周期")
            per_day[day.isoformat()] += 1
        scheduled_at = str(slot.get("scheduled_at") or "")
        try:
            scheduled_moment = datetime.fromisoformat(scheduled_at.replace("Z", "+00:00"))
            if not day or scheduled_moment.date() != day:
                errors.append(f"活动 {aid} 的 scheduled_at 与 date 不一致")
            elif scheduled_moment.hour == 0 and scheduled_moment.minute == 0 and scheduled_moment.second == 0:
                errors.append(f"活动 {aid} 的投稿时间不能全部固定为整点")
            else:
                scheduled_times_by_day[day.isoformat()].append(scheduled_moment)
        except ValueError:
            errors.append(f"活动 {aid} 的 scheduled_at 格式无效")
        requirement_ids = slot.get("requirement_ids")
        if not isinstance(requirement_ids, list) or not requirement_ids:
            errors.append(f"活动 {aid} 的投稿槽缺少 requirement_ids")
        for requirement_id in requirement_ids if isinstance(requirement_ids, list) else []:
            requirement = requirement_map.get(str(requirement_id))
            if not requirement:
                errors.append(f"投稿槽引用了未知 requirement {requirement_id}")
                continue
            if aid != str(requirement["activity_id"]) or topic != str(requirement["topic_id"]):
                errors.append(f"requirement {requirement_id} 与投稿活动/话题不一致")
                continue
            if day:
                req_start, req_end = _date(requirement["start_date"]), _date(requirement["end_date"])
                if day < req_start or day > req_end:
                    errors.append(f"requirement {requirement_id} 的投稿不在其有效周期内")
                else:
                    post_coverage[str(requirement_id)] += 1
                    previous = first_post_day.get(str(requirement_id))
                    if previous is None or day < previous:
                        first_post_day[str(requirement_id)] = day
        if sid:
            if sid not in segment_map:
                errors.append(f"使用了未知稿件 {sid}")
            elif str(slot.get("status") or "") == "ready" and segment_map[sid].get("status") != "ready":
                errors.append(f"稿件 {sid} 不是 ready，不能标记为 ready 投稿")
            elif sid in used_segments:
                errors.append(f"稿件 {sid} 被安排了多个话题/时间")
            else:
                used_segments.add(sid)
    total_playback: dict[str, int] = defaultdict(int)
    for item in result.get("playback_calendar", []) or []:
        if not isinstance(item, dict):
            errors.append("playback_calendar 含非对象")
            continue
        day = _date(item.get("date"))
        views = _number(item.get("views"))
        if not day:
            errors.append("刷播日期无效")
        elif views:
            total_playback[day.isoformat()] += views
        aid = str(item.get("activity_id") or "")
        if aid and aid not in activity_map:
            errors.append(f"刷播使用了未知活动 {aid}")
        requirement_id = str(item.get("requirement_id") or "")
        requirement = requirement_map.get(requirement_id)
        if not requirement:
            errors.append(f"刷播引用了未知 requirement {requirement_id}")
            continue
        if aid != str(requirement["activity_id"]) or _number(item.get("topic_id")) != _number(requirement["topic_id"]):
            errors.append(f"requirement {requirement_id} 与刷播活动/话题不一致")
        if day:
            req_start, req_end = _date(requirement["start_date"]), _date(requirement["end_date"])
            if day < req_start or day > req_end:
                errors.append(f"requirement {requirement_id} 的刷播不在有效周期内")
            first_post = first_post_day.get(requirement_id)
            if str(requirement["topic_id"]) not in published_topics and (not first_post or day < first_post):
                errors.append(f"requirement {requirement_id} 在首条投稿前安排了刷播")
        view_coverage[requirement_id] += views
    for day, count in total_playback.items():
        if count > DAILY_PLAYBACK_CAPACITY:
            errors.append(f"{day} 刷播 {count} 超过每日 {DAILY_PLAYBACK_CAPACITY}")
    for day, count in per_day.items():
        if count > HIGH_WORKLOAD_POSTS:
            result.setdefault("risks", []).append({"severity": "warning", "message": f"{day} 投稿 {count} 稿，属于高负荷"})
    for day, moments in scheduled_times_by_day.items():
        # For N posts on a day the anchors are 00:00, 24/N, 2*24/N… .  Each
        # may vary by up to one random minute, as requested by the user.
        moments.sort()
        count = len(moments)
        if count < 2:
            continue
        midnight = datetime.combine(moments[0].date(), datetime.min.time(), moments[0].tzinfo)
        for index, moment in enumerate(moments):
            expected_seconds = (index * 24 * 60 * 60) // count
            actual_seconds = int((moment - midnight).total_seconds())
            if abs(actual_seconds - expected_seconds) > 60 * 60:
                errors.append(f"{day} 的 {count} 个投稿时间未在全天均匀分布")
                break
    for requirement_id, requirement in requirement_map.items():
        if post_coverage[requirement_id] < _number(requirement.get("posts_remaining")):
            errors.append(
                f"requirement {requirement_id} 少排了 { _number(requirement.get('posts_remaining')) - post_coverage[requirement_id] } 稿"
            )
        if view_coverage[requirement_id] < _number(requirement.get("views_remaining")):
            errors.append(
                f"requirement {requirement_id} 少排了 { _number(requirement.get('views_remaining')) - view_coverage[requirement_id] } 播放"
            )
    result["validation"] = {"ok": not errors, "errors": errors}
    return result
