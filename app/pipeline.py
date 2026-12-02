# -*- coding: utf-8 -*-
"""处理流水线：下载后按依赖就绪并行执行音频、字幕转写、说话人分离、共享抽帧、
画面文字转写与画面语义转写。

并行规则：音频提取与共享抽帧可同时跑；字幕转写/说话人分离等音频就绪后启动，
画面文字转写/画面语义转写等共享帧就绪后启动。本地字幕转写、说话人分离与画面
文字转写共用任务内 CPU 许可，同一时刻只有一个真正占用 CPU；云端字幕转写是
网络提交/轮询，画面语义转写是网络请求，二者都不取许可，可与本地计算重叠。
云端字幕转写失败回退本地时重新取得同一许可，回退后的本地转写仍不与画面文字
转写重叠。
"""
import json
import inspect
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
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
import vision_understanding
import speaker_names


class _Canceled(Exception):
    """任务在暂停/排队期间被删除，安全退出流水线。"""


class _Paused(BaseException):
    """协作式暂停：让出唯一 worker，不阻塞队列。

    继承 BaseException 是有意为之：ASR 段回调出错会被 asr_backends 包装成
    ASRError（段落没落库即整体字幕转写失败，且不触发云端→本地回退），只有
    BaseException 才能让暂停从回调里逃逸，不被误判为字幕转写失败。
    """


def _checkpoint(vid):
    """协作式暂停检查点：任务被删除则取消（优先），暂停则让出 worker。"""
    if not db.get(vid):
        raise _Canceled()
    if control.is_paused(vid):
        raise _Paused()


class _Timings(dict):
    """阶段计时表：并行模块各自写入时用自身锁串行，JSON 序列化不会撞上并发修改。"""

    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()


def _set_timing(timings, name, ms):
    lock = getattr(timings, "lock", None)
    if lock is None:
        timings[name] = ms
        return
    with lock:
        timings[name] = ms


def _dump_timings(timings):
    lock = getattr(timings, "lock", None)
    if lock is None:
        return json.dumps(timings, ensure_ascii=False)
    with lock:
        return json.dumps(timings, ensure_ascii=False)


@contextmanager
def _stage_timer(vid, timings, name):
    started = time.monotonic()
    try:
        yield
    finally:
        _set_timing(timings, name, max(0, round((time.monotonic() - started) * 1000)))
        db.update(vid, stage_timings=_dump_timings(timings))


class _CpuGate:
    """任务内 CPU 重模块许可：同一时刻只允许一个本地计算模块占用 CPU。

    取许可的是本地字幕转写、说话人分离（独立子进程，但同样吃满 CPU）和
    画面文字转写：三者并行只会互相抢核，合起来并不比串行快。云端字幕转写的
    网络提交/轮询与画面语义转写的网络请求都不取许可，可与本地计算重叠；云端
    字幕转写失败回退本地时，回退段通过 local_context 钩子重新取得同一许可，
    因此回退后的本地 ASR 仍不会与画面文字转写重叠。

    许可只属于一个任务（process 内新建），不同任务之间互不阻塞。
    """

    def __init__(self):
        self._sem = threading.BoundedSemaphore(1)

    def acquire(self, should_stop=None, poll=0.1):
        """取许可；排队期间轮询 should_stop，命中则放弃并返回 False。

        取到后再确认一次：许可恰好在暂停瞬间释放时，不能把模块放进去执行。
        """
        return self.acquire_wait(should_stop, poll)[0]

    def acquire_wait(self, should_stop=None, poll=0.1):
        """取许可并返回 (是否取到, 真实排队毫秒)。

        只有真正在信号量上排队时才返回等待毫秒；空闲时返回 (True, None)，
        调用方可据此区分“没排队”和“排了 0ms”。等待只统计信号量阻塞，
        不含 should_stop 检查等周边开销。
        """
        if should_stop and should_stop():
            return False, None
        if self._sem.acquire(blocking=False):
            if should_stop and should_stop():
                self._sem.release()
                return False, None
            return True, None
        started = time.monotonic()
        while True:
            if should_stop and should_stop():
                return False, None
            if self._sem.acquire(timeout=poll):
                waited_ms = max(0, round((time.monotonic() - started) * 1000))
                if should_stop and should_stop():
                    self._sem.release()
                    return False, None
                return True, waited_ms

    def release(self):
        self._sem.release()

    @contextmanager
    def hold(self, should_stop=None):
        """持许可执行；未取到（任务已暂停/删除）时 yield False，由调用方收尾。"""
        if not self.acquire(should_stop):
            yield False
            return
        try:
            yield True
        finally:
            self.release()


def _mark_abandoned(vid, status_field, setter, abandoned_statuses=("running",)):
    """中止流水线时把仍停在等待/运行态的模块落为 cancelled。

    这些模块的结果不会再落库，留着 running（或等许可时的 pending）会让前端
    一直显示“处理中/等待中”。默认只处理 running；OCR 在等许可期间保持
    pending，因此它的调用方要显式传入 ("pending", "running")。
    """
    row = db.get(vid) or {}
    if row.get(status_field) in abandoned_statuses:
        setter(vid, "cancelled")


_OCR_ABANDONED_STATUSES = ("pending", "running")


def _frames_cancelled(exc):
    """共享抽帧在暂停/删除时抛出的 _Cancelled（不能当成抽帧失败降级）。"""
    cancelled = getattr(ocr_frames, "_Cancelled", None)
    return cancelled is not None and isinstance(exc, cancelled)


