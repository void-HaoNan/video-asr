# 清理审计、总体评估与优化路线决策

> ⚠️ **方案已更新（2026-11-27）**：用户实测 T1 后发现「说话人转写时播放卡顿」与「交互逻辑不清晰」，审计确认卡顿为说话人分离独占 GIL 导致的服务冻结（46s/6min 视频）。新增插入步骤 3/4/5，T2 并入步骤 5，完整渐进式工作流后排。**以 `step31_卡顿根治与交互重构_方案审计与决策.md` 为最新执行依据**；本文件的步骤 2（T1）已完成且不受影响。

审计日期：2026-11-27
性质：项目现状清理 + 未解决问题决策 + 可执行步骤规划
依据：step16–step29 全部文档 + 全项目代码/文件/配置实测审计

---

## 第一部分：过时方案梳理（文档层面）

### 1. 整篇作废

| 文档 | 作废依据 | 处置 |
|---|---|---|
| **step18 账号系统产品化决策与规划（全篇）** | 用户已明确"保留单机工具形态，不升级为多租户服务"（step19 前提、step22 §六、step26 延后项）。其六阶段路线、基线快照/轮询/补跑存量、托管凭证安全分析、第三方 Tikhub 评估、B站 MVP 时间表均无承载对象 | 首页加"已否决，仅存档"横幅；正文不再作为决策依据。唯一保留：`source` 无 UNIQUE 这一事实（已转入 T1） |

### 2. 需删除或标注作废的条目

| 位置 | 过时内容 | 取代它的结论 | 处置 |
|---|---|---|---|
| step17 阶段4 L118 | 多用户体系与权限隔离 | 账号系统否决 | 删除 |
| step17 决策表 L128 | "多用户鉴权体系（除非暴露局域网）" | 单机定位，不触发 | 删除 |
| step17 阶段3 L104–111 | config.prod、prod 必开鉴权、IP 白名单、CORS 收紧 | 插件要求放开 `chrome-extension://`，方向相反；公网部署明确延后 | 整段标注"不启用" |
| step21 §二 L30 | "ASR 转写（本地/豆包）✅ 已实现" | step23 指出当时设置面板无法控制；step28 才真正落地 | 加注"step28 后成立" |
| step22 §6.2 L168、§5.2 L148 | "账号系统/收藏夹同步一旦启动"作为重设计触发信号 | 前提永久消失 | 删除该触发分支 |
| step22 §7.1 L197 | "平台注册表是唯一需要设计的新东西" | step27 `ocr_provider`、step28 `asr_config.py` 均为新抽象层 | 加注修正 |
| step16 §四、step21 §二、step22 §4.1 | "总结已完整/已验收"（单条 DSH 视频 90 分） | step25 证明单样本不成立；step23 发现 `segs[:600]`/`28000` 硬截断 | 加注"短样本成立，长视频不成立" |

### 3. 跨文档冲突（需统一口径）

| 冲突 | 出处 | 决策口径 |
|---|---|---|
| 插件回跳参数 `?id=` 还是 `?url=` | step19/20 用 `?id=`，step22 用 `?url=` | **统一为 `?id=` + `?platform=`**（step20 契约），`?url=` 仅用于直接导入 |
| 去重键 `source` 还是 `platform_key` | step18/19 主张 `platform_key`，step22/26 主张 `source` | **以 T1 的 `source` 唯一索引为准**；`platform_key` 列为后续可选 |
| "新增平台零改动" 与 MV3 静态 `matches` | step20/22 | 修正为"注册表加一条 + manifest 同步加域名" |
| step20 §3.3 前后文字完全相同 | 复制错误 | 改为"现状：硬编码 → 改为：`/api/platforms` 的 hint 动态拼接" |
| step21 "3 个 P1" vs 实际 6 条 | 计数错误 | 改为"本期 5 项" |
| step29 L197 "分层总结已落地" | 笔误（step26 明确未实现） | 以 step26 为准，修正为"分层总结未实现" |

