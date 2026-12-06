# -*- coding: utf-8 -*-
"""common/units —— 单位别名 / 量纲 **唯一事实源**（2026-10-30 收敛）。

背景：同一件事（「这个单位属于什么量纲」）曾有三份实现、三个答案 ——
  · backend/bom_units.py   `_DIM_BASE/_UNIT_DIM`（count 只有 piece/个/件/只）
  · business_logic/biz_geom_gate.py `_DIM/_UNIT_DIM/_ALIAS`（形态单位→count）
  · common/db_seed.py `_dim_of`（第四份手写映射）

同一批「张/根/盒」物料：引擎主路径说无量纲（None）、GMAS 说 count、
种子校验说 count —— 缺口判定与换算结果随调用路径漂移。

本模块定义**唯一**的：
  · ALIAS    中文/俗写 → 内部规范单位（吨→t、张→sheet、个→piece …）
  · DIM_BASE 量纲表（mass/length/area/volume/count/form），含换算基准值
  · UNIT_DIM 单位 → 量纲 反查表
  · norm_unit() / dim_of()   薄封装

量纲语义（★ 关键：**form 是独立维度**，不能并入 count）：
  · count  —— 纯计数，任意两个 count 单位 1:1（个↔件↔只）
  · form   —— 形态单位（张/根/盒/包/箱/套/卷/片/块/条…）：与 count/area/length
              的换算依赖具体规格（1 张=？㎡、1 根=？米、1 盒=？个），
              必须按部件/物料级规则换算，**禁止** 1:1 兜底。
    biz_master_upsert._conv_dimension_safe 正是靠 form 维度放行
    「㎡↔张（板材单张面积）/ 米↔根（定尺）/ 个↔盒（整包装）」这类安全跨界，
    同时拒绝任何含质量(kg/t)的跨界（316=49.86 事故的根因）。
"""
from __future__ import annotations

# --------------------------------------------------------------------------
# 量纲基准表：单位 → 1 基准单位 = ? 因子（同量纲内换算用）
# --------------------------------------------------------------------------
DIM_BASE = {
    "mass": {
        "g": 1.0, "kg": 1000.0, "t": 1_000_000.0, "ton": 1_000_000.0,
    },
    "length": {
        "mm": 1.0, "cm": 10.0, "m": 1000.0, "km": 1_000_000.0,
    },
    "area": {
        "mm2": 1.0, "cm2": 100.0, "m2": 1_000_000.0,
    },
    # 体积量纲：海绵/记忆棉/乳胶/发泡料按 m³ 或 L 计量（软体·沙发·床垫必需）
    "volume": {
        "mm3": 1.0, "cm3": 1000.0, "ml": 1000.0, "l": 1_000_000.0,
        "m3": 1_000_000_000.0,
    },
    "count": {
        "piece": 1.0, "pc": 1.0, "pcs": 1.0,
        "个": 1.0, "件": 1.0, "只": 1.0,
    },
    # 形态单位：与 count/area/length 的换算**依赖具体规格**，同量纲内视为 1:1
    "form": {
        "sheet": 1.0, "bar": 1.0, "box": 1.0, "pack": 1.0, "carton": 1.0,
        "set": 1.0, "roll": 1.0, "bag": 1.0,
        "张": 1.0, "根": 1.0, "支": 1.0, "条": 1.0,
        "盒": 1.0, "包": 1.0, "箱": 1.0, "套": 1.0,
        "卷": 1.0, "扎": 1.0, "片": 1.0, "块": 1.0, "桶": 1.0, "捆": 1.0,
    },
}

# --------------------------------------------------------------------------
# 单位 → 量纲 反查
# --------------------------------------------------------------------------
UNIT_DIM = {u: d for d, mp in DIM_BASE.items() for u in mp}


# --------------------------------------------------------------------------
# ★ 运行时「ERP 编号 → 量纲」映射（2026-11-07 审计第 10 项修复）
#
# 背景：unit_alias 表按 2026-11-07 口径存的是**编号**（alias=名称「卷」，
#       unit=编号「S021」）。而本模块 DIM_BASE/ALIAS 的键是中文与英文形态词。
#       于是 bom_units.norm_unit("卷") 经运行时表归一 → "S021"，
#       再查 UNIT_DIM（只有「卷/roll」）→ 落空 → dim_of 返回 None；
#       而 common.units.dim_of("卷") 与 biz_geom_gate.dim_of("卷") 走静态表 → "form"。
#       **同一单位三条路径量纲分叉**（实测：全量 pytest 时 bom_units=None，
#       另外两处=form），会让换算/几何闸门走「未知单位」分支。
#
# 修法：编号本身没有量纲语义，但编号 → 中文名 → 量纲 这条链是可靠的
#      （erp_dict_unit 是权威编号字典：S021→卷）。故提供一张**运行时注入**的
#      编号→量纲表，由 bom_units 在 reload_ref_data 时灌入。
#
# 注意：只加**编号**到本表，绝不把编号塞进 DIM_BASE —— DIM_BASE[df][unit]
#      是按 key 取基准值的，掺入 S021 这类无基准值的键会 KeyError。
# --------------------------------------------------------------------------
_CODE_DIM: dict[str, str] = {}


