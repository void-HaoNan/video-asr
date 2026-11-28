# -*- coding: utf-8 -*-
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
import pipeline


class OcrStatusTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-ocr-status-")
        self.addCleanup(self.temp.cleanup)
        self.old_db = db.DB_PATH
        self.old_base = pipeline.BASE
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        pipeline.BASE = self.temp.name
        self.addCleanup(self._restore)
        db.init()
        self.vid = db.create_video("local://ocr-status", "local")
        workdir = os.path.join(self.temp.name, "work", self.vid)
        os.makedirs(workdir, exist_ok=True)
        video = os.path.join(workdir, "source.mp4")
        with open(video, "wb") as file:
            file.write(b"fake")
        db.update(self.vid, video_path=video, workdir=workdir)
        self.cfg = {"download": {}, "paths": {"models": self.temp.name},
                    "ocr": {"enabled": True}, "diarization": {"enabled": False}}

    def _restore(self):
        events.forget(self.vid)
        db.DB_PATH = self.old_db
        pipeline.BASE = self.old_base

    def _run(self, ocr_result=None, ocr_error=None, enabled=True):
        self.cfg["ocr"]["enabled"] = enabled
        ocr_patch = mock.patch.object(pipeline.ocr_frames, "run_ocr",
                                      side_effect=ocr_error) if ocr_error else mock.patch.object(
            pipeline.ocr_frames, "run_ocr", return_value=ocr_result)
        with mock.patch.object(pipeline, "load_config", return_value=self.cfg), \
                mock.patch.object(pipeline, "probe_duration", return_value=60.0), \
                mock.patch.object(pipeline.metadata, "cover_from_video", return_value=None), \
                mock.patch.object(pipeline, "extract_audio", return_value="audio.wav"), \
                mock.patch.object(pipeline.asr_config, "resolve", return_value={"backend": "local"}), \
                mock.patch.object(pipeline.asr_config, "effective_backend", return_value="local"), \
                mock.patch.object(pipeline, "transcribe", return_value={
                    "backend": "local", "segments": [{"start": 0.0, "end": 1.0, "text": "hello"}],
                    "fallback_from": "doubao", "fallback_reason": "cloud timeout"
                }), ocr_patch, mock.patch.object(pipeline.threading, "Thread"):
            pipeline.process(self.vid)
        return db.get(self.vid), events.recent(self.vid)

    def test_partial_status_keeps_fallback_warning_separate(self):
        row, emitted = self._run({"status": "partial", "blocks": [], "error": "1 帧失败"})
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["ocr_status"], "partial")
        self.assertEqual(row["ocr_error"], "1 帧失败")
        self.assertIn("cloud timeout", row["error"])
        statuses = [e["status"] for e in emitted if e.get("type") == "ocr_status"]
        self.assertEqual(statuses, ["running", "partial"])

    def test_ocr_exception_degrades_task_and_records_reason(self):
        row, emitted = self._run(ocr_error=RuntimeError("OCR exploded"))
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["ocr_status"], "failed")
        self.assertIn("OCR exploded", row["ocr_error"])
        self.assertIn("cloud timeout", row["error"])

    def test_disabled_ocr_is_explicitly_skipped(self):
        row, emitted = self._run(enabled=False)
        self.assertEqual(row["ocr_status"], "skipped")
        self.assertIsNone(row["ocr_error"])
        self.assertEqual([e["status"] for e in emitted if e.get("type") == "ocr_status"],
                         ["skipped"])


if __name__ == "__main__":
    unittest.main()
