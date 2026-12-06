"""尺寸标注锚定层（Dimension Anchor Layer）—— 2026-10-24

背景（用户实测事故）：无明细表的家具生产图（如「无锡26040277建发青江悦府2-2-102混油柜单」）
全靠 VLM 从渲染图猜部件尺寸，结果「尺寸没对上、数量都对不上」：产品外廓当部件
（整柜 976×585 被当成侧板）、维度串台（抽侧板拿到抽面高 164）、漏件（台面板/抽屉框没有）。

根因不是「拿不到尺寸值」——实测该图 41 个 DIMENSION 的 actual_measurement 全部有值，
而是 **值与几何是分离的**：旧链路把全图 41 个值汇成一锅粥（dimensions_mm 扁平串），
模型根本不知道 976 量的是谁、585 属于哪块板；轮廓绑定（_bind_annotations）又用错了
测量点（defpoint 是尺寸线经过点，不是测量点；DXF 规范里线性标注的两个测量点是
13 组 defpoint2 与 14 组 defpoint3），109 个轮廓只绑上 11 个且噪声极大。

本模块把「确定性尺寸证据」升级为**带空间锚定的结构化清单**：
  ① 每个 DIMENSION：值 + 方向（H/V/斜）+ 两个测量点坐标 + 所在视图；
  ② 每个闭合轮廓（候选面板）：bbox 尺寸 + 所在视图 + 锚定到它的标注值 + 同视图重复数；
  ③ 全图值池（值×次数，带方向）——模型填 spec 的权威取值域。
判定规则：一个标注的两个测量点都落在某个闭合轮廓的边上（含角，容差 EDGE_TOL_MM）
→ 该标注量的就是那块板；两个点分别落在不同轮廓 → 跨件总尺寸，只进值池不绑面板。

下游消费（backend/cad_ai.py）：payload["dimension_anchors"] + 提示词铁律
「部件尺寸必须取自锚定清单」；以及 business_logic/biz_cad_recognize._cad_parts_from_ai
的后校验（最大尺寸数在锚定值池里找不到出处 → size_check 需复核）。

性能：均匀网格索引（面板按 bbox 投格、标注按测量点查格），O(面板+标注) 而非 O(×)；
实测 12718 轮廓 / 774 标注的装配图也在百毫秒级。任何一步异常都返回 None（优雅降级，
不影响主解析链路）。
"""

import math
import re

from backend.cad_dim_chain import is_linear_dimension
from common.geom_utils import nearest_label as _nearest_view

# 测量点贴边判定容差（mm）。图纸坐标是 mm 原生单位。
# ★ 2026-10-24 实测调优（无锡26040277）：4mm 会漏掉「测量点落在板角外 5mm」的真实
#   标注——立面图 926 标注的 p1 在 926×18 板上沿外 5.2mm、横剖图 532 标注的 p2 在
#   18×527 侧板上沿外 5mm（LibreDWG 对斜标注/短边标注的测量点外扩）。放到 8mm：
#   仍远小于任何真实板厚（最小板厚 9），且要求两个测量点都贴在**同一**面板上，
#   邻板场景下 both≥2 自然不绑（安全失效），不会误绑。
EDGE_TOL_MM = 8.0

# 面板去重/聚合的尺寸相等容差（mm）—— 同一块板在不同视图的 bbox 有 ±0.5mm 抖动
SIZE_EQ_MM = 1.0

# 面板清单上限（ payload 体积控制）：锚定面板优先，其次按面积降序。
# ⚠ 实测教训：40 会把 18×527 侧板（面积 9486，109 个轮廓里排 ~52 位）挤出清单，
#   而侧板是家具柜类量最大的部件之一 → 调到 60（payload 仍 < 4KB）。
MAX_PANELS = 60

# 值池条目上限
MAX_POOL = 60

