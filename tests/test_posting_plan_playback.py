"""Playback targets emitted by the posting-plan shortcut."""

import ast
from pathlib import Path

from videoflow.manage.posting_agent import _tier_required_views


def _load_playback_target_calculator():
    source = Path(__file__).resolve().parents[1] / "src/videoflow/manage/web.py"
    node = next(
        item
        for item in ast.parse(source.read_text()).body
        if isinstance(item, ast.FunctionDef)
        and item.name == "_calculate_playback_targets_from_plan"
    )
    namespace = {"_tier_required_views": _tier_required_views}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), "exec"), namespace)
    return namespace["_calculate_playback_targets_from_plan"]


def test_periodic_views_use_one_tier_level_target_for_playback_queue():
    calculate = _load_playback_target_calculator()
    plan = [{
        "type": "periodic",
        "topic_id": 11,
        "posts": 1,
        "period_count": 5,
        "period_unit": "day",
        "views": 1000,
        "views_scope": "tier",
    }]
    videos = [{"topic_id": 11, "upload_result": {"bvid": "BV1TEST"}}]
    result = calculate(plan, videos, {"BV1TEST": 200})
    assert result["videos"] == [{"bv": "BV1TEST", "target": 800}]
    assert "目标 1,000" in result["reasoning"]


def test_per_post_views_allocates_exact_deficit_per_video():
    calculate = _load_playback_target_calculator()
    plan = [{
        "type": "normal",
        "topic_id": 22,
        "posts": 5,
        "views": 0,
        "per_post_views": 200,
        "views_scope": "tier",
    }]
    videos = [
        {"topic_id": 22, "upload_result": {"bvid": f"BV{i}"}}
        for i in range(1, 6)
    ]
    current = {"BV1": 203, "BV2": 199, "BV3": 198, "BV4": 205, "BV5": 190}
    result = calculate(plan, videos, current)
    by_bv = {item["bv"]: item["target"] for item in result["videos"]}
    assert by_bv == {"BV1": 0, "BV2": 1, "BV3": 2, "BV4": 0, "BV5": 10}
    assert "单稿≥200" in result["reasoning"]


def test_per_post_views_combined_with_higher_total_views():
    calculate = _load_playback_target_calculator()
    plan = [{
        "type": "normal",
        "topic_id": 33,
        "posts": 3,
        "views": 1000,
        "per_post_views": 200,
        "views_scope": "tier",
    }]
    videos = [
        {"topic_id": 33, "upload_result": {"bvid": "BV1"}},
        {"topic_id": 33, "upload_result": {"bvid": "BV2"}},
        {"topic_id": 33, "upload_result": {"bvid": "BV3"}},
    ]
    # BV1=500, BV2=100 (+100->200), BV3=50 (+150->200) => projected=900, remaining=100 => ceil(100/3)=34 each
    current = {"BV1": 500, "BV2": 100, "BV3": 50}
    result = calculate(plan, videos, current)
    by_bv = {item["bv"]: item["target"] for item in result["videos"]}
    assert by_bv == {"BV1": 34, "BV2": 134, "BV3": 184}
    # After allocation every video >= 200 and total >= 1000
    assert all(current[bv] + by_bv[bv] >= 200 for bv in current)
    assert sum(current[bv] + by_bv[bv] for bv in current) >= 1000

