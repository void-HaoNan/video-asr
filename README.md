# 视频信息提取台 — 系统说明（唯一权威文档）

> 本文档是整个系统的**唯一权威说明**，写于 2026-11-28 全量清理之后。历史实验记录已全部删除，本文只描述**当前真实存在的代码与行为**。下一个会话请以本文为唯一上下文起点，不要假设任何未在本文出现的历史。

---

## 一、系统定位与功能

一个**纯本地优先**的视频内容提取与 AI 总结工具（Windows 单机，FastAPI + 原生 JS，无构建步骤）：

1. **导入视频**：粘贴哔哩哔哩/抖音/YouTube 链接或本地文件路径，下载并提取音频；
2. **语音转写（ASR）**：本地 faster-whisper（默认）或豆包云 ASR，逐段实时上屏，输出带时间戳的段落；
3. **画面文字识别（OCR）**：RapidOCR 抽帧识别画面文字，任务级/全局开关；
4. **说话人分离**：默认关闭；仅当 `config.json.diarization.enabled=true` 时由 sherpa-onnx 子进程执行，结果只用于界面说话人标签（总结不消费）；
5. **实体抽取**：规则提取链接、英文术语、方法关键词；
6. **AI 总结**：转写全文 + 画面文字 + 实体 + 联网检索资料 → 结构化中文纪要（概述/要点/章节/实体/来源），任务完成后自动触发；
7. **检索与回放**：全文搜索、字幕与画面对照时间轴回放。

---

## 二、运行方式

```bash
# 双击 一键启动.bat（推荐，含环境自检），或：
.venv\Scripts\python.exe run_server.py   # http://127.0.0.1:8000
```

- 首次运行会自动创建 `data/app.db` 与 `models/` 下按需下载的模型；
- 服务只绑定 `127.0.0.1`，**无鉴权，不得改为 0.0.0.0**；Host 仅允许 `127.0.0.1/localhost`，写请求拒绝非本机 Origin 与 `Sec-Fetch-Site: cross-site`，无 Origin 的本机 CLI 仍可用；
- 本地导入仅接受明确的音视频扩展名；`/stream` 只返回 `work/<vid>` 内产物或 local 任务 source 授权的同一媒体文件，`/cover` 只返回 `work/<vid>` 内封面；设置按键校验类型/长度，`api_base` 仅允许 HTTPS 或本机 HTTP；
- 密钥使用 Windows DPAPI；不可用或加密失败时拒绝保存，绝不退回明文，短密钥只显示 `***`；
- 前端为静态文件，改完刷新浏览器即可；改 Python 代码需重启服务。

---

## 三、架构与数据流

单进程 FastAPI + 后台单 worker 队列，**当前为严格串行流水线**：

```
POST /api/videos → worker 队列（一次一个任务，同一 vid 去重）
→ pipeline.process（app/pipeline.py，严格按序）：
   下载(ffmpeg/yt-dlp/抖音浏览器截获) → 探时长(>2h 进 awaiting_confirm 等确认)
   → 抽音频(ffmpeg 16kHz wav) → ASR（段级增量落库+SSE 推送，可暂停点）
   → 说话人分离(默认关闭；开启时子进程执行，失败降级跳过) → OCR(RapidOCR)
   → 实体抽取(规则) → status=done
   → 后台线程：LLM 总结（无条件自动触发）→ SSE 通知前端
```

