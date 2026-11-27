# 功能完整性与实现漏洞评估

> 评估对象：`D:\video-asr`（FastAPI + SQLite + 单页 HTML）
> 评估方式：逐文件静态审计（main/db/pipeline/worker/control/events/llm_summary/metadata/websearch/secretbox/asr_backends/ocr_frames/web/index.html），并用运行中的服务做接口实测
> 评估时间：2026-11-27
> 说明：本报告只做评估，未改动任何代码。每项漏洞均给出文件行号、触发条件、后果、修复建议与验证方式。

---

## 一、总体结论

| 维度 | 评级 | 一句话结论 |
|---|---|---|
| 核心功能完整性 | ⚠️ 基本完整但有断点 | 转写/分离/OCR/总结/搜索主链路可用，**搜索框前端未接线**、**"断点续传"实为全量重跑** |
| 模块接口与数据流 | ⚠️ 大体自洽 | DB 参数绑定规范、SSE 补发设计周全；但**提交无去重**、**事件 seq 在 clear 后重置** |
| 异常与边界处理 | ⚠️ 偏弱 | 外部调用**零重试**、**总结超时前端永久等待**、删除任务无法真正中断 |
| 安全性 | ⚠️ 有真实攻击面 | **esc 不转引号导致属性注入**、**封面 URL 可 SSRF**、**javascript: 链接**、**API Key 静默降级明文** |
| 性能与稳定性 | ⚠️ 单机可用 | 单 worker 串行、模型缓存无淘汰、存储无清理；本地单用户下可接受 |

**定性**：功能链路已打通，但这是一个「能跑通 happy path」的工具，距离「异常也正确」还差一层。最该先修的是 2 个 P0（数据丢失/重复）和 3 个 P1（搜索失效、XSS、总结卡死）。

---

## 二、核心功能实现核对表

| 功能 | 状态 | 说明 |
|---|---|---|
| 视频下载（yt-dlp/抖音浏览器截获/本地文件） | ✅ 已实现 | `pipeline.py:79-159` |
| 时长探测 + 2 小时确认闸门 | ✅ 已实现 | `pipeline.py:307-309`，`main.py:113-126` |
| ASR 转写（本地 faster-whisper / 豆包） | ✅ 已实现 | `asr_backends.py:58-132` |
| 实时逐段推送（SSE + 断线补发） | ✅ 已实现 | `events.py` + `main.py:201-259` + `index.html:651-789` |
| 说话人分离与回填 | ✅ 已实现 | `pipeline.py:176-207,346-360` |
| OCR 画面文字（任务级开关） | ✅ 已实现 | `pipeline.py:362-376` |
| 实体抽取 + LLM 重要性评分 + 证据校验 | ✅ 已实现 | `pipeline.py:223-270`，`llm_summary.py:218-331` |
| 完成后自动生成 AI 总结 | ✅ 已实现 | `pipeline.py:394-421` |
| 联网搜索（Bing） | ✅ 已实现 | `websearch.py` + `main.py:344-347` |
| 任务暂停/继续/删除/OCR 切换 | ✅ 已实现 | `control.py` + `main.py:133-177` |
| 分享文案解析与规范链接 | ✅ 已实现 | `metadata.py:69-153` |
| 封面缩略图（缓存+抽帧+占位） | ✅ 已实现 | `metadata.py:232-271` + `main.py:270-291` |
| **转写/画面文字搜索框** | ❌ **未接线** | `index.html:863` 是空函数 `()=>{}`，后端 `/api/search` 已实现但前端从未调用 |
| **中断任务"断点续传"** | ❌ **名不副实** | `main.py:118-121` 重试后全量重跑，`pipeline.py:317` 还会清空已有段落 |
| 任务失败后重试 | ❌ 无入口 | `main.py:122-126` 非 `interrupted/awaiting_confirm` 状态返回 400，前端 banner 也不显示 |

---

## 三、漏洞清单（按严重程度分级）

### 🔴 P0 — 严重（已确认，建议立即修复）

