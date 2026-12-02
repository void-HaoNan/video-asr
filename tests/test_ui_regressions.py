# -*- coding: utf-8 -*-
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(ROOT, "web", "app.js"), encoding="utf-8") as file:
    JS = file.read()
with open(os.path.join(ROOT, "web", "app.css"), encoding="utf-8") as file:
    CSS = file.read()
with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as file:
    HTML = file.read()
with open(os.path.join(ROOT, "app", "pipeline.py"), encoding="utf-8") as file:
    PIPELINE = file.read()


class ElapsedDisplayTest(unittest.TestCase):
    def test_elapsed_is_computed_without_ellipsis_and_survives_pause(self):
        start = JS.index("const elapsedChip")
        block = JS[start:JS.index("let elapsedTimer", start)]
        self.assertNotIn("⏱ …", block)
        self.assertIn('paused', block)
        self.assertIn('awaiting_confirm', block)
        self.assertIn("fmtElapsed(Date.now()-st)", block)
        self.assertIn("1000-(Date.now()%1000)", JS)
        self.assertRegex(JS, r"let listSeq\s*=\s*0")
        self.assertNotIn("setInterval(()=>{if(current&&data)loadList();},4000)", JS)


class DiarizationSwitchContractTest(unittest.TestCase):
    def test_switch_exists_and_is_loaded_and_saved(self):
        self.assertIn('id="taskDiarization"', HTML)
        self.assertNotIn('id="setDiarization"', HTML)
        self.assertIn('diarization_enabled:!!s.diarization_enabled', JS)
        self.assertIn('diarization_enabled:$("#taskDiarization").checked', JS)


class TranscriptLayoutContractTest(unittest.TestCase):
    def test_video_and_transcript_are_independently_resizable_cards(self):
        self.assertIn('class="center center-stack"', HTML)
        self.assertIn('class="panel video-card glass-panel"', HTML)
        self.assertIn('class="panel transcript-card glass-panel"', HTML)
        self.assertIn('id="stackSplit"', HTML)
        self.assertRegex(CSS, r"\.center-stack\{[^}]*grid-template-rows:minmax\(160px,var\(--h-video,1\.3fr\)\) 10px minmax\(360px,1fr\)")
        self.assertRegex(CSS, r"\.player-wrap\{[^}]*flex:1;min-height:0")
        self.assertRegex(CSS, r"video\{position:absolute;inset:0;[^}]*height:100%")
        self.assertRegex(CSS, r"#pane\{[^}]*min-height:0")
        self.assertNotRegex(CSS, r"#pane\{[^}]*min-height:360px",
                            "#pane 不得再以 360px 最小高度撑出卡片底边")

    def test_tags_have_symmetric_vertical_spacing(self):
        self.assertIn("padding:var(--s2) var(--s4)", CSS)
        self.assertIn("overflow-y:auto", CSS)

    def test_active_subtitle_centers_only_during_normal_follow_playback(self):
        start = JS.index('function centerActiveSubtitle()')
        block = JS[start:JS.index("function switchTab", start)]
        self.assertIn("el.dataset.i", block)
        self.assertIn("searchActive", block)
        self.assertIn("pane.scrollTo", block)
        self.assertIn("followEnabled", block)
        self.assertIn("player.paused", block)
        self.assertIn("player.seeking", block)
        self.assertIn("followSuppressedUntil", block)
        self.assertNotIn("scrollIntoView", block)
        self.assertIn("pane.clientHeight", block, "居中必须使用实际滚动视口高度")
        self.assertIn("rowRect.height", block, "居中必须使用真实行高")
        self.assertIn("syncPaneBuffers", block, "居中前需同步首/末段滚动缓冲")
        self.assertIn("pane-buffer", JS)
        self.assertIn('addEventListener("seeking"', JS)
        self.assertIn('addEventListener("seeked"', JS)
        self.assertIn('$("#followCurrent")', JS)

    def test_transcript_scrolls_inside_card_without_clipped_last_rows(self):
        self.assertRegex(CSS, r"\.speaker-bar\{[^}]*flex-shrink:0")
        self.assertRegex(CSS, r"#pane\{[^}]*min-height:0")
        self.assertRegex(CSS, r"#pane\{[^}]*overflow-x:hidden")
        self.assertRegex(CSS, r"\.scroll\{[^}]*overflow-y:auto")
        self.assertRegex(CSS, r"\.row\{[^}]*grid-template-columns:52px minmax\(0,1fr\)")
        self.assertRegex(CSS, r"\.txt\{[^}]*overflow-wrap:anywhere")
        self.assertIn(".pane-buffer", CSS)
        # 不允许用 max-height 裁掉纵向内容；滚动由 pane 自身承担
        self.assertNotRegex(CSS, r"#pane\{[^}]*max-height")
        self.assertNotRegex(CSS, r"#pane\{[^}]*overflow-y:hidden")


