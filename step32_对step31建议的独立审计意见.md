# 对 step31 建议的独立审计意见

审计角色：资深全栈工程师（栈师）
审计日期：2026-11-27
审计对象：`step31_卡顿根治与交互重构_方案审计与决策.md` 及其两份子代理报告
性质：**独立复核**，不修改任何代码；对前一轮结论做「确认 / 修正 / 补充 / 反对」四类判定

---

## 零、审计总结论

前一轮审计的**方向判断正确、优先级排序基本合理，但存在 4 处需要修正的判断和 3 处遗漏**。核心结论与修正如下：

| 前一轮结论 | 审计判定 | 说明 |
|---|---|---|
| 卡顿根因是 `sd.process` 持 GIL | ✅ **确认** | 代码与实测一致，判断准确 |
| 必须用独立子进程根治 | ✅ **确认并加强** | 已实测：等待子进程时父线程推进 230 次，GIL 完全可用，方案前提成立 |
| 传 callback / 分块无效 | ✅ **确认** | 回调在 C++ 内同步调用，不释放 GIL；判断正确 |
| 保存按钮插入、与卡顿同批 | ✅ **确认** | 低成本高收益，合理 |
| 「最小闭环重新识别」与 T2 合并 | ⚠️ **部分修正** | 合并方向对，但低估了 scope 分阶段与 staging 的耦合复杂度（见 §三.1） |
| 完整渐进式排到步骤 11 | ✅ **确认** | 风险递增策略正确 |
| step31 的步骤编号（3/4/5） | ❌ **反对** | 与 T2 合并后编号混乱，"步骤 6（原3）T2 已并入步骤 5"自相矛盾（见 §三.2） |
| 对 T1 无影响 | ⚠️ **补充条件** | 大方向对，但遗漏了 reprocess 与 rebuild_video 的语义冲突（见 §四） |

**一句话**：可以按 step31 的顺序推进，但**步骤 3 必须补三件事（进程超时/取消、speakers 事件契约保护、验收标准）、步骤 5 必须重新定义边界与编号**，否则会在实施中返工。

---

## 一、逐项技术复核

### 1.1 卡顿根因（确认）

`app/pipeline.py:188-195` 的 `self.sd.process(data)` 是 sherpa-onnx 的一次性 C++ 调用，绑定未释放 GIL。前一轮的实测数据（6 分钟音频 46.36 秒、并行度 0.99、全程持有 GIL）与代码形态一致，判定成立。

补充一个前一轮未点明但对方案设计有影响的事实：`run()` 之前 `np.frombuffer(...).astype(np.float32)`（`pipeline.py:191`）对 2 小时音频会产生整段 float32 数组，叠加 pybind11 的 `std::vector<float>` 复制，峰值内存约 1.1GB。子进程化后这块内存也被隔离，**是附带的第二个收益**，应写入方案价值。

### 1.2 子进程方案前提（确认并加强）

我做了独立实测：父进程启动纯 CPU 子进程并 `subprocess.run(capture_output=True)` 等待期间，父进程 Python 线程推进 230 次（正常应 ≈0 若 GIL 被占）。**证明等待子进程不阻塞事件循环**，方案技术前提成立。

但前一轮漏掉了子进程方案的三个实施要点（见 §二.1），这些是实现层面的关键，不补会在 Windows 上踩坑。

### 1.3 前端次级卡顿（部分确认）

- `onReady` 带 `?v=Date.now()` 重载 + SSE 重放 `ready`（`index.html:745-749`、`main.py:243-244`）：**确认**，修复方向正确。
- `onSpeakers` 的 O(n²) `find` + 全量 `renderPane`（`index.html:750-754`）：**确认**，但要注意修复时保持"数组下标 = idx"契约（前一轮在 §五.3 提到了，正确）。
- 列表双定时全量重建（2s/4s）：**确认**是次级问题，但优先级应低于主卡顿，同意不在本批全改。

### 1.4 交互现状（确认）

设置面板 sticky 缺失、无 reprocess 入口、OCR 无 provider 层、failed 无重试、clear_results 丢数据、summaries 不清空、idx 体系冲突——这些均有代码依据，前一轮梳理准确，不再重复。

