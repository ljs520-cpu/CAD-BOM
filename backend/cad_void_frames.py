# -*- coding: utf-8 -*-
"""作废框（「矩形 + 角到角对角线」）识别与剔除 —— 2026-10-29。

用户口径（原话）
----------------
    「解析时，过滤掉删除斜线框里面的内容」
    截图里是一个大矩形，左上角到右下角拉了一条对角线，框住一片已经作废的区域；
    框里的图元（小图块、文字、甚至整张旧图框）不该参与 BOM 解析。

判定口径（结构判定，不用面积绝对值 —— 换项目/换比例就失灵）
-----------------------------------------------------------
    · 闭合矩形：上下两条水平线跨度一致、左右两条竖线跨度一致，四条边都在；
    · 对角斜线：再来一条**角到角**的单根线段（端点落在矩形两个对角点上）；
    · 尺寸护栏：宽和高都要 ≥ 全图范围的一小截（默认 3%），排除箭头/剖面线/小符号
      这类「小框 + 斜线」（实测 A项目图纸 10003 个实体里有 18 个 6×3mm 的假候选）；
    · 安全闸：整张图 98% 以上都被这个框盖住 → 当它是「图纸边框」而不是作废框，不动它
      （宁可少删，不可把整张图删空）；
    · 去重：同一个框被双线画两遍（外框 + 内偏一点的框）时只留大的那个。

剔除口径
--------
    · 代表点落在框内（含边界，容差 1mm）的图元整条丢掉：框自己的四条边和对角线
      也一起丢（它们的代表点就在边界/框内），不会留下孤零零的框线；
    · 图框块（INSERT）同理剔除 → 作废区里的旧图框不会再被当成一个产品；
    · 块内标题栏文字（按 INSERT 变换后的坐标）同样按点过滤。

开关
----
    CAD_BOM_VOID_FRAMES=0 / off / false → 整体关闭（出问题可一键回到旧行为）。
    任何异常都只打日志，绝不阻断解析（这是「锦上添花」的过滤，不是主链路）。
"""

import bisect
import os

# 几何容差（图纸单位通常是 mm；坐标可能上万，取舍看「面」不看「点」）
TOL = 0.5

# 尺寸护栏：框的宽/高至少占全图范围的这个比例，才算「作废框」而不是小符号
MIN_SIDE_FRAC = 0.03
# 安全闸：宽高都超过全图范围的这个比例 → 一定是图纸边框，不作废
MAX_COVER_FRAC = 0.98

_TRUE_OFF = {"0", "off", "false", "no", "close", "disable", "disabled"}


def enabled():
    """是否启用作废框剔除（**默认开** —— 用户口径："图框检测与切分内部规则少了作废框排除"）。

    ★ 2026-11-09 默认从「关」改「开」：
      用户明确要求"②d 图框检测与切分内部规则加作废框排除"。作废框里的旧图框
      不应该再被当成产品识别；之前默认关是因为 WPDZ 整装图 5/6 产品框被斜线
      覆盖，但那是特定图纸的斜线画得比产品框还大（安全闸 MAX_COVER_FRAC=0.98
      会兜底：全图 98% 被一个框盖 → 不当作废框）。现在默认开，环境变量显式关。

    环境变量 CAD_BOM_VOID_FRAMES=0/off/false → 显式关闭（出问题一键回旧行为）。"""
    v = str(os.environ.get("CAD_BOM_VOID_FRAMES", "") or "").strip().lower()
    if v in _TRUE_OFF:
        return False
    return True                              # 默认开


def _r(v):
    return round(float(v), 1)


def _seg_extent(segments):
    """所有线段端点的外接矩形 → (x0, y0, x1, y1)；没线段返回 None。"""
    xs, ys = [], []
    for a, b in segments or ():
        xs.append(float(a[0]))
        xs.append(float(b[0]))
        ys.append(float(a[1]))
        ys.append(float(b[1]))
    if not xs:
        return None
    return (min(xs), min(ys), max(xs), max(ys))


