# -*- coding: utf-8 -*-
"""创建任务可靠性回归：先零网络规范化查重、并发 UNIQUE(source) 冲突复用。

只使用临时数据库与临时目录；yt-dlp 解析与封面下载全部 mock，不联网、不启动服务。
"""
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import db
import events
import main
import metadata

# 分享文案里带追踪参数：规范化后必须是 CLEAN，才能命中同一 source
CLEAN = "https://www.douyin.com/video/7390000000000000001"
DIRTY = ("7.32 复制打开抖音，看看【示例作者的作品】测试视频标题 "
         f"{CLEAN}?share_token=abc123&share_plat=android&timestamp=1700000000 "
         "复制此链接，打开Dou音搜索，直接观看视频！")


class _CreateTestBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-create-")
        self.addCleanup(self.temp.cleanup)
        self.old_db_path = db.DB_PATH
        self.old_base = main.BASE
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        main.BASE = self.temp.name
        self.vids = []
        self.addCleanup(self._restore)
        db.init()

    def _restore(self):
        for vid in self.vids:
            events.clear(vid)
        db.DB_PATH = self.old_db_path
        main.BASE = self.old_base

    def _seed(self, source=CLEAN, platform="douyin", status="done", title="旧标题"):
        vid = db.create_video(source, platform)
        self.vids.append(vid)
        db.update(vid, title=title, status=status)
        return vid

    @staticmethod
    def _fake_meta(tags=None, thumbnail=""):
        return {"source": CLEAN, "platform": "douyin", "title": "解析出的标题",
                "author": "", "tags": tags or [], "thumbnail_url": thumbnail,
                "duration": 0.0}

    @staticmethod
    def _submit_recorder(sink):
        def submit(vid):
            sink.append(vid)
            return True
        return submit


class ReusedWithoutNetworkTest(_CreateTestBase):
    def test_existing_source_is_reused_without_parsing_or_downloading(self):
        vid = self._seed()

        with mock.patch.object(main.metadata, "parse",
                               side_effect=AssertionError("复用不得调用 metadata.parse")) as parse, \
                mock.patch.object(main.metadata, "download_thumbnail",
                                  side_effect=AssertionError("复用不得下载封面")) as thumb, \
                mock.patch.object(main.worker, "submit") as submit:
            result = main.create(main.CreateReq(url=DIRTY))

        self.assertTrue(result["reused"])
        self.assertEqual(result["id"], vid)
        self.assertEqual(result["title"], "旧标题")
        self.assertEqual(result["platform"], "douyin")
        self.assertEqual(result["status"], "done")
        self.assertIn("已在任务列表", result["message"])
        parse.assert_not_called()
        thumb.assert_not_called()
        submit.assert_not_called()
        self.assertEqual(len(db.list_videos()), 1)

    def test_reused_hit_still_reports_share_text_tags(self):
        vid = self._seed()
        raw = DIRTY + " #测试话题 #另一个话题"

        with mock.patch.object(main.metadata, "parse",
                               side_effect=AssertionError("复用不得调用 metadata.parse")), \
                mock.patch.object(main.worker, "submit"):
            result = main.create(main.CreateReq(url=raw))

        self.assertEqual(result["id"], vid)
        self.assertIn("测试话题", result["tags"])

    def test_reuse_still_rejects_invalid_option_combination(self):
        self._seed()
        with mock.patch.object(main.metadata, "parse",
                               side_effect=AssertionError("复用不得调用 metadata.parse")), \
                mock.patch.object(main.worker, "submit"):
            with self.assertRaises(main.HTTPException) as caught:
                main.create(main.CreateReq(url=DIRTY, asr_enabled=False, ocr_enabled=False,
                                           vision_enabled=False))
        self.assertEqual(caught.exception.status_code, 400)


