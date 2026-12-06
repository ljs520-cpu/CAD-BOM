# -*- coding: utf-8 -*-
"""part_features —— 把异形外轮廓拆成**参数化特征**（基础矩形 ± 缺角/槽/斜切 + 圆弧段）。

为什么还要这一层
----------------
``common.part_profile`` 解决了「这块板真实面积是多少、长什么样」，能算料、能拉 3D。
但**报价之外的三个下游要的是「怎么切出来的」**：

    开料/CNC：需要「整板 600×300，右上角去掉 300×150」这种刀路语义，
              给一串点只能靠操作工肉眼还原；
    封边：    异形边的周长不是 2(L+W)，L 形比同规格方板多两条内边；
    弯板/弧件：需要「半径 R、圆心角 θ、弧长」，并按**中和轴**展开
              （外弧和内弧长度差 π·t，按图面外弧下料会多算料）。

所以这里把轮廓**反解成参数**，不是把参数**凑成轮廓**。反解是确定性的：
同一串点永远得到同一棵树，可单测、可复现、不调模型。

口径铁律（与 part_profile 一致）
------------------------------
① **不谎报**：拆解后必须核对「基础矩形 = 多边形 + 所有缺角/槽」，
   面积对不上（>2%）就把 ``lossy=True`` 交出去 —— 调用方只能当提示，不能当刀路。
② **内环只转述、不推测**：算料仍按外环（part_profile 口径②）。轮廓层登记的
   ``holes``（孔/槽/内窗）在这里**原样带出 + 计数 + 给出内窗净面积**，不去判
   「这是圆孔还是门芯板/嵌条」—— 那条判据（door_geometry 的 8~80mm + 同心）还
   没经确认，混进来就是猜。外环是矩形、内窗又够大（≥10%）时只贴一个
   ``is_frame`` 事实标签：它是口字框，不是整板。
③ **拆不动就如实说**：样条/椭圆这类不是圆的曲线段，标 ``spline`` 并保留采样点，
   不硬拟合成一个假半径。成环锯齿同样归入 spline —— 真图实测：配饰屋 61 段
   「弧」里 24 段折线长不到 10mm、中位扫角 348.7°，那是 polygonize 的碎屑，
   报成「R3 圆弧」就是谎报（两道闸见 ARC_MIN_LEN / ARC_MAX_SWEEP）。
④ **挂到行上的版本必须限量**：``for_row`` 丢掉点集与逐边清单；清单再长就少报并
   标 ``truncated``（人话版加 ≥），宁可说「还有更多」，不报一份看着完整其实缺条目
   的特征 —— 行要落库（extra_json），一块板的特征实测最大 1.3KB。
"""
from __future__ import annotations

import json
import math

from common.num_parse import fmt_num

FEATURES_VERSION = 1

# 顶点转角判据：直角 ±5° 内算「轴对齐」，其余算斜边/圆弧采样点
ORTH_TOL = 5.0
# 圆弧离散段：单点转角落在这个区间才可能是圆弧（太小=噪声，太大=倒角/斜切）
ARC_MIN_TURN = 1.5
ARC_MAX_TURN = 30.0
# 拟合圆后，采样点到圆的最大允许偏差（相对半径 + 绝对下限）
ARC_RESIDUAL_REL = 0.02
ARC_RESIDUAL_ABS = 1.0
# 「是圆弧」的两道诚实闸（真图实测：配饰屋 61 段「弧」里 24 段长不到 10mm、
# 中位半径 3mm、中位扫角 348.7° —— 那是成环锯齿，不是板边上的圆角）
ARC_MIN_LEN = 3.0        # 折线长低于此 → 不是可加工圆弧
ARC_MAX_SWEEP = 300.0    # 扫角大到接近整圈却没占满整颗轮廓 → 锯齿自回环
# 面积守恒核对容差
AREA_TOL = 0.02