class StageTextContractTest(unittest.TestCase):
    def test_local_and_cloud_labels_are_concise_and_fixed_position(self):
        self.assertIn("本地字幕转写中", PIPELINE)
        self.assertIn("云端字幕转写中", PIPELINE)
        self.assertRegex(CSS, r"#stage\{[^}]*height:36px")
        self.assertRegex(CSS, r"#stageText\{[^}]*white-space:nowrap")


class JobStageTimingDisplayContractTest(unittest.TestCase):
    def test_task_row_stage_area_uses_short_labels_and_wraps_safely(self):
        self.assertIn("function jobStageTimings(", JS)
        for text in ("本地字幕转写", "云端字幕转写", "画面文字转写", "画面语义转写", "说话人分离"):
            self.assertIn(text, JS)
        self.assertNotIn("stageTimingSummary", JS)
        self.assertRegex(CSS, r"\.job-stages\{[^}]*flex-wrap:wrap")
        self.assertRegex(CSS, r"\.job-stages\{[^}]*min-width:0")
        self.assertRegex(CSS, r"\.job-stage\{[^}]*overflow-wrap:anywhere")
        self.assertRegex(CSS, r"\.job-stages:empty\{display:none\}")

    def test_task_row_durations_use_minutes_and_seconds_not_bare_s(self):
        self.assertIn("function fmtDurationSeconds(", JS)
        self.assertIn("分", JS)
        self.assertIn("秒", JS)
        start = JS.index("function jobStageTimings(")
        block = JS[start:JS.index("const jobStageHtml", start)]
        self.assertIn("fmtDurationSeconds(", block)
        self.assertNotIn('+"s"', block)
        self.assertNotIn(".toFixed(1)+'s'", block)

    def test_settings_engine_options_use_customer_facing_labels(self):
        self.assertIn('<option value="local">本地字幕转写</option>', HTML)
        self.assertIn('<option value="doubao">云端字幕转写</option>', HTML)
        self.assertNotIn("本地 faster-whisper", HTML)
        self.assertNotIn("豆包云 ASR", HTML)

    def test_stage_text_line_keeps_only_status_stage_and_error(self):
        start = JS.index('$("#stageText").textContent=`${STATUS[v.status]')
        line = JS[start:JS.index("\n", start)]
        self.assertNotIn("v.backend", line)
        self.assertNotIn("elapsedChip", line)
        self.assertNotIn("stageTimingSummary", line)
        self.assertNotIn('$("#stageText").title', JS)


class PlatformAndSettingsContractTest(unittest.TestCase):
    def test_dynamic_platform_and_status_filters(self):
        for token in ('id="taskSearch"', 'id="platformFilter"', 'id="statusFilter"'):
            self.assertIn(token, HTML)
        self.assertIn("new Set", JS)
        self.assertIn("taskPlatform", JS)
        self.assertIn("taskStatus", JS)

    def test_reprocess_has_distinct_circular_arrow(self):
        self.assertIn('id="i-refresh"', HTML)
        self.assertIn('href="#i-refresh"', JS)
        self.assertNotIn('data-act="reprocess" data-id="${v.id}"\n          title="重新识别（可换引擎）" aria-label="重新识别">\n          <svg class="ico"><use href="#i-play"/>', JS)

    def test_settings_sections_and_model_test_buttons(self):
        for title in ("处理方式", "基础设置", "AI 总结模型", "字幕转写引擎", "画面转写模型", "主题外观"):
            self.assertIn(title, HTML)
        self.assertLess(HTML.index("处理方式"), HTML.index("AI 总结模型"))
        ai = HTML.index("AI 总结模型")
        asr = HTML.index("字幕转写引擎")
        self.assertLess(ai, HTML.index('id="setTest"'))
        self.assertLess(HTML.index('id="setTest"'), asr)
        self.assertLess(asr, HTML.index('id="setAsrTest"'))
        self.assertIn("hint-icon", HTML)
        self.assertIn("width:100%", CSS)

    def test_video_player_uses_neutral_letterbox_without_cropping(self):
        self.assertRegex(CSS, r"\.player-wrap\{[^}]*background:var\(--surface-2\)")
        self.assertIn("object-fit:contain", CSS)


