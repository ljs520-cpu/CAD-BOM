# -*- coding: utf-8 -*-
"""bom_gap —— 数据缺口检测桥（_gap_env 注入 + 外购匹配 + check/provision）。

2026-10-20 自 engine_bom.py 拆出：_gap_env 依赖门面（注入 biz_gap_detect）、
_bought_match_key、check_data_gaps/detect_drawing_gaps/provision_* 薄包装、
_gap_rows/data_gaps_view（界面卡片/stats/Excel 唯一入口）。

2026-10-20 monolith split（阶段三）：正文自 backend/engine_bom.py 按职责迁出，
门面保留同名薄包装/兼容入口，调用方无感。
"""
# 自举：按路径 spec_from_file_location 加载或直接运行时，项目根可能不在 sys.path
import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)


from backend.bom_config import (
    CONFIG,
)

from backend.bom_master_data import (
    MaterialDB,
    _effective_spec,
    _erp_engine,
    _geom_area_to_mass_factor,
    _norm_mat,
    material_db,
    part_usage_weight,
    reset_material_db,
)

from backend.bom_process import (
    _norm_proc,
    _routing_code,
    process_db,
)

from backend.bom_text import (
    load_drawing_order_no,
    save_drawing_order_no,
)

from backend.bom_units import (
    _DIM_BASE,
    _UNIT_DIM,
    dim_of,
    norm_unit,
    reset_unit_db,
    unit_db,
    unit_label,
)


def _gap_env():
    """打包本引擎实例的依赖门面（SimpleNamespace），供 business_logic.biz_gap_detect 调用。

    为什么不直接让 biz 模块 import 引擎：web_gui.py 用 spec_from_file_location("cad_bom_core")
    加载本文件，若 biz 模块再 `from backend import engine_bom` 会得到**第二份引擎副本**
    （CONFIG / 主数据缓存各存一份）—— 这里把本实例的相关部件显式打包注入，杜绝副本。
    """
    import types
    return types.SimpleNamespace(
        CONFIG=CONFIG, material_db=material_db, unit_db=unit_db, process_db=process_db,
        MaterialDB=MaterialDB, _norm_mat=_norm_mat, _norm_proc=_norm_proc,
        norm_unit=norm_unit, dim_of=dim_of, unit_label=unit_label,
        _DIM_BASE=_DIM_BASE, _UNIT_DIM=_UNIT_DIM, _erp_engine=_erp_engine,
        _routing_code=_routing_code, reset_material_db=reset_material_db,
        reset_unit_db=reset_unit_db, _geom_area_to_mass_factor=_geom_area_to_mass_factor,
        _effective_spec=_effective_spec,
        # ★ 2026-10-16：缺口检测算用量重量时走本包装入口（顺带注入 biz_usage_calc
        #   的门面 → 算料规格可回落物料库规格备注），避免 biz 侧自行拼装。
        part_usage_weight=part_usage_weight,
        # ★ 2026-10-18 修复：订单号读写门面漏注入 —— record_gaps 经 _engine() 调
        #   load_drawing_order_no，但本 SimpleNamespace 此前没有该属性 → AttributeError
        #   被吞 → order_no 恒为 ""（界面「订单号」永远空白）。补上读 + 写两个入口。
        load_drawing_order_no=load_drawing_order_no,
        save_drawing_order_no=save_drawing_order_no)
def _bought_match_candidates(part):
    """外购件的物料码候选（按可信度降序）：part_no 去实例后缀 → 名称 → 规格首段。
    ★ 阶段二：正文见 business_logic.biz_gap_detect._bought_match_candidates（本函数为兼容入口）。"""
    from business_logic.biz_gap_detect import _bought_match_candidates as _impl
    return _impl(part)
def _bought_match_key(part, rows=None):
    """外购标准件 → 物料库 match_key；命中不了返回 ""（调用方退回材质牌号）。
    ★ 阶段二：正文见 business_logic.biz_gap_detect._bought_match_key（本函数为兼容入口）。"""
    from business_logic import biz_gap_detect as _b
    _b.m = _gap_env()
    return _b._bought_match_key(part, rows)