- **队列协议**：`worker.submit` 对同一 vid 在队列中去重，重复提交不会重复执行；worker 取出任务时只执行 `pending/downloading/processing`，`done/failed/interrupted/awaiting_confirm/paused` 一律跳过；`pipeline.process` 入口有同样的状态守卫；
- **暂停/继续**：`app/control.py` 协作式检查点（`_checkpoint` + ASR 段回调）。暂停用 `db.transition` 原子迁移到 `paused`，只允许在仍可运行时命中，不会覆盖 worker 已写入的 `done/failed`；`db.update` 的普通状态写（含 `pending/downloading/processing/done/failed/awaiting_confirm`）在数据库当前为 `paused` 时一律不覆盖，只有 `control.resume` 的条件 `transition` 才能解除 paused（内部 `_force_status` 逃生口仅用于重跑准备失败恢复原状态）。已进入 pipeline 的任务在下一次检查点抛 `_Paused` 让出唯一 worker（不阻塞后续任务），pipeline 最终 `done` 写入前也做一次 `_checkpoint`，避免 done 覆盖刚落入的 paused。resume 只在 `paused` 命中后才写回运行态，并复用已有下载产物与音频；**resume 可能原地继续，也可能从头重跑**：若暂停尚未让出（worker 还没到检查点）就 resume，则当前这一轮继续跑完；若已让出，则重新入队从头重跑（下载/抽音频等已有产物会复用）。删除任务仍在检查点以 `_Canceled` 正常取消。下载、抖音抓取、抽音频通过 `pipeline.run` 的 Popen 轮询接入检查点，暂停/删除会终止进程（抖音用 `taskkill /T` 清进程树）；ASR 通过 `should_stop` 在段间/云轮询中停止并抛 `ASRCancelled`，不回退；OCR 抽帧有超时与轮询取消、逐帧取消返回 `cancelled`，随后由 `_checkpoint` 转成正确的暂停/删除，不写半成品；
- **worker 自愈**：任务异常时「回滚 staging / 标 failed / 发布失败事件」三步互相隔离，任一步再次失败都只记录日志，worker 线程不退出；`worker.start()` 检测到线程已死会重新拉起，且 `worker.submit` 入队前也会调用 `start()`，保证死线程恢复后任务真正可达；
- **事件序号**：`events.clear` 只释放缓冲、不再重置 seq；同一视频 seq 单调递增，SSE 带 `after=<旧游标>` 重连不会漏事件；
- **结果安全**：写入走 staging——`result_backups` 表先备份旧结果，失败回滚，成功提交（`db.py` 的 `clear_results/backup_results/commit_staging/rollback_staging`）；
- **重识**：任务级引擎覆盖（`videos.asr_backend_override`），复用已下载视频，不污染全局设置；
- **API 状态迁移原子性**：`continue/reprocess` 的「状态检查 + 切换」用单条条件 UPDATE（`db.transition`）完成，并发重复请求只有 1 个能命中并入队，其余返回 409；`force` 重建对运行中/暂停任务直接 409，`db.rebuild_video` 内部同样按状态条件更新，绝不改写正在执行的任务；
- **新一轮事件缓冲**：`continue/reprocess/force 重建` 在入队前调用 `events.clear` 释放上一轮 SSE 缓冲，seq 不回退（重连游标仍单调）；`reprocess` 清空后只发布新一轮的 processing 状态；删除任务用 `events.forget` 连同 `_recent` 与 `_seq` 一并清空；
- **总结缓存与强制重生成**：`POST /api/videos/{vid}/summarize?force=1` 无条件绕过缓存；缓存命中要求 `status=done`、有 overview、无 error，且 `scoring.segments_total` 等于当前段数（缺失或带旧 error 都重新生成）；强制重生成失败时保留旧成功结果，只把 error 落库并返回 500；
- **后台总结三态**：任务完成后后台线程广播 `summary` 事件，终态为 `done/failed/skipped`；手动总结占用锁时 `llm_summary.summarize_async` 返回 `{"status":"skipped","error":""}`，广播 `skipped` 而不是假报 `failed`；真实失败但 DB 仍保留上次成功总结（`done`+`overview`，仅 error 被覆盖）时，广播 `done`+`error` 而非与 `GET /summary` 矛盾的 `failed`。

### 已固化的行为（无开关，勿再引入）

| 行为 | 说明 |
|---|---|
| ASR 引擎二选一 | 设置里选「本地 faster-whisper」（默认，`large-v3-turbo` + `terms.txt` 热词，10min 音频实测 33–53s）或「豆包云」（批处理轮询，无进度反馈） |
| 云转写失败固定自动回退本地 | 结果带 `fallback_from/reason`，任务行显示提示；本地失败则任务失败 |
| 自动总结无条件触发 | 任务完成后必触发后台总结，没有开关 |
| 联网检索预算 | 总结时最多 4 条来源、全局墙钟 15s、单查询超时 8s |
| 处理时长显示 | `videos.started_at/finished_at` 由状态流转写入，列表/详情显示（进行中每秒跳动） |
| 设置页四卡片 | 总结/转写/画面识别/外观；进阶词表 ID 在折叠区；废止开关已物理移除 |
| 队列去重与状态守卫 | 同一 vid 队列中只保留一份；worker 与 `pipeline.process` 入口都只接受 `pending/downloading/processing` |
| 暂停让出 worker | 检查点抛 `_Paused` 释放单 worker；暂停用 `db.transition` 原子写 `paused`；`db.update` 任何普通状态写在 `paused` 时都不覆盖，最终 done 前也有 `_checkpoint`；resume 仅在 `paused` 命中后生效，可能原地继续或从头重跑、复用下载产物；暂停不阻塞后续任务 |
| 失败清理三步隔离 | 回滚 / 标 failed / 发事件任一失败都不终止 worker；`start()` 可恢复死线程，`submit` 入队前自愈启动 |
| ASR 回调失败即转写失败 | 段回调（落库/SSE）异常由 `_emit_segment` 包装为 `ASRError`：中止转写、保留异常链，云侧也不回退本地；`_post` 的读超时/响应类型异常统一收敛为 `ASRRequestError` |
| API 状态迁移原子性 | `continue/reprocess` 用条件 UPDATE 抢占，重复请求仅 1 个入队，其余 409；`force` 重建对运行中/暂停任务 409 |
| 总结 force 与三态 | 后台总结广播 `done/failed/skipped`；`summarize?force=1` 必重生成；缓存要求无 error 且段数一致；失败保留旧成功结果 |

---

## 四、文件清单与影响面（核心）

### 后端 `app/`