# 板件尺度帽（mm）：单板最大边超过此值 → 墙体/图框级轮廓，不进提示词面板清单。
# 依据：板式家居柜类单板通常 <1500（本例产品最大件 976）；墙体闭合轮廓
# （25×2390、455×2372）会挤占清单名额、诱导模型把墙宽当地柜尺寸。
# ⚠ 只过滤提示词清单；后校验值池仍含其分量（「图纸里有没有这个数」不受限量影响）。
PART_DIM_CAP = 1500.0

# 门单/门洞类图纸放宽帽（mm）——2026-10-26 无锡26040271 混油门单实测：
#   门类真部件全部超柜单尺度帽（门扇 2330×790、套板 2390×140、套线 40×2390），
#   60 块进清单面板全是剖图碎件 → 模型只能凭值池猜规格（门扇厚 50 被猜成 40、
#   套板厚度编成 18）。门单判定依据是 DIMENSION 的 text 覆写带「门扇高/套板厚」
#   等标签（确定性证据，实测该图 3 条：门扇高2330/套板厚140/套板高2365）。
#   命中后尺度帽放宽到 DOOR_SHEET_CAP，但放宽段只收「已被标注锚定 + 最小边 ≥30」
#   的面板——墙体细条（25×2390）锚不上或太薄，不进清单。
DOOR_SHEET_CAP = 2700.0

# DIMENSION text 覆写里的构件标签（如「门扇高<>」「套板厚<>」）。
# 命中即认定门洞类图纸（确定性证据），并把 label+value 作为 authoritative 证据喂模型。
_DIM_LABEL_RE = re.compile(r"(门扇高|门扇宽|门扇厚|扇厚|扇宽|扇高|套板厚|套板高|套线宽|套线厚|门框|垭口)")

# 视图标题文字特征（中文家具图惯例；命中即作为视图分区种子）。
# ⚠ 裸「剖」必须有：家具图剖面标题常写「横剖图/竖剖图/纵剖图」，旧枚举只有
#   「剖视/剖面」，导致该图 4 个视图只识别出 2 个（横剖图/竖剖图被漏掉）。
_VIEW_TITLE_RE = re.compile(
    r"(视图|剖[视面图]?|立面|侧面|平面|俯视|仰视|大样|详图|节点|结构图|安装图|装配图|内部结构)")

# 明显不是家具部件的巨型轮廓（图纸外框/建筑墙线）：超过此尺度的面板直接不进清单
_MAX_PANEL_DIM = 6000.0

# 碎屑面板（面积下限 mm²）
_MIN_PANEL_AREA = 50.0


def _r(v, nd=1):
    try:
        return round(float(v), nd)
    except Exception:                                    # noqa: BLE001
        return 0.0


def _on_panel_edge(pt, bb, tol=EDGE_TOL_MM):
    """点 pt 是否落在面板 bb 的某条边上（含角点）。返回命中边列表或 None。"""
    if not pt or not bb or len(bb) != 4:
        return None
    x, y = pt[0], pt[1]
    x0, y0, x1, y1 = bb
    if not (x0 - tol <= x <= x1 + tol and y0 - tol <= y <= y1 + tol):
        return None
    edges = []
    if abs(x - x0) <= tol or abs(x - x1) <= tol:
        edges.append("v")
    if abs(y - y0) <= tol or abs(y - y1) <= tol:
        edges.append("h")
    return edges or None


def _direction_of(val, p1, p2):
    """由「值 vs 测量点位移」判标注方向：H=水平量 / V=垂直量 / 斜=对齐标注。"""
    if not p1 or not p2:
        return ""
    dx = abs(p2[0] - p1[0])
    dy = abs(p2[1] - p1[1])
    try:
        v = float(val)
    except (TypeError, ValueError):
        return "斜"
    if abs(v - dx) <= max(1.0, v * 0.02):
        return "H"
    if abs(v - dy) <= max(1.0, v * 0.02):
        return "V"
    return "斜"


def _view_seeds(texts):
    """视图标题种子：[(x, y, name)]。无标题 → 空（调用方退化单视图）。"""
    seeds = []
    for t in texts or []:
        s = str(t.get("text") or "").strip()
        p = t.get("pos")
        if not s or not p or len(s) > 10:
            continue
        if _VIEW_TITLE_RE.search(s):
            seeds.append((float(p[0]), float(p[1]), s))
    return seeds