def drawing_gap_context(parts, owner_code="*", owner_type="product", strict=False):
    """从图纸部件抽取：① 归一材料清单(保序去重) ② 加工顺序(工序,保序去重) ③ 所需单位换算对。
    ★ 阶段二：正文见 business_logic.biz_gap_detect.drawing_gap_context（本函数为兼容入口）。
    ★ 2026-11-23：新增 strict —— 基础数据页「按图纸过滤」要只收可采购外购材料的键。"""
    from business_logic import biz_gap_detect as _b
    _b.m = _gap_env()
    return _b.drawing_gap_context(parts, owner_code, owner_type, strict=strict)
def detect_drawing_gaps(parts, owner_code="*", owner_type="product", derive_first=False):
    """检测图纸相对基础数据的缺口（不写库），返回结构化结果。
    ★ 阶段二：正文见 business_logic.biz_gap_detect.detect_drawing_gaps（本函数为兼容入口）。"""
    from business_logic import biz_gap_detect as _b
    _b.m = _gap_env()
    return _b.detect_drawing_gaps(parts, owner_code, owner_type, derive_first=derive_first)
def _derive_conversion_factor(mk, fu, tu, parts, mdb=None):
    """为「缺换算」推导真实换算系数，杜绝一律填 1:1（那是 1000 倍级报价事故）。
    ★ 阶段二：正文见 business_logic.biz_gap_detect._derive_conversion_factor（本函数为兼容入口）。"""
    from business_logic import biz_gap_detect as _b
    _b.m = _gap_env()
    return _b._derive_conversion_factor(mk, fu, tu, parts, mdb)
def _provision_to_config(gaps, parts=None):
    """未连库（种子）模式：把缺口追加进 CONFIG 种子列表（下次计价直接复用），幂等。
    ★ 阶段二：正文见 business_logic.biz_gap_detect._provision_to_config（本函数为兼容入口）。"""
    from business_logic import biz_gap_detect as _b
    _b.m = _gap_env()
    return _b._provision_to_config(gaps, parts)
def provision_drawing_gaps(parts, owner_code="*", owner_type="product", derive_first=False):
    """把图纸数据缺口物化成 INSERT：材料价=0、单位换算能推才插(推不出保持缺口上报)、
    工艺路线按加工顺序插入且单价/工时=0。
    ★ 阶段二：正文见 business_logic.biz_gap_detect.provision_drawing_gaps（本函数为兼容入口）。"""
    from business_logic import biz_gap_detect as _b
    _b.m = _gap_env()
    return _b.provision_drawing_gaps(parts, owner_code, owner_type, derive_first=derive_first)
def _bought_priced_ok(part, mat_db=None):
    """外购件是否已被 make_leaf 外购分支成功计价（型号码命中「元/个·根·盒…」且有换算）。
    ★ 阶段二：正文见 business_logic.biz_gap_detect._bought_priced_ok（本函数为兼容入口）。"""
    from business_logic import biz_gap_detect as _b
    _b.m = _gap_env()
    return _b._bought_priced_ok(part, mat_db)
def check_data_gaps(parts):
    """核对材料库、工艺库、单位换算与单价的缺失数据，返回缺失清单。
    返回 {"missing_processes": {...}, "missing_price": {...}, "missing_purchase_unit": [...],
          "missing_erp_code": {...}, ...}。
    ★ 2026-11-09：已删「缺物料」「材质为空」两类，新增「采购单位为0」「未与ERP对应」。
    ★ 阶段二：正文见 business_logic.biz_gap_detect.check_data_gaps（本函数为兼容入口）。"""
    from business_logic import biz_gap_detect as _b
    _b.m = _gap_env()
    return _b.check_data_gaps(parts)
