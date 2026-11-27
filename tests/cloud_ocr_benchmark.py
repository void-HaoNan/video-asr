# -*- coding: utf-8 -*-
"""阶段 C 方案评估：云端 OCR 文字识别指标 + ASR/OCR 互补纠错可行性验证。

独立于流水线，不写生产库、不改 app/。Key 只从环境变量 QWEN_API_KEY 读取。

用法：
  .venv\\Scripts\\python.exe tests\\cloud_ocr_benchmark.py --offline
  set QWEN_API_KEY=<Key>
  .venv\\Scripts\\python.exe tests\\cloud_ocr_benchmark.py --phase all
报告：tmp/cloud_ocr_benchmark_<时间>.json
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
sys.path.insert(0, os.path.join(ROOT, "tests"))
import vlm_model_benchmark as bench  # noqa: E402  复用价格表与成本核算

FRAME_DIR = os.path.join(ROOT, "work", "470a634b1f08", "frames")
PRICES = os.path.join(ROOT, "tests", "vlm_model_prices.json")
HOLDOUT = os.path.join(ROOT, "tests", "vlm_correction_holdout.json")
BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"

# expected_tokens：由画面截图人工审定的关键文字（大小写/空格以画面为准）。
# 空列表表示该帧本就没有可读文字，用作负对照。
FRAMES = [
    {"frame": "f_00002.jpg", "t": 5.0, "expected": [], "note": "标题插画，仅装饰水印，无可读正文"},
    {"frame": "f_00003.jpg", "t": 10.0, "expected": ["MyGO", "mygo-app.mygo", "RiNG", "排练打卡"], "note": "动漫打卡界面，中英混排"},
    {"frame": "f_00012.jpg", "t": 55.0, "expected": ["Claude Code", "Shihipar"], "note": "人名卡片 + 中文句子"},
    {"frame": "f_00020.jpg", "t": 95.0, "expected": ["DeepSeek Harness", "DRY", "mygo-checkin"], "note": "代码/聊天界面，密集小字"},
    {"frame": "f_00042.jpg", "t": 205.0, "expected": ["checkin.ts", "dsh", "Claude Code"], "note": "工具界面，中英混排"},
    {"frame": "f_00047.jpg", "t": 230.0, "expected": ["Matt Pocock", "TypeScript", "Total TypeScript", "Token"], "note": "人名卡片，本地 OCR 曾把 CARPE DIEM 读错"},
    {"frame": "f_00059.jpg", "t": 290.0, "expected": ["Skill", "Global", "Git 存档助手"], "note": "插件列表界面"},
    {"frame": "f_00065.jpg", "t": 320.0, "expected": ["AGENTS.md", "docs"], "note": "文件树，斜杠/点号文件名"},
    {"frame": "f_00073.jpg", "t": 360.0, "expected": ["compact", "clear", "DeepSeek Harness"], "note": "命令面板，$ /compact 与 $ /clear"},
    {"frame": "f_00076.jpg", "t": 375.0, "expected": [], "note": "无文字角色帧，负对照"},
    {"frame": "f_00089.jpg", "t": 440.0, "expected": ["tidy", "DeepSeek Harness", "mygo-checkin"], "note": "聊天框，命令与路径混排"},
]

OCR_PROMPT = ("逐字输出画面中所有可见文字，按行排列，保留原有大小写、空格与标点。"
              "不要解释、不要翻译、不要补充画面里没有的内容，也不要输出坐标或位置数字。只输出文字。")
MODELS = ("qwen3.5-ocr", "qwen3.8-omni-flash", "qwen-vl-ocr")

CORRECTION_SYSTEM = """你是视频转写校对助手。你会收到一段 ASR 语音转写，以及同一时间点画面文字的 OCR 识别结果。
任务：仅当 OCR 文字里有清晰证据，能证明 ASR 中某个专名的写法写错时，才输出纠正后的完整转写；否则原样输出 ASR 文本。

