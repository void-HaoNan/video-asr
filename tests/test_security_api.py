# -*- coding: utf-8 -*-
"""HTTP 与设置安全回归：Host/Origin 中间件、本地媒体白名单、设置校验、密钥防御。

只使用临时 SQLite 与临时目录；中间件行为用无依赖 ASGI 调用直测，不启动服务、不联网。
"""
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import http.server
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import db
import http_redirect
import main
import secretbox
from starlette.datastructures import Headers
from starlette.middleware.trustedhost import TrustedHostMiddleware


class _CaptureApp:
    def __init__(self):
        self.called = False

    async def __call__(self, scope, receive, send):
        self.called = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def _scope(method="POST", headers=None, path="/api/x"):
    return {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": b"",
        "headers": headers or [],
        "scheme": "http",
        "server": ("127.0.0.1", 8000),
        "client": ("127.0.0.1", 12345),
    }


def _headers(messages, name):
    """全部同名响应头的值（大小写不敏感），用于断言 Vary 等可重复头。"""
    values = []
    for message in messages:
        if message.get("type") != "http.response.start":
            continue
        for key, value in message.get("headers", []):
            if key.decode("latin-1").lower() == name.lower():
                values.append(value.decode("latin-1"))
    return values


def _header(messages, name):
    values = _headers(messages, name)
    return values[0] if values else None


class _MiddlewareRunMixin:
    async def _collect(self, make, method="POST", headers=None, path="/api/x"):
        app = _CaptureApp()
        mw = make(app)
        scope = _scope(method=method, headers=headers, path=path)
        messages = []

        async def send(msg):
            messages.append(msg)

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        await mw(scope, receive, send)
        return messages, app.called

    async def _run(self, make, method="POST", headers=None, path="/api/x"):
        messages, called = await self._collect(
            make, method=method, headers=headers, path=path)
        status = messages[0]["status"] if messages else None
        return status, called


class MiddlewareRegistrationTest(unittest.TestCase):
    def test_trusted_host_registered_with_local_hosts(self):
        trusted = [e for e in main.app.user_middleware if e.cls is TrustedHostMiddleware]
        self.assertEqual(len(trusted), 1)
        self.assertEqual(set(trusted[0].kwargs["allowed_hosts"]), set(main.ALLOWED_HOSTS))

    def test_local_origin_middleware_registered(self):
        self.assertTrue(any(e.cls is main.LocalOriginMiddleware
                            for e in main.app.user_middleware))

    def test_security_headers_middleware_registered(self):
        self.assertTrue(any(e.cls is main.SecurityHeadersMiddleware
                            for e in main.app.user_middleware))


class SecurityHeadersBehaviorTest(unittest.IsolatedAsyncioTestCase, _MiddlewareRunMixin):
    async def test_framing_and_nosniff_headers_are_added(self):
        messages, called = await self._collect(
            lambda app: main.SecurityHeadersMiddleware(app), method="GET")
        self.assertTrue(called)
        self.assertEqual(_header(messages, "x-frame-options"), "DENY")
        self.assertEqual(_header(messages, "x-content-type-options"), "nosniff")
        self.assertIn("frame-ancestors 'none'",
                      _header(messages, "content-security-policy") or "")


class TrustedHostBehaviorTest(unittest.IsolatedAsyncioTestCase, _MiddlewareRunMixin):
    @staticmethod
    def _make(app):
        return TrustedHostMiddleware(app, allowed_hosts=main.ALLOWED_HOSTS)

    async def test_allows_loopback_hosts_with_or_without_port(self):
        for host in (b"127.0.0.1", b"127.0.0.1:8000", b"localhost", b"localhost:1234"):
            with self.subTest(host=host):
                status, called = await self._run(
                    self._make, method="GET", headers=[(b"host", host)])
                self.assertEqual(status, 200)
                self.assertTrue(called)

    async def test_rejects_foreign_host(self):
        status, called = await self._run(
            self._make, method="GET", headers=[(b"host", b"evil.example.com")])
        self.assertEqual(status, 400)
        self.assertFalse(called)


class OriginMiddlewareTest(unittest.IsolatedAsyncioTestCase, _MiddlewareRunMixin):
    @staticmethod
    def _make(app):
        return main.LocalOriginMiddleware(app)

    async def test_post_with_foreign_origin_rejected(self):
        status, called = await self._run(
            self._make, method="POST", headers=[(b"origin", b"https://evil.example.com")])
        self.assertEqual(status, 403)
        self.assertFalse(called)

    async def test_post_with_local_http_origin_allowed(self):
        for origin in (b"http://127.0.0.1:8000", b"http://localhost:8000",
                       b"https://127.0.0.1", b"https://localhost"):
            with self.subTest(origin=origin):
                status, called = await self._run(
                    self._make, method="POST", headers=[(b"origin", origin)])
                self.assertEqual(status, 200)
                self.assertTrue(called)

    async def test_post_without_origin_stays_usable_for_cli(self):
        status, called = await self._run(self._make, method="POST", headers=[])
        self.assertEqual(status, 200)
        self.assertTrue(called)

    async def test_cross_site_fetch_rejected_even_without_origin(self):
        status, called = await self._run(
            self._make, method="POST", headers=[(b"sec-fetch-site", b"cross-site")])
        self.assertEqual(status, 403)
        self.assertFalse(called)

    async def test_same_origin_and_same_site_allowed(self):
        for site in (b"same-origin", b"same-site", b"none"):
            with self.subTest(site=site):
                status, called = await self._run(
                    self._make, method="POST", headers=[(b"sec-fetch-site", site)])
                self.assertEqual(status, 200)
                self.assertTrue(called)

    async def test_null_origin_rejected(self):
        status, called = await self._run(
            self._make, method="POST", headers=[(b"origin", b"null")])
        self.assertEqual(status, 403)
        self.assertFalse(called)

    async def test_put_patch_delete_also_filtered(self):
        for method in ("PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                status, called = await self._run(
                    self._make, method=method,
                    headers=[(b"origin", b"https://evil.example.com")])
                self.assertEqual(status, 403)
                self.assertFalse(called)

    async def test_get_never_filtered_by_origin(self):
        status, called = await self._run(
            self._make, method="GET",
            headers=[(b"origin", b"https://evil.example.com"),
                     (b"sec-fetch-site", b"cross-site")])
        self.assertEqual(status, 200)
        self.assertTrue(called)


