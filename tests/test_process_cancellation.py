# -*- coding: utf-8 -*-
"""流水线子进程取消与超时回归：Popen 轮询、terminate→wait→kill、进程树清理、
ASR/OCR 取消转义成语义正确的暂停/删除，取消不落 failed、OCR 取消不落孤儿结果。

全部离线：subprocess 用假 Popen 替代，不启动真实浏览器/ffmpeg/模型/网络。
"""
import contextlib
import os
import subprocess
import sys
import tempfile
import unittest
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
            mock.patch.object(pipeline, "probe_duration", return_value=60.0),
            mock.patch.object(pipeline.metadata, "cover_from_video", return_value=None),
            mock.patch.object(pipeline, "extract_audio",
                              return_value=os.path.join(self.temp.name, "work", vid, "audio.wav")),
            mock.patch.object(pipeline.asr_config, "resolve", return_value={"backend": "local"}),
        ]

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

        def run_ocr_cancel(video, frames_dir, conf, should_stop=None):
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

        with mock.patch.object(pipeline, "run",
                               return_value=_fake_completed(args=["ffmpeg"])) as run_mock:
            result = pipeline.extract_audio(video, workdir, checkpoint=checkpoint)

        self.assertEqual(result, os.path.join(workdir, "audio.16k.wav"))
        self.assertIs(run_mock.call_args.kwargs["checkpoint"], checkpoint)


if __name__ == "__main__":
    unittest.main()
