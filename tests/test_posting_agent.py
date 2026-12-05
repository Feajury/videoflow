from datetime import date, datetime
from unittest.mock import patch

from videoflow.manage.posting_agent import expand_llm_schedule, plan_posting, validate_llm_schedule


def _activity():
    return {"id": "a1", "name": "活动", "start_time": "2026-09-01", "deadline": "2026-11-01"}


def test_same_topic_normal_tiers_accumulate_reward_but_not_posts():
    status = {"a1": {"game_type": "__any__", "plan": [
        {"type": "normal", "topic_id": 1, "posts": 3, "views": 300, "reward": 20000},
        {"type": "normal", "topic_id": 1, "posts": 10, "views": 500, "reward": 30000},
    ]}}
    plan = plan_posting([_activity()], status, [], {}, date(2026, 9, 13))
    requirement = next(item for item in plan["requirements"] if item["kind"] == "normal")
    assert requirement["posts_required"] == 10
    assert requirement["views_required"] == 500
    assert requirement["reward"] == 50000


def test_periods_are_counted_back_from_deadline_and_are_independent():
    status = {"a1": {"game_type": "__any__", "plan": [{
        "type": "periodic", "topic_id": 1, "posts": 7, "period_count": 7,
        "period_unit": "week", "views": 100, "remark": "单稿100播放", "reward": 7000,
    }]}}
    plan = plan_posting([_activity()], status, [], {}, date(2026, 9, 13))
    periods = [item for item in plan["requirements"] if item["kind"] == "periodic"]
    assert len(periods) == 7
    assert periods[0]["end"] == "2026-11-01"
    assert periods[0]["views_required"] == 700
    assert periods[0]["reward"] == 1000


def test_periodic_per_post_remark_supplies_view_target_when_saved_views_is_zero():
    status = {"a1": {"plan": [{
        "type": "periodic", "topic_id": 1, "posts": 7, "period_count": 1,
        "period_unit": "week", "views": 0, "remark": "单稿100", "reward": 1,
    }]}}
    activity = {**_activity(), "start_time": "2026-09-07", "deadline": "2026-09-13"}
    plan = plan_posting([activity], status, [], {}, date(2026, 9, 13))
    requirement = next(item for item in plan["requirements"] if item["kind"] == "periodic")
    assert requirement["views_required"] == 700


def test_periodic_per_post_remark_accepts_playback_word_before_number():
    status = {"a1": {"plan": [{
        "type": "periodic", "topic_id": 1, "posts": 1, "period_count": 9,
        "period_unit": "month", "views": 0, "remark": "单稿播放100", "reward": 1,
    }]}}
    plan = plan_posting([_activity()], status, [], {}, date(2026, 9, 13))
    periodic = [item for item in plan["requirements"] if item["kind"] == "periodic"]
    assert periodic
    assert periodic[0]["views_required"] == 100


def test_periodic_tier_views_are_cumulative_not_repeated_per_cycle():
    activity = {**_activity(), "start_time": "2026-09-07", "deadline": "2026-09-11"}
    status = {"a1": {"plan": [{
        "type": "periodic", "topic_id": 1, "posts": 1, "period_count": 5,
        "period_unit": "day", "views": 1000, "views_scope": "tier",
        "reward": 10000,
    }]}}
    plan = plan_posting([activity], status, [], {}, date(2026, 9, 7))
    periodic_posts = [item for item in plan["requirements"] if item["kind"] == "periodic"]
    periodic_views = [item for item in plan["requirements"] if item["kind"] == "periodic_views"]
    assert len(periodic_posts) == 5
    assert all(item["views_required"] == 0 for item in periodic_posts)
    assert len(periodic_views) == 1
    assert periodic_views[0]["posts_required"] == 0
    assert periodic_views[0]["views_required"] == 1000
    assert sum(item["views"] for item in plan["playback_calendar"]) == 1000


def test_legacy_periodic_total_view_remark_is_used_as_cumulative_target():
    activity = {**_activity(), "start_time": "2026-09-07", "deadline": "2026-09-11"}
    status = {"a1": {"plan": [{
        "type": "periodic", "topic_id": 1, "posts": 1, "period_count": 5,
        "period_unit": "day", "views": 0, "views_scope": "tier",
        "remark": "总播放1000", "reward": 10000,
    }]}}
    plan = plan_posting([activity], status, [], {}, date(2026, 9, 7))
    periodic_views = next(item for item in plan["requirements"] if item["kind"] == "periodic_views")
    assert periodic_views["views_required"] == 1000


