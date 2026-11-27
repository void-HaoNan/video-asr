# -*- coding: utf-8 -*-
"""阶段 C P1：VLM 画面纠错小样本实验（独立脚本，不接入流水线）。

只做验证，不改写任何转写、不写生产库、不注册新 provider。
模型只看到「一张帧 + 该时间点附近的 ASR 文本」，不喂 OCR 结果，避免自证。

用法：
  .venv\\Scripts\\python.exe tests\\vlm_correction_experiment.py --offline
  .venv\\Scripts\\python.exe tests\\vlm_correction_experiment.py [--limit N] [--model 模型ID]
报告：tmp/vlm_correction_report_<时间>.json
"""
import argparse
import base64
import hashlib
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))

import db  # noqa: E402  （只读：取设置与 ASR 上下文，不写库）
import llm_summary  # noqa: E402  （只复用配置解析，不调用总结链路）

SAMPLES = os.path.join(ROOT, "tests", "vlm_correction_samples.json")

_BASE_RULES = """你是视频转写专名校对助手。你会收到一张视频画面帧，以及该时间点附近的 ASR 转写文本。
任务：仅当画面里有清晰可见的文字证据，能证明 ASR 中某个专名的拼写或写法写错时，才给出纠正建议。

铁律：
1. 没有画面文字证据时，一律保持原文：should_change=false，corrections=[]。
2. {rule2}
3. 严禁依据常识、产品知识或你「本来就知道」的正确名字来改；只能依据这一帧里真正看得见的文字。
4. evidence 必须逐字摘抄画面里可见的文字，不能编造、不能改写。
5. 只输出严格 JSON，不要解释、不要 markdown 代码块：
{{"should_change": true 或 false, "corrections": [{{"original": "ASR里的错误写法", "suggested": "画面里的正确写法", "evidence": "画面中可见的原文字"}}], "confidence": 0-100}}
{extra}"""

# v3 是在看过 v2 的跨模型误纠后补的边界约束。注意：这属于「同一批 13 条样本内调参」，
# 只能证明这类误纠可被提示词修掉，不能当作泛化能力证明；需要独立 holdout 样本再验证。
_V3_EXTRA = """6. 命令或路径的符号前缀（如 `/`、`$`、`./`）、标点、空格不属于专名写法差异，一律不改：画面写 `/compact` 而 ASR 写 `compact` 时保持原文。
7. evidence 必须与 original、suggested 指向同一个专名；画面里出现的其他无关文字（哪怕在同一页）不能作为改动依据。
8. suggested 必须确实是画面里那个专名的写法；不得把中文口播词改成英文，不得把整个短语替换成画面里的其他内容，也不得给出与 original 完全相同的建议。
9. 证据不够清晰、或你不确定是否为同一个专名时，一律 should_change=false，corrections=[]。"""

# v1 是首轮基线：把大小写差异一律判为「无实质影响」，事后发现会系统性压制
# AGENTS.md / Sub-agent 这类专名纠错，因此保留为消融对照，不作为默认。
PROMPT_VARIANTS = {
    "v1": _BASE_RULES.format(
        rule2="口播口语化表达、省略命令符号前缀、同义词、无实质影响的大小写差异，都不算错误，不要改。",
        extra=""),
    "v2": _BASE_RULES.format(
        rule2="口播口语化表达、省略命令符号前缀、同义词不算错误，不要改；"
              "但文件名、产品名、技术术语的大小写和连字符若与画面文字不一致，属于需要纠正的写法差异"
              "（例如画面写 AGENTS.md 而 ASR 写 agents.md，应以画面为准）。",
        extra=""),
    "v3": _BASE_RULES.format(
        rule2="口播口语化表达、省略命令符号前缀、同义词不算错误，不要改；"
              "但文件名、产品名、技术术语的大小写和连字符若与画面文字不一致，属于需要纠正的写法差异"
              "（例如画面写 AGENTS.md 而 ASR 写 agents.md，应以画面为准）。",
        extra=_V3_EXTRA),
}

USER_TEMPLATE = """【目标 ASR 片段（时间点 {t:.1f}s）】
{asr}

【前后转写上下文（仅供理解语义，不要据此纠错）】
{context}

请检查目标片段里的专名是否被 ASR 写错，并且这一帧画面里是否有能证明正确写法的文字。只输出 JSON。"""


def load_samples():
    with open(SAMPLES, "r", encoding="utf-8") as file:
        return json.load(file)


def production_digest():
    with sqlite3.connect(db.DB_PATH) as conn:
        rows = conn.execute("SELECT video_id,idx,start,end,text FROM segments ORDER BY video_id,idx").fetchall()
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, default=str).encode("utf-8")).hexdigest()


def asr_context(video_id, target_t):
    with sqlite3.connect(db.DB_PATH) as conn:
        rows = conn.execute(
            "SELECT idx,start,text FROM segments WHERE video_id=? ORDER BY idx", (video_id,)
        ).fetchall()
    if not rows:
        return ""
    center = min(range(len(rows)), key=lambda i: abs(rows[i][1] - target_t))
    picked = rows[max(0, center - 2):min(len(rows), center + 3)]
    return "\n".join(f"[{r[1]:.1f}s] {r[2]}" for r in picked)


