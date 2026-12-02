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


class SampleChangedFramesTest(unittest.TestCase):
    """兼容采样器不得丢帧：相邻画面完全相同也必须保留完整时间轴。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-ocr-compat-")
        self.addCleanup(self.temp.cleanup)
        self.video = os.path.join(self.temp.name, "source.mp4")
        self.out_dir = os.path.join(self.temp.name, "frames")
        os.makedirs(self.out_dir)

    def test_compat_sampler_keeps_adjacent_identical_frames(self):
        from PIL import Image
        names = []
        for idx in range(1, 4):
            name = f"f_{idx:05d}.jpg"
            Image.new("RGB", (16, 16), (10, 20, 30)).save(
                os.path.join(self.out_dir, name))
            names.append(name)
        proc = FakeProc(returncode=0)
        with mock.patch.object(ocr_frames, "_probe_duration", return_value=15.0), \
                mock.patch.object(ocr_frames.subprocess, "Popen", return_value=proc), \
                mock.patch.object(ocr_frames.os, "listdir", side_effect=[[], names]):
            frames, interval, duration = ocr_frames.sample_changed_frames(
                self.video, self.out_dir)

        self.assertEqual(duration, 15.0)
        self.assertAlmostEqual(interval, 5.0)
        self.assertEqual([f[0] for f in frames], [1, 2, 3])
        self.assertEqual([round(f[1], 3) for f in frames], [0.0, 5.0, 10.0])

    def test_compat_sampler_matches_full_timeline_sampler(self):
        frames = [_frame(i, (i - 1) * 5.0) for i in range(1, 4)]
        with mock.patch.object(ocr_frames, "sample_frames",
                               return_value=(frames, 5.0, 15.0)) as sample:
            kept, interval, duration = ocr_frames.sample_changed_frames(
                self.video, self.out_dir, fps=0.2)
        sample.assert_called_once()
        self.assertIs(kept, frames)
        self.assertEqual((interval, duration), (5.0, 15.0))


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


class SparseFrameIndexTest(unittest.TestCase):
    """共享采样可能给出不连续的帧号（1,3,5…）；OCR 结果必须按列表位置

    对应回各自的帧与时间戳，既不能丢帧，也不能按 frame_no-1 做位置索引。
    """

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-ocr-sparse-")
        self.addCleanup(self.temp.cleanup)
        self.video = os.path.join(self.temp.name, "source.mp4")
        self.frames_dir = os.path.join(self.temp.name, "frames")

    def _factory(self, texts):
        """按帧文件名中的序号返回该帧文本，序号缺失即视为编程错误。"""
        seen = []

        def factory(**kwargs):
            def engine(path):
                index = int(os.path.basename(path).split("_")[-1].split(".")[0])
                seen.append(index)
                return [["", texts[index], 0.9]], None
            return engine

        return factory, seen

    def test_sparse_frame_numbers_map_to_their_own_timestamps(self):
        texts = {1: "完全不同的甲内容", 3: "另一种乙描述", 5: "第三段丙文字"}
        factory, seen = self._factory(texts)
        frames = [(1, 0.0, "frame_00001.jpg"), (3, 10.0, "frame_00003.jpg"),
                  (5, 20.0, "frame_00005.jpg")]
        conf = {"max_workers": 4, "num_threads": 2, "min_confidence": 0.55,
                "min_text_len": 2, "similarity": 0.95}
        with mock.patch.object(ocr_frames, "sample_frames",
                               return_value=(frames, 5.0, 60.0)), \
                mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": _fake_ocr_module(factory)}):
            result = ocr_frames.run_ocr(self.video, self.frames_dir, conf)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["frames"], 3)
        self.assertEqual(sorted(seen), [1, 3, 5])
        self.assertEqual([b["text"] for b in result["blocks"]],
                         [texts[1], texts[3], texts[5]])
        self.assertEqual([b["start"] for b in result["blocks"]], [0.0, 10.0, 20.0])
        self.assertEqual([b["end"] for b in result["blocks"]], [5.0, 15.0, 25.0])

    def test_sparse_frames_after_middle_drop_do_not_shift_timestamps(self):
        texts = {1: "开场白画面文字", 2: "中段乙标题", 4: "结尾第四段字幕"}
        factory, seen = self._factory(texts)
        frames = [(1, 0.0, "frame_00001.jpg"), (2, 5.0, "frame_00002.jpg"),
                  (4, 15.0, "frame_00004.jpg")]
        conf = {"max_workers": 4, "num_threads": 2, "min_confidence": 0.55,
                "min_text_len": 2, "similarity": 0.95}
        with mock.patch.object(ocr_frames, "sample_frames",
                               return_value=(frames, 5.0, 60.0)), \
                mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": _fake_ocr_module(factory)}):
            result = ocr_frames.run_ocr(self.video, self.frames_dir, conf)

        self.assertEqual(result["status"], "ok")
        self.assertEqual([b["text"] for b in result["blocks"]],
                         [texts[1], texts[2], texts[4]])
        self.assertEqual([b["start"] for b in result["blocks"]], [0.0, 5.0, 15.0])

    def test_sparse_frames_with_shared_sampled_keep_mapping(self):
        texts = {2: "共享采样甲", 7: "共享采样乙", 9: "共享采样丙"}
        factory, seen = self._factory(texts)
        frames = [(2, 5.0, "frame_00002.jpg"), (7, 30.0, "frame_00007.jpg"),
                  (9, 40.0, "frame_00009.jpg")]
        conf = {"max_workers": 4, "num_threads": 2, "min_confidence": 0.55,
                "min_text_len": 2, "similarity": 0.95}
        with mock.patch.object(ocr_frames, "sample_frames") as sample, \
                mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": _fake_ocr_module(factory)}):
            result = ocr_frames.run_ocr(self.video, self.frames_dir, conf,
                                        sampled=(frames, 5.0, 60.0))

        sample.assert_not_called()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["frames"], 3)
        self.assertEqual(sorted(seen), [2, 7, 9])
        self.assertEqual([b["text"] for b in result["blocks"]],
                         [texts[2], texts[7], texts[9]])
        self.assertEqual([b["start"] for b in result["blocks"]], [5.0, 30.0, 40.0])

    def test_sparse_frames_partial_failure_keeps_other_frames_aligned(self):
        texts = {1: "甲帧文字", 4: "丁帧文字", 6: "己帧文字"}
        calls = []

        def factory(**kwargs):
            def engine(path):
                index = int(os.path.basename(path).split("_")[-1].split(".")[0])
                calls.append(index)
                if index == 4:
                    raise RuntimeError("single frame failed")
                return [["", texts[index], 0.9]], None
            return engine

        frames = [(1, 0.0, "frame_00001.jpg"), (4, 15.0, "frame_00004.jpg"),
                  (6, 25.0, "frame_00006.jpg")]
        conf = {"max_workers": 4, "num_threads": 2, "min_confidence": 0.55,
                "min_text_len": 2, "similarity": 0.95}
        with mock.patch.object(ocr_frames, "sample_frames",
                               return_value=(frames, 5.0, 60.0)), \
                mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": _fake_ocr_module(factory)}):
            result = ocr_frames.run_ocr(self.video, self.frames_dir, conf)

        self.assertEqual(result["status"], "partial")
        self.assertIn("1 帧", result["error"])
        self.assertEqual([b["text"] for b in result["blocks"]],
                         [texts[1], texts[6]])
        self.assertEqual([b["start"] for b in result["blocks"]], [0.0, 25.0])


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


class _FrameContentMixin:
    """临时目录里写真实帧文件：去重只认 SHA-256 内容，必须能读到字节。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-ocr-content-")
        self.addCleanup(self.temp.cleanup)
        self.frames_dir = self.temp.name
        self.conf = {"max_workers": 1, "num_threads": 1, "min_confidence": 0.55,
                     "min_text_len": 2, "similarity": 0.85}

    def _frame_file(self, idx, payload):
        path = os.path.join(self.frames_dir, f"frame_{idx:05d}.jpg")
        if payload is not None:
            with open(path, "wb") as file:
                file.write(payload if isinstance(payload, bytes) else payload.encode("utf-8"))
        return (idx, (idx - 1) * 5.0, path)

    def _run(self, frames, factory, **overrides):
        conf = dict(self.conf, **overrides)
        with mock.patch.object(ocr_frames, "sample_frames",
                               return_value=(frames, 5.0, 60.0)), \
                mock.patch.dict(sys.modules,
                                {"rapidocr_onnxruntime": _fake_ocr_module(factory)}):
            return ocr_frames.run_ocr("video.mp4", self.frames_dir, conf)


