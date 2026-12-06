# -*- coding: utf-8 -*-
"""图纸类型路由（Drawing Family Router）—— 先判图种，再决定用哪套取数算法。

## 为什么必须做

2026-12-01 实测 A12：图面是 `FRONT ELEVATION / PLAN SECTION / SECTION / DETAIL /
KEY PLAN` 的建筑立面（幕墙/木饰面 mock-up），但旧链路只按「有标题栏 + 有立面/剖面/
平面」判成「产品总装图」，于是继续走橱柜板件 BOM —— 结果 components=0，用户看到
「体检完了但没数据」。

A12 不是家具柜体图，继续用同一套 BOM 管线是**算法路线错**，不是模型没读懂。
必须先判图种，再按图种选择确定性几何提取器。

## 借鉴 Multiview2BIM 的部分（不是照搬 YOLO）

`hyunjun97/Multiview2BIM` 的核心不是某个分割模型，而是**阶段分离**：

    视图分类 → 各视图独立几何提取 → 跨视图对应/融合 → BIM 实例化 → 比例标定

它把 LMM 只用于「读纸张/比例」这类标定，不用于几何；几何由实例分割 +
骨架化/向量化确定性完成。我们没有标注数据、且输入是 DWG 矢量，因此把第一段
换成 ezdxf/cadrender 的**确定性图元**，只保留它的阶段边界与跨视图融合思想：

    图种/视图分类 → 图元/轮廓几何 → 视图内语义 → 跨视图匹配 → 业务清单

## 本模块只做路由，不做识别

输出 `family / domain / views / data_route`，供 preflight、解析和人工确认共用；
不读 CAD 文件、不调模型、不写库，纯函数，可单测。
"""
from __future__ import annotations

import re

# ---------------------------------------------------------------------------
# 图种定义
# ---------------------------------------------------------------------------
FAMILY_CN = {
    "floor_plan": "户型/平面图",
    "architecture_plan": "建筑平面图",
    "furniture_plan": "家具平面/布置图",
    "architecture_elevation": "建筑立面图",
    "architecture_section": "建筑剖面图",
    "architecture_multiview": "建筑立面+剖切+大样",
    "architecture_detail": "建筑节点大样",
    "furniture_assembly": "家具产品总装/三视图",
    "furniture_multiview": "家具立面+平切+大样",
    "furniture_detail": "家具节点大样",
    "part": "部件/下料/展开图",
    "multiview_unknown": "多视图（待判定域）",
    "legend": "图例/材料说明",
    "unknown": "未判定图种",
}

DOMAIN_CN = {
    "architecture": "建筑/室内装饰",
    "furniture": "家具/门柜产品",
    "mixed": "建筑与家具混合",
    "unknown": "未判定",
}

