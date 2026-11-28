# -*- coding: utf-8 -*-
"""OCR 超时与取消回归：ffprobe/ffmpeg 子进程清理、逐帧取消、旧调用兼容。

全部离线：subprocess / RapidOCR / 文件系统均以 mock 替代，不启动真实
ffmpeg / ffprobe / OCR 引擎，不联网，不读写生产数据。
"""
import os
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import ocr_frames


class FakeProc:
    """最小化的 Popen 替身：支持 _run_process 所需的全部调用。"""

    def __init__(self, returncode=0, stderr_text=""):
        self.returncode = returncode
        self.stderr_text = stderr_text
        self.terminated = False
        self.killed = False
        self.wait_calls = []
        self.stderr = types.SimpleNamespace(read=lambda: self.stderr_text)

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        return self.returncode

    def communicate(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("fake", timeout)
        return "", self.stderr_text


class ProcessContractTest(unittest.TestCase):
    def test_run_process_returns_completed_process_with_decoded_output(self):
        result = ocr_frames._run_process(
            [sys.executable, "-c", "import sys; print('12.5'); print('notice', file=sys.stderr)"],
            timeout=5,
        )
        self.assertIsInstance(result, subprocess.CompletedProcess)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "12.5")
        self.assertEqual(result.stderr.strip(), "notice")


class SampleFramesTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-ocr-sample-")
        self.addCleanup(self.temp.cleanup)
        self.video = os.path.join(self.temp.name, "source.mp4")
        self.out_dir = os.path.join(self.temp.name, "frames")

    def _probe_result(self, duration=60.0):
        return mock.patch.object(
            ocr_frames, "_probe_duration", return_value=duration)

    def test_sample_frames_keeps_existing_contract(self):
        files = ["f_00001.jpg", "f_00002.jpg"]
        proc = FakeProc(returncode=0)
        with self._probe_result(10.0), \
                mock.patch.object(ocr_frames.subprocess, "Popen", return_value=proc) as popen, \
                mock.patch.object(ocr_frames.os, "listdir", side_effect=[[], files]):
            frames, interval, duration = ocr_frames.sample_frames(self.video, self.out_dir)

        self.assertEqual(duration, 10.0)
        self.assertAlmostEqual(interval, 5.0)
        self.assertEqual([f[0] for f in frames], [1, 2])
        self.assertEqual([round(f[1], 3) for f in frames], [0.0, 5.0])
        # 参数仍是 argv、无 shell
        args, kwargs = popen.call_args
        self.assertIsInstance(args[0], list)
        self.assertFalse(kwargs.get("shell", False))
        self.assertEqual(args[0][args[0].index("-strict") + 1], "unofficial")
        self.assertFalse(proc.killed)

    def test_ffprobe_timeout_raises_runtime_error(self):
        proc = FakeProc(returncode=None)
        with mock.patch.object(ocr_frames.subprocess, "Popen", return_value=proc), \
                mock.patch.object(ocr_frames.time, "time", side_effect=[1000.0, 2000.0]), \
                mock.patch.object(ocr_frames.time, "sleep"):
            with self.assertRaises(RuntimeError) as caught:
                ocr_frames._probe_duration(self.video)
        self.assertIn("超时", str(caught.exception))
        self.assertTrue(proc.terminated)
        self.assertTrue(proc.wait_calls)

    def test_sample_frames_cancel_during_ffprobe(self):
        proc = FakeProc(returncode=None)
        with mock.patch.object(ocr_frames.subprocess, "Popen", return_value=proc), \
                mock.patch.object(ocr_frames.time, "sleep"), \
                mock.patch.object(ocr_frames.os, "listdir", return_value=[]):
            with self.assertRaises(ocr_frames._Cancelled):
                ocr_frames.sample_frames(self.video, self.out_dir, should_stop=lambda: True)
        self.assertTrue(proc.terminated)
        self.assertTrue(proc.wait_calls)

    def test_sample_frames_cancel_during_ffmpeg(self):
        # _probe_duration 被 mock 后，sample_frames 只会为 ffmpeg 开一个子进程
        ffmpeg_proc = FakeProc(returncode=None)
        with mock.patch.object(ocr_frames, "_probe_duration", return_value=60.0), \
                mock.patch.object(ocr_frames.subprocess, "Popen", return_value=ffmpeg_proc), \
                mock.patch.object(ocr_frames.time, "sleep"), \
                mock.patch.object(ocr_frames.os, "listdir", return_value=[]):
            with self.assertRaises(ocr_frames._Cancelled):
                ocr_frames.sample_frames(self.video, self.out_dir, should_stop=lambda: True)
        self.assertTrue(ffmpeg_proc.terminated)
        self.assertTrue(ffmpeg_proc.wait_calls)

    def test_sample_frames_ffmpeg_failure_raises(self):
        ffmpeg_proc = FakeProc(returncode=1, stderr_text="模拟抽帧失败")
        with mock.patch.object(ocr_frames, "_probe_duration", return_value=60.0), \
                mock.patch.object(ocr_frames.subprocess, "Popen", return_value=ffmpeg_proc), \
                mock.patch.object(ocr_frames.time, "sleep"):
            with self.assertRaises(RuntimeError) as caught:
                ocr_frames.sample_frames(self.video, self.out_dir)
        self.assertIn("抽帧失败", str(caught.exception))
        self.assertIn("模拟抽帧失败", str(caught.exception))

    def test_sample_frames_backward_compatible_without_should_stop(self):
        files = ["f_00001.jpg"]
        proc = FakeProc(returncode=0)
        with self._probe_result(5.0), \
                mock.patch.object(ocr_frames.subprocess, "Popen", return_value=proc), \
                mock.patch.object(ocr_frames.os, "listdir", side_effect=[[], files]):
            frames, interval, duration = ocr_frames.sample_frames(self.video, self.out_dir)
        self.assertEqual(len(frames), 1)
        self.assertEqual(duration, 5.0)


