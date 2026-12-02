# -*- coding: utf-8 -*-
"""画面搜索回归：/api/search 的画面范围必须同时覆盖 OCR 与视觉事实。

要求：返回结果用 src 区分来源（ocr / visual），并携带 video_id 与 start，
前端才能按视频与时间跳转。只用临时数据库，不启动服务、不联网。
"""
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import db
import main


class VisualSearchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-visual-search-")
        self.addCleanup(self.temp.cleanup)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        self.addCleanup(setattr, db, "DB_PATH", self.old_db_path)
        db.init()
        self.vid = db.create_video("local://visual-search-" + self.id(), "local")
        self.other = db.create_video("local://visual-search-other-" + self.id(), "local")
        db.append_segment(self.vid, {"start": 2.0, "end": 3.0, "text": "口播提到优惠券"}, 0)
        db.save_ocr(self.vid, [{"start": 5.0, "end": 6.0, "text": "优惠券二维码", "score": 0.9}])
        db.save_visual(self.vid, [{"start": 12.0, "end": 15.0, "text": "画面展示优惠券领取页面",
                                   "verbatim": "COUPON50", "frame": "f_00012.jpg", "model": "test"}])
        db.save_visual(self.other, [{"start": 3.0, "end": 4.0, "text": "另一个视频的优惠券"},
                                    {"start": 7.0, "end": 8.0, "text": "无关画面",
                                     "verbatim": "OTHER", "frame": "f_00007.jpg", "model": "test"}])

    def _items(self, **kwargs):
        return main.search(**kwargs)["items"]

    def test_ocr_scope_searches_visual_blocks_too(self):
        items = self._items(q="优惠券", vid=self.vid, src="ocr")
        self.assertEqual({it["src"] for it in items}, {"ocr", "visual"})
        texts = {it["text"]: it for it in items}
        self.assertIn("优惠券二维码", texts)
        self.assertEqual(texts["画面展示优惠券领取页面"]["start"], 12.0)

    def test_every_item_carries_source_and_jump_target(self):
        items = self._items(q="优惠券", vid=self.vid, src="ocr")
        self.assertTrue(items)
        for it in items:
            self.assertEqual(it["video_id"], self.vid)
            self.assertIsInstance(it["start"], float)
            self.assertIn(it["src"], ("ocr", "visual"))
        self.assertEqual([it["start"] for it in items],
                         sorted(it["start"] for it in items))

    def test_visual_verbatim_is_searchable_and_shown(self):
        items = self._items(q="COUPON50", vid=self.vid, src="ocr")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["src"], "visual")
        self.assertEqual(items[0]["start"], 12.0)
        self.assertIn("COUPON50", items[0]["text"])

    def test_visual_scope_only_returns_visual_blocks(self):
        items = self._items(q="优惠券", vid=self.vid, src="visual")
        self.assertEqual([it["src"] for it in items], ["visual"])
        self.assertEqual(items[0]["start"], 12.0)

    def test_vid_filter_keeps_other_videos_out(self):
        items = self._items(q="优惠券", vid=self.other, src="ocr")
        self.assertEqual({it["video_id"] for it in items}, {self.other})
        self.assertEqual([it["src"] for it in items], ["visual"])
        self.assertEqual([it["start"] for it in items], [3.0])

    def test_asr_scope_stays_transcript_only(self):
        items = self._items(q="优惠券", vid=self.vid, src="asr")
        self.assertEqual([it["src"] for it in items], ["asr"])
        self.assertEqual([it["start"] for it in items], [2.0])

    def test_all_scope_covers_all_three_channels(self):
        items = self._items(q="优惠券", vid=self.vid, src="all")
        self.assertEqual({it["src"] for it in items}, {"asr", "ocr", "visual"})

    def test_unknown_scope_and_blank_query_return_nothing(self):
        self.assertEqual(self._items(q="优惠券", src="bogus"), [])
        self.assertEqual(self._items(q="   ", src="ocr"), [])

    def test_like_wildcards_are_matched_literally(self):
        """% / _ / 反斜杠必须按字面值匹配，不能当 LIKE 通配符。"""
        db.append_segment(self.vid, {"start": 20.0, "end": 21.0, "text": "折扣 100% 命中"}, 1)
        db.append_segment(self.vid, {"start": 21.0, "end": 22.0, "text": "1000 次播放"}, 2)
        db.append_segment(self.vid, {"start": 30.0, "end": 31.0, "text": "snake_case 命名"}, 3)
        db.append_segment(self.vid, {"start": 31.0, "end": 32.0, "text": "snakeXcase 命名"}, 4)
        db.append_segment(self.vid, {"start": 40.0, "end": 41.0, "text": "反斜杠 \\ 路径"}, 5)

        def starts(query):
            return [it["start"] for it in self._items(q=query, vid=self.vid, src="asr")]

        self.assertEqual(starts("100%"), [20.0])
        self.assertEqual(starts("%"), [20.0])
        self.assertEqual(starts("_"), [30.0])
        self.assertEqual(starts("snake_case"), [30.0])
        self.assertEqual(starts("\\"), [40.0])

    def test_like_escaping_applies_to_ocr_visual_and_all_scopes(self):
        db.save_ocr(self.vid, [{"start": 50.0, "end": 51.0, "text": "公式 a_b", "score": 0.7}])
        db.save_visual(self.other, [{"start": 52.0, "end": 53.0, "text": "画面 50% 折扣"}])

        self.assertEqual([it["text"] for it in self._items(q="a_b", src="ocr")], ["公式 a_b"])
        self.assertEqual([it["start"] for it in self._items(q="%", src="visual")], [52.0])
        self.assertEqual([it["start"] for it in self._items(q="%", src="all")], [52.0])


if __name__ == "__main__":
    unittest.main()