# 图种 → 处理路线。engine 只是给调度器看的实现口径，不代表已经实现。
# 关键：architecture_* 的 bom_policy 不是 furniture_bom，不允许把立面/大样
# 硬塞进橱柜板件 BOM。
ROUTES = {
    "floor_plan": {
        "id": "cv_plan",
        "label": "CV 平面几何解析",
        "engine": "deterministic-cad-cv",
        "extractors": ["wall_centerline", "room_polygon", "opening_host",
                       "slab_outline", "cabinet_footprint"],
        "outputs": ["walls", "rooms", "openings", "footprints"],
        "bom_policy": "none",
    },
    "architecture_plan": {
        "id": "cv_arch_plan",
        "label": "建筑平面几何解析",
        "engine": "deterministic-cad-cv",
        "extractors": ["wall_centerline", "room_polygon", "opening_host",
                       "slab_outline", "core_axis"],
        "outputs": ["walls", "rooms", "openings", "slab"],
        "bom_policy": "none",
    },
    "furniture_plan": {
        "id": "cv_furniture_plan",
        "label": "家具平面布置解析",
        "engine": "deterministic-cad-cv",
        "extractors": ["cabinet_footprint", "wall_obstacle", "door_swing"],
        "outputs": ["footprints", "obstacles"],
        "bom_policy": "none",
    },
    "architecture_elevation": {
        "id": "cv_facade",
        "label": "立面 CV 几何 + 饰面清单",
        "engine": "deterministic-cad-cv",
        "extractors": ["outer_silhouette", "panel_grid", "seam_lines",
                       "material_hatch", "dimension_chain", "finish_schedule"],
        "outputs": ["silhouette", "panels", "finishes", "dimension_chains"],
        "bom_policy": "finish_takeoff",
    },
    "architecture_section": {
        "id": "cv_section_profile",
        "label": "剖面 CV 轮廓 + 构造层",
        "engine": "deterministic-cad-cv",
        "extractors": ["profile_loop", "layer_thickness", "connection_nodes",
                       "dimension_chain"],
        "outputs": ["profiles", "layers", "connections"],
        "bom_policy": "layer_takeoff",
    },
    "architecture_multiview": {
        "id": "cv_facade_multiview",
        "label": "建筑多视图融合（立面/剖切/大样）",
        "engine": "deterministic-cad-cv + multiview-match",
        "extractors": ["view_group", "outer_silhouette", "panel_grid",
                       "profile_loop", "view_match", "finish_schedule",
                       "detail_attach"],
        "outputs": ["facade_model", "panels", "profiles", "finishes", "nodes"],
        "bom_policy": "finish_takeoff",
    },
    "architecture_detail": {
        "id": "cv_detail_node",
        "label": "节点大样解析",
        "engine": "deterministic-cad-cv",
        "extractors": ["node_outline", "layer_stack", "fastener_symbols",
                       "dimension_chain"],
        "outputs": ["nodes", "layers", "fasteners"],
        "bom_policy": "attach_parent",
    },
    "furniture_assembly": {
        "id": "furniture_bom",
        "label": "家具三视图 BOM",
        "engine": "cad-ir + dimension-solver + topology",
        "extractors": ["view_group", "projection_check", "dimension_solver",
                       "panel_topology", "bom_expand"],
        "outputs": ["panels", "bom_rows"],
        "bom_policy": "furniture_bom",
    },
    "furniture_multiview": {
        "id": "furniture_multiview_bom",
        "label": "家具立面/平切/大样多视图结构还原",
        "engine": "cad-vector + section-sweep + cross-view-match",
        "extractors": ["view_group", "elevation_panel_grid",
                       "plan_section_sweep", "section_profile",
                       "detail_attach", "dimension_solver", "bom_expand"],
        "outputs": ["structure", "panels", "bom_rows"],
        "bom_policy": "furniture_bom",
    },
    "furniture_detail": {
        "id": "furniture_detail",
        "label": "家具节点大样",
        "engine": "deterministic-cad-cv",
        "extractors": ["node_outline", "dimension_chain", "hardware_symbols"],
        "outputs": ["nodes", "hardware"],
        "bom_policy": "attach_parent",
    },
    "part": {
        "id": "part_takeoff",
        "label": "部件/下料图取数",
        "engine": "cad-ir + part-dimension",
        "extractors": ["part_outline", "hole_contour", "dimension_chain",
                       "quantity_text"],
        "outputs": ["part_rows"],
        "bom_policy": "part_bom",
    },
    "multiview_unknown": {
        "id": "manual_classify",
        "label": "多视图待人工定域",
        "engine": "classify-then-route",
        "extractors": ["view_group"],
        "outputs": ["view_inventory"],
        "bom_policy": "hold",
    },
    "legend": {
        "id": "text_legend",
        "label": "图例/材料说明栏",
        "engine": "text-table",
        "extractors": ["legend_table"],
        "outputs": ["legend_items"],
        "bom_policy": "none",
    },
    "unknown": {
        "id": "manual_classify",
        "label": "未判定，先人工选路线",
        "engine": "manual",
        "extractors": [],
        "outputs": [],
        "bom_policy": "hold",
    },
}

# 视图词表：中英双语。A12 的标题是英文，旧词表只认中文，所以漏判。
_VIEW_TOKENS = {
    "detail": ("大样", "节点", "详图", "局部放大", "detail", "enlarged"),
    "section": ("剖面", "剖视", "横剖", "竖剖", "section"),
    "elevation": ("立面", "正立面", "侧立面", "elevation", "front elevation"),
    "plan": ("平面", "俯视", "key plan", "floor plan", "plan"),
}

