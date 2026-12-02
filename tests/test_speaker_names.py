# -*- coding: utf-8 -*-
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
import speaker_names


class SpeakerNameTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-speakers-")
        self.addCleanup(self.temp.cleanup)
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "app.db")
        self.addCleanup(setattr, db, "DB_PATH", self.old_path)
        db.init()
        self.vid = db.create_video("local://speakers-" + self.id(), "local")
        self.segments = [
            {"idx": 0, "start": 0.0, "end": 2.0, "text": "我是张三，今天聊聊架构", "speaker": "0"},
            {"idx": 1, "start": 2.0, "end": 4.0, "text": "我是李四，负责客户端", "speaker": "1"},
        ]
        for segment in self.segments:
            db.append_segment(self.vid, segment, segment["idx"], segment["speaker"])

    def test_explicit_evidence_is_mapped_to_real_names(self):
        content = json.dumps({"speakers": [
            {"speaker": "0", "name": "张三", "evidence_idx": 0, "confidence": 95},
            {"speaker": "1", "name": "李四", "evidence_idx": 1, "confidence": 90},
        ]}, ensure_ascii=False)
        with mock.patch.object(speaker_names, "_call_llm", return_value=(content, "mock", "test")):
            result = speaker_names.resolve_names(self.vid, self.segments)
        self.assertEqual(result["0"]["name"], "张三")
        self.assertEqual(result["1"]["name"], "李四")
        speakers = db.get_speakers(self.vid)
        self.assertEqual([s["name"] for s in speakers], ["张三", "李四"])
        self.assertTrue(all(s["confirmed"] for s in speakers))

    def test_resolve_names_accepts_in_memory_segments_without_idx(self):
        """生产 ASR 段只有 start/end/text/speaker；签名必须回落到库内带 idx 的段。"""
        bare = [{k: v for k, v in segment.items() if k != "idx"}
                for segment in self.segments]
        content = json.dumps({"speakers": [
            {"speaker": "0", "name": "张三", "evidence_idx": 0, "confidence": 95},
        ]}, ensure_ascii=False)
        with mock.patch.object(speaker_names, "_call_llm", return_value=(content, "mock", "test")):
            result = speaker_names.resolve_names(self.vid, bare)
        self.assertEqual(result["0"]["name"], "张三")
        self.assertEqual(db.get_speakers(self.vid)[0]["name"], "张三")
        self.assertTrue(db.get_speakers(self.vid)[0]["confirmed"])

    def test_missing_or_low_confidence_evidence_is_not_named(self):
        content = json.dumps({"speakers": [
            {"speaker": "0", "name": "王五", "evidence_idx": 0, "confidence": 99},
            {"speaker": "1", "name": "李四", "evidence_idx": 1, "confidence": 30},
        ]}, ensure_ascii=False)
        with mock.patch.object(speaker_names, "_call_llm", return_value=(content, "mock", "test")):
            result = speaker_names.resolve_names(self.vid, self.segments)
        self.assertEqual(result, {})
        self.assertEqual([s["label"] for s in db.get_speakers(self.vid)],
                         ["说话人一", "说话人二"])

    def test_manual_name_updates_timeline_and_emits_event(self):
        with mock.patch.object(main.events, "publish") as publish:
            result = main.rename_speaker(
                self.vid, "0", main.SpeakerNameReq(name="张老师"))
        self.assertTrue(result["ok"])
        self.assertEqual(db.get_speakers(self.vid)[0]["name"], "张老师")
        self.assertEqual(db.get_speakers(self.vid)[0]["source"], "manual")
        publish.assert_called_once()

    def test_manual_name_survives_only_an_identical_regrouping(self):
        main.rename_speaker(self.vid, "0", main.SpeakerNameReq(name="张老师"))
        aliases = db.get_speaker_aliases(self.vid)
        db.clear_results(self.vid)
        for segment in self.segments:
            db.append_segment(self.vid, segment, segment["idx"], segment["speaker"])
        db.restore_manual_speakers(self.vid, aliases)
        self.assertEqual(db.get_speakers(self.vid)[0]["name"], "张老师")

        aliases = db.get_speaker_aliases(self.vid)
        db.clear_results(self.vid)
        changed = [dict(self.segments[0], end=2.5), self.segments[1]]
        for segment in changed:
            db.append_segment(self.vid, segment, segment["idx"], segment["speaker"])
        db.restore_manual_speakers(self.vid, aliases)
        self.assertFalse(db.get_speakers(self.vid)[0]["confirmed"])
        self.assertEqual(db.get_speakers(self.vid)[0]["name"], "")

    # ---------------------------------------------------------------- 用户元数据语义
    def _rename_manual(self, speaker="0", name="张老师"):
        main.rename_speaker(self.vid, speaker, main.SpeakerNameReq(name=name))

    def test_clear_results_keeps_manual_names(self):
        self._rename_manual()
        db.clear_results(self.vid)
        aliases = db.get_speaker_aliases(self.vid)
        self.assertEqual([(a["speaker"], a["name"], a["source"]) for a in aliases],
                         [("0", "张老师", "manual")])

    def test_pause_keeps_manual_name_after_results_are_cleared(self):
        """暂停点在 pipeline 开头的 clear_results 之后：别名不能随结果一起被删。"""
        self._rename_manual()
        db.clear_results(self.vid)
        for segment in self.segments:
            db.append_segment(self.vid, segment, segment["idx"], segment["speaker"])
        # 暂停期间不做 restore，姓名依然应当能从别名里读到
        self.assertEqual(db.get_speakers(self.vid)[0]["name"], "张老师")
        self.assertTrue(db.get_speakers(self.vid)[0]["confirmed"])
        # 继续后 pipeline 会再恢复一次，结果不变
        db.restore_manual_speakers(self.vid, db.get_speaker_aliases(self.vid))
        self.assertEqual(db.get_speakers(self.vid)[0]["name"], "张老师")

    def test_pause_and_resume_endpoints_keep_manual_name(self):
        db.update(self.vid, status="processing")
        self._rename_manual()
        with mock.patch.object(main.worker, "submit"):
            self.assertTrue(main.pause(self.vid)["ok"])
            self.assertEqual(db.get(self.vid)["status"], "paused")
            db.clear_results(self.vid)      # 暂停点位于本轮 clear_results 之后
            self.assertTrue(main.resume(self.vid)["ok"])
        self.assertEqual(db.get(self.vid)["status"], "processing")
        self.assertEqual(db.get_speaker_aliases(self.vid)[0]["name"], "张老师")
        for segment in self.segments:
            db.append_segment(self.vid, segment, segment["idx"], segment["speaker"])
        self.assertEqual(db.get_speakers(self.vid)[0]["name"], "张老师")

    def test_backup_and_rollback_keep_manual_names(self):
        self._rename_manual()
        before = db.get_speakers(self.vid)
        self.assertTrue(db.backup_results(self.vid))
        with db.conn() as c:
            row = c.execute("SELECT payload FROM result_backups WHERE video_id=?",
                            (self.vid,)).fetchone()
        payload = json.loads(row["payload"])
        self.assertNotIn("speaker_aliases", payload)
        self.assertEqual(db.get_speaker_aliases(self.vid)[0]["name"], "张老师")

        db.append_segment(self.vid, {"start": 9.0, "end": 10.0, "text": "半成品"}, 0, "0")
        self.assertTrue(db.rollback_staging(self.vid))
        self.assertEqual(db.get_speakers(self.vid), before)

    def test_delete_task_cleans_manual_names(self):
        self._rename_manual()
        with mock.patch.object(main, "BASE", self.temp.name):
            self.assertTrue(main.remove(self.vid)["ok"])
        self.assertEqual(db.get_speaker_aliases(self.vid), [])
        with db.conn() as c:
            self.assertIsNone(c.execute(
                "SELECT 1 FROM speaker_aliases WHERE video_id=?", (self.vid,)).fetchone())

    # ---------------------------------------------------------------- 手动优先于自动
    def test_auto_never_overwrites_manual_even_when_unconfirmed(self):
        db.save_speaker_alias(self.vid, "0", "张老师", 0, "manual", "旧签名", False)
        db.save_speaker_alias(self.vid, "0", "张三", 0, "auto", "新签名", True)
        alias = db.get_speaker_aliases(self.vid)[0]
        self.assertEqual((alias["name"], alias["source"], alias["confirmed"]),
                         ("张老师", "manual", 0))

    def test_resolve_names_does_not_rename_manual_alias_even_when_unconfirmed(self):
        db.save_speaker_alias(self.vid, "0", "张老师", 0, "manual", "旧签名", False)
        content = json.dumps({"speakers": [
            {"speaker": "0", "name": "张三", "evidence_idx": 0, "confidence": 99},
        ]}, ensure_ascii=False)
        with mock.patch.object(speaker_names, "_call_llm",
                               return_value=(content, "mock", "test")):
            result = speaker_names.resolve_names(self.vid, self.segments)
        self.assertEqual(result, {})
        alias = db.get_speaker_aliases(self.vid)[0]
        self.assertEqual((alias["name"], alias["source"]), ("张老师", "manual"))

    def test_stale_auto_alias_is_replaced_for_new_grouping(self):
        """别名不再随重跑清空后，旧分组的 auto 姓名不能卡住新分组的自动命名。"""
        db.save_speaker_alias(self.vid, "0", "旧名字", 0, "auto", "旧签名", True)
        content = json.dumps({"speakers": [
            {"speaker": "0", "name": "张三", "evidence_idx": 0, "confidence": 95},
        ]}, ensure_ascii=False)
        with mock.patch.object(speaker_names, "_call_llm",
                               return_value=(content, "mock", "test")):
            result = speaker_names.resolve_names(self.vid, self.segments)
        self.assertEqual(result["0"]["name"], "张三")
        self.assertEqual(db.get_speakers(self.vid)[0]["name"], "张三")

    # ---------------------------------------------------------------- 签名失配与恢复
    def test_empty_signature_alias_does_not_confirm_an_absent_speaker(self):
        """说话人缺席时不能用空分组当已确认基线，真实分组回来必须还能确认。"""
        db.clear_results(self.vid)
        # 只剩另一位说话人，目标说话人 "0" 暂时缺席
        db.append_segment(self.vid, self.segments[1], 1, "1")
        db.save_speaker_alias(self.vid, "0", "张老师", 0, "manual", "", False)
        db.restore_manual_speakers(self.vid, db.get_speaker_aliases(self.vid))

        alias = db.get_speaker_aliases(self.vid)[0]
        self.assertEqual(alias["signature"], "", "缺席时不得把空分组固化成签名")
        self.assertFalse(alias["confirmed"], "缺席时不得建立已确认基线")
        self.assertEqual(db.get_speakers(self.vid)[0]["name"], "")

        # 真实分组回来后，空签名仍应能以当前分组为基线重新确认
        db.append_segment(self.vid, self.segments[0], 0, "0")
        db.restore_manual_speakers(self.vid, db.get_speaker_aliases(self.vid))
        speaker = [s for s in db.get_speakers(self.vid) if s["id"] == "0"][0]
        self.assertTrue(speaker["confirmed"])
        self.assertEqual(speaker["name"], "张老师")
        self.assertTrue(db.get_speaker_aliases(self.vid)[0]["signature"])

    def test_signature_mismatch_keeps_original_signature_for_later_recovery(self):
        self._rename_manual()
        original = db.get_speaker_aliases(self.vid)[0]["signature"]
        self.assertTrue(original)

        db.clear_results(self.vid)
        changed = [dict(self.segments[0], end=2.5), self.segments[1]]
        for segment in changed:
            db.append_segment(self.vid, segment, segment["idx"], segment["speaker"])
        db.restore_manual_speakers(self.vid, db.get_speaker_aliases(self.vid))
        self.assertFalse(db.get_speakers(self.vid)[0]["confirmed"])
        self.assertEqual(db.get_speaker_aliases(self.vid)[0]["signature"], original)

        db.clear_results(self.vid)
        for segment in self.segments:
            db.append_segment(self.vid, segment, segment["idx"], segment["speaker"])
        db.restore_manual_speakers(self.vid, db.get_speaker_aliases(self.vid))
        speaker = db.get_speakers(self.vid)[0]
        self.assertTrue(speaker["confirmed"])
        self.assertEqual(speaker["name"], "张老师")

    # ---------------------------------------------------------------- 说话人 ID 归一
    def test_speaker_ids_are_normalized_to_strings(self):
        db.clear_results(self.vid)
        db.append_segment(self.vid, {"start": 0.0, "end": 2.0, "text": "我是张三"}, 0, 0)
        db.append_segment(self.vid, {"start": 2.0, "end": 4.0, "text": "我是李四"}, 1, 1)
        speakers = db.get_speakers(self.vid)
        self.assertEqual([s["id"] for s in speakers], ["0", "1"])
        self.assertTrue(all(isinstance(s["id"], str) for s in speakers))

        int_rows = [{"idx": 0, "start": 0.0, "end": 2.0, "speaker": 0}]
        str_rows = [{"idx": 0, "start": 0.0, "end": 2.0, "speaker": "0"}]
        self.assertEqual(db.speaker_signature(int_rows, "0"),
                         db.speaker_signature(str_rows, "0"))
        self.assertEqual(db.speaker_signature(str_rows, 0),
                         db.speaker_signature(int_rows, 0))

        signature = db.speaker_signature(db.get_timeline(self.vid)["segments"], "0")
        db.save_speaker_alias(self.vid, 0, "张老师", 0, "manual", signature, True)
        self.assertEqual(db.get_speaker_aliases(self.vid)[0]["speaker"], "0")
        self.assertEqual(db.get_speakers(self.vid)[0]["name"], "张老师")


if __name__ == "__main__":
    unittest.main()
