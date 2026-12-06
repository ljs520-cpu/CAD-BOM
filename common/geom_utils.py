# -*- coding: utf-8 -*-
"""⑤ 通用区 · 纯数学几何工具（geom_utils，仅标准库）。

2026-10-20 去重：`_poly_area`（鞋带公式）原在 backend/cad_frames.py 与
business_logic/frame_quick_scan.py 各存一份逐字相同的实现，现收敛到本模块
单一事实来源；两处调用方保留原函数名做「薄包装」委托，零行为变更。

注：重几何（OCCT/FreeCAD 子进程、shapely 拓扑）不在这里 —— 那属于
common/freecad_geom.py 与 backend/cad_geometry.py 的职责，本模块只放
不依赖任何第三方库的确定性小算法。
"""


def poly_area(pts):
    """鞋带公式算多边形面积（顶点坐标 [(x, y), ...]），返回绝对值（无朝向）。

    自交多边形按有向面积代数和折算（鞋带公式标准语义）；点数 < 3 时结果为 0。
    """
    s = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i][0], pts[i][1]
        x2, y2 = pts[(i + 1) % n][0], pts[(i + 1) % n][1]
        s += x1 * y2 - x2 * y1
    return abs(s) / 2.0


def nearest_label(pt, seeds, default="全图"):
    """点 → 最近种子标签；seeds 为 [(x, y, label), ...]，无种子返回 default。"""
    if not seeds:
        return default
    best, best_dist = default, None
    for sx, sy, label in seeds:
        dist = (pt[0] - sx) ** 2 + (pt[1] - sy) ** 2
        if best_dist is None or dist < best_dist:
            best, best_dist = label, dist
    return best