class NormalizedSourceTest(_CreateTestBase):
    def test_new_task_stores_canonical_source_and_second_call_reuses(self):
        submitted = []
        with mock.patch.object(main.metadata, "parse",
                               return_value=self._fake_meta(tags=["话题"])) as parse, \
                mock.patch.object(main.metadata, "download_thumbnail", return_value=""), \
                mock.patch.object(main.worker, "submit",
                                  side_effect=self._submit_recorder(submitted)):
            first = main.create(main.CreateReq(url=DIRTY))
            self.vids.append(first["id"])
            second = main.create(main.CreateReq(url=CLEAN + "?spm_id_from=333.999"))

        self.assertFalse(first.get("reused", False))
        self.assertEqual(db.get(first["id"])["source"], CLEAN)
        self.assertTrue(second["reused"])
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(submitted, [first["id"]])
        self.assertEqual(parse.call_count, 1)      # 命中复用后不再解析
        self.assertEqual(len(db.list_videos()), 1)

    def test_force_create_rebuilds_the_canonical_row_instead_of_adding_one(self):
        vid = self._seed()
        submitted = []
        with mock.patch.object(main.metadata, "parse", return_value=self._fake_meta()), \
                mock.patch.object(main.metadata, "download_thumbnail", return_value=""), \
                mock.patch.object(main.worker, "submit",
                                  side_effect=self._submit_recorder(submitted)):
            result = main.create(main.CreateReq(url=DIRTY, force=True))

        self.assertEqual(result["id"], vid)
        self.assertFalse(result.get("reused", False))
        self.assertEqual(db.get(vid)["status"], "pending")
        self.assertEqual(submitted, [vid])
        self.assertEqual(len(db.list_videos()), 1)

    def test_force_create_on_running_task_keeps_409_contract(self):
        vid = self._seed(status="processing")
        with mock.patch.object(main.worker, "submit") as submit:
            with self.assertRaises(main.HTTPException) as caught:
                main.create(main.CreateReq(url=CLEAN, force=True))
        self.assertEqual(caught.exception.status_code, 409)
        submit.assert_not_called()
        self.assertEqual(db.get(vid)["status"], "processing")
        self.assertEqual(len(db.list_videos()), 1)


class UniqueSourceCollisionTest(_CreateTestBase):
    def test_insert_collision_after_missed_lookup_returns_reused(self):
        """查重漏掉（并发窗口）后 INSERT 撞 UNIQUE(source)：必须回到复用而不是 500。"""
        vid = self._seed(title="并发对手")
        real_find = db.find_by_source
        calls = []

        def flaky_find(source):
            calls.append(source)
            return None if len(calls) == 1 else real_find(source)

        with mock.patch.object(main.db, "find_by_source", side_effect=flaky_find), \
                mock.patch.object(main.metadata, "parse", return_value=self._fake_meta()), \
                mock.patch.object(main.metadata, "download_thumbnail", return_value=""), \
                mock.patch.object(main.worker, "submit") as submit:
            result = main.create(main.CreateReq(url=CLEAN))

        self.assertTrue(result["reused"])
        self.assertEqual(result["id"], vid)
        self.assertEqual(result["title"], "并发对手")
        submit.assert_not_called()
        self.assertEqual(len(db.list_videos()), 1)
        self.assertGreaterEqual(len(calls), 2)

    def test_force_collision_rebuilds_the_winner_row(self):
        vid = self._seed(title="并发对手")
        real_find = db.find_by_source
        calls = []

        def flaky_find(source):
            calls.append(source)
            return None if len(calls) == 1 else real_find(source)

        submitted = []
        with mock.patch.object(main.db, "find_by_source", side_effect=flaky_find), \
                mock.patch.object(main.metadata, "parse", return_value=self._fake_meta()), \
                mock.patch.object(main.metadata, "download_thumbnail", return_value=""), \
                mock.patch.object(main.worker, "submit",
                                  side_effect=self._submit_recorder(submitted)):
            result = main.create(main.CreateReq(url=CLEAN, force=True))

        self.assertEqual(result["id"], vid)
        self.assertFalse(result.get("reused", False))
        self.assertEqual(submitted, [vid])
        self.assertEqual(len(db.list_videos()), 1)

    def test_concurrent_create_for_same_source_yields_one_task(self):
        submitted, results, errors = [], [], []

        def call():
            try:
                results.append(main.create(main.CreateReq(url=CLEAN)))
            except Exception as exc:        # noqa: BLE001 - 测试需要收集异常
                errors.append(exc)

        with mock.patch.object(main.metadata, "parse", return_value=self._fake_meta()), \
                mock.patch.object(main.metadata, "download_thumbnail", return_value=""), \
                mock.patch.object(main.worker, "submit",
                                  side_effect=self._submit_recorder(submitted)):
            threads = [threading.Thread(target=call) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)

        self.assertFalse(any(thread.is_alive() for thread in threads), "并发请求未在 20s 内结束")
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(len({result["id"] for result in results}), 1)
        self.assertEqual(sum(1 for result in results if result.get("reused")), 1)
        self.assertEqual(len(db.list_videos()), 1)
        self.assertEqual(len(submitted), 1)

    def test_force_collision_conflicts_with_the_winner_running_task(self):
        """并发窗口里赢家已在跑：force 必须 409，不得把运行中任务改回 pending。"""
        vid = self._seed(status="processing")
        real_find = db.find_by_source
        calls = []

        def flaky_find(source):
            calls.append(source)
            return None if len(calls) == 1 else real_find(source)

        with mock.patch.object(main.db, "find_by_source", side_effect=flaky_find), \
                mock.patch.object(main.metadata, "parse", return_value=self._fake_meta()), \
                mock.patch.object(main.metadata, "download_thumbnail", return_value=""), \
                mock.patch.object(main.worker, "submit") as submit:
            with self.assertRaises(main.HTTPException) as caught:
                main.create(main.CreateReq(url=CLEAN, force=True))

        self.assertEqual(caught.exception.status_code, 409)
        submit.assert_not_called()
        self.assertEqual(db.get(vid)["status"], "processing")
        self.assertEqual(len(db.list_videos()), 1)

    def test_collision_without_recoverable_row_is_not_silently_reused(self):
        """UNIQUE 冲突后反复查不到行（行被并发删除等异常）：兜底必须抛错，不能假装复用。"""
        self._seed()
        with mock.patch.object(main.db, "find_by_source", return_value=None), \
                mock.patch.object(main.metadata, "parse", return_value=self._fake_meta()), \
                mock.patch.object(main.metadata, "download_thumbnail", return_value=""), \
                mock.patch.object(main.worker, "submit") as submit:
            with self.assertRaises(sqlite3.IntegrityError):
                main.create(main.CreateReq(url=CLEAN))
        submit.assert_not_called()
        self.assertEqual(len(db.list_videos()), 1)


