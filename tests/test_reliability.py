# -*- coding: utf-8 -*-
"""核心可靠性回归：只使用临时数据库与临时 work 目录，不触碰生产数据。"""
import copy
import json
import os
import socket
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

import db
import events
import llm_summary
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

    def _orphan_counts(self):
        """全局孤儿扫描：统计各子表里 video_id 已不在 videos 的遗留行。"""
        with db.conn() as conn:
            return {
                table: conn.execute(
                    f"SELECT COUNT(*) AS n FROM {table} "
                    "WHERE video_id NOT IN (SELECT id FROM videos)"
                ).fetchone()["n"]
                for table in db.TASK_TABLES
            }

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

    def test_rebuild_clears_staging_so_failure_cannot_restore_old_results(self):
        vid = self._new_task(status="done")
        self._seed_results(vid, "重建前")
        db.backup_results(vid)              # 模拟重跑残留的旧结果备份
        self.assertTrue(db.has_staging(vid))

        self.assertEqual(db.rebuild_video(vid, "local"), vid)

        # 重建必须同时清掉备份：否则重建后失败会回滚出重建前旧结果
        self.assertFalse(db.has_staging(vid))
        for table in db.ALL_RESULT_TABLES:
            self.assertEqual(self._rows(table, vid), [])

        jobs = _OneJobQueue()
        jobs.put(vid)

        def fail_after_rebuild(task_id):
            db.append_segment(task_id, {"start": 9.0, "end": 10.0,
                                        "text": "重建后失败半成品"}, 0)
            db.update(task_id, status="failed", error="模拟重建后失败")

        self._run_submitted_job(jobs, fail_after_rebuild)

        self.assertEqual(db.get(vid)["status"], "failed")
        self.assertFalse(db.has_staging(vid))
        self.assertNotIn("重建前-转写-0",
                         [r["text"] for r in self._rows("segments", vid)])
        self.assertEqual(db.get_timeline(vid)["llm_entities"], [])

    def test_rebuild_resets_vision_status_and_error(self):
        vid = self._new_task(status="done")
        db.update(vid, vision_status="failed", vision_error="上次画面语义失败",
                  ocr_status="failed", ocr_error="上次画面文字失败")

        self.assertEqual(db.rebuild_video(vid, "local"), vid)

        v = db.get(vid)
        self.assertEqual(v["ocr_status"], "pending")
        self.assertIsNone(v["ocr_error"])
        self.assertEqual(v["vision_status"], "pending")
        self.assertIsNone(v["vision_error"])

    def test_rollback_settles_restored_running_summary(self):
        """重跑备份时总结仍在运行：回滚恢复后必须收口，不能永久停在生成中。"""
        vid = self._new_task(status="interrupted")
        self._seed_results(vid, "旧结果")
        db.start_summary(vid)               # 自动总结进行中发生重跑备份
        self.assertTrue(db.backup_results(vid))

        self.assertTrue(db.rollback_staging(vid))

        saved = db.get_summary(vid)
        self.assertEqual(saved["status"], "done")   # 与 recover_running_summaries 一致：保留旧内容
        self.assertEqual(saved["overview"], "旧结果-总结")
        self.assertTrue(saved["error"])

    def test_rollback_settles_restored_running_summary_without_content(self):
        vid = self._new_task(status="processing")
        self.assertTrue(db.start_summary(vid))
        self.assertTrue(db.backup_results(vid))

        self.assertTrue(db.rollback_staging(vid))

        saved = db.get_summary(vid)
        self.assertEqual(saved["status"], "failed")
        self.assertTrue(saved["error"])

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

    def test_writes_after_delete_create_no_orphan_rows(self):
        vid = self._new_task(status="done")
        self._seed_results(vid, "删除前")
        self.assertTrue(main.remove(vid)["ok"])

        # 删除后 worker 迟到的每个写入口都不得再把行写回来
        db.append_segment(vid, {"start": 30.0, "end": 31.0, "text": "删除后转写"}, 0)
        db.save_ocr(vid, [{"start": 31.0, "end": 32.0, "text": "删除后画面", "score": 0.9}])
        db.save_visual(vid, [{"start": 32.0, "end": 33.0, "text": "删除后视觉",
                              "verbatim": "", "frame": "", "model": ""}])
        db.save_entities(vid, [{"type": "term", "value": "删除后实体", "start": 33.0, "meta": {}}])
        self.assertIsNone(db.start_summary(vid))
        db.save_summary(vid, {"status": "done", "overview": "删除后总结"})
        db.save_summary(vid, {"status": "failed", "error": "删除后失败"})

        self.assertIsNone(db.get(vid))
        self.assertIsNone(db.get_summary(vid))
        for table in db.TASK_TABLES:
            self.assertEqual(self._rows(table, vid), [], table)
        self.assertEqual({t: n for t, n in self._orphan_counts().items() if n}, {})

    def test_summary_writes_after_delete_do_not_recreate_running_row(self):
        vid = self._new_task(status="done")
        self.assertTrue(main.remove(vid)["ok"])

        # 先 start 再失败落库：不能因为两条写路径各自“检查后写入”留下 running/failed 行
        db.start_summary(vid)
        db.save_summary(vid, {"status": "failed", "error": "删除后失败"})

        self.assertIsNone(db.get_summary(vid))
        self.assertEqual({t: n for t, n in self._orphan_counts().items() if n}, {})

    def test_existing_video_writes_still_land_and_failed_summary_keeps_old(self):
        vid = self._new_task(status="done")
        self._seed_results(vid, "正常结果")
        self.assertEqual(len(self._rows("segments", vid)), 3)
        self.assertEqual(len(self._rows("ocr_blocks", vid)), 1)
        self.assertEqual(len(self._rows("entities", vid)), 1)
        self.assertEqual(db.get_summary(vid)["overview"], "正常结果-总结")

        self.assertEqual(db.start_summary(vid, "2026-11-29 10:00:00"), "2026-11-29 10:00:00")
        db.save_summary(vid, {"status": "failed", "error": "模拟本轮失败"})
        saved = db.get_summary(vid)
        self.assertEqual(saved["status"], "done")
        self.assertEqual(saved["overview"], "正常结果-总结")
        self.assertEqual(saved["highlights"], ["正常结果-要点"])
        self.assertEqual(saved["error"], "模拟本轮失败")
        self.assertEqual(self._orphan_counts(), {t: 0 for t in db.TASK_TABLES})

    def test_backup_after_delete_does_not_create_backup_row(self):
        vid = self._new_task(status="done")
        self._seed_results(vid, "删除前")
        # 模拟只剩结果行、videos 主行已不存在的残留状态
        with db.conn() as c:
            c.execute("DELETE FROM videos WHERE id=?", (vid,))
        self.assertIsNone(db.get(vid))

        self.assertFalse(db.backup_results(vid))
        self.assertFalse(db.has_staging(vid))
        self.assertEqual(self._rows("result_backups", vid), [])

    def test_rollback_after_delete_does_not_restore_backup_rows(self):
        vid = self._new_task(status="interrupted")
        self._seed_results(vid, "旧结果")
        self.assertTrue(db.backup_results(vid))
        self.assertTrue(db.has_staging(vid))

        # 模拟删除已提交 videos 主行、备份行仍残留的窗口
        with db.conn() as c:
            c.execute("DELETE FROM videos WHERE id=?", (vid,))

        self.assertFalse(db.rollback_staging(vid))
        for table in db.ALL_RESULT_TABLES:
            self.assertEqual(self._rows(table, vid), [], table)
        self.assertEqual(self._rows("result_backups", vid), [])
        self.assertEqual({t: n for t, n in self._orphan_counts().items() if n}, {})

    def test_save_speaker_alias_after_delete_does_not_write(self):
        vid = self._new_task(status="done")
        self.assertTrue(main.remove(vid)["ok"])

        db.save_speaker_alias(vid, "0", "张三", 0, "manual", "sig", True)
        db.save_speaker_alias(vid, "1", "李四", 1, "auto", "sig", True)

        self.assertEqual(self._rows("speaker_aliases", vid), [])
        self.assertEqual({t: n for t, n in self._orphan_counts().items() if n}, {})

    def test_backup_rollback_and_speaker_semantics_unchanged(self):
        vid = self._new_task(status="interrupted")
        self._seed_results(vid, "旧结果")
        before = self._snapshot(vid)
        db.save_speaker_alias(vid, "S0", "张三", 0, "manual", "sig", True)

        self.assertTrue(db.backup_results(vid))
        for table in db.ALL_RESULT_TABLES:
            self.assertEqual(self._rows(table, vid), [])

        # auto 仍不得覆盖 manual
        db.save_speaker_alias(vid, "S0", "机器人", 1, "auto", "sig2", True)
        self.assertEqual(db.get_speaker_aliases(vid)[0]["name"], "张三")

        self.assertTrue(db.rollback_staging(vid))
        self.assertEqual(self._snapshot(vid), before)
        self.assertEqual(db.get_speaker_aliases(vid)[0]["name"], "张三")
        self.assertFalse(db.has_staging(vid))