### 4. 待办追踪缺口（重要）

step26 的 T1–T21 未收录以下项，若只按 T 清单执行会永久遗漏：

- README、CI、版本号/CHANGELOG（step17 阶段3）
- CORS、`/api/platforms` 注册表（T18 前置，未单列）
- V05 总结卡死（SSE 300s < LLM 360s）
- V09 API Key 明文降级、V13 删除无法中断、V18 分页、V19 说话人回填

---

## 第二部分：残留物清理清单与"不影响功能"确认

### 1. 不影响功能的判据（实测核实）

判定一个文件可清理，必须**不在以下五条生产链上**。已用 Grep 逐项核实：

1. **静态 import 链**：`app/main.py` → `{control,db,events,pipeline,worker,llm_summary,metadata,websearch,asr_config}`；`app/pipeline.py` → `{control,db,events,metadata,asr_config,asr_backends,ocr_frames}`；`asr_config.py`→`db`；`db.py`→`secretbox`。链外根模块零 import。
2. **子进程调用链**：全项目仅 `pipeline.py:111` 执行 `douyin_grab.py`，其余为 ffmpeg/yt-dlp 外部二进制。
3. **无动态导入**：`importlib/__import__/runpy/exec(` 在全部 py 中 0 命中 → 不存在"看起来没用其实被动态加载"的风险。
4. **配置读取链**：config.json 27 个末级键逐键 Grep，仅 6 个无读取方（见下）。
5. **前端调用链**：`index.html` 实际请求 9 个接口；`/api/search`、`/api/search/web` 前端零调用。

**核心事实**：根目录 9 个脚本里只有 4 个在生产链上（run_server.py、asr_backends.py、ocr_frames.py、douyin_grab.py）。

### 2. 清理清单

#### A. 可安全删除（无引用，纯残留）

| 路径 | 体积 | 依据 | 风险 |
|---|---|---|---|
| `tmp/` 全部内容（保留空目录） | 125M | 44 张 UI 迭代截图、调试 HTML、`app.js` 快照、压测脚本、`verify/set2/` 95M 测试视频，均无 import/调用 | **注意**：`pipeline.py:107`/`douyin_grab.py:22` 硬编码写 `tmp/media_urls.json`，目录本身必须保留 |
| `work/` 26 个孤立目录 | 546M | DB `videos` 仅 1 行，`workdir=work/873084583d2b`；其余 26 个（含 demo 51M、b622df9b74a9 230M）无 DB/代码引用 | 保留 `873084583d2b` |
| `output/` | 6.1M | 仅被两个废弃脚本当作默认输出目录 | 无 |
| `logs/`（空） | 0 | 全项目 0 处引用，代码从不写文件日志 | 无 |
| `font.ttc` | 19M | 全项目 0 处引用，OCR 用 rapidocr 自带模型 | 无 |
| `web_preview*.png`、`t1.txt`、`t2.txt`、`test_ocr.mp4` | 270K | 0 处引用 | 无 |
| `cookies/douyin.cookies.txt` | 8K | `douyin_grab.py:19` 读的是桌面 JSON，不是这里 | 无 |
| `__pycache__/`（根 + app） | 28K | 编译产物，自动重建 | 无 |
| `models/.agent_harnesses.json` | 9K | 第三方 Agent 工具清单，误放入模型目录 | 无 |

#### B. 建议归档（有复用价值，移入 `archive/` 而非删除）

| 路径 | 依据 | 归档价值 |
|---|---|---|
| `video_pipeline.py`（375行） | 仅自身 docstring；能力被 `app/pipeline.py` 完全覆盖，step17:58 已判定重叠 | 同名函数易误改，移走可降低认知负担 |
| `transcribe.py`（169行） | 0 import；能力被 `asr_backends.transcribe_local` 覆盖 | 保留 `_setup_cuda_dlls` 参考 |
| `extract_audio.py`（73行） | 0 import；`pipeline.py:164` 有同功能实现 | 同名易误改 |
| `eval_cer.py`（97行） | 0 调用，但 CER 评测方法可复用 | 将来并入 `tools/` |
| `cookies_json_to_netscape.py`（103行） | 0 引用，产物也无人用 | 低频工具 |
| `ref/zh_sample.txt` | 仅 eval_cer 示例 | 随 eval_cer 归档 |
| `tmp/verify/*.py` + 文本证据 | step24/25 复核材料 | 压缩为 `docs/evidence/step24-25.zip` |

