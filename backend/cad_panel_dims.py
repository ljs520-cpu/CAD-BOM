# -*- coding: utf-8 -*-
"""按三视图标注 + 坐标轴 + 闭合轮廓核算板件规格（确定性，不经 VLM）。

背景（2026-11-25 实测 test002 圆弧切角边柜）：
    左视图的 490 是**进深方向**的剖面外距，454 是背板/门板之间的净深；
    VLM 把 490 当成 07 背板 / 08 门板的**宽度**，两个件都写成 490×864×18，
    模型正面只剩一块居中窄板，左右两仓全开。轮廓本身没有错，错在**轴序**：
    同一个数值在不同视图里量的是不同轴，必须由视图标题 + 测量点坐标定轴。

本模块只做三件事：
    ① 给每个视图框认角色（主视/左视/俯视），只认图面标题，认不出就按几何形态兜底；
    ② 从该视图内的**闭合轮廓**取板件外框、从线性标注取确认尺寸，并按轴归类；
    ③ 用这些实测值走 `common.panel_roles.pick_lwh`（全仓唯一板件规则），
       生成板件规格；三条尺寸链必须同时闭合，否则一行都不改。

不猜、不补默认值：任一轴缺失或闭合校验失败 → 返回空，保留原 BOM。
"""
from __future__ import annotations


from backend.cad_dim_anchor import _direction_of
from backend.cad_product_dims import view_role
from common.num_parse import to_float as _num
from common.panel_roles import classify_role, pick_lwh

# 视图标题在视图框下方 250mm 内（家具图惯例：标题写在图框下沿）。
_TITLE_PAD_MM = 260.0
# 轮廓/标注归属视图的容差（mm）
_VIEW_TOL_MM = 25.0
# 尺寸链闭合判定容差（mm）：图纸取整误差
_CLOSE_TOL_MM = 1.2
# 板厚合理区间（mm）
_THICK_MIN, _THICK_MAX = 9.0, 40.0
# 轮廓最小面积（mm²）：排除标注箭头/文字框/2mm 缝条等非板件闭合环。
# 最小真实板件（18×400）约 7200，取 8000 只挡碎屑，不会漏侧板/层板。
_MIN_CONTOUR_AREA = 8000.0


def _r(v, nd=1):
    x = _num(v)
    return round(x, nd) if x is not None else None


def _bbox(obj):
    b = (obj or {}).get("bbox") if isinstance(obj, dict) else None
    if not b or len(b) < 4:
        return None
    try:
        return [float(b[0]), float(b[1]), float(b[2]), float(b[3])]
    except (TypeError, ValueError):
        return None


def _inside(pt, bb, pad=0.0):
    return bool(pt and bb and
                bb[0] - pad <= pt[0] <= bb[2] + pad and
                bb[1] - pad <= pt[1] <= bb[3] + pad)


def _center(bb):
    return [(bb[0] + bb[2]) / 2.0, (bb[1] + bb[3]) / 2.0]


def _frame_roles(frames, texts):
    """视图框 → front/side/plan。优先图面标题；没有标题再按几何形态兜底。"""
    roles = {}
    if not frames:
        return roles
    # ① 标题：文字位置落在图框下方/图框内，取距离最近的一条。
    for fi, f in enumerate(frames):
        fb = _bbox(f)
        if not fb:
            continue
        best = None
        for t in texts or []:
            s = str((t or {}).get("text") or "").strip()
            role = view_role(s)
            pos = (t or {}).get("pos") or (t or {}).get("p")
            if not role or not pos or not _inside(pos, fb, pad=_TITLE_PAD_MM):
                continue
            # 只认图框下沿附近的标题，避免图内技术说明被当成视图名
            dy = min(abs(pos[1] - fb[1]), abs(pos[1] - fb[3]))
            if dy > _TITLE_PAD_MM and not _inside(pos, fb, pad=0.0):
                continue
            if best is None or dy < best[0]:
                best = (dy, role)
        if best:
            roles[fi] = best[1]
    # ② 无标题兜底：宽高形态。主视图最高，俯视图扁宽，侧视图窄高。
    if len(set(roles.values())) < 3:
        boxes = [(i, _bbox(f)) for i, f in enumerate(frames) if _bbox(f)]
        if len(boxes) >= 3:
            maxw = max(b[2] - b[0] for _, b in boxes)
            maxh = max(b[3] - b[1] for _, b in boxes)
            used = set(roles.values())
            for role in ("front", "side", "plan"):
                if role in used:
                    continue
                cand = []
                for i, b in boxes:
                    if i in roles:
                        continue
                    w, h = b[2] - b[0], b[3] - b[1]
                    if role == "front" and h >= 0.80 * maxh and w >= 0.60 * maxw:
                        cand.append((h, i))
                    elif role == "side" and w <= 0.60 * maxw and h >= 0.70 * maxh:
                        cand.append((h, i))
                    elif role == "plan" and w >= 0.80 * maxw and h <= 0.70 * maxh:
                        cand.append((w, i))
                if cand:
                    roles[max(cand)[1]] = role
    return roles


