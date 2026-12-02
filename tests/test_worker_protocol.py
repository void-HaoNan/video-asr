# -*- coding: utf-8 -*-
"""核心任务生命周期回归：队列协议、暂停让出、事件序号。

只使用临时数据库与临时 work 目录，不联网、不触碰生产数据。
"""
import contextlib
import io
import os
import queue
import sys
import tempfile
import threading
import unittest
import uuid
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import control
import db
import events
import pipeline
import worker


class _QueueDrained(Exception):
    """队列耗尽信号：让真实 worker._loop 在当前线程处理完任务后退出。"""


class _RecordingQueue:
    def __init__(self):
        self.items = []
        self.done = 0

    def put(self, vid):
        self.items.append(vid)

    def get(self):
        if not self.items:
            raise _QueueDrained()
        return self.items.pop(0)

    def task_done(self):
        self.done += 1


class _FakeAliveThread:
    """submit 会调用 start()；测试里用假的存活线程避免拉起真实后台线程。"""

    def is_alive(self):
        return True


class WorkerProtocolTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-protocol-")
        self.addCleanup(self.temp.cleanup)
        self.old_db_path = db.DB_PATH
        self.old_pipeline_base = pipeline.BASE
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        pipeline.BASE = self.temp.name
        os.makedirs(os.path.join(self.temp.name, "work"), exist_ok=True)

        self.old_q = worker._q
        self.old_queued = getattr(worker, "_queued", None)
        self.old_thread = getattr(worker, "_thread", None)
        worker._q = _RecordingQueue()
        worker._queued = set()
        worker._thread = _FakeAliveThread()
        with control._lock:
            control._flags.clear()
            control._prev_status.clear()
        self.addCleanup(self._restore_module_state)
        db.init()
        self.vids = []

    def _restore_module_state(self):
        for vid in getattr(self, "vids", []):
            control.forget(vid)
            events.clear(vid)
        db.DB_PATH = self.old_db_path
        pipeline.BASE = self.old_pipeline_base
        worker._q = self.old_q
        worker._queued = self.old_queued
        worker._thread = self.old_thread

    def _task(self, status="pending"):
        vid = db.create_video("local://protocol-" + uuid.uuid4().hex, "local")
        workdir = os.path.join(self.temp.name, "work", vid)
        os.makedirs(workdir, exist_ok=True)
        db.update(vid, status=status, workdir=workdir)
        self.vids.append(vid)
        return vid

    def _drain(self, process):
        """跑真实 _loop；worker 兜底打印的预期 traceback 只进缓冲，不污染测试输出。"""
        stderr = io.StringIO()
        with mock.patch.object(worker.pipeline, "process", side_effect=process), \
                contextlib.redirect_stderr(stderr):
            with self.assertRaises(_QueueDrained):
                worker._loop()
        return stderr.getvalue()

    def _use_queue(self, items):
        """用真实 queue.Queue 替换录队列：pending_ids 需要真实的队列锁与快照。"""
        q = queue.Queue()
        for vid in items:
            q.put(vid)
        old = worker._q
        worker._q = q
        self.addCleanup(setattr, worker, "_q", old)
        return q

    # ---------------------------------------------------------------- 队列去重
    def test_submit_dedupes_same_video_while_queued(self):
        vid = self._task("pending")

        self.assertTrue(worker.submit(vid))
        self.assertFalse(worker.submit(vid))
        self.assertEqual(worker._q.items, [vid])

        self.assertEqual(worker._take(), vid)
        self.assertTrue(worker.submit(vid))
        self.assertEqual(worker._q.items, [vid])

    def test_submit_ensures_worker_thread_alive(self):
        vid = self._task("pending")
        with mock.patch.object(worker, "start") as start:
            worker.submit(vid)
        start.assert_called_once_with()

    def test_duplicate_submit_runs_pipeline_once(self):
        vid = self._task("pending")
        self.assertTrue(worker.submit(vid))
        self.assertFalse(worker.submit(vid))
        calls = []

        self._drain(lambda task_id: calls.append(task_id))

        self.assertEqual(calls, [vid])
        self.assertEqual(worker._q.done, 1)

    # ------------------------------------------------------ 等待队列快照语义
    def test_pending_ids_skip_deleted_and_paused_entries(self):
        paused = self._task("paused")
        deleted = self._task("pending")
        queued = self._task("pending")
        with db.conn() as conn:
            conn.execute("DELETE FROM videos WHERE id=?", (deleted,))
        self._use_queue([paused, deleted, queued])

        # 暂停/删除的任务还在队列里，但不会再执行，不能显示成排队等待
        self.assertEqual(worker.pending_ids(), [queued])
        self.assertEqual(worker.pending(), 1)

    def test_pending_ids_dedupe_repeated_queue_entries(self):
        vid = self._task("pending")
        self._use_queue([vid, vid])

        self.assertEqual(worker.pending_ids(), [vid])
        self.assertEqual(worker.pending(), 1)

    def test_pending_ids_hide_running_video_even_if_requeued(self):
        vid = self._task("processing")
        q = self._use_queue([vid])
        observed = {}

        def process(task_id):
            q.put(task_id)                 # 执行中“继续”：vid 被重新入队
            observed["during"] = worker.pending_ids()

        with mock.patch.object(worker.pipeline, "process", side_effect=process):
            worker._handle(vid)

        # 正在执行的 vid 不算等待；执行结束后重新入队的那一份才可见
        self.assertEqual(observed["during"], [])
        self.assertEqual(worker.pending_ids(), [vid])

    def test_pending_ids_restore_video_after_aborted_execution(self):
        vid = self._task("processing")
        self._use_queue([vid])

        class _Boom(BaseException):
            pass

        with mock.patch.object(worker.pipeline, "process", side_effect=_Boom()):
            with self.assertRaises(_Boom):
                worker._handle(vid)

        # 异常逃逸也要解除“正在执行”标记，否则该 vid 会永久从队列视图消失
        self.assertEqual(worker.pending_ids(), [vid])

    # ------------------------------------------------------------ 状态入口守卫
    def test_worker_skips_non_runnable_statuses(self):
        blocked = [self._task(s) for s in
                   ("done", "failed", "interrupted", "awaiting_confirm", "paused")]
        runnable = self._task("pending")
        worker._q.items = blocked + [runnable]
        calls = []

        self._drain(lambda vid: calls.append(vid))

        self.assertEqual(calls, [runnable])

    def test_pipeline_process_ignores_non_runnable_entry_status(self):
        for status in ("done", "failed", "interrupted", "awaiting_confirm", "paused"):
            with self.subTest(status=status):
                vid = self._task(status)
                with mock.patch.object(
                        pipeline, "load_config",
                        side_effect=AssertionError("入口守卫必须先于取配置")):
                    pipeline.process(vid)
                self.assertEqual(db.get(vid)["status"], status)

    # -------------------------------------------------------- 失败隔离与自愈
    def _seed_staging(self, vid):
        db.append_segment(vid, {"start": 0.0, "end": 1.0, "text": "旧结果"}, 0)
        db.backup_results(vid)

    def _run_failing_then_healthy(self, failing, healthy):
        worker._q.items = [failing, healthy]
        calls, healthy_calls = [], []

        def process(vid):
            calls.append(vid)
            if vid == failing:
                raise RuntimeError("模拟任务异常")
            healthy_calls.append(vid)

        stderr = self._drain(process)
        self.assertEqual(calls, [failing, healthy])
        self.assertEqual(healthy_calls, [healthy])
        return stderr

    def test_worker_survives_rollback_failure(self):
        failing = self._task("processing")
        self._seed_staging(failing)
        healthy = self._task("pending")

        with mock.patch.object(worker.db, "rollback_staging",
                               side_effect=RuntimeError("模拟回滚失败")):
            stderr = self._run_failing_then_healthy(failing, healthy)

        self.assertIn("模拟回滚失败", stderr)      # 预期 traceback 只进缓冲，不外泄
        self.assertEqual(db.get(failing)["status"], "failed")
        self.assertEqual(db.get(healthy)["status"], "pending")

    def test_worker_survives_failed_status_write(self):
        failing = self._task("processing")
        healthy = self._task("pending")
        real_update = worker.db.update

        def guarded_update(vid, **fields):
            if vid == failing and fields.get("status") == "failed":
                raise RuntimeError("模拟落库失败")
            return real_update(vid, **fields)

        with mock.patch.object(worker.db, "update", side_effect=guarded_update):
            stderr = self._run_failing_then_healthy(failing, healthy)

        self.assertIn("模拟落库失败", stderr)
        self.assertEqual(db.get(healthy)["status"], "pending")

    def test_worker_survives_failure_event_publish_error(self):
        failing = self._task("processing")
        healthy = self._task("pending")
        real_publish = worker.events.publish

        def guarded_publish(vid, event):
            if vid == failing and event.get("status") == "failed":
                raise RuntimeError("模拟事件发布失败")
            return real_publish(vid, event)

        with mock.patch.object(worker.events, "publish", side_effect=guarded_publish):
            stderr = self._run_failing_then_healthy(failing, healthy)

        self.assertIn("模拟事件发布失败", stderr)
        self.assertEqual(db.get(healthy)["status"], "pending")

    def test_done_commit_staging_failure_keeps_done_and_new_results(self):
        vid = self._task("processing")
        self._seed_staging(vid)

        def process(task_id):
            db.append_segment(task_id, {"start": 2.0, "end": 3.0, "text": "新结果"}, 0)
            db.update(task_id, status="done", progress=100)

        stderr = io.StringIO()
        with mock.patch.object(worker.pipeline, "process", side_effect=process), \
                mock.patch.object(worker.db, "commit_staging",
                                  side_effect=RuntimeError("模拟提交备份失败")), \
                contextlib.redirect_stderr(stderr):
            worker._handle(vid)

        # done 已落库：提交失败只记录，不回滚新结果、不改写状态
        self.assertEqual(db.get(vid)["status"], "done")
        self.assertEqual([r["text"] for r in db.segments_since(vid)], ["新结果"])
        self.assertIn("模拟提交备份失败", stderr.getvalue())

    def test_pipeline_error_after_done_keeps_done_and_complete_backup(self):
        """pipeline 已落 done 后再抛异常：worker 不得覆盖 done，也不得删掉完整轮次备份。"""
        vid = self._task("processing")
        self._seed_staging(vid)             # 上一轮留下的完整备份

        def process(task_id):
            db.append_segment(task_id, {"start": 2.0, "end": 3.0, "text": "新结果"}, 0)
            db.update(task_id, status="done", stage="", progress=100,
                      finished_at=db.now())
            raise RuntimeError("模拟 done 后异常")

        with mock.patch.object(worker.pipeline, "process", side_effect=process), \
                contextlib.redirect_stderr(io.StringIO()):
            worker._handle(vid)

        v = db.get(vid)
        self.assertEqual(v["status"], "done")
        self.assertEqual(v["result_complete"], 1)
        self.assertEqual([r["text"] for r in db.segments_since(vid)], ["新结果"])
        self.assertTrue(db.has_staging(vid), "done 后异常不得删除完整轮次的残留备份")

    def test_done_has_staging_failure_keeps_done_and_new_results(self):
        vid = self._task("processing")
        self._seed_staging(vid)
        real_has_staging = db.has_staging

        def probe_once(task_id):
            if task_id == vid:
                raise RuntimeError("模拟查询备份失败")
            return real_has_staging(task_id)

        def process(task_id):
            db.append_segment(task_id, {"start": 2.0, "end": 3.0, "text": "新结果"}, 0)
            db.update(task_id, status="done", progress=100)

        stderr = io.StringIO()
        with mock.patch.object(worker.pipeline, "process", side_effect=process), \
                mock.patch.object(worker.db, "has_staging", side_effect=probe_once), \
                contextlib.redirect_stderr(stderr):
            worker._handle(vid)

        self.assertEqual(db.get(vid)["status"], "done")
        self.assertEqual([r["text"] for r in db.segments_since(vid)], ["新结果"])
        self.assertIn("模拟查询备份失败", stderr.getvalue())

    def test_worker_loop_survives_base_exception_from_handler(self):
        class _Boom(BaseException):
            pass

        first = self._task("processing")
        second = self._task("pending")
        worker._q.items = [first, second]
        calls = []

        def process(vid):
            calls.append(vid)
            if vid == first:
                raise _Boom()

        stderr = self._drain(process)
        self.assertEqual(calls, [first, second])
        self.assertIn("_Boom", stderr)

    # ---------------------------------------------------------------- 事件序号
    def test_events_clear_keeps_monotonic_seq_for_reconnect(self):
        vid = self._task("done")
        events.clear(vid)
        events.publish(vid, {"type": "status", "status": "done"})
        first = events.recent(vid)[-1]["seq"]

        events.clear(vid)
        self.assertEqual(events.recent(vid), [])

        events.publish(vid, {"type": "status", "status": "summary"})
        recent = events.recent(vid)
        self.assertEqual(len(recent), 1)
        self.assertGreater(recent[0]["seq"], first)
        # 客户端带着清理前的游标重连，仍能收到清理后的事件
        self.assertEqual(events.recent(vid, after_seq=first), recent)

    # ------------------------------------------------------------ 暂停/继续
    def test_pause_during_probe_window_not_overwritten_by_status_write(self):
        vid = self._task("processing")
        self.assertTrue(control.pause(vid))
        for status in db.RUNNABLE_STATUSES:
            db.update(vid, status=status, stage="下载完成")
            self.assertEqual(db.get(vid)["status"], "paused")
        self.assertTrue(control.resume(vid))
        self.assertEqual(db.get(vid)["status"], "processing")

    def test_pause_does_not_overwrite_done_in_race(self):
        vid = self._task("processing")
        real_update = db.update
        real_transition = db.transition

        def worker_wins_update(task_id, **fields):
            if fields.get("status") == "paused":
                real_update(task_id, status="done", stage="整理结果")
            return real_update(task_id, **fields)

        def worker_wins_transition(task_id, from_statuses, **fields):
            if fields.get("status") == "paused":
                real_update(task_id, status="done", stage="整理结果")
            return real_transition(task_id, from_statuses, **fields)

        with mock.patch.object(db, "update", side_effect=worker_wins_update), \
                mock.patch.object(db, "transition", side_effect=worker_wins_transition):
            self.assertFalse(control.pause(vid))
        self.assertEqual(db.get(vid)["status"], "done")
        self.assertFalse(control.is_paused(vid))

    def test_resume_does_not_overwrite_done_in_race(self):
        vid = self._task("paused")
        real_transition = db.transition

        def paused_already_changed(task_id, from_statuses, **fields):
            # 模拟 resume 读到的 paused 在 transition 前已被改为 done。
            # 普通状态写已不能覆盖 paused，这里用显式逃生口表示外部终态变更。
            if fields.get("status") in db.RUNNABLE_STATUSES:
                db.update(task_id, _force_status=True, status="done", stage="整理结果")
            return real_transition(task_id, from_statuses, **fields)

        with mock.patch.object(db, "transition", side_effect=paused_already_changed):
            self.assertFalse(control.resume(vid))
        self.assertEqual(db.get(vid)["status"], "done")

    def test_checkpoint_still_cancels_deleted_task(self):
        vid = self._task("processing")
        with db.conn() as conn:
            conn.execute("DELETE FROM videos WHERE id=?", (vid,))
        with self.assertRaises(pipeline._Canceled):
            pipeline._checkpoint(vid)

    def test_pause_checkpoint_raises_cooperative_exception(self):
        vid = self._task("processing")
        self.assertTrue(control.pause(vid))
        caught = {}

        def run():
            try:
                pipeline._checkpoint(vid)
            except BaseException as exc:
                caught["exc"] = exc

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(2)
        if thread.is_alive():                   # RED 时解除阻塞，避免留下挂起线程
            control._flag(vid).clear()
            thread.join(2)
        self.assertFalse(thread.is_alive(), "暂停检查点必须让出线程而不是阻塞")
        self.assertIsInstance(caught.get("exc"), pipeline._Paused)

    def test_pipeline_pause_in_probe_window_yields_and_keeps_paused(self):
        vid = self._task("processing")
        video = os.path.join(self.temp.name, "work", vid, "source.mp4")
        with open(video, "wb") as file:
            file.write(b"fake video")
        db.update(vid, video_path=video, platform="local")
        outcome = {}

        def fake_probe(path):
            self.assertTrue(control.pause(vid))
            return 60.0

        def run():
            try:
                pipeline.process(vid)
            except BaseException as exc:
                outcome["exc"] = exc

        with mock.patch.object(pipeline, "load_config", return_value={}), \
                mock.patch.object(pipeline, "probe_streams", return_value=[{"codec_type": "audio"}]), \
                mock.patch.object(pipeline, "probe_duration", side_effect=fake_probe), \
                mock.patch.object(pipeline.metadata, "cover_from_video", return_value=None), \
                mock.patch.object(pipeline, "extract_audio",
                                  side_effect=RuntimeError("不应继续到抽音频")):
            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            thread.join(2)
            if thread.is_alive():               # RED 时旧检查点会阻塞
                control._flag(vid).clear()
                thread.join(2)

        self.assertFalse(thread.is_alive(), "暂停后 pipeline 必须让出 worker")
        self.assertIsInstance(outcome.get("exc"), pipeline._Paused)
        self.assertEqual(db.get(vid)["status"], "paused")

    def test_worker_yields_paused_task_and_processes_next(self):
        paused = self._task("processing")
        following = self._task("pending")
        worker._q.items = [paused, following]
        calls = []

        def process(vid):
            calls.append(vid)
            if vid == paused:
                self.assertTrue(control.pause(vid))
                raise pipeline._Paused()

        self._drain(process)

        self.assertEqual(calls, [paused, following])
        self.assertEqual(db.get(paused)["status"], "paused")
        self.assertIsNone(db.get(paused)["error"])

    def test_pause_after_entry_preserves_staging_for_resume(self):
        vid = self._task("processing")
        self._seed_staging(vid)
        worker._q.items = [vid]

        def process(task_id):
            # 模拟入口守卫与 pipeline 启动之间的暂停竞态
            db.update(task_id, status="paused")

        self._drain(process)

        self.assertEqual(db.get(vid)["status"], "paused")
        self.assertTrue(db.has_staging(vid), "暂停必须保留备份，供 resume 后继续")

    def test_resume_during_yield_requeues_once_and_reruns(self):
        vid = self._task("processing")
        following = self._task("pending")
        worker._q.items = [vid, following]
        calls = []
        submitted = []
        real_submit = worker.submit

        def tracking_submit(task_id):
            submitted.append(task_id)
            return real_submit(task_id)

        def process(task_id):
            calls.append(task_id)
            if task_id == vid and calls.count(vid) == 1:
                self.assertTrue(control.pause(task_id))
                self.assertTrue(worker.resume(task_id))   # 用户在让出过程中点了继续
                raise pipeline._Paused()
            if task_id == vid:
                db.update(task_id, status="done")

        with mock.patch.object(worker, "submit", side_effect=tracking_submit):
            self._drain(process)

        self.assertEqual(calls.count(vid), 2)
        self.assertEqual(submitted.count(vid), 1)         # resume 只入队一次
        self.assertEqual(db.get(vid)["status"], "done")

    def test_pipeline_reuses_downloaded_video_on_resume(self):
        vid = self._task("processing")
        video = os.path.join(self.temp.name, "work", vid, "source.mp4")
        with open(video, "wb") as file:
            file.write(b"fake video")
        db.update(vid, video_path=video, platform="local")

        class _Stop(Exception):
            pass

        with mock.patch.object(pipeline, "load_config", return_value={}), \
                mock.patch.object(pipeline, "download",
                                  side_effect=AssertionError("已有产物时不应重新下载")), \
                mock.patch.object(pipeline, "probe_streams", return_value=[{"codec_type": "audio"}]), \
                mock.patch.object(pipeline, "probe_duration", side_effect=_Stop):
            with self.assertRaises(_Stop):
                pipeline.process(vid)

    def test_pipeline_writes_done_once_with_final_fields(self):
        vid = self._task("processing")
        video = os.path.join(self.temp.name, "work", vid, "source.mp4")
        with open(video, "wb") as file:
            file.write(b"fake video")
        db.update(vid, video_path=video, platform="local")

        done_writes = []
        real_update = pipeline.db.update

        def spy_update(task_id, **fields):
            if fields.get("status") == "done":
                done_writes.append(fields)
            return real_update(task_id, **fields)

        fake_diarizer = mock.Mock()
        fake_diarizer.return_value.run.return_value = []
        cfg = {
            "download": {"format": "bv*+ba/b"},
            "paths": {"models": self.temp.name},
            "ocr": {"enabled": False},
            "diarization": {"enabled": True, "segmentation_model": "seg",
                            "embedding_model": "emb", "threshold": 0.5},
        }
        with mock.patch.object(pipeline, "load_config", return_value=cfg), \
                mock.patch.object(pipeline, "download", return_value=(video, "local")), \
                mock.patch.object(pipeline, "probe_streams", return_value=[{"codec_type": "audio"}]), \
                mock.patch.object(pipeline, "probe_duration", return_value=60.0), \
                mock.patch.object(pipeline.metadata, "cover_from_video", return_value=None), \
                mock.patch.object(pipeline, "extract_audio",
                                  return_value=os.path.join(self.temp.name, "work", vid, "audio.wav")), \
                mock.patch.object(pipeline.asr_config, "resolve", return_value={"backend": "local"}), \
                mock.patch.object(pipeline, "transcribe",
                                  return_value={"segments": [{"start": 0.0, "end": 1.0, "text": "hi"}],
                                                "backend": "local"}), \
                mock.patch.object(pipeline, "Diarizer", fake_diarizer), \
                mock.patch.object(pipeline.ocr_frames, "run_ocr",
                                  return_value={"blocks": [], "status": "skipped"}), \
                mock.patch.object(pipeline, "_auto_summary"), \
                mock.patch.object(pipeline.db, "update", side_effect=spy_update):
            pipeline.process(vid)

        self.assertEqual(len(done_writes), 1)
        self.assertEqual(done_writes[0]["stage"], "")
        self.assertEqual(done_writes[0]["progress"], 100)
        self.assertIn("finished_at", done_writes[0])

    def test_worker_yields_when_pause_lands_before_final_done(self):
        vid = self._task("processing")
        video = os.path.join(self.temp.name, "work", vid, "source.mp4")
        with open(video, "wb") as file:
            file.write(b"fake video")
        db.update(vid, video_path=video, platform="local")

        real_publish = pipeline.events.publish

        def pause_on_extras(task_id, event):
            if event.get("type") == "extras":
                self.assertTrue(control.pause(task_id))
            return real_publish(task_id, event)

        fake_diarizer = mock.Mock()
        fake_diarizer.return_value.run.return_value = []
        cfg = {
            "download": {"format": "bv*+ba/b"},
            "paths": {"models": self.temp.name},
            "ocr": {"enabled": False},
            "diarization": {"enabled": True, "segmentation_model": "seg",
                            "embedding_model": "emb", "threshold": 0.5},
        }
        with mock.patch.object(pipeline, "load_config", return_value=cfg), \
                mock.patch.object(pipeline, "download", return_value=(video, "local")), \
                mock.patch.object(pipeline, "probe_streams", return_value=[{"codec_type": "audio"}]), \
                mock.patch.object(pipeline, "probe_duration", return_value=60.0), \
                mock.patch.object(pipeline.metadata, "cover_from_video", return_value=None), \
                mock.patch.object(pipeline, "extract_audio",
                                  return_value=os.path.join(self.temp.name, "work", vid, "audio.wav")), \
                mock.patch.object(pipeline.asr_config, "resolve", return_value={"backend": "local"}), \
                mock.patch.object(pipeline, "transcribe",
                                  return_value={"segments": [{"start": 0.0, "end": 1.0, "text": "hi"}],
                                                "backend": "local"}), \
                mock.patch.object(pipeline, "Diarizer", fake_diarizer), \
                mock.patch.object(pipeline.ocr_frames, "run_ocr",
                                  return_value={"blocks": [], "status": "skipped"}), \
                mock.patch.object(pipeline, "_auto_summary"), \
                mock.patch.object(pipeline.events, "publish", side_effect=pause_on_extras):
            worker._handle(vid)

        # 暂停命中最终 done 前：保持 paused，worker 按让出处理，不标 failed
        self.assertEqual(db.get(vid)["status"], "paused")
        self.assertIsNone(db.get(vid)["error"])

        # resume 后重新入队，可从头重跑
        self.assertTrue(worker.resume(vid))
        self.assertEqual(worker._q.items, [vid])
        self.assertEqual(db.get(vid)["status"], "processing")

    def test_pause_in_final_window_neither_broadcasts_done_nor_summarizes(self):
        vid = self._task("processing")
        self._seed_staging(vid)
        video = os.path.join(self.temp.name, "work", vid, "source.mp4")
        with open(video, "wb") as file:
            file.write(b"fake video")
        db.update(vid, video_path=video, platform="local")

        real_update = db.update
        pause_hit = {}

        def pause_before_done_write(task_id, **fields):
            # 暂停恰好落在最后一个检查点之后、done 落库之前
            if fields.get("status") == "done":
                pause_hit["ok"] = control.pause(task_id)
            return real_update(task_id, **fields)

        fake_diarizer = mock.Mock()
        fake_diarizer.return_value.run.return_value = []
        cfg = {
            "download": {"format": "bv*+ba/b"},
            "paths": {"models": self.temp.name},
            "ocr": {"enabled": False},
            "diarization": {"enabled": True, "segmentation_model": "seg",
                            "embedding_model": "emb", "threshold": 0.5},
        }
        with mock.patch.object(pipeline, "load_config", return_value=cfg), \
                mock.patch.object(pipeline, "download", return_value=(video, "local")), \
                mock.patch.object(pipeline, "probe_streams", return_value=[{"codec_type": "audio"}]), \
                mock.patch.object(pipeline, "probe_duration", return_value=60.0), \
                mock.patch.object(pipeline.metadata, "cover_from_video", return_value=None), \
                mock.patch.object(pipeline, "extract_audio",
                                  return_value=os.path.join(self.temp.name, "work", vid, "audio.wav")), \
                mock.patch.object(pipeline.asr_config, "resolve", return_value={"backend": "local"}), \
                mock.patch.object(pipeline, "transcribe",
                                  return_value={"segments": [{"start": 0.0, "end": 1.0, "text": "hi"}],
                                                "backend": "local"}), \
                mock.patch.object(pipeline, "Diarizer", fake_diarizer), \
                mock.patch.object(pipeline.ocr_frames, "run_ocr",
                                  return_value={"blocks": [], "status": "skipped"}), \
                mock.patch.object(pipeline, "_auto_summary") as auto_summary, \
                mock.patch.object(pipeline.db, "update", side_effect=pause_before_done_write):
            worker._handle(vid)

        self.assertTrue(pause_hit.get("ok"), "测试必须先真实命中最终 done 前的暂停窗口")
        v = db.get(vid)
        self.assertEqual(v["status"], "paused")
        self.assertIsNone(v["error"])
        # 被暂停保护挡下的 done 写入不得顺带改写 stage/progress/finished_at
        self.assertEqual(v["stage"], "已暂停")
        self.assertEqual(v["progress"], 90)
        self.assertIsNone(v["finished_at"])
        # 状态没变成 done：不得广播 done、不得启动自动总结、本轮结果不完整
        self.assertFalse(any(e.get("type") == "done" for e in events.recent(vid)))
        auto_summary.assert_not_called()
        self.assertEqual(int(v["result_complete"] or 0), 0)
        # 暂停保护仍生效：staging 保留，resume 能重新入队继续
        self.assertTrue(db.has_staging(vid))
        self.assertTrue(worker.resume(vid))
        self.assertEqual(worker._q.items, [vid])
        self.assertEqual(db.get(vid)["status"], "processing")


    def test_pipeline_asr_failure_yields_when_paused_before_handler(self):
        vid = self._task("processing")
        self._seed_staging(vid)
        video = os.path.join(self.temp.name, "work", vid, "source.mp4")
        with open(video, "wb") as file:
            file.write(b"fake video")

        def transcribe_then_fail(audio, asr_cfg, models_dir, **kwargs):
            self.assertTrue(control.pause(vid))
            raise pipeline.ASRError("模拟转写失败")

        cfg = {
            "download": {"format": "bv*+ba/b"},
            "paths": {"models": self.temp.name},
            "ocr": {"enabled": False},
            "diarization": {"enabled": True, "segmentation_model": "seg",
                            "embedding_model": "emb", "threshold": 0.5},
        }
        with mock.patch.object(pipeline, "load_config", return_value=cfg), \
                mock.patch.object(pipeline, "download", return_value=(video, "local")), \
                mock.patch.object(pipeline, "probe_streams", return_value=[{"codec_type": "audio"}]), \
                mock.patch.object(pipeline, "probe_duration", return_value=60.0), \
                mock.patch.object(pipeline.metadata, "cover_from_video", return_value=None), \
                mock.patch.object(pipeline, "extract_audio",
                                  return_value=os.path.join(self.temp.name, "work", vid, "audio.wav")), \
                mock.patch.object(pipeline.asr_config, "resolve", return_value={"backend": "local"}), \
                mock.patch.object(pipeline, "Diarizer"), \
                mock.patch.object(pipeline, "transcribe", side_effect=transcribe_then_fail):
            with self.assertRaises(pipeline._Paused):
                pipeline.process(vid)

        # 暂停竞争优先于失败副作用：不落 failed/error，staging 保留供 resume 继续
        self.assertEqual(db.get(vid)["status"], "paused")
        self.assertIsNone(db.get(vid)["error"])
        self.assertTrue(db.has_staging(vid))
        self.assertFalse(any(e.get("status") == "failed" for e in events.recent(vid)))

    def test_pipeline_asr_failure_still_marks_failed(self):
        vid = self._task("processing")
        video = os.path.join(self.temp.name, "work", vid, "source.mp4")
        with open(video, "wb") as file:
            file.write(b"fake video")

        cfg = {
            "download": {"format": "bv*+ba/b"},
            "paths": {"models": self.temp.name},
            "ocr": {"enabled": False},
            "diarization": {"enabled": True, "segmentation_model": "seg",
                            "embedding_model": "emb", "threshold": 0.5},
        }
        with mock.patch.object(pipeline, "load_config", return_value=cfg), \
                mock.patch.object(pipeline, "download", return_value=(video, "local")), \
                mock.patch.object(pipeline, "probe_streams", return_value=[{"codec_type": "audio"}]), \
                mock.patch.object(pipeline, "probe_duration", return_value=60.0), \
                mock.patch.object(pipeline.metadata, "cover_from_video", return_value=None), \
                mock.patch.object(pipeline, "extract_audio",
                                  return_value=os.path.join(self.temp.name, "work", vid, "audio.wav")), \
                mock.patch.object(pipeline.asr_config, "resolve", return_value={"backend": "local"}), \
                mock.patch.object(pipeline, "Diarizer"), \
                mock.patch.object(pipeline, "transcribe",
                                  side_effect=pipeline.ASRError("模拟转写失败")):
            pipeline.process(vid)

        # 无暂停竞争：ASR 失败仍正常落 failed 并广播
        self.assertEqual(db.get(vid)["status"], "failed")
        self.assertIn("模拟转写失败", db.get(vid)["error"])
        self.assertTrue(any(e.get("status") == "failed" for e in events.recent(vid)))

    def test_start_recovers_dead_worker_thread(self):
        created = []

        class _DeadThread:
            def is_alive(self):
                return False

        class _FakeThread:
            def __init__(self, target=None, daemon=None, name=None):
                self.target = target
                self.daemon = daemon
                self.name = name
                self.started = False
                created.append(self)

            def start(self):
                self.started = True

        old_thread = worker._thread
        self.addCleanup(setattr, worker, "_thread", old_thread)
        worker._thread = _DeadThread()
        fake_threading = mock.Mock()
        fake_threading.Thread = _FakeThread
        with mock.patch.object(worker, "threading", fake_threading):
            worker.start()

        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].started)
        self.assertIs(worker._thread, created[0])


if __name__ == "__main__":
    unittest.main()
