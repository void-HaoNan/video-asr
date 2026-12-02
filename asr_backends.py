#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
字幕转写引擎抽象层：本地 faster-whisper（本地字幕转写）/ 豆包（云端字幕转写，
火山引擎录音文件识别）
统一输出结构：
{
  "backend": "local|doubao",
  "model": "...",
  "language": "zh",
  "duration": 176.0,
  "elapsed": 65.1,
  "meta": {...},
  "segments": [{"start": 0.0, "end": 1.2, "text": "...", "speaker": "1"}]
}
"""
import base64
import glob
import json
import os
import sys
from contextlib import contextmanager

BASE = os.path.dirname(os.path.abspath(__file__))
import sysconfig
import threading
import time
import uuid
import urllib.error
import urllib.request

import http_redirect


class ASRError(Exception):
    pass


class ASRConfigError(ASRError):
    """配置缺失/不可用，需要人工处理后重试"""


class ASRRequestError(ASRError):
    """调用失败（网络、鉴权、服务端错误）"""


class ASRHTTPError(ASRRequestError):
    """HTTP 层失败：保留状态码，供查询轮询区分瞬时错误与永久错误。"""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status

    @property
    def transient(self):
        """网络/限流/服务端错误可重试；其余 4xx（含 401/403）立即失败。"""
        return self.status in (408, 425, 429) or 500 <= self.status < 600


class ASRCancelled(Exception):
    """协作式取消：调度层必须原样上抛，既不回退本地，也不包装成请求错误。"""


class _SegmentCallbackError(ASRRequestError):
    """段回调（落库/SSE 推送）失败：必须让字幕转写整体失败，且不触发云端→本地回退"""


def _emit_segment(on_segment, seg, idx, backend):
    """回调承载增量落库与推送，失败意味着段落缺失，不能当作无害的推送异常吞掉。

    ASRCancelled 是调度层的取消信号，必须原样上抛继续走取消/暂停路径，
    不能被包装成 _SegmentCallbackError（否则删除中的任务会被记成字幕转写失败）。
    """
    try:
        on_segment(seg, idx)
    except ASRCancelled:
        raise
    except Exception as e:
        raise _SegmentCallbackError(
            f"字幕转写段回调失败（第 {idx + 1} 段）：{e}") from e


def _close_generator(gen):
    """尽力关闭转写段生成器；关闭失败不影响取消本身。"""
    closer = getattr(gen, "close", None)
    if closer is None:
        return
    try:
        closer()
    except Exception:
        pass


# ---------------------------------------------------------------- 本地后端
def _setup_cuda_dlls():
    nvidia_dir = os.path.join(sysconfig.get_paths()["purelib"], "nvidia")
    if not os.path.isdir(nvidia_dir):
        return
    for bin_dir in glob.glob(os.path.join(nvidia_dir, "*", "bin")):
        try:
            os.add_dll_directory(bin_dir)
        except (AttributeError, OSError):
            pass
        os.environ["PATH"] = bin_dir + os.pathsep + os.environ["PATH"]


_MODEL_CACHE = {}          # (model, device, compute, dir) -> WhisperModel
_MODEL_LOCK = threading.Lock()


def transcribe_local(audio_path, conf, models_dir, on_segment=None, should_stop=None):
    """on_segment(seg, idx) 在每段产出时立即回调，用于实时推送。

    should_stop: 可选取消谓词，每消费一段前调用；返回真值时关闭段生成器并抛 ASRCancelled。
    """
    _setup_cuda_dlls()
    os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    os.environ.setdefault("HF_HOME", models_dir)
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

    try:
        from faster_whisper import WhisperModel
    except ImportError as e:
        raise ASRConfigError(f"未安装 faster-whisper: {e}")

    hotwords = conf.get("hotwords") or ""
    term_file = conf.get("term_file")
    if term_file and not os.path.isabs(term_file):
        term_file = os.path.join(BASE, term_file)   # 第2批-4：相对路径基于项目根
    if term_file and os.path.isfile(term_file):
        with open(term_file, encoding="utf-8") as f:
            hotwords = " ".join([hotwords] + [ln.strip() for ln in f if ln.strip()]).strip()

    device = conf.get("device", "cuda")
    compute = conf.get("compute_type") or ("float16" if device == "cuda" else "int8")

    t0 = time.time()
    try:
        # 模型常驻：首次加载约数秒，之后同配置任务直接复用，首段延迟大幅下降
        cache_key = (conf.get("model", "large-v3"), device, compute, models_dir)
        with _MODEL_LOCK:
            model = _MODEL_CACHE.get(cache_key)
            if model is None:
                model = WhisperModel(conf.get("model", "large-v3"), device=device,
                                     compute_type=compute, download_root=models_dir)
                _MODEL_CACHE[cache_key] = model
    except Exception as e:
        raise ASRRequestError(f"本地模型加载失败（{device}/{compute}）：{e}")

    t1 = time.time()
    kwargs = dict(
        language=conf.get("language") or None,
        beam_size=conf.get("beam_size", 5),
        vad_filter=bool(conf.get("vad", True)),
        condition_on_previous_text=bool(conf.get("condition_on_previous_text", True)),
        word_timestamps=bool(conf.get("word_timestamps", False)),
    )
    if kwargs["vad_filter"]:
        kwargs["vad_parameters"] = dict(min_silence_duration_ms=conf.get("min_silence_ms", 500))
    if hotwords:
        kwargs["hotwords"] = hotwords

    try:
        seg_iter, info = model.transcribe(audio_path, **kwargs)
        segments = []
        # 关键：保持生成器懒消费，每产出一段立刻回调，而不是等全部完成
        iterator = iter(seg_iter)
        while True:
            if should_stop is not None and should_stop():
                _close_generator(seg_iter)
                raise ASRCancelled("本地字幕转写已取消")
            try:
                s = next(iterator)
            except StopIteration:
                break
            seg = {"start": round(s.start, 3), "end": round(s.end, 3),
                   "text": s.text.strip()}
            segments.append(seg)
            if on_segment:
                _emit_segment(on_segment, seg, len(segments) - 1, "local")
    except ASRCancelled:
        raise                       # 取消：原样上抛，不包装成请求错误
    except _SegmentCallbackError:
        raise                       # 段落没落库：中止转写并保留原异常链
    except Exception as e:
        raise ASRRequestError(f"本地字幕转写失败：{e}") from e

    return {
        "backend": "local",
        "model": conf.get("model", "large-v3"),
        "language": info.language,
        "duration": round(info.duration, 3),
        "elapsed": round(time.time() - t1, 2),
        "load_seconds": round(t1 - t0, 2),
        "meta": {"device": device, "compute_type": compute, "hotwords": hotwords or None,
                 "vad": kwargs["vad_filter"]},
        "segments": segments,
    }


# ---------------------------------------------------------------- 豆包后端
SUBMIT_URL = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/submit"
QUERY_URL = "https://openspeech.bytedance.com/api/v3/auc/bigmodel/query"
OK_CODE = "20000000"
PENDING_CODES = {"20000001", "20000002"}
# 无公网 URL 时整段音频 base64 直传：给一个硬上限，超限直接按配置错误
# 走本地回退，避免长视频把内存和请求体撑爆。
MAX_INLINE_AUDIO_BYTES = 20 * 1024 * 1024


def _post(url, payload, headers, timeout=60):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with http_redirect.open_same_origin(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return dict(resp.headers), body
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise ASRHTTPError(e.code, f"HTTP {e.code}: {body[:400]}") from e
    except urllib.error.URLError as e:
        raise ASRRequestError(f"网络错误：{e.reason}") from e
    except Exception as e:
        # 读取超时（TimeoutError）、响应头/体类型异常等：统一收敛为请求错误，
        # 否则调度层看不到 ASRError，云端失败固定回退本地字幕转写就不会生效。
        raise ASRRequestError(f"请求失败（{type(e).__name__}）：{e}") from e


def _doubao_headers(conf):
    """构造豆包鉴权头（每次请求用新的 request-id）。"""
    return {
        "Content-Type": "application/json",
        "X-Api-Key": (conf.get("api_key") or "").strip(),
        "X-Api-Resource-Id": conf.get("resource_id", "volc.seedasr.auc"),
        "X-Api-Request-Id": str(uuid.uuid4()),
        "X-Api-Sequence": "-1",
    }


def doubao_submit_probe(audio_path, conf):
    """连通性探测：只提交一段极短音频，验证 Key/资源包可用，不等待字幕转写结果。"""
    if not (conf.get("api_key") or "").strip():
        raise ASRConfigError("未配置云端字幕转写 API Key")
    if not os.path.isfile(audio_path):
        raise ASRConfigError("探针音频不存在")
    with open(audio_path, "rb") as f:
        audio_b64 = base64.b64encode(f.read()).decode("ascii")
    payload = {
        "user": {"uid": "video-asr-local"},
        "audio": {"data": audio_b64, "format": "wav", "rate": 16000, "bits": 16, "channel": 1},
        "request": {"model_name": "bigmodel", "show_utterances": True},
    }
    resp_headers, body = _post(SUBMIT_URL, payload, _doubao_headers(conf))
    code = resp_headers.get("X-Api-Status-Code") or resp_headers.get("x-api-status-code") or ""
    if code and code != OK_CODE and code not in PENDING_CODES:
        raise ASRRequestError(
            f"云端字幕转写提交失败 [{code}] {resp_headers.get('X-Api-Message','')} {body[:200]}")
    return True


def _sleep_interruptibly(seconds, should_stop):
    """把轮询长睡眠拆成短间隔，取消时快速响应，而不是睡满整个 interval。"""
    if should_stop is None:
        time.sleep(seconds)
        return
    step = 0.1
    end = time.time() + seconds
    while True:
        if should_stop():
            raise ASRCancelled("云端字幕转写已取消")
        remaining = end - time.time()
        if remaining <= 0:
            return
        time.sleep(min(step, remaining))


def _transcribe_doubao(audio_path, conf, audio_public_url=None, should_stop=None):
    api_key = (conf.get("api_key") or "").strip()
    if not api_key:
        raise ASRConfigError(
            "云端字幕转写缺少 API Key。三种处理方式：\n"
            "  1) 在设置页填写云端字幕转写 API Key（DPAPI 加密存储）；\n"
            "  2) 用环境变量 DOUBAO_API_KEY 注入后重试；\n"
            "  3) 将字幕转写引擎改回 local（本地字幕转写）。"
        )

    url = (audio_public_url or conf.get("audio_public_url") or "").strip()
    # 音频来源：URL 优先；无 URL 时读本地文件走 base64 直传（audio.data）
    # 注意：官方文档把 url 写成必填，但接口实测接受 audio.data，无需公网 URL。
    audio_field = None
    if url:
        audio_field = {"url": url}
    else:
        if not os.path.isfile(audio_path):
            raise ASRConfigError(
                "云端字幕转写既无公网 URL，本地音频文件也不存在。\n"
                "  处理方式：\n"
                "  1) 确认音频路径正确；\n"
                "  2) 或在 asr.doubao.audio_public_url 填入公网 URL；\n"
                f"  当前路径：{audio_path}"
            )
        try:
            audio_size = os.path.getsize(audio_path)
        except OSError as e:
            raise ASRConfigError(f"读取音频失败：{e}")
        if audio_size > MAX_INLINE_AUDIO_BYTES:
            raise ASRConfigError(
                f"音频文件过大（{audio_size / 1024 / 1024:.1f}MB），"
                "无公网 URL 时云端字幕转写不再整段 base64 直传；"
                "请配置 asr.doubao.audio_public_url，或改用本地字幕转写")
        try:
            with open(audio_path, "rb") as f:
                audio_b64 = base64.b64encode(f.read()).decode("ascii")
        except Exception as e:
            raise ASRConfigError(f"读取音频失败：{e}")
        audio_field = {"data": audio_b64}

    headers = _doubao_headers(conf)
    payload = {
        "user": {"uid": "video-asr-local"},
        "audio": dict(audio_field, format="wav", rate=16000, bits=16, channel=1),
        "request": {
            "model_name": "bigmodel",
            "enable_speaker_info": bool(conf.get("enable_speaker_info", False)),
            "show_utterances": True,
            "ssd_version": str(conf.get("ssd_version", "300")),
            "enable_itn": bool(conf.get("enable_itn", True)),
            "enable_punc": bool(conf.get("enable_punc", True)),
            "enable_ddc": bool(conf.get("enable_ddc", False)),
        },
    }
    if conf.get("language"):
        payload["request"]["language"] = conf["language"]
    # 术语表与云端字幕转写的配合：豆包 bigmodel 不支持请求内直接传热词，
    # 需在火山引擎控制台建词表后传 ID。boosting=提升识别概率，correct=结果替换（可纠 Cloud Code）。
    if conf.get("boosting_table_id"):
        payload["request"]["boosting_table_id"] = conf["boosting_table_id"]
    if conf.get("boosting_table_name"):
        payload["request"]["boosting_table_name"] = conf["boosting_table_name"]
    if conf.get("correct_table_id"):
        payload["request"]["correct_table_id"] = conf["correct_table_id"]

    if should_stop is not None and should_stop():
        raise ASRCancelled("云端字幕转写已取消")
    t0 = time.time()
    resp_headers, body = _post(SUBMIT_URL, payload, headers)
    code = resp_headers.get("X-Api-Status-Code") or resp_headers.get("x-api-status-code") or ""
    if code and code != OK_CODE and code not in PENDING_CODES:
        raise ASRRequestError(f"云端字幕转写提交失败 [{code}] {resp_headers.get('X-Api-Message', '')} {body[:300]}")

    # 轮询
    interval = max(2, int(conf.get("poll_interval", 5)))
    deadline = time.time() + int(conf.get("timeout_sec", 1800))
    result = None
    while time.time() < deadline:
        _sleep_interruptibly(interval, should_stop)
        if should_stop is not None and should_stop():
            raise ASRCancelled("云端字幕转写已取消")
        try:
            q_headers, q_body = _post(QUERY_URL, {}, headers)
        except ASRHTTPError as e:
            if not e.transient:
                # 401/403 等永久 4xx：配置/权限问题，重试只会拖到超时，立即失败回退本地
                raise
            print(f"  [doubao] 查询重试：{e}", file=sys.stderr)
            continue
        except ASRRequestError as e:
            # 无状态码的请求错误视为网络瞬时故障（读超时、连接重置等）
            print(f"  [doubao] 查询重试：{e}", file=sys.stderr)
            continue
        q_code = q_headers.get("X-Api-Status-Code") or q_headers.get("x-api-status-code") or ""
        if q_code == OK_CODE:
            result = json.loads(q_body) if q_body.strip() else {}
            break
        if q_code in PENDING_CODES or not q_code:
            continue
        raise ASRRequestError(f"云端字幕转写查询失败 [{q_code}] {q_headers.get('X-Api-Message', '')} {q_body[:300]}")

    if result is None:
        raise ASRRequestError(f"云端字幕转写超时（>{conf.get('timeout_sec', 1800)}s）")

    res = result.get("result") or {}
    utterances = res.get("utterances") or []
    segments = []
    for u in utterances:
        add = u.get("additions") or {}
        segments.append({
            "start": round((u.get("start_time", 0) or 0) / 1000, 3),
            "end": round((u.get("end_time", 0) or 0) / 1000, 3),
            "text": (u.get("text") or "").strip(),
            "speaker": add.get("speaker_id") or add.get("speaker"),
        })

    duration = ((result.get("audio_info") or {}).get("duration") or 0) / 1000
    return {
        "backend": "doubao",
        "model": conf.get("resource_id", "volc.seedasr.auc"),
        "language": conf.get("language", "zh-CN"),
        "duration": round(duration, 3),
        "elapsed": round(time.time() - t0, 2),
        "meta": {"ssd_version": str(conf.get("ssd_version")),
                 "audio_source": url or f"base64:{os.path.basename(audio_path)}"},
        "segments": segments,
    }


def transcribe_doubao(audio_path, conf, audio_public_url=None, should_stop=None):
    """云端字幕转写入口：把解析/响应类型等非 ASRError 异常统一收敛为 ASRRequestError，
    让调度层的“云端失败固定回退本地”能真正生效；取消与 KeyboardInterrupt/SystemExit 不拦截。"""
    try:
        return _transcribe_doubao(audio_path, conf, audio_public_url, should_stop=should_stop)
    except ASRCancelled:
        raise
    except ASRError:
        raise
    except Exception as e:
        raise ASRRequestError(f"云端字幕转写异常（{type(e).__name__}）：{e}") from e


# ---------------------------------------------------------------- 调度
def _inject_cloud_key(asr_conf):
    """把环境变量 Key 注入到 doubao 子字典（修复原实现注入到顶层不生效的问题）。"""
    env_key = os.environ.get("DOUBAO_API_KEY")
    doubao = dict(asr_conf.get("doubao") or {})
    if env_key and not (doubao.get("api_key") or "").strip():
        doubao["api_key"] = env_key
    conf = dict(asr_conf)
    conf["doubao"] = doubao
    return conf


def transcribe(audio_path, asr_conf, models_dir, audio_public_url=None, on_segment=None,
               effective_backend=None, should_stop=None, local_context=None):
    """
    统一字幕转写调度。
    - effective_backend: 由上层根据设置解析出的实际后端（local/doubao）；不传则用 asr_conf.backend。
    - should_stop: 可选取消谓词；触发时抛 ASRCancelled 原样上抛，绝不回退/包装。
    - local_context: 可选零参可调用对象，返回上下文管理器；本地字幕转写（含云端失败
      回退）在这层上下文内执行。调度层用它让云端网络提交/轮询不持 CPU 许可，只在
      回退本地时重新取得同一许可；None 表示调用方已持许可或无需许可。
    - step44：云端字幕转写失败固定自动回退本地字幕转写（无开关）；回退结果带
      fallback_from/fallback_reason，由上层落成任务行提示，回退不改变已推送段落的语义。
    """
    asr_conf = _inject_cloud_key(asr_conf)
    backend = (effective_backend or asr_conf.get("backend") or "local").lower()

    @contextmanager
    def _local_permit():
        if local_context is None:
            yield
            return
        with local_context():
            yield

    def _local():
        with _local_permit():
            return transcribe_local(audio_path, asr_conf.get("local") or {}, models_dir,
                                    on_segment=on_segment, should_stop=should_stop)

    def _fallback_to_local(error):
        """云端失败固定回退本地字幕转写；本地失败不在这里处理，避免二次回退。"""
        # step44：固定自动回退，不再读取 allow_fallback 开关
        print(f"  [ASR] {backend} 失败（{str(error)[:120]}），自动回退到本地字幕转写", file=sys.stderr)
        result = _local()
        result["fallback_from"] = backend
        result["fallback_reason"] = str(error)[:300]
        return result

    try:
        if backend == "doubao":
            result = transcribe_doubao(audio_path, asr_conf.get("doubao") or {}, audio_public_url,
                                       should_stop=should_stop)
            # 豆包是批处理接口：结果返回后逐段补发，保持前端体验与本地一致
            if on_segment:
                for i, seg in enumerate(result["segments"]):
                    _emit_segment(on_segment, seg, i, backend)
            return result
        if backend == "local":
            return _local()
        raise ASRConfigError(f"未知的字幕转写引擎：{backend}（可选 local / doubao）")
    except ASRCancelled:
        raise                       # 取消：原样上抛，绝不回退、绝不包装
    except _SegmentCallbackError:
        raise                       # 回调失败=段落缺失：整体失败，绝不回退重转
    except ASRError as e:
        if backend != "local":
            return _fallback_to_local(e)
        raise
    except Exception as e:
        # 兜底：云端任何未预期异常都不能绕过回退，本地则按请求错误上抛
        error = ASRRequestError(f"{backend} 字幕转写异常（{type(e).__name__}）：{e}")
        if backend != "local":
            return _fallback_to_local(error)
        raise error from e
