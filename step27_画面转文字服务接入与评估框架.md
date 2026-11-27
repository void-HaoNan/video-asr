# 画面转文字：可替换接入方案与评估框架

更新日期：2026-11-27
目标：为后续引入云 OCR / 视觉大模型修正 ASR 专名错误，设计可替换的接入层 + 可复现的评估框架，选出默认服务。

---

## 一、核心判断：必须选视觉大模型，而非传统 OCR

step24/25 的实测已证明：
- ASR 会把 `Claude Code` 听成 `Cloud Code`、`WorkBuddy` 听成 `workbody`、游戏名 `星露谷` 听成 `新入股`；
- 画面里**明明写着正确文字**，但传统 OCR 只能"照字形识别"，无法结合 ASR 上下文判断哪个是专名、该怎么改；
- 真正能完成"纠错"的，是能理解语义的**视觉大模型（VLM）**——它同时看到画面文字和 ASR 片段，才能把 `Cloud Code` 对齐到 `Claude Code`。

因此评估的主赛道是 VLM，传统 OCR 仅作为**低成本批量预筛**的备选。

---

## 二、可替换接入层设计

### 1. 统一抽象接口（`app/ocr_provider.py`，待实现）

参照本项目 `asr_backends.py` 的成功模式，画面转文字也做一层 provider 抽象：

```python
# 统一输出结构
{
  "provider": "qwen_vl | glm_v | doubao_vl | baidu_ocr | rapidocr_local",
  "texts": [{"text": "...", "bbox": [...], "confidence": 0.95}],
  "raw": "...",          # 原始返回，便于调试
  "elapsed": 1.2,
  "cost_hint": 0.003     # 估算成本（元/帧）
}

def recognize(image_path, prompt=None) -> dict     # 单帧
def recognize_batch(image_paths, hints=None) -> dict  # 批量（带 ASR 上下文提示）
```

### 2. 配置化切换（与 ASR 一致）

- `config.json` 基线 + 数据库设置覆盖；
- 设置项：`ocr_provider`（默认 `qwen_vl`）、`ocr_cloud_enabled`、`ocr_fallback`（失败回退本地 RapidOCR）、各 provider 的 Key；
- Key 沿用 `SECRET_SETTINGS` DPAPI 加密 + 掩码回传机制；
- 新增 provider = 在注册表加一条 + 实现 `recognize()`，**不改主流程**。

### 3. 与纠错流程的衔接

```
ASR 转写 → 轻量初扫描找疑似专名 → 按时间点加密截帧
        → ocr_provider.recognize_batch(帧, ASR上下文提示)
        → 保守纠错（无画面证据绝不改，验证失败保留原文）
        → 重新生成总结
```

provider 层只负责"读出画面文字 + 返回证据"，纠错判定逻辑在其之上，两者解耦——这样任何一家服务都能即插即用。

---

## 三、横向评估（真实检索数据，2026-11-27）

价格单位统一为元/百万 token（VLM）或元/次（OCR）。评分 1–5，权重：**准确率 40% / 价格 20% / 响应速度 15% / 稳定性 15% / 接入成本 10%**。

### 1. 视觉大模型（VLM，主赛道）

