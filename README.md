# 视频信息提取台

一个跑在本机的视频转写与总结工具。粘一个视频链接（B站 / 抖音 / YouTube）或本地文件，它会自动下载、转成文字、识别画面文字、区分说话人，最后用大模型生成一份结构化总结。所有数据都存在你自己电脑上，不上传转写结果（只有用云转写/大模型总结时，对应内容才会发给相应服务商）。

---

## 一、这是什么 / 不是什么

**是**：单机、零构建、开箱即用的个人工具。一个浏览器页面 + 一个本地服务 + 一个 SQLite 数据库。

**不是**：网站、多用户系统、云服务。没有账号、没有登录、不对外网开放（服务只绑定 `127.0.0.1`）。

技术栈：Python（FastAPI）+ SQLite + 单个 HTML 页面（原生 JS/CSS，无前端构建）。

---

## 二、怎么启动

### 最简单
双击项目根目录的 **`视频信息提取台.lnk`** 或 **`一键启动.bat`**，会自动启动服务并打开浏览器（`http://127.0.0.1:8000`）。

### 命令行
```bash
# 用项目自带虚拟环境启动
.venv\Scripts\python.exe run_server.py
```
然后浏览器打开 `http://127.0.0.1:8000`。

### 首次在新机器上安装
```bash
# 1. 建虚拟环境
python -m venv .venv

# 2. 装依赖（清单已包含全部 38 个包）
.venv\Scripts\pip install -r requirements.lock.txt

# 3. 安装外部命令并确保在 PATH 中：ffmpeg、ffprobe、curl、yt-dlp
# 4. 双击一键启动.bat
```
> 启动脚本会自检 Python 依赖和 ffmpeg/ffprobe/curl，缺什么会直接告诉你。

---

## 三、数据都存在哪

| 内容 | 位置 | 说明 |
|---|---|---|
| 任务、转写、画面文字、实体、总结、设置 | `data/app.db` | SQLite 单文件；密钥用 Windows DPAPI 加密存这里 |
| 每个任务的视频/音频/抽帧图片 | `work/<任务ID>/` | 视频 `source.mp4`、音频 `audio.16k.wav`、封面、frames 等 |
| ASR 模型（1.6G） | `models/` | faster-whisper large-v3-turbo，首次会下载（实测 10 分钟音频约 33–53s） |
| 说话人分离模型 | `models/diarization/` | 两个 onnx 文件 |
| 抖音登录态 | `browser_profile/` | 首次用需扫码登录抖音 |
| 术语表样例 | `terms.example.txt` | 本地 ASR 的热词 |

> **别手动删 `data/app.db`**，那是你所有任务结果。删任务时界面会清理数据库，并尝试同步清理 `work/<任务ID>/`；若磁盘文件被占用，任务仍会删除并提示清理原因。

---

## 四、一个任务是怎么跑完的（帮你定位问题该看哪个文件）

```
你在界面点「导入」
  → main.py                  接住链接、清洗、建任务
  → worker.py                任务排队（单线程，一个个来）
  → pipeline.py              主流水线：
       ├─ 下载视频            （yt-dlp / douyin_grab.py）
       ├─ 抽音频              （ffmpeg）
       ├─ ASR 转写            ← asr_backends.py（本地 faster-whisper 或豆包云）
       ├─ 说话人分离          ← diarize_cli.py（独立子进程，避免卡顿）
       ├─ 画面文字 OCR        ← ocr_frames.py
       ├─ 结果逐段落库        ← db.py
       └─ AI 总结（异步）     ← llm_summary.py（全文优先，超预算才分层）
  → 前端 index.html          通过 SSE 实时接收转写、展示结果
```

**按现象找文件**：

| 现象 | 先看 |
|---|---|
| 链接解析不出来 / 标题不对 | `app/metadata.py` |
| 下载失败 | `app/pipeline.py` 的 download、`douyin_grab.py` |
| 转写不准 / 换引擎不生效 | `asr_backends.py`、`app/asr_config.py` |
| 说话人标签不对 | `app/diarize_cli.py`、`pipeline.py` 的 assign_speakers |
| 画面文字没识别 | `ocr_frames.py` |
| 总结为空/失败 | `app/llm_summary.py`，失败原因存在数据库的 summaries.error |
| 界面不显示 / 按钮没反应 | `web/app.js`、`web/app.css` |

---

## 五、界面怎么用

