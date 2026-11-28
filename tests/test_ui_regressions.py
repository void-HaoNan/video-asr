# -*- coding: utf-8 -*-
import os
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
        self.assertIn('id="setDiarization"', HTML)
        self.assertIn('$("#setDiarization").checked=!!s.diarization_enabled', JS)
        self.assertIn('diarization_enabled:$("#setDiarization").checked', JS)


class TranscriptLayoutContractTest(unittest.TestCase):
    def test_video_and_transcript_are_independently_resizable_cards(self):
        self.assertIn('class="center center-stack"', HTML)
        self.assertIn('class="panel video-card glass-panel"', HTML)
        self.assertIn('class="panel transcript-card glass-panel"', HTML)
        self.assertIn('id="stackSplit"', HTML)
        self.assertRegex(CSS, r"\.center-stack\{[^}]*grid-template-rows:minmax\(160px,var\(--h-video,1\.3fr\)\) 10px minmax\(360px,1fr\)")
        self.assertRegex(CSS, r"\.player-wrap\{[^}]*flex:1;min-height:0")
        self.assertRegex(CSS, r"video\{position:absolute;inset:0;[^}]*height:100%")
        self.assertRegex(CSS, r"#pane\{[^}]*min-height:360px")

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
        self.assertIn('addEventListener("seeking"', JS)
        self.assertIn('addEventListener("seeked"', JS)
        self.assertIn('$("#followCurrent")', JS)


class StageTextContractTest(unittest.TestCase):
    def test_local_and_cloud_labels_are_concise_and_fixed_position(self):
        self.assertIn("实时处理中", PIPELINE)
        self.assertIn("云端处理中", PIPELINE)
        self.assertRegex(CSS, r"#stage\{[^}]*height:36px")
        self.assertRegex(CSS, r"#stageText\{[^}]*white-space:nowrap")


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
        for title in ("基础设置", "AI 总结模型", "字幕转写模型", "画面识别模型", "主题外观"):
            self.assertIn(title, HTML)
        ai = HTML.index("AI 总结模型")
        asr = HTML.index("字幕转写模型")
        self.assertLess(ai, HTML.index('id="setTest"'))
        self.assertLess(HTML.index('id="setTest"'), asr)
        self.assertLess(asr, HTML.index('id="setAsrTest"'))
        self.assertIn("hint-icon", HTML)
        self.assertIn("width:100%", CSS)

    def test_video_player_uses_neutral_letterbox_without_cropping(self):
        self.assertRegex(CSS, r"\.player-wrap\{[^}]*background:var\(--surface-2\)")
        self.assertIn("object-fit:contain", CSS)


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
        self.assertIn('"Escape"', JS)
        self.assertIn("trigger.focus()", JS)
        self.assertIn("setProvider\").focus()", JS)

    def test_tooltip_escape_suppresses_current_hover_until_pointer_leaves(self):
        self.assertIn("tip-dismissed", JS)
        self.assertIn("tip-dismissed", CSS)
        self.assertIn("mouseenter", JS)

    def test_nested_task_buttons_do_not_trigger_row_keyboard_selection(self):
        self.assertIn("if(e.target!==el)return", JS)


if __name__ == "__main__":
    unittest.main()
