# -*- coding: utf-8 -*-
"""按【标注值 + CAD 底层坐标】求产品三视图尺寸（唯一实现处）。

模块位置：backend/cad_product_dims.py（与 cad_dim_chain 同层，纯几何/标注，
不依赖业务层；business_logic 的柜体展开与融合步都从这里取产品尺寸）。

## 口径（2026-11-19 用户）

    · 尺寸不从柜型默认值猜、不从像素/包围盒反推；
    · 每条标注都带测量点坐标（defpoint2/defpoint3）与投影轴（angle），
      先把标注聚成共线尺寸链（backend.cad_dim_chain.build_chains）；
    · **先算产品**：一条柜宽链的每个「柜宽」分段 = 一个产品（柜体）的 W；
      该分段 x 区间内的垂直链 = 产品 H；平面图同一 x 区间的垂直链 = 产品 D；
    · **再算板件**：产品尺寸交给 common.panel_roles.pick_lwh 按角色取三视图封闭边，
      不在这里做任何板件尺寸推断。

## 为什么按 x 区间匹配

亚振这类厨房图把「平面图」画在「立面图」正上方，两视图共用同一 x 坐标：
    · 平面上量柜宽（W），立面上量柜高（H），平面上前后的垂直标注量进深（D）。
同一 x 区间 = 同一个柜体，这是 CAD 底层坐标给出的确定性对应关系，
比「按数值最近」「跨视图拼分量」可靠。

本模块只产出证据，不写库、不改图；任何一项对不上就留空（调用方按缺口处理）。
"""
from __future__ import annotations

import logging
import re

from common.drawing_views import canonical_view, VIEWS
from common.num_parse import to_float as _num

from backend.cad_dim_chain import build_chains

_log = logging.getLogger(__name__)

# 兜底视图别名：`common.drawing_views` 已覆盖正/侧/俯视全部常用写法，
# 这里只补该模块没列、但家具图常见的「仰视」。
# ★ 2026-12-02 用户口径：剖面/侧切/平切 都是「看内部结构」，不提供长宽高。
#   旧兜底 ("剖面", "side") 会让剖切面被当成侧视图去取高+深，分区错位；
#   已删除，剖面统一由 canonical_view 归 section。
_EXTRA_VIEW_ROLE = (("仰视", "plan"),)

# 柜宽分段的合理区间（mm）。小于 150 是抽屉/门缝分格，大于 1400 是整墙/超宽台面，
# 都不当一个独立柜体产品；这两条只做「是不是柜」的物理筛，不参与尺寸计算。
BODY_MIN_MM = 150.0
BODY_MAX_MM = 1400.0
# ★ 2026-11-23：单个柜段的宽度上限 1400 不适用于**整柜总宽**。实测 test002 主柜
#   总宽标注 1500（4 门柜 18/723/18/723/18），按 1400 上限直接被判成非柜体 →
#   产品尺寸整条链断在第一步。整柜总宽另给上限 2400（双门衣柜/餐边柜实测 1500~2200），
#   单段 `_bodies` 仍按 BODY_MAX_MM 判，避免把总宽当单段。
GROUP_MAX_MM = 2400.0

# 同 x 区间的匹配容差（mm）。标注线画在柜体边缘，柜宽段端点也在边缘；
# 20mm 足够吸收图面绘制误差，又不会把相邻柜的标注拉进来。
X_TOL_MM = 20.0

# 柜宽段 → 产品记录的宽度容差（mm）：标注取整误差 1mm 内算同一个柜。
SEG_WIDTH_TOL_MM = 1.0

# 高/深标注的合理区间（mm）：低于 80 是板厚/门缝，高于 2600 是全屋标尺。
DIM_MIN_MM = 80.0
DIM_MAX_MM = 2600.0

# 进深标注的合理区间（mm）：100 是踢脚高、300 是吊柜薄身，250 以下不当进深。
DEPTH_MIN_MM = 250.0
DEPTH_MAX_MM = 1200.0


def _round(v, nd=2):
    x = _num(v)
    return round(x, nd) if x is not None else None


def view_role(text):
    """视图标题 → front / side / plan；认不出返回 None。

    视图词表统一走 `common.drawing_views.canonical_view`（全仓唯一真源），
    只对家具图多出的「剖面 / 仰视」做兜底；不再维护第二份别名表。

    ★ 2026-12-02：canonical_view 新增了 section(剖面) / detail(大样) 两类非投影视图，
      这里必须过滤回三视图 —— 本函数的下游是「按视图分带取封闭边」，剖面/大样
      不提供长宽高，混进来会让图面分区错位。剖面/侧切/平切一律不回流三视图。
    """
    s = str(text or "")
    role = canonical_view(s)
    if role in VIEWS:
        return role
    for kw, extra in _EXTRA_VIEW_ROLE:
        if kw in s:
            return extra
    return None