class SettingsConditionalContractTest(unittest.TestCase):
    def test_cloud_settings_are_hidden_unless_doubao_is_selected(self):
        self.assertIn('<div id="asrCloudBox" hidden>', HTML)
        start = JS.index("function updateAsrCloudBox()")
        block = JS[start:JS.index('$("#setAsrBackend").addEventListener', start)]
        self.assertIn('box.hidden=$("#setAsrBackend").value!=="doubao"', block)
        self.assertNotIn('classList.toggle("muted"', block)
        self.assertRegex(CSS, r"#asrCloudBox\[hidden\]\{display:none")

    def test_ocr_model_info_uses_a_single_row(self):
        self.assertRegex(CSS, r"\.settings \.card\.model-info\{flex-direction:row")

    def test_field_label_hints_expand_toward_the_panel_interior(self):
        self.assertRegex(
            CSS, r"\.settings \.field-label \.hint-icon::after\{left:0;right:auto\}")

    def test_vision_status_and_visual_evidence_have_a_frontend_consumer(self):
        self.assertIn("case 'vision_status'", JS)
        self.assertIn("function onVisionStatus", JS)
        self.assertIn("data.visual", JS)

    def test_vision_has_draft_test_and_asr_advanced_is_removed(self):
        self.assertIn('id="setVisionTest"', HTML)
        self.assertIn("/api/settings/test-vision", JS)
        self.assertNotIn("高级选项", HTML)
        self.assertNotIn("setAsrBoosting", HTML)
        self.assertNotIn("setAsrBoosting", JS)
        self.assertNotIn("setAsrCorrect", JS)

    def test_vision_extra_selection_hint_is_removed_without_reshuffling_actions(self):
        self.assertNotIn("仅处理用户明确选择", HTML, "视觉模型卡片不应再重复说明选择性执行")
        box = HTML.index('id="visionBox"')
        test_btn = HTML.index('id="setVisionTest"')
        self.assertNotIn("hintline", HTML[box:test_btn], "测试按钮前不应残留多余说明行")
        self.assertLess(HTML.index('id="setVisionKeyClear"'), test_btn)

    def test_vision_settings_are_hidden_until_enabled(self):
        self.assertIn('id="taskVision"', HTML)
        self.assertIn('id="visionBox" hidden', HTML)
        for element_id in ("setVisionBase", "setVisionModel", "setVisionKey"):
            self.assertIn(f'id="{element_id}"', HTML)
        start = JS.index("function updateVisionBox()")
        block = JS[start:JS.index('$("#taskVision").addEventListener', start)]
        self.assertIn('box.hidden=!$("#taskVision").checked', block)
        self.assertIn('vision_enabled:!!s.vision_enabled', JS)
        self.assertIn('vision_enabled:$("#taskVision").checked', JS)
        self.assertRegex(CSS, r"#visionBox\[hidden\]\{display:none")


class SpeakerTabsContractTest(unittest.TestCase):
    def test_speaker_views_use_horizontal_tabs_and_one_segment_source(self):
        self.assertIn('id="speakerTabs"', HTML)
        self.assertIn("完整字幕", JS)
        self.assertIn("speakerFilter", JS)
        self.assertIn("renderSpeakerTabs", JS)
        self.assertRegex(CSS, r"\.speaker-tabs\{[^}]*overflow-x:auto")
        self.assertRegex(CSS, r"\.speaker-tabs\{[^}]*white-space:nowrap")

    def test_speaker_tabs_use_roving_tabindex_and_arrow_keys(self):
        self.assertIn('aria-controls="pane"', JS)
        self.assertIn('tabindex="${active?0:-1}"', JS)
        self.assertIn('"ArrowLeft"', JS)
        self.assertIn('"ArrowRight"', JS)

    def test_speaker_tabs_restore_focus_after_redraw(self):
        start = JS.index("function renderSpeakerTabs(){")
        block = JS[start:JS.index('$("#speakerTabs").addEventListener', start)]
        self.assertIn("document.activeElement", block,
                      "重绘前必须记住当前焦点所在的说话人 tab")
        self.assertIn("focusedSpeaker", block)
        self.assertIn(".focus()", block, "重绘后必须把焦点还给新按钮节点")
        self.assertIn('role="tab"', block, "说话人筛选仍应使用原生 button + tab 角色")


