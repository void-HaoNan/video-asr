# -*- coding: utf-8 -*-
"""ASR 配置解析：把数据库设置覆盖到 config.json，产出最终生效的 asr 配置。

设计原则：
- config.json 是基线（设备、模型、热词文件等技术参数）；
- 数据库设置是用户可控层（后端选择、云 Key、开关），优先级更高；
- 未保存过的设置项回落到 config.json / 默认值，保证老用户升级后行为不变。
"""
import os

import db

# 数据库中 ASR 相关设置键 -> asr_conf 中的目标路径
_SETTING_MAP = {
    "asr_backend":             ("backend",),
    "asr_fallback":            ("allow_fallback",),
    "asr_cloud_enabled":       ("cloud_enabled",),
    "asr_doubao_key":          ("doubao", "api_key"),
    "asr_doubao_resource_id":  ("doubao", "resource_id"),
    "asr_doubao_boosting_id":  ("doubao", "boosting_table_id"),
    "asr_doubao_correct_id":   ("doubao", "correct_table_id"),
}

_BOOL_KEYS = {"asr_fallback", "asr_cloud_enabled"}


def _set_path(d, path, value):
    cur = d
    for p in path[:-1]:
        cur = cur.setdefault(p, {})
    cur[path[-1]] = value


def resolve(base_cfg):
    """
    base_cfg: config.json 全量配置字典
    返回合并后的 asr 配置字典（不修改入参）。
    """
    import copy
    asr = copy.deepcopy(base_cfg.get("asr") or {})
    asr.setdefault("backend", "local")
    asr.setdefault("local", {})
    asr.setdefault("doubao", {})

    for key, path in _SETTING_MAP.items():
        # 步骤5修复：仅当用户显式保存过该项才覆盖 config.json。
        # 原实现 get_setting(key,None) 在无记录时返回 DEFAULT_SETTINGS 的值，
        # 导致 config.json 的 backend/allow_fallback 被默认值静默覆盖。
        if not db.has_setting(key):
            continue
        val = db.get_setting(key, None)
        if val is None or val == "":
            continue
        if key in _BOOL_KEYS:
            val = bool(val)
        _set_path(asr, path, val)

    # 云 ASR 禁用时，实际后端强制回落本地，但保留用户选择（不改写 backend，便于重新启用即生效）
    return asr


def effective_backend(asr_conf):
    """计算实际生效后端：考虑总开关。"""
    backend = (asr_conf.get("backend") or "local").lower()
    if backend == "doubao" and asr_conf.get("cloud_enabled") is False:
        return "local"
    return backend


def backend_status(asr_conf):
    """返回后端状态描述，供界面/日志展示。"""
    want = (asr_conf.get("backend") or "local").lower()
    actual = effective_backend(asr_conf)
    if want == "doubao" and actual == "local":
        return "doubao_disabled"
    return actual
