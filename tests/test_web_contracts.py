# -*- coding: utf-8 -*-
"""前端契约回归：请求代次守卫生效、SSE 事件隔离、错误体解析。

项目无前端测试框架，因此对 web/app.js 做静态契约断言：不联网、不启动服务、
不读写真实配置或数据库。断言只锁定行为特征，不约束具体排版。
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
        block = _function_block(self.src, "async function select(id){")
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
        self.assertIn("data.entities=[]", block)
        self.assertIn("data.llm_entities=[]", block)
        self.assertIn('$("#sumBody").innerHTML', block)
        self.assertIn('$("#sumModel").textContent', block)
        # catch 分支必须刷新列表，恢复按钮与任务状态
        catch = block[block.index("catch(e)"):]
        self.assertIn("loadList()", catch)

    def test_reprocess_clears_ocr_entities_summary_and_reconnects(self):
        block = _function_block(self.src, "async function jobAction(act,id){")
        m = re.search(
            r"act\s*===\s*['\"]reprocess['\"]\s*\)\s*\{(?P<body>.*?)\}\s*else\s+if\s*\(\s*act\s*===\s*['\"]del['\"]",
            block, re.S)
        self.assertIsNotNone(m, "reprocess 分支缺失")
        body = m.group("body")
        self.assertIn("data.ocr=[]", body)
        self.assertIn("data.entities=[]", body)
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
            r"if\s*\(\s*act\s*===\s*['\"]pause['\"]\s*\)\s*\{(?P<body>.*?)\}\s*else\s+if\s*\(\s*act\s*===\s*['\"]ocr['\"]",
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

    def test_summary_skipped_shows_pending_and_watches(self):
        block = _function_block(self.src, "function onSummary(m){")
        branch = re.search(
            r"else\s+if\s*\(\s*m\.status\s*===\s*['\"]skipped['\"]\s*\)\s*\{(?P<body>[^}]*)\}",
            block, re.S)
        self.assertIsNotNone(branch, "skipped 分支缺失")
        body = branch.group("body")
        self.assertIn("showSummaryPending()", body)
        self.assertIn("watchSummary(m.id)", body)
        self.assertNotIn("loadSummary()", body)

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


class ObservabilityContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = _read_source()

    def test_ocr_pane_distinguishes_pending_failure_partial_and_skipped(self):
        block = _function_block(self.src, "function renderPane(){")
        self.assertIn("data.video.ocr_status", block)
        for text in ("正在识别", "画面识别失败", "部分", "已关闭", "未识别到画面文字"):
            self.assertIn(text, block)
        self.assertIn("ocr_error", block)

    def test_ocr_status_event_is_scoped_and_rerenders_ocr_tab(self):
        block = _function_block(self.src, "function onOcrStatus(m){")
        self.assertIn("current!==m.id", block)
        self.assertIn("data.video.ocr_status=m.status", block)
        self.assertIn("data.video.ocr_error", block)
        self.assertIn("tab==='ocr'", block)
        self.assertIn("case 'ocr_status':onOcrStatus(m)", self.src)

    def test_stage_timings_have_summary_and_full_title(self):
        self.assertIn("function stageTimingSummary(", self.src)
        block = _function_block(self.src, "async function loadList(){")
        self.assertIn("stageTimingSummary(v)", block)
        self.assertIn('$("#stageText").title=', block)

    def test_stage_text_announces_without_moving_focus(self):
        with open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8") as file:
            html = file.read()
        self.assertRegex(html, r'id="stageText"[^>]*role="status"[^>]*aria-live="polite"')


if __name__ == "__main__":
    unittest.main()
