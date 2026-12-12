"""Offline contracts for web-grounded game metadata analysis."""

from __future__ import annotations

import asyncio
import json
import unittest

from videoflow.manage import game_metadata


class FakeWebClient:
    def __init__(self, results=None):
        self.searches = []
        self.fetches = []
        self.results = results

    def search(self, query, max_results=5):
        self.searches.append((query, max_results))
        results = self.results if self.results is not None else [{
            "title": "山海奇旅官网",
            "url": "https://example.com/game",
            "snippet": "这是山海奇旅的公开介绍。",
        }]
        return {"query": query, "results": results, "truncated": False}

    def fetch(self, url, max_chars=4000):
        self.fetches.append((url, max_chars))
        return {
            "url": url,
            "excerpt": "山海奇旅支持 PC 与手机，是一款山海经题材游戏。",
            "truncated": False,
        }


class GameMetadataTests(unittest.TestCase):
    def test_model_tool_calls_are_executed_and_sources_returned(self):
        client = FakeWebClient()
        responses = [
            {
                "success": True,
                "text": None,
                "tool_calls": [{
                    "id": "call_search",
                    "type": "function",
                    "function": {
                        "name": "web_search",
                        "arguments": json.dumps({
                            "query": "山海奇旅 官网 Steam TapTap",
                            "max_results": 5,
                        }),
                    },
                }],
            },
            {
                "success": True,
                "text": json.dumps({
                    "platform": "端游/手游",
                    "description": "山海经题材游戏。",
                    "tags": ["山海奇旅", "山海经题材"],
                }, ensure_ascii=False),
                "tool_calls": None,
            },
        ]

        async def fake_llm(messages, config, **kwargs):
            if len(responses) == 2:
                self.assertEqual(kwargs["tools"], game_metadata.WEB_TOOLS)
            elif responses:
                self.assertEqual(messages[-1]["role"], "tool")
            return responses.pop(0)

        result = asyncio.run(game_metadata._analyze_async(
            "山海奇旅",
            {"llm_providers": []},
            json.loads,
            llm_call=fake_llm,
            web_client=client,
            allow_direct_search_fallback=True,
        ))

        self.assertEqual(client.searches[0][0], "山海奇旅 官网 Steam TapTap")
        self.assertEqual(result["platform"], "端游/手游")
        self.assertEqual(result["_sources"][0]["url"], "https://example.com/game")
        self.assertTrue(result["_search_used"])
        self.assertEqual(result["_search_mode"], "llm_tool")

    def test_no_tool_call_triggers_programmatic_search_before_analysis(self):
        client = FakeWebClient()
        final_json = json.dumps({
            "platform": "待确认",
            "description": "暂未检索到可靠公开资料。",
            "tags": ["山海奇旅"],
        }, ensure_ascii=False)
        responses = [
            {"success": True, "text": final_json, "tool_calls": None},
            {"success": True, "text": final_json, "tool_calls": None},
        ]

        async def fake_llm(messages, config, **kwargs):
            if len(responses) == 1:
                self.assertIn("程序代执行", messages[-1]["content"])
            return responses.pop(0)

        result = asyncio.run(game_metadata._analyze_async(
            "山海奇旅",
            {"llm_providers": []},
            json.loads,
            llm_call=fake_llm,
            web_client=client,
            allow_direct_search_fallback=True,
        ))

        self.assertEqual(len(client.searches), 1)
        self.assertIn("山海奇旅", client.searches[0][0])
        self.assertTrue(result["_search_used"])

    def test_empty_search_does_not_count_as_evidence(self):
        client = FakeWebClient(results=[])
        prompts = []

        async def fake_llm(messages, config, **kwargs):
            prompts.append(messages)
            if len(prompts) == 1:
                return {
                    "success": True,
                    "text": None,
                    "tool_calls": [{
                        "id": "call_search",
                        "type": "function",
                        "function": {
                            "name": "web_search",
                            "arguments": json.dumps({"query": "山海奇旅"}),
                        },
                    }],
                }
            return {
                "success": True,
                "text": json.dumps({
                    "platform": "待确认",
                    "description": "暂未检索到可靠公开资料。",
                    "tags": ["山海奇旅"],
                }, ensure_ascii=False),
                "tool_calls": None,
            }

        result = asyncio.run(game_metadata._analyze_async(
            "山海奇旅",
            {"llm_providers": []},
            json.loads,
            llm_call=fake_llm,
            web_client=client,
            allow_direct_search_fallback=True,
        ))

        self.assertEqual(len(client.searches), 2)
        self.assertEqual(result["platform"], "待确认")

    def test_fetch_tool_is_bounded_and_returns_source(self):
        client = FakeWebClient()
        result = game_metadata.execute_web_tool(
            "web_fetch",
            {"url": "https://example.com/game", "max_chars": 999999},
            client,
        )
        self.assertEqual(client.fetches, [("https://example.com/game", 5000)])
        compact = game_metadata._compact_fetch_result("山海奇旅", result)
        sources = game_metadata._sources_from_tool_result("web_fetch", compact)
        self.assertEqual(sources[0]["url"], "https://example.com/game")


if __name__ == "__main__":
    unittest.main()