配置优先级 bug（`db.py:341` `DEFAULT_SETTINGS.get(key, default)` 忽略调用方 default）我也独立复核确认存在。

---

## 二、需要补充的遗漏（前一轮未覆盖）

### 2.1 子进程实施的三要点【重要】

前一轮只说"移入子进程"，但没说清怎么在 Windows 单机工具里落地。作为可执行方案必须补：

1. **进程模型选择**：用 `multiprocessing` 还是 `subprocess`？
   - 推荐 **`subprocess` + 独立 CLI 脚本**（`app/diarize_cli.py`），因为 Windows 上 `multiprocessing` 默认 spawn 会重新导入主模块，若不加 `if __name__ == "__main__"` 保护会导致递归启动；且 spawn 无法在已运行的服务进程里安全使用。`subprocess` 隔离最干净。
   - `pipeline.py` 已有 `PY = sys.executable`（第 37 行）可直接复用，指向当前 venv 的解释器。
2. **数据交换**：CLI 读 wav 路径 → 输出 JSON（stdout 或临时文件）→ 父进程解析。不要试图 pickle Diarizer 对象（含 C++ 句柄不可序列化）。前一轮说的"传文件路径"是对的，但要明确输出用临时文件而非 stdout，避免与日志混流。
3. **取消与超时**：子进程若卡死（模型异常），必须有 `timeout`；服务关闭/任务删除时，要能终止子进程。`subprocess.run` 的 timeout 会 kill 进程，这是最低要求。前一轮完全没提。

### 2.2 reprocess 与 T1 rebuild 的语义冲突【重要】

前一轮 §五.3 说"speakers 事件契约不能改"，但漏了一个更直接的冲突：

- T1 的 `rebuild_video`（`db.py:156-175`）会**清空 summaries 并重置 status=pending**；
- 而 reprocess 的"只换 ASR"语义应该**保留 OCR 与总结**；
- 若步骤 5 直接复用 `rebuild_video`，会错误清掉 OCR/总结，与"渐进式细化"的承诺矛盾。

**修正**：reprocess 必须新建独立的 `db.prepare_reprocess(vid, scope)`，按 scope 精确清理：
- `scope=asr`：清 segments + speakers，保留 ocr_blocks/entities/summaries（但总结需标记失效）
- `scope=ocr`：只清 ocr_blocks + entities，保留 segments 与 summaries
- `scope=all`：等同现有 clear_results + summaries

### 2.3 验收标准缺失【一般】

步骤 3 前一轮给了"测量 GET /api/videos 响应延迟从 46s 降到 <1s"，这是好的。但还应补：
- 分离结果一致性：改造前后对同一音频的 speakers 输出逐段比对，应完全一致（防止子进程传参错误导致结果漂移）；
- 失败降级：子进程超时/崩溃时，任务应标为"分离失败已跳过"并继续完成，而不是整任务 failed；
- 内存峰值：2 小时音频下父进程内存应显著下降（子进程隔离收益的验证）。

---

## 三、方案修正

### 3.1 「最小闭环」的边界要重新划

前一轮把 scope=asr/ocr/all 塞进"最小闭环"（步骤 5），但这三种 scope 的底层要求不同：

| scope | 是否需要 pipeline 阶段化 | 难度 |
|---|---|---|
| all | 否，复用整条 process | 低 |
| asr | 是，要跳过 OCR 与总结 | 中 |
| ocr | 是，要跳过 ASR | 中 |

**修正建议**：步骤 5 只做 `scope=all`（复用现有 T1 rebuild + 新端点 + 前端按钮 + 任务级引擎覆盖），这是真正的最小闭环；`scope=asr/ocr` 放到步骤 11 与 pipeline 阶段化一起做。这样步骤 5 的难度才匹配"最小闭环"的定位，也避免 §2.2 的语义冲突在仓促中实现。

代价：用户"只换 ASR"要等到步骤 11。但对首次诉求"切豆包后如何重新识别当前视频"，scope=all 已满足。

### 3.2 步骤编号混乱要修正

step31 的表格里"步骤 3/4/5 插入"与"6（原3）T2 已并入步骤 5"并存，编号语义不清。修正为线性编号：