| 文件 | 作用 | 影响面 |
|---|---|---|
| `main.py` | 全部 HTTP API、启动迁移与恢复、SSE；TrustedHost/本机 Origin 防护、媒体导入与 stream/cover 路径校验、设置类型与 api_base 校验；原子状态迁移、总结 force/缓存 | 所有接口契约与安全边界；改路由/响应字段必须同步 `web/app.js` |
| `pipeline.py` | 串行流水线主体；Popen 子进程超时/检查点取消、抖音进程树清理、ASR/OCR/分离暂停与删除接入；最终 done 前检查点、单次 done、自动总结三态 | 任务全生命周期；`_Paused/_Canceled/ASRCancelled` 契约被 worker/ASR 消费 |
| `db.py` | SQLite 单文件库：7 张表 schema、`init()` 旧库自动迁移（补列/清废止设置键）、staging 备份回滚、设置读写（密钥 DPAPI 加密）、RETIRED_SETTING_KEYS；`update`/`transition` 条件状态写、`rebuild_video` 状态守卫、`RUNNABLE_STATUSES`/`BUSY_STATUSES` | **数据契约中心**：改表结构必须走 init() 迁移，绝不重建表 |
| `asr_config.py` | 三层配置合并：任务级覆盖 > 数据库设置 > config.json（仅覆盖用户显式保存过的键） | ASR 行为；`_SETTING_MAP` 增删键须同步 db 设置与前端 |
| `worker.py` | 单线程任务队列：vid 去重、入口状态守卫、异常清理三步隔离、`start()` 死线程恢复、`submit` 入队前自愈启动线程；`resume` 成功后无条件重新入队（去重兜底），`_Paused` 让出后不阻塞后续任务，paused 时不标 failed | 并发模型（一次一个任务）；重复 submit 不重复执行 |
| `control.py` | 暂停/继续/取消的协作式控制：非阻塞 `is_paused`、暂停标志清理；`pause/resume` 用 `db.transition` 原子迁移，resume 仅在 `paused` 命中后生效 | 暂停语义；普通状态写（含 done/failed）不得覆盖 paused，pause/resume 不得覆盖 done/failed |
| `events.py` | 每视频事件流（内存队列），SSE `/events` 的数据源；seq 单调递增（`clear` 不重置，`forget` 连 seq 一并清空） | 前端实时更新依赖的事件类型：status/stage/segment/speakers/extras/cover/ready/ocr/done/summary/deleted；重连游标 |
| `llm_summary.py` | 总结生成：SYSTEM_PROMPT、prompt 构建（含截断）、联网检索调用、分层总结降级；`summarize_async` 锁忙返回 `skipped`、真实失败返回 `None` 并落库 | 总结质量与费用；`sources` 字段含检索 URL；调用方必须按 `status` 区分跳过与失败 |
| `websearch.py` | Bing 检索（cn.bing.com）+ 预算控制 | 检索质量与延迟 |
| `metadata.py` | 平台识别（按主机名后缀，不误判路径/参数中的平台名）、分享文案解析（URL 遇中文即截断）、标题清洗、封面、从成片抽封面帧 | 导入体验 |
| `secretbox.py` | Windows DPAPI 加密；不可用/失败拒绝保存，密文不可解时返回空并告警，历史非字符串数据不崩 | 密钥安全；换机器数据库密钥不可解；不得退回明文 |
| `diarize_cli.py` | 分离子进程入口（避免 GIL 卡死主进程） | 分离功能 |

### 根目录

| 文件 | 作用 | 影响面 |
|---|---|---|
| `asr_backends.py` | ASR 统一调度与固定回退；`should_stop` 支持本地段间/云轮询取消并抛 `ASRCancelled`（不回退）；回调落库失败即中止，请求异常收敛为 `ASRRequestError` | 转写全链路；异常、回调与取消契约被 pipeline 消费 |
| `ocr_frames.py` | ffmpeg 抽帧 + RapidOCR；超时/取消；`num_threads=2` 同时限制 Global/Det/Cls/Rec 的 intra/inter 线程 | 画面文字；`max_frames` 与 `num_threads` 是延迟/资源杠杆 |
| `douyin_grab.py` | 抖音：真实浏览器截获 DASH 双流后 ffmpeg 合并 | 抖音下载；依赖 `browser_profile/` 登录态 |
| `run_server.py` | uvicorn 启动入口 | — |
| `一键启动.bat` | 环境自检 + 启动 + 自动开浏览器（**必须 CRLF**，`.gitattributes` 已强制） | 启动体验 |
| `config.json` / `config.example.json` | 技术默认值（三层配置的最低层）：ASR 模型/设备/热词文件、豆包参数、OCR 参数、分离模型路径、下载格式 | 新机器模板；被数据库设置覆盖 |
| `terms.txt` | ASR 热词表（专名，一行一个），`terms.example.txt` 为示例 | 转写专名准确率 |
| `requirements.lock.txt` | 38 个锁定依赖 | 环境一致性 |

### 前端 `web/`（原生 JS，无构建）

| 文件 | 作用 |
|---|---|
| `index.html` | 三栏布局：任务列表（左）/ 播放器+转写/画面文字/实体 tabs（中）/ AI 总结（右）；设置弹窗（四卡片）；SVG 图标 |
| `app.js` | 全部交互：SSE 消费与实时渲染、任务 CRUD、播放器与字幕联动、设置读写、处理时长计时、XSS 转义（`esc`/`safeUrl`） |
| `app.css` | 主题变量（4 色强调 + 深浅模式）、布局样式、设置卡片样式 |