def test_completed_early_periods_count_toward_selectable_period_target():
    activity = {**_activity(), "start_time": "2026-08-01", "deadline": "2026-09-15"}
    status = {"a1": {"plan": [{
        "type": "periodic", "topic_id": 1, "posts": 1, "period_count": 15,
        "period_unit": "day", "views": 0, "reward": 1,
    }]}}
    segments = [
        {"id": f"uploaded-{day}", "status": "uploaded", "topic_id": 1,
         "upload_result": {"uploaded_at": f"2026-08-{day:02d}T08:00:00"}}
        for day in range(12, 27)
    ]
    plan = plan_posting([activity], status, segments, {}, date(2026, 9, 13))
    assert not [item for item in plan["requirements"] if item["kind"] == "periodic"]


def test_ready_segment_with_existing_publish_time_counts_as_a_committed_post():
    status = {"a1": {"plan": [{"type": "normal", "topic_id": 1, "posts": 3, "views": 0, "reward": 1}]}}
    activity = {**_activity(), "start_time": "2026-09-13", "deadline": "2026-09-16"}
    segments = [
        {"id": f"ready-{number}", "status": "ready", "topic_id": 1,
         "scheduled_at": f"2026-09-13T{number + 8:02d}:00:00"}
        for number in range(3)
    ]
    plan = plan_posting([activity], status, segments, {}, date(2026, 9, 13))
    requirement = next(item for item in plan["requirements"] if item["kind"] == "normal")
    assert requirement["posts_done"] == 3
    assert requirement["posts_remaining"] == 0
    assert not plan["posting_slots"]


def test_agent_scheduled_segment_is_movable_on_next_plan_run():
    status = {"a1": {"plan": [{"type": "normal", "topic_id": 1, "posts": 1, "views": 0, "reward": 1}]}}
    activity = {**_activity(), "start_time": "2026-09-13", "deadline": "2026-09-16"}
    segments = [{
        "id": "agent-draft", "number": 1, "status": "ready", "topic_id": 1,
        "scheduled_at": "2026-09-15T08:00:00", "schedule_source": "agent",
        "agent_scheduled_at": "2026-09-13T00:00:00",
    }]
    plan = plan_posting([activity], status, segments, {}, date(2026, 9, 13))
    assert plan["posting_slots"][0]["segment_id"] == "agent-draft"


def test_manually_saved_schedule_remains_a_commitment():
    status = {"a1": {"plan": [{"type": "normal", "topic_id": 1, "posts": 1, "views": 0, "reward": 1}]}}
    activity = {**_activity(), "start_time": "2026-09-13", "deadline": "2026-09-16"}
    segments = [{
        "id": "manual", "status": "ready", "topic_id": 1,
        "scheduled_at": "2026-09-15T08:00:00", "schedule_source": "manual",
    }]
    plan = plan_posting([activity], status, segments, {}, date(2026, 9, 13))
    requirement = next(item for item in plan["requirements"] if item["kind"] == "normal")
    assert requirement["posts_done"] == 1
    assert not plan["posting_slots"]


def test_view_only_requirement_creates_playback_but_not_another_post():
    status = {"a1": {"plan": [{"type": "normal", "topic_id": 1, "posts": 1, "views": 100, "reward": 1}]}}
    activity = {**_activity(), "start_time": "2026-09-13", "deadline": "2026-09-16"}
    segments = [{"id": "committed", "status": "ready", "topic_id": 1, "scheduled_at": "2026-09-13T08:00:00"}]
    plan = plan_posting([activity], status, segments, {}, date(2026, 9, 13))
    assert not plan["posting_slots"]
    assert sum(item["views"] for item in plan["playback_calendar"]) == 100


