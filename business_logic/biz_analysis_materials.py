# -*- coding: utf-8 -*-
"""biz_analysis_materials —— 「分析材料」派生阶段（CAD→BOM 估价核心口径）。

背景（用户口径 2026-10-24）：
  解析层只认出「板件 + 尺寸 + 工序」，但 BOM 的真正计价单元是**由板件分析出来的材料**：
    · 基材（板材本体，按 m² 算料、按 张 采购）
    · 封边条（沿见光边，按 m 算料）
    · 油漆/混油（饰面板/混油柜，按 m² 算料）
  旧链路里这段「分析」从未真正产出行：cad 解析把 material 留空、工序打在部件上，
  attach_selfmade_material_layer 只在「部件节点自身带工序」时才建材料行 → 整段跳过，
  于是（a）分析材料没新增、（b）工序挂不上材料、（c）规格取不到库、（d）几何算不到父阶。

本模块在 build_tree 之前跑一次，把每个自制板件**拆成材料行**，并把部件上的工序
**移挂到基材材料行**，用量按板件几何与父阶装配聚合，确保「挂材料 + 用量准确」。

设计要点（确定性、可重入、零模型依赖）：
  · 只对「自制 + 含 L*W*T 规格 + 命中板件关键词」的部件生效；人工/模板材料行不动（幂等）。
  · 板材规格/用量单位/采购单位优先取材料库（命中 → 库权威；见 (c)）；
    取不到真实基材键时**仍派生一条材料行**（2026-11-11 用户口径，推翻 2026-10-31「不造假行」）：
    图纸声明了材质 → 行名/material 直接用声明材质原文（2026-11-13 用户口径：占位行红线已撤）；
    连材质都没声明 → 才用 4 字短哨兵「待补充物料」+ material 留空（不进物料主档、不触发 MSSQL 2628）；
    缺口仍记宿主行 _mat_gap，材料费按 0 计、绝不静默丢行。
  · 重派生 = 替换：入口先剥离上一轮自动派生行（见 biz_selfmat_clean），
    避免宿主行键被唯一化改名后旧行认不出 → 同层重复追加。
  · 工序从部件 move 到基材行，times 按几何修准确：封边=见光边长、开料/钻孔=1（钻孔有孔数另算）。
  · 父阶几何（d）：每个装配节点的面积/体积由下属板件聚合，挂到装配节点 _geom_parent。
"""
import re

# ★ 2026-10-30 口径收敛：板件词表与规格解析的唯一实现在 common/spec_geom.py。
#   此前本文件与 biz_furnishing_usage 各写一份 _PANEL_HINT 且内容不同：
#   本文件有「线条/套线/门档/竖套/横套/大板」，对面有「活层/搁板」——
#   结果同一部件一处判板件、一处不判，材料行有而套裁里没有。
from common.spec_geom import edge_len_m as _edge_len_impl   # noqa: E402
from common.spec_geom import edge_len_for_part as _edge_len_for_part  # noqa: E402
from common.spec_geom import is_panel as _is_panel_impl      # noqa: E402
from common.spec_geom import plate_dims as _plate_dims       # noqa: E402
from common.spec_lwh import guess_thickness as _guess_thickness  # noqa: E402
from common.bom_identity import is_product_body_name as _is_product_body_name  # noqa: E402


def _dims(spec, qty=None):
    """spec → (L, W, T) mm（长>=宽）。厚度未标注 → T=0.0（**绝不猜板厚**）。

    ★ 2026-10-30 口径收敛：本体已无解析逻辑，统一委托 `common.spec_geom.plate_dims`
      （全项目唯一几何口径）。此前本文件、biz_furnishing_usage、biz_material_class、
      biz_part_template 各有一套，对 `446x390x3` + qty=3 分别得到 (446,390,0) /
      (446,390,18) / (446,390,3) / (446,390,3) —— 一张图三种板厚，报价对不上。

    返回 3 元组是为了兼容既有调用方；需要知道「厚度是否标注」的调用方请直接用
    `common.spec_geom.plate_dims(spec, qty)`（第 4 个返回值 known）。
    """
    try:
        L, W, T, _known = _plate_dims(spec, qty)
        return L, W, T
    except Exception:                                        # noqa: BLE001
        return 0.0, 0.0, 0.0


def _is_panel(p):
    """是否板件（要拆材料/封边/涂装的那种）。唯一口径：spec_geom.is_panel。

    ★ 2026-10-30：词表从规则库单向取（cad_process_rules.panel_words_of），
    不再用内置默认 —— 前端「工艺规则」页改词表后这里立即生效。
    """
    try:
        from backend.cad_process_rules import panel_words_of
        words = panel_words_of()
    except Exception:                                        # noqa: BLE001
        words = None
    return _is_panel_impl(p.get("name"), p.get("spec"), words)


def _usage_area(p, L, W, qty):
    """单件用材面积 × 件数（m²）—— 异形件按**真实轮廓**，其余按包围盒。

    ★ 2026-10-30（用户报「异形结构部件」）：图纸里 L 形/弧形/U 形件的真实多边形
      一直都在（矢量解析 shapely 已经算出来了），只是建 BOM 行时退化成宽×高。
      对规则矩形两者相等；对异形件包围盒会多算 10%~30% 的料。
      口径：**外轮廓算料，不扣内孔** —— 掏下来的洞是废料，L 形缺角那块料仍可
      另用；开料边角损耗由统一的损耗系数覆盖，不在这里重复算。
    返回 ``(area_m2, source, info)``；source ∈ profile/explicit/geom_contour/bbox。
    """
    try:
        from common.part_profile import area_of_part
        r = area_of_part(p, profile_only=True)
        a1 = r.get("area_m2")
        if a1:
            return float(a1) * qty, (r.get("source") or "profile"), r
    except Exception:                                        # noqa: BLE001
        pass
    return (L * W / 1e6) * qty, "bbox", {}


def _host_key_of(o):
    """宿主行键：node_key > part_no > name（与 biz_material_gate.host_key 同口径）。

    图号可重复、中文名常重名（五块门板都叫「亚特兰特门板」）—— 材料行归属必须按行键认。
    """
    try:
        from business_logic.biz_material_gate import host_key as _hk
        return _hk(o)
    except Exception:                                        # noqa: BLE001
        return str(o.get("node_key") or o.get("part_no") or o.get("name") or "").strip()


def _can_derive_here(p):
    """这个部件能不能派生材料行（两条硬条件的唯一口径，见 biz_material_gate）。

    ① 外购/材料行不能派生出材料；② 只有自制件才是「材料加工成上级」的那一层。
    闸门模块缺失时退回本文件旧判据（等价，保证单独跑本模块也不至于全放行）。
    """
    try:
        from business_logic.biz_material_gate import can_host_materials as _gate
        return _gate(p, require_selfmade=True)
    except Exception:                                        # noqa: BLE001
        return (str(p.get("make_type") or "").strip() == "自制"
                and str(p.get("category") or "") != "材料")


def _norm(v, default=0.0):
    try:
        f = float(v)
        return f if f > 0 else default
    except Exception:                       # noqa: BLE001
        return default


# 计数类单位（件 / 个 / pcs…）：板件的耗材不是「几件」，而是「多少平方」。
_COUNT_UNITS = {"piece", "个", "件", "pcs", "pc", "只", "支", ""}


def _unit_dim(u):
    """单位量纲（mass/length/area/count/form/None）—— 唯一口径见 common.units。"""
    try:
        from common.units import dim_of
        return dim_of(u)
    except Exception:                                        # noqa: BLE001
        return None


# 板材类关键词（材料库键形如「18mm刨花双面/M11暖白/4*8」：用 刨花 而非 板 字）
_BOARD_TOKENS = ("板", "刨花", "密度", "多层", "防潮", "夹", "岩板", "木饰", "饰面")

# 饰面/涂装码识别：VLM（或视觉建盒）常把油漆/色号（TS24-C-牛仔蓝（水性漆）等）误写进
# material，污染计价键 → 计价查不到（price=0）。这类码不含板材基材词（板/刨花/多层…），
# 且带 漆/水性/色号/TS 前缀 → 视为「饰面码」，应从 material 剥离到 extra_json.surface_treatment。
_SURFACE_TOKENS = ("漆", "（水性", "水性", "涂装", "色号", "烤漆", "喷粉", "粉末", "饰面")
_BOARD_GUARD = ("板", "刨花", "密度", "多层", "防潮", "夹", "岩板", "木饰",
                "LSB", "颗粒", "欧松", "实木", "贴皮", "木皮")


def _is_surface_code(s):
    """material 值是否是「饰面/涂装/色号」码（应剥离出 material，而非当基材计价键）。"""
    s = str(s or "").replace("\n", " ").strip()
    if not s:
        return False
    if any(tok in s for tok in _BOARD_GUARD):
        return False                      # 含板材基材词 → 当真材质保留
    if re.search(r"^TS\d", s, re.I):
        return True                       # TS 色号前缀（Teknos 等）
    if any(tok in s for tok in _SURFACE_TOKENS):
        return True
    return False


def _board_lib_key(mdb, thickness_mm, prefer_warm=None, prefer_multi=False, prefer_kw=None):
    """按**规则**从材料库挑基材板材键，返回 (key, row, rule)。

    ★ 2026-11-25 用户口径「材料库匹配用尺寸做不到，尺寸就是无法对的，最多用规则」：
      图纸没声明材质时不再自动挑默认板材（直接落「待补充物料」等人工下拉选择）；
      只有**声明了材质**但库键未精确命中时，才按声明关键词 + 厚度找候选。
      候选厚度先做硬闸：有厚度要求时库里必须有同厚度证据（18mm/PLY18/t=18），
      不再拿 15mm 板给 25mm 件顶包；同厚度内再按材质族/混油/有价排序。
    """
    if mdb is None:
        return None, None, ""
    rows = mdb.rows or {}
    try:
        t = float(thickness_mm or 0)
    except (TypeError, ValueError):
        t = 0.0
    if t <= 0:
        t = 0.0
    ti = int(round(t)) if t > 0 else 0
    tp = ("%dmm" % ti) if ti > 0 else ""
    pref = str(prefer_warm or "")
    # 材质族关键词（图纸声明材质，如「水曲柳」）——命中的库行优先，避免掉到默认板材
    _kw = [t for t in re.findall(r"[\u4e00-\u9fa5]{2,}",
                                 re.sub(r"[\s()（）·、,，]+", "", str(prefer_kw or "")))
           if t not in ("材质", "待补", "板材", "板件", "实木", "贴面", "饰面")]
    cands = []          # (score, key, row, rule)
    for k, v in rows.items():
        ks = str(k)
        nm = str(v.get("name") or "")
        # 匹配串 = 键 + 名称：库里键常是缩写（PLY18/PB18），板材词（多层/板）在 name 列
        full = ks + " " + nm
        if not any(tok in full for tok in _BOARD_TOKENS):
            continue
        if "漆" in full or "本体加工" in full or "非物料" in full:
            continue                        # 油漆/加工费/非物料行不算基材
        if str(v.get("usage_unit") or "").strip() not in ("m2", "㎡"):
            continue
        try:
            price = float(v.get("price") or 0)
        except (TypeError, ValueError):                       # noqa: BLE001
            price = 0.0
        th_hit = False
        if ti > 0:
            th_hit = bool(tp in full
                          or re.search(r"(?i)\b(PLY|PB|MDF|OSB|ECO|FJW|SW|PVC)[-_\s]?%d\b" % ti, full)
                          or re.search(r"\bt\s*[=＝]\s*%d\b" % ti, full, re.I)
                          or re.search(r"\b%d\s*mm\b" % ti, full, re.I))
        # 材质规则是**硬条件**（图纸声明了材质时）：库里没有这个材质的板材 →
        # 宁可落占位行报「声明材质未入库」，也不拿别的板材顶包报价（材质错=价格错）。
        kw_hit = bool(_kw and any(t in full for t in _kw))
        if _kw and not kw_hit:
            continue
        # ★ 2026-11-25 用户口径：不许拿相近板厚顶包。图纸/声明有厚度时，
        #   库里必须有同厚度证据（18mm/PLY18/t=18 等）；25mm 找不到就落
        #   「待补充物料」等人工选，不能自动拿 15mm 板报错价。
        if ti > 0 and not th_hit:
            continue
        # 打分：厚度命中 > 材质族命中 > 混油/多层优先 > 有价 > 暖白/双面偏好
        score = 0.0
        if th_hit:
            score += 10
        _f2 = full.upper()
        if kw_hit:
            score += 6            # 材质族规则：图纸声明材质出现在库行（水曲柳→水曲柳实木板）
        if prefer_multi and ("多层" in full or "PLY" in _f2 or "混油" in full):
            score += 4
        if ("暖白" in full or "双面" in full) and pref:
            score += 3
        if price > 0:
            score += 2
        # 厚度档接近度：库行里能读出 mm 时按距离加分（厚度只排序，不做硬条件）
        if ti > 0:
            _ths = [float(x) for x in re.findall(r"(\d{1,2}(?:\.\d+)?)\s*(?:mm|t\b)", full, re.I)]
            if not _ths:
                _ths = [float(x) for x in re.findall(
                    r"(?i)(?:PLY|PB|MDF|OSB|ECO|FJW|SW|PVC)[-_\s]?(\d{1,2})\b", full)]
            if _ths:
                _dd = min(abs(x - ti) for x in _ths)
                score += max(0.0, 5.0 - _dd) / 2.0      # 同档 +2.5，差 1mm +2，差≥5mm 0
        cands.append((score, ks, v, ("board:thk" if th_hit else "board:any")))
    if not cands:
        return None, None, ""
    # 稳定排序：分数降序 → 键名升序（不随物料库行顺序跳）
    cands.sort(key=lambda x: (-x[0], x[1]))
    _top = cands[0]
    return _top[1], _top[2], _top[3]


