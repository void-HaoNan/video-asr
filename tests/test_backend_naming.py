# -*- coding: utf-8 -*-
"""后端命名契约：产品名、字幕转写 / 画面文字转写 / 画面语义转写术语与降级原因。

全部离线：临时数据库 + mock 外部依赖，不联网、不加载模型。
内部标识（local/doubao、asr/ocr/visual/ent、vision_enabled、src=visual 等）不参与改名。
"""
import asyncio
import json
import os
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
import db
import events
import llm_summary
import main
import ocr_frames
import pipeline
import speaker_names
import vision_understanding


class _TempDbTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-naming-")
        self.addCleanup(self.temp.cleanup)
        self.old_db_path = db.DB_PATH
        self.old_main_base = main.BASE
        self.old_pipeline_base = pipeline.BASE
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        main.BASE = self.temp.name
        pipeline.BASE = self.temp.name
        self.vids = []
        self.addCleanup(self._restore)
        db.init()

    def _restore(self):
        for vid in self.vids:
            events.clear(vid)
            events.forget(vid)
        db.DB_PATH = self.old_db_path
        main.BASE = self.old_main_base
        pipeline.BASE = self.old_pipeline_base

    def _create(self, status="processing", source=None):
        vid = db.create_video(source or "local://naming-" + self.id(), "local")
        self.vids.append(vid)
        db.update(vid, status=status)
        return vid


class ProductAndApiNamingTest(_TempDbTest):
    def test_fastapi_product_name_is_complete(self):
        self.assertEqual(main.app.title, "视频信息提取台")

    def test_all_processing_modules_off_uses_full_feature_names(self):
        req = main.CreateReq(url="x", asr_enabled=False, ocr_enabled=False,
                             vision_enabled=False, diarization_enabled=False)
        with self.assertRaises(main.HTTPException) as caught:
            main._option_values(req, {})
        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(caught.exception.detail,
                         "字幕转写、画面文字转写和画面语义转写不能同时关闭")

    def test_reprocess_uses_reprocessing_not_recognition(self):
        vid = self._create(status="done")
        with mock.patch.object(main.worker, "submit"):
            main.reprocess(vid, main.ReprocessReq())
        self.assertEqual(db.get(vid)["stage"], "重新处理中")
        self.assertEqual([e.get("stage") for e in events.recent(vid)
                          if e.get("type") == "status"], ["重新处理中"])

    def test_reprocess_backend_suffix_uses_reprocessing(self):
        vid = self._create(status="done")
        with mock.patch.object(main.worker, "submit"):
            main.reprocess(vid, main.ReprocessReq(backend="local"))
        self.assertEqual(db.get(vid)["stage"], "重新处理中 · local")

    def test_reprocess_rejection_uses_reprocessing(self):
        vid = self._create(status="paused")
        with self.assertRaises(main.HTTPException) as caught:
            main.reprocess(vid, main.ReprocessReq())
        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(caught.exception.detail, "当前状态为 paused，无法重新处理")

    def test_staging_failure_stage_uses_reprocessing(self):
        vid = self._create(status="interrupted")
        with mock.patch.object(main.db, "backup_results", side_effect=RuntimeError("disk")):
            with self.assertRaises(RuntimeError):
                main._prepare_staging(vid, "interrupted")
        self.assertEqual(db.get(vid)["stage"], "重新处理准备失败")

    def test_reused_task_message_uses_subtitle_transcription(self):
        vid = self._create(status="done")
        message = main._reused_payload(vid, "local", [])["message"]
        self.assertIn("字幕转写", message)
        self.assertNotIn("识别", message)

    def test_summarize_requires_generating_a_summary(self):
        vid = self._create(status="processing")
        with self.assertRaises(main.HTTPException) as caught:
            main.summarize(vid)
        self.assertEqual(caught.exception.status_code, 400)
        self.assertEqual(caught.exception.detail, "任务尚未完成，无法生成总结")

    def test_asr_connection_test_uses_cloud_subtitle_transcription(self):
        with mock.patch.object(main, "_asr_conf_from_settings", return_value={"doubao": {}}):
            missing = main.test_asr(None)
        self.assertFalse(missing["ok"])
        self.assertIn("云端字幕转写", missing["error"])

        with mock.patch.object(main, "_asr_conf_from_settings",
                               return_value={"doubao": {"api_key": "k"}}), \
                mock.patch.object(asr_backends, "doubao_submit_probe", return_value=True):
            ok = main.test_asr(None)
        self.assertTrue(ok["ok"])
        self.assertIn("云端字幕转写", ok["message"])

    def test_vision_connection_test_uses_picture_semantics_model(self):
        result = main.test_vision(main.SettingsReq(values={}))
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "请填写画面语义模型 API 地址")

    def test_extension_pairing_messages_use_plugin(self):
        with self.assertRaises(main.HTTPException) as caught:
            main.pair_extension(main.ExtensionPairReq(token="anything"),
                                mock.Mock(headers={"origin": "https://evil.example.com"}))
        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(caught.exception.detail, "插件来源无效")

        with self.assertRaises(main.HTTPException) as caught:
            main._validate_settings({"extension_token": "x"})
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn("插件配对流程", caught.exception.detail)
        self.assertIn("用插件配对", caught.exception.detail)

    def test_unpaired_plugin_middleware_message(self):
        sent = []

        async def app(scope, receive, send):
            sent.append({"type": "unexpected_app_call"})

        async def receive():
            return {"type": "http.request", "body": b""}

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http", "method": "POST", "path": "/api/videos",
            "headers": [(b"origin", b"chrome-extension://" + b"a" * 32)],
        }
        asyncio.run(main.LocalOriginMiddleware(app)(scope, receive, send))
        start = next(item for item in sent if item.get("type") == "http.response.start")
        body = b"".join(item.get("body", b"") for item in sent
                        if item.get("type") == "http.response.body")
        self.assertEqual(start["status"], 403)
        self.assertEqual(json.loads(body.decode("utf-8"))["detail"], "插件未配对")