class TaskCoverRefreshContractTest(unittest.TestCase):
    def test_cover_and_title_changes_force_row_refresh_and_bust_image_cache(self):
        start = JS.index("async function loadList(){")
        block = JS[start:JS.index("$('#refresh')", start) if "$('#refresh')" in JS[start:] else len(JS)]
        patch = block[:block.index("}else box.innerHTML")]
        self.assertIn("v.cover_path", patch)
        self.assertIn("v.title", patch)
        self.assertIn("encodeURIComponent(v.cover_path", block)


class InteractionContractTest(unittest.TestCase):
    def test_splitter_supports_pointer_capture_keyboard_and_cancel(self):
        for token in ('"pointerdown"', "setPointerCapture", '"pointercancel"', '"keydown"',
                      "aria-valuenow"):
            self.assertIn(token, JS)
        self.assertIn("touch-action:pan-y", CSS)

    def test_vertical_card_splitter_supports_pointer_and_keyboard(self):
        self.assertIn('$("#stackSplit")', JS)
        self.assertIn('row-resize', CSS)
        self.assertIn('"ArrowUp"', JS)
        self.assertIn('"ArrowDown"', JS)

    def test_settings_escape_focus_and_trigger_state(self):
        self.assertIn('aria-expanded="false"', HTML)
        self.assertIn('aria-haspopup="dialog"', HTML)
        self.assertIn('aria-modal="true"', HTML)
        self.assertIn('aria-labelledby="settingsTitle"', HTML)
        self.assertIn('id="settingsTitle"', HTML)
        self.assertIn('"Escape"', JS)
        self.assertIn("trigger.focus()", JS)
        self.assertIn("setProvider\").focus()", JS)
        self.assertIn("trapSettingsFocus", JS)
        self.assertIn("settingsReturnFocus", JS)

    def test_tooltip_escape_suppresses_current_hover_until_pointer_leaves(self):
        self.assertIn("tip-dismissed", JS)
        self.assertIn("tip-dismissed", CSS)
        self.assertIn("mouseenter", JS)
        self.assertIn("mouseleave", JS, "悬停状态需显式跟踪，避免用 :hover 误判展开")
        start = JS.index("function expandedHintIcon(){")
        block = JS[start:JS.index("document.querySelectorAll(\".hint-icon\")", start)]
        self.assertIn("document.activeElement", block,
                      "Esc 必须先看当前焦点上的提示，而不是任意 hover/focus 选择器")
        self.assertIn('contains("tip-dismissed")', block,
                      "已收起的提示不能被下一次 Esc 再次命中")
        esc_start = JS.index('if(e.key!=="Escape")return;', start)
        esc = JS[esc_start:JS.index("document.querySelectorAll(\".hint-icon\")", esc_start)]
        self.assertIn("expandedHintIcon()", esc)
        self.assertNotIn(".blur()", esc, "收起提示不得把焦点丢到 body")
        self.assertNotIn('querySelector(".hint-icon.tip-open, .hint-icon:hover',
                         JS, "不得用 :hover 查询判断提示是否展开")

    def test_entity_filter_restores_focus_after_redraw(self):
        start = JS.index("function renderEntityView(){")
        block = JS[start:JS.index("function renderSearchResults", start)]
        self.assertIn("document.activeElement", block,
                      "实体筛选重绘前必须记住焦点来源")
        self.assertIn("focusedFilter", block)
        self.assertRegex(block, r"\.focus\(\s*\{\s*preventScroll:\s*true\s*\}\s*\)",
                         "重绘后必须把焦点还给新的筛选按钮，且不得滚动视口")

    def test_nested_task_buttons_do_not_trigger_row_keyboard_selection(self):
        self.assertIn("if(e.target!==el)return", JS)
        self.assertIn('role="listitem"', JS,
                      "任务行不应再用 role=button 包裹内部按钮")
        self.assertIn('id="list" role="list"', HTML)

    def test_cross_task_search_waits_for_target_player_instead_of_fixed_timeout(self):
        self.assertNotIn("setTimeout(()=>seek(t),300)", JS,
                         "跨任务搜索不得用固定 300ms 猜测播放器就绪")
        self.assertIn("pendingSeek", JS)
        self.assertIn("consumePendingSeek", JS)

    def test_settings_test_buttons_are_disabled_while_in_flight(self):
        self.assertIn("withDisabled", JS)
        for selector in ("#setModelFetch", "#setVisionTest", "#setAsrTest", "#setTest"):
            self.assertIn(f'withDisabled("{selector}"', JS,
                          f"{selector} 缺少在途禁用，连点可能重复请求上游")

    def test_result_tabs_are_linked_to_the_tabpanel(self):
        self.assertIn('id="pane" role="tabpanel"', HTML)
        self.assertIn('aria-controls="pane"', HTML)
        self.assertIn('aria-labelledby","tab-"', JS)


