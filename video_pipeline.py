#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
视频内容处理主流程
  链接/本地文件 → 下载 → 抽音频 → ASR（local / doubao）→ 画面 OCR → 融合 → 报告

用法:
  python video_pipeline.py <URL 或 本地文件> [选项]

常用选项:
  --backend local|doubao   临时覆盖 ASR 后端（默认读 config.json）
  --audio-url URL          豆包后端所需的公网音频地址
  --no-ocr                 跳过画面识别
  --summary-file PATH      把 AI 总结并入最终报告
  --render-only            仅用已有产物重新生成报告（不重跑下载/转写）
  --force                  忽略已有产物，全部重跑

退出码:
  0 成功（含 OCR 降级）
  2 下载失败   3 无音轨   4 ASR 配置/调用失败   5 输入无效
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import hashlib

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import asr_backends
import ocr_frames


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def fmt_ts(seconds):
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def fmt_ts_short(seconds):
    s = int(seconds)
    return f"{s // 60:02d}:{s % 60:02d}"


def load_config(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def pick_workdir(cfg, source):
    root = cfg["paths"]["workdir"]
    if os.path.isfile(source):
        slug = re.sub(r"[^\w\-]+", "_", os.path.splitext(os.path.basename(source))[0])[:40]
    else:
        slug = "url_" + hashlib.md5(source.encode()).hexdigest()[:10]
    wd = os.path.join(root, slug)
    os.makedirs(wd, exist_ok=True)
    return wd


# ------------------------------------------------------------------ 步骤
def download(source, wd, cfg):
    if os.path.isfile(source):
        log(f"输入为本地文件，跳过下载：{source}")
        return os.path.abspath(source)

    existing = [f for f in os.listdir(wd) if f.startswith("source.")]
    if existing:
        p = os.path.join(wd, sorted(existing)[0])
        log(f"复用已下载文件：{p}")
        return p

    exe = os.path.join(os.path.dirname(sys.executable), "yt-dlp.exe")
    if not os.path.isfile(exe):
        exe = shutil.which("yt-dlp")
    if not exe:
        raise RuntimeError("未找到 yt-dlp，请先安装（pip install yt-dlp）")

    dl = cfg.get("download", {})
    cmd = [exe, "-f", dl.get("format", "bv*+ba/b"), "--no-playlist",
           "-o", os.path.join(wd, "source.%(ext)s")]
    cookies = dl.get("cookies_from_browser")
    if cookies:
        cmd += ["--cookies-from-browser", cookies]
    cmd.append(source)

    log("下载中（yt-dlp）…")
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
    files = [f for f in os.listdir(wd) if f.startswith("source.")]
    if p.returncode != 0 or not files:
        tail = (p.stderr or p.stdout)[-800:]
        raise RuntimeError(f"下载失败：{tail}")
    path = os.path.join(wd, sorted(files)[0])
    log(f"下载完成：{path}")
    return path


def extract_audio(video, wd, cfg):
    out = os.path.join(wd, "audio.16k.wav")
    if os.path.isfile(out) and os.path.getsize(out) > 1024:
        log("复用已提取音频")
        return out

    filters = "highpass=f=80,loudnorm=I=-16:TP=-1.5:LRA=11"
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", video,
           "-vn", "-map", "0:a:0", "-af", filters,
           "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", out]
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
    if p.returncode != 0:
        if "matches no streams" in (p.stderr or "") or "does not contain any stream" in (p.stderr or ""):
            raise LookupError("视频不含音轨")
        raise RuntimeError(f"抽音频失败：{(p.stderr or '')[-500:]}")
    log(f"音频就绪：{out}")
    return out


def write_transcript(asr, wd):
    segs = asr["segments"]
    txt = "\n".join(s["text"] for s in segs)
    with open(os.path.join(wd, "transcript.txt"), "w", encoding="utf-8") as f:
        f.write(txt)
    with open(os.path.join(wd, "transcript.srt"), "w", encoding="utf-8") as f:
        for i, s in enumerate(segs, 1):
            f.write(f"{i}\n{fmt_ts(s['start'])} --> {fmt_ts(s['end'])}\n{s['text']}\n\n")
    with open(os.path.join(wd, "asr.json"), "w", encoding="utf-8") as f:
        json.dump(asr, f, ensure_ascii=False, indent=2)


def merge(asr, ocr):
    timeline = []
    blocks = ocr.get("blocks") or []
    for s in asr["segments"]:
        a, b = s["start"] - 1.0, s["end"] + 1.0
        screen = [x for x in blocks if x["end"] >= a and x["start"] <= b]
        timeline.append({
            "start": s["start"], "end": s["end"],
            "text": s["text"], "speaker": s.get("speaker"),
            "screen_text": [x["text"] for x in screen] or None,
        })
    return timeline


