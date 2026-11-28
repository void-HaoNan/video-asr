# step39 阶段 C P2 设计评审：VLM 画面纠错的最小接入方案

> **最新决策：`step43_系统精简方案_完整准确与1分钟目标.md`。本文方案结论已被精简取代，仅作历史存档。**

> ## ⚠️ 本方案已作废（2026-11-28，见 step41）
> 用户明确核心目标只是「**更好地让大模型总结视频内容**」。本文第 13 行写的「纠错建议**不喂给总结**」与该目标直接相反，整篇落在「纠错建议层 / 默认关闭 / 不改写转写」上，属于把手段当目标。
> **最终方向：只保留视觉大模型一条画面通道，放弃 OCR 方案；不做纠错建议、不做 provider 抽象、不做互补纠错。**
> 本文仅作为历史方案存档，其中的接入点审计（`pipeline.py` / `db.py` / 前端 tab 行号）仍有参考价值；**所有实施决策以 `step41_最终方向_总结质量优先的单通道决策.md` 为准**。

日期：2026-11-28
性质：**方案与验收清单，不含任何生产代码改动**（现已作废）。本轮只交付本文档与文档同步，`app/`、`web/`、`data/` 零改动。
前置依据：step36（方向验证）→ step37（成本/延迟/跨模型）→ step38（独立 holdout 证伪 v3、确认推荐组合）。

---

## 一、结论先行

| 问题 | 推荐方案 |
|---|---|
| P2 做到什么程度 | **只产出「纠错建议」并展示，绝不改写 `segments`、不喂给总结**。把 VLM 做成可完全摘除的旁路增强 |
| 默认状态 | **全局默认关闭**（`vlm_enabled=False`）。关闭时代码路径提前 return，零网络请求、零额外延迟、结果逐字段一致 |
| 用哪个 Key | **独立 VLM 配置**，不复用总结用的 `api_key`（当前指向 SiliconFlow 文本模型，不支持视觉） |
| 模型与提示词 | 锁定 step38 验证组合：`qwen3.8-omni-flash` + **v2 原提示词** + `enable_thinking:false` |
| 如何控制成本 | **本地候选帧筛选**：只用 RapidOCR 文本与 ASR 文本挑出疑似专名冲突的时间点，默认上限 20 帧，不逐帧调 VLM |
| 失败怎么办 | 单帧失败跳过、整体失败降级为「跳过增强」，任务仍 `done`；任何情况都不阻断主流程、不改已有结果 |
| 是否现在实施 | **等你确认方案后再动手**，按 5 个垂直切片分批提交 |

---

## 二、现状审计：最小接入点

| 位置 | 现状 | P2 需要做什么 |
|---|---|---|
| `app/pipeline.py:415-437` | OCR 阶段：`ocr = ocr_frames.run_ocr(...)`，结果含 `blocks`（`start/end/text/lines`）与 `interval`；随后 `save_ocr` / `save_entities` | 在 `save_ocr` 之后、`events.publish("extras")` 之前插入一个可选旁路 |
| `app/pipeline.py:443-470` | 任务 `done` 后自动触发总结（后台线程） | **不改动**；纠错建议不进入总结输入，保证总结结果与关闭时一致 |
| `app/pipeline.py:32-35` | `_checkpoint(vid)` 协作暂停 + 任务删除抛 `_Canceled` | VLM 每帧调用前复用，支持暂停/删除 |
| `app/db.py:102-104` | `RESULT_TABLES / ALL_RESULT_TABLES / TASK_TABLES` 三档清单 | **新增表必须加入 `RESULT_TABLES`**，由常量推导自动覆盖 `clear_results`、staging 备份/回滚、删除任务 |
| `app/db.py:238-295` | `clear_results`、`backup_results`、`commit_staging`、`rollback_staging` 均按清单遍历 | 不改函数体，只改清单 |
| `app/db.py:337-359` | `get_timeline()` 返回 `segments/ocr/entities/llm_entities` | 增加 `corrections` 字段（空数组即可） |
| `app/db.py:362-379` | `DEFAULT_SETTINGS` 是设置白名单，`save_settings` 会丢弃未登记键 | 新增 VLM 设置项必须登记 |
| `app/db.py:382` | `SECRET_SETTINGS = {"api_key","asr_doubao_key"}` | 新 Key 必须加入，走 DPAPI 加密 + 掩码回传 |
| `app/main.py:447-468` | `GET/PUT /api/settings` 直接读写设置表 | 无需新路由，只要设置项登记 |
| `app/main.py:275-286` | `GET /api/videos/{vid}/timeline` 直接返回 `db.get_timeline()` | 无需新路由 |
| `web/index.html:123-127` | 中间面板 3 个 tab：`asr/ocr/ent` | 增加第 4 个 tab「纠错建议」，无建议时隐藏 |
| `web/app.js:88-118` | `loadSettings` / `setSave` 手工映射控件 | 增加 VLM 分区控件映射 |
| `web/app.js:300-331` | `renderPane()` 按 tab 渲染 | 增加 `fix` 分支，`esc()` 转义、点击跳转时间点 |
| `app/worker.py:28-42` | 单线程串行；成功 commit、其它终态 rollback | 不改；旁路失败不能抛到 worker 顶层 |

