# -*- coding: utf-8 -*-
"""HTTP 与设置安全回归：Host/Origin 中间件、本地媒体白名单、设置校验、密钥防御。

只使用临时 SQLite 与临时目录；中间件行为用无依赖 ASGI 调用直测，不启动服务、不联网。
"""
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

import db
import main
import secretbox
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


class _MiddlewareRunMixin:
    async def _run(self, make, method="POST", headers=None, path="/api/x"):
        app = _CaptureApp()
        mw = make(app)
        scope = _scope(method=method, headers=headers, path=path)
        messages = []

        async def send(msg):
            messages.append(msg)

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        await mw(scope, receive, send)
        status = messages[0]["status"] if messages else None
        return status, app.called


class MiddlewareRegistrationTest(unittest.TestCase):
    def test_trusted_host_registered_with_local_hosts(self):
        trusted = [e for e in main.app.user_middleware if e.cls is TrustedHostMiddleware]
        self.assertEqual(len(trusted), 1)
        self.assertEqual(set(trusted[0].kwargs["allowed_hosts"]), set(main.ALLOWED_HOSTS))

    def test_local_origin_middleware_registered(self):
        self.assertTrue(any(e.cls is main.LocalOriginMiddleware
                            for e in main.app.user_middleware))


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


if __name__ == "__main__":
    unittest.main()
