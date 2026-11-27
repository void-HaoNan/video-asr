# 卡顿根治与交互重构：方案审计与决策

审计日期：2026-11-27
触发：T1 去重实测通过后的用户反馈（播放卡顿 + 交互逻辑不清晰）
性质：对 step30 优化方向与实施优先级的**更新**；本轮只做审计与决策，不改代码

---

## 零、结论先行：插入还是排后

| 用户反馈项 | 判断 | 理由 | 新位置 |
|---|---|---|---|
| **说话人转写时播放卡顿** | **必须插入，提到最高优先级** | 实测确认是**说话人分离独占 GIL，冻结整个服务进程 46 秒（6 分钟视频）**，2 小时视频外推约 16 分钟。这不是体验瑕疵，是"整个视频播放卡住 + 所有 API 挂起"的功能性故障 | **步骤 3（T2 之前）** |
| **设置页保存按钮位置/固定** | **必须插入，立即做** | 纯 CSS + 少量 HTML 结构调整，成本极低；保存按钮当前在面板中部，改完 ASR 后要反向滚动才能保存，是"交互不清晰"的直接来源 | **步骤 4，与步骤 3 同批** |
| **"切豆包后重新识别当前视频"** | **插入，但分两步**：最小闭环先做，完整渐进式后排 | 后端目前**根本没有** reprocess 接口、前端也没有入口；且与 T2"不丢数据"共用同一套 staging 机制，合并设计可省一半工作 | **步骤 5（最小闭环）**；阶段化重构排步骤 9 之后 |
| **"先本地，不够再换云端精细处理"** | **方向正确，完整支持排后续** | 需要 pipeline 阶段化 + 结果版本化 + 任务级配置覆盖，涉及 4 个核心文件约 400-600 行，高风险；但最小闭环（步骤 5）已能覆盖 80% 使用场景 | **完整版排步骤 10**，最小闭环先行 |

**一句话**：卡顿和保存按钮立即插入（步骤 3/4）；"重新识别"插入最小闭环（步骤 5），并与原 T2 合并设计；完整的渐进式工作流降级为后续步骤，不阻塞当前主线。

---

## 一、问题一根因：说话人分离冻结整个服务（决定性）

### 1. 实测证据

对项目自有音频（347.8 秒）实测：

| 指标 | 结果 |
|---|---|
| `sd.process(data)` 耗时 | **46.36 秒**（wall）/ 45.98 秒 CPU |
| 并行度 | 0.99 —— **只占 1 核**，24 核机器上 CPU 完全不紧张 |
| GIL 持有 | 同进程纯 Python 线程在调用期间**完全拿不到 GIL**，仅在该调用返回瞬间才推进 |
| 外推 | 30 分钟视频 ≈ 4 分钟冻结；2 小时视频 ≈ **16 分钟冻结** |

### 2. 代码依据

`app/pipeline.py:194`：

```python
res = self.sd.process(data).sort_by_start_time()   # 单次不可分割的 C++ 调用
```

- 该调用在唯一 worker 线程（`worker.py:48`）执行，全程持有 GIL；
- 服务是**单进程单事件循环**（`run_server.py` 的 `uvicorn.run(app)`）；
- `/stream` 是 `FileResponse`（`main.py:282-287`），以 64KB 分块推送，每个分块的 `send` 都要拿 GIL。GIL 被占 → 视频流断供 → 播放停住；同一时刻所有 `/api/*` 与 SSE 心跳也一起挂起。
- ASR 阶段不卡的原因：`faster-whisper` 是逐段消费生成器（`asr_backends.py:107-119`），每段之间回到 Python 并立即 publish，不存在长时间不可分割调用。

### 3. 排除项

- **事件总线不是原因**：分离阶段只发 2 个事件（`stage` + `speakers`），中间 46 秒完全静默；`segment` 事件约 0.2–0.5 条/秒。
- **播放器 DOM 没被重建**：`<video id="player">`（`index.html:430`）是 `#pane` 的兄弟节点，列表/面板重绘都碰不到它。

### 4. 次级问题（同批可顺手修）

- `Diarizer` 每个任务新建（`pipeline.py:356-358`），模型加载约 0.34 秒/次，无缓存；
- 整段音频三份内存（int16 → float32 → pybind11 复制），2 小时视频峰值约 1.1GB；
- `ready` 事件被 SSE 重放导致播放器带 `?v=Date.now()` 整段重载并回到 0 秒（`index.html:745-749` + `main.py:243-244`）；
- 分离结束时 `speakers` 事件触发全量 `renderPane()`，长视频（上千段）会有百毫秒级顿住；
- 列表 2s/4s 双定时全量 `innerHTML` 重建、`timeupdate` 4Hz 全表扫描。

