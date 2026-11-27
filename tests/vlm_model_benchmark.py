# -*- coding: utf-8 -*-
"""阶段 C V-3：多模型「效果 / 延迟 / 成本」横向对比（独立实验，不接入流水线）。

安全约定：
  - API Key 只从环境变量 QWEN_API_KEY（或 DASHSCOPE_API_KEY）读取，
    绝不写入任何文件、报告、日志，也不打印；
  - 生产库只读，实验前后比对转写哈希；
  - 不改写转写、不写生产库、不注册 provider、不新增设置项。

用法：
  set QWEN_API_KEY=...              # Windows；不要写进文件或命令行历史
  .venv\\Scripts\\python.exe tests\\vlm_model_benchmark.py --offline
  .venv\\Scripts\\python.exe tests\\vlm_model_benchmark.py --phase quality --prompt-variant v2
  .venv\\Scripts\\python.exe tests\\vlm_model_benchmark.py --phase quality --samples tests\\vlm_correction_holdout.json --thinking off
  .venv\\Scripts\\python.exe tests\\vlm_model_benchmark.py --phase latency --samples tests\\vlm_correction_holdout.json --thinking off
  .venv\\Scripts\\python.exe tests\\vlm_model_benchmark.py --phase all
报告：tmp/vlm_model_benchmark_<提示词>_<数据集>[_think-off]_<时间>.json

--samples 指向 self_contained 数据集时，ASR 上下文取自样本内嵌字段，实验不读生产库。
--thinking off 传 enable_thinking=false，用于消除思考模型的长尾延迟。
"""
import argparse
import base64
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "app"))
sys.path.insert(0, os.path.join(ROOT, "tests"))

import db  # noqa: E402  （只读生产库，取 ASR 上下文与校验哈希）
import vlm_correction_experiment as exp  # noqa: E402  （复用样本/提示词/判定，避免自证）

PRICES_PATH = os.path.join(ROOT, "tests", "vlm_model_prices.json")
DEFAULT_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"
GATES = {
    "correction_accuracy_ge_80pct": 0.8,
    "false_correction_le_5pct": 0.05,
    "p99_latency_le_5s": 5.0,
    "failure_rate_le_1pct": 0.01,
    "cost_per_frame_le_0_01_cny": 0.01,
}


# ---------------------------------------------------------------- 价格与成本

def load_prices():
    with open(PRICES_PATH, "r", encoding="utf-8") as file:
        return json.load(file)


def load_dataset(path):
    """默认用 step36 的原始样本；--samples 可指向完全自包含的 holdout 集。"""
    if not path:
        return exp.load_samples()
    with open(path, "r", encoding="utf-8") as file:
        return json.load(file)


def dataset_check(config):
    """离线校验：帧存在、时间点容差、分组标注、自包含上下文与帧独立性。"""
    frame_dir = os.path.join(ROOT, config["frame_dir"])
    interval = config.get("frame_interval_seconds", 5.0)
    tolerance = config.get("frame_tolerance_seconds", interval)
    problems = []
    for sample in config["samples"]:
        path = os.path.join(frame_dir, sample["frame"])
        if not os.path.isfile(path):
            problems.append(f"{sample['id']}: 缺少帧 {sample['frame']}")
            continue
        frame_t = (int(sample["frame"][2:7]) - 1) * interval
        if sample["group"] != "no_evidence" and abs(frame_t - sample["t"]) > tolerance:
            problems.append(f"{sample['id']}: 帧时间点 {frame_t}s 与 ASR {sample['t']}s 偏差超过 {tolerance}s")
        if sample["group"] == "no_evidence" and frame_t == round(sample["t"] / interval) * interval:
            problems.append(f"{sample['id']}: 负对照不应使用目标时间点的帧")
        if sample["group"] == "should_fix" and not sample.get("expected"):
            problems.append(f"{sample['id']}: 应纠错样本缺少 expected")
        if sample["group"] != "should_fix" and sample.get("expected"):
            problems.append(f"{sample['id']}: 不应纠错样本不应有 expected")
        if config.get("self_contained") and not sample.get("context"):
            problems.append(f"{sample['id']}: 自包含数据集缺少内嵌 context")
    if config.get("excluded_frames"):
        used = set(config["excluded_frames"])
        for sample in config["samples"]:
            if sample["frame"] in used:
                problems.append(f"{sample['id']}: 复用了原始样本帧 {sample['frame']}")
    groups = {}
    for sample in config["samples"]:
        groups[sample["group"]] = groups.get(sample["group"], 0) + 1
    return {"ok": not problems, "problems": problems, "groups": groups,
            "total": len(config["samples"]),
            "self_contained": bool(config.get("self_contained")),
            "frame_tolerance_seconds": tolerance,
            "distinct_frames": len({s["frame"] for s in config["samples"]})}


