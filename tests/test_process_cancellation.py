# -*- coding: utf-8 -*-
"""流水线子进程取消与超时回归：Popen 轮询、terminate→wait→kill、进程树清理、
ASR/OCR 取消转义成语义正确的暂停/删除，取消不落 failed、OCR 取消不落孤儿结果。

全部离线：subprocess 用假 Popen 替代，不启动真实浏览器/ffmpeg/模型/网络。
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import uuid
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import control
import db
import events
import pipeline
import asr_backends


def _raise(exc):
    raise exc


class FakeProc:
    """最小化的 Popen 替身，覆盖 pipeline.run 所需的 poll/wait/terminate/kill/stdout/stderr。"""

    def __init__(self, returncode=0, poll_values=None, stdout=(), stderr=(),
                 exit_on_terminate=True):
        self.returncode = returncode
        self.pid = 12345
        self._poll_values = list(poll_values or [])
        self.stdout = list(stdout)
        self.stderr = list(stderr)
        self.exit_on_terminate = exit_on_terminate
        self.terminated = False
        self.killed = False
        self.waited = []

    def poll(self):
        if self._poll_values:
            return self._poll_values.pop(0)
        return self.returncode

    def terminate(self):
        self.terminated = True
        if self.exit_on_terminate:
            self.returncode = 0

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        self.waited.append(timeout)
        if self.returncode is None:
            raise subprocess.TimeoutExpired(["fake"], timeout)
        return self.returncode


def _fake_completed(args=("fake",), returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args, returncode, stdout, stderr)


class RunCancellationTest(unittest.TestCase):
    """pipeline.run：正常返回、超时清理、checkpoint 取消清理与进程树终止。"""

    def test_run_returns_completed_process_on_success(self):
        proc = FakeProc(returncode=0, stdout=["out1\n", "out2\n"], stderr=["err\n"])
        with mock.patch.object(pipeline.subprocess, "Popen", return_value=proc) as popen, \
                mock.patch.object(pipeline.time, "sleep"):
            result = pipeline.run(["ffprobe", "-version"], timeout=60)

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "out1\nout2\n")
        self.assertEqual(result.stderr, "err\n")
        self.assertEqual(result.args, ["ffprobe", "-version"])
        _, kwargs = popen.call_args
        self.assertFalse(kwargs.get("shell", False))
        if os.name == "nt":
            self.assertIn("creationflags", kwargs)

    def test_run_timeout_kills_and_raises_timeout_expired(self):
        proc = FakeProc(returncode=None)
        with mock.patch.object(pipeline.subprocess, "Popen", return_value=proc), \
                mock.patch.object(pipeline.time, "time", side_effect=[0.0, 61.0]), \
                mock.patch.object(pipeline.time, "sleep"):
            with self.assertRaises(subprocess.TimeoutExpired) as caught:
                pipeline.run(["ffmpeg", "-i", "in"], timeout=60)

        self.assertTrue(proc.killed)
        self.assertTrue(proc.waited)
        self.assertEqual(caught.exception.cmd, ["ffmpeg", "-i", "in"])

    def test_checkpoint_cancel_terminates_then_waits_then_raises(self):
        class _Boom(pipeline._Canceled):
            pass

        proc = FakeProc(returncode=None, exit_on_terminate=True)
        with mock.patch.object(pipeline.subprocess, "Popen", return_value=proc), \
                mock.patch.object(pipeline.time, "sleep"):
            with self.assertRaises(_Boom):
                pipeline.run(["python", "grab.py"], timeout=300,
                             checkpoint=lambda: _raise(_Boom()))

        self.assertTrue(proc.terminated)
        self.assertFalse(proc.killed)      # terminate 已退出，不再 kill
        self.assertEqual(proc.waited, [10])

    def test_checkpoint_cancel_kills_when_terminate_does_not_exit(self):
        class _Boom(pipeline._Canceled):
            pass

        proc = FakeProc(returncode=None, exit_on_terminate=False)
        with mock.patch.object(pipeline.subprocess, "Popen", return_value=proc), \
                mock.patch.object(pipeline.time, "sleep"):
            with self.assertRaises(_Boom):
                pipeline.run(["python", "grab.py"], timeout=300,
                             checkpoint=lambda: _raise(_Boom()))

        self.assertTrue(proc.terminated)
        self.assertTrue(proc.killed)       # terminate 未退出，升级 kill

    def test_checkpoint_pause_uses_taskkill_tree_for_douyin(self):
        with mock.patch.object(pipeline.subprocess, "Popen",
                               return_value=FakeProc(returncode=None)), \
                mock.patch.object(pipeline.subprocess, "run",
                                  return_value=_fake_completed()) as taskkill, \
                mock.patch.object(pipeline.time, "sleep"):
            with self.assertRaises(pipeline._Paused):
                pipeline.run(["python", "douyin_grab.py"], timeout=300,
                             checkpoint=lambda: _raise(pipeline._Paused()),
                             kill_tree=True)

        calls = [c.args[0] for c in taskkill.call_args_list]
        self.assertTrue(any(c[:2] == ["taskkill", "/PID"] and "/T" in c for c in calls),
                        f"抖音抓取必须用 taskkill /T 终止进程树：{calls}")

    def test_unexpected_checkpoint_exception_terminates_process(self):
        """checkpoint 抛非取消类异常时同样要收尾子进程，不能留下孤儿。"""
        proc = FakeProc(returncode=None, exit_on_terminate=True)
        with mock.patch.object(pipeline.subprocess, "Popen", return_value=proc), \
                mock.patch.object(pipeline.time, "sleep"):
            with self.assertRaises(RuntimeError):
                pipeline.run(["ffmpeg", "-i", "in"], timeout=60,
                             checkpoint=lambda: _raise(RuntimeError("检查点崩溃")))

        self.assertTrue(proc.terminated, "非取消异常也必须终止子进程")
        self.assertEqual(proc.waited, [10])

    def test_unexpected_exception_still_cleans_process_tree(self):
        proc = FakeProc(returncode=None)
        with mock.patch.object(pipeline.subprocess, "Popen", return_value=proc), \
                mock.patch.object(pipeline.subprocess, "run",
                                  return_value=_fake_completed()) as taskkill, \
                mock.patch.object(pipeline.time, "sleep"):
            with self.assertRaises(RuntimeError):
                pipeline.run(["yt-dlp", "url"], timeout=60,
                             checkpoint=lambda: _raise(RuntimeError("检查点崩溃")),
                             kill_tree=True)

        calls = [c.args[0] for c in taskkill.call_args_list]
        self.assertTrue(any(c[:2] == ["taskkill", "/PID"] and "/T" in c for c in calls),
                        f"非取消异常也要按进程树清理：{calls}")

    def test_run_timeout_with_kill_tree_uses_taskkill_force(self):
        """超时同样要按进程树清理（/T /F），不能只杀父进程留下 ffmpeg/Edge 子进程。"""
        proc = FakeProc(returncode=None, exit_on_terminate=False)
        with mock.patch.object(pipeline.subprocess, "Popen", return_value=proc), \
                mock.patch.object(pipeline.subprocess, "run",
                                  return_value=_fake_completed()) as taskkill, \
                mock.patch.object(pipeline.time, "time", side_effect=[0.0, 61.0]), \
                mock.patch.object(pipeline.time, "sleep"):
            with self.assertRaises(subprocess.TimeoutExpired):
                pipeline.run(["python", "douyin_grab.py"], timeout=60, kill_tree=True)

        calls = [c.args[0] for c in taskkill.call_args_list]
        self.assertTrue(
            any(c[:2] == ["taskkill", "/PID"] and "/T" in c and "/F" in c for c in calls),
            f"超时清理必须用 taskkill /T /F 终止进程树：{calls}")
        self.assertEqual(proc.waited, [10])

    def test_taskkill_nonzero_exit_falls_back_to_terminate(self):
        """taskkill 返回非零（进程已不存在/拒绝访问）时必须退回 terminate/kill。"""
        proc = FakeProc(returncode=None, exit_on_terminate=True)
        with mock.patch.object(pipeline.subprocess, "Popen", return_value=proc), \
                mock.patch.object(pipeline.subprocess, "run",
                                  return_value=_fake_completed(returncode=1)) as taskkill, \
                mock.patch.object(pipeline.time, "sleep"):
            with self.assertRaises(pipeline._Paused):
                pipeline.run(["python", "grab.py"], timeout=300,
                             checkpoint=lambda: _raise(pipeline._Paused()),
                             kill_tree=True)

        calls = [c.args[0] for c in taskkill.call_args_list]
        self.assertTrue(any("/T" in c for c in calls))
        self.assertTrue(proc.terminated, "taskkill 失败必须退回 terminate")
        self.assertFalse(proc.killed)


class PipelineProcessCancellationTest(unittest.TestCase):
    """pipeline.process 把取消转成语义正确的暂停/删除，且不落 failed / 孤儿 OCR。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-cancel-")
        self.addCleanup(self.temp.cleanup)
        self.old_db_path = db.DB_PATH
        self.old_pipeline_base = pipeline.BASE
        db.DB_PATH = os.path.join(self.temp.name, "data", "app.db")
        pipeline.BASE = self.temp.name
        os.makedirs(os.path.join(self.temp.name, "work"), exist_ok=True)
        with control._lock:
            control._flags.clear()
            control._prev_status.clear()
        self.addCleanup(self._restore)
        db.init()
        self.vids = []

    def _restore(self):
        for vid in self.vids:
            control.forget(vid)
            events.forget(vid)
        db.DB_PATH = self.old_db_path
        pipeline.BASE = self.old_pipeline_base

    def _task(self):
        vid = db.create_video("local://cancel-" + uuid.uuid4().hex, "local")
        workdir = os.path.join(self.temp.name, "work", vid)
        os.makedirs(workdir, exist_ok=True)
        video = os.path.join(workdir, "source.mp4")
        with open(video, "wb") as file:
            file.write(b"fake video")
        db.update(vid, status="processing", workdir=workdir, video_path=video, platform="local")
        self.vids.append(vid)
        return vid, video

    def _cfg(self, ocr_enabled=False):
        return {
            "download": {"format": "bv*+ba/b"},
            "paths": {"models": self.temp.name},
            "ocr": {"enabled": ocr_enabled},
            "diarization": {"enabled": False},
        }

    def _common_patches(self, cfg, vid):
        return [
            mock.patch.object(pipeline, "load_config", return_value=cfg),
            mock.patch.object(pipeline, "download", side_effect=AssertionError("复用不应重新下载")),
            mock.patch.object(pipeline, "probe_streams", return_value=[{"codec_type": "audio"}]),
            mock.patch.object(pipeline, "probe_duration", return_value=60.0),
            mock.patch.object(pipeline.metadata, "cover_from_video", return_value=None),
            mock.patch.object(pipeline.ocr_frames, "sample_changed_frames",
                              return_value=([], 5.0, 60.0)),
            mock.patch.object(pipeline, "extract_audio",
                              return_value=os.path.join(self.temp.name, "work", vid, "audio.wav")),
            mock.patch.object(pipeline.asr_config, "resolve", return_value={"backend": "local"}),
        ]

    def test_force_rebuild_discards_audio_from_previous_round(self):
        """force 重建重新下载视频后，上一轮的 audio.16k.wav 必须作废。"""
        vid = db.create_video("local://force-" + uuid.uuid4().hex, "local")
        workdir = os.path.join(self.temp.name, "work", vid)
        os.makedirs(workdir, exist_ok=True)
        old_audio = os.path.join(workdir, "audio.16k.wav")
        with open(old_audio, "wb") as file:
            file.write(b"RIFF" + b"old" * 4096)
        self.vids.append(vid)

        def fake_download(source, target_dir, cfg, checkpoint=None):
            path = os.path.join(target_dir, "source.mp4")
            with open(path, "wb") as file:
                file.write(b"new video")
            return path, "local"

        cfg = self._cfg()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(pipeline, "load_config", return_value=cfg))
            stack.enter_context(mock.patch.object(pipeline, "download", side_effect=fake_download))
            stack.enter_context(mock.patch.object(pipeline, "probe_streams",
                                                 return_value=[{"codec_type": "audio"}]))
            stack.enter_context(mock.patch.object(pipeline, "probe_duration", return_value=60.0))
            stack.enter_context(mock.patch.object(pipeline.metadata, "cover_from_video",
                                                 return_value=None))
            stack.enter_context(mock.patch.object(pipeline, "extract_audio",
                                                 return_value="audio.wav"))
            stack.enter_context(mock.patch.object(pipeline.asr_config, "resolve",
                                                 return_value={"backend": "local"}))
            stack.enter_context(mock.patch.object(
                pipeline, "transcribe",
                return_value={"segments": [], "backend": "local"}))
            stack.enter_context(mock.patch.object(pipeline, "_auto_summary"))
            db.update(vid, status="processing", workdir=workdir, force=1)
            pipeline.process(vid)

        self.assertFalse(os.path.exists(old_audio),
                         "force 重建后不得把上一轮的音频留给新视频")

    def test_asr_cancelled_when_paused_yields_and_keeps_paused(self):
        vid, video = self._task()
        seen = {}

        def transcribe_cancel(audio, asr_cfg, models_dir, on_segment=None,
                              effective_backend=None, should_stop=None):
            seen["should_stop"] = should_stop
            self.assertTrue(control.pause(vid))
            raise pipeline.ASRCancelled("转写被取消")

        with contextlib.ExitStack() as stack:
            for patch in self._common_patches(self._cfg(), vid):
                stack.enter_context(patch)
            stack.enter_context(mock.patch.object(pipeline, "transcribe",
                                                  side_effect=transcribe_cancel))
            with self.assertRaises(pipeline._Paused):
                pipeline.process(vid)

        self.assertTrue(callable(seen.get("should_stop")))
        self.assertEqual(db.get(vid)["status"], "paused")
        self.assertIsNone(db.get(vid)["error"])
        self.assertFalse(any(e.get("status") == "failed" for e in events.recent(vid)))

    def test_asr_cancelled_when_deleted_raises_canceled(self):
        vid, video = self._task()

        def transcribe_cancel(audio, asr_cfg, models_dir, on_segment=None,
                              effective_backend=None, should_stop=None):
            with db.conn() as conn:
                conn.execute("DELETE FROM videos WHERE id=?", (vid,))
            raise pipeline.ASRCancelled("转写被取消")

        with contextlib.ExitStack() as stack:
            for patch in self._common_patches(self._cfg(), vid):
                stack.enter_context(patch)
            stack.enter_context(mock.patch.object(pipeline, "transcribe",
                                                  side_effect=transcribe_cancel))
            with self.assertRaises(pipeline._Canceled):
                pipeline.process(vid)

        self.assertIsNone(db.get(vid))

    def test_deleted_segment_callback_raises_canceled_immediately(self):
        vid, video = self._task()

        def transcribe_delete(audio, asr_cfg, models_dir, on_segment=None, **kwargs):
            with db.conn() as conn:
                conn.execute("DELETE FROM videos WHERE id=?", (vid,))
            on_segment({"start": 0.0, "end": 1.0, "text": "deleted"}, 0)

        with contextlib.ExitStack() as stack:
            for patch in self._common_patches(self._cfg(), vid):
                stack.enter_context(patch)
            stack.enter_context(mock.patch.object(pipeline, "transcribe",
                                                  side_effect=transcribe_delete))
            with self.assertRaises(pipeline._Canceled):
                pipeline.process(vid)

    def test_ocr_cancelled_skips_persistence_and_yields(self):
        vid, video = self._task()
        seen = {}

        def run_ocr_cancel(video, frames_dir, conf, should_stop=None, sampled=None):
            seen["should_stop"] = should_stop
            self.assertTrue(control.pause(vid))
            return {"status": "cancelled",
                    "blocks": [{"start": 0.0, "end": 1.0, "text": "不应落库",
                                "lines": [{"score": 0.9}]}]}

        with contextlib.ExitStack() as stack:
            for patch in self._common_patches(self._cfg(ocr_enabled=True), vid):
                stack.enter_context(patch)
            stack.enter_context(mock.patch.object(
                pipeline, "transcribe",
                return_value={"segments": [{"start": 0.0, "end": 1.0, "text": "hi"}],
                              "backend": "local"}))
            stack.enter_context(mock.patch.object(pipeline.ocr_frames, "run_ocr",
                                                  side_effect=run_ocr_cancel))
            save_ocr = stack.enter_context(mock.patch.object(pipeline.db, "save_ocr"))
            save_entities = stack.enter_context(mock.patch.object(pipeline.db, "save_entities"))
            with self.assertRaises(pipeline._Paused):
                pipeline.process(vid)

        self.assertTrue(callable(seen.get("should_stop")))
        self.assertEqual(db.get(vid)["status"], "paused")
        self.assertIsNone(db.get(vid)["error"])
        save_ocr.assert_not_called()
        save_entities.assert_not_called()

    def test_delete_during_shared_frame_sampling_raises_canceled(self):
        """共享抽帧期间删除任务：必须按删除退出，不得启动 OCR/画面语义或留下结果。"""
        vid, video = self._task()
        frames_started = threading.Event()
        ocr_called = mock.Mock()

        def frames(*args, **kwargs):
            should_stop = kwargs.get("should_stop")
            frames_started.set()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if should_stop and should_stop():
                    raise pipeline.ocr_frames._Cancelled()
                time.sleep(0.01)
            raise AssertionError("共享抽帧未观察到删除")

        with contextlib.ExitStack() as stack:
            for patch in self._common_patches(self._cfg(ocr_enabled=True), vid):
                stack.enter_context(patch)
            stack.enter_context(mock.patch.object(pipeline, "transcribe",
                                                  return_value={"segments": [],
                                                                "backend": "local"}))
            stack.enter_context(mock.patch.object(pipeline.ocr_frames,
                                                  "sample_changed_frames",
                                                  side_effect=frames))
            stack.enter_context(mock.patch.object(pipeline.ocr_frames, "run_ocr", ocr_called))
            stack.enter_context(mock.patch.object(pipeline.vision_understanding,
                                                  "run_vision",
                                                  side_effect=AssertionError("不得启动画面语义")))
            thread = threading.Thread(target=lambda: self._capture(vid))
            thread.start()
            try:
                self.assertTrue(frames_started.wait(10), "共享抽帧未开始")
                with db.conn() as conn:
                    conn.execute("DELETE FROM videos WHERE id=?", (vid,))
            finally:
                thread.join(15)
                self.assertFalse(thread.is_alive(), "删除后流水线未退出")

        self.assertIsInstance(self._errors.get(vid), pipeline._Canceled)
        self.assertIsNone(db.get(vid))
        ocr_called.assert_not_called()

    def _capture(self, vid):
        """在当前测试内运行流水线并把 BaseException 带回主线程。"""
        if not hasattr(self, "_errors"):
            self._errors = {}
        try:
            pipeline.process(vid)
        except BaseException as exc:        # noqa: BLE001 - 需要观察 _Paused/_Canceled
            self._errors[vid] = exc


