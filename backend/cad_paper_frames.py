# -*- coding: utf-8 -*-
"""图纸空间「标题条 + 视口」还原真实图纸（模型空间没有图框块时的出图兜底）。

背景（2026-10-31，用户报「按图框来生成图纸图片不准确」）：
  A12.dwg 的模型空间确实没有图框块，`detect_frames` 正确返回 0，旧兜底按「视图聚类」
  出了 8 张局部大样 —— 用户要的是 CAD 里那一册 6 张 A3 图纸，每张 = 图框 + 标题条 +
  若干视口。真实图纸定义在图纸空间（Layout）：6 条 32×283 的竖向标题条按 420mm 等距
  排开，12 个视口各自指向模型空间的一块区域。

本模块只做**检测**（纯计算、不渲染）：
  · 每张图纸的纸张矩形（mm，Layout 坐标系）；
  · 每个视口的纸张矩形 + 对应模型矩形；
  供 frontend/biz_frame_render 合成整页图（纸面层 + 各视口模型内容）。

保守判定（任何一条不满足就返回 []，让旧链路继续跑，绝不硬凑）：
  · 至少 1 个有效视口（status=1、id>1、宽高>40mm、view_height>0、twist=0）；
  · 标题条 = 闭合 4 点 LWPOLYLINE，宽 15~80mm、高 ≥150mm、竖向；
  · 多张时标题条间距一致（±3mm），视口按「中心右侧最近的一条标题条」归组；
  · 无标题条 + 视口并集 ≤900mm 宽 → 按单张图纸兜底；
  · 图纸尺寸落在 200~1200 × 150~900mm。
"""

import math

# 标题条（竖向标题栏）判定
_PANEL_MIN_W, _PANEL_MAX_W = 15.0, 80.0
_PANEL_MIN_H = 150.0
_PANEL_MIN_ASPECT = 3.0              # 高/宽 ≥3 才算「竖向条」
# 视口判定
_VP_MIN_SIZE = 40.0                  # 纸张宽/高下限（mm），滤掉状态栏之类的小视口
# 图纸尺寸护栏
_SHEET_MIN_W, _SHEET_MAX_W = 200.0, 1200.0
_SHEET_MIN_H, _SHEET_MAX_H = 150.0, 900.0
_MAX_SHEETS = 60
_A3_RATIO = math.sqrt(2.0)           # A 系列纸张 长/宽
_DEFAULT_MARGIN_R = 9.0              # 标题条右缘 → 图纸右缘（A3 标准 10mm 边距减 1）


def enabled():
    """环境变量总闸：CAD_BOM_PAPER_FRAMES=0 可整体关掉本兜底（排障用）。"""
    import os
    return str(os.environ.get("CAD_BOM_PAPER_FRAMES") or "1").strip().lower() not in (
        "0", "false", "off", "no")


def _f(v, default=0.0):
    try:
        return float(v)
    except Exception:                                        # noqa: BLE001
        return default


def _attr(dxf, name, default):
    """安全取 DXF 属性：不存在的属性 ezdxf 会抛 DXFAttributeError，不能让它吃掉整条记录。

    ★ 2026-10-31 实测 A12：VIEWPORT 没有 view_twist/perspective（老 DXF 版本），
      `dxf.get("view_twist", 0.0)` 直接抛异常，外层 try 把 12 个视口全当坏数据跳过。"""
    try:
        v = dxf.get(name, default)
    except Exception:                                        # noqa: BLE001
        return default
    return default if v is None else v


def _rect_of(e):
    """实体包围盒 → (x0,y0,x1,y1)；求不出返回 None。"""
    try:
        from ezdxf import bbox as _bb
        b = _bb.extents([e])
        if b is None or not b.has_data:
            return None
        return (float(b.extmin.x), float(b.extmin.y),
                float(b.extmax.x), float(b.extmax.y))
    except Exception:                                        # noqa: BLE001
        return None


def _panel_rects(lay, log=None):
    """标题条：闭合 4 点、竖向、细长的 LWPOLYLINE。"""
    out = []
    for e in lay:
        try:
            if e.dxftype() != "LWPOLYLINE" or not e.closed:
                continue
            pts = list(e.get_points("xy"))
            if len(pts) != 4:
                continue
            r = _rect_of(e)
            if r is None:
                continue
            w, h = r[2] - r[0], r[3] - r[1]
            if not (_PANEL_MIN_W <= w <= _PANEL_MAX_W and h >= _PANEL_MIN_H):
                continue
            if h < w * _PANEL_MIN_ASPECT:
                continue
            out.append(r)
        except Exception:                                    # noqa: BLE001
            continue
    out.sort(key=lambda r: (r[0], r[1]))
    return out


