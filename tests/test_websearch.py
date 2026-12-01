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

    def test_search_returns_empty_on_network_error(self):
        with mock.patch.object(websearch.urllib.request, "urlopen",
                               side_effect=OSError("offline")):
            self.assertEqual(websearch.search("测试"), [])

    def test_search_many_deduplicates_and_caps_total(self):
        def fake_search(query, limit=3):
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
