# -*- coding: utf-8 -*-
"""M8 训练数据导出（离线，绝不进热路径）。

★ 定位：本项目短期内没有标注好的 GNN 权重。本模块只负责把**既有可信数据**
  转成可训练样本（弱标签），供将来自监督/主动学习使用；不在此训练模型、
  不 import torch、不被解析链路调用。

弱标签来源（全部是既有单一真源，不臆造）：
  · 节点标签：cad_parse_parts.node_type（现网恒 'P'）+ assemblies_json 部件节点；
  · 层级边标签：_compute_part_hierarchy 算出的 parent/level（与落库口径一致）；
  · 几何自监督信号：G0 的 CONTAINS / GEOM_ADJACENT / CO_OCCURS 边。
"""
from __future__ import annotations

import json
from typing import Any

from backend.graph.contracts import FusedGraph, GraphTensor, row_key_of


def export_training_sample(graph: FusedGraph,
                           tensor: GraphTensor,
                           parts: list[dict[str, Any]],
                           assemblies: list[dict[str, Any]] | None = None,
                           *, pdf_name: str = "") -> dict[str, Any]:
    """导出一条训练样本（纯数据，可 json 落盘）。异常返回带 error 的样本，不抛。"""
    out: dict[str, Any] = {"pdf_name": pdf_name, "schema": "gnn_train_sample/v1"}
    try:
        from business_logic import biz_bom_tree_build as _bt
        hier = _bt._compute_part_hierarchy(parts or [], assemblies or [])
    except Exception as e:                        # noqa: BLE001
        # silent-by-design: 层级真源不可用则本图不产出监督边，避免错误标签
        out["error"] = f"hierarchy_unavailable: {type(e).__name__}"
        hier = {}

    # ★ 弱标签也必须用唯一行键：以 fid 为键会让重复 fid 的多行只留一个标签，
    #   导出的训练样本本身就「丢行」，违反数据闭环（WPDZ 125 行仅 73 唯一 fid）。
    #   fid 仍保留在 parent_edges 里作溯源字段，但不再作任何字典主键。
    node_labels: dict[str, str] = {}
    for i, row in enumerate(parts or []):
        seq = str(row.get("seq") or "").strip() or str(i)
        node_labels[row_key_of(pdf_name, seq)] = str(row.get("node_type") or "P")

    parent_edges: list[dict[str, Any]] = []
    for i, row in enumerate(parts or []):
        h = hier.get(i) or {}
        seq = str(row.get("seq") or "").strip() or str(i)
        parent_edges.append({
            "row_key": row_key_of(pdf_name, seq),
            "fid": str(row.get("fid") or ""),
            "seq": seq,
            "parent": str(h.get("parent") or ""),
            "level": str(h.get("level") or "0"),
            "node_type": str(h.get("node_type") or "P"),
        })

    out.update({
        "n_nodes": len(tensor.node_ids),
        "n_edges": len(tensor.edge_index),
        "feature_names": list(tensor.feature_names),
        "features": tensor.features,
        "node_ids": list(tensor.node_ids),
        "node_types": list(tensor.node_types),
        "edge_index": [list(p) for p in tensor.edge_index],
        "edge_types": list(tensor.edge_types),
        "node_labels": node_labels,
        "parent_edges": parent_edges,
        "self_supervised_edges": [
            {"src": e.src, "dst": e.dst, "type": e.type}
            for e in (graph.edges if graph else [])
            if e.type in ("CONTAINS", "GEOM_ADJACENT", "CO_OCCURS")
        ][:10000],
    })
    return out


def dump_sample(sample: dict[str, Any], path: str) -> bool:
    """写 JSONL 一行；失败返回 False，不抛（离线工具不该拖垮任何流程）。"""
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(sample, ensure_ascii=False) + "\n")
        return True
    except Exception:                            # noqa: BLE001
        # silent-by-design: 磁盘不可写只影响离线导出
        return False
