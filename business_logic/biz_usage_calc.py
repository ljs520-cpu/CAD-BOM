# -*- coding: utf-8 -*-
"""biz_usage_calc —— 用量与损耗（⑦ 业务逻辑区，核心算法）。

阶段二（2026-10-15）：**正文已从 backend/engine_bom.py 迁入本模块**。
引擎内保留同名「薄包装」入口（同签名/同行为），调用方无感。
本模块**不再**向引擎做属性转发（已无未迁入属性），故不会重复加载引擎副本。

业务逻辑链（四段）
------------------
[输入]     部件几何（轮廓/bbox/规格）+ 材料 + 换算表
[业务规则] 自制按轮廓、外购按 price_unit；无几何则 no_geom_measurement 报警不臆造；
           综合损耗 = 分项优先、全局兜底
[核心计算] 净用量 → 毛用量（× 损耗）→ 采购单位换算
[输出]     usage / usage_unit / conv 写回 part
           （**唯一入口 `usage_breakdown`**，下游一律复用其结果、不重算）

依赖注入（引擎侧入口传入，避免按中文名 import 引擎得到第二份副本）
--------------------------------------------------------------------
· config  ：CONFIG（usage_basis / overhead.waste_rate / density），引擎入口注入
· store   ：引擎的 WASTE_BY_MATERIAL（分项损耗率表）——本模块对其**原地更新**、
           不重新赋值，保证 `reset_waste_db` 清的与引擎读到的是**同一份对象**
· m       ：引擎「依赖门面」（SimpleNamespace，2026-10-16 新增），仅提供
            _effective_spec（算料规格回落物料库规格备注）。由引擎侧 5 个薄包装
            入口注入；未注入时 usage_volume 只按图纸规格解析（零行为变更）。
跨 biz 复用（直接 import 兄弟 biz 模块，不经引擎）
--------------------------------------------------------------------
· parse_spec ← business_logic.biz_spec_parse
· weight_kg  ← business_logic.biz_material_lookup（后者需注入 config）

源函数映射（现 backend/engine_bom.py 行号）
--------------------------------------
usage_volume L1969 · usage_formula L1984 · usage_breakdown L1997 · part_usage_weight L2022 ·
no_geom_measurement L2029 · _waste_ratio L7187 · load_waste_rates L9749 ·
reset_waste_db L9760 · waste_rate_for L9766
（compute_part_usage / _calc_part_usage / _geom_area_to_mass_factor / _part_count_to_mass_factor /
  unit_cells 因与 shape_usage_for / MaterialDB / UnitDB / 换算链路强耦合，仍留引擎，待后续批次。）
"""

from business_logic.biz_spec_parse import parse_spec
from business_logic.biz_material_lookup import weight_kg

# --- 依赖注入（2026-10-16）：引擎「依赖门面」由引擎侧入口注入，避免顶层 import 引擎生成第二份副本 ---
#   用途：算料规格在「图纸规格解析不出」时回落物料库规格备注（m._effective_spec）。
#   未注入（诊断脚本直调本模块）时跳过回落 —— 行为与改动前一致。
m = None


# ============ 输入 / 业务规则（规格·几何 → 体积 · 有无量算判定）============
def usage_volume(part):
    """按「规格串」估算材料用量（mm³），返回 (净用量, 毛用量)。

    轮廓识别已移除：统一按规格串 parse_spec 解析长×宽×厚（或截面积×长），
    自制件与外购件同一套估算；外购件由 MaterialDB 按 price_unit 直接计价、不调本函数。
    精度风险体现在数据缺口的「缺用量单位 / 缺长度」，不再单列轮廓缺口。

    ★ 2026-10-16 用户口径：材料的规格取物料库的规格备注 —— 图纸规格解析不出体积时，
      经门面回落 _effective_spec（物料库 spec_note 的三维尺寸段），仍解析不出才算缺。"""
    # 优先采用矢量几何反推的体积（DWG/DXF 真实轮廓，比规格串更准确）
    gv = part.get("geom_volume_mm3")
    if gv is not None and gv > 0:
        return gv, gv
    v = parse_spec(part.get("spec", ""))
    if v is None and m is not None:
        try:
            v = parse_spec(m._effective_spec(part) or "")
        except Exception:                                    # noqa: BLE001
            v = None
    v = v if v is not None else 0
    return v, v


