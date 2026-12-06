# -*- coding: utf-8 -*-
"""按「栏位大外框」还原真实图纸（模型空间没有标准图框块时的切图兜底）。

2026-11-09 用户实报（275G11C18.dwg）：「其实只有俩个图片，右下角有栏位，
你得按栏位来切图片」。这张图在模型空间画了 **2 张完整图纸**：
  · 图1 x1250.9..4228.9 / y759.6..2867.6 —— 定制壁龛正视图 + 底部分栏参数表，
    外框是 INSERT 块「电商专用」里的闭合多段线；
  · 图2 x6720.9..9142.8 / y996.9..3470.0 —— 201 材料折型展开 + 顶板/底板/层板，
    外框是模型空间普通闭合 LWPOLYLINE。
旧链路两处都认不出：
  · `preprocess` 只展开 INSERT 块内**文字**、不展开块内闭合框 → contours 里只有图2；
  · 图2 框内 14 个文字、1 个标记词，差一点没过 `_is_field_frame`（≥15 文字 / ≥2 标记）；
  · `_detect_frames_by_titleblock` 又硬要求 ≥2 个候选 → 返回 0；
  → 退化成 `fallback_view_frames` 的 4 个视图聚类框，且全挤在图2 内部（还有 2 张重复）。

本模块独立于 contours，直接读 DXF 并把 INSERT 的 virtual_entities 一起摊平：
  · 候选 = 闭合多段线大外框（双边 ≥ _MIN_SIDE、面积 ≥ _MIN_AREA、长宽比窗口内）；
  · 嵌套只留最外（标题栏格子 / 部件小图不会被当图纸）；
  · 「框内有栏位」= 框内文字 ≥ _MIN_TEXTS（图1 36 / 图2 14）；
  · **必须 ≥2 张**才接管，否则返回 [] 交回原链路，绝不硬凑（保守，零回归面）。
只在「没有标准图框块」的路径上调用，普通图纸行为完全不变。
"""
from __future__ import annotations

# 大外框几何护栏：本例两框 2978×2108 / 2422×2473；图2 内部部件小图最大 194×887
# → 单边 500 足以把部件视图全部挡掉。单位随图纸（mm / 无单位）自适应：
# 若整图最大外框都不到 500，则按比例放宽（见 _thresholds）。
_MIN_SIDE = 500.0
_MIN_AREA = 300000.0
_ASPECT_LO, _ASPECT_HI = 0.30, 3.50
_MIN_TEXTS = 6
_MIN_SHEETS = 2


def _entities(space):
    """摊平 modelspace：INSERT 用 virtual_entities() 展开（坐标已是模型空间 WCS）。"""
    for e in space:
        t = e.dxftype()
        if t == "INSERT":
            try:
                for v in e.virtual_entities():
                    yield v
            except Exception:                                    # noqa: BLE001
                pass
        else:
            yield e


def _collect(doc):
    rects, texts = [], []
    for e in _entities(doc.modelspace()):
        t = e.dxftype()
        try:
            if t == "LWPOLYLINE" and e.closed:
                pts = list(e.get_points("xy"))
                if len(pts) < 4:
                    continue
                xs = [float(p[0]) for p in pts]
                ys = [float(p[1]) for p in pts]
                x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
                w, h = x1 - x0, y1 - y0
                if w > 0 and h > 0:
                    rects.append((x0, y0, x1, y1))
            elif t in ("TEXT", "MTEXT", "ATTRIB"):
                ins = e.dxf.insert
                txt = e.text if t == "MTEXT" else e.dxf.text
                if str(txt or "").strip():
                    texts.append((float(ins[0]), float(ins[1]), str(txt)))
        except Exception:                                        # noqa: BLE001
            continue
    return rects, texts


def _n_texts(r, texts):
    x0, y0, x1, y1 = r
    return sum(1 for x, y, _ in texts
               if x0 - 2 <= x <= x1 + 2 and y0 - 2 <= y <= y1 + 2)


def detect_field_sheets(path, doc=None):
    """返回与 detect_frames 同构的图框列表 [{name,x0,y0,x1,y1,pos}]；不适用返回 []。

    path 可以是源 DWG 或已转好的 DXF；失败一律返回 []（绝不阻断原链路）。
    doc 可选：调用方已经用 ezdxf 打开同一份图时传入，避免再 readfile 一次
    （A12.dwg 这类 122MB DXF，重复读一次就是几十秒）。
    """
    try:
        import ezdxf
        p = str(path or "")
        if not p and doc is None:
            return []
        if doc is None:
            if p.lower().endswith(".dwg"):
                from backend.cad_parser import resolve_dxf        # 懒加载：防循环导入
                p = resolve_dxf(p) or ""
                if not p:
                    return []
            if not p.lower().endswith(".dxf"):
                return []
            doc = ezdxf.readfile(p)
        # ★ 图纸空间里有真实视口 → 那是「一册多张 A3」的图纸（A12.dwg 实测 11 个视口），
        #   出图权归 cad_paper_frames / _cad_render_paper_sheets，本兜底绝不抢。
        #   否则会把模型空间里恰好并排的大矩形误当成 N 张图纸，盖掉正确的整页图。
        try:
            for lay in doc.layouts:
                if str(getattr(lay, "name", "")).lower() == "model":
                    continue
                if any(e.dxftype() == "VIEWPORT"
                       and (e.dxf.get("id", 0) or 0) > 1 for e in lay):
                    return []
        except Exception:                                        # noqa: BLE001
            pass
        rects, texts = _collect(doc)
        if len(rects) < _MIN_SHEETS or not texts:
            return []

        # 阈值随图纸量级自适应：整图外框都不到 500 单位时按比例放宽，
        # 避免小单位（如 inch / 缩放图）一刀切全滤掉。
        mx = max(r[2] - r[0] for r in rects)
        my = max(r[3] - r[1] for r in rects)
        scale = min(1.0, mx / _MIN_SIDE, my / _MIN_SIDE) if mx > 0 and my > 0 else 1.0
        min_side = _MIN_SIDE * scale
        min_area = _MIN_AREA * scale * scale

        cand = []
        for r in rects:
            w, h = r[2] - r[0], r[3] - r[1]
            ar = w / h if h else 0
            if w < min_side or h < min_side or w * h < min_area:
                continue
            if not (_ASPECT_LO <= ar <= _ASPECT_HI):
                continue
            if _n_texts(r, texts) < _MIN_TEXTS:
                continue                                       # 框内无栏位 → 不是图纸
            cand.append(r)
        if len(cand) < _MIN_SHEETS:
            return []

        # 嵌套去重（面积降序）：中心落在更大已保留框内 → 标题栏格子/表格单元，丢。
        cand.sort(key=lambda r: -((r[2] - r[0]) * (r[3] - r[1])))
        kept = []
        for r in cand:
            cx, cy = (r[0] + r[2]) / 2.0, (r[1] + r[3]) / 2.0
            if any(k[0] - 2 <= cx <= k[2] + 2 and k[1] - 2 <= cy <= k[3] + 2
                   for k in kept):
                continue
            kept.append(r)
        if len(kept) < _MIN_SHEETS:
            return []
        kept.sort(key=lambda r: (r[0], r[1]))                   # 与 detect_frames 同序：从左到右
        return [{"name": "栏位框%d" % (i + 1),
                 "x0": r[0], "y0": r[1], "x1": r[2], "y1": r[3],
                 "pos": [r[0], r[1]],
                 "field_texts": _n_texts(r, texts)}
                for i, r in enumerate(kept)]
    except Exception:                                            # noqa: BLE001
        return []
