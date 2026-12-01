# -*- coding: utf-8 -*-
"""ASR 调度可靠性回归：云请求异常收敛为 ASRRequestError、段回调失败不被吞掉。

全部离线：urlopen / _post / faster-whisper 均以 mock 替代，不访问网络、不加载模型。
"""
import contextlib
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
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


if __name__ == "__main__":
    unittest.main()