class RoundFenceTest(unittest.TestCase):
    """结果轮次栅栏：旧轮次的总结/备份不得污染重处理、重建或删除后的新轮次。

    轮次身份用 videos.result_epoch 表达，完整性用 videos.result_complete 表达；
    备份记录所属 epoch 与被快照内容的完整性，绝不靠时间戳推断归属。
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-round-fence-")
        self.addCleanup(self.temp.cleanup)
        self.old_db_path = db.DB_PATH
        self.old_main_base = main.BASE
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        main.BASE = self.temp.name
        self.addCleanup(self._restore_globals)
        os.makedirs(os.path.join(self.temp.name, "work"), exist_ok=True)
        db.init()
        self.vids = []

    def _restore_globals(self):
        for vid in self.vids:
            events.forget(vid)
        db.DB_PATH = self.old_db_path
        main.BASE = self.old_main_base

    def _task(self, status="done"):
        vid = db.create_video("local://fence-" + uuid.uuid4().hex, "local")
        self.vids.append(vid)
        db.update(vid, status=status, workdir=os.path.join(self.temp.name, "work", vid))
        os.makedirs(os.path.join(self.temp.name, "work", vid), exist_ok=True)
        return vid

    def _rows(self, table, vid):
        with db.conn() as conn:
            return [dict(row) for row in conn.execute(
                f"SELECT * FROM {table} WHERE video_id=? ORDER BY rowid", (vid,)
            ).fetchall()]

    def _texts(self, vid):
        return [r["text"] for r in self._rows("segments", vid)]

    def _seed(self, vid, label):
        db.append_segment(vid, {"start": 0.0, "end": 1.0, "text": f"{label}-转写"}, 0)
        db.save_ocr(vid, [{"start": 1.0, "end": 2.0, "text": f"{label}-画面", "score": 0.99}])
        db.save_entities(vid, [{"type": "term", "value": f"{label}-实体", "start": 1.0, "meta": {}}])
        db.save_summary(vid, {
            "status": "done", "model": "test-model", "provider": "test",
            "overview": f"{label}-总结", "highlights": [], "chapters": [],
            "entities": [], "tools": [], "takeaways": [], "sources": [],
            "scoring": {"segments_total": 1},
        })

    def _run_job(self, jobs, process):
        before = jobs.done
        with mock.patch.object(worker, "_q", jobs), \
                mock.patch.object(worker.pipeline, "process", side_effect=process):
            with self.assertRaises(_QueueDrained):
                worker._loop()
        self.assertEqual(jobs.done, before + 1)

    # ------------------------------------------------------------ 轮次身份
    def test_rebuild_starts_new_round_for_summary_fence(self):
        vid = self._task("done")
        self._seed(vid, "重建前")
        old_epoch = db.result_epoch(vid)
        self.assertEqual(old_epoch, 0)

        self.assertEqual(db.rebuild_video(vid, "local"), vid)

        self.assertEqual(db.result_epoch(vid), old_epoch + 1)
        self.assertEqual(db.get(vid)["result_complete"], 0)
        db.save_summary(vid, {"status": "done", "overview": "旧轮次总结", "epoch": old_epoch})
        self.assertIsNone(db.get_summary(vid))

    def test_backup_marks_round_incomplete_and_rollback_invalidates_it(self):
        vid = self._task("done")
        self._seed(vid, "完整结果")
        db.backup_results(vid)
        epoch = db.result_epoch(vid)

        self.assertEqual(epoch, 1)
        self.assertEqual(db.get(vid)["result_complete"], 0)

        db.append_segment(vid, {"start": 5.0, "end": 6.0, "text": "半成品"}, 5)
        self.assertTrue(db.rollback_staging(vid))

        self.assertEqual(self._texts(vid), ["完整结果-转写"])
        self.assertEqual(db.get_summary(vid)["overview"], "完整结果-总结")
        # 恢复旧快照同样要换轮次：被中断那一轮的迟到写入不能再命中
        self.assertGreater(db.result_epoch(vid), epoch)
        self.assertEqual(db.get(vid)["result_complete"], 1)
        db.save_summary(vid, {"status": "done", "overview": "被中断轮次总结", "epoch": epoch})
        self.assertEqual(db.get_summary(vid)["overview"], "完整结果-总结")

    def test_backup_of_other_round_is_discarded_not_restored(self):
        vid = self._task("done")
        self._seed(vid, "第一轮")
        db.backup_results(vid)                       # 第一轮内容进入备份
        db.append_segment(vid, {"start": 7.0, "end": 8.0, "text": "第二轮"}, 0)

        # 轮次已经前进（例如回滚后再次备份失败留下的更旧备份）
        with db.conn() as c:
            c.execute("UPDATE videos SET result_epoch=result_epoch+3 WHERE id=?", (vid,))

        self.assertFalse(db.rollback_staging(vid))
        self.assertEqual(self._texts(vid), ["第二轮"])
        self.assertFalse(db.has_staging(vid))

    # ------------------------------------------------ done 后提交失败的残留备份
    def test_done_round_with_failed_commit_never_restores_older_content(self):
        vid = self._task("interrupted")
        self._seed(vid, "第一轮")
        jobs = _OneJobQueue()

        with mock.patch.object(worker, "submit", side_effect=jobs.put):
            main.proceed(vid)
        self.assertTrue(db.has_staging(vid))

        def finish_new_round(task_id):
            db.append_segment(task_id, {"start": 9.0, "end": 10.0, "text": "第二轮-转写"}, 0)
            db.update(task_id, status="done", progress=100)

        with mock.patch.object(db, "commit_staging",
                               side_effect=RuntimeError("模拟提交备份失败")), \
                mock.patch.object(worker.traceback, "print_exc"):
            self._run_job(jobs, finish_new_round)

        self.assertEqual(db.get(vid)["status"], "done")
        self.assertEqual(db.get(vid)["result_complete"], 1)
        self.assertTrue(db.has_staging(vid))        # commit 失败留下的残留备份

        with mock.patch.object(worker, "submit", side_effect=jobs.put):
            main.reprocess(vid, main.ReprocessReq())
        self.assertTrue(db.has_staging(vid))

        def fail_third_round(task_id):
            db.update(task_id, status="failed", error="模拟第三轮失败")

        with mock.patch.object(worker.traceback, "print_exc"):
            self._run_job(jobs, fail_third_round)

        # 残留备份属于已完整的旧轮次：下一次重处理只保护第二轮内容
        self.assertEqual(self._texts(vid), ["第二轮-转写"])
        self.assertEqual(db.get(vid)["status"], "failed")
        self.assertFalse(db.has_staging(vid))

    def test_commit_only_drops_the_backup_of_its_own_round(self):
        """上一轮成功提交不得删掉下一轮刚写入的救命备份。"""
        vid = self._task("done")
        self._seed(vid, "第一轮")
        db.backup_results(vid)
        old_epoch = db.result_epoch(vid)

        with db.conn() as c:
            c.execute("UPDATE videos SET result_epoch=? WHERE id=?", (old_epoch + 1, vid))
            c.execute(
                "INSERT INTO result_backups(video_id,payload,epoch,complete,created_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(video_id) DO UPDATE SET "
                "payload=excluded.payload,epoch=excluded.epoch,complete=excluded.complete",
                (vid, json.dumps({"segments": []}), old_epoch + 1, 0, db.now()))

        db.commit_staging(vid, old_epoch)
        self.assertTrue(db.has_staging(vid), "新轮次的备份被旧轮次提交误删")
        with db.conn() as c:
            row = c.execute("SELECT epoch FROM result_backups WHERE video_id=?", (vid,)).fetchone()
        self.assertEqual(row["epoch"], old_epoch + 1)

        db.commit_staging(vid, old_epoch + 1)
        self.assertFalse(db.has_staging(vid))

    # ------------------------------------------------ 旧轮次总结与 SSE
    def test_stale_auto_summary_does_not_publish_or_clear_new_round_events(self):
        vid = self._task("done")
        self._seed(vid, "第一轮")
        started = threading.Event()
        release = threading.Event()

        def slow_summary(task_id):
            started.set()
            self.assertTrue(release.wait(5))
            return {"status": "done", "overview": "旧轮次总结"}

        def cleanup_thread():
            release.set()
            thread.join(5)

        with mock.patch.object(llm_summary, "summarize_async", side_effect=slow_summary):
            thread = threading.Thread(target=pipeline._auto_summary, args=(vid,))
            thread.start()
            self.addCleanup(cleanup_thread)
            self.assertTrue(started.wait(5))

            with mock.patch.object(worker, "submit"):
                main.reprocess(vid, main.ReprocessReq())
            events.publish(vid, {"type": "stage", "stage": "新轮次标记"})
            release.set()
            thread.join(5)

        self.assertFalse(thread.is_alive())
        recent = events.recent(vid)
        self.assertTrue([e for e in recent if e.get("stage") == "新轮次标记"])
        self.assertEqual([e for e in recent if e.get("type") == "summary"], [])

    def test_deleted_task_never_starts_auto_summary(self):
        vid = self._task("done")
        self._seed(vid, "待删除")
        self.assertTrue(main.remove(vid)["ok"])

        with mock.patch.object(llm_summary, "summarize_async") as generate:
            pipeline._auto_summary(vid)

        generate.assert_not_called()
        self.assertIsNone(db.get_summary(vid))
        with db.conn() as c:
            self.assertEqual(
                c.execute("SELECT COUNT(*) n FROM summaries").fetchone()["n"], 0)

    def test_auto_summary_skips_when_round_already_moved_on(self):
        vid = self._task("done")
        db.update(vid, status="processing")          # 新一轮已经开始

        with mock.patch.object(llm_summary, "summarize_async") as generate:
            pipeline._auto_summary(vid)

        generate.assert_not_called()
        self.assertIsNone(db.get_summary(vid))

    # ------------------------------------------------ 旧库迁移
    def _legacy_payload(self, vid, text):
        return json.dumps({
            "segments": [{"video_id": vid, "idx": 0, "start": 0.0,
                          "end": 1.0, "text": text, "speaker": None}],
            "ocr_blocks": [], "visual_blocks": [], "entities": [], "summaries": [],
        }, ensure_ascii=False)

    def test_init_migrates_legacy_db_and_keeps_rollback_semantics(self):
        # 用当前 schema 建库后删掉轮次列，等价于升级前的旧库
        with db.conn() as c:
            c.execute("ALTER TABLE videos DROP COLUMN result_complete")
            c.execute("ALTER TABLE videos DROP COLUMN result_epoch")
            c.execute("ALTER TABLE result_backups DROP COLUMN complete")
            c.execute("ALTER TABLE result_backups DROP COLUMN epoch")
            for vid, status, text in (("legacydone01", "done", "升级前新结果"),
                                      ("legacyintr02", "interrupted", "升级前半成品")):
                c.execute("INSERT INTO videos(id,source,platform,status,created_at,updated_at) "
                          "VALUES(?,?,?,?,?,?)",
                          (vid, "local://" + vid, "local", status,
                           "2026-11-01 00:00:00", "2026-11-01 00:00:00"))
                c.execute("INSERT INTO segments(video_id,idx,start,end,text) VALUES(?,?,?,?,?)",
                          (vid, 0, 0.0, 1.0, text))
                c.execute("INSERT INTO result_backups(video_id,payload,created_at) VALUES(?,?,?)",
                          (vid, self._legacy_payload(vid, "升级前旧备份"),
                           "2026-11-01 00:00:00"))
        with db.conn() as c:
            self.assertNotIn("result_epoch", {r["name"] for r in
                                              c.execute("PRAGMA table_info(videos)")})

        db.init()

        with db.conn() as c:
            cols = {r["name"] for r in c.execute("PRAGMA table_info(videos)")}
            backup_cols = {r["name"] for r in c.execute("PRAGMA table_info(result_backups)")}
        self.assertTrue({"result_epoch", "result_complete"} <= cols)
        self.assertTrue({"epoch", "complete"} <= backup_cols)
        self.assertEqual(db.get("legacydone01")["result_epoch"], 0)
        self.assertEqual(db.get("legacydone01")["result_complete"], 1)
        self.assertEqual(db.get("legacyintr02")["result_complete"], 0)

        # 旧库里 done 任务的残留备份属于更旧内容：丢弃，不覆盖已完整的结果
        self.assertFalse(db.rollback_staging("legacydone01"))
        self.assertEqual([r["text"] for r in self._rows("segments", "legacydone01")],
                         ["升级前新结果"])
        # 旧库里未完成轮次仍按旧语义回滚
        self.assertTrue(db.rollback_staging("legacyintr02"))
        self.assertEqual([r["text"] for r in self._rows("segments", "legacyintr02")],
                         ["升级前旧备份"])

        # 迁移是幂等的：再次 init 不改变状态
        db.init()
        self.assertEqual(db.get("legacydone01")["result_complete"], 1)


class ConfigLoadTest(unittest.TestCase):
    """启动配置：缺失时回退 example，损坏时给可读中文错误。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-config-")
        self.addCleanup(self.temp.cleanup)
        self.old_config = pipeline.CONFIG_PATH
        self.old_example = pipeline.CONFIG_EXAMPLE_PATH
        pipeline.CONFIG_PATH = os.path.join(self.temp.name, "config.json")
        pipeline.CONFIG_EXAMPLE_PATH = os.path.join(self.temp.name, "config.example.json")

        def restore():
            pipeline.CONFIG_PATH = self.old_config
            pipeline.CONFIG_EXAMPLE_PATH = self.old_example

        self.addCleanup(restore)

    def _write(self, path, payload):
        with open(path, "w", encoding="utf-8") as f:
            f.write(payload if isinstance(payload, str) else json.dumps(payload))

    def test_missing_config_falls_back_to_example(self):
        self._write(pipeline.CONFIG_EXAMPLE_PATH,
                    {"asr": {"backend": "local"}, "vision": {"enabled": False}})
        cfg = pipeline.load_config()
        self.assertEqual(cfg["asr"]["backend"], "local")
        self.assertEqual(cfg["vision"], {"enabled": False})

    def test_corrupt_config_raises_readable_chinese_error(self):
        self._write(pipeline.CONFIG_PATH, '{"asr": {')
        with self.assertRaises(pipeline.ConfigError) as caught:
            pipeline.load_config()
        message = str(caught.exception)
        self.assertIn("配置", message)
        self.assertIn("config.json", message)
        self.assertIn("JSON", message)
        self.assertNotIsInstance(caught.exception, json.JSONDecodeError)

    def test_both_missing_config_files_raise_readable_error(self):
        with self.assertRaises(pipeline.ConfigError) as caught:
            pipeline.load_config()
        message = str(caught.exception)
        self.assertIn("config.example.json", message)
        self.assertIn("配置", message)