def _uniform_index(panels, cell):
    """面板按 bbox 外扩一格投进均匀网格 → {cell_key: [panel_idx,...]}。

    为什么不用 shapely STRtree：这里只做「点是否在 bbox 边上」的粗查，
    dict 网格零依赖、O(n)；且与 _bind_annotations 的网格是同一种思路
    （那边按 Q=最大搜索半径投格，这里按固定 cell，粗查超集由调用方精判）。
    """
    grid = {}
    for i, p in enumerate(panels):
        x0, y0, x1, y1 = p["bbox"]
        for cx in range(int(math.floor(x0 / cell)), int(math.floor(x1 / cell)) + 1):
            for cy in range(int(math.floor(y0 / cell)), int(math.floor(y1 / cell)) + 1):
                grid.setdefault((cx, cy), []).append(i)
    return grid


def _panels_at_point(pt, grid, cell, panels):
    """点 pt 所在格及 3×3 邻格里，边能贴上 pt 的面板下标集合。"""
    out = set()
    if not pt:
        return out
    cx, cy = int(math.floor(pt[0] / cell)), int(math.floor(pt[1] / cell))
    for ddx in (-1, 0, 1):
        for ddy in (-1, 0, 1):
            for pi in grid.get((cx + ddx, cy + ddy), ()):
                if _on_panel_edge(pt, panels[pi]["bbox"]):
                    out.add(pi)
    return out


