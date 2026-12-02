# -*- coding: utf-8 -*-
"""前端契约回归：请求代次守卫生效、SSE 事件隔离、错误体解析。

项目无前端测试框架，因此对 web/app.js 做静态契约断言：不联网、不启动服务、
不读写真实配置或数据库。断言只锁定行为特征，不约束具体排版。
其中 DeepLinkAndSourceLinkContractTest 锁定 ?vid= 深链与任务行原链接的安全契约。
"""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_JS = os.path.join(ROOT, "web", "app.js")


def _read_source():
    with open(APP_JS, encoding="utf-8") as f:
        return f.read()


def _function_block(src, header):
    """截取顶层函数：从 header 到下一个顶格 `}` 行（app.js 的排版约定）。"""
    start = src.index(header)
    end = src.index("\n}\n", start) + 3
    return src[start:end]


def _arrow_block(src, header):
    """截取顶层箭头处理器：从 header 到下一个顶格 `};` 行。"""
    start = src.index(header)
    end = src.index("\n};", start) + 3
    return src[start:end]


class RaceGuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()

    def test_select_discards_response_after_task_switch(self):
        block = _function_block(self.src, "async function select(id, opts={}){")
        self.assertRegex(block, r"(?:\+\+\s*selectSeq|selectSeq\s*\+\+)")
        guard = re.search(
            r"if\s*\(\s*seq\s*!==\s*selectSeq\s*\|\|\s*current\s*!==\s*id\s*\)\s*return;",
            block)
        self.assertIsNotNone(guard, "select 缺少代次+任务守卫")
        self.assertLess(block.index("/timeline"), guard.start())
        self.assertLess(guard.start(), block.index("data=d"))
        # 不允许把响应直接赋给 data 后再校验（校验必须发生在落库之前）
        self.assertNotIn("data=await", block)

    def test_load_summary_binds_request_to_task_and_generation(self):
        block = _function_block(self.src, "async function loadSummary(pending=false){")
        self.assertIn("const id=current", block)
        self.assertRegex(block, r"(?:\+\+\s*summarySeq|summarySeq\s*\+\+)")
        self.assertIn("${id}/summary", block)
        await_pos = block.index("const s=await api(")
        guard_pos = block.index("seq!==summarySeq||current!==id")
        self.assertLess(await_pos, guard_pos)
        self.assertLess(guard_pos, block.index("summary=s"))
        self.assertLess(guard_pos, block.index("renderSummary()"))
        # catch 分支同样丢弃过期响应
        catch_pos = block.index("}catch(e){")
        self.assertLess(guard_pos, catch_pos)
        self.assertIn("seq!==summarySeq||current!==id", block[catch_pos:])

    def test_summary_refresh_forces_regeneration_and_discards_stale(self):
        block = _arrow_block(self.src, "refreshBtn.onclick=async()=>{")
        self.assertIn("const id=current", block)
        self.assertIn("/summarize?force=1", block)
        self.assertNotIn("${current}/summarize", block)
        await_pos = block.index("const s=await api(")
        guard_pos = block.index("seq!==summarySeq||current!==id")
        self.assertLess(await_pos, guard_pos)
        self.assertLess(guard_pos, block.index("summary=s"))
        self.assertLess(guard_pos, block.index("renderSummary()"))

    def test_summary_poll_discards_stale_response(self):
        stop = _function_block(self.src, "function stopSummaryWatch(){")
        self.assertRegex(stop, r"(?:\+\+\s*summaryWatch|summaryWatch\s*\+\+)")
        block = _function_block(self.src, "function watchSummary(id){")
        self.assertIn("stopSummaryWatch()", block)
        await_pos = block.index("const s=await api(")
        guard_pos = block.index("watch!==summaryWatch||current!==id", await_pos)
        self.assertLess(await_pos, guard_pos)
        self.assertLess(guard_pos, block.index("summary=s"))
        self.assertLess(guard_pos, block.index("renderSummary()"))


class StreamIsolationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()

    def test_stream_handlers_ignore_events_when_task_switched(self):
        block = _function_block(self.src, "function openStream(id, since, after){")
        self.assertRegex(block, r"const\s+source\s*=\s*new EventSource")
        self.assertRegex(
            block,
            r"if\s*\(\s*es\s*!==\s*source\s*\|\|\s*!streamOn\s*\|\|\s*current\s*!==\s*id\s*\)\s*return;")
        guard_pos = block.index("current!==id")
        self.assertLess(guard_pos, block.index("switch(m.type)"))
        # onerror 也只处理当前连接，旧连接不得触发重连
        err_pos = block.index("es.onerror")
        self.assertLess(err_pos, block.index("if(es!==source) return;"))

    def test_done_handler_discards_after_task_switch(self):
        block = _function_block(self.src, "async function onDone(id){")
        await_pos = block.index("await api(")
        guard_pos = block.index("if(current!==id) return;", await_pos)
        self.assertLess(await_pos, guard_pos)
        self.assertLess(guard_pos, block.index("showSummaryPending()"))
        self.assertLess(guard_pos, block.index("watchSummary(id)"))

    def test_failed_status_closes_stream(self):
        block = _function_block(self.src, "function onStatus(m){")
        branch = re.search(
            r"if\s*\(\s*m\.status\s*===\s*['\"]failed['\"]\s*\)\s*\{(?P<body>[^}]*)\}",
            block, re.S)
        self.assertIsNotNone(branch, "failed 终态分支缺失")
        body = branch.group("body").replace(" ", "")
        self.assertIn("closeStream()", body)
        self.assertIn("streamOn=false", body)
        self.assertNotIn("openStream(", body)

    def test_continue_resets_cursor_and_reconnects_stream(self):
        block = _arrow_block(self.src, '$("#continueBtn").onclick=async()=>{')
        self.assertIn("const id=current", block)
        await_pos = block.index("await api(")
        self.assertLess(await_pos, block.index("if(current!==id) return;"))
        self.assertRegex(block, r"lastIdx\s*=\s*-1")
        self.assertRegex(block, r"lastSeq\s*=\s*0")
        self.assertIn("data.segments=[]", block)
        self.assertIn("closeStream()", block)
        self.assertRegex(block, r"openStream\(id\s*,\s*0\s*,\s*0\)")
        # 成功后也必须刷新列表；catch 里还有一次 loadList，取最后一次（成功路径）
        self.assertLess(block.index("openStream(id,0,0)"), block.rindex("loadList()"))
        # 清空数据后必须重绘，再关旧流、关 streamOn、开新流——顺序错会残留旧行或误吞新段
        self.assertLess(block.index("data.segments=[]"), block.index("render()"))
        self.assertLess(block.index("render()"), block.index("openStream(id,0,0)"))
        self.assertLess(block.index("closeStream()"), block.index("openStream(id,0,0)"))
        self.assertLess(block.index("streamOn=false"), block.index("openStream(id,0,0)"))
        self.assertLess(block.index("openStream(id,0,0)"),
                        block.index("streamOn=true", block.index("openStream(id,0,0)")))

    def test_continue_clears_ocr_entities_summary_and_handles_errors(self):
        block = _arrow_block(self.src, '$("#continueBtn").onclick=async()=>{')
        self.assertIn("try{", block)
        self.assertIn("}catch(e){", block)
        self.assertIn("toast(", block)
        self.assertIn("data.ocr=[]", block)
        self.assertIn("data.llm_entities=[]", block)
        self.assertIn('$("#sumBody").innerHTML', block)
        self.assertIn('$("#sumModel").textContent', block)
        # catch 分支必须刷新列表，恢复按钮与任务状态
        catch = block[block.index("catch(e)"):]
        self.assertIn("loadList()", catch)

    def test_reprocess_clears_ocr_entities_summary_and_reconnects(self):
        body = _function_block(self.src, "async function submitReprocess(){")
        self.assertIn("data.ocr=[]", body)
        self.assertIn("data.llm_entities=[]", body)
        self.assertIn('$("#sumBody").innerHTML', body)
        self.assertIn('$("#sumModel").textContent', body)
        self.assertLess(body.index("data.segments=[]"), body.index("render()"))
        self.assertLess(body.index("render()"), body.index("openStream(id,0,0)"))
        self.assertLess(body.index("closeStream()"), body.index("openStream(id,0,0)"))
        self.assertLess(body.index("streamOn=false"), body.index("openStream(id,0,0)"))


class ResumeAndSummaryContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()

    def test_resume_sets_wait_marker_and_reconnects_with_cursor(self):
        block = _function_block(self.src, "async function jobAction(act,id){")
        m = re.search(
            r"if\s*\(\s*act\s*===\s*['\"]pause['\"]\s*\)\s*\{(?P<body>.*?)\}\s*else\s+if\s*\(\s*act\s*===\s*['\"]reprocess['\"]",
            block, re.S)
        self.assertIsNotNone(m, "pause 分支缺失")
        body = m.group("body")
        self.assertIn("resumeWaitId=id", body)
        self.assertIn("openStream(id,lastIdx+1,lastSeq)", body)
        # 绝不能按 0/0 重连，否则服务端回放旧段会让首个 idx=0 误判成从头重跑
        self.assertNotIn("openStream(id,0,0)", body)

    def test_on_segment_distinguishes_restart_from_inplace_continue(self):
        block = _function_block(self.src, "function onSegment(m){")
        self.assertIn("resumeWaitId===current", block)
        self.assertIn("m.idx===0 && lastIdx>=0", block)
        self.assertIn("m.idx>lastIdx", block)
        # 从头重跑：清空旧段、重置游标、清除等待标记并重绘，再接受当前段
        self.assertRegex(
            block,
            r"data\.segments\s*=\s*\[\];\s*lastIdx\s*=\s*-1;\s*resumeWaitId\s*=\s*null;\s*render\(\)")
        # updateProgress 必须在重复段早退之前，重复段不能阻断进度条刷新
        self.assertLess(block.index("updateProgress(m.progress)"),
                        block.index("if(m.idx<=lastIdx) return"))

    def test_other_tab_new_round_stages_share_the_same_reset_guard(self):
        block = _function_block(self.src, "function onStatus(m){")
        self.assertIn("noteStreamStage(m.stage,m.status)", block,
                      "状态事件必须先经过统一的新轮次判定")
        self.assertIn("isNewRoundStage(m.stage)", block,
                      "继续/重试/重新处理都应进入同一新轮次分支")
        self.assertNotIn("resumeWaitId=current", block,
                         "新轮次不能只设置等待标记而保留旧段")

    def test_remote_new_round_clears_stale_summary_timer_and_entities(self):
        block = _function_block(self.src, "function restartRoundFromRemote(){")
        self.assertIn("summary=null", block,
                      "跨标签页新轮次必须丢弃旧总结对象")
        self.assertIn('summaryPhase="none"', block)
        self.assertIn('summaryError=""', block)
        self.assertIn("stopSummaryWatch()", block,
                      "新轮次必须停止上一轮总结轮询")
        self.assertIn("hideSummaryElapsed()", block,
                      "新轮次必须隐藏上一轮总结计时")
        self.assertIn("setSummaryButtonLabel()", block)
        self.assertIn("data.llm_entities=[]", block,
                      "新轮次必须清理旧实体结果")
        self.assertIn('$("#sumBody").innerHTML', block)
        self.assertIn('$("#sumModel").textContent', block)
        self.assertIn('$("#sumState").textContent', block)

    def test_open_stream_reconnect_carries_stream_id(self):
        block = _function_block(self.src, "function openStream(id, since, after){")
        self.assertIn("lastStreamId", block,
                      "重连必须带上上次的 stream_id，服务端才能识别旧进程游标")
        self.assertIn("stream_id=", block)

    def test_summary_skipped_is_not_reported_as_running_and_watches(self):
        block = _function_block(self.src, "function onSummary(m){")
        branch = re.search(
            r"else\s+if\s*\(\s*m\.status\s*===\s*['\"]skipped['\"]\s*\)\s*\{(?P<body>[^}]*)\}",
            block, re.S)
        self.assertIsNotNone(branch, "skipped 分支缺失")
        body = branch.group("body")
        self.assertIn("showSummarySkipped()", body)
        self.assertIn("watchSummary(m.id)", body)
        self.assertNotIn("showSummaryPending()", body)
        self.assertNotIn("loadSummary()", body)
        skipped = _function_block(self.src, "function showSummarySkipped(msg){")
        self.assertIn("summaryPhase=\"skipped\"", skipped)
        self.assertIn("hideSummaryElapsed()", skipped)

    def test_manual_force_success_syncs_llm_entities(self):
        block = _arrow_block(self.src, "refreshBtn.onclick=async()=>{")
        await_pos = block.index("const s=await api(")
        self.assertLess(await_pos, block.index("summary=s"))
        self.assertIn("data.llm_entities=s.entities||[]", block)
        self.assertIn("renderPane()", block)


class ApiErrorDetailTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()

    def test_api_surfaces_fastapi_detail(self):
        block = _arrow_block(self.src, "const api = async (p,o) => {")
        self.assertIn("JSON.parse", block)
        self.assertIn(".detail", block)
        self.assertRegex(block, r"typeof\s+d\s*===\s*['\"]string['\"]")
        self.assertIn("Array.isArray(d)", block)
        self.assertIn("new Error(msg", block)
        self.assertNotIn("new Error(raw", block)


class DeepLinkAndSourceLinkContractTest(unittest.TestCase):
    """控制台双向跳转：?vid= 深链自动选中任务 + 任务行原链接（仅 http/https）。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as file:
            cls.html = file.read()

    def test_deep_link_parses_vid_and_validates_id_format(self):
        block = _function_block(self.src, "function deepLinkVid(){")
        self.assertIn("location.search", block)
        self.assertIn("URLSearchParams", block)
        self.assertIn(r"/^[0-9a-f]{12}$/i", block, "深链 id 未按任务 id 格式校验")
        self.assertIn("let pendingVid=deepLinkVid()", self.src)

    def test_deep_link_is_consumed_once_without_list_dependency(self):
        block = _function_block(self.src, "async function loadList(){")
        self.assertIn("const openId=pendingVid; pendingVid=null;", block, "深链应在首屏列表消费一次")
        self.assertNotIn("d.items.some(x=>x.id===openId)", block,
                         "深链不得依赖最新 100 条列表判定任务是否存在")
        self.assertIn("select(openId", block)
        self.assertIn("deepLink:true", block)
        # 深链在渲染前发起选中，任务行才能拿到 active 高亮
        self.assertLess(block.index("select(openId"), block.index("box.innerHTML=d.items.map"))

    def test_deep_link_404_is_judged_from_timeline_and_clears_ghost_selection(self):
        block = _function_block(self.src, "async function select(id, opts={}){")
        self.assertIn("opts.deepLink", block)
        self.assertIn("e.status===404", block, "深链缺失必须由 timeline 404 判定")
        self.assertIn("未找到链接中的任务", block, "深链 404 应给出任务缺失提示")
        self.assertIn("current=null", block[block.index("opts.deepLink"):],
                      "404 后不应保留幽灵选中任务")

    def test_selected_job_row_state_is_shared_by_patch_and_redraw_paths(self):
        block = _function_block(self.src, "async function loadList(){")
        helper = _function_block(self.src, "function syncJobActive(box){")
        self.assertIn('setAttribute("aria-current","true")', helper,
                      "选中任务行缺少不依赖颜色的 aria-current 状态")
        self.assertIn('classList.toggle("active",on)', helper,
                      "选中任务行的 .active 应与其他行统一按 current 判定")
        self.assertEqual(block.count("syncJobActive(box)"), 2,
                         "canPatch 局部更新与全量重绘都必须同步选中态")
        self.assertLess(block.index("syncJobActive(box)"),
                        block.index('box.querySelectorAll(".job").forEach'),
                        "全量重绘后应先标记选中行再绑定行事件")

    def test_source_link_is_http_only_and_rendered_before_delete(self):
        block = _function_block(self.src, "async function loadList(){")
        self.assertIn(r"const externalUrl = u => /^https?:\/\//i.test(", self.src)
        self.assertIn("const srcUrl=externalUrl(v.source)", block)
        self.assertIn('href="${esc(srcUrl)}"', block, "原链接必须转义后再写入 href")
        self.assertIn('target="_blank"', block)
        self.assertIn('rel="noopener noreferrer"', block)
        self.assertLess(block.index('class="job-act job-link"'),
                        block.index('class="job-act danger"'),
                        "原链接应位于删除按钮之前")

    def test_source_link_is_not_bound_to_job_action(self):
        block = _function_block(self.src, "async function loadList(){")
        # 原链接是 <a>：若一起进 .job-act 绑定会被当成删除/暂停操作
        self.assertIn('querySelectorAll("button.job-act")', block)
        self.assertIn('querySelectorAll(".job-link")', block)
        self.assertIn("a.onclick=e=>{e.stopPropagation();}", block,
                      "点击原链接不得冒泡触发行选中")

    def test_source_link_icon_symbol_exists(self):
        self.assertIn('id="i-link"', self.html)
        self.assertIn('href="#i-link"', self.src)


class TranscriptGeometryContractTest(unittest.TestCase):
    """字幕必须在卡片内部滚动：视口等于剩余高度，首/末段靠缓冲仍可居中。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()
        with open(os.path.join(ROOT, "web", "app.css"), encoding="utf-8") as file:
            cls.css = file.read()

    def test_pane_is_the_only_vertical_scroller_inside_transcript_card(self):
        self.assertRegex(self.css, r"#pane\{[^}]*min-height:0")
        self.assertRegex(self.css, r"#pane\{[^}]*overflow-x:hidden")
        self.assertNotRegex(self.css, r"#pane\{[^}]*min-height:360px")
        self.assertIn(".pane-buffer", self.css)
        self.assertNotIn("scrollIntoView", _function_block(self.src, "function centerActiveSubtitle(){"))

    def test_follow_center_uses_real_viewport_and_row_height_with_half_viewport_buffers(self):
        center = _function_block(self.src, "function centerActiveSubtitle(){")
        self.assertIn("pane.clientHeight", center)
        self.assertIn("rowRect.height", center)
        self.assertIn("syncPaneBuffers", center)
        sync = _function_block(self.src, "function syncPaneBuffers(){")
        self.assertIn("pane.clientHeight", sync)
        self.assertIn("/2", sync)
        self.assertIn(".pane-buffer", sync)
        self.assertIn("querySelectorAll(\".row\")", sync)
        self.assertIn("getBoundingClientRect().height", sync)
        self.assertIn("style.height", sync)


