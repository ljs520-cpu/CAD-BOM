# -*- coding: utf-8 -*-
"""CAD 图线标准与取数规则（家居制图规范 · 解析层唯一事实来源）。

规范原文（附件《CAD制图行业规范与标准.doc》一、图框绘制基本标准 第4条）：
    「图线分清：可见轮廓用实线，不可见用虚线，中心/对称线用细点画线，
      尺寸与剖面用细实线。」

本模块不猜图、不改几何，只做三件事：
  ① 把 DXF 的 linetype / 图层语义归一成 5 个稳定角色；
  ② 给解析层提供「按角色取数」的纯函数（实线取可见轮廓、虚线取隐藏轮廓
     并合并成 hidden_span、点画线取中心/对称轴、细实线取尺寸/剖面）；
  ③ 提供标注对齐校验（标注测量点必须落在被标注轮廓边上）+ 可见尺寸/标注值
     的确定性取数，供 BOM 直接使用。

下游用法：
    from backend.cad_line_standards import (
        ROLE_VISIBLE, ROLE_HIDDEN, ROLE_CENTER,
        filter_by_role, extract_center_axes, check_dimension_alignment,
    )
    visible = filter_by_role(f, (ROLE_VISIBLE,))
    hidden  = filter_by_role(f, (ROLE_HIDDEN,))
    centers = extract_center_axes(f)
"""

import math
import re

# —— 5 个图线角色（数据库/日志/前端只认这几个值，别另造同义词） ——
ROLE_VISIBLE = "visible_outline"       # 可见轮廓：实线（粗/细）
ROLE_HIDDEN = "hidden_outline"         # 不可见轮廓：虚线
ROLE_CENTER = "center_line"            # 中心/对称线：细点画线
ROLE_DIMENSION = "dimension_line"      # 尺寸线：细实线
ROLE_SECTION = "section_line"          # 剖面线：细实线
ROLE_AUX = "auxiliary_line"            # 辅助/构造/图框/文字，不进几何取数
ROLE_UNKNOWN = "unknown"

ROLE_CN = {
    ROLE_VISIBLE: "可见轮廓（实线）",
    ROLE_HIDDEN: "不可见轮廓（虚线）",
    ROLE_CENTER: "中心/对称线（细点画线）",
    ROLE_DIMENSION: "尺寸线（细实线）",
    ROLE_SECTION: "剖面线（细实线）",
    ROLE_AUX: "辅助/构造线",
    ROLE_UNKNOWN: "未识别线型",
}

# 规范原文 + 机器可读规则（写进 prepared["line_standard"]，供 AI/前端引用）
STANDARD_SOURCE = "CAD制图行业规范与标准.doc · 一、图框绘制基本标准 第4条"
STANDARD_RULES = {
    ROLE_VISIBLE: {"linetype": "实线", "use": "可见轮廓/板件外轮廓",
                   "geometry": "参与可见闭合轮廓 polygonize；bbox 宽/高做主尺寸候选"},
    ROLE_HIDDEN: {"linetype": "虚线", "use": "不可见轮廓/内部结构/孔槽",
                  "geometry": "闭合虚线单独成环；开放 dash 按同角度+同法向+≤8mm 断口合并成 hidden_span 量距离"},
    ROLE_CENTER: {"linetype": "细点画线", "use": "中心线/对称轴",
                  "geometry": "只取轴线，不参与面积/轮廓；可给对称中心/平行轴间距"},
    ROLE_DIMENSION: {"linetype": "细实线", "use": "尺寸标注",
                     "geometry": "不参与轮廓；DIMENSION.value 是权威尺寸，defpoint2/3 只做锚定"},
    ROLE_SECTION: {"linetype": "细实线", "use": "剖面/断面",
                   "geometry": "单独取剖面，不并入可见外轮廓"},
}

# linetype 名称（已去空格/下划线/连字符，小写）→ 角色
_SOLID_KW = ("continuous", "solid", "实线", "粗实线", "细实线")
_HIDDEN_KW = ("dashed", "dash", "hidden", "虚线", "隐线", "不可见")
_CENTER_KW = ("center", "dashdot", "dashdot", "点画线", "点划线", "中心线", "对称线", "phantom")
_DOT_KW = ("dot", "点线", "点划线")
_DIM_KW = ("dim", "dimension", "标注", "尺寸")
_SECTION_KW = ("section", "剖面", "断面", "hatch", "填充")
_CENTER_LAYER_KW = ("中心线", "中心", "对称", "center", "axis", "轴线")
_HIDDEN_LAYER_KW = ("虚线", "隐藏", "不可见", "hidden", "dashed", "dash")
_AUX_LAYER_KW = ("辅助", "构造", "aux", "construction", "defpoints", "图框",
                 "title", "border", "文字", "text", "note", "墙体", "wall")


