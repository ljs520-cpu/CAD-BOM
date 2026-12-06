# -*- coding: utf-8 -*-
"""板材 2D 套裁（矩形装箱）—— 替代「净面积 ÷ (毛板面积 × 利用率)」的面积估算法。

为什么需要：
  · 面积法假设碎料可以任意拼合，而实际排样受**锯路**、**纹理方向**、**板件尺寸分布**
    三重约束。实测两类系统性偏差：
      - 大板件为主（衣柜侧板 2400×600）：面积法按利用率打折 → 张数偏少，
        实际一板只能放 1 件，赶到下一张才够；
      - 小件为主（抽屉侧板 400×150 × 40 件）：面积法认为 1 张够，
        实际锯路 + 排不满 → 需要 2~3 张。
    板材是家具 BOM 的第一大成本项（通常占材料费 40%~60%），张数错一张就是整单偏差。
  · 项目 CONFIG 里早就配了 `锯路_mm: 3.6`，但旧代码从未读过它 —— 这个模块把它用起来。

算法：**MaxRects + BSSF（Best Short Side Fit）**
  · 每次从空闲矩形集合里挑「放入后短边剩余最小」的位置 —— 相比 Next-Fit / Skyline，
    对大板件与小件混排的板材利用率更高，且实现是纯函数、可确定性复现；
  · 件尺寸先按锯路膨胀（`w + kerf`, `h + kerf`）：相邻件之间必然消耗一条锯路，
    这样每块件的占位就把刀缝算进去，不需要在排样时再判断相邻关系；
  · 支持纹理锁（`grain_locked` → 禁止 90° 旋转）；
  · 支持多毛板规格（4×8 尺 / 9 尺）：新开板时选「能放下当前件且面积最小」的规格，
    避免为了 1 块长板开一整张 9 尺板。

输出可直接用于：板材张数、按材质的利用率、余料面积、排样图（bins 里带每件坐标）。
本模块是纯函数、不读库、不写文件，便于单测与复用（报价 / 排产 / 采购三处同源）。
"""

import math

# 单次排样的件数上限：超过就退回面积法（避免 O(n²) 的 free-rect 清理拖慢报价）
MAX_PIECES = 3000
# 空闲矩形上限：超过后停止维护（只用已有矩形继续放，仍能给出上界张数）
MAX_FREE_RECTS = 400

# 面积法兜底用的利用率默认值。口径来源：与规则库 nesting.utilization
# （backend/biz_rule_store.py DEFAULTS）、BOM 材料费「平米→张」折算
# （backend/bom_master_data.py 板材计价）是同一个参数；调用方应把自己读到的
# 规则值经 pack(utilization=...) 传进来，避免同一份报价里两套利用率各算各的。
DEFAULT_UTILIZATION = 0.82


class SheetSpec(object):
    """一种毛板规格。"""

    def __init__(self, w, h, name="", unlimited=True):
        self.w = float(w)
        self.h = float(h)
        self.name = str(name or "")
        self.unlimited = bool(unlimited)

    @property
    def area(self):
        return self.w * self.h

    def __repr__(self):
        return "SheetSpec(%gx%g%s)" % (self.w, self.h,
                                       ("," + self.name) if self.name else "")


def _split_free(free, x, y, w, h):
    """放置一件后，把与它相交的空闲矩形切开（MaxRects 标准切法）。"""
    out = []
    for (fx, fy, fw, fh) in free:
        if x >= fx + fw or x + w <= fx or y >= fy + fh or y + h <= fy:
            out.append((fx, fy, fw, fh))
            continue
        if x > fx:
            out.append((fx, fy, x - fx, fh))
        if x + w < fx + fw:
            out.append((x + w, fy, fx + fw - (x + w), fh))
        if y > fy:
            out.append((fx, fy, fw, y - fy))
        if y + h < fy + fh:
            out.append((fx, y + h, fw, fy + fh - (y + h)))
    if len(out) <= MAX_FREE_RECTS:
        out = _prune(out)
    return out


def _prune(rects):
    """去掉被其它空闲矩形完全包含的碎片（不改变可放置空间，只减小搜索量）。"""
    n = len(rects)
    if n <= 1:
        return rects
    keep = [True] * n
    for i in range(n):
        if not keep[i]:
            continue
        ax, ay, aw, ah = rects[i]
        aa = aw * ah
        for j in range(n):
            if i == j or not keep[j]:
                continue
            bx, by, bw, bh = rects[j]
            if ax >= bx and ay >= by and ax + aw <= bx + bw and ay + ah <= by + bh:
                ba = bw * bh
                # 面积相同/相同时只删下标大的那个，避免互相删除导致全空
                if aa < ba or (aa == ba and i > j):
                    keep[i] = False
                    break
    return [r for i, r in enumerate(rects) if keep[i]]


def _orientations(w, h, allow_rotate):
    if allow_rotate and abs(w - h) > 1e-9:
        return ((w, h, False), (h, w, True))
    return ((w, h, False),)