CONFIG_TEMPLATE_SHAPE = {
    "asr": {"backend": str, "local": dict, "doubao": dict},
    "download": {"format": str},
    "ocr": {"enabled": bool},
    "vision": {"enabled": bool},
    "paths": {"models": str},
    "diarization": {"segmentation_model": str, "embedding_model": str},
}

SECRET_FIELDS = (("vision", "api_key"), ("asr", "doubao", "api_key"))


def _load_json(root, name):
    with open(os.path.join(root, name), encoding="utf-8") as f:
        return json.load(f)


def _matches_type(value, expected):
    if expected is bool:
        return isinstance(value, bool)
    return isinstance(value, expected)


def template_shape_violations(template):
    """只用模板自身校验结构，不读取、不比较用户本地 config.json。"""
    if not isinstance(template, dict):
        return ["模板根节点必须是 JSON 对象"]
    violations = []
    for section, fields in CONFIG_TEMPLATE_SHAPE.items():
        node = template.get(section)
        if not isinstance(node, dict):
            violations.append(f"模板缺少配置节 {section}")
            continue
        for key, expected in fields.items():
            if key not in node:
                violations.append(f"模板缺少 {section}.{key}")
            elif not _matches_type(node[key], expected):
                violations.append(f"模板 {section}.{key} 类型应为 {expected.__name__}")
            elif expected is str and not node[key].strip():
                violations.append(f"模板 {section}.{key} 不能为空")
    return violations