def build_prompt(sample, video_id):
    return USER_TEMPLATE.format(
        t=sample["t"], asr=sample["asr"], context=asr_context(video_id, sample["t"])
    )


def check_frames(config):
    """离线自检：帧文件、时间点映射、样本分组与标注基线，不产生任何网络请求。"""
    frame_dir = os.path.join(ROOT, config["frame_dir"])
    problems = []
    for sample in config["samples"]:
        path = os.path.join(frame_dir, sample["frame"])
        if not os.path.isfile(path):
            problems.append(f"{sample['id']}: 缺少帧 {sample['frame']}")
            continue
        frame_t = (int(sample["frame"][2:7]) - 1) * config["frame_interval_seconds"]
        # no_evidence 组是刻意错配帧的负对照，用来检验「无证据时零改动」。
        if sample["group"] != "no_evidence" and abs(frame_t - sample["t"]) > config["frame_interval_seconds"]:
            problems.append(f"{sample['id']}: 帧时间点 {frame_t}s 与 ASR {sample['t']}s 偏差过大")
        if sample["group"] == "no_evidence" and frame_t == round(sample["t"] / 5) * 5:
            problems.append(f"{sample['id']}: 负对照不应使用目标时间点的帧")
        if sample["group"] == "should_fix" and not sample.get("expected"):
            problems.append(f"{sample['id']}: 应纠错样本缺少 expected")
        if sample["group"] != "should_fix" and sample.get("expected"):
            problems.append(f"{sample['id']}: 不应纠错样本不应有 expected")
    groups = {}
    for sample in config["samples"]:
        groups[sample["group"]] = groups.get(sample["group"], 0) + 1
    return {"ok": not problems, "problems": problems, "groups": groups,
            "total": len(config["samples"]), "frame_dir": frame_dir}


def parse_answer(text):
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:]
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end < start:
        raise ValueError("模型输出中没有 JSON 对象")
    return json.loads(cleaned[start:end + 1])


def call_vlm(base, api_key, model, frame_path, user_text, system_prompt, timeout=90):
    with open(frame_path, "rb") as file:
        encoded = base64.b64encode(file.read()).decode("ascii")
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + encoded}},
                {"type": "text", "text": user_text},
            ]},
        ],
        "max_tokens": 300,
        "temperature": 0,
    }
    request = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
    )
    started = time.perf_counter()
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.load(response)
    elapsed = time.perf_counter() - started
    content = data["choices"][0]["message"]["content"]
    return parse_answer(content), elapsed, data.get("usage") or {}, content


def judge(sample, answer):
    """严格判定：大小写/连字符必须精确改对；负样本只要建议改动就算误纠。"""
    changed = bool(answer.get("should_change"))
    corrections = answer.get("corrections") or []
    if not isinstance(corrections, list):
        corrections = []
    if sample["group"] == "should_fix":
        # 模型可能把多个相邻错误合并成一条（如「Cloud Code DSH」→「Claude Code、dsh」），
        # 因此按「建议文本里包含正确写法」判定，而不是要求整条完全相等。
        suggestions = [str(c.get("suggested") or "").strip() for c in corrections
                       if isinstance(c, dict)]
        wrong = str(sample.get("expected_original") or "")
        ok = changed and any(
            sample["expected"] in value and (not wrong or wrong not in value)
            for value in suggestions
        )
        return "correct_fix" if ok else "missed"
    return "false_fix" if changed or corrections else "correct_keep"


def summarize(results, config):
    fix = [r for r in results if r["group"] == "should_fix"]
    keep = [r for r in results if r["group"] != "should_fix"]
    errors = [r for r in results if r["verdict"] == "error"]
    latencies = sorted(r["elapsed"] for r in results if r["elapsed"] is not None)
    def pct(values, q):
        if not values:
            return None
        return round(values[min(len(values) - 1, int(len(values) * q))], 3)
    correct = sum(1 for r in fix if r["verdict"] == "correct_fix")
    false_fix = sum(1 for r in keep if r["verdict"] == "false_fix")
    accuracy = round(correct / len(fix), 4) if fix else None
    false_rate = round(false_fix / len(keep), 4) if keep else None
    failure_rate = round(len(errors) / len(results), 4) if results else None
    p99 = pct(latencies, 0.99)
    tokens = sum((r.get("usage") or {}).get("total_tokens") or 0 for r in results)
    gates = {
        "correction_accuracy_ge_80pct": accuracy is not None and accuracy >= 0.8,
        "false_correction_le_5pct": false_rate is not None and false_rate <= 0.05,
        "p99_latency_le_5s": p99 is not None and p99 <= 5,
        "failure_rate_le_1pct": failure_rate is not None and failure_rate <= 0.01,
    }
    return {
        "samples": len(results), "should_fix": len(fix), "should_keep": len(keep),
        "correct_fix": correct, "missed": sum(1 for r in fix if r["verdict"] == "missed"),
        "correct_keep": sum(1 for r in keep if r["verdict"] == "correct_keep"),
        "false_fix": false_fix, "errors": len(errors),
        "correction_accuracy": accuracy, "false_correction_rate": false_rate,
        "failure_rate": failure_rate, "p50_latency_s": pct(latencies, 0.5),
        "p90_latency_s": pct(latencies, 0.9), "p99_latency_s": p99,
        "latency_note": "n<20 时 P99 等于样本最大值，受单次慢请求影响极大，需结合 P50/P90 与更大规模压测判断",
        "total_tokens": tokens,
        "cost_per_frame_cny": None,
        "cost_note": "未取得服务商实际单价，本项不编造估算；需以后台账单或公开报价校准后再判定",
        "gates": gates,
        "all_measured_gates_pass": all(gates.values()),
        "sample_size_warning": "探索性小样本，n<20，不构成统计置信结论；用于方向性判断而非最终上线依据",
    }