@contextmanager
def _abandon_modules_on_yield(abort, vid, ocr_on, vision_on):
    """流水线让出（_Paused/_Canceled）时，把仍在等待/运行的本轮模块落为 cancelled。

    暂停可能发生在任意检查点（音频就绪、共享帧出错等），此时 OCR/画面语义可能
    还停在 pending；取消信号已经发出，不能让这些模块的状态悬空。
    """
    try:
        yield
    except (_Paused, _Canceled):
        abort.set()
        if ocr_on:
            _mark_abandoned(vid, "ocr_status", _set_ocr_status, _OCR_ABANDONED_STATUSES)
        if vision_on:
            _mark_abandoned(vid, "vision_status", _set_vision_status,
                            _OCR_ABANDONED_STATUSES)
        raise


def _real_number(value):
    """只接受真实非负有限数字（排除 bool/NaN/负数）；非法值返回 None，不补造。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    rounded = int(round(value))
    return rounded if rounded >= 0 else None


def _ocr_progress_event(vid, progress):
    """把 run_ocr 的 on_progress 汇报原样转成 SSE；缺失字段不补造。

    run_ocr 汇报的键名以 frames_total/frames_done/frames_reused 为准，
    同时兼容 done/reused/reused_frames 几种写法。
    """
    if not isinstance(progress, dict):
        return None
    event = {"type": "ocr_progress", "id": vid}
    pairs = (
        ("frames_total", progress.get("frames_total")),
        ("frames_done", progress.get("frames_done", progress.get("done"))),
        ("frames_reused", progress.get(
            "frames_reused", progress.get("reused", progress.get("reused_frames")))),
    )
    for name, raw in pairs:
        value = _real_number(raw)
        if value is not None:
            event[name] = value
    return event if len(event) > 2 else None


_OCR_METRIC_KEYS = (
    ("init_ms", "ocr_init_ms"),
    ("inference_ms", "ocr_inference_ms"),
    ("frames_reused", "ocr_reused_frames"),
    ("reused_frames", "ocr_reused_frames"),
    ("engines_initialized", "ocr_engines_initialized"),
    ("frames_total", "ocr_frames_total"),
    ("frames_done", "ocr_frames_done"),
)


def _accepts_keyword(fn, name):
    """目标可调用对象是否显式声明了该关键字参数（用于可选回调的兼容调用）。"""
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _record_ocr_metrics(timings, result):
    """把 run_ocr 汇报的真实耗时/复用指标落到独立计时键；缺失不写占位。"""
    if not isinstance(result, dict):
        return
    for source, target in _OCR_METRIC_KEYS:
        value = _real_number(result.get(source))
        if value is not None:
            _set_timing(timings, target, value)


def _set_ocr_status(vid, status, error=None):
    db.update(vid, ocr_status=status, ocr_error=error or None)
    events.publish(vid, {"type": "ocr_status", "id": vid,
                         "status": status, "error": error or ""})


def _set_vision_status(vid, status, error=None):
    db.update(vid, vision_status=status, vision_error=error or None)
    events.publish(vid, {"type": "vision_status", "id": vid,
                         "status": status, "error": error or ""})


def _measure(timings, name, fn):
    started = time.monotonic()
    try:
        return fn()
    finally:
        _set_timing(timings, name, max(0, round((time.monotonic() - started) * 1000)))


CONFIG_PATH = os.path.join(BASE, "config.json")
CONFIG_EXAMPLE_PATH = os.path.join(BASE, "config.example.json")
PY = sys.executable
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)   # Windows 下不弹黑窗


class ConfigError(RuntimeError):
    """配置文件缺失或损坏：消息直接作为任务失败原因展示给用户。"""


def load_config():
    """读取运行配置；缺 config.json 时回退 config.example.json。

    配置文件损坏时抛出带中文说明的 ConfigError，而不是把
    FileNotFoundError/JSONDecodeError 抛给每个任务。
    """
    path = CONFIG_PATH
    if not os.path.isfile(path):
        if not os.path.isfile(CONFIG_EXAMPLE_PATH):
            raise ConfigError(
                f"缺少配置文件：{os.path.basename(path)} 与 "
                f"{os.path.basename(CONFIG_EXAMPLE_PATH)} 均不存在，请恢复默认配置后重试")
        path = CONFIG_EXAMPLE_PATH
    name = os.path.basename(path)
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"配置文件 {name} 不是合法的 JSON（第 {exc.lineno} 行第 {exc.colno} 列：{exc.msg}），"
            "请修正 JSON 格式后重试") from exc
    except UnicodeDecodeError as exc:
        raise ConfigError(f"配置文件 {name} 不是 UTF-8 编码，请转存为 UTF-8 后重试") from exc
    except OSError as exc:
        raise ConfigError(f"无法读取配置文件 {name}：{exc}") from exc
    if not isinstance(cfg, dict):
        raise ConfigError(f"配置文件 {name} 的内容必须是 JSON 对象")
    return cfg


# 第2批-2：detect_platform 统一用 metadata.detect_platform（规则更全、大小写安全）
# 调用方：main.py 与下方 download 均直接使用 metadata.detect_platform


def _taskkill_tree(proc, hard=False):
    """Windows：终止整个进程树（抖音浏览器 Edge 子进程也会被清理）。

    taskkill 返回非零（进程已退出、权限不足等）同样视为失败，必须退回
    单进程 terminate/kill，避免调用方误以为进程树已清理而留下孤儿。
    """
    if proc.poll() is not None:
        return
    cmd = ["taskkill", "/PID", str(proc.pid), "/T"]
    if hard:
        cmd.append("/F")
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=10,
                                creationflags=_CREATE_NO_WINDOW)
        if result.returncode == 0:
            return
    except (OSError, subprocess.SubprocessError):
        pass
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

    checkpoint 每次轮询调用；任何异常（含 _Paused/_Canceled 与意外错误）都先
    terminate→wait→kill 收尾再原样抛出。kill_tree=True 时（抖音浏览器）用
    taskkill /T 终止整个进程树，taskkill 非零退出再退回单进程清理，避免 Edge/profile 残留。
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

    def _terminate():
        """terminate → wait → kill 收尾；任何需要放弃子进程的路径都走这里。"""
        _stop_process(proc, hard=False, kill_tree=kill_tree)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _stop_process(proc, hard=True, kill_tree=kill_tree)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass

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
    except subprocess.TimeoutExpired:
        raise                            # 超时分支已自行 terminate/kill
    except (_Paused, _Canceled):
        _terminate()
        raise
    except BaseException:
        # checkpoint 抛出的非取消异常、KeyboardInterrupt 等同样不能留下孤儿进程
        _terminate()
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


def has_audio_track(path):
    streams = probe_streams(path)
    return not streams or any(s.get("codec_type") == "audio" for s in streams)


# ------------------------------------------------------------------ 下载
MEDIA_EXTS = {".3gp", ".aac", ".ac3", ".avi", ".flac", ".flv", ".m4a", ".m4v",
              ".mkv", ".mov", ".mp3", ".mp4", ".ogg", ".opus", ".ts", ".wav",
              ".webm", ".wma", ".wmv"}


def _is_media_file(path):
    """真实媒体成品：扩展名受支持，且不是下载器未完成的 .part/.ytdl 中间文件。"""
    name = os.path.basename(path or "")
    if name.lower().endswith((".part", ".ytdl")):
        return False
    if os.path.splitext(name)[1].lower() not in MEDIA_EXTS:
        return False
    return os.path.isfile(path)


def _printed_media_path(stdout):
    """取 yt-dlp `--print after_move:filepath` 输出中最后一条真实落盘的媒体路径。"""
    for line in reversed((stdout or "").splitlines()):
        path = line.strip().strip('"')
        if path and _is_media_file(path):
            return path
    return None


def _discard_file(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _durations_match(first, second, tolerance=0.25, ratio=0.02):
    """两段流是否属于同一作品：允许 0.25s 或 2% 中更小的偏差。

    旧实现取 ``max``，15s 的视频会和 13s 的音频被判同源；同一作品的分轨时长
    只会差零点几秒，收紧到较小值才能既放行真实分轨又拒绝错配。
    """
    if first <= 0 or second <= 0:
        return False
    return abs(first - second) <= min(tolerance, max(first, second) * ratio)


def _duration_gap(item, duration):
    """候选流与目标视频的时长差；任一时长未知时返回 None。"""
    if item["duration"] <= 0 or duration <= 0:
        return None
    return abs(item["duration"] - duration)


def _select_douyin_streams(parts, video_src=""):
    """确定目标视频流与需拼接的音频流；证据不足时明确失败，不按体积猜。

    parts 每项为 {"path", "url", "kinds", "duration"}。优先使用页面播放器
    src 指向的流；出现多个候选时只接受“时长相符”或“唯一自带音轨”这类
    可验证证据。单条静音视频没有任何音频候选时，明确返回视频本身。
    """
    videos = [p for p in parts if "video" in p["kinds"]]
    audios = [p for p in parts if "audio" in p["kinds"] and "video" not in p["kinds"]]
    if not videos:
        raise RuntimeError("捕获到的流中没有可用视频轨")

    if video_src:
        preferred = [v for v in videos if v["url"] == video_src]
        if preferred:
            videos = preferred

    if len(videos) > 1:
        # 优先用“与独立音频时长相符”这一证据收窄目标视频。
        narrowed = [v for v in videos
                    if any(_durations_match(v["duration"], a["duration"])
                           for a in audios)]
        if len(narrowed) == 1:
            videos = narrowed
        else:
            # 多候选中只有一条自带音轨：它本身是完整成品，是唯一合格候选。
            complete = [v for v in videos if "audio" in v["kinds"]]
            if len(complete) == 1:
                return complete[0], None
            raise RuntimeError("存在多个候选视频流且无法确认目标，已拒绝自动挑选")

    video = videos[0]
    # 视频流自带音频时本身就是同源成品，不需要再拼接其他音频。
    if "audio" in video["kinds"]:
        return video, None
    # 单条视频流且没有任何独立音频候选：这是静音作品，明确返回视频本身。
    if not audios:
        return video, None
    compatible = [a for a in audios
                  if _durations_match(video["duration"], a["duration"])]
    if not compatible:
        raise RuntimeError("无法确认音视频同源（时长缺失或与目标视频不一致），已拒绝拼接")
    # 多条音频都落在容差内时，取与目标视频时长差最小的一条，而不是按文件体积猜。
    return video, min(compatible, key=lambda a: _duration_gap(a, video["duration"]))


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

    p = run(cmd, 3600, checkpoint=checkpoint, kill_tree=True)
    if p.returncode != 0:
        raise RuntimeError(f"下载失败：{(p.stderr or p.stdout or '')[-500:]}")

    printed = _printed_media_path(p.stdout)
    if printed:
        return printed

    candidates = [os.path.join(workdir, name) for name in os.listdir(workdir)
                  if name.startswith("source.") and _is_media_file(os.path.join(workdir, name))]
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise RuntimeError(f"下载失败：未找到媒体文件 {(p.stderr or p.stdout or '')[-500:]}")
    names = "、".join(sorted(os.path.basename(c) for c in candidates))
    raise RuntimeError(f"下载完成但无法确定成品文件（存在多个候选：{names}）")


def download_douyin(url, workdir, cfg, checkpoint=None):
    """抖音：真实浏览器截获 DASH 双流后合并"""
    grab = os.path.join(BASE, "douyin_grab.py")
    if not os.path.isfile(grab):
        raise RuntimeError("缺少 douyin_grab.py")
    # 只有抖音下载路径依赖 douyin_grab；顶层导入会让缺失该文件时其他平台也无法启动。
    import douyin_grab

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
    if data.get("error"):
        raise RuntimeError(f"抖音目标作品校验失败：{data['error']}")
    # 只消费目标视频页面播放期间捕获的流：首页/推荐/广告同样有 douyinvod 直链。
    urls = douyin_grab.target_media_urls(data, url)
    if not urls:
        raise RuntimeError("未捕获到抖音媒体流（可能触发验证码或页面不是目标视频）")

    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
    parts = []
    for i, u in enumerate(urls):
        dst = os.path.join(workdir, f"part{i}.mp4")
        p = run(["curl", "-sL", "-m", "600", "-A", ua, "-H", "Referer: https://www.douyin.com/",
                 "-o", dst, u], 700, checkpoint=checkpoint)
        if p.returncode != 0:
            _discard_file(dst)          # curl 失败时文件可能已被截断，不能当成品
            continue
        try:
            size = os.path.getsize(dst)
        except OSError:
            continue
        if size < 10240:
            _discard_file(dst)
            continue
        kinds = {s.get("codec_type") for s in probe_streams(dst)}
        parts.append({"path": dst, "url": u, "kinds": kinds, "duration": probe_duration(dst)})

    video, audio = _select_douyin_streams(parts, data.get("video_src") or "")
    if audio is None:
        return video["path"]
    merged = os.path.join(workdir, "source.mp4")
    p = run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-i", video["path"], "-i", audio["path"],
             "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", merged], 1800,
            checkpoint=checkpoint)
    if p.returncode != 0 or not os.path.exists(merged):
        raise RuntimeError(f"音视频合并失败：{p.stderr[-300:]}")
    return merged


def download(url, workdir, cfg, checkpoint=None):
    if os.path.isfile(url):
        return os.path.abspath(url), "local"
    platform = metadata.detect_platform(url)
    if platform == "douyin":
        return download_douyin(url, workdir, cfg, checkpoint), platform
    return download_generic(url, workdir, cfg, checkpoint), platform


# ------------------------------------------------------------------ 音频
def _audio_is_current(video, out):
    """既有音频必须由当前视频文件产出，不能把上一轮视频的音频配给新视频。"""
    try:
        return os.stat(out).st_mtime_ns >= os.stat(video).st_mtime_ns
    except OSError:
        return False


def extract_audio(video, workdir, checkpoint=None):
    out = os.path.join(workdir, "audio.16k.wav")
    if os.path.isfile(out) and os.path.getsize(out) > 1024 and _audio_is_current(video, out):
        return out
    # 先写同目录临时 WAV（扩展名不变，ffmpeg 才能按 WAV 封装），成功后原子发布：
    # 失败/取消只留下可清理的临时文件，audio.16k.wav 永远要么不存在要么完整。
    fd, tmp = tempfile.mkstemp(suffix=".wav", prefix=".audio.16k.", dir=workdir)
    os.close(fd)
    try:
        p = run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", video,
                 "-vn", "-map", "0:a:0", "-af", "highpass=f=80,loudnorm=I=-16:TP=-1.5:LRA=11",
                 "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", tmp], 3600, checkpoint=checkpoint)
        if p.returncode != 0:
            raise RuntimeError(f"抽音频失败：{p.stderr[-300:]}")
        os.replace(tmp, out)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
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
            stderr_buf = bytearray()

            def _drain_stderr():
                """持续排空 stderr，避免子进程写满管道后阻塞到超时。"""
                try:
                    while True:
                        chunk = proc.stderr.read(4096) if proc.stderr else b""
                        if not chunk:
                            break
                        stderr_buf.extend(chunk)
                        if len(stderr_buf) > 64 * 1024:
                            del stderr_buf[:-16 * 1024]
                except (OSError, ValueError):
                    pass

            stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
            stderr_thread.start()
            deadline = time.time() + timeout
            while proc.poll() is None:
                if should_cancel and should_cancel():
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    raise ASRCancelled("说话人分离已取消")
                if time.time() > deadline:
                    proc.kill()
                    raise RuntimeError(f"说话人分离超时（>{timeout}s）")
                time.sleep(0.3)
            stderr_thread.join(timeout=5)
            if proc.returncode != 0:
                err = bytes(stderr_buf)[-500:].decode("utf-8", "ignore")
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


# ------------------------------------------------------------------ 自动总结
def _auto_summary(vid):
    """任务完成后的自动总结：把 running → done/failed/skipped 广播给前端。

    llm_summary.summarize_async 的返回契约：成功=结果 dict；手动总结占用锁或
    结果属于已作废的旧轮次={"status":"skipped","error":""}；真实失败=None
    （原因已落库）。跳过不是失败，不能广播成 failed 让前端显示错误；真实失败
    但 DB 仍保留上次成功总结（done+overview）时广播 done+error，与 GET /summary
    的 done 保持一致。

    轮次栅栏：任务已删除或已进入新一轮处理（重处理/重建）时不再启动总结；
    旧轮次的结果迟到返回时，既不广播也不清事件缓冲，避免把新轮次的 SSE 清掉。
    """
    import llm_summary                 # 延迟导入：总结依赖只在真正总结时加载

    v = db.get(vid)
    if not v or v["status"] != "done":
        return                         # 已删除或新一轮已接管：旧轮次不得再启动总结
    epoch = int(v.get("result_epoch") or 0)
    started_at = db.start_summary(vid, expected_epoch=epoch)
    if started_at is None:
        return                         # 检查后轮次已被推进：旧轮次直接作废
    events.publish(vid, {"type": "summary", "status": "running", "id": vid,
                         "started_at": started_at})
    result = None
    try:
        result = llm_summary.summarize_async(vid)
    except Exception as exc:
        db.save_summary(vid, {"status": "failed", "error": llm_summary.friendly_error(exc),
                              "model": "", "provider": "", "epoch": epoch})
    if db.result_epoch(vid) != epoch:
        return                         # 旧轮次迟到结果：不广播、不清新轮次缓冲
    status = (result or {}).get("status")
    if status == "done":
        event = {"status": "done", "error": ""}
    elif status == "skipped":
        event = {"status": "skipped", "error": ""}
    else:
        s = db.get_summary(vid) or {}
        if s.get("status") in ("done", "running") and s.get("overview"):
            # running 也可能包着上次成功总结；真实失败或异常时仍广播旧结果与错误，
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


def _task_option_enabled(video, key, cfg):
    """任务有效开关：仅 options_customized=1 时读取任务局部值，否则读最新全局。

    旧库迁移留下的非空四项值没有定制标记，不能覆盖全局设置。
    """
    if video and video.get("options_customized") and video.get(key) is not None:
        return bool(video[key])
    if key == "diarization_enabled":
        return _diarization_enabled(cfg)
    if key == "ocr_enabled":
        return bool(db.get_setting(key, cfg.get("ocr", {}).get("enabled", True)))
    if key == "vision_enabled":
        return bool(db.get_setting(key, cfg.get("vision", {}).get("enabled", False)))
    return bool(db.get_setting(key, key == "asr_enabled"))


# ------------------------------------------------------------------ 主流程
def _unchanged_manual_speakers(vid, snapshot):
    """只返回仍与运行前快照一致的 manual 别名。

    用户可能在运行期间通过 API 改名：姓名或签名任一变化都说明库内已有更新的
    用户输入，不能再拿旧快照覆盖；别名被删除时同样不恢复。
    """
    current = {db.speaker_id(row.get("speaker")): row
               for row in db.get_speaker_aliases(vid)
               if row.get("source") == "manual"}
    kept = []
    for alias in snapshot:
        speaker = db.speaker_id(alias.get("speaker"))
        now = current.get(speaker)
        if now is None:
            continue
        if now.get("name") != alias.get("name"):
            continue
        if (now.get("signature") or "") != (alias.get("signature") or ""):
            continue
        kept.append(alias)
    return kept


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
    timings = _Timings()
    db.update(vid, workdir=workdir, status="downloading", stage="下载视频中", progress=10,
              started_at=db.now(), stage_timings="{}", ocr_status="pending", ocr_error=None,
              vision_status="pending", vision_error=None)

    with _stage_timer(vid, timings, "download"):
        # 复用已有下载产物：重新处理与暂停后继续都从磁盘上的视频继续，避免重复下载
        reused_video = v.get("video_path")
        if reused_video and os.path.isfile(reused_video):
            video, platform = reused_video, (v.get("platform") or metadata.detect_platform(v["source"]))
            db.update(vid, stage="复用已下载视频", progress=20)
        else:
            video, platform = download(v["source"], workdir, cfg, checkpoint)
            if v.get("force"):
                # force 重建会换掉视频文件，上一轮的音频/字幕不能继续复用
                _discard_file(os.path.join(workdir, "audio.16k.wav"))
        _checkpoint(vid)
        duration = probe_duration(video)
    # 网络平台下载文件名是统一的 source.mp4，不能拿它当标题（会显示 "source"）；
    # 沿用创建任务时写入的可读标题（域名·尾段），仅本地文件用真实文件名。
    if platform == "local":
        title = os.path.basename(video)
    else:
        title = v.get("title") or os.path.splitext(os.path.basename(video))[0]
    title = metadata.clean_title(title) or title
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

    asr_on = _task_option_enabled(v, "asr_enabled", cfg)
    if asr_on and not has_audio_track(video):
        asr_on = False
        db.update(vid, error="未检测到音轨，已跳过字幕转写")
    speaker_enabled = asr_on and _task_option_enabled(v, "diarization_enabled", cfg)
    vision_on = _task_option_enabled(v, "vision_enabled", cfg)

    def ocr_current():
        row = db.get(vid)
        if not row:
            return False
        return (_task_option_enabled(row, "ocr_enabled", cfg)
                and bool(cfg.get("ocr", {}).get("enabled", True)))

    ocr_on = ocr_current()
    manual_speakers = [a for a in db.get_speaker_aliases(vid) if a.get("source") == "manual"]
    db.clear_results(vid)
    db.update(vid, backend=None, stage="处理中", progress=40)
    asr_cfg = asr_config.resolve(cfg)
    override = (v.get("asr_backend_override") or "").strip()
    if override in ("local", "doubao"):
        asr_cfg["backend"] = override
    backend_actual = (asr_cfg.get("backend") or "local").lower()
    asr_cfg.setdefault("doubao", {})["enable_speaker_info"] = speaker_enabled
    work_stage = "本地字幕转写中" if backend_actual == "local" else "云端字幕转写中"
    db.update(vid, stage=work_stage)
    events.publish(vid, {"type": "stage", "stage": work_stage, "progress": 40})

    def _on_segment(seg, idx):
        seg = dict(seg)
        if not speaker_enabled:
            seg.pop("speaker", None)
        if not db.get(vid):
            raise ASRCancelled("任务已删除")
        if control.is_paused(vid):
            raise _Paused()
        db.append_segment(vid, seg, idx)
        pct = 40 + int(30 * min(seg["end"] / max(duration, 1), 1))
        db.update(vid, progress=pct, stage=f"字幕转写 {int(seg['end'])}s / {int(duration)}s")
        events.publish(vid, {"type": "segment", "idx": idx, "segment": seg, "progress": pct})

    models_dir = cfg["paths"]["models"]
    if not os.path.isabs(models_dir):
        models_dir = os.path.join(BASE, models_dir)
    dcfg = cfg.get("diarization", {})
    vision_cfg = dict(cfg.get("vision", {}))
    for key in ("api_base", "model"):
        saved = db.get_setting("vision_" + key, None)
        if saved:
            vision_cfg[key] = saved
    vision_cfg["api_key"] = db.get_setting("vision_api_key", "")
    abort = threading.Event()
    module_should_stop = lambda: abort.is_set() or should_stop()
    asr = None
    segments = []
    diar = []
    ocr = {"blocks": [], "status": "skipped"}
    vision = {"blocks": [], "status": "skipped"}

    gate = _CpuGate()
    # 本轮是否已有启用模块因取消而交出空结果。即使暂停标志被用户快速清掉，
    # 这种轮次也不能继续落 done，必须让出给 resume 重新入队后的下一轮。
    round_cancelled = False
    with _abandon_modules_on_yield(abort, vid, ocr_on, vision_on), \
            ThreadPoolExecutor(max_workers=6) as pool:
        # 阶段一（外部进程 / IO）：音频提取与共享抽帧互不依赖，可以并行。
        # 二者不占 CPU 许可——ffmpeg 在子进程里跑，这里只轮询。
        audio_future = None
        frames_future = None
        if asr_on:
            audio_future = pool.submit(
                _measure, timings, "extract_audio",
                lambda: extract_audio(video, workdir, checkpoint))
        if ocr_on or vision_on:
            frames_future = pool.submit(
                _measure, timings, "frames",
                lambda: ocr_frames.sample_changed_frames(
                    video, os.path.join(workdir, "frames"), **{
                        "fps": cfg.get("ocr", {}).get("fps", 0.2),
                        "max_frames": cfg.get("ocr", {}).get("max_frames", 400),
                        "max_width": cfg.get("ocr", {}).get("max_width", 1280),
                        "should_stop": module_should_stop,
                    }))

        # 阶段二（依赖音频）：字幕转写与本地分离都要等音频就绪。本地字幕转写、
        # 本地分离与画面文字转写共用任务内 CPU 许可，任意时刻只有一个真正占 CPU。
        # 云端字幕转写只是网络提交/轮询，不取许可，可让 OCR 并行；只有失败回退
        # 本地时才通过 local_context 重新取同一许可。本地入口自身等许可的时间不
        # 计入 asr 阶段；云端回退等许可的时间属于该次转写墙钟，仍计入 asr。
        audio = audio_future.result() if audio_future else None
        _checkpoint(vid)

        @contextmanager
        def local_context():
            """云端回退本地时取同一 CPU 许可；拿不到（暂停/删除）抛 ASRCancelled。"""
            with gate.hold(module_should_stop) as granted:
                if not granted:
                    raise ASRCancelled("等待 CPU 许可时任务已暂停或删除")
                yield

        def _transcribe():
            extra = {}
            if backend_actual != "local":
                # 只有云端才可能需要回退，本地入口已由 run_asr 持许可
                extra["local_context"] = local_context
            return transcribe(
                audio, asr_cfg, models_dir, on_segment=_on_segment,
                effective_backend=backend_actual, should_stop=module_should_stop,
                **extra)

        def run_asr():
            if backend_actual != "local":
                # 云端网络期不持许可：画面文字转写可同时跑
                return _measure(timings, "asr", _transcribe)
            with gate.hold(module_should_stop) as granted:
                if not granted:
                    raise ASRCancelled("等待 CPU 许可时任务已暂停或删除")
                stage = "本地模型准备中（首次运行可能下载）"
                db.update(vid, stage=stage)
                events.publish(vid, {"type": "stage", "stage": stage})
                return _measure(timings, "asr", _transcribe)

        def run_diarization():
            with gate.hold(module_should_stop) as granted:
                if not granted:
                    # 等许可期间被暂停/删除：明确返回取消，不能当成“分离结果为 0”继续
                    raise ASRCancelled("等待 CPU 许可时任务已暂停或删除")
                engine = Diarizer(os.path.join(BASE, dcfg["segmentation_model"]),
                                  os.path.join(BASE, dcfg["embedding_model"]),
                                  float(dcfg.get("threshold", 0.5)))
                return _measure(timings, "diarize",
                                lambda: engine.run(audio, should_cancel=module_should_stop))

        asr_future = pool.submit(run_asr) if asr_on else None
        diar_future = (pool.submit(run_diarization)
                       if speaker_enabled and backend_actual == "local" else None)
        frame_error = None
        frames_cancelled = False
        try:
            sampled = frames_future.result() if frames_future else None
        except Exception as e:
            if _frames_cancelled(e):
                # 抽帧是协作式取消：即使暂停标志刚被快速清掉，也必须落 cancelled 并让出本轮
                frames_cancelled = True
                abort.set()
                _mark_abandoned(vid, "ocr_status", _set_ocr_status, _OCR_ABANDONED_STATUSES)
                _mark_abandoned(vid, "vision_status", _set_vision_status,
                                _OCR_ABANDONED_STATUSES)
                checkpoint()            # 仍在暂停/已删除：按 _Paused/_Canceled 退出
                round_cancelled = True
                sampled = None
            else:
                checkpoint()
                frame_error = e
                sampled = None
        ocr_on = ocr_current()
        if ocr_on and sampled is None and frames_future is None:
            try:
                sampled = _measure(timings, "frames",
                                   lambda: ocr_frames.sample_changed_frames(
                                       video, os.path.join(workdir, "frames"),
                                       should_stop=module_should_stop))
            except Exception as e:
                if not _frames_cancelled(e):
                    checkpoint()
                    frame_error = e
                else:
                    frames_cancelled = True
                    abort.set()
                    _mark_abandoned(vid, "ocr_status", _set_ocr_status,
                                    _OCR_ABANDONED_STATUSES)
                    checkpoint()
                    round_cancelled = True

        # 阶段三（依赖共享帧）：画面文字转写与画面语义转写。前者是 CPU 重模块，
        # 等许可；后者是网络请求，不占许可，因此每个批次都能与本地计算重叠。
        def on_ocr_progress(progress):
            event = _ocr_progress_event(vid, progress)
            if event:
                events.publish(vid, event)

        # on_progress 是可选参数：run_ocr 声明了才传，避免旧实现/旧替身因未知关键字失败
        pass_progress = _accepts_keyword(ocr_frames.run_ocr, "on_progress")

        def run_ocr():
            ready_at = time.monotonic()
            granted, queued_ms = gate.acquire_wait(module_should_stop)
            if not granted:
                # 等许可期间保持 pending；放弃时直接清成 cancelled，不写 running
                _set_ocr_status(vid, "cancelled")
                return {"status": "cancelled", "blocks": [], "error": None}
            # OCR 就绪到取得许可的真实等待；从未排队就不写这个键（不伪造 0 等待）
            waited_ms = (None if queued_ms is None
                         else max(0, round((time.monotonic() - ready_at) * 1000)))
            try:
                if waited_ms is not None and waited_ms >= 100:
                    # 只有实质排队（≥ 一个轮询周期）才落库；纯调度抖动不算等待
                    _set_timing(timings, "ocr_wait_ms", waited_ms)
                _set_ocr_status(vid, "running")
                if module_should_stop():
                    # 取到许可后、写 running 之前恰好被中止：立即纠正，不留 running
                    _set_ocr_status(vid, "cancelled")
                    return {"status": "cancelled", "blocks": [], "error": None}
                kwargs = {"should_stop": module_should_stop, "sampled": sampled}
                if pass_progress:
                    kwargs["on_progress"] = on_ocr_progress
                return _measure(timings, "ocr", lambda: ocr_frames.run_ocr(
                    video, os.path.join(workdir, "frames"), cfg.get("ocr", {}), **kwargs))
            finally:
                gate.release()

        def run_vision():
            return _measure(timings, "vision", lambda: vision_understanding.run_vision(
                sampled, vision_cfg, should_stop=module_should_stop))

        if frames_cancelled:
            pass                         # 状态已在取消分支落为 cancelled，本轮稍后让出
        elif ocr_on and frame_error is None:
            # 状态保持 pending：真正拿到许可后由 run_ocr 写 running
            ocr_future = pool.submit(run_ocr)
        elif ocr_on:
            timings["ocr"] = 0
            _set_ocr_status(vid, "failed", f"共享抽帧失败（已跳过）：{frame_error}"[:300])
        else:
            timings["ocr"] = 0
            _set_ocr_status(vid, "skipped")
        if frames_cancelled:
            pass
        elif vision_on and frame_error is None:
            _set_vision_status(vid, "running")
            vision_future = pool.submit(run_vision)
        elif vision_on:
            timings["vision"] = 0
            _set_vision_status(vid, "failed", f"共享抽帧失败（已降级）：{frame_error}"[:300])
        else:
            timings["vision"] = 0
            _set_vision_status(vid, "skipped")

        try:
            if asr_future:
                asr = asr_future.result()
        except (_Paused, _Canceled):
            # 段落回调里抛出的暂停/删除：让仍在跑的模块停下，并把它们标成 cancelled
            abort.set()
            _mark_abandoned(vid, "ocr_status", _set_ocr_status, _OCR_ABANDONED_STATUSES)
            _mark_abandoned(vid, "vision_status", _set_vision_status)
            raise
        except ASRCancelled:
            abort.set()
            _mark_abandoned(vid, "ocr_status", _set_ocr_status, _OCR_ABANDONED_STATUSES)
            _mark_abandoned(vid, "vision_status", _set_vision_status)
            checkpoint()
            return
        except (ASRConfigError, ASRError) as e:
            abort.set()
            _mark_abandoned(vid, "ocr_status", _set_ocr_status, _OCR_ABANDONED_STATUSES)
            _mark_abandoned(vid, "vision_status", _set_vision_status)
            if control.is_paused(vid):
                raise _Paused()
            db.update(vid, status="failed", error=str(e)[:500], stage="字幕转写失败",
                      finished_at=db.now())
            events.publish(vid, {"type": "status", "status": "failed", "error": str(e)[:300]})
            return

        if asr is not None:
            if asr.get("fallback_from"):
                warn = f"云端字幕转写失败，已自动回退本地字幕转写：{asr.get('fallback_reason', '')}"[:300]
                db.update(vid, error=warn)
                events.publish(vid, {"type": "status", "status": "processing", "error": warn})
            segments = asr["segments"]
            if not speaker_enabled:
                for segment in segments:
                    segment.pop("speaker", None)
            db.update(vid, backend=asr["backend"])
            if speaker_enabled and asr["backend"] != "doubao" and diar_future is None:
                diar_future = pool.submit(run_diarization)

        if diar_future:
            try:
                diar = diar_future.result()
            except ASRCancelled:
                # 暂停/删除导致的取消不是“分离失败”，本轮结果不完整，必须让出重跑
                round_cancelled = True
                abort.set()
                _mark_abandoned(vid, "ocr_status", _set_ocr_status, _OCR_ABANDONED_STATUSES)
                _mark_abandoned(vid, "vision_status", _set_vision_status,
                                _OCR_ABANDONED_STATUSES)
                checkpoint()
            except Exception as e:
                # 分离失败是降级跳过，不 abort：画面文字/画面语义转写仍在跑，不能连带取消它们
                checkpoint()
                db.update(vid, error=f"说话人分离失败（已跳过）：{e}"[:300])
        else:
            timings["diarize"] = 0
        if speaker_enabled and segments:
            segments = assign_speakers(segments, diar)
            # 内存段没有 idx（idx 是落库参数）。补上后再算签名与命名，
            # 否则 auto 姓名的签名与库内发言段签名永远不一致。
            for index, segment in enumerate(segments):
                segment["idx"] = index
            db.update_speakers(vid, segments)
            db.restore_manual_speakers(
                vid, _unchanged_manual_speakers(vid, manual_speakers))
            try:
                speaker_names.resolve_names(vid, segments)
            except Exception:
                pass
            events.publish(vid, {"type": "speakers", "speaker_defs": db.get_speakers(vid),
                                 "speakers": [r.get("speaker") for r in segments]})

        if ocr_on and frame_error is None and not frames_cancelled:
            try:
                ocr = ocr_future.result()
                _record_ocr_metrics(timings, ocr)
                if ocr.get("status") == "cancelled":
                    # 模块已取消：即使暂停标志被快速清掉，本轮也不能落 done
                    round_cancelled = True
                    abort.set()
                    _set_ocr_status(vid, "cancelled", ocr.get("error"))
                    checkpoint()
                else:
                    _set_ocr_status(vid, ocr.get("status", "failed"), ocr.get("error"))
            except Exception as e:
                checkpoint()
                _set_ocr_status(vid, "failed", f"画面文字转写失败（已跳过）：{e}"[:300])
        if vision_on and frame_error is None and not frames_cancelled:
            try:
                vision = vision_future.result()
                if vision.get("status") == "cancelled":
                    round_cancelled = True
                    abort.set()
                    _set_vision_status(vid, "cancelled", vision.get("error"))
                    checkpoint()
                else:
                    _set_vision_status(vid, vision.get("status", "failed"),
                                       vision.get("error"))
            except Exception as e:
                checkpoint()
                _set_vision_status(vid, "failed", f"画面语义转写失败（已降级）：{e}"[:300])

    _checkpoint(vid)
    if round_cancelled:
        # 快速 resume 已清掉暂停标志，但本轮启用模块交出了空结果：
        # 不落 done，按让出处理；resume 已把任务重新入队，由下一轮完整重跑，
        # 备份快照也得以保留到下一轮真正成功/失败。
        raise _Paused()
    db.update(vid, stage_timings=_dump_timings(timings))
    with _stage_timer(vid, timings, "finalize"):
        db.update(vid, stage="整理结果中", progress=90)
        db.save_ocr(vid, [{"start": b["start"], "end": b["end"], "text": b["text"],
                           "score": sum(l["score"] for l in b["lines"]) / max(len(b["lines"]), 1)}
                          for b in ocr.get("blocks", [])])
        db.save_visual(vid, vision.get("blocks", []))
        db.save_entities(vid, extract_entities(segments, ocr.get("blocks", [])))
        events.publish(vid, {"type": "extras", "progress": 96})
        _checkpoint(vid)
    # 真正走完才落 done：db.update 会同时把本轮标记为完整（result_complete=1），
    # 备份的提交/丢弃据此区分“本轮已完成”和“本轮中断”
    db.update(vid, status="done", stage="", progress=100,
              finished_at=db.now())

    # 复核真实状态：暂停若恰好落在最后一个检查点与 done 之间，暂停保护会让状态
    # 仍停在 paused（本轮结果并未完整落库）。此时既不能广播 done，也不能启动
    # 自动总结，按让出处理，保留 paused 与 staging 等 resume。
    final = db.get(vid)
    if not final:
        raise _Canceled()               # 落 done 前后被删除
    if final["status"] != "done":
        raise _Paused()

    # 自动总结：核心功能，任务完成即无条件触发（step44 废止原总结开关与 summary.auto 配置），
    # 在后台线程执行；结果通过 SSE 通知前端自动呈现
    events.publish(vid, {"type": "done", "segments": len(segments)})

    threading.Thread(target=_auto_summary, args=(vid,), daemon=True).start()