def series_of(text):
    """标题 → 产品系列号（A/B/C…）；认不出返回空串。

    「厨房A立面图」「01A立面」「C 侧剖图」都取字母；没有字母的标题靠图框归并。
    """
    s = str(text or "")
    m = re.search(r"(?:厨房)?\s*([A-Za-z])\s*(?:立面|平面|侧剖|侧视|剖面|俯视)", s)
    return m.group(1).upper() if m else ""


def _inside(f, p, pad=0.0):
    if not p:
        return False
    try:
        return (float(f["x0"]) - pad <= float(p[0]) <= float(f["x1"]) + pad
                and float(f["y0"]) - pad <= float(p[1]) <= float(f["y1"]) + pad)
    except (KeyError, TypeError, ValueError):
        return False


def _frame_titles(texts, frame):
    """图框内的视图标题 → [(y, role, series, text)]。"""
    out = []
    for t in texts or []:
        if not isinstance(t, dict) or not _inside(frame, t.get("pos")):
            continue
        s = str(t.get("text") or "").strip()
        role = view_role(s)
        if role and len(s) <= 20:
            out.append((float(t["pos"][1]), role, series_of(s), s))
    out.sort()
    return out


def _plan_cut(titles):
    """平面视图片区的 y 分界：平面标题通常画在平面图上方。

    取所有平面标题 y 的最小值再减 60mm —— 平面图的几何在其标题下方；
    立面图的几何在平面标题之上不会越过这条线（亚振实测：立面最高 10647、
    平面标题 11411、平面几何 11702）。
    """
    ys = [y for y, role, _s, _t in titles if role == "plan"]
    return (min(ys) - 60.0) if ys else None


def _in_plan(y, cut):
    return bool(cut is not None and y is not None and float(y) >= cut)


def _chain_mid_y(chain):
    """垂直链在图面的 y 中心（链分段是 y 坐标）；水平链返回 base（y）。"""
    if chain.get("axis") == 90:
        ys = [(float(s["lo"]) + float(s["hi"])) / 2.0
              for s in chain.get("segs") or []]
        return (sum(ys) / len(ys)) if ys else None
    return _num(chain.get("base"))


def _bodies(chain):
    """链里的柜宽分段（值 + 坐标区间）。"""
    out = []
    for s in chain.get("segs") or []:
        v = _num(s.get("value"))
        if v is None or not (BODY_MIN_MM <= v <= BODY_MAX_MM):
            continue
        lo, hi = _num(s.get("lo")), _num(s.get("hi"))
        if lo is None or hi is None:
            continue
        out.append({"value": v, "lo": min(lo, hi), "hi": max(lo, hi)})
    return out


def _vertical_candidates(chains, frame_idx, lo, hi, want_plan, cut, x_pad=X_TOL_MM):
    """同 x 区间内的垂直链（span 即该方向的标注总跨度）。

    x_pad 默认 20mm（标注线贴柜边）；求柜高时放宽到 400mm —— 高柜的
    总高标注常画在柜体左右侧板外沿，离柜宽分段端点有 100~300mm，
    仍小于一个柜宽，不会串到隔壁柜。深标注保持 20mm（平面图同 x 对齐）。
    """
    out = []
    for ch in chains:
        if ch.get("frame_idx") != frame_idx or ch.get("axis") != 90:
            continue
        base = _num(ch.get("base"))
        if base is None or not (lo - x_pad <= base <= hi + x_pad):
            continue
        if _in_plan(_chain_mid_y(ch), cut) != want_plan:
            continue
        span = _num(ch.get("span"))
        if span is None or not (DIM_MIN_MM <= span <= DIM_MAX_MM):
            continue
        out.append({"span": span, "base": base,
                    "key": ch.get("key"), "n_seg": ch.get("n_seg"),
                    "covered": _num(ch.get("covered")), "gap": _num(ch.get("gap")),
                    # ★ 2026-11-23：带上链在画布上的 y 中心 —— 无图框图靠「y 相距多远」
                    #   区分立面片（高度链）与平面片（进深链），否则同一张教学图里
                    #   900（柜高）与 550（柜深）会被当成同一条轴上的两个候选。
                    "mid_y": _chain_mid_y(ch)})
    return out