def test_uploaded_today_consumes_daily_posting_capacity():
    status = {"a1": {"plan": [{"type": "normal", "topic_id": 1, "posts": 2, "views": 0, "reward": 1}]}}
    activity = {**_activity(), "start_time": "2026-09-13", "deadline": "2026-09-16"}
    segments = [{
        "id": "uploaded-today", "status": "uploaded", "topic_id": 1,
        "upload_result": {"uploaded_at": "2026-09-13T08:00:00"},
    }]
    plan = plan_posting([activity], status, segments, {}, date(2026, 9, 13))
    assert len(plan["posting_slots"]) == 1
    assert plan["posting_slots"][0]["date"] == "2026-09-13"


class _AfternoonPlannerClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 10, 7, 13, 12, 30)


def test_uploaded_posts_do_not_delay_first_new_post_in_remaining_window():
    activity = {**_activity(), "start_time": "2026-10-07", "deadline": "2026-10-09"}
    status = {"a1": {"plan": [{"type": "normal", "topic_id": 1, "posts": 5, "views": 0}]}}
    segments = [{
        "id": f"published-{hour}", "status": "uploaded", "topic_id": 99,
        "upload_result": {"uploaded_at": f"2026-10-07T{hour:02d}:00:00"},
    } for hour in (0, 3, 7)]
    with patch("videoflow.manage.posting_agent.datetime", _AfternoonPlannerClock):
        plan = plan_posting([activity], status, segments, {}, date(2026, 10, 7))
    slots = plan["posting_slots"]
    assert len(slots) == 5
    assert all(slot["date"] == "2026-10-07" for slot in slots)
    first = datetime.fromisoformat(slots[0]["scheduled_at"])
    assert datetime(2026, 10, 7, 14, 12, 30) <= first < datetime(2026, 10, 7, 14, 13, 30)
    assert len(plan["schedule_updates"]) == 3


def test_manual_future_time_is_preserved_without_shifting_new_post_indexes():
    activity = {**_activity(), "start_time": "2026-10-07", "deadline": "2026-10-09"}
    status = {"a1": {"plan": [{"type": "normal", "topic_id": 1, "posts": 3, "views": 0}]}}
    segments = [{
        "id": "manual", "status": "ready", "topic_id": 99,
        "scheduled_at": "2026-10-07T18:45:00", "schedule_source": "manual",
    }]
    with patch("videoflow.manage.posting_agent.datetime", _AfternoonPlannerClock):
        plan = plan_posting([activity], status, segments, {}, date(2026, 10, 7))
    fixed = next(item for item in plan["schedule_updates"] if item["segment_id"] == "manual")
    assert fixed["scheduled_at"] == "2026-10-07T18:45:00"
    first = datetime.fromisoformat(plan["posting_slots"][0]["scheduled_at"])
    assert datetime(2026, 10, 7, 14, 12, 30) <= first < datetime(2026, 10, 7, 14, 13, 30)


def test_post_times_are_spread_over_a_natural_day():
    status = {"a1": {"game_type": "__any__", "plan": [{"type": "normal", "topic_id": 1, "posts": 3, "views": 0, "reward": 1}]}}
    activity = {**_activity(), "deadline": "2026-09-13"}
    plan = plan_posting([activity], status, [], {}, date(2026, 9, 13))
    times = [slot["scheduled_at"][11:16] for slot in plan["posting_slots"]]
    assert times == sorted(times)
    assert times[0][:2] == "00"
    assert times[1][:2] == "08"
    assert times[2][:2] == "16"
    assert any(value[3:] != "00" for value in times)


def test_normal_posts_prefer_one_contiguous_day_when_soft_capacity_allows():
    status = {"a1": {"game_type": "__any__", "plan": [{"type": "normal", "topic_id": 1, "posts": 4, "views": 0, "reward": 1}]}}
    activity = {**_activity(), "start_time": "2026-09-13", "deadline": "2026-09-16"}
    plan = plan_posting([activity], status, [], {}, date(2026, 9, 13))
    assert [slot["date"] for slot in plan["posting_slots"]] == ["2026-09-13"] * 4


def test_large_normal_batch_continues_into_the_next_adjacent_date():
    status = {"a1": {"plan": [{"type": "normal", "topic_id": 1, "posts": 11, "views": 0, "reward": 1}]}}
    activity = {**_activity(), "start_time": "2026-09-13", "deadline": "2026-09-14"}
    plan = plan_posting([activity], status, [], {}, date(2026, 9, 13))
    assert [slot["date"] for slot in plan["posting_slots"]].count("2026-09-13") == 8
    assert [slot["date"] for slot in plan["posting_slots"]].count("2026-09-14") == 3


