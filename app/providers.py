# -*- coding: utf-8 -*-
"""AI 总结服务商预设。

预设只包含公开的路由信息：key、中文名、api_base、default_model。
模型默认值是固定静态值，供首次选择或离线兜底使用，不代表服务商实时
模型清单；所有条目都标记为可编辑，用户可改为任意兼容模型 ID。

``id`` / ``label`` 是给前端下拉框使用的只读别名，与 ``key`` / ``name``
保持同值；两者都不包含任何密钥。
"""


def _preset(key, name, api_base, default_model):
    return {
        "key": key,
        "id": key,
        "name": name,
        "label": name,
        "api_base": api_base,
        "default_model": default_model,
        "editable": True,
        "model_editable": True,
    }


PROVIDER_PRESETS = [
    _preset("deepseek", "DeepSeek", "https://api.deepseek.com/v1", "deepseek-v4-pro"),
    _preset("kimi", "Kimi（Moonshot）", "https://api.moonshot.cn/v1", "kimi-k3.1-pro"),
    _preset("zhipu", "智谱 GLM", "https://open.bigmodel.cn/api/paas/v4", "glm-4.6"),
    _preset("bailian", "阿里百炼",
            "https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen3-max"),
    _preset("siliconflow", "硅基流动", "https://api.siliconflow.cn/v1",
            "deepseek-ai/DeepSeek-V3"),
    _preset("minimax", "MiniMax", "https://api.minimax.chat/v1", "MiniMax-M2"),
    _preset("volcengine", "火山方舟", "https://ark.cn-beijing.volces.com/api/v3",
            "doubao-seed-1-6"),
    _preset("qianfan", "百度千帆", "https://qianfan.baidubce.com/v2",
            "ernie-4.5-8k-preview"),
    _preset("stepfun", "阶跃星辰", "https://api.stepfun.com/v1", "step-2-16k"),
    _preset("spark", "讯飞星火", "https://spark-api-open.xf-yun.com/v1", "generalv3.5"),
    _preset("openai", "OpenAI 兼容自定义", "https://api.openai.com/v1", "gpt-4.1"),
]

PROVIDER_PRESET_KEYS = frozenset(item["key"] for item in PROVIDER_PRESETS)


def get_presets():
    """返回预设副本，调用方修改不会污染模块级常量。"""
    return [dict(item) for item in PROVIDER_PRESETS]