def build_prompt(sample, config):
    """自包含数据集直接用内嵌上下文，完全不读生产库。"""
    if config.get("self_contained") and sample.get("context"):
        return exp.USER_TEMPLATE.format(t=sample["t"], asr=sample["asr"],
                                       context=sample["context"])
    return exp.build_prompt(sample, config["video_id"])


def cost_cny(usage, price):
    """按官方公开单价 + 实测 token 估算单次调用费用；无单价返回 None，不编造。"""
    if not usage or not price:
        return None
    completion = usage.get("completion_tokens") or 0
    out_price = price.get("output_per_million")
    if out_price is None:
        return None
    details = usage.get("prompt_tokens_details") or {}
    if price.get("modality_split"):
        text = details.get("text_tokens") or 0
        image = details.get("image_tokens") or 0
        text_price = price.get("text_input_per_million")
        image_price = price.get("image_input_per_million")
        if text_price is None or image_price is None:
            return None
        input_cost = text * text_price + image * image_price
    else:
        in_price = price.get("input_per_million")
        if in_price is None:
            return None
        input_cost = (usage.get("prompt_tokens") or 0) * in_price
    return round((input_cost + completion * out_price) / 1_000_000, 8)


def pct(values, q):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(len(ordered) * q))], 3)


# ---------------------------------------------------------------- 调用与样本

def call_api(base, api_key, model, frame_path, system_prompt, user_text,
             max_tokens=300, timeout=90, extra_payload=None):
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
        "max_tokens": max_tokens,
        "temperature": 0,
    }
    if extra_payload:
        payload.update(extra_payload)
    request = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
    )
    started = time.perf_counter()
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.load(response)
    elapsed = time.perf_counter() - started
    return data["choices"][0]["message"]["content"], elapsed, data.get("usage") or {}


def load_segments(video_id):
    with sqlite3.connect(db.DB_PATH) as conn:
        return conn.execute(
            "SELECT start,text FROM segments WHERE video_id=? ORDER BY idx", (video_id,)
        ).fetchall()


def latency_probes(config, count):
    """从已有 96 张帧中均匀取 count 张，构造与质量实验等长输入的延迟探针。"""
    frame_dir = os.path.join(ROOT, config["frame_dir"])
    files = sorted(f for f in os.listdir(frame_dir)
                   if f.startswith("f_") and f.lower().endswith(".jpg"))
    if not files:
        return []
    step = len(files) / max(1, count)
    picked, seen = [], set()
    for i in range(count):
        name = files[min(len(files) - 1, int(i * step))]
        if name in seen:
            continue
        seen.add(name)
        t = (int(name[2:7]) - 1) * config["frame_interval_seconds"]
        picked.append((name, t))
    # 自包含数据集：循环复用内嵌的 ASR + 上下文，不读生产库
    if config.get("self_contained"):
        pool = [(s["asr"], s.get("context", "")) for s in config["samples"]]
        return [{"frame": name, "t": t,
                 "text": exp.USER_TEMPLATE.format(t=t, asr=pool[i % len(pool)][0],
                                                  context=pool[i % len(pool)][1])}
                for i, (name, t) in enumerate(picked)]
    segments = load_segments(config["video_id"])
    # 每张帧用它自己时间点最近的 ASR 片段，保持输入规模与真实纠错请求一致
    probes = []
    for name, t in picked:
        nearest = min(segments, key=lambda row: abs(row[0] - t))[1] if segments else "（该时间点无转写）"
        sample = {"t": t, "asr": nearest}
        probes.append({"frame": name, "t": t, "text": build_prompt(sample, config)})
    return probes


