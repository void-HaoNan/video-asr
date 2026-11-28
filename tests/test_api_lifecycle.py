# -*- coding: utf-8 -*-
"""API 生命周期回归：状态迁移原子性、SSE 缓冲清理、后台总结状态广播。

只使用临时数据库与临时目录，外部依赖全部 mock；不联网、不启动服务。
"""
import os
import queue
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import db
import events
import llm_summary
import main
import pipeline


class _ApiTestBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-api-")
        self.addCleanup(self.temp.cleanup)
        self.old_db_path = db.DB_PATH
        self.old_base = main.BASE
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        main.BASE = self.temp.name
        self.vids = []
        self.addCleanup(self._restore)
        db.init()

    def _restore(self):
        for vid in self.vids:
            events.clear(vid)
        db.DB_PATH = self.old_db_path
        main.BASE = self.old_base

    def _create(self, status=None, source=None):
        vid = db.create_video(source or "local://api-" + self.id(), "local")
        self.vids.append(vid)
        if status:
            db.update(vid, status=status)
        return vid

    def _concurrent(self, fn, count=2):
        """让 count 个线程同时调用 fn，返回 (成功结果, 异常)。"""
        barrier = threading.Barrier(count)
        results, errors = [], []

        def run():
            barrier.wait()
            try:
                results.append(fn())
            except Exception as e:      # noqa: BLE001 - 测试需要收集 HTTPException
                errors.append(e)

        threads = [threading.Thread(target=run) for _ in range(count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertFalse(any(t.is_alive() for t in threads), "并发请求未在 10s 内结束")
        return results, errors

    @staticmethod
    def _submit_recorder(sink):
        def submit(vid):
            sink.append(vid)
            return True
        return submit

    @staticmethod
    def _drain(q):
        out = []
        while True:
            try:
                out.append(q.get_nowait())
            except queue.Empty:
                return out


class DbUpdateTest(_ApiTestBase):
    def test_update_with_only_status_has_valid_sql(self):
        vid = self._create()
        for status in ("downloading", "failed", "interrupted", "awaiting_confirm", "done"):
            with self.subTest(status=status):
                db.update(vid, status=status)
                self.assertEqual(db.get(vid)["status"], status)

    def test_update_with_only_status_keeps_pause_protection(self):
        vid = self._create(status="paused")
        db.update(vid, status="processing")
        self.assertEqual(db.get(vid)["status"], "paused")

    def test_update_keeps_pause_protection_for_all_statuses(self):
        for status in ("pending", "downloading", "processing", "done",
                       "failed", "interrupted", "awaiting_confirm"):
            with self.subTest(status=status):
                vid = self._create(status="paused",
                                   source=f"local://pause-{self.id()}-{status}")
                db.update(vid, status=status, stage="不应覆盖")
                self.assertEqual(db.get(vid)["status"], "paused")

    def test_update_force_status_bypasses_pause_protection(self):
        vid = self._create(status="paused")
        db.update(vid, _force_status=True, status="interrupted", stage="重跑准备失败")
        self.assertEqual(db.get(vid)["status"], "interrupted")

    def test_transition_with_only_status_updates_once(self):
        vid = self._create(status="interrupted")
        self.assertTrue(db.transition(vid, ("interrupted",), status="processing"))
        self.assertEqual(db.get(vid)["status"], "processing")
        self.assertFalse(db.transition(vid, ("interrupted",), status="processing"))

    def test_transition_ignores_unlisted_status_and_writes_extra_fields(self):
        vid = self._create(status="failed")
        self.assertFalse(db.transition(vid, ("done",), status="processing", stage="不应写入"))
        self.assertEqual(db.get(vid)["status"], "failed")
        self.assertIsNone(db.get(vid)["stage"])
        self.assertTrue(db.transition(vid, ("failed",), status="processing",
                                      stage="重试中", progress=10))
        v = db.get(vid)
        self.assertEqual((v["status"], v["stage"], v["progress"]), ("processing", "重试中", 10))


class ProceedReprocessAtomicTest(_ApiTestBase):
    def test_concurrent_continue_enqueues_exactly_once(self):
        vid = self._create(status="interrupted")
        submitted = []
        with mock.patch.object(main.worker, "submit",
                               side_effect=self._submit_recorder(submitted)):
            results, errors = self._concurrent(lambda: main.proceed(vid))
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].status_code, 409)
        self.assertEqual(submitted, [vid])
        self.assertEqual(db.get(vid)["status"], "processing")

    def test_concurrent_reprocess_enqueues_exactly_once(self):
        vid = self._create(status="done")
        submitted = []
        with mock.patch.object(main.worker, "submit",
                               side_effect=self._submit_recorder(submitted)):
            results, errors = self._concurrent(
                lambda: main.reprocess(vid, main.ReprocessReq()))
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].status_code, 409)
        self.assertEqual(submitted, [vid])
        self.assertEqual(db.get(vid)["status"], "processing")

    def test_continue_on_running_task_returns_conflict(self):
        vid = self._create(status="processing")
        with mock.patch.object(main.worker, "submit") as submit:
            with self.assertRaises(main.HTTPException) as caught:
                main.proceed(vid)
        self.assertEqual(caught.exception.status_code, 409)
        submit.assert_not_called()

    def test_continue_rolls_back_stale_staging_before_new_round(self):
        vid = self._create(status="interrupted")
        db.append_segment(vid, {"start": 0.0, "end": 1.0, "text": "旧完整段"}, 0)
        db.backup_results(vid)          # 模拟上次重跑留下的备份
        db.append_segment(vid, {"start": 1.0, "end": 2.0, "text": "残留半成品段"}, 1)

        with mock.patch.object(main.worker, "submit"):
            main.proceed(vid)

        # 残留半成品不得进入新一轮：proceed 先回滚旧备份再重新备份，主表清空
        self.assertEqual([s["text"] for s in db.get_timeline(vid)["segments"]], [])
        self.assertTrue(db.has_staging(vid))

    def test_force_create_conflicts_with_running_task(self):
        local = os.path.join(self.temp.name, "clip.mp4")
        with open(local, "wb") as f:
            f.write(b"fake video")
        with mock.patch.object(main.worker, "submit"):
            created = main.create(main.CreateReq(url=local))
        vid = created["id"]
        self.vids.append(vid)
        db.update(vid, status="processing")

        with mock.patch.object(main.worker, "submit") as submit:
            with self.assertRaises(main.HTTPException) as caught:
                main.create(main.CreateReq(url=local, force=True))
        self.assertEqual(caught.exception.status_code, 409)
        submit.assert_not_called()
        self.assertEqual(db.get(vid)["status"], "processing")
        self.assertEqual(len(db.list_videos()), 1)

    def test_force_create_rebuilds_finished_task(self):
        local = os.path.join(self.temp.name, "finished.mp4")
        with open(local, "wb") as f:
            f.write(b"fake video")
        with mock.patch.object(main.worker, "submit"):
            created = main.create(main.CreateReq(url=local))
        vid = created["id"]
        self.vids.append(vid)
        db.update(vid, status="done")
        db.append_segment(vid, {"start": 0.0, "end": 1.0, "text": "旧段落"}, 0)

        submitted = []
        with mock.patch.object(main.worker, "submit",
                               side_effect=self._submit_recorder(submitted)):
            result = main.create(main.CreateReq(url=local, force=True))
        self.assertEqual(result["id"], vid)
        self.assertFalse(result.get("reused", False))
        self.assertEqual(db.get(vid)["status"], "pending")
        self.assertEqual(db.get_timeline(vid)["segments"], [])
        self.assertEqual(submitted, [vid])

    def test_force_create_clears_old_sse_buffer(self):
        local = os.path.join(self.temp.name, "force-clear.mp4")
        with open(local, "wb") as f:
            f.write(b"fake video")
        with mock.patch.object(main.worker, "submit"):
            created = main.create(main.CreateReq(url=local))
        vid = created["id"]
        self.vids.append(vid)
        db.update(vid, status="done")
        events.publish(vid, {"type": "stage", "stage": "上一轮事件"})

        with mock.patch.object(main.worker, "submit"):
            main.create(main.CreateReq(url=local, force=True))
        self.assertEqual(events.recent(vid), [])