def _viewports(lay):
    """有效视口列表：[{id, paper:(x0,y0,x1,y1), model:(mx0,my0,mx1,my1)}]。

    只取 status=1、id>1（id=1 是图纸空间自身的「布局视图」，不是图框视口）。
    旋转/透视视口无法用轴对齐矩形表达 → 由调用方整体放弃该布局。
    注意属性名：ezdxf 里是 view_twist_angle（组码 51）、透视是 flags 的 bit0；
    老 DXF 可能根本没存这些组码，取值必须容错（见 _attr）。
    """
    vps, bad = [], False
    for e in lay:
        try:
            if e.dxftype() != "VIEWPORT":
                continue
            d = e.dxf
            if int(_attr(d, "id", 0)) <= 1:
                continue
            if int(_attr(d, "status", 0)) != 1:
                continue
            w, h = _f(_attr(d, "width", 0.0)), _f(_attr(d, "height", 0.0))
            vh = _f(_attr(d, "view_height", 0.0))
            if w < _VP_MIN_SIZE or h < _VP_MIN_SIZE or vh <= 0:
                continue
            if abs(_f(_attr(d, "view_twist_angle", 0.0))) > 1e-9 \
                    or (int(_attr(d, "flags", 0)) & 1):       # flags & 1 = 透视模式
                bad = True
                continue
            try:
                cx, cy = float(d.center.x), float(d.center.y)
            except Exception:                                # noqa: BLE001
                continue
            try:
                vc = d.view_center_point
                vcx, vcy = float(vc.x), float(vc.y)
            except Exception:                                # noqa: BLE001
                continue
            mw = vh * (w / h)
            vps.append({
                "id": int(_attr(d, "id", 0)),
                "paper": (cx - w / 2.0, cy - h / 2.0, cx + w / 2.0, cy + h / 2.0),
                "model": (vcx - mw / 2.0, vcy - vh / 2.0, vcx + mw / 2.0, vcy + vh / 2.0),
            })
        except Exception:                                    # noqa: BLE001
            continue
    return vps, bad


def _insert_attrib_texts(lay, rect):
    """收集与 rect 相交的 INSERT 的 ATTRIB 文本（标题条里的图号/页码）。

    用包围盒判相交而不是插入点：整张 A3 图框块的插入点在左下角（图框外），
    只比插入点会漏掉「1/6页」「A12」这类真正写在标题栏里的属性。"""
    vals = []
    x0, y0, x1, y1 = rect
    for e in lay:
        try:
            if e.dxftype() != "INSERT" or not e.attribs:
                continue
            r = _rect_of(e)
            if r is None or r[0] > x1 + 2.0 or r[2] < x0 - 2.0 \
                    or r[1] > y1 + 2.0 or r[3] < y0 - 2.0:
                continue
            for a in e.attribs:
                try:
                    t = str(a.dxf.text or "").strip()
                    if t:
                        vals.append(t)
                except Exception:                            # noqa: BLE001
                    continue
        except Exception:                                    # noqa: BLE001
            continue
    # 去重保序
    seen, out = set(), []
    for t in vals:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def _looks_like_drawing_no(t):
    """像图号的属性值：字母+数字（A12 / ZN-102 / A12-1）。

    排除视口/布局名一类噪声（A12 的图框块属性里有 VIEW2），它们形状像图号
    但只是视口名 —— 拿它当图号会让第一张图纸被命名为 VIEW2。"""
    import re
    _s = str(t or "").strip()
    if re.match(r"^(VIEW|VIEWPORT|LAYOUT)[A-Za-z0-9_-]*$", _s, re.I):
        return False
    return bool(re.match(r"^[A-Za-z]{1,5}[-_ ]?\d{1,6}(-\d{1,3})?$", _s))


