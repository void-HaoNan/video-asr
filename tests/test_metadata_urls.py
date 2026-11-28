# -*- coding: utf-8 -*-
"""metadata 纯函数回归：平台识别、链接规范化、分享文案 URL 截断。

全部离线，不调用 yt-dlp、不联网、不读写生产数据库。
"""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import metadata


class DetectPlatformTest(unittest.TestCase):
    CASES = (
        ("douyin", "https://www.douyin.com/video/7345678901234567890"),
        ("douyin", "https://v.douyin.com/iRNBho6/"),
        ("douyin", "https://www.iesdouyin.com/share/video/7300000000000000000/"),
        ("douyin", "https://m.douyin.com/share/video/1"),
        ("bilibili", "https://www.bilibili.com/video/BV1xx411c7mD"),
        ("bilibili", "https://b23.tv/AbCdEf"),
        ("bilibili", "https://bili2233.cn/AbCdEf"),
        ("youtube", "https://youtu.be/AbCdEf"),
        ("youtube", "https://www.youtube-nocookie.com/embed/AbCdEf"),
        ("generic", "https://example.com/?u=douyin.com"),
        ("generic", "https://example.com/?next=https%3A%2F%2Fb23.tv%2FAbCdEf"),
        ("generic", "https://example.com/#douyin.com"),
        ("generic", "https://douyin.com.evil.example/video/1"),
        ("generic", "https://notdouyin.com/video/1"),
        ("generic", "https://notb23.tv/AbCdEf"),
    )

    def test_platform_uses_hostname_only(self):
        for expected, url in self.CASES:
            with self.subTest(url=url):
                self.assertEqual(metadata.detect_platform(url), expected)

    def test_existing_local_file_is_local(self):
        self.assertEqual(metadata.detect_platform(__file__), "local")


class NormalizeUrlTest(unittest.TestCase):
    CASES = (
        (
            "douyin v short strips tracking",
            "https://v.douyin.com/iRNBho6/?utm_source=copy&share_source=copy_web",
            "https://v.douyin.com/iRNBho6",
        ),
        (
            "douyin v short keeps original host",
            "https://v.douyin.com/iRNBho6/",
            "https://v.douyin.com/iRNBho6",
        ),
        (
            "douyin modal_id regression",
            "https://www.douyin.com/jingxuan?modal_id=7345678901234567890&utm_source=copy",
            "https://www.douyin.com/video/7345678901234567890",
        ),
        (
            "douyin iesdouyin share regression",
            "https://www.iesdouyin.com/share/video/7300000000000000000/?region=CN",
            "https://www.douyin.com/video/7300000000000000000",
        ),
        (
            "bilibili BV keeps p and t only",
            "https://www.bilibili.com/video/BV1xx411c7mD?p=3&t=42&spm_id_from=333.999.0.0&vd_source=abc",
            "https://www.bilibili.com/video/BV1xx411c7mD?p=3&t=42",
        ),
        (
            "bilibili av keeps p and t only",
            "https://www.bilibili.com/video/av170001?p=3&t=42&share_source=copy_web",
            "https://www.bilibili.com/video/av170001?p=3&t=42",
        ),
        (
            "bilibili BV without params stays clean",
            "https://www.bilibili.com/video/BV1xx411c7mD?spm_id_from=333.999.0.0",
            "https://www.bilibili.com/video/BV1xx411c7mD",
        ),
        (
            "b23 short keeps host and path",
            "https://b23.tv/AbCdEf?share_source=copy_web&spm_id_from=333.999",
            "https://b23.tv/AbCdEf",
        ),
        (
            "host suffix trap is not douyin",
            "https://douyin.com.evil.example/watch?modal_id=1",
            "https://douyin.com.evil.example/watch?modal_id=1",
        ),
    )

    def test_normalize_table(self):
        for label, raw, expected in self.CASES:
            with self.subTest(label):
                self.assertEqual(metadata.normalize_url(raw), expected)


class CleanTitleTest(unittest.TestCase):
    def test_title_keeps_copy_link_phrase(self):
        self.assertEqual(
            metadata.clean_title("手机如何复制链接到剪贴板"),
            "手机如何复制链接到剪贴板",
        )

    def test_share_title_keeps_copy_link_phrase(self):
        share = metadata.clean_share_text(
            "手机如何复制链接到剪贴板 https://example.com/watch?v=1"
        )
        self.assertEqual(share["title"], "手机如何复制链接到剪贴板")


class CleanShareTextTest(unittest.TestCase):
    def test_url_stops_at_first_cjk_character(self):
        cases = (
            ("https://v.douyin.com/iRNBho6/复制此链接", "https://v.douyin.com/iRNBho6/"),
            ("分享 https://example.com/watch?v=1标题在此", "https://example.com/watch?v=1"),
            ("https://b23.tv/AbCdEf复制此链接，打开抖音", "https://b23.tv/AbCdEf"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(metadata.clean_share_text(raw)["url"], expected)

    def test_title_after_glued_url_is_extracted(self):
        share = metadata.clean_share_text("https://example.com/watch?v=1标题在此")
        self.assertEqual(share["url"], "https://example.com/watch?v=1")
        self.assertEqual(share["title"], "标题在此")

    def test_share_noise_tail_not_in_title(self):
        share = metadata.clean_share_text(
            "看看这个视频 https://v.douyin.com/iRNBho6/复制此链接，打开抖音"
        )
        self.assertEqual(share["url"], "https://v.douyin.com/iRNBho6/")
        self.assertEqual(share["title"], "看看这个视频")


if __name__ == "__main__":
    unittest.main()