def _fake_ocr_module(factory):
    """rapidocr_onnxruntime 模块替身：RapidOCR 是工厂函数。"""
    module = types.ModuleType("rapidocr_onnxruntime")
    module.RapidOCR = factory
    return module


def _rapidocr_factory(engine):
    """返回一个 RapidOCR 工厂：实例化返回 engine，避免 mock 复用导致的副作用。"""

    class Factory:
        def __call__(self, *args, **kwargs):
            return engine

    return Factory()


def _frame(idx, ts):
    return (idx, ts, f"frame_{idx:05d}.jpg")


class ThreadConfigTest(unittest.TestCase):
    def test_num_threads_applies_to_global_and_all_ocr_modules(self):
        for value, expected in ((None, 2), (1, 1), (8, 8), (0, 2), (9, 2), ("bad", 2)):
            with self.subTest(value=value):
                captured = {}

                def factory(**kwargs):
                    captured.update(kwargs)
                    return lambda path: ([], None)

                conf = {"num_threads": value} if value is not None else {}
                with mock.patch.object(ocr_frames, "sample_frames",
                                       return_value=([_frame(1, 0.0)], 5.0, 60.0)), \
                        mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": _fake_ocr_module(factory)}):
                    result = ocr_frames.run_ocr("video.mp4", "frames", conf)
                self.assertEqual(result["status"], "ok")
                for prefix in ("", "det_", "cls_", "rec_"):
                    self.assertEqual(captured.get(prefix + "intra_op_num_threads"), expected)
                    self.assertEqual(captured.get(prefix + "inter_op_num_threads"), expected)


