# -*- coding: utf-8 -*-
"""step44 设置页重构回归：开关废止、固定自动回退、自动总结无条件触发。"""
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

import asr_backends
import asr_config
import db


class RetiredSettingsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-step44-")
        self.addCleanup(self.temp.cleanup)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        self.addCleanup(self._restore)
        db.init()

    def _restore(self):
        db.DB_PATH = self.old_db_path

    def test_default_settings_have_no_retired_keys(self):
        for key in db.RETIRED_SETTING_KEYS:
            self.assertNotIn(key, db.DEFAULT_SETTINGS)

    def test_old_db_migration_deletes_retired_keys(self):
        # 模拟老库：save_settings 只接受 DEFAULT_SETTINGS，会静默丢弃废止键，
        # 因此必须用原始 SQL 真正写库，否则测试前置为空、迁移逻辑从未被覆盖
        retired = tuple(db.RETIRED_SETTING_KEYS)
        self.assertTrue(retired, "废止键清单不能为空")
        with db.conn() as c:
            c.executemany(
                "INSERT INTO settings(key,value,updated_at) VALUES(?,?,?)",
                [(key, json.dumps(False), db.now()) for key in retired])
            c.execute("INSERT INTO settings(key,value,updated_at) VALUES(?,?,?)",
                      ("asr_backend", json.dumps("doubao"), db.now()))
            seeded = {r["key"] for r in c.execute("SELECT key FROM settings")}
        self.assertTrue(set(retired) <= seeded, "前置：废止键必须真的落库")

        for attempt in range(2):            # 迁移幂等：重复 init 结果一致
            db.init()
            with db.conn() as c:
                keys = {r["key"] for r in c.execute("SELECT key FROM settings")}
            self.assertFalse(keys & set(retired),
                             f"第 {attempt + 1} 次 init 后废止键仍留在库中")
            self.assertIn("asr_backend", keys, "迁移只删废止键，不得误删有效设置")

        s = db.get_settings()
        for key in retired:
            self.assertNotIn(key, s)

    def test_asr_setting_map_drops_switch_keys(self):
        self.assertNotIn("asr_fallback", asr_config._SETTING_MAP)
        self.assertNotIn("asr_cloud_enabled", asr_config._SETTING_MAP)

    def test_auto_summary_is_unconditional(self):
        with open(os.path.join(ROOT, "app", "pipeline.py"), encoding="utf-8") as file:
            source = file.read()
        self.assertNotIn("auto_summarize", source)     # 废止开关不再被读取
        self.assertNotIn("if auto:", source)           # 完成后无条件触发


class ForcedFallbackTest(unittest.TestCase):
    def test_doubao_failure_always_falls_back_to_local(self):
        local_result = {"backend": "local", "segments": [{"start": 0.0, "end": 1.0, "text": "本地"}]}
        with mock.patch.object(asr_backends, "transcribe_doubao",
                               side_effect=asr_backends.ASRError("豆包鉴权失败")), \
             mock.patch.object(asr_backends, "transcribe_local", return_value=local_result) as m_local:
            # 不传 allow_fallback（该配置已废止）：仍必须自动回退
            result = asr_backends.transcribe(
                "dummy.wav", {"backend": "doubao", "doubao": {"api_key": "k"}}, "models")
        self.assertEqual(result["backend"], "local")
        self.assertEqual(result["fallback_from"], "doubao")
        self.assertIn("豆包鉴权失败", result["fallback_reason"])
        m_local.assert_called_once()

    def test_local_failure_raises_without_fallback(self):
        with mock.patch.object(asr_backends, "transcribe_local",
                               side_effect=asr_backends.ASRError("模型缺失")):
            with self.assertRaises(asr_backends.ASRError):
                asr_backends.transcribe("dummy.wav", {"backend": "local", "local": {}}, "models")

    def test_resolve_ignores_retired_switch(self):
        with mock.patch.object(asr_config.db, "has_setting", return_value=False), \
             mock.patch.object(asr_config.db, "get_setting") as m_get:
            resolved = asr_config.resolve(
                {"asr": {"backend": "doubao", "cloud_enabled": False}})
        self.assertEqual(resolved["backend"], "doubao")
        m_get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
