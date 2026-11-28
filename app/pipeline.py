# -*- coding: utf-8 -*-
"""处理流水线：下载 → 探时长 → 抽音频 → 转写 → 说话人分离 → 画面识别 → 实体抽取"""
import json
import os
import re
import subprocess
import sys
import threading
import time
from contextlib import contextmanager

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (BASE, os.path.dirname(os.path.abspath(__file__))):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import control
import db
import events
import metadata
import asr_config
from asr_backends import ASRError, ASRConfigError, ASRCancelled, transcribe
import ocr_frames


class _Canceled(Exception):
    """任务在暂停/排队期间被删除，安全退出流水线。"""


class _Paused(BaseException):
    """协作式暂停：让出唯一 worker，不阻塞队列。

    继承 BaseException 是有意为之：ASR 段回调出错会被 asr_backends 包装成
    ASRError（段落没落库即整体转写失败，且不触发云→本地回退），只有
    BaseException 才能让暂停从回调里逃逸，不被误判为转写失败。
    """


def _checkpoint(vid):
    """协作式暂停检查点：任务被删除则取消（优先），暂停则让出 worker。"""
    if not db.get(vid):
        raise _Canceled()
    if control.is_paused(vid):
        raise _Paused()

@contextmanager
def _stage_timer(vid, timings, name):
    started = time.monotonic()
    try:
        yield
    finally:
        timings[name] = max(0, round((time.monotonic() - started) * 1000))
        db.update(vid, stage_timings=json.dumps(timings, ensure_ascii=False))


def _set_ocr_status(vid, status, error=None):
    db.update(vid, ocr_status=status, ocr_error=error or None)
    events.publish(vid, {"type": "ocr_status", "id": vid,
                         "status": status, "error": error or ""})


CONFIG_PATH = os.path.join(BASE, "config.json")
PY = sys.executable
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)   # Windows 下不弹黑窗

def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


# 第2批-2：detect_platform 统一用 metadata.detect_platform（规则更全、大小写安全）
# 调用方：main.py 与下方 download 均直接使用 metadata.detect_platform


def _taskkill_tree(proc, hard=False):
    """Windows：终止整个进程树（抖音浏览器 Edge 子进程也会被清理）。"""
    if proc.poll() is not None:
        return
    cmd = ["taskkill", "/PID", str(proc.pid), "/T"]
    if hard:
        cmd.append("/F")
    try:
        subprocess.run(cmd, capture_output=True, timeout=10,
                       creationflags=_CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        # taskkill 不可用/失败：退回单进程终止，尽量不残留
        try:
            if hard:
                proc.kill()
            else:
                proc.terminate()
        except OSError:
            pass


def _stop_process(proc, hard=False, kill_tree=False):
    if kill_tree:
        _taskkill_tree(proc, hard=hard)
    else:
        try:
            if hard:
                proc.kill()
            else:
                proc.terminate()
        except OSError:
            pass


def run(cmd, timeout=1800, checkpoint=None, kill_tree=False):
    """可轮询执行外部命令，保留 subprocess.run 的 argv/returncode/stdout/stderr/timeout 契约。

    checkpoint 每次轮询调用；抛 _Paused/_Canceled 时先 terminate→wait→kill 收尾再原样抛出。
    kill_tree=True 时（抖音浏览器）用 taskkill /T 终止整个进程树，避免 Edge/profile 残留。
    """
    popen_kw = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
                "text": True, "encoding": "utf-8", "errors": "ignore"}
    if os.name == "nt":
        popen_kw["creationflags"] = _CREATE_NO_WINDOW
    proc = subprocess.Popen(cmd, **popen_kw)

    stdout_buf, stderr_buf = [], []

    def _drain(stream, buf):
        try:
            for line in stream:
                buf.append(line)
        except (OSError, ValueError):
            pass

    threads = [
        threading.Thread(target=_drain, args=(proc.stdout, stdout_buf), daemon=True),
        threading.Thread(target=_drain, args=(proc.stderr, stderr_buf), daemon=True),
    ]
    for t in threads:
        t.start()

    def _output():
        return "".join(stdout_buf), "".join(stderr_buf)

    deadline = time.time() + timeout
    try:
        while proc.poll() is None:
            if checkpoint:
                checkpoint()
            if time.time() > deadline:
                _stop_process(proc, hard=True, kill_tree=kill_tree)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
                out, err = _output()
                raise subprocess.TimeoutExpired(cmd, timeout, output=out, stderr=err)
            time.sleep(0.2)
        for t in threads:
            t.join(timeout=5)
        out, err = _output()
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
    except (_Paused, _Canceled):
        _stop_process(proc, hard=False, kill_tree=kill_tree)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _stop_process(proc, hard=True, kill_tree=kill_tree)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        raise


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
def download_generic(url, workdir, cfg, checkpoint=None):
    exe = metadata.yt_dlp_exe()          # 第2批-2：复用 metadata 的实现
    if not exe:
        raise RuntimeError("未找到 yt-dlp")

    out_tpl = os.path.join(workdir, "source.%(ext)s")
    cmd = [exe, "-f", cfg["download"].get("format", "bv*+ba/b"), "--no-playlist",
           "-o", out_tpl, "--print", "after_move:filepath", url]
    ck = cfg["download"].get("cookies_from_browser")
    if ck:
        cmd[1:1] = ["--cookies-from-browser", ck]

    p = run(cmd, 3600, checkpoint=checkpoint)
    files = [f for f in os.listdir(workdir) if f.startswith("source.")]
    if not files:
        raise RuntimeError(f"下载失败：{(p.stderr or p.stdout)[-500:]}")
    return os.path.join(workdir, sorted(files)[0])