def _norm(s):
    """归一化线型/图层名：只留字母数字与汉字，去掉分隔符。"""
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(s or "").lower())


def _has(s, kws):
    return any(k in s for k in kws)


def layer_role(layer):
    """仅按图层名判角色；无关键字返回空串（交给 linetype 判）。"""
    n = _norm(layer)
    if not n:
        return ""
    if _has(n, _CENTER_LAYER_KW):
        return ROLE_CENTER
    if _has(n, _HIDDEN_LAYER_KW):
        return ROLE_HIDDEN
    if _has(n, _SECTION_KW):
        return ROLE_SECTION
    if _has(n, _DIM_KW):
        return ROLE_DIMENSION
    if _has(n, _AUX_LAYER_KW):
        return ROLE_AUX
    return ""


def linetype_role(linetype):
    """仅按 linetype 名称判角色；ByLayer/ByBlock 返回空串。"""
    n = _norm(linetype)
    if not n or n in ("bylayer", "byblock", "0"):
        return ""
    if _has(n, _CENTER_KW):
        return ROLE_CENTER
    if _has(n, _HIDDEN_KW):
        return ROLE_HIDDEN
    if _has(n, _SECTION_KW):
        return ROLE_SECTION
    if _has(n, _DIM_KW):
        return ROLE_DIMENSION
    if _has(n, _SOLID_KW):
        return ROLE_VISIBLE
    if _has(n, _DOT_KW):
        return ROLE_AUX
    return ""


def classify(linetype="", layer="", entity_type="", layer_linetype=""):
    """返回 (role, source)。source ∈ entity_linetype / layer_linetype / layer_name / default。

    优先级（按规范，不按 DXF 默认值）：
      1) DIMENSION/LEADER 实体 → 尺寸线；
      2) 图层明确是标注/剖面/中心/虚线 → 用图层语义（图层是出图人最稳定的意图）；
      3) 实体 linetype 非 ByLayer → 用线型；
      4) ByLayer → 用图层 linetype；
      5) 都取不到 → 可见实线（CAD 默认 Continuous）。
    """
    _et = str(entity_type or "").upper()
    if _et in ("DIMENSION", "LEADER", "ARC_DIMENSION", "ALIGNED_DIMENSION"):
        return ROLE_DIMENSION, "entity_type"

    lrole = layer_role(layer)
    if lrole in (ROLE_DIMENSION, ROLE_SECTION, ROLE_CENTER, ROLE_HIDDEN, ROLE_AUX):
        return lrole, "layer_name"

    lt = str(linetype or "").strip()
    ltr = linetype_role(lt)
    if ltr:
        return ltr, "entity_linetype"

    if _norm(lt) in ("bylayer", "byblock", "0", ""):
        ltr2 = linetype_role(layer_linetype)
        if ltr2:
            return ltr2, "layer_linetype"

    if lrole:
        return lrole, "layer_name"
    return ROLE_VISIBLE, "default"


def attach_role(item, entity_type="", layer_linetype=""):
    """给 raw 图元补 line_role / line_role_src；已有值不覆盖。"""
    if not isinstance(item, dict):
        return item
    if not item.get("line_role"):
        role, src = classify(item.get("linetype") or "",
                             item.get("layer") or "",
                             entity_type,
                             layer_linetype or item.get("layer_linetype") or "")
        item["line_role"] = role
        item["line_role_src"] = src
    return item


def filter_by_role(f, roles):
    """按角色筛几何图元，返回同结构 dict（texts/dims/leaders 原样保留）。"""
    roles = tuple(roles or ())
    if not roles:
        return dict(f or {})
    out = dict(f or {})
    for key in ("lines", "polylines", "circles", "arcs"):
        keep = []
        for x in (f.get(key) or []):
            if not isinstance(x, dict):
                continue
            attach_role(x, key[:-1].upper())
            if x.get("line_role") in roles:
                keep.append(x)
        out[key] = keep
    return out


