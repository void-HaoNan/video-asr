# step38 阶段 C V-3 收尾：独立 holdout 验证与关闭思考链

日期：2026-11-28
范围：用**完全独立**的新样本集验证 v3 提示词是否过拟合，并验证 `enable_thinking:false` 能否同时保住纠错效果与 P99 延迟。
性质：**独立验证实验**。`app/`、`web/`、`data/` 零改动；未实现 `ocr_provider`、未接入流水线、未改写任何转写。

---

## 一、结论先行

| 问题 | 结论 |
|---|---|
| v3 是否对 step36 那 13 条样本过拟合 | **是，且比预期更严重**。step37 里唯一「五项门槛全过」的 `qwen3-omni-flash + v3`，在独立 holdout 上准确率从 83.33% 跌到 **60%**，跌破 80% 门槛 |
| step37 的结论需要怎么改 | 「唯一全达标模型」是**假阳性**，不应作为选型依据；v3 是同集调参产物，建议**弃用，回退到 v2 原提示词** |
| 有没有真正稳健的模型 | 有。`qwen3.8-omni-flash` 在原集与 holdout、v2 与 v3 四种组合下始终 **100% 准确 / 0% 误纠**，不依赖提示词调参 |
| 延迟长尾能不能解决 | **能**：`enable_thinking:false` 让 `reasoning_tokens` 归零，50 帧 P99 从 7.77s 降到 **3.576s**，达标 |
| 推荐组合 | **`qwen3.8-omni-flash` + v2 原提示词 + `enable_thinking:false`**：独立 holdout 上五项门槛全部达标 |
| 是否接入生产 | **技术门槛已达标，建议进入 P2 设计评审**；但题材仍单一、账单未校准，P2 应把「默认关闭 + 失败回退 RapidOCR + 多题材验收」列为硬要求 |

---

## 二、一个必须记录的实验条件变化

本轮开始时发现生产库 `470a634b1f08` 正在被重新识别：`segments`/`ocr_blocks` 一度清零，随后写入全新的 **82 段 ASR**（旧结果进了 `result_backups` staging，完成后被清理）。最终任务状态 `done`，`segments=82`、`ocr_blocks=0`。

这暴露了 step36 原样本集的一个可复现性缺陷：**它的 ASR 上下文是实验时实时查生产库生成的**，库一变，同一份样本文件的提示词内容就变了。因此：

- step37 的「原集」结果无法在当前库上严格复现；
- 本轮 holdout 改为**完全自包含**：每条样本内嵌 `context`，`frame`、`asr`、标注基线全部写进 JSON，实验**不读生产库**；
- 已加离线回归断言：把 `db.DB_PATH` 指向不存在的路径后，`build_prompt` 与 `latency_probes` 仍可正常工作。

本轮全程只读数据库（取新转写做标注、取哈希证明未改动），**没有重启服务、没有干扰重新识别、没有写入任何生产数据**。

---

## 三、holdout 样本设计（13 条，全部独立）

文件：`tests/vlm_correction_holdout.json`。生成逻辑见 `tmp/build_holdout.py`（一次性工具，不入库）。

| 维度 | 原 13 条（step36） | 本轮 holdout |
|---|---|---|
| ASR 来源 | 旧 251 段转写 | **2026-11-28 重新识别的全新 82 段 / 2928 字** |
| 画面帧 | 12 张 | **13 张，全部排除原样本已用帧** |
| 错误写法 | `Cloud Code`、`agents.md`、`subagent` | `CloudCoat`、`agents 点 md`、`Matt Poock`、`skill`、`Cloud Code`（锚点） |
| 新增题材 | 无 | **人名、中文「点」误听、缩写术语、动漫角色罗马字、命令斜杠前缀** |
| 上下文 | 实时查库 | **内嵌，零库依赖** |

分组：`should_fix` 5 条 / `should_keep` 6 条 / `no_evidence` 2 条。正确写法由**逐张画面截图人工审定**（`f_00012` 的 `Claude Code`、`f_00047` 的 `Matt Pocock`、`f_00065` 的 `AGENTS.md 98 行`、`f_00059` 的 `插件和 Skill`、`f_00073` 的 `$ /compact` 等），不是 OCR 复读，也不是模型输出。

> 刻意保留 1 条 `Cloud Code → Claude Code` 锚点（换新帧 `f_00042`），用于对照同一错误在新旧转写下的表现；离线回归要求「至少 3 种全新错误写法、最多 1 条锚点」。

---

## 四、holdout 结果：过拟合被证实

4 个模型 × 13 条 × v2/v3 两轮 = 104 次调用，0 失败。

