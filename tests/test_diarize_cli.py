# -*- coding: utf-8 -*-
"""说话人分离子进程入口的离线契约：不加载真实 sherpa-onnx 模型。"""
import json
import os
import sys
import tempfile
import types
import unittest
import wave
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import diarize_cli


def _wav(path, rate=16000):
    with wave.open(path, "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(rate)
        file.writeframes(b"\x00\x00" * 160)


class _Result:
    def __init__(self):
        self.items = [SimpleNamespace(start=0.1, end=0.5, speaker=0),
                      SimpleNamespace(start=0.6, end=1.0, speaker=1)]

    def sort_by_start_time(self):
        return self.items


class _FakeDiarization:
    sample_rate = 16000

    def __init__(self, cfg):
        self.cfg = cfg

    def process(self, data):
        return _Result()


def _fake_module(sample_rate=16000):
    module = types.ModuleType("sherpa_onnx")
    module.OfflineSpeakerDiarizationConfig = lambda **kwargs: kwargs
    module.OfflineSpeakerSegmentationModelConfig = lambda **kwargs: kwargs
    module.OfflineSpeakerSegmentationPyannoteModelConfig = lambda **kwargs: kwargs
    module.SpeakerEmbeddingExtractorConfig = lambda **kwargs: kwargs
    module.FastClusteringConfig = lambda **kwargs: kwargs

    class _Diarization(_FakeDiarization):
        pass

    _Diarization.sample_rate = sample_rate
    module.OfflineSpeakerDiarization = _Diarization
    return module


class DiarizeCliTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-diarize-")
        self.addCleanup(self.temp.cleanup)
        self.wav = os.path.join(self.temp.name, "audio.wav")
        _wav(self.wav)
        self.out = os.path.join(self.temp.name, "diar.json")

    def _args(self):
        return ["diarize_cli.py", self.wav, "seg.onnx", "emb.onnx", "0.5", self.out]

    def test_wrong_argument_count_returns_usage_code(self):
        self.assertEqual(diarize_cli.main(["diarize_cli.py"]), 2)

    def test_sample_rate_mismatch_raises_and_writes_nothing(self):
        with mock.patch.dict(sys.modules, {"sherpa_onnx": _fake_module(sample_rate=8000)}):
            with self.assertRaises(RuntimeError) as caught:
                diarize_cli.main(self._args())
        self.assertIn("采样率不匹配", str(caught.exception))
        self.assertFalse(os.path.exists(self.out))
        self.assertFalse(os.path.exists(self.out + ".tmp"))

    def test_success_writes_json_atomically(self):
        with mock.patch.dict(sys.modules, {"sherpa_onnx": _fake_module()}):
            self.assertEqual(diarize_cli.main(self._args()), 0)
        with open(self.out, encoding="utf-8") as file:
            rows = json.load(file)
        self.assertEqual(rows, [
            {"start": 0.1, "end": 0.5, "speaker": "0"},
            {"start": 0.6, "end": 1.0, "speaker": "1"},
        ])
        self.assertFalse(os.path.exists(self.out + ".tmp"))


if __name__ == "__main__":
    unittest.main()