# ---------------------------------------------------------------- 统计

def summarize_quality(rows, price):
    fix = [r for r in rows if r["group"] == "should_fix"]
    keep = [r for r in rows if r["group"] != "should_fix"]
    errors = [r for r in rows if r["error"]]
    latencies = [r["elapsed"] for r in rows if r["elapsed"] is not None]
    costs = [r["cost_cny"] for r in rows if r["cost_cny"] is not None]
    accuracy = round(sum(1 for r in fix if r["verdict"] == "correct_fix") / len(fix), 4) if fix else None
    false_rate = round(sum(1 for r in keep if r["verdict"] == "false_fix") / len(keep), 4) if keep else None
    failure_rate = round(len(errors) / len(rows), 4) if rows else None
    total_cost = round(sum(costs), 6) if costs else None
    per_frame = round(total_cost / len(costs), 8) if costs else None
    return {
        "samples": len(rows), "should_fix": len(fix), "should_keep": len(keep),
        "correct_fix": sum(1 for r in fix if r["verdict"] == "correct_fix"),
        "missed": sum(1 for r in fix if r["verdict"] == "missed"),
        "correct_keep": sum(1 for r in keep if r["verdict"] == "correct_keep"),
        "false_fix": sum(1 for r in keep if r["verdict"] == "false_fix"),
        "errors": len(errors),
        "correction_accuracy": accuracy, "false_correction_rate": false_rate,
        "failure_rate": failure_rate,
        "p50_latency_s": pct(latencies, 0.5), "p90_latency_s": pct(latencies, 0.9),
        "p99_latency_s": pct(latencies, 0.99),
        "prompt_tokens": sum((r["usage"] or {}).get("prompt_tokens") or 0 for r in rows),
        "completion_tokens": sum((r["usage"] or {}).get("completion_tokens") or 0 for r in rows),
        "total_tokens": sum((r["usage"] or {}).get("total_tokens") or 0 for r in rows),
        "cost_total_cny": total_cost, "cost_per_frame_cny": per_frame,
        "priced_calls": len(costs),
        "cost_note": "按官方公开原价 × 实测 token 估算，非账单实测；未收录单价的模型为 null",
    }


def summarize_latency(rows, price):
    latencies = [r["elapsed"] for r in rows if r["elapsed"] is not None]
    costs = [r["cost_cny"] for r in rows if r["cost_cny"] is not None]
    p99 = pct(latencies, 0.99)
    return {
        "frames": len(rows), "errors": sum(1 for r in rows if r["error"]),
        "failure_rate": round(sum(1 for r in rows if r["error"]) / len(rows), 4) if rows else None,
        "p50_latency_s": pct(latencies, 0.5), "p90_latency_s": pct(latencies, 0.9),
        "p99_latency_s": p99, "max_latency_s": round(max(latencies), 3) if latencies else None,
        "mean_latency_s": round(sum(latencies) / len(latencies), 3) if latencies else None,
        "cost_total_cny": round(sum(costs), 6) if costs else None,
        "cost_per_frame_cny": round(sum(costs) / len(costs), 8) if costs else None,
        "p99_gate_pass": p99 is not None and p99 <= GATES["p99_latency_le_5s"],
    }


