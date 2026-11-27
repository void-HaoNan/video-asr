# -*- coding: utf-8 -*-
"""总结质量验收：在生产 SQLite 的一致性副本上运行，不产生生产写入。

真实模式（调用外部 LLM，产生少量费用）：
  .venv\\Scripts\\python.exe tests\\summary_quality_acceptance.py <视频ID> [视频ID...]
离线模式（不联网、不花钱，锁定全文优先与首中尾覆盖）：
  .venv\\Scripts\\python.exe tests\\summary_quality_acceptance.py --offline <视频ID>
报告：tmp/summary_quality_acceptance_<模式>_<时间>.json
"""
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for path in (ROOT, os.path.join(ROOT, "app")):
    if path not in sys.path:
        sys.path.insert(0, path)

import db
import llm_summary
import main


def production_digest(production_db):
    """只读生产总结内容摘要，用于证明验收前后没有生产写入。"""
    with sqlite3.connect(production_db) as conn:
        rows = conn.execute(
            "SELECT video_id,overview,highlights,chapters,entities,status,error,created_at "
            "FROM summaries ORDER BY video_id"
        ).fetchall()
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()


def representative_segments(segs):
    if not segs:
        return []
    indices = sorted(set([0, len(segs) // 4, len(segs) // 2, 3 * len(segs) // 4, len(segs) - 1]))
    return [{"idx": i, "start": segs[i]["start"], "text": segs[i]["text"]} for i in indices]


def _norm(text):
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", str(text or "")).lower()


def coverage(items, entities, generated_text, tail_segs, duration):
    """时间戳覆盖 + 尾部原文证据：后者用于识别「时间戳没写但内容已概括」的情况。"""
    points = [float(x.get("t") or 0) for x in list(items) + list(entities)]
    if not points or duration <= 0:
        return {"head": False, "middle": False, "tail_timestamp": False,
                "tail_text_evidence": False, "tail_ok": False, "min_t": None, "max_t": None}
    head = any(t <= duration * 0.2 for t in points)
    middle = any(duration * 0.35 <= t <= duration * 0.65 for t in points)
    tail_timestamp = any(t >= duration * 0.8 for t in points)
    blob = _norm(generated_text)
    grams = set()
    for seg in tail_segs:
        text = _norm(seg.get("text"))
        grams.update(text[i:i + 4] for i in range(max(0, len(text) - 3)))
    hits = sum(1 for g in grams if g and g in blob)
    tail_text = bool(grams) and hits >= 2
    return {
        "head": head,
        "middle": middle,
        "tail_timestamp": tail_timestamp,
        "tail_text_evidence": tail_text,
        "tail_4gram_hits": hits,
        "tail_4gram_total": len(grams),
        "tail_ok": tail_timestamp or tail_text,
        "min_t": min(points),
        "max_t": max(points),
    }


def clean_result(result):
    return {key: value for key, value in result.items() if key != "raw"}


def _video_info(vid):
    video = db.get(vid)
    if not video or video["status"] != "done":
        raise RuntimeError("任务不存在或尚未完成")
    segs = db.get_timeline(vid)["segments"]
    duration = float(video.get("duration") or (segs[-1]["end"] if segs else 0))
    return video, segs, duration


def _clear_summary(vid):
    with db.conn() as conn:
        conn.execute("DELETE FROM summaries WHERE video_id=?", (vid,))


def _generated_text(result):
    parts = [result.get("overview") or ""]
    for key in ("highlights", "chapters", "entities"):
        for item in result.get(key) or []:
            if isinstance(item, dict):
                parts.extend(str(item.get(k) or "") for k in ("text", "title", "summary", "name", "context"))
            else:
                parts.append(str(item))
    parts.extend(str(x) for x in result.get("takeaways") or [])
    return "\n".join(parts)


def accept_video(vid):
    """真实模式：统计调用次数、缓存、首中尾覆盖，并保存完整生成结果。"""
    video, segs, duration = _video_info(vid)
    _clear_summary(vid)

    calls = []
    real_call = llm_summary._call_llm

    def counted_call(messages, *args, **kwargs):
        started = time.perf_counter()
        kind = "map" if messages[0].get("content") == llm_summary.CHUNK_SYSTEM_PROMPT else "final"
        try:
            result = real_call(messages, *args, **kwargs)
            calls.append({"kind": kind, "ok": True, "seconds": round(time.perf_counter() - started, 3)})
            return result
        except Exception as exc:
            calls.append({"kind": kind, "ok": False, "seconds": round(time.perf_counter() - started, 3),
                          "error": str(exc)[:300]})
            raise

    started = time.perf_counter()
    with mock.patch.object(llm_summary, "_call_llm", side_effect=counted_call):
        result = main.summarize(vid)
        generation_seconds = round(time.perf_counter() - started, 3)
        calls_before_cache = len(calls)
        cache_started = time.perf_counter()
        cached = main.summarize(vid)
        cache_seconds = round(time.perf_counter() - cache_started, 3)
    if len(calls) != calls_before_cache:
        raise AssertionError("缓存命中后仍调用了 LLM")
    if cached.get("overview") != result.get("overview"):
        raise AssertionError("缓存返回内容与首次生成不一致")

    items = list(result.get("highlights") or []) + list(result.get("chapters") or [])
    tail_segs = [s for s in segs if float(s.get("start") or 0) >= duration * 0.8]
    return {
        "video_id": vid,
        "mode": "real",
        "title": video.get("title") or "",
        "segments": len(segs),
        "chars": sum(len(s.get("text") or "") for s in segs),
        "duration": duration,
        "generation_seconds": generation_seconds,
        "calls": calls,
        "cache": {"hit": True, "seconds": cache_seconds, "extra_llm_calls": len(calls) - calls_before_cache},
        "layered": bool((result.get("scoring") or {}).get("layered")),
        "degraded": bool((result.get("scoring") or {}).get("degraded")),
        "model": result.get("model"),
        "coverage": coverage(items, result.get("entities") or [], _generated_text(result), tail_segs, duration),
        "representative_segments": representative_segments(segs),
        "result": clean_result(result),
    }


def accept_video_offline(vid):
    """离线模式：mock LLM，只检查送进模型的原文是否完整覆盖首中尾。"""
    video, segs, duration = _video_info(vid)
    _clear_summary(vid)
    # 仅作用于数据库副本：关闭联网检索，保证离线模式零外部请求。
    db.save_settings({"web_search": False, "auto_summarize": False})

    prompts = []

    def fake_llm(messages, timeout=180, json_mode=True):
        if messages[0]["content"] == llm_summary.CHUNK_SYSTEM_PROMPT:
            raise AssertionError("短句长视频不应进入 Map 阶段")
        prompts.append(messages[1]["content"])
        return json.dumps({
            "overview": "离线验收占位概要", "highlights": [{"text": "占位要点", "t": 0, "score": 90}],
            "chapters": [], "entities": [], "tools": [], "takeaways": [],
        }, ensure_ascii=False), "offline", "test"

    with mock.patch.object(llm_summary, "_call_llm", side_effect=fake_llm):
        result = main.summarize(vid)

    prompt = prompts[0]
    picks = representative_segments(segs)
    present = {p["idx"]: (p["text"] in prompt) for p in picks}
    checks = {
        "single_final_call": len(prompts) == 1,
        "full_text_includes_head": all(present.get(p["idx"]) for p in picks if p["idx"] <= len(segs) // 4),
        "full_text_includes_middle": all(present.get(p["idx"]) for p in picks
                                         if len(segs) // 4 < p["idx"] < 3 * len(segs) // 4),
        "full_text_includes_tail": all(present.get(p["idx"]) for p in picks if p["idx"] >= 3 * len(segs) // 4),
        "no_hard_truncation": "已截断" not in prompt,
        "not_layered": not bool((result.get("scoring") or {}).get("layered")),
        "not_degraded": not bool((result.get("scoring") or {}).get("degraded")),
    }
    if not all(checks.values()):
        raise AssertionError("离线全文优先验收未通过：" + json.dumps(checks, ensure_ascii=False))
    return {
        "video_id": vid,
        "mode": "offline",
        "title": video.get("title") or "",
        "segments": len(segs),
        "chars": sum(len(s.get("text") or "") for s in segs),
        "duration": duration,
        "prompt_chars": len(prompt),
        "calls": len(prompts),
        "checks": checks,
        "representative_segments": picks,
    }


def main_cli():
    args = sys.argv[1:]
    offline = "--offline" in args
    vids = [arg for arg in args if not arg.startswith("--")]
    if not vids:
        raise SystemExit("请提供至少一个已完成任务的视频 ID")
    mode = "offline" if offline else "real"
    production_db = db.DB_PATH
    before = production_digest(production_db)
    report = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "mode": mode,
              "production_db_readonly": True, "production_before": before, "videos": []}

    with tempfile.TemporaryDirectory(prefix="video-asr-quality-") as temp:
        copy_db = os.path.join(temp, "app.db")
        source = sqlite3.connect(production_db)
        try:
            target = sqlite3.connect(copy_db)
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()
        db.DB_PATH = copy_db
        for vid in vids:
            print(f"开始{mode}总结验收：{vid}", flush=True)
            try:
                item = accept_video_offline(vid) if offline else accept_video(vid)
                print(json.dumps({"video_id": vid, "ok": True, "mode": mode,
                                  "calls": len(item.get("calls") or []) if not offline else item["calls"],
                                  "checks": item.get("checks"), "coverage": item.get("coverage")},
                                 ensure_ascii=False), flush=True)
            except Exception as exc:
                item = {"video_id": vid, "mode": mode, "error": llm_summary.friendly_error(exc)}
                print(json.dumps({"video_id": vid, "ok": False, "error": item["error"]},
                                 ensure_ascii=False), flush=True)
            report["videos"].append(item)
        db.DB_PATH = production_db

    after = production_digest(production_db)
    report["production_after"] = after
    report["production_unchanged"] = before == after
    output = os.path.join(ROOT, "tmp", "summary_quality_acceptance_" + mode + "_"
                          + time.strftime("%Y%m%d_%H%M%S") + ".json")
    os.makedirs(os.path.dirname(output), exist_ok=True)
    with open(output, "w", encoding="utf-8") as file:
        json.dump(report, file, ensure_ascii=False, indent=2)
    print(f"报告：{output}", flush=True)
    print(f"生产总结未变化：{before == after}", flush=True)
    failed = before != after or any("error" in item for item in report["videos"])
    if not failed and not offline:
        weak = [v["video_id"] for v in report["videos"]
                if not (v["coverage"]["head"] and v["coverage"]["middle"] and v["coverage"]["tail_ok"])]
        if weak:
            print("需人工复核首中尾覆盖：" + "、".join(weak), flush=True)
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main_cli()
