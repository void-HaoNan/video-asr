# -*- coding: utf-8 -*-
import json

import db
from llm_summary import _call_llm


PROMPT = """你是视频字幕的说话人名称解析器。输入是带声纹编号、段号和原文的字幕。
只能根据明确的自我介绍或对话称呼建立声纹编号与姓名映射，不得根据标题、常识或人脸猜测。
每个姓名必须给出包含该姓名的原文段号 evidence_idx 和 0-100 置信度。
无明确证据时不要输出该声纹。只输出严格 JSON：
{"speakers":[{"speaker":"0","name":"张三","evidence_idx":0,"confidence":95}]}"""


def _segments_with_idx(vid, segments):
    """内存 ASR 段没有 idx；签名必须用带 idx 的库内段，否则永远对不上。"""
    if segments and all(s.get("idx") is not None for s in segments):
        return segments
    try:
        stored = db.get_timeline(vid).get("segments") or []
    except Exception:
        stored = []
    return stored or segments


def resolve_names(vid, segments):
    segments = _segments_with_idx(vid, segments)
    if not segments or not any(s.get("speaker") is not None for s in segments):
        return {}
    lines = "\n".join(
        f"[段{int(s.get('idx', i))}][说话人{s.get('speaker')}] {s.get('text', '')}"
        for i, s in enumerate(segments))
    content, _, _ = _call_llm([
        {"role": "system", "content": PROMPT},
        {"role": "user", "content": lines},
    ], timeout=90)
    text = content.strip()
    if text.startswith("```"):
        text = text.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    data = json.loads(text)
    candidates = data.get("speakers", []) if isinstance(data, dict) else []
    by_idx = {int(s.get("idx", i)): s for i, s in enumerate(segments)}
    present = {db.speaker_id(s.get("speaker")) for s in segments if s.get("speaker") is not None}
    by_speaker = {key: db.speaker_signature(segments, key) for key in present}
    # manual 永远不能被自动命名覆盖（即使因分组失配 confirmed=0）；
    # auto 姓名只在其签名仍匹配当前分组时才算已知，否则允许按新分组重新命名。
    known = set()
    for alias in db.get_speaker_aliases(vid):
        key = db.speaker_id(alias.get("speaker"))
        if alias.get("source") == "manual" or (
                alias.get("confirmed") and alias.get("signature") == by_speaker.get(key)):
            known.add(key)
    result = {}
    for item in candidates:
        if not isinstance(item, dict):
            continue
        speaker = db.speaker_id(item.get("speaker"))
        name = str(item.get("name") or "").strip()
        try:
            evidence_idx = int(item.get("evidence_idx"))
            confidence = float(item.get("confidence") or 0)
        except (TypeError, ValueError):
            continue
        evidence = by_idx.get(evidence_idx)
        if (speaker not in by_speaker
                or speaker in known or not name or len(name) > 30 or confidence < 80
                or evidence is None or name not in (evidence.get("text") or "")):
            continue
        signature = by_speaker[speaker]
        db.save_speaker_alias(vid, speaker, name, evidence_idx, "auto", signature, True)
        result[speaker] = {"name": name, "evidence_idx": evidence_idx,
                           "source": "auto", "confirmed": True}
    return result
