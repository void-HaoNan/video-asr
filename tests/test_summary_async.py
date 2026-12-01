# -*- coding: utf-8 -*-
"""总结异步锁契约：锁被占用时必须返回可区分的 skipped 结果，真实失败与成功语义不变。
外部 LLM 全部 mock，不产生网络请求或费用。
"""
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


class SummaryAsyncLockTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-summary-async-test-")
        self.addCleanup(self.temp.cleanup)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        self.addCleanup(self._restore_db)
        db.init()
        db.save_settings({"web_search": False})
        self.vid = db.create_video("local://summary-async-" + self.id(), "local")
        db.update(self.vid, status="done", title="异步锁契约测试")
        self.addCleanup(self._drop_lock)

    def _restore_db(self):
        db.DB_PATH = self.old_db_path

    def _drop_lock(self):
        llm_summary._summary_locks.pop(self.vid, None)

    def _held_lock(self):
        """模拟手动总结正在生成：锁已被他人持有。"""
        lock = llm_summary.summary_lock(self.vid)
        self.assertTrue(lock.acquire(blocking=False))
        self.addCleanup(lambda: lock.release() if lock.locked() else None)
        return lock

    def _segments(self, count=2):
        for idx in range(count):
            db.append_segment(self.vid, {
                "start": float(idx * 2), "end": float(idx * 2 + 1),
                "text": f"第{idx:03d}段 内容",
            }, idx)

    @staticmethod
    def _final_payload():
        return json.dumps({
            "overview": "异步总结概要", "highlights": [{"text": "要点", "t": 0, "score": 90}],
            "chapters": [], "entities": [], "tools": [], "takeaways": ["行动项"],
        }, ensure_ascii=False)

    def test_lock_busy_returns_skipped_result_instead_of_none(self):
        self._held_lock()
        with mock.patch.object(llm_summary, "summarize") as generate:
            result = llm_summary.summarize_async(self.vid)
        generate.assert_not_called()
        self.assertIsNotNone(result)
        self.assertEqual(result, {"status": "skipped", "error": ""})
        self.assertIsNone(db.get_summary(self.vid))

    def test_skipped_result_is_distinguishable_from_real_failure(self):
        lock = self._held_lock()
        with mock.patch.object(llm_summary, "summarize") as generate:
            skipped = llm_summary.summarize_async(self.vid)
        generate.assert_not_called()
        lock.release()

        with mock.patch.object(llm_summary, "summarize",
                               side_effect=llm_summary.SummarizeError("Insufficient Balance")):
            failed = llm_summary.summarize_async(self.vid)

        self.assertIsNone(failed)
        self.assertNotEqual(skipped, failed)
        self.assertEqual(skipped.get("status"), "skipped")
        saved = db.get_summary(self.vid)
        self.assertEqual(saved["status"], "failed")
        self.assertIn("API 余额不足", saved["error"])
        self.assertFalse(llm_summary.summary_lock(self.vid).locked())

    def test_busy_skip_keeps_owner_lock_and_later_call_can_acquire(self):
        lock = self._held_lock()
        with mock.patch.object(llm_summary, "summarize"):
            llm_summary.summarize_async(self.vid)
        # 跳过路径不抢、也不误放别人持有的锁
        self.assertTrue(lock.locked())
        lock.release()
        with mock.patch.object(llm_summary, "summarize",
                               return_value={"status": "done"}) as generate:
            result = llm_summary.summarize_async(self.vid)
        generate.assert_called_once_with(self.vid)
        self.assertEqual(result["status"], "done")
        self.assertFalse(lock.locked())

    def test_success_result_and_persistence_unchanged(self):
        self._segments()
        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=(self._final_payload(), "mock", "test")):
            result = llm_summary.summarize_async(self.vid)

        self.assertEqual(result["status"], "done")
        self.assertEqual(result["overview"], "异步总结概要")
        saved = db.get_summary(self.vid)
        self.assertEqual(saved["status"], "done")
        self.assertEqual(saved["overview"], "异步总结概要")
        self.assertFalse(llm_summary.summary_lock(self.vid).locked())

    def test_lock_released_when_summarize_raises(self):
        lock = llm_summary.summary_lock(self.vid)
        with mock.patch.object(llm_summary, "summarize",
                               side_effect=llm_summary.SummarizeError("Rate limit exceeded")):
            self.assertIsNone(llm_summary.summarize_async(self.vid))
        self.assertFalse(lock.locked())
        self.assertTrue(lock.acquire(blocking=False))
        lock.release()

    # ------------------------------------------------------ 轮次栅栏
    def test_stale_round_result_is_reported_skipped(self):
        self._segments()

        def generate(vid):
            db.backup_results(vid)          # 总结进行中任务被重新处理，轮次已前进
            return {"status": "done", "overview": "旧轮次总结"}

        with mock.patch.object(llm_summary, "summarize", side_effect=generate):
            result = llm_summary.summarize_async(self.vid)

        self.assertEqual(result, {"status": "skipped", "error": ""})
        self.assertIsNone(db.get_summary(self.vid))

    def test_stale_round_failure_is_not_persisted_as_failed(self):
        def generate(vid):
            db.backup_results(vid)
            raise llm_summary.SummarizeError("Insufficient Balance")

        with mock.patch.object(llm_summary, "summarize", side_effect=generate):
            result = llm_summary.summarize_async(self.vid)

        self.assertEqual(result, {"status": "skipped", "error": ""})
        self.assertIsNone(db.get_summary(self.vid))

    def test_deleted_video_returns_skipped_without_llm_call(self):
        with db.conn() as c:
            c.execute("DELETE FROM videos WHERE id=?", (self.vid,))

        with mock.patch.object(llm_summary, "summarize") as generate:
            result = llm_summary.summarize_async(self.vid)

        generate.assert_not_called()
        self.assertEqual(result, {"status": "skipped", "error": ""})
        self.assertIsNone(db.get_summary(self.vid))
        self.assertFalse(llm_summary.summary_lock(self.vid).locked())


if __name__ == "__main__":
    unittest.main()