### 测试 `tests/`（离线回归，零费用、不联网、隔离临时库；数量以命令输出为准）

| 文件 | 覆盖 |
|---|---|
| `test_reliability.py` | 重试二次失败回滚、成功提交、删除与磁盘清理异常、worker 异常兜底 |
| `test_worker_protocol.py` | submit 去重与自愈启动、worker/pipeline 状态入口守卫、失败清理三步隔离、`start()` 死线程恢复、`_loop` BaseException 兜底、pause/resume 原子迁移不覆盖 done、resume 无条件重入队、暂停让出、单次 done 写入、产物复用、events seq 单调 |
| `test_api_lifecycle.py` | `continue/reprocess` 并发重复请求仅 1 个成功入队、`continue` 回滚残留 staging、`force` 重建运行中任务 409 与清 SSE 缓冲、`events.forget` 清 seq、`db.update/transition` 仅传 status 的 SQL 正确性、`db.update` 任意状态写不覆盖 paused、后台总结 done/failed/skipped 与 done+error 保留广播 |
| `test_summary.py` | 缓存命中/旧 error 与段数缺失不命中、`force` 绕过缓存、失败保留旧成功结果、降级边界 |
| `test_summary_async.py` | `summarize_async` 锁忙返回 `skipped` 与真实失败 `None` 的可区分契约 |
| `test_asr_dispatch.py` | 异常收敛与回退、回调失败即中止、本地/云端 should_stop 取消且不回退 |
| `test_process_cancellation.py` | pipeline.run 正常/超时/取消/进程树清理、下载与抽音频检查点、ASR/OCR 暂停删除语义 |
| `test_ocr_frames.py` | 真实 Python 子进程输出契约、ffprobe/ffmpeg 超时与清理、抽帧/逐帧取消、旧调用兼容 |
| `test_security_api.py` | ASGI Host/Origin 行为、本地媒体导入与 stream/cover 路径、设置类型/api_base、DPAPI 失败与短密钥掩码 |
| `test_stage_timings.py` | 旧库观测字段迁移、六类阶段耗时非负且落库、列表/时间线返回对象 |
| `test_ocr_status.py` | OCR running/partial/failed/skipped 状态、事件与原因独立字段、回退警告不被覆盖 |
| `test_metadata_urls.py` | 平台识别只看主机名、URL 遇中文截断、标题清洗 |
| `test_web_contracts.py` | 前端请求代次守卫、SSE 事件隔离、错误体解析（静态契约断言） |
| `test_diarization_settings.py` | 分离默认关闭、设置显式覆盖 config、布尔校验 |
| `test_ui_regressions.py` | 计时调度、字幕跟随、平台筛选、独立卡片、设置分组与键盘交互 |
| `test_settings_draft.py` | 总结/豆包测试使用当前草稿且不写库 |
| `test_summary_timing.py` | 总结分阶段计时、双并发、顺序聚合 |
| `test_elapsed_time.py` | started_at/finished_at 迁移与读写 |
| `test_step44_settings.py` | 废止设置键迁移清除、云转写固定自动回退（mock）、自动总结无条件（源码断言） |

```bash
.venv\Scripts\python.exe -m unittest discover -s tests
```

### 数据与运行时（不入 git）

| 目录 | 内容 | 说明 |
|---|---|---|
| `data/` | `app.db`（SQLite，全部任务数据+加密密钥） | 运行时自动创建；gitignore |
| `work/<任务ID>/` | 每任务产物：source.mp4、audio.16k.wav、frames/ | 删除任务时尽力清理 |
| `models/` | faster-whisper 权重、分离模型（约 4.5GB） | 首次自动下载 |
| `browser_profile/` | 抖音抓取用的浏览器登录态 | 含 Cookie，勿入库勿外传 |
| `.venv/` | Python 3.12 虚拟环境 | — |

---

## 五、数据契约（改任何一处必须全仓核对消费者）

### 表（`app/db.py` SCHEMA）

`videos`（含 `stage/progress/error/backend/asr_backend_override/ocr_enabled/started_at/finished_at/stage_timings/ocr_status/ocr_error`）、`segments`、`ocr_blocks`、`entities`、`summaries`（含 `sources` JSON）、`settings`（KV）、`result_backups`（staging）。

`stage_timings` 是毫秒 JSON 对象，覆盖 `download/extract_audio/asr/diarize/ocr/finalize`，用 `time.monotonic` 计量并在阶段结束落库；列表/时间线 API 返回对象。`ocr_status` 为 `pending/running/ok/partial/failed/skipped`，原因独立存 `ocr_error`，不覆盖 ASR 回退警告。

