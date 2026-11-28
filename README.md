# 视频信息提取台 — 系统说明（唯一权威文档）

> 本文档是整个系统的**唯一权威说明**，写于 2026-11-28 全量清理之后。历史实验记录已全部删除，本文只描述**当前真实存在的代码与行为**。下一个会话请以本文为唯一上下文起点，不要假设任何未在本文出现的历史。

---

## 一、系统定位与功能

一个**纯本地优先**的视频内容提取与 AI 总结工具（Windows 单机，FastAPI + 原生 JS，无构建步骤）：

1. **导入视频**：粘贴哔哩哔哩/抖音/YouTube 链接或本地文件路径，下载并提取音频；
2. **语音转写（ASR）**：本地 faster-whisper（默认）或豆包云 ASR，逐段实时上屏，输出带时间戳的段落；
3. **画面文字识别（OCR）**：RapidOCR 抽帧识别画面文字，任务级/全局开关；
4. **说话人分离**：sherpa-onnx 子进程执行，结果只用于界面说话人标签（总结不消费）；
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
- 服务只绑定 `127.0.0.1`，**无鉴权，不得改为 0.0.0.0**；
- 前端为静态文件，改完刷新浏览器即可；改 Python 代码需重启服务。

---

## 三、架构与数据流

单进程 FastAPI + 后台单 worker 队列，**当前为严格串行流水线**：

```
POST /api/videos → worker 队列（一次一个任务）
→ pipeline.process（app/pipeline.py，严格按序）：
   下载(ffmpeg/yt-dlp/抖音浏览器截获) → 探时长(>2h 进 awaiting_confirm 等确认)
   → 抽音频(ffmpeg 16kHz wav) → ASR（段级增量落库+SSE 推送，可暂停点）
   → 说话人分离(子进程，失败降级跳过) → OCR(RapidOCR)
   → 实体抽取(规则) → status=done
   → 后台线程：LLM 总结（无条件自动触发）→ SSE 通知前端
```

- **暂停/继续**：`app/control.py` 协作式检查点（`_checkpoint` + ASR 段回调），删除任务即取消；
- **结果安全**：写入走 staging——`result_backups` 表先备份旧结果，失败回滚，成功提交（`db.py` 的 `clear_results/backup_results/commit_staging/rollback_staging`）；
- **重识**：任务级引擎覆盖（`videos.asr_backend_override`），复用已下载视频，不污染全局设置。

### 已固化的行为（无开关，勿再引入）

| 行为 | 说明 |
|---|---|
| ASR 引擎二选一 | 设置里选「本地 faster-whisper」（默认，`large-v3-turbo` + `terms.txt` 热词，10min 音频实测 33–53s）或「豆包云」（批处理轮询，无进度反馈） |
| 云转写失败固定自动回退本地 | 结果带 `fallback_from/reason`，任务行显示提示；本地失败则任务失败 |
| 自动总结无条件触发 | 任务完成后必触发后台总结，没有开关 |
| 联网检索预算 | 总结时最多 4 条来源、全局墙钟 15s、单查询超时 8s |
| 处理时长显示 | `videos.started_at/finished_at` 由状态流转写入，列表/详情显示（进行中每秒跳动） |
| 设置页四卡片 | 总结/转写/画面识别/外观；进阶词表 ID 在折叠区；废止开关已物理移除 |

---

## 四、文件清单与影响面（核心）

### 后端 `app/`

| 文件 | 作用 | 影响面 |
|---|---|---|
| `main.py` | 全部 HTTP API（路由清单见第七节）、启动时 `db.init()` 迁移与服务重启中断恢复、SSE 流 | 所有接口契约；改路由/响应字段必须同步 `web/app.js` |
| `pipeline.py` | 串行流水线主体（下载/抽音频/ASR 调度/分离/OCR/实体/done 触发总结） | 任务全生命周期；阶段文案与 progress 值被前端消费 |
| `db.py` | SQLite 单文件库：7 张表 schema、`init()` 旧库自动迁移（补列/清废止设置键）、staging 备份回滚、设置读写（密钥 DPAPI 加密）、RETIRED_SETTING_KEYS | **数据契约中心**：改表结构必须走 init() 迁移，绝不重建表 |
| `asr_config.py` | 三层配置合并：任务级覆盖 > 数据库设置 > config.json（仅覆盖用户显式保存过的键） | ASR 行为；`_SETTING_MAP` 增删键须同步 db 设置与前端 |
| `worker.py` | 单线程任务队列、异常终止兜底（回滚 staging + 标 failed） | 并发模型（一次一个任务） |
| `control.py` | 暂停/继续/取消的协作式控制 | 暂停语义 |
| `events.py` | 每视频事件流（内存队列），SSE `/stream` 的数据源 | 前端实时更新依赖的事件类型：status/stage/segment/speakers/extras/done/summary |
| `llm_summary.py` | 总结生成：SYSTEM_PROMPT、prompt 构建（含截断）、缓存（段数校验）、联网检索调用、分层总结降级 | 总结质量与费用；`sources` 字段含检索 URL |
| `websearch.py` | Bing 检索（cn.bing.com）+ 预算控制 | 检索质量与延迟 |
| `metadata.py` | 平台识别、分享文案解析、标题/封面、从成片抽封面帧 | 导入体验 |
| `secretbox.py` | Windows DPAPI 加密（`SECRET_SETTINGS` 两个密钥） | 密钥安全；换机器数据库密钥不可解 |
| `diarize_cli.py` | 分离子进程入口（避免 GIL 卡死主进程） | 分离功能 |

