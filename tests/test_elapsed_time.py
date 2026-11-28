# -*- coding: utf-8 -*-
"""处理时长（started_at/finished_at）：旧库自动补列迁移与字段读写回归。"""
import os
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import db


class ElapsedTimeTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-elapsed-")
        self.addCleanup(self.temp.cleanup)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        self.addCleanup(self._restore)
        db.init()

    def _restore(self):
        db.DB_PATH = self.old_db_path

    def test_new_db_has_elapsed_columns(self):
        with db.conn() as c:
            cols = {r["name"] for r in c.execute("PRAGMA table_info(videos)")}
        self.assertIn("started_at", cols)
        self.assertIn("finished_at", cols)

    def test_old_db_auto_migrates_without_losing_rows(self):
        # 模拟旧库：建列后删掉两列（SQLite >= 3.35 支持 DROP COLUMN）
        vid = db.create_video("https://example.com/v1", "local")
        with db.conn() as c:
            c.execute("ALTER TABLE videos DROP COLUMN started_at")
            c.execute("ALTER TABLE videos DROP COLUMN finished_at")
        db.init()  # 旧库再初始化：应自动补列且不丢历史行
        with db.conn() as c:
            cols = {r["name"] for r in c.execute("PRAGMA table_info(videos)")}
            row = c.execute("SELECT id, source FROM videos WHERE id=?", (vid,)).fetchone()
        self.assertIn("started_at", cols)
        self.assertIn("finished_at", cols)
        self.assertIsNotNone(row)
        self.assertEqual(row["source"], "https://example.com/v1")

    def test_update_writes_elapsed_fields_and_api_list_includes_them(self):
        vid = db.create_video("https://example.com/v2", "local")
        db.update(vid, started_at="2026-11-28 12:00:00",
                  finished_at="2026-11-28 12:01:23")
        v = db.get(vid)
        self.assertEqual(v["started_at"], "2026-11-28 12:00:00")
        self.assertEqual(v["finished_at"], "2026-11-28 12:01:23")
        items = db.list_videos(10)
        target = next(x for x in items if x["id"] == vid)
        self.assertEqual(target["started_at"], "2026-11-28 12:00:00")
        self.assertEqual(target["finished_at"], "2026-11-28 12:01:23")


if __name__ == "__main__":
    unittest.main()