#### C. 保留但标注废弃（不能删，需防误用）

| 项 | 依据 | 处置 |
|---|---|---|
| `download.max_height`、`ocr.keep_frames`、`paths.output` | config.json 中 0 处读取 | 从 config 删除或标注"未实现" |
| `paths.workdir` | 仅废弃脚本读；生产硬编码 `BASE/work/{vid}` | 标注"仅 legacy CLI 使用" |
| `config.example.json` | 无代码读取，且**缺 diarization 块** → 新机器照此配置会静默关闭说话人分离 | 补齐 diarization、同步生产键 |
| `db.save_segments()`、`events.subscriber_count()`、`control.is_paused()` | 各 0 次调用 | 标 `# deprecated` |
| `ocr_frames.save()` | 仅废弃脚本调用 | 保留并注明 legacy |
| `/api/search`、`/api/search/web` | 前端零调用 | **不删**（T3 搜索框接线要用 `/api/search`） |
| `index.html:919` 搜索框空处理器 | `()=>{}` 空回调 | 属待修缺陷，不是残留 |
| `max_search`、`asr_terms_mode` 设置项 | 无业务消费 | 接上实现或从面板移除 |
| `requirements.lock.txt` | **被 bat 实际使用但缺 11 个核心包**（fastapi/uvicorn/pydantic/playwright/sherpa-onnx/rapidocr/opencv/pillow/yt-dlp…） | **不要删，必须补齐** |
| `douyin_grab.py:19` 硬编码桌面 cookie 路径 | 换机即失效，属隐私残留 | 改为从 config 读路径 |
| `pipeline.py:401` 读 `summary.auto` | 两份 config 都没有 `summary` 块 | 补进 config 或删分支 |

#### D. 仍在用不可动

`run_server.py`、`app/*.py`（11 个模块）、`asr_backends.py`、`ocr_frames.py`、`douyin_grab.py`、`web/index.html`、`config.json`、`terms.example.txt`、`models/`（3.0G，含 2.9G whisper + 33M diarization）、`browser_profile/`（126M 登录态）、`data/app.db*`、**非空的 `tmp/` 目录本身**、`work/873084583d2b/`（89M，播放器/封面依赖）、`.venv/`、`一键启动.bat`、`.lnk`。

> 数据库确认：`data/app.db` 是唯一活跃库（1 任务 / 269 段转写 / 101 OCR / 34 实体 / 3 总结 / 11 设置）；无第二业务库。`app.db-shm/-wal` 是 SQLite 伴生文件，**服务运行中不可删**。

### 3. 确认结论

**上述 A/B/C 类清理均不影响现有功能**，因为：所有被清理项均不出现在第 1 节的五条生产链上；活跃的 `app.db`、`work/873084583d2b`、`models/`、`.venv/`、`tmp/` 目录本体全部保留；`一键启动.bat`/快捷方式入口未动。唯一需要警惕的是 `tmp/` 目录**只能清空内容、不能删目录**，以及 `requirements.lock.txt` 补齐前不可重建 `.venv`。

---

## 第三部分：总体评估与明确决策

### 1. 现状评估

