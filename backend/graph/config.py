# -*- coding: utf-8 -*-
"""GNN 结构推理器配置（独立读取，绝不污染 common.app_config 的既有契约）。

★ 为什么不复用 common.app_config.load_app_config()：
    该函数返回 dict 被全仓几十处读取，还有 tests 校验其返回形状与环境覆盖行为。
    往里塞 gnn 段会改变返回结构（深拷贝 + 环境覆盖链路），引入不必要回归面。
    这里独立读**同一个 config_app.json** 的 gnn 段，保留同样的三级优先级
    （环境变量 > 配置文件 > 内置默认），但作用域完全隔离。

★ 默认全关闭：enabled=false 时，整条 GNN 链路是纯 no-op，
    现有解析/落库/建树行为零变化（性能零开销）。
"""
from __future__ import annotations

import copy
import json
import os
from typing import Any

# 内置默认（缺失/损坏配置时的兜底）——每次返回深拷贝，杜绝「点号写子键污染模块级常量」
DEFAULT_GNN: dict[str, Any] = {
    "enabled": False,               # 总开关：默认关闭，零侵入
    "model_path": "",               # 训练权重路径；为空 => 禁止神经输出落库，强制确定性降级
    "device": "cpu",
    "fallback_to_legacy": True,     # 低置信/异常时回退 _parent_from_partno + VLM parent
    "confidence_threshold": 0.65,  # 低于此分数不采纳 GNN 建议
    "max_nodes": 5000,             # 超过节点数上限拒绝建图（防大图拖垮服务）
    "max_edges": 50000,
    "align_iou_threshold": 0.60,   # 跨模态 bbox IoU 合并阈值
    "write_node_type": False,       # 默认不写 node_type（既有全库 'P' 口径）
    "write_level": True,            # level 为派生值（父.level+1），可安全回写
    "persist_graph": True,          # 是否落 structure_graph_json（审计/回滚）
    "dry_run": False,               # 演练：只算差异不写库
}

# 环境变量覆盖（生产/CI 注入，不落盘）
_ENV_MAP = {
    "enabled": "CAD_BOM_GNN_ENABLED",
    "model_path": "CAD_BOM_GNN_MODEL_PATH",
    "device": "CAD_BOM_GNN_DEVICE",
    "fallback_to_legacy": "CAD_BOM_GNN_FALLBACK",
    "confidence_threshold": "CAD_BOM_GNN_CONF_THRESHOLD",
    "max_nodes": "CAD_BOM_GNN_MAX_NODES",
    "max_edges": "CAD_BOM_GNN_MAX_EDGES",
    "align_iou_threshold": "CAD_BOM_GNN_ALIGN_IOU",
    "write_node_type": "CAD_BOM_GNN_WRITE_NODE_TYPE",
    "write_level": "CAD_BOM_GNN_WRITE_LEVEL",
    "persist_graph": "CAD_BOM_GNN_PERSIST_GRAPH",
    "dry_run": "CAD_BOM_GNN_DRY_RUN",
}

_BOOL_KEYS = {"enabled", "fallback_to_legacy", "write_node_type", "write_level",
              "persist_graph", "dry_run"}
_FLOAT_KEYS = {"confidence_threshold", "align_iou_threshold"}
_INT_KEYS = {"max_nodes", "max_edges"}


def _truthy(v: Any, default: bool = False) -> bool:
    if v is None or (isinstance(v, str) and v.strip() == ""):
        return default
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _coerce(key: str, value: Any, default: Any) -> Any:
    """把配置值收敛到正确类型；非法值一律回落到默认（配置问题不能拖垮服务）。"""
    try:
        if key in _BOOL_KEYS:
            return _truthy(value, bool(default))
        if key in _FLOAT_KEYS:
            f = float(value)
            if 0.0 <= f <= 1.0:
                return f
            return default
        if key in _INT_KEYS:
            i = int(value)
            if i > 0:
                return i
            return default
        return str(value) if isinstance(value, (str, int, float)) else default
    except (TypeError, ValueError):
        return default


def config_path() -> str:
    """旧单文件 config_app.json 绝对路径（固定项目根，不随 cwd 变）。

    gnn 段未纳入按域拆分的三份文件，仍挂在旧单文件兼容链；若该文件缺失，
    读取层静默回落内置默认（与既有行为一致）。
    """
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(root, "config_app.json")


def _read_gnn_section(path: str) -> dict[str, Any]:
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("gnn"), dict):
                return data["gnn"]
    except Exception:
        # silent-by-design: 配置缺失/损坏一律用内置默认，不能因为配置把服务起不来
        pass
    return {}


def load_gnn_config(path: str | None = None) -> dict[str, Any]:
    """返回独立的 gnn 配置 dict（每次深拷贝，调用方随便改都不会污染模块级常量）。

    优先级：环境变量 > config_app.json.gnn > DEFAULT_GNN。
    """
    cfg = copy.deepcopy(DEFAULT_GNN)
    file_sec = _read_gnn_section(path or config_path())
    for k, v in file_sec.items():
        if k in cfg and v is not None:
            cfg[k] = _coerce(k, v, cfg[k])
    for k, env_name in _ENV_MAP.items():
        raw = os.environ.get(env_name)
        if raw is not None and str(raw).strip() != "":
            cfg[k] = _coerce(k, raw, cfg[k])
    return cfg


def is_enabled(cfg: dict[str, Any] | None = None) -> bool:
    """单点判定总开关（编排层第一道闸，关闭时后续所有模块都不加载）。"""
    return bool((cfg or load_gnn_config()).get("enabled"))