def build_dim_anchors(prepared):
    """从 layer2 prepared 构建尺寸锚定证据 → dict（无尺寸标注/异常 → None）。

    返回结构：
    {
      "panel_total": int,                # 进入清单的面板数（去重聚合后）
      "panels": [                        # 按「锚定优先 → repeat 降序 → 面积降序」
          {"size_mm": [w, h], "repeat": n, "view": 视图名,
           "dims": [锚定值...], "pos": [cx, cy], "anchored": bool}
      ],
      "dim_values": "976H×2,951H×2,...", # 全图标注值池（带方向与重复数，降序）
      "panel_dims": "527×2,878,500×2,...", # 全图面板实测分量池（bbox 边长，可组合值域）
      "views": [视图名...],
      "value_set": {数值: 次数},          # 供后校验做成员判定（不進 prompt）
      "panel_sizes": [[w,h],...],        # 供后校验做面板命中判定（不进 prompt）
    }

    ★ 2026-11-19：`panel_specs`（跨视图共享分量合并推断）已删除。
      产品/板件尺寸统一走 backend.cad_product_dims 的「标注值 + CAD 坐标」
      口径：先算产品三视图尺寸，再按角色算板件；不在锚定层拼规格。
    """
    try:
        contours = [c for c in (prepared.get("contours") or [])
                    if c.get("kind") == "closed" and c.get("bbox")]
        dims = [d for d in (prepared.get("dims") or [])
                if str(d.get("layout") or "Model") == "Model" and is_linear_dimension(d)]
        texts = prepared.get("texts") or []
        if not contours or not dims:
            return None
        if not any(d.get("value") is not None for d in dims):
            return None                      # 一个值都没有 → 锚定无意义，别污染 payload

        # —— 带标签尺寸（text 覆写如「门扇高<>」）→ 门洞类图纸判定 + 权威证据 ——
        labeled_dims = []
        _lab_seen = set()
        for d in dims:
            _t = str(d.get("text") or "")
            _m = _DIM_LABEL_RE.search(_t)
            if not _m:
                continue
            try:
                _lv = float(d.get("value"))
            except (TypeError, ValueError):
                continue
            _lk = (_m.group(1), _r(_lv))
            if _lk in _lab_seen:
                continue
            _lab_seen.add(_lk)
            labeled_dims.append({"label": _m.group(1), "value": _r(_lv)})

        # —— 面板粗筛：剔碎屑 + 剔图纸级巨物 + 剔「包住大半面板」的图框 ——
        cand = []
        for c in contours:
            w = float(c.get("width") or (c["bbox"][2] - c["bbox"][0]))
            h = float(c.get("height") or (c["bbox"][3] - c["bbox"][1]))
            area = float(c.get("area") or 0.0)
            if max(w, h) > _MAX_PANEL_DIM or area < _MIN_PANEL_AREA:
                continue
            cand.append(c)
        if not cand:
            return None
        centroids = [(c.get("centroid") or
                      [(c["bbox"][0] + c["bbox"][2]) / 2.0,
                       (c["bbox"][1] + c["bbox"][3]) / 2.0]) for c in cand]
        # 图框判据（与 _cad_filter_frames 同口径）：bbox 内质心占比 ≥ 40% → 图框/视图边框
        big = sorted(range(len(cand)),
                     key=lambda i: -float(cand[i].get("area") or 0))[:20]
        frame_idx = set()
        for i in big:
            x0, y0, x1, y1 = cand[i]["bbox"]
            inside = sum(1 for (cx, cy) in centroids
                         if x0 <= cx <= x1 and y0 <= cy <= y1)
            if inside >= len(centroids) * 0.4:
                frame_idx.add(i)
        panels = [c for i, c in enumerate(cand) if i not in frame_idx]
        if not panels:
            return None

        # —— 网格索引（cell = 全图跨度的 1/64，至少 50mm）——
        allx = [v for p in panels for v in (p["bbox"][0], p["bbox"][2])]
        ally = [v for p in panels for v in (p["bbox"][1], p["bbox"][3])]
        span = max((max(allx) - min(allx)) if allx else 0,
                   (max(ally) - min(ally)) if ally else 0, 1.0)
        cell = max(span / 64.0, 50.0)
        grid = _uniform_index(panels, cell)

        seeds = _view_seeds(texts)
        views_seen = []

        # —— ① 每个 dim：值 / 方向 / 视图 / 锚定面板 ——
        pool = {}          # (值, 方向) → 次数
        value_set = {}     # 值 → 次数（后校验用）
        anchored_dims = {} # panel_idx → [值,...]
        n_anchored = 0
        for d in dims:
            val = d.get("value")
            p1 = d.get("defpoint2") or d.get("defpoint")
            p2 = d.get("defpoint3")
            if val is None or not p1 or not p2:
                continue
            try:
                fv = float(val)
            except (TypeError, ValueError):
                # 半径/直径等非数值显示值（R50）：只进值池文本，不参与几何锚定
                _pool_add(pool, str(val).strip(), "")
                continue
            # 退化点（LibreDWG 对半径标注的 defpoint3 常给 (0,0)）→ 跳过几何锚定
            if abs(p2[0]) < 1e-6 and abs(p2[1]) < 1e-6:
                _pool_add(pool, fv, "")
                continue
            direction = _direction_of(fv, p1, p2)
            _pool_add(pool, fv, direction)
            value_set[fv] = value_set.get(fv, 0) + 1
            # 锚定：两个测量点都贴在**同一个**面板的边上（交集）。
            # 点若在某面板边上，必落在其 bbox 内 → 该面板必然被索引在点所在格
            # （及邻格，容差 4mm 可能探出格外），查 3×3 邻格即完备，无需全扫。
            s1 = _panels_at_point(p1, grid, cell, panels)
            s2 = _panels_at_point(p2, grid, cell, panels)
            both = s1 & s2
            if len(both) == 1:
                pi = next(iter(both))
                anchored_dims.setdefault(pi, []).append(fv)
                n_anchored += 1

        # —— ② 面板聚合：同视图 + 同尺寸 → repeat；记录锚定值 ——
        groups = {}
        for i, p in enumerate(panels):
            bb = p["bbox"]
            w, h = _r(bb[2] - bb[0]), _r(bb[3] - bb[1])
            view = _nearest_view([(bb[0] + bb[2]) / 2.0, (bb[1] + bb[3]) / 2.0], seeds)
            if view not in views_seen:
                views_seen.append(view)
            key = (view, round(w / SIZE_EQ_MM), round(h / SIZE_EQ_MM))
            # ★ 2026-11-26：聚合组带上该组轮廓附近的标注文字（件名证据）。
            #   此前 panels 只有 size_mm/dims/pos，件名在这层被丢掉，下游无法把
            #   「标注值」和「BOM 行」按件名对上；texts 只做证据，不改任何取值口径。
            _p_texts = []
            for _t in (p.get("texts") or []):
                _s = str(_t).strip()
                if _s and _s not in _p_texts:
                    _p_texts.append(_s[:60])
                if len(_p_texts) >= 6:
                    break
            g = groups.get(key)
            if g is None:
                groups[key] = {"size_mm": [w, h], "repeat": 1, "view": view,
                               "dims": sorted(set(_r(v) for v in anchored_dims.get(i, []))),
                               "pos": [_r((bb[0] + bb[2]) / 2.0), _r((bb[1] + bb[3]) / 2.0)],
                               "texts": _p_texts,
                               "area": float(p.get("area") or 0.0)}
            else:
                g["repeat"] += 1
                for _s in _p_texts:
                    if _s not in g.get("texts", []) and len(g.get("texts", [])) < 12:
                        g.setdefault("texts", []).append(_s)
                for v in anchored_dims.get(i, []):
                    rv = _r(v)
                    if rv not in g["dims"]:
                        g["dims"].append(rv)
                g["dims"].sort()
        out_panels = list(groups.values())
        for g in out_panels:
            g["anchored"] = bool(g["dims"])
        # 排序：锚定优先 → repeat 降序 → 面积降序
        out_panels.sort(key=lambda g: (not g["anchored"], -g["repeat"], -g["area"]))
        # 板件尺度帽：墙体/图框级面板（>1500mm）不进提示词清单——
        # 只过滤清单，value_set 仍含其分量（后校验「有没有出处」不受限量影响）
        # ★ 门单适配：带标签尺寸（门扇高/套板厚…）→ 门洞类图纸，放宽到 DOOR_SHEET_CAP；
        #   放宽段只收「已锚定 + 最小边 ≥30mm」的真部件（门扇 2330×790、套板 2390×140），
        #   墙体细条（25×2390）与图框仍被挡住。
        _cap = DOOR_SHEET_CAP if labeled_dims else PART_DIM_CAP
        _kept = []
        for g in out_panels:
            _mx, _mn = max(g["size_mm"]), min(g["size_mm"])
            if _mx <= PART_DIM_CAP:
                _kept.append(g)
            elif labeled_dims and g.get("dims") and _mx <= _cap and _mn >= 30.0:
                _kept.append(g)
        out_panels = _kept
        out_panels = out_panels[:MAX_PANELS]
        for g in out_panels:
            g.pop("area", None)

        # —— ③ 后校验值池 + 提示词分量池补「面板实测维度」——
        # 轮廓 bbox 是确定性量测，与 DIMENSION 标注值同为「有出处」：侧板 527、
        # 抽屉框 878、台面板 167 都是某块真实面板的实测边，不是无出处编造。
        # 用 groups（尺度帽前全集）而非 out_panels：prompt 清单限量不影响
        # 「图纸里有没有这个数」的判定——被截掉的面板同样是图纸证据。
        pdim = {}          # 面板实测分量 → 次数（喂模型的可组合值域）
        for g in groups.values():
            for v in g["size_mm"]:
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    continue
                value_set[fv] = value_set.get(fv, 0) + int(g.get("repeat") or 1)
                iv = int(fv) if fv == int(fv) else fv
                pdim[iv] = pdim.get(iv, 0) + int(g.get("repeat") or 1)

        if not views_seen:
            views_seen = ["全图"]

        # ★ 2026-11-19：跨视图共享分量合并（infer_panel_specs）已删除。
        #   尺寸不再在锚定层拼装，统一由 cad_product_dims 按标注值+坐标求产品，
        #   再按角色算板件。这里只保留几何锚定证据。

        return {
            "panel_total": len(out_panels),
            "panels": out_panels,
            "dim_values": _format_pool(pool),
            "panel_dims": _format_pdims(pdim),
            "views": views_seen,
            "dim_anchored_count": n_anchored,
            "value_set": value_set,
            "panel_sizes": [list(g["size_mm"]) for g in out_panels],
            "labeled_dims": labeled_dims,
            "door_sheet": bool(labeled_dims),
        }
    except Exception:                                          # noqa: BLE001
        # 锚定层是增强项，任何异常都不许拖垮主解析
        return None


