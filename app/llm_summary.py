# -*- coding: utf-8 -*-
"""大模型总结：转写 + 画面文字 + 规则候选 + 联网资料 → 结构化中文纪要。

抽取策略参考：
- UIE（ACL 2022）：用固定 schema 约束实体类型；
- GPT-NER（NAACL 2023）：生成结果必须回到原文做 self-verification；
- LLM-as-a-Judge：对每项结果打 0-100 分，过滤低分、突出核心信息。

支持 DeepSeek / 任意 OpenAI 兼容接口。失败时抛 SummarizeError，由调用方记录。
"""
import json
import os
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import db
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

MIN_ENTITY_SCORE = 50
MIN_HIGHLIGHT_SCORE = 45

# 全文能放入单次请求时不做 Map，避免短句很多但实际字数很少的视频被无谓压缩。
# 600 与 _build_prompt 的单次全量段数上限一致；超出段数或字符预算才真正分层。
LAYER_SEG_THRESHOLD = 600
LAYER_CHAR_THRESHOLD = 20000     # 留出系统提示词、OCR 与输出空间
CHUNK_CHARS = 9000               # 单片转写字符预算（保守，避免超上下文）
MAX_CHUNKS = 24                  # 片数上限，防止超长视频调用次数失控

# Map 阶段：从单片提取要点/实体/章节候选的轻量 prompt
CHUNK_SYSTEM_PROMPT = """你是视频内容分析助手。你会收到一段视频的转写片段（带时间戳）。请从这一段中提取核心信息，输出严格 json：
{
  "highlights": [{"text":"要点（原话或准确转述）","t":秒数,"score":0-100}],
  "chapters": [{"title":"小标题","summary":"本段在讲什么","t":秒数,"score":0-100}],
  "entities": [{"type":"person|company|ai|term|tool","name":"专名","context":"如何被介绍","evidence":"原文短句","t":秒数,"score":0-100}],
  "tools": ["本段提到的工具名"],
  "digest": "本段150字以内的摘要"
}
要求：只依据本段转写，不要编造；evidence 必须是本段原文短句；每段最多 6 条要点、6 个实体、3 个章节；分数 0-100。只输出 json，不要解释。"""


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


