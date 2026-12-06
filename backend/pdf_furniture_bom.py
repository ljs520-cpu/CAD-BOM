# -*- coding: utf-8 -*-
"""家具三视图 PDF → 板式柜体 BOM 规则模板（离线兜底）。

只处理「有总宽/深/高 + 三视图/柜类语义、但没有明细表」的 PDF。
钢结构 PDF 走 `pdf_bom_build.build_bom`；本模块在规则主干 0 行且视觉模型不可用时兜底。
所有行明确标 `_inferred=True`，规格按总尺寸推算，不冒充图面实测尺寸。
"""
from __future__ import annotations

import re
from itertools import combinations
from typing import Dict, List, Optional, Tuple


def _clean(v) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()


def _i(v, default=0) -> int:
    try:
        return int(round(float(v)))
    except Exception:                                        # noqa: BLE001
        return default


def _dims(facts: dict) -> Optional[Tuple[int, int, int]]:
    t = (facts or {}).get("title") or {}
    od = t.get("overall_dims") or {}
    w, d, h = _i(od.get("width")), _i(od.get("depth")), _i(od.get("height"))
    if not (w and d and h):
        dims = (facts or {}).get("dimensions") or {}
        w, d, h = _i(dims.get("product_width")), _i(dims.get("product_depth")), _i(dims.get("product_height"))
    if not (w and d and h):
        return None
    return w, d, h


def _all_text(facts: dict) -> str:
    return " ".join(str(x.get("t") or "") for x in (facts or {}).get("text_items") or [])


def _width_rows(facts: dict, total_w: int) -> List[Tuple[float, List[int]]]:
    """按图面文字纵坐标分行，取「三个并排宽度」的标注行。

    B12217 这类三视图同一页有两组三联尺寸：
      · 上部软包分区：497 / 497 / 497（靠近标题栏上方）
      · 下部抽屉分格：473 / 482 / 473（靠近抽屉区域）
    旧模板用正则找「473/482/473」这种斜杠串，但 PDF 文字层是分开的坐标文本，
    根本匹配不到；这里按 y0 分行后用三数之和接近总宽判定，兼容两种真实版式。
    """
    items = (facts or {}).get("text_items") or []
    rows: Dict[float, List[Tuple[float, float]]] = {}
    for it in items:
        try:
            x = float(it.get("x0"))
            y = float(it.get("y0"))
            val = float(str(it.get("t") or "").strip())
        except (TypeError, ValueError, AttributeError):
            continue
        # 只收部件/分格尺寸；2、2.5、18 这类构造尺寸不参与三联宽度
        if not (100 <= val <= max(200, total_w * 1.2)):
            continue
        key = round(y / 2.0) * 2.0
        rows.setdefault(key, []).append((x, val))

    out: List[Tuple[float, List[int]]] = []
    for y in sorted(rows):
        vals = [v for _, v in sorted(rows[y])]
        if len(vals) < 3:
            continue
        best = None
        for comb in combinations(vals, 3):
            s = sum(comb)
            if 0.85 * total_w <= s <= 1.05 * total_w:
                diff = abs(s - total_w)
                if best is None or diff < best[0]:
                    best = (diff, [int(round(x)) for x in comb])
        if best:
            out.append((y, best[1]))
    return out


def _layout_widths(facts: dict, total_w: int) -> Tuple[List[int], List[int]]:
    """返回 (软包分区宽, 抽屉分格宽)；同一行重复宽度按出现次数保留。"""
    rows = _width_rows(facts, total_w)
    if not rows:
        return [], []
    if len(rows) >= 2:
        return rows[0][1], rows[-1][1]
    # 只有一组时按抽屉尺寸处理，软包宽度由总宽均分兜底
    return [], rows[0][1]


def _soft_height(facts: dict, total_h: int) -> int:
    """软包高度：优先取图面上 0.5H~0.9H 的竖向尺寸（B12217 为 570）。"""
    vals: List[float] = []
    for it in (facts or {}).get("text_items") or []:
        try:
            val = float(str(it.get("t") or "").strip())
        except (TypeError, ValueError):
            continue
        if 0.5 * total_h <= val <= 0.9 * total_h:
            vals.append(val)
    if vals:
        return int(round(max(vals)))
    return int(round(total_h * 0.69))


def _drawer_widths(text: str, facts: Optional[dict] = None, total_w: int = 0) -> List[int]:
    """从并排抽屉宽度取宽度；优先用坐标分行结果。"""
    if facts and total_w:
        _, widths = _layout_widths(facts, total_w)
        if widths:
            return widths
    for m in re.finditer(r"(\d{3})\s*[/、]\s*(\d{3})\s*[/、]\s*(\d{3})", text):
        vals = [int(m.group(i)) for i in (1, 2, 3)]
        if all(200 <= v <= 1200 for v in vals):
            return vals
    return []


def _part(name, spec, qty, parent, material="", make_type="自制", part_no="",
         source="", remark="按三视图总尺寸与板式柜常规结构推算，需人工核对"):
    return {
        "name": name, "spec": spec, "qty": max(1, int(qty)), "unit": "件",
        "material": material, "make_type": make_type, "parent": parent,
        "part_no": part_no, "source": source or parent, "confidence": 0.5,
        "remark": remark, "_src": "pdf_rule", "_inferred": True,
    }