def secret_violations(cfg):
    """列出带非空明文密钥的字段路径；空字符串视为未配置。"""
    found = []
    for path in SECRET_FIELDS:
        node = cfg
        for key in path:
            node = node.get(key) if isinstance(node, dict) else None
        if node:
            found.append(".".join(path))
    return found


def template_secret_violations(template):
    violations = list(secret_violations(template))
    if isinstance(template.get("vision"), dict) and "api_key" in template["vision"]:
        violations.append("模板不得出现 vision.api_key 字段")
    return violations


def shipped_config_violations(root):
    """模板查结构与密钥；本地 config.json 只查明文密钥。

    本地配置允许按需开启/调整 vision 等字段，不要求和模板逐字段相等。
    """
    template = _load_json(root, "config.example.json")
    violations = template_shape_violations(template) + template_secret_violations(template)
    local_path = os.path.join(root, "config.json")
    if os.path.isfile(local_path):
        local = _load_json(root, "config.json")
        violations += [f"本地 config.json 含明文密钥：{path}"
                       for path in secret_violations(local)]
    return violations


class ShippedConfigTest(unittest.TestCase):
    """config.example.json 是唯一入库模板；本地 config.json 只做明文密钥检查。"""

    def _copy_template(self, temp):
        template = _load_json(ROOT, "config.example.json")
        self._write_json(os.path.join(temp, "config.example.json"), template)
        return template

    def _write_json(self, path, payload):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

    def test_example_config_is_complete_template_without_secrets(self):
        template = _load_json(ROOT, "config.example.json")
        self.assertEqual(template_shape_violations(template), [])
        self.assertEqual(template_secret_violations(template), [])
        self.assertIn("vision", template)
        self.assertNotIn("api_key", template["vision"])

    def test_local_config_if_present_has_no_plaintext_secrets(self):
        local_path = os.path.join(ROOT, "config.json")
        if not os.path.isfile(local_path):
            self.skipTest("config.json 不入 Git；本机未创建时只校验 example")
        self.assertEqual(secret_violations(_load_json(ROOT, "config.json")), [])

    def test_custom_local_vision_config_is_not_compared_to_template(self):
        """本机合法 vision 配置（开启、换模型/地址、加字段）不得让测试变红。"""
        with tempfile.TemporaryDirectory(prefix="video-asr-shipped-") as temp:
            template = self._copy_template(temp)
            local = copy.deepcopy(template)
            local["vision"].update({
                "enabled": True,
                "api_base": "https://vision.example.invalid/v1",
                "model": "本机自定义视觉模型",
                "max_frames": 8,
                "prompt": "本机自定义提示词",
            })
            local["asr"]["local"].update({"device": "cpu", "model": "small"})
            self._write_json(os.path.join(temp, "config.json"), local)

            self.assertEqual(shipped_config_violations(temp), [])

    def test_custom_local_config_with_plaintext_secret_is_still_rejected(self):
        with tempfile.TemporaryDirectory(prefix="video-asr-shipped-") as temp:
            template = self._copy_template(temp)
            local = copy.deepcopy(template)
            local["vision"].update({"enabled": True, "api_key": "sk-local-test"})
            local["asr"]["doubao"]["api_key"] = "doubao-local-test"
            self._write_json(os.path.join(temp, "config.json"), local)

            violations = shipped_config_violations(temp)
            self.assertTrue(any("vision.api_key" in v for v in violations), violations)
            self.assertTrue(any("asr.doubao.api_key" in v for v in violations), violations)

    def test_broken_example_template_is_reported(self):
        with tempfile.TemporaryDirectory(prefix="video-asr-shipped-") as temp:
            template = self._copy_template(temp)
            del template["paths"]["models"]
            self._write_json(os.path.join(temp, "config.example.json"), template)

            violations = shipped_config_violations(temp)
            self.assertTrue(any("paths.models" in v for v in violations), violations)