_GAP_TYPE_LABELS = [
    ("missing_processes", "工艺库缺失"),
    # ★ 2026-11-25（用户实报「没有缺口可以补 / 工序那也没法修改价格」）：
    #   工序在库里有、但单价是 0 → 加工费静默记 0，这类必须上缺口表；
    #   外购件（五金/其他）却带本厂投料/组装工序 → 行身份被判成了部件，同样要人确认。
    ("missing_proc_price", "工序未定价(加工费记0)"),
    ("mis_type_buy_proc", "外购件被当部件(带投料/组装工序)"),
    # ★ 2026-11-10：删除以下缺口类型（用户口径，不再检查）：
    #   采购单价缺失(missing_price)、密度缺失(missing_density)、单位换算缺失(missing_conversion)
    #   外购件缺件单价/换算(missing_bought_price)、外购材料缺规格/用量(missing_bought_spec)
    # ★ 2026-11-09 新增（用户口径）：未与 ERP 对应 → 推 ERP 会被打回。
    ("missing_erp_code", "未与ERP对应(推ERP会被打回)"),
]
def _mat_item_disp(mat):
    """缺口「缺失项」是物料键时 → 显示成 `中文名（品号）`（只改文案，键本身不动）。

    ★ 2026-11-02 用户口径「需要显示中文」：拆单物料的计价键就是 ERP 品号（纯数字），
      界面/Excel 直接打数字，车间看不出是哪样料。查不到库行/名字等于键时原样返回，绝不猜。
    """
    try:
        return material_db().display_name(mat)
    except Exception:                                            # noqa: BLE001
        return str(mat or "")


# 这几类的键就是**物料键**；missing_processes 的键是**工序名**（翻了会把工序当物料报）。
# ★ 2026-11-09：missing_erp_code 的键是物料键（ERP 侧按 match_key 对应）→ 同样翻中文名。
_GAP_ITEM_IS_MATERIAL = {
                         "missing_erp_code"}


def _gap_rows(missing):
    """把 check_data_gaps 的字典 → 与 Excel「数据缺口」表逐行一致的行列表。

    返回 [{"type": 类型, "item": 缺失项, "parts": [涉及部件...]}]。
    save_workbook 与 /api/record 共用它，杜绝「界面与 Excel 口径打架」。"""
    g = missing or {}
    rows = []

    def _add(t, item, ps):
        if isinstance(ps, str):
            ps = [ps]
        ps = [str(x) for x in (ps or []) if str(x).strip()]
        rows.append({"type": t, "item": str(item), "parts": ps})

    for _k, _t in _GAP_TYPE_LABELS:
        for _m, _ps in (g.get(_k) or {}).items():
            _add(_t, _mat_item_disp(_m) if _k in _GAP_ITEM_IS_MATERIAL else _m, _ps)
    # 单值类（不是 dict，整类只出一行，涉及部件合并列出）
    # ★ 2026-11-10：删除「采购单位缺失/为0」「用量单位缺失」两类（用户口径，不再检查）
    if g.get("missing_length"):
        # ★ 2026-10-16：标签不再写死「按米计价」——用量单位按物料库口径可为
        #   kg/t/g/m/mm（如「8mm 不锈钢立柱」按吨采购、算不出重量），统一称「用量缺失」。
        _add("用量缺失(算不出用量，材料费已计0)", "用量", g["missing_length"])
    # ★ 2026-10-23（方案2·缺失即人工确认）：构件类型 / 图号 空白 → 红行待人工确认
    if g.get("missing_part_type"):
        _add("构件类型缺失(待人工确认)", "构件类型", g["missing_part_type"])
    if g.get("missing_drawing_no"):
        _add("图号缺失(待人工确认)", "图号", g["missing_drawing_no"])
    # ★ 2026-11-02：无明细清单的图纸改从球标/截面表取部件行后，图上没写数量的件
    #   会被程序兜成 1 件 —— 必须上红行交人工确认，否则「25 根立柱按 1 根报价」。
    if g.get("missing_qty_unmarked"):
        _add("数量图纸未标(暂按1件计，待人工确认)", "数量", g["missing_qty_unmarked"])
    return rows
def data_gaps_view(parts):
    """数据缺口的对外唯一入口：界面卡片、stats.gaps、Excel 缺口表全走它。"""
    try:
        g = check_data_gaps(parts) or {}
    except Exception:                                          # noqa: BLE001
        g = {}
    rows = _gap_rows(g)
    return {"rows": rows, "n": len(rows), "raw": g}
