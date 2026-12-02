# -*- coding: utf-8 -*-
import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import db
import ocr_frames
import vision_understanding


class VisionUnderstandingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-vision-")
        self.addCleanup(self.temp.cleanup)
        self.frames = []
        for idx, ts in enumerate((0.0, 5.0, 80.0), 1):
            path = os.path.join(self.temp.name, f"f_{idx:05d}.jpg")
            with open(path, "wb") as file:
                file.write(b"jpeg" + bytes([idx]))
            self.frames.append((idx, ts, path))
        self.sampled = (self.frames, 5.0, 90.0)
        self.conf = {"api_base": "https://vision.example.com/v1", "api_key": "test-key",
                     "model": "qwen3.8-omni-flash", "batch_size": 2,
                     "max_retries": 1, "timeout_sec": 30}

    def test_visual_observations_use_local_frame_timestamps(self):
        payload = json.dumps({"observations": [
            {"frame": "f_00001.jpg", "text": "架构图包含客户端与服务端", "verbatim": "客户端"},
            {"frame": "f_00002.jpg", "text": "点击运行后显示结果", "verbatim": "运行"},
            {"frame": "f_00003.jpg", "text": "结尾给出性能对比", "verbatim": "性能"},
        ]}, ensure_ascii=False)
        with mock.patch.object(vision_understanding, "_post", return_value=payload) as post:
            result = vision_understanding.run_vision(self.sampled, self.conf)
        self.assertEqual(result["status"], "ok")
        self.assertEqual([b["start"] for b in result["blocks"]], [0.0, 5.0, 80.0])
        self.assertEqual([b["frame"] for b in result["blocks"]],
                         ["f_00001.jpg", "f_00002.jpg", "f_00003.jpg"])
        self.assertTrue(all(b["model"] == "qwen3.8-omni-flash" for b in result["blocks"]))
        self.assertEqual(post.call_count, 2)

    def test_visual_failure_retries_once_and_returns_failed(self):
        with mock.patch.object(vision_understanding, "_post",
                               side_effect=TimeoutError("timeout")) as post:
            result = vision_understanding.run_vision(
                (self.frames[:1], 5.0, 10.0), self.conf)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["blocks"], [])
        self.assertIn("timeout", result["error"])

    def test_partial_batch_failure_preserves_other_visual_evidence(self):
        payload = json.dumps({"observations": [
            {"frame": "f_00003.jpg", "text": "结尾结论", "verbatim": "结论"}
        ]}, ensure_ascii=False)
        with mock.patch.object(vision_understanding, "_post",
                               side_effect=[TimeoutError("timeout"), TimeoutError("timeout"), payload]):
            result = vision_understanding.run_vision(self.sampled, self.conf)
        self.assertEqual(result["status"], "partial")
        self.assertEqual([b["start"] for b in result["blocks"]], [80.0])

    def test_cancel_before_visual_call_returns_cancelled(self):
        with mock.patch.object(vision_understanding, "_post") as post:
            result = vision_understanding.run_vision(
                self.sampled, self.conf, should_stop=lambda: True)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(result["blocks"], [])
        post.assert_not_called()


