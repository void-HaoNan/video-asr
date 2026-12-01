# -*- coding: utf-8 -*-
import contextlib
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import db
import main
import pipeline

OPTION_KEYS = ("asr_enabled", "ocr_enabled", "vision_enabled", "diarization_enabled")


class TaskOptionsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-task-options-")
        self.addCleanup(self.temp.cleanup)
        self.old_db = db.DB_PATH
        self.old_base = main.BASE
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        main.BASE = self.temp.name
        self.addCleanup(self._restore)
        db.init()
        self.video = os.path.join(self.temp.name, "lesson.mp4")
        with open(self.video, "wb") as file:
            file.write(b"fake video")

    def _restore(self):
        db.DB_PATH = self.old_db
        main.BASE = self.old_base

    def _create(self, **options):
        with mock.patch.object(main.worker, "submit"), \
                mock.patch.object(main.metadata, "download_thumbnail", return_value=None):
            return main.create(main.CreateReq(url=self.video, **options))

    def _reprocess(self, vid, **payload):
        with mock.patch.object(main.worker, "submit"):
            main.reprocess(vid, main.ReprocessReq(**payload))
        return db.get(vid)

    def _options(self, row):
        return tuple(row[key] for key in OPTION_KEYS)

    def test_create_accepts_legacy_options_without_local_override(self):
        created = self._create(asr_enabled=False, ocr_enabled=True,
                               vision_enabled=False, diarization_enabled=False)
        row = db.get(created["id"])
        self.assertEqual(self._options(row), (None, None, None, None))
        self.assertEqual(row["options_customized"], 0)
        # 创建请求的旧字段只做合法性校验，不写全局设置；新任务运行时读取最新全局。
        self.assertTrue(db.get_setting("asr_enabled"))
        self.assertTrue(db.get_setting("ocr_enabled"))
        self.assertFalse(db.get_setting("vision_enabled"))
        self.assertFalse(db.get_setting("diarization_enabled"))
        self.assertEqual(db.get_setting("task_preset"), "asr_ocr")

    def test_all_processing_modes_disabled_is_rejected(self):
        with self.assertRaises(main.HTTPException) as caught:
            self._create(asr_enabled=False, ocr_enabled=False,
                         vision_enabled=False, diarization_enabled=False)
        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(db.list_videos(), [])

    def test_diarization_requires_asr(self):
        with self.assertRaises(main.HTTPException) as caught:
            self._create(asr_enabled=False, ocr_enabled=True,
                         vision_enabled=False, diarization_enabled=True)
        self.assertEqual(caught.exception.status_code, 400)

    def test_reused_video_keeps_custom_options(self):
        created = self._create()
        vid = created["id"]
        db.update(vid, status="done")
        self._reprocess(vid, asr_enabled=False, ocr_enabled=True,
                        vision_enabled=False, diarization_enabled=False)
        reused = self._create(asr_enabled=True, ocr_enabled=False,
                              vision_enabled=True, diarization_enabled=True)
        self.assertTrue(reused["reused"])
        row = db.get(vid)
        self.assertEqual(self._options(row), (0, 1, 0, 0))
        self.assertEqual(row["options_customized"], 1)

    def test_existing_douyin_title_is_cleaned_in_list_and_detail(self):
        created = self._create()
        vid = created["id"]
        db.update(vid, platform="douyin",
                  title="4.64 P 03/13 ·2pm Bgo:/ 一个视频讲清AI产品经理的本质")
        listed = main.list_videos()["items"][0]
        self.assertEqual(listed["title"], "一个视频讲清AI产品经理的本质")
        self.assertEqual(main.timeline(vid)["video"]["title"], "一个视频讲清AI产品经理的本质")

    def test_failed_staging_rolls_back_reprocess_option_overrides(self):
        vid = db.create_video("local://staging-fail-" + self.id(), "local")
        db.update(vid, status="done", force=0, options_customized=0,
                  asr_backend_override=None, skip_download=0, progress=100,
                  error=None)

        with mock.patch.object(db, "backup_results", side_effect=RuntimeError("模拟备份失败")), \
                mock.patch.object(main.worker, "submit") as submit:
            with self.assertRaises(RuntimeError):
                main.reprocess(vid, main.ReprocessReq())

        submit.assert_not_called()
        row = db.get(vid)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["force"], 0)
        self.assertEqual(row["options_customized"], 0,
                         "失败的重处理不能把任务永久标成已自定义")
        self.assertIsNone(row["asr_backend_override"])
        self.assertEqual(row["skip_download"], 0)
        self.assertEqual(row["progress"], 100)

    def test_reprocess_applies_explicit_options_and_marks_custom(self):
        created = self._create()
        vid = created["id"]
        db.update(vid, status="done")
        row = self._reprocess(vid, asr_enabled=False, ocr_enabled=True,
                              vision_enabled=True, diarization_enabled=False)
        self.assertEqual(self._options(row), (0, 1, 1, 0))
        self.assertEqual(row["options_customized"], 1)

    def test_reprocess_without_options_pins_latest_global(self):
        created = self._create()
        vid = created["id"]
        db.update(vid, status="done")
        db.save_settings({"asr_enabled": False, "ocr_enabled": True,
                          "vision_enabled": True, "diarization_enabled": False})
        row = self._reprocess(vid)
        self.assertEqual(self._options(row), (0, 1, 1, 0))
        self.assertEqual(row["options_customized"], 1)

    def test_reprocess_keeps_existing_custom_options(self):
        vid = self._create()["id"]
        db.update(vid, status="done")
        self._reprocess(vid, asr_enabled=False, ocr_enabled=True,
                        vision_enabled=False, diarization_enabled=False)
        db.update(vid, status="done")
        row = self._reprocess(vid)
        self.assertEqual(self._options(row), (0, 1, 0, 0))
        self.assertEqual(row["options_customized"], 1)

    def test_force_rebuild_clears_local_options(self):
        vid = self._create()["id"]
        db.update(vid, status="done")
        self._reprocess(vid, asr_enabled=False, ocr_enabled=True,
                        vision_enabled=False, diarization_enabled=False)
        db.update(vid, status="done")
        self._create(force=True)
        row = db.get(vid)
        self.assertEqual(self._options(row), (None, None, None, None))
        self.assertEqual(row["options_customized"], 0)

    def test_explicit_option_write_marks_task_customized(self):
        vid = self._create()["id"]
        db.update(vid, asr_enabled=0)
        self.assertEqual(db.get(vid)["options_customized"], 1)

    def test_legacy_non_null_options_do_not_override_global(self):
        vid = self._create()["id"]
        with db.conn() as conn:
            conn.execute(
                "UPDATE videos SET asr_enabled=0, ocr_enabled=1, vision_enabled=0, "
                "diarization_enabled=0, options_customized=0 WHERE id=?", (vid,))
        db.save_settings({"asr_enabled": True, "ocr_enabled": False,
                          "vision_enabled": True, "diarization_enabled": False})
        row = db.get(vid)
        self.assertTrue(pipeline._task_option_enabled(row, "asr_enabled", {}))
        self.assertFalse(pipeline._task_option_enabled(row, "ocr_enabled", {}))
        self.assertTrue(pipeline._task_option_enabled(row, "vision_enabled", {}))
        self.assertFalse(pipeline._task_option_enabled(row, "diarization_enabled", {}))

    def test_customized_task_uses_local_options(self):
        vid = self._create()["id"]
        db.update(vid, asr_enabled=0, ocr_enabled=1,
                  vision_enabled=0, diarization_enabled=0)
        db.save_settings({"asr_enabled": True, "ocr_enabled": False,
                          "vision_enabled": True, "diarization_enabled": False})
        row = db.get(vid)
        self.assertFalse(pipeline._task_option_enabled(row, "asr_enabled", {}))
        self.assertTrue(pipeline._task_option_enabled(row, "ocr_enabled", {}))
        self.assertFalse(pipeline._task_option_enabled(row, "vision_enabled", {}))
        self.assertFalse(pipeline._task_option_enabled(row, "diarization_enabled", {}))

    # ---- 重新处理不携带 backend：保留本任务已有引擎，不回退到已改全局 ----
    def _done_task(self, **fields):
        vid = self._create()["id"]
        db.update(vid, status="done", **fields)
        return vid

    def test_reprocess_without_backend_keeps_task_override(self):
        vid = self._done_task(asr_backend_override="doubao")
        db.save_settings({"asr_backend": "local"})
        row = self._reprocess(vid)
        self.assertEqual(row["asr_backend_override"], "doubao")

    def test_reprocess_without_backend_keeps_actual_backend(self):
        vid = self._done_task(backend="doubao")
        db.save_settings({"asr_backend": "local"})
        row = self._reprocess(vid)
        self.assertEqual(row["asr_backend_override"], "doubao")

    def test_task_override_wins_over_actual_backend(self):
        vid = self._done_task(asr_backend_override="local", backend="doubao")
        row = self._reprocess(vid)
        self.assertEqual(row["asr_backend_override"], "local")

    def test_explicit_backend_overrides_existing_task_override(self):
        vid = self._done_task(asr_backend_override="doubao", backend="doubao")
        row = self._reprocess(vid, backend="local")
        self.assertEqual(row["asr_backend_override"], "local")

    def test_reprocess_without_backend_never_bakes_in_global_backend(self):
        vid = self._done_task()
        db.save_settings({"asr_backend": "doubao"})
        row = self._reprocess(vid)
        self.assertIsNone(row["asr_backend_override"])

    def test_reprocess_rejects_unknown_backend(self):
        vid = self._done_task()
        with self.assertRaises(main.HTTPException) as caught:
            self._reprocess(vid, backend="cloud")
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIsNone(db.get(vid)["asr_backend_override"])


