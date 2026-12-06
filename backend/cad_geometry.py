# -*- coding: utf-8 -*-
"""几何预处理（辅助层过滤/网格/轮廓分组/标注绑定/视图聚类），仅 2D 几何。

★ 2026-10-20 单体拆分（阶段三）：本模块自 backend/cad_parser.py 按职责拆出，
  正文原样搬迁（含注释），行为零变更；cad_parser.py 现为门面，按名 re-export。
"""

import bisect
import math

from collections import OrderedDict

from shapely.geometry import LineString
from shapely.ops import polygonize
from shapely.ops import unary_union

from backend.cad_dxf import (
    _pg,
)

from backend.cad_text import (
    extract_titleblock,
)

from backend.cad_line_standards import (  # 2026-11-21：图线标准取数
    ROLE_AUX,
    ROLE_CENTER,
    ROLE_DIMENSION,
    ROLE_HIDDEN,
    ROLE_SECTION,
    ROLE_VISIBLE,
    STANDARD_RULES,
    STANDARD_SOURCE,
    attach_role,
    check_dimension_alignment,
    extract_hidden_spans,
    extract_visible_measurements,
    role_counts,
)

# ★ 2026-10-20 去重：_FRAMELESS_MAX_VIEWS / _FRAMELESS_MIN_ENTITIES 原在本模块
#   自带一份（与 UI 侧「人工保持同值」），现按项目既定设计「常量实体在 biz，
#   引擎按名导入」改为从 frontend/biz_frame_render 导入（单一事实来源）；
#   fallback_view_frames 及 cad_parser 门面的按名 re-export 均不受影响。
from frontend.biz_frame_render import (  # noqa: F401  （按名 re-export）
    _FRAMELESS_MAX_VIEWS,
    _FRAMELESS_MIN_ENTITIES,
)


# 硬过滤层：环境参照/构造/图框/文字，**不是产品几何**，整层剔除。
# ★ 2026-11-21 图线标准：标注/虚线/填充不再整层剔除 ——
#   它们按 line_role 单独取数（隐藏轮廓/剖面），不能当可见轮廓，
#   但也不能丢（丢了就没有隐藏结构证据）。
# ★ 2026-11-23 用户口径（取代上面的「中心线也留」）：**中心线不提取** ——
#   取数白名单只有「实线（含粗/细实线）」+「三视图内的虚线」；
#   中心/对称线（细点画线）在 _filter_aux 直接丢掉，不做 center_axes。
AUX_LAYER_KW = ("defpoints", "辅助", "构造", "aux", "title", "图框",
                "border", "文字", "text", "note", "墙体", "wall")

# 取数白名单（只这两个角色；ROLE_CENTER 不进任何取数，ROLE_SECTION 只做旁证）
LINE_EXTRACT_ROLES = ("visible_outline", "hidden_outline")

# ★ 2026-12-02（A12 实测，已回滚）：试过「1mm 以下碎线直接丢」——离线单测
#   `_group_contours` 看板件尺度环 895 个不变、耗时 93s→23.7s，但完整链路
#   掉了 6 个几何派生件（24→18 件、报价 ¥256.78→¥29.76、示意图 9 件→1 件）。
#   原因：弧形/异形板的轮廓本来就是由多段 <1mm 的短 LINE 拼出来的，一刀切把
#   整块板切碎了。**线长不能作为"碎线"的判据**，得看它是否参与闭合。
#   保留这条记录，别再重复踩。

# 兼容旧名：软辅助层现在只用于「没有 line_role 的旧 raw」兜底，
# 新链路在 cad_dxf 读图时已给每个图元打 line_role，不再靠图层名猜。
SOFT_AUX_KW = ("虚线", "填充", "hidden", "phantom", "中心线", "center",
               "标注", "dim", "尺寸", "剖面", "section", "hatch")


# ==========================================================================
# ② 几何预处理层：过滤 / 轮廓分组 / 2D 面积 / 标注绑定 / 块引用
# ==========================================================================
def _is_aux_layer(name):
    n = str(name or "").lower()
    return any(k in n for k in AUX_LAYER_KW)


def _is_soft_aux(name):
    """辅助语义层（虚线/填充/hidden/phantom）：闭合轮廓留、开放线剔。"""
    n = str(name or "").lower()
    return any(k in n for k in SOFT_AUX_KW)


def _paper_thin(e):
    """图纸空间（非 Model）的 THINLINE 细线：图框/装饰图案，不参与成环。

    ★ 2026-12-02（A12 实测）：Layout1 吃了 98,990 条线（占输入 84%），
      只析出 13 个板件尺度环（全是图框边），还留 76,705 条开放断链；
      而 Model 用 19,370 条线产出 882 个板件环（98.6%）。
      Model 自己的 THINLINE 是真件（882 里有 108 个），不能碰 ——
      所以只按「图纸空间 + THINLINE」这一组合剔，不按图线长度或层名单猜。
    """
    return (str(e.get("layout") or "Model") != "Model"
            and "THIN" in str(e.get("layer") or "").upper())


def _filter_aux(raw):
    """1) 过滤环境参照/构造线，并按图线标准给每个图元打 line_role。

    ★ 2026-11-21 图线标准（附件规范 一.4）：
      可见轮廓=实线、不可见=虚线、中心/对称=细点画线、尺寸与剖面=细实线。
    ★ 2026-11-23 用户口径（本层执行）：**中心线不提取**。
      取数白名单 = 实线（含粗/细实线）+ 虚线（虚线是否留到三视图内，由
      preprocess 按视图框再筛一道）。中心/对称线（细点画线）在这里直接丢，
      不进 lines/polylines/circles/arcs，也就不可能变成轮廓、轴线或尺寸证据。
      只硬过滤 defpoints/辅助/构造/图框/文字/墙体、中心线、零长度线与重复线。
    """
    keep_lines, dropped = [], []
    seen = set()
    for ln in raw["lines"]:
        attach_role(ln, "LINE")
        if _is_aux_layer(ln["layer"]) or ln.get("line_role") in (ROLE_AUX, ROLE_CENTER) \
                or ln["length"] <= 1e-9:
            dropped.append(ln)
            continue
        key = (round(ln["start"][0], 4), round(ln["start"][1], 4),
               round(ln["end"][0], 4), round(ln["end"][1], 4))
        if key in seen:                      # 完全重复的冗余线
            dropped.append(ln)
            continue
        seen.add(key)
        keep_lines.append(ln)
    keep_poly = []
    for p in raw["polylines"]:
        attach_role(p, "POLYLINE")
        lay = p["layer"]
        _closed = bool(p.get("closed")) and len(p.get("points") or []) >= 3
        # 硬辅助层里的闭合 polyline 也可能是真实部件（旧实测：门扇画在
        # 「++++非产品辅助线」层），所以只剔开放线；闭合线保留。
        if _is_aux_layer(lay) and not _closed:
            continue
        if p.get("line_role") in (ROLE_AUX, ROLE_CENTER):
            continue
        keep_poly.append(p)
    keep_circ = []
    for c in raw["circles"]:
        attach_role(c, "CIRCLE")
        if _is_aux_layer(c["layer"]) or c.get("line_role") in (ROLE_AUX, ROLE_CENTER):
            continue
        keep_circ.append(c)
    keep_arc = []
    for a in raw["arcs"]:
        attach_role(a, "ARC")
        if _is_aux_layer(a["layer"]) or a.get("line_role") in (ROLE_AUX, ROLE_CENTER):
            continue
        keep_arc.append(a)
    return {"lines": keep_lines, "polylines": keep_poly, "circles": keep_circ,
            "arcs": keep_arc, "texts": raw["texts"], "dims": raw["dims"],
            # 引线同 texts/dims：属于标注类图元，一律原样透传，不做辅助层过滤
            # （引线层几乎恒为 dim，一过滤就全没了，球标绑定直接失效）
            "leaders": list(raw.get("leaders") or []),
            "inserts": raw["inserts"], "layers": raw["layers"],
            "dropped": len(dropped)}


def _uniform_grid(items, cell, bbox_of, max_cells_per_item=20000):
    """均匀网格索引：返回 dict[(cx, cy)] -> [item 下标, ...]，cell 为格子边长。

    投放规则：item 按其 bbox **外扩 cell** 后覆盖到的每一格都投一份。
    由此得到一条好用的不变式 ——
        「查询点 P 落在某 item 的 bbox±cell 内」  ⇔  P 所在的那一格里有这个 item。
    查询因此从 O(全表) 降到 O(该格内的 item 数)，且返回的是**超集**
    （调用方仍要跑自己的精确判据，语义不会变）。

    ⚠ 与 2026-10-07 那次「格网分桶」的区别：那次是用来**替代** polygonize 切轮廓，
    在格网边界产生伪环，所以回退了；这次只是**查询加速器**，不参与任何几何计算，
    不可能改变结果，只会让结果算得更快。

    cell <= 0 或 items 为空 → 返回 None，调用方自行退化为全表扫描。
    某个 item 横跨格子数超过 max_cells_per_item → 整体返回 None（索引已无意义）。
    """
    if not items or not cell or cell <= 0:
        return None
    grid = {}
    for i, it in enumerate(items):
        try:
            x0, y0, x1, y1 = bbox_of(it)
        except Exception:                                     # noqa: BLE001
            continue
        if x1 < x0:
            x0, x1 = x1, x0
        if y1 < y0:
            y0, y1 = y1, y0
        cx0 = int(math.floor((x0 - cell) / cell))
        cx1 = int(math.floor((x1 + cell) / cell))
        cy0 = int(math.floor((y0 - cell) / cell))
        cy1 = int(math.floor((y1 + cell) / cell))
        if (cx1 - cx0 + 1) * (cy1 - cy0 + 1) > max_cells_per_item:
            return None
        for cx in range(cx0, cx1 + 1):
            for cy in range(cy0, cy1 + 1):
                grid.setdefault((cx, cy), []).append(i)
    return grid or None


def _grid_at(grid, cell, x, y):
    """取点 (x,y) 所在格子的 item 下标列表；grid 为 None 时返回空。"""
    if grid is None:
        return ()
    try:
        return grid.get((int(math.floor(x / cell)), int(math.floor(y / cell)))) or ()
    except Exception:                                         # noqa: BLE001
        return ()


def _grid_around(grid, cell, bbox, max_cells_per_item=20000):
    """bbox 外扩 cell 后覆盖到的所有格子里的 item 下标**集合**。

    用于「找可能与这块 bbox 发生关系的所有 item」—— 只要两个 item 外扩 cell 后的
    bbox 相交，它们必然共享至少一个格子，所以这里返回的是超集。
    """
    if grid is None:
        return ()
    try:
        x0, y0, x1, y1 = bbox
        if x1 < x0:
            x0, x1 = x1, x0
        if y1 < y0:
            y0, y1 = y1, y0
        cx0 = int(math.floor((x0 - cell) / cell))
        cx1 = int(math.floor((x1 + cell) / cell))
        cy0 = int(math.floor((y0 - cell) / cell))
        cy1 = int(math.floor((y1 + cell) / cell))
        if (cx1 - cx0 + 1) * (cy1 - cy0 + 1) > max_cells_per_item:
            return ()
        out = set()
        for cx in range(cx0, cx1 + 1):
            for cy in range(cy0, cy1 + 1):
                lst = grid.get((cx, cy))
                if lst:
                    out.update(lst)
        return out
    except Exception:                                         # noqa: BLE001
        return ()