### 5. 修复方向

**根治方案（推荐）**：把说话人分离移入**独立子进程**（`ProcessPoolExecutor` 或 `app/diarize_cli.py`），父进程只等待结果并 `update_speakers` + 发 `speakers` 事件。彻底隔离 GIL、内存和崩溃风险。难度：中。

**注意**：传 `callback` 做进度**不能**解决卡顿——回调在 C++ 内部同步调用，GIL 仍被持有。分块多次 `process()` 也会每块冻结一次且降低聚类质量，不采用。

---

## 二、问题二：交互逻辑不清晰的现状

### 1. 设置页保存按钮

- 面板是 `position:absolute + overflow:auto`（`index.html:123-124`），整块滚动；
- 全局唯一的保存按钮在 `index.html:367-370`，位于**总结区之后、ASR 区之前**；
- **无 sticky/fixed**（全文件 `position:sticky` 零命中）。用户在 ASR 区改完引擎，按钮已滚出视口，必须反向滚动；ASR 测试结果也写进同一个视口外的 `#setMsg`。

### 2. 后端切换的真实效果（比用户感知的更有限）

| 操作 | 实际效果 |
|---|---|
| 设置里把 ASR 改成豆包 | **只影响下一次**从流水线起点开始的任务；已完成任务零影响，正在转写的任务不生效，暂停在转写中的任务恢复后仍走旧配置 |
| 对已完成任务改后端 | 无任何提示说明"这条结果是用旧后端跑的" |
| OCR 换视觉大模型 | **代码里没有 `ocr_provider` 抽象层**（只在 step27/30 文档里），`ocr_frames.py:78-82` 硬编码 RapidOCR，换引擎必须改代码+整条流水线重跑 |

### 3. "重新识别当前视频"入口：**完全不存在**

- 前端所有接口调用中无任何 reprocess/retry 类接口；`force` 在 `web/index.html` 中零命中；
- `POST /api/videos/{id}/continue` 只接受 `interrupted` / `awaiting_confirm`，done / failed 状态直接 400；
- `POST /api/videos {force:true}` 是唯一清空重跑能力，但需重新提交同一 URL，前端从不带 force；
- **failed 状态没有任何重试入口**，是最大断点。

### 4. 重跑会踩的四个坑（必须在设计中解决）

1. **清空即丢数据**：`pipeline.py:318` 的 `clear_results` 在转写前删掉 segments/ocr/entities；云端重跑失败 → 本地结果也没了。
2. **总结不清空**：`clear_results` 不删 summaries（`db.py:209-212`），而 `/summarize` 命中缓存直接返回（`main.py:432-434`）→ "新转写 + 旧总结"错配，且无法强制重算。
3. **idx 体系会被打乱**：本地流式逐段递增 idx，豆包一次性返回后按 enumerate 补发，两版段边界不同；前端 `lastIdx` 守卫（`index.html:734`）会把重跑后的新段落全部吞掉。
4. **运行中读的是快照**：`pipeline.py:277` 只 `db.get` 一次，OCR 开关 369 用快照，运行中切换无效且会被 373 写回覆盖。

### 5. 一个隐蔽的配置 bug（建议顺手修）

`db.get_setting` 在无记录时返回 `DEFAULT_SETTINGS` 的值而非调用方 default（`db.py:337-346`），导致 `config.json` 里的 `asr.backend` / `asr.allow_fallback` 实际被数据库默认值覆盖——"config.json 是基线"这句注释（`asr_config.py:5-7`）对这几个键不成立。这会让用户排查"为什么还是本地"时浪费大量时间，正好属于"交互不清晰"的一部分。

---

## 三、更新后的方案范围与交互流程

### 1. 新交互流程（目标态）

```
用户导入视频
  → 默认本地 ASR 跑完整流程（零成本、实时 SSE）
  → 完成后查看结果，若专名/术语效果不足：
      在任务行点「重新识别」→ 弹出选择：
        · 范围：只换 ASR / 只补画面文字 / 全部重跑
        · ASR 引擎：本地 / 豆包
        · OCR 引擎：RapidOCR / 视觉大模型（Step C 后可选）
  → 系统用 staging 生成新结果，成功才原子切换，失败保留旧结果
  → 每条段落/画面文字标注来源引擎（local / doubao / qwen_vl）
  → 旧总结标记「对应上一版结果」，用户决定是否重新生成
  → 用户可对比两版，随时切回
```