class VisionNamingTest(unittest.TestCase):
    def test_config_errors_use_picture_semantics_transcription(self):
        expected = "未配置画面语义模型 API 地址和密钥，已跳过画面语义转写"
        self.assertEqual(vision_understanding._config_error({"api_base": "", "api_key": ""}),
                         expected)
        self.assertEqual(vision_understanding._config_error({"api_base": "", "api_key": "k"}),
                         "未配置画面语义模型 API 地址，已跳过画面语义转写")
        self.assertEqual(vision_understanding._config_error({"api_base": "http://local", "api_key": ""}),
                         "未配置画面语义模型 API 密钥，已跳过画面语义转写")

    def test_run_vision_degrades_with_picture_semantics_reason(self):
        sampled = ([(1, 0.0, "a.jpg")], 5.0, 10.0)
        result = vision_understanding.run_vision(sampled, {"api_base": "", "api_key": ""})
        self.assertEqual(result["status"], "skipped")
        self.assertIn("画面语义转写", result["error"])

    def test_observation_errors_use_picture_semantics_model(self):
        with self.assertRaises(ValueError) as caught:
            vision_understanding._observations(None)
        self.assertEqual(str(caught.exception), "画面语义模型返回内容不是字符串")
        with self.assertRaises(ValueError) as caught:
            vision_understanding._observations("{}")
        self.assertEqual(str(caught.exception), "画面语义模型缺少 observations 数组")

    def test_prompt_keeps_identity_and_semantics_terms(self):
        self.assertIn("画面语义", vision_understanding.PROMPT)
        self.assertIn("不得识别人物真实身份", vision_understanding.PROMPT)
        self.assertNotIn("视觉事实", vision_understanding.PROMPT)


class AsrNamingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-asr-naming-")
        self.addCleanup(self.temp.cleanup)
        self.audio = os.path.join(self.temp.name, "audio.wav")
        with open(self.audio, "wb") as file:
            file.write(b"RIFF0000WAVE")

    def _fake_local(self, segments=(), fail=None, holder=None):
        holder = holder if holder is not None else {}

        class _Seg:
            def __init__(self, start, end, text):
                self.start, self.end, self.text = start, end, text

        class _Info:
            language = "zh"
            duration = 1.0

        class _Model:
            def transcribe(self, audio_path, **kwargs):
                if fail:
                    raise fail

                def gen():
                    yield from segments

                return gen(), _Info()

        holder["model"] = _Model()
        module = types.ModuleType("faster_whisper")
        module.WhisperModel = lambda *args, **kwargs: holder["model"]
        return module

    def _local_conf(self):
        return {"model": "fake", "device": "cpu", "compute_type": "int8"}

    def test_unknown_backend_is_subtitle_transcription_engine(self):
        # 未知后端按云端失败处理并回退本地；具体原因仍应使用统一引擎名。
        with mock.patch.object(asr_backends, "transcribe_local",
                               return_value={"backend": "local", "segments": []}):
            result = asr_backends.transcribe(self.audio, {"backend": "bogus"}, "models")
        self.assertIn("未知的字幕转写引擎", result["fallback_reason"])

    def test_cloud_missing_key_uses_cloud_subtitle_transcription(self):
        with self.assertRaises(asr_backends.ASRConfigError) as caught:
            asr_backends.transcribe_doubao(self.audio, {})
        self.assertIn("云端字幕转写缺少 API Key", str(caught.exception))

    def test_cloud_missing_key_never_suggests_plaintext_config(self):
        with self.assertRaises(asr_backends.ASRConfigError) as caught:
            asr_backends.transcribe_doubao(self.audio, {})
        message = str(caught.exception)
        self.assertIn("设置页", message)
        self.assertIn("DPAPI", message)
        self.assertIn("DOUBAO_API_KEY", message)
        self.assertNotIn("config.json", message)
        self.assertNotIn("asr.doubao.api_key", message)

    def test_cloud_missing_audio_source_uses_cloud_subtitle_transcription(self):
        with self.assertRaises(asr_backends.ASRConfigError) as caught:
            asr_backends.transcribe_doubao(
                os.path.join(self.temp.name, "missing.wav"), {"api_key": "k"})
        self.assertIn("云端字幕转写既无公网 URL", str(caught.exception))

    def test_probe_missing_key_uses_cloud_subtitle_transcription(self):
        with self.assertRaises(asr_backends.ASRConfigError) as caught:
            asr_backends.doubao_submit_probe(self.audio, {})
        self.assertEqual(str(caught.exception), "未配置云端字幕转写 API Key")

    def test_cloud_poll_cancel_uses_cloud_subtitle_transcription(self):
        with self.assertRaises(asr_backends.ASRCancelled) as caught:
            asr_backends._sleep_interruptibly(0.01, lambda: True)
        self.assertEqual(str(caught.exception), "云端字幕转写已取消")

    def test_cloud_timeout_uses_cloud_subtitle_transcription(self):
        with mock.patch.object(asr_backends, "_post", return_value=(
                {"X-Api-Status-Code": asr_backends.OK_CODE}, "{}")):
            with self.assertRaises(asr_backends.ASRRequestError) as caught:
                asr_backends.transcribe_doubao(
                    self.audio, {"api_key": "k", "timeout_sec": 0})
        self.assertIn("云端字幕转写超时", str(caught.exception))

    def test_cloud_submit_failure_uses_cloud_subtitle_transcription(self):
        with mock.patch.object(asr_backends, "_post", return_value=(
                {"X-Api-Status-Code": "40000000", "X-Api-Message": "denied"}, "{}")):
            with self.assertRaises(asr_backends.ASRRequestError) as caught:
                asr_backends.transcribe_doubao(self.audio, {"api_key": "k"})
        self.assertIn("云端字幕转写提交失败", str(caught.exception))

    def test_local_cancel_uses_local_subtitle_transcription(self):
        module = self._fake_local(segments=[])
        with mock.patch.dict(sys.modules, {"faster_whisper": module}), \
                mock.patch.object(asr_backends, "_MODEL_CACHE", {}):
            with self.assertRaises(asr_backends.ASRCancelled) as caught:
                asr_backends.transcribe_local(self.audio, self._local_conf(), "models",
                                              should_stop=lambda: True)
        self.assertEqual(str(caught.exception), "本地字幕转写已取消")

    def test_local_failure_uses_local_subtitle_transcription(self):
        module = self._fake_local(fail=RuntimeError("boom"))
        with mock.patch.dict(sys.modules, {"faster_whisper": module}), \
                mock.patch.object(asr_backends, "_MODEL_CACHE", {}):
            with self.assertRaises(asr_backends.ASRRequestError) as caught:
                asr_backends.transcribe_local(self.audio, self._local_conf(), "models")
        self.assertIn("本地字幕转写失败", str(caught.exception))

    def test_segment_callback_error_uses_subtitle_transcription(self):
        def on_segment(seg, idx):
            raise ValueError("db down")

        with self.assertRaises(asr_backends.ASRRequestError) as caught:
            asr_backends._emit_segment(on_segment, {}, 0, "local")
        self.assertIn("字幕转写段回调失败（第 1 段）", str(caught.exception))


