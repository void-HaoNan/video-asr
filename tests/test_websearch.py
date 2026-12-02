# -*- coding: utf-8 -*-
"""Bing 检索解析的离线回归：只 mock urlopen，不联网。"""
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import websearch


HTML = """
<li class="b_algo"><h2><a href="https://example.com/a">标题 A</a></h2><p>摘要 A</p></li>
<li class="b_algo"><h2><a href="https://example.com/b">标题 B</a></h2><p>摘要 B</p></li>
<li class="b_algo"><h2><a href="https://example.com/empty">无摘要</a></h2><p></p></li>
"""


class _Response:
    def __init__(self, body):
        self._body = body.encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class WebSearchTest(unittest.TestCase):
    def test_search_parses_title_url_and_snippet(self):
        with mock.patch.object(websearch.urllib.request, "urlopen",
                               return_value=_Response(HTML)):
            rows = websearch.search("测试", limit=2)
        self.assertEqual([row["title"] for row in rows], ["标题 A", "标题 B"])
        self.assertEqual(rows[0]["url"], "https://example.com/a")
        self.assertEqual(rows[0]["snippet"], "摘要 A")

    def test_search_keeps_valid_title_and_url_without_snippet(self):
        with mock.patch.object(websearch.urllib.request, "urlopen",
                               return_value=_Response(HTML)):
            rows = websearch.search("测试", limit=3)
        self.assertEqual(len(rows), 3, "无 snippet 但 title/url 有效的结果也应保留")
        self.assertEqual(rows[2]["title"], "无摘要")
        self.assertEqual(rows[2]["url"], "https://example.com/empty")
        self.assertEqual(rows[2]["snippet"], "")

    def test_search_many_caps_each_query_by_remaining_total_and_time_budget(self):
        calls = []

        def fake_search(query, limit=3, timeout=8):
            calls.append((query, limit, timeout))
            return [{"title": query, "url": "https://example.com/" + query, "snippet": ""}]

        with mock.patch.object(websearch, "search", side_effect=fake_search):
            rows = websearch.search_many(["a", "b", "c"], limit=5, max_total=2, budget_s=7.0)

        self.assertEqual(len(rows), 2)
        self.assertEqual(calls[0][1], 2, "首个查询的条数上限不得超过全局剩余预算")
        self.assertEqual(calls[1][1], 1, "第二个查询只能用剩余的 1 条预算")
        for _, _, timeout in calls:
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 7.0, "单查询超时不得超过全局剩余时间预算")

    def test_search_many_does_not_inflate_a_small_budget(self):
        calls = []

        def fake_search(query, limit=3, timeout=8):
            calls.append((query, limit, timeout))
            return [{"title": query, "url": "https://example.com/" + query, "snippet": ""}]

        with mock.patch.object(websearch, "search", side_effect=fake_search):
            rows = websearch.search_many(["a", "b"], limit=2, max_total=2, budget_s=1.0)

        self.assertEqual(len(rows), 2)
        for _, _, timeout in calls:
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 1.0,
                                 "剩余预算应按调用方给定的 budget_s 计算，不得悄悄抬到 5 秒")

    def test_search_many_timeout_is_the_remaining_soft_budget(self):
        calls = []

        def fake_search(query, limit=3, timeout=8):
            calls.append((query, limit, timeout))
            return [{"title": query, "url": "https://example.com/" + query, "snippet": ""}]

        # deadline 创建、首轮剩余、次轮剩余各取一次 monotonic。
        with mock.patch.object(websearch, "search", side_effect=fake_search), \
                mock.patch("time.monotonic", side_effect=[100.0, 100.0, 102.5]):
            websearch.search_many(["a", "b"], limit=1, max_total=2, budget_s=10.0)

        self.assertEqual([timeout for _, _, timeout in calls], [8.0, 7.5],
                         "每次 socket timeout 只按剩余预算收窄；它不是硬墙钟上限")

    def test_search_returns_empty_on_network_error(self):
        with mock.patch.object(websearch.urllib.request, "urlopen",
                               side_effect=OSError("offline")):
            self.assertEqual(websearch.search("测试"), [])

    def test_search_many_deduplicates_and_caps_total(self):
        def fake_search(query, limit=3, timeout=8):
            return [
                {"title": query, "url": "https://example.com/same", "snippet": ""},
                {"title": query, "url": "https://example.com/" + query, "snippet": ""},
            ]

        with mock.patch.object(websearch, "search", side_effect=fake_search):
            rows = websearch.search_many(["a", "b", "c"], limit=3, max_total=2)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["query"], "a")
        self.assertEqual(rows[1]["query"], "a")

    def test_format_for_prompt_handles_empty_and_results(self):
        self.assertEqual(websearch.format_for_prompt([]), "")
        text = websearch.format_for_prompt([
            {"title": "T", "url": "https://example.com", "snippet": "S"},
        ])
        self.assertIn("T", text)
        self.assertIn("https://example.com", text)
        self.assertIn("S", text)


if __name__ == "__main__":
    unittest.main()