def download_douyin(url, workdir, cfg, checkpoint=None):
    """抖音：真实浏览器截获 DASH 双流后合并"""
    grab = os.path.join(BASE, "douyin_grab.py")
    if not os.path.isfile(grab):
        raise RuntimeError("缺少 douyin_grab.py")

    media_json = os.path.join(BASE, "tmp", "media_urls.json")
    if os.path.exists(media_json):
        os.remove(media_json)

    cmd = [PY, grab, url, "--timeout", "90"]
    # 第2批-4：可选 cookie 路径来自配置；不填则 douyin_grab 用环境变量/项目内默认
    ck = (cfg.get("download") or {}).get("douyin_cookie", "")
    if ck:
        cmd += ["--cookie", ck]
    p = run(cmd, 300, checkpoint=checkpoint, kill_tree=True)
    if not os.path.exists(media_json):
        raise RuntimeError(f"抖音页面截获失败：{(p.stdout or '')[-300:]} {(p.stderr or '')[-300:]}")

    with open(media_json, encoding="utf-8") as file:
        data = json.load(file)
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
                 "-o", dst, u], 700, checkpoint=checkpoint)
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
                 "-i", v, "-i", a, "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", merged], 1800,
                checkpoint=checkpoint)
        if p.returncode != 0 or not os.path.exists(merged):
            raise RuntimeError(f"音视频合并失败：{p.stderr[-300:]}")
        return merged
    if videos:
        return max(videos, key=lambda x: os.path.getsize(x[0]))[0]
    raise RuntimeError("捕获到的流中没有可用视频轨")


def download(url, workdir, cfg, checkpoint=None):
    if os.path.isfile(url):
        return os.path.abspath(url), "local"
    platform = metadata.detect_platform(url)
    if platform == "douyin":
        return download_douyin(url, workdir, cfg, checkpoint), platform
    return download_generic(url, workdir, cfg, checkpoint), platform


# ------------------------------------------------------------------ 音频
def extract_audio(video, workdir, checkpoint=None):
    out = os.path.join(workdir, "audio.16k.wav")
    if os.path.isfile(out) and os.path.getsize(out) > 1024:
        return out
    p = run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", video,
             "-vn", "-map", "0:a:0", "-af", "highpass=f=80,loudnorm=I=-16:TP=-1.5:LRA=11",
             "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", out], 3600, checkpoint=checkpoint)
    if p.returncode != 0:
        raise RuntimeError(f"抽音频失败：{p.stderr[-300:]}")
    return out