class EventBufferResetTest(_ApiTestBase):
    def test_continue_clears_old_sse_buffer_and_keeps_seq_monotonic(self):
        vid = self._create(status="interrupted")
        events.publish(vid, {"type": "stage", "stage": "上一轮事件"})
        old_seq = events.recent(vid)[-1]["seq"]

        with mock.patch.object(main.worker, "submit"):
            main.proceed(vid)
        self.assertEqual(events.recent(vid), [])

        events.publish(vid, {"type": "stage", "stage": "新一轮事件"})
        fresh = events.recent(vid)
        self.assertEqual([e["stage"] for e in fresh], ["新一轮事件"])
        self.assertGreater(fresh[0]["seq"], old_seq)

    def test_reprocess_clears_old_sse_buffer_before_new_round(self):
        vid = self._create(status="done")
        events.publish(vid, {"type": "stage", "stage": "旧事件一"})
        events.publish(vid, {"type": "stage", "stage": "旧事件二"})
        old_seq = events.recent(vid)[-1]["seq"]

        with mock.patch.object(main.worker, "submit"):
            main.reprocess(vid, main.ReprocessReq())
        fresh = events.recent(vid)
        self.assertEqual(len(fresh), 1)
        self.assertEqual(fresh[0]["type"], "status")
        self.assertEqual(fresh[0]["status"], "processing")
        self.assertGreater(fresh[0]["seq"], old_seq)

    def test_forget_clears_recent_and_seq(self):
        vid = self._create(status="done")
        events.publish(vid, {"type": "status", "status": "done"})
        self.assertIn(vid, events._seq)
        events.forget(vid)
        self.assertEqual(events.recent(vid), [])
        self.assertNotIn(vid, events._seq)

    def test_remove_forgets_event_seq_and_recent(self):
        vid = self._create(status="done")
        events.publish(vid, {"type": "status", "status": "done"})
        self.assertIn(vid, events._seq)

        main.remove(vid)

        self.assertEqual(events.recent(vid), [])
        self.assertNotIn(vid, events._seq)