class CreateFailureCleanupTest(_CreateTestBase):
    """新建任务在解析/写库/入队阶段失败：不得留下永久 pending 孤儿。"""

    def test_parse_failure_removes_new_row_and_second_call_retries(self):
        other = db.create_video("https://example.com/other", "generic")
        self.vids.append(other)

        with mock.patch.object(main.metadata, "parse",
                               side_effect=RuntimeError("模拟元数据解析失败")):
            with self.assertRaises(RuntimeError):
                main.create(main.CreateReq(url=CLEAN))

        self.assertEqual([row["id"] for row in db.list_videos()], [other])
        self.assertIsNone(db.find_by_source(CLEAN))

        submitted = []
        with mock.patch.object(main.metadata, "parse", return_value=self._fake_meta()) as parse, \
                mock.patch.object(main.metadata, "download_thumbnail", return_value=""), \
                mock.patch.object(main.worker, "submit",
                                  side_effect=self._submit_recorder(submitted)):
            second = main.create(main.CreateReq(url=CLEAN))
        self.vids.append(second["id"])

        self.assertFalse(second.get("reused", False))
        self.assertEqual(parse.call_count, 1)
        self.assertEqual(db.get(second["id"])["source"], CLEAN)
        self.assertEqual(submitted, [second["id"]])
        self.assertEqual(len(db.list_videos()), 2)

    def test_metadata_update_failure_removes_new_row(self):
        with mock.patch.object(main.metadata, "parse", return_value=self._fake_meta()), \
                mock.patch.object(main.metadata, "download_thumbnail", return_value=""), \
                mock.patch.object(main.db, "update",
                                  side_effect=RuntimeError("模拟写库失败")):
            with self.assertRaises(RuntimeError):
                main.create(main.CreateReq(url=CLEAN))

        self.assertEqual(db.list_videos(), [])
        self.assertIsNone(db.find_by_source(CLEAN))

    def test_submit_failure_removes_new_row_and_second_call_retries(self):
        submitted = []

        def submit(vid):
            submitted.append(vid)
            if len(submitted) == 1:
                raise RuntimeError("模拟入队失败")
            return True

        with mock.patch.object(main.metadata, "parse", return_value=self._fake_meta()), \
                mock.patch.object(main.metadata, "download_thumbnail", return_value=""), \
                mock.patch.object(main.worker, "submit", side_effect=submit):
            with self.assertRaises(RuntimeError):
                main.create(main.CreateReq(url=CLEAN))
            self.assertEqual(db.list_videos(), [])
            second = main.create(main.CreateReq(url=CLEAN))

        self.vids.append(second["id"])
        self.assertEqual(len(db.list_videos()), 1)
        self.assertEqual(db.list_videos()[0]["id"], second["id"])
        self.assertEqual(db.list_videos()[0]["status"], "pending")
        self.assertEqual(len(submitted), 2)

    def test_force_failure_keeps_existing_task_and_marks_it_failed(self):
        vid = self._seed()

        with mock.patch.object(main.metadata, "parse",
                               side_effect=RuntimeError("模拟元数据解析失败")):
            with self.assertRaises(RuntimeError):
                main.create(main.CreateReq(url=DIRTY, force=True))

        row = db.get(vid)
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "failed")
        self.assertIn("模拟元数据解析失败", row["error"] or "")
        self.assertEqual([r["id"] for r in db.list_videos()], [vid])

        submitted = []
        with mock.patch.object(main.metadata, "parse", return_value=self._fake_meta()), \
                mock.patch.object(main.metadata, "download_thumbnail", return_value=""), \
                mock.patch.object(main.worker, "submit",
                                  side_effect=self._submit_recorder(submitted)):
            retried = main.create(main.CreateReq(url=DIRTY, force=True))

        self.assertEqual(retried["id"], vid)
        self.assertFalse(retried.get("reused", False))
        self.assertEqual(db.get(vid)["status"], "pending")
        self.assertEqual(submitted, [vid])
        self.assertEqual(len(db.list_videos()), 1)

    def test_force_submit_failure_keeps_existing_task(self):
        vid = self._seed()

        with mock.patch.object(main.metadata, "parse", return_value=self._fake_meta()), \
                mock.patch.object(main.metadata, "download_thumbnail", return_value=""), \
                mock.patch.object(main.worker, "submit",
                                  side_effect=RuntimeError("模拟入队失败")):
            with self.assertRaises(RuntimeError):
                main.create(main.CreateReq(url=DIRTY, force=True))

        row = db.get(vid)
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "failed")
        self.assertIn("模拟入队失败", row["error"] or "")
        self.assertEqual([r["id"] for r in db.list_videos()], [vid])


