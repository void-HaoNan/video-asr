# -*- coding: utf-8 -*-
import base64
import json
import os
import tempfile
import urllib.request

import http_redirect


PROMPT = """你是视频画面证据提取器。输入图片按给定帧名排列。
只描述图片中清楚可见且对理解视频有价值的文字、图表关系、界面操作、物体或动作。
不得根据常识补充不可见事实，不得识别人物真实身份。
只输出严格 JSON：{"observations":[{"frame":"输入帧名","text":"画面语义","verbatim":"画面原文，没有则为空"}]}。
没有可靠信息时返回空数组。frame 必须原样使用输入帧名。"""

DEFAULT_MODEL = "qwen3.8-omni-flash"
DEFAULT_MAX_TOKENS = 1200
DEFAULT_MAX_FRAMES = 24
DEFAULT_MAX_BATCHES = 4
MAX_TOKENS_LIMIT = 4096
MAX_FRAMES_LIMIT = 48
MAX_BATCHES_LIMIT = 8


class VisionConfigError(RuntimeError):
    """画面语义配置缺失：不发起请求，也不重试。"""


def _bounded_int(conf, key, default, low, high):
    try:
        value = int(conf.get(key, default))
    except (TypeError, ValueError):
        value = default
    return max(low, min(value, high))


def _api_base(conf):
    return (conf.get("api_base") or "").strip().rstrip("/")


def _api_key(conf):
    return conf.get("api_key") or os.environ.get("VISION_API_KEY", "")


def _config_error(conf):
    if not _api_base(conf):
        return ("未配置画面语义模型 API 地址和密钥，已跳过画面语义转写"
                if not _api_key(conf) else "未配置画面语义模型 API 地址，已跳过画面语义转写")
    if not _api_key(conf):
        return "未配置画面语义模型 API 密钥，已跳过画面语义转写"
    return None


def _budget_frames(frames, limit):
    """按预算均匀保留帧，且首尾帧一定保留。"""
    if limit <= 0 or len(frames) <= limit:
        return list(frames)
    if limit == 1:
        return [frames[0]]
    step = (len(frames) - 1) / (limit - 1)
    return [frames[int(round(index * step))] for index in range(limit)]


def test_connection(conf):
    error = _config_error(conf)
    if error:
        raise VisionConfigError(error)
    from PIL import Image
    with tempfile.TemporaryDirectory(prefix="video-asr-vision-test-") as temp:
        path = os.path.join(temp, "test.jpg")
        Image.new("RGB", (32, 32), "white").save(path, "JPEG")
        reply = _post(conf, [(1, 0.0, path)])
    values = _observations(reply)
    model = (conf.get("model") or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    return f"结构校验通过：observations {len(values)} 条", model


def _post(conf, frames):
    error = _config_error(conf)
    if error:
        raise VisionConfigError(error)
    base = _api_base(conf)
    key = _api_key(conf)
    model = (conf.get("model") or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    content = [{"type": "text", "text": PROMPT}]
    for _, _, path in frames:
        with open(path, "rb") as file:
            encoded = base64.b64encode(file.read()).decode("ascii")
        content.append({"type": "text", "text": f"帧名：{os.path.basename(path)}"})
        content.append({"type": "image_url", "image_url": {
            "url": f"data:image/jpeg;base64,{encoded}"}})
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "response_format": {"type": "json_object"},
        "temperature": 0.1,
        "max_tokens": _bounded_int(
            conf, "max_tokens", DEFAULT_MAX_TOKENS, 128, MAX_TOKENS_LIMIT),
    }
    if model.lower() == "qwen3.8-omni-flash":
        payload["reasoning_effort"] = "none"
    req = urllib.request.Request(
        base + ("" if base.endswith("/chat/completions") else "/chat/completions"),
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    # 密钥只随同源请求发送；跨主机/端口/协议降级由 http_redirect 拒绝。
    req.add_unredirected_header("Authorization", f"Bearer {key}")
    with http_redirect.open_same_origin(
            req, timeout=float(conf.get("timeout_sec", 120))) as response:
        data = json.load(response)
    return data["choices"][0]["message"]["content"]


def _observations(content):
    if not isinstance(content, str):
        raise ValueError("画面语义模型返回内容不是字符串")
    text = content.strip()
    if text.startswith("```"):
        text = text.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    data = json.loads(text)
    values = data.get("observations") if isinstance(data, dict) else None
    if not isinstance(values, list):
        raise ValueError("画面语义模型缺少 observations 数组")
    return values


def run_vision(sampled, conf, should_stop=None):
    frames, interval, duration = sampled
    result = {"status": "ok", "blocks": [], "error": None,
              "frames": 0, "duration": duration}
    if not frames:
        result["status"] = "skipped"
        return result
    error = _config_error(conf)
    if error:
        result.update(status="skipped", error=error)
        return result
    batch_size = _bounded_int(conf, "batch_size", 6, 1, 12)
    retries = _bounded_int(conf, "max_retries", 1, 0, 2)
    max_frames = _bounded_int(conf, "max_frames", DEFAULT_MAX_FRAMES, 1, MAX_FRAMES_LIMIT)
    max_batches = _bounded_int(conf, "max_batches", DEFAULT_MAX_BATCHES, 1, MAX_BATCHES_LIMIT)
    frames = _budget_frames(frames, min(max_frames, max_batches * batch_size))
    result["frames"] = len(frames)
    by_name = {os.path.basename(path): (ts, path) for _, ts, path in frames}
    ordered_names = [os.path.basename(path) for _, _, path in frames]
    failed = 0
    errors = []
    model = (conf.get("model") or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    for offset in range(0, len(frames), batch_size):
        batch = frames[offset:offset + batch_size]
        batch_names = {os.path.basename(path) for _, _, path in batch}
        values = None
        for _ in range(retries + 1):
            if should_stop and should_stop():
                result.update(status="cancelled", blocks=[], error=None)
                return result
            try:
                values = _observations(_post(conf, batch))
                break
            except VisionConfigError as exc:
                result["blocks"].sort(key=lambda block: block["start"])
                result.update(status="skipped", error=str(exc)[:300])
                return result
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}"[:300])
        if values is None:
            failed += 1
            continue
        for value in values:
            if not isinstance(value, dict):
                continue
            name = os.path.basename(str(value.get("frame") or ""))
            text = str(value.get("text") or "").strip()
            if name not in batch_names or not text:
                continue
            ts = by_name[name][0]
            pos = ordered_names.index(name)
            end = frames[pos + 1][1] if pos + 1 < len(frames) else ts + interval
            result["blocks"].append({
                "start": ts, "end": end, "text": text[:1000],
                "verbatim": str(value.get("verbatim") or "")[:1000],
                "frame": name, "model": model,
            })
    result["blocks"].sort(key=lambda block: block["start"])
    if failed:
        result["status"] = "partial" if result["blocks"] else "failed"
        result["error"] = errors[-1] if errors else "画面语义模型批次失败"
    return result
