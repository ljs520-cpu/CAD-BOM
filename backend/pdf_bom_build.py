# -*- coding: utf-8 -*-
"""pdf_bom_build —— 矢量 PDF 图纸 → 结构 BOM（对标 DWG 三层解析）。

链路（与 DWG 同构，AI 只做复核/补缺）：
  ① 确定性事实  backend.pdf_vector_facts.extract_facts
      标题栏 / 技术要求 / 总尺寸 / 剖面规格表 / 图注 / 紧固件（OCR + 矢量）
  ② 规则建树    build_bom（本模块）
       结构件数量按「榀数 × 坡数 / 跨数」推算，配件按图注登记；
       图纸没有明细表 → 数量一律标 qty_pending（待人工核对），绝不静默当准确值。
  ③ AI 复核     review_pdf_bom（本模块）
       只允许用图面证据修正名称/规格/材质/数量，并可补「图面明确标出」的漏行；
       标题栏材质为 * 或空 → 所有材质强制留空，不猜牌号。

输出与 cad_recognize 完全同构：(parts, None, log, tb_meta)，
下游 _cad_product_identity / _cad_finalize_enrich / build_tree 原样复用。
"""
from __future__ import annotations

import json
import math
import os
import re

# ★ 2026-11-03：结构图配件族的名称与「图注规则数量」收口到 common.frame_members，
#   与三维装配、装配示意图共用一份口径（以前三处各写一遍 → BOM 有 2 根、三维 0 根）。
from common.frame_members import HANGER_NAME as _HANGER_NAME, HANGER_QTY as _HANGER_QTY
from common.num_parse import to_qty as _safe_qty, to_row_index as _as_index

_BUILD_VER = 1

_BAD_VALUES = {"未知", "待定", "不详", "无法识别", "其他", "其它", "无",
               "-", "—", "none", "null", "n/a", "na", "unknown", "tbd", "*"}

_MAX_EXTRA = 6          # AI 最多补几行（再多也看不过来）
_MAX_TEXT_ITEMS = 140   # 提示词里最多带多少条图面文字


# ============ 0. 小工具 ============

def _clean(v, maxlen=120):
    """去引号/空白，挡掉伪值；非法类型返回空串。"""
    if v is None or isinstance(v, (dict, list, tuple, bool)):
        return ""
    s = str(v).strip().strip('"').strip("'")
    s = re.sub(r"\s+", " ", s)
    if s.lower() in _BAD_VALUES:
        return ""
    return s[:maxlen]


def _norm(s):
    """比对口径：小写、去空白、× / * → x。"""
    s = str(s or "").lower()
    s = s.replace("×", "x").replace("*", "x").replace("✕", "x")
    s = s.replace("（", "(").replace("）", ")")
    return re.sub(r"\s+", "", s)


def _has_cjk(s):
    return bool(re.search(r"[\u4e00-\u9fff]", str(s or "")))


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _cx(cancel_event):
    if cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)():
        raise InterruptedError("用户取消了解析")


def _vlm_cfg():
    """惰性取 vlm 配置；取不到就给空 dict（= 不调模型）。"""
    try:
        from backend import engine_bom as _e
        return dict((_e.CONFIG or {}).get("vlm", {}) or {})
    except Exception:                                          # noqa: BLE001
        return {}


# ============ 1. 规则建树（② 确定性主干） ============

def _row(name, spec="", material="", qty=1, unit="件", category="部件",
         make_type="自制", remark="", qty_pending=True, features=None,
         product="", qty_basis="",
         ocr_score=None, rule_inferred=None):
    """与 DWG 明细表行同构的部件行（下游归一化/计价/建树直接吃）。

    · parent 留空 → build_tree 归到产品下的「未分类」，不会凭空造部件；
    · qty_pending=True → 下游 remark 自动追加「数量待核对」；
    · material 留空 → 缺材质由现有缺口清单暴露，不塞占位值；
    · qty_basis 非空 = 数量来自结构推算/程序数图（确定性口径），AI 复核不得覆盖。
    · ocr_score（可选，0-1）= OCR 识别这条标注文字的最低分，来自 facts.callouts[*].ocr_score_min。
    · rule_inferred（可选，bool）= True 表示这行是结构推算/程序补的、图上没有直接给标注。

    新增 confidence_numeric（0-1）= 综合置信度：
      ocr_score 高（≥0.85）+ 不是规则补的 → 0.8
      ocr_score 中等（0.6-0.85）→ 0.6
      ocr_score 低（<0.6）或规则补的 → 0.4
      纯规则补的（ocr_score=None, rule_inferred=True）→ 0.3（待人工确认）
    """
    # 计算 confidence_numeric（分项评分，向后兼容：旧消费者忽略即可）
    conf = None
    if rule_inferred and ocr_score is None:
        conf = 0.3
    elif rule_inferred:
        conf = max(0.3, min(0.6, ocr_score * 0.7))   # 规则补 + 有 OCR 证据
    elif ocr_score is not None:
        if ocr_score >= 0.85:
            conf = 0.8
        elif ocr_score >= 0.6:
            conf = 0.6
        else:
            conf = 0.4
    return {
        "part_no": "",
        "name": str(name or "").strip(),
        "spec": str(spec or "").strip(),
        "material": str(material or "").strip(),
        "qty": max(1, _int(qty) or 1),
        "unit": unit,
        "usage_unit": unit,
        "purchase_unit": unit,
        "category": category,
        "part_type": "",
        "make_type": make_type,
        "level": 1,
        "parent": "",
        "node_type": "P",
        "source": "",
        "detail": str(remark or "").strip(),
        "remark": str(remark or "").strip(),
        "processes": [],
        "procs": [],
        "features": list(features or []),
        "_src": "pdf_vector",
        "qty_pending": bool(qty_pending),
        "_qty_basis": str(qty_basis or ""),
        "product_prefix": str(product or ""),
        "product_name": str(product or ""),
        # —— 新增 confidence 分项评分（向后兼容：旧消费者忽略即可）——
        "ocr_score": ocr_score,
        "rule_inferred": bool(rule_inferred) if rule_inferred is not None else None,
        "confidence_numeric": round(conf, 2) if conf is not None else None,
    }


def _profile_for(profiles, *aliases):
    """在剖面表事实里按名称找规格（承重柱/斜梁共用同一剖面）。"""
    for p in profiles or []:
        for nm in (p.get("names") or []):
            s = str(nm)
            if any(a and a in s for a in aliases):
                return p
    return None


