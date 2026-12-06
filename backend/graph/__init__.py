# -*- coding: utf-8 -*-
"""backend.graph —— GNN 结构推理器（可选旁路，默认关闭）。

★ 导入安全：本包 `__init__` **只导出零依赖的契约与配置**，绝不 import
  torch / dgl / networkx / sqlalchemy / web_api。web_api 在导入期会经过这里，
  任何第三方依赖缺失都必须不会导致 ImportError（否则整站起不来）。

★ 用法（唯一入口）：
    from backend.graph import run_structure_reasoning
    res = run_structure_reasoning(pdf_name="X", parts=parts, assemblies=asms)
    # res.ok / res.rows_updated / res.structure_graph_json

  config.enabled=false（默认）时该调用是 no-op，零 DB / 零计算。
"""
from backend.graph.contracts import (
    EDGE_TYPES,
    NODE_TYPES,
    STRUCTURE_COLUMNS,
    FusedGraph,
    GraphEdge,
    GraphNode,
    GraphTensor,
    RawCAD,
    SolidFeatureSet,
    StructurePrediction,
    StructureWriteResult,
    VlmParseResult,
)
from backend.graph.config import load_gnn_config


def run_structure_reasoning(**kwargs):
    """懒加载编排入口：只在真正调用时才 import pipeline（避免导入期依赖链）。"""
    from backend.graph.pipeline import run
    return run(**kwargs)


__all__ = [
    "run_structure_reasoning", "load_gnn_config",
    "RawCAD", "VlmParseResult", "SolidFeatureSet",
    "FusedGraph", "GraphNode", "GraphEdge", "GraphTensor",
    "StructurePrediction", "StructureWriteResult",
    "NODE_TYPES", "EDGE_TYPES", "STRUCTURE_COLUMNS",
]