def _lib_show_name(mdb, key, fallback=""):
    """库键 → 名称列显示值（物料库 name 列中文名）。**名称只做显示，键归计价**。

    ★ 2026-11-25（用户实报「ERP 编号回填到了名称上」）：物料库按 ERP 品号建键
      （封边条=1.05.01.0770、板材=001000001…）。派生材料行原先把**键**直接写进
      part_no/name → BOM 名称列显示成纯品号，车间看不出是什么料。字段关系定死：
        name               ← 物料库 name 列（中文名）
        material / part_no ← 库键（match_key，计价键，不参与显示替换）
        erp_material_code  ← 物料库 material_code 列（读路径 attach_mat_erp_code 回填）
      库里查不到该键（占位行 / 未建档）→ 原样返回 fallback（图纸声明材质原文）。
    """
    k = str(key or "").strip()
    if not k:
        return str(fallback or "")
    try:
        row = (mdb.rows or {}).get(k) if mdb is not None else None
        # ★ 2026-11-25（用户实报「明细表材质写着刨花板，咋还识别出来了英文」）：
        #   库名等于键（PB18/MDF18 这类空壳行）时回落材质别名反向表 → 中文名。
        #   规则唯一实现在 backend.bom_master_data.material_show_name（懒加载防循环导入）。
        from backend.bom_master_data import material_show_name as _msn
        return _msn(k, row or {}) or str(fallback or k)
    except Exception:                                        # noqa: BLE001
        return str(fallback or k)


def _render_mat_tpl(tpl, part, L, W, T, declared):
    """渲染材料行模板：`{material}` 图纸材质 / `{name}` 件名 / `{spec}` 图纸规格 /
    `{thickness}{width}{length}` 数值 / `{od}{diameter}{model}`。

    ★ 2026-12-03：派生材料规则里「用材质派生 还是 固定值」就靠这一处渲染：
      模板留空 → 调用方走原路径（用图纸声明材质）；写了字面量 → 固定材料名。
      没有第二套解析，也不认识除下列占位符以外的写法（不猜）。
    """
    s = str(tpl or "").strip()
    if not s:
        return ""

    def _num(v):
        try:
            f = float(v)
        except (TypeError, ValueError):
            return ""
        return ("%d" % f) if abs(f - round(f)) < 1e-6 else ("%g" % f)

    rep = {
        "material": str(declared or ""),
        "name": str(part.get("name") or part.get("part_no") or ""),
        "spec": str(part.get("spec") or ""),
        "thickness": _num(T), "width": _num(W), "length": _num(L),
        "od": _num(part.get("od")), "diameter": _num(part.get("diameter")),
        "model": str(part.get("model") or ""),
    }
    out = s
    for k, v in rep.items():
        if "{" + k + "}" in out:
            out = out.replace("{" + k + "}", v)
    return out.strip()


def _apply_mat_row_rule(row, spec):
    """材料明细行上配的「部件标识 / ERP编号 / 用量计算」落到派生行上。

    ★ 2026-12-03 晚（用户口径「少了材料、部件标识、ERP编号以及用量计算」）：
      三列都是**覆盖**语义，没配就完全沿用原逻辑（零回归）：
        part_flag  part → 这行落成部件（自制）；purchase → 落成外购件；空/ material → 材料行
        erp_code   直接写 erp_material_code，后续 ERP 匹配不再猜
        usage_mode 强制用量口径：area=m2 / length=m / weight=kg / part_qty=件 / detail_qty=原单位
    """
    if not isinstance(row, dict) or not isinstance(spec, dict):
        return row
    _flag = str(spec.get("part_flag") or "").strip()
    if _flag == "part":
        row["category"] = "部件"
        row["make_type"] = "自制"
        row["_is_part_row"] = True
    elif _flag == "purchase":
        row["category"] = "材料"
        row["make_type"] = "外购"
    _code = str(spec.get("erp_code") or "").strip()
    if _code:
        row["erp_material_code"] = _code
    _u = _USAGE_UNIT.get(str(spec.get("usage_mode") or "").strip())
    if _u:
        row["unit"] = row["usage_unit"] = row["purchase_unit"] = _u
    # ★ 2026-12-03（用户口径「让圆片也按 m² 计算」）：口径必须跟着行走。
    #   材料行的 name/material 已经是材料库键（HR鐵板 …），落库算用量时
    #   craft_rules 再匹配不到宿主部件 → 圆片/型材又被按件算。带上 usage_mode，
    #   compute_part_usage 的 _usage_mode_of 优先认它。没配的行不落此字段（零回归）。
    _mode = str(spec.get("usage_mode") or "").strip()
    if _mode:
        row["usage_mode"] = _mode
    return row


# 用量口径 → 单位（与 bom_rules.USAGE_MODES 一一对应；detail_qty 保留原单位故不列）
_USAGE_UNIT = {"area": "m2", "length": "m", "weight": "kg", "part_qty": "件"}


def _edge_lib_key(mdb, thickness_mm):
    """封边条键：按板厚从材料库挑封边物料（库里形如「0.8*18暖白」，规格备注
    「0.8×18 暖白封边条 0.30 元/米」）。封边条不按板厚区分（任意厚度面板通用），
    故厚度无精确命中时，回退到任意一条真实封边物料（键或名称含「封边/封边条」）。
    返回 key 或 None。"""
    if mdb is None:
        return None
    t = int(round(thickness_mm))
    # ① 优先：规格备注含「封边」且命中板厚（如 0.8*18暖白）
    if t > 0:
        for k, v in (mdb.rows or {}).items():
            note = str(v.get("spec_note") or "")
            if "封边" in note and str(t) in note.replace("×", "*").replace(" ", ""):
                return k
    # ② 退一步：键名或名称含「封边条/封边」即可（封边条与板厚无关，任意真实封边条通用）
    #    ★ 2026-10-30：厚度未知（T=0）时也要走这一步 —— 旧版 `t<=0` 直接 return None，
    #      导致「缺厚度」的板件封边行落成无键的「封边条」，白丢一条真实物料。
    #    ★ 2026-10-30（实报「封边材料费 ¥0」）：这一步原来**取字典里第一条命中的行**，
    #      而物料库多了一条按 m² 卖的「樱桃封边木皮（单价 0）」——库行顺序一变，挑到它
    #      就 5.016m 的用量配 m² 采购单位 → 假缺口「缺换算 m→m²」+ 材料费 ¥0。
    #      改为**按可计价程度排序**：① 计量单位是长度（m，和用量同量纲）
    #      ② 有单价；同分按键名排序（结果稳定，不随库行顺序跳）。
    _LEN_UNITS = {"m", "米", "meter", "meters", "lm", "延米"}
    best_k, best_score = None, -1
    for k, v in (mdb.rows or {}).items():
        nm = str(v.get("name") or "")
        if not ("封边条" in str(k) or "封边" in str(k) or "封边条" in nm or "封边" in nm):
            continue
        u = str(v.get("usage_unit") or "").strip().lower()
        pu = str(v.get("purchase_unit") or "").strip().lower()
        try:
            price = float(v.get("price") or 0)
        except Exception:                                    # noqa: BLE001
            price = 0.0
        score = (2 if (u in _LEN_UNITS or pu in _LEN_UNITS) else 0) + (1 if price > 0 else 0)
        if score > best_score or (score == best_score and (best_k is None or str(k) < str(best_k))):
            best_k, best_score = k, score
    return best_k


def _paint_lib_key(mdb, product_name):
    """混油柜 → 水性漆键（库里 TS24-C-牛仔蓝（水性漆）之类）。"""
    if mdb is None:
        return None
    pn = str(product_name or "")
    for k in (mdb.rows or {}):
        if ("漆" in k or "混油" in k) and "水性" in k:
            if not pn or pn.split("（")[0] in k or k.split("（")[0] in pn:
                return k
    for k in (mdb.rows or {}):
        if ("漆" in k or "混油" in k) and "水性" in k:
            return k
    return None


def _edge_sides(p, cfg=None):
    """件名 → 见光边集合 (长边1, 长边2, 短边1, 短边2)，1=封边。

    ★ 2026-10-30：判定 + 词表 + 兜底**只有一处实现**
      `backend.cad_process_rules.edge_sides_of`（读规则库 → 调 spec_geom）。
      本函数与 `biz_furnishing_usage._edge_sides_of` 都是它的薄封装 ——
      此前两处各判一次、词表各写一份，同一张图封边长度能差 2~3 倍。
    """
    try:
        from backend.cad_process_rules import edge_sides_of
        return edge_sides_of(str(p.get("name") or ""), cfg)
    except Exception:                                        # noqa: BLE001
        return (1, 1, 0, 0)


def _hole_count(p, L, W, T=0.0):
    """孔数（件类型+尺寸 → 系统孔/杯孔/销孔）。规则库不可用或异常时返回 0。"""
    try:
        from backend.cad_process_rules import hole_count as _hc
        return _hc(p, L, W, T)
    except Exception:                                        # noqa: BLE001
        return {"total": 0}


def _hole_times(p, L, W, T=0.0):
    """钻孔工序 times（次）。异常回落 0（调用方按 1 次处理）。"""
    try:
        from backend.cad_process_rules import hole_times as _ht
        return _ht(p, L, W, T)
    except Exception:                                        # noqa: BLE001
        return 0.0


def _edge_len_m(L, W, sides):
    """见光边总长(m)：按边集合逐条累加。L=长边, W=短边（mm）。

    口径唯一实现：`common.spec_geom.edge_len_m`（单件，未乘 qty）。
    **不要**改用「周长 × 条数」：周长是 2L+2W，乘条数在几何上无意义，
    旧版 `perim * 2.0` 实算成 8 条边，2000×600 门板封边虚高 2.6 倍。
    """
    return _edge_len_impl(L, W, sides)


def _edge_factor(p, cfg=None):
    """兼容壳：见光边等效条数（0~4），供只关心「封不封」的旧调用方使用。

    ⚠ 不要再拿它乘周长：`周长 × 条数` 在几何上无意义（旧 bug 的来源）。
       需要长度请用 `_edge_len_m(L, W, _edge_sides(p, cfg))`。
    """
    return float(sum(_edge_sides(p, cfg)))


def _asm_qty(parts, assemblies):
    """装配名 → 用量（用于父阶几何聚合 & 材料用量基线）。"""
    q = {}
    for a in (assemblies or []):
        n = str(a.get("name") or "").strip()
        if n:
            q[n] = _norm(a.get("qty"), 1.0)
    for p in (parts or []):
        par = str(p.get("parent") or "").strip()
        if par and par not in q:
            q[par] = _norm(p.get("qty"), 1.0)
    return q


# ============ 部件级材质材料行（2026-10-30 吸收 attach_selfmade_material_layer）============
# 用户口径（2026-10-19 起）：**部件自制是由材料加工而成** —— 部件带显式工序时，
# 必须在部件自身名下有一行「材质材料行」，工序移挂过去（加工费随材料行走）。
# 2026-10-30 收敛：这条链并入 derive_analysis_materials（唯一产行器），
# bom_tree / biz_parse_persist 不再单独调 attach_selfmade_material_layer。
def _asm_explicit_procs_of(a):
    """部件节点上「显式挂的工序」→ [(标准名, 次数)]（procs 优先、兼容 processes 旧格式）。"""
    out, seen = [], set()
    for _src in (a.get("procs"), a.get("processes")):
        for it in (_src or []):
            nm = it.get("name") if isinstance(it, dict) else it
            tm = it.get("times", 1) if isinstance(it, dict) else 1
            nm = str(nm or "").strip()
            if not nm:
                continue
            try:
                tm = max(int(float(tm or 1)), 1)
            except (ValueError, TypeError):
                tm = 1
            if (nm, tm) not in seen:
                seen.add((nm, tm))
                out.append((nm, tm))
    return out


