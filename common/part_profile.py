# -*- coding: utf-8 -*-
"""part_profile —— 异形板件的「真实轮廓」语义层（形状 / 面积 / 分类）。

为什么需要这一层
----------------
图纸里异形件（L 形门板、弧形靠背、U 形包边、挖角侧板）的**真实形状**一直都在：
矢量解析时 shapely 的 ``polygonize`` 已经析出闭合多边形，多边形面积 ``p.area``
也是准的。但这条信息在往下游走时被逐层丢弃：

    解析 → 轮廓只留 bbox（宽×高）→ BOM 行只留 outline_mm{L,W}
         → 派生材料按 L*W 算面积         → 3D 一律长方体

对规则矩形这没损失；对异形件，L 形缺掉的那块被当成用料算了钱（实测 L 形门板
包围盒 0.2138 m²、真实 0.1791 m²，多算 19%），3D 又是个大方块，和图纸对不上。

本模块把「轮廓」当成一个语义对象携带：**点集 + 真实面积 + 填充率 + 形状分类**，
纯 stdlib、零依赖、可单测、可 JSON 序列化（能直接落 BOM 行 / 传前端）。

口径铁律（与全域一致）
----------------------
① **绝不猜**：拿不到可信轮廓就返回 None，调用方按包围盒算 —— 不允许拿 bbox
   当异形面积静默顶包。
② **外轮廓算料，不扣内孔**：板件耗材 = 外轮廓面积。内孔掏出来的那块是废料，
   扣掉它只会低估用料；L 形缺角那块料仍可另用，同样不该从用量里扣。开料的
   边角损耗由既有 ``_waste_ratio`` 统一覆盖，不在这里重复算。
   内环本身（孔/槽/内窗）**照单登记**进 ``holes/n_holes/hole_area_mm2/net_area_mm2``
   —— 登记不是为了扣料，而是因为「一块有 22 个孔的板」和「一块整板」是两道工序、
   两个 3D 模型；要用净面积的人读 ``net_area_mm2``，算料默认仍读 ``area_mm2``。
③ **包围盒保留原职**：套裁排板、装配占位、体积/重量近似仍用 bbox，两条口径
   并存、各管各的（``profile`` 管「耗多少料 / 长什么样」，``bbox`` 管「占多大地方」）。

形状分类（确定性，不调模型）
--------------------------
    rect   方形    填充率 ≥ 97%（缺角/凹口小于 3% 按方形处理，避免噪声造异形）
    frame  口字框  外环是方形、但内窗占板面 ≥ 10%（门框/骨架：远看是矩形，其实中间是空的）
    L      L 形    包围盒 3 个角在轮廓内（缺一个角）
    U      U 形    包围盒 2 个角在轮廓内（两边/三边结构）
    arc    弧形    轮廓凸（面积≈凸包面积）但填充率明显小于 1（圆弧/半圆/D 形）
    custom 异形   其余（斜切、梯形、不规则多边形……）

分类只用于展示与工艺提示（如异形封边/异形开料），**用量一律按面积算**，
不按分类套公式 —— 面积本身已经是最准确的依据。
"""
from __future__ import annotations

import math

PROFILE_VERSION = 1

# 填充率 ≥ 此值视为方形（缺角 <3% 是图线噪声，不该标成异形）
RECT_FILL = 0.97
# 填充率低于此值轮廓不可信（大概率是图框线/多视图粘连/退化成一条线）
MIN_TRUST_FILL = 0.05
# 最多保留的轮廓点数（48 个点足够表达 L/U/弧，再多只会撑大 BOM JSON）
MAX_POINTS = 48
# ★ 2026-11-23 含弧轮廓的点数上限（RDP 容差按 span*0.002 走，1500 跨度的板是 3mm，
#   会把 R60 圆弧压成 2 段——实测 53 点被简化到 11 点、弧角变直边）。
#   含弧轮廓放宽上限，实测 2×R60 的板 53 点，设 96 可无损保留。
ARC_MAX_POINTS = 96
# 内环最小计入面积：低于此值是图线碎屑（重叠线头/填充边界），报「有孔」是骗人的
HOLE_MIN_MM2 = 4.0
# 圆孔判据：4πA/P² ≥ 此值当圆（实测真图内环中位圆度 0.44，多数其实是方孔/槽）
ROUND_HOLE = 0.85
# 最大内窗占外环面积 ≥ 此值 → 这块板是「口字框」而不是整板（实测一块内窗占 84%）
FRAME_HOLE_FILL = 0.10
# 行上最多携带的内环数（实测单块最多 22 个）：超了照旧统计总数与总面积，只截清单
MAX_HOLES = 16
# 单个内环保留点数（孔/窗形状够用；圆孔与方孔根本不带点集）
HOLE_MAX_POINTS = 12

