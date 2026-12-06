# -*- coding: utf-8 -*-
"""biz_drawing_ir —— PNG 图纸解析流水线各阶段的「中间表示（IR）单一事实来源。

为什么存在
----------
每个算法（视图分类 / 尺寸链解算 / 拓扑重建 / 去重聚合）都只认 IR、只产 IR，
不直接耦合上游（VLM 多模态读图）或下游（BOM 落库）。这样：
  · 每个算法可独立单测、可换实现（今天用 VLM，明天换矢量解析）；
  · 阶段间用 IR 传递，配合「审计门」做线索保全校验（见 biz_dimension_solver /
    biz_topology 的 unresolved_clues 字段）；
  · 与现有 DWG 链路（cad_dim_anchor.biz_dim_reconcile）互不耦合，仅借用
    `spec_of` 的 'L*W*T' 字符串约定。

公差约定
--------
尺寸只信明确标注（硬约束），不用屏幕像素直接换算（见 biz_dimension_solver）。
容差用「绝对值 + 相对值」取大者，避免 18.5 因四舍五入被误判冲突。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from common.spec_lwh import format_lwh

# ---- 公差常量（与 cad_dim_anchor.EDGE_TOL_MM 同量级，但语义不同：这是尺寸对账容差）----
# ★ 2026-11-23 合并：旧 dimension_rules 已删除，绝对/相对容差统一读 dim_chain_rules。
DIM_TOL_REL = 0.005       # 配置缺项时的兜底相对容差（0.5%）


def _get_dim_tol_params():
    """从尺寸链规则读 (绝对容差 mm, 相对容差比例)。读不到退回 1.0 / 0.005。"""
    from business_logic.bom_rules import get_rules as _get_rules
    cfg = _get_rules("dim_chain_rules") or {}
    try:
        abs_tol = float(cfg.get("base_tol_mm", 1.0))
    except (TypeError, ValueError):
        abs_tol = 1.0
    try:
        rel_tol = float(cfg.get("tol_rel", DIM_TOL_REL))
    except (TypeError, ValueError):
        rel_tol = DIM_TOL_REL
    return abs_tol, rel_tol


def dim_tolerance(value_mm: float) -> float:
    """单条尺寸约束的可接受偏差 = max(绝对容差, 相对容差)。"""
    abs_tol, rel_tol = _get_dim_tol_params()
    return max(abs_tol, abs(value_mm) * rel_tol)


def spec_of(l: float, w: float, t: float) -> str:
    """拼 'L*W*T'；格式口径统一在 common.spec_lwh（原序，不重排）。"""
    return format_lwh(l, w, t)


# ============================ 视图层 ============================
@dataclass
class ViewIR:
    """一张切分出的视图（立面 / 内部结构 / 竖剖 / 横剖）。"""
    view_id: str
    view_type: str                 # 'facade' | 'structure' | 'vsection' | 'hsection' | 'unknown'
    bbox: tuple = (0, 0, 0, 0)     # (x0, y0, x1, y1) 像素
    scale_px_per_mm: float = 0.0   # 标定后的像素/毫米
    confidence: float = 0.0        # 0~1，视图分类置信


# ============================ 尺寸层 ============================
@dataclass
class Span:
    """一个待求长度的线段/跨度（如某块板宽、总宽、收口间隙）。"""
    id: str
    prior_mm: Optional[float] = None   # 像素测量换算来的先验长度（可选，权重低）
    prior_w: float = 0.0               # 先验权重（0 = 无先验，仅靠约束求）


@dataclass
class DimConstraint:
    """一条尺寸约束。

    type='eq'  : spans[0] == value   （单段标注，如「18」）
    type='sum' : Σ spans == value     （组合标注覆盖若干子段，如「185 = 18+149+18」）
    """
    type: str
    spans: list
    value: float
    weight: float = 1.0               # 标注置信权重（标注类默认 1.0，先验派生可下调）


# ============================ 板件 / 柜体层 ============================
@dataclass
class PanelIR:
    """一块板件（拓扑重建的输入原子单位）。"""
    role: str              # top/bottom/left/right/back/mid/shelf/door/drawer_panel/...
    width_mm: float
    depth_mm: float
    height_mm: float
    thickness_mm: float
    x: float = 0.0        # 柜体局部坐标（用于几何闭合成盒 / 去重，可空）
    y: float = 0.0
    parent_id: str = ""
    source_view: str = ""
    material: str = ""    # 计价键（分类阶段填；可空，爆炸时回落占位）


@dataclass
class CabinetSpec:
    """一份「待重建的柜体描述」——由步骤 4~5（尺寸链 + 坐标语义/板厚）产出。"""
    cabinet_id: str
    outer_w: float
    outer_d: float
    outer_h: float
    net_w: Optional[float] = None
    net_d: Optional[float] = None
    net_h: Optional[float] = None
    position_key: str = ""      # 归一化位置（立面图 vs 内部结构图去重用）
    view_source: str = ""
    panels: list = field(default_factory=list)     # List[PanelIR]
    shelves: int = 0            # 活层数量（读标注 ×N）
    drawers: list = field(default_factory=list)    # List[DrawerSpec]


@dataclass
class DrawerSpec:
    """一个抽屉（按规则表爆炸为子件）。"""
    drawer_id: str
    width_mm: float
    depth_mm: float
    height_mm: float
    face_height_mm: Optional[float] = None   # 面板高（常与 height 不同）
    t_face: float = 18.0
    t_side: float = 15.0
    t_bottom: float = 5.0
    material: str = ""


@dataclass
class BomRow:
    """拓扑重建产出的 BOM 行（尚未落库，可供 build_rows / 去重聚合消费）。"""
    cabinet_id: str
    node_type: str       # cabinet / board / shelf / drawer_part
    part_no: str
    name: str
    spec: str            # 'L*W*T'
    material: str
    qty: float
    thickness_mm: float = 0.0


@dataclass
class CabinetIR:
    """重建后的柜体（含去重身份键与爆炸出的 BOM 行）。"""
    cabinet_id: str
    identity_key: str
    outer_w: float
    outer_d: float
    outer_h: float
    net_w: Optional[float]
    net_d: Optional[float]
    net_h: Optional[float]
    panels: list = field(default_factory=list)
    shelves: int = 0
    drawers: list = field(default_factory=list)    # List[BomRow 子集]
    bom_rows: list = field(default_factory=list)    # List[BomRow]
    confidence: float = 1.0
    unresolved_clues: list = field(default_factory=list)