class ExtensionOriginTest(unittest.IsolatedAsyncioTestCase, _MiddlewareRunMixin):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-extension-security-")
        self.addCleanup(self.temp.cleanup)
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "app.db")
        self.addCleanup(setattr, db, "DB_PATH", self.old_path)
        db.init()
        self.origin = "chrome-extension://" + "a" * 32

    @staticmethod
    def _make(app):
        return main.LocalOriginMiddleware(app)

    async def test_unpaired_extension_write_is_rejected(self):
        status, called = await self._run(self._make, headers=[
            (b"origin", self.origin.encode()), (b"sec-fetch-site", b"cross-site")])
        self.assertEqual(status, 403)
        self.assertFalse(called)

    async def test_unpaired_write_403_carries_exact_cors_origin(self):
        """未配对的 403 必须带回精确 Origin，浏览器才能把“插件未配对”读给用户。"""
        messages, called = await self._collect(self._make, headers=[
            (b"origin", self.origin.encode()), (b"sec-fetch-site", b"cross-site")])

        self.assertEqual(messages[0]["status"], 403)
        self.assertFalse(called)
        self.assertEqual(_header(messages, "access-control-allow-origin"), self.origin)
        self.assertIn("origin", " ".join(_headers(messages, "vary")).lower())
        body = json.loads(b"".join(m.get("body", b"") for m in messages
                                   if m.get("type") == "http.response.body").decode("utf-8"))
        self.assertEqual(body["detail"], "插件未配对")

    async def test_unpaired_options_403_carries_exact_cors_origin(self):
        messages, called = await self._collect(
            self._make, method="OPTIONS", headers=[(b"origin", self.origin.encode())])

        self.assertEqual(messages[0]["status"], 403)
        self.assertFalse(called)
        self.assertEqual(_header(messages, "access-control-allow-origin"), self.origin)
        # 预检需要的放行声明一并带上，否则浏览器只报 CORS 失败、读不到 403 正文
        self.assertIn("POST", _header(messages, "access-control-allow-methods") or "")
        self.assertIn("Authorization", _header(messages, "access-control-allow-headers") or "")
        self.assertIn("origin", " ".join(_headers(messages, "vary")).lower())

    async def test_foreign_origin_403_never_gets_cors_allow_origin(self):
        """只对插件 Origin 回显；普通跨站来源不得借 403 获得 CORS 放行。"""
        messages, _ = await self._collect(
            self._make, headers=[(b"origin", b"https://evil.example.com")])

        self.assertEqual(messages[0]["status"], 403)
        self.assertIsNone(_header(messages, "access-control-allow-origin"))

    async def test_get_is_not_granted_cors_by_unpaired_origin(self):
        """GET 不受 Origin 过滤，也不得因为带插件 Origin 就新增 CORS 放行。"""
        messages, called = await self._collect(
            self._make, method="GET", headers=[(b"origin", self.origin.encode())])

        self.assertEqual(messages[0]["status"], 200)
        self.assertTrue(called)
        self.assertIsNone(_header(messages, "access-control-allow-origin"))

    async def test_paired_success_cors_is_unchanged(self):
        db.save_settings({"extension_token": "paired-token", "extension_origin": self.origin})
        messages, called = await self._collect(self._make, headers=[
            (b"origin", self.origin.encode()), (b"sec-fetch-site", b"cross-site"),
            (b"authorization", b"Bearer paired-token")])

        self.assertEqual(messages[0]["status"], 200)
        self.assertTrue(called)
        self.assertEqual(_header(messages, "access-control-allow-origin"), self.origin)
        self.assertEqual(_header(messages, "access-control-allow-headers"),
                         "Authorization, Content-Type")

    async def test_paired_options_is_200_with_cors(self):
        db.save_settings({"extension_token": "paired-token", "extension_origin": self.origin})
        messages, called = await self._collect(
            self._make, method="OPTIONS", headers=[
                (b"origin", self.origin.encode()),
                (b"authorization", b"Bearer paired-token")])

        self.assertEqual(messages[0]["status"], 200)
        self.assertFalse(called)
        self.assertEqual(_header(messages, "access-control-allow-origin"), self.origin)

    async def test_pair_path_error_response_keeps_cors(self):
        """配对路径的错误响应（错误码/无效码）同样带 CORS，插件才能读到原因。"""
        async def rejecting_app(scope, receive, send):
            await send({"type": "http.response.start", "status": 403, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})

        messages = []

        async def send(message):
            messages.append(message)

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        await main.LocalOriginMiddleware(rejecting_app)(
            _scope(method="POST", path="/api/extension/pair",
                   headers=[(b"origin", self.origin.encode())]), receive, send)

        self.assertEqual(messages[0]["status"], 403)
        self.assertEqual(_header(messages, "access-control-allow-origin"), self.origin)

    async def test_paired_origin_requires_correct_bearer_token(self):
        db.save_settings({"extension_token": "paired-token", "extension_origin": self.origin})
        headers = [(b"origin", self.origin.encode()), (b"sec-fetch-site", b"cross-site"),
                   (b"authorization", b"Bearer paired-token")]
        status, called = await self._run(self._make, headers=headers)
        self.assertEqual(status, 200)
        self.assertTrue(called)
        status, called = await self._run(self._make, headers=[
            (b"origin", self.origin.encode()), (b"authorization", b"Bearer wrong")])
        self.assertEqual(status, 403)
        self.assertFalse(called)

    async def test_pair_route_reaches_token_validation(self):
        status, called = await self._run(self._make, path="/api/extension/pair", headers=[
            (b"origin", self.origin.encode()), (b"sec-fetch-site", b"cross-site")])
        self.assertEqual(status, 200)
        self.assertTrue(called)

    async def test_non_ascii_bearer_is_rejected_not_crashed(self):
        db.save_settings({"extension_token": "paired-token", "extension_origin": self.origin})
        for value in ("Bearer 密钥", "Bearer sk-密钥-123", "Bearer " + "é" * 5):
            with self.subTest(value=value):
                status, called = await self._run(self._make, headers=[
                    (b"origin", self.origin.encode()),
                    (b"authorization", value.encode("utf-8"))])
                self.assertEqual(status, 403)
                self.assertFalse(called)

    async def test_non_ascii_bearer_never_breaks_paired_ascii_token(self):
        db.save_settings({"extension_token": "paired-token", "extension_origin": self.origin})
        status, called = await self._run(self._make, headers=[
            (b"origin", self.origin.encode()),
            (b"authorization", b"Bearer paired-token")])
        self.assertEqual(status, 200)
        self.assertTrue(called)

    def test_pairing_token_is_shown_once_and_origin_is_recorded(self):
        generated = main.generate_extension_token()
        token = generated["token"]
        self.assertNotEqual(db.get_settings()["extension_token"], token)
        request = mock.Mock(headers={"origin": self.origin})
        result = main.pair_extension(main.ExtensionPairReq(token=token), request)
        self.assertTrue(result["ok"])
        self.assertEqual(db.get_setting("extension_origin"), self.origin)
        with self.assertRaises(main.HTTPException):
            main.pair_extension(main.ExtensionPairReq(token="wrong"), request)