def entity_segments(e):
    """把一个 ezdxf 实体拆成线段 [((x0,y0),(x1,y1)), ...]。

    · LINE        → 1 段；
    · LWPOLYLINE  → 相邻顶点逐段（闭合多段线补最后一段）；
    · POLYLINE    → 同上；
    · 其它类型    → None（调用方跳过，不做任何解析）。
    异常一律返回 None —— 这是「顺手收集」，绝不能因为一条怪实体打断整图解析。
    """
    try:
        t = e.dxftype()
    except Exception:                                            # noqa: BLE001
        return None
    if t not in ("LINE", "LWPOLYLINE", "POLYLINE"):
        return None
    try:
        if t == "LINE":
            s, en = e.dxf.start, e.dxf.end
            return [((float(s.x), float(s.y)), (float(en.x), float(en.y)))]
        if t == "LWPOLYLINE":
            pts = [(float(p[0]), float(p[1])) for p in e.get_points("xy")]
        else:
            pts = [(float(v.dxf.location.x), float(v.dxf.location.y))
                   for v in e.vertices]
        if len(pts) < 2:
            return []
        segs = [(pts[i], pts[i + 1]) for i in range(len(pts) - 1)]
        closed = False
        try:
            closed = bool(int(e.dxf.flags) & 1)
        except Exception:                                        # noqa: BLE001
            closed = bool(getattr(e, "closed", False))
        if closed and pts[0] != pts[-1]:
            segs.append((pts[-1], pts[0]))
        return segs
    except Exception:                                            # noqa: BLE001
        return None


