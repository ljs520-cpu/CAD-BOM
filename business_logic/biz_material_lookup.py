# -*- coding: utf-8 -*-
"""biz_material_lookup —— 材料主数据 / 密度 / 形态（⑦ 业务逻辑区）。

阶段二（2026-10-15）：**正文已从 backend/engine_bom.py 迁入本模块**。
引擎内保留同名「薄包装」入口（同签名/同行为），调用方无感。
本模块**不再**向引擎做属性转发（已无未迁入属性），故不会重复加载引擎副本。

业务逻辑链（四段）
------------------
[输入]     material_key（材质名，如 '316L' / 'Q235B' / 'PA6'）、形态（板/管/棒/型材）
[业务规则] ① 材质名归一（大小写/空格/括号规格段）；② 密度取值优先级
           「物料库 match_key 精确 → 物理常数表 DENSITY_TABLE → 物料库同材质名共用 →
           前缀匹配」；③ 形态取值「材料库 spec_shape → 内建默认 _MAT_SHAPE_DEFAULT」
[核心计算] 密度换算（g/cm³ ↔ kg/m³ 防呆系数）；weight_kg = V(mm³) × ρ系数；
           material_shape_of 按截面族（panel/rect_tube/round_tube/round_stock）定公式
[输出]     密度 ρ(g/cm³) / 单件重量(kg) / 形态枚举；缺档返回 None（不猜，交人工）

依赖注入（引擎侧入口传入，避免按中文名 import 引擎得到第二份副本）
--------------------------------------------------------------------
· config        ：CONFIG（density / density_unit / erp），引擎入口注入
· material_db   ：引擎的物料库取用入口（MaterialDB 单例，含 .rows）
· erp_engine    ：引擎的 SQLAlchemy engine 单例入口（查 material_master.spec_shape）
· cache         ：引擎的 _SHAPE_MAT_CACHE（形态缓存；须与 clear_all_caches 清同一份对象）

源函数映射（现 backend/engine_bom.py 行号）
--------------------------------------
DENSITY_TABLE L2508 · _density_factor L2173 · weight_kg L2186 · _material_name_key L2525 ·
_density_by_material_name L2534 · density_of_material L2565 · SHAPE_FORMULAS L2610 ·
_MAT_SHAPE_DEFAULT L2618 · _SHAPE_METAL_SET L2630 · material_shape_of L2683
（MaterialDB 类 / material_db / reset_material_db / ensure_material_master 仍留引擎，
  因与 UnitDB / 计价链路强耦合，留待后续批次。）
"""

import re


