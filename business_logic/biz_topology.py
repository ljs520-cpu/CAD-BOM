# -*- coding: utf-8 -*-
"""biz_topology —— 拓扑重建与柜体 IR（优化方案 B）。

核心思想：**把图纸上的线条聚成「构件」，再按家具构造文法闭合成柜体**，而不是把每一条线当一个部件。
  · 柜体 = 顶板 + 底板 + 左/右侧板 + 背板 闭合成盒（板厚来自剖图、外尺寸来自立面）；
  · 活层 / 抽屉 = 插入子件（活层读标注 ×N，抽屉按规则表爆炸）；
  · 跨视图同柜（立面图 vs 内部结构图）用**柜体身份键**去重，只计一次；
  · 抽屉爆炸规则表：(面板×1) + (两侧板×2) + (前后板×2) + (底板×1)，
    维度由抽屉外尺寸按构造推导，不直接猜。

全部为纯函数，输入/输出都是 biz_drawing_ir 里的 IR，便于单测与接 VLM。
"""
from __future__ import annotations


from .biz_drawing_ir import (
    CabinetSpec, CabinetIR, PanelIR, DrawerSpec, BomRow, spec_of,
)


# 构件角色 → 板件类型名（用于 BOM 行名称）
ROLE_PARTTYPE = {
    "top": "顶板", "bottom": "底板", "left": "左侧板", "right": "右侧板",
    "back": "背板", "mid": "中隔板", "shelf": "活层", "door": "门板",
}
# 抽屉子件角色 → 名称
DRAWER_PARTTYPE = {
    "drawer_panel": "抽面板", "drawer_side": "抽侧板",
    "drawer_front_back": "抽前后板", "drawer_bottom": "抽底板",
}


# 尺寸量化步长（mm）：吸收跨视图 ±1~2mm 的标注/取整噪声，避免「同柜异视图」被拆成两份
IDENTITY_QUANTIZE_MM = 5


def cabinet_identity_key(spec: CabinetSpec) -> str:
    """柜体身份键 = 量化外尺寸(±容差) + 归一化位置。

    立面图与内部结构图描绘同一柜体（尺寸常因取整差 1~2mm）→ 量化后同键 → 去重只计一次。
    量化步长 IDENTITY_QUANTIZE_MM=5mm，可吸收 ±2.5mm 噪声；家具柜体外尺寸多为
    10/20/50mm 步进，5mm 量化不会误并真正不同的柜体，位置键再兜底区分并排柜。
    """
    q = IDENTITY_QUANTIZE_MM
    dims = (round(spec.outer_w / q) * q,
            round(spec.outer_d / q) * q,
            round(spec.outer_h / q) * q)
    pos = (spec.position_key or "").strip()
    return "%dx%dx%d@%s" % (dims[0], dims[1], dims[2], pos)


def dedup_cabinets(specs: list) -> dict:
    """按身份键合并同柜（跨视图重复出现只保留一份，聚合板件/活层/抽屉）。"""
    merged: dict = {}
    for s in specs:
        key = cabinet_identity_key(s)
        if key not in merged:
            merged[key] = {
                "spec": s, "panels": list(s.panels), "shelves": s.shelves,
                "drawers": list(s.drawers), "views": [s.view_source or "?"],
            }
        else:
            m = merged[key]
            m["panels"].extend(s.panels)
            m["shelves"] += s.shelves
            m["drawers"].extend(s.drawers)
            if s.view_source and s.view_source not in m["views"]:
                m["views"].append(s.view_source)
    return merged


def explode_drawer(d: DrawerSpec) -> list:
    """抽屉爆炸规则表：面板×1 + 两侧板×2 + 前后板×2 + 底板×1。

    维度推导（抽屉盒外尺寸 W×D×H，面板高 Hf）：
      · 面板     : W × Hf × t_face
      · 侧板×2   : D × H  × t_side   （左/右，沿深度方向）
      · 前后板×2 : W × H  × t_side   （前/后，沿宽度方向）
      · 底板×1   : W × D  × t_bottom
    """
    W, D, H = d.width_mm, d.depth_mm, d.height_mm
    Hf = d.face_height_mm if d.face_height_mm is not None else H
    mat = d.material or ""
    rows = [
        BomRow(d.drawer_id, "drawer_part", d.drawer_id + "-P", DRAWER_PARTTYPE["drawer_panel"],
               spec_of(W, Hf, d.t_face), mat, 1, d.t_face),
        BomRow(d.drawer_id, "drawer_part", d.drawer_id + "-S", DRAWER_PARTTYPE["drawer_side"],
               spec_of(D, H, d.t_side), mat, 2, d.t_side),
        BomRow(d.drawer_id, "drawer_part", d.drawer_id + "-FB", DRAWER_PARTTYPE["drawer_front_back"],
               spec_of(W, H, d.t_side), mat, 2, d.t_side),
        BomRow(d.drawer_id, "drawer_part", d.drawer_id + "-B", DRAWER_PARTTYPE["drawer_bottom"],
               spec_of(W, D, d.t_bottom), mat, 1, d.t_bottom),
    ]
    return rows


def _panel_bomrow(cab_id: str, i: int, p: PanelIR) -> BomRow:
    ptype = ROLE_PARTTYPE.get(p.role, p.role)
    spec = spec_of(p.width_mm, p.depth_mm, p.thickness_mm)
    return BomRow(cab_id, "board", "%s-%s%d" % (cab_id, p.role, i),
                  ptype, spec, p.material or "", 1, p.thickness_mm)


def _shelf_rows(cab_id: str, shelves: int, spec: CabinetSpec) -> list:
    if shelves <= 0:
        return []
    # 活层尺寸用净内尺寸（无则退回外尺寸扣 36mm 估板厚余量）
    iw = spec.net_w if spec.net_w else max(0.0, spec.outer_w - 36)
    idp = spec.net_d if spec.net_d else max(0.0, spec.outer_d - 36)
    t = 18.0
    mat = ""
    return [BomRow(cab_id, "shelf", "%s-SH%d" % (cab_id, k + 1), "活层",
                   spec_of(iw, idp, t), mat, 1, t) for k in range(shelves)]


def reconstruct_cabinets(specs: list) -> list:
    """主入口：柜体规格列表 → 去重 → 闭合成 CabinetIR（含爆炸 BOM 行）。

    返回 list[CabinetIR]。
    """
    merged = dedup_cabinets(specs)
    out: list = []
    for key, m in merged.items():
        s: CabinetSpec = m["spec"]
        cab_id = s.cabinet_id
        unresolved = []
        if not (s.outer_w and s.outer_d and s.outer_h):
            unresolved.append("柜体缺少完整外尺寸: %s" % cab_id)
        for p in m["panels"]:
            if not p.thickness_mm:
                unresolved.append("板件缺少板厚: %s/%s" % (cab_id, p.role))

        bom: list = []
        for i, p in enumerate(m["panels"]):
            bom.append(_panel_bomrow(cab_id, i, p))
        bom.extend(_shelf_rows(cab_id, m["shelves"], s))
        for d in m["drawers"]:
            bom.extend(explode_drawer(d))

        conf = 1.0 if not unresolved else 0.5
        out.append(CabinetIR(
            cabinet_id=cab_id, identity_key=key,
            outer_w=s.outer_w, outer_d=s.outer_d, outer_h=s.outer_h,
            net_w=s.net_w, net_d=s.net_d, net_h=s.net_h,
            panels=list(m["panels"]), shelves=m["shelves"], drawers=list(m["drawers"]),
            bom_rows=bom, confidence=conf, unresolved_clues=unresolved,
        ))
    return out