**关键约束**：新增结果表若不加入三档清单，重识别会残留旧建议、重试回滚会丢建议、删任务会留孤立行——这是阶段 A 已经踩过的坑，必须在 P2-1 就处理。

---

## 三、六个设计决策

### D1：只展示建议，不改写转写、不喂总结

- `segments` 永远是 ASR 原始输出；纠错结果单独存 `correction_suggestions`。
- 前端明确标注「建议，未改写原文」，用户可据此手工核对。
- **理由**：step38 的 holdout 虽然 0% 误纠，但样本仍单一；自动改写会污染已验收的搜索、实体、总结、缓存四条链路，且不可逆。
- 「采纳建议 / 一键应用 / 参与总结」列为 **P3 待定**，不在 P2 范围。

### D2：独立 VLM 连接配置，不复用总结 Key

当前 `api_key` 指向 SiliconFlow `deepseek-ai/DeepSeek-V4.1-Flash`（纯文本模型），而验证过的组合在百炼端点上。共用会把总结和纠错绑死，换任一模型都会破坏另一条链路。

新增设置（全部登记进 `DEFAULT_SETTINGS`）：

| 键 | 默认值 | 说明 |
|---|---|---|
| `vlm_enabled` | `False` | 总开关，默认关闭 |
| `vlm_api_base` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | OpenAI 兼容端点 |
| `vlm_api_key` | `""` | 加入 `SECRET_SETTINGS`；空则读环境变量 `DASHSCOPE_API_KEY` |
| `vlm_model` | `qwen3.8-omni-flash` | 锁定已验证模型 |
| `vlm_max_frames` | `20` | 单任务候选帧上限，硬上限 50 |
| `vlm_timeout_sec` | `8` | 单帧超时（实测 P99 3.576s） |

**安全**：Key 只存加密后的 `settings` 表，不写日志、不写报告、不进 `config.json`；`get_settings()` 掩码回传。用户在设置面板自行填写，方案不记录任何真实密钥。

### D3：提示词锁定 v2，固定关闭思考链

- 把 `tests/vlm_correction_experiment.py` 的 `PROMPT_VARIANTS["v2"]` **复制一份**到生产模块（不 import `tests/`），并加单元测试断言关键句，防止后续误改成 v3。
- 请求固定带 `enable_thinking: false`（step38 实测 reasoning token 归零、P99 3.576s）。
- `temperature: 0`、`max_tokens: 300`、超时 `vlm_timeout_sec`。
- **不做** provider 抽象层：P2 只有一个已验证组合，抽象层属于过早设计；若将来换模型再抽。

### D4：本地候选帧筛选，不逐帧调用

纯本地、零成本，输入 = `segments` + `ocr["blocks"]` + `ocr["interval"]`：

1. 从 `segments` 抽出含 ≥2 连续 ASCII 字母的片段，记录 `(idx, start, tokens)`。
2. 从每个 OCR `block` 的 `lines[].text` 抽出 ASCII token，时间窗 `[start, end]`。
3. 时间窗与片段时间点重叠（容差 `2 × interval`）时，对归一化 token 做比较：
   - 归一化 = 去空白/标点、转小写（可复用 `llm_summary._norm` 思路，独立实现避免耦合）；
   - 命中条件：`difflib.SequenceMatcher` 相似度 ≥ `min_similarity`（默认 0.6），或一方为另一方子串且长度差 ≥2。
4. 每个候选取帧 `f_%05d.jpg`（编号 `round(t / interval) + 1`），按相似度降序，去重后取前 `vlm_max_frames` 个。
5. 每帧构造「目标 ASR 片段 + 前后各 2 段上下文 + v2 system prompt」，调用 VLM。