def _qty_plan(dims, purlin_ref=None):
    """按结构布局推算数量（图面没有明细表，数量只能算 + 标待核对）。

    6 榀 × 5 跨的框架：每一榀两根长边柱都算承重柱（含两端山墙的角柱，共 12 根）；
    侧柱只有两端山墙正中各 1 根，立在檐口梁上（共 2 根，不是落地角柱）；
    屋面方管每坡 3 条、屋檐方管每坡 1 条（从轴测图数出的排布）。

    ★ 2026-11-02（用户实报「PDF 走 vlm 还是没解析出想要的数据」）：
      传了 purlin_ref（程序用矢量平行线数出来的檩条根数）时，**以数图结果为准**：
      屋面方管 = 数到的檩条根数，檐口方管 = 两端各 1 条（共 2 条）。
      数不准时调用方不会传（见 frontend.biz_3d_draw_facts._count_purlins），
      此时完全退回上面的跨数推算，口径与原来一致。
    """
    fc = _int((dims or {}).get("frame_count"))
    bc = _int((dims or {}).get("bay_count"))
    q, why = {}, {}

    if fc >= 2:
        # ★ 2026-11-02（对照结构图逐榀核对）：每一榀的长边两侧各 1 根承重柱，
        #   两端山墙的角柱也是承重柱 → 共 fc×2 根；侧柱只出现在两端山墙正中，
        #   立在檐口梁上、从檐口顶到屋脊（各 1 根，共 2 根）。
        q["col"] = fc * 2
        why["col"] = "结构推算：%d 榀 × 2 根长边承重柱（两端山墙角柱同口径）" % fc
        q["rafter"] = fc * 2
        why["rafter"] = "结构推算：%d 榀 × 2 坡（每榀左右各 1 根）" % fc
        q["gable"] = 2
        why["gable"] = "结构推算：两端山墙正中各 1 根侧柱（立在檐口梁上，共 2 根）"
        q["plates_interior"] = q["col"]
        why["plates_interior"] = "结构推算：每根长边承重柱脚 1 块（共 %d 根）" % q["col"]
        q["plates_gable"] = q["gable"]
        why["plates_gable"] = ("结构推算：山墙中柱脚 1 块/根（共 %d 根，垫在檐口标高）"
                               % q["gable"])
        q["ridge"] = fc
        why["ridge"] = "结构推算：每榀屋脊 1 件"
        q["hanger"] = _HANGER_QTY
        why["hanger"] = "图注：左/右悬挂管各 1 件"
        q["pins"] = (q["plates_interior"] + q["plates_gable"]) * 2
        why["pins"] = ("按图注节点：每个基座 2 根固定销（共 %d 座）"
                       % (q["plates_interior"] + q["plates_gable"]))
    if bc >= 1:
        q["eave"] = bc * 2
        why["eave"] = "结构推算：%d 跨 × 2 坡，每跨 1 条" % bc
        q["roof"] = bc * 2 * 3
        why["roof"] = "结构推算：%d 跨 × 2 坡 × 每坡 3 条" % bc
        # 十字撑：长边墙两端开间各 1 组 X（两根一组），两侧长边墙共 4 组 = 8 根斜杆。
        q["braces"] = 8 if bc >= 2 else 4
        why["braces"] = ("结构推算：两端开间 × 两侧长边墙各 1 组 X（每根斜杆算 1 件，共 %d 根）"
                         % q["braces"])
        # ★ 2026-11-03（用户实报「红框圈出的支撑钢管没被建模」）：图面在每榀柱顶
        #   都画了一根横跨开间的支撑钢管（图注只在节点标 cross bar assemble，没有
        #   独立成品名）。按图面可见的 5 开间 × 2 长边墙 = 每跨每侧 1 根，共 bc×2 根。
        q["support"] = bc * 2
        why["support"] = ("结构推算：%d 开间 × 两侧长边墙各 1 根柱顶支撑钢管（共 %d 根，"
                          "图面未标独立截面 → 待人工确认）" % (bc, q["support"]))
        # ★ 2026-11-03（用户红框新漏件：屋面交叉支撑 / 交叉拉杆 / 斜撑）：
        #   柱间十字撑（8 根）是竖直面里的 X 形，**屋面交叉支撑**是屋面平面里沿跨度方向
        #   布置的另一族 X 形斜撑（图面 cross bar assemble 标注同时覆盖这两类节点）。
        #   数量：%d 开间 × 2 坡（双坡对称）× 每开间每坡 1 组 X × 2 根斜杆 = %d 根。
        #   截面图未标 → 借用同图最小屋面方管截面（60×60×2.5），标 confidence=low。
        q["roof_braces"] = bc * 4
        why["roof_braces"] = ("结构推算：%d 开间 × 双坡 × 每开间每坡 1 组 X × 2 根斜杆"
                              "（共 %d 根，图面未标独立截面 → 待人工确认）"
                              % (bc, q["roof_braces"]))
    # ★ 数图结果优先（只在「双坡对称」判据通过时才有值）
    pr = purlin_ref if isinstance(purlin_ref, dict) else {}
    _n_roof = _int(pr.get("count"))
    if _n_roof >= 2:
        q["roof"] = _n_roof
        why["roof"] = ("代码数图：双坡屋面共 %d 条檩条（图面 %s 条平行线，每坡 %s 条，"
                       "程序按矢量线确定性计数）"
                       % (_n_roof, pr.get("lines") or "?", pr.get("per_slope") or "?"))
        q["eave"] = 2
        why["eave"] = "代码数图：两端檐口各 1 条通长檐口方管（共 2 条）"
    return q, why


def _qty_basis_of(basis):
    """把「数量依据」归成机读类别：结构推算 / 程序数图 / 图注节点；空 = 没依据。"""
    s = str(basis or "")
    if s.startswith("代码数图"):
        return "count"
    if s.startswith("结构推算"):
        return "structure"
    if s.startswith("图注") or s.startswith("按图注"):
        return "callout"
    return ""


_STRUCT_ROWS = (
    # (族键, 名称, 剖面别名, 特征键)
    ("col", "承重柱", ("承重柱",), ()),
    ("rafter", "斜梁", ("斜梁",), ("cable_hole",)),
    ("gable", "侧柱", ("侧柱",), ()),
    ("eave", "屋檐方管", ("屋檐方管",), ()),
    ("roof", "屋面方管", ("屋面方管",), ("cable_hole",)),
)

_ACC_ROWS = (
    # (callout key, 名称, 数量键, 类别)
    ("wall_base", "边墙基座", "plates_interior", "部件"),
    ("gable_base", "山墙基座", "plates_gable", "部件"),
    ("base_pin", "基座固定销", "pins", "部件"),
    ("ridge", "屋脊角", "ridge", "部件"),
    ("hanger_tube", _HANGER_NAME, "hanger", "部件"),
    ("cross_bar", "十字撑", "braces", "部件"),
)

# ---- 紧固件（螺栓+螺母）数量口径 ------------------------------------------------
# 图面只写「M20X180 bolt and Nut」，既不写颗数也不写用在几处。能确定的是两件事，
# 全部来自图纸自身（②几何/规则，不靠模型）：
#   · 一处连接几颗 —— 被连接件的剖面表里画了几个螺栓孔（pdf_vector_facts 数矢量整圆）；
#   · 有几处这样的连接 —— 规格标注的引线指向哪种「节点件」，那种节点有几处。
# 只认节点件（屋脊角 / 承重柱 / 侧柱）：斜梁、檩条三种节点上都有，拿它们定位等于没定位。
# 一种规格只落一个节点、一个节点只落一种规格，按引线端点距离由近到远抢。
_FASTENER_NODES = (
    # (节点键, 节点名, 处数键, 节点件图注键, 剖面别名)
    ("ridge", "屋脊角节点", "ridge", "ridge", ("斜梁", "承重柱")),
    ("eave", "檐口角节点", "col", "column", ("承重柱",)),
    ("gable", "山墙节点", "gable", "gable_column", ("侧柱",)),
)
_FASTENER_REACH = 260.0     # 引线端点离节点件标注超过这么远（pt）就不算指向它
# 剖面表的英文表头（Gable Jamb / Side Leg, Roof Beam）画在带子上沿再往上 ~15pt，
# 和真图注同名。它们指「这一格剖面是哪个件」，不是「这个件在模型哪个节点」，
# 拿来当节点标注会把螺栓绑到表格上去（实测 M20X140 被 Gable Jamb 抢走）。
_PROFILE_HEADER_PAD = 45.0


