# -*- coding: utf-8 -*-
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
import db
import pipeline


class DiarizationSettingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-diar-setting-")
        self.addCleanup(self.temp.cleanup)
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "app.db")
        self.addCleanup(setattr, db, "DB_PATH", self.old_path)
        db.init()

    def test_setting_defaults_off_and_explicitly_overrides_config(self):
        cfg_off = {"diarization": {"enabled": False}}
        cfg_on = {"diarization": {"enabled": True}}
        self.assertFalse(pipeline._diarization_enabled(cfg_off))
        self.assertTrue(pipeline._diarization_enabled(cfg_on))
        db.save_settings({"diarization_enabled": False})
        self.assertFalse(pipeline._diarization_enabled(cfg_on))
        db.save_settings({"diarization_enabled": True})
        self.assertTrue(pipeline._diarization_enabled(cfg_off))

    def test_diarization_is_boolean_setting(self):
        self.assertIn("diarization_enabled", db.DEFAULT_SETTINGS)
        self.assertIn("diarization_enabled", __import__("main").BOOL_SETTING_KEYS)


if __name__ == "__main__":
    unittest.main()