#### V01 重试路径清空已完成转写结果，造成数据净损失
- **位置**：`app/pipeline.py:317`（`db.clear_results(vid)`）；`app/main.py:113-126`（`proceed`）；`web/index.html:593`（文案"可从断点继续"）
- **影响范围**：所有 `awaiting_confirm`（>2 小时视频）与 `interrupted`（服务重启）任务的重试
- **触发条件**：任务转写到一半 → 服务重启/确认闸门 → 用户点"重试/继续" → 若二次处理在下载后的任一阶段失败
- **后果**：`clear_results` 在转写前无条件执行，旧的完整段落被删除；若新一轮转写中途失败，用户得到的是**不完整的段落 + 旧数据已丢失**。同时"可从断点继续"的承诺与实现矛盾，用户信任受损
- **修复建议**：
  1. 短期：`clear_results` 前把已有段落备份到临时表，新结果成功落库后再删备份；失败则回滚
  2. 中期：`interrupted` 任务应避免从 download 重来——增加"跳过下载"参数，直接复用 `video_path`，并按 `segments_since` 做增量转写
  3. 文案改为"将重新处理"，或实现真正的断点续传
- **验证方式**：造一个已转写 10 段的任务 → 手动改 DB 状态为 `interrupted` → 点重试 → 让 ASR 失败（临时改坏模型路径）→ 检查 `segments` 表是否仍保有原 10 段

#### V02 重复提交无去重（已实测确认）
- **位置**：`app/main.py:86-110`（`create`）；`app/db.py:122-130`（`create_video` 无唯一约束）
- **影响范围**：所有导入入口（面板、未来的浏览器插件、API 直调）
- **触发条件**：同一链接/分享文案提交两次；浏览器双击、网络重试、插件重复推送
- **实测**：同 URL 连续 POST 两次 → 得到 `94942dbe9cd1` 与 `fb6dcb0d8a05` 两个不同任务 ID，各自独立下载、转写、总结
- **后果**：算力翻倍、LLM 费用重复扣、磁盘重复占用、同一视频结果分散在两个 ID；也无"已在队列中"的提示
- **修复建议**：给 `videos.source` 加唯一索引；`create` 先按规范化 URL 查重，存在则从 `pending/processing/downlogging/awaiting_confirm` 中直接返回已有 ID 并提示"已在处理"；`force=true` 时走强制重建分支（显式删除旧结果）
- **验证方式**：同一 URL POST 两次 → 断言两次返回相同 `id`；`force=true` 时返回新 ID

---

### 🟠 P1 — 高（影响核心体验或存在安全面）

#### V03 搜索框前端完全未接线（用户可见功能缺失）
- **位置**：`web/index.html:408`（搜索框 DOM）与 `web/index.html:863`（`addEventListener("input",()=>{})` 空函数）
- **后端**：`main.py:294-308` 的 `/api/search?q=&vid=` 已完整实现（ASR+OCR 联合 LIKE 查询）
- **触发条件**：任何用户在搜索框输入关键词
- **后果**：界面有输入框但输入无任何反应，用户认为搜索功能损坏。这是"界面承诺了功能但没接上"的硬伤
- **修复建议**：绑定 `input` 事件做 300ms 防抖 → 调 `/api/search?q=...&vid=current` → 在 `#pane` 展示结果并点击 `seek(t)`；或若确定不做该功能则移除搜索框
- **验证方式**：在搜索框输入转写里存在的词 → 出现结果列表 → 点击能跳转播放位置

#### V04 `esc()` 不转义引号，属性注入/XSS
- **位置**：`web/index.html:434`（`esc` 只替换 `<>&`）；危险使用点：`:567`、`:570`（`title/aria-label` 双引号属性）、`:823`（实体 `title`）、`:833`（`href`）
- **影响范围**：视频标题（来自 yt-dlp 元数据/分享文案，用户可控）、联网搜索来源 URL（第三方可控）、LLM 输出的实体上下文
- **触发条件**：构造标题 `x" onmouseover="alert(1)//` 的视频，或 Bing 返回带引号的 URL
- **后果**：闭合属性注入事件处理器执行任意 JS；本地单用户下危害有限，但属于真实可利用的注入面，且数据源是外部内容
- **修复建议**：`esc` 增加 `"`→`&quot;`、`'`→`&#39;`、`` ` ``→`&#96;`；`href` 单独做 URL scheme 白名单（只允许 http/https）
- **验证方式**：把某任务 title 改为 `a" onmouseover="window.__x=1` → 刷新 → 检查 `window.__x` 是否为 1；修复后应为 undefined