### 2. 关键交互原则（决策）

- **全局设置与任务级覆盖分离**：设置页保存的是"下次任务的默认值"；"重新识别"是**任务级一次性覆盖**，不污染全局。因此 `videos` 需增加 `asr_backend_override` / `ocr_provider_override`，`asr_config.resolve()` 增加可选 vid 参数。
- **保存按钮常驻**：`.set-actions` 改为 `position:sticky;bottom:0` + 背景填充，面板改为 flex 列布局、中间内容独立滚动；保存后立即在按钮旁显示"已保存，影响下次任务"。
- **不丢数据是前提**：重跑前 staging，成功后切换；这一步与原 T2 是同一套机制，**合并实现**。
- **失败也要有入口**：`failed` 状态提供"换引擎重试"，复用同一 reprocess 接口。
- **进度可见**：重跑期间状态为 `reprocessing`，前端显示"重新识别中 · 豆包"，SSE 正常连。

---

## 四、更新后的优先级与步骤

> 相对 step30：插入步骤 3/4/5，原 T2 与步骤 5 合并，后续步骤顺延编号。

| 新序号 | 步骤 | 性质 | 难度 | 说明 |
|---|---|---|---|---|
| 0 ✅ | 安全网 | 完成 | — | c7a28d4 |
| 1 ✅ | 清理残留 | 完成 | — | ee2aad1 |
| 2 ✅ | T1 去重 | 完成 | — | 33d81db |
| **3【插入·P0】** | **说话人分离子进程化** | **故障根治** | 中 | 新增 `app/diarize_cli.py`；pipeline 改为子进程调用 + 结果落库；顺带修 ready 重载与 speakers 全量重绘 |
| **4【插入·P0】** | **设置页保存按钮 sticky + 反馈** | 体验止血 | 低 | CSS + 结构调整 + 保存提示；同批修配置优先级 bug |
| **5【插入·P1】** | **最小闭环"重新识别"** | 用户核心诉求 | 中 | 新端点 `POST /api/videos/{id}/reprocess`；scope=asr/ocr/all + backend 覆盖；**与 T2 合并 staging 机制**；前端 done/failed 按钮 + 气泡选引擎 + lastIdx 重置 |
| 6（原3） | T2 重试不丢数据 | 数据正确性 | 中 | **已并入步骤 5 的 staging 实现**，不再单独执行 |
| 7（原4） | T4 分层总结 | 核心诉求 | 中 | 去 `segs[:600]` 硬截断 |
| 8（原5） | T8 缓存 + T5 XSS + T3 搜索 | 可见修复 | 低 | — |
| 9（原6） | T7 failed 重试 + T10/11/12 工程基线 | 可靠性 | 中 | failed 入口已在步骤 5 覆盖，此处补其余 |
| 10（原7） | 画面纠错验证 | 增强 | 中 | ocr_provider 抽象 + V-1~V-4 实测 |
| **11（新·后排）** | **完整渐进式工作流** | 长期形态 | 高 | pipeline 阶段化 + 结果版本化 + 引擎标签 + 两版对比 + 任务级覆盖全面落地 |
| 12（原8） | 插件 T18 | 生态 | 中 | 依赖 T1/T2（已具备） |

### 插入步骤的详细规格

#### 步骤 3：说话人分离子进程化

- **改动**：新增 `app/diarize_cli.py`（读 wav、输出 speakers JSON）；`pipeline.py:349-366` 改为 `subprocess` 调用子进程、读结果、`update_speakers`、发 `speakers` 事件；`Diarizer` 模型在子进程内复用。顺带：`index.html:745-749` 的 `onReady` 加同源判断避免重复重载；`onSpeakers` 改为只更新已有行 `.spk` 文本（Map 索引，不 `renderPane`）。
- **验证**：用 6 分钟真实音频跑一次，测量期间 `GET /api/videos` 的响应延迟（应从 ~46 秒降到 <1 秒）；视频流连续不中断；说话人标签与改造前逐段一致；Windows spawn 下子进程正常退出。
- **预期**：分离期间面板与播放不再冻结；2 小时视频不再有 16 分钟卡死。
- **风险**：① Windows `spawn` 需 `if __name__=="__main__"` 保护；② 子进程异常/超时需降级为"跳过分离"并保留转写结果；③ `speakers` 事件契约不能变（数组下标=idx）。
- **回滚**：`git checkout <commit>^ -- app/pipeline.py app/diarize_cli.py web/index.html`；不碰数据库。

