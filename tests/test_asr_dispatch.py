# -*- coding: utf-8 -*-
"""ASR 调度可靠性回归：云请求异常收敛为 ASRRequestError、段回调失败不被吞掉。

全部离线：urlopen / _post / faster-whisper 均以 mock 替代，不访问网络、不加载模型。
"""
import contextlib
import http.server
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import asr_backends


def _read_timeout_response():
    resp = mock.MagicMock()
    resp.__enter__.return_value = resp
    resp.read.side_effect = TimeoutError("timed out")
    return resp


class _FakeSegment:
    def __init__(self, start, end, text):
        self.start = start
        self.end = end
        self.text = text


class _FakeInfo:
    language = "zh"
    duration = 2.0


class _PausedLike(BaseException):
    """模拟 app.pipeline._Paused：协作式暂停必须从段回调原样逃逸。"""


class _FakeModel:
    """按需产出段落，并记录已消费段数（验证回调失败后立即停止）。"""

    def __init__(self, segments):
        self._segments = segments
        self.consumed = 0

    def transcribe(self, audio_path, **kwargs):
        def gen():
            for seg in self._segments:
                self.consumed += 1
                yield seg

        return gen(), _FakeInfo()


def _fake_faster_whisper(segments, holder):
    holder["model"] = _FakeModel(segments)
    module = types.ModuleType("faster_whisper")
    module.WhisperModel = lambda *args, **kwargs: holder["model"]
    return module


class _TrackingIterable:
    """段生成器替身：支持 close() 并记录消费数，用于验证取消时关闭生成器。"""

    def __init__(self, segments):
        self._segments = iter(segments)
        self.consumed = 0
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self):
        seg = next(self._segments)
        self.consumed += 1
        return seg

    def close(self):
        self.closed = True


class _CancellableModel:
    def __init__(self, segments):
        self._segments = segments
        self.iterable = None

    def transcribe(self, audio_path, **kwargs):
        self.iterable = _TrackingIterable(self._segments)
        return self.iterable, _FakeInfo()


def _fake_faster_whisper_cancellable(segments, holder):
    holder["model"] = _CancellableModel(segments)
    module = types.ModuleType("faster_whisper")
    module.WhisperModel = lambda *args, **kwargs: holder["model"]
    return module


class _DispatchTestBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-dispatch-")
        self.addCleanup(self.temp.cleanup)
        self.audio = os.path.join(self.temp.name, "audio.wav")
        with open(self.audio, "wb") as file:
            file.write(b"RIFF0000WAVE")

    def _doubao_conf(self, **extra):
        conf = {"api_key": "test-key", "poll_interval": 2, "timeout_sec": 30}
        conf.update(extra)
        return conf

    def _post_sequence(self, query_body):
        """提交成功 + 查询返回指定 body（查询状态码固定成功）。"""
        submit = ({"X-Api-Status-Code": asr_backends.OK_CODE}, "{}")
        query = ({"X-Api-Status-Code": asr_backends.OK_CODE}, query_body)
        return [submit, query]

    def _doubao_result_body(self, utterances):
        return json.dumps({
            "result": {"utterances": utterances},
            "audio_info": {"duration": 2000},
        }, ensure_ascii=False)