def _pool_add(pool, val, direction):
    """值池计数：数值按 int 化（976.0 → 976）合并，方向不同分开计。"""
    if isinstance(val, float) and val == int(val):
        val = int(val)
    key = (val, direction or "")
    pool[key] = pool.get(key, 0) + 1


def _format_pool(pool):
    """值池 → "976H×2,951H×2,585V×2,...,R50" 紧凑串（降序，数值在前）。"""
    def _sk(kv):
        v = kv[0]
        return (-(v if isinstance(v, (int, float)) else 0), str(v))
    items = sorted(pool.items(), key=_sk)[:MAX_POOL]
    parts = []
    for (v, direction), n in items:
        tag = "%s%s" % (v, direction) if direction else str(v)
        parts.append("%s×%d" % (tag, n) if n > 1 else tag)
    return ", ".join(parts)


def _format_pdims(pdim):
    """面板实测分量池 → "527×2,878,500×2,..." 紧凑串（降序）。

    与 dim_values 的分工：dim_values 是**图纸标注**（带方向），panel_dims 是
    **轮廓实测**（polygonize bbox 分量）。模型的 spec 组合值域 = 两者并集——
    侧板高 527、抽屉框深 878 这类只出现在面板实测里的值由此可组合。
    """
    items = sorted(pdim.items(), key=lambda kv: -kv[0])[:MAX_POOL]
    parts = []
    for v, n in items:
        parts.append("%s×%d" % (v, n) if n > 1 else str(v))
    return ", ".join(str(p) for p in parts)