SYSTEM_PROMPT = """你是一位严谨的视频内容分析师。你会收到视频标题、标签、转写全文、画面文字、规则抽取的候选实体，以及可选的联网检索资料。请生成一份结构化中文纪要。

铁律：
1. 只依据视频转写与画面内容作答；联网资料仅用于校正专名的拼写、全称与背景，不得据此编造视频里没提到的观点、数据或结论。
2. 实体抽取采用「证据优先」原则（self-verification）：
   - 只输出视频里明确提到且被展开介绍/演示的专名；一闪而过的词、网址里的词、水印/字幕噪声、你自己凭常识想到的名字一律不要输出。
   - 每个实体必须给出 evidence：从转写或画面文字里原样摘取的短句（不要改写、不要杜撰），并给出首次出现秒数 t。
   - 若视频没有重点介绍某类，该类就返回空数组 []。例如没有介绍人物，person 必须是 []；没有提到公司，company 必须是 []。宁缺毋滥。
   - 五类固定为 person（人物）、company（公司/组织）、ai（AI 模型/产品/算法/框架）、term（术语/概念/方法）、tool（软件/开发或云服务工具/平台）。每类去重，总数不超过 12。
3. 每个实体、要点、章节都要给 score（整数 0-100）：90-100=核心且反复讲解；70-89=重点介绍；50-69=有提及；低于 50 不要输出。用分数突出重要信息、忽略次要信息。
4. highlights 为 3-8 条要点，每条 {text, t, score}，t 为对应秒数。
5. chapters 为 3-8 个章节，每条 {title, summary, t, score}，按时间顺序。
6. tools 为数组字符串，只列视频里实际演示或重点介绍的工具名，不要列顺口带过的名字。
7. takeaways 为 2-5 条可执行的结论或行动项（数组字符串）。
8. overview 为 150-300 字全文概要。

只输出严格 json，不要 markdown 代码块，不要任何解释文字。JSON 结构：
{
  "overview": "string",
  "highlights": [{"text":"...","t":0,"score":0}],
  "chapters": [{"title":"...","summary":"...","t":0,"score":0}],
  "entities": [{"type":"person|company|ai|term|tool","name":"...","context":"...","evidence":"...","t":0,"score":0}],
  "tools": ["..."],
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
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.load(r)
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


def _split_chunks(segs, ocrs):
    """把全部段落按字符预算切成 N 片，覆盖开头/中间/结尾，不丢内容。
    返回 [(seg_lines_text, ocr_lines_text, t_start), ...]
    """
    if not segs:
        return []
    # 先算总字符，动态确定每片预算，保证片数不超过 MAX_CHUNKS
    total = sum(len(s.get("text") or "") for s in segs)
    budget = max(CHUNK_CHARS, (total // MAX_CHUNKS) + 1)
    chunks = []
    cur, cur_len, t0 = [], 0, int(segs[0]["start"])
    for s in segs:
        line = f"[{int(s['start'])}s] {s.get('text','')}"
        if cur and cur_len + len(line) > budget:
            chunks.append(cur)
            cur, cur_len, t0 = [], 0, int(s["start"])
        cur.append(s)
        cur_len += len(line)
    if cur:
        chunks.append(cur)

    # 每片配对应时间窗的 OCR
    out = []
    for ch in chunks:
        lo, hi = int(ch[0]["start"]), int(ch[-1]["end"])
        seg_text = "\n".join(f"[{int(s['start'])}s] {s.get('text','')}" for s in ch)
        ocr_text = "\n".join(f"[{int(b['start'])}s] {b.get('text','')}"
                             for b in ocrs if lo - 5 <= int(b["start"]) <= hi + 5)
        out.append((seg_text, ocr_text[:3000], lo))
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


def _map_chunks(chunks):
    """Map：对每片调用 LLM 提取要点/实体/章节，聚合成合成转写文本供 Reduce。"""
    merged = {"highlights": [], "chapters": [], "entities": [], "tools": []}
    digests = []
    ok_chunks = 0
    def run_chunk(item):
        i, (seg_text, ocr_text, t0) = item
        user = f"【第 {i+1}/{len(chunks)} 段 · 起点 {t0}s】\n转写：\n{seg_text}"
        if ocr_text:
            user += f"\n画面文字：\n{ocr_text}"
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
            if d is None:
                continue
            ok_chunks += 1
            for key in ("highlights", "chapters", "entities"):
                vals = d.get(key) or []
                if isinstance(vals, list):
                    merged[key].extend([x for x in vals if isinstance(x, dict)])
            tools = d.get("tools") or []
            if isinstance(tools, list):
                merged["tools"].extend([str(t) for t in tools if isinstance(t, str)])
            if d.get("digest"):
                digests.append(f"[{t0}s] {d['digest']}")

    # 合成文本：片摘要 + 各片要点（保留时间戳，供 Reduce 生成 chapters/highlights）
    parts = ["【分段摘要（按时间顺序）】\n" + "\n".join(digests)]
    if merged["highlights"]:
        parts.append("【各段要点候选】\n" + "\n".join(
            f"[{int(h.get('t') or 0)}s] {h.get('text','')}（{h.get('score',60)}分）"
            for h in merged["highlights"][:120]))
    if merged["chapters"]:
        parts.append("【各段章节候选】\n" + "\n".join(
            f"[{int(c.get('t') or 0)}s] {c.get('title','')}：{c.get('summary','')}"
            for c in merged["chapters"][:60]))
    if merged["entities"]:
        parts.append("【各段实体候选（含原文证据）】\n" + "\n".join(
            f"{e.get('type','term')}|{e.get('name','')}|{e.get('evidence','')}@{int(e.get('t') or 0)}s"
            for e in merged["entities"][:100]))
    if merged["tools"]:
        parts.append("【工具候选】" + "、".join(dict.fromkeys(merged["tools"]))[:500])
    return "\n\n".join(parts), merged, ok_chunks


def _build_prompt(vid, asr_override=None, ocr_override=None, hint=None, timings=None):
    tl = db.get_timeline(vid)
    segs = tl["segments"]
    ocrs = tl["ocr"]
    ents = tl["entities"]
    v = db.get(vid) or {}

    if not segs and not ocrs:
        raise SummarizeError("该任务还没有转写或画面文字，无法生成总结")

    if asr_override is not None:
        # 步骤6：长视频走分层合成文本（不截断，覆盖开头/中间/结尾）
        asr_text = asr_override
    else:
        seg_lines = [f"[{int(s['start'])}s] {s.get('text','')}" for s in segs[:600]]
        asr_text = "\n".join(seg_lines)
        if len(asr_text) > 28000:
            asr_text = asr_text[:28000] + "\n…（转写内容过长，已截断）"

    if ocr_override is not None:
        ocr_text = ocr_override
    else:
        ocr_text = "\n".join(f"[{int(b['start'])}s] {b.get('text','')}" for b in ocrs[:120])
        if len(ocr_text) > 6000:
            ocr_text = ocr_text[:6000] + "…"

    cand = {}
    for e in ents:
        cand.setdefault(e["type"], [])
        if len(cand[e["type"]]) < 60:
            cand[e["type"]].append(f"{e['value']}@{int(e.get('start') or 0)}s")
    cand_text = "\n".join(f"{k}: {', '.join(vv)}" for k, vv in cand.items())

    search_on = db.get_setting("web_search", True)
    sources = []
    if search_on:
        queries = []
        for e in ents:
            val = e["value"]
            if e["type"] in ("company", "ai", "tool") and 2 <= len(val) <= 30 and re.search(r"[A-Za-z]", val):
                queries.append(val)
            if len(queries) >= 3:
                break
        if not queries:
            for w in re.findall(r"[A-Z][A-Za-z0-9\-]{2,15}", asr_text[:3000])[:3]:
                queries.append(w)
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

    trans_title = ("【视频转写·分层摘要（覆盖全部 %d 段，按时间顺序）】" % len(segs)) if asr_override is not None \
                  else f"【视频转写（共 {len(segs)} 段）】"
    parts = [
        head,
        f"{trans_title}\n{asr_text or '（无）'}",
        f"\n【画面文字（共 {len(ocrs)} 块）】\n{ocr_text or '（无）'}",
        f"\n【规则抽取的候选实体（仅作拼写参考，不是必选项，不要照抄）】\n{cand_text or '（无）'}",
    ]
    if sources:
        parts.append("\n" + websearch.format_for_prompt(sources))
    parts.append("\n请按系统要求输出严格 json。")
    return "\n".join(parts), sources


def _parse_llm_json(content):
    """容错解析：先整体解析，再截取最外层 JSON，最后尝试补齐被截断的尾括号。"""
    text = (content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        pass
    starts = [m.start() for m in re.finditer(r"\{", text)]
    for start in reversed(starts):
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


def _score(value, default=60):
    try:
        return max(0, min(100, int(float(value))))
    except Exception:
        return default


def _in_source(name, context, source_blob):
    """self-verification：实体名或原文证据必须真的出现在转写/画面文字里。"""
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
    """
    total_started = time.monotonic()
    timings = {"search_ms": 0, "map_ms": 0, "reduce_ms": 0}
    # 判断是否需要分层
    tl = db.get_timeline(vid)
    segs = tl["segments"]
    total_chars = sum(len(s.get("text") or "") for s in segs)
    layered = len(segs) > LAYER_SEG_THRESHOLD or total_chars > LAYER_CHAR_THRESHOLD
    asr_override = None
    map_ok = 0
    degraded = False
    chunks = []
    if layered:
        chunks = _split_chunks(segs, tl["ocr"])
        if chunks:
            map_started = time.monotonic()
            asr_override, _, map_ok = _map_chunks(chunks)
            timings["map_ms"] = round((time.monotonic() - map_started) * 1000)
            # 降级保护：成功片不足一半时，分层结果不可信，改用全量均匀采样文本
            # （仍覆盖开头/中间/结尾，优于原 segs[:600] 的纯头部截断）
            if map_ok < max(1, len(chunks) // 2):
                asr_override = _uniform_sample_text(segs)
                degraded = True
    prompt, sources = _build_prompt(vid, asr_override=asr_override, timings=timings)
    reduce_started = time.monotonic()
    parse_retries = 0
    content, model, provider = _call_llm([
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ])
    try:
        data = _parse_llm_json(content)
    except SummarizeError:
        parse_retries += 1
        # 偶发输出截断：重来一次，明确要求完整 JSON
        content, model, provider = _call_llm([
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt + "\n上次输出不是合法 JSON，请只输出一个完整、合法的 JSON 对象，不要省略引号或括号。"},
        ])
        data = _parse_llm_json(content)
    timings["reduce_ms"] = round((time.monotonic() - reduce_started) * 1000)

    def arr(k):
        v = data.get(k) or []
        return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []

    tl = db.get_timeline(vid)
    source_blob = _norm(" ".join(
        [s.get("text", "") for s in tl["segments"]]
        + [b.get("text", "") for b in tl["ocr"]]
        + [e.get("value", "") for e in tl["entities"]]
    ))

    # 实体：先打分，再做原文证据校验，最后按分数排序并过滤低分
    entities = []
    dropped = 0
    for e in arr("entities"):
        name = str(e.get("name") or "").strip()
        if not name:
            continue
        etype = str(e.get("type") or "term").lower()
        if etype not in ("person", "company", "ai", "term", "tool"):
            etype = "term"
        score = _score(e.get("score"), 60)
        context = str(e.get("context") or "")
        if score < MIN_ENTITY_SCORE:
            dropped += 1
            continue
        if not _in_source(name, e.get("evidence") or context, source_blob):
            dropped += 1
            continue
        try:
            t = float(e.get("t") or 0)
        except Exception:
            t = 0.0
        entities.append({"type": etype, "name": name[:40], "context": context[:60],
                         "evidence": str(e.get("evidence") or "")[:80], "t": t, "score": score})
    entities.sort(key=lambda x: (-x["score"], x["t"]))
    entities = entities[:12]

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

    raw_tools = data.get("tools") or []
    tools = [str(t).strip() for t in raw_tools if isinstance(t, str) and t.strip()]
    tools = [t for t in tools if _in_source(t, "", source_blob)][:10]

    result = {
        "overview": str(data.get("overview") or "").strip(),
        "highlights": highlights,
        "chapters": chapters,
        "entities": entities,
        "tools": tools,
        "takeaways": [str(t) for t in (data.get("takeaways") or []) if t][:8],
        "sources": [{"title": s["title"], "url": s["url"], "snippet": s.get("snippet", "")} for s in sources],
        "scoring": {"min_entity": MIN_ENTITY_SCORE, "min_highlight": MIN_HIGHLIGHT_SCORE,
                    "dropped": dropped, "rule": "证据校验 + 0-100 重要性评分",
                    "layered": bool(layered), "degraded": degraded,
                    "segments_total": len(segs), "chars_total": total_chars,
                    **timings, "total_ms": round((time.monotonic() - total_started) * 1000),
                    "parse_retries": parse_retries,
                    "chunks_total": len(chunks), "chunks_ok": map_ok},
        "raw": content,
        "model": model,
        "provider": provider,
        "status": "done",
    }
    if save:
        db.save_summary(vid, result)
    return result


def summarize_async(vid):
    """供流水线调用：失败只记录，不抛异常阻断任务完成。
    步骤7：若手动总结正在进行（拿到锁失败），跳过自动总结，避免重复扣费。
    返回契约：成功=summarize() 的结果；锁被占用={"status":"skipped","error":""}；
    真实失败=None（失败原因已落库），调用方用 status 区分「跳过」与「失败」。
    """
    lock = summary_lock(vid)
    if not lock.acquire(blocking=False):
        return {"status": "skipped", "error": ""}
    try:
        return summarize(vid)
    except Exception as e:
        db.save_summary(vid, {"status": "failed", "error": friendly_error(e), "model": "", "provider": ""})
        return None
    finally:
        lock.release()
