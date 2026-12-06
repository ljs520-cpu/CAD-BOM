# -*- coding: utf-8 -*-
"""business_logic.biz_cabinet_expand —— 由尺寸链展开「墙段 → 柜体 → 板件」。

为什么存在
----------
biz_dim_chain 已经把散标注还原成「一条链 = 一面墙上的一串分段值」，并能给出
每个柜的宽度。但板式家具 BOM 还需要往下走两层：

    墙段（chain） → 柜体（cabinet） → 板件（panel）

现有链路的空白：
  · 旧 infer_panel_specs 靠「标注锚定到轮廓 + 跨视图共享分量合并」给板件定规格，
    是另一套尺寸口径，且对没有闭合轮廓的立面/平面图无能为力；
  · 旧柜体高度/进深按柜型构造默认值（地柜 680 / 吊柜 770 / 高柜 2240），
    图上没有标注也照样出数 —— 与「尺寸必须有标注+坐标证据」冲突。

本模块补的正是这一段，且**只做能由链证据支撑的推导**，推不出来的留空并
记录原因，绝不用规则硬凑。

三层职责
--------
  ① 柜体识别：一串柜宽段 = 一串柜体（柜宽 = 该段值）。
     柜体高度/进深**只取 backend.cad_product_dims 的产品三视图尺寸**
     （标注值 + CAD 坐标匹配：立面同 x 垂直链 = H，平面同 x 垂直链 = D）；
     产品尺寸缺项 → 该柜高度/进深留空并记 issues，不再按柜型默认值硬凑。
  ② 板件展开：按板式家具通用构造（旁板/顶板/底板/层板/背板/门板/踢脚）
     由产品尺寸 W×H×D 推出板件规格与数量。
  ③ 置信度与依据：每行都带「依据」（来自哪个柜体/哪条标注）+ 置信度，
     下料前能逐行追回图纸。

铁律
----
· 数值只来自「标注值 + CAD 坐标」（宽度=柜宽段，高/深=同 x 垂直链）；
· 没有产品三视图尺寸的柜体，不出板件、不猜默认值，只报缺口；
· 连柜（宽度超单柜上限）必须按中立板分仓，否则会算出 1663mm 的整板 —— 下不了料；
· 每一行都要能说清「凭什么」，否则宁可不输出。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from backend.cad_dim_chain import validate_panel_set
from backend.cad_product_dims import ProductIndex
from common.spec_lwh import format_lwh

# ---- 构造参数（板厚/分仓/门板工艺；可被 bom_rules["cabinet_rules"] 覆盖）----
# ★ 2026-11-19：柜体高度/进深的品类默认值（base/wall/tall carcass、depth）已删除。
#   产品 H/D 只从 backend.cad_product_dims 的「标注值 + CAD 坐标」取，缺项不出板件。
_DEF_CAB = {
    "thickness_mm": 18.0,
    "drawer_face_thickness_mm": 18.0,
    "back_thickness_mm": 9.0,
    "seam_mm": 2.0,
    "toe_height_mm": 100.0,
    "shelf_pitch_mm": 320.0,       # 层板间距（只做合理性校验，不参与数量推导）
    "counter_overhang_mm": 20.0,   # 台面外扩
    "counter_thickness_mm": 12.0,
    "tall_threshold_mm": 800.0,    # ≥ 此宽度视为高柜
    "narrow_threshold_mm": 250.0,  # < 此宽度视为窄柜
    "max_panel_len_mm": 2440.0,    # 单块板最大长度，超出必须分仓
    "tall_door_split_mm": 1200.0,  # 高柜上下门分界高度
    # —— 构造口径（2026-11-20 按《柜体部件结构说明》补齐；默认值与改造前几何一致）——
    "top_mode": "inset",           # inset=顶/底/层夹在旁板之间；overlay=通长压旁板
    "back_mode": "overlay",        # inset=背板嵌在柜内；overlay=整板覆背
    "base_shelf_n": 1,             # 地柜层板数（图上无标注时的构造默认，样图为 1）
    "wall_shelf_n": 1,             # 吊柜层板数
    "door_overlay_mm": 0.0,        # 单扇门盖边量（0=全盖，门宽按柜宽/门数均分）
    "top_front_recess_mm": 27.0,   # 顶板前缩（门板厚 18 + 缝 9 的示意值）
    "shelf_depth_deduct_mm": 10.5, # 层板进深扣减（背板 9 内嵌 + 前缩 1.5）
    "default_door_thickness_mm": 18.0,  # 门款式表未命中时的门板厚（前端可改单值）
    "door_thickness_by_style": {"default": 18.0},  # 门款式 → 门板厚（非板式门必填）
}


# ★ 2026-11-23（审查修复）：这些参数必须是正数。
#   它们是柜体展开里除法的分母 / 几何基准（max_panel_len_mm、shelf_pitch_mm 见
#   panels_for_cabinet）。2026-11-25 起「柜体几何计算」重新在规则页可编辑，
#   _cab_params 兼容规则库显式传参；规则库只按类型转换、不校验范围，
#   外部把「大板最大长度」「层板间距」填成 0 → 下一句 iw // 0 直接 ZeroDivisionError，
#   整段柜体展开挂掉（柜体行在、板件 0 行）。→ 非法值不采信，回落内置默认并留痕。
_MUST_POSITIVE = ("thickness_mm", "drawer_face_thickness_mm", "back_thickness_mm",
                  "shelf_pitch_mm", "counter_thickness_mm", "max_panel_len_mm",
                  "tall_door_split_mm", "tall_threshold_mm", "narrow_threshold_mm",
                  "default_door_thickness_mm")


def _param_label(key):
    """参数键 → 中文名（口径来源：business_logic/bom_rules.py:58 PARAM_LABELS、:126 param_label）。

    issues 是给业务/车间看的，只写英文键名等于没写；取不到就退回键名 ——
    一个文案不许把柜体展开带崩，所以这里兜 Exception。
    """
    try:
        from business_logic.bom_rules import param_label as _pl
        lab = _pl(key)[0]
    except Exception:                                       # noqa: BLE001
        lab = str(key)
    return lab or str(key)


def _positive_param(p, key, cab=None):
    """取「必须为正」的尺寸参数：0 / 负数 / 非数 → 内置默认 + 留痕。

    除法点自己兜一层：_cab_params 已过滤规则库里的非法值，但 panels_for_cabinet
    也能被调用方直接塞 p（测试、脚本），不能把崩不崩交给调用方。
    """
    raw = (p or {}).get(key)
    try:
        v = float(raw)
    except (TypeError, ValueError):
        v = 0.0
    if v > 0:
        return v
    d = float(_DEF_CAB[key])
    lab = _param_label(key)
    if cab is not None:
        cab.issues.append("规则参数「%s(%s)」=%r 非法（必须 > 0），已按内置默认 "
                          "%.0fmm 计算" % (lab, key, raw, d))
    print("[柜体展开] 规则参数 %s(%s)=%r 非法（必须 > 0），回落内置默认 %.0f"
          % (lab, key, raw, d))
    return d


def _cab_params():
    p = dict(_DEF_CAB)
    try:
        from business_logic.bom_rules import get_rules as _get_rules
        cfg = _get_rules("cabinet_rules") or {}
        for k, v in (cfg or {}).items():
            if k not in p:
                continue
            try:
                _v = type(p[k])(v)
            except (TypeError, ValueError):
                continue
            if k in _MUST_POSITIVE and not _v > 0:
                print("[柜体展开] 规则 cabinet_rules.%s(%s)=%r 非法（必须 > 0），"
                      "本项回落内置默认 %s" % (_param_label(k), k, v, p[k]))
                continue
            p[k] = _v
    except Exception as _e:                                  # noqa: BLE001
        # 读配置失败只退回内置默认值，绝不阻断柜体展开（silent-by-design），
        # 但必须留痕 —— 静默降级会让「规则改了却没生效」无从查起。
        print("[柜体展开] 规则 cabinet_rules 读取失败，退回内置默认值：%s: %s"
              % (type(_e).__name__, _e))
    return p


# ============================ 数据结构 ============================
@dataclass
class Panel:
    """一块板件。"""
    name: str                  # 旁板 / 顶板 / 底板 / 层板 / 背板 / 门板 ...
    spec: str                  # 'L*W*T'（与 biz_drawing_ir.spec_of 同约定）
    qty: float = 1.0
    thickness_mm: float = 0.0
    material: str = ""
    basis: str = ""            # 依据：来自哪条链的哪一段 / 哪条构造规则
    confidence: str = "C"      # A=链直接读出 / B=链+坐标推断 / C=构造规则推导
    role: str = ""             # 规范角色（common/panel_roles.Role），空=未识别


@dataclass
class Cabinet:
    """一个柜体。"""
    cabinet_id: str
    width_mm: float
    height_mm: float
    depth_mm: float
    kind: str = "base"         # base / wall / tall / narrow
    n_doors: int = 1
    door_style: str = ""       # 门款式（非板式门的厚度由它决定，空=默认板厚）
    source_chain: str = ""     # 'frame/axis/base'
    source_note: str = ""      # '第 3/5 段'
    panels: list = field(default_factory=list)   # List[Panel]
    issues: list = field(default_factory=list)


@dataclass
class WallSegment:
    """一面墙（= 一条尺寸链）。"""
    wall_id: str
    chain_ref: str
    frame: str
    axis: str
    base: float
    span_mm: float
    cabinets: list = field(default_factory=list)   # List[Cabinet]
    issues: list = field(default_factory=list)


# ============================ 工具 ============================
def _spec(length, width, thick):
    """拼 'L*W*T'；格式口径统一在 common.spec_lwh（不重排顺序）。"""
    return format_lwh(length, width, thick)


def _cabinet_kind(width, p):
    if width >= p["tall_threshold_mm"]:
        return "tall"
    if width < p["narrow_threshold_mm"]:
        return "narrow"
    return "base"


# ============================ ① 墙段 → 柜体 ============================
def cabinets_from_chain(chain, wall_id="", p=None, chain_ref=None, products=None):
    """由一条尺寸链的柜宽段，展开出一串柜体。

    宽度来自链的 body 段；高度/进深只取同图框、同宽值、x 区间重叠的产品记录。
    匹配不到 → height/depth 留 0 并记 issue，调用方据此不展开板件。
    产品归属统一走 `ProductIndex.match_segment`，与标注行补规格共用一套容差。
    """
    p = p or _cab_params()
    bodies = chain.bodies()
    if not bodies:
        return []
    ref = chain_ref or "%s/%s/%.0f" % (chain.frame, chain.axis, chain.base)
    idx = ProductIndex(products) if products is not None else None
    out = []
    n = len(bodies)
    for i, seg in enumerate(bodies, 1):
        w = round(seg.value, 2)
        prod = idx.match_segment(
            chain.frame, seg.value,
            getattr(seg, "start", None), getattr(seg, "end", None)) if idx else None
        # 调用方给了产品清单 → 只展开有产品尺寸的柜宽段；
        # 内部抽屉/门板分格（有宽度但不是产品）直接跳过，不生成假柜体。
        if products is not None and prod is None:
            continue
        if prod:
            h = float(prod.get("height") or 0)
            d = float(prod.get("depth") or 0)
            kind = str(prod.get("kind") or _cabinet_kind(w, p))
        else:
            h, d = 0.0, 0.0
            kind = _cabinet_kind(w, p)
        cab = Cabinet(
            cabinet_id="%s-%02d" % (wall_id or "C", i),
            width_mm=w, height_mm=h, depth_mm=d, kind=kind,
            n_doors=1, source_chain=ref,
            source_note="第 %d/%d 段，值 %.2f（%s 段）" % (i, n, w, seg.kind),
        )
        if prod:
            cab.source_note += "；产品尺寸 H=%.1f D=%.1f（%s）" % (
                h, d, "标注+坐标" if (h and d) else "缺项")
        else:
            cab.issues.append("该柜宽段未匹配到产品三视图尺寸（标注+坐标），"
                              "高度/进深留空、不展开板件")
        if not h or not d:
            cab.issues.append("产品尺寸未闭合：H=%s D=%s（缺立面高度/平面进深标注）"
                              % (h or "空", d or "空"))
        out.append(cab)
    return out


# ============================ ② 柜体 → 板件 ============================
def _door_thickness(p, style=""):
    """门款式 → 门板厚。非板式门必由款式定厚；款式缺省才用构造板厚（不是 18 兜底）。"""
    table = p.get("door_thickness_by_style") or {}
    if style and str(style) in table:
        try:
            return float(table[str(style)])
        except (TypeError, ValueError):
            pass
    # 页面上的单值「默认门板厚」优先于代码内置的款式表默认值；
    # 只有具体款式命中（上面）才覆盖它。
    try:
        if p.get("default_door_thickness_mm") not in (None, ""):
            return float(p["default_door_thickness_mm"])
    except (TypeError, ValueError):
        pass
    if table.get("default"):
        try:
            return float(table["default"])
        except (TypeError, ValueError):
            pass
    return float(p["thickness_mm"])


def panels_for_cabinet(cab, p=None, shelf_count=None):
    """按板式家具通用构造，展开一个柜体的板件。

    ★ 连柜分仓：若柜宽 - 2×板厚 超过 max_panel_len_mm，必须按中立板数分仓，
      顶板/底板/台面各分成 n 块。实测亚振 1699 连柜若整块出板就是 1663mm，
      车间做不出来 —— 这条是硬约束，不是优化建议。

    ★ 2026-11-20 按《柜体部件结构说明》对齐（改动点见 CHANGELOG）：
      · 规格统一 L×W×H（旧旁板写成 D×H 与文档口径转置，开料长边/纹理全错）；
      · 顶板前缩、层板进深扣减走参数，不再写死在函数体里；
      · 顶/底/层通长 vs 内嵌由 top_mode 定，背板覆背 vs 内嵌由 back_mode 定；
      · 地柜默认 1 块层板（旧实现固定 0，与样图 05 层板 ×1 冲突 → 稳定漏件）；
      · 门板按 n_doors 拆扇，单扇宽按门洞/盖边/门缝算，不再拿整柜宽当门宽。
    """
    p = p or _cab_params()
    t = p["thickness_mm"]
    W, H, D = cab.width_mm, cab.height_mm, cab.depth_mm
    iw = W - 2 * t
    inset = str(p.get("top_mode") or "inset").lower() != "overlay"
    back_inset = str(p.get("back_mode") or "overlay").lower() == "inset"
    bt = p["back_thickness_mm"]
    dt = _door_thickness(p, getattr(cab, "door_style", ""))
    top_d = max(D - p["top_front_recess_mm"], t)
    shelf_d = max(D - p["shelf_depth_deduct_mm"], 200)
    panels = []

    # —— 旁板（左右各一）：L=立面高 / W=平面深 / H=板厚 ——
    # 顶板通长压顶（overlay）时侧板高必须扣顶板厚：900−18=882；
    # 顶板内嵌（inset）时侧板通高。此前固定用 H，会导致顶板与侧板在顶部重叠 18mm。
    side_h = H if inset else H - t
    panels.append(Panel(
        "旁板", _spec(side_h, D, t), 2, t, "柜体板",
        "L=立面%s高 %.1f / W=平面封闭深 %.1f / H=板厚 %.1f（部件角色 01/02）"
        % ("通高" if inset else "扣顶板厚", side_h, D, t), "C", role="side"))

    # —— 连柜分仓数 ——
    # 判据：① 门数 > 2 视为连柜（多门之间必有中立板）；双门柜按**单柜**处理 ——
    #   样图 1016 宽双门柜就是单柜双门、顶板 1016 通长、无中立板；
    # ② 单仓净宽超最大板长 → 必须继续分仓（车间硬约束）。
    n_bays = 1
    if cab.n_doors and cab.n_doors > 2:
        n_bays = int(cab.n_doors)
    _max_len = _positive_param(p, "max_panel_len_mm", cab)
    if iw > _max_len:
        n_bays = max(n_bays, int(iw // _max_len) + 1)
    if n_bays > 1 and iw <= _max_len:
        cab.issues.append(
            "按 %d 门判为连柜、分 %d 仓（中立板数须按图纸核对）" % (cab.n_doors, n_bays))

    if n_bays > 1:
        bay_w = (iw - (n_bays - 1) * t) / n_bays
        panels.append(Panel(
            "顶板", _spec(bay_w, top_d, t), n_bays, t, "柜体板",
            "连柜按 %d 仓下料，单仓宽 %.1f（硬约束：单块板长 ≤ %.0f）；进深=侧视 %.1f"
            % (n_bays, bay_w, _max_len, top_d), "B", role="top"))
        if cab.kind != "wall":
            panels.append(Panel(
                "底板", _spec(bay_w, D, t), n_bays, t, "柜体板",
                "连柜按 %d 仓下料，单仓宽 %.1f" % (n_bays, bay_w), "B", role="bottom"))
        panels.append(Panel(
            "中立板", _spec(H - 2 * t, D, t), n_bays - 1, t, "柜体板",
            "连柜 %d 门 → %d 块中立板；L=柜内净高 %.1f / W=平面深 %.1f"
            % (n_bays, n_bays - 1, H - 2 * t, D), "B", role="mid_side"))
    else:
        top_l = W if not inset else iw
        panels.append(Panel(
            "顶板", _spec(top_l, top_d, t), 1, t, "柜体板",
            "L=立面宽 %.1f%s / W=侧视深 %.1f（前缩 %.1f）/ H=板厚 %.1f（部件角色 03）"
            % (top_l, "（内嵌 -2×%.1f）" % t if inset else "（通长）", top_d,
               p["top_front_recess_mm"], t), "C", role="top"))
        if cab.kind != "wall":
            panels.append(Panel(
                "底板", _spec(top_l, D, t), 1, t, "柜体板",
                "L=立面宽 %.1f%s / W=侧视深 %.1f / H=板厚 %.1f（部件角色 04）"
                % (top_l, "（内嵌 -2×%.1f）" % t if inset else "（通长）", D, t),
                "C", role="bottom"))

    # —— 层板 ——（★ 2026-11-20：地柜不再固定 0 块；数量优先取图面/调用方证据）
    if shelf_count is not None:
        shelf_n = max(int(shelf_count), 0)
        shelf_basis = "图面/调用方给定 %d 块" % shelf_n
    elif cab.kind == "wall":
        shelf_n, shelf_basis = int(p["wall_shelf_n"]), "吊柜构造默认 %d 层" % p["wall_shelf_n"]
    elif cab.kind == "tall":
        # 高柜层数只能按间距估算 —— 显式标 C 级依据，并在 issues 里要求图纸核对
        _pitch = _positive_param(p, "shelf_pitch_mm", cab)
        shelf_n = max(1, int((H - 2 * t) // _pitch))
        shelf_basis = "高柜按间距 %.0f 估算 %d 块（构造推导，需图纸核对）" % (
            _pitch, shelf_n)
        cab.issues.append("高柜层板数按间距 %.0f 估算为 %d 块，须按图面块数核对"
                          % (_pitch, shelf_n))
    else:
        shelf_n, shelf_basis = int(p["base_shelf_n"]), "地柜构造默认 %d 层" % p["base_shelf_n"]
    if shelf_n:
        shelf_l = bay_w if n_bays > 1 else iw
        shelf_qty = shelf_n * (n_bays if n_bays > 1 else 1)
        panels.append(Panel(
            "层板", _spec(shelf_l, shelf_d, t), shelf_qty, t, "层板",
            "L=立面宽 %.1f（内嵌）/ W=侧视深 %.1f（扣 %.1f）/ H=板厚 %.1f；%s"
            % (shelf_l, shelf_d, p["shelf_depth_deduct_mm"], t, shelf_basis),
            "C", role="shelf"))

    # —— 背板 ——（覆背：宽高=外廓；内嵌：宽高各扣 2×板厚 —— 两种口径不许混用）
    back_l, back_w = (H - 2 * t, iw) if back_inset else (H, W)
    panels.append(Panel(
        "背板", _spec(back_l, back_w, bt), 1, bt, "背板",
        "L=侧视高 %.1f / W=平面宽 %.1f / H=背板厚 %.1f（%s；若图纸注「无背板」则删除，部件角色 06）"
        % (back_l, back_w, bt, "内嵌" if back_inset else "覆背"), "C", role="back"))

    # —— 门板 ——（按门扇数拆；单扇宽 = 门洞 + 2×盖边 - 缝，不再拿整柜宽当门宽）
    if cab.kind == "tall":
        h1 = p["tall_door_split_mm"]
        h2 = H - h1 - p["seam_mm"]
        panels.append(Panel(
            "门板(上)", _spec(h1 - p["seam_mm"], W - p["seam_mm"], dt), 1, dt, "门板",
            "高柜上下分门，分界 %.0f（构造规则，待核）；L=分段高 / W=柜宽" % h1,
            "C", role="door"))
        panels.append(Panel(
            "门板(下)", _spec(h2 - p["seam_mm"], W - p["seam_mm"], dt), 1, dt, "门板",
            "H - %.0f - %.0f；L=分段高 / W=柜宽" % (h1, p["seam_mm"]), "C", role="door"))
    else:
        n = max(int(cab.n_doors or 1), 1)
        door_w = (W + 2 * p["door_overlay_mm"] - p["seam_mm"] * (n - 1)) / n
        panels.append(Panel(
            "门板", _spec(H - p["seam_mm"], door_w, dt), n, dt, "门板",
            "%d 扇：单扇宽 =（门洞 %.1f + 2×盖边 %.1f - 缝 %.1f×(n-1)）/ %d；"
            "L=立面高 - 缝；H=门厚 %.1f（款式：%s）"
            % (n, W, p["door_overlay_mm"], p["seam_mm"], n, dt,
               getattr(cab, "door_style", "") or "默认"), "B", role="door"))

    # —— 台面底板 / 踢脚 / 顶封板 ——
    if cab.kind in ("base", "narrow"):
        tw = W + p["counter_overhang_mm"]
        panels.append(Panel(
            "台面底板", _spec(tw, D + p["counter_overhang_mm"],
                              p["counter_thickness_mm"]),
            1, p["counter_thickness_mm"], "台面",
            "柜体外扩 %.0f" % p["counter_overhang_mm"], "B", role="counter"))
        panels.append(Panel(
            "踢脚线", _spec(W, p["toe_height_mm"], t + 2), 1, t + 2, "踢脚",
            "L=柜宽 %.1f / W=脚高 %.1f / H=踢脚板厚 %.1f" % (W, p["toe_height_mm"], t + 2),
            "B", role="toe"))
    elif cab.kind == "wall":
        panels.append(Panel(
            "顶封板", _spec(W, 10, t), 1, t, "封板",
            "L=柜宽 %.1f / W=封板高 10 / H=板厚 %.1f（产品宽度取标注值）"
            % (W, t), "B",
            role="top_cap"))
    return panels


# ============================ ③ 编排 ============================
def expand(chains, wall_filter=None, p=None, chain_params=None, shelf_count=None,
           products=None, dims=None, frames=None, texts=None):
    """主入口：尺寸链 → 墙段 → 柜体 → 板件。

    chains      —— biz_dim_chain.analyze() 的结果
    wall_filter —— 可选 callable(chain) -> bool，用来筛墙段
    p           —— 柜体构造参数；chain_params —— 尺寸链参数
    shelf_count —— 图面已确认的层板数（给了就压过构造默认，不再用间距推）
    products    —— backend.cad_product_dims.resolve_products() 的结果；
                   不给时用 dims/frames/texts 现场求（**唯一**高/深来源）
    dims/frames/texts —— 求产品尺寸的原始输入（标注坐标 + 图框 + 视图标题）

    返回 (walls, stats)。产品尺寸缺项的柜体不出板件，只保留柜体行与 issues。
    """
    p = p or _cab_params()
    if products is None and dims:
        try:
            from backend.cad_product_dims import resolve_products
            products = resolve_products(dims, frames or [], texts or [])
        except Exception as exc:                               # noqa: BLE001
            print("[柜体展开] 产品尺寸求解失败（保留缺口）：%s: %s"
                  % (type(exc).__name__, str(exc)[:100]))
            products = []
    walls = []
    idx = 0
    for ch in chains:
        if wall_filter and not wall_filter(ch):
            continue
        if not ch.bodies():
            continue
        idx += 1
        wall_id = "W%02d" % idx
        cabs = cabinets_from_chain(ch, wall_id=wall_id, p=p, products=products)
        if products is not None and not cabs:
            continue                       # 该链没有产品尺寸支撑（内部小分格），不建墙段
        for c in cabs:
            if c.height_mm and c.depth_mm:
                c.panels = panels_for_cabinet(c, p, shelf_count=shelf_count)
                # 尺寸闭合校验：不闭合的柜体不允许静默出料（结果写进柜体 issues）
                for _b in validate_panel_set(
                        c.panels, c, t=p["thickness_mm"],
                        back_t=p["back_thickness_mm"],
                        inset=str(p.get("top_mode") or "inset").lower() != "overlay",
                        back_mode=str(p.get("back_mode") or "overlay").lower()):
                    if _b.get("severity") == "blocker":
                        c.issues.append(_b["message"])
            else:
                c.panels = []
        wall = WallSegment(
            wall_id=wall_id,
            chain_ref="%s/%s/%.0f" % (ch.frame, ch.axis, ch.base),
            frame=ch.frame, axis=ch.axis, base=ch.base,
            span_mm=ch.span,
            cabinets=cabs, issues=list(ch.issues))
        walls.append(wall)

    stats = {
        "walls": len(walls),
        "cabinets": sum(len(w.cabinets) for w in walls),
        "panels": sum(len(c.panels) for w in walls for c in w.cabinets),
        "panel_qty": sum(pn.qty for w in walls for c in w.cabinets for pn in c.panels),
        "issues": sum(len(w.issues) for w in walls)
                  + sum(len(c.issues) for w in walls for c in w.cabinets),
        "dim_conflicts": sum(1 for w in walls for c in w.cabinets
                             if any("闭合" in str(i) or "重叠" in str(i) for i in c.issues)),
    }
    return walls, stats


def to_bom_rows(walls):
    """墙段树 → BomRow 列表（对接 biz_drawing_ir.BomRow 约定）。"""
    rows = []
    for w in walls:
        for c in w.cabinets:
            if not (c.height_mm and c.depth_mm):
                rows.append({
                    "cabinet_id": c.cabinet_id, "node_type": "cabinet",
                    "name": "%s W%.0f×H?×D?" % (c.kind, c.width_mm),
                    "spec": "", "qty": 1,
                    "basis": "；".join(c.issues) or "产品三视图尺寸缺项",
                    "confidence": "C", "part_role": "",
                })
                continue
            rows.append({
                "cabinet_id": c.cabinet_id, "node_type": "cabinet",
                "name": "%s W%.0f×H%.0f×D%.0f" % (c.kind, c.width_mm, c.height_mm, c.depth_mm),
                "spec": _spec(c.width_mm, c.depth_mm, c.height_mm),
                "qty": 1, "basis": c.source_note, "confidence": "A",
            })
            for pn in c.panels:
                rows.append({
                    "cabinet_id": c.cabinet_id, "node_type": "board",
                    "name": pn.name, "spec": pn.spec, "qty": pn.qty,
                    "thickness_mm": pn.thickness_mm, "material": pn.material,
                    "basis": pn.basis, "confidence": pn.confidence,
                    "part_role": pn.role,
                })
    return rows