1. **导入**：顶栏粘链接 → 点「导入」。列表出现任务，转写会实时逐段显示。
2. **看结果**：中间栏三个标签——「转写」「画面文字」「实体」。搜索框按当前标签的范围搜索（选转写就只搜转写）。
3. **AI 总结**：右侧点「生成」，出概要/要点/章节/关键实体。全文能放入单次请求时直接总结；超出承载预算才自动分层，避免过度压缩。
4. **设置**：顶栏右上角齿轮（位置固定）。四卡片分组：总结（服务商/Key/联网检索开关）、转写（引擎二选一：本地 faster-whisper / 豆包云，云失败自动回退本地）、画面识别（OCR 开关）、外观（强调色/深浅）。**设置影响下次新建的任务**；已存在的任务想换引擎，点任务行的「重识」按钮。自动总结为核心功能，任务完成后始终自动执行。
5. **任务操作**：暂停/继续、重试、换引擎重新识别、删除、OCR 开关都在任务行。

> 「重试」是**重新处理**整个视频，不是断点续传。但会先备份已有结果，失败自动恢复，不会丢数据。

---

## 六、常见故障

| 现象 | 原因 / 处理 |
|---|---|
| 启动报缺模块 | 按第二节重装依赖；确认用的是 `.venv` 里的 python |
| 启动脚本提醒缺 ffmpeg/curl | 安装并加入系统 PATH |
| 抖音下不下来 / 提示截获失败 | `browser_profile/` 登录态失效，删掉后重新扫码登录 |
| 转写慢 | 默认 `large-v3-turbo`，10 分钟音频约 33–53s；CPU 上会慢很多，有 NVIDIA 显卡会自动用 CUDA |
| 总结失败显示"未知错误" | 看右侧总结面板的失败原因；多半是 API Key 没填或额度问题 |
| 提示 `Model does not exist` | 设置里的模型名与当前 API 服务商不匹配；换成该服务商提供的模型 ID，再用「测试连接」确认 |
| 换豆包后没生效 | 设置里改的是"下次任务"；当前任务点「重识」并重选引擎 |
| 视频点开是黑的 | 任务未下载完时会显示准备中占位，就绪后自动播放；若一直黑屏再检查下载状态 |
| 每段开头 `S0`/`S1` | 说话人编号，S0 是第一个说话人，不是时间戳 |

---

## 七、配置说明（三层模型，改之前先看这里）

配置分三层，优先级从低到高：

1. **`config.json` = 技术默认值**。模型路径、设备、OCR 采样参数等。普通用户不用改；改了影响所有新任务的默认值。
2. **设置面板 = 用户设置**。转写引擎、API Key、OCR 开关、云 ASR 词表 ID 等，存在数据库里、密钥加密。**保存后影响下次新建的任务**，不追溯已存在的任务。
3. **任务级覆盖 = 本次这一条**。对某个任务点「重识」时选的引擎、任务行的 OCR 开关，只作用于这一条视频，不动全局。

优先级：**任务级覆盖 > 用户设置 > config.json 默认值**。

> 举例：全局设的是本地转写，你对某条视频点「重识」选了豆包，那么只有这一条用豆包；下次新建任务还是本地。
> 想让某条已完成的视频用新设置重跑，点任务行的「重识」，而不是改设置后等它生效。

`config.example.json` 是模板，新机器可参考它。

---

## 八、开发须知

- 代码在 `app/`（后端）和 `web/`（前端：`index.html` + `app.css` + `app.js`，原生加载、无构建）。
- `step47_纯本地延迟优化_瓶颈定位与分阶段方案.md` 是最新决策（方案评审稿，待实施：纯本地优先，P0 延迟埋点→P1 并行+帧数收敛→P2 引擎级优化；云端/视觉大模型为备选预案，冻结至「本地优化后 10 分钟视频仍 >120s」触发线）；
- `step46_画面通道最终决策_三方案对比与单通道选择.md`（备选预案：常规链路仅保留 VLM 单通道、本地 OCR 降为断网/无 Key 兜底、云端 OCR 不进链路）；`step45`（OCR+VLM 互补）方案结论**已作废**，其中并行与帧数收敛结论保留；`step44_设置页重构方案_开关精简与信息分组.md`（设置页重构，已于 2026-11-28 实施）；`step43_系统精简方案_完整准确与1分钟目标.md` 是主线方向档案。step16–42 历史决策档案已于 2026-11-28 清理删除，需要时用 `git log --diff-filter=D --name-only` 定位并从 git 历史恢复。
- 服务只绑定 `127.0.0.1`，不要改成 `0.0.0.0`（没有鉴权，暴露到局域网有风险）。
- 每次改代码前先确认服务已停；改完重启服务才生效（前端静态文件例外，刷新浏览器即可）。

### 离线回归（零费用、不联网、不碰生产数据）

