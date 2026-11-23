#!/usr/bin/env python3
"""Probe VideoFlow's configured text-model providers without printing secrets.

Examples:
  .venv/bin/python scripts/test_llm_connection.py
  .venv/bin/python scripts/test_llm_connection.py --all
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
import time
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
LLM_CALLER_SRC = PROJECT_ROOT.parent / "runoobThings" / "llm_caller" / "src"
if str(LLM_CALLER_SRC) not in sys.path:
    sys.path.insert(0, str(LLM_CALLER_SRC))

from llm_caller import call_text_llm, get_config_path, load_config  # noqa: E402


MESSAGES = [{"role": "user", "content": "只返回 OK，不要解释。"}]


def build_fixed_long_messages() -> list[dict]:
    """Build a deterministic, production-shaped long schedule request.

    This intentionally does not read current application data: repeated runs
    must send byte-for-byte equivalent business content so latency changes are
    attributable to the provider rather than changing local state.
    """
    activities = []
    for activity_index in range(1, 25):
        activity_id = 1000 + activity_index
        activities.append({
            "activity_id": activity_id,
            "name": f"固定测试活动{activity_index:02d}",
            "topic_id": 200000 + activity_index,
            "deadline": f"2026-10-{(activity_index % 28) + 1:02d}",
            "tiers": [{
                "tier": "normal",
                "posts": 7 + (activity_index % 4),
                "views": 100 * (1 + activity_index % 5),
                "reward": 1000 * activity_index,
                "period": "weekly" if activity_index % 3 == 0 else None,
            }],
        })
    segments = []
    for segment_index in range(1, 489):
        segments.append({
            "segment_id": f"fixed_seg_{segment_index:04d}",
            "name": f"固定稿件{segment_index:04d}.mp4",
            "title": f"固定游戏素材 {segment_index:04d}",
            "game_type": f"游戏分区{(segment_index % 12) + 1:02d}",
            "status": "ready" if segment_index % 5 else "draft",
            "available": True,
            "posted": False,
            "planned": False,
        })
    context = {
        "scenario": "fixed_long_posting_schedule_probe_v1",
        "today": "2026-09-13",
        "daily_post_limit": 8,
        "playback_capacity_per_day": 1200,
        "rules": [
            "周期投稿必须在对应周期内完成",
            "一条稿件只能绑定一个话题",
            "普通投稿尽量安排在相邻时间",
            "优先匹配活动关联游戏，其余稿件再匹配无要求活动",
            "按活动到期时间优先排期",
        ],
        "activities": activities,
        "segments": segments,
    }
    prompt = (
        "你是投稿排期助手。请根据以下固定测试数据生成可执行的投稿计划。"
        "只返回严格 JSON，字段为 schedule、warnings、unassigned。"
        "不要省略任何必要的日期、稿件或活动绑定信息。\n"
        + json.dumps(context, ensure_ascii=False, separators=(",", ":"))
    )
    return [{"role": "user", "content": prompt}]


def build_fixed_title_messages() -> list[dict]:
    """Build a deterministic version of VideoFlow's real title prompt."""
    ocr_texts = [
        "战斗准备界面\n选择角色\n开始游戏",
        "任务目标：完成关卡挑战\n剩余时间 08:42",
        "胜利\n奖励结算\n获得经验与道具",
    ]
    history = [f"固定历史标题{index:02d}" for index in range(1, 61)]
    prompt = f"""你是资深 B 站游戏区标题编辑。根据 OCR 文字，为一条动作游戏视频写 5 个可直接投稿的标题候选。

OCR 文字：{json.dumps(ocr_texts, ensure_ascii=False)}
已有标题（绝不能重复或改写得过于相似）：{json.dumps(history, ensure_ascii=False)}

标题风格：简洁、口语、有画面感和一点梗，让人想点开，但不要标题党。两字标题优先，信息不足时可用 3～8 字补足语义。
硬规则：
1. 每条 2～8 个汉字，标题只写内容主体；不要游戏名、序号、“第几期”、话题标签、引号或 Emoji。
2. 不能编造 OCR 里没有的具体角色、地图、战绩、剧情或机制；OCR 信息不足时写泛化但真实的现场感。
3. 禁用“震惊”“必看”“史上最”“不看后悔”等低质标题党；不要重复同一种句式。
4. 不能与已有标题重复，也不能仅替换近义词或语序形成近重复；5 条彼此也要有差异。
5. 按最推荐、最适合投稿的顺序排列，第一条必须是最佳推荐。
6. 只返回严格 JSON，不要 Markdown 或解释：{{"titles":["最佳标题","标题2","标题3","标题4","标题5"]}}。"""
    return [{"role": "user", "content": prompt}]


def probe(config: dict, label: str, messages: list[dict] = MESSAGES, max_tokens: int = 16) -> bool:
    started = time.monotonic()
    prompt_chars = sum(len(str(item.get("content", ""))) for item in messages)
    result = call_text_llm(messages, config, temperature=0.0, max_tokens=max_tokens)
    elapsed = time.monotonic() - started
    if result.get("success"):
        print(f"PASS  {label}  prompt_chars={prompt_chars} provider={result.get('provider_name') or 'unknown'}  elapsed={elapsed:.1f}s  text={str(result.get('text') or '').strip()[:160]!r}")
        return True
    reasons = "; ".join(str(item) for item in result.get("fail_reasons", []))
    print(f"FAIL  {label}  elapsed={elapsed:.1f}s  reasons={reasons}")
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all", action="store_true", help="isolate and test every enabled provider")
    parser.add_argument("--long", action="store_true", help="use the fixed 488-segment long schedule fixture")
    parser.add_argument("--title", action="store_true", help="use the fixed title-generation fixture")
    parser.add_argument("--dump-long", metavar="PATH", help="write the exact fixed long prompt to PATH without calling a model")
    args = parser.parse_args()

    if args.dump_long:
        prompt = (build_fixed_title_messages() if args.title else build_fixed_long_messages())[0]["content"]
        Path(args.dump_long).write_text(prompt, encoding="utf-8")
        print(f"wrote fixed long prompt: {args.dump_long} chars={len(prompt)}")
        return 0

    config = load_config()
    providers = [item for item in config.get("llm_providers", []) if item.get("enabled")]
    print(f"config={get_config_path()} enabled_providers={len(providers)}")
    if not providers:
        print("FAIL  no enabled text providers")
        return 2

    messages = build_fixed_title_messages() if args.title else (build_fixed_long_messages() if args.long else MESSAGES)
    max_tokens = 500 if args.title else (1200 if args.long else 16)
    scenario = "fixed title" if args.title else ("fixed long schedule" if args.long else "short probe")
    if not args.all:
        return 0 if probe(config, scenario, messages, max_tokens) else 1

    passed = 0
    for provider_index, provider in enumerate(providers, start=1):
        isolated = copy.deepcopy(config)
        for item in isolated.get("llm_providers", []):
            item["enabled"] = item.get("name") == provider.get("name")
        label = f"{provider_index}/{len(providers)} {provider.get('name') or provider.get('type') or 'unnamed'} ({provider.get('model') or 'default'})"
        passed += probe(isolated, label + (" fixed long schedule" if args.long else ""), messages, max_tokens)
    print(f"summary={passed}/{len(providers)} providers reachable")
    return 0 if passed == len(providers) else 1


if __name__ == "__main__":
    raise SystemExit(main())