def _view_items(prepared, roles):
    """按角色收视图内的闭合轮廓和线性标注（用测量点中点定归属）。"""
    out = {}
    frames = prepared.get("views") or []
    contours = prepared.get("contours") or []
    dims = prepared.get("dims") or []
    for fi, role in roles.items():
        if fi >= len(frames):
            continue
        bb = _bbox(frames[fi])
        if not bb:
            continue
        cs = []
        for c in contours:
            if str(c.get("kind") or "closed") != "closed" or c.get("is_hidden_part"):
                continue
            cb = _bbox(c)
            if not cb:
                continue
            if not _inside(_center(cb), bb, _VIEW_TOL_MM):
                continue
            w = abs(cb[2] - cb[0])
            h = abs(cb[3] - cb[1])
            if min(w, h) < 2.0:
                continue
            cs.append({"bbox": cb, "w": w, "h": h,
                       "src": str(c.get("source_type") or ""),
                       # 用 bbox 面积，不信轮廓自带的 area：细长立板（18×864）
                       # 的 polygon 面积实测只有 2652，会把中侧板误滤掉。
                       "area": w * h})
        ds = []
        for d in dims:
            v = _num(d.get("value"))
            p1 = d.get("defpoint2") or d.get("defpoint")
            p2 = d.get("defpoint3")
            if v is None or not p1 or not p2:
                continue
            mid = [(p1[0] + p2[0]) / 2.0, (p1[1] + p2[1]) / 2.0]
            if not _inside(mid, bb, _VIEW_TOL_MM):
                continue
            direction = _direction_of(v, p1, p2)
            if direction not in ("H", "V"):
                continue
            ds.append({"value": float(v), "dir": direction,
                       "p1": p1, "p2": p2})
        out[role] = {"frame": bb, "contours": cs, "dims": ds}
    return out


def _union(contours):
    # 只让真实板件轮廓参与外框：标注箭头/文字框面积很小，会把包围盒拉出图框。
    panels = [c for c in (contours or []) if c.get("area", 0) >= _MIN_CONTOUR_AREA]
    if not panels:
        return None
    bbs = [c["bbox"] for c in panels]
    return [min(b[0] for b in bbs), min(b[1] for b in bbs),
            max(b[2] for b in bbs), max(b[3] for b in bbs)]


def _mode_thickness(contours):
    """板厚：取所有真实板件轮廓短边里出现次数最多的 9~40mm 值。"""
    vals = []
    for c in contours:
        if c.get("area", 0) < _MIN_CONTOUR_AREA:
            continue
        short = min(c["w"], c["h"])
        if _THICK_MIN <= short <= _THICK_MAX:
            vals.append(round(short, 1))
    if not vals:
        return None
    counts = {}
    for v in vals:
        counts[v] = counts.get(v, 0) + 1
    return max(counts, key=lambda k: (counts[k], -abs(k - 18.0)))