class ContentDedupTest(_FrameContentMixin, unittest.TestCase):
    """A) 完全相同内容只识别一次；同内容帧保留各自时间戳；不做近似去重。"""

    def _text_engine(self, text_fn, calls=None):
        def factory(**kwargs):
            def engine(path):
                if calls is not None:
                    calls.append(os.path.basename(path))
                return [["", text_fn(path), 0.9]], None
            return engine
        return factory

    def test_identical_content_runs_ocr_once_and_keeps_timeline(self):
        frames = [self._frame_file(1, b"\x00same-image-bytes"),
                  self._frame_file(2, b"\x00same-image-bytes"),
                  self._frame_file(3, b"\x00same-image-bytes")]
        calls = []
        result = self._run(frames, self._text_engine(lambda p: "同一画面文字", calls))

        self.assertEqual(calls, ["frame_00001.jpg"])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["frames_total"], 3)
        self.assertEqual(result["frames_reused"], 2)
        # 相邻同文合并语义不变：三帧同文仍合成一块，覆盖完整时间轴
        self.assertEqual(len(result["blocks"]), 1)
        block = result["blocks"][0]
        self.assertEqual((block["start"], block["end"], block["frames"]), (0.0, 15.0, 3))

    def test_reused_frame_keeps_its_own_timestamp(self):
        frames = [self._frame_file(1, b"content-A"), self._frame_file(2, b"content-A"),
                  self._frame_file(3, b"content-B"), self._frame_file(4, b"content-C")]
        texts = {1: "甲甲甲画面", 3: "乙乙乙字幕", 4: "丙丙丙标题"}
        calls = []
        result = self._run(frames, self._text_engine(
            lambda p: texts[int(os.path.basename(p)[6:11])], calls))

        self.assertEqual(calls, ["frame_00001.jpg", "frame_00003.jpg", "frame_00004.jpg"])
        self.assertEqual([b["text"] for b in result["blocks"]], [texts[1], texts[3], texts[4]])
        self.assertEqual([(b["start"], b["end"]) for b in result["blocks"]],
                         [(0.0, 10.0), (10.0, 15.0), (15.0, 20.0)])
        self.assertEqual(result["frames_reused"], 1)

    def test_near_identical_bytes_are_not_deduped(self):
        frames = [self._frame_file(1, b"frame-hello-123"), self._frame_file(2, b"frame-hello-124")]
        calls = []
        result = self._run(frames, self._text_engine(
            lambda p: "前段甲文字" if p.endswith("00001.jpg") else "后段乙文字", calls))

        self.assertEqual(calls, ["frame_00001.jpg", "frame_00002.jpg"])
        self.assertEqual(result["frames_reused"], 0)
        self.assertEqual(len(result["blocks"]), 2)

    def test_unreadable_frames_are_not_deduped(self):
        frames = [_frame(1, 0.0), _frame(2, 5.0)]
        calls = []
        result = self._run(frames, self._text_engine(lambda p: "同文" + p[-6:-4], calls))

        self.assertEqual(len(calls), 2)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["frames_reused"], 0)

    def test_parallel_reuse_maps_to_its_own_representative(self):
        frames = [self._frame_file(1, b"parallel-A"),
                  self._frame_file(2, b"parallel-B"),
                  self._frame_file(3, b"parallel-A")]
        texts = {1: "甲画面第一", 2: "乙画面第二", 3: "本帧不应被识别"}
        calls = []
        result = self._run(frames, self._text_engine(
            lambda p: texts[int(os.path.basename(p)[6:11])], calls), max_workers=2)

        self.assertEqual(sorted(calls), ["frame_00001.jpg", "frame_00002.jpg"])
        self.assertEqual(result["frames_reused"], 1)
        self.assertEqual([b["text"] for b in result["blocks"]],
                         [texts[1], texts[2], texts[1]])
        self.assertEqual([b["start"] for b in result["blocks"]], [0.0, 5.0, 10.0])