def _derive_asm_material_rows(parts, asms, cfg=None, mdb=None):
    """部件级段：自制部件带显式工序 → 补/复用「材质材料行」，工序移挂。

    语义与已下线的 attach_selfmade_material_layer **逐条一致**（2026-10-19 口径）：
      ① 已有直接材料行（category=材料 且 parent=本部件）→ 工序并入第一条，不新建；
      ② 同材质子树合并：子树里已有同材质材料行 → 工序并到那条（一条料一条工艺路线）；
      ③ 顶层产品级不新建；模板部件不补；有自制子件不补；无图号占位部件不补；
      ④ 工序移挂 + `_procs_on_material` 标记（幂等：这遍已搬过就跳过）。

    返回 ``(asm_rows, moved_count)``：asm_rows 是**新建**的材料行（未进 parts，
    由调用方统一编号 / 排队 / 挂载）；工序搬移已就地写入 asms。
    """
    asms = [a for a in (asms or [])
            if str(a.get("name") or "").strip() and str(a.get("name") or "").strip() != "未分类"]
    if not asms:
        return [], 0
    # ---- 部件父子解析（中文名 / 图号，尽力而为；解析不了就当无子树）----
    _by_name, _by_pno = {}, {}
    for _a in asms:
        _n = str(_a.get("name") or "").strip()
        _p = str(_a.get("part_no") or "").strip()
        if _n and _n not in _by_name:
            _by_name[_n] = _a
        if _p:
            _by_pno.setdefault(_p.upper(), _n)

    def _resolve_pname(v):
        v = str(v or "").strip()
        if not v:
            return ""
        if v in _by_name:
            return v
        hit = _by_pno.get(v.upper())
        if hit:
            return hit
        return _by_pno.get(re.sub(r"[\d\-]+$", "", v.upper()) or "", "")

    def _parent_is(p, aname):
        return bool(_resolve_pname(p.get("parent")) == aname and str(p.get("parent") or "").strip())

    _children = {}
    for _a in asms:
        _n = str(_a.get("name") or "").strip()
        _p = _resolve_pname(_a.get("parent"))
        if _n and _p and _p != _n:
            _children.setdefault(_p, set()).add(_n)
    _height = {}

    def _height_of(n):
        if n in _height:
            return _height[n]
        _height[n] = 0                        # 防环：先占位
        d = 0
        for c in _children.get(n, ()):
            d = max(d, _height_of(c) + 1)
        _height[n] = d
        return d

    def _descendants(n):
        out, stack = set(), [n]
        while stack:
            for c in _children.get(stack.pop(), ()):
                if c not in out:
                    out.add(c)
                    stack.append(c)
        return out

    moved = created = 0
    asm_rows = []
    for a in sorted(asms, key=lambda x: _height_of(str(x.get("name") or "").strip())):
        aname = str(a.get("name") or "").strip()
        if a.get("_procs_on_material"):
            continue                        # 幂等：这遍构建里已搬过
        try:
            from business_logic.biz_material_gate import can_host_materials as _gate
            _can = _gate(a, require_selfmade=False)
        except Exception:                                    # noqa: BLE001
            _can = (str(a.get("make_type") or "").strip() != "外购"
                    and str(a.get("category") or "").strip() != "材料")
        if not _can:
            continue
        explicit = _asm_explicit_procs_of(a)
        if not explicit:
            continue                        # 没显式工序 → 保持现状（兜底组装仍挂部件）
        # —— 2026-11-08 BOM 挂载口径：所有加工工序（含去毛刺）都上「材料行」 ——
        # ★ 2026-11-26 用户口径：层级规则已删除（判定规则已覆盖），
        #   显式工序固定挂材料行，不再按规则判目标行；部件行不再保留显式工序。
        _to_material = list(explicit)

        is_top = not str(a.get("parent") or "").strip()
        mat_rows = [p for p in parts
                    if str(p.get("category") or "").strip() == "材料" and _parent_is(p, aname)]
        # 同材质子树合并：子树里已有的材料行，材质与本部件相同（含双方都未知）→ 合并
        if not mat_rows and not is_top:
            _amat = str(a.get("material") or "").strip()
            _sub = _descendants(aname)
            _same = [p for p in parts
                     if str(p.get("category") or "").strip() == "材料"
                     and str(p.get("parent") or "").strip() in _sub
                     and str(p.get("material") or "").strip() == _amat]
            if _same:
                mat_rows = _same[:1]
        if not mat_rows:
            if is_top:
                continue                    # 顶层产品级不新建材料行
            if a.get("_from_template"):
                continue                    # 模板已补下阶 → 不重复补
            if any(p.get("make_type") == "自制" and _parent_is(p, aname) for p in parts):
                continue                    # 有自制子件 → 材料由子件带出，不补占位行
            if not str(a.get("part_no") or "").strip():
                continue                    # 无图号占位部件不给它补行（防孤儿挂「未分类」）
            mat_name = str(a.get("material") or "").strip()
            if not mat_name:
                # ★ 2026-10-31（用户口径「不需要写待补充物料()」）：部件没声明材质 →
                #   不补待补充物料假行；加工工序留部件层（不搬），缺口如实上报。
                #   本分支不强行加 组装/去毛刺（无材料行即不搬，最小改动），装配费由
                #   build_asm 兜底承接。
                # ★ 2026-11-11 边界说明（别误当成口径不一致）：
                #   今天推翻 10-31 只针对**板件级基材派生**（本文件下方
                #   derive_analysis_materials 里 bkey 落空 → 补「待补充物料」占位行），
                #   说的是「图纸**声明了**材质、但物料库没建档」这一支。
                #   此处是**部件级/装配级**：部件自身压根没声明材质（另一类缺料），
                #   且本段职责是把显式加工工序移挂到材质行 —— 造占位行就得让它
                #   承载工序，与板件级「占位行不承载工序 / 不伪装真料」红线冲突，
                #   还会撞模板去重（tests/test_part_template.py ⑦）。
                #   故此处**维持 10-31 口径不变**，只留注释厘清适用范围。
                continue
            _row = {
                "part_no": mat_name,                 # 材料行编码 = 材质名（与部件图号互不混淆）
                # ★ 2026-11-25：名称取物料库中文名（mat_name 仍是计价键）
                "name": _lib_show_name(mdb, mat_name, mat_name),
                "spec": str(a.get("spec") or ""),
                "material": mat_name,
                "qty": a.get("qty", 1),
                "unit": str(a.get("unit") or "") or "kg",
                "make_type": "外购",
                "category": "材料",
                "parent": aname,                     # 归属 = 宿主部件自身（加工出它的那级）
                "source": aname,
                "processes": [],
                "procs": [],
                "features": [],
                "remark": "材料行（部件自制下挂材质，2026-10-19 口径）",
                "edge": "",
                "texture": "",
                "_selfmat": True,
                "_mat_of": str(a.get("part_no") or aname),
                "_host_key": str(a.get("node_key") or a.get("part_no") or a.get("name") or ""),
            }
            asm_rows.append(_row)
            mat_rows = [_row]
            created += 1
        # 加工工序移挂到材质材料行（合并去重；主材料行 = 第一条）
        primary = mat_rows[0]
        _have = set()
        for it in (primary.get("procs") or []):
            _n = it.get("name") if isinstance(it, dict) else it
            _t = it.get("times", 1) if isinstance(it, dict) else 1
            _have.add((str(_n or "").strip(), _t))
        for nm, tm in _to_material:
            if (nm, tm) not in _have:
                primary.setdefault("procs", []).append({"name": nm, "times": tm})
        _cur = [str(x).strip() for x in (primary.get("processes") or []) if str(x).strip()]
        primary["processes"] = _cur + [nm for nm, _t in _to_material if nm not in _cur]
        # 部件行不再保留显式工序（全部挂材料行，2026-11-26 用户口径）
        a["procs"] = []
        a["processes"] = []
        a["_procs_on_material"] = str(primary.get("name") or "")
        # ★ 2026-12-04（用户口径「材料不会有加工制程也不能有」）：工序可以挂在材料行
        #   （开料/封边/钻孔是在材料上做的），但**加工制程**只属于部件与产品 ——
        #   派生时把材料行上的制程清干净，落库的 extra_json 也不带，页面上不会再有。
        primary["process_routes"] = []
        primary["process_categories"] = []
        moved += 1
    return asm_rows, moved


