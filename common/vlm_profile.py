# -*- coding: utf-8 -*-
"""vlm_profile —— VLM 调优常量的统一入口（P2-2）。

为什么存在（2026-11-16）
------------------------
`biz_vlm_parse` 的超时 / 重试 / 并发 / 像素预算 / 缓存上限散落在模块顶部，
调一次参数要改代码、重启、再验证；不同机器（本地 27B 端点 vs 云端端点）需要
完全不同的取值，却没有声明式的地方放。

本模块把「语义化配置名」映射到模块常量，按 **环境变量 > profile 文件 > 代码默认**
三级优先覆盖：

    config/vlm_profiles.json
    ────────────────────────────
    {
      "default":      {"timeout_per_page": 60, "batch_workers": 3},
      "slow_local":   {"timeout_per_page": 150, "batch_workers": 2},
      "cloud_fast":   {"timeout_per_page": 40, "batch_workers": 6}
    }

选择 profile：环境变量 `CAD_BOM_VLM_PROFILE`（默认 `default`）。
某个键已经用环境变量显式指定（如 `CAD_BOM_VLM_TIMEOUT=900`）→ 该键跳过，
环境变量永远赢（现场排障时不该被 profile 悄悄改回去）。

用法（模块内，常量定义之后执行一次）
--------------------------------
    from common.vlm_profile import apply_vlm_profile
    apply_vlm_profile(globals())
"""

import json
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PROFILE_PATH = os.path.join(_ROOT, "config", "vlm_profiles.json")

# 语义键 → (模块常量名, 对应的环境变量名)
_KEYMAP = {
    "timeout":              ("_VLM_TIMEOUT",            "CAD_BOM_VLM_TIMEOUT"),
    "timeout_base":         ("_VLM_TIMEOUT_BASE",       None),
    "timeout_per_page":     ("_VLM_TIMEOUT_PER_PAGE",   None),
    "px_per_sec":           ("_VLM_PX_PER_SEC",         "VLM_PX_PER_SEC"),
    "page_batch":           ("_VLM_PAGE_BATCH",         None),
    "batch_px_budget":      ("_VLM_BATCH_PX_BUDGET",    "VLM_BATCH_PX_BUDGET"),
    "batch_workers":        ("_VLM_BATCH_WORKERS",      None),
    "max_retry":            ("_VLM_MAX_RETRY",          None),
    "backoff":              ("_VLM_BACKOFF",            None),
    "img_px_budget":        ("_IMG_PX_BUDGET",          "VLM_IMG_PX_BUDGET"),
    "img_tier":             ("_IMG_TIER",               "VLM_IMG_TIER"),
    "cache_max":            ("_VLM_CACHE_MAX",          "CAD_BOM_VLM_CACHE_MAX"),
    "facts_only_max_pages": ("_FACTS_ONLY_MAX_PAGES",   "CAD_BOM_FACTS_ONLY_MAX_PAGES"),
}


def load_profile(name=None):
    """读 default + 指定 profile 合并后的字典。文件缺失/损坏 → 空 dict（不抛）。"""
    try:
        with open(_PROFILE_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    _name = str(name or os.environ.get("CAD_BOM_VLM_PROFILE") or "default")
    merged = dict(raw.get("default") or {})
    if _name != "default":
        merged.update(raw.get(_name) or {})
    return merged


def apply_vlm_profile(module_globals, name=None):
    """把 profile 覆盖到模块常量上（原地改 module_globals）。

    返回实际生效的覆盖项（{常量名: 新值}），便于日志/自检；无覆盖 → {}。
    只覆盖 _KEYMAP 里声明过的键，其余常量不受影响。
    """
    prof = load_profile(name)
    if not prof:
        return {}
    applied = {}
    for key, val in prof.items():
        spec = _KEYMAP.get(key)
        if not spec:
            continue
        const, env_name = spec
        if env_name and os.environ.get(env_name) not in (None, ""):
            continue                   # 环境变量显式指定 → 优先级更高，跳过
        if const not in module_globals:
            continue
        try:
            old = module_globals[const]
            new = type(old)(val)       # 保持原类型（int/float）
        except Exception:              # noqa: BLE001 —— 类型不兼容就跳过该项
            continue
        module_globals[const] = new
        applied[const] = new
    return applied


def describe(name=None):
    """自检用：返回 {键: {值, 常量, 是否被 env 锁定}}，供诊断接口展示。"""
    prof = load_profile(name)
    out = {}
    for key, (const, env_name) in _KEYMAP.items():
        out[key] = {
            "const": const,
            "env": env_name or "",
            "env_set": bool(env_name and os.environ.get(env_name)),
            "profile_value": prof.get(key),
        }
    return out


__all__ = ["load_profile", "apply_vlm_profile", "describe"]
