# -*- coding: utf-8 -*-
"""
几何量算.py — CAD 矢量几何提取（CAD→BOM 几何量算档，四档降级中的 ezdxf/PyMuPDF 档）

支持：
  · DWG / DXF : ezdxf 遍历模型空间实体，逐项算 长度 / 面积 / 圆心 / 半径 / 弧长
  · PDF        : PyMuPDF(fitz) page.get_drawings() 提取矢量图元，
                 shapely 构建 LineString / Polygon 算 长度 / 面积，
                 并按注释标注尺寸校准 图纸点(pt) → 毫米(mm) 的比例因子

DWG 优先用 ODA File Converter 转 DXF 后读取；若未安装则尝试 ezdxf 原生读 DWG。
本档只做「几何量算」，不做计价；结果供 backend/engine_bom.py 的尺寸/用量抽取使用。
"""
# --- 七区归类（2026-10-15）：真实实现已迁至 business_logic/biz_geometry_measure.py ---
import os as _zone_os, sys as _zone_sys
_zone_root = _zone_os.path.dirname(_zone_os.path.dirname(_zone_os.path.abspath(__file__)))
if _zone_root not in _zone_sys.path:
    _zone_sys.path.insert(0, _zone_root)

import os
import re
import math
import shutil
import subprocess

from shapely.geometry import LineString, Polygon

from common import drawing_units as du

try:
    import fitz  # PyMuPDF
except Exception:  # pragma: no cover
    fitz = None

# ODA 查找结果缓存：None 表示查过但没找到（不是没查过）。
_ODA_PATH = None
_ODA_LOOKED = False


# --------------------------------------------------------------------------
# 0. 基础工具
# --------------------------------------------------------------------------
def _dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _bezier_points(p1, p2, p3, p4, n=24):
    """三次贝塞尔采样为折线点（曲线长度/面积近似）。"""
    pts = []
    for i in range(n + 1):
        t = i / n
        mt = 1 - t
        x = mt ** 3 * p1[0] + 3 * mt ** 2 * t * p2[0] + 3 * mt * t ** 2 * p3[0] + t ** 3 * p4[0]
        y = mt ** 3 * p1[1] + 3 * mt ** 2 * t * p2[1] + 3 * mt * t ** 2 * p3[1] + t ** 3 * p4[1]
        pts.append((x, y))
    return pts


# --------------------------------------------------------------------------
# 1. DWG → DXF（ODA File Converter，可选）
# --------------------------------------------------------------------------
def find_oda():
    """在 PATH、显式环境变量与常见安装目录中寻找 ODAFileConverter。

    ★ 2026-12-01（A12 实测 5min+）：旧版在没装 ODA 时会对 C:/D:/E: 整盘
      `os.walk`，一次调用就能扫几分钟，且检查/出图主线程会一直卡在这里。
      改为只查 PATH + 环境变量 + 明确的 Program Files 安装根；查不到立即返回，
      并把结果缓存，后续调用不再重复找。
    """
    global _ODA_PATH, _ODA_LOOKED
    if _ODA_LOOKED:
        return _ODA_PATH
    _ODA_LOOKED = True

    name = "ODAFileConverter.exe" if os.name == "nt" else "ODAFileConverter"
    found = shutil.which(name)
    if found:
        _ODA_PATH = found
        return _ODA_PATH

    env = str(os.environ.get("ODA_FILE_CONVERTER") or "").strip()
    if env and os.path.isfile(env):
        _ODA_PATH = env
        return _ODA_PATH

    candidates = [
        r"C:\Program Files\ODA\ODAFileConverter\ODAFileConverter.exe",
        r"C:\Program Files (x86)\ODA\ODAFileConverter\ODAFileConverter.exe",
    ]
    for c in candidates:
        if os.path.isfile(c):
            _ODA_PATH = c
            return _ODA_PATH
    # 只扫 ODA 自己的安装根（通常 1~3 层），绝不整盘 walk。
    for base in (r"C:\Program Files\ODA", r"C:\Program Files (x86)\ODA"):
        if not os.path.isdir(base):
            continue
        try:
            for root, _dirs, files in os.walk(base):
                if name in files:
                    _ODA_PATH = os.path.join(root, name)
                    return _ODA_PATH
        except Exception:
            pass
    _ODA_PATH = None
    return None