def _pick_value(cands, *, prefer="min"):
    """候选里选一个尺寸：取 span 的 min（柜身高通常小于层叠总高）。

    选择依据只有坐标算出的 span，不参考柜型默认值：
      · 地柜：立面同 x 可能同时有 680（柜身）与 810（吊柜），取小 = 本柜柜身；
      · 高柜：只有 2350 一条，取小仍是 2350；
      · 吊柜：只有 810，取小仍是 810。
    若候选中存在多个值相同的重复标注，按出现次数多数优先。
    """
    vals = [round(float(c["span"]), 2) for c in cands]
    if not vals:
        return None, None
    # 众数优先（同一尺寸被多次标注 = 该柜的净尺寸）；再按 prefer 取小/大
    counts = {}
    for v in vals:
        counts[v] = counts.get(v, 0) + 1
    top = max(counts.values())
    common = [v for v in vals if counts[v] == top]
    val = min(common) if prefer == "min" else max(common)
    for c in cands:
        if abs(float(c["span"]) - val) <= 0.01:
            return val, c
    return val, cands[0]


def _depth_candidates(chains, frame_idx, lo, hi, cut):
    """平面/侧剖片区的垂直链 = 进深（D）；排除立面片区与踢脚/板厚小值。"""
    return [c for c in _vertical_candidates(chains, frame_idx, lo, hi, True, cut)
            if DEPTH_MIN_MM <= float(c["span"]) <= DEPTH_MAX_MM]


def _plan_width(chains, frame_idx, value, cut, x0, x1):
    """平面图上同宽值的柜宽分段；找不到就用立面值（同一柜的宽度不变）。"""
    for ch in chains:
        if ch.get("frame_idx") != frame_idx or ch.get("axis") != 0:
            continue
        if not _in_plan(_num(ch.get("base")), cut):
            continue
        for b in _bodies(ch):
            if abs(b["value"] - value) <= 1.0 and abs(b["lo"] - x0) <= X_TOL_MM * 2:
                return b["value"]
    return value


def _product_runs(chains, frame_idx, cut, allow_single=False):
    """一个图框里的所有「柜宽链」。

    候选 = 水平链且柜宽分段 ≥2、合计 ≥1200、最大段 ≥300（排除抽屉/门缝分格）。
    ★ 2026-11-20（用户实报「餐边柜/柜体没有按 X/Y 轴抽尺寸」）：
      单柜产品只有 1 段柜宽（600/900…），旧规则 `len(bodies)>=2` 直接把它判掉，
      产品行永远没有 W。现在允许**单段**，但必须同时满足：
        · 段宽 ≥300（150~300 是抽屉/门缝，不当柜体）；
        · 同 x 区间存在立面或平面的垂直标注链（有 H 或 D 才能闭合三视图）；
        · 调用方确认该图框有平面/侧视标题（`allow_single=True`）——
          只有主视图的板件详图仍不产产品，避免把单块板算成柜。
    去重只去「内嵌链」：
      · 跨片区（立面里的抽屉分格 vs 平面柜宽）放宽 60mm 判定包含；
      · 同片区必须**严格**包含才删；两排柜（地柜/吊柜）的 x 范围通常各差十几毫米，
        不会被误删（亚振 570/850 排 x1 比 400/534 排多 18mm，两条都保留）。
    """
    cands = []
    for ch in chains:
        if ch.get("frame_idx") != frame_idx or ch.get("axis") != 0:
            continue
        bodies = _bodies(ch)
        single = (len(bodies) == 1 and allow_single and bodies[0]["value"] >= 300.0)
        if len(bodies) < 2 and not single:
            continue
        total = sum(b["value"] for b in bodies)
        if len(bodies) >= 2 and (total < 1200.0 or max(b["value"] for b in bodies) < 300.0):
            continue
        if single:
            b = bodies[0]
            want_plan = _in_plan(_num(ch.get("base")), cut)
            x_pad = X_TOL_MM if want_plan else 400.0
            if not _vertical_candidates(chains, frame_idx, b["lo"], b["hi"],
                                        want_plan, cut, x_pad=x_pad):
                continue
        cands.append((ch, bodies, total, min(b["lo"] for b in bodies),
                      max(b["hi"] for b in bodies)))
    cands.sort(key=lambda x: (-x[2], -len(x[1])))
    kept = []
    for ch, bodies, total, x0, x1 in cands:
        band = _in_plan(_num(ch.get("base")), cut)
        contained = False
        for kch, kb, kt, kx0, kx1 in kept:
            kband = _in_plan(_num(kch.get("base")), cut)
            # 跨片区（立面内部分格 vs 平面柜宽）放宽 60mm 吸收绘制误差；
            # 同一片区必须严格包含才算内嵌链 —— 两排柜（地柜/吊柜）的 x 范围
            # 通常各差十几毫米，不会被误删（亚振 570/850 排 x1 比 400/534 排多 18mm）。
            tol = 60.0 if band != kband else 0.0
            if kx0 - tol <= x0 and x1 <= kx1 + tol:
                contained = True
                break
        if not contained:
            kept.append((ch, bodies, total, x0, x1))
    return kept