#### V05 自动总结耗时 >180 秒时前端永久停在"生成中"
- **位置**：`web/index.html:720-732`（`watchSummary` 60 次 × 3s = 180s 上限）；`main.py:238`（SSE deadline 300s）；`pipeline.py:403-418`（总结后台线程，LLM timeout 180s + 一次重试 = 最长 360s）
- **触发条件**：长视频总结、LLM 服务慢/重试、网络拥塞，导致总结总耗时超过 180s
- **后果**：轮询在 180s 后停止（`tries>60`），SSE 也可能因 `events.clear` 拿不到终态 → 面板永远显示"AI 正在生成总结…"，**但总结其实已成功落库**。用户只能刷新页面才看到结果
- **修复建议**：轮询上限改为按状态判断而非固定次数（如总时长 15 分钟或直到 `done/failed`）；SSE `summary` 终态在 `events.clear` 前确保送达（参考 V07）；给前端加"查看进度"提示
- **验证方式**：mock LLM 延迟 200s → 观察面板是否在 200s 时自动显示结果（修复前会卡住）

#### V06 外部调用全部零重试
- **位置**：`llm_summary.py:83-93`（`_call_llm` 单次 `urlopen`）；`pipeline.py:79-97`（`download_generic` 单次 yt-dlp）；`websearch.py:13-16`（单次请求）；`asr_backends.py:142-153`（豆包单次 POST，仅轮询阶段有重试）
- **触发条件**：网络抖动、HTTP 429/5xx、Bing 限流、yt-dlp 瞬时失败
- **后果**：可恢复的临时故障直接导致任务 `failed` 或总结失败；用户必须手动重试且（对 failed 任务）连重试入口都没有（见 V07）
- **修复建议**：统一 `retry(fn, attempts=3, backoff=[1,4,10])` 工具，对 429/5xx/超时重试；`llm_summary` 已有一次重试但无退避且不在 `_call_llm` 层，建议上移；下载失败自动重试 1 次再报
- **验证方式**：用 mock server 前两次返回 503、第三次成功 → 断言任务最终成功而非 failed

#### V07 失败任务无重试入口 + SSE 终态事件在 clear 后丢失
- **位置**：`main.py:122-126`（`proceed` 只接受 `interrupted/awaiting_confirm`）；`web/index.html:590-594`（banner 只在 `awaiting_confirm/interrupted` 显示）；`events.py:68-72`（`clear` 删除 `_seq` 与 `_recent`）
- **触发条件**：任务因下载失败/ASR 报错变为 `failed`；或总结完成后客户端才重连
- **后果**：
  1. `failed` 任务用户只能删除重建，无法原任务重试
  2. `events.clear(vid)` 重置 `_seq` 为 0，前端 `lastSeq` 仍是旧值（如 50），重连时 `after=50` 会把新的 seq=1,2 全部过滤 → 漏事件
  3. `remove` 里 `publish(deleted)` 后立即 `clear`，重连客户端拿不到 deleted 事件
- **修复建议**：`proceed` 接受 `failed` 状态（清 error、置 pending、重新 submit）；banner 增加 failed 分支；`events.clear` 保留 `_seq`（只清 `_recent`），或提供 `clear_recent_keep_seq`；`deleted` 事件改为 clear 之后再 publish
- **验证方式**：失败任务点重试能重新入队；总结完成后 5s 重连 SSE 仍能收到终态

#### V08 单 worker 串行，长任务阻塞整个队列
- **位置**：`worker.py:16-40`（单线程 `_loop` + 单一 `queue.Queue`）
- **触发条件**：一个 2 小时视频或卡住的下载/ASR 正在处理时提交新任务
- **后果**：所有后续任务排队无进展；`awaiting_confirm` 虽不占用 worker（直接 return），但长视频处理期间用户体验为"提交后毫无反应"
- **修复建议**：短期在提交时明确显示队列位置（`list_videos` 已返回 `queue`）与预计等待；中期将 worker 改为可配置并发数（至少把 LLM 总结独立线程池已完成，下载/ASR 可分离）；为 subprocess 增加总超时与硬取消
- **验证方式**：提交一个长任务后再提交短任务 → 观察队列反馈是否清晰（当前无）

---

### 🟡 P2 — 中低（加固项，可排期处理）

