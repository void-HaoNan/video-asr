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
import urllib.request

import db
import websearch

MIN_ENTITY_SCORE = 50
MIN_HIGHLIGHT_SCORE = 45


class SummarizeError(Exception):
    pass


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


def _resolve_config():
    s = db.get_settings()
    api_key = db.get_setting("api_key", "") or os.environ.get("DEEPSEEK_API_KEY", "")
    base = (db.get_setting("api_base", "") or s["api_base"]).rstrip("/")
    model = db.get_setting("model", "") or s["model"]
    provider = db.get_setting("provider", "") or s["provider"]
    return base, api_key, model, provider


def _call_llm(messages, timeout=180, json_mode=True):
    base, api_key, model, provider = _resolve_config()
    if not api_key:
        raise SummarizeError("未配置 API Key：请在右上角设置中填写，或设置环境变量 DEEPSEEK_API_KEY")
    url = base + "/chat/completions" if not base.endswith("/chat/completions") else base
    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.2,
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


def _build_prompt(vid):
    tl = db.get_timeline(vid)
    segs = tl["segments"]
    ocrs = tl["ocr"]
    ents = tl["entities"]
    v = db.get(vid) or {}

    if not segs and not ocrs:
        raise SummarizeError("该任务还没有转写或画面文字，无法生成总结")

    seg_lines = [f"[{int(s['start'])}s] {s.get('text','')}" for s in segs[:600]]
    asr_text = "\n".join(seg_lines)
    if len(asr_text) > 28000:
        asr_text = asr_text[:28000] + "\n…（转写内容过长，已截断）"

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
            sources = websearch.search_many(queries, limit=2, max_total=6)

    try:
        tags = json.loads(v.get("tags") or "[]")
    except Exception:
        tags = []
    head = (f"【视频标题】{v.get('title') or ''}\n"
            f"【作者】{v.get('author') or ''}\n"
            f"【标签】{'、'.join(tags) if tags else '（无）'}\n")

    parts = [
        head,
        f"【视频转写（共 {len(segs)} 段）】\n{asr_text or '（无）'}",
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
    """执行总结；成功时写入 summaries 表并返回 dict。"""
    prompt, sources = _build_prompt(vid)
    content, model, provider = _call_llm([
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ])
    try:
        data = _parse_llm_json(content)
    except SummarizeError:
        # 偶发输出截断：重来一次，明确要求完整 JSON
        content, model, provider = _call_llm([
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt + "\n上次输出不是合法 JSON，请只输出一个完整、合法的 JSON 对象，不要省略引号或括号。"},
        ])
        data = _parse_llm_json(content)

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
                    "dropped": dropped, "rule": "证据校验 + 0-100 重要性评分"},
        "raw": content,
        "model": model,
        "provider": provider,
        "status": "done",
    }
    if save:
        db.save_summary(vid, result)
    return result


def summarize_async(vid):
    """供流水线调用：失败只记录，不抛异常阻断任务完成。"""
    try:
        return summarize(vid)
    except Exception as e:
        db.save_summary(vid, {"status": "failed", "error": str(e)[:400], "model": "", "provider": ""})
        return None