def _untitled_width_groups(chains, frame_idx):
    """无视图标题时：同宽水平链出现 ≥2 条 → 视为同一产品的两个投影。

    实测 K03QQ3818餐边柜：立面 y=1145 一条 600（90/420/90），平面 y=3004 一条
    600（20/560/20），顶部总宽 y=3429 一条 600；三段链的 90/420/90 是门缝/抽屉
    分格，不是三个 600 柜。不能按「每段一个产品」拆，只能按整链 span=600 落一个产品。

    ★ 2026-11-23（用户实报「产品尺寸又没出来」，test002 教学图）：
      该图没有图框、也没有视图标题，主柜的总宽标注只有**一条**（1500，5 段：
      18/723/18/723/18），旧规则「同宽 ≥2 条」直接把它判掉 —— 只剩右柜 490 出产品，
      且它缺进深 → 三视图不闭合 → 产品行 spec 保持「1:1」、净尺寸 0/0/0。
      放宽：只出现一条的宽度链，只要**段数 ≥3 且至少两段 ≥300**，也当一个柜宽组
      （单段 600 的板件详图依然不认，段数不够）。
    """
    groups = {}
    for ch in chains or []:
        if ch.get("frame_idx") != frame_idx or ch.get("axis") != 0:
            continue
        span = _num(ch.get("span"))
        if span is None or not (300.0 <= span <= GROUP_MAX_MM):
            continue
        groups.setdefault(round(span, 1), []).append(ch)
    out = [(w, items) for w, items in groups.items() if len(items) >= 2]
    for w, items in groups.items():
        if any(abs(w - w2) <= 1.0 for w2, _ in out):
            continue
        segs = items[0].get("segs") or []
        big = [s for s in segs if (_num(s.get("value")) or 0.0) >= 300.0]
        if len(segs) >= 3 and len(big) >= 2:
            out.append((w, items))
    return out


def _untitled_cut(bases):
    """无平面标题时，用「同宽链的 y 基线」找立面/平面的最大间隔分界。"""
    ys = sorted({_num(y) for y in (bases or []) if _num(y) is not None})
    if len(ys) < 2:
        return None
    gaps = [(ys[i + 1] - ys[i], ys[i], ys[i + 1]) for i in range(len(ys) - 1)]
    gap, lo, hi = max(gaps)
    if gap < 300.0:                    # 同一视图内的上下尺寸线，不分片
        return None
    return (lo + hi) / 2.0


