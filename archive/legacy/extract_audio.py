#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
音频预处理：把视频/音频统一成 ASR 最友好的格式
- 抽取音轨 → 16 kHz / 单声道 / PCM 16bit
- EBU R128 响度归一（loudnorm），改善过小或忽大忽小的音量
- 80 Hz 高通，削弱空调/风噪等低频
- 可选降噪（--denoise，afftdn）

用法:
  python extract_audio.py <输入视频或音频> [-o 输出.wav] [--denoise]
"""
import argparse
import os
import subprocess
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def run(cmd):
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
    if p.returncode != 0:
        print(p.stderr[-1500:], file=sys.stderr)
        sys.exit(f"ffmpeg 失败，退出码 {p.returncode}")
    return p


def main():
    ap = argparse.ArgumentParser(description="音频预处理")
    ap.add_argument("input")
    ap.add_argument("-o", "--output", default=None)
    ap.add_argument("--denoise", action="store_true", help="开启 FFT 降噪（人声可能略闷，谨慎使用）")
    ap.add_argument("--no-loudnorm", action="store_true", help="关闭响度归一")
    args = ap.parse_args()

    if not os.path.isfile(args.input):
        sys.exit(f"文件不存在: {args.input}")

    out = args.output or os.path.join(
        BASE_DIR, "output", os.path.splitext(os.path.basename(args.input))[0] + ".16k.wav"
    )
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)

    filters = ["highpass=f=80"]
    if not args.no_loudnorm:
        filters.append("loudnorm=I=-16:TP=-1.5:LRA=11")
    if args.denoise:
        filters.append("afftdn=nf=-25")

    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", args.input,
        "-vn", "-map", "0:a:0",
        "-af", ",".join(filters),
        "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le",
        out,
    ]
    run(cmd)

    # 取时长与响度摘要
    probe = run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration,size",
        "-of", "default=nw=1", out,
    ]).stdout.strip()

    print(f"输出: {out}")
    print(probe)
    print("提示：后续直接把这个 wav 传给 transcribe.py")


if __name__ == "__main__":
    main()
