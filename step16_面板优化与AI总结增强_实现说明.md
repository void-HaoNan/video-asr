# Step16 面板优化与 AI 总结增强 — 实现说明

## 一、本次目标

在**不改变整体布局风格与交互逻辑**的前提下完成：

1. 任务列表显示视频标题 + 封面缩略图，对齐整齐；
2. 主流平台分享链接/文案精准解析，过滤无关参数，解析后可直接导入；
3. 统一设置图标与导入按钮的尺寸和视觉规格；
4. 修复实时文字与 UI 遮挡左侧文字的问题；
5. 视频分析完成后自动生成 AI 总结并自动呈现；实体只输出视频实际重点介绍的内容，并引入重要性评分。

---

## 二、参考方案与依据

| 方向 | 参考 | 链接 | 本次落地 |
|---|---|---|---|
| 元数据解析 | yt-dlp | https://github.com/yt-dlp/yt-dlp · https://ytdlp.org/guides/get-video-metadata | `-J --skip-download` 取 title/tags/thumbnail/duration |
| 分享文案解析 | vod-parser / parse-video / MediaFetch | https://github.com/Torres7707/vod-parser · https://github.com/wujunwei928/parse-video · https://github.com/wcfbxw/mediafetch | 清洗整段文案、还原规范链接、结构化标签 |
| 视频总结插件方法论 | dsh-bilibili-video-summary / dsh-video-insight / Video2Note | https://dshpluginhub.ai/zh/plugins/dsh-bilibili-video-summary · https://github.com/Azerz/dsh-video-insight · https://github.com/ChenAI-TGF/Video2Note | 转写 + 画面互校、结论先行、时间戳回看 |
| 实体抽取 | UIE（ACL 2022） | https://aclanthology.org/2022.acl-long.395.pdf · https://github.com/universal-ie/UIE | 固定五类 schema 约束 |
| 抑制幻觉实体 | GPT-NER（NAACL 2023） | https://arxiv.org/abs/2304.10428 · https://github.com/ShuheWang1998/GPT-NER | 生成实体必须回到转写/OCR 原文证据校验 |
| 重要性排序 | LLM-as-a-Judge 综述 | https://arxiv.org/abs/2411.15594 | 每项 0–100 评分，低分过滤、高分突出 |

> 说明：DSH 插件是 DeepSeek Harness 生态的插件，无法直接装进本 FastAPI 面板；本次借鉴其「转写+画面互校、结论先行」方法论并在本地实现。

---

## 三、改动位置与对应效果

### 1. 任务列表：标题 + 封面缩略图

| 位置 | 改动 | 效果 |
|---|---|---|
| `app/db.py:30`、`app/db.py:109-115` | `videos` 新增 `thumbnail_url / cover_path / tags / author`，旧库自动迁移 | 封面与标签可持久化，历史任务不受影响 |
| `app/metadata.py:232` `download_thumbnail()` | 抓取平台封面并落到 `work/<id>/cover.*` | 封面本地缓存，列表加载不依赖外链 |
| `app/metadata.py:256` `cover_from_video()` + `app/pipeline.py:301` | 抖音等无元数据封面时，从成片抽一帧 | 每条任务都有缩略图 |
| `app/main.py:270` `/api/videos/{vid}/cover` | 本地封面 → 按需抓取 → SVG 占位图三级回退 | 封面接口永不 404 |
| `web/index.html:180-186`、`web/index.html:600-611` | `.job` 改为 68px 封面 + 右侧文字栅格；模板插入 `<img>` | 标题两行截断、封面 68×40、操作按钮统一对齐；左栏默认宽度不变 |
| `app/main.py:86` 创建接口 | 解析结果（标题、标签、封面）在任务创建时一次入库 | 新任务一出现即显示可读标题与封面 |

### 2. 分享链接精准解析与直接导入

| 位置 | 改动 | 效果 |
|---|---|---|
| `app/metadata.py:69` `clean_share_text()` | 从整段分享文案提取 URL、正文标题、`#标签` | 抖音/微博等「口令式文案」可直接粘贴 |
| `app/metadata.py:106` `normalize_url()` | 去 `utm_* / spm_id_from / vd_source / share_*` 等；B站重建 `BV` 规范链接、YouTube 只留 `v`、抖音重建 `/video/<id>` | 不再把跟踪参数传给下载器 |
| `app/metadata.py:194` `parse()` | yt-dlp `-J` 取平台标题/标签/作者/时长/封面；失败时降级文案解析 | 标题与标签来自平台，不是裸 URL |
| `app/main.py:75` `/api/parse` + `web/index.html:876` `previewLink()` | 粘贴即解析：自动替换成规范链接，输入框 placeholder/title 显示识别到的标题与标签 | 导入无需手动二次编辑 |
| `web/index.html:651-656` `render()` | 解析出的标签在中间栏阶段行下方以 chip 呈现 | 标签可见、可核对 |

### 3. 设置图标与导入按钮视觉统一