def _untitled_products(chains, frame_idx, frame, texts):
    """单图框、无「立面/平面」标题时的整柜兜底（仍只用标注+坐标，不猜）。"""
    groups = _untitled_width_groups(chains, frame_idx)
    if not groups:
        return []

    # 产品名取标题栏「产品名称」，取不到就空；只用于展示，不参与尺寸。
    _name = ""
    try:
        from backend.cad_frames import title_meta_from_texts
        _inside_texts = [t for t in (texts or [])
                         if isinstance(t, dict) and _inside(frame, t.get("pos"))]
        _meta = title_meta_from_texts(_inside_texts) or {}
        _name = str(_meta.get("name") or "").strip()
    except Exception:                                        # noqa: BLE001
        _name = ""

    out = []
    # ★ 2026-11-23：同图框内窄宽链被宽宽链包含时（`1464` 内嵌在 `1500` 里、
    #   抽屉分格嵌在柜宽里），那是内宽/分段，不是独立柜 —— 只留最大那条。
    _boxes = []
    for width, items in groups:
        xs0, xs1 = [], []
        for ch in items:
            for s in ch.get("segs") or []:
                lo, hi = _num(s.get("lo")), _num(s.get("hi"))
                if lo is not None and hi is not None:
                    xs0.append(min(lo, hi))
                    xs1.append(max(lo, hi))
        if xs0 and xs1:
            _boxes.append((width, items, min(xs0), max(xs1)))
    _keep, _kept_boxes = [], []
    for width, items, x0, x1 in sorted(_boxes, key=lambda b: (-b[0], b[2])):
        if any(kx0 - 60.0 <= x0 and x1 <= kx1 + 60.0 for kx0, kx1 in _kept_boxes):
            continue
        _keep.append((width, items, x0, x1))
        _kept_boxes.append((x0, x1))

    for width, items, x0, x1 in _keep:
        bases = [_num(ch.get("base")) for ch in items]
        cut = _untitled_cut(bases)

        h_cands = _vertical_candidates(chains, frame_idx, x0, x1, False, cut,
                                       x_pad=400.0)
        height, h_ev = _pick_value(h_cands, prefer="max")
        # ★ 2026-11-23：进深 = **另一个视图片**里的垂直链（与高度链的 y 相距 >300mm）。
        #   本图没有平面标题、_untitled_cut 也分不出片（立面/平面同在图下/上）；
        #   旧写法退化到「同片里小于柜高的最小值」→ 取到 472（平面净深），
        #   正确的外廓进深是同一片里的 550。分片后取该片最大值即总深。
        _hmid = _num((h_ev or {}).get("mid_y"))
        _far = [c for c in _vertical_candidates(chains, frame_idx, x0, x1, False, None,
                                               x_pad=400.0)
                if DEPTH_MIN_MM <= float(c["span"]) <= DEPTH_MAX_MM
                and (_hmid is None
                     or abs((_num(c.get("mid_y")) or 0.0) - _hmid) > 300.0)]
        if _far:
            depth, d_ev = _pick_value(_far, prefer="max")
        else:
            d_cands = [c for c in _vertical_candidates(chains, frame_idx, x0, x1, True,
                                                       cut, x_pad=400.0)
                       if DEPTH_MIN_MM <= float(c["span"]) <= DEPTH_MAX_MM]
            depth, d_ev = _pick_value(d_cands, prefer="min")
            if depth is None and cut is None:
                # 没有可分的上下片：从同一组垂直链里取小于柜高的最小值当进深候选，
                # 仍要求落在 DEPTH_MIN~DEPTH_MAX，避免拿 20/40 当进深。
                _all = _vertical_candidates(chains, frame_idx, x0, x1, False, None,
                                            x_pad=400.0)
                _dc = [c for c in _all
                       if DEPTH_MIN_MM <= float(c["span"]) <= DEPTH_MAX_MM
                       and (height is None or float(c["span"]) < float(height) - 1.0)]
                depth, d_ev = _pick_value(_dc, prefer="min")

        w = round(float(width), 1)
        h = _round(height, 1)
        d = _round(depth, 1)
        kind = ("tall" if (h or 0) >= 1500
                else "wall" if (d or 0) < 400
                else "base")
        out.append({
            "frame_idx": frame_idx,
            "frame": frame.get("name") or "frame_%d" % frame_idx,
            "series": series_of(_name),
            "view": _name,
            "index": 1,
            "width": w,
            "height": h,
            "depth": d,
            "kind": kind,
            "projection_checks": {"front": bool(w and h),
                                  "plan": bool(w and d),
                                  "side": bool(d and h)},
            "projection_ok": bool(w and h and d),
            "x0": round(x0, 1), "x1": round(x1, 1),
            "run_lo": round(x0, 1), "run_hi": round(x1, 1),
            "chain_key": items[0].get("key"),
            "dims": {"front": {"w": w, "h": h},
                     "side": {"d": d, "h": h},
                     "plan": {"w": w, "d": d}},
            "basis": {
                "width": "无视图标题：同宽 %.1f 水平链 %d 条（x %.0f–%.0f）"
                         % (w, len(items), x0, x1),
                "height": ("前片区垂直链最大值 %.1f（%s）"
                           % (h, (h_ev or {}).get("key")) if h is not None
                           else "缺立面高度标注"),
                "depth": ("平面片区垂直链最小值 %.1f（%s）"
                          % (d, (d_ev or {}).get("key")) if d is not None
                          else "缺平面进深标注"),
            },
            "fallback": "untitled_duplicate_widths",
        })
    return out


def _merge_view_frames(frames):
    """多张「无图框兜底」视图框 → 一个覆盖全图的虚拟框（不改任何尺寸口径）。"""
    xs, ys = [], []
    for f in frames or []:
        for k in ("x0", "x1"):
            v = _num(f.get(k))
            if v is not None:
                xs.append(v)
        for k in ("y0", "y1"):
            v = _num(f.get(k))
            if v is not None:
                ys.append(v)
    if not xs or not ys:
        return {"name": "整图(视图框合并)", "pos": [0, 0]}
    return {"name": "整图(视图框合并)",
            "x0": min(xs), "y0": min(ys), "x1": max(xs), "y1": max(ys),
            "pos": [min(xs), min(ys)]}