def derive_analysis_materials(parts, assemblies, cfg=None, product_name="", mdb=None, log=None):
    """把**工厂自制件**拆成材料行（基材/用料/封边条/油漆），工序移挂材料行，几何聚合到父阶。

    ★ 2026-10-30b 用户口径：派生**不限板件** —— 五金、门窗、沙发、型材……只要是
    自制件就该有「材料加工成上级」的那一层。板件走几何口径（面积/封边），非板件按
    图纸声明的材质挂料、单位随物料库，算不出就如实报缺口，绝不编数。

    原地修改 parts（追加材料行、清部件端工序）；返回 (parts, assemblies)。
    幂等：已有 category=材料 行的部件不再重复派生。
    """
    parts = list(parts or [])
    asms = list(assemblies or [])
    # ★ 2026-11-19（用户实报「两块左右旁板都没派生材料出来」，实测 572×680×9 的料挂到了
    #   680×541×18 那块同名板下）：host_key 取 node_key > part_no > name，而同名多份部件的
    #   这三样**完全相同**（图里每块都叫「左旁板」，part_no 也是「左旁板」）→ 第一个同名实例
    #   先把行键占走，后面的同名实例在幂等判据里被判「已派生过」直接 continue，
    #   它们的材料行全堆到第 1 份名下，自己名下永远空着。
    #   口径：派生前先给「同名多份」的部件补**唯一行键**（name#2 / name#3…），
    #   part_no / name 一个字不改（图号可重复的既有口径不动），唯一性只落在 node_key 上。
    _dup_counts, _dup_seen = {}, {}
    for _p in parts:
        if str(_p.get("category") or "") == "材料":
            continue
        _n = str(_p.get("name") or _p.get("part_no") or "").strip()
        if _n:
            _dup_counts[_n] = _dup_counts.get(_n, 0) + 1
    for _p in parts:
        if str(_p.get("category") or "") == "材料":
            continue
        _n = str(_p.get("name") or _p.get("part_no") or "").strip()
        if not _n or _dup_counts.get(_n, 0) < 2:
            continue
        if str(_p.get("node_key") or "").strip():
            continue                      # 已有唯一行键（人工改过/重派生）→ 不动
        _dup_seen[_n] = _dup_seen.get(_n, 0) + 1
        _p["node_key"] = "%s#%d" % (_n, _dup_seen[_n])
    # ★ 2026-10-31（用户实报「BOM 树同产品同层重复数据」）：派生是确定性的 ——
    #   每遍先把上一轮**自动派生**的材料行剥离（工序退回宿主），再重派生，
    #   让本函数变成「替换」而不是「追加」。旧行认不出的根因是 `_host_key` 在
    #   normalize_bom_ids 之前生成（宿主还叫门板），落库后宿主行键变成门板#2/#3…
    #   人工行（_manually_hosted）/ 模板行（_from_template）/ 无标记材料行一律不动。
    #   清理失败不影响主链路（保守回退为旧的「按 _host_key 幂等」）。
    _detached = 0
    _legacy_snap = {}
    try:
        from business_logic.biz_selfmat_clean import detach_derived_rows as _detach
        parts, asms, _detached, _restored, _legacy_snap = _detach(parts, asms)
    except Exception:                                        # noqa: BLE001
        _detached = 0
        _legacy_snap = {}
    if _detached:
        _msg = ("[分析材料] 剥离上一轮自动派生材料行 %d 条（工序已退回宿主）→ 按当前宿主重派生，"
                "避免同层重复" % _detached)
        if callable(log):
            try:
                log(_msg)
            except Exception:                                # noqa: BLE001
                pass
        else:
            print(_msg)
    if cfg is None:
        try:
            import business_logic.biz_bom_pipeline as _bp
            cfg = _bp._engine().CONFIG
        except Exception:                    # noqa: BLE001
            cfg = {}
    CONFIG = cfg or {}
    pn = str(product_name or CONFIG.get("product_name") or "")
    is_painted = ("混油" in pn) or ("漆" in pn)

    def _painted_here(p):
        """本件是否漆面：产品名说了「混油/漆」，或**这一行自己声明的材质**说了。

        ★ 2026-11-04（用户实报 柜单修复引出）：旧口径只看产品名 —— 而产品名一旦取
          标题栏的正规名（「二层次卧床头柜」里没有「混油」二字），整柜的油漆材料行
          就全部不派生（材料费/面积口径跟着掉），反过来产品名是文件名「…混油柜单」时
          又会有。图纸每一行 material 都白纸黑字写着「混油」，这是①属性里的直接证据，
          比名字里有没有品类字稳。故产品名与行声明材质**任一**命中即算漆面件。
        """
        if is_painted:
            return True
        _s = "%s %s" % (p.get("material") or "", p.get("texture") or "")
        return ("混油" in _s) or ("清油" in _s) or ("油漆" in _s)

    # 已派生过的部件（其名下已有材料行）→ 跳过，避免重跑重复加行
    # ★ 2026-10-30（材料归属按**行键**不按名字）：五块门板都叫「亚特兰特门板」，
    #   旧版按名字记 _done / 按名字挂行 → 一块门板的材料行被当成"全体都派生过了"，
    #   其余四块要么被跳过、要么把材料行堆到第一块下面。这里统一按宿主行键认。
    _done, _done_names = set(), set()
    _name_cnt = {}
    for _p0 in parts:
        _n0 = str(_p0.get("name") or _p0.get("part_no") or "").strip()
        if _n0:
            _name_cnt[_n0] = _name_cnt.get(_n0, 0) + 1
    for p in parts:
        if str(p.get("category") or "") == "材料":
            # ★ 2026-11-28（用户实报「新增材料，下面派生的材料就消失了」）：
            #   人工新增/改挂的材料行是**额外物料**，不是「这个宿主已经拆过料」的证据。
            #   旧逻辑把它当基材记进 _done → 自动派生行被剥离后不再重派生，
            #   宿主自己的板材/封边整批消失。只允许自动派生行/模板行占位。
            if p.get("_manual_added") or p.get("_manually_hosted"):
                continue
            # ★ 2026-11-25（用户口径「即便没封边也应该有板材」）：
            #   只有**基材行**才算「这个宿主已拆料」；封边条/油漆是按几何附加的
            #   子行，不能因为宿主名下已有一条封边条，就把基材行整个跳过。
            #   新行带 _mat_kind；旧行按行名/备注识别（已带人工标记的上面已跳过）。
            _mk0 = str(p.get("_mat_kind") or "")
            _nm0 = str(p.get("name") or p.get("part_no") or "").strip()
            _rm0 = str(p.get("remark") or "").strip()
            if _mk0:
                _is_base0 = (_mk0 == "base")
            else:
                _is_base0 = not (
                    _nm0 in ("封边条", "水性漆", "油漆")
                    or _rm0.startswith("分析材料·封边")
                    or _rm0.startswith("分析材料·油漆")
                )
            if not _is_base0:
                continue
            _hk0 = str(p.get("_host_key") or "").strip()
            _mo0 = str(p.get("_mat_of") or "").strip()
            if _hk0:
                _done.add(_hk0)
            elif _mo0:
                _done_names.add(_mo0)          # 老数据只记了宿主名字，名字唯一时才敢用

    # ★ 2026-11-02（用户口径「BOM 数据列都能改」）：材料行被删掉后，宿主不能再
    #   带着上一次的「已拆材料」标记 —— 否则树里宿主永远不计价、材料也没了。
    #   这里按**当前是否真有材料行**复位；模板宿主由模板自己管，不碰。派生出新行时
    #   会在下面重新置位。
    for _p0 in parts:
        if str(_p0.get("category") or "") == "材料" or _p0.get("_from_template"):
            continue
        if not _p0.get("_selfmat_decomposed"):
            continue
        _hk1 = _host_key_of(_p0)
        _nm1 = str(_p0.get("name") or _p0.get("part_no") or "").strip()
        _still = bool(_hk1 and _hk1 in _done) or bool(
            _nm1 and _name_cnt.get(_nm1, 0) == 1 and _nm1 in _done_names)
        if not _still:
            _p0.pop("_selfmat_decomposed", None)

    aq = _asm_qty(parts, asms)
    created = moved = paint = edge = placeholders = 0
    _base_gaps = []             # 没有基材键、按新口径不落占位行的宿主（只记缺口）
    new_rows = []
    # ★ 2026-11-21 复核：下方色号/饰面词过滤只针对「按宿主声明材质建的基材行」，
    #   封边条/油漆这类按几何另建的行不参与（见 _drop_rows 分支）。
    _base_row_ids = set()
    # 父阶几何聚合表
    parent_geom = {}

    # ★ 2026-11-19（用户实报：餐边柜是总装图、下面还有 柜体/侧板/顶板/底板…，
    #   却在它自己下面派生出一条「待补充物料」）。口径：派生材料只属于**拿料加工的最后
    #   一级自制件**；装配节点的料已经在其自制叶子件那级逐行算过，再给装配派生
    #   = 重复计料 + 树上多一层垃圾行。
    _kids = {}
    def _nkey_safe(v):
        return re.sub(r"\s+", "", str(v or "")).lower()
    for _c in parts:
        _pn = str(_c.get("parent") or "").strip()
        if _pn:
            _kids.setdefault(_pn, []).append(_c)
    # ★ 2026-11-20（用户实报：装配节点「柜体」只在 assemblies 里、不是 parts 行，
    #   父链断裂 → 上层「餐边柜」被当成叶子件又派生一条「待补充物料」）。
    #   父链必须同时包含 assemblies 的 name/parent，才能认出中间装配节点。
    for _a in asms:
        _an = str(_a.get("name") or _a.get("part_no") or "").strip()
        _ap = str(_a.get("parent") or "").strip()
        if _an and _ap and _nkey_safe(_an) != _nkey_safe(_ap):
            _kids.setdefault(_ap, []).append(_a)
    # ★ 父字段与件名的写法常不一致（多空格/全角空格、写图号、写产品名）→ 统一按
    #   「去空白 + 小写」比对，否则装配节点会被误判成叶子件，自己再派生一条料。
    def _nkey(v):
        return re.sub(r"\s+", "", str(v or "")).lower()

    _kids_n = {}
    for _k, _v in _kids.items():
        _kids_n.setdefault(_nkey(_k), []).extend(_v)
    # 同名别名（图号 ↔ 件名）
    _alias_n = {}
    for _c in parts:
        _n1 = str(_c.get("name") or "").strip()
        _p1 = str(_c.get("part_no") or "").strip()
        if _n1:
            for _alias in (_n1, _p1, _c.get("product_prefix")):
                if _alias:
                    _alias_n.setdefault(_nkey(_alias), _n1)
    # assemblies 也可能是父节点/别名（图号 ↔ 件名），一并登记
    for _a in asms:
        _an1 = str(_a.get("name") or "").strip()
        _ap1 = str(_a.get("part_no") or "").strip()
        if _an1:
            for _alias in (_an1, _ap1, _a.get("product_prefix")):
                if _alias:
                    _alias_n.setdefault(_nkey(_alias), _an1)
    # assemblies 里的部件名/图号：同名部件行带子件时按「结构装配」跳过派生。
    _asm_keys_n = set()
    for _a in asms:
        for _v in (_a.get("name"), _a.get("part_no"), _a.get("node_key")):
            _k = _nkey(_v)
            if _k:
                _asm_keys_n.add(_k)

    def _children_of(name):
        _v = _kids_n.get(_nkey(name))
        if _v:
            return _v
        _a = _alias_n.get(_nkey(name))
        return _kids_n.get(_nkey(_a)) if _a else []

    def _has_selfmade_leaf_under(name, _seen=None):
        """该节点下面（递归）是否还有「自制 + 无子件」的叶子件。"""
        _seen = _seen or set()
        _k = _nkey(name)
        if not _k or _k in _seen:
            return False
        _seen.add(_k)
        for _c in _children_of(name):
            _cn = str(_c.get("name") or _c.get("part_no") or "").strip()
            if not _children_of(_cn):
                if str(_c.get("make_type") or "").strip() == "自制":
                    return True
                continue
            if _has_selfmade_leaf_under(_cn, _seen):
                return True
        return False

    # ★ 2026-11-20（用户实报「总装图下不能触发派生材料」）：
    #   落库前那一次派生（biz_pdf_pipeline / biz_parse_persist）拿到的是**原始解析结果**，
    #   level 还没算、产品名可能还停在文件名 —— 旧判据只认 level=1，于是产品总装行
    #   （test 实测 `K03QQ3818下` 600x280x1460）被当成叶子件，派生出「待补充物料」+「3D封边条」。
    #   这里先认「隐式装配层」：像「柜体」这种**不在 parts 行里、却被 ≥2 行当 parent 用**的组名。
    #   有隐式装配层 ⇒ 本产品的顶层（parent 空）只能是装配根，不可能是拿料加工件。
    _implicit_groups = {}
    _row_names = set()
    for _q in parts:
        _nq = str(_q.get("name") or "").strip()
        if _nq:
            _row_names.add(_nkey(_nq))
    for _q in parts:
        _pq = str(_q.get("parent") or "").strip()
        if not _pq:
            continue
        _kq = _nkey(_pq)
        if _kq and _kq not in _row_names:
            _implicit_groups[_kq] = _implicit_groups.get(_kq, 0) + 1

    def _is_product_row(_p):
        """产品总装行 —— 结构根，不是自制叶子件，绝不派生材料。

        判据按证据分级（2026-11-20 用户实报「餐边柜下面是待补充物料」）：
          1. 上游显式标记 `_is_product_row` / `_product_self_row`；
          2. AI 解析把产品行写成 `spec_note = "PRODUCT <产品号>"`（实测
             `K03Q03818下` 产品行就是这种形态），或 extra_json 原始证据同前缀；
          3. 兼容旧数据：level=1、parent 为空、名称与文件产品名一致（包含关系，
             如产品名 `K03QQ3818…餐边柜REV.6` 里的短名 `餐边柜`）。
        只认「产品根」这三个字，不按名字含「柜/板」猜 —— 普通顶层自制件
        （门扇/方管）仍按叶子件口径派生。
        """
        if _p.get("_is_product_row") or _p.get("_product_self_row") \
                or _p.get("_frame_placeholder"):
            return True
        _sn = str(_p.get("spec_note") or "").strip()
        if _sn.upper().startswith("PRODUCT"):
            return True
        _ex = _p.get("extra_json")
        if isinstance(_ex, dict):
            _raw = ((_ex.get("cad_bom") or {}).get("raw") or {})
            if str(_raw.get("evidence") or "").upper().startswith("PRODUCT"):
                return True
        _lv = str(_p.get("level") or "").strip()
        _par = str(_p.get("parent") or "").strip()
        _nm0 = str(_p.get("name") or "").strip()
        # ★ 2026-11-20（用户实报「总装图下不能触发派生材料」）：不依赖 level 的两条证据
        if not _par and _nm0:
            _kn0 = _nkey(_nm0)
            # a) 名称与产品名一致（含包含关系）—— 落库前 level 还没算也认得出
            if pn:
                _kp0 = _nkey(pn)
                if _kn0 and (_kn0 == _kp0 or (len(_kn0) >= 3 and _kn0 in _kp0)):
                    return True
            # b) 顶层 + spec 只有三维外形（无板厚）+ 本图纸有隐式装配层
            #    （真叶子件会带板厚/材质/工序，不会被这条误伤；这里只挡"装配体外框"）
            if len(_implicit_groups) >= 1:
                try:
                    _L0, _W0, _T0 = _dims(str(_p.get("spec") or ""), qty=_p.get("qty"))
                except Exception:                        # noqa: BLE001
                    _L0 = _W0 = _T0 = 0
                if _T0 <= 0 and _L0 > 0 and _W0 > 0:
                    return True
        if _lv in ("1", "1.0") and not _par and _nm0 and pn:
            _kn, _kp = _nkey(_nm0), _nkey(pn)
            if _kn and (_kn == _kp or (len(_kn) >= 3 and _kn in _kp)):
                return True
        return False

    # ★ 2026-11-17（用户实报「材料图纸下方栏位有写，却有的行还是待补充物料」）：
    #   同一块板在图面标注直读（只有「顶板」名称+板厚）与逐帧 VLM（读到旁边
    #   「AZ08免漆」）里各成一行，一个材质空一个有 → 材料行被拆成两条
    #   （待补充物料 ×8 + AZ08免漆 ×3），界面上看就是「同一块板两条料」。
    #   口径：同一产品前缀下**同名**部件，图面已声明材质的，回填给该前缀下同名
    #   未声明的行（同一图框里同一块板不会有第二种材质，属标注口径对齐，
    #   不是凭空推断；原文写进 material_raw，可审计）。
    _decl_by_name = {}
    for _q in parts:
        _dn0 = str(_q.get("name") or "").strip()
        _dm0 = (str(_q.get("material") or "").strip()
                or str(_q.get("material_raw") or "").strip())
        if _dn0 and _dm0:
            _decl_by_name.setdefault(
                (str(_q.get("product_prefix") or "").strip(), _dn0), _dm0)
    for _q in parts:
        _dn0 = str(_q.get("name") or "").strip()
        if not _dn0:
            continue
        _dm0 = (str(_q.get("material") or "").strip()
                or str(_q.get("material_raw") or "").strip())
        if _dm0:
            continue
        _fb = _decl_by_name.get((str(_q.get("product_prefix") or "").strip(), _dn0))
        if _fb:
            _q["material_raw"] = _fb

    for p in parts:
        # ★ 修复（2026-10-26）：material 只放真板材计价键；VLM/视觉建盒会把油漆/色号
        #   （TS24-C-牛仔蓝（水性漆）等）误写进 material → 计价查不到（price=0）。识别为
        #   饰面码 → 搬进 extra_json.surface_treatment，清空 material，让基材分支按板厚
        #   分配 混油多层板（混油柜），饰面另由 is_painted 派生油漆材料行承担。
        _mat = str(p.get("material") or "").strip()
        if _is_surface_code(_mat):
            _st = re.sub(r"\s+", "", _mat)        # 去换行/空格（VLM 常把「蓝\n（水性漆）」拆行）
            _ex = p.get("extra_json") or {}
            if not _ex.get("surface_treatment"):
                _ex["surface_treatment"] = _st
            p["extra_json"] = _ex
            # ★ 2026-11-16（信息不丢）：清空前把图面原文留在 material_raw ——
            #   饰面码不当真材质是对的（否则计价查不到），但图面读到的东西不能凭空消失。
            if not str(p.get("material_raw") or "").strip():
                p["material_raw"] = _mat
            p["material"] = ""
        # ★ 2026-11-20（用户实报）：产品总装行是结构根，不是自制叶子件。
        #   哪怕它下面还没有任何可识别子件（柜体是隐式节点、ASSEMBLIES 里才有），
        #   也绝不能在产品行上派生「待补充物料」。
        if _is_product_row(p):
            continue
        # ★ 2026-10-30：两条硬条件收进 biz_material_gate（外购/材料行不派生、只认自制），
        #   旧的 `make_type != 自制: continue` 只是它的一半 —— 材料行若被标成自制就会再拆一层。
        if not _can_derive_here(p):
            continue
        # ★ 2026-10-30b（用户口径「不一定是板件，五金、门窗、沙发……只要是工厂自己做的
        #   都需要派生」）：能不能派生**不看名字里有没有「板」字**。
        #   旧版 `if not _is_panel(p): continue` 按件名关键词放行 —— 顶线（50*1200*1）、
        #   沙发木架、门窗框、自制五金件明明是厂里下料/焊接/封边做出来的，却整条被跳过，
        #   树上一个材料都没有，等于「自制」白标。
        #   新口径：闸门已保证是自制件；再要求这行有**真实的加工依据**——
        #     板件：长宽必须能解析（沿用几何口径，缺厚度只影响基材挑选）；
        #     非板件：声明材质 / 可解析尺寸 / 显式工序 三者有其一即可；
        #   三者全无的空壳行才跳过 —— 宁可不建行，也不编一条不存在的材料。
        # ★ 2026-10-28 幂等判据修正（实测二遍 14→24 重复加行）：旧判据
        #   `p.get("_mat_of") in _done` 用错字段 —— _mat_of 挂在**材料行**上，部件自身没有。
        #   正确判据：**本件名**是否已在 _done（_done = 输入里既有材料行的 _mat_of = 宿主件名）。
        #   · 解析层派生后 build_tree 再跑：输入含材料行 → _done 命中 → 跳过（幂等）。
        #   · 单独重跑（如补材料库后重派生，测试/人工）：输入不含材料行 → _done 空 → 重派生。
        # ★ 2026-10-30：按宿主**行键**判幂等（名字重名时按名字会误跳过其它宿主）
        _hk_p = _host_key_of(p)
        _nm_p = str(p.get("name") or p.get("part_no") or "").strip()
        # ★ 2026-11-02（用户口径「BOM 数据列都能改」）：宿主名下已有材料行 —— 包括前端
        #   把派生行改成人工行后落库的那条 —— 宿主同样只作结构占位，否则树里会按宿主
        #   自身的材质再算一遍，形成「材料行 + 宿主」重复计价。模板宿主由模板自己管，不动。
        if _hk_p and _hk_p in _done:
            if str(p.get("make_type") or "") != "外购" and not p.get("_from_template"):
                p["_selfmat_decomposed"] = True
            continue
        if (not _hk_p or _hk_p not in _done) and _nm_p and _name_cnt.get(_nm_p, 0) == 1 \
                and _nm_p in _done_names:
            if str(p.get("make_type") or "") != "外购" and not p.get("_from_template"):
                p["_selfmat_decomposed"] = True
            continue
        spec = str(p.get("spec") or "").strip()
        pqty = _norm(p.get("qty"), 1.0)
        # ★ 2026-11-20（用户实报：零数量板件仍派生「待补充物料」）：
        #   数量明写为 0/负数的行是「不用/未成立」的行，不管尺寸是否写得出来，
        #   都不再派生材料 —— 否则会生成一条 0 用量、却要人工补材质的假行。
        _raw_qty0 = p.get("qty")
        try:
            _q0_any = float(_raw_qty0) if _raw_qty0 not in (None, "") else None
        except (TypeError, ValueError):
            _q0_any = None
        if _q0_any is not None and _q0_any <= 0:
            continue
        # qty 先算：_dims 用它判定「spec 第三维是数量而非厚度」（446x390x3 + qty=3）
        L, W, T = _dims(spec, qty=p.get("qty"))
        # ★ 2026-11-09（与 biz_furnishing_usage._dims_of 同口径）：spec 未带厚度（T=0）时，
        #   回退查部件**显式**厚度字段（thickness_mm / thickness，CAD 几何量测 / 属性块直读
        #   已落库到行上），不重解 spec（_dims 已据 qty 消歧），避免同一块板「家居用量表按
        #   18mm 排板」却「BOM 派生材料报缺厚度缺口」的双口径矛盾。spec 已带厚度（2000x600x18）
        #   以 spec 为准，不覆盖。
        if T <= 0:
            _t_ex = _norm(p.get("thickness") or p.get("thickness_mm"))
            if _t_ex > 0:
                T = _t_ex
        _panel = _is_panel(p)                    # 名字/规格像板件（决定走不走板件几何口径）
        # ★ 2026-11-17（用户实报「材料图纸下方栏位有写，却全是待补充物料」）：
        #   biz_part_type 拆材质时把「拆不出真基材」的串（AZ08免漆 / 混油Z-105…）
        #   从 material 摘走、原文只留在 material_raw —— 派生材料只读 material 就
        #   一律变成「待补充物料」，而图上明明写了。
        #   口径：material 为空时回退 material_raw 当作**图纸声明材质**（照抄原文，
        #   不编、不猜），让材料行带上图上写的东西；能不能计价仍由物料库决定。
        _declared = str(p.get("material") or "").strip()
        if not _declared:
            _declared = str(p.get("material_raw") or "").strip()
        # 结构骨架给的是图面材料代号（M100/G9/K187…），不是已建档基材；
        # 有该标记时直接用代号建材料行，禁止按板厚回落到任意默认板材。
        _force_code = bool(p.get("_material_code_only"))
        # ★ 2026-11-17（回归修复）：饰面/油漆码不能当基材。
        #   上游（本函数开头 _is_surface_code 分支）会把「TS24-C-牛仔蓝（水性漆）」这类
        #   色号从 material 摘走、原文留在 material_raw；上面的 material_raw 回退
        #   又把它捞回来当「图纸声明材质」→ 库里有这个码（自动建档占位行 price=0）
        #   就算「命中」，于是 25mm 无板也不报缺口、基材直接显示成油漆色号。
        #   口径：饰面码已记进 extra_json.surface_treatment，这里不再当声明材质。
        if _declared and _is_surface_code(_declared):
            _declared = ""
        procs = p.get("processes") or p.get("procs") or []
        _proc_names = []
        for _it in procs:
            _nm = _it.get("name") if isinstance(_it, dict) else _it
            _nm = str(_nm or "").strip()
            if _nm:
                _proc_names.append(_nm)
        # ★ 2026-10-28 放宽到 L&&W（T 允许 0）：2 维板件（门扇/加固板）仍派生
        #   封边条+油漆，只有基材因缺厚度回落「待补充物料」。
        # ★ 2026-10-30b：非板件（顶线/沙发木架/门窗框/自制五金）不要求长宽 ——
        #   只要有声明材质、能解析尺寸、或挂了工序，就说明「这行是拿材料做出来的」。
        # ★ 2026-11-08 修正（用户口径「最后一层的自制部件都得派生出材料」）：
        #   只要是叶子节点（下面没有子件）的自制件，就必须派生材料行——
        #   不能因为「没写材质/没写工序」就不派生。材质未知先占位，标记待补。
        #   旧口径太严：纯轮廓图场景下，部件只有轮廓尺寸、没有材质标注，
        #   被四选一条件全部挡住，结果树上一个材料行都没有。
        # ★ 2026-11-19：父子判定改用统一口径（去空白/别名），旧版按字面全等比对——
        #   父字段多一个空格或写成图号，装配节点就会被当成叶子件自己再派生一条料。
        _has_child = bool(_nm_p and _children_of(_nm_p))
        # ★ 2026-11-28（用户实报「在部件下加子部件，它下面的材料都没了」）：
        #   旧口径「有子件 + 子树有自制叶子」就跳过派生，把**本身是自制板件**的行
        #   也当成装配根 —— 左侧板/顶板下面新挂一个子部件后，自己的基材/封边行
        #   被剥离且不再重派生，树上一片材料都不剩。
        #   结构装配的判据必须以**行自身身份**为准：category=部件/组件/总成、
        #   node_type=A、bom_level=assembly 或产品本体；板件/部件即便有了子件，
        #   仍然是「拿料加工」的那一级，材料必须照常派生。
        _cat_n = str(p.get("category") or "").strip()
        # 板件/部件是明确的「拿料加工」身份，优先级高于任何结构装配集合：
        # 树接口会把「有子件」的板件也标成 assembly，不能反过来拿它当跳过依据。
        _is_leaf_part_identity = _cat_n in ("板件", "部件")
        _is_asm_identity = (not _is_leaf_part_identity) and (
            _cat_n in ("部件", "组件", "装配", "总成", "套件")
            or str(p.get("node_type") or "").strip().upper() == "A"
            or str(p.get("bom_level") or "").strip().lower() == "assembly"
            or bool(p.get("_is_product_body"))
            or _is_product_body_name(p.get("name"))
            or (_nkey(p.get("name")) in _asm_keys_n)
            or (_nkey(p.get("part_no")) in _asm_keys_n)
        )
        # ★ 2026-11-19（用户实报，餐边柜）：装配节点**一律不派生材料** —— 只要它下面
        #   还有自制叶子件，料就在叶子件那级算过了。仅当整棵子树都没有自制叶子件
        #   （例如装配体全是外购/材料行）时才保留旧的四选一逻辑，避免那种树整棵 0 材料。
        if _has_child and _is_asm_identity and _nm_p and _has_selfmade_leaf_under(_nm_p):
            continue

        # ★ 2026-11-08（规则引擎）：先匹配派生材料规则，统一口径
        try:
            from business_logic.bom_rules import match_material_rules
            _rule_result = match_material_rules(p, is_leaf=not _has_child)
            p["_rule_material"] = _rule_result  # 存起来后面用
        except Exception:
            _rule_result = None

        _size_gap = ""                           # 缺长宽时的面积说明（不造假数字）
        if not _has_child:
            # 叶子节点（下面没有子件）：规则引擎说不派生（外购件）→ 跳过
            # ★ 2026-11-26（用户实报「还有板件没有派生材料」）：
            #   规则库里的「软包/背板」类规则会返回 should_generate=false，
            #   但行本身是自制板件（有长宽/厚度/声明材质）——它是拿板材加工出来的，
            #   不能因为命中了另一条材料规则就整行不派料。只对没有板材加工依据的
            #   叶子件继续跳过，保证软包衬板、背板这类板件都有基材行。
            if _rule_result and not _rule_result.get("should_generate", True):
                # 图纸已声明材质 = 这行确有“拿什么料加工”的依据；非板件（背衬/底座/
                # 门头等）不能因为规则未命中就整行不派料。
                # ★ 2026-12-01（用户实报「固定鐵片等部件没有派生材料」）：自制叶子件
                #   只要有显式加工工序（沖壓/组装等），就已经是「拿料加工」的证据；
                #   不能因为规则库没有金属件规则就跳过。外购件在前面的 _can_derive_here
                #   已经挡掉（拉帽、管塞等采购件不会走到这里）。
                _panel_basis = bool(
                    _declared
                    or _proc_names
                    or (L and W)
                    or T > 0
                    or (_panel and ((L and W) or T > 0 or _proc_names)))
                if not _panel_basis:
                    continue
            # ★ 2026-11-17（用户实报「自制件无法派生材料」）：
            #   旧版「板件长宽解析不出 → continue」在图面**只有件名+板厚、没有净长净宽**
            #   的图纸上把整棵树的基材都挡住了（亚振无锡实测：顶板/层板/底板 49 行自制件
            #   一条材料行都没有，界面全标「缺材质」）。
            #   用户长期口径：材料费 0 也要补；面积没算出来不造假数字。
            #   故改为**照旧派生占位基材行**，用量面积算不出就留空并在 remark 标
            #   「面积待拆单确认」，绝不因为缺尺寸让自制件变成 0 材料。
            if _panel and not (L and W):
                _size_gap = ("；缺净长/净宽（图面未标注）→ 面积待拆单确认，"
                             "未按旁边尺寸硬算")
                # ★ 2026-11-20（用户实报：零数量/零尺寸的背板仍派生「待补充物料」）：
                #   数量未知 + 长宽/厚度全空 + 无声明材质 + 无工序 = 这行还没有
                #   任何可加工依据，再派生占位材料就是凭空造行。跳过并留缺口备注；
                #   数量已明写 (>0) 的缺尺寸行仍按 2026-11-17 口径派生占位。
                _raw_qty = p.get("qty")
                try:
                    _q0 = float(_raw_qty) if _raw_qty not in (None, "") else None
                except (TypeError, ValueError):
                    _q0 = None
                if _q0 is None and T <= 0 and not _declared and not _proc_names:
                    continue
        elif _panel:
            if not (L and W):
                continue
        else:
            # 非叶子节点：保留旧的四选一条件（避免中间层乱补材料行）
            _pt = str(p.get("part_type") or "").strip()
            if not (_declared or _pt in ("角钢", "方管", "钢板", "钢缆", "铝型材", "钢管",
                                         "圆管", "矩形管", "底板", "型材", "板材")
                    or (L and W) or _proc_names):
                continue
        # ★ 2026-10-28 材料行挂在板件的**父装配**下（与板件平级、按 _mat_of/-M1 关联到
        #   具体板件）—— 这是当前树结构（group_parts_by_assembly 按 parent 分组）的最优
        #   口径：若挂到板件本身，树会把「板件叶子」与「材料装配节点」拆成两个重复节点
        #   （实测门套竖板出现两次）。几何仍聚合到父装配（父阶 _geom_parent）。
        # ★ 2026-10-30c（用户口径「派生材料没挂所属部件」）：归属 = 宿主自制件
        #   （加工出它的那级）。材料行 parent 指回**板件自身**（_mat_of 一直是板件名），
        #   树里呈「部件 → 门板 → 北美樱桃/封边条」。同名双节点由树构建解决：
        #   build_tree 按宿主行键把材料行直接挂到板件叶子下，不再为宿主名建装配节点。
        host_name = str(p.get("name") or p.get("part_no") or "").strip() or None
        parent = host_name
        # 外层装配：几何聚合仍聚合到装配节点（父阶 _geom_parent），不随归属改动漂移
        asm_parent = str(p.get("parent") or "").strip() or None
        # 该板件用材面积：异形件按真实轮廓（外轮廓），取不到才按包围盒 L×W
        area_m2, _area_src, _area_info = _usage_area(p, L, W, pqty)
        _area_note = ""
        if _area_src in ("profile", "explicit", "geom_contour") and _panel and L and W:
            _fill = _area_info.get("fill_ratio")
            _bx = (L * W / 1e6) * pqty
            if _fill is None and _bx > 0:
                _fill = area_m2 / _bx           # geom_contour 没带填充率 → 现算
            if _fill is not None and float(_fill) < 0.97 and _bx > 0:
                _area_note = ("；异形轮廓面积 %.4fm²（按外轮廓计料，包围盒 %.4fm²，省 %.0f%%）"
                              % (area_m2, _bx, max(0.0, (1.0 - area_m2 / _bx)) * 100))

        # —— 基材（板材本体）——
        # ★ 修复（2026-10-24）：材料行的 spec 必须取【板件原始图纸尺寸 L×W×T】，
        #   不能取材料库 spec_note（"★复合串=..." 无法解析出面积）→ usage_qty(area)
        #   解析不出 → mat=0。给真实尺寸后，material_cost_detail 按板件面积×单价正确计价。
        #   qty 取板件【件数】(pqty)，面积由 spec 推算，避免把面积当件数再乘一次。
        # ★ 2026-10-30 材质挂材料级（用户实报 WPDZ 整装单「材质没有添加到材料级」）：
        #   部件声明材质「北美樱桃」库里已有建档，旧逻辑却只按板厚挑板材 → 1~4mm 薄板
        #   库里没有 → 基材行全落「待补充物料(门板,3mm板)」，图纸声明材质在材料级彻底丢失。
        #   口径：**图纸声明材质优先**——声明键在材料库精确命中即用库行（库权威，单价/
        #   用量口径随库，缺价由缺口如实上报，绝不静默估价）；未命中再按板厚挑板材；
        #   两头都落空 → 2026-11-11 起补一条「待补充物料」占位行（见下），宿主缺口照记。
        # ★ 2026-12-03（用户实问「用材质派生还是固定」）：规则可以指定**基材行名**——
        #   留空 = 图纸声明材质（默认，行为与之前完全一致）；写 {material} = 同一个意思；
        #   写死文字 = 固定材料名。判定放在 bkey 选择链的最前面，后面不再重复判一次。
        _rn_tpl = str((p.get("_rule_material") or {}).get("name_tpl") or "").strip()
        _rule_name = _render_mat_tpl(_rn_tpl, p, L, W, T, _declared) if _rn_tpl else ""
        _drow = (mdb.rows or {}).get(_declared) if (mdb and _declared) else None
        _decl_hit = _drow is not None
        _match_rule = ""
        if _rule_name:
            bkey = _rule_name[:32]
            brow = ((mdb.rows or {}).get(bkey) or {}) if mdb else {}
            _match_rule = "rule:name" if brow else "rule:name:miss"
            _decl_hit = False
        elif _force_code and _declared:
            bkey, brow = _declared, {}
            _match_rule = "declared:code"
            _mat_placeholder = True
        elif _decl_hit:
            bkey, brow = _declared, _drow
            _match_rule = "text:exact"
        elif _panel and _declared:
            # ★ 2026-11-25 用户口径：图纸没声明材质时，不再按板厚/品名从物料库
            #   自动挑一个默认板材顶包——那会把「图纸没有的 18mm暖白」写进 BOM，
            #   用户在图面根本找不到。未声明材质统一落「待补充物料」，由前端
            #   物料库搜索下拉人工选择。只有图纸声明了材质、但库键未精确命中时，
            #   才用声明关键词+厚度做候选匹配。
            bkey, brow, _match_rule = _board_lib_key(
                mdb, T, prefer_warm=("暖白" if _painted_here(p) else None),
                prefer_multi=_painted_here(p), prefer_kw=_declared)
        else:
            # ★ 2026-10-30b：**非板件不许按板厚去套板材**。沙发木方 40×40 去套
            #   「40mm 板」纯属瞎猜；顶线的 1mm 也不是板材厚度。非板件只认图纸声明
            #   的材质，未命中就如实报缺口 —— 不拿相近板材顶包。
            bkey, brow = None, None
        # ★ 2026-11-11（用户口径，**推翻 2026-10-31「不需要写待补充物料()」**）：
        #   拿不到可用基材键时**仍要派生材料行** —— 自制叶子件不许出现「0 材料行」的静默空档。
        #   10-31 当年停派生是因为两个真实事故，这里逐条防住：
        #     ① MSSQL 2628：旧键「待补充物料(件名,18mm板)」远超 32 字，被自动补缺当真材料
        #        插物料主档 → 截断、整笔事务回滚。现固定用 4 字「待补充物料」兜底，
        #        且 biz_gap_detect._provision_skip_reason 以 startswith("待补充物料") 跳过入库。
        #     ② 同名同层假材料：占位行照旧带唯一 _host_key / node_key（下方统一编号），
        #        detach_derived_rows 认 _selfmat 可剥离重派生，不会同层重复追加。
        #   ★ 2026-11-13（用户口径：占位行红线已撤）：图纸**声明了材质**时，材料键/行名就用
        #     声明材质原文（"201# 0.6漆板"），不再留空 material → 界面显示的就是图纸材质，
        #     物料主档可据此建档，缺口自然从「缺物料」变成「缺单价」，不再出现「待补充物料」字样。
        #   缺口仍留在宿主行（_mat_gap 不 pop），材料费按 0 计。
        if not bkey:
            # ★ 2026-11-17（回归修复）：**中间层不补占位行** —— 有自制子件时，
            #   本层材料由子件带出（旧行为，test_selfmade_child_blocks_material_row_legacy
            #   守的就是这条）。2026-11-11「自制件不许 0 材料行」的口径明确只针对**叶子件**；
            #   扩到中间层会凭空多出一条「待补充物料」占位（立柱板1 有下料子件却自己报缺料），
            #   材料归属也就重复了。只有图上真写了材质时才允许中间层落占位行。
            if _has_child and not _declared and not _panel:
                continue
            if _declared:
                _miss = "缺基材（声明材质[%s]未入库）" % _declared
            elif _panel and T > 0:
                _miss = "缺基材（材料库无 %dmm 板材）" % int(round(T))
            elif _panel:
                _miss = "缺厚度/基材（规格里没有厚度）"
            else:
                _miss = "缺材质（图纸未声明，材料库也无）"
            p["_mat_gap"] = _miss
            _base_gaps.append("%s：%s" % (str(p.get("name") or p.get("part_no") or "部件"), _miss))
            bspec = spec                       # 保留图纸尺寸，占位行用量口径不丢
            uu, pu = ("m2", "m2") if _panel else ("", "")
            # ★ 2026-11-13（用户口径，占位行红线已撤）：图纸声明了材质就**直接用声明材质
            #   当材料键/行名**（"201# 0.6漆板"），不再用「待补充物料」这种空键 ——
            #   材料行显示的就是图纸上的材质，物料主档可按它建档，缺口如实变成「缺单价」。
            #   只有图纸**根本没写材质**时才退回短哨兵「待补充物料」（真无料可认）。
            #   ⚠ material_master.match_key 是 NVARCHAR(32)，超长会触发 MSSQL 2628 →
            #   落键前截到 32 字（原文仍完整留在 _declared_material 里可审计）。
            bkey = (_declared[:32] if _declared else "待补充物料")
            brow = {}
            _mat_placeholder = True
            _match_rule = "placeholder"
        else:
            # 规则指定了材料名但物料库没有 → 仍是占位行（报缺单价），不伪装成库命中
            _mat_placeholder = bool(_rule_name and not brow)
            bspec = spec
            uu = str(brow.get("usage_unit") or "m2").strip() or "m2"
            pu = str(brow.get("purchase_unit") or uu).strip()
        # ★ 2026-10-30（用户口径「用量也是材料的用量，我用北美樱桃板 0.1791 平方加工出
        #   3 个门板」）：**板件的耗材按面积计**。物料库里「北美樱桃」这类由图纸材质自动
        #   建档的占位行，单位常是「件」（件数恰好等于板件件数，看着像有数、其实不是耗材量）。
        #   → 宿主是板件（有 L×W）而库给的是计数单位时，用量/采购口径一律改 m²：
        #     用量 = 单件面积 × 件数 ×（1+损耗），由引擎按面积口径算，不再显示「3 件」。
        #   → 库给的是 m²/张/重量/长度时**不动**（库权威），只补计数口径这一种错配。
        # ★ 2026-10-30b：非板件里「从整板开出来」的（工序有开料/封边，如顶线条）同样按
        #   面积算；沙发木方/门窗型材这类不按面积买的（下料/焊接/组装），保持库单位不动，
        #   由计价端按库的 m/kg/件 口径算，算不出就如实报缺口。
        _plate_cut = _panel or any(("开料" in x or "封边" in x) for x in _proc_names)
        _unit_fix = ""
        if L and W and _plate_cut:
            # ★ 2026-11-02（用户实报 WPDZ 背板「派生材料没出来 / m² 不对」）：
            #   板件是按**面积**下料的 —— 物料库里「E0级雅灰 9mm背板」是自动建档的
            #   占位行（usage=kg、purchase=t、密度为空、规格缺厚度），若照库口径走
            #   重量：算不出体积/密度 → 派生行用量 0 kg、材料费恒 0，等于没派生。
            #   口径：板件只在「库口径=重量且厚度×密度齐全」时才保留重量单位；
            #   计数/形态（个/件/张）或 重量但缺厚度/密度 → 一律回落 m²。
            _ud = _unit_dim(uu)
            _mass_ok = False
            if _ud == "mass":
                try:
                    _mass_ok = (T > 0 and float((brow or {}).get("density") or 0) > 0)
                except (TypeError, ValueError):
                    _mass_ok = False
            if _ud in ("count", "form") or (_ud == "mass" and not _mass_ok):
                if _ud == "mass":
                    _why = ("物料库口径=%s（按重量）但缺%s → 下料按板面面积 m² 计"
                            % (uu or "空",
                               "厚度/密度" if not T else "密度"))
                else:
                    _why = "物料库口径=%s（按件）→ 下料按板面面积 m² 计" % (uu or "空")
                _unit_fix = "；" + _why
                uu = "m2"
                # 采购口径同样不能用占位行的「件/吨」：除非库里真有 m²→该形态单位
                # 的换算（如 1 张=2.97m²），否则与用量同口径记 m²。
                _pd = _unit_dim(pu)
                if _pd != "area":
                    _keep_pu = False
                    if bkey and _pd in ("count", "form"):
                        try:
                            from backend.bom_units import unit_db as _udb
                            _keep_pu = _udb().factor(bkey, "m2", pu) is not None
                        except Exception:                    # noqa: BLE001
                            _keep_pu = False
                    if not _keep_pu:
                        pu = "m2"
        _sides = _edge_sides(p, CONFIG)
        ef = float(sum(_sides))                     # 兼容：见光边条数（0~4）
        # ★ 单件见光边总长(m)：异形件按真实轮廓周长×见光占比，矩形按 L/W 逐条求和。
        #   与 biz_furnishing_usage 共用 common.spec_geom.edge_len_for_part 同一实现，
        #   确保 BOM 封边条材料行用量 与 家居用量表封边净长 数字一致。
        _el_m = _edge_len_for_part(p, L, W, _sides)
        _hole_note = []                             # 孔位说明（写进基材行 remark）
        # 工序 times 按几何修准确：封边=见光边长(m)、开料/钻孔/表面处理=1
        # ★ 2026-10-30b：非板件只改能按几何算准的（封边长度 / 开料件数），
        #   钻孔那套「系统孔」规则是板件专用 —— 沙发打孔 8 次、支架钻 4 孔这种
        #   图纸显式给的次数照原样保留，不能被拍成 1 次。
        new_procs = []
        for it in procs:
            nm = it.get("name") if isinstance(it, dict) else it
            tm = it.get("times", 1) if isinstance(it, dict) else 1
            nm = str(nm or "").strip()
            if not nm:
                continue
            if "封边" in nm:
                if ef <= 0:                  # 背板/踢脚等不封边 → 不挂封边工序
                    if _panel:
                        continue
                    # 非板件：图纸给了封边工序但边数算不出 → 保留原次数，不丢工序
                else:
                    tm = round(_el_m * pqty, 3)
            elif ("钻孔" in nm or "排钻" in nm or "打孔" in nm) and _panel:
                # ★ 2026-10-30：钻孔工时不再恒 1 次/件。侧板 2400mm 上 146 个系统孔、
                #   门板 4 个杯孔——原来都记 1 次，工时严重低估。孔数由工艺规则
                #   (backend/biz_rule_store.hole_rules) 按件类型 + 尺寸算出，前端可调。
                _ht = _hole_times(p, L, W, T)
                tm = _ht if _ht > 0 else 1
                _hc = _hole_count(p, L, W, T)
                if _hc.get("total"):
                    _hole_note.append("%s:%d孔" % (nm, _hc["total"]))
            elif "开料" in nm or "表面" in nm:
                tm = int(round(pqty)) or 1
            new_procs.append({"name": nm, "times": tm})
        # 声明材质备注：命中库行时必须说清「这行有没有价」——
        #   占位行（自动建档、price=0）材料费只能记 0，要让人一眼知道该去补单价。
        if _rule_name:
            _decl_note = "；材料行名取自规则[%s]%s" % (
                _rule_name, "" if brow else "（物料库未匹配→待补单价）")
        elif _decl_hit:
            _decl_note = "；基材键取自图纸声明材质[%s]（库命中）" % _declared
            try:
                if float(brow.get("price") or 0) <= 0:
                    _decl_note += "；该材质在物料库无单价（自动建档占位行）→ 材料费按 0 计，请到基础数据补单价"
            except (TypeError, ValueError):
                pass
        elif _declared:
            _decl_note = "；图纸声明材质[%s]（材料库未命中→待补，请按声明补录）" % _declared
        else:
            _decl_note = ""
        base_row = {
            "part_no": bkey,
            # ★ 2026-11-25：名称给物料库中文名（库键留给 material/计价，ERP 品号进
            #   erp_material_code）——见 _lib_show_name 的字段口径。
            "name": _lib_show_name(mdb, bkey, bkey),
            "spec": bspec,
            "material": bkey,
            "qty": pqty,
            "unit": uu,
            "usage_unit": uu,
            "purchase_unit": pu,
            # ★ 2026-11-24：宿主件数单独留 `_host_qty`。qty 在 BOM 页会被归成
            #   材料耗量（qty=usage），不能再作为「单件×件数」的乘数；这里保留
            #   件数，门板左右合并为 qty=2 后基材面积才能自动汇总成两扇。
            "_host_qty": pqty,
            "make_type": "外购",
            "category": "材料",
            "parent": parent,
            "source": parent,
            "processes": [x["name"] for x in new_procs],
            "procs": new_procs,
            "features": [],
            "remark": "分析材料·%s（%s %s×%d）%s%s%s%s%s" % (
                "基材" if _panel else "用料", "板件" if _panel else "自制件",
                spec, int(pqty), _decl_note, _unit_fix,
                ("；" + "；".join(_hole_note)) if _hole_note else "",
                _area_note, _size_gap),
            "edge": "",
            "texture": "",
            "_selfmat": True,
            "_mat_of": str(p.get("name") or p.get("part_no") or ""),
            # 宿主**行键**（图号可重复、name 常重名）→ 材料行 node_key 的编号基准
            "_host_key": str(p.get("node_key") or p.get("part_no") or p.get("name") or ""),
            # ★ 2026-12-04（BTT1174 实报「立管派生的 RP圓管 用量空白」）：管/棒/型材按
            #   下料长度领料，派生材料行必须把宿主的 cut_length 带下来 —— 否则
            #   compute_part_usage 的 length 口径取不到长度，用量只能留空。
            "cut_length": p.get("cut_length"),
            "cut_length_raw": p.get("cut_length_raw"),
            # ★ 2026-11-17：来源标记 —— 图面标注直读行的件数是全图聚合的权威数字，
            #   合并同材质材料行时用它定件数，逐帧 VLM 的同名行只作补充（不双计）。
            "_from_board_label": (str(p.get("_src") or "") == "board_label"),
            "_spec_src": ("材料库:%s" % bkey) if bkey else "",
            # ★ 2026-11-25 匹配规则留痕（text:exact / board:thk / board:any / placeholder）：
            #   界面与审计能看出「这条基材是按哪条规则认的」，不靠尺寸猜对
            "_match_rule": _match_rule,
            # ★ 2026-11-25：基材/封边/油漆行显式分型。幂等判据必须只认基材，
            #   「宿主名下已有封边条」不能代表基材也派生过（用户实报问题）。
            "_mat_kind": "base",
        }
        # ★ 2026-11-03（结构图方管）：宿主显式声明过「material 就是物料档计价键」时
        #   把这个声明带到材料行上 —— 落库摊平（engine_bom._part_row）认它，不会把
        #   这类键当构件类型摘走。理由见 pdf_bom_structure._attach_lengths。
        #   只对**宿主带标记且键与声明一致**的行生效，其他图纸行为逐字不变。
        _mlk = str(p.get("_mat_lib_key") or "").strip()
        if _mlk and bkey == _mlk:
            base_row["_mat_lib_key"] = bkey

        # ★ 2026-11-13（用户口径：占位行红线已撤，改为「声明材质直接带下去」）：
        #   库里有价才叫命中；只是**没建档/没单价**时，材料行的 material/行名照样用
        #   图纸声明材质（201# 0.6漆板），让界面看到的就是图纸上的材质。
        #   · material 只在「图纸没写材质」时才为空（那时才用 4 字短哨兵「待补充物料」）；
        #   · _mat_placeholder 保留为「未建档/待补单价」标记（不承载工序、_spec_src 留空，
        #     不伪装成库命中）；
        #   · 图纸声明原文另存 _declared_material，便于审计。
        if _mat_placeholder:
            base_row["_mat_placeholder"] = True
            base_row["_declared_material"] = _declared
            if not _declared:
                base_row["material"] = ""     # 图纸没写材质 → material 留空，不拿哨兵污染主档
            base_row["_spec_src"] = ""
            base_row["processes"] = []
            base_row["procs"] = []
            base_row["remark"] += "；图纸声明材质[%s]" % (_declared or "未声明")

        # 工序完全以部件显式声明为准（不臆造、不自动补标准工序）：
        #   new_procs 已由显式工序构建，规则只提供材料类型/规则ID等信息标记。
        _rule = p.get("_rule_material") or {}
        # 规则引擎的材料类型带到行上
        if _rule.get("material_type"):
            base_row["material_type"] = _rule["material_type"]
        if _rule.get("rule_id"):
            base_row["_rule_id"] = _rule["rule_id"]
        # 材料明细行上配的「部件标识 / ERP编号 / 用量计算」（基材行那一条）
        _apply_mat_row_rule(base_row, _rule.get("base_row"))
        # ★ 2026-10-30（异形件）：材料行带上**单件真实面积**与轮廓点集。
        #   计价端 usage_qty(area) 优先取它（×件数×损耗），不再拿 spec 的 L×W 反推；
        #   取不到时行为与改造前一致（按 spec 板面两维）。
        if _area_src in ("profile", "explicit", "geom_contour"):
            if pqty:
                base_row["outline_area_m2"] = round(area_m2 / pqty, 6)
            if isinstance(p.get("profile"), dict) and p["profile"].get("points"):
                base_row["profile"] = p["profile"]
            if p.get("shape_kind"):
                base_row["shape_kind"] = str(p["shape_kind"])
            elif _area_info.get("shape_kind"):
                base_row["shape_kind"] = str(_area_info["shape_kind"])
        # ★ 2026-11-11：真基材行正常移挂工序 / 消解缺口；**占位行只产行、不动宿主** ——
        #   它没有真实材质和单价，不能假装「已拆料」而把 _mat_gap 清掉、把工序搬走。
        #   宿主保持「缺料待补」原状，由缺口检测如实上报；补录材质后重派生才走真基材分支。
        if bkey:
            new_rows.append(base_row)
            _base_row_ids.add(id(base_row))
            created += 1
            if _mat_placeholder:
                # 唯一 node_key / _host_key 仍由下方统一编号，保证幂等 + 同名不堆行。
                placeholders += 1
            else:
                # 板件已拆为材料行 → 本行仅作结构占位（树中仍可见板件名/尺寸），
                # 成本与缺口由基材/封边/油漆材料行承担，避免【重复计价 + 重复报缺物料】。
                # ★ 2026-11-02：上一次解析留下的「声明材质未入库」缺口已由本行消解，
                #   不清掉会一直被缺口检测当陈年旧账报出来。
                p.pop("_mat_gap", None)
                p["_selfmat_decomposed"] = True
                if not p.get("material"):
                    p["material"] = bkey
                # 工序移挂：清部件端工序，避免重复计价
                if procs:
                    p["processes"] = []
                    p["procs"] = []
                    moved += 1

        # —— 附加材料行（规则里配的 rows，1 条规则可产多行）——
        # ★ 2026-12-03（用户实问「有可能是多条数据」）：一个自制件可能有多种用料
        #   （面料 + 海绵 + 木架）。这里只在规则**显式写了 rows** 时才多产行，
        #   存量 70 条规则没配 → 一行都不多，行为零变化。
        #   用量基准与基材完全一致（qty=件数、spec 决定面积、面积换算交给物料库单位表），
        #   不在这个函数里另外造一套「面积×密度」的算术。
        if bkey:
            for _er in ((p.get("_rule_material") or {}).get("rows") or []):
                _er_name = (_render_mat_tpl(_er.get("name"), p, L, W, T, _declared)
                            or str(_er.get("name") or "").strip())
                if not _er_name:
                    continue
                _er_spec = (_render_mat_tpl(_er.get("spec"), p, L, W, T, _declared)
                            or spec)
                _er_unit = str(_er.get("unit") or "").strip() or uu
                _er_key = _er_name[:32]
                _er_row = dict(base_row)
                _er_row.pop("_mat_placeholder", None)
                _er_row.pop("_declared_material", None)
                _er_row.pop("_spec_src", None)
                _er_row.update({
                    "part_no": _er_key,
                    "name": _er_name,
                    "material": _er_key,
                    "spec": _er_spec,
                    "unit": _er_unit,
                    "usage_unit": _er_unit,
                    "purchase_unit": _er_unit,
                    "processes": [],
                    "procs": [],
                    "_mat_kind": "extra",
                    "remark": "分析材料·附加（%s %s×%d）" % (
                        _er_spec, "板件" if _panel else "自制件", int(pqty)),
                })
                _apply_mat_row_rule(_er_row, _er)
                new_rows.append(_er_row)
                created += 1

        # —— 封边条（仅见光板件）——
        # ★ 2026-11-17：图面缺净长/净宽时不派生封边条 —— 见光边长为 0 却仍落一条
        #   「用量 0.00m」的封边材料行，等于在 BOM 里塞一条 0 用量假料
        #   （用户红线：面积/尺寸没算出来不造假数字）。补到尺寸后自动重新派生。
        # ★ 2026-11-25 用户实报「其他板件有材质+封边条，底板也应该一样」：
        #   旧逻辑还要求 procs 里显式出现「封边」，底板/层板等只要工序漏写封边，
        #   整条封边料就消失；但见光边规则已经明确给出边数（ef>0），板件几何成立
        #   （T≥12）时就应按几何派生，不能再依赖工序文本。非板件仍保留「显式封边
        #   工序」作为证据；背板 edge_sides=(0,0,0,0) 仍不会产封边条。
        _edge_proc = any("封边" in (x.get("name") if isinstance(x, dict) else str(x))
                         for x in procs)
        _edge_by_panel = bool(_panel and T >= 12 and ef > 0)
        _edge_len_try = round(_el_m * pqty, 3) if ef > 0 else 0.0
        if _edge_len_try > 0 and (_edge_proc or _edge_by_panel):
            ek = _edge_lib_key(mdb, T)
            edge_len = _edge_len_try
            ename = ek or "封边条"
            # ★ 2026-11-25：封边条库键是 ERP 品号（1.05.01.0770）→ 名称列取库里
            #   「封边条」，品号留在 material/erp_material_code（见 _lib_show_name）。
            ename_disp = _lib_show_name(mdb, ek, "封边条")
            new_rows.append({
                "part_no": ename,
                "name": ename_disp,
                "spec": spec,
                "material": ename,
                "qty": edge_len,
                "unit": "m",
                "usage_unit": "m",
                "purchase_unit": "m",
                # 件数留在 _host_qty（qty 稍后会被归成用量，不再当乘数）
                "_host_qty": pqty,
                # 封边条用量=见光边总长(m)，已由几何算出 → 锁定用量（usage_unit==purchase_unit=m，
                # material_cost_detail 直接采信，不再从 spec 反推长度）
                "usage_locked": True,
                "usage": edge_len,
                "make_type": "外购",
                "category": "材料",
                "parent": parent,
                "source": parent,
                "processes": [],
                "procs": [],
                "features": [],
                "remark": "分析材料·封边（%s，边%s×%d件=%.2fm，库键=%s）"
                          % (spec, "".join(str(v) for v in _sides), int(pqty),
                             edge_len, ename),
                "edge": "",
                "texture": "",
                "_selfmat": True,
                "_mat_kind": "edge",
                "_mat_of": str(p.get("name") or p.get("part_no") or ""),
                "_host_key": str(p.get("node_key") or p.get("part_no") or p.get("name") or ""),
            })
            edge += 1

        # —— 油漆/混油（混油柜/漆面）——
        # ★ 2026-10-30b：有长宽才派生油漆（喷漆面积要按板面算）；连尺寸都解析不出
        #   的自制件不凭空造一条「水性漆×1」，避免又一条假缺口。
        if _painted_here(p) and L and W:
            pk = _paint_lib_key(mdb, pn)
            new_rows.append({
                "part_no": (pk or "水性漆"),
                "name": _lib_show_name(mdb, pk, "水性漆"),
                "spec": spec,
                "material": pk or "水性漆",
                "qty": pqty,
                "unit": "m2",
                "usage_unit": "m2",
                "purchase_unit": "m2",
                "make_type": "外购",
                "category": "材料",
                "parent": parent,
                "source": parent,
                "processes": [],
                "procs": [],
                "features": [],
                "remark": "分析材料·油漆（混油柜 %s×%d）" % (spec, int(pqty)),
                "edge": "",
                "texture": "",
                "_selfmat": True,
                "_mat_kind": "paint",
                "_mat_of": str(p.get("name") or p.get("part_no") or ""),
                "_host_key": str(p.get("node_key") or p.get("part_no") or p.get("name") or ""),
            })
            paint += 1

        # —— 父阶几何聚合（d）——
        # ★ 2026-10-30b：只有解析得出长宽的行才参与几何聚合（非板件常无量纲）
        # ★ 2026-10-30c：聚合目标 = 外层装配 asm_parent（与材料行归属解耦）
        if asm_parent and L and W:
            g = parent_geom.setdefault(asm_parent, {"area_m2": 0.0, "volume_mm3": 0.0, "n": 0})
            g["area_m2"] += area_m2
            # 体积也走同一面积口径（异形件用真实轮廓面积×厚，重量不再虚高）
            g["volume_mm3"] += (area_m2 * 1e6) * T
            g["n"] += 1

    # —— 部件级段：自制部件带显式工序 → 材质材料行（2026-10-30 吸收
    #   attach_selfmade_material_layer，bom_tree/parse_persist 不再单独调它）——
    try:
        _asm_rows, _asm_moved = _derive_asm_material_rows(parts, asms, CONFIG, mdb)
        if _asm_rows:
            new_rows.extend(_asm_rows)
            moved += _asm_moved
    except Exception:                                        # noqa: BLE001
        pass

    if new_rows:
        # ★ 2026-11-20（用户口径「同块板下面不能重复派生材料」）：
        #   材质归组（attach）已经给宿主建过材料行时，派生通道不能再建一条同宿主同材质；
        #   色号/饰面行也不在这里新建 —— 它已并进宿主 texture。
        _existing_mat = {}
        for _x in parts:
            if not isinstance(_x, dict):
                continue
            if not (str(_x.get("category") or "") == "材料" or _x.get("_mat_of")):
                continue
            _hk = str(_x.get("_host_key") or _x.get("_mat_of") or _x.get("parent") or "").strip()
            _nm = re.sub(r"\s+", "", str(_x.get("material") or _x.get("name") or "")).rstrip(")")
            if _hk and _nm:
                _existing_mat[(_hk, _nm)] = _x
        _drop_rows = []
        for _r in new_rows:
            _hk = str(_r.get("_host_key") or _r.get("_mat_of") or _r.get("parent") or "").strip()
            _nm = re.sub(r"\s+", "", str(_r.get("material") or _r.get("name") or "")).rstrip(")")
            if _hk and _nm and (_hk, _nm) in _existing_mat:
                _drop_rows.append(_r)
            # ★ 2026-11-21 复核修复（口径来源：全量 pytest tests/test_dup_and_derive_ownership.py
            #   两条真回归 + 图面真材质词）：旧词表把「实木多层贴面 / 桃花芯贴面 /
            #   三胺双贴面」这类**贴面基材**当饰面色号删掉 → 自制板件的基材材料行凭空
            #   消失、材料费记 0（实测 800×550×18 门板只剩封边条 + 水性漆）。收紧四条：
            #   ① 只作用于基材行（_base_row_ids），封边条/油漆行不参与；
            #   ② 物料库命中行（_spec_src=材料库:xxx）有档案有单价 → 必须留；
            #   ③ 含 _BOARD_GUARD 板材基材词的名字按真材质保留（与 _is_surface_code 同口径）；
            #   ④ 词表去掉「贴面」（家具图纸里它是基材工艺，不是色号）。
            elif (_nm and id(_r) in _base_row_ids
                  and not str(_r.get("_spec_src") or "").startswith("材料库:")
                  # ★ 2026-12-04（BTT1174 实报「中扁鐵/扁鐵 没派生材料」）：规则写明料号的
                  #   基材行不参与饰面删行 —— 「扁鐵 17*2.0*3000MM(冷軋圓邊烤漆用)」名字里
                  #   带「烤漆」，3 条真料被当成色号丢掉（派生 34 条里少了这 3 条）。
                  #   规则命中行的名字是真料名，不是色号推断出来的饰面。
                  and not str(_r.get("_match_rule") or "").startswith("rule:")
                  and not any(_g in _nm for _g in _BOARD_GUARD)
                  and re.search(r"(色$|色号|木纹|饰面|油漆|喷塑|烤漆|电镀|拉丝|哑光|亚光|亮光)", _nm)):
                _drop_rows.append(_r)
        if _drop_rows:
            _ids = {id(x) for x in _drop_rows}
            new_rows = [x for x in new_rows if id(x) not in _ids]
            _dmsg = ("[派生材料] 跳过 %d 条重复/饰面行（宿主已有同材质或色号已并入 texture）"
                     % len(_drop_rows))
            # ★ 2026-11-21 复核修复：本函数的 log 口径是**可调用**（biz_pdf_pipeline:1057 传
            #   _llog.append，bom_tree:721 传 None），旧写法 log.append(...) 在 PDF 链路抛
            #   AttributeError → derive_analysis_materials_safe 兜底返回原 parts，而此时 parts
            #   已被就地清工序、置 _selfmat_decomposed → 整图派生材料行全丢 + 宿主被误标
            #   「已拆料」（实测：混油柜门板 3 条材料行归零，日志只剩一句派生失败）。
            if callable(log):
                try:
                    log(_dmsg)
                except Exception:                                # noqa: BLE001  silent-by-design: 日志输出失败不影响派生结果
                    pass
            elif isinstance(log, list):
                log.append(_dmsg)
            else:
                print(_dmsg)
        # ★ 2026-11-19（用户口径「之后产生的数据都得标记好从那里输出的日志」）：
        #   每条派生材料行都带产出溯源（通道=材料派生 / 模块 / 函数 / 规则ID），
        #   内存 _origin + extra_json.origin 双写，落库后前端与审计都能查。
        try:
            from business_logic import biz_row_origin as _RO
            for _nr in new_rows:
                _RO.tag(_nr, "derived",
                        "business_logic.biz_analysis_materials",
                        "derive_analysis_materials",
                        rule=str(_nr.get("_rule_id") or _nr.get("_spec_src") or ""),
                        detail=str(_nr.get("name") or ""))
        except Exception:                            # noqa: BLE001  silent-by-design: 行溯源打标失败不改变派生结果，只是少一条来源标记
            pass
        # ★ 2026-11-17（用户实报「解析多了个亚振无锡项目图纸的产品」）：
        #   派生材料行只写了 parent（宿主中文名），**没继承宿主的 product_prefix** ——
        #   多产品图纸（01A/01B/01C 立面）落库后这些材料行 prefix 全空，界面按
        #   product_prefix 分组时它们自成一撮、被用文件名命名成「<文件名>」这个
        #   不对应任何图框的产品（实测亚振无锡：38 行=装配结构 23 / 明细行 38 的伪总装图）。
        #   口径：材料行属于宿主所在产品 —— prefix / 产品名 / 图号一律跟随宿主，
        #   绝不新造产品。宿主认不出（全图材料说明类）时留空，由读取层就近归组。
        _prod_of_host = {}
        for _h0 in list(parts) + list(asms or []):
            _pf0 = str(_h0.get("product_prefix") or _h0.get("product") or "").strip()
            _pn0 = str(_h0.get("product_name") or "").strip()
            _dn0 = str(_h0.get("drawing_no") or "").strip()
            if not (_pf0 or _pn0 or _dn0):
                continue
            for _k0 in (_host_key_of(_h0),
                        str(_h0.get("node_key") or "").strip(),
                        str(_h0.get("part_no") or "").strip(),
                        str(_h0.get("name") or "").strip()):
                if _k0:
                    _prod_of_host.setdefault(_k0, (_pf0, _pn0, _dn0))

        # ★ 2026-10-30：派生材料行也要有**唯一行键**。多块门板各派生一条「北美樱桃」，
        #   旧代码没有 node_key → 六行同号，界面上按行键取金额/缺口会互相覆盖
        #   （只看得到最后一行）。这里按「宿主行键-M序号」补内部行键：图号（part_no）
        #   仍是材质名不变（2026-10-29 口径：图号可重复），唯一性只落在 node_key 上。
        _used_keys = {str(x.get("node_key") or x.get("part_no") or "").strip() for x in parts}
        _seq = {}
        for _r in new_rows:
            _h = str(_r.get("_mat_of") or "")
            _hk = str(_r.get("_host_key") or "").strip() or _h or "MAT"
            # 产品归属跟随宿主（只补空值，不覆盖调用方已写的值）
            _pf0, _pn0, _dn0 = _prod_of_host.get(_hk, ("", "", ""))
            if not str(_r.get("product_prefix") or "").strip():
                _r["product_prefix"] = _pf0
            if not str(_r.get("product_name") or "").strip():
                _r["product_name"] = _pn0
            if not str(_r.get("drawing_no") or "").strip():
                _r["drawing_no"] = _dn0
            _n = _seq.get(_hk, 0) + 1
            _key = "%s-M%d" % (_hk, _n)
            while _key in _used_keys:            # 宿主键本身可能已被占用（老数据/重派生）
                _n += 1
                _key = "%s-M%d" % (_hk, _n)
            _seq[_hk] = _n
            _r["node_key"] = _key
            _used_keys.add(_key)

        # ★ 2026-10-30（用户口径「没有派生出材料」）：材料行**紧跟宿主部件行**，
        #   而不是全部堆在部件列表末尾。树是按 parts 顺序分组的，堆末尾时材料行
        #   会跑到别的板件后面几十行，看着就像「没派生」。放回宿主下一行，
        #   界面上就是「门板 → 它的北美樱桃/封边条」，一眼可见。
        # ★ 2026-10-30b（用户口径「材料要符合加工成上级」）：这里必须按**宿主行键**
        #   排队，不能按名字 —— 五块门板都叫「亚特兰特门板」，按名字会把 5 块门板的
        #   10 条材料行全塞到第一块门板下面，另外四块看着一个材料都没有。
        _by_host = {}
        for r in new_rows:
            # 材料行的 node_key 已补成「宿主键-M1」，不能再拿它当宿主键 —— 用建行时记的 _host_key
            _by_host.setdefault(str(r.get("_host_key") or "").strip()
                                or str(r.get("_mat_of") or ""), []).append(r)
        _ordered = []
        for one in parts:
            _ordered.append(one)
            for r in _by_host.pop(_host_key_of(one), []):
                _ordered.append(r)
        for _rest in _by_host.values():
            _ordered.extend(_rest)          # 宿主已不在列表（异常数据）→ 原样追加，不丢行
        parts = _ordered

    # 父阶几何挂回装配节点（d）：供 build_tree / 前端展示父阶用材
    by_name = {}
    for a in asms:
        n = str(a.get("name") or "").strip()
        if n:
            by_name[n] = a
    for p in parts:
        par = str(p.get("parent") or "").strip()
        if par and par not in by_name and par not in by_name:
            by_name[par] = {"name": par, "qty": aq.get(par, 1.0), "parent": ""}

    for name, g in parent_geom.items():
        node = by_name.get(name)
        if node is None:
            # ★ 2026-11-09 修复：以前这里会凭空创建一个新的根装配节点，
            #   导致 BOM 确认页多出一个"未命名产品"。
            #   正确做法：parent 名字不在现有 asms 里说明层级本身就有问题，
            #   不应该凭空造一个根产品出来，只记日志跳过即可。
            continue
        node["_geom_parent"] = {
            "area_m2": round(g["area_m2"], 4),
            "volume_mm3": round(g["volume_mm3"], 1),
            "panels": g["n"],
        }

    # ★ 2026-11-26：图片 BOM 的 AI 估算尺寸要随材料行一起继承宿主标记，
    #   否则 build_tree/落库后重新派生的材料行会丢掉 _ai_image_bom，净尺寸又变 0。
    _ai_hosts = {}
    for p in parts:
        if not isinstance(p, dict) or not p.get("_ai_image_bom"):
            continue
        for k in (p.get("part_no"), p.get("name"), p.get("node_key")):
            if str(k or "").strip():
                _ai_hosts[str(k).strip()] = p.get("ai_dims")
    for p in parts:
        if not isinstance(p, dict):
            continue
        if str(p.get("category") or "") != "材料" and not p.get("_mat_of"):
            continue
        if p.get("_ai_image_bom"):
            continue
        for k in (p.get("_mat_of"), p.get("parent"), p.get("_host_key")):
            k = str(k or "").strip()
            if k and k in _ai_hosts:
                p["_ai_image_bom"] = True
                p["ai_dims"] = _guess_thickness(p.get("name"), p.get("spec"),
                                                _ai_hosts[k])
                break

    if created or paint or edge or _base_gaps:
        msg = ("[分析材料] 派生 %d 条基材（其中待补充物料占位 %d 条）/ %d 条封边条 / "
               "%d 条油漆材料行；工序移挂基材 %d 处；父阶几何聚合 %d 个装配"
               % (created, placeholders, edge, paint, moved, len(parent_geom)))
        if _base_gaps:
            msg += "；%d 个自制件缺基材（已补占位行 + 宿主记缺口）：%s" % (
                len(_base_gaps), "、".join(_base_gaps[:6])
                + ("…" if len(_base_gaps) > 6 else ""))
        if callable(log):
            try:
                log(msg)
            except Exception:                  # noqa: BLE001  # silent-by-design: 日志回调异常不影响材料派生结果
                pass
        else:
            print(msg)

    # ★ 2026-11-19：行级溯源汇总（哪一路产出了多少行），解析日志里一眼可见
    try:
        from business_logic import biz_row_origin as _RO
        _src_line = _RO.summary_line(parts)
        if _src_line:
            if callable(log):
                try:
                    log("[行溯源] " + _src_line)
                except Exception:              # noqa: BLE001  silent-by-design: 日志回调异常不能影响派生
                    pass
            else:
                print("[行溯源] " + _src_line)
    except Exception:                          # noqa: BLE001  silent-by-design: 溯源汇总失败只少一行日志
        pass

    # ★ 2026-11-04（用户口径：派生行也是入库的）：统一把旧派生行业务字段快照
    # 继承到新派生行上。key = _host_key + "|" + material（和 detach_derived_rows 里取的同口径）。
    if _legacy_snap:
        _restored_rows = 0
        for _p in parts:
            if not _p.get("_selfmat"):
                continue
            _hk = str(_p.get("_host_key") or "").strip()
            _pfx = str(_p.get("parent") or "").strip()
            _mat = str(_p.get("material") or "").strip()
            if not _mat:
                _mat = str(_p.get("name") or _p.get("part_no") or "").strip()
            _key = (_hk + "|" + _mat) if _hk else ((_pfx + "|" + _mat) if _pfx else "")
            _snap = _legacy_snap.get(_key)
            if not _snap:
                continue
            for _bf, _bv in _snap.items():
                if _bv not in (None, "") and not _p.get(_bf):
                    _p[_bf] = _bv
                    _restored_rows += 1
        if _restored_rows and callable(log):
            try:
                log("[分析材料] 旧派生行业务字段继承 %d 条（sort_code/erp_material_code 等）"
                    % _restored_rows)
            except Exception:                  # noqa: BLE001  # silent-by-design: 旧派生字段继承日志失败不影响已继承结果
                pass

    # ★ 2026-11-20（P0）：材料行继承宿主配置/版本/来源/PMI/证据链；bom_level 固定 material。
    #   只补空键，不覆盖材料行已有字段。宿主查找顺序：node_key → part_no → name。
    _p0_hosts = {}
    for _h in list(parts or []) + list(asms or []):
        if _h.get("_selfmat") or str(_h.get("category") or "") == "材料":
            continue
        for _k in (_h.get("node_key"), _h.get("part_no"), _h.get("name")):
            _s = str(_k or "").strip()
            if _s:
                _p0_hosts.setdefault(_s, _h)
    for _m in parts or []:
        if not _m.get("_selfmat"):
            continue
        _host = None
        for _k in (_m.get("_host_key"), _m.get("_mat_of"), _m.get("parent")):
            _s = str(_k or "").strip()
            if _s and _s in _p0_hosts:
                _host = _p0_hosts[_s]
                break
        if _host:
            for _f in ("config_id", "config_label", "option_set", "variant_attrs",
                       "revision", "bom_source", "pmi_ref", "provenance"):
                if _host.get(_f) not in (None, "", [], {}) and _m.get(_f) in (None, "", [], {}):
                    _m[_f] = _host[_f]
        _m["bom_level"] = "material"

    # ★ 2026-12-03 晚（实测：库里有 7 条材料行带分类，一建树重派生就全空）：
    #   材料行是**本函数**造出来的，而 assign_erp_types 在派生之前就跑完了 ——
    #   新行没人给 sort_code，BOM 树上 33 条料行分类全是空。这里补一次，
    #   仍然只走分类唯一入口 biz_type_rules.category_hit（内部 = _RuleEngine.type_matcher，
    #   材料规则已并入，不查库、不另造第二套判定）。只补空值，人工改过的不动。
    try:
        from business_logic import biz_type_rules as _btr
        for _m in parts or []:
            if str(_m.get("category") or "") != "材料":
                continue
            if str(_m.get("sort_code") or "").strip():
                continue
            _hit = _btr.category_hit(_m, 2)
            if _hit and str(_hit.get("category_code") or "").strip():
                _m["sort_code"] = str(_hit["category_code"]).strip()
                if _hit.get("category_name"):
                    _m["sort_name"] = str(_hit["category_name"]).strip()
                _m["sort_source"] = "ERP规则·材料规则"
    except Exception as _sce:                                    # noqa: BLE001
        print("[分析材料] 材料行补分类跳过（%s: %s）" % (type(_sce).__name__, _sce))

    return parts, asms


def derive_analysis_materials_safe(parts, assemblies=None, cfg=None, product_name="", mdb=None, log=None):
    """非阻塞包装：任何异常都不拖垮主链路，返回原 parts/assemblies。"""
    try:
        return derive_analysis_materials(parts, assemblies, cfg, product_name, mdb, log)
    except Exception as e:                       # noqa: BLE001
        if callable(log):
            try:
                log("[分析材料] 派生失败（%s: %s）→ 跳过" % (type(e).__name__, str(e)[:120]))
            except Exception:                      # noqa: BLE001
                pass
        return parts, (assemblies or [])