class OcrMetricsTest(_FrameContentMixin, unittest.TestCase):
    """B) 真实指标：frames_total / frames_reused / engines_initialized / init_ms / inference_ms。"""

    def test_metrics_report_real_work(self):
        frames = [self._frame_file(1, b"dup-content"),
                  self._frame_file(2, b"dup-content")]

        def factory(**kwargs):
            time.sleep(0.03)

            def engine(path):
                time.sleep(0.02)
                return [["", "同一文字", 0.9]], None
            return engine

        result = self._run(frames, factory)

        self.assertEqual(result["frames_total"], 2)
        self.assertEqual(result["frames_done"], 2)
        self.assertEqual(result["frames_reused"], 1)
        self.assertEqual(result["engines_initialized"], 1)
        self.assertGreaterEqual(result["init_ms"], 25.0)
        self.assertGreaterEqual(result["inference_ms"], 15.0)

    def test_inference_ms_excludes_engine_initialization(self):
        frames = [self._frame_file(1, b"only-frame")]

        def factory(**kwargs):
            time.sleep(0.08)
            return lambda path: ([["", "文字", 0.9]], None)

        result = self._run(frames, factory)

        self.assertEqual(result["engines_initialized"], 1)
        self.assertGreaterEqual(result["init_ms"], 60.0)
        self.assertLess(result["inference_ms"], 40.0)

    def test_empty_sampled_frames_report_zero_metrics(self):
        result = self._run([], lambda **kwargs: mock.Mock())

        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["frames_total"], 0)
        self.assertEqual(result["frames_done"], 0)
        self.assertEqual(result["frames_reused"], 0)
        self.assertEqual(result["engines_initialized"], 0)
        self.assertEqual(result["init_ms"], 0.0)
        self.assertEqual(result["inference_ms"], 0.0)

    def test_reuse_also_saves_engine_initialization(self):
        frames = [self._frame_file(i, b"same") for i in (1, 2, 3)]

        def factory(**kwargs):
            return lambda path: ([["", "同一文字", 0.9]], None)

        result = self._run(frames, factory, max_workers=4)

        self.assertEqual(result["frames_reused"], 2)
        self.assertEqual(result["engines_initialized"], 1)


