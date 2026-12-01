# -*- coding: utf-8 -*-
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import db
import llm_summary


class SummaryTimingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-summary-timing-")
        self.addCleanup(self.temp.cleanup)
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "app.db")
        self.addCleanup(setattr, db, "DB_PATH", self.old_path)
        db.init()
        self.vid = db.create_video("local://summary-timing", "local")
        db.append_segment(self.vid, {"start": 0.0, "end": 1.0, "text": "AI 入门内容"}, 0)
        db.save_settings({"web_search": False})

    def test_summary_records_phase_timings(self):
        payload = json.dumps({"overview": "概要", "highlights": [], "chapters": [],
                              "entities": [], "tools": [], "takeaways": []})
        with mock.patch.object(llm_summary, "_call_llm", return_value=(payload, "mock", "test")):
            result = llm_summary.summarize(self.vid, save=False)
        scoring = result["scoring"]
        for key in ("search_ms", "map_ms", "reduce_ms", "total_ms"):
            self.assertIsInstance(scoring[key], int)
            self.assertGreaterEqual(scoring[key], 0)
        self.assertEqual(scoring["parse_retries"], 0)
        self.assertEqual(scoring["chunks_total"], 0)
        self.assertEqual(scoring["chunks_ok"], 0)

    def test_map_uses_at_most_two_parallel_calls_and_preserves_order(self):
        active = 0
        maximum = 0
        lock = threading.Lock()
        seen = []

        def fake_llm(messages, timeout=180, json_mode=True):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
            time.sleep(0.05)
            content = messages[1]["content"]
            with lock:
                seen.append(content)
                active -= 1
            return json.dumps({"digest": content[-1],
                               "highlights": [{"text": content, "t": 0, "score": 60}],
                               "chapters": [], "entities": [], "tools": []}), "mock", "test"

        chunks = [(f"段{i}", "", float(i)) for i in range(4)]
        with mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            _, merged, ok = llm_summary._map_chunks(chunks)
        self.assertEqual(ok, 4)
        self.assertLessEqual(maximum, 2)
        self.assertGreater(maximum, 1)
        self.assertEqual([h["text"] for h in merged["highlights"]],
                         [f"【第 {i+1}/4 段 · 起点 {float(i)}s】\n字幕转写：\n段{i}" for i in range(4)])

    def test_map_chunk_illegal_t_values_do_not_break_synthesis(self):
        """模型给的 t 是字符串/字典/空值时，合成候选必须回退 0，不得让整次 Map 报废。"""
        chunks = [(f"段{i}", "", float(i)) for i in range(3)]
        illegal = {0: "不是数字", 1: {"bad": 1}, 2: None}

        def fake_llm(messages, timeout=180, json_mode=True):
            content = messages[1]["content"]
            index = next(i for i in range(3) if f"段{i}" in content)
            t = illegal[index]
            return json.dumps({
                "digest": "本段摘要",
                "highlights": [{"text": "要点", "t": t, "score": 60}],
                "chapters": [{"title": "章节", "summary": "内容", "t": t, "score": 60}],
                "entities": [{"type": "term", "name": "实体", "evidence": "证据",
                              "t": t, "score": 60}],
                "tools": [],
            }, ensure_ascii=False), "mock", "test"

        with mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            text, merged, ok = llm_summary._map_chunks(chunks)

        self.assertEqual(ok, 3)
        self.assertIn("[0s] 要点（60分）", text)
        self.assertIn("[0s] 章节：内容", text)
        self.assertIn("term|实体|证据@0s", text)
        self.assertEqual(len(merged["highlights"]), 3, "非法 t 不得让任一分片被丢弃")

    def test_map_empty_objects_are_not_counted_as_ok(self):
        """Map 返回 {} 或全空对象没有有效内容，不得计入 ok_chunks。"""
        chunks = [(f"段{i}", "", float(i)) for i in range(4)]
        empty = {0: "{}", 1: "", 2: json.dumps({"highlights": [], "chapters": [],
                                                "entities": [], "tools": [], "digest": "  "}),
                 3: json.dumps({})}

        def fake_llm(messages, timeout=180, json_mode=True):
            content = messages[1]["content"]
            index = next(i for i in range(4) if f"段{i}" in content)
            return empty[index], "mock", "test"

        with mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            text, merged, ok = llm_summary._map_chunks(chunks)

        self.assertEqual(ok, 0, "完全没有有效 digest/数组内容时分片不得计为成功")
        self.assertEqual(text, "")
        self.assertEqual(merged, {"highlights": [], "chapters": [], "entities": []})

    def test_map_counts_only_chunks_with_valid_content(self):
        """部分成功语义保留：只有带有效内容的分片计入 ok_chunks。"""
        chunks = [(f"段{i}", "", float(i)) for i in range(3)]

        def fake_llm(messages, timeout=180, json_mode=True):
            content = messages[1]["content"]
            if "段1" in content:
                return json.dumps({"digest": "有效摘要", "highlights": [],
                                   "chapters": [],
                                   "entities": [{"type": "tool", "name": "工具",
                                                 "evidence": "工具"}]},
                                  ensure_ascii=False), "mock", "test"
            return "{}", "mock", "test"

        with mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            text, merged, ok = llm_summary._map_chunks(chunks)

        self.assertEqual(ok, 1)
        self.assertIn("有效摘要", text)
        self.assertEqual([e["name"] for e in merged["entities"]], ["工具"])


if __name__ == "__main__":
    unittest.main()