SHAPE_LABELS = {"rect": "方形", "L": "L形", "U": "U形", "arc": "弧形",
                "frame": "口字框", "custom": "异形"}


# --------------------------------------------------------------------------
# 基础几何（纯 stdlib）
# --------------------------------------------------------------------------
def _clean_points(points):
    """输入点列 → [[x,y],...]（去掉连续重复点与闭合重复的尾点）。"""
    out = []
    for p in points or []:
        try:
            x, y = float(p[0]), float(p[1])
        except (TypeError, ValueError, IndexError):
            continue
        if not (math.isfinite(x) and math.isfinite(y)):
            continue
        if out and abs(out[-1][0] - x) <= 1e-9 and abs(out[-1][1] - y) <= 1e-9:
            continue
        out.append([x, y])
    if len(out) >= 2 and abs(out[0][0] - out[-1][0]) <= 1e-9 \
            and abs(out[0][1] - out[-1][1]) <= 1e-9:
        out.pop()
    return out


def _shoelace(pts):
    """鞋带公式面积（绝对值，mm²）。"""
    n = len(pts)
    if n < 3:
        return 0.0
    s = 0.0
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return abs(s) / 2.0


def _perimeter(pts):
    n = len(pts)
    if n < 2:
        return 0.0
    s = 0.0
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        s += math.hypot(x2 - x1, y2 - y1)
    return s