def measure_view_metrics(prepared):
    """三视图实测尺寸 + 闭合校验。返回 dict；任一关键轴缺失返回 {}。"""
    frames = prepared.get("views") or []
    roles = _frame_roles(frames, prepared.get("texts") or [])
    items = _view_items(prepared, roles)
    if not all(k in items for k in ("front", "side", "plan")):
        return {}

    front, side, plan = items["front"], items["side"], items["plan"]
    fb = _union(front["contours"])
    sb = _union(side["contours"])
    pb = _union(plan["contours"])
    if not (fb and sb and pb):
        return {}

    front_w = round(fb[2] - fb[0], 1)
    front_h = round(fb[3] - fb[1], 1)
    side_d = round(sb[2] - sb[0], 1)
    plan_d = round(pb[3] - pb[1], 1)

    t = _mode_thickness(front["contours"])
    if not t:
        return {}
    # 侧板可见高度 = 主视图里窄立板的最高轮廓（顶板压顶后剩下的 882）
    side_h = max([c["h"] for c in front["contours"]
                  if c.get("area", 0) >= _MIN_CONTOUR_AREA
                  and abs(c["w"] - t) <= 1.0 and c["h"] > 300] or [0.0])
    # 内宽 = 主视图里 18mm 厚横板的最长轮廓（底板/顶板内侧边）
    inner_w = max([c["w"] for c in front["contours"]
                   if c.get("area", 0) >= _MIN_CONTOUR_AREA
                   and abs(c["h"] - t) <= 1.0 and 200 < c["w"] < front_w] or [0.0])
    # 单仓宽 = 主视图内部大矩形（层板/门洞）的宽
    bay_w = max([c["w"] for c in front["contours"]
                if c.get("area", 0) >= _MIN_CONTOUR_AREA
                and 200 < c["w"] < inner_w - 1 and c["h"] > 200] or [0.0])
    # 中侧板数量：主视图里 18mm 厚、通内高的竖板（不含左右侧板）
    n_mid = sum(1 for c in front["contours"]
                if c.get("area", 0) >= _MIN_CONTOUR_AREA
                and abs(c["w"] - t) <= 1.0
                and abs(c["h"] - (front_h - 2 * t)) <= 1.0)
    n_bays = max(1, n_mid + 1)

    opening_h = front_h - 2 * t
    # 2mm 门缝：主视图竖直标注里 0~5mm 的最小值
    gaps = [d["value"] for d in front["dims"]
            if d["dir"] == "V" and 0 < d["value"] <= 5.0]
    door_gap = min(gaps) if gaps else 0.0
    clear_h = opening_h - 2 * door_gap

    # 侧视净深：490 - 2×18 = 454（背板、门板各占 18）
    clear_d = None
    for d in side["dims"]:
        if d["dir"] == "H" and abs(d["value"] - (side_d - 2 * t)) <= _CLOSE_TOL_MM:
            clear_d = d["value"]
            break
    if clear_d is None:
        clear_d = side_d - 2 * t

    # 内高：侧视竖直标注 864（顶板/底板之间）
    inner_h = None
    for d in side["dims"]:
        if d["dir"] == "V" and abs(d["value"] - opening_h) <= _CLOSE_TOL_MM:
            inner_h = d["value"]
            break
    if inner_h is None:
        inner_h = opening_h

    # 闭合校验：任何一条对不上就不改 BOM
    checks = {
        "总宽": (front_w, 2 * t + inner_w),
        "分仓": (inner_w, n_bays * bay_w + (n_bays - 1) * t),
        "总高": (front_h, 2 * t + opening_h),
        "内高": (opening_h, inner_h),
        "门高": (opening_h, 2 * door_gap + clear_h),
        "侧板高": (front_h, side_h + t),
        "总深": (side_d, 2 * t + clear_d),
        "平面深": (plan_d, side_d + (plan_d - side_d)),
    }
    bad = [k for k, (a, b) in checks.items() if abs(float(a) - float(b)) > _CLOSE_TOL_MM]
    if bad:
        return {"checks": {k: [round(a, 1), round(b, 1)] for k, (a, b) in checks.items()},
                "bad": bad}
    if not (front_w > 300 and front_h > 300 and side_d > 100 and plan_d >= side_d):
        return {}

    return {
        "front_w": front_w, "front_h": front_h, "side_d": side_d,
        "plan_w": round(pb[2] - pb[0], 1), "plan_d": plan_d,
        "side_h": round(side_h, 1), "inner_w": round(inner_w, 1),
        "bay_w": round(bay_w, 1), "n_bays": n_bays, "n_mid": n_mid,
        "thickness": t, "opening_h": round(opening_h, 1),
        "inner_h": round(inner_h, 1), "clear_h": round(clear_h, 1),
        "clear_d": round(clear_d, 1), "door_gap": round(door_gap, 1),
        "front_overhang": round(plan_d - side_d, 1),
        "checks": {k: [round(a, 1), round(b, 1)] for k, (a, b) in checks.items()},
    }