class OcrProgressTest(_FrameContentMixin, unittest.TestCase):
    """C) 可选 on_progress(dict)：每个时间轴位置完成后回调，回调异常不影响 OCR。"""

    REPORT_KEYS = {"frames_total", "frames_done", "frames_reused", "init_ms", "inference_ms"}

    def _factory(self):
        def factory(**kwargs):
            return lambda path: ([["", "画面文字", 0.9]], None)
        return factory

    def test_progress_reports_every_timeline_position(self):
        frames = [self._frame_file(1, b"p1"), self._frame_file(2, b"p1"),
                  self._frame_file(3, b"p3")]
        reports = []
        with mock.patch.object(ocr_frames, "sample_frames",
                               return_value=(frames, 5.0, 60.0)), \
                mock.patch.dict(sys.modules,
                                {"rapidocr_onnxruntime": _fake_ocr_module(self._factory())}):
            result = ocr_frames.run_ocr("video.mp4", self.frames_dir, self.conf,
                                        on_progress=reports.append)

        self.assertEqual(len(reports), 3)
        for report in reports:
            self.assertEqual(set(report), self.REPORT_KEYS)
            self.assertEqual(report["frames_total"], 3)
        self.assertEqual([r["frames_done"] for r in reports], [1, 2, 3])
        self.assertEqual([r["frames_reused"] for r in reports], [0, 1, 1])
        self.assertEqual([r["init_ms"] for r in reports],
                         sorted(r["init_ms"] for r in reports))
        self.assertEqual([r["inference_ms"] for r in reports],
                         sorted(r["inference_ms"] for r in reports))
        self.assertEqual(reports[-1]["frames_reused"], result["frames_reused"])
        self.assertEqual(reports[-1]["init_ms"], result["init_ms"])
        self.assertEqual(reports[-1]["inference_ms"], result["inference_ms"])

    def test_progress_reports_after_failed_frame(self):
        frames = [self._frame_file(1, b"ok1"), self._frame_file(2, b"bad"),
                  self._frame_file(3, b"ok3")]

        def factory(**kwargs):
            def engine(path):
                if path.endswith("00002.jpg"):
                    raise RuntimeError("single frame failed")
                return [["", "正常文字", 0.9]], None
            return engine

        reports = []
        with mock.patch.object(ocr_frames, "sample_frames",
                               return_value=(frames, 5.0, 60.0)), \
                mock.patch.dict(sys.modules,
                                {"rapidocr_onnxruntime": _fake_ocr_module(factory)}):
            result = ocr_frames.run_ocr("video.mp4", self.frames_dir, self.conf,
                                        on_progress=reports.append)

        self.assertEqual(result["status"], "partial")
        self.assertEqual([r["frames_done"] for r in reports], [1, 2, 3])

    def test_progress_callback_exception_does_not_break_ocr(self):
        frames = [self._frame_file(1, b"x1"), self._frame_file(2, b"x1")]

        def explode(report):
            raise RuntimeError("callback exploded")

        with mock.patch.object(ocr_frames, "sample_frames",
                               return_value=(frames, 5.0, 60.0)), \
                mock.patch.dict(sys.modules,
                                {"rapidocr_onnxruntime": _fake_ocr_module(self._factory())}):
            result = ocr_frames.run_ocr("video.mp4", self.frames_dir, self.conf,
                                        on_progress=explode)

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["frames_reused"], 1)
        self.assertEqual(len(result["blocks"]), 1)