#### 步骤 4：设置页保存按钮 sticky

- **改动**：`.settings` 改 flex 列布局，中间分区独立 `overflow:auto`，`.set-actions` 移到面板底部并 sticky；`#setSave` 保存成功后在按钮旁显示"已保存，影响下次任务"；修正 `db.get_setting` 优先级 bug（无记录时返回调用方 default，而非覆盖 config.json）。
- **验证**：1440/768 两档宽度下滚动到 ASR 与外观区，保存按钮始终可见可点；保存后提示出现；`config.json` 的 `asr.allow_fallback=false` 在数据库中无覆盖记录时确实生效。
- **预期**：保存按钮不再需要反向滚动；配置来源可预测。
- **风险**：CSS 改动可能影响窄屏布局；优先级修正会改变无数据库记录时的旧行为（需回归 ASR 切换测试）。
- **回滚**：`git checkout <commit>^ -- web/index.html app/db.py`。

#### 步骤 5：最小闭环"重新识别"（与 T2 合并）

- **改动**：
  - 后端：`POST /api/videos/{id}/reprocess`，body `{scope, backend?, keep_old}`；内部复用 staging（先写临时表/加 run_id，成功后原子切换，失败自动回滚旧结果）；重跑时复用已下载视频（`video_path` 存在则跳过下载）；重跑前清 summaries 缓存并触发重新生成；新增 `reprocessing` 状态。
  - 前端：done/failed 行加「重新识别」按钮 + 引擎选择气泡；发起后重置 `data.segments`、`lastIdx=-1`、`lastSeq=0` 并重连 SSE；`onDone` 全量替换；显示来源引擎标签。
- **验证**：本地跑完 → 切豆包重新识别 ASR → 新段落正确显示（不被 lastIdx 吞掉）；故意让云端失败 → 旧本地结果完整保留；failed 任务可换引擎重试；重跑后总结不出现"旧总结配新转写"。
- **预期**：用户能自由选择引擎并对当前视频重跑；失败不丢数据（T2 随之完成）。
- **风险**：① 需与唯一索引共存（重跑走同 vid，禁止 `create_video` 新建）；② 若加缓存文件必须纳入 `rebuild_video` 清理列表；③ `rebuild_video` 与 reprocess 的清理语义需统一；④ 双击保护。
- **回滚**：`git checkout <commit>^ -- app/main.py app/pipeline.py app/db.py web/index.html` + 数据库备份恢复。

---

## 五、对现有 T1 改动的影响

**结论：不影响，无需回滚或修改 T1。** 卡顿修复与交互重构涉及的代码路径（`pipeline.py:177-195/349-366`、`index.html`、`worker.py`）与 T1 的三处代码（`db.py` 的 `find_by_source`/`rebuild_video`/唯一索引、`main.py` 的 `create` 去重分支）不重叠。

但必须守住 4 个交叉点：

1. **不得新增"重试即新建任务"路径**。`idx_videos_source` 是唯一索引，任何绕过 `rebuild_video` 直接 `INSERT` 同 source 的代码都会 `IntegrityError`。reprocess 必须走同 vid + `worker.submit(vid)`。
2. **若给分离结果加文件缓存（如 `diar.json`），必须加入 `rebuild_video` 的清理列表**（`db.py:167-174` 目前只删 `part*.mp4`），否则 force 重建后沿用旧说话人标签。建议优先只落库、不加文件缓存。
3. **`speakers` 事件契约不能改**。当前 `{"type":"speakers","speakers":[...]}` 按数组下标=idx 回填；改结构必须同步改前端。
4. **保持 idx 语义**。`db.update_speakers` 用 `enumerate(rows)` 依赖段落顺序与 `append_segment` 一致；T1 的 `rebuild_video`/`clear_results` 依赖这套 idx 做全量替换，乱序会导致重建后标签错行。

---

## 六、需要你确认的决策点

1. **是否同意插入顺序**：步骤 3（卡顿）→ 4（保存按钮）→ 5（最小闭环重识别，含 T2）→ 原 T4 继续？
2. **渐进式完整版是否同意后排到步骤 11**（最小闭环先满足 80% 场景，避免一次性重构 pipeline 的高风险）？
3. **隔离区 697M 是否物理删除**（`archive/_trash_20261127/`，随时可恢复）？

确认后我按新顺序推进，每步仍含改动/验证/预期/风险/回滚，且先做备份。