# ============ 输入 / 业务规则（密度常数表 · 材质名归一）============
# —— 常用材料密度（g/cm³，物理常数，非估价假设）——
# 2026-10-10 用户口径：「缺数据就自行插入数据库」。
# 几何量算算出的是**体积(mm³)**，要变成采购口径的 kg 必须有密度；
# 实测本图 316L/316/Q235/PA6 在 material_master 里 density 全是 NULL、
# usage_unit 还是 'piece'（个）→ 体积换不出重量，材料费恒 0 且刷「缺换算 kg→个」。
# 密度是材料本身的物理属性，可以查表确定；**单价不猜，仍留 0 走缺口报警**。
DENSITY_TABLE = {
    "316L": 7.98, "316": 7.98, "316LN": 7.98, "316TI": 7.98,
    "304": 7.93, "304L": 7.93, "321": 7.93, "201": 7.93, "202": 7.93,
    "310S": 7.98, "309S": 7.98, "317L": 7.98, "904L": 8.00,
    "Q235": 7.85, "Q235B": 7.85, "Q235A": 7.85, "Q195": 7.85, "Q345": 7.85,
    "Q345B": 7.85, "45": 7.85, "45#": 7.85, "A3": 7.85, "SPCC": 7.85,
    "ST12": 7.85, "DC01": 7.85, "镀锌板": 7.85, "冷轧板": 7.85, "热轧板": 7.85,
    "PA6": 1.14, "PA66": 1.15, "尼龙": 1.14, "POM": 1.41, "赛钢": 1.41,
    "ABS": 1.05, "PP": 0.91, "PE": 0.95, "PVC": 1.38, "PC": 1.20,
    "PMMA": 1.18, "亚克力": 1.18, "PTFE": 2.20, "铁氟龙": 2.20,
    "AL": 2.70, "铝合金": 2.70, "6061": 2.70, "6063": 2.70, "铝": 2.70,
    "CU": 8.96, "铜": 8.96, "黄铜": 8.50, "紫铜": 8.96,
    "铸铁": 7.20, "球铁": 7.30, "不锈钢": 7.93,
    "碳钢": 7.85, "钢": 7.85, "碳素钢": 7.85,
    # —— 2026-10-17 家居制造（PRD《几何量算规则重构 V2》）：同为物理常数，按
    #    「缺数据就自行插入数据库」口径补入。家具板材密度按 GB/T 检测常见中值取，
    #    实测以自家板材检测报告为准（供应商差异 ±0.05 属正常）。
    "颗粒板": 0.75, "刨花板": 0.75, "三聚氰胺": 0.75, "层板板材": 0.75,
    "柜体板材": 0.75, "门板板材": 0.75, "防潮板": 0.75,
    "中纤板": 0.78, "MDF": 0.78, "密度板": 0.78,
    "多层实木": 0.55, "胶合板": 0.55, "夹板": 0.55, "OSB": 0.65, "欧松板": 0.65,
    "玻璃": 2.50, "钢化玻璃": 2.50, "银镜": 2.50, "镜面": 2.50,
    "防火板": 1.30, "石膏板": 0.90, "硅酸钙板": 1.20,
}

# ---------- 1.6 几何量算：specificationShape 四类截面用量公式 ----------
#   2026-10-11 用户口径（含澄清）：
#   · 用量公式「提前设在材料库」—— material_master.spec_shape 配置每个材料的截面公式类型，
#     计算时直接按「父部件」的规格/几何尺寸套公式；板件=平方(m2)、管材/棒料=千克(kg)。
#   · 形状优先由父部件规格串自动判别（panel / rect_tube / round_tube / round_stock），
#     父规格判不出时回退材料库 spec_shape（用户预先维护，内建默认兜底）。
#   · 四类公式（净重口径，与 CAD 加工参数 specificationShape 枚举一致）：
#       panel        板件/平板件  : 用量 = 长×宽 (m²)，不乘密度
#       rect_tube    矩形管/方管  : (W+H−2t)×2×t×L × ρ        → kg
#       round_tube   圆管        : π×(D−t)×t×L × ρ            → kg
#       round_stock  圆棒料/管塞  : π×(D/2)²×h × ρ            → kg
SHAPE_FORMULAS = {
    "panel":       {"unit": "m2", "note": "板件：用量=长×宽(m²)，不乘密度"},
    "rect_tube":   {"unit": "kg", "note": "矩形管：(W+H−2t)×2×t×L×ρ"},
    "round_tube":  {"unit": "kg", "note": "圆管：π×(D−t)×t×L×ρ"},
    "round_stock": {"unit": "kg", "note": "圆棒：π×(D/2)²×h×ρ"},
}

# 内建默认（仅当父规格判不出 且 材料库 spec_shape 为空时兜底）
_MAT_SHAPE_DEFAULT = {
    "304": "round_tube", "304L": "round_tube", "316L": "round_tube", "316": "round_tube",
    "316LN": "round_tube", "321": "round_tube", "201": "round_tube", "202": "round_tube",
    "904L": "round_tube", "CF8M": "round_tube", "不锈钢": "round_tube",
    "Q235": "rect_tube", "Q235B": "rect_tube", "Q345": "rect_tube", "45": "rect_tube",
    "碳钢": "rect_tube", "钢": "rect_tube", "SPCC": "rect_tube", "镀锌板": "rect_tube",
    "TPR": "round_stock", "尼龙66": "round_stock", "尼龙": "round_stock",
    "PA6": "round_stock", "PA66": "round_stock", "POM": "round_stock", "PE": "round_stock",
}