| 维度 | 状态 | 判断 |
|---|---|---|
| 功能可用性 | 服务在跑，1 个任务 done，ASR 双后端已验收（step28） | 核心链路可用 |
| 数据正确性 | T1 重复提交已实测复现、T2 重试清空结果未修 | **有数据丢失/成本翻倍风险，最高优先** |
| 总结完整性 | `segs[:600]`/`28000` 硬截断未修 | "总结不全面"最大根因，用户核心诉求未满足 |
| 残留物 | 约 700M 可清理 + 5 个旧脚本混在根目录 | 误改风险 + 磁盘浪费 |
| 安全网 | **非 git 仓库** | 任何改动都无回滚能力，必须先建 |
| 工程基线 | lock 文件缺 11 核心包；0 日志、0 测试 | 换机即失效，排障困难 |

### 2. 明确决策（五条）

1. **清理策略：先建安全网，再分批清理，删除前先归档。** 采用 git + 移动而非直接 rm，保证每步可回滚。
2. **优先级重排：数据正确性 > 总结完整性 > 用户可见修复 > 工程化 > 插件。** 接受 step26 主线，但把"清理残留"作为第 0 阶段插入。
3. **技术路线确认（承接 step29）：坚持 ASR + VLM 模块化，画面纠错作为可选增强层，不做端到端全模态。** 分层总结（T4）是画面纠错（T19）的前置，必须先做。
4. **不做的事（明确否决）：** 账号系统/多租户、收藏夹同步、公网部署/Docker/多 worker、前端组件化重构。这些在 step22/26 已延后或被否决，本次不复活。
5. **插件（T18）保持最后：** 它依赖 T1/T2 与平台注册表，且用户需求强度未上升，不提前投入。

### 3. 规避的陷阱（决策依据）

- 不能先做插件再做 T1/T2——插件会放大重复提交问题（step22 已论证）。
- 不能先做画面纠错再做分层总结——纠错结果需要新的分层结构承载（step29 依赖关系）。
- 不能先重建 .venv 再补 lock 文件——会因缺包导致服务起不来。

---

## 第四部分：可执行有序步骤

> 每步均含：改动内容 / 验证方式 / 预期结果 / 风险点 / 回滚方式。
> 状态标记：✅ 已执行 · ⏳ 待确认执行 · 📋 计划中

### 步骤 0：建立回滚安全网（T9）✅ 已执行

- **改动内容**：创建 `.gitignore`（排除模型/环境/数据/缓存/媒体产物）；`git init`；首次提交全部源码、文档、配置与启动脚本。
- **验证方式**：`git status --short` 干净；`git log --oneline` 有首次提交；`.gitignore` 生效（大目录不出现在待提交列表）。
- **预期结果**：任何后续改动可用 `git diff`/`git checkout` 定位与回滚。
- **风险点**：历史密钥可能入库（已确认 config.json 中 api_key 为空、数据库不入库）；大文件误入库（由 .gitignore 拦截）。
- **回滚方式**：`rm -rf .git` 即彻底移除版本控制，对项目零影响。

### 步骤 1：清理残留物（本次审计产出）✅ 已执行（隔离区软删除，待最终确认后物理删除）

> **执行记录（2026-11-27 12:56）**：
> - 归档：`video_pipeline.py`/`transcribe.py`/`extract_audio.py`/`eval_cer.py`/`cookies_json_to_netscape.py`/`ref/zh_sample.txt` → `archive/legacy/`；step24/25 文本证据 → `docs/evidence/` 两个 tar.gz（11K + 18K）。
> - 隔离：697M 残留 → `archive/_trash_20261127/`（tmp 全部内容、26 个孤立 work 目录、output、font.ttc、web_preview*.png、t1/t2.txt、test_ocr.mp4、logs/、cookies/、models/.agent_harnesses.json）。
> - 白名单保留：`work/873084583d2b`（DB 唯一引用）、`tmp/.gitkeep`、`work/.gitkeep`、`models/`、`data/app.db*`、`.venv/`、`browser_profile/`。
> - **功能验证（实证）**：服务 `/`=200；`/api/videos` 1 任务 done；视频流=200/57MB；封面=200/1.6MB；`/timeline`=269 段转写+OCR+实体完整；`/summary`=200；`/api/settings` 18 项且密钥掩码正常；全部 Python 文件语法通过。
> - **回滚**：`archive/_trash_20261127/` 内文件直接移回原位即完全恢复；归档脚本 `git checkout` 或移回。
> - **下一步**：确认无影响后执行 `rm -rf archive/_trash_20261127` 释放 697M；该目录已加入 .gitignore 不入库。