def test_normal_batch_fills_remaining_today_capacity_and_carries_over_contiguously():
    activities = [
        {"id": "periodic", "name": "周期活动", "start_time": "2026-12-06", "deadline": "2026-12-06"},
        {"id": "early", "name": "早到期5稿", "start_time": "2026-12-01", "deadline": "2026-12-24"},
        {"id": "later", "name": "晚到期3稿", "start_time": "2026-12-01", "deadline": "2026-12-31"},
    ]
    status = {
        "periodic": {"plan": [{"type": "periodic", "topic_id": 10, "posts": 1, "period_count": 1, "period_unit": "day", "views": 0}]},
        "early": {"plan": [{"type": "normal", "topic_id": 20, "posts": 5, "views": 0}]},
        "later": {"plan": [{"type": "normal", "topic_id": 30, "posts": 3, "views": 0}]},
    }
    segments = [{
        "id": f"pub-{i}", "status": "uploaded", "topic_id": 99,
        "upload_result": {"uploaded_at": f"2026-12-05T0{i}:00:00"},
    } for i in range(4)]
    plan = plan_posting(activities, status, segments, {}, date(2026, 12, 5))
    slots = plan["posting_slots"]
    day1 = [s for s in slots if s["date"] == "2026-12-05"]
    day2 = [s for s in slots if s["date"] == "2026-12-06"]
    assert [s["activity_id"] for s in day1] == ["early"] * 4
    assert [s["activity_id"] for s in day2] == ["early", "periodic", "later", "later", "later"]


def test_normal_activities_stay_contiguous_across_days_in_deadline_order():
    activities = [
        {"id": "a1", "name": "活动1", "start_time": "2026-12-05", "deadline": "2026-12-20"},
        {"id": "a2", "name": "活动2", "start_time": "2026-12-05", "deadline": "2026-12-25"},
        {"id": "a3", "name": "活动3", "start_time": "2026-12-05", "deadline": "2026-12-30"},
    ]
    status = {
        "a1": {"plan": [{"type": "normal", "topic_id": 1, "posts": 5, "views": 0}]},
        "a2": {"plan": [{"type": "normal", "topic_id": 2, "posts": 8, "views": 0}]},
        "a3": {"plan": [{"type": "normal", "topic_id": 3, "posts": 3, "views": 0}]},
    }
    plan = plan_posting(activities, status, [], {}, date(2026, 12, 5))
    slots = plan["posting_slots"]
    assert [s["date"] for s in slots].count("2026-12-05") == 8
    assert [s["date"] for s in slots].count("2026-12-06") == 8
    assert [s["activity_id"] for s in slots] == ["a1"] * 5 + ["a2"] * 8 + ["a3"] * 3


def test_posting_order_prioritizes_earlier_deadline():
    activities = [
        {"id": "later", "name": "晚到期", "start_time": "2026-09-13", "deadline": "2026-09-20"},
        {"id": "urgent", "name": "早到期", "start_time": "2026-09-13", "deadline": "2026-09-14"},
    ]
    status = {
        "later": {"plan": [{"type": "normal", "topic_id": 1, "posts": 1, "views": 0}]},
        "urgent": {"plan": [{"type": "normal", "topic_id": 2, "posts": 1, "views": 0}]},
    }
    plan = plan_posting(activities, status, [], {}, date(2026, 9, 13))
    assert plan["posting_slots"][0]["activity_id"] == "urgent"
    urgent_day = next(slot["date"] for slot in plan["posting_slots"] if slot["activity_id"] == "urgent")
    later_day = next(slot["date"] for slot in plan["posting_slots"] if slot["activity_id"] == "later")
    assert urgent_day <= later_day


def test_post_only_tier_does_not_multiply_single_post_view_tier():
    status = {"a1": {"game_type": "__any__", "plan": [
        {"type": "normal", "topic_id": 1, "posts": 15, "views": 0, "reward": 5000},
        {"type": "normal", "topic_id": 1, "posts": 6, "views": 600, "remark": "单条100", "reward": 2000},
    ]}}
    plan = plan_posting([_activity()], status, [], {}, date(2026, 9, 13))
    requirement = next(item for item in plan["requirements"] if item["kind"] == "normal")
    assert requirement["posts_required"] == 15
    assert requirement["views_required"] == 600