class CloudRequestErrorTest(_DispatchTestBase):
    def test_post_read_timeout_becomes_request_error(self):
        with mock.patch.object(asr_backends.urllib.request, "urlopen",
                               return_value=_read_timeout_response()):
            with self.assertRaises(asr_backends.ASRRequestError) as caught:
                asr_backends._post(asr_backends.SUBMIT_URL, {}, {})
        self.assertIsInstance(caught.exception.__cause__, TimeoutError)
        self.assertIn("timed out", str(caught.exception))

    def test_submit_read_timeout_becomes_request_error(self):
        with mock.patch.object(asr_backends.urllib.request, "urlopen",
                               return_value=_read_timeout_response()), \
                mock.patch.object(asr_backends.time, "sleep"):
            with self.assertRaises(asr_backends.ASRRequestError) as caught:
                asr_backends.transcribe_doubao(self.audio, self._doubao_conf())
        self.assertIsInstance(caught.exception.__cause__, TimeoutError)

    def test_query_invalid_json_becomes_request_error(self):
        with mock.patch.object(asr_backends, "_post",
                               side_effect=self._post_sequence("<html>not json</html>")), \
                mock.patch.object(asr_backends.time, "sleep"):
            with self.assertRaises(asr_backends.ASRRequestError) as caught:
                asr_backends.transcribe_doubao(self.audio, self._doubao_conf())
        self.assertIsInstance(caught.exception.__cause__, json.JSONDecodeError)

    def test_query_unexpected_json_type_becomes_request_error(self):
        with mock.patch.object(asr_backends, "_post",
                               side_effect=self._post_sequence("[1, 2, 3]")), \
                mock.patch.object(asr_backends.time, "sleep"):
            with self.assertRaises(asr_backends.ASRRequestError) as caught:
                asr_backends.transcribe_doubao(self.audio, self._doubao_conf())
        self.assertIsInstance(caught.exception.__cause__, AttributeError)

    def test_keyboard_interrupt_is_not_converted(self):
        with mock.patch.object(asr_backends, "_post", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                asr_backends.transcribe_doubao(self.audio, self._doubao_conf())

    def test_submit_probe_read_timeout_becomes_request_error(self):
        with mock.patch.object(asr_backends.urllib.request, "urlopen",
                               return_value=_read_timeout_response()):
            with self.assertRaises(asr_backends.ASRRequestError):
                asr_backends.doubao_submit_probe(self.audio, self._doubao_conf())


class InlineAudioLimitTest(_DispatchTestBase):
    def test_oversized_inline_audio_is_rejected_before_upload(self):
        with mock.patch.object(asr_backends.os.path, "getsize",
                               return_value=asr_backends.MAX_INLINE_AUDIO_BYTES + 1), \
                mock.patch.object(asr_backends, "_post") as post:
            with self.assertRaises(asr_backends.ASRConfigError) as caught:
                asr_backends.transcribe_doubao(self.audio, self._doubao_conf())
        self.assertIn("音频文件过大", str(caught.exception))
        post.assert_not_called()


class CloudFallbackTest(_DispatchTestBase):
    def _local_result(self):
        return {"backend": "local", "segments": [{"start": 0.0, "end": 1.0, "text": "本地"}]}

    def test_read_timeout_falls_back_to_local(self):
        with mock.patch.object(asr_backends.urllib.request, "urlopen",
                               return_value=_read_timeout_response()), \
                mock.patch.object(asr_backends, "transcribe_local",
                                  return_value=self._local_result()) as local, \
                mock.patch.object(asr_backends.time, "sleep"):
            result = asr_backends.transcribe(
                self.audio, {"backend": "doubao", "doubao": self._doubao_conf()}, "models")
        self.assertEqual(result["backend"], "local")
        self.assertEqual(result["fallback_from"], "doubao")
        self.assertIn("timed out", result["fallback_reason"])
        local.assert_called_once()

    def test_unexpected_backend_error_falls_back_to_local(self):
        with mock.patch.object(asr_backends, "transcribe_doubao",
                               side_effect=RuntimeError("非预期响应")), \
                mock.patch.object(asr_backends, "transcribe_local",
                                  return_value=self._local_result()) as local:
            result = asr_backends.transcribe(
                self.audio, {"backend": "doubao", "doubao": self._doubao_conf()}, "models")
        self.assertEqual(result["backend"], "local")
        self.assertEqual(result["fallback_from"], "doubao")
        self.assertIn("非预期响应", result["fallback_reason"])
        local.assert_called_once()

    def test_local_unexpected_error_is_wrapped_without_fallback(self):
        with mock.patch.object(asr_backends, "transcribe_local",
                               side_effect=RuntimeError("磁盘读取失败")):
            with self.assertRaises(asr_backends.ASRRequestError) as caught:
                asr_backends.transcribe(
                    self.audio, {"backend": "local", "local": {}}, "models")
        self.assertIsInstance(caught.exception.__cause__, RuntimeError)
        self.assertNotIsInstance(caught.exception, asr_backends.ASRConfigError)


class LocalContextTest(_DispatchTestBase):
    """云端网络期不持许可，回退/本地路径必须通过 local_context 钩子取同一许可。"""

    def _local_result(self):
        return {"backend": "local", "segments": [{"start": 0.0, "end": 1.0, "text": "本地"}]}

    def _hook(self, order):
        @contextlib.contextmanager
        def hook():
            order.append("gate")
            try:
                yield
            finally:
                order.append("release")
        return hook

    def test_cloud_success_never_enters_local_context(self):
        order = []
        with mock.patch.object(
                asr_backends, "_post",
                side_effect=self._post_sequence(self._doubao_result_body([]))), \
                mock.patch.object(asr_backends.time, "sleep"), \
                mock.patch.object(asr_backends, "transcribe_local") as local:
            result = asr_backends.transcribe(
                self.audio, {"backend": "doubao", "doubao": self._doubao_conf()}, "models",
                local_context=self._hook(order))
        self.assertEqual(result["backend"], "doubao")
        self.assertEqual(order, [], "云端成功路径不得取本地 CPU 许可")
        local.assert_not_called()

    def test_cloud_failure_fallback_uses_local_context(self):
        order = []

        def cloud(*args, **kwargs):
            order.append("cloud")
            raise asr_backends.ASRRequestError("云端转写失败")

        def local(*args, **kwargs):
            order.append("local")
            return self._local_result()

        with mock.patch.object(asr_backends, "transcribe_doubao", side_effect=cloud), \
                mock.patch.object(asr_backends, "transcribe_local", side_effect=local):
            result = asr_backends.transcribe(
                self.audio, {"backend": "doubao", "doubao": self._doubao_conf()}, "models",
                local_context=self._hook(order))

        self.assertEqual(order, ["cloud", "gate", "local", "release"],
                         "回退本地必须在云端失败后才取许可，并在本地转写结束后释放")
        self.assertEqual(result["backend"], "local")
        self.assertEqual(result["fallback_from"], "doubao")
        self.assertEqual(result["fallback_reason"], "云端转写失败")

    def test_local_backend_runs_inside_local_context(self):
        order = []

        def local(*args, **kwargs):
            order.append("local")
            return self._local_result()

        with mock.patch.object(asr_backends, "transcribe_local", side_effect=local):
            result = asr_backends.transcribe(
                self.audio, {"backend": "local", "local": {}}, "models",
                local_context=self._hook(order))

        self.assertEqual(order, ["gate", "local", "release"])
        self.assertEqual(result["backend"], "local")

    def test_local_context_cancel_stops_without_local_retry(self):
        order = []

        @contextlib.contextmanager
        def hook():
            order.append("gate")
            raise asr_backends.ASRCancelled("等待 CPU 许可时任务已暂停")
            yield                       # pragma: no cover - 仅满足生成器语义

        with mock.patch.object(asr_backends, "transcribe_doubao",
                               side_effect=asr_backends.ASRRequestError("云端失败")), \
                mock.patch.object(asr_backends, "transcribe_local") as local:
            with self.assertRaises(asr_backends.ASRCancelled):
                asr_backends.transcribe(
                    self.audio, {"backend": "doubao", "doubao": self._doubao_conf()},
                    "models", local_context=hook)

        self.assertEqual(order, ["gate"])
        local.assert_not_called()


class SegmentCallbackTest(_DispatchTestBase):
    def _utterances(self):
        return [
            {"start_time": 0, "end_time": 1000, "text": "第一段",
             "additions": {"speaker_id": "1"}},
            {"start_time": 1000, "end_time": 2000, "text": "第二段",
             "additions": {"speaker_id": "2"}},
        ]

    def test_local_callback_failure_fails_and_stops_transcription(self):
        holder = {}
        fake = _fake_faster_whisper(
            [_FakeSegment(0.0, 1.0, "第一段"), _FakeSegment(1.0, 2.0, "第二段")], holder)
        error = sqlite3.OperationalError("database is locked")
        calls = []

        def on_segment(seg, idx):
            calls.append(idx)
            raise error

        with mock.patch.dict(sys.modules, {"faster_whisper": fake}), \
                mock.patch.object(asr_backends, "_MODEL_CACHE", {}):
            with self.assertRaises(asr_backends.ASRError) as caught:
                asr_backends.transcribe_local(
                    self.audio, {"model": "fake", "device": "cpu", "compute_type": "int8"},
                    "models", on_segment=on_segment)

        self.assertIs(caught.exception.__cause__, error)
        self.assertIn("database is locked", str(caught.exception))
        self.assertEqual(calls, [0])
        self.assertEqual(holder["model"].consumed, 1)

    def test_doubao_callback_failure_fails_without_local_fallback(self):
        error = sqlite3.OperationalError("database is locked")
        calls = []

        def on_segment(seg, idx):
            calls.append(idx)
            raise error

        with mock.patch.object(asr_backends, "_post",
                               side_effect=self._post_sequence(
                                   self._doubao_result_body(self._utterances()))), \
                mock.patch.object(asr_backends.time, "sleep"), \
                mock.patch.object(asr_backends, "transcribe_local") as local:
            with self.assertRaises(asr_backends.ASRError) as caught:
                asr_backends.transcribe(
                    self.audio, {"backend": "doubao", "doubao": self._doubao_conf()},
                    "models", on_segment=on_segment)

        self.assertIs(caught.exception.__cause__, error)
        self.assertIn("database is locked", str(caught.exception))
        self.assertEqual(calls, [0])        # 首段失败即中止，后续段不再补发
        local.assert_not_called()

    def test_local_base_exception_escapes_unwrapped(self):
        holder = {}
        fake = _fake_faster_whisper(
            [_FakeSegment(0.0, 1.0, "第一段"), _FakeSegment(1.0, 2.0, "第二段")], holder)
        error = _PausedLike("paused")
        calls = []

        def on_segment(seg, idx):
            calls.append(idx)
            raise error

        with mock.patch.dict(sys.modules, {"faster_whisper": fake}), \
                mock.patch.object(asr_backends, "_MODEL_CACHE", {}):
            with self.assertRaises(_PausedLike) as caught:
                asr_backends.transcribe_local(
                    self.audio, {"model": "fake", "device": "cpu", "compute_type": "int8"},
                    "models", on_segment=on_segment)

        self.assertIs(caught.exception, error)
        self.assertNotIsInstance(caught.exception, asr_backends.ASRError)
        self.assertEqual(calls, [0])
        self.assertEqual(holder["model"].consumed, 1)

    def test_doubao_base_exception_escapes_without_local_fallback(self):
        error = _PausedLike("paused")
        calls = []

        def on_segment(seg, idx):
            calls.append(idx)
            raise error

        with mock.patch.object(asr_backends, "_post",
                               side_effect=self._post_sequence(
                                   self._doubao_result_body(self._utterances()))), \
                mock.patch.object(asr_backends.time, "sleep"), \
                mock.patch.object(asr_backends, "transcribe_local") as local:
            with self.assertRaises(_PausedLike) as caught:
                asr_backends.transcribe(
                    self.audio, {"backend": "doubao", "doubao": self._doubao_conf()},
                    "models", on_segment=on_segment)

        self.assertIs(caught.exception, error)
        self.assertNotIsInstance(caught.exception, asr_backends.ASRError)
        self.assertEqual(calls, [0])        # 暂停从首段回调逃逸，后续段不再补发
        local.assert_not_called()


class CancellationTest(_DispatchTestBase):
    def _local_conf(self):
        return {"model": "fake", "device": "cpu", "compute_type": "int8"}

    def test_local_stop_before_third_segment_closes_generator(self):
        holder = {}
        fake = _fake_faster_whisper_cancellable(
            [_FakeSegment(0.0, 1.0, "第一段"),
             _FakeSegment(1.0, 2.0, "第二段"),
             _FakeSegment(2.0, 3.0, "第三段"),
             _FakeSegment(3.0, 4.0, "第四段")], holder)
        checks = []
        calls = []

        def should_stop():
            checks.append(1)
            return len(checks) >= 3

        def on_segment(seg, idx):
            calls.append(idx)

        with mock.patch.dict(sys.modules, {"faster_whisper": fake}), \
                mock.patch.object(asr_backends, "_MODEL_CACHE", {}):
            with self.assertRaises(asr_backends.ASRCancelled) as caught:
                asr_backends.transcribe_local(
                    self.audio, self._local_conf(), "models",
                    on_segment=on_segment, should_stop=should_stop)

        self.assertIs(type(caught.exception), asr_backends.ASRCancelled)
        self.assertEqual(checks, [1, 1, 1])
        self.assertEqual(holder["model"].iterable.consumed, 2)
        self.assertTrue(holder["model"].iterable.closed)
        self.assertEqual(calls, [0, 1])

    def test_cloud_poll_stop_raises_without_local_fallback(self):
        checks = []

        def should_stop():
            checks.append(1)
            return len(checks) >= 3

        with mock.patch.object(
                asr_backends, "_post",
                side_effect=self._post_sequence(self._doubao_result_body([]))), \
                mock.patch.object(asr_backends.time, "sleep"), \
                mock.patch.object(asr_backends, "transcribe_local") as local:
            with self.assertRaises(asr_backends.ASRCancelled) as caught:
                asr_backends.transcribe(
                    self.audio, {"backend": "doubao", "doubao": self._doubao_conf()},
                    "models", should_stop=should_stop)

        self.assertIs(type(caught.exception), asr_backends.ASRCancelled)
        self.assertEqual(checks, [1, 1, 1])
        local.assert_not_called()

    def test_no_should_stop_keeps_old_behaviour(self):
        holder = {}
        fake = _fake_faster_whisper_cancellable(
            [_FakeSegment(0.0, 1.0, "第一段"),
             _FakeSegment(1.0, 2.0, "第二段"),
             _FakeSegment(2.0, 3.0, "第三段")], holder)
        calls = []

        def on_segment(seg, idx):
            calls.append(idx)

        with mock.patch.dict(sys.modules, {"faster_whisper": fake}), \
                mock.patch.object(asr_backends, "_MODEL_CACHE", {}):
            result = asr_backends.transcribe_local(
                self.audio, self._local_conf(), "models", on_segment=on_segment)

        self.assertEqual([seg["text"] for seg in result["segments"]],
                         ["第一段", "第二段", "第三段"])
        self.assertEqual(calls, [0, 1, 2])
        self.assertEqual(holder["model"].iterable.consumed, 3)
        self.assertFalse(holder["model"].iterable.closed)


class _FakeHTTPResponse:
    def __init__(self, headers, body):
        self.headers = headers
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body.encode("utf-8")


def _http_error(code, body=b'{"error":"denied"}'):
    return urllib.error.HTTPError(asr_backends.QUERY_URL, code, "error", None, io.BytesIO(body))


class CloudQueryRetryTest(_DispatchTestBase):
    """查询轮次的错误分类：401/403/永久 4xx 立即失败并回退本地；瞬时错误才重试。"""

    def _local_result(self):
        return {"backend": "local", "segments": [{"start": 0.0, "end": 1.0, "text": "本地"}]}

    def _permanent_urlopen(self, code):
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(req.full_url)
            if len(calls) == 1:
                return _FakeHTTPResponse({"X-Api-Status-Code": asr_backends.OK_CODE}, "{}")
            if len(calls) == 2:
                raise _http_error(code)
            # 永久错误被重试时尽快结束测试，避免真的等到超时
            raise KeyboardInterrupt("permanent HTTP error was retried")

        return calls, fake_urlopen

    def test_401_and_403_are_not_retried(self):
        for code in (401, 403):
            with self.subTest(code=code):
                calls, fake = self._permanent_urlopen(code)
                with mock.patch.object(asr_backends.urllib.request, "urlopen",
                                       side_effect=fake), \
                        mock.patch.object(asr_backends.time, "sleep"):
                    with self.assertRaises(asr_backends.ASRRequestError) as caught:
                        asr_backends.transcribe_doubao(self.audio, self._doubao_conf())

                self.assertIn(str(code), str(caught.exception))
                self.assertEqual(len(calls), 2, "认证/权限错误不得进入查询重试")

    def test_401_and_403_fall_back_to_local_immediately(self):
        for code in (401, 403):
            with self.subTest(code=code):
                calls, fake = self._permanent_urlopen(code)
                with mock.patch.object(asr_backends.urllib.request, "urlopen",
                                       side_effect=fake), \
                        mock.patch.object(asr_backends, "transcribe_local",
                                          return_value=self._local_result()) as local, \
                        mock.patch.object(asr_backends.time, "sleep"):
                    result = asr_backends.transcribe(
                        self.audio, {"backend": "doubao", "doubao": self._doubao_conf()},
                        "models")

                self.assertEqual(result["backend"], "local")
                self.assertEqual(result["fallback_from"], "doubao")
                self.assertIn(str(code), result["fallback_reason"])
                self.assertEqual(len(calls), 2)
                local.assert_called_once()

    def test_permanent_4xx_other_than_408_and_429_is_not_retried(self):
        for code in (400, 404, 422):
            with self.subTest(code=code):
                calls, fake = self._permanent_urlopen(code)
                with mock.patch.object(asr_backends.urllib.request, "urlopen",
                                       side_effect=fake), \
                        mock.patch.object(asr_backends.time, "sleep"):
                    with self.assertRaises(asr_backends.ASRRequestError) as caught:
                        asr_backends.transcribe_doubao(self.audio, self._doubao_conf())

                self.assertIn(str(code), str(caught.exception))
                self.assertEqual(len(calls), 2, f"HTTP {code} 属于永久错误，不得重试")

    def _transient_urlopen(self, failure):
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(req.full_url)
            if len(calls) == 1:
                return _FakeHTTPResponse({"X-Api-Status-Code": asr_backends.OK_CODE}, "{}")
            if len(calls) == 2:
                raise failure()
            return _FakeHTTPResponse(
                {"X-Api-Status-Code": asr_backends.OK_CODE},
                self._doubao_result_body([]))

        return calls, fake_urlopen

    def test_rate_limit_and_server_errors_are_retried(self):
        for failure in (lambda: _http_error(429), lambda: _http_error(500),
                        lambda: _http_error(503)):
            with self.subTest(failure=failure):
                calls, fake = self._transient_urlopen(failure)
                with mock.patch.object(asr_backends.urllib.request, "urlopen",
                                       side_effect=fake), \
                        mock.patch.object(asr_backends.time, "sleep") as sleep:
                    result = asr_backends.transcribe_doubao(self.audio, self._doubao_conf())

                self.assertEqual(result["backend"], "doubao")
                self.assertEqual(len(calls), 3, "瞬时错误必须重试一次后继续")
                self.assertEqual(sleep.call_count, 2,
                                 "失败后再次轮询前必须重新等待间隔")

    def test_network_errors_are_retried(self):
        calls, fake = self._transient_urlopen(
            lambda: urllib.error.URLError("connection reset"))
        with mock.patch.object(asr_backends.urllib.request, "urlopen", side_effect=fake), \
                mock.patch.object(asr_backends.time, "sleep"):
            result = asr_backends.transcribe_doubao(self.audio, self._doubao_conf())

        self.assertEqual(result["backend"], "doubao")
        self.assertEqual(len(calls), 3)


class CloudSpeakerSettingTest(_DispatchTestBase):
    def test_enable_speaker_info_follows_configuration(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                body = self._doubao_result_body([])
                with mock.patch.object(asr_backends, "_post",
                                       side_effect=self._post_sequence(body)) as post, \
                        mock.patch.object(asr_backends.time, "sleep"):
                    asr_backends.transcribe_doubao(self.audio, self._doubao_conf(
                        enable_speaker_info=enabled))
                payload = post.call_args_list[0].args[1]
                self.assertIs(payload["request"]["enable_speaker_info"], enabled)


class CloudRedirectSafetyTest(_DispatchTestBase):
    """云端 ASR 只允许同源重定向；跨主机/端口不得带走 X-Api-Key。"""

    def _serve(self, handler):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1], server

    @staticmethod
    def _read_body(handler):
        length = int(handler.headers.get("Content-Length") or 0)
        if length:
            handler.rfile.read(length)

    @staticmethod
    def _reply(handler, body):
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def test_cross_origin_redirect_is_refused_without_leaking_api_key(self):
        second_hits = []

        class SecondHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                second_hits.append({key.lower(): value
                                    for key, value in self.headers.items()})
                self._reply(self, b"{}")

        second_port, _ = self._serve(SecondHandler)
        first_headers = []

        class FirstHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                CloudRedirectSafetyTest._read_body(self)
                first_headers.append({key.lower(): value
                                      for key, value in self.headers.items()})
                self.send_response(302)
                self.send_header(
                    "Location", f"http://127.0.0.1:{second_port}/moved")
                self.send_header("Content-Length", "0")
                self.end_headers()

        first_port, _ = self._serve(FirstHandler)

        with self.assertRaises(asr_backends.ASRRequestError) as caught:
            asr_backends._post(
                f"http://127.0.0.1:{first_port}/submit", {},
                {"Content-Type": "application/json", "X-Api-Key": "secret-key"},
                timeout=5)

        self.assertEqual(caught.exception.__class__.__name__, "ASRRequestError")
        self.assertEqual(second_hits, [])
        self.assertEqual(first_headers[0].get("x-api-key"), "secret-key")

    def test_same_origin_redirect_succeeds_and_keeps_api_key(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                CloudRedirectSafetyTest._read_body(self)
                self.send_response(302)
                self.send_header("Location", "/moved")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                seen.append({key.lower(): value
                             for key, value in self.headers.items()})
                CloudRedirectSafetyTest._reply(self, b"{}")

        port, _ = self._serve(Handler)

        headers, body = asr_backends._post(
            f"http://127.0.0.1:{port}/submit", {},
            {"Content-Type": "application/json", "X-Api-Key": "secret-key"},
            timeout=5)

        self.assertEqual(body, "{}")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].get("x-api-key"), "secret-key")
        self.assertNotIn("content-length", seen[0])


if __name__ == "__main__":
    unittest.main()