铁律：
1. 没有画面文字证据时，一律原样输出，不得依据常识、产品知识或语言习惯改写。
2. 命令符号前缀（如 /、$）、标点、空格、口播口语化表达、同义词都不算错误。
3. 不得把画面里与 ASR 专名无关的文字塞进转写，不得把整句替换成画面里的其他内容。
4. 文件名、产品名、人名的大小写和连字符以画面文字为准（例如画面写 AGENTS.md 而 ASR 写 agents.md 应纠正）。
5. OCR 结果本身可能有识别错误；当 OCR 文字与目标专名明显不是同一个词时，不要据此改动。
6. 只输出纠正后的转写文本，不要解释、不要 JSON、不要 markdown。"""


def norm(text):
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", str(text or "").lower())


def load_prices():
    with open(PRICES, "r", encoding="utf-8") as file:
        return json.load(file)


def call_model(key, model, path, system, user, max_tokens=500, timeout=60):
    with open(path, "rb") as file:
        encoded = base64.b64encode(file.read()).decode("ascii")
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + encoded}},
        {"type": "text", "text": user},
    ]})
    payload = {"model": model, "messages": messages,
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


def call_text_correction(key, model, asr, ocr_text, timeout=60):
    """互补纠错环节不传图片，只传 ASR + OCR 文本（模拟用户设想的流程）。"""
    payload = {"model": model,
               "messages": [{"role": "system", "content": CORRECTION_SYSTEM},
                            {"role": "user", "content": f"【ASR 转写】\n{asr}\n\n【画面文字 OCR】\n{ocr_text or '（无）'}"}],
               "max_tokens": 400, "temperature": 0, "enable_thinking": False}
    request = urllib.request.Request(
        BASE + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    started = time.perf_counter()
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.load(response)
    return (data["choices"][0]["message"]["content"],
            round(time.perf_counter() - started, 3), data.get("usage") or {})


def local_baseline():
    """本地 RapidOCR 逐帧基线：引擎只初始化一次，记录总耗时与逐帧耗时。"""
    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    started = time.perf_counter()
    engine = RapidOCR()
    init_s = time.perf_counter() - started
    rows = []
    for item in FRAMES:
        path = os.path.join(FRAME_DIR, item["frame"])
        t = time.perf_counter()
        try:
            res, _ = engine(path)
            lines = [str(x[1]).strip() for x in (res or []) if len(x) > 1]
            scores = [float(x[2]) for x in (res or []) if len(x) > 2]
            rows.append({"frame": item["frame"], "lines": lines,
                         "text": " | ".join(lines), "elapsed": round(time.perf_counter() - t, 3),
                         "avg_confidence": round(sum(scores) / len(scores), 3) if scores else None,
                         "error": None})
        except Exception as exc:
            rows.append({"frame": item["frame"], "lines": [], "text": "",
                         "elapsed": round(time.perf_counter() - t, 3),
                         "avg_confidence": None, "error": str(exc)[:150]})
    return {"ok": True, "engine_init_s": round(init_s, 3),
            "total_s": round(time.perf_counter() - started, 3),
            "frames": len(rows), "rows": rows}


def score_ocr(text, spec, prices_model):
    blob = norm(text)
    hits = [tok for tok in spec["expected"] if norm(tok) and norm(tok) in blob]
    # 坐标框型输出：整段都是「数字,数字,...」行，视为无可用文字
    coord_lines = sum(1 for line in str(text or "").splitlines()
                      if re.fullmatch(r"[\d,\s]+", line.strip()) and len(line.strip()) >= 8)
    return {"expected_tokens": len(spec["expected"]), "hit_tokens": len(hits),
            "hit_rate": round(len(hits) / len(spec["expected"]), 3) if spec["expected"] else None,
            "missed_tokens": [t for t in spec["expected"] if norm(t) and norm(t) not in blob],
            "coord_only_lines": coord_lines,
            "usable_text": coord_lines == 0 and len(blob) > 0,
            "char_len": len(blob)}


def pct(values, q):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(len(ordered) * q))], 3)


def reanalyze(path):
    """用修正后的严格判定重算已有报告，不重新调用模型（保留原 verdict 供复核）。"""
    with open(path, "r", encoding="utf-8") as file:
        report = json.load(file)
    rows = (report.get("correction") or {}).get("rows") or []
    for row in rows:
        strict = (row.get("output") or "").strip() != (row.get("asr") or "").strip()
        row["strict_changed"] = strict
        row["verdict_original"] = row.get("verdict")
        if row["group"] == "should_fix":
            ok = (strict and norm(row.get("expected")) in norm(row.get("output"))
                  and norm(row.get("expected_original") or "") not in norm(row.get("output")))
            row["verdict"] = "correct_fix" if ok else "missed_or_wrong"
        else:
            row["verdict"] = "false_fix" if strict else "correct_keep"
    fix = [r for r in rows if r["group"] == "should_fix"]
    keep = [r for r in rows if r["group"] != "should_fix"]
    summary = (report["correction"].get("summary") or {})
    summary.update({
        "correct_fix": sum(1 for r in fix if r["verdict"] == "correct_fix"),
        "false_fix": sum(1 for r in keep if r["verdict"] == "false_fix"),
        "correction_accuracy": round(sum(1 for r in fix if r["verdict"] == "correct_fix") / len(fix), 3) if fix else None,
        "false_correction_rate": round(sum(1 for r in keep if r["verdict"] == "false_fix") / len(keep), 3) if keep else None,
    })
    report["correction"]["summary"] = summary
    report["reanalyzed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    report["reanalyze_note"] = ("按严格字符串比较重算（norm 曾掩盖 compact → /compact 的符号改动），"
                                "未重新调用模型；verdict_original 保留首轮判定")
    out = os.path.splitext(path)[0] + "_restrict.json"
    with open(out, "w", encoding="utf-8") as file:
        json.dump(report, file, ensure_ascii=False, indent=2)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    print(f"重算报告：{out}", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--phase", choices=("ocr", "correction", "all"), default="all")
    parser.add_argument("--skip-local", action="store_true")
    parser.add_argument("--reanalyze", default="", help="用严格判定重算已有报告，不调用模型")
    args = parser.parse_args()
    if args.reanalyze:
        reanalyze(args.reanalyze)
        return
    missing = [f["frame"] for f in FRAMES if not os.path.isfile(os.path.join(FRAME_DIR, f["frame"]))]
    print(json.dumps({"offline_check": {"frames": len(FRAMES), "missing": missing,
                                        "holdout": os.path.isfile(HOLDOUT),
                                        "network_calls": 0}}, ensure_ascii=False), flush=True)
    if missing:
        raise SystemExit(1)
    if args.offline:
        print("离线自检通过：未调用任何模型", flush=True)
        return

    key = os.environ.get("QWEN_API_KEY") or os.environ.get("DASHSCOPE_API_KEY")
    if not key:
        raise SystemExit("请通过环境变量 QWEN_API_KEY 提供密钥")
    prices = load_prices()["models"]
    report = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
              "key_source": "environment_variable_only", "key_value_recorded": False,
              "frame_count": len(FRAMES), "prices": prices,
              "local_baseline": None, "cloud_ocr": {}, "correction": None}

    if not args.skip_local:
        report["local_baseline"] = local_baseline()
        lb = report["local_baseline"]
        print(json.dumps({"phase": "local", "ok": lb.get("ok"), "total_s": lb.get("total_s"),
                          "engine_init_s": lb.get("engine_init_s")}, ensure_ascii=False), flush=True)

    ocr_text_by_frame = {}
    if args.phase in ("ocr", "all"):
        for model in MODELS:
            rows = []
            for spec in FRAMES:
                path = os.path.join(FRAME_DIR, spec["frame"])
                row = {"frame": spec["frame"], "t": spec["t"], "elapsed": None,
                       "usage": {}, "cost_cny": None, "text": None, "error": None}
                try:
                    text, elapsed, usage = call_model(key, model, path, None, OCR_PROMPT)
                    row.update(text=text, elapsed=elapsed, usage=usage,
                               cost_cny=bench.cost_cny(usage, prices.get(model)))
                    if model == "qwen3.5-ocr":
                        ocr_text_by_frame[spec["frame"]] = text
                    row.update(score_ocr(text, spec, model))
                except urllib.error.HTTPError as exc:
                    row["error"] = f"HTTP {exc.code}: {exc.read().decode('utf-8', 'ignore')[:150]}"
                except Exception as exc:
                    row["error"] = f"{type(exc).__name__}: {str(exc)[:150]}"
                rows.append(row)
            latencies = [r["elapsed"] for r in rows if r["elapsed"] is not None]
            usable = sum(1 for r in rows if r.get("usable_text"))
            hits = sum(r.get("hit_tokens") or 0 for r in rows)
            total_expected = sum(r.get("expected_tokens") or 0 for r in rows if r.get("expected_tokens"))
            report["cloud_ocr"][model] = {
                "rows": rows,
                "summary": {
                    "frames": len(rows), "errors": sum(1 for r in rows if r["error"]),
                    "usable_text_frames": usable,
                    "key_token_hit_rate": round(hits / total_expected, 3) if total_expected else None,
                    "key_tokens_hit": hits, "key_tokens_total": total_expected,
                    "p50_latency_s": pct(latencies, 0.5), "p90_latency_s": pct(latencies, 0.9),
                    "p99_latency_s": pct(latencies, 0.99),
                    "total_latency_s": round(sum(latencies), 3),
                    "cost_total_cny": round(sum(r["cost_cny"] or 0 for r in rows), 6),
                    "cost_per_frame_cny": round(sum(r["cost_cny"] or 0 for r in rows) / max(1, len(rows)), 8),
                    "prompt_tokens": sum((r["usage"] or {}).get("prompt_tokens") or 0 for r in rows),
                    "completion_tokens": sum((r["usage"] or {}).get("completion_tokens") or 0 for r in rows),
                }}
            print(json.dumps({"phase": "ocr", "model": model,
                              **report["cloud_ocr"][model]["summary"]}, ensure_ascii=False), flush=True)

    if args.phase in ("correction", "all"):
        if not ocr_text_by_frame:
            # 只跑 correction 时，先用主力 OCR 模型补齐所需帧的文本
            for spec in FRAMES:
                try:
                    text, _, _ = call_model(key, "qwen3.5-ocr",
                                            os.path.join(FRAME_DIR, spec["frame"]), None, OCR_PROMPT)
                    ocr_text_by_frame[spec["frame"]] = text
                except Exception:
                    ocr_text_by_frame[spec["frame"]] = ""
        with open(HOLDOUT, "r", encoding="utf-8") as file:
            samples = json.load(file)["samples"]
        rows = []
        for sample in samples:
            ocr_text = ocr_text_by_frame.get(sample["frame"], "")
            row = {"id": sample["id"], "group": sample["group"], "frame": sample["frame"],
                   "asr": sample["asr"], "expected": sample.get("expected"),
                   "expected_original": sample.get("expected_original"),
                   "ocr_text": ocr_text[:400], "output": None, "elapsed": None,
                   "usage": {}, "verdict": "error", "error": None}
            try:
                output, elapsed, usage = call_text_correction(key, "qwen3.8-omni-flash",
                                                              sample["asr"], ocr_text)
                out_norm, asr_norm = norm(output), norm(sample["asr"])
                # 必须用严格字符串比较：norm() 会去掉 / $ . - 等符号，
                # 曾把「compact → /compact」这次真实误纠掩盖成「未改动」。
                changed = (output or "").strip() != (sample["asr"] or "").strip()
                row["strict_changed"] = changed
                row["normalized_changed"] = out_norm != asr_norm
                if sample["group"] == "should_fix":
                    ok = changed and norm(sample["expected"]) in out_norm \
                         and norm(sample.get("expected_original") or "") not in out_norm
                    row["verdict"] = "correct_fix" if ok else "missed_or_wrong"
                else:
                    row["verdict"] = "false_fix" if changed else "correct_keep"
                row.update(output=output, elapsed=elapsed, usage=usage)
            except urllib.error.HTTPError as exc:
                row["error"] = f"HTTP {exc.code}: {exc.read().decode('utf-8', 'ignore')[:150]}"
            except Exception as exc:
                row["error"] = f"{type(exc).__name__}: {str(exc)[:150]}"
            rows.append(row)
        fix = [r for r in rows if r["group"] == "should_fix"]
        keep = [r for r in rows if r["group"] != "should_fix"]
        report["correction"] = {
            "rows": rows,
            "summary": {
                "samples": len(rows), "should_fix": len(fix), "should_keep": len(keep),
                "correct_fix": sum(1 for r in fix if r["verdict"] == "correct_fix"),
                "false_fix": sum(1 for r in keep if r["verdict"] == "false_fix"),
                "errors": sum(1 for r in rows if r["error"]),
                "correction_accuracy": round(sum(1 for r in fix if r["verdict"] == "correct_fix") / len(fix), 3) if fix else None,
                "false_correction_rate": round(sum(1 for r in keep if r["verdict"] == "false_fix") / len(keep), 3) if keep else None,
                "latencies_s": [r["elapsed"] for r in rows if r["elapsed"] is not None],
            }}
        print(json.dumps({"phase": "correction", **report["correction"]["summary"]},
                         ensure_ascii=False), flush=True)

    os.makedirs(os.path.join(ROOT, "tmp"), exist_ok=True)
    output = os.path.join(ROOT, "tmp", "cloud_ocr_benchmark_" + time.strftime("%Y%m%d_%H%M%S") + ".json")
    with open(output, "w", encoding="utf-8") as file:
        json.dump(report, file, ensure_ascii=False, indent=2)
    print(f"报告：{output}", flush=True)


if __name__ == "__main__":
    main()
