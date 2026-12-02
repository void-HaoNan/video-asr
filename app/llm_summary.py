# -*- coding: utf-8 -*-
"""大模型总结：字幕转写 + 画面文字 + 画面语义 + 规则候选 + 联网资料 → 结构化中文纪要。

抽取策略参考：
- UIE（ACL 2022）：用固定 schema 约束实体类型；
- GPT-NER（NAACL 2023）：生成结果必须回到原文做 self-verification；
- LLM-as-a-Judge：对每项结果打 0-100 分，过滤低分、突出核心信息。

支持 DeepSeek / 任意 OpenAI 兼容接口。失败时抛 SummarizeError，由调用方记录。
"""
import hashlib
import json
import os
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import db
import entity_merge
import http_redirect
import websearch

# 步骤7：总结并发锁——同一视频同时只允许一次总结（手动+自动共用），防重复扣费
_summary_locks = {}
_summary_locks_guard = threading.Lock()


def summary_lock(vid):
    with _summary_locks_guard:
        lock = _summary_locks.get(vid)
        if lock is None:
            lock = threading.Lock()
            _summary_locks[vid] = lock
        return lock


def forget_lock(vid):
    """任务删除/重处理后清空该视频的总结锁，避免锁表无限增长。

    与 control.forget / events.forget 一致：删除后不再有该视频的新总结，
    因此即使旧总结仍在途也直接移除登记，在途调用方继续持有原锁直到释放。
    """
    with _summary_locks_guard:
        _summary_locks.pop(vid, None)

MIN_ENTITY_SCORE = 50
MIN_HIGHLIGHT_SCORE = 45

# 固定实体类别：只认这九类。模型输出其他 type 一律回退 term，不做自动分类，
# 也不把类型集合交给模型自由生成。
ENTITY_TYPES = ("person", "company", "ai", "tool", "term",
                "game", "music", "media", "resource")

# 总结输入指纹的 schema 版本前缀：实体与工具合并为单一通道后递增。
# v4 起实体身份按 (type, 规范化名称) 去重并保留同名多角色；旧缓存因指纹
# 变化在下一次 summarize 时重算（只在用户/流水线实际发起总结时，不自动触发）。
SUMMARY_SCHEMA_VERSION = "entity-unified-v4"

# 实体链接只保留明确可渲染的 http(s) 地址；超长或伪协议一律存空字符串。
ENTITY_URL_MAX_LEN = 500
ENTITY_URL_RE = re.compile(r"^https?://[^\s<>\"'`]+$", re.IGNORECASE)
_ENTITY_URL_STRIP = " \t\r\n\"'`“”‘’<>《》"

# 全文能放入单次请求时不做 Map，避免短句很多但实际字数很少的视频被无谓压缩。
# 分层阈值按字幕转写 + 画面文字 + 画面语义的总条目数与总字符数判断；任一超出即分层。
LAYER_SEG_THRESHOLD = 600
LAYER_CHAR_THRESHOLD = 20000     # 三通道合计字符预算（留出系统提示词与输出空间）
CHUNK_CHARS = 9000               # 单片字符预算（保守，避免超上下文）
MAX_CHUNKS = 24                  # 片数上限，防止超长视频调用次数失控
REDUCE_CHAR_BUDGET = 28000       # Reduce 输入内容上限；分层合成与降级采样共用

# Map 阶段：从单片提取要点/实体/章节候选的轻量 prompt
CHUNK_SYSTEM_PROMPT = """你是视频内容分析助手。你会收到一段视频片段：带时间戳的字幕转写，可能还有同一时间窗的画面文字和画面语义（有些视频没有字幕转写，只有画面内容）。请从这一段中提取核心信息，输出严格 json：
{
  "highlights": [{"text":"要点（原话或准确转述）","t":秒数,"score":0-100}],
  "chapters": [{"title":"小标题","summary":"本段在讲什么","t":秒数,"score":0-100}],
  "entities": [{"type":"person|company|ai|tool|term|game|music|media|resource","name":"专名","context":"如何被介绍","evidence":"原文短句","t":秒数,"score":0-100,"url":""}],
  "digest": "本段150字以内的摘要"
}
要求：只依据本段字幕转写与画面内容，不要编造；evidence 必须是本段原文短句；type 只能取固定九类之一——person（人物）、company（公司/组织）、ai（模型/算法/AI 能力本身）、tool（可安装/运行/调用的软件、开源项目、框架、SDK、语言运行时、平台）、term（被定义或反复讨论的术语/概念/方法）、game（游戏）、music（音乐）、media（影视书籍）、resource（资料课程）；不得自造类型，无法归类时用 term。工具不再单独输出 tools：视频里实际演示或重点介绍的工具，作为 type=tool 的实体输出。同一名称在同一类型下只输出一次；同一名称承担不同角色时（例如 DeepSeek 作为公司是 company、作为模型是 ai）按角色分别输出，但同一类型内不要重复。url 仅在该名称对应明确官网、项目主页或资料页时填写完整的 http/https 链接，否则为空字符串；每段最多 6 条要点、6 个实体、3 个章节；分数 0-100。只输出 json，不要解释。"""


class SummarizeError(Exception):
    pass


