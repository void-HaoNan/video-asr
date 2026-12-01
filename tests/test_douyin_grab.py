# -*- coding: utf-8 -*-
"""抖音抓取入口的离线纯函数契约：不启动 Edge、不联网。"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import douyin_grab


class CookiePathTest(unittest.TestCase):
    def test_cli_path_wins(self):
        self.assertEqual(douyin_grab.resolve_cookie_path("/tmp/cookies.json"), "/tmp/cookies.json")

    def test_env_path_is_used_when_cli_is_empty(self):
        with mock.patch.dict(os.environ, {"DOUYIN_COOKIE_JSON": "/env/cookies.json"}):
            self.assertEqual(douyin_grab.resolve_cookie_path(), "/env/cookies.json")

    def test_default_path_is_inside_project(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            path = douyin_grab.resolve_cookie_path()
        self.assertTrue(path.endswith(os.path.join("cookies", "douyin.json")))
        self.assertTrue(path.startswith(douyin_grab.BASE))


class LoadCookiesTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-douyin-")
        self.addCleanup(self.temp.cleanup)
        self.path = os.path.join(self.temp.name, "cookies.json")

    def _write(self, payload):
        with open(self.path, "w", encoding="utf-8") as file:
            json.dump(payload, file, ensure_ascii=False)

    def test_only_douyin_cookies_are_loaded(self):
        self._write({"cookies": [
            {"domain": ".douyin.com", "name": "sessionid", "value": "v",
             "path": "/", "secure": True, "httpOnly": True,
             "sameSite": "no_restriction", "expirationDate": 1900000000},
            {"domain": ".example.com", "name": "other", "value": "x"},
        ]})
        with mock.patch.object(douyin_grab, "COOKIE_JSON", self.path):
            rows = douyin_grab.load_cookies()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "sessionid")
        self.assertEqual(rows[0]["domain"], ".douyin.com")
        self.assertEqual(rows[0]["sameSite"], "None")
        self.assertEqual(rows[0]["expires"], 1900000000.0)

    def test_missing_cookie_file_returns_empty(self):
        with mock.patch.object(douyin_grab, "COOKIE_JSON", self.path):
            self.assertEqual(douyin_grab.load_cookies(), [])


if __name__ == "__main__":
    unittest.main()