def test_normal_tier_explicit_views_overrides_per_post_remark():
    status = {"a1": {"game_type": "__any__", "plan": [
        {"type": "normal", "topic_id": 1, "posts": 2, "views": 4000, "remark": "单稿1000", "reward": 20000},
        {"type": "normal", "topic_id": 1, "posts": 5, "views": 8000, "remark": "单稿1000", "reward": 30000},
    ]}}
    plan = plan_posting([_activity()], status, [], {}, date(2026, 9, 13))
    requirement = next(item for item in plan["requirements"] if item["kind"] == "normal")
    assert requirement["posts_required"] == 5
    assert requirement["views_required"] == 8000
    assert requirement["per_post_views"] is False


def test_normal_tier_structured_per_post_views_tracks_per_video_deficit():
    status = {"a1": {"game_type": "__any__", "plan": [
        {"type": "normal", "topic_id": 1, "posts": 5, "views": 0, "per_post_views": 200, "views_scope": "tier"},
    ]}}
    segments = [
        {"id": f"s{i}", "status": "uploaded", "topic_id": 1,
         "upload_result": {"bvid": f"BV{i}", "uploaded_at": "2026-09-13T08:00:00"}}
        for i in range(1, 6)
    ]
    # Total is 1005 >= 1000, yet BV2/BV3/BV5 are below 200 (deficit = 1 + 2 + 10 = 13)
    view_counts = {"BV1": 213, "BV2": 199, "BV3": 198, "BV4": 205, "BV5": 190}
    plan = plan_posting([_activity()], status, segments, view_counts, date(2026, 9, 13))
    requirement = next(item for item in plan["requirements"] if item["kind"] == "normal")
    assert requirement["views_required"] == 1000
    assert requirement["views_remaining"] == 13
    assert requirement["per_post_views"] is True


def test_title_prefix_and_suffix_apply_without_duplication():
    from videoflow.manage.posting_agent import resolve_upload_title
    seg = {"id": "s1", "number": 1, "status": "ready", "game_type": "原神", "title": "深渊满星"}
    title, _ = resolve_upload_title(seg, title_prefix="【活动】", title_suffix="【B站笑点大赛】")
    assert title == "【活动】原神01：深渊满星【B站笑点大赛】"

    # Already having the same prefix/suffix must not duplicate them.
    seg_dup = {
        "id": "s2", "number": 2, "status": "ready", "title_source": "manual_confirmed",
        "full_name": "【活动】深渊满星【B站笑点大赛】",
    }
    title2, _ = resolve_upload_title(seg_dup, title_prefix="【活动】", title_suffix="【B站笑点大赛】")
    assert title2 == "【活动】深渊满星【B站笑点大赛】"

    # Calendar preview from plan_posting also reflects activity title_prefix/title_suffix.
    status = {"a1": {
        "game_type": "原神",
        "title_prefix": "【前缀】",
        "title_suffix": "【后缀】",
        "plan": [{"type": "normal", "topic_id": 1, "posts": 1, "views": 0}],
    }}
    plan = plan_posting([_activity()], status, [seg], {}, date(2026, 9, 13))
    assert plan["posting_slots"][0]["segment_title"] == "【前缀】原神01：深渊满星【后缀】"


def test_activity_game_binding_only_uses_matching_ready_segments():
    status = {"a1": {"game_type": "原神", "plan": [
        {"type": "normal", "topic_id": 1, "posts": 1, "views": 0, "reward": 1},
    ]}}
    segments = [
        {"id": "wrong", "number": 1, "status": "ready", "game_type": "鸣潮"},
        {"id": "right", "number": 2, "status": "ready", "game_type": "原神",
         "file_name": "片段.mp4", "full_name": "原神_片段标题", "file_path": "/video/clip.mp4"},
    ]
    plan = plan_posting([_activity()], status, segments, {}, date(2026, 9, 13))
    assert plan["posting_slots"][0]["segment_id"] == "right"
    assert plan["posting_slots"][0]["game_type"] == "原神"
    assert plan["posting_slots"][0]["segment_name"] == "片段.mp4"
    assert plan["posting_slots"][0]["segment_title"] == "原神_片段标题"


