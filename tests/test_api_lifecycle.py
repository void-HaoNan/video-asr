# -*- coding: utf-8 -*-
"""API 生命周期回归：状态迁移原子性、SSE 缓冲清理、后台总结状态广播。

只使用临时数据库与临时目录，外部依赖全部 mock；不联网、不启动服务。
"""
import asyncio
import json
import os
import queue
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

    def test_pause_blocks_final_done_stage_progress_and_finished_at(self):
        vid = self._create(status="processing")
        db.update(vid, stage="整理结果中", progress=90)
        db.update(vid, status="paused")

        db.update(vid, status="done", stage="", progress=100,
                  finished_at="2099-01-01 00:00:00")

        v = db.get(vid)
        self.assertEqual(v["status"], "paused")
        self.assertEqual(v["stage"], "整理结果中")
        self.assertEqual(v["progress"], 90)
        self.assertIsNone(v["finished_at"])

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


class QueuePositionTest(_ApiTestBase):
    def test_list_uses_one_fifo_snapshot_for_queue_count_and_positions(self):
        running = self._create(status="processing", source="local://queue-running")
        first = self._create(status="pending", source="local://queue-first")
        second = self._create(status="pending", source="local://queue-second")
        old_queue = main.worker._q
        real_queue = queue.Queue()
        main.worker._q = real_queue
        self.addCleanup(setattr, main.worker, "_q", old_queue)
        real_queue.put(first)
        real_queue.put(second)

        result = main.list_videos()
        by_id = {row["id"]: row for row in result["items"]}

        self.assertEqual(result["queue"], 2)
        self.assertEqual(by_id[first]["queue_position"], 1)
        self.assertEqual(by_id[second]["queue_position"], 2)
        self.assertIsNone(by_id[running]["queue_position"])

    def test_list_skips_paused_deleted_and_running_entries_in_one_snapshot(self):
        paused = self._create(status="paused", source="local://q-paused")
        deleted = self._create(status="pending", source="local://q-deleted")
        running = self._create(status="processing", source="local://q-running")
        first = self._create(status="pending", source="local://q-first")
        second = self._create(status="pending", source="local://q-second")
        with db.conn() as conn:
            conn.execute("DELETE FROM videos WHERE id=?", (deleted,))

        old_queue = main.worker._q
        real_queue = queue.Queue()
        main.worker._q = real_queue
        self.addCleanup(setattr, main.worker, "_q", old_queue)
        # running 重复出现：执行中“继续”会把它重新入队，但它并不是在等待
        for vid in (paused, deleted, running, first, running, second):
            real_queue.put(vid)

        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def process(vid):
            started.set()
            release.wait(5)

        with mock.patch.object(pipeline, "process", side_effect=process):
            thread = threading.Thread(target=main.worker._handle, args=(running,), daemon=True)
            thread.start()
            self.assertTrue(started.wait(5), "worker 未在 5s 内开始执行")
            try:
                result = main.list_videos()
                positions = {row["id"]: row["queue_position"] for row in result["items"]}
                self.assertEqual(result["queue"], 2)
                self.assertEqual(main.worker.pending(), 2)
                self.assertEqual(positions[first], 1)
                self.assertEqual(positions[second], 2)
                self.assertIsNone(positions[paused])
                self.assertIsNone(positions[running])
                self.assertNotIn(deleted, positions)
            finally:
                release.set()
                thread.join(5)
        self.assertFalse(thread.is_alive(), "worker 线程未在 5s 内结束")


