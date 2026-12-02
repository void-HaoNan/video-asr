# -*- coding: utf-8 -*-
"""实体归一化：把「实体」与旧版「工具清单」合并成单一通道。

背景：旧 schema 同时要求 LLM 输出 entities 与 tools，两条链路各自过滤、
各自落库，导致同一个工具在界面上出现两次。本模块只做纯数据变换：

- 按 (type, 规范化名称) 合并同一角色的重复实体（保留最高分、最早时间、
  第一个非空链接）；同名但不同角色（如公司 DeepSeek 与模型 DeepSeek）
  各保留一条，不再按固定类型优先级归并；
- 旧 tools 里只在工具清单出现、实体里没有的名字，补成 type="tool" 的实体；
- 生成端保留同名 ai/term 角色，仅在缺少 tool 角色时按 tools 补充一条 tool；
  读旧数据时仍可按 tools 把 ai/term 改回 tool（兼容旧分类）；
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

def canonical_name(value):
    """用于跨字段匹配与去重的规范名：NFKC、去空白/标点、小写。"""
    text = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    return _NAME_NOISE_RE.sub("", text)


def _score(entity):
    try:
        return int(float(entity.get("score") or 0))
    except (TypeError, ValueError):
        return 0


def _entity_type(entity):
    return str(entity.get("type") or "term").strip().lower()


def _entity_key(entity):
    """去重键：角色 + 规范名。同名不同角色是不同实体，必须各自保留。"""
    return (_entity_type(entity), canonical_name(entity.get("name")))


def _tool_key(name):
    """补充工具的索引键必须与实体去重键同构：("tool", 规范名)。"""
    return ("tool", canonical_name(name))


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
    # 去重键已含角色，同键条目类型一致；仅补全旧数据缺失的类型。
    if not str(old.get("type") or "").strip() and str(new.get("type") or "").strip():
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


def merge_entities(entities, tools=(), lookup=None, legacy_tools=False,
                   rewrite_legacy_roles=True):
    """合并实体与旧工具清单，返回新的实体列表。

    entities: [{type,name,context,evidence,t,score,url}, ...]
    tools: 旧版 ["工具名", ...]（可为空）
    lookup: 可选 callable(name) -> {"t":..., "evidence":...}，用于给旧工具补时间点
    legacy_tools: 旧数据兼容；tools 参与合并
    rewrite_legacy_roles: 为 True 时沿用旧数据读法，被 tools 命中的 ai/term
        改写为 tool；为 False 时保留原角色，只在同名缺少 tool 时补一条 tool。
    """
    merged = []
    index = {}

    def add(entity):
        key = _entity_key(entity)
        if key in index:
            _merge_same_name(index[key], entity)
            return index[key]
        index[key] = entity
        merged.append(entity)
        return entity

    for raw in entities or []:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or raw.get("value") or "").strip()
        if not canonical_name(name):
            continue
        entity = dict(raw)
        entity["name"] = name
        add(entity)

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

    if legacy_tools and rewrite_legacy_roles:
        # 旧版工具清单是「实际演示/重点介绍」的线索。被它命中的 ai/term
        # 实体，在旧数据里按工具展示，避免用户继续看到「AI Whisper」。
        # 改名后重新入索引：同名的 tool 实体若已存在则合并，不产生重复。
        # 已有同名 tool 实体时不再改写 ai/term：新数据的 tools 只是派生视图，
        # 说明该名称确实同时承担 ai 与 tool 两种角色。
        tool_present = {key[1] for key in index if key[0] == "tool"}
        for entity in list(merged):
            name_key = canonical_name(entity.get("name"))
            if (name_key in tool_keys and name_key not in tool_present
                    and _entity_type(entity) in ("ai", "term")):
                index.pop(_entity_key(entity), None)
                entity["type"] = "tool"
                key = _entity_key(entity)
                existing = index.get(key)
                if existing is not None and existing is not entity:
                    _merge_same_name(existing, entity)
                    merged[:] = [e for e in merged if e is not entity]
                else:
                    index[key] = entity

    known_names = {key[1] for key in index}
    tool_roles = {key[1] for key in index if key[0] == "tool"}
    retained_role_names = {key[1] for key in index if key[0] in ("ai", "term")}
    role_sources = {}
    for key, entity in index.items():
        if key[0] in ("ai", "term") and key[1] not in role_sources:
            role_sources[key[1]] = entity
    for name in tool_names:
        key = canonical_name(name)
        if key in tool_roles:
            continue
        if key in known_names:
            # 生成端：不再把已有 ai/term 改写成 tool，只按角色补一条 tool；
            # 其他角色（person/company 等）仍不因旧 tools 清单派生工具。
            if rewrite_legacy_roles or key not in retained_role_names:
                continue
        entity = {
            "type": "tool", "name": name, "context": "视频中实际使用/演示的工具",
            "evidence": "", "t": 0, "score": 50, "url": "",
        }
        source = role_sources.get(key)
        if source is not None:
            # 补充的 tool 角色继承同名的证据、时间、分数与链接，避免按角色
            # 补充时把已有信息降级成空字段。
            entity["context"] = (str(source.get("context") or "").strip()
                                 or entity["context"])
            for field in ("evidence", "t", "url"):
                if source.get(field) not in (None, ""):
                    entity[field] = source[field]
            if _score(source):
                entity["score"] = source["score"]
        if callable(lookup):
            try:
                extra = lookup(name) or {}
            except Exception:
                extra = {}
            if isinstance(extra, dict):
                for field in ("context", "evidence", "t"):
                    if extra.get(field) not in (None, ""):
                        entity[field] = extra[field]
        index[_tool_key(name)] = entity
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
