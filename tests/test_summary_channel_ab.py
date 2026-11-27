# -*- coding: utf-8 -*-
"""总结质量 A/B 实验的离线回归：零网络、零费用。"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import summary_channel_ab as ab  # noqa: E402


class SummaryChannelAbTest(unittest.TestCase):
    def test_frames_and_key_points_baselines(self):
        self.assertEqual(len(ab.FRAMES), 12)
        self.assertTrue(all(os.path.isfile(os.path.join(ab.FRAME_DIR, n)) for n, _ in ab.FRAMES))
        times = [t for _, t in ab.FRAMES]
        self.assertEqual(times, sorted(times))
        self.assertEqual(len(ab.KEY_POINTS), 15)
        sources = [p["source"] for p in ab.KEY_POINTS]
        self.assertEqual(sources.count("visual"), 6)
        self.assertEqual(sources.count("asr"), 5)
        self.assertEqual(sources.count("both"), 4)
        self.assertTrue(all(p["needles"] for p in ab.KEY_POINTS))

    def test_score_summary_counts_visual_only_coverage(self):
        # 构造只含「画面独有」关键词的总结，验证分组统计没有把 asr/both 混进来
        text = "checkin.ts 3,214 行 / AGENTS.md 239行 / Matt Pocock / HANDOFF.md / $/clear / MyGO 排练打卡"
        data = {"overview": text, "highlights": [], "chapters": [],
                "entities": [], "tools": [], "takeaways": []}
        score = ab.score_summary(data, ab.norm(text))
        self.assertEqual(score["by_source"]["visual"]["hit"], 6)
        self.assertEqual(score["visual_only_coverage"], 1.0)
        self.assertEqual(score["by_source"]["asr"]["hit"], 0)
        self.assertGreater(score["coverage"], 0)

    def test_build_user_keeps_only_visual_section_as_variable(self):
        a = ab.build_user("标题", "ASR 文本", "画面信息（无）", "")
        b = ab.build_user("标题", "ASR 文本", "画面文字", "OCR 内容")
        self.assertIn("ASR 文本", a)
        self.assertIn("ASR 文本", b)
        self.assertIn("（无）", a)
        self.assertIn("OCR 内容", b)
        self.assertIn("请按系统要求输出严格 json", a)

    def test_source_never_persists_key(self):
        with open(os.path.join(HERE, "summary_channel_ab.py"), "r", encoding="utf-8") as file:
            source = file.read()
        self.assertNotRegex(source, r"sk-[A-Za-z0-9._-]{20,}")
        self.assertIn('"key_value_recorded": False', source)


if __name__ == "__main__":
    unittest.main()