def detect_paper_sheets(doc, log=None):
    """从图纸空间还原真实图纸清单；不适用 → []（调用方保留旧兜底）。

    返回 [{name, layout, x0,y0,x1,y1, panel, title, drawing_no, viewports:[...]}]
    """
    sheets = []
    try:
        layouts = [l for l in doc.layouts if str(l.name).lower() != "model"]
    except Exception:                                        # noqa: BLE001
        return []
    for lay in layouts:
        try:
            vps, bad = _viewports(lay)
        except Exception:                                    # noqa: BLE001
            continue
        if not vps:
            continue
        if bad:
            if log is not None:
                log.append(f"[cad] 图纸空间 {lay.name}：存在旋转/透视视口，"
                           f"无法还原成整页图 → 跳过该布局")
            continue
        panels = _panel_rects(lay)
        _one = _one_layout_sheets(lay, vps, panels, log)
        if _one:
            sheets.extend(_one)
    if not sheets or len(sheets) > _MAX_SHEETS:
        return []
    sheets.sort(key=lambda s: (s["x0"], s["y0"]))
    for i, s in enumerate(sheets):
        s["name"] = s.get("name") or ("图纸%d" % (i + 1))
    return sheets


def _one_layout_sheets(lay, vps, panels, log=None):
    """单个布局内的分张逻辑（标题条优先，单张兜底）。"""
    if panels:
        xs = [p[0] for p in panels]
        diffs = [b - a for a, b in zip(xs, xs[1:])]
        if diffs:
            diffs_sorted = sorted(diffs)
            pitch = diffs_sorted[len(diffs_sorted) // 2]
            if pitch < _SHEET_MIN_W or pitch > _SHEET_MAX_W:
                return []
            if max(abs(d - pitch) for d in diffs) > 3.0:      # 标题条不等距 → 不是一册图
                return []
        else:
            pitch = 420.0                                    # 单条标题条：按 A3 宽
        # 每条标题条 = 一张图纸
        # ★ 2026-10-31：不再去找「整体图框块」学留白 —— 对 INSERT 求包围盒会展开整块
        #   内容（A12 的 KEY PLAN 块递归 25 万条线，实测 28~1010s/次）。按标题条宽
        #   （=分张间距 pitch）推 A 系列纸：高 = pitch/√2、右缘留白 9mm；与真实图框
        #   （-7.7~412.3 × -6.6~290.4）误差 <1mm，出图无感。
        _s = []
        for p in panels:
            margin_r, sheet_h = _DEFAULT_MARGIN_R, pitch / _A3_RATIO
            sx1 = p[2] + margin_r
            sx0 = sx1 - pitch
            yc = (p[1] + p[3]) / 2.0
            sy0, sy1 = yc - sheet_h / 2.0, yc + sheet_h / 2.0
            _s.append({"layout": lay.name, "x0": sx0, "y0": sy0, "x1": sx1, "y1": sy1,
                       "panel": list(p), "viewports": []})
        # 视口归组：中心右侧最近的一条标题条
        px = sorted(p[0] for p in panels)
        for vp in vps:
            vx0 = vp["paper"][0]
            target = next((x for x in px if x >= vx0 - 0.5), px[-1])
            idx = px.index(target)
            _s[idx]["viewports"].append(vp)
        # 尺寸护栏
        for s in _s:
            w, h = s["x1"] - s["x0"], s["y1"] - s["y0"]
            if not (_SHEET_MIN_W <= w <= _SHEET_MAX_W
                    and _SHEET_MIN_H <= h <= _SHEET_MAX_H):
                return []
        for i, s in enumerate(_s):
            _enrich(lay, s, i)
        return _s

    # —— 没有标题条：只有一个「打印视口」的布局 → 视口并集当一张图纸 ——
    x0 = min(v["paper"][0] for v in vps)
    y0 = min(v["paper"][1] for v in vps)
    x1 = max(v["paper"][2] for v in vps)
    y1 = max(v["paper"][3] for v in vps)
    pad = 10.0
    x0, y0, x1, y1 = x0 - pad, y0 - pad, x1 + pad, y1 + pad
    w, h = x1 - x0, y1 - y0
    if not (_SHEET_MIN_W <= w <= 900.0 and _SHEET_MIN_H <= h <= _SHEET_MAX_H):
        return []
    s = {"layout": lay.name, "x0": x0, "y0": y0, "x1": x1, "y1": y1,
         "panel": None, "viewports": list(vps), "title": "", "drawing_no": ""}
    _enrich(lay, s, 0)
    return [s]


def _enrich(lay, sheet, idx):
    """补名称/图号：优先标题条里的属性文本（如「1/6页」「A12」）。"""
    texts = []
    if sheet.get("panel"):
        texts = _insert_attrib_texts(lay, sheet["panel"])
    sheet["title"] = " | ".join(texts[:6])
    sheet["drawing_no"] = next((t for t in texts if _looks_like_drawing_no(t)), "")
    sheet["name"] = sheet.get("name") or ("图纸%d" % (idx + 1))


def _paper_to_model(pt, vps, margin=0.0):
    """纸张坐标 → 模型坐标（按视口 paper/model 矩形仿射）。

    视口矩形是轴对齐的（旋转/透视视口已在 detect_paper_sheets 阶段整页剔除），
    所以两轴独立线性映射即可，无需矩阵。margin 允许标注落在视口边缘外一点点。
    """
    for vp in vps or []:
        try:
            px0, py0, px1, py1 = vp["paper"]
            mx0, my0, mx1, my1 = vp["model"]
        except Exception:
            continue
        pw, ph = px1 - px0, py1 - py0
        if pw <= 0 or ph <= 0:
            continue
        if not (px0 - margin <= pt[0] <= px1 + margin
                and py0 - margin <= pt[1] <= py1 + margin):
            continue
        fx = (pt[0] - px0) / pw
        fy = (pt[1] - py0) / ph
        return (mx0 + fx * (mx1 - mx0), my0 + fy * (my1 - my0)), vp.get("id")
    return None, None


def map_paper_annotations(doc, sheets=None, log=None):
    """图纸空间文字 / 引线端点 → 模型坐标（按视口映射），供标注绑定使用。

    背景（2026-11-03，A12 实测）：A12 的 219 条 MTEXT（「可调节层板」「灯槽长度」
    「双层超白钢化夹胶玻璃 4+1.52 SGP+4=9.52」「不锈钢拉丝电镀金色」…）和 122 条
    引线全部在 Layout1 图纸空间；`cad_geometry.preprocess` 明确只吃 Model 空间标注，
    于是 A12 的轮廓一条标注都绑不上、材料/工艺/灯槽信息 100% 丢失。
    本函数按每张图纸的视口把纸面标注换算回模型坐标（保留 paper_pos 溯源）。

    返回 {"texts": [...], "leaders": [...]}；不适用 → 两个空 list。
    低置信度约定：映射结果一律打 `_from_paper=True`，下游可据此标注「需人工确认」。
    """
    out = {"texts": [], "leaders": []}
    try:
        if sheets is None:
            sheets = detect_paper_sheets(doc, log)
    except Exception:                                        # noqa: BLE001
        return out
    if not sheets:
        return out
    seen_txt, seen_ld = set(), set()
    for si, s in enumerate(sheets):
        vps = s.get("viewports") or []
        if not vps:
            continue
        try:
            lay = doc.layout(s.get("layout") or "Layout1")
            ents = list(lay)
        except Exception:                                    # noqa: BLE001
            continue
        for e in ents:
            t = e.dxftype()
            if t in ("TEXT", "MTEXT"):
                try:
                    pt = (float(e.dxf.insert.x), float(e.dxf.insert.y))
                except Exception:
                    continue
                pos, vp_id = _paper_to_model(pt, vps)
                if pos is None:
                    continue
                try:
                    txt = e.plain_text() if t == "MTEXT" else str(e.dxf.text or "")
                except Exception:
                    txt = ""
                txt = str(txt or "").strip()
                if not txt:
                    continue
                # 同一条标注被重叠视口映射两次时只留一份（坐标取整到 0.1mm 去重）
                key = (txt, round(pos[0], 1), round(pos[1], 1))
                if key in seen_txt:
                    continue
                seen_txt.add(key)
                out["texts"].append({
                    "layer": str(e.dxf.layer), "layout": "Model",
                    "type": t, "text": txt, "lines": txt.splitlines(),
                    "pos": [pos[0], pos[1]],
                    "paper_pos": [pt[0], pt[1]],
                    "sheet": s.get("name"), "sheet_index": si,
                    "viewport": vp_id, "_from_paper": True,
                })
            elif t == "LEADER":
                try:
                    verts = [(float(v.x), float(v.y)) for v in e.vertices]
                except Exception:
                    continue
                if len(verts) < 2:
                    continue
                mpts, ok = [], True
                for v in verts:
                    p2, _vid = _paper_to_model(v, vps)
                    if p2 is None:
                        ok = False
                        break
                    mpts.append([p2[0], p2[1]])
                if not ok:
                    continue
                key = tuple(round(x, 1) for p in mpts[:2] for x in p)
                if key in seen_ld:
                    continue
                seen_ld.add(key)
                out["leaders"].append({
                    "points": mpts,
                    "paper_points": [list(v) for v in verts],
                    "sheet": s.get("name"), "sheet_index": si, "_from_paper": True,
                })
    return out