预算（8 分钟 / 96 帧视频）：候选约 10–20 帧，串行 **约 15–25 秒**、**约 0.015–0.03 元**（按 step37 官方单价 0.0013 元/帧估算）。若 OCR 关闭、`blocks` 为空、或 `ocr["interval"]` 为空/0（OCR 失败时 `run_ocr` 会保留 `interval=None`），**直接跳过增强**，不自行猜帧间隔。

### D5：三道闸，防止幻觉建议入库

1. `should_change == true` 且 `corrections` 非空；
2. `suggested != original`，且 `suggested` 中不含 `original`（step36 的判定逻辑）；
3. `original` 必须能在该时间点附近的 ASR 片段里找到（防止改了别的词），`evidence` 非空。

另外计算 **软标记** `evidence_matched`：把 `evidence` 与该帧 OCR `lines` 文本做归一化包含判断，为 false 时前端显示「画面证据未在本地 OCR 中检出，请人工核对」，但**不静默丢弃**——RapidOCR 本身有漏识别，硬过滤会误杀正确建议（step38 里 `qwen3.5-omni-flash` 编造 evidence 是模型问题，靠 D3 选型规避，不靠过滤）。

### D6：失败、取消、可靠性

| 场景 | 行为 |
|---|---|
| 开关关闭 / Key 为空 / OCR 关闭 / 无候选帧 | 提前 return，**不产生任何网络请求** |
| 单帧超时、HTTP 错误、JSON 解析失败 | 跳过该帧，累计 warning，继续其余帧 |
| 全部帧失败 | 追加 `error="画面纠错已跳过：<中文原因>"`（不覆盖已有告警），任务仍 `done` |
| 配置错误（模型不存在/鉴权失败） | 首次失败即整体降级，不重试、不刷额度 |
| 用户暂停 | 每帧前 `_checkpoint(vid)` |
| 任务被删除 | 每帧前检查 `db.get(vid)`，不存在立即退出，不回写 |
| 中断后重试 | 建议表随 `backup_results`/`rollback_staging` 一起恢复（靠 D2 之外的表清单改动） |
| 重识别 reprocess | `clear_results` 清空旧建议，只留新结果 |

**任何 VLM 异常都不得抛到 `worker._loop` 顶层**（否则会触发整任务 failed + 回滚）。旁路内部用 `try/except Exception` 收口。

---

## 四、数据结构与配置

### 新表

```sql
CREATE TABLE IF NOT EXISTS correction_suggestions (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  video_id     TEXT NOT NULL,
  t            REAL,              -- ASR 片段时间点
  frame        TEXT,              -- 帧文件名
  segment_idx  INTEGER,
  original     TEXT,
  suggested    TEXT,
  evidence     TEXT,
  confidence   INTEGER,
  evidence_matched INTEGER DEFAULT 1,
  model        TEXT,
  created_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_fix_video ON correction_suggestions(video_id);
```

`db.py` 常量改为：

```python
RESULT_TABLES = ("segments", "ocr_blocks", "entities", "correction_suggestions")
ALL_RESULT_TABLES = RESULT_TABLES + ("summaries",)          # 不变
TASK_TABLES = ALL_RESULT_TABLES + ("result_backups",)       # 不变
```

> 一处改动自动覆盖：重跑清空、staging 备份/回滚、删除任务。历史库用 `CREATE TABLE IF NOT EXISTS` 在 `db.init()` 里自动迁移，不需要手写迁移脚本。

### config.json 技术默认值（可被用户设置覆盖的部分只有开关/连接/上限）

```json
"vlm_correct": {
  "min_similarity": 0.6,
  "context_segments": 2,
  "frame_tolerance_sec": 10,
  "max_frames_hard_cap": 50
}
```

沿用既有配置三层：`config.json` 技术默认值 < 数据库用户设置 < 任务级覆盖（**P2 不做任务级开关**，与 `ocr_enabled` 的任务级能力区分开，避免扩散）。

### 新模块

`app/vlm_correct.py`（唯一新增生产文件，约 150–200 行）：

```
resolve_config()      -> 读设置，Key 空/开关关返回 None
select_candidates()   -> D4 候选帧筛选，纯函数、可单测
call_one()            -> 单帧 VLM 调用，返回结构化建议或抛
validate()            -> D5 三道闸 + 软标记
run(vid, segments, ocr, frames_dir) -> 编排，收口所有异常，返回 {status, suggestions, warning}
save()                -> 写 correction_suggestions
```

