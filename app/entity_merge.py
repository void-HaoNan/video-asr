# -*- coding: utf-8 -*-
"""实体归一化：把「实体」与旧版「工具清单」合并成单一通道。

背景：旧 schema 同时要求 LLM 输出 entities 与 tools，两条链路各自过滤、
各自落库，导致同一个工具在界面上出现两次。本模块只做纯数据变换：

- 按规范化名称合并同名实体（保留最高分、最早时间、第一个非空链接）；
- 旧 tools 里只在工具清单出现、实体里没有的名字，补成 type="tool" 的实体；
- 旧数据里被 tools 命中、却标成 ai/term 的名字，读时改回 tool（仅旧数据）；
- 统一判断「泛化术语」，供生成端过滤低信息量 term。

不读写数据库、不发网络请求，可被 llm_summary、db、main 共同复用。
"""
import re
import unicodedata

# 归一化时去掉的空白与常见标点：只用于比较，不用于显示。
_NAME_NOISE_RE = re.compile(
    r"[\s\u3000\u200b\ufeff，。；、,.!！?？:：\"'`“”‘’()（）\[\]【】<>《》\-_/\\·•]+")

# 这些词单独出现时信息量很低；只有视频专门定义/区分它们时才值得作为 term。
GENERIC_TERMS = frozenset({
    "模型", "函数", "程序", "工具", "平台", "数据", "内容", "方法", "技术",
    "系统", "框架", "产品", "概念", "能力", "服务", "功能", "模块", "项目",
})

# 同一名称出现多种类型时的确定性优先级：越靠前越具体。
_TYPE_PRIORITY = {
    "person": 0, "company": 1, "game": 2, "music": 3, "media": 4,
    "resource": 5, "ai": 6, "tool": 7, "term": 8,
}


def canonical_name(value):
    """用于跨字段匹配与去重的规范名：NFKC、去空白/标点、小写。"""
    text = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    return _NAME_NOISE_RE.sub("", text)


def _score(entity):
    try:
        return int(float(entity.get("score") or 0))
    except (TypeError, ValueError):
        return 0


def _type_rank(entity):
    return _TYPE_PRIORITY.get(str(entity.get("type") or "term"), 9)


def _safe_t(entity):
    try:
        return float(entity.get("t") or 0)
    except (TypeError, ValueError):
        return 0.0


def _merge_same_name(old, new):
    """把 new 合并进 old（原地），保留更可信的字段。"""
    old_score, new_score = _score(old), _score(new)
    if new_score > old_score:
        old["score"] = new.get("score")
        if str(new.get("name") or "").strip():
            old["name"] = new["name"]
    # 类型：具体类优先于 term；两个具体类冲突时保留分数更高者。
    if old.get("type") == "term" and new.get("type") != "term":
        old["type"] = new["type"]
    elif (old.get("type") != "term" and new.get("type") != "term"
          and str(old.get("type")) != str(new.get("type"))
          and _type_rank(new) < _type_rank(old)):
        old["type"] = new["type"]
    # 时间取更早的；t=0 是合法时间，不能当作“缺失”。
    old_t, new_t = _safe_t(old), _safe_t(new)
    old_has_t = old.get("t") not in (None, "")
    if new_t and (not old_has_t or new_t < old_t):
        old["t"] = new_t
    if not str(old.get("url") or "").strip() and str(new.get("url") or "").strip():
        old["url"] = new["url"]
    for key, limit in (("context", 60), ("evidence", 80)):
        old_val = str(old.get(key) or "")
        new_val = str(new.get(key) or "")
        if len(new_val) > len(old_val):
            old[key] = new_val[:limit]
    return old


def merge_entities(entities, tools=(), lookup=None, legacy_tools=False):
    """合并实体与旧工具清单，返回新的实体列表。

    entities: [{type,name,context,evidence,t,score,url}, ...]
    tools: 旧版 ["工具名", ...]（可为空）
    lookup: 可选 callable(name) -> {"t":..., "evidence":...}，用于给旧工具补时间点
    legacy_tools: 旧数据兼容；被 tools 命中的 ai/term 实体读时改回 tool
    """
    merged = []
    index = {}
    for raw in entities or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or raw.get("value") or "").strip()
        key = canonical_name(name)
        if not key:
            continue
        entity = dict(raw)
        entity["name"] = name
        if key in index:
            _merge_same_name(index[key], entity)
            continue
        index[key] = entity
        merged.append(entity)

    tool_names = []
    seen_tools = set()
    for raw in tools or []:
        name = str(raw or "").strip()
        key = canonical_name(name)
        if not key or key in seen_tools:
            continue
        seen_tools.add(key)
        tool_names.append(name)
    tool_keys = set(seen_tools)

    if legacy_tools:
        # 旧版工具清单是「实际演示/重点介绍」的线索。被它命中的 ai/term
        # 实体，在旧数据里按工具展示，避免用户继续看到「AI Whisper」。
        for entity in merged:
            if (canonical_name(entity.get("name")) in tool_keys
                    and str(entity.get("type") or "") in ("ai", "term")):
                entity["type"] = "tool"

    for name in tool_names:
        key = canonical_name(name)
        if key in index:
            continue
        entity = {
            "type": "tool", "name": name, "context": "视频中实际使用/演示的工具",
            "evidence": "", "t": 0, "score": 50, "url": "",
        }
        if callable(lookup):
            try:
                extra = lookup(name) or {}
            except Exception:
                extra = {}
            if isinstance(extra, dict):
                for field in ("context", "evidence", "t"):
                    if extra.get(field) not in (None, ""):
                        entity[field] = extra[field]
        index[key] = entity
        merged.append(entity)
    return merged


def is_weak_term(entity):
    """泛化名词且没有足够上下文/原文证据：不值得占实体名额。"""
    if str(entity.get("type") or "") != "term":
        return False
    if canonical_name(entity.get("name")) not in GENERIC_TERMS:
        return False
    context = str(entity.get("context") or "").strip()
    evidence = str(entity.get("evidence") or "").strip()
    return len(context) < 8 and len(evidence) < 8