class PipelineNamingTest(_TempDbTest):
    def _run(self, backend="local", asr_result=None, asr_error=None,
             ocr_enabled=False, ocr_result=None, ocr_error=None,
             vision_enabled=False, vision_error=None, frames_error=None):
        vid = self._create(status="processing",
                           source=f"local://pipeline-{self.id()}-{len(self.vids)}")
        workdir = os.path.join(self.temp.name, "work", vid)
        os.makedirs(workdir, exist_ok=True)
        video = os.path.join(workdir, "source.mp4")
        with open(video, "wb") as file:
            file.write(b"fake")
        db.update(vid, video_path=video, workdir=workdir)
        if vision_enabled:
            db.update(vid, vision_enabled=1)
        if ocr_enabled:
            db.update(vid, ocr_enabled=1)
        cfg = {
            "download": {}, "paths": {"models": self.temp.name},
            "ocr": {"enabled": ocr_enabled, "fps": 0.2, "max_frames": 10, "max_width": 1280},
            "vision": {"enabled": vision_enabled},
            "diarization": {"enabled": False},
        }
        result = asr_result or {
            "backend": backend,
            "segments": [{"start": 0.0, "end": 1.0, "text": "hello"}],
        }

        def run_asr(*args, on_segment=None, **kwargs):
            if asr_error:
                raise asr_error
            for index, segment in enumerate(result["segments"]):
                if on_segment:
                    on_segment(segment, index)
            return result

        ocr_mock = (mock.patch.object(pipeline.ocr_frames, "run_ocr", side_effect=ocr_error)
                    if ocr_error else
                    mock.patch.object(pipeline.ocr_frames, "run_ocr",
                                      return_value=ocr_result or {"status": "ok", "blocks": []}))
        vision_mock = (mock.patch.object(pipeline.vision_understanding, "run_vision",
                                         side_effect=vision_error)
                       if vision_error else
                       mock.patch.object(pipeline.vision_understanding, "run_vision",
                                         return_value={"status": "ok", "blocks": []}))
        real_update = pipeline.db.update
        stages = []

        def spy_update(task_id, **fields):
            if "stage" in fields:
                stages.append(fields["stage"])
            return real_update(task_id, **fields)

        with mock.patch.object(pipeline, "load_config", return_value=cfg), \
                mock.patch.object(pipeline, "download", return_value=(video, "local")), \
                mock.patch.object(pipeline, "probe_streams",
                                  return_value=[{"codec_type": "audio"}]), \
                mock.patch.object(pipeline, "probe_duration", return_value=60.0), \
                mock.patch.object(pipeline.metadata, "cover_from_video", return_value=None), \
                mock.patch.object(pipeline, "extract_audio", return_value="audio.wav"), \
                mock.patch.object(pipeline.asr_config, "resolve",
                                  return_value={"backend": backend}), \
                mock.patch.object(pipeline, "transcribe", side_effect=run_asr), \
                mock.patch.object(pipeline.ocr_frames, "sample_changed_frames",
                                  side_effect=frames_error) if frames_error else \
                mock.patch.object(pipeline.ocr_frames, "sample_changed_frames",
                                  return_value=([], 5.0, 60.0)), \
                mock.patch.object(pipeline, "_auto_summary"), \
                mock.patch.object(pipeline.db, "update", side_effect=spy_update), \
                ocr_mock, vision_mock:
            pipeline.process(vid)
        return db.get(vid), stages, events.recent(vid)

    def test_local_pipeline_stages_use_subtitle_transcription(self):
        row, stages, emitted = self._run(backend="local")
        self.assertIn("处理中", stages)
        self.assertIn("本地字幕转写中", stages)
        self.assertIn("本地模型准备中（首次运行可能下载）", stages)
        self.assertIn("字幕转写 1s / 60s", stages)
        self.assertNotIn("并行处理中", stages)
        self.assertNotIn("实时处理中", stages)
        self.assertEqual([e["stage"] for e in emitted if e.get("type") == "stage"],
                         ["本地字幕转写中", "本地模型准备中（首次运行可能下载）"])

    def test_cloud_pipeline_stage_uses_cloud_subtitle_transcription(self):
        row, stages, emitted = self._run(backend="doubao")
        self.assertIn("处理中", stages)
        self.assertIn("云端字幕转写中", stages)
        self.assertIn("字幕转写 1s / 60s", stages)
        self.assertNotIn("云端处理中", stages)

    def test_asr_failure_stage_uses_subtitle_transcription(self):
        row, stages, _ = self._run(asr_error=pipeline.ASRError("模拟失败"))
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["stage"], "字幕转写失败")
        self.assertEqual(row["error"], "模拟失败")

    def test_cloud_fallback_warning_uses_full_engine_names(self):
        row, _, emitted = self._run(asr_result={
            "backend": "local", "segments": [{"start": 0.0, "end": 1.0, "text": "hello"}],
            "fallback_from": "doubao", "fallback_reason": "网络错误",
        })
        expected = "云端字幕转写失败，已自动回退本地字幕转写：网络错误"
        self.assertEqual(row["error"], expected)
        self.assertIn(expected, [e.get("error") for e in emitted if e.get("type") == "status"])

    def test_ocr_failure_error_uses_picture_text_transcription(self):
        row, _, _ = self._run(ocr_enabled=True, ocr_error=RuntimeError("OCR exploded"))
        self.assertEqual(row["ocr_status"], "failed")
        self.assertTrue(row["ocr_error"].startswith("画面文字转写失败（已跳过）："))
        self.assertIn("OCR exploded", row["ocr_error"])

    def test_vision_failure_error_uses_picture_semantics_transcription(self):
        row, _, _ = self._run(vision_enabled=True, vision_error=RuntimeError("vision exploded"))
        self.assertEqual(row["vision_status"], "failed")
        self.assertTrue(row["vision_error"].startswith("画面语义转写失败（已降级）："))
        self.assertIn("vision exploded", row["vision_error"])

    def test_shared_frame_errors_keep_reason_without_duplicate_feature_prefix(self):
        row, _, _ = self._run(ocr_enabled=True, frames_error=RuntimeError("ffmpeg down"))
        self.assertEqual(row["ocr_error"], "共享抽帧失败（已跳过）：ffmpeg down")
        row, _, _ = self._run(vision_enabled=True, frames_error=RuntimeError("ffmpeg down"))
        self.assertEqual(row["vision_error"], "共享抽帧失败（已降级）：ffmpeg down")