def _turn_at(pts, i):
    """顶点 i 的转角（度，带符号：+ 左转/逆时针外凸方向）。"""
    n = len(pts)
    ax, ay = pts[i - 1]
    bx, by = pts[i]
    cx, cy = pts[(i + 1) % n]
    v1x, v1y = bx - ax, by - ay
    v2x, v2y = cx - bx, cy - by
    if (abs(v1x) + abs(v1y)) < 1e-9 or (abs(v2x) + abs(v2y)) < 1e-9:
        return 0.0
    return math.degrees(math.atan2(v1x * v2y - v1y * v2x, v1x * v2x + v1y * v2y))


def _seg_len(a, b):
    return math.hypot(b[0] - a[0], b[1] - a[1])


def _inside(x, y, pts):
    """偶次交叉法（与 part_profile 同语义，这里自带一份避免跨模块摸私有函数）。"""
    inside, n, j = False, len(pts), len(pts) - 1
    for i in range(n):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > y) != (yj > y):
            if x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
                inside = not inside
        j = i
    return inside


def _fit_circle(a, b, c):
    """三点定圆 → (cx, cy, r)；共线 → None。"""
    ax, ay = a
    bx, by = b
    cx, cy = c
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-9:
        return None
    a2, b2, c2 = ax * ax + ay * ay, bx * bx + by * by, cx * cx + cy * cy
    ux = (a2 * (by - cy) + b2 * (cy - ay) + c2 * (ay - by)) / d
    uy = (a2 * (cx - bx) + b2 * (ax - cx) + c2 * (bx - ax)) / d
    return ux, uy, math.hypot(ax - ux, ay - uy)


# --------------------------------------------------------------------------
# 矩形差集：基础矩形 − 缺角/槽（只对轴对齐直角多边形精确）
# --------------------------------------------------------------------------
def _complement_rects(pts, w, h):
    """在「顶点 x/y 构成的网格」上取并集，得到 bbox 内、多边形外的若干极大矩形。

    网格取所有顶点的 x/y（≤48×48 量级），对每个格子用中心点判内外 —— 对轴对齐
    直角多边形这是**精确**的（边界恰好落在网格线上）。每次用直方图法取当前
    最大的一块补矩形，吃掉它再取下一块，直到补完（上限 32 块，防齿形爆炸）。
    """
    xs = sorted({round(p[0], 6) for p in pts} | {0.0, round(w, 6)})
    ys = sorted({round(p[1], 6) for p in pts} | {0.0, round(h, 6)})
    nx, ny = len(xs) - 1, len(ys) - 1
    if nx <= 0 or ny <= 0 or nx * ny > 40000:
        return []
    grid = []
    for i in range(nx):
        mx = (xs[i] + xs[i + 1]) / 2.0
        row = []
        for j in range(ny):
            my = (ys[j] + ys[j + 1]) / 2.0
            row.append(not _inside(mx, my, pts))
        grid.append(row)

    def _largest_rect():
        """直方图法取当前最大补矩形 → (面积, x0, x1, y0, y1)（格子下标，闭区间）。

        heights[j] = 以第 j 列（y 方向）为底、在当前 x 行往回连续 True 的长度；
        栈式求最大直方图时，pop 出的 (pos, ph) 对应 y 区间 [pos, j-1]、
        x 方向连续长度 ph（即行 i-ph+1..i）。
        """
        heights = [0] * ny
        best = None
        for i in range(nx):
            for j in range(ny):
                heights[j] = heights[j] + 1 if grid[i][j] else 0
            stack = []
            for j in range(ny + 1):
                hh = heights[j] if j < ny else 0
                start = j
                while stack and stack[-1][1] > hh:
                    pos, ph = stack.pop()
                    area = ph * (j - pos)
                    if best is None or area > best[0]:
                        best = (area, i - ph + 1, i, pos, j - 1)
                    start = pos
                stack.append((start, hh))
        return best

    rects = []
    while len(rects) < 32:
        r = _largest_rect()
        if not r or r[0] <= 0:
            break
        _area, x0, x1, y0, y1 = r
        rects.append({"x": xs[x0], "y": ys[y0],
                      "w": xs[x1 + 1] - xs[x0], "h": ys[y1 + 1] - ys[y0]})
        for i in range(x0, x1 + 1):
            for j in range(y0, y1 + 1):
                grid[i][j] = False
    return rects