`pipeline.py` 只增加约 12 行：OCR 保存后调用 `vlm_correct.run(...)`，并在进入旁路时更新 `stage="画面纠错"` / `progress=92`（避免 15–25 秒里界面看起来卡在 90）。warning **追加**到 `videos.error`（先读 `db.get(vid).get("error")`，用 `；` 拼接），不能覆盖说话人分离等已有告警；`extras` 事件里带上建议数量即可，数据仍由前端重新拉 `timeline` 获取。

---

## 五、前端最小改动

- `web/index.html`：设置面板新增分区「画面纠错（实验性）」——开关、API 地址、模型、Key（password）、最大帧数；中间面板新增 tab `data-tab="fix"`「纠错建议」，默认 `hidden`。
- `web/app.js`：
  - `loadSettings` / `setSave` 增加 6 个键映射；
  - `renderPane()` 增加 `fix` 分支：每行 `时间 → 原文 → 建议 → 证据 / 置信度`，全部 `esc()`，点击 `seek(t)`；
  - tab 显隐由 `data.corrections.length > 0` 决定（在 `render()` 与 `onExtras()` 里统一处理）；
  - **必须同步 `app.js:389-396` 的 `onExtras()`**：目前它只回写 `data.ocr` / `data.entities`，需增加 `data.corrections = d.corrections || []`，否则 `extras` 事件后建议 tab 不会出现；
  - 面板顶部固定提示「以下为建议，未改写转写文本」；
  - 不新增轮询，沿用现有 `timeline` 与 `extras` SSE 刷新。

---

## 六、分批实施（一次一批，垂直切片，各自可回滚）

| 批次 | 内容 | 完成标准 | 独立提交 |
|---|---|---|---|
| **P2-1** | 新表 + 三档清单 + 设置项 + `get_timeline().corrections`；扩展 `tests/test_reliability.py` 覆盖建议表的清空/备份/回滚/删除 | 既有 40 项回归全绿，新增 4 项全绿；关闭状态下行为逐字段不变 | ✅ |
| **P2-2** | `app/vlm_correct.py` + 单元测试（全 mock，零网络）：候选筛选、三道闸、失败收口、超时、Key 缺失 | 纯函数测试通过，无网络、无生产数据写入 | ✅ |
| **P2-3** | `pipeline.py` 接入旁路（默认关闭）+ 失败回退 + 暂停/删除检查 | 关闭时端到端零差异；开启但 Key 无效时任务仍 `done` | ✅ |
| **P2-4** | 设置分区 + 纠错 tab + 中文提示；1440/768 两档界面冒烟 | 0 JS 错误、无 `/stream` 404、tab 显隐正确 | ✅ |
| **P2-5** | 真实视频端到端：开启/关闭各跑一次，记录候选帧数、耗时、token、成本与建议质量；产出 step40 报告 | 验收清单 12 条全部通过 | ✅ |

每批单独提交，`git revert` 即可回退；P2-1 的新表即使保留也只是空表，不影响功能。

---

## 七、验收清单（12 条，必须逐条可判定）

1. **功能等价**：关闭 VLM 时，同一视频的 `segments/ocr_blocks/entities/summaries` 与基线逐字段一致，且无任何外部 VLM 请求（用 mock 断言调用次数为 0）。
2. **零 Key 降级**：开关开但 Key 为空 → 任务 `done`，`error` 含中文原因，其余结果完整。
3. **鉴权失败降级**：Key 无效 → 首次失败即整体跳过，不重试、不刷额度，任务 `done`。
4. **OCR 不可用降级**：OCR 关闭或 `blocks=[]` → 自动跳过增强，任务 `done`。
5. **单帧失败**：mock 一帧超时 → 该帧跳过，其余建议仍产出，任务 `done`。
6. **处理中删除**：VLM 阶段删任务 → 立即退出，不回写、不留孤立行。
7. **中断重试**：建议表随 `backup_results` 备份、二次失败 `rollback_staging` 完整恢复。
8. **重识别**：`reprocess` 后旧建议清空，只留新建议。
9. **候选上限**：8 分钟视频调用 ≤ `vlm_max_frames`（默认 20），总耗时 ≤30s，按公开单价成本 ≤0.03 元。
10. **不污染总结**：开启/关闭两种情况下生成的总结文本一致（缓存命中或同参数重生成对比）。
11. **前端**：无建议时 tab 隐藏；有建议时 `esc()` 生效（构造含 `<script>` 的 mock 建议）、点击跳转时间点正确、1440/768 两档 0 JS 错误。
12. **密钥安全**：`get_settings()` 掩码回传；全仓扫描无真实 Key；日志/报告不出现 Key 片段；`vlm_api_key` 在 `SECRET_SETTINGS` 中。