def _node_owner_spots(facts):
    """节点件标注在图面上的位置 {图注键: [(x, y)…]}，剔掉剖面表里的同名表头。"""
    band = facts.get("profile_band") or []
    out = {}
    for c in facts.get("callouts") or []:
        pts = []
        for box in (c.get("at") or []):
            try:
                x0, y0, x1, y1 = box
            except (TypeError, ValueError):
                continue
            cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
            if len(band) == 4 and (band[0] - 6 <= cx <= band[2] + 6
                                   and band[1] - _PROFILE_HEADER_PAD <= cy <= band[3] + 6):
                continue
            pts.append((cx, cy))
        if pts:
            out[str(c.get("key") or "")] = pts
    return out


def _bind_fastener_nodes(facts, qty):
    """规格 → 节点：{spec: (节点键, 距离pt)}。绑不上就不绑（宁可留待核对，不瞎乘）。"""
    spots = _node_owner_spots(facts)
    cands = []
    for f in facts.get("fasteners") or []:
        spec = _clean(f.get("spec"), 40)
        if not spec:
            continue
        pts = [(float(l.get("x") or 0), float(l.get("y") or 0))
               for l in (f.get("leads") or []) if isinstance(l, dict)]
        pts += [((x0 + x1) / 2.0, (y0 + y1) / 2.0)
                for x0, y0, x1, y1 in [b for b in (f.get("at") or []) if _is_box(b)]]
        if not pts:
            continue
        for nkey, _nn, qkey, owner, _al in _FASTENER_NODES:
            op = spots.get(owner) or []
            if not op or not _int(qty.get(qkey)):
                continue
            d = min(math.hypot(px - ox, py - oy) for px, py in pts for ox, oy in op)
            if d <= _FASTENER_REACH:
                cands.append((round(d, 1), spec, nkey))
    cands.sort()
    bound, used_spec, used_node = {}, set(), set()
    for d, spec, nkey in cands:
        if spec in used_spec or nkey in used_node:
            continue
        used_spec.add(spec)
        used_node.add(nkey)
        bound[spec] = (nkey, d)
    return bound


def _is_box(b):
    return isinstance(b, (list, tuple)) and len(b) == 4


def _node_holes(profiles, nkey):
    """这个节点一处连接几颗 = 被连接件剖面里画的螺栓孔数（0 = 剖面没画孔）。"""
    aliases = ()
    for key, _nn, _qk, _ow, al in _FASTENER_NODES:
        if key == nkey:
            aliases = al
    prof = _profile_for(profiles, *aliases) if aliases else None
    holes = _int((prof or {}).get("holes"))
    if holes:
        return holes, prof
    # 本节点这件没画孔（如屋檐方管只有外形）→ 借同图最大孔数：螺栓是穿过两件拧的，
    # 一件画了孔就是这处连接的颗数。借来的要在备注里写清楚是谁的孔。
    best, bp = 0, None
    for p in profiles or []:
        if _int(p.get("holes")) > best:
            best, bp = _int(p["holes"]), p
    return best, bp


def _fastener_rows(facts, profiles, qty, product, log):
    """紧固件行：数量 = 剖面表孔数 × 节点处数；绑不到节点/没画孔 → 回退原来的 1 + 待核对。"""
    bound = _bind_fastener_nodes(facts, qty)
    names = {str(c.get("key") or ""): str(c.get("name") or "")
             for c in (facts.get("callouts") or [])}
    rows = []
    for f in (facts.get("fasteners") or []):
        spec = _clean(f.get("spec"), 40)
        if not spec:
            continue
        nkey, dist = bound.get(spec) or ("", 0.0)
        holes, prof = _node_holes(profiles, nkey) if nkey else (0, None)
        nodes = _int(qty.get(next((q for k, _n, q, _o, _a in _FASTENER_NODES
                                   if k == nkey), ""))) if nkey else 0
        if not (holes and nodes):
            rows.append(_row("%s 螺丝" % spec, spec=spec, qty=1, unit="套",
                             category="外购件", make_type="外购",
                             remark="图面标注规格，未标数量 → 待核对", product=product))
            log.append("[pdf] 紧固件 %s：剖面没画螺栓孔或没绑上节点 → 数量留 1 待核对" % spec)
            continue
        nname = next((n for k, n, _q, _o, _a in _FASTENER_NODES if k == nkey), nkey)
        owner = names.get(next((o for k, _n, _q, o, _a in _FASTENER_NODES
                                if k == nkey), ""), "")
        ptag = "/".join(str(x) for x in ((prof or {}).get("names") or [])) or "剖面"
        basis = ("结构推算：剖面表 %s 画 %d 个螺栓孔 × %s %d 处"
                 "（「%s」标注引线 %.0fpt 内就近指向%s）"
                 % (ptag, holes, nname, nodes, spec, dist, owner or nname))
        rows.append(_row("%s 螺丝" % spec, spec=spec, qty=holes * nodes, unit="套",
                         category="外购件", make_type="外购",
                         remark="%s；数量按孔数推算 → 待核对" % basis,
                         product=product, qty_basis=_qty_basis_of(basis)))
        log.append("[pdf] 紧固件 %s = %d 孔 × %d 处 = %d（%s）"
                   % (spec, holes, nodes, holes * nodes, nname))
    return rows


# ★ 2026-11-03（用户实报「BOM 比三维清单少了很多」）：三维按图补画了山墙抗风钢缆，
#   BOM 里却没有这一行 → 同一张图两条链路两个口径。这里按三维同一算法补行：
#   两端山墙各一组「檐口两角 → 屋脊」V 形拉结 = 2 × 2 = 4 根。
#   **有出处才补**：图面必须写着钢缆孔标注（holes for cable），否则一行都不出。
_CABLE_LABELS = ("cable", "钢缆")


def _cable_feature_names(facts):
    """图面上「钢缆安装孔」类标注的原文（没有 → 空列表，不补行）。"""
    out = []
    for f in (facts or {}).get("features") or []:
        txt = "%s %s" % (f.get("key") or "", f.get("name") or "")
        low = txt.lower()
        if any(k in low for k in _CABLE_LABELS):
            nm = _clean(f.get("name"), 60)
            if nm and nm not in out:
                out.append(nm)
    return out


def _cable_rows(facts, product, log):
    """山墙抗风钢缆行：数量按两端山墙的 V 形拉结推算，出处=图面钢缆孔标注。

    三个条件缺一个就不出这行（宁可少一行，不造图上没有的件）：
      · 图面写着钢缆安装孔类标注（holes for cable）；
      · 尺寸里读得出榀数 ≥ 2（否则连「两端山墙」都无从谈起）；
      · 图注里有屋脊角（拉结上端钉在屋脊上，没脊=不是双坡框架）。
    """
    labels = _cable_feature_names(facts)
    if not labels:
        return []
    dims = facts.get("dimensions") or {}
    fc = _int(dims.get("frame_count"))
    if fc < 2:
        return []
    keys = {str(c.get("key") or "") for c in (facts.get("callouts") or [])}
    if "ridge" not in keys:
        return []
    # 只有「两端山墙各 2 根（檐口两角→屋脊）」这一种画法，跨数再多也不加：
    # 中间榀之间的拉结在图上是另一族线，代码没数准 → 不猜。
    q = 4
    basis = ("结构推算：两端山墙各一组「檐口两角 → 屋脊」V 形拉结"
             "（2 面 × 每面 2 根 = 4 根，与三维补画同一算法）")
    remark = "%s；出处=图注「%s」，图面未标根数 → 待核对" % (basis, "、".join(labels))
    log.append("[pdf] 山墙抗风钢缆：%d 根（出处=%s）" % (q, "、".join(labels)))
    # 材质留空：「钢缆」是构件类型不是材质（见 biz_part_type 的型/质分列口径）
    return [_row("山墙抗风钢缆", qty=q, unit="根",
                 category="部件", make_type="外购", remark=remark,
                 features=labels, product=product,
                 qty_basis=_qty_basis_of(basis))]