class InitFailureTest(_FrameContentMixin, unittest.TestCase):
    """D) 模型初始化失败必须与逐帧识别失败区分：status=failed 且错误信息可辨识。"""

    def test_engine_init_failure_is_failed_not_partial(self):
        frames = [self._frame_file(1, b"i1"), self._frame_file(2, b"i2")]

        def factory(**kwargs):
            raise RuntimeError("模型权重缺失")

        result = self._run(frames, factory)

        self.assertEqual(result["status"], "failed")
        self.assertIn("初始化", result["error"])
        self.assertIn("模型权重缺失", result["error"])
        self.assertNotIn("帧文字识别失败", result["error"])
        self.assertEqual(result["blocks"], [])
        self.assertEqual(result["urls"], [])
        self.assertEqual(result["engines_initialized"], 0)

    def test_engine_init_failure_with_parallel_workers_is_failed(self):
        frames = [self._frame_file(i, f"p{i}".encode()) for i in (1, 2, 3)]

        def factory(**kwargs):
            raise RuntimeError("onnxruntime provider 初始化失败")

        result = self._run(frames, factory, max_workers=2)

        self.assertEqual(result["status"], "failed")
        self.assertIn("初始化", result["error"])
        self.assertEqual(result["blocks"], [])

    def test_single_frame_recognition_failure_stays_partial(self):
        frames = [self._frame_file(1, b"r1"), self._frame_file(2, b"r2")]

        def factory(**kwargs):
            def engine(path):
                raise RuntimeError("single frame failed")
            return engine

        result = self._run(frames, factory)

        self.assertEqual(result["status"], "partial")
        self.assertIn("帧文字识别失败", result["error"])
        self.assertNotIn("初始化", result["error"])
        self.assertEqual(result["engines_initialized"], 1)