def model_gates(quality, latency):
    p99 = (latency or {}).get("p99_latency_s", quality["p99_latency_s"])
    cost = (latency or {}).get("cost_per_frame_cny", quality["cost_per_frame_cny"])
    checks = {
        "correction_accuracy_ge_80pct": quality["correction_accuracy"] is not None
                                        and quality["correction_accuracy"] >= GATES["correction_accuracy_ge_80pct"],
        "false_correction_le_5pct": quality["false_correction_rate"] is not None
                                    and quality["false_correction_rate"] <= GATES["false_correction_le_5pct"],
        "failure_rate_le_1pct": quality["failure_rate"] is not None
                                and quality["failure_rate"] <= GATES["failure_rate_le_1pct"],
        "p99_latency_le_5s": p99 is not None and p99 <= GATES["p99_latency_le_5s"],
        "cost_per_frame_le_0_01_cny": cost is not None and cost <= GATES["cost_per_frame_le_0_01_cny"],
    }
    return {"checks": checks, "all_pass": all(checks.values()),
            "p99_source": "latency_50_frames" if latency else "quality_13_samples",
            "cost_source": "latency_50_frames" if latency else "quality_13_samples"}


# ---------------------------------------------------------------- 运行

def offline_check(prices, config, models, latency_frames):
    problems = []
    check = dataset_check(config)
    if not check["ok"]:
        problems.extend(check["problems"])
    for model in models:
        if model not in prices["models"]:
            problems.append(f"价格表缺少模型 {model}")
    frame_dir = os.path.join(ROOT, config["frame_dir"])
    files = [f for f in os.listdir(frame_dir) if f.lower().endswith(".jpg")]
    if len(files) < latency_frames:
        problems.append(f"帧数 {len(files)} 少于延迟压测目标 {latency_frames}")
    return {"ok": not problems, "problems": problems, "models": models,
            "dataset_check": check, "sample_count": len(config["samples"]),
            "available_frames": len(files), "latency_frames": latency_frames,
            "pricing_source": prices["_source"], "pricing_verified_at": prices["_verified_at"],
            "network_calls": 0, "api_key_required": False}