def role_counts(f):
    """各角色图元数量（日志/验收用）。"""
    counts = {}
    for key in ("lines", "polylines", "circles", "arcs"):
        for x in (f.get(key) or []):
            role = x.get("line_role") or classify(
                x.get("linetype") or "", x.get("layer") or "")[0]
            counts[role] = counts.get(role, 0) + 1
    return counts


def _segments_of(f, roles):
    """把 lines/polylines 展开成 ((x1,y1),(x2,y2), item) 的线段表。"""
    segs = []
    for ln in f.get("lines") or []:
        attach_role(ln, "LINE")
        if ln.get("line_role") not in roles:
            continue
        try:
            s, e = ln["start"], ln["end"]
            segs.append(((float(s[0]), float(s[1])), (float(e[0]), float(e[1])), ln))
        except Exception:                                    # noqa: BLE001
            continue
    for p in f.get("polylines") or []:
        attach_role(p, "POLYLINE")
        if p.get("line_role") not in roles:
            continue
        pts = [tuple(map(float, q)) for q in (p.get("points") or [])]
        closed = bool(p.get("closed")) and len(pts) >= 3
        end = len(pts) if closed else len(pts) - 1
        for i in range(max(0, end)):
            segs.append((pts[i], pts[(i + 1) % len(pts)], p))
    return segs


def extract_center_axes(f, max_axes=200):
    """中心/对称线取数：把点画线拆成轴线，标注方向与长度。

    返回 [{"start":[x,y], "end":[x,y], "length":mm, "orientation":"H/V/D",
            "layer":..., "linetype":..., "line_role":center_line}]
    仅取几何轴线，不参与面积/闭合轮廓。
    """
    out, seen = [], set()
    for s, e, item in _segments_of(f, (ROLE_CENTER,)):
        dx, dy = e[0] - s[0], e[1] - s[1]
        length = math.hypot(dx, dy)
        if length < 1e-6:
            continue
        key = (round(s[0], 2), round(s[1], 2), round(e[0], 2), round(e[1], 2))
        if key in seen:
            continue
        seen.add(key)
        if abs(dx) <= 1.0 and abs(dy) > 1.0:
            orient = "V"
        elif abs(dy) <= 1.0 and abs(dx) > 1.0:
            orient = "H"
        else:
            orient = "D"
        out.append({"start": [round(s[0], 3), round(s[1], 3)],
                    "end": [round(e[0], 3), round(e[1], 3)],
                    "length": round(length, 3), "orientation": orient,
                    "layer": item.get("layer") or "",
                    "linetype": item.get("linetype") or "",
                    "line_role": ROLE_CENTER})
        if len(out) >= max_axes:
            break
    return out


def _collect_hidden_segments(f):
    """把虚线 lines / 开放多段线拆成可用于合并的直线段。

    ★ 2026-11-21：DWG 里的虚线有两种画法：
      ① 一条 LINE/LWPOLYLINE 带 DASHED 线型（实体几何是完整端点，起终点就是真实距离）；
      ② 被炸成很多短 LINE，每条是一段 dash（必须按共线+小间隙合并成整跨）。
    本函数两种都收；闭合虚线多段线归 hidden_contours，不在这里当 span。
    """
    out = []
    for ln in f.get("lines") or []:
        if not isinstance(ln, dict):
            continue
        attach_role(ln, "LINE")
        if ln.get("line_role") != ROLE_HIDDEN:
            continue
        try:
            x1, y1 = float(ln["start"][0]), float(ln["start"][1])
            x2, y2 = float(ln["end"][0]), float(ln["end"][1])
        except Exception:                                    # noqa: BLE001
            continue
        _add_hidden_segment(out, x1, y1, x2, y2, ln, "line")
    for p in f.get("polylines") or []:
        if not isinstance(p, dict):
            continue
        attach_role(p, "POLYLINE")
        if p.get("line_role") != ROLE_HIDDEN or p.get("closed"):
            continue
        pts = p.get("points") or []
        for a, b in zip(pts, pts[1:]):
            try:
                _add_hidden_segment(out, float(a[0]), float(a[1]),
                                    float(b[0]), float(b[1]), p, "polyline")
            except Exception:                                # noqa: BLE001
                continue
    return out