def build_bom(facts, log=None):
    """facts → 部件行列表（确定性主干）。返回 list[dict]。"""
    log = log if log is not None else []
    facts = facts or {}
    title = facts.get("title") or {}
    product = str(title.get("name") or title.get("drawing_name") or "").strip()
    profiles = facts.get("profiles") or []
    callouts = {str(c.get("key") or ""): c for c in (facts.get("callouts") or [])}
    features = {str(f.get("key") or ""): str(f.get("name") or "")
                for f in (facts.get("features") or [])}
    dims = facts.get("dimensions") or {}
    qty, why = _qty_plan(dims, facts.get("purlin_ref"))

    rows = []

    # ---- 结构件：名称来自图注、规格来自剖面表 ----
    for key, name, aliases, feats in _STRUCT_ROWS:
        prof = _profile_for(profiles, *aliases)
        c = callouts.get(key)
        if prof is None and c is None:
            continue
        spec = str((prof or {}).get("spec") or "")
        q = qty.get(key)
        basis = why.get(key) or ""
        if q:
            remark = "%s；规格取自图面剖面表 %s" % (basis, spec) if spec else basis
        else:
            q = 1
            remark = "图纸未给数量 → 待核对"
            if spec:
                remark += "；规格取自图面剖面表 %s" % spec
        feat = [features[f] for f in feats if features.get(f)]
        # OCR score：这条标注文字的最低分（来自 facts.callouts[*].ocr_score_min）
        _ocr = (c.get("ocr_score_min") if c else None)
        rows.append(_row(name, spec=spec, qty=q, remark=remark, features=feat,
                         product=product, qty_basis=_qty_basis_of(basis),
                         ocr_score=_ocr))

    # ---- 配件/连接件：只有图注里出现才登记 ----
    for key, name, qkey, category in _ACC_ROWS:
        c = callouts.get(key)
        if not c:
            continue
        q = qty.get(qkey) if qkey else None
        basis = (why.get(qkey) if qkey else "") or ""
        if q:
            remark = basis
        else:
            q = 1
            remark = "图注只标做法、未标数量 → 待核对"
        _ocr = c.get("ocr_score_min")
        rows.append(_row(name, qty=q, remark=remark, category=category,
                         product=product, qty_basis=_qty_basis_of(basis),
                         ocr_score=_ocr))

    # ---- 紧固件：数量 = 剖面表孔数 × 节点处数（见 _fastener_rows） ----
    rows.extend(_fastener_rows(facts, profiles, qty, product, log))

    # ---- 柱顶支撑钢管：图面只在檐口节点标 cross bar assemble，用户红框指认的支撑管 ----
    #   图面没有独立部件名/截面 → 规格借用同节点檐口方管剖面（写明待人工确认），
    #   confidence=low 让低置信复核把它挑出来，不把它当确定结论。
    if callouts.get("cross_bar"):
        _ep = _profile_for(profiles, "屋檐方管", "檐口方管", "eave purlin")
        _sp = str((_ep or {}).get("spec") or "")
        _q = qty.get("support")
        if _q:
            _rm = why.get("support") or ""
            if _sp:
                _rm += "；图面未标该管独立截面，按同节点檐口方管 %s 示意（待人工确认）" % _sp
            else:
                _rm += "；图面未标截面（待人工确认）"
            _r = _row("柱顶支撑管", spec=_sp, qty=_q, remark=_rm,
                      product=product, qty_basis=_qty_basis_of(why.get("support")))
            _r["confidence"] = "low"
            rows.append(_r)

    # ---- 屋面交叉支撑：与柱间十字撑分开的另一族 X 撑（屋面平面内，用户红框标注）----
    #   图注 cross bar assemble 同时覆盖柱间+屋面两类节点，这里只补屋面 X 撑。
    #   截面图未标 → 借用最小屋面方管剖面（60×60×2.5），标 confidence=low + 待人工确认。
    if callouts.get("cross_bar"):
        _rp = _profile_for(profiles, "屋面方管", "檩条", "roof purlin")
        _rsp = str((_rp or {}).get("spec") or "")
        _rq = qty.get("roof_braces")
        if _rq:
            _rm = why.get("roof_braces") or ""
            if _rsp:
                _rm += "；图面未标独立截面，按同图最小屋面方管 %s 示意（待人工确认）" % _rsp
            else:
                _rm += "；图面未标截面（待人工确认）"
            _r = _row("屋面交叉支撑", spec=_rsp, qty=_rq, remark=_rm,
                      product=product, qty_basis=_qty_basis_of(why.get("roof_braces")))
            _r["confidence"] = "low"
            rows.append(_r)

    # ---- 山墙抗风钢缆：图面有钢缆孔标注才补（见 _cable_rows） ----
    rows.extend(_cable_rows(facts, product, log))

    # ---- 部件归属 + 主材长度/材质（backend.pdf_bom_structure，认不出就原样返回） ----
    # 用户实报（2026-11-03）「没挂所属部件」「没有调用派生材料的程序」：
    #   部件行挂上结构部件（parent），主材行带上下料长度与声明材质「方管」，
    #   下游 derive_analysis_materials 才能派生出材料行。失败不阻断主流程。
    try:
        from backend.pdf_bom_structure import enhance_rows as _enhance
        _enhance(rows, facts, log)
    except Exception as exc:                                   # noqa: BLE001
        log.append("[pdf] 部件/主材补强跳过（%s: %s）"
                   % (type(exc).__name__, str(exc)[:80]))

    log.append("[pdf] 规则建 BOM：%d 行（结构件 %d / 配件 %d / 紧固件 %d）"
               % (len(rows),
                  len([r for r in rows if r["category"] == "部件"
                       and r["make_type"] == "自制" and r["spec"]]),
                  len([r for r in rows if r["category"] == "部件"
                       and not (r["make_type"] == "自制" and r["spec"])]),
                  len([r for r in rows if r["category"] == "外购件"])))
    if rows:
        log.append("[pdf] 结构布局：%s" % (
            "、".join("%s×%s" % (r["name"], r["qty"]) for r in rows[:8])
            + ("…" if len(rows) > 8 else "")))
    if not product:
        log.append("[pdf] ⚠ 标题栏没读出名称 → 产品名将由调用方按文件名兜底")
    return rows


# ============ 2. AI 复核（③ 只补缺/校验） ============

def _corpus(facts):
    """图面文字全集（归一化）：AI 返回值必须能在这里找到出处。"""
    parts = []
    t = (facts or {}).get("title") or {}
    for k in ("name", "drawing_no", "material", "scale", "weight",
              "stage", "version", "format"):
        if t.get(k):
            parts.append(str(t[k]))
    for it in (facts or {}).get("text_items") or []:
        s = str((it or {}).get("t") or "").strip()
        if s:
            parts.append(s)
    for p in (facts or {}).get("profiles") or []:
        parts.extend([str(x) for x in (p.get("names") or [])])
        if p.get("spec"):
            parts.append(str(p["spec"]))
    for c in (facts or {}).get("callouts") or []:
        parts.extend([str(x) for x in (c.get("labels") or [])])
        if c.get("name"):
            parts.append(str(c["name"]))
    return _norm(" | ".join(parts))


def _num_set(facts):
    """图面出现过的数字集合（数量修正必须有出处）。"""
    out = set()
    for it in (facts or {}).get("text_items") or []:
        for n in re.findall(r"\d+(?:\.\d+)?", _norm((it or {}).get("t"))):
            out.add(n)
    return out


