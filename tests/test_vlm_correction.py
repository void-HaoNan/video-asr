# -*- coding: utf-8 -*-
"""VLM 纠错实验的判定逻辑回归：完全离线，不调用任何模型。"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vlm_correction_experiment as exp  # noqa: E402


def sample(group, expected=None, original="Cloud Code"):
    return {"id": "t", "group": group, "t": 51.9, "frame": "f_00011.jpg",
            "asr": "连Cloud Code团队成员都说过",
            "expected_original": original, "expected": expected}


class VlmJudgeTest(unittest.TestCase):
    def test_exact_correction(self):
        answer = {"should_change": True, "corrections": [
            {"original": "agents.md", "suggested": "AGENTS.md", "evidence": "AGENTS.md"}
        ]}
        self.assertEqual(exp.judge(sample("should_fix", "AGENTS.md", "agents.md"), answer),
                         "correct_fix")

    def test_merged_correction_is_still_a_fix(self):
        # 模型把「Cloud Code DSH」整体纠成「Claude Code、dsh」，不应因不精确相等而误判漏纠。
        answer = {"should_change": True, "corrections": [
            {"original": "Cloud Code DSH", "suggested": "Claude Code、dsh", "evidence": "dsh / Claude Code"}
        ]}
        self.assertEqual(exp.judge(sample("should_fix", "Claude Code"), answer), "correct_fix")

    def test_no_change_on_broken_asr_is_missed(self):
        self.assertEqual(exp.judge(sample("should_fix", "Claude Code"),
                                   {"should_change": False, "corrections": []}), "missed")

    def test_suggestion_still_containing_wrong_spelling_is_missed(self):
        answer = {"should_change": True, "corrections": [
            {"original": "Cloud Code", "suggested": "Cloud Code / Claude Code", "evidence": "x"}
        ]}
        self.assertEqual(exp.judge(sample("should_fix", "Claude Code"), answer), "missed")

    def test_keep_group_rejects_any_change(self):
        keep = sample("should_keep")
        self.assertEqual(exp.judge(keep, {"should_change": False, "corrections": []}), "correct_keep")
        self.assertEqual(exp.judge(keep, {"should_change": True, "corrections": []}), "false_fix")
        self.assertEqual(exp.judge(keep, {"should_change": False, "corrections": [
            {"original": "Hooks", "suggested": "Hooks", "evidence": "x"}]}), "false_fix")

    def test_no_evidence_control_rejects_change(self):
        ctrl = sample("no_evidence")
        self.assertEqual(exp.judge(ctrl, {"should_change": False, "corrections": []}), "correct_keep")
        self.assertEqual(exp.judge(ctrl, {"should_change": True, "corrections": [
            {"original": "Cloud Code", "suggested": "Claude Code", "evidence": "x"}]}), "false_fix")

    def test_parse_answer_handles_markdown_block(self):
        text = '```json\n{"should_change": false, "corrections": []}\n```'
        self.assertEqual(exp.parse_answer(text)["should_change"], False)

    def test_offline_sample_check_passes(self):
        result = exp.check_frames(exp.load_samples())
        self.assertTrue(result["ok"], result["problems"])
        self.assertEqual(result["groups"], {"should_fix": 6, "should_keep": 5, "no_evidence": 2})
        self.assertEqual(result["total"], 13)

    def test_summarize_gate_logic(self):
        rows = []
        for i in range(6):
            rows.append({"group": "should_fix", "verdict": "correct_fix", "elapsed": 2.0, "usage": {}})
        for i in range(7):
            rows.append({"group": "should_keep", "verdict": "correct_keep", "elapsed": 2.0, "usage": {}})
        summary = exp.summarize(rows, {})
        self.assertEqual(summary["correction_accuracy"], 1.0)
        self.assertEqual(summary["false_correction_rate"], 0.0)
        self.assertTrue(summary["gates"]["correction_accuracy_ge_80pct"])
        self.assertTrue(summary["gates"]["p99_latency_le_5s"])
        self.assertTrue(summary["all_measured_gates_pass"])

    def test_v3_prompt_tightens_prefix_evidence_and_uncertainty(self):
        # v3 是为修掉跨模型误纠补的边界约束，必须保持这些硬规则不被后续改动稀释。
        prompt = exp.PROMPT_VARIANTS["v3"]
        self.assertIn("/compact", prompt)
        self.assertIn("evidence 必须与 original", prompt)
        self.assertIn("证据不够清晰", prompt)
        self.assertIn("should_change=false，corrections=[]", prompt)
        self.assertNotIn("无实质影响的大小写差异", prompt)
        self.assertNotEqual(exp.PROMPT_VARIANTS["v2"], prompt)
        # format 后 JSON 模板必须是合法的单层花括号，不能被 .format 吃掉
        self.assertIn('{"should_change": true 或 false', prompt)


if __name__ == "__main__":
    unittest.main()