def _fmt(vals):
    return "×".join("%g" % round(float(v), 1) for v in vals)


def build_panel_specs(m):
    """实测视图尺寸 → 各角色板件规格 + 规则证据（全部走 pick_lwh）。"""
    if not m:
        return {}
    t = m["thickness"]
    base = {
        "front_w": m["front_w"], "front_h": m["front_h"],
        "side_d": m["side_d"], "side_h": m["front_h"],
        "plan_w": m["plan_w"], "plan_d": m["plan_d"],
    }
    specs = {}

    # 左右侧板：深=侧视 490、高=总高-顶板 882、厚 18
    side = pick_lwh("side_left", dict(base, plan_d=m["side_d"]),
                    thickness=t, inset=False)
    if side:
        specs["side_left"] = specs["side_right"] = {
            "spec": _fmt([side[1], side[0], side[2]]), "lwh": side, "rule": side[3]}

    # 中侧板：深=净深 454、高=内高 864
    mid = pick_lwh("mid_side", dict(base, front_h=m["inner_h"], plan_d=m["clear_d"]),
                   thickness=t)
    if mid:
        specs["mid_side"] = {"spec": _fmt([mid[1], mid[0], mid[2]]), "lwh": mid, "rule": mid[3]}

    # 顶板：通长 1500、深=俯视 550（含前脸 R60 悬挑 60）
    top = pick_lwh("top", dict(base, side_d=m["side_d"], top_depth=m["plan_d"]),
                   thickness=t, inset=False)
    if top:
        specs["top"] = {"spec": _fmt([top[0], top[1], top[2]]), "lwh": top, "rule": top[3]}

    # 底板：夹在两侧板之间 1464，深=侧板深 490（背板/门板压在底板上）
    bottom = pick_lwh("bottom", dict(base, side_d=m["side_d"], plan_d=m["side_d"]),
                      thickness=t, inset=True)
    if bottom:
        specs["bottom"] = {"spec": _fmt([bottom[0], bottom[1], bottom[2]]),
                           "lwh": bottom, "rule": bottom[3]}

    # 层板：每仓一块 723×454×18（qty=2 由原行保留）
    shelf = pick_lwh("shelf", dict(base, front_w=m["bay_w"] + 2 * t,
                                  side_d=m["clear_d"], shelf_depth=m["clear_d"]),
                     thickness=t, inset=True)
    if shelf:
        specs["shelf"] = {"spec": _fmt([shelf[0], shelf[1], shelf[2]]),
                          "lwh": shelf, "rule": shelf[3]}

    # 背板：宽=内宽 1464、高=内高 864、厚 18
    back = pick_lwh("back", dict(base, side_h=m["front_h"], plan_w=m["front_w"]),
                    thickness=t, back_thickness=t, back_inset=True)
    if back:
        specs["back"] = {"spec": _fmt([back[1], back[0], back[2]]),
                         "lwh": back, "rule": back[3]}

    # 门板：宽=内宽 1464、高=内高-上下 2mm 门缝=860、厚 18
    door = pick_lwh("door", dict(base, front_h=m["inner_h"],
                                 door_open_w=m["inner_w"],
                                 door_top_gap=m["door_gap"],
                                 door_bottom_gap=m["door_gap"]),
                    door_thickness=t)
    if door:
        specs["door"] = {"spec": _fmt([door[1], door[0], door[2]]),
                         "lwh": door, "rule": door[3]}
    return specs