| 位置 | 改动 | 效果 |
|---|---|---|
| `web/index.html:23` | 新增 `--ctrl-h:36px; --ctrl-r:10px` | 统一高度/圆角令牌 |
| `web/index.html:103-118` | `#url`、顶栏 `.btn`、`.icon-btn` 同高 36px；图标 17px | 实测导入按钮 78×36、设置图标 36×36，视觉等高、基线对齐 |
| `web/index.html:66-71` / `web/index.html:322` | 新增 `i-download` 矢量图标并用于导入按钮 | 导入与设置均为 SVG 图标，DPI/主题自适应 |

### 4. 实时文字与遮挡修复

| 位置 | 改动 | 效果 |
|---|---|---|
| `web/index.html:217-225` | `#stage` 改 flex，`#stageText` 可省略；新增 `.live-badge[hidden]{display:none}` | 修复「未选择视频●实时」常驻并压住左侧文字的问题 |
| `web/index.html:234`、`web/index.html:240-245` | 转写行改 `grid: 52px minmax(0,1fr)`，`#pane` 禁横向溢出，`.txt{min-width:0;overflow-wrap:anywhere}` | 长句/英文专名不再撑开中栏、不侵入左侧任务列表 |
| `web/index.html:221-225` | 标签 chip 单行省略、最多显示 6 个 | 标签不顶到播放器/阶段行之外 |

### 5. AI 总结自动化 + 实体证据校验 + 重要性评分（核心）

| 位置 | 改动 | 效果 |
|---|---|---|
| `app/pipeline.py:395-421` | 任务完成后后台线程自动生成总结；发布 `summary: running/done/failed/skipped` 事件；SSE 保持到总结终态 | 分析完成即自动总结，流式通知前端 |
| `app/main.py:202-248` | SSE `done` 后不立即断开；已完成任务的总结终态补发；300s 超时释放 | 断线/晚连接也能拿到总结状态 |
| `web/index.html:720-748`、`web/index.html:743` | `onDone()` 显示「生成中」；`watchSummary()` 3s 兜底轮询；`onSummary()` 收到终态自动渲染并关闭流 | 无需点击「生成」，总结完成后自动呈现 |
| `app/llm_summary.py:17-43` | 新 SYSTEM_PROMPT：固定五类 schema、必须给 `evidence`、没介绍就不输出、每项 `score` | 只输出视频实际重点介绍的公司/人物/AI/术语/工具 |
| `app/llm_summary.py:218-224` `_in_source()` | self-verification：实体名或原文证据必须出现在转写/OCR 中 | 模型凭常识编出的名字被丢弃 |
| `app/llm_summary.py:19-20`、`app/llm_summary.py:263-290` | 实体 ≥50、要点 ≥45 才保留；按分数排序；实体上限 12 | 次要信息被过滤，重要信息置顶 |
| `app/llm_summary.py:173-206` `_parse_llm_json()` | JSON 容错解析 + 截断补齐 + 一次重试 | 降低长总结返回截断导致的失败 |
| `app/db.py:73`、`app/db.py:291-307` | `summaries.scoring` 保存阈值与丢弃数 | 评分规则可追溯 |
| `web/index.html:289-294`、`web/index.html:804-850` | 分数徽标（≥85 绿/≥70 蓝/其余灰）、实体 chip 内显分数、按分数排序、底部规则说明 | 重要信息一眼可见，来源可 hover 查看原文证据 |

---

## 四、验收记录（本地实测）

- 分享文案：`看看这个 https://www.bilibili.com/video/BV1KV4y1z7mD/?spm_id_from=333.999&vd_source=abc #AI工具 #大模型`
  → `source=https://www.bilibili.com/video/BV1KV4y1z7mD`，标题「看看这个 很厉害」，标签含 `AI工具/大模型`，封面 HTTP 200 JPEG 153 KB。
- 任务列表：缩略图 68×40，标题两行；1440 / 1024 / 768 三档视口横向溢出均为 0，控制台 0 错误。
- 顶栏控件：导入按钮 78×36，设置图标 36×36，高度一致。
- 实时徽标：`hidden` 状态下 `is_hidden()==true`，不再压住「未选择视频」。
- 自动总结：新建本地任务后未人工点击生成，面板自动从「生成中」变为 `deepseek-flash · AI 生成` 并显示概要。
- 评分与证据校验：重跑总结得到 `Claude 90 / 做梦 90 / Anthropic 88 / DSH World 80`，`dropped=1`（未通过原文验证被丢弃）；`person` 类为空，因为视频未重点介绍人物。

## 五、使用方式

- 直接粘贴分享链接或整段分享文案 → 输入框自动变为规范链接 → 点击「导入」。
- 任务完成后右侧「AI 总结」自动刷新；每个分数代表重要度，鼠标悬停实体可看到原文证据。
- 需要重算时点击总结面板右上角「生成」；设置里可关闭「任务完成后自动总结」或「联网检索背景资料」。
