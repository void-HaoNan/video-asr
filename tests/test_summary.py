# -*- coding: utf-8 -*-
"""总结链路回归：外部 LLM 全部 mock，不产生网络请求或费用。"""
import http.server
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import db
import entity_merge
import http_redirect
import llm_summary
import main


class SummaryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-summary-test-")
        self.addCleanup(self.temp.cleanup)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        self.addCleanup(self._restore_db)
        db.init()
        db.save_settings({"web_search": False})
        self.vid = db.create_video("local://summary-" + self.id(), "local")
        db.update(self.vid, status="done", title="总结测试")

    def _restore_db(self):
        db.DB_PATH = self.old_db_path

    def _segments(self, count, prefix="内容"):
        for idx in range(count):
            db.append_segment(self.vid, {
                "start": float(idx * 2), "end": float(idx * 2 + 1),
                "text": f"第{idx:03d}段 {prefix} 真实实体" if idx == 0 else f"第{idx:03d}段 {prefix}",
            }, idx)

    def _version(self):
        """当前输入的三通道指纹：缓存只有与它完全一致才算命中。"""
        tl = db.get_timeline(self.vid)
        return {"segments_total": len(tl["segments"]), "ocr_total": len(tl["ocr"]),
                "visual_total": len(tl.get("visual") or []),
                "input_digest": llm_summary.input_digest(tl)}

    def _summary(self, overview="旧总结", segments_total=None):
        scoring = self._version()
        if segments_total is not None:
            scoring["segments_total"] = segments_total
        db.save_summary(self.vid, {
            "status": "done", "model": "old-model", "provider": "test",
            "overview": overview, "highlights": [{"text": "旧要点", "t": 0, "score": 90}],
            "chapters": [], "entities": [], "tools": [], "takeaways": [], "sources": [],
            "scoring": scoring,
        })

    def _restart(self):
        """模拟服务重启：startup 事件里只跑恢复逻辑，不真的拉起 worker 线程。"""
        with mock.patch.object(main.worker, "start"):
            main._startup()

    def _regenerate(self, overview="新总结"):
        def regenerate(vid):
            result = {"status": "done", "model": "new-model", "provider": "test",
                      "overview": overview, "highlights": [], "chapters": [], "entities": [],
                      "tools": [], "takeaways": [], "sources": [],
                      "scoring": self._version()}
            db.save_summary(vid, result)
            return result
        return regenerate

    def _replace_ocr(self, blocks):
        with db.conn() as c:
            c.execute("DELETE FROM ocr_blocks WHERE video_id=?", (self.vid,))
        db.save_ocr(self.vid, blocks)

    def _replace_visual(self, blocks):
        with db.conn() as c:
            c.execute("DELETE FROM visual_blocks WHERE video_id=?", (self.vid,))
        db.save_visual(self.vid, blocks)

    @staticmethod
    def _final_payload():
        return json.dumps({
            "overview": "完整概要", "highlights": [{"text": "要点", "t": 0, "score": 90}],
            "chapters": [{"title": "开始", "summary": "开始内容", "t": 0, "score": 90}],
            "entities": [
                {"type": "term", "name": "真实实体", "evidence": "真实实体", "t": 0, "score": 90},
                {"type": "term", "name": "幻觉实体", "evidence": "不存在的证据", "t": 0, "score": 90},
            ],
            "tools": [], "takeaways": ["行动项"],
        }, ensure_ascii=False)

    def test_friendly_error_maps_missing_model(self):
        text = llm_summary.friendly_error(
            'HTTPError {"code":20012,"message":"Model does not exist. Please check it carefully."}'
        )
        self.assertIn("模型名不存在", text)
        self.assertIn("更换有效的模型 ID", text)
        self.assertIn("详情：", text)

    def test_model_specific_temperature(self):
        cases = (("kimi-k3.1-pro", 1), ("KIMI-K3.1-PRO", 1), ("deepseek-chat", 0.2))
        for model, expected in cases:
            with self.subTest(model=model):
                response = mock.MagicMock()
                response.read.return_value = json.dumps({
                    "choices": [{"message": {"content": "可用"}}]
                }).encode("utf-8")
                with mock.patch.object(llm_summary, "_resolve_config",
                                       return_value=("https://api.moonshot.cn/v1", "test-key", model, "openai")), \
                        mock.patch.object(llm_summary.urllib.request, "urlopen") as urlopen:
                    urlopen.return_value.__enter__.return_value = response
                    llm_summary._call_llm([{"role": "user", "content": "测试"}], json_mode=False)
                request = urlopen.call_args.args[0]
                payload = json.loads(request.data.decode("utf-8"))
                self.assertEqual(payload["temperature"], expected)

    @staticmethod
    def _redirect(url, location, code=302):
        return urllib.error.HTTPError(
            url, code, "Found", {"Location": location}, io.BytesIO(b""))

    @staticmethod
    def _json_response(payload):
        class _Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, *args):
                return json.dumps(payload).encode("utf-8")

        return _Response()

    def test_llm_refuses_cross_host_redirect_without_reusing_key(self):
        error = self._redirect(
            "https://api.example.com/v1/chat/completions",
            "https://evil.example.com/v1/chat/completions")
        with mock.patch.object(llm_summary, "_resolve_config",
                               return_value=("https://api.example.com/v1",
                                             "test-key", "test-model", "openai")), \
                mock.patch.object(llm_summary.urllib.request, "urlopen",
                                  side_effect=error) as urlopen:
            with self.assertRaises(llm_summary.SummarizeError) as caught:
                llm_summary._call_llm([{"role": "user", "content": "测试"}],
                                      json_mode=False)

        self.assertIn("重定向", str(caught.exception))
        self.assertEqual(urlopen.call_count, 1)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
        self.assertEqual(request.headers.get("Authorization"), None)
        self.assertGreaterEqual(len(request.redirect_dict), 10)

    def test_llm_follows_same_origin_redirect_with_key(self):
        error = self._redirect(
            "https://api.example.com/v1/chat/completions",
            "https://api.example.com/v2/chat/completions")
        response = self._json_response(
            {"choices": [{"message": {"content": "可用"}}]})
        with mock.patch.object(llm_summary, "_resolve_config",
                               return_value=("https://api.example.com/v1",
                                             "test-key", "test-model", "openai")), \
                mock.patch.object(llm_summary.urllib.request, "urlopen",
                                  side_effect=[error, response]) as urlopen:
            content, _, _ = llm_summary._call_llm(
                [{"role": "user", "content": "测试"}], json_mode=False)

        self.assertEqual(content, "可用")
        self.assertEqual(urlopen.call_count, 2)
        followed = urlopen.call_args_list[1].args[0]
        self.assertEqual(followed.full_url,
                         "https://api.example.com/v2/chat/completions")
        self.assertEqual(followed.get_header("Authorization"), "Bearer test-key")

    def test_llm_checks_every_redirect_hop(self):
        first = self._redirect(
            "https://api.example.com/v1/chat/completions",
            "https://api.example.com/v2/chat/completions", 307)
        second = self._redirect(
            "https://api.example.com/v2/chat/completions",
            "https://evil.example.com/v2/chat/completions", 307)
        with mock.patch.object(llm_summary, "_resolve_config",
                               return_value=("https://api.example.com/v1",
                                             "test-key", "test-model", "openai")), \
                mock.patch.object(llm_summary.urllib.request, "urlopen",
                                  side_effect=[first, second]) as urlopen:
            with self.assertRaises(llm_summary.SummarizeError) as caught:
                llm_summary._call_llm([{"role": "user", "content": "测试"}],
                                      json_mode=False)

        self.assertIn("重定向", str(caught.exception))
        self.assertEqual(urlopen.call_count, 2)

    def test_llm_redirect_to_get_drops_stale_body_headers_and_host(self):
        request = llm_summary.urllib.request.Request(
            "http://127.0.0.1:9/v1/chat/completions",
            data=b'{"model":"m"}',
            headers={"Content-Type": "application/json",
                     "Content-Length": "13",
                     "Accept": "application/json"},
            method="POST",
        )
        # urlopen 发送前会把这两个头塞进 unredirected_hdrs，重定向重建时必须过滤；
        # 普通 headers 里的同名字段同样要按新 body 清掉。
        request.add_unredirected_header("Content-Type", "application/json")
        request.add_unredirected_header("Content-Length", "13")
        request.add_unredirected_header("Host", "127.0.0.1:9")
        request.add_unredirected_header("Authorization", "Bearer test-key")

        follow = llm_summary._llm_next_request(
            request, "http://127.0.0.1:9/v2/chat/completions", 302)

        self.assertEqual(follow.get_method(), "GET")
        self.assertIsNone(follow.data)
        merged = {key.lower(): value for key, value in
                  {**follow.headers, **follow.unredirected_hdrs}.items()}
        self.assertNotIn("content-length", merged)
        self.assertNotIn("content-type", merged)
        self.assertNotIn("host", merged)
        self.assertEqual(merged.get("accept"), "application/json")
        self.assertEqual(merged.get("authorization"), "Bearer test-key")

    def test_llm_post_redirect_get_over_loopback_has_no_content_length(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                self.send_response(302)
                self.send_header("Location", "/moved")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                seen.append({key.lower(): value for key, value in self.headers.items()})
                if "content-length" in seen[-1]:
                    body = b'{"error":"GET must not carry Content-Length"}'
                    self.send_response(400)
                else:
                    body = json.dumps({
                        "choices": [{"message": {"content": "loopback-ok"}}]
                    }).encode("utf-8")
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        with mock.patch.object(
                llm_summary, "_resolve_config",
                return_value=(f"http://127.0.0.1:{port}/v1", "test-key",
                              "test-model", "openai")):
            content, _, _ = llm_summary._call_llm(
                [{"role": "user", "content": "测试"}], json_mode=False)

        self.assertEqual(content, "loopback-ok")
        self.assertEqual(len(seen), 1)
        self.assertNotIn("content-length", seen[0])
        self.assertEqual(seen[0].get("authorization"), "Bearer test-key")

    def test_llm_cross_port_redirect_never_reaches_second_server(self):
        hits = []

        class SecondHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        second = http.server.ThreadingHTTPServer(("127.0.0.1", 0), SecondHandler)
        second_thread = threading.Thread(target=second.serve_forever, daemon=True)
        second_thread.start()
        self.addCleanup(second.server_close)
        self.addCleanup(second.shutdown)
        second_port = second.server_address[1]

        class FirstHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                self.send_response(302)
                self.send_header(
                    "Location",
                    f"http://127.0.0.1:{second_port}/moved")
                self.send_header("Content-Length", "0")
                self.end_headers()

        first = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FirstHandler)
        first_thread = threading.Thread(target=first.serve_forever, daemon=True)
        first_thread.start()
        self.addCleanup(first.server_close)
        self.addCleanup(first.shutdown)
        first_port = first.server_address[1]

        with mock.patch.object(
                llm_summary, "_resolve_config",
                return_value=(f"http://127.0.0.1:{first_port}/v1", "test-key",
                              "test-model", "openai")):
            with self.assertRaises(llm_summary.SummarizeError) as caught:
                llm_summary._call_llm(
                    [{"role": "user", "content": "测试"}], json_mode=False)

        self.assertIn("重定向", str(caught.exception))
        self.assertEqual(hits, [])

    def test_valid_cache_avoids_llm_call(self):
        self._segments(2)
        self._replace_ocr([{"start": 1.0, "end": 2.0, "text": "画面文字", "score": 0.9}])
        self._replace_visual([{"start": 30.0, "end": 31.0, "text": "画面语义",
                               "verbatim": "画面原文", "frame": "f_00030.jpg", "model": "test"}])
        self._summary()
        with mock.patch.object(llm_summary, "summarize") as generate:
            result = main.summarize(self.vid)
        generate.assert_not_called()
        self.assertEqual(result["overview"], "旧总结")

    def test_segment_change_invalidates_cache_and_regenerates(self):
        self._segments(1)
        self._summary(segments_total=1)
        db.append_segment(self.vid, {"start": 2.0, "end": 3.0, "text": "新增段落"}, 1)

        def regenerate(vid):
            result = {
                "status": "done", "model": "new-model", "provider": "test",
                "overview": "新总结", "highlights": [], "chapters": [], "entities": [],
                "tools": [], "takeaways": [], "sources": [],
                "scoring": {"segments_total": 2},
            }
            db.save_summary(vid, result)
            return result

        with mock.patch.object(llm_summary, "summarize", side_effect=regenerate) as generate:
            result = main.summarize(self.vid)
        generate.assert_called_once_with(self.vid)
        self.assertEqual(result["overview"], "新总结")
        self.assertEqual(db.get_summary(self.vid)["scoring"]["segments_total"], 2)

    def test_cached_error_does_not_hit_cache(self):
        self._segments(1)
        self._summary(segments_total=1)
        db.save_summary(self.vid, {"status": "failed", "error": "上次生成的错误"})
        self.assertIn("上次生成的错误", db.get_summary(self.vid)["error"])

        def regenerate(vid):
            result = {"status": "done", "model": "new-model", "provider": "test",
                      "overview": "重生成", "highlights": [], "chapters": [], "entities": [],
                      "tools": [], "takeaways": [], "sources": [], "scoring": {"segments_total": 1}}
            db.save_summary(vid, result)
            return result

        with mock.patch.object(llm_summary, "summarize", side_effect=regenerate) as generate:
            result = main.summarize(self.vid)
        generate.assert_called_once_with(self.vid)
        self.assertEqual(result["overview"], "重生成")

    def test_missing_segments_total_does_not_hit_cache(self):
        self._segments(1)
        self._summary()
        db.save_summary(self.vid, {"status": "done", "overview": "旧总结", "scoring": {}})
        self.assertIsNone(db.get_summary(self.vid)["scoring"].get("segments_total"))

        with mock.patch.object(llm_summary, "summarize",
                               side_effect=self._regenerate("重生成")) as generate:
            result = main.summarize(self.vid)
        generate.assert_called_once_with(self.vid)
        self.assertEqual(result["overview"], "重生成")

    def test_legacy_cache_without_input_digest_does_not_hit_cache(self):
        """旧版总结只存了 ASR 段数：缺三通道指纹时一律重生成。"""
        self._segments(2)
        scoring = self._version()
        scoring.pop("input_digest")
        db.save_summary(self.vid, {"status": "done", "model": "old-model", "provider": "test",
                                   "overview": "旧缓存", "highlights": [], "chapters": [],
                                   "entities": [], "tools": [], "takeaways": [], "sources": [],
                                   "scoring": scoring})
        with mock.patch.object(llm_summary, "summarize",
                               side_effect=self._regenerate("重生成")) as generate:
            result = main.summarize(self.vid)
        generate.assert_called_once_with(self.vid)
        self.assertEqual(result["overview"], "重生成")

    def test_ocr_content_change_with_same_asr_count_invalidates_cache(self):
        self._segments(2)
        self._replace_ocr([{"start": 1.0, "end": 2.0, "text": "旧画面文字", "score": 0.9}])
        self._summary()
        with mock.patch.object(llm_summary, "summarize") as generate:
            self.assertEqual(main.summarize(self.vid)["overview"], "旧总结")
        generate.assert_not_called()

        self._replace_ocr([{"start": 1.0, "end": 2.0, "text": "改过的画面文字", "score": 0.9}])
        with mock.patch.object(llm_summary, "summarize",
                               side_effect=self._regenerate("OCR 变更后重生成")) as generate:
            result = main.summarize(self.vid)
        generate.assert_called_once_with(self.vid)
        self.assertEqual(result["overview"], "OCR 变更后重生成")

    def test_visual_content_change_with_same_asr_and_ocr_invalidates_cache(self):
        self._segments(2)
        self._replace_ocr([{"start": 1.0, "end": 2.0, "text": "画面文字", "score": 0.9}])
        self._replace_visual([{"start": 30.0, "end": 31.0, "text": "旧画面语义",
                               "verbatim": "旧画面原文", "frame": "f_00030.jpg", "model": "test"}])
        self._summary()
        with mock.patch.object(llm_summary, "summarize") as generate:
            self.assertEqual(main.summarize(self.vid)["overview"], "旧总结")
        generate.assert_not_called()

        self._replace_visual([{"start": 30.0, "end": 31.0, "text": "新画面语义",
                               "verbatim": "新画面原文", "frame": "f_00030.jpg", "model": "test"}])
        with mock.patch.object(llm_summary, "summarize",
                               side_effect=self._regenerate("视觉变更后重生成")) as generate:
            result = main.summarize(self.vid)
        generate.assert_called_once_with(self.vid)
        self.assertEqual(result["overview"], "视觉变更后重生成")

    def test_visual_count_change_with_same_asr_count_invalidates_cache(self):
        self._segments(1)
        self._replace_visual([{"start": 3.0, "end": 4.0, "text": "视觉一",
                               "verbatim": "原文一", "frame": "f_00003.jpg", "model": "test"}])
        self._summary()
        db.save_visual(self.vid, [{"start": 9.0, "end": 10.0, "text": "视觉二",
                                   "verbatim": "原文二", "frame": "f_00009.jpg", "model": "test"}])
        with mock.patch.object(llm_summary, "summarize",
                               side_effect=self._regenerate("新增视觉后重生成")) as generate:
            result = main.summarize(self.vid)
        generate.assert_called_once_with(self.vid)
        self.assertEqual(result["overview"], "新增视觉后重生成")

    def test_summarize_records_channel_fingerprint_and_reuses_cache(self):
        self._segments(2)
        self._replace_ocr([{"start": 1.0, "end": 2.0, "text": "画面文字", "score": 0.9}])
        self._replace_visual([{"start": 30.0, "end": 31.0, "text": "画面语义",
                               "verbatim": "画面原文", "frame": "f_00030.jpg", "model": "test"}])
        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=(self._final_payload(), "mock", "test")) as call:
            llm_summary.summarize(self.vid)
        self.assertEqual(call.call_count, 1)

        scoring = db.get_summary(self.vid)["scoring"]
        self.assertEqual(scoring["segments_total"], 2)
        self.assertEqual(scoring["ocr_total"], 1)
        self.assertEqual(scoring["visual_total"], 1)
        self.assertEqual(scoring["input_digest"],
                         llm_summary.input_digest(db.get_timeline(self.vid)))

        with mock.patch.object(llm_summary, "summarize") as generate:
            result = main.summarize(self.vid)
        generate.assert_not_called()
        self.assertEqual(result["overview"], "完整概要")

    def test_entity_url_is_sanitized_and_persisted(self):
        db.append_segment(self.vid, {"start": 0.0, "end": 1.0,
                                     "text": "介绍 官网工具、危险实体 与 无链接实体"}, 0)
        payload = json.dumps({
            "overview": "带链接的概要", "highlights": [], "chapters": [], "tools": [],
            "takeaways": [],
            "entities": [
                {"type": "tool", "name": "官网工具", "evidence": "介绍 官网工具",
                 "t": 1, "score": 90, "url": '  "https://Example.com/tool"  '},
                {"type": "term", "name": "危险实体", "evidence": "危险实体",
                 "t": 2, "score": 80, "url": "javascript:alert(1)"},
                {"type": "term", "name": "无链接实体", "evidence": "无链接实体",
                 "t": 3, "score": 70},
            ],
        }, ensure_ascii=False)
        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=(payload, "mock", "test")):
            result = llm_summary.summarize(self.vid)

        by_name = {e["name"]: e for e in result["entities"]}
        self.assertEqual(by_name["官网工具"]["url"], "https://Example.com/tool",
                         "合法 url 应去掉引号与首尾空白后保留")
        self.assertEqual(by_name["危险实体"]["url"], "",
                         "伪协议 url 必须丢弃为空字符串")
        self.assertEqual(by_name["无链接实体"]["url"], "",
                         "缺少 url 字段时应落空字符串")
        saved = {e["name"]: e for e in db.get_summary(self.vid)["entities"]}
        self.assertEqual(saved["官网工具"]["url"], "https://Example.com/tool")
        self.assertIn("url", saved["危险实体"])
        self.assertEqual(saved["危险实体"]["url"], "")
        self.assertIn("url", saved["无链接实体"])

    def test_normalize_entity_url_keeps_only_http_links(self):
        cases = [
            ('  "https://example.com/a?b=1"  ', "https://example.com/a?b=1"),
            ("<http://example.com/docs>", "http://example.com/docs"),
            ("“https://example.com/资料”", "https://example.com/资料"),
            ("HTTP://Example.com/x", "HTTP://Example.com/x"),
            ("javascript:alert(1)", ""),
            ("data:text/html,<script>", ""),
            ("ftp://example.com/file", ""),
            ("https://", ""),
            ("", ""),
            (None, ""),
            ("https://example.com/" + "a" * 500, ""),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(llm_summary.normalize_entity_url(raw), expected)
        self.assertTrue(llm_summary.normalize_entity_url("https://example.com/" + "a" * 470))

    def test_entity_types_are_fixed_nine_and_prompts_declare_them(self):
        expected = ("person", "company", "ai", "tool", "term",
                    "game", "music", "media", "resource")
        self.assertEqual(tuple(llm_summary.ENTITY_TYPES), expected)
        meanings = {"person": "人物", "company": "公司", "ai": "AI", "tool": "工具",
                    "term": "术语", "game": "游戏", "music": "音乐",
                    "media": "影视书籍", "resource": "资料课程"}
        for prompt in (llm_summary.SYSTEM_PROMPT, llm_summary.CHUNK_SYSTEM_PROMPT):
            for etype, meaning in meanings.items():
                self.assertIn(etype, prompt, "提示词缺少实体类型：%s" % etype)
                self.assertIn(meaning, prompt, "提示词缺少 %s 的中文含义" % etype)
            self.assertNotIn("五类", prompt, "提示词仍在描述旧的五类集合")

    def test_new_entity_types_are_accepted_and_unknown_type_falls_back_to_term(self):
        names = ["人物甲", "公司乙", "模型丙", "工具丁", "术语戊",
                 "游戏己", "音乐庚", "影视辛", "课程壬", "播客癸"]
        types = ["person", "company", "ai", "tool", "term",
                 "game", "music", "media", "resource", "podcast"]
        db.append_segment(self.vid, {"start": 0.0, "end": 1.0,
                                     "text": "本片介绍 " + "、".join(names)}, 0)
        payload = json.dumps({
            "overview": "九类实体", "highlights": [], "chapters": [], "tools": [],
            "takeaways": [],
            "entities": [{"type": t, "name": n, "evidence": n, "t": i, "score": 80}
                         for i, (t, n) in enumerate(zip(types, names))],
        }, ensure_ascii=False)
        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=(payload, "mock", "test")):
            result = llm_summary.summarize(self.vid)

        expected = dict(zip(names, types))
        expected["播客癸"] = "term"
        by_name = {e["name"]: e["type"] for e in result["entities"]}
        self.assertEqual(by_name, expected, "新增四类必须保留，未知类型必须回退 term")
        self.assertTrue(set(by_name.values()) <= set(llm_summary.ENTITY_TYPES),
                        "归一化后不得出现九类之外的实体类型")
        saved = {e["name"]: e["type"] for e in db.get_summary(self.vid)["entities"]}
        self.assertEqual(saved, expected)

    def test_tools_are_merged_into_entities_without_duplicates(self):
        db.append_segment(self.vid, {
            "start": 0.0, "end": 2.0,
            "text": "视频用 Whisper 和 FunASR 做字幕转写，也演示 Python",
        }, 0)
        payload = json.dumps({
            "overview": "工具与实体合并", "highlights": [], "chapters": [],
            "entities": [
                {"type": "ai", "name": "Whisper", "evidence": "Whisper",
                 "t": 0, "score": 80, "url": "https://github.com/openai/whisper"},
                {"type": "tool", "name": "Python", "evidence": "Python",
                 "t": 0, "score": 70, "url": ""},
            ],
            "tools": ["Whisper", "FunASR", "Python"],
            "takeaways": [],
        }, ensure_ascii=False)
        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=(payload, "mock", "test")):
            result = llm_summary.summarize(self.vid)

        by_role = {(e["type"], e["name"]): e for e in result["entities"]}
        self.assertEqual(set(by_role), {("ai", "Whisper"), ("tool", "Whisper"),
                                        ("tool", "Python"), ("tool", "FunASR")},
                         "旧 tools 应补充 tool 角色，不得把 ai 角色改写丢失")
        self.assertEqual(by_role[("ai", "Whisper")]["url"],
                         "https://github.com/openai/whisper")
        self.assertEqual(by_role[("tool", "Whisper")]["url"],
                         "https://github.com/openai/whisper",
                         "补充的 tool 角色应继承同名实体的证据/时间/链接")
        self.assertEqual(by_role[("tool", "Whisper")]["score"], 80)
        # tools 只是 type=tool 实体的派生视图，不是第二套数据。
        self.assertEqual(result["tools"], ["Whisper", "Python", "FunASR"])

    def test_same_name_same_type_is_deduplicated_and_keeps_best_fields(self):
        db.append_segment(self.vid, {
            "start": 0.0, "end": 1.0, "text": "Whisper 是语音识别项目",
        }, 0)
        payload = json.dumps({
            "overview": "同类型去重", "highlights": [], "chapters": [],
            "entities": [
                {"type": "ai", "name": "Whisper", "evidence": "Whisper",
                 "t": 0, "score": 88, "url": "https://github.com/openai/whisper"},
                {"type": "ai", "name": "WHISPER", "evidence": "Whisper",
                 "t": 1, "score": 70, "url": ""},
                {"type": "tool", "name": "Whisper", "evidence": "Whisper",
                 "t": 3, "score": 60, "url": ""},
            ],
            "tools": [], "takeaways": [],
        }, ensure_ascii=False)
        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=(payload, "mock", "test")):
            result = llm_summary.summarize(self.vid)

        by_type = {e["type"]: e for e in result["entities"]}
        self.assertEqual(sorted(by_type), ["ai", "tool"],
                         "同名同类型合并；不同角色按 (type, canonical_name) 各保留一次")
        self.assertEqual(by_type["ai"]["score"], 88)
        self.assertEqual(by_type["ai"]["t"], 0.0)
        self.assertEqual(by_type["ai"]["url"], "https://github.com/openai/whisper")
        self.assertEqual(by_type["tool"]["score"], 60)

    def test_same_name_different_roles_are_preserved(self):
        db.append_segment(self.vid, {
            "start": 0.0, "end": 1.0,
            "text": "DeepSeek 是公司，视频也介绍了 DeepSeek 模型",
        }, 0)
        payload = json.dumps({
            "overview": "同名多角色", "highlights": [], "chapters": [],
            "entities": [
                {"type": "company", "name": "DeepSeek", "evidence": "DeepSeek 是公司",
                 "t": 0, "score": 90, "url": ""},
                {"type": "ai", "name": "deepseek", "evidence": "DeepSeek 模型",
                 "t": 5, "score": 85, "url": ""},
            ],
            "tools": [], "takeaways": [],
        }, ensure_ascii=False)
        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=(payload, "mock", "test")):
            result = llm_summary.summarize(self.vid)

        by_type = {e["type"]: e["name"] for e in result["entities"]}
        self.assertEqual(by_type, {"company": "DeepSeek", "ai": "deepseek"},
                         "同名不同角色不得按类型优先级归并成一种")
        self.assertEqual(result["tools"], [], "company/ai 角色不得派生为工具")

    def test_tool_role_survives_a_higher_scored_ai_role(self):
        db.append_segment(self.vid, {
            "start": 0.0, "end": 2.0,
            "text": "视频用 Whisper 和 FunASR 做字幕转写",
        }, 0)
        payload = json.dumps({
            "overview": "工具角色保留", "highlights": [], "chapters": [],
            "entities": [
                {"type": "ai", "name": "Whisper", "evidence": "Whisper",
                 "t": 0, "score": 92, "url": ""},
                {"type": "tool", "name": "Whisper", "evidence": "Whisper",
                 "t": 1, "score": 70, "url": ""},
                {"type": "tool", "name": "FunASR", "evidence": "FunASR",
                 "t": 2, "score": 60, "url": ""},
            ],
            "tools": [], "takeaways": [],
        }, ensure_ascii=False)
        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=(payload, "mock", "test")):
            result = llm_summary.summarize(self.vid)

        roles = {(e["type"], e["name"]) for e in result["entities"]}
        self.assertIn(("ai", "Whisper"), roles)
        self.assertIn(("tool", "Whisper"), roles, "高分 ai 不得吞掉同名 tool 角色")
        self.assertIn(("tool", "FunASR"), roles)
        self.assertEqual(result["tools"], ["Whisper", "FunASR"])

        # 新数据的 tools 是 type=tool 的派生视图，读回时不得再把同名 ai 改写成 tool。
        saved = {(e["type"], e["name"]) for e in db.get_summary(self.vid)["entities"]}
        self.assertEqual(saved, roles, "持久化后同名多角色仍须完整保留")
        timeline = {(e["type"], e["name"])
                    for e in db.get_timeline(self.vid)["llm_entities"]}
        self.assertEqual(timeline, roles, "时间线读取也不得吞掉同名多角色")

    def test_legacy_tools_add_tool_role_without_rewriting_ai_or_term(self):
        db.append_segment(self.vid, {
            "start": 0.0, "end": 2.0,
            "text": "视频用 Whisper 做语音识别，也解释了 RAG 的检索方法",
        }, 0)
        payload = json.dumps({
            "overview": "旧 tools 不吞角色", "highlights": [], "chapters": [],
            "entities": [
                {"type": "ai", "name": "Whisper", "evidence": "Whisper",
                 "t": 0, "score": 88, "url": ""},
                {"type": "term", "name": "RAG", "evidence": "RAG",
                 "t": 5, "score": 80, "url": ""},
            ],
            "tools": ["Whisper", "RAG"], "takeaways": [],
        }, ensure_ascii=False)
        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=(payload, "mock", "test")):
            result = llm_summary.summarize(self.vid)

        roles = {(e["type"], e["name"]) for e in result["entities"]}
        self.assertIn(("ai", "Whisper"), roles,
                      "模型仍输出旧 tools 时不得把 ai 角色改写成 tool")
        self.assertIn(("term", "RAG"), roles,
                      "模型仍输出旧 tools 时不得把 term 角色改写成 tool")
        self.assertIn(("tool", "Whisper"), roles,
                      "旧 tools 应按角色补充 tool，而不是改写原角色")
        self.assertIn(("tool", "RAG"), roles,
                      "旧 tools 应按角色补充 tool，而不是改写原角色")
        self.assertEqual(result["tools"], ["Whisper", "RAG"])

    def test_scoring_rule_describes_role_preserving_merge(self):
        self._segments(1)
        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=(self._final_payload(), "mock", "test")):
            result = llm_summary.summarize(self.vid, save=False)
        self.assertIn("多角色", result["scoring"]["rule"],
                      "实体身份语义已变为按角色保留，scoring.rule 必须同步说明")

    def test_prompts_require_dedupe_by_type_not_by_name(self):
        for prompt in (llm_summary.SYSTEM_PROMPT, llm_summary.CHUNK_SYSTEM_PROMPT):
            self.assertNotIn("同一个名字只输出一次", prompt,
                             "提示词不得再要求同名只能出现一次")
            self.assertIn("同一名称在同一类型下只输出一次", prompt,
                          "提示词应要求同类型内去重")
            self.assertIn("不同角色", prompt,
                          "提示词应说明同名可以承担不同角色")

    def test_weak_generic_terms_are_dropped_but_explained_terms_are_kept(self):
        db.append_segment(self.vid, {
            "start": 0.0, "end": 2.0,
            "text": "视频解释了 Agent 是什么，也反复提到模型这个词",
        }, 0)
        payload = json.dumps({
            "overview": "术语门槛", "highlights": [], "chapters": [],
            "entities": [
                {"type": "term", "name": "模型", "context": "",
                 "evidence": "模型", "t": 0, "score": 96},
                {"type": "term", "name": "Agent", "context": "视频解释 Agent 是什么",
                 "evidence": "Agent 是什么", "t": 0, "score": 80},
            ],
            "tools": [], "takeaways": [],
        }, ensure_ascii=False)
        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=(payload, "mock", "test")):
            result = llm_summary.summarize(self.vid)

        names = [e["name"] for e in result["entities"]]
        self.assertNotIn("模型", names, "没有上下文/证据的泛化名词不应占实体名额")
        self.assertIn("Agent", names)

    def test_legacy_tools_are_merged_on_read_for_timeline_and_search(self):
        db.append_segment(self.vid, {
            "start": 0.0, "end": 2.0,
            "text": "用 Whisper 和 FunASR 做字幕转写",
        }, 0)
        db.save_summary(self.vid, {
            "status": "done", "model": "old", "provider": "test", "overview": "旧总结",
            "highlights": [], "chapters": [], "takeaways": [], "sources": [], "scoring": {},
            "entities": [{"type": "ai", "name": "Whisper", "context": "转写",
                          "evidence": "Whisper", "t": 0, "score": 82, "url": ""}],
            "tools": ["Whisper", "FunASR"],
        })
        timeline = db.get_timeline(self.vid)
        by_name = {e["name"]: e for e in timeline["llm_entities"]}
        self.assertEqual(sorted(by_name), ["FunASR", "Whisper"])
        self.assertEqual(by_name["Whisper"]["type"], "tool")
        self.assertEqual(by_name["FunASR"]["type"], "tool")
        self.assertGreaterEqual(by_name["FunASR"]["t"], 0)

        summary = db.get_summary(self.vid)
        self.assertEqual(len(summary["entities"]), 2,
                         "右侧总结读取旧数据时也必须去重")
        found = main.search("FunASR", vid=self.vid, src="ent")
        self.assertEqual(len(found["items"]), 1)
        self.assertEqual(found["items"][0]["type"], "tool")

    def test_legacy_tools_summary_entities_backfill_real_time_and_evidence(self):
        """右侧总结读取旧 tools 时，补齐实体必须和时间线一样落到真实位置。"""
        db.append_segment(self.vid, {
            "start": 0.0, "end": 1.0, "text": "开场先聊两句",
        }, 0)
        db.append_segment(self.vid, {
            "start": 42.5, "end": 44.0, "text": "这里用 FunASR 做字幕转写",
        }, 1)
        db.save_summary(self.vid, {
            "status": "done", "model": "old", "provider": "test", "overview": "旧总结",
            "highlights": [], "chapters": [], "takeaways": [], "sources": [], "scoring": {},
            "entities": [{"type": "ai", "name": "Whisper", "context": "转写",
                          "evidence": "Whisper", "t": 1, "score": 82, "url": ""}],
            "tools": ["Whisper", "FunASR"],
        })

        summary = db.get_summary(self.vid)
        timeline = db.get_timeline(self.vid)
        summary_by_name = {e["name"]: e for e in summary["entities"]}
        timeline_by_name = {e["name"]: e for e in timeline["llm_entities"]}
        self.assertIn("FunASR", summary_by_name)
        self.assertEqual(summary_by_name["FunASR"]["t"], 42.5,
                         "旧 tools 补出的实体不能停在 0 秒，否则右侧播放会跳回开头")
        self.assertEqual(summary_by_name["FunASR"]["evidence"],
                         "这里用 FunASR 做字幕转写")
        self.assertEqual(summary_by_name["FunASR"],
                         timeline_by_name["FunASR"],
                         "总结与时间线必须复用同一套旧 tools 补齐结果")

    def test_legacy_tool_lookup_picks_earliest_start_across_all_sources(self):
        """旧 tools 定位要跨字幕/画面文字/画面语义取真正最早的时间点。"""
        db.append_segment(self.vid, {
            "start": 50.0, "end": 51.0, "text": "字幕里提到 FunASR",
        }, 0)
        self._replace_ocr([{
            "start": 30.0, "end": 31.0, "text": "画面文字提到 FunASR", "score": 0.9,
        }])
        self._replace_visual([{
            "start": 10.0, "end": 11.0, "text": "画面语义提到 FunASR",
            "verbatim": "FunASR", "frame": "f1.jpg", "model": "test",
        }])
        db.save_summary(self.vid, {
            "status": "done", "model": "old", "provider": "test", "overview": "旧总结",
            "highlights": [], "chapters": [], "takeaways": [], "sources": [], "scoring": {},
            "entities": [], "tools": ["FunASR"],
        })

        summary = db.get_summary(self.vid)
        entity = next(e for e in summary["entities"] if e["name"] == "FunASR")
        self.assertEqual(entity["t"], 10.0,
                         "不能按通道顺序取第一个命中，必须取三个通道里最早的 start")
        self.assertEqual(entity["evidence"], "画面语义提到 FunASR")

    def test_legacy_tool_lookup_requires_ascii_token_boundary(self):
        """短 ASCII 名字必须独立成词，said/OpenAI 里的 ai 不能算证据。"""
        db.append_segment(self.vid, {
            "start": 0.0, "end": 1.0, "text": "OpenAI 很好用",
        }, 0)
        db.append_segment(self.vid, {
            "start": 5.0, "end": 6.0, "text": "said hello",
        }, 1)
        db.append_segment(self.vid, {
            "start": 12.0, "end": 13.0, "text": "这里讨论 AI 的应用",
        }, 2)
        db.save_summary(self.vid, {
            "status": "done", "model": "old", "provider": "test", "overview": "旧总结",
            "highlights": [], "chapters": [], "takeaways": [], "sources": [], "scoring": {},
            "entities": [], "tools": ["AI"],
        })

        summary = db.get_summary(self.vid)
        entity = next(e for e in summary["entities"] if e["name"] == "AI")
        self.assertEqual(entity["t"], 12.0,
                         "「OpenAI」「said hello」里的 ai 不是 AI 的独立 token")
        self.assertEqual(entity["evidence"], "这里讨论 AI 的应用")

    def test_tool_supplement_uses_type_and_canonical_name_index_key(self):
        """补充工具的索引键必须与实体一致：("tool", 规范名)。"""
        self.assertEqual(entity_merge._tool_key(" FunASR "), ("tool", "funasr"))
        self.assertEqual(entity_merge._tool_key("AI"), ("tool", "ai"))

    def test_create_rejects_bilibili_search_page_before_creating_task(self):
        """插件与 Python 都认不出搜索页视频身份，create 必须明确 400 且不落库。"""
        from fastapi import HTTPException

        search = "https://search.bilibili.com/all?keyword=BV1xx411c7mD&page=2"
        with mock.patch.object(main.metadata, "parse",
                               return_value={"source": search, "platform": "bilibili"}), \
                mock.patch.object(main.worker, "submit"):
            with self.assertRaises(HTTPException) as caught:
                main.create(main.CreateReq(url=search))
        self.assertEqual(caught.exception.status_code, 400)
        with db.conn() as c:
            count = c.execute("SELECT COUNT(*) FROM videos WHERE source=?",
                              (search,)).fetchone()[0]
        self.assertEqual(count, 0, "搜索页被拒绝时不能留下 pending 任务")

    def test_short_ascii_entity_needs_a_real_evidence_token(self):
        blob = llm_summary._norm("今天用 Cursor 写代码，也讲讲 AI 和大模型")
        self.assertFalse(llm_summary._in_source("API", "said", blob),
                         "2-3 个字母的名字不能靠中文长文里的子串通过")
        self.assertTrue(llm_summary._in_source("AI", "这里讲 AI 和 API", blob),
                        "独立词证据应允许 2 个字母的名字")

    def test_short_ascii_evidence_equal_to_name_still_needs_a_source_token(self):
        without = llm_summary._norm("今天聊聊大模型和提示词工程")
        self.assertFalse(llm_summary._in_source("AI", "AI", without),
                         "evidence 与 name 相同时也不能跳过原文独立 token 校验")
        with_ai = llm_summary._norm("今天聊 AI 和大模型")
        self.assertTrue(llm_summary._in_source("AI", "AI", with_ai))
        self.assertFalse(llm_summary._in_source("GPT", "GPT", llm_summary._norm("ChatGPT 很好用")),
                         "子串 ChatGPT 不是 GPT 的独立 token")

    def test_short_ascii_entity_with_evidence_equal_to_name_is_dropped_without_source(self):
        db.append_segment(self.vid, {
            "start": 0.0, "end": 1.0, "text": "今天聊聊大模型和提示词工程",
        }, 0)
        payload = json.dumps({
            "overview": "短 ASCII 证据", "highlights": [], "chapters": [],
            "entities": [
                {"type": "ai", "name": "AI", "evidence": "AI", "t": 0, "score": 90},
            ],
            "tools": [], "takeaways": [],
        }, ensure_ascii=False)
        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=(payload, "mock", "test")):
            result = llm_summary.summarize(self.vid)
        self.assertEqual(result["entities"], [],
                         "原文没有独立 AI 词时，evidence==name 也不得通过")
        self.assertEqual(result["scoring"]["dropped"], 1)

    def test_short_ascii_token_check_keeps_raw_word_boundaries(self):
        raw = "视频介绍 AI Agent、GPT-4 与 API 调用"
        normalized = llm_summary._norm(raw)
        self.assertFalse(llm_summary._in_source("AI", "AI", normalized),
                         "归一化去空白后 AI Agent 会粘成 aiagent，仅能作为反例")
        for name in ("AI", "GPT", "API"):
            with self.subTest(name=name):
                self.assertTrue(
                    llm_summary._in_source(name, name, normalized, raw),
                    "原文 token 校验必须保留空格/连字符词边界，覆盖中英混合")

    def test_short_ascii_entities_survive_mixed_english_source(self):
        db.append_segment(self.vid, {
            "start": 0.0, "end": 1.0,
            "text": "视频介绍 AI Agent、GPT-4 与 API 调用，也展示英文 mixed 文本",
        }, 0)
        payload = json.dumps({
            "overview": "短 ASCII 中英混合", "highlights": [], "chapters": [],
            "entities": [
                {"type": "ai", "name": "AI", "evidence": "AI", "t": 0, "score": 90},
                {"type": "ai", "name": "GPT", "evidence": "GPT", "t": 1, "score": 80},
                {"type": "tool", "name": "API", "evidence": "API", "t": 2, "score": 70},
            ],
            "tools": [], "takeaways": [],
        }, ensure_ascii=False)
        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=(payload, "mock", "test")):
            result = llm_summary.summarize(self.vid)
        self.assertEqual({e["name"] for e in result["entities"]},
                         {"AI", "GPT", "API"},
                         "AI Agent/GPT-4 等中英混合原文不得因去空白而误删短实体")
        self.assertEqual(result["scoring"]["dropped"], 0)

    def test_schema_version_change_invalidates_cached_input_digest(self):
        self._segments(2)
        tl = db.get_timeline(self.vid)
        current_digest = llm_summary.input_digest(tl)
        self.assertEqual(current_digest, llm_summary.input_digest(tl),
                         "同一输入指纹应稳定")
        self.assertEqual(llm_summary.SUMMARY_SCHEMA_VERSION, "entity-unified-v4",
                         "实体身份改为同角色去重/多角色保留，缓存 schema 必须升到 v4")

        with mock.patch.object(llm_summary, "SUMMARY_SCHEMA_VERSION", "pre-entity-url"):
            legacy_digest = llm_summary.input_digest(tl)
        self.assertNotEqual(legacy_digest, current_digest,
                            "schema 版本必须参与指纹计算")

        scoring = self._version()
        scoring["input_digest"] = legacy_digest
        db.save_summary(self.vid, {"status": "done", "model": "old-model", "provider": "test",
                                   "overview": "旧版本缓存", "highlights": [], "chapters": [],
                                   "entities": [], "tools": [], "takeaways": [], "sources": [],
                                   "scoring": scoring})
        with mock.patch.object(llm_summary, "summarize",
                               side_effect=self._regenerate("版本升级后重生成")) as generate:
            result = main.summarize(self.vid)
        generate.assert_called_once_with(self.vid)
        self.assertEqual(result["overview"], "版本升级后重生成")

    def test_manual_summary_persists_running_start_and_keeps_it_on_done(self):
        self._segments(1)
        observed = {}

        def regenerate(vid):
            observed.update(db.get_summary(vid) or {})
            return self._regenerate("新总结")(vid)

        with mock.patch.object(llm_summary, "summarize", side_effect=regenerate):
            result = main.summarize(self.vid)
        self.assertEqual(observed["status"], "running")
        self.assertTrue(observed["started_at"])
        self.assertEqual(result["status"], "done")
        saved = db.get_summary(self.vid)
        self.assertEqual(saved["status"], "done")
        self.assertEqual(saved["started_at"], observed["started_at"])

    def test_failed_regeneration_after_running_keeps_previous_success(self):
        self._summary("保留这份总结")
        db.start_summary(self.vid, "2026-11-29 10:00:00")
        self.assertEqual(db.get_summary(self.vid)["status"], "running")
        db.save_summary(self.vid, {"status": "failed", "error": "模拟失败"})
        saved = db.get_summary(self.vid)
        self.assertEqual(saved["status"], "done")
        self.assertEqual(saved["overview"], "保留这份总结")
        self.assertEqual(saved["error"], "模拟失败")
        self.assertEqual(saved["started_at"], "2026-11-29 10:00:00")

    def test_restart_turns_orphan_running_summary_into_retryable_failed(self):
        db.start_summary(self.vid, "2026-11-29 10:00:00")
        self.assertEqual(db.get_summary(self.vid)["status"], "running")

        self._restart()

        saved = db.get_summary(self.vid)
        self.assertEqual(saved["status"], "failed")
        self.assertIn("服务重启", saved["error"])
        self.assertIn("中断", saved["error"])
        self._restart()
        self.assertEqual(db.get_summary(self.vid), saved)
        with mock.patch.object(llm_summary, "summarize",
                               side_effect=self._regenerate("重启后重试")) as generate:
            result = main.summarize(self.vid)
        generate.assert_called_once_with(self.vid)
        self.assertEqual(result["overview"], "重启后重试")

    def test_restart_restores_previous_success_wrapped_by_running(self):
        db.save_summary(self.vid, {
            "status": "done", "model": "old-model", "provider": "test",
            "overview": "上一轮成功总结",
            "highlights": [{"text": "保留要点", "t": 3, "score": 90}],
            "scoring": {"total_ms": 1234, "segments_total": 1},
        })
        db.start_summary(self.vid, "2026-11-29 10:00:00")
        self.assertEqual(db.get_summary(self.vid)["status"], "running")

        self._restart()

        saved = db.get_summary(self.vid)
        self.assertEqual(saved["status"], "done")
        self.assertEqual(saved["overview"], "上一轮成功总结")
        self.assertEqual(saved["highlights"], [{"text": "保留要点", "t": 3, "score": 90}])
        self.assertEqual(saved["scoring"]["total_ms"], 1234)
        self.assertEqual(saved["model"], "old-model")
        self.assertIn("服务重启", saved["error"])

    def test_restart_leaves_done_and_failed_summary_records_untouched(self):
        self._summary("已有成功总结")
        done_before = db.get_summary(self.vid)
        failed_vid = db.create_video("local://summary-failed-" + self.id(), "local")
        db.update(failed_vid, status="done", title="失败记录")
        db.save_summary(failed_vid, {"status": "failed", "error": "上次失败原因",
                                     "model": "", "provider": ""})
        failed_before = db.get_summary(failed_vid)

        self._restart()

        self.assertEqual(db.get_summary(self.vid), done_before)
        self.assertEqual(db.get_summary(failed_vid), failed_before)
        with db.conn() as c:
            running = c.execute(
                "SELECT COUNT(*) n FROM summaries WHERE status='running'").fetchone()["n"]
        self.assertEqual(running, 0)

    def test_force_bypasses_valid_cache(self):
        self._segments(1)
        self._summary(segments_total=1)

        def regenerate(vid):
            result = {"status": "done", "model": "new-model", "provider": "test",
                      "overview": "强制重生成", "highlights": [], "chapters": [], "entities": [],
                      "tools": [], "takeaways": [], "sources": [], "scoring": {"segments_total": 1}}
            db.save_summary(vid, result)
            return result

        with mock.patch.object(llm_summary, "summarize", side_effect=regenerate) as generate:
            result = main.summarize(self.vid, force=True)
        generate.assert_called_once_with(self.vid)
        self.assertEqual(result["overview"], "强制重生成")

    def test_force_failure_keeps_old_success_summary(self):
        self._segments(1)
        self._summary(segments_total=1)
        with mock.patch.object(llm_summary, "summarize",
                               side_effect=llm_summary.SummarizeError("Insufficient Balance")):
            with self.assertRaises(main.HTTPException) as caught:
                main.summarize(self.vid, force=True)
        self.assertEqual(caught.exception.status_code, 500)
        saved = db.get_summary(self.vid)
        self.assertEqual(saved["status"], "done")
        self.assertEqual(saved["overview"], "旧总结")
        self.assertIn("API 余额不足", saved["error"])

    def test_manual_failure_preserves_old_summary_and_maps_error(self):
        self._segments(1)
        self._summary(segments_total=1)
        db.append_segment(self.vid, {"start": 2.0, "end": 3.0, "text": "使缓存失效"}, 1)
        with mock.patch.object(llm_summary, "summarize",
                               side_effect=llm_summary.SummarizeError("Insufficient Balance")):
            with self.assertRaises(main.HTTPException) as caught:
                main.summarize(self.vid)
        self.assertEqual(caught.exception.status_code, 500)
        self.assertIn("API 余额不足", caught.exception.detail)
        saved = db.get_summary(self.vid)
        self.assertEqual(saved["status"], "done")
        self.assertEqual(saved["overview"], "旧总结")
        self.assertIn("API 余额不足", saved["error"])

    def test_concurrent_manual_and_auto_summary_do_not_regenerate(self):
        self._segments(1)
        lock = llm_summary.summary_lock(self.vid)
        self.assertTrue(lock.acquire(blocking=False))
        self.addCleanup(lock.release)
        with mock.patch.object(llm_summary, "summarize") as generate:
            with self.assertRaises(main.HTTPException) as caught:
                main.summarize(self.vid)
            self.assertEqual(llm_summary.summarize_async(self.vid),
                             {"status": "skipped", "error": ""})
        self.assertEqual(caught.exception.status_code, 409)
        generate.assert_not_called()

    def test_forget_lock_clears_idle_summary_lock(self):
        lock = llm_summary.summary_lock(self.vid)
        self.addCleanup(llm_summary.forget_lock, self.vid)

        llm_summary.forget_lock(self.vid)

        self.assertNotIn(self.vid, llm_summary._summary_locks)
        self.assertIsNot(llm_summary.summary_lock(self.vid), lock)

    def test_forget_lock_is_idempotent_without_lock(self):
        self.addCleanup(llm_summary.forget_lock, self.vid)

        llm_summary.forget_lock(self.vid)
        llm_summary.forget_lock(self.vid)

        self.assertNotIn(self.vid, llm_summary._summary_locks)

    def test_many_short_segments_within_budget_keep_full_text(self):
        self._segments(340)
        prompts = []

        def fake_llm(messages, timeout=180, json_mode=True):
            self.assertNotEqual(messages[0]["content"], llm_summary.CHUNK_SYSTEM_PROMPT)
            prompts.append(messages[1]["content"])
            return self._final_payload(), "mock", "test"

        with mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            result = llm_summary.summarize(self.vid, save=False)
        self.assertEqual(len(prompts), 1)
        self.assertFalse(result["scoring"]["layered"])
        self.assertFalse(result["scoring"]["degraded"])
        self.assertEqual(result["scoring"]["segments_total"], 340)
        self.assertNotIn("已截断", prompts[0])
        for idx in (0, 170, 339):
            self.assertIn(f"第{idx:03d}段", prompts[0])

    def test_layered_map_covers_every_segment_and_filters_hallucinated_entity(self):
        self._segments(240, prefix="长文本" + "内容" * 55)
        map_prompts = []
        final_prompts = []

        def fake_llm(messages, timeout=180, json_mode=True):
            system = messages[0]["role"] and messages[0]["content"]
            if system == llm_summary.CHUNK_SYSTEM_PROMPT:
                map_prompts.append(messages[1]["content"])
                return json.dumps({"highlights": [], "chapters": [], "entities": [],
                                   "tools": [], "digest": "本段摘要"}, ensure_ascii=False), "mock", "test"
            final_prompts.append(messages[1]["content"])
            return self._final_payload(), "mock", "test"

        with mock.patch.object(llm_summary, "CHUNK_CHARS", 300), \
                mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            result = llm_summary.summarize(self.vid, save=False)

        self.assertGreater(len(map_prompts), 1)
        joined = "\n".join(map_prompts)
        for idx in range(240):
            self.assertIn(f"第{idx:03d}段", joined)
        self.assertTrue(result["scoring"]["layered"])
        self.assertFalse(result["scoring"]["degraded"])
        self.assertEqual(result["scoring"]["segments_total"], 240)
        self.assertEqual([e["name"] for e in result["entities"]], ["真实实体"])
        self.assertEqual(result["scoring"]["dropped"], 1)
        self.assertEqual(len(final_prompts), 1)

    def test_layered_search_queries_come_from_map_entities_with_chinese_and_budget(self):
        self._segments(240, prefix="长文本" + "内容" * 55)
        db.save_settings({"web_search": True})
        captured = []

        def fake_llm(messages, timeout=180, json_mode=True):
            if messages[0]["content"] == llm_summary.CHUNK_SYSTEM_PROMPT:
                return json.dumps({
                    "highlights": [], "chapters": [], "tools": [],
                    "entities": [
                        {"type": "company", "name": "DeepSeek", "evidence": "DeepSeek",
                         "t": 0, "score": 90},
                        {"type": "company", "name": "深度求索", "evidence": "深度求索",
                         "t": 10, "score": 80},
                        {"type": "tool", "name": "剪映", "evidence": "剪映",
                         "t": 20, "score": 70},
                        {"type": "tool", "name": "Whisper", "evidence": "Whisper",
                         "t": 30, "score": 60},
                        {"type": "term", "name": "模型", "evidence": "模型",
                         "t": 40, "score": 99},
                    ],
                    "digest": "本段摘要",
                }, ensure_ascii=False), "mock", "test"
            return self._final_payload(), "mock", "test"

        def fake_search_many(queries, limit=3, max_total=8, budget_s=15.0):
            captured.append({"queries": list(queries), "limit": limit,
                             "max_total": max_total, "budget_s": budget_s})
            return []

        with mock.patch.object(llm_summary, "CHUNK_CHARS", 300), \
                mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm), \
                mock.patch.object(llm_summary.websearch, "search_many",
                                  side_effect=fake_search_many):
            result = llm_summary.summarize(self.vid, save=False)

        self.assertTrue(result["scoring"]["layered"])
        self.assertEqual(len(captured), 1)
        call = captured[0]
        self.assertEqual(call["limit"], 2, "单次查询条数保持原预算")
        self.assertEqual(call["max_total"], 4, "全局结果预算保持原值")
        self.assertEqual(len(call["queries"]), 3, "查询数不得超过 3 条")
        self.assertEqual(call["queries"], ["DeepSeek", "深度求索", "剪映"],
                         "中文实体必须进入检索，且按分数优先、term 不参与")
        self.assertTrue(any(re.search(r"[\u4e00-\u9fff]", q) for q in call["queries"]))

    def test_failed_map_falls_back_to_uniform_sample_with_head_middle_tail(self):
        self._segments(200, prefix="长文本" + "内容" * 55)
        final_prompts = []

        def fake_llm(messages, timeout=180, json_mode=True):
            if messages[0]["content"] == llm_summary.CHUNK_SYSTEM_PROMPT:
                raise llm_summary.SummarizeError("模拟单片失败")
            final_prompts.append(messages[1]["content"])
            return self._final_payload(), "mock", "test"

        with mock.patch.object(llm_summary, "CHUNK_CHARS", 300), \
                mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            result = llm_summary.summarize(self.vid, save=False)

        self.assertTrue(result["scoring"]["layered"])
        self.assertTrue(result["scoring"]["degraded"])
        prompt = final_prompts[0]
        for idx in (0, 100, 199):
            self.assertIn(f"第{idx:03d}段", prompt)

    def test_parse_prefers_outermost_object_wrapped_in_prose(self):
        """完整 JSON 前后带解释文字时，必须返回最外层对象，而不是最后出现的内层实体。"""
        payload = json.dumps({
            "overview": "完整概要",
            "highlights": [{"text": "要点", "t": 0, "score": 90}],
            "chapters": [{"title": "开始", "summary": "开始内容", "t": 0, "score": 90}],
            "entities": [{"type": "term", "name": "真实实体", "evidence": "真实实体",
                          "t": 0, "score": 90}],
            "tools": [], "takeaways": ["行动项"],
        }, ensure_ascii=False)
        data = llm_summary._parse_llm_json("好的，以下是整理结果：\n" + payload + "\n以上，希望有帮助。")
        self.assertIsInstance(data, dict)
        self.assertEqual(data.get("overview"), "完整概要")
        self.assertEqual([e["name"] for e in data.get("entities") or []], ["真实实体"])

    def test_prose_wrapped_full_json_keeps_overview_without_retry(self):
        """正常总结不回退：前后废话 + 合法 JSON 仍按一次调用成功落库。"""
        self._segments(2)
        content = "以下是总结：\n" + self._final_payload() + "\n以上。"
        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=(content, "mock", "test")) as call:
            result = llm_summary.summarize(self.vid)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(result["scoring"]["parse_retries"], 0)
        self.assertEqual(result["overview"], "完整概要")
        self.assertEqual(db.get_summary(self.vid)["overview"], "完整概要")

    def test_invalid_summary_structure_retries_once_then_uses_valid_result(self):
        """非 dict / 缺 overview / 空白 overview 都算解析失败，进入既有的一次重试。"""
        self._segments(1)
        invalids = {
            "非对象": "[1, 2]",
            "缺 overview": '{"highlights": [{"text": "要点", "t": 0, "score": 90}]}',
            "空白 overview": '{"overview": "   ", "highlights": []}',
        }
        for label, bad in invalids.items():
            with self.subTest(label):
                with mock.patch.object(
                        llm_summary, "_call_llm",
                        side_effect=[(bad, "mock", "test"),
                                     (self._final_payload(), "mock", "test")]) as call:
                    result = llm_summary.summarize(self.vid)
                self.assertEqual(call.call_count, 2)
                self.assertEqual(result["scoring"]["parse_retries"], 1)
                self.assertEqual(result["overview"], "完整概要")
                self.assertEqual(db.get_summary(self.vid)["overview"], "完整概要")

    def test_invalid_summary_after_retry_raises_and_keeps_old_success(self):
        """解析成内层片段时重试；第二次仍不合法必须抛错，不得落空总结或覆盖旧成功总结。"""
        self._segments(1)
        self._summary("旧成功总结")
        inner = json.dumps({"type": "term", "name": "片段实体", "evidence": "片段实体",
                            "t": 0, "score": 90}, ensure_ascii=False)
        content = "整理如下：\n" + inner + "\n以上。"

        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=(content, "mock", "test")) as call:
            with self.assertRaises(llm_summary.SummarizeError):
                llm_summary.summarize(self.vid)
        self.assertEqual(call.call_count, 2, "解析不合法只允许一次重试，不得扩成多次")
        saved = db.get_summary(self.vid)
        self.assertEqual(saved["status"], "done")
        self.assertEqual(saved["overview"], "旧成功总结")

        with mock.patch.object(llm_summary, "_call_llm",
                               side_effect=[(content, "mock", "test")] * 2):
            with self.assertRaises(main.HTTPException) as caught:
                main.summarize(self.vid, force=True)
        self.assertEqual(caught.exception.status_code, 500)
        saved = db.get_summary(self.vid)
        self.assertEqual(saved["status"], "done")
        self.assertEqual(saved["overview"], "旧成功总结", "失败不得覆盖旧成功总结")
        self.assertTrue(saved["error"])

    def test_empty_map_result_degrades_to_uniform_sample(self):
        """Map 全返回空对象时不计成功，触发均匀采样降级而不是让 Reduce 面对空内容。"""
        self._segments(200, prefix="长文本" + "内容" * 55)
        final_prompts = []

        def fake_llm(messages, timeout=180, json_mode=True):
            if messages[0]["content"] == llm_summary.CHUNK_SYSTEM_PROMPT:
                return "{}", "mock", "test"
            final_prompts.append(messages[1]["content"])
            return self._final_payload(), "mock", "test"

        with mock.patch.object(llm_summary, "CHUNK_CHARS", 300), \
                mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            result = llm_summary.summarize(self.vid, save=False)

        self.assertTrue(result["scoring"]["layered"])
        self.assertTrue(result["scoring"]["degraded"])
        self.assertEqual(result["scoring"]["chunks_ok"], 0)
        self.assertGreater(result["scoring"]["chunks_total"], 0)
        prompt = final_prompts[0]
        for idx in (0, 100, 199):
            self.assertIn(f"第{idx:03d}段", prompt)

    def test_uniform_sample_char_budget_preserves_last_segment(self):
        self._segments(200, prefix="长文本" + "内容" * 80)
        segs = db.get_timeline(self.vid)["segments"]
        sampled = llm_summary._uniform_sample_text(segs)
        self.assertLessEqual(len(sampled), 28000)
        self.assertIn("第000段", sampled)
        self.assertIn("第199段", sampled)
        self.assertIn("降级采样", sampled)


