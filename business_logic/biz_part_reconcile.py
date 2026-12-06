# -*- coding: utf-8 -*-
"""biz_part_reconcile —— 部件 ↔ 物料库 规格/单位对齐（单一事实来源）。

★ 2026-10-16d：把原本散落在多处的「部件单位↔物料库」对齐逻辑抽成共用模块，统一收敛到
  reconcile_part_with_library / reconcile_parts，让 vlm/img 与 cad 两种模式在
  「外购材料规格取自基础资料库」这一点上完全一致：
    · engine_bom._rekey_purchased        （vlm/img：旧实现只把牌号→计数键、从不对齐单位 → 已被替换）
    · biz_bom_pipeline 收敛点            （build_tree 之前：cad 与 vlm/img 在此统一对齐）
    · biz_bom_pipeline vlm/img 早期       （_finalize_vlm_parse：AI 补价前先对齐）
    · biz_gap_detect.detect_drawing_gaps  （内联 u = mdb.usage_unit_of(mat) → 已改为先 reconcile 再读库口径）
    · biz_gap_detect.check_data_gaps      （入口统一对齐：覆盖导出/重算等旁路入口）
    · engine_bom.material_cost_detail      （计价读取部件单位 —— 入口已对齐，无需改）
  库权威：即便图纸/AI 锁了单位（usage_locked），只要与库不符就以库为准（用户口径：规格就是库的规格）。

  用户原话：自制部件下挂外购材料，外购材料规格就是基础资料库的规格；
  换算判断还是不对，⚠ 缺换算 个→张 一直有问题。
  —— 根因正是 vlm/img 没把外购件的用量/采购单位对齐到库：AI 把板材用量误锁成
     "个" 却与库的 "张" 对不上 → 假"缺换算 个→张"。对齐到库后，库里已有的
     unit_conversion（如 PB18: m2→张=2.977）即可消解该缺口；库里真没规则的才如实报。

核心规则（reconcile_part_with_library）
--------------------------------------
  给定部件 part 与物料库 mdb：
    ① 先按「型号码 / 名称 / 规格」匹配库 match_key
       （外购走 _bought_match_key，自制走 _norm_mat）；
    ② 命中库 → 物料键、用量单位、采购单位**一律以库为准**
       （覆盖 AI 猜的 / 上一次误锁的用量单位，如板材误锁"个"）；
    ②b 外购件且**图纸无规格** → 规格回填库 spec_note 里的可用尺寸段
       （155x50x3 / 约250g），标 _spec_src 供前端溯源徽标；库也没有就留空报缺口；
    ②c ★ 2026-10-21：名称派生命中「自动建档 / AI 估算」**占位行**时不覆盖图纸声明材质 ——
       占位行按部件名/流水号建键、备注明写「待采购补录 / 需人工复核」，不是权威计价键；
       图纸已声明材质且库有行 → 以图纸材质为准；没声明材质 → material 留空报缺口；
    ③ 不命中 → 原样返回，交由数据缺口如实上报（绝不猜）。
  采购单位、用量单位都是物料库的属性，不是图纸属性 —— 库权威。
  （仅当图纸锁的单位恰好等于库单位时才不动，避免无谓改写。）

依赖：本模块只用两个**纯函数**（_norm_mat / norm_unit），直接按名 import。
  ★ 2026-11-13：原先经 biz_gap_detect._engine() 门面间接取 `_e._norm_mat` —— 门面
    未注入时会回落到 `backend.engine_bom`（生产环境引擎是以 cad_bom_core 加载的另一份副本），
    该属性一旦缺失就在解析主链路抛 AttributeError，整份图纸出不了结果
    （实测 2026-11-12 traceback：module 'backend.engine_bom' has no attribute '_norm_mat'）。
    纯函数没有实例状态，直接 import 反而更稳、更少一层间接。
"""
import business_logic.biz_gap_detect as _gd
from backend.bom_master_data import _norm_mat
from backend.bom_units import norm_unit


def _is_raw_material_row(part):
    """这一行是不是「原材料行」——单一事实来源在 biz_gap_detect._is_raw_material_part。

    原材料行的物料键就是**材质牌号**（如 316L），行号 RAW-316L 只是合成标识；
    它们按材质买、不按型号买，故不参与 _bought_match_key 的型号匹配。"""
    return _gd._is_raw_material_part(part)


