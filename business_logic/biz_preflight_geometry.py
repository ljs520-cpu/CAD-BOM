"""Bounded, unambiguous rectangle/dimension/hole evidence for drawing preflight."""
import json
import math

from backend.cad_dim_anchor import _on_panel_edge
from backend.cad_entity_evidence import dimension_evidence

MAX_GEOMETRY = 10000
MAX_SPATIAL_MATCHES = 64


def _scope(source):
    return (source.get("layout") or "Model", json.dumps(source.get("block_path") or [], sort_keys=True))


def _point(value):
    xyz = tuple(float(v) for v in value)
    return list(xyz[:2]) if len(xyz) >= 2 and all(math.isfinite(v) for v in xyz) else None


class DrawingGeometry:
    def __init__(self, unit):
        self.panels, self.circles, self.dimensions, self.issues = [], [], [], []
        try:
            from ezdxf.units import conversion_factor
            self.mm_factor = conversion_factor(unit, 4) if unit else None
        except (ValueError, TypeError, ZeroDivisionError):
            self.mm_factor = None
        self.count = 0

    def collect(self, entity, source):
        kind = entity.dxftype()
        if kind not in ("LWPOLYLINE", "CIRCLE", "DIMENSION"):
            return
        self.count += 1
        if self.count > MAX_GEOMETRY:
            if self.count == MAX_GEOMETRY + 1:
                self.issues.append({"code": "geometry_limit", "message":
                                    f"几何检查达到 {MAX_GEOMETRY} 实体上限，剩余几何未检查"})
            return
        try:
            if kind == "LWPOLYLINE":
                vertices = list(entity.get_points("xyb"))
                if not entity.closed or len(vertices) != 4 or any(v[2] for v in vertices):
                    return
                points = [_point(p) for p in entity.vertices_in_wcs()]
                if not all(points) or any(abs(p.z) > 1e-6 for p in entity.vertices_in_wcs()):
                    return
                x0, x1 = min(p[0] for p in points), max(p[0] for p in points)
                y0, y1 = min(p[1] for p in points), max(p[1] for p in points)
                corners = {(round(p[0], 6), round(p[1], 6)) for p in points}
                expected = {(round(x, 6), round(y, 6)) for x in (x0, x1) for y in (y0, y1)}
                if x1 <= x0 or y1 <= y0 or corners != expected or len(expected) != 4:
                    return
                if any(abs(a[0]-b[0]) > 1e-6 and abs(a[1]-b[1]) > 1e-6
                       for a, b in zip(points, points[1:] + points[:1])):
                    return  # Self-crossing polygons are not rectangles.
                self.panels.append({"bbox": [x0, y0, x1, y1], "source": source, "scope": _scope(source)})
            elif kind == "CIRCLE":
                center = entity.ocs().to_wcs(entity.dxf.center)
                point = _point(center)
                radius = float(entity.dxf.radius)
                normal = entity.dxf.extrusion
                if (point and abs(center.z) < 1e-6 and abs(abs(normal.z)-1) < 1e-6
                        and math.isfinite(radius) and radius > 0):
                    self.circles.append({"center": point, "radius": radius,
                                         "source": source, "scope": _scope(source)})
            elif (entity.dxf.dimtype & 15) in (0, 1):
                first = _point(entity.dxf.defpoint2)
                second = _point(entity.dxf.defpoint3)
                if first and second:
                    self.dimensions.append({**dimension_evidence(entity), "points": [first, second],
                                            "source": source, "scope": _scope(source)})
        except (AttributeError, TypeError, ValueError, ZeroDivisionError):
            self.issues.append({"code": "geometry_read", "message":
                                f"{kind} 几何证据读取失败，需核对", "evidence": source})

    def bind(self, items):
        """Only a unique containing rectangle and one named item permit binding."""
        if not self.panels:
            return
        from shapely import STRtree
        from shapely.geometry import Point, box
        tree = STRtree([box(*p["bbox"]) for p in self.panels])

        def nearby(point):
            indices = tree.query(Point(*point))
            if len(indices) > MAX_SPATIAL_MATCHES:
                if not any(issue["code"] == "dense_geometry" for issue in self.issues):
                    self.issues.append({"code": "dense_geometry", "message":
                        f"局部重叠轮廓超过 {MAX_SPATIAL_MATCHES} 个，已跳过该区域的自动几何关联"})
                return ()
            return indices

        def containing(point, scope, radius=0):
            result = []
            for index in nearby(point):
                panel = self.panels[int(index)]
                if scope != panel["scope"]:
                    continue
                x0, y0, x1, y1 = panel["bbox"]
                if x0+radius < point[0] < x1-radius and y0+radius < point[1] < y1-radius:
                    result.append(int(index))
            return result

        item_panels, panel_items = {}, {}
        for i, item in enumerate(items):
            if item["category"] != "部件" or not item.get("source"):
                continue
            matches = containing(item["position"], _scope(item["source"][0]))
            if len(matches) == 1:
                item_panels[i] = matches[0]
                panel_items.setdefault(matches[0], []).append(i)
            elif len(matches) > 1:
                item["pending"].append("标注落入多个轮廓；未自动绑定几何或孔位")

        circles = {}
        for circle in self.circles:
            matches = containing(circle["center"], circle["scope"], circle["radius"])
            if len(matches) == 1:
                circles.setdefault(matches[0], []).append(circle)
        dimensions = {}
        for dim in self.dimensions:
            first, second = dim["points"]
            mid = [(a+b)/2 for a, b in zip(first, second)]
            # Include boundary points for dimensions along a panel's edge.
            matches = []
            for index in nearby(mid):
                panel = self.panels[int(index)]
                tolerance = 1e-4
                if (dim["scope"] == panel["scope"]
                        and _on_panel_edge(first, panel["bbox"], tolerance)
                        and _on_panel_edge(second, panel["bbox"], tolerance)):
                    matches.append(int(index))
            if len(matches) == 1:
                dimensions.setdefault(matches[0], []).append(dim)
        for item_index, panel_index in item_panels.items():
            item = items[item_index]
            if len(panel_items[panel_index]) != 1:
                item["pending"].append("同一轮廓包含多个构件标注；未自动确认尺寸和孔位归属")
                continue
            panel = self.panels[panel_index]
            x0, y0, x1, y1 = panel["bbox"]
            factor = self.mm_factor
            result = {"bbox": panel["bbox"], "unit": "mm" if factor else "drawing_unit",
                      "size": [round((x1-x0)*(factor or 1), 6), round((y1-y0)*(factor or 1), 6)],
                      "source": panel["source"], "holes": [], "dimensions": []}
            for circle in circles.get(panel_index, []):
                result["holes"].append({"diameter": round(2*circle["radius"]*(factor or 1), 6),
                    "x": round((circle["center"][0]-x0)*(factor or 1), 6),
                    "y": round((circle["center"][1]-y0)*(factor or 1), 6), "source": circle["source"]})
            for dim in dimensions.get(panel_index, []):
                result["dimensions"].append({"value": dim["value"], "state": dim["state"],
                    "issues": dim["dimension_issues"], "source": dim["source"]})
            item["geometry"] = result
            item["checks"].append({"rule": "C09", "label": "矩形轮廓关联", "status": "ok" if factor else "weak",
                "value": result["size"], "scope": "board",
                "reason": "标注与矩形轮廓归属唯一；轮廓尺寸单位=" + result["unit"]})
            if result["holes"]:
                hole_check = next(c for c in item["checks"] if c["rule"] == "C06")
                hole_check.update(status="weak", value=[h["diameter"] for h in result["holes"]], reason=
                    "读取唯一归属矩形内的圆形候选；坐标以轮廓左下角为基准，孔深/加工面仍待确认")
            conflicts = [d for d in result["dimensions"] if d["issues"]]
            if conflicts:
                item["checks"].append({"rule": "C10", "label": "尺寸标注一致性", "status": "weak",
                    "value": len(conflicts), "scope": "board", "reason": "；".join(dict.fromkeys(
                        issue for dim in conflicts for issue in dim["issues"]))})
            declared = next((c for c in item["checks"] if c["rule"] == "C04"), {})
            values = declared.get("value")
            if (factor and declared.get("status") == "ok" and isinstance(values, list) and len(values) == 3
                    and any(abs(a-b) > 0.1 for a, b in zip(sorted(values[:2]), sorted(result["size"])))):
                declared.update(status="weak", reason="规格文字与唯一关联矩形轮廓尺寸不一致，需核对视图/比例")
                item["pending"].append("规格与轮廓冲突：未覆盖图纸声明尺寸")