def dwg_to_dxf(dwg_path):
    """把 DWG 转成同名 DXF（临时文件）。成功返回 dxf 路径，否则 None。"""
    oda = find_oda()
    if not oda:
        return None
    out_dir = os.path.dirname(os.path.abspath(dwg_path))
    base = os.path.splitext(os.path.basename(dwg_path))[0]
    dxf_path = os.path.join(out_dir, base + "_conv.dxf")
    try:
        subprocess.run([oda, dwg_path, out_dir], check=False,
                       capture_output=True, timeout=120)
    except Exception:
        return None
    if os.path.isfile(dxf_path):
        return dxf_path
    # ODA 可能输出到子目录，取最新 dxf
    try:
        cands = [os.path.join(out_dir, f) for f in os.listdir(out_dir)
                 if f.lower().endswith(".dxf") and base in f]
        if cands:
            return sorted(cands, key=os.path.getmtime)[-1]
    except Exception:
        pass
    return None


# --------------------------------------------------------------------------
# 2. DWG / DXF 实体遍历（ezdxf）
# --------------------------------------------------------------------------
def dxf_entities(path):
    """遍历 DWG/DXF 模型空间实体，返回 (几何列表, 单位检测信息)。

    每条几何: {type, layer, closed, length, area, center, radius, points}
    单位检测走 common.drawing_units（INSUNITS 声明 + 坐标量级 + 文本线索），
    非 mm 图纸会把长度/面积/坐标统一换算到 mm 后返回。
    """
    import ezdxf
    ext = os.path.splitext(path)[1].lower()
    src = path
    tmp = None
    if ext == ".dwg":
        conv = dwg_to_dxf(path)
        if conv:
            src, tmp = conv, conv
        # 否则交给 ezdxf 原生读 DWG
    try:
        doc = ezdxf.readfile(src)
    except Exception as e:
        raise RuntimeError(
            "无法读取 DXF/DWG（DWG 需 ODA File Converter 转 DXF，或 ezdxf 原生支持）：%s" % e)
    msp = doc.modelspace()
    # 单位证据①：$INSUNITS 声明（DWG 转 DXF 后同样可读）
    insunits = doc.header.get("$INSUNITS", 0)
    # 单位证据②：整体外廓坐标量级（一次 bbox 求全图范围，避免二次遍历）
    try:
        from ezdxf import bbox as _ezbbox
        _full = _ezbbox.extents(msp)
        max_dim = max(float(_full.extmax.x - _full.extmin.x),
                      float(_full.extmax.y - _full.extmin.y))
    except Exception:
        max_dim = None
    out = []
    for e in msp:
        t = e.dxftype()
        try:
            if t == "LINE":
                s = (e.dxf.start.x, e.dxf.start.y)
                en = (e.dxf.end.x, e.dxf.end.y)
                out.append({"type": "LINE", "layer": e.dxf.layer, "closed": False,
                             "length": _dist(s, en), "area": 0.0,
                             "center": None, "radius": None, "points": [list(s), list(en)]})
            elif t == "CIRCLE":
                c = (e.dxf.center.x, e.dxf.center.y)
                r = float(e.dxf.radius)
                out.append({"type": "CIRCLE", "layer": e.dxf.layer, "closed": True,
                             "length": 2 * math.pi * r, "area": math.pi * r * r,
                             "center": list(c), "radius": r, "points": []})
            elif t == "ARC":
                c = (e.dxf.center.x, e.dxf.center.y)
                r = float(e.dxf.radius)
                a0 = math.radians(float(e.dxf.start_angle))
                a1 = math.radians(float(e.dxf.end_angle))
                da = abs(a1 - a0)
                out.append({"type": "ARC", "layer": e.dxf.layer, "closed": False,
                             "length": r * da, "area": 0.5 * r * r * da,
                             "center": list(c), "radius": r,
                             "points": [
                                 [c[0] + r * math.cos(a0), c[1] + r * math.sin(a0)],
                                 [c[0] + r * math.cos(a1), c[1] + r * math.sin(a1)]]})
            elif t == "LWPOLYLINE":
                pts = [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
                closed = bool(int(e.dxf.flags) & 1)
                if closed and len(pts) >= 3:
                    poly = Polygon(pts)
                    area, length = float(poly.area), float(poly.length)
                else:
                    line = LineString(pts)
                    area, length = 0.0, float(line.length)
                out.append({"type": "LWPOLYLINE", "layer": e.dxf.layer, "closed": closed,
                             "length": length, "area": area,
                             "center": None, "radius": None,
                             "points": [list(p) for p in pts]})
            elif t == "POLYLINE":
                pts = []
                for v in e.vertices:
                    loc = v.dxf.location
                    pts.append((float(loc.x), float(loc.y)))
                closed = bool(int(e.dxf.flags) & 1)
                if closed and len(pts) >= 3:
                    poly = Polygon(pts)
                    area, length = float(poly.area), float(poly.length)
                else:
                    line = LineString(pts)
                    area, length = 0.0, float(line.length)
                out.append({"type": "POLYLINE", "layer": e.dxf.layer, "closed": closed,
                             "length": length, "area": area,
                             "center": None, "radius": None,
                             "points": [list(p) for p in pts]})
        except Exception:
            continue
    if tmp and os.path.isfile(tmp):
        try:
            os.remove(tmp)
        except (Exception, SystemExit):
            pass

    # 单位裁决：融合 INSUNITS 声明与坐标量级，得到「原始坐标 1 单位 = ? mm」
    unit_info = du.resolve_drawing_unit(insunits=insunits, max_dim=max_dim)
    factor = float(unit_info["mm_per_unit"])
    if factor != 1.0:
        # 线长 ×f ｜ 面积 ×f² ｜ 坐标/半径/圆心 ×f（幂次不能错，否则算价全废）
        for g in out:
            g["length"] = du.scale_length(g["length"], factor)
            g["area"] = du.scale_area(g["area"], factor)
            if g.get("radius") is not None:
                g["radius"] = du.scale_length(g["radius"], factor)
            if g.get("center") is not None:
                g["center"] = [du.scale_length(v, factor) for v in g["center"]]
            if g.get("points"):
                g["points"] = [[du.scale_length(v, factor) for v in p]
                               for p in g["points"]]
    return out, unit_info


# --------------------------------------------------------------------------
# 3. PDF 矢量提取（PyMuPDF + shapely）
# --------------------------------------------------------------------------
def calibrate_scale(page, drawings=None):
    """用注释标注尺寸推算 pt→mm：取图中数值标注，匹配其附近最长矢量线段。

    返回 mm/pt 因子；无法判定时返回 None（留给调用方按物理 0.3528 mm/pt 兜底）。
    多个标注的因子取【中位数 + MAD 离群剔除】（common.drawing_units.robust_scale_factor），
    修复旧实现取最大值、单个离群标注即可拉偏比例的缺陷；单位识别覆盖
    mm/厘米/米/英寸及 Ø/φ/R 前缀。
    """
    if fitz is None:
        return None
    try:
        words = page.get_text("words")  # (x0,y0,x1,y1,word,...)
    except Exception:
        return None
    # 找数值标注：剥掉 Ø/φ/R 等前导符号，再匹配「数字 + 单位」
    _lead = re.compile(r"^[∅ØφΦRr\s]+")
    _num_unit = re.compile(
        r"^([0-9]+(?:\.[0-9]+)?)\s*(inch|in|mm|cm|m|英寸|毫米|厘米|米|″)?$", re.I)
    annots = []
    for w in words:
        txt = (w[4] or "").strip()
        m = _num_unit.match(_lead.sub("", txt))
        if not m:
            continue
        num = float(m.group(1))
        unit_raw = m.group(2) or "mm"
        hint = du.parse_text_unit_hint(unit_raw)
        to_mm = hint[1] if hint else 1.0
        annots.append({"val_mm": num * to_mm,
                       "center": ((w[0] + w[2]) / 2, (w[1] + w[3]) / 2)})
    if not annots:
        return None
    segs = []
    for d in (drawings if drawings is not None else page.get_drawings()):
        for it in d.get("items", []):
            if it[0] == "l":
                segs.append((it[1], it[2]))
            elif it[0] == "re":
                # 矩形展开为四条边（不加入对角线：标注几乎不标对角线，且对角线最长
                # 会被误选导致该标注因子偏小），使贴边标注也能就近匹配比例
                x0, y0, x1, y1 = it[1]
                segs.append(((x0, y0), (x1, y0)))
                segs.append(((x1, y0), (x1, y1)))
                segs.append(((x1, y1), (x0, y1)))
                segs.append(((x0, y1), (x0, y0)))
    if not segs:
        return None
    # 对每个标注，找其附近的最长线段作为该标注的实测长度，收集全部因子后做稳健汇总，
    # 而不是取最大值。就近阈值按页面短边自适应（不再写死 60pt），并夹在 40~100pt。
    try:
        _near_th = max(40.0, min(100.0,
                                 0.08 * min(float(page.rect.width),
                                            float(page.rect.height))))
    except Exception:
        _near_th = 60.0
    factors = []
    for a in annots:
        near = [s for s in segs if _dist(a["center"], ((s[0][0] + s[1][0]) / 2,
                                                       (s[0][1] + s[1][1]) / 2)) < _near_th]
        if not near:
            continue
        longest = max(near, key=lambda s: _dist(s[0], s[1]))
        L = _dist(longest[0], longest[1])
        if L <= 0:
            continue
        factors.append(a["val_mm"] / L)
    median, _kept = du.robust_scale_factor(factors)
    return median


def pdf_vector_geometry(path, page_index=0, scale_pt_mm=None):
    """PyMuPDF get_drawings 提取矢量图元 → shapely 几何 → 长度/面积 + 比例尺。
    返回结构化结果（长度/面积默认在 pt 单位，标定后换算 mm）。"""
    if fitz is None:
        raise RuntimeError("PyMuPDF(fitz) 不可用，无法读取 PDF 矢量")
    doc = fitz.open(path)
    page = doc[page_index]
    drawings = page.get_drawings()
    lines, polygons = [], []
    total_line, total_area = 0.0, 0.0
    for d in drawings:
        for it in d.get("items", []):
            kind = it[0]
            if kind == "l":                      # 直线 (p1, p2)
                p1, p2 = it[1], it[2]
                g = LineString([p1, p2])
                L = float(g.length)
                lines.append({"kind": "line", "length_pt": L,
                               "points": [list(p1), list(p2)]})
                total_line += L
            elif kind == "c":                    # 三次贝塞尔 (p1..p4)
                p1, p2, p3, p4 = it[1], it[2], it[3], it[4]
                pts = _bezier_points(p1, p2, p3, p4)
                g = LineString(pts)
                L = float(g.length)
                lines.append({"kind": "curve", "length_pt": L,
                               "points": [list(x) for x in pts]})
                total_line += L
            elif kind == "re":                   # 矩形 (x0,y0,x1,y1)
                x0, y0, x1, y1 = it[1]
                poly = Polygon([(x0, y0), (x1, y0), (x1, y1), (x0, y1)])
                A, P = float(poly.area), float(poly.length)
                polygons.append({"kind": "rect", "area_pt2": A, "perimeter_pt": P,
                                  "bbox": [x0, y0, x1, y1]})
                total_area += A
                total_line += P
    scale = scale_pt_mm if scale_pt_mm is not None else calibrate_scale(page, drawings)
    return {
        "page": page_index,
        "drawings": len(drawings),
        "scale_pt_mm": scale,
        "lines": lines,
        "polygons": polygons,
        "total_line_len_pt": total_line,
        "total_area_pt2": total_area,
        "total_line_len_mm": (total_line * scale) if scale else None,
        "total_area_mm2": (total_area * scale * scale) if scale else None,
    }


# --------------------------------------------------------------------------
# 4. 统一入口
# --------------------------------------------------------------------------
def extract_geometry(path, page_index=0, scale_pt_mm=None):
    """按扩展名分派 DWG/DXF/PDF，返回结构化几何结果。"""
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    ext = os.path.splitext(path)[1].lower()
    if ext in (".dxf", ".dwg"):
        ents, unit_info = dxf_entities(path)
        return {
            "source": path,
            "format": ext[1:].upper(),
            "odaa_note": "DWG 需 ODA File Converter 转 DXF；未安装时尝试 ezdxf 原生读",
            "entities": ents,
            "entity_count": len(ents),
            "units": unit_info,
            "total_length": round(sum(e["length"] or 0 for e in ents), 4),
            "total_area": round(sum(e["area"] or 0 for e in ents), 4),
        }
    if ext == ".pdf":
        res = pdf_vector_geometry(path, page_index=page_index, scale_pt_mm=scale_pt_mm)
        res.update({"source": path, "format": "PDF"})
        return res
    raise ValueError("不支持的格式：%s（仅支持 DXF/DWG/PDF）" % ext)


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1:
        print(extract_geometry(sys.argv[1]))