```bash
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

61 项测试统一使用隔离的临时 SQLite 和临时 `work/` 目录，覆盖重试二次失败回滚、成功提交、正常删除及磁盘清理异常、总结缓存/失败保留/并发锁/分片覆盖/降级边界、模型参数兼容，以及 VLM 纠错判定、v3 提示词约束、官方单价表与成本核算（含分模态计价）、独立 holdout 样本自包含性（断言不读生产库）、云端 OCR 评估的严格判定回归、总结质量 A/B 的人工基线与控制变量校验、延迟探针的音频裁切与离线自检、处理时长字段（started_at/finished_at）的旧库自动补列迁移、step44 设置重构（废止键迁移清除、云转写固定自动回退、自动总结无条件触发）。

### 总结质量验收（生产库只读副本）

```bash
# 不联网、零费用：验证全文优先与首中尾原文覆盖
.venv\Scripts\python.exe tests\summary_quality_acceptance.py --offline <任务ID>

# 调用真实大模型，会产生少量费用：验证生成内容、缓存与覆盖范围
.venv\Scripts\python.exe tests\summary_quality_acceptance.py <任务ID>
```

两种模式都先对 `data/app.db` 做一致性副本，所有写入只落在副本，并在报告中记录生产总结前后的哈希以证明未改动。真实模式的报告含模型调用次数、耗时、缓存命中、首中尾覆盖与完整生成结果。

### VLM 画面纠错实验（独立脚本，未接入流水线）

```bash
# 零费用自检：只校验样本与帧映射
.venv\Scripts\python.exe tests\vlm_correction_experiment.py --offline

# 真实小样本实验，会产生少量费用；只读生产库，只产出纠错建议
.venv\Scripts\python.exe tests\vlm_correction_experiment.py --prompt-variant v2

# 用统一判定逻辑重算已有报告，不重复调用模型
.venv\Scripts\python.exe tests\vlm_correction_experiment.py --reanalyze <报告路径>
```

样本与人工标注基线在 `tests/vlm_correction_samples.json`（首轮结论见已归档的 step36，可查 git 历史）。

### 多模型效果 / 延迟 / 成本对比（V-3）

```bash
# 零费用自检，不需要 Key
.venv\Scripts\python.exe tests\vlm_model_benchmark.py --offline
.venv\Scripts\python.exe tests\vlm_model_benchmark.py --offline --samples tests\vlm_correction_holdout.json --models qwen3.8-omni-flash