def _hull(pts):
    """Andrew 单调链凸包（逆时针）。点数 >200 时先均匀抽稀，保证 O(n log n) 可控。"""
    ps = sorted((float(x), float(y)) for x, y in pts)
    if len(ps) > 200:
        step = len(ps) / 200.0
        ps = [ps[int(i * step)] for i in range(200)]
    if len(ps) < 3:
        return ps

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower = []
    for p in ps:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper = []
    for p in reversed(ps):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _point_in_poly(x, y, pts):
    """射线法判点是否在多边形**内部**（边界由调用方用内缩点规避，不依赖边界语义）。"""
    inside = False
    n = len(pts)
    j = n - 1
    for i in range(n):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > y) != (yj > y):
            xcross = (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi
            if x < xcross:
                inside = not inside
        j = i
    return inside


def _rdp_open(pts, tol):
    """Douglas-Peucker 简化（开口折线，迭代实现，避免深递归）。"""
    n = len(pts)
    if n < 3 or tol <= 0:
        return list(pts)
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    tol2 = tol * tol
    while stack:
        a, b = stack.pop()
        if b <= a + 1:
            continue
        x1, y1 = pts[a]
        x2, y2 = pts[b]
        dx, dy = x2 - x1, y2 - y1
        seg2 = dx * dx + dy * dy
        best_i, best_d2 = -1, -1.0
        for i in range(a + 1, b):
            px, py = pts[i]
            if seg2 <= 1e-12:
                d2 = (px - x1) ** 2 + (py - y1) ** 2
            else:
                t = ((px - x1) * dx + (py - y1) * dy) / seg2
                t = 0.0 if t < 0 else (1.0 if t > 1 else t)
                qx, qy = x1 + t * dx, y1 + t * dy
                d2 = (px - qx) ** 2 + (py - qy) ** 2
            if d2 > best_d2:
                best_i, best_d2 = i, d2
        if best_i > 0 and best_d2 > tol2:
            keep[best_i] = True
            stack.append((a, best_i))
            stack.append((best_i, b))
    return [pts[i] for i in range(n) if keep[i]]


def _simplify_closed(pts, max_pts=MAX_POINTS):
    """闭合环简化：按到首点最远点切成两条折线各做 RDP；仍超限就放大容差重试。"""
    n = len(pts)
    if n <= max_pts:
        return list(pts)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    span = max(max(xs) - min(xs), max(ys) - min(ys)) or 1.0
    tol = span * 0.002
    cur = list(pts)
    for _ in range(6):
        x0, y0 = cur[0]
        far = max(range(len(cur)), key=lambda i: (cur[i][0] - x0) ** 2 + (cur[i][1] - y0) ** 2)
        a = _rdp_open(cur[:far + 1], tol)
        b = _rdp_open(cur[far:] + [cur[0]], tol)
        cur = a[:-1] + b[:-1]
        if len(cur) <= max_pts:
            return cur
        tol *= 2.0
    # 极端情况（锯齿轮廓）：均匀抽稀兜底，保证点数上限硬约束
    step = len(cur) / float(max_pts)
    return [cur[int(i * step)] for i in range(max_pts)]


# --------------------------------------------------------------------------
# 分类
# --------------------------------------------------------------------------
def _turn_ratio(pts):
    """转角均匀度 = 最大转角 ÷ 平均转角。

    圆弧离散出来的多边形，每个顶点的转角都差不多（比值接近 1）；带直边的形状
    （梯形/切角矩形/D 形）转角集中在几个角上，比值会明显偏大。用于避免把
    「凸的直边多边形」误标成弧形。
    """
    n = len(pts)
    if n < 6:
        return 99.0
    turns = []
    for i in range(n):
        ax, ay = pts[i - 1]
        bx, by = pts[i]
        cx, cy = pts[(i + 1) % n]
        v1x, v1y = bx - ax, by - ay
        v2x, v2y = cx - bx, cy - by
        ang = abs(math.atan2(v1x * v2y - v1y * v2x, v1x * v2x + v1y * v2y))
        turns.append(ang)
    mean = sum(turns) / float(n)
    if mean <= 1e-9:
        return 99.0
    return max(turns) / mean


def classify(area_mm2, bbox_area_mm2, pts, has_arc=False):
    """形状分类（见模块注释的判据表）。只做展示/工艺提示，不参与面积计算。

    ``has_arc`` ★ 2026-11-23：边界含圆弧段。填充率接近 1 时（R60 圆角顶板 0.9981）
    原判据一律归 "rect"，展示与实际不符；含弧则归 "arc"。
    """
    try:
        a = float(area_mm2 or 0.0)
        b = float(bbox_area_mm2 or 0.0)
    except (TypeError, ValueError):
        return "custom"
    if a <= 0 or b <= 0 or len(pts or []) < 3:
        return "custom"
    fill = a / b
    if fill >= RECT_FILL:
        return "arc" if has_arc else "rect"
    xs = [float(p[0]) for p in pts]
    ys = [float(p[1]) for p in pts]
    w, h = max(xs) - min(xs), max(ys) - min(ys)
    if w <= 0 or h <= 0:
        return "custom"
    hull = _hull(pts)
    hull_area = _shoelace(hull)
    convex = hull_area > 0 and a / hull_area >= 0.97
    # 弧形 = 凸轮廓 + 转角均匀（圆弧/圆形/圆角件）。三角形/梯形同样是凸的，
    # 但转角都集中在角点上，硬叫「弧形」会误导工艺，归 custom。
    if convex and fill >= 0.6 and _turn_ratio(pts) <= 3.0:
        return "arc"
    # 用「内缩 0.5mm 的角点」判在不在里面：贴边点对射线法不稳定，内缩后语义明确
    eps = min(0.5, w * 0.001, h * 0.001)
    corners = [(eps, eps), (w - eps, eps), (w - eps, h - eps), (eps, h - eps)]
    inside = sum(1 for (x, y) in corners if _point_in_poly(x, y, pts))
    if inside == 3 and fill >= 0.55:
        return "L"                     # 缺一个角 → L 形
    # 四角都在、中心不在 → 开口向上/向侧的三边结构（U/C 形，含两块通高立板）
    if inside == 4 and not _point_in_poly(w / 2.0, h / 2.0, pts):
        return "U"
    if inside >= 2 and fill >= 0.35:
        return "U"
    return "custom"


def shape_label(kind):
    return SHAPE_LABELS.get(str(kind or ""), "异形")


# --------------------------------------------------------------------------
# 构造 / 判定
# --------------------------------------------------------------------------
def _hole_of(hpts, dx, dy, outer_area):
    """一个内环（孔/槽/内窗）→ 紧凑描述。太小（图线碎屑）→ None。

    圆孔只记圆心+半径、方孔只记宽高，只有真正不规则的内窗才带点集 ——
    一块 22 孔的板挂 22 串点会把行 JSON 撑爆，而这两种孔根本不需要点。
    """
    pts = _clean_points(hpts)
    if len(pts) < 3:
        return None
    pts = [[p[0] - dx, p[1] - dy] for p in pts]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    hx0, hy0 = min(xs), min(ys)
    w, h = max(xs) - hx0, max(ys) - hy0
    if w <= 1e-9 or h <= 1e-9:
        return None                                        # 退化成一条线：不是孔
    pts = [[p[0] - hx0, p[1] - hy0] for p in pts]
    pts = _simplify_closed(pts, max_pts=HOLE_MAX_POINTS)
    area = _shoelace(pts)
    if area < HOLE_MIN_MM2 or area > outer_area:
        return None
    per = _perimeter(pts)
    rec = {"w": round(w, 2), "h": round(h, 2), "area_mm2": round(area, 2),
           "cx": round(hx0 + w / 2.0, 2), "cy": round(hy0 + h / 2.0, 2)}
    roundness = (4.0 * math.pi * area / (per * per)) if per > 1e-9 else 0.0
    fill = area / (w * h)
    if roundness >= ROUND_HOLE:
        r = (w + h) / 4.0
        # 圆孔按 πr² 记：离散成 32 段再简化到 12 点，多边形面积天生比圆小一圈
        # （实测 r6 孔少算 10%），既然已经认出是圆，就用圆的数，不留这个系统偏差。
        rec.update(kind="circle", r=round(r, 2), w=round(2 * r, 2), h=round(2 * r, 2),
                   area_mm2=round(math.pi * r * r, 2))
    elif fill >= RECT_FILL:
        rec.update(kind="rect")
    else:
        rec.update(kind="poly", points=[[round(p[0], 2), round(p[1], 2)] for p in pts])
    return rec


def from_points(points, source="dxf_contour", max_pts=MAX_POINTS, holes=None,
                has_arc=False):
    """点列 → 轮廓对象（原点归到包围盒左下角，便于跨图/跨件复用与 3D 拉伸）。

    ``holes`` 可选：内环点列的列表（与 ``points`` 同一坐标系）。给了就登记成
    ``holes/n_holes/hole_area_mm2/net_area_mm2``，**不改 ``area_mm2``**（口径②：
    算料按外环）。没给或全是碎屑 → 返回对象与改造前逐字节一致。

    ``has_arc`` ★ 2026-11-23：轮廓边界含圆弧段（DXF ARC/CIRCLE 离散而来）。
    只有为 True 时才写 ``has_arc`` 键，旧调用方输出逐字节不变。
    语义：**带圆弧的板不是矩形**——即使填充率接近 1（R60 圆角的顶板 = 0.998），
    按 bbox 建 3D 也会丢掉圆弧，必须走轮廓挤出（``is_irregular`` 认这个标记）。

    返回 dict；点不足/退化（面积或包围盒为 0）→ None（调用方回落包围盒）。
    """
    pts = _clean_points(points)
    if len(pts) < 3:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
    w, h = x1 - x0, y1 - y0
    if w <= 1e-9 or h <= 1e-9:
        return None
    pts = [[p[0] - x0, p[1] - y0] for p in pts]
    # 从最左下角起步：同形状的轮廓规范化后点序列更一致（便于去重/比较）
    k = min(range(len(pts)), key=lambda i: (pts[i][0] + pts[i][1]))
    pts = pts[k:] + pts[:k]
    pts = _simplify_closed(pts, max_pts=(max(max_pts, ARC_MAX_POINTS) if has_arc else max_pts))
    area = _shoelace(pts)
    bbox_area = w * h
    if area <= 1e-9:
        return None
    fill = area / bbox_area
    if fill > 1.0 + 1e-6:
        # 自交多边形（polygonize 一般不会给，但外部传入可能）→ 面积不可信
        return None
    out = {
        "v": PROFILE_VERSION,
        "points": [[round(p[0], 2), round(p[1], 2)] for p in pts],
        "w": round(w, 2),
        "h": round(h, 2),
        "area_mm2": round(area, 2),
        "bbox_area_mm2": round(bbox_area, 2),
        "fill_ratio": round(area / bbox_area, 5),
        "perimeter_mm": round(_perimeter(pts), 2),
        "shape_kind": classify(area, bbox_area, pts, has_arc=has_arc),
        "source": str(source or ""),
    }
    _attach_holes(out, holes, x0, y0)
    if has_arc:
        out["has_arc"] = True
    return out


def _attach_holes(out, holes, dx, dy):
    """内环登记：只加键，绝不改 area_mm2（口径②：算料按外环）。"""
    if not holes:
        return
    recs, total, n, biggest = [], 0.0, 0, 0.0
    for hp in holes:
        rec = _hole_of(hp, dx, dy, float(out["area_mm2"]))
        if not rec:
            continue
        n += 1
        total += float(rec["area_mm2"])
        biggest = max(biggest, float(rec["area_mm2"]))
        if len(recs) < MAX_HOLES:
            recs.append(rec)
    if not n:
        return
    area = float(out["area_mm2"])
    net = max(area - total, 0.0)
    out["holes"] = recs
    out["n_holes"] = n
    out["hole_area_mm2"] = round(total, 2)
    out["net_area_mm2"] = round(net, 2)
    out["fill_ratio_net"] = round(net / float(out["bbox_area_mm2"] or 1.0), 5)
    if n > len(recs):
        out["holes_truncated"] = True
    if out.get("shape_kind") == "rect" and biggest >= FRAME_HOLE_FILL * area:
        out["shape_kind"] = "frame"                         # 中间空一大块的「整板」其实是框


def from_bbox(w, h, source="rectangle"):
    """矩形轮廓（宽×高）—— 给「只有包围盒」的来源一个统一对象，避免调用方分支。"""
    try:
        w, h = float(w), float(h)
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    return from_points([[0, 0], [w, 0], [w, h], [0, h]], source=source)


def is_trustworthy(profile):
    """轮廓是否可用于算料/建模（面积、填充率、点数三条硬条件）。"""
    if not isinstance(profile, dict):
        return False
    pts = profile.get("points") or []
    if len(pts) < 3:
        return False
    try:
        area = float(profile.get("area_mm2") or 0.0)
        fill = float(profile.get("fill_ratio") if profile.get("fill_ratio") is not None
                     else (area / float(profile.get("bbox_area_mm2") or 1.0)))
    except (TypeError, ValueError):
        return False
    return area > 0 and MIN_TRUST_FILL <= fill <= 1.0 + 1e-6


def is_irregular(profile):
    """是否**值得**当异形处理（可信 + 填充率明显小于 1，或板上有孔/内窗）。

    有内环就算异形：外环是矩形的口字框、带 22 个孔的板，按 bbox 看都是「方形」，
    但车间里它们既不是整板、也不是同一道工序 —— 只靠填充率判会把这类件静默
    当成方板（实测首饰架 176 条异形轮廓里 15 条带内环，内窗最大的一块占 84%）。
    """
    if not is_trustworthy(profile):
        return False
    if int(profile.get("n_holes") or 0) > 0:
        return True
    # ★ 2026-11-23：边界含圆弧（DXF ARC/CIRCLE 离散）就算异形 ——
    #   实测 R60 圆角顶板填充率 0.9981，按填充率判会被静默当成矩形，
    #   3D 只能建方盒、圆弧整块丢失。圆弧是真实造型，必须走轮廓挤出。
    if profile.get("has_arc"):
        return True
    try:
        return float(profile.get("fill_ratio") or 1.0) < RECT_FILL
    except (TypeError, ValueError):
        return False


def profile_area_m2(profile):
    """轮廓面积（m²，单件）。不可信 → None。"""
    if not is_trustworthy(profile):
        return None
    try:
        return float(profile["area_mm2"]) / 1e6
    except (TypeError, ValueError):
        return None


def profile_of(obj):
    """从图框 outline / 部件节点 / BOM 行里取轮廓，取不到返回 None。

    三种挂法都要认（解析链路各层挂的位置不同，取值逻辑只此一处）：
      · obj["profile"]                —— 轮廓直接挂在行/节点上；
      · obj["outline"]["profile"]     —— 挂在 outline 里（frame_outline 的写法）；
      · obj 本身就是 outline          —— 上面两种键都在时先取 profile。
    """
    if not isinstance(obj, dict):
        return None
    pf = obj.get("profile")
    if not isinstance(pf, dict) or not pf.get("points"):
        ol = obj.get("outline")
        pf = ol.get("profile") if isinstance(ol, dict) else None
    if not isinstance(pf, dict) or not pf.get("points"):
        return None
    return pf


def fit_points(profile, w=None, h=None, center=False):
    """把轮廓点缩放到目标 w×h（BOM 行尺寸与图框量算允许有细微偏差）。

    center=True 时以 (0,0) 为中心（3D 网格本地坐标系常用），否则左下角在原点。
    返回 [[x,y],...]；轮廓不可用 → 空列表。
    """
    if not is_trustworthy(profile):
        return []
    pts = [[float(p[0]), float(p[1])] for p in profile["points"]]
    pw = float(profile.get("w") or 0.0)
    ph = float(profile.get("h") or 0.0)
    sx = (float(w) / pw) if (w and pw > 0) else 1.0
    sy = (float(h) / ph) if (h and ph > 0) else 1.0
    pts = [[p[0] * sx, p[1] * sy] for p in pts]
    if center:
        cx = (float(w) if w else pw) / 2.0
        cy = (float(h) if h else ph) / 2.0
        pts = [[p[0] - cx, p[1] - cy] for p in pts]
    return pts


def face_points(profile, a, b, allow_rotate=True):
    """轮廓拟合到**面内两维 a×b**（原点左下角）；默认自动判断是否需要转 90°。

    为什么需要转：轮廓的宽高来自图面（不保证长边在 x），而 3D 尺寸口的是
    [长, 宽, 厚]（长边在前）。差 90° 时不转，L 形会被拉成错误的朝向。
    代价函数 = 两轴相对误差之和，取小的那个；转置用真正的旋转（不是镜像），
    保证后续拉伸的法线方向正确。不可用 → []。

    ``allow_rotate=False`` ★ 2026-11-27：调用方**已显式指定**拉伸轴时，轮廓
    朝向就是语义本身（沙发扶手剖面必须「外侧高、内侧低」），此时按宽高比去
    试转 90° 会把剖面翻倒 —— 只做纯缩放，不旋转。
    """
    if not is_trustworthy(profile):
        return []
    pts = [[float(p[0]), float(p[1])] for p in profile["points"]]
    pw = float(profile.get("w") or 0.0)
    ph = float(profile.get("h") or 0.0)
    if pw <= 0 or ph <= 0 or a <= 0 or b <= 0:
        return []

    def _cost(w, h):
        return abs(w - a) / a + abs(h - b) / b

    if (not allow_rotate) or _cost(pw, ph) <= _cost(ph, pw):
        sw, sh, pp = pw, ph, pts
    else:
        # 绕原点 +90° 旋转再归零：(x,y) → (-y, x)
        r = [[-q[1], q[0]] for q in pts]
        x0 = min(q[0] for q in r)
        y0 = min(q[1] for q in r)
        pp = [[q[0] - x0, q[1] - y0] for q in r]
        sw, sh = ph, pw
    sx, sy = float(a) / sw, float(b) / sh
    return [[q[0] * sx, q[1] * sy] for q in pp]


def prism_of(size, profile, nd=3, axis=None):
    """3D 尺寸 [x,y,z] + 轮廓 → 拉伸参数（3D/STEP/GLB 共用的唯一口径）。

    厚度轴默认 = **最小维度**（板件的厚度天然是三维里最小的那一条）。

    ``axis`` ★ 2026-11-27：显式指定厚度轴 0/1/2。软包件不能靠「最小维度」猜：
    沙发扶手尺寸 [180, 850, 620]，最小是 180，但它的造型剖面在 **(X,Z)** 正视面、
    沿进深 Y 拉伸 —— 猜出来的轴会把外翻扶手拉成一块竖板。显式给轴时轮廓
    按给定面内的两维纯缩放（不旋转，见 ``face_points`` 的 ``allow_rotate``）。

    返回 ``{"points": 面内点集(原点左下), "t": 厚度, "axis": 厚度轴 0/1/2}``；
    轮廓不可用 / 尺寸非法 → None（调用方回退长方体，绝不因此丢件）。
    """
    if not is_trustworthy(profile):
        return None
    try:
        sz = [float(v) for v in (size or [])[:3]]
    except (TypeError, ValueError):
        return None
    if len(sz) < 3 or min(sz) <= 0:
        return None
    explicit = axis is not None
    if explicit:
        try:
            t_axis = int(axis)
        except (TypeError, ValueError):
            return None
        if t_axis not in (0, 1, 2):
            return None
    else:
        t_axis = min(range(3), key=lambda i: sz[i])
    faces = [i for i in range(3) if i != t_axis]
    pts = face_points(profile, sz[faces[0]], sz[faces[1]], allow_rotate=not explicit)
    if len(pts) < 3:
        return None
    return {"points": [[round(q[0], nd), round(q[1], nd)] for q in pts],
            "t": round(sz[t_axis], nd), "axis": int(t_axis)}


# --------------------------------------------------------------------------
# 从 BOM 行取面积（派生材料 / 计价共用的唯一入口）
# --------------------------------------------------------------------------
def _from_outline_mm(part):
    ol = part.get("outline_mm") or {}
    try:
        L, W = float(ol.get("L") or 0), float(ol.get("W") or 0)
    except (TypeError, ValueError):
        return None, None, None
    if L > 0 and W > 0:
        return L * W / 1e6, L, W
    return None, None, None


def area_of_part(part, profile_only=False):
    """BOM 行 → 单件用材面积。

    返回 ``{"area_m2", "source", "shape_kind", "fill_ratio", "bbox_area_m2", "w", "h"}``
    （取不到时 ``area_m2`` 为 None）。

    取数优先级（**轮廓 > 明确面积 > 矢量实测 > 包围盒 > 规格串**）：
      ① ``part["profile"]`` / ``part["outline"]["profile"]`` —— 真实轮廓（最准）
      ② ``part["outline_area_m2"]`` —— 上游已折算好的单件面积（行上显式给出）
      ③ ``part["geom"]["area"]`` —— 矢量解析实测轮廓面积（仅 source=vector 且不超 bbox）
      ④ ``part["outline_mm"]`` —— 图框量算包围盒（只代表占地，不代表用料）
      ⑤ 规格串板面两维 —— 最后兜底

    ``profile_only=True`` 只认 ①②③（**真轮廓口径**），④⑤ 由调用方按原逻辑处理 ——
    计价端用这个开关，避免「本来按规格算，被图框 bbox 顶掉」的口径漂移。
    """
    out = {"area_m2": None, "source": "", "shape_kind": "", "fill_ratio": None,
           "bbox_area_m2": None, "w": None, "h": None}
    prof = part.get("profile")
    if not isinstance(prof, dict):
        ol = part.get("outline")
        prof = (ol.get("profile") if isinstance(ol, dict) else None)
    if isinstance(prof, dict):
        a = profile_area_m2(prof)
        if a:
            out.update(area_m2=a, source="profile",
                       shape_kind=str(prof.get("shape_kind") or ""),
                       fill_ratio=prof.get("fill_ratio"),
                       bbox_area_m2=(float(prof.get("bbox_area_mm2") or 0) / 1e6 or None),
                       w=prof.get("w"), h=prof.get("h"))
            return out
    try:
        a = float(part.get("outline_area_m2") or 0)
    except (TypeError, ValueError):
        a = 0.0
    if a > 0:
        out.update(area_m2=a, source="explicit",
                   shape_kind=str(part.get("shape_kind") or ""))
        return out
    geom = part.get("geom") or {}
    if isinstance(geom, dict) and str(geom.get("source") or "") == "vector":
        try:
            ga = float(geom.get("area") or 0)
            gl = float(geom.get("length") or 0)
            gw = float(geom.get("width") or 0)
        except (TypeError, ValueError):
            ga = gl = gw = 0.0
        if ga > 0 and gl > 0 and gw > 0 and ga <= gl * gw * 1.001:
            out.update(area_m2=ga / 1e6, source="geom_contour",
                       bbox_area_m2=gl * gw / 1e6, w=gl, h=gw)
            return out
    if profile_only:
        return out
    a, L, W = _from_outline_mm(part)
    if a:
        out.update(area_m2=a, source="bbox", bbox_area_m2=a, w=L, h=W)
        return out
    try:
        from common.spec_geom import plate_area_m2
        a = plate_area_m2(part.get("spec"))
    except Exception:                                        # noqa: BLE001
        a = None
    if a:
        out.update(area_m2=float(a), source="spec", bbox_area_m2=float(a))
    return out