class VisionRedirectSafetyTest(unittest.TestCase):
    """画面语义请求只允许同源重定向，绝不把 Authorization 带到其他主机/端口。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-vision-redirect-")
        self.addCleanup(self.temp.cleanup)
        self.frame = os.path.join(self.temp.name, "f_00001.jpg")
        with open(self.frame, "wb") as file:
            file.write(b"jpeg")

    def _serve(self, handler):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1], server

    @staticmethod
    def _read_body(handler):
        length = int(handler.headers.get("Content-Length") or 0)
        if length:
            handler.rfile.read(length)

    @staticmethod
    def _reply(handler, body):
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    def test_cross_origin_redirect_is_refused_without_leaking_authorization(self):
        second_hits = []

        class SecondHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                second_hits.append({key.lower(): value
                                    for key, value in self.headers.items()})
                VisionRedirectSafetyTest._reply(self, json.dumps({
                    "choices": [{"message": {"content": "{\"observations\": []}"}}]
                }).encode("utf-8"))

        second_port, _ = self._serve(SecondHandler)
        first_headers = []

        class FirstHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                VisionRedirectSafetyTest._read_body(self)
                first_headers.append({key.lower(): value
                                      for key, value in self.headers.items()})
                self.send_response(302)
                self.send_header(
                    "Location", f"http://127.0.0.1:{second_port}/moved")
                self.send_header("Content-Length", "0")
                self.end_headers()

        first_port, _ = self._serve(FirstHandler)
        conf = {"api_base": f"http://127.0.0.1:{first_port}/v1",
                "api_key": "test-key", "model": "qwen3.8-omni-flash",
                "timeout_sec": 5}

        with self.assertRaises(Exception) as caught:
            vision_understanding._post(conf, [(1, 0.0, self.frame)])

        self.assertEqual(caught.exception.__class__.__name__, "RedirectRefused")
        self.assertEqual(second_hits, [])
        self.assertEqual(first_headers[0].get("authorization"), "Bearer test-key")

    def test_same_origin_redirect_succeeds_and_keeps_authorization(self):
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                VisionRedirectSafetyTest._read_body(self)
                self.send_response(302)
                self.send_header("Location", "/moved")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                seen.append({key.lower(): value
                             for key, value in self.headers.items()})
                VisionRedirectSafetyTest._reply(self, json.dumps({
                    "choices": [{"message": {"content": "{\"observations\": []}"}}]
                }).encode("utf-8"))

        port, _ = self._serve(Handler)
        conf = {"api_base": f"http://127.0.0.1:{port}/v1",
                "api_key": "test-key", "model": "qwen3.8-omni-flash",
                "timeout_sec": 5}

        content = vision_understanding._post(conf, [(1, 0.0, self.frame)])

        self.assertEqual(json.loads(content), {"observations": []})
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].get("authorization"), "Bearer test-key")


class SharedFramesTest(unittest.TestCase):
    def test_compat_sampler_keeps_every_sampled_frame(self):
        frames = [(i, float(i), f"f_{i}.jpg") for i in range(5)]
        with mock.patch.object(ocr_frames, "sample_frames",
                               return_value=(frames, 1.0, 5.0)) as sample:
            kept, interval, duration = ocr_frames.sample_changed_frames(
                "source.mp4", "frames")
        sample.assert_called_once()
        self.assertEqual(kept, frames)
        self.assertEqual((interval, duration), (1.0, 5.0))

    def test_ocr_accepts_shared_sample_without_extracting_again(self):
        frames = [(1, 0.0, "f_00001.jpg")]
        engine = mock.MagicMock()
        engine.return_value = ([], None)
        module = type(sys)("rapidocr_onnxruntime")
        module.RapidOCR = lambda **kwargs: engine
        with mock.patch.dict(sys.modules, {"rapidocr_onnxruntime": module}), \
                mock.patch.object(ocr_frames, "sample_frames") as sample:
            result = ocr_frames.run_ocr(
                "source.mp4", "frames", {"max_workers": 1},
                sampled=(frames, 5.0, 10.0))
        self.assertEqual(result["status"], "ok")
        sample.assert_not_called()


class VisualStorageTest(unittest.TestCase):
    def test_visual_blocks_round_trip_in_timeline(self):
        with tempfile.TemporaryDirectory(prefix="video-asr-visual-db-") as temp:
            old_path = db.DB_PATH
            self.addCleanup(setattr, db, "DB_PATH", old_path)
            db.DB_PATH = os.path.join(temp, "app.db")
            db.init()
            vid = db.create_video("local://visual", "local")
            db.save_visual(vid, [{"start": 80.0, "end": 85.0, "text": "结尾结论",
                                  "verbatim": "结论", "frame": "f_00003.jpg", "model": "test"}])
            visual = db.get_timeline(vid)["visual"]
            self.assertEqual(visual[0]["text"], "结尾结论")
            self.assertEqual(visual[0]["start"], 80.0)
            self.assertIn("visual_blocks", db.RESULT_TABLES)


if __name__ == "__main__":
    unittest.main()
