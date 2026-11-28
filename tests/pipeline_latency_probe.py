# -*- coding: utf-8 -*-
"""流水线延迟探针：实测本地 ASR 的实时率（RTF），用于 10 分钟视频的耗时预算。

只读音频、不写生产库、不接触网络。复用生产 asr_backends 的 CUDA DLL 初始化。
用法：
  .venv\\Scripts\\python.exe tests\\pipeline_latency_probe.py --offline
  .venv\\Scripts\\python.exe tests\\pipeline_latency_probe.py --seconds 60 --beams 5,1
报告：tmp/pipeline_latency_probe_<时间>.json
"""
import argparse
import json
import os
import sys
import time
import wave

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HOME", os.path.join(BASE, "models"))
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

DEFAULT_AUDIO = os.path.join(BASE, "work", "470a634b1f08", "audio.16k.wav")
MODELS = os.path.join(BASE, "models")
TMP_DIR = os.path.join(BASE, "tmp")


def cut_audio(src, dst, seconds):
    with wave.open(src, "rb") as reader:
        params = reader.getparams()
        frames = reader.readframes(params.framerate * seconds)
        actual = len(frames) / (params.framerate * params.sampwidth * params.nchannels)
    with wave.open(dst, "wb") as writer:
        writer.setparams(params)
        writer.writeframes(frames)
    return actual


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--audio", default=DEFAULT_AUDIO)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--beams", default="5,1")
    parser.add_argument("--model", default="", help="覆盖 config.json 里的 ASR 模型 ID")
    parser.add_argument("--offline", action="store_true", help="只校验素材，不加载模型")
    args = parser.parse_args()

    ok = os.path.isfile(args.audio)
    print(json.dumps({"offline_check": {"audio": args.audio, "exists": ok,
                                        "seconds": args.seconds, "network_calls": 0}},
                     ensure_ascii=False), flush=True)
    if not ok:
        raise SystemExit(1)
    if args.offline:
        print("离线自检通过：未加载模型", flush=True)
        return

    os.makedirs(TMP_DIR, exist_ok=True)
    clip = os.path.join(TMP_DIR, "latency_probe_clip.wav")
    duration = cut_audio(args.audio, clip, args.seconds)

    import asr_backends
    with open(os.path.join(BASE, "config.json"), "r", encoding="utf-8") as file:
        conf = json.load(file)["asr"]["local"]
    if args.model:
        conf["model"] = args.model

    results = []
    for beam in [int(x) for x in args.beams.split(",") if x.strip()]:
        started = time.perf_counter()
        res = asr_backends.transcribe_local(clip, dict(conf, beam_size=beam), MODELS)
        elapsed = time.perf_counter() - started
        rtf = elapsed / duration
        row = {"beam_size": beam, "elapsed_s": round(elapsed, 2),
               "internal_elapsed_s": res["elapsed"], "segments": len(res["segments"]),
               "audio_seconds": round(duration, 2), "rtf": round(rtf, 4),
               "est_10min_s": round(rtf * 600, 1), "device": res["meta"]["device"],
               "compute_type": res["meta"]["compute_type"]}
        results.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)

    output = os.path.join(TMP_DIR, "pipeline_latency_probe_" + time.strftime("%Y%m%d_%H%M%S") + ".json")
    with open(output, "w", encoding="utf-8") as file:
        json.dump({"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "model": conf.get("model"), "results": results}, file,
                  ensure_ascii=False, indent=2)
    print(f"报告：{output}", flush=True)


if __name__ == "__main__":
    main()
