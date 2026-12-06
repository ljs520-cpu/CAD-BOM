# -*- coding: utf-8 -*-
"""M5 图建模层：FusedGraph(G0) → GraphTensor（数值化特征）。

★ 零第三方依赖：features 用 list[float]。reasoner 若装了 torch 再自行转 tensor；
  未装也无妨——确定性后端直接消费 list[float]。绝不在此 import torch/numpy。

★ 单位口径：几何特征只用**相对量**（归一化 bbox / aspect_ratio / IoU / 布尔标记），
  不做 mm↔inch 换算。绝对净尺寸统一由 common.net_dims.net_dims 负责（本层不碰），
  杜绝「库里存的值 ≠ 推 ERP 的值」这类串味。

★ 性能：O(V+E) 一次遍历；度数、邻居统计预先算好，不重复扫描边表。
"""
from __future__ import annotations

import math
from typing import Any

from backend.graph.contracts import (
    EDGE_TYPES, GraphTensor, NODE_TYPES, FusedGraph,
)

# 特征维度固定（便于训练/推理对齐）。顺序即 feature_names，绝不随意插入。
FEATURE_NAMES = (
    # 节点类型 one-hot（7）
    "type_Drawing", "type_VecEntity", "type_VecBlock", "type_PdfPart",
    "type_PdfAssembly", "type_Solid3D", "type_MaterialRow",
    # 几何相对量（8）
    "bbox_w_norm", "bbox_h_norm", "bbox_area_norm", "aspect_ratio",
    "length_norm", "area_norm", "iou_max", "has_bbox",
    # 属性语义（8）
    "has_part_no", "has_parent_raw", "has_name", "has_material",
    "is_material_row", "make_buy", "make_self", "qty_norm",
    # 拓扑（6）
    "deg_in", "deg_out", "n_children", "n_parents", "n_modalities", "depth_hint",
    # 模态存在性（4）
    "mod_dwg", "mod_pdf", "mod_3d", "mod_db",
)
N_FEATURES = len(FEATURE_NAMES)

# 边特征（固定 6 维）
EDGE_FEATURE_NAMES = (
    "edge_type_onehot_pad", "confidence", "iou_2d", "is_parent_edge",
    "is_align_edge", "is_role_edge",
)
N_EDGE_FEATURES = len(EDGE_FEATURE_NAMES)


def _f(v: Any) -> float:
    """安全取 float：非数/Nan/Inf/None 一律 0.0（畸形输入不能毒化整张图）。"""
    try:
        x = float(v)
        return x if math.isfinite(x) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _clamp01(x: float) -> float:
    return 0.0 if x < 0.0 else (1.0 if x > 1.0 else x)


def to_tensor(g: FusedGraph, cfg: dict[str, Any] | None = None) -> GraphTensor:
    """把 G0 数值化为 GraphTensor。任何异常都由本函数内部兜住，返回空图而非抛。"""
    if not g or not g.nodes:
        return GraphTensor(feature_names=list(FEATURE_NAMES),
                           meta={"reason": "empty_graph"})
    try:
        return _to_tensor_impl(g)
    except Exception as e:                       # noqa: BLE001
        # 特征工程是增强链路，失败必须可降级：返回带告警的空图，由编排层回退 legacy
        return GraphTensor(feature_names=list(FEATURE_NAMES),
                           meta={"reason": "build_failed", "error": type(e).__name__})