class PanelViewContractTest(unittest.TestCase):
    """结果面板拆成三个独立视图：各自管理搜索/滚动/空态，互不串状态。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as file:
            cls.html = file.read()

    def test_tabs_use_short_business_labels_with_descriptions(self):
        for text in (">字幕转写</div>", ">画面转写</div>", ">关键实体</div>"):
            self.assertIn(text, self.html)
        self.assertIn('aria-label="字幕转写：', self.html)
        self.assertIn('aria-label="画面转写：', self.html)
        self.assertIn('aria-label="关键实体：', self.html)
        self.assertNotRegex(self.html, r'data-tab="asr"[^>]*>转写<')
        self.assertNotRegex(self.html, r'data-tab="ent"[^>]*>实体<')

    def test_each_view_has_its_own_state_and_render_entry(self):
        for name in ("renderTranscriptView", "renderVisualView", "renderEntityView"):
            self.assertIn("function %s(){" % name, self.src)
        self.assertRegex(self.src, r"const viewState\s*=\s*\{")
        for key in ("asr", "ocr", "ent"):
            self.assertRegex(self.src, r"\b%s:\{query:\"\",active:false,items:\[\]" % key)
        self.assertIn("renderSearchResults()", self.src)
        self.assertIn("view.seq++", self.src, "各视图应独立使在途搜索失效")

    def test_switch_tab_restores_own_query_scroll_and_hides_follow(self):
        block = _function_block(self.src, "function switchTab(el){")
        self.assertIn("savePaneScroll()", block)
        self.assertIn("const view=viewState[tab]", block)
        self.assertIn("searchActive=!!view.active", block)
        self.assertIn("input.value=view.query||\"\"", block)
        self.assertIn('$("#followCurrent").hidden=true', block)

    def test_visual_timeline_merges_and_labels_source_and_frame(self):
        block = _function_block(self.src, "function visualTimeline(){")
        self.assertIn("data.ocr", block)
        self.assertIn("data.visual", block)
        self.assertIn(".sort(", block)
        row = _function_block(self.src, "function visualRowHtml(b){")
        self.assertIn("画面语义", row)
        self.assertIn("画面文字", row)
        self.assertIn("frame-tag", row)
        self.assertIn("verbatim", row)

    def test_summary_timing_reuses_one_tick_scheduler_and_only_done_shows_total(self):
        self.assertIn('id="sumElapsed"', self.html)
        pending = _function_block(self.src, "function showSummaryPending(opts={}){")
        self.assertIn("setSummaryElapsed(", pending)
        self.assertIn("summaryPhase=\"running\"", pending)
        total = _function_block(self.src, "function setSummaryTotal(s){")
        self.assertIn("scoring&&s.scoring.total_ms", total)
        self.assertIn("summaryPhase=\"done\"", _function_block(self.src, "function renderSummary(){"))
        tick = _function_block(self.src, "function tickElapsed(){")
        self.assertIn(".chip-elapsed.live", tick)
        self.assertNotIn("setInterval", tick, "实时耗时仍使用统一 setTimeout 调度")


class ObservabilityContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()

    def test_visual_view_distinguishes_pending_failure_partial_and_skipped(self):
        block = _function_block(self.src, "function renderVisualView(){")
        self.assertIn("v.ocr_status", block)
        for text in ("正在转写", "画面文字转写失败", "部分", "已关闭", "暂无画面文字"):
            self.assertIn(text, block)
        self.assertIn("ocr_error", block)
        self.assertIn("visualTimeline()", block)
        self.assertIn("visualErrorText(", block, "画面错误前缀应去重")
        row = _function_block(self.src, "function visualRowHtml(b){")
        self.assertIn('src-${b._kind}', row, "画面时间轴应显示来源")
        self.assertIn("frame-tag", row, "画面时间轴应显示帧名")

    def test_ocr_status_event_is_scoped_and_rerenders_ocr_tab(self):
        block = _function_block(self.src, "function onOcrStatus(m){")
        self.assertIn("current!==m.id", block)
        self.assertIn("data.video.ocr_status=m.status", block)
        self.assertIn("data.video.ocr_error", block)
        self.assertIn("tab==='ocr'", block)
        self.assertIn("case 'ocr_status':onOcrStatus(m)", self.src)

    def test_ocr_status_event_carries_real_frame_progress(self):
        block = _function_block(self.src, "function onOcrStatus(m){")
        for key in ("frames_total", "frames_done", "frames_reused"):
            self.assertIn(key, block, "OCR 事件必须落库真实帧进度字段")
        render = _function_block(self.src, "function renderModuleStatus(){")
        self.assertIn("frames_total", render)
        self.assertIn("已完成", render)
        self.assertIn("复用", render)
        # 只有在真实总帧数可用时才展示明细，缺字段不得退化成 0/0
        self.assertIn(">0", render)
        self.assertNotIn("已完成 0/0", self.src)
        self.assertIn("case 'ocr_progress'", self.src, "SSE 的 ocr_progress 事件必须接入进度显示")
        self.assertIn("onOcrProgress", self.src)

    def test_stage_timings_live_on_the_task_row_not_in_stage_text(self):
        block = _function_block(self.src, "async function loadList(){")
        self.assertIn("function jobStageTimings(", self.src)
        self.assertIn("jobStageHtml(v)", block)
        self.assertIn('class="job-stages"', block)
        patch = block[:block.index("}else box.innerHTML")]
        self.assertIn(".job-stages", patch)
        self.assertIn("innerHTML", patch)
        # stageText 只保留状态/当前阶段/错误；引擎、总耗时、阶段耗时与 title 全部移走
        start = block.index("const v=allItems.find(x=>x.id===current)")
        area = block[start:block.index('$("#banner")', start)]
        self.assertIn("STATUS[v.status]", area)
        self.assertIn("v.error", area)
        self.assertNotIn("v.backend", area)
        self.assertNotIn("elapsedChip", area)
        self.assertNotIn("stageTimingSummary", area)
        self.assertNotIn('$("#stageText").title', area)

    def test_stage_text_announces_without_moving_focus(self):
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as file:
            html = file.read()
        self.assertRegex(html, r'id="stageText"[^>]*role="status"[^>]*aria-live="polite"')


class TaskSettingsContractTest(unittest.TestCase):
    """处理方式：顶栏只保留导入，四开关与预设收进设置面板并随保存提交。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as file:
            cls.html = file.read()
        with open(os.path.join(ROOT, "web", "app.css"), encoding="utf-8") as file:
            cls.css = file.read()

    def test_header_no_longer_owns_task_options_controls(self):
        header = re.search(r"<header[^>]*>(.*?)</header>", self.html, re.S).group(1)
        for token in ('id="taskPreset"', 'id="taskCustom"', 'id="taskCloud"',
                      'id="taskAsr"', 'id="taskOcr"', 'id="taskVision"',
                      'id="taskDiarization"', 'id="taskOptionSummary"',
                      'class="task-options"', 'class="task-custom"', 'class="task-cloud"'):
            self.assertNotIn(token, header, "顶栏仍保留处理方式控件：%s" % token)
        settings = re.search(r'<div class="settings[^"]*" id="settings".*?</div>\s*</div>',
                             self.html, re.S)
        self.assertIsNotNone(settings, "缺少设置面板")
        block = settings.group(0)
        for token in ('id="taskPreset"', 'id="taskCustom"', 'id="taskAsr"',
                      'id="taskOcr"', 'id="taskVision"', 'id="taskDiarization"'):
            self.assertIn(token, block, "设置面板缺少处理方式控件：%s" % token)
        for name in ("task_preset", "asr_enabled", "ocr_enabled",
                     "vision_enabled", "diarization_enabled"):
            self.assertIn('name="%s"' % name, block, "处理方式控件缺少原生 name：%s" % name)

    def test_presets_are_fixed_five_plus_custom_and_exactly_matched(self):
        for key in ('asr:', 'asr_ocr:', 'ocr_vision:', 'interview:', 'full:', 'custom:'):
            self.assertIn(key, self.src, "缺少处理方式预设：%s" % key)
        for title in ('字幕转写', '字幕图文', '画面理解', '访谈对话', '全量分析', '自定义'):
            self.assertIn(title, self.src)
        self.assertIn("function presetForOptions(", self.src)
        self.assertIn("function syncTaskOptionInputs(", self.src)

    def test_import_uses_saved_globals_without_inline_options(self):
        block = _arrow_block(self.src, '$("#go").onclick=async()=>{')
        self.assertIn("JSON.stringify({url})", block)
        self.assertNotIn("selectedTaskOptions", block)
        self.assertNotIn("asr_enabled", block)
        self.assertNotIn("ocr_enabled", block)
        self.assertNotIn("vision_enabled", block)

    def test_settings_save_submits_four_switches_and_preset(self):
        block = _arrow_block(self.src, '$("#setSave").onclick=async()=>{')
        self.assertIn("task_preset", block)
        for key in ("asr_enabled", "ocr_enabled", "vision_enabled", "diarization_enabled"):
            self.assertIn(key, block)
        self.assertIn("toast(", block, "保存反馈应使用非文档流提示")

    def test_task_rows_have_no_ocr_local_override_and_reprocess_checks_marker(self):
        self.assertNotIn('data-act="ocr"', self.src)
        self.assertNotIn("else if(act==='ocr')", self.src)
        block = _function_block(self.src, "async function openReprocessDialog(id){")
        self.assertIn("options_customized", block)
        self.assertIn("===1", block.replace(" ", ""))

    def test_stage_durations_use_minutes_and_seconds_not_bare_s(self):
        self.assertIn("function fmtDurationSeconds(", self.src)
        block = _function_block(self.src, "function jobStageTimings(v){")
        self.assertIn("fmtDurationSeconds(", block)
        self.assertNotIn('+"s"', block)


