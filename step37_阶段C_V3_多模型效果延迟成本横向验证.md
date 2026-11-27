# step37 阶段 C V-3：千问官方 API 多模型效果 / 延迟 / 成本横向验证

日期：2026-11-27（跨 11-28 凌晨完成压测）
范围：用用户提供的千问官方 API Key，对 6 个候选视觉模型跑同一套纠错样本，补齐 step36 留下的「P99 延迟」「成本」两个未判定门槛，并检验 v2 提示词是否只对单个模型有效。
性质：**独立验证实验**。未改 `app/`、未改 `web/`、未改生产数据、未实现 `ocr_provider`、未接入流水线、未新增设置项。

---

## 一、结论先行

| 问题 | 结论 |
|---|---|
| Key 是否可用 | ✅ 在 `dashscope.aliyuncs.com/compatible-mode/v1` 鉴权通过，`/models` 返回 191 个模型 ID（含第三方托管模型）；7 个候选探测全部支持 base64 图片输入 |
| 成本门槛 | ✅ **本次补齐**。6 个模型单帧 0.00042–0.00446 元，全部远低于 0.01 元门槛；三轮实验合计约 **0.67 元**（按官方公开原价估算） |
| P99 延迟门槛 | ⚠️ 分模型：50 帧压测下 `qwen3-omni-flash` 1.205s、`qwen3.5-ocr` 1.057s 达标；效果最好的 `qwen3.8-omni-flash` **7.77s 未达标** |
| 最重要的发现 | **v2 提示词确实对单个模型过拟合**。同一套 v2 在 step36 的 SiliconFlow `Qwen3-VL-8B-Instruct` 上是 100% 准确 / 0% 误纠，换到千问官方 6 个新模型后有 5 个出现误纠（最高 57.14%） |
| 提示词能否修好 | **只能修一部分**。收紧边界后的 v3 仅让 `qwen3-omni-flash` 误纠 28.57%→0%（代价是准确率 100%→83.33%）；`qwen3-vl-plus`、`qwen3.5-ocr` 完全无改善 |
| 是否接入生产 | **仍然否**。唯一五项门槛全过的是 `qwen3-omni-flash + v3`，但准确率只有 83.33%（5/6，仅高门槛 1 条），且 v3 属于同集调参、样本仍来自单一视频 |

**一句话**：选型比调参更关键；成本已证明不是障碍，卡点变成了「模型保守性」和「思考模型的长尾延迟」。

---

## 二、凭据核验与安全处理

- 实测鉴权端点：`https://dashscope.aliyuncs.com/compatible-mode/v1`（阿里云百炼 OpenAI 兼容模式）；`/v1` 返回 404，`api.siliconflow.cn/v1` 用该 Key 返回 401，确认不是 SiliconFlow Key。
- `/models` 返回 191 个 ID，其中视觉相关候选：`qwen3-vl-plus`、`qwen-vl-ocr`、`qwen-vl-ocr-2025-11-20`、`qwen3.5-ocr`、`qwen3-omni-flash`、`qwen3.5-omni-flash`、`qwen3.8-omni-flash` 等。
- **Key 全程只通过进程环境变量 `QWEN_API_KEY` 传递**：没有写入任何文件、没有写入报告、没有写入 Git、没有打印。脚本 `vlm_model_benchmark.py` 显式记录 `key_value_recorded: false`，并有离线回归断言源码中不含密钥字面量。
- 生产配置 `data/app.db` 的 `settings` 未改动，仍指向用户原先的 SiliconFlow 配置；实验前后 `segments` 哈希一致。
- ⚠️ **该 Key 已明文出现在聊天记录中，建议本轮结束后在百炼控制台轮换**，后续统一用环境变量提供。

---

## 三、成本口径（step36 的「未判定」已补齐）

