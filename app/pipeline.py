# -*- coding: utf-8 -*-
"""处理流水线：下载 → 探时长 → 抽音频 → 转写 → 说话人分离 → 画面识别 → 实体抽取"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import wave

import numpy as np

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (BASE, os.path.dirname(os.path.abspath(__file__))):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import control
import db
import events
import metadata
import asr_config
from asr_backends import ASRError, ASRConfigError, transcribe
import ocr_frames


class _Canceled(Exception):
    """任务在暂停/排队期间被删除，安全退出流水线。"""


def _checkpoint(vid):
    """协作式暂停检查点；任务被删除则抛出取消。"""
    if not control.wait_if_paused(vid):
        raise _Canceled()

CONFIG_PATH = os.path.join(BASE, "config.json")
PY = sys.executable

PLATFORM_RULES = (
    ("douyin", ("douyin.com", "iesdouyin.com")),
    ("bilibili", ("bilibili.com", "b23.tv")),
    ("youtube", ("youtube.com", "youtu.be")),
)


def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def detect_platform(url: str) -> str:
    for name, keys in PLATFORM_RULES:
        if any(k in url for k in keys):
            return name
    return "generic"


def run(cmd, timeout=1800):
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=timeout)
    return p


def probe_duration(path):
    p = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path], 60)
    try:
        return float(p.stdout.strip())
    except ValueError:
        return 0.0


def probe_streams(path):
    p = run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", path], 60)
    try:
        return json.loads(p.stdout).get("streams", [])
    except Exception:
        return []


# ------------------------------------------------------------------ 下载
def download_generic(url, workdir, cfg):
    exe = os.path.join(os.path.dirname(PY), "yt-dlp.exe")
    if not os.path.isfile(exe):
        exe = shutil.which("yt-dlp")
    if not exe:
        raise RuntimeError("未找到 yt-dlp")

    out_tpl = os.path.join(workdir, "source.%(ext)s")
    cmd = [exe, "-f", cfg["download"].get("format", "bv*+ba/b"), "--no-playlist",
           "-o", out_tpl, "--print", "after_move:filepath", url]
    ck = cfg["download"].get("cookies_from_browser")
    if ck:
        cmd[1:1] = ["--cookies-from-browser", ck]

    p = run(cmd, 3600)
    files = [f for f in os.listdir(workdir) if f.startswith("source.")]
    if not files:
        raise RuntimeError(f"下载失败：{(p.stderr or p.stdout)[-500:]}")
    return os.path.join(workdir, sorted(files)[0])


def download_douyin(url, workdir, cfg):
    """抖音：真实浏览器截获 DASH 双流后合并"""
    grab = os.path.join(BASE, "douyin_grab.py")
    if not os.path.isfile(grab):
        raise RuntimeError("缺少 douyin_grab.py")

    media_json = os.path.join(BASE, "tmp", "media_urls.json")
    if os.path.exists(media_json):
        os.remove(media_json)

    p = run([PY, grab, url, "--timeout", "90"], 300)
    if not os.path.exists(media_json):
        raise RuntimeError(f"抖音页面截获失败：{(p.stdout or '')[-300:]} {(p.stderr or '')[-300:]}")

    data = json.load(open(media_json, encoding="utf-8"))
    urls, seen = [], set()
    for h in data.get("hits", []):
        u = h.get("url", "")
        if "douyinvod" in u and u not in seen:
            seen.add(u)
            urls.append(u)
    if not urls:
        raise RuntimeError("未捕获到抖音媒体流（可能触发验证码）")

    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
    parts = []
    for i, u in enumerate(urls):
        dst = os.path.join(workdir, f"part{i}.mp4")
        p = run(["curl", "-sL", "-m", "600", "-A", ua, "-H", "Referer: https://www.douyin.com/",
                 "-o", dst, u], 700)
        if os.path.getsize(dst) < 10240:
            continue
        kinds = {s.get("codec_type") for s in probe_streams(dst)}
        parts.append((dst, kinds))

    videos = [p for p in parts if "video" in p[1]]
    audios = [p for p in parts if "audio" in p[1] and "video" not in p[1]]

    if videos and audios:
        v = max(videos, key=lambda x: os.path.getsize(x[0]))[0]
        a = max(audios, key=lambda x: os.path.getsize(x[0]))[0]
        merged = os.path.join(workdir, "source.mp4")
        p = run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                 "-i", v, "-i", a, "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", merged], 1800)
        if p.returncode != 0 or not os.path.exists(merged):
            raise RuntimeError(f"音视频合并失败：{p.stderr[-300:]}")
        return merged
    if videos:
        return max(videos, key=lambda x: os.path.getsize(x[0]))[0]
    raise RuntimeError("捕获到的流中没有可用视频轨")


def download(url, workdir, cfg):
    if os.path.isfile(url):
        return os.path.abspath(url), "local"
    platform = detect_platform(url)
    if platform == "douyin":
        return download_douyin(url, workdir, cfg), platform
    return download_generic(url, workdir, cfg), platform


# ------------------------------------------------------------------ 音频
def extract_audio(video, workdir):
    out = os.path.join(workdir, "audio.16k.wav")
    if os.path.isfile(out) and os.path.getsize(out) > 1024:
        return out
    p = run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", video,
             "-vn", "-map", "0:a:0", "-af", "highpass=f=80,loudnorm=I=-16:TP=-1.5:LRA=11",
             "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", out], 3600)
    if p.returncode != 0:
        raise RuntimeError(f"抽音频失败：{p.stderr[-300:]}")
    return out


# ------------------------------------------------------------------ 说话人分离
DIARIZE_CLI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "diarize_cli.py")
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)   # Windows 下不弹黑窗


class Diarizer:
    """说话人分离代理：把持 GIL 的重活放进独立子进程。

    步骤3 根治卡顿：原来的 sd.process() 是单次 C++ 调用，全程持有 GIL，
    会把单进程 uvicorn 的事件循环冻住（6 分钟音频约 46 秒，2 小时约 16 分钟），
    期间视频流和所有 API 全部挂起。改由独立 CLI 进程执行，主进程轮询等待，
    GIL 不被占用，播放与服务照常响应。
    """

    def __init__(self, seg_model, emb_model, threshold=0.5):
        self.seg_model = seg_model
        self.emb_model = emb_model
        self.threshold = threshold

    def run(self, wav_path, timeout=7200, should_cancel=None, on_tick=None):
        """在子进程执行分离。should_cancel/on_tick 为可选回调（轮询期间调用）。
        timeout 秒后终止子进程；取消时也终止并抛 RuntimeError。"""
        import tempfile
        fd, out_path = tempfile.mkstemp(suffix=".json", prefix="diar_")
        os.close(fd)
        try:
            cmd = [PY, DIARIZE_CLI, wav_path, self.seg_model, self.emb_model,
                   str(self.threshold), out_path]
            popen_kw = {"stdout": subprocess.DEVNULL, "stderr": subprocess.PIPE}
            if os.name == "nt":
                popen_kw["creationflags"] = _CREATE_NO_WINDOW
            proc = subprocess.Popen(cmd, **popen_kw)
            deadline = time.time() + timeout
            while proc.poll() is None:
                if should_cancel and should_cancel():
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    raise RuntimeError("说话人分离已取消")
                if time.time() > deadline:
                    proc.kill()
                    raise RuntimeError(f"说话人分离超时（>{timeout}s）")
                if on_tick:
                    on_tick()
                time.sleep(0.3)
            if proc.returncode != 0:
                err = (proc.stderr.read() or b"").decode("utf-8", "ignore")[-500:] if proc.stderr else ""
                raise RuntimeError(f"分离子进程退出码 {proc.returncode}：{err}")
            with open(out_path, encoding="utf-8") as f:
                return json.load(f)
        finally:
            try:
                os.remove(out_path)
            except OSError:
                pass


def assign_speakers(segments, diar):
    if not diar:
        return segments
    for s in segments:
        best, best_ov = None, 0.0
        for d in diar:
            ov = min(s["end"], d["end"]) - max(s["start"], d["start"])
            if ov > best_ov:
                best, best_ov = d["speaker"], ov
        s["speaker"] = best
    return segments


# ------------------------------------------------------------------ 实体抽取
URL_RE = re.compile(r"(https?://[^\s，。；、）)\]}]+|www\.[^\s，。；、）)\]}]+)")
# 注意：不能用 \b —— Python 的 \w 包含中文，"Anthropic做" 之间不存在词边界
EN_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9\-\.\+]{2,20})(?![A-Za-z0-9])")
QUOTE_RE = re.compile(r"《([^》]{2,20})》")
STOP = {
    "the", "and", "that", "this", "with", "from", "your", "you", "for", "are", "was",
    "have", "has", "not", "but", "can", "will", "they", "our", "its", "his", "her",
    "www", "http", "https", "com", "org", "jpg", "png",
}
HIGH_VALUE = ("提示词", "思维链", "微调", "工作流", "智能体", "知识库", "向量", "检索", "评测")


def extract_entities(segments, ocr_blocks, max_terms=40, max_links=30, max_methods=20):
    """规则抽取：链接（画面+语音）、英文术语（仅语音）、方法关键词（仅语音）
    画面里的大段英文是文章正文，不做逐词抽取，否则噪声爆炸。"""
    bucket = {}

    def hit(t, v, start, meta=None):
        v = (v or "").strip(" .,;:!?()[]{}<>\"'")
        if len(v) < 2:
            return
        key = (t, v.lower())
        if key not in bucket:
            bucket[key] = {"type": t, "value": v, "start": start, "meta": {"starts": [start], **(meta or {})}}
        else:
            e = bucket[key]
            if start not in e["meta"]["starts"]:
                e["meta"]["starts"].append(start)

    for b in ocr_blocks:
        for u in URL_RE.findall(b.get("text") or ""):
            hit("link", u if u.startswith("http") else "https://" + u, b["start"], {"source": "ocr"})

    for s in segments:
        txt = s.get("text") or ""
        for u in URL_RE.findall(txt):
            hit("link", u, s["start"], {"source": "asr"})
        for w in EN_RE.findall(txt):
            if w.lower() not in STOP and 3 <= len(w) <= 20 and not w.isdigit():
                hit("term", w, s["start"], {"source": "asr"})
        for q in QUOTE_RE.findall(txt):
            hit("term", q, s["start"], {"source": "asr", "quoted": True})
        for kw in HIGH_VALUE:
            if kw in txt:
                hit("method", kw, s["start"], {"source": "asr", "context": txt[:60]})

    ents = []
    for e in bucket.values():
        e["meta"]["count"] = len(e["meta"]["starts"])
        e["start"] = min(e["meta"]["starts"])
        ents.append(e)

    caps = {"link": max_links, "term": max_terms, "method": max_methods}
    out = []
    for t, cap in caps.items():
        group = [e for e in ents if e["type"] == t]
        group.sort(key=lambda e: (-e["meta"]["count"], e["start"]))
        out.extend(group[:cap])
    out.sort(key=lambda e: e["start"])
    return out


# ------------------------------------------------------------------ 主流程
def process(vid):
    cfg = load_config()
    v = db.get(vid)
    if not v:
        return

    workdir = os.path.join(BASE, "work", vid)
    os.makedirs(workdir, exist_ok=True)
    _checkpoint(vid)                      # 排队中暂停：下载前停住
    db.update(vid, workdir=workdir, status="downloading", stage="下载", progress=10)

    # 步骤5：重识别时复用已下载的视频，避免为换 ASR 引擎重复下载整段
    reused_video = v.get("video_path")
    if v.get("skip_download") and reused_video and os.path.isfile(reused_video):
        video, platform = reused_video, (v.get("platform") or detect_platform(v["source"]))
        db.update(vid, stage="复用已下载视频", progress=20)
    else:
        video, platform = download(v["source"], workdir, cfg)
    _checkpoint(vid)                      # 下载阶段暂停在下一段生效
    duration = probe_duration(video)
    # 网络平台下载文件名是统一的 source.mp4，不能拿它当标题（会显示 "source"）；
    # 沿用创建任务时写入的可读标题（域名·尾段），仅本地文件用真实文件名。
    if platform == "local":
        title = os.path.basename(video)
    else:
        title = v.get("title") or os.path.splitext(os.path.basename(video))[0]
    db.update(vid, video_path=video, platform=platform, duration=duration, title=title,
              status="processing", stage="下载完成", progress=25)
    # 播放器可以开始加载了（下载阶段选中的任务此刻才拿到可播放地址）
    events.publish(vid, {"type": "ready", "duration": duration, "title": title})

    # 没拿到平台封面（抖音等）时，从成片抽一帧，保证任务列表一定有缩略图
    if not v.get("cover_path"):
        cover = metadata.cover_from_video(video, workdir, duration)
        if cover:
            db.update(vid, cover_path=cover)
            events.publish(vid, {"type": "cover"})

    _checkpoint(vid)
    if duration > 7200 and not v["force"]:
        db.update(vid, status="awaiting_confirm", stage=f"时长 {duration/3600:.1f} 小时，等待确认", progress=25)
        return

    db.update(vid, stage="音频预处理", progress=30)
    audio = extract_audio(video, workdir)

    _checkpoint(vid)
    db.update(vid, stage="转写", progress=40)
    # 增量写入前先清空旧结果，避免与上次处理的段落混杂
    db.clear_results(vid)
    # 用户设置覆盖 config.json：后端选择 / 云 Key / 开关均来自数据库
    asr_cfg = asr_config.resolve(cfg)
    # 步骤5：任务级引擎覆盖（重新识别时选择，不污染全局设置）
    override = (v.get("asr_backend_override") or "").strip()
    if override in ("local", "doubao"):
        asr_cfg["backend"] = override
    backend_actual = asr_config.effective_backend(asr_cfg)
    db.update(vid, stage=f"转写（{'本地' if backend_actual == 'local' else '豆包云'}）")
    events.publish(vid, {"type": "stage", "stage": f"转写（{'本地' if backend_actual == 'local' else '豆包云'}）", "progress": 40})

    canceled = {"v": False}

    def _on_segment(seg, idx):
        # 每段之间是可暂停点；暂停时在此阻塞，恢复后继续，不丢已转写段落
        if not control.wait_if_paused(vid):
            canceled["v"] = True
            return
        # 每段一产出就落库并广播，前端无需等整段完成
        db.append_segment(vid, seg, idx)
        pct = 40 + int(20 * min(seg["end"] / max(duration, 1), 1))
        db.update(vid, progress=pct, stage=f"转写 {int(seg['end'])}s / {int(duration)}s")
        events.publish(vid, {"type": "segment", "idx": idx, "segment": seg, "progress": pct})

    try:
        asr = transcribe(audio, asr_cfg, cfg["paths"]["models"],
                         on_segment=_on_segment, effective_backend=backend_actual)
    except (ASRConfigError, ASRError) as e:
        db.update(vid, status="failed", error=str(e)[:500], stage="转写失败")
        events.publish(vid, {"type": "status", "status": "failed", "error": str(e)[:300]})
        return
    if canceled["v"] or not db.get(vid):   # 任务可能在转写期间被删除
        return
    _checkpoint(vid)
    segments = asr["segments"]
    events.publish(vid, {"type": "stage", "stage": "说话人分离", "progress": 60})
    db.update(vid, backend=asr["backend"], stage="说话人分离", progress=60)

    diar = []
    dcfg = cfg.get("diarization", {})
    if dcfg.get("enabled", True):
        try:
            d = Diarizer(os.path.join(BASE, dcfg["segmentation_model"]),
                         os.path.join(BASE, dcfg["embedding_model"]),
                         float(dcfg.get("threshold", 0.5)))
            # 子进程执行，轮询期间检测任务删除；失败降级为"跳过分离"而非整任务失败
            diar = d.run(audio, should_cancel=lambda: not db.get(vid))
        except Exception as e:
            if not db.get(vid):
                return                      # 任务在分离期间被删除，安全退出
            db.update(vid, error=f"说话人分离失败（已跳过）：{e}"[:300])
    if not db.get(vid):
        return
    _checkpoint(vid)
    segments = assign_speakers(segments, diar)
    db.update_speakers(vid, segments)
    # 通知前端说话人标签已就绪（同一批 idx，前端只更新标签不重排）
    events.publish(vid, {"type": "speakers", "speakers": [r.get("speaker") for r in segments]})

    # OCR：任务级开关（NULL=跟随全局）；关闭时不启动昂贵的画面识别
    ocr_on = v.get("ocr_enabled")
    if ocr_on is None:
        ocr_on = bool(db.get_setting("ocr_enabled", cfg.get("ocr", {}).get("enabled", True)))
    ocr_on = bool(ocr_on) and bool(cfg.get("ocr", {}).get("enabled", True))
    db.update(vid, ocr_enabled=1 if ocr_on else 0)
    db.update(vid, stage="画面识别" if ocr_on else "画面识别已关闭", progress=70)
    ocr = {"blocks": [], "status": "skipped"}
    if ocr_on:
        try:
            ocr = ocr_frames.run_ocr(video, os.path.join(workdir, "frames"), cfg.get("ocr", {}))
        except Exception as e:
            db.update(vid, error=f"画面识别失败（已跳过）：{e}"[:300])
    else:
        events.publish(vid, {"type": "stage", "stage": "画面识别已关闭", "progress": 70})

    _checkpoint(vid)
    db.update(vid, stage="整理结果", progress=90)
    # segments 已在转写过程中逐段写入，此处只补其余结果
    db.save_ocr(vid, [{"start": b["start"], "end": b["end"], "text": b["text"],
                       "score": sum(l["score"] for l in b["lines"]) / max(len(b["lines"]), 1)}
                      for b in ocr.get("blocks", [])])
    db.save_entities(vid, extract_entities(segments, ocr.get("blocks", [])))

    with open(os.path.join(workdir, "result.json"), "w", encoding="utf-8") as f:
        json.dump({"segments": segments, "ocr": ocr.get("blocks", []), "diarization": diar},
                  f, ensure_ascii=False, indent=2)

    # 画面文字与实体就绪，通知前端一次性刷新这两块
    events.publish(vid, {"type": "extras", "progress": 96})
    db.update(vid, status="done", stage="整理结果", progress=96)

    # 自动总结：任务完成即触发，在后台线程执行；结果通过 SSE 通知前端自动呈现
    auto = bool(cfg.get("summary", {}).get("auto", True)) and bool(db.get_setting("auto_summarize", True))
    db.update(vid, status="done", stage="", progress=100)
    events.publish(vid, {"type": "done", "segments": len(segments)})

    if auto:
        import threading
        import llm_summary

        def _bg():
            events.publish(vid, {"type": "summary", "status": "running", "id": vid})
            result = None
            try:
                result = llm_summary.summarize_async(vid)
            except Exception:
                pass
            failed = not result or result.get("status") != "done"
            events.publish(vid, {
                "type": "summary", "id": vid,
                "status": "failed" if failed else "done",
                "error": (db.get_summary(vid) or {}).get("error", "") if failed else "",
            })
            events.clear(vid)

        threading.Thread(target=_bg, daemon=True).start()
    else:
        events.publish(vid, {"type": "summary", "id": vid, "status": "skipped"})
        events.clear(vid)
