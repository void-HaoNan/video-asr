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

import asr_backends
import db
import main


class SettingsDraftTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-settings-draft-")
        self.addCleanup(self.temp.cleanup)
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "app.db")
        self.addCleanup(setattr, db, "DB_PATH", self.old_path)
        db.init()

    def test_summary_test_uses_draft_without_persisting(self):
        db.save_settings({"model": "saved-model"})
        values = {"provider": "openai", "model": "draft-model",
                  "api_base": "https://api.example.com/v1"}
        with mock.patch.object(main.llm_summary, "_call_llm",
                               return_value=("可用", "draft-model", "openai")) as call:
            result = main.test_settings(main.SettingsReq(values=values))
        self.assertTrue(result["ok"])
        self.assertEqual(call.call_args.kwargs["config"], values)
        self.assertEqual(db.get_setting("model"), "saved-model")

    def test_asr_test_uses_draft_without_persisting(self):
        values = {"asr_backend": "doubao", "asr_doubao_key": "draft-key",
                  "asr_doubao_boosting_id": "draft-table", "asr_doubao_correct_id": ""}
        with mock.patch.object(main.pipeline, "load_config", return_value={"asr": {}}), \
                mock.patch.object(asr_backends, "doubao_submit_probe") as probe:
            result = main.test_asr(main.SettingsReq(values=values))
        self.assertTrue(result["ok"], result)
        self.assertEqual(probe.call_args.args[1]["api_key"], "draft-key")
        self.assertFalse(db.has_setting("asr_doubao_key"))


if __name__ == "__main__":
    unittest.main()
