# -*- coding: utf-8 -*-
"""工艺规则计算：孔位工时、铰链数量、外购备损。

这三个量过去在代码里是"隐形的"：
  · 钻孔工序 times 恒 = 1（不论板上有 8 个孔还是 80 个孔）→ 工时严重低估；
  · 铰链恒 = 门数 × 2（2000mm 高门板实际要 4 只/扇）→ 采购不足；
  · 五金采购量 = 净需求（没有一点备损）→ 现场零头缺件。

现在全部由 `backend/biz_rule_store` 驱动（可落库、前端可调），本模块只负责
「几何/件名 → 数量」的确定性换算，不读图纸、不调模型。
"""

import math

from backend import biz_rule_store as RS
from common.spec_geom import edge_sides as _edge_sides_geom


# ---------------------------------------------------------------- 见光边（工艺口径）
def panel_words_of(cfg=None):
    """板件识别词表（前端「工艺规则」页可改）。

    ★ 2026-10-30 收敛：唯一来源是规则库 `panel_words`；CONFIG 的
    `furnishing_usage.panel_words` 可追加覆盖。spec_geom.is_panel 的
    内置默认仅作纯函数兜底，**业务调用一律先查这里** —— 此前材料层与用量层
    直接用内置词表，用户改规则库后两处不跟着变。
    """
    words = None
    try:
        er = RS.get("panel_words") or []
        if er:
            words = list(er)
    except Exception:                                        # noqa: BLE001
        words = None
    ov = ((cfg or {}).get("furnishing_usage") or {}).get("panel_words")
    if ov:
        base = list(words or [])
        for w in ov:
            if w not in base:
                base.append(w)
        words = base
    return words


def edge_sides_of(name, cfg=None):
    """件名 → 见光边集合。**唯一**带规则库的入口。

    `common.spec_geom.edge_sides` 是纯计算（词表作参数），本函数负责
    「规则库 / CONFIG 覆盖 → 纯计算」这一段，供材料层与用量层共用。
    此前两处各自读词表、各自兜底，`_edge_sides_of` 还要反向 import 材料层，
    形成 `usage → materials` 的单向耦合 —— 改一处忘另一处就分叉。
    """
    kw = {}
    try:
        er = RS.get("edge_sides") or {}
        for k in ("none_words", "four_words", "three_words"):
            if er.get(k):
                kw[k] = er[k]
        if er.get("default"):
            kw["default"] = tuple(er["default"])
    except Exception:                                        # noqa: BLE001
        pass
    ov = ((cfg or {}).get("furnishing_usage") or {}).get("default_edges")
    if isinstance(ov, (list, tuple)) and len(ov) == 4:
        kw["default"] = tuple(1 if v else 0 for v in ov)
    return _edge_sides_geom(str(name or ""), **kw)


# ---------------------------------------------------------------- 孔位
def _hit(name, words):
    return any(str(w) in name for w in (words or []) if w)


def hole_count(part, L, W, T=0.0):
    """按件类型 + 尺寸算孔数。返回 dict（system/cup/pin/total）。

    口径（与家具排钻工艺一致）：
      · 系统孔（32mm 排）：侧板/立板/竖板每侧 `rows` 条孔列，距边 `margin`，
        沿长边以 `pitch` 均布 → 每条 `floor((L-2*margin)/pitch)+1` 个孔，两侧翻倍；
      · 铰链杯孔：门板按「铰链数 × per_hinge」；
      · 层板销孔：层板两侧各 `per_side` 个；
      · 背板槽不按孔计（是铣槽，进「开料/铣型」工时）。
    读不到尺寸（L/W=0）时返回全 0，由调用方决定是否回落 1 次工时。
    """
    rules = RS.get("hole_rules") or {}
    if not (rules.get("enabled", True)):
        return {"system": 0, "cup": 0, "pin": 0, "total": 0, "detail": "孔位规则已关闭"}
    name = str(part.get("name") or "")
    L = float(L or 0)
    W = float(W or 0)
    if L <= 0 or W <= 0:
        return {"system": 0, "cup": 0, "pin": 0, "total": 0, "detail": "缺尺寸"}

    sysc = cup = pin = 0
    sh = rules.get("system_hole") or {}
    if _hit(name, sh.get("words")):
        pitch = float(sh.get("pitch") or 32) or 32.0
        margin = float(sh.get("margin") or 37) or 0.0
        rows = int(sh.get("rows") or 2)
        span = max(0.0, L - 2 * margin)
        per_col = int(math.floor(span / pitch)) + 1 if span > 0 else 0
        sysc = per_col * rows

    hc = rules.get("hinge_cup") or {}
    if _hit(name, hc.get("words")):
        per_hinge = int(hc.get("per_hinge") or 1)
        cup = hinge_per_door(part) * per_hinge

    sp = rules.get("shelf_pin") or {}
    if _hit(name, sp.get("words")):
        pin = int(sp.get("per_side") or 2) * 2

    total = sysc + cup + pin
    return {"system": sysc, "cup": cup, "pin": pin, "total": total,
            "detail": "系统孔%d/杯孔%d/销孔%d" % (sysc, cup, pin)}