### 根目录

| 文件 | 作用 | 影响面 |
|---|---|---|
| `asr_backends.py` | ASR 统一调度：local（faster-whisper，模型常驻缓存、热词、增量回调）/ doubao（提交+轮询）；**固定自动回退**；`ASRError/ASRConfigError` 异常契约 | 转写全链路 |
| `ocr_frames.py` | ffmpeg 抽帧（fps=0.2 上限 400、1280px）+ RapidOCR 逐帧识别（每任务新建引擎） | 画面文字；`ocr.max_frames` 是延迟主杠杆 |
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

### 测试 `tests/`（24 项离线回归，零费用、不联网、隔离临时库）

| 文件 | 覆盖 |
|---|---|
| `test_reliability.py` | 重试二次失败回滚、成功提交、删除与磁盘清理异常、暂停/继续、worker 异常兜底 |
| `test_summary.py` | 总结缓存、失败保留、降级边界 |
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

`videos`（含 `stage/progress/error/backend/asr_backend_override/ocr_enabled/started_at/finished_at`）、`segments`、`ocr_blocks`、`entities`、`summaries`（含 `sources` JSON）、`settings`（KV）、`result_backups`（staging）。

- **结果表** `segments/ocr_blocks/entities/summaries` 统一走 `RESULT_TABLES` 清单驱动：清空重识、staging 备份/回滚、删除任务。**新增结果表必须加进该清单**；
- 设置键变更走 `db.RETIRED_SETTING_KEYS` 迁移删除，不得留在 DEFAULT_SETTINGS。

### 三层配置优先级

**任务级覆盖（videos.asr_backend_override / ocr_enabled）> 数据库设置（settings 表）> config.json**。设置只影响下次新建任务；已有任务用「重识」应用。

### SSE 事件类型（`events.py` ↔ `app.js`）

`status / stage / segment / speakers / extras / cover / ready / done / summary`。新增事件必须两端同步。

---

## 六、API 一览

```
GET  /                              首页
GET  /api/videos                    任务列表（含队列状态）
POST /api/parse                     链接预览（标题/封面/平台）
POST /api/videos                    创建任务（同 source 去重复用；force 重建）
POST /api/videos/{vid}/continue     待确认/失败后继续
POST /api/videos/{vid}/reprocess    重识（可选引擎覆盖）
POST /api/videos/{vid}/pause|resume 暂停/继续
POST /api/videos/{vid}/ocr          任务级 OCR 开关
DELETE /api/videos/{vid}            删除（先库后磁盘，磁盘失败不阻塞）
GET  /api/videos/{vid}/timeline     全量结果（分段/OCR/实体/总结）
GET  /api/videos/{vid}/events|stream|cover   SSE 元数据/事件流/封面
GET  /api/search                    全文搜索（asr/ocr 来源）
GET  /api/search/web                手动联网搜索
GET  /api/settings | PUT            设置读写（密钥掩码；__CLEAR__ 清除）
POST /api/settings/test|test-asr    总结连接/豆包连接测试
GET|POST|DELETE /api/videos/{vid}/summary  总结读取/手动生成/删除
```

---

## 七、已知限制与后续方向（已评审、未实施）

1. **串行流水线延迟**：10 分钟视频端到端约 3–6 分钟（ASR 后分离 60–77s、OCR 122 帧逐帧、总结 30s 依次排队），长视频更久；豆包批处理轮询无进度反馈。**已评审方案**：P0 逐阶段计时埋点（`stage_timings`）→ P1 并行 DAG（ASR ∥ OCR、分离移后台）+ `ocr.max_frames` 400→40 → P2 OCR 常驻引擎/限线程/分辨率降档。目标 10 分钟视频 ≤1 分钟；
2. **prompt 截断**：`llm_summary.py` 转写 600 段/28000 字、画面文字 120 块/6000 字，长视频头部信息会丢（待放宽为全文优先+保尾）；
3. **画面通道备选预案（冻结）**：云端视觉大模型（qwen3.8-omni-flash + thinking off，实测总结覆盖率 0.667 优于本地 OCR 的 0.600）仅在「本地 OCR 优化后仍不达标」时启用，届时本地 OCR 降为断网兜底——实施前不要动；
4. UI 极端窗口尺寸无约束、任务无平台分类（`platform` 字段已有，可直接做 tab）；
5. 服务无鉴权（仅本机绑定）；OCR 单帧耗时受 CPU 争抢波动大。

---

## 八、开发规范（本项目强约束）

1. **本文档是唯一权威**：行为变化先改本文再改代码；不新建平行文档；
2. **验收清单驱动**：每个改动必须先写可量化验收条目；
3. **回归先行**：改前 24 项测试全绿，改后仍全绿；新行为先加测试；
4. **契约保护**：改表结构走 `init()` 迁移；改 SSE 事件/响应字段两端同步；新增结果表挂 `RESULT_TABLES`；
5. **批次提交**：一批一个 commit，可单独 revert；
6. **禁补丁式叠加**：新功能必须回答「改哪个文件、影响哪些契约、验收哪几条」，否则先补设计；
7. **安全红线**：密钥只进 DPAPI 加密的 settings 或环境变量，绝不落文件/日志/git；服务不暴露公网。