def _add_hidden_segment(out, x1, y1, x2, y2, item, source_type):
    dx, dy = x2 - x1, y2 - y1
    length = math.hypot(dx, dy)
    if length <= 1e-9:
        return
    # 无向直线：统一方向，保证同一虚线的 dash 角度/法向偏置同号
    if dx < 0 or (abs(dx) <= 1e-9 and dy < 0):
        dx, dy = -dx, -dy
        x1, y1, x2, y2 = x2, y2, x1, y1
    ux, uy = dx / length, dy / length
    angle = round(math.degrees(math.atan2(uy, ux)), 1)
    # 法向偏置 c：同一条无限长直线上的 dash，c 相同
    c = -uy * x1 + ux * y1
    t0 = ux * x1 + uy * y1
    t1 = ux * x2 + uy * y2
    if t0 > t1:
        t0, t1 = t1, t0
    out.append({"angle": angle, "normal": c, "t0": t0, "t1": t1,
                "length": length, "layer": item.get("layer") or "",
                "linetype": item.get("linetype") or "",
                "source_type": source_type})


def extract_hidden_spans(f, max_gap=8.0, min_length=20.0, max_spans=300):
    """虚线取距离：把同一直线上的 dash 短段按小间隙合并成连续 hidden_span。

    参数口径：
      · max_gap=8mm —— 只合并一眼是同一虚线的断口；超过 8mm 视为两个独立结构，
        不硬连（8mm 同时是标注对齐容差，保持同一把尺）。
      · min_length=20mm —— 只输出有取数意义的跨度；短于 20mm 的 dash 碎片不进 BOM。
      · max_spans=300 —— 输出上限，按长度倒序保留最长的结构。

    返回每条 span：
      start/end（mm）、length/distance（mm）、orientation(H/V/D)、
      angle_deg、normal_offset、segments（合并了几段 dash）、
      gap_max（合并时最大断口）、layer、linetype、line_role=hidden_outline。
    """
    segs = _collect_hidden_segments(f)
    if not segs:
        return []
    buckets = {}
    for s in segs:
        # 角度 0.1°、法向 0.1mm 分桶：同一条虚线即使被炸成几十段，也落同一桶
        key = (s["angle"], round(s["normal"], 1))
        buckets.setdefault(key, []).append(s)

    spans = []
    for (angle, normal), items in buckets.items():
        items.sort(key=lambda x: x["t0"])
        cur_t0, cur_t1 = items[0]["t0"], items[0]["t1"]
        cur_n = 1
        gap_max = 0.0
        for nxt in items[1:]:
            gap = nxt["t0"] - cur_t1
            if gap <= max_gap:
                gap_max = max(gap_max, max(0.0, gap))
                cur_t1 = max(cur_t1, nxt["t1"])
                cur_n += 1
            else:
                spans.append((cur_t0, cur_t1, angle, normal, cur_n, gap_max, items[0]))
                cur_t0, cur_t1 = nxt["t0"], nxt["t1"]
                cur_n, gap_max = 1, 0.0
        spans.append((cur_t0, cur_t1, angle, normal, cur_n, gap_max, items[0]))

    out, seen = [], set()
    for t0, t1, angle, normal, nseg, gap_max, first in spans:
        length = t1 - t0
        if length < min_length:
            continue
        rad = math.radians(angle)
        ux, uy = math.cos(rad), math.sin(rad)
        # 由 (t, c) 反算世界坐标：P = u*t + n*c，n=(-uy, ux)
        sx, sy = ux * t0 - uy * normal, uy * t0 + ux * normal
        ex, ey = ux * t1 - uy * normal, uy * t1 + ux * normal
        key = (round(sx, 1), round(sy, 1), round(ex, 1), round(ey, 1), angle)
        if key in seen:
            continue
        seen.add(key)
        if abs(angle) <= 1.0 or abs(abs(angle) - 180.0) <= 1.0:
            orient = "H"
        elif abs(abs(angle) - 90.0) <= 1.0:
            orient = "V"
        else:
            orient = "D"
        out.append({"start": [round(sx, 3), round(sy, 3)],
                    "end": [round(ex, 3), round(ey, 3)],
                    "length": round(length, 3),
                    "distance": round(length, 3),
                    "orientation": orient,
                    "angle_deg": angle,
                    "normal_offset": round(normal, 3),
                    "segments": int(nseg),
                    "gap_max": round(gap_max, 3),
                    "merged": bool(nseg > 1),
                    "layer": first.get("layer") or "",
                    "linetype": first.get("linetype") or "",
                    "line_role": ROLE_HIDDEN})
    out.sort(key=lambda x: (-x["length"], x["orientation"]))
    return out[:max_spans]


