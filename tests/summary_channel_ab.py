# -*- coding: utf-8 -*-
"""总结质量 A/B：只保留一种「画面信息通道」时，OCR 与视觉大模型哪个让总结更好。

控制变量：同一视频、同一份 ASR 全文、同一套 SYSTEM_PROMPT、同一个总结模型。
唯一变量是 user prompt 里的「画面信息」段：
  A asr_only  —— 无画面信息
  B asr_ocr   —— 本地 RapidOCR 逐帧文字（现状）
  C asr_vlm   —— 视觉大模型对同一批帧的语义化画面描述

不写生产库、不改 app/。Key 只从环境变量 QWEN_API_KEY 读取。
用法：
  .venv\\Scripts\\python.exe tests\\summary_channel_ab.py --offline
  set QWEN_API_KEY=<Key>
  .venv\\Scripts\\python.exe tests\\summary_channel_ab.py
报告：tmp/summary_channel_ab_<时间>.json
"""
import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
import db  # noqa: E402  只读 ASR 全文
import llm_summary  # noqa: E402  复用 SYSTEM_PROMPT
import vlm_model_benchmark as bench  # noqa: E402  复用价格表与成本核算

VID = "470a634b1f08"
FRAME_DIR = os.path.join(ROOT, "work", VID, "frames")
BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"
MODEL = "qwen3.8-omni-flash"

# 覆盖全片 12 个内容节点的帧（每 5 秒一张，f_00001=0s）
FRAMES = [
    ("f_00001.jpg", 0.0), ("f_00003.jpg", 10.0), ("f_00011.jpg", 50.0),
    ("f_00020.jpg", 95.0), ("f_00033.jpg", 160.0), ("f_00041.jpg", 200.0),
    ("f_00047.jpg", 230.0), ("f_00057.jpg", 280.0), ("f_00065.jpg", 320.0),
    ("f_00072.jpg", 355.0), ("f_00081.jpg", 400.0), ("f_00089.jpg", 440.0),
]

VLM_FRAME_PROMPT = """请描述这一帧视频画面，用于帮助别人理解视频内容。必须包含：
1. 画面类型（口播字幕 / 信息卡片 / 软件界面 / 示意图 / 标题页）；
2. 画面里可见的关键文字，逐字保留原有大小写、点号、斜杠与数字；
3. 这一帧在讲什么、和视频主题（AI 模型上下文管理）的关系。
只依据画面，不要编造画面里没有的内容，不要输出坐标。用 2-4 句中文，含关键专名原文。只输出描述。"""

# 人工审定的关键信息点（来自视频内容与画面截图）。
# source: asr=口播可得到 / visual=只有画面才有 / both=两者互相印证
KEY_POINTS = [
    {"id": "p01", "source": "asr", "label": "模型降智根因是上下文/桌子被堆满",
     "needles": ["上下文堆满", "桌子堆满", "塞满", "堆满"]},
    {"id": "p02", "source": "asr", "label": "1M Context 但前 30-40 万 token 才看得清",
     "needles": ["30万", "40万", "三十万", "四十万", "1mcontext", "100万token"]},
    {"id": "p03", "source": "both", "label": "Claude Code 团队成员的观点",
     "needles": ["claudecode", "claude code", "前claude"]},
    {"id": "p04", "source": "asr", "label": "先搜再写、清理废料",
     "needles": ["先搜再写", "清废料", "清理废料", "别重复造轮子"]},
    {"id": "p05", "source": "both", "label": "Sub-agent 分身 / 独立房间 / 一页纸结论",
     "needles": ["subagent", "sub-agent", "分身", "一页纸", "独立房间"]},
    {"id": "p06", "source": "visual", "label": "checkin.ts 3,214 行被工具截断",
     "needles": ["3214", "3,214", "checkin.ts", "三千多行"]},
    {"id": "p07", "source": "visual", "label": "AGENTS.md 行数从 239 压到 98",
     "needles": ["239行", "239 行", "98行", "98 行", "206行"]},
    {"id": "p08", "source": "visual", "label": "Matt Pocock / Total TypeScript / Token 角度",
     "needles": ["matt pocock", "mattpocock", "totaltypescript", "total typescript"]},
    {"id": "p09", "source": "both", "label": "20KB 文件大小拦截钩子",
     "needles": ["20kb", "拦截钩子", "提交钩子"]},
    {"id": "p10", "source": "visual", "label": "HANDOFF.md 交接文档文件名",
     "needles": ["handoff.md", "handoff"]},
    {"id": "p11", "source": "visual", "label": "$/clear、$/resume 等画面命令",
     "needles": ["/clear", "clear", "/resume", "resume"]},
    {"id": "p12", "source": "both", "label": "关掉全局插件和记忆、开新对话",
     "needles": ["全局插件", "关掉", "记忆插件", "新对话"]},
    {"id": "p13", "source": "asr", "label": "tidy skill / GitHub 仓库",
     "needles": ["tidy", "github", "skill"]},
    {"id": "p14", "source": "asr", "label": "下期聊模型与会员怎么选",
     "needles": ["下期", "下一集", "会员", "套餐"]},
    {"id": "p15", "source": "visual", "label": "MyGO 打卡项目 / RiNG 排练打卡",
     "needles": ["mygo", "ring", "排练打卡", "mygo-checkin"]},
]