# 已知金属型材（板/管/棒）——形状判不出时一律显式缺口，绝不冒充「件数」误算。
# 不含 尼龙66/TPR/PE 等按件数的非金属，它们规格不全时回落件数是对的。
_SHAPE_METAL_SET = {
    "304", "304L", "316", "316L", "316LN", "321", "201", "202", "904L", "CF8M",
    "不锈钢", "碳钢", "钢", "碳素钢", "Q235", "Q235B", "Q345", "45", "SPCC", "镀锌板",
}


def _material_name_key(s):
    """材质名归一（共用密度的比对键）：统一大小写、去空格、去尾部括号规格段。

    例：「316L 不锈钢板（10mm）」→「316L不锈钢板」；「316L」→「316L」。"""
    t = str(s or "").strip().upper().replace(" ", "").replace("\u3000", "")
    t = re.sub(r"[（(].*?[）)]", "", t)
    return t


# ============ 核心计算（密度换算 → 重量 → 形态判定）============
def _density_factor(density, config):
    """把材料库 density 值换算成『kg / mm³』系数，单位由 CONFIG["density_unit"] 决定。

    代码内部体积一律用 mm³，重量一律用 kg。不同 ERP 的密度单位不一致
    （钢有标 7.85 g/cm³ 的，也有标 7850 kg/m³ 的），这里只改 density_unit 一个开关，
    公式不变，避免『单位错配导致重量差 1000 倍』这类静默大错。"""
    unit = config.get("density_unit", "g/cm3")
    if unit in ("kg/m3", "kg/m³", "kg/m^3"):     # 钢=7850
        return density * 1e-9
    # 默认 g/cm³（克每立方厘米）：钢=7.85
    return density * 1e-6


def weight_kg(volume_mm3, material, config):
    if volume_mm3 is None:
        return 0.0
    d = config["density"].get(material, config["density"].get("_default", 7.85))
    return volume_mm3 * _density_factor(d, config)


#: 归一化材质名 → 密度 的索引缓存。★ 2026-11-25（用户实报「就这点数据保存要处理这么久」）：
#:   原实现每次调用都遍历 12.3 万行物料库、每行跑一次 _material_name_key（正则）——
#:   一张 21 行的图纸读一次要 98 万次正则（实测 4.5s，占整条读链路一半）。
#:   索引按物料库世代（mdb_gen）缓存：建一次 ~0.5s，之后 O(1)；物料库重载才重建。
_DENSITY_NAME_IDX = {"gen": None, "idx": {}}


def _density_name_index(material_db):
    """（惰性建）归一化材质名 → 密度映射，同世代复用同一份。"""
    gen = None
    try:
        from backend import bom_master_data as _bmd          # 同进程单例，不会重复装载
        gen = _bmd.mdb_gen()
    except Exception:                                        # noqa: BLE001
        gen = None
    if gen is not None and _DENSITY_NAME_IDX["gen"] == gen:
        return _DENSITY_NAME_IDX["idx"]
    idx = {}
    try:
        rows = material_db().rows or {}
    except Exception:                                        # noqa: BLE001
        return idx
    for _mk, _r in rows.items():
        if not isinstance(_r, dict):
            continue
        k = _material_name_key(_r.get("name"))
        if not k or k in idx:                 # 多条同名取第一条非空（原口径，不猜不改库）
            continue
        d = _r.get("density")
        if d:
            try:
                idx[k] = float(d)
            except (TypeError, ValueError):
                continue
    if gen is not None:
        _DENSITY_NAME_IDX["gen"] = gen
        _DENSITY_NAME_IDX["idx"] = idx
    return idx


