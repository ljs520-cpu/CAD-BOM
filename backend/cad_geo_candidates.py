# -*- coding: utf-8 -*-
"""几何 → 「未命名的封闭形状」候选行（待人工确认）。

用户口径（2026-10-31）：
  「让程序把几何变成『这里有 N 个未命名的封闭形状，待人工确认』的候选行」。

和「几何不进 AI 载荷」并不矛盾，两者分工不同：
  · 几何**不能**当识别依据 —— 形状本身没有身份，模型拿着它只能把尺寸安到
    猜出来的名字上（已整体移出载荷）；
  · 几何**可以**做程序侧的确定性登记 —— 图面上确实画着 N 个够大的封闭轮廓时，
    让它们在 BOM 里露脸成「待确认构件」，比整张图 0 行诚实得多
    （0 行时用户分不清「图纸是空的」还是「解析失败了」）。

本模块只登记，不识别：
  · 不猜名称（统一叫「待确认构件NN」）、不猜材质、不猜图号（part_no 留空，
    下游按内部行号处理）、不判自制/外购（make_type 给「自制」只为满足下游枚举，
    真正的判定留给人工）；
  · 不把任何几何喂给模型。
  · 登记后的 VLM 回填由 `cad_geo_candidate_fill` 负责：几何只当行锚点，
    名称/材质等必须来自图面证据（见该模块 docstring）。

启用条件由调用方控制：所有正常取数路径（属性块/明细表/规则/AI 读图）都产不出
部件时才调用；只要已经读出部件，本模块绝不掺和（避免几何噪声混进真 BOM）。

过滤口径（每一道都对应一次实测噪声）：
  · 图框/图幅外框（宽高都 ≥ 图幅 80%，或面积 ≥ 图幅一半）—— 不是部件；
  · 视图框/分区框（面积 ≥ 图幅 30% 且兜住 ≥60% 的质心）—— 不是部件；
  · 碎屑（面积 < 最大部件 2% 或 < 绝对下限）—— 孔/倒角/剖面线/标题栏格子；
  · 同位置重复轮廓 —— 合并成一行（qty 记重复次数）。
全部剔完什么都不剩时返回 []，由调用方维持「0 部件 + 说清原因」的旧行为。
"""

from __future__ import annotations

from common.geom_utils import nearest_label as _nearest_view_name

_FRAME_DIM_RATIO = 0.8          # 宽高都 ≥ 图幅 80% → 图框
_FRAME_AREA_RATIO = 0.5         # 或面积 ≥ 图幅一半 → 图框
_CONTAINER_AREA_RATIO = 0.30    # 视图框/分区框：面积 ≥ 图幅 30%
_CONTAINER_INNER_RATIO = 0.60   # 且兜住 ≥60% 的质心
_FRAGMENT_RATIO = 0.02          # 碎屑：面积 < 最大部件 2%
_MIN_ABS_AREA_MM2 = 2000.0      # 绝对下限（≈45×45mm），更小的形状没有计价意义
_DEFAULT_MAX_ROWS = 12          # 登记上限：再多也是噪声，日志说清总数

# ★ 2026-11-08：视图分组（从图面文字识别视图标题，给候选行打所属视图标签）
# 家具/门窗图常见视图标题：主视图/俯视图/侧视图/剖面图/立面图/平面图/大样图等
_VIEW_TITLE_RE = __import__("re").compile(
    r"(视图|剖[视面图]?|立面|侧面|平面|俯视|仰视|大样|详图|节点|结构图|安装图|装配图|内部结构|正视|后视)")


def _view_seeds_from_texts(texts):
    """从图面文字里识别视图标题 → [(x, y, name)]。"""
    seeds = []
    for t in texts or []:
        s = str(t.get("text") or "").strip()
        p = t.get("pos")
        if not s or not p or len(s) > 10:
            continue
        if _VIEW_TITLE_RE.search(s):
            try:
                seeds.append((float(p[0]), float(p[1]), s))
            except (TypeError, ValueError):
                continue
    return seeds


def _bbox_of(c):
    """轮廓包围盒 → (x0, y0, x1, y1)；缺字段/非法值返回 None。"""
    b = (c or {}).get("bbox")
    if not b or len(b) < 4:
        return None
    try:
        x0, y0, x1, y1 = (float(v) for v in b[:4])
    except (TypeError, ValueError):
        return None
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1, y1