class StartupRecoveryTest(_ApiTestBase):
    """服务重启恢复：活跃任务落 interrupted，辅助模块不能残留 pending/running。"""

    def _restart(self):
        with mock.patch.object(main.worker, "start"):
            main._startup()

    def test_restart_cancels_leftover_running_aux_modules(self):
        vid = self._create(status="processing")
        db.update(vid, ocr_status="running", ocr_error=None,
                  vision_status="running", vision_error=None)

        self._restart()

        v = db.get(vid)
        self.assertEqual(v["status"], "interrupted")
        self.assertEqual(v["ocr_status"], "cancelled")
        self.assertEqual(v["vision_status"], "cancelled")
        self.assertIn("服务重启", v["ocr_error"])
        self.assertIn("服务重启", v["vision_error"])

    def test_restart_cancels_pending_aux_modules(self):
        vid = self._create(status="downloading")   # 建表默认就是 pending
        self.assertEqual(db.get(vid)["ocr_status"], "pending")

        self._restart()

        v = db.get(vid)
        self.assertEqual(v["status"], "interrupted")
        self.assertEqual(v["ocr_status"], "cancelled")
        self.assertEqual(v["vision_status"], "cancelled")
        self.assertTrue(v["ocr_error"])
        self.assertTrue(v["vision_error"])

    def test_restart_keeps_closed_aux_modules_and_their_errors(self):
        vid = self._create(status="processing")
        db.update(vid, ocr_status="skipped", vision_status="partial",
                  vision_error="画面语义转写部分完成")

        self._restart()

        v = db.get(vid)
        self.assertEqual(v["status"], "interrupted")
        self.assertEqual(v["ocr_status"], "skipped")
        self.assertIsNone(v["ocr_error"])
        self.assertEqual(v["vision_status"], "partial")
        self.assertEqual(v["vision_error"], "画面语义转写部分完成")

    def test_restart_cancels_legacy_unset_aux_modules(self):
        vid = self._create(status="processing")
        with db.conn() as conn:                     # 旧库补列后遗留的 NULL
            conn.execute("UPDATE videos SET ocr_status=NULL, vision_status=NULL WHERE id=?", (vid,))

        self._restart()

        v = db.get(vid)
        self.assertEqual(v["status"], "interrupted")
        self.assertEqual(v["ocr_status"], "cancelled")
        self.assertEqual(v["vision_status"], "cancelled")
        self.assertTrue(v["ocr_error"])
        self.assertTrue(v["vision_error"])

    def test_restart_does_not_touch_done_or_failed_history(self):
        done = self._create(status="done", source="local://startup-done")
        db.update(done, stage="已完成", error=None,
                  ocr_status="running", vision_status="running")
        failed = self._create(status="failed", source="local://startup-failed")
        db.update(failed, stage="字幕转写失败", error="上次失败原因",
                  ocr_status="pending", vision_status="running")

        self._restart()

        d = db.get(done)
        self.assertEqual((d["status"], d["stage"], d["ocr_status"], d["vision_status"]),
                         ("done", "已完成", "running", "running"))
        f = db.get(failed)
        self.assertEqual((f["status"], f["stage"], f["error"]),
                         ("failed", "字幕转写失败", "上次失败原因"))
        self.assertEqual((f["ocr_status"], f["vision_status"]), ("pending", "running"))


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

    def test_reprocess_pins_latest_global_options_as_custom(self):
        vid = self._create(status="done")
        db.save_settings({"asr_enabled": False, "ocr_enabled": True,
                          "vision_enabled": True, "diarization_enabled": False})
        with mock.patch.object(main.worker, "submit"):
            main.reprocess(vid, main.ReprocessReq())
        row = db.get(vid)
        self.assertEqual((row["asr_enabled"], row["ocr_enabled"],
                          row["vision_enabled"], row["diarization_enabled"]),
                         (0, 1, 1, 0))
        self.assertEqual(row["options_customized"], 1)

    def test_reprocess_keeps_custom_options_when_omitted(self):
        vid = self._create(status="done")
        db.update(vid, asr_enabled=1, ocr_enabled=0,
                  vision_enabled=1, diarization_enabled=0)
        with mock.patch.object(main.worker, "submit"):
            main.reprocess(vid, main.ReprocessReq())
        row = db.get(vid)
        self.assertEqual((row["asr_enabled"], row["ocr_enabled"],
                          row["vision_enabled"], row["diarization_enabled"]),
                         (1, 0, 1, 0))
        self.assertEqual(row["options_customized"], 1)

    def test_force_create_clears_task_option_customization(self):
        local = os.path.join(self.temp.name, "customized.mp4")
        with open(local, "wb") as f:
            f.write(b"fake video")
        with mock.patch.object(main.worker, "submit"):
            created = main.create(main.CreateReq(url=local))
        vid = created["id"]
        self.vids.append(vid)
        db.update(vid, status="done", asr_enabled=1, ocr_enabled=0,
                  vision_enabled=1, diarization_enabled=0)
        self.assertEqual(db.get(vid)["options_customized"], 1)

        with mock.patch.object(main.worker, "submit"):
            main.create(main.CreateReq(url=local, force=True))
        row = db.get(vid)
        self.assertEqual((row["asr_enabled"], row["ocr_enabled"],
                          row["vision_enabled"], row["diarization_enabled"]),
                         (None, None, None, None))
        self.assertEqual(row["options_customized"], 0)

    def test_new_task_has_no_local_option_overrides(self):
        local = os.path.join(self.temp.name, "plain.mp4")
        with open(local, "wb") as f:
            f.write(b"fake video")
        with mock.patch.object(main.worker, "submit"):
            created = main.create(main.CreateReq(
                url=local, asr_enabled=False, ocr_enabled=True,
                vision_enabled=False, diarization_enabled=False))
        self.vids.append(created["id"])
        row = db.get(created["id"])
        self.assertEqual((row["asr_enabled"], row["ocr_enabled"],
                          row["vision_enabled"], row["diarization_enabled"]),
                         (None, None, None, None))
        self.assertEqual(row["options_customized"], 0)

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

    def test_auto_summary_persists_running_and_start_before_generation(self):
        vid = self._create(status="done")
        observed = {}

        def inspect(task_id):
            observed.update(db.get_summary(task_id) or {})
            return {"status": "done", "overview": "概要"}

        q = events.subscribe(vid)
        self.addCleanup(events.unsubscribe, vid, q)
        with mock.patch.object(llm_summary, "summarize_async", side_effect=inspect):
            pipeline._auto_summary(vid)
        self.assertEqual(observed["status"], "running")
        self.assertTrue(observed["started_at"])
        running = next(e for e in self._drain(q)
                       if e.get("type") == "summary" and e.get("status") == "running")
        self.assertEqual(running["started_at"], observed["started_at"])