# step34 P2：把大模型原始错误映射成用户看得懂的中文。
# 常见错误识别原因并给操作建议；未知错误给统一友好文案 + 可折叠详情。
def friendly_error(raw):
    s = str(raw or "")
    low = s.lower()
    if any(k in low for k in ("insufficient_balance", "insufficient balance", "余额不足", "insufficient_quota")):
        return "API 余额不足，请充值或更换 Key 后重试｜详情：" + s[:300]
    if any(k in low for k in ("invalid_api_key", "invalid api key", "authentication", "unauthorized",
                              "incorrect api key", "401")):
        return "API Key 无效或已过期，请在设置中检查｜详情：" + s[:300]
    if any(k in low for k in ("rate_limit", "rate limit", "too many requests", "429")):
        return "调用过于频繁，请稍后再试｜详情：" + s[:300]
    if any(k in low for k in ("timeout", "timed out", "超时")):
        return "请求超时，请稍后重试｜详情：" + s[:300]
    if any(k in low for k in ("model does not exist", "model_not_found", "unknown model", "模型不存在")):
        return "模型名不存在或当前服务商不支持，请在设置中更换有效的模型 ID｜详情：" + s[:300]
    if "未配置 API Key" in s:
        return s
    return "生成失败，请检查 API 配置或稍后重试｜详情：" + s[:300]


SYSTEM_PROMPT = """你是一位严谨的视频内容分析师。你会收到视频标题、标签、字幕转写全文、画面文字、带帧证据的画面语义、规则抽取的候选实体，以及可选的联网检索资料。请生成一份结构化中文纪要。

铁律：
1. 只依据视频字幕转写与画面内容作答；联网资料仅用于校正专名的拼写、全称与背景，不得据此编造视频里没提到的观点、数据或结论。
2. 实体抽取采用「证据优先」原则（self-verification）：
   - 只输出视频里明确提到且被展开介绍/演示的专名；一闪而过的词、网址里的词、水印/字幕噪声、你自己凭常识想到的名字一律不要输出。
   - 每个实体必须给出 evidence：从字幕转写或画面文字里原样摘取的短句（不要改写、不要杜撰），并给出首次出现秒数 t。
   - 每个实体可带 url：仅当该名称对应明确的官网、项目主页或权威资料页时填写完整 http/https 链接；分层候选里已给出 url 的可原样沿用。不确定、只有搜索结果或需要猜测域名时一律留空字符串，不得编造网址，也不得输出 javascript:、data: 等非 http(s) 链接。
   - 若视频没有重点介绍某类，该类就返回空数组 []。例如没有介绍人物，person 必须是 []；没有提到公司，company 必须是 []。宁缺毋滥。
   - 固定九类，按「视频里实际指称的对象」判定，不按技术属性猜：
     person（人物）、company（公司/组织）、game（游戏）、music（音乐）、media（影视书籍/番剧/节目）、resource（资料课程/教程/文档）；
     ai 只给模型、算法或 AI 能力本身（如 GPT-4、Claude、Whisper 模型能力、Transformer、RAG）；
     tool 给可安装/可运行/可调用的软件、开源项目、框架、SDK、语言运行时、平台、云服务（如 Python、VS Code、Whisper 仓库、FunASR、WorkBuddy、剪映、OBS）；
     term 只给视频里被定义、解释或反复讨论的术语/概念/方法/指标；「模型、函数、程序、工具、平台、数据」这类泛化名词单独出现时不要作为实体。
   - 同一名称在同一类型下只输出一次；同一名称如果确实承担不同角色（例如 DeepSeek 作为公司是 company、作为模型是 ai），应按角色分别输出，不要按固定优先级只留一个类型，也不要另外输出 tools。工具是 type=tool 的实体，由实体列表统一承载。
   - 每类去重，总数不超过 12；其中 term 最多 4 条。
3. 每个实体、要点、章节都要给 score（整数 0-100）：90-100=核心且反复讲解；70-89=重点介绍；50-69=有提及；低于 50 不要输出。用分数突出重要信息、忽略次要信息；泛化名词的分数不得高于同视频的具体专名。
4. highlights 为 3-8 条要点，每条 {text, t, score}，t 为对应秒数。
5. chapters 为 3-8 个章节，每条 {title, summary, t, score}，按时间顺序。
6. takeaways 为 2-5 条可执行的结论或行动项（数组字符串）。
7. overview 为 150-300 字全文概要。

示例（只用于理解边界，不要照抄）：
- 视频比较 DeepSeek Harness 与 DeepSeek：DeepSeek 作为公司时是 company，作为模型时是 ai；Harness 是可运行的工具/项目，type=tool。
- 视频用 Whisper、FunASR 做字幕转写：两者都是可安装的开源项目，type=tool；不要再写一条「AI Whisper」，也不要另开工具清单。
- 视频讲 Agent、RAG 的概念：被解释时 type=term；如果讲的是某个具体 Agent 产品，type=tool 或 ai，按对象本身判定。
- 视频只顺口说「这个模型很好」：不要因为出现「模型」就输出 term。

只输出严格 json，不要 markdown 代码块，不要任何解释文字。JSON 结构：
{
  "overview": "string",
  "highlights": [{"text":"...","t":0,"score":0}],
  "chapters": [{"title":"...","summary":"...","t":0,"score":0}],
  "entities": [{"type":"person|company|ai|tool|term|game|music|media|resource","name":"...","context":"...","evidence":"...","t":0,"score":0,"url":""}],
  "takeaways": ["..."]
}"""


def _resolve_config(overrides=None):
    s = db.get_settings()
    def value(key):
        if overrides is not None and key in overrides:
            return overrides[key]
        return db.get_setting(key, "")
    api_key = value("api_key") or os.environ.get("DEEPSEEK_API_KEY", "")
    base = (value("api_base") or s["api_base"]).rstrip("/")
    model = value("model") or s["model"]
    provider = value("provider") or s["provider"]
    return base, api_key, model, provider


