# -*- coding: utf-8 -*-
"""biz_geom_gate —— 几何量算准入判定 GMAS V1（⑦ 业务逻辑区，单一事实来源）。

为什么要有这个模块（2026-10-18，用户以家居制造业专家身份提出）
--------------------------------------------------------------
现象：像「不锈钢玻璃扣槽」这种件，会被判成「存在几何量算」，于是报出
     「⚠ 外购件无几何量算且无件→采购单位换算」这类自相矛盾的告警。

根因：老口径 `no_geom_measurement` 判的是「**图纸上有没有尺寸**」，
     而用量口径真正该由「**工厂里怎么采购/计量这件东西**」决定。
     两者不是一回事 —— 于是出现三处结构性漏洞：

     ① 形状类别误判：玻璃扣槽是【开口薄壁 U 型型材】，
        但 `25*12.5*0.9t*2709L` 会被 parse_spec 命中「封闭方管」公式
        `(w·h−iw·ih)·L`。数值碰巧接近，属巧合而非正确口径。
     ② 计价量纲错配：不锈钢扣槽市面按【根/米】卖（型材），不是按 kg 卖。
        现行 `_raw_geo` 只看「purchase_unit 是质量 且能解析体积 且有密度」，
        就放它走 kg 计价 —— 等于拿【不锈钢吨价】冒充【型材根价】，系统性错价。
     ③ 判定不看单位量纲：`no_geom_measurement` 完全没有 dim_of 概念，
        于是「长度量（米/根）」与「质量量（kg）」被同一套体积公式混算。

GMAS V1 标准（优先级从上到下，命中即止）
-----------------------------------------
  G1 汇总行豁免   本级单位 == 父阶单位            → 1:1，不量算
  G2 部件 / 装配件套·组·总成·台·组件·套件         → 材料由子件累加，不量算
  G3 成品 / 标准件  外购 且 非原材料                → 按件/片/张，不量算
  G4 按计价量纲分叉（**唯一分叉点**）—— 五分
      · mass   (kg/t/g)    → 允许 体积×密度（板/方料/管：真实算料）
      · area   (m²/mm²)    → 按面积量算（板件用量=面积×套裁系数），不走质量反推
      · length (m/mm)      → 按下料长度量算（型材/棒料用量=下料长度）
      · volume (m³/l)      → 按体积量算（软包/发泡料用表观密度，不按金属件反推）
      · count / 形态 / 无量纲 → 按件/根/片/张，**禁止几何展开**

  铁律：非 mass 口径一律**禁止**用「体积 × 密度」反推重量去计价。
        不锈钢吨价 ≠ 型材根价，这是两种完全不同的商业模式。

对外契约
--------
· geom_gate(p, ctx=None) -> dict —— 单一判定入口，返回
    {code, name, allow, usage_unit, reason}
    code ∈ {"G1","G2","G3","G4_MASS","G4_OTHER"}，allow 为是否允许几何量算。
· no_geom_measurement(p) -> bool —— 与老签名同义，等价于 `not geom_gate(p)["allow"]`。
    ⚠ 老函数只看几何字段、**不含 G3/G4**，故本模块提供增强版后，
      引擎侧 no_geom_measurement 保持「几何字段判据」不变（向后兼容），
      新判定一律走 geom_gate。
"""

# --- 量纲/别名表：★ 2026-10-30 收敛 —— 不再自建第二份，统一引用 common.units ---
#   此前本文件自带 _DIM/_UNIT_DIM/_ALIAS（形态单位归 count），而引擎 bom_units
#   的 count 只有 piece/个/件/只 —— 同一单位「张/根/盒」两处量纲答案不同。
#   现在唯一事实源是 common.units（形态单位 → form 维度，G4 判定落 G4_OTHER，
#   语义与本文件原「形态→count→按件计」等价，且不再有第二份表漂移）。
from common.units import (
    norm_unit,
    dim_of,
)

# 装配件单位（部件行判据，业务概念，留在本模块）
_ASM_UNITS = {"套", "组", "总成", "台", "组件", "套件", "set"}