def set_code_dim(mapping) -> None:
    """注入「ERP 编号 → 量纲」映射（由 bom_units.reload_ref_data 调用）。

    幂等：整体覆盖。传 None 表示清空（回落到纯静态表口径）。
    """
    global _CODE_DIM
    _CODE_DIM = {str(k).strip().lower(): str(v).strip()
                 for k, v in dict(mapping or {}).items()
                 if str(k).strip() and str(v).strip()}


def get_code_dim() -> dict:
    """取当前生效的编号→量纲映射（只读快照，供诊断/测试用）。"""
    return dict(_CODE_DIM)


# --------------------------------------------------------------------------
# ★ 运行时「ERP 编号 → 内部规范单位」映射（2026-11-07 审计：编号化口径副作用）
#
# 背景：unit_alias 把「升」存成 B030、「毫升」存成 B031。UnitDB.factor 的
#       同量纲兜底要查 DIM_BASE[dim][unit] 取基准值，而 DIM_BASE 的键是
#       l / ml / m / mm 这类内部键 —— 编号既无量纲也无基准值，于是
#       factor("升","毫升") 返回 None，1 升换不出 1000 毫升。
#       后果：体积类软体材料（海绵/乳胶/发泡料）在编号化后**静默算不出料**，
#       报价单上是 0 元而不是报「缺换算」—— 家具制造业最危险的错法。
#
# 修法：只登记「编号 → 有基准值的内部键」，绝不把编号塞进 DIM_BASE
#       （DIM_BASE[df][unit] 按 key 取基准值，掺无基准值的键会 KeyError）。
# --------------------------------------------------------------------------
_CODE_UNIT: dict[str, str] = {}


def set_code_unit(mapping) -> None:
    """注入「ERP 编号 → 内部规范单位」映射（由 bom_master_data.reload_ref_data 调用）。"""
    global _CODE_UNIT
    _CODE_UNIT = {str(k).strip().lower(): str(v).strip()
                  for k, v in dict(mapping or {}).items()
                  if str(k).strip() and str(v).strip()}


def get_code_unit() -> dict:
    """取当前生效的编号→内部键映射（只读快照，供诊断/测试用）。"""
    return dict(_CODE_UNIT)


def base_unit_of(u):
    """把「内部键 / 中文名 / ERP 编号」统一解析成 (量纲, DIM_BASE 里存在的键)。

    解析不到（ERP 专有量词 把/版/棵，或未知编号）返回 (None, None)。
    调用方必须据此报「缺换算」，**禁止按 1:1 兜底**：
    家具行业里 1 张板 ≠ 1 ㎡、1 根型材 ≠ 1 米，1:1 会直接算错钱。
    """
    s = str(u).strip() if u is not None else ""
    if not s:
        return (None, None)
    for k in (s, _CODE_UNIT.get(s.lower()), norm_unit(s)):
        if not k:
            continue
        d = UNIT_DIM.get(k)
        if d and k in DIM_BASE.get(d, {}):
            return (d, k)
    return (None, None)


# --------------------------------------------------------------------------
# 中文/俗写别名 → 内部规范单位（并集：db_seed.REF_UNIT_ALIAS + 曾散落各处的别名）
# --------------------------------------------------------------------------
ALIAS = {
    # 质量
    "吨": "t", "千克": "kg", "公斤": "kg", "克": "g",
    # 长度
    "米": "m", "毫米": "mm", "厘米": "cm",
    # 面积
    "平方米": "m2", "平米": "m2", "平方": "m2", "m²": "m2",
    # 体积
    "立方米": "m3", "立方": "m3", "升": "l", "毫升": "ml", "公升": "l",
    # 计数
    "个": "piece", "只": "piece", "件": "piece", "pcs": "piece", "pc": "piece",
    # 形态
    "张": "sheet", "根": "bar", "支": "bar", "条": "bar",
    "盒": "box", "包": "pack", "箱": "carton", "套": "set",
}


def norm_unit(u, alias=None):
    """单位归一：中文写法 → 内部规范单位；无别名映射时小写兜底。None/空 → 空串。"""
    if u is None:
        return ""
    s = str(u).strip()
    if not s:
        return ""
    amap = alias if alias is not None else ALIAS
    if s in amap:
        return amap[s]
    return s.lower()


def dim_of(u, alias=None):
    """单位 → 量纲（mass/length/area/volume/count/form）；未知返回 None。

    ★ 2026-11-07：先查运行时「ERP 编号 → 量纲」表（_CODE_DIM），再查静态表。
      编号本身无基准值，故不进 DIM_BASE（否则 DIM_BASE[df][code] 会 KeyError）。
    """
    s = str(u).strip() if u is not None else ""
    if not s:
        return None
    d = _CODE_DIM.get(s.lower())
    if d:
        return d
    return UNIT_DIM.get(norm_unit(u, alias))


def dim_of_name(name, alias=None):
    """名称（中文/ERP 名）→ 量纲。内部先过静态 ALIAS 归一。

    「升」在 DIM_BASE 里没有独立键，靠 ALIAS 归一到 "l" 才能查到 volume；
    「毫升」靠 ALIAS 归一到 "ml"。故凡按**名称**查量纲都必须走本函数，
    不能直接 UNIT_DIM.get(name)。
    """
    s = str(name).strip() if name is not None else ""
    if not s:
        return None
    d = _CODE_DIM.get(s.lower())
    if d:
        return d
    return UNIT_DIM.get(norm_unit(s, alias))