class DownloadCheckpointForwardingTest(unittest.TestCase):
    """download_generic / download_douyin / extract_audio 把 checkpoint 传入 run。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-fwd-")
        self.addCleanup(self.temp.cleanup)

    def test_download_generic_forwards_checkpoint(self):
        workdir = os.path.join(self.temp.name, "work")
        os.makedirs(workdir, exist_ok=True)
        with open(os.path.join(workdir, "source.mp4"), "wb") as file:
            file.write(b"fake")
        checkpoint = mock.Mock()

        with mock.patch.object(pipeline.metadata, "yt_dlp_exe", return_value="yt-dlp.exe"), \
                mock.patch.object(pipeline, "run",
                                  return_value=_fake_completed(args=["yt-dlp.exe"])) as run_mock:
            result = pipeline.download_generic("https://example.com/v", workdir,
                                               {"download": {"format": "bv*+ba/b"}},
                                               checkpoint=checkpoint)

        self.assertEqual(result, os.path.join(workdir, "source.mp4"))
        self.assertIs(run_mock.call_args.kwargs["checkpoint"], checkpoint)
        self.assertTrue(run_mock.call_args.kwargs["kill_tree"],
                        "yt-dlp 可能拉起 ffmpeg 子进程，取消/超时必须按进程树清理")

    def test_download_douyin_forwards_checkpoint_and_kill_tree(self):
        workdir = os.path.join(self.temp.name, "work")
        os.makedirs(workdir, exist_ok=True)
        checkpoint = mock.Mock()

        with mock.patch.object(pipeline.os.path, "isfile", return_value=True), \
                mock.patch.object(pipeline.os.path, "exists", return_value=False), \
                mock.patch.object(pipeline.os, "remove"), \
                mock.patch.object(pipeline, "run",
                                  return_value=_fake_completed(args=["python"])) as run_mock:
            with self.assertRaises(RuntimeError):
                pipeline.download_douyin("https://www.douyin.com/video/1", workdir,
                                         {"download": {}}, checkpoint=checkpoint)

        kwargs = run_mock.call_args.kwargs
        self.assertIs(kwargs["checkpoint"], checkpoint)
        self.assertTrue(kwargs["kill_tree"])

    def test_extract_audio_forwards_checkpoint(self):
        workdir = os.path.join(self.temp.name, "work")
        os.makedirs(workdir, exist_ok=True)
        video = os.path.join(workdir, "source.mp4")
        with open(video, "wb") as file:
            file.write(b"fake")
        checkpoint = mock.Mock()
        out = os.path.join(workdir, "audio.16k.wav")

        def fake_run(cmd, timeout, checkpoint=None):
            with open(cmd[-1], "wb") as file:
                file.write(b"RIFF" + b"\0" * 4096)
            return _fake_completed(args=cmd)

        with mock.patch.object(pipeline, "run", side_effect=fake_run) as run_mock:
            result = pipeline.extract_audio(video, workdir, checkpoint=checkpoint)

        self.assertEqual(result, out)
        self.assertIs(run_mock.call_args.kwargs["checkpoint"], checkpoint)


class DouyinDownloadIntegrityTest(unittest.TestCase):
    """抖音下载：只消费目标视频的流、退出码非 0 的截断文件必须丢弃、音视频同源。"""

    TARGET = "https://www.douyin.com/video/741234567890"
    OTHER = "https://www.douyin.com/video/749999999999"
    TARGET_VIDEO = "https://v3.douyinvod.com/target-video"
    TARGET_AUDIO = "https://v3.douyinvod.com/target-audio"
    HOME_VIDEO = "https://v3.douyinvod.com/home-video"
    OTHER_VIDEO = "https://v3.douyinvod.com/other-video"
    OTHER_AUDIO = "https://v3.douyinvod.com/other-audio"
    EXTRA_VIDEO = "https://v3.douyinvod.com/extra-video"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-douyin-dl-")
        self.addCleanup(self.temp.cleanup)
        self.base = self.temp.name
        self.workdir = os.path.join(self.base, "work")
        os.makedirs(self.workdir, exist_ok=True)
        os.makedirs(os.path.join(self.base, "tmp"), exist_ok=True)
        with open(os.path.join(self.base, "douyin_grab.py"), "w", encoding="utf-8") as file:
            file.write("# fake grabber\n")
        self.old_base = pipeline.BASE
        pipeline.BASE = self.base
        self.addCleanup(self._restore)
        self.media_json = os.path.join(self.base, "tmp", "media_urls.json")
        self.media = {}
        self.streams = {}
        self.durations = {}
        self.curl_urls = []
        self.ffmpeg_cmds = []
        self.video_src = ""
        self.final_url = self.TARGET
        self.target_video_id = "741234567890"
        self.grab_error = ""

    def _restore(self):
        pipeline.BASE = self.old_base

    def _hits(self, *extra):
        rows = [
            {"url": self.TARGET_VIDEO, "page_url": self.TARGET},
            {"url": self.TARGET_AUDIO, "page_url": self.TARGET},
        ]
        rows.extend(extra)
        return rows

    def _run_fake(self, cmd, timeout, checkpoint=None, **kwargs):
        cmd = list(cmd)
        if cmd[0] == pipeline.PY and len(cmd) > 1 and cmd[1].endswith("douyin_grab.py"):
            with open(self.media_json, "w", encoding="utf-8") as file:
                json.dump({"input": self.TARGET, "final_url": self.final_url,
                           "target_video_id": self.target_video_id,
                           "video_src": self.video_src, "hits": self.hits,
                           "error": self.grab_error},
                          file, ensure_ascii=False)
            return _fake_completed(args=cmd)
        if cmd[0] == "curl":
            dst = cmd[cmd.index("-o") + 1]
            url = cmd[-1]
            self.curl_urls.append(url)
            payload, returncode = self.media[url]
            with open(dst, "wb") as file:
                file.write(payload)
            return _fake_completed(args=cmd, returncode=returncode)
        if cmd[0] == "ffprobe":
            name = os.path.basename(cmd[-1])
            if "-show_streams" in cmd:
                stdout = json.dumps({"streams": self.streams.get(name, [])})
            else:
                stdout = str(self.durations.get(name, 0.0))
            return _fake_completed(args=cmd, stdout=stdout)
        if cmd[0] == "ffmpeg":
            self.ffmpeg_cmds.append(cmd)
            with open(cmd[-1], "wb") as file:
                file.write(b"merged")
            return _fake_completed(args=cmd)
        raise AssertionError(f"unexpected command: {cmd}")

    def _download(self):
        with mock.patch.object(pipeline, "run", side_effect=self._run_fake):
            return pipeline.download_douyin(self.TARGET, self.workdir, {"download": {}})

    def _use_standard_media(self):
        self.media = {
            self.TARGET_VIDEO: (b"V" * 20000, 0),
            self.TARGET_AUDIO: (b"A" * 20000, 0),
        }
        self.streams = {
            "part0.mp4": [{"codec_type": "video"}],
            "part1.mp4": [{"codec_type": "audio"}],
        }
        self.durations = {"part0.mp4": 60.0, "part1.mp4": 60.0}

    def test_only_target_video_streams_are_downloaded(self):
        self.hits = self._hits(
            {"url": self.HOME_VIDEO, "page_url": "https://www.douyin.com/"},
            {"url": self.OTHER_AUDIO, "page_url": self.OTHER},
        )
        self._use_standard_media()
        self.media[self.HOME_VIDEO] = (b"H" * 60000, 0)
        self.media[self.OTHER_AUDIO] = (b"O" * 60000, 0)

        result = self._download()

        self.assertEqual(result, os.path.join(self.workdir, "source.mp4"))
        self.assertEqual(self.curl_urls, [self.TARGET_VIDEO, self.TARGET_AUDIO],
                         "首页/推荐/广告的媒体请求不得进入下载")
        self.assertEqual(len(self.ffmpeg_cmds), 1)
        merge = self.ffmpeg_cmds[0]
        self.assertIn(os.path.join(self.workdir, "part0.mp4"), merge)
        self.assertIn(os.path.join(self.workdir, "part1.mp4"), merge)

    def test_no_target_hits_fails_without_downloading_anything(self):
        self.hits = [{"url": self.HOME_VIDEO, "page_url": "https://www.douyin.com/"}]
        self.media = {self.HOME_VIDEO: (b"H" * 60000, 0)}

        with self.assertRaises(RuntimeError):
            self._download()

        self.assertEqual(self.curl_urls, [])

    def test_nonzero_curl_partial_mp4_is_discarded(self):
        self.hits = self._hits()
        self.media = {
            self.TARGET_VIDEO: (b"V" * 20000, 22),   # 截断：curl 退出码非 0
            self.TARGET_AUDIO: (b"A" * 20000, 0),
        }
        self.streams = {
            "part0.mp4": [{"codec_type": "video"}],
            "part1.mp4": [{"codec_type": "audio"}],
        }
        self.durations = {"part0.mp4": 60.0, "part1.mp4": 60.0}

        with self.assertRaises(RuntimeError):
            self._download()

        self.assertEqual(self.ffmpeg_cmds, [], "截断的视频流不得参与合并")
        self.assertFalse(os.path.exists(os.path.join(self.workdir, "part0.mp4")),
                         "被丢弃的截断文件必须清理")

    def test_audio_from_a_different_video_is_not_merged(self):
        self.hits = self._hits()
        self._use_standard_media()
        self.durations["part1.mp4"] = 30.0      # 时长与目标视频不符：推荐流预取

        with self.assertRaises(RuntimeError):
            self._download()

        self.assertEqual(self.ffmpeg_cmds, [])

    def test_unknown_video_duration_blocks_merge(self):
        self.hits = self._hits()
        self._use_standard_media()
        self.durations["part0.mp4"] = 0.0       # ffprobe 失败

        with self.assertRaises(RuntimeError):
            self._download()

        self.assertEqual(self.ffmpeg_cmds, [], "时长未知时不得放行音视频合并")

    def test_unknown_audio_duration_blocks_merge(self):
        self.hits = self._hits()
        self._use_standard_media()
        self.durations["part1.mp4"] = 0.0       # ffprobe 失败

        with self.assertRaises(RuntimeError):
            self._download()

        self.assertEqual(self.ffmpeg_cmds, [], "时长未知时不得放行音视频合并")

    def _use_two_video_candidates(self):
        self.hits = [
            {"url": self.TARGET_VIDEO, "page_url": self.TARGET},
            {"url": self.EXTRA_VIDEO, "page_url": self.TARGET},
            {"url": self.TARGET_AUDIO, "page_url": self.TARGET},
        ]
        self.media = {
            self.TARGET_VIDEO: (b"V" * 20000, 0),
            self.EXTRA_VIDEO: (b"X" * 90000, 0),
            self.TARGET_AUDIO: (b"A" * 20000, 0),
        }
        self.streams = {
            "part0.mp4": [{"codec_type": "video"}],
            "part1.mp4": [{"codec_type": "video"}],
            "part2.mp4": [{"codec_type": "audio"}],
        }
        self.durations = {"part0.mp4": 60.0, "part1.mp4": 60.0, "part2.mp4": 60.0}

    def test_player_src_selects_video_instead_of_largest_file(self):
        self._use_two_video_candidates()
        self.video_src = self.TARGET_VIDEO

        self._download()

        self.assertEqual(len(self.ffmpeg_cmds), 1)
        merge = self.ffmpeg_cmds[0]
        self.assertIn(os.path.join(self.workdir, "part0.mp4"), merge)
        self.assertNotIn(os.path.join(self.workdir, "part1.mp4"), merge,
                         "页面播放器 src 指向的流才是目标，不能按最大文件挑")

    def test_audio_duration_narrows_ambiguous_video_candidates(self):
        self._use_two_video_candidates()
        self.durations["part0.mp4"] = 30.0
        self.durations["part2.mp4"] = 30.0      # 只有 part0 与音频同源

        self._download()

        self.assertEqual(len(self.ffmpeg_cmds), 1)
        merge = self.ffmpeg_cmds[0]
        self.assertIn(os.path.join(self.workdir, "part0.mp4"), merge)
        self.assertNotIn(os.path.join(self.workdir, "part1.mp4"), merge)

    def test_ambiguous_video_candidates_fail_instead_of_picking_largest(self):
        self._use_two_video_candidates()        # 两条视频流时长相同、无 src 证据

        with self.assertRaises(RuntimeError):
            self._download()

        self.assertEqual(self.ffmpeg_cmds, [], "无法确认目标视频流时不得静默挑最大文件")

    def test_redirect_to_another_work_fails_without_downloading(self):
        self.hits = [
            {"url": self.OTHER_VIDEO, "page_url": self.OTHER},
            {"url": self.OTHER_AUDIO, "page_url": self.OTHER},
        ]
        self.media = {
            self.OTHER_VIDEO: (b"V" * 20000, 0),
            self.OTHER_AUDIO: (b"A" * 20000, 0),
        }
        self.streams = {
            "part0.mp4": [{"codec_type": "video"}],
            "part1.mp4": [{"codec_type": "audio"}],
        }
        self.durations = {"part0.mp4": 60.0, "part1.mp4": 60.0}
        self.final_url = self.OTHER
        self.target_video_id = "749999999999"

        with self.assertRaises(RuntimeError):
            self._download()

        self.assertEqual(self.curl_urls, [], "输入作品被重定向后不得改绑并下载其他作品")

    def test_grabber_error_is_surfaced_without_downloading(self):
        self.hits = []
        self.grab_error = "输入作品 741234567890 被重定向到其他作品 749999999999"

        with self.assertRaises(RuntimeError) as caught:
            self._download()

        self.assertIn("被重定向", str(caught.exception))
        self.assertEqual(self.curl_urls, [])


class DouyinStreamSelectionTest(unittest.TestCase):
    """选流证据：时长容差收紧、静音单视频与唯一自带音轨候选可明确返回。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-streams-")
        self.addCleanup(self.temp.cleanup)

    def _part(self, name, kinds, duration, size=20000):
        path = os.path.join(self.temp.name, name)
        with open(path, "wb") as file:
            file.write(b"x" * size)
        return {"path": path, "url": name, "kinds": set(kinds), "duration": duration}

    def test_fifteen_and_thirteen_seconds_do_not_match(self):
        self.assertFalse(pipeline._durations_match(15.0, 13.0))

    def test_duration_tolerance_is_quarter_second_or_two_percent_smaller(self):
        self.assertTrue(pipeline._durations_match(15.0, 15.2))
        self.assertTrue(pipeline._durations_match(60.0, 59.9))
        self.assertFalse(pipeline._durations_match(60.0, 59.0))

    def test_audio_with_smallest_duration_gap_wins_over_largest_file(self):
        video = self._part("video.mp4", {"video"}, 60.0)
        near = self._part("near.mp4", {"audio"}, 59.95, size=20000)
        far = self._part("far.mp4", {"audio"}, 60.2, size=90000)

        chosen_video, chosen_audio = pipeline._select_douyin_streams([video, near, far])

        self.assertIs(chosen_video, video)
        self.assertIs(chosen_audio, near, "应按与目标视频的时长差选音频，不能按文件体积")

    def test_silent_single_video_is_returned_without_audio(self):
        video = self._part("silent.mp4", {"video"}, 12.0)

        chosen_video, chosen_audio = pipeline._select_douyin_streams([video])

        self.assertIs(chosen_video, video)
        self.assertIsNone(chosen_audio)

    def test_unique_audio_bearing_video_among_candidates_is_returned(self):
        silent = self._part("silent-candidate.mp4", {"video"}, 30.0)
        complete = self._part("complete.mp4", {"video", "audio"}, 30.0)

        chosen_video, chosen_audio = pipeline._select_douyin_streams([silent, complete])

        self.assertIs(chosen_video, complete)
        self.assertIsNone(chosen_audio, "自带音轨的成品不能再拼接其他音频")

    def test_two_audio_bearing_videos_still_fail(self):
        first = self._part("first.mp4", {"video", "audio"}, 30.0)
        second = self._part("second.mp4", {"video", "audio"}, 30.0)

        with self.assertRaises(RuntimeError):
            pipeline._select_douyin_streams([first, second])

    def test_single_video_with_unmatching_audio_still_refuses_merge(self):
        video = self._part("video.mp4", {"video"}, 60.0)
        audio = self._part("other.mp4", {"audio"}, 30.0)

        with self.assertRaises(RuntimeError):
            pipeline._select_douyin_streams([video, audio])