def run_quality(base, key, model, config, samples, price, system_prompt, extra_payload=None):
    frame_dir = os.path.join(ROOT, config["frame_dir"])
    rows = []
    for sample in samples:
        row = {"id": sample["id"], "group": sample["group"], "frame": sample["frame"],
               "t": sample["t"], "elapsed": None, "usage": {}, "cost_cny": None,
               "verdict": "error", "answer": None, "raw": None, "error": None}
        try:
            raw, elapsed, usage = call_api(
                base, key, model, os.path.join(frame_dir, sample["frame"]),
                system_prompt, build_prompt(sample, config),
                extra_payload=extra_payload
            )
            answer = exp.parse_answer(raw)
            row.update(raw=raw, elapsed=round(elapsed, 3), usage=usage,
                       cost_cny=cost_cny(usage, price), answer=answer,
                       verdict=exp.judge(sample, answer))
        except urllib.error.HTTPError as exc:
            row["error"] = f"HTTP {exc.code}: {exc.read().decode('utf-8', 'ignore')[:200]}"
        except Exception as exc:
            row["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        rows.append(row)
    return rows


def run_latency(base, key, model, config, probes, price, system_prompt, extra_payload=None):
    frame_dir = os.path.join(ROOT, config["frame_dir"])
    rows = []
    for probe in probes:
        row = {"frame": probe["frame"], "t": probe["t"], "elapsed": None,
               "usage": {}, "cost_cny": None, "error": None}
        try:
            _, elapsed, usage = call_api(
                base, key, model, os.path.join(frame_dir, probe["frame"]),
                system_prompt, probe["text"], max_tokens=120,
                extra_payload=extra_payload
            )
            row.update(elapsed=round(elapsed, 3), usage=usage, cost_cny=cost_cny(usage, price))
        except urllib.error.HTTPError as exc:
            row["error"] = f"HTTP {exc.code}: {exc.read().decode('utf-8', 'ignore')[:200]}"
        except Exception as exc:
            row["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        rows.append(row)
    return rows


def reanalyze(path, prices):
    with open(path, "r", encoding="utf-8") as file:
        report = json.load(file)
    for model, block in (report.get("models") or {}).items():
        price = prices["models"].get(model)
        for phase, key in (("quality", "rows"), ("latency", "rows")):
            data = block.get(phase) or {}
            for row in data.get(key) or []:
                row["cost_cny"] = cost_cny(row.get("usage") or {}, price)
            if data.get(key):
                if phase == "quality":
                    data["summary"] = summarize_quality(data[key], price)
                else:
                    data["summary"] = summarize_latency(data[key], price)
        block["gates"] = model_gates(block.get("quality", {}).get("summary", {}),
                                     block.get("latency", {}).get("summary"))
    report["prices_snapshot"] = prices
    report["reanalyzed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    output = os.path.splitext(path)[0] + "_recosted.json"
    with open(output, "w", encoding="utf-8") as file:
        json.dump(report, file, ensure_ascii=False, indent=2)
    print(f"成本重算完成（未调用模型）：{output}", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=("quality", "latency", "all"), default="all")
    parser.add_argument("--models", default="", help="逗号分隔，覆盖价格表 default_models")
    parser.add_argument("--latency-models", default="", help="逗号分隔；all 阶段默认自动选达标且最快的 2 个")
    parser.add_argument("--latency-frames", type=int, default=50)
    parser.add_argument("--limit", type=int, default=0, help="质量实验每模型只跑前 N 条样本（调试用）")
    parser.add_argument("--prompt-variant", choices=("v2", "v3"), default="v2",
                        help="v3 收紧命令符号前缀、证据关联与不确定性边界；属同集调参，非泛化证明")
    parser.add_argument("--samples", default="",
                        help="样本集路径；默认 tests/vlm_correction_samples.json，可指定自包含 holdout 集")
    parser.add_argument("--thinking", choices=("default", "off", "budget"), default="default",
                        help="off 传 enable_thinking=false；budget 传 thinking_budget，用于测思考链长尾")
    parser.add_argument("--thinking-budget", type=int, default=0, help="thinking=budget 时的 token 上限")
    parser.add_argument("--offline", action="store_true", help="只校验配置，不调用模型")
    parser.add_argument("--reanalyze", default="", help="用当前价格表重算已有报告成本，不调用模型")
    args = parser.parse_args()

    prices = load_prices()
    if args.reanalyze:
        reanalyze(args.reanalyze, prices)
        return

    config = load_dataset(args.samples)
    models = [m.strip() for m in (args.models or ",".join(prices["default_models"])).split(",") if m.strip()]
    check = offline_check(prices, config, models, args.latency_frames)
    print(json.dumps({"offline_check": check}, ensure_ascii=False), flush=True)
    if not check["ok"]:
        raise SystemExit(1)
    if args.offline:
        print("离线自检通过：未调用任何模型、未读取 API Key", flush=True)
        return

    api_key = os.environ.get("QWEN_API_KEY") or os.environ.get("DASHSCOPE_API_KEY")
    if not api_key:
        raise SystemExit("请通过环境变量 QWEN_API_KEY 提供密钥（勿写入文件）")
    base = os.environ.get("QWEN_API_BASE") or DEFAULT_BASE
    system_prompt = exp.PROMPT_VARIANTS[args.prompt_variant]
    extra_payload = None
    if args.thinking == "off":
        extra_payload = {"enable_thinking": False}
    elif args.thinking == "budget":
        if args.thinking_budget <= 0:
            raise SystemExit("thinking=budget 需要 --thinking-budget > 0")
        extra_payload = {"enable_thinking": True, "thinking_budget": args.thinking_budget}
    samples = config["samples"][:args.limit] if args.limit else config["samples"]
    before = exp.production_digest()
    dataset_tag = "holdout" if config.get("self_contained") else "base"
    report = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "video_id": config["video_id"], "api_base": base,
        "key_source": "environment_variable_only", "key_value_recorded": False,
        "prompt_variant": args.prompt_variant, "phase": args.phase,
        "system_prompt": system_prompt,
        "samples_path": args.samples or "tests/vlm_correction_samples.json",
        "dataset_tag": dataset_tag,
        "self_contained": bool(config.get("self_contained")),
        "asr_source": config.get("asr_source", "step36 原始样本所用生产转写"),
        "thinking_mode": args.thinking, "thinking_budget": args.thinking_budget,
        "extra_payload": extra_payload,
        "prices_snapshot": prices,
        "production_db_readonly": True, "production_before": before,
        "models": {},
    }

    if args.phase in ("quality", "all"):
        for model in models:
            rows = run_quality(base, api_key, model, config, samples,
                               prices["models"].get(model), system_prompt, extra_payload)
            summary = summarize_quality(rows, prices["models"].get(model))
            report["models"].setdefault(model, {})["quality"] = {"rows": rows, "summary": summary}
            print(json.dumps({"model": model, "phase": "quality",
                              "accuracy": summary["correction_accuracy"],
                              "false_rate": summary["false_correction_rate"],
                              "errors": summary["errors"],
                              "p50": summary["p50_latency_s"],
                              "cost_per_frame": summary["cost_per_frame_cny"]},
                             ensure_ascii=False), flush=True)

    latency_models = [m.strip() for m in args.latency_models.split(",") if m.strip()]
    if args.phase in ("latency", "all") and not latency_models:
        if args.phase == "latency":
            latency_models = models[:2]
        else:
            eligible = []
            for model in models:
                summary = report["models"].get(model, {}).get("quality", {}).get("summary")
                if summary and summary["correction_accuracy"] is not None \
                        and summary["correction_accuracy"] >= GATES["correction_accuracy_ge_80pct"] \
                        and (summary["false_correction_rate"] or 1) <= GATES["false_correction_le_5pct"]:
                    eligible.append((summary["p50_latency_s"] or 999, model))
            latency_models = [m for _, m in sorted(eligible)[:2]]
    if args.phase in ("latency", "all") and latency_models:
        probes = latency_probes(config, args.latency_frames)
        print(json.dumps({"phase": "latency", "models": latency_models,
                          "frames": len(probes)}, ensure_ascii=False), flush=True)
        for model in latency_models:
            rows = run_latency(base, api_key, model, config, probes,
                               prices["models"].get(model), system_prompt, extra_payload)
            summary = summarize_latency(rows, prices["models"].get(model))
            report["models"].setdefault(model, {})["latency"] = {"rows": rows, "summary": summary}
            print(json.dumps({"model": model, "phase": "latency",
                              "p50": summary["p50_latency_s"], "p90": summary["p90_latency_s"],
                              "p99": summary["p99_latency_s"], "errors": summary["errors"],
                              "cost_per_frame": summary["cost_per_frame_cny"]},
                             ensure_ascii=False), flush=True)

    for model, block in report["models"].items():
        quality = (block.get("quality") or {}).get("summary")
        latency = (block.get("latency") or {}).get("summary")
        if quality:
            block["gates"] = model_gates(quality, latency)

    after = exp.production_digest()
    report["production_after"] = after
    report["production_unchanged"] = before == after
    os.makedirs(os.path.join(ROOT, "tmp"), exist_ok=True)
    thinking_tag = "" if args.thinking == "default" else "_think-" + args.thinking
    output = os.path.join(ROOT, "tmp", "vlm_model_benchmark_" + args.prompt_variant
                          + "_" + dataset_tag + thinking_tag
                          + "_" + time.strftime("%Y%m%d_%H%M%S") + ".json")
    with open(output, "w", encoding="utf-8") as file:
        json.dump(report, file, ensure_ascii=False, indent=2)
    print(json.dumps({m: b.get("gates", {}) for m, b in report["models"].items()},
                     ensure_ascii=False, indent=2), flush=True)
    print(f"报告：{output}", flush=True)
    print(f"生产转写未变化：{before == after}", flush=True)
    if not report["production_unchanged"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