def extract_visible_measurements(contours, dims=None, min_dim=20.0, min_area=400.0,
                                 dim_tol=1.0, max_sizes=1000):
    """可见实线 + DIMENSION 的主尺寸取数（板件尺度，不把 0.1mm 碎环当部件）。

    返回：
      visible_sizes：板件尺度可见闭合轮廓的 bbox 宽/高/面积（按面积倒序，最多 max_sizes 条）
      dimensions：每条有值标注的值、对齐状态、是否能在可见轮廓宽/高里找到匹配
      summary：visible_total / visible_kept / dim_total / dim_with_value / dim_matched
    """
    plates, all_sizes = [], []
    for c in contours or []:
        if not isinstance(c, dict) or c.get("kind") != "closed":
            continue
        if c.get("is_hidden_part"):
            continue
        role = c.get("line_role") or ROLE_VISIBLE
        if role not in (ROLE_VISIBLE, "", None):
            continue
        if c.get("is_outline"):
            continue
        try:
            bbox = [float(v) for v in c["bbox"]]
            w, h = abs(bbox[2] - bbox[0]), abs(bbox[3] - bbox[1])
            area = float(c.get("area") or 0.0)
        except Exception:                                    # noqa: BLE001
            continue
        if max(w, h) < min_dim or area < min_area:
            continue
        rec = {"bbox": [round(v, 3) for v in bbox],
               "width": round(w, 3), "height": round(h, 3),
               "area": round(area, 3),
               "line_role": ROLE_VISIBLE,
               "source_type": c.get("source_type") or "",
               "layer": c.get("layer") or ""}
        plates.append(rec)
        all_sizes.append(rec)
    plates.sort(key=lambda x: (-x["area"], -max(x["width"], x["height"])))

    dim_recs = []
    for d in dims or []:
        if not isinstance(d, dict) or d.get("value") is None:
            continue
        try:
            value = float(d["value"])
        except Exception:                                    # noqa: BLE001
            continue
        matches = []
        for s in all_sizes:
            if abs(value - s["width"]) <= dim_tol or abs(value - s["height"]) <= dim_tol:
                matches.append(s["bbox"])
                if len(matches) >= 3:
                    break
        dim_recs.append({"value": round(value, 3),
                         "text": str(d.get("text") or ""),
                         "anchor_align": d.get("anchor_align"),
                         "matched_size": bool(matches),
                         "match_bboxes": matches})
    return {
        "visible_sizes": plates[:max_sizes],
        "dimensions": dim_recs,
        "summary": {
            "visible_total": len(all_sizes),
            "visible_kept": len(plates[:max_sizes]),
            "dim_total": len(dims or []),
            "dim_with_value": len(dim_recs),
            "dim_matched": sum(1 for d in dim_recs if d["matched_size"]),
            "dim_tol_mm": float(dim_tol),
        },
    }


def _on_bbox_edge(pt, bbox, tol):
    if not pt or not bbox or len(bbox) != 4:
        return False
    x, y = float(pt[0]), float(pt[1])
    x0, y0, x1, y1 = (float(v) for v in bbox)
    if not (x0 - tol <= x <= x1 + tol and y0 - tol <= y <= y1 + tol):
        return False
    return (abs(x - x0) <= tol or abs(x - x1) <= tol
            or abs(y - y0) <= tol or abs(y - y1) <= tol)


