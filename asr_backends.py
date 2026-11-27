#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
ASR 后端抽象层：本地 faster-whisper / 豆包（火山引擎）录音文件识别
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

BASE = os.path.dirname(os.path.abspath(__file__))
import sysconfig
import threading
import time
import traceback
import uuid
import urllib.error
import urllib.request


class ASRError(Exception):
    pass


class ASRConfigError(ASRError):
    """配置缺失/不可用，需要人工处理后重试"""


class ASRRequestError(ASRError):
    """调用失败（网络、鉴权、服务端错误）"""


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


def transcribe_local(audio_path, conf, models_dir, on_segment=None):
    """on_segment(seg, idx) 在每段产出时立即回调，用于实时推送。"""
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
        for s in seg_iter:
            seg = {"start": round(s.start, 3), "end": round(s.end, 3),
                   "text": s.text.strip()}
            segments.append(seg)
            if on_segment:
                try:
                    on_segment(seg, len(segments) - 1)
                except Exception:
                    # 推送失败不能中断转写本身
                    traceback.print_exc(file=sys.stderr)
    except Exception as e:
        raise ASRRequestError(f"本地转写失败：{e}")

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


def _post(url, payload, headers, timeout=60):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return dict(resp.headers), body
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise ASRRequestError(f"HTTP {e.code}: {body[:400]}")
    except urllib.error.URLError as e:
        raise ASRRequestError(f"网络错误：{e.reason}")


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
    """连通性探测：只提交一段极短音频，验证 Key/资源包可用，不等待转写结果。"""
    if not (conf.get("api_key") or "").strip():
        raise ASRConfigError("未配置豆包 API Key")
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
            f"豆包提交失败 [{code}] {resp_headers.get('X-Api-Message','')} {body[:200]}")
    return True


def transcribe_doubao(audio_path, conf, audio_public_url=None):
    api_key = (conf.get("api_key") or "").strip()
    if not api_key:
        raise ASRConfigError(
            "豆包后端缺少 API Key。三种处理方式：\n"
            "  1) 在 config.json 的 asr.doubao.api_key 填入火山引擎 API Key；\n"
            "  2) 用环境变量 DOUBAO_API_KEY 注入后重试；\n"
            "  3) 将 asr.backend 改回 local。"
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
                "豆包后端既无公网 URL，本地音频文件也不存在。\n"
                "  处理方式：\n"
                "  1) 确认音频路径正确；\n"
                "  2) 或在 asr.doubao.audio_public_url 填入公网 URL；\n"
                f"  当前路径：{audio_path}"
            )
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
            "enable_speaker_info": True,
            "show_utterances": True,
            "ssd_version": str(conf.get("ssd_version", "300")),
            "enable_itn": bool(conf.get("enable_itn", True)),
            "enable_punc": bool(conf.get("enable_punc", True)),
            "enable_ddc": bool(conf.get("enable_ddc", False)),
        },
    }
    if conf.get("language"):
        payload["request"]["language"] = conf["language"]
    # 术语表与云 ASR 的配合：豆包 bigmodel 不支持请求内直接传热词，
    # 需在控制台建词表后传 ID。boosting=提升识别概率，correct=结果替换（可纠 Cloud Code）。
    if conf.get("boosting_table_id"):
        payload["request"]["boosting_table_id"] = conf["boosting_table_id"]
    if conf.get("boosting_table_name"):
        payload["request"]["boosting_table_name"] = conf["boosting_table_name"]
    if conf.get("correct_table_id"):
        payload["request"]["correct_table_id"] = conf["correct_table_id"]

    t0 = time.time()
    resp_headers, body = _post(SUBMIT_URL, payload, headers)
    code = resp_headers.get("X-Api-Status-Code") or resp_headers.get("x-api-status-code") or ""
    if code and code != OK_CODE and code not in PENDING_CODES:
        raise ASRRequestError(f"提交失败 [{code}] {resp_headers.get('X-Api-Message', '')} {body[:300]}")

    # 轮询
    interval = max(2, int(conf.get("poll_interval", 5)))
    deadline = time.time() + int(conf.get("timeout_sec", 1800))
    result = None
    while time.time() < deadline:
        time.sleep(interval)
        try:
            q_headers, q_body = _post(QUERY_URL, {}, headers)
        except ASRRequestError as e:
            print(f"  [doubao] 查询重试：{e}", file=sys.stderr)
            continue
        q_code = q_headers.get("X-Api-Status-Code") or q_headers.get("x-api-status-code") or ""
        if q_code == OK_CODE:
            result = json.loads(q_body) if q_body.strip() else {}
            break
        if q_code in PENDING_CODES or not q_code:
            continue
        raise ASRRequestError(f"查询失败 [{q_code}] {q_headers.get('X-Api-Message', '')} {q_body[:300]}")

    if result is None:
        raise ASRRequestError(f"豆包转写超时（>{conf.get('timeout_sec', 1800)}s）")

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
               effective_backend=None):
    """
    统一 ASR 调度。
    - effective_backend: 由上层根据设置解析出的实际后端（local/doubao）；不传则用 asr_conf.backend。
    - 云 ASR 失败且 allow_fallback 时自动回退本地，回退不改变已推送段落的语义。
    """
    asr_conf = _inject_cloud_key(asr_conf)
    backend = (effective_backend or asr_conf.get("backend") or "local").lower()

    # 云 ASR 被显式禁用时，即使配置指向 doubao 也强制本地
    if backend == "doubao" and asr_conf.get("cloud_enabled") is False:
        print("  [ASR] 云 ASR 已在设置中禁用，改用本地", file=sys.stderr)
        backend = "local"

    def _local():
        return transcribe_local(audio_path, asr_conf.get("local") or {}, models_dir,
                                on_segment=on_segment)

    try:
        if backend == "doubao":
            result = transcribe_doubao(audio_path, asr_conf.get("doubao") or {}, audio_public_url)
            # 豆包是批处理接口：结果返回后逐段补发，保持前端体验与本地一致
            if on_segment:
                for i, seg in enumerate(result["segments"]):
                    try:
                        on_segment(seg, i)
                    except Exception:
                        traceback.print_exc(file=sys.stderr)
            return result
        if backend == "local":
            return _local()
        raise ASRConfigError(f"未知的 ASR 后端：{backend}（可选 local / doubao）")
    except ASRError as e:
        if backend != "local" and asr_conf.get("allow_fallback"):
            print(f"  [ASR] {backend} 失败（{str(e)[:120]}），按配置回退到 local", file=sys.stderr)
            return _local()
        raise