def no_geom_measurement(p):
    """判断部件是否「没有几何量算」——仅当没有任何真实提取到的轮廓/尺寸/bbox 时才算。

    2026-10-13 用户口径：外购件「没有量算」→ 用量=数量(件)，单位取个/PCS，不存在换算。
    判定只看「真实提取到的几何」，不看 spec 串里能否硬算出面积：
      · 有 shape / bbox / geom_volume_mm3        → 有量
      · 有 outline_mm 的 L/W/H/D/thickness       → 有量（如 316L板 985×91×10）
      · 上面都没有（如 316板 outline_mm={L:null,W:null} 但 spec 写了 '25x10'）
        → 没有量算，应走按件(PCS)口径，不能再拿 spec 硬算面积。
    """
    if p.get("shape") or p.get("bbox") or p.get("geom_volume_mm3") is not None:
        return False
    om = p.get("outline_mm") or {}
    if isinstance(om, dict):
        if om.get("L") or om.get("W") or om.get("H") or om.get("D") or om.get("thickness_mm"):
            return False
    return True


def geom_participation(parts):
    """标注每个部件是否「参与几何量算」（2026-10-16 用户三条口径，单一事实来源）。

    对扁平部件表**原地标注**并返回 parts，回写三个字段供缺口判断 / 计价共用：
      · p["_geom_participate"]   bool —— 是否参与几何量算（False=不量算，按件/1:1）
      · p["_under_product"]      bool —— 规则②：外购件且直接挂在产品下
      · p["_rule_a_same_unit"]   bool —— 规则①：本级单位 == 父阶单位

    三条规则，任一命中即「不参与几何量算」（→ 按件/1:1，不进几何量算与单位换算缺口）：
      ① 本级单位 == 父阶单位：部件自身 unit 与其父部件/产品 unit 相同 → 汇总行，不单独量算；
      ② 外购件且直接挂在产品下（parent/parent_key/source 为空或'未分类'）→ 即便带尺寸也不量算；
      ③ 外购件且无真实几何（no_geom_measurement）→ 既有按件口径、无件→采购换算。

    父阶单位经 parent/parent_key/source 在**表内**反查（part_no / name / parent_key → unit 映射）；
    反查不到父单位时规则①不生效（不误伤真缺口，与用户确认的"取不到父单位就维持原判定"一致）。
    """
    parts = parts or []
    # 建「父标识 → unit」映射：表内每个部件的 part_no / name / parent_key 都可能被子件的 parent 引用
    unit_by_key = {}
    for q in parts:
        u = str(q.get("unit") or "").strip()
        if not u:
            continue
        for k in (q.get("parent_key"), q.get("part_no"), q.get("name")):
            k = str(k or "").strip()
            if k and k not in unit_by_key:
                unit_by_key[k] = u

    def _parent_ref(p):
        for k in (p.get("parent"), p.get("parent_key"), p.get("source")):
            k = str(k or "").strip()
            if k:
                return k
        return ""

    for p in parts:
        make_type = str(p.get("make_type") or "")
        is_bought = make_type == "外购"
        u = str(p.get("unit") or "").strip()
        pref = _parent_ref(p)
        # 规则②：直接挂产品下（无父引用，或父引用就是分组桶「未分类」）
        under_product = (not pref) or pref == "未分类"
        # 规则①：本级单位 == 父阶单位（父单位需能在表内反查到，否则不生效）
        parent_unit = unit_by_key.get(pref) if pref else None
        same_unit = bool(parent_unit and u and parent_unit == u)
        rule_b = is_bought and under_product       # ② 外购且直接挂产品下
        rule_a = same_unit                          # ① 本级单位==父阶单位（任意件）
        rule_c = is_bought and no_geom_measurement(p)   # ③ 外购且无真实几何
        p["_under_product"] = bool(rule_b)
        p["_rule_a_same_unit"] = bool(rule_a)
        p["_geom_participate"] = not (rule_a or rule_b or rule_c)
    return parts


# ============ 核心计算（净/毛用量 · 损耗放大系数 · 公式说明）============
def usage_formula(part):
    """材料用量的计算公式（供人工核对/审计，也写进 Excel）。公式与算法一致。"""
    gv = part.get("geom_volume_mm3")
    if gv is not None and gv > 0:
        g = part.get("geom", {}) or {}
        return (f"矢量几何反推：面积{g.get('area', 0):.0f}mm² "
                f"× 厚{g.get('thickness', 0):.1f}mm →{gv:g}mm³")
    v = parse_spec(part.get("spec", ""))
    if v is None:
        return "规格串不可用 → 用量=0"
    return f"规格串「{part.get('spec', '')}」→{v:g}mm³"


def usage_breakdown(part, config):
    """【材料用量唯一计算入口】一次算清某部件的用量，返回 dict。

    build_tree 调它一次，结果存回 part，下游（part_cost / 工序汇总）直接复用，
    避免同一公式在三处各算一遍导致口径漂移。

    返回：
      net_mm3 / gross_mm3 / basis_mm3   体积 mm³
      w_net / w_gross / w_basis         重量 kg（已 × 数量 qty）
      formula                           人类可读的计算公式
    口径由 CONFIG["usage_basis"] 决定：gross=毛用量(下料消耗) / net=净用量(净重)。
    """
    net, gross = usage_volume(part)
    basis = gross if config.get("usage_basis") == "gross" else net
    mat = part.get("material", "")
    qty = part.get("qty", 1) or 1
    return {
        "net_mm3": net, "gross_mm3": gross, "basis_mm3": basis,
        "w_net": weight_kg(net, mat, config) * qty,
        "w_gross": weight_kg(gross, mat, config) * qty,
        "w_basis": weight_kg(basis, mat, config) * qty,
        "formula": usage_formula(part),
    }