def pack_one_sheet(spec, pieces, kerf=0.0, allow_rotate=True):
    """在一种毛板上排样。

    pieces —— 已展开的件矩形 [{"w","h","key"}...]（不修改）
    返回 (placed, remaining, free_rects)；placed 元素带 x/y/rotated。
    贪心：件按面积降序（调用方保证），每件取 BSSF 最优空位。
    """
    bw, bh = spec.w, spec.h
    free = [(0.0, 0.0, bw, bh)]
    placed, remaining = [], []
    for pc in pieces:
        w0 = float(pc.get("w") or 0)
        h0 = float(pc.get("h") or 0)
        if w0 <= 0 or h0 <= 0:
            remaining.append(pc)
            continue
        # 锯路膨胀：每块件按「件尺寸 + 一条锯路」占位（刀缝在件与件之间）
        w0 += kerf
        h0 += kerf
        # 口径来源：纹理锁是**件级**属性（规则库 nesting.grain_locked_words ->
        # biz_furnishing_usage._grain_locked 逐件判定）。此前整板能否旋转只按
        # 「本板第一件」是否锁纹理决定，于是首件不锁纹理时，同板的门板/面板/见光板
        # 会被 90 度转 —— 木纹排横，切出来的件实际不可用，张数与排样图一起失真。
        can_rot = bool(allow_rotate) and not pc.get("grain_locked")
        best = None
        for i, (fx, fy, fw, fh) in enumerate(free):
            for (w, h, rot) in _orientations(w0, h0, can_rot):
                if w <= fw + 1e-9 and h <= fh + 1e-9:
                    lw, lh = fw - w, fh - h
                    score = (min(lw, lh), max(lw, lh))
                    if best is None or score < best[0]:
                        best = (score, i, fx, fy, w, h, rot)
        if best is None:
            remaining.append(pc)
            continue
        _, _idx, x, y, w, h, rot = best
        # 注意：不能先 pop 掉被占用的空闲矩形再切分——那样传入的是空集合，
        # 切分结果为空 → 后续件全部放不下（每张板只落 1 件）。_split_free 对
        # 「相交的 free rect」本身就只保留切出的子块、丢弃原块，等价于移除。
        free = _split_free(free, x, y, w, h)
        placed.append({
            "key": pc.get("key", ""), "x": round(x, 2), "y": round(y, 2),
            "w": round(w, 2), "h": round(h, 2), "rotated": bool(rot),
            "src_w": pc.get("w"), "src_h": pc.get("h"),
        })
    return placed, remaining, free


def _norm_utilization(v):
    """面积法兜底利用率归一：只接受 (0, 1]，其它一律回落默认值。

    口径来源：规则库 nesting.utilization 与 BOM 材料费折算共用这一个数
    （backend/bom_master_data.py 板材计价处同样按 (0,1] 归一）。
    填 0 / 12 / 非数字都不能让张数变成 0 或无穷。
    """
    try:
        u = DEFAULT_UTILIZATION if v is None else float(v)
    except (TypeError, ValueError):
        u = DEFAULT_UTILIZATION
    return u if 0.0 < u <= 1.0 else DEFAULT_UTILIZATION