class ParallelWorkerTest(unittest.TestCase):
    def _run(self, workers=None):
        thread_ids = []

        def factory(**kwargs):
            def engine(path):
                thread_ids.append(threading.get_ident())
                time.sleep(0.05)
                index = int(os.path.basename(path).split("_")[-1].split(".")[0])
                text = ("alpha", "汉字符号", "different sentence", "丁内容")[index - 1]
                return [["", text, 0.9]], None
            return engine

        frames = [_frame(i, (i - 1) * 5.0) for i in range(1, 5)]
        conf = {"max_frames": 400, "min_confidence": 0.55, "min_text_len": 2,
                "similarity": 0.85, "num_threads": 2}
        if workers is not None:
            conf["max_workers"] = workers
        with mock.patch.object(ocr_frames, "sample_frames",
                               return_value=(frames, 5.0, 60.0)), \
                mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": _fake_ocr_module(factory)}):
            result = ocr_frames.run_ocr("video.mp4", "frames", conf)
        return result, thread_ids

    def test_default_four_workers_process_all_frames_in_order(self):
        result, thread_ids = self._run()
        self.assertGreater(len(set(thread_ids)), 1)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["blocks"]), 4)
        self.assertEqual([b["text"] for b in result["blocks"]],
                         ["alpha", "汉字符号", "different sentence", "丁内容"])

    def test_one_worker_keeps_single_thread_path(self):
        result, thread_ids = self._run(workers=1)
        self.assertEqual(len(set(thread_ids)), 1)
        self.assertEqual(result["status"], "ok")

    def test_parallel_partial_failure_and_cancellation(self):
        frames = [_frame(i, (i - 1) * 5.0) for i in range(1, 5)]
        calls = []

        def factory(**kwargs):
            def engine(path):
                calls.append(path)
                if path.endswith("00002.jpg"):
                    raise RuntimeError("single frame failed")
                return [["", "文字" + path[-7:-4], 0.9]], None
            return engine

        conf = {"max_workers": 2, "num_threads": 2, "min_confidence": 0.55,
                "min_text_len": 2, "similarity": 0.85}
        with mock.patch.object(ocr_frames, "sample_frames", return_value=(frames, 5.0, 60.0)), \
                mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": _fake_ocr_module(factory)}):
            result = ocr_frames.run_ocr("video.mp4", "frames", conf)
        self.assertEqual(result["status"], "partial")
        self.assertIn("1 帧", result["error"])

        calls.clear()
        stop_calls = {"n": 0}

        def should_stop():
            stop_calls["n"] += 1
            return stop_calls["n"] >= 3

        with mock.patch.object(ocr_frames, "sample_frames", return_value=(frames, 5.0, 60.0)), \
                mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": _fake_ocr_module(factory)}):
            result = ocr_frames.run_ocr("video.mp4", "frames", conf, should_stop=should_stop)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["blocks"], [])

    def test_slow_frame_does_not_block_later_work_on_free_worker(self):
        third_started = threading.Event()
        first_saw_third = []

        def factory(**kwargs):
            def engine(path):
                index = int(os.path.basename(path).split("_")[-1].split(".")[0])
                if index == 1:
                    first_saw_third.append(third_started.wait(timeout=1))
                elif index == 3:
                    third_started.set()
                return [["", "内容" + str(index) + "号", 0.9]], None
            return engine

        frames = [_frame(i, (i - 1) * 5.0) for i in range(1, 5)]
        conf = {"max_workers": 2, "num_threads": 2, "min_confidence": 0.55,
                "min_text_len": 2, "similarity": 0.85}
        with mock.patch.object(ocr_frames, "sample_frames", return_value=(frames, 5.0, 60.0)), \
                mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": _fake_ocr_module(factory)}):
            result = ocr_frames.run_ocr("video.mp4", "frames", conf)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(first_saw_third, [True])

    def test_worker_count_defaults_and_bounds(self):
        for value, expected in ((None, 4), (1, 1), (4, 4), (0, 4), (5, 4), ("bad", 4)):
            with self.subTest(value=value):
                conf = {} if value is None else {"max_workers": value}
                self.assertEqual(ocr_frames._worker_count(conf), expected)


class RunOcrTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-ocr-run-")
        self.addCleanup(self.temp.cleanup)
        self.video = os.path.join(self.temp.name, "source.mp4")
        self.frames_dir = os.path.join(self.temp.name, "frames")
        self.conf = {"fps": 0.2, "max_frames": 400, "min_confidence": 0.55,
                     "min_text_len": 2, "similarity": 0.85, "max_workers": 1}

    def _engine(self, *frames):
        """RapidOCR 单帧返回契约：([item,...], elapsed)。

        每帧传入该帧识别出的 item 列表（item 形如 [box, text, score]）。
        """
        engine = mock.Mock()
        engine.side_effect = [(list(items), None) for items in frames]
        return engine

    def _patch_sample(self, frames, interval=5.0, duration=60.0):
        return mock.patch.object(
            ocr_frames, "sample_frames", return_value=(frames, interval, duration))

    def test_run_ocr_normal_and_old_call_compatible(self):
        engine = self._engine(
            [("", "第一块文字", 0.9)],
            [("", "第一块文字", 0.95)],
        )
        frames = [_frame(1, 0.0), _frame(2, 5.0)]
        with self._patch_sample(frames), \
                mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": _fake_ocr_module(_rapidocr_factory(engine))}):
            result = ocr_frames.run_ocr(self.video, self.frames_dir, self.conf)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["frames"], 2)
        self.assertEqual(len(result["blocks"]), 1)
        self.assertEqual(result["blocks"][0]["frames"], 2)
        self.assertEqual(engine.call_count, 2)

    def test_run_ocr_returns_failed_when_sample_times_out(self):
        with mock.patch.object(ocr_frames, "sample_frames",
                               side_effect=RuntimeError("抽帧超时")), \
                mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": _fake_ocr_module(_rapidocr_factory(mock.Mock()))}):
            result = ocr_frames.run_ocr(self.video, self.frames_dir, self.conf)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["frames"], 0)
        self.assertIn("抽帧超时", result["error"])

    def test_run_ocr_returns_cancelled_when_stopped_before_sampling(self):
        with mock.patch.object(ocr_frames, "sample_frames") as sample:
            result = ocr_frames.run_ocr(self.video, self.frames_dir, self.conf,
                                        should_stop=lambda: True)
        sample.assert_not_called()
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["blocks"], [])
        self.assertEqual(result["urls"], [])

    def test_run_ocr_returns_cancelled_when_stop_raised_during_sampling(self):
        with mock.patch.object(ocr_frames, "sample_frames",
                               side_effect=ocr_frames._Cancelled()), \
                mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": _fake_ocr_module(_rapidocr_factory(mock.Mock()))}):
            result = ocr_frames.run_ocr(self.video, self.frames_dir, self.conf,
                                        should_stop=lambda: False)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["blocks"], [])

    def test_run_ocr_cancels_before_next_frame_and_not_failed(self):
        calls = {"n": 0}

        def should_stop():
            calls["n"] += 1
            # 首次检查（run_ocr 入口）放行，让第 1 帧先识别；
            # 第 2 次（第 1 帧前）仍放行，第 3 次（第 2 帧前）命中取消。
            return calls["n"] > 2

        engine = self._engine(
            [("", "第一块文字", 0.9)],
            [("", "不应被识别", 0.9)],
        )
        frames = [_frame(1, 0.0), _frame(2, 5.0)]
        with self._patch_sample(frames), \
                mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": _fake_ocr_module(_rapidocr_factory(engine))}):
            result = ocr_frames.run_ocr(self.video, self.frames_dir, self.conf,
                                        should_stop=should_stop)

        self.assertEqual(result["status"], "cancelled")
        self.assertNotEqual(result["status"], "failed")
        self.assertEqual(result["blocks"], [])
        self.assertEqual(engine.call_count, 1)

    def test_run_ocr_stop_before_first_frame_skips_engine(self):
        engine = self._engine([("", "不应被识别", 0.9)])
        with self._patch_sample([_frame(1, 0.0)]), \
                mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": _fake_ocr_module(_rapidocr_factory(engine))}):
            result = ocr_frames.run_ocr(self.video, self.frames_dir, self.conf,
                                        should_stop=lambda: True)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(engine.call_count, 0)

    def test_run_ocr_passes_configured_max_width_to_sampler(self):
        engine = self._engine([("", "文字", 0.9)])
        conf = dict(self.conf, max_width=800)
        with self._patch_sample([_frame(1, 0.0)]) as sample, \
                mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": _fake_ocr_module(_rapidocr_factory(engine))}):
            result = ocr_frames.run_ocr(self.video, self.frames_dir, conf)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(sample.call_args.kwargs["max_width"], 800)

    def test_run_ocr_missing_dependency_returns_failed(self):
        with mock.patch.object(ocr_frames, "sample_frames", return_value=([], 5.0, 60.0)), \
                mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": None}):
            result = ocr_frames.run_ocr(self.video, self.frames_dir, self.conf)
        self.assertEqual(result["status"], "failed")
        self.assertIn("未安装 rapidocr-onnxruntime", result["error"])


if __name__ == "__main__":
    unittest.main()