class _SecurityDbTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-sec-")
        self.addCleanup(self.temp.cleanup)
        self.old_db_path = db.DB_PATH
        self.old_base = main.BASE
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        main.BASE = self.temp.name
        self.addCleanup(self._restore)
        db.init()

    def _restore(self):
        db.DB_PATH = self.old_db_path
        main.BASE = self.old_base

    def _put(self, values):
        return main.put_settings(main.SettingsReq(values=values))

    def _stored(self, key):
        with db.conn() as c:
            return c.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone()


class ExtensionPairingTest(_SecurityDbTest):
    """配对码真正一次性：新码作废旧配对，配对成功即清码并保留 Bearer token 与 Origin。"""
    origin = "chrome-extension://" + "b" * 32
    other = "chrome-extension://" + "c" * 32

    def _request(self, origin=None):
        return mock.Mock(headers={"origin": self.origin if origin is None else origin})

    def _pair(self, code, origin=None):
        return main.pair_extension(main.ExtensionPairReq(token=code), self._request(origin))

    def _paired(self, origin, token):
        return main._paired_extension(origin, Headers({"authorization": f"Bearer {token}"}))

    def test_pair_code_is_single_use(self):
        code = main.generate_extension_token()["token"]
        self.assertTrue(self._pair(code)["ok"])
        self.assertEqual(db.get_setting("extension_origin"), self.origin)
        self.assertEqual(db.get_setting("extension_pair_code"), "")
        self.assertEqual(db.get_setting("extension_token"), code)   # Bearer token 保留
        self.assertTrue(self._paired(self.origin, code))

        with self.assertRaises(main.HTTPException) as caught:
            self._pair(code, self.other)
        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(db.get_setting("extension_origin"), self.origin)

    def test_regenerating_before_use_invalidates_unused_code(self):
        first = main.generate_extension_token()["token"]
        second = main.generate_extension_token()["token"]
        self.assertNotEqual(first, second)
        with self.assertRaises(main.HTTPException) as caught:
            self._pair(first)
        self.assertEqual(caught.exception.status_code, 403)
        self.assertTrue(self._pair(second)["ok"])

    def test_new_code_invalidates_previous_pairing_and_code(self):
        first = main.generate_extension_token()["token"]
        self._pair(first)
        second = main.generate_extension_token()["token"]

        self.assertNotEqual(first, second)
        self.assertEqual(db.get_setting("extension_origin"), "")
        self.assertFalse(self._paired(self.origin, first))
        with self.assertRaises(main.HTTPException) as caught:
            self._pair(first)
        self.assertEqual(caught.exception.status_code, 403)
        self.assertTrue(self._pair(second)["ok"])
        self.assertTrue(self._paired(self.origin, second))

    def test_wrong_origin_does_not_consume_pair_code(self):
        code = main.generate_extension_token()["token"]
        for bad in ("https://evil.example.com", "", "chrome-extension://" + "z" * 32):
            with self.subTest(origin=bad):
                with self.assertRaises(main.HTTPException) as caught:
                    self._pair(code, bad)
                self.assertEqual(caught.exception.status_code, 403)
                self.assertEqual(db.get_setting("extension_pair_code"), code)
        self.assertTrue(self._pair(code)["ok"])

    def test_non_ascii_pair_code_is_403(self):
        main.generate_extension_token()
        with self.assertRaises(main.HTTPException) as caught:
            self._pair("配对码-密钥")
        self.assertEqual(caught.exception.status_code, 403)
        self.assertNotEqual(db.get_setting("extension_pair_code"), "")

    def test_pair_without_generated_code_is_403(self):
        with self.assertRaises(main.HTTPException) as caught:
            self._pair("anything")
        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(db.get_setting("extension_origin"), "")

    def test_concurrent_pair_requests_consume_code_once(self):
        code = main.generate_extension_token()["token"]
        barrier = threading.Barrier(2)
        results, errors = [], []

        def run():
            barrier.wait(10)
            try:
                results.append(self._pair(code))
            except Exception as exc:        # noqa: BLE001 - 测试需要收集 HTTPException
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)

        self.assertFalse(any(thread.is_alive() for thread in threads), "配对请求未在 20s 内结束")
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].status_code, 403)

    def test_put_settings_rejects_extension_control_keys(self):
        main.generate_extension_token()
        code = db.get_setting("extension_pair_code")
        db.save_settings({"extension_token": "keep-token",
                          "extension_origin": "chrome-extension://" + "d" * 32})

        for key, value in (("extension_token", "hijack-token"),
                           ("extension_origin", "chrome-extension://" + "e" * 32),
                           ("extension_pair_code", "injected-code")):
            with self.subTest(key=key):
                with self.assertRaises(main.HTTPException) as caught:
                    self._put({key: value})
                self.assertEqual(caught.exception.status_code, 400)

        self.assertEqual(db.get_setting("extension_token"), "keep-token")
        self.assertEqual(db.get_setting("extension_origin"), "chrome-extension://" + "d" * 32)
        self.assertEqual(db.get_setting("extension_pair_code"), code)

    def test_settings_read_never_exposes_pair_code(self):
        code = main.generate_extension_token()["token"]
        payload = json.dumps(db.get_settings(), ensure_ascii=False)
        self.assertNotIn("extension_pair_code", payload)
        self.assertNotIn(code, payload)