class SummaryNamingTest(_TempDbTest):
    def setUp(self):
        super().setUp()
        db.save_settings({"web_search": False})
        self.vid = self._create(status="done")

    def test_empty_task_error_uses_subtitle_and_picture_semantics(self):
        with self.assertRaises(llm_summary.SummarizeError) as caught:
            llm_summary._build_prompt(self.vid)
        self.assertEqual(str(caught.exception),
                         "该任务还没有字幕转写、画面文字或画面语义，无法生成总结")

    def test_prompt_sections_use_unified_terms(self):
        db.append_segment(self.vid, {"start": 0.0, "end": 1.0, "text": "开场"}, 0)
        db.save_ocr(self.vid, [{"start": 1.0, "end": 2.0, "text": "画面文字", "score": 0.9}])
        db.save_visual(self.vid, [{"start": 2.0, "end": 3.0, "text": "画面语义",
                                   "verbatim": "原文", "frame": "f_0001.jpg"}])
        prompt, _ = llm_summary._build_prompt(self.vid)
        self.assertIn("【视频字幕转写（共 1 段）】", prompt)
        self.assertIn("【画面文字（共 1 块）】", prompt)
        self.assertIn("【画面语义转写（视觉大模型", prompt)
        self.assertNotIn("视觉事实", prompt)
        self.assertNotIn("【视频转写", prompt)

    def test_map_prompt_uses_picture_semantics_label(self):
        with mock.patch.object(llm_summary, "_call_llm",
                               return_value=("{}", "model", "provider")) as call:
            _, _, _ = llm_summary._map_chunks([("字幕", "画面文字", "画面语义", 0)])
            messages = call.call_args.args[0]
        self.assertIn("画面语义：", messages[1]["content"])
        self.assertNotIn("视觉事实：", messages[1]["content"])

    def test_system_prompts_use_unified_terms(self):
        for prompt in (llm_summary.CHUNK_SYSTEM_PROMPT, llm_summary.SYSTEM_PROMPT):
            self.assertIn("字幕转写", prompt)
            self.assertIn("画面文字", prompt)
            self.assertIn("画面语义", prompt)
            self.assertNotIn("视觉事实", prompt)