def pack(pieces, sheet_specs, kerf=3.6, allow_rotate=True, max_pieces=None,
         utilization=None):
    """多规格毛板套裁。

    pieces      —— [{"w","h","qty","key","grain_locked"?}]（单位 mm）
    sheet_specs —— [SheetSpec]；新开板时选「放得下当前件且面积最小」的规格
    kerf        —— 锯路 mm（0 = 不计）
    max_pieces  —— 套裁件数上限，超出走面积法兜底；None=用模块级 MAX_PIECES
    utilization —— 面积法兜底用的利用率（规则库 nesting.utilization）；
                   非法值（<=0 / >1 / 非数字）回落 DEFAULT_UTILIZATION
    返回 dict：
      sheets        张数（按规格分别统计 + 合计）
      bins          每张板的布局（spec/placed/net_area/used_area）
      unplaced      放不下的件（超板尺寸 → 需拼接或特殊采购）
      net_area_m2   净件面积
      sheet_area_m2 毛板面积
      utilization   利用率（净/毛）
    """
    # nesting 的 max_pieces / kerf 在「工艺规则」页可编辑，填 0、负数、非数字
    # 都不能把整套裁降级为面积法（张数会系统性偏离真实排样）。
    try:
        limit = MAX_PIECES if max_pieces is None else int(max_pieces)
    except (TypeError, ValueError):
        limit = MAX_PIECES
    if limit <= 0:
        limit = MAX_PIECES
    try:
        kerf = float(kerf)
    except (TypeError, ValueError):
        kerf = 0.0
    if kerf < 0:                      # 负锯路等于把件缩小 -> 张数虚低、利用率虚高
        kerf = 0.0
    util_in = _norm_utilization(utilization)
    specs = [s for s in (sheet_specs or []) if s and s.w > 0 and s.h > 0]
    if not specs:
        return {"sheets": 0, "by_spec": {}, "bins": [], "unplaced": list(pieces or []),
                "net_area_m2": 0.0, "placed_net_area_m2": 0.0, "unplaced_area_m2": 0.0,
                "sheet_area_m2": 0.0, "utilization": 0.0,
                "note": "无毛板规格"}
    specs = sorted(specs, key=lambda s: -s.area)

    # 展开件（qty → 多个实例），按面积降序（BSSF 的标准预处理）
    flat = []
    for p in (pieces or []):
        try:
            q = int(float(p.get("qty") or 1))
        except (TypeError, ValueError):
            q = 1
        q = max(1, q)
        for _ in range(q):
            flat.append({"w": float(p.get("w") or 0), "h": float(p.get("h") or 0),
                         "key": p.get("key", ""),
                         "grain_locked": bool(p.get("grain_locked"))})
    if len(flat) > limit:
        return _area_fallback(flat, specs, kerf,
                              "件数 %d 超上限 %d" % (len(flat), limit), util_in)
    flat.sort(key=lambda r: (-(r["w"] * r["h"]), -max(r["w"], r["h"])))

    net = sum(r["w"] * r["h"] for r in flat) / 1e6
    placed_net = 0.0                    # mm2：真正排到板上的净面积（利用率分子）
    bins, unplaced = [], []
    remaining = flat
    guard = 0
    while remaining and guard <= len(flat) + 4:
        guard += 1
        head = remaining[0]
        cand = []
        for s in specs:
            ok_w = (head["w"] + kerf <= s.w + 1e-9 and head["h"] + kerf <= s.h + 1e-9)
            ok_r = (not head["grain_locked"]
                    and head["h"] + kerf <= s.w + 1e-9
                    and head["w"] + kerf <= s.h + 1e-9)
            if ok_w or (allow_rotate and ok_r):
                cand.append(s)
        if not cand:
            unplaced.append(head)
            remaining = remaining[1:]
            continue
        spec = min(cand, key=lambda s: s.area)      # 能放下就开最小的板
        placed, rest, free = pack_one_sheet(
            spec, remaining, kerf=kerf, allow_rotate=allow_rotate)
        if not placed:
            # 理论上不会发生（cand 已保证首件放得下）；防死循环
            unplaced.append(head)
            remaining = remaining[1:]
            continue
        _pn = sum(float(x["src_w"] or 0) * float(x["src_h"] or 0) for x in placed)
        placed_net += _pn
        bins.append({
            "spec": "%gx%g" % (spec.w, spec.h),
            "spec_name": spec.name,
            "placed": placed,
            "pieces": len(placed),
            "net_area_m2": round(_pn / 1e6, 4),
        })
        remaining = rest

    by_spec = {}
    for b in bins:
        by_spec[b["spec"]] = by_spec.get(b["spec"], 0) + 1
    # 逐板累计毛板面积（多规格时必须按实际用的规格累加，不能只算一次）
    sheet_area = 0.0
    _smap = {"%gx%g" % (s.w, s.h): s for s in specs}
    for b in bins:
        sp = _smap.get(b["spec"])
        if sp is not None:
            sheet_area += sp.area
    sheet_area /= 1e6
    # 口径来源：利用率 = 「排上板的净面积 / 毛板面积」。此前分子用的是全部需求
    # 净面积，超出毛板尺寸、根本没排进去的件也算进分子 -> 出现「利用率 151%」
    # 这种不可能的数，报价端据此把板材成本算低（张数 1 张却按 4.5 平米报销）。
    placed_m2 = placed_net / 1e6
    util = (placed_m2 / sheet_area) if sheet_area > 0 else 0.0
    return {
        "sheets": len(bins),
        "by_spec": by_spec,
        "bins": bins,
        "unplaced": unplaced,
        "net_area_m2": round(net, 4),                 # 需求侧（含未排入的件）
        "placed_net_area_m2": round(placed_m2, 4),    # 实际排到板上的
        "unplaced_area_m2": round(max(0.0, net - placed_m2), 4),
        "sheet_area_m2": round(sheet_area, 4),
        "utilization": round(util, 4),
        "kerf": kerf,
        "note": "" if not unplaced else "有 %d 件超出毛板尺寸，需拼接或另行采购" % len(unplaced),
    }


def _area_fallback(flat, specs, kerf, why, utilization=None):
    """件数过多时的面积估算法（与旧口径一致，仅作兜底）。

    利用率取调用方传进来的规则库 nesting.utilization，与 BOM 材料费
    「平米→张」折算同源；这里写死常数会让同一份报价的「板材张数」和
    「板材材料费」用两个不同利用率。
    """
    net = sum(r["w"] * r["h"] for r in flat) / 1e6
    spec = max(specs, key=lambda s: s.area)
    raw = spec.area / 1e6
    util = _norm_utilization(utilization)
    sheets = int(math.ceil(net / (raw * util))) if raw > 0 else 0
    return {
        "sheets": sheets, "by_spec": {"%gx%g" % (spec.w, spec.h): sheets},
        "bins": [], "unplaced": [], "net_area_m2": round(net, 4),
        "placed_net_area_m2": round(net, 4), "unplaced_area_m2": 0.0,
        "sheet_area_m2": round(sheets * raw, 4),
        "utilization": round(net / (sheets * raw), 4) if sheets and raw else 0.0,
        "kerf": kerf, "note": "%s → 面积法兜底（利用率 %g）" % (why, util),
    }