def _grounded(value, corpus):
    n = _norm(value)
    return bool(n) and n in corpus


def _grounded_spec(value, corpus, nums):
    if _grounded(value, corpus):
        return True
    got = re.findall(r"\d+(?:\.\d+)?", _norm(value))
    return bool(got) and all(n in nums for n in got)


def _text_excerpts(facts, limit=_MAX_TEXT_ITEMS):
    out, seen = [], set()
    for it in (facts or {}).get("text_items") or []:
        s = _clean((it or {}).get("t"), 80)
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
        if len(out) >= limit:
            break
    return out


def _facts_brief(facts):
    t = (facts or {}).get("title") or {}
    d = (facts or {}).get("dimensions") or {}
    lines = ["标题栏：名称=%s｜图号=%s｜材质=%s｜比例=%s｜幅面=%s｜版本=%s｜页=%s"
             % (t.get("name") or "", t.get("drawing_no") or "",
                t.get("material") or "", t.get("scale") or "",
                t.get("format") or "", t.get("version") or "", t.get("pages") or "")]
    req = (t.get("requirements") or {}).get("tech_requirements") or []
    if req:
        lines.append("技术要求：" + "；".join(str(x) for x in req))
    if d:
        lines.append("结构尺寸：" + "；".join("%s=%s" % (k, v) for k, v in d.items()))
    pr = (facts or {}).get("purlin_ref") or {}
    if pr.get("count"):
        lines.append("代码数图（矢量平行线，确定性）：屋面檩条 %s 条（每坡 %s 条，"
                     "共 %s 条线；数量已按此填，不要再自己数）"
                     % (pr.get("count"), pr.get("per_slope") or "?",
                        pr.get("lines") or "?"))
    profs = (facts or {}).get("profiles") or []
    if profs:
        lines.append("剖面规格表：" + "；".join(
            "%s=%s" % ("/".join(str(x) for x in (p.get("names") or [])), p.get("spec") or "")
            for p in profs))
    calls = (facts or {}).get("callouts") or []
    if calls:
        lines.append("图注（部件标注）：" + "；".join(
            "%s[%s]" % (c.get("name") or "", "/".join(str(x) for x in (c.get("labels") or [])))
            for c in calls))
    feats = (facts or {}).get("features") or []
    if feats:
        lines.append("图面特征（不是部件）：" + "；".join(
            str(f.get("name") or "") for f in feats))
    return "\n".join(lines)


def _build_prompt(rows, facts, n_images=0):
    lines = [
        "你是钢结构/框架图纸的 BOM 复核助手。",
        "程序已用「矢量 + OCR」从这张 PDF 里读出图面事实与 BOM 骨架（见下），"
        "请你结合随附的 %d 张图纸图像，只做两件事：" % n_images,
        "  A. 复核每一行：只有图面有明确证据时，才修正名称/规格/材质/数量；",
        "  B. 补充程序漏掉的、图上明确标出的部件（名称必须出现在图面文字里）。",
    ]
    if n_images > 1:
        lines.append(
            "（第 1 张是整页全景；其余是图面小字区域的**高清局部放大图** —— "
            "核对截面规格 / 数量 / 明细栏 / 引线标注时以局部放大图为准，"
            "整页图只用于判断整体结构。）")
    lines += [
        "",
        "【图纸事实】",
        _facts_brief(facts),
    ]
    texts = _text_excerpts(facts)
    if texts:
        lines.append("图面文字（OCR 节选）：")
        lines.append(json.dumps(texts, ensure_ascii=False))
    lines += ["", "【当前 BOM 骨架】（编号只用于对应行）"]
    for i, r in enumerate(rows, 1):
        lines.append("%d. %s | 规格 %s | 材质 %s | 数量 %s %s | 依据：%s"
                     % (i, r.get("name") or "", r.get("spec") or "未给",
                        r.get("material") or "未给", r.get("qty") or 1,
                        r.get("unit") or "", r.get("remark") or ""))
    lines += [
        "",
        "铁律：",
        "1. 标题栏「材质」为 * 或空 → 所有行的材质一律留空字符串，"
        "绝对不要填 Q235/钢/不锈钢/铝 等猜测值。",
        "2. 数量：程序按结构推算/数图给出的数量是确定性结果，**不要改写**；"
        "若你在图面看到明确数量且与程序不一致，只在 evidence 里写明，程序会保留原值。",
        "3. 规格（截面尺寸）只能来自剖面表或图面数值，不要按经验编型号。",
        "4. 名称只能来自图面标注，用图纸上的中文名；英文名不算。",
        "5. 找不到证据就保持原样（字段返回空字符串或 null，或直接不返回该行）。",
        "6. 「%s」这类图面特征不是部件，不要补成行。" % "、".join(
            str(f.get("name") or "") for f in (facts or {}).get("features") or []) if
        (facts or {}).get("features") else "6. 不要编造图面上没有的部件。",
        "",
        "只输出 JSON（不要解释、不要 ``` 围栏）：",
        '{"review":[{"index":1,"name":"","spec":"","material":"","qty":null,'
        '"evidence":"图面标注/剖面表原文"}],'
        '"extra":[{"name":"","spec":"","material":"","qty":null,"evidence":"..."}]}',
    ]
    return "\n".join(lines)


def _parse_json(text):
    """从模型输出里取 JSON 对象（先整体解析，失败再截首尾大括号重试）。

    不调 backend.cad_ai 的抽取器：那条导入会连带加载 engine_bom（数据库连接），
    本模块的单测/离线复核不该被数据库拖慢。
    """
    s = re.sub(r"^```[a-zA-Z0-9_+-]*\s*", "", str(text or "").strip())
    s = re.sub(r"\s*```$", "", s).strip()
    data = None
    try:
        data = json.loads(s)
    except Exception:                                          # noqa: BLE001
        data = None
    if data is None:
        i, j = s.find("{"), s.rfind("}")
        if i < 0 or j <= i:
            return {}
        try:
            data = json.loads(s[i:j + 1])
        except Exception:                                      # noqa: BLE001
            return {}
    if isinstance(data, list):
        return {"review": data}
    return data if isinstance(data, dict) else {}


def _image_part(path, cfg):
    """按语义层同一套降采样口径编码图片；失败返回 None（不阻断）。"""
    try:
        from backend.cad_ai import _img_part
        raw_side = cfg.get("ai_img_max_side")
        try:
            max_side = 0 if raw_side in (None, "") else max(0, int(raw_side))
        except (TypeError, ValueError):
            max_side = 0
        raw_px = cfg.get("ai_img_max_pixels")
        try:
            max_pixels = None if raw_px in (None, "") else max(0, int(raw_px))
        except (TypeError, ValueError):
            max_pixels = None
        return _img_part(path, max_side=max_side, max_pixels=max_pixels)
    except Exception:                                          # noqa: BLE001
        return None


def _ask_default(cfg, messages, timeout=None, max_tokens=4096):
    """默认调用：复用 cad_ai._vlm_chat（重试/退避/关思考/取消都在里面）。"""
    from backend.cad_ai import _vlm_chat
    try:
        _timeout = int(timeout or cfg.get("pdf_review_timeout_s") or 240)
    except (TypeError, ValueError):
        _timeout = 240
    res = _vlm_chat(cfg, messages, timeout=_timeout, max_tokens=max_tokens)
    try:
        return str(res["choices"][0]["message"]["content"] or "")
    except Exception:                                          # noqa: BLE001
        try:
            _err = str((res or {}).get("error") or "")[:200]
        except Exception:                                      # noqa: BLE001
            _err = ""
        raise RuntimeError("模型返回结构异常" + (("（服务端：%s）" % _err) if _err else ""))