def resolve_products(dims, frames=None, texts=None):
    """尺寸链 → 产品列表（每个柜宽分段一条，含三视图 dims 与坐标证据）。

    返回 [{
        "frame_idx", "frame", "series", "view",
        "width", "height", "depth", "kind",
        "x0", "x1", "run_lo", "run_hi", "chain_key",
        "dims": {"front": {"w","h"}, "side": {"d","h"}, "plan": {"w","d"}},
        "basis": {...}
    }]；任一必需尺寸缺失时该键留空，**绝不回落默认值**。
    """
    if not dims or not frames:
        return []
    try:
        chains = build_chains(dims, frames=frames)
    except Exception as exc:                                   # noqa: BLE001
        _log.warning("[产品尺寸] 尺寸链构建失败：%s", exc, exc_info=True)
        return []

    # ★ 2026-11-23（用户实报「产品尺寸又没出来」，test002 教学图无图框）：
    #   frames 全是「无图框兜底」视图框时，视图聚类会把**同一张图的立面/平面/
    #   并排的第二个柜**切成 4 个框：总宽 1500 链在视图1、进深 550 在视图2、
    #   右柜 490 在视图3 → 每个框单独看三视图都不闭合（视图3 只有 W/H 缺 D），
    #   硬门禁 projection_ok=False → 产品行 specification 落不上、净尺寸保持 0。
    #   这几片本来就是同一张图上的视图，**按一张图重算**（frame_idx 归 0，
    #   单个合并框覆盖全部），H/D 由坐标分片取。
    if frames and all("无图框兜底" in str(f.get("name") or "") for f in frames) \
            and len(frames) > 1:
        for ch in chains:
            ch["frame_idx"] = 0
        frames = [_merge_view_frames(frames)]

    products = []
    for fi, frame in enumerate(frames):
        titles = _frame_titles(texts, frame)
        # 只认主视图标题（「厨房A立面图」「餐边柜立面图」…）。
        # 「01A立面」是每张板件加工图都印的图纸编号，不是视图标题；
        # 若把它当标题，板件详图会被误算成产品（亚振实测 9 张详图全中）。
        # ★ 2026-11-20：除「厨房/…图」外，补认含柜类词的标题
        #   （餐边柜主视 / 衣柜立面 / 鞋柜正视图），单柜产品也能进入候选。
        primary = [t for t in titles
                   if t[1] == "front"
                   and ("厨房" in t[3]
                        or (len(t[3]) > 3 and t[3].endswith("图"))
                        or any(k in t[3] for k in ("柜", "厨")))]
        if not primary:
            # 2026-11-20 用户实报：源氏餐边柜只有「产品名称=餐边柜」标题栏，
            # 图面没有「立面/平面」字样 → 旧逻辑直接 continue，产品/柜体全空。
            # 有同宽 ≥2 条水平链（立面+平面/总宽）时按整链 span 落一个产品。
            products.extend(_untitled_products(chains, fi, frame, texts))
            continue                       # 板件加工图没有主视图标题，不产产品尺寸
        cut = _plan_cut(titles)
        # 单段柜宽只有在「有平面/侧视」的三视图里才认；只有主视图的板件详图不认。
        has_other_view = any(t[1] in ("plan", "side") for t in titles)
        runs = _product_runs(chains, fi, cut, allow_single=has_other_view)
        if not runs:
            continue
        for run, bodies, _total, run_lo, run_hi in runs:
            # 产品系列/视图 = 离柜宽链最近的主视图标题（同一图框内）
            nearest = min(primary, key=lambda x: abs(x[0] - (_num(run.get("base")) or 0)))
            series = nearest[2] if nearest else ""
            view_name = nearest[3] if nearest else ""

            # 产品 H：立面片区的垂直链，按 x 区间匹配。
            # 柜宽链本身画在立面上 = 这张图就是该柜的立面，取最高的一条（高柜 2350）；
            # 柜宽链画在平面上 = 立面在另一片图区，取最矮的一条（地柜柜身 680，
            # 不会把旁边吊柜的 810 或高柜的 2350 当成地柜高度）。
            h_pad = 400.0 if not _in_plan(_num(run.get("base")), cut) else X_TOL_MM
            h_cands = _vertical_candidates(chains, fi, run_lo, run_hi, False, cut, x_pad=h_pad)
            if _in_plan(_num(run.get("base")), cut):
                height, h_ev = _pick_value(h_cands, prefer="min")
            else:
                height, h_ev = _pick_value(h_cands, prefer="max")
            # 产品 D：平面/侧剖片区的垂直链，按 x 区间匹配；没有就留空（绝不拿高度冒充）
            d_cands = _depth_candidates(chains, fi, run_lo, run_hi, cut)
            depth, d_ev = _pick_value(d_cands, prefer="min")

            for idx, b in enumerate(bodies, 1):
                w = round(b["value"], 2)
                kind = ("tall" if (height or 0) >= 1500
                        else "wall" if (depth or 0) < 400
                        else "base")
                product = {
                    "frame_idx": fi,
                    "frame": frame.get("name") or "frame_%d" % fi,
                    "series": series,
                    "view": view_name,
                    "index": idx,
                    "width": w,
                    "height": _round(height, 1),
                    "depth": _round(depth, 1),
                    "kind": kind,
                    # ★ 2026-11-20（P1 硬门禁）：长对正/高平齐/宽相等必须同时闭合。
                    #   front 需要 W+H，plan 需要 W+D，side 需要 D+H；任一轴缺失只留证据，
                    #   下游产品行不得自行拼两轴或补 0。
                    "projection_checks": {
                        "front": bool(w and height),
                        "plan": bool(w and depth),
                        "side": bool(depth and height),
                    },
                    "projection_ok": bool(w and height and depth),
                    "x0": round(b["lo"], 1),
                    "x1": round(b["hi"], 1),
                    "run_lo": round(run_lo, 1),
                    "run_hi": round(run_hi, 1),
                    "chain_key": run.get("key"),
                    "dims": {
                        "front": {"w": w, "h": _round(height, 1)},
                        "side": {"d": _round(depth, 1), "h": _round(height, 1)},
                        "plan": {"w": _plan_width(chains, fi, w, cut, b["lo"], b["hi"]),
                                 "d": _round(depth, 1)},
                    },
                    "basis": {
                        "width": "柜宽链 %s 第 %d 段 %.2f（x %.0f–%.0f）"
                                 % (run.get("key"), idx, w, b["lo"], b["hi"]),
                        "height": ("同 x 垂直链 %.1f（%s）"
                                   % (height, (h_ev or {}).get("key"))
                                   if height is not None else "缺立面高度标注"),
                        "depth": ("平面同 x 垂直链 %.1f（%s）"
                                  % (depth, (d_ev or {}).get("key"))
                                  if depth is not None else "缺平面进深标注"),
                    },
                }
                products.append(product)
    return products