class NamingConsistencyContractTest(unittest.TestCase):
    def test_reprocess_and_pause_wording_avoid_retired_terms(self):
        self.assertIn("重新处理（可换引擎）", JS)
        self.assertIn("已暂停 · 可继续处理", JS)
        self.assertNotIn("重新识别", JS)
        self.assertNotIn("检查点", JS)
        self.assertIn("生成总结", HTML)
        self.assertIn("重新生成总结", JS)

    def test_result_tab_short_names(self):
        for text in (">字幕转写</div>", ">画面转写</div>", ">关键实体</div>"):
            self.assertIn(text, HTML)


class BrandTitleLayoutContractTest(unittest.TestCase):
    """品牌标识进入标题后仍不撑破顶栏：图标固定、文字可换行收缩。"""

    def test_header_title_uses_brand_svg_as_decorative_mark(self):
        title = re.search(r"<h1[^>]*>(.*?)</h1>", HTML, re.S)
        self.assertIsNotNone(title, "网页缺少 h1")
        inner = title.group(1)
        self.assertRegex(inner, r'<img[^>]*src="/brand\.svg"[^>]*alt=""')
        self.assertNotIn("style=", inner)
        self.assertIn("视频信息提取台", re.sub(r"<[^>]+>", "", inner))

    def test_narrow_header_title_shrinks_instead_of_overflowing(self):
        rule = re.search(r"(?m)^header h1\{([^}]*)\}", CSS)
        self.assertIsNotNone(rule, "缺少 header h1 规则")
        body = rule.group(1)
        self.assertIn("display:flex", body)
        self.assertIn("align-items:center", body)
        self.assertIn("min-width:0", body)
        self.assertNotIn("nowrap", body, "标题整体禁止换行会在窄屏撑出顶栏")
        self.assertRegex(CSS, r"\.brand-mark\{[^}]*width:24px")
        self.assertRegex(CSS, r"\.brand-mark\{[^}]*height:24px")
        self.assertRegex(CSS, r"\.brand-mark\{[^}]*flex:none")
        text = re.search(r"(?m)^header h1 \.brand-text\{([^}]*)\}", CSS)
        self.assertIsNotNone(text, "标题文字缺少独立收缩规则")
        self.assertIn("min-width:0", text.group(1))
        self.assertIn("overflow-wrap:anywhere", text.group(1))


class HeaderAndJobActionsLayoutContractTest(unittest.TestCase):
    def test_task_options_live_in_settings_not_the_header_row(self):
        header = re.search(r"<header[^>]*>(.*?)</header>", HTML, re.S)
        self.assertIsNotNone(header, "缺少顶栏")
        for token in ('taskPreset', 'taskCustom', 'taskCloud', 'taskOptionSummary',
                      'taskAsr', 'taskOcr', 'taskVision', 'taskDiarization',
                      'task-options', 'task-custom', 'task-cloud'):
            self.assertNotIn(token, header.group(1), "顶栏仍出现处理方式控件：%s" % token)
        settings = HTML[HTML.index('id="settings"'):]
        for token in ('id="taskPreset"', 'id="taskCustom"', 'id="taskOptionSummary"'):
            self.assertIn(token, settings)
        self.assertRegex(CSS, r"#url\{[^}]*flex:1 1 220px")
        self.assertRegex(CSS, r"#url\{[^}]*min-width:160px",
                         "顶栏允许换行后，URL 输入框仍需可读的最小宽度")
        self.assertRegex(CSS, r"\.settings \.task-custom\{[^}]*grid-template-columns",
                         "四个处理项应在设置面板内用网格铺开，不挤压顶栏")

    def test_job_actions_wrap_so_all_buttons_stay_reachable(self):
        self.assertRegex(CSS, r"\.job-acts\{[^}]*flex-wrap:wrap",
                         "窄栏下操作区不换行，最后一个删除按钮会被裁掉")
        self.assertRegex(CSS, r"\.job-act\{[^}]*flex:none",
                         "操作按钮不应被压缩到不可点击")
        self.assertNotRegex(CSS, r"\.job-acts\{[^}]*overflow:hidden",
                            "操作区不得用裁剪隐藏按钮")