- **结果表三档清单**（`db.py` 顶部，语义不同勿合并）：`RESULT_TABLES`＝`segments/ocr_blocks/entities`，只清内容结果、保留总结（转写开始前 `clear_results` 用）；`ALL_RESULT_TABLES`＝`RESULT_TABLES + summaries`，全部结果含总结（重建/去重迁移/staging 备份回滚用）；`TASK_TABLES`＝`ALL_RESULT_TABLES + result_backups`，删任务时连备份一起删。**新增表按用途挂清单**：内容结果表加 `RESULT_TABLES`（自动继承后两档）；含总结类结果表加 `ALL_RESULT_TABLES`；删任务需连带清理的表加 `TASK_TABLES`；
- **可运行状态**只有 `pending/downloading/processing`（`db.RUNNABLE_STATUSES`），worker 与 `pipeline.process` 入口共用该清单；`paused` 只能由 `control.resume` 显式写回运行态（`db.transition` 原子迁移，仅在 `paused` 命中时生效）；`db.update` 的普通状态写在 `paused` 时一律保留 paused（`_force_status=True` 是内部显式逃生口）；
- **状态迁移**必须用 `db.transition(vid, from_statuses, status=..., **fields)`（单条条件 UPDATE）：检查与切换原子完成，返回是否命中；`db.BUSY_STATUSES`（运行中 + 暂停）内的任务不可强制重建；
- 设置键变更走 `db.RETIRED_SETTING_KEYS` 迁移删除，不得留在 DEFAULT_SETTINGS。

### 配置生效规则

**ASR 三层优先级**：任务级覆盖（`videos.asr_backend_override`）> 数据库设置（settings 表，仅覆盖用户显式保存过的键）> config.json。设置只影响下次新建任务；已有任务用「重识」应用。

**OCR 开关（非纯三级覆盖）**：任务级 `videos.ocr_enabled` 优先（NULL 时回落数据库 `ocr_enabled`，再缺省回落 config.json 的 `ocr.enabled`），但最终执行再与 config.json 的 `ocr.enabled` 做 AND 硬门——config 为 false 时任务级/全局开也不跑 OCR；任务级开关运行中改立即生效（实时读库，不回写）。

**说话人分离默认关闭**：`diarization.enabled` 缺省或配置节缺失均为 false；设置页提供全局开关，显式保存的 `diarization_enabled` 优先于 config.json。关闭时豆包 `enable_speaker_info=False`，且不回填/推送 speaker；开启豆包时直接消费云端标签，不重复运行本地分离；本地 ASR 或云回退本地才运行本地模型。云端 ASR 调用时间包含服务商内部处理，无法拆分其说话人耗时，UI 统一称“云端处理中”，不伪造分离分项。该设置影响新执行/重跑，不回改已有任务结果。

**OCR 全帧并行**：默认 `max_workers=4`，每个工作线程有独立 RapidOCR 引擎、各限 `num_threads=2`；保持 `max_frames=400/max_width=1280`，持续调度、按序收集，取消时撤销 pending 且只等待正在执行的单帧。同一 127 帧视频实测基准 320.4s，4 workers 为 171.5s（约 46.5%）；该数字是本次机器观察而非普遍承诺。不采用会显著损失时间轴覆盖的 40/60 帧默认方案。

### 中栏卡片交互

视频与转写采用 OBS 式独立停靠卡片：中栏为独立 grid，视频卡默认占约 55% 可用高度、字幕卡占其余空间且最少 360px；卡片间支持垂直拖拽和方向键，字幕独立滚动。播放器在视频卡剩余空间内 contain 适配，不再用 16:9 内容高度挤压字幕。当前段按 segment id 高亮；正常播放且开启跟随时只在字幕卡内部居中，seek/暂停不滚动，手动滚动暂停跟随并显示“回到当前”，点击后恢复。

### 任务与设置交互

任务区提供标题搜索、动态平台筛选和状态筛选，新增平台无需改布局；重识使用独立圆形箭头。设置分为基础设置（联网/分离/OCR 开关）、AI 总结模型、字幕转写模型、画面识别模型、主题外观。两个模型测试按钮固定在各自卡片底部，测试当前未保存草稿且不落库；保存独立。普通说明使用支持悬停/聚焦/点击/Esc 的 `!` 提示，错误与状态就地显示。

计时使用统一调度、请求代次和任务行局部更新，暂停/待确认也显示累计时长。阶段文案固定位置，本地为“实时处理中”，豆包为“云端处理中”。总结 scoring 记录 `search_ms/map_ms/reduce_ms/total_ms/parse_retries/chunks_total/chunks_ok`，分层最多 2 路并发且按序聚合。

### SSE 事件类型（`events.py` ↔ `app.js`）

`status / stage / segment / speakers / extras / cover / ready / ocr / ocr_status / done / summary / deleted`。新增事件必须两端同步。`ocr_status` 携带 `id/status/error`，前端校验任务归属后更新画面文字页。**实时事件**每条带同一视频内单调递增的 `seq` 与 `ts`，SSE 重连用 `after` 游标从 `events.recent` 补发这些带 seq 的实时事件；**握手补发**分为两段：先按 `since`（段 idx）补 `segment` 事件（带 `resume=True`、无 seq），再按 `after` 补实时事件缓冲。`summary` 事件终态为 `done/failed/skipped`（真实失败但保留旧成功总结时广播 `done`+`error`）；`continue/reprocess/force 重建` 开始新一轮前用 `events.clear` 清空缓冲、seq 不回退，删除任务用 `events.forget` 连 seq 一并清空。