| 编号 | 漏洞 | 位置 | 触发/后果 | 修复要点 |
|---|---|---|---|---|
| V09 | API Key 加密静默降级明文 | `secretbox.py:53-56,65-70`；`db.py:277-285` | 非 Windows / DPAPI 失败时原样存明文，`get_settings` 掩码后用户看不出未加密 | `seal` 失败要抛错或返回状态标记；`get_settings` 增加 `encrypted: bool` 字段 |
| V10 | 封面 URL 可 SSRF | `metadata.py:232-253`；`main.py:280-285` | `thumbnail_url` 来自 yt-dlp 元数据（外部可控），无 host 白名单；指向内网地址时服务端发起请求 | 校验 scheme=http/https，拒绝私有网段/回环地址；限制响应大小与 Content-Type 白名单 |
| V11 | `javascript:` 链接注入 | `index.html:833` | 联网搜索来源 URL 用 `esc` 后直接进 `href`；`javascript:...` 点击即执行 | URL scheme 白名单，非 http(s) 不渲染为 `<a>` |
| V12 | 模型缓存无上限/无淘汰 | `asr_backends.py:54-55,81-88` | 切换 model/device 时旧模型常驻显存，多次切换 OOM | LRU 上限（如 2 个），切换前释放旧模型 |
| V13 | 删除运行中任务无法真正中断 | `main.py:165-177`；`pipeline.py` 检查点 | 删除只删 DB + 协作标志；`extract_audio`/下载等长阻塞调用内无检查点，继续跑完 | 保存 `Popen` 句柄，删除时 `terminate()`；检查点加密 |
| V14 | 配置路径硬编码 | `config.json:43-45` | `D:/video-asr/...` 绝对路径，换目录/换机失效 | 改相对路径并以 `BASE` 为根解析 |
| V15 | 前端双轮询重叠 | `index.html:596-598` 与 `:895-896` | 2s 与 4s 两个 `setInterval` 同时调 `loadList`，请求翻倍 | 统一为单一可调速定时器 |
| V16 | 存储无清理 | `pipeline.py:280,372` 等 | `work/{vid}` 下 source/audio/frames/result.json 永久保留，磁盘无限增长 | 完成后按 `keep_frames` 清理中间文件；提供"清理已删除任务文件"入口 |
| V17 | 异常只用 `traceback.print_exc()` | `worker.py:38`、`asr_backends.py:118,268` | 日志只在启动窗口，关闭即丢失，多任务无 vid 关联 | 结构化 `logging` + 文件轮转 + vid 上下文（step17 已列为 P1 工程项） |
| V18 | 列表无分页 | `db.py:148-161` | 固定 `LIMIT 100`，任务多了看不到旧记录 | 加分页参数与前端"加载更多" |
| V19 | 说话人回填按数组下标匹配 | `index.html:696` | `speakers[i]` 按 `idx===i` 查找，段落被删除/idx 不连续时错配 | 事件里传 `{idx, speaker}` 显式映射 |

---

## 四、修复优先级与路线

| 顺序 | 修复项 | 理由 | 预估 |
|---|---|---|---|
| 1 | V01 重试清空数据 + V02 重复提交 | 直接造成数据丢失与重复扣费，且已实测复现 | 半天 |
| 2 | V03 搜索框接线 + V07 failed 重试入口 | 用户可见的"功能存在但不能用"，修复成本极低 | 半天 |
| 3 | V04 XSS + V11 javascript 链接 + V10 SSRF | 安全面，外部数据可控，一次性加固 | 半天 |
| 4 | V05 总结卡死 + V06 重试机制 | 提升核心功能（AI 总结）在异常下的可靠性 | 1 天 |
| 5 | V08 队列可观测 + V12~V19 加固 | 稳定性与可维护性，可随版本迭代 | 排期 |

---

## 五、验证方式总表

| 类别 | 方法 |
|---|---|
| 去重 | `POST /api/videos` 同 URL 两次 → 断言同 ID |
| 重试不丢数据 | 制造 interrupted + 二次失败 → 查 `segments` 表原数据仍在 |
| 搜索 | 前端输入关键词 → 出结果 → 点击 seek |
| XSS/注入 | 任务标题设为 `a" onmouseover="window.__x=1` → 刷新检查 `window.__x` |
| SSRF | 封面 URL 设为 `http://127.0.0.1:8000/...` → 断言被拒绝 |
| 总结超时 | mock LLM 延迟 200s → 断言面板自动显示结果 |
| 重试机制 | mock 前两次 503 → 断言任务最终成功 |
| SSE 终态 | 总结完成后重连 `/events?after=旧值` → 断言仍收到 done |
| 失败重试 | 让任务 failed → 前端出现重试按钮 → 点击后重新入队 |
| 队列反馈 | 长任务+短任务 → 断言界面显示队列位置/等待 |

---

## 六、说明

- 本次为**纯评估**，未修改任何代码；实测产生的测试任务已全部删除。
- 服务仍运行在 `http://127.0.0.1:8000`，绑定 `127.0.0.1`（`run_server.py:6`），未暴露到局域网——这是当前无鉴权场景下的重要防护，部署时必须保留。
- 本报告与 `step17_成熟度评估与改进路线图.md` 的关系：step17 偏工程化（git/依赖/日志/测试/CI），本报告偏功能正确性与实现漏洞，两者互补。