| 模型 | 原集 v3 准确率 | **holdout v2** 准确率/误纠 | **holdout v3** 准确率/误纠 | 判定 |
|---|---:|---:|---:|---|
| `qwen3.8-omni-flash` | 100% / 0% | **100% / 0%** | **100% / 0%** | 稳定，不依赖调参 |
| `qwen3-omni-flash` | 83.33% / 0% | 60% / 0% | **60% / 0%** | **跌破门槛，过拟合** |
| `qwen3.5-ocr` | 100% / 0% | 100% / 0% | 100% / 12.5% | 准确率稳，保守性波动 |
| `qwen3-vl-plus` | 100% / 28.57% | 60% / 37.5% | 60% / 25%（1 次解析失败） | 明显过拟合 |

**逐条归因**（确认不是判定脚本误判）：
- `qwen3-omni-flash` 漏纠 `fix-h01 CloudCoat`、`fix-h05 skill`——都是原集没有的更难错误；
- `qwen3-vl-plus` 给出 `DRY 原则 → DRY 原则`（原样却判改动）、`compact → /compact`、`tidy 一下 → tidy一下`（去空格），并在 v3 出现 1 次 JSON 解析失败；
- `keep-h02 compact → /compact` 在 holdout 上依然被 `qwen3-vl-plus`、`qwen3.5-ocr(v3)` 违反，即使 v3 已明令禁止 → 再次确认是**模型指令遵循差异**。

**关键修正**：step37 第七节把 `qwen3-omni-flash + v3` 列为唯一全达标模型，是建立在同集调参上的假阳性。v3 在 holdout 上不仅没帮到它，还让 `qwen3.8-omni-flash` 在关闭思考后漏纠 `fix-h05`。**v3 应弃用，保留在脚本里仅作消融对照。**

---

## 五、关闭思考链：延迟问题解决

### 单帧探测

同一张 `f_00047.jpg`，`qwen3.8-omni-flash`：

| 配置 | 耗时 | completion tokens | reasoning tokens |
|---|---:|---:|---:|
| 默认 | 1.84s | 68 | 61 |
| **`enable_thinking:false`** | **0.97s** | **4** | **0** |
| `thinking_budget:64` | 2.56s | 71 | 64 |

顶层 `enable_thinking:false` 被百炼兼容接口接受并真正生效，不是被忽略的参数。

### holdout 效果（13 条）

| 配置 | 准确率 | 误纠率 | P50 | P99(13) | 单帧成本 |
|---|---:|---:|---:|---:|---:|
| **v2 + thinking off** | **100%** | **0%** | 1.126s | 1.692s | 0.001225 元 |
| v3 + thinking off | 80%（漏 `skill → Skill`） | 0% | 1.198s | 1.603s | 0.001345 元 |

两轮 `reasoning_tokens` 合计均为 0。

### 50 帧延迟压测（v3 提示词 + thinking off，自包含输入）

| 指标 | step37 默认思考 | **本轮 thinking off** |
|---|---:|---:|
| P50 | 2.600s | **1.106s** |
| P90 | 3.626s | **1.333s** |
| P99 | 7.770s ❌ | **3.576s ✅** |
| 失败 | 0/50 | 0/50 |
| reasoning tokens | 长帧最高 433 | **全部 0** |
| 单帧成本 | 0.001585 元 | **0.001318 元** |

最慢一帧 `f_00089.jpg` 3.576s，其余 49 帧均 ≤1.76s，长尾被压平。压测输入来自自包含 holdout，与 step37 的原集压测文本不同，但图片规模、system prompt、调用方式一致，延迟结论可比。

---

## 六、推荐组合与五门槛判定

**`qwen3.8-omni-flash` + v2 原提示词 + `enable_thinking:false`**

| 门槛 | 实测（独立 holdout） | 判定 |
|---|---|---|
| 纠错准确率 ≥80% | **100%**（5/5） | ✅ |
| 误纠率 ≤5% | **0%**（0/8，含 2 条负对照） | ✅ |
| 调用失败率 ≤1% | **0%**（13/13 质量 + 50/50 压测） | ✅ |
| P99 延迟 ≤5s | **3.576s**（50 帧） | ✅ |
| 单帧成本 ≤0.01 元 | **0.001318 元**（门槛的 13%） | ✅ |

相比 step37，这次五项达标**全部建立在独立样本上**，且没有依赖任何同集调参（用的是最初的 v2 提示词）。

本轮共 180 次模型调用，按官方公开原价估算约 **0.337 元**；加上 step37 的 0.67 元，阶段 C 累计约 **1.01 元**（均为估算，非账单实测）。