_LLM_MAX_REDIRECTS = http_redirect.DEFAULT_MAX_REDIRECTS

# 兼容旧内部名称：实际实现已统一收敛到 http_redirect。
_LlmRedirectRefused = http_redirect.RedirectRefused
_LlmTooManyRedirects = http_redirect.TooManyRedirects
_llm_url_origin = http_redirect.url_origin
_llm_next_request = http_redirect.next_redirect_request


def _llm_open_same_origin(request, timeout, max_redirects=_LLM_MAX_REDIRECTS):
    """手动跟随同源重定向，跨主机/协议降级立即拒绝，避免 Authorization 泄漏。"""
    return http_redirect.open_same_origin(request, timeout, max_redirects)


def _call_llm(messages, timeout=180, json_mode=True, config=None):
    base, api_key, model, provider = _resolve_config(config)
    if not api_key:
        raise SummarizeError("未配置 API Key：请在右上角设置中填写，或设置环境变量 DEEPSEEK_API_KEY")
    url = base + "/chat/completions" if not base.endswith("/chat/completions") else base
    payload = {
        "model": model,
        "messages": messages,
        # kimi-k3.1-pro 只接受 temperature=1；其他兼容接口保持原有低随机性默认值。
        "temperature": 1 if model.strip().lower() == "kimi-k3.1-pro" else 0.2,
        "max_tokens": 8000,
    }
    # DeepSeek 要求 json_object 模式下 prompt 必须含 "json" 字样，否则 400
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    # API Key 只随第一跳发送，绝不进入 urllib 会自动复制的普通头。
    req.add_unredirected_header("Authorization", f"Bearer {api_key}")
    try:
        with http_redirect.open_same_origin(req, timeout) as r:
            data = json.load(r)
    except _LlmRedirectRefused:
        raise SummarizeError("大模型接口要求重定向到其他主机或降级协议，"
                             "已拒绝发送 API Key；请直接填写最终 API 地址")
    except _LlmTooManyRedirects:
        raise SummarizeError("大模型接口重定向次数过多，请直接填写最终 API 地址")
    except Exception as e:
        detail = ""
        if hasattr(e, "read"):
            try:
                detail = e.read().decode("utf-8", "ignore")[:300]
            except Exception:
                pass
        raise SummarizeError(f"大模型调用失败：{type(e).__name__} {detail or str(e)[:200]}")
    try:
        content = data["choices"][0]["message"]["content"]
    except Exception:
        raise SummarizeError("大模型返回格式异常：" + str(data)[:200])
    content = content.strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\s*", "", content)
        content = re.sub(r"\s*```$", "", content)
    return content, model, provider


def _norm(s):
    """归一化：忽略大小写、空白和常见标点，便于原文证据比对。"""
    s = re.sub(r"[\s\u3000]+", "", str(s or "").lower())
    return re.sub(r"[，。；、,.!！?？:：\"'`“”‘’()（）\[\]【】<>《》\-_/\\]", "", s)


def _asr_line(seg):
    return f"[{int(seg['start'])}s] {seg.get('text','')}"


def _ocr_line(block):
    return f"[{int(block['start'])}s] {block.get('text','')}"


def _visual_line(block):
    return (f"[{int(block['start'])}s] {block.get('text','')}"
            + (f"（画面原文：{block.get('verbatim')}）" if block.get("verbatim") else "")
            + f"（帧：{block.get('frame','')}）")


def _line_for(kind, item):
    if kind == "asr":
        return _asr_line(item)
    if kind == "ocr":
        return _ocr_line(item)
    return _visual_line(item)


def normalize_entity_url(raw):
    """把模型给出的实体链接收敛成可直接渲染的 http(s) 地址。

    去掉首尾空白、引号（含中文引号）与尖括号；只接受完整的 http/https 链接，
    长度上限 ENTITY_URL_MAX_LEN。空值、伪协议（javascript:/data: 等）与超长值
    一律返回空字符串，绝不把不可信内容写进 href。
    """
    s = str(raw or "").strip().strip(_ENTITY_URL_STRIP).strip()
    if not s or len(s) > ENTITY_URL_MAX_LEN:
        return ""
    return s if ENTITY_URL_RE.match(s) else ""


def _safe_t(value):
    """模型给的时间戳不可信：字符串、非法值或容器一律回退 0 秒，避免单片合成报废。"""
    try:
        seconds = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    if seconds != seconds or seconds in (float("inf"), float("-inf")):
        return 0.0
    return seconds


def _entity_candidate_line(e):
    """Reduce 的实体候选行：带 url 时一起传下去，避免分层路径丢链接。"""
    line = (f"{e.get('type','term')}|{str(e.get('name',''))[:40]}|"
            f"{str(e.get('evidence',''))[:80]}@{int(_safe_t(e.get('t')))}s")
    url = normalize_entity_url(e.get("url"))
    return f"{line}|url={url}" if url else line


SEARCH_ENTITY_TYPES = ("company", "ai", "tool")
SEARCH_QUERY_LIMIT = 3