# ------------------------------------------------------------------ 说话人分离
DIARIZE_CLI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "diarize_cli.py")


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

    def run(self, wav_path, timeout=7200, should_cancel=None):
        """在子进程执行分离。should_cancel 为可选取消回调（轮询期间调用）。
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


# ------------------------------------------------------------------ 后台总结
def _auto_summary(vid):
    """任务完成后的后台总结：把 running → done/failed/skipped 广播给前端。

    llm_summary.summarize_async 的返回契约：成功=结果 dict；手动总结占用锁=
    {"status":"skipped","error":""}；真实失败=None（原因已落库）。跳过不是失败，
    不能广播成 failed 让前端显示错误；真实失败但 DB 仍保留上次成功总结
    （done+overview）时广播 done+error，与 GET /summary 的 done 保持一致。
    """
    import llm_summary                 # 延迟导入：总结依赖只在真正总结时加载

    events.publish(vid, {"type": "summary", "status": "running", "id": vid})
    result = None
    try:
        result = llm_summary.summarize_async(vid)
    except Exception:
        pass
    status = (result or {}).get("status")
    if status == "done":
        event = {"status": "done", "error": ""}
    elif status == "skipped":
        event = {"status": "skipped", "error": ""}
    else:
        s = db.get_summary(vid) or {}
        if s.get("status") == "done" and s.get("overview"):
            # 真实失败但 DB 仍保留上次成功总结（done+overview）：广播 done+error，
            # 与 GET /summary 返回的 done 保持一致，避免前端误判为全新失败
            event = {"status": "done", "error": s.get("error", "")}
        else:
            event = {"status": "failed", "error": s.get("error", "")}
    events.publish(vid, {"type": "summary", "id": vid, **event})
    events.clear(vid)


def _diarization_enabled(cfg):
    if db.has_setting("diarization_enabled"):
        return bool(db.get_setting("diarization_enabled", False))
    return bool(cfg.get("diarization", {}).get("enabled", False))


# ------------------------------------------------------------------ 主流程
def process(vid):
    v = db.get(vid)
    if not v or v["status"] not in db.RUNNABLE_STATUSES:
        return                            # 入口守卫：终态/等待确认/暂停一律不执行
    cfg = load_config()
    checkpoint = lambda: _checkpoint(vid)
    should_stop = lambda: not db.get(vid) or control.is_paused(vid)

    workdir = os.path.join(BASE, "work", vid)
    os.makedirs(workdir, exist_ok=True)
    _checkpoint(vid)                      # 排队中暂停：下载前停住
    timings = {}
    db.update(vid, workdir=workdir, status="downloading", stage="下载视频中", progress=10,
              started_at=db.now(), stage_timings="{}", ocr_status="pending", ocr_error=None)

    with _stage_timer(vid, timings, "download"):
        # 复用已有下载产物：重识别与暂停后重跑都从磁盘上的视频继续，避免重复下载
        reused_video = v.get("video_path")
        if reused_video and os.path.isfile(reused_video):
            video, platform = reused_video, (v.get("platform") or metadata.detect_platform(v["source"]))
            db.update(vid, stage="复用已下载视频", progress=20)
        else:
            video, platform = download(v["source"], workdir, cfg, checkpoint)
        _checkpoint(vid)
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

    db.update(vid, stage="提取音频中", progress=30)
    with _stage_timer(vid, timings, "extract_audio"):
        audio = extract_audio(video, workdir, checkpoint)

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
    backend_actual = (asr_cfg.get("backend") or "local").lower()
    speaker_enabled = _diarization_enabled(cfg)
    asr_cfg.setdefault("doubao", {})["enable_speaker_info"] = speaker_enabled
    work_stage = "实时处理中" if backend_actual == "local" else "云端处理中"
    db.update(vid, stage=work_stage)
    events.publish(vid, {"type": "stage", "stage": work_stage, "progress": 40})

    def _on_segment(seg, idx):
        seg = dict(seg)
        if not speaker_enabled:
            seg.pop("speaker", None)
        # 每段之间是可暂停点；暂停则中止本次转写并让出 worker，resume 后从头重跑
        if not db.get(vid):
            raise _Canceled()
        if control.is_paused(vid):
            raise _Paused()
        # 每段一产出就落库并广播，前端无需等整段完成
        db.append_segment(vid, seg, idx)
        pct = 40 + int(20 * min(seg["end"] / max(duration, 1), 1))
        db.update(vid, progress=pct, stage=f"转写 {int(seg['end'])}s / {int(duration)}s")
        events.publish(vid, {"type": "segment", "idx": idx, "segment": seg, "progress": pct})

    with _stage_timer(vid, timings, "asr"):
        try:
            models_dir = cfg["paths"]["models"]
            if not os.path.isabs(models_dir):
                models_dir = os.path.join(BASE, models_dir)
            asr = transcribe(audio, asr_cfg, models_dir,
                             on_segment=_on_segment, effective_backend=backend_actual,
                             should_stop=should_stop)
        except ASRCancelled:
            checkpoint()
            return
        except (ASRConfigError, ASRError) as e:
            if control.is_paused(vid):
                raise _Paused()
            db.update(vid, status="failed", error=str(e)[:500], stage="转写失败",
                      finished_at=db.now())
            events.publish(vid, {"type": "status", "status": "failed", "error": str(e)[:300]})
            return
    _checkpoint(vid)
    # step44：云转写失败自动回退本地时，把回退提示落到任务行（error 字段兼作 warning 展示）
    if asr.get("fallback_from"):
        warn = f"云转写失败，已自动回退本地：{asr.get('fallback_reason', '')}"[:300]
        db.update(vid, error=warn)
        events.publish(vid, {"type": "status", "status": "processing", "error": warn})
    segments = asr["segments"]
    if not speaker_enabled:
        for segment in segments:
            segment.pop("speaker", None)
    db.update(vid, backend=asr["backend"])

    diar = []
    dcfg = cfg.get("diarization", {})
    with _stage_timer(vid, timings, "diarize"):
        if speaker_enabled:
            events.publish(vid, {"type": "stage", "stage": "说话人分离", "progress": 60})
            db.update(vid, stage="说话人分离", progress=60)
            if asr["backend"] != "doubao":
                try:
                    d = Diarizer(os.path.join(BASE, dcfg["segmentation_model"]),
                                 os.path.join(BASE, dcfg["embedding_model"]),
                                 float(dcfg.get("threshold", 0.5)))
                    diar = d.run(audio, should_cancel=should_stop)
                except Exception as e:
                    checkpoint()
                    db.update(vid, error=f"说话人分离失败（已跳过）：{e}"[:300])
    if not db.get(vid):
        return
    _checkpoint(vid)
    if speaker_enabled:
        segments = assign_speakers(segments, diar)
        db.update_speakers(vid, segments)
        events.publish(vid, {"type": "speakers", "speakers": [r.get("speaker") for r in segments]})

    # OCR：任务级开关（NULL=跟随全局）；关闭时不启动昂贵的画面识别
    # 第3批-2：实时读数据库，不用启动时的快照，也不写回——运行中改开关立即生效
    ocr_on = db.get(vid).get("ocr_enabled")
    if ocr_on is None:
        ocr_on = bool(db.get_setting("ocr_enabled", cfg.get("ocr", {}).get("enabled", True)))
    ocr_on = bool(ocr_on) and bool(cfg.get("ocr", {}).get("enabled", True))
    ocr = {"blocks": [], "status": "skipped"}
    with _stage_timer(vid, timings, "ocr"):
        db.update(vid, stage="识别画面中" if ocr_on else "画面识别已关闭", progress=70)
        if ocr_on:
            _set_ocr_status(vid, "running")
            try:
                ocr = ocr_frames.run_ocr(video, os.path.join(workdir, "frames"), cfg.get("ocr", {}),
                                         should_stop=should_stop)
                if ocr.get("status") == "cancelled":
                    checkpoint()
                _set_ocr_status(vid, ocr.get("status", "failed"), ocr.get("error"))
            except Exception as e:
                checkpoint()
                _set_ocr_status(vid, "failed", f"画面识别失败（已跳过）：{e}"[:300])
        else:
            _set_ocr_status(vid, "skipped")
            events.publish(vid, {"type": "stage", "stage": "画面识别已关闭", "progress": 70})

    _checkpoint(vid)
    with _stage_timer(vid, timings, "finalize"):
        db.update(vid, stage="整理结果中", progress=90)
        db.save_ocr(vid, [{"start": b["start"], "end": b["end"], "text": b["text"],
                           "score": sum(l["score"] for l in b["lines"]) / max(len(b["lines"]), 1)}
                          for b in ocr.get("blocks", [])])
        db.save_entities(vid, extract_entities(segments, ocr.get("blocks", [])))
        events.publish(vid, {"type": "extras", "progress": 96})
        _checkpoint(vid)
    db.update(vid, status="done", stage="", progress=100,
              finished_at=db.now())

    # 自动总结：核心功能，任务完成即无条件触发（step44 废止原总结开关与 summary.auto 配置），
    # 在后台线程执行；结果通过 SSE 通知前端自动呈现
    events.publish(vid, {"type": "done", "segments": len(segments)})

    threading.Thread(target=_auto_summary, args=(vid,), daemon=True).start()