class TaskPresetMappingTest(unittest.TestCase):
    def test_fixed_presets_round_trip(self):
        expected = {
            "asr": (True, False, False, False),
            "asr_ocr": (True, True, False, False),
            "ocr_vision": (False, True, True, False),
            "interview": (True, True, False, True),
            "full": (True, True, True, True),
        }
        for key, values in expected.items():
            with self.subTest(key=key):
                options = db.options_for_preset(key)
                self.assertEqual(tuple(options[k] for k in OPTION_KEYS), values)
                self.assertEqual(db.preset_for_options(options), key)
        self.assertEqual(db.preset_for_options({
            "asr_enabled": True, "ocr_enabled": False,
            "vision_enabled": True, "diarization_enabled": False}), "custom")


class SharedPresetDefinitionTest(unittest.TestCase):
    def test_web_and_extension_load_the_same_preset_file(self):
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as file:
            html = file.read()
        with open(os.path.join(ROOT, "extension", "popup.html"), encoding="utf-8") as file:
            popup = file.read()
        self.assertIn('<script src="/presets.js"></script>', html)
        self.assertIn('<script src="presets.js"></script>', popup)
        self.assertLess(html.index('<script src="/presets.js"></script>'),
                        html.index('<script src="app.js"></script>'))
        self.assertTrue(hasattr(main, "presets_js"), "缺少网页共享预设脚本路由")
        response = main.presets_js()
        self.assertEqual(response.media_type, "text/javascript")
        self.assertEqual(os.path.realpath(response.path),
                         os.path.realpath(os.path.join(ROOT, "extension", "presets.js")))

    def test_shared_presets_match_unified_contract(self):
        script = r'''
const assert = require('node:assert/strict');
const presets = require('./extension/presets.js');
assert.deepEqual(Object.keys(presets), ['asr','asr_ocr','ocr_vision','interview','full','custom']);
assert.deepEqual(Object.values(presets).map(p => p.title), ['字幕转写','字幕图文','画面理解','访谈对话','全量分析','自定义']);
assert.deepEqual(presets.asr.options, {asr_enabled:true,ocr_enabled:false,vision_enabled:false,diarization_enabled:false});
assert.deepEqual(presets.asr_ocr.options, {asr_enabled:true,ocr_enabled:true,vision_enabled:false,diarization_enabled:false});
assert.deepEqual(presets.ocr_vision.options, {asr_enabled:false,ocr_enabled:true,vision_enabled:true,diarization_enabled:false});
assert.deepEqual(presets.interview.options, {asr_enabled:true,ocr_enabled:true,vision_enabled:false,diarization_enabled:true});
assert.deepEqual(presets.full.options, {asr_enabled:true,ocr_enabled:true,vision_enabled:true,diarization_enabled:true});
assert.ok(Object.values(presets).every(p => p.options && typeof p.options.asr_enabled === 'boolean'));
'''
        import subprocess
        subprocess.run(["node", "-e", script], cwd=ROOT, check=True)