class NativeDialogContractTest(unittest.TestCase):
    """改名与删除使用原生 dialog：无原生 prompt/confirm/alert，取消不发请求。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as file:
            cls.html = file.read()

    def _dialog_block(self, dialog_id):
        m = re.search(r'<dialog[^>]*id="%s"[^>]*>(.*?)</dialog>' % dialog_id,
                      self.html, re.S)
        self.assertIsNotNone(m, "缺少原生对话框 #%s" % dialog_id)
        return m.group(0)

    def test_production_script_has_no_native_prompt_confirm_alert(self):
        self.assertNotRegex(self.src, r"(?<![\w.$])prompt\s*\(",
                            "生产脚本仍在调用原生 prompt")
        self.assertNotRegex(self.src, r"(?<![\w.$])confirm\s*\(",
                            "生产脚本仍在调用原生 confirm")
        self.assertNotRegex(self.src, r"(?<![\w.$])alert\s*\(",
                            "生产脚本仍在调用原生 alert")

    def test_speaker_rename_dialog_is_native_and_accessible(self):
        block = self._dialog_block("renameDialog")
        self.assertIn('class="app-dialog"', block)
        self.assertIn('aria-labelledby="renameTitle"', block)
        self.assertIn('aria-describedby="renameHint"', block)
        self.assertNotIn('role="dialog"', block, "原生 dialog 不应再补 role=dialog")
        self.assertNotIn("aria-modal", block, "原生 dialog 不应手写 aria-modal")
        self.assertIn('id="renameForm"', block)
        self.assertIn('id="renameTitle"', block)
        self.assertIn('for="renameSpeakerName"', block, "改名输入框缺少关联 label")
        self.assertIn('id="renameSpeakerName"', block)
        self.assertIn('name="speaker_name"', block)
        self.assertIn('id="renameCancel"', block)
        self.assertIn('id="renameSubmit"', block)
        self.assertIn('id="renameError"', block)
        open_fn = _function_block(self.src, "function openRenameDialog(){")
        self.assertIn("showModal()", open_fn)
        self.assertIn("speaker?speaker.label", open_fn, "打开改名对话框未回填当前姓名")
        self.assertIn("renameTarget", open_fn)
        self.assertIn('$("#renameSpeaker").onclick=openRenameDialog', self.src,
                      "改名入口未改为打开原生对话框")
        submit_fn = _function_block(self.src, "async function submitRename(){")
        self.assertIn(".trim()", submit_fn)
        self.assertIn("if(!name)", submit_fn, "空白姓名必须直接返回")
        self.assertIn("请输入说话人姓名", submit_fn)
        self.assertIn('method:"PUT"', submit_fn)
        self.assertIn("改名失败", submit_fn)
        self.assertIn("renderSpeakerTabs();renderPane();", submit_fn)
        self.assertIn('$("#renameCancel").onclick=', self.src)
        self.assertIn('$("#renameForm").addEventListener("submit"', self.src)

    def test_delete_dialog_defers_delete_until_confirmed(self):
        block = self._dialog_block("deleteDialog")
        self.assertIn('class="app-dialog"', block)
        self.assertIn('aria-labelledby="deleteTitle"', block)
        self.assertIn('aria-describedby="deleteMessage"', block)
        self.assertNotIn('role="dialog"', block, "原生 dialog 不应再补 role=dialog")
        self.assertNotIn("aria-modal", block, "原生 dialog 不应手写 aria-modal")
        self.assertIn('id="deleteMessage"', block)
        self.assertIn('id="deleteCancel"', block)
        self.assertIn('id="deleteConfirm"', block)
        open_fn = _function_block(self.src, "function openDeleteDialog(id,name){")
        self.assertIn("showModal()", open_fn)
        self.assertIn("此操作不可撤销", open_fn, "不可撤销文案被改写")
        self.assertIn("字幕转写", open_fn)
        self.assertIn("画面文字", open_fn)
        self.assertNotIn("DELETE", open_fn, "打开确认对话框不得删除")
        self.assertNotIn("fetch", open_fn)
        job = _function_block(self.src, "async function jobAction(act,id){")
        self.assertIn("openDeleteDialog(id,name)", job)
        self.assertNotIn("confirm(", job)
        submit_fn = _function_block(self.src, "async function submitDelete(){")
        self.assertIn("method:'DELETE'", submit_fn)
        self.assertIn("current===id", submit_fn)
        self.assertIn("任务已删除", submit_fn)
        self.assertIn("renderModuleStatus()", submit_fn, "删除后的状态区清理被破坏")
        self.assertIn("toast('操作失败：'+e.message,'warn')", submit_fn)
        self.assertIn('$("#deleteConfirm").onclick=submitDelete', self.src)
        self.assertIn('$("#deleteCancel").onclick=', self.src)

    def test_failure_alerts_are_replaced_by_warn_toasts(self):
        job = _function_block(self.src, "async function jobAction(act,id){")
        self.assertIn("toast('操作失败：'+e.message,'warn')", job)
        go = _arrow_block(self.src, '$("#go").onclick=async()=>{')
        self.assertIn('toast("创建失败："+e.message,\'warn\')', go)


class EntityLinkContractTest(unittest.TestCase):
    """总结实体可点击跳转：只对白名单 url 渲染外链，且链接不绑定时间点跳转。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()
        with open(os.path.join(ROOT, "web", "app.css"), encoding="utf-8") as file:
            cls.css = file.read()

    @staticmethod
    def _line(block, marker):
        return next(line for line in block.splitlines() if marker in line)

    def test_entity_chip_uses_safe_url_whitelist(self):
        chip = _function_block(self.src, "function entityChip(e, cls){")
        self.assertIn("safeUrl(e.url)", chip, "实体 url 必须先过 safeUrl 白名单")
        self.assertIn('href="${esc(target)}"', chip, "链接动作 href 写入前必须转义")
        self.assertIn('href="${esc(search)}"', chip, "搜索动作 href 写入前必须转义")
        self.assertIn('target="_blank"', chip)
        self.assertIn('rel="noopener noreferrer"', chip)
        self.assertIn('class="ent-chip ent-${type}', chip,
                      "实体容器必须沿用同一套分类样式")
        self.assertIn('class="ent-act ent-link"', chip)
        self.assertIn('class="ent-act ent-search"', chip)
        self.assertIn('class="ent-act ent-play"', chip)
        self.assertIn("const aria=label(type)+' '+name", chip,
                      "aria 文本必须保持未转义，属性写入时再统一 esc 一次")
        self.assertIn('aria-label="${esc(linkLabel)}"', chip,
                      "链接 aria-label 必须单次转义后写入")
        self.assertIn("esc(aria+'，搜索（新标签页）')", chip)
        self.assertIn("esc(aria+'，播放 '+fmt(e.t||0))", chip)
        self.assertIn('<svg class="ent-ico ent-ext"', chip)
        self.assertIn("<use href=\"#i-external\"", chip)
        self.assertIn("<use href=\"#i-search\"", chip)
        self.assertIn("<use href=\"#i-seek\"", chip)
        safe = re.search(r"const safeUrl = .*?;\n", self.src)
        self.assertIsNotNone(safe, "缺少 safeUrl 白名单")
        self.assertIn(r"/^https?:\/\/[^\s]+$/i", safe.group(0),
                      "safeUrl 必须只放行 http/https")
        self.assertNotIn("javascript", chip.lower(), "实体 chip 不得自行放行伪协议")

    def test_entity_link_never_carries_seek_binding(self):
        chip = _function_block(self.src, "function entityChip(e, cls){")
        link = self._line(chip, 'class="ent-act ent-link"')
        play = self._line(chip, 'class="ent-act ent-play"')
        self.assertNotIn("data-t", link, "链接动作带 data-t 会同时触发 seek")
        self.assertIn('data-t="${e.t||0}"', play, "播放动作必须携带时间点")
        self.assertIn('pane.querySelectorAll(".ent-play[data-t]")', self.src,
                      "seek 绑定必须只选播放动作")
        self.assertIn('$("#sumBody").querySelectorAll("[data-t]")', self.src,
                      "总结面板同样只能绑定带 data-t 的元素")

    def test_entity_action_css_keeps_chip_colors_and_icon_size(self):
        self.assertRegex(self.css, r"\.ent-act\{[^}]*text-decoration:none",
                         "实体动作应去掉下划线、沿用 chip 外观")
        self.assertRegex(self.css, r"\.ent-act\{[^}]*color:inherit",
                         "动作按钮应继承分类配色")
        self.assertRegex(self.css, r"\.ent-ico\{[^}]*width:12px",
                         "三个动作图标必须统一 12px")
        self.assertRegex(self.css, r"\.ent-act\{[^}]*width:16px",
                         "三个动作必须有统一点击区")
        self.assertRegex(self.css, r"\.ent-act\{[^}]*height:16px",
                         "三个动作点击区必须同时是 16px 高")


