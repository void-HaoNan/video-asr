# -*- coding: utf-8 -*-
import io
import json
import logging
import os
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import asr_backends
import db
import main


class SettingsDraftTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-settings-draft-")
        self.addCleanup(self.temp.cleanup)
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "app.db")
        self.addCleanup(setattr, db, "DB_PATH", self.old_path)
        db.init()

    def test_new_install_default_model_matches_deepseek_preset(self):
        self.assertEqual(db.get_settings()["model"], "deepseek-v4-pro")

    def test_summary_test_uses_draft_without_persisting(self):
        db.save_settings({"model": "saved-model"})
        values = {"provider": "openai", "model": "draft-model",
                  "api_base": "https://api.example.com/v1"}
        with mock.patch.object(main.llm_summary, "_call_llm",
                               return_value=("可用", "draft-model", "openai")) as call:
            result = main.test_settings(main.SettingsReq(values=values))
        self.assertTrue(result["ok"])
        self.assertEqual(call.call_args.kwargs["config"], values)
        self.assertEqual(db.get_setting("model"), "saved-model")

    def test_asr_test_uses_draft_without_persisting(self):
        values = {"asr_backend": "doubao", "asr_doubao_key": "draft-key",
                  "asr_doubao_boosting_id": "draft-table", "asr_doubao_correct_id": ""}
        with mock.patch.object(main.pipeline, "load_config", return_value={"asr": {}}), \
                mock.patch.object(asr_backends, "doubao_submit_probe") as probe:
            result = main.test_asr(main.SettingsReq(values=values))
        self.assertTrue(result["ok"], result)
        self.assertEqual(probe.call_args.args[1]["api_key"], "draft-key")
        self.assertFalse(db.has_setting("asr_doubao_key"))

    def test_asr_test_uses_environment_key_like_real_execution(self):
        values = {"asr_backend": "doubao"}
        with mock.patch.dict(os.environ, {"DOUBAO_API_KEY": "env-doubao-key"}), \
                mock.patch.object(main.pipeline, "load_config", return_value={"asr": {}}), \
                mock.patch.object(asr_backends, "doubao_submit_probe") as probe:
            result = main.test_asr(main.SettingsReq(values=values))
        self.assertTrue(result["ok"], result)
        self.assertEqual(probe.call_args.args[1]["api_key"], "env-doubao-key")
        self.assertFalse(db.has_setting("asr_doubao_key"))

    def test_asr_test_empty_or_masked_draft_uses_saved_key(self):
        db.save_settings({"asr_doubao_key": "saved-doubao-key"})
        for draft in ("", "saved-***-key"):
            with self.subTest(draft=draft), \
                    mock.patch.dict(os.environ, {"DOUBAO_API_KEY": ""}), \
                    mock.patch.object(main.pipeline, "load_config", return_value={"asr": {}}), \
                    mock.patch.object(asr_backends, "doubao_submit_probe") as probe:
                result = main.test_asr(main.SettingsReq(values={"asr_doubao_key": draft}))
                self.assertTrue(result["ok"], result)
                self.assertEqual(probe.call_args.args[1]["api_key"], "saved-doubao-key")

    def test_asr_test_clear_draft_ignores_saved_key(self):
        db.save_settings({"asr_doubao_key": "saved-doubao-key"})
        with mock.patch.dict(os.environ, {"DOUBAO_API_KEY": ""}), \
                mock.patch.object(main.pipeline, "load_config", return_value={"asr": {}}), \
                mock.patch.object(asr_backends, "doubao_submit_probe") as probe:
            result = main.test_asr(main.SettingsReq(values={"asr_doubao_key": "__CLEAR__"}))
        self.assertFalse(result["ok"])
        self.assertIn("未配置", result["error"])
        probe.assert_not_called()
        self.assertEqual(db.get_setting("asr_doubao_key"), "saved-doubao-key")

    def test_asr_test_clear_draft_falls_back_to_environment_key(self):
        db.save_settings({"asr_doubao_key": "saved-doubao-key"})
        with mock.patch.dict(os.environ, {"DOUBAO_API_KEY": "env-doubao-key"}), \
                mock.patch.object(main.pipeline, "load_config", return_value={"asr": {}}), \
                mock.patch.object(asr_backends, "doubao_submit_probe") as probe:
            result = main.test_asr(main.SettingsReq(values={"asr_doubao_key": "__CLEAR__"}))
        self.assertTrue(result["ok"], result)
        self.assertEqual(probe.call_args.args[1]["api_key"], "env-doubao-key")

    def test_summary_test_secret_draft_matches_save_semantics(self):
        db.save_settings({"api_key": "saved-summary-key"})
        resolved = []

        def fake_call(messages, timeout=None, json_mode=True, config=None):
            resolved.append(main.llm_summary._resolve_config(config)[1])
            return "可用", "m", "p"

        cases = (
            ({"api_key": ""}, "saved-summary-key"),
            ({"api_key": "saved-***-key"}, "saved-summary-key"),
            ({"api_key": "__CLEAR__"}, ""),
        )
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}), \
                mock.patch.object(main.llm_summary, "_call_llm", side_effect=fake_call):
            for draft, expected in cases:
                with self.subTest(draft=draft):
                    result = main.test_settings(main.SettingsReq(values=draft))
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(resolved[-1], expected)
        self.assertEqual(db.get_setting("api_key"), "saved-summary-key")

    def test_vision_test_secret_draft_matches_save_semantics(self):
        db.save_settings({"vision_api_base": "https://vision.example.com/v1",
                          "vision_api_key": "saved-vision-key"})
        resolved = []

        def fake_test(conf):
            resolved.append(main.vision_understanding._api_key(conf))
            return "OK", "vision-model"

        cases = (
            ({"vision_api_key": ""}, "", "saved-vision-key"),
            ({"vision_api_key": "saved-***-key"}, "", "saved-vision-key"),
            ({"vision_api_key": "__CLEAR__"}, "", ""),
            ({"vision_api_key": "__CLEAR__"}, "env-vision-key", "env-vision-key"),
        )
        with mock.patch.object(main.vision_understanding, "test_connection",
                               side_effect=fake_test):
            for draft, env_key, expected in cases:
                with self.subTest(draft=draft, env_key=env_key), \
                        mock.patch.dict(os.environ, {"VISION_API_KEY": env_key}):
                    result = main.test_vision(main.SettingsReq(values=draft))
                    self.assertTrue(result["ok"], result)
                    self.assertEqual(resolved[-1], expected)
        self.assertEqual(db.get_setting("vision_api_key"), "saved-vision-key")

    def test_vision_test_uses_draft_without_persisting(self):
        values = {"vision_api_base": "https://vision.example.com/v1",
                  "vision_model": "vision-draft", "vision_api_key": "draft-key"}
        with mock.patch.object(main.vision_understanding, "test_connection",
                               return_value=("OK", "vision-draft")) as test:
            result = main.test_vision(main.SettingsReq(values=values))
        self.assertTrue(result["ok"], result)
        self.assertEqual(test.call_args.args[0]["api_key"], "draft-key")
        self.assertFalse(db.has_setting("vision_api_key"))

    def test_task_preset_draft_is_validated_without_persisting(self):
        values = {"task_preset": "full"}
        with mock.patch.object(main.llm_summary, "_call_llm",
                               return_value=("可用", "draft-model", "openai")):
            result = main.test_settings(main.SettingsReq(values=values))
        self.assertTrue(result["ok"], result)
        self.assertFalse(db.has_setting("task_preset"))

    def test_invalid_task_preset_draft_is_rejected(self):
        result = main.test_settings(main.SettingsReq(values={"task_preset": "bogus"}))
        self.assertFalse(result["ok"])
        self.assertFalse(db.has_setting("task_preset"))