BAD_SPELLINGS = ["cloud code", "cloudcoat", "met poock", "matt poock",
                 "agents点md", "agents 点 md", "carpedtem", "thari g"]


def norm(text):
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", str(text or "").lower())


def call_text(key, system, user, max_tokens=3000, timeout=180):
    payload = {"model": MODEL,
               "messages": [{"role": "system", "content": system},
                            {"role": "user", "content": user}],
               "max_tokens": max_tokens, "temperature": 0, "enable_thinking": False}
    request = urllib.request.Request(
        BASE + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    started = time.perf_counter()
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.load(response)
    return (data["choices"][0]["message"]["content"],
            round(time.perf_counter() - started, 3), data.get("usage") or {})


def call_vlm_frame(key, path, timeout=60):
    with open(path, "rb") as file:
        encoded = base64.b64encode(file.read()).decode("ascii")
    payload = {"model": MODEL,
               "messages": [{"role": "user", "content": [
                   {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + encoded}},
                   {"type": "text", "text": VLM_FRAME_PROMPT}]}],
               "max_tokens": 300, "temperature": 0, "enable_thinking": False}
    request = urllib.request.Request(
        BASE + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    started = time.perf_counter()
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.load(response)
    return (data["choices"][0]["message"]["content"],
            round(time.perf_counter() - started, 3), data.get("usage") or {})


def load_asr():
    with db.conn() as c:
        rows = c.execute("SELECT start,text FROM segments WHERE video_id=? ORDER BY idx", (VID,)).fetchall()
    return "\n".join(f"[{int(r['start'])}s] {r['text']}" for r in rows), len(rows)


def local_ocr_lines():
    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError as exc:
        return None, {"error": f"{type(exc).__name__}: {exc}"}
    started = time.perf_counter()
    engine = RapidOCR()
    lines, errors = [], []
    for name, t in FRAMES:
        try:
            res, _ = engine(os.path.join(FRAME_DIR, name))
            text = " | ".join(str(x[1]).strip() for x in (res or []) if len(x) > 1)
            lines.append(f"[{int(t)}s] {text}")
        except Exception as exc:
            errors.append(f"{name}: {type(exc).__name__}: {str(exc)[:80]}")
            lines.append(f"[{int(t)}s] ")
    return lines, {"elapsed_s": round(time.perf_counter() - started, 3),
                   "frames": len(lines), "errors": errors}


def build_user(title, asr_text, visual_label, visual_text):
    return (f"【视频标题】{title}\n"
            f"【视频转写（共 {asr_text.count(chr(10)) + 1} 行）】\n{asr_text}\n\n"
            f"【{visual_label}】\n{visual_text or '（无）'}\n\n"
            "请按系统要求输出严格 json，不要 markdown 代码块。")


def flatten_summary(data):
    parts = [str(data.get("overview") or "")]
    for key in ("highlights", "chapters", "entities"):
        for item in data.get(key) or []:
            if isinstance(item, dict):
                parts.extend(str(item.get(k) or "") for k in
                             ("text", "title", "summary", "name", "context", "evidence"))
    parts.extend(str(x) for x in (data.get("tools") or []))
    parts.extend(str(x) for x in (data.get("takeaways") or []))
    return "\n".join(parts)


def score_summary(data, evidence_blob):
    blob = norm(flatten_summary(data))
    hits = {}
    for point in KEY_POINTS:
        hits[point["id"]] = any(norm(n) in blob for n in point["needles"])
    by_source = {}
    for source in ("asr", "visual", "both"):
        ids = [p["id"] for p in KEY_POINTS if p["source"] == source]
        by_source[source] = {"hit": sum(1 for i in ids if hits[i]), "total": len(ids)}
    entities = [str(e.get("name") or "").strip() for e in (data.get("entities") or [])
                if isinstance(e, dict) and e.get("name")]
    hallucinated = [e for e in entities if norm(e) and norm(e) not in evidence_blob]
    bad = [s for s in BAD_SPELLINGS if norm(s) in blob]
    return {
        "total_hit": sum(hits.values()), "total_points": len(KEY_POINTS),
        "coverage": round(sum(hits.values()) / len(KEY_POINTS), 3),
        "visual_only_coverage": round(by_source["visual"]["hit"] / by_source["visual"]["total"], 3),
        "asr_only_coverage": round(by_source["asr"]["hit"] / by_source["asr"]["total"], 3),
        "by_source": by_source, "hits": hits,
        "entity_count": len(entities), "hallucinated_entities": hallucinated,
        "bad_spellings": bad,
        "overview_len": len(str(data.get("overview") or "")),
        "highlights": len(data.get("highlights") or []),
        "chapters": len(data.get("chapters") or []),
    }


def parse_summary(text):
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end < start:
        raise ValueError("总结输出中没有 JSON 对象")
    return json.loads(cleaned[start:end + 1])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    missing = [n for n, _ in FRAMES if not os.path.isfile(os.path.join(FRAME_DIR, n))]
    print(json.dumps({"offline_check": {"frames": len(FRAMES), "missing": missing,
                                        "key_points": len(KEY_POINTS),
                                        "network_calls": 0}}, ensure_ascii=False), flush=True)
    if missing:
        raise SystemExit(1)
    if args.offline:
        print("离线自检通过：未调用任何模型", flush=True)
        return

    key = os.environ.get("QWEN_API_KEY") or os.environ.get("DASHSCOPE_API_KEY")
    if not key:
        raise SystemExit("请通过环境变量 QWEN_API_KEY 提供密钥")
    prices = bench.load_prices()["models"].get(MODEL)
    asr_text, seg_count = load_asr()
    if not asr_text:
        raise SystemExit("生产库没有该任务的转写")
    title = (db.get(VID) or {}).get("title") or "【Re:从零开始的AI学习】感觉模型降智了怎么办？"
    report = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
              "video_id": VID, "model": MODEL, "system_prompt": llm_summary.SYSTEM_PROMPT,
              "key_source": "environment_variable_only", "key_value_recorded": False,
              "asr_segments": seg_count, "asr_chars": len(asr_text),
              "asr_text": asr_text, "key_points": KEY_POINTS,
              "frames": [n for n, _ in FRAMES], "channels": {}}

    ocr_lines, ocr_meta = local_ocr_lines()
    report["local_ocr"] = {"lines": ocr_lines, "meta": ocr_meta}
    print(json.dumps({"phase": "local_ocr", **ocr_meta}, ensure_ascii=False), flush=True)

    vlm_notes, vlm_latency, vlm_usage = [], [], []
    for name, t in FRAMES:
        try:
            text, elapsed, usage = call_vlm_frame(key, os.path.join(FRAME_DIR, name))
            vlm_notes.append(f"[{int(t)}s] {text.strip()}")
            vlm_latency.append(elapsed)
            vlm_usage.append(usage)
        except Exception as exc:
            vlm_notes.append(f"[{int(t)}s] （画面理解失败：{type(exc).__name__}）")
    report["vlm_notes"] = vlm_notes
    report["vlm_meta"] = {
        "frames": len(vlm_notes), "latencies_s": vlm_latency,
        "p50_latency_s": bench.pct(vlm_latency, 0.5), "p99_latency_s": bench.pct(vlm_latency, 0.99),
        "cost_total_cny": round(sum(bench.cost_cny(u, prices) or 0 for u in vlm_usage), 6),
        "prompt_tokens": sum((u.get("prompt_tokens") or 0) for u in vlm_usage),
        "completion_tokens": sum((u.get("completion_tokens") or 0) for u in vlm_usage),
    }
    print(json.dumps({"phase": "vlm_notes", **report["vlm_meta"]}, ensure_ascii=False), flush=True)

    ocr_text = "\n".join(ocr_lines or [])
    vlm_text = "\n".join(vlm_notes)
    channels = [
        ("A_asr_only", "画面信息（无）", ""),
        ("B_asr_ocr", "画面文字（来自本地 OCR，共 12 帧）", ocr_text),
        ("C_asr_vlm", "画面理解（来自视觉大模型，共 12 帧）", vlm_text),
    ]
    evidence_blob = norm(asr_text + "\n" + ocr_text + "\n" + vlm_text)
    for name, label, visual_text in channels:
        user = build_user(title, asr_text, label, visual_text)
        row = {"channel": name, "visual_label": label, "visual_chars": len(visual_text),
               "prompt_chars": len(user), "elapsed": None, "usage": {}, "cost_cny": None,
               "summary": None, "score": None, "error": None}
        try:
            raw, elapsed, usage = call_text(key, llm_summary.SYSTEM_PROMPT, user)
            data = parse_summary(raw)
            row.update(elapsed=elapsed, usage=usage,
                       cost_cny=bench.cost_cny(usage, prices), summary=data,
                       score=score_summary(data, evidence_blob))
        except urllib.error.HTTPError as exc:
            row["error"] = f"HTTP {exc.code}: {exc.read().decode('utf-8', 'ignore')[:200]}"
        except Exception as exc:
            row["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        report["channels"][name] = row
        print(json.dumps({"channel": name, "visual_chars": row["visual_chars"],
                          "elapsed": row["elapsed"], "error": row["error"],
                          "coverage": (row["score"] or {}).get("coverage"),
                          "visual_only": (row["score"] or {}).get("visual_only_coverage"),
                          "hallucinated": (row["score"] or {}).get("hallucinated_entities"),
                          "bad_spellings": (row["score"] or {}).get("bad_spellings")},
                         ensure_ascii=False), flush=True)

    os.makedirs(os.path.join(ROOT, "tmp"), exist_ok=True)
    output = os.path.join(ROOT, "tmp", "summary_channel_ab_" + time.strftime("%Y%m%d_%H%M%S") + ".json")
    with open(output, "w", encoding="utf-8") as file:
        json.dump(report, file, ensure_ascii=False, indent=2)
    print(f"报告：{output}", flush=True)


if __name__ == "__main__":
    main()