class SummarySnapshotTest(_ApiTestBase):
    def _snapshot_payloads(self, vid, **params):
        request = mock.Mock()
        request.is_disconnected = mock.AsyncMock(return_value=True)

        async def collect():
            response = await main.video_events(vid, request, **params)
            return [chunk async for chunk in response.body_iterator]

        chunks = asyncio.run(collect())
        return [json.loads(line[6:]) for chunk in chunks
                for line in chunk.splitlines() if line.startswith("data: ")]

    def test_snapshot_stream_id_changes_after_restart_so_old_cursor_is_reset(self):
        """服务重启后 seq 归零；进程级 stream_id 变化让网页代理重置旧游标。"""
        vid = self._create(status="processing")
        events.publish(vid, {"type": "stage", "stage": "旧进程事件"})
        first = self._snapshot_payloads(vid)[0]
        self.assertEqual(first["type"], "snapshot")
        self.assertTrue(first["stream_id"])
        self.assertEqual(first["stream_id"], events.STREAM_ID)
        old_seq = first["seq"]

        # 模拟服务重启：进程内缓存与序号都归零，新事件序号会小于旧游标
        with events._lock:
            events._recent.pop(vid, None)
            events._seq.pop(vid, None)
        events.publish(vid, {"type": "stage", "stage": "新进程事件"})
        self.assertLessEqual(events.recent(vid)[-1]["seq"], old_seq)

        with mock.patch.object(events, "STREAM_ID", "restarted-process"):
            second = self._snapshot_payloads(vid, after=old_seq)[0]

        self.assertEqual(second["stream_id"], "restarted-process")
        self.assertNotEqual(second["stream_id"], first["stream_id"])
        self.assertLessEqual(second["seq"], old_seq)

    def test_reconnect_with_cursor_ahead_of_current_seq_replays_new_process_events(self):
        """旧进程的 after 游标大于本进程 current_seq 时，必须按 0 补发本进程事件。"""
        vid = self._create(status="processing")
        events.publish(vid, {"type": "ready", "duration": 12, "title": "新进程标题"})
        events.publish(vid, {"type": "extras", "progress": 96})

        payloads = self._snapshot_payloads(
            vid, after=events.current_seq(vid) + 50)
        types = [payload["type"] for payload in payloads]
        self.assertEqual(types[0], "snapshot")
        self.assertIn("ready", types)
        self.assertIn("extras", types)

    def test_reconnect_with_foreign_stream_id_replays_from_zero(self):
        """客户端带上旧进程 stream_id 时，即使 after 游标看似已到末尾也要重放。"""
        vid = self._create(status="processing")
        events.publish(vid, {"type": "ready", "duration": 12, "title": "新进程标题"})
        events.publish(vid, {"type": "extras", "progress": 96})

        payloads = self._snapshot_payloads(
            vid, after=events.current_seq(vid), stream_id="previous-process")
        types = [payload["type"] for payload in payloads]
        self.assertEqual(types[0], "snapshot")
        self.assertIn("ready", types)
        self.assertIn("extras", types)

    def test_reconnect_with_matching_stream_id_does_not_replay_old_events(self):
        """兼容可选 stream_id：同一进程且游标已到末尾时不重复补发。"""
        vid = self._create(status="processing")
        events.publish(vid, {"type": "ready", "duration": 12, "title": "标题"})

        payloads = self._snapshot_payloads(
            vid, after=events.current_seq(vid), stream_id=events.STREAM_ID)
        self.assertEqual([payload["type"] for payload in payloads], ["snapshot"])

    def test_sse_first_frame_contains_current_video_and_summary_state(self):
        vid = self._create(status="done")
        db.update(vid, stage="已完成", progress=100)
        db.save_summary(vid, {"status": "done", "overview": "已保存概要",
                              "started_at": "2026-11-29 10:00:00"})
        request = mock.Mock()
        request.is_disconnected = mock.AsyncMock(return_value=True)

        async def collect():
            response = await main.video_events(vid, request)
            return [chunk async for chunk in response.body_iterator]

        chunks = asyncio.run(collect())
        payloads = [json.loads(line[6:]) for chunk in chunks
                    for line in chunk.splitlines() if line.startswith("data: ")]
        self.assertEqual(payloads[0]["type"], "snapshot")
        self.assertEqual(payloads[0]["id"], vid)
        self.assertEqual(payloads[0]["status"], "done")
        self.assertEqual(payloads[0]["stage"], "已完成")
        self.assertEqual(payloads[0]["progress"], 100)
        self.assertEqual(payloads[0]["summary"]["status"], "done")
        self.assertEqual(payloads[0]["summary"]["started_at"], "2026-11-29 10:00:00")


