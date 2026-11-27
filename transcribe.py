#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
本地转写入口（faster-whisper）
- 自动挂载 venv 内 nvidia CUDA 12 运行时的 DLL 目录
- 自动使用 hf-mirror 下载模型（可用 HF_ENDPOINT 覆盖）
- 输出 .txt / .json（带时间戳与分段）/ .srt

用法:
  .venv\\Scripts\\python.exe transcribe.py <音视频文件> [选项]

示例:
  .venv\\Scripts\\python.exe transcribe.py D:\\media\\a.mp4 --model large-v3 --lang zh
  .venv\\Scripts\\python.exe transcribe.py D:\\media\\a.mp4 --model large-v3 --device cpu --compute int8
"""
import argparse
import glob
import json
import os
import sys
import sysconfig
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SITE = sysconfig.get_paths()["purelib"]


def _setup_cuda_dlls():
    """把 venv 内 nvidia/*/bin 加入 DLL 搜索路径（CTranslate2 需要 cublas/cudnn）。"""
    nvidia_dir = os.path.join(SITE, "nvidia")
    if not os.path.isdir(nvidia_dir):
        return
    for bin_dir in glob.glob(os.path.join(nvidia_dir, "*", "bin")):
        try:
            os.add_dll_directory(bin_dir)
        except (AttributeError, OSError):
            pass
        os.environ["PATH"] = bin_dir + os.pathsep + os.environ["PATH"]


def _setup_hf():
    os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    os.environ.setdefault("HF_HOME", os.path.join(BASE_DIR, "models"))
    # 避免 Windows 无符号链接权限时的告警刷屏
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")


def fmt_ts(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def main():
    ap = argparse.ArgumentParser(description="faster-whisper 本地转写")
    ap.add_argument("input", help="音视频文件路径")
    ap.add_argument("--model", default="large-v3", help="模型: tiny/base/small/medium/large-v3 (默认 large-v3)")
    ap.add_argument("--device", default="cuda", choices=["cuda", "cpu"], help="推理设备")
    ap.add_argument("--compute", default=None, help="计算类型: float16 / int8_float16 / int8")
    ap.add_argument("--lang", default=None, help="语种代码，如 zh / en；留空自动检测")
    ap.add_argument("--out", default=os.path.join(BASE_DIR, "output"), help="输出目录")
    ap.add_argument("--no-vad", action="store_true", help="关闭 VAD 过滤")
    ap.add_argument("--beam", type=int, default=5, help="beam search 宽度，默认 5；调高更准更慢")
    ap.add_argument("--min-silence", type=int, default=500, help="VAD 静音判停阈值(ms)，默认 500")
    ap.add_argument("--hotwords", default=None, help="热词/术语，用逗号或空格分隔")
    ap.add_argument("--term-file", default=None, help="术语表文件，每行一个词（与 --hotwords 合并）")
    ap.add_argument("--word-timestamps", action="store_true", help="输出词级时间戳（更准更慢）")
    ap.add_argument("--no-condition", action="store_true", help="关闭上文依赖，减少长音频重复句")
    args = ap.parse_args()

    # 合并热词：术语表 + 命令行
    terms = []
    if args.term_file and os.path.isfile(args.term_file):
        with open(args.term_file, encoding="utf-8") as f:
            terms += [ln.strip() for ln in f if ln.strip()]
    if args.hotwords:
        terms += [t.strip() for t in args.hotwords.replace(",", " ").split() if t.strip()]
    hotwords = " ".join(dict.fromkeys(terms)) or None

    if not os.path.isfile(args.input):
        sys.exit(f"文件不存在: {args.input}")

    compute = args.compute or ("float16" if args.device == "cuda" else "int8")

    _setup_cuda_dlls()
    _setup_hf()

    from faster_whisper import WhisperModel

    t0 = time.time()
    model = WhisperModel(
        args.model,
        device=args.device,
        compute_type=compute,
        download_root=os.path.join(BASE_DIR, "models"),
    )
    load_s = time.time() - t0

    t1 = time.time()
    segments, info = model.transcribe(
        args.input,
        language=args.lang,
        vad_filter=not args.no_vad,
        vad_parameters=dict(min_silence_duration_ms=args.min_silence) if not args.no_vad else None,
        beam_size=args.beam,
        hotwords=hotwords,
        word_timestamps=args.word_timestamps,
        condition_on_previous_text=not args.no_condition,
    )
    rows = []
    for s in segments:
        row = {"start": round(s.start, 3), "end": round(s.end, 3), "text": s.text.strip()}
        if args.word_timestamps and getattr(s, "words", None):
            row["words"] = [{"w": w.word, "s": round(w.start, 3), "e": round(w.end, 3)} for w in s.words]
        rows.append(row)
        print(f"[{fmt_ts(s.start)} -> {fmt_ts(s.end)}] {s.text.strip()}")
    dur_s = time.time() - t1

    os.makedirs(args.out, exist_ok=True)
    stem = os.path.splitext(os.path.basename(args.input))[0]

    txt_path = os.path.join(args.out, stem + ".txt")
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(r["text"] for r in rows))

    json_path = os.path.join(args.out, stem + ".json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "file": os.path.abspath(args.input),
                "model": args.model,
                "device": args.device,
                "compute_type": compute,
                "params": {
                    "beam_size": args.beam,
                    "vad": not args.no_vad,
                    "min_silence_ms": args.min_silence,
                    "hotwords": hotwords,
                    "word_timestamps": args.word_timestamps,
                    "condition_on_previous_text": not args.no_condition,
                },
                "language": info.language,
                "language_probability": round(info.language_probability, 4),
                "duration": round(info.duration, 3),
                "load_seconds": round(load_s, 2),
                "transcribe_seconds": round(dur_s, 2),
                "realtime_factor": round(dur_s / info.duration, 4) if info.duration else None,
                "segments": rows,
            },
            f,
            ensure_ascii=False,
            indent=2,
        )

    srt_path = os.path.join(args.out, stem + ".srt")
    with open(srt_path, "w", encoding="utf-8") as f:
        for i, r in enumerate(rows, 1):
            f.write(f"{i}\n{fmt_ts(r['start'])} --> {fmt_ts(r['end'])}\n{r['text']}\n\n")

    print("\n--- 完成 ---")
    print(f"语种: {info.language} ({info.language_probability:.2f}) | 音频时长: {info.duration:.1f}s")
    print(f"模型加载: {load_s:.1f}s | 转写: {dur_s:.1f}s | 实时率(RTF): {dur_s / info.duration:.2f}x" if info.duration else "")
    print(f"输出: {txt_path}\n      {json_path}\n      {srt_path}")


if __name__ == "__main__":
    main()