def _apply_review(rows, data, facts, log):
    """把模型复核合并进行；返回 (修正行数, 新增行数)。

    只接受「图面能查到出处」的值：名称/材质要整串出现在图面文字里；
    规格要整串或全部数字出现在图面；数量必须是图面出现过的数字。
    标题栏材质为 * / 空 → 材质一律不写。
    """
    log = log if log is not None else []
    corpus = _corpus(facts)
    nums = _num_set(facts)
    tmat = str(((facts or {}).get("title") or {}).get("material") or "").strip()
    mat_locked = (not tmat) or tmat in ("*", "—", "-", "/", "N/A", "n/a")
    feats = {_norm(f.get("name")) for f in (facts or {}).get("features") or []
             if f.get("name")}
    existing = {_norm(r.get("name")) for r in rows}
    product = str((((facts or {}).get("title") or {}).get("name")) or "").strip()

    changed = 0
    seen = set()
    arr = data.get("review") or data.get("rows") or data.get("items") or []
    if isinstance(arr, dict):
        arr = [arr]
    for f in arr:
        if not isinstance(f, dict):
            continue
        idx = _as_index(f)
        if not idx or idx < 1 or idx > len(rows) or idx in seen:
            continue
        seen.add(idx)
        row = rows[idx - 1]
        fields = []

        name = _clean(f.get("name"), 80)
        if (name and _has_cjk(name) and name != row.get("name")
                and _grounded(name, corpus)):
            row["name"] = name
            fields.append("名称→%s" % name)

        sp = _clean(f.get("spec"), 80)
        if sp and sp != row.get("spec") and _grounded_spec(sp, corpus, nums):
            row["spec"] = sp
            fields.append("规格→%s" % sp)

        if not mat_locked:
            mat = _clean(f.get("material"), 60)
            if mat and mat != row.get("material") and _grounded(mat, corpus):
                row["material"] = mat
                fields.append("材质→%s" % mat)

        q = _safe_qty(f.get("qty"))
        if q and q != row.get("qty") and str(q) in nums:
            basis = str(row.get("_qty_basis") or "")
            if basis:
                # ★ 2026-11-02：结构推算 / 程序数图是确定性口径（①②），
                #   AI 属③只做校验 —— 数量可提异议但绝不覆盖。
                #   否则模型看不清时随手回 qty=1，而「1」几乎总能在图面文字里
                #   找到出处，闸门形同虚设（用户实报「数量全 1」正是这个坑）。
                label = {"structure": "结构推算", "count": "程序数图",
                         "callout": "图注节点"}.get(basis, "确定性推算")
                note = "AI 建议数量 %d（未采纳，以%s为准）" % (q, label)
                row["remark"] = ((row.get("remark") or "").strip()
                                 + "；" + note).strip("；")
                log.append("[pdf] AI 复核 第 %d 行「%s」建议数量 %d → 未采纳"
                           "（以%s为准）" % (idx, row.get("name") or "", q, label))
            else:
                row["qty"] = q
                row["qty_pending"] = True
                fields.append("数量→%d（待核对）" % q)

        if not fields:
            continue
        ev = _clean(f.get("evidence"), 120)
        row["_ai_review"] = True
        if ev:
            row["remark"] = ((row.get("remark") or "").strip()
                             + "；〔AI复核〕" + ev).strip("；")
        changed += 1
        log.append("[pdf] AI 复核 第 %d 行「%s」→ %s%s"
                   % (idx, row.get("name") or "", "、".join(fields),
                      ("（证据：%s）" % ev) if ev else ""))

    added = 0
    ex_arr = data.get("extra") or data.get("extras") or []
    if isinstance(ex_arr, dict):
        ex_arr = [ex_arr]
    for e in ex_arr:
        if not isinstance(e, dict) or added >= _MAX_EXTRA:
            continue
        name = _clean(e.get("name"), 80)
        if not name or not _has_cjk(name):
            continue
        if not _grounded(name, corpus) or _norm(name) in existing:
            log.append("[pdf] AI 补行「%s」未通过校验（图面文字里没有该名称）→ 丢弃" % name)
            continue
        if _norm(name) in feats:
            log.append("[pdf] AI 补行「%s」是图面特征不是部件 → 丢弃" % name)
            continue
        sp = _clean(e.get("spec"), 80)
        if sp and not _grounded_spec(sp, corpus, nums):
            sp = ""
        mat = ""
        if not mat_locked:
            _m2 = _clean(e.get("material"), 60)
            if _m2 and _grounded(_m2, corpus):
                mat = _m2
        q = _safe_qty(e.get("qty"))
        if not (q and str(q) in nums):
            q = 1
        ev = _clean(e.get("evidence"), 120)
        row = _row(name, spec=sp, material=mat, qty=q,
                   remark=("AI 从图面标注补行%s；数量待核对" % (
                       "（证据：%s）" % ev if ev else "")),
                   qty_pending=True, product=product)
        row["_src"] = "ai"
        row["needs_confirm"] = True
        row["_pdf_extra"] = True
        rows.append(row)
        existing.add(_norm(name))
        added += 1
        log.append("[pdf] AI 补行「%s」×%d%s" % (name, q, ("（证据：%s）" % ev) if ev else ""))
    return changed, added


def review_pdf_bom(rows, facts, cfg=None, images=None, chat=None, log=None,
                   cancel_event=None, timeout=None, max_tokens=4096):
    """用 VLM 复核/补缺 BOM 骨架（就地修改 rows）。

    chat: 测试注入 `chat(cfg, messages) -> 模型文本`；None 时走 cad_ai._vlm_chat。
    未配置 / 无图 / 调用失败 / 返回不可解析 → 一律保留规则主干，不抛异常（取消除外）。
    """
    log = log if log is not None else []
    stats = {"ok": False, "changed": 0, "added": 0, "reason": ""}
    cfg = cfg or {}
    if not rows:
        stats["reason"] = "无 BOM 行"
        return stats
    if not (cfg.get("base_url") and cfg.get("model")):
        stats["reason"] = "未配置 VLM（base_url/model）"
        log.append("[pdf] AI 复核跳过：%s（规则主干照常输出）" % stats["reason"])
        return stats

    _cx(cancel_event)
    imgs = []
    for p in images or []:
        p = str(p or "")
        if p and os.path.isfile(p) and p not in imgs:
            imgs.append(p)
    # ★ 2026-11-02：由整页 2 张放宽到 6 张 —— 「整页 + 底部 2 张 + 两侧 2 张」都送，
    #   否则截面表/标题栏小字在整页图里只有十几像素，模型只能猜规格和数量。
    imgs = imgs[:6]
    prompt = _build_prompt(rows, facts, n_images=len(imgs))
    content = [{"type": "text", "text": prompt}]
    for p in imgs:
        part = _image_part(p, cfg)
        if part:
            content.append(part)
    if len(content) == 1:
        log.append("[pdf] AI 复核没有可用图纸图像 → 仅按图面文字复核（可靠性低）")
    messages = [{"role": "user", "content": content}]

    log.append("[pdf] AI 复核：提交 %d 行（图 %d 张，模型 %s）"
               % (len(rows), len(imgs), cfg.get("model") or "?"))
    try:
        text = (chat(cfg, messages) if chat is not None
                else _ask_default(cfg, messages, timeout=timeout, max_tokens=max_tokens))
    except InterruptedError:
        raise
    except Exception as e:                                     # noqa: BLE001
        stats["reason"] = "VLM 调用失败：%s: %s" % (type(e).__name__, str(e)[:120])
        log.append("[pdf] AI 复核未完成（规则主干照常输出）：" + stats["reason"])
        return stats

    _cx(cancel_event)
    data = _parse_json(text)
    if not data:
        stats["reason"] = "模型未返回可解析的 JSON"
        log.append("[pdf] AI 复核：" + stats["reason"] + "（规则主干照常输出）")
        return stats

    changed, added = _apply_review(rows, data, facts, log)
    stats.update(ok=True, changed=changed, added=added)
    if not changed and not added:
        stats["reason"] = "模型没有给出可采信的修正（图面证据不足）"
        log.append("[pdf] AI 复核：%s → 保持规则主干" % stats["reason"])
    else:
        log.append("[pdf] AI 复核完成：修正 %d 行 / 补行 %d 行（其余按规则主干）"
                   % (changed, added))
    return stats