class ContourQuality:
    """轻量轮廓拓扑检查：闭合轮廓、开放链、断点、重复线、自交。

    只读模型空间（含块实例展开后的世界坐标），不做布尔运算，不改图纸。
    结论是「制图质量提示」，不是生产级几何校验；阈值统一按 0.5 mm 图纸容差近似。
    """

    MAX_ENTITIES = 20000

    def __init__(self, unit):
        try:
            from ezdxf.units import conversion_factor
            self.mm_factor = conversion_factor(unit, 4) if unit else None
        except (ValueError, TypeError, ZeroDivisionError):
            self.mm_factor = None
        self.tolerance = (0.5 / self.mm_factor) if self.mm_factor else 0.5
        self.segments = []
        self.closed_polys = 0
        self.open_polys = 0
        self.circles = 0
        self.arcs = 0
        self.lines = 0
        self.entities = 0
        self.limit_hit = False
        self._closed_shapes = []
        # ★ 2026-11-26：断点要能指到图上 —— 记下每个网格节点的真实坐标与图层，
        #   旧版只报网格索引（3664,4232 实际是 cell 号，真实坐标是 1832,2116），
        #   尺寸又差一倍，用户照着找一定找不到。
        self.node_points = {}
        self.node_layers = {}
        self.node_other = {}
        # ★ 2026-11-26：节点合并改成「容差邻域查找」。
        #   旧版 round(x/tol) 硬切网格，两个真实相距 0.2mm 的端点只要跨了 cell 边界
        #   就会被判成两个节点 → 凭空多出断点（用户看着明明闭合）。这里改成取最近邻。
        self._grid = {}
        self._node_xy = {}
        self._next_node = 0

    def collect(self, entity, source):
        if self.limit_hit or self.entities >= self.MAX_ENTITIES:
            self.limit_hit = True
            return
        kind = entity.dxftype()
        if kind not in ("LINE", "LWPOLYLINE", "POLYLINE", "ARC", "CIRCLE"):
            return
        self.entities += 1
        try:
            layer = str(entity.dxf.get("layer", "0") or "0")
        except (AttributeError, TypeError, ValueError):
            layer = ""
        try:
            if kind == "LINE":
                self.lines += 1
                start, end = entity.dxf.start, entity.dxf.end
                p1 = (float(start[0]), float(start[1]))
                p2 = (float(end[0]), float(end[1]))
                if _finite_point(p1) and _finite_point(p2):
                    self._add_segment(p1, p2, layer)
                return
            if kind == "ARC":
                self.arcs += 1
                return
            if kind == "CIRCLE":
                self.circles += 1
                return
            if kind == "LWPOLYLINE":
                points = _polyline_points(entity, lwpolyline=True)
                closed = bool(getattr(entity, "closed", False))
            else:
                points = _polyline_points(entity, lwpolyline=False)
                closed = bool(getattr(entity, "is_closed", False))
            if len(points) < 2:
                return
            if closed:
                self.closed_polys += 1
                self._closed_shapes.append(points[:])
            else:
                self.open_polys += 1
            for p1, p2 in zip(points, points[1:]):
                self._add_segment(p1, p2, layer)
            if closed:
                self._add_segment(points[-1], points[0], layer)
        except (AttributeError, TypeError, ValueError, ZeroDivisionError):
            return

    def _add_segment(self, p1, p2, layer=""):
        if not (_finite_point(p1) and _finite_point(p2)):
            return
        if _distance(p1, p2) <= 1e-12:
            return
        self.segments.append((p1, p2))
        seg_len = _distance(p1, p2)
        for p, other in ((p1, p2), (p2, p1)):
            key = self._node_key(p)
            self.node_points.setdefault(key, (float(p[0]), float(p[1])))
            # 度=1 的节点只属于一条线，因此记下这条线的另一端与长度就能直接定位缺口位置。
            self.node_other.setdefault(key, {
                "to": [round(float(other[0]), 2), round(float(other[1]), 2)],
                "len": round(seg_len, 2),
            })
            if layer:
                self.node_layers.setdefault(key, set()).add(layer)

    def _node_key(self, point):
        """把落在同一容差邻域内的端点合并成同一个节点，返回节点编号。"""
        tol = self.tolerance or 1.0
        x, y = float(point[0]), float(point[1])
        cx, cy = round(x / tol), round(y / tol)
        best = None
        for ix in (cx - 1, cx, cx + 1):
            for iy in (cy - 1, cy, cy + 1):
                for node in self._grid.get((ix, iy), ()):
                    d = _distance(self._node_xy[node], (x, y))
                    if d <= tol and (best is None or d < best[0]):
                        best = (d, node)
        if best:
            return best[1]
        node = self._next_node
        self._next_node += 1
        self._node_xy[node] = (x, y)
        self._grid.setdefault((cx, cy), []).append(node)
        return node

    def _segment_key(self, segment):
        a, b = self._node_key(segment[0]), self._node_key(segment[1])
        return (a, b) if a <= b else (b, a)

    def report(self):
        unique_segments, seen = [], set()
        for segment in self.segments:
            key = self._segment_key(segment)
            if key in seen:
                continue
            seen.add(key)
            unique_segments.append((key, segment))
        duplicates = len(self.segments) - len(unique_segments)

        degree = {}
        parent = {}

        def find(key):
            parent.setdefault(key, key)
            while parent[key] != key:
                parent[key] = parent[parent[key]]
                key = parent[key]
            return key

        def union(a, b):
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        for key, segment in unique_segments:
            a, b = key
            degree[a] = degree.get(a, 0) + 1
            degree[b] = degree.get(b, 0) + 1
            find(a)
            find(b)
            union(a, b)

        components = {}
        for key, segment in unique_segments:
            root = find(key[0])
            entry = components.setdefault(root, {"nodes": set(), "edges": 0})
            entry["nodes"].update(key)
            entry["edges"] += 1

        closed_chains = 0
        open_chains = 0
        loose_segments = 0
        dangling = 0
        dangling_touch = 0
        touch_layers = {}
        isolated_count = 0
        # ★ 2026-11-26 用户口径「断点清楚写出来，别让我猜」：
        #   每个断点给真实图纸坐标 + 所在图层 + 这条线从哪到哪、多长，
        #   人能直接定位、直接判断是「部件缺口」还是「标注/图框/引线的端点」。
        dangling_items = []
        _segs = [seg for _, seg in unique_segments]
        _join_tol = max(self.tolerance * 6, 0.5)
        try:
            from shapely import STRtree
            from shapely.geometry import LineString, Point
            _tree = STRtree([LineString(seg) for seg in _segs]) if _segs else None
        except Exception:  # noqa: BLE001 -- shapely 不可用时退回逐段比对
            _tree = None

        def _near_line(point, own_to):
            """断头点到「除自己那条线」的最近线段距离；超过容差返回 None。"""
            if _tree is None:
                return _nearest_other_line(point, _segs, own_to, _join_tol)
            best = None
            for index in _tree.query(Point(point).buffer(_join_tol)):
                seg = _segs[int(index)]
                if own_to and _same_segment(point, seg[0], seg[1], own_to):
                    continue
                d = _point_seg_dist(point, seg[0], seg[1])
                if d <= _join_tol and (best is None or d < best):
                    best = d
                    if d <= 1e-9:
                        break
            return round(best, 2) if best is not None else None
        probe_budget = 2000
        probed = 0
        for entry in components.values():
            if entry["edges"] >= 3 and all(degree.get(node, 0) == 2 for node in entry["nodes"]):
                closed_chains += 1
            elif entry["edges"] >= 3:
                open_chains += 1
                for node in entry["nodes"]:
                    if degree.get(node, 0) != 1:
                        continue
                    dangling += 1
                    pt = self.node_points.get(node)
                    if not pt or probed >= probe_budget:
                        continue
                    info = self.node_other.get(node) or {}
                    # ★ 2026-11-26：家具图是多块板拼画，一条线的端头经常直接顶在另一条线上（T 接），
                    #   这在 CAD 里就是闭合画法。只有「3mm 内没有任何其他线」的孤立断头才是真缺口。
                    near = _near_line((pt[0], pt[1]), info.get("to"))
                    probed += 1
                    if near is None:
                        isolated_count += 1
                        if len(dangling_items) < 40:
                            dangling_items.append({
                                "x": round(pt[0], 2), "y": round(pt[1], 2),
                                "to": info.get("to"),
                                "len": info.get("len"),
                                "layers": sorted(self.node_layers.get(node) or []),
                                "chain_edges": entry["edges"],
                            })
                    else:
                        dangling_touch += 1
                        for layer in (self.node_layers.get(node) or []):
                            touch_layers[layer] = touch_layers.get(layer, 0) + 1
            else:
                # 单线/两段折线是 CAD 里最常见的独立线段，不能一概当“开放轮廓”。
                # 单独计数，避免把尺寸线、引线、碎线全部报成轮廓断点。
                loose_segments += entry["edges"]
        if probed and dangling > probed:
            real_dangling = int(round(dangling * isolated_count / probed))
        else:
            real_dangling = isolated_count

        self_intersections = _self_intersections(self._closed_shapes)
        closed_contours = max(self.closed_polys, closed_chains)
        open_contours = max(self.open_polys, open_chains)
        total_contours = closed_contours + open_contours + loose_segments
        return {
            "status": "checked" if self.entities else "unavailable",
            "entities": self.entities,
            "lines": self.lines,
            "polylines": self.closed_polys + self.open_polys,
            "closed_polylines": self.closed_polys,
            "open_polylines": self.open_polys,
            "circles": self.circles,
            "arcs": self.arcs,
            "closed_contours": closed_contours,
            "open_contours": open_contours,
            "loose_segments": loose_segments,
            "dangling_endpoints": dangling,
            "dangling_touch": dangling_touch,
            "dangling_touch_layers": touch_layers,
            "real_dangling": real_dangling,
            "dangling_points": [[it["x"], it["y"]] for it in dangling_items],
            "dangling_items": dangling_items,
            "duplicate_segments": duplicates,
            "self_intersections": self_intersections,
            "closed_ratio": round(closed_contours / total_contours, 4) if total_contours else None,
            "tolerance": round(self.tolerance, 4),
            "limit_hit": bool(self.limit_hit),
        }