def check_dimension_alignment(dims, contours, tol=8.0):
    """标注标准：标注的测量点必须与被标注的轮廓边对齐。

    对每条 DIMENSION 取 defpoint2/defpoint3（线性标注的真实测量点），
    判断两点是否都落在同一个候选轮廓的 bbox 边上（容差 tol，默认 8mm，
    与 cad_dim_anchor.EDGE_TOL_MM 同口径）。结果写回 dim：
        anchor_align: True/False/None（缺测量点 → None）
        anchor_bbox:  命中的轮廓 bbox
    返回汇总 {checked, aligned, unaligned, skipped, tol_mm}。

    ★ 2026-11-26 算法优化（cProfile 实测 A项目图纸.dwg：本函数占 detect 74.4s 的 62.2s，
      `_on_bbox_edge` 被调 **21,564,932 次**）。旧实现两个病：
        ① dims × panels 全笛卡尔，且每个 (标注,轮廓) 组合重复调 4 次判定
           （hit_same 那行又把 p1/p2 重算一遍）；
        ② `_on_bbox_edge` 每次都把 bbox 4 个值重新 float()。
      现在：bbox 只做一次 float 转换并保留原对象（anchor_bbox 返回值逐字不变）；
      按 x 轴分桶建候选索引，点只与「x 区间覆盖它」的 bbox 比较，超宽 bbox 进
      常驻候选 `_wide`。取「第一个命中」的语义与原实现完全等价（候选按原序号升序）。
    """
    _tol = float(tol)
    # ── bbox 索引：一次转换 + x 分桶（第 5 项保留原 bbox 对象，供 anchor_bbox 回填）
    _boxes = []
    for c in (contours or []):
        if c.get("kind") != "closed" or not c.get("bbox"):
            continue
        try:
            _b = tuple(float(v) for v in c["bbox"])
        except Exception:                                    # noqa: BLE001
            continue
        if len(_b) != 4:
            continue
        _boxes.append((len(_boxes), _b[0], _b[1], _b[2], _b[3], c["bbox"]))

    _w = max(1.0, _tol * 4.0)
    _buckets = {}
    _wide = []
    for _bx in _boxes:
        _i, _x0, _x1 = _bx[0], _bx[1], _bx[3]
        if (_x1 - _x0) > _w * 50.0:                          # 超宽 bbox：每次查询都带
            _wide.append(_bx)
            continue
        for _k in range(int(math.floor((_x0 - _tol) / _w)),
                        int(math.floor((_x1 + _tol) / _w)) + 1):
            _buckets.setdefault(_k, []).append(_bx)

    def _cands(_x):
        _lst = _buckets.get(int(math.floor(_x / _w)))
        if not _wide:
            return _lst or ()                               # 桶内本就是原序号升序
        return sorted((_lst or []) + _wide)                 # 按序号合并，语义与原遍历一致

    def _pt_on(_px, _py, _bx):
        if not (_bx[1] - _tol <= _px <= _bx[3] + _tol
                and _bx[2] - _tol <= _py <= _bx[4] + _tol):
            return False
        return (abs(_px - _bx[1]) <= _tol or abs(_px - _bx[3]) <= _tol
                or abs(_py - _bx[2]) <= _tol or abs(_py - _bx[4]) <= _tol)

    summary = {"checked": 0, "aligned": 0, "unaligned": 0,
               "skipped": 0, "tol_mm": _tol}
    for d in dims or []:
        if not isinstance(d, dict):
            continue
        p1 = d.get("defpoint2") or d.get("defpoint")
        p2 = d.get("defpoint3")
        if not p1 or not p2:
            d["anchor_align"] = None
            summary["skipped"] += 1
            continue
        summary["checked"] += 1
        try:
            _px, _py = float(p1[0]), float(p1[1])
            _qx, _qy = float(p2[0]), float(p2[1])
        except Exception:                                    # noqa: BLE001
            d["anchor_align"] = None
            summary["skipped"] += 1
            continue
        _c1 = _cands(_px)
        _c2 = _cands(_qx)
        _h1 = [_bx for _bx in _c1 if _pt_on(_px, _py, _bx)]
        _h2i = {_bx[0] for _bx in _c2 if _pt_on(_qx, _qy, _bx)}
        hit1 = _h1[0][5] if _h1 else None
        hit2 = next((_bx[5] for _bx in _c2 if _bx[0] in _h2i), None)
        hit_same = next((_bx[5] for _bx in _h1 if _bx[0] in _h2i), None)
        # 规范原义：标注的两个测量点都要落在被标注几何上（各自贴边即可，
        # 总尺寸的两个点可以落在不同部件上，不能因此判「没对齐」）。
        d["anchor_align"] = bool(hit1 and hit2)
        d["anchor_bbox"] = list(hit_same) if hit_same else None
        d["anchor_p1_on_geometry"] = bool(hit1)
        d["anchor_p2_on_geometry"] = bool(hit2)
        if d["anchor_align"]:
            summary["aligned"] += 1
        else:
            summary["unaligned"] += 1
    return summary