class SettingsValidationTest(_SecurityDbTest):
    def test_unknown_key_rejected_and_not_persisted(self):
        with self.assertRaises(main.HTTPException) as caught:
            self._put({"bogus": "x"})
        self.assertEqual(caught.exception.status_code, 400)
        self.assertNotIn("bogus", db.get_settings())
        self.assertIsNone(self._stored("bogus"))

    def test_secret_must_be_string(self):
        for key in db.SECRET_SETTINGS:
            with self.subTest(key=key):
                with self.assertRaises(main.HTTPException) as caught:
                    self._put({key: 123})
                self.assertEqual(caught.exception.status_code, 400)
                self.assertIsNone(self._stored(key))

    def test_string_keys_must_be_string(self):
        for key, bad in (("provider", 1), ("api_base", ["https://x"]),
                         ("model", {"a": 1}), ("asr_backend", None),
                         ("asr_doubao_resource_id", False)):
            with self.subTest(key=key):
                with self.assertRaises(main.HTTPException) as caught:
                    self._put({key: bad})
                self.assertEqual(caught.exception.status_code, 400)
                self.assertIsNone(self._stored(key))

    def test_bool_keys_must_be_bool(self):
        for key in ("web_search", "ocr_enabled"):
            for bad in ("yes", 1, None):
                with self.subTest(key=key, bad=bad):
                    with self.assertRaises(main.HTTPException) as caught:
                        self._put({key: bad})
                    self.assertEqual(caught.exception.status_code, 400)
                    self.assertIsNone(self._stored(key))

    def test_api_base_requires_https_or_local_http(self):
        for bad in ("http://evil.example.com/v1", "ftp://x", "api.deepseek.com/v1",
                    "https://", "http://"):
            with self.subTest(bad=bad):
                with self.assertRaises(main.HTTPException) as caught:
                    self._put({"api_base": bad})
                self.assertEqual(caught.exception.status_code, 400)
                self.assertIsNone(self._stored("api_base"))
        for good in ("https://api.deepseek.com/v1", "http://127.0.0.1:8000/v1",
                     "http://localhost/v1"):
            self._put({"api_base": good})
            self.assertEqual(db.get_setting("api_base"), good)

    def test_asr_backend_whitelist(self):
        with self.assertRaises(main.HTTPException) as caught:
            self._put({"asr_backend": "gpt"})
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIsNone(self._stored("asr_backend"))
        self._put({"asr_backend": "doubao"})
        self.assertEqual(db.get_setting("asr_backend"), "doubao")

    def test_string_length_limit(self):
        with self.assertRaises(main.HTTPException) as caught:
            self._put({"model": "x" * (main.MAX_SETTING_STR_LEN + 1)})
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIsNone(self._stored("model"))

    def test_task_preset_whitelist_and_expands_to_switches(self):
        for bad in ("bogus", "", "字幕转写", None):
            with self.subTest(bad=bad):
                with self.assertRaises(main.HTTPException) as caught:
                    self._put({"task_preset": bad})
                self.assertEqual(caught.exception.status_code, 400)
                self.assertIsNone(self._stored("task_preset"))
        result = self._put({"task_preset": "full"})
        self.assertEqual(result["task_preset"], "full")
        for key in ("asr_enabled", "ocr_enabled", "vision_enabled", "diarization_enabled"):
            self.assertTrue(result[key])
            self.assertTrue(db.get_setting(key))

    def test_switch_save_rejects_all_modes_off_after_merge_and_saves_nothing(self):
        db.save_settings({"api_key": "sk-keep"})
        with self.assertRaises(main.HTTPException) as caught:
            self._put({"model": "changed-model", "api_key": "__CLEAR__",
                       "asr_enabled": False, "ocr_enabled": False,
                       "vision_enabled": False})
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn("不能同时关闭", caught.exception.detail)
        self.assertEqual(db.get_setting("model"), db.DEFAULT_SETTINGS["model"])
        self.assertEqual(db.get_setting("api_key"), "sk-keep")
        self.assertTrue(db.get_setting("asr_enabled"))
        self.assertTrue(db.get_setting("ocr_enabled"))
        self.assertFalse(db.get_setting("vision_enabled"))
        self.assertEqual(db.get_setting("task_preset"), "asr_ocr")

    def test_partial_switch_save_cannot_close_the_last_mode(self):
        # 先保存一个只剩画面语义开启的合法组合，再用部分字段关掉最后一项。
        self._put({"asr_enabled": False, "ocr_enabled": False,
                   "vision_enabled": True, "diarization_enabled": False})
        with self.assertRaises(main.HTTPException) as caught:
            self._put({"vision_enabled": False})
        self.assertEqual(caught.exception.status_code, 400)
        self.assertTrue(db.get_setting("vision_enabled"))
        self.assertFalse(db.get_setting("asr_enabled"))
        self.assertFalse(db.get_setting("ocr_enabled"))

    def test_switch_save_rejects_diarization_without_asr_after_merge(self):
        with self.assertRaises(main.HTTPException) as caught:
            self._put({"model": "changed-model", "asr_enabled": False,
                       "diarization_enabled": True})
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn("不能启用说话人分离", caught.exception.detail)
        self.assertEqual(db.get_setting("model"), db.DEFAULT_SETTINGS["model"])
        self.assertTrue(db.get_setting("asr_enabled"))
        self.assertFalse(db.get_setting("diarization_enabled"))
        self.assertEqual(db.get_setting("task_preset"), "asr_ocr")

    def test_switch_save_derives_task_preset(self):
        self._put({"asr_enabled": False, "ocr_enabled": True,
                   "vision_enabled": True, "diarization_enabled": False})
        self.assertEqual(db.get_setting("task_preset"), "ocr_vision")
        self._put({"asr_enabled": True, "ocr_enabled": True,
                   "vision_enabled": True, "diarization_enabled": False})
        self.assertEqual(db.get_setting("task_preset"), "custom")

    def test_custom_preset_keeps_existing_switches(self):
        before = {key: db.get_setting(key)
                  for key in ("asr_enabled", "ocr_enabled",
                              "vision_enabled", "diarization_enabled")}
        result = self._put({"task_preset": "custom"})
        self.assertEqual(result["task_preset"], "custom")
        for key, value in before.items():
            self.assertEqual(db.get_setting(key), value)

    def test_valid_save_round_trips_and_masks_secret(self):
        result = self._put({"provider": "openai", "web_search": False,
                            "api_key": "sk-abcdef123456"})
        self.assertEqual(result["provider"], "openai")
        self.assertFalse(result["web_search"])
        self.assertIn("***", result["api_key"])
        self.assertEqual(db.get_setting("api_key"), "sk-abcdef123456")

    def test_clear_and_mask_do_not_overwrite_secret(self):
        db.save_settings({"api_key": "sk-original", "asr_doubao_key": "dk-original"})
        self._put({"api_key": "sk-abc***3456", "asr_doubao_key": ""})
        self.assertEqual(db.get_setting("api_key"), "sk-original")
        self.assertEqual(db.get_setting("asr_doubao_key"), "dk-original")
        self._put({"api_key": "__CLEAR__"})
        self.assertFalse(db.has_setting("api_key"))


