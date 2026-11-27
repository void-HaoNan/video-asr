# -*- coding: utf-8 -*-
"""云端 OCR / 互补纠错评估脚本的离线回归：零网络、零费用。"""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import cloud_ocr_benchmark as cob  # noqa: E402


class CloudOcrEvalTest(unittest.TestCase):
    def test_norm_hides_symbol_changes_but_strict_comparison_catches_them(self):
        asr = "聊长了直接敲 compact 压缩"
        out = "聊长了直接敲 /compact 压缩"
        self.assertEqual(cob.norm(asr), cob.norm(out), "归一化确实会抹掉斜杠")
        self.assertNotEqual(out.strip(), asr.strip(), "严格比较必须抓到这次改动")

    def test_reanalyze_catches_false_fix_hidden_by_normalization(self):
        rows = [
            {"id": "fix", "group": "should_fix", "asr": "光在 agents 点 md 里",
             "output": "光在 AGENTS.md 里", "expected": "AGENTS.md",
             "expected_original": "agents 点 md", "error": None, "verdict": "correct_fix"},
            {"id": "keep", "group": "should_keep", "asr": "聊长了直接敲 compact 压缩",
             "output": "聊长了直接敲 /compact 压缩", "expected": None,
             "expected_original": "compact", "error": None, "verdict": "correct_keep"},
        ]
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "sample.json")
            with open(path, "w", encoding="utf-8") as file:
                json.dump({"correction": {"rows": rows, "summary": {}}}, file, ensure_ascii=False)
            cob.reanalyze(path)
            out = os.path.join(folder, "sample_restrict.json")
            with open(out, "r", encoding="utf-8") as file:
                report = json.load(file)
            summary = report["correction"]["summary"]
            self.assertEqual(summary["correct_fix"], 1)
            self.assertEqual(summary["false_fix"], 1)
            self.assertEqual(summary["false_correction_rate"], 1.0)
            self.assertEqual(report["correction"]["rows"][1]["verdict"], "false_fix")
            self.assertEqual(report["correction"]["rows"][1]["verdict_original"], "correct_keep")

    def test_frames_include_negative_controls_and_expected_tokens(self):
        self.assertGreaterEqual(len(cob.FRAMES), 10)
        empty = [f for f in cob.FRAMES if not f["expected"]]
        self.assertGreaterEqual(len(empty), 2, "需要无可读文字的负对照帧")
        self.assertTrue(all(f["frame"].startswith("f_") for f in cob.FRAMES))
        paths = [os.path.join(cob.FRAME_DIR, f["frame"]) for f in cob.FRAMES]
        self.assertTrue(all(os.path.isfile(p) for p in paths))

    def test_offline_check_is_network_free(self):
        # 脚本本体的 --offline 分支不读 Key、不联网；这里直接校验常量与价格表可用
        prices = cob.load_prices()["models"]
        for model in cob.MODELS:
            self.assertIn(model, prices)
        with open(os.path.join(HERE, "cloud_ocr_benchmark.py"), "r", encoding="utf-8") as file:
            self.assertIn("enable_thinking", file.read())

    def test_source_never_persists_key(self):
        with open(os.path.join(HERE, "cloud_ocr_benchmark.py"), "r", encoding="utf-8") as file:
            source = file.read()
        self.assertNotRegex(source, r"sk-[A-Za-z0-9._-]{20,}")
        self.assertIn('"key_value_recorded": False', source)


if __name__ == "__main__":
    unittest.main()
