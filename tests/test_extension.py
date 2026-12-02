# -*- coding: utf-8 -*-
import json
import os
import re
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXT = os.path.join(ROOT, "extension")


def read_text(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as file:
        return file.read()


def css_rule(css, selector):
    for selectors, body in re.findall(r"(?m)^([^{}\n]+?)\{([^{}]*)\}", css):
        if selector in [part.strip() for part in selectors.split(",")]:
            return body
    raise AssertionError("缺少样式规则 %s" % selector)


def web_token(css, name):
    match = re.search(re.escape(name) + r"\s*:\s*([^;}]+)", css)
    if not match:
        raise AssertionError("主系统缺少设计令牌 %s" % name)
    return match.group(1).strip()


class ExtensionContractTest(unittest.TestCase):
    def test_manifest_is_scoped_mv3_without_auto_submission(self):
        with open(os.path.join(EXT, "manifest.json"), encoding="utf-8") as file:
            manifest = json.load(file)
        self.assertEqual(manifest["manifest_version"], 3)
        self.assertIn("service_worker", manifest["background"])
        self.assertEqual(manifest["action"]["default_popup"], "popup.html")
        self.assertTrue(set(manifest["permissions"]) <= {"tabs", "storage"})
        self.assertNotIn("alarms", manifest["permissions"])
        self.assertNotIn("notifications", manifest["permissions"])
        self.assertEqual(manifest["icons"], BrandIconContractTest.ICONS)
        self.assertEqual(manifest["action"]["default_icon"], BrandIconContractTest.ICONS)
        matches = manifest["content_scripts"][0]["matches"]
        host_permissions = manifest["host_permissions"]
        expected_sites = {
            "https://*.bilibili.com/*",
            "https://*.douyin.com/*",
            "https://*.youtube.com/*",
            "https://*.b23.tv/*",
            "https://*.bili2233.cn/*",
            "https://youtu.be/*",
            "https://*.youtube-nocookie.com/*",
            "https://*.iesdouyin.com/*",
        }
        self.assertEqual(set(matches), expected_sites)
        self.assertEqual(set(host_permissions) - {"http://127.0.0.1:8000/*"}, expected_sites)
        self.assertTrue(all(pattern.startswith("https://") for pattern in host_permissions
                            if "127.0.0.1" not in pattern))
        self.assertTrue(all("*://*" not in pattern for pattern in host_permissions))

    def test_popup_reuses_shared_presets_instead_of_own_copy(self):
        popup_html = read_text("extension", "popup.html")
        popup = read_text("extension", "popup.js")
        self.assertLess(popup_html.index('<script src="presets.js"></script>'),
                        popup_html.index('<script src="popup.js"></script>'))
        self.assertIn('id="preset"', popup_html)
        self.assertIn('id="custom"', popup_html)
        self.assertIn("VideoPresets", popup)
        self.assertIn("自定义", popup)
        self.assertNotIn("const VideoPresets", popup)

    def test_popup_never_keeps_an_independent_preset(self):
        popup = read_text("extension", "popup.js")
        self.assertNotIn("persistPreset", popup)
        self.assertNotIn("stored.preset", popup)
        self.assertNotIn("chrome.storage.local.set({preset", popup)
        self.assertIn('STORAGE_KEYS = ["currentTaskId"]', popup)

    def test_popup_reads_and_writes_global_settings_through_the_worker(self):
        popup = read_text("extension", "popup.js")
        worker = read_text("extension", "service-worker.js")
        for text in ("GET_SETTINGS", "PUT_SETTINGS"):
            self.assertIn(text, popup)
            self.assertIn(text, worker)
        self.assertIn("task_preset", popup)
        self.assertIn("/api/settings", worker)
        self.assertIn('method !== "GET"', worker)

    def test_site_normalization_uses_only_site_and_video_identity(self):
        script = r'''
const assert = require('node:assert/strict');
const sites = require('./extension/sites.js');
assert.equal(sites.canonicalize('https://www.bilibili.com/video/BV1xx411c7mD/?spm_id_from=333&p=2'), 'https://www.bilibili.com/video/BV1xx411c7mD?p=2');
assert.equal(sites.canonicalize('https://www.bilibili.com/video/BV1xx411c7mD?bvid=BV1xx411c7mD&avid=170001&id=7&v=xyz&p=2&t=9'), 'https://www.bilibili.com/video/BV1xx411c7mD?p=2&t=9');
assert.equal(sites.canonicalize('https://www.bilibili.com/video/av170001?p=3&share_source=copy'), 'https://www.bilibili.com/video/av170001?p=3');
assert.equal(sites.canonicalize('https://www.bilibili.com/video/BV1xx411c7mD?p=&t=42&v='), 'https://www.bilibili.com/video/BV1xx411c7mD?t=42');
assert.equal(sites.canonicalize('https://www.bilibili.com/list/watchlater?bvid=BV1xx411c7mD&p=3'), 'https://www.bilibili.com/video/BV1xx411c7mD?p=3');
assert.equal(sites.canonicalize('https://search.bilibili.com/all?keyword=BV1xx411c7mD&page=2'), '');
assert.equal(sites.canonicalize('https://www.bilibili.com/search?keyword=BV1xx411c7mD'), '');
assert.equal(sites.canonicalize('https://www.bilibili.com/search?bvid=BV1xx411c7mD'), '');
assert.equal(sites.canonicalize('https://v.douyin.com/iRNBho6/?utm_source=copy'), 'https://v.douyin.com/iRNBho6');
assert.equal(sites.canonicalize('https://www.douyin.com/jingxuan?modal_id=7345678901234567890'), 'https://www.douyin.com/video/7345678901234567890');
assert.equal(sites.canonicalize('https://www.youtube.com/shorts/abc123?feature=share'), 'https://www.youtube.com/watch?v=abc123');
assert.equal(sites.canonicalize('https://www.douyin.com/video/1234567890?previous_page=app_code_link'), 'https://www.douyin.com/video/1234567890');
assert.equal(sites.canonicalize('https://example.com/watch?v=abc'), '');
'''
        subprocess.run(["node", "-e", script], cwd=ROOT, check=True)

    def test_extension_scripts_use_persistent_auth_and_manual_submit(self):
        with open(os.path.join(EXT, "service-worker.js"), encoding="utf-8") as file:
            worker = file.read()
        with open(os.path.join(EXT, "popup.js"), encoding="utf-8") as file:
            popup = file.read()
        with open(os.path.join(EXT, "popup.html"), encoding="utf-8") as file:
            popup_html = file.read()
        self.assertIn("chrome.storage.local.get", worker)
        self.assertIn("AbortController", worker)
        self.assertIn("return true", worker)
        self.assertIn("SUBMIT_VIDEO", worker)
        self.assertIn("REPROCESS_VIDEO", worker)
        self.assertNotIn("setInterval", worker)
        self.assertNotIn("onUpdated", worker)
        self.assertIn("onConnect", worker)
        self.assertIn("keepalive", worker)
        self.assertNotIn("visionConfirmed", popup)
        self.assertNotIn("confirm(", popup)
        self.assertIn("chrome.runtime.connect", popup)
        self.assertIn("disconnect", popup)
        self.assertIn("chrome.storage.local.set", popup)
        self.assertIn("currentTaskId", popup)
        self.assertIn('id="visionConsent"', popup_html)
        self.assertIn('id="process"', popup_html)
        self.assertIn('id="openConsole"', popup_html)
        self.assertIn("?vid=", popup)
        self.assertNotIn("onchange=", popup_html)
        self.assertNotIn("onchange=", popup)

    def test_popup_bounds_page_probe_and_explains_settings_loading(self):
        popup = read_text("extension", "popup.js")
        popup_html = read_text("extension", "popup.html")
        self.assertIn("TAB_TIMEOUT_MS = 3000", popup)
        self.assertIn("正在读取全局处理设置…", popup)
        self.assertIn("MISSING_SCRIPT_TEXT", popup)
        self.assertIn("Promise.all(", popup)
        self.assertIn("init().catch(", popup)
        self.assertIn('id="retrySettings"', popup_html)
        self.assertIn("重试读取设置", popup_html)
        self.assertIn('"#retrySettings"', popup)
        self.assertIn("onDisconnect", popup)

    def test_popup_only_auto_retries_idempotent_messages(self):
        popup = read_text("extension", "popup.js")
        self.assertIn('AUTO_RETRY_TYPES = new Set(["GET_SETTINGS", "SUBMIT_VIDEO"])', popup)
        self.assertIn("pendingSubmissions", popup)
        for retried in ("SUBMIT_VIDEO", "GET_SETTINGS"):
            self.assertIn(retried, popup)
        worker = read_text("extension", "service-worker.js")
        self.assertIn("PAIR", worker)
        self.assertIn("REPROCESS_VIDEO", worker)

    def test_main_settings_can_generate_one_time_pairing_token(self):
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as file:
            html = file.read()
        with open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8") as file:
            js = file.read()
        self.assertIn('id="setExtensionToken"', html)
        self.assertIn("/api/settings/extension-token", js)
        self.assertIn('$("#extensionPairCode").value', js)
        self.assertNotIn("extension_token:$", js)


class ExtensionNamingContractTest(unittest.TestCase):
    """扩展面向用户的文案使用确认后的统一名称。

    local/doubao、asr/ocr/visual/ent、vision_enabled 等内部标识不在断言内。
    """

    def setUp(self):
        self.manifest = json.loads(read_text("extension", "manifest.json"))
        self.html = read_text("extension", "popup.html")
        self.popup = read_text("extension", "popup.js")
        self.worker = read_text("extension", "service-worker.js")
        self.css = read_text("extension", "popup.css")
        self.all_text = "\n".join(
            read_text("extension", name)
            for name in ("manifest.json", "popup.html", "popup.js", "service-worker.js",
                         "sites.js", "content.js", "presets.js", "popup.css")
        )

    def test_manifest_name_is_the_plugin_name(self):
        self.assertEqual(self.manifest["name"], "视频信息提取台插件")

    def test_popup_uses_approved_module_and_plugin_names(self):
        self.assertIn("<title>视频信息提取台插件</title>", self.html)
        title = re.search(r"<h1[^>]*>(.*?)</h1>", self.html, re.S)
        self.assertIsNotNone(title, "弹窗缺少 h1")
        self.assertIn("视频信息提取台插件", re.sub(r"<[^>]+>", "", title.group(1)))
        for text in ("字幕转写", "画面文字转写", "画面语义转写", "说话人分离"):
            self.assertIn(text, self.html)
        for stale in ("语音转写", "画面文字<", "视觉增强", "全量画面文字"):
            self.assertNotIn(stale, self.html)

    def test_cloud_cost_hint_uses_visual_semantic_transcription_name(self):
        self.assertIn("画面语义转写会上传抽帧，并产生云端费用。", self.html)
        self.assertIn("画面语义转写会把视频抽帧上传到所配置的云端模型，并产生费用。", self.popup)

    def test_vision_consent_names_this_run_and_the_saved_global_default(self):
        self.assertIn("本次处理方式将保存为全局默认设置", self.html)
        self.assertIn("本次处理方式将保存为全局默认设置", self.popup)

    def test_console_pairing_and_reprocess_wording_is_normalized(self):
        self.assertIn(">打开视频信息提取台</button>", self.html)
        self.assertIn("<summary>插件配对</summary>", self.html)
        self.assertIn("按新配置重新处理", self.html)
        self.assertIn("可按新配置重新处理", self.popup)
        self.assertIn("已开始重新处理任务", self.popup)
        self.assertIn("请打开视频信息提取台查看进度", self.popup)
        self.assertIn("请确认视频信息提取台已启动", self.worker)
        for stale in ("打开控制台", "获取配对码", "本机配对", "重跑", "控制台"):
            self.assertNotIn(stale, self.all_text)

    def test_timeout_layers_are_named_by_their_source(self):
        self.assertIn("本机服务响应超时（40 秒）", self.worker)
        self.assertIn("MESSAGE_TIMEOUT_MS = 45000", self.popup)
        self.assertIn("插件后台响应超时（${Math.round(timeoutMs / 1000)} 秒）", self.popup)
        self.assertNotIn("请求超时（40 秒）", self.worker)
        self.assertNotIn("请求超时（", self.popup)

    def test_background_badge_updates_never_block_replies(self):
        self.assertIn("function setBadge", self.worker)
        self.assertNotIn("await chrome.action.setBadgeText", self.worker)
        self.assertNotIn("await chrome.action.setBadgeText", self.popup)

    def test_extension_errors_are_worded_as_plugin_errors(self):
        self.assertIn("插件未配对或配对已失效，请重新配对", self.worker)
        self.assertNotIn("扩展", self.all_text)
        self.assertIn("可关闭插件，本机继续处理", self.popup)

    def test_summary_and_unsupported_page_hint_use_normalized_names(self):
        self.assertIn('"字幕转写"', self.popup)
        self.assertIn('"画面文字转写"', self.popup)
        self.assertIn('"画面语义转写"', self.popup)
        self.assertIn("未选择处理项", self.popup)
        for stale in ("全量画面文字", "未选择处理模块", "视觉增强", '"转写"'):
            self.assertNotIn(stale, self.popup)
        support_hint = "当前页面不是支持的视频详情页（支持 B站 / 抖音 / YouTube）"
        self.assertIn("支持 B站 / 抖音 / YouTube", self.html)
        self.assertIn(support_hint, self.popup)


class BrandIconContractTest(unittest.TestCase):
    """品牌图标：SVG 是唯一构图来源，插件交付真实 16/32/48/128 PNG。"""

    ICONS = {"16": "icons/brand-16.png", "32": "icons/brand-32.png",
             "48": "icons/brand-48.png", "128": "icons/brand-128.png"}

    def setUp(self):
        self.manifest = json.loads(read_text("extension", "manifest.json"))
        self.html = read_text("extension", "popup.html")
        self.css = read_text("extension", "popup.css")

    def test_manifest_icons_and_action_icon_point_at_real_pngs(self):
        self.assertEqual(self.manifest["icons"], self.ICONS)
        self.assertEqual(self.manifest["action"]["default_icon"], self.ICONS)
        from PIL import Image
        for size, rel in self.ICONS.items():
            with self.subTest(size=size):
                path = os.path.join(EXT, rel)
                self.assertTrue(os.path.isfile(path), "清单引用了不存在的图标 %s" % rel)
                with Image.open(path) as image:
                    self.assertEqual(image.size, (int(size), int(size)))
                    self.assertEqual(image.mode, "RGBA")

    def test_png_pixels_are_the_blue_badge_with_white_glyph(self):
        from PIL import Image
        for size, rel in self.ICONS.items():
            with self.subTest(size=size):
                with Image.open(os.path.join(EXT, rel)) as image:
                    img = image.convert("RGBA")
                w, h = img.size
                self.assertLess(img.getpixel((0, 0))[3], 64, "圆角外应为透明")
                top = img.getpixel((w // 2, 0))
                self.assertGreater(top[3], 200, "徽章顶边应不透明")
                self.assertGreater(top[2], top[0] + 40, "徽章底色应为蓝色")
                pixels = list(img.get_flattened_data())
                white = sum(1 for r, g, b, a in pixels
                            if r > 240 and g > 240 and b > 240 and a > 200)
                blue = sum(1 for r, g, b, a in pixels
                           if b > 150 and b > r + 40 and a > 200)
                self.assertGreater(white, len(pixels) * 0.02, "缺少白色播放三角与字幕线")
                self.assertGreater(blue, len(pixels) * 0.2, "蓝色徽章面积不足")
                self.assertGreater(img.getpixel((w // 2, int(h * 0.33)))[3], 200,
                                   "播放三角应在徽章上半部")

    def test_popup_title_shows_the_same_32px_mark(self):
        title = re.search(r"<h1[^>]*>(.*?)</h1>", self.html, re.S)
        self.assertIsNotNone(title, "弹窗缺少 h1")
        inner = title.group(1)
        self.assertRegex(inner, r'<img[^>]*src="icons/brand-32\.png"[^>]*alt=""')
        self.assertIn('width="32"', inner)
        self.assertIn('height="32"', inner)
        self.assertNotIn("style=", inner)
        self.assertIn("视频信息提取台插件", re.sub(r"<[^>]+>", "", inner))

    def test_popup_title_and_icon_never_overflow_the_360px_popup(self):
        title = css_rule(self.css, "h1")
        self.assertIn("display:flex", title)
        self.assertIn("align-items:center", title)
        self.assertIn("min-width:0", title)
        self.assertNotIn("nowrap", title)
        mark = css_rule(self.css, ".brand-mark")
        self.assertIn("width:32px", mark)
        self.assertIn("height:32px", mark)
        self.assertIn("flex:none", mark)
        text = css_rule(self.css, "h1 span")
        self.assertIn("min-width:0", text)
        self.assertIn("overflow-wrap:anywhere", text)

    def test_gitignore_reincludes_only_brand_icon_pngs(self):
        with open(os.path.join(ROOT, ".gitignore"), encoding="utf-8") as file:
            lines = [line.strip() for line in file]
        self.assertIn("*.png", lines)
        self.assertIn("!extension/icons/*.png", lines)
        self.assertLess(lines.index("*.png"), lines.index("!extension/icons/*.png"),
                        "白名单必须排在 *.png 之后才会生效")


class PopupVisualContractTest(unittest.TestCase):
    """弹窗与控制台共用同一套浅色设计令牌、控件状态与 360px 布局约束。

    这些是样式表/标记层面的静态契约，不是浏览器像素验收。
    """

    SHARED_TOKENS = (
        "radius", "radius-lg", "s1", "s2", "s3", "s4", "s5",
        "fs-aux", "fs-small", "fs-body", "fs-title", "ease",
        "bg", "surface", "surface-2", "line", "text", "text-2", "text-3",
        "accent", "accent-weak", "accent-deep",
        "ok", "warn", "err", "ctrl-h", "ctrl-r",
    )

    def setUp(self):
        self.css = read_text("extension", "popup.css")
        self.html = read_text("extension", "popup.html")
        self.web_css = read_text("web", "app.css")

    def test_design_tokens_match_the_console_stylesheet(self):
        self.assertIn("color-scheme:light", self.css)
        for name in self.SHARED_TOKENS:
            token = "--" + name
            with self.subTest(token=token):
                self.assertEqual(web_token(self.css, token), web_token(self.web_css, token))

    def test_typography_matches_the_console_body_font_stack(self):
        console_font = re.search(r"(?<![\w-])body\{[^}]*font:([^;]+);", self.web_css).group(1).strip()
        popup_body = css_rule(self.css, "body")
        self.assertIn("font:" + console_font, popup_body)
        self.assertIn("--fs-body:14px", self.css)

    def test_popup_is_360px_wide_and_never_overflows_horizontally(self):
        body = css_rule(self.css, "body")
        self.assertIn("width:360px", body)
        self.assertIn("padding:var(--s4)", body)
        self.assertIn("overflow-x:hidden", body)
        self.assertIn("*{box-sizing:border-box}", self.css)
        fixed_widths = {int(value) for value in re.findall(r"(?<![-a-z])width\s*:\s*(\d+)px", self.css)}
        self.assertEqual({value for value in fixed_widths if value > 328}, {360},
                         "弹窗内不得出现超出 328px 内容宽度的固定宽度")
        fixed_mins = {int(value) for value in re.findall(r"(?<![-a-z])min-width\s*:\s*(\d+)px", self.css)}
        self.assertEqual({value for value in fixed_mins if value > 328}, set(),
                         "弹窗内不得出现超出 328px 内容宽度的最小宽度")
        self.assertIn("grid-template-columns:repeat(2,minmax(0,1fr))", css_rule(self.css, ".custom"))
        self.assertIn("width:100%", css_rule(self.css, "select"))
        self.assertIn("min-width:0", css_rule(self.css, "#pairToken"))

    def test_status_is_a_non_flow_toast_that_wraps_without_squeezing_layout(self):
        status = css_rule(self.css, ".status")
        self.assertIn("position:fixed", status)
        self.assertIn("overflow-wrap:anywhere", status)
        self.assertIn("white-space:normal", status)
        self.assertNotIn("min-height", status)
        self.assertNotIn("ellipsis", status)
        self.assertNotIn("nowrap", status)
        self.assertIn(".status:empty{display:none}", self.css)
        self.assertIn(".custom[hidden]{display:none}", self.css)
        self.assertIn(".cloud[hidden]{display:none}", self.css)
        self.assertIn("button[hidden]{display:none}", self.css)

    def test_cards_and_pairing_area_use_stable_shared_spacing(self):
        card = css_rule(self.css, ".card")
        self.assertIn("background:var(--surface)", card)
        self.assertIn("border:1px solid var(--line)", card)
        self.assertIn("border-radius:var(--radius)", card)
        self.assertIn("padding:var(--s3)", card)
        pairing = css_rule(self.css, ".pairing")
        self.assertIn("border-radius:var(--radius)", pairing)
        self.assertIn("padding:var(--s3)", pairing)
        self.assertIn("summary::-webkit-details-marker{display:none}", self.css)
        self.assertIn("list-style:none", css_rule(self.css, "summary"))
        self.assertIn("width:100%", css_rule(self.css, "button"))

    def test_control_states_follow_console_hover_focus_and_disabled_rules(self):
        self.assertIn(":focus-visible{outline:2px solid var(--accent)", self.css)
        disabled = css_rule(self.css, "button:disabled")
        self.assertIn("opacity:.45", disabled)
        self.assertIn("cursor:not-allowed", disabled)
        self.assertRegex(self.css, r"\.primary\{[^}]*border:1px solid var\(--accent\)[^}]*background:var\(--accent\)")
        self.assertRegex(self.css, r"\.primary:hover[^{]*\{[^}]*background:var\(--accent-deep\)")
        self.assertRegex(self.css, r"\.secondary:hover[^{]*\{[^}]*border-color:var\(--accent\)")
        select_focus = css_rule(self.css, "select:focus")
        self.assertIn("border-color:var(--accent)", select_focus)
        self.assertIn("box-shadow:0 0 0 3px var(--accent-weak)", select_focus)
        self.assertIn("accent-color:var(--accent)", css_rule(self.css, ".custom input"))

    def test_markup_groups_content_into_cards_without_inline_styles(self):
        self.assertIn('class="card head"', self.html)
        self.assertIn('<section class="card">', self.html)
        self.assertIn('<details id="pairing" class="pairing card">', self.html)
        self.assertIn('class="actions"', self.html)
        self.assertIn('class="pairing-actions"', self.html)
        self.assertIn('class="field-label" for="preset"', self.html)
        self.assertIn('class="field-label" for="pairToken"', self.html)
        self.assertNotIn("style=", self.html)
        self.assertNotIn("onchange=", self.html)
        for control in ("preset", "asr", "ocr", "vision", "diarization", "visionConsent",
                        "process", "reprocess", "retrySettings", "status", "openConsole",
                        "pairToken", "pair", "openConsolePair", "summary", "custom", "cloud",
                        "video"):
            self.assertIn('id="%s"' % control, self.html)

    def test_retry_settings_button_is_a_visible_recovery_action(self):
        retry = css_rule(self.css, ".retry")
        self.assertIn("var(--err)", retry)
        self.assertIn("button[hidden]{display:none}", self.css)
        self.assertIn('id="retrySettings"', self.html)
        self.assertIn("重试读取设置", self.html)

    def test_vision_consent_is_an_inline_checkbox_with_shared_styles(self):
        self.assertIn('id="visionConsent"', self.html)
        self.assertIn('type="checkbox"', self.html)
        consent = css_rule(self.css, ".consent")
        self.assertIn("display:flex", consent)
        self.assertIn("var(--fs-small)", consent)
        self.assertIn("accent-color:var(--accent)", css_rule(self.css, ".consent input"))


if __name__ == "__main__":
    unittest.main()