def _search_queries(entities, asr_text="", limit=SEARCH_QUERY_LIMIT):
    """把实体转成联网检索查询：公司/模型/工具优先，中英文一视同仁。

    规则抽取的实体只有 link/term/method，永远进不了检索；分层总结的 Map
    实体与 LLM 实体才是真实可检索的专名。按分数优先并去重，英语单词兜底。
    """
    seen, candidates = set(), []
    for entity in entities or []:
        if not isinstance(entity, dict):
            continue
        if str(entity.get("type") or "").lower() not in SEARCH_ENTITY_TYPES:
            continue
        name = str(entity.get("name") or entity.get("value") or "").strip()
        if not (2 <= len(name) <= 30):
            continue
        key = entity_merge.canonical_name(name)
        if not key or key in seen:
            continue
        seen.add(key)
        candidates.append((_score(entity.get("score"), 60), name))
    candidates.sort(key=lambda item: -item[0])
    queries = [name for _, name in candidates[:limit]]
    if queries:
        return queries
    for word in re.findall(r"[A-Z][A-Za-z0-9\-]{2,15}", (asr_text or "")[:3000]):
        key = entity_merge.canonical_name(word)
        if not key or key in seen:
            continue
        seen.add(key)
        queries.append(word)
        if len(queries) >= limit:
            break
    return queries


def input_digest(timeline):
    """总结输入指纹：字幕转写/画面文字/画面语义三通道的条目数、时间与文本内容。

    缓存校验只有拿它和当前输入逐一比对，才能发现「字幕转写段数没变、但画面文字
    或画面语义已被重新处理改写」的旧总结；画面语义通道连 verbatim 原文一起计入。
    指纹以 SUMMARY_SCHEMA_VERSION 开头：总结 schema 或字段语义变化时递增版本，
    旧缓存因指纹不同自动重新生成。返回 16 进制 SHA1 字符串。
    """
    h = hashlib.sha1()
    h.update(f"schema:{SUMMARY_SCHEMA_VERSION}\n".encode("utf-8"))
    for kind, key in (("asr", "segments"), ("ocr", "ocr"), ("visual", "visual")):
        items = timeline.get(key) or []
        h.update(f"{kind}:{len(items)}\n".encode("utf-8"))
        for item in items:
            try:
                start = float(item.get("start") or 0)
            except (TypeError, ValueError):
                start = 0.0
            h.update(f"{start:.3f}".encode("utf-8"))
            h.update(b"\x1f")
            h.update(str(item.get("text") or "").encode("utf-8"))
            if kind == "visual":
                h.update(b"\x1f")
                h.update(str(item.get("verbatim") or "").encode("utf-8"))
            h.update(b"\x1e")
    return h.hexdigest()