def reconcile_part_with_library(part, mdb, udb=None):
    """把单个部件的物料键 / 用量单位 / 采购单位对齐到 material_master（命中才改，原地修改）。

    返回 (part, matched)：matched=True 表示物料命中库且已按库口径覆盖（库权威）；
    不命中则 part 原样返回、matched=False（交由缺口上报，绝不猜）。
    """
    if part is None or mdb is None:
        return part, False
    mt = str(part.get("make_type") or "").strip()
    # ① 匹配库键
    matched_key = None
    if mt == "外购":
        # ★ 2026-10-19（用户实报「316L材料行在基础数据里找不到外购件物料库数据」）：
        #   原材料行的 part_no 是合成键 RAW-<材质>，不是外购件型号 —— 拿它去撞库会命中
        #   AI 补价遗留的同名脏行（RAW-316L：五金 / 件单价 / purchase_unit=kg），
        #   于是 material 从 316L（金属 26 元/kg）被改写成 RAW-316L、单位被强制成 件/kg，
        #   真实金属行反而在基础数据里「查无此人」。原材料行一律只按材质牌号匹配。
        if not _is_raw_material_row(part):
            matched_key = _gd._bought_match_key(part, mdb.rows)
        _m = _norm_mat(part.get("material", ""))
        _mat_hit = bool(_m) and _m in mdb.rows
        # ★ 2026-10-21（001 (1).dwg 实测：74 行部件 69 行材料列被污染，用户报「数据不准确」）：
        #   名称派生的匹配（_bought_match_key 候选 = part_no/名称/规格）会撞中
        #   「自动建档 / AI 估算」占位行 —— 它们按**部件名**（Washer/防滑螺母/脚套/
        #   塑料垫）或**流水号**（'1'/'2'）建键，备注明写「单价待采购补录 / 需人工复核」。
        #   旧逻辑把 matched_key 直接写进 material → 材料列变成部件名，图纸声明的
        #   Q235/EVA/PE/TPU/PA6 全丢，计价改按占位行的猜价（螺母按 kg、垫圈 40 元/件）。
        #   护栏：图纸已声明材质且库有行 → 占位行不许覆盖它（真型号行 LM6/HJTL08/
        #   FJKA24103扶手管 不是占位行，照旧归位到型号键，10-19「外购按型号计价」
        #   设计不回归）；图纸没声明材质 + 只命中占位行 → 也不把名称写进 material
        #   （名称不是计价键），留空由缺口流程如实报「缺材质」—— 绝不猜。
        if matched_key and _gd._is_placeholder_mat_row(mdb.rows.get(matched_key) or {}):
            matched_key = _m if _mat_hit else ""
        if not matched_key and _mat_hit:
            matched_key = _m
    else:
        _m = _norm_mat(part.get("material", ""))
        if _m in mdb.rows:
            matched_key = _m
    if not matched_key:
        return part, False
    row = mdb.rows.get(matched_key) or {}
    # ② 物料键归位（外购从材质牌号→型号键；自制从牌号→库牌号）
    if part.get("material") != matched_key:
        part["material"] = matched_key
    # ②b ★ 2026-10-18：规格回填（库权威）—— 外购件图纸没写规格时，尺寸段取物料库
    #   spec_note（规格备注）里的可用段：155x50x3 / 约250g → '250g'。
    #   库权威同款口径：外购材料规格就是基础资料库的规格（用户原话）。
    #   必须夹两道闸：① 仅外购件（自制件规格是工程意图，不能被库备注覆盖）；
    #   ② 库备注也提不出尺寸段 → 保持空值，交由缺口如实上报，绝不编尺寸。
    #   标 _spec_src 是给前端的「规格来源」徽标（与 CAD 球标溯源同一徽标）。
    if (mt == "外购" and not str(part.get("spec") or "").strip()):
        _seg = _gd._lib_dim_segment(str(row.get("spec_note") or ""))
        if _seg:
            part["spec"] = _seg
            part["_spec_src"] = "物料库规格备注（%s）" % matched_key
    uu = norm_unit(row.get("usage_unit") or "")
    pu = norm_unit(row.get("purchase_unit") or uu)
    if not uu and not pu:
        return part, True
    # ③ 单位：库权威（含覆盖误锁的"个"）。仅当库自身也没单位时才保留部件原值。
    _locked_u = norm_unit(part.get("usage_unit") or "") if part.get("usage_locked") else ""
    if _locked_u and _locked_u == uu:
        pass  # 用户锁的单位刚好等于库 → 不动
    else:
        # 库口径覆盖：用量单位、采购单位都取库（采购单位是库事实，不是图纸属性）
        if uu:
            part["usage_unit"] = uu
        if pu:
            part["purchase_unit"] = pu
    return part, True


def reconcile_parts(parts, mdb, udb=None):
    """批量对齐（就地），返回 (parts, matched_keys_set)。"""
    matched = set()
    for p in (parts or []):
        _, ok = reconcile_part_with_library(p, mdb, udb)
        if ok:
            matched.add(str(p.get("material") or ""))
    return parts, matched