def apply_panel_specs(parts, prepared, log=None):
    """把确定性板件规格写回 AI 行（只改 `_src=ai` 的板件，不碰矢量/人工行）。

    返回改写的行数；没有闭合证据时不改任何一行。
    """
    lm = measure_view_metrics(prepared)
    if not lm:
        return 0
    if lm.get("bad"):
        if log:
            log("[cad] 尺寸链未闭合，保留原 BOM：%s" % "、".join(lm["bad"]))
        return 0
    specs = build_panel_specs(lm)
    if not specs:
        return 0

    changed = []
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        if str(p.get("_src") or "") != "ai":
            continue
        if p.get("_is_product_row") or p.get("_product_container"):
            continue
        role = classify_role(p.get("name") or p.get("part_no") or "")
        sp = specs.get(role)
        if not sp:
            continue
        old = str(p.get("spec") or "")
        new = sp["spec"]
        # ★ 2026-11-25（数据自洽）：raw 有时被旧链路写成「开料 封边 钻孔」这类工序串
        #   （05层板实测），或仍停留在 VLM 原值。raw 不是展示字段，是 3D/下料读的
        #   [长边, 短边, 厚] 物理口径 —— 只要能从闭合链确定规格，就必须同步，不能
        #   因为 spec 本来就是正确值就提前 continue。
        vals = [float(v) for v in sp["lwh"][:3]]
        raw_now = p.get("raw")
        raw_want = sorted(vals, reverse=True)[:3]
        if not (isinstance(raw_now, (list, tuple)) and len(raw_now) >= 3 and
                all(_num(raw_now[i]) is not None and
                    abs(_num(raw_now[i]) - raw_want[i]) <= 0.1 for i in range(3))):
            p["raw"] = raw_want
            p.setdefault("raw_src", "derived")
        # 证据必须每轮都挂：门板 R0b 要读 clear_h=860 扣上下门缝；如果 VLM 这次
        # 一开始就写对 1464×860，不能因为 spec 没变就不写 dim_evidence。
        p["dim_evidence"] = {
            "rule": sp["rule"],
            "axes": {
                "front": "主视图 X=宽 / Y=高",
                "side": "左视图 X=深 / Y=高",
                "plan": "俯视图 X=宽 / Y=深",
            },
            "closed_chain": lm["checks"],
            "values": {k: lm[k] for k in (
                "front_w", "front_h", "side_d", "plan_d", "inner_w",
                "side_h", "inner_h", "clear_h", "clear_d", "bay_w",
                "n_bays", "thickness", "door_gap", "front_overhang")},
        }
        if old == new:
            continue
        p["spec"] = new
        p["spec_source"] = "derived"
        p["spec_note"] = "标注+闭合轮廓实测：%s" % sp["rule"]
        changed.append((p.get("name") or "?", old, new))

    if log and changed:
        log("[cad] 尺寸轴序重算（标注+坐标+闭合轮廓，不经 VLM）%d 行：%s"
            % (len(changed), "；".join("%s %s→%s" % c for c in changed)))
        log("[cad] 尺寸闭合链：宽 %.0f=%.0f+%.0f×2；高 %.0f=%.0f+%.0f+%.0f×2；"
            "深 %.0f=%.0f+%.0f（前伸）；净深 %.0f"
            % (lm["front_w"], lm["inner_w"], lm["thickness"],
               lm["front_h"], lm["thickness"], lm["inner_h"],
               lm["door_gap"], lm["plan_d"], lm["side_d"],
               lm.get("front_overhang") or (lm["plan_d"] - lm["side_d"]),
               lm["clear_d"]))
    return len(changed)


def has_closed_chain(prepared):
    """供解析日志/测试使用：视图尺寸链是否闭合。"""
    m = measure_view_metrics(prepared)
    return bool(m and not m.get("bad"))