class ProductIndex:
    """产品尺寸索引：把「哪个柜宽段/标注行属于哪个产品」收口到一处。

    柜体展开（biz_cabinet_expand）与标注行补规格（biz_cad_recognize）以前各写
    一套 frame / 宽值 / x 区间匹配，容差和打分口径容易漂移。本类只做**归属**，
    不推算尺寸：产品 W/H/D 已由 resolve_products() 用标注值+坐标算好。

    两种查询：
      · match_segment(frame, width, lo, hi) —— 尺寸链柜宽段 → 产品（同图框、
        同宽值 ±1mm、x 区间重叠 ±20mm，取 x0 最近）；
      · match_row(frame_idx, x, series) —— 设计标注行 → 产品（同图框、视图系列
        一致，x 落在柜宽 run ±80mm；优先「x 在柜宽段内且柜体最窄」）。
    """

    def __init__(self, products=None):
        self.products = [p for p in (products or []) if isinstance(p, dict)]
        self._by_frame = {}
        self._by_frame_idx = {}
        for p in self.products:
            self._by_frame.setdefault(str(p.get("frame") or ""), []).append(p)
            self._by_frame_idx.setdefault(p.get("frame_idx"), []).append(p)

    def match_segment(self, frame, width, lo=None, hi=None):
        """柜宽段 → 产品；匹配不到返回 None（调用方按缺口处理，不猜）。"""
        w = _num(width)
        if w is None:
            return None
        best, best_d = None, None
        for prod in self._by_frame.get(str(frame or ""), []):
            pw = _num(prod.get("width"))
            if pw is None or abs(pw - w) > SEG_WIDTH_TOL_MM:
                continue
            if lo is not None and hi is not None:
                seg_lo, seg_hi = min(float(lo), float(hi)), max(float(lo), float(hi))
                x0 = _num(prod.get("x0")) or 0.0
                x1 = _num(prod.get("x1")) or 0.0
                if x1 < seg_lo - X_TOL_MM or x0 > seg_hi + X_TOL_MM:
                    continue
                d = abs(x0 - seg_lo)
            else:
                d = 0.0
            if best_d is None or d < best_d:
                best, best_d = prod, d
        return best

    def match_row(self, frame_idx, x=None, series="", x_pad=80.0):
        """设计标注行 → 产品；x 缺失时只能按图框/系列取最窄的一条。"""
        px = _num(x)
        ps = str(series or "").upper()
        best, best_score = None, None
        for prod in self._by_frame_idx.get(frame_idx, []):
            pseries = str(prod.get("series") or "").upper()
            if ps and pseries and ps != pseries:
                continue
            px0 = _num(prod.get("x0")) or 0.0
            px1 = _num(prod.get("x1")) or 0.0
            run_lo = _num(prod.get("run_lo"))
            run_hi = _num(prod.get("run_hi"))
            run_lo = px0 if run_lo is None else run_lo
            run_hi = px1 if run_hi is None else run_hi
            if px is not None:
                if not (run_lo - x_pad <= px <= run_hi + x_pad):
                    continue
                inside = 1 if px0 <= px <= px1 else 0
                score = (-inside, px1 - px0, abs(px - (px0 + px1) / 2.0))
            else:
                score = (0, px1 - px0, 0.0)
            if best_score is None or score < best_score:
                best, best_score = prod, score
        return best