def _to_tensor_impl(g: FusedGraph) -> GraphTensor:
    nodes = list(g.nodes.values())
    ids = [n.id for n in nodes]
    idx_of = {nid: i for i, nid in enumerate(ids)}

    # --- 预计算拓扑（一次扫边） ---
    deg_out = [0] * len(nodes)
    deg_in = [0] * len(nodes)
    n_children = [0] * len(nodes)
    n_parents = [0] * len(nodes)
    iou_max = [0.0] * len(nodes)
    depth_hint = [0.0] * len(nodes)
    for e in g.edges:
        si, di = idx_of.get(e.src), idx_of.get(e.dst)
        if si is None or di is None:
            continue
        deg_out[si] += 1
        deg_in[di] += 1
        if e.type == "ASSEMBLY_PARENT":
            n_children[si] += 1
            n_parents[di] += 1
            depth_hint[di] = max(depth_hint[di], depth_hint[si] + 1.0)
        if e.type in ("GEOM_ADJACENT", "CROSS_MODAL_ALIGN"):
            v = _f((e.attrs or {}).get("iou_2d"))
            iou_max[si] = max(iou_max[si], v)
            iou_max[di] = max(iou_max[di], v)

    # --- 全局归一化基准（相对量，不涉及绝对单位） ---
    boxes = []
    for n in nodes:
        b = n.attrs.get("bbox_2d")
        if isinstance(b, (list, tuple)) and len(b) == 4:
            w, h = abs(_f(b[2]) - _f(b[0])), abs(_f(b[3]) - _f(b[1]))
            if w > 0 and h > 0:
                boxes.append((w, h))
    max_w = max((w for w, _ in boxes), default=1.0) or 1.0
    max_h = max((h for _, h in boxes), default=1.0) or 1.0
    max_area = max((w * h for w, h in boxes), default=1.0) or 1.0
    max_len = max((_f(n.attrs.get("length")) for n in nodes), default=1.0) or 1.0
    max_area_attr = max((_f(n.attrs.get("area")) for n in nodes), default=1.0) or 1.0
    max_deg = max(max(deg_out, default=1), max(deg_in, default=1), 1)

    type_idx = {t: i for i, t in enumerate(NODE_TYPES)}
    features: list[list[float]] = []
    for i, n in enumerate(nodes):
        a = n.attrs or {}
        row = [0.0] * N_FEATURES

        # 类型 one-hot
        ti = type_idx.get(n.type)
        if ti is not None and ti < 7:
            row[ti] = 1.0

        # 几何
        b = a.get("bbox_2d")
        if isinstance(b, (list, tuple)) and len(b) == 4:
            w, h = abs(_f(b[2]) - _f(b[0])), abs(_f(b[3]) - _f(b[1]))
            row[7] = _clamp01(w / max_w)
            row[8] = _clamp01(h / max_h)
            row[9] = _clamp01((w * h) / max_area)
            row[10] = _clamp01(w / h) if h > 0 else 0.0
            row[14] = 1.0                       # has_bbox
        row[11] = _clamp01(_f(a.get("length")) / max_len)
        row[12] = _clamp01(_f(a.get("area")) / max_area_attr)
        row[13] = _clamp01(iou_max[i])

        # 属性语义
        row[15] = 1.0 if str(a.get("part_no") or n.part_no or "").strip() else 0.0
        row[16] = 1.0 if str(a.get("parent_raw") or "").strip() else 0.0
        row[17] = 1.0 if str(a.get("name") or a.get("block_name") or "").strip() else 0.0
        row[18] = 1.0 if str(a.get("material") or "").strip() else 0.0
        row[19] = 1.0 if a.get("is_material") else 0.0
        mt = str(a.get("make_type") or "")
        row[20] = 1.0 if ("外购" in mt or "buy" in mt.lower()) else 0.0
        row[21] = 1.0 if ("自制" in mt or "self" in mt.lower()) else 0.0
        row[22] = _clamp01(_f(a.get("qty")) / 100.0)

        # 拓扑（归一化）
        row[23] = _clamp01(deg_in[i] / max_deg)
        row[24] = _clamp01(deg_out[i] / max_deg)
        row[25] = _clamp01(n_children[i] / max_deg)
        row[26] = _clamp01(n_parents[i] / max_deg)
        row[27] = _clamp01(len(n.modalities) / 4.0)
        row[28] = _clamp01(depth_hint[i] / 8.0)

        # 模态
        mods = set(n.modalities or [])
        row[29] = 1.0 if "dwg" in mods else 0.0
        row[30] = 1.0 if "pdf" in mods else 0.0
        row[31] = 1.0 if "3d" in mods else 0.0
        row[32] = 1.0 if "db" in mods else 0.0

        features.append(row)

    # --- 边 ---
    edge_index: list[tuple[int, int]] = []
    edge_types: list[str] = []
    edge_features: list[list[float]] = []
    for e in g.edges:
        si, di = idx_of.get(e.src), idx_of.get(e.dst)
        if si is None or di is None:
            continue
        ea = e.attrs or {}
        ef = [0.0] * N_EDGE_FEATURES
        ef[0] = (EDGE_TYPES.index(e.type) + 1) / (len(EDGE_TYPES) + 1) if e.type in EDGE_TYPES else 0.0
        ef[1] = _clamp01(_f(ea.get("confidence")))
        ef[2] = _clamp01(_f(ea.get("iou_2d")))
        ef[3] = 1.0 if e.type == "ASSEMBLY_PARENT" else 0.0
        ef[4] = 1.0 if e.type == "CROSS_MODAL_ALIGN" else 0.0
        ef[5] = 1.0 if e.type == "ROLE_LINK" else 0.0
        edge_index.append((si, di))
        edge_types.append(e.type)
        edge_features.append(ef)

    return GraphTensor(
        node_ids=ids,
        node_types=[n.type for n in nodes],
        features=features,
        edge_index=edge_index,
        edge_types=edge_types,
        edge_features=edge_features,
        feature_names=list(FEATURE_NAMES),
        meta={
            "n_nodes": len(nodes), "n_edges": len(edge_index),
            "n_features": N_FEATURES, "n_edge_features": N_EDGE_FEATURES,
            "pdf_name": g.pdf_name,
        },
    )