class StartupScriptContractTest(unittest.TestCase):
    """一键启动脚本的编码、换行与启动/修复契约。"""

    def _read(self):
        path = os.path.join(ROOT, "一键启动.bat")
        with open(path, "rb") as f:
            raw = f.read()
        return raw, raw.decode("gbk")

    def test_script_is_gbk_with_crlf_only(self):
        raw, _ = self._read()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "启动脚本不能带 UTF-8 BOM")
        self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"), "启动脚本必须全部使用 CRLF 换行")
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))

    def test_script_probes_healthz_and_checks_service_identifier(self):
        _, text = self._read()
        self.assertIn("/healthz", text)
        self.assertIn("video-asr", text)
        self.assertIn("其他程序", text)

    def test_script_repairs_missing_pip_with_ensurepip(self):
        _, text = self._read()
        self.assertNotIn("pip.exe", text.lower())
        self.assertNotIn("Scripts\\pip", text)
        self.assertIn("-m pip --version", text)
        ensure_at = text.find("ensurepip")
        install_at = text.find("-m pip install")
        self.assertGreaterEqual(ensure_at, 0, "缺 pip 时必须提供 ensurepip 修复步骤")
        self.assertGreaterEqual(install_at, 0)
        self.assertLess(ensure_at, install_at, "必须先 ensurepip，再执行 pip install")

    def test_script_checks_ffmpeg_ffprobe_and_curl(self):
        _, text = self._read()
        for command in ("ffmpeg", "ffprobe", "curl"):
            self.assertIn(f'where {command}', text,
                          f"启动脚本缺少 {command} 的 PATH 检查")