def _finite_point(point):
    try:
        return all(math.isfinite(float(v)) for v in point[:2])
    except (TypeError, ValueError):
        return False


def _distance(p1, p2):
    return math.hypot(float(p1[0]) - float(p2[0]), float(p1[1]) - float(p2[1]))


def _point_seg_dist(point, a, b):
    ax, ay = float(a[0]), float(a[1])
    bx, by = float(b[0]), float(b[1])
    px, py = float(point[0]), float(point[1])
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy
    if length2 <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length2))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _same_segment(point, a, b, own_to):
    def eq(u, v):
        return abs(float(u[0]) - float(v[0])) < 1e-6 and abs(float(u[1]) - float(v[1])) < 1e-6
    return (eq(point, a) and eq(own_to, b)) or (eq(point, b) and eq(own_to, a))


def _nearest_other_line(point, segments, own_to, tol):
    """断头点到「除自己那条线」的最近线段距离；超过 tol 返回 None。"""
    best = None
    for segment in segments:
        a, b = segment[0], segment[1]
        if own_to and _same_segment(point, a, b, own_to):
            continue
        d = _point_seg_dist(point, a, b)
        if d <= 1e-9:                      # 端头正好压在别的线上（T 接），常见情况，直接返回
            return 0.0
        if d <= tol and (best is None or d < best):
            best = d
    return round(best, 2) if best is not None else None


def _polyline_points(entity, lwpolyline):
    if lwpolyline:
        try:
            pts = list(entity.vertices_in_wcs())
        except (AttributeError, TypeError, ValueError):
            pts = list(entity.get_points("xy"))
        return [(float(p[0]), float(p[1])) for p in pts if _finite_point(p)]
    try:
        pts = list(entity.points_in_wcs())
    except (AttributeError, TypeError, ValueError):
        pts = [v.dxf.location for v in entity.vertices]
    return [(float(p[0]), float(p[1])) for p in pts if _finite_point(p)]


def _self_intersections(shapes):
    """只对闭合多段线做 shapely 合法性检查；失败时静默跳过，不阻断体检。"""
    if not shapes:
        return 0
    try:
        from shapely.geometry import Polygon
    except Exception:  # noqa: BLE001 -- optional dependency
        return 0
    count = 0
    for points in shapes[:500]:
        if len(points) < 3:
            continue
        try:
            if not Polygon(points).is_valid:
                count += 1
        except (TypeError, ValueError):
            continue
    return count