# ★ 2026-11-23 轮廓缝合（端点吸附）：
#   图纸里同一块部件的轮廓常跨图层、跨图线角色绘制，接缝处可能有极小的端点偏差
#   （CAD 导出取整 / 弧离散的三角残差，实测 sin(π)=1.2e-16 会让弧端点与直线端点
#   差 1e-14 级，polygonize 就不认连通 → 整块异形轮廓丢失）。
#   实测 test001：1500×550 带 R60 圆角顶板，外轮廓本身完整，卡点就是弧端点的浮点残差。
#   ⚠ 容差必须收到「绘图精度级」：图纸上真实的 3mm 板缝与「两个并排部件的间隙」
#   几何上无法区分 —— 用 3mm 试过，会把间距 2.9mm 的两块独立板错误合并成一块
#   （实测 bbox 由 100 宽变成 101.45、面积 10000→10145）。宁可不缝，也不能造错板。
_GAP_SNAP_TOL = 0.05       # mm；只吞 CAD 取整/三角残差，不吞真实板缝
_GAP_SNAP_COS = 0.966      # cos(15°)，共线容差


def _unit_vec(a, b):
    """a→b 的单位向量；退化时返回零向量。"""
    dx, dy = float(b[0]) - float(a[0]), float(b[1]) - float(a[1])
    d = math.hypot(dx, dy)
    if d < 1e-12:
        return (0.0, 0.0)
    return (dx / d, dy / d)


def _snap_collinear_gaps(segs, tol=None, cos_min=None):
    """缝合「共线且间隙 ≤ tol」的线段端点，返回新线段列表（顺序不变）。

    仅改端点坐标（簇均值），不删段、不改中间离散点，因此对弧段形状无损。
    另外无条件合并「浮点级重合」（dist < 1e-9）的端点 —— 弧离散端点
    sin(π)=1.2e-16 这类残差，方向判据对它们无意义，但不合并 polygonize 就不通。
    没有任何可缝合对时原样返回入参（零开销路径）。
    """
    tol = float(_GAP_SNAP_TOL if tol is None else tol)
    cos_min = float(_GAP_SNAP_COS if cos_min is None else cos_min)
    n = len(segs)
    if n < 2 or tol <= 0:
        return segs
    ends = []       # 端点坐标
    owner = []      # 端点所属段索引
    inward = []     # 端点处的"段内"单位方向（用相邻离散点定，弧段不能用弦）
    for i, s in enumerate(segs):
        c = s.coords
        if len(c) < 2:
            p = (0.0, 0.0)
            ends.extend([p, p]); owner.extend([i, i]); inward.extend([p, p])
            continue
        p0, p1 = c[0], c[-1]
        d0 = _unit_vec(p0, c[1])
        d1 = _unit_vec(p1, c[-2])
        ends.append((float(p0[0]), float(p0[1]))); owner.append(i); inward.append(d0)
        ends.append((float(p1[0]), float(p1[1]))); owner.append(i); inward.append(d1)
    m = len(ends)
    if m < 4:
        return segs
    buckets = {}
    for k, (x, y) in enumerate(ends):
        buckets.setdefault((int(math.floor(x / tol)), int(math.floor(y / tol))), []).append(k)
    parent = list(range(m))

    def _find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    merged = False
    for k in range(m):
        x, y = ends[k]
        bx, by = int(math.floor(x / tol)), int(math.floor(y / tol))
        dk = inward[k]
        ok = owner[k]
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in buckets.get((bx + dx, by + dy), ()):
                    if j <= k or owner[j] == ok:
                        continue
                    ex, ey = ends[j]
                    dist = math.hypot(ex - x, ey - y)
                    if dist > tol:
                        continue
                    if dist < 1e-9:
                        # ★ 端点已重合但浮点不等（弧离散端点 sin(π)=1.2e-16 这类残差）：
                        #   polygonize 会认为没连通，必须无条件并到同一坐标。不做共线判据
                        #   （此处方向向量对 1e-14 级位移无意义）。
                        rk, rj = _find(k), _find(j)
                        if rk != rj:
                            parent[rj] = rk
                            merged = True
                        continue
                    ux, uy = (ex - x) / dist, (ey - y) / dist
                    dj = inward[j]
                    # ① k→j 与 k 的内向相反 ② j→k 与 j 的内向相反 ③ 两段方向共线反向
                    if dk[0] * ux + dk[1] * uy > -cos_min:
                        continue
                    if -dj[0] * ux - dj[1] * uy > -cos_min:
                        continue
                    if dk[0] * dj[0] + dk[1] * dj[1] > -cos_min:
                        continue
                    rk, rj = _find(k), _find(j)
                    if rk != rj:
                        parent[rj] = rk
                        merged = True
    if not merged:
        return segs
    acc = {}
    for k in range(m):
        r = _find(k)
        a = acc.get(r)
        if a is None:
            acc[r] = [ends[k][0], ends[k][1], 1]
        else:
            a[0] += ends[k][0]; a[1] += ends[k][1]; a[2] += 1
    snapped = {r: (a[0] / a[2], a[1] / a[2]) for r, a in acc.items()}
    new_ends = [snapped[_find(k)] for k in range(m)]
    out = []
    pos = 0
    for s in segs:
        c = s.coords
        if len(c) < 2:
            out.append(s)
            pos += 2
            continue
        p0 = new_ends[pos]; p1 = new_ends[pos + 1]
        pos += 2
        if (p0[0], p0[1]) == (float(c[0][0]), float(c[0][1])) and \
           (p1[0], p1[1]) == (float(c[-1][0]), float(c[-1][1])):
            out.append(s)                      # 端点未变，复用原对象
            continue
        out.append(LineString([p0] + [tuple(p) for p in c[1:-1]] + [p1]))
    return out


