#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
画面文字转写（OCR）
流程：完整时间轴抽帧 → RapidOCR 文字识别 → 过滤低置信 → 相邻同文合并 → 抽取 URL/邮箱
输出：
{
  "enabled": true,
  "engine": "rapidocr-onnxruntime",
  "frames": 120,
  "frames_total": 120,          # 时间轴位置总数
  "frames_reused": 7,           # 内容完全相同（SHA-256）而直接复用结果的位置数
  "engines_initialized": 4,     # 实际构造成功的 RapidOCR 实例数
  "init_ms": 523.4,             # 引擎构造耗时之和（累计墙钟，不含识别）
  "inference_ms": 1820.7,       # 引擎识别调用耗时之和（累计墙钟，不含构造/哈希/合并）
  "interval": 5.0,
  "blocks": [{"start": 0.0, "end": 15.0, "text": "...", "lines": [...], "urls": [...]}],
  "urls": ["https://..."],
  "status": "ok|partial|failed|cancelled",
  "error": null
}
"""
import difflib
import hashlib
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


def _content_hash(path, chunk_size=1 << 20):
    """帧文件的 SHA-256；读不到文件返回 None（该帧不参与内容去重）。"""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as file:
            while True:
                chunk = file.read(chunk_size)
                if not chunk:
                    break
                digest.update(chunk)
    except (OSError, TypeError, ValueError):
        return None
    return digest.hexdigest()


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


def sample_changed_frames(video, out_dir, **kwargs):
    """兼容旧调用名：不再做变化帧去重，返回与 sample_frames 完全一致的完整时间轴。"""
    return sample_frames(video, out_dir, **kwargs)


def run_ocr(video, frames_dir, conf, should_stop=None, sampled=None, on_progress=None):
    """完整时间轴 OCR。

    内容完全相同（文件 SHA-256 一致）的帧只调用一次识别引擎，其余同内容位置
    直接复用结果、各自保留时间戳；只做精确去重，不做近似去重。相邻同文合并
    仍按文本相似度进行，与去重无关。

    指标口径（全部为真实测量，不估算）：
    - frames_total：时间轴位置总数，等于 frames。
    - frames_reused：命中同内容复用、未调用引擎的位置数。
    - frames_done：已处理完成的时间轴位置数（正常结束时等于 frames_total；
      取消时等于取消前真正完成的位置数，不再固定为 0）。
    - engines_initialized：构造成功的 RapidOCR 实例数。
    - init_ms：所有实例构造耗时之和（累计墙钟；并行构造时会按实例累加，
      因此可能超过整体墙钟），不含识别调用。
    - inference_ms：所有引擎识别调用耗时之和（累计墙钟，含失败的调用），
      不含引擎初始化、文件哈希与合并。

    同内容位置直接继承代表帧的识别结果；代表帧识别失败时，复用位置同样按
    失败计入 partial 提示。

    on_progress：可选回调，每个时间轴位置完成后以 dict 调用一次，内容为
    frames_total / frames_done / frames_reused / init_ms / inference_ms 的
    当下累计快照；回调抛出的异常会被吞掉，不影响 OCR 结果。
    """
    metrics = {"init_ms": 0.0, "inference_ms": 0.0,
               "engines_initialized": 0, "frames_reused": 0}
    metrics_lock = threading.Lock()
    result = {
        "enabled": True,
        "engine": "rapidocr-onnxruntime",
        "frames": 0,
        "frames_total": 0,
        "frames_reused": 0,
        "frames_done": 0,
        "engines_initialized": 0,
        "init_ms": 0.0,
        "inference_ms": 0.0,
        "interval": None,
        "duration": None,
        "blocks": [],
        "urls": [],
        "status": "ok",
        "error": None,
    }

    def sync_metrics():
        with metrics_lock:
            snapshot = {key: metrics[key] for key in metrics}
        result["frames_reused"] = snapshot["frames_reused"]
        result["engines_initialized"] = snapshot["engines_initialized"]
        result["init_ms"] = round(snapshot["init_ms"], 3)
        result["inference_ms"] = round(snapshot["inference_ms"], 3)
        return snapshot

    frames_done = 0

    def cancelled():
        sync_metrics()
        result.update(status="cancelled", blocks=[], urls=[], error=None)
        result["frames_done"] = frames_done
        return result

    if should_stop and should_stop():
        return cancelled()

    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError as e:
        result.update(status="failed", error=f"未安装 rapidocr-onnxruntime：{e}")
        return result

    try:
        if sampled is None:
            sampled = sample_frames(
                video, frames_dir,
                fps=conf.get("fps", 0.2),
                max_frames=conf.get("max_frames", 400),
                max_width=conf.get("max_width", 1280),
                should_stop=should_stop,
            )
        frames, interval, duration = sampled
    except _Cancelled:
        return cancelled()
    except Exception as e:
        result.update(status="failed", error=str(e))
        return result

    result.update(frames=len(frames), frames_total=len(frames),
                  interval=round(interval, 3), duration=round(duration, 3))
    if not frames:
        result.update(status="partial", error="未抽到任何帧")
        return result

    workers = _worker_count(conf)
    thread_params = _thread_params(conf)
    local = threading.local()
    serial_engine = None
    init_errors = []

    def build_engine():
        started = time.perf_counter()
        engine = RapidOCR(**thread_params)
        elapsed = (time.perf_counter() - started) * 1000.0
        with metrics_lock:
            metrics["engines_initialized"] += 1
            metrics["init_ms"] += elapsed
        return engine

    def engine_for_call():
        nonlocal serial_engine
        if workers == 1:
            if serial_engine is None:
                serial_engine = build_engine()
            return serial_engine
        engine = getattr(local, "engine", None)
        if engine is None:
            engine = build_engine()
            local.engine = engine
        return engine

    def recognize(path):
        # 引擎初始化失败与逐帧识别失败必须分开记录：前者是整体失败，
        # 后者只让对应位置缺失文字。
        try:
            engine = engine_for_call()
        except Exception as e:
            with metrics_lock:
                init_errors.append(e)
            return False, None
        started = time.perf_counter()
        try:
            res, _ = engine(path)
            return True, res
        except Exception:
            return False, None
        finally:
            elapsed = (time.perf_counter() - started) * 1000.0
            with metrics_lock:
                metrics["inference_ms"] += elapsed

    min_conf = float(conf.get("min_confidence", 0.55))
    min_len = int(conf.get("min_text_len", 2))
    sim = float(conf.get("similarity", 0.85))

    # 内容去重：按首次出现位置提交任务，后续同内容位置复用该位置结果。
    hashes = [_content_hash(frame[2]) for frame in frames]
    representative = []
    first_position = {}
    for position, digest in enumerate(hashes):
        if digest is not None and digest in first_position:
            representative.append(first_position[digest])
        else:
            if digest is not None:
                first_position[digest] = position
            representative.append(position)

    per_frame = []
    failed = 0
    resolved = {}
    init_failed = False

    def emit_progress(done):
        if on_progress is None:
            return
        snapshot = sync_metrics()
        report = {
            "frames_total": len(frames),
            "frames_done": done,
            "frames_reused": snapshot["frames_reused"],
            "init_ms": result["init_ms"],
            "inference_ms": result["inference_ms"],
        }
        try:
            on_progress(report)
        except Exception:
            pass

    executor = ThreadPoolExecutor(max_workers=workers) if workers > 1 else None
    futures = ({position: executor.submit(recognize, frames[position][2])
                for position in range(len(frames))
                if representative[position] == position} if executor else {})
    try:
        for position, frame in enumerate(frames):
            if should_stop and should_stop():
                return cancelled()
            source = representative[position]
            if source != position:
                ok, res = resolved[source]
                with metrics_lock:
                    metrics["frames_reused"] += 1
            elif executor:
                ok, res = futures[position].result()
                resolved[position] = (ok, res)
            else:
                ok, res = recognize(frame[2])
                resolved[position] = (ok, res)
            if init_errors:
                init_failed = True
                break
            frames_done = position + 1
            _, ts, _ = frame
            if not ok:
                failed += 1
            else:
                lines = []
                for item in res or []:
                    text = (item[1] or "").strip()
                    score = float(item[2]) if len(item) > 2 else 0.0
                    if len(text) >= min_len and score >= min_conf:
                        lines.append({"text": text, "score": round(score, 3)})
                if lines:
                    per_frame.append({"pos": position, "ts": ts, "lines": lines,
                                      "text": " | ".join(l["text"] for l in lines)})
            emit_progress(frames_done)
    finally:
        if executor:
            executor.shutdown(wait=True, cancel_futures=True)

    result["frames_done"] = frames_done
    sync_metrics()
    if init_failed:
        detail = str(init_errors[0]) or init_errors[0].__class__.__name__
        result.update(status="failed", blocks=[], urls=[],
                      error=f"OCR 引擎初始化失败：{detail}")
        return result

    # 相邻帧同文合并：只允许相邻采样位置（列表位置连续）合并，
    # 空帧/识别失败/低置信过滤后无文字的位置不在 per_frame 中，因此自然打断块。
    blocks = []
    last_position = None
    for fr in per_frame:
        if blocks and fr["pos"] == last_position + 1:
            prev = blocks[-1]
            ratio = difflib.SequenceMatcher(None, _norm(prev["text"]), _norm(fr["text"])).ratio()
            if ratio >= sim:
                prev["end"] = round(fr["ts"] + interval, 3)
                prev["frames"] += 1
                # 保留置信度更高的版本
                if sum(l["score"] for l in fr["lines"]) > sum(l["score"] for l in prev["lines"]):
                    prev["text"], prev["lines"] = fr["text"], fr["lines"]
                last_position = fr["pos"]
                continue
        blocks.append({
            "start": round(fr["ts"], 3),
            "end": round(fr["ts"] + interval, 3),
            "text": fr["text"],
            "lines": fr["lines"],
            "frames": 1,
            "urls": [],
        })
        last_position = fr["pos"]

    all_urls = []
    for b in blocks:
        found = URL_RE.findall(b["text"]) or EMAIL_RE.findall(b["text"])
        b["urls"] = sorted(set(u if isinstance(u, str) else u[0] for u in found))
        all_urls.extend(b["urls"])
    result["urls"] = sorted(set(all_urls))
    result["blocks"] = blocks
    if failed:
        result["status"] = "partial"
        result["error"] = f"{failed} 帧文字识别失败（已跳过）"
    return result