# 域强证据：只收「建筑/幕墙/室内」独有词，不收泛化的「立面」——家具也有立面图。
# 同样不收 MOCK UP / LIGHTING LIST / KEY PLAN：珠宝柜、展柜的 mock-up 也大量使用。
_ARCH_TOKENS = (
    "curtain wall", "facade", "architectural", "architecture",
    "幕墙", "建筑", "室内设计", "石材", "铝板",
)
# 家具/门柜/珠宝展柜强证据：出现三个以上，或明细栏 >0，就按家具域。
_FURN_TOKENS = (
    "橱柜", "衣柜", "柜体", "书柜", "鞋柜", "电视柜", "门扇", "垭口",
    "台面", "抽屉", "层板", "底板", "踢脚线", "封边", "板件", "五金",
    "部件图", "下料", "展开图", "bom", "明细栏", "产品名称",
    # 珠宝/展柜/陈列柜
    "jewelry", "jewellery", "display case", "display cabinet", "showcase",
    "vitrine", "adjustable shelf", "adjustable shelves", "access panel",
    "珠宝", "首饰", "展示柜", "陈列柜", "饰品柜", "展柜", "玻璃展示",
    "可调节层板", "检修口", "金属网", "不锈钢", "玻璃",
)
_DETAIL_ONLY = ("detail", "enlarged", "section detail")
_JEWELRY_TOKENS = (
    "jewelry", "jewellery", "jewel", "display case", "display cabinet",
    "showcase", "vitrine", "珠宝", "首饰", "展示柜", "陈列柜", "饰品柜",
    "展柜", "玻璃展示", "可调节层板", "adjustable shelf", "adjustable shelves",
)
_LEGEND_TOKENS = ("图例", "填充说明", "材料说明", "材料表", "legend", "keynote")
_PART_TOKENS = ("下料", "展开", "开料", "部件图", "加工图", "cutting list")

_VIEW_RE = {k: re.compile("|".join(re.escape(x) for x in v), re.I)
            for k, v in _VIEW_TOKENS.items()}


def _strings(texts):
    """texts 可以是字符串、dict 列表或已裁好的字符串列表。"""
    out = []
    for t in texts or []:
        if isinstance(t, str):
            s = t
        elif isinstance(t, dict):
            s = str(t.get("text") or t.get("content") or "")
        else:
            s = str(t or "")
        s = s.strip()
        if s:
            out.append(s)
    return out


def _hits(text, tokens):
    low = text.lower()
    return [w for w in tokens if w.lower() in low]


def _meta_strings(meta):
    meta = meta or {}
    return [str(meta.get(k) or "") for k in ("name", "drawing_no", "title", "file")
            if str(meta.get(k) or "").strip()]