```
0 ✅ 安全网 → 1 ✅ 清理 → 2 ✅ T1 去重
→ 3【新】卡顿根治 → 4【新】保存按钮 sticky
→ 5【新】重新识别入口(scope=all) + T2 staging 不丢数据（原 T2 并入此步）
→ 6 分层总结(原 T4) → 7 缓存/XSS/搜索(原 T5) → 8 工程基线(原 T6)
→ 9 画面纠错(原 T7) → 10 pipeline 阶段化 + scope=asr/ocr(渐进式完整版)
→ 11 插件 T18
```

### 3.3 配置 bug 的修复时机（建议延后半步）

`db.get_setting` 的优先级 bug 修复会改变现有行为（`config.json` 的 `allow_fallback=false` 会从"被忽略"变"生效"）。建议**不要与纯 CSS 的保存按钮改动同批提交**，而是放进步骤 5（涉及后端配置链路时）单独验证，避免一个 CSS PR 里混入行为变更导致排查困难。

---

## 四、对 T1 改动的影响复核

前一轮判定"不影响、无需回滚"，大方向正确。补充/修正三点：

1. **确认正确**：T1 三处代码（find_by_source / rebuild_video / 唯一索引 / create 去重）与新改动的代码路径不重叠。
2. **补充风险**：若按前一轮 §五.2 给分离结果加文件缓存（如 diar.json），必须纳入 `rebuild_video` 的清理列表（当前只删 part*.mp4）。**更稳妥的选择是只落库、不加文件缓存**，前一轮已倾向此方案，审计支持。
3. **补充风险**：步骤 5 的 reprocess 若实现为"新建任务"会触发唯一索引 `IntegrityError`。必须复用同 vid + `worker.submit(vid)`，前一轮已点明，审计确认这条是关键约束。

---

## 五、审计后的最终建议

### 采纳（不需改）
- 卡顿 P0 插入、保存按钮同批、渐进式后排、T2 与重识别合并、T1 无影响的基本判断。

### 修正后采纳
- 步骤 5 收窄为 scope=all；scope=asr/ocr 移到步骤 10。
- 步骤编号线性化（见 §3.2）。
- 配置 bug 修复从步骤 4 移到步骤 5。

### 必须补充再实施
- 子进程方案三要点：subprocess CLI + PY 复用、临时文件交换、timeout/取消（§2.1）。
- reprocess 按 scope 精确清理，禁止直接复用 rebuild_video（§2.2）。
- 步骤 3 的三条验收标准（§2.3）。

### 保持开放
- 隔离区 697M 是否物理删除——这是你的决定，与技术判断无关，审计无意见。

---

## 六、审计结论一句话

**step31 的方向和优先级可信，可以按 3→4→5 推进；但实施前必须补子进程三要点、reprocess 按 scope 清理、并把步骤 5 收窄为 scope=all。修正后风险可控，不需要回滚 T1。**

---

## 七、实施记录

### 步骤 3：说话人分离子进程化（commit 4a839a7）✅ 已完成

- **改动**：新增 `app/diarize_cli.py`（独立 CLI，wav+模型→JSON，原子写临时文件）；`pipeline.py` 的 `Diarizer` 改为 subprocess 调用（Popen 轮询 + should_cancel 检测任务删除 + timeout 默认 7200s + Windows CREATE_NO_WINDOW）；调用处加"任务删除则安全退出"；前端 `onReady` 加同源判断避免 SSE 重放导致视频重载回 0 秒，`onSpeakers` 改为就地更新标签不全量重绘（保持"数组下标=idx"契约）。
- **验收（全部实测通过）**：
  - 子进程 GIL 隔离：9.5 分钟音频分离 73.6s，期间父进程 GIL 推进 **13597 次**（原方式全程冻结）
  - 结果一致性：新旧逐段对比 58 段，**最大时间差 0、说话人零差异**
  - 失败降级：错误模型路径 → 子进程退出码 1 被捕获，pipeline 标记"已跳过"不整任务失败
  - 端到端：本地测试视频全流水线跑通，状态 done，转写段带说话人标签
  - JS 语法通过、服务重启后生产数据完整
- **回滚**：`git checkout 4a839a7^ -- app/pipeline.py web/index.html` + 删除 `app/diarize_cli.py`

### 步骤 4：设置面板保存按钮 sticky（commit 5cd6b58）✅ 已完成

