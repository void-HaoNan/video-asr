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


class CaptureReadinessTest(unittest.TestCase):
    """等待循环只在目标作品有播放证据时结束，不能被推荐流/首页 src 提前放行。"""

    TARGET = "https://www.douyin.com/video/741234567890"
    OTHER = "https://www.douyin.com/video/749999999999"
    TARGET_ID = "741234567890"

    def test_other_video_hit_does_not_finish_wait(self):
        hits = [{"url": "https://v3.douyinvod.com/other", "page_url": self.OTHER}]
        self.assertFalse(douyin_grab.capture_ready(hits, None, self.TARGET, self.TARGET_ID))

    def test_homepage_hit_does_not_finish_wait(self):
        hits = [{"url": "https://v3.douyinvod.com/home", "page_url": "https://www.douyin.com/"}]
        self.assertFalse(douyin_grab.capture_ready(
            hits, None, "https://www.douyin.com/", self.TARGET_ID))

    def test_target_bound_hit_finishes_wait(self):
        hits = [{"url": "https://v3.douyinvod.com/target", "page_url": self.TARGET}]
        self.assertTrue(douyin_grab.capture_ready(hits, None, self.TARGET, self.TARGET_ID))

    def test_downloadable_src_on_target_page_finishes_wait(self):
        self.assertTrue(douyin_grab.capture_ready(
            [], "https://v3.douyinvod.com/player.mp4", self.TARGET, self.TARGET_ID))

    def test_blob_src_alone_does_not_finish_wait(self):
        """blob: 只能在页面内播放，不能下载；没有命中时结束等待会得到空流。"""
        self.assertFalse(douyin_grab.capture_ready(
            [], "blob:https://www.douyin.com/abc", self.TARGET, self.TARGET_ID))

    def test_blob_src_is_not_a_downloadable_product(self):
        self.assertFalse(douyin_grab._downloadable_src(
            "blob:https://www.douyin.com/abc"))
        self.assertTrue(douyin_grab._downloadable_src(
            "https://v3.douyinvod.com/player.mp4"))

    def test_src_on_other_page_does_not_finish_wait(self):
        self.assertFalse(douyin_grab.capture_ready(
            [], "https://v3.douyinvod.com/player.mp4", self.OTHER, self.TARGET_ID))

    def test_invalid_src_does_not_finish_wait(self):
        self.assertFalse(douyin_grab.capture_ready(
            [], "about:blank", self.TARGET, self.TARGET_ID))


class TargetResolutionTest(unittest.TestCase):
    """用户输入的作品 id 优先于浏览器落地 URL；重定向到别的作品必须失败。"""

    TARGET = "https://www.douyin.com/video/741234567890"
    OTHER = "https://www.douyin.com/video/749999999999"
    SHORT = "https://v.douyin.com/short/"

    def test_input_id_is_kept_when_final_url_is_the_same_work(self):
        self.assertEqual(
            douyin_grab.resolve_target_video_id(
                self.TARGET, "https://www.douyin.com/video/741234567890?foo=1"),
            "741234567890")

    def test_redirect_to_another_work_fails(self):
        with self.assertRaises(douyin_grab.TargetMismatch):
            douyin_grab.resolve_target_video_id(self.TARGET, self.OTHER)

    def test_recorded_id_conflicting_with_input_fails(self):
        with self.assertRaises(douyin_grab.TargetMismatch):
            douyin_grab.resolve_target_video_id(self.TARGET, self.TARGET, "749999999999")

    def test_short_link_uses_final_page_id(self):
        self.assertEqual(
            douyin_grab.resolve_target_video_id(self.SHORT, self.TARGET), "741234567890")

    def test_short_link_does_not_rebind_after_landing(self):
        with self.assertRaises(douyin_grab.TargetMismatch):
            douyin_grab.resolve_target_video_id(self.SHORT, self.OTHER, "741234567890")

    def test_media_urls_reject_rebound_work(self):
        data = {"input": self.TARGET, "final_url": self.OTHER,
                "target_video_id": "749999999999",
                "hits": [{"url": "https://v3.douyinvod.com/other",
                          "page_url": self.OTHER}]}
        with self.assertRaises(douyin_grab.TargetMismatch):
            douyin_grab.target_media_urls(data, self.TARGET)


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


class TargetBindingTest(unittest.TestCase):
    """媒体请求必须绑定到用户目标视频，不能混入首页/推荐/广告流。"""

    TARGET = "https://www.douyin.com/video/741234567890"
    OTHER = "https://www.douyin.com/video/749999999999"

    def _data(self, hits, **extra):
        payload = {"input": self.TARGET, "final_url": self.TARGET,
                   "target_video_id": "741234567890", "hits": hits}
        payload.update(extra)
        return payload

    def test_video_id_is_extracted_from_video_and_modal_urls(self):
        self.assertEqual(douyin_grab.video_id(self.TARGET), "741234567890")
        self.assertEqual(douyin_grab.video_id("https://www.douyin.com/?modal_id=123456789"), "123456789")
        self.assertEqual(douyin_grab.video_id("https://v.douyin.com/short/"), "")

    def test_homepage_and_other_video_hits_are_excluded(self):
        data = self._data([
            {"url": "https://v3.douyinvod.com/target-video", "page_url": self.TARGET},
            {"url": "https://v3.douyinvod.com/target-audio", "page_url": self.TARGET},
            {"url": "https://v3.douyinvod.com/home-video", "page_url": "https://www.douyin.com/"},
            {"url": "https://v3.douyinvod.com/other-audio", "page_url": self.OTHER},
            {"url": "https://example.com/not-media", "page_url": self.TARGET},
        ])
        self.assertEqual(douyin_grab.target_media_urls(data), [
            "https://v3.douyinvod.com/target-video",
            "https://v3.douyinvod.com/target-audio",
        ])

    def test_hits_without_page_binding_are_not_trusted(self):
        data = self._data([{"url": "https://v3.douyinvod.com/unbound"}])
        self.assertEqual(douyin_grab.target_media_urls(data), [])

    def test_target_id_falls_back_to_url_when_json_has_none(self):
        data = {"input": self.TARGET, "target_video_id": "", "hits": [
            {"url": "https://v3.douyinvod.com/v", "page_video_id": "741234567890"},
            {"url": "https://v3.douyinvod.com/other", "page_video_id": "749999999999"},
        ]}
        self.assertEqual(douyin_grab.target_media_urls(data, self.TARGET),
                         ["https://v3.douyinvod.com/v"])

    def test_duplicate_hits_collapse(self):
        data = self._data([
            {"url": "https://v3.douyinvod.com/v", "page_url": self.TARGET},
            {"url": "https://v3.douyinvod.com/v", "page_url": self.TARGET},
        ])
        self.assertEqual(douyin_grab.target_media_urls(data), ["https://v3.douyinvod.com/v"])


if __name__ == "__main__":
    unittest.main()