---

## 六、API 一览

```
GET  /                              首页
GET  /api/videos                    任务列表（含队列状态）
POST /api/parse                     链接预览（标题/封面/平台）
POST /api/videos                    创建任务（同 source 去重复用；force 重建，运行中/暂停 409）
POST /api/videos/{vid}/continue     中断/待确认后继续（原子抢占，重复请求 409）
POST /api/videos/{vid}/reprocess    重识（原子抢占，重复请求 409；可选引擎覆盖）
POST /api/videos/{vid}/pause|resume 暂停/继续
POST /api/videos/{vid}/ocr          任务级 OCR 开关
DELETE /api/videos/{vid}            删除（先库后磁盘，磁盘失败不阻塞）
GET  /api/videos/{vid}/timeline     全量结果（分段/OCR/实体/总结）
GET  /api/videos/{vid}/events     SSE 事件流
GET  /api/videos/{vid}/stream     视频文件
GET  /api/videos/{vid}/cover      封面（本地缓存/按需抓取/占位图）
GET  /api/search                    全文搜索（asr/ocr 来源）
GET  /api/settings | PUT            设置读写（密钥掩码；__CLEAR__ 清除）
POST /api/settings/test|test-asr    总结/豆包连接测试（可用当前未保存草稿）
GET  /api/videos/{vid}/summary    总结读取
POST /api/videos/{vid}/summarize  手动生成总结（`?force=1` 强制重生成）
```

---

## 七、已知限制与后续方向（已评审、未实施）

1. **串行流水线延迟**：长视频与豆包批处理仍耗时较长。已落地六类 `stage_timings` 计时、OCR 状态呈现与 `ocr.num_threads=2`（det/cls/rec 全模块限线程）；后续根据真实阶段耗时决定是否做 ASR ∥ OCR、分离后台化、OCR 常驻引擎/分辨率降档，不在无数据时直接并行；
2. **prompt 截断**：长转写主要走分层总结（`>600 段` 或 `>20000 字` 触发 map-reduce，分片覆盖开头/中间/结尾，`MAX_CHUNKS=24`；分层成功片不足一半时才降级为 28000 字均匀采样，仍保首尾）；画面文字（OCR）仍有头部截断——单次路径只取前 120 块/6000 字（`ocrs[:120]`），分层路径每片 OCR 也截 3000 字（待放宽为全文优先+保尾）；
3. **画面通道备选预案（冻结）**：云端视觉大模型（qwen3.8-omni-flash + thinking off，实测总结覆盖率 0.667 优于本地 OCR 的 0.600）仅在「本地 OCR 优化后仍不达标」时启用，届时本地 OCR 降为断网兜底——实施前不要动；
4. UI 极端窗口尺寸无约束、任务无平台分类（`platform` 字段已有，可直接做 tab）；
5. 服务无鉴权（仅本机绑定）；OCR 单帧耗时受 CPU 争抢波动大。

---

## 八、开发规范（本项目强约束）

1. **本文档是唯一权威**：行为变化先改本文再改代码；不新建平行文档；
2. **验收清单驱动**：每个改动必须先写可量化验收条目；
3. **回归先行**：改前全部离线测试全绿，改后仍全绿；新行为必须先有失败测试（RED），再最小实现到通过（GREEN）；
4. **契约保护**：改表结构走 `init()` 迁移；改 SSE 事件/响应字段两端同步；新增结果表按用途挂 `RESULT_TABLES`/`ALL_RESULT_TABLES`/`TASK_TABLES`；
5. **批次提交**：一批一个 commit，可单独 revert；
6. **禁补丁式叠加**：新功能必须回答「改哪个文件、影响哪些契约、验收哪几条」，否则先补设计；
7. **安全红线**：密钥只进 DPAPI 加密的 settings 或环境变量，绝不落文件/日志/git；服务不暴露公网。

---

## 九、系统整改验收（量化）

本阶段（2026-11-28）已实现并通过以下可量化条目（1–10 为 worker/暂停，11–19 为 API/总结/ASR/URL，20–26 为安全/取消/超时）；回归测试使用临时 SQLite 与临时 work 目录，不联网、不触碰生产数据。

