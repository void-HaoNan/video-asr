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

import vision_understanding


class _FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self, *args):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class VisionBudgetTestBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-vision-budget-")
        self.addCleanup(self.temp.cleanup)
        self._frame_seq = 0

    def frames(self, count, interval=5.0):
        out = []
        for _ in range(count):
            self._frame_seq += 1
            path = os.path.join(self.temp.name, f"f_{self._frame_seq:05d}.jpg")
            with open(path, "wb") as file:
                file.write(b"jpeg" + bytes([self._frame_seq % 251]))
            out.append((self._frame_seq, (self._frame_seq - 1) * interval, path))
        return out

    def conf(self, **extra):
        conf = {"api_base": "https://vision.example.com/v1", "api_key": "test-key",
                "model": "qwen3.8-omni-flash"}
        conf.update(extra)
        return conf

    @staticmethod
    def sent_frames(post):
        names = []
        for call in post.call_args_list:
            names.extend(os.path.basename(path) for _, _, path in call.args[1])
        return names


class VisionSafeDefaultTest(VisionBudgetTestBase):
    def test_missing_api_base_is_skipped_without_network_or_retry(self):
        sampled = (self.frames(3), 5.0, 15.0)
        with mock.patch.object(vision_understanding, "_post") as post:
            result = vision_understanding.run_vision(
                sampled, self.conf(api_base="", max_retries=2))
        post.assert_not_called()
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["blocks"], [])
        self.assertIn("地址", result["error"])

    def test_missing_api_key_is_skipped_without_network_or_retry(self):
        sampled = (self.frames(3), 5.0, 15.0)
        with mock.patch.dict(os.environ, {"VISION_API_KEY": ""}), \
                mock.patch.object(vision_understanding, "_post") as post:
            result = vision_understanding.run_vision(
                sampled, self.conf(api_key="", max_retries=2))
        post.assert_not_called()
        self.assertEqual(result["status"], "skipped")
        self.assertIn("密钥", result["error"])

    def test_config_error_during_call_is_not_retried(self):
        sampled = (self.frames(2), 5.0, 10.0)
        with mock.patch.object(
                vision_understanding, "_post",
                side_effect=vision_understanding.VisionConfigError("未配置视觉模型 API 密钥")) as post:
            result = vision_understanding.run_vision(
                sampled, self.conf(max_retries=2, batch_size=2))
        self.assertEqual(post.call_count, 1)
        self.assertEqual(result["status"], "skipped")
        self.assertIn("密钥", result["error"])

    def test_test_connection_rejects_plain_text_reply(self):
        with mock.patch.object(vision_understanding, "_post", return_value="OK"):
            with self.assertRaises(ValueError):
                vision_understanding.test_connection(self.conf())

    def test_test_connection_accepts_structured_observations(self):
        reply = {"observations": []}
        with mock.patch.object(
                vision_understanding, "_post",
                return_value=json.dumps(reply, ensure_ascii=False)) as post:
            text, model = vision_understanding.test_connection(self.conf())
        post.assert_called_once()
        self.assertEqual(model, "qwen3.8-omni-flash")
        self.assertIsInstance(text, str)
        self.assertTrue(text.strip())

    def test_test_connection_missing_config_does_not_call_network(self):
        with mock.patch.object(vision_understanding, "_post") as post:
            with self.assertRaises(vision_understanding.VisionConfigError):
                vision_understanding.test_connection(self.conf(api_base=""))
        post.assert_not_called()


class VisionFrameBudgetTest(VisionBudgetTestBase):
    def test_frame_budget_keeps_first_last_and_spreads_evenly(self):
        frames = self.frames(60)
        payload = json.dumps({"observations": []})
        with mock.patch.object(vision_understanding, "_post", return_value=payload) as post:
            result = vision_understanding.run_vision(
                (frames, 5.0, 300.0),
                self.conf(max_frames=8, batch_size=4, max_batches=2))
        names = self.sent_frames(post)
        ids = [int(name[2:7]) for name in names]
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(names), 8)
        self.assertEqual(ids[0], frames[0][0])
        self.assertEqual(ids[-1], frames[-1][0])
        gaps = [b - a for a, b in zip(ids, ids[1:])]
        self.assertGreaterEqual(min(gaps), 7)
        self.assertLessEqual(max(gaps), 10)
        self.assertTrue(any(frames[20][0] <= i <= frames[40][0] for i in ids))

    def test_batch_cap_limits_request_count(self):
        frames = self.frames(60)
        payload = json.dumps({"observations": []})
        with mock.patch.object(vision_understanding, "_post", return_value=payload) as post:
            vision_understanding.run_vision(
                (frames, 5.0, 300.0),
                self.conf(max_frames=100, batch_size=5, max_batches=3))
        self.assertEqual(post.call_count, 3)
        self.assertEqual(len(self.sent_frames(post)), 15)
        for call in post.call_args_list:
            self.assertLessEqual(len(call.args[1]), 5)

    def test_absent_budget_keys_fall_back_to_safe_defaults(self):
        frames = self.frames(400)
        payload = json.dumps({"observations": []})
        with mock.patch.object(vision_understanding, "_post", return_value=payload) as post:
            result = vision_understanding.run_vision((frames, 5.0, 2000.0), self.conf())
        self.assertLessEqual(post.call_count, 4)
        names = self.sent_frames(post)
        self.assertLessEqual(len(names), 24)
        self.assertEqual(names[0], os.path.basename(frames[0][2]))
        self.assertEqual(names[-1], os.path.basename(frames[-1][2]))
        self.assertEqual(result["frames"], len(names))

    def test_budget_helper_keeps_endpoints(self):
        frames = self.frames(10)
        kept = vision_understanding._budget_frames(frames, 3)
        self.assertEqual(len(kept), 3)
        self.assertEqual(kept[0], frames[0])
        self.assertEqual(kept[-1], frames[-1])


class VisionPayloadTest(VisionBudgetTestBase):
    def _post_with_fake_api(self, conf):
        frames = self.frames(1)
        response = _FakeResponse({"choices": [{"message": {"content": "{\"observations\": []}"}}]})
        with mock.patch.object(vision_understanding.urllib.request, "urlopen",
                               return_value=response) as urlopen:
            vision_understanding._post(conf, frames)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        return request, json.loads(request.data.decode("utf-8"))

    def test_payload_sets_default_max_tokens(self):
        _, payload = self._post_with_fake_api(self.conf())
        self.assertEqual(payload["max_tokens"], 1200)
        self.assertEqual(payload["model"], "qwen3.8-omni-flash")
        self.assertEqual(payload["response_format"], {"type": "json_object"})

    def test_payload_respects_configured_max_tokens(self):
        _, payload = self._post_with_fake_api(self.conf(max_tokens=256))
        self.assertEqual(payload["max_tokens"], 256)

    def test_payload_rejects_absurd_max_tokens(self):
        _, payload = self._post_with_fake_api(self.conf(max_tokens=10 ** 9))
        self.assertEqual(payload["max_tokens"], 4096)


class VisionExampleConfigTest(unittest.TestCase):
    def test_example_config_keeps_vision_off_with_safe_budget(self):
        with open(os.path.join(ROOT, "config.example.json"), encoding="utf-8") as file:
            vision = json.load(file)["vision"]
        self.assertFalse(vision["enabled"])
        self.assertEqual(vision["api_base"], "")
        self.assertLessEqual(vision["max_frames"], 48)
        self.assertLessEqual(vision["max_batches"], 8)
        self.assertGreaterEqual(vision["max_tokens"], 128)


if __name__ == "__main__":
    unittest.main()