- **改动**：`.set-actions` 移到面板末尾并包进 `.set-sticky`（position:sticky;bottom:0，负 margin 铺满、玻璃背景+顶边框）；保存反馈改为"影响下次新建的任务"。配置 bug 按审计意见延后到步骤 5。
- **验收**：Playwright 实测 1440/768 两档、滚动顶部/中间/底部，保存按钮 y 坐标恒定可见；保存反馈正确；无横向溢出；0 JS 错误。
- **回滚**：`git checkout 5cd6b58^ -- web/index.html`
- **备注**：前端静态文件，改动后无需重启服务即生效。

### 步骤 5：重新识别入口 + T2 staging（commit 257fcd2）✅ 已完成

- **改动**：
  - 数据层：`videos` 增 `asr_backend_override`（任务级引擎覆盖）/`skip_download`（重跑复用视频）字段；新增 `result_backups` 备份表 + `backup_results/commit_staging/rollback_staging/has_staging`。
  - 接口层：`POST /api/videos/{vid}/reprocess`（scope=all，backend 可选 local/doubao，允许 done/failed/interrupted/awaiting_confirm）；delete 时清理备份。
  - 流水线：worker 在 pipeline 终态统一 commit（done）/rollback（其它/异常）；pipeline 应用任务级引擎覆盖 + 复用已下载视频。
  - 配置 bug：`asr_config.resolve` 改用 `db.has_setting()` 判断是否覆盖 config.json，修复默认值静默覆盖问题。
  - 前端：done/failed/interrupted/awaiting_confirm 任务行加「重识」按钮（prompt 选引擎）；重跑前重置 lastIdx/lastSeq 并重连 SSE。
- **验收（全部实测通过）**：
  - 隔离库：备份→清空、回滚恢复旧段+OCR+总结、提交保留新段、唯一索引不变
  - 隔离库：配置 bug 修复（无保存记录时 config 生效）、旧库迁移新增两列+备份表
  - 端到端：测试视频重跑成功，reprocess 后备份立即建立、完成后自动清理、结果完整、backend=local、override 生效
  - failed 状态可 reprocess 并恢复 done
  - 前端：2 个 done 任务显示重识按钮、保存反馈正确、0 JS 错误
  - 生产库：测试任务已清理，备份表 0 残留，用户任务完整
  - 数据库备份：`data/app.db.bak_T5_20261127`（520K）
- **回滚**：`cp data/app.db.bak_T5_20261127 data/app.db` + `git checkout 257fcd2^ -- app/ web/index.html`

### 步骤 6：分层总结（commit 89967b8）✅ 已完成

- **改动**：`llm_summary.py` 去掉 `segs[:600]`/`28000` 硬截断，改为 map-reduce 分层：
  - 阈值：段数 >150 或字符 >20000 才分层（短视频仍单次调用，成本不变）
  - `_split_chunks`：按字符预算（9000）切 N 片，覆盖开头/中间/结尾，片数上限 24
  - `_map_chunks`：每片轻量 LLM 提取要点/实体/章节/摘要，单片失败静默跳过并计数
  - 降级保护：成功片 < 一半时回退到 `_uniform_sample_text`（全量均匀采样，优于纯头部截断），`scoring.degraded=true`
  - source_blob 仍用全量原文做实体 self-verification，证据校验覆盖完整
  - 前端：分层总结显示"覆盖全部 N 段 + 降级提示"
- **验收（全部实测通过）**：
  - 分片：3000 段切 7 片，全覆盖、每片 4598~9494 字符、片数不超限
  - 调度：mock 验证长视频 200 段 layered=true、短视频 1 次调用 layered=false、多片 map 调用数=片数+1
  - 降级：map 全失败时仍能生成总结、degraded=true
  - 真实 LLM：隔离库跑 73 段真实数据，done、9 实体、8 要点
  - 缓存：`/summarize` 命中已有总结 0.3s 返回，不重复扣费
  - JS 语法、生产数据完整
- **回滚**：`git checkout 89967b8^ -- app/llm_summary.py web/index.html`

### 步骤 7a：缓存增强 + XSS 修复（commit 57bdcf1）✅ 已完成

