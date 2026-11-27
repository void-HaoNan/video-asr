# -*- coding: utf-8 -*-
"""V-3 多模型对比脚本的离线回归：锁定价格表与成本核算，零网络、零费用。"""
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

import vlm_correction_experiment as exp  # noqa: E402
import vlm_model_benchmark as bench  # noqa: E402


class PricingTests(unittest.TestCase):
    def setUp(self):
        self.prices = bench.load_prices()
        self.config = exp.load_samples()

    def test_price_table_covers_default_models_and_has_source(self):
        self.assertTrue(self.prices["_source"].startswith("https://"))
        self.assertTrue(self.prices["_verified_at"])
        self.assertGreaterEqual(len(self.prices["default_models"]), 3)
        for model in self.prices["default_models"]:
            self.assertIn(model, self.prices["models"])
            price = self.prices["models"][model]
            self.assertIsNotNone(price.get("output_per_million"))

    def test_plain_token_cost(self):
        usage = {"prompt_tokens": 1000, "completion_tokens": 100,
                 "prompt_tokens_details": {"text_tokens": 30, "image_tokens": 970}}
        cost = bench.cost_cny(usage, self.prices["models"]["qwen3-vl-plus"])
        self.assertAlmostEqual(cost, (1000 * 1.0 + 100 * 10.0) / 1_000_000, places=8)

    def test_omni_modality_split_uses_image_and_text_prices(self):
        usage = {"prompt_tokens": 912, "completion_tokens": 20,
                 "prompt_tokens_details": {"text_tokens": 30, "image_tokens": 882}}
        price = self.prices["models"]["qwen3-omni-flash"]
        cost = bench.cost_cny(usage, price)
        expected = (30 * 1.8 + 882 * 3.3 + 20 * 12.7) / 1_000_000
        self.assertAlmostEqual(cost, expected, places=8)
        # 分模态计价不能退化成「全部 token 按同一个输入单价」
        flat = (912 * 1.8 + 20 * 12.7) / 1_000_000
        self.assertNotAlmostEqual(cost, flat, places=8)

    def test_missing_price_returns_none_not_fake_zero(self):
        usage = {"prompt_tokens": 1000, "completion_tokens": 10}
        self.assertIsNone(bench.cost_cny(usage, None))
        self.assertIsNone(bench.cost_cny(usage, {"input_per_million": 1.0}))
        self.assertIsNone(bench.cost_cny({}, self.prices["models"]["qwen-vl-ocr"]))

    def test_offline_check_is_network_free(self):
        result = bench.offline_check(self.prices, self.config,
                                     self.prices["default_models"], 50)
        self.assertTrue(result["ok"], result["problems"])
        self.assertEqual(result["network_calls"], 0)
        self.assertFalse(result["api_key_required"])
        self.assertGreaterEqual(result["available_frames"], 50)

    def test_offline_check_rejects_unpriced_model(self):
        result = bench.offline_check(self.prices, self.config,
                                     ["model-not-in-price-table"], 50)
        self.assertFalse(result["ok"])
        self.assertTrue(any("价格表缺少模型" in p for p in result["problems"]))

    def test_percentile_edges(self):
        self.assertIsNone(bench.pct([], 0.99))
        self.assertEqual(bench.pct([3.0], 0.99), 3.0)
        self.assertEqual(bench.pct([1, 2, 3, 4], 0.5), 3)

    def test_gates_require_all_five_conditions(self):
        good = {"correction_accuracy": 1.0, "false_correction_rate": 0.0,
                "failure_rate": 0.0, "p99_latency_s": 3.0,
                "cost_per_frame_cny": 0.001}
        latency = {"p99_latency_s": 3.0, "cost_per_frame_cny": 0.001}
        passed = bench.model_gates(good, latency)
        self.assertTrue(passed["all_pass"])
        self.assertEqual(passed["p99_source"], "latency_50_frames")
        bad = dict(good, correction_accuracy=0.5)
        self.assertFalse(bench.model_gates(bad, latency)["all_pass"])
        slow_latency = {"p99_latency_s": 9.0, "cost_per_frame_cny": 0.001}
        self.assertFalse(bench.model_gates(good, slow_latency)["all_pass"])

    def test_report_never_persists_key(self):
        with open(os.path.join(HERE, "vlm_model_benchmark.py"), "r", encoding="utf-8") as file:
            source = file.read()
        self.assertIn('"key_value_recorded": False', source)
        self.assertNotRegex(source, r"sk-[A-Za-z0-9._-]{20,}")
        with open(os.path.join(HERE, "vlm_model_prices.json"), "r", encoding="utf-8") as file:
            prices_raw = file.read()
        self.assertNotIn("api_key", prices_raw.lower())
        self.assertNotIn("sk-", prices_raw)


if __name__ == "__main__":
    unittest.main()