def _density_by_material_name(mat, material_db):
    """★ 2026-10-14（用户口径）：按**材质名称一致**共用密度。

    在物料库里按 material_master.name（归一后）找密度，而不是只认 match_key。
    场景：同一材质在库里常有多条物料码（316L / 316L板 / FJKA24103扶手管 /
    盖形螺母 …），密度是物理常数，没必要每条各填一遍 —— 以前漏填一条，
    那件就「缺密度 → 算不出重量 → 材料费计 0」。

    ⚠ 只**读**不写：多条同名但密度不一致时取第一条非空值，不猜、不改库。
    """
    key = _material_name_key(mat)
    if not key:
        return None
    return _density_name_index(material_db).get(key)


def density_of_material(mat, material_db):
    """按材料名查密度（g/cm³）。

    取值顺序（越靠前越权威）：
      ① 物料库 match_key 精确（这条物料自己填的）
      ② DENSITY_TABLE 物理常数表
      ③ ★ 物料库里**材质名称一致**的其它物料（共用密度，2026-10-14 用户口径）
      ④ 前缀匹配：316L+Q235B → 316L；Q235B-A → Q235B
    都没有返回 None（不猜，交人工）。
    """
    m = str(mat or "").strip()
    if not m:
        return None
    try:
        d = material_db().rows.get(m, {}).get("density")
        if d:
            return float(d)
    except Exception:
        pass
    if m.upper() in DENSITY_TABLE:
        return DENSITY_TABLE[m.upper()]
    # ★ 材质名称一致就共用密度（详见 _density_by_material_name 注释）
    _d = _density_by_material_name(m, material_db)
    if _d is not None:
        return _d
    # 前缀匹配：316L+Q235B → 316L；Q235B-A → Q235B
    head = re.match(r"[A-Za-z]+[0-9]{0,3}[A-Za-z]?", m)
    if head and head.group(0).upper() in DENSITY_TABLE:
        return DENSITY_TABLE[head.group(0).upper()]
    # ★ 2026-10-17 家居材质子串匹配（最长键优先，键长≥2）：
    #   家居材质常是复合串「颗粒板三聚氰胺」「玻璃门」——前缀正则只认拉丁字母，
    #   中文复合串全部漏掉。按「名称里包含的最长密度键」取值：
    #     颗粒板三聚氰胺 → 颗粒板 0.75 ；玻璃门 → 玻璃 2.50
    #   安全性：更长键优先命中（不锈钢 7.93 先于 钢 7.85），金属串不受影响。
    _cands = sorted((k for k in DENSITY_TABLE
                     if len(k) >= 2 and k in m), key=len, reverse=True)
    if _cands:
        return DENSITY_TABLE[_cands[0]]
    return None


def material_shape_of(mat, erp_engine, cache):
    """材料 → 默认截面公式类型 spec_shape：材料库 material_master 优先，内建默认兜底。"""
    m = str(mat or "").strip()
    if not m:
        return None
    if m in cache:
        return cache[m]
    shp = None
    try:
        from sqlalchemy import text as _t
        eng = erp_engine()
        with eng.connect() as c:
            r = c.execute(_t("SELECT TOP 1 spec_shape FROM dbo.material_master "
                             "WHERE match_key=:k"), {"k": m}).scalar()
        shp = str(r).strip() if r else None
    except Exception:
        shp = None
    if not shp:
        head = re.match(r"[A-Za-z]+[0-9]{0,3}[A-Za-z]?", m)
        shp = (_MAT_SHAPE_DEFAULT.get(m) or
               (_MAT_SHAPE_DEFAULT.get(head.group(0).upper()) if head else None))
    shp = shp if shp in SHAPE_FORMULAS else None
    cache[m] = shp
    return shp


# ============ 输出 ============
__all__ = [
    "DENSITY_TABLE", "SHAPE_FORMULAS", "_MAT_SHAPE_DEFAULT", "_SHAPE_METAL_SET",
    "_material_name_key", "_density_factor", "weight_kg",
    "_density_by_material_name", "density_of_material", "material_shape_of",
]