class AsyncSubscriptionTest(_ApiTestBase):
    def test_async_queue_drops_oldest_keeps_newest_and_unsubscribes_cleanly(self):
        vid = self._create(status="processing")

        async def scenario():
            q = events.subscribe_async(vid)
            self.assertIsInstance(q, asyncio.Queue)
            for i in range(events.MAX_QUEUE + 5):
                events.publish(vid, {"type": "stage", "stage": str(i)})
            await asyncio.sleep(0)

            received = []
            while not q.empty():
                received.append(q.get_nowait())

            events.unsubscribe(vid, q)
            self.assertFalse(events._async_subs.get(vid))
            events.publish(vid, {"type": "stage", "stage": "after-unsubscribe"})
            await asyncio.sleep(0)
            self.assertTrue(q.empty())
            return received

        received = asyncio.run(scenario())
        stages = [item["stage"] for item in received]
        self.assertEqual(len(stages), events.MAX_QUEUE)
        self.assertEqual(stages[0], "5")
        self.assertEqual(stages[-1], str(events.MAX_QUEUE + 4))
        self.assertEqual(len(set(stages)), len(stages))

    def test_sync_subscribe_still_receives_publish_and_unsubscribes(self):
        vid = self._create(status="processing")
        q = events.subscribe(vid)
        try:
            events.publish(vid, {"type": "stage", "stage": "同步订阅"})
            self.assertEqual(q.get_nowait()["stage"], "同步订阅")
        finally:
            events.unsubscribe(vid, q)
        self.assertFalse(events._subs.get(vid))