def hole_times(part, L, W, T=0.0):
    """钻孔工序 times（次）。按 `holes_per_time` 折算；无孔返回 0。"""
    rules = RS.get("hole_rules") or {}
    res = hole_count(part, L, W, T)
    total = res["total"]
    if total <= 0:
        return 0.0
    per = int(rules.get("holes_per_time") or 1)
    per = per if per > 0 else 1
    n = total / float(per)
    return float(math.ceil(n)) if n >= 1 else round(n, 2)


# ---------------------------------------------------------------- 铰链
def hinge_rules_list():
    """[[门高上限mm, 每扇个数], …]，按上限升序。"""
    raw = RS.get("hinge_rules")
    out = []
    if isinstance(raw, (list, tuple)):
        for it in raw:
            try:
                if isinstance(it, (list, tuple)) and len(it) >= 2:
                    out.append((float(it[0]), int(it[1])))
                elif isinstance(it, dict):
                    out.append((float(it.get("max_height_mm", it.get("门高上限_mm", 0))),
                                int(it.get("count", it.get("个数", 2)))))
            except (TypeError, ValueError):
                continue
    if not out:
        out = [(1200, 2), (1800, 3), (2200, 4), (10 ** 9, 5)]
    return sorted(out, key=lambda x: x[0])


def span_of_spec(spec):
    """spec → 长边(mm)：取串里最大数（门板通常「高×宽×厚」）。"""
    nums = []
    buf = ""
    for ch in str(spec or "") + " ":
        if ch.isdigit() or ch == ".":
            buf += ch
        else:
            if buf:
                try:
                    v = float(buf)
                except ValueError:
                    v = 0.0
                if v > 0:
                    nums.append(v)
                buf = ""
    return max(nums) if nums else 0.0


def count_for_height(height_mm, rules=None):
    """门高 → 每扇铰链数。

    `rules` 可显式传入（调用方已有 CONFIG 覆盖后的规则表时），
    不传则读规则库。**唯一**档位查表实现——`cad_hardware_rules.hinge_need`
    与 `hinge_per_door` 都走这里，避免两份 for/break 各自演化。
    """
    h = float(height_mm or 0)
    rs = rules if rules else hinge_rules_list()
    if not rs:
        return 2
    for lim, cnt in rs:
        if h <= lim:
            return int(cnt)
    return int(rs[-1][1])


def hinge_per_door(part):
    """单扇门铰链数（读 spec 长边；读不到 → 2 只，符合各厂最低配置）。"""
    h = span_of_spec(part.get("spec"))
    return count_for_height(h) if h else 2


# ---------------------------------------------------------------- 外购备损
def loss_rate_for(name, unit=""):
    """外购件备损率。返回 (rate, 说明)。"""
    cfg = RS.get("purchase_loss") or {}
    if not cfg.get("enabled", True):
        return 0.0, "备损已关闭"
    nm = str(name or "")
    if _hit(nm, cfg.get("skip_words")):
        return 0.0, "不适用备损"
    if _hit(nm, cfg.get("precious_words")):
        return float(cfg.get("precious") or 0.01), "贵重五金"
    return float(cfg.get("general") or 0.02), "普通五金"


def _need_ceil(unit, cfg):
    u = str(unit or "").strip().lower()
    return any(str(x).lower() == u for x in (cfg.get("ceil_units") or []))


def apply_purchase_loss(rows):
    """对一批部件行应用备损：qty → 采购量，原需求存 `qty_need`。

    只处理 `make_type == 外购`（或 category 非材料）的行；板材/封边条/油漆等
    按米/张计价的材料不走「按件向上取整」（ceil 到整米会把 23.15m 变成 24m，失真）。

    返回调整行数。每行 remark 追加「含备损 x%」，保证 BOM 上看得见来源。
    """
    cfg = RS.get("purchase_loss") or {}
    if not cfg.get("enabled", True):
        return 0
    n = 0
    for r in (rows or []):
        if not isinstance(r, dict):
            continue
        mk = str(r.get("make_type") or "")
        cat = str(r.get("category") or "")
        # 只处理明确的外购件：make_type=外购 或 category=外购件。
        # 空/未判定的行一律不动（宁可少算备损，也不给自制件加出一个"采购量"）。
        if mk != "外购" and cat != "外购件":
            continue
        try:
            q = float(r.get("qty") or 0)
        except (TypeError, ValueError):
            continue
        if q <= 0:
            continue
        unit = r.get("purchase_unit") or r.get("unit") or ""
        rate, why = loss_rate_for(r.get("name") or r.get("part_no"), unit)
        if rate <= 0:
            continue
        need = q
        buy = q * (1.0 + rate)
        if _need_ceil(unit, cfg) or not unit:
            buy = float(math.ceil(buy - 1e-9))
        else:
            buy = round(buy, 3)
        if buy <= need:
            continue
        r["qty_need"] = need
        r["qty"] = buy
        old = str(r.get("remark") or "")
        r["remark"] = (old + "；" if old else "") + "含备损%d%%（%s，需求%g→采购%g）" % (
            round(rate * 100), why, need, buy)
        n += 1
    return n