def _classify_cut(r, w, h):
    """按「这块补矩形贴着基础矩形的哪几条边」定它的工艺名。

    口径（看的是**这块在哪个方向被切透**，不是它贴了几条边）：
        贴 0 边        → hole    内腔（外环反解正常不会出现，出现就是点集有问题）
        x 方向贯穿     → groove  通槽：整块板在这条方向被切透，side 记贯穿轴
        y 方向贯穿     → groove  同上
        贴相邻两边     → notch   缺角：切掉一个角，side 记是哪一角（BL/RT…）
        贴一条边       → slot    凹口：从某条边凹进去，不贯穿
    """
    eps = 1e-3
    s = set()
    if r["x"] <= eps:
        s.add("L")
    if r["y"] <= eps:
        s.add("B")
    if abs(r["x"] + r["w"] - w) <= eps:
        s.add("R")
    if abs(r["y"] + r["h"] - h) <= eps:
        s.add("T")
    if not s:
        return "hole", ""
    if {"L", "R"} <= s:
        return "groove", "L-R"
    if {"T", "B"} <= s:
        return "groove", "T-B"
    if len(s) >= 2:
        return "notch", "".join(sorted(s))
    return "slot", next(iter(s))


# --------------------------------------------------------------------------
# 圆弧段识别
# --------------------------------------------------------------------------
def _arc_runs(pts):
    """把连续同向、单点转角都在圆弧区间里的顶点段认成候选圆弧 → [(i0, i1)]（闭区间下标）。

    ⚠ 整圈都是圆弧（圆/椭圆）时，游标会转回起点 → 必须硬停，否则死循环（实测踩过）。

    ★ 2026-11-23（圆角板误判大弧）：圆角与直边**相切**，切点处切线连续，单点转角
      只有 4~5°，与弧离散点（4.5°/点）无法靠转角区分 —— 只要轮廓里没有「直边中间
      采样点」，整块 R60 圆角板会被串成一颗 R1019 的假大弧（实测 1500×550 顶板的
      straight_mm 报成 −22662、arcs 出现 7 条同参数假弧）。
      切分靠**段长突变**：弧段是密集离散点（R60、4.5°/点 → 弦长 ≈4.7mm），
      直边是一整段（数百 mm）。段长超过中位段长 4 倍（且 >15mm）即视为直边，run 到此为止。
    """
    n = len(pts)
    seg = [_seg_len(pts[i], pts[(i + 1) % n]) for i in range(n)]
    _fin = [s for s in seg if s > 1e-9]
    _med = sorted(_fin)[len(_fin) // 2] if _fin else 0.0
    long_thr = max(_med * 4.0, 15.0)
    turns = [_turn_at(pts, i) for i in range(n)]
    # ★ 2026-11-23：扫描起点必须落在「直边之后」，否则起点落在弧中间会把整条
    #   弧劈成首尾两段（实测 R60×90° 被拆成 44.95° + 90.02° 两条重叠弧）。
    start = 0
    for _i in range(n):
        if seg[_i] > long_thr:
            start = (_i + 1) % n
            break
    if start:
        pts = list(pts[start:]) + list(pts[:start])
        seg = seg[start:] + seg[:start]
        turns = turns[start:] + turns[:start]
    runs, i, guard = [], 0, 0
    while i < n and guard <= n:
        guard += 1
        t = turns[i]
        if not (ARC_MIN_TURN <= abs(t) <= ARC_MAX_TURN):
            i += 1
            continue
        j, sign = i, 1 if t > 0 else -1
        span = 1
        while span < n:
            k = (j + 1) % n
            if seg[j] > long_thr:              # 长直边（半径远大于板厚）：不是弧，断开
                break
            tk = turns[k]
            if not (ARC_MIN_TURN <= abs(tk) <= ARC_MAX_TURN):
                break
            if (1 if tk > 0 else -1) != sign:
                break
            j = k
            span += 1
        if span >= 4:
            runs.append((i, j))
        if span >= n - 1:
            break                              # 整圈都是圆弧：一颗圆，认一次就收
        nxt = (j + 1) % n
        if nxt <= i:
            # ★ 2026-11-23：run 跨过 0 下标绕回起点，游标会重复扫同一段（实测一条
            #   R60 弧被识别成 7 条同参数 90° 弧）。绕回即整圈扫完，收工。
            break
        i = nxt
    if start:
        # 索引还原到调用方传入的点列坐标系（_fit_arc 用原始 pts 下标取点）
        runs = [((_a + start) % n, (_b + start) % n) for (_a, _b) in runs]
    return runs


def _fit_arc(pts, i0, i1):
    """一段候选圆弧 → 真圆（三点定圆 + 残差核对）；不像圆就标 spline。"""
    n = len(pts)
    idx = [(i0 + k) % n for k in range(((i1 - i0) % n) + 1)]
    if len(idx) < 4:
        return None
    a, b, c = pts[idx[0]], pts[idx[len(idx) // 2]], pts[idx[-1]]
    fit = _fit_circle(a, b, c)
    length = sum(_seg_len(pts[idx[k]], pts[idx[k + 1]]) for k in range(len(idx) - 1))
    chord = _seg_len(pts[idx[0]], pts[idx[-1]])
    out = {"i0": i0, "i1": i1, "n_pts": len(idx), "len_mm": round(length, 2),
           "chord_mm": round(chord, 2)}
    if not fit:
        return dict(out, kind="spline", reason="三点共线")
    cx, cy, r = fit
    resid = max(abs(math.hypot(p[0] - cx, p[1] - cy) - r) for p in (pts[i] for i in idx))
    if resid > max(ARC_RESIDUAL_ABS, r * ARC_RESIDUAL_REL):
        return dict(out, kind="spline", r=round(r, 2),
                    reason="圆拟合残差 %.2fmm 超限" % resid)
    ang = lambda p: math.atan2(p[1] - cy, p[0] - cx)  # noqa: E731
    a0, a1 = ang(pts[idx[0]]), ang(pts[idx[-1]])
    # 走向：这段顶点的转角同号为正 → 逆时针；反向时把 CCW 角折成实际扫过角
    sign = 1.0 if sum(_turn_at(pts, k) for k in idx) >= 0 else -1.0
    sweep = math.degrees(((a1 - a0) * sign) % (2 * math.pi))
    closed_run = len(idx) >= len(pts) - 1
    if sweep > 350.0 and closed_run:
        return dict(out, kind="circle", cx=round(cx, 2), cy=round(cy, 2), r=round(r, 2),
                    a0=round(math.degrees(a0), 2), a1=round(math.degrees(a1), 2),
                    sweep_deg=360.0, true_len_mm=round(2.0 * math.pi * r, 2))
    # 两道「别谎报」闸（真图实测出来的两类碎屑，见模块头口径铁律③）：
    #   ① 弧长只有几 mm 的「圆角」= polygonize 成环时的锯齿，报 R2mm 圆弧是骗人的；
    #   ② 扫角接近整圈却没占满整颗轮廓 = 锯齿自己绕了一圈，不是板边上的圆弧。
    if length < ARC_MIN_LEN:
        return dict(out, kind="spline", r=round(r, 2), sweep_deg=round(sweep, 2),
                    reason="折线长仅 %.1fmm：成环碎屑不是圆弧" % length)
    if sweep > ARC_MAX_SWEEP:
        return dict(out, kind="spline", r=round(r, 2), sweep_deg=round(sweep, 2),
                    reason="扫角 %.0f° 但未占满轮廓：锯齿自回环" % sweep)
    return dict(out, kind="arc", cx=round(cx, 2), cy=round(cy, 2), r=round(r, 2),
                a0=round(math.degrees(a0), 2), a1=round(math.degrees(a1), 2),
                sweep_deg=round(sweep, 2),
                # 弦线折出来的折线长（len_mm）一定短于真弧长：下料/封边要的是 r·θ
                true_len_mm=round(r * math.radians(sweep), 2),
                pts=[[round(p[0], 2), round(p[1], 2)] for p in (pts[i] for i in idx)])


def _chamfers(pts, w, h):
    """斜切角：夹在两条**互相垂直的轴对齐直边**之间的那一段斜边。

    报的是「斜边本身」而不是「顶点」，所以 legs 是实打实的两条直角边（= 被切掉的那
    块三角形的两腰），拿去写「右上角切 45×45」这种刀路语义不会错。旧版按顶点报，
    把整条邻边当成了腰（实测 45° 倒角报成 leg=380），就是这么来的。
    """
    n, out = len(pts), []
    eps = 1e-6
    for i in range(n):
        a, b = pts[i], pts[(i + 1) % n]
        dx, dy = b[0] - a[0], b[1] - a[1]
        L = math.hypot(dx, dy)
        if L < 5.0 or abs(dx) < eps or abs(dy) < eps:
            continue                                      # 太短=圆角/噪声；轴对齐=直边
        p, q = pts[(i - 1) % n], pts[(i + 2) % n]
        prev_v, next_v = abs(a[0] - p[0]) < eps, abs(b[0] - q[0]) < eps
        if prev_v == next_v:
            continue                                      # 两邻边同向：不是「切掉一个角」
        corner = [a[0] if prev_v else b[0], a[1] if next_v else b[1]]
        leg_a = _seg_len(a, corner)
        leg_b = _seg_len(b, corner)
        if min(leg_a, leg_b) < 5.0:
            continue
        out.append({"from": [round(a[0], 2), round(a[1], 2)],
                    "to": [round(b[0], 2), round(b[1], 2)],
                    "bevel_mm": round(L, 2),
                    # 斜边与 x 轴的**锐夹角**：同一根线按顶点顺序可能算出 135°，折一下
                    "angle_deg": round(_acute_angle_deg(dy, dx), 1),
                    "leg_a_mm": round(leg_a, 2), "leg_b_mm": round(leg_b, 2),
                    "corner": [round(corner[0], 2), round(corner[1], 2)],
                    "at": _corner_tag(corner, w, h)})
    return out


def _acute_angle_deg(dy, dx):
    a = abs(math.degrees(math.atan2(dy, dx))) % 180.0
    return min(a, 180.0 - a)


def _corner_tag(corner, w, h):
    """角点落在基础矩形的哪一角（刀路语义里要说「哪个角」）。"""
    eps = 1e-3
    x = "L" if corner[0] <= eps else ("R" if abs(corner[0] - w) <= eps else "")
    y = "B" if corner[1] <= eps else ("T" if abs(corner[1] - h) <= eps else "")
    if not x or not y:
        return "边内"                                     # 斜边在边的中间，不是切角
    return {"LT": "左上", "RT": "右上", "LB": "左下", "RB": "右下"}.get(x + y, "角外")


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------
def decompose(profile):
    """真实轮廓 → 参数化特征树（见模块头）。不可信轮廓 → None。"""
    try:
        from common.part_profile import is_trustworthy
    except Exception:                                        # noqa: BLE001
        return None
    if not is_trustworthy(profile):
        return None
    pts = [[float(p[0]), float(p[1])] for p in profile["points"]]
    w, h = float(profile["w"]), float(profile["h"])
    if len(pts) < 4 or w <= 0 or h <= 0:
        return None
    turns = [_turn_at(pts, i) for i in range(len(pts))]
    rectilinear = all(abs(abs(t) - 90.0) <= ORTH_TOL for t in turns)
    arcs = [_fit_arc(pts, i0, i1) for (i0, i1) in _arc_runs(pts)]
    arcs = [a for a in arcs if a]
    cuts, coverage, lossy = [], None, False
    if rectilinear and not arcs:
        area = float(profile.get("area_mm2") or 0.0)
        bbox_area = w * h
        for r in _complement_rects(pts, w, h):
            kind, tag = _classify_cut(r, w, h)
            cuts.append({"kind": kind, "side": tag,
                         "x": round(r["x"], 2), "y": round(r["y"], 2),
                         "w": round(r["w"], 2), "h": round(r["h"], 2),
                         "area_mm2": round(r["w"] * r["h"], 2)})
        cut_area = sum(c["area_mm2"] for c in cuts)
        coverage = (area + cut_area) / bbox_area if bbox_area > 0 else 0.0
        # 面积不守恒 = 补矩形没能还原这块形状（斜边被网格近似、或形状不是直角多边形）
        lossy = abs(coverage - 1.0) > AREA_TOL
    edges = []
    n = len(pts)
    for i in range(n):
        a, b = pts[i], pts[(i + 1) % n]
        L = _seg_len(a, b)
        if L < 0.01:
            continue
        edges.append({"from": [round(a[0], 2), round(a[1], 2)],
                      "to": [round(b[0], 2), round(b[1], 2)],
                      "len_mm": round(L, 2),
                      "angle_deg": round(math.degrees(math.atan2(b[1] - a[1], b[0] - a[0])), 1)})
    curve = [a for a in arcs if a.get("kind") in ("arc", "circle")]
    splines = [a for a in arcs if a.get("kind") not in ("arc", "circle")]
    # 折线长（顶点弦线之和）用来从总边长里扣掉弧段；真弧长 r·θ 才是封边/下料要的数
    arc_poly = sum(float(a.get("len_mm") or 0.0) for a in curve)
    arc_len = sum(float(a.get("true_len_mm") or a.get("len_mm") or 0.0) for a in curve)
    straight = sum(float(e["len_mm"]) for e in edges)
    kinds = {c["kind"] for c in cuts}
    cham = _chamfers(pts, w, h)
    if curve and splines:
        fit_kind = "curve+poly"
    elif curve:
        fit_kind = "arc" if not kinds else "arc+cut"
    elif rectilinear:
        fit_kind = "rect" if not kinds else "rect_cut"
    elif splines:
        fit_kind = "curve"
    elif cham:
        fit_kind = "bevel"          # 有斜切角 → 不是纯直角板（差集口径不适用，故无 cuts）
    else:
        fit_kind = "mixed" if kinds else "custom"
    out = {"v": FEATURES_VERSION,
           "base": {"w": round(w, 2), "h": round(h, 2)},
           "fit": fit_kind,
           "rectilinear": rectilinear,
           "cuts": cuts,
           "arcs": curve,
           "splines": splines,
           "chamfers": cham,
           "edges": edges,
           "straight_mm": round(straight - arc_poly, 2),
           "arc_mm": round(arc_len, 2),
           "perimeter_mm": round(straight - arc_poly + arc_len, 2),
           "coverage": (round(coverage, 4) if coverage is not None else None),
           "lossy": bool(lossy)}
    # 内环（孔/内窗）：轮廓层已经登记并滤过碎屑，这里只原样带出，不重复判形状。
    # 无内环的特征树与改造前逐字节一致（不多塞一堆 0/None 键）。
    holes = profile.get("holes") or []
    n_holes = int(profile.get("n_holes") or len(holes))
    if n_holes:
        out["holes"] = holes
        out["n_holes"] = n_holes
        out["hole_area_mm2"] = profile.get("hole_area_mm2")
        out["net_area_mm2"] = profile.get("net_area_mm2")
        if str(profile.get("shape_kind") or "") == "frame":
            out["is_frame"] = True
        # 最大内窗单独给一份：框件下料要的就是这一刀，不必翻清单找
        win = max(holes, key=lambda x: float(x.get("area_mm2") or 0.0), default=None)
        if win:
            out["window"] = win
    return out


_ROW_ARC_KEYS = ("kind", "r", "cx", "cy", "sweep_deg", "len_mm", "true_len_mm",
                 "i0", "i1")        # i0/i1 = 这段弧在 points 里的首尾下标（刀路要找端点）
_ROW_HOLE_KEYS = ("kind", "cx", "cy", "w", "h", "r")     # 孔不带点集：位置+大小够写工序
_MAX_ITEMS = 12
_MAX_ROW_CHARS = 1600               # 行要落库（extra_json）：一块板的特征不许超过这个数


def compact(f, limit=_MAX_ITEMS):
    """特征树 → 紧凑版（去掉点集类大字段：逐边清单、弧段采样点）。

    三类清单各留 ``limit`` 条；整体仍超预算就一条条往下砍，砍过就标
    ``truncated=True`` —— 调用方知道「这块比报出来的复杂」，要全量就回点集现算，
    不会拿到一份看起来完整其实缺条目的特征。
    """
    if not isinstance(f, dict):
        return None
    cuts = f.get("cuts") or []
    arcs = [{k: a[k] for k in _ROW_ARC_KEYS if k in a} for a in (f.get("arcs") or [])]
    cham = f.get("chamfers") or []
    holes = [{k: hh[k] for k in _ROW_HOLE_KEYS if k in hh} for hh in (f.get("holes") or [])]
    out = {"v": FEATURES_VERSION, "fit": f.get("fit"), "base": f.get("base"),
           "rectilinear": f.get("rectilinear"),
           "cuts": cuts[:limit], "arcs": arcs[:limit], "chamfers": cham[:limit],
           "n_edges": len(f.get("edges") or []),
           "n_splines": len(f.get("splines") or []),
           "straight_mm": f.get("straight_mm"), "arc_mm": f.get("arc_mm"),
           "perimeter_mm": f.get("perimeter_mm"),
           "coverage": f.get("coverage"), "lossy": f.get("lossy")}
    if holes:
        # 孔清单可能因限量被截短，但 n_holes/总面积/净面积始终是全量口径
        out["holes"] = holes[:limit]
        out["n_holes"] = int(f.get("n_holes") or len(holes))
        out["hole_area_mm2"] = f.get("hole_area_mm2")
        out["net_area_mm2"] = f.get("net_area_mm2")
        win = f.get("window")
        if isinstance(win, dict):
            out["window"] = {k: win[k] for k in _ROW_HOLE_KEYS + ("area_mm2",) if k in win}
        if f.get("is_frame"):
            out["is_frame"] = True
    for _k, _src in (("n_cuts", cuts), ("n_arcs", arcs), ("n_chamfers", cham)):
        if len(_src) > limit:
            out[_k] = len(_src)
    if limit > 1 and len(json.dumps(out, ensure_ascii=False)) > _MAX_ROW_CHARS:
        out = compact(f, max(1, limit - 4))
        out["truncated"] = True
    return out


def for_row(profile):
    """轮廓 → **紧凑**特征字典，可直接挂到 BOM 行（``shape_features``）。

    与 :func:`decompose` 的差别只为体积：行要落库，装不下每条边和每个采样点
    —— 那些从 ``profile.points`` 现算就行（``decompose`` 是唯一实现处）。
    拆不动 / 轮廓不可信 → None（调用方按包围盒走，与改造前一致）。
    """
    return compact(decompose(profile))


def unroll_mm(features, thickness_mm, neutral="mid"):
    """弧件**展开长度**（下料用的那条线的长度）。

    弯板按图面外弧下料会多算料：外弧半径 R、内弧 R−t，中和轴在 R−t/2。
    ``neutral``：mid（默认，中和轴）/ outer（表板面）/ inner（背弧面）。
    取不到圆弧特征 → None（调用方按轮廓周长或包围盒，绝不硬编一个半径）。
    """
    if not isinstance(features, dict) or not features.get("arcs"):
        return None
    try:
        t = float(thickness_mm or 0)
    except (TypeError, ValueError):
        return None
    if t <= 0:
        return None
    total = 0.0
    for a in features["arcs"]:
        r = float(a.get("r") or 0)
        sweep = math.radians(float(a.get("sweep_deg") or 0))
        if r <= 0 or sweep <= 0:
            continue
        rn = r - t / 2.0 if neutral == "mid" else (r if neutral == "outer" else max(r - t, 0.0))
        total += rn * sweep
    return round(total, 2)


# ★ 2026-11-11 代码审查：删掉本地 `_num`。它名为「数值」却返回**字符串**
#   （'615' / '?'），与其余 10 处返回 float/None 的 _num 同名不同义，是最容易
#   踩的一类陷阱。改用语义明确的 fmt_num（实现在 common/num_parse）。


def summary_cn(features):
    """特征树 → 一句人话（工艺提示/界面展示用，不做判定）。"""
    if not isinstance(features, dict):
        return ""
    bits = []
    # 截断过的清单不能报成「就这么几个」—— 加 ≥，并说明全量要回点集现算
    ge = "≥" if features.get("truncated") else ""
    n = {"notch": 0, "slot": 0, "groove": 0, "hole": 0}
    for c in features.get("cuts") or []:
        n[c["kind"]] = n.get(c["kind"], 0) + 1
    if n["notch"]:
        bits.append("%s%d 处缺角" % (ge, n["notch"]))
    if n["slot"]:
        bits.append("%s%d 处凹口" % (ge, n["slot"]))
    if n["groove"]:
        bits.append("%s%d 道通槽" % (ge, n["groove"]))
    if n["hole"]:
        bits.append("%s%d 处内腔" % (ge, n["hole"]))
    hs = features.get("holes") or []
    n_h = int(features.get("n_holes") or len(hs))
    if n_h:
        if features.get("is_frame") and isinstance(features.get("window"), dict):
            _wd = features["window"]
            bits.append("口字框·中间空 %s×%s" % (fmt_num(_wd.get("w")), fmt_num(_wd.get("h"))))
        elif hs and all(x.get("kind") == "circle" for x in hs):
            bits.append("%s%d 个圆孔(R%s)" % (ge, n_h, fmt_num(hs[0].get("r"))))
        else:
            bits.append("%s%d 个内孔/内窗" % (ge, n_h))
    if features.get("arcs"):
        a = features["arcs"][0]
        bits.append("%s%d 段圆弧(R%s、%s°)" % (ge, int(features.get("n_arcs")
                                                        or len(features["arcs"])),
                                               ("%g" % a["r"]) if a.get("r") else "?",
                                               ("%g" % a["sweep_deg"]) if a.get("sweep_deg") else "?"))
    ch = features.get("chamfers") or []
    if ch:
        n_ch = int(features.get("n_chamfers") or len(ch))
        bits.append(("%s%d 处斜切（%s %g×%g）" % (ge, n_ch, ch[0].get("at") or "?",
                                                 ch[0]["leg_a_mm"], ch[0]["leg_b_mm"]))
                    if n_ch == 1 else "%s%d 处斜切" % (ge, n_ch))
    n_sp = int(features.get("n_splines") or len(features.get("splines") or []))
    if n_sp:
        bits.append("非圆曲线 %d 段" % n_sp)
    if features.get("lossy"):
        bits.append("拆解未闭合，仅提示")
    if features.get("truncated"):
        bits.append("清单已截断，全量按点集现算")
    return "·".join(bits)