| 服务 | 官方文档 | 价格（输入/输出，元/M token） | 关键能力 | 接入 |
|---|---|---|---|---|
| **阿里 Qwen3-VL-Plus** | [模型页](https://help.aliyun.com/zh/model-studio/qwen3-vl-plus) · [价格](https://help.aliyun.com/zh/model-studio/model-pricing) | 1 / 10（≤32K）；缓存命中 0.2 | 视觉 coding、中英混排、UI 截图强；RPM 3000 / TPM 500万 | OpenAI 兼容，[明确支持 base64](https://help.aliyun.com/zh/model-studio/vision) |
| 智谱 GLM-4.6V-Flash | [文档](https://docs.bigmodel.cn/cn/guide/models/free/glm-4.6v-flash) · [价格](https://bigmodel.cn/pricing) | **完全免费** | 官方覆盖 OCR/表格/手写；适合原型验证 | OpenAI 兼容；base64 兼容性待实测 |
| 智谱 GLM-4.6V | [文档](https://docs.bigmodel.cn/cn/guide/models/vlm/glm-4.6v) | 1 / 3 | 中文场景优化 | 同上 |
| 豆包 doubao-seed-2.1-pro | [价格](https://volcengine.com/docs/82379/1544106?lang=zh) · [图片理解](https://volcengine.com/docs/82379/1362931) | 6 / 30 | 旗舰，支持 Grounding 定位 bbox；密集文本图/UI 问答 | OpenAI 兼容，[官方 base64 示例](https://volcengine.com/docs/82379/1362931) |
| 豆包 doubao-seed-2.1-lite | 同上 | 0.8 / 2.7 | 低成本档 | 同上 |
| 百度 ERNIE-4.5-Turbo-VL | [计费](https://cloud.baidu.com/doc/qianfan/s/wmh4sv6ya) · [API](https://cloud.baidu.com/doc/qianfan-api/s/rm7u7qdiq) | 3 / 9（=0.003/0.009 元/千 token） | `detail=low/high/auto` 可调速度/精度 | [明确支持 base64](https://cloud.baidu.com/doc/qianfan-api/s/rm7u7qdiq) |
| 腾讯混元 VITA `vita-video-3.0` | [计费](https://cloud.tencent.com/document/product/865/17627) · [API](https://cloud.tencent.com/document/product/865/131910) | 1.2 / 3.5 | 图片/视频/音频统一理解 | **仅图片 URL**，本地需中转（劣势） |
| 腾讯混元 Hy4 | [发布说明](https://cloud.tencent.com/developer/article/2776227) | 6 / 18（2026-12-31 前 5 折） | 细粒度图像、复杂图表 | 仅 URL |

### 2. 专用 OCR（备选赛道）

| 服务 | 官方文档 | 价格 | 说明 |
|---|---|---|---|
| 百度智能云 OCR 高精度 | [产品页](https://cloud.baidu.com/product/OCR/general.html) · [计费](https://cloud.baidu.com/doc/OCR/s/9k3h7xuv6) | 0.03 元/次，1000–2000 次/月免费 | 性价比高，但**无语义纠错能力** |
| 阿里云 OCR 高精 | [价格](https://help.aliyun.com/document_detail/295347.htm) | 0.225 元/次 | 官方 FAQ 明说不纠正识别错误，建议改用 Qwen-OCR |
| 腾讯云 OCR 高精度 | [计费](https://cloud.tencent.com/document/product/866/17619) | 0.50 元/次 | 本场景性价比偏低；1000 次/月免费 |
| 火山多语种 OCR | [文档](https://volcengine.com/docs/86081/1660263) | 0.015 元/次 | 中英文为主，base64 未查到支持 |
| **本地 RapidOCR** | 项目现有 `ocr_frames.py` | 0 | 已在用，零成本；专名纠错能力最弱 |

### 3. 加权评分表

| 服务 | 准确率 40% | 价格 20% | 速度 15% | 稳定性 15% | 接入 10% | 总分 |
|---|---:|---:|---:|---:|---:|---:|
| **阿里 Qwen3-VL-Plus** | 5 | 4 | 4 | 5 | 5 | **4.65** |
| 阿里 qwen-vl-ocr（纯提取） | 4 | 5 | 5 | 5 | 5 | 4.60 |
| 百度 ERNIE-4.5-Turbo-VL | 5 | 4 | 4 | 4 | 5 | 4.50 |
| 智谱 GLM-4.6V（付费） | 5 | 4 | 4 | 4 | 5 | 4.50 |
| 豆包 doubao-seed-2.1-pro | 5 | 3 | 4 | 4 | 5 | 4.30 |
| 智谱 GLM-4.6V-Flash（免费） | 4 | 5 | 3 | 3 | 5 | 4.00 |
| 百度 OCR 高精度 | 4 | 4 | 5 | 5 | 5 | 4.40 |
| 腾讯云 OCR 高精度 | 4 | 2 | 5 | 5 | 5 | 4.00 |

> 价格分按"单帧成本"估算：VLM 一帧约 1–2K 输入 token + 100–300 输出 token，Qwen3-VL-Plus 约 0.003–0.005 元/帧；腾讯云 OCR 高精度 0.50 元/次明显偏高。
> 延迟各家普遍未公布 P50/P99，表中速度为文档约束下的判断，**必须用真实帧压测验证**。

---

## 四、推荐结论

### 默认：**阿里百炼 Qwen3-VL-Plus**
1. 语义纠错能力强（核心诉求），官方强化视觉 coding / 中英混排 / UI 截图；
2. 价格低（约几厘/帧），RPM 3000 对单机逐帧绰绰有余；
3. OpenAI 兼容 + **base64 直传**，契合本地单机工具，无需公网 URL；
4. 同平台可切 `qwen-vl-ocr`（0.3/0.5 元/M）做纯文字兜底，共用一套 Key。

### 备选
| 场景 | 备选 |
|---|---|
| 零成本原型验证 | 智谱 GLM-4.6V-Flash（免费） |
| 最难的专名/代码帧（AGENTS.md 类） | 豆包 doubao-seed-2.1-pro（支持 Grounding） |
| 需显式控制速度/精度 | 百度 ERNIE-4.5-Turbo-VL（detail 参数） |
| 成本极致的纯字幕提取 | 百度 OCR 高精度（0.03 元/次） |
| 完全离线/零成本兜底 | 本地 RapidOCR（现有） |

### 失败回退链
`Qwen3-VL-Plus` → 失败 → `本地 RapidOCR`（保证主流程不中断，与 ASR 回退同构）。

---

## 五、评估所需数据

要真正"确定最优方案"，必须用本项目自己的数据实测，不能只看官方宣传。所需数据：

1. **真实视频帧集**：20–50 张，来自 step25 的 5 类视频，必须包含：
   - `AGENTS.md` / `Claude Code` / `WorkBuddy` / `DeepSeek`（AI 类）
   - `星露谷物语` / `谷民` / `炸矿`（游戏类）
   - 中英混排 UI 标签、代码文件名、字幕
2. **对应 ASR 错误片段**：每张帧配一段含专名错误的 ASR 文本（step25 已有现成素材）；
3. **人工标注基线**：画面文字的正确写法（step25 `ground_truth.json` 已建雏形，需扩到帧级）；
4. **成本记录**：每次调用的 token 用量与费用（各家控制台账单）；
5. **延迟记录**：P50/P99 端到端耗时（含 base64 编码与网络）。

---

## 六、验证方式（可复现）

### 阶段 V-1：单帧能力测试
- 同一张帧分别调用各 provider，对比画面文字提取的**字符准确率**（与人工基线逐字比对）；
- 记录 token 用量、延迟、费用。

### 阶段 V-2：纠错闭环测试（关键）
- 把"错误 ASR 片段 + 画面帧"一起喂给 VLM，要求输出校正后的专名；
- 判定：**正确纠错数 / 误纠数**（误纠指把对的改成错的）；
- 保守策略验收：无画面证据时零改动。

### 阶段 V-3：批量稳定性测试
- 50 帧连续调用，统计失败率、限流（429）次数、P99 延迟；
- 验证失败回退到本地 RapidOCR 是否无缝。

### 阶段 V-4：成本实测
- 用同一批帧跑完所有 provider，对比实际账单，校准评分表中的价格分。

### 判定标准（落地门槛）
| 维度 | 门槛 |
|---|---|
| 专名纠错准确率 | ≥ 80%（step25 豆包 ASR 基线 88.2%，画面纠错不应低于此） |
| 误纠率 | ≤ 5%（错改正确文本的比例，宁可漏纠不可误纠） |
| P99 延迟 | ≤ 5 秒/帧 |
| 调用失败率 | ≤ 1%（含限流） |
| 单帧成本 | ≤ 0.01 元 |
| 可替换性 | 切换 provider 不改主流程，仅改配置 |

---

## 七、落地步骤（选型确认后）

1. 实现 `app/ocr_provider.py` 抽象层 + provider 注册表；
2. 实现 `qwen_vl` provider（默认）+ `rapidocr_local` 兜底；
3. 设置面板新增画面文字服务分区（Key 加密、provider 选择、回退开关）；
4. 把 step23 的"按时间点抽帧 + 覆盖率保底"接入 provider；
5. 按第六节 V-1～V-4 实测，用数据确认或推翻本报告的推荐；
6. 接入保守纠错链路（step26 T19/T20/T21）。

> 本报告的评分基于公开资料与合理估算，**最终结论必须以本地真实帧实测为准**。若实测中某家 VLM 的专名纠错明显优于 Qwen3-VL-Plus，以实测为准更换默认。