class LiveEventStreamTest(_ApiTestBase):
    @staticmethod
    def _request(disconnected=False):
        request = mock.Mock()
        request.is_disconnected = mock.AsyncMock(return_value=disconnected)
        return request

    @staticmethod
    def _payload(chunk):
        return json.loads(chunk.split("data: ", 1)[1])

    def test_live_event_arrives_from_worker_thread_without_to_thread(self):
        vid = self._create(status="processing")
        request = self._request()
        worker = threading.Thread(
            target=events.publish,
            args=(vid, {"type": "stage", "stage": "实时事件"}),
            daemon=True,
        )

        async def scenario():
            response = await main.video_events(vid, request)
            stream = response.body_iterator
            try:
                await stream.__anext__()        # snapshot
                start = time.monotonic()
                with mock.patch.object(
                        asyncio, "to_thread",
                        side_effect=AssertionError("SSE 不应再使用 asyncio.to_thread")):
                    pending = asyncio.ensure_future(stream.__anext__())
                    # 让生成器先进入实时等待，避免事件落进快照后的补发窗口。
                    await asyncio.sleep(0.05)
                    worker.start()
                    chunk = await asyncio.wait_for(pending, 2)
                return chunk, time.monotonic() - start
            finally:
                await stream.aclose()

        chunk, elapsed = asyncio.run(scenario())
        worker.join(5)
        self.assertFalse(worker.is_alive())
        payload = self._payload(chunk)
        self.assertEqual((payload["type"], payload["stage"]), ("stage", "实时事件"))
        self.assertLess(elapsed, 1.5)

    def test_idle_stream_emits_ping_without_thread_offload(self):
        vid = self._create(status="processing")
        request = self._request()

        async def scenario():
            response = await main.video_events(vid, request)
            stream = response.body_iterator
            try:
                await stream.__anext__()        # snapshot
                start = time.monotonic()
                with mock.patch.object(
                        asyncio, "to_thread",
                        side_effect=AssertionError("SSE 不应再使用 asyncio.to_thread")):
                    chunk = await asyncio.wait_for(stream.__anext__(), 3)
                return chunk, time.monotonic() - start
            finally:
                await stream.aclose()

        chunk, elapsed = asyncio.run(scenario())
        self.assertEqual(chunk, ": ping\n\n")
        self.assertGreaterEqual(elapsed, 0.5)

    def test_terminal_summary_frame_closes_stream(self):
        vid = self._create(status="done")
        request = self._request()

        async def scenario():
            response = await main.video_events(vid, request)
            stream = response.body_iterator
            try:
                await stream.__anext__()        # snapshot
                asyncio.get_running_loop().call_later(
                    0.05, events.publish, vid,
                    {"type": "summary", "id": vid, "status": "done", "error": ""})
                chunk = await asyncio.wait_for(stream.__anext__(), 2)
                with self.assertRaises(StopAsyncIteration):
                    await asyncio.wait_for(stream.__anext__(), 2)
                return chunk
            finally:
                await stream.aclose()

        payload = self._payload(asyncio.run(scenario()))
        self.assertEqual((payload["type"], payload["status"]), ("summary", "done"))

    def test_stream_deadline_uses_monotonic_clock(self):
        vid = self._create(status="processing")
        request = self._request()

        async def scenario():
            with mock.patch.object(
                    main.time, "time",
                    side_effect=AssertionError("SSE deadline 不应使用墙钟")):
                with mock.patch.object(main.time, "monotonic",
                                       side_effect=[100.0, 500.0]):
                    response = await main.video_events(vid, request)
                    return [chunk async for chunk in response.body_iterator]

        chunks = asyncio.run(scenario())
        self.assertEqual(len(chunks), 1)
        self.assertIn('"type":"snapshot"', chunks[0])


class RemovedRouteTest(unittest.TestCase):
    def test_unused_routes_are_not_registered(self):
        self.assertNotIn("/api/search/web", [route.path for route in main.app.routes])
        summary_delete = [route for route in main.app.routes
                          if getattr(route, "path", "") == "/api/videos/{vid}/summary"
                          and "DELETE" in getattr(route, "methods", set())]
        self.assertEqual(summary_delete, [])


class HealthzTest(unittest.TestCase):
    """启动脚本依赖的固定服务标识：GET /healthz。"""

    def _get(self, path="/healthz"):
        messages = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"127.0.0.1:8000")],
            "server": ("127.0.0.1", 8000),
            "client": ("127.0.0.1", 12345),
        }
        asyncio.run(main.app(scope, receive, send))
        status = next(m["status"] for m in messages if m["type"] == "http.response.start")
        body = b"".join(m.get("body", b"") for m in messages
                        if m["type"] == "http.response.body")
        return status, json.loads(body)

    def test_healthz_returns_fixed_service_identifier(self):
        status, payload = self._get()
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"service": "video-asr", "status": "ok"})


if __name__ == "__main__":
    unittest.main()