- **改动**：
  - XSS：`esc()` 补 `"`→`&quot;` / `'`→`&#39;`（原来只转 `<>&`，用在双引号属性里可注入）；新增 `safeUrl()` 协议白名单（只放行 http/https/相对路径/#，拦截 `javascript:`/`data:`），联网来源链接改用它。
  - 缓存：总结缓存命中时校验 `scoring.segments_total` 与当前段数（不一致则失效重生成）；旧总结无该字段时向后兼容视为有效。
  - 并发锁：`llm_summary.summary_lock(vid)` 下沉到模块级，手动 `/summarize` 与自动 `summarize_async` 共用；手动接口拿不到锁返回 409，自动总结拿不到锁则跳过。
- **验收（全部实测通过）**：
  - XSS：属性注入 / 单引号注入 / script 标签均被正确转义；`javascript:`/`data:` 被 safeUrl 拦截
  - 并发：清缓存后同时发两请求 → A=200（生成一次）、B=409（"正在生成中"），**无重复扣费**
  - 缓存：新总结 `segments_total=73`，命中时 0.063s 返回
  - Playwright：任务卡片正常渲染、设置面板可见、0 JS 错误
  - 新生成的总结完整（8 实体、8 要点），已写入生产库
- **回滚**：`git checkout 57bdcf1^ -- app/main.py app/llm_summary.py web/index.html`

### 步骤 7b：搜索框接线（commit 0a51ac2）✅ 已完成

- **改动**：前端空处理器 → 接 `GET /api/search?q=&vid=`：300ms 防抖；ASR/OCR 结果带来源标签+时间戳+关键词高亮；点击结果跳到对应时间点（跨任务则先 select 再 seek）；清空搜索框/切 tab/切任务恢复原内容。新增 `searchActive` 模式，`renderPane()` 在搜索激活时跳过覆盖（防 SSE 实时事件冲掉搜索结果）；高亮用词先 esc 再转义正则元字符，防注入。
- **验收（全部实测通过）**：
  - 后端：`/api/search?q=AI` 全局 8 条（ASR+OCR 混合）、限定 vid 8 条
  - 前端：选中任务 73 段 → 搜索返回 8 行、8 处高亮、状态正确；点击跳转无错；清空恢复 73 段；0 JS 错误
  - XSS：恶意查询词 `<img src=x onerror=alert(1)>` 转义后高亮，无裸标签
- **回滚**：`git checkout 0a51ac2^ -- web/index.html`

### 补充修复：搜索隔离 + 实体分类统一（commit 92d2653）✅ 已完成

- **问题根因**：
  1. 搜索：步骤7b 的 `/api/search` 返回 ASR+OCR 混合，前端不传当前 tab，导致选「转写」仍混入画面文字/无法搜实体。
  2. 实体分类：两个面板数据源完全不同——中间「实体」= `entities` 表（规则抽取 `{link,term,method}`，无 company）；右侧「关键实体」= `summaries.entities`（LLM 五类 `{person,company,ai,term,tool}`）。实证 `DeepSeek` 规则侧判 term、LLM 侧判 company。
- **改动**：
  - 后端 `/api/search` 加 `src` 参数（asr/ocr/ent/all）严格隔离；`src=ent` 搜 LLM 实体（与面板同源）
  - `db.get_timeline` 新增 `llm_entities` 字段（读 summaries.entities）
  - 前端：搜索按当前 tab 传 src；中间「实体」tab 改用 `llm_entities` + 公共 `entityChip()` 渲染；抽 `ENTITY_TYPES`/`ENTITY_LABELS` 全站统一五类词表；右侧「关键实体」也用公共渲染；实体计数改为 LLM 实体数；总结生成后同步刷新中间面板
- **验收（全部实测通过）**：
  - 搜索隔离：src=asr→2条全asr、src=ocr→13条全ocr、src=ent→1条`[company] DeepSeek`、src=all→15条asr+ocr
  - 实体一致性：右侧公司chip 1 个 = 中间面板公司chip 1 个；中间类型 class 仅 `ent-company`/`ent-term`（与右侧同套）；旧规则类型 link/method 数量 0
  - Playwright：转写tab搜索只出asr、画面tab只出ocr、实体tab只出ent，0 JS 错误
- **回滚**：`git checkout 92d2653^ -- app/db.py app/main.py web/index.html`