def _area_of(c, bbox):
    try:
        a = float(c.get("area") or 0.0)
    except (TypeError, ValueError):
        a = 0.0
    return a if a > 0 else (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])


def _closed_contours(prepared):
    """只留封闭轮廓。cad_parser 会给 kind；没有 kind 的老数据用 closed_count 前缀。"""
    allc = [c for c in ((prepared or {}).get("contours") or []) if isinstance(c, dict)]
    out = []
    for c in allc:
        kind = str(c.get("kind") or "").strip().lower()
        if kind and kind != "closed":
            continue
        if c.get("is_outline"):
            continue          # cad_geometry 标注的图纸外框/整体轮廓（A12 589m² 曾混进部件）
        if _bbox_of(c) is None:
            continue
        out.append(c)
    if not out:
        n = int((prepared or {}).get("closed_count") or 0)
        if n > 0:
            out = [c for c in allc[:n] if _bbox_of(c) is not None]
    return out


def _norm_frames(product_frames):
    """产品图框归一化：支持 {frame:{x0..}} 与扁平两种写法，缺坐标的丢掉。"""
    out = []
    for f in (product_frames or []):
        if not isinstance(f, dict):
            continue
        fr = f.get("frame") if isinstance(f.get("frame"), dict) else f
        try:
            x0, y0, x1, y1 = (float(fr.get(k)) for k in ("x0", "y0", "x1", "y1"))
        except (TypeError, ValueError):
            continue
        if x1 <= x0 or y1 <= y0:
            continue
        out.append({
            "x0": x0, "y0": y0, "x1": x1, "y1": y1,
            "product_prefix": str(f.get("product_prefix") or f.get("drawing_no") or "").strip(),
            "product_name": str(f.get("product_name") or f.get("name") or "").strip(),
        })
    return out


def _owner_frame(cx, cy, frames):
    """质心所在图框 → 该图框的产品；落在所有图框外时，只有唯一图框才认领。"""
    for f in frames:
        if f["x0"] - 1 <= cx <= f["x1"] + 1 and f["y0"] - 1 <= cy <= f["y1"] + 1:
            return f
    if len(frames) == 1:
        return frames[0]
    return None