补充门槛（沿用 step27）：真实视频上纠错准确率 ≥80%、误纠率 ≤5%、失败率 ≤1%、P99 ≤5s、单帧 ≤0.01 元；任一不达标即回退到「只展示建议」并保持默认关闭，不扩大范围。

---

## 八、风险与缓解

| 风险 | 缓解 |
|---|---|
| 新表破坏阶段 A 的可靠性链路 | P2-1 先改清单并扩 4 项回归，再写任何调用代码 |
| VLM 误纠误导用户 | 只展示不改写、明确标注、软标记 `evidence_matched`；默认关闭 |
| 独立配置增加设置面板复杂度 | 收在一个分区、6 个键；默认值可用，只有 Key 需用户填 |
| 成本/延迟失控 | 候选筛选 + `vlm_max_frames` 硬上限 + 单帧超时 + 首次失败即降级 |
| 自动总结被并发 VLM 调用干扰 | VLM 在 worker 串行阶段完成，总结在其后的后台线程触发，不重叠 |
| 提示词被误改成 v3 | 生产模块内嵌副本 + 单元测试断言关键句 |
| 实际账单高于估算 | 报告只写「按公开单价估算」，账单校准单列待办 |

---

## 九、明确不做（P2 范围外）

- 不实现 `ocr_provider` 抽象层、不做多 provider 切换；
- 不把建议自动写回 `segments`、不参与总结、不提供「一键采纳」；
- 不做任务级 VLM 开关；
- 不做浏览器插件、账号、公网、多 worker、TypeScript、构建工具；
- 不做游戏类/中英混排新素材的重新标注（作为 P2-5 的补充验收项，不阻塞实施）；
- 不清理生产库 7 条历史无主 `summaries` 行（需你单独确认）。

---

## 十、需要你确认的四个决策点

| # | 决策 | 推荐值 | 若改的影响 |
|---|---|---|---|
| 1 | 建议是否自动应用 | **只展示，不改写** | 改成「可采纳」需增加撤销、缓存失效、总结重建，工作量与风险显著上升 |
| 2 | VLM Key 来源 | **独立配置 + 环境变量兜底** | 复用总结 Key 会把两条链路绑死，且当前 Key 不支持视觉 |
| 3 | 候选帧上限 | **20 帧 / 任务** | 调高会线性增加耗时与成本，调低可能漏掉真错误 |
| 4 | 实施节奏 | **5 批垂直切片，逐批提交** | 一次性实现会失去单点回滚能力 |

确认后从 **P2-1（数据层 + 可靠性回归）** 开始；在此之前不改 `app/` 任何一行代码。

---

## 十一、本轮交付与回滚

本轮只新增本文、更新 README 决策入口与工作日志。`app/`、`web/`、`data/` 零改动，全量离线回归仍为 40/40。
回滚只需删除本文并撤销 README 的入口修改；不存在需要迁移的数据或配置。

---

## 十二、后续修订（已由 step40 再评估）

用户提出「整体同时支持本地与云端两条路径」后，本文的单路径设计已被修订：

- **确认双路径**：新增 `ocr_provider = local（默认）| cloud | auto`，两条路径统一输出 `ocr_blocks` 契约，云端失败自动回落本地；`auto` 只对低置信度/疑似冲突帧补云端 OCR。
- **不确认「云端完全替代 OCR」**：实测 `qwen-vl-ocr` 0/11 帧产出文字（只返回坐标框）；离线、确定性、置信度分数、时间窗对齐、隐私与成本可预测性均不可替代。
- **不确认「纠正后内容默认提交总结」**：互补纠错实测误纠率 12.5%（超 5% 门槛），且改写会触发总结缓存不失效、实体证据校验读原文、搜索错位、不可逆四类风险；改为 `corrected_transcript` 与 `segments` 并存、总结 `source` 显式切换（默认 `asr`）。
- **分批计划修订**：新增 P2-0（双路径数据契约与 provider），并把 P2-3 拆成「OCR 双路径」与「VLM 建议旁路」两步。
- 云端 OCR 指标、互补纠错实测与 12 条漏洞清单见 `step40_阶段C方案再评估_双路径与互补纠错.md`。