class EntityTypeContractTest(unittest.TestCase):
    """固定九类实体：前端类型表、中文标签与胶囊配色必须齐全，不接受自由类型。"""

    EXPECTED = ["person", "company", "ai", "tool", "term",
                "game", "music", "media", "resource"]

    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()
        with open(os.path.join(ROOT, "web", "app.css"), encoding="utf-8") as file:
            cls.css = file.read()

    def test_entity_types_are_fixed_nine_with_new_four_appended(self):
        m = re.search(r"const ENTITY_TYPES\s*=\s*\[([^\]]*)\]", self.src)
        self.assertIsNotNone(m, "缺少 ENTITY_TYPES 常量")
        types = re.findall(r"[\"']([A-Za-z]+)[\"']", m.group(1))
        self.assertEqual(types, self.EXPECTED, "实体类型必须是固定九类且顺序稳定")
        self.assertNotIn("五类", self.src, "脚本注释仍在描述旧的五类集合")

    def test_entity_labels_cover_new_four_classes(self):
        m = re.search(r"const ENTITY_LABELS\s*=\s*\{(?P<body>.*?)\};", self.src, re.S)
        self.assertIsNotNone(m, "缺少 ENTITY_LABELS 常量")
        body = m.group("body")
        for etype, label in (("game", "游戏"), ("music", "音乐"),
                             ("media", "影视书籍"), ("resource", "资料课程")):
            self.assertIn('%s:"%s"' % (etype, label), body,
                          "%s 缺少中文标签「%s」" % (etype, label))

    def test_css_has_light_and_dark_pills_for_every_entity_type(self):
        for etype in self.EXPECTED:
            self.assertRegex(self.css, r"\.ent-%s\{[^}]*background:" % etype,
                             "缺少 .ent-%s 浅色胶囊配色" % etype)
            self.assertRegex(self.css,
                             r"\[data-theme=dark\]\s+\.ent-%s\{[^}]*background:" % etype,
                             "缺少 .ent-%s 深色胶囊配色" % etype)