def dims_by_view(product):
    """产品 → assign_specs_by_role 需要的三视图结构（None 值原样保留）。"""
    p = product or {}
    return {
        "front": dict(p.get("dims", {}).get("front") or {}),
        "side": dict(p.get("dims", {}).get("side") or {}),
        "plan": dict(p.get("dims", {}).get("plan") or {}),
    }


def product_spec(product):
    """产品 W×D×H 文本（只写已闭合的轴，不补 0、不猜）。

    顺序按家具 BOM 习惯：宽(X) × 深(Z) × 高(Y)。
    三轴齐全才写三段；缺一轴时写已有的两轴（如只有 W/H 就写 W×H），
    一轴都没有返回空串 —— 产品行宁可显示「—」，也不填假数。
    """
    p = product or {}
    w, d, h = _num(p.get("width")), _num(p.get("depth")), _num(p.get("height"))
    if w and d and h:
        return "%g×%g×%g" % (round(w, 1), round(d, 1), round(h, 1))
    if w and h:
        return "%g×%g" % (round(w, 1), round(h, 1))
    if w and d:
        return "%g×%g" % (round(w, 1), round(d, 1))
    return ""


def product_envelope(products):
    """同图框多段柜体 → 产品外廓（宽取首尾 x 跨度，深/高取最大）。

    一个总装图里可能画了 2~3 个柜段；BOM 产品行是整张总装图，规格应是
    整组外廓而不是最后一段柜宽。x 跨度来自柜宽链的坐标，不是包围盒反推。
    """
    items = [p for p in (products or []) if isinstance(p, dict)]
    if not items:
        return None
    xs0 = [_num(p.get("x0")) for p in items if _num(p.get("x0")) is not None]
    xs1 = [_num(p.get("x1")) for p in items if _num(p.get("x1")) is not None]
    w = (max(xs1) - min(xs0)) if (xs0 and xs1 and max(xs1) > min(xs0)) else None
    if not w:
        w = sum(_num(p.get("width")) or 0 for p in items) or None
    h = max([_num(p.get("height")) or 0 for p in items] or [0]) or None
    d = max([_num(p.get("depth")) or 0 for p in items] or [0]) or None
    return {
        "width": round(w, 1) if w else None,
        "height": round(h, 1) if h else None,
        "depth": round(d, 1) if d else None,
        "projection_ok": bool(w and h and d),
        "projection_checks": {"front": bool(w and h), "plan": bool(w and d),
                              "side": bool(d and h)},
        "n_products": len(items),
        "frame_idx": items[0].get("frame_idx"),
        "spec": product_spec({"width": w, "height": h, "depth": d}),
        "basis": {
            "width": "同图框柜宽链首尾 x 跨度 %.1f（%d 段）" % (w, len(items)) if w else "",
            "height": "同图框产品高度最大值 %.1f" % h if h else "",
            "depth": "同图框产品进深最大值 %.1f" % d if d else "",
        },
    }