# ==========================================================================
# 规格推断已删除（2026-11-19）
# ==========================================================================
# 旧实现：infer_panel_specs（跨视图共享分量合并面板三维规格）。
# 删除原因：用户口径要求尺寸统一按「标注值 + CAD 坐标」——先产品三视图尺寸，
# 再按部件角色算板件；跨视图拼分量是另一套口径，必须删掉，避免两套规格并存。
# 现在产品/板件尺寸唯一入口：backend.cad_product_dims → common.panel_roles。


def _i(v):
    return str(int(v)) if float(v) == int(float(v)) else str(v)

def anchor_prompt_payload(anchors):
    """锚定证据 → 喂模型的紧凑 payload（体积控制：面板≤60、值池≤60）。"""
    if not anchors:
        return None
    panels = []
    for g in (anchors.get("panels") or []):
        row = {"size_mm": [int(v) if float(v) == int(v) else v for v in g["size_mm"]],
               "repeat": g.get("repeat") or 1,
               "view": g.get("view") or "全图"}
        if g.get("dims"):
            row["dims"] = [int(v) if float(v) == int(v) else v for v in g["dims"]]
        if g.get("pos"):
            row["pos"] = g["pos"]
        panels.append(row)
    out = {
        "panel_total": len(panels),
        "panels": panels,
        "dim_values": anchors.get("dim_values") or "",
        "panel_dims": anchors.get("panel_dims") or "",
        "views": anchors.get("views") or [],
        "dim_anchored_count": anchors.get("dim_anchored_count") or 0,
    }
    # labeled_dims（门单权威标签尺寸，如 门扇高=2330）：旧 anchors 无此键时不进 payload
    _lab = anchors.get("labeled_dims") or []
    if _lab:
        out["labeled_dims"] = _lab
    return out