def _normalize_dist(name):
    return name.strip().lower().replace("_", "-").replace(".", "-")


def uvicorn_binding(script_path):
    """执行启动脚本并拦截 uvicorn.run，返回 (args, kwargs)；不会真正监听端口。"""
    import runpy
    import uvicorn

    with mock.patch.object(uvicorn, "run") as run:
        runpy.run_path(script_path, run_name="__main__")
    run.assert_called_once()
    return run.call_args


def locked_distributions(path):
    locked = {}
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            name, sep, version = line.partition("==")
            if not sep or not version.strip():
                raise ValueError(f"锁文件必须精确锁定版本：{line}")
            locked[_normalize_dist(name)] = version.strip()
    return locked


class RuntimeLaunchContractTest(unittest.TestCase):
    """启动入口只绑定本机回环地址，锁文件保留关键直接运行依赖（不联网安装）。"""

    REQUIRED_LOCKS = {
        "fastapi": "Web 服务",
        "uvicorn": "Web 服务",
        "starlette": "Web 中间件",
        "pydantic": "请求模型",
        "faster-whisper": "本地 ASR",
        "yt-dlp": "下载与元数据",
        "playwright": "浏览器抓取",
        "numpy": "数值处理",
        "pillow": "图像处理",
        "rapidocr-onnxruntime": "画面文字",
        "sherpa-onnx": "说话人分离",
    }

    def test_run_server_binds_loopback_8000_only(self):
        args, kwargs = uvicorn_binding(os.path.join(ROOT, "run_server.py"))

        self.assertEqual(args[0], "app.main:app")
        self.assertEqual(kwargs.get("host"), "127.0.0.1")
        self.assertEqual(kwargs.get("port"), 8000)

    def test_lockfile_keeps_pinned_direct_runtime_dependencies(self):
        path = os.path.join(ROOT, "requirements.lock.txt")
        self.assertTrue(os.path.isfile(path), "requirements.lock.txt 必须随仓库提供")
        locked = locked_distributions(path)
        missing = {name for name in self.REQUIRED_LOCKS
                   if _normalize_dist(name) not in locked}
        self.assertEqual(missing, set(),
                         f"requirements.lock.txt 缺少关键直接运行依赖：{sorted(missing)}")