# 需通过环境变量提供 Key，切勿写进文件；会产生少量费用
set QWEN_API_KEY=<你的Key>
.venv\Scripts\python.exe tests\vlm_model_benchmark.py --phase quality --prompt-variant v2
.venv\Scripts\python.exe tests\vlm_model_benchmark.py --phase quality --samples tests\vlm_correction_holdout.json --models qwen3.8-omni-flash --prompt-variant v2 --thinking off
.venv\Scripts\python.exe tests\vlm_model_benchmark.py --phase latency --samples tests\vlm_correction_holdout.json --models qwen3.8-omni-flash --latency-models qwen3.8-omni-flash --latency-frames 50 --prompt-variant v3 --thinking off
```

`tests/vlm_correction_holdout.json` 是**完全自包含**的独立验证集：13 条全新样本、13 张原实验未用过的帧、来自重新识别后的新转写，ASR 上下文内嵌，实验不读生产库。单价表 `tests/vlm_model_prices.json` 取自[阿里云百炼官方《模型调用价格》](https://help.aliyun.com/zh/model-studio/model-pricing)（2026-11-27 核验，中国内地公开原价），成本按 `usage` 实测 token 估算，**不是账单实测值**。API Key 只从 `QWEN_API_KEY` / `DASHSCOPE_API_KEY` 环境变量读取，不写入文件与报告。

**当前状态（step43 落地中）**：核心目标只有两个——① 完整准确总结全部内容；② 10 分钟视频 ≤2 分钟、力争 ≤1 分钟。**ASR 已于 2026-11-28 切换为 `large-v3-turbo`（beam=5 + `terms.txt` 热词表），完整 481s 音频实测 42.8s（含模型加载，RTF 0.089），10 分钟外推约 33–53s，较原 large-v3 的 305.6s 提速约 6 倍**；专名错法与原模型同级（`Claude→Cloud`、`Matt→MAD`，热词偏置无法完全纠正），无质量回归。面板新增处理时长显示（列表卡片与任务详情横幅：进行中每秒跳动、完成/失败显示总耗时，字段 `started_at`/`finished_at` 由状态流转写入，旧库启动时自动补列）。精简后的 4 步主链路（抽音频+少量帧 → ASR → 一次性全量总结 → 落库展示）与后续优化方向（并行 DAG、删分离/联网/120 帧 OCR、缩短总结输出）见 step43。1 分钟硬目标仍需云端 `filetrans` 或并行重构；SenseVoice / Qwen3-ASR 因无原生时间戳或部署过重不采用。

### 部署形态与延迟预算（历史评估，方案已精简）

```bash
.venv\Scripts\python.exe tests\pipeline_latency_probe.py --offline                 # 零费用
.venv\Scripts\python.exe tests\pipeline_latency_probe.py --seconds 60 --beams 5,1 # 实测 ASR 实时率
```

本机 RTX 5060 Laptop 8GB 实测：large-v3 FP16/beam5 **RTF 0.509 → 10 分钟转写 305.6s**，是最大瓶颈（beam=1 也要 195.2s）。**2 分钟硬指标**：纯本地需换 `large-v3-turbo`/INT8 + 关闭说话人分离 + 帧数降到 12 + 本地 4B 总结才勉强可达；纯云端串行约 90–160s 可达、并行约 30–45s。**30 秒目标**：纯本地在可接受质量下不可达；纯云端需并行 DAG + 只传压缩音频与关键帧 + 帧调用并发 + 短输出总结，当前单 worker 严格串行架构下不可达。**注意：2×2 端口矩阵与完全云端架构已被 step43 删除，本节只保留实测耗时数据；当前目标口径为「≤2 分钟、力争 ≤1 分钟」（部署形态评估档案 step42 已归档到 git 历史）。**

### 总结质量 A/B（历史评估，数据保留）

```bash
.venv\Scripts\python.exe tests\summary_channel_ab.py --offline       # 零费用
set QWEN_API_KEY=<你的Key>
.venv\Scripts\python.exe tests\summary_channel_ab.py                  # 少量费用
```

同一视频取 12 张关键帧，对比「仅 ASR / ASR+本地 OCR / ASR+VLM 画面理解」三种输入生成的总结，用 15 个人工审定信息点评分。报告 `tmp/summary_channel_ab_20261128_013917.json`。**验收红线**：若 VLM 通道覆盖率不能超过 OCR 通道（0.600），结论不成立，应回到仅 ASR，而不是重新引入 OCR（评估档案 step41 已归档到 git 历史）。

### 云端 OCR 与互补纠错评估（历史评估资产，方案已作废）

```bash
.venv\Scripts\python.exe tests\cloud_ocr_benchmark.py --offline       # 零费用
set QWEN_API_KEY=<你的Key>
.venv\Scripts\python.exe tests\cloud_ocr_benchmark.py --phase all      # 少量费用
.venv\Scripts\python.exe tests\cloud_ocr_benchmark.py --reanalyze <报告路径>
```

实测结论：`qwen3.5-ocr` 27/27 关键专名命中、P50 0.951s、约 0.00065 元/帧，优于本地 RapidOCR；`qwen-vl-ocr` 只返回坐标框、0/11 帧产出文字，不可用作文字识别。ASR+OCR 文本互补纠错准确率 80%、**误纠率 12.5% 未达标**，因此不默认改写转写、不默认喂给总结（评估档案 step40 已归档到 git 历史）。

---

## 九、已知限制

- 删除任务会先删数据库，再尽力清理 `work/<任务ID>/`；若文件被占用或权限不足，任务删除仍成功，界面会提示磁盘清理原因，残留目录需后续处理。
- 单线程队列：一次只处理一个任务，多个任务按顺序排队。
- 云 ASR 是批处理，实时逐段显示降级为"结果返回后一次性灌入"。
- SSE 连接每 5 分钟重连一次（功能正常，只是日志有噪音）。
- 早期测试可能留下少量无主 `summaries` 记录（`data/app.db` 内），不影响界面与功能；当前删除逻辑已覆盖该表。历史残留需单独确认后再清理。
- 按单通道方向（原 step41，已归档 git 历史），**视觉大模型尚未接入总结主流程**：当前生产仍用 RapidOCR 提供画面文字。计划改为关键帧 VLM 画面理解；纯本地模式在硬件/延迟不满足时降级为低算力 OCR。VLM 需 Key/网络、输出非确定；A/B 显示提升幅度有限（覆盖率 +0.134），且 ASR 专名错字（`CloudCoat`、`Matt Poock`）仍会进入总结。
- **当前流水线是严格串行**：`pipeline.process` 先 ASR（本机 10 分钟约 305.6s）→ 说话人分离（约 77s）→ OCR（120 帧）→ 总结，10 分钟视频现状约 10 分钟以上，远未达到 2 分钟目标。达标需要并行 DAG、换 ASR 模型、关闭/异步化分离、减少抽帧与缩短总结输出（详见 step43）。