class SettingsAtomicityTest(_SecurityDbTest):
    def _legacy_invalid_options(self):
        """模拟历史库里的非法组合：四项全关，且与 task_preset=custom 同时存在。"""
        db.save_settings({"asr_enabled": False, "ocr_enabled": False,
                          "vision_enabled": False, "diarization_enabled": False,
                          "task_preset": "custom", "api_key": "sk-legacy",
                          "model": "legacy-model"})

    def test_legacy_invalid_options_do_not_block_unrelated_save(self):
        self._legacy_invalid_options()

        result = self._put({"model": "new-model"})
        self.assertEqual(result["model"], "new-model")

        self._put({"api_key": "__CLEAR__"})
        self.assertFalse(db.has_setting("api_key"))
        self.assertEqual(db.get_setting("model"), "new-model")

        # 但只要请求本身触及组合，仍然必须拦截，历史库不能被“放行”成新写入。
        with self.assertRaises(main.HTTPException) as caught:
            self._put({"ocr_enabled": False})
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn("不能同时关闭", caught.exception.detail)

    def test_concurrent_partial_switch_saves_keep_task_preset_consistent(self):
        entered, release = threading.Event(), threading.Event()
        real_save = db.save_settings
        results, errors = [], []

        def slow_save(values):
            if values.get("model") == "slow-branch":
                entered.set()
                release.wait(5)
            return real_save(values)

        def request(values):
            try:
                results.append(main.put_settings(main.SettingsReq(values=values)))
            except Exception as exc:      # noqa: BLE001 - 测试需要收集 HTTPException
                errors.append(exc)

        slow = threading.Thread(target=request, args=(
            {"ocr_enabled": False, "model": "slow-branch"},))
        fast = threading.Thread(target=request, args=({"vision_enabled": True},))
        fast_started = False
        with mock.patch.object(db, "save_settings", side_effect=slow_save):
            slow.start()
            try:
                self.assertTrue(entered.wait(5), "慢保存未进入")
                fast.start()
                fast_started = True
                time.sleep(0.3)       # 无锁时 fast 会在 slow 落库前完成
            finally:
                release.set()
            slow.join(10)
            if fast_started:
                fast.join(10)

        self.assertFalse(slow.is_alive() or (fast_started and fast.is_alive()),
                         "并发保存未在 10s 内结束")
        self.assertEqual(errors, [])
        switches = {key: db.get_setting(key) for key in db.OPTION_KEYS}
        self.assertEqual(switches, {"asr_enabled": True, "ocr_enabled": False,
                                    "vision_enabled": True, "diarization_enabled": False})
        self.assertEqual(db.get_setting("task_preset"), db.preset_for_options(switches))

    def test_concurrent_clear_and_key_save_are_serializable(self):
        db.save_settings({"api_key": "sk-old", "model": "base-model"})
        entered, release = threading.Event(), threading.Event()
        real_clear = db.clear_setting
        errors = []

        def slow_clear(key):
            real_clear(key)
            if key == "api_key":
                entered.set()
                release.wait(5)

        def request(values):
            try:
                main.put_settings(main.SettingsReq(values=values))
            except Exception as exc:      # noqa: BLE001 - 测试需要收集 HTTPException
                errors.append(exc)

        clearing = threading.Thread(target=request, args=(
            {"api_key": "__CLEAR__", "model": "clear-branch"},))
        saving = threading.Thread(target=request, args=(
            {"api_key": "sk-new", "model": "key-branch"},))
        saving_started = False
        with mock.patch.object(db, "clear_setting", side_effect=slow_clear):
            clearing.start()
            try:
                self.assertTrue(entered.wait(5), "密钥清除未进入")
                saving.start()
                saving_started = True
                time.sleep(0.3)       # 无锁时另一个请求会插进清除与落库之间
            finally:
                release.set()
            clearing.join(10)
            if saving_started:
                saving.join(10)

        self.assertFalse(clearing.is_alive() or (saving_started and saving.is_alive()),
                         "并发保存未在 10s 内结束")
        self.assertEqual(errors, [])
        final = (db.get_setting("api_key"), db.get_setting("model"))
        # 只能是某一个请求的完整结果，不允许“清密钥”和“慢分支模型”混搭。
        self.assertIn(final, [("", "clear-branch"), ("sk-new", "key-branch")])