class SpeakerAndOcrNamingTest(unittest.TestCase):
    def test_speaker_prompt_scope_is_video_subtitles(self):
        self.assertIn("视频字幕", speaker_names.PROMPT)
        self.assertNotIn("访谈字幕", speaker_names.PROMPT)

    def test_ocr_partial_error_avoids_duplicate_feature_prefix(self):
        class _FailingEngine:
            def __init__(self, **kwargs):
                pass

            def __call__(self, path):
                raise RuntimeError("rec failed")

        module = types.ModuleType("rapidocr_onnxruntime")
        module.RapidOCR = _FailingEngine
        sampled = ([(1, 0.0, "a.jpg"), (2, 5.0, "b.jpg")], 5.0, 10.0)
        with tempfile.TemporaryDirectory(prefix="video-asr-ocr-naming-") as temp, \
                mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": module}):
            result = ocr_frames.run_ocr("video.mp4", temp, {"max_workers": 1}, sampled=sampled)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["error"], "2 帧文字识别失败（已跳过）")


class UnchangedSemanticsTest(_TempDbTest):
    def test_task_option_fields_and_backend_ids_are_unchanged(self):
        self.assertEqual(set(main.CreateReq.model_fields), {
            "url", "force", "asr_enabled", "ocr_enabled", "vision_enabled",
            "diarization_enabled",
        })
        main._validate_settings({"asr_backend": "doubao"})
        main._validate_settings({"asr_backend": "local"})
        with self.assertRaises(main.HTTPException):
            main._validate_settings({"asr_backend": "cloud"})

    def test_search_source_ids_are_unchanged(self):
        self.assertEqual(main.search("x", src="visual")["items"], [])
        self.assertEqual(main.search("x", src="ocr")["items"], [])
        self.assertEqual(main.search("x", src="ent")["items"], [])

    def test_vision_prompt_keeps_identity_guard(self):
        self.assertIn("不得识别人物真实身份", vision_understanding.PROMPT)

    def test_asr_result_backend_ids_are_unchanged(self):
        class _Seg:
            start, end, text = 0.0, 1.0, "hello"

        class _Info:
            language = "zh"
            duration = 1.0

        class _Model:
            def transcribe(self, audio_path, **kwargs):
                return iter([_Seg()]), _Info()

        module = types.ModuleType("faster_whisper")
        module.WhisperModel = lambda *args, **kwargs: _Model()
        with tempfile.TemporaryDirectory(prefix="video-asr-backend-id-") as temp:
            audio = os.path.join(temp, "a.wav")
            with open(audio, "wb") as file:
                file.write(b"RIFF0000WAVE")
            with mock.patch.dict(sys.modules, {"faster_whisper": module}), \
                    mock.patch.object(asr_backends, "_MODEL_CACHE", {}):
                result = asr_backends.transcribe_local(
                    audio, {"model": "fake", "device": "cpu", "compute_type": "int8"}, temp)
        self.assertEqual(result["backend"], "local")


if __name__ == "__main__":
    unittest.main()