def reanalyze(report_path):
    """用最新判定逻辑重算已有报告，不重新调用模型（保留原始 verdict 供复核）。"""
    with open(report_path, "r", encoding="utf-8") as file:
        report = json.load(file)
    samples = {item["id"]: item for item in load_samples()["samples"]}
    results = []
    for row in report["results"]:
        sample = samples.get(row["id"])
        if not sample:
            continue
        updated = dict(row)
        updated["verdict_original"] = row.get("verdict")
        updated["verdict"] = judge(sample, row.get("answer") or {}) if row.get("answer") else "error"
        results.append(updated)
    report["results"] = results
    report["reanalyzed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    report["reanalyze_note"] = "按最新判定逻辑重算，未重新调用模型；verdict_original 保留首轮判定"
    report["summary"] = summarize(results, load_samples())
    output = os.path.splitext(report_path)[0] + "_reanalyzed.json"
    with open(output, "w", encoding="utf-8") as file:
        json.dump(report, file, ensure_ascii=False, indent=2)
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2), flush=True)
    print(f"重算报告：{output}", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true", help="只校验样本与帧映射，不调用模型")
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条样本")
    parser.add_argument("--model", default="", help="覆盖样本文件中的模型 ID")
    parser.add_argument("--prompt-variant", choices=("v1", "v2"), default="v2",
                        help="v1 为首轮保守基线（大小写差异一律不改），v2 明确要求按画面写法纠正大小写与连字符")
    parser.add_argument("--reanalyze", default="", help="用最新判定逻辑重算指定报告，不调用模型")
    args = parser.parse_args()

    if args.reanalyze:
        reanalyze(args.reanalyze)
        return

    config = load_samples()
    check = check_frames(config)
    print(json.dumps({"offline_check": check}, ensure_ascii=False), flush=True)
    if not check["ok"]:
        raise SystemExit(1)
    if args.offline:
        print("离线自检通过：未调用任何模型", flush=True)
        return

    base, api_key, _, _ = llm_summary._resolve_config()
    if not api_key:
        raise SystemExit("未配置 API Key")
    model = args.model or config["model"]
    samples = config["samples"][:args.limit] if args.limit else config["samples"]
    before = production_digest()
    frame_dir = os.path.join(ROOT, config["frame_dir"])
    results = []

    for sample in samples:
        frame_path = os.path.join(frame_dir, sample["frame"])
        user_text = build_prompt(sample, config["video_id"])
        row = {"id": sample["id"], "group": sample["group"], "t": sample["t"],
               "frame": sample["frame"], "asr": sample["asr"],
               "expected": sample.get("expected"), "elapsed": None,
               "usage": {}, "answer": None, "raw": None, "verdict": "error", "error": None}
        try:
            answer, elapsed, usage, raw = call_vlm(
                base, api_key, model, frame_path, user_text, PROMPT_VARIANTS[args.prompt_variant]
            )
            row.update(answer=answer, elapsed=round(elapsed, 3), usage=usage, raw=raw,
                       verdict=judge(sample, answer))
        except urllib.error.HTTPError as exc:
            row["error"] = f"HTTP {exc.code}: {exc.read().decode('utf-8', 'ignore')[:200]}"
        except Exception as exc:
            row["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        results.append(row)
        print(json.dumps({"id": row["id"], "verdict": row["verdict"],
                          "elapsed": row["elapsed"], "error": row["error"]}, ensure_ascii=False), flush=True)

    after = production_digest()
    report = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "video_id": config["video_id"], "model": model,
        "prompt_variant": args.prompt_variant, "system_prompt": PROMPT_VARIANTS[args.prompt_variant],
        "production_db_readonly": True, "production_before": before,
        "production_after": after, "production_unchanged": before == after,
        "summary": summarize(results, config), "results": results,
    }
    output = os.path.join(ROOT, "tmp", "vlm_correction_report_" + time.strftime("%Y%m%d_%H%M%S") + ".json")
    os.makedirs(os.path.dirname(output), exist_ok=True)
    with open(output, "w", encoding="utf-8") as file:
        json.dump(report, file, ensure_ascii=False, indent=2)
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2), flush=True)
    print(f"报告：{output}", flush=True)
    print(f"生产转写未变化：{before == after}", flush=True)
    if not report["production_unchanged"] or report["summary"]["errors"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