def _split_chunks(segs, ocrs, visual=None):
    """把字幕转写/画面文字/画面语义按时间轴合并，再按字符预算切片。

    三个通道都进入 Map：每片同时携带该时间窗内的字幕转写、画面文字与画面语义；
    纯画面（无字幕转写）视频同样可以切片分层。
    返回 [(seg_text, ocr_text, visual_text, t_start), ...]
    """
    items = []
    for seg in segs:
        items.append((int(seg["start"]), 0, "asr", seg))
    for block in ocrs or []:
        items.append((int(block["start"]), 1, "ocr", block))
    for block in visual or []:
        items.append((int(block["start"]), 2, "visual", block))
    if not items:
        return []
    items.sort(key=lambda item: (item[0], item[1]))

    def pack(budget):
        groups, cur, cur_len = [], [], 0
        for item in items:
            line_len = len(_line_for(item[2], item[3])) + 1
            if cur and cur_len + line_len > budget:
                groups.append(cur)
                cur, cur_len = [], 0
            cur.append(item)
            cur_len += line_len
        if cur:
            groups.append(cur)
        return groups

    total = sum(len(_line_for(kind, item)) + 1 for _, _, kind, item in items)
    budget = max(CHUNK_CHARS, -(-total // MAX_CHUNKS))
    groups = pack(budget)
    # 贪心装箱可能因每片尾部浪费多出 1-2 片，逐步放大预算直到片数真正受控。
    while len(groups) > MAX_CHUNKS:
        budget = int(budget * 1.2) + 1
        groups = pack(budget)

    out = []
    for group in groups:
        seg_text = "\n".join(_asr_line(item) for _, _, kind, item in group if kind == "asr")
        ocr_text = "\n".join(_ocr_line(item) for _, _, kind, item in group if kind == "ocr")
        visual_text = "\n".join(_visual_line(item) for _, _, kind, item in group if kind == "visual")
        out.append((seg_text, ocr_text, visual_text, group[0][0]))
    return out


def _uniform_sample_text(segs):
    """降级路径：按字符预算均匀降低采样密度，首尾必含，不再硬切掉结尾。"""
    if not segs:
        return ""
    max_chars = 28000
    marker = "\n…（降级采样，已截断）"

    def render(max_lines):
        # 向上取整，保证不会因 floor 导致实际行数大幅超过 max_lines。
        step = max(1, (len(segs) + max_lines - 1) // max_lines)
        picked = segs[::step]
        if picked[-1] is not segs[-1]:
            picked.append(segs[-1])
        return "\n".join(f"[{int(s['start'])}s] {s.get('text','')}" for s in picked)

    max_lines = min(600, len(segs))
    text = render(max_lines)
    if len(text) <= max_chars:
        return text
    # 逐轮减少 20%，保持全时间轴均匀覆盖；marker 也计入总字符预算。
    while max_lines > 2 and len(text) + len(marker) > max_chars:
        max_lines = max(2, int(max_lines * 0.8))
        text = render(max_lines)
    if len(text) + len(marker) <= max_chars:
        return text + marker
    # 极端情况下首尾两条本身就超预算：分别保留开头与结尾，仍不得丢尾段。
    budget = max_chars - len(marker) - 1
    half = budget // 2
    return text[:half] + "\n" + text[-(budget - half):] + marker


def _sample_items(items, max_chars, marker):
    """按条目均匀采样（首尾必含），超字符预算时继续降低密度。"""
    if not items:
        return ""

    def render(max_lines):
        step = max(1, (len(items) + max_lines - 1) // max_lines)
        picked = items[::step]
        if picked[-1] is not items[-1]:
            picked.append(items[-1])
        return "\n".join(_line_for(kind, item) for _, _, kind, item in picked)

    max_lines = min(600, len(items))
    sampled = max_lines < len(items)
    text = render(max_lines)
    if len(text) <= max_chars:
        return text + (marker if sampled else "")
    while max_lines > 2 and len(text) + len(marker) > max_chars:
        max_lines = max(2, int(max_lines * 0.8))
        text = render(max_lines)
    if len(text) + len(marker) <= max_chars:
        return text + marker
    budget = max_chars - len(marker) - 1
    half = budget // 2
    return text[:half] + "\n" + text[-(budget - half):] + marker


def _uniform_sample_input(segs, ocrs, visual):
    """降级路径：三通道合并后均匀采样，首/中/尾都保留，不只截头部。"""
    if not ocrs and not visual:
        return _uniform_sample_text(segs)
    items = []
    for seg in segs:
        items.append((int(seg["start"]), 0, "asr", seg))
    for block in ocrs or []:
        items.append((int(block["start"]), 1, "ocr", block))
    for block in visual or []:
        items.append((int(block["start"]), 2, "visual", block))
    items.sort(key=lambda item: (item[0], item[1]))
    return _sample_items(items, REDUCE_CHAR_BUDGET, "\n…（降级采样，已截断）")


def _clip_text(text, budget, marker="\n…（内容过长，已保留首/中/尾）"):
    """硬上限保护：超预算时保留首/中/尾，避免 Reduce 再次被单通道撑爆。"""
    if len(text) <= budget:
        return text
    inner = budget - len(marker)
    if inner <= 30:
        return text[:budget]
    third = inner // 3
    head = text[:third]
    mid_start = max(third, len(text) // 2 - third // 2)
    middle = text[mid_start:mid_start + third]
    remaining = inner - len(head) - len(middle)
    tail = text[-remaining:] if remaining > 0 else ""
    return head + "\n" + middle + "\n" + tail + marker


def _chunk_has_content(d):
    """Map 分片是否产出有效内容：空对象、全空数组、空白摘要都不算成功片。"""
    if not isinstance(d, dict):
        return False
    if str(d.get("digest") or "").strip():
        return True
    for key in ("highlights", "chapters", "entities"):
        vals = d.get(key)
        if isinstance(vals, list) and any(isinstance(x, dict) and x for x in vals):
            return True
    return False


def _map_chunks(chunks):
    """Map：对每片调用 LLM 提取要点/实体/章节，聚合成合成文本供 Reduce。

    每片可携带字幕转写、画面文字与画面语义；三通道内容都在这里被压缩，
    不再原样堆进 Reduce。合成文本受 REDUCE_CHAR_BUDGET 硬上限约束。
    """
    merged = {"highlights": [], "chapters": [], "entities": []}
    digests = []
    ok_chunks = 0
    def run_chunk(item):
        i, chunk = item
        if len(chunk) == 4:
            seg_text, ocr_text, visual_text, t0 = chunk
        else:
            seg_text, ocr_text, t0 = chunk
            visual_text = ""
        user = f"【第 {i+1}/{len(chunks)} 段 · 起点 {t0}s】\n字幕转写：\n{seg_text or '（无）'}"
        if ocr_text:
            user += f"\n画面文字：\n{ocr_text}"
        if visual_text:
            user += f"\n画面语义：\n{visual_text}"
        try:
            content, _, _ = _call_llm([
                {"role": "system", "content": CHUNK_SYSTEM_PROMPT},
                {"role": "user", "content": user},
            ], timeout=180)
            return t0, _parse_llm_json(content)
        except Exception:
            return t0, None

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = executor.map(run_chunk, enumerate(chunks))
        for t0, d in results:
            if not _chunk_has_content(d):
                continue
            ok_chunks += 1
            for key in ("highlights", "chapters", "entities"):
                vals = d.get(key) or []
                if isinstance(vals, list):
                    merged[key].extend([x for x in vals if isinstance(x, dict)])
            digest = str(d.get("digest") or "").strip()
            if digest:
                digests.append(f"[{t0}s] {digest[:160]}")

    # 合成文本：片摘要 + 各片要点（保留时间戳，供 Reduce 生成 chapters/highlights）
    # 每个字段有独立截断，最后再套总预算，防止单条超长输出撑爆 Reduce。
    parts = []
    if digests:
        parts.append("【分段摘要（按时间顺序）】\n" + "\n".join(digests))
    if merged["highlights"]:
        parts.append("【各段要点候选】\n" + "\n".join(
            f"[{int(_safe_t(h.get('t')))}s] {str(h.get('text',''))[:100]}（{h.get('score',60)}分）"
            for h in merged["highlights"][:120]))
    if merged["chapters"]:
        parts.append("【各段章节候选】\n" + "\n".join(
            f"[{int(_safe_t(c.get('t')))}s] {str(c.get('title',''))[:60]}：{str(c.get('summary',''))[:120]}"
            for c in merged["chapters"][:60]))
    if merged["entities"]:
        parts.append("【各段实体候选（含原文证据）】\n" + "\n".join(
            _entity_candidate_line(e) for e in merged["entities"][:100]))
    return _clip_text("\n\n".join(parts), REDUCE_CHAR_BUDGET), merged, ok_chunks


def _build_prompt(vid, asr_override=None, ocr_override=None, visual_override=None,
                  hint=None, timings=None, map_entities=None):
    tl = db.get_timeline(vid)
    segs = tl["segments"]
    ocrs = tl["ocr"]
    visual = tl.get("visual", [])
    ents = tl["entities"]
    v = db.get(vid) or {}
    layered = asr_override is not None

    if not segs and not ocrs and not visual:
        raise SummarizeError("该任务还没有字幕转写、画面文字或画面语义，无法生成总结")

    if layered:
        # 长内容走分层合成文本：字幕转写、画面文字、画面语义均已由 Map 覆盖。
        asr_text = _clip_text(asr_override, REDUCE_CHAR_BUDGET)
    else:
        seg_lines = [f"[{int(s['start'])}s] {s.get('text','')}" for s in segs[:600]]
        asr_text = "\n".join(seg_lines)
        if len(asr_text) > REDUCE_CHAR_BUDGET:
            # 兜底不再硬切头部：均匀采样保留开头/中间/结尾。
            asr_text = _uniform_sample_text(segs)

    if layered:
        # 分层路径不再拼接原始画面文字/画面语义全文，内容已由 Map 摘要覆盖。
        ocr_text, visual_text = ocr_override or "", visual_override or ""
    else:
        ocr_text = ocr_override if ocr_override is not None \
            else "\n".join(_ocr_line(b) for b in ocrs)
        visual_text = visual_override if visual_override is not None \
            else "\n".join(_visual_line(b) for b in visual)

    cand = {}
    for e in ents:
        cand.setdefault(e["type"], [])
        if len(cand[e["type"]]) < 60:
            cand[e["type"]].append(f"{e['value']}@{int(e.get('start') or 0)}s")
    cand_text = "\n".join(f"{k}: {', '.join(vv)}" for k, vv in cand.items())

    search_on = db.get_setting("web_search", True)
    sources = []
    if search_on:
        # 分层时用 Map 的实体候选：规则实体只有 link/term/method，永远不可检索。
        queries = _search_queries(map_entities if map_entities else ents, asr_text)
        if queries:
            started = time.monotonic()
            sources = websearch.search_many(queries, limit=2, max_total=4)
            if timings is not None:
                timings["search_ms"] = round((time.monotonic() - started) * 1000)

    try:
        tags = json.loads(v.get("tags") or "[]")
    except Exception:
        tags = []
    head = (f"【视频标题】{v.get('title') or ''}\n"
            f"【作者】{v.get('author') or ''}\n"
            f"【标签】{'、'.join(tags) if tags else '（无）'}\n")

    if layered:
        trans_title = (f"【视频内容·分层摘要（已覆盖字幕转写、画面文字、画面语义；"
                       f"{len(segs)} 段字幕转写 / {len(ocrs)} 块画面文字 / {len(visual)} 块画面语义，"
                       f"按时间顺序）】")
    else:
        trans_title = f"【视频字幕转写（共 {len(segs)} 段）】"
    parts = [head, f"{trans_title}\n{asr_text or '（无）'}"]
    if layered:
        parts.append(f"\n【画面文字与画面语义】已并入上方分层摘要"
                     f"（共 {len(ocrs)} 块画面文字、{len(visual)} 块画面语义），此处不再重复原文。")
    else:
        parts.extend([
            f"\n【画面文字（共 {len(ocrs)} 块）】\n{ocr_text or '（无）'}",
            f"\n【画面语义转写（视觉大模型，共 {len(visual)} 块，需结合帧证据谨慎使用）】\n{visual_text or '（无）'}",
        ])
    parts.append(f"\n【规则抽取的候选实体（仅作拼写参考，不是必选项，不要照抄）】\n{cand_text or '（无）'}")
    if sources:
        parts.append("\n" + websearch.format_for_prompt(sources))
    parts.append("\n请按系统要求输出严格 json。")
    return "\n".join(parts), sources


def _parse_llm_json(content):
    """容错解析：优先最外层对象，再截取最外层 JSON，最后补齐被截断的尾括号。

    从第一个 `{` 开始尝试（最外层优先），避免完整对象前后带解释文字时
    误把最后一个内层实体/要点对象当成整体结果返回。
    """
    text = (content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        pass
    starts = [m.start() for m in re.finditer(r"\{", text)]
    for start in starts:
        chunk = text[start:]
        try:
            return json.loads(chunk)
        except Exception:
            pass
        for end in range(len(chunk), 0, -1):
            if chunk[end - 1] not in "}]":
                continue
            try:
                return json.loads(chunk[:end])
            except Exception:
                continue
        # 输出被截断：补齐未闭合的 ] 和 }
        tail = chunk.rstrip()
        last_quote = tail.rfind('"')
        if last_quote >= 0 and tail.count('"') % 2 == 1:
            tail = tail[:last_quote] + '"'
        for n_arr in range(4):
            for n_obj in range(4):
                try:
                    return json.loads(tail + "]" * n_arr + "}" * n_obj)
                except Exception:
                    continue
    raise SummarizeError("大模型输出无法解析为 JSON：" + text[:200])


def _parse_summary(content):
    """解析 Reduce 输出并做落库前结构校验：必须是对象且 overview 非空。

    完整 JSON 前后带解释文字时，解析只能命中内层实体/要点片段；这种结果
    没有 overview，必须按解析失败处理，走既有的一次重试，不能当作成功总结落库。
    """
    data = _parse_llm_json(content)
    if not isinstance(data, dict) or not str(data.get("overview") or "").strip():
        raise SummarizeError("大模型输出不是完整的总结结构（缺少非空 overview）")
    return data


def _score(value, default=60):
    try:
        return max(0, min(100, int(float(value))))
    except Exception:
        return default


def _in_source(name, context, source_blob, source_raw=None):
    """self-verification：实体名或原文证据必须真的出现在字幕转写/画面文字里。

    source_blob 是用于中文子串比对的归一化文本；source_raw 是保留空格/标点的
    原文。2–3 个字母的 ASCII 名字（AI/API/GPT）必须在原文里以独立 token 出现：
    去空白归一化会把「AI Agent」粘成「aiagent」、「GPT-4」粘成「gpt4」，
    因此 token 校验只能用原文，不能复用 source_blob。evidence 与 name 相同时
    也不能跳过原文校验，否则「evidence: AI」可以凭空通过。
    """
    raw = str(name or "").strip()
    if not raw:
        return False
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+#._-]{1,2}", raw):
        token = r"(?<![A-Za-z0-9])" + re.escape(raw) + r"(?![A-Za-z0-9])"
        raw_text = source_blob if source_raw is None else source_raw
        if not re.search(token, str(raw_text or ""), re.I):
            return False
        evidence = str(context or "").strip()
        if evidence and evidence.lower() != raw.lower():
            if len(evidence) < 6:
                return False
            if not re.search(token, evidence, re.I):
                return False
        return True
    name_n = _norm(name)
    if len(name_n) >= 2 and name_n in source_blob:
        return True
    ev = _norm((context or "")[:30])
    if len(ev) >= 6 and ev in source_blob:
        return True
    return False


def summarize(vid, save=True):
    """执行总结；成功时写入 summaries 表并返回 dict。
    步骤6：长视频自动走分层（map-reduce），短视频保持原单次调用。

    进入时钉住本次尝试所属的结果轮次：LLM 调用可能在途很久，期间任务若被
    重处理/重建/删除，轮次校验会让这次结果无法落库（返回的 dict 只是本次
    计算的产物，调用方应以 db.result_epoch 复核后再当作当前结果使用）。
    """
    epoch = db.summary_attempt_epoch(vid)
    total_started = time.monotonic()
    timings = {"search_ms": 0, "map_ms": 0, "reduce_ms": 0}
    # 判断是否需要分层：字幕转写、画面文字、画面语义合计的条目数与字符数都计入
    tl = db.get_timeline(vid)
    segs = tl["segments"]
    ocrs = tl["ocr"]
    visual = tl.get("visual", [])
    asr_chars = sum(len(s.get("text") or "") for s in segs)
    ocr_chars = sum(len(b.get("text") or "") for b in ocrs)
    visual_chars = sum(len(b.get("text") or "") + len(b.get("verbatim") or "") for b in visual)
    total_chars = asr_chars + ocr_chars + visual_chars
    total_items = len(segs) + len(ocrs) + len(visual)
    input_version = input_digest(tl)
    layered = total_items > LAYER_SEG_THRESHOLD or total_chars > LAYER_CHAR_THRESHOLD
    asr_override = None
    map_entities = []
    map_ok = 0
    degraded = False
    chunks = []
    if layered:
        chunks = _split_chunks(segs, ocrs, visual)
        if chunks:
            map_started = time.monotonic()
            asr_override, map_merged, map_ok = _map_chunks(chunks)
            if isinstance(map_merged, dict):
                map_entities = [e for e in (map_merged.get("entities") or [])
                                if isinstance(e, dict)]
            timings["map_ms"] = round((time.monotonic() - map_started) * 1000)
            # 降级保护：成功片不足一半时，分层结果不可信，改用三通道合并均匀采样
            # （仍覆盖开头/中间/结尾，优于原 segs[:600] 的纯头部截断）
            if map_ok * 2 < len(chunks):
                asr_override = _uniform_sample_input(segs, ocrs, visual)
                degraded = True
    prompt, sources = _build_prompt(vid, asr_override=asr_override,
                                    timings=timings, map_entities=map_entities)
    reduce_started = time.monotonic()
    parse_retries = 0
    content, model, provider = _call_llm([
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ])
    try:
        data = _parse_summary(content)
    except SummarizeError:
        parse_retries += 1
        # 偶发输出截断/夹带解释文字：重来一次，明确要求完整 JSON
        content, model, provider = _call_llm([
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt + "\n上次输出不是合法 JSON，请只输出一个完整、合法的 JSON 对象，不要省略引号或括号。"},
        ])
        data = _parse_summary(content)
    timings["reduce_ms"] = round((time.monotonic() - reduce_started) * 1000)

    def arr(k):
        v = data.get(k) or []
        return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []

    tl = db.get_timeline(vid)
    source_raw = " ".join(
        [s.get("text", "") for s in tl["segments"]]
        + [b.get("text", "") for b in tl["ocr"]]
        + [b.get("text", "") + " " + b.get("verbatim", "") for b in tl.get("visual", [])]
        + [e.get("value", "") for e in tl["entities"]]
    )
    source_blob = _norm(source_raw)

    # 实体：先打分并做原文证据校验；工具只从 entities 派生，不再单独生成。
    entities = []
    dropped = 0
    for e in arr("entities"):
        name = str(e.get("name") or "").strip()
        if not name:
            continue
        etype = str(e.get("type") or "term").lower()
        if etype not in ENTITY_TYPES:
            etype = "term"
        score = _score(e.get("score"), 60)
        context = str(e.get("context") or "")
        if score < MIN_ENTITY_SCORE:
            dropped += 1
            continue
        if not _in_source(name, e.get("evidence") or context, source_blob, source_raw):
            dropped += 1
            continue
        try:
            t = float(e.get("t") or 0)
        except Exception:
            t = 0.0
        entities.append({"type": etype, "name": name[:40], "context": context[:60],
                         "evidence": str(e.get("evidence") or "")[:80], "t": t,
                         "score": score, "url": normalize_entity_url(e.get("url"))})
    # 旧模型仍可能带 tools：同名同类型按规范化名称合并；实体已给出 ai/term
    # 角色时保留原角色，只在缺少 tool 角色时补一条 tool，工具不再是第二套数据。
    raw_tools = data.get("tools") or []
    if isinstance(raw_tools, str):
        raw_tools = [raw_tools]
    tool_names = [str(t).strip() for t in raw_tools
                  if isinstance(t, str) and t.strip()
                  and _in_source(t, "", source_blob, source_raw)]
    # 模型若仍输出旧 tools，保留它已经给出的 ai/term 角色，只按角色补 tool；
    # 不改写原角色，避免同名多角色在生成阶段被吞掉。
    entities = entity_merge.merge_entities(
        entities, tool_names, legacy_tools=True, rewrite_legacy_roles=False)
    # 泛化名词且没有上下文/原文证据的 term 不占名额；term 最多 4 条。
    entities = [e for e in entities if not entity_merge.is_weak_term(e)]
    entities.sort(key=lambda x: (-x["score"], x["t"]))
    kept, term_count = [], 0
    for entity in entities:
        if entity["type"] == "term":
            if term_count >= 4:
                continue
            term_count += 1
        kept.append(entity)
    entities = kept[:12]

    highlights = []
    for h in arr("highlights"):
        text = str(h.get("text") or "").strip()
        score = _score(h.get("score"), 60)
        if not text or score < MIN_HIGHLIGHT_SCORE:
            continue
        try:
            t = float(h.get("t") or 0)
        except Exception:
            t = 0.0
        highlights.append({"text": text, "t": t, "score": score})
    highlights.sort(key=lambda x: (-x["score"], x["t"]))

    chapters = []
    for c in arr("chapters"):
        title = str(c.get("title") or "").strip()
        if not title:
            continue
        try:
            t = float(c.get("t") or 0)
        except Exception:
            t = 0.0
        chapters.append({"title": title, "summary": str(c.get("summary") or "")[:160],
                         "t": t, "score": _score(c.get("score"), 60)})
    chapters.sort(key=lambda x: x["t"])

    # tools 只是 entities 中 type=tool 的派生视图，保留给旧客户端；
    # 前端不再单独渲染工具清单，界面只消费 entities。
    tools = [e["name"] for e in entities if e.get("type") == "tool"][:10]

    result = {
        "overview": str(data.get("overview") or "").strip(),
        "highlights": highlights,
        "chapters": chapters,
        "entities": entities,
        "tools": tools,
        "takeaways": [str(t) for t in (data.get("takeaways") or []) if t][:8],
        "sources": [{"title": s["title"], "url": s["url"], "snippet": s.get("snippet", "")} for s in sources],
        "scoring": {"min_entity": MIN_ENTITY_SCORE, "min_highlight": MIN_HIGHLIGHT_SCORE,
                    "dropped": dropped,
                    "rule": "证据校验 + 0-100 重要性评分 + 同名同角色归一 + 多角色保留 + term 门槛",
                    "layered": bool(layered), "degraded": degraded,
                    "segments_total": len(segs), "chars_total": total_chars,
                    "ocr_total": len(ocrs), "visual_total": len(visual),
                    "input_digest": input_version,
                    "asr_chars": asr_chars, "ocr_chars": ocr_chars, "visual_chars": visual_chars,
                    "input_items": total_items,
                    **timings, "total_ms": round((time.monotonic() - total_started) * 1000),
                    "parse_retries": parse_retries,
                    "chunks_total": len(chunks), "chunks_ok": map_ok},
        "raw": content,
        "model": model,
        "provider": provider,
        "status": "done",
    }
    if save:
        db.save_summary(vid, dict(result, epoch=epoch) if epoch is not None else result)
    return result


def summarize_async(vid):
    """供流水线调用：失败只记录，不抛异常阻断任务完成。
    步骤7：若手动总结正在进行（拿到锁失败），跳过自动总结，避免重复扣费。
    返回契约：成功=summarize() 的结果；锁被占用或结果属于已作废的旧轮次=
    {"status":"skipped","error":""}；真实失败=None（失败原因已落库）。
    任务已删除时直接返回 skipped，不发起任何 LLM 调用。
    """
    lock = summary_lock(vid)
    if not lock.acquire(blocking=False):
        return {"status": "skipped", "error": ""}
    epoch = None
    try:
        v = db.get(vid)
        if not v:                              # 任务已删除：不启动总结
            return {"status": "skipped", "error": ""}
        epoch = int(v.get("result_epoch") or 0)
        if db.start_summary(vid, expected_epoch=epoch) is None:
            return {"status": "skipped", "error": ""}   # 检查后轮次已推进
        result = summarize(vid)
        if db.result_epoch(vid) != epoch:
            return {"status": "skipped", "error": ""}
        return result
    except Exception as e:
        # 总结期间任务被重处理/重建/删除：失败也不落库（save_summary 的轮次校验
        # 会拒绝），并按可识别的 skipped 返回，绝不把新轮次标成失败
        if epoch is not None and db.result_epoch(vid) != epoch:
            return {"status": "skipped", "error": ""}
        db.save_summary(vid, {"status": "failed", "error": friendly_error(e),
                              "model": "", "provider": "", "epoch": epoch})
        return None
    finally:
        lock.release()
