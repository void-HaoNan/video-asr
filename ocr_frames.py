#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
画面文字识别（OCR）
流程：按时间间隔抽帧 → RapidOCR 识别 → 过滤低置信 → 相邻同文合并 → 抽取 URL/邮箱
输出：
{
  "enabled": true,
  "engine": "rapidocr-onnxruntime",
  "frames": 120,
  "interval": 5.0,
  "blocks": [{"start": 0.0, "end": 15.0, "text": "...", "lines": [...], "urls": [...]}],
  "urls": ["https://..."],
  "status": "ok|partial|failed",
  "error": null
}
"""
import difflib
import json
import os
import re
import subprocess
import sys

URL_RE = re.compile(r"(https?://[^\s，。；、）)\]]+|www\.[^\s，。；、）)\]]+|[a-zA-Z0-9-]+\.(?:com|cn|net|org|io|ai)(?:/[^\s，。；、）)\]]*)?)")
EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")


def _probe_duration(path):
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
        capture_output=True, text=True,
    )
    try:
        return float(p.stdout.strip())
    except ValueError:
        return 0.0


def _norm(s):
    return re.sub(r"\s+", "", s).lower()


def sample_frames(video, out_dir, fps=0.2, max_frames=400, max_width=1280):
    os.makedirs(out_dir, exist_ok=True)
    for f in os.listdir(out_dir):
        if f.startswith("f_") and f.endswith(".jpg"):
            os.remove(os.path.join(out_dir, f))

    duration = _probe_duration(video)
    if duration <= 0:
        raise RuntimeError("无法读取视频时长，抽帧中止")

    interval = max(1.0 / max(fps, 0.01), duration / max(max_frames, 1))
    vf = f"fps=1/{interval:.6f},scale='min({max_width},iw)':-2"
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", video,
           "-vf", vf, "-q:v", "3", os.path.join(out_dir, "f_%05d.jpg")]
    p = subprocess.run(cmd, capture_output=True, text=True, errors="ignore")
    if p.returncode != 0:
        raise RuntimeError(f"抽帧失败：{p.stderr[-400:]}")

    files = sorted(f for f in os.listdir(out_dir) if f.startswith("f_") and f.endswith(".jpg"))
    return [(i, (i - 1) * interval, os.path.join(out_dir, f)) for i, f in enumerate(files, 1)], interval, duration


def run_ocr(video, frames_dir, conf):
    result = {
        "enabled": True,
        "engine": "rapidocr-onnxruntime",
        "frames": 0,
        "interval": None,
        "duration": None,
        "blocks": [],
        "urls": [],
        "status": "ok",
        "error": None,
    }
    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError as e:
        result.update(status="failed", error=f"未安装 rapidocr-onnxruntime：{e}")
        return result

    try:
        frames, interval, duration = sample_frames(
            video, frames_dir,
            fps=conf.get("fps", 0.2),
            max_frames=conf.get("max_frames", 400),
        )
    except Exception as e:
        result.update(status="failed", error=str(e))
        return result

    result.update(frames=len(frames), interval=round(interval, 3), duration=round(duration, 3))
    if not frames:
        result.update(status="partial", error="未抽到任何帧")
        return result

    engine = RapidOCR()
    min_conf = float(conf.get("min_confidence", 0.55))
    min_len = int(conf.get("min_text_len", 2))
    sim = float(conf.get("similarity", 0.85))

    per_frame = []
    failed = 0
    for idx, ts, path in frames:
        try:
            res, _ = engine(path)
        except Exception:
            failed += 1
            continue
        lines = []
        for item in res or []:
            text = (item[1] or "").strip()
            score = float(item[2]) if len(item) > 2 else 0.0
            if len(text) >= min_len and score >= min_conf:
                lines.append({"text": text, "score": round(score, 3)})
        if lines:
            per_frame.append({"ts": ts, "lines": lines, "text": " | ".join(l["text"] for l in lines)})

    # 相邻帧同文合并
    blocks = []
    for fr in per_frame:
        if blocks:
            prev = blocks[-1]
            ratio = difflib.SequenceMatcher(None, _norm(prev["text"]), _norm(fr["text"])).ratio()
            if ratio >= sim:
                prev["end"] = round(fr["ts"] + interval, 3)
                prev["frames"] += 1
                # 保留置信度更高的版本
                if sum(l["score"] for l in fr["lines"]) > sum(l["score"] for l in prev["lines"]):
                    prev["text"], prev["lines"] = fr["text"], fr["lines"]
                continue
        blocks.append({
            "start": round(fr["ts"], 3),
            "end": round(fr["ts"] + interval, 3),
            "text": fr["text"],
            "lines": fr["lines"],
            "frames": 1,
            "urls": [],
        })

    all_urls = []
    for b in blocks:
        found = URL_RE.findall(b["text"]) or EMAIL_RE.findall(b["text"])
        b["urls"] = sorted(set(u if isinstance(u, str) else u[0] for u in found))
        all_urls.extend(b["urls"])
    result["urls"] = sorted(set(all_urls))
    result["blocks"] = blocks
    if failed:
        result["status"] = "partial"
        result["error"] = f"{failed} 帧识别失败（已跳过）"
    return result


def save(result, path):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