# ============ 3. 主入口（与 cad_recognize 同构） ============

def _render_review_image(pdf_path, log):
    """渲染整页预览图给 VLM 复核用；失败返回 []（只走文字复核）。

    ★ 2026-11-02（用户实报「图纸大图生成了俩个重复图片」）：这里原来直接往
      `pdf_img/page_01.png` 写 —— 而 VLM 识图链路的页图是 **0 基**（`page_00.png` = 第 1 页），
      本函数是 **1 基**，同一个目录里两套下标：
        · 1 页的 PDF → 目录里同时躺 page_00（本次）+ page_01（这里），界面翻页显示 1/2 两张；
        · 多页的 PDF 更糟：这里写的 page_01 会把识图链路第 **2** 页的图**覆盖**掉。
      故复核图改落 `pdf_img/review/` 子目录：界面那个列表只列顶层（不递归），
      既不再冒充页图，也不会和谁的编号打架。"""
    try:
        from backend.pdf_vector_facts import render_page_image
        from backend.bom_paths import resolve_result_dir
        stem = os.path.splitext(os.path.basename(str(pdf_path)))[0]
        out_dir = os.path.join(resolve_result_dir(stem), "pdf_img", "review")
        try:
            os.makedirs(out_dir, exist_ok=True)
        except Exception:                                      # noqa: BLE001
            pass
        out = os.path.join(out_dir, "page_00.png")
        got = render_page_image(pdf_path, out, zoom=1.6)
        if got and os.path.isfile(got):
            log.append("[pdf] 复核用预览图：%s" % os.path.basename(got))
            return [got]
    except Exception as e:                                     # noqa: BLE001
        log.append("[pdf] 预览图渲染失败（不阻断）：%s: %s"
                   % (type(e).__name__, str(e)[:80]))
    return []


def _review_dir(pdf_path):
    from backend.bom_paths import resolve_result_dir
    stem = os.path.splitext(os.path.basename(str(pdf_path)))[0]
    return os.path.join(resolve_result_dir(stem), "pdf_img", "review")


def _render_review_images(pdf_path, log, dfacts=None):
    """整页图 + 图面底部/两侧的高清局部图（复核小字表格用）。

    ★ 2026-11-02（用户实报「PDF 走 vlm 还是没解析出想要的数据」）：
      通用 vlm 只送一张整页缩略图，M25 这类框架图的**截面表 / 引线标注 / 标题栏**
      在图面上只占十几像素，模型只能猜规格和数量（实跑：7 行全「外购」、数量全 1、
      截面全错）。复核改送「整页 + 2 张底部 + 2 张侧边」，与 3D 语义链路同一套
      局部图口径（frontend.biz_3d_draw_facts），任何一步失败都退回整页图，不阻断。
    """
    imgs = _render_review_image(pdf_path, log)
    try:
        from frontend.biz_3d_draw_facts import detail_crops, side_crops
    except Exception as e:                                     # noqa: BLE001
        log.append("[pdf] 局部放大图模块不可用（%s）→ 只用整页图" % type(e).__name__)
        return imgs
    try:
        crops = list(detail_crops(pdf_path, facts=dfacts)) + \
            list(side_crops(pdf_path, facts=dfacts))
    except Exception as e:                                     # noqa: BLE001
        log.append("[pdf] 局部放大图生成失败（%s）→ 只用整页图" % type(e).__name__)
        return imgs
    if not crops:
        return imgs
    out_dir = _review_dir(pdf_path)
    try:
        os.makedirs(out_dir, exist_ok=True)
    except Exception:                                          # noqa: BLE001
        pass
    n = 0
    for label, blob in crops:
        try:
            ext = ".jpg" if bytes(blob[:2]) == b"\xff\xd8" else ".png"
            fp = os.path.join(out_dir, "detail_%02d%s" % (n + 1, ext))
            with open(fp, "wb") as fh:
                fh.write(blob)
            imgs.append(fp)
            n += 1
            log.append("[pdf] 局部放大图 %d：%s" % (n, label))
        except Exception:                                      # noqa: BLE001
            continue
    return imgs


def _attach_purlin_ref(path, facts, log):
    """用矢量平行线数出双坡屋面的檩条根数，挂到 facts["purlin_ref"]。

    ★ 2026-11-02（用户实报「PDF 走 vlm 还是没解析出想要的数据」）：
      檩条在图上是一组平行长线，代码本来就能数；只送图给模型时每次给的根数会漂
      （6 / 8 / 10 都出现过）。这里复用 3D 链路的确定性计数，只在「双坡对称」判据
      通过时给值；判不准就**不挂**，build_bom 完全退回原来的跨数推算。
    返回 analyze() 的完整结果（给局部放大图复用，避免重复开图）。
    """
    if not isinstance(facts, dict):
        return {}
    if facts.get("purlin_ref"):
        return {}
    try:
        from frontend.biz_3d_draw_facts import analyze as _draw_analyze
        dfacts = _draw_analyze(path) or {}
    except Exception as e:                                     # noqa: BLE001
        log.append("[pdf] 檩条线计数跳过（%s）" % type(e).__name__)
        return {}
    pr = {}
    for pf in dfacts.get("page_facts") or []:
        cand = (pf or {}).get("purlins") or {}
        if isinstance(cand, dict) and _int(cand.get("count")) >= 2:
            pr = dict(cand)
            break
    if pr:
        facts["purlin_ref"] = pr
        log.append("[pdf] 代码数图：双坡屋面檩条 %d 条（每坡 %s 条，共 %s 条平行线）"
                   % (pr.get("count"), pr.get("per_slope") or "?",
                      pr.get("lines") or "?"))
    return dfacts


def _compact_facts(facts):
    """落库用的事实摘要（不含 OCR 全文，避免库表膨胀）。"""
    f = facts or {}
    t = f.get("title") or {}
    return {
        "ver": f.get("ver") or _BUILD_VER,
        "page": f.get("page") or {},
        "title": {k: t.get(k) for k in
                  ("name", "drawing_no", "material", "scale", "weight",
                   "stage", "version", "format", "order_no", "pages")},
        "dimensions": f.get("dimensions") or {},
        # ★ 2026-11-02：程序数出的檩条根数随事实一起落库，界面/AI 复核可追溯
        "purlin_ref": f.get("purlin_ref") or {},
        "profiles": [{k: p.get(k) for k in ("section", "names", "spec", "holes")}
                     for p in f.get("profiles") or []],
        "callouts": [{k: c.get(k) for k in ("key", "name", "n")}
                     for c in f.get("callouts") or []],
        "features": [{k: x.get(k) for k in ("key", "name", "n")}
                     for x in f.get("features") or []],
        # 只留规格和处数：at/leads 是页面坐标，落库/进提示词都是噪声
        "fasteners": [{k: x.get(k) for k in ("spec", "n")}
                      for x in f.get("fasteners") or []],
    }