| # | 验收条件 | 对应测试（未标注文件者为 `tests/test_worker_protocol.py`） |
|---|---|---|
| 1 | 对同一 vid 连续 `worker.submit` 2 次：队列中恒为 1 条，pipeline 只执行 1 次；取出后再次 submit 可重新入队 | `test_submit_dedupes_same_video_while_queued`、`test_duplicate_submit_runs_pipeline_once` |
| 2 | 队列含 `done/failed/interrupted/awaiting_confirm/paused/pending` 各 1 条：`pipeline.process` 仅对 `pending` 调用 1 次；直接调用 `pipeline.process` 处理前 5 种状态时状态字段不变 | `test_worker_skips_non_runnable_statuses`、`test_pipeline_process_ignores_non_runnable_entry_status` |
| 3 | 任务异常时，回滚失败 / failed 落库失败 / failed 事件发布失败三种情况各自成立：后续任务仍被处理 1 次，worker 不退出 | `test_worker_survives_rollback_failure`、`test_worker_survives_failed_status_write`、`test_worker_survives_failure_event_publish_error` |
| 4 | 运行中在 ffprobe 窗口暂停：pipeline 在 2s 内以 `_Paused` 让出，状态保持 `paused`；worker 继续处理下一任务 1 次，且暂停任务无 `error` | `test_pipeline_pause_in_probe_window_yields_and_keeps_paused`、`test_worker_yields_paused_task_and_processes_next` |
| 5 | 暂停期间写 `pending/downloading/processing` 均不改变 `paused`；resume 后恢复原状态且只入队 1 次 | `test_pause_during_probe_window_not_overwritten_by_status_write`、`test_resume_during_yield_requeues_once_and_reruns` |
| 6 | 让出过程中 resume：该 vid 的 pipeline 调用次数 = 2（中断 1 + 重跑 1），补入队次数 = 1 | `test_resume_during_yield_requeues_once_and_reruns` |
| 7 | 重跑时已有 `video_path` 文件：`download` 调用 0 次 | `test_pipeline_reuses_downloaded_video_on_resume` |
| 8 | 同一视频 `publish → clear → publish`：第二条 seq 严格大于第一条；带旧 `after` 游标重连可收到清理后事件 | `test_events_clear_keeps_monotonic_seq_for_reconnect` |
| 9 | 任务记录删除后检查点抛 `_Canceled`（删除仍正常取消） | `test_checkpoint_still_cancels_deleted_task` |
| 10 | `start()` 在线程已死时拉起 1 个新线程 | `test_start_recovers_dead_worker_thread` |
| 11 | 同一 vid 并发 2 个 `continue` 请求：成功 1 个、409 1 个、`worker.submit` 1 次、状态 `processing`；`reprocess` 同样只成功 1 个 | `test_api_lifecycle.py` 的 `test_concurrent_continue_enqueues_exactly_once`、`test_concurrent_reprocess_enqueues_exactly_once` |
| 12 | 对 `processing` 任务 `continue` 或 `force` 重建：返回 409，`worker.submit` 0 次、状态/结果不变；对 `done` 任务 `force` 重建：回到 `pending`、旧 segments 清空、入队 1 次 | `test_continue_on_running_task_returns_conflict`、`test_force_create_conflicts_with_running_task`、`test_force_create_rebuilds_finished_task` |
| 13 | `continue` 前存在旧事件：调用后 `events.recent` 为空，再发布 1 条时 seq 严格大于旧 seq；`reprocess` 后缓冲仅剩 1 条新一轮 `status=processing` 事件 | `test_api_lifecycle.py` 的 `test_continue_clears_old_sse_buffer_and_keeps_seq_monotonic`、`test_reprocess_clears_old_sse_buffer_before_new_round` |
| 14 | 总结缓存带旧 error、`segments_total` 缺失、`force=true` 三种情况各调用 LLM 1 次；正常缓存调用 0 次；`force` 重生成失败返回 500 且旧 overview 保留、error 落库 | `test_summary.py` 的 `test_cached_error_does_not_hit_cache`、`test_missing_segments_total_does_not_hit_cache`、`test_force_bypasses_valid_cache`、`test_force_failure_keeps_old_success_summary` |
| 15 | 后台总结：`skipped` 结果广播 `running→skipped` 且 `error=""`；`None` 失败广播 `running→failed` 且带落库 error；成功广播 `running→done`；终态后释放事件缓冲 | `test_api_lifecycle.py` 的 `AutoSummaryEventTest` 3 项 |
| 16 | `db.update` 仅传 status（downloading/failed/interrupted/awaiting_confirm/done）均执行成功；`paused` 保护对任意状态写均成立，`_force_status` 逃生口仍可显式改状态；`db.transition` 仅传 status 命中 1 次、重复命中 0 次、非 from 状态 0 次且不写附带字段 | `test_api_lifecycle.py` 的 `DbUpdateTest` 6 项 |
| 17 | ASR 段回调抛错：转写以 `ASRError` 中止（异常链指向原错误）、仅首段回调后停止、云侧不触发本地回退；读超时/非法 JSON/响应类型异常均收敛为 `ASRRequestError` 并在云侧回退 1 次 | `test_asr_dispatch.py` |
| 18 | 平台识别只看主机名（路径/参数含平台名不误判）；分享文案 URL 在首个中文字符处截断；标题噪声与粘贴残留被清洗 | `test_metadata_urls.py` |
| 19 | `summarize_async` 锁忙返回 `{"status":"skipped","error":""}`，与真实失败 `None` 可区分；跳过不抢也不误放他人持有的锁 | `test_summary_async.py` |
| 20 | 外部 Host 的 ASGI GET 返回 400；外部 Origin/cross-site 写请求 403；本机 Host/Origin 与无 Origin CLI 可用，GET/SSE 不被 Origin 拦截 | `test_security_api.py` 的 Host/Origin 行为测试 |
| 21 | `.txt` 本地导入 400；local source 不一致、非媒体、越界 stream/cover 均 404；合法本地媒体与 work 产物可读取 | `test_security_api.py` 的 LocalImport/StreamCover 测试 |
| 22 | 未知设置、非 str 密钥、非 bool 开关、非本机 HTTP api_base 均 400 且数据库无对应行；合法设置可往返，历史非 str 密钥读取不崩 | `test_security_api.py` 的 SettingsValidation/DbSecretDefense 测试 |
| 23 | DPAPI 不可用时 seal 抛错而非返回明文，密文不会作为 Key 使用；长度 ≤10 的密钥仅显示 `***` | `test_security_api.py` 的 SecretboxFailure/SecretMask 测试 |
| 24 | pipeline.run 正常返回 CompletedProcess；超时和 checkpoint 取消均终止并等待进程，terminate 无效时 kill；抖音取消调用 `taskkill /T` | `test_process_cancellation.py` 的 RunCancellationTest |
| 25 | 本地 ASR 第 3 段前停止会 close 生成器；云轮询可中断；两种取消均抛 ASRCancelled 且不触发 local 回退 | `test_asr_dispatch.py` 的 CancellationTest |
| 26 | OCR 真实 Python 子进程 stdout/stderr 正确回收；ffprobe/ffmpeg 超时与取消均清理，逐帧取消返回 cancelled 且不落库 | `test_ocr_frames.py`、`test_process_cancellation.py` |
| 27 | 旧 videos 表补三项观测列；完整流水线六类计时均为非负整数毫秒，list/timeline 返回同一对象 | `test_stage_timings.py` |
| 28 | OCR partial/failed/skipped 分别落状态与原因并广播；partial 不覆盖 ASR fallback 的 videos.error，任务仍可 done | `test_ocr_status.py` |
| 29 | OCR 页区分进行中/失败/部分/关闭/真空；ocr_status 只更新同 id 当前任务；stageText 有 polite 状态播报且不抢焦点 | `test_web_contracts.py` 的 ObservabilityContractTest |
| 30 | OCR num_threads 缺省/非法值为 2，1/8 边界有效；Global/Det/Cls/Rec 的 intra/inter 参数全部一致 | `test_ocr_frames.py` 的 ThreadConfigTest |
| 31 | diarization 配置节缺失时不构造 Diarizer，任务仍完成且记录六类计时；配置模板默认 enabled=false | `test_stage_timings.py` 的 DiarizationDefaultTest |
| 32 | OCR 默认 4 worker 并行且保持帧顺序/部分失败/取消语义；每 worker 独立引擎，1 worker 兼容旧串行路径，慢帧不阻塞空闲 worker | `test_ocr_frames.py` 的 ParallelWorkerTest |
| 33 | 处理中/暂停/待确认都显示当前累计时长，列表重建不出现省略号；完成后显示 started_at→finished_at | `test_ui_regressions.py` + 浏览器计时验收 |
| 34 | 设置页可读写分离布尔开关，显式保存覆盖 config，缺省关闭 | `test_diarization_settings.py` + 浏览器设置验收 |
| 35 | 常规及宽矮视口至少完整显示 5 条字幕；播放器高度受控，极端尺寸有滚动降级；当前段按 segment id 高亮，无自动滚动 | `test_ui_regressions.py` + Playwright 多视口验收 |
| 36 | 分栏支持鼠标/触摸/键盘并处理 pointercancel；设置支持 Esc、焦点进入/归还；嵌套按钮不触发行选择 | `test_ui_regressions.py` + 浏览器交互验收 |
| 37 | 视频/字幕为独立卡片，字幕卡至少 360px；垂直拖拽与方向键调整，宽矮视口仍至少 5 条；seek 不跳页 | `test_ui_regressions.py` + Playwright 多视口/播放验收 |
| 38 | 删除无消费者 API/状态/兼容包装和无效样式；转写段回调发现删除立即抛 `_Canceled`，不再维护旧 canceled 标记或 worker 运行集合 | `test_process_cancellation.py` + 全套回归 |
| 39 | 说话人开关同时控制本地/豆包；关闭无 speaker 落库/事件，开启豆包不重复本地分离；云处理时间不拆分冒充分离耗时 | `test_asr_dispatch.py`、`test_ocr_status.py` |
| 40 | 任务区支持动态平台/状态/标题筛选，重识圆形箭头独立于播放；计时无重复轮询和整行重建 | `test_ui_regressions.py` + 浏览器筛选验收 |
| 41 | 设置五区、开关右对齐、说明可悬停/聚焦/点击/Esc；测试当前草稿且不落库，两个测试按钮同位 | `test_ui_regressions.py`、`test_settings_draft.py` + 浏览器验收 |
| 42 | 正常播放字幕卡内居中；seek/暂停不滚动，手动滚动可暂停跟随并回到当前 | `test_ui_regressions.py` + Playwright 播放验收 |
| 43 | 总结记录检索/分段/汇总/总耗时和重试；分层最多 2 路并发、保持顺序与既有降级 | `test_summary_timing.py` + 总结回归 |

全套离线回归命令（结果数量以输出为准）：

```bash
.venv\Scripts\python.exe -m unittest discover -s tests
```
