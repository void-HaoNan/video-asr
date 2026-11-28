# -*- coding: utf-8 -*-
"""总结链路回归：外部 LLM 全部 mock，不产生网络请求或费用。"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import db
import llm_summary
import main


class SummaryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-summary-test-")
        self.addCleanup(self.temp.cleanup)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        self.addCleanup(self._restore_db)
        db.init()
        db.save_settings({"web_search": False})
        self.vid = db.create_video("local://summary-" + self.id(), "local")
        db.update(self.vid, status="done", title="总结测试")

    def _restore_db(self):
        db.DB_PATH = self.old_db_path

    def _segments(self, count, prefix="内容"):
        for idx in range(count):
            db.append_segment(self.vid, {
                "start": float(idx * 2), "end": float(idx * 2 + 1),
                "text": f"第{idx:03d}段 {prefix} 真实实体" if idx == 0 else f"第{idx:03d}段 {prefix}",
            }, idx)

    def _summary(self, overview="旧总结", segments_total=1):
        db.save_summary(self.vid, {
            "status": "done", "model": "old-model", "provider": "test",
            "overview": overview, "highlights": [{"text": "旧要点", "t": 0, "score": 90}],
            "chapters": [], "entities": [], "tools": [], "takeaways": [], "sources": [],
            "scoring": {"segments_total": segments_total},
        })

    @staticmethod
    def _final_payload():
        return json.dumps({
            "overview": "完整概要", "highlights": [{"text": "要点", "t": 0, "score": 90}],
            "chapters": [{"title": "开始", "summary": "开始内容", "t": 0, "score": 90}],
            "entities": [
                {"type": "term", "name": "真实实体", "evidence": "真实实体", "t": 0, "score": 90},
                {"type": "term", "name": "幻觉实体", "evidence": "不存在的证据", "t": 0, "score": 90},
            ],
            "tools": [], "takeaways": ["行动项"],
        }, ensure_ascii=False)

    def test_friendly_error_maps_missing_model(self):
        text = llm_summary.friendly_error(
            'HTTPError {"code":20012,"message":"Model does not exist. Please check it carefully."}'
        )
        self.assertIn("模型名不存在", text)
        self.assertIn("更换有效的模型 ID", text)
        self.assertIn("详情：", text)

    def test_model_specific_temperature(self):
        cases = (("kimi-k3.1-pro", 1), ("KIMI-K3.1-PRO", 1), ("deepseek-chat", 0.2))
        for model, expected in cases:
            with self.subTest(model=model):
                response = mock.MagicMock()
                response.read.return_value = json.dumps({
                    "choices": [{"message": {"content": "可用"}}]
                }).encode("utf-8")
                with mock.patch.object(llm_summary, "_resolve_config",
                                       return_value=("https://api.moonshot.cn/v1", "test-key", model, "openai")), \
                        mock.patch.object(llm_summary.urllib.request, "urlopen") as urlopen:
                    urlopen.return_value.__enter__.return_value = response
                    llm_summary._call_llm([{"role": "user", "content": "测试"}], json_mode=False)
                request = urlopen.call_args.args[0]
                payload = json.loads(request.data.decode("utf-8"))
                self.assertEqual(payload["temperature"], expected)

    def test_valid_cache_avoids_llm_call(self):
        self._segments(2)
        self._summary(segments_total=2)
        with mock.patch.object(llm_summary, "summarize") as generate:
            result = main.summarize(self.vid)
        generate.assert_not_called()
        self.assertEqual(result["overview"], "旧总结")

    def test_segment_change_invalidates_cache_and_regenerates(self):
        self._segments(1)
        self._summary(segments_total=1)
        db.append_segment(self.vid, {"start": 2.0, "end": 3.0, "text": "新增段落"}, 1)

        def regenerate(vid):
            result = {
                "status": "done", "model": "new-model", "provider": "test",
                "overview": "新总结", "highlights": [], "chapters": [], "entities": [],
                "tools": [], "takeaways": [], "sources": [],
                "scoring": {"segments_total": 2},
            }
            db.save_summary(vid, result)
            return result

        with mock.patch.object(llm_summary, "summarize", side_effect=regenerate) as generate:
            result = main.summarize(self.vid)
        generate.assert_called_once_with(self.vid)
        self.assertEqual(result["overview"], "新总结")
        self.assertEqual(db.get_summary(self.vid)["scoring"]["segments_total"], 2)

    def test_cached_error_does_not_hit_cache(self):
        self._segments(1)
        self._summary(segments_total=1)
        db.save_summary(self.vid, {"status": "failed", "error": "上次生成的错误"})
        self.assertIn("上次生成的错误", db.get_summary(self.vid)["error"])

        def regenerate(vid):
            result = {"status": "done", "model": "new-model", "provider": "test",
                      "overview": "重生成", "highlights": [], "chapters": [], "entities": [],
                      "tools": [], "takeaways": [], "sources": [], "scoring": {"segments_total": 1}}
            db.save_summary(vid, result)
            return result

        with mock.patch.object(llm_summary, "summarize", side_effect=regenerate) as generate:
            result = main.summarize(self.vid)
        generate.assert_called_once_with(self.vid)
        self.assertEqual(result["overview"], "重生成")

    def test_missing_segments_total_does_not_hit_cache(self):
        self._segments(1)
        self._summary()
        db.save_summary(self.vid, {"status": "done", "overview": "旧总结", "scoring": {}})
        self.assertIsNone(db.get_summary(self.vid)["scoring"].get("segments_total"))

        def regenerate(vid):
            result = {"status": "done", "model": "new-model", "provider": "test",
                      "overview": "重生成", "highlights": [], "chapters": [], "entities": [],
                      "tools": [], "takeaways": [], "sources": [], "scoring": {"segments_total": 1}}
            db.save_summary(vid, result)
            return result

        with mock.patch.object(llm_summary, "summarize", side_effect=regenerate) as generate:
            result = main.summarize(self.vid)
        generate.assert_called_once_with(self.vid)
        self.assertEqual(result["overview"], "重生成")

    def test_force_bypasses_valid_cache(self):
        self._segments(1)
        self._summary(segments_total=1)

        def regenerate(vid):
            result = {"status": "done", "model": "new-model", "provider": "test",
                      "overview": "强制重生成", "highlights": [], "chapters": [], "entities": [],
                      "tools": [], "takeaways": [], "sources": [], "scoring": {"segments_total": 1}}
            db.save_summary(vid, result)
            return result

        with mock.patch.object(llm_summary, "summarize", side_effect=regenerate) as generate:
            result = main.summarize(self.vid, force=True)
        generate.assert_called_once_with(self.vid)
        self.assertEqual(result["overview"], "强制重生成")

    def test_force_failure_keeps_old_success_summary(self):
        self._segments(1)
        self._summary(segments_total=1)
        with mock.patch.object(llm_summary, "summarize",
                               side_effect=llm_summary.SummarizeError("Insufficient Balance")):
            with self.assertRaises(main.HTTPException) as caught:
                main.summarize(self.vid, force=True)
        self.assertEqual(caught.exception.status_code, 500)
        saved = db.get_summary(self.vid)
        self.assertEqual(saved["status"], "done")
        self.assertEqual(saved["overview"], "旧总结")
        self.assertIn("API 余额不足", saved["error"])

    def test_manual_failure_preserves_old_summary_and_maps_error(self):
        self._segments(1)
        self._summary(segments_total=1)
        db.append_segment(self.vid, {"start": 2.0, "end": 3.0, "text": "使缓存失效"}, 1)
        with mock.patch.object(llm_summary, "summarize",
                               side_effect=llm_summary.SummarizeError("Insufficient Balance")):
            with self.assertRaises(main.HTTPException) as caught:
                main.summarize(self.vid)
        self.assertEqual(caught.exception.status_code, 500)
        self.assertIn("API 余额不足", caught.exception.detail)
        saved = db.get_summary(self.vid)
        self.assertEqual(saved["status"], "done")
        self.assertEqual(saved["overview"], "旧总结")
        self.assertIn("API 余额不足", saved["error"])

    def test_concurrent_manual_and_auto_summary_do_not_regenerate(self):
        self._segments(1)
        lock = llm_summary.summary_lock(self.vid)
        self.assertTrue(lock.acquire(blocking=False))
        self.addCleanup(lock.release)
        with mock.patch.object(llm_summary, "summarize") as generate:
            with self.assertRaises(main.HTTPException) as caught:
                main.summarize(self.vid)
            self.assertEqual(llm_summary.summarize_async(self.vid),
                             {"status": "skipped", "error": ""})
        self.assertEqual(caught.exception.status_code, 409)
        generate.assert_not_called()

    def test_many_short_segments_within_budget_keep_full_text(self):
        self._segments(340)
        prompts = []

        def fake_llm(messages, timeout=180, json_mode=True):
            self.assertNotEqual(messages[0]["content"], llm_summary.CHUNK_SYSTEM_PROMPT)
            prompts.append(messages[1]["content"])
            return self._final_payload(), "mock", "test"

        with mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            result = llm_summary.summarize(self.vid, save=False)
        self.assertEqual(len(prompts), 1)
        self.assertFalse(result["scoring"]["layered"])
        self.assertFalse(result["scoring"]["degraded"])
        self.assertEqual(result["scoring"]["segments_total"], 340)
        self.assertNotIn("已截断", prompts[0])
        for idx in (0, 170, 339):
            self.assertIn(f"第{idx:03d}段", prompts[0])

    def test_layered_map_covers_every_segment_and_filters_hallucinated_entity(self):
        self._segments(240, prefix="长文本" + "内容" * 55)
        map_prompts = []
        final_prompts = []

        def fake_llm(messages, timeout=180, json_mode=True):
            system = messages[0]["role"] and messages[0]["content"]
            if system == llm_summary.CHUNK_SYSTEM_PROMPT:
                map_prompts.append(messages[1]["content"])
                return json.dumps({"highlights": [], "chapters": [], "entities": [],
                                   "tools": [], "digest": "本段摘要"}, ensure_ascii=False), "mock", "test"
            final_prompts.append(messages[1]["content"])
            return self._final_payload(), "mock", "test"

        with mock.patch.object(llm_summary, "CHUNK_CHARS", 300), \
                mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            result = llm_summary.summarize(self.vid, save=False)

        self.assertGreater(len(map_prompts), 1)
        joined = "\n".join(map_prompts)
        for idx in range(240):
            self.assertIn(f"第{idx:03d}段", joined)
        self.assertTrue(result["scoring"]["layered"])
        self.assertFalse(result["scoring"]["degraded"])
        self.assertEqual(result["scoring"]["segments_total"], 240)
        self.assertEqual([e["name"] for e in result["entities"]], ["真实实体"])
        self.assertEqual(result["scoring"]["dropped"], 1)
        self.assertEqual(len(final_prompts), 1)

    def test_failed_map_falls_back_to_uniform_sample_with_head_middle_tail(self):
        self._segments(200, prefix="长文本" + "内容" * 55)
        final_prompts = []

        def fake_llm(messages, timeout=180, json_mode=True):
            if messages[0]["content"] == llm_summary.CHUNK_SYSTEM_PROMPT:
                raise llm_summary.SummarizeError("模拟单片失败")
            final_prompts.append(messages[1]["content"])
            return self._final_payload(), "mock", "test"

        with mock.patch.object(llm_summary, "CHUNK_CHARS", 300), \
                mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            result = llm_summary.summarize(self.vid, save=False)

        self.assertTrue(result["scoring"]["layered"])
        self.assertTrue(result["scoring"]["degraded"])
        prompt = final_prompts[0]
        for idx in (0, 100, 199):
            self.assertIn(f"第{idx:03d}段", prompt)

    def test_uniform_sample_char_budget_preserves_last_segment(self):
        self._segments(200, prefix="长文本" + "内容" * 80)
        segs = db.get_timeline(self.vid)["segments"]
        sampled = llm_summary._uniform_sample_text(segs)
        self.assertLessEqual(len(sampled), 28000)
        self.assertIn("第000段", sampled)
        self.assertIn("第199段", sampled)
        self.assertIn("降级采样", sampled)


if __name__ == "__main__":
    unittest.main()
