# -*- coding: utf-8 -*-
"""说话人分离独立进程（步骤3：根治 GIL 冻结）。

由 app/pipeline.py 以 subprocess 调用，读 wav + 模型路径，
把分离结果写入指定 JSON 文件后退出。放在独立进程的好处：
  - sherpa-onnx 的 sd.process() 是持 GIL 的 C++ 长调用，
    在主进程会把 uvicorn 事件循环冻住（视频流/API 全部卡住）；
  - 子进程有自己的 GIL，主进程等待时不阻塞，
    分离阶段服务照常响应，视频播放不卡。

用法：
  python diarize_cli.py <wav路径> <segmentation.onnx> <embedding.onnx> <threshold> <输出.json>

输出 JSON 格式：
  [{"start": 0.0, "end": 1.2, "speaker": "0"}, ...]
"""
import json
import os
import sys
import wave

import numpy as np


def main(argv):
    if len(argv) != 6:
        print("usage: diarize_cli.py <wav> <seg_model> <emb_model> <threshold> <out.json>",
              file=sys.stderr)
        return 2
    wav_path, seg_model, emb_model, thr, out_path = argv[1:6]

    import sherpa_onnx as so
    cfg = so.OfflineSpeakerDiarizationConfig(
        segmentation=so.OfflineSpeakerSegmentationModelConfig(
            pyannote=so.OfflineSpeakerSegmentationPyannoteModelConfig(model=seg_model)),
        embedding=so.SpeakerEmbeddingExtractorConfig(model=emb_model),
        clustering=so.FastClusteringConfig(num_clusters=-1, threshold=float(thr)),
        min_duration_on=0.3, min_duration_off=0.5)
    sd = so.OfflineSpeakerDiarization(cfg)

    with wave.open(wav_path) as w:
        sr = w.getframerate()
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    if sr != sd.sample_rate:
        raise RuntimeError(f"采样率不匹配：{sr} vs {sd.sample_rate}")

    res = sd.process(data).sort_by_start_time()
    out = [{"start": r.start, "end": r.end, "speaker": str(r.speaker)} for r in res]

    # 原子写入：先写临时文件再 rename，避免主进程读到半截 JSON
    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    os.replace(tmp, out_path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
