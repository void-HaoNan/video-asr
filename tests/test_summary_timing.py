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
                         [f"【第 {i+1}/4 段 · 起点 {float(i)}s】\n转写：\n段{i}" for i in range(4)])


if __name__ == "__main__":
    unittest.main()