class MalformedUrlTest(_CreateTestBase):
    """畸形链接必须在落库前拦成可读 400，不得 500 + 永久 pending。"""

    def test_malformed_ipv6_url_returns_readable_400_without_row(self):
        with mock.patch.object(main.metadata, "parse",
                               side_effect=AssertionError("畸形链接不得进入元数据解析")) as parse:
            with self.assertRaises(main.HTTPException) as caught:
                main.create(main.CreateReq(url="http://[::1:bad"))

        self.assertEqual(caught.exception.status_code, 400)
        self.assertTrue(str(caught.exception.detail).strip())
        parse.assert_not_called()
        self.assertEqual(db.list_videos(), [])

    def test_malformed_url_inside_share_text_is_400_without_row(self):
        raw = "复制打开抖音，看看这个视频 http://[::1:bad 复制此链接"

        with mock.patch.object(main.metadata, "parse",
                               side_effect=AssertionError("畸形链接不得进入元数据解析")):
            with self.assertRaises(main.HTTPException) as caught:
                main.create(main.CreateReq(url=raw))

        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(db.list_videos(), [])


class LocalImportReuseTest(_CreateTestBase):
    def test_local_import_second_call_is_reused_without_submit(self):
        path = os.path.join(self.temp.name, "clip.mp4")
        with open(path, "wb") as f:
            f.write(b"fake video")
        submitted = []
        with mock.patch.object(main.worker, "submit",
                               side_effect=self._submit_recorder(submitted)):
            first = main.create(main.CreateReq(url=path))
            self.vids.append(first["id"])
            second = main.create(main.CreateReq(url=path))

        self.assertFalse(first.get("reused", False))
        self.assertTrue(second["reused"])
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(second["platform"], "local")
        self.assertEqual(submitted, [first["id"]])
        self.assertEqual(len(db.list_videos()), 1)


class ResponseContractTest(_CreateTestBase):
    """API 字段契约：新建与复用返回的键集合保持不变（前端与扩展按这些键读取）。"""

    def test_reused_response_keeps_legacy_fields(self):
        self._seed()
        with mock.patch.object(main.metadata, "parse",
                               side_effect=AssertionError("复用不得调用 metadata.parse")), \
                mock.patch.object(main.worker, "submit"):
            result = main.create(main.CreateReq(url=CLEAN))
        self.assertEqual(set(result), {"id", "platform", "title", "tags",
                                       "reused", "status", "message"})

    def test_created_response_keeps_legacy_fields(self):
        with mock.patch.object(main.metadata, "parse", return_value=self._fake_meta()), \
                mock.patch.object(main.metadata, "download_thumbnail", return_value=""), \
                mock.patch.object(main.worker, "submit"):
            result = main.create(main.CreateReq(url=DIRTY))
        self.vids.append(result["id"])
        self.assertEqual(set(result), {"id", "platform", "title", "tags"})
        self.assertNotIn("reused", result)