---

## 七、仍然存在的局限

1. **题材仍单一**：新旧两个样本集都来自同一个 AI 学习视频，虽然帧、转写、错误类型全部独立，但未覆盖 step25 的游戏名、真实代码 UI、中英混排字幕等题材。
2. **样本量小**：holdout 13 条（5 条应纠错），100% 准确率不能外推为线上表现。
3. **只测了一个推荐配置**：未测限流、跨 provider 切换、失败回退 RapidOCR、纠错后重新生成总结的端到端收益。
4. **成本仍是估算**：API `usage` 不含费用字段，需百炼控制台账单核对；本轮不编造实际扣费。
5. **原集不可严格复现**：step36 样本依赖实时查库，生产库重新识别后上下文已变；这是历史设计缺陷，后续新样本一律自包含。

---

## 八、下一步（按优先级，一次一项）

1. **进入 P2 设计评审**（不直接改流水线）：先产出「可选增强、默认关闭、失败回退 RapidOCR、关闭 VLM 后功能等价」的最小实现方案与验收清单，由你确认后再动 `app/`。
2. **P2 验收里补多题材样本**：另找 1 个不同题材视频（游戏/代码录屏），用同样的自包含格式再跑一次推荐组合。
3. **账单校准**：在百炼控制台核对阶段 C 累计约 1.01 元的估算值，回填真实单价。
4. **保留 v3 仅作消融对照**，不再作为默认提示词；若将来换模型，重新在 holdout 上跑 v2 基线。

在此之前**不实现 provider、不改主流程、不默认开启**。

---

## 九、可重复执行的命令

```bash
# 零费用：校验自包含 holdout 与全量离线回归（40 项）
.venv\Scripts\python.exe tests\vlm_model_benchmark.py --offline --samples tests\vlm_correction_holdout.json --models qwen3.8-omni-flash
.venv\Scripts\python.exe -m unittest discover -s tests -v

# 需环境变量 QWEN_API_KEY，会产生少量费用；全程只读生产库
set QWEN_API_KEY=<你的Key>
.venv\Scripts\python.exe tests\vlm_model_benchmark.py --phase quality --samples tests\vlm_correction_holdout.json --models qwen3.8-omni-flash,qwen3-omni-flash,qwen3.5-ocr,qwen3-vl-plus --prompt-variant v2
.venv\Scripts\python.exe tests\vlm_model_benchmark.py --phase quality --samples tests\vlm_correction_holdout.json --models qwen3.8-omni-flash --prompt-variant v2 --thinking off
.venv\Scripts\python.exe tests\vlm_model_benchmark.py --phase latency --samples tests\vlm_correction_holdout.json --models qwen3.8-omni-flash --latency-models qwen3.8-omni-flash --latency-frames 50 --prompt-variant v3 --thinking off
```

> 50 帧压测实测用 v3（延迟与提示词版本关系很小，system prompt 长度差异 <10%）；**推荐组合仍是 v2**，压测只用来测延迟门槛。

**原始报告**（含每次调用输出、token 明细、耗时、成本、生产哈希）：
- `tmp/vlm_model_benchmark_v2_holdout_20261128_004854.json`
- `tmp/vlm_model_benchmark_v3_holdout_20261128_005052.json`
- `tmp/vlm_model_benchmark_v2_holdout_think-off_20261128_005207.json`
- `tmp/vlm_model_benchmark_v3_holdout_think-off_20261128_005223.json`
- `tmp/vlm_model_benchmark_v3_holdout_think-off_20261128_005323.json`

## 十、回滚

本轮**没有改动任何生产代码**。回滚只需删除 `tests/vlm_correction_holdout.json`、`tests/test_vlm_holdout.py` 与本文，并撤掉 `tests/vlm_model_benchmark.py` 的 `--samples` / `--thinking` / 自包含增量；`app/`、`web/`、`data/` 均不受影响。

---

## 十一、后续方向修正（step41）

本文第八节建议「进入 P2 设计评审、做纠错建议旁路」，该方向已被用户纠正：**核心目标只是更好地总结视频内容**，`qwen3.8-omni-flash + v2 + enable_thinking:false` 这组验证结果不应被用在「纠错建议层」，而应直接用于**生成画面理解、喂给总结**。step41 的 A/B 实测显示：把它作为唯一画面通道时，总结覆盖率 0.667，高于 OCR 通道 0.600 与仅 ASR 0.533。

本文的**实验数据继续有效**（独立 holdout、v3 过拟合证伪、关闭思考链的延迟改善），但 P2 落地方式以 `step41_最终方向_总结质量优先的单通道决策.md` 为准。