class SharedRedirectLoopbackTest(unittest.TestCase):
    """http_redirect 共享实现的本地回环行为：只连 127.0.0.1，不产生外网请求。"""

    def _serve(self, handler):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def _post(self, url):
        request = urllib.request.Request(
            url,
            data=b'{"model":"m"}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        request.add_unredirected_header("Authorization", "Bearer test-key")
        return request

    def test_same_origin_post_302_get_keeps_auth_and_drops_content_length(self):
        posts, gets = [], []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                posts.append({key.lower(): value for key, value in self.headers.items()})
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                self.send_response(302)
                self.send_header("Location", "/moved")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                gets.append({key.lower(): value for key, value in self.headers.items()})
                if "content-length" in gets[-1]:
                    body, status = b'{"error":"GET must not carry Content-Length"}', 400
                else:
                    body, status = b'{"ok":true}', 200
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        port = self._serve(Handler)
        response = http_redirect.open_same_origin(
            self._post(f"http://127.0.0.1:{port}/v1/chat/completions"), 5)
        try:
            body = response.read()
        finally:
            response.close()

        self.assertEqual(json.loads(body), {"ok": True})
        self.assertEqual(len(posts), 1, "POST 只应发送一次")
        self.assertEqual(len(gets), 1, "302 后只应跟一跳同源 GET")
        self.assertEqual(posts[0].get("authorization"), "Bearer test-key")
        self.assertNotIn("content-length", gets[0],
                         "POST 转 GET 后不得继承旧请求的 Content-Length")
        self.assertEqual(gets[0].get("authorization"), "Bearer test-key",
                         "同源重定向必须保留 Authorization")

    def test_cross_port_redirect_is_refused_before_second_hop(self):
        hits = []

        class SecondHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                hits.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        second_port = self._serve(SecondHandler)

        class FirstHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{second_port}/moved")
                self.send_header("Content-Length", "0")
                self.end_headers()

        first_port = self._serve(FirstHandler)
        with self.assertRaises(http_redirect.RedirectRefused) as caught:
            http_redirect.open_same_origin(
                self._post(f"http://127.0.0.1:{first_port}/v1/chat/completions"), 5)

        self.assertEqual(caught.exception.target,
                         f"http://127.0.0.1:{second_port}/moved")
        self.assertEqual(hits, [], "跨端口目标不得收到任何请求")


class SummaryRoundFenceTest(unittest.TestCase):
    """总结轮次栅栏：重处理/重建开始新轮次后，旧轮次的迟到结果不得落库为新结果。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-summary-fence-")
        self.addCleanup(self.temp.cleanup)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        self.addCleanup(self._restore_db)
        db.init()
        db.save_settings({"web_search": False})
        self.vid = db.create_video("local://summary-fence-" + self.id(), "local")
        db.update(self.vid, status="done", title="总结轮次栅栏测试")

    def _restore_db(self):
        db.DB_PATH = self.old_db_path

    def _segments(self, count=1, start=0.0, prefix="内容"):
        for idx in range(count):
            db.append_segment(self.vid, {
                "start": start + idx * 2, "end": start + idx * 2 + 1,
                "text": f"第{idx:03d}段 {prefix}",
            }, idx)

    def test_stale_manual_summarize_returns_conflict_and_persists_nothing(self):
        self._segments(1)
        stale = {"status": "done", "model": "old-model", "provider": "test",
                 "overview": "旧轮次总结", "highlights": [], "chapters": [], "entities": [],
                 "tools": [], "takeaways": [], "sources": [], "scoring": {}}

        def regenerate(vid):
            db.backup_results(vid)          # 总结进行中任务被重新处理，轮次已前进
            return dict(stale)

        with mock.patch.object(llm_summary, "summarize", side_effect=regenerate) as generate:
            with self.assertRaises(main.HTTPException) as caught:
                main.summarize(self.vid)

        self.assertEqual(caught.exception.status_code, 409)
        generate.assert_called_once_with(self.vid)
        self.assertIsNone(db.get_summary(self.vid))

    def test_stale_summary_attempt_cannot_overwrite_new_round(self):
        self._segments(1, prefix="旧轮次")
        db.start_summary(self.vid, "2026-11-29 10:00:00")
        old_epoch = db.summary_attempt_epoch(self.vid)
        self.assertEqual(old_epoch, 0)

        db.backup_results(self.vid)                  # 新轮次开始：清空总结、轮次递增
        self._segments(1, start=10.0, prefix="新轮次")
        self.assertTrue(db.start_summary(self.vid, "2026-12-01 09:00:00"))
        new_epoch = db.summary_attempt_epoch(self.vid)
        self.assertGreater(new_epoch, old_epoch)
        self.assertTrue(db.save_summary(self.vid, {
            "status": "done", "model": "new-model", "provider": "test",
            "overview": "新轮次总结", "highlights": [], "chapters": [], "entities": [],
            "tools": [], "takeaways": [], "sources": [], "scoring": {},
            "epoch": new_epoch,
        }))

        # 迟到的旧轮次成功结果与失败记录都不能落库
        self.assertFalse(db.save_summary(self.vid, {
            "status": "done", "model": "old-model", "provider": "test",
            "overview": "旧轮次总结", "epoch": old_epoch,
        }))
        self.assertFalse(db.save_summary(self.vid, {
            "status": "failed", "error": "旧轮次错误", "epoch": old_epoch,
        }))

        saved = db.get_summary(self.vid)
        self.assertEqual(saved["overview"], "新轮次总结")
        self.assertEqual(saved["status"], "done")
        self.assertEqual(saved["error"], "")
        self.assertEqual(saved["started_at"], "2026-12-01 09:00:00")

    def test_summarize_that_starts_after_reprocess_is_conflict(self):
        self._segments(1)
        real_lock = llm_summary.summary_lock

        def racing_lock(vid):
            db.backup_results(vid)      # 请求进入后、真正开始总结前任务被重新处理
            return real_lock(vid)

        with mock.patch.object(llm_summary, "summary_lock", side_effect=racing_lock), \
                mock.patch.object(llm_summary, "summarize") as generate:
            with self.assertRaises(main.HTTPException) as caught:
                main.summarize(self.vid)

        self.assertEqual(caught.exception.status_code, 409)
        generate.assert_not_called()
        self.assertIsNone(db.get_summary(self.vid))

    def test_inflight_llm_result_is_dropped_when_round_moves_on(self):
        self._segments(1)
        db.start_summary(self.vid, "2026-11-29 10:00:00")
        old_epoch = db.summary_attempt_epoch(self.vid)

        def fake_llm(messages, timeout=180, json_mode=True):
            db.backup_results(self.vid)     # LLM 在途时任务被重新处理，轮次已前进
            return SummaryTest._final_payload(), "mock", "test"

        with mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            result = llm_summary.summarize(self.vid)

        # 本次计算产物照常返回（供调用方判定），但旧轮次结果绝不落库
        self.assertEqual(result["overview"], "完整概要")
        self.assertIsNone(db.get_summary(self.vid))
        db.save_summary(self.vid, {"status": "failed", "error": "旧轮次失败",
                                   "epoch": old_epoch})
        self.assertIsNone(db.get_summary(self.vid))

    def test_current_round_summary_still_persists(self):
        self._segments(1)
        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=(SummaryTest._final_payload(), "mock", "test")):
            result = main.summarize(self.vid)
        self.assertEqual(result["status"], "done")
        saved = db.get_summary(self.vid)
        self.assertEqual(saved["status"], "done")
        self.assertTrue(saved["overview"])


class LayeredInputBudgetTest(unittest.TestCase):
    """总结输入预算：分层必须按字幕转写+画面文字+画面语义总量触发，三个通道都进入 Map。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-summary-budget-")
        self.addCleanup(self.temp.cleanup)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        self.addCleanup(setattr, db, "DB_PATH", self.old_db_path)
        db.init()
        db.save_settings({"web_search": False})
        self.vid = db.create_video("local://summary-budget-" + self.id(), "local")
        db.update(self.vid, status="done", title="输入预算测试")

    _final_payload = staticmethod(SummaryTest._final_payload)

    @staticmethod
    def _chunk_start(messages):
        return int(re.search(r"起点 (\d+)s", messages[1]["content"]).group(1))

    def test_long_ocr_alone_triggers_map_reduce(self):
        blocks = [{"start": float(i), "end": float(i + 1),
                   "text": f"画面文字第{i:04d}块 " + "识别内容" * 12, "score": 0.9}
                  for i in range(500)]
        db.save_ocr(self.vid, blocks)
        map_prompts, final_prompts = [], []

        def fake_llm(messages, timeout=180, json_mode=True):
            if messages[0]["content"] == llm_summary.CHUNK_SYSTEM_PROMPT:
                map_prompts.append(messages[1]["content"])
                return json.dumps({"highlights": [], "chapters": [], "entities": [], "tools": [],
                                   "digest": f"OCR段摘要@{self._chunk_start(messages)}"},
                                  ensure_ascii=False), "mock", "test"
            final_prompts.append(messages[1]["content"])
            return self._final_payload(), "mock", "test"

        with mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            result = llm_summary.summarize(self.vid, save=False)

        self.assertTrue(result["scoring"]["layered"])
        self.assertGreater(len(map_prompts), 1)
        joined = "\n".join(map_prompts)
        self.assertIn("画面文字第0000块", joined)
        self.assertIn("画面文字第0499块", joined)
        prompt = final_prompts[0]
        self.assertIn("OCR段摘要@", prompt)
        # OCR 已由 Map 覆盖，不得再把全部原文堆进 Reduce。
        self.assertNotIn("画面文字第0499块", prompt)

    def test_pure_visual_triggers_layered_map_and_reduce_keeps_digests(self):
        blocks = [{"start": float(i), "end": float(i + 1),
                   "text": f"画面语义第{i:04d}块 " + "画面内容" * 10,
                   "verbatim": f"画面原文第{i:04d}条", "frame": f"f_{i:04d}.jpg", "model": "test"}
                  for i in range(400)]
        db.save_visual(self.vid, blocks)
        map_prompts, final_prompts = [], []

        def fake_llm(messages, timeout=180, json_mode=True):
            if messages[0]["content"] == llm_summary.CHUNK_SYSTEM_PROMPT:
                map_prompts.append(messages[1]["content"])
                return json.dumps({"highlights": [], "chapters": [], "entities": [], "tools": [],
                                   "digest": f"视觉段摘要@{self._chunk_start(messages)}"},
                                  ensure_ascii=False), "mock", "test"
            final_prompts.append(messages[1]["content"])
            return self._final_payload(), "mock", "test"

        with mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            result = llm_summary.summarize(self.vid, save=False)

        self.assertTrue(result["scoring"]["layered"])
        self.assertGreater(len(map_prompts), 1)
        joined = "\n".join(map_prompts)
        self.assertIn("画面语义：", joined)
        self.assertIn("画面语义第0000块", joined)
        self.assertIn("画面语义第0399块", joined)
        self.assertIn("画面原文第0399条", joined)
        self.assertIn("f_0399.jpg", joined)
        prompt = final_prompts[0]
        digests = [f"视觉段摘要@{int(re.search(r'起点 (\d+)s', p).group(1))}" for p in map_prompts]
        for digest in digests:
            self.assertIn(digest, prompt)
        self.assertNotIn("画面语义第0399块", prompt)

    def test_map_synthesis_and_reduce_prompt_have_hard_size_cap(self):
        blocks = [{"start": float(i), "end": float(i + 1),
                   "text": f"画面第{i:04d}块 " + "长识别文字" * 20, "score": 0.9}
                  for i in range(4000)]
        db.save_ocr(self.vid, blocks)
        map_prompts, final_prompts = [], []

        def fake_llm(messages, timeout=180, json_mode=True):
            if messages[0]["content"] == llm_summary.CHUNK_SYSTEM_PROMPT:
                start = self._chunk_start(messages)
                map_prompts.append(messages[1]["content"])
                return json.dumps({
                    "digest": f"摘要{start}-" + "细" * 1200,
                    "highlights": [{"text": f"要点{start}-{k}-" + "点" * 250, "t": start, "score": 80}
                                   for k in range(6)],
                    "chapters": [{"title": f"章节{start}-{k}-" + "章" * 120,
                                  "summary": "节" * 400, "t": start, "score": 80} for k in range(3)],
                    "entities": [{"type": "term", "name": f"实体{start}-{k}",
                                  "evidence": "证" * 300, "t": start, "score": 80} for k in range(6)],
                    "tools": [f"工具{start}-{k}" for k in range(4)],
                }, ensure_ascii=False), "mock", "test"
            final_prompts.append(messages[1]["content"])
            return self._final_payload(), "mock", "test"

        with mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            result = llm_summary.summarize(self.vid, save=False)

        self.assertTrue(result["scoring"]["layered"])
        self.assertLessEqual(result["scoring"]["chunks_total"], llm_summary.MAX_CHUNKS)
        prompt = final_prompts[0]
        self.assertLessEqual(len(prompt), llm_summary.REDUCE_CHAR_BUDGET + 2000)
        first_start = min(int(re.search(r"起点 (\d+)s", p).group(1)) for p in map_prompts)
        last_start = max(int(re.search(r"起点 (\d+)s", p).group(1)) for p in map_prompts)
        self.assertIn(f"摘要{first_start}-", prompt)
        self.assertIn(f"摘要{last_start}-", prompt)
        self.assertNotIn("画面第3999块", prompt)

    def test_degraded_map_keeps_head_middle_tail_across_ocr_and_visual(self):
        db.save_ocr(self.vid, [{"start": float(i), "end": float(i + 1),
                                "text": f"画面{i:04d}块", "score": 0.9}
                               for i in range(2000)])
        db.save_visual(self.vid, [{"start": float(3000 + i), "end": float(3001 + i),
                                   "text": f"画面语义第{i:03d}块",
                                   "verbatim": f"视觉原文第{i:03d}条",
                                   "frame": f"f_v{i:03d}.jpg", "model": "test"}
                                  for i in range(200)])
        final_prompts = []

        def fake_llm(messages, timeout=180, json_mode=True):
            if messages[0]["content"] == llm_summary.CHUNK_SYSTEM_PROMPT:
                raise llm_summary.SummarizeError("模拟单片失败")
            final_prompts.append(messages[1]["content"])
            return self._final_payload(), "mock", "test"

        with mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            result = llm_summary.summarize(self.vid, save=False)

        self.assertTrue(result["scoring"]["layered"])
        self.assertTrue(result["scoring"]["degraded"])
        prompt = final_prompts[0]
        self.assertIn("画面0000块", prompt)
        self.assertIn("画面1000块", prompt)
        self.assertIn("画面语义第199块", prompt)
        self.assertIn("降级采样", prompt)

    def test_layered_map_entity_candidates_forward_url_to_reduce(self):
        blocks = [{"start": float(i), "end": float(i + 1),
                   "text": f"画面文字第{i:04d}块 " + "识别内容" * 12, "score": 0.9}
                  for i in range(500)]
        db.save_ocr(self.vid, blocks)
        final_prompts = []

        def fake_llm(messages, timeout=180, json_mode=True):
            if messages[0]["content"] == llm_summary.CHUNK_SYSTEM_PROMPT:
                start = self._chunk_start(messages)
                url = ("https://example.com/tool" if start == 0
                       else "javascript:alert(1)")
                return json.dumps({
                    "highlights": [], "chapters": [], "tools": [],
                    "entities": [{"type": "tool", "name": f"工具{start}",
                                  "evidence": "证据", "t": start, "score": 80,
                                  "url": url}],
                    "digest": f"摘要{start}",
                }, ensure_ascii=False), "mock", "test"
            final_prompts.append(messages[1]["content"])
            return self._final_payload(), "mock", "test"

        with mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            result = llm_summary.summarize(self.vid, save=False)

        self.assertTrue(result["scoring"]["layered"])
        prompt = final_prompts[0]
        self.assertIn("url=https://example.com/tool", prompt,
                      "分层路径的合法实体链接必须传给 Reduce")
        self.assertNotIn("javascript:", prompt,
                         "分层候选里的伪协议链接不得进入 Reduce")

    def test_short_mixed_content_stays_single_full_call(self):
        for i in range(100):
            db.append_segment(self.vid, {"start": float(i), "end": float(i + 1),
                                        "text": f"转写第{i:03d}段"}, i)
        db.save_ocr(self.vid, [{"start": float(i), "end": float(i + 1),
                                "text": f"画面第{i:03d}块", "score": 0.9} for i in range(100)])
        db.save_visual(self.vid, [{"start": float(200 + i), "end": float(201 + i),
                                   "text": f"视觉第{i:03d}块", "verbatim": f"原文{i:03d}",
                                   "frame": f"f_s{i:03d}.jpg", "model": "test"} for i in range(20)])
        final_prompts = []

        def fake_llm(messages, timeout=180, json_mode=True):
            self.assertNotEqual(messages[0]["content"], llm_summary.CHUNK_SYSTEM_PROMPT)
            final_prompts.append(messages[1]["content"])
            return self._final_payload(), "mock", "test"

        with mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
            result = llm_summary.summarize(self.vid, save=False)

        self.assertEqual(len(final_prompts), 1)
        self.assertFalse(result["scoring"]["layered"])
        prompt = final_prompts[0]
        for marker in ("转写第000段", "转写第050段", "转写第099段",
                       "画面第000块", "画面第099块", "视觉第019块", "原文019"):
            self.assertIn(marker, prompt)


class VisualSummaryInputTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-visual-summary-")
        self.addCleanup(self.temp.cleanup)
        self.old_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        self.addCleanup(setattr, db, "DB_PATH", self.old_db_path)
        db.init()
        db.save_settings({"web_search": False})
        self.vid = db.create_video("local://visual-summary-" + self.id(), "local")
        db.update(self.vid, status="done", title="视觉总结测试")

    _final_payload = staticmethod(SummaryTest._final_payload)

    def test_visual_only_video_can_be_summarized_without_asr(self):
        db.save_visual(self.vid, [{"start": 80.0, "end": 85.0, "text": "结尾给出真实结论",
                                   "verbatim": "真实结论", "frame": "f_00003.jpg", "model": "test"}])
        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=(self._final_payload(), "mock", "test")):
            result = llm_summary.summarize(self.vid, save=False)
        self.assertEqual(result["overview"], "完整概要")

    def test_prompt_keeps_tail_ocr_and_visual_evidence(self):
        db.save_ocr(self.vid, [{"start": float(i), "end": float(i + 1),
                                "text": f"画面第{i:03d}块", "score": 0.9}
                               for i in range(130)])
        db.save_visual(self.vid, [{"start": 200.0, "end": 205.0, "text": "尾部画面语义",
                                   "verbatim": "尾部原文", "frame": "f_00130.jpg", "model": "test"}])
        prompt, _ = llm_summary._build_prompt(self.vid)
        self.assertIn("画面第129块", prompt)
        self.assertIn("尾部画面语义", prompt)
        self.assertIn("尾部原文", prompt)


if __name__ == "__main__":
    unittest.main()