价格表：`tests/vlm_model_prices.json`，来源 [阿里云百炼官方《模型调用价格》](https://help.aliyun.com/zh/model-studio/model-pricing)，核验日期 2026-11-27，取**华北2（北京）/中国内地公开原价**（元/百万 Token）：

| 模型 | 输入 | 输出 | 备注 |
|---|---:|---:|---|
| `qwen3-vl-plus` | 1 元 | 10 元 | `0<Token≤32K` 档；本实验单帧 1–2K token 固定落此档 |
| `qwen3.5-ocr` | 0.5 元 | 2 元 | 无阶梯 |
| `qwen-vl-ocr` / `-2025-11-20` | 0.3 元 | 0.5 元 | 无阶梯 |
| `qwen3.8-omni-flash` | 0.8 元 | 2.7 元 | 中国内地，缓存命中输入 0.1；reasoning token 计入输出 |
| `qwen3.5-omni-flash` | 2.2 元 | 13.3 元 | 文本/图片/视频输入同价；输出取「文本（多模态输入）」 |
| `qwen3-omni-flash` | 文本 1.8 / 图片 3.3 元 | 12.7 元 | **分模态计价**，按 `usage.prompt_tokens_details` 拆分 |

计算公式：`cost = 输入单价 × prompt_tokens / 1e6 + 输出单价 × completion_tokens / 1e6`；分模态模型按 `text_tokens` / `image_tokens` 分别计价。

> 这是**按官方公开原价 × 实测 token 的估算**，不是账单实测。未计入免费额度、活动折扣、Batch 半价；实际扣费以百炼控制台账单为准。API 响应的 `usage` 不含费用字段，脚本不编造数值；价格表未收录的模型返回 `null`。

---

## 四、实验设计

脚本：`tests/vlm_model_benchmark.py`，复用 step36 的 13 条人工标注样本、帧目录、v2 提示词与判定逻辑，避免另起炉灶自证。

- **质量实验**：6 模型 × 13 条 = 78 次/轮，共两轮（v2、v3）= 156 次。
- **延迟压测**：从现有 96 张帧均匀取 50 张，3 个候选模型 × 50 帧 = 150 次，使用与质量实验相同的 system prompt 与图片输入规模。
- **v3 提示词**：在 v2 基础上补 4 条硬约束——命令符号前缀（`/`、`$`）一律不改；evidence 必须与 original/suggested 指向同一专名；不得把短语替换成画面无关文字；不确定时零改动。
- 三轮合计 306 次模型调用，0 次调用失败，生产转写哈希前后一致。

---

## 五、效果结果

### v2（step36 原提示词，13 条/模型）

| 模型 | 纠错准确率 | 误纠率 | P50 | P99(13) | 单帧成本 |
|---|---:|---:|---:|---:|---:|
| `qwen3-vl-plus` | 100% | **28.57%** | 1.714s | 2.392s | 0.001733 元 |
| `qwen3.5-ocr` | 100% | **14.29%** | 0.840s | 0.993s | 0.000780 元 |
| `qwen-vl-ocr` | **0%** | 0% | 0.717s | 1.649s | 0.000420 元 |
| `qwen3.8-omni-flash` | **100%** | **0%** | 2.915s | 5.570s | 0.001617 元 |
| `qwen3.5-omni-flash` | 100% | **57.14%** | 0.753s | 1.070s | 0.003605 元 |
| `qwen3-omni-flash` | 100% | **28.57%** | 1.004s | 1.171s | 0.004219 元 |

### v3（收紧边界后）

| 模型 | 纠错准确率 | 误纠率 | P50 | 单帧成本 | 相比 v2 |
|---|---:|---:|---:|---:|---|
| `qwen3-vl-plus` | 100% | 28.57% | 1.743s | 0.001897 元 | 无改善 |
| `qwen3.5-ocr` | 100% | 14.29% | 0.883s | 0.000859 元 | 无改善 |
| `qwen-vl-ocr` | 0% | 0% | 0.633s | 0.000468 元 | 无改善 |
| `qwen3.8-omni-flash` | 100% | 0% | 2.962s | 0.001692 元 | 保持满分 |
| `qwen3.5-omni-flash` | 100% | 42.86% | 0.769s | 0.003854 元 | 略降（57.14→42.86） |
| `qwen3-omni-flash` | **83.33%** | **0%** | 0.793s | 0.004461 元 | 误纠清零，但漏纠 1 条 |

### 误纠逐条归因（不是判定脚本误判）

- `keep-03 compact → /compact`：4 个模型都犯。v3 已明写「画面写 `/compact` 而 ASR 写 `compact` 时保持原文」，但 `qwen3-vl-plus`、`qwen3.5-ocr` **依然照改**，evidence 直接写 `$ /compact` —— 属模型不遵循约束，不是提示词没说清。
- `qwen3-vl-plus` 的 `keep-04`：把 `tidy` 改成画面里无关项目名 `mygo-checkin`。
- `qwen3.5-omni-flash` 最严重：负对照 `ctrl-01` 把 `Cloud Code` 改成 `CLOUD CODE`，evidence 却是画面装饰字 `CARPE D'EM`；`ctrl-02` 建议 `CodeCodeDSH`、evidence `CARPE DIEM`。**证据编造**，保守性完全失效。
- `qwen3-omni-flash` 的 v2 误纠 `keep-05`：`Agent → Agent`（原样却判 should_change=true），属自相矛盾的输出，v3 修掉了。
- `qwen-vl-ocr` 6 条应纠错全返回 `should_change=false`：它是纯 OCR 模型，不做纠错决策。便宜、快、零误纠，但**不适用本任务**。

**修正本轮早期判断**：最初以为误纠主要是「v2 边界歧义」，v3 对照证明只有 `qwen3-omni-flash` 属于这一类；其余是模型自身的指令遵循差异。

---

## 六、50 帧延迟压测（v3）

| 模型 | P50 | P90 | P99 | 失败 | 单帧成本 | P99 门槛 |
|---|---:|---:|---:|---:|---:|---|
| `qwen3.8-omni-flash` | 2.600s | 3.626s | **7.770s** | 0/50 | 0.001585 元 | ❌ |
| `qwen3-omni-flash` | 0.789s | 1.035s | **1.205s** | 0/50 | 0.004331 元 | ✅ |
| `qwen3.5-ocr` | 0.730s | 0.871s | **1.057s** | 0/50 | 0.000819 元 | ✅ |

> n=50 时 P99 取排序后第 49 个值（≈ 最大值），仍受单次最慢请求影响，但比 step36 的 n=13 可信得多。

**长尾根因已定位**：`qwen3.8-omni-flash` 是思考模型，慢帧的 `completion_tokens_details.reasoning_tokens` 显著膨胀——最慢 `f_00087.jpg` 7.77s / 433 个 reasoning token，次慢 `f_00041.jpg` 5.00s / 204 个；快帧只有几十个。另外两个模型无 reasoning token，延迟稳定在 1s 上下。

因此 step36 里「一次冷启动 11.2s 打穿 P99」的猜测**不成立**：换到千问官方后，长尾是思考链长度造成的稳定现象，不是冷启动噪声。

---

## 七、五门槛判定矩阵（v3 + 50 帧压测）

| 模型 | 准确率 ≥80% | 误纠 ≤5% | 失败 ≤1% | P99 ≤5s | 单帧 ≤0.01 元 | 全部通过 |
|---|---|---|---|---|---|---|
| `qwen3.8-omni-flash` | ✅ 100% | ✅ 0% | ✅ 0% | ❌ 7.77s | ✅ 0.0016 | ❌ |
| `qwen3-omni-flash` | ✅ 83.33% | ✅ 0% | ✅ 0% | ✅ 1.205s | ✅ 0.0043 | **✅（勉强）** |
| `qwen3.5-ocr` | ✅ 100% | ❌ 14.29% | ✅ 0% | ✅ 1.057s | ✅ 0.0008 | ❌ |
| `qwen3-vl-plus` | ✅ 100% | ❌ 28.57% | ✅ 0% | 未压测 | ✅ 0.0019 | ❌ |
| `qwen3.5-omni-flash` | ✅ 100% | ❌ 42.86% | ✅ 0% | 未压测 | ✅ 0.0039 | ❌ |
| `qwen-vl-ocr` | ❌ 0% | ✅ 0% | ✅ 0% | 未压测 | ✅ 0.0005 | ❌ |

**成本门槛全部通过**（最贵的 `qwen3-omni-flash` 也只有 0.0043 元/帧，门槛的 43%）。三轮实验按公开单价估算合计约 **0.67 元**：v2 质量 0.161 元、v3 质量 0.172 元、50 帧压测 0.337 元。

---

## 八、为什么仍然不接入生产

1. **v3 是同集调参**：提示词是在看过同一批 13 条样本的失败后改的，只能证明「这类误纠可以被修掉」，不能当作泛化能力证明。
2. **全达标模型太脆弱**：`qwen3-omni-flash` 准确率 83.33% 只比门槛高 1 条样本，任何新样本漏纠都会跌破。
3. **效果最好的模型延迟不达标**：`qwen3.8-omni-flash` 100%/0% 但 P99 7.77s，且长尾来自思考链，需要额外工程手段（关闭 thinking / 限制 thinking_budget / 超时回退 RapidOCR）。
4. **样本仍单一**：全部来自同一个 AI 学习视频、同一类专名错误，未覆盖 step25 的游戏名、中英混排 UI、代码文件名。
5. **成本是估算**：官方公开原价 × token，未与后台账单核对（API `usage` 不含费用字段）。

按 step27「全部门槛满足才落地」的原则，本轮结论仍是：**继续做 V-3 收尾，不做 P2 接入。**

---

## 九、下一步（按优先级，一次一项）

1. **补独立 holdout 样本**：从现有 96 张帧另挑 10–15 条（含游戏名/中英混排），人工审定基线，用 v2/v3 各跑一次，验证 v3 不是对 13 条样本过拟合。
2. **关闭思考链实验**：对 `qwen3.8-omni-flash` 传 `enable_thinking:false` 或限制 `thinking_budget`，在 holdout 上复测效果与 P99；若 100%/0% 能保持且 P99 ≤5s，它就是首选模型。
3. **账单校准**：在百炼控制台核对本轮约 0.67 元的估算值，回填真实单价。
4. **以上达标后再进 P2**：实现 `app/ocr_provider.py`、保守纠错链、设置面板分区与「关闭 VLM 后功能等价」验收。
5. 在此之前**不实现 provider、不改主流程、不默认开启**；本轮脚本与样本独立存在，随时可删。

---

## 十、可重复执行的命令

```bash
# 零费用自检：校验价格表、样本、帧映射，不联网、不读 Key
.venv\Scripts\python.exe tests\vlm_model_benchmark.py --offline

# 质量实验（需环境变量 QWEN_API_KEY，会产生少量费用）
set QWEN_API_KEY=<你的Key>
.venv\Scripts\python.exe tests\vlm_model_benchmark.py --phase quality --prompt-variant v2
.venv\Scripts\python.exe tests\vlm_model_benchmark.py --phase quality --prompt-variant v3

# 50 帧延迟压测
.venv\Scripts\python.exe tests\vlm_model_benchmark.py --phase latency --prompt-variant v3 ^
  --latency-models qwen3.8-omni-flash,qwen3-omni-flash,qwen3.5-ocr --latency-frames 50

# 价格表更新后用当前单价重算已有报告成本，不重新调用模型
.venv\Scripts\python.exe tests\vlm_model_benchmark.py --reanalyze <报告路径>

# 全量离线回归（33 项）
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

**原始报告**（含每次调用的输出、token、耗时、成本、生产哈希）：
- `tmp/vlm_model_benchmark_20261128_001237.json`（v2 质量）
- `tmp/vlm_model_benchmark_v3_20261128_001717.json`（v3 质量）
- `tmp/vlm_model_benchmark_v3_20261128_002133.json`（v3 50 帧压测）

## 十一、回滚

本轮**没有改动任何生产代码**（`app/`、`web/`、`data/` 零改动）。回滚只需删除新增的 `tests/vlm_model_prices.json`、`tests/vlm_model_benchmark.py`、`tests/test_vlm_model_benchmark.py`、对 `tests/vlm_correction_experiment.py` 的 v3 增量与本文；阶段 C 的其他成果不受影响。基线提交见 `git log`。

---

## 十二、后续更正（已由 step38 独立 holdout 验证）

本文第七节把 `qwen3-omni-flash + v3` 列为「唯一五项门槛全过」，**该结论已被证伪**：

- 在完全独立的新样本集上，该组合准确率从 83.33% 跌到 **60%**，跌破 80% 门槛，属于同集调参造成的假阳性。
- v3 提示词应**弃用**，保留在脚本中仅作消融对照；默认回到最初的 v2。
- `qwen3.8-omni-flash` 是唯一在原集/独立集、v2/v3 四种组合下都保持 100% 准确 / 0% 误纠的模型。
- 其 P99 7.77s 的长尾已通过 `enable_thinking:false` 解决：50 帧 P99 降为 **3.576s**，五项门槛在独立样本上全部达标。
- 推荐组合与完整证据见 `step38_阶段C_V3收尾_独立holdout与关闭思考链.md`。

另需记录一个可复现性缺陷：本文的原样本集在实验时实时查生产库生成 ASR 上下文，随后用户重新识别使库内容改变，因此「原集」结果无法严格复现；step38 起所有新样本一律自包含。