class NonFlowFeedbackContractTest(unittest.TestCase):
    def test_save_and_test_feedback_use_toasts_not_inline_message_rows(self):
        self.assertNotIn('id="setMsg"', HTML)
        self.assertNotIn('id="sumTestMsg"', HTML)
        self.assertNotIn('id="asrTestMsg"', HTML)
        self.assertNotIn('id="visionTestMsg"', HTML)
        self.assertNotRegex(CSS, r"\.set-msg\{")
        for token in ('toast("已保存', 'toast("测试中', 'toast("连接成功',
                      'toast("画面语义模型可用'):
            self.assertIn(token, JS)
        self.assertIn('setAttribute("role","status")', JS,
                      "toast 需要状态角色以播报非文档流提示")


class ThemePaletteContractTest(unittest.TestCase):
    """七套中文强调色：key、默认值、旧值回退与浅色按钮前景。"""

    THEMES = (
        ("miku", "初音绿", "#39c5bb"),
        ("orange", "暖橙", "#ff9f43"),
        ("sky", "天蓝", "#6ec6f0"),
        ("cream", "奶油黄", "#f7d06b"),
        ("lavender", "薰衣草", "#b39ddb"),
        ("sakura", "樱花粉", "#ff9eb5"),
        ("rose", "玫瑰红", "#ff6b81"),
    )
    RETIRED = ("blue", "violet", "teal", "amber")

    @staticmethod
    def _rule_body(css, selector):
        match = re.search(r"(?m)^" + re.escape(selector) + r"\s*\{([^}]*)\}", css)
        if not match:
            raise AssertionError("缺少主题规则 %s" % selector)
        return match.group(1)

    def test_root_defaults_to_miku_and_exposes_exactly_seven_named_swatches(self):
        self.assertIn('<html lang="zh-CN" data-theme="light" data-accent="miku">', HTML)
        tags = re.findall(r'<button class="swatch"[^>]*>', HTML)
        self.assertEqual(len(tags), len(self.THEMES), "强调色色块数量与七套主题不一致")
        actual = []
        for tag, (key, label, _) in zip(tags, self.THEMES):
            match = re.search(r'data-a="([^"]+)"', tag)
            self.assertIsNotNone(match, "色块缺少 data-a：%s" % tag)
            actual.append(match.group(1))
            self.assertIn('aria-label="%s"' % label, tag,
                          "色块 %s 的可访问标签必须是中文名「%s」" % (key, label))
        self.assertEqual(actual, [key for key, _, _ in self.THEMES])
        for key in self.RETIRED:
            self.assertNotIn('data-a="%s"' % key, HTML)
            self.assertNotIn('[data-accent="%s"]' % key, CSS)
            self.assertNotIn('"%s"' % key, JS)
            self.assertNotIn("'%s'" % key, JS)

    def test_each_theme_defines_light_and_dark_accent_tokens(self):
        required = ("--accent", "--accent-weak", "--accent-deep", "--accent-fg", "--glow")
        for key, _, expected in self.THEMES:
            light = self._rule_body(CSS, '[data-accent="%s"]' % key)
            dark = self._rule_body(CSS, '[data-theme="dark"][data-accent="%s"]' % key)
            for name in required:
                self.assertIn(name + ":", light, "浅色主题 %s 缺少 %s" % (key, name))
                self.assertIn(name + ":", dark, "深色主题 %s 缺少 %s" % (key, name))
            for body in (light, dark):
                accent = re.search(r"--accent:\s*(#[0-9a-fA-F]{6})", body)
                self.assertIsNotNone(accent, "主题 %s 的 accent 必须是十六进制" % key)
                self.assertEqual(accent.group(1).lower(), expected,
                                 "主题 %s 的 accent 必须使用指定品牌色" % key)
            self.assertRegex(light, r"--glow:rgba\(")
            self.assertRegex(dark, r"--glow:rgba\(")

    def test_keyboard_focus_uses_the_readable_ink_instead_of_the_pastel_fill(self):
        self.assertIn(":focus-visible{outline:2px solid var(--accent-ink)", CSS)

    def test_swatches_paint_the_specified_brand_colors(self):
        for key, _, expected in self.THEMES:
            self.assertRegex(
                CSS, r'\.swatch\[data-a="%s"\]\{background:%s\}' % (key, expected),
                "色块 %s 未使用指定颜色 %s" % (key, expected))

    def test_light_buttons_use_a_dark_foreground_never_white(self):
        for key, _, _ in self.THEMES:
            light = self._rule_body(CSS, '[data-accent="%s"]' % key)
            fg = re.search(r"--accent-fg:\s*(#[0-9a-fA-F]{6})", light)
            self.assertIsNotNone(fg, "浅色主题 %s 缺少深前景" % key)
            self.assertNotIn(fg.group(1).lower(), ("#fff", "#ffffff"),
                             "浅色主题 %s 仍在使用白字" % key)
            dark = self._rule_body(CSS, '[data-theme="dark"][data-accent="%s"]' % key)
            dark_fg = re.search(r"--accent-fg:\s*(#[0-9a-fA-F]{6})", dark)
            self.assertIsNotNone(dark_fg, "深色主题 %s 缺少前景色" % key)
            self.assertNotIn(dark_fg.group(1).lower(), ("#fff", "#ffffff"),
                             "深色主题 %s 仍在使用白字" % key)


