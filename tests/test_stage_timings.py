# -*- coding: utf-8 -*-
import contextlib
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
import events
import main
import pipeline


class StageTimingMigrationTest(unittest.TestCase):
    def test_old_videos_table_gets_observability_columns(self):
        with tempfile.TemporaryDirectory(prefix="video-asr-timing-migration-") as temp:
            db_path = os.path.join(temp, "app.db")
            old_path = db.DB_PATH
            self.addCleanup(setattr, db, "DB_PATH", old_path)
            db.DB_PATH = db_path
            os.makedirs(os.path.dirname(db_path), exist_ok=True)
            import sqlite3
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.execute("CREATE TABLE videos(id TEXT PRIMARY KEY, source TEXT, status TEXT, created_at TEXT)")
                conn.commit()
            db.init()
            with db.conn() as conn:
                cols = {row["name"] for row in conn.execute("PRAGMA table_info(videos)")}
            self.assertTrue({"stage_timings", "ocr_status", "ocr_error"} <= cols)


class StageTimingPipelineTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-timing-")
        self.addCleanup(self.temp.cleanup)
        self.old_db = db.DB_PATH
        self.old_base = pipeline.BASE
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        pipeline.BASE = self.temp.name
        self.addCleanup(self._restore)
        db.init()
        self.vid = db.create_video("local://timing", "local")
        self.workdir = os.path.join(self.temp.name, "work", self.vid)
        os.makedirs(self.workdir, exist_ok=True)
        self.video = os.path.join(self.workdir, "source.mp4")
        with open(self.video, "wb") as file:
            file.write(b"fake")
        db.update(self.vid, video_path=self.video, workdir=self.workdir)
        self.cfg = {
            "download": {},
            "paths": {"models": self.temp.name},
            "ocr": {"enabled": True},
            "diarization": {"enabled": False},
        }

    def _restore(self):
        events.forget(self.vid)
        db.DB_PATH = self.old_db
        pipeline.BASE = self.old_base

    def test_pipeline_records_all_stages_and_api_returns_objects(self):
        with mock.patch.object(pipeline, "load_config", return_value=self.cfg), \
                mock.patch.object(pipeline, "probe_streams", return_value=[{"codec_type": "audio"}]), \
                mock.patch.object(pipeline, "probe_duration", return_value=60.0), \
                mock.patch.object(pipeline.metadata, "cover_from_video", return_value=None), \
                mock.patch.object(pipeline.ocr_frames, "sample_changed_frames",
                                  return_value=([], 5.0, 60.0)), \
                mock.patch.object(pipeline, "extract_audio", return_value="audio.wav"), \
                mock.patch.object(pipeline.asr_config, "resolve", return_value={"backend": "local"}), \
                mock.patch.object(pipeline, "transcribe", return_value={
                    "backend": "local", "segments": [{"start": 0.0, "end": 1.0, "text": "hello"}]
                }), \
                mock.patch.object(pipeline.ocr_frames, "run_ocr", return_value={
                    "status": "ok", "blocks": [], "error": None
                }), \
                mock.patch.object(pipeline, "_auto_summary"):
            pipeline.process(self.vid)

        row = db.get(self.vid)
        self.assertEqual(row["status"], "done")
        timings = json.loads(row["stage_timings"])
        self.assertEqual(set(timings), {"download", "extract_audio", "asr", "diarize",
                                        "frames", "ocr", "vision", "finalize"})
        self.assertTrue(all(isinstance(value, int) and value >= 0 for value in timings.values()))
        listed = db.list_videos()[0]
        self.assertEqual(listed["stage_timings"], timings)
        detail = main.timeline(self.vid)["video"]
        self.assertEqual(detail["stage_timings"], timings)


class DiarizationDefaultTest(StageTimingPipelineTest):
    def test_missing_diarization_config_never_constructs_engine(self):
        self.cfg.pop("diarization")
        with mock.patch.object(pipeline, "load_config", return_value=self.cfg), \
                mock.patch.object(pipeline, "probe_streams", return_value=[{"codec_type": "audio"}]), \
                mock.patch.object(pipeline, "probe_duration", return_value=60.0), \
                mock.patch.object(pipeline.metadata, "cover_from_video", return_value=None), \
                mock.patch.object(pipeline.ocr_frames, "sample_changed_frames",
                                  return_value=([], 5.0, 60.0)), \
                mock.patch.object(pipeline, "extract_audio", return_value="audio.wav"), \
                mock.patch.object(pipeline.asr_config, "resolve", return_value={"backend": "local"}), \
                mock.patch.object(pipeline, "transcribe", return_value={
                    "backend": "local", "segments": [{"start": 0.0, "end": 1.0, "text": "hello"}]
                }), \
                mock.patch.object(pipeline.ocr_frames, "run_ocr", return_value={
                    "status": "ok", "blocks": [], "error": None
                }), mock.patch.object(pipeline, "_auto_summary"), \
                mock.patch.object(pipeline, "Diarizer") as diarizer:
            pipeline.process(self.vid)
        diarizer.assert_not_called()
        row = db.get(self.vid)
        self.assertEqual(row["status"], "done")
        self.assertIsNone(row["error"])

    def test_example_config_disables_diarization(self):
        with open(os.path.join(ROOT, "config.example.json"), encoding="utf-8") as file:
            example = json.load(file)
        self.assertFalse(example["diarization"]["enabled"])


if __name__ == "__main__":
    unittest.main()