class OfflineGuardTest(unittest.TestCase):
    """进程级离线守卫：任何测试外呼都必须在联网前失败。

    RED 阶段先断言守卫已安装，守卫缺失时测试立即失败，
    避免验证 RED 的过程中真的访问网络。
    """

    def _package(self):
        import tests as test_package
        self.assertTrue(getattr(test_package, "OFFLINE_GUARD_INSTALLED", False),
                        "tests/__init__.py 必须安装进程级离线守卫")
        self.addCleanup(test_package.reset_blocked_attempts)
        return test_package

    def test_external_connection_fails_before_network(self):
        package = self._package()
        with self.assertRaises(OSError) as caught:
            socket.create_connection(("example.com", 443), timeout=1)
        self.assertIn(package.OFFLINE_ERROR, str(caught.exception))

    def test_connect_connect_ex_and_dns_fail_before_network(self):
        package = self._package()
        with socket.socket() as sock:
            with self.assertRaises(OSError) as caught:
                sock.connect(("example.com", 443))
            self.assertIn(package.OFFLINE_ERROR, str(caught.exception))
            with self.assertRaises(OSError) as caught:
                sock.connect_ex(("8.8.8.8", 53))
            self.assertIn(package.OFFLINE_ERROR, str(caught.exception))
        with self.assertRaises(socket.gaierror) as caught:
            socket.getaddrinfo("example.com", 443)
        self.assertIn(package.OFFLINE_ERROR, str(caught.exception))
        with self.assertRaises(socket.gaierror) as caught:
            socket.gethostbyname("example.com")
        self.assertIn(package.OFFLINE_ERROR, str(caught.exception))

    def test_loopback_hosts_stay_allowed(self):
        package = self._package()
        for host in ("127.0.0.1", "localhost", "::1", "[::1]"):
            self.assertTrue(package.is_allowed_host(host), host)
        for host in ("example.com", "10.0.0.1", "192.168.1.1", None):
            self.assertFalse(package.is_allowed_host(host), host)


if __name__ == "__main__":
    unittest.main()