def _ffmpeg_writes(returncode=0, payload=b"RIFF" + b"\0" * 4096, stderr=""):
    """假 ffmpeg：把 payload 写到命令的最后一个参数（输出路径），返回给定退出码。"""
    def fake_run(cmd, timeout, checkpoint=None):
        with open(cmd[-1], "wb") as file:
            file.write(payload)
        return _fake_completed(args=cmd, returncode=returncode, stderr=stderr)
    return fake_run


class ExtractAudioAtomicPublishTest(unittest.TestCase):
    """抽音频必须原子发布成品：失败/取消不留下半截 audio.16k.wav，续跑不复用半截文件。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-audio-")
        self.addCleanup(self.temp.cleanup)
        self.workdir = os.path.join(self.temp.name, "work")
        os.makedirs(self.workdir, exist_ok=True)
        self.video = os.path.join(self.workdir, "source.mp4")
        with open(self.video, "wb") as file:
            file.write(b"fake video")
        self.out = os.path.join(self.workdir, "audio.16k.wav")

    def _wav_files(self):
        return sorted(n for n in os.listdir(self.workdir) if n.lower().endswith(".wav"))

    def test_success_writes_temp_then_atomically_publishes(self):
        payload = b"RIFF" + b"\0" * 8192
        with mock.patch.object(pipeline, "run", side_effect=_ffmpeg_writes(payload=payload)) as run_mock:
            result = pipeline.extract_audio(self.video, self.workdir)

        self.assertEqual(result, self.out)
        ffmpeg_target = run_mock.call_args.args[0][-1]
        self.assertNotEqual(ffmpeg_target, self.out,
                            "ffmpeg 不能直接写 audio.16k.wav，必须写同目录临时 WAV")
        self.assertTrue(ffmpeg_target.lower().endswith(".wav"))
        self.assertEqual(self._wav_files(), ["audio.16k.wav"], "临时 WAV 必须已发布/清理")
        with open(self.out, "rb") as file:
            self.assertEqual(file.read(), payload)

    def test_failed_ffmpeg_does_not_publish_partial_wav(self):
        with mock.patch.object(pipeline, "run",
                               side_effect=_ffmpeg_writes(returncode=1, stderr="boom")):
            with self.assertRaises(RuntimeError):
                pipeline.extract_audio(self.video, self.workdir)

        self.assertFalse(os.path.exists(self.out), "失败时不得发布半截 audio.16k.wav")
        self.assertEqual(self._wav_files(), [], "失败时必须清理临时 WAV")

    def test_cancelled_ffmpeg_does_not_publish_partial_wav(self):
        def fake_run(cmd, timeout, checkpoint=None):
            with open(cmd[-1], "wb") as file:
                file.write(b"RIFF" + b"\0" * 4096)
            raise pipeline._Paused()

        with mock.patch.object(pipeline, "run", side_effect=fake_run):
            with self.assertRaises(pipeline._Paused):
                pipeline.extract_audio(self.video, self.workdir)

        self.assertFalse(os.path.exists(self.out), "取消时不得发布半截 audio.16k.wav")
        self.assertEqual(self._wav_files(), [], "取消时必须清理临时 WAV")

    def test_deleted_task_cancel_does_not_publish_partial_wav(self):
        def fake_run(cmd, timeout, checkpoint=None):
            with open(cmd[-1], "wb") as file:
                file.write(b"RIFF" + b"\0" * 4096)
            raise pipeline._Canceled()

        with mock.patch.object(pipeline, "run", side_effect=fake_run):
            with self.assertRaises(pipeline._Canceled):
                pipeline.extract_audio(self.video, self.workdir)

        self.assertFalse(os.path.exists(self.out))
        self.assertEqual(self._wav_files(), [])

    def test_rerun_after_failure_re_extracts_instead_of_reusing_partial(self):
        calls = []
        payload = b"RIFF" + b"\0" * 16384

        def fake_run(cmd, timeout, checkpoint=None):
            calls.append(cmd[-1])
            if len(calls) == 1:
                with open(cmd[-1], "wb") as file:
                    file.write(b"RIFF" + b"\0" * 4096)   # 半截文件，大小已过旧复用法线
                return _fake_completed(args=cmd, returncode=1, stderr="boom")
            with open(cmd[-1], "wb") as file:
                file.write(payload)
            return _fake_completed(args=cmd)

        with mock.patch.object(pipeline, "run", side_effect=fake_run):
            with self.assertRaises(RuntimeError):
                pipeline.extract_audio(self.video, self.workdir)
            result = pipeline.extract_audio(self.video, self.workdir)

        self.assertEqual(len(calls), 2, "续跑必须重新抽音频，不能复用半截文件")
        self.assertEqual(result, self.out)
        with open(self.out, "rb") as file:
            self.assertEqual(file.read(), payload)

    def test_existing_complete_audio_is_reused_without_running_ffmpeg(self):
        with open(self.out, "wb") as file:
            file.write(b"RIFF" + b"\0" * 4096)
        with mock.patch.object(pipeline, "run") as run_mock:
            result = pipeline.extract_audio(self.video, self.workdir)

        self.assertEqual(result, self.out)
        run_mock.assert_not_called()

    def test_audio_older_than_video_is_not_reused(self):
        """force 重建会换掉视频文件：旧轮次的音频不得配给新视频。"""
        payload = b"RIFF" + b"\xff" * 8192
        with open(self.out, "wb") as file:
            file.write(b"RIFF" + b"old" * 4096)
        os.utime(self.out, (1000, 1000))
        os.utime(self.video, (2000, 2000))

        with mock.patch.object(pipeline, "run",
                               side_effect=_ffmpeg_writes(payload=payload)) as run_mock:
            result = pipeline.extract_audio(self.video, self.workdir)

        run_mock.assert_called_once()
        self.assertEqual(result, self.out)
        with open(self.out, "rb") as file:
            self.assertEqual(file.read(), payload)


class _DownloadFake:
    """假 yt-dlp：按需在 workdir 落盘文件并返回 CompletedProcess。"""

    def __init__(self, files=(), returncode=0, stdout="", stderr=""):
        self.files = files
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    def __call__(self, cmd, timeout, checkpoint=None, **kwargs):
        self.last_kwargs = kwargs
        for name in self.files:
            with open(os.path.join(self._workdir, name), "wb") as file:
                file.write(b"media")
        return _fake_completed(args=cmd, returncode=self.returncode,
                               stdout=self.stdout, stderr=self.stderr)


class DownloadGenericIntegrityTest(unittest.TestCase):
    """下载成品判定：退出码必须为 0、只认真实媒体扩展名、优先 yt-dlp 打印的落盘路径。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-dl-")
        self.addCleanup(self.temp.cleanup)
        self.workdir = os.path.join(self.temp.name, "work")
        os.makedirs(self.workdir, exist_ok=True)
        self.cfg = {"download": {"format": "bv*+ba/b"}}

    def _download(self, fake):
        fake._workdir = self.workdir
        with mock.patch.object(pipeline.metadata, "yt_dlp_exe", return_value="yt-dlp.exe"), \
                mock.patch.object(pipeline, "run", side_effect=fake):
            return pipeline.download_generic("https://example.com/v", self.workdir, self.cfg)

    def test_nonzero_returncode_fails_even_when_files_exist(self):
        fake = _DownloadFake(files=(), returncode=1, stderr="boom")
        with open(os.path.join(self.workdir, "source.mp4"), "wb") as file:
            file.write(b"old")
        with self.assertRaises(RuntimeError):
            self._download(fake)

    def test_nonzero_returncode_never_returns_partial_file(self):
        fake = _DownloadFake(files=(), returncode=1, stderr="boom")
        with open(os.path.join(self.workdir, "source.webm.part"), "wb") as file:
            file.write(b"half")
        with self.assertRaises(RuntimeError):
            self._download(fake)

    def test_part_and_ytdl_are_not_products(self):
        fake = _DownloadFake(files=("source.mp4.part", "source.mp4.ytdl"), returncode=0)
        with self.assertRaises(RuntimeError):
            self._download(fake)

    def test_unknown_extension_is_not_a_product(self):
        fake = _DownloadFake(files=("source.tmp",), returncode=0)
        with self.assertRaises(RuntimeError):
            self._download(fake)

    def test_prefers_printed_after_move_path(self):
        fake = _DownloadFake(files=("source.tmp", "source.webm", "source.mp4"), returncode=0,
                             stdout="\n%s\n" % os.path.join(self.workdir, "source.mp4"))
        result = self._download(fake)
        self.assertEqual(result, os.path.join(self.workdir, "source.mp4"))

    def test_printed_path_is_ignored_when_not_a_real_media_file(self):
        fake = _DownloadFake(files=("source.webm",), returncode=0,
                             stdout=os.path.join(self.workdir, "source.webm.part") + "\n")
        result = self._download(fake)
        self.assertEqual(result, os.path.join(self.workdir, "source.webm"))

    def test_multiple_candidates_without_printed_path_raise_instead_of_guessing(self):
        fake = _DownloadFake(files=("source.mkv", "source.mp4"), returncode=0)
        with self.assertRaises(RuntimeError):
            self._download(fake)

    def test_single_media_candidate_is_used(self):
        fake = _DownloadFake(files=("source.mp4",), returncode=0)
        self.assertEqual(self._download(fake), os.path.join(self.workdir, "source.mp4"))