- **改动内容**：
  1. 创建 `archive/legacy/`，移入 5 个废弃脚本 + `ref/zh_sample.txt`；
  2. 创建 `docs/evidence/`，归档 step24/25 验证材料压缩包；
  3. 删除 A 类无引用文件（tmp 内容、26 个孤立 work 目录、output、font.ttc 等，合计约 700M）；
  4. 修正 config.json 废弃键、补齐 config.example.json 的 diarization 块；
  5. 给文档打作废横幅（step18）、修正 6 处口径冲突。
- **验证方式**：
  - 清理前后各跑一次：`curl /api/videos` 返回同一任务、`/api/settings` 可读写、启动任务能完成；
  - `grep` 复核被删文件在代码中零引用；
  - `git status` 确认删除均可 `git checkout -- <path>` 恢复。
- **预期结果**：释放约 700M，根目录只留生产文件，误改风险下降。
- **风险点**：① 误删 `work/873084583d2b` → 播放器/封面失效；② 删除 `tmp/` 目录本体 → 抖音下载抛异常；③ 数据库伴生文件运行中删除 → 数据损坏。
- **回滚方式**：归档类文件从 `archive/` 移回；删除类文件 `git checkout -- <path>` 恢复（已在步骤 0 纳入版本控制的文件）；数据库与活跃 work 目录在清理白名单中，**不动**。

### 步骤 2：T1 重复提交去重（P0）✅ 已执行

> **执行记录（2026-11-27 13:08）**：
> - 备份：`data/app.db.bak_T1_20261127`（520K，backup API 一致性快照）。
> - 改动：`db.py` 加 `idx_videos_source` 唯一索引 + `find_by_source()` + `rebuild_video()`（复用 vid、清结果、清抖音 part 产物）；`init()` 加历史重复迁移（保留最新、级联清理关联表）。`main.py` 的 `create()` 加去重：命中且非 force → 返回 `reused:true` 直接打开旧任务，不重新下载/入队；force → 复用 vid 重建。
> - 验证：①重复提交同一 URL → 返回 reused、记录数仍为 1（生产库实测）；②隔离库验证 find_by_source 命中/未命中、唯一索引阻止重复、rebuild 复用 vid+清空段落+重置状态、历史重复迁移保留最新且清关联；③生产回归：视频流 200/57MB、timeline 269 段、设置 18 项、语法通过。
> - 回滚：数据库 `cp data/app.db.bak_T1_20261127 data/app.db`；代码 `git checkout 33d81db^ -- app/db.py app/main.py`。
> - 备注：服务已用 run_in_background 重启加载新代码（task ePtcrJ）。

- **改动内容**：`videos.source` 加唯一索引；`create` 接口查重，仅 `force` 时重建；迁移脚本处理历史重复行。
- **验证方式**：同一 URL 连续提交两次，断言只产生 1 条记录；`force=1` 时重建成功。
- **预期结果**：消除重复下载/转写/总结，成本不再翻倍。
- **风险点**：历史重复数据迁移可能误删；已有任务 source 格式不一致。
- **回滚方式**：`git checkout -- app/db.py app/main.py`；数据库改动用 `sqlite3 data/app.db < backup.sql` 恢复（迁移前先备份）。

### 步骤 3：T2 重试不丢数据（P0）📋

- **改动内容**：`pipeline.py:317` 的 `clear_results` 改为"成功后才清理"，失败保留旧段落。
- **验证方式**：模拟任务二次失败，断言旧段落仍在；成功后断言无重复段落。
- **预期结果**：中断重试不再造成净数据损失。
- **风险点**：保留逻辑与 append 增量写入冲突导致重复段。
- **回滚方式**：`git checkout -- app/pipeline.py`。