class TaskOptionsMigrationTest(unittest.TestCase):
    def test_old_videos_table_gets_customization_marker_default_zero(self):
        with tempfile.TemporaryDirectory(prefix="video-asr-options-migration-") as temp:
            old_path = db.DB_PATH
            self.addCleanup(setattr, db, "DB_PATH", old_path)
            db.DB_PATH = os.path.join(temp, "app.db")
            with contextlib.closing(sqlite3.connect(db.DB_PATH)) as conn:
                conn.execute(
                    "CREATE TABLE videos(id TEXT PRIMARY KEY, source TEXT, status TEXT, "
                    "asr_enabled INTEGER, ocr_enabled INTEGER, vision_enabled INTEGER, "
                    "diarization_enabled INTEGER)")
                conn.execute(
                    "INSERT INTO videos(id,source,status,asr_enabled,ocr_enabled,"
                    "vision_enabled,diarization_enabled) VALUES(?,?,?,?,?,?,?)",
                    ("legacy", "local://legacy", "done", 0, 1, 0, 0))
                conn.execute("CREATE TABLE summaries(video_id TEXT PRIMARY KEY, overview TEXT, status TEXT)")
                conn.commit()
            db.init()
            with db.conn() as conn:
                cols = {row["name"] for row in conn.execute("PRAGMA table_info(videos)")}
                legacy = conn.execute(
                    "SELECT asr_enabled, ocr_enabled, options_customized "
                    "FROM videos WHERE id='legacy'").fetchone()
            self.assertTrue({"asr_enabled", "ocr_enabled", "vision_enabled",
                             "diarization_enabled", "options_customized"} <= cols)
            self.assertEqual((legacy["asr_enabled"], legacy["ocr_enabled"],
                              legacy["options_customized"]), (0, 1, 0))
            with db.conn() as conn:
                summary_cols = {row["name"] for row in conn.execute("PRAGMA table_info(summaries)")}
            self.assertIn("started_at", summary_cols)
            self.assertEqual(db.DEFAULT_SETTINGS["task_preset"], "asr_ocr")


if __name__ == "__main__":
    unittest.main()