def test_activity_with_explicit_no_game_requirement_accepts_any_ready_segment():
    status = {"a1": {"game_type": "__any__", "plan": [
        {"type": "normal", "topic_id": 1, "posts": 1, "views": 0, "reward": 1},
    ]}}
    segments = [{"id": "any", "number": 1, "status": "ready", "game_type": "鸣潮"}]
    plan = plan_posting([_activity()], status, segments, {}, date(2026, 9, 13))
    assert plan["posting_slots"][0]["segment_id"] == "any"


def test_game_bound_activity_claims_matching_ready_video_before_earlier_generic_activity():
    activities = [
        {"id": "generic", "name": "通用", "start_time": "2026-09-13", "deadline": "2026-09-14"},
        {"id": "bound", "name": "绑定游戏", "start_time": "2026-09-13", "deadline": "2026-09-16"},
    ]
    status = {
        "generic": {"plan": [{"type": "normal", "topic_id": 1, "posts": 1, "views": 0}]},
        "bound": {"game_type": "原神", "plan": [{"type": "normal", "topic_id": 2, "posts": 1, "views": 0}]},
    }
    segments = [
        {"id": "genshin", "number": 1, "status": "ready", "game_type": "原神"},
        {"id": "other", "number": 2, "status": "ready", "game_type": "鸣潮"},
    ]
    plan = plan_posting(activities, status, segments, {}, date(2026, 9, 13))
    by_activity = {slot["activity_id"]: slot["segment_id"] for slot in plan["posting_slots"]}
    assert by_activity == {"generic": "other", "bound": "genshin"}


def test_activity_without_game_configuration_accepts_any_ready_segment():
    status = {"a1": {"plan": [
        {"type": "normal", "topic_id": 1, "posts": 1, "views": 0, "reward": 1},
    ]}}
    segments = [{"id": "any", "number": 1, "status": "ready", "game_type": "鸣潮"}]
    plan = plan_posting([_activity()], status, segments, {}, date(2026, 9, 13))
    assert plan["posting_slots"][0]["segment_id"] == "any"


def _llm_context():
    return {
        "activities": [{
            "activity_id": "a1", "start_date": "2026-09-13", "deadline": "2026-09-15",
            "tiers": [{"topic_id": 11}],
        }],
        "segments": [{"segment_id": "s1", "status": "ready"}, {"segment_id": "s2", "status": "ready"}],
        "published_topic_stats": [],
        "mandatory_requirements": [{
            "requirement_id": "a1:11:normal", "activity_id": "a1", "topic_id": 11,
            "start_date": "2026-09-13", "end_date": "2026-09-15",
            "posts_remaining": 2, "views_remaining": 120,
        }],
    }


def test_llm_schedule_must_cover_every_program_requirement():
    result = {
        "posting_slots": [{
            "date": "2026-09-13", "scheduled_at": "2026-09-13T00:17:00",
            "activity_id": "a1", "topic_id": 11, "segment_id": "s1", "status": "ready",
            "requirement_ids": ["a1:11:normal"],
        }],
        "playback_calendar": [{
            "date": "2026-09-13", "activity_id": "a1", "topic_id": 11,
            "requirement_id": "a1:11:normal", "views": 120,
        }],
    }
    checked = validate_llm_schedule(result, _llm_context())
    assert not checked["validation"]["ok"]
    assert "少排了 1 稿" in checked["validation"]["errors"][0]


def test_llm_schedule_accepts_complete_constrained_schedule():
    result = {
        "posting_slots": [
            {"date": "2026-09-13", "scheduled_at": "2026-09-13T00:17:00", "activity_id": "a1", "topic_id": 11, "segment_id": "s1", "status": "ready", "requirement_ids": ["a1:11:normal"]},
            {"date": "2026-09-14", "scheduled_at": "2026-09-14T12:19:00", "activity_id": "a1", "topic_id": 11, "segment_id": "s2", "status": "ready", "requirement_ids": ["a1:11:normal"]},
        ],
        "playback_calendar": [{"date": "2026-09-14", "activity_id": "a1", "topic_id": 11, "requirement_id": "a1:11:normal", "views": 120}],
    }
    checked = validate_llm_schedule(result, _llm_context())
    assert checked["validation"]["ok"]


