# -*- coding: utf-8 -*-
"""GNN 结构推理器 —— 模块间数据契约（唯一传递对象）。

★ 设计约束（2026-11-13）：
  · **零第三方依赖**：只用标准库 dataclasses/typing。本模块会被 web_api 在导入期
    间接引用，绝不能因为 torch/dgl/networkx 缺失而 ImportError 拖垮整站。
  · 所有契约都是**纯数据**（可 json.dumps 落库、可深拷贝），不持有 DB 连接/模型对象，
    保证「可追溯 + 可重放 + 可测试」。
  · 部件节点用 `part_no` 作 node_key（与前端 buildBomTree 同口径，绝不写中文名）。

★ 数据闭环整改（2026-11-13 审计后）：
  · **预测字典的键一律用 `row_key_of(pdf_name, seq)`，绝不用 fid**。
    cad_parse_parts 的真实主键是 (pdf_name, seq)；fid 在真实库里大量重复
    （WPDZ-2022-12.28整装图纸订单(1)：125 行仅 73 唯一 fid，'E-1' 出现 44 次），
    以 fid 为键会让 44 行共享同一个 parent 预测，写回时把 43 行正确父级改坏。
  · `fid` 仍保留在 GraphNode 上，只作**溯源属性**，不再作任何字典主键。
  · `key_schema` 写进审计载荷，保证「用什么键算出来的」可追溯、可重放。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


KEY_SCHEMA = "row_key/v2"


def row_key_of(pdf_name: str, seq: Any) -> str:
    """一行部件在本次推理内的唯一键（与落库主键 (pdf_name, seq) 同口径）。

    seq 一律先由调用方归一成字符串再传入，保证 reasoner / writer / train 三处
    算出完全相同的键；pdf_name 为空时仍可用 seq 保证图内不冲突。
    """
    return f"{pdf_name or ''}|{seq}"


# ---------------- 输入侧（三源，各自来自既有模块，形状见各模块 docstring） ----------------

@dataclass
class RawCAD:
    """M1 原生矢量解析产物。对应 backend/cad_parser.analyze 的 out。

    raw 是 cad_dxf._ezdxf_raw 的结构化字典，顶层含：
      lines / circles / arcs / polylines / texts / dims / inserts / leaders / layers /
      layouts / entity_total / by_layout（+ 可选 units / void_rects / block_layers）。
    product_tree / model_tree 由 cad_trees.build_model_tree 给出（父子取自明细表）。
    """
    raw: dict[str, Any] = field(default_factory=dict)
    product_tree: dict[str, Any] = field(default_factory=dict)
    model_tree: dict[str, Any] = field(default_factory=dict)
    drawing_meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class VlmParseResult:
    """M2 PDF/图像识别产物。对应 business_logic/biz_pdf_pipeline.run 输出。

    page_results 每页是 vlm_parse_page 的 JSON：
      {type, evidence, data:{product, product_no, assemblies:[{name,part_no,qty}],
                             purchased:[...], parts:[{part_no,parent,name,spec,...}]}}
    """
    page_facts: list[dict[str, Any]] = field(default_factory=list)
    page_results: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class SolidFeatureSet:
    """M3 三维特征产物。对应 frontend/biz_3d_vlm_extract.生成 / build_brep。

    solids 每项至少含 name / category / role / size:[W,D,H] / z0 / envelope；
    允许缺字段（3D 是可选预览通道，缺失不影响主链路）。
    """
    solids: list[dict[str, Any]] = field(default_factory=list)
    envelope: dict[str, Any] = field(default_factory=dict)


# ---------------- 中间侧（图） ----------------

@dataclass
class GraphNode:
    """异构图节点。id 全局唯一；type ∈ NODE_TYPES。"""
    id: str
    type: str
    attrs: dict[str, Any] = field(default_factory=dict)
    fid: str = ""                     # 仅溯源：cad_parse_parts.fid（真实库可重复，禁作主键）
    row_key: str = ""                 # 唯一行键 row_key_of(pdf_name, seq)；registry / 预测字典都用它
    part_no: str = ""                 # 关联 cad_parse_parts.part_no / 部件 node_key
    modalities: list[str] = field(default_factory=list)   # 带了哪些模态，供缺失处理
    sources: list[str] = field(default_factory=list)      # 可追溯：来源模块/页/图元索引


@dataclass
class GraphEdge:
    """异构图边。type ∈ EDGE_TYPES。"""
    src: str
    dst: str
    type: str
    attrs: dict[str, Any] = field(default_factory=dict)


@dataclass
class FusedGraph:
    """M4 产物：初始异构图 G0 + 实体注册表。

    用**纯 Python 邻接表**而非 networkx 对象：邻接表零依赖、可直接 json 化、便于测试。
    registry 的键是**唯一行键**（不是 fid），杜绝重复 fid 互相覆盖。
    """
    nodes: dict[str, GraphNode] = field(default_factory=dict)
    edges: list[GraphEdge] = field(default_factory=list)
    adj: dict[str, list[str]] = field(default_factory=dict)       # 出边邻接（src → [edge_idx]）
    registry: dict[str, Any] = field(default_factory=dict)        # row_key / part_no → node_id
    pdf_name: str = ""
    meta: dict[str, Any] = field(default_factory=dict)            # 对齐统计/告警，可追溯


@dataclass
class GraphTensor:
    """M5 产物：GNN 可消费的数值化图。

    ★ 不绑定 torch：features 用 list[float]（或 numpy 数组，但契约层不 import numpy）。
      reasoner 侧再按后端需要转 tensor。这样 builder 零依赖、可单测。
    """
    node_ids: list[str] = field(default_factory=list)
    node_types: list[str] = field(default_factory=list)
    features: list[list[float]] = field(default_factory=list)     # 与 node_ids 一一对应
    edge_index: list[tuple[int, int]] = field(default_factory=list)
    edge_types: list[str] = field(default_factory=list)
    edge_features: list[list[float]] = field(default_factory=list)
    feature_names: list[str] = field(default_factory=list)        # 特征可解释性
    meta: dict[str, Any] = field(default_factory=dict)


# ---------------- 输出侧（预测 / 落库） ----------------

@dataclass
class StructurePrediction:
    """M6 产物：结构补全建议。

    ★ 三个 dict 的键**全部是 row_key_of(pdf_name, seq)**，绝不用 fid。
      行数守恒是硬约束：正常推理下 len(parent) == len(parts)，少于行数即说明
      有行被覆盖/丢失，写回层必须整体拒绝（数据闭环守卫）。

    ★ node_type 不再产出恒 'P' 的占位预测：既有 cad_parse_parts.node_type 全库
      恒为 'P'，部件节点在 cad_parse_result.assemblies_json，恒 P 只是冗余噪声。
      is_assembly 只作为「建议」留在 structure_graph_json 供审计。
    """
    node_type: dict[str, dict[str, float]] = field(default_factory=dict)
    is_assembly: dict[str, float] = field(default_factory=dict)
    parent: dict[str, tuple[str, float]] = field(default_factory=dict)  # row_key → (父键原文, 分数)
    level: dict[str, int] = field(default_factory=dict)                 # row_key → level
    connections: list[tuple[str, str, str, float]] = field(default_factory=list)
    backend: str = "deterministic"      # deterministic | gnn
    confidence: float = 0.0
    key_schema: str = KEY_SCHEMA        # 可追溯：本预测用的键口径
    warnings: list[str] = field(default_factory=list)


@dataclass
class StructureWriteResult:
    """M7 产物：结构补全落库结果（可追溯）。"""
    ok: bool = False
    pdf_name: str = ""
    run_id: str = ""
    rows_scanned: int = 0
    rows_updated: int = 0
    rows_skipped: int = 0
    changed: list[dict[str, Any]] = field(default_factory=list)   # 每项含 seq/row_key/fid/before/after
    structure_graph_json: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    error: str = ""
    dry_run: bool = False


# ---------------- 常量（节点/边类型，SSOT） ----------------

NODE_TYPES = (
    "Drawing",        # 图纸根
    "VecEntity",      # 矢量图元（线/圆/弧/多段线/文字/标注/引线）
    "VecBlock",       # 矢量块引用 INSERT（装配组件）
    "PdfPart",        # PDF/VLM 识别出的部件
    "PdfAssembly",    # PDF/VLM 或 assemblies_json 的部件节点
    "Solid3D",        # 三维实体特征
    "MaterialRow",    # 派生材料行（kind=mat）
)

EDGE_TYPES = (
    "CONTAINS",            # 几何包含（确定性构造）
    "ASSEMBLY_PARENT",     # 装配父子/层级（★链接预测目标）
    "GEOM_ADJACENT",       # 几何邻接（候选边）
    "CONNECTS",            # 连接关系（★边分类目标）
    "CO_OCCURS",           # 共现（弱监督）
    "ATTRIB_SIM",          # 属性相似（弱监督）
    "CROSS_MODAL_ALIGN",   # 跨模态对齐（融合构造）
    "ROLE_LINK",           # 3D 结构角色约束
)

# 结构列：writer 只允许 UPDATE 这几列（SSOT：绝不碰 material/spec/qty/make_type）。
STRUCTURE_COLUMNS = ("parent", "level", "node_type")

# 连接关系类型
CONNECT_TYPES = ("weld", "screw", "insert", "glue", "none")