class NamingContractTest(unittest.TestCase):
    """命名规范化：tab 短名、设置分区、状态/平台、总结按钮与退役旧称。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as file:
            cls.html = file.read()

    def _tab(self, key):
        m = re.search(r'<div class="tab[^>]*data-tab="%s"[^>]*>(.*?)</div>' % key,
                      self.html, re.S)
        self.assertIsNotNone(m, "缺少 %s tab" % key)
        return m.group(0), re.sub(r"<[^>]+>", "", m.group(1)).strip()

    def test_tab_labels_are_short_and_descriptions_move_to_aria(self):
        expected = {"asr": ("字幕转写", "说话人"), "ocr": ("画面转写", "画面"),
                    "ent": ("关键实体", "实体")}
        for key, (label, detail) in expected.items():
            node, text = self._tab(key)
            self.assertEqual(text, label, "tab 应使用短名")
            self.assertIn('aria-label="%s：' % label, node, "tab 短名需在 aria 中保留面板说明")
            self.assertIn(detail, node, "tab 说明应包含该面板的职责关键词")
            self.assertIn("title=", node, "tab 说明还应通过 title 提供")

    def test_settings_sections_and_engine_options_use_agreed_names(self):
        for text in ("字幕转写引擎", "画面转写模型"):
            self.assertIn(text, self.html)
        for old in ("字幕转写模型", "画面识别模型", "画面文字识别", "视觉大模型增强"):
            self.assertNotIn(old, self.html, "设置页仍残留旧名称：%s" % old)
        self.assertIn('<option value="local">本地字幕转写</option>', self.html)
        self.assertIn('<option value="doubao">云端字幕转写</option>', self.html)
        self.assertIn("画面语义转写", self.html)

    def test_summary_button_switches_to_regenerate_when_summary_exists(self):
        self.assertIn('id="sumRefreshLabel"', self.html)
        self.assertIn("生成总结", self.html)
        block = _function_block(self.src, "function setSummaryButtonLabel(){")
        self.assertIn("summary&&summary.overview", block)
        self.assertIn("SUMMARY_LABEL_REDO", block)
        self.assertIn("重新生成总结", self.src)

    def test_status_and_platform_labels_use_agreed_names(self):
        status_block = self.src[self.src.index("const STATUS"):self.src.index("const ACTIVE")]
        for label in ("排队中", "下载中", "处理中", "等待确认", "已暂停", "已中断",
                      "已完成", "失败"):
            self.assertIn(label, status_block, "状态文案缺少：%s" % label)
        self.assertIn('<option value="active">进行中</option>', self.html)
        self.assertIn('<option value="done">已完成</option>', self.html)
        self.assertIn("const PLATFORM_LABELS", self.src)
        for label in ("B站", "抖音", "YouTube", "本地文件"):
            self.assertIn(label, self.src, "平台显示缺少：%s" % label)

    def test_speaker_fallback_uses_chinese_numerals(self):
        block = _function_block(self.src, "function speakerLabel(id){")
        self.assertIn("CN_NUMERALS", block)
        self.assertIn("说话人${CN_NUMERALS", block, "说话人编号应使用中文数字")

    def test_retired_visible_terms_are_gone(self):
        for token in ("画面文字识别", "画面识别模型", "字幕转写模型", "浏览器插件",
                      "语音内容与说话人", "画面文字与视觉事实", "总结提取的关键实体"):
            self.assertNotIn(token, self.html, "页面仍显示旧称：%s" % token)
        for token in ("重新识别", "检查点", "视觉事实", "语音内容", "控制台"):
            self.assertNotIn(token, self.src, "脚本仍显示旧称：%s" % token)


class StreamSequenceContractTest(unittest.TestCase):
    """SSE 事件定序：快照携带 seq，早于快照的迟到事件不得覆盖新状态。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()

    def test_snapshot_seq_is_recorded_and_stale_events_are_dropped_before_dispatch(self):
        block = _function_block(self.src, "function openStream(id, since, after){")
        self.assertIn("acceptStreamEvent(m)", block, "SSE 消息分发前缺少 seq 守卫")
        self.assertLess(block.index("acceptStreamEvent(m)"), block.index("switch(m.type)"),
                        "seq 守卫必须发生在 switch 分发之前")
        self.assertNotIn("lastSeq=Math.max(lastSeq,m.seq)", block,
                         "逐事件无条件推进游标会让迟到事件覆盖快照")
        guard = _function_block(self.src, "function acceptStreamEvent(m){")
        self.assertIn('m.type==="snapshot"', guard, "快照分支缺失")
        self.assertIn("lastSeq=seq", guard,
                      "快照携带的 seq 必须成为新游标（服务端 after>current_seq 补发时可能更低）")
        self.assertNotIn("lastSeq=Math.max(lastSeq,seq)", guard,
                         "不能用 Math.max 保留旧游标，否则新进程补发事件会被吞")
        self.assertIn("seq<=lastSeq", guard, "迟到的旧事件没有被丢弃")
        self.assertIn("STREAM_STATE_EVENTS.has(m.type)", guard,
                      "状态类事件与握手补发的一次性事件必须区分")
        self.assertIn("m.seq===null", guard, "无 seq 的补发事件应继续放行")

    def test_stream_id_change_resets_seq_cursor_before_snapshot(self):
        guard = _function_block(self.src, "function acceptStreamEvent(m){")
        self.assertIn("m.stream_id", guard, "快照缺少 stream_id 处理")
        self.assertIn("lastStreamId", guard)
        self.assertIn("lastSeq=0", guard, "stream_id 变化时必须重置 lastSeq")
        self.assertLess(guard.index("lastSeq=0"), guard.index('if(m.type==="snapshot"){'),
                        "stream_id 变化必须在快照写入新 seq 之前生效")
        self.assertRegex(self.src, r"let es\s*=\s*null,[^\n]*lastStreamId\s*=\s*null")

    def test_snapshot_contains_current_seq(self):
        """SSE 首帧快照必须携带订阅时的事件序号，供前端丢弃旧重放。"""
        import asyncio
        import json
        import sys
        import tempfile
        from unittest import mock

        for path in (ROOT, os.path.join(ROOT, "app")):
            if path not in sys.path:
                sys.path.insert(0, path)
        import db
        import events
        import main

        temp = tempfile.TemporaryDirectory(prefix="video-asr-snapshot-")
        self.addCleanup(temp.cleanup)
        old_db_path, old_base = db.DB_PATH, main.BASE
        db.DB_PATH = os.path.join(temp.name, "data", "app.db")
        main.BASE = temp.name
        self.addCleanup(lambda: (setattr(db, "DB_PATH", old_db_path),
                                 setattr(main, "BASE", old_base)))
        db.init()
        vid = db.create_video("local://snapshot-seq", "local")
        self.addCleanup(events.clear, vid)
        events.publish(vid, {"type": "stage", "stage": "字幕转写"})
        request = mock.Mock()
        request.is_disconnected = mock.AsyncMock(return_value=True)

        async def collect():
            response = await main.video_events(vid, request)
            return [chunk async for chunk in response.body_iterator]

        chunks = asyncio.run(collect())
        payloads = [json.loads(line[6:]) for chunk in chunks
                    for line in chunk.splitlines() if line.startswith("data: ")]
        self.assertEqual(payloads[0]["type"], "snapshot")
        self.assertIn("seq", payloads[0],
                      "SSE 快照缺少 seq：客户端无法丢弃早于快照的迟到事件")
        self.assertEqual(payloads[0]["seq"], events.recent(vid)[-1]["seq"],
                         "快照 seq 必须等于订阅时的最新事件序号")