def test_compact_llm_batches_expand_before_validation():
    compact = {
        "posting_batches": [{
            "activity_id": "a1", "topic_id": 11, "requirement_ids": ["a1:11:normal"],
            "daily_post_counts": {"2026-09-13": 1, "2026-09-14": 1},
        }],
        "playback_batches": [{
            "date": "2026-09-14", "allocations": [{"requirement_id": "a1:11:normal", "views": 120}],
        }],
    }
    expanded = expand_llm_schedule(compact, _llm_context())
    assert len(expanded["posting_slots"]) == 2
    assert [slot["segment_id"] for slot in expanded["posting_slots"]] == ["s1", "s2"]
    assert validate_llm_schedule(expanded, _llm_context())["validation"]["ok"]


def test_playback_completion_overrides_daily_eight_post_soft_limit():
    # Earlier-deadline activities fill 2026-11-24..2026-11-28 to 8 posts/day.
    # A 15-post, 7000-view activity ending 2026-11-30 needs 6 days of playback
    # (1200/day), so its first post must land on or before 2026-11-25 even if
    # that breaks the 8-post/day soft target.
    activities = [
        {"id": f"fill-{i}", "name": f"占位{i}", "start_time": "2026-11-24", "deadline": f"2026-11-{24 + i}"}
        for i in range(5)
    ] + [
        {"id": "anqv", "name": "暗区端游", "start_time": "2026-11-01", "deadline": "2026-11-30"},
    ]
    status = {
        f"fill-{i}": {"plan": [{"type": "normal", "topic_id": 100 + i, "posts": 8, "views": 0}]}
        for i in range(5)
    }
    status["anqv"] = {"plan": [{"type": "normal", "topic_id": 999, "posts": 15, "views": 7000, "reward": 15000}]}
    plan = plan_posting(activities, status, [], {}, date(2026, 11, 24), daily_playback_capacity=1200)
    anqv_dates = sorted(slot["date"] for slot in plan["posting_slots"] if slot["activity_id"] == "anqv")
    assert anqv_dates[0] <= "2026-11-25"
    assert sum(pb["views"] for pb in plan["playback_calendar"] if pb["activity_id"] == "anqv") == 7000
    assert not any(issue["code"] == "playback_infeasible" for issue in plan["issues"])


def test_playback_contention_pulls_first_post_earlier_across_eight_post_limit():
    # fill-0 fills 2026-11-25 with 8 posts (0 views).
    # fill-1 fills 2026-11-26 with 8 posts and uses all 1200 playback on 2026-11-26.
    # target ends 2026-11-28 and needs 2400 views (2 days). Starting on 2026-11-27
    # only gives 2026-11-27..28 = 2400 views, wait - make target need 3600 views (3 days):
    # 2026-11-25, 2026-11-27, 2026-11-28 = 3600 views, so target must pull a post to 2026-11-25!
    activities = [
        {"id": "fill-0", "name": "占位0", "start_time": "2026-11-25", "deadline": "2026-11-25"},
        {"id": "fill-1", "name": "占位1", "start_time": "2026-11-26", "deadline": "2026-11-26"},
        {"id": "target", "name": "高刷播", "start_time": "2026-11-25", "deadline": "2026-11-28"},
    ]
    status = {
        "fill-0": {"plan": [{"type": "normal", "topic_id": 1, "posts": 8, "views": 0}]},
        "fill-1": {"plan": [{"type": "normal", "topic_id": 2, "posts": 8, "views": 1200}]},
        "target": {"plan": [{"type": "normal", "topic_id": 3, "posts": 2, "views": 3600}]},
    }
    plan = plan_posting(activities, status, [], {}, date(2026, 11, 25), daily_playback_capacity=1200)
    target_dates = sorted(slot["date"] for slot in plan["posting_slots"] if slot["activity_id"] == "target")
    assert target_dates[0] == "2026-11-25"
    assert sum(pb["views"] for pb in plan["playback_calendar"] if pb["activity_id"] == "target") == 3600
    assert not any(issue["code"] == "playback_infeasible" for issue in plan["issues"])
