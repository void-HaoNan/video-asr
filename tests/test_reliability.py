# -*- coding: utf-8 -*-
"""核心可靠性回归：只使用临时数据库与临时 work 目录，不触碰生产数据。"""
import os
import sys
import tempfile
import unittest
import uuid
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import db
import main
import pipeline
import worker


class _QueueDrained(Exception):
    pass


class _OneJobQueue:
    """让真实 worker._loop 在当前线程处理已提交任务，随后退出，不留后台线程。"""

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


class ReliabilityTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-test-")
        self.addCleanup(self.temp.cleanup)
        self.old_db_path = db.DB_PATH
        self.old_main_base = main.BASE
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        main.BASE = self.temp.name
        self.addCleanup(self._restore_globals)
        os.makedirs(os.path.join(self.temp.name, "work"), exist_ok=True)
        db.init()

    def _restore_globals(self):
        db.DB_PATH = self.old_db_path
        main.BASE = self.old_main_base

    def _new_task(self, status="interrupted"):
        vid = db.create_video("local://test-" + uuid.uuid4().hex, "local")
        workdir = os.path.join(self.temp.name, "work", vid)
        os.makedirs(workdir, exist_ok=True)
        db.update(vid, status=status, workdir=workdir)
        return vid

    def _seed_results(self, vid, label):
        for idx in range(3):
            db.append_segment(vid, {
                "start": float(idx * 2),
                "end": float(idx * 2 + 1),
                "text": f"{label}-转写-{idx}",
            }, idx, speaker=f"S{idx % 2}")
        db.save_ocr(vid, [{"start": 1.0, "end": 2.0, "text": f"{label}-画面", "score": 0.98}])
        db.save_entities(vid, [{"type": "term", "value": f"{label}-实体", "start": 1.0, "meta": {}}])
        db.save_summary(vid, {
            "status": "done",
            "model": "test-model",
            "provider": "test",
            "overview": f"{label}-总结",
            "highlights": [f"{label}-要点"],
            "chapters": [],
            "entities": [{"type": "term", "value": f"{label}-实体", "evidence": f"{label}-转写-0"}],
            "tools": [],
            "takeaways": [],
            "sources": [],
            "scoring": {"segments_total": 3},
        })

    def _rows(self, table, vid):
        with db.conn() as conn:
            return [dict(row) for row in conn.execute(
                f"SELECT * FROM {table} WHERE video_id=? ORDER BY rowid", (vid,)
            ).fetchall()]

    def _snapshot(self, vid):
        return {table: self._rows(table, vid) for table in db.ALL_RESULT_TABLES}

    def _run_submitted_job(self, jobs, process):
        with mock.patch.object(worker, "_q", jobs), \
                mock.patch.object(worker.pipeline, "process", side_effect=process):
            with self.assertRaises(_QueueDrained):
                worker._loop()
        self.assertEqual(jobs.done, 1)

    def test_retry_second_failure_restores_all_old_results(self):
        vid = self._new_task(status="interrupted")
        self._seed_results(vid, "旧结果")
        before = self._snapshot(vid)
        jobs = _OneJobQueue()

        with mock.patch.object(worker, "submit", side_effect=jobs.put):
            main.proceed(vid)

        self.assertTrue(db.has_staging(vid))
        for table in db.ALL_RESULT_TABLES:
            self.assertEqual(self._rows(table, vid), [])

        def fail_again(task_id):
            db.append_segment(task_id, {"start": 9.0, "end": 10.0, "text": "二次失败的半成品"}, 0)
            db.save_ocr(task_id, [{"start": 9.0, "end": 10.0, "text": "半成品画面", "score": 0.5}])
            db.update(task_id, status="failed", stage="转写失败", error="模拟二次失败")

        self._run_submitted_job(jobs, fail_again)

        self.assertEqual(self._snapshot(vid), before)
        self.assertFalse(db.has_staging(vid))
        self.assertEqual(db.get(vid)["status"], "failed")
        self.assertEqual(db.get(vid)["error"], "模拟二次失败")
        timeline = db.get_timeline(vid)
        self.assertEqual(timeline["llm_entities"][0]["value"], "旧结果-实体")

    def test_retry_success_commits_only_new_results(self):
        vid = self._new_task(status="interrupted")
        self._seed_results(vid, "旧结果")
        jobs = _OneJobQueue()

        with mock.patch.object(worker, "submit", side_effect=jobs.put):
            main.proceed(vid)

        def succeed(task_id):
            db.append_segment(task_id, {"start": 20.0, "end": 21.0, "text": "新转写"}, 0, speaker="S0")
            db.save_ocr(task_id, [{"start": 20.0, "end": 21.0, "text": "新画面", "score": 0.99}])
            db.save_entities(task_id, [{"type": "term", "value": "新实体", "start": 20.0, "meta": {}}])
            db.save_summary(task_id, {
                "status": "done", "model": "new-model", "provider": "test",
                "overview": "新总结", "highlights": ["新要点"], "chapters": [],
                "entities": [], "tools": [], "takeaways": [], "sources": [],
                "scoring": {"segments_total": 1},
            })
            db.update(task_id, status="done", progress=100)

        self._run_submitted_job(jobs, succeed)

        self.assertFalse(db.has_staging(vid))
        self.assertEqual([r["text"] for r in self._rows("segments", vid)], ["新转写"])
        self.assertEqual([r["text"] for r in self._rows("ocr_blocks", vid)], ["新画面"])
        self.assertEqual([r["value"] for r in self._rows("entities", vid)], ["新实体"])
        self.assertEqual(db.get_summary(vid)["overview"], "新总结")
        self.assertEqual(len(db.list_videos()), 1)

    def test_delete_removes_database_and_workdir(self):
        vid = self._new_task(status="done")
        self._seed_results(vid, "待删除")
        workdir = os.path.join(self.temp.name, "work", vid)
        artifact = os.path.join(workdir, "artifact.txt")
        with open(artifact, "w", encoding="utf-8") as file:
            file.write("test")

        result = main.remove(vid)

        self.assertTrue(result["ok"])
        self.assertTrue(result["disk_removed"])
        self.assertEqual(result["disk_error"], "")
        self.assertFalse(os.path.exists(workdir))
        self.assertIsNone(db.get(vid))
        for table in db.TASK_TABLES:
            self.assertEqual(self._rows(table, vid), [])

    def test_delete_processing_task_survives_disk_failure_and_cancels_worker(self):
        vid = self._new_task(status="processing")
        self._seed_results(vid, "备份结果")
        db.backup_results(vid)              # 制造重跑中的备份
        self._seed_results(vid, "半成品")   # 以及本次重跑的半成品
        workdir = os.path.join(self.temp.name, "work", vid)
        artifact = os.path.join(workdir, "locked.txt")
        with open(artifact, "w", encoding="utf-8") as file:
            file.write("locked")
        jobs = _OneJobQueue()
        jobs.put(vid)
        delete_result = {}

        def delete_then_cancel(task_id):
            with mock.patch.object(main.shutil, "rmtree", side_effect=RuntimeError("模拟文件占用")):
                delete_result.update(main.remove(task_id))
            raise pipeline._Canceled()

        self._run_submitted_job(jobs, delete_then_cancel)

        self.assertTrue(delete_result["ok"])
        self.assertFalse(delete_result["disk_removed"])
        self.assertIn("RuntimeError", delete_result["disk_error"])
        self.assertTrue(os.path.exists(artifact))  # 清理失败如实保留，不伪报成功
        self.assertIsNone(db.get(vid))
        for table in db.TASK_TABLES:
            self.assertEqual(self._rows(table, vid), [])


if __name__ == "__main__":
    unittest.main()