class SelectionCleanupContractTest(unittest.TestCase):
    """切换任务先清空旧视图；timeline 失败显示错误并回到安全空态。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()

    def test_select_clears_old_view_before_timeline_and_recovers_on_failure(self):
        block = _function_block(self.src, "async function select(id, opts={}){")
        self.assertIn("clearSelectedTaskView()", block, "select 缺少旧视图清理入口")
        self.assertLess(block.index("clearSelectedTaskView()"), block.index("/timeline"),
                        "旧视图必须在请求时间线前清空")
        clear = _function_block(self.src, "function clearSelectedTaskView(){")
        self.assertIn("data=null", clear, "切换任务时必须丢弃上一任务的数据")
        self.assertIn("try{", block)
        self.assertIn("}catch(e){", block)
        catch = block[block.index("}catch(e){"):]
        self.assertIn("clearSelectedTaskView()", catch,
                      "timeline 失败后必须回到安全空态")
        self.assertIn("加载任务失败", catch)

    def test_row_and_search_clicks_handle_select_failures(self):
        block = _function_block(self.src, "async function loadList(){")
        self.assertGreaterEqual(
            block.count("select(el.dataset.id).catch("), 2,
            "任务行点击与键盘选中都必须 catch 选中失败")
        search = _function_block(self.src, "function renderSearchResults(){")
        self.assertIn("select(vid).", search, "搜索结果行跳转未处理选中失败")
        self.assertIn(".catch(", search)


class BrandMarkContractTest(unittest.TestCase):
    """品牌标识：64 网格 SVG 是唯一构图来源，网页 favicon 与标题共用同一文件。"""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as file:
            cls.html = file.read()
        with open(os.path.join(ROOT, "web", "brand.svg"), encoding="utf-8") as file:
            cls.svg = file.read()

    def _tags(self, name):
        tags = re.findall(r"<%s\b[^>]*>" % name, self.svg)
        self.assertTrue(tags, "brand.svg 缺少 <%s>" % name)
        return tags

    def test_svg_is_blue_rounded_badge_with_play_and_two_caption_lines(self):
        self.assertIn('viewBox="0 0 64 64"', self.svg)
        badge = [tag for tag in self._tags("rect")
                 if 'width="64"' in tag and 'height="64"' in tag]
        self.assertEqual(len(badge), 1, "徽章底应为唯一的 64×64 圆角矩形")
        self.assertIn('rx="14"', badge[0])
        self.assertRegex(badge[0], r'fill="#2563eb"')
        play = [tag for tag in self._tags("path") if "#fff" in tag]
        self.assertEqual(len(play), 1, "播放三角应为唯一白色 path")
        self.assertRegex(play[0], r'd="M\d+ \d+ \d+ \d+ \d+ \d+Z?"')
        bars = [tag for tag in self._tags("rect") if 'width="64"' not in tag]
        self.assertEqual(len(bars), 2, "双字幕线应为两条白色圆角矩形")
        for bar in bars:
            self.assertRegex(bar, r'fill="#fff"')
            self.assertIn('height="5"', bar)
            self.assertIn('rx="2.5"', bar)
        self.assertNotRegex(self.svg, r"<text[\s>]")
        self.assertNotRegex(self.svg, r"<tspan[\s>]")

    def test_index_uses_brand_svg_for_favicon_and_header_title(self):
        icon = re.search(r'<link[^>]*rel="icon"[^>]*>', self.html)
        self.assertIsNotNone(icon, "网页缺少 favicon 链接")
        self.assertIn('href="/brand.svg"', icon.group(0))
        self.assertIn('type="image/svg+xml"', icon.group(0))
        title = re.search(r"<h1[^>]*>(.*?)</h1>", self.html, re.S)
        self.assertIsNotNone(title, "网页缺少 h1")
        inner = title.group(1)
        self.assertRegex(inner, r'<img[^>]*src="/brand\.svg"')
        self.assertRegex(inner, r'alt=""')
        self.assertNotIn("style=", inner)
        self.assertIn("视频信息提取台", re.sub(r"<[^>]+>", "", inner))

    def test_brand_svg_route_serves_the_real_file(self):
        import asyncio
        import sys

        for path in (ROOT, os.path.join(ROOT, "app")):
            if path not in sys.path:
                sys.path.insert(0, path)
        import main

        async def get():
            messages = []
            request_sent = False
            response_done = asyncio.Event()

            async def receive():
                nonlocal request_sent
                if not request_sent:
                    request_sent = True
                    return {"type": "http.request", "body": b"", "more_body": False}
                # 等待响应真正结束，再回报断开；既不能忙循环，也不能提前截断文件体
                await response_done.wait()
                return {"type": "http.disconnect"}

            async def send(message):
                messages.append(message)
                if message["type"] == "http.response.body" and not message.get("more_body", False):
                    response_done.set()

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/brand.svg",
                "raw_path": b"/brand.svg",
                "query_string": b"",
                "root_path": "",
                "headers": [(b"host", b"127.0.0.1:8000")],
                "server": ("127.0.0.1", 8000),
                "client": ("127.0.0.1", 12345),
            }
            await main.app(scope, receive, send)
            return messages

        messages = asyncio.run(get())
        start = next(m for m in messages if m["type"] == "http.response.start")
        self.assertEqual(start["status"], 200)
        headers = dict(start["headers"])
        self.assertEqual(headers[b"content-type"].split(b";")[0], b"image/svg+xml")
        body = b"".join(m.get("body", b"") for m in messages
                        if m["type"] == "http.response.body")
        with open(os.path.join(ROOT, "web", "brand.svg"), "rb") as file:
            self.assertEqual(body, file.read(), "路由返回的不是 brand.svg 本体")


class AccentContrastContractTest(unittest.TestCase):
    """七套强调色在浅/深两种模式下的按钮前景对比度必须达到 4.5:1。"""

    THEMES = ("miku", "orange", "sky", "cream", "lavender", "sakura", "rose")

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "web", "app.css"), encoding="utf-8") as file:
            cls.css = file.read()

    @staticmethod
    def _rule_body(css, selector):
        match = re.search(r"(?m)^" + re.escape(selector) + r"\s*\{([^}]*)\}", css)
        if not match:
            raise AssertionError("缺少主题规则 %s" % selector)
        return match.group(1)

    @staticmethod
    def _token(body, name):
        match = re.search(r"--" + re.escape(name) + r"\s*:\s*(#[0-9a-fA-F]{6})", body)
        if not match:
            raise AssertionError("缺少颜色令牌 --%s" % name)
        return match.group(1)

    @staticmethod
    def _rgb(value):
        value = value.lstrip("#")
        return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))

    @classmethod
    def _luminance(cls, value):
        channels = []
        for channel in cls._rgb(value):
            channel = channel / 255
            channels.append(channel / 12.92 if channel <= 0.04045
                            else ((channel + 0.055) / 1.055) ** 2.4)
        red, green, blue = channels
        return 0.2126 * red + 0.7152 * green + 0.0722 * blue

    @classmethod
    def _contrast(cls, foreground, background):
        high, low = sorted((cls._luminance(foreground), cls._luminance(background)),
                           reverse=True)
        return (high + 0.05) / (low + 0.05)

    def test_accent_and_hover_deep_keep_button_text_at_least_4_5_to_1(self):
        for mode, selector in (
                ("light", '[data-accent="%s"]'),
                ("dark", '[data-theme="dark"][data-accent="%s"]')):
            for key in self.THEMES:
                body = self._rule_body(self.css, selector % key)
                accent = self._token(body, "accent")
                deep = self._token(body, "accent-deep")
                foreground = self._token(body, "accent-fg")
                with self.subTest(mode=mode, theme=key, state="default"):
                    ratio = self._contrast(accent, foreground)
                    self.assertGreaterEqual(ratio, 4.5,
                                            "%s/%s 默认按钮对比度仅 %.2f:1" %
                                            (mode, key, ratio))
                with self.subTest(mode=mode, theme=key, state="hover"):
                    ratio = self._contrast(deep, foreground)
                    self.assertGreaterEqual(ratio, 4.5,
                                            "%s/%s hover 按钮对比度仅 %.2f:1" %
                                            (mode, key, ratio))

    def test_accent_foreground_is_dark_in_both_modes(self):
        for mode, selector in (
                ("light", '[data-accent="%s"]'),
                ("dark", '[data-theme="dark"][data-accent="%s"]')):
            for key in self.THEMES:
                foreground = self._token(self._rule_body(self.css, selector % key),
                                         "accent-fg")
                self.assertLess(self._luminance(foreground), 0.2,
                                "%s/%s 的按钮前景不够深" % (mode, key))

    def test_every_theme_has_a_light_tint_and_a_dark_tint(self):
        for mode, selector in (
                ("light", '[data-accent="%s"]'),
                ("dark", '[data-theme="dark"][data-accent="%s"]')):
            for key in self.THEMES:
                body = self._rule_body(self.css, selector % key)
                self.assertNotEqual(self._token(body, "accent-weak"),
                                    self._token(body, "accent"))
                self.assertNotEqual(self._token(body, "accent-deep"),
                                    self._token(body, "accent"))

    def test_accent_ink_stays_readable_on_panels_and_tints(self):
        for mode, selector, surface in (
                ("light", '[data-accent="%s"]', "#ffffff"),
                ("dark", '[data-theme="dark"][data-accent="%s"]', "#161b22")):
            for key in self.THEMES:
                body = self._rule_body(self.css, selector % key)
                ink = self._token(body, "accent-ink")
                for background in (surface, self._token(body, "accent-weak")):
                    ratio = self._contrast(ink, background)
                    self.assertGreaterEqual(
                        ratio, 4.5,
                        "%s/%s 的文字强调色在 %s 上仅 %.2f:1" %
                        (mode, key, background, ratio))


class DeletedCleanupContractTest(unittest.TestCase):
    """SSE deleted 与本地删除共用清理：含横幅、播放器与总结计数。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()

    def test_deleted_cleanup_is_shared_and_stops_player_and_banner(self):
        helper = _function_block(self.src, "function clearDeletedTaskView(reason){")
        for token in ('$("#banner").classList.remove("show")',
                      '$("#bannerText").textContent=""',
                      'removeAttribute("src")',
                      ".pause()",
                      '$("#sumState").textContent=""',
                      "$(\"#pane\").innerHTML"):
            self.assertIn(token, helper, "删除清理缺少：%s" % token)
        submit = _function_block(self.src, "async function submitDelete(){")
        self.assertIn("clearDeletedTaskView(", submit, "本地删除未走共享清理")
        deleted = _function_block(self.src, "function onDeleted(id){")
        self.assertIn("clearDeletedTaskView(", deleted, "SSE deleted 未走共享清理")
        self.assertNotIn("current=null", deleted, "清理逻辑不应在两条路径里各自复制")