class ProviderApiSecurityTest(_SecurityDbTest):
    def test_providers_endpoint_has_no_secret_material(self):
        secret = "sk-provider-must-not-leak"
        db.save_settings({"api_key": secret})
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": secret}):
            payload = json.dumps(main.list_providers(), ensure_ascii=False)
        self.assertNotIn(secret, payload)
        for preset in main.list_providers()["providers"]:
            self.assertNotIn("api_key", preset)
            self.assertNotIn("api_key_set", preset)

    def test_models_rejects_invalid_base_without_network_or_settings_write(self):
        db.save_settings({"api_base": "https://saved.example.com/v1",
                          "api_key": "sk-saved", "model": "saved-model"})
        with mock.patch.object(main.urllib.request, "urlopen") as urlopen:
            result = main.list_models(main.SettingsReq(values={
                "api_base": "http://evil.example.com/v1", "api_key": "sk-draft"}))
        self.assertFalse(result["ok"])
        self.assertIn("api_base", result["error"])
        urlopen.assert_not_called()
        self.assertEqual(db.get_setting("api_base"), "https://saved.example.com/v1")
        self.assertEqual(db.get_setting("model"), "saved-model")
        self.assertEqual(db.get_setting("api_key"), "sk-saved")

    def test_models_error_response_does_not_echo_key(self):
        error = urllib.error.HTTPError(
            "https://api.example.com/v1/models", 401, "Unauthorized",
            {}, io.BytesIO(b'{"error":"sk-echoed-secret"}'))
        with mock.patch.object(main.urllib.request, "urlopen", side_effect=error):
            result = main.list_models(main.SettingsReq(values={
                "api_base": "https://api.example.com/v1",
                "api_key": "sk-echoed-secret"}))
        self.assertFalse(result["ok"])
        self.assertNotIn("sk-echoed-secret", json.dumps(result, ensure_ascii=False))

    @staticmethod
    def _redirect(url, location, code=302):
        return urllib.error.HTTPError(
            url, code, "Found", {"Location": location}, io.BytesIO(b""))

    def test_models_refuses_cross_host_redirect_without_reusing_key(self):
        error = self._redirect("https://api.example.com/v1/models",
                               "https://evil.example.com/v1/models")
        with mock.patch.object(main.urllib.request, "urlopen", side_effect=error) as urlopen:
            result = main.list_models(main.SettingsReq(values={
                "api_base": "https://api.example.com/v1",
                "api_key": "sk-draft"}))

        self.assertFalse(result["ok"])
        self.assertIn("重定向", result["error"])
        self.assertEqual(urlopen.call_count, 1)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer sk-draft")
        # urllib 默认会把 Authorization 复制到重定向请求；redirect_dict 预置必须
        # 让任何 3xx 在库内部直接失败，确保没有第二跳外发。
        self.assertGreaterEqual(len(request.redirect_dict), 10)

    def test_models_follows_same_origin_redirect_with_key(self):
        error = self._redirect("https://api.example.com/v1/models",
                               "https://api.example.com/v2/models")
        response = mock.MagicMock()
        response.read.return_value = b'{"data":[{"id":"m1"}]}'
        with mock.patch.object(main.urllib.request, "urlopen",
                               side_effect=[error, response]) as urlopen:
            result = main.list_models(main.SettingsReq(values={
                "api_base": "https://api.example.com/v1",
                "api_key": "sk-draft"}))

        self.assertTrue(result["ok"], result)
        self.assertEqual(urlopen.call_count, 2)
        followed = urlopen.call_args_list[1].args[0]
        self.assertEqual(followed.full_url, "https://api.example.com/v2/models")
        self.assertEqual(followed.get_header("Authorization"), "Bearer sk-draft")

    def test_models_uses_shared_same_origin_opener(self):
        response = mock.MagicMock()
        response.read.return_value = b'{"data":[{"id":"m1"}]}'
        with mock.patch.object(http_redirect, "open_same_origin",
                               return_value=response) as opener, \
                mock.patch.object(main.urllib.request, "urlopen") as urlopen:
            result = main.list_models(main.SettingsReq(values={
                "api_base": "https://api.example.com/v1",
                "api_key": "sk-draft"}))

        self.assertTrue(result["ok"], result)
        opener.assert_called_once()
        self.assertEqual(opener.call_args.args[0].full_url,
                         "https://api.example.com/v1/models")
        urlopen.assert_not_called()

    def test_models_checks_every_redirect_hop(self):
        first = self._redirect("https://api.example.com/v1/models",
                               "https://api.example.com/v2/models")
        second = self._redirect("https://api.example.com/v2/models",
                                "http://api.example.com/v3/models")
        with mock.patch.object(main.urllib.request, "urlopen",
                               side_effect=[first, second]) as urlopen:
            result = main.list_models(main.SettingsReq(values={
                "api_base": "https://api.example.com/v1",
                "api_key": "sk-draft"}))

        self.assertFalse(result["ok"])
        self.assertIn("重定向", result["error"])
        self.assertEqual(urlopen.call_count, 2)

    def test_redirect_to_get_drops_stale_body_headers_and_host(self):
        request = urllib.request.Request(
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
        request.add_unredirected_header("Authorization", "Bearer sk-draft")

        follow = http_redirect.next_redirect_request(
            request, "http://127.0.0.1:9/v2/chat/completions", 302)

        self.assertEqual(follow.get_method(), "GET")
        self.assertIsNone(follow.data)
        merged = {key.lower(): value for key, value in
                  {**follow.headers, **follow.unredirected_hdrs}.items()}
        self.assertNotIn("content-length", merged)
        self.assertNotIn("content-type", merged)
        self.assertNotIn("host", merged)
        self.assertEqual(merged.get("accept"), "application/json")
        self.assertEqual(merged.get("authorization"), "Bearer sk-draft")

    def test_same_origin_post_302_get_over_loopback_has_no_content_length(self):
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
                    body = b'{"ok":true}'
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

        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/chat/completions",
            data=b'{"model":"m"}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        request.add_unredirected_header("Authorization", "Bearer sk-draft")
        response = http_redirect.open_same_origin(request, 5)
        try:
            body = response.read()
        finally:
            response.close()

        self.assertEqual(json.loads(body), {"ok": True})
        self.assertEqual(len(seen), 1)
        self.assertNotIn("content-length", seen[0])
        self.assertEqual(seen[0].get("authorization"), "Bearer sk-draft")

    def test_cross_port_redirect_never_reaches_second_server(self):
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
        threading.Thread(target=second.serve_forever, daemon=True).start()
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
                self.send_header("Location", f"http://127.0.0.1:{second_port}/moved")
                self.send_header("Content-Length", "0")
                self.end_headers()

        first = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FirstHandler)
        threading.Thread(target=first.serve_forever, daemon=True).start()
        self.addCleanup(first.server_close)
        self.addCleanup(first.shutdown)
        first_port = first.server_address[1]

        request = urllib.request.Request(
            f"http://127.0.0.1:{first_port}/v1/chat/completions",
            data=b'{"model":"m"}',
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        request.add_unredirected_header("Authorization", "Bearer sk-draft")
        with self.assertRaises(http_redirect.RedirectRefused):
            http_redirect.open_same_origin(request, 5)

        self.assertEqual(hits, [])


class TaskRowOcrToggleTest(_SecurityDbTest):
    def _vid(self, **fields):
        vid = db.create_video("local://ocr-toggle-" + self.id(), "local")
        if fields:
            db.update(vid, **fields)
        return vid

    def test_toggle_without_customization_updates_global_only(self):
        vid = self._vid()
        self.assertTrue(db.get_setting("ocr_enabled"))
        result = main.set_ocr(vid, main.ControlReq(enabled=False))
        self.assertTrue(result["ok"])
        self.assertFalse(result["ocr_enabled"])
        self.assertFalse(db.get_setting("ocr_enabled"))
        row = db.get(vid)
        self.assertIsNone(row["ocr_enabled"])
        self.assertEqual(row["options_customized"], 0)
        self.assertEqual(db.get_setting("task_preset"), "asr")

    def test_toggle_cannot_close_the_last_enabled_mode(self):
        main.put_settings(main.SettingsReq(values={
            "asr_enabled": False, "ocr_enabled": True,
            "vision_enabled": False, "diarization_enabled": False}))
        vid = self._vid()
        with self.assertRaises(main.HTTPException) as caught:
            main.set_ocr(vid, main.ControlReq(enabled=False))
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn("不能同时关闭", caught.exception.detail)
        self.assertTrue(db.get_setting("ocr_enabled"))
        self.assertEqual(db.get_setting("task_preset"), "custom")

    def test_toggle_on_customized_task_is_rejected_without_changing_global(self):
        vid = self._vid(ocr_enabled=1)
        db.save_settings({"ocr_enabled": True})
        self.assertEqual(db.get(vid)["options_customized"], 1)
        with self.assertRaises(main.HTTPException) as caught:
            main.set_ocr(vid, main.ControlReq(enabled=False))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertIn("重新处理", caught.exception.detail)
        self.assertTrue(db.get_setting("ocr_enabled"))
        self.assertEqual(db.get(vid)["ocr_enabled"], 1)


class VisionSettingsTest(_SecurityDbTest):
    def test_vision_settings_validate_and_key_is_masked(self):
        self.assertIn("vision_api_key", db.SECRET_SETTINGS)
        self._put({"vision_enabled": True, "vision_model": "qwen3.8-omni-flash",
                   "vision_api_base": "https://vision.example.com/v1",
                   "vision_api_key": "vision-secret-key"})
        result = db.get_settings()
        self.assertTrue(result["vision_enabled"])
        self.assertIn("***", result["vision_api_key"])
        self.assertEqual(db.get_setting("vision_api_key"), "vision-secret-key")
        with self.assertRaises(main.HTTPException):
            self._put({"vision_api_base": "http://evil.example.com/v1"})


class DbSecretDefenseTest(_SecurityDbTest):
    def test_save_settings_rejects_non_str_secret(self):
        for key in db.SECRET_SETTINGS:
            with self.subTest(key=key):
                with self.assertRaises(TypeError):
                    db.save_settings({key: 123})
                self.assertIsNone(self._stored(key))

    def test_save_settings_accepts_string_secret(self):
        db.save_settings({"api_key": "sk-abc"})
        self.assertIsNotNone(self._stored("api_key"))


class SecretboxFailureTest(unittest.TestCase):
    def test_seal_never_falls_back_to_plaintext_when_dpapi_unavailable(self):
        with mock.patch.object(secretbox, "available", return_value=False):
            with self.assertRaises(RuntimeError):
                secretbox.seal("sk-secret")

    def test_unseal_does_not_return_ciphertext_as_key_without_dpapi(self):
        with mock.patch.object(secretbox, "available", return_value=False):
            self.assertEqual(secretbox.unseal("dpapi:v1:Zm9v"), "")


class SecretMaskTest(unittest.TestCase):
    def test_short_secret_is_fully_masked(self):
        for value in ("a", "abc", "1234567890"):
            with self.subTest(value=value):
                masked = db._mask(value)
                self.assertNotIn(value, masked)
                self.assertEqual(masked, "***")


class SecretboxUnsealNonStrTest(_SecurityDbTest):
    def test_non_str_secret_does_not_break_get_settings(self):
        with db.conn() as c:
            c.execute("INSERT INTO settings(key,value,updated_at) VALUES(?,?,?)",
                      ("api_key", json.dumps(123), db.now()))
            c.execute("INSERT INTO settings(key,value,updated_at) VALUES(?,?,?)",
                      ("asr_doubao_key", json.dumps([1, 2]), db.now()))
        # get_settings 不再永久 500（返回值会反映环境变量，故这里只要求能成功返回）
        with self.assertLogs("secretbox", level="WARNING") as logs:
            out = db.get_settings()
        self.assertIsInstance(out, dict)
        self.assertIn("api_key", out)
        self.assertIn("asr_doubao_key", out)
        self.assertTrue(any("非字符串" in line for line in logs.output))
        # get_setting 同样不再抛异常，非字符串密文被安全忽略为空串
        self.assertEqual(db.get_setting("api_key"), "")
        self.assertEqual(db.get_setting("asr_doubao_key"), "")


class LocalImportExtensionTest(_SecurityDbTest):
    def _file(self, name, content=b"x"):
        path = os.path.join(self.temp.name, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(content)
        return path

    def test_import_rejects_non_media_extension(self):
        path = self._file("notes.txt")
        with self.assertRaises(main.HTTPException) as caught:
            main.create(main.CreateReq(url=path))
        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(db.list_videos(), [])

    def test_import_accepts_media_extension_case_insensitive(self):
        path = self._file("clip.MP4")
        with mock.patch.object(main.worker, "submit"):
            created = main.create(main.CreateReq(url=path))
        self.assertEqual(created["platform"], "local")
        self.assertEqual(db.get(created["id"])["source"], os.path.abspath(path))

    def test_parse_rejects_non_media_extension(self):
        path = self._file("notes.txt")
        with self.assertRaises(main.HTTPException) as caught:
            main.parse_link(main.CreateReq(url=path))
        self.assertEqual(caught.exception.status_code, 400)

    def test_parse_accepts_audio_extension(self):
        path = self._file("voice.wav")
        meta = main.parse_link(main.CreateReq(url=path))
        self.assertEqual(meta["platform"], "local")


class StreamCoverSecurityTest(_SecurityDbTest):
    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(main.BASE, "work"), exist_ok=True)

    def _file(self, name, content=b"fake media"):
        path = os.path.join(self.temp.name, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(content)
        return path

    def _vid(self, **fields):
        vid = db.create_video("local://sec-" + self.id(), "local")
        if fields:
            db.update(vid, **fields)
        return vid

    def test_stream_serves_local_source_media(self):
        media = self._file("video.mp4")
        vid = self._vid(source=os.path.abspath(media), platform="local",
                        video_path=os.path.abspath(media))
        self.assertIsInstance(main.stream(vid), main.FileResponse)

    def test_stream_mime_type_follows_real_extension(self):
        """媒体响应必须使用真实扩展名对应的 MIME，不能一律 video/mp4。"""
        cases = (
            ("clip.mp4", "video/mp4"),
            ("clip.mkv", "video/x-matroska"),
            ("clip.webm", "video/webm"),
            ("clip.mov", "video/quicktime"),
            ("clip.ts", "video/mp2t"),
            ("voice.mp3", "audio/mpeg"),
            ("voice.m4a", "audio/mp4"),
            ("voice.flac", "audio/flac"),
        )
        for name, expected in cases:
            with self.subTest(name=name):
                media = self._file("mime-" + name)
                vid = self._vid(source=os.path.abspath(media), platform="local",
                                video_path=os.path.abspath(media))
                self.assertEqual(main.stream(vid).media_type, expected)

    def test_parse_link_rejects_malformed_url_with_400(self):
        with self.assertRaises(main.HTTPException) as caught:
            main.parse_link(main.CreateReq(url="http://[::1:bad/video"))
        self.assertEqual(caught.exception.status_code, 400)

    def test_stream_serves_workdir_product(self):
        vid = db.create_video("local://work-prod", "local")
        workdir = os.path.join(main.BASE, "work", vid)
        os.makedirs(workdir, exist_ok=True)
        product = os.path.join(workdir, "source.mp4")
        with open(product, "wb") as f:
            f.write(b"fake mp4")
        db.update(vid, platform="local", video_path=product)
        self.assertIsInstance(main.stream(vid), main.FileResponse)

    def test_stream_rejects_out_of_bounds_file(self):
        secret = self._file("secret.mp4")
        vid = self._vid(platform="local", video_path=secret,
                        source="local://not-a-file")
        with self.assertRaises(main.HTTPException) as caught:
            main.stream(vid)
        self.assertEqual(caught.exception.status_code, 404)

    def test_stream_rejects_source_mismatch(self):
        a = self._file("a.mp4")
        b = self._file("b.mp4")
        vid = self._vid(platform="local", source=os.path.abspath(a),
                        video_path=os.path.abspath(b))
        with self.assertRaises(main.HTTPException) as caught:
            main.stream(vid)
        self.assertEqual(caught.exception.status_code, 404)

    def test_stream_rejects_local_source_with_non_media_extension(self):
        txt = self._file("notes.txt", b"secret text")
        vid = self._vid(platform="local", source=os.path.abspath(txt),
                        video_path=os.path.abspath(txt))
        with self.assertRaises(main.HTTPException) as caught:
            main.stream(vid)
        self.assertEqual(caught.exception.status_code, 404)

    def test_stream_unknown_vid_returns_404(self):
        with self.assertRaises(main.HTTPException) as caught:
            main.stream("../../etc/passwd")
        self.assertEqual(caught.exception.status_code, 404)

    def test_cover_serves_workdir_cover(self):
        vid = db.create_video("local://cover-prod", "local")
        workdir = os.path.join(main.BASE, "work", vid)
        os.makedirs(workdir, exist_ok=True)
        cover = os.path.join(workdir, "cover.jpg")
        with open(cover, "wb") as f:
            f.write(b"jpg")
        rel = os.path.relpath(cover, main.BASE).replace("\\", "/")
        db.update(vid, cover_path=rel)
        self.assertIsInstance(main.cover(vid), main.FileResponse)

    def test_cover_rejects_out_of_bounds_path(self):
        secret = self._file("cover-secret.jpg")
        vid = self._vid(cover_path=secret)
        with self.assertRaises(main.HTTPException) as caught:
            main.cover(vid)
        self.assertEqual(caught.exception.status_code, 404)

    def test_cover_rejects_traversal_relative_path(self):
        vid = self._vid(cover_path="../secret.jpg")
        with self.assertRaises(main.HTTPException) as caught:
            main.cover(vid)
        self.assertEqual(caught.exception.status_code, 404)

    def test_cover_without_path_returns_placeholder(self):
        vid = self._vid()
        resp = main.cover(vid)
        self.assertNotIsInstance(resp, main.FileResponse)

    def test_cover_placeholder_escapes_platform_label(self):
        """异常 platform 不能破坏占位 SVG（XML 解析 / 注入脚本）。"""
        vid = self._vid(platform='<script>alert("x")</script>')
        resp = main.cover(vid)
        body = resp.body.decode("utf-8")
        self.assertNotIn("<script>", body)
        self.assertIn("&lt;script&gt;", body)


class TaskRemovalCleanupTest(_SecurityDbTest):
    """删除任务的磁盘清理与元数据锁释放：任何异常都不能阻断删除。"""

    def _vid(self):
        return db.create_video("local://remove-" + self.id(), "local")

    def test_safe_remove_workdir_survives_commonpath_valueerror(self):
        vid = self._vid()
        with mock.patch("os.path.commonpath", side_effect=ValueError("different drives")):
            removed, error = main._safe_remove_workdir(vid)
        self.assertFalse(removed)
        self.assertEqual(error, "路径校验未通过")

    def test_remove_forgets_llm_summary_lock(self):
        vid = self._vid()
        with mock.patch.object(main.llm_summary, "forget_lock", create=True) as forget:
            result = main.remove(vid)
        self.assertTrue(result["ok"])
        forget.assert_called_once_with(vid)


if __name__ == "__main__":
    unittest.main()