def classify_texts(texts, meta=None, row_count=0):
    """判图种 + 定域 + 给处理路线。纯函数。

    texts: 图面文字（字符串 / dict 列表）
    meta : {name, drawing_no, title, file}，用于标题栏身份
    row_count: BOM 明细栏行数；>0 是家具产品的权威证据
    """
    meta = meta or {}
    strs = _strings(texts) + _meta_strings(meta)
    text = "\n".join(strs)

    views = {}
    for view, rx in _VIEW_RE.items():
        hits = rx.findall(text)
        views[view] = len(hits)
    view_set = {k for k, n in views.items() if n}
    view_count = len(view_set)

    arch_hits = _hits(text, _ARCH_TOKENS)
    furn_hits = _hits(text, _FURN_TOKENS)
    jewelry_hits = _hits(text, _JEWELRY_TOKENS)
    part_hits = _hits(text, _PART_TOKENS)
    legend_hits = _hits(text, _LEGEND_TOKENS)

    # 明细栏是家具产品的最高优先级证据；建筑说明栏不会出现 BOM 明细行。
    # 珠宝展柜的 MOCK UP / LIGHTING LIST / FRONT ELEVATION 不是建筑幕墙证据：
    # 它们描述的是「柜体样柜 + 柜内灯光」，因此珠宝/展柜词一出现就归家具域。
    if int(row_count or 0) > 0 or jewelry_hits:
        domain = "furniture"
    elif len(arch_hits) >= 3 and len(furn_hits) <= 3:
        domain = "architecture"
    elif len(furn_hits) >= 2 and len(arch_hits) < 3:
        domain = "furniture"
    elif arch_hits and furn_hits:
        domain = "mixed"
    elif arch_hits:
        domain = "architecture"
    elif furn_hits:
        domain = "furniture"
    else:
        domain = "unknown"

    family = "unknown"
    if legend_hits and not view_set:
        family = "legend"
    elif part_hits and "elevation" not in view_set and "plan" not in view_set:
        family = "part"
    elif view_set == {"detail"}:
        family = "architecture_detail" if domain in ("architecture", "mixed") else "furniture_detail"
    elif view_set == {"plan"}:
        if domain in ("architecture", "mixed"):
            family = "architecture_plan"
        elif domain == "furniture":
            family = "furniture_plan"
        else:
            family = "floor_plan"
    elif view_set == {"elevation"}:
        family = "architecture_elevation" if domain in ("architecture", "mixed") else "furniture_assembly"
    elif view_set == {"section"}:
        family = "architecture_section" if domain in ("architecture", "mixed") else "furniture_assembly"
    elif view_count >= 2:
        if domain in ("architecture", "mixed"):
            family = "architecture_multiview"
        elif domain == "furniture":
            # 家具柜体的「立面 + 平切 + 大样」不是标准三视图，不能直接套
            # furniture_assembly 的「主/俯/左」投影；需要走截面扫掠 + 大样挂接。
            if "elevation" in view_set and "section" in view_set and ("plan" in view_set or "detail" in view_set):
                family = "furniture_multiview"
            else:
                family = "furniture_assembly"
        else:
            family = "multiview_unknown"

    # 有明细栏但没读到视图标题（PDF 文字块常这样）→ 仍是家具产品图；
    # 明细则本身就是「这张图描述一个产品」的权威证据。
    if int(row_count or 0) > 0 and family in ("unknown", "furniture_detail"):
        family = "furniture_assembly"

    route = dict(ROUTES.get(family) or ROUTES["unknown"])
    route["family"] = family
    route["family_cn"] = FAMILY_CN.get(family, family)

    evidence = []
    if jewelry_hits:
        evidence.append("珠宝/展柜域证据：" + "、".join(jewelry_hits[:5]))
    if arch_hits:
        evidence.append("建筑域证据：" + "、".join(arch_hits[:5]))
    if furn_hits:
        evidence.append("家具域证据：" + "、".join(furn_hits[:5]))
    if view_set:
        evidence.append("视图：" + "/".join(sorted(view_set)))
    if int(row_count or 0) > 0:
        evidence.append("明细栏 %d 行 → 家具产品" % int(row_count))

    return {
        "family": family,
        "family_cn": FAMILY_CN.get(family, family),
        "domain": domain,
        "domain_cn": DOMAIN_CN.get(domain, domain),
        "views": views,
        "view_set": sorted(view_set),
        "view_count": view_count,
        "bom_policy": route.get("bom_policy"),
        "data_route": route,
        "is_product_drawing": family in ("furniture_assembly", "furniture_multiview", "part"),
        "evidence": evidence,
    }


def is_furniture_bom(family):
    """该图种是否应该走家具 BOM；architecture_* / floor_plan / detail 都不走。"""
    return str(family or "") in ("furniture_assembly", "furniture_multiview", "part")


def texts_from_cad(path):
    """用 cadrender 快速取 CAD 文字（DWG/DXF，不 readfile 122MB DXF）。"""
    try:
        import cadrender
        doc = cadrender.open(str(path))
        return [str(x.get("text") or "") for x in (doc.texts() or [])]
    except Exception:                                      # noqa: BLE001
        return []


def enrich_preflight(rep, path):
    """给体检报告补图种/路线；已有可信图种则跳过。只用于 CAD 的兜底（缓存报告）。

    `preflight` 的新快路只有纸张清单、没有逐字文本，可能先写入 unknown；
    unknown 不是可信结论，这里用 cadrender 文字重新判一次。
    """
    if not isinstance(rep, dict):
        return rep
    details = rep.setdefault("details", {})
    current = details.get("drawing_family") or {}
    if current.get("family") and current.get("family") not in ("unknown", "multiview_unknown"):
        return rep
    ext = str(path or "").lower().rsplit(".", 1)[-1]
    if ext not in ("dwg", "dxf"):
        return rep
    fam = classify_texts(texts_from_cad(path),
                         meta={"name": rep.get("file") or path},
                         row_count=0)
    details["drawing_family"] = fam
    details["data_route"] = fam.get("data_route")
    details["drawing_domain"] = fam.get("domain")
    details["bom_policy"] = fam.get("bom_policy")
    if fam.get("domain") == "architecture":
        rep.setdefault("warnings", []).append(
            "图种判定：%s（%s）→ 家具 BOM 不适用，应走「%s」"
            % (fam.get("family_cn"), fam.get("domain_cn"),
               (fam.get("data_route") or {}).get("label", "")))
    return rep
