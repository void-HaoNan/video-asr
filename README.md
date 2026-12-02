# 视频信息提取台 — 系统说明（唯一权威文档）

> **文档状态**：当前实现对应 2026-12-02 第三十七阶段（外部审计修复收尾）；全量离线回归 **1024 项通过、0 失败**。本文只描述**当前真实存在的代码与行为**；历史阶段细节集中在[附录 A](#附录-a阶段变更与验证边界)，不再堆在正文开头。

> **事实优先级**：插件实机状态以**第二十七阶段 Edge 158 实测**为准（真实 MV3、配对、提交/复用、深链、40/45 秒、工具栏弹窗 360×513）；Chrome、Service Worker 自然回收、真实云端任务、所有窗口尺寸/屏幕阅读器/像素级视觉仍未验收。第三十六、三十七阶段只有离线、临时库与本机回环证据，不改变这一优先级。历史阶段文字中的“未加载/未渲染”只描述当时边界，不代表当前状态。

> **开源许可**：本项目原创部分采用 [MIT](LICENSE)；第三方组件、模型与外部运行时的许可证及义务见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## 目录

1. [系统定位与功能](#一系统定位与功能)
2. [安装、启动与运行](#二安装启动与运行)
3. [架构与数据流](#三架构与数据流)
4. [文件清单与影响面](#四文件清单与影响面核心)
5. [数据契约](#五数据契约改任何一处必须全仓核对消费者)
6. [API 一览](#六api-一览)
7. [已知限制与后续方向](#七已知限制与后续方向已评审未实施)
8. [开发规范](#八开发规范本项目强约束)
9. [实现与验证状态](#九实现与验证状态量化)
10. [当前进行中](#十当前进行中截至-2026-12-02未完成)
- [附录 A：阶段变更与验证边界](#附录-a阶段变更与验证边界)

---

## 一、系统定位与功能

一个**纯本地优先**的视频内容提取与 AI 总结工具（Windows 单机，FastAPI + 原生 JS，无构建步骤）：

1. **导入视频**：粘贴 B站 / 抖音 / YouTube 链接或本地文件路径，下载并提取音频（平台显示名固定为这四个，原始 `platform` 值为 `bilibili`/`douyin`/`youtube`/`local`）；
2. **字幕转写（ASR）**：本地 faster-whisper（默认，界面称「本地字幕转写」）或豆包云 ASR（界面称「云端字幕转写」），逐段实时上屏，输出带时间戳的段落；二者总称「字幕转写」；
3. **画面转写**：分为两个独立功能——「画面文字转写」（RapidOCR 沿完整时间轴均匀抽帧，默认约 5s/帧、上限 400 帧，不做近似去重；字节完全相同的帧按 SHA-256 复用同一识别结果并保留各自时间戳，见第十八阶段，产出内容称「画面文字」）；「画面语义转写」（画面语义模型，默认关闭、需用户显式开启，补充图表、操作与场景，产出内容称「画面语义」）。二者独立存证、共同供总结使用；
4. **说话人分离与名称解析**：全局处理设置中的显式开关（重新处理可形成任务局部覆盖），单人视频可关闭；多人视频按声纹分组，只根据明确字幕转写证据自动命名并允许手动校正，提供完整字幕和按说话人过滤的横向标签页（总结不消费姓名）；
5. **关键实体**：规则抽取链接、英文术语、方法关键词仍保存在时间线 `entities`（供搜索与后续扩展）；「关键实体」面板当前只展示总结模型按固定九类（人物/公司/AI/工具/术语/游戏/音乐/影视书籍/资料课程）抽取的 `llm_entities`，用于覆盖游戏解说、游戏入坑、音乐分享、学习、生活分享、科普等视频类型；类别集合固定、不由 LLM 自由生成，也不做自动视频分类；工具不是独立清单，而是 `type=tool` 的实体；实体身份按 `(type, 规范化名称)` 去重，同一名称可承担不同角色（如 `company` 的 DeepSeek 与 `ai` 的 DeepSeek 各保留一条），不按固定类型优先级只留一个；实体可带可选 `url`，每个实体附「链接 / 搜索 / 播放」三个矢量动作：有官网时链接打开官网，无官网时链接退回搜索，播放跳到实体时间点；
6. **AI 总结**：字幕转写 + 画面文字 + 画面语义 + 关键实体 + 联网检索资料 → 结构化中文纪要（概述/要点/章节/实体/来源；实体按固定九类归类，未知类型回退术语，同名不同角色分别保留），任务完成后自动触发，右侧面板显示实时耗时、完成后显示服务端测量总耗时；三通道内容按合计条目/字符预算决定单次调用或分层 map-reduce；缓存按三通道输入指纹（其中含总结 schema 版本）校验；实体 `url` 只在以 `http://`/`https://` 开头且非空时才渲染为可点击链接，其他协议、相对路径、`#` 锚点与空值只退回搜索，不影响「搜索 / 播放」动作；
7. **检索与回放**：按当前结果视图隔离的搜索（字幕转写 / 画面转写 / 关键实体）、字幕与画面统一时间轴回放。

### 术语：用户可见名称与内部标识

界面与本文档统一使用左列名称；右列是代码、API、数据库与事件里的固定标识，**本轮不改**。文档中出现 `ASR`/`OCR`/`vision` 等英文时，都指右列的内部通道，不是界面名称。

| 用户可见名称 | 含义 | 内部标识（不改） |
|---|---|---|
| 字幕转写 | ASR 总称：字幕正文与说话人通道 | `asr`、`segments`、`src=asr`、事件 `segment`、`videos.asr_enabled` |
| 本地字幕转写 | 本地 faster-whisper 引擎（默认） | `asr_backend=local`、`videos.backend=local`、`videos.asr_backend_override` |
| 云端字幕转写 | 豆包云 ASR 引擎 | `asr_backend=doubao`、`backend=doubao`、`config.asr.doubao` |
| 画面文字转写 | OCR 功能：抽帧并把画面文字转成可检索文本 | `ocr`、`ocr_enabled`、`ocr_blocks`、`ocr_status`、事件 `ocr`/`ocr_status` |
| 画面文字 | 画面文字转写的产出（块/行） | `ocr_blocks` 行、`src=ocr` 的结果项 |
| 画面语义转写 | 画面语义模型功能：补充图表、操作与场景语义 | `vision_enabled`、`vision_status`、`visual_blocks`、事件 `vision_status` |
| 画面语义 | 画面语义转写的产出（含 `verbatim` 原文） | `visual_blocks` 行、`data.visual`、`src=visual` |
| 画面转写 | 中栏结果视图与设置分区的聚合名（画面文字转写 + 画面语义转写） | tab `data-tab="ocr"`、设置分区 `sec-ocr` |
| 关键实体 | 规则抽取的链接/英文术语/方法关键词；展示的总结实体按固定九类分组（人物/公司/AI/工具/术语/游戏/音乐/影视书籍/资料课程），身份按 `(type, 名称)` 去重、同名多角色分别保留，每项可带可选 `url`（仅 `http/https` 渲染为链接，否则退回搜索） | `entities`、`src=ent`、事件 `extras` |
| 说话人分离 | 声纹分组与说话人标签 | `diarization_enabled`、`speaker_aliases`、时间线 `speakers` |
| AI 总结 | 结构化中文纪要 | `summaries`、事件 `summary`、`POST /api/videos/{vid}/summarize` |
| 重新处理 | 整任务重跑（可换引擎、复用已下载视频） | `POST /api/videos/{vid}/reprocess`、前端 `reprocess` |
| 视频信息提取台 | 主程序（本机网页 `127.0.0.1:8000`） | 仓库 `web/`、FastAPI 服务 |
| 视频信息提取台插件 | Chrome/Edge MV3 插件 | 目录 `extension/`、`chrome-extension://` Origin |
| 插件配对 | 插件与本机的配对（一次性配对码换 Bearer） | `extension_token`/`extension_origin`/`extension_pair_code`、`POST /api/extension/pair` |

状态与平台同样「显示名 / 内部值」分离：

| 用户可见名称 | 内部值 |
|---|---|
| 排队中 / 下载中 / 处理中 | `pending` / `downloading` / `processing` |
| 等待确认 / 已暂停 / 已中断 | `awaiting_confirm` / `paused` / `interrupted` |
| 已完成 / 失败 | `done` / `failed` |
| 进行中（状态筛选的聚合项） | 筛选值 `active`，覆盖 `pending/downloading/processing` |
| B站 / 抖音 / YouTube / 本地文件 | `platform` 值 `bilibili` / `douyin` / `youtube` / `local` |

---

## 二、安装、启动与运行

### 2.1 前置条件（Windows 单机）

本项目只在 Windows 单机上开发和验证，没有跨平台支持、容器化或安装包。

| 组件 | 要求 | 用途 | 缺失时 |
|---|---|---|---|
| Windows | Windows 10/11 x64 | 路径、DPAPI 密钥、`taskkill`、批处理启动均按 Windows 实现 | 不支持 |
| Python | 3.12.x（本机 `.venv` 为 3.12.10；`requirements.lock.txt` 按 3.12/Windows 解析，不承诺其他版本） | 服务、流水线、模型运行时 | 无法创建虚拟环境与启动服务 |
| ffmpeg / ffprobe | 在 `PATH` 上可执行，需支持常见 H.264/AAC | 下载合并、探时长、抽音频、沿时间轴抽帧、抖音 DASH 合并 | 下载、抽音频、画面文字转写会失败或跳过 |
| curl | 在 `PATH` 上可执行 | 仅抖音路径：下载截获到的 DASH 分片 | 抖音任务下载失败；B站/YouTube 走 yt-dlp，不受影响 |
| Node.js | LTS，`node` 在 `PATH` 上 | **只用于测试**：`tests/test_extension*.py` 与 `tests/test_frontend_behavior.py` 在 Node `vm` 中执行生产 `web/app.js`、`extension/` 脚本；运行服务、前端和插件本身都不需要 Node | 插件/前端相关用例会失败或跳过，不能声称“全部通过” |
| Microsoft Edge | 稳定版，且当前会话有可见桌面（非 Session 0/无头服务） | 仅抖音：`douyin_grab.py` 用 Playwright `channel="msedge"`、`headless=False` 打开真实页面并截获媒体流 | 抖音任务失败；B站/YouTube/本地文件不受影响 |
| 网络 | 首次安装依赖、首次下载 Whisper 模型时需要 | 见 2.3；云端模型与平台下载另算 | 只能跑本地任务，且本地字幕转写仍需已下载的模型 |

yt-dlp 是 Python 依赖（在 `requirements.lock.txt` 内），不需要单独安装二进制。抖音用的 Playwright 直接启动已安装的 Edge（`channel="msedge"`），不需要额外执行 `playwright install` 下载浏览器。

### 2.2 安装：venv 或 uv（二选一）

在仓库根目录（本机为 `D:\video-asr`）执行。

**方式 A：标准 venv**

```bat
cd /d D:\video-asr
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
```

没有 `py` 启动器时改用 `python -m venv .venv`（先确认 `python -V` 是 3.12）。若虚拟环境里没有 pip（精简安装或 `--without-pip`），先恢复 pip 再装依赖：

```bat
.venv\Scripts\python.exe -m ensurepip --upgrade
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
```

如果连 `ensurepip` 也不可用（个别精简版或 Microsoft Store 版 Python 会移除该组件），改用 python.org 的 3.12 安装包重建 `.venv`，不要在系统全局环境里补装。

**方式 B：uv**

```bat
cd /d D:\video-asr
uv venv --python 3.12 .venv
uv pip install --python .venv\Scripts\python.exe -r requirements.lock.txt
```

uv 只替代“创建环境 + 装包”两步，不改变运行方式：仍用 `.venv\Scripts\python.exe run_server.py` 启动，不要把 `uv run` 当成项目入口。两种方式安装同一份 `requirements.lock.txt`（38 个直接依赖精确锁定，传递依赖随 pip 解析），不要跳过锁文件改用未锁版本的手工安装。

**配置文件**：`config.json` 是运行配置的最低层，**不入 Git**（`.gitignore` 已忽略）；仓库只保留 `config.example.json` 模板。文件缺失时 `pipeline.load_config()` 只读回退到模板，不会自动复制或改写用户文件。需要自定义时手动复制：

```bat
copy config.example.json config.json
copy terms.example.txt terms.txt
```

`terms.txt` 是字幕转写热词表，可选；缺失时只是少了专名提示。

### 2.3 首次启动与模型下载边界

```bat
:: 推荐：双击 一键启动.bat（先做 2.4 的环境自检）
.venv\Scripts\python.exe run_server.py
rem 启动后打开 http://127.0.0.1:8000
```

- 服务首次启动会自动创建 `data/app.db`；`work/<任务ID>/` 在任务开始时创建；`browser_profile/` 在首次抖音抓取时创建；
- **只有本地 Whisper 字幕转写会在首次使用时自动下载模型**：`large-v3-turbo` 由 faster-whisper 按需下载到 `models/`（`download_root`，同时设 `HF_HOME=models`）。代码默认 `HF_ENDPOINT=https://hf-mirror.com`（`setdefault`，可在启动前用同名环境变量覆盖）。下载不显示字节进度，界面只显示「本地模型准备中（首次运行可能下载）」；同模型/设备/精度组合在进程内复用；
- **CUDA / CPU 切换在 `config.json`**：`asr.local.device` 默认 `"cuda"`、`compute_type` 默认 `"float16"`；没有 NVIDIA GPU 或 CUDA 初始化失败时改为 `"device": "cpu"`，`compute_type` 用 `"int8"`（非 cuda 时的代码缺省值）。CUDA 依赖锁定依赖里的 `nvidia-*-cu12` 轮子，`asr_backends._setup_cuda_dlls()` 会把它们的 `bin` 目录加入 DLL 搜索路径；显卡驱动版本不在仓库锁定范围内。改设备或模型会重新加载模型；
- **说话人分离模型不会自动下载**：必须把 `models/diarization/segmentation.onnx` 与 `models/diarization/embedding.onnx` 手动放置到 `models/diarization/`（默认路径见 `config.example.json` 的 `diarization.segmentation_model` / `diarization.embedding_model`，本地 `config.json` 可覆盖）。仓库和代码里没有这两个文件的下载逻辑；缺失时该任务的说话人分离降级为「说话人分离失败（已跳过）」，其余模块继续；
- 画面文字转写的 RapidOCR 模型随 `rapidocr-onnxruntime` 依赖包提供，不需要单独下载；画面语义转写是云端 API，不下载本地权重；
- `data/app.db`、`work/`、`models/`、`browser_profile/`、`.venv/` 都不入 git（`.gitignore` 已排除），新机器必须重新生成或下载。

### 2.4 启动脚本与健康检查

`一键启动.bat` 只做自检和启动，**不会**创建虚拟环境、自动安装完整依赖、检查 Node 或检查模型。缺核心依赖时会提示先 `ensurepip`（若缺 pip）再用 `python -m pip install -r` 修复；配置缺失由运行时代理回退模板，不由 bat 复制：

1. `.venv\Scripts\python.exe` 是否存在（缺失时打印 `python -m venv .venv` 与 pip 安装命令并退出）；
2. `run_server.py` 是否存在；
3. 用该解释器 `import uvicorn, fastapi`（失败时打印按 `requirements.lock.txt` 安装的命令并退出）；
4. `where ffmpeg` / `where ffprobe` / `where curl`（只警告、不退出——缺少时对应功能会在任务里失败）；
5. 端口 8000 是否已有服务：已在运行就直接打开浏览器并退出；否则启动服务，4 秒后自动打开 `http://127.0.0.1:8000`；
6. 服务退出后打印退出码与三条排查提示（端口占用、config 缺字段/模型文件缺失、依赖版本不匹配）。

`GET /healthz` 返回 `{"service":"video-asr","status":"ok"}`，不读写数据库，供启动脚本识别本服务。端口已有监听时，只有该标识匹配才直接打开首页；其他程序占用或响应不符会明确报错退出。该检查不验证模型、ffmpeg 或外部平台是否可用。

### 2.5 插件安装与配对码流程

插件是未打包的 MV3 目录 `extension/`，只能手动“加载解压缩的扩展”，没有商店安装包：

1. 先启动本机服务（`http://127.0.0.1:8000`）；插件只请求本机地址；
2. Edge 打开 `edge://extensions`；Chrome 打开 `chrome://extensions`；
3. 打开「开发者模式」；
4. 点「加载解压缩的扩展」，选择仓库里的 `extension/` 目录（必须直接包含 `manifest.json`，不要选它的父目录）；
5. 打开视频信息提取台网页 → 设置 → 基础设置 → 「插件配对」→「生成配对码」。配对码只在该响应里显示一次，`GET /api/settings` 永不回传；重新生成会清空已登记 Origin 并轮换 Bearer，旧插件立即失效；
6. 点浏览器工具栏的插件图标 → 展开「插件配对」→ 粘贴配对码 → 「配对」。成功后提示「插件配对成功」，同一个码再次配对返回 403；未配对或配对失效时弹窗会自动展开「插件配对」并显示可操作提示（「请在下方输入新配对码并点击“配对”」），在重新配对前提交/重处理保持禁用；配对码错误时保持展开并显示错误；
7. 打开受支持的视频页（B站/抖音/YouTube 及其短链），插件读取当前标签页；选择全局处理设置（五预设或自定义）、按需勾选画面语义转写的云端费用确认（确认文案同时说明「本次处理方式将保存为全局默认设置」），再点「处理当前视频」；
8. 提交或复用成功后可用「打开视频信息提取台」跳到 `http://127.0.0.1:8000/?vid=<任务id>`。

插件与本机服务必须同机；未配对写请求返回 403「插件未配对」，配对后使用精确 `chrome-extension://` Origin + Bearer。**第二十七阶段已在 Edge 158 中完成真实加载与配对流程；Chrome、自然 Service Worker 回收与真实云端任务仍未验收**。

### 2.6 运行安全与开发边界

- 服务只绑定 `127.0.0.1`，**不得改为 0.0.0.0**；Host 仅允许 `127.0.0.1/localhost`，本机网页无鉴权，写请求拒绝非本机 Origin 与 `Sec-Fetch-Site: cross-site`，无 Origin 的本机 CLI 仍可用；插件例外必须通过精确插件 Origin（`chrome-extension://<32 位 a–p>`）+ Bearer 配对令牌。插件配对码由设置页生成、只在生成响应里显示一次，`GET /api/settings` 永不回传；服务器把它同时存为一次性校验副本与 Bearer 凭据。配对成功即原子删除校验副本，同一个码再次配对返回 403；Origin 格式非法时在消费码之前直接 403，不会烧掉用户手里的码；重新生成会清空已登记 Origin 并轮换凭据，旧插件立即失效。插件三个控制键（`extension_token` / `extension_origin` / `extension_pair_code`）只能由专用端点维护，通用 `PUT /api/settings` 一律 400。未配对写请求与预检 `OPTIONS` 的 403 也对格式合法的插件 Origin 回显 CORS 头（`Access-Control-Allow-Origin`/`Vary: Origin`/允许头与方法），插件能读到「插件未配对」而不是把它当成断网；只回显格式合法的插件 Origin（未登记同样回显，否则未配对插件读不到 403），普通未配对 GET 不因此获得放行，不用 `*`，非插件请求的响应头不变。**上述均为离线接口契约，真实插件配对流程未实机验收**；
- 本地导入仅接受明确的音视频扩展名；`/stream` 只返回 `work/<vid>` 内产物或 local 任务 source 授权的同一媒体文件，并按真实扩展名返回 `Content-Type`（mkv/flac 等不再冒充 `video/mp4`，未知扩展名回落 `application/octet-stream`）；`/cover` 只返回 `work/<vid>` 内封面；设置按键校验类型/长度，`api_base` 仅允许 HTTPS 或本机 HTTP；四项开关与 `task_preset` 的读取、合并、校验、写入由进程内锁串行执行，按合并后的最终组合拒绝「全关」与「无字幕转写却开分离」，非法组合不产生部分写入；只改密钥或模型不被历史非法组合锁死；设置页测试连接/获取模型使用输入框当前草稿密钥，空串或 `***` 回退已保存值，`__CLEAR__` 表示已清除、不得回退已保存密钥（只允许环境变量兜底）；
- 模型列表、AI 总结、画面语义与云端字幕转写共用 `app/http_redirect.py` 的同源重定向实现（最多 3 跳）：`Authorization`/`X-Api-Key` 只在同源跳转内保留，跨主机或 HTTPS→HTTP 降级一律拒绝并返回中文提示，不把凭据交给他方主机；
- 密钥使用 Windows DPAPI；不可用或加密失败时拒绝保存，绝不退回明文，短密钥只显示 `***`；
- 云端模型缺少 Key 时，用户指引只有两条：在设置页填写（DPAPI 加密保存），或设置受支持的环境变量 `DEEPSEEK_API_KEY`（AI 总结）/ `DOUBAO_API_KEY`（云端字幕转写）/ `VISION_API_KEY`（画面语义转写）。不要把密钥写进 `config.json`，错误文案也不会这样引导；
- 前端为静态文件，改完刷新浏览器即可；改 Python 代码需重启服务。

---

## 三、架构与数据流

单进程 FastAPI + 后台单 worker 队列：**任务之间严格串行；同一任务内按依赖就绪启动，但采用资源受限并行——本地字幕转写、本地分离、画面文字转写三个 CPU 重模块共用 1 个 CPU 许可（任一时刻只跑一个）；云端字幕转写的网络等待与画面语义转写请求不占许可，可与本地计算重叠（云转写回退本地时重新取许可）**：

```
POST /api/videos（按当前全局处理设置创建，只有重新处理才写任务局部覆盖）→ worker 队列（一次一个任务，同一 vid 去重）
→ pipeline.process（app/pipeline.py）：
   下载(ffmpeg/yt-dlp/抖音浏览器截获) → 探时长(>2h 进 awaiting_confirm 等确认)
   → 音频提取 ∥ 完整时间轴共享帧（I/O 型可并行；沿时间轴均匀抽样；字节完全相同的帧按 SHA-256 复用识别结果并保留各自时间戳，不做近似去重）
   → 输入就绪后启动：本地字幕转写 / 所需本地分离 / 画面文字转写抢占同一 CPU 许可（串行执行），
      云端字幕转写等待网络时不占许可（失败回退本地时重新取许可）；
      画面语义转写不占许可，可与上述本地计算重叠
   → 说话人证据命名（分离就绪后）→ 关键实体抽取(规则) → status=done
   → 后台线程：LLM 总结（无条件自动触发）→ SSE 通知前端
```

- **资源许可语义**：CPU 许可只有 1 个，本地字幕转写、本地分离、画面文字转写依次执行，绝不互相重叠；云端字幕转写的网络等待不持许可（云端转写与本地画面文字转写可重叠），但云转写失败回退本地时先重新取得许可，回退后的本地转写仍与本地分离、画面文字转写互斥；画面语义转写是网络型模块，不持许可。音频提取与共享抽帧是 I/O 型子进程，仍可并行。等待许可的模块在暂停/删除时立即放弃并退出（被放弃的 OCR/画面语义转写落 `cancelled`，不留 `running`/半成品）。
- ASR、OCR、画面语义转写、说话人分离分别独立计时并用线程安全的 `_Timings` 汇总；OCR 另记录真实等待 `ocr_wait_ms`、引擎初始化 `ocr_init_ms`、识别 `ocr_inference_ms`、时间轴位置总数/已完成/复用/构造实例数 `ocr_frames_total`/`ocr_frames_done`/`ocr_reused_frames`/`ocr_engines_initialized`（没有真实测量就不写这些键）；画面语义转写失败重试一次后降级，不使其他结果失败；豆包成功且有云端说话人标签时不跑本地分离，云回退本地后补跑；暂停/删除通过各模块检查点协作取消，最终 done 前仍统一检查。

- **队列协议**：`worker.submit` 对同一 vid 在队列中去重，重复提交不会重复执行；worker 取出任务时只执行 `pending/downloading/processing`，`done/failed/interrupted/awaiting_confirm/paused` 一律跳过，排队期间已被删除的任务（行不存在）直接丢弃、不重建也不广播；同一 vid 同一时刻至多一个执行实例，resume 的合法重新入队仍会执行（见第十六阶段契约）；`pipeline.process` 入口有同样的状态守卫；
- **暂停/继续**：`app/control.py` 协作式检查点（`_checkpoint` + ASR 段回调）。暂停用 `db.transition` 原子迁移到 `paused`，只允许在仍可运行时命中，不会覆盖 worker 已写入的 `done/failed`；`db.update` 的普通状态写（含 `pending/downloading/processing/done/failed/awaiting_confirm`）在数据库当前为 `paused` 时一律不覆盖，只有 `control.resume` 的条件 `transition` 才能解除 paused（内部 `_force_status` 逃生口仅用于重新处理准备失败恢复原状态）。已进入 pipeline 的任务在下一次检查点抛 `_Paused` 让出唯一 worker（不阻塞后续任务），pipeline 最终 `done` 写入前也做一次 `_checkpoint`，避免 done 覆盖刚落入的 paused。resume 只在 `paused` 命中后才写回运行态，并复用已有下载产物与音频；**resume 可能原地继续，也可能从头重新处理**：若暂停尚未让出（worker 还没到检查点）就 resume，则当前这一轮继续跑完；若已让出，则重新入队从头重新处理（下载/抽音频等已有产物会复用）。**快速 resume 不能洗白被取消的轮次**：共享抽帧、OCR、画面语义或分离因取消交出空结果时设置 `round_cancelled`，即使暂停标志已被 resume 清掉，本轮也在最终写 done 前抛 `_Paused` 让出，由已重新入队的下一轮完整重跑。删除任务仍在检查点以 `_Canceled` 正常取消。下载、抖音抓取、抽音频通过 `pipeline.run` 的 Popen 轮询接入检查点，暂停/删除会终止进程（抖音用 `taskkill /T` 清进程树）；ASR 通过 `should_stop` 在段间/云轮询中停止并抛 `ASRCancelled`，不回退；OCR 抽帧有超时与轮询取消、逐帧取消返回 `cancelled`，随后由 `_checkpoint` 转成正确的暂停/删除，不写半成品；
- **worker 自愈**：任务异常时「回滚 staging / 标 failed / 发布失败事件」三步互相隔离，任一步再次失败都只记录日志，worker 线程不退出；`worker.start()` 检测到线程已死会重新拉起，且 `worker.submit` 入队前也会调用 `start()`，保证死线程恢复后任务真正可达；
- **事件序号与进程标识**：`events.clear` 只释放缓冲、不再重置 seq；同一进程内同一视频 seq 单调递增，SSE 带 `after=<旧游标>` 重连不会漏事件。每进程生成一个 `events.STREAM_ID`，随 SSE 首帧 `snapshot.stream_id` 下发；重连可带 `stream_id`，服务端发现游标来自其他进程（`after` 为负、`after > 当前 seq` 或 `stream_id` 不匹配）时从 0 重放本进程缓冲，避免 `ready/extras` 等一次性事件永久丢失；前端在快照的 `stream_id` 变化时先清零本地游标，并把快照 `seq` 作为新游标（不再取 `Math.max`，否则新进程的低序号补发会被吞）；
- **结果安全**：写入走 staging——`result_backups` 表先备份旧结果，失败回滚，成功提交（`db.py` 的 `clear_results/backup_results/commit_staging/rollback_staging`）；任务已落 `done` 后，`has_staging`/`commit_staging` 抛异常只记录日志，不回滚备份、不改写状态、不删本轮新结果；worker 的失败收尾在任务已是 `done` 或本轮已标完整时直接返回，不把完成结果改写成 `failed`；`db.rebuild_video` 在重置 `pending` 的同一条条件更新事务里一并清空 `ALL_RESULT_TABLES` 与 `result_backups`，并重置 `ocr_status/vision_status` 为 `pending`、清空各自 error，重建后失败不会回滚出重建前旧结果；重处理/重建/回滚用 `videos.result_epoch` 推进轮次、`result_complete` 标记本轮是否完整，备份的 `epoch/complete` 决定恢复还是丢弃，归属判断不靠时间戳；`rollback_staging` 恢复出的 running 总结会像启动恢复一样收口（有旧 `overview` 恢复 `done`+中断 error，否则 `failed`），不会永久停在生成中；
- **重新处理**：任务级引擎覆盖（`videos.asr_backend_override`），复用已下载视频，不污染全局设置；
- **创建失败清理**：`POST /api/videos` 新建路径在元数据解析、元数据落库或入队任一步失败时删除刚插入的行再抛错，不留永久 `pending` 孤儿，第二次同链接请求重新创建；`force` 重建失败保留原任务并标 `failed`；畸形链接在落库前 400；同 `source` 命中的零网络复用路径不受影响（解析/封面/入队仍为 0 次）；
- **媒体成品完整性**：`extract_audio` 让 ffmpeg 写同目录临时 WAV，返回码为 0 后才用 `os.replace` 原子发布为 `audio.16k.wav`，失败/暂停/删除清理临时文件、不发布半截文件，只有已发布的成品会被复用；复用还要求音频 mtime 不早于当前视频文件（避免把上一轮音频配给新视频），`force` 重建会先删除旧音频；`download_generic` 要求 `returncode == 0`，只认真实媒体扩展名，优先采用 yt-dlp `--print after_move:filepath` 打印且确属真实媒体的路径，多候选无法确定时抛错；`.part`/`.ytdl` 与未知扩展名不算视频；
- **API 状态迁移原子性**：`continue/reprocess` 的「状态检查 + 切换」用单条条件 UPDATE（`db.transition`）完成，并发重复请求只有 1 个能命中并入队，其余返回 409；`force` 重建对运行中/暂停任务直接 409，`db.rebuild_video` 内部同样按状态条件更新，绝不改写正在执行的任务；
- **新一轮事件缓冲**：`continue/reprocess/force 重建` 在入队前调用 `events.clear` 释放上一轮 SSE 缓冲，seq 不回退（重连游标仍单调）；`reprocess` 清空后只发布新一轮的 processing 状态；删除任务用 `events.forget` 连同 `_recent` 与 `_seq` 一并清空；
- **总结缓存（三通道输入指纹）**：`POST /api/videos/{vid}/summarize?force=1` 无条件绕过缓存；缓存命中要求 `status=done`、有 overview、无 error，且 `scoring` 里的三通道计数 `segments_total/ocr_total/visual_total` 与 `input_digest` 都等于当前时间线；`input_digest` 是字幕转写/画面文字/画面语义三通道的条数、起始时间与文本（画面语义另含 `verbatim` 原文）的 SHA1，并混入总结 schema 版本 `SUMMARY_SCHEMA_VERSION`，因此“字幕转写段数没变、画面文字或画面语义被重新处理改写”也会正确失效；升级总结 schema（实体增加可选 `url`、实体类别扩为固定九类、实体身份改为 `(type, 名称)` 各是一次升级；当前 `SUMMARY_SCHEMA_VERSION` 为 `entity-unified-v4`）后，旧缓存的指纹必然不符并自动重生成。旧缓存缺 `input_digest` 一律重新生成；强制重生成失败时保留旧成功结果，只把 error 落库并返回 500；
- **后台总结三态与计时**：任务完成后后台线程先由 `db.start_summary` 持久化 `summaries.started_at`，再广播 `summary running`；同一 running 状态的重复标记不重置起点，页面刷新从 SSE 首帧快照恢复同一起点，不会重新触发付费总结。终态为 `done/failed/skipped`，`done` 后显示 `scoring.total_ms`（服务端实际测量），失败/跳过隐藏计时且不伪造成功。服务启动时 `recover_running_summaries()` 把遗留 running 改为可重试 failed；若 running 中包着上一轮成功内容，则恢复 done、保留旧结果并写入中断 error。手动生成占用锁时 `llm_summary.summarize_async` 返回 `{"status":"skipped","error":""}`，广播 `skipped` 而不是假报 `failed`；真实失败但 DB 仍保留上次成功总结（`done`+`overview`，仅 error 被覆盖）时，广播 `done`+`error` 而非与 `GET /summary` 矛盾的 `failed`。轮次栅栏：总结进入时钉住 `result_epoch`，reprocess/rebuild/delete 推进轮次后，旧轮次结果不得落库、不得广播终态、不得清空新轮次缓冲；陈旧手动总结返回 409，自动总结按 `skipped` 处理，在途 HTTP 请求本身不保证被取消。

- **实体单通道与多角色**：LLM 只输出 `entities`，工具是 `type=tool` 的实体；写库前按 `(type, 规范化名称)` 去重、合并字段并执行 term 门槛，`tools` 仅作兼容派生。同一名称承担不同角色时（如公司 DeepSeek 与模型 DeepSeek）各保留一条，不再按固定类型优先级只留一个；生成端遇到旧模型仍输出 `tools` 时保留已有 `ai`/`term` 角色，只在缺少 `tool` 角色时补一条并继承同名实体的证据、时间、分数与链接。`db.get_summary`/`db.get_timeline`/`src=ent` 搜索共用读时归并：旧 `tools` 里实体没有的名字补成 `tool`，被 `tools` 命中且没有显式 `tool` 角色的旧 `ai`/`term` 读时改回 `tool`，补出的实体用字幕/画面文字/画面语义定位真实时间点与原文证据；旧总结不需要重新生成就能消除重复。`SUMMARY_SCHEMA_VERSION="entity-unified-v4"` 只让下一次 summarize 重算。SSE 快照仍记录 `seq`，但只拦截早于快照的状态类事件；握手补发的 `ready/speakers/extras/deleted` 不会被误丢。

### 已固化的行为（无开关，勿再引入）

| 行为 | 说明 |
|---|---|
| 字幕转写引擎二选一 | 设置分区「字幕转写引擎」里选「本地字幕转写」（默认，底层 `large-v3-turbo` + `terms.txt` 热词；耗时随机器与视频长度波动，本阶段未做基准）或「云端字幕转写」（豆包云批处理轮询，无进度反馈） |
| 云端字幕转写失败固定自动回退本地 | 结果带 `fallback_from/reason`，任务行显示提示；本地失败则任务失败 |
| 自动总结无条件触发 | 任务完成后必触发后台总结，没有开关 |
| 联网检索预算 | 总结时最多 4 条来源、软时间预算 15s、单查询超时 8s；预算耗尽后不再发起新查询，单次 socket 超时按剩余预算收窄，但 DNS/连接/分次读取仍可能让总墙钟超出，**不是硬墙钟上限** |
| 处理时长显示 | `videos.started_at/finished_at` 由状态流转写入；耗时信息只由任务行承担——状态行（`.m`）里的总耗时 chip（进行中每秒跳动，暂停/等待确认也累计），以及独立的 `.job-stages` 阶段耗时区（位于操作按钮之前）；播放器下方 `#stageText` 只显示状态/阶段/错误 |
| 任务行阶段耗时术语 | 四个新术语：`本地字幕转写`（本地 ASR）、`云端字幕转写`（豆包 ASR，按任务实际 backend 切换）、`画面文字转写`（OCR）、`画面语义转写`（画面语义）；说话人分离沿用 `说话人分离`。耗时按「X分Y秒 / 不足一分钟 Y秒」显示，只列展示秒数大于 0 的阶段——原始值 ≤0、字段缺失与换算为 `0秒` 的极小正值都不渲染，整区为空时 `display:none` |
| 设置页五区 | 基础设置 / AI 总结模型 / 字幕转写引擎 / 画面转写模型 / 主题外观；豆包与画面语义转写配置按开关条件隐藏；豆包高级选项已移除；三类模型均有草稿测试连接 |
| 队列去重与状态守卫 | 同一 vid 队列中只保留一份；worker 与 `pipeline.process` 入口都只接受 `pending/downloading/processing` |
| 资源受限并行 | 本地字幕转写、本地分离、画面文字转写共用 1 个 CPU 许可、不互相重叠；云端字幕转写的网络等待不持许可（云端转写与本地 OCR 可重叠），云转写失败回退本地时重新取许可、仍互斥；画面语义转写网络请求可重叠；音频提取与共享抽帧并行；等待许可时暂停/删除立即退出，被放弃的 OCR/画面语义转写落 `cancelled` |
| 暂停让出 worker | 检查点抛 `_Paused` 释放单 worker；暂停用 `db.transition` 原子写 `paused`；`db.update` 任何普通状态写在 `paused` 时都不覆盖，最终 done 前也有 `_checkpoint`；resume 仅在 `paused` 命中后生效，可能原地继续或从头重新处理、复用下载产物；快速 resume 不会把已取消轮次的空结果落 `done`；暂停不阻塞后续任务 |
| 失败清理三步隔离 | 回滚 / 标 failed / 发事件任一失败都不终止 worker；`start()` 可恢复死线程，`submit` 入队前自愈启动 |
| 结果提交隔离 | 任务已落 `done` 后，`has_staging`/`commit_staging` 异常只记录日志：不回滚备份、不改写状态、不删本轮新结果；未到 `done` 仍走既有回滚+标 failed 路径 |
| 重建清备份 | `db.rebuild_video` 在重置 `pending` 的同一条条件更新事务里清空 `ALL_RESULT_TABLES` 与 `result_backups`；运行中/暂停命中 0 行时结果与备份都不动 |
| 结果轮次栅栏 | `videos.result_epoch` 在重处理/重建/回滚时递增，`result_complete` 只在真正 `done` 时置 1；`result_backups` 记录 `epoch/complete`。备份归属只看轮次与完整性，不靠时间戳：已完整轮次的残留备份在下次重处理时丢弃，只有未完成轮次才回滚；回滚推进 epoch 并作废旧轮次迟到写入 |
| 总结轮次归属 | reprocess/rebuild/delete 后，旧轮次的手动或自动总结不得落库、不得广播 `summary` 终态、不得清空新轮次 SSE；陈旧手动总结返回 409，自动总结按 `skipped` 处理。在途 HTTP 请求不会被取消，已发出的调用仍可能计费 |
| 创建失败不留孤儿 | 新建任务在解析/落库/入队失败时删除新行，二次请求重新创建；`force` 失败保留原任务并标 `failed`；同 `source` 复用路径仍零解析、零封面、零入队 |
| 媒体成品完整性 | 抽音频写同目录临时 WAV、返回码 0 后原子发布为 `audio.16k.wav`；下载要求返回码 0 且只认真实媒体成品；`.part`/`.ytdl`/未知扩展名不算视频 |
| 字幕转写回调失败即字幕转写失败 | 段回调（落库/SSE）异常由 `_emit_segment` 包装为 `ASRError`：中止字幕转写、保留异常链，云侧也不回退本地；`_post` 的读超时/响应类型异常统一收敛为 `ASRRequestError` |
| API 状态迁移原子性 | `continue/reprocess` 用条件 UPDATE 抢占，重复请求仅 1 个入队，其余 409；`force` 重建对运行中/暂停任务 409 |
| 总结 force 与三态 | 后台总结广播 `done/failed/skipped`；`summarize?force=1` 必重生成；缓存要求三通道计数与 `input_digest` 全匹配且无 error；失败保留旧成功结果；`done` 后右侧显示 `scoring.total_ms` |
| 总结解析与单次重试 | 解析优先最外层 JSON 对象，并要求非空 `overview`；完整对象前后夹带解释文字时不会误取内层片段；非法结构只重试一次，第二次仍非法按失败处理，不落 `done`、不覆盖旧成功总结 |
| 分层 Map 健壮性 | Map 的非法时间戳安全回退 0 秒；空对象、全空数组与空白摘要不计成功片；空结果或成功片不足一半时走三通道均匀采样（保留首/中/尾），不把空分层当有效总结 |
| 任务行选中态 | 选中判定只有一条：任务行 `data-id===current`。轮询的局部更新与全量重绘都调用同一 `syncJobActive` 同步 `.active` 与 `aria-current="true"`（其余行移除该属性），切换两个同状态任务不会残留旧高亮；选中状态不只靠颜色 |
| 中栏三视图职责 | tab 短名为「字幕转写 / 画面转写 / 关键实体」，较完整说明放在 `aria-label`/`title`（字幕转写：字幕正文与说话人 / 画面转写：画面文字与画面语义 / 关键实体：从总结中提取）。字幕转写是唯一显示说话人标签栏与「回到当前」的视图；画面转写把画面文字与画面语义合成统一时间轴；关键实体与右侧总结的实体同源。各视图独立保存搜索词、结果、滚动位置与空态，切换互不串状态 |
| 画面统一时间轴 | OCR 与画面语义按 `start` 归并，同起点先 OCR 后画面语义；每行带来源标签（画面文字/画面语义）与帧名，画面语义行另显示 `verbatim` 原文；点击行跳转到该时间点；OCR 块没有帧字段时显示「帧 —」 |
| 搜索按视图隔离 | 字幕转写→`src=asr`；画面转写→`src=ocr`（后端同时搜画面文字与画面语义，画面语义含 `verbatim`）；关键实体→`src=ent`；`src=visual` 只搜画面语义；`all` 覆盖三通道（不含实体）；切换/清空只影响当前视图 |
| 全局处理设置与重处理 | 网页与插件加载同一 `extension/presets.js`，固定五预设：字幕转写（ASR）、字幕图文（ASR+OCR）、画面理解（OCR+视觉）、访谈对话（ASR+OCR+说话人分离）、全量分析（四项全开）；其他合法组合派生为「自定义」。四项开关只存一套全局设置，新建与未定制任务跟随最新全局值；只有重新处理把当前选择写为该视频局部覆盖（`options_customized=1`），没有额外确认开关。重处理用原生对话框，默认任务有效选项与实际引擎，打开不提交；任务行不再有会写库的独立 OCR 开关 |
| 队列与模块状态 | 列表响应的队列总数和 `queue_position` 来自同一 FIFO 快照；pending 任务行显示「队列第 N 位」；本地引擎调用前显示模型准备提示；OCR/画面语义的等待中与处理中显示在独立 `#moduleStatus`，不覆盖主阶段、不伪造百分比；OCR 的 `pending` 只显示「等待中」且不带数字，`running` 才展示后端 `on_progress` 给出的真实等待/初始化/推理/帧计数 |
| 原生对话框与提示 | 重处理、说话人改名、删除使用原生 `<dialog>`；取消不发请求，删除确认后才 DELETE；普通创建/操作失败使用 warn toast；不再调用浏览器 prompt/confirm/alert |
| 总结运行态恢复 | `summaries.started_at` 持久化计时起点；SSE 首帧 `snapshot` 携带任务与总结状态；启动恢复遗留 running，旧成功总结不丢失 |
| 总结实体链接 | 关键实体面板与右侧总结共用 `entityChip` 渲染同一份 `summaries.entities`（类型固定九类，未知回退 `term`；工具是 `type=tool` 的实体，不再有独立工具清单）；实体 chip 是动作容器，每个实体带「链接 / 搜索 / 播放」三个矢量动作。链接动作只在完整 `http(s)://` 地址时打开官网；`javascript:`/`data:` 等伪协议、`/relative`、`#frag`、`//host` 与空值都退回 Bing 搜索。第二个动作始终用实体名搜索，第三个动作 seek 到实体 `t`。右侧总结同样不再渲染第二份工具清单 |
| 实体类别固定九类 | 总结实体 `type` 只接受 `person/company/ai/tool/term/game/music/media/resource`（人物/公司/AI/工具/术语/游戏/音乐/影视书籍/资料课程），未知类型一律回退 `term`；类别集合由后端固定枚举校验，不由 LLM 自由生成，也不做自动视频分类；该九类用于覆盖游戏解说、游戏入坑、音乐分享、学习、生活分享、科普等视频类型；前端 `ENTITY_TYPES`/`ENTITY_LABELS` 与样式类 `ent-<type>` 为新四类提供标签与配色；`SUMMARY_SCHEMA_VERSION` 为 `entity-unified-v4`，实体身份按 `(type, 规范化名称)` 去重、同名多角色分别保留，版本提升使旧缓存在下一次 summarize 时失效 |
| 实体身份与旧 tools | 同名实体只在同一 `type` 内合并（最高分、最早 `t`、第一个非空 `url`）；同一名称的 `company` 与 `ai` 等不同角色各保留一条；旧 `tools` 读时归并仍在 `get_timeline`/`get_summary`/`src=ent` 生效，并为补出的 `tool` 实体回填真实时间点与原文证据 |
| 设置原子校验 | 四项开关与 `task_preset` 的“读→合并→校验→写”由进程内锁串行；按合并后的最终组合拒绝全关与无字幕转写却开分离，非法组合不产生部分写入；只修改密钥/模型时不做组合校验，历史非法组合不会被永久锁死 |
| 凭据草稿三态 | 测试连接/获取模型使用输入框里的当前草稿密钥；空串或 `***` 回退已保存值，`__CLEAR__` 表示已清除、不回退已保存密钥（只允许环境变量兜底）；云端字幕转写测试与真实执行共用同一环境变量注入 |
| 抖音目标绑定与选流 | 只消费目标作品页面播放期间捕获的流，首页/推荐/广告命中被排除；输入作品与落地/记录作品不一致直接失败，不自动改绑；多视频候选优先由播放器 `src` 锁定，否则只接受时长相符或“唯一自带音轨的完整候选”两种可验证证据，无法确认时拒绝，不按体积猜；单条静音视频无独立音频时明确返回视频本身；音视频时长缺失或不一致拒绝拼接 |
| 暂停轮次收口 | 共享抽帧、OCR/画面语义、分离许可等待的取消统一落 `cancelled` 并让出 worker；快速 resume 清掉暂停标志也不能把本轮空结果落 `done`；`db.update` 的 `done` 写入在 `paused` 时不改 `stage/progress/finished_at`；运行期间用户改名优先于运行前快照 |
| 画面文字块连续性 | 相邻同文合并只允许连续采样位置；空帧、识别失败与低置信过滤后的空位置会打断块；取消时 `frames_done` 为真实已完成位置数，不固定为 0 |
| 深链与跨标签页轮次 | `?vid=` 按 timeline 判定存在性，不依赖最新 100 条列表；404 清除幽灵选中、`.active`/`aria-current` 与旧视图；其他标签页触发继续/重试/重新处理时，按阶段或终态→`processing` 的变化清空旧段、总结、实体与游标 |
| 媒体 MIME 与上游重定向 | `/stream` 按真实扩展名返回 `Content-Type`，未知为 `application/octet-stream`；模型列表、AI 总结、画面语义与云端 ASR 共用 `app/http_redirect.py`，只跟随同源重定向（最多 3 跳），凭据只在同源跳转内保留，跨主机/协议降级拒绝 |
| 搜索与封面边界 | `/api/search` 的 `%`、`_`、反斜杠按字面值匹配（先转义再 `ESCAPE '\'`），不把用户输入当 LIKE 通配符；`/cover` 占位 SVG 对平台名做 HTML 转义，抓取失败写 `videos.cover_failed_at` 并在 24 小时内直接返回占位图、不重复外呼，成功落库时清空该标记 |

---

## 四、文件清单与影响面（核心）

### 后端 `app/`

| 文件 | 作用 | 影响面 |
|---|---|---|
| `main.py` | 全部 HTTP API、启动迁移与任务/总结恢复、SSE 首帧快照；`/presets.js` 共用预设路由、`GET /api/providers` 服务商预设；`POST /api/settings/models` 模型列表代理（草稿 `api_base`/`api_key` 优先，空值或掩码回退已保存/环境变量，`__CLEAR__` 不回退已保存密钥，经 `http_redirect` 只跟随同源重定向最多 3 跳且 Authorization 只在同源跳转内保留，20 秒、2 MB、500 个上限，只返回列表不落库）；列表队列位次；TrustedHost/本机 Origin 防护、媒体导入与 stream/cover 路径校验、`/stream` 按真实扩展名返回 MIME、设置类型与 api_base 校验；设置读写用进程内锁串行并按合并后的最终组合校验，测试端点按空/掩码/`__CLEAR__` 三态处理草稿凭据；原子状态迁移（重新处理写 `options_customized=1`，新建按全局设置）、总结 force/三通道缓存指纹校验；`/api/search` 的范围语义（画面范围含画面语义与 `verbatim`；`src=ent` 搜固定类别总结实体），查询词先转义 `\`/`%`/`_` 再以 `LIKE ... ESCAPE '\'` 按字面值匹配；`/cover` 占位 SVG 对平台名 HTML 转义，抓取失败写 `cover_failed_at` 做 24h 负缓存、成功清空；SSE 用 `events.subscribe_async` 的 `asyncio.Queue` 异步消费，不再轮询阻塞队列；删除任务时依次清理 `events`/`control` 与 `llm_summary.forget_lock`；SSE 快照带进程级 `stream_id`，旧游标/跨进程游标从 0 重放；旧版 B 站 source 按 `(BV/av 号, 分P)` 精确复用；新建任务的失败清理（解析/落库/入队失败删除新行，`force` 失败保留原任务并标 failed）；手动总结的轮次校验（轮次已推进返回 409，`_ensure_summary_round` 复核后再返回结果） | 所有接口契约与安全边界；改路由/响应字段必须同步 `web/app.js`；实体类别固定为九类，不在路由里自由生成类别；删除失败清理会让任务永久停在 `pending`；`__CLEAR__` 不得被当成“沿用旧密钥”；LIKE 转义必须覆盖字幕/画面/画面语义所有范围；封面负缓存不得阻塞超过 24h 后的重试 |
| `pipeline.py` | 单任务依赖调度与资源受限并行：本地字幕转写/本地分离/画面文字转写共用 1 个 CPU 许可串行，云端字幕转写网络等待不持许可但回退本地时重新取许可，画面语义转写网络请求重叠；OCR 的 `ocr_status` 从 `pending` 到 `running` 按“取得许可并实际开始识别”切换，`on_progress` 真实计数透传为 `ocr_progress` 事件并把 `ocr_wait_ms` 等指标落进 `stage_timings`；共享音频与完整时间轴抽样；Popen 超时与取消、各分支降级、线程安全阶段计时；暂停/删除发生在共享抽帧或模块取消时统一落 `cancelled`，快速 resume 不清空取消标记、不落 done；最终 done 前检查点、单次 done（同时把本轮标为完整）、自动总结三态与轮次校验（旧轮次不广播、不清缓冲）；`extract_audio` 临时 WAV + 原子发布并校验音频不早于视频，`force` 重建丢弃旧音频；`download_generic` 校验返回码与真实媒体成品；抖音只下载目标作品流，音视频按时长校验同源，多候选无法确认时拒绝；`taskkill` 非零退出退回单进程清理，`run` 遇任意异常都先收尾子进程 | 任务全生命周期；许可等待不得破坏 `_Paused/_Canceled/ASRCancelled` 与 staging 契约；云回退本地不得绕过许可；不得把 `.part`/`.ytdl` 当成品，也不得让失败/取消留下半截 WAV 或旧音频；`done` 后才算完整轮次；抖音不得按体积猜流 |
| `db.py` | SQLite 单文件库：9 张表 schema、`init()` 旧库自动迁移（补列，含 `videos.options_customized`/`videos.cover_failed_at`/清废止设置键）、staging 备份回滚、设置读写（密钥 DPAPI 加密）、RETIRED_SETTING_KEYS；`update`/`transition` 条件状态写（`done` 写入在 `paused` 时不改阶段/进度/完成时间）、`rebuild_video` 状态守卫并在同一条条件更新事务里清空结果与 `result_backups`、重置 `vision_status/vision_error`、`RUNNABLE_STATUSES`/`BUSY_STATUSES`；`result_epoch/result_complete` 轮次状态与 `result_backups.epoch/complete` 归属判断（不靠时间戳）；`rollback_staging` 把恢复出的 running 总结收口为可重试终态；`start_summary` 的 `expected_epoch` 校验、`save_summary` 的轮次写入栅栏与进程内 `_summary_rounds` 登记；旧 `tools` 读时归并共用字幕/画面文字/画面语义定位真实 `t` 与证据；总结 started_at 持久化与 running 启动恢复 | **数据契约中心**：`summaries.entities` 的 `type` 按固定九类消费，未知回退 `term`，身份按 `(type, 名称)` 去重；改表结构必须走 init() 迁移，绝不重建表；`cover_failed_at` 只服务封面负缓存，不参与任务状态；恢复 running 不得丢旧成功总结；重建不得留下可回滚出旧结果的备份；旧轮次的总结写入与迟到结果必须被轮次栅栏拒绝 |
| `asr_config.py` | 三层配置合并：任务级覆盖 > 数据库设置 > config.json（仅覆盖用户显式保存过的键） | ASR 行为；`_SETTING_MAP` 增删键须同步 db 设置与前端 |
| `providers.py` | AI 总结服务商固定 11 个预设（DeepSeek、Kimi（Moonshot）、智谱 GLM、阿里百炼、硅基流动、MiniMax、火山方舟、百度千帆、阶跃星辰、讯飞星火、OpenAI 兼容自定义），只含 `key`/`id`/`name`/`label`/`api_base`/`default_model` 与可编辑标记；DeepSeek 默认 `deepseek-v4-pro`、Kimi 默认 `kimi-k3.1-pro`，其余静态默认均可编辑 | 服务商下拉与首次默认；默认模型只是静态初始值，不是实时清单；新增预设须同步前端文案与契约测试，预设内不得放密钥 |
| `worker.py` | 单线程任务队列：vid 去重、FIFO `pending_ids()` 快照、入口状态守卫、异常清理三步隔离、`start()` 死线程恢复、`submit` 入队前自愈启动线程；`resume` 成功后无条件重新入队（去重兜底），`_Paused` 让出后不阻塞后续任务，paused 时不标 failed；任务已 `done` 或本轮已完整时异常收尾只记录日志、不改写状态；`done` 后提交失败残留的备份属于完整轮次，下次 `_prepare_staging` 会按轮次丢弃而不是恢复 | 并发模型（一次一个任务）；重复 submit 不重复执行；位次与总数必须共用快照；staging 收尾失败不得把 `done` 改写成 `failed`，失败收尾也不得回头污染完成结果 |
| `control.py` | 暂停/继续/取消的协作式控制：非阻塞 `is_paused`、暂停标志清理；`pause/resume` 用 `db.transition` 原子迁移，resume 仅在 `paused` 命中后生效 | 暂停语义；普通状态写（含 done/failed）不得覆盖 paused，pause/resume 不得覆盖 done/failed |
| `events.py` | 每视频事件流（内存队列），SSE `/events` 的实时事件数据源；同步 `subscribe()` 保留 `queue.Queue` 旧接口，SSE 用 `subscribe_async()` 返回 `asyncio.Queue`，`publish` 在任意线程经 `loop.call_soon_threadsafe` 投递、队列满时丢旧保新；seq 单调递增（`clear` 不重置，`forget` 连 seq 一并清空），`STREAM_ID` 标识当前进程 | 前端实时更新依赖 status/stage/segment/speakers/extras/cover/ready/ocr/ocr_status/ocr_progress/vision_status/done/summary/deleted；首帧 snapshot 由 `main.py` 生成且不占 seq；重连游标；事件循环关闭时投递失败不得影响发布方 |
| `http_redirect.py` | 同源 HTTP 请求共享实现：`url_origin` 统一 `(scheme, host, port)`，`next_redirect_request` 按 3xx 语义重建请求（301/302/303 转 GET 时丢弃 body 头），`open_same_origin` 手动逐跳跟随重定向，跨 scheme/host/port 或协议降级抛 `RedirectRefused`，超过上限抛 `TooManyRedirects`；先灌满 `redirect_dict` 阻止 urllib 自动跟随 | 模型列表、AI 总结、画面语义与云端 ASR 共用的安全边界；凭据（`Authorization`/`X-Api-Key`）只随同源跳转保留；改规则必须同步四类调用方与重定向测试 |
| `llm_summary.py` | 总结生成：SYSTEM_PROMPT、prompt 构建（含截断）、联网检索调用、分层总结降级；实体类别固定九类（`person/company/ai/tool/term/game/music/media/resource`），`type` 只接受该集合、未知回退 `term`，prompt 只给固定枚举并要求“同名同类型去重、同名不同角色分别输出”；实体 schema 为 `type/name/context/evidence/t/score` 加可选 `url`，分层 Map 的实体候选把 `url` 一并传给 Reduce，并把 Map 实体用于联网检索查询（公司/模型/工具优先，中英文都收，不再只从规则实体取英文名）；`SUMMARY_SCHEMA_VERSION` 固定为 `entity-unified-v4` 并混入 `input_digest`；工具不再是独立字段，`tools` 只是 `type=tool` 实体的派生兼容视图；同名同类型实体按规范化名称合并（最高分、最早 `t`、第一个非空 `url`），同名不同角色保留，泛化名词 term 有上下文门槛且 term 最多 4 条；短 ASCII 实体的 token 校验使用保留空格/标点的原文，evidence 等于名字也不能跳过原文校验；`input_digest` 计算 ASR/OCR/画面语义三通道条数、时间、文本与画面语义原文的 SHA1 供缓存校验；`_call_llm` 经 `http_redirect` 只跟随同源重定向（最多 3 跳），Authorization 只在同源跳转内保留；`summary_lock` 按视频串行化手动/自动总结，`forget_lock(vid)` 在删除任务时移除已空闲的锁登记（幂等，在途调用继续持有原锁）；`summarize_async` 锁忙返回 `skipped`、旧轮次或已删除任务返回 `skipped`、真实失败返回 `None` 并落库；`summarize` 进入时钉住本次尝试的结果轮次；`_parse_llm_json` 最外层对象优先、`_parse_summary` 要求非空 `overview` 并单次重试；Map 非法时间戳回退 0、空分片不计成功；`scoring` 记录三通道计数、字符数与分段耗时 | 总结质量与费用；`sources` 字段含检索 URL；调用方必须按 `status` 区分跳过与失败；缓存规则与实体 schema 变更须同步 `main.summarize` 并升级 `SUMMARY_SCHEMA_VERSION`，否则旧总结会被误判为命中；轮次作废不取消在途请求；跨主机重定向不得携带密钥；`forget_lock` 只清空闲登记，不得误删他人正在持有的锁 |
| `entity_merge.py` | 实体归一化纯函数：按 `(type, 规范化名称)` 合并同名同角色实体（最高分/最早 t/第一个非空 url）、同名多角色分别保留、旧 tools 补成 `type=tool`、旧 ai/term 读时改回 tool（已有显式 tool 角色时不改写）、生成端保留 ai/term 角色只在缺 tool 时补一条并继承同名证据/时间/分数/链接、泛化 term 门槛；`llm_summary`、`db`、`main` 共用 | 实体/工具单一数据源；旧数据读时归并不写库；生成端不吞同名多角色；不新增依赖，不发网络请求 |
| `websearch.py` | Bing 检索（cn.bing.com）+ 预算控制；标题/URL 有效但摘要缺失的结果仍保留；单次查询超时按剩余软预算收窄，预算耗尽不再发起新查询（DNS/连接/分次读取仍可能让总墙钟超出，不是硬上限） | 检索质量与延迟；不因缺摘要丢来源，也不虚构硬超时 |
| `metadata.py` | 平台识别（按主机名后缀，不误判路径/参数中的平台名）、分享文案解析（URL 遇中文即截断）、标题清洗、封面、从成片抽封面帧；B 站规范化只认视频路径或 `bvid/avid/aid` 参数，搜索页不当作视频，保留参数只有 `p`/`t`，空值参数丢弃；`bilibili_identity()` 返回精确 `(BV/av 号, 分P)` 供旧 source 查重；封面按需抓取只允许公网 http(s)、手动逐跳校验重定向、5MB 上限、`image/*` 校验并用 Pillow 重编码为 JPEG | 导入体验；B 站同一视频不因旧版 `id/v/list` 参数产生第二个 source；封面抓取安全边界；不写任意远端字节 |
| `secretbox.py` | Windows DPAPI 加密；不可用/失败拒绝保存，密文不可解时返回空并告警，历史非字符串数据不崩 | 密钥安全；换机器数据库密钥不可解；不得退回明文 |
| `diarize_cli.py` | 分离子进程入口（避免 GIL 卡死主进程） | 分离功能 |
| `vision_understanding.py` | OpenAI 兼容画面语义模型分批抽帧理解；默认最多 24 帧/4 批（从完整抽样中按时间均匀选取并保留首尾）、`max_tokens` 有上限；缺地址/密钥直接 skipped 且不发请求不重试；帧名白名单、本地时间戳回填、一次重试与取消；HTTP 调用经 `http_redirect.open_same_origin`，Authorization 只在同源跳转内保留 | 画面语义证据；不得直接替代 OCR 或伪造时间；未入选帧仍保留在本地时间轴；跨主机/协议降级不得带走密钥 |
| `speaker_names.py` | 根据明确字幕转写证据解析说话人姓名；低置信度/无原文证据拒绝 | 只影响界面标签，总结不消费 |

### 根目录

| 文件 | 作用 | 影响面 |
|---|---|---|
| `asr_backends.py` | ASR 统一调度与固定回退；`should_stop` 支持本地段间/云轮询取消并抛 `ASRCancelled`（不回退）；回调落库失败即中止，请求异常收敛为 `ASRRequestError`，HTTP 层用 `ASRHTTPError` 保留状态码区分瞬时/永久错误；HTTP 提交与查询经 `http_redirect.open_same_origin`，`X-Api-Key` 只在同源跳转内保留；无公网 URL 时云端整段 base64 直传有 20MB 硬上限，超限抛配置错误走本地回退 | 字幕转写全链路；异常、回调与取消契约被 pipeline 消费；长音频不因直传撑爆内存；跨主机/协议降级不得带走密钥 |
| `ocr_frames.py` | ffmpeg 抽帧 + RapidOCR；超时/取消；`num_threads=2` 同时限制 Global/Det/Cls/Rec 的 intra/inter 线程；字节完全相同的帧按 SHA-256 复用识别结果并保留每个帧自己的时间戳；相邻同文只合并连续采样位置，空帧/失败/低置信过滤后的空位置打断块；取消时 `frames_done` 为真实已完成位置数；`on_progress` 上报等待/初始化/推理/帧真实计数 | 画面文字；`max_frames` 与 `num_threads` 是延迟/资源杠杆，第十八阶段不调默认值；只做完全相同帧复用，不做近似去重，不承诺提速比例；取消计数不补 0 也不补满 |
| `douyin_grab.py` | 抖音：Playwright 启动本机 Edge（`channel="msedge"`、`headless=False`）打开真实页面，用 `browser_profile/` 持久化登录态截获 DASH 双流，再由 `pipeline` 用 curl 下载、ffmpeg 合并；只给目标作品页面绑定媒体命中（首页预热期间的推荐/广告流不计入），输入作品与落地/记录作品不一致时写 `error` 并以退出码 2 失败，不改绑其他作品；`target_media_urls` 只返回目标作品的流，`video_src` 仅在目标页取得时保留 | 抖音下载；依赖 Edge 稳定版、可见桌面与 `browser_profile/` 登录态；无头环境或 Session 0 不适用；短链只在落地页确定目标，之后跳到别的作品也算失败 |
| `run_server.py` | uvicorn 启动入口 | — |
| `一键启动.bat` | 自检 `.venv` 解释器、`run_server.py`、`uvicorn`+`fastapi` 导入、`ffmpeg`/`ffprobe`/`curl`（仅警告）；通过 `/healthz` 校验 `service=video-asr` 区分本服务与其他 8000 占用者；核心依赖缺失时提供 `ensurepip` + `python -m pip install` 修复路径。随后启动服务并延迟 4 秒开浏览器。**不建 venv、不自动安装完整依赖、不检查 Node/模型**（**必须 GBK+CRLF**） | 启动体验；自检范围见第二节 2.4 |
| `config.example.json` | 入库的唯一配置模板：技术默认值（三层配置的最低层），ASR 模型/设备/热词文件、豆包参数、OCR 参数、画面语义默认节、分离模型路径、下载格式；模板不含真实密钥。本地 `config.json` 由它复制而来且不入 Git；`config.json` 缺失时只读回退模板，损坏时抛中文 `ConfigError` | 新机器从模板复制；被数据库中用户显式保存的设置覆盖；云端密钥只通过设置页（DPAPI 加密）或环境变量提供，不要求也不建议写进 `config.json` |
| `terms.txt` | ASR 热词表（专名，一行一个），`terms.example.txt` 为示例 | 字幕转写专名准确率 |
| `requirements.lock.txt` | 38 个直接依赖精确锁定（按 Python 3.12 / Windows 解析，含 CUDA 12 轮子、Playwright、sherpa-onnx、RapidOCR）；传递依赖未锁，由 pip 解析 | 环境一致性只能保证直接依赖；venv 与 uv 都装这一份，不新增未锁定直接依赖 |

### 前端 `web/`（原生 JS，无构建）

| 文件 | 作用 |
|---|---|
| `index.html` | 三栏布局：任务列表（左，状态筛选含「进行中/已完成/失败/已暂停」，平台下拉显示 B站/抖音/YouTube/本地文件）/ 播放器 + 三个结果视图（中，tab 短名「字幕转写 / 画面转写 / 关键实体」，完整说明放在 `aria-label`/`title`：字幕转写：字幕正文与说话人 / 画面转写：画面文字与画面语义 / 关键实体：从总结中提取）/ AI 总结（右，按钮「生成总结」，已有总结时「重新生成总结」）；播放器下方 `#stage` 的状态行 `#stageText` 只承载状态/阶段/错误（`role=status`，同区还有独立的实时徽标），独立 `#moduleStatus` 显示 OCR/画面语义等待中与处理中；重处理、说话人改名和删除均为原生对话框；右侧总结头含 `sumElapsed` 耗时 chip 与 `sumRefreshLabel`（未生成时「生成总结」、已有总结时「重新生成总结」）；设置弹窗含统一的全局「处理设置」区（五个预设 + 自定义四项开关，显示全局值与派生预设）以及基础设置 / AI 总结模型 / 字幕转写引擎 / 画面转写模型 / 主题外观（七套色块、默认初音绿）；AI 总结模型区为服务商 `select` + 模型 `select` + API 地址 + 「获取模型列表」+ 手动添加模型 ID；AI 总结密钥 `name="summary_api_key"`、豆包密钥 `name="doubao_api_key"`，两者 `autocomplete="current-password"` 且 label 分别为「AI 总结 API Key」「豆包 API Key」；导入链接框为 `type="url" inputmode="url" name="url"`，任务搜索 `#taskSearch` 与结果搜索 `#search` 为 `type="search"`、不带 `name` 且关闭自动填充；基础设置含联网检索与插件配对码入口，四项处理开关不再散落在基础设置或画面转写模型区；字幕转写引擎选项为「本地字幕转写 / 云端字幕转写」；画面转写模型区含本地 RapidOCR 模型信息与画面语义模型配置；说话人横向标签与改名；操作图标为内联 SVG sprite，品牌标识来自 `brand.svg`（favicon 与页头装饰图，空 `alt`，名称由 `h1` 文本提供） |
| `brand.svg` | 系统图标唯一构图来源：64×64 网格、圆角蓝色徽章、白色播放三角与双字幕线、无文字；网页经 `/brand.svg` 用作 favicon 与页头，插件四个尺寸 PNG 由它导出 |
| `app.js` | 全部交互：SSE 消费与实时渲染、任务 CRUD、播放器与字幕联动、设置读写（主题读取对旧 `accent` 值回退默认初音绿）、任务行总耗时 chip 与阶段耗时区（`jobStageTimings`/`jobStageHtml`，阶段耗时按「X分Y秒 / 不足一分钟 Y秒」显示，只列展示秒数 >0 的阶段并在轮询时内联刷新）、播放器状态行（状态/阶段/错误）、总结耗时计时、XSS 转义（`esc`/`safeUrl`）；实体 chip 统一由 `entityChip` 渲染（关键实体面板与右侧总结共用那份实现），实体分类由 `ENTITY_TYPES` 固定为九类（`person/company/ai/tool/term/game/music/media/resource`），`ENTITY_LABELS` 为九类提供中文标签（含游戏/音乐/影视书籍/资料课程），未知类型回退 `term`，样式类 `ent-<type>` 为九类分别配色；实体 `url` 先过 `safeUrl` 白名单，只有合法 `http/https` 才作为链接动作的 `href`，其余链接动作退回 Bing 搜索；实体 chip 是动作容器（链接/搜索/播放），整块不绑定 seek，三个动作的 aria-label 在写入属性时统一转义一次；三个结果视图各自持有 `viewState`（搜索词/结果/滚动/空态）并由 `renderTranscriptView`/`renderVisualView`/`renderEntityView` 渲染，`visualTimeline` 把 OCR 与画面语义按时间归并；字幕首/末缓冲同步 `syncPaneBuffers` 与严格居中 `centerActiveSubtitle`、说话人横向标签（重绘后焦点还给选中的 tab）、`?vid=` 深链（按 timeline 判存在性，404 清除幽灵选中与 `aria-current`）与任务行原链接；SSE 重连带 `stream_id`，快照 `stream_id` 变化时清零游标；其他标签页触发继续/重试/重新处理时由 `noteStreamStage` 清空旧段/总结/实体，并用 `/timeline` 全量恢复（含超过 1000 段）后从末尾续流；终态选中任务在无实时流时保留 12 秒低频列表探活；Esc 只收起真正展开的提示且不把焦点丢到 body；任务行选中态由 `syncJobActive` 统一同步（局部更新与全量重绘共用，选中行 `aria-current="true"`）；共用五预设与全局处理设置、任务行 OCR 只读状态（不写 `videos.ocr_enabled`）、原生重处理/改名/删除对话框、FIFO 队列位次、独立画面模块状态（`renderModuleStatus` 区分 OCR `pending`/`running` 并展示后端给出的真实帧计数）、SSE snapshot 与持久化总结起点恢复；服务商/模型均为 `select`，服务商预设从 `GET /api/providers` 读取，切换只把 `api_base`/默认模型写入草稿，初始化保留已保存的自定义值；「获取模型列表」与测试连接才 `POST /api/settings/models` / `/api/settings/test*` 并提交当前草稿（含输入框里的 `api_key`），`ok:false` 原样 toast 且保留原下拉与当前模型，支持手动添加模型 ID，反馈只走 toast |
| `app.css` | 主题变量（七套强调色：初音绿/暖橙/天蓝/奶油黄/薰衣草/樱花粉/玫瑰红，深浅模式、浅主题深前景与 ≥4.5:1 对比度）、布局样式、设置卡片样式；`.field-inline` 让「手动添加模型 ID」输入框与「添加」按钮保持单行、不换行、不额外占行；字幕卡边界（`#pane` 为唯一纵向滚动者、`min-height:0`、`.pane-buffer`、长文本换行）；任务行阶段耗时区（`.job-stages` 可换行、`min-width:0`、`:empty` 隐藏，`.job-stage` 可断行）；画面来源/帧名标签（`.src-tag`/`.frame-tag`）、总结耗时 chip（`.chip-elapsed`，实时态用强调色）；说明与保存/测试提示使用浮层或状态浮层，不占文档流、不改变卡片高度 |

### 视频信息提取台插件 `extension/`（Manifest V3）

| 文件 | 作用 |
|---|---|
| `manifest.json` | Chrome/Edge MV3；仅 `tabs/storage`，本机地址与 B站/抖音/YouTube 及其短链主机（`b23.tv`/`bili2233.cn`/`youtu.be`）的 `host_permissions` 与 `content_scripts.matches`；`icons` 与 `action.default_icon` 按 16/32/48/128 指向 `icons/brand-*.png`；无自动提交、无定时轮询 |
| `icons/brand-16.png` / `brand-32.png` / `brand-48.png` / `brand-128.png` | 由 `web/brand.svg` 导出的真实位图插件图标（16/32/48/128 像素），供 `manifest.icons`、`action.default_icon`、扩展管理页与工具栏使用；`.gitignore` 用 `!extension/icons/*.png` 放行该目录 PNG |
| `sites.js` / `content.js` | 抖音/B站/YouTube 规范化链接与当前视频读取；测试覆盖的 URL 变体须与 Python `metadata.normalize_url` 逐项一致（B站 BV/av、b23/bili2233、抖音 video/note/`modal_id`/`v.douyin`、YouTube watch/shorts/embed/live/youtu.be/nocookie），只保留定位视频所需参数；B 站只保留 `p`/`t`、空值参数丢弃、BV 号固定 10 位、搜索页返回空；不判断内容类别、不自动提交 |
| `presets.js` / `popup.*` | 标题「视频信息提取台插件」；五预设（字幕转写 / 字幕图文 / 画面理解 / 访谈对话 / 全量分析）加 `custom` 自定义派生、四开关（字幕转写 / 画面文字转写 / 画面语义转写 / 说话人分离）、成本提示、显式处理/重新处理与插件配对；打开时读取本机全局处理设置，选择在点击前只是草稿，点「处理当前视频」才保存全局并创建任务，重新处理才写该任务局部覆盖；执行摘要按开关列出模块名，全关时显示「未选择处理项」；按复用状态决定是否显示「按新配置重新处理」；画面语义转写被勾选时用弹窗内联云费用提示与确认勾选框（未勾选则禁用提交，成功后重置、不写存储），确认文案同时说明「本次处理方式将保存为全局默认设置」，不再调用浏览器原生 `confirm`；未配对/配对失效（401/403 或对应中文错误）时自动展开「插件配对」、显示可操作提示并在重新配对前保持提交/重处理禁用，配对成功清除该状态，配对码错误保持展开；最近任务 id 与预设显示缓存持久化，重开以本机全局设置为准且不自动提交；短链页面用支持主机清单识别，内容脚本缺失时提示刷新；配对按钮请求中禁用、防双击，设置读取用代次 `settingsGeneration` 丢弃配对前的在途响应；提交/重新处理等待另有 45 秒上限（插件后台响应超时）；通道级重连后首次成功可能以 `reused` 返回：若该任务处于运行态，提示「已提交任务 …，可关闭插件，本机继续处理」，已结束任务仍保留重新处理入口；提交成功提示可关闭插件、本机继续处理；成功复用或提交后可打开视频信息提取台任务深链 `?vid=<id>` |
| `popup.css` / `popup.html` | 弹窗视觉与视频信息提取台共用浅色设计令牌（颜色/间距/字号/圆角/控件高），内容按 `.card` 分组（标题、处理方式、付费确认、动作、状态、插件配对），360px 宽且不横向溢出；画面语义云费用提示与「我已知晓」确认勾选框在卡片内联展示，确认文案包含本次保存为全局默认设置，不依赖浏览器原生对话框；配对区有独立 `#pairStatus`（`role="alert"`）错误提示，长文本换行；状态条按 `data-tone` 区分 error/ok/info，长文本换行不省略；按钮/输入有 hover、focus-visible、disabled 与减少动效规则，标记无内联样式；标题区显示 `icons/brand-32.png` 同一品牌标识（装饰图空 `alt`，名称由标题文本提供） |
| `service-worker.js` | 读取插件存储中的配对令牌并调用本机 API；每次请求用 `AbortController` 设 40 秒上限，超时/断网/未配对/HTTP 错误映射为中文可操作提示，HTTP 状态码随错误回传（401/403 供弹窗展开配对区）；注册 `onConnect` 接收弹窗的保活端口（只保活、不承载业务结果，断开不产生未处理异常）；徽标 `OK`/`ERR` 写入失败只记录，不阻断 `sendResponse`；任务状态始终由本地服务保存 |

**超时语义**：两层超时按来源命名——`本机服务响应超时（40 秒）`是插件 `service-worker.js` 等待本机 API 的客户端上限（后端 yt-dlp 元数据解析自身超时约 25 秒），到点即中止本次 fetch，不取消服务端可能已开始的任务；`插件后台响应超时（45 秒）`是弹窗等待后台消息的上限。超时只恢复按钮可用性，不绕过四开关合法性校验。**这些数值只在离线测试里验证了接线（测试把定时器压缩到毫秒级），真实 40/45 秒计时与 MV3 Service Worker 生命周期未实测。** 第十七阶段新增的弹窗保活端口只用于降低等待期间后台被回收的概率，不改变这两个上限；端口在真实 MV3 中能否阻止回收、何时被断开，同样没有实机证据。

### 测试 `tests/`（离线回归：不发起外呼、不产生云端费用、隔离临时库；本机回环仅用于本地夹具；禁止隐式访问默认 `data/app.db`；数量以命令输出为准）

2026-12-01 第二十四阶段（服务商与模型选择包）后使用带包初始化的标准命令实测 `unittest discover`：当时本机 **786 项通过、0 失败**，输出无 `[offline-guard]` 拦截记录；第三十六阶段（全项目可靠性修复，含最终复审补记）后同一命令实测 **1002 项通过、0 失败**（`Ran 1002 tests in 130.211s`）；第三十七阶段（外部审计修复收尾）后同一命令实测 **1024 项通过、0 失败**（`Ran 1024 tests in 136.471s`）。数量以最终命令输出为准（见本节命令）。**测试数量只代表离线自动化，不代表真实浏览器或云端验收**（见第九、十节与各阶段验证边界）。运行测试还需要 Node.js（`node` 在 `PATH` 上）：`test_extension*.py` 与 `test_frontend_behavior.py` 会在 Node `vm` 中执行生产前端/插件脚本，缺少 Node 时插件用例直接失败、前端行为用例跳过，不能据此声称全部通过。

| 文件 | 覆盖 |
|---|---|
| `test_reliability.py` | 重试二次失败回滚、成功提交、删除与磁盘清理异常、worker 异常兜底；轮次栅栏：重建开启新轮次、备份标记未完成并在回滚时作废、异轮次备份丢弃、`done` 后提交失败的残留备份不覆盖完整结果、旧轮次自动总结不广播不清缓冲、已删除任务不启动总结、旧库 ALTER 补列后保留回滚语义；第三十六阶段补充：回滚恢复的 running 总结收口、重建重置 `vision_status`、示例/本地配置模板完整性与明文密钥扫描、`run_server` 只绑回环 8000 与锁文件仍锁定直接依赖 |
| `test_worker_protocol.py` | submit 去重与自愈启动、worker/pipeline 状态入口守卫、失败清理三步隔离、`start()` 死线程恢复、`_loop` BaseException 兜底、pause/resume 原子迁移不覆盖 done、resume 无条件重入队、暂停让出、单次 done 写入、产物复用、events seq 单调；第三十六阶段补充：pipeline 已落 `done` 后异常不改写完成结果、完整轮次备份不被失败收尾消费 |
| `test_api_lifecycle.py` | `continue/reprocess` 并发重复请求仅 1 个成功入队、`continue` 回滚残留 staging、`force` 重建运行中任务 409 与清 SSE 缓冲、`events.forget` 清 seq、`db.update/transition` 仅传 status 的 SQL 正确性、`db.update` 任意状态写不覆盖 paused、后台总结 done/failed/skipped 与 done+error 保留广播；第三十六阶段补充：`snapshot.stream_id` 随进程变化、旧游标超前/跨 `stream_id` 从 0 重放、`done` 写入被暂停保护时阶段/进度/完成时间也不改写；第三十七阶段补充：`subscribe_async` 返回 `asyncio.Queue`、队列满丢旧保新、退订后不再投递，同步 `subscribe` 旧接口仍可用 |
| `test_summary.py` | 三通道输入指纹缓存：正常命中、ASR 段变化、OCR 内容变化（段数不变）、画面语义内容变化、画面语义条数变化均失效，旧缓存缺 `input_digest` 一律重生成，`force` 绕过缓存，失败保留旧成功结果；`summarize` 落库 `ocr_total/visual_total/input_digest`；三通道条目/字符阈值触发分层、Map 覆盖字幕转写/画面文字/画面语义、Reduce 28000 字硬上限、纯画面语义总结、降级采样保留首中尾；解析最外层 JSON 优先、非空 `overview` 校验、非法结构单次重试后仍失败不落 done、空 Map 结果降级均匀采样；总结轮次栅栏：陈旧手动总结 409 且不落库、旧轮次尝试不能覆盖新轮次、in-flight 结果在轮次推进后丢弃、当前轮次仍可正常落库；第三十六阶段补充：同名同类型去重、同名不同角色保留、旧 `tools` 不吞 `ai/term` 只补 `tool` 角色、prompt 按类型去重、旧 `tools` 实体回填真实时间/证据、短 ASCII 证据必须命中原文 token、旧 `tools` 跨字幕/画面文字/画面语义取最早证据、分层检索查询来自 Map 实体、LLM 同源重定向保留密钥且跨主机拒绝、302 转 GET 丢弃旧 body 头；第三十七阶段补充：`forget_lock` 清除空闲总结锁且重复调用幂等，不误删在途锁 |
| `test_summary_async.py` | `summarize_async` 锁忙返回 `skipped` 与真实失败 `None` 的可区分契约；旧轮次结果/失败按 `skipped` 返回且不落库、已删除任务不发起调用 |
| `test_asr_dispatch.py` | 异常收敛与回退、回调失败即中止、本地/云端 should_stop 取消且不回退；第三十六阶段补充：云端查询 401/403 等永久 4xx 立即失败回退、仅 408/425/429/5xx 与无状态码网络错误重试、429 重试后仍可成功；第三十七阶段补充：云端 `_post` 经共享 `http_redirect` 只跟随同源重定向并保留 `X-Api-Key`、跨主机/端口重定向拒绝且不泄漏密钥 |
| `test_process_cancellation.py` | pipeline.run 正常/超时/取消/进程树清理、下载与抽音频检查点、ASR/OCR 暂停删除语义；第三十六阶段补充：checkpoint 抛非取消异常也收尾子进程、`taskkill` 非零退出退回 terminate、force 重建丢弃上一轮音频、旧音频不复用、共享抽帧删除即取消、抖音只下载目标作品流/非零 curl 分片丢弃/音视频时长不符拒绝合并/多候选拒绝按体积猜 |
| `test_ocr_frames.py` | 真实 Python 子进程输出契约、ffprobe/ffmpeg 超时与清理、抽帧/逐帧取消、兼容采样器保留全部帧（不做近似去重）、旧调用兼容；第十八阶段补充：SHA-256 完全相同帧复用并保留各自时间戳、真实 `init_ms`/`inference_ms`/`frames_reused` 指标、`on_progress` 每完成一个时间轴位置回调（含失败帧后与回调异常不破坏结果）；第三十六阶段补充：相邻同文只在连续位置合并，空帧/失败/低置信空位置打断块，取消时 `frames_done` 为真实完成数 |
| `test_security_api.py` | ASGI Host/Origin 行为、本地媒体导入与 stream/cover 路径、设置类型/api_base、DPAPI 失败与短密钥掩码；插件配对码一次性消费、错误 Origin 不消费、重码并发仅 1 成功、新码轮换旧凭据、设置读不回传配对码、通用 PUT 拒绝插件控制键、非 ASCII 码 403；未配对写请求与预检 OPTIONS 的 403 回显精确插件 Origin 的 CORS 头，普通网页 Origin 与未配对 GET 不被放行；`GET /api/providers` 不含密钥材料、模型列表非法 `api_base` 不联网不写库、错误响应不回显密钥；第三十六阶段补充：四项合并后校验且非法组合不部分写入、历史非法组合不阻塞无关保存、并发部分保存/清除与密钥写入串行、OCR 开关不能关闭最后一个通道、测试端点三态凭据、`/stream` 扩展名 MIME、模型列表同源重定向逐跳校验与跨主机拒绝、302 转 GET 丢弃旧 `Content-Length`（含本机回环实测）；第三十七阶段补充：`/cover` 占位 SVG 转义异常 `platform`（不出现可执行标签）、删除任务调用 `llm_summary.forget_lock` |
| `test_stage_timings.py` | 旧库观测字段迁移、并行流水线各阶段耗时非负且落库、列表/时间线返回对象 |
| `test_ocr_status.py` | OCR running/partial/failed/skipped 状态、事件与原因独立字段、回退警告不被覆盖 |
| `test_metadata_urls.py` | 平台识别只看主机名、URL 遇中文截断、标题清洗；第三十六阶段补充：B 站旧 `id/v/list/avid` 参数不改变身份、分P 归一、搜索页不被当成视频、与插件 `sites.js` 的 `p/t` 与空值参数规则一致 |
| `test_web_contracts.py` | `NamingContractTest` 锁定 tab 短名与 `aria-label`/`title` 说明层、设置分区「字幕转写引擎/画面转写模型」与引擎选项、状态文案与「进行中」筛选、平台显示 B站/抖音/YouTube/本地文件、总结按钮切换，并断言退役旧称不在页面/脚本出现；前端请求代次守卫、SSE 事件隔离、错误体解析（静态契约断言）、`?vid=` 深链只消费一次且校验 12 位十六进制、任务行原链接仅 http(s) 且转义/新标签/不触发行选中、字幕 pane 为卡片内唯一纵向滚动者且首/末段用“半视口减半行高”动态缓冲，顶/底边界也完整居中；`PanelViewContractTest` 锁定三视图业务标签与各自 `viewState`/渲染入口、切面板恢复各自搜索词与滚动并隐藏「回到当前」、画面时间轴按 start 归并并显示来源/帧名、总结计时只在 running 跳动且 done 显示 `scoring.total_ms`；画面视图区分 pending/失败/部分/关闭/空态；`test_stage_timings_live_on_the_task_row_not_in_stage_text` 锁定阶段耗时只存在于任务行（`.job-stages` 局部内联刷新），`#stageText` 只拼状态/阶段/错误且无引擎名、总耗时、阶段耗时与 `title`；服务商/模型契约：`api("/api/providers")` 是预设唯一来源、`/api/settings/models` 只出现在点击处理器中且用 `POST` 发送当前草稿、`ok:false` 的具体错误转 toast、手动添加进入下拉、链接框 `type="url" inputmode="url"`、任务/结果搜索 `type="search"` 且不带 `name`、密钥 name/label 分离；第三十六阶段补充：深链不依赖最新列表、timeline 404 清幽灵选中、SSE 重连带 `stream_id`、快照 `seq` 作为新游标、其他标签页新轮次不再只设等待标记、实体 aria 单次转义、测试连接提交草稿密钥 |
| `test_visual_search.py` | `/api/search` 画面范围同时覆盖 OCR 与画面语义：`src=ocr` 返回 `ocr`+`visual` 且按 start 排序、画面语义 `verbatim` 可命中并附在结果文本里、`src=visual` 只返回画面语义、`vid` 过滤不串视频、`src=asr` 只返回字幕转写、`all` 覆盖三通道、空白与未知范围返回空；第三十七阶段补充：`%`、`_`、反斜杠按字面值匹配（`100%`/`%`/`_`/`snake_case`/`\` 不再当通配符），转义同时覆盖 `ocr`、`visual` 与 `all` 范围 |
| `test_diarization_settings.py` | 分离默认关闭、设置显式覆盖 config、布尔校验 |
| `test_task_options.py` | 全局四项设置与 `videos.options_customized` 迁移（旧任务默认 0、旧非空值不算主动定制）、新建/未定制任务跟随最新全局值、仅重新处理写局部覆盖、同链接复用不覆盖定制状态、四项全关/无 ASR 开分离拒绝、重新处理省略 backend 时保留任务级覆盖或上一轮实际引擎、不烘焙全局设置，显式 backend 才覆盖，非法值 400 且不改行 |
| `test_parallel_pipeline.py` | CPU 许可下本地 ASR/分离/OCR 不互相重叠且三个都执行、画面语义与本地计算重叠、云 ASR 网络期不持许可（OCR 可并行）、云回退本地时重新取许可且不与 OCR 重叠、OCR 等许可期间保持 `pending`、删除/中止清掉 `pending` 与 `running`、真实 `ocr_wait_ms` 与 `ocr_progress` 帧计数、指标缺失时不写占位键、音频与抽帧并行、输入就绪前模块不启动、许可等待中暂停干净退出并把 OCR 落为 cancelled、OCR/画面语义运行中暂停均先落 cancelled 再让出 worker、同一任务创建→暂停→恢复→完成→读取时间线端到端恢复、并发阶段计时不丢、分离失败不取消 OCR/画面语义、画面语义转写失败保留 OCR、纯画面语义与无音轨跳过；第三十六阶段补充：共享抽帧取消落 cancelled 不落 failed、快速 resume 后四种取消路径都不落 done、最终 done 写入撞暂停保持轮次不完整、用户运行中改名优先于快照、无 `douyin_grab.py` 时其他平台仍可启动 |
| `test_vision_understanding.py` | 画面语义时间戳回填、失败重试一次、部分批次保留证据、调用前取消、兼容采样器保留全部抽样帧、OCR 接受共享抽样、visual_blocks 往返；第三十七阶段补充：`_post` 同源 302 保留 `Authorization`、跨主机重定向拒绝且不发送密钥 |
| `test_vision_budget.py` | 画面语义转写帧/批/`max_tokens` 预算与安全默认值（24 帧/4 批、首尾保留、均匀选帧）、缺地址或密钥时 skipped 且不发请求不重试、连接测试拒绝纯文本、示例配置保持 `vision.enabled=false` |
| `test_speaker_names.py` | 仅明确证据才命名、无证据/低置信拒绝、手动改名落库与事件、重新处理仅在分组签名一致时保留手动姓名；第三十六阶段补充：旧别名没有签名且该说话人本轮缺席时保留空签名、不提前确认 |
| `test_backend_naming.py` | 后端命名契约：产品名「视频信息提取台」、三模块全关错误使用「字幕转写/画面文字转写/画面语义转写」、重新处理文案（`重新处理中`/`重新处理准备失败`/`无法重新处理`）不再出现“重新识别”、总结错误「任务尚未完成，无法生成总结」、云端/本地字幕转写的取消/超时/失败/回退原因、流水线阶段文案（`本地字幕转写中`/`本地模型准备中（首次运行可能下载）`/`云端字幕转写中`/`字幕转写 1s / 60s`/`字幕转写失败`）、`ocr_error` 与 `vision_error` 使用画面文字转写/画面语义转写、总结 prompt 段落名与 system prompt 术语、说话人 prompt 限定“视频字幕”、以及内部标识不回归（任务开关字段、`src=visual/ocr/ent`、`backend=local`、视觉 prompt 的“不得识别人物真实身份”） |
| `test_extension.py` | `ExtensionNamingContractTest` 锁定 manifest/title/h1 为「视频信息提取台插件」、四开关模块名、`未选择处理项`、`插件配对`、`打开视频信息提取台`、`本机继续处理`、两层超时名称、以及“扩展/控制台/重跑”等旧称不出现；MV3 权限范围与手动提交、五预设 + 自定义映射四开关、三站点规范化（含 av/`modal_id`/`v.douyin`）、持久令牌、配对码生成、`AbortController` 与 `?vid=` 入口；`b23.tv`/`bili2233.cn`/`youtu.be` 短链主机进入 host 权限与内容脚本、弹窗支持主机清单、内联云费用确认勾选框、预设持久化、配对防双击、徽标非阻塞的静态契约；`PopupVisualContractTest` 锁定弹窗与视频信息提取台设计令牌/字体栈一致、360px 无横向溢出、长状态换行、卡片与配对区间距、hover/focus/disabled 状态、标记无内联样式；第三十六阶段补充：确认文案包含「本次处理方式将保存为全局默认设置」、配对区 `#pairing`/`#pairStatus`、B 站 `p/t` 与搜索页规范化与 Python 一致；第三十七阶段补充：品牌图标像素断言改用 Pillow 13 的 `get_flattened_data()`，不再触发 `getdata()` 弃用路径，采样口径不变 |
| `test_extension_behavior.py` | Node `vm` 执行真实 `extension/service-worker.js`/`popup.js`（mock `chrome`/`fetch`/`storage`，定时器压缩）：19 个基础 URL 变体的 `canonicalize` 与 Python `normalize_url` 逐项相等、fetch 携带 Bearer 与 AbortSignal、超时中止并映射中文、断网/未配对/HTTP 错误映射、配对只在成功后落存储、重新处理状态门控、超时恢复按钮但不启用非法配置、视频信息提取台深链、状态条 `data-tone`（error/ok/info）；内联云费用确认拦截提交与重处理且每次成功后重置、预设与任务 id 从存储恢复、等待期间保持保活端口、配对按钮请求中禁用、徽标失败不阻断回复、校验错误 detail 数组不渲染成 `[object Object]`、内容脚本缺失提示刷新；第三十六阶段补充：4 个旧参数/空参数 B 站变体与 Python 逐项一致、HTTP 403 状态随错误回传、未配对写请求展开配对区并阻止重复失败、配对成功后清除未配对态、错误码保持展开与恢复提示、重连丢失的首次成功以「已提交任务」呈现、已结束的 `reused` 任务仍保留重新处理入口、配对前后在途设置响应按代次丢弃 |
| `test_create_reliability.py` | 已存在规范 source 时零网络复用（`metadata.parse`/封面/入队均不调用）、分享文案脏链接命中同一 source、本地文件二次导入复用、复用仍校验四开关、并发双创建只留 1 条（UNIQUE 兜底复用）、force 并发赢家运行中 409、冲突后查不到行不假装复用、新建/复用响应键集合不变；创建/重建只保存 `thumbnail_url` 与清空 `cover_path`、不调用 `download_thumbnail`，`/cover` 按需抓取并缓存，无 `thumbnail_url` 时不联网、返回占位图；第三十六阶段补充：旧版 B 站 source（含 `id/v/list/avid` 等参数）按 `(BV/av 号, 分P)` 精确复用、不同分P 不复用、`force` 复用旧行不产生重复；第三十七阶段补充：封面抓取失败写 `cover_failed_at` 并在 24 小时内不再调用 `download_thumbnail`，超过 24 小时允许重试，成功落库清空该标记 |
| `test_frontend_behavior.py` | 在 Node `vm` 中真实执行生产 `web/app.js` + 最小 DOM 夹具：三个结果视图互不串状态（切回字幕转写恢复滚动、说话人栏只属字幕转写、「回到当前」不在画面转写/关键实体视图出现、说话人筛选只影响字幕转写）、画面时间轴把 OCR 与画面语义按 start 归并并带来源/帧名/原文且点击跳转、各视图搜索词与结果互不串且清空只恢复当前视图、实体视图自己处理生成中/失败/空态且 chip 跳转不切面板、总结 running 显示实时耗时且 done 显示 `12.3s` 总耗时、失败/跳过隐藏计时且不重复 POST summarize；speakers 事件局部打补丁、搜索期间段事件不污染结果、continue/reprocess 重置筛选与轮次、删除当前任务与 SSE deleted 隐藏标签并守卫处理器、`?vid=` 深链选中/缺失提示/非法 id 忽略、任务行原链接仅 http(s) 且点击不触发行选中；任务行阶段耗时场景断言本地任务显示「本地字幕转写 / 画面文字转写 / 画面语义转写」且极小正值（40ms → 0秒）的分离被隐藏、云端任务按 backend 显示「云端字幕转写 / 说话人分离」并隐藏 0 秒 OCR 与缺失画面语义、全 0 秒任务无阶段标签、阶段区位于操作按钮之前且总耗时 chip 仍保留，三个任务的 `#stageText` 分别只有「完成」「处理中 · 转写」「失败 · <后端错误文本>」且无 `title`；局部更新场景断言同一批节点上阶段区从 1 条刷新到 3 条、清零后为空且操作按钮数量不变；字幕几何场景注入 80 段、实际 `clientHeight` 与长行高，断言首/中/末段居中误差 <1px、滚到顶/底仍居中且整行在视口内、缓冲等于“半视口减半行高”；第十八阶段补充：`#moduleStatus` 在 `pending` 只显示等待中，`running` 且事件带真实帧数时显示「已完成 X/Y（复用 N）」，缺数字时不虚构 0/0，`ocr_progress` 只刷新计数不改状态；第二十四阶段补充：服务商下拉来自 `GET /api/providers` 且保留已保存的自定义 provider、模型必须为 `select`、切换服务商带出预设地址与默认模型、点击「获取模型列表」前 0 次请求且点击后只 POST 一次当前草稿、成功后保留当前模型、手动添加模型 ID 进入下拉并清空输入框、后端 `ok:false` 的具体错误原样 toast、已保存的自定义 provider/model/base 不被初始化覆盖；第三十六阶段补充：深链任务不在最新列表也能打开、timeline 404 在两种竞态顺序下都清除 `.active`/`aria-current`、其他标签页继续/重试/重新处理立即清空旧段/总结/实体/游标、普通 downloading→processing 不清空、重连游标超前时回退到快照并应用补发、`stream_id` 变化清零、说话人 tab/实体筛选重绘后恢复焦点、实体三动作 aria 单次转义、Esc 只关展开提示且不丢焦点、测试连接携带输入框密钥、终态任务 12 秒低频探活并感知其他标签页新轮次、跨标签页新轮次恢复完整 timeline（>1000 段）后从末尾续流 |
| `test_ui_regressions.py` | `NamingConsistencyContractTest` 锁定「重新处理（可换引擎）」「已暂停 · 可继续处理」「生成总结/重新生成总结」且不再出现“重新识别”与“检查点”、三个 tab 使用短名；计时调度、字幕跟随（首/末缓冲、实际视口与真实行高、seek/暂停不滚动）、平台筛选、独立卡片、字幕 pane 不被 360px 最小高撑出卡片且无 max-height/overflow-y:hidden、画面语义卡片无多余说明行、设置分组与键盘交互；`JobStageTimingDisplayContractTest` 锁定阶段耗时短标签（本地字幕转写/云端字幕转写/画面文字转写/画面语义转写/说话人分离）、旧 `stageTimingSummary` 已移除、`.job-stages` 可换行与空态隐藏、`.job-stage` 可断行、设置页引擎选项改用面向用户的术语、状态行不含引擎/耗时且全文件无 `$("#stageText").title`；服务商/模型工具契约：`#setModelFetch`/`#setModelManual`/`#setModelAdd` 与 `.field-inline` 单行布局、反馈不新增 `setModelMsg` 等布局节点只走 toast、链接框 `type="url" inputmode="url"`、任务/结果搜索 `type="search"` 关闭历史且不带 `name`、AI 总结/豆包密钥 `name="summary_api_key"`/`name="doubao_api_key"` + `autocomplete="current-password"` 且 label 不同；第三十六阶段补充：说话人 tab 与实体筛选重绘后焦点回位、Esc 只作用于真正展开的提示且不移除焦点（不得查询 `:hover`、不得 `blur()` 丢焦点） |
| `test_settings_draft.py` | 总结/豆包/画面语义测试使用当前草稿且不写库；新安装默认模型为 `deepseek-v4-pro`；服务商 11 个预设覆盖国产与 OpenAI 兼容、每条默认模型可编辑且不含密钥、DeepSeek/Kimi 默认值正确、`GET /api/providers` 返回副本不被调用方篡改；`POST /api/settings/models` 使用草稿 `api_base`/`api_key`、接受以 `/chat/completions` 结尾的地址、空值与掩码回退已保存/环境变量、`__CLEAR__` 不回退已保存密钥、去重排序并截断 500、超 2 MB 拒绝、20 秒超时、401/非法 JSON/非法 base/缺 Key 的中文错误且不联网、不落库、日志不含密钥 |
| `test_websearch.py` | 固定 Bing HTML 的标题/URL/摘要解析、去重、`max_total` 上限、网络异常降级与 `format_for_prompt`；第三十六阶段补充：缺摘要但标题/URL 有效仍保留、每次查询受剩余总量与软时间预算收窄、小预算不被放大 |
| `test_douyin_grab.py` | CLI/环境变量/默认 cookie 路径与只加载抖音域 cookie；第三十六阶段补充：作品 id 提取（`/video`/`/note`/`modal_id`）、首页/推荐命中不结束等待、目标页命中或目标页 `video.src` 才结束、输入与落地/记录作品不一致直接失败、短链落地后不改绑、无页面归属的旧记录不信任、目标流过滤与去重 |
| `test_summary_timing.py` | 总结分阶段计时、双并发、顺序聚合；Map 非法 `t` 回退 0 秒不破坏合成、空对象与空白摘要不计成功片、只统计有有效内容的分片 |
| `test_elapsed_time.py` | started_at/finished_at 迁移与读写 |
| `test_step44_settings.py` | 废止设置键迁移清除、云端字幕转写固定自动回退（mock）、自动总结无条件（源码断言）、废止开关配置解析显式 mock 数据库且不读取默认库 |

```bash
.venv\Scripts\python.exe -m unittest discover -s tests -t .
```

### 数据与运行时（不入 git）

| 目录 | 内容 | 说明 |
|---|---|---|
| `data/` | `app.db`（SQLite，全部任务数据+加密密钥） | 运行时自动创建；gitignore |
| `work/<任务ID>/` | 每任务产物：source.mp4、audio.16k.wav、frames/ | 删除任务时尽力清理 |
| `models/` | faster-whisper 权重（首次使用时按需下载到该目录）；说话人分离模型需手动放置 `segmentation.onnx`/`embedding.onnx` | 不入 git；只有 Whisper 会自动下载，分离模型没有自动下载逻辑 |
| `browser_profile/` | 抖音抓取用的浏览器登录态 | 含 Cookie，勿入库勿外传 |
| `.venv/` | Python 3.12 虚拟环境 | — |

---

## 五、数据契约（改任何一处必须全仓核对消费者）

### 表（`app/db.py` SCHEMA）

`videos`（含 `stage/progress/error/backend/asr_backend_override/asr_enabled/ocr_enabled/vision_enabled/diarization_enabled/options_customized/started_at/finished_at/stage_timings/ocr_status/ocr_error/vision_status/vision_error/cover_failed_at/result_epoch/result_complete`）、`segments`、`ocr_blocks`、`visual_blocks`（带时间、帧名、原文和模型）、`speaker_aliases`（证据段、来源、分组签名与确认态）、`entities`、`summaries`（含 `sources` JSON、`started_at` 总结开始时间）、`settings`（KV）、`result_backups`（staging，含 `epoch/complete`）。

`stage_timings` 是毫秒 JSON 对象，覆盖 `download/extract_audio/frames/asr/diarize/ocr/vision/finalize`，用 `time.monotonic` 独立计量并汇总落库；列表/时间线 API 返回对象。`videos.cover_failed_at` 记录最近一次封面抓取失败时间（`YYYY-MM-DD HH:MM:SS`）：`/cover` 在该时间 24 小时内不再外呼、直接返回占位图，超过 24 小时允许重试，成功保存封面时清空；它只影响封面重试，不改变任务状态、`cover_path` 或 `thumbnail_url`。`summaries.started_at` 由 `start_summary()` 在获得总结锁后写入，同一 running 不重置；服务启动时只恢复 running 记录，无旧内容落 failed，有旧成功内容恢复 done 并写中断 error。`ocr_status` 与 `vision_status` 分别为 `pending/running/ok/partial/failed/skipped/cancelled`，原因存各自 error 字段，不覆盖 ASR 回退警告；运行中暂停/删除时必须落 `cancelled`，不得残留 `running`。时间线另返回 `speakers`：确认后的真实姓名或“说话人一/二”等编号。`summaries.scoring` 另记录 `ocr_total/visual_total/input_digest`（以及 `asr_chars/ocr_chars/visual_chars/input_items`），是总结缓存校验的数据契约，改三通道任何内容都必须同步 `llm_summary.input_digest` 与 `main.summarize` 的比对逻辑；`input_digest` 里混入了 `llm_summary.SUMMARY_SCHEMA_VERSION`，实体 schema 变更（如新增可选 `url`、实体类别扩为固定九类、实体身份改为 `(type, 名称)`）必须同时升级该版本号（当前为 `entity-unified-v4`），旧缓存才会自动失效重生成。`summaries.entities` 每项含 `type/name/context/evidence/t/score` 与可选 `url`；`type` 固定为九类（`person/company/ai/tool/term/game/music/media/resource`，即人物/公司/AI/工具/术语/游戏/音乐/影视书籍/资料课程），未知值一律归一为 `term`，不得把类别集合交给模型自由生成，也不做自动视频分类；同一名称可按不同角色各存一条，身份是 `(type, 规范化名称)`，同一类型内才去重；`url` 只允许完整 `http/https` 外链：前端必须经 `safeUrl` 白名单（`^https?://`）校验后才写入链接动作的 `href`，无效值退回搜索，不得把模型输出直接拼进链接。`summaries.tools` 是兼容列，新数据由 `type=tool` 实体派生，旧数据读取时合并进 `entities`。

**实体与工具统一契约（第二十九阶段，第三十六阶段扩展多角色）**：`summaries.entities` 是唯一实体源，`type` 固定九类；`tools` 列只保留为兼容视图，由 `type=tool` 的实体名字派生，不允许再出现独立工具候选。后端在写入前按 `(type, 规范化名称)`（NFKC、去空白/标点、小写）合并同名同角色实体：保留最高 `score`、最早 `t`、第一个非空 `url`，合并 `context/evidence`；同名不同角色各保留一条，不再按固定类型优先级只留一个。旧 `tools` 的读时兼容仍在：实体里没有的名字补成 `tool`；被旧 `tools` 命中、又没有显式 `tool` 角色的 `ai`/`term` 改回 `tool`，已有显式 `tool` 角色时不再改写 `ai`/`term`；补出的 `tool` 实体用字幕/画面文字/画面语义定位真实 `t` 与原文证据，所以旧页面会立刻消除「AI Whisper + 工具清单 Whisper」的双份显示，但不会批量重写数据库。生成端收到旧模型仍输出的 `tools` 时保留已有 `ai`/`term` 角色，只有缺少 `tool` 角色时才补一条并继承同名证据、时间、分数与链接。`term` 只收被视频定义/解释/反复讨论的概念，`模型、函数、程序、工具、平台、数据` 这类泛化名词没有上下文时不保留；`term` 最多 4 条，总实体最多 12 条，先合并再截断。`SUMMARY_SCHEMA_VERSION="entity-unified-v4"` 只影响下一次 summarize 的重算，页面加载不会触发批量付费重生成。

**分类判定（写进 prompt 与验收夹具）**：

| 类型 | 判定 | 该收 | 不该收 |
|---|---|---|---|
| `ai` | 模型、算法或 AI 能力本身 | GPT-4、Claude、DeepSeek 模型、Transformer、RAG | 只是「AI」这个词 |
| `tool` | 可安装/运行/调用的软件、开源项目、框架、SDK、语言运行时、平台 | Whisper、FunASR、Python、WorkBuddy、VS Code、OBS、剪映 | 泛称「工具/平台」 |
| `term` | 被定义、解释或反复讨论的术语/概念/方法 | Agent（被解释时）、微调、上下文窗口 | 模型、函数、程序、数据（没解释） |

跨场景示例：AI 工具评测里，被评测的模型/项目按上表归类，`Python`/`VS Code` 是 `tool`；游戏解说里游戏名是 `game`、角色/主播是 `person`、厂商是 `company`、机制是 `term`、模组/手柄是 `tool`；音乐分享里歌/专辑是 `music`、歌手是 `person`、DAW/插件/音源是 `tool`、曲风/和弦是 `term`；学习课程里课程/书/文档是 `resource`、老师是 `person`、平台是 `company`/`tool`；科普里机构是 `company`、科学家是 `person`、理论/现象是 `term`、仪器是 `tool`、论文/百科是 `resource`。生活测评类目前没有独立的 `product` 类，具体消费品暂归 `tool` 并在 `context` 说明；这是九类枚举的已知缺口，不在本阶段扩张类型。

- **结果表四档清单**（`db.py` 顶部，语义不同勿合并）：`USER_METADATA_TABLES`＝`speaker_aliases`，是用户输入的手动姓名，不随重新处理清空/备份/回滚，只在删除任务时清理；`RESULT_TABLES`＝`segments/ocr_blocks/visual_blocks/entities`，只清内容结果、保留总结与用户元数据（字幕转写开始前 `clear_results` 用）；`ALL_RESULT_TABLES`＝`RESULT_TABLES + summaries`，全部结果含总结（重建/去重迁移/staging 备份回滚用，不含用户元数据）；`TASK_TABLES`＝`ALL_RESULT_TABLES + USER_METADATA_TABLES + result_backups`，删任务时连用户元数据与备份一起删。**新增表按用途挂清单**：内容结果表加 `RESULT_TABLES`（自动继承后两档）；含总结类结果表加 `ALL_RESULT_TABLES`；用户输入且须跨重新处理保留的表加 `USER_METADATA_TABLES`；删任务需连带清理的表自动进 `TASK_TABLES`；
- **插件控制键**（`extension_token` / `extension_origin` / `extension_pair_code`）只存在于 `settings`，由 `POST /api/settings/extension-token` 与 `POST /api/extension/pair` 维护；`extension_pair_code` 为一次性校验副本，配对成功即删除，`GET /api/settings` 永不返回，通用 `PUT /api/settings` 写入一律 400；
- **重建与备份**：`db.rebuild_video` 在把任务重置为 `pending` 的同一条条件 UPDATE 事务里清空 `ALL_RESULT_TABLES` 与 `result_backups`，并推进 `result_epoch`、清 `result_complete`；任务处于运行中/暂停时命中 0 行，结果与备份都不动。重建后失败不得回滚出重建前的旧结果，因此任何“先备份再重建”的路径都必须连备份一起清掉；
- **结果轮次与备份归属**：`videos.result_epoch` 在 `backup_results`（重处理/继续）、`rebuild_video` 与 `rollback_staging` 时递增，`result_complete` 只在真正落 `done` 时置 1；`result_backups.epoch` 记录快照保护的那一轮，`result_backups.complete` 记录快照内容自身是否来自完整轮次。`rollback_staging` 只在“当前轮次未完成且备份 epoch 与当前轮次一致”时恢复快照，其余情况直接丢弃；`commit_staging` 只删除当前轮次的备份，避免与下一次重处理交错时误删新备份。归属判断不依赖 `created_at` 时间戳；
- **可运行状态**只有 `pending/downloading/processing`（`db.RUNNABLE_STATUSES`），worker 与 `pipeline.process` 入口共用该清单；`paused` 只能由 `control.resume` 显式写回运行态（`db.transition` 原子迁移，仅在 `paused` 命中时生效）；`db.update` 的普通状态写在 `paused` 时一律保留 paused（`_force_status=True` 是内部显式逃生口）；
- **状态迁移**必须用 `db.transition(vid, from_statuses, status=..., **fields)`（单条条件 UPDATE）：检查与切换原子完成，返回是否命中；`db.BUSY_STATUSES`（运行中 + 暂停）内的任务不可强制重建；
- 设置键变更走 `db.RETIRED_SETTING_KEYS` 迁移删除，不得留在 DEFAULT_SETTINGS。
- **设置原子校验与凭据三态**：四项开关与 `task_preset` 的“读→合并→校验→写”必须持有同一进程内锁；按合并后的最终组合校验（至少一个字幕/画面通道、开分离必须开字幕转写），非法组合不得产生部分写入。只有请求触及四项/预设时才校验，历史库里的非法组合仍允许清除密钥或改模型。测试/模型列表的草稿密钥：空串与含 `***` 视为“沿用已保存值”，`__CLEAR__` 视为“已清除”、不得回退已保存密钥（只允许环境变量兜底）；
- **SSE 游标与进程标识**：首帧 `snapshot` 带 `stream_id` 与当前 `seq`；`GET /events` 的 `after` 为负、大于本进程当前 seq，或显式 `stream_id` 不匹配时，一律从 0 补发本进程事件缓冲。前端重连带上次 `stream_id`，快照 `stream_id` 变化先清零游标，快照 `seq` 直接成为新游标；`after` 只在本进程事件流内有效；
- **媒体 MIME**：`/stream` 必须按实际扩展名返回 `Content-Type`（视频/音频分别映射，未知回落 `application/octet-stream`），不得统一写死 `video/mp4`；
- **上游重定向**：模型列表、AI 总结、画面语义与云端字幕转写统一走 `app/http_redirect.py`，只跟随同源 3xx（最多 3 跳），每一跳重新校验 scheme/host/port；跨主机、跨端口或 HTTPS→HTTP 降级拒绝并返回中文错误，`Authorization`/`X-Api-Key` 只在同源跳转内保留；301/302/303 把 POST 改为 GET 时同时丢弃 `Host` 与旧 body 的 `Content-Type`/`Content-Length`/`Transfer-Encoding`，不把旧 body 头带到新请求；
- **搜索字面匹配**：`/api/search` 必须先转义查询词中的 `\`、`%`、`_`，再以 `LIKE ? ESCAPE '\'` 查询；用户输入不得被当成 SQL 通配符，转义要覆盖字幕转写、画面文字、画面语义（含 `verbatim`）与 `all` 全部范围；
- **封面失败负缓存**：`/cover` 抓取失败写 `videos.cover_failed_at`，24 小时内不再外呼、直接返回占位图；超过 24 小时允许重试，成功保存封面时清空标记。占位 SVG 必须对平台名做 HTML 转义，不得把异常 `platform` 原样拼进 XML；
- **抖音目标绑定**：只消费目标作品页面的媒体命中；输入作品、记录作品与最终落地作品指向不同作品时直接失败，不改绑；多视频候选优先由播放器 `src` 锁定，无 `src` 证据时只接受“与音频时长相符”或“唯一自带音轨的完整候选”两种可验证证据，无法确认或时长缺失时拒绝拼接，不按文件体积猜；单条视频流没有任何独立音频候选时按静音作品返回视频本身；curl 非零或小于 10KB 的分片不算成品；
- **旧 B 站 source 查重**：新建查重除规范 `source` 外，还按 `platform='bilibili'` 行的精确 `(BV/av 号, 分P)` 身份复用旧版 source（旧版可能带 `id/v/list/avid` 等参数）；不做 LIKE 模糊匹配，不改写已有行或唯一索引，不同分P 不复用。

### 配置生效规则

**ASR 三层优先级**：任务级覆盖（`videos.asr_backend_override`）> 数据库设置（settings 表，仅覆盖用户显式保存过的键）> config.json。设置只影响下次新建任务；已有任务用「重新处理」应用。

**config.json 缺失回退**：`pipeline.load_config()` 先读仓库根目录的 `config.json`，文件不存在时只读回退 `config.example.json`；JSON 损坏、非 UTF-8、根节点非对象或两份文件都缺失时抛带中文说明的 `ConfigError`，不再把裸 `FileNotFoundError`/`JSONDecodeError` 当作每个任务的失败原因。服务进程本身仍能启动（启动只建库并恢复遗留任务），但新建任务的处理、字幕转写连接测试等读配置的路径会直接报错。数据库设置只覆盖 `asr_config._SETTING_MAP` 中用户显式保存过的键；没有保存记录的键继续用 `config.json` 的技术默认值，不会被 `DEFAULT_SETTINGS` 静默改写。

**全局四项处理设置与任务级覆盖**：四项开关 `asr_enabled / ocr_enabled / vision_enabled / diarization_enabled` 的唯一全局副本存 `settings` 表，网页与插件读写同一份值。任务有效选项按固定顺序解析：`videos.options_customized=1` 时用任务四项列；否则一律用最新全局设置，任务列旧值不参与解析。新建任务不产生局部覆盖；只有 `reprocess` 在状态迁移里写四项列并置 `options_customized=1`，对话框默认用任务有效选项，没有额外确认开关。`videos.options_customized` 由 `init()` 的 `ALTER TABLE` 补列、默认 0；旧任务全部为 0，旧非空四项列不得被当成主动定制。四项不得同时关闭，无 ASR 时不得启用分离。**画面语义转写默认不预设开启**：`config.example.json` 的 `vision.enabled=false`，全局默认关闭；五个固定预设中只有 `ocr_vision`（画面理解）与 `full`（全量分析）开启画面语义，预设不替用户预置付费能力。插件预设只负责映射这四项，不做视频内容自动分类；必须点击「处理当前视频」才显式提交。同链接默认复用，显式重新处理才写局部覆盖。无音轨只允许技术性跳过 ASR，不得自动改选预设。

**导入查重（零网络优先）**：`POST /api/videos` 先用 `metadata.clean_share_text` + `metadata.normalize_url` 做**不联网**的规范化，得到与插件 `sites.js` 同一套规范化目标的 `source`（19 个基础 B站/抖音/YouTube 变体逐项一致，第三十六阶段另加了 4 个旧参数/空参数 B 站变体），再 `db.find_by_source(source)`；规范 `source` 未命中时，对 B 站还会按精确 `(BV/av 号, 分P)` 身份扫描旧行（旧版 source 可能带 `id/v/list/avid` 等参数），命中同样复用。命中且非 `force` 时立即返回 `reused`（含当前 `status`），**不运行 yt-dlp、不抓封面、不重复入队**，分享文案里的 `#话题` 仍会回传。只有确实新建/重建的路径才解析元数据；新建/重建阶段也不预抓封面，只保存 `thumbnail_url`，封面由 `/cover` 按需抓取或流水线从成片抽帧产生（见第十七阶段契约）。两个并发请求同时未命中时，由 `videos.source` 唯一索引兜底：撞约束后 `create_video_unique` 重新查重复用对手刚建的行，绝不产生第二条；`force` 撞上并发赢家时若赢家运行中/暂停则 409；冲突后反复查不到行则抛 `IntegrityError`，不假装复用。复用前仍执行四开关合法性校验。**测试覆盖的是规范化后同一 source 的命中、旧 B 站身份的精确匹配与并发窗口；真实平台重定向（如 B站短链最终跳转、抖音分享页）未联网验证。**

**画面文字转写开关（`ocr`，全局 + 显式局部覆盖）**：唯一全局值来自 `settings.ocr_enabled`（未保存过的键回落 config.json `ocr.enabled`），最终执行仍与 config.json 的 `ocr.enabled` 做 AND 硬门——config 为 false 时全局或任务级开也不跑 OCR。任务 `options_customized=1` 时以任务 `ocr_enabled` 为局部覆盖，未定制任务一律用全局值；任务行不再提供写库的独立 OCR 开关，也不再实时改写 `videos.ocr_enabled`。旧端点 `POST /api/videos/{vid}/ocr` 若被调用只改全局值，并与全局保存共用锁，不能把最后一个启用通道关掉。要改变某任务 OCR 只能重新处理形成局部覆盖，或改全局设置影响未定制任务。

**说话人分离默认关闭**：`diarization.enabled` 缺省或配置节缺失均为 false；设置页提供全局开关，显式保存的 `diarization_enabled` 优先于 config.json。关闭时豆包 `enable_speaker_info=False`，且不回填/推送 speaker；开启豆包时直接消费云端标签，不重复运行本地分离；本地 ASR 或云回退本地才运行本地模型。云端 ASR 调用时间包含服务商内部处理，无法拆分其说话人耗时，UI 统一称“云端处理中”，不伪造分离分项。该设置影响新执行/重新处理，不回改已有任务结果。

**画面文字转写（OCR）全帧并行**：默认 `max_workers=4`，每个工作线程有独立 RapidOCR 引擎、各限 `num_threads=2`（合计最多 8 个 ONNX 线程，是画面通道的主要 CPU 开销；整段 OCR 仍须先取得 pipeline 的 CPU 许可，因此不会与 ASR/分离同时抢核）；保持 `max_frames=400/max_width=1280`，持续调度、按序收集，取消时撤销 pending 且只等待正在执行的单帧。抽帧后**不做变化帧去重**：旧实现用 32×32 RGB 指纹完全相等来丢弃相邻帧，只对缩略图完全相同的情况生效，收益没有可复现的测量，还会把轻微变化误当同帧；该逻辑已移除，`sample_changed_frames` 仅保留为兼容名，行为与 `sample_frames` 相同。不采用会进一步降低时间轴覆盖的 40/60 帧默认方案。

**完整时间轴 ≠ 模型输入预算**：抽帧覆盖完整时间轴——`sample_frames` 从 0 到片尾按 `fps`（默认 0.2，约 5s/帧）抽样，最多 400 帧；抽到的帧全部参与 OCR，画面文字结果过滤低置信后，只在**连续采样位置**合并相邻同文并按时间落库（空帧/失败/低置信空位置会打断块）；画面语义转写只对预算内帧产生画面语义块，产生的块全部落库；`/timeline` 全量返回本地已有结果。但“本地存了多少”与“本次模型调用送了多少”是两件事：

- **画面语义模型**：每次任务默认只送最多 24 帧（`vision.max_frames`）、最多 4 批（`vision.max_batches`），从完整抽样中按时间均匀选取并保留首尾；未入选帧仍留在本地时间轴，只是没有画面语义；
- **总结模型**：分层阈值为三通道合计 `>600` 条（字幕转写段 + 画面文字块 + 画面语义块）或 `>20000` 字。未超阈值时单次调用携带阈值内的全部画面文字/画面语义原文与最多 600 段字幕转写（渲染文本超 28000 字改为均匀采样保首/中/尾）；超阈值时按时间轴装箱切片，每片至少 9000 字预算、片数上限 24（超出时自动放大片预算），每片同时携带该时间窗的字幕转写、画面文字与画面语义，Map 合成文本受 28000 字硬上限约束，Reduce 只接收片摘要与候选，不再重复堆入原文；成功片不足一半时降级为三通道合并后的均匀采样（≤28000 字，仍保留开头/中间/结尾）；
- 因此“全量时间轴”“全量抽帧存证”只描述本地存储与时间线，不代表所有段落、OCR 块、画面语义块都进入某一次 LLM 调用。

### 中栏卡片交互

视频与字幕转写采用 OBS 式独立停靠卡片：中栏为独立 grid，视频卡默认占约 55% 可用高度、字幕卡占其余空间且最少 360px；卡片间支持垂直拖拽和方向键，字幕独立滚动。字幕滚动视口按 flex 剩余高度计算（`#pane` 为 `min-height:0`），说话人横向标签栏等新增行高只压缩视口，不会把滚动条或末行顶出卡片；长字幕在列内换行，横向不溢出。播放器在视频卡剩余空间内 contain 适配，不再用 16:9 内容高度挤压字幕。当前段按 segment id 高亮；正常播放且开启跟随时用实际滚动视口高度与真实行高把当前段严格垂直居中，首/末段通过“半视口减半行高”的动态滚动缓冲，在顶/底边界也能完整居中（单行高于视口的极端情况除外，见第七节第 8 条）；seek/暂停不滚动，手动滚动暂停跟随并显示“回到当前”，点击后恢复。

**面板分工**：左栏只负责任务列表、状态与选择；中栏承载播放器与三个结果视图（tab 短名 字幕转写 / 画面转写 / 关键实体；完整说明见各 tab 的 `aria-label`：字幕转写：字幕正文与说话人 / 画面转写：画面文字与画面语义 / 关键实体：从总结中提取）；右栏只承载 AI 总结，并渲染与中栏实体视图同源的 `summaries.entities`。中栏三个视图**职责隔离**：各自持有 `viewState`（搜索词、搜索结果、滚动位置、空态、请求代次）。切换视图会先保存当前滚动位置、再恢复目标视图自己的搜索词与滚动；字幕转写视图是唯一显示说话人横向标签栏与「回到当前」的视图，说话人筛选只过滤字幕转写段，不影响画面转写或关键实体；关键实体视图自己显示“正在提取关键实体 / 生成失败 / 尚未生成”等状态，实体 chip 的播放动作跳转时间点但不切换视图；带合法 `http/https` `url` 的实体在关键实体面板与右侧总结的链接动作打开官网（不触发时间点跳转），伪协议、相对路径与空 `url` 的链接动作退回 Bing 搜索，搜索与播放动作始终可用。搜索按当前视图发送 `src=asr|ocr|ent`，画面转写视图的结果由后端把画面文字与画面语义合并返回，字幕转写/画面转写/关键实体的搜索词与结果互不串，清空只恢复当前视图。

**画面统一时间轴**：画面视图把 `data.ocr` 与 `data.visual` 合成一条按 `start` 升序的时间轴；同一起点先画面文字后画面语义。每行带来源标签（画面文字/画面语义）与帧名，画面语义行另显示 `verbatim` 画面原文；画面文字块本身没有帧字段，行内显示“帧 —”。点击任一行跳转到该时间点，和字幕转写行一致。这里的“统一”是展示层把两路结果归并；抽帧仍是第三节的完整时间轴抽样与画面语义预算，二者不是同一个概念。

**右侧总结面板计时**：总结按钮在尚未生成总结时显示「生成总结」，已有总结后显示「重新生成总结」。自动总结在任务 `done` 后触发；前端在 `done` 事件或收到 `summary running` 时，优先以 `summaries.started_at` 为起点显示每秒跳动的实时耗时；只有事件或 SSE 快照缺少该字段时才回退到 `videos.finished_at`（回退时若完成时间已超过 10 分钟则改用当前时间，避免旧任务被当成本轮起点）。手动生成从点击时起算。总结成功（`done`）后改为显示服务端测量的 `scoring.total_ms`（一位小数，如 `总结耗时 12.3s`），失败或跳过不显示实时计时；计时跳动复用页面统一的 `setTimeout` 调度（不是每处各开 `setInterval`），页面重新可见时立即刷新一次。

### 任务与设置交互

任务区提供标题搜索、动态平台筛选（显示 B站/抖音/YouTube/本地文件）和状态筛选（显示排队中/下载中/处理中/等待确认/已暂停/已中断/已完成/失败，聚合项显示「进行中」），新增平台无需改布局；**任务行选中态只按 `data-id===current` 判定**，轮询的局部更新与全量重绘都会同步 `.active` 与 `aria-current="true"`（非选中行移除该属性），因此切换两个同状态任务时旧高亮不会残留，且选中状态有可访问标记、不只靠颜色。重新处理使用独立圆形箭头。设置含统一的全局「处理设置」区（五个预设 + 自定义四项开关）、基础设置（联网检索与插件配对）、AI 总结模型、字幕转写引擎、画面转写模型、主题外观。字幕转写选择本地引擎时，豆包密钥、测试连接及结果整体隐藏且不可聚焦，切到豆包后才显示；高级选项入口已删除，底层既有词表配置仍兼容。画面转写模型区里的本地 RapidOCR 信息（`RapidOCR` / `本地 ONNX`）保持单行排列。画面语义转写开关关闭时，其 API 地址/模型/密钥/清除/测试区整体 `hidden` 且不进入焦点顺序，勾选后才展开。总结、豆包、画面语义模型三个测试按钮固定在各自卡片底部，测试当前未保存草稿且不落库；保存独立。画面语义转写卡片不再重复“仅处理用户明确选择画面语义转写的任务”的选择性说明，清除密钥与测试按钮的原有顺序不变。普通说明使用支持悬停/聚焦/点击/Esc 的 `!` 提示：字段标签旁的提示向右侧展开，靠右图标向左侧展开，避免被设置面板滚动区裁切。所有说明、保存结果与连接测试状态都使用非文档流提示（浮层/状态浮层/toast），不作为块级行插入卡片或设置分区，因此展开、收起、成功或失败都不得挤动相邻控件、撑高卡片或造成横向滚动；错误与状态文案不省略关键内容。

插件与网页共用五个固定预设：`asr` 字幕转写（仅 ASR）、`asr_ocr` 字幕图文（ASR+OCR）、`ocr_vision` 画面理解（OCR+视觉）、`interview` 访谈对话（ASR+OCR+说话人分离）、`full` 全量分析（四项全开）；其他合法组合派生为「自定义」，`custom` 不是可保存的第六个固定预设。使用单行下拉框和实际执行摘要（摘要按开关显示 `字幕转写 / 画面文字转写 / 画面语义转写 / 说话人分离`，全关时显示「未选择处理项」）。插件打开时读取本机当前全局处理设置并显示对应预设，选择在点击前只是草稿；首次使用默认「字幕转写」，点击「处理当前视频」才把所选设置保存为全局并提交，不自动提交或后台轮询；画面语义转写显示高成本，且每次提交/重处理前都要勾选云端费用确认（确认文案说明「本次处理方式将保存为全局默认设置」）。提交返回 `reused` 时按任务状态决定动作：`done/failed/interrupted/awaiting_confirm` 显示“按新配置重新处理”，`pending/downloading/processing/paused` 只提示已在列表、不提供重新处理（避免对运行中任务误操作）；无论哪种都记住任务 id，供“打开视频信息提取台”跳到 `?vid=<id>`。插件每次请求 40 秒上限（提示「本机服务响应超时（40 秒）」）、弹窗等待后台 45 秒上限（提示「插件后台响应超时（45 秒）」），超时/断网/未配对/HTTP 错误都显示中文提示；未配对或配对失效时自动展开「插件配对」并保持提交/重处理禁用，配对成功才恢复；配对失败不会覆盖插件里已有的配对令牌。画面语义转写被勾选时在弹窗内联展示云费用提示与确认勾选框，未勾选则提交/重处理禁用、不发请求，每次成功后清空勾选且不写存储；弹窗记住最近任务 id；预设以本机全局设置为准，重开只显示该全局选择而不自动提交，配对按钮请求中禁用以防双击重复消费一次性配对码。说话人字幕采用可横向滚动的标签页：完整字幕 + 各说话人真实姓名/编号，选中单人后可改名；所有视图只过滤同一份 segments。

**双向跳转**：插件 → 视频信息提取台使用 `http://127.0.0.1:8000/?vid=<任务id>`；视频信息提取台只接受 12 位十六进制 id，首屏只消费一次，按 id 直接请求 timeline 判断任务是否存在（不依赖最新 100 条列表），存在才选中；timeline 404 时清空幽灵选中（`.active`/`aria-current`）与旧视图并提示「未找到链接中的任务，可能已删除」，非法 id 直接忽略（不拼进 API 路径）。视频信息提取台 → 原视频：任务行对 `source` 为 http/https 的任务显示原链接图标，新标签打开并带 `noopener noreferrer`，链接文本经 HTML 转义；本地文件任务、非 http(s) 伪协议不显示；该链接不绑定暂停/删除等行操作，点击不触发行选中。**深链在真实地址栏、刷新/后退、多标签下的行为未实机验证。**

**错误文案**：失败原因统一用完整名称，前端只展示与拼装状态、不再另造第二套叫法：

- 任务开关非法：「字幕转写、画面文字转写和画面语义转写不能同时关闭」「关闭字幕转写时不能启用说话人分离」；
- 重新处理：「当前状态为 <status>，无法重新处理」，流水线阶段文案为「重新处理中」「重新处理准备失败」；
- 字幕转写：「字幕转写失败」「本地字幕转写失败：<原因>」「本地字幕转写已取消」「云端字幕转写失败，已自动回退本地字幕转写：<原因>」「云端字幕转写超时（>1800s）」「字幕转写段回调失败（第 N 段）」；
- 画面文字转写：「画面文字转写失败（已跳过）：<原因>」「N 帧画面文字转写失败（已跳过）」「共享抽帧失败（画面文字转写已跳过）」；
- 画面语义转写：「画面语义转写失败（已降级）：<原因>」「未配置画面语义模型 API 地址/密钥，已跳过画面语义转写」「共享抽帧失败（画面语义转写已降级）」；
- 说话人分离：「说话人分离失败（已跳过）：<原因>」；
- 总结与配对：「任务尚未完成，无法生成总结」「该任务还没有字幕转写、画面文字或画面语义，无法生成总结」「插件未配对」「插件来源无效」，超时提示为「本机服务响应超时（40 秒）」「插件后台响应超时（45 秒）」。

上述文案由 `tests/test_backend_naming.py` 与 `tests/test_extension.py` 的 `ExtensionNamingContractTest` 锁定；改文案时必须同步测试，内部标识（如 `fallback_from`/`fallback_reason` 字段、`ocr_error`/`vision_error` 列）不变。

重处理、说话人改名与删除使用原生 `<dialog>`，表单控件有关联 label/name，焦点与 Esc 交给浏览器；取消不发请求，删除确认后才 DELETE。创建与任务操作失败使用 warn toast。任务列表在 pending 行显示服务端快照给出的真实「队列第 N 位」，位次变化会刷新；主阶段仍由 `#stageText` 承担，OCR/画面语义 pending/running 由独立 `#moduleStatus` 显示等待中/处理中，终态隐藏，不展示虚构百分比。本地引擎调用前的「本地模型准备中（首次运行可能下载）」只是阶段提示。

计时使用统一调度、请求代次和任务行局部更新，暂停/等待确认也显示累计时长。**耗时信息只由任务行承担**：普通状态行（`.m`）里的总耗时 chip 负责累计时长与完成后的 `started_at→finished_at` 总耗时；任务行另有独立的 `.job-stages` 阶段耗时区（位于操作按钮之前，可换行）。阶段耗时区的四个新术语为 `本地字幕转写`（本地 ASR）、`云端字幕转写`（豆包 ASR，按任务实际 `backend` 切换）、`画面文字转写`（OCR）、`画面语义转写`（画面语义），本地分离沿用 `说话人分离`；**阶段耗时统一为「X分Y秒」，不足一分钟为「Y秒」，不再出现纯 `s`；只列展示秒数大于 0 的阶段：原始值 ≤0、缺失（未启用）与向下取整为 `0秒` 的极小正值都不显示**，整区为空时隐藏。局部轮询只内联刷新总耗时 chip 与阶段区，不重建任务行、不改动操作按钮。播放器下方状态行 `#stageText` **只保留状态/当前阶段/错误**，不拼接引擎名、总耗时或阶段耗时，也不再通过 `title` 藏完整耗时；阶段文案仍由后端给出：取任务实际引擎，本地先显示「本地字幕转写中」、实际调用前显示「本地模型准备中（首次运行可能下载）」，云端为「云端字幕转写中」，进行中还会显示「字幕转写 <已处理秒数>s / <总时长>s」。总结实时计时优先使用事件或 SSE 快照中的 `summaries.started_at`；只有旧事件缺少该字段时才回退到现有前端起点逻辑。总结 scoring 记录 `search_ms/map_ms/reduce_ms/total_ms/parse_retries/chunks_total/chunks_ok`，分层最多 2 路并发且按序聚合。

### SSE 事件类型（`events.py` ↔ `app.js`）

`snapshot / status / stage / segment / speakers / extras / cover / ready / ocr / ocr_status / ocr_progress / vision_status / done / summary / deleted`。新增事件必须两端同步。每条连接的首帧是 `snapshot`，携带 `id/status/stage/progress/error`、`summary.status/started_at/error`、进程级 `stream_id` 与生成时刻的 `seq`；快照本身不占 seq、不改变断线游标（第十六阶段契约要求前端用快照 `seq` 过滤旧事件，见文首契约段与第 86 条）；已有 done/failed 总结时不再重复补终态。`ocr_status` 携带 `id/status/error`（第十八阶段起可另带真实帧进度 `frames_total/frames_done/frames_reused`），前端校验任务归属后重绘画面视图（不切换面板、不动其他视图的搜索与滚动）；`ocr_progress` 携带可用的 `frames_total/frames_done/frames_reused` 字段子集（缺失字段不补造），只用于实时计数，不改变模块状态。**实时事件**每条带同一视频内单调递增的 `seq` 与 `ts`，SSE 重连用 `after` 游标从 `events.recent` 补发这些带 seq 的实时事件；服务端在 `after` 为负、`after > 当前 seq` 或显式 `stream_id` 不匹配时把 `after` 视为 0，从本进程缓冲开头补发，避免服务重启后 `ready/extras` 永久丢失。**握手补发**分为两段：先按 `since`（段 idx）补 `segment` 事件（带 `resume=True`、无 seq），再按上面校正后的游标补实时事件缓冲。前端在快照 `stream_id` 变化时先清零 `lastSeq`，再把快照 `seq` 直接作为新游标；只有 `seq > lastSeq` 的实时事件才更新，早于快照的状态类事件仍被拦截，`ready/speakers/extras/deleted` 等无 seq 的补发放行。`summary` 事件终态为 `done/failed/skipped`（真实失败但保留旧成功总结时广播 `done`+`error`）；`continue/reprocess/force 重建` 开始新一轮前用 `events.clear` 清空缓冲、seq 不回退，删除任务用 `events.forget` 连 seq 一并清空。

---

## 六、API 一览

```
GET  /                              首页
GET  /presets.js                    网页与插件共用的五预设 + 自定义映射
GET  /api/docs                      自动 OpenAPI 文档
GET  /api/videos                    任务列表（queue 总数与 items[].queue_position 共用 FIFO 快照）
POST /api/parse                     链接预览（标题/封面/平台）
POST /api/videos                    创建任务（先零网络规范化查重，同 source 直接复用；不预抓封面；force 重建，运行中/暂停 409）
POST /api/videos/{vid}/continue     中断/等待确认后继续（原子抢占，重复请求 409）
POST /api/videos/{vid}/reprocess    重新处理（原子抢占，重复请求 409；省略 backend 保留任务现有引擎，显式 local/doubao 才覆盖）
POST /api/videos/{vid}/pause|resume 暂停/继续
POST /api/videos/{vid}/ocr          画面文字转写开关（内部标识 `ocr`；第二十三阶段起任务行不再用它写局部设置）
PUT  /api/videos/{vid}/speakers/{speaker} 手动校正说话人姓名
POST /api/settings/extension-token  生成一次性插件配对码（仅本次返回；同时轮换 Bearer、清空旧 Origin）
POST /api/extension/pair            校验并原子消费配对码（同码仅一次；错误 Origin 不消费），登记精确插件 Origin
DELETE /api/videos/{vid}            删除（先库后磁盘，磁盘失败不阻塞）
GET  /api/videos/{vid}/timeline     本地已有结果（字幕转写/画面文字/画面语义/关键实体/说话人/总结）
GET  /api/videos/{vid}/events     SSE 事件流（since/after + 可选 stream_id；旧进程或跨进程游标从 0 重放）
GET  /api/videos/{vid}/stream     视频文件（按真实扩展名返回 Content-Type）
GET  /api/videos/{vid}/cover      封面（本地缓存/按需抓取/占位图；创建任务不预取）
GET  /api/search                    按范围搜索 `q` + `vid` + `src=asr|ocr|visual|ent|all`（`asr`=字幕转写；`ocr` 同时搜画面文字与画面语义；`visual` 只搜画面语义；`all` 含三通道不含实体）
GET  /api/settings | PUT            设置读写（密钥掩码；__CLEAR__ 清除且不回退已保存值；四项/预设按合并后组合原子校验）
GET  /api/providers                 AI 总结服务商固定 11 个预设（公开路由与静态默认模型，不含密钥）
POST /api/settings/models           用当前草稿 api_base/api_key 代理一次上游 GET {api_base}/models；空值或掩码回退已保存/环境变量，__CLEAR__ 不回退已保存密钥；经共享 http_redirect 只跟随同源重定向、最多 3 跳，Authorization 只在同源跳转内保留；20 秒、2 MB、最多 500 个；只返回列表不落库
POST /api/settings/test|test-asr|test-vision  总结/豆包/画面语义模型连接测试（可用当前未保存草稿；空/掩码回退已保存值，__CLEAR__ 只允许环境变量兜底）
GET  /api/videos/{vid}/summary    总结读取
POST /api/videos/{vid}/summarize  手动生成总结（`?force=1` 强制重生成；否则按三通道 `input_digest` 判缓存；轮次已推进返回 409）
```

---

## 七、已知限制与后续方向（已评审、未实施）

1. **资源受限并行的代价**：本地字幕转写、本地分离、画面文字转写共用 1 个 CPU 许可串行执行，画面语义转写网络请求可与之重叠；音频提取与共享抽帧仍并行。这是有意避免 OCR 的多个 ONNX 线程与 ASR/分离同时超订本地 CPU，代价是三个本地 CPU 模块不再互相重叠；真实机器上的总耗时变化尚未测量，不得当作提速承诺。第十八阶段起，云端字幕转写的网络等待**不持**该许可（云端转写与本地画面文字转写可重叠），云端失败回退本地时重新取得许可、回退后的本地转写仍互斥；OCR 只复用字节完全相同（SHA-256）的帧，不做近似去重，真实视频的重复帧比例与提速比例均未测量。云端画面语义转写的暂停/删除在单次 HTTP 请求边界生效，长视频与豆包批处理仍受服务商延迟影响；
2. **长内容上下文（全量时间轴 ≠ 总结输入预算）**：时间轴与结果表保留完整抽样（最多 400 帧的 OCR 结果与画面语义预算内产生的画面语义块全部落库），但每次模型调用另有预算——总结按**字幕转写段 + 画面文字块 + 画面语义块合计**判断：`>600` 条或 `>20000` 字触发 map-reduce，按时间轴装箱切片（每片至少 9000 字预算、片数上限 24），每片同时携带该时间窗的三类内容；Map 合成文本受 28000 字硬上限约束，Reduce 只接收片摘要与候选；成功片不足一半时降级为三通道合并后的均匀采样（≤28000 字，保留开头/中间/结尾）。未超阈值时单次调用携带阈值内的全部 OCR/画面语义原文；ASR 渲染文本超 28000 字时改为均匀采样。无 ASR 的超长纯画面内容会按三通道规则进入分层，但仍受总结模型上下文限制；
3. **画面语义质量与成本**：画面语义模型默认关闭，只有用户显式开启才调用（qwen3.8-omni-flash 使用 `reasoning_effort=none`）；每次任务默认只送 24 帧/4 批（从全时间轴均匀选取并保留首尾），`max_tokens≤4096`，失败重试一次后降级并保留 ASR/OCR。**真实质量评测仍待做**：仓库没有任何真实视频上的覆盖率、细节召回率、画面语义错误率或盲评测量，不得引用历史实验数字当作结论。正式默认推荐前须补齐这些指标，并达到细节召回率较本地 OCR +10 个百分点、画面语义错误率 ≤2%、盲评分 +0.3/5；
4. UI 极端窗口尺寸无约束；视频类别由用户选择，插件不做内容自动分类；
5. 本机网页仍无鉴权，仅本机绑定；插件必须使用配对令牌，且配对码与配对后的 Bearer 凭据是同一字符串（校验副本用后删除、凭据保留到下次生成新码）。这是为兼容现有插件“粘贴一次码即可长期请求”而做的取舍：码一旦泄露，在重新生成前都可作为 Bearer 使用；
6. **插件超时只是客户端上限**：`本机服务响应超时（40 秒）`到点中止的是插件这次 fetch，不会取消本机服务已经开始的下载/解析/任务；服务端没有按请求取消的接口。真实 Chrome/Edge 中 MV3 Service Worker 是否会在 40 秒前被挂起、`AbortController` 是否按预期中止、消息通道与标签页创建行为，均未实测；第十七阶段的保活端口只在离线 Node `vm` 中验证了连接与断开调用，不能证明真实 MV3 在 30 秒空闲后仍保留后台；因此不得把“加了超时”或“加了保活端口”当成“插件卡死已由实机证明根治”；
7. OCR 单帧耗时受内容、CPU 争抢与并行配置影响；第十九阶段固定 36 帧实测当前 4×2 最优，但结论只限本机与样本；现有 11 组帧文件的 SHA-256 精确重复率均为 0%，热点近似候选又全部存在文字变化，因此不得默认启用近似复用，也不得宣称普遍提速；
8. **单行高于视口的极端情况**：首/末段缓冲是 `max(0, 视口/2 − 行高/2)`。当某一字幕行自身高度超过滚动视口（极窄窗口 + 超长文本）时缓冲降为 0，无法同时做到“整行可见”和“行中心居中”；这是几何约束，不是回归失败。当前自动化只覆盖行高小于视口的场景，真实窄宽下的像素表现未验收；
9. **面板与原生对话框的浏览器边界**：三视图的状态隔离、统一画面时间轴、按视图搜索、实体视图状态、总结计时和对话框交互均由 Node `vm` 真实执行 `web/app.js` + DOM 夹具验证，另有静态契约；该夹具不能替代浏览器原生焦点、Esc、backdrop、播放跟随或像素级重排。画面时间轴中 OCR 块没有帧字段，帧名显示“帧 —”；搜索结果上限 50 条，画面语义检索是 `text/verbatim` 子串匹配（SQL `LIKE`），不做分词、不检索帧图像内容；
10. **总结计时与恢复**：运行起点持久化在 `summaries.started_at`，SSE 首帧快照让刷新后的页面恢复同一计时且不重复 POST 总结；服务启动时把遗留 running 转为可重试终态，包裹旧成功内容时恢复 done 并保留中断 error。后台标签页的浏览器节流是否让跳动变慢未实测，`done` 后显示的 `total_ms` 才是服务端测量值；启动恢复以单机单服务为前提，不解决两个服务实例共用同一数据库的跨进程竞争；
11. **任务行阶段耗时只有夹具/布局引擎级证据**：阶段标签的过滤（展示秒数 >0）、术语与局部刷新由 Node `vm` 执行 `web/app.js` + DOM 夹具断言，布局由 Edge headless 对真实 `index.html`/`app.css`/`app.js` 测量（视口 1256/776/576 宽无横向溢出、窄栏 154px 阶段区换 3 行、宽栏单行、4 个操作按钮仍在行内）；**没有做像素截图，也没有在真实 Chrome 中操作**：阶段标签更多时的视觉密度、暂停/等待确认状态的窄栏换行、SSE 每 2 秒局部更新阶段区是否闪烁均未验收。阶段耗时来自后端 `stage_timings` 毫秒值并向下取整为整秒：0–59 秒显示 `Y秒`，≥60 秒显示 `X分Y秒`；原始值 ≤0、字段缺失（未启用）与换算为 `0秒` 的阶段都不显示。
12. **结果与媒体完整性只做离线契约，不含真实故障注入**：`done` 后提交备份异常、重建清备份、创建失败清理都只在临时 SQLite 上用 mock 触发；抽音频/下载只 mock `pipeline.run`，用合成文件验证临时 WAV 与成品筛选。**没有运行真实 ffmpeg/yt-dlp，没有真实磁盘写满、进程强杀、断电或平台断点续传场景**；真实下载中断后磁盘上的临时文件形态、跨文件系统 `os.replace` 行为、Windows 占用文件时的重命名都未实测。
13. **总结轮次栅栏的边界**：`_summary_rounds` 只是进程内登记，只在单机单服务前提下工作；两个服务实例共用同一数据库时不提供跨进程栅栏，跨重启的 running 总结仍由启动恢复收口。轮次作废不会取消在途 HTTP 请求，已经发出的 LLM/检索调用仍可能计费；SSE 终态发布前的轮次复核与 `events.clear` 不是同一原子操作，极端交错下校验与发布/清空之间仍有微窗口。`videos.result_epoch/result_complete` 目前会随 `GET /api/videos` 的 video 字段原样返回，没有隐藏或改名，前端不消费它们。
14. **插件契约与弹窗可靠性**：未配对 403 CORS、重处理保留 backend、封面按需获取、内联付费确认、预设/任务持久化、SW 保活端口、短链变体、徽标 best-effort 与配对防双击都由临时 SQLite、ASGI 测试客户端、Node `vm` + mock `chrome`/`fetch`/`storage` 或两侧逐对比较验证。**第二十七阶段已在 Edge 158 中加载真实 MV3，并实测精确 Origin、配对、40/45 秒超时、真实工具栏弹窗与 worker 断开恢复；但 Chrome、Service Worker 自然回收、内联确认的焦点/Esc/像素、真实云端任务与真实配对码消费仍未验证**。封面按需路径只用 mock 的 `download_thumbnail`/成片抽帧验证，没有运行真实封面下载或 yt-dlp。
15. **安装与可复现交付未在新机器验证**：第二节的安装步骤依据仓库文件（`requirements.lock.txt`、`config.example.json`、`一键启动.bat`、`douyin_grab.py` 等）与当前开发机的 `where` 输出整理，**未在新机器、全新 Windows 用户目录或干净克隆（不含 `.venv/`、`models/`、`data/`、`browser_profile/`）上从零走通**；ffmpeg/ffprobe/curl/Node/Edge 只有“在 `PATH` 上”的要求，没有版本锁定、离线安装包或自动安装；Whisper 首次下载依赖网络与镜像可用性；说话人分离模型没有下载逻辑，必须手动放置；Chrome 仍未加载插件；Edge 158 的真实加载、配对与提交已在第二十七阶段实测，本阶段未重复。当前工作区仍有已修改未提交文件；本文不把它们写成已提交或已纳入 Git，实际 Git 交付状态以主代理提交后的 `git status`/`git ls-files` 为准。
16. **全局处理设置只有离线契约**：五预设映射、单一全局四项开关、新建/未定制任务跟随全局、仅 `reprocess` 写 `options_customized=1`、旧任务迁移为 0 且旧非空值不算定制、任务行 OCR 只读、网页设置收敛与提示浮层、插件同步与显式提交、分秒耗时都只由临时 SQLite、Node `vm`/DOM 夹具与静态 HTML/CSS/JS 断言覆盖。**没有在真实 Chrome/Edge 加载插件，也没有验证真实插件与本机服务的设置同步、真实全局设置往返或显式提交流程；没有在真实浏览器跑全尺寸/全视口 UI**，提示浮层在窄栏、长文案、浏览器缩放和高 DPI 下是否挤压、遮挡或裁切未验收；真实像素截图、真实点击与真实 SSE 联调同样未做。
17. **第三十六阶段只有离线与临时库证据**：设置原子校验/凭据三态、模型列表与总结的同源重定向、`/stream` MIME、旧 B 站 source 查重、抖音目标绑定与严格选流、暂停轮次收口、OCR 块连续性、深链与跨标签页新轮次都只由临时 SQLite、mock `urlopen`/`httpx`、Node `vm`/DOM 夹具与静态契约覆盖。**没有调用真实服务商 `/models` 或 LLM、没有运行真实抖音页面/Edge 抓取、没有在真实浏览器验证深链/焦点/多标签 SSE**；同源 302 的逐跳与 POST→GET 旧 body 头清理只在本机回环 HTTP 服务上实测，未向真实服务商验证；真实平台重定向、短链落地、推荐流跳转与验证码场景均未联网验证。
18. **锁与查重的进程边界**：`_SETTINGS_LOCK` 只是进程内 `RLock`，单机单服务前提成立；两个服务实例共用同一数据库时，设置部分保存、凭据清除与密钥写入仍可能跨进程交错。旧 B 站 source 查重会扫描 `platform='bilibili'` 的行并逐行比较身份，大库下的新建延迟未测量，且只做精确 `(BV/av 号, 分P)` 匹配，不做模糊匹配；旧行不会被改写。
19. **抖音目标绑定依赖页面证据**：目标作品来自输入 URL、`/video|/note` 路径、`modal_id` 或最终落地页；真实抖音 SPA 的内部跳转、推荐流自动播放、验证码与登录态过期都只有单元测试与抓取脚本的离线分支。音视频同源判断依赖 ffprobe 时长，容差取 0.25s 与 2% 中较小值，时长缺失即拒绝合并；单条静音视频没有独立音频时明确返回视频本身，不进入合并；多条音频候选落在容差内时取与视频时长差最小者。真实视频的音轨选择质量与合并结果未实机复测。
20. **第三十七阶段仍只有离线与本机回环证据**：搜索 LIKE 字面匹配、封面占位 SVG 转义与 24h 负缓存、共享 `http_redirect`（模型列表/总结/画面语义/云端 ASR）、SSE `asyncio.Queue` 异步订阅、`forget_lock` 与 Pillow 弃用清理都由临时 SQLite、mock `urlopen`/LLM/ASR、Node `vm` 与静态契约覆盖；重定向的逐跳校验只在本机回环 HTTP 服务上实测。**没有向真实服务商、豆包或画面语义服务发起重定向，没有真实 SSE 断开/重连压测，也没有验证真实 Pillow 版本差异以外的图标渲染。**

---

## 八、开发规范（本项目强约束）

1. **本文档是唯一权威**：行为变化先改本文再改代码；不新建平行文档；
2. **验收清单驱动**：每个改动必须先写可量化验收条目；
3. **回归先行**：改前全部离线测试全绿，改后仍全绿；新行为必须先有失败测试（RED），再最小实现到通过（GREEN）；
4. **契约保护**：改表结构走 `init()` 迁移；改 SSE 事件/响应字段两端同步；新增结果表按用途挂 `RESULT_TABLES`/`ALL_RESULT_TABLES`/`USER_METADATA_TABLES`/`TASK_TABLES`；
5. **批次提交**：一批一个 commit，可单独 revert；
6. **禁补丁式叠加**：新功能必须回答「改哪个文件、影响哪些契约、验收哪几条」，否则先补设计；
7. **安全红线**：密钥只进 DPAPI 加密的 settings 或环境变量，绝不落文件/日志/git；服务不暴露公网；
8. **命名分层**：用户可见文案按第一节「术语：用户可见名称与内部标识」表，不混用旧称；内部标识（`local`/`doubao`、`asr`/`ocr`/`visual`/`ent`、`vision_enabled`、`src=visual`、API 路径、SSE 事件名、表/列名）不在改名范围内，改文案不得顺带改标识。

---

## 九、实现与验证状态（量化）

验证分三层：已实现、自动化验证、真实环境验证（浏览器/云端）；进行中事项单列，不能互相替代。

> **事实优先级**：插件实机状态以**第二十七阶段**的 Edge 158 实测记录为准（真实 MV3、配对、提交/复用、深链、40/45 秒、工具栏弹窗 360×513）；第三、十七、二十、二十二、二十三、二十六阶段文字中的“未加载/未渲染”只描述**当时**的验证边界，不代表当前状态。Chrome、Service Worker 自然回收、真实云端任务、所有窗口尺寸/屏幕阅读器与像素级视觉仍未验收。

| 层级 | 当前事实 |
|---|---|
| 已实现 | 代码、数据库迁移与前端入口已落地（见第三–六节）；不代表已经在真实视频、真实浏览器或云端服务上跑通 |
| 自动化验证 | 2026-12-02 第三十七阶段（外部审计修复收尾）后执行 `unittest discover -s tests -t .`：本机 **1024 项通过、0 失败**（`Ran 1024 tests in 136.471s`）；测试使用临时 SQLite 与临时 work 目录，外部服务 mock，`tests/__init__.py` 的离线守卫拒绝非回环 socket/DNS，不触碰生产数据。不含 `data/` 的干净副本沿用第二十四阶段复跑记录 |
| 真实浏览器验证 | 网页：Kimi Code 内置浏览器完成交互验收，Edge headless 做过布局几何测量；第三十三阶段在 Edge headless 中对真实 8000 服务做只读冒烟（tab 切换与 `aria-labelledby`、设置焦点陷阱与 Esc 回位、实体筛选/11 chips，无 console error）。插件：**Edge 158 真实 MV3** 已实测配对、提交/复用、深链、40/45 秒超时、worker 断开恢复与 360×513 工具栏弹窗。**Chrome、Service Worker 自然回收、所有窗口尺寸/屏幕阅读器/像素级视觉仍未验收** |
| 云端真实调用 | **未执行**：没有发起豆包 ASR、画面语义模型、LLM 总结或联网检索的联网/付费请求；这些路径只由 mock 覆盖 |
| 真实质量评测 | **未执行**：没有真实视频上的 OCR/画面语义覆盖率、细节召回率、事实错误率或盲评数据；第七节的门槛只是待达标目标，不是已验证收益 |
| 历史阶段细节 | 见[附录 A](#附录-a阶段变更与验证边界)；当前行为与状态以正文和本节为准 |

第二十九至三十七阶段新增验收（未并入下表 1–96 编号，避免重排历史编号）：

- 实体与工具单一源：`tools` 只由 `type=tool` 实体派生；同名实体按 `(type, 规范化名称)` 合并、同名多角色分别保留；旧 `tools` 读时并入实体并回填真实时间/证据；`entity-unified-v4` 只让下一次 summarize 重算。
- 链接与筛选：`safeUrl` 只接受完整 `http(s)://`；每个实体带「链接/搜索/播放」三个矢量动作，有官网时链接动作打开官网，无官网或非法值退回 Bing 搜索，播放动作跳到实体时间点；关键实体有「全部/工具」筛选，右侧无独立工具清单；三个动作的 aria-label 属性只转义一次。
- SSE 补发：快照带 `stream_id` 与 `seq`；`after` 为负/超前或 `stream_id` 不匹配时从 0 重放，前端在 `stream_id` 变化时清零游标、快照 `seq` 直接成为新游标；快照只拦截早于它的 `status/stage/summary`，`ready/speakers/extras/deleted` 补发放行。
- 说话人与 staging：ASR 内存段补 `idx` 后再算命名签名；`commit_staging(vid, epoch)` 只删本轮备份；失败重处理恢复 `force/options_customized/skip_download/asr_backend_override/progress/error`。
- 设置与凭据：四项/预设在进程内锁下按合并后的最终组合原子校验；`__CLEAR__` 不回退已保存密钥；测试连接与模型列表使用输入框当前草稿，云端字幕转写测试与真实执行共用环境变量注入。
- 抖音与历史查重：抖音只消费目标作品流、重定向到其他作品即失败、音视频按时长校验同源；旧版 B 站 source 按 `(BV/av 号, 分P)` 精确复用，搜索页与空参数不再制造第二个 source。
- 暂停与 OCR：共享抽帧/模块取消落 `cancelled`，快速 resume 不把空结果落 `done`；`done` 写入不覆盖暂停时的阶段/进度/完成时间；OCR 相邻同文只合并连续位置，取消计数为真实完成数。
- 安全与长音频：封面抓取限公网/端口/重定向/大小/`image/*` 并重编码；云端无公网 URL 时超过 20MB 直接回退本地；`download_generic` 按进程树清理；`/stream` 按扩展名返回 MIME；模型列表、AI 总结、画面语义与云端 ASR 共用 `http_redirect`，只跟随同源重定向。
- 可访问性：设置面板 `aria-modal` + 焦点陷阱；任务行 `role="listitem"`；`#moduleStatus` 仅状态切换时 `aria-live="polite"`；说话人 tab 与实体筛选重绘后恢复焦点，Esc 只关展开提示且不丢焦点。
- 外部审计修复（第三十七阶段）：搜索 `%`/`_`/反斜杠按字面值匹配；封面占位 SVG 转义平台名，失败写 `cover_failed_at` 做 24h 负缓存、成功清空；模型列表/总结/画面语义/云端 ASR 共用 `app/http_redirect.py`；SSE 改用 `asyncio.Queue` 异步订阅；删除任务调用 `llm_summary.forget_lock`；品牌图标测试改用 Pillow 13 的 `get_flattened_data()`。

以下 1–96 条均指**已实现且被对应验证覆盖**；第 88 条是第十八阶段离线契约，第 89 条是第十九阶段真实帧只读基准，第 90 条是第二十阶段安装/启动契约，第 91 条是第二十一阶段系统图标契约，第 92 条是第二十二阶段七套主题色契约（静态与对比度计算证据，不含真实浏览器主题切换），第 93 条是第二十三阶段全局处理设置契约（离线迁移/作用域/DOM 证据，不含真实插件同步与全尺寸 UI 实机验收），第 94 条是第二十四阶段服务商与模型选择（离线预设/代理/前端证据，真实服务商模型列表与真实浏览器密码管理器未实测），第 95 条是第二十五阶段分享特征识别（离线纯函数证据，不联网解析短链），第 96 条是第二十六阶段插件弹窗卡死修复包（离线 Node `vm`/静态契约证据，不含真实 MV3 弹窗与 Service Worker 生命周期）。不把单一样本或离线契约外推为真实环境验收；标注「真实浏览器待验证」「云端未实调」的条目只是代码与离线用例已就绪，未做真实环境验收。回归测试全部使用临时 SQLite 与临时 work 目录，不发起外呼（本机回环仅用于本地夹具）、不触碰生产数据；本机当前 **1024 项通过、0 失败**；干净副本沿用第二十四阶段复跑记录。

| # | 验收条件 | 对应测试（未标注文件者为 `tests/test_worker_protocol.py`） |
|---|---|---|
| 1 | 对同一 vid 连续 `worker.submit` 2 次：队列中恒为 1 条，pipeline 只执行 1 次；取出后再次 submit 可重新入队 | `test_submit_dedupes_same_video_while_queued`、`test_duplicate_submit_runs_pipeline_once` |
| 2 | 队列含 `done/failed/interrupted/awaiting_confirm/paused/pending` 各 1 条：`pipeline.process` 仅对 `pending` 调用 1 次；直接调用 `pipeline.process` 处理前 5 种状态时状态字段不变 | `test_worker_skips_non_runnable_statuses`、`test_pipeline_process_ignores_non_runnable_entry_status` |
| 3 | 任务异常时，回滚失败 / failed 落库失败 / failed 事件发布失败三种情况各自成立：后续任务仍被处理 1 次，worker 不退出 | `test_worker_survives_rollback_failure`、`test_worker_survives_failed_status_write`、`test_worker_survives_failure_event_publish_error` |
| 4 | 运行中在 ffprobe 窗口暂停：pipeline 在 2s 内以 `_Paused` 让出，状态保持 `paused`；worker 继续处理下一任务 1 次，且暂停任务无 `error` | `test_pipeline_pause_in_probe_window_yields_and_keeps_paused`、`test_worker_yields_paused_task_and_processes_next` |
| 5 | 暂停期间写 `pending/downloading/processing` 均不改变 `paused`；resume 后恢复原状态且只入队 1 次 | `test_pause_during_probe_window_not_overwritten_by_status_write`、`test_resume_during_yield_requeues_once_and_reruns` |
| 6 | 让出过程中 resume：该 vid 的 pipeline 调用次数 = 2（中断 1 + 重新处理 1），补入队次数 = 1 | `test_resume_during_yield_requeues_once_and_reruns` |
| 7 | 重新处理时已有 `video_path` 文件：`download` 调用 0 次 | `test_pipeline_reuses_downloaded_video_on_resume` |
| 8 | 同一视频 `publish → clear → publish`：第二条 seq 严格大于第一条；带旧 `after` 游标重连可收到清理后事件 | `test_events_clear_keeps_monotonic_seq_for_reconnect` |
| 9 | 任务记录删除后检查点抛 `_Canceled`（删除仍正常取消） | `test_checkpoint_still_cancels_deleted_task` |
| 10 | `start()` 在线程已死时拉起 1 个新线程 | `test_start_recovers_dead_worker_thread` |
| 11 | 同一 vid 并发 2 个 `continue` 请求：成功 1 个、409 1 个、`worker.submit` 1 次、状态 `processing`；`reprocess` 同样只成功 1 个 | `test_api_lifecycle.py` 的 `test_concurrent_continue_enqueues_exactly_once`、`test_concurrent_reprocess_enqueues_exactly_once` |
| 12 | 对 `processing` 任务 `continue` 或 `force` 重建：返回 409，`worker.submit` 0 次、状态/结果不变；对 `done` 任务 `force` 重建：回到 `pending`、旧 segments 清空、入队 1 次 | `test_continue_on_running_task_returns_conflict`、`test_force_create_conflicts_with_running_task`、`test_force_create_rebuilds_finished_task` |
| 13 | `continue` 前存在旧事件：调用后 `events.recent` 为空，再发布 1 条时 seq 严格大于旧 seq；`reprocess` 后缓冲仅剩 1 条新一轮 `status=processing` 事件 | `test_api_lifecycle.py` 的 `test_continue_clears_old_sse_buffer_and_keeps_seq_monotonic`、`test_reprocess_clears_old_sse_buffer_before_new_round` |
| 14 | 总结缓存：三通道计数与 `input_digest` 全匹配时调用 0 次；带旧 error、缺 `segments_total`、旧缓存缺 `input_digest`、ASR 段变化、OCR 内容变化（段数不变）、画面语义内容变化、画面语义条数变化均调用 LLM 1 次；`force=true` 绕过有效缓存；`force` 重生成失败返回 500 且旧 overview 保留、error 落库；成功总结落库 `ocr_total/visual_total/input_digest` | `test_summary.py` 的 `test_valid_cache_avoids_llm_call`、`test_segment_change_invalidates_cache_and_regenerates`、`test_cached_error_does_not_hit_cache`、`test_missing_segments_total_does_not_hit_cache`、`test_legacy_cache_without_input_digest_does_not_hit_cache`、`test_ocr_content_change_with_same_asr_count_invalidates_cache`、`test_visual_content_change_with_same_asr_and_ocr_invalidates_cache`、`test_visual_count_change_with_same_asr_count_invalidates_cache`、`test_summarize_records_channel_fingerprint_and_reuses_cache`、`test_force_bypasses_valid_cache`、`test_force_failure_keeps_old_success_summary` |
| 15 | 后台总结：`skipped` 结果广播 `running→skipped` 且 `error=""`；`None` 失败广播 `running→failed` 且带落库 error；成功广播 `running→done`；终态后释放事件缓冲 | `test_api_lifecycle.py` 的 `AutoSummaryEventTest` 3 项 |
| 16 | `db.update` 仅传 status（downloading/failed/interrupted/awaiting_confirm/done）均执行成功；`paused` 保护对任意状态写均成立，`_force_status` 逃生口仍可显式改状态；`db.transition` 仅传 status 命中 1 次、重复命中 0 次、非 from 状态 0 次且不写附带字段 | `test_api_lifecycle.py` 的 `DbUpdateTest` 6 项 |
| 17 | ASR 段回调抛错：字幕转写以 `ASRError` 中止（异常链指向原错误）、仅首段回调后停止、云侧不触发本地回退；读超时/非法 JSON/响应类型异常均收敛为 `ASRRequestError` 并在云侧回退 1 次 | `test_asr_dispatch.py` |
| 18 | 平台识别只看主机名（路径/参数含平台名不误判）；分享文案 URL 在首个中文字符处截断；标题噪声与粘贴残留被清洗 | `test_metadata_urls.py` |
| 19 | `summarize_async` 锁忙返回 `{"status":"skipped","error":""}`，与真实失败 `None` 可区分；跳过不抢也不误放他人持有的锁 | `test_summary_async.py` |
| 20 | 外部 Host 的 ASGI GET 返回 400；外部 Origin/cross-site 写请求 403；本机 Host/Origin 与无 Origin CLI 可用，GET/SSE 不被 Origin 拦截 | `test_security_api.py` 的 Host/Origin 行为测试 |
| 21 | `.txt` 本地导入 400；local source 不一致、非媒体、越界 stream/cover 均 404；合法本地媒体与 work 产物可读取 | `test_security_api.py` 的 LocalImport/StreamCover 测试 |
| 22 | 未知设置、非 str 密钥、非 bool 开关、非本机 HTTP api_base 均 400 且数据库无对应行；合法设置可往返，历史非 str 密钥读取不崩 | `test_security_api.py` 的 SettingsValidation/DbSecretDefense 测试 |
| 23 | DPAPI 不可用时 seal 抛错而非返回明文，密文不会作为 Key 使用；长度 ≤10 的密钥仅显示 `***` | `test_security_api.py` 的 SecretboxFailure/SecretMask 测试 |
| 24 | pipeline.run 正常返回 CompletedProcess；超时和 checkpoint 取消均终止并等待进程，terminate 无效时 kill；抖音取消调用 `taskkill /T` | `test_process_cancellation.py` 的 RunCancellationTest |
| 25 | 本地 ASR 第 3 段前停止会 close 生成器；云轮询可中断；两种取消均抛 ASRCancelled 且不触发 local 回退 | `test_asr_dispatch.py` 的 CancellationTest |
| 26 | OCR 真实 Python 子进程 stdout/stderr 正确回收；ffprobe/ffmpeg 超时与取消均清理，逐帧取消返回 cancelled 且不落库 | `test_ocr_frames.py`、`test_process_cancellation.py` |
| 27 | 旧 videos 表补观测列；完整流水线含 frames/vision 的计时均为非负整数毫秒，list/timeline 返回同一对象 | `test_stage_timings.py` |
| 28 | OCR partial/failed/skipped 分别落状态与原因并广播；partial 不覆盖 ASR fallback 的 videos.error，任务仍可 done | `test_ocr_status.py` |
| 29 | 画面视图区分进行中/失败/部分/关闭/真空；ocr_status 只更新同 id 当前任务且只重绘画面视图；stageText 有 polite 状态播报且不抢焦点 | `test_web_contracts.py` 的 ObservabilityContractTest；真实浏览器待验证 |
| 30 | OCR num_threads 缺省/非法值为 2，1/8 边界有效；Global/Det/Cls/Rec 的 intra/inter 参数全部一致 | `test_ocr_frames.py` 的 ThreadConfigTest |
| 31 | diarization 配置节缺失时不构造 Diarizer，任务仍完成且记录并行阶段计时；配置模板默认 enabled=false | `test_stage_timings.py` 的 DiarizationDefaultTest |
| 32 | OCR 默认 4 worker 并行且保持帧顺序/部分失败/取消语义；每 worker 独立引擎，1 worker 兼容旧串行路径，慢帧不阻塞空闲 worker | `test_ocr_frames.py` 的 ParallelWorkerTest |
| 33 | 处理中/暂停/等待确认都显示当前累计时长，列表重建不出现省略号；完成后显示 started_at→finished_at；耗时只出现在任务行（总耗时 chip + `.job-stages` 阶段区），播放器下方状态行只显示状态/阶段/错误 | `test_ui_regressions.py`、`test_web_contracts.py::test_stage_timings_live_on_the_task_row_not_in_stage_text`；真实浏览器计时待验证 |
| 34 | 设置页可读写分离布尔开关，显式保存覆盖 config，缺省关闭 | `test_diarization_settings.py`；真实浏览器设置待验证 |
| 35 | 播放器在视频卡剩余空间内 contain 适配，不挤压字幕；极端窗口下由 `main` 滚动降级；当前段按 segment id 高亮，非跟随状态下不自动滚动（未断言“至少 5 条字幕”，该旧声明已删除） | `test_ui_regressions.py`；Edge headless 800×600 实测 `main` 滚动降级；真实多视口浏览器待验证 |
| 36 | 分栏支持鼠标/触摸/键盘并处理 pointercancel；设置支持 Esc、焦点进入/归还；嵌套按钮不触发行选择 | `test_ui_regressions.py`；真实浏览器交互待验证 |
| 37 | 视频/字幕为独立卡片，字幕卡最少 360px；垂直拖拽与方向键调整；seek 不跳页 | `test_ui_regressions.py`；真实浏览器播放/尺寸待验证 |
| 38 | 删除无消费者 API/状态/兼容包装和无效样式；字幕转写段回调发现删除立即抛 `_Canceled`，不再维护旧 canceled 标记或 worker 运行集合 | `test_process_cancellation.py` + 全套回归 |
| 39 | 说话人开关同时控制本地/豆包；关闭无 speaker 落库/事件，开启豆包不重复本地分离；云处理时间不拆分冒充分离耗时 | `test_asr_dispatch.py`、`test_ocr_status.py` |
| 40 | 任务区支持动态平台/状态/标题筛选，重新处理圆形箭头独立于播放；计时无重复轮询和整行重建 | `test_ui_regressions.py`；真实浏览器筛选待验证 |
| 41 | 设置五区、开关右对齐、说明可悬停/聚焦/点击/Esc；测试当前草稿且不落库，**三个模型测试按钮**固定在各自卡片底部 | `test_ui_regressions.py`、`test_settings_draft.py`；真实浏览器设置待验证 |
| 42 | 正常播放字幕卡内居中，使用实际滚动视口与真实行高，首/末段缓冲为“半视口减半行高”，顶/底边界也完整居中；seek/暂停不滚动，手动滚动可暂停跟随并回到当前；长行不横向溢出，末行不被卡片裁切 | `test_ui_regressions.py`、`test_web_contracts.py`、`test_frontend_behavior.py` 的 DOM 几何场景；Edge headless 合成时间轴实测：字幕卡高 360px、pane 259px（有说话人标签栏 220px）、首中末段居中误差 ≤0.4px、卡片/pane 无横向溢出；真实播放/点击与像素待验证 |
| 43 | 总结记录检索/分段/汇总/总耗时和重试；分层最多 2 路并发、保持顺序与既有降级 | `test_summary_timing.py`；真实 LLM/检索未实调 |
| 44 | 本地引擎时豆包配置区隐藏且无焦点入口，切到豆包后完整显示；OCR 模型名、本地说明与提示图标单行不重叠；字段标签提示向右展开且不越出设置面板左边界 | `test_ui_regressions.py`；真实浏览器设置待验证 |
| 45 | 四项开关可持久化并迁移旧库（第二十三阶段改为单一全局设置 + 仅重新处理局部覆盖，见第 93 条）；四项全关或无 ASR 开分离均拒绝；关闭 ASR 时仍可跑完整时间轴 OCR 抽样（总结输入仍受预算） | `test_task_options.py` |
| 46 | OCR 与画面语义共享完整时间轴抽样（不做近似去重；字节完全相同帧按 SHA-256 复用识别结果并保留各自时间戳，见第 88 条）；画面语义只按预算均匀选帧并保留首尾，输出带时间、帧名和原文；画面语义重试一次后失败不丢 ASR/OCR | `test_vision_understanding.py`、`test_vision_budget.py`、`test_ocr_frames.py`；云端画面语义未实调 |
| 47 | 音频提取与抽帧并行；本地字幕转写/分离/画面文字转写受同一 CPU 许可串行、绝不重叠，云端字幕转写的网络等待不持许可且回退本地时重新取许可（见第 88 条），画面语义可与本地计算重叠；输入未就绪不启动；暂停/删除能取消许可等待者并落 cancelled，done 不被提前写入 | `test_parallel_pipeline.py`、`test_process_cancellation.py`；真实机器上的耗时影响未测量 |
| 48 | 无 ASR 时可凭 OCR/画面语义总结；OCR 覆盖全时间轴抽样，画面语义按预算选帧、与 OCR 分源存证；分层按三通道合计触发，Map 覆盖三通道，Reduce 受 28000 字硬上限 | `test_summary.py`、`test_parallel_pipeline.py`；真实 LLM 总结未实调 |
| 49 | 姓名只接受明确证据并可手动校正；完整/单人横向标签过滤同一字幕源，重新处理仅在分组签名稳定时保留手动映射 | `test_speaker_names.py`、`test_ui_regressions.py`；真实分离模型/LLM 命名与浏览器改名待验证 |
| 50 | 画面语义转写关闭时其模型/地址/密钥不可见不可聚焦；密钥只走 DPAPI；示例配置 `vision.enabled=false`，预设不预置画面语义（第二十三阶段改为五预设后，只有画面理解/全量分析开启，见第 93 条）；快捷标题在下拉中不换行 | `test_ui_regressions.py`、`test_security_api.py`、`test_vision_budget.py`；云端画面语义测试接口未实调 |
| 51 | 插件预设准确映射四开关（第二十三阶段为五预设 + 自定义），预设不默认开启画面语义、默认「字幕转写」且点击才提交；三站点规范化链接（B站 BV/av、b23/bili2233、抖音 video/note/`modal_id`/`v.douyin`、YouTube watch/shorts/embed/live/youtu.be/nocookie），无内容自动分类、无全局任务状态 | `test_extension.py`、`test_extension_behavior.py` 的 SiteConsistencyTest；真实 Chrome/Edge 加载待验证 |
| 52 | 未配对插件写请求 403；精确插件 Origin+Bearer 配对后可用；其他网页和错误令牌不可用；配对码一次性消费、非法 Origin 不消费、新码使旧配对失效 | `test_security_api.py` 的 ExtensionOriginTest/ExtensionPairingTest、`test_extension.py`；真实插件配对待验证 |
| 53 | 画面语义测试使用当前草稿且不落库；设置页无高级选项；抖音标题去除播放量/日期/时间/随机前缀，封面路径或标题变化立即重建任务行并更新图片 URL | `test_settings_draft.py`、`test_metadata_urls.py`、`test_ui_regressions.py`；云端测试与真实浏览器待验证 |
| 54 | 插件本机请求带 AbortSignal 与 40 秒上限：超时中止 fetch 并返回含“超时/40 秒”的中文；弹窗等待后台 45 秒后恢复可操作状态，但配置非法时按钮保持禁用；断网/未配对/HTTP 错误分别映射为中文，HTTP 详情优先；配对失败不覆盖已有令牌 | `test_extension_behavior.py` 的 ServiceWorkerBehaviorTest/PopupBehaviorTest；真实计时与 MV3 生命周期待验证 |
| 55 | 规范 source 已存在时 `POST /api/videos` 在解析/封面/入队之前返回 `reused`：`metadata.parse` 0 次、`download_thumbnail` 0 次、`worker.submit` 0 次；脏分享文案经零网络规范化命中，本地文件二次导入同样命中；复用仍校验四开关；并发双创建只留 1 条；force 撞运行中赢家 409；查不到冲突行时不假装复用；新建/复用响应键集合不变 | `test_create_reliability.py`；真实平台重定向未联网验证 |
| 56 | 配对码只在生成响应显示一次，`GET /api/settings` 不含码；成功配对后同码再配对 403；非法 Origin 在消费前 403、不消费码；并发配对仅 1 个成功；新码清空 Origin 并轮换 Bearer，旧凭据失效；通用 `PUT /api/settings` 拒绝插件控制三键；非 ASCII 码 403 且不消费 | `test_security_api.py` 的 ExtensionPairingTest；真实插件配对待验证 |
| 57 | 插件 `VideoSites.canonicalize` 与 Python `metadata.normalize_url` 在 19 个 B站/抖音/YouTube URL 变体上逐项相等；服务端创建任务先做零网络规范化再查重，并保存规范 `source` | `test_extension_behavior.py` 的 SiteConsistencyTest、`test_extension.py`、`test_create_reliability.py` 的 NormalizedSourceTest；真实平台跳转未联网验证 |
| 58 | 插件“打开视频信息提取台”生成 `http://127.0.0.1:8000/?vid=<id>`；视频信息提取台只接受 12 位十六进制 id、首屏消费一次、目标存在才选中、缺失提示、非法 id 忽略；任务行对 http(s) `source` 渲染转义的新标签原链接（`noopener noreferrer`、位于删除前、点击不触发行选中），本地文件与伪协议不显示 | `test_extension_behavior.py` 的 PopupBehaviorTest、`test_frontend_behavior.py` 深链/原链接用例、`test_web_contracts.py` 的 DeepLinkAndSourceLinkContractTest；真实地址栏/标签页/外链跳转待验证 |
| 59 | 字幕卡片边界：`#pane` 是卡片内唯一纵向滚动者（`min-height:0`，无 `max-height`/`overflow-y:hidden`），说话人标签栏等新增行只压缩视口，不把滚动条/末行顶出卡片；长字幕在列内换行，卡片与 pane 无横向溢出 | `test_ui_regressions.py` 的 `test_video_and_transcript_are_independently_resizable_cards`、`test_transcript_scrolls_inside_card_without_clipped_last_rows`；`test_web_contracts.py` 的 `TranscriptGeometryContractTest`；Edge headless 实测 pane 259px（有说话人栏 220px）、无横向溢出；真实滚动/像素待验证 |
| 60 | 严格居中：开启跟随时用 `pane.clientHeight` 与真实行高计算 `scrollTo`（不用 `scrollIntoView`）；首/末 `.pane-buffer` 高度为 `max(0, 视口/2 − 首/末行行高/2)`，在渲染、实时追加、居中前与 resize 时重算；滚到顶/底首/末段仍完整居中；seek/暂停不滚动，手动滚动暂停跟随并显示“回到当前” | `test_frontend_behavior.py::test_subtitle_follow_centers_long_first_and_last_rows_in_real_viewport`（Node 几何，首/中/末误差 <1px）、`test_web_contracts.py` 的 `test_follow_center_uses_real_viewport_and_row_height_with_half_viewport_buffers`、`test_ui_regressions.py` 的 `test_active_subtitle_centers_only_during_normal_follow_playback`；Edge headless 合成时间轴误差 ≤0.4px；真实播放/像素待验证 |
| 61 | 插件弹窗画面语义：与视频信息提取台共用浅色设计令牌与字体栈；内容按 `.card` 分组；body 360px 且无横向溢出；长状态换行不省略；状态条按 `data-tone` 区分 error/ok/info；hover/focus-visible/disabled 与减少动效；标记无内联样式 | `test_extension.py` 的 `PopupVisualContractTest` 7 项、`test_extension_behavior.py::test_status_tone_marks_error_success_and_neutral_states`；Edge headless 渲染实测 body 360px、卡片 328px、长状态 106px 换行、无横向溢出；真实插件环境与像素待验证 |
| 62 | 画面语义转写设置说明行删除：画面语义转写卡片不再出现“仅处理用户明确选择画面语义转写的任务”重复说明行，测试按钮前无残留 `hintline`；清除密钥→测试→状态区顺序不变；解释统一收敛为开关旁的 `!` 提示 | `test_ui_regressions.py::test_vision_extra_selection_hint_is_removed_without_reshuffling_actions`；仅静态 HTML 契约，真实浏览器设置画面语义待验证 |
| 63 | 面板职责与状态隔离：中栏三个结果视图的 tab 短名为「字幕转写 / 画面转写 / 关键实体」，完整说明放在 `aria-label`/`title`（字幕转写：字幕正文与说话人 / 画面转写：画面文字与画面语义 / 关键实体：从总结中提取）；每视图独立持有 `query/active/items/seq/scrollTop/error`，切面板保存并恢复各自滚动、搜索词与结果；说话人栏、「回到当前」只属字幕转写视图，筛选不影响画面转写/关键实体；实体视图自己处理生成中/失败/空态，播放动作跳转时间点但不切换视图 | `test_web_contracts.py` 的 `PanelViewContractTest` 5 项、`test_frontend_behavior.py::test_panel_views_are_isolated_and_follow_button_is_transcript_only`、`test_frontend_behavior.py::test_entity_view_owns_loading_error_empty_and_jump_state` |
| 64 | 画面统一时间轴：OCR 与画面语义按 `start` 归并，同起点 OCR 在前；每行显示来源（画面文字/画面语义）与帧名，画面语义行附 `verbatim` 原文；点击行跳转对应时间；无内容/进行中/失败/部分/关闭/空态各自显示；OCR 无帧字段时显示「帧 —」 | `test_frontend_behavior.py::test_visual_view_merges_ocr_and_visual_facts_by_start_with_source_and_frame`、`test_web_contracts.py` 的 `PanelViewContractTest`（归并与来源/帧）、`ObservabilityContractTest` 画面状态 |
| 65 | 搜索范围：字幕转写→`src=asr`；画面转写→`src=ocr` 且后端同时返回画面文字与画面语义，画面语义 `verbatim` 可命中并把原文附进结果文本；`src=visual` 只返回画面语义；`src=ent` 只搜总结实体；`all` 覆盖三通道不含实体；每条结果带 `video_id/start/src` 并按 `start` 排序；`vid` 过滤不串视频；空白/未知范围返回空；搜索词与结果按视图隔离，清空只恢复当前视图 | `test_visual_search.py` 8 项、`test_frontend_behavior.py::test_search_state_is_per_view_and_does_not_bleed_on_switch_or_clear`、`test_web_contracts.py` 的 `PanelViewContractTest`（各视图独立搜索态） |
| 66 | 总结缓存版本：缓存命中要求 `status=done`、有 overview、无 error、三通道计数与 `input_digest` 全匹配；ASR/OCR/画面语义任一条目或文本（画面语义含 `verbatim`）变化即失效；旧缓存缺 `input_digest` 一律重生成；`force=1` 无条件重生成；成功总结把 `ocr_total/visual_total/input_digest` 落进 `scoring` | `test_summary.py` 的 11 项缓存用例（见第 14 条）；真实 LLM 未实调 |
| 67 | 自动总结计时：收到 `summary running` 后优先从 `summaries.started_at` 起算并每秒跳动，事件或 SSE 快照缺该字段时才回退 `finished_at`（回退时完成超过 10 分钟改用当前时间），手动生成从点击起算；`done` 后停止跳动并显示 `scoring.total_ms`（如 `总结耗时 12.3s`）；失败/跳过隐藏计时；`done` 事件不重复 POST `/summarize`，只刷新时间线；计时使用统一 `setTimeout` 调度，页面恢复可见时刷新 | `test_frontend_behavior.py::test_summary_running_shows_live_elapsed_done_shows_total_and_no_duplicate_trigger`、`test_web_contracts.py` 的 `test_summary_timing_reuses_one_tick_scheduler_and_only_done_shows_total`；真实 SSE/浏览器节流待验证 |
| 68 | 处理耗时归位：任务行承担全部耗时信息——状态行总耗时 chip（累计/完成总耗时）与 `.job-stages` 阶段耗时区（位于操作按钮之前、可换行）；阶段术语为本地字幕转写/云端字幕转写/说话人分离/画面文字转写/画面语义转写，ASR 标签按任务实际 `backend` 切换；只显示展示秒数大于 0 的阶段，原始值 ≤0、缺失（未启用）与换算成 `0秒` 的极小正值都不渲染，整区为空时隐藏（第二十三阶段把阶段耗时格式改为「X分Y秒 / Y秒」，见第 93 条）；播放器下方 `#stageText` 只显示状态/当前阶段/错误，不含引擎名、总耗时或阶段耗时，全文件无 `$("#stageText").title`；局部轮询只内联刷新 chip 与阶段区，不重建任务行、不改动操作按钮 | `test_frontend_behavior.py::test_job_row_shows_only_active_stage_timings_and_stage_text_stays_concise`、`::test_job_row_stage_timings_refresh_on_partial_update`、`test_ui_regressions.py` 的 `JobStageTimingDisplayContractTest` 3 项、`test_web_contracts.py::test_stage_timings_live_on_the_task_row_not_in_stage_text`；任务行布局已在 Edge headless 实测，像素截图与真实 Chrome 待验证 |
| 69 | 命名规范化：界面与文档统一为字幕转写（本地字幕转写/云端字幕转写）、画面文字转写（画面文字）、画面语义转写（画面语义）、重新处理、视频信息提取台/视频信息提取台插件/插件配对；tab 短名 字幕转写/画面转写/关键实体 且完整说明在 `aria-label`/`title`；设置分区 字幕转写引擎/画面转写模型；状态文案 排队中/下载中/处理中/等待确认/已暂停/已中断/已完成/失败 且筛选聚合项为「进行中」；平台显示 B站/抖音/YouTube/本地文件；总结按钮 生成总结/重新生成总结；插件摘要使用 字幕转写/画面文字转写/画面语义转写/说话人分离、全关显示「未选择处理项」、提交后提示本机继续处理；两层超时分别命名为 本机服务响应超时（40 秒）与 插件后台响应超时（45 秒）；错误文案使用完整名称（如「字幕转写、画面文字转写和画面语义转写不能同时关闭」「云端字幕转写失败，已自动回退本地字幕转写」「任务尚未完成，无法生成总结」）；内部标识不回归（`local`/`doubao`、`asr`/`ocr`/`visual`/`ent`、`vision_enabled`、`src=visual`、任务开关字段、API 路径与 SSE 事件名） | `test_backend_naming.py` 全部、`test_web_contracts.py` 的 `NamingContractTest`、`test_ui_regressions.py` 的 `NamingConsistencyContractTest`、`test_extension.py` 的 `ExtensionNamingContractTest`、`test_extension_behavior.py::test_summary_uses_normalized_module_names_and_empty_selection`、`test_frontend_behavior.py::test_status_and_platform_labels_use_agreed_names` |
| 70 | 任务列表选中态唯一：选择任务 A 后选择任务 B，随后轮询局部刷新（canPatch 分支）与改标题触发的全量重绘都只保留 B 的选中态，A 不再残留 `.active`；局部刷新不重建任务行节点、不改变操作按钮数量；选中行带 `aria-current="true"`（其余行无该属性），选中状态不只靠颜色 | `test_frontend_behavior.py::test_selected_job_row_stays_unique_across_partial_update_and_full_redraw`、`test_web_contracts.py` 的 `test_selected_job_row_state_is_shared_by_patch_and_redraw_paths`；真实浏览器点击与屏幕阅读器播报待验证 |
| 71 | 画面文字转写与画面语义转写分别在 `running` 中暂停并返回 `cancelled`：pipeline 抛出 `_Paused`，任务保持 `paused`，对应模块状态落 `cancelled`，结果表不写入半成品 | `test_parallel_pipeline.py::test_pause_while_ocr_is_running_marks_it_cancelled`、`::test_pause_while_vision_is_running_marks_it_cancelled` |
| 72 | `asr_config.resolve` 的废止开关回归不访问默认数据库；全套离线测试在不含 `data/` 的干净副本中通过，运行后也未创建 `data/app.db` | `test_step44_settings.py::ForcedFallbackTest::test_resolve_ignores_retired_switch` 显式 mock `db.has_setting`；干净副本全套命令输出 |
| 73 | 同一任务真实执行 pipeline：创建后进入 OCR，首轮暂停并抛出 `_Paused`、状态落 `paused/cancelled`；`worker.resume` 恢复并入队，第二轮复用已下载产物、重新执行 OCR 到 `done/ok`，读取时间线只含恢复后的画面文字 | `test_parallel_pipeline.py::test_pause_resume_reprocesses_and_returns_completed_timeline`；外部模型 mock，不调用真实云端 |
| 74 | 网页与插件从同一物理 `extension/presets.js` 读取预设；第二十三阶段起改为五预设 + `custom` 派生，四项只存全局设置，创建不再形成任务快照，仅重新处理写局部覆盖（见第 93 条） | `test_task_options.py::test_web_and_extension_load_the_same_preset_file`、`test_frontend_behavior.py` 的 `import_preset_options` 场景 |
| 75 | 重处理对话框打开不提交，默认实际 backend 与任务有效处理选项（旧任务无局部覆盖时用全局，见第 93 条）；确认提交本轮配置并清理旧轮次/重连 SSE | `test_frontend_behavior.py::test_reprocess_dialog_defaults_to_saved_options_and_actual_backend`、`test_web_contracts.py` 重处理契约 |
| 76 | 总结 running 在开始调用模型前落 started_at；重复 running 不重置，SSE 首帧快照恢复起点，刷新不重复付费调用；失败/异常不残留 running | `test_summary.py` 的 started_at/失败恢复用例、`test_api_lifecycle.py::SummarySnapshotTest`、`test_frontend_behavior.py::test_summary_running_restores_persisted_start_after_reload` |
| 77 | 服务启动恢复遗留 running：无旧结果为可重试 failed，有旧成功内容为 done+中断 error；done/failed 非 running 记录逐字段不变且重复恢复幂等 | `test_summary.py` 的三个 `test_restart_*` 用例 |
| 78 | 列表 queue 总数与各 pending 任务 queue_position 来自同一 FIFO 快照，运行任务不占位；任务行显示真实位次并在换位/出队后清除旧值 | `test_api_lifecycle.py::QueuePositionTest`、`test_frontend_behavior.py::test_queue_positions_follow_the_fifo_snapshot_without_stale_labels` |
| 79 | 本地 transcribe 调用前落库并广播模型准备阶段，不携带伪进度；OCR/画面语义 pending/running 在独立区域显示且不覆盖主阶段，终态隐藏 | `test_parallel_pipeline.py::test_local_model_preparation_is_reported_before_transcribe`、`test_frontend_behavior.py::test_module_status_is_visible_independent_and_never_overwrites_main_stage` |
| 80 | 说话人改名/删除/重处理均为原生 dialog；改名取消或空白不 PUT，删除打开/取消不 DELETE、确认才执行；创建与操作失败使用 warn toast，生产脚本不再调用 prompt/confirm/alert | `test_frontend_behavior.py` 的 native dialog/toast 场景、`test_web_contracts.py::NativeDialogContractTest` |
| 81 | 总结实体链接：合法 `http/https` 实体 `url` 在关键实体面板与右侧总结同源渲染为可点击链接；`javascript:`/`data:` 等非法伪协议、相对路径与空值不渲染为链接，而是让链接动作退回 Bing 搜索，实体本身仍保留搜索与播放动作；旧缓存因 schema 版本变化失效并重生成 | `test_summary.py`（缓存指纹含 schema 版本）、`test_frontend_behavior.py::test_entity_chip_links_only_valid_urls_and_never_binds_seek`、`test_web_contracts.py`（`entityChip`/`safeUrl` 契约与 `rel="noopener"`）；真实浏览器点击与真实 LLM 返回的实体 url 待验证 |
| 82 | 实体类别固定九类：后端只接受 person/company/ai/tool/term/game/music/media/resource（人物/公司/AI/工具/术语/游戏/音乐/影视书籍/资料课程），未知类型回退 `term`，类别集合不由 LLM 自由生成、不做自动视频分类；前端为新四类（游戏/音乐/影视书籍/资料课程）提供中文标签与配色，未知类型同样回退术语；实体身份按 `(type, 规范化名称)` 去重，同名多角色分别保留；`SUMMARY_SCHEMA_VERSION` 提升为 `entity-unified-v4`，旧缓存因指纹变化在下一次 summarize 时失效并重生成 | `test_summary.py`、`test_frontend_behavior.py`、`test_web_contracts.py` |
| 83 | 测试与费用止损：`test_parallel_pipeline.py::test_cpu_heavy_modules_never_run_at_the_same_time` 与 `test_ocr_status.py::test_enabled_cloud_speakers_do_not_run_local_diarization` 均在用例内显式 mock `pipeline.speaker_names.resolve_names`，设置 `DEEPSEEK_API_KEY` 也不会真实外呼；`tests/__init__.py` 的离线网络守卫在 connect/DNS 之前拒绝非回环 socket（外部 socket/DNS 直接失败，本机回环仍允许）；云端缺 Key 的错误文案只指向设置页（DPAPI 加密）或环境变量 `DEEPSEEK_API_KEY`/`DOUBAO_API_KEY`/`VISION_API_KEY`，不含建议写 `config.json` 的密钥指引 | 两条 mock 用例与测试包守卫用例（以最终测试文件为准）；真实云端联调仍不执行 |
| 84 | 结果与媒体完整性：任务落 `done` 后提交/查询备份异常只记录日志，不回滚备份、不改写状态、不删除本轮新结果（未到 `done` 仍回滚并标 failed）；`force` 重建在重置 `pending` 的同一条条件更新事务里清空 `result_backups`，重建后失败不回滚出重建前旧结果，运行中/暂停命中 0 行时结果与备份都不动；新建任务在解析/落库/入队失败时删除新行（不留永久 `pending` 孤儿，二次请求重新创建），`force` 失败保留原任务并标 failed，畸形链接落库前 400，同 `source` 复用的零网络路径仍不解析元数据/不抓封面/不入队；`extract_audio` 先写同目录临时 WAV，返回码 0 后才原子发布为 `audio.16k.wav`，失败/暂停/删除不发布半截文件；`download_generic` 要求返回码为 0 且只认受支持扩展名、确实存在的媒体成品（优先 yt-dlp 打印的合格路径，多候选不猜），`.part`/`.ytdl`/未知扩展名不算视频；删除任务后，字幕/画面/实体/总结/备份/说话人别名的写入口不得再新增或恢复无主行 | `tests/test_worker_protocol.py`、`tests/test_reliability.py`、`tests/test_api_lifecycle.py`、`tests/test_create_reliability.py`、`tests/test_process_cancellation.py`；仅离线 mock 与临时目录，真实 ffmpeg/yt-dlp、磁盘故障与断点续传未实测 |
| 85 | 总结正确性与轮次栅栏：`_parse_summary` 只接受最外层 JSON 对象且 `overview` 非空，完整对象前后带解释文字时不误取内层片段；非法结构只重试一次，第二次仍失败按失败处理，不落 `done`、不覆盖旧成功总结；Map 的非法 `t` 安全回退 0 秒，空对象/全空数组/空白摘要不计成功片，空结果或成功片不足一半走三通道均匀采样（保留首/中/尾）；`videos.result_epoch` 在重处理/重建/回滚时递增、`result_complete` 只在真正 `done` 时置 1，`result_backups.epoch/complete` 记录备份归属与被快照内容完整性，归属判断不靠时间戳；`done` 后提交失败残留的备份属于完整轮次，后续重处理直接丢弃，只有未完成轮次才恢复，回滚推进 epoch 并作废旧写入；reprocess/rebuild/delete 后旧轮次的手动或自动总结不得落库、不得广播终态、不得清空新轮次 SSE，陈旧手动总结返回 409、自动总结返回 `skipped`；旧库用 `ALTER TABLE` 补列，不重建表，历史 `done` 任务迁移为完整轮次 | `tests/test_summary.py` 的解析/重试、空 Map 降级与 `SummaryRoundFenceTest`、`tests/test_summary_timing.py` 的非法 `t`/空分片、`tests/test_summary_async.py` 的旧轮次与已删除任务、`tests/test_reliability.py` 的 `RoundFenceTest` 与旧库迁移、`tests/test_api_lifecycle.py` 的总结事件与生命周期用例；仅离线 mock 与临时 SQLite，真实云端调用、在途 HTTP 取消费用与真实浏览器 SSE 未验证 |
| 86 | 状态机/SSE/布局包：等待队列快照过滤 `paused`、已删除行与正在执行（running）的任务，队列总数/位次同源且不计入、不占位；worker 取出时复核可运行状态，暂停项跳过且不标 failed、不回滚、不补发终态，删除项丢弃且不重建不广播，同一 vid 不并发重复执行且 resume 续跑不丢；启动恢复把遗留 `pending/running` 的 `ocr_status`/`vision_status` 落 `cancelled`，不覆盖已有终态与 `done/failed/paused` 任务；最终 `done` 改条件迁移，未命中时不广播 `done`、不启动自动总结、不把轮次标完整；SSE `snapshot` 携带 `seq`，前端丢弃 `seq <= snapshot.seq` 的旧事件，旧状态不得覆盖快照；任务切换与删除共用同一清理入口，删除非当前任务不影响当前视图、删除当前任务不残留上一任务状态；自由配置顶栏与窄栏任务行按钮可换行、不裁切 | `tests/test_worker_protocol.py`、`tests/test_api_lifecycle.py`、`tests/test_parallel_pipeline.py`、`tests/test_process_cancellation.py`、`tests/test_frontend_behavior.py`、`tests/test_web_contracts.py`、`tests/test_ui_regressions.py`；仅离线契约，真实浏览器几何由主代理后续验证 |
| 87 | 插件契约与弹窗可靠性包：① 合法插件 Origin 的未配对写请求 403、预检 `OPTIONS` 的 200/403，以及已配对请求与配对路径的普通/错误响应都回显精确 Origin 的 `Access-Control-Allow-Origin`/`Vary: Origin`/允许头与方法，插件能读到「插件未配对」而非断网，非法或非插件 Origin 不回显、不用 `*`；② 重新处理省略/空 `backend` 保留任务当前使用的引擎（覆盖优先、其次上一轮实际 backend），显式 `local`/`doubao` 才覆盖，非法仍 400、并发仍 409，实际引擎以任务保存的覆盖为准；③ 创建/重建任务不预抓封面、只保存 `thumbnail_url` 并清空旧 `cover_path`，封面由 `/cover` 按需抓取（失败/超时回占位图、不改变任务状态）或流水线从成片抽帧并广播 `cover`，同 `source` 复用仍零封面；④ 勾选画面语义转写时弹窗内联显示云费用提示与确认勾选框，未勾选时提交/重处理禁用且不发 `SUBMIT_VIDEO`/`REPROCESS_VIDEO`，每次成功后清空勾选、下次重新确认且不写入存储，生产脚本不再调用 `window.confirm`/`alert`/`prompt`；⑤ 预设 key 与最近任务 id 持久化，重开弹窗恢复预设与 `?vid=` 深链但不自动提交/重新处理/轮询，未知预设回退当前全局默认「字幕转写」（第二十三阶段改为以本机全局设置为准）、自定义四开关不持久化、非法组合仍禁用；⑥ 弹窗等待期间建立保活端口并在成功/失败/超时/关闭时断开，端口失败只降级、不阻断提交、不延长 40/45 秒上限、不产生未处理异常；⑦ `manifest` 的 host 权限/内容脚本与弹窗支持主机清单覆盖 `b23.tv`/`bili2233.cn`/`v.douyin.com`/`youtu.be` 等短链页面，短链变体（末尾斜杠、追踪参数、`?si=`/`?t=`、中文粘贴）在插件与服务端逐项一致，短链不被判为 `generic`、不在插件端展开；⑧ `chrome.action.setBadgeText` 失败只记录，不阻断 `sendResponse`，每条消息恰有一次成功/失败响应；⑨ 配对按钮请求中禁用且幂等，连续双击只发 1 次 `PAIR`，不重复消费一次性配对码、不用第二次错误覆盖成功提示 | `tests/test_security_api.py`（CORS/403/预检）、`tests/test_task_options.py`（重处理保留引擎）、`tests/test_extension_behavior.py`（弹窗与后台 Node `vm`）、`tests/test_extension.py`（静态契约）、`tests/test_create_reliability.py`（封面按需/复用零网络）、`tests/test_metadata_urls.py`（短链）；仅离线 mock 与临时库，当时未在真实 Chrome/Edge 加载插件（第二十七阶段已补 Edge 158 的加载与配对），未实机验证 Origin/Service Worker 生命周期 |
| 88 | OCR 调度与复用包：① 云端字幕转写的网络等待（提交/轮询/下载）不持任务 CPU 许可，云端转写期间本地画面文字转写可推进，许可仍只属单任务、等待者暂停/删除立即退出并落 `cancelled`；② 云端失败回退本地时，本地转写必须在调用引擎前重新取得同一许可，与本地分离/画面文字转写继续互斥、不重叠，既有回退提示不变；③ `ocr_status` 的 `pending` 只表示尚未开始实际识别（等待抽帧/许可/引擎就绪），`running` 只在进入逐帧识别时写入，切换各广播一次事件，`pending` 不显示数字，终态不回退；④ `run_ocr` 经 `on_progress` 上报真实快照 `frames_total`/`frames_done`/`frames_reused`/`init_ms`/`inference_ms`（每完成一个时间轴位置一次），pipeline 记录真实等待 `ocr_wait_ms` 并把 `ocr_init_ms`/`ocr_inference_ms`/`ocr_frames_total`/`ocr_frames_done`/`ocr_reused_frames`/`ocr_engines_initialized` 写进 `stage_timings`，无真实指标时不留占位值，无伪帧数或伪百分比，帧进度只增不减、不超过总数，取消/失败停在真实值；⑤ 帧按内容 SHA-256 复用：字节完全相同只识别一次，复用位置保留自己的采样时间戳，时间轴覆盖与块合并语义不变，`frames_total` 仍如实反映位置总数、`frames_reused` 单独计数，只做完全相同判定、不做近似去重，哈希失败按不可用处理；⑥ 前端 `#moduleStatus` 在 `pending` 只显示「画面文字转写等待中」，`running` 且有真实总帧数时显示「画面文字转写中 已完成 X/Y（复用 N）」、无数字时只显示「画面文字转写中」，不覆盖主阶段、不自行估算，切换/终态/删除后清除；本阶段不宣称真实模型提速百分比，不盲调 `max_workers`/`num_threads`/抽帧 FPS/分辨率默认值 | `tests/test_ocr_frames.py`（`test_reused_frame_keeps_its_own_timestamp`、`test_metrics_report_real_work`、`test_progress_reports_every_timeline_position`）、`tests/test_parallel_pipeline.py::test_cloud_asr_network_does_not_block_ocr`、`::test_cloud_fallback_to_local_takes_cpu_permit_and_never_overlaps_ocr`、`::test_ocr_stays_pending_until_cpu_permit_granted`、`::test_delete_while_ocr_waits_for_cpu_permit_clears_pending`、`::test_mark_abandoned_clears_pending_ocr`、`::test_ocr_records_real_wait_and_run_ocr_metrics`、`::test_ocr_metrics_are_not_fabricated_when_run_ocr_omits_them`、`::test_run_ocr_progress_callback_broadcasts_real_frame_counts`、`tests/test_frontend_behavior.py::test_module_status_shows_real_ocr_frame_progress`；仅离线 mock 引擎/合成帧与临时 SQLite，未加载真实模型、未调用云端、未做真实浏览器验收 |
| 89 | OCR 真实基准与近似复用评测：固定 36 帧实测当前 4 worker × 2 线程为 85.009s，优于 1/2/6/8 worker 的 184.724/107.691/91.754/96.110s，另测 4×1 为 107.602s；各配置文本 SHA-256 一致，初始化远小于推理；热点 48 帧样例中近似候选全部存在文字差异，不得默认启用近似复用。生产默认值不变，精确 SHA-256 复用保留；结论仅限本机与该样本 | 第十九阶段只读基准输出；不新增测试、不重复跑全量，不宣称全视频收益 |
| 90 | 安装与启动契约：`GET /healthz` 返回固定 `service=video-asr`；bat 用该标识区分本服务/其他占用者，核心依赖缺失提供 `ensurepip`→`python -m pip install` 修复路径且不再引用不存在的 pip.exe；`config.json` 缺失回退模板、损坏给中文 `ConfigError`，模板含 vision 默认节；本地 `config.json` 不入 Git，若存在则同样不得含密钥；bat 保持 GBK+CRLF。新增 8 项离线测试，未宣称全新机器或真实插件已验收 | `tests/test_reliability.py` 的 ConfigLoad/ShippedConfig/StartupScriptContract、`tests/test_api_lifecycle.py` 的 HealthzTest；真实新机器安装仍未做 |
| 91 | 系统图标契约：`web/brand.svg` 是唯一构图来源，64×64 网格、圆角蓝色徽章、白色播放三角与双字幕线、不放文字；`extension/icons/` 的 `brand-16.png`/`brand-32.png`/`brand-48.png`/`brand-128.png` 是由它导出的真实位图（16/32/48/128 像素，非 SVG 改名或运行时缩放），在浅色与深色背景上都保持可辨识对比度；网页以该 SVG 作 favicon 并在 `h1` 品牌行显示同一构图，`manifest.icons` 与 `action.default_icon` 按四尺寸引用 PNG，弹窗标题区显示同一标识；所有品牌 `img` 使用空 `alt`，名称仍由相邻 `h1`/标题文本「视频信息提取台」「视频信息提取台插件」提供；`.gitignore` 用 `!extension/icons/*.png` 放行该目录 PNG（其余 `*.png` 仍忽略），`brand.svg` 正常纳入版本控制；**不替换操作语义图标**（内联 SVG sprite 原样保留），**不修改 `视频信息提取台.lnk` 二进制** | 静态文件契约与离线检查；真实 Chrome/Edge 重新加载插件后的工具栏/扩展管理页图标显示仍待实机，`.lnk` 图标未在桌面或资源管理器中查看 |
| 92 | 七套主题色包：删除 `blue`/`violet`/`teal`/`amber` 四套旧强调色，改为初音绿 `#39c5bb`（默认）、暖橙 `#ff9f43`、天蓝 `#6ec6f0`、奶油黄 `#f7d06b`、薰衣草 `#b39ddb`、樱花粉 `#ff9eb5`、玫瑰红 `#ff6b81`；初始 `data-accent`、无存储默认与非法值回退都是初音绿；`accent` 只接受七套合法值，旧 localStorage 的 `blue`/`violet`/`teal`/`amber` 及未知值读取时回退默认，不写入非法 `data-accent`、不出现无色变量；浅色主题的浅色强调改用深色前景（强调色作底色时的按钮/徽标文字与作文字时的深色变体），与所在浅底按 WCAG 相对亮度公式计算对比度 ≥4.5:1；插件图标联动未实施，插件仍用第二十一阶段静态 PNG，未实现本机主题同步、未调用 `chrome.action.setIcon`，需本机同步主题并在真实 Chrome/Edge 实机观察；**真实浏览器逐一切换七套主题、像素截图与实际颜色采样均未验收** | 静态 CSS/HTML/JS 契约与对比度公式计算；真实浏览器主题切换与插件图标联动待验证 |
| 93 | 全局处理设置包：五预设固定为 `asr` 字幕转写=ASR、`asr_ocr` 字幕图文=ASR+OCR、`ocr_vision` 画面理解=OCR+视觉、`interview` 访谈对话=ASR+OCR+说话人分离、`full` 全量分析=四项全开，`custom` 自定义只表示不匹配上述预设的其他合法组合（不是第六个固定预设）；四项开关只存一套全局设置，网页与插件共用，新建任务与未定制任务跟随最新全局值；只有 `reprocess` 在状态迁移中把当前选择写为该视频局部覆盖并置 `options_customized=1`，无额外确认开关；`videos.options_customized` 由 `ALTER TABLE` 补列、默认 0，旧任务全部为 0，旧非空四项列不得被当成主动定制；任务行不再有写库的独立 OCR 开关，OCR 只读显示，改变 OCR 只能走全局设置或重新处理；网页设置把四项开关与预设收敛为统一「处理设置」区，说明/保存/测试提示使用非文档流浮层，不挤动布局；插件读取同一预设文件与当前全局设置，选择只是草稿，点击「处理当前视频」才显式保存全局并创建任务，重新处理才写局部覆盖；任务行阶段耗时统一「X分Y秒 / 不足一分钟 Y秒」，不再出现纯 `s`，0 秒与未启用阶段仍隐藏。**真实 Chrome/Edge 插件同步、真实全局设置往返与全尺寸/全视口 UI（含提示浮层挤压、遮挡、裁切与像素）仍待实机验收**；离线测试数量以最终命令输出为准，本条不写数字 | 离线迁移/作用域/DOM/CSS 契约（以最终实现用例为准）；真实插件与全尺寸 UI 待实机 |
| 94 | 服务商与模型选择包：`app/providers.py` 固定 11 个预设——DeepSeek（`deepseek`，默认，`https://api.deepseek.com/v1`，`deepseek-v4-pro`）、Kimi（Moonshot，`kimi`，`https://api.moonshot.cn/v1`，`kimi-k3.1-pro`）、智谱 GLM（`zhipu`）、阿里百炼（`bailian`）、硅基流动（`siliconflow`）、MiniMax（`minimax`）、火山方舟（`volcengine`）、百度千帆（`qianfan`）、阶跃星辰（`stepfun`）、讯飞星火（`spark`）、OpenAI 兼容自定义（`openai`）；其余默认模型 `glm-4.6`/`qwen3-max`/`deepseek-ai/DeepSeek-V3`/`MiniMax-M2`/`doubao-seed-1-6`/`ernie-4.5-8k-preview`/`step-2-16k`/`generalv3.5`/`gpt-4.1` 为静态可编辑初始值，不是实时清单；`GET /api/providers` 只返回公开预设副本，不含密钥；新安装默认 `provider=deepseek`、`model=deepseek-v4-pro`，已有设置不被覆盖；切换服务商只把草稿 `api_base` 与默认模型带出，不自动测试、不自动保存、不自动联网；模型为原生 `select`，只在用户点击「获取模型列表」时 `POST /api/settings/models`，使用当前草稿 `api_base`/`api_key`，空 `api_base` 回退已保存值、空或掩码 `api_key` 回退已保存密钥或 `DEEPSEEK_API_KEY`、`__CLEAR__` 不回退已保存密钥；只跟随同源重定向（最多 3 跳），Authorization 只在同源跳转内保留；后端只代理一次 `GET {api_base}/models`（地址末尾 `/chat/completions` 会剥离，密钥只放 Bearer），`data[].id` 去重排序后最多 500 个、响应体最多 2 MB、单次请求超时 20 秒，非 2xx/超时/断网/非法 JSON/无 `data` 数组返回 `{ok:false,error}` 中文提示，结果不落库、不改任务或总结状态；成功时保留当前模型，失败时原样 toast 并保留原下拉与当前模型，支持手动添加模型 ID 且不联网校验，反馈只走 toast、不新增布局行；AI 总结密钥 `name="summary_api_key"`、豆包密钥 `name="doubao_api_key"`，均 `autocomplete="current-password"` 且 label 分别为「AI 总结 API Key」「豆包 API Key」，画面语义密钥独立；导入链接框 `type="url" inputmode="url" autocomplete="off"`，任务与结果搜索 `type="search"` + `autocomplete="off"` 且不带 `name`，回车不提交表单、不写入历史；不新增依赖、不写生产 `data/app.db` | `test_settings_draft.py`（11 预设/default/草稿与掩码回退/500/2 MB/20 秒/错误映射/不落库/不记密钥）、`test_security_api.py`（预设无密钥、非法 base 不联网、错误不回显密钥）、`test_web_contracts.py`、`test_ui_regressions.py`、`test_frontend_behavior.py`（Node `vm` 执行 `app.js`：预设来源、切换带出、点击前 0 请求、草稿 POST、toast、手动添加）；本机 1024 项通过。**真实服务商 `GET /models` 未实调，真实浏览器与密码管理器未实测** |
| 95 | 分享特征识别：多个 URL 时按固定分享提示与链接的紧邻前后关系选择视频，不按平台优先级猜测；GitHub 仓库在前的抖音原文选中 `https://v.douyin.com/zP0_ZDPhaTw/`，B站/YouTube 各自分享提示可识别，普通句子中的「复制此链接」不误判；无特征回退不变 | `tests/test_metadata_urls.py` 的 CleanShareTextTest；不联网，不宣称穷举全部平台模板 |
| 96 | 插件弹窗卡死修复包：`loadCurrentVideo` 的 `chrome.tabs.query` 与内容脚本 `GET_VIDEO_INFO` 都有界超时，初始化并行读取当前视频与全局设置，读取中显示加载态、失败显示可操作错误与只重跑读取的重试；保活端口 `onDisconnect` 时等待立即失败，不再等满 45 秒；`GET_SETTINGS` 与 `SUBMIT_VIDEO` 仅在通道级失败时幂等重连一次（`SUBMIT_VIDEO` 重发命中服务端零网络查重返回 `reused`，不产生重复任务），`PAIR`/`REPROCESS_VIDEO`/`PUT_SETTINGS` 一律不重试；40 秒（本机服务响应超时）与 45 秒（插件后台响应超时）的名称、数值与错误文案不变 | `tests/test_extension_behavior.py`（Node `vm` + mock `chrome`/`fetch`）、`tests/test_extension.py` 静态契约；仅离线证据，**真实 MV3 弹窗与 Service Worker 生命周期未实机验证，不构成卡死已根治** |

全套离线回归命令（结果数量以输出为准）：

```bash
.venv\Scripts\python.exe -m unittest discover -s tests -t .
```

---

## 十、当前进行中（截至 2026-12-02，未完成）

以下九项**不算已完成**。代码已有部分落地，但缺口明确，不能拿第九节当作真实环境验收，也不能提前写成修复已完成。

| 项 | 已落地 | 仍缺 / 风险 | 现有自动化证据 |
|---|---|---|---|
| OCR 稀疏帧 | `sample_frames` 沿时间轴均匀抽帧（默认 `fps=0.2`，约 5s/帧；`max_frames=400`），抽帧后不做近似去重；字节完全相同的帧按 SHA-256 复用识别结果并保留各自时间戳（第十八阶段）；`sample_changed_frames` 仅为兼容名；OCR 与画面语义共用同一次抽帧，画面语义只从其中按 24 帧/4 批预算选帧 | 5s 间隔内短暂出现的画面文字会漏；长视频受 400 帧上限影响会进一步拉大间隔；画面语义预算外的帧没有画面语义；尚无真实视频召回率与当前耗时基准；只读统计现有 11 组帧文件时，SHA-256 完全相同帧均为 0%，因此本轮精确复用没有可宣称的真实提速；第十九阶段近似评测中候选文字全部不同，近似复用默认关闭，后续只有在人工真值证明不误合并后才可重新评估 | `test_vision_understanding.py` 的 SharedFramesTest、`test_ocr_frames.py` 抽帧/取消用例 |
| 分离失败取消 | 分离失败只降级跳过，不再 abort OCR/画面语义；失败原因写入 `videos.error`，任务仍继续到 done | 目前只用 mock 的 `Diarizer.run` 验证崩溃；真实 sherpa-onnx 模型失败、暂停/删除与分离子进程交叉路径未验证 | `test_parallel_pipeline.py::test_diarization_failure_does_not_disable_ocr_or_vision` |
| 手工人名 | `PUT /api/videos/{vid}/speakers/{speaker}` 保存 manual 别名并广播；重新处理时 `restore_manual_speakers` 只在分组签名完全一致时保留确认态；第三十六阶段补充：运行期间用户改名优先于运行前快照（姓名或签名变化即不覆盖），旧别名无签名且说话人本轮缺席时不提前确认 | 分组或时间戳任何变化都会让手动姓名失效（当前设计如此，但缺真实重新处理验证）；改名已使用原生对话框，跨客户端同步与浏览器原生焦点/Esc 行为仍需实机验证 | `test_speaker_names.py` 的手动改名、同签名保留与缺席说话人用例、`test_parallel_pipeline.py::test_manual_rename_during_run_wins_over_start_snapshot` |
| 前端状态 | 已接入 `vision_status`、画面语义证据、说话人横向标签与改名入口；任务行按状态/队列位次/封面/标题/有效 OCR 状态决定整体重建，任务行 OCR 只读、不再写局部设置，pending 行显示真实 FIFO 位次；本地模型准备与 OCR/画面语义等待/运行状态分区显示；重处理、说话人改名、删除使用原生对话框，创建/操作失败使用 toast；新增 `test_frontend_behavior.py` 用 Node `vm` 执行生产 `app.js`；字幕视口改为卡片内 flex 剩余高度，首/末段使用“半视口减半行高”动态缓冲；画面语义卡片重复说明行已删除；耗时信息移到任务行（总耗时 chip + `.job-stages` 阶段耗时区，阶段耗时按「X分Y秒 / Y秒」显示，只列展示秒数 >0 的阶段），播放器下方 `#stageText` 收敛为状态/阶段/错误；第三十六阶段补充：深链按 timeline 判定并清幽灵选中、SSE 带 `stream_id` 并在进程切换时清零、其他标签页新轮次清空旧段/总结/实体、终态 12 秒低频探活并在新轮次时恢复完整 timeline、说话人 tab 与实体筛选重绘后恢复焦点、Esc 只关展开提示 | Edge headless 合成时间轴实测：字幕卡高 360px、pane 259px（有说话人栏 220px）、卡片/pane 无横向纵向溢出、首中末段居中误差 ≤0.4px；**未做像素截图判定**，无真实浏览器点击、拖拽、播放跟随与真实 SSE 断线验证；说明行删除只是静态 HTML 契约；DOM 夹具只覆盖 app.js 用到的查询/节点/事件子集；任务行局部更新只刷新总耗时 chip、阶段区与进度条，队列位次变化才重建对应列表；OCR/画面语义状态事件更新独立 `#moduleStatus`，并仅在画面视图激活时重绘该视图；**任务行阶段区已在 Edge headless 实测窄栏（154px）换 3 行、宽栏单行、任务行无横向溢出，但未做像素截图与 SSE 连续更新重排验收**；**任务行选中态的 `.active`/`aria-current="true"`、深链 404 清选中、跨标签页新轮次与焦点恢复只有 Node `vm`+DOM 夹具与静态契约证据，真实浏览器点击、多标签 SSE 与屏幕阅读器播报未验收** | `test_web_contracts.py`、`test_ui_regressions.py`、`test_frontend_behavior.py` |
| 结果面板与总结计时（第五阶段） | 中栏三视图各自持有 `viewState`（搜索词/结果/滚动/空态/请求代次），切面板保存并恢复；画面视图把 OCR 与画面语义按 start 归并为统一时间轴（来源+帧名+原文）；搜索按视图隔离，画面范围的 `src=ocr` 同时搜 OCR 与画面语义 `verbatim`；实体视图自己处理生成中/失败/空态；右侧总结 running 每秒显示实时耗时、done 显示 `scoring.total_ms` | **没有在真实浏览器切换面板、点击时间轴、播放跟随或做像素判定**；滚动恢复与真实 SSE 联调未验收；自动总结起点已持久化到 `summaries.started_at`，SSE 首帧快照恢复刷新后的计时，服务启动恢复遗留 running；后台标签页节流未测；OCR 行无帧字段只显示「帧 —」；仓库仍无 Playwright/截图用例 | `test_frontend_behavior.py`（面板隔离、统一时间轴、按视图搜索、实体状态、总结计时）、`test_web_contracts.py` 的 `PanelViewContractTest`、`test_visual_search.py`、`test_summary.py` 缓存用例 |
| 插件实机可靠性（第三阶段，第十七、二十六、三十六阶段扩展） | 插件请求 40 秒 AbortController 超时与中文错误映射；弹窗 45 秒等待上限与按钮恢复；零网络规范化 + 查重短路；一次性配对码原子消费与新码轮换；插件/服务端 URL 规范化一致性；插件→`?vid=` 视频信息提取台深链与视频信息提取台→原视频外链；弹窗画面语义与视频信息提取台共用令牌、卡片分组、360px 无横向溢出、状态 tone/换行；第十七阶段补充：未配对 403/预检 CORS、重处理省略 backend 保留任务引擎、创建不预抓封面、内联付费确认、预设与最近任务 id 持久化、弹窗保活端口、短链变体覆盖、徽标失败不阻断响应、配对防双击、配对后在途设置响应按代次丢弃；第二十六阶段补充：`loadCurrentVideo` 有界超时、初始化并行读取、显式加载态与重试入口、`onDisconnect` 快速失败、`GET_SETTINGS`/`SUBMIT_VIDEO` 仅一次幂等重连、`PAIR`/`REPROCESS_VIDEO`/`PUT_SETTINGS` 不重试，40/45 秒语义不变；第三十六阶段补充：未配对/失效自动展开配对区并禁用提交、配对码错误保持展开、HTTP 403 状态随错误回传、付费确认文案说明本次保存为全局默认设置、通道重连丢失的首次成功按「已提交任务」呈现 | **插件实机状态（第二十七阶段更新）**：已在 Edge 158 中加载真实 MV3，实际工具栏弹窗 360×513、无横向溢出；配对、未配对 403、设置同步、付费确认、创建/复用、最近任务/深链、40/45 秒超时和 worker 断开恢复均实测。**仍未验证 Chrome、Service Worker 自然回收、真实云端任务、所有窗口尺寸/屏幕阅读器与像素级视觉**；第十七/二十六/三十六阶段的离线证据仍只覆盖各自契约，不能把 Edge 单环境结果外推为全部浏览器验收，也不能据此宣称“插件卡死已根治”。 | `test_extension_behavior.py`、`test_extension.py` 的 `PopupVisualContractTest`、`test_create_reliability.py`、`test_security_api.py` 的 ExtensionPairingTest、`test_frontend_behavior.py` 深链用例、`test_web_contracts.py` 的 DeepLinkAndSourceLinkContractTest |
| 抖音目标绑定与本地可靠性（第三十六阶段） | 抖音抓取只绑定目标作品页面，输入/落地/记录作品不一致即失败；下载只消费目标流，多视频候选优先播放器 `src`、其次按时长或“唯一自带音轨的完整候选”消歧、静音单视频直接返回、无法确认即拒绝；curl 非零/过小的分片丢弃；旧 B 站 source 按 `(BV/av 号, 分P)` 精确复用；媒体流按扩展名返回 MIME；设置原子校验/凭据三态、同源重定向、暂停轮次收口、OCR 块连续性与深链均有离线用例 | **没有运行真实抖音页面/Edge 抓取**，推荐流跳转、验证码、登录态过期与真实音视频时长都未实机复测；没有向真实服务商或 LLM 发起重定向，302 逐跳只在 mock `urlopen` 与本机回环服务上验证，未向真实上游验证；没有在真实浏览器验证深链、多标签 SSE 与焦点；`_SETTINGS_LOCK` 只是进程内锁，不解决多实例共库 | `test_douyin_grab.py`、`test_process_cancellation.py` 的 DouyinDownloadIntegrityTest、`test_create_reliability.py` 的 LegacyBilibiliSourceTest、`test_security_api.py` 的 `SettingsAtomicityTest`（含重定向与 MIME 用例）、`test_parallel_pipeline.py` 的快速 resume 用例、`test_ocr_frames.py` 的 BlockContinuityTest/CancelFramesDoneTest、`test_frontend_behavior.py` 深链/流标识/轮次用例 |
| 外部审计修复（第三十七阶段） | 搜索 LIKE 字面匹配（`%`/`_`/反斜杠转义并 `ESCAPE '\'`，覆盖字幕/画面文字/画面语义）；`/cover` 占位 SVG 对平台名转义，失败时间写 `videos.cover_failed_at` 并在 24h 内直接返回占位图、成功清空；同源重定向收敛到 `app/http_redirect.py` 并由 `main`/`llm_summary`/`vision_understanding`/`asr_backends` 共用；SSE 用 `events.subscribe_async` 的 `asyncio.Queue` + `call_soon_threadsafe` 投递；`llm_summary.forget_lock` 清理删除任务的空闲总结锁；品牌图标测试改用 Pillow 13 的 `get_flattened_data()` | 所有证据仍是离线、mock 与本机回环：**没有向真实服务商/豆包/画面语义发起跨主机或同源重定向，没有真实 SSE 长时间断开/重连与慢消费者压测，没有运行真实平台抓取或真实浏览器加载**；24h 负缓存只按数据库时间字符串判断，不处理系统时钟回拨；`forget_lock` 只清进程内空闲登记，不解决多实例或仍在途请求的锁生命周期 | `test_visual_search.py` 的 LIKE 字面匹配、`test_create_reliability.py` 的封面负缓存、`test_security_api.py` 的 SVG 转义与 `forget_lock`、`test_api_lifecycle.py` 的 `AsyncSubscriptionTest`、`test_summary.py` 的 `forget_lock` 与共享重定向、`test_asr_dispatch.py`/`test_vision_understanding.py` 的同源/跨源重定向、`test_extension.py` 的 Pillow 采样 |
| 安装与可复现交付（第二十阶段） | README 第二节补齐前置条件、venv/uv 两种安装、`ensurepip` 兜底、ffmpeg/ffprobe/curl、Whisper 首次下载与 CUDA/CPU、分离模型手动放置、`一键启动.bat` 自检边界、插件加载与配对码流程；第二十阶段契约写明未实测范围 | **未在新机器/全新 Windows 用户目录下从零安装验证**；未锁定 ffmpeg/ffprobe/curl/Node/Edge 版本，无离线安装包；Chrome 仍未加载插件（Edge 158 已在第二十七阶段实测）；分离模型无自动下载；当前工作区仍有已修改未提交文件，实际 Git 交付状态以主代理提交后的 `git status`/`git ls-files` 为准；`config.json` 按设计不入库 | 文档静态核对 + 离线契约测试；本机 1024 项通过，干净副本沿用第二十四阶段复跑记录 |

---

## 附录 A：阶段变更与验证边界

> 以下为历史阶段记录，按时间顺序保留；当前行为以正文为准。

> **验证边界先行**：第三阶段的插件改动只经过离线自动化（Node `vm` + mock `chrome`/`fetch` + 临时 SQLite），**没有在真实 Chrome/Edge 中加载插件**（第三阶段当时；第二十七阶段已补 Edge 158 实测）。因此本文可以声明“超时等待、错误映射、查重短路、配对消费、URL 规范化与深链渲染的代码契约已实现并由离线测试覆盖”，**不能**声明“插件卡死已在实机证明根治”。真实浏览器下的 Service Worker 生命周期、`AbortController` 实际计时、消息通道、标签页创建与地址栏深链均未验收。
>
> **第四阶段（UI 修复包）验证边界**：字幕边界与居中只有三类证据——Node `vm` 几何夹具（注入 `clientHeight`/`scrollHeight`/行高）、CSS/HTML 静态契约、以及本机 Edge headless 用真实布局引擎对真实 `index.html`/`app.css`/`app.js` 做的几何测量（80 段合成时间轴，API 走路由夹具）。插件弹窗视觉只有样式表/标记静态契约、Node `vm` 行为断言和 Edge headless 布局测量。**没有做像素截图判定，没有在真实 Chrome 中运行视频信息提取台，也没有在真实 Chrome/Edge 插件环境加载弹窗**（第四阶段当时；第二十七阶段已补 Edge 158 的真实弹窗）；播放跟随、拖拽、真实 SSE、像素级重排仍待验证。因此“居中误差 <1px”“弹窗 360px 不溢出”只指上述夹具/布局引擎中的测量，不等于实机像素验收。
>
> **第五阶段（面板重构包）验证边界**：中栏三视图、统一画面时间轴、按视图搜索、实体视图状态与总结计时只有三类证据——生产 `web/app.js` 在 Node `vm` + DOM 夹具中真实执行的行为断言、`index.html`/`app.css`/`app.js` 静态契约，以及后端临时 SQLite 上的 `/api/search` 与总结缓存测试。**本轮没有在真实浏览器中切换面板、点击时间轴或播放跟随，也没有发起真实 LLM 总结**（本轮未启动服务，避免读写生产库 `data/app.db`）；真实浏览器下的滚动位置恢复、像素级重排、计时器在后台标签页的节流、搜索高亮与实际 SSE 联调均未验收。
>
> **第六阶段（耗时归位包）验证边界**：任务行阶段耗时区、播放器状态行收敛与术语替换有三类证据——生产 `web/app.js` 在 Node `vm` + DOM 夹具中的真实执行断言（三个任务的 `#stageText` 文本、阶段标签与顺序、0 秒过滤、局部更新后阶段区刷新且不重建行、操作按钮不变），`index.html`/`app.css`/`app.js` 静态契约（`.job-stages` 可换行且 `min-width:0`、`:empty` 隐藏、状态行不含引擎名/耗时、`.job-stage` 可断行），以及本机 Edge headless 加载真实 `index.html`/`app.js`/`app.css`（API 走临时路由夹具，未触碰生产库）做的任务行布局测量：视口 1256/776/576 宽下任务行、`.job-main` 与 `.job-stages` 均无横向溢出，4 个操作按钮仍完整落在行内；窄栏阶段区为 154px 时三条阶段标签自动换成 3 行（高 53.5px），宽栏 613px 时单行（16.5px）；选中完成的本地任务后 `#stageText` 只有「完成」且不存在 `title` 属性。**仍未做像素截图判定，也未在真实 Chrome 中运行**：SSE 连续局部更新引发的重排/闪烁、阶段标签更多时的视觉密度、暂停/等待确认状态下的窄栏换行均未验收。
>
> **第七阶段（命名规范化包）验证边界**：本轮只改用户可见名称与本文档，**不改任何内部标识**（API 路径、SSE 事件名、数据库表/列、`local/doubao`、`asr/ocr/visual/ent`、`vision_enabled`、`src=visual` 等）。名称契约由离线测试断言（前端 Node `vm` 行为夹具、`index.html`/`app.css` 静态契约、插件 Node `vm` 行为断言、后端错误文案断言）；**没有在真实浏览器或真实插件环境里逐字核对显示名，也没有调用云端**。
>
> **第八阶段（选中态修复包）验证边界**：任务行选中态的唯一性与 `aria-current` 只有两类证据——生产 `web/app.js` 在 Node `vm` + DOM 夹具中真实执行的行为断言（选择任务 A → 选择任务 B → 再局部刷新，以及改标题触发全量重绘，两条路径都只保留 B 的选中态；局部刷新前后任务行节点与操作按钮数量不变），以及 `app.js` 静态契约（局部更新与全量重绘共用 `syncJobActive`，选中行写 `aria-current="true"`）。**没有在真实浏览器中点击任务行，也没有用屏幕阅读器验收 `aria-current` 的播报**；具体辅助技术是否朗读该状态未实测，`aria-current` 只保证标记与状态一致，不等于可访问性实机验收。
>
> **第九阶段（可信基线包）验收契约**：画面文字转写或画面语义转写在 `running` 中遇到暂停/删除并返回 `cancelled` 时，必须先把各自状态与事件落为 `cancelled`，再抛出 `_Paused`/`_Canceled` 让出 worker；任务保持 `paused` 或按删除语义退出，不得残留 `running`，也不得写入本轮半成品。离线测试不得隐式访问仓库默认 `data/app.db`：配置解析测试必须显式 mock 数据库查询或改用临时库；全套测试除在本机运行外，还须在不复制 `data/`、`.venv/`、`models/` 与 `browser_profile/` 的干净副本中通过，且运行后不得新建 `data/app.db`。本阶段不引入新依赖、不调用真实云端。验收结果：两个新增暂停用例在修复前分别复现 `ocr_status=running` 与 `vision_status=running`，最小修复后通过；本机与不含 `data/` 的干净副本均通过 489 项测试，干净副本未创建 `data/app.db`，本机生产库测试前后 SHA-256 一致。
>
> **第十阶段（统一任务流程包）验收契约**：网页与视频信息提取台插件必须加载同一个 `extension/presets.js`（网页通过固定 `/presets.js` 路由读取），七项预设名称、顺序和四项布尔映射只保留这一份定义。网页导入默认「口播分享」，可切换七项预设；只有「自由配置」展开字幕转写、画面文字转写、画面语义转写、说话人分离四个复选框，并显示与插件一致的执行摘要。网页创建任务必须显式提交四项快照，非法组合仍由后端拒绝；同链接复用不得覆盖已有配置。不自动识别视频类别，不默认开启画面语义转写，不新增依赖。（本阶段的七预设与“创建四项任务快照”作用域已由第二十三阶段改为五预设 + 全局设置 + 仅重新处理局部覆盖；队列/状态与共用预设文件契约保留。）
>
> 同阶段队列与状态验收：`GET /api/videos` 必须从同一个 FIFO 等待队列快照返回总数与各等待任务的 `queue_position`（从 1 开始），已取出运行的任务不占位；任务行只在服务端给出有效位次时显示「队列第 N 位」，轮询后不得残留旧位次。播放器主状态仍只由字幕转写／下载等主流程维护；OCR 与画面语义的 `pending/running` 在独立辅助区显示「等待／中」状态，终态不长期占位，不得用伪帧数、伪批次数或伪百分比。本地字幕转写实际调用引擎前显示「本地模型准备中（首次运行可能下载）」，这不是下载字节进度。
>
> **第十阶段（统一任务流程包）验证边界**：真实浏览器验收使用真实 FastAPI 路由和生产 `web/`/`extension/presets.js`，但数据库、work 目录与媒体夹具全部指向 `tmp/` 临时目录，`worker.start`/`worker.submit` 被替换、不启动任何模型或云端；已确认当时的七项预设与自由配置四开关（现由第二十三阶段改为五预设 + 全局设置，见第 93 条）、FIFO 队列位次、独立画面模块状态、`?vid=` 深链选中、`summary running` 在刷新后继续同一持久化起点计时、重处理对话框默认值与确认提交、删除对话框打开/取消不删除。**本轮没有做像素截图判定、没有测量横向 overflow、没有逐项核验原生对话框的焦点/Esc 恢复**；窄屏 420px 只确认关键内容仍出现在文本快照中，不构成像素级无溢出结论。
>
> **第十一阶段（总结实体链接包）验收契约**：`summaries.entities` 的每个实体固定带 `url` 字段（缺失/非法/超长归一为空字符串）；只有完整 `http/https` 地址才会进入前端 `href`，`javascript:`/`data:` 等伪协议、相对路径与空值保持纯文本 chip，时间点跳转不回退（第三十五阶段起实体改为三动作容器：非法链接只让链接动作退回 Bing 搜索，播放动作仍可跳转；本条保留当时契约）。分层 Map 必须把合法实体 `url` 原样传给 Reduce，避免长视频总结丢链接。`input_digest` 以 `SUMMARY_SCHEMA_VERSION` 开头，schema 变更后旧缓存因指纹不同自动重生成，不依赖用户手动清缓存。
>
> **第十一阶段验证边界**：链接契约由离线自动化覆盖——后端用 mock LLM 输出验证 url 归一化/落库/缓存版本，前端用 Node `vm` + DOM 夹具验证 `safeUrl` 白名单、`rel="noopener noreferrer"`、链接不绑定 seek；另做了一次真实 LLM 冒烟（React/FastAPI/Hugging Face 三个已知 URL，3/3 正确、无错误/缺失）和一次隔离浏览器交互（合法链接可点击打开、`javascript:` 与空 URL 只显示 chip 且点击不跳转；当时的整块 chip 语义已在第三十五阶段改为三动作容器，非法链接的链接动作退回 Bing 搜索，播放动作仍跳转时间点）。**仍未做批量真实视频 URL 质量评测，也未做像素级布局判定；自动化合成点击在当前会话复用了当前标签页，`target="_blank"` 新标签行为只由 DOM 契约保证，未在真实鼠标点击下单独确认。**链接正确性仍取决于总结大模型输出，误填域名时前端只保证协议安全，不保证该网址内容正确。
>
> **第十二阶段（实体九类契约包）验收契约**：实体 `type` 固定为 `person/company/ai/tool/term/game/music/media/resource`，后端对未知类型回退 `term`，不把类型集合交给模型自由生成；前端为四类新增标签「游戏/音乐/影视书籍/资料课程」并配齐浅深色胶囊。`SUMMARY_SCHEMA_VERSION` 提升为 `entity-types-v2`，升级后旧缓存指纹不同、自动重生成。
>
> **第十二阶段验证边界**：九类接受/未知回退、四类前端标签与配色、schema 版本均由离线自动化覆盖；没有用真实 LLM 验证新增四类在多类视频上的抽取质量，也没有做真实浏览器下新四类的点击或像素验收。
>
> **第十三阶段（测试与费用止损包）验收契约**：两条曾漏 mock 的路径已封堵——`tests/test_parallel_pipeline.py::test_cpu_heavy_modules_never_run_at_the_same_time` 与 `tests/test_ocr_status.py::test_enabled_cloud_speakers_do_not_run_local_diarization` 必须在用例内显式 mock `pipeline.speaker_names.resolve_names`，`pipeline.process` 里的说话人命名不得在 `DEEPSEEK_API_KEY` 存在时真实外呼。测试包 `tests/__init__.py` 安装离线网络守卫：在建立连接或解析 DNS 之前拒绝非回环地址，外部 socket/DNS 直接失败；本机回环（`127.0.0.1`/`::1`/`localhost`）仍允许，供本地夹具使用。标准命令改为 `.venv\Scripts\python.exe -m unittest discover -s tests -t .`，顶层 `-t .` 使测试包初始化因此生效。云端缺少 Key 时，用户指引只允许设置页（DPAPI 加密）或环境变量 `DEEPSEEK_API_KEY`/`DOUBAO_API_KEY`/`VISION_API_KEY`，不得建议写入 `config.json`；错误文案也不得包含 `config.json` 密钥指引。本阶段验收后测试数量统一更新为 528 项。
>
> **第十三阶段验证边界**：以上只以离线测试与静态文案断言为准；守卫拦截的是测试进程发起的非回环外呼，不宣称覆盖真实浏览器、Node 子进程或已建立连接之后的网络行为，也不替代真实云端联调。
>
> **第十四阶段（结果与媒体完整性包）验收契约**：
>
> - **结果提交隔离**：任务状态已落 `done` 后，worker 的 staging 收尾（`has_staging`/`commit_staging`）抛异常只记录日志，不进入失败清理——不回滚备份、不把状态改写为 `failed`、不删除本轮新结果。任务未到 `done` 时仍走既有失败路径：回滚旧结果并标 `failed`。
> - **删除后写入保护**：`append_segment/save_ocr/save_visual/save_entities/start_summary/save_summary/backup_results/rollback_staging/save_speaker_alias` 不得给已不存在的视频新增或恢复子表行；存在性校验与写入放在同一 SQL 或受写锁保护的事务内。该保护只阻止新孤儿，不清理历史遗留。
> - **重建清备份**：`db.rebuild_video` 把任务重置为 `pending` 的那条条件 UPDATE 与清空 `ALL_RESULT_TABLES`、`result_backups` 在同一事务里完成；状态为运行中/暂停时命中 0 行，结果与备份都不动。重建后若本轮失败，不得回滚出重建前的旧结果。
> - **创建失败清理**：`POST /api/videos` 新建路径在元数据解析、元数据落库或 `worker.submit` 任一步失败时，必须删除刚插入的行再把错误抛出；不得留下永久 `pending` 孤儿，第二次同链接请求应重新创建（返回非 `reused`）而不是复用孤儿。`force` 重建失败时保留原任务并标 `failed`（写入原因），可再次重建。畸形链接在落库前返回可读 400，不产生行。**零网络复用路径不变**：同 `source` 命中时仍在解析元数据、抓封面、入队之前直接返回 `reused`。
> - **抽音频原子发布**：`extract_audio` 让 ffmpeg 写同目录临时 WAV（最终名以外的 `.wav`），仅在返回码为 0 后用 `os.replace` 原子发布为 `audio.16k.wav`；失败、暂停、删除都清理临时文件且不发布半截 WAV；只有已发布的成品才被复用，上次失败的半截文件不会让续跑跳过抽取。
> - **下载成品校验**：`download_generic` 必须 `returncode == 0` 才认领文件，候选只接受受支持的媒体扩展名且文件确实存在（不探测编码）；优先采用 yt-dlp `--print after_move:filepath` 打印的路径，但该路径同样要过这套成品判定；多个候选无法确定时抛错，不猜。
> - **临时文件不是视频**：`.part`、`.ytdl` 与未知扩展名一律不算成品，不会被返回、复用或当成下载成功。
>
> **第十四阶段验证边界**：以上只由离线自动化覆盖——`pipeline.run` 的 ffmpeg/yt-dlp 调用被 mock，临时目录里只放合成文件；没有运行真实 ffmpeg/yt-dlp，没有联网下载，也没有验证真实平台的断点续传、磁盘写满、进程被强杀或断电后的临时文件残留。因此本文只声明这些路径的代码契约与离线断言，不声明真实下载/磁盘故障场景已实测。第十四阶段曾保留的边界是 done 后 commit 失败可能残留旧备份，且当时没有轮次/epoch 标记；第十五阶段已通过 `result_epoch/result_complete` 与备份归属规则收口：完整轮次丢弃残留备份，未完成轮次才恢复。
>
> **第十五阶段（总结正确性与轮次栅栏包）验收契约**：
>
> - **总结解析**：`_parse_summary` 只接受最外层 JSON 对象且 `overview` 非空；完整对象前后夹带解释文字时不得误取内层实体/要点片段。非法结构只重试一次，第二次仍非法按失败处理：不写 `done`、不覆盖旧成功总结，调用方看到的是失败而不是半截纪要。
> - **分层 Map 健壮性**：Map 合成时模型给出的非法时间戳（字符串、容器、NaN/Inf）安全回退 0 秒，不让单个坏字段报废整片；空对象、全空数组与空白摘要不计成功片；空结果或成功片不足一半时走既有三通道均匀采样（保留首/中/尾），不把空分层当成有效总结。
> - **轮次栅栏**：`videos.result_epoch` 在重处理/重建/回滚时递增，`result_complete` 只在真正 `done` 时置 1；`result_backups` 记录备份所属 `epoch` 与被快照内容自身的 `complete`。归属判断只看轮次与完整性，不靠时间戳。`done` 后提交失败残留的备份属于已完整轮次，后续重处理直接丢弃；只有当前轮次未完成时才恢复快照。回滚本身也推进 epoch，作废被中断轮次的迟到写入。
> - **总结归属**：reprocess/rebuild/delete 之后，旧轮次的手动或自动总结不得 `save_summary` 落库、不得广播 `summary` 终态、不得 `events.clear` 新轮次缓冲；手动总结发现轮次已推进返回 409，自动总结返回 `skipped`。在途 HTTP 请求不会被主动取消，已发出的模型/检索调用仍可能计费。
> - **旧库迁移**：`init()` 用 `ALTER TABLE` 给 `videos` 补 `result_epoch/result_complete`、给 `result_backups` 补 `epoch/complete`，历史 `done` 任务迁移为完整轮次；不重建表、不丢历史数据。
>
> **第十五阶段验证边界**：以上只由离线自动化覆盖——临时 SQLite、mock LLM/检索与前端 Node/DOM 夹具；没有发起真实云端总结，没有做真实网络中断、真实重处理或真实浏览器 SSE 联调。`_summary_rounds` 只是进程内登记，不提供跨进程栅栏；在途 HTTP 的真实取消费用行为、SSE 最终校验与 publish/clear 之间的微窗口均未实测。
>
> **第十六阶段（状态机/SSE/布局包）验收契约**：
>
> - **队列过滤（paused / deleted / running）**：等待队列快照（列表的队列总数与 `queue_position` 同源）只保留仍会执行的任务——已删除行、`paused`/终态任务、以及已出队正在执行（running）的 vid 都不计入等待队列，也不占位；worker 取出任务后仍以 `db.RUNNABLE_STATUSES` 复核，排队期间被暂停的任务直接跳过、保持 `paused`，不标 `failed`、不回滚 staging、不补发终态，行已不存在的任务直接丢弃、不重建也不广播。同一 vid 同一时刻至多一个执行实例，重复 `submit` 与暂停让出的交错不得让同一任务并发执行；resume 在暂停让出后的重新入队是合法续跑，必须执行。`pipeline.process` 入口沿用同一清单做二次守卫，非可运行状态不改任何字段。
> - **启动恢复 aux cancelled**：服务启动把遗留 `pending/downloading/processing` 标为 `interrupted` 的同一条恢复流程里，必须把这两个模块仍停在 `pending/running` 的 `ocr_status` / `vision_status` 落为 `cancelled`（原因写明进程重启中断），刷新后的界面不得继续显示「画面文字转写等待中 / 画面文字转写中 / 画面语义转写等待中 / 画面语义转写中」；已是 `ok/partial/failed/skipped/cancelled` 的模块状态、以及 `done/failed/paused` 的任务一律不覆盖。该恢复不写半成品帧/块，也不对外广播事件。
> - **最终暂停不广播 done**：`done` 写入后立即回读真实任务状态；若任务已删除则按 `_Canceled` 退出，若状态不是 `done`（例如暂停落在最后一次检查点之后，暂停保护使状态保持 `paused`）则按 `_Paused` 让出，**不广播 `done`、不启动自动总结、不把本轮标为完整**。只有实际处于 `done` 的路径才发布 `done` 事件并触发自动总结，事件与总结的既有顺序不变。
> - **snapshot seq 防旧事件覆盖**：SSE 首帧 `snapshot` 必须携带生成时刻该视频的当前事件序号（字段 `seq`，无实时事件时为 0）。前端把它并入 `lastSeq`，并丢弃 `seq <= snapshot.seq` 的旧实时事件——旧事件不得用旧的 `status/stage/progress/summary` 覆盖快照；只有 `seq > snapshot.seq` 的事件才更新界面。快照本身不是广播事件、不消耗新的服务端 seq，也不替代 `after` 断线补发；无 seq 的握手补发（`segment` 补发与总结终态）不参与该比较。
> - **任务切换 / 删除统一清理**：切换到另一任务与删除当前任务（本机 DELETE 成功或收到 `deleted` 事件）必须走同一清理入口，统一重置 `current`、`data`、总结状态与计时 chip、三个 `viewState`（搜索词/结果/滚动/空态/代次）、说话人筛选与当前段、播放器 `src` 与占位、`#moduleStatus`、`#stageText`、「回到当前」、`lastIdx/lastSeq`、SSE 连接与重连计时器。删除非当前任务只更新列表，不影响当前视图；删除当前任务后不得残留上一任务的字幕/总结/搜索/滚动/计时，也不得再为该任务重开事件流。两条路径不得各留一份只清一半的实现。
> - **自由配置顶栏换行与窄栏按钮换行**：「自由配置」展开后，顶栏容器必须允许换行（`flex-wrap:wrap`），四个复选框与云端费用提示各占整行，链接输入框与导入按钮不被挤出视口，窄视口下不产生横向滚动、不裁切控件；任务行操作按钮区（`.job-acts`）在窄左栏下必须换行或收缩，全部按钮完整可见可点，不撑出任务行横向滚动。布局契约只以静态 CSS/HTML 与 DOM 夹具断言为准。
>
> **第十六阶段（状态机/SSE/布局包）验证边界**：状态机与 SSE 契约由离线自动化（临时 SQLite、Node `vm` + DOM 夹具、CSS/HTML 静态契约）覆盖，**没有做真实 SSE 断线重连或真实浏览器点击**。布局另用真实 Kimi Code 内置浏览器加载实际 `web/app.css` 的临时探针测量：1280、1024、900px 视口下，自由配置 URL 输入框与付费提示均位于页面内；230px 任务栏中重处理/暂停/OCR/原链接/删除五个按钮均在容器内，`documentWidth===viewport`，`allButtonsInside=true`、`allContentInside=true`（当时的 OCR 为可写按钮；第二十三阶段改为只读/移除，见第 93 条）。这是布局引擎几何证据，不是完整应用像素截图或所有窗口尺寸的保证；启动恢复只覆盖本机单服务，不解决多实例共用同一数据库。

> **第十七阶段（插件契约与弹窗可靠性包）验收契约**：
>
> - **未配对 403 与 CORS**：来自格式合法插件 Origin（`chrome-extension://<32 位 a–p>`）的响应——包括未配对写请求的 403、预检 `OPTIONS` 的 200/403，以及已配对请求与 `/api/extension/pair` 的普通/错误响应——都必须带 `Access-Control-Allow-Origin: <该精确 Origin>`、`Vary: Origin`、允许头 `Authorization, Content-Type` 和允许方法 `GET, POST, PUT, DELETE, OPTIONS`。预检不要求 Bearer：`/api/extension/pair` 的预检直接 200，其他未配对路径的预检返回 403 但同样带 CORS 头，插件因此能读到 `{"detail":"插件未配对"}` 并显示「插件未配对」，而不是退化成「无法连接本机服务」；缺少 `detail` 的 401/403 仍回退为「插件未配对或配对已失效，请重新配对」。只回显格式合法的插件 Origin（未登记也要在 403/预检上回显，否则未配对插件读不到 403），不回显 `null`、普通网页 Origin 或通配 `*`；未配对的普通 GET 不因带插件 Origin 获得 CORS 放行，非插件请求的 403 语义与响应头不变。
> - **重处理保留 backend**：`POST /api/videos/{vid}/reprocess` 的 `backend` 省略、空串或 `null` 时，保留任务当前使用的引擎——任务级 `asr_backend_override` 优先，其次上一轮实际 `backend`，两者都没有才保持 NULL、沿用全局设置；只有显式传 `local`/`doubao` 才写入新覆盖。响应中的 `backend` 只是回显（省略时为 `current`），实际生效引擎以任务保存的覆盖为准；非法 `backend` 仍 400，并发重复请求仍只有一个命中、其余 409。
> - **封面按需获取**：`POST /api/videos` 的新建与重建路径不再同步下载平台封面（不调用 `download_thumbnail`、不等待封面网络），只保存解析得到的 `thumbnail_url` 并清空 `cover_path`（重建后数据库不再引用旧封面）。封面只在两条按需路径产生：`GET /api/videos/{vid}/cover` 在本地缓存缺失且存在 `thumbnail_url` 时按需抓取（每次请求至多一次下载尝试），成功落库，失败/超时返回平台占位 SVG，任务状态、列表响应与创建响应都不受封面失败影响；流水线下载完成后仍可从成片抽帧、落库并广播 `cover`。同 `source` 复用路径依旧零封面请求；封面路径越界仍 404，占位图行为保留。
> - **内联付费确认**：画面语义转写被勾选（预设或自定义）时，弹窗在云费用区显示「画面语义转写会上传抽帧，并产生云端费用。」并提供确认勾选框「我已知晓本次会上传抽帧并产生云端费用」；未勾选时「处理当前视频」与「按新配置重新处理」禁用，强制触发也只提示「请先勾选确认……」且不发送 `SUBMIT_VIDEO`/`REPROCESS_VIDEO`。每次提交或重新处理成功后清空勾选，下一次仍需重新确认——确认状态不写入存储、不跨会话或跨任务豁免。未开启画面语义转写时该区不出现、不阻挡提交；四项开关非法时按钮仍禁用；生产弹窗脚本不再调用 `window.confirm`/`alert`/`prompt`。
> - **任务与预设持久化**：弹窗把当前预设 key（`preset`）与最近一次任务 id（`currentTaskId`）写入 `chrome.storage.local`：预设下拉变更即保存（第二十三阶段起实际处理设置以本机全局设置为准，本地 key 只作显示缓存），提交/复用/重新处理成功即记住任务 id；重开弹窗恢复上次预设与「打开视频信息提取台」的 `?vid=<id>` 深链，未知/损坏的预设 key 回退当前全局默认「字幕转写」，缺失/损坏的任务 id 不导致弹窗报错（非法 id 仍由视频信息提取台忽略）。自定义的四个开关不写入存储，重开按默认值渲染；恢复的预设仍走既有合法性校验（四项全关、无字幕转写却开说话人分离、画面语义未勾选确认时按钮禁用）。记忆的任务只用于深链与「按新配置重新处理」入口，不得自动提交、自动重新处理或自动轮询，也不得伪造任务状态；存储不可用或字段损坏时按默认值启动且不抛错。
> - **Service Worker 保活端口**：弹窗在等待本机响应期间通过 `chrome.runtime.connect` 建立一条长连接端口，后台注册 `onConnect` 接收；成功、失败、45 秒超时与弹窗关闭都必须 `disconnect`，不累积多条端口。端口只降低后台在等待期间被回收的概率，不承载业务结果、不改变 40 秒请求上限与 45 秒等待上限，也不得让失败请求假成功；端口建立失败、后台无监听或端口提前断开都只降级为既有等待逻辑，不阻断提交、不产生未处理的 Promise 拒绝。
> - **短链覆盖**：`manifest.json` 的 `host_permissions` 与 `content_scripts.matches` 覆盖 `bilibili.com`/`b23.tv`/`bili2233.cn`、`douyin.com`/`iesdouyin.com`、`youtube.com`/`youtu.be`/`youtube-nocookie.com`，弹窗用同一支持主机清单判断当前标签页，短链页面也能读取当前视频并提交（不只长链页面可用）；内容脚本缺失时提示刷新而不是误报“不支持”。插件 `sites.js` 与服务端 `metadata.normalize_url` 继续对上述短链变体（末尾斜杠、分享/追踪参数、`?si=`/`?t=`、中文分享文案粘贴）逐项一致：保留定位视频所需的短链主机与路径、剥掉追踪参数，`youtu.be/<id>` 归一为 `watch?v=<id>`；短链不被识别成 `generic` 平台，不在插件端擅自展开（展开仍依赖本机 yt-dlp 重定向）；`notb23.tv`、查询参数里嵌套的短链等不误判。
> - **徽标不阻断响应**：`chrome.action.setBadgeText` 是尽力而为：成功/失败路径的徽标写入（`OK`/`ERR`）抛错或不可用时只记录，不阻断 `sendResponse`；每条消息必须恰好收到一次 `{ok:true,result}` 或 `{ok:false,error}`，绝不因徽标异常变成“后台无响应”。弹窗打开时清空徽标同样不得阻断初始化；既有中文错误映射与 40 秒超时语义不变。
> - **配对防双击**：配对按钮在请求进行中禁用且幂等——连续双击、快速重复点击只发出 1 次 `PAIR`，第二次不得重复消费一次性配对码，也不得用第二次的 403 覆盖第一次的成功提示；空白配对码不发请求；成功后清空输入、显示「插件配对成功」并恢复按钮，失败恢复按钮并显示错误。服务端「同码仅一次」的一次性消费语义不变。
>
> **第十七阶段（插件契约与弹窗可靠性包）验证边界**：以上九项只由离线自动化覆盖——后端 CORS/预检、重处理保留 backend、封面按需与复用零网络使用临时 SQLite 与 ASGI 测试客户端；插件与弹窗用 Node `vm` + mock `chrome`/`fetch`/`storage` 执行生产 `extension/` 脚本；短链用 Python 与 JS 两侧逐对比较。没有发起真实平台请求，没有运行真实 yt-dlp 或真实封面下载，没有触碰生产 `data/app.db`。**本阶段不宣称真实 Chrome/Edge 已加载插件，也不宣称插件 Origin 分配、CORS 预检、Service Worker 生命周期（含保活端口在真实 MV3 中的回收/断开行为）已实机验证**；真实 40/45 秒计时、真实消息端口保活效果、内联确认的焦点/Esc/像素、真实配对码消费与地址栏深链仍全部未验收。

> **第十八阶段（OCR 调度与复用包）验收契约**：
>
> - **云端网络不持 CPU 许可**：画面文字转写、本地字幕转写与本地说话人分离仍共用任务内唯一 CPU 许可，任一时刻只跑一个；云端字幕转写的网络等待（豆包批处理提交、轮询与结果下载）**不占**该许可，因此云端转写期间本地画面文字转写可以推进。许可仍只属于单个任务、不跨任务共享；等待许可的模块在暂停/删除时立即放弃并退出，被放弃的画面文字转写落 `cancelled`，不留 `running` 或半成品。
> - **云回退本地仍互斥**：云端字幕转写失败并自动回退本地时，本地转写必须在真正调用本地引擎之前重新取得同一 CPU 许可，与本地分离、画面文字转写继续互斥——不得因为“云阶段不持许可”就让回退后的本地推理与画面文字转写重叠。既有回退提示（`fallback_from`/`fallback_reason` 与任务行文案）不变，回退本身仍不重试云端。
> - **OCR pending / running 分离**：`ocr_status` 的 `pending` 只表示“尚未开始实际识别”（等待共享抽帧、等待 CPU 许可或识别引擎尚未就绪），`running` 只在取得 CPU 许可并真正进入逐帧识别时写入；两者切换各广播一次 `ocr_status` 事件，前端独立区域据此只显示「画面文字转写等待中」或「画面文字转写中」。`pending` 期间不显示帧数或百分比；中止流水线（暂停、删除、字幕转写失败让出）时停在 `pending` 或 `running` 的 OCR 都必须落 `cancelled`，终态（`ok/partial/failed/skipped/cancelled`）不得回退为 `pending/running`。
> - **真实计数**：`run_ocr` 的 `on_progress` 只在真实完成一个时间轴位置时回调，携带 `frames_total`/`frames_done`/`frames_reused`/`init_ms`/`inference_ms` 的当下累计快照；pipeline 另测量并落库真实等待 `ocr_wait_ms`（OCR 就绪到取得 CPU 许可），并把 `run_ocr` 返回的真实指标按 `ocr_init_ms`/`ocr_inference_ms`/`ocr_reused_frames`/`ocr_engines_initialized`/`ocr_frames_total`/`ocr_frames_done` 写入 `stage_timings`（只有返回里存在的字段才写）。指标缺失时不得写占位值或 0/0；帧进度只增不减且不超过抽样总数，取消或失败时停在真实已完成的数字上，不得出现伪帧数、伪批次或百分比。
> - **SHA-256 完全相同帧复用**：对帧文件内容计算 SHA-256，字节完全相同的帧只识别一次，其余同哈希位置直接复用该次识别结果；每个复用位置仍保留自己的原始采样时间戳（块起止按各自时间计算），时间轴覆盖与既有块合并语义不变。只承认内容完全相同，不做感知哈希、相似度或变化检测等近似去重；读不到文件或哈希失败按不可复用处理、照常识别。`frames`/`frames_total` 仍如实反映时间轴位置总数，`frames_reused` 单独记录复用位置数，不得把复用描述成“抽帧变少”。
> - **on_progress 前端展示**：`on_progress` 的快照由 pipeline 转成 `ocr_status`/`ocr_progress` 事件（事件里为已处理/总帧数与复用帧数）；前端在独立 `#moduleStatus` 显示 `pending` 的「画面文字转写等待中」、`running` 且拿到真实总帧数时的「画面文字转写中 已完成 X/Y（复用 N）」，没有真实数字时只显示「画面文字转写中」。不覆盖主阶段、不自行估算或写百分比；任务切换、终态或删除后清除，前端不保留上一轮数字。
> - **本阶段明确不做**：不宣称真实模型提速百分比（没有真实视频基准）；不做近似帧去重（不合并“看起来一样”的帧）；不盲调 `max_workers`、`num_threads`、抽帧 FPS 或分辨率的默认值。
>
> **第十八阶段（OCR 调度与复用包）验证边界**：以上各项只由离线自动化覆盖——`ocr_frames.run_ocr` 的引擎、抽帧与 `on_progress` 用 mock 引擎与合成帧文件断言；调度与云回退用 mock `transcribe`/`run_ocr`/`sample_changed_frames` 断言语义；`ocr_status` 用临时 SQLite 与事件缓冲断言；前端用 Node `vm` + DOM 夹具断言 `#moduleStatus` 文案。**没有加载真实 RapidOCR/Whisper 模型，没有发起真实云端请求，没有真实视频基准，也没有在真实浏览器中验收**：真实引擎初始化时间、推理吞吐、真实视频的重复帧比例与总耗时均未测量。因此本文只声明调度、状态、计数与复用规则的代码契约，不声明任何提速百分比，也不代表真实模型、真实浏览器或云端已验收。测试不新增依赖，不写生产 `data/app.db`。

> **第十九阶段（OCR 真实基准包）实测结论**：本阶段只做只读真实帧评测，不改生产代码或默认参数。固定 36 帧（来自三组现有任务、均匀选取）实测墙钟：`1×2=184.724s`、`2×2=107.691s`、`4×1=107.602s`、`4×2=85.009s`；临时放宽 worker 上限的补测为 `6×2=91.754s`、`8×2=96.110s`。当前 `4×2` 最优；四组主测与补测的文本 SHA-256 全部一致，30 个合并块一致，初始化分别约 0.12/0.28/0.62/0.63/1.25/2.10s，推理占绝对主导。该结论只代表本机、这组帧与当期负载，不能外推为所有视频的稳定提速。
>
> **近似复用风险实测**：对现有 11 组帧做相邻帧缩小灰度差异统计，字节/像素精确重复仍为 0。热点样例 `1c4fc757ecd9` 的 47 对相邻帧在 MAE≤0.1/0.25/0.5 时分别有 15/20/35 对候选，但真实 OCR 结果中这些候选的文字全部发生变化，同文可复用数为 0；继续放宽到 1.0/2.0 时文字变化候选为 37/38 对。差异可能是真实内容变化，也可能包含 OCR 抖动；没有人工真值前不得把差异当噪声，也不得据此启用近似复用。本阶段没有将近似去重写入生产路径。
>
> 第十九阶段沿用第十八阶段的本机与干净副本 **666 项通过、0 失败**结果；生产代码未改变，因此不重复跑全量测试制造负载。临时基准脚本与模块副本均已删除，未写生产 `data/app.db`。

> **第二十阶段（安装与可复现交付包）验收契约**：补齐 README 安装路径，并修改 `app/main.py`、`app/pipeline.py`、`config.json`、`一键启动.bat` 与相关测试；不新增依赖，不执行 Git 写操作。
>
> - **前置条件**：新机器须满足第二节 2.1 的清单——Windows 10/11 x64、Python 3.12、`ffmpeg`/`ffprobe`/`curl` 在 `PATH`、Node.js（仅前端/插件测试需要）、Edge 稳定版与可见桌面（仅抖音抓取需要）。
> - **安装**：venv 与 uv 两种方式都必须只安装 `requirements.lock.txt` 里的 38 个直接依赖精确锁定项；pip 缺失时用 `ensurepip` 恢复，不得改用系统全局 pip 或未锁版本。传递依赖由 pip 按当时可用版本解析，未在本文件锁定。
> - **配置回退**：`config.json` 缺失时 `pipeline.load_config()` 回退读取 `config.example.json`，不会改写用户文件；JSON 损坏、编码错误、根节点非对象或两份文件均缺失时抛出带中文说明的 `ConfigError`。数据库设置只覆盖用户显式保存过的键，不会用默认设置静默改写 `config.json`。
> - **模型边界**：只有本地 Whisper 字幕转写会在首次使用时自动下载模型到 `models/`；说话人分离的 `segmentation.onnx` 与 `embedding.onnx` 必须手动放置，不得写成自动下载；RapidOCR 模型随 Python 依赖包提供。
> - **插件**：必须给出 `chrome://extensions` / `edge://extensions` → 开发者模式 → 加载 `extension/` 目录的步骤，以及设置页生成一次性配对码、弹窗粘贴配对的流程；不得写成商店安装、脚本自动注入或自动配对。
> - **可复现交付的边界**：本阶段没有在全新机器或全新 Windows 用户目录下从零安装验证，没有在真实 Chrome/Edge 中加载插件或完成真实配对（第二十七阶段已补 Edge 158），没有运行真实 ffmpeg/curl/Edge 抓取。
> - **Git 交付边界**：本文不把当前工作区里已修改未提交或未跟踪（`git status` 的 `??`）的文件写成已提交或已纳入 Git。编写本阶段时，`README.md` 及后端/前端/测试多个文件为已修改未提交，`extension/`、`tests/__init__.py`、`app/speaker_names.py`、`app/vision_understanding.py` 与部分新增测试文件仍未跟踪、未纳入 Git；实际交付状态以主代理提交后的 `git status`/`git ls-files` 为准。
> - **测试数量**：本阶段新增 8 项健康检查、配置与启动脚本契约测试；验收后统一更新为 674 项。
>
> **第二十阶段验证边界**：以上内容只经 README 静态契约核对——用临时脚本检查必需段落与禁止保留的旧说法，脚本未入库、未新增测试用例；没有执行真实安装、真实模型下载、真实浏览器插件加载、真实配对或真实桌面抓取。安装步骤依据仓库文件与当前开发机的 `where` 输出整理，不等于已在另一台机器复现。

> **第二十一阶段（系统图标包）验收契约**：本阶段只统一品牌标识，不改功能、接口、数据库、SSE 或操作图标。
>
> - **统一构图与唯一来源**：新增 `web/brand.svg` 作为系统图标的**唯一构图来源**——64×64 网格、圆角蓝色徽章底、白色播放三角与双字幕线，不放任何文字；网页、插件与导出 PNG 都从这一份构图派生，不维护第二套形状或另一份内联品牌图。
> - **插件真实 PNG**：`extension/icons/` 由 `web/brand.svg` 导出并保存 16×16、32×32、48×48、128×128 四个**真实位图** `brand-16.png`/`brand-32.png`/`brand-48.png`/`brand-128.png`，不是 SVG 改扩展名、不是运行时缩放的占位文件；四个尺寸在浅色与深色背景上都保持可辨识的徽章轮廓与白色前景对比度。
> - **网页**：`index.html` 以 `/brand.svg`（仓库文件 `web/brand.svg`，由后端同路径返回）作 favicon（`rel="icon" type="image/svg+xml"`），并在页头 `h1` 品牌行用同一文件显示构图；品牌图只作装饰，旁边的 `h1` 文本「视频信息提取台」仍是页面名称。
> - **插件清单与弹窗**：`manifest.json` 的 `icons` 与 `action.default_icon` 按 16/32/48/128 四个键指向上述 PNG，使扩展管理页与浏览器工具栏使用真实插件图标；`popup.html` 标题区显示同一品牌标识，标题文本「视频信息提取台插件」仍提供名称。
> - **装饰图像与可访问名称**：所有品牌 `img` 使用空 `alt`（`alt=""`），不把产品名写进图片替代文本；可访问名称继续由相邻的 `h1`/标题文本提供，不允许只靠图像传达名称，也不新增重复播报。
> - **Git 白名单**：`.gitignore` 继续忽略 `*.png` 媒体产物，只为 `extension/icons/` 下的 PNG 增加 `!extension/icons/*.png` 白名单放行（其余 `*.png` 仍忽略）；`web/brand.svg` 是矢量源文件，不受 `*.png` 规则影响，正常纳入版本控制。
> - **明确不做**：**不替换既有操作语义图标**（设置、播放/暂停、删除、刷新、链接等内联 SVG sprite 保持原样）；**不修改 Windows `.lnk` 快捷方式二进制**（`视频信息提取台.lnk` 不动，其图标不随本阶段刷新）；不新增依赖，不改 API、数据库或 SSE，不在图片里放文字。
>
> **第二十一阶段验证边界**：构图、四个 PNG 的格式与像素尺寸、`web/brand.svg` 的唯一来源、网页 favicon 与 `h1`、`manifest.icons`/`action.default_icon`、弹窗标识、空 `alt` 与文本名称、`.gitignore` 白名单只由静态文件契约与离线检查覆盖。**没有在真实 Chrome/Edge 中重新加载插件并观察工具栏/扩展管理页图标，也没有在桌面或资源管理器中查看 `.lnk` 图标**——真实插件安装后的图标显示仍待实机，深浅背景清晰度以构图对比度为准，不做像素级视觉验收。

> **第二十二阶段（七套主题色包）验收契约**：本阶段只替换控制台主题外观的强调色包，不改功能、接口、数据库、SSE 或操作语义图标，不新增依赖，不执行 Git 写操作，不发起真实网络/云端请求，不写生产 `data/app.db`。
>
> - **删除旧主题**：删除原 `blue`/`violet`/`teal`/`amber` 四套强调色（旧浅色 `#2563eb`/`#6d28d9`/`#0f766e`/`#b45309` 及其深色变体、对应 `.swatch[data-a=...]` 色块一并移除）；保留 `data-accent` 变量机制，不新增第二套主题开关。
> - **七套主题与精确色值**：强调色固定为七套——初音绿 `#39c5bb`、暖橙 `#ff9f43`、天蓝 `#6ec6f0`、奶油黄 `#f7d06b`、薰衣草 `#b39ddb`、樱花粉 `#ff9eb5`、玫瑰红 `#ff6b81`；设置弹窗「主题外观」按七套显示色块，`aria-label` 使用对应中文名（初音绿主题/暖橙主题/天蓝主题/奶油黄主题/薰衣草主题/樱花粉主题/玫瑰红主题）；原有 `data-theme` 的 light/dark 切换语义不变，不为新增色包引入第二套深浅开关。
> - **默认初音绿**：页面初始 `data-accent`、无存储时的默认值、读取非法值后的回退值都必须是初音绿 `#39c5bb`，不残留旧默认。
> - **旧 localStorage 回退**：`theme`（`light`/`dark`）键语义不变；`accent` 键只接受上述七套合法值，旧版保存的 `blue`/`violet`/`teal`/`amber` 及其他未知值在读取时回退到默认初音绿，不把非法值写进 `data-accent`，不出现无色或未定义 CSS 变量；回退不要求改写旧存储。
> - **浅色主题的深前景与对比度**：奶油黄、天蓝、樱花粉等浅色强调不能沿用白色前景——强调色作底色时按钮/徽标文字改用深色前景，强调色作文字时使用该包的深色变体，并与所在浅底（页面底色或 `--accent-weak`）按 WCAG 相对亮度公式计算对比度 ≥4.5:1；深色模式保持可读，不为凑对比度反转 `light`/`dark` 的语义。
> - **插件图标联动仍未实施**：插件工具栏/动作图标仍是第二十一阶段的静态 PNG，不随七套主题变色；本阶段没有实现本机主题向插件同步，也没有调用 `chrome.action.setIcon`。若要验证，必须由本机服务同步当前主题并在真实 Chrome/Edge 插件环境观察 `chrome.action.setIcon` 生效，本轮没有做。
>
> **第二十二阶段验证边界**：色值、旧主题移除、默认值、旧 `accent` 回退、`aria-label` 中文名与浅色前景对比度只由静态 CSS/HTML/JS 契约与对比度公式计算检查，**没有在真实浏览器中逐一切换七套主题，也没有做像素截图、实际颜色采样或跨显示器色差判定**；插件图标联动未实施，未在真实 Chrome/Edge 加载插件，不能把本阶段写成真实浏览器主题切换或插件图标联动已验收。

> **第二十三阶段（全局处理设置包）验收契约**：本阶段把网页、插件与任务执行的处理选项收敛为一套全局设置，并调整任务级覆盖与任务行耗时展示；不改 API 路径、SSE 事件名、数据库表名/列名中的既有内部标识，不新增依赖，不执行 Git 写操作，不发起真实网络/云端请求，不写生产 `data/app.db`。本阶段替代第十阶段「七项预设 + 每次创建四项任务快照」的作用域部分，第十阶段其余队列、状态与共用预设文件契约保留。
>
> - **五个预设与唯一映射**：`extension/presets.js` 只保留五个固定预设，网页经 `/presets.js` 读取同一份定义，插件不得另写一套映射。固定映射为：
>
> | key | 中文名 | 字幕转写（ASR） | 画面文字转写（OCR） | 画面语义转写（视觉） | 说话人分离 |
> |---|---|---|---|---|---|
> | `asr` | 字幕转写 | 开 | 关 | 关 | 关 |
> | `asr_ocr` | 字幕图文 | 开 | 开 | 关 | 关 |
> | `ocr_vision` | 画面理解 | 关 | 开 | 开 | 关 |
> | `interview` | 访谈对话 | 开 | 开 | 关 | 开 |
> | `full` | 全量分析 | 开 | 开 | 开 | 开 |
>
> `custom`（自定义）不是第六个固定预设，而是四项布尔值不匹配上述任一预设时的派生标签；任何其他合法组合都显示「自定义」。四项全关非法；开启说话人分离必须同时开启字幕转写。不得把 `custom` 当成可保存的固定预设 key，也不得按视频内容自动选择预设。
>
> - **全局共享与生效顺序**：四项开关仍存 `settings` 表的既有键 `asr_enabled`/`ocr_enabled`/`vision_enabled`/`diarization_enabled`，是网页、插件、新建任务与未定制任务共用的唯一全局值。任务有效选项按固定顺序解析：`videos.options_customized=1` 时用该任务四项列；否则一律用最新全局设置，任务行旧列值不参与解析。新建任务不产生局部覆盖；未开始执行的未定制任务在真正启动时读取最新全局值，已在执行的一轮不回溯改写已开始的模块。网页保存设置后立即成为全局值，影响后续启动与重新处理，不要求逐任务确认。
>
> - **reprocess 默认局部覆盖**：只有 `POST /api/videos/{vid}/reprocess` 会把当前选择保存为该视频的局部覆盖。重新处理对话框以任务有效选项为默认值（已定制任务用其四项列，未定制任务用全局设置），提交时在同一条状态迁移里写入四项列并把 `options_customized` 置 1；不新增「是否保存为局部设置」确认开关，也不要求二次确认。省略四项参数的重处理请求同样以当前有效选项为准并记为局部覆盖，不得偷偷回退到全局或清空已有覆盖。`continue`/`resume` 不改变该标记；同链接复用不覆盖已有任务的定制状态。
>
> - **options_customized 迁移**：`videos` 新增 `options_customized INTEGER NOT NULL DEFAULT 0`，由 `db.init()` 用 `ALTER TABLE` 补列，不重建表、不丢历史数据。所有旧任务默认 0（迁移后为 0）；旧任务上非空的 `asr_enabled`/`ocr_enabled`/`vision_enabled`/`diarization_enabled` 只表示历史记录，旧非空值不得被当成主动定制，也不得因此把 0 回填为 1。只有显式重新处理成功写入才置 1；没有任何自动推断或启发式迁移。
>
> - **任务行 OCR 不另起局部**：任务行不再提供会写库的独立 OCR 开关；OCR 状态只作为该任务有效设置与执行状态的只读指示。网页不得再通过任务行调用 `POST /api/videos/{vid}/ocr` 形成第二套局部设置；需要改变 OCR 只能走全局处理设置（影响未定制任务）或重新处理（形成局部覆盖）。旧任务行按钮若保留，必须去掉写入口或改为只读，不得静默写 `videos.ocr_enabled`。
>
> - **网页设置迁移**：原本散落在基础设置、画面转写模型区和顶栏导入区的四项处理开关与预设，收敛为设置弹窗内统一的「处理设置」区：五个预设 + 自定义四项开关，显示当前全局值与派生预设；创建任务时不再展开第二套四项复选框，导入按钮只按当前全局设置提交。设置仍写既有 `settings` 键，不新增重复键；旧页面保存过的全局值原样继续生效。字幕转写引擎、AI 总结模型、画面转写模型密钥、主题外观保持原分区与内部标识不变。
>
> - **提示不挤压**：所有说明性文字、字段提示、保存/测试结果都使用非文档流提示（`!` 弹出层、浮层或 toast/状态浮层），不得作为新的块级行插入卡片、顶栏或设置分区而改变高度；提示展开/收起、保存成功/失败、连接测试中/成功/失败都不得挤动相邻控件、撑出横向滚动或裁切输入框。窄栏与长文本仍按既有换行契约处理，错误与状态文案不省略关键内容。
>
> - **插件同步与显式提交**：插件继续加载同一 `extension/presets.js`，打开时从本机服务读取当前全局处理设置并显示对应预设或「自定义」，不维护第二份预设映射或第二套默认值。插件里的选择在用户点击「处理当前视频」前只是草稿；点击后才显式提交——先把所选处理设置保存为本机全局设置，再创建跟随该全局设置的任务，不得自动提交、自动重新处理、后台轮询或静默改全局。已有任务点「按新配置重新处理」时，所选四项作为该任务的局部覆盖提交（`options_customized=1`），不是全局设置。画面语义转写的云端费用确认、40/45 秒超时、配对与深链契约不变；设置读取失败时显示可操作错误并保持按钮禁用，不用旧缓存值静默提交。
>
> - **分秒耗时**：任务行 `.job-stages` 的阶段耗时统一改为「X分Y秒」，不足一分钟为「Y秒」，不再出现纯 `s`（如 `85s`、`12.3s`）。毫秒先向下取整为整秒：`0–59` 秒显示 `Y秒`，`≥60` 秒显示 `X分Y秒`（如 `1分23秒`、`61分5秒`）；原始值 ≤0、字段缺失（未启用）与换算后为 `0秒` 的阶段继续按既有规则不显示，整区为空时隐藏。阶段顺序、术语、ASR 按实际 `backend` 切换、局部内联刷新与不重建任务行均不变；总耗时 chip 的既有小时/分钟规则不在本条改动范围内。
>
> - **明确不做**：不改变 `local`/`doubao`、`asr`/`ocr`/`visual`/`ent`、`vision_enabled`、`src=visual`、SSE 事件名、表名/列名等内部标识；不新增第六个固定预设；不做视频内容自动分类；不把全局设置写进 `config.json` 密钥；不宣称真实插件同步、真实全尺寸 UI 或真实云端已验收。
>
> **第二十三阶段验证边界**：以上只由离线自动化与静态契约覆盖——临时 SQLite 上的迁移、有效选项解析与重处理标记，Node `vm` + DOM 夹具上的五预设派生、任务行只读 OCR、设置保存与提示浮层、分秒格式化，以及 `presets.js`/HTML/CSS/JS 的静态断言。**没有在真实 Chrome/Edge 中加载插件**（第二十三阶段当时；第二十七阶段已补 Edge 158），也没有验证真实插件与本机服务的设置同步、显式提交流程或真实全局设置往返**；**没有在真实浏览器中跑全尺寸/全视口 UI**，提示浮层在窄栏、长文案、浏览器缩放与高 DPI 下是否挤压、遮挡或裁切仍待实机验收；**没有做像素截图判定、真实点击或真实 SSE 联调**。测试数量以最终命令输出为准，本阶段不写死数字。

> **第二十四阶段（服务商与模型选择包）**：本阶段收敛 AI 总结的服务商与模型选择，并加固设置页输入框的浏览器自动填充边界。改动范围限定在「AI 总结模型」设置区、服务商/模型下拉、模型列表代理路由与相应校验，沿用既有内部标识 `provider`/`api_base`/`api_key`/`model`；不新增依赖，不写生产 `data/app.db`。以下行为均已落地并由离线用例覆盖；真实服务商与真实浏览器密码管理器仍未实测。
>
> - **固定 11 个服务商预设**：`app/providers.py` 固定提供 11 个预设，`GET /api/providers` 返回其副本，只含公开路由信息与静态默认模型，不含任何密钥：
>
> | provider | 显示名 | API 地址 | 默认模型 |
> |---|---|---|---|
> | `deepseek` | DeepSeek（默认） | `https://api.deepseek.com/v1` | `deepseek-v4-pro` |
> | `kimi` | Kimi（Moonshot） | `https://api.moonshot.cn/v1` | `kimi-k3.1-pro` |
> | `zhipu` | 智谱 GLM | `https://open.bigmodel.cn/api/paas/v4` | `glm-4.6` |
> | `bailian` | 阿里百炼 | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen3-max` |
> | `siliconflow` | 硅基流动 | `https://api.siliconflow.cn/v1` | `deepseek-ai/DeepSeek-V3` |
> | `minimax` | MiniMax | `https://api.minimax.chat/v1` | `MiniMax-M2` |
> | `volcengine` | 火山方舟 | `https://ark.cn-beijing.volces.com/api/v3` | `doubao-seed-1-6` |
> | `qianfan` | 百度千帆 | `https://qianfan.baidubce.com/v2` | `ernie-4.5-8k-preview` |
> | `stepfun` | 阶跃星辰 | `https://api.stepfun.com/v1` | `step-2-16k` |
> | `spark` | 讯飞星火 | `https://spark-api-open.xf-yun.com/v1` | `generalv3.5` |
> | `openai` | OpenAI 兼容自定义 | `https://api.openai.com/v1` | `gpt-4.1` |
>
> DeepSeek 默认 `deepseek-v4-pro`，Kimi 默认 `kimi-k3.1-pro`。所有预设的 `editable`/`model_editable` 为 true，表中的默认模型只是初始选中值或离线兜底，**不是服务商实时模型清单**，用户可改为任意兼容模型 ID。新安装默认 `provider=deepseek`、`api_base=https://api.deepseek.com/v1`、`model=deepseek-v4-pro`；默认值只在读取缺失键时生效，已有 `settings` 中的保存值不被覆盖或静默改写，只有用户主动保存才落库。
>
> - **切换服务商**：原生 `select` 的 change 只把该预设的 `api_base` 与默认模型带入设置表单草稿，不自动测试连接、不自动保存、不请求模型列表；初始化时保留已保存但不在预设中的 `provider`/`model`/`api_base`，并补进下拉。
>
> - **用户主动获取模型列表**：模型字段为原生 `select`。页面加载、打开设置、切换服务商、保存设置与轮询都不请求模型列表；只有用户点击「获取模型列表」时，前端才 `POST /api/settings/models`，请求体为 `{values:{provider, model, api_base, api_key?}}`，使用**当前草稿**的 `api_base` 与输入框中的密钥。`api_base` 为空才回退已保存值；`api_key` 为空或含掩码 `***` 才回退已保存密钥或环境变量 `DEEPSEEK_API_KEY`。后端只代理一次 OpenAI 兼容的 `GET {api_base}/models`（地址末尾的 `/chat/completions` 会剥离；密钥只放 `Authorization: Bearer`，不进 URL、查询参数或日志）；`api_base` 仍只允许 https 或 `http://127.0.0.1`/`http://localhost`。
>
> - **上限、响应体与超时**：响应 `data[].id` 去重后按 id 排序，最多返回 500 个（超出截断）；读取响应体最多 2 MB（2,097,152 字节），超过即中止并返回中文错误，不解析半截 JSON；单次请求超时 20 秒（`urlopen(timeout=20)`，不是全局截止时间），超时即中止、不重试。非 2xx、超时、断网、非法 JSON、缺少 `data` 数组、响应过大都返回 `{ok:false, error:"..."}` 的中文提示；该路由只返回列表，不写数据库、不改任务或总结状态。
>
> - **下拉、手动添加与错误反馈**：获取成功时全部模型进入下拉，当前 `model` 即使不在返回列表中也保留为可选项；失败 `ok:false` 用 toast 原样显示后端错误，保留原下拉内容与当前模型。自定义/中转站可手动输入模型 ID 加入下拉并作为当前 `model`，空白拒绝、添加后清空输入框、不联网校验。成功、失败与添加提示都只走 toast，不新增状态行、不改变卡片或控件布局。
>
> - **密钥字段身份分离**：AI 总结密钥 `input#setKey` 为 `name="summary_api_key"` + `autocomplete="current-password"`，label 为「AI 总结 API Key」；豆包密钥 `input#setAsrKey` 为 `name="doubao_api_key"` + `autocomplete="current-password"`，label 为「豆包 API Key」。两者 name/label 均不同，且都使用 `autocomplete="current-password"`；画面语义密钥 `#setVisionKey` 未设置 `name`/`autocomplete`，同样与两者独立。既有密钥语义不变：留空不覆盖、掩码回传不覆盖、`__CLEAR__` 清除、不回显明文。**真实浏览器/密码管理器如何自动填充、是否串填未实测**，以上只是 HTML 属性与静态契约。
>
> - **链接与搜索框不触发自动填充**：导入链接框 `#url` 为 `type="url" inputmode="url" name="url" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false" enterkeyhint="go"`；任务搜索 `#taskSearch` 与结果搜索 `#search` 为 `type="search"` + `autocomplete="off"` + 同样的 `autocorrect`/`autocapitalize`/`spellcheck`，且不带 `name`。回车时先 `preventDefault()` 再触发当前列表或搜索，不提交表单、不写入浏览器表单历史。**真实浏览器历史建议与密码管理器下拉未实测**。
>
> - **不自动联网**：除用户显式点击「获取模型列表」「测试连接」「生成总结」外，本阶段不发起上游请求；切换服务商、保存设置、打开设置与页面轮询都不会触发 `/models`、连通性测试或模型探测；没有后台刷新、定时拉取或失败自动重试。
>
> **第二十四阶段验证边界**：上述实现由 `app/providers.py`、`app/main.py`（`GET /api/providers`、`POST /api/settings/models`、`_models_config`、`_read_models_payload`）、`web/index.html` 与 `web/app.js` 承载。离线证据：`tests/test_settings_draft.py` 覆盖 11 个预设、`deepseek-v4-pro`/`kimi-k3.1-pro` 默认、草稿与已保存/环境变量回退、去重排序截断、2 MB 与 20 秒、错误映射、不落库、不记录密钥；`tests/test_security_api.py` 覆盖预设不含密钥材料、非法 `api_base` 不联网不写库、错误响应不回显密钥；`tests/test_web_contracts.py` 与 `tests/test_ui_regressions.py` 覆盖路由与草稿 POST、`select`、手动添加、toast、输入框属性与密钥 name/label；`tests/test_frontend_behavior.py` 在 Node `vm` 中执行生产 `app.js`，覆盖预设来源、切换带出、点击前 0 次请求、成功/失败 toast 与下拉保留、手动添加。**没有向任何真实服务商发起 `GET /models`**，真实模型清单、模型 id 可用性、返回规模与限流均未实调；**没有在真实 Chrome/Edge 或真实密码管理器中验证**自动填充抑制、密钥串填、历史建议、下拉交互与 2 MB/20 秒边界。测试数量见第九节（当时本机 786 项通过，干净副本同由主代理复跑通过）。

> **第二十五阶段（分享特征识别包）验收契约**：分享文本含多个 URL 时，不按平台优先级或域名出现顺序猜测视频。`metadata._share_context_url` 只识别固定分享提示与 URL 的紧邻前后关系：抖音「复制此链接/打开抖音/打开Dou音」、B站「来自哔哩哔哩/来自B站」、YouTube「Watch on YouTube/来自YouTube」等。GitHub 等资料链接在视频分享提示之前出现时不得被误选；提示词位于普通句子内部（如「这是复制此链接教程」）不得误判。没有匹配特征时保留原有单链接/首链接回退，标题与话题清洗规则不变。
>
> 验证边界：只由 `tests/test_metadata_urls.py` 的纯函数用例与原始完整分享文本验证，不联网解析短链，不宣称所有平台的历史分享模板已穷举。

> **第二十六阶段（插件弹窗卡死修复包）**：本阶段只修插件弹窗在连续使用后点击图标像卡死的等待路径，不改服务端接口、不新增依赖、不写生产 `data/app.db`。已确认本机 `GET /api/settings` 约 6ms，不是瓶颈；问题集中在弹窗初始化对 `loadCurrentVideo` 的等待没有上限，失败时也没有可解释的加载态与重试入口。
>
> - **初始化有界**：`loadCurrentVideo` 对 `chrome.tabs.query` 与内容脚本 `GET_VIDEO_INFO` 都设上限，超时即结束该步骤并显示可操作的中文提示，不再无限等待；页面不支持、内容脚本未注入与超时分别落到各自的文案，不把超时伪装成「不支持当前页面」。
>
> - **并行加载**：初始化不再串行等待当前视频与全局设置，两项独立发起、各自记录成功/失败；任一项失败不拖住另一项，也不阻塞弹窗渲染与已可用的控件。
>
> - **显式加载态与重试**：读取中显示明确的加载状态；失败显示可操作错误并提供重试入口，重试只重新发起对应读取，不自动提交任务、不自动重新处理、不改写已保存设置；成功后清除加载态。弹窗不会停留在无说明的无限等待。
>
> - **通道断开快速失败**：弹窗保活端口触发 `onDisconnect` 时，正在等待后台的调用立即以「插件后台未响应」类中文错误结束，不再等满 45 秒；后台侧的 `onDisconnect` 仍只做清理，不抛未处理异常、不影响其他消息响应。
>
> - **仅两类请求幂等重连一次**：`GET_SETTINGS` 与 `SUBMIT_VIDEO` 只在通道级失败（消息端口关闭、Service Worker 重启导致无响应）时重连并重发一次，只重试一次、不循环、不退避。`GET_SETTINGS` 是只读读取；`SUBMIT_VIDEO` 依赖服务端按规范 `source` 的零网络查重，重发命中已有任务返回 `reused`，不产生重复任务。服务端已返回的 HTTP/业务错误不重试，错误原样映射为中文。
>
> - **配对/重处理/设置写入不重试**：`PAIR`、`REPROCESS_VIDEO`、`PUT_SETTINGS` 一律只发一次。配对码一次性消费、重新处理会开启新轮次、设置写入有副作用，自动重放可能重复消费或重复改状态；失败直接显示错误并保持控件可用，由用户显式再操作。
>
> - **40/45 秒语义不变**：40 秒仍是「本机服务响应超时」（Service Worker 单次 fetch 上限），45 秒仍是「插件后台响应超时」（单次弹窗等待后台上限）；本阶段不改其名称、数值与错误文案，新增的初始化上限与一次重连是独立边界，不改变这两条超时的含义。
>
> **第二十六阶段验证边界**：以上只由 `tests/test_extension_behavior.py` 的 Node `vm` + mock `chrome`/`fetch`/`storage` 与 `tests/test_extension.py` 的静态契约覆盖：初始化并行与有界等待、加载态/重试、`onDisconnect` 快速失败、`GET_SETTINGS`/`SUBMIT_VIDEO` 仅一次重连、`PAIR`/`REPROCESS_VIDEO`/`PUT_SETTINGS` 零重试、40/45 秒常量与文案不变。**没有在真实 Chrome/Edge 中注册 MV3 Service Worker、没有真实弹窗渲染、没有触发真实 Service Worker 挂起/重启或端口 `onDisconnect`，也没有实测真实 40/45 秒计时**（第二十六阶段当时；第二十七阶段已补 Edge 158 的真实加载、弹窗、40/45 秒与 worker 断开恢复）。因此本阶段只能说明无界等待与无恢复出口的代码路径已被消除并有离线证据，**不能写成「插件卡死已根治」**；真实连续使用后点击图标的卡死是否消失，仍待实机验收。测试数量以最终命令输出为准，本条不写数字。

> **第二十七阶段（真实浏览器与插件验收包）实测记录**：本阶段只做验收与记录，不改生产代码、不修复新发现的问题、不新增依赖、不调用付费云端、不写生产 `data/app.db`。环境为 Microsoft Edge 158.0.4370.45 与 Kimi Code 内置浏览器；服务使用真实 FastAPI 路由、生产 `web/` 与 `extension/presets.js`，数据库、work 目录、媒体和浏览器配置均在 `tmp/` 隔离。因本机 8000 已有服务，网页服务改在 8010；插件使用临时副本，仅在 `manifest.json`、`popup.js`、`service-worker.js` 中把 `127.0.0.1:8000` 替换为 `127.0.0.1:8010`，其余脚本不变。worker、元数据解析和云端执行被替换为确定性夹具，不启动模型或真实下载。
>
> - **网页实测通过**：`?vid=` 深链、任务选中态唯一与 `aria-current`、三视图切换、画面统一时间轴、按视图搜索、全局设置保存/回读、真实设置页生成配对码、重处理与删除原生对话框/Esc、说话人改名、非当前任务删除均通过。七套主题逐一点击后的 `data-accent`、localStorage 与精确色值一致，深浅模式可切换；1440/1024/882/576/420 五档视口的页面、任务按钮与字幕 pane 均无横向溢出。真实视频播放、字幕高亮、点击 seek 不自动滚动、手动滚动暂停跟随与回到当前通过。SSE 快照后的新段实时到达；人为暂缓 SSE 握手后，时间线与快照之间的段由握手 `resume` 段补齐，后续段也连续到达，未复现丢段缺陷。总结 running 刷新前后使用同一持久化起点，done 显示 12.3 秒；合法实体链接在真实 Edge 新标签打开，非法 `javascript:` 实体保持纯文本（第三十五阶段后改为实体三动作：非法链接只让链接动作退回 Bing 搜索，本条记录当时整块 chip 行为）。
> - **插件实测通过**：真实 MV3 Service Worker、精确 `chrome-extension://` Origin、内容脚本读取当前视频、未配对写请求的「插件未配对」、一次性配对、配对防双击、全局设置同步、画面语义付费确认、创建/复用不重复、最近任务与预设持久化、插件创建控制台深链均通过。真实 `chrome.action.openPopup()` 工具栏弹窗为 360×513 CSS px，`body.scrollWidth=360`，截图未见横向溢出。延迟本机响应时，40 秒超时在 40.094 秒返回可重试状态；暂停 Service Worker JavaScript 后，45 秒弹窗超时在 45.058 秒触发并可恢复；`Target.closeTarget` 强制终止 worker 后，等待中的调用在 419ms 内以通道断开失败，随后可重新读取设置。真实 B站详情页首轮成功读取标题，重复流程使用同 URL 的轻量页面夹具，避免平台渲染不稳定影响契约验收。
> - **确认的未修缺陷**：设置页从隐藏画面语义配置的状态切换到「全量分析」时，四个处理项会勾选，但 `#visionBox` 仍隐藏；反向切换到不含画面语义的预设时，已显示的配置区也不会随预设收起。`applyTaskPreset`/`applyGlobalTaskOptions` 只同步复选框和摘要，`updateVisionBox` 仅绑定 `#taskVision` 的 change，因此预设造成的程序化勾选变化没有同步配置区。直接切换复选框可正常显示/隐藏。该问题在真实内置浏览器复现；第二十八阶段已修复并复测。
> - **验证边界**：本轮没有调用豆包、画面语义、LLM 总结或联网检索，没有运行真实模型、真实 yt-dlp、真实付费任务或真实服务商 `/models`；没有验证 Chrome、屏幕阅读器播报、密码管理器、短链真实重定向、所有窗口尺寸/浏览器缩放/高 DPI、长时间连续使用与真实 Service Worker 自然回收。未配对读设置在拥有主机权限的真实扩展中可用，写请求仍由服务端配对边界拒绝。上述结果不能外推为云端质量验收、全部平台验收或「插件卡死已根治」。临时截图与结果 JSON 位于 `tmp/acceptance_run/`，不作为生产测试套件的一部分。原有 8000 服务在验收期间独立更新过生产任务，本轮不以生产库哈希不变作为结论。

> **第二十八阶段（设置预设同步修复包）**：修复第二十七阶段确认的设置缺陷。`updateTaskOptionSummary` 现在统一调用 `updateVisionBox`，因此 `applyTaskPreset`、`applyGlobalTaskOptions` 与直接切换 `#taskVision` 都按当前勾选状态同步 `#visionBox.hidden`；不再只响应复选框自身的 change。改动仅为 `web/app.js` 的一处调用与 `tests/test_frontend_behavior.py` 的双向行为回归，不改接口、数据结构、样式或其他模块。
>
> 验证：新增 `test_task_preset_changes_update_vision_settings_visibility`，修复前实测失败为「full 下 `visionChecked=true` 但 `visionHidden=true`」，修复后通过；相关前端与 UI 回归 47 项通过。真实内置浏览器按「全量分析（显示）→ 访谈对话（收起）→ 全量分析（重新展开）」复测，画面语义 API 地址、模型和密钥输入项随预设正确出现/隐藏。未调用云端，未写生产 `data/app.db`。全量离线回归当时实测 **787 项通过、0 失败**。

> **第二十九阶段（实体归并与链接可发现性包）**：本阶段处理全量审计中确认的实体/工具双通道、链接白名单与几处高危链路问题；不新增依赖，不调用真实云端，不写生产 `data/app.db`。
>
> - **单一实体源**：LLM 输出不再要求 `tools`；工具是 `type=tool` 的实体。`summaries.tools` 保留为兼容列，但只由实体派生（`type=tool` 的名字，最多 10 条），不再接受独立的工具候选。prompt 同步收紧 ai/tool/term 判定：模型/算法/AI 能力本身→`ai`，可安装/运行/调用的软件、开源项目、框架、SDK、语言运行时、平台→`tool`，被定义/解释/反复讨论的概念→`term`；同一个名字只输出一次，Whisper/FunASR 这类开源项目按 `tool`，不再出现「AI Whisper」。
> - **旧数据读时归并**：`db.get_summary`/`db.get_timeline`/`/api/search?src=ent` 共用一个纯函数 `app/entity_merge.py`：按 NFKC + 去空白/标点 + 小写规范化名称，同名合并（保留最高分、最早 `t`、第一个非空 `url`）；旧 `tools` 里实体没有的名字补成 `type=tool`，被 `tools` 命中却标成 `ai`/`term` 的旧实体读时改回 `tool`。旧页面立即不再重复，不批量重写数据库；下一次 summarize 写入新结构。
> - **term 门槛**：没有上下文/原文证据的泛化名词（模型、函数、程序、工具、平台、数据等）不作为实体；`term` 最多 4 条，总实体仍最多 12 条；先合并同名再截断。`SUMMARY_SCHEMA_VERSION` 提升为 `entity-unified-v3`，旧缓存只在**下一次 summarize** 时重生成，不会被页面加载批量触发（第三十六阶段已升至 `entity-unified-v4`，实体身份改为 `(type, 名称)` 并保留同名多角色）。
> - **链接可发现性**：`safeUrl` 收紧为只接受完整 `http(s)://`，拒绝 `/relative`、`#frag`、`//host` 与伪协议；有链接的 chip 加 `↗`、`aria-label` 与「打开官网（新标签页）」提示，无链接的 chip 加 `▶`、`role="button"`、`tabindex="0"` 与 Enter/Space 跳转；关键实体增加「全部 / 工具」筛选与图例，右侧总结不再渲染独立的「工具清单」区块。`sources` 同样只渲染合法 http(s)，空值不再生成 `href=""`。
> - **SSE 快照补发**：快照仍记录 `seq` 作为断线游标，但只丢弃早于快照的**状态类**事件（`status`/`stage`/`summary`）；`ready`/`speakers`/`extras`/`deleted` 等一次性事件在握手补发时即使 `seq` 更旧也放行，避免断线后播放器永久占位、说话人标签缺失或已删任务残留。
> - **说话人自动命名**：生产 ASR 内存段补 `idx`；`resolve_names` 在段缺 `idx` 时回落到库内带 `idx` 的段计算签名，修复「签名永远不一致、自动姓名永远不生效」。
> - **数据安全与可靠性**：`commit_staging(vid, epoch)` 只丢弃本轮备份，避免旧轮次提交删掉新一轮救命备份；`rebuild_video` 重置 `started_at/finished_at`；`POST /api/parse` 对畸形 URL 返回 400；新增 `X-Frame-Options: DENY` / `frame-ancestors 'none'` / `nosniff`；`Diarizer.run` 持续排空 stderr，避免子进程写满管道阻塞；本地 ASR 回调取消改用 `ASRCancelled`，不再被包装成「字幕转写失败」。
>
> **第二十九阶段验证边界**：以上由离线自动化覆盖——`test_summary.py` 的工具合并/同名去重/term 门槛/旧数据读时归并，`test_frontend_behavior.py` 的工具筛选、无「工具清单」、链接 `↗`/`aria-label`、`/relative` 与 `#frag` 的非法链接回退（当时断言纯文本，第三十五阶段后改为链接动作退回 Bing 搜索）、SSE `ready` 补发，`test_web_contracts.py` 的严格 `safeUrl` 与状态事件豁免，`test_speaker_names.py` 的无 `idx` 内存段命名，`test_reliability.py` 的 `commit_staging` 轮次归属，`test_security_api.py` 的安全响应头与畸形 URL 400。**没有在真实浏览器点击新筛选、没有真实 LLM 返回新分类、没有真实断线重连或真实 v3 缓存重算**；旧数据的读时归并只保证展示与搜索一致，不保证旧分类一定符合新 prompt。第三十五/三十六阶段已把非法链接改为“链接动作退回 Bing 搜索”，对应测试断言同步改为搜索回退，不再断言纯文本 chip。全量离线回归 **821 项通过、0 失败**（本机，`unittest discover -s tests -t .`；当时计数）。

> **第三十阶段（安全与长音频止损补充）**：本阶段继续处理第二十九阶段审计中未修的 P2，不新增依赖，不调用真实云端。
>
> - **封面抓取防 SSRF**：`metadata.download_thumbnail` 只允许 http(s)、默认/80/443 端口、公网主机；手动跟随最多 3 跳重定向，每一跳都重新校验，拒绝回环/私网/链路本地/保留/组播地址与 URL 用户信息；响应必须 `Content-Type: image/*` 且不超过 5MB，随后用 Pillow 校验并重新编码为 JPEG 落到 `work/<vid>/cover.jpg`，不再把远端任意字节直接写盘。
> - **长音频云端直传上限**：无 `audio_public_url` 时，音频超过 20MB 直接抛 `ASRConfigError` 走本地回退，不再把整段 WAV base64 塞进单次请求；错误文案说明可配置公网 URL 或改用本地字幕转写。
> - **短 ASCII 实体证据**：`_in_source` 对 2–3 个字母的名字（AI/API/GPT）要求 evidence 中出现独立词或完全等于名字，避免中文长文里的偶然子串通过。
> - **下载进程树**：`download_generic` 也使用 `kill_tree=True`，暂停/删除/超时时按进程树清理 yt-dlp 拉起的 ffmpeg，减少孤儿进程抢同一工作目录。
> - **共用预设**：网页 `app.js` 优先使用 `/presets.js` 暴露的 `VideoPresets`，仅保留加载失败时的只读 fallback；`custom` 继续作为派生标签，不再维护第二份可编辑映射。
> - **staging 失败回滚字段**：`_prepare_staging` 抛错时除 `status/stage` 外，恢复 transition 已写入的 `force/options_customized/skip_download/asr_backend_override/progress/error`，避免一次失败的重处理把任务永久标成“已自定义”。
> - **联网检索测试补齐**：新增 `tests/test_websearch.py`，用固定 Bing HTML 覆盖标题/URL/摘要解析、去重、`max_total` 上限、网络异常降级与 `format_for_prompt`，不发起真实网络请求。
> - **分离子进程测试补齐**：新增 `tests/test_diarize_cli.py`，用假 `sherpa_onnx` 模块覆盖参数个数、采样率不匹配抛错且不落文件、成功时原子写入 JSON 且不残留 `.tmp`。
> - **抖音抓取入口测试补齐**：新增 `tests/test_douyin_grab.py`，覆盖 CLI/环境变量/默认 cookie 路径与只加载抖音域 cookie；同时把 `load_cookies` 的裸 `open()` 改为 `with`，避免文件句柄泄漏。
>
> **第三十阶段验证边界**：`test_metadata_urls.py` 覆盖私网/回环/非标准端口/伪协议/用户信息拒绝、非图片响应不落盘、图片重编码为 JPEG；`test_asr_dispatch.py` 覆盖超 20MB 音频在提交前被拒绝；`test_summary.py` 覆盖短 ASCII 证据门槛；`test_process_cancellation.py` 覆盖 generic 下载的 `kill_tree`；`test_task_options.py`/`test_frontend_behavior.py` 覆盖网页读取同一份预设与 staging 失败字段回滚；`test_websearch.py` 覆盖 Bing HTML 解析与预算；`test_diarize_cli.py` 覆盖分离子进程参数/采样率/原子写 JSON；`test_douyin_grab.py` 覆盖 cookie 路径与只加载抖音域。**没有发起真实封面下载、真实云端 ASR、真实 yt-dlp 进程树清理，也没有在真实浏览器验证新预设加载**；全量离线回归 **821 项通过、0 失败**。

> **第三十一阶段（可访问性收口包）**：设置面板补 `aria-modal="true"` 与 `aria-labelledby="settingsTitle"`，`setSettingsOpen` 记录打开前焦点并在关闭时还原；Tab 在面板内循环（Shift+Tab 反向），Esc 与点外部关闭时移除监听。任务列表改为 `role="list"`，任务行由 `role="button"` 改为 `role="listitem"`，不再把「重新处理/暂停/原链接/删除」等交互按钮嵌在 button 语义内；整行点击与 Enter/Space 选择保留，行内按钮继续独立可聚焦。`#moduleStatus` 的 `aria-live` 改为动态：只有 `pending/running/终态` 变化时设为 `polite`，OCR 帧数刷新设为 `off`，避免处理中连续数字打断读屏。
>
> **第三十一阶段验证边界**：`test_ui_regressions.py` 断言设置面板的 `aria-modal`/`aria-labelledby`、焦点陷阱函数与 `settingsReturnFocus`，以及任务列表/任务行的角色；`test_frontend_behavior.py` 的 OCR 帧进度场景断言首次/状态切换为 `polite`、纯数字刷新为 `off`。**没有在真实浏览器用键盘逐次 Tab、Shift+Tab、Esc 或屏幕阅读器验收焦点循环、播报与 `aria-live` 行为**。全量离线回归仍为 **821 项通过、0 失败**。

> **第三十二阶段（前端状态健壮性包）**：跨任务搜索结果改为 `pendingSeek` + `consumePendingSeek`：目标任务的播放器 `loadedmetadata` 或 SSE `ready` 到达后才跳转，删掉固定 300ms 猜测，避免跳错任务或静默失败。原生重处理/删除对话框在 `close` 事件统一清空 `reprocessId`/`deleteTarget` 并恢复按钮，Esc 关闭不再留下旧目标。顶层 `localStorage` 访问收敛到 `store.get`/`store.set`，禁用存储或配额异常不再中断整个 `app.js` 初始化。
>
> **第三十二阶段验证边界**：`test_ui_regressions.py` 断言不再使用固定 300ms、存在 `pendingSeek`/`consumePendingSeek`；**没有在真实浏览器验证跨任务跳转时序、Esc 关闭对话框或禁用 localStorage 的初始化行为**；全量离线回归 **821 项通过、0 失败**。

> **第三十三阶段（设置与检索入口收尾）**：设置页「获取模型列表 / 测试画面语义 / 测试云端字幕 / 测试 AI 连接」统一走 `withDisabled`，请求在途禁用按钮，连点只发一次，避免重复请求上游或重复计费。链接预览增加 `previewCache`：同一原始输入只调用一次 `/api/parse`，失焦分支不再改写用户已整理的输入。结果 tab 补 `id`、`aria-controls="pane"`，`#pane` 设为 `role="tabpanel"` 并在切换时更新 `aria-labelledby`，与 tab 建立可访问性关联；说话人 tab 补 `aria-controls`、roving `tabindex` 与左右方向键；`一键启动.bat` 的依赖检查补上 `where curl`。
>
> **第三十三阶段验证边界**：`test_ui_regressions.py` 断言四个设置测试按钮都使用 `withDisabled`、结果 tab 与 `#pane` 的 `aria-controls`/`aria-labelledby` 关联、说话人 tab 的 roving `tabindex` 与左右方向键；`test_reliability.py` 断言启动脚本检查 `ffmpeg`/`ffprobe`/`curl`；`test_web_contracts.py` 的模型列表点击契约同步到新包装。**另在 Edge headless 中对真实 8000 服务做只读冒烟**：三 tab 切换时 `#pane` 的 `aria-labelledby` 正确变化；设置面板 `aria-modal=true`，打开焦点落在 `#setProvider`，连续 Tab 保持在面板内，Esc 关闭后焦点回到 `#settingsBtn`；选中「Windows实用软件推荐」后关键实体显示「全部 11 / 工具 10」、11 个 chip，每个实体带链接/搜索/播放三个矢量动作，无重复工具清单，控制台无错误。**仍未验证按钮连点、预览缓存、屏幕阅读器播报、真实任务变更或云端调用**；全量离线回归 **821 项通过、0 失败**。

> **第三十四阶段（实体图标矢量化）**：`entityChip` 的链接/跳转提示从文本字符 `↗`/`▶` 改为内联 SVG sprite：新增 `#i-external`（外链框+右上箭头）与 `#i-seek`（描边播放三角），两者统一 24 viewBox、12×12 显示、2px 描边与圆角端点，图例同步使用同一对图标；不再依赖字体字形与 `font-size`，避免不同字体/缩放下大小和观感漂移。
>
> **第三十四阶段验证边界**：`test_frontend_behavior.py` 断言 `.ent-ext`/`.ent-seek` 必须是 `<svg>` 且 `use href` 分别指向 `#i-external`/`#i-seek`；Edge headless 对真实 8000 服务测量前 5 个实体图标均为 12×12，控制台无 error。**没有做像素级图标对比、Chrome 或屏幕阅读器验收**；全量离线回归 **821 项通过、0 失败**。

> **第三十五阶段（实体三动作）**：每个实体 chip 固定附三个矢量动作：① 链接：有合法 `http(s)` 官网 `url` 时打开该链接，没有有效链接或只有伪协议/相对路径时退回搜索；② 搜索：始终用实体名发起搜索并新标签打开；③ 播放：按钮携带实体 `t`，点击 seek 到对应时间点。实体 chip 改为容器，整块不再绑定 seek；三个动作各自 16px 点击区、12px 图标，键盘/读屏可分别聚焦。
>
> **搜索实现边界**：网页 JS 无法读取浏览器设置的默认搜索引擎，因此搜索动作固定使用 Bing（`https://www.bing.com/search?q=`），tooltip 明确写「用 Bing 搜索」。官网链接存在但已失效时，链接图标仍按存储的 `url` 打开；用户可用第二个搜索图标自行找社区页面。
>
> **第三十五阶段验证边界**：Node 行为夹具断言每个实体都有 3 个动作、合法 url 打开官网、无有效 url 的链接动作退回 Bing、搜索动作为 Bing、播放按钮携带 `t`；真实 Edge 对 8000 服务选中任务后测量 11 个实体均有 11 个链接/搜索/播放动作，前三个图标均 12×12，控制台无 error。**没有验证浏览器默认搜索引擎（无法读取）、链接失效后的社区结果质量、Chrome 或屏幕阅读器**；全量离线回归 **821 项通过、0 失败**。

> **第三十六阶段（全项目可靠性修复）**：本阶段收口媒体、状态机、设置、实体、网页、插件、OCR 与安全中的可靠性缺口，不新增依赖、不执行 Git 写操作、不调用真实云端或 Platform、不写生产 `data/app.db`。以下契约均由离线自动化覆盖，**不代表真实云端、真实平台、真实浏览器或真实 Edge MV3 生命周期已验收**。
>
> - **实体身份改为 `(type, name)` 多角色**：`entity_merge` 的去重键从“规范化名称”改为 `(type, 规范化名称)`，同名不同角色（如公司 DeepSeek 与模型 DeepSeek）各保留一条，不再按固定类型优先级只留一个具体类型；同一键内仍保留最高 `score`、最早 `t`、第一个非空 `url` 并合并 `context/evidence`。生成端遇到旧模型仍输出 `tools` 时，保留已有 `ai`/`term` 角色，只在缺少 `tool` 角色时补一条，并继承同名实体的证据、时间、分数与链接；旧数据的 `tools` 读时归并仍在，已有显式 `tool` 角色时不再把 `ai`/`term` 改写成 `tool`。
> - **旧 tools 读时归并与证据回填**：`db.get_timeline`、`db.get_summary` 与 `src=ent` 搜索共用同一套文本通道定位；旧 `tools` 里实体没有的名字补成 `tool`，并能从字幕/画面文字/画面语义三个通道中找到**真正最早**的出现时间点与原文短句（终审补：不再按通道顺序取第一个命中），不再固定落在 `t=0`、证据为空。
> - **`entity-unified-v4`**：`SUMMARY_SCHEMA_VERSION` 从 `entity-unified-v3` 提升为 `entity-unified-v4`；旧缓存只在**下一次用户/流水线实际发起 summarize** 时因 `input_digest` 不符而重算，页面加载不会批量触发付费重生成。prompt 同步改为“同一名称在同一类型下只输出一次；同名不同角色按角色分别输出”。
> - **SSE `stream_id` 与 `after` 重放**：`events.STREAM_ID` 为进程级标识，随快照 `snapshot.stream_id` 下发；`GET /events` 的 `after` 为负、`after > 当前 seq`，或显式 `stream_id` 不匹配时，从 0 重放本进程缓冲。前端 `openStream` 带上次 `stream_id`；快照 `stream_id` 变化时先清零 `lastSeq`，快照 `seq` 直接成为新游标（不再 `Math.max`），避免服务重启后 `ready/extras` 等一次性事件被旧游标吞掉。
> - **设置原子校验**：`PUT /api/settings`、全局四项保存与任务行 OCR 开关共用 `_SETTINGS_LOCK`，把“读取当前全局→合并本次字段→校验最终组合→写入”串行化；按合并后的最终组合拒绝“字幕/画面通道全关”和“关字幕转写却开分离”，非法组合不产生部分写入。只有请求触及四项/预设时才校验，历史库中的非法组合不会阻塞用户清除密钥或修改模型。`POST /api/videos/{vid}/ocr` 改全局值时同样持锁，不能把最后一个启用通道关掉。
> - **凭据草稿三态**：`/api/settings/test`、`test-asr`、`test-vision` 与 `/api/settings/models` 统一按“空串/`***`=沿用已保存值，`__CLEAR__`=已清除、不回退已保存密钥（只允许环境变量兜底）”处理；设置页 `summaryDraft()` 会把输入框里的当前 `api_key` 一起提交，测试连接与获取模型不再漏掉用户刚输入的草稿密钥；云端字幕转写测试与真实执行共用 `asr_backends` 的环境变量注入，避免“测试通过、执行无 Key”。
> - **抖音目标绑定**：`douyin_grab` 在首页预热结束后才武装捕获并清空首页命中；每个命中记录 `page_url`/`page_video_id`，等待结束条件是目标作品命中或目标页播放器有有效 `src`；输入作品、记录作品与最终落地作品不一致时写 `error` 并以退出码 2 失败，不改绑其他作品；`target_media_urls` 只返回目标作品的流，无页面归属的旧记录不信任。
> - **抖音严格选流**：`pipeline.download_douyin` 只消费目标流；优先使用播放器 `src`，多个视频候选只在“与音频时长相符”或“唯一自带音轨的完整候选”时收窄，仍不唯一则直接失败；视频流自带音频时不拼接；单条视频流没有任何独立音频候选时按静音作品返回视频本身；音频必须与视频时长一致，缺失也不拼接；`curl` 非零或小于 10KB 的分片丢弃，不把截断文件当成品；`douyin_grab` 改为下载路径内延迟导入，缺少该文件时其他平台仍能启动。
> - **暂停/恢复收口**：`_abandon_modules_on_yield` 在流水线任意检查点让出时把仍在 `pending/running` 的 OCR/画面语义落 `cancelled`；共享抽帧的 `_Cancelled` 不再被当成抽帧失败降级；OCR/画面语义/分离返回取消时设置 `round_cancelled`，即使快速 resume 已清掉暂停标志，本轮也抛 `_Paused` 让出，不把空结果落 `done`；`db.update` 的 `done` 写入在数据库仍为 `paused` 时用 `CASE` 保留 `stage/progress/finished_at`；worker 失败收尾在任务已 `done` 或本轮已完整时直接返回；`rebuild_video` 一并重置 `vision_status/vision_error`；`rollback_staging` 把恢复出的 running 总结收口为 done+error 或 failed；运行期间用户改名优先于运行前快照；`force` 重建删除上一轮音频，复用音频要求不早于当前视频。
> - **OCR 连续性与计数**：相邻同文合并只允许连续采样位置，空帧、识别失败、低置信过滤后的空位置会打断块，避免把中间静默/失败帧两侧的文字误并成一段；取消时 `frames_done` 返回取消前真实完成的位置数（不再固定 0），`frames_total/frames_reused` 口径不变。
> - **插件配对与付费确认文案**：未配对/配对失效（HTTP 401/403 或对应中文错误）时自动展开「插件配对」，显示「请在下方输入新配对码并点击“配对”」并在重新配对前保持提交/重处理禁用；配对成功清除状态，错误码保持展开；Service Worker 把 HTTP 状态码随错误回传，弹窗不再把它降级成断网。画面语义付费确认文案补充「本次处理方式将保存为全局默认设置」，HTML 与弹窗 JS 一致；通道级重连丢失首次成功时，若 `reused` 任务处于运行态，提示「已提交任务 …，可关闭插件，本机继续处理」，已结束任务仍保留重新处理入口。
> - **深链**：`?vid=` 不再依赖最新 100 条任务列表判断存在性，而是直接按 id 请求 timeline；timeline 404 时清空 `current`、`.active`/`aria-current`、旧视图与总结占位，并提示「未找到链接中的任务，可能已删除」；列表先渲染或后渲染两种竞态都不会留下幽灵选中。
> - **历史 B 站查重**：`metadata.bilibili_identity()` 只从视频路径或 `bvid/avid/aid` 参数取身份，搜索页不当作视频，保留参数只有 `p`/`t`，空值丢弃，分P 归一；新建查重在规范 `source` 未命中时，扫描 `platform='bilibili'` 行并按 `(BV/av 号, 分P)` 精确复用旧版 source（旧版可能带 `id/v/list/avid` 等参数），不做 LIKE 模糊匹配、不改写已有行或唯一索引；插件 `sites.js` 同步该规则。
> - **MIME 与同源重定向**：`/stream` 按真实扩展名返回 `Content-Type`（视频/音频分别映射，未知为 `application/octet-stream`），mkv/flac 不再冒充 `video/mp4`。模型列表与 AI 总结调用改为手动逐跳跟随 3xx（最多 3 跳），每一跳重新校验 scheme/host/port；跨主机或 HTTPS→HTTP 降级拒绝并返回中文错误，`Authorization` 只在同源跳转内保留（301/302/303 转 GET 时丢弃旧 body 头）；`__CLEAR__` 草稿不会回退已保存密钥。
> - **其他可靠性修正**：云端 ASR 查询把 HTTP 状态码收敛为 `ASRHTTPError`，401/403 等永久 4xx 立即失败回退，只有 408/425/429/5xx 与无状态码网络错误重试；Bing 检索保留“标题/URL 有效但缺摘要”的结果，单次查询超时按剩余软预算收窄；`run()` 在 checkpoint 抛非取消异常时也收尾子进程，`taskkill` 非零退出退回 terminate/kill；实体三动作的 aria-label 只转义一次；说话人 tab 与实体筛选重绘后恢复焦点，Esc 只收起真正展开的提示且不丢焦点。
>
> **第三十六阶段最终复审补记**：首轮实现后复审又修了以下 7 处代码（同源 302 请求头、抖音时长/静音/多候选、配对竞态、终态低频探活、完整 timeline 恢复、旧 tools 最早证据、B 站搜索页一致），并同步修正联网检索软预算的文档表述；仍只改代码与测试，只由离线自动化覆盖，**没有做任何真实云端、真实平台或真实浏览器验收**。
>
> - **同源 302 请求头**：模型列表与 AI 总结的重定向在 301/302/303 把 POST 改为 GET 时，重建请求会丢弃 `Host` 与旧 body 的 `Content-Type`/`Content-Length`/`Transfer-Encoding`，避免对端等待一个永远不会发送的 body；同源跳转继续携带 `Authorization`，跨主机/协议降级仍拒绝。除 mock 外，另用本机回环 HTTP 服务实际返回 302，验证 GET 不再带 `Content-Length`。
> - **抖音时长、静音与多候选**：同源容差收紧为 0.25s 与 2% 中的较小值，15s 与 13s 这类差距不再判为同源；只有一条视频流且没有任何独立音频候选时按静音作品返回该视频；多条音频都落在容差内时取与视频时长差最小的一条；多个视频候选优先由播放器 `src` 锁定，否则只用“与音频时长匹配”或“唯一自带音轨的完整候选”两种可验证证据收窄。
> - **配对竞态**：弹窗设置读取增加代次 `settingsGeneration`，配对成功后强制发起新一轮读取；初始化时在途的旧 `GET_SETTINGS` 无论成功还是 403 失败，都不能回写配对成功后的设置、配对区状态或按钮可用性。
> - **终态低频探活**：选中任务处于 `done/failed/interrupted` 终态且没有实时流时，保留 12 秒低频列表探活（列表本身已有 2 秒轮询时不叠加），使其他标签页开启的新轮次仍能被发现；检测到运行态后恢复 2 秒轮询，若阶段表明新轮次则清空旧结果、用完整 timeline 恢复后重连实时流，低频探活随即停止。
> - **完整 timeline 恢复**：跨标签页发现新一轮（继续/重试/重新处理）后，先用 `GET /api/videos/{id}/timeline` 恢复完整时间线（含超过 1000 段），再从事务时间线末尾 `lastIdx+1` 重连实时流；不再依赖 `/events?since=0` 的 `segments_since` 1000 条补发上限，恢复期间不重复开流。
> - **旧 tools 最早证据**：旧 `tools` 补出的实体在字幕、画面文字与画面语义三个通道中全部查找，取真正最早的 `start` 及其原文短句，而不是按通道顺序取第一个命中。
> - **B 站搜索页一致**：B 站搜索页（`search.bilibili.com`、`/search*`）在 Python `metadata` 与插件 `sites.js` 两侧都返回空，不再把搜索页 URL 里的 `bvid/avid` 参数当成视频；保留参数只有 `p`/`t`，空值丢弃，分P 归一。
> - **联网检索软预算**：15s 明确为软预算而非硬墙钟——单次 socket 超时按剩余预算收窄，预算耗尽不再发起新查询；DNS/连接/TLS/分次读取仍可能让总墙钟超出，文档不再把它写成固定上限。
>
> **第三十六阶段验证边界**：以上行为（含最终复审补记）只由离线自动化覆盖——临时 SQLite、mock LLM/检索/`urlopen`/ASR 引擎、合成帧与媒体文件、Node `vm` + 最小 DOM 夹具、`extension/service-worker.js`/`popup.js` 的 mock `chrome`/`fetch`/`storage`，以及静态 HTML/CSS/JS 契约；同源 302 另用本机回环 HTTP 服务实测，**不是真实上游**。**没有调用真实豆包/画面语义/LLM/服务商 `/models`，没有运行真实 yt-dlp/ffmpeg/Edge 抓取，没有加载真实抖音页面，没有在真实 Chrome/Edge 或真实浏览器中验证深链、多标签 SSE、焦点与像素，也没有做真实磁盘故障、进程强杀或跨进程设置竞争测试。** 全量离线回归实测 `Ran 1002 tests in 130.211s`，**1002 项通过、0 失败**；生产 `data/app.db` 未被写入。

> **第三十七阶段（外部审计修复收尾）**：本阶段对两份外部审计中剩余的 P1/P2 问题做收尾，只改代码、测试与文档，不新增依赖、不执行 Git 写操作、不调用真实云端/平台、不写生产 `data/app.db`。以下契约均由离线自动化覆盖，**不代表真实云端、真实平台或真实浏览器已验收**。
>
> - **搜索 LIKE 字面匹配**：`GET /api/search` 先把查询词里的 `\`、`%`、`_` 转义，再以 `LIKE ? ESCAPE '\'` 查询字幕转写、画面文字、画面语义（含 `verbatim`）与 `all` 范围；`%`、`_`、反斜杠都按普通字符匹配，`q=%` 不再命中全表，`snake_case` 也不会命中 `snakeXcase`。实体范围仍在 Python 侧按小写子串匹配，不受 SQL 通配符影响。
> - **封面占位 SVG 转义**：`/cover` 的占位 SVG 先把平台名经 `html.escape` 处理再拼接，异常 `platform`（如 `<script>`）只作为文本显示，不破坏 SVG/XML，也不产生可执行标签。
> - **封面 24h 负缓存**：封面抓取失败时写 `videos.cover_failed_at`，之后 24 小时内 `/cover` 不再调用 `download_thumbnail`，直接返回占位图；超过 24 小时允许重试；成功保存封面时清空该标记。`db.init()` 用 `ALTER TABLE` 补 `cover_failed_at`，不重建表，也不改变任务状态。
> - **共享同源重定向 `app/http_redirect.py`**：原先分散在模型列表与 AI 总结里的手动逐跳重定向收敛为单一模块（`url_origin`/`next_redirect_request`/`open_same_origin`），统一“最多 3 跳、只允许同 scheme/host/port、301/302/303 转 GET 时丢弃 body 头”的规则。`main`（模型列表）、`llm_summary`（总结调用）、`vision_understanding`（画面语义）与 `asr_backends`（豆包 ASR）全部改走该模块；`Authorization`/`X-Api-Key` 只在同源跳转内保留，跨主机、跨端口或 HTTPS→HTTP 降级抛 `RedirectRefused`，由各调用方转成既有中文错误。旧模块内私有名称保留为别名，既有调用与测试不被迫改名。
> - **SSE `asyncio.Queue` 异步订阅**：`events.subscribe_async()` 返回 `asyncio.Queue`，`publish` 可从任意线程经 `loop.call_soon_threadsafe` 投递，队列满时丢最旧保最新；`GET /events` 不再用 `to_thread` 轮询阻塞队列，只 `await asyncio.wait_for(q.get(), 1.0)`，超时发送 `: ping`。同步 `subscribe()`/`unsubscribe()` 保留旧接口；连接结束在 `finally` 退订，事件循环已关闭时投递失败不影响发布方。
> - **总结锁 `forget_lock`**：`llm_summary.forget_lock(vid)` 从进程内锁表移除该视频的总结锁；删除任务时在 `control.forget`/`events.forget` 之后调用，避免锁表随删除任务无限增长。无锁时幂等，在途总结继续持有原锁直到释放。
> - **Pillow 弃用清理**：品牌图标像素契约测试从已弃用的 `Image.getdata()` 改为 `Image.get_flattened_data()`，在锁定的 Pillow 13 下不再走弃用路径；白色/蓝色像素占比的断言口径不变。
>
> **第三十七阶段验证边界**：以上只由离线自动化覆盖——临时 SQLite、mock `urlopen`/LLM/检索/ASR 引擎、Node `vm` + DOM 夹具、静态 HTML/CSS/JS 契约，以及本机回环 HTTP 服务（同源/跨源重定向只连 `127.0.0.1`，**不是真实上游**）。**没有调用真实豆包/画面语义/LLM/服务商 `/models`，没有运行真实 yt-dlp/ffmpeg/Edge 或平台抓取，没有在真实浏览器验证 SSE 断开/重连、慢消费者或封面重试，也没有做真实 Pillow 版本差异以外的渲染验收。** 全量离线回归实测 `Ran 1024 tests in 136.471s`，**1024 项通过、0 失败**；生产 `data/app.db` 未被写入。