# ------------------------------------------------------------------ 报告
def build_report(meta, asr, ocr, timeline, summary_md=None):
    L = []
    L.append(f"# 视频内容处理报告：{meta.get('title') or os.path.basename(meta['source'])}\n")
    L.append("## 一、元信息\n")
    L.append("| 项目 | 值 |")
    L.append("|---|---|")
    L.append(f"| 来源 | `{meta['source']}` |")
    L.append(f"| 视频文件 | `{os.path.basename(meta['video'])}` |")
    L.append(f"| 视频时长 | {meta.get('video_duration', 0):.1f} s |")
    L.append(f"| 音频时长 | {asr.get('duration', 0):.1f} s |")
    L.append(f"| ASR 后端 | {asr['backend']} / {asr.get('model')} |")
    L.append(f"| 转写耗时 | {asr.get('elapsed', 0)} s |")
    L.append(f"| 语音段数 | {len(asr['segments'])} |")
    L.append(f"| 画面识别 | {'开启' if ocr.get('enabled') else '关闭'} / {ocr.get('status')} |")
    L.append(f"| OCR 抽帧 | {ocr.get('frames', 0)} 帧（间隔 {ocr.get('interval')} s） |")
    L.append(f"| 画面文字块 | {len(ocr.get('blocks') or [])} |")
    L.append(f"| 生成时间 | {time.strftime('%Y-%m-%d %H:%M:%S')} |\n")

    if ocr.get("error"):
        L.append(f"> ⚠️ 画面识别降级：{ocr['error']}。音频转写与后续分析不受影响。\n")

    L.append("## 二、音频转写全文\n")
    if asr["segments"]:
        for s in asr["segments"]:
            sp = f"[S{s['speaker']}] " if s.get("speaker") else ""
            L.append(f"- `{fmt_ts_short(s['start'])}` {sp}{s['text']}")
    else:
        L.append("_（无语音内容）_")
    L.append("")

    L.append("## 三、画面识别信息\n")
    if not ocr.get("enabled"):
        L.append("_已按参数关闭画面识别。_\n")
    elif ocr.get("status") == "failed":
        L.append(f"_画面识别不可用：{ocr.get('error')}_\n")
    elif not ocr.get("blocks"):
        L.append("_未检测到画面文字（可能是纯人像/实拍画面，或文字过小）。_\n")
    else:
        L.append("| 时间 | 画面文字 | 置信度 |")
        L.append("|---|---|---|")
        for b in ocr["blocks"]:
            avg = sum(l["score"] for l in b["lines"]) / max(len(b["lines"]), 1)
            txt = b["text"].replace("|", "\\|")
            L.append(f"| {fmt_ts_short(b['start'])}–{fmt_ts_short(b['end'])} | {txt} | {avg:.2f} |")
        if ocr.get("urls"):
            L.append("\n**画面中出现的链接/邮箱：**\n")
            for u in ocr["urls"]:
                L.append(f"- `{u}`")
        L.append("")

    L.append("## 四、音画对照（关键片段）\n")
    paired = [t for t in timeline if t.get("screen_text")][:40]
    if paired:
        L.append("| 时间 | 语音 | 画面文字 |")
        L.append("|---|---|---|")
        for t in paired:
            sp = f"[S{t['speaker']}] " if t.get("speaker") else ""
            L.append(f"| {fmt_ts_short(t['start'])} | {sp}{t['text']} | {' / '.join(t['screen_text'])} |")
    else:
        L.append("_无音画重叠片段（可能画面无文字，或语音与字幕时间未对齐）。_")
    L.append("")

    L.append("## 五、AI 总结与重点分析\n")
    if summary_md:
        L.append(summary_md.strip())
    else:
        L.append("_尚未生成。把 `summary_prompt.md` 交给大模型，或使用 `--summary-file` 重新渲染。_\n")

    return "\n".join(L) + "\n"


def build_summary_prompt(meta, asr, ocr, timeline):
    L = ["# 任务：视频内容总结与深度分析\n",
         "请基于以下材料输出：① 300 字以内摘要；② 结构化要点（分主题）；③ 关键论述与证据链；",
         "④ 存疑或可能有误的信息；⑤ 可执行结论；⑥ 音画不一致之处。\n",
         "## 基本信息",
         f"- 来源：{meta['source']}",
         f"- 时长：{meta.get('video_duration', 0):.1f}s；语音段 {len(asr['segments'])} 段\n",
         "## 音频转写"]
    L += [f"[{fmt_ts_short(s['start'])}] {s['text']}" for s in asr["segments"]]
    L.append("\n## 画面文字")
    if ocr.get("blocks"):
        L += [f"[{fmt_ts_short(b['start'])}] {b['text']}" for b in ocr["blocks"]]
    else:
        L.append("(无)")
    if ocr.get("urls"):
        L.append("\n## 画面中的链接\n" + "\n".join(f"- {u}" for u in ocr["urls"]))
    return "\n".join(L) + "\n"