# ============ 核心计算：GMAS 判定 ============
def geom_gate(p, parent_unit=None):
    """几何量算准入判定（GMAS V1 唯一入口）。

    参数
    ----
    p            部件 dict（读 make_type / node_type / category / unit /
                  usage_unit / material / spec / shape / bbox /
                  geom_volume_mm3 / outline_mm / purchase_unit）
    parent_unit  父阶单位（字符串或 None）。表内反查不到时传 None ——
                 与 2026-10-16 「取不到父单位就维持原判定」口径一致，不误伤。

    返回 dict
    -------
    {code, name, allow, usage_unit, reason}
      code        "G1" | "G2" | "G3" | "G4_MASS" | "G4_AREA" | "G4_LENGTH"
               | "G4_VOLUME" | "G4_OTHER"
      name        该级中文名（用于告警文案自解释）
      allow       True **只**表示允许做「体积×密度」质量反推；area/length/volume
                 同样可量算，只是走各自的公式（见 reason），故 allow=False。
      usage_unit  建议的用量单位（G1/G3/G4_OTHER → 计数/形态；G4_MASS → kg）
      reason      人可读理由（直接进 gap 文案，绝不含糊）
    """
    p = p or {}
    u_self = str(p.get("unit") or p.get("usage_unit") or "").strip()
    pu_raw = str(p.get("purchase_unit") or "").strip()
    pu = norm_unit(pu_raw)

    # ---- G1 汇总行豁免：本级单位 == 父阶单位 ----
    #    反查不到父单位时不生效（不误伤真缺口）—— 与 2026-10-16 口径一致。
    if parent_unit and u_self and norm_unit(parent_unit) == norm_unit(u_self):
        return {"code": "G1", "name": "汇总行", "allow": False,
                "usage_unit": u_self or "piece",
                "reason": f"G1 汇总行豁免：本级单位[{u_self}]与父阶单位相同 → 1:1 不量算"}

    # ---- G2 部件 / 装配件 ----
    if u_self in _ASM_UNITS or norm_unit(u_self) == "set":
        return {"code": "G2", "name": "部件/装配件", "allow": False,
                "usage_unit": u_self,
                "reason": f"G2 部件/装配件（单位「{u_self}」）→ 材料由下属部件累加，自身不量算"}

    make_type = str(p.get("make_type") or "").strip()
    is_bought = make_type == "外购"
    node_tags = {str(p.get("node_type") or ""), str(p.get("category") or ""),
                 str(p.get("make_type_detail") or "")}
    is_raw = "原材料" in node_tags

    # ---- G3 成品 / 标准件：外购且非原材料 ----
    #    五金、玻璃、软包、不锈钢扣槽等成品件都在此被拦下 —— 图上有尺寸也不量算。
    if is_bought and not is_raw:
        return {"code": "G3", "name": "成品/标准件", "allow": False,
                "usage_unit": u_self or "piece",
                "reason": "G3 成品/标准件：外购且非原材料 → 按件/片/张采购，禁止几何展开计价"}

    # ---- G4 按计价量纲分叉（唯一分叉点）----
    #    优先看采购单位（工厂实际买回来的形态）；无采购单位才看部件自身用量单位。
    #    ★ 三分而非二分：area/length 同样是**可量算**的量纲（板按 m²、型材按米），
    #      只是不能走「体积×密度」这条质量反推路径 —— allow=False 但 reason 要说清按什么量。
    dim = dim_of(pu) or dim_of(u_self)
    if dim == "mass":
        return {"code": "G4_MASS", "name": "按质量计量", "allow": True,
                "usage_unit": pu or u_self or "kg",
                "reason": f"G4 质量口径：采购单位「{pu or u_self}」→ 允许 体积×密度 计算"}
    if dim == "area":
        return {"code": "G4_AREA", "name": "按面积计量", "allow": False,
                "usage_unit": pu or u_self or "m2",
                "reason": (f"G4 面积口径：采购单位「{pu or u_self}」→ 按面积(㎡)量算，"
                           "不走 体积×密度（板件用量=面积×套裁系数）")}
    if dim == "length":
        return {"code": "G4_LENGTH", "name": "按长度计量", "allow": False,
                "usage_unit": pu or u_self or "m",
                "reason": (f"G4 长度口径：采购单位「{pu or u_self}」→ 按下料长度(米)量算，"
                           "不走 体积×密度（型材用量=下料长度）")}
    if dim == "volume":
        return {"code": "G4_VOLUME", "name": "按体积计量", "allow": False,
                "usage_unit": pu or u_self or "m3",
                "reason": (f"G4 体积口径：采购单位「{pu or u_self}」→ 按体积(方)量算，"
                           "不走 体积×密度（软包/发泡料用表观密度，不按金属件质量反推）")}
    _pu_show = pu or u_self or "件"
    return {"code": "G4_OTHER", "name": "按件/形态计量", "allow": False,
            "usage_unit": pu or u_self or "piece",
            "reason": (f"G4 计数/形态口径：采购单位「{_pu_show}」"
                       "→ 按件计量，不走 体积×密度（型材吨价 ≠ 根/件价）")}


def gate_all(parts):
    """对部件表原地标注 GMAS 判定结果（几何量算准入），返回 parts。

    与 `geom_participation` 配套使用：那个函数判「该不该量算」，
    本函数判「用什么口径量算」。两者正交，都要标。

    回写字段：
      · p["_geom_gate_code"]     str  —— "G1"/"G2"/"G3"/"G4_MASS"/"G4_OTHER"
      · p["_geom_gate_name"]     str  —— 该级中文名
      · p["_geom_gate_allow"]    bool —— 是否允许几何量算
      · p["_geom_gate_reason"]   str  —— 人可读理由（进 gap 文案）
    """
    parts = parts or []
    # 父单位反查：表内每个部件的 part_no / name / parent_key 都可能被子件的 parent 引用
    unit_by_key = {}
    for q in parts:
        u = str(q.get("unit") or "").strip()
        if not u:
            continue
        for k in (q.get("parent_key"), q.get("part_no"), q.get("name")):
            k = str(k or "").strip()
            if k and k not in unit_by_key:
                unit_by_key[k] = u

    for p in parts:
        pref = ""
        for k in (p.get("parent"), p.get("parent_key"), p.get("source")):
            k = str(k or "").strip()
            if k:
                pref = k
                break
        _g = geom_gate(p, parent_unit=unit_by_key.get(pref))
        p["_geom_gate_code"] = _g["code"]
        p["_geom_gate_name"] = _g["name"]
        p["_geom_gate_allow"] = _g["allow"]
        p["_geom_gate_reason"] = _g["reason"]
    return parts


__all__ = ["norm_unit", "dim_of", "geom_gate", "gate_all"]
