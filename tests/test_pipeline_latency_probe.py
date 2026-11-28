# -*- coding: utf-8 -*-
"""流水线延迟探针的离线回归：零网络、不加载模型。"""
import os
import sys
import tempfile
import unittest
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import pipeline_latency_probe as probe  # noqa: E402


class LatencyProbeTest(unittest.TestCase):
    def test_cut_audio_trims_to_requested_seconds(self):
        with tempfile.TemporaryDirectory() as folder:
            src = os.path.join(folder, "src.wav")
            dst = os.path.join(folder, "clip.wav")
            with wave.open(src, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(16000)
                w.writeframes(b"\x00\x00" * 16000 * 3)
            seconds = probe.cut_audio(src, dst, 2)
            self.assertAlmostEqual(seconds, 2.0, places=3)
            with wave.open(dst, "rb") as w:
                self.assertEqual(w.getnframes(), 32000)
                self.assertEqual(w.getframerate(), 16000)

    def test_probe_offline_check_contract(self):
        # --offline 分支不得加载模型；这里校验常量与音频素材契约
        self.assertTrue(os.path.isfile(probe.DEFAULT_AUDIO))
        self.assertTrue(os.path.isdir(probe.MODELS))
        with open(os.path.join(HERE, "pipeline_latency_probe.py"), "r", encoding="utf-8") as file:
            source = file.read()
        self.assertIn("network_calls", source)
        self.assertIn("--offline", source)
        self.assertNotRegex(source, r"sk-[A-Za-z0-9._-]{20,}")


if __name__ == "__main__":
    unittest.main()