class _FakeHTTPResponse:
    """urlopen 的最小响应替身：headers 走 dict，body 走 read()。"""

    def __init__(self, headers, body=b"{}"):
        self.headers = headers
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _http_error(status, url):
    return urllib.error.HTTPError(url, status, "error", {},
                                  io.BytesIO(b'{"error":"denied"}'))


class CloudQueryHttpErrorTest(unittest.TestCase):
    """云端查询轮询：永久 4xx 立即失败，瞬时 429/5xx 才允许重试。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-http-")
        self.addCleanup(self.temp.cleanup)
        self.audio = os.path.join(self.temp.name, "audio.wav")
        with open(self.audio, "wb") as file:
            file.write(b"RIFF" + b"\0" * 4096)
        self.query_body = json.dumps(
            {"result": {"utterances": []}, "audio_info": {"duration": 0}})

    def _conf(self):
        return {"api_key": "test-key", "poll_interval": 1, "timeout_sec": 30}

    def _submit_ok(self):
        return _FakeHTTPResponse({"X-Api-Status-Code": asr_backends.OK_CODE})

    def test_permanent_4xx_query_fails_after_exactly_one_query(self):
        urls = []

        def urlopen(req, timeout=None):
            urls.append(req.full_url)
            if req.full_url == asr_backends.SUBMIT_URL:
                return self._submit_ok()
            raise _http_error(401, req.full_url)

        with mock.patch.object(asr_backends.urllib.request, "urlopen",
                               side_effect=urlopen), \
                mock.patch.object(asr_backends.time, "sleep"):
            with self.assertRaises(asr_backends.ASRHTTPError) as caught:
                asr_backends.transcribe_doubao(self.audio, self._conf())

        self.assertEqual(caught.exception.status, 401)
        self.assertFalse(caught.exception.transient)
        self.assertEqual(urls.count(asr_backends.SUBMIT_URL), 1)
        self.assertEqual(urls.count(asr_backends.QUERY_URL), 1,
                         "永久 4xx 不得按轮询间隔反复请求到超时")

    def test_transient_429_query_is_retried_and_does_not_leak_a_permanent_error(self):
        queries = []

        def urlopen(req, timeout=None):
            if req.full_url == asr_backends.SUBMIT_URL:
                return self._submit_ok()
            queries.append(1)
            if len(queries) == 1:
                raise _http_error(429, req.full_url)
            return _FakeHTTPResponse(
                {"X-Api-Status-Code": asr_backends.OK_CODE},
                self.query_body.encode("utf-8"))

        with mock.patch.object(asr_backends.urllib.request, "urlopen",
                               side_effect=urlopen), \
                mock.patch.object(asr_backends.time, "sleep"):
            result = asr_backends.transcribe_doubao(self.audio, self._conf())

        self.assertEqual(len(queries), 2, "429 属于瞬时错误，允许重试一次")
        self.assertEqual(result["backend"], "doubao")
        self.assertEqual(result["segments"], [])


if __name__ == "__main__":
    unittest.main()