def recognize_pdf_bom(path, use_ai=None, cfg=None, cancel_event=None,
                      progress_cb=None, log=None):
    """矢量 PDF → (parts, None, log, tb_meta)，与 cad_recognize 同构。

    progress_cb(stage, frac∈[0,1], text) —— stage ∈ pdf_facts/pdf_build/pdf_ai/pdf_done。
    use_ai=None 自动判断：配了 base_url+model 才复核，否则只出规则主干。
    """
    log = log if log is not None else []
    path = str(path or "")
    if os.path.splitext(path)[1].lower() != ".pdf":
        raise ValueError("recognize_pdf_bom 仅支持 .pdf（收到：%s）" % os.path.basename(path))
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    cfg = cfg if cfg is not None else _vlm_cfg()
    if use_ai is None:
        use_ai = bool(cfg.get("base_url") and cfg.get("model"))

    def _pg(stage, frac=0.0, extra=""):
        if callable(progress_cb):
            try:
                progress_cb(stage, max(0.0, min(1.0, float(frac or 0))), str(extra or ""))
            except Exception:                                  # noqa: BLE001
                pass

    _cx(cancel_event)
    _pg("pdf_facts", 0.02, "标题栏/剖面表/标注识别")
    from backend.pdf_vector_facts import extract_facts
    facts = extract_facts(path, log=log, cancel_event=cancel_event,
                          progress_cb=lambda f, txt: _pg("pdf_facts", f, txt))
    _cx(cancel_event)

    # ★ 2026-11-02：先把「程序能确定性数出来的」补齐（檩条根数），再建规则骨架
    dfacts = _attach_purlin_ref(path, facts, log)
    _cx(cancel_event)

    _pg("pdf_build", 0.1, "结构规则建 BOM")
    rows = build_bom(facts, log=log)
    _cx(cancel_event)

    # ★ 2026-11-26（用户实报「PDF 没识别出来数据」）：
    #   `build_bom` 是钢结构规则主干（剖面表/檩条/螺栓），家具三视图没有剖面表必然 0 行。
    #   旧版只打「AI 复核跳过：无 BOM 行」，整份 PDF 直接空。这里对「规则 0 行 + 已配 VLM」
    #   的 PDF 走视觉推断兜底：要求模型输出装配体/部件，行上明确标 _inferred，不伪装实测。
    infer_meta = None
    if not rows:
        if use_ai and cfg.get("base_url") and cfg.get("model"):
            _pg("pdf_ai", 0.12, "非结构图 · VLM 推断内部部件")
            try:
                from backend.pdf_infer_bom import infer_pdf_bom
                infer_meta = infer_pdf_bom(path, facts=facts, cfg=cfg,
                                          log=log, cancel_event=cancel_event)
            except InterruptedError:
                raise
            except Exception as exc:                           # noqa: BLE001
                log.append("[pdf] 非结构图推断异常（继续走规则模板）：%s: %s"
                           % (type(exc).__name__, str(exc)[:120]))
        else:
            # 未启用 AI 时也要让家具三视图出数据：只走离线规则模板，不调 VLM
            try:
                from backend.pdf_furniture_bom import build_furniture_bom
                _tpl = build_furniture_bom(facts)
                if _tpl:
                    infer_meta = _tpl
                    log.append("[pdf] 非结构家居图 → 家具三视图规则模板：%d 个装配体 / %d 个部件"
                               % (len(_tpl.get("assemblies") or []), len(_tpl.get("rows") or [])))
            except Exception as exc:                           # noqa: BLE001
                log.append("[pdf] 家具三视图规则模板失败（不阻断）：%s: %s"
                           % (type(exc).__name__, str(exc)[:120]))
        if infer_meta and infer_meta.get("rows"):
            rows = infer_meta["rows"]
            # 标题栏缺产品名/图号时，用模型读到的产品信息补上（只补空，不覆盖图面事实）
            _t = facts.setdefault("title", {})
            if infer_meta.get("product") and not _t.get("name"):
                _t["name"] = infer_meta["product"]
            if infer_meta.get("product_no") and not _t.get("drawing_no"):
                _t["drawing_no"] = infer_meta["product_no"]
        _cx(cancel_event)

    review = {"ok": False, "reason": "未启用"}
    # 只配了 base_url/model 才渲染复核图 —— 否则白渲 5 张（整页 + 4 张局部）再跳过复核
    # 非结构图已走 VLM 推断：复核模板是钢结构规则，二次复核会把家具行改坏，直接跳过。
    if infer_meta:
        review = {"ok": True, "reason": "非结构图 VLM 推断，跳过结构复核"}
    elif use_ai and rows and cfg.get("base_url") and cfg.get("model"):
        _pg("pdf_ai", 0.05, "AI 复核补缺")
        imgs = _render_review_images(path, log, dfacts=dfacts)
        review = review_pdf_bom(rows, facts, cfg=cfg, images=imgs,
                               log=log, cancel_event=cancel_event)
        _cx(cancel_event)
    elif use_ai and not rows:
        log.append("[pdf] AI 复核跳过：无 BOM 行（规则主干为空）")
    elif use_ai:
        log.append("[pdf] AI 复核跳过：未配置 VLM（base_url/model）（规则主干照常输出）")

    title = facts.get("title") or {}
    # ★ 2026-11-03（用户实报「没挂所属部件」）：AI 复核补的行也归一次部件，
    #   然后产出 assemblies 部件行返回 —— 调用方（vlm 结构捷径）把它并进
    #   page_results 的 assembly 项，落库后「所属部件」下拉即可选。
    #   enhance_rows 幂等（parent 只在为空时挂、规格改写有防重入标记）。
    asms = list((infer_meta or {}).get("assemblies") or [])
    try:
        from backend.pdf_bom_structure import enhance_rows as _enhance
        from backend.pdf_bom_structure import family_assemblies as _fams
        _enhance(rows, facts, log)
        for a in (_fams(rows, str(title.get("name") or "").strip()) or []):
            if a.get("name") and a["name"] not in {x.get("name") for x in asms}:
                asms.append(a)
    except Exception as exc:                                   # noqa: BLE001
        log.append("[pdf] 部件行产出跳过（%s: %s）"
                   % (type(exc).__name__, str(exc)[:80]))
    tb_meta = {
        "name": str(title.get("name") or "").strip(),
        "drawing_name": str(title.get("part_name") or title.get("name") or "").strip(),
        "drawing_no": str(title.get("drawing_no") or "").strip(),
        "product_no": str(title.get("drawing_no") or "").strip(),
        "material": str(title.get("material") or "").strip(),
        "scale": str(title.get("scale") or "").strip(),
        "format": str(title.get("format") or "").strip(),
        "version": str(title.get("version") or "").strip(),
        "pages": str(title.get("pages") or "").strip(),
        "spec": str(title.get("spec") or "").strip(),
        "requirements": title.get("requirements") or {
            "tech_requirements": [], "process_requirements": []},
        "_pdf_vector": True,
        "_pdf_inferred": bool(infer_meta),
        "pdf_inference": {
            "reader": (infer_meta or {}).get("reader", ""),
            "assumptions": (infer_meta or {}).get("assumptions") or [],
            "data_gaps": (infer_meta or {}).get("data_gaps") or [],
        } if infer_meta else None,
        "pdf_facts": _compact_facts(facts),
    }
    _pg("pdf_done", 1.0, "BOM 完成")
    log.append("[pdf] BOM 完成：%d 行（材质未标注一律留空；数量按结构推算并标待核对）"
               % len(rows))
    return rows, (asms or None), log, tb_meta