# ------------------------------------------------------------------ 主流程
def main():
    ap = argparse.ArgumentParser(description="视频内容处理流水线")
    ap.add_argument("source", help="视频链接或本地文件")
    ap.add_argument("--config", default=os.path.join(BASE_DIR, "config.json"))
    ap.add_argument("--backend", choices=["local", "doubao"])
    ap.add_argument("--lang", default=None, help="临时覆盖识别语种，如 zh / en；留空用配置值")
    ap.add_argument("--audio-url", default=None, help="豆包后端所需公网音频 URL")
    ap.add_argument("--no-ocr", action="store_true")
    ap.add_argument("--summary-file", default=None)
    ap.add_argument("--render-only", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    src = args.source.strip()
    if not (src.startswith("http://") or src.startswith("https://") or os.path.isfile(src)):
        print(f"输入无效：{src}", file=sys.stderr)
        return 5

    cfg = load_config(args.config)
    if args.backend:
        cfg["asr"]["backend"] = args.backend
        log(f"后端已临时切换为：{args.backend}")
    if args.lang:
        cfg["asr"]["local"]["language"] = args.lang
        cfg["asr"]["doubao"]["language"] = "zh-CN" if args.lang == "zh" else args.lang
        log(f"语种已临时覆盖为：{args.lang}")

    wd = pick_workdir(cfg, src)
    log(f"工作目录：{wd}")

    # 磁盘检查
    try:
        free_gb = shutil.disk_usage(wd).free / 1024 ** 3
        if free_gb < 2:
            log(f"[警告] 可用空间仅 {free_gb:.1f} GB，可能不足")
    except OSError:
        pass

    # 1) 下载
    try:
        video = download(src, wd, cfg)
    except Exception as e:
        print(f"下载失败：{e}", file=sys.stderr)
        return 2

    # 2) 抽音频
    try:
        audio = extract_audio(video, wd, cfg)
    except LookupError as e:
        print(f"{e}", file=sys.stderr)
        return 3
    except Exception as e:
        print(f"音频处理失败：{e}", file=sys.stderr)
        return 3

    # 3) ASR
    asr_path = os.path.join(wd, "asr.json")
    if args.render_only and os.path.isfile(asr_path):
        asr = json.load(open(asr_path, encoding="utf-8"))
        log("复用已有转写结果")
    else:
        log(f"开始转写（后端 {cfg['asr']['backend']}）…")
        try:
            asr = asr_backends.transcribe(
                audio, cfg["asr"], cfg["paths"]["models"], audio_public_url=args.audio_url
            )
        except asr_backends.ASRConfigError as e:
            print(f"ASR 配置不可用：\n{e}", file=sys.stderr)
            return 4
        except asr_backends.ASRRequestError as e:
            print(f"ASR 调用失败：{e}", file=sys.stderr)
            return 4
        write_transcript(asr, wd)
        log(f"转写完成：{len(asr['segments'])} 段，耗时 {asr.get('elapsed')}s")

    # 4) OCR（失败不阻断）
    ocr_path = os.path.join(wd, "ocr.json")
    if args.no_ocr or not cfg.get("ocr", {}).get("enabled", True):
        ocr = {"enabled": False, "status": "skipped", "blocks": [], "urls": [], "frames": 0}
        log("画面识别：已跳过")
    elif args.render_only and os.path.isfile(ocr_path):
        ocr = json.load(open(ocr_path, encoding="utf-8"))
        log("复用已有画面识别结果")
    else:
        log("开始画面识别（抽帧 + OCR）…")
        try:
            ocr = ocr_frames.run_ocr(video, os.path.join(wd, "frames"), cfg.get("ocr", {}))
            ocr_frames.save(ocr, ocr_path)
            log(f"画面识别：{ocr['status']}，{len(ocr.get('blocks') or [])} 个文字块")
        except Exception as e:
            ocr = {"enabled": True, "status": "failed", "error": f"{type(e).__name__}: {e}",
                   "blocks": [], "urls": [], "frames": 0}
            log(f"[警告] 画面识别失败，降级继续：{e}")

    # 5) 融合
    timeline = merge(asr, ocr)
    with open(os.path.join(wd, "merged.json"), "w", encoding="utf-8") as f:
        json.dump({"asr": asr, "ocr": ocr, "timeline": timeline}, f, ensure_ascii=False, indent=2)

    meta = {
        "source": src,
        "video": video,
        "title": None,
        "video_duration": ocr.get("duration") or asr.get("duration", 0),
    }
    prompt = build_summary_prompt(meta, asr, ocr, timeline)
    with open(os.path.join(wd, "summary_prompt.md"), "w", encoding="utf-8") as f:
        f.write(prompt)

    summary_md = None
    if args.summary_file and os.path.isfile(args.summary_file):
        summary_md = open(args.summary_file, encoding="utf-8").read()
    elif os.path.isfile(os.path.join(wd, "summary.md")):
        summary_md = open(os.path.join(wd, "summary.md"), encoding="utf-8").read()

    report = build_report(meta, asr, ocr, timeline, summary_md)
    report_path = os.path.join(wd, "report.md")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(report)

    print("\n=== 完成 ===")
    print(f"报告: {report_path}")
    print(f"转写: {os.path.join(wd, 'transcript.txt')}")
    print(f"结构: {os.path.join(wd, 'merged.json')}")
    print(f"供 AI 分析: {os.path.join(wd, 'summary_prompt.md')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