class ThumbnailCoverDecouplingTest(_CreateTestBase):
    """创建任务不再同步抓封面：thumbnail_url 照常落库，封面交给 GET /cover 按需获取。"""

    THUMB = "https://p3-sign.douyinpic.com/obj/cover.jpeg"

    def _create_remote(self):
        with mock.patch.object(main.metadata, "parse",
                               return_value=self._fake_meta(thumbnail=self.THUMB)), \
                mock.patch.object(main.metadata, "download_thumbnail",
                                  side_effect=AssertionError("创建任务不得同步下载封面")) as thumb, \
                mock.patch.object(main.worker, "submit"):
            result = main.create(main.CreateReq(url=DIRTY))
        self.vids.append(result["id"])
        thumb.assert_not_called()
        return result

    def test_create_saves_thumbnail_url_without_downloading_cover(self):
        result = self._create_remote()
        row = db.get(result["id"])
        self.assertEqual(row["thumbnail_url"], self.THUMB)
        self.assertFalse(row["cover_path"])

    def test_cover_route_fetches_thumbnail_on_demand_and_caches_it(self):
        result = self._create_remote()
        workdir = os.path.join(self.temp.name, "work", result["id"])
        os.makedirs(workdir, exist_ok=True)
        cover_file = os.path.join(workdir, "cover.jpg")
        with open(cover_file, "wb") as file:
            file.write(b"jpg")
        rel = os.path.relpath(cover_file, main.BASE).replace("\\", "/")

        with mock.patch.object(main.metadata, "download_thumbnail",
                               return_value=rel) as thumb:
            response = main.cover(result["id"])

        self.assertIsInstance(response, main.FileResponse)
        self.assertEqual(thumb.call_args.args[0], self.THUMB)
        self.assertEqual(db.get(result["id"])["cover_path"], rel)

    def test_cover_route_without_thumbnail_skips_network_and_keeps_placeholder(self):
        path = os.path.join(self.temp.name, "clip.mp4")
        with open(path, "wb") as file:
            file.write(b"fake video")
        with mock.patch.object(main.worker, "submit"):
            result = main.create(main.CreateReq(url=path))
        self.vids.append(result["id"])

        with mock.patch.object(main.metadata, "download_thumbnail",
                               side_effect=AssertionError("无封面地址时不得外呼")) as thumb:
            response = main.cover(result["id"])

        self.assertNotIsInstance(response, main.FileResponse)
        thumb.assert_not_called()
        self.assertFalse(db.get(result["id"])["thumbnail_url"])

    def _cached_cover_rel(self, vid):
        workdir = os.path.join(self.temp.name, "work", vid)
        os.makedirs(workdir, exist_ok=True)
        cover_file = os.path.join(workdir, "cover.jpg")
        with open(cover_file, "wb") as file:
            file.write(b"jpg")
        return os.path.relpath(cover_file, main.BASE).replace("\\", "/")

    def test_cover_failure_is_negatively_cached_and_not_retried_immediately(self):
        """失败后 24h 内不再外呼：列表反复请求封面不能反复打远端。"""
        result = self._create_remote()
        with mock.patch.object(main.metadata, "download_thumbnail", return_value="") as thumb:
            self.assertNotIsInstance(main.cover(result["id"]), main.FileResponse)
        self.assertEqual(thumb.call_count, 1)

        with mock.patch.object(main.metadata, "download_thumbnail",
                               side_effect=AssertionError("24h 内不得重试封面")) as retry:
            self.assertNotIsInstance(main.cover(result["id"]), main.FileResponse)
        retry.assert_not_called()
        self.assertTrue(db.get(result["id"])["cover_failed_at"])

    def test_cover_negative_cache_expires_after_24h_and_success_clears_it(self):
        result = self._create_remote()
        stale = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 25 * 3600))
        db.update(result["id"], cover_failed_at=stale)
        rel = self._cached_cover_rel(result["id"])

        with mock.patch.object(main.metadata, "download_thumbnail", return_value=rel) as thumb:
            response = main.cover(result["id"])

        self.assertIsInstance(response, main.FileResponse)
        thumb.assert_called_once()
        row = db.get(result["id"])
        self.assertEqual(row["cover_path"], rel)
        self.assertFalse(row["cover_failed_at"])