### 步骤 4：T4 分层总结（P1，用户核心诉求）📋

- **改动内容**：`llm_summary.py:121-124` 去掉 `segs[:600]`/`28000` 硬截断，改为分段摘要 + 汇总（N+3 次调用）。
- **验证方式**：用 2 小时长视频跑一遍，断言开头/中间/结尾内容均进入总结；对比修改前后实体覆盖率。
- **预期结果**："总结不完整"根因消除。
- **风险点**：LLM 调用次数从 1 变 N+3，成本上升；单次超时。
- **回滚方式**：`git checkout -- app/llm_summary.py`；配合 T8 缓存控制在做。

### 步骤 5：T8 总结缓存 + T5/T13 XSS + T3 搜索接线（P1）📋

- **改动内容**：总结结果按 `video_id` 缓存避免重复扣费；`esc()` 补引号转义；搜索框接 `/api/search`。
- **验证方式**：重复请求总结不产生新 LLM 调用；XSS  payload 不执行；搜索能返回转写结果。
- **预期结果**：成本可控 + 安全补丁 + 搜索可用。
- **风险点**：缓存失效策略不当导致内容过期。
- **回滚方式**：逐文件 `git checkout`。

### 步骤 6：T7 failed 重试 + T10/T11/T12 工程基线（P2）📋

- **改动内容**：failed 任务重试入口 + SSE 终态补发；补齐 `requirements.lock.txt` 11 个缺失包；关键路径加结构化日志；pytest 骨架。
- **验证方式**：失败任务可一键重试；全新 venv 按 lock 安装后服务可启动；按 vid 可检索日志；pytest 全绿。
- **预期结果**：可靠性与可维护性达标。
- **风险点**：补 lock 文件后版本冲突；日志改造面大。
- **回滚方式**：`git checkout` + pip 按旧 lock 重装。

### 步骤 7：画面纠错验证（P1 / step29）📋

- **改动内容**：实现 `ocr_provider` 抽象层；用 step25 现成错误片段跑 V-1～V-4 实测。
- **验证方式**：纠错准确率 ≥80%、误纠率 ≤5%、P99 ≤5s/帧、≤0.01 元/帧。
- **预期结果**：用数据决定是否上线 VLM 画面纠错（可选增强层）。
- **风险点**：误纠率超标反而污染转写；API 成本失控。
- **回滚方式**：provider 层可配置关闭，失败回退本地 RapidOCR。

### 步骤 8：浏览器插件 T18（最后）📋

- **改动内容**：`/api/platforms` 注册表 + CORS + `?id=` 参数 → Manifest V3 三件套 → 启动脚本联动。
- **验证方式**：抖音/B站页面点击图标→任务自动入队 → 面板显示。
- **预期结果**：收藏夹/当前页一键送转写。
- **风险点**：MV3 `matches` 静态声明需随注册表同步；平台反爬。
- **回滚方式**：禁用扩展即可；后端改动 `git checkout`。

---

## 第五部分：推进总览

| 批次 | 步骤 | 性质 | 可回滚性 |
|---|---|---|---|
| 第 0 批 | 步骤 0 安全网 | 纯增益 | 删 .git 即可 |
| 第 1 批 | 步骤 1 清理残留 | 释放空间、降误改风险 | git + archive 双保险 |
| 第 2 批 | 步骤 2/3 数据正确性 | 止血 | git + DB 备份 |
| 第 3 批 | 步骤 4/5 总结与可见功能 | 用户价值 | git |
| 第 4 批 | 步骤 6/7 可靠性与纠错 | 增强 | git |
| 第 5 批 | 步骤 8 插件 | 生态 | 禁用扩展 |

**当前状态**：步骤 0 已完成；步骤 1 及之后待你确认后按批推进。每批执行前会先做该批专用的验证/备份，执行后立即按上表验证方式复核。
