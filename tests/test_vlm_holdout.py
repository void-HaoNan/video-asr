# -*- coding: utf-8 -*-
"""独立 holdout 样本集的离线回归：零网络、零费用、不读生产库。"""
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import db  # noqa: E402
import vlm_correction_experiment as exp  # noqa: E402
import vlm_model_benchmark as bench  # noqa: E402

HOLDOUT = os.path.join(HERE, "vlm_correction_holdout.json")
ORIGINAL = os.path.join(HERE, "vlm_correction_samples.json")


class HoldoutDatasetTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = bench.load_dataset(HOLDOUT)
        cls.original = bench.load_dataset(ORIGINAL)

    def test_dataset_is_self_contained_and_independent(self):
        self.assertTrue(self.config.get("self_contained"))
        self.assertEqual(self.config.get("independent_from"), "tests/vlm_correction_samples.json")
        original_frames = {s["frame"] for s in self.original["samples"]}
        holdout_frames = {s["frame"] for s in self.config["samples"]}
        self.assertFalse(holdout_frames & original_frames,
                         "holdout 不得复用原 13 条样本的帧")
        self.assertIn("82 段", self.config["asr_source"])

    def test_groups_and_annotations(self):
        check = bench.dataset_check(self.config)
        self.assertTrue(check["ok"], check["problems"])
        self.assertEqual(check["groups"], {"should_fix": 5, "should_keep": 6,
                                           "no_evidence": 2})
        self.assertEqual(check["total"], 13)
        self.assertEqual(check["distinct_frames"], 13)
        for sample in self.config["samples"]:
            self.assertTrue(sample.get("baseline_note"))
            self.assertTrue(sample.get("context"), f"{sample['id']} 缺内嵌上下文")
            self.assertGreater(len(sample["context"]), 20)

    def test_new_error_types_not_present_in_original(self):
        pairs = {(s.get("expected_original"), s.get("expected"))
                 for s in self.config["samples"] if s["group"] == "should_fix"}
        self.assertIn(("CloudCoat", "Claude Code"), pairs)
        self.assertIn(("agents 点 md", "AGENTS.md"), pairs)
        self.assertIn(("Matt Poock", "Matt Pocock"), pairs)
        original_pairs = {(s.get("expected_original"), s.get("expected"))
                          for s in self.original["samples"] if s["group"] == "should_fix"}
        new_pairs = pairs - original_pairs
        self.assertGreaterEqual(len(new_pairs), 3, "holdout 应引入至少 3 种全新错误写法")
        self.assertLessEqual(len(pairs & original_pairs), 1,
                             "最多保留 1 条锚点样本，用于跨数据集一致性对照")

    def test_offline_check_for_holdout_is_network_free(self):
        prices = bench.load_prices()
        result = bench.offline_check(prices, self.config, ["qwen3.8-omni-flash"], 50)
        self.assertTrue(result["ok"], result["problems"])
        self.assertTrue(result["dataset_check"]["self_contained"])
        self.assertEqual(result["dataset_check"]["frame_tolerance_seconds"], 10.0)
        self.assertEqual(result["network_calls"], 0)

    def test_build_prompt_never_touches_production_db(self):
        sample = self.config["samples"][0]
        with mock.patch.object(db, "DB_PATH", "D:/__no_such_db__/missing.db"):
            prompt = bench.build_prompt(sample, self.config)
        self.assertIn(sample["asr"], prompt)
        self.assertIn("[", prompt)
        self.assertIn("请检查目标片段里的专名", prompt)

    def test_latency_probes_never_touch_production_db(self):
        with mock.patch.object(db, "DB_PATH", "D:/__no_such_db__/missing.db"):
            probes = bench.latency_probes(self.config, 10)
        self.assertEqual(len(probes), 10)
        for probe in probes:
            self.assertTrue(probe["text"])
            self.assertTrue(os.path.isfile(os.path.join(
                os.path.dirname(HERE), self.config["frame_dir"], probe["frame"])))

    def test_judge_logic_holds_on_new_samples(self):
        fix = next(s for s in self.config["samples"] if s["group"] == "should_fix")
        answer = {"should_change": True, "corrections": [
            {"original": fix["expected_original"], "suggested": fix["expected"],
             "evidence": fix["expected"]}
        ]}
        self.assertEqual(exp.judge(fix, answer), "correct_fix")
        keep = next(s for s in self.config["samples"] if s["group"] == "should_keep")
        self.assertEqual(exp.judge(keep, {"should_change": False, "corrections": []}),
                         "correct_keep")
        self.assertEqual(exp.judge(keep, answer), "false_fix")


if __name__ == "__main__":
    unittest.main()