class LinkAndModelPickerLayoutContractTest(unittest.TestCase):
    """链接/搜索输入不弹密码与历史建议，模型工具保持紧凑且反馈不挤布局。"""

    def _input(self, element_id):
        match = re.search(r'<input[^>]*id="%s"[^>]*>' % re.escape(element_id), HTML)
        self.assertIsNotNone(match, "缺少输入框 #%s" % element_id)
        return match.group(0)

    def test_url_and_search_inputs_never_offer_password_or_history_suggestions(self):
        for element_id, input_type in (("url", "url"), ("taskSearch", "search"),
                                       ("search", "search")):
            tag = self._input(element_id)
            self.assertIn('type="%s"' % input_type, tag)
            self.assertIn('autocomplete="off"', tag)
            self.assertIn('autocorrect="off"', tag)
            self.assertIn('autocapitalize="none"', tag)
            self.assertIn('spellcheck="false"', tag)
            self.assertNotIn("current-password", tag,
                             "#%s 不得触发密码管理器历史建议" % element_id)

    def test_key_fields_have_independent_identity_and_keep_current_password(self):
        summary = self._input("setKey")
        doubao = self._input("setAsrKey")
        self.assertIn('name="summary_api_key"', summary)
        self.assertIn('name="doubao_api_key"', doubao)
        self.assertIn('autocomplete="current-password"', summary)
        self.assertIn('autocomplete="current-password"', doubao)
        self.assertNotEqual(
            re.search(r'<label for="setKey">([^<]+)</label>', HTML).group(1),
            re.search(r'<label for="setAsrKey">([^<]+)</label>', HTML).group(1),
            "AI 总结与豆包密钥必须使用独立 label，避免密码管理器串填")

    def test_model_tools_are_compact_inline_controls(self):
        for token in ('id="setModelFetch"', 'id="setModelManual"', 'id="setModelAdd"'):
            self.assertIn(token, HTML)
        self.assertRegex(CSS, r"\.field-inline\{[^}]*display:flex")
        self.assertRegex(CSS, r"\.field-inline\{[^}]*gap:var\(--s2\)")
        self.assertRegex(CSS, r"\.field-inline input\{[^}]*flex:1")
        self.assertRegex(CSS, r"#setModelFetch\{[^}]*width:100%")
        self.assertRegex(CSS, r"\.field-inline \.btn\{[^}]*flex:none")

    def test_model_picker_feedback_never_adds_an_inline_status_row(self):
        for element_id in ("setModelMsg", "modelStatus", "providerStatus",
                           "modelFeedback"):
            self.assertNotIn('id="%s"' % element_id, HTML,
                             "模型选择反馈只允许 toast，不得新增布局节点")
        self.assertIn('toast(`已获取 ${models.length} 个模型`', JS)
        self.assertIn('toast("已添加模型："', JS)


if __name__ == "__main__":
    unittest.main()