class LegacyBilibiliSourceTest(_CreateTestBase):
    """旧版规范化落库的 B 站 source 带 bvid/avid/id/v/list 等参数，仍须精确复用。"""

    BVID = "BV1xx411c7mD"
    OTHER = "BV1xx411c7mE"
    CLEAN = "https://www.bilibili.com/video/" + BVID + "?p=1"
    LEGACY = ("https://www.bilibili.com/video/" + BVID +
              "?bvid=" + BVID + "&avid=123&id=456&v=789&list=PL1&p=1&vd_source=abc")
    RAW = ("https://www.bilibili.com/video/" + BVID +
           "?bvid=" + BVID + "&spm_id_from=333.999&p=1")

    def _bili_meta(self):
        return {"source": self.CLEAN, "platform": "bilibili", "title": "解析标题",
                "author": "", "tags": [], "thumbnail_url": "", "duration": 0.0}

    def test_legacy_bilibili_source_is_reused_without_duplicate(self):
        vid = self._seed(source=self.LEGACY, platform="bilibili")

        with mock.patch.object(main.metadata, "parse",
                               side_effect=AssertionError("历史 source 复用不得解析")) as parse, \
                mock.patch.object(main.worker, "submit") as submit:
            result = main.create(main.CreateReq(url=self.RAW))

        self.assertTrue(result["reused"])
        self.assertEqual(result["id"], vid)
        self.assertEqual(result["platform"], "bilibili")
        parse.assert_not_called()
        submit.assert_not_called()
        rows = db.list_videos()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], self.LEGACY)  # 保留唯一索引与原行

    def test_legacy_match_is_exact_identity_not_substring(self):
        legacy_other = ("https://www.bilibili.com/video/" + self.OTHER +
                        "?bvid=" + self.OTHER + "&list=" + self.BVID)
        other_vid = self._seed(source=legacy_other, platform="bilibili")
        submitted = []
        with mock.patch.object(main.metadata, "parse",
                               return_value=self._bili_meta()) as parse, \
                mock.patch.object(main.metadata, "download_thumbnail", return_value=""), \
                mock.patch.object(main.worker, "submit",
                                  side_effect=self._submit_recorder(submitted)):
            result = main.create(main.CreateReq(url=self.RAW))
        self.vids.append(result["id"])

        self.assertFalse(result.get("reused", False))
        self.assertNotEqual(result["id"], other_vid)
        parse.assert_called_once()
        self.assertEqual(len(db.list_videos()), 2)

    def test_legacy_different_part_is_not_reused(self):
        vid = self._seed(source=self.LEGACY.replace("p=1", "p=2"), platform="bilibili")
        with mock.patch.object(main.metadata, "parse",
                               return_value=self._bili_meta()), \
                mock.patch.object(main.metadata, "download_thumbnail", return_value=""), \
                mock.patch.object(main.worker, "submit"):
            result = main.create(main.CreateReq(url=self.RAW))
        self.vids.append(result["id"])

        self.assertFalse(result.get("reused", False))
        self.assertNotEqual(result["id"], vid)

    def test_force_rebuild_reuses_legacy_row(self):
        vid = self._seed(source=self.LEGACY, platform="bilibili")
        submitted = []
        with mock.patch.object(main.metadata, "parse", return_value=self._bili_meta()), \
                mock.patch.object(main.metadata, "download_thumbnail", return_value=""), \
                mock.patch.object(main.worker, "submit",
                                  side_effect=self._submit_recorder(submitted)):
            result = main.create(main.CreateReq(url=self.RAW, force=True))

        self.assertEqual(result["id"], vid)
        self.assertFalse(result.get("reused", False))
        self.assertEqual(db.get(vid)["status"], "pending")
        self.assertEqual(submitted, [vid])
        self.assertEqual(len(db.list_videos()), 1)


class NormalizationHelperTest(unittest.TestCase):
    def test_canonical_source_is_network_free_and_stable(self):
        self.assertEqual(metadata.normalize_url(CLEAN + "?share_token=x&timestamp=1"), CLEAN)


if __name__ == "__main__":
    unittest.main()