class BlockContinuityTest(_FrameContentMixin, unittest.TestCase):
    """E) 相邻同文合并只允许发生在相邻采样位置：空帧/识别失败帧必须打断块。"""

    def _text_engine(self, texts):
        def factory(**kwargs):
            def engine(path):
                index = int(os.path.basename(path)[6:11])
                text = texts.get(index)
                if text is None:
                    return [], None
                return [["", text, 0.9]], None
            return engine
        return factory

    def test_empty_frame_breaks_continuity(self):
        frames = [self._frame_file(i, f"empty{i}".encode()) for i in (1, 2, 3)]
        texts = {1: "同一句画面文字", 2: None, 3: "同一句画面文字"}
        result = self._run(frames, self._text_engine(texts))

        self.assertEqual(result["status"], "ok")
        self.assertEqual([(b["start"], b["end"]) for b in result["blocks"]],
                         [(0.0, 5.0), (10.0, 15.0)])
        self.assertEqual([b["frames"] for b in result["blocks"]], [1, 1])

    def test_failed_frame_breaks_continuity(self):
        frames = [self._frame_file(i, f"failed{i}".encode()) for i in (1, 2, 3)]

        def factory(**kwargs):
            def engine(path):
                if path.endswith("frame_00002.jpg"):
                    raise RuntimeError("single frame failed")
                return [["", "同一句画面文字", 0.9]], None
            return engine

        result = self._run(frames, factory)

        self.assertEqual(result["status"], "partial")
        self.assertIn("1 帧", result["error"])
        self.assertEqual([(b["start"], b["end"]) for b in result["blocks"]],
                         [(0.0, 5.0), (10.0, 15.0)])
        self.assertEqual([b["frames"] for b in result["blocks"]], [1, 1])

    def test_low_confidence_only_frame_breaks_continuity(self):
        frames = [self._frame_file(i, f"low{i}".encode()) for i in (1, 2, 3)]

        def factory(**kwargs):
            def engine(path):
                if path.endswith("frame_00002.jpg"):
                    return [["", "同一句画面文字", 0.10]], None
                return [["", "同一句画面文字", 0.9]], None
            return engine

        result = self._run(frames, factory)

        self.assertEqual(result["status"], "ok")
        self.assertEqual([(b["start"], b["end"]) for b in result["blocks"]],
                         [(0.0, 5.0), (10.0, 15.0)])

    def test_adjacent_same_text_still_merges(self):
        frames = [self._frame_file(i, f"merge{i}".encode()) for i in (1, 2, 3)]
        texts = {i: "连续三帧同一文字" for i in (1, 2, 3)}
        result = self._run(frames, self._text_engine(texts))

        self.assertEqual(len(result["blocks"]), 1)
        block = result["blocks"][0]
        self.assertEqual((block["start"], block["end"], block["frames"]), (0.0, 15.0, 3))


class CancelFramesDoneTest(_FrameContentMixin, unittest.TestCase):
    """F) 取消时 frames_done 记录真实已完成位置数，而不是固定写 0。"""

    def _run(self, frames, should_stop=None, on_progress=None, **overrides):
        conf = dict(self.conf, **overrides)

        def factory(**kwargs):
            return lambda path: ([["", "画面文字", 0.9]], None)

        with mock.patch.object(ocr_frames, "sample_frames",
                               return_value=(frames, 5.0, 60.0)), \
                mock.patch.dict(sys.modules,
                                {"rapidocr_onnxruntime": _fake_ocr_module(factory)}):
            return ocr_frames.run_ocr("video.mp4", self.frames_dir, conf,
                                      should_stop=should_stop, on_progress=on_progress)

    def test_cancel_records_real_completed_positions(self):
        frames = [self._frame_file(i, f"done{i}".encode()) for i in range(1, 5)]
        calls = {"n": 0}

        def should_stop():
            calls["n"] += 1
            # 入口与第 1 个位置放行；第 2 个位置前命中取消。
            return calls["n"] > 2

        reports = []
        result = self._run(frames, should_stop=should_stop, on_progress=reports.append)

        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["frames_total"], 4)
        self.assertEqual(result["frames_done"], 1)
        self.assertEqual(result["blocks"], [])
        self.assertEqual([r["frames_done"] for r in reports], [1])

    def test_cancel_after_three_positions_reports_three(self):
        frames = [self._frame_file(i, f"late{i}".encode()) for i in range(1, 5)]
        calls = {"n": 0}

        def should_stop():
            calls["n"] += 1
            return calls["n"] > 4

        result = self._run(frames, should_stop=should_stop)

        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["frames_done"], 3)

    def test_cancel_before_first_position_keeps_zero(self):
        frames = [self._frame_file(i, f"early{i}".encode()) for i in range(1, 3)]
        result = self._run(frames, should_stop=lambda: True)

        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["frames_done"], 0)


if __name__ == "__main__":
    unittest.main()
