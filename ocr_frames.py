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
  "status": "ok|partial|failed|cancelled",
  "error": null
}
"""
import difflib
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

URL_RE = re.compile(r"(https?://[^\s，。；、）)\]]+|www\.[^\s，。；、）)\]]+|[a-zA-Z0-9-]+\.(?:com|cn|net|org|io|ai)(?:/[^\s，。；、）)\]]*)?)")
EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)   # Windows 下不弹黑窗


class _Cancelled(Exception):
    """协作式取消：抽帧子进程轮询期间 should_stop 命中。"""


def _cancel_proc(proc, timeout=10):
    """terminate → wait → kill 清理子进程，绝不留下永久挂起的进程。"""
    proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=timeout)


def _run_process(cmd, timeout, should_stop=None):
    """Popen 运行外部命令并轮询 should_stop / 超时；停止或超时都会清理子进程。"""
    popen_kw = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
                "text": True, "errors": "ignore"}
    if os.name == "nt":
        popen_kw["creationflags"] = _CREATE_NO_WINDOW
    proc = subprocess.Popen(cmd, **popen_kw)
    deadline = time.time() + timeout
    while True:
        if should_stop and should_stop():
            _cancel_proc(proc)
            raise _Cancelled()
        if time.time() > deadline:
            _cancel_proc(proc)
            raise RuntimeError(f"子进程超时（>{timeout}s）")
        try:
            stdout, stderr = proc.communicate(timeout=0.2)
        except subprocess.TimeoutExpired:
            continue
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def _probe_duration(path, should_stop=None, timeout=60):
    p = _run_process(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
        timeout=timeout, should_stop=should_stop,
    )
    try:
        return float((p.stdout or "").strip())
    except ValueError:
        return 0.0


def _norm(s):
    return re.sub(r"\s+", "", s).lower()


def sample_frames(video, out_dir, fps=0.2, max_frames=400, max_width=1280,
                  should_stop=None, probe_timeout=60, ffmpeg_timeout=3600):
    os.makedirs(out_dir, exist_ok=True)
    for f in os.listdir(out_dir):
        if f.startswith("f_") and f.endswith(".jpg"):
            os.remove(os.path.join(out_dir, f))

    duration = _probe_duration(video, should_stop=should_stop, timeout=probe_timeout)
    if duration <= 0:
        raise RuntimeError("无法读取视频时长，抽帧中止")

    interval = max(1.0 / max(fps, 0.01), duration / max(max_frames, 1))
    vf = f"fps=1/{interval:.6f},scale='min({max_width},iw)':-2"
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", video,
           "-vf", vf, "-strict", "unofficial", "-q:v", "3", os.path.join(out_dir, "f_%05d.jpg")]
    p = _run_process(cmd, timeout=ffmpeg_timeout, should_stop=should_stop)
    if p.returncode != 0:
        stderr_text = ""
        if p.stderr is not None:
            try:
                stderr_text = (p.stderr.read() or "")[-400:]
            except (AttributeError, TypeError):
                stderr_text = str(p.stderr)[-400:]
        raise RuntimeError(f"抽帧失败：{stderr_text}")

    files = sorted(f for f in os.listdir(out_dir) if f.startswith("f_") and f.endswith(".jpg"))
    return [(i, (i - 1) * interval, os.path.join(out_dir, f)) for i, f in enumerate(files, 1)], interval, duration


def _thread_params(conf):
    try:
        threads = int(conf.get("num_threads", 2))
        if isinstance(conf.get("num_threads"), bool) or not 1 <= threads <= 8:
            threads = 2
    except (TypeError, ValueError):
        threads = 2
    params = {"intra_op_num_threads": threads, "inter_op_num_threads": threads}
    for prefix in ("det_", "cls_", "rec_"):
        params[prefix + "intra_op_num_threads"] = threads
        params[prefix + "inter_op_num_threads"] = threads
    return params


def _worker_count(conf):
    try:
        workers = int(conf.get("max_workers", 4))
        if isinstance(conf.get("max_workers"), bool) or not 1 <= workers <= 4:
            return 4
        return workers
    except (TypeError, ValueError):
        return 4


def run_ocr(video, frames_dir, conf, should_stop=None):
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

    def cancelled():
        result.update(status="cancelled", blocks=[], urls=[], error=None)
        return result

    if should_stop and should_stop():
        return cancelled()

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
            max_width=conf.get("max_width", 1280),
            should_stop=should_stop,
        )
    except _Cancelled:
        return cancelled()
    except Exception as e:
        result.update(status="failed", error=str(e))
        return result

    result.update(frames=len(frames), interval=round(interval, 3), duration=round(duration, 3))
    if not frames:
        result.update(status="partial", error="未抽到任何帧")
        return result

    workers = _worker_count(conf)
    thread_params = _thread_params(conf)
    local = threading.local()
    serial_engine = None

    def recognize(path):
        nonlocal serial_engine
        if workers == 1:
            if serial_engine is None:
                serial_engine = RapidOCR(**thread_params)
            engine = serial_engine
        else:
            engine = getattr(local, "engine", None)
            if engine is None:
                engine = RapidOCR(**thread_params)
                local.engine = engine
        try:
            res, _ = engine(path)
            return True, res
        except Exception:
            return False, None

    min_conf = float(conf.get("min_confidence", 0.55))
    min_len = int(conf.get("min_text_len", 2))
    sim = float(conf.get("similarity", 0.85))

    per_frame = []
    failed = 0
    executor = ThreadPoolExecutor(max_workers=workers) if workers > 1 else None
    futures = [(frame, executor.submit(recognize, frame[2])) for frame in frames] if executor else []
    try:
        for frame in frames:
            if should_stop and should_stop():
                return cancelled()
            ok, res = futures[frame[0] - 1][1].result() if executor else recognize(frame[2])
            _, ts, _ = frame
            if not ok:
                failed += 1
                continue
            lines = []
            for item in res or []:
                text = (item[1] or "").strip()
                score = float(item[2]) if len(item) > 2 else 0.0
                if len(text) >= min_len and score >= min_conf:
                    lines.append({"text": text, "score": round(score, 3)})
            if lines:
                per_frame.append({"ts": ts, "lines": lines,
                                  "text": " | ".join(l["text"] for l in lines)})
    finally:
        if executor:
            executor.shutdown(wait=True, cancel_futures=True)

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
