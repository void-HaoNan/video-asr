# -*- coding: utf-8 -*-
"""并行流水线的执行级回归：依赖就绪、CPU 重模块串行、视觉网络重叠、
状态/计时落库、暂停时许可等待者干净退出。

全部离线：外部进程、模型、云请求一律用假实现替换。
"""
import contextlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import asr_backends
import control
import db
import events
import pipeline
import worker

CPU_LABELS = frozenset({"asr", "diarize", "ocr"})


class ActivityTracker:
    """记录模块活动区间；两个模块的活动区间相交才算真正重叠。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._active = set()
        self.labels = set()
        self.overlap_pairs = set()

    @contextlib.contextmanager
    def activity(self, label):
        with self._lock:
            for other in self._active:
                self.overlap_pairs.add(frozenset((label, other)))
            self._active.add(label)
            self.labels.add(label)
        try:
            yield
        finally:
            with self._lock:
                self._active.discard(label)

    def cpu_overlaps(self):
        return {pair for pair in self.overlap_pairs if pair <= CPU_LABELS}


class ParallelPipelineTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-parallel-")
        self.addCleanup(self.temp.cleanup)
        self.old_db = db.DB_PATH
        self.old_base = pipeline.BASE
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        pipeline.BASE = self.temp.name
        with control._lock:
            control._flags.clear()
            control._prev_status.clear()
        self.addCleanup(self._restore)
        db.init()
        self.vid = db.create_video("local://parallel-" + self.id(), "local")
        self.workdir = os.path.join(self.temp.name, "work", self.vid)
        os.makedirs(self.workdir, exist_ok=True)
        self.video = os.path.join(self.workdir, "source.mp4")
        with open(self.video, "wb") as file:
            file.write(b"fake")
        db.update(self.vid, video_path=self.video, workdir=self.workdir)
        self.frames = [(1, 0.0, "f_00001.jpg")]
        self.cfg = {
            "download": {}, "paths": {"models": self.temp.name},
            "ocr": {"enabled": True}, "vision": {"enabled": True},
            "diarization": {"enabled": True,
                            "segmentation_model": "segmentation.onnx",
                            "embedding_model": "embedding.onnx"},
        }

    def _restore(self):
        control.forget(self.vid)
        events.forget(self.vid)
        db.DB_PATH = self.old_db
        pipeline.BASE = self.old_base

    def _common(self, backend="local"):
        return [
            mock.patch.object(pipeline, "load_config", return_value=self.cfg),
            mock.patch.object(pipeline, "probe_streams", return_value=[{"codec_type": "audio"}]),
            mock.patch.object(pipeline, "probe_duration", return_value=60.0),
            mock.patch.object(pipeline.metadata, "cover_from_video", return_value=None),
            mock.patch.object(pipeline, "extract_audio", return_value="audio.wav"),
            mock.patch.object(pipeline.asr_config, "resolve",
                              return_value={"backend": backend, "doubao": {}}),
            mock.patch.object(pipeline.ocr_frames, "sample_changed_frames",
                              return_value=(self.frames, 5.0, 60.0)),
            mock.patch.object(pipeline, "_auto_summary"),
        ]

    def _without_frames(self, patches):
        """去掉默认抽帧补丁，改用测试自己协调时序的抽帧实现。"""
        return [patch for patch in patches if patch.attribute != "sample_changed_frames"]

    def _run(self, patches):
        """启动补丁并跑一次流水线；返回 {属性名: mock}，测试可继续断言调用情况。"""
        mocks = {}
        for patch in patches:
            mocks[patch.attribute] = patch.start()
            self.addCleanup(patch.stop)
        pipeline.process(self.vid)
        return mocks

    def _start_process(self):
        """后台线程跑 pipeline.process，主线程才能观察模块的启动先后。"""
        box = {}

        def runner():
            try:
                pipeline.process(self.vid)
            except BaseException as exc:        # noqa: BLE001 - 把 _Paused/_Canceled 带回主线程
                box["error"] = exc

        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        return thread, box

    def _join(self, thread, box, timeout=15.0):
        thread.join(timeout)
        self.assertFalse(thread.is_alive(), "流水线未在超时内结束（疑似许可死锁）")
        return box.get("error")

    # ---------------------------------------------------------------- CPU 许可
    def test_cpu_heavy_modules_never_run_at_the_same_time(self):
        db.update(self.vid, asr_enabled=1, ocr_enabled=1,
                  vision_enabled=1, diarization_enabled=1)
        tracker = ActivityTracker()
        seen = set()

        def cpu_body(label, value):
            with tracker.activity(label):
                time.sleep(0.25)
            seen.add(label)
            return value

        def transcribe(*args, **kwargs):
            segment = {"start": 0.0, "end": 1.0, "text": "内容"}
            if kwargs.get("on_segment"):
                kwargs["on_segment"](dict(segment), 0)
            return cpu_body("asr", {"backend": "local", "segments": [segment]})

        def diarize(*args, **kwargs):
            return cpu_body("diarize", [{"start": 0.0, "end": 1.0, "speaker": "0"}])

        def ocr(*args, **kwargs):
            return cpu_body("ocr", {"status": "ok", "error": None, "blocks": [
                {"start": 0.0, "end": 5.0, "text": "画面文字",
                 "lines": [{"text": "画面文字", "score": 0.9}]}]})

        def vision(*args, **kwargs):
            with tracker.activity("vision"):
                time.sleep(0.05)
            return {"status": "ok", "error": None, "blocks": [
                {"start": 0.0, "end": 5.0, "text": "画面事实", "verbatim": "画面文字",
                 "frame": "f_00001.jpg", "model": "test"}]}

        patches = self._common() + [
            mock.patch.object(pipeline, "transcribe", side_effect=transcribe),
            mock.patch.object(pipeline.Diarizer, "run", side_effect=diarize),
            mock.patch.object(pipeline.speaker_names, "resolve_names", return_value={}),
            mock.patch.object(pipeline.ocr_frames, "run_ocr", side_effect=ocr),
            mock.patch.object(pipeline.vision_understanding, "run_vision", side_effect=vision),
        ]
        mocks = self._run(patches)

        resolve = mocks["resolve_names"]
        resolve.assert_called_once()
        self.assertEqual(resolve.call_args.args[0], self.vid)
        self.assertTrue(any(segment.get("speaker") is not None
                            for segment in resolve.call_args.args[1]),
                        "说话人命名必须走被 mock 的入口，不得调用真实的云端命名")

        self.assertEqual(seen, set(CPU_LABELS), "三个 CPU 重模块都必须真正执行")
        overlaps = [tuple(sorted(pair)) for pair in tracker.cpu_overlaps()]
        self.assertEqual(overlaps, [], f"CPU 重模块不得同时争抢 CPU：{overlaps}")

        row = db.get(self.vid)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["ocr_status"], "ok")
        self.assertEqual(row["vision_status"], "ok")
        timings = json.loads(row["stage_timings"])
        self.assertEqual(set(timings) - {"ocr_wait_ms"},
                         {"download", "extract_audio", "asr", "diarize",
                          "frames", "ocr", "vision", "finalize"})
        self.assertTrue(all(isinstance(value, int) and value >= 0
                            for value in timings.values()), timings)
        timeline = db.get_timeline(self.vid)
        self.assertEqual(timeline["ocr"][0]["text"], "画面文字")
        self.assertEqual(timeline["visual"][0]["text"], "画面事实")
        self.assertEqual(timeline["segments"][0]["text"], "内容")

    def test_local_model_preparation_is_reported_before_transcribe(self):
        db.update(self.vid, asr_enabled=1, ocr_enabled=0,
                  vision_enabled=0, diarization_enabled=0)
        observed = {}

        def transcribe(*args, **kwargs):
            observed["stage"] = db.get(self.vid)["stage"]
            return {"backend": "local", "segments": []}

        self._run(self._common() + [
            mock.patch.object(pipeline, "transcribe", side_effect=transcribe),
        ])

        expected = "本地模型准备中（首次运行可能下载）"
        self.assertEqual(observed["stage"], expected)
        stages = [event for event in events.recent(self.vid)
                  if event.get("type") == "stage" and event.get("stage") == expected]
        self.assertEqual(len(stages), 1)
        self.assertNotIn("progress", stages[0], "模型准备没有真实字节进度，不得伪造百分比")

    def test_vision_requests_overlap_local_compute(self):
        db.update(self.vid, asr_enabled=1, ocr_enabled=0,
                  vision_enabled=1, diarization_enabled=0)
        tracker = ActivityTracker()
        asr_inside, vision_inside = threading.Event(), threading.Event()

        def transcribe(*args, **kwargs):
            with tracker.activity("asr"):
                asr_inside.set()
                vision_inside.wait(10)          # 等视觉进入，证明两者同时存活
            return {"backend": "local",
                    "segments": [{"start": 0.0, "end": 1.0, "text": "内容"}]}

        def vision(*args, **kwargs):
            asr_inside.wait(10)
            with tracker.activity("vision"):
                vision_inside.set()
                time.sleep(0.05)
            return {"status": "ok", "error": None, "blocks": []}

        patches = self._common() + [
            mock.patch.object(pipeline, "transcribe", side_effect=transcribe),
            mock.patch.object(pipeline.vision_understanding, "run_vision", side_effect=vision),
        ]
        self._run(patches)

        self.assertIn(frozenset(("asr", "vision")), tracker.overlap_pairs,
                      "视觉网络请求必须能与本地计算重叠")
        row = db.get(self.vid)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["vision_status"], "ok")

    def test_cloud_asr_network_does_not_block_ocr(self):
        """云端字幕转写是网络请求：不持 CPU 许可，画面文字转写必须能并行。"""
        db.update(self.vid, asr_enabled=1, ocr_enabled=1,
                  vision_enabled=0, diarization_enabled=0)
        tracker = ActivityTracker()
        cloud_inside, ocr_started = threading.Event(), threading.Event()
        observed = {}

        def transcribe(*args, **kwargs):
            with tracker.activity("cloud_asr"):
                cloud_inside.set()
                observed["ocr_parallel"] = ocr_started.wait(5)
                time.sleep(0.1)
            return {"backend": "doubao", "segments": []}

        def frames(*args, **kwargs):
            cloud_inside.wait(10)               # 云端已进入网络等待后才交付共享帧
            return self.frames, 5.0, 60.0

        def ocr(*args, **kwargs):
            with tracker.activity("ocr"):
                ocr_started.set()
                time.sleep(0.1)
            return {"status": "ok", "blocks": [], "error": None}

        patches = self._without_frames(self._common("doubao")) + [
            mock.patch.object(pipeline.ocr_frames, "sample_changed_frames", side_effect=frames),
            mock.patch.object(pipeline, "transcribe", side_effect=transcribe),
            mock.patch.object(pipeline.ocr_frames, "run_ocr", side_effect=ocr),
        ]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            thread, box = self._start_process()
            error = self._join(thread, box)

        self.assertIsNone(error)
        self.assertTrue(observed.get("ocr_parallel"),
                        "云端 ASR 网络提交/轮询期间不得持 CPU 许可，OCR 必须能同时运行")
        self.assertIn(frozenset(("cloud_asr", "ocr")), tracker.overlap_pairs,
                      "云 ASR 与 OCR 必须能真正重叠")
        statuses = [event["status"] for event in events.recent(self.vid)
                    if event.get("type") == "ocr_status"]
        self.assertEqual(statuses, ["running", "ok"])
        row = db.get(self.vid)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["backend"], "doubao")
        self.assertEqual(row["ocr_status"], "ok")

    def test_cloud_fallback_to_local_takes_cpu_permit_and_never_overlaps_ocr(self):
        """云端失败回退本地时必须重新取得同一 CPU 许可，本地 ASR 与 OCR 不得重叠。"""
        db.update(self.vid, asr_enabled=1, ocr_enabled=1,
                  vision_enabled=0, diarization_enabled=0)
        tracker = ActivityTracker()
        cloud_inside, ocr_started = threading.Event(), threading.Event()
        local_ran = threading.Event()

        def cloud(*args, **kwargs):
            with tracker.activity("cloud_asr"):
                cloud_inside.set()
                self.assertTrue(ocr_started.wait(10), "OCR 未与云端转写并行启动")
                time.sleep(0.05)                # 确保 OCR 先拿到许可
            raise asr_backends.ASRRequestError("云端转写失败")

        def local(*args, on_segment=None, **kwargs):
            with tracker.activity("local_asr"):
                local_ran.set()
                time.sleep(0.2)
            segment = {"start": 0.0, "end": 1.0, "text": "本地回退"}
            if on_segment:
                on_segment(dict(segment), 0)
            return {"backend": "local", "segments": [segment]}

        def frames(*args, **kwargs):
            cloud_inside.wait(10)
            return self.frames, 5.0, 60.0

        def ocr(*args, **kwargs):
            with tracker.activity("ocr"):
                ocr_started.set()
                time.sleep(0.4)
            return {"status": "ok", "blocks": [], "error": None}

        patches = self._without_frames(self._common("doubao")) + [
            mock.patch.object(pipeline.ocr_frames, "sample_changed_frames", side_effect=frames),
            mock.patch.object(asr_backends, "transcribe_doubao", side_effect=cloud),
            mock.patch.object(asr_backends, "transcribe_local", side_effect=local),
            mock.patch.object(pipeline.ocr_frames, "run_ocr", side_effect=ocr),
        ]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            thread, box = self._start_process()
            error = self._join(thread, box)

        self.assertIsNone(error)
        self.assertTrue(local_ran.is_set(), "云端失败必须回退本地")
        self.assertNotIn(frozenset(("local_asr", "ocr")), tracker.overlap_pairs,
                         "回退后的本地 ASR 必须与 OCR 互斥")
        row = db.get(self.vid)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["backend"], "local")
        self.assertEqual(row["ocr_status"], "ok")
        self.assertIn("已自动回退本地字幕转写", row["error"])
        timeline = db.get_timeline(self.vid)
        self.assertEqual(timeline["segments"][0]["text"], "本地回退")

    # ---------------------------------------------------------------- 依赖就绪
    def test_audio_and_shared_frame_extraction_run_in_parallel(self):
        db.update(self.vid, asr_enabled=1, ocr_enabled=1,
                  vision_enabled=1, diarization_enabled=0)
        barrier = threading.Barrier(2)

        def extract_audio(*args, **kwargs):
            barrier.wait(timeout=5)             # 串行实现会在这里超时
            return "audio.wav"

        def frames(*args, **kwargs):
            barrier.wait(timeout=5)
            return self.frames, 5.0, 60.0

        patches = self._common() + [
            mock.patch.object(pipeline, "extract_audio", side_effect=extract_audio),
            mock.patch.object(pipeline.ocr_frames, "sample_changed_frames", side_effect=frames),
            mock.patch.object(pipeline, "transcribe", return_value={
                "backend": "local", "segments": [{"start": 0.0, "end": 1.0, "text": "内容"}]}),
            mock.patch.object(pipeline.ocr_frames, "run_ocr", return_value={
                "status": "ok", "blocks": [], "error": None}),
            mock.patch.object(pipeline.vision_understanding, "run_vision", return_value={
                "status": "ok", "blocks": [], "error": None}),
        ]
        self._run(patches)
        self.assertEqual(db.get(self.vid)["status"], "done")

    def test_modules_start_only_after_their_inputs_are_ready(self):
        db.update(self.vid, asr_enabled=1, ocr_enabled=1,
                  vision_enabled=1, diarization_enabled=0)
        audio_started, frames_started = threading.Event(), threading.Event()
        audio_ready, frames_ready = threading.Event(), threading.Event()
        starts, lock = [], threading.Lock()

        def note(label):
            with lock:
                starts.append(label)

        def extract_audio(*args, **kwargs):
            audio_started.set()
            audio_ready.wait(10)
            note("audio")
            return "audio.wav"

        def frames(*args, **kwargs):
            frames_started.set()
            frames_ready.wait(10)
            note("frames")
            return self.frames, 5.0, 60.0

        def transcribe(*args, **kwargs):
            note("asr")
            return {"backend": "local",
                    "segments": [{"start": 0.0, "end": 1.0, "text": "内容"}]}

        def ocr(*args, **kwargs):
            note("ocr")
            return {"status": "ok", "blocks": [], "error": None}

        def vision(*args, **kwargs):
            note("vision")
            return {"status": "ok", "blocks": [], "error": None}

        patches = self._common() + [
            mock.patch.object(pipeline, "extract_audio", side_effect=extract_audio),
            mock.patch.object(pipeline.ocr_frames, "sample_changed_frames", side_effect=frames),
            mock.patch.object(pipeline, "transcribe", side_effect=transcribe),
            mock.patch.object(pipeline.ocr_frames, "run_ocr", side_effect=ocr),
            mock.patch.object(pipeline.vision_understanding, "run_vision", side_effect=vision),
        ]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            thread, box = self._start_process()
            try:
                self.assertTrue(audio_started.wait(10) and frames_started.wait(10))
                time.sleep(0.2)
                with lock:
                    self.assertEqual(starts, [],
                                     f"输入未就绪时模块不得启动：{list(starts)}")
            finally:
                audio_ready.set()
                frames_ready.set()
                error = self._join(thread, box)

        self.assertIsNone(error)
        with lock:
            self.assertEqual(set(starts), {"audio", "frames", "asr", "ocr", "vision"})

    # ---------------------------------------------------------------- 暂停/取消
    def test_pause_while_ocr_is_running_marks_it_cancelled(self):
        db.update(self.vid, asr_enabled=0, ocr_enabled=1,
                  vision_enabled=0, diarization_enabled=0)

        def ocr(*args, **kwargs):
            self.assertTrue(control.pause(self.vid))
            return {"status": "cancelled", "blocks": [], "error": None}

        patches = self._common() + [
            mock.patch.object(pipeline.ocr_frames, "run_ocr", side_effect=ocr),
        ]
        with self.assertRaises(pipeline._Paused):
            self._run(patches)

        row = db.get(self.vid)
        self.assertEqual(row["status"], "paused")
        self.assertEqual(row["ocr_status"], "cancelled")
        self.assertEqual(db.get_timeline(self.vid)["ocr"], [])

    def test_pause_while_vision_is_running_marks_it_cancelled(self):
        db.update(self.vid, asr_enabled=0, ocr_enabled=0,
                  vision_enabled=1, diarization_enabled=0)

        def vision(*args, **kwargs):
            self.assertTrue(control.pause(self.vid))
            return {"status": "cancelled", "blocks": [], "error": None}

        patches = self._common() + [
            mock.patch.object(pipeline.vision_understanding, "run_vision", side_effect=vision),
        ]
        with self.assertRaises(pipeline._Paused):
            self._run(patches)

        row = db.get(self.vid)
        self.assertEqual(row["status"], "paused")
        self.assertEqual(row["vision_status"], "cancelled")
        self.assertEqual(db.get_timeline(self.vid)["visual"], [])

    def test_pause_resume_reprocesses_and_returns_completed_timeline(self):
        db.update(self.vid, asr_enabled=0, ocr_enabled=1,
                  vision_enabled=0, diarization_enabled=0)
        ocr_started = threading.Event()
        calls = []

        def ocr(*args, should_stop=None, **kwargs):
            calls.append(len(calls) + 1)
            if len(calls) == 1:
                ocr_started.set()
                deadline = time.monotonic() + 10
                while should_stop and not should_stop():
                    self.assertLess(time.monotonic(), deadline, "OCR 未观察到暂停")
                    time.sleep(0.01)
                return {"status": "cancelled", "blocks": [], "error": None}
            return {"status": "ok", "error": None, "blocks": [
                {"start": 0.0, "end": 5.0, "text": "恢复后的画面文字",
                 "lines": [{"text": "恢复后的画面文字", "score": 0.9}]}]}

        patches = self._common() + [
            mock.patch.object(pipeline.ocr_frames, "run_ocr", side_effect=ocr),
        ]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            thread, box = self._start_process()
            self.assertTrue(ocr_started.wait(10), "首轮 OCR 未开始")
            self.assertTrue(control.pause(self.vid))
            error = self._join(thread, box)
            self.assertIsInstance(error, pipeline._Paused)
            self.assertEqual(db.get(self.vid)["status"], "paused")
            self.assertEqual(db.get(self.vid)["ocr_status"], "cancelled")

            with mock.patch.object(worker, "submit") as submit:
                self.assertTrue(worker.resume(self.vid))
                submit.assert_called_once_with(self.vid)
            pipeline.process(self.vid)

        self.assertEqual(calls, [1, 2])
        row = db.get(self.vid)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["ocr_status"], "ok")
        timeline = db.get_timeline(self.vid)
        self.assertEqual([block["text"] for block in timeline["ocr"]],
                         ["恢复后的画面文字"])

    def test_pause_while_ocr_waits_for_cpu_permit_exits_cleanly(self):
        db.update(self.vid, asr_enabled=1, ocr_enabled=1,
                  vision_enabled=0, diarization_enabled=0)
        asr_inside, release_asr = threading.Event(), threading.Event()
        ocr_called = threading.Event()

        def transcribe(*args, should_stop=None, **kwargs):
            asr_inside.set()
            release_asr.wait(10)
            if should_stop and should_stop():
                raise pipeline.ASRCancelled("转写被取消")
            return {"backend": "local",
                    "segments": [{"start": 0.0, "end": 1.0, "text": "内容"}]}

        def frames(*args, **kwargs):
            asr_inside.wait(10)                 # 保证 OCR 在 ASR 持许可后提交
            return self.frames, 5.0, 60.0

        def ocr(*args, **kwargs):
            ocr_called.set()
            return {"status": "ok", "blocks": [], "error": None}

        patches = [
            mock.patch.object(pipeline, "load_config", return_value=self.cfg),
            mock.patch.object(pipeline, "probe_streams", return_value=[{"codec_type": "audio"}]),
            mock.patch.object(pipeline, "probe_duration", return_value=60.0),
            mock.patch.object(pipeline.metadata, "cover_from_video", return_value=None),
            mock.patch.object(pipeline, "extract_audio", return_value="audio.wav"),
            mock.patch.object(pipeline.asr_config, "resolve", return_value={"backend": "local"}),
            mock.patch.object(pipeline.ocr_frames, "sample_changed_frames", side_effect=frames),
            mock.patch.object(pipeline, "transcribe", side_effect=transcribe),
            mock.patch.object(pipeline.ocr_frames, "run_ocr", side_effect=ocr),
            mock.patch.object(pipeline, "_auto_summary"),
        ]
        started = time.monotonic()
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            thread, box = self._start_process()
            try:
                self.assertTrue(asr_inside.wait(10), "ASR 未进入许可")
                time.sleep(0.15)
                self.assertFalse(ocr_called.is_set(), "ASR 持许可时 OCR 不应开始")
                self.assertTrue(control.pause(self.vid))
            finally:
                release_asr.set()
                error = self._join(thread, box)
        elapsed = time.monotonic() - started

        self.assertIsInstance(error, pipeline._Paused)
        self.assertLess(elapsed, 5.0, "许可等待者必须在暂停后立即退出，不能拖着 worker")
        row = db.get(self.vid)
        self.assertEqual(row["status"], "paused")
        self.assertEqual(row["ocr_status"], "cancelled",
                         "被放弃的 OCR 必须落为 cancelled，不能停在 running")
        self.assertFalse(ocr_called.is_set())
        self.assertEqual(db.get_timeline(self.vid)["ocr"], [])
        statuses = [event["status"] for event in events.recent(self.vid)
                    if event.get("type") == "ocr_status"]
        self.assertNotIn("running", statuses, "等待许可期间 OCR 不得被广播成 running")
        self.assertIn("cancelled", statuses)

    def test_ocr_stays_pending_until_cpu_permit_granted(self):
        """等许可期间 OCR 保持 pending，拿到许可后才写 running。"""
        db.update(self.vid, asr_enabled=1, ocr_enabled=1,
                  vision_enabled=0, diarization_enabled=0)
        asr_inside, release_asr = threading.Event(), threading.Event()
        ocr_called = threading.Event()
        observed = {}

        def transcribe(*args, should_stop=None, **kwargs):
            asr_inside.set()
            release_asr.wait(10)
            if should_stop and should_stop():
                raise pipeline.ASRCancelled("转写被取消")
            return {"backend": "local",
                    "segments": [{"start": 0.0, "end": 1.0, "text": "内容"}]}

        def frames(*args, **kwargs):
            asr_inside.wait(10)                 # 本地 ASR 先持许可，OCR 必定排队
            return self.frames, 5.0, 60.0

        def ocr(*args, **kwargs):
            observed["status_at_start"] = db.get(self.vid)["ocr_status"]
            ocr_called.set()
            return {"status": "ok", "blocks": [], "error": None}

        patches = self._without_frames(self._common()) + [
            mock.patch.object(pipeline.ocr_frames, "sample_changed_frames", side_effect=frames),
            mock.patch.object(pipeline, "transcribe", side_effect=transcribe),
            mock.patch.object(pipeline.ocr_frames, "run_ocr", side_effect=ocr),
        ]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            thread, box = self._start_process()
            try:
                self.assertTrue(asr_inside.wait(10), "本地 ASR 未进入许可")
                time.sleep(0.3)
                self.assertFalse(ocr_called.is_set(), "等待许可期间 OCR 不得开始识别")
                self.assertEqual(db.get(self.vid)["ocr_status"], "pending",
                                 "OCR 在等许可时必须保持 pending")
                statuses = [event["status"] for event in events.recent(self.vid)
                            if event.get("type") == "ocr_status"]
                self.assertNotIn("running", statuses)
            finally:
                release_asr.set()
                error = self._join(thread, box)

        self.assertIsNone(error)
        self.assertEqual(observed.get("status_at_start"), "running",
                         "拿到许可后才允许写 running")
        row = db.get(self.vid)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["ocr_status"], "ok")

    def test_delete_while_ocr_waits_for_cpu_permit_clears_pending(self):
        """等待许可期间任务被删除：pending 也要落为 cancelled，不得残留等待态。"""
        db.update(self.vid, asr_enabled=1, ocr_enabled=1,
                  vision_enabled=0, diarization_enabled=0)
        asr_inside, release_asr = threading.Event(), threading.Event()
        ocr_called = threading.Event()

        def transcribe(*args, should_stop=None, **kwargs):
            asr_inside.set()
            release_asr.wait(10)
            if should_stop and should_stop():
                raise pipeline.ASRCancelled("任务已删除")
            return {"backend": "local",
                    "segments": [{"start": 0.0, "end": 1.0, "text": "内容"}]}

        def frames(*args, **kwargs):
            asr_inside.wait(10)
            return self.frames, 5.0, 60.0

        def ocr(*args, **kwargs):
            ocr_called.set()
            return {"status": "ok", "blocks": [], "error": None}

        patches = self._without_frames(self._common()) + [
            mock.patch.object(pipeline.ocr_frames, "sample_changed_frames", side_effect=frames),
            mock.patch.object(pipeline, "transcribe", side_effect=transcribe),
            mock.patch.object(pipeline.ocr_frames, "run_ocr", side_effect=ocr),
        ]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            thread, box = self._start_process()
            try:
                self.assertTrue(asr_inside.wait(10), "本地 ASR 未进入许可")
                time.sleep(0.3)
                self.assertEqual(db.get(self.vid)["ocr_status"], "pending")
                self.assertFalse(ocr_called.is_set())
                with db.conn() as conn:
                    conn.execute("DELETE FROM videos WHERE id=?", (self.vid,))
            finally:
                release_asr.set()
                error = self._join(thread, box)

        self.assertIsInstance(error, pipeline._Canceled)
        self.assertFalse(ocr_called.is_set())
        statuses = [event["status"] for event in events.recent(self.vid)
                    if event.get("type") == "ocr_status"]
        self.assertIn("cancelled", statuses, "删除时等待许可的 OCR 必须清成 cancelled")
        self.assertNotIn("running", statuses)

    def test_mark_abandoned_clears_pending_ocr(self):
        """中止路径必须能清掉停在等待态的 OCR（running 之外还包括 pending）。"""
        db.update(self.vid, ocr_status="pending")
        pipeline._mark_abandoned(self.vid, "ocr_status", pipeline._set_ocr_status,
                                 ("pending", "running"))
        self.assertEqual(db.get(self.vid)["ocr_status"], "cancelled")
        statuses = [event["status"] for event in events.recent(self.vid)
                    if event.get("type") == "ocr_status"]
        self.assertEqual(statuses, ["cancelled"])

    def test_mark_abandoned_keeps_terminal_statuses(self):
        db.update(self.vid, ocr_status="partial")
        pipeline._mark_abandoned(self.vid, "ocr_status", pipeline._set_ocr_status,
                                 ("pending", "running"))
        self.assertEqual(db.get(self.vid)["ocr_status"], "partial")

    def test_pause_from_transcribe_callback_marks_abandoned_ocr_cancelled(self):
        db.update(self.vid, asr_enabled=1, ocr_enabled=1,
                  vision_enabled=0, diarization_enabled=0)
        asr_inside = threading.Event()
        ocr_called = threading.Event()

        def transcribe(*args, on_segment=None, **kwargs):
            asr_inside.set()
            self.assertTrue(control.pause(self.vid))
            on_segment({"start": 0.0, "end": 1.0, "text": "内容"}, 0)

        def frames(*args, **kwargs):
            asr_inside.wait(10)                 # 保证 OCR 在 ASR 持许可后提交
            return self.frames, 5.0, 60.0

        def ocr(*args, **kwargs):
            ocr_called.set()
            return {"status": "ok", "blocks": [], "error": None}

        patches = [
            mock.patch.object(pipeline, "load_config", return_value=self.cfg),
            mock.patch.object(pipeline, "probe_streams", return_value=[{"codec_type": "audio"}]),
            mock.patch.object(pipeline, "probe_duration", return_value=60.0),
            mock.patch.object(pipeline.metadata, "cover_from_video", return_value=None),
            mock.patch.object(pipeline, "extract_audio", return_value="audio.wav"),
            mock.patch.object(pipeline.asr_config, "resolve", return_value={"backend": "local"}),
            mock.patch.object(pipeline.ocr_frames, "sample_changed_frames", side_effect=frames),
            mock.patch.object(pipeline, "transcribe", side_effect=transcribe),
            mock.patch.object(pipeline.ocr_frames, "run_ocr", side_effect=ocr),
            mock.patch.object(pipeline, "_auto_summary"),
        ]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            thread, box = self._start_process()
            error = self._join(thread, box)

        self.assertIsInstance(error, pipeline._Paused)
        row = db.get(self.vid)
        self.assertEqual(row["status"], "paused")
        self.assertEqual(row["ocr_status"], "cancelled")
        self.assertFalse(ocr_called.is_set())

    # ---------------------------------------------------------------- 计时
    def test_concurrent_stage_timing_writes_keep_every_stage(self):
        timings = pipeline._Timings()
        errors = []

        def writer(name):
            try:
                for _ in range(40):
                    pipeline._measure(timings, name, lambda: time.sleep(0.001))
            except Exception as exc:            # noqa: BLE001 - 收集并发写入异常
                errors.append(exc)

        def dumper():
            try:
                for _ in range(40):
                    json.loads(pipeline._dump_timings(timings))
            except Exception as exc:            # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(f"stage{i}",)) for i in range(4)]
        threads.append(threading.Thread(target=dumper))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)

        self.assertEqual(errors, [])
        self.assertEqual(set(timings), {"stage0", "stage1", "stage2", "stage3"})

    def test_ocr_records_real_wait_and_run_ocr_metrics(self):
        """等待许可耗时来自真实测量，run_ocr 返回的真实指标落到独立键。"""
        db.update(self.vid, asr_enabled=1, ocr_enabled=1,
                  vision_enabled=0, diarization_enabled=0)
        asr_inside = threading.Event()

        def transcribe(*args, should_stop=None, **kwargs):
            asr_inside.set()
            time.sleep(0.3)                     # 持许可 300ms，OCR 的真实等待可观测
            return {"backend": "local",
                    "segments": [{"start": 0.0, "end": 1.0, "text": "内容"}]}

        def frames(*args, **kwargs):
            asr_inside.wait(10)
            return self.frames, 5.0, 60.0

        def ocr(*args, **kwargs):
            return {"status": "ok", "blocks": [], "error": None,
                    "init_ms": 120, "inference_ms": 480, "frames_reused": 3,
                    "engines_initialized": 4, "frames_total": 4, "frames_done": 4}

        patches = self._without_frames(self._common()) + [
            mock.patch.object(pipeline.ocr_frames, "sample_changed_frames", side_effect=frames),
            mock.patch.object(pipeline, "transcribe", side_effect=transcribe),
            mock.patch.object(pipeline.ocr_frames, "run_ocr", side_effect=ocr),
        ]
        self._run(patches)

        row = db.get(self.vid)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["ocr_status"], "ok")
        timings = json.loads(row["stage_timings"])
        self.assertGreaterEqual(timings["ocr_wait_ms"], 100,
                                "ocr_wait_ms 必须是真实等待时间，不能是占位值")
        self.assertEqual(timings["ocr_init_ms"], 120)
        self.assertEqual(timings["ocr_inference_ms"], 480)
        self.assertEqual(timings["ocr_reused_frames"], 3)
        self.assertEqual(timings["ocr_engines_initialized"], 4)
        self.assertEqual(timings["ocr_frames_total"], 4)
        self.assertEqual(timings["ocr_frames_done"], 4)
        self.assertTrue(all(isinstance(value, int) and value >= 0 for value in timings.values()),
                        timings)

    def test_ocr_metrics_are_not_fabricated_when_run_ocr_omits_them(self):
        db.update(self.vid, asr_enabled=0, ocr_enabled=1,
                  vision_enabled=0, diarization_enabled=0)
        patches = self._common() + [
            mock.patch.object(pipeline.ocr_frames, "run_ocr", return_value={
                "status": "ok", "blocks": [], "error": None}),
        ]
        self._run(patches)
        timings = json.loads(db.get(self.vid)["stage_timings"])
        for key in ("ocr_wait_ms", "ocr_init_ms", "ocr_inference_ms",
                    "ocr_reused_frames", "ocr_engines_initialized",
                    "ocr_frames_total", "ocr_frames_done"):
            self.assertNotIn(key, timings, f"没有真实指标时不得写 {key}")

    def test_ocr_metrics_ignore_non_real_values(self):
        """NaN、字符串、bool、负数都不是真实指标，不得落成占位值。"""
        db.update(self.vid, asr_enabled=0, ocr_enabled=1,
                  vision_enabled=0, diarization_enabled=0)
        patches = self._common() + [
            mock.patch.object(pipeline.ocr_frames, "run_ocr", return_value={
                "status": "ok", "blocks": [], "error": None,
                "init_ms": float("nan"), "inference_ms": "480",
                "frames_reused": True, "frames_total": -3, "frames_done": None}),
        ]
        self._run(patches)
        row = db.get(self.vid)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["ocr_status"], "ok")
        timings = json.loads(row["stage_timings"])
        for key in ("ocr_init_ms", "ocr_inference_ms", "ocr_reused_frames",
                    "ocr_frames_total", "ocr_frames_done"):
            self.assertNotIn(key, timings, f"非法指标不得写成 {key}")

    def test_run_ocr_progress_callback_broadcasts_real_frame_counts(self):
        db.update(self.vid, asr_enabled=0, ocr_enabled=1,
                  vision_enabled=0, diarization_enabled=0)

        def ocr(*args, on_progress=None, **kwargs):
            self.assertIsNotNone(on_progress, "流水线必须给 run_ocr 传 on_progress")
            on_progress({"frames_total": 4, "frames_done": 1, "frames_reused": 0})
            on_progress({"frames_total": 4, "frames_done": 3, "frames_reused": 2})
            return {"status": "ok", "blocks": [], "error": None}

        patches = self._common() + [
            mock.patch.object(pipeline.ocr_frames, "run_ocr", new=ocr),
        ]
        self._run(patches)

        progress = [event for event in events.recent(self.vid)
                    if event.get("type") == "ocr_progress"]
        self.assertEqual([(event["id"], event["frames_total"], event["frames_done"],
                           event["frames_reused"]) for event in progress],
                         [(self.vid, 4, 1, 0), (self.vid, 4, 3, 2)],
                         "必须原样广播 run_ocr 汇报的真实帧数")
        row = db.get(self.vid)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["ocr_status"], "ok")
        self.assertEqual(db.get_timeline(self.vid)["ocr"], [])


    # ---------------------------------------------------------------- 降级
    def test_diarization_failure_does_not_disable_ocr_or_vision(self):
        db.update(self.vid, asr_enabled=1, ocr_enabled=1,
                  vision_enabled=1, diarization_enabled=1)
        observed = {}

        def transcribe(audio, asr_cfg, models_dir, on_segment=None, **kwargs):
            segment = {"start": 0.0, "end": 1.0, "text": "内容"}
            if on_segment:
                on_segment(dict(segment), 0)
            return {"backend": "local", "segments": [segment]}

        def diarize(*args, **kwargs):
            raise RuntimeError("分离模型崩溃")

        def ocr(*args, should_stop=None, **kwargs):
            observed["ocr_stop"] = should_stop() if should_stop else None
            return {"status": "ok", "error": None, "blocks": [
                {"start": 0.0, "end": 5.0, "text": "画面文字",
                 "lines": [{"text": "画面文字", "score": 0.9}]}]}

        def vision(*args, should_stop=None, **kwargs):
            observed["vision_stop"] = should_stop() if should_stop else None
            return {"status": "ok", "error": None, "blocks": [
                {"start": 0.0, "end": 5.0, "text": "画面事实",
                 "verbatim": "画面文字", "frame": "f_00001.jpg", "model": "test"}]}

        patches = self._common() + [
            mock.patch.object(pipeline, "transcribe", side_effect=transcribe),
            mock.patch.object(pipeline.Diarizer, "run", side_effect=diarize),
            mock.patch.object(pipeline.ocr_frames, "run_ocr", side_effect=ocr),
            mock.patch.object(pipeline.vision_understanding, "run_vision", side_effect=vision),
        ]
        self._run(patches)

        self.assertFalse(observed.get("ocr_stop"), "分离失败不应让 OCR 观察到 abort")
        self.assertFalse(observed.get("vision_stop"), "分离失败不应让视觉观察到 abort")
        row = db.get(self.vid)
        self.assertEqual(row["status"], "done")
        self.assertIn("说话人分离失败（已跳过）", row["error"])
        self.assertEqual(row["ocr_status"], "ok")
        self.assertEqual(row["vision_status"], "ok")
        timeline = db.get_timeline(self.vid)
        self.assertEqual(timeline["ocr"][0]["text"], "画面文字")
        self.assertEqual(timeline["visual"][0]["text"], "画面事实")
        self.assertEqual(timeline["segments"][0]["text"], "内容")

    def test_vision_failure_keeps_ocr_and_completes(self):
        db.update(self.vid, asr_enabled=0, ocr_enabled=1,
                  vision_enabled=1, diarization_enabled=0)
        patches = self._common() + [
            mock.patch.object(pipeline.ocr_frames, "run_ocr", return_value={
                "status": "ok", "error": None,
                "blocks": [{"start": 0.0, "end": 5.0, "text": "保留文字",
                            "lines": [{"text": "保留文字", "score": 0.9}]}]}),
            mock.patch.object(pipeline.vision_understanding, "run_vision", return_value={
                "status": "failed", "blocks": [], "error": "视觉超时"}),
        ]
        self._run(patches)
        row = db.get(self.vid)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["vision_status"], "failed")
        self.assertEqual(row["vision_error"], "视觉超时")
        self.assertEqual(db.get_timeline(self.vid)["ocr"][0]["text"], "保留文字")

    def test_pure_visual_video_skips_audio_and_asr(self):
        db.update(self.vid, asr_enabled=0, ocr_enabled=1,
                  vision_enabled=1, diarization_enabled=0)
        patches = self._common() + [
            mock.patch.object(pipeline, "extract_audio"),
            mock.patch.object(pipeline, "transcribe"),
            mock.patch.object(pipeline.ocr_frames, "run_ocr", return_value={
                "status": "ok", "error": None,
                "blocks": [{"start": 0.0, "end": 5.0, "text": "画面文字",
                            "lines": [{"text": "画面文字", "score": 0.9}]}]}),
            mock.patch.object(pipeline.vision_understanding, "run_vision", return_value={
                "status": "ok", "error": None,
                "blocks": [{"start": 0.0, "end": 5.0, "text": "画面事实",
                            "verbatim": "画面文字", "frame": "f_00001.jpg", "model": "test"}]}),
        ]
        mocks = self._run(patches)
        mocks["extract_audio"].assert_not_called()
        mocks["transcribe"].assert_not_called()
        row = db.get(self.vid)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["vision_status"], "ok")
        timeline = db.get_timeline(self.vid)
        self.assertEqual(timeline["segments"], [])
        self.assertEqual(timeline["ocr"][0]["text"], "画面文字")
        self.assertEqual(timeline["visual"][0]["text"], "画面事实")
        timings = json.loads(row["stage_timings"])
        self.assertIn("frames", timings)
        self.assertIn("vision", timings)
        self.assertNotIn("asr", timings)
        self.assertNotIn("extract_audio", timings)

    def test_no_audio_track_skips_asr_without_changing_preset(self):
        db.update(self.vid, asr_enabled=1, ocr_enabled=1,
                  vision_enabled=0, diarization_enabled=0)
        patches = self._common() + [
            mock.patch.object(pipeline, "probe_streams",
                              return_value=[{"codec_type": "video"}]),
            mock.patch.object(pipeline, "transcribe"),
            mock.patch.object(pipeline.ocr_frames, "run_ocr", return_value={
                "status": "ok", "blocks": [], "error": None}),
        ]
        mocks = self._run(patches)
        mocks["transcribe"].assert_not_called()
        mocks["extract_audio"].assert_not_called()
        row = db.get(self.vid)
        self.assertEqual(row["asr_enabled"], 1)
        self.assertEqual(row["status"], "done")
        self.assertIn("未检测到音轨", row["error"])


if __name__ == "__main__":
    unittest.main()