def build_candidate_rows(prepared, product_frames=None, max_rows=_DEFAULT_MAX_ROWS,
                         min_area_ratio=_FRAGMENT_RATIO, min_abs_area=_MIN_ABS_AREA_MM2,
                         log=None):
    """封闭轮廓 → 候选行列表（按面积降序，最多 max_rows 行）。

    每行只带**几何事实**：包围盒长宽、面积、周长、所属图框/产品。
    名称固定「待确认构件NN」，材质/图号留空，数量待核对；人工补齐前不参与计价。
    """
    log = log if log is not None else []
    cs = _closed_contours(prepared)
    if not cs:
        return []

    # ★ 2026-11-08：视图分组 —— 从图面文字识别视图标题，给每个候选行打所属视图标签
    # 同一部件在不同视图里有不同轮廓，按视图分组后人工确认和 VLM 回填都更清晰
    view_seeds = _view_seeds_from_texts((prepared or {}).get("texts"))

    # ★ 2026-11-08：尺寸标注→轮廓自动绑定 —— 找落在轮廓边上的尺寸标注
    # 给每个候选行带上已锚定的尺寸列表，VLM 回填时直接用，不用再估读
    dims = [d for d in ((prepared or {}).get("dims") or [])
            if str(d.get("layout") or "Model") == "Model" and d.get("value") is not None]

    # ① 先合并「同位置重复轮廓」（同一形状被重复画了两遍，qty 记次数）——
    #    去重后判图框，避免「三个完全一样的轮廓」被互相撑成图幅大小而全被当图框。
    uniq, seen = [], {}
    for i, c in enumerate(cs):
        b = _bbox_of(c)
        a = _area_of(c, b)
        key = (round(b[0], 1), round(b[1], 1), round(b[2], 1), round(b[3], 1), round(a, 1))
        if key in seen:
            seen[key]["qty"] += 1
            continue
        rec = {"contour": c, "bbox": b, "area": a,
               "perimeter": float(c.get("perimeter") or c.get("length") or 0.0),
               "qty": 1, "_src_index": i}
        seen[key] = rec
        uniq.append(rec)

    xs0 = min(r["bbox"][0] for r in uniq)
    ys0 = min(r["bbox"][1] for r in uniq)
    xs1 = max(r["bbox"][2] for r in uniq)
    ys1 = max(r["bbox"][3] for r in uniq)
    fw, fh = max(xs1 - xs0, 1e-9), max(ys1 - ys0, 1e-9)
    sheet_area = fw * fh

    # ② 图框：宽高都接近图幅，或面积过半。只剩唯一一个封闭轮廓时不判图框 ——
    #    判据没有第二个形状作对照，宁可登记（人工一眼能删）也不悄悄丢成 0 行。
    def _frame_like(r):
        b, a = r["bbox"], r["area"]
        return ((abs(b[2] - b[0]) >= fw * _FRAME_DIM_RATIO
                 and abs(b[3] - b[1]) >= fh * _FRAME_DIM_RATIO)
                or a >= sheet_area * _FRAME_AREA_RATIO)

    pool = [r for r in uniq if not _frame_like(r)]
    n_frame = len(uniq) - len(pool)
    if not pool and len(uniq) == 1:
        pool = list(uniq)
        n_frame -= 1

    # ③ 碎屑：相对最大部件太小（或小于绝对下限）。最大部件够大时永远保留它自己。
    largest = max((r["area"] for r in pool), default=0.0)
    if largest < min_abs_area:
        # 最大形状都不到绝对下限 → 这份图没有成形件可登记（只剩孔/碎线/小格子）
        kept, n_frag = [], len(pool)
    else:
        floor = max(largest * min_area_ratio, min_abs_area)
        kept = [r for r in pool if r["area"] >= floor]
        n_frag = len(pool) - len(kept)

    # ④ 视图框/分区框：面积够大且兜住大多数质心 —— 至少要有 3 个形状（它 + 2 个内部件）
    #    才可能是容器；只剩一两个形状时它自己就是部件。
    n_box = 0
    if len(kept) >= 3:
        cents = [((r["bbox"][0] + r["bbox"][2]) / 2.0,
                  (r["bbox"][1] + r["bbox"][3]) / 2.0) for r in kept]
        final = []
        for r in kept:
            b = r["bbox"]
            if r["area"] >= sheet_area * _CONTAINER_AREA_RATIO:
                inside = sum(1 for (px, py) in cents
                             if b[0] <= px <= b[2] and b[1] <= py <= b[3])
                if inside / float(len(cents)) >= _CONTAINER_INNER_RATIO:
                    n_box += 1
                    continue
            final.append(r)
        kept = final

    kept.sort(key=lambda r: r["area"], reverse=True)
    n_total = len(kept)
    merged = kept[:max(1, int(max_rows))]

    frames = _norm_frames(product_frames)
    rows = []
    for n, r in enumerate(merged):
        x0, y0, x1, y1 = r["bbox"]
        L, W = max(x1 - x0, y1 - y0), min(x1 - x0, y1 - y0)
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        fr = _owner_frame(cx, cy, frames)

        # ★ 2026-11-08：形状粗分类（宽高比 + 形状特征），给 VLM 回填更明确的提示
        # 家具/门窗图的典型形状：矩形板（板材/面板）、长条形型材（线条/杆件）、异形（封边/弯板）
        aspect = (L / W) if W > 1e-6 else 1.0
        if aspect >= 5.0:
            shape_cat = "长条形型材"
            shape_hint = "线条/杆件类，宽长比<1:5，可能是型材/封边条/拉手"
        elif aspect >= 2.0:
            shape_cat = "矩形板（长条形）"
            shape_hint = "长方形板材，宽长比1:2~1:5，可能是侧板/层板/门板"
        elif aspect >= 1.2:
            shape_cat = "矩形板"
            shape_hint = "长方形板材，宽长比接近1:1~1:2，可能是面板/台面/隔板"
        else:
            shape_cat = "矩形板（方形）"
            shape_hint = "接近方形，可能是小板/垫块/连接件"

        # 结合轮廓特征（如果有）
        prof = r["contour"].get("profile") if isinstance(r["contour"].get("profile"), dict) else None
        if prof and prof.get("shape_kind"):
            sk = str(prof["shape_kind"])
            if "circle" in sk.lower() or "round" in sk.lower():
                shape_cat = "圆形/弧形件"
                shape_hint = "带圆弧特征，可能是圆板/弯板/弧形门"
            elif "arc" in sk.lower():
                shape_cat = "弧形件"
                shape_hint = "带圆弧边，可能是弧形板/弯边/圆角板"

        # ★ 2026-11-08：视图分组 —— 给候选行打所属视图标签
        view_name = _nearest_view_name((cx, cy), view_seeds)

        # ★ 2026-11-08：尺寸标注→轮廓绑定 —— 找落在轮廓边上的尺寸标注
        # 简化版：用 bbox 外扩容差，检查 dims 的测量点是否落在轮廓边上
        anchored_dims = []
        if dims:
            _tol = 8.0  # 容差 mm，与 cad_dim_anchor 一致
            for d in dims:
                val = d.get("value")
                if val is None:
                    continue
                # 测量点：defpoint2 / defpoint3（线性标注的两个测量端点）
                p1 = d.get("defpoint2") or d.get("p1")
                p2 = d.get("defpoint3") or d.get("p2")
                if not p1 or not p2 or len(p1) < 2 or len(p2) < 2:
                    continue
                # 检查两个测量点是否都落在轮廓 bbox 边上
                def _on_edge(pt, bb, tol):
                    px, py = float(pt[0]), float(pt[1])
                    x0, y0, x1, y1 = bb
                    if not (x0 - tol <= px <= x1 + tol and y0 - tol <= py <= y1 + tol):
                        return False
                    return abs(px - x0) <= tol or abs(px - x1) <= tol or \
                           abs(py - y0) <= tol or abs(py - y1) <= tol
                if _on_edge(p1, (x0, y0, x1, y1), _tol) and _on_edge(p2, (x0, y0, x1, y1), _tol):
                    anchored_dims.append(round(float(val), 1))

        # ★ 2026-11-08：轮廓→部件类型规则库（13个专家全覆盖版）
        # 按 宽高比 + 厚度线索 + 形状特征 + 视图上下文 推断部件类型提示
        # 覆盖：板式家居/门窗/五金/软体/沙发/床垫/功能椅/卫浴/玻璃/岩板/办公/户外/灯饰
        # 原则：只给线索不猜死，VLM 回填时结合图面文字最终判定

        # 先提取厚度线索（锚定尺寸里最小的那个边，通常是厚度）
        sorted_dims = sorted(anchored_dims) if anchored_dims else []
        thickness_hint = sorted_dims[0] if sorted_dims else None  # 最小边=厚度候选

        # ① 按宽高比粗分大类
        if aspect >= 20.0:
            # 超长条形：灯带/灯条/密封条/套线
            inferred_type = "灯条/密封条/套线"
            type_evidence = "超细长条（宽长比>20:1），常见为灯带/密封条/门窗套线"
            if thickness_hint and thickness_hint < 10:
                inferred_type += "（薄型）"
                type_evidence += "；厚度<10mm → 密封条/灯带/薄线条"
        elif aspect >= 8.0:
            # 长条形型材：门框料/拉手/导轨/滑轨
            inferred_type = "型材/拉手/导轨"
            type_evidence = "长条形型材（宽长比8:1~20:1），常见为门框料/拉手/导轨/滑轨"
            if thickness_hint and thickness_hint < 20:
                inferred_type += "（薄型材）"
                type_evidence += "；厚度<20mm → 封边条/压线/细线条"
            elif thickness_hint and thickness_hint >= 40:
                inferred_type += "（厚型材）"
                type_evidence += "；厚度≥40mm → 门框料/窗框料/承重型材"
        elif aspect >= 4.0:
            # 长条形板：侧板/层板/门板/抽屉面板
            inferred_type = "侧板/层板/门板"
            type_evidence = "长条形板（宽长比4:1~8:1），常见为侧板/层板/门板/抽屉面板"
            if thickness_hint and thickness_hint < 15:
                inferred_type += "（薄板）"
                type_evidence += "；厚度<15mm → 背板/抽屉底板/薄隔板"
            elif thickness_hint and 15 <= thickness_hint <= 25:
                inferred_type += "（标准板厚）"
                type_evidence += "；厚度15~25mm → 板式家居标准板厚（侧板/层板/门板）"
            elif thickness_hint and thickness_hint > 40:
                inferred_type += "（厚板）"
                type_evidence += "；厚度>40mm → 台面/厚隔板/承重板"
        elif aspect >= 2.0:
            # 长方形板：面板/台面/隔板/靠背
            inferred_type = "面板/台面/隔板"
            type_evidence = "长方形板（宽长比2:1~4:1），常见为面板/台面/隔板/靠背"
            if thickness_hint and thickness_hint < 15:
                inferred_type += "（薄板）"
                type_evidence += "；厚度<15mm → 背板/面板/薄隔板"
            elif thickness_hint and 15 <= thickness_hint <= 25:
                inferred_type += "（标准板厚）"
                type_evidence += "；厚度15~25mm → 板式家居标准板厚"
            elif thickness_hint and thickness_hint > 50:
                inferred_type += "（厚台面）"
                type_evidence += "；厚度>50mm → 岩板台面/石材台面/厚桌面"
        elif aspect >= 1.3:
            # 近方形板：桌面/台面板/坐垫/床垫
            inferred_type = "桌面/台面板/坐垫"
            type_evidence = "近方形板（宽长比1.3:1~2:1），常见为桌面/台面板/坐垫/床垫"
            if thickness_hint and thickness_hint < 20:
                inferred_type += "（薄板）"
                type_evidence += "；厚度<20mm → 小面板/垫板/薄台面板"
            elif thickness_hint and 20 <= thickness_hint <= 50:
                inferred_type += "（标准板厚）"
                type_evidence += "；厚度20~50mm → 标准桌面/台面板"
            elif thickness_hint and thickness_hint > 100:
                inferred_type += "（厚软垫）"
                type_evidence += "；厚度>100mm → 坐垫/床垫/软包垫"
        else:
            # 方形小板：垫块/角码/连接件/小门板
            inferred_type = "垫块/连接件/小板"
            type_evidence = "方形小板（宽长比<1.3:1），常见为垫块/角码/连接件/小门板"
            if thickness_hint and thickness_hint < 10:
                inferred_type += "（薄垫片）"
                type_evidence += "；厚度<10mm → 垫片/垫板/薄连接件"
            elif thickness_hint and thickness_hint >= 20:
                inferred_type += "（厚垫块）"
                type_evidence += "；厚度≥20mm → 垫块/角码/厚连接件"

        # ② 结合形状特征（圆弧/异形）细化
        if prof and prof.get("shape_kind"):
            sk = str(prof["shape_kind"]).lower()
            if "circle" in sk or "round" in sk:
                inferred_type = "圆形/弧形件：圆板/弯板/弧形门"
                type_evidence = "带圆弧特征，常见为圆板/弯板/弧形门/圆形台面"
            elif "arc" in sk:
                inferred_type = "弧形件：弧形板/弯边/圆角板"
                type_evidence = "带圆弧边，常见为弧形板/弯边板/圆角面板/软包扶手"

        # ③ 结合视图上下文再细化
        if "剖" in view_name:
            inferred_type += "（剖面）"
            type_evidence += "；剖面视图显示厚度方向 → 结合尺寸推断板厚/型材截面"
        elif "立面" in view_name or "正视" in view_name:
            inferred_type += "（立面）"
            type_evidence += "；立面视图显示正面外形 → 识别部件身份的主要视图"
        elif "俯视" in view_name or "平面" in view_name:
            inferred_type += "（俯视）"
            type_evidence += "；俯视图显示平面布局 → 推断长宽方向尺寸"
        elif "节点" in view_name or "大样" in view_name:
            inferred_type += "（节点大样）"
            type_evidence += "；节点大样图 → 通常是五金/连接件/局部细节放大"

        # ④ 结合尺寸量级再细化（家具典型尺度）
        if L > 2000:
            inferred_type += "（超大件）"
            type_evidence += "；长度>2m → 可能是超长柜体/门窗套/大型台面"
        elif L < 100:
            inferred_type += "（微型件）"
            type_evidence += "；长度<100mm → 可能是小五金/垫片/连接件"

        # ★ 2026-11-08：轮廓质量评分 —— 量化轮廓可信度，人工确认时一眼看出哪些靠谱
        # 指标1：填充率 = 实际面积 / bbox 面积（越接近1越可能是矩形板，越低越异形/噪声）
        bbox_area = L * W
        fill_ratio = (r["area"] / bbox_area) if bbox_area > 0 else 0
        # 指标2：形状因子 = 周长² / (4π×面积)（圆形=1，正方形≈1.27，越细长越大）
        import math
        shape_factor = (r["perimeter"] ** 2) / (4 * math.pi * r["area"]) if r["area"] > 0 else 0
        # 综合质量分（0-100）：矩形板高分，细长/异形低分，极端噪声最低
        quality_score = 100
        if fill_ratio < 0.5:
            quality_score -= 30   # 填充率太低，可能是异形件或噪声
        elif fill_ratio < 0.7:
            quality_score -= 15
        if shape_factor > 5.0:
            quality_score -= 25   # 太细长，可能是线条/装饰线
        elif shape_factor > 3.0:
            quality_score -= 10
        if r["area"] < 5000:
            quality_score -= 20   # 太小，可能是孔/倒角/碎屑
        elif r["area"] < 10000:
            quality_score -= 10
        quality_score = max(0, min(100, quality_score))
        # 噪声标记：质量分 < 40 标记为可疑，人工确认时重点看
        is_suspect = quality_score < 40

        row = {
            "name": "待确认构件%02d" % (n + 1),
            "part_no": "",                       # 不造号：下游按内部行号处理
            "material": "",                      # 不猜材质
            "spec": "%d×%d" % (round(L), round(W)),
            "qty": int(r["qty"]),
            "qty_pending": True,                 # 数量按重复轮廓计数，是线索不是图纸标注
            "unit": "件",
            "category": shape_cat,
            "view": view_name,                   # 所属视图（主视图/俯视图/剖面图等）
            "inferred_type": inferred_type,      # 部件类型推断（规则库，仅作线索）
            "quality_score": quality_score,      # 轮廓质量评分（0-100，越高越可信）
            "is_suspect": is_suspect,            # 可疑轮廓标记（质量分<40）
            "make_type": "自制",                 # 只为满足下游枚举；待人工确认
            "parent": "",
            "processes": [], "procs": [], "features": [],
            "remark": "图面只有几何轮廓、未读出名称/材质/图号 → 按封闭形状登记；"
                      "尺寸为轮廓包围盒（无厚度信息）；形状分类：%s（%s）；所属视图：%s；"
                      "轮廓质量分：%d/100%s；"
                      "名称/材质/数量待人工确认" % (shape_cat, shape_hint, view_name,
                      quality_score, "（可疑）" if is_suspect else ""),
            "geom": {"length": L, "width": W, "area": r["area"],
                     "perimeter": r["perimeter"], "source": "vector",
                     "shape_category": shape_cat, "aspect_ratio": round(aspect, 2),
                     "view": view_name,
                     "anchored_dims": sorted(set(anchored_dims)),
                     "fill_ratio": round(fill_ratio, 2),
                     "shape_factor": round(shape_factor, 2),
                     "quality_score": quality_score},
            "length": L, "width": W,
            "bbox": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)],
            "_src": "geo",
            "_geo_candidate": True,
            "needs_confirm": True,
        }
        if fr:
            if fr.get("product_prefix"):
                row["product"] = fr["product_prefix"]
                row["product_prefix"] = fr["product_prefix"]
                row["product_key"] = fr["product_prefix"]
            if fr.get("product_name"):
                row["product_name"] = fr["product_name"]
        prof = r["contour"].get("profile") if isinstance(r["contour"].get("profile"), dict) else None
        if prof:
            row["profile"] = prof
            row["geom"]["profile"] = prof
            try:
                row["outline_area_m2"] = round(float(prof.get("area_mm2") or 0.0) / 1e6, 6)
            except (TypeError, ValueError):
                pass
            if prof.get("shape_kind"):
                row["shape_kind"] = str(prof.get("shape_kind"))
        rows.append(row)
        log.append("[cad] 几何候选 %s：%.0f×%.0f mm%s%s"
                   % (row["name"], L, W,
                      (" ×%d" % row["qty"]) if row["qty"] > 1 else "",
                      (" → 产品 %s" % (fr.get("product_name") or fr.get("product_prefix")))
                      if fr else "（未落进任何产品图框）"))

    log.append("[cad] 几何候选：封闭轮廓 %d 个 → 剔除图框 %d / 视图框 %d / 碎屑 %d → "
               "登记 %d 个未命名封闭形状%s（只登记几何，不猜名称/材质/图号）"
               % (len(cs), max(n_frame, 0), n_box, n_frag, len(rows),
                  ("（共 %d 个，仅登记最大的前 %d 个）" % (n_total, len(rows)))
                  if n_total > len(rows) else ""))
    return rows