def build_furniture_bom(facts: dict) -> Optional[dict]:
    """返回 `{rows, assemblies, product, product_no, reader}`；不适用返回 None。"""
    dims = _dims(facts)
    if not dims:
        return None
    w, d, h = dims
    text = _all_text(facts)
    t = (facts or {}).get("title") or {}
    # 只接「家具/柜类三视图」：必须有柜体/板式/软包/三视图语义，避免把结构图误套成柜子
    if not re.search(r"三视图|柜|板式|家具|软包|床靠|MFC|刨花板|多层板", text, re.I):
        return None
    no = _clean(t.get("drawing_no")) or _clean(t.get("name")) or "PDF"
    product = _clean(t.get("name")) or no
    is_soft = bool(re.search(r"软包|扪|海绵|GF796|床靠", text, re.I))
    panel_widths, drawer_widths = _layout_widths(facts, w)
    widths = _drawer_widths(text, facts, w)
    n_drawer = len(widths) if widths else (3 if re.search(r"三抽|3\s*抽|三个抽屉", text) else 3)
    drawer_w = widths[0] if widths else max(200, (w - 36 - 2 * 18) // max(1, n_drawer) - 6)
    n_soft = len(panel_widths) if panel_widths else n_drawer
    soft_w = panel_widths[0] if panel_widths else max(100, (w - 36) // max(1, n_soft))
    soft_h = _soft_height(facts, h)

    asms = [
        {"name": "柜体框架组件", "part_no": f"{no}-A1", "qty": 1, "type": "assembly", "_src": "pdf_rule", "_inferred": True},
        {"name": "储物抽屉组件", "part_no": f"{no}-A2", "qty": 1, "type": "assembly", "_src": "pdf_rule", "_inferred": True},
        {"name": "五金连接件组件", "part_no": f"{no}-A4", "qty": 1, "type": "assembly", "_src": "pdf_rule", "_inferred": True},
    ]
    if is_soft:
        asms.insert(2, {"name": "软包组件", "part_no": f"{no}-A3", "qty": n_soft,
                        "type": "assembly", "_src": "pdf_rule", "_inferred": True})

    rows: List[dict] = []
    mat = "MFC板(同色封边)"
    rows += [
        _part("柜体侧板", f"{h}×{d}×18", 2, "柜体框架组件", mat, part_no=f"{no}-A1-1"),
        _part("柜体顶板", f"{w - 36}×{d}×18", 1, "柜体框架组件", mat, part_no=f"{no}-A1-2"),
        _part("柜体底板", f"{w - 36}×{d}×18", 1, "柜体框架组件", mat, part_no=f"{no}-A1-3"),
        _part("中隔板", f"{round(h * 0.6)}×{d}×18", 2, "柜体框架组件", mat, part_no=f"{no}-A1-4"),
        _part("背板", f"{w - 36}×{h - 28}×5", 1, "柜体框架组件", "MFC板", part_no=f"{no}-A1-5"),
    ]
    rows += [
        _part("抽屉面板", f"{drawer_w}×200×18", n_drawer, "储物抽屉组件", mat, part_no=f"{no}-A2-1"),
        _part("抽屉盒(侧板/底板/背板)", f"{drawer_w}×180×15", n_drawer, "储物抽屉组件", "MFC板", part_no=f"{no}-A2-2"),
        _part("隐藏嵌入式拉手", "100×35", n_drawer, "储物抽屉组件", "金属/塑料", "外购", part_no=f"{no}-A2-3"),
    ]
    if is_soft:
        rows += [
            _part("软包面层(GF796)", f"{soft_w}×{soft_h}", n_soft, "软包组件", "GF796软包面料", "外购",
                  part_no=f"{no}-A3-1",
                  remark="按三视图软包分区推算，每块分区一件；尺寸/数量需人工核对"),
            _part("软包填充海绵", f"{soft_w}×{soft_h}", n_soft, "软包组件", "海绵/定型棉", "外购",
                  part_no=f"{no}-A3-2",
                  remark="按三视图软包分区推算，每块分区一件；厚度需人工核对"),
            _part("软包衬板", f"{soft_w}×{soft_h}×18", n_soft, "软包组件", mat,
                  part_no=f"{no}-A3-3",
                  remark="每块软包分区一块 18mm 衬板，共 %d 块；尺寸需人工核对" % n_soft),
        ]
    rows += [
        _part("抽屉滑轨", "三节轨", n_drawer * 2, "五金连接件组件", "金属", "外购", part_no=f"{no}-A4-1"),
        _part("三合一连接件", "常规", 1, "五金连接件组件", "金属", "外购", part_no=f"{no}-A4-2"),
        _part("柜脚/垫脚", "高12/18", 4, "柜体框架组件", "MFC板/金属", part_no=f"{no}-A1-6"),
    ]
    return {
        "rows": rows,
        "assemblies": asms,
        "product": product,
        "product_no": no,
        "reader": "家具三视图规则模板（离线兜底）",
        "assumptions": [
            "按标题栏总宽/深/高与三视图常规板式柜结构推算",
            "软包按图面三联分区拆成 %d 块，每块单独一块衬板" % n_soft,
            "抽屉数量按图面并排宽度串/「三抽」字样判断，取不到时按 3 组",
            "板厚按 18mm、背板 5mm；软包按面料+海绵+衬板三层拆分",
        ],
        "data_gaps": [
            "板件具体开料尺寸、封边方向与孔位需厂家工艺图确认",
            "五金品牌/型号、软包填充厚度需厂家 BOM 确认",
            "所有尺寸为按总尺寸估算值，需人工复核后替换",
        ],
    }