class _FakeModelsResponse:
    def __init__(self, payload):
        if isinstance(payload, bytes):
            self.body = payload
        else:
            self.body = json.dumps(payload).encode("utf-8")
        self.headers = {}

    def read(self, amount=-1):
        if amount is None or amount < 0:
            return self.body
        return self.body[:amount]

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class ProviderPresetTest(unittest.TestCase):
    def test_presets_cover_domestic_providers_and_openai_compatible(self):
        import providers
        presets = providers.get_presets()
        required = {"deepseek", "kimi", "zhipu", "bailian", "siliconflow",
                    "minimax", "volcengine", "qianfan", "stepfun", "spark", "openai"}
        self.assertLessEqual(required, {p["key"] for p in presets})
        self.assertEqual(len({p["key"] for p in presets}), len(presets))

    def test_every_preset_has_non_sensitive_editable_model_defaults(self):
        import providers
        for preset in providers.get_presets():
            with self.subTest(provider=preset["key"]):
                self.assertTrue(preset["name"])
                self.assertTrue(preset["api_base"].startswith("https://"))
                self.assertTrue(preset["default_model"])
                self.assertTrue(preset["editable"])
                self.assertTrue(preset["model_editable"])
                self.assertNotIn("api_key", preset)

    def test_deepseek_and_kimi_default_models(self):
        import providers
        presets = {p["key"]: p for p in providers.get_presets()}
        self.assertEqual(presets["deepseek"]["default_model"], "deepseek-v4-pro")
        self.assertEqual(presets["kimi"]["default_model"], "kimi-k3.1-pro")

    def test_provider_endpoint_returns_a_copy_of_presets(self):
        result = main.list_providers()
        self.assertIn("providers", result)
        result["providers"][0]["name"] = "被篡改"
        import providers
        self.assertNotEqual(providers.get_presets()[0]["name"], "被篡改")


class ModelsEndpointTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="video-asr-models-")
        self.addCleanup(self.temp.cleanup)
        self.old_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp.name, "app.db")
        self.addCleanup(setattr, db, "DB_PATH", self.old_path)
        db.init()

    def _call(self, values, response=None, side_effect=None):
        with mock.patch.object(main.urllib.request, "urlopen",
                               return_value=response, side_effect=side_effect) as urlopen:
            result = main.list_models(main.SettingsReq(values=values))
        return result, urlopen

    def test_models_uses_draft_base_and_key_and_returns_sorted_unique(self):
        response = _FakeModelsResponse(
            {"data": [{"id": "b"}, {"id": "a"}, {"id": "a"}, {"id": "c"}]})
        result, urlopen = self._call(
            {"api_base": "https://api.example.com/v1", "api_key": "sk-draft"}, response)

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["models"], ["a", "b", "c"])
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.example.com/v1/models")
        self.assertEqual(request.get_header("Authorization"), "Bearer sk-draft")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 20)

    def test_models_accepts_chat_completions_base(self):
        for base in ("https://api.example.com/v1/chat/completions",
                     "https://api.example.com/v1/chat/completions/",
                     "https://api.example.com/v1/"):
            with self.subTest(base=base):
                result, urlopen = self._call(
                    {"api_base": base, "api_key": "sk-draft"},
                    _FakeModelsResponse({"data": []}))
                self.assertTrue(result["ok"], result)
                self.assertEqual(urlopen.call_args.args[0].full_url,
                                 "https://api.example.com/v1/models")

    def test_models_falls_back_to_saved_base_and_masked_key(self):
        db.save_settings({"api_base": "https://saved.example.com/v1",
                          "api_key": "sk-saved-secret"})
        result, urlopen = self._call(
            {"api_base": "", "api_key": "sk-abc***3456"},
            _FakeModelsResponse({"data": [{"id": "saved-model"}]}))

        self.assertTrue(result["ok"], result)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://saved.example.com/v1/models")
        self.assertEqual(request.get_header("Authorization"), "Bearer sk-saved-secret")

    def test_models_falls_back_to_environment_key(self):
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-env"}):
            result, urlopen = self._call(
                {"api_base": "https://api.example.com/v1", "api_key": ""},
                _FakeModelsResponse({"data": [{"id": "env-model"}]}))

        self.assertTrue(result["ok"], result)
        self.assertEqual(urlopen.call_args.args[0].get_header("Authorization"),
                         "Bearer sk-env")

    def test_models_clear_draft_does_not_fall_back_to_saved_key(self):
        db.save_settings({"api_base": "https://saved.example.com/v1",
                          "api_key": "sk-saved-secret"})
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}):
            result, urlopen = self._call({"api_key": "__CLEAR__"})

        self.assertFalse(result["ok"])
        self.assertIn("未配置", result["error"])
        urlopen.assert_not_called()
        self.assertEqual(db.get_setting("api_key"), "sk-saved-secret")

    def test_models_clear_draft_falls_back_to_environment_key(self):
        db.save_settings({"api_base": "https://saved.example.com/v1",
                          "api_key": "sk-saved-secret"})
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-env"}):
            result, urlopen = self._call(
                {"api_key": "__CLEAR__"},
                _FakeModelsResponse({"data": [{"id": "env-model"}]}))

        self.assertTrue(result["ok"], result)
        self.assertEqual(urlopen.call_args.args[0].get_header("Authorization"),
                         "Bearer sk-env")

    def test_models_dedupes_sorts_and_caps_at_500(self):
        data = [{"id": f"m{i:03d}"} for i in range(600)]
        data.extend([{"id": "m000"}, {"id": "m001"}, {"id": ""}, {"id": 1}])
        result, _ = self._call(
            {"api_base": "https://api.example.com/v1", "api_key": "sk-draft"},
            _FakeModelsResponse({"data": data}))

        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["models"]), main.MODELS_MAX_COUNT)
        self.assertEqual(result["models"], sorted(result["models"]))
        self.assertEqual(result["models"][0], "m000")

    def test_models_rejects_oversized_response(self):
        body = b"x" * (main.MODELS_MAX_BYTES + 1)
        result, _ = self._call(
            {"api_base": "https://api.example.com/v1", "api_key": "sk-draft"},
            _FakeModelsResponse(body))

        self.assertFalse(result["ok"])
        self.assertIn("过大", result["error"])

    def test_models_timeout_returns_friendly_reason(self):
        result, _ = self._call(
            {"api_base": "https://api.example.com/v1", "api_key": "sk-draft"},
            side_effect=TimeoutError("timed out"))

        self.assertFalse(result["ok"])
        self.assertIn("超时", result["error"])

    def test_models_http_auth_error_returns_friendly_reason(self):
        error = urllib.error.HTTPError(
            "https://api.example.com/v1/models", 401, "Unauthorized",
            {}, io.BytesIO(b'{"error":"invalid_api_key"}'))
        result, _ = self._call(
            {"api_base": "https://api.example.com/v1", "api_key": "sk-bad"},
            side_effect=error)

        self.assertFalse(result["ok"])
        self.assertIn("Key", result["error"])

    def test_models_invalid_json_returns_friendly_reason(self):
        result, _ = self._call(
            {"api_base": "https://api.example.com/v1", "api_key": "sk-draft"},
            _FakeModelsResponse(b"not json"))

        self.assertFalse(result["ok"])
        self.assertIn("格式", result["error"])

    def test_models_invalid_base_is_rejected_without_network(self):
        result, urlopen = self._call(
            {"api_base": "http://evil.example.com/v1", "api_key": "sk-draft"})

        self.assertFalse(result["ok"])
        self.assertIn("api_base", result["error"])
        urlopen.assert_not_called()

    def test_models_missing_key_never_calls_network(self):
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}):
            result, urlopen = self._call(
                {"api_base": "https://api.example.com/v1", "api_key": ""})

        self.assertFalse(result["ok"])
        self.assertIn("未配置 API Key", result["error"])
        urlopen.assert_not_called()

    def test_models_does_not_persist_settings(self):
        db.save_settings({"api_base": "https://saved.example.com/v1",
                          "api_key": "sk-saved-secret", "model": "saved-model"})
        before = db.get_settings()
        self._call({"api_base": "https://draft.example.com/v1", "api_key": "sk-draft"},
                   _FakeModelsResponse({"data": [{"id": "draft-model"}]}))

        after = db.get_settings()
        self.assertEqual(after["api_base"], before["api_base"])
        self.assertEqual(after["model"], "saved-model")
        self.assertEqual(db.get_setting("api_key"), "sk-saved-secret")

    def test_models_never_logs_the_api_key(self):
        records = []
        handler = logging.Handler()
        handler.emit = records.append
        root = logging.getLogger()
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)
        try:
            self._call({"api_base": "https://api.example.com/v1",
                        "api_key": "sk-never-log-this"},
                       _FakeModelsResponse({"data": [{"id": "m"}]}))
        finally:
            root.removeHandler(handler)
        self.assertFalse(any("sk-never-log-this" in str(record.msg) for record in records))


if __name__ == "__main__":
    unittest.main()