# ★ 2026-11-16：DIM_ANCHOR_RULES（1,707 字符的「尺寸锚定铁律」提示词）已删除。
#   理由：dimension_anchors 自 2026-10-31 起按用户口径「几何是干扰项」不再进 AI 载荷，
#   提示词却还在教模型「以它的面板 size_mm 与 dim_values 为准」——模型找不到该字段就会
#   自己编尺寸；且全仓库已无任何调用点（grep 仅命中定义处）。
#   几何仍然照旧由程序侧用（build_dim_anchors / flag_parts_against_anchors），
#   只是不再作为模型判断依据。



# ==========================================================================
# 后校验：AI 产出的行 vs 锚定证据
# ==========================================================================

_SPEC_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def _spec_numbers(spec):
    """从 spec 串抽数值（"149*527*18" → [149.0, 527.0, 18.0]）。"""
    out = []
    for m in _SPEC_NUM_RE.finditer(str(spec or "")):
        try:
            out.append(float(m.group(0)))
        except ValueError:
            continue
    return out


def check_part_against_anchors(part, anchors, tol=0.6):
    """单行后校验 → (需复核?, 说明)。纯计算，不碰库。

    判据（只标「有证据表明对不上」的行，宁缺勿滥）：
      ① 最大尺寸数在锚定值池（图纸标注值 ∪ 面板实测维度）里找不到出处 → 需复核
         （该图既无标注也无轮廓覆盖此件，典型是拆单推导值如 848=878-2×15，
         或模型编错的数）；
      ② 尺寸与某锚定面板一致但该面板 repeat>1 而本行 qty=1 → 提示核对数量（软提示）。
    """
    if not anchors:
        return (False, "")
    nums = _spec_numbers(part.get("spec"))
    if not nums:
        return (False, "")
    pool = anchors.get("value_set") or {}
    sizes = anchors.get("panel_sizes") or []
    biggest = max(nums)
    in_pool = any(abs(biggest - v) <= tol for v in pool)
    if not in_pool:
        near = sorted({int(v) if float(v) == int(v) else v for v in pool},
                      key=lambda v: -float(v))[:12]
        return (True, "尺寸 %g 在图纸标注与轮廓实测中均无出处（图纸依据值：%s）→ "
                      "可能是拆单推导值或模型误读，请人工核对"
                      % (biggest, ", ".join(str(v) for v in near)))
    # ② 数量软提示：与 repeat>1 的面板同尺寸但 qty=1
    top2 = sorted(nums, reverse=True)[:2]
    try:
        qty = int(part.get("qty") or part.get("usage") or 1)
    except (TypeError, ValueError):
        qty = 1
    for pw, ph in sizes:
        ps = sorted([float(pw), float(ph)], reverse=True)
        if len(ps) == 2 and all(abs(a - b) <= 1.0 for a, b in zip(top2, ps)):
            # 找到同尺寸面板：查它的 repeat
            for g in (anchors.get("panels") or []):
                gs = sorted([float(v) for v in g.get("size_mm") or []], reverse=True)
                if len(gs) == 2 and all(abs(a - b) <= 1.0 for a, b in zip(top2, gs)) \
                        and (g.get("repeat") or 1) > 1 and qty == 1:
                    return (False, "该尺寸面板在「%s」视图重复 %d 次，本行数量为 1，请核对"
                            % (g.get("view") or "全图", g["repeat"]))
            break
    return (False, "")


def flag_parts_against_anchors(parts, anchors, log=None):
    """批量后校验：把「最大尺寸无出处」的行标 size_check=需复核。返回标记行数。"""
    if not anchors or not parts:
        return 0
    n = 0
    for p in parts:
        if not isinstance(p, dict):
            continue
        try:
            bad, note = check_part_against_anchors(p, anchors)
        except Exception:                                    # noqa: BLE001
            continue
        if bad:
            p["size_check"] = "需复核"
            p["size_check_note"] = note
            n += 1
        elif note and not p.get("size_check"):
            # 软提示只进 note，不占 size_check 位（那个位留给同族离群等硬伤）
            p["dim_anchor_note"] = note
    if n and log is not None:
        log.append("[cad] 尺寸锚定后校验：%d 行最大尺寸在图纸标注中无出处 → 已标「需复核」"
                   % n)
    return n