def find_void_rects(segments, tol=TOL, min_side_frac=MIN_SIDE_FRAC,
                    max_cover_frac=MAX_COVER_FRAC, extent=None):
    """从线段集合中找出「闭合矩形 + 角到角对角线」的作废框。

    segments：可迭代的 ((x0,y0),(x1,y1))，坐标任意单位（同一份图纸即可）。
    extent：全图范围 (x0,y0,x1,y1)；不给就用线段自身外接矩形。
    返回：[{x0,y0,x1,y1,w,h}]，面积降序、嵌套重复的已合并。空 list = 没有作废框。

    纯函数，不碰数据库、不 import ezdxf —— 单测直接喂坐标。
    """
    segs = [((float(a[0]), float(a[1])), (float(b[0]), float(b[1])))
            for a, b in (segments or ())]
    if not segs:
        return []
    ext = extent or _seg_extent(segs)
    if not ext:
        return []
    ew, eh = float(ext[2] - ext[0]), float(ext[3] - ext[1])
    if ew <= tol or eh <= tol:
        return []

    # ① 分类：水平（按 y 归组）、竖直（按 x 归组）、斜线（记录 bbox 便于 O(1) 反查）
    h_by_span, v_by_x, diag = {}, {}, {}
    for a, b in segs:
        dx, dy = b[0] - a[0], b[1] - a[1]
        if abs(dy) <= tol and abs(dx) > tol:                      # 水平
            key = (_r(min(a[0], b[0])), _r(max(a[0], b[0])))
            h_by_span.setdefault(key, []).append((float(a[1] + b[1]) / 2.0,))
        elif abs(dx) <= tol and abs(dy) > tol:                    # 竖直
            key = _r((a[0] + b[0]) / 2.0)
            v_by_x.setdefault(key, []).append((min(a[1], b[1]), max(a[1], b[1])))
        elif abs(dx) > tol and abs(dy) > tol:                     # 斜线
            key = (_r(min(a[0], b[0])), _r(min(a[1], b[1])),
                   _r(max(a[0], b[0])), _r(max(a[1], b[1])))
            diag[key] = True

    # 竖线索引：x 键 → (按起点升序的端点, 起点数组, 起点前缀最大终点)
    # 查询「该 x 上是否有一条竖线覆盖 y0..y1」= 起点 <= y0+1 的所有竖线里
    # 最大的终点是否 >= y1-1 → bisect + 前缀最大值，O(log n)，判据与旧线性扫描一致。
    _v_idx = {}
    for k, segs_ in v_by_x.items():
        arr = sorted(segs_)
        starts = [a for a, _ in arr]
        pmax, cur = [], None
        for _, b in arr:
            cur = b if cur is None else max(cur, b)
            pmax.append(cur)
        _v_idx[k] = (starts, pmax)
    _bidx = bisect.bisect_right

    def _v_covers(x, y0, y1):
        for k in (x, _r(x + 0.1), _r(x - 0.1)):
            rec = _v_idx.get(k)
            if not rec:
                continue
            starts, pmax = rec
            i = _bidx(starts, y0 + 1.0) - 1        # 最后一个 起点<=y0+1 的竖线
            if i >= 0 and pmax[i] >= y1 - 1.0:
                return True
        return False

    _diag_keys = list(diag)

    def _has_diag(x0, y0, x1, y1):
        """矩形四角是否有一条对角斜线（精确命中优先，手绘误差给一点容差）。"""
        if (_r(x0), _r(y0), _r(x1), _r(y1)) in diag:
            return True
        # 手绘的斜线未必精确吸附到角点：容差取「1mm」与「长边 0.3%」的较大者。
        # 只在斜线数量可控时做线性扫描 —— 几万条斜线的大图只认精确命中（宁可少删）。
        if len(_diag_keys) > 20000:
            return False
        ct = max(1.0, 0.003 * max(x1 - x0, y1 - y0))
        for dx0, dy0, dx1, dy1 in _diag_keys:
            if (abs(dx0 - x0) <= ct and abs(dy0 - y0) <= ct
                    and abs(dx1 - x1) <= ct and abs(dy1 - y1) <= ct):
                return True
        return False

    # ② 同跨度的上下两条水平线配对出候选矩形 → 校验左右竖边 → 校验对角斜线
    found = {}
    for (x0, x1), ys in h_by_span.items():
        if len(ys) < 2:
            continue
        for i in range(len(ys)):
            for j in range(i + 1, len(ys)):
                y0, y1 = sorted((ys[i][0], ys[j][0]))
                if y1 - y0 <= tol:
                    continue
                w, h = x1 - x0, y1 - y0
                if w < min_side_frac * ew or h < min_side_frac * eh:
                    continue                                          # 太小：符号/剖面线
                if w >= max_cover_frac * ew and h >= max_cover_frac * eh:
                    continue                                          # 整图边框：不动
                if not (_v_covers(x0, y0, y1) and _v_covers(x1, y0, y1)):
                    continue                                          # 矩形不闭合
                if not _has_diag(x0, y0, x1, y1):
                    continue                                          # 没有对角斜线
                found[(_r(x0), _r(y0), _r(x1), _r(y1))] = {
                    "x0": float(x0), "y0": float(y0),
                    "x1": float(x1), "y1": float(y1),
                    "w": float(w), "h": float(h)}

    out = list(found.values())
    out.sort(key=lambda d: (-(d["w"] * d["h"]), d["x0"], d["y0"]))
    # ③ 去嵌套：同一个框常被「双线」画两遍（外框 + 内偏 10mm 的框各配一条斜线），
    #    两框几乎重合。小的被大的完整包住就只留大的 —— 过滤效果完全一样，
    #    但日志/前台不会出现两个叠在一起的框（实测这份整装图：9539×6745 与
    #    9521×6727 两框偏移 9mm，就是同一个作废区）。
    def _inside(b, big):
        return (b["x0"] >= big["x0"] - 1e-6 and b["y0"] >= big["y0"] - 1e-6
                and b["x1"] <= big["x1"] + 1e-6 and b["y1"] <= big["y1"] + 1e-6)

    kept = []
    for b in out:                      # 已按面积降序：先收大的
        if any(_inside(b, k) for k in kept):
            continue
        kept.append(b)
    return kept


def point_in_rect(p, rect, tol=1.0):
    """代表点是否落在框内（**含边界**：框自己的边线/对角线也要被剔除）。"""
    if not p or not rect:
        return False
    try:
        x, y = float(p[0]), float(p[1])
    except Exception:                                            # noqa: BLE001
        return False
    return (rect["x0"] - tol <= x <= rect["x1"] + tol
            and rect["y0"] - tol <= y <= rect["y1"] + tol)


def point_in_any(p, rects, tol=1.0):
    return any(point_in_rect(p, r, tol) for r in (rects or ()))


def rect_dicts_to_boxes(rects):
    """给日志/前端用的精简描述。"""
    return [{"x0": round(r["x0"], 1), "y0": round(r["y0"], 1),
             "x1": round(r["x1"], 1), "y1": round(r["y1"], 1),
             "w": round(r["w"], 1), "h": round(r["h"], 1)} for r in (rects or ())]