class InputIdentityAndModelPickerContractTest(unittest.TestCase):
    """链接/搜索输入的身份语义、密钥身份区分与服务商/模型选择契约。"""

    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as file:
            cls.html = file.read()

    def _tag(self, tag, element_id):
        match = re.search(r"<%s[^>]*id=\"%s\"[^>]*>" % (tag, re.escape(element_id)),
                          self.html)
        self.assertIsNotNone(match, "缺少 <%s id=\"%s\">" % (tag, element_id))
        return match.group(0)

    def _handler(self, marker):
        start = self.src.index(marker)
        end = self.src.index("\n});", start) + 4
        return self.src[start:end]

    def test_url_input_uses_url_semantics_without_password_or_history_affordance(self):
        tag = self._tag("input", "url")
        self.assertIn('type="url"', tag)
        self.assertIn('inputmode="url"', tag)
        self.assertIn('autocomplete="off"', tag)
        self.assertIn('autocorrect="off"', tag)
        self.assertIn('autocapitalize="none"', tag)
        self.assertIn('spellcheck="false"', tag)
        self.assertIn('name="url"', tag)
        self.assertNotIn("password", tag.lower(),
                         "视频链接框不得被密码管理器识别为密码或历史字段")

    def test_task_and_result_search_disable_history_and_submit_on_enter_only(self):
        for element_id in ("taskSearch", "search"):
            tag = self._tag("input", element_id)
            self.assertIn('type="search"', tag)
            self.assertIn('autocomplete="off"', tag)
            self.assertIn('autocorrect="off"', tag)
            self.assertIn('autocapitalize="none"', tag)
            self.assertIn('spellcheck="false"', tag)
            self.assertNotIn("name=", tag,
                             "%s 不应带 name，避免浏览器把搜索词写入表单历史" % element_id)
        result = self._handler('$("#search").addEventListener("keydown"')
        self.assertIn("preventDefault()", result)
        self.assertIn("doSearch()", result)
        task = self._handler('$("#taskSearch").addEventListener("keydown"')
        self.assertIn("preventDefault()", task)
        self.assertIn("loadList()", task)

    def test_summary_and_doubao_keys_have_distinct_names_labels_and_current_password(self):
        summary = self._tag("input", "setKey")
        doubao = self._tag("input", "setAsrKey")
        self.assertIn('name="summary_api_key"', summary)
        self.assertIn('name="doubao_api_key"', doubao)
        self.assertNotEqual(summary, doubao)
        for tag in (summary, doubao):
            self.assertIn('type="password"', tag)
            self.assertIn('autocomplete="current-password"', tag,
                          "密钥框必须保留密码管理器可识别的 current-password")
            self.assertNotIn('name="url"', tag,
                             "密钥不得串成视频 URL 字段")
        self.assertIn('<label for="setKey">AI 总结 API Key</label>', self.html)
        self.assertIn('<label for="setAsrKey">豆包 API Key</label>', self.html)
        self.assertIn("AI 总结密钥说明", self.html)
        self.assertIn("豆包密钥说明", self.html)

    def test_provider_and_model_controls_use_selects_and_manual_relay_entry(self):
        provider = self._tag("select", "setProvider")
        model = self._tag("select", "setModel")
        self.assertIn('name="provider"', provider)
        self.assertIn('name="model"', model)
        self.assertIn('id="setModelFetch"', self.html)
        self.assertIn("获取模型列表", self.html)
        manual = self._tag("input", "setModelManual")
        self.assertIn('autocomplete="off"', manual)
        self.assertIn('spellcheck="false"', manual)
        self.assertIn('id="setModelAdd"', self.html)
        self.assertIn("手动添加模型 ID", self.html)

    def test_provider_presets_are_fetched_and_include_domestic_providers(self):
        self.assertIn('api("/api/providers")', self.src,
                      "服务商下拉必须从 GET /api/providers 读取预设")
        for label in ("DeepSeek", "月之暗面", "智谱", "通义千问", "火山方舟", "硅基流动"):
            self.assertIn(label, self.src, "缺少国产服务商预设：%s" % label)
        self.assertIn("function normalizeProviders(", self.src)
        self.assertIn("function renderProviderOptions(", self.src)
        handler = self._handler('$("#setProvider").addEventListener("change"')
        self.assertIn('$("#setBase").value=preset.api_base', handler,
                      "切换服务商必须自动填 API 地址")
        self.assertIn("setModelOptions(", handler,
                      "切换服务商必须自动填默认主模型")
        init = _function_block(self.src, "async function loadSettings(){")
        self.assertIn("renderProviderOptions(", init)
        self.assertIn("setModelValue(", init,
                      "初始化必须保留已保存的自定义模型")
        self.assertNotIn('dispatchEvent(new Event("change"))', init,
                         "初始化不得触发切换默认值，否则会覆盖已保存的自定义配置")

    def test_summary_draft_and_test_connection_carry_the_typed_key(self):
        draft = _function_block(self.src, "function summaryDraft(){")
        self.assertIn('$("#setKey").value.trim()', draft,
                      "summaryDraft 必须读取输入框中的密钥草稿")
        self.assertIn("values.api_key=key", draft,
                      "非空草稿密钥应随 summaryDraft 提交")
        start = self.src.index('$("#setTest").onclick=()=>withDisabled("#setTest",async()=>{')
        test = self.src[start:self.src.index("\n});", start) + 4]
        self.assertIn('"/api/settings/test"', test)
        self.assertIn("values:summaryDraft()", test,
                      "测试连接必须提交包含密钥草稿的统一 values")

    def test_model_list_is_requested_only_on_click_with_the_current_draft(self):
        self.assertEqual(self.src.count("/api/settings/models"), 1,
                         "模型列表接口只允许在显式点击路径中出现")
        block = _arrow_block(self.src, '$("#setModelFetch").onclick=()=>withDisabled("#setModelFetch",async()=>{')
        self.assertIn('method:"POST"', block)
        self.assertIn('"/api/settings/models"', block)
        self.assertIn("const values=summaryDraft()", block)
        self.assertIn("values.api_key", block,
                      "获取模型列表应提交当前输入框中的密钥草稿")
        self.assertIn("JSON.stringify({values})", block)
        self.assertIn("raw.ok===false", block,
                      "后端 ok:false 的具体错误必须转成 toast")
        self.assertIn("raw.error", block)
        self.assertIn("setModelOptions(", block)
        self.assertIn("normalizeModelIds(", block)
        self.assertIn("toast(", block, "获取模型结果必须走 toast")
        add = _arrow_block(self.src, '$("#setModelAdd").onclick=()=>{')
        self.assertIn("setModelValue(", add)
        self.assertIn("toast(", add, "手动添加模型结果必须走 toast")

    def test_model_css_keeps_tools_inline_without_feedback_rows(self):
        with open(os.path.join(ROOT, "web", "app.css"), encoding="utf-8") as file:
            css = file.read()
        self.assertRegex(css, r"\.field-inline\{[^}]*display:flex")
        self.assertRegex(css, r"\.field-inline input\{[^}]*flex:1")
        self.assertRegex(css, r"#setModelFetch\{[^}]*width:100%")
        for element_id in ("modelMsg", "providerMsg", "setModelMsg"):
            self.assertNotIn('id="%s"' % element_id, self.html,
                             "模型/服务商反馈应使用 toast，不得新增文档流提示行")


if __name__ == "__main__":
    unittest.main()