def part_usage_weight(part, config):
    """取该部件的「用量基准重量 kg」：优先复用 build_tree 已算好的 w_basis，
    没有就现算一次——保证任何调用点口径一致。"""
    w = part.get("w_basis")
    return w if w is not None else usage_breakdown(part, config)["w_basis"]


def _waste_ratio(part, w_total, config):
    """下料损耗放大系数 = w_total(含损耗基准重量kg) ÷ 净基准重量kg。

    重量口径材料在 build_tree 里已把损耗并进 w_total；面积/长度口径的用量
    原先完全不走 w_total → 板材/型材漏算边角废料（与重量口径不一致，2026-10-13 修）。
    推不出净重（无体积/密度）或比值异常(0.5~3 之外)时返回 1.0 —— 不放大也不猜。"""
    try:
        if not w_total or float(w_total) <= 0:
            return 1.0
        net = float(usage_breakdown(part, config).get("w_basis") or 0.0)
        if net <= 0:
            return 1.0
        r = float(w_total) / net
        return r if 0.5 <= r <= 3.0 else 1.0
    except Exception:
        return 1.0


# ============ 输出（综合损耗率主数据：分项优先 · 回落全局）============
# 2026-10-17 性能优化：分项损耗率主数据（material_waste_rate）是全局配置，
# 原实现每片叶子都经 waste_rate_for→load_waste_rates 开一条新 DB 连接重读整张表
# （build_tree 800 部件 = 788 次 SQL 连接，cProfile 实测占建树耗时 ~90%）。
# 改为「进程内只读一次」：首需时读库并原地平刷 _WASTE_CACHE 与注入的 store，
# 之后复用；reset_waste_db 清 _WASTE_LOADED 触发下次重读（与 material_db 单例同一约定）。
_WASTE_CACHE = {}
_WASTE_LOADED = False


def load_waste_rates(force=True, store=None):
    """从 material_waste_rate 表读分项损耗率 → {material_key: rate}。读失败返回空（回落全局）。

    ★ store 为引擎注入的 WASTE_BY_MATERIAL：**原地刷新**（clear+update），
      而不是重新赋值 —— 保证调用方持有的那份对象始终是活跃的那份。
    ★ 同时原地平刷模块级 _WASTE_CACHE，保证任何调用点（含未注入 store 的内部调用）复用同一份。"""
    if store is None:
        store = _WASTE_CACHE
    try:
        from business_logic import biz_drawing_status as _ds
        rates = _ds.get_waste_rates() or {}
    except Exception:                                        # noqa: BLE001
        rates = {}
    store.clear()
    store.update(rates)
    if store is not _WASTE_CACHE:
        _WASTE_CACHE.clear()
        _WASTE_CACHE.update(rates)
    return store


def reset_waste_db(store=None):
    """主数据改完后清缓存重读（与 reset_material_db 同一套刷新约定）。"""
    global _WASTE_LOADED
    if store is None:
        store = _WASTE_CACHE
    store.clear()
    if store is not _WASTE_CACHE:
        _WASTE_CACHE.clear()
    _WASTE_LOADED = False
    return load_waste_rates(store=store)


def _clamp_waste(v):
    """损耗率合法区间 [0, 0.5]。2026-11-19：分项损耗率表被直接录成百分数（8）或负数时，
    材料费会 ×9 或被压低且全程无告警 —— 越界一律归 0（宁少不多，缺口另由用量缺口报）。"""
    try:
        r = float(v or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return r if 0.0 <= r <= 0.5 else 0.0


def waste_rate_for(material="", part=None, config=None, store=None):
    """取某个部件实际生效的综合损耗率：分项优先，回落全局。"""
    global _WASTE_LOADED
    if store is None:
        store = _WASTE_CACHE
    config = config or {}
    keys = []
    for k in (str(material or "").strip(),
              str((part or {}).get("material_key") or "").strip(),
              str((part or {}).get("material") or "").strip()):
        if k and k not in keys:
            keys.append(k)
    if not _WASTE_LOADED:
        load_waste_rates(store=store)
        _WASTE_LOADED = True
    for k in keys:
        if k in store:
            try:
                return _clamp_waste(store[k])
            except (TypeError, ValueError):
                continue
        if k in _WASTE_CACHE:
            try:
                return _clamp_waste(_WASTE_CACHE[k])
            except (TypeError, ValueError):
                continue
    return _clamp_waste(config.get("overhead", {}).get("waste_rate", 0.0))
