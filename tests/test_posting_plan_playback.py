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

