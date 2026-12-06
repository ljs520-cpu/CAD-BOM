# -*- coding: utf-8 -*-
"""door_geometry —— 从 CAD/DXF 抽「门扇(外框) + 门芯板(内嵌板) + 五金」几何，供 hi3d.procedural 帧门建模。

★ 算法（资深算法工程师视角，可行性 / 资源优先）：
  ① 闭合轮廓抽取：复用 frontend.biz_assembly_diagram._dxf_closed_outlines（已含 bulge 弧采样、
     .dwg 自动转 DXF、进程内缓存）；失败回退裸 ezdxf 直读。
  ② 矩形配对（frame + panel）：在大矩形 R 内、留 8~80mm 余量、中心偏差 <40mm 的小矩形 S
     判为门芯板；按面积降序贪心配对，避免重叠误配。→ 还原「门扇 = 外框 + 内嵌板」的
     真实木饰面门结构（实测 26040272：882 外框 + 841 内板，单边余量 ~20mm）。
  ③ 五金定位：门扇内、最大边 <140mm 的小矩形（合页 / 锁孔占位）→ 相对门扇中心坐标 (x,y,r)。
  ④ 本模块只产出「可挤出多边形 + 五金占位」，真正的几何生成交给 hi3d.procedural
     （轮廓挤出 + 轻量造型，零 CSG、零 GPU），保证低资源、可离线、可复现。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from common.geom_utils import poly_area as _poly_area

# 木饰面门扇配色（按叶序循环）
_PALETTE = ["#b08d57", "#a9824f", "#c2a06a", "#9c7b46", "#bfa074", "#ad8a55"]


# ---------------------------------------------------------------- 闭合轮廓抽取
def _closed_outlines(dxf_path):
    """优先复用 biz_assembly_diagram（含 .dwg 转 DXF 与缓存），失败回退裸 ezdxf。"""
    try:
        from frontend.biz_assembly_diagram import _dxf_closed_outlines
        outs = _dxf_closed_outlines(dxf_path)
        if outs:
            return outs
    except Exception:                                            # noqa: BLE001
        pass
    try:
        import ezdxf
        doc = ezdxf.readfile(dxf_path)
        msp = doc.modelspace()
    except Exception:                                            # noqa: BLE001
        return []
    out = []
    for e in msp:
        if e.dxftype() not in ("LWPOLYLINE", "POLYLINE"):
            continue
        try:
            if not e.closed:
                continue
        except Exception:                                        # noqa: BLE001
            continue
        try:
            if e.dxftype() == "LWPOLYLINE":
                pts = [(float(p[0]), float(p[1]),
                        float(p[2]) if len(p) > 2 else 0.0)
                       for p in e.get_points("xyb")]
            else:
                pts = [(float(v.dxf.location.x), float(v.dxf.location.y),
                        float(getattr(v, "bulge", 0.0) or 0.0)) for v in e.vertices]
        except Exception:                                        # noqa: BLE001
            continue
        if len(pts) < 3:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        minx, miny, maxx, maxy = min(xs), min(ys), max(xs), max(ys)
        w, h = maxx - minx, maxy - miny
        area = abs(_poly_area([(p[0], p[1]) for p in pts]))
        out.append({"pts": pts, "bbox": (minx, miny, maxx, maxy),
                    "w": w, "h": h, "area": area,
                    "cx": (minx + maxx) / 2.0, "cy": (miny + maxy) / 2.0})
    return out


def _is_rect_like(o):
    """近矩形判定：4 点且凸度≈0（圆弧门在此被排除，按 bbox 兜底）。"""
    if len(o.get("pts", [])) != 4:
        return False
    return all(abs(p[2]) < 1e-3 for p in o["pts"])


def _contains(inner, outer, m_min=8.0, m_max=80.0, cdev=40.0):
    """inner 是否基本落入 outer 内（留余量 m、中心偏差 cdev）。余量过大 → 不是同一门的板。"""
    ix0, iy0, ix1, iy1 = inner["bbox"]
    ox0, oy0, ox1, oy1 = outer["bbox"]
    if not (ox0 + m_min <= ix0 and ix1 <= ox1 - m_min and
            oy0 + m_min <= iy0 and iy1 <= oy1 - m_min):
        return False
    if not (ox0 + m_max >= ix0 and ix1 <= ox1 - m_max and
            oy0 + m_max >= iy0 and iy1 <= oy1 - m_max):
        return False
    return abs(inner["cx"] - outer["cx"]) <= cdev and abs(inner["cy"] - outer["cy"]) <= cdev


# ---------------------------------------------------------------- 主抽取
def extract_door_leaves(dxf_path, thickness=None):
    """从 DXF/DWG 抽门扇（外框）+ 门芯板（内嵌）+ 五金。

    返回 leaf 列表，每个 leaf: {
      "cx","cy","w","h",                       # 门扇外框（图纸坐标 mm）
      "outline": [(x,y,bulge)...],             # 外框原轮廓
      "panel": {"cx","cy","w","h","outline"} | None,
      "hardware": [{"x","y","r"}...]            # 相对门扇中心 mm
    }
    """
    outs = _closed_outlines(dxf_path)
    if not outs:
        return []
    # 门扇候选：宽 120~1300、高 1500~2700、面积 ≥0.2 m²（排除整图外框/细长装饰条）
    cands = []
    for o in outs:
        if not _is_rect_like(o):
            continue
        w, h = o["w"], o["h"]
        if not (120 <= w <= 1300 and 1500 <= h <= 2700):
            continue
        if o["area"] < 0.2e6:
            continue
        cands.append(o)
    cands.sort(key=lambda o: -o["area"])
    used = set()
    # 五金候选：最大边 <140mm 的小矩形
    small = [o for o in outs if _is_rect_like(o)
             and max(o["w"], o["h"]) < 140 and min(o["w"], o["h"]) > 10]
    leaves = []
    for R in cands:
        if id(R) in used:
            continue
        # 内嵌板：面积更小、被 R 包含、留合理余量、中心近
        panel, best_area = None, 0.0
        for S in cands:
            if S is R or id(S) in used or S["area"] >= R["area"]:
                continue
            if _contains(S, R) and S["area"] > best_area:
                best_area, panel = S["area"], S
        if panel is not None:
            used.add(id(panel))
        # 五金：落在 R bbox 内（板内亦可，锁孔常在板上）
        hw = []
        for s in small:
            sb = s["bbox"]
            if (R["bbox"][0] <= sb[0] and sb[2] <= R["bbox"][2] and
                    R["bbox"][1] <= sb[1] and sb[3] <= R["bbox"][3]):
                hw.append({"x": round(s["cx"] - R["cx"], 1),
                           "y": round(s["cy"] - R["cy"], 1),
                           "r": round(min(s["w"], s["h"]) / 2.0, 1)})
        leaves.append({
            "cx": R["cx"], "cy": R["cy"], "w": R["w"], "h": R["h"],
            "outline": R["pts"],
            "panel": ({"cx": panel["cx"], "cy": panel["cy"], "w": panel["w"],
                       "h": panel["h"], "outline": panel["pts"]} if panel else None),
            "hardware": hw,
        })
        used.add(id(R))
    return leaves


# ---------------------------------------------------------------- 转 hi3d 盒规格
def _centered_poly(pts):
    if not pts:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    cx = (min(xs) + max(xs)) / 2.0
    cy = (min(ys) + max(ys)) / 2.0
    return [(round(p[0] - cx, 2), round(p[1] - cy, 2)) for p in pts]


def door_leaves_to_boxes(leaves, thickness=42.0, palette=None, with_frame=True):
    """把 leaf 列表转成 hi3d.procedural 的 box 规格（沿 X 并排摆放整樘门）。

    每个 leaf 产出：门扇(含 profile/panel/hardware) + 门套(竖套×2 + 横套)
    + 门档(左/右/上 共 3 条，门扇关闭密封面) + 门槛(地面底框) → 完整一樘门。
    box 字段：{name,color,size[W,D,H],pos,group,profile,panel_profile,hardware}
    profile / panel_profile 均为「以门扇中心为原点、单位 mm、X=宽 Y=高」的 2D 多边形点序。
    """
    if not leaves:
        return []
    pal = palette or _PALETTE
    frame_color = "#a8895a"          # 门套配色（略深于门扇）
    jw, hh = 55.0, 140.0             # 门套宽 / 横套高（标准木门套）
    boxes = []
    x_cursor = 0.0
    gap = 320.0                      # 整樘门间距（含门套更宽）
    for i, lf in enumerate(leaves):
        w, h = lf["w"], lf["h"]
        D = float(thickness or 42.0)
        hw = lf.get("hardware") or []
        if hw:
            # 去噪：真五金（合页上/下、锁居中）高度分散；若全部压在同一高度（跨度<25mm），
            # 多半是图纸上的横向注释行/明细标注，非门扇五金 → 丢弃，回落标准兜底。
            ys = [h.get("y", 0.0) for h in hw]
            if max(ys) - min(ys) < 25.0:
                hw = []
        if not hw:
            # 标准五金兜底（图纸五金缺失/被判为注释时）：左侧 2 合页 + 1 锁孔占位（中心坐标）
            side = -w / 2.0 + 60.0
            hw = [{"x": round(side, 1), "y": round(-h * 0.35, 1), "r": 12.0},
                  {"x": round(side, 1), "y": round(h * 0.35, 1), "r": 12.0},
                  {"x": round(side, 1), "y": 0.0, "r": 14.0}]
        leaf_cx = x_cursor + w / 2.0
        # 门扇
        boxes.append({
            "name": "门扇-%d" % (i + 1),
            "color": pal[i % len(pal)],
            "size": [w, D, h],
            "pos": [leaf_cx, D / 2.0, h / 2.0],
            "group": "门",
            "profile": _centered_poly(lf["outline"]),
            "panel_profile": _centered_poly(lf["panel"]["outline"]) if lf.get("panel") else None,
            "hardware": hw,
        })
        if with_frame:
            # 门套：竖套×2（洞口两侧立柱，全高含与横套搭接）+ 横套（门顶过梁）
            jt = max(D + 8.0, 50.0)      # 门套厚（进深向，略深于门扇）
            ht = jt
            leaf_left = x_cursor
            boxes.append({"name": "门套竖板-L-%d" % (i + 1), "color": frame_color,
                          "size": [jw, jt, h + hh], "pos": [leaf_left - jw / 2.0, jt / 2.0, (h + hh) / 2.0],
                          "group": "门套"})
            boxes.append({"name": "门套竖板-R-%d" % (i + 1), "color": frame_color,
                          "size": [jw, jt, h + hh], "pos": [leaf_left + w + jw / 2.0, jt / 2.0, (h + hh) / 2.0],
                          "group": "门套"})
            boxes.append({"name": "门套横板-%d" % (i + 1), "color": frame_color,
                          "size": [w + 2.0 * jw, ht, hh], "pos": [leaf_cx, ht / 2.0, h + hh / 2.0],
                          "group": "门套"})
            # —— 门档(stop bead) + 门槛(sill)：补全「整樘门」最后两块，让它像真门 ——
            # 门档：贴在门套内立面，向洞口凸 sw，门扇关闭时靠它密封（左右竖档 + 上档）。
            # 门槛：地面底框，门扇落在它上面。全部走 box 路径（零 CSG、与门套同材质体系）。
            sw = 14.0          # 门档凸入洞口宽度(mm)
            sd = 16.0          # 门档厚度(进深向, mm)
            stop_color = "#8f6f44"   # 门档略深于门套，读图更立体
            for side in ("L", "R"):
                sx = (leaf_left + sw / 2.0) if side == "L" else (leaf_left + w - sw / 2.0)
                boxes.append({"name": "门档-%s-%d" % (side, i + 1), "color": stop_color,
                              "size": [sw, sd, h], "pos": [sx, D / 2.0, h / 2.0], "group": "门套"})
            boxes.append({"name": "门档-上-%d" % (i + 1), "color": stop_color,
                          "size": [w, sd, sw], "pos": [leaf_cx, D / 2.0, h - sw / 2.0], "group": "门套"})
            th = 18.0          # 门槛高(mm)
            boxes.append({"name": "门槛-%d" % (i + 1), "color": frame_color,
                          "size": [w + 2.0 * jw, jt, th], "pos": [leaf_cx, jt / 2.0, th / 2.0],
                          "group": "门套"})
        x_cursor += w + 2.0 * jw + gap
    return boxes