def _group_contours(f, tol=1e-6, roles=None):
    """2)+3) 按坐标/距离/相交关系把零散线条归为同一轮廓，并算出封闭轮廓/面积。
    用 shapely polygonize 从线段集合中析出封闭环；未成环的剩余线段作为开放轮廓。

    ★ 2026-11-21 图线标准：默认只拿可见实线（ROLE_VISIBLE）成轮廓；
      虚线/中心线/尺寸/剖面由调用方用 roles 参数单独取数，不混进外轮廓。
    """
    from backend.cad_line_standards import ROLE_VISIBLE
    roles = tuple(roles or (ROLE_VISIBLE,))
    segs = []
    seg_layers = []          # ★ 与 segs 一一对应：来源图元的图层（轮廓溯源用）
    seg_roles = []           # ★ 与 segs 一一对应：来源图元的 line_role（图线标准）
    seg_types = []           # ★ 与 segs 一一对应：来源图元类型 line/polyline/circle/arc
    seg_layouts = []         # ★ 与 segs 一一对应：来源图元所在布局（Model / Layout1）
    # ★ 2026-11-23（R60 圆弧还原）：弧/圆的离散点集与半径，与 segs 一一对应。
    #   弧段常不与直线闭合成环（open chain），旧实现只留 bbox → 弧形状永久丢失，
    #   3D 只能建纯矩形。这里保留点集，供下游把圆弧切口转成轮廓（图层"异形板件-轮廓"）。
    seg_geom = []
    for ln in f["lines"]:
        attach_role(ln, "LINE")
        if ln.get("line_role") not in roles or _paper_thin(ln):
            continue
        segs.append(LineString([tuple(ln["start"]), tuple(ln["end"])]))
        seg_layers.append(str(ln.get("layer") or ""))
        seg_roles.append(str(ln.get("line_role") or ROLE_VISIBLE))
        seg_types.append("line")
        seg_layouts.append(str(ln.get("layout") or "Model"))
        seg_geom.append(None)
    for p in f["polylines"]:
        attach_role(p, "POLYLINE")
        if p.get("line_role") not in roles or _paper_thin(p):
            continue
        pts = [tuple(x) for x in p["points"]]
        # 闭合多段线需首尾相连成环，polygonize 才能析出封闭轮廓
        if p.get("closed") and len(pts) >= 3:
            pts = pts + [pts[0]]
        if len(pts) >= 2:
            segs.append(LineString(pts))
            seg_layers.append(str(p.get("layer") or ""))
            seg_roles.append(str(p.get("line_role") or ROLE_VISIBLE))
            seg_types.append("polyline")
            seg_layouts.append(str(p.get("layout") or "Model"))
            seg_geom.append(None)
    for c in f["circles"]:
        attach_role(c, "CIRCLE")
        if c.get("line_role") not in roles:
            continue
        # 圆离散成闭合环，参与轮廓析出
        cx, cy, r = c["center"][0], c["center"][1], c["radius"]
        ring = [(cx + r * math.cos(2 * math.pi * i / 32), cy + r * math.sin(2 * math.pi * i / 32))
                for i in range(32)]
        ring.append(ring[0])
        segs.append(LineString(ring))
        seg_layers.append(str(c.get("layer") or ""))
        seg_roles.append(str(c.get("line_role") or ROLE_VISIBLE))
        seg_types.append("circle")
        seg_layouts.append(str(c.get("layout") or "Model"))
        seg_geom.append({"kind": "circle", "center": [float(cx), float(cy)],
                         "radius": float(r), "points": ring})
    for a in f["arcs"]:
        attach_role(a, "ARC")
        if a.get("line_role") not in roles:
            continue
        cx, cy, r = a["center"][0], a["center"][1], a["radius"]
        a0, a1 = math.radians(a["start_angle"]), math.radians(a["end_angle"])
        pts = [(cx + r * math.cos(a0 + (a1 - a0) * i / 24), cy + r * math.sin(a0 + (a1 - a0) * i / 24))
               for i in range(25)]
        if len(pts) >= 2:
            segs.append(LineString(pts))
            seg_layers.append(str(a.get("layer") or ""))
            seg_roles.append(str(a.get("line_role") or ROLE_VISIBLE))
            seg_types.append("arc")
            seg_layouts.append(str(a.get("layout") or "Model"))
            seg_geom.append({"kind": "arc", "center": [float(cx), float(cy)],
                             "radius": float(r), "points": pts,
                             "start_angle": float(a.get("start_angle") or 0),
                             "end_angle": float(a.get("end_angle") or 0)})
    if not segs:
        return [], []
    # 全图一次性 unary_union + polygonize。
    # 关键修复：used.buffer() 只算一次（之前在循环里每条线段都重算 → 2100 条 = 2100 次巨型运算，
    # 整张装配图卡死 5 分钟；修后 4000+ 线段 1.9s 跑完）。
    # 曾试过「格网分桶」提速，但会把真轮廓切碎、在格网边界产生伪环，故回退分桶（详见模块顶部说明）。
    # 2026-10-12 再进一步：unary_union(exteriors) + buffer(1e-9) 那两步整段删除
    # （慢且判据错，见下方「未参与成环的线段」注释），改 STRtree + intersects。
    # ★ 2026-11-23：成环前先吸附端点（浮点级重合 + 共线微小偏差），否则带圆弧的
    #   异形板轮廓因弧端点残差整块丢失（详见 _snap_collinear_gaps 处说明）。
    #   只改端点坐标，seg_geom / seg_layers / seg_types 索引不受影响。
    segs = _snap_collinear_gaps(segs)
    # ★ 2026-11-30（SJ酒店1 实测）：必须按布局分别成环。旧版把 Model 与 Layout1
    #   的线段一起 unary_union/polygonize，轮廓自身丢了 layout，标题栏框（Layout1）
    #   被下游当成 Model 坐标去出图 → 矢量裁图全空、逐帧 VLM 全失败。
    #   分布局成环同时避免两个坐标空间在 0 点附近互相粘环。
    _polys = []
    for _lay in sorted(set(seg_layouts)):
        _segs_l = [s for _si, s in enumerate(segs) if seg_layouts[_si] == _lay]
        if _segs_l:
            _polys.extend((_lay, p) for p in polygonize(unary_union(_segs_l)))
    # ★ 2026-11-23：弧段索引 —— 判断「闭合环边界里有没有圆弧」。
    #   有弧 → 即使填充率≈1 也要挂 profile（实测 R60 圆角顶板 1500×550 fill=0.9981），
    #   否则 3D 只能按 bbox 建方盒，圆弧整块丢失。
    _arc_segs = [s for _i, s in enumerate(segs) if seg_types[_i] in ("arc", "circle")]
    _arc_tree = None
    if _arc_segs:
        try:
            from shapely import STRtree as _STRtreeArc
            _arc_tree = _STRtreeArc(_arc_segs)
        except Exception:                                    # noqa: BLE001
            _arc_tree = None
    closed, open_chains = [], []
    _ring_ext = []
    for _lay, p in _polys:
        _area = float(p.area)
        if p.is_empty or _area <= tol:
            continue
        _bounds = p.bounds
        x0, y0, x1, y1 = _bounds
        # ★ 2026-11-20（性能）：centroid 是 GEOS 计算属性，旧代码每个多边形取两次
        #   （p.centroid.x / p.centroid.y），10 万级闭合环光这一步就十几秒；
        #   这里一次取点、area/length/bounds 也只取一次，口径不变。
        _cen = p.centroid
        rec = {"kind": "closed", "area": _area, "perimeter": float(p.length),
               "bbox": [x0, y0, x1, y1],
               "width": float(x1 - x0), "height": float(y1 - y0),
               # 本次成环用的图线角色（visible/hidden/section）；供下游区分外轮廓/隐藏结构
               "line_role": (seg_roles[0] if seg_roles else ROLE_VISIBLE),
               "source_type": (seg_types[0] if seg_types else ""),
               "layout": _lay,
               "centroid": [float(_cen.x), float(_cen.y)]}
        # exterior/interiors 也是 GEOS 属性，循环内只取一次：
        #   旧实现 p.interiors 在判断和取 holes 时各取一次，10 万级轮廓多付一倍桥接。
        _exterior = p.exterior
        _ring_ext.append(_exterior)
        # 环边界是否含弧（见上 _arc_tree 处说明）；供 profile 判据 + 下游留痕
        _has_arc = False
        if _arc_tree is not None:
            try:
                for _ai in _arc_tree.query(_exterior):
                    if _arc_segs[_ai].intersects(_exterior):
                        _has_arc = True
                        break
            except Exception:                                # noqa: BLE001
                _has_arc = False
        rec["has_arc"] = _has_arc
        _interiors = p.interiors
        # ★ 2026-10-30（异形件）：保留真实轮廓顶点。此前这里只留包围盒 ——
        #   对报价是根上的信息丢失：L 形/U 形/弧形板按包围盒算面积（实测 L 形门板
        #   包围盒 0.2138 m² vs 真实 0.1791 m²，虚高 19%），3D 也只能建个大方块。
        #   只给**异形**（填充率 < 97%，或带内环/孔）挂点集：矩形可由 bbox 无损还原，
        #   挂了纯占内存。
        # ★ 2026-10-31：内环（孔/槽/内窗）一并交给轮廓层登记。polygonize 会把孔吃进
        #   p.interiors，此前这一步把 interiors 整个扔掉 —— 外环是矩形的口字框因此
        #   看起来是方板，按整板算料（实测一块内窗占板面 84%）。面积口径不变（仍按
        #   外环，口径②），孔只登记、不扣料。
        try:
            # ★ 2026-11-20（性能）：旧实现给**每一个**闭合环都 from_points +
            #   is_irregular，10 万级轮廓光这一步就 ~20s。is_irregular 的判据只看
            #   「有内环」或「填充率 < RECT_FILL」，先用 area/bbox 做廉价预筛，
            #   矩形（绝大多数板件/图框）直接跳过 profile 构建，结果与旧口径一致。
            from common.part_profile import (MIN_TRUST_FILL, RECT_FILL,
                                             from_points, is_irregular)
            _bw = max(float(x1 - x0), 1e-9)
            _bh = max(float(y1 - y0), 1e-9)
            _fill = _area / (_bw * _bh)
            if bool(_interiors) or (MIN_TRUST_FILL <= _fill < RECT_FILL) or _has_arc:
                _pf = from_points(list(_exterior.coords), source="dxf_contour",
                                  holes=[list(h.coords) for h in _interiors],
                                  has_arc=_has_arc)
                if _pf and is_irregular(_pf):
                    rec["profile"] = _pf
        except Exception:                                    # noqa: BLE001
            pass                                                 # 轮廓增强失败不影响解析
        closed.append(rec)
    # ★ 2026-11-20（用户口径「按图层过滤轮廓」）：polygonize 会把不同图层的线段拼成
    #   同一个环，图层信息在成环时就丢了 —— 下游所有轮廓都是 layer=''（实测 test.dwg
    #   100870 条闭合轮廓全部无图层），没法按「标注/文字/图框层」剔假轮廓。
    #   这里沿环边界采样几个点，回查「最近的来源线段」的图层，取众数为轮廓图层。
    #   只对**板件尺度**的环做（≥20mm 且面积 ≥400mm²），10 万级细碎环不做，控制开销。
    if closed and segs:
        try:
            from shapely import STRtree as _STRtree
            from shapely.geometry import Point as _QPoint
            from shapely.geometry import box as _qbox
            _seg_tree = _STRtree(segs)
            # ★ 2026-11-28（OCS 派生缓存）：旧版每个采样点都新建 0.6 的方形 buffer，
            #   再 intersects 一轮；2.1s 里大半是 box 对象和 GEOS 谓词。STRtree 本身
            #   已建好空间索引，采样点直接用 dwithin 查询即可，语义更准（真实距离），
            #   也少一次几何构造。Shapely 2.1 支持 predicate+distance，旧版回退方形。
            _use_dwithin = True
            if closed and _ring_ext:
                try:
                    _probe = list(_ring_ext[0].coords)[:1]
                    if _probe:
                        _seg_tree.query(_QPoint(_probe[0]), predicate="dwithin", distance=0.6)
                except Exception:
                    _use_dwithin = False
            _votes = {}
            for _ci, _rec in enumerate(closed):
                _bb = _rec["bbox"]
                _w, _h = _bb[2] - _bb[0], _bb[3] - _bb[1]
                if max(_w, _h) < 20.0 or _w * _h < 400.0 or max(_w, _h) > 8000.0:
                    continue
                _ring = _ring_ext[_ci]
                _coords = list(_ring.coords)
                if len(_coords) < 4:
                    continue
                _step = max(1, len(_coords) // 6)
                _samples = _coords[::_step][:6]
                _lay = {}
                _rl = {}
                _ty = {}
                for (_sx, _sy) in _samples:
                    if _use_dwithin:
                        _hit_ids = _seg_tree.query(_QPoint(_sx, _sy),
                                                   predicate="dwithin", distance=0.6)
                    else:
                        _hit_ids = _seg_tree.query(_qbox(_sx - 0.6, _sy - 0.6,
                                                         _sx + 0.6, _sy + 0.6))
                    for _si in _hit_ids:
                        _lay[seg_layers[_si]] = _lay.get(seg_layers[_si], 0) + 1
                        _rl[seg_roles[_si]] = _rl.get(seg_roles[_si], 0) + 1
                        _ty[seg_types[_si]] = _ty.get(seg_types[_si], 0) + 1
                if _lay:
                    _rec["layer"] = max(_lay.items(), key=lambda kv: kv[1])[0]
                    _votes[_rec["layer"]] = _votes.get(_rec["layer"], 0) + 1
                if _rl:
                    _rec["line_role"] = max(_rl.items(), key=lambda kv: kv[1])[0]
                if _ty:
                    _rec["source_type"] = max(_ty.items(), key=lambda kv: kv[1])[0]
            # 标注/文字/图框层形成的闭合线不是部件轮廓（尺寸线、序号圈、图框边）。
            # 只剔「明确是标注类」的层；辅助/虚线层闭合线按既有口径保留（可能是真部件）。
            _ANNOT_LAYERS = ("dim", "标注", "尺寸", "text", "文字", "note", "说明",
                             "title", "图框", "border")
            _keep, _drop = [], 0
            for _rec in closed:
                _ly = str(_rec.get("layer") or "").lower()
                if _ly and _ly not in ("0", "byblock") and any(k in _ly for k in _ANNOT_LAYERS):
                    _drop += 1
                    continue
                _keep.append(_rec)
            closed = _keep
            if _drop:
                try:
                    f.setdefault("layer_dropped", 0)
                    f["layer_dropped"] = int(f.get("layer_dropped") or 0) + _drop
                except Exception:                             # noqa: BLE001
                    pass
        except Exception:                                     # noqa: BLE001
            pass                                              # 溯源失败不影响轮廓本身

    # 未参与成环的线段 → 开放轮廓
    # ★ 2026-10-12 修复（既提速又纠错，实测 A项目图纸）：
    #   旧判据：`unary_union(所有环).buffer(1e-9)` 后逐条 `s.within(used_buf)`。
    #   ① 慢 —— 对几千个环求并集再 buffer，实测 5.9~11.6s，占 _group_contours 的 3/4；
    #   ② 错 —— `within` 要求 A 的内点落在 B 的**内部**，而 buffer(1e-9) 出来的细条
    #      几乎只有边界没有面积，贴边线段恒判 False。于是 6180 条线段里只认出 3 条
    #      「已成环」，5051 条本该属于闭合环的线段被当成开放轮廓
    #      （开放轮廓 1126 → 6177，虚胖 5.5 倍），下游 _bind_annotations 再拿这批
    #      假轮廓去绑标注 —— 又慢又把规格绑错。
    #   新判据：STRtree 索引环 + `intersects`（贴边即命中，这才是「线段被环用掉了」的本义）。
    #   实测 0.46s / 命中 5054 条，比旧法快 25 倍且口径正确。
    _ring_tree = None
    if _ring_ext:
        try:
            from shapely import STRtree as _STRtree
            _ring_tree = _STRtree(_ring_ext)
        except Exception:                                     # noqa: BLE001
            _ring_tree = None
    for _si, s in enumerate(segs):
        _used = False
        if _ring_tree is not None:
            try:
                for _i in _ring_tree.query(s):
                    if _ring_ext[_i].intersects(s):
                        _used = True
                        break
            except Exception:                                 # noqa: BLE001
                _used = False
        if not _used:
            _s_bounds = s.bounds
            _s_cen = s.centroid
            _och = {"kind": "open", "length": float(s.length),
                    "bbox": list(_s_bounds),
                    "centroid": [float(_s_cen.x), float(_s_cen.y)],
                    # ★ 2026-11-23（R60 圆弧还原）：弧/圆的来源、图层与离散点集。
                    #   这是圆弧切口的唯一几何证据 —— 旧实现只留 bbox 导致 3D 建纯矩形。
                    "source_type": seg_types[_si],
                    "layer": seg_layers[_si],
                    "layout": seg_layouts[_si]}
            _g = seg_geom[_si] if _si < len(seg_geom) else None
            if _g:
                _och["arc_geom"] = _g       # {kind,center,radius,points[,angles]}
                _och["radius"] = _g.get("radius")
            open_chains.append(_och)
    return closed, open_chains


def _attach_hatch_patterns(contours, hatches):
    """图案填充按质心归到**最小**包含轮廓，pattern 名记进 contour["hatch_patterns"]。

    为什么要取最小：填充条在图上总是嵌在「板件轮廓 ⊂ 视图框 ⊂ 图框」的层级里，
    只有最小包含者才是这块料本身；取最大会把整张图框当成宿主（实测 A12 有
    25613×23011 的图框轮廓，会把 101 个图案全吞掉）。

    返回值 = 实际挂上的图案条数（同一轮廓同一图案只记一次）。
    """
    if not contours or not hatches:
        return 0
    try:
        from shapely import STRtree as _STRtree
        from shapely.geometry import box as _qbox
        _tree = _STRtree([_qbox(*c["bbox"]) for c in contours])
    except Exception:                                        # noqa: BLE001
        return 0
    n = 0
    for h in hatches:
        _b = h.get("bbox")
        if not _b:
            continue
        _pat = str(h.get("pattern") or "").strip()
        if not _pat:
            continue
        cx, cy = (_b[0] + _b[2]) / 2.0, (_b[1] + _b[3]) / 2.0
        best, best_a = None, 0.0
        for _i in _tree.query(_qbox(cx, cy, cx, cy)):
            _cb = contours[int(_i)]["bbox"]
            if not (_cb[0] <= cx <= _cb[2] and _cb[1] <= cy <= _cb[3]):
                continue
            _a = (_cb[2] - _cb[0]) * (_cb[3] - _cb[1])
            if best is None or _a < best_a:
                best, best_a = int(_i), _a
        if best is None:
            continue
        _pats = contours[best].setdefault("hatch_patterns", [])
        if _pat not in _pats:
            _pats.append(_pat)
            n += 1
    return n


def _bind_annotations(contours, texts, dims, radius=None):
    """4) 尺寸标注/文字 与对应几何轮廓做空间绑定（最近优先，bbox 命中优先）。"""
    if not contours:
        return
    # 2026-10-10 修：x / y 必须**分别**求跨度，取较大者（量纲混算会让 R 严重偏小）。
    allx, ally = [], []
    for c in contours:
        allx.extend([c["bbox"][0], c["bbox"][2]])
        ally.extend([c["bbox"][1], c["bbox"][3]])
    span = max((max(allx) - min(allx)) if allx else 0,
               (max(ally) - min(ally)) if ally else 0)
    # 搜索半径取整体跨度的 5%（原 15% 太大，密集视图下会把甲部件的标注绑到乙部件上）
    # ★ 2026-11-14 修（YD108B 实测 31% 段停滞 10 分钟以上）：一张 DXF 里并排拼了多张
    #   图纸时，span 是「整幅拼版」而不是单件尺度 —— 实测 span=483524mm(483m) →
    #   R=24176mm(24m)，STRtree 每查一个文字返回 3508 个候选轮廓，`_near_r`(72m)
    #   更是几乎命中全表 24249 条，5388 条标注 × 全表掩码 = 十亿级 numpy 元素运算。
    #   容差的语义是「标注离部件边缘多远算命中」，应按**部件自身尺度**定；改为
    #   min(整幅 5%, P90(轮廓最长边) × 1.5)：单图/拼版一致，密集区不再跨界误绑。
    _base_r = span * 0.05
    try:
        _scales = sorted(max(c["bbox"][2] - c["bbox"][0], c["bbox"][3] - c["bbox"][1])
                         for c in contours)
        _p90 = _scales[int(len(_scales) * 0.9)] if _scales else 0.0
    except Exception:                                         # noqa: BLE001
        _p90 = 0.0
    if _p90 > 0:
        _base_r = min(_base_r, _p90 * 1.5)
    R = radius if radius is not None else max(_base_r, 1e-6)
    for c in contours:
        c["texts"], c["dims"] = [], []
        c["dim_values"] = []          # 绑定到该轮廓的真实尺寸数值（mm）
    # 语义匹配兜底用的 dim 值集合（升序，配合 bisect 取 ±25 区间）
    _dim_vals = sorted({round(float(dm.get("value")), 1)
                        for dm in (dims or []) if dm.get("value") is not None})

    # ★ 2026-11-13 性能重构（候选枚举）：旧实现把轮廓按 Q 均匀网格投格后，查询只取
    #   「点所在那**一整格**」—— Q=0.15×span 意味着单格约占全图的 2%，24000 个轮廓
    #   时每点候选上万条，`for ci in _cand` 变成 1 亿+ 次纯 Python bbox 比较（实测 200s+）。
    #   改为 shapely STRtree（C 层 R 树）：用「查询框与轮廓 bbox 相交」返回**超集**，
    #   下面的精确判据（bbox±R 命中 / 质心距离 / 尺度校验）一条没改，结果完全一致。
    _tree = None
    try:
        from shapely import STRtree as _STRtree
        from shapely.geometry import box as _qbox
        _tree = _STRtree([_qbox(*c["bbox"]) for c in contours])
    except Exception:                                         # noqa: BLE001
        _tree = None

    def _cands(px, py, r):
        """点 (px,py) 周围半径 r 的候选下标（bbox 相交即入选，超集）。"""
        if _tree is None:
            return range(len(contours))
        try:
            return _tree.query(_qbox(px - r, py - r, px + r, py + r))
        except Exception:                                     # noqa: BLE001
            return range(len(contours))

    # ★ 2026-11-13：轮廓属性预计算成 numpy 数组 —— 候选判定（bbox 含点 / 质心距离 /
    #   尺度校验）全部向量化。24000 轮廓 × 26067 文字的纯 Python 比较是「预处理」
    #   单段 200s+ 的剩余主因；掩码算法逐条判据与旧代码完全一致。
    try:
        import numpy as _np
        _X0 = _np.asarray([c["bbox"][0] for c in contours], dtype=float)
        _X1 = _np.asarray([c["bbox"][2] for c in contours], dtype=float)
        _Y0 = _np.asarray([c["bbox"][1] for c in contours], dtype=float)
        _Y1 = _np.asarray([c["bbox"][3] for c in contours], dtype=float)
        _CX = _np.asarray([c["centroid"][0] for c in contours], dtype=float)
        _CY = _np.asarray([c["centroid"][1] for c in contours], dtype=float)
        _OUT = _np.asarray([bool(c.get("is_outline")) for c in contours], dtype=bool)
        _CMAX = _np.maximum(_np.abs(_X1 - _X0), _np.abs(_Y1 - _Y0))
    except Exception:                                         # noqa: BLE001
        _np = None

    # 文字绑定：文字点落在轮廓 bbox±R 内 → 归该轮廓（取质心最近者）
    for t in texts or []:
        p = t.get("pos")
        if not p:
            continue
        px, py = p[0], p[1]
        if _np is not None:
            ci = _np.sort(_np.asarray(_cands(px, py, R), dtype=int))
            if ci.size == 0:
                continue
            m = ((~_OUT[ci]) & (px >= _X0[ci] - R) & (px <= _X1[ci] + R)
                 & (py >= _Y0[ci] - R) & (py <= _Y1[ci] + R))
            j = ci[m]
            if j.size == 0:
                continue
            d = _np.hypot(_CX[j] - px, _CY[j] - py)
            contours[int(j[int(_np.argmin(d))])]["texts"].append(t.get("text"))
            continue
        best, bestd = None, None
        for ci in _cands(px, py, R):
            c = contours[ci]
            if c.get("is_outline"):
                continue          # 整图外框不接标注（否则标题栏 QTY/材质会污染部件）
            x0, y0, x1, y1 = c["bbox"]
            if x0 - R <= px <= x1 + R and y0 - R <= py <= y1 + R:
                d = math.hypot(px - c["centroid"][0], py - c["centroid"][1])
                if bestd is None or d < bestd:
                    best, bestd = c, d
        if best is not None:
            best["texts"].append(t.get("text"))
    # 尺寸标注绑定：以标注自身两个测量端点（defpoint2 / defpoint3）落在谁身上为准
    #   （AutoCAD 自动标注 text 恒空，真值在 actual_measurement / value 里）。
    #   ★ 2026-11-14：旧式 max(R*3, span*0.15) 与「span*0.05 → R*3」恒等（0.15=3×0.05），
    #     故写成 R*3 与原口径等价，且跟随上面的部件尺度自适应，不再被拼版跨度放大。
    _near_r = max(R * 3, 1e-6)                 # 质心兜底半径（与旧口径等价）
    for dm in dims or []:
        p = dm.get("pos")
        p1, p2 = (dm.get("defpoint2") or dm.get("defpoint")), dm.get("defpoint3")
        val = dm.get("value")
        label = str(dm.get("text") or "").strip()
        if val is None and not label:
            continue
        payload = label if label else ("%g" % val)
        best, best_score = None, None
        _pts = [pt for pt in (p, p1, p2) if pt]

        # ① 端点命中（半径 R）：命中分 = -hit*1e6，恒优于任何距离分
        _hit_cands = set()
        for _pt in _pts:
            _hit_cands.update(_cands(_pt[0], _pt[1], R))
        if _np is not None and _hit_cands:
            ci = _np.asarray(sorted(_hit_cands), dtype=int)
            m = (~_OUT[ci]) & (_CMAX[ci] > 0)
            hit = _np.zeros(ci.size, dtype=int)
            for _pt in (p1, p2):
                if _pt:
                    hit += ((_pt[0] >= _X0[ci] - R) & (_pt[0] <= _X1[ci] + R)
                            & (_pt[1] >= _Y0[ci] - R) & (_pt[1] <= _Y1[ci] + R)).astype(int)
            m &= hit > 0
            if val is not None and val > 0:      # 尺度校验：标注值 > 轮廓尺度 3 倍 → 误绑
                m &= ~(val > _CMAX[ci] * 3)
            if m.any():
                _c, _h = ci[m], hit[m]
                _k = int(_np.argmax(_h))          # 命中数最多者；并列取候选序最前（同旧码）
                best = contours[int(_c[_k])]
                best_score = -int(_h[_k]) * 1e6
        else:
            for ci in sorted(_hit_cands):
                c = contours[ci]
                if c.get("is_outline"):
                    continue          # 整图外框不是可标注的部件
                x0, y0, x1, y1 = c["bbox"]
                _cmax = max(x1 - x0, y1 - y0)
                if _cmax <= 0:        # 退化轮廓（点/碎线）不参与绑定
                    continue
                hit = 0
                for pt in (p1, p2):
                    if pt and x0 - R <= pt[0] <= x1 + R and y0 - R <= pt[1] <= y1 + R:
                        hit += 1
                if not hit:
                    continue
                if val is not None and val > 0 and val > _cmax * 3:
                    continue          # 尺度校验：标注值远大于轮廓自身尺度 → 误绑
                score = -hit * 1e6
                if hit == 2 and best_score is not None and best_score > -2e6:
                    score -= 1
                if best_score is None or score < best_score:
                    best, best_score = c, score

        # ② 一个命中都没有 → 质心距离兜底（半径 _near_r，取最近 + 同一尺度校验）
        if best is None and p is not None:
            _near_cands = set()
            for _pt in _pts:
                _near_cands.update(_cands(_pt[0], _pt[1], _near_r))
            if _np is not None and _near_cands:
                ci = _np.asarray(sorted(_near_cands), dtype=int)
                m = (~_OUT[ci]) & (_CMAX[ci] > 0)
                d = _np.hypot(_CX[ci] - p[0], _CY[ci] - p[1])
                m &= d <= _near_r
                if val is not None and val > 0:
                    m &= ~(val > _CMAX[ci] * 3)
                if m.any():
                    _k = int(_np.argmin(_np.where(m, d, _np.inf)))
                    best = contours[int(ci[_k])]
                    best_score = float(d[_k])
            else:
                for ci in sorted(_near_cands):
                    c = contours[ci]
                    if c.get("is_outline"):
                        continue
                    x0, y0, x1, y1 = c["bbox"]
                    if max(x1 - x0, y1 - y0) <= 0:   # 与①同一口径：退化轮廓不参与
                        continue
                    score = math.hypot(p[0] - c["centroid"][0], p[1] - c["centroid"][1])
                    if score > _near_r:
                        continue
                    if val is not None and val > 0:
                        _cmax = max(x1 - x0, y1 - y0)
                        if _cmax > 0 and val > _cmax * 3:
                            continue
                    if best_score is None or score < best_score:
                        best, best_score = c, score
        if best is not None:
            best["dims"].append(payload)
            best.setdefault("dim_values", []).append(val)
    # 几何语义匹配兜底（空间匹配全失效时启用）：bbox 边长 ≈ 标注值（±25mm）。
    #   ★ 2026-11-13：三层循环（轮廓 × 2 边 × 全部标注值）改 bisect 取区间，
    #     判据 |dv - side| <= 25 一字未变，2.4 万轮廓时由几十秒降到毫秒级。
    #   ★ 2026-11-14 修（YD108B 实测）：原实现把区间内**所有**标注值都挂到轮廓上，
    #     该图标注值密集（5388 条去重后仍上千），实测每轮廓平均挂 169 个近似值、
    #     全图 410 万条 —— 既让 measured_sizes_mm 变成一池近似数（下游/AI 无从判定
    #     哪个是这件部件的实测尺寸），又使后续 type_hint 拼接近 410 万个数字。
    #     改为「每条边只取区间内最接近的一个值」：±25mm 容错判据不变，结果从
    #     「一池候选」收敛为「该边最可信的一个标注值」，每轮廓最多 2 条。
    if _dim_vals:
        for c in contours:
            if c.get("kind") != "closed":
                continue
            x0, y0, x1, y1 = c["bbox"]
            w, h = abs(x1 - x0), abs(y1 - y0)
            if w < 10 or h < 10:          # 退化轮廓跳过
                continue
            bound_set = set(c.get("dim_values") or [])
            matched = set()
            for side in (w, h):
                side_r = round(side, 1)
                i0 = bisect.bisect_left(_dim_vals, side_r - 25)
                i1 = bisect.bisect_right(_dim_vals, side_r + 25)
                if i1 > i0:
                    seg = _dim_vals[i0:i1]
                    matched.add(min(seg, key=lambda dv, _s=side_r: abs(dv - _s)))
            for mv in sorted(matched):
                if mv not in bound_set:
                    c.setdefault("dim_values", []).append(mv)
                    c.setdefault("dims", []).append("%g" % mv)


# ★ 2026-11-27 架构级：preprocess 产物跨阶段复用（体检 → 解析）。
#   病根（不是张数、不是算法）：体检（detect_frames_full 的标题栏补框）与解析
#   （cad_parser ②）各调一次 preprocess，同一份图纸把全图几何预处理做两遍。
#   实测 BTT1174（11992 实体）：单次 14s，两阶段合计白烧 14s。
#   安全性依据：① 两处调用参数口径完全一致 preprocess(raw)（with_views 走默认）；
#   ② preprocess 是纯函数（只读 raw，产出新 dict）；③ 键含源文件 SHA256 +
#   分区剔除口径 + 实体计数，raw 内容一变键就变，不会串味。
#   铁律：缓存对象视为**不可变**，命中返回 dict 浅拷贝（顶层键可写——cad_parser
#   会原地写 src_path/dim_chains 等，浅拷贝已隔离；嵌套列表只读，禁原地 append）。
#   绝不缓存 _doc（ezdxf doc 不可跨请求共享，且体积巨大）。
_PREP_MEMO_MAX = 2
_PREP_MEMO = OrderedDict()


def _prep_memo_key(raw, with_views):
    """preprocess 缓存键：内容指纹优先，退化到路径；含分区口径与实体计数。"""
    si = raw.get("source_identity") or {}
    base = (si.get("source_sha256") or si.get("source_file")
            or raw.get("source") or "")
    keep = raw.get("_zone_keep_frames")
    try:
        zone_sig = tuple(keep) if keep is not None else None
    except TypeError:                                        # noqa: BLE001
        zone_sig = str(keep)
    counts = tuple(len(raw.get(k) or []) for k in
                   ("lines", "polylines", "circles", "arcs", "texts"))
    return (str(base), zone_sig, bool(with_views), counts)


def preprocess(raw, with_views=True):
    """② 几何预处理层入口（带跨阶段 memo）→ 见 _preprocess_impl 的算法说明。

    命中缓存时省掉整段几何计算（实测 14s → 0s），语义与未命中完全一致。
    """
    if not isinstance(raw, dict):
        return _preprocess_impl(raw, with_views=with_views)
    try:
        key = _prep_memo_key(raw, with_views)
        hit = _PREP_MEMO.get(key)
    except Exception:                                        # noqa: BLE001  # silent-by-design: 键不可哈希/取值异常只影响复用率，绝不能阻断预处理
        key, hit = None, None
    if hit is not None:
        try:
            _PREP_MEMO.move_to_end(key)
        except Exception:                                    # noqa: BLE001  # silent-by-design: LRU 顺序维护失败不影响产物正确性
            pass
        _pg(26, "② 预处理 · 命中跨阶段复用（体检/解析同一份产物，免重复几何计算）")
        return dict(hit)
    out = _preprocess_impl(raw, with_views=with_views)
    try:
        _PREP_MEMO[key] = {k: v for k, v in out.items() if k != "_doc"}
        while len(_PREP_MEMO) > _PREP_MEMO_MAX:
            _PREP_MEMO.popitem(last=False)
    except Exception as _me:                                 # noqa: BLE001  # silent-by-design: 缓存写入失败只降低复用率，主流程照常返回
        print("[cad_geometry] preprocess 缓存写入失败（不阻断）：%s: %s"
              % (type(_me).__name__, _me))
    return out


def _preprocess_impl(raw, with_views=True):
    """② 几何预处理层入口 → 候选构件轮廓（含面积/绑定标注/块属性，仅 2D 几何）。

    厚度/体积不在本层推断：统一由全项目唯一几何口径 common/spec_geom.py 从规格串
    解析，绝不猜板厚、不做默认 1mm 兜底。

    with_views=True 时额外产出 views（视图聚类）与 titleblock（图纸元数据），
    这两项是「不读任何外部清单也能算出产品结构」的关键；装配图实体极多时
    可关掉以避免 O(n²) 聚类耗时。
    """
    f = _filter_aux(raw)
    _pg(26, "② 预处理 · 辅助层过滤完成（保留 %d 线条，剔除 %d 条）"
          % (len(f.get("lines") or []) + len(f.get("polylines") or [])
             + len(f.get("circles") or []) + len(f.get("arcs") or []),
             raw.get("filtered_out") or f.get("dropped") or 0))
    # ★ 2026-11-23 用户口径：虚线只取「三视图内」。
    #   先聚类视图（with_views 本来也要算，这里提前算一次、末尾复用，不重复付费），
    #   只为拿到视图框范围；cluster_views 失败不影响主流程，视图框为空就退回全取。
    views = []
    if with_views:
        try:
            views = cluster_views(raw)
        except Exception as _ve:                                # noqa: BLE001
            views = []
            print("[cad_geometry] 视图聚类失败（不阻断，视图区/虚线范围退回全取）：%s: %s"
                  % (type(_ve).__name__, _ve))
    _view_boxes = [tuple(_v.get("bbox")) for _v in (views or []) if _v.get("bbox")]

    def _in_view_boxes(bbox, tol=2.0):
        """点/框中心是否落在任一视图框内（tol 给 2mm 容差，压线不算丢）。"""
        if not bbox or not _view_boxes:
            return True
        try:
            cx, cy = (float(bbox[0]) + float(bbox[2])) / 2.0, (float(bbox[1]) + float(bbox[3])) / 2.0
        except Exception:                                    # noqa: BLE001
            return True
        return any(b[0] - tol <= cx <= b[2] + tol and b[1] - tol <= cy <= b[3] + tol
                   for b in _view_boxes)
    # ★ 2026-11-21 图线标准（附件 一.4）：
    #   可见轮廓只取实线；虚线/剖面/中心线按角色单独成层，不再混进外轮廓。
    _lc = role_counts(f)
    _pg(27, "② 预处理 · 图线角色：实线 %d / 虚线 %d / 尺寸 %d / 剖面 %d（中心线已丢弃、不取数）"
          % (_lc.get(ROLE_VISIBLE, 0), _lc.get(ROLE_HIDDEN, 0),
             _lc.get(ROLE_DIMENSION, 0), _lc.get(ROLE_SECTION, 0)))
    closed, open_chains = _group_contours(f, roles=(ROLE_VISIBLE,))
    _pg(34, "② 预处理 · 轮廓成环成功（可见封闭 %d / 可见开放 %d）"
          % (len(closed), len(open_chains)))
    # 隐藏轮廓（虚线）：单独成环，只作内部结构/孔槽证据，不并入外轮廓；
    # 数量少时跳过，避免小图也付两次 polygonize。
    hidden_closed, hidden_open = [], []
    if _lc.get(ROLE_HIDDEN, 0) >= 4:
        try:
            hidden_closed, hidden_open = _group_contours(f, roles=(ROLE_HIDDEN,))
        except Exception as _e:                            # noqa: BLE001
            print("[cad_geometry] 虚线隐藏轮廓取数失败（不阻断）：%s: %s"
                  % (type(_e).__name__, _e))
    # ★ 2026-11-23 用户口径：虚线只取三视图内的（图框外/明细栏/工艺说明区的虚线不取）。
    #   没有视图框（with_views=False 提速或聚类失败）→ 不筛，宁可多取不误杀。
    if _view_boxes and (hidden_closed or hidden_open):
        _hc_all = len(hidden_closed) + len(hidden_open)
        hidden_closed = [c for c in hidden_closed if _in_view_boxes(c.get("bbox"))]
        hidden_open = [c for c in hidden_open if _in_view_boxes(c.get("bbox"))]
        if _hc_all - (len(hidden_closed) + len(hidden_open)):
            _pg(37, "② 预处理 · 虚线只取三视图内：剔除视图外虚线轮廓 %d 个（留 %d/%d）"
                  % (_hc_all - (len(hidden_closed) + len(hidden_open)),
                     len(hidden_closed) + len(hidden_open), _hc_all))
    section_closed, section_open = [], []
    if _lc.get(ROLE_SECTION, 0) >= 4:
        try:
            section_closed, section_open = _group_contours(f, roles=(ROLE_SECTION,))
        except Exception as _e:                            # noqa: BLE001
            print("[cad_geometry] 剖面线取数失败（不阻断）：%s: %s"
                  % (type(_e).__name__, _e))
    # ★ 2026-11-23 用户口径：中心线不提取 —— 不做 center_axes（字段保留、恒为空，兼容下游）。
    center_axes = []
    _pg(35, "② 预处理 · 图线取数：实线轮廓 %d / 三视图内虚线封闭 %d / 剖面封闭 %d / 中心线不提取"
          % (len(closed) + len(open_chains), len(hidden_closed), len(section_closed)))

    # ★ 2026-11-21 兼容旧覆盖：旧口径把「07虚线/05填充」里的**闭合多段线**当真实
    #   部件（抽屉框、抽侧板、层板），只是不允许它们切碎可见外轮廓。现保留该口径：
    #   隐藏/剖面闭合多段线里，板件尺度、且与可见轮廓不重复的，作为隐藏候选件
    #   并入 contours；普通虚线线段不并入（避免虚线段成环生成假件）。
    def _same_box(a, b, tol=2.0):
        try:
            return all(abs(float(a[i]) - float(b[i])) <= tol for i in range(4))
        except Exception:                                    # noqa: BLE001
            return False

    _extra_closed = []
    for _role, _lst in ((ROLE_HIDDEN, hidden_closed), (ROLE_SECTION, section_closed)):
        for _c in _lst:
            if _c.get("kind") != "closed" or _c.get("source_type") != "polyline":
                continue
            _bb = _c.get("bbox")
            if not _bb:
                continue
            _w, _h = abs(_bb[2] - _bb[0]), abs(_bb[3] - _bb[1])
            if max(_w, _h) < 20.0 or _w * _h < 400.0:
                continue
            if any(_same_box(_bb, _v.get("bbox") or []) for _v in closed):
                continue
            _c["is_hidden_part"] = True
            _c["line_role"] = _role
            _extra_closed.append(_c)
    if _extra_closed:
        _pg(36, "② 预处理 · 并入隐藏/剖面闭合多段线候选件 %d 个" % len(_extra_closed))
    contours = closed + _extra_closed + open_chains
    # ★ 2026-11-03 单件尺度护栏（A12 实测）：A12 的整图外框是 25613×23011mm /
    #   589m² 的闭合矩形（还带标题栏等 holes），旧链路把它当「异形部件轮廓」挂到了
    #   五金行上 → profile 面积 589m²、体积/算料全错。单件板件尺度上限取 10m²、
    #   单边 8m（A12 最大的真实板件是 3120×1142=3.56m²），超过即判图纸外框/整体轮廓，
    #   只做溯源标记、不参与标注绑定的候选（也不进候选行/不挂 profile）。
    _OUTLINE_MAX_AREA_MM2 = 10_000_000.0
    _OUTLINE_MAX_DIM_MM = 8000.0
    _outline_n = 0
    for c in contours:
        try:
            x0, y0, x1, y1 = c["bbox"]
            _w, _h = abs(x1 - x0), abs(y1 - y0)
            if c.get("kind") == "closed" and (
                    float(c.get("area") or 0.0) >= _OUTLINE_MAX_AREA_MM2
                    or max(_w, _h) >= _OUTLINE_MAX_DIM_MM):
                c["is_outline"] = True
                c["exclude_reason"] = "图纸外框/整体轮廓(超出单件尺度)"
                _outline_n += 1
        except Exception:                                    # noqa: BLE001
            continue
    if _outline_n:
        _pg(31, "② 预处理 · 剔除整体外框轮廓 %d 个（面积≥10m² 或单边≥8m，不参与部件登记）"
              % _outline_n)
    # ★ 2026-10-11 坑⑤：标注绑定只吃**模型空间**的标注/文字。
    #   全布局遍历会混入图纸空间(PaperSpace)的图框标注——它们在图纸坐标系里，
    #   绑到模型空间轮廓上必然错。实测本图 布局1/布局2 实体数为 0（全在 Model），
    #   故本次改动对本图结果不变；对「标题栏在图纸空间」的图纸可避免污染。
    #   标题栏身份提取仍从 raw 全量读（含 PaperSpace），不受本过滤影响。
    _mtexts = [t for t in f["texts"] if t.get("layout") == "Model"]
    # ★ 2026-11-03：图纸空间标注按视口映射后的副本（raw["paper_annotations"]）也参与绑定。
    #   它们已在解析层换算成模型坐标，layout 标记为 Model，并带 _from_paper=True 溯源；
    #   只作为"绑定增量"，不写回 texts/dims 全量（避免污染标题栏/视图聚类口径）。
    _pa = raw.get("paper_annotations") or {}
    _paper_texts = [t for t in (_pa.get("texts") or []) if t.get("pos")]
    if _paper_texts:
        _mtexts = _mtexts + _paper_texts
        _pg(38, "② 预处理 · 并入图纸空间标注 %d 条（按视口映射回模型坐标）"
              % len(_paper_texts))
    _mdims = [d for d in f["dims"] if d.get("layout") == "Model"]
    _bind_annotations(contours, _mtexts, _mdims)
    # ★ 2026-12-02：图案填充 → 轮廓（饰面/剖面材质的确定性证据）。
    #   HATCH 以前在抽实体阶段整类丢弃，图案名（玻璃切面 / 木纹1 / 云石 / CORK…）
    #   一条都到不了 BOM；这里按「最小包含轮廓」归属，随部件行落 extra_json。
    _n_hatch = _attach_hatch_patterns(contours, raw.get("hatches") or [])
    if _n_hatch:
        _pg(39, "② 预处理 · 图案填充归属：%d 个图案名挂到轮廓（饰面/剖面证据）"
              % _n_hatch)
    # ★ 2026-11-21 标注标准：标注测量点必须与被标注的点对齐（附件 三.1）。
    #   口径与 cad_dim_anchor.EDGE_TOL_MM 一致（8mm），结果写回 dim.anchor_align。
    try:
        _dim_align = check_dimension_alignment(
            _mdims, contours + hidden_closed + section_closed, tol=8.0)
    except Exception as _e:                                # noqa: BLE001
        _dim_align = {"checked": 0, "aligned": 0, "unaligned": 0,
                      "skipped": len(_mdims), "tol_mm": 8.0,
                      "error": "%s: %s" % (type(_e).__name__, _e)}
    _pg(40, "② 预处理 · 标注绑定成功（%d 文字 / %d 标注 → 轮廓；对齐 %d/%d）"
          % (len(_mtexts), len(_mdims), _dim_align.get("aligned", 0),
             _dim_align.get("checked", 0)))
    # ★ 2026-11-21 两步取数（用户口径：可见+标注主尺寸、虚线合并成距离）：
    #   ① 可见实线闭合轮廓出 bbox 宽高，DIMENSION 值做权威值，并核对值能否在
    #      可见轮廓宽/高里找到（找不到的只标记，不反改标注）；
    #   ② 虚线 dash 按同角度+同法向偏置+≤8mm 断口合并成 hidden_span，
    #      直接输出长度/起终点，供孔距、内缩、隐藏结构距离取数。
    try:
        hidden_spans = extract_hidden_spans(f, max_gap=8.0, min_length=20.0,
                                            max_spans=300)
        # ★ 2026-11-23 用户口径：虚线跨度也只保留三视图内的（视图外的不作孔距/内缩证据）。
        if _view_boxes and hidden_spans:
            def _span_box(s):
                st = s.get("start") or [0, 0]
                en = s.get("end") or st
                return [st[0], st[1], en[0], en[1]]

            hidden_spans = [s for s in hidden_spans if _in_view_boxes(_span_box(s))]
        _meas = extract_visible_measurements(contours, _mdims, dim_tol=1.0,
                                             max_sizes=1000)
    except Exception as _e:                                # noqa: BLE001
        hidden_spans, _meas = [], {
            "visible_sizes": [], "dimensions": [],
            "summary": {"visible_total": 0, "visible_kept": 0,
                        "dim_total": len(_mdims or []),
                        "dim_with_value": 0, "dim_matched": 0,
                        "dim_tol_mm": 1.0},
            "error": "%s: %s" % (type(_e).__name__, _e),
        }
        print("[cad_geometry] 线条尺寸/距离取数失败（不阻断）：%s: %s"
              % (type(_e).__name__, _e))
    _pg(41, "② 预处理 · 尺寸/距离取数：可见尺寸 %d / 标注匹配 %d/%d / 虚线跨度 %d"
          % (_meas["summary"]["visible_total"], _meas["summary"]["dim_matched"],
             _meas["summary"]["dim_with_value"], len(hidden_spans)))
    # ★ 2026-11-09：删除厚度推断与体积计算（不猜板厚、不做默认 1mm 兜底）。
    #   厚度/体积统一由 common.spec_geom 几何量算从规格串解析，这里不再挂载。
    for c in contours:
        # 推断候选构件类型（块名/图层/绑定文字关键字）
        hint = " ".join([str(x) for x in (c.get("texts") or []) + (c.get("dims") or [])])
        c["type_hint"] = _guess_type(hint)
    blocks = []
    for ins in f["inserts"]:
        blocks.append({"block_name": ins["name"], "pos": ins["pos"],
                       "rotation": ins["rotation"], "attribs": ins["attribs"],
                       "bbox": ins.get("bbox")})
    # 图纸元数据（图号/规格/材质/工艺）—— 2026-10-09 新增，纯图纸可得
    titleblock = extract_titleblock(raw)
    _pg(44, "② 预处理 · 标题栏元数据提取成功")
    # 视图聚类：已在上面（虚线范围筛选前）提前算过一次，这里只补进度文案，不重算。
    if with_views:
        if views:
            _pg(47, "② 预处理 · 视图聚类成功（%d 个视图）" % len(views))
        else:
            _pg(47, "② 预处理 · 视图聚类为空（视图区退回空白，虚线范围退回全取）")
    dims_have_value = sum(1 for d in (f["dims"] or []) if d.get("value") is not None)
    out = {
        "reader": raw.get("reader"),
        "layers": f["layers"],
        "layouts": raw.get("layouts") or [],
        "filtered_out": f["dropped"],
        "contour_count": len(contours),
        "closed_count": len(closed),
        "hidden_candidate_count": len(_extra_closed),
        "open_count": len(open_chains),
        "contours": contours,
        # ★ 2026-11-21 图线标准取数（可见实线 / 虚线 / 中心线 / 剖面各走各的）
        "line_standard": {
            "source": STANDARD_SOURCE,
            "rules": STANDARD_RULES,
            "counts": _lc,
            # ★ 2026-11-23 用户口径：只提取实线（含粗/细实线）+ 三视图内的虚线；
            #   中心线不提取（center_axes 恒为空，字段保留兼容）。
            "extract_scope": {
                "roles": list(LINE_EXTRACT_ROLES),
                "center_axes": False,
                "hidden_scope": "views_only" if _view_boxes else "all",
                "view_boxes": len(_view_boxes),
            },
            "visible_contours": len(closed) + len(open_chains),
            "hidden_contours": hidden_closed + hidden_open,
            "section_contours": section_closed + section_open,
            "center_axes": center_axes,
            "dim_alignment": _dim_align,
            "hidden_spans": hidden_spans,
            "hidden_span_count": len(hidden_spans),
            "measurements": _meas,
            "measurement_summary": _meas.get("summary") or {},
        },
        "hidden_contours": hidden_closed + hidden_open,
        "section_contours": section_closed + section_open,
        "center_axes": center_axes,
        "dim_alignment": _dim_align,
        "hidden_spans": hidden_spans,
        "line_measurements": _meas,
        "line_measurement_summary": _meas.get("summary") or {},
        "blocks": blocks,
        "texts": f["texts"],
        "dims": f["dims"],
        "leaders": (f.get("leaders") or []) + (_pa.get("leaders") or []),
        "paper_annotations": {"texts": _paper_texts,
                              "leaders": _pa.get("leaders") or []},
        # —— 以下为 2026-10-09 新增的结构化产物 ——
        "titleblock": titleblock,
        "views": views,
        "dim_total": len(f["dims"] or []),
        "dim_with_value": dims_have_value,
    }
    # ★ 2026-10-24：尺寸标注锚定层（「标注→面板」空间锚定证据）。
    #   为什么挂在这里：contours/dims/texts 都齐了，且下游 ai_semantic 的入参
    #   就是本 dict（prepared）—— 语义层直接读 prepared["dim_anchors"] 即可，
    #   无需改任何函数签名。无标注/异常 → None，主链路无感。
    try:
        from backend.cad_dim_anchor import build_dim_anchors as _bda
        _anch = _bda(out)
        if _anch:
            out["dim_anchors"] = _anch
            _pg(45, "② 预处理 · 尺寸锚定完成（%d 面板 / %d 标注值 / 锚定 %d 条）"
                   % (_anch.get("panel_total") or 0,
                      len(_anch.get("value_set") or {}),
                      _anch.get("dim_anchored_count") or 0))
    except Exception as _da_e:                             # noqa: BLE001
        print("[dim_anchor] 构建异常（不阻断，语义层退回无锚定模式）：%s: %s"
              % (type(_da_e).__name__, str(_da_e)[:120]))
    if titleblock.get("spec"):
        out["product_spec"] = titleblock["spec"]
    return out


_TYPE_KW = (("螺栓", "bolt"), ("螺丝", "screw"), ("螺母", "nut"), ("垫圈", "washer"),
            ("管", "tube"), ("型材", "profile"), ("板", "plate"), ("支架", "bracket"),
            ("法兰", "flange"), ("轴", "shaft"), ("焊接", "weld"))


def _guess_type(hint):
    """按绑定文字关键字粗分类（AI 层会做精确语义识别，这里只给候选）。"""
    h = str(hint or "").lower()
    for zh, en in _TYPE_KW:
        if zh in h or en in h:
            return zh
    return ""


def cluster_views(raw, margin=60.0, min_entities=3):
    """把散落图元按空间距离聚成「视图簇」。

    为什么非做不可：一张家具 DWG 里常同时存在 ①②③④ 四个宽度系列的剖视、
    多个正视图、局部详图和图框。不先分簇就把全部线段丢进 polygonize，
    相邻视图的轮廓会互相"借边"，析出横跨两视图的巨型伪环 —— 部件尺寸直接失真。
    它同时是喂 VLM 的正确切分单位（整图喂进去，模型只能看见一堆蚂蚁线。

    返回 [{"index","bbox","size_mm","entity_count","dim_values"}]，按实体数降序
    （成员最多的通常就是主视图）。
    """
    items = []                                     # (x0,y0,x1,y1,(kind,payload))
    for d in raw.get("dims") or []:
        p = d.get("defpoint") or d.get("pos")
        if p:
            items.append((p[0], p[1], p[0], p[1], ("dim", d)))
    for ln in raw.get("lines") or []:
        s, e = ln.get("start"), ln.get("end")
        if s and e:
            items.append((min(s[0], e[0]), min(s[1], e[1]),
                          max(s[0], e[0]), max(s[1], e[1]), ("line", ln)))
    for pl in raw.get("polylines") or []:
        pts = pl.get("points") or []
        if pts:
            xs = [q[0] for q in pts]
            ys = [q[1] for q in pts]
            items.append((min(xs), min(ys), max(xs), max(ys), ("poly", pl)))
    if not items:
        return []

    # 剔除贯穿全图的巨物（某些 DWG 里横跨整图的对角构造线/图框），
    # 否则它会把 8 个本来独立的视图簇连通成一个，聚类直接失效
    gx0 = min(i[0] for i in items); gy0 = min(i[1] for i in items)
    gx1 = max(i[2] for i in items); gy1 = max(i[3] for i in items)
    diag = math.hypot(gx1 - gx0, gy1 - gy0) or 1.0
    small = [i for i in items if math.hypot(i[2] - i[0], i[3] - i[1]) <= diag * 0.25]
    pool = small or items

    parent = list(range(len(pool)))
    import time as _tm
    _t0 = _tm.time()
    _tTree = _tCC = _tGrid = 0.0

    def _find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    # ★ 2026-10-12 性能修复：原来是 O(n²) 双循环（10k 实体 ≈ 5000 万次比较，实测 4s）。
    #   聚类的连通条件是「两个 bbox 外扩 margin 后相交」，用均匀网格索引后
    #   只需比较同一格里的实体，语义完全不变（判据一行没改，只是候选集变小）。
    #   grid 为 None（退化）时自动回退全表双循环。
    # ★ 2026-11-14 修（YD108B 实测 80s/98.9s 全在此外）：网格版每格候选仍达数千，
    #   3 万实体 × 数千候选的纯 Python 比较吃掉 77s tottime。这里先用 shapely
    #   STRtree 批量求「外扩 margin 后的 bbox 相交对」——C 层出对（bbox 判据，
    #   predicate=None 即只判 bbox 相交，与原 if 完全同义），Python 只做并查集。
    #   STRtree 不可用时原样回退到网格/双循环。
    _pairs = None
    # ★★ 2026-11-14 第三处性能修复（YD108B 实测）：**稠密大图快速路径**。
    #   实测数据：27584 个 bbox、margin=60 时相交对 **203,086,258（2 亿）**，
    #   STRtree query 17.2s + 稀疏矩阵 8.6s + 峰值内存 ~3GB，最后连通分量只有 **2 个**——
    #   也就是说这张图里所有图元本来就挨在一起（开料排版图，板件密密麻麻排满图幅），
    #   距离聚类在这里没有任何信息量，纯粹烧钱。
    #   判据：实体数 > 8000 且「相交对 ÷ 实体数 > 30」即视为稠密退化，
    #   改用**网格分块**（块边长 = 图对角线 1/12）：O(n)，十几~几十簇，
    #   对下游用途（分视图 + polygonize 不跨视图借边）等价，且不会把整图粘成一簇。
    _FAST_N = 8000
    _fast_groups = None
    if len(pool) > _FAST_N and diag > 0:
        _cell = max(diag / 12.0, 1.0)
        _fast_groups = {}
        for _it in pool:
            _cx = (_it[0] + _it[2]) / 2.0
            _cy = (_it[1] + _it[3]) / 2.0
            _k = (int((_cx - gx0) // _cell), int((_cy - gy0) // _cell))
            _fast_groups.setdefault(_k, []).append(_it)
    if _fast_groups is None:
        try:
            # ★ 2026-11-14 性能修复（YD108B 实测）：原来用 `shapely.geometry.box` 逐个建
            #   Polygon —— 那是 shapely 1.x 旧对象 API，每个对象都有 Python 包装开销，
            #   3 万个候选要 1.6s、十万级直接几十秒（py-spy 栈就停在 geo.py:51 box）。
            #   改用 shapely 2.x 向量化接口：一次 numpy 数组进 C 层，实测 30000 个 0.06s（27x）。
            #   判据完全不变（仍是「bbox 外扩 margin 后相交」），只是不再逐个建对象。
            import numpy as _npV
            import shapely as _shpV
            _arrV = _npV.asarray([it[:4] for it in pool], dtype="float64")
            _exp = _shpV.box(_arrV[:, 0] - margin, _arrV[:, 1] - margin,
                             _arrV[:, 2] + margin, _arrV[:, 3] + margin)
            _pairs = _shpV.STRtree(_exp).query(_exp)
        except Exception:                                     # noqa: BLE001
            _pairs = None
        _tTree = _tm.time() - _t0
    _labels = None
    if _pairs is not None and len(_pairs):
        # ★ 2026-11-14 第二处性能修复（YD108B 实测 634s，py-spy 5/7 次停在 _find）：
        #   pairs 是十万级实体密度下的**千万级**对，逐个 int() + 并查集 while 循环
        #   比建树本身还贵。改成 C 层连通分量：
        #     scipy.sparse.csgraph.connected_components（有 scipy 时，毫秒级），
        #     否则 numpy 标签传播（np.minimum.at，同样无 Python 循环）。
        #   判据不变：仍是「bbox 外扩 margin 相交 → 同一簇」。
        try:
            import numpy as _np2
            import scipy.sparse as _sp
            from scipy.sparse.csgraph import connected_components as _cc
            _a2 = _np2.asarray(_pairs[0], dtype="int64")
            _b2 = _np2.asarray(_pairs[1], dtype="int64")
            _m2 = _a2 != _b2
            _a2, _b2 = _a2[_m2], _b2[_m2]
            _n2 = len(pool)
            if len(_a2):
                _g = _sp.coo_matrix((_np2.ones(len(_a2), dtype="int8"), (_a2, _b2)),
                                    shape=(_n2, _n2)).tocsr()
                _ncomp, _labels = _cc(_g, directed=False)
            else:
                _labels = _np2.arange(_n2, dtype="int64")
        except Exception:                              # noqa: BLE001
            _labels = None
        _skip_pair_loop = _labels is not None
    else:
        _labels = None
        _skip_pair_loop = False
    _tCC = _tm.time() - _t0
    # ★ 2026-11-14（实测）：快速路径已产出分组时，必须同时**跳过**下面的网格回退双循环。
    #   否则 `_skip_pair_loop` 仍是 False（快速路径压根没建 pairs），_uniform_grid 回退
    #   会把 27565 个实体再两两筛一遍 —— 实测白烧 82.3s，而且算出的 parent 无人使用
    #   （groups 已被 _fast_groups 接管）。
    if _fast_groups is not None:
        _skip_pair_loop = True
    _grid = None if _skip_pair_loop else _uniform_grid(
        pool, margin, lambda it: it[:4])
    if _skip_pair_loop:
        pass
    else:
        for i in range(len(pool)):
            x0, y0, x1, y1 = pool[i][:4]
            if _grid is not None:
                _cand = _grid_around(_grid, margin, (x0, y0, x1, y1))
            else:
                _cand = range(i + 1, len(pool))
            for j in _cand:
                if j <= i:
                    continue
                a0, b0, a1, b1 = pool[j][:4]
                if x0 - margin <= a1 and a0 - margin <= x1 and \
                   y0 - margin <= b1 and b0 - margin <= y1:
                    ri, rj = _find(i), _find(j)
                    if ri != rj:
                        parent[ri] = rj
    _tGrid = _tm.time() - _t0

    groups = {}
    if _fast_groups is not None:
        groups = _fast_groups
    elif _labels is not None:
        for i, _lb in enumerate(_labels):
            groups.setdefault(int(_lb), []).append(pool[i])
    else:
        for i in range(len(pool)):
            groups.setdefault(_find(i), []).append(pool[i])

    out = []
    for g in groups.values():
        if len(g) < min_entities:
            continue
        xs0 = min(v[0] for v in g); ys0 = min(v[1] for v in g)
        xs1 = max(v[2] for v in g); ys1 = max(v[3] for v in g)
        cdims = [v[4][1] for v in g if v[4][0] == "dim"]
        out.append({
            "bbox": [round(xs0, 1), round(ys0, 1), round(xs1, 1), round(ys1, 1)],
            "size_mm": [round(xs1 - xs0, 1), round(ys1 - ys0, 1)],
            "entity_count": len(g),
            "dim_count": len(cdims),
            "dim_values": [c.get("value") for c in cdims if c.get("value") is not None],
        })
    out.sort(key=lambda c: -c["entity_count"])
    for i, c in enumerate(out):
        c["index"] = i
    # ★ 2026-11-14 分段计时（保留：这是「为什么这张图解析不出来」的唯一现场证据）
    try:
        import sys as _sys
        _sys.stderr.write(
            "[cad·计时] cluster_views n=%d fast=%s 建树=%.1fs 连通=%.1fs 回退网格=%.1fs 总=%.1fs 簇=%d\n"
            % (len(pool), "Y" if _fast_groups is not None else "N", _tTree, _tCC, _tGrid,
               __import__("time").time() - _t0, len(out)))
    except Exception:                                     # noqa: BLE001
        pass
    return out


# ==========================================================================
# ②d-bis 无图框兜底：按「视图聚类」造虚拟图框（AI 语义层出图用）
# ==========================================================================
# 触发场景（实测 Module Sofa-Seat module.dwg）：图框块只在块定义表里、从未 INSERT，
# 或图框是普通线条画的、或英文图纸块名不含「图框」→ detect_frames 正确返回 0。
# 后果链：0 图框 → 按图框出图跳过 → AI 补缺「退回纯文本推理」→ 图面信息全丢。
#
# ★ 2026-10-19（性能）：算法本体下沉到本模块（单一事实来源）——
#   · frontend/biz_frame_render._cad_fallback_view_frames 保留「只有 dxf 路径」的
#     独立调用方形态（自己 read_cad + 进程内缓存），内部委托本函数；
#   · _analyze_impl 在①解析层就地调用（raw 已在手，聚类零额外 I/O），结果随
#     out["view_frames"] 带出，语义层出图直接拿去渲染 —— 旧行为是出图阶段把
#     14MB DXF 整个重读一遍再聚类（实测 ~16s/次，且每次解析必犯）。
# ★ 2026-10-20 去重：_FRAMELESS_MAX_VIEWS / _FRAMELESS_MIN_ENTITIES 的单一事实来源
#   在 frontend/biz_frame_render（项目设计「常量实体在 biz，引擎按名导入」），
#   本模块顶部已按名导入回引；旧「与 UI 侧常量保持同值、改动需两边同步」的
#   人工同步约定作废（曾因两边漂移出过 4→8 改一边漏一边的事故）。


def fallback_view_frames(raw, log=None, max_views=_FRAMELESS_MAX_VIEWS, views=None):
    """图纸里**没有图框块**时，按「视图聚类」造虚拟图框，让 AI 语义层有图可看。

    入参 raw = read_cad 的抽取结果（调用方负责读文件；_analyze_impl 传的是
    ①解析层已经抽好的那份，不产生额外 I/O）。
    views = 已经算好的 cluster_views 结果。**调用方有就传进来，别让它重算**：
      同一次解析里 preprocess 已经聚过一次（A项目 124 个视图实测 2.3s），
      这里再算一遍就是纯浪费（实测重复付 2.1s）。
    返回与 detect_frames 同构的虚拟框列表 [{name,x0,y0,x1,y1,pos}]，空 list = 无可用视图。
    """
    views = list(views) if views is not None else (cluster_views(raw) or [])

    # 候选不能只按「实体数降序」取 —— 实测 Module Sofa-Seat module.dwg
    # 总装图画幅最大（3078x2145）却只有 61 个图元，排在 #8，按实体数取前 4 直接漏掉，
    # 用户看到的就是「总装图没生成」。而总装图恰恰是 AI 搭层级最该看的一张。
    # 现在取「画幅面积 top」∪「实体数 top」去重，输出按面积降序（总装图排第一）。
    def _area(_v):
        try:
            _s = _v.get("size_mm") or [0, 0]
            return abs(float(_s[0]) * float(_s[1]))
        except Exception:                                    # noqa: BLE001
            return 0.0

    _by_size = sorted(views, key=lambda v: (-_area(v), -int(v.get("entity_count") or 0)))
    _pool, _seen = [], set()
    for _v in list(_by_size[:max_views]) + list(views[:max_views]):
        if id(_v) in _seen:
            continue
        _seen.add(id(_v))
        _pool.append(_v)

    def _box_of(_v):
        """视图 → (x0,y0,x1,y1)（外扩 3%，别切掉边缘标注）；不可用返回 None。"""
        _bb = _v.get("bbox") or []
        if len(_bb) < 4:
            return None
        try:
            _x0, _y0, _x1, _y1 = (float(_bb[0]), float(_bb[1]),
                                  float(_bb[2]), float(_bb[3]))
        except Exception:                                    # noqa: BLE001
            return None
        if _x1 - _x0 <= 0 or _y1 - _y0 <= 0:
            return None
        _mx, _my = (_x1 - _x0) * 0.03, (_y1 - _y0) * 0.03
        return _x0 - _mx, _y0 - _my, _x1 + _mx, _y1 + _my

    def _overlap_ratio(_a, _b):
        """交集面积 / 较小框面积 —— 判定「同一块区域被重复聚类成两张图」。"""
        _x0, _y0 = max(_a[0], _b[0]), max(_a[1], _b[1])
        _x1, _y1 = min(_a[2], _b[2]), min(_a[3], _b[3])
        if _x1 <= _x0 or _y1 <= _y0:
            return 0.0
        _inter = (_x1 - _x0) * (_y1 - _y0)
        _amin = min((_a[2] - _a[0]) * (_a[3] - _a[1]),
                    (_b[2] - _b[0]) * (_b[3] - _b[1]))
        return _inter / _amin if _amin > 0 else 0.0

    out, _acc, _dups = [], [], 0
    for _i, _v in enumerate(_pool[:max_views]):
        if int(_v.get("entity_count") or 0) < _FRAMELESS_MIN_ENTITIES:
            continue
        _bx = _box_of(_v)
        if not _bx:
            continue
        # ★ 2026-11-09：重叠去重 —— 同一区域被聚类成多张时只留最大那张。
        #   重复图只会白烧 VLM token，还会诱导模型把同一部件写两遍（违反硬规则 2）。
        if any(_overlap_ratio(_bx, _a) >= 0.85 for _a in _acc):
            _dups += 1
            continue
        _acc.append(_bx)
        out.append({"name": f"视图{_i + 1}(无图框兜底)",
                    "x0": _bx[0], "y0": _bx[1], "x1": _bx[2], "y1": _bx[3],
                    "pos": [_bx[0], _bx[1]]})
    # ★ 2026-11-09：出图兜底 —— 视图全被「实体数阈值」过滤掉时，仍取实体最多的一张。
    #   旧口径返回 0 张 → 语义层拿不到任何图、退化成纯文本，spec 整列空。
    #   没有图的「视觉主提取」等于没做，这里按「宁可少图，不可 0 图」处理。
    if not out and views:
        _pick = max(views, key=lambda v: (int(v.get("entity_count") or 0), _area(v)))
        _bx = _box_of(_pick)
        if _bx:
            out.append({"name": "视图1(无图框兜底)",
                        "x0": _bx[0], "y0": _bx[1], "x1": _bx[2], "y1": _bx[3],
                        "pos": [_bx[0], _bx[1]]})
            if log is not None:
                log.append("[cad] 视图全部低于实体数阈值(≥%d) → 降级取实体最多的 1 张出图"
                           "（宁可少图，不可 0 图）" % _FRAMELESS_MIN_ENTITIES)
    if out and log is not None:
        log.append(f"[cad] 未检测到图框块 → 按视图聚类兜底出图 {len(out)} 张"
                   f"（图纸没放图框，供 AI 读图用）"
                   + (f"；重叠视图去重 {_dups} 张" if _dups else ""))
    return out