class AutoSummaryEventTest(_ApiTestBase):
    def _summary_events(self, vid, result=None, error=None):
        q = events.subscribe(vid)
        self.addCleanup(events.unsubscribe, vid, q)
        with mock.patch.object(llm_summary, "summarize_async",
                               return_value=result, side_effect=error):
            pipeline._auto_summary(vid)
        self.assertEqual(events.recent(vid), [])       # 终态后释放缓冲
        return [e for e in self._drain(q) if e.get("type") == "summary"]

    def test_skipped_summary_is_broadcast_as_skipped_not_failed(self):
        vid = self._create(status="done")
        summaries = self._summary_events(vid, result={"status": "skipped", "error": ""})
        self.assertEqual([e["status"] for e in summaries], ["running", "skipped"])
        self.assertEqual(summaries[-1]["error"], "")

    def test_failed_summary_keeps_failed_status_and_error(self):
        vid = self._create(status="done")
        db.save_summary(vid, {"status": "failed", "error": "API 余额不足", "model": "", "provider": ""})
        summaries = self._summary_events(vid, result=None)
        self.assertEqual([e["status"] for e in summaries], ["running", "failed"])
        self.assertIn("API 余额不足", summaries[-1]["error"])

    def test_done_summary_is_broadcast_as_done(self):
        vid = self._create(status="done")
        summaries = self._summary_events(vid, result={"status": "done", "error": "",
                                                      "overview": "概要"})
        self.assertEqual([e["status"] for e in summaries], ["running", "done"])

    def test_failed_auto_summary_with_preserved_done_broadcasts_done_with_error(self):
        vid = self._create(status="done")
        db.save_summary(vid, {"status": "done", "overview": "旧概要",
                              "error": "自动总结失败", "model": "", "provider": ""})
        summaries = self._summary_events(vid, result=None)
        self.assertEqual([e["status"] for e in summaries], ["running", "done"])
        self.assertEqual(summaries[-1]["error"], "自动总结失败")


class RemovedRouteTest(unittest.TestCase):
    def test_unused_routes_are_not_registered(self):
        self.assertNotIn("/api/search/web", [route.path for route in main.app.routes])
        summary_delete = [route for route in main.app.routes
                          if getattr(route, "path", "") == "/api/videos/{vid}/summary"
                          and "DELETE" in getattr(route, "methods", set())]
        self.assertEqual(summary_delete, [])


if __name__ == "__main__":
    unittest.main()
