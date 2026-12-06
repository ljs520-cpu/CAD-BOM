# -*- coding: utf-8 -*-
"""bom_tree —— 分层 BOM 建树 / 成本汇总 / Excel 扁平化 / 清单行归一。

2026-10-20 自 engine_bom.py 拆出：build_tree/_build_product_tree、cost_summary、
flatten/unit_cells、normalize_bom_ids、group_parts_by_assembly 等层级助手。

2026-10-20 monolith split（阶段三）：正文自 backend/engine_bom.py 按职责迁出，
门面保留同名薄包装/兼容入口，调用方无感。
"""
# 自举：按路径 spec_from_file_location 加载或直接运行时，项目根可能不在 sys.path
import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import copy
import json
import math
import re

from business_logic.biz_row_gap import needs_unit_price as _needs_unit_price
from common.material_tags import normalize_material_tag as _mtag

# 洞口级装配名（门单口径，2026-10-26）：命中即视为「洞口=总装」候选
_OPENING_NAME_RE = re.compile(r"(单开门|双开门|子母门|推拉门|移门|垭口)")
# 占位产品前缀：标题栏读不出图号时补的号（未编号 / 未编号-2 / 产品3 / ROW26 …）。
# ★ 2026-11-19：这类前缀**不代表产品**，有真总装图时应整组降级并入它，
#   否则界面会出现「未编号 · 总装图」压在「餐边柜 · 总装图」上（test.dwg 实测）。
_PLACEHOLDER_PREFIX_RE = re.compile(
    r"^(未编号|未命名|未识别|未知产品|产品\d+|ROW\d*|GEN-\d+)(-\d+)?$", re.I)


def _clean_material_name(node):
    """树里材料行的显示名「中文名(件号)（外购）」→ 落库干净名。"""
    nm = str((node or {}).get("name") or "").strip()
    pn = str((node or {}).get("part_no") or "").strip()
    if pn and ("(" + pn + ")") in nm:
        nm = nm.replace("(" + pn + ")", "")
    nm = nm.replace("（外购）", "").strip()
    if not nm:
        nm = str((node or {}).get("material") or pn or "").strip()
    return nm


def build_save_row(node, parts=None):
    """给树节点预生成可直接落库的 BOM 行（前端不再拼材料行/猜单位/清名字）。

    覆盖派生材料行、占位行和普通行；宿主的 `_host_key` 优先用树节点透传值，
    缺失时再到 `parts` 里按行键/件号/名称 + 同产品前缀反查。
    """
    n = node if isinstance(node, dict) else {}
    is_mat = (str(n.get("type") or "") == "material"
              or str(n.get("category") or "").strip() == "材料"
              or bool(n.get("_selfmat")))
    host = str(n.get("_mat_of") or n.get("parent") or "")
    host_key = str(n.get("_host_key") or "")
    if not host_key and host:
        _cand = [p for p in (parts or [])
                 if isinstance(p, dict) and str(p.get("category") or "") != "材料"
                 and (str(p.get("node_key") or "") == host
                      or str(p.get("part_no") or "") == host
                      or str(p.get("name") or "") == host)]
        _pf = str(n.get("product_prefix") or n.get("_prodPrefix") or "")
        if _pf:
            _same = [p for p in _cand if str(p.get("product_prefix") or "") == _pf]
            if _same:
                _cand = _same
        if _cand:
            _hit = next((p for p in _cand if str(p.get("name") or "") == host), _cand[0])
            host_key = str(_hit.get("node_key") or _hit.get("part_no")
                           or _hit.get("name") or host)
    host_key = host_key or host
    md = n.get("mat_detail") if isinstance(n.get("mat_detail"), dict) else {}
    uu = str(n.get("usage_unit") or md.get("usage_unit") or "")
    _qty = float(n.get("qty") or 0)
    _usage = float(n.get("usage") or 0)
    if _usage <= 0 and not is_mat:
        _usage = _qty
    # ★ 2026-11-25 用户口径「材料的用量就等于数量」：材料行的件数即耗量（m2/m/kg 都一样），
    #   两列同值；宿主件数已另存 `_host_qty`（biz_analysis_materials），不受此影响。
    # ★ 2026-12-01（用户实报「方管用量 0.0008 平方」）：管/棒/型材带明细栏下料长度时，
    #   用量是长度(m)，数量仍是明细表件数（1 件）；不能为了两列同值把数量也改成 2.022。
    _is_linear_cut = False
    try:
        _cut_v = float(n.get("cut_length") or n.get("cut_length_raw") or 0)
    except (TypeError, ValueError):
        _cut_v = 0.0
    if is_mat and (_cut_v > 0 or (str(n.get("usage_unit") or "") in ("m", "米")
                                  and _usage > 0)):
        _is_linear_cut = any(w in str(n.get("name") or n.get("part_type") or n.get("material") or "")
                            for w in ("管", "棒", "型材", "角钢", "钢缆"))
    if is_mat and _usage > 0 and not _is_linear_cut:
        _qty = _usage
    _bprocs = n.get("procs") if isinstance(n.get("procs"), (list, tuple)) else []
    _procs = []
    for x in _bprocs:
        if isinstance(x, dict):
            _nm = str(x.get("name") or "").strip()
            _tm = max(1, int(x.get("times") or 1) or 1)
        else:
            _nm = str(x or "").strip()
            _tm = 1
        if _nm:
            _procs.append({"name": _nm, "times": _tm})
    return {
        "name": _clean_material_name(n) if is_mat else str(n.get("name") or ""),
        "part_no": str(n.get("part_no") or ""),
        "spec": str(n.get("spec") or ""),
        "drawing_no": str(n.get("drawing_no") or ""),
        "sort_code": str(n.get("sort_code") or ""),
        "sort_name": str(n.get("sort_name") or ""),
        "note": str(n.get("note") or ""),
        "material": str(n.get("material") or ""),
        # ★ 2026-12-04：S料/R料 标签随行落库；漏在这里 → 页面保存一次就把名称后的标签抹掉。
        "material_tag": _mtag(n.get("material_tag")),
        "part_type": str(n.get("part_type") or ""),
        "_mat_disp": str(n.get("_mat_disp") or ""),
        "make_type": str(n.get("make_type") or "外购"),
        "category": str(n.get("category") or "材料"),
        "parent": host,
        "source": host,
        "erp_material_code": str(n.get("erp_material_code") or ""),
        "qty": round(_qty, 4),
        "usage": round(_usage, 4),
        "usage_unit": uu or ("" if is_mat else "个"),
        "unit": uu or ("" if is_mat else "个"),
        "purchase_unit": str(n.get("purchase_unit") or md.get("purchase_unit") or uu),
        "processes": [x["name"] for x in _procs],
        "procs": _procs,
        # ★ 2026-12-04：树表两列落库随行保存；加工制程属于本阶，投料制程只引用父阶制程。
        "process_routes": [str(x).strip() for x in (n.get("process_routes") or []) if str(x).strip()],
        "feed_route": str(n.get("feed_route") or "").strip(),
        "usage_locked": True,
        "_selfmat": True,
        "_mat_of": host,
        "_host_key": host_key,
        "_manually_hosted": True,
        "_from_template": str(n.get("_from_template") or ""),
        "_tpl_parent": str(n.get("_tpl_parent") or ""),
        "node_key": str(n.get("node_key") or ""),
    }


def _extra_dict(v):
    """extra_json 统一成 dict：DB 直读可能是 JSON 文本，接口/内存里是 dict。"""
    if isinstance(v, dict):
        return dict(v)
    if isinstance(v, str) and v.strip():
        try:
            x = json.loads(v)
            return x if isinstance(x, dict) else {}
        except (ValueError, TypeError):
            return {}
    if isinstance(v, (list, tuple)):
        try:
            x = dict(v)
            return x if isinstance(x, dict) else {}
        except (ValueError, TypeError):
            return {}
    return {}


# BOM 编辑前后逐字段对比的列清单（与页面 PART_COLS 顺序一致；level/procs/gap 不参与）
BOM_DIFF_FIELDS = (
    "name", "part_no", "drawing_no", "spec", "material", "part_type", "make_type",
    "qty", "usage", "usage_unit", "purchase_unit", "processes", "tech_requirement",
    "process_requirement", "note", "confirm", "parent", "erp_material_code",
    "sort_code", "sort_name", "mat", "labor", "subtotal",
    "net_l", "net_w", "net_h",
)


def diff_bom_rows(base, cur, fields=None):
    """对比编辑前后的 BOM 行，返回给「保存前确认」弹窗的差异清单。

    前端只把两份 rows 发来、把结果画出来；哪些行、哪一列变了、原值/新值
    全部由后端判定。工序数组按「·」拼成可读文本再比。
    """
    _fields = list(fields or BOM_DIFF_FIELDS)

    def _key(p):
        return str((p or {}).get("node_key") or (p or {}).get("part_no") or "")

    def _text(v):
        if isinstance(v, (list, tuple)):
            return "·".join(str(x) for x in v)
        return "" if v is None else str(v)

    _base = {}
    for p in (base or []):
        _base[_key(p)] = p
    out = []
    for p in (cur or []):
        b = _base.get(_key(p))
        for f in _fields:
            if f == "processes":
                ov = _text((b or {}).get(f)) if b else "（新增行）"
                nv = _text((p or {}).get(f))
                if ov != nv:
                    out.append({"part": str((p or {}).get("part_no") or ""),
                                "field": "工序", "old": ov, "new": nv})
                continue
            ov = _text((b or {}).get(f)) if b else "（新增行）"
            nv = _text((p or {}).get(f))
            if ov != nv:
                out.append({"part": str((p or {}).get("part_no") or ""),
                            "field": f, "old": ov, "new": nv})
    _cur_keys = {_key(p) for p in (cur or [])}
    for p in (base or []):
        if _key(p) not in _cur_keys:
            out.append({"part": str((p or {}).get("part_no") or ""),
                        "field": "（整行）", "old": "存在", "new": "已删除"})
    return out

from backend.bom_config import (
    CONFIG,
)

from backend.bom_gap import (
    _bought_match_key,
)

from backend.bom_master_data import (
    _cad_density_of,
    _norm_mat,
    _uc_bset,
    material_db,
    no_geom_measurement,
    parse_spec,
    usage_breakdown,
    waste_rate_for,
)

from backend.bom_process import (
    _norm_proc,
    proc_code_map,
    process_db,
)

from backend.bom_units import (
    _UNIT_DIM,
    norm_unit,
    unit_db,
    unit_label,
)


def _geom_gate(p, parent_unit=None):
    """几何量算准入判定（GMAS V1）——薄包装，委托 biz_geom_gate.geom_gate。"""
    from business_logic import biz_geom_gate as _gg
    return _gg.geom_gate(p, parent_unit=parent_unit)
def _resolve_material_row(p, mat_db, cand_keys=None):
    """按物料键选行：**原始 material 优先，正价优先**。

    SJ酒店1 / test002 实报：用户把物料选成「拉手」，物料库同时存在
    `09拉手`（价 0 的临时行）与 `拉手`（价 20）；`_bought_match_key` 先返回
    部件名 `09拉手`，旧逻辑只取第一个键 → 永远读价 0，界面一直报
    「缺物料单价」。这里把原始 material / 别名 / 候选键一起排队，优先取
    正价行，原始键命中的正价行再优先。纯查库，不猜价。
    返回 (row|None, key)。
    """
    raw = str(p.get("material") or "").strip()
    norm = _norm_mat(raw)
    keys = []
    for _k in (raw, norm, *(cand_keys or [])):
        _k = str(_k or "").strip()
        if _k and _k not in keys:
            keys.append(_k)
    _first = None
    _best = None
    rows = (getattr(mat_db, "rows", None) or {}) if mat_db else {}
    for _k in keys:
        _row = rows.get(_k)
        if not _row:
            continue
        if _first is None:
            _first = (_row, _k)
        try:
            _price = float(_row.get("price") or 0.0)
        except (TypeError, ValueError):
            _price = 0.0
        if _price > 0:
            _best = (_row, _k)
            if _k == raw:
                break           # 用户原样选的键有正价 → 最可信，直接定
    if _best:
        return _best
    if _first:
        return _first
    return None, (norm or raw or (keys[0] if keys else ""))


def _buy_gap_text(p, mat_db, qty=None, cand_keys=None):
    """外购件按件采购的缺口文案（2026-11-02 用户口径「单位是个，一比一，不存在提醒」）。

    ★ 2026-11-19 用户口径「1:1 换算的缺口提示都删掉，异常提示单独一列」：
      reason 只写**真实缺的东西**（未填材质 / 物料库无此行 / 库里有行但单价=0 /
      缺采购口径的用量），前面不再拼任何「外购件按件 1:1 采购…」口径说明 ——
      界面把 reason 原样渲染进「异常提示」列，采购口径留在 conv（Excel「换算说明」列）。
      单位本就同口径（用量单位==采购单位，或同为计数）时不再说「缺换算」：
      旧文案同一句里既写「1:1 无需换算」又写「缺 件→米 换算」，自相矛盾（用户实报：踢脚线）。
      这类行真正缺的是**该行的用量口径** —— 明细栏只给了件数，物料按米/张/根卖，
      于是报「缺 米 用量」；金额仍按 0 计并报缺口，绝不静默估价。
    返回 (reason, conv, usage_unit, purchase_unit)。
    """
    u = norm_unit(p.get("usage_unit") or p.get("unit") or "") or "piece"
    keys = []
    for _k in list(cand_keys or []):
        if _k and _k not in keys:
            keys.append(_k)
    _m0 = _norm_mat(p.get("material") or "")
    # ★ 2026-11-30（test002「拉手」补价后仍报缺）：候选键里部件名 `09拉手`
    #   的物料行价为 0，旧逻辑只看第一个命中的行 → 永远缺单价。统一交给
    #   _resolve_material_row：原始 material「拉手」有正价时优先用它。
    _mrow, _mkey = _resolve_material_row(p, mat_db, keys)
    if not _mrow:
        _mkey = _mkey or (_m0 or (keys[0] if keys else ""))
    _pu = norm_unit((_mrow or {}).get("purchase_unit") or "") \
        or norm_unit(p.get("purchase_unit") or "")
    _pu = _pu or u                       # 行上没标采购单位 → 与用量同口径（1:1）
    _ud, _pd = _UNIT_DIM.get(u), _UNIT_DIM.get(_pu)
    _u_disp = unit_label(u) or u or "个"
    _p_disp = unit_label(_pu) or _pu or _u_disp
    # 1:1 判定：单位相同 / 同为纯计数 / 换算因子就是 1
    _one2one = (u == _pu) or (_ud == "count" and _pd == "count")
    _has_conv = bool(_one2one)
    _f = None
    if not _one2one and _mrow:
        try:
            _f = unit_db().factor(_mkey, u, _pu)
            if _f is not None:
                _has_conv = True
                _one2one = abs(float(_f) - 1.0) < 1e-9
        except Exception:                                    # noqa: BLE001
            pass
    if _has_conv and _f is not None and abs(float(_f) - 1.0) >= 1e-9:
        _conv = "外购按%s计价（1%s=%g%s）" % (
            _p_disp, _p_disp, float(_f), _u_disp)
    elif _one2one:
        _conv = "外购按件计价（用量 %s / 采购 %s 同口径）" % (_u_disp, _p_disp)
    else:
        _conv = "外购按件计价（用量 %s / 采购 %s，缺换算）" % (_u_disp, _p_disp)
    # 真实缺什么：未填材质 → 库无此行 → 库行无单价 → （单位不同才）缺换算
    try:
        _price = float((_mrow or {}).get("price") or 0.0)
    except (TypeError, ValueError):
        _price = 0.0
    # ★ 2026-11-02 用户口径「需要显示中文」：拆单物料的库键就是 ERP 品号（纯数字），
    #   文案一律报「中文名（品号）」；键本身仍是计价口径，不动。
    _mdisp = ((_mrow or {}).get("name") or "").strip() if _mrow else ""
    _mdisp = ("%s（%s）" % (_mdisp, _mkey)) if (_mdisp and _mdisp != _mkey) else (_mkey or _mdisp)
    if not _m0 and not _mrow:
        _gap = "缺物料/单价（本行未填材质）"
    elif _mrow is None:
        _gap = "缺物料[%s]（物料库无此行）" % (_m0 or _mkey)
    elif _price <= 0:
        _gap = "缺物料[%s]单价（物料库为 0）" % _mdisp
    elif not _has_conv:
        _gap = "缺 件→%s 换算（物料[%s]按%s卖）" % (_p_disp, _mdisp, _p_disp)
    else:
        _gap = ""
    return _gap, _conv, u, _pu
def _rekey_purchased(p, mat_db):
    """外购标准件的物料键归位：材质牌号 → 按个数计价的物料键。

    螺丝/螺母/铆钉这类件模型常把 material 填成牌号（Q235），
    而它们实际按「个/盒」采购——用牌号会走重量口径，既算不出用量也会算错价。
    这里按部件名回物料库反查计数类物料，命中就改键；命中不了保持原样，
    由数据缺口如实上报（绝不猜价）。"""
    if p.get("make_type") != "外购":
        return p
    cur = str(p.get("material") or "")
    if _UNIT_DIM.get(mat_db.usage_unit_of(cur)) == "count":
        return p                                   # 已经是计数口径，不动
    key = mat_db.count_key_by_name(p.get("name", ""), p.get("part_no", ""))
    if key:
        p["material"] = key
    return p
def _dedup_assemblies(assemblies):
    """总装图识别出的子部件去脏去重。
    ★ 阶段二：正文见 business_logic.biz_bom_tree_build._dedup_assemblies（本函数为兼容入口）；CONFIG 以依赖注入传入。"""
    from business_logic.biz_bom_tree_build import _dedup_assemblies as _impl
    return _impl(assemblies, CONFIG)
def _guess_parent(p, assemblies):
    """模型漏填 parent 时，靠「部件图号前缀」把部件挂回正确的部件。
    ★ 阶段二：正文见 business_logic.biz_bom_tree_build._guess_parent（本函数为兼容入口）。"""
    from business_logic.biz_bom_tree_build import _guess_parent as _impl
    return _impl(p, assemblies)
def _parent_from_partno(part_no, assemblies):
    """按图号前缀把部件/子部件归到正确的部件下（图号推导层级）。
    ★ 阶段二：正文见 business_logic.biz_bom_tree_build._parent_from_partno（本函数为兼容入口）。"""
    from business_logic.biz_bom_tree_build import _parent_from_partno as _impl
    return _impl(part_no, assemblies)
def group_parts_by_assembly(parts, assemblies=None, all_assemblies=None):
    """把部件按「所属部件(source)」分组，供 build_tree 与分层BOM 共用，**单一事实来源**。
    ★ 阶段二：正文见 business_logic.biz_bom_tree_build.group_parts_by_assembly（本函数为兼容入口）；CONFIG 以依赖注入传入。"""
    from business_logic.biz_bom_tree_build import group_parts_by_assembly as _impl
    return _impl(parts, assemblies, all_assemblies, CONFIG)
def _compute_part_hierarchy(parts, assemblies=None):
    """计算每张部件在分层BOM 中的层级信息（level / parent / node_type）。
    ★ 阶段二：正文见 business_logic.biz_bom_tree_build._compute_part_hierarchy（本函数为兼容入口）；CONFIG 以依赖注入传入。"""
    from business_logic.biz_bom_tree_build import _compute_part_hierarchy as _impl
    return _impl(parts, assemblies, CONFIG)
def _enrich_parts_with_hierarchy(parts, assemblies=None):
    """给部件列表补上 level / parent / node_type（仅新增键）。返回新列表。
    ★ 阶段二：正文见 business_logic.biz_bom_tree_build._enrich_parts_with_hierarchy（本函数为兼容入口）；CONFIG 以依赖注入传入。"""
    from business_logic.biz_bom_tree_build import _enrich_parts_with_hierarchy as _impl
    return _impl(parts, assemblies, CONFIG)
def _assign_level_path(node, path):
    """给树的每个节点打上点分层级号（web 与 Excel 共用）。
    ★ 阶段二：正文见 business_logic.biz_bom_tree_build._assign_level_path（本函数为兼容入口）。"""
    from business_logic.biz_bom_tree_build import _assign_level_path as _impl
    return _impl(node, path)
def _uniq_material_node_keys(project):
    """材料行的内部行键在**整棵项目树**内唯一化（2026-10-30c）。

    背景：图号允许重复（用户 2026-10-29 口径「树形表里的图号可以重复」），
    行身份靠内部行键 node_key。但材料行的行键是按「宿主件号-M1」生成的：
    多产品里 5 个产品的顶板件号都叫「顶板」→ 各产品的材料行行键全叫「顶板-M1」，
    界面/导出按行键认行时金额、工序会串行（实测 WPDZ：顶板-M1/-M2 各出现 4 次）。

    这里只动 **category=材料** 的节点（派生材料行不落库，改键不影响部件对应关系），
    第 2/3 次出现补 #2/#3；部件的行键保持与部件表一致，不碰。
    同时避开部件已占用的行键（材料行键「X-M1」恰好撞上真部件「X-M1」时同样改名）。

    幂等：没有重复时什么都不改；重复行第二次跑也不会再加后缀。
    """
    nodes = []

    def _collect(node):
        for c in (node.get("children") or []):
            nodes.append(c)
            _collect(c)

    _collect(project)
    seen = {str(n.get("node_key") or "").strip() for n in nodes
            if str(n.get("category") or "").strip() != "材料"}
    seen.discard("")
    for n in nodes:
        if str(n.get("category") or "").strip() != "材料":
            continue
        k = str(n.get("node_key") or "").strip()
        if not k:
            continue
        if k in seen:
            _n = 2
            nk = "%s#%d" % (k, _n)
            while nk in seen:
                _n += 1
                nk = "%s#%d" % (k, _n)
            n["node_key"] = nk
            k = nk
        seen.add(k)
    return project
# ★ 2026-12-03：「BOM 加工费 = BOR 台账加工价 × 用量」的共享表（每次建树刷新）。
#   BOR 台账是工序明细的唯一真源，建树时只查一次，节点按 goods_key 命中即覆盖。
_BOR_UNITS = {}


def _bor_unit_of(*keys):
    for _k in keys:
        _k = str(_k or "").strip()
        if _k and _k in _BOR_UNITS:
            return float(_BOR_UNITS[_k])
    return None


def build_tree(parts, assemblies=None, product_name=None, project_name=None, derive=True):
    """建树：**项目（文件）→ 产品（一个总装图号=一个产品）→ 上层部件 → 子部件**。

    2026-10-12 用户口径：整体文件是「项目」，每个总装图号对应一个产品
    （例：双板立柱 FBSA2A2400 是一个产品，双板立柱-左/-右/-双边 是它下面的部件）。
    parts/assemblies 在 CAD 多产品解析时都打了 product_prefix / product_name 标签，
    按此前缀把部件分成 N 组、各组单独建一棵产品树，统一挂到「项目」根下；
    没有前缀标签的数据（vlm/bom 单产品）整批归一组，产品名用调用方传入的
    product_name，老数据行为不变。

    树：项目 → 产品(可多个) → 上层部件(可嵌套) → … → 子部件(叶子)。
    每个节点的用量/成本由子节点累加；项目根的金额 = 各产品累加。

    project_name —— 项目根名（= 图纸文件名）。缺省回退 product_name，再缺省「项目」。"""
    parts = list(parts or [])
    assemblies = list(assemblies or [])
    # ★ 2026-11-26（用户口径「外购材料得改成叫材料，不是选部件而是选材料，
    #   在解析的时候就一次性改好」）：建树与页面展示也走同一份身份判定。
    #   采购叶子行 = 材料；有子行的外购装配件、自制件、派生 _selfmat 行都不动。
    try:
        from common.bom_identity import promote_bought_leaf_materials as _promote_buy_mat
        _n_buy_mat = _promote_buy_mat(parts)
        if _n_buy_mat:
            print("[BOM身份] 建树：采购叶子行统一为材料 %d 行" % _n_buy_mat, flush=True)
    except Exception as _pbm_e:                               # noqa: BLE001
        print("[BOM身份] 建树材料化跳过（%r）" % (_pbm_e,), flush=True)
    # ---------- 2026-11-05 兼容性补丁：node_key 全局唯一化 ----------
    #   用户口径：「图号允许重复，按文件绑定。建树按 parent/parent_key 层级来，不靠图号唯一。」
    #   背景：15 处 node_key 生成都回退到 part_no，当不同文件/同文件里同图号出现多次时
    #   by_key 字典后写覆盖前写 → 工序回填丢行、建树丢节点。
    #   修复：parts + assemblies 合并扫描，重复 node_key 的后续行加 #2/#3 后缀。
    #   与已有的 _uniq_material_node_keys 同口径，但覆盖**所有**类型（部件/材料）。
    #   part_no（图号）本身不动，用户界面看到的图号还是原来的（允许重复）。
    def _uniq_all_node_keys(_parts, _assemblies):
        _seen = {}
        for _row in list(_assemblies) + list(_parts):
            _orig = str(_row.get("node_key") or "").strip()
            if not _orig:
                continue
            if _orig in _seen:
                _n = _seen[_orig] + 1
                while True:
                    _nk = f"{_orig}#{_n}"
                    if _nk not in _seen:
                        break
                    _n += 1
                _row["node_key"] = _nk
                _seen[_orig] = _n
                _seen[_nk] = 1
            else:
                _seen[_orig] = 1
    _uniq_all_node_keys(parts, assemblies)
    # ★ 2026-12-03（用户口径「得完全相同，BOM 数据和 BOR 数据有共用关系和唯一键对应」）：
    #   台账（BOR）是工序明细的唯一真源。同一 goods_key 在台账有行时，节点加工费
    #   = 台账单位加工价 × 用量，不再按规则工序另算一套 —— 两边数字因此必然相同。
    _bor_units = {}
    _pn_key = str(project_name or "").strip()
    if _pn_key:
        try:
            from business_logic.biz_bor_store import unit_amount_map as _uam
            _bor_units = _uam(_pn_key) or {}
        except Exception as _bu_e:                            # noqa: BLE001
            print("[BOR] 台账加工价读取跳过（%r）" % (_bu_e,), flush=True)
    # 模块级共享（嵌套的 _make_leaf/build_asm 都从这里取，不再各自闭包）
    _BOR_UNITS.clear()
    _BOR_UNITS.update(_bor_units)

    # ---- 按总装图号(product_prefix)分组：一个图号 = 一个产品 ----
    groups, order = {}, []

    def _grp(pf, pn):
        key = pf or pn or "__NOPREFIX__"
        if key not in groups:
            groups[key] = {"prefix": pf, "name": pn, "parts": [], "assemblies": []}
            order.append(key)
        elif pn and not groups[key]["name"]:
            groups[key]["name"] = pn
        return groups[key]

    for p in parts:
        # ★ 2026-10-29：product_prefix 兜底读 product（图框几何补强路径只写 product 漏写
        #   product_prefix → 部件全进 __NOPREFIX__ 被归到第一个产品）。assembly 同理。
        _pf = str(p.get("product_prefix") or p.get("product") or "").strip()
        _grp(_pf,
             str(p.get("product_name") or "").strip())["parts"].append(p)
    for a in assemblies:
        _pf = str(a.get("product_prefix") or a.get("product") or "").strip()
        _grp(_pf,
             str(a.get("product_name") or "").strip())["assemblies"].append(a)
    # ★ 2026-10-26（门单口径，实测无锡26040271混油门单）：无图号前缀的单组里，
    #   顶层「洞口级装配」（单开门/双开门/移门/垭口…且带子树）应各自升格为产品
    #   （= 总装图），而不是被折进一个以文件名命名的「总装图」包装节点、洞口降为部件。
    #   用户口径：二层主卧单开门才是总装图。判据（三重保险，防柜体误入）：
    #   ① 仅当整批无 product_prefix（有图号前缀的走原分组，不受影响）；
    #   ② 顶层祖先名命中洞口词；
    #   ③ 至少一个洞口子树 ≥2 行（真装配，排除孤零零一个空叶子名）。
    if order == ["__NOPREFIX__"]:
        _g0 = groups["__NOPREFIX__"]
        _rows = ([("parts", r) for r in (_g0.get("parts") or [])]
                 + [("assemblies", a) for a in (_g0.get("assemblies") or [])])
        _par = {}
        for _kind, _r in _rows:
            _nm = str(_r.get("name") or "").strip()
            if _nm and _nm not in _par:
                _par[_nm] = str(_r.get("parent") or "").strip()

        def _top_of(nm):
            _seen = set()
            _cur = nm
            while (_cur and _cur in _par and _par[_cur]
                   and _par[_cur] != _cur and _cur not in _seen):
                _seen.add(_cur)
                _cur = _par[_cur]
            return _cur

        _open_tops = {}
        for _kind, _r in _rows:
            _t = _top_of(str(_r.get("name") or "").strip())
            if _t and _OPENING_NAME_RE.search(_t):
                _open_tops.setdefault(_t, []).append((_kind, _r))
        if _open_tops and any(len(v) >= 2 for v in _open_tops.values()):
            _claimed = set()
            for _t, _items in _open_tops.items():
                if len(_items) < 2:
                    # 孤行洞口：仅当它是无规格占位行（VLM 未展开的洞口，如「二层次卧
                    # 单开门」）才升格为产品；带规格的是真部件（如「雷拓移门」），留原组。
                    _only = _items[0][1]
                    if str(_only.get("spec") or "").strip():
                        continue
                    _items = [("assemblies", _only)]   # 占位行按部件口挂，避免产品名下重名部件
                groups[_t] = {"prefix": "", "name": _t,
                              "parts": [r for k, r in _items if k == "parts"],
                              "assemblies": [r for k, r in _items if k == "assemblies"]}
                order.append(_t)
                _claimed.update(id(r) for _, r in _items)
            _g0["parts"] = [r for r in (_g0.get("parts") or []) if id(r) not in _claimed]
            _g0["assemblies"] = [r for r in (_g0.get("assemblies") or [])
                                 if id(r) not in _claimed]
            if not (_g0["parts"] or _g0["assemblies"]):
                groups.pop("__NOPREFIX__")
                order.remove("__NOPREFIX__")
            print("[bom_tree] 门单口径：%d 个洞口装配升格为产品（总装）：%s"
                  % (sum(1 for k in order if k != "__NOPREFIX__"),
                     "、".join(k for k in order if k != "__NOPREFIX__")))
    # 单产品兜底：整批没有任何前缀标签 → 只有一个组，产品名用调用方给的；
    # 调用方没给时，从「根装配件」（parent 为空的装配件）推导 —— 该根装配件就是
    # 总装图/产品本身（例：二层次卧床头柜 parent='' → 它就是产品，不应被折进以
    # 文件名命名的包装节点、自己反而降成「部件自制图纸」）。
    if order == ["__NOPREFIX__"]:
        _g0 = groups["__NOPREFIX__"]
        _rootname = ""
        _roots = [a for a in (_g0.get("assemblies") or [])
                  if (not str(a.get("parent") or "").strip())
                  and str(a.get("name") or "").strip()]
        if len(_roots) == 1:
            _rootname = str(_roots[0].get("name") or "").strip()
        _nm = (str(product_name or "").strip()
               or _rootname
               or str(_g0.get("name") or "").strip())
        # 兜底名不能是内部键名 —— 界面会直接显示「__NOPREFIX__ 总装图」这种鬼东西
        groups["__NOPREFIX__"]["name"] = _nm if _nm and _nm != "__NOPREFIX__" else ""
    # ★ 2026-10-20 修复「凭空多出一个总装图」：
    #   多产品图纸里若**少数几行**没打上 product_prefix（材料行 _root 为空、
    #   parent 又是中文名时会发生，见 biz_cad_recognize._prod_prefix_of），
    #   它们会自成 __NOPREFIX__ 组；旧代码随后给该组套上 product_name(=图纸文件名)，
    #   于是界面上多出一个名为「<文件名>」的总装图产品 —— 它不对应任何真实图纸，
    #   既删不掉也解释不通。
    #   正确口径：缺标签的行**不是独立产品**，要按图号前缀就近归到已有产品上；
    #   只有「真·单产品」（别无他组）时才允许用调用方给的产品名。
    elif "__NOPREFIX__" in groups and len(order) > 1 and any(
            str(groups[k].get("prefix") or "").strip()
            and not _PLACEHOLDER_PREFIX_RE.match(str(groups[k].get("prefix")).strip())
            for k in order):
        # ★ 2026-11-19（用户口径「餐边柜才是总装图」）：只有**真前缀产品**才配当宿主。
        #   旧逻辑把无前缀组一律塞给「唯一非空前缀」——test.dwg 那个唯一前缀恰好是
        #   占位号「未编号」，于是 26 行自制件全被并进占位产品，真总装图「餐边柜」
        #   反被判成它的下级。这里加「存在真前缀」的前提 + 下面 _prefs 过滤占位前缀：
        #   全是占位/无前缀时跳过本段，交给后面的「占位组并入真总装图」处理。
        _orphan = groups.pop("__NOPREFIX__")
        order.remove("__NOPREFIX__")
        # 逐行推断归属：用「该行图号/父件/名称」去撞每个真实产品的图号前缀，
        # 谁的前缀最长就归谁（FBSA2A24001-1-Q-M1 → FBSA2A24001）。
        # 不能一律塞进行数最多的那组 —— 那会把「双板立柱-右」的材料行
        # 错挂到「双板立柱-左」，金额与层级跟着错位。
        _prefs = sorted([str(groups[k].get("prefix") or "") for k in order
                         if groups[k].get("prefix")
                         and not _PLACEHOLDER_PREFIX_RE.match(
                             str(groups[k].get("prefix") or "").strip())],
                        key=len, reverse=True)
        _fallback = max(order, key=lambda k: (len(groups[k]["parts"])
                                              + len(groups[k]["assemblies"])))
        _moved = {}
        for _o in _orphan["parts"] + _orphan["assemblies"]:
            _hay = " ".join(str(_o.get(_f) or "") for _f in
                            ("part_no", "drawing_no", "parent", "source", "name"))
            _hit = next((_p for _p in _prefs if _p and _p in _hay), "")
            _k = _hit if _hit in groups else _fallback
            _pf, _pn = str(groups[_k].get("prefix") or ""), str(groups[_k].get("name") or "")
            _o["product_prefix"] = _pf
            _o["product_name"] = _pn
            if "parts" in _orphan and _o in _orphan["parts"]:
                groups[_k]["parts"].append(_o)
            else:
                groups[_k]["assemblies"].append(_o)
            _moved[_pn or _pf] = _moved.get(_pn or _pf, 0) + 1
        print("[bom_tree] 无产品前缀的 %d 行已按图号归入已有产品（不单列为产品，"
              "避免凭空多出总装图）：%s"
              % (sum(_moved.values()),
                 "、".join("%s %d 行" % (k, v) for k, v in _moved.items())))
    # ★ 2026-11-19（用户口径「餐边柜才是总装图」）：
    #   实测 test.dwg 的产品树里有两行产品级：「未编号 · 总装图（ROW26 门套横板）」压在上面，
    #   真总装图「K03QQ3818下 K03QQ3819上 / 餐边柜」反被判成它的下级。根因：门套横板那张
    #   图框标题栏是空的 → 补号成占位前缀「未编号」，于是自成一组 = 第二个产品。
    #   口径：**占位前缀组不是产品**，整组降级并入唯一真总装图，其根装配改挂真产品根下
    #   → 界面上只剩「餐边柜 · 总装图」，门套横板变成它下面的「部件自制图纸」。
    #   只在「恰好 1 个真产品组」时动手；多产品图纸（真前缀 ≥2）完全不受影响。
    if len(order) > 1:
        _real_pk = [k for k in order
                    if str(groups[k].get("prefix") or "").strip()
                    and not _PLACEHOLDER_PREFIX_RE.match(
                        str(groups[k].get("prefix") or "").strip())]
        if len(_real_pk) == 1:
            _host = _real_pk[0]
            _host_root = ""
            for _a in (groups[_host].get("assemblies") or []):
                if not str(_a.get("parent") or "").strip() and str(_a.get("name") or "").strip():
                    _host_root = str(_a.get("name")).strip()
                    break
            _ph_moved = []
            for _k in list(order):
                if _k == _host or _k == "__NOPREFIX__":
                    continue
                _pfx = str(groups[_k].get("prefix") or "").strip()
                if not _pfx or not _PLACEHOLDER_PREFIX_RE.match(_pfx):
                    continue
                _g = groups.pop(_k)
                order.remove(_k)
                _host_pf = str(groups[_host].get("prefix") or "")
                _host_pn = str(groups[_host].get("name") or "")
                for _a in (_g.get("assemblies") or []):
                    if not str(_a.get("parent") or "").strip() and _host_root:
                        _a["parent"] = _host_root        # 降级成真总装图下的部件
                    _a["product_prefix"] = _host_pf
                    _a["product_name"] = _host_pn
                for _p in (_g.get("parts") or []):
                    _p["product_prefix"] = _host_pf
                    _p["product_name"] = _host_pn
                groups[_host]["parts"].extend(_g.get("parts") or [])
                groups[_host]["assemblies"].extend(_g.get("assemblies") or [])
                _ph_moved.append(_pfx)
            if _ph_moved:
                print("[bom_tree] 占位前缀组 %s 不是产品 → 整组并入真总装图「%s」"
                      % ("、".join(_ph_moved), groups[_host].get("name") or _host))
    # ---- 项目根（整体文件=项目）----
    _proj = str(project_name or product_name or "").strip() or "项目"
    project = {"name": _proj, "type": "project", "children": [],
               "mat": 0.0, "labor": 0.0, "hours": 0.0, "qty": 1,
               "w_net": 0.0, "w_gross": 0.0, "w_basis": 0.0, "detail": ""}
    def _group_root_make_type(g):
        """该组是「自制产品」还是「外购成品」，决定顶层节点类型与要不要展开子件。

        ★ 2026-10-12 修复误判（实测 FBSA2A24001/05/06 三个双板立柱变体全被误判成
           『套筒/304材料 外购成品』，立柱板1 整棵消失）：
           旧逻辑取「第一个 parent=='' 的子件」的 make_type。但根产品被剔除以免重复节点后，
           它的直接子件（立柱板1/夹具主体/套筒…）都成了顶层，而 套筒 之类外购子件
           make_type=外购、又可能排在前面 → 整个自制产品被误判成外购成品、子件全丢。
           根因：产品类型该由【根总装图自身】决定，不是随便一个子件。
           判定改为：组里【除占位行外】没有任何真实子件(部件) → 才是买来的成品
           （总装图无明细、不展开）；否则必含要展开的部件 → 自制产品。"""
        _pref = str(g.get("prefix") or "").strip()
        # 组里除占位外没有任何真实子件 → 才能判「买来即用、不展开」
        _real = [p for p in (g.get("parts") or [])
                 if not p.get("_buy_placeholder")]
        _has_placeholder = any(p.get("_buy_placeholder") for p in (g.get("parts") or []))
        # 先看根装配（part_no==前缀）自身 make_type —— 总装图是否自制一眼可知
        for a in (g.get("assemblies") or []):
            if str(a.get("part_no") or "").strip() == _pref:
                _mt = str(a.get("make_type") or "").strip()
                # ★ 2026-11-19：外购只在「真的没有可展开子件」时成立。
                #   旧逻辑只要根总装被标外购就整组换成一个 0 价外购节点 ——
                #   VLM 把含 60 个真实子件的总装随手标「外购」时，整棵 BOM 会当场消失。
                if _mt and ("外购" in _mt or _mt.lower() == "purchased") and not _real:
                    return "外购"
                if _mt and ("自制" in _mt or _mt.lower() in ("self", "selfmade")):
                    return "自制"
        # ★ 2026-11-19：占位行（明确按外购建档）优先；完全读不到明细时按「自制」，
        #   不再把「没读到」当成「没有」—— 否则缺明细的自制产品整棵子件静默消失。
        if not _real and not (g.get("assemblies") or []):
            return "外购" if _has_placeholder else "自制"
        return "自制"

    def _group_root_part(g):
        """取该组根部件（parent 为空且图号==前缀）；找不到回退首个 parent 为空的行。"""
        _pref = str(g.get("prefix") or "").strip()
        for p in g["parts"]:
            if (not str(p.get("parent") or "").strip()) and \
               str(p.get("part_no") or p.get("drawing_no") or "").strip() == _pref:
                return p
        for p in g["parts"]:
            if not str(p.get("parent") or "").strip():
                return p
        return None

    def _build_purchased_node(p):
        """外购成品：单件采购、无子件，直接以该外购部件行为顶层节点（不再向下展开、
        不再套一层产品→部件），与用户口径「总装图但无明细表 = 买来的成品，下面没任何东西」一致。

        ★ 2026-10-14：外购成品也要计价。旧版直接读 p.get("mat")——该字段在这条路径上
        从未被算过（make_leaf 不经过），恒为 0，物料库明明有价也显示 0（扶手管 700 元/根
        就是这么漏掉的）。现在与 make_leaf 外购分支同口径：物料库有「元/采购单位」单价
        且有显式换算因子（计数类或形态类采购单位）→ 按采购形态计价；否则记 0 +
        mat_detail 报缺（不静默估价）。"""
        _mat = float(p.get("mat") or 0)
        _md = dict(p.get("mat_detail") or {})
        try:
            _mat_db = material_db()
            _m = _norm_mat(p.get("material", ""))
            _udb = unit_db()
            _bq = float(p.get("qty") or 1)
            # ★ 2026-10-14b：与 make_leaf 外购分支同口径 —— **先按型号码**匹配物料库
            #   （扶手管 → "FJKA24103扶手管" 700 元/根），取不到再退回材质牌号。
            #   只用 material 查库时，material 为空的外购成品（扶手管）恒不命中 → 700 元照漏。
            _cands, _hit = [], False
            for _k in (_bought_match_key(p, _mat_db.rows), _m):
                if _k and _k not in _cands:
                    _cands.append(_k)
            for _mk in _cands:
                _mrow = _mat_db.rows.get(_mk)
                if not _mrow:
                    continue
                _price = float(_mrow.get("price", 0.0) or 0.0)
                _pu = norm_unit(_mrow.get("purchase_unit") or "") or "piece"
                _f = _udb.factor(_mk, "piece", _pu)
                if _price > 0 and _f and (_UNIT_DIM.get(_pu) == "count"
                                          or _UNIT_DIM.get(_pu) is None):
                    _need = _bq / _f
                    _ru = _udb.round_up(_mk, "piece", _pu)
                    _buy = math.ceil(_need - 1e-9) if _ru else _need
                    _mat = _price * _buy
                    _md = {"material": _mk, "usage_unit": (p.get("usage_unit") or "piece"), "purchase_unit": _pu,
                           "usage": _bq, "price": _price, "factor": _f,
                           "conv": f"外购成品按采购形态计价（物料库 {_price:g} 元/{unit_label(_pu) or _pu}）",
                           "round_up": _ru, "ok": True, "reason": "",
                           "cost": _mat, "need_qty": _need, "buy_qty": _buy}
                    _hit = True
                    break
            if not _hit:
                # ★ 2026-11-02：缺口文案统一走 _buy_gap_text —— 单位是「个」、用量/采购
                #   1:1 时只报「缺单价」，不再拼 G3 术语和重复前缀（用户实报见 make_leaf 同段）。
                _gg2 = _geom_gate(p)
                _reason2, _conv2, _u2, _pu2 = _buy_gap_text(
                    p, _mat_db, qty=_bq, cand_keys=_cands)
                _md = {"material": p.get("material", ""), "usage_unit": _u2,
                       "purchase_unit": _pu2, "usage": _bq,
                       "price": 0.0, "factor": None,
                       "conv": _conv2,
                       "round_up": 0, "ok": False,
                       "reason": _reason2,
                       "geom_gate": _gg2["code"],
                       "cost": 0.0, "need_qty": None, "buy_qty": None}
        except Exception:                                          # noqa: BLE001
            pass
        return {
            "name": str(p.get("name") or p.get("part_no") or p.get("drawing_no") or "外购成品"),
            "type": "外购成品",
            # ★ 2026-11-14 部件号只取部件号：旧写法用 drawing_no 顶替，
            #   会让采购/ERP 匹配拿到一个「图纸图号」当部件号（两者语义不同）。
            #   真部件号缺失 → 留空，交给外购占位/缺口处理。
            "part_no": str(p.get("part_no") or "").strip(),
            # ★ 2026-11-14：外购成品同样带来源图号（图号列只认该字段；缺号留空）
            "drawing_no": str(p.get("drawing_no") or "").strip(),
            "node_key": str(p.get("node_key") or p.get("part_no")
                             or p.get("drawing_no") or "").strip(),
            "category": str(p.get("category") or "部件"),
            "make_type": "外购",
            "qty": p.get("qty") or 1,
            "usage": float(p.get("qty") or 1), "usage_unit": (p.get("usage_unit") or "个"),
            "mat": _mat,
            "labor": float(p.get("labor") or 0),
            "hours": float(p.get("hours") or 0),
            "w_net": float(p.get("w_net") or 0),
            "w_gross": float(p.get("w_gross") or 0),
            "w_basis": float(p.get("w_basis") or 0),
            "material": p.get("material") or "",
            "spec": p.get("spec") or "",
            "shape": p.get("shape") or "",
            "detail": p.get("detail") or "",
            "mat_detail": _md,
            "formula": p.get("formula") or "",
            # 图片 BOM 的 AI 估算尺寸随行透传：树节点若丢掉 _ai_image_bom，
            # record() 对材料行重算 net_dims 时又会按「材料一律 0」抹掉尺寸。
            "_ai_image_bom": bool(p.get("_ai_image_bom")),
            "ai_dims": p.get("ai_dims"),
            "_estimated": bool(p.get("_estimated")),
            "net_src": p.get("net_src") or "",
            "net_l": p.get("net_l"),
            "net_w": p.get("net_w"),
            "net_h": p.get("net_h"),
            "children": [],
            "product_prefix": str(p.get("product_prefix") or "").strip(),
        }

    for key in order:
        g = groups[key]
        # ★ 2026-10-20：产品名的回退链里**绝不能出现内部键名 __NOPREFIX__** ——
        #   旧代码写的是 `g["name"] or key`，于是整批都没前缀标签时产品名变成
        #   「__NOPREFIX__」，界面上直接显示给用户。现在退到项目名（=图纸文件名），
        #   再退空串由 _build_product_tree 走 CONFIG 兜底。
        _gname = (str(g.get("name") or "").strip()
                  # ★ 2026-11-20（用户口径「餐边柜是产品那一级」）：单产品图纸的产品行
                  #   必须用标题栏产品名「餐边柜」，而不是图号「K03QQ3818下 K03QQ3819上」。
                  #   旧链 g['name'] 为空时直接退到图号 → 界面产品行显示图号、规格空白，
                  #   真产品名「餐边柜」掉到第二层。多产品图纸不受影响（仍按各组名称/图号）。
                  or (str(product_name or "").strip() if len(order) == 1 else "")
                  or str(g.get("prefix") or "").strip()
                  or ("" if key == "__NOPREFIX__" else key)
                  or _proj)
        prod = _build_product_tree(g["parts"], (g["assemblies"] or None),
                                   product_name=_gname,
                                   all_assemblies=assemblies,
                                   derive=derive)
        # 产品节点带上总装图号（前缀），界面/导出可显示「双板立柱(FBSA2A2400)」
        prod["product_prefix"] = g["prefix"] or ""
        # ★ 2026-10-12：产品行图号列 = 总装图号（前缀），Excel 里产品行也能直接对应
        prod.setdefault("part_no", g["prefix"] or "")
        prod.setdefault("drawing_no", g["prefix"] or "")
        # ★ 外购成品（2026-10-12）：model_tree 根是总装图、却 make_type==外购
        #   （总装图但无明细表 → 买来的成品，不再向下展开），且没有任何上级对应图纸，
        #   则它不是「自制产品」，直接以该外购部件行为顶层节点（type=外购成品）：
        #   仍挂项目下、仍计入项目金额，但不计入 product_count（自制产品数），下方无任何子件。
        if _group_root_make_type(g) == "外购":
            _rp = _group_root_part(g)
            if _rp is not None:
                prod = _build_purchased_node(_rp)
            else:
                prod["type"] = "外购成品"
                prod["make_type"] = "外购"
        project["children"].append(prod)
        project["mat"] += float(prod.get("mat") or 0.0)
        project["labor"] += float(prod.get("labor") or 0.0)
        project["hours"] += float(prod.get("hours") or 0.0)
        project["w_net"] += float(prod.get("w_net") or 0.0)
        project["w_gross"] += float(prod.get("w_gross") or 0.0)
        project["w_basis"] += float(prod.get("w_basis") or 0.0)
    project["multi_product"] = len(order) > 1
    project["product_count"] = sum(1 for c in project["children"]
                                   if c.get("type") == "product")
    project["cost"] = cost_summary(project)
    # ★ 2026-10-30c：材料行内部行键全局唯一化（图号仍可重复；见函数注释）
    _uniq_material_node_keys(project)
    # ★ 2026-10-12：统一打点分层级号，web 与 Excel 共用（单一事实来源）
    _assign_level_path(project, "1")
    return project
def _build_product_tree(parts, assemblies=None, product_name=None, all_assemblies=None,
                        derive=True):
    """建**单个产品**的树：支持『部件套部件』的多层递归结构。

    product_name —— 产品节点名。2026-10-09 新增：以前根节点**硬取 CONFIG["product_name"]**，
        cad 模式又从不回写它，于是任何 DWG 解析出来的产品都叫上一次残留的那个名字
        （默认值 SBF-STR-1400QK 是 demo 时代的样例产品），跟当前图纸毫无关系；
        一旦图纸里恰好有同号部件，界面上就会出现两个一样的名字。
        现在由调用方显式传入（各模式从自己的解析结果里推），缺省才回退 CONFIG。

    输入：
      parts      —— 扁平的部件列表，每个部件用 source/parent 指向其直属部件(组件)。
      assemblies —— 各总装/部件图识别出的子部件清单，每项可带 parent(上层部件代号)，
                    实现跨页合并后串成真正的多层树（部件可含子部件，而非固定三层）。
    树：产品 → 上层部件(可嵌套) → … → 子部件(叶子)。每个节点的用量/成本由子节点累加。"""
    # ★ 部件清单**必须先浅拷贝**再用（2026-10-10）：
    #   下面「部件名唯一化」会**就地改写** a["name"]（重名加 #2 / 加 (图号) 后缀）。
    #   多产品模式会用同一份 assemblies 连调 build_tree 十几遍（总树一次 + 每个产品一次），
    #   不拷贝的话第一遍改过的名字会带到后面每一遍 —— 界面上就出现「立柱板1#1」
    #   「夹具主体(FBSA2A24006)」这种凭空多出来的后缀。
    if assemblies:
        assemblies = [dict(a) for a in assemblies]
    # ★ 2026-11-20（用户实报「层级标注错误，应该 1.1、1.2…都在下柜下面」）：
    #   块引用统计出来的整柜通用件（牙/栓/堵孔件）在识别层没有归属证据，只能挂产品级；
    #   建树是展示与导出的**唯一入口**，在这里把它们下沉到产品内第一个装配组（主柜体），
    #   历史落库数据不必重写。先拷贝再改：build_tree 一轮会连建十几个产品的树。
    try:
        parts = [{**p} for p in (parts or [])]
        from business_logic.biz_bom_tree_build import _sink_orphan_block_stats_to_main_asm
        _sink_orphan_block_stats_to_main_asm(parts, assemblies, product_name, None)
    except Exception as _sink_e:                             # noqa: BLE001
        print("[warn] 块引用孤立件下沉失败（不影响建树）：%s: %s"
              % (type(_sink_e).__name__, _sink_e))
    # ★ 2026-10-19 用户口径（BOM 原理：部件自制是由材料加工而成）——
    #   ① 部件自制节点必须在底层下挂「材质材料」行（没有就按部件 材质+规格 补一行，
    #      材质未知 → 「待补材质」行，0 价 + 缺口上报，沿用「不许不挂」铁律）；
    #   ② 部件节点上显式挂的工序（激光切割/钻孔/折弯/去毛刺/表面处理…）移挂到对应
    #      材质材料行 —— 材料经这些工序才变成部件，加工费随材料行走，不重不漏；
    #   ③ 没显式工序的部件不动（「组装×直属部件数」兜底仍挂部件节点，历史口径不变）。
    #   必须放在 group_parts_by_assembly 之前：补出的材料行要参与归组建树；
    #   assemblies 用的是本函数私有浅拷贝，不影响调用方原始部件清单（幂等可重入）。
    #   cad / vlm / img / genbom 全部模式建树都经过本函数 → 一处改动全模式生效。
    # ★ 2026-10-29 部件结构模板展开（先于材质分层 / 分析材料派生）：
    #   图纸与 AI 都给不出下阶时，用「部件名 + 模板名称」匹配《部件结构模板》表，
    #   把下阶的**物料与结构**复制进 BOM 树（中间节点 → 部件，叶子 → 材料行），
    #   之后才由既有的几何 / 用量口径算量。
    #   放在这一步的理由：复制的材料行带 _mat_of/_selfmat 标记 → 后续「部件自制材质分层」
    #   与「分析材料派生」都会认得它、不会再给同一部件补一条重复的基材行（不重复计价）。
    #   模板库读不到 / 任何异常 → 原样跳过，解析链路照常走（绝不阻断）。
    # ★ 2026-10-30（用户口径：「数据都在数据库里了，为啥每次都重新计算一遍」）：
    #   下面三段派生（模板展开 / 材质分层 / 分析材料）都是「给定 parts+assemblies
    #   → 确定性输出」，但历史上**每次调用都从零跑**。首页一打开（/api/history）
    #   就对每张图纸每个产品各跑一遍 → 控制台刷屏、切页卡顿。
    #   现改为走 derive_cache：同输入 + 同库世代直接复用，日志不再重刷。
    #   失效条件是硬的：物料库 reset / 模板重新载入 / 费用与用量配置变化 →
    #   世代号或配置指纹变化 → 立即不命中（不会拿旧单价算新账）。
    def _derive_layers(_parts, _asms):
        """跑三段派生，返回 (parts, assemblies, cacheable)。

        cacheable=False = 有依赖库读不到（降级跑了），这份结果不能进缓存 ——
        否则库恢复后仍然拿「没有模板 / 没有材料行」的旧结果，错到下次世代变化为止。
        """
        _p, _a = _parts, _asms
        _ok = True
        # ★ 2026-11-16 删除：部件结构模板展开（expand_by_template_safe）。
        #   用户口径「页面 + 解析补下阶一起删」→ 图纸与 AI 没给的下阶物料/结构
        #   不再由模板库按部件名补出，模板表与其模块一并下线。
        #   下方「分析材料派生」仍然保留（它不依赖模板）。
        # ★ 2026-10-30c：部件级材质行已并入 derive（见 _derive_asm_material_rows），
        #   主链路不再单独调 attach_selfmade_material_layer（单一产行器 = derive）。
        # ★ 2026-10-28「分析材料」派生（材料子件）—— 用户实报「混油门单没产生对应材料的子件」。
        #   derive_analysis_materials 原只在 biz_pdf_pipeline 落库**之后**跑一次（line ~754），
        #   派生出的 基材/封边条/油漆 材料行**没落库** → 界面从 DB 重建树时材料子件全丢。
        #   这里在建树层再跑一遍（幂等：已有 _mat_of 材料行的部件自动跳过），保证任何入口建树
        #   （解析展示 / 重载 / 导出 / ERP 复核）都带材料子件，与 attach_selfmade_material_layer
        #   双漏斗互补（那条管「部件带显式工序→材质材料行」，这条管「自制板件→基材/封边/漆」）。
        #   用 dict(+extra_json) 拷贝：derive 会就地清部件端工序（移挂基材行），不能污染调用方原件。
        try:
            from business_logic.biz_analysis_materials import derive_analysis_materials_safe
            _dcopy = [{**p, "extra_json": _extra_dict(p.get("extra_json"))} for p in (_p or [])]
            _dout, _dasms = derive_analysis_materials_safe(
                _dcopy, _a, CONFIG, product_name=(product_name or ""),
                mdb=material_db(), log=None)
            if _dout:
                _p = _dout
            if _dasms:
                _a = _dasms
        except Exception as _dam_e:                   # noqa: BLE001
            _ok = False
            print(f"[warn] 分析材料派生失败（不阻断建树）：{type(_dam_e).__name__}: {_dam_e}")
        return _p, _a, _ok

    # 输入先深拷贝一份交给派生（派生会就地改写部件；缓存的进出一律是独立副本，
    # derive_cache 内部再做一次深拷贝，双保险不会串味）。
    _in_parts = [{**p, "extra_json": _extra_dict(p.get("extra_json"))} for p in (parts or [])]
    _in_asms = [dict(a) for a in (assemblies or [])]
    # ★ 2026-11-19（用户口径「BOM 结构确认只是加载数据源，为啥这么慢」+ 实报 /api/history
    #   首屏 15~19s）：这里的「分析材料」派生是**建树时同步跑的计算**，缓存一失效就要
    #   十几秒（实测 tree 请求期间 history 同类只读接口全排它后面）。
    #   派生本来应该在**解析/保存落库阶段**就做完（db_save_parse 里已有同一个调用，
    #   结果写进 cad_parse_parts），所以纯展示路径不必再算一遍。
    #   derive=False → 一律不派生；derive="auto" → 库里已有派生态行（材料行/_mat_of）就跳过，
    #   只有「从未派生落库」的老数据才现场补一次（否则界面会空材料行）。
    _do_derive = bool(derive)
    if isinstance(derive, str) and derive == "auto":
        _has_derived = False
        for _p in (parts or []):
            if str(_p.get("category") or "").strip() == "材料":
                _has_derived = True
                break
            _ex = _p.get("extra_json")
            if isinstance(_ex, dict) and str(_ex.get("_mat_of") or "").strip():
                _has_derived = True
                break
        _do_derive = not _has_derived
    if _do_derive:
        try:
            from backend import derive_cache as _dc
            parts, assemblies, _hit = _dc.cached_derive(
                "bom_derive", _in_parts, _in_asms, product_name, 
                lambda: _derive_layers(_in_parts, _in_asms))
        except Exception as _dce:                         # noqa: BLE001 —— 缓存故障绝不能阻断建树
            print(f"[warn] 派生缓存不可用（退回直接计算）：{type(_dce).__name__}: {_dce}")
            parts, assemblies, __ok = _derive_layers(_in_parts, _in_asms)
    else:
        parts, assemblies = _in_parts, _in_asms
    # ---- 1~4. 分组（与分层BOM 共用 group_parts_by_assembly，单一事实来源）----
    # ★ 2026-10-30c（用户口径「派生材料没挂所属部件」）：材料行 parent=宿主自制件名，
    #   若直接参与分组，宿主名（板件/末级自制件）会被 group_parts_by_assembly 建成
    #   **隐式装配节点** → 树里出现「宿主名节点 + 宿主部件行」同名双节点（实测门套竖板
    #   两行）。这里把「宿主是部件行」的材料行摘出，按宿主行键在 make_leaf 时挂到
    #   宿主叶子下；宿主是部件（老数据 parent 指向部件）的材料行仍留分组走部件挂载。
    mat_rows = []
    _part_keys = {}
    for _pp in (parts or []):
        if str(_pp.get("category") or "") != "材料":
            _k = str(_pp.get("node_key") or _pp.get("part_no") or _pp.get("name") or "").strip()
            if _k:
                _part_keys[_k] = _pp
    if parts:
        mat_rows = [p for p in parts
                    if str(p.get("category") or "") == "材料"
                    and str(p.get("_host_key") or p.get("_mat_of") or "").strip() in _part_keys]
        if mat_rows:
            _mat_ids = {id(m) for m in mat_rows}
            parts = [p for p in parts if id(p) not in _mat_ids]
    mat_by_host = {}
    for _mr in mat_rows:
        _hk = str(_mr.get("_host_key") or _mr.get("_mat_of") or "").strip()
        mat_by_host.setdefault(_hk, []).append(_mr)

    (asm_specs, parts_by_asm, children_of, top_asms, canon,
     _all_asm_names) = group_parts_by_assembly(parts, assemblies, all_assemblies)

    # ★ 2026-11-04（用户口径：自制部件行也要能挂「＋子部件 / ＋部件」）：
    #   parent 指向的是**部件行**（部件表里没有这一行）时，子件直接挂在那个部件节点下，
    #   不再另建同名「隐式部件」节点。旧口径会在树上得到「见光板(部件) + 见光板(部件)」
    #   两条同名节点，而且用户加的子在保存后一刷新就散到产品根 —— 与 2026-10-30
    #   「点一下加材料/加部件，整棵树散架」是同一类问题。
    #   材料行当宿主仍然走上面的 mat_by_host（材料不是结构节点，不参与「谁来当上级」）。
    _host_by_nm = {}
    for _hp in parts:
        if str(_hp.get("category") or "") == "材料":
            continue
        for _k in (str(_hp.get("node_key") or "").strip(),
                   str(_hp.get("part_no") or "").strip(),
                   str(_hp.get("name") or "").strip()):
            if _k:
                _host_by_nm.setdefault(_k, _hp)

    def _host_key_of(nm):
        """名字/图号命中的「部件宿主」行键；没命中返回 ''（走原来的隐式部件口径）。"""
        _hp = _host_by_nm.get(str(nm or "").strip())
        if _hp is None:
            return ""
        return str(_hp.get("node_key") or _hp.get("part_no") or _hp.get("name") or "").strip()

    hosted_parts = {}        # 宿主行键 → 挂在它下面的部件行
    hosted_names = set()     # 这些名字不再作为「顶层隐式部件」建节点
    for _nm in list(parts_by_asm):
        if not _nm or _nm == "未分类" or _nm in asm_specs:
            continue
        _hk = _host_key_of(_nm)
        if _hk:
            hosted_parts[_hk] = parts_by_asm.get(_nm) or []
            hosted_names.add(_nm)
    # 部件（assemblies）的 parent 指向部件行 → 同样挂到该部件下，不从产品根另起一支
    _asm_under_part = {}
    for _nm in list(top_asms):
        _par = (asm_specs.get(_nm) or {}).get("parent") or ""
        _hp = _host_by_nm.get(str(_par).strip())
        # parent 指向「产品行」时不是部件宿主：产品行本身会被折叠成总装图/产品，
        # 若把部件挂到它下面，部件会随产品行一起消失（新增部件编码后树里看不到）。
        if _hp is not None and (str(_hp.get("name") or "").strip() == str(product_name or "").strip()
                                or str(_hp.get("kind") or "").lower() in ("product", "asm_product")
                                or str(_hp.get("node_type") or "").upper() == "PRODUCT"):
            continue
        _hk = _host_key_of(_par)
        if _hk:
            _asm_under_part.setdefault(_hk, []).append(_nm)
            top_asms.remove(_nm)

    mat_db = material_db()
    # ★ 2026-10-16：标注每个部件是否「参与几何量算」（本级单位==父阶单位 / 外购挂产品下 / 外购无几何），
    #   与缺口判断同口径（biz_usage_calc.geom_participation 单一事实来源）；make_leaf 据此分流
    #   按件 / 1:1 / 几何量算。父阶单位经 parent/parent_key 在表内反查，查不到则不生效（不误伤）。
    _uc_bset().geom_participation(parts)
    if mat_rows:                               # 摘出的材料行同样要标注（口径与分组内一致）
        _uc_bset().geom_participation(mat_rows)
    # ★ 2026-10-18 GMAS V1：再标「几何量算准入级别」（G1/G2/G3/G4_MASS/G4_OTHER）。
    #   与上面的 geom_participation 正交：那个判「该不该量算」，这个判「按什么口径量算」。
    #   两者都写回 part，供 make_leaf 分流、缺口文案与界面溯源共用（单一事实来源）。
    from business_logic import biz_geom_gate as _gg_mod
    _gg_mod.gate_all(parts)
    if mat_rows:
        _gg_mod.gate_all(mat_rows)
    # 2026-10-09：产品名必须由调用方给（各模式从图纸推导），这里定下来后
    #   ① 作为根节点 name；② 显式传给 process_db 当产品码 —— 否则 ProcessDB 会
    #      回退读 CONFIG["product_name"]，而 CONFIG 默认值已改为空（不再写死某个产品），
    #      结果就是「总装」等工序按产品码匹配不上 → 人工费恒为 0。
    _pname = str(product_name or CONFIG.get("product_name") or "").strip()
    # ★ 2026-11-20（用户实报：餐边柜下面又多出一个同名「餐边柜」装配）：
    #   AI 把直接装在整柜上的件（连接铁片/膨胀丝/内外牙…）parent 写成产品名。
    #   产品本身不是部件，按 parent 建组就会在产品根下再造一个同名装配节点。
    #   产品名不属于任何装配时，这些行归为产品直属部件（未分类组，直接挂产品下）。
    if _pname and _pname not in asm_specs and _pname in parts_by_asm:
        parts_by_asm.setdefault("未分类", []).extend(parts_by_asm.pop(_pname))
    owner_codes = set(asm_specs.keys()) | set(parts_by_asm.keys())
    proc_db = process_db(product_code=(_pname or None), owner_codes=owner_codes)

    # ---- 5. 递归建节点 ----
    # 2026-10-09 口径：**部件（装配件）不参与几何运算，用量就是 1:1**。
    #   部件本身不是材料，没有规格/材质可量（spec、material 都为空），它的材料费与
    #   加工费由下属部件累加得出（build_asm 已做）。若把部件行也送进 usage_breakdown：
    #     ① 用量恒为 0，还会刷一堆「缺换算 kg→个 / 缺物料」的**假缺口**警告；
    #     ② 再算一道加工费，会与 build_asm 里「组装 × 直属部件数」**重复计价**。
    #   所以这里识别出部件行，直接按 1:1 出一行、不量不算，只保留它在 BOM 里的位置。
    _asm_row_names = set(parts_by_asm.keys()) | {
        str(a.get("name") or "").strip() for a in (assemblies or [])}
    _asm_row_names.discard("未分类")
    _asm_row_names.discard("")
    # ★ 2026-10-14：部件表里的**唯一件号**集合，供 _will_build_asm_node 判断是否真会被
    #   build_asm 建成独立节点。一库多图时同名部件行很多（三张图纸各有「立柱板下料图」，
    #   assemblies 里就有 4 条同名项），按 name 判定会把重名副本行也算成「会被建节点」。
    # ★ 2026-10-29 改版（用户口径：树形表里的图号可以重复）：以前靠 normalize_bom_ids
    #   把重复件号改写成 -D2 来保证这个集合可用；现在**图号不再被改写**，行身份唯一性
    #   在 node_key 上 → 这里一律按「node_key 优先、缺号回落图号」比对。
    #   行为与改版前逐字相同：部件表行的 node_key 就是它的图号，明细栏里的本体行同号
    #   → 命中「本体已由部件节点累加，本行归零」；跨产品重复图号的第 2 份行 node_key
    #   是「图号#2」→ 不命中 → 加工费照算（正是 2026-10-14 那条 bug 想要的结果）。
    _asm_row_nos = ({str(a.get("node_key") or a.get("part_no") or "").strip()
                     for a in (assemblies or [])}
                    | set(parts_by_asm.keys()))
    _asm_row_nos.discard("未分类")
    _asm_row_nos.discard("")

    # 装配件单位：配合「无任何可量算信息」一起判断，避免把真子件的缺口误判成装配结构
    _ASM_UNITS = {"套", "组", "总成", "台", "组件", "套件"}

    def _is_asm_row(p):
        """这行是「**计价部件**」而不是普通子件（判错会直接改材料费/加工费）。

        ★ 2026-11-11 代码审查：别与 `/api/cad_parse_parts/tree` 的「结构部件」混淆。
          那边只看「有没有子行 parent 指向它」（common/bom_identity 唯一实现），
          决定树节点的 type；这边决定是否参与几何量算、是否由下属累加金额。
          实测 `cad_parse_parts` 从不存装配行，所以下面的硬证据分支在库直查数据上
          命中 0 —— 这是**计价路径**的正常结果，不是 bug；切勿为了让命中数变好看
          而把「父引用」加进本判据（那会把真板件的材料费归零）。

        两条判据，任一成立即可：
          ① 有下属部件挂在它名下，或它本身就是部件表(assemblies)里的项 —— 硬证据；
          ② 规格、材质、轮廓**全都没有**（根本无从量算），且单位是装配件单位
             （套/组/总成…）—— 典型如 上层框架 UPPER 1、桥接组件 Bridge。
             真部件即便缺数据也不会同时满足这两条，仍会正常报缺口。
        """
        if (str(p.get("name") or "").strip() in _asm_row_names
                or str(p.get("part_no") or "").strip() in _asm_row_names):
            return True
        has_spec = bool(str(p.get("spec") or "").strip())
        has_mat = bool(str(p.get("material") or "").strip())
        has_geom = bool(p.get("shape") or p.get("bbox") or p.get("geom_volume_mm3"))
        if not has_spec and not has_mat and not has_geom:
            return str(p.get("unit") or "").strip() in _ASM_UNITS
        return False

    def _will_build_asm_node(p):
        """这行部件会不会被 build_asm 建成独立节点（那边会累加金额）。

        ★ 2026-10-14：**只能用唯一件号判定，不能用 name**。
          一库多图时同名部件行很多（三张图纸各有「立柱板下料图」），按 name 命中会让
          重名副本行（FBSA2A24001-1-Q 的第二份）误以为自己会被 build_asm 建节点，
          加工费在这里被归零；而它们实际在树里是孤零零一行（type=part、无 children），
          没人再给它们算钱 → 工序钱（激光切割1.5+钻孔0.8+去毛刺2.0=4.3）凭空漏掉。
          用件号后：本体（部件表里有号）归零由下属累加；重名副本加工费照算。
        ★ 2026-10-29：图号不再被改写（用户口径「树形表里图号可以重复」），唯一身份改取
          node_key（缺号回落图号，老数据行为不变）。
        """
        return str(p.get("node_key") or p.get("part_no") or "").strip() in _asm_row_nos

    # 2026-10-10：数据缺口警告**按同类合并**，不再逐部件刷屏。
    # 以前每个子件各打一行「[警告] 部件 X 缺物料[Q235]单价/密度」，一张 36 件的图能刷几十行，
    # 同一个原因重复到看不见重点。改为同原因只出一行、末尾列出受影响的部件号。
    # 只改**呈现方式**：金额依然按 0 计、缺口依然上报，绝不静默计价（项目铁律）。
    _gap_collect = {}

    def _gap(reason, who):
        _gap_collect.setdefault(reason, []).append(str(who or "?"))

    def _flush_gaps():
        if not _gap_collect:
            return
        print(f"[数据缺口汇总] 共 {len(_gap_collect)} 类，涉及 "
              f"{sum(len(v) for v in _gap_collect.values())} 个部件行（材料费按0计，未静默估价）")
        for reason, whos in _gap_collect.items():
            _u = []
            for w in whos:
                if w not in _u:
                    _u.append(w)
            _show = "、".join(_u[:8])
            if len(_u) > 8:
                _show += f" 等 {len(_u)} 个"
            print(f"  · {reason} —— 影响 {len(_u)} 行：{_show}")

    def _disp_name(p, tag=""):
        """节点显示名：沿用 `名称(件号)` 惯例（ERP 对账/导出依赖它）。

        ★ 2026-10-27：**名称与件号相同时不重复拼**。
        ★ 2026-11-06：part_no 是纯数字序号（如 1/2/3）时不拼——那是图纸序号不是件号，
          拼上去变成"长边矩形管(1)"，但页面显示去掉了括号，数据库和页面对不上。"""
        nm = str(p.get("name") or "")
        pn = str(p.get("part_no") or "").strip()
        if pn and pn != nm and not pn.isdigit() and ("(%s)" % pn) not in nm:
            nm = "%s(%s)" % (nm, pn)
        return nm + tag

    def _make_leaf(p, comp_code, mul=1):
        # ★ 2026-11-02（用户口径「BOM 数据列都能改」）：材料行的宿主归属随节点带给界面。
        #   派生材料行（_selfmat）在树里没有 parent 字段 → 界面「所属部件」只能显示「—」，
        #   第一次改任何一格实体化时也拿不到 _host_key，保存后会认错宿主/重复派生。
        _host_fields = {
            "parent": str(p.get("parent") or ""),
            "_mat_of": str(p.get("_mat_of") or ""),
            "_host_key": str(p.get("_host_key") or ""),
            "_selfmat": bool(p.get("_selfmat")),
            # ★ 2026-11-05（用户口径「派生材料也得入库」）：模板下阶行带模板标记 →
            #   界面落库后，重派生不会把它当「上一轮自动派生行」剥掉（模板展开在派生
            #   之前跑，剥完就没人再造它，材料行会整片消失）。
            "_from_template": str(p.get("_from_template") or ""),
            # 模板原始分支名：parent 落库后会被分层BOM 改写成图号，界面回传时带上它，
            # 重派生才认得回原来那一支（幂等比对的另一半，见 biz_part_template._copy_tree）
            "_tpl_parent": str(p.get("_tpl_parent") or ""),
        }
        # ★ 2026-11-02（用户口径「需要显示中文」）：材质列给界面附一个中文名（物料库 name 列）。
        #   只增键、**不动 material** —— 拆单物料的计价键就是 ERP 品号（纯数字，同名料只有品号能区分），
        #   品号本身另有 erp_material_code（界面「ERP编码」列）承担。
        _mkey = str(p.get("material") or "").strip()
        _host_fields["_mat_disp"] = (mat_db.display_name(_mkey) if _mkey else "")
        # 父件级联用量：部件在成品中的有效用量 = 自身用量 × 祖先部件用量连乘(mul)。
        # 例：左门(qty=2) 内 铰链板(qty=4) → 成品需 8 件；材质/加工费同步放大。
        # 做法：临时把 p["qty"] 改成有效用量，跑完用量/加工费计算后再还原，
        #       保证 part_cost / material_cost_detail / usage_breakdown 同一套口径被放大，
        #       而界面树状表仍展示单层用量（qty=_orig_qty），成本已按有效用量放大。
        _orig_qty = p.get("qty", 1)
        _mul = (mul or 1)
        _eff_qty = (_orig_qty or 1) * _mul
        _scaled = _mul != 1 and _eff_qty != _orig_qty
        if _scaled:
            p["qty"] = _eff_qty
        try:
            # ★ 2026-10-24 分析材料：源板件已被「分析材料」拆成基材/封边/油漆材料行
            #   （p["_selfmat_decomposed"]=True），本行仅作结构占位，材料费/缺料告警
            #   一律由下属材料行承担 → 此处跳过几何量算与计价，避免重复计价 + 重复报缺。
            if p.get("_selfmat_decomposed"):
                p["w_basis"] = 0.0
                p["w_waste"] = 0.0
                p["waste_rate"] = 0.0
                p["mat_detail"] = {"ok": True, "cost": 0.0, "price": 0.0,
                                   "reason": "已拆为分析材料行（成本见下属材料行）",
                                   "usage": 0.0, "buy_qty": 0.0,
                                   "usage_unit": "—", "qty_unit": "—"}
                return {"name": _disp_name(p), "type": "part",
                        "part_no": str(p.get("part_no", "") or ""), "make_type": p.get("make_type", ""),
                        # ★ 2026-10-30 category 透传：分析材料行(category=材料)在树里可被
                        #   顶栏「材料 N」统计与前端识别，不再与部件混 counted
                        "category": str(p.get("category") or ""),
                        "node_key": str(p.get("node_key") or p.get("part_no", "") or ""),
                        "procs": [], "processes": [],
                        "spec": p.get("spec", ""), "material": p.get("material", ""),
                        "material_tag": _mtag(p.get("material_tag")),
                        "erp_material_code": str(p.get("erp_material_code") or ""),
                        "qty": _orig_qty,
                        "w_total": 0.0, "w_net": 0.0, "w_gross": 0.0, "shape": p.get("shape", ""),
                        "formula": "板件：已拆为分析材料行（本行不计价）",
                        "mat_detail": p["mat_detail"], "mat": 0.0, "labor": 0.0, "hours": 0.0,
                        "detail": "板件（分析材料已下挂，本行不计价）",
                        # ★ 2026-11-13（用户红标注「侧板和子件的数据反了」）：已拆料的母件
                        #   用量 = 件数（个），材料耗量在下面派生出来的材料行 —— 不再留「—」。
                        "usage": float(_orig_qty or 1), "usage_unit": "个",
                        "tech_requirements": list(p.get("tech_requirements") or []),
                        "process_requirements": list(p.get("process_requirements") or []),
                        "tech_requirement": "；".join(str(x).strip() for x in (p.get("tech_requirements") or []) if str(x).strip()),
                        "process_requirement": "；".join(str(x).strip() for x in (p.get("process_requirements") or []) if str(x).strip()),
                        **_host_fields}
            # ★ 2026-10-16 规则①：本级单位==父阶单位的【非外购】行 → 汇总行，与部件同等按 1:1、不参与几何量算
            #   （材料由子件带出；外购的同单位行走下面的外购按件分支，保留型号码计价）。
            if _is_asm_row(p) or (p.get("_rule_a_same_unit") and str(p.get("make_type") or "") != "外购"):
                # 部件行：**不参与几何量算**（没有规格/材质/轮廓可量），用量按 1:1。
                # 材料费必然为 0 —— 部件本身不是材料，材料由下属子件带出。
                p["w_basis"] = 0.0
                p["w_waste"] = 0.0
                p["waste_rate"] = 0.0
                p["_is_asm_row"] = True
                p["mat_detail"] = {"ok": True, "cost": 0.0, "price": 0.0,
                                   "reason": "部件不参与几何量算（1:1）",
                                   "usage": 0.0, "buy_qty": 0.0,
                                   "usage_unit": p.get("unit") or "个",
                                   "qty_unit": p.get("unit") or "个"}
                # 加工费归属要分两种情况，否则要么重复计价、要么漏算：
                #   · 这行会被 build_asm 建成独立节点 → 那边已按「组装 × 部件数」算过，
                #     这里必须归零（历史 bug：LEG/LINK 每个都被算了两次）；
                #   · 只是明细里孤零零一行的部件（如 上层框架 UPPER 1）→ 没有对应节点，
                #     加工费照算，不能平白丢掉它的工序钱。
                if _will_build_asm_node(p):
                    mat_cost, labor, hours = 0.0, 0.0, 0.0
                    detail = "部件装配（材料费/加工费由下属部件累加）"
                else:
                    mat_cost = 0.0
                    labor, detail, _, hours = proc_db.part_cost(p, comp_code=comp_code)
                    detail = "部件（不参与几何量算，1:1）" + (" | " + detail if detail else "")
                return {"name": _disp_name(p), "type": "part",
                        "part_no": str(p.get("part_no", "") or ""), "make_type": p.get("make_type", ""),
                        "category": str(p.get("category") or ""),
                        # ★ 2026-10-29 行身份内部键：图号可重复，前端按行匹配金额/工序靠它
                        "node_key": str(p.get("node_key") or p.get("part_no", "") or ""),
                        "procs": list(p.get("procs") or []), "processes": list(p.get("processes") or []),
                        "spec": p.get("spec", ""), "material": p.get("material", ""),
                        "material_tag": _mtag(p.get("material_tag")),
                        "erp_material_code": str(p.get("erp_material_code") or ""),
                        "qty": _orig_qty,
                        "w_total": 0.0, "w_net": 0.0, "w_gross": 0.0, "shape": p.get("shape", ""),
                        "formula": "部件：不参与几何量算，用量 1:1", "mat_detail": p["mat_detail"],
                    "mat": mat_cost, "labor": labor, "hours": hours, "detail": detail,
                    "_is_asm_row": True,
                    "usage": 0.0, "usage_unit": p.get("unit") or "个",
                    "tech_requirements": list(p.get("tech_requirements") or []),
                    "process_requirements": list(p.get("process_requirements") or []),
                    "tech_requirement": "；".join(str(x).strip() for x in (p.get("tech_requirements") or []) if str(x).strip()),
                    "process_requirement": "；".join(str(x).strip() for x in (p.get("process_requirements") or []) if str(x).strip()),
                    **_host_fields}
            # ★ 2026-10-13 用户口径：外购件「没有几何量算」→ 用量=数量(件)，单位=个/PCS，
            #   「不存在换算」（单位一致）。例：316板 明细栏 3 件 → 用量 3 个，不再是几何硬算的 0.00075 m²。
            #   有真实提取几何(outline/bbox/shape)的外购件仍走原面积/重量口径（如 316L板 985×91×10）
            #   —— 那是有尺寸的「原材料」，用量=材料消耗、成本=消耗×单价，才是算料本质。
            #   成本口径：用户明确「不存在换算」，且单价库只有 元/kg 没有 元/件 → 不做 piece→kg 换算
            #   （既有的 316L piece→kg=0.000111 之类系数本质是「无几何硬推」，会造千倍事故），
            #   直接标「缺件单价/换算」缺口、费用记 0，符合「绝不静默估价」铁律。
            # ★ 2026-10-14：外购「原材料」行（316L材料/板 等，node_type=原材料）若
            #   **自身规格能解析出体积**（板件 L×W×T，如 858.5x91x10）且物料有密度 →
            #   走下面的通用几何计价路径（用量=体积×密度，成本=重量×单价），不再恒 0。
            #   场景：父件无规格导致解析期几何失败的材料行（size_gap_reason「父规格无
            #   截面参数」），人工补全规格后必须能补出价 —— 用户 2026-10-14 明确要求
            #   「解决缺物料和没单价」。标准件/成品（node_type≠原材料）不受影响，
            #   仍守 2026-10-13「无几何外购件按件计、绝不静默估价」口径。
            # ⚠ 这里**不能**写成 `p.get("node_type") or p.get("category") or ...`：
            #   db_load_parse 会把 node_type 归一成 'P'/'A' 这类内部码（真值非空），
            #   or 短路后就永远取到 'P'、永远命中不了 '原材料'，补丁静默失效。
            # ★ 2026-10-14b：按质量单位(kg/t/g)采购的外购件（316/316L/TPR/CF8M 等金属与胶料），
            #   只要自身规格能解析出体积且物料有密度 → 同样走下面的几何算料路径。
            #   理由：这类件按质量计价，不给几何就永远卡在「缺件→kg 换算」恒 0（死结）；
            #   而规格串里的三维是图纸实测尺寸，按它算重量 = 真实算料，不是硬推估价。
            #   ⚠ 按「个/件/根/盒」计价的标准件（LM6套筒/螺钉/垫圈/扶手管/丝杆）**不受影响**：
            #     它们 purchase_unit 不是 mass，仍走上面的按件计价分支（spec 多为 M6X12 / LM6-16，本就无三维）。
            _mat0 = _norm_mat(p.get("material") or "")
            _mrow0 = mat_db.rows.get(_mat0) or {}
            _pu0 = norm_unit(_mrow0.get("purchase_unit") or "")
            _mass_buy = _UNIT_DIM.get(_pu0) == "mass"
            _raw_geo = bool(
                ("原材料" in {str(p.get("node_type") or ""),
                              str(p.get("category") or ""),
                              str(p.get("make_type_detail") or "")}
                 or _mass_buy)
                and parse_spec(p.get("spec") or "")
                and _cad_density_of(p.get("material") or ""))
            # ★★ 2026-10-18 GMAS V1（用户以家居制造业专家身份提出，biz_geom_gate 单一事实来源）：
            #   材质牌号是「kg/t 计价」**不等于**这件东西是「按重量销售的原材料」。
            #   典型事故件 —— 不锈钢玻璃扣槽（U 型卡槽，规格 25*12.5*0.9t*2709L）：
            #     · 材质 SUS304 → purchase_unit=t → _mass_buy=True → 老口径放它走几何 kg 计价；
            #     · 但它在市面是**按根/米买的成品型材**，型材商不会按吨卖给你；
            #     · 于是「不锈钢吨价」被当成「型材根价」用 —— 系统性错价，且无任何告警。
            #   GMAS 的判据是「工厂怎么采购这件东西」（采购单位的量纲），
            #   材质牌号只用于**取密度**，不用于**判定是否按重量计价**。
            #   故：外购件必须通过 GMAS 的 G4 质量口径才准入几何量算。
            if _raw_geo and p.get("make_type") == "外购":
                # 采购单位缺失时**不猜**：外购件的计价形态必须来自物料主数据，
                # 拿不到就按 G4_OTHER（按件）处理 + 报缺口，绝不按重量蒙。
                _g4 = _geom_gate(p).get("code") == "G4_MASS"
                if not _g4 and _pu0:
                    _g4 = _UNIT_DIM.get(_pu0) == "mass" and bool(_mrow0.get("usage_unit"))
                    if _g4 and norm_unit(_mrow0.get("usage_unit")) not in (
                            "kg", "g", "t", "ton", "m2", "m3"):
                        # 用量单位是 count/形态 → 这是「按件卖的成品」，材质行的 kg 只是原料形态
                        _g4 = False
                _raw_geo = bool(_g4)
            # ★ 2026-10-16 规则②/③：外购件【直接挂产品下】(即便带尺寸) 或 本级单位==父阶单位 → 按件计；
            #   其余维持原口径（无真实几何且非原材料才按件）—— 保住挂在部件下、有实测三维的
            #   原材料（316L板 985×91×10）仍走几何算料，不误伤 2026-10-14 的补价修复。
            # ★ 2026-10-24 分析材料派生行（_selfmat=True）是「按材料几何量算」的原材料，
            #   必须走下面的通用几何计价分支（按面积/长度×单价），不能走外购按件分支
            #   （外购按件会把板材按 1 件计、找不到 件→张 因子 → 恒 0）。故此处跳过派生行。
            if p.get("make_type") == "外购" and not p.get("_selfmat") and (
                    p.get("_under_product") or p.get("_rule_a_same_unit")
                    or (no_geom_measurement(p) and not _raw_geo)):
                p["w_basis"] = 0.0
                p["w_net"] = 0.0
                p["w_gross"] = 0.0
                _bq = float(_orig_qty or 0)
                # ★ 2026-12-01（用户实报「方管用量 0.0008 平方」）：采购材料化时已按
                #   明细栏下料长度锁定 usage=2.022m，并写了 usage_locked；外购按件分支
                #   不能把它重新压回件数 1，否则界面用量又变回「1 米」。
                if (p.get("usage_locked")
                        and p.get("usage") not in (None, "", 0, 0.0)):
                    try:
                        _bq = float(p.get("usage"))
                    except (TypeError, ValueError):
                        pass
                # 单一事实来源：树节点算得的用量回写 part（界面/导出直接复用，不再显旧口径）
                p["usage"] = _bq
                # ★ 单位统一取「部件表(cad_parse_parts)」用量单位：外购件行本就该带真实用量单位
                #   （如螺丝=个、扶手管=米/根），不再被这里无条件覆盖成 piece；仅部件表未填时兜底 piece
                p["usage_unit"] = p.get("usage_unit") or "piece"
                # 加工：外购通常无本厂工序，有则照算（如外购件仍需简单处理）
                # ★ 2026-11-25（用户实报「这四个应该是外购材料…部件的加工费都没看到」）：
                #   五金/其他类的外购成品件（09拉手、五金底脚、铰链、门吸）**不该有本厂
                #   「投料/组装」人工** —— 投料是领料动作、组装是本厂装配，外购件买回来就是
                #   成品。旧口径「有工序照算」让 09拉手 多算 0.5×2=¥1.00、五金底脚 ¥2.00，
                #   同一张图的铰链/门吸却是 ¥0 —— 同是五金件加工费一会儿有一会儿没有。
                #   只过滤投料/组装两道（显式维护的其他工序如表面处理照算），材料行不受影响。
                _pc = p
                if (not p.get("_selfmat")
                        and (str(p.get("category") or "").strip() in ("其他", "五金")
                             or str(p.get("part_type") or "").strip() == "五金")):
                    _pc = dict(p)
                    _pc["processes"] = [x for x in (p.get("processes") or [])
                                        if str(x).strip() not in ("投料", "组装")]
                    _pc["procs"] = [x for x in (p.get("procs") or [])
                                    if str((x or {}).get("name") if isinstance(x, dict) else x).strip()
                                    not in ("投料", "组装")]
                _bl, _bd, _, _bh = proc_db.part_cost(_pc, comp_code=comp_code)
                _bd = ("外购·" + _bd) if _bd else "外购·无加工"
                # ★ 2026-10-14：物料库有「元/个」单价的外购标准件（独立物料码，如
                #   LM6套筒 / DIN7991螺钉 / HJTL08驳接爪件）→ 按件直接计价。
                #   ★ 2026-10-14 放宽：采购单位是【计数类(个/件) 或 形态类(根/盒/张/包…)】
                #   且有物料级显式换算因子时都按采购形态计价（如扶手管 700 元/根，1件=1根）；
                #   按 kg/m/t 计价的外购件仍记 0 + 「缺件单价/换算」缺口 —— 不给外购件
                #   硬推重量，守住 2026-10-13 口径。
                _mat = _norm_mat(p.get("material", ""))
                _udb = unit_db()
                # ★ 2026-10-14b：外购标准件**先按型号码**匹配物料库（LM6套筒 / DIN7991-M6X12螺钉 /
                #   HJTL08驳接爪件 …）取「元/个」价；取不到再退回材质牌号（316 / 316L）。
                #   只用材质牌号查库 → 只能命中「元/kg」原材料行 → 按件计恒缺单价 → 材料费恒 0。
                _cand_keys, _md = [], None
                # ★ 2026-11-30：先放用户原样选择的 material key（如「拉手」），
                #   再放部件名反查键（如 `09拉手`）。后者常是价 0 的占位行，
                #   不能让它挡住已有正价的原键；逐键仍只接受正价+可换算。
                _raw_mat = str(p.get("material") or "").strip()
                for _k in (_raw_mat, _bought_match_key(p, mat_db.rows), _mat):
                    if _k and _k not in _cand_keys:
                        _cand_keys.append(_k)
                _u0 = norm_unit(p.get("usage_unit") or "piece") or "piece"
                for _mk in _cand_keys:
                    _mrow = mat_db.rows.get(_mk)
                    if not _mrow:
                        continue
                    _price = float(_mrow.get("price", 0.0) or 0.0)
                    _pu = norm_unit(_mrow.get("purchase_unit") or "") or "piece"
                    # ★ 2026-11-30（10五金底脚「1套=?个」）：旧代码只放行采购单位为
                    #   count/None 的物料，`套`（form）即使已补换算也进不来 → 永远
                    #   走下面的缺口头，用户补完 4 个/套仍然红标。这里改为「有显式
                    #   换算就算得出采购数」就按采购形态计价；没有换算才报缺口。
                    _f = _udb.factor(_mk, _u0, _pu)
                    if _price > 0 and _f:
                        _need = _bq / _f
                        _ru = _udb.round_up(_mk, _u0, _pu)
                        _buy = math.ceil(_need - 1e-9) if _ru else _need
                        _md = {"material": _mk, "mat_key": _mk,
                               "usage_unit": _u0, "purchase_unit": _pu,
                               "usage": _bq, "price": _price, "factor": _f,
                               "conv": "外购按%s计价（物料库 %g 元/%s，1%s=%g%s）" % (
                                   _pu, _price, unit_label(_pu) or _pu,
                                   unit_label(_pu) or _pu, float(_f),
                                   unit_label(_u0) or _u0),
                               "round_up": _ru, "ok": True, "reason": "",
                               "cost": _price * _buy, "need_qty": _need, "buy_qty": _buy}
                        break
                if _md is None:
                    # ★ 2026-11-02（用户实报：单位是个、用量/采购 1:1，却提示「缺换算」）：
                    #   文案不再拼 GMAS 的 code/name/reason（旧版拼两遍，界面成
                    #   「G3 成品/标准件：G3 成品/标准件：…」），也只在**真的不同单位**时
                    #   才提换算。价格缺失仍如实报缺口、费用记 0（绝不静默估价）。
                    _gg = _geom_gate(p)
                    _reason, _conv, _u_txt, _pu_txt = _buy_gap_text(
                        p, mat_db, qty=_bq, cand_keys=_cand_keys)
                    _md = {"material": p.get("material", ""),
                           "mat_key": _cand_keys[0] if _cand_keys else p.get("material", ""),
                           "usage_unit": _u_txt,
                           "purchase_unit": _pu_txt, "usage": _bq,
                           "from_unit": _u_txt, "to_unit": _pu_txt,
                           "price": 0.0, "factor": None,
                           "conv": _conv,
                           "round_up": 0, "ok": False,
                           "reason": _reason,
                           "geom_gate": _gg["code"],
                           "cost": 0.0, "need_qty": None, "buy_qty": None}
                return {"name": _disp_name(p, "（外购）"), "type": "part",
                        "part_no": str(p.get("part_no", "") or ""), "make_type": p.get("make_type", ""),
                        # ★ 2026-10-29 行身份内部键：图号可重复，前端按行匹配金额/工序靠它
                        "node_key": str(p.get("node_key") or p.get("part_no", "") or ""),
                        "procs": list(p.get("procs") or []), "processes": list(p.get("processes") or []),
                        "spec": p.get("spec", ""), "material": p.get("material", ""),
                        # ★ 2026-10-21 类型列（方管/PLY18/银镜…），与 material 分列
                        "part_type": p.get("part_type", ""),
                        "material_tag": _mtag(p.get("material_tag")),
                        # ★ 2026-10-21 ERP 物料编码（界面 BOM 表 / Excel 导出「ERP编码」列）
                        "erp_material_code": str(p.get("erp_material_code") or ""),
                        "qty": _orig_qty,
                        "w_total": 0.0, "w_net": 0.0, "w_gross": 0.0, "shape": p.get("shape", ""),
                        "formula": "外购件：按件(PCS)计，用量=数量，无换算",
                        "mat_detail": _md, "mat": _md["cost"],
                        "labor": _bl, "hours": _bh, "detail": _bd,
                        "usage": _bq, "usage_unit": (p.get("usage_unit") or "piece"),
                        "tech_requirements": list(p.get("tech_requirements") or []),
                        "process_requirements": list(p.get("process_requirements") or []),
                        "tech_requirement": "；".join(str(x).strip() for x in (p.get("tech_requirements") or []) if str(x).strip()),
                        "process_requirement": "；".join(str(x).strip() for x in (p.get("process_requirements") or []) if str(x).strip()),
                        **_host_fields}
            # ① 材料用量：由 build_tree 统一算一次（唯一入口 usage_breakdown）
            u = usage_breakdown(p)
            p["w_basis"] = u["w_basis"]      # 存回 part，供 part_cost / 工序汇总 复用，避免重复计算
            # 加工损耗：下料有边角废料，实际要多买 (综合损耗率) 的料 —— 直接放大用量，走同一套换算与单价
            # 损耗率取数：材料有分项损耗率用分项，没有才用全局（基础数据页 material_waste_rate 维护）
            _waste = waste_rate_for(p.get("material", ""), p)
            p["waste_rate"] = _waste
            w_total = u["w_basis"] * (1.0 + _waste)
            p["w_waste"] = w_total - u["w_basis"]
            # 材料费：用量单位取量 → 换算到采购单位 → ×采购单价（缺换算不猜，按0并报警）
            md = mat_db.material_cost_detail(p, w_total)
            mat_cost = md["cost"]
            p["mat_detail"] = md          # 存回 part，供导出/界面复用
            # 单一事实来源：用量/用量单位一并回写（无几何外购件在上一分支已写）
            p["usage"] = md.get("usage")
            p["usage_unit"] = md.get("usage_unit")
            if u["basis_mm3"] is None and _UNIT_DIM.get(md["usage_unit"]) == "mass":
                _gap("轮廓/规格都算不出用量", p.get("part_no") or p.get("name"))
            if not md["ok"]:
                _gap(md["reason"], p.get("part_no") or p.get("name"))
            # ② 加工费：comp_code=所属部件(组件)，主辅表路由解析（部件级优先，回退产品级）
            labor, detail, _, hours = proc_db.part_cost(p, comp_code=comp_code)
            # ★ 2026-12-03：台账里这个父阶有工序时，以台账为准（同一 goods_key、
            #   同一张价目表），BOM 行加工费直接等于 BOR 父阶加工价。
            _bu = _bor_unit_of(p.get("node_key"), p.get("part_no"), p.get("name"))
            if _bu is not None:
                try:
                    _bq = float(_orig_qty or p.get("qty") or 1) or 1.0
                except (TypeError, ValueError):
                    _bq = 1.0
                labor = round(_bu * _bq, 4)
                detail = (detail + " | " if detail else "") + "按BOR台账"
                hours = 0.0
            # 外购件无本厂加工工序时，工序列明示「外购·无加工」，便于区分自制/外购
            if p.get("make_type") == "外购" and not detail:
                detail = "外购·无加工"
            tag = "（外购）" if p.get("make_type") == "外购" else ""
            # part_no / make_type 一并带上：界面树状表靠 part_no 精确匹配每行的材料费/加工费，
            # 缺了它同名/空号部件会串金额（历史 bug：所有部件共用同一个金额）。
            # ★ 2026-10-29：图号可重复（用户口径），所以**按行匹配金额的主键换成 node_key**，
            #   part_no 只作缺号回落（老数据无 node_key 时行为与改版前逐字相同）。
            return {"name": _disp_name(p, tag), "type": "part",
                    "part_no": str(p.get("part_no", "") or ""), "make_type": p.get("make_type", ""),
                    # ★ 2026-11-14 节点带「来源图号」：flatten 的图号列只认这个字段（不再拿
                    #   part_no 顶替）。缺号 → 空串，界面/Excel 留空并进缺口清单，不编造。
                    "drawing_no": str(p.get("drawing_no") or "").strip(),
                    "drawing_no_generated": bool(p.get("drawing_no_generated")),
                    "category": str(p.get("category") or ""),
                    "node_key": str(p.get("node_key") or p.get("part_no", "") or ""),
                    "procs": list(p.get("procs") or []), "processes": list(p.get("processes") or []),
                    "spec": p.get("spec", ""), "material": p.get("material", ""),
                    # ★ 2026-10-21 类型列（方管/PLY18/银镜…），与 material 分列
                    "part_type": p.get("part_type", ""),
                    "material_tag": _mtag(p.get("material_tag")),
                    # ★ 2026-10-21 ERP 物料编码（界面 BOM 表 / Excel 导出「ERP编码」列）
                    "erp_material_code": str(p.get("erp_material_code") or ""),
                    "qty": _orig_qty,
                    # 2026-11-19：w_total 是「基准重量（不含损耗）」，父级汇总 w_basis 直接消费它，
                    # 语义不能改。另给两个只读展示字段：真实用量（含损耗）与损耗重量，
                    # 导出/界面的「用量」列应取 w_usage，避免拿基准重量当采购量少买 8%。
                    "w_total": u["w_basis"], "w_net": u["w_net"], "w_gross": u["w_gross"],
                    "w_usage": md.get("usage"), "w_waste": round(float(p.get("w_waste") or 0), 4),
                    "shape": p.get("shape", ""), "formula": u["formula"], "mat_detail": md,
                    "mat": mat_cost, "labor": labor, "hours": hours, "detail": detail,
                    "usage": (md.get("usage") if md else None),
                    "usage_unit": (md.get("usage_unit") if md else None),
                    "tech_requirements": list(p.get("tech_requirements") or []),
                    "process_requirements": list(p.get("process_requirements") or []),
                    "tech_requirement": "；".join(str(x).strip() for x in (p.get("tech_requirements") or []) if str(x).strip()),
                    "process_requirement": "；".join(str(x).strip() for x in (p.get("process_requirements") or []) if str(x).strip()),
                    **_host_fields}
        finally:
            # 还原单层用量，避免污染原 part（界面/导出仍展示单层用量，成本已按有效用量放大）
            if _scaled:
                p["qty"] = _orig_qty

    def _attach_hosted(leaf, p, comp_code, mul=1):
        """把挂在「部件宿主」下的子件挂到该叶子节点上（2026-11-04）。

        只对 parent 指向部件行的情况生效（hosted_parts / _asm_under_part 由上面算好）；
        没有子件时原样返回 —— 历史数据的树形状与金额逐字不变。
        金额在这里就地累加到宿主叶子（与 mat_by_host 同口径），外层 build_asm /
        产品汇总照常再累加一次，不会重复计入。
        """
        if not (hosted_parts or _asm_under_part):
            return leaf
        if str(p.get("category") or "") == "材料":
            return leaf
        hk = str(p.get("node_key") or p.get("part_no") or p.get("name") or "").strip()
        if not hk or (hk not in hosted_parts and hk not in _asm_under_part):
            return leaf
        kids = []
        for cp in (hosted_parts.get(hk) or []):
            if cp is p:                       # 脏数据：自己挂自己，跳过防死循环
                continue
            cl = make_leaf(cp, comp_code, mul)
            cl["_tpl_match"] = cp.get("_tpl_match") or ""
            ck = str(cp.get("node_key") or cp.get("part_no") or cp.get("name") or "").strip()
            for mr in (mat_by_host.get(ck) or []):
                ml = make_leaf(mr, comp_code, mul)
                cl.setdefault("children", []).append(ml)
                for f in ("mat", "labor", "hours", "w_net", "w_gross"):
                    cl[f] = cl.get(f, 0.0) + (ml.get(f, 0.0) or 0.0)
                cl["w_basis"] = cl.get("w_basis", 0.0) + (ml.get("w_total", 0.0) or 0.0)
            kids.append(cl)
        for an in (_asm_under_part.get(hk) or []):
            kids.append(build_asm(an, mul))
        if not kids:
            return leaf
        leaf.setdefault("children", [])
        for k in kids:
            leaf["children"].append(k)
            for f in ("mat", "labor", "hours", "w_net", "w_gross", "w_basis"):
                leaf[f] = leaf.get(f, 0.0) + (k.get(f, 0.0) or 0.0)
            if k.get("detail"):
                leaf["detail"] = ((leaf["detail"] + " | " + k["detail"])
                                  if leaf.get("detail") else k["detail"])
        # ★ 2026-11-13（用户红标注「侧板和子件的数据反了」）：母件（宿主自制件）的
        #   「用量」是这件产品要用**几件**（件数/个）；材料耗量（0.5642 平方）属于它下面
        #   派生的材料行。旧口径把材料面积挂在母件、件数挂在材料行，界面上看就是「反了」。
        #   只在**真有材料子行**时改，普通部件行口径一字不动。
        if any(k.get("_selfmat") or str(k.get("category") or "") == "材料" for k in kids):
            leaf["usage"] = float(leaf.get("qty") or 1)
            leaf["usage_unit"] = "个"
        return leaf

    def make_leaf(p, comp_code, mul=1):
        """叶子节点 + 「部件当宿主」的子件挂载（2026-11-04，见 _attach_hosted）。"""
        return _attach_hosted(_make_leaf(p, comp_code, mul), p, comp_code, mul)

    def build_asm(name, mul=1):
        sp = asm_specs.get(name, {"name": name, "part_no": "", "qty": 1})
        # ★★ 2026-11-06（同名部件不再折叠）：`name` 可能是 disambiguate 键
        #   「二层次卧床背景#A2」，但界面要显示的是中文名 `sp["name"]`。
        #   node_key 仍取图号，可区分同名件的两个节点与两份 erp_bom_link。
        _disp = str(sp.get("name") or name).strip() or name
        node = {"name": _disp, "type": "assembly", "part_no": sp.get("part_no", ""),
                # 部件节点带自己的来源图号，页面「图号」列与图纸跳转都靠它；
                # 旧版只带 part_no，树上的部件行全被后置归一逻辑补成首个子件号。
                "drawing_no": sp.get("drawing_no", ""),
                # 部件行的 node_key 就是它的图号（部件表不参与重号消歧，与明细栏本体行同号
                # —— bom_tree._will_build_asm_node 正是靠这个同号判断「本体已由部件节点累加」）
                "node_key": str(sp.get("node_key") or sp.get("part_no", "") or ""),
                # ★ 2026-11-06：把归组键带上，供上层按「部件键」而不是「名字」定位
                "_spec_key": name,
                "qty": sp.get("qty", 1), "children": [], "mat": 0.0, "labor": 0.0,
                "hours": 0.0, "detail": "", "w_net": 0.0, "w_gross": 0.0, "w_basis": 0.0,
                "spec": sp.get("spec", ""), "material": sp.get("material", ""),
                # ★ 2026-11-27：部件行手工改的 ERP 编码/状态必须带到树节点，
                #   否则 assemblies_json 已保存新号，页面重新建树仍显示旧号/空。
                "erp_material_code": sp.get("erp_material_code", ""),
                "erp_match_status": sp.get("erp_match_status", ""),
                "sort_code": sp.get("sort_code", ""),
                # ★ 2026-10-21 用户口径：类型与材质分列（part_type 见 biz_part_type.py）。
                #   部件节点也要带「方管 / PLY18 / 银镜」，否则子件行的类型列永远空。
                "part_type": sp.get("part_type", ""),
                "material_tag": _mtag(sp.get("material_tag")),
                "make_type": sp.get("make_type", ""),
                "process_routes": [str(x).strip() for x in (sp.get("process_routes") or []) if str(x).strip()],
                "feed_route": str(sp.get("feed_route") or "").strip(),
                "tech_requirements": list(sp.get("tech_requirements") or []),
                "process_requirements": list(sp.get("process_requirements") or []),
                "tech_requirement": "；".join(str(x).strip() for x in (sp.get("tech_requirements") or []) if str(x).strip()),
                "process_requirement": "；".join(str(x).strip() for x in (sp.get("process_requirements") or []) if str(x).strip()),
                # ★ 2026-10-29 部件名语义匹配留痕（精确/规则/AI）→ 界面「🔗模板」徽标
                "_tpl_match": sp.get("_tpl_match") or ""}
        # 直属子件：有效用量 = 部件自身用量 × 部件层级倍率 mul
        for p in parts_by_asm.get(name, []):
            leaf = make_leaf(p, name, mul)
            # ★ 2026-10-29 部件名语义匹配留痕 → 界面「🔗模板」徽标
            leaf["_tpl_match"] = p.get("_tpl_match") or ""
            # ★ 2026-10-30c（用户口径「派生材料挂所属部件」）：宿主是部件行 → 材料行
            #   直接挂到该叶子下（树里「门板 → 北美樱桃/封边条」）；金额照常累加到
            #   部件节点（口径与平级挂载一致，comp_code 仍传部件名，工序匹配不变）。
            _hk = str(p.get("node_key") or p.get("part_no") or p.get("name") or "").strip()
            if _hk in mat_by_host:
                leaf.setdefault("children", [])
                for _mr in mat_by_host[_hk]:
                    _ml = make_leaf(_mr, name, mul)
                    _ml["_tpl_match"] = _mr.get("_tpl_match") or ""
                    leaf["children"].append(_ml)
                    node["mat"] += _ml["mat"]
                    node["labor"] += _ml["labor"]
                    node["hours"] += _ml["hours"]
                    node["w_net"] += _ml["w_net"]
                    node["w_gross"] += _ml["w_gross"]
                    node["w_basis"] += _ml["w_total"]
                    if node["detail"] and _ml["detail"]:
                        node["detail"] = node["detail"] + " | " + _ml["detail"]
                    elif _ml["detail"]:
                        node["detail"] = _ml["detail"]
            node["children"].append(leaf)
            node["mat"] += leaf["mat"]
            node["labor"] += leaf["labor"]
            node["hours"] += leaf["hours"]
            node["w_net"] += leaf["w_net"]
            node["w_gross"] += leaf["w_gross"]
            node["w_basis"] += leaf["w_total"]
            if node["detail"] and leaf["detail"]:
                node["detail"] = node["detail"] + " | " + leaf["detail"]
            elif leaf["detail"]:
                node["detail"] = leaf["detail"]
        # 子部件（递归：部件套部件）—— 倍率累乘子部件自身用量，子件层用量自然随父件放大
        for ch in children_of.get(name, []):
            try:
                _chq = max(int(float(asm_specs.get(ch, {}).get("qty", 1) or 1)), 1)
            except (ValueError, TypeError):
                _chq = 1
            sub = build_asm(ch, mul * _chq)
            node["children"].append(sub)
            node["mat"] += sub["mat"]
            node["labor"] += sub["labor"]
            node["hours"] += sub["hours"]
            node["w_net"] += sub["w_net"]
            node["w_gross"] += sub["w_gross"]
            node["w_basis"] += sub["w_basis"]
            _chn = str((asm_specs.get(ch) or {}).get("name") or ch)
            node["detail"] = (node["detail"] + f" | 含子部件 {_chn}") if node["detail"] else f"含子部件 {_chn}"
        # 本部件自身的工序：只认行上由 craft_rules 落好的 processes。
        # ★ 2026-11-25（用户口径「工序只能从规则出来」）：删除「没显式工序 →
        #   组装 × 直属部件数」的历史兜底；规则没命中就留空，装配费按 0 进缺口。
        _explicit = []
        for _it in (sp.get("processes") or []):
            _nm = _it.get("name") if isinstance(_it, dict) else _it
            _tm = _it.get("times", 1) if isinstance(_it, dict) else 1
            _nm = str(_nm or "").strip()
            if not _nm:
                continue
            try:
                _tm = max(int(float(_tm or 1)), 1)
            except (ValueError, TypeError):
                _tm = 1
            _explicit.append((_nm, _tm))
        node["procs"] = [{"name": _n, "times": _t} for _n, _t in _explicit]
        # 部件自身工序基数：沿用历史口径「组装 × 直属子件数」，基数用部件自身用量(sp["qty"])。
        # 说明：本次改动只给「叶子部件层用量」加了父件级联(mul)，装配费基数保持原样，
        # 避免改动 CAD 路径既有的装配费计算（最小改动原则）。
        try:
            _qty = max(int(float(sp.get("qty", 1) or 1)), 1)
        except (ValueError, TypeError):
            _qty = 1
        _det = []
        # ★ 2026-12-03：台账有该父阶的工序时，装配节点自身加工费按台账算
        #   （台账单位加工价 × 用量），与 BOR 父阶加工价完全相同。
        _bu = _bor_unit_of(node.get("node_key"), sp.get("part_no"), _disp, name)
        if _bu is not None:
            node["labor"] += _bu * _qty
            _det.append("按BOR台账")
        else:
            for _pn, _tm in _explicit:
                node["labor"] += proc_db.price_of(_pn, comp_code=name) * _tm * _qty
                node["hours"] += proc_db.hours_of(_pn, comp_code=name) * _tm * _qty
                _det.append(f"{_pn}×{_tm}")
        _d = " | ".join(_det)
        node["detail"] = (node["detail"] + " | " + _d) if node["detail"] else _d
        # ★ 2026-10-13 用户口径（CAD算料专家规则）：部件(装配件)的「用量」= 件数（个/PCS），
        #   = 它在父件明细栏里的数量(sp["qty"])；**不是** kg 材料累加（那只是统计）。
        #   下层材料毛重累加 w_gross 降级为「重量统计」，不参与齐套/计价。
        node["usage"] = float(node.get("qty") or 1)
        node["usage_unit"] = "个"
        node["w_gross_stat"] = round(float(node.get("w_gross") or 0.0), 4)   # 重量统计（≠用量）
        return node

    # ---- 6. 产品节点（顶层 = 顶层部件 + 仅在子件里出现的部件 + 未分类子件）----
    from common.bom_identity import normalize_product_processes as _norm_prod_procs
    product = {"name": _pname, "type": "product", "children": [],
               "mat": 0.0, "labor": 0.0, "hours": 0.0, "qty": 1,
               "w_net": 0.0, "w_gross": 0.0, "w_basis": 0.0, "detail": "",
               "usage": 1, "usage_unit": "个",
               # 产品默认工序（当前为「入库」）只从统一规则取一次，建树/解析/导出共用。
               "procs": _norm_prod_procs([])}
    # ★ 2026-11-28（BTT1174）：无部件表的图纸只有一个合成产品根（TT床），
    #   `_root_asm` 的「根装配件名必须在 top_asms」判据不一定命中（合成根无子件），
    #   产品节点就会丢掉 spec/net。这里在建树起点兜底抄一次根装配外廓。
    for _ra in (assemblies or []):
        if not isinstance(_ra, dict) or _ra.get("parent_code"):
            continue
        if str(_ra.get("name") or "").strip() != _pname:
            continue
        if _ra.get("spec"):
            product["spec"] = _ra["spec"]
            product["spec_source"] = _ra.get("spec_source")
        # ★ 2026-11-30（BTT1174）：产品根图号必须从合成根/根装配带下来；
        #   旧版产品节点 part_no 为空、drawing_no 被首个 BTT1174-01 子件顶替，
        #   BOM 产品行「件号」显示「—」。
        _rcode = (str(_ra.get("part_no") or _ra.get("drawing_no")
                      or _ra.get("code") or "").strip())
        if _rcode:
            product["part_no"] = _rcode
            product["drawing_no"] = _rcode
        for _nk in ("net_l", "net_w", "net_h"):
            if _ra.get(_nk) not in (None, "", 0, 0.0):
                product[_nk] = _ra[_nk]
        if _ra.get("net_src"):
            product["net_src"] = _ra["net_src"]
        break
    built = set()

    def ensure_top(name):
        if name in built:
            return
        built.add(name)
        # 顶层部件在成品中的用量 = 它自身用量(qty)；子部件会在此基础上继续累乘。
        _sp = asm_specs.get(name, {"qty": 1})
        try:
            _tq = max(int(float(_sp.get("qty", 1) or 1)), 1)
        except (ValueError, TypeError):
            _tq = 1
        product["children"].append(build_asm(name, _tq))

    # ★ 2026-10-26b：单产品无图号前缀时产品名=根装配件（如「二层次卧床头柜」），
    #   该根装配件本身又作为顶层部件被建节点 → 界面上「二层次卧床头柜 总装图」下面
    #   再挂一个同名的「二层次卧床头柜 部件自制图纸」，双重节点、层级错乱。
    #   用户口径：根装配件就是总装图/产品本身，不应再作为子部件出现。
    #   判定：product_name 命中某个 top 层装配件（根装配件名）→ 折叠：
    #   把根装配件的直接子部件提升为产品的顶层部件、根自身不入树；
    #   根自身工序（下料/去毛刺 等）金额并入产品，避免成本漏记/重记。
    _root_asm = (_pname if (_pname and _pname in asm_specs and _pname in top_asms) else "")
    if _root_asm:
        _rn = build_asm(_root_asm, 1)
        # ★ 2026-11-28（BTT1174）：根装配件（TT床）的 spec/net 就是产品外廓，
        #   旧代码只搬 children/labor，产品节点 spec 一直空 → BOM 产品行净尺寸空白。
        #   根装配的 drawing_text_overall / product_three_view 值优先。
        if _rn.get("spec"):
            product["spec"] = _rn["spec"]
            product["spec_source"] = _rn.get("spec_source") or product.get("spec_source")
        # 产品根图号同样以根装配为准，避免被 frame_0 / 首个子件顶替
        _rn_code = (str(_rn.get("part_no") or _rn.get("drawing_no")
                        or _rn.get("code") or "").strip())
        if _rn_code:
            product["part_no"] = _rn_code
            product["drawing_no"] = _rn_code
        for _k in ("net_l", "net_w", "net_h"):
            if _rn.get(_k) not in (None, "", 0, 0.0):
                product[_k] = _rn[_k]
        if _rn.get("net_src"):
            product["net_src"] = _rn["net_src"]
        # 根的直接子部件（柜体/抽屉…）提升为产品顶层 —— 它们已递归建好、含全部下级部件
        for _ch in _rn.get("children", []):
            product["children"].append(_ch)
        # ★ 2026-10-29 修复（用户实报：主卧L型衣柜下「门板/合页/衣通/拉手」各出现两行）：
        #   根装配件的**直属部件**在上面的 build_asm(_root_asm) 里已经生成并并入
        #   _rn["children"]，旧代码又单独 make_leaf 追加一遍 → 同名两行、金额也双倍计入。
        #   这里不再重复追加（_rn 的子节点就是全部直属部件 + 子部件）。
        #   只并入「根自身相对子部件多出来的」工序金额（根无自有材料，mat/w 全来自子部件）
        _child_labor = sum(c.get("labor", 0.0) for c in _rn.get("children", []))
        _child_hours = sum(c.get("hours", 0.0) for c in _rn.get("children", []))
        product["labor"] += (_rn.get("labor", 0.0) - _child_labor)
        product["hours"] += (_rn.get("hours", 0.0) - _child_hours)
        if _rn.get("detail"):
            product["detail"] = ((product["detail"] + " | " + _rn["detail"])
                                 if product.get("detail") else _rn["detail"])
        built.add(_root_asm)          # 标记已建，避免下方循环重复建同名根节点

    for nm in top_asms:
        ensure_top(nm)
    # 仅在子件里出现、未在任何 assembly 规格里、又不是「未分类」的部件 → 作为顶层部件建树
    # ★ 2026-11-04：名字命中「部件宿主」的分组不再单起节点 —— 它的子件已经挂到宿主叶子下。
    for name in parts_by_asm:
        if name not in asm_specs and name != "未分类" and name not in hosted_names:
            ensure_top(name)
    # 「未分类」部件直接挂在产品下。
    # ⚠ 这里**只 append、不累加**：下面 `for node in product["children"]` 会统一累加一遍。
    # 曾经这里先累加一次、下面再累加一次 → 所有 parent 为空、直接挂产品下的部件
    # （本次 vlmlist 的 19 个外购行）被**双倍计价**，产品材料费虚高 465 元。
    # ★ 2026-11-04（用户实报：无锡26040277 混油柜单「二层次卧床头柜才是产品的总装图」）：
    #   上面的 _root_asm 只认**部件表(assemblies)里的根装配件**。但无明细栏的深化图纸走
    #   AI 直出时根本没有部件表（实测 asms=0、26 行全在 parts 且 parent 全空），标题栏
    #   产品名那条行就躺在「未分类」部件堆里 → 产品行下面又冒出一条同名的 1.1.1
    #   「部件自制图纸」。同口径折叠：产品名命中的那条**顶层部件行**（parent 为空、
    #   且整组只此一条）就是总装图/产品本身，行不入树。
    _root_part = None
    if _pname and "未分类" in parts_by_asm:
        _cand = [p for p in parts_by_asm["未分类"]
                 if str(p.get("name") or "").strip() == _pname
                 and not str(p.get("parent") or p.get("source") or "").strip()]
        if len(_cand) == 1:
            _root_part = _cand[0]
    # ★ 2026-11-20（用户口径「产品行就一个餐边柜，总装图，长宽高 600/280/1450」）：
    #   根件行折进产品节点时，规格/图号必须跟着搬上去 —— 否则产品节点没有 spec，
    #   界面「规格/净长/净宽/净高」四列全空（净长净宽净高原样靠 spec 拆位）。
    if _root_part is not None:
        _rps = str(_root_part.get("spec") or "").strip()
        if _rps:
            product["spec"] = _rps
            product["spec_source"] = _root_part.get("spec_source") or ""
            if _root_part.get("dim_evidence"):
                product["dim_evidence"] = _root_part["dim_evidence"]
        _rno = str(_root_part.get("part_no") or "").strip()
        if _rno:
            product["part_no"] = _rno
        product["_is_product_row"] = True
        # ★ 2026-11-26（用户实报：上传沙发照片后产品行没有净尺寸/轮廓）：
        #   产品根件已由图片几何层写入 net_* / outline_mm，不能只搬 spec ——
        #   否则产品节点有规格串、净长/净宽/净高仍按空值走，3D 总装也没有产品外廓。
        for _dk in ("net_l", "net_w", "net_h", "net_src", "outline_mm", "ai_dims",
                    "dim_evidence", "_estimated", "_ai_image_bom"):
            if _root_part.get(_dk) not in (None, "", [], {}):
                product[_dk] = _root_part.get(_dk)
        if _root_part.get("make_type"):
            product["make_type"] = _root_part["make_type"]

    if "未分类" in parts_by_asm:
        for p in parts_by_asm["未分类"]:
            if _root_part is not None and p is _root_part:
                # 根件行的材料子件改为**产品直属子件**：金额交给下面的统一累加循环计一次，
                # 这里不手工加（2026-10-29「双倍计价 465 元」的同一口径）。
                _rhk = str(p.get("node_key") or p.get("part_no") or p.get("name") or "").strip()
                for _mr in (mat_by_host.get(_rhk) or []):
                    _ml = make_leaf(_mr, "未分类")
                    _ml["_tpl_match"] = _mr.get("_tpl_match") or ""
                    product["children"].append(_ml)
                    product["detail"] = ((product["detail"] + " | " + _ml["detail"])
                                         if product.get("detail") else _ml["detail"])
                # 根件行自身还有没被移挂到材料行上的工序时，金额与工序串并入产品行
                _rl = make_leaf(p, "未分类")
                product["mat"] += _rl.get("mat", 0.0)
                product["labor"] += _rl.get("labor", 0.0)
                product["hours"] += _rl.get("hours", 0.0)
                product["w_net"] += _rl.get("w_net", 0.0)
                product["w_gross"] += _rl.get("w_gross", 0.0)
                product["w_basis"] += _rl.get("w_total", 0.0)
                if _rl.get("detail"):
                    product["detail"] = ((product["detail"] + " | " + _rl["detail"])
                                         if product.get("detail") else _rl["detail"])
                continue
            leaf = make_leaf(p, "未分类")
            # ★ 2026-10-29 部件名语义匹配留痕 → 界面「🔗模板」徽标
            leaf["_tpl_match"] = p.get("_tpl_match") or ""
            # ★ 2026-10-30c：未分类部件也可能是宿主（材料行挂它下面，金额并入产品）
            _hk = str(p.get("node_key") or p.get("part_no") or p.get("name") or "").strip()
            if _hk in mat_by_host:
                leaf.setdefault("children", [])
                for _mr in mat_by_host[_hk]:
                    _ml = make_leaf(_mr, "未分类")
                    _ml["_tpl_match"] = _mr.get("_tpl_match") or ""
                    leaf["children"].append(_ml)
                    product["mat"] += _ml["mat"]
                    product["labor"] += _ml["labor"]
                    product["hours"] += _ml["hours"]
                    product["w_net"] += _ml["w_net"]
                    product["w_gross"] += _ml["w_gross"]
                    product["w_basis"] += _ml["w_total"]
                    product["detail"] = ((product["detail"] + " | " + _ml["detail"])
                                         if product.get("detail") else _ml["detail"])
            product["children"].append(leaf)
            # detail（工序串）仍在这里拼 —— 下面的循环不处理 detail，避免丢信息
            product["detail"] = ((product["detail"] + " | " + leaf["detail"])
                                 if product.get("detail") else leaf["detail"])

    for node in product["children"]:
        product["mat"] += node["mat"]
        product["labor"] += node["labor"]
        product["hours"] += node["hours"]
        product["w_net"] += node.get("w_net", 0.0)
        product["w_gross"] += node.get("w_gross", 0.0)
        product["w_basis"] += node.get("w_basis", 0.0)
    # ★ 2026-10-29（图框占位产品不给总装费）：②d 把图框判成「产品总装图」、但 VLM
    #   一个下级构件都没读出时，cad_recognize 只补了一条**部件口占位行**
    #   （`_frame_placeholder=True`）。这种产品没有任何已知材料/工序，按老口径再加一道
    #   「总装」费（实测 5 元）就是**凭空估价** —— 违反项目铁律「缺数据按 0 计、必须上报」。
    #   判据用「无子件 + 本组部件全是指占位行」，真实产品（哪怕只有 1 件）不受影响。
    _ph_only = (not product["children"]
                and bool(assemblies)
                and all(bool(a.get("_frame_placeholder")) for a in (assemblies or [])))
    if _ph_only:
        product["frame_placeholder"] = True
        product["detail"] = ((product["detail"] + " | ") if product.get("detail") else "") \
            + "总装图占位（未读出构件·金额 0·待人工补录）"
    else:
        product["labor"] += proc_db.price_of("总装", comp_code=product["name"])
        product["hours"] += proc_db.hours_of("总装", comp_code=product["name"]) * product["qty"]
        # 产品默认工序从统一规则取（当前规则为「包装」），不再硬编码。
        _prod_default = str((_norm_prod_procs([])[0] or {}).get("name") or "包装")
        product["labor"] += proc_db.price_of(_prod_default, comp_code=product["name"])
        product["hours"] += proc_db.hours_of(_prod_default, comp_code=product["name"]) * product["qty"]
    product["cost"] = cost_summary(product)
    _flush_gaps()          # 汇总输出数据缺口（同类合并，不逐部件刷屏）
    return product
def cost_summary(product, rates=None):
    """完整报价口径：材料费 + 人工费 → + 销售/管理/财务费用 = 总成本。

    口径（界面可调）：
      材料费 = Σ(用量×(1+损耗率) →采购单位→×采购单价)  —— 废料也要买，所以损耗并进材料费
      人工费 = Σ工序次数 × 工序单价
      销售 / 管理 / 财务费用 =(材料费+人工费) × 各自费率
    `waste` 是材料费里已含的损耗金额（拆分展示用，不重复计入 total）：
      材料费由含损用量算出，故 waste = 材料费 × 损耗率 ÷ (1+损耗率)。
    返回 dict，含各分项金额与费率，界面与导出共用同一套口径。"""
    r = dict(CONFIG.get("overhead", {}) or {})
    r.update({k: float(v) for k, v in (rates or {}).items()})
    waste = float(r.get("waste_rate", 0.0) or 0.0)
    sales_r = float(r.get("sales", 0.0) or 0.0)
    admin_r = float(r.get("admin", 0.0) or 0.0)
    fin_r = float(r.get("finance", 0.0) or 0.0)

    mat = float(product.get("mat", 0.0))
    labor = float(product.get("labor", 0.0))
    base = mat + labor
    # 材料费已含损耗；这里只把损耗部分拆出来给界面/报价明细看，不参与 total 二次相加。
    waste_fee = mat * waste / (1.0 + waste) if (1.0 + waste) else 0.0
    sales = base * sales_r
    admin = base * admin_r
    finance = base * fin_r
    period = sales + admin + finance
    return {"waste_rate": waste, "sales_rate": sales_r, "admin_rate": admin_r,
            "finance_rate": fin_r, "mat": mat, "labor": labor, "base": base,
            "waste": waste_fee,
            "sales": sales, "admin": admin, "finance": finance,
            "period": period, "total": base + period}
def unit_cells(md):
    """把材料费明细摊成 6 个单元格：用量单位/用量/采购单位/采购量/换算说明/采购单价。
    汇总行（产品/部件）跨物料无法统一单位，显示占位符并指向明细。
    部件行的用量单位来自图纸标注或物料库；若两者皆无则显式报「缺单位」，绝不静默空白。"""
    if not md:
        return ["—", "—", "—", "—", "多物料汇总见明细", "—"]
    u = unit_label(md.get("usage_unit", "")) or "缺单位"
    pu = unit_label(md.get("purchase_unit", "")) or "—"
    price = round(md.get("price", 0.0), 4)
    if not md.get("ok"):
        # ★ 2026-10-14：用量列保持数值（与页面用量列一致）——旧版在数值列塞
        #   一长串「缺…换算」文本（GMAS V1 之前的老口径文案），页面同列是数字，
        #   两边对不上。缺的原因只进「换算说明」列与数据缺口表。
        _uu = md.get("usage")
        try:
            _uu = round(float(_uu), 4) if _uu is not None else 0
        except (TypeError, ValueError):
            _uu = 0
        _why = (md.get("conv") or "").strip()
        _rsn = (md.get("reason") or "").strip()
        if _rsn and _rsn not in _why:
            _why = (_why + "｜" + _rsn) if _why else _rsn
        return [u, _uu, pu, "—", _why or "—", price]
    # ★ 2026-10-12 修复导出崩溃 KeyError: 'usage'：部件行（不参与几何量算 1:1）的
    #   mat_detail 是 {"ok": True, ...} 但没有 usage/buy_qty 键，这里直读就 500。
    #   改为 .get 缺省 0，任何来源的明细都导得出去。
    return [u, round(md.get("usage") or 0, 4), pu, round(md.get("buy_qty") or 0, 6),
            md.get("conv", "") or "—", price]
def _mat_disp_for(node):
    """Excel「材质」列的显示值：`中文名（品号）`。**只改导出文本，计价键不动**。

    ★ 2026-11-02 用户口径（「导出也换中文，编号跟在括号里」）：拆单物料的计价键就是 ERP 品号
      （纯数字，「混油多层板」库里同名 5 行、只有品号能区分），以前导出直接打数字，
      车间/采购拿着表看不出是什么料。
    · 叶子行（部件/材料行）的显示名由 `make_leaf` 附在节点上（`_mat_disp`）；
    · 项目/产品/部件行的材质是父级继承值，现场查一次物料库（MaterialDB 进程内缓存）；
    · 查库失败或名称等于键 → 原样输出键，绝不因为显示名把行弄空、也绝不猜。
    · 纯品号那列仍走「ERP编码」列（`erp_material_code`），机器对账口径一个字没变。
    """
    _d = str(node.get("_mat_disp") or "").strip()
    if _d:
        return _d
    _m = str(node.get("material") or "").strip()
    if not _m:
        return ""
    try:
        return material_db().display_name(_m)
    except Exception:                                            # noqa: BLE001
        return _m
def flatten(node, level, rows, _root=None):
    """把树节点摊平成一维 Excel 行（与 bom_tree 同口径，单一事实来源）。

    ★ 2026-10-21：列对齐 26 列（BOM_HEADER 新增 ERP编码，紧贴「材质」之后，与界面列序一致；
      另新增「类型」part_type，紧贴「材质」之前）。五个行分支同步插入，表头与数据不错位。
       · 项目根 / 产品行：取 drawings 级 requirements（图框抽出的技术要求·工艺要求），
         跟着「总装图号」一起写进树，满足「根据对应图号写入」。
       · 其余部件行：取该节点自身 tech_requirements / process_requirements
         （VLM 逐件抽取时若有则填，否则留空，绝不编造）。"""
    if _root is None:
        _root = node
    indent = "    " * level
    # ★ 2026-11-14 图号列只取真图号（「得跟图纸对上，来源入口」）。
    #   旧写法 `drawing_no or part_no` 会把部件号填进「图号」列 —— part_no 是明细栏的
    #   部件号/代号，不是图纸图号，两者对不上时图号列显示的就是假图号。
    #   真图号缺失 → 留空，由缺口面板列出待补（绝不拿 part_no / code 顶替）。
    _no = str(node.get("drawing_no") or "").strip()
    # ★ 2026-10-12：层级列=「点分数字路径 + 类型标记」，web 与 Excel 同一来源。
    #   数字路径来自 node["level_path"]（build_tree 统一打号），缺省回退纯标记。
    _lp = node.get("level_path", "")
    _lp_pre = (_lp + "  ") if _lp else ""
    # ---- 技术要求 / 工艺要求 两列文本 ----
    # ★ 2026-10-13 修正（用户）：图纸级 requirements 是「图纸通用技术要求」，
    #   只在 BOM 确认页 #bom-req 面板整体展示；树状表列只放「该节点自身」的
    #   tech_requirements / process_requirements（VLM 逐件抽取时若有则填，否则留空，
    #   绝不把通用要求合并/复制到每个部件——用户明确反对「合并」）。
    _tech = "；".join(str(x).strip() for x in (node.get("tech_requirements") or []) if str(x).strip())
    _proc = "；".join(str(x).strip() for x in (node.get("process_requirements") or []) if str(x).strip())
    # ★ 2026-10-21：ERP 编码（ERP 物料编码，界面 BOM 表同名列）；项目/产品/部件行无物料编码时留空
    _erp = str(node.get("erp_material_code") or "").strip()
    # ★ 2026-10-21：构件/板件类型（方管/圆管/PLY18/银镜/木饰面/铰链…），与 material 分列
    _pt = str(node.get("part_type") or "").strip()
    _req_tail = [_tech, _proc]
    if node["type"] == "project":
        # ★ 项目根（整体文件）。金额=各产品累加，工序列不填（总装归各产品）。
        rows.append([indent + _lp_pre + "▤ 项目", node["name"], _no, "", _pt, "", _erp,
                     "", "", node.get("qty", 1),
                     round(node.get("w_net", 0), 4), round(node.get("w_gross", 0), 4)]
                    + unit_cells(None)
                    + [round(node["mat"], 2), "", round(node.get("hours", 0), 3),
                       round(node["labor"], 2),
                       round(node["mat"] + node["labor"], 2), "= 各产品累加"]
                    + _req_tail)
    elif node["type"] == "product":
        # ★ 2026-10-13 用户口径：产品行=纯分组标题 —— 层级格不编号、金额格不汇总下层
        #   （部件行层级号不变；产品级金额看项目行/成本汇总，避免两级重复汇总）。
        rows.append([indent + "▣ 产品", node["name"], _no, "", _pt, "", _erp,
                     "", node.get("make_type", ""), node["qty"],
                     round(node.get("w_net", 0), 4), round(node.get("w_gross", 0), 4)]
                    + ["个", round(node.get("usage") or node.get("qty") or 1, 4),
                       "—", "—", "产品用量=件数(个)；下层材料毛重见「毛用量(kg)」列", "—"]
                    # ★ 2026-10-14：产品行补 材料费/人工费/小计（= 该产品节点汇总），
                    #   与页面产品行、「按部件汇总」表一致——旧版这里全空，页面显示
                    #   783.39/79.7 而 Excel 空白，用户侧两处对不上。
                    + [round(node["mat"], 2), "", round(node.get("hours", 0), 3),
                       round(node["labor"], 2),
                       round(node["mat"] + node["labor"], 2),
                       "= 产品汇总（材料费=下层部件累加，人工费=各部件事累加）"]
                    + _req_tail)
    elif node["type"] == "assembly":
        # ★ 2026-10-12：部件行【不卷连累加】下属部件/外购件的材料费——材料费只在各自
        #   叶子行（原材料/外购件/工序件）体现，部件行只计人工（labor）；产品总材料费由
        #   顶部产品行(node.mat)与「成本汇总」表单独给出，避免「卷连累加外购费用」。
        # ★ 2026-10-13 用户口径：部件用量 = 件数（个/PCS）= 明细栏数量；
        #   下层材料毛重只是统计（不齐套、不计价），看在「毛用量(kg)」列。
        rows.append([indent + _lp_pre + "▢ 部件", node["name"], _no, node.get("spec", ""),
                     _pt, _mat_disp_for(node), _erp, node.get("shape", ""),
                     node.get("make_type", ""), node["qty"],
                     round(node.get("w_net", 0), 4), round(node.get("w_gross", 0), 4)]
                    + [node.get("usage_unit") or "个", round(node.get("usage") or 0, 4),
                       "—", "—", "部件用量=件数(个)；下层材料毛重见「毛用量(kg)」列", "—"]
                    + [0.0, node.get("detail", ""), round(node.get("hours", 0), 3),
                       round(node["labor"], 2),
                       round(node["labor"], 2), "= 装配只计人工，材料费见下属部件"]
                    + _req_tail)
    elif node["type"] == "外购成品":
        # ★ 总装图但无明细表 / 无上级图纸 → 买来的成品，本厂不再加工、不再展开
        rows.append([indent + _lp_pre + "◇ 外购成品", node["name"], _no, node.get("spec", ""),
                     _pt, _mat_disp_for(node), _erp, node.get("shape", ""),
                     node.get("make_type", ""), node["qty"],
                     round(node.get("w_net", 0), 4), round(node.get("w_gross", 0), 4)]
                    + ["个", round(node.get("usage") or node.get("qty") or 1, 4),
                       "—", "—", "外购成品：按件(PCS)计，不再展开", "—"]
                    + [round(node["mat"], 2), "外购·无加工", round(node.get("hours", 0), 3),
                       round(node["labor"], 2),
                       round(node["mat"] + node["labor"], 2), "= 买来的成品，不再展开"]
                    + _req_tail)
    else:
        # ★ 2026-10-13 用户口径：外购件「数量」与「用量」同值（买来的件/材料消耗
        #   只有一套计数）；用量取不到时才回落明细栏件数。
        _pqty = node["qty"]
        if str(node.get("make_type") or "") == "外购" and node.get("usage") is not None:
            try:
                _pqty = round(float(node["usage"]), 4)
            except (TypeError, ValueError):
                pass
        rows.append([indent + _lp_pre + "· 部件", node["name"], _no, node.get("spec", ""),
                     _pt, _mat_disp_for(node), _erp, node.get("shape", ""),
                     node.get("make_type", ""), _pqty,
                     round(node.get("w_net", 0), 4), round(node.get("w_gross", 0), 4)]
                    + unit_cells(node.get("mat_detail"))
                    + [round(node["mat"], 2), node.get("detail", ""), round(node.get("hours", 0), 3),
                       round(node["labor"], 2),
                       round(node["mat"] + node["labor"], 2), node.get("formula", "")]
                    + _req_tail)
    for c in node.get("children", []):
        flatten(c, level + 1, rows, _root)
def _to_qty(v, default=1):
    """把清单里的数量转数值：『24+1』取基数 24（+1 是备件，不计入用料）。

    ⚠ 小数用量必须**保留小数**，绝不 int() 截断——物料清单里 1.2 件板材 / 0.5 件 /
    0.4 块海绵 / 0.25 KG 喷胶棉 是常态。曾写成 int(float(x))：
        1.2→1（少 0.2 件）、0.5→0（归零）、0.4→0（归零）
    而 0 又会被下游 `qty or 1` 兜成 1 —— 0.4 块海绵按 1 块计价 = **放大 2.5 倍**，
    属于项目明令禁止的「静默乱计价」。库里 qty 是 DECIMAL(18,4)，放得下小数。
    """
    if isinstance(v, bool):
        return default
    if isinstance(v, (int, float)):
        f = float(v)
    else:
        s = str(v or "").strip()
        if not s:
            return default
        m = re.match(r"\s*(\d+(?:\.\d+)?)", s)
        if not m:
            return default
        f = float(m.group(1))
    return int(f) if float(f).is_integer() else round(f, 4)
_to_int = _to_qty      # 兼容旧调用名（语义已变：现在返回 int|float）
def normalize_bom_ids(parts, assemblies=None, log=None):
    """BOM 标识唯一化（幂等）：**图号保持图纸原样（允许重复）**，重复行用内部行键 node_key 区分。

    为什么必须有这一步（2026-10-10 实测事故，A项目图纸）：
      · 一份记录合了多张图（FBSA2A24006 / 24005 / 24001 / FHLBD13A24001），
        每张图都有「夹具主体 / 夹具组件 / 后夹板」→ 27 个部件里 9 个重名。
        前端 buildBomTree() 拿「部件名」当主键（byName[name]），重名时后写覆盖前写
        → 一半部件挂错父节点甚至整棵子树被吞掉，树上看到的是塌的。
      · 材料行 part_no 直接取材质名（316L / TPR），同材质多部件 → 件号重复 10+ 条：
        /api/record/{key}/save 的「件号重复即 400」会拒存整份 BOM（2026-10-23 已改为容错）；
        amtByPart[件号] 金额互相覆盖（所有 316L 行显示同一个金额）。

    ★ 2026-10-29 用户口径改版（「BOM 树形表数据里的图号是可以重复的」）：
      旧规则 ③ 把重复件号改写成「原号-D2 / -D3」，**改的就是界面上的图号** ——
      借图/共用件在两个产品里本来就是同一个图号（立柱板1 在 左/右/双边 同号），
      被硬加 -D2 后与图纸对不上，用户无法核对，导出/ERP 也带着这个假号走。
      现在：**图号一律不改**（rule ③ 下线），行身份唯一性交给内部行键 node_key：
        · node_key 首现 = 图号本身（绝大多数行不变，与老数据完全兼容）；
        · 同号第 2/3 次出现 → 图号#2 / 图号#3（只在内部用，界面上「图号」列仍是原号）；
        · 建树、按行匹配金额/工序、前端保存回写都以 node_key 为准（老数据无 node_key 时
          各调用点一律回落 part_no，行为与改版前逐字相同）。
      assemblies 不参与消歧：装配结构表里的图号与部件明细行里的同号行**是同一个东西**
      （bom_tree._will_build_asm_node 靠这个同号判定「本体已由部件节点累加，本行归零」），
      给部件行加 #2 会让它误以为自己不是本体而**重复算一道加工费**。

    规则（只改标识，不动用量 / 单价 / 几何量）：
      ① 部件「中文名」唯一化 —— 2026-10-12 已移除（见函数内 ① 注释）
      ② 材料行 → 「宿主件号-M1 / -M2」，宿主件号取 _mat_of / _split_from
         —— 材料行**天生没有图号**（part_no 是材质名），属于「无图号→命名一个图号」，
            这条继续保留：编号挂在宿主件号上，与产品/图纸对得上。
      ③ 空图号 → 「ROW{n}」补一个行号（同样是「无图号就要命名」），界面上看得见、
         按图号匹配金额的链路也不会全线失效
      ④ 其余重复图号 → **不改图号**，只补唯一 node_key（2026-10-29 改版）

    返回 (parts, assemblies, changes)；changes 是给界面看的改动清单。
    """
    parts = list(parts or [])
    assemblies = list(assemblies if assemblies is not None else [])
    changes = []

    # ① 部件「中文名」唯一化 —— 2026-10-12 已移除
    #   原逻辑跨「同一文件内全部产品」对中文部件名做全局去重，导致 立柱板1 / 夹具主体 等
    #   同名部件在 左/右/双边 三个产品里被硬加 #1 / #2 /（图号）后缀，污染了树形 BOM 的显示名。
    #   经核对：前端 buildBomTree() 已按 node_key(=图号) 建树并分组（web/index.html:1226-1229），
    #   根本不依赖中文名唯一。因此中文名无需再被改写，直接保留图纸原始名称即可。
    #   （与之配套的 ④ 父件引用同步块一并下线。）

    # ② 材料行件号 = 宿主件号 + -M{n} -------------------------------------
    #    只对**尚未编号**的材料行下手（part_no 还是裸材质名 316L / TPR）；
    #    已经带 -M 后缀的说明编过了，再编一次会无限加后缀（幂等性）。
    host_no = {}
    for p in parts:
        no = str(p.get("part_no") or "").strip()
        if no:
            host_no[no] = True
    for p in parts:
        if str(p.get("category") or "") != "材料":
            continue
        no = str(p.get("part_no") or "").strip()
        if re.search(r"-M\d+$", no):            # 已编号 → 跳过，保证幂等
            continue
        host = str(p.get("_mat_of") or p.get("_split_from") or "").strip()
        if not host or host not in host_no:
            host = str(p.get("parent") or "").strip() or "MAT"
        seq = 1
        while True:
            cand = "%s-M%d" % (host, seq)
            if cand not in host_no:
                break
            seq += 1
        changes.append("材料行件号：%s → %s" % (no, cand))
        p["part_no"] = cand
        host_no[cand] = True

    # ③④ 行身份唯一化：**只补 node_key，绝不改图号** -------------------------
    #   空图号仍要补一个行号（③：没图号就得命名一个，否则「按图号匹配金额」全线失效）；
    #   重复图号不再改名（④：2026-10-29 用户口径「树形表里的图号可以重复」），
    #   重复的只是内部行键 —— node_key 首现取图号本身，再现加 #2/#3。
    #   幂等：已有 node_key 且不冲突的行原样保留（人工在界面保存过的行键不能被重编改掉，
    #   否则改过的层级/金额匹配会错位）。
    seen = {}
    for _i, p in enumerate(parts):
        no = str(p.get("part_no") or "").strip()
        if not no:
            no = "ROW%d" % (_i + 1)
            p["part_no"] = no
            changes.append("无图号行 → 补行号 %s" % no)
        k = str(p.get("node_key") or "").strip()
        if not k or k in seen:
            k = no
            _n = 2
            while k in seen:
                k = "%s#%d" % (no, _n)
                _n += 1
        p["node_key"] = k
        seen[k] = True

    if changes and log is not None:
        log.append("[唯一化] %d 处标识已自动区分（图号保持图纸原样，重复行用内部行键）：%s"
                   % (len(changes), "；".join(changes[:8]))
                   + ("…" if len(changes) > 8 else ""))
    return parts, assemblies, changes
def _ceil_int(v, _min=1):
    """把部件用量转成整数：向上取整，保底 _min。空/脏值按 _min。
    为什么必须整数：界面把部件当装配件显示，1.2 个部件没法装配也没法下单。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return _min
    if f != f or f <= 0:                      # NaN / 0 / 负数 → 保底
        return _min
    # 先定到 6 位小数再进位，避免 1.0000001 这种浮点噪声被当成要进位（曾算出 2）
    return max(_min, int(math.ceil(round(f, 6))))
def decorate_bom_tree(tree, parts=None, proc_prices=None):
    """把 build_tree 的结构树补成「前端可直接渲染」的展示树。

    2026-11-21 用户全前端审计：节点类别、子件计数、派生规格、工序明细与金额、
    母件用量显示全部在这里算一次。`api_cad_parse_parts_tree` 与编辑中的
    `/api/bom/preview-tree` 共用这一份口径。
    """
    _tree = tree or {}
    _parts = [p for p in (parts or []) if isinstance(p, dict)]
    _prices = proc_prices or {}
    # 工序名 → 制程类别（routing_detail.process_category）唯一入口；
    # BOM 表「制程」列与规则页「制程」下拉共用这一份后端映射，前端不自己拆。
    try:
        _pmeta = proc_code_map() or {}
    except Exception:                                   # noqa: BLE001  # silent-by-design: 读不到制程只影响展示列
        _pmeta = {}
    _row_by_key = {}
    for _p in _parts:
        for _k in (str(_p.get("node_key") or "").strip(),
                   str(_p.get("part_no") or "").strip()):
            if _k:
                _row_by_key.setdefault(_k, _p)

    # ★ 2026-11-23（用户口径「规则加 BOM 模板；树形 BOM 也要加这个字段」）：
    #   预览树与正式树同一口径：节点没有模板字段时，按行/节点再做一次规则命中；
    #   名称统一查 bom_template，前端只渲染。模板表读不到就留空，不阻断预览。
    _tpl_names, _br_mod = {}, None
    try:
        from business_logic import biz_bom_template as _btmpl
        from business_logic import bom_rules as _brule
        _tpl_names, _br_mod = _btmpl.name_map(), _brule
    except Exception:                                   # noqa: BLE001  # silent-by-design: 模板/规则读取失败只影响该展示列
        _tpl_names, _br_mod = {}, None

    def _template_fields(_n):
        # ★ 2026-11-25（用户口径「BOM模板只能从规则出来」）：只认规则命中值。
        #   节点/行上已有的 code 只在“规则也命中且一致”时保留，避免旧数据/旧默认模板漏过；
        #   规则没命中就清空（页面留空），不再有 craft→default 三层兜底。
        _code = ""
        _name = str(_n.get("bom_template_name") or "").strip()
        _row = (_row_by_key.get(str(_n.get("node_key") or "").strip())
                or _row_by_key.get(str(_n.get("part_no") or "").strip()) or {})
        if _br_mod is not None:
            try:
                _code = str(_br_mod.match_bom_template(_n) or "").strip()
            except Exception:                           # noqa: BLE001  # silent-by-design: 规则匹配失败不阻断预览
                _code = ""
        if not _code and _row and _br_mod is not None:
            try:
                _code = str(_br_mod.match_bom_template(_row) or "").strip()
            except Exception:                           # noqa: BLE001
                _code = ""
        if _code and not _name:
            _name = _tpl_names.get(_code) or _code
        _n["bom_template_code"] = _code
        _n["bom_template_name"] = _name if _code else ""

    def _kind(_n):
        return "asm" if str((_n or {}).get("type") or (_n or {}).get("kind") or "") in (
            "assembly", "asm") else "part"

    def _is_mat(_n):
        from common.net_dims import is_material_node
        return is_material_node(_n)

    def _is_buy(_n):
        return (str((_n or {}).get("make_type") or "") == "外购"
                or bool((_n or {}).get("_is_standard"))
                or str((_n or {}).get("category") or "").strip() in ("材料", "五金"))

    def _spec(_n):
        _s = str((_n or {}).get("spec") or "").strip()
        if _s:
            return _s
        _r = _row_by_key.get(str((_n or {}).get("node_key") or "").strip()) or {}
        return str(_r.get("spec") or "").strip()

    def _derived_spec(_n):
        _seen, _stack = [], [(_c, 1) for _c in (_n.get("children") or [])]
        while _stack:
            _c, _d = _stack.pop(0)
            if not isinstance(_c, dict) or _d > 8:
                continue
            _s = _spec(_c)
            if _s and _s not in _seen:
                _seen.append(_s)
            for _cc in (_c.get("children") or []):
                _stack.append((_cc, _d + 1))
        if not _seen:
            return "", ""
        if len(_seen) == 1:
            return _seen[0], "该部件/产品无图纸规格，此值由下级规格汇总派生（仅展示）"
        return _seen[0] + " 等 " + str(len(_seen)) + " 种", \
            "该部件/产品无图纸规格，此值由下级规格汇总派生（仅展示）"

    def _proc_display(_n, _depth):
        _k = _kind(_n)
        _arr = list(_n.get("procs") or [])
        # ★ 2026-11-25（用户实报「这四个五金咋变成了部件、加工费还没看到」）：
        #   旧版给**所有**装配节点在无显式工序时兜底补一道「组装×直属部件数」——
        #   外购件（09拉手/铰链/门吸/五金底脚）被结构层标成 assembly 后，
        #   明明没有本厂工序也会凭空多出「组装」chip，而这道工序在 build_asm 里
        #   并不计价（装配费按部件自身 processes 算），界面就成了「有工序、钱是 0」。
        #   外购件不参与本厂装配 → 不给它补这道兜底工序。
        #   外购成品件（五金/其他类，非材料行）连解析期带的「投料/组装」也一起隐藏，
        #   与计价口径（见 _make_leaf 外购分支）保持一致。
        _buy_finished = (_is_buy(_n) and not _is_mat(_n))
        # ★ 2026-11-25（用户口径「工序只能从规则出来」）：
        #   删除装配节点「无工序 → 组装 × 直属部件数」的展示兜底；规则没命中就空。
        _out = []
        for _p in _arr:
            if isinstance(_p, dict):
                _nm = str(_p.get("name") or "").strip()
                _tm = max(1, int(_p.get("times") or 1) or 1)
            else:
                _nm = str(_p or "").strip()
                _tm = 1
            if not _nm:
                continue
            if _buy_finished and _nm in ("投料", "组装"):
                continue
            _u = _prices.get(_nm) or {}
            # ★ 2026-11-25（用户实报「工序那也没法修改价格」的另一半）：价目表按**标准工序名**
            #   存（process_alias：排钻→打孔、开料不改），而图上读到的是原始名。直接按原名查
            #   会查不到 → 工序 chip 显示 ¥0.00、加工费列却是按别名算出来的钱，两处对不上。
            #   这里按同一套别名再兜一次（前端不做归一，只渲染后端给的价）。
            if not _u:
                _u = _prices.get(_norm_proc(_nm)) or {}
            if not isinstance(_u, dict):
                _u = {}
            _price = round(float(_u.get("price") or 0), 4)
            _unit = str(_u.get("unit") or "").strip()
            _hours = round(float(_u.get("hours") or 0), 4)
            _base = (float(_n.get("qty") or 1) if _k == "asm"
                     else (float(_n.get("usage") or 0) if _unit == "kg"
                           else float(_n.get("qty") or 1)))
            _meta = _pmeta.get(_nm) or _pmeta.get(_norm_proc(_nm)) or {}
            _route_cat = str(_meta.get("process_category") or "").strip()
            _out.append({"name": _nm, "times": _tm, "unit": _unit,
                         "price": _price, "hours": _hours,
                         "base": round(_base, 4),
                         "amount": round(_price * _tm * _base, 4),
                         "priced": _price > 0,
                         "process_category": _route_cat})
        return _out

    def _route_categories(_dp, _names=None):
        """把一行/节点的工序按 routing_detail 的 process_category 取第一道有效制程。"""
        _out = []
        for _p in (_dp or []):
            _c = str((_p or {}).get("process_category") or "").strip()
            if _c and _c not in _out:
                _out.append(_c)
                break
        if not _out:
            # 部件节点可能没有 priced display_procs，但 processes 里有工序名；
            # 仍按同一张 proc_code_map 补主制程，不能让「五金配件」这类节点空着。
            for _nm in (_names or []):
                _c = str((_pmeta.get(str(_nm or "").strip()) or {}).get("process_category") or "").strip()
                if _c and _c not in _out:
                    _out.append(_c)
                    break
        return _out

    def _classify(_n, _depth):
        if _depth == 1:
            if _is_mat(_n):
                return "材料"
            if _is_buy(_n):
                return "外购件"
            return "部件自制图纸"
        _cat = str(_n.get("category") or "").strip()
        if _cat == "工序件":
            return "工序件"
        if _cat == "原材料":
            return "原材料"
        if _is_mat(_n):
            return "材料"
        if _is_buy(_n):
            return "外购件"
        return "部件自制" if _kind(_n) == "asm" else "自制件"

    def _decorate(_n, _depth):
        if not isinstance(_n, dict):
            return
        _kids = [x for x in (_n.get("children") or []) if isinstance(x, dict)]
        # build_tree 的结构节点不一定带平铺行的工序；从 _parts 里按行键补上，
        # 这样工序 chips / 产品「工序 N」在编辑预览树里也和加载时一致。
        if not _n.get("procs"):
            _match = _row_by_key.get(str(_n.get("node_key") or "").strip()) \
                or _row_by_key.get(str(_n.get("part_no") or "").strip())
            if _match:
                _mp = _match.get("procs")
                if not _mp:
                    _mp = _match.get("processes")
                if _mp:
                    _n["procs"] = _mp
        _is_mat_node = _is_mat(_n)
        _has_mat_kid = any(_is_mat(x) for x in _kids)
        _md = _n.get("mat_detail") if isinstance(_n.get("mat_detail"), dict) else {}
        _decomp = (str(_md.get("usage_unit") or "") == "—"
                   and bool(re.search(r"已拆为分析材料行", str(_md.get("reason") or "")))
                   and not _is_mat_node)
        _n["node_class"] = _classify(_n, _depth)
        _n["is_asm"] = _kind(_n) == "asm"
        _n["is_material"] = _is_mat_node
        _n["child_asm_count"] = len([x for x in _kids if _kind(x) == "asm"])
        _n["child_part_count"] = len([x for x in _kids if _kind(x) != "asm"])
        _n["has_mat_child"] = bool(_has_mat_kid)
        _n["is_decomposed"] = bool(_decomp)
        _ds, _dt = _derived_spec(_n)
        _n["derived_spec"] = _ds
        _n["derived_spec_tip"] = _dt
        _dp = _proc_display(_n, _depth)
        _n["display_procs"] = _dp
        _n["proc_count"] = len(_dp)
        # ★ 2026-11-30（用户口径「判定规则也加个制程」）：规则里显式配了制程时，
        #   优先用规则落下来的 process_categories；没配才按工序→routing_detail.process_category 去重。
        _src_row = (_row_by_key.get(str(_n.get("node_key") or "").strip())
                    or _row_by_key.get(str(_n.get("part_no") or "").strip())
                    or _row_by_key.get(str(_n.get("name") or "").strip()) or {})
        # 只认“规则引擎”落下来的显式制程；树节点上旧的 display 字段可能是上次
        # 装饰留下的，不能反向覆盖当前规则/工序映射。
        _raw_cats = []
        _live_matched = False
        # ★ 2026-12-04：新模型字段优先；人工保存的 process_routes 是权威。
        if isinstance(_src_row, dict):
            _raw_cats = [str(x).strip() for x in (_src_row.get("process_routes") or [])
                         if str(x).strip()]
        if not _raw_cats and isinstance(_src_row, dict):
            # ★ 2026-12-04：规则是加工制程的同一真源 —— 只要行上没有人工 process_routes，
            #   就实时跑规则；不能再凭旧 process_basis 判断，否则规则改了树不跟。
            try:
                from business_logic.bom_rules import match_process_rules as _mpr
                _rule_row = dict(_src_row) if isinstance(_src_row, dict) else {}
                # 部件节点（assembly）不在 cad_parse_parts 里，_src_row 可能为空；
                # 规则匹配必须拿节点自己的工序/材质/类别，否则会退回旧 feed。
                for _rk in ("name", "part_no", "node_key", "category", "make_type",
                            "material", "procs", "processes", "spec", "edge"):
                    if not _rule_row.get(_rk) and _n.get(_rk):
                        _rule_row[_rk] = _n.get(_rk)
                _live_match = _mpr(_rule_row) or []
                _live_matched = bool(_live_match)
                for _rp in _live_match:
                    for _rc0 in ((_rp or {}).get("route_categories") or []):
                        _rc0 = str(_rc0 or "").strip()
                        if _rc0 and _rc0 not in _raw_cats:
                            _raw_cats.append(_rc0)
                if not _live_match:
                    _raw_cats = _src_row.get("process_categories") or []
            except Exception:                                    # noqa: BLE001
                _raw_cats = _src_row.get("process_categories") or []
        if not _raw_cats and isinstance(_src_row, dict):
            _raw_cats = _src_row.get("process_categories") or []
            if not _raw_cats:
                for _nm in (_src_row.get("processes") or []):
                    _c = str((_pmeta.get(str(_nm or "").strip()) or {}).get("process_category") or "").strip()
                    if _c and _c not in _raw_cats:
                        _raw_cats.append(_c)
                    if _raw_cats:
                        break
        # ★ 2026-12-04（加工制程 / 投料制程拆分）：
        #   process_routes = 本阶自己的加工制程（可多道，规则/人工/工序映射）；
        #   feed_route = 子件对父阶某道加工制程的引用，这里只记偏好，最终由下方
        #   统一按父阶 process_routes 校验，不能把投料当成本阶制程。
        _rc = []
        if isinstance(_raw_cats, (list, tuple)):
            for _c in _raw_cats:
                _c = str(_c or "").strip()
                if _c and _c not in _rc:
                    _rc.append(_c)
        if not _rc and not _live_matched:
            _rc = _route_categories(_dp, _n.get("processes"))
        # ★ 2026-12-04（用户口径「材料不会有加工制程也不能有」）：材料是采购件，
        #   本阶没有制程 —— 规则、工序映射、上一轮落库的老值一律不认，
        #   材料行的加工制程恒为空（投料制程仍按父阶引用，不受影响）。
        if _is_mat_node:
            _rc = []
        _n["process_routes"] = _rc
        _n["process_categories"] = list(_rc)
        _n["process_category_text"] = "、".join(_rc)
        _n["_feed_pref"] = (str((_src_row or {}).get("feed_route") or "").strip()
                            if isinstance(_src_row, dict) else "")
        _n["feed_route"] = ""
        _show_qty = bool(_decomp or _has_mat_kid)
        _n["qty_display"] = round(float(_n.get("qty") or 0), 4)
        _n["usage_display"] = (round(float(_n.get("qty") or 0), 4) if _show_qty
                              else round(float(_n.get("usage") or 0), 4))
        _n["usage_unit_display"] = ("个" if _show_qty
                                    else str(_n.get("usage_unit") or ""))
        _n["n_direct"] = len([x for x in _kids if _kind(x) == "part"])
        # ★ 2026-11-23：BOM 模板代号/名称随节点下发（规则命中，前端只渲染）
        _template_fields(_n)
        # 预生成落库行：前端编辑/保存派生材料行时原样取用，不再自己拼名称/单位/归属。
        _n["save_row"] = build_save_row(_n, _parts)
        for _c in _kids:
            _decorate(_c, _depth + 1)

    def _count(_nodes):
        _asm = _buy = _proc = 0
        for _n in _nodes or []:
            if not isinstance(_n, dict):
                continue
            if _is_buy(_n):
                _buy += 1
            else:
                _asm += 1
            if _kind(_n) == "asm":
                if not _n.get("_phantom"):
                    _proc += len(_n.get("display_procs") or _n.get("procs") or []) or 1
            else:
                _proc += len(_n.get("display_procs") or _n.get("procs") or [])
            _a, _b, _p = _count(_n.get("children") or [])
            _asm += _a
            _buy += _b
            _proc += _p
        return _asm, _buy, _proc

    for _prod in (_tree.get("children") or []):
        if not isinstance(_prod, dict):
            continue
        _template_fields(_prod)
        _kids = [x for x in (_prod.get("children") or []) if isinstance(x, dict)]
        # 产品根顺序：上柜 → 下柜 → 组装/拉手/五金/配件 → 其他（稳定保留后端原序）
        def _root_order(_n):
            _nm = str((_n or {}).get("name") or "")
            if _nm == "上柜":
                return 0
            if _nm == "下柜":
                return 1
            if re.search(r"组装|拉手|五金|配件", _nm):
                return 2
            return 999
        _prod["children"] = sorted(_kids, key=_root_order)
        # 先补全节点展示字段，再按 display/procs 汇总产品计数 —— 否则 build_tree
        # 不把平铺行的工序带上来时，产品「工序 N」会退化成只剩根上的「组装」。
        for _root in (_prod.get("children") or []):
            _decorate(_root, 1)
        _a, _b, _p = _count(_prod.get("children") or [])
        _prod["node_class"] = "总装图"
        _prod["child_asm_count"] = _a
        _prod["child_part_count"] = _b
        _prod["proc_count"] = _p
        # ★ 2026-12-04（用户实报「产品加工制程应该是包装，咋会判定为工具包装」）：
        #   旧顺序是「先按工序名查 ERP 工序主档（proc_code_map 里 `包装` 的 mr_code
        #   被主档填成 `工具包裝`）→ 再拿规则覆盖」，规则一旦没命中就露主档的错名。
        #   规则是唯一真源，先取规则里显式配的 routes[].name，没有再回落工序主档。
        _prod["process_categories"] = []
        try:
            from business_logic.bom_rules import match_process_rules as _pmpr
            _pm = _pmpr(_prod) or []
            _prc = []
            for _x in _pm:
                for _c in ((_x or {}).get("route_categories") or []):
                    _c = str(_c or "").strip()
                    if _c and _c not in _prc:
                        _prc.append(_c)
            if _prc:
                _prod["process_categories"] = _prc
        except Exception:                                        # noqa: BLE001
            pass
        if not _prod["process_categories"]:
            _prod["process_categories"] = _route_categories(_proc_display(_prod, 0), _prod.get("processes"))
        _prod["process_routes"] = list(_prod["process_categories"])
        _prod["feed_route"] = ""
        _prod["process_category_text"] = "、".join(_prod["process_categories"])
        _prod["counts"] = {"asm": _a, "buy": _b, "proc": _p}
        _m = re.search(r"组装\s*×\s*(\d+)", str(_prod.get("detail") or ""))
        _prod["assembly_times"] = int(_m.group(1)) if _m else 0
        _prod["qty_display"] = round(float(_prod.get("qty") or 0), 4)
        _prod["usage_display"] = round(float(_prod.get("usage") or 0), 4)
        _prod["usage_unit_display"] = str(_prod.get("usage_unit") or "")
        _pm = float(_prod.get("mat") or 0)
        _pl = float(_prod.get("labor") or 0)
        _prod["subtotal"] = round(float(_prod.get("subtotal") or 0) or (_pm + _pl), 4)
        _pf = str(_prod.get("product_prefix") or "")
        _prod["gap_rows"] = sum(
            1 for _p in _parts
            if str(_p.get("category") or "") != "材料"
            and (not _pf or str(_p.get("product_prefix") or "") == _pf)
            and ((_p.get("gap_flags") or {}).get("missing_price")))

    _pm = float(_tree.get("mat") or 0)
    _pl = float(_tree.get("labor") or 0)
    _tree["subtotal"] = round(float(_tree.get("subtotal") or 0) or (_pm + _pl), 4)
    _tree["gap_rows"] = sum(_prod.get("gap_rows") or 0 for _prod in (_tree.get("children") or [])
                            if isinstance(_prod, dict))

    # ★ 2026-12-04（加工制程 / 投料制程模型）：
    #   本阶 process_routes 只放自己的加工制程；子件 feed_route 只能从**父阶**
    #   process_routes 里选。旧数据/规则给的投料偏好不合法时回退父阶第一道，
    #   父阶没有制程则留空，绝不把投料另造成本阶的一道新制程。
    def _own_routes(_n):
        # 材料没有本阶加工制程（用户口径 2026-12-04）；它的子件也无从引用，
        # 这里直接返回空，后面 _fix_feed 会按父阶给出投料制程。
        from common.net_dims import is_material_node
        if is_material_node(_n):
            return []
        _out = []
        for _x in ((_n.get("process_routes") or _n.get("process_categories") or [])):
            _x = str(_x or "").strip()
            if _x and _x not in _out:
                _out.append(_x)
        return _out

    def _fix_feed(_n, _parent_routes):
        if not isinstance(_n, dict):
            return
        _own = _own_routes(_n)
        _n["process_routes"] = _own
        _n["process_categories"] = list(_own)
        _n["process_category_text"] = "、".join(_own)
        _pref = str(_n.get("_feed_pref") or "").strip()
        _n["feed_route"] = (_pref if _pref in _parent_routes
                            else (_parent_routes[0] if _parent_routes else ""))
        _n["save_row"] = build_save_row(_n, _parts)
        for _c in (_n.get("children") or []):
            _fix_feed(_c, _own)

    for _prod in (_tree.get("children") or []):
        if not isinstance(_prod, dict):
            continue
        _pown = _own_routes(_prod)
        _prod["process_routes"] = _pown
        _prod["process_categories"] = list(_pown)
        _prod["feed_route"] = ""
        for _root in (_prod.get("children") or []):
            _fix_feed(_root, _pown)

    # 平铺行也挂同一份展示字段，编辑某行时仍可直接读。
    _disp_by_key = {}

    def _collect(_n):
        if not isinstance(_n, dict):
            return
        for _k in (str(_n.get("node_key") or "").strip(),
                   str(_n.get("part_no") or "").strip()):
            if _k:
                _disp_by_key.setdefault(_k, _n)
        for _c in (_n.get("children") or []):
            _collect(_c)

    for _prod in (_tree.get("children") or []):
        _collect(_prod)
    for _row in _parts:
        _dn = (_disp_by_key.get(str(_row.get("node_key") or "").strip())
               or _disp_by_key.get(str(_row.get("part_no") or "").strip()))
        if not _dn:
            continue
        for _fk in ("node_class", "display_procs", "process_categories", "process_routes",
                    "feed_route", "process_category_text",
                    "derived_spec", "derived_spec_tip",
                    "child_asm_count", "child_part_count", "proc_count",
                    "has_mat_child", "is_decomposed", "is_asm", "is_material",
                    "qty_display", "usage_display", "usage_unit_display",
                    "bom_template_code", "bom_template_name"):
            _row[_fk] = _dn.get(_fk)
    return _tree


def derive_bom_panels(parts):
    """BOM 页底部派生汇总（组件分组 / 工序计数），解析落库时算一次。

    返回 `{"by_component": [...], "proc_summary": [...]}`；只做分组与合计，
    不做任何页面展示格式化。前端直接渲染数组。
    """
    def _proc_names(_row):
        _p = (_row or {}).get("processes")
        if not _p:
            _p = ((_row or {}).get("processes_json")
                  or (_row or {}).get("procs"))
        if isinstance(_p, list):
            _arr = _p
        elif isinstance(_p, str):
            _s = _p.strip()
            if not _s:
                _arr = []
            elif _s.startswith("["):
                try:
                    _arr = json.loads(_s)
                except Exception:                          # noqa: BLE001
                    _arr = re.split(r"[\s,，、;；|/·]+", _s)
            else:
                _arr = re.split(r"[\s,，、;；|/·]+", _s)
        else:
            _arr = []
        _out = []
        for _x in _arr or []:
            if isinstance(_x, dict):
                _x = _x.get("name") or _x.get("process") or ""
            _nm = str(_x or "").strip()
            if _nm and _nm not in _out:
                _out.append(_nm)
        return _out

    _by_component = {}
    _proc_summary = {}
    for _p in (parts or []):
        if not isinstance(_p, dict):
            continue
        _parent = str(_p.get("parent") or "").strip() or "产品/无上级"
        _g = _by_component.setdefault(_parent, {
            "parent": _parent, "part_count": 0, "qty_total": 0.0,
            "materials": [], "has_gap": False,
        })
        _g["part_count"] += 1
        try:
            _g["qty_total"] += float(_p.get("qty") or 0)
        except (TypeError, ValueError):
            pass
        _mat = str(_p.get("material") or "").strip()
        if _mat and _mat not in _g["materials"]:
            _g["materials"].append(_mat)
        if ((_p.get("gap_flags") or {}).get("missing_price")):
            _g["has_gap"] = True
        for _pn in _proc_names(_p):
            _proc_summary[_pn] = _proc_summary.get(_pn, 0) + 1

    return {
        "total_parts": len([_p for _p in (parts or []) if isinstance(_p, dict)]),
        "by_component": [
            {"parent": _v["parent"], "part_count": int(_v["part_count"]),
             "qty_total": round(float(_v["qty_total"]), 4),
             "materials": _v["materials"][:3],
             "has_gap": bool(_v["has_gap"])}
            for _v in _by_component.values()
        ],
        "proc_summary": [{"name": _k, "count": int(_v)}
                         for _k, _v in _proc_summary.items()],
    }


def precompute_bom_view(parts, assemblies=None, product_name="", erp_check=False,
                        product_meta=None):
    """解析落库时**一次性**算好 BOM 展示所需的成本视图（2026-11-21 用户口径）。

    背景：页面每次打开都跑 build_tree 取 mat/labor/mat_detail，一张图十几秒；
    用户要求「页面加载的数据，应该在解析 BOM 的时候就一起算好」。本函数在
    `db_save_parse` / `db_write_parse_parts` 的落库唯一漏斗里调用一次，把：
      · 每个部件行的 mat / labor / hours / 缺价标记 / 缺价原因
      · 每个产品（按 product_prefix）的汇总金额
      · 项目级汇总金额
    写回 parts（随 extra_json 落 `cad_parse_parts`），并把同一份视图返回给调用方
    落 `cad_parse_result.bom_view_json`。页面接口只读这些字段，不再建树/重算。

    ★ 2026-11-27（用户实报「一次性保存 146 秒」）：
      erp_check 默认 **False**。本函数在保存主链路上，绝不能同步回查 ERP 主档：
      `apply_row_gaps` 的 force_erp 会对每批编码串行打两个 ERP 接口，单接口
      20s×2 重试；ERP 抖动时光是这一段就能把一次保存拖到 140s+。保存只需要
      本地事实（空编码 = 缺号），非空编码的有效性交给订单 BOM 复核等显式校验入口。
      传 erp_check=True 才保留旧的同步 ERP 校验行为，供离线核查/测试使用。

    返回结构：
      {"version": 1, "parts": {key: {...}}, "products": {prefix: {...}},
       "products_by_name": {name: {...}}, "project": {...}}
    任何异常都返回空视图（页面回落为 0/缺口，不影响解析落库主流程）。
    """
    _parts = list(parts or [])
    _empty = {"version": 1, "parts": {}, "products": {}, "products_by_name": {},
              "project": {"mat": 0.0, "labor": 0.0, "hours": 0.0, "subtotal": 0.0,
                          "cost": {"mat": 0.0, "labor": 0.0, "base": 0.0, "waste": 0.0,
                                   "sales": 0.0, "admin": 0.0, "finance": 0.0,
                                   "period": 0.0, "total": 0.0}},
              "derived_view": {"total_parts": 0, "by_component": [], "proc_summary": []},
              "gap_summary": {"version": "", "rows": 0, "gap_rows": 0, "gap_fields": 0,
                              "missing_price": 0, "missing_erp": 0,
                              "erp_checked": False, "erp_error": ""}}
    if not _parts:
        return _empty

    def _f(v):
        try:
            return float(v or 0)
        except (TypeError, ValueError):
            return 0.0

    def _is_buy(n):
        if not isinstance(n, dict):
            return False
        if str(n.get("make_type") or "") == "外购":
            return True
        if n.get("_selfmat") is True or n.get("_is_standard") is True:
            return True
        return str(n.get("category") or "").strip() in ("材料", "五金")

    def _count_nodes(nodes):
        _asm = _buy = _proc = _gap = 0
        for n in nodes or []:
            if not isinstance(n, dict):
                continue
            if _is_buy(n):
                _buy += 1
            else:
                _asm += 1
            _nt = str(n.get("kind") or n.get("type") or "")
            if _nt in ("asm", "assembly"):
                if not n.get("_phantom"):
                    _proc += len(n.get("procs") or []) or 1
            else:
                _proc += len(n.get("procs") or [])
            _md = n.get("mat_detail") or {}
            if (_needs_unit_price(n)
                    and ((n.get("gap_flags") or {}).get("missing_price")
                         or (isinstance(_md, dict) and _md.get("ok") is False))):
                _gap += 1
            _a2, _b2, _p2, _g2 = _count_nodes(n.get("children") or [])
            _asm += _a2
            _buy += _b2
            _proc += _p2
            _gap += _g2
        return _asm, _buy, _proc, _gap

    try:
        # build_tree 会往部件上回写 mat_detail；用副本算，避免污染调用方正在落库的 parts。
        _work = copy.deepcopy(_parts)
        # 库直查行里 extra_json 是字符串、qty/尺寸可能是 Decimal；build_tree 只吃
        # dict + float。先统一形态，否则一张图一个 Decimal 就让整份视图算不出来。
        for _wp in _work:
            if not isinstance(_wp, dict):
                continue
            _wp.pop("_ex", None)
            _wex = _wp.get("extra_json")
            if isinstance(_wex, str):
                try:
                    _wp["extra_json"] = json.loads(_wex or "{}") or {}
                except Exception:                            # noqa: BLE001
                    _wp["extra_json"] = {}
            elif _wex is None:
                _wp["extra_json"] = {}
            for _sf in ("name", "part_no", "drawing_no", "spec", "material", "make_type",
                        "part_type", "category", "node_key", "parent", "product_prefix",
                        "usage_unit", "purchase_unit", "source"):
                if _wp.get(_sf) is None:
                    _wp[_sf] = ""
            for _nf in ("qty", "usage", "net_l", "net_w", "net_h"):
                _nv = _wp.get(_nf)
                if _nv is None or _nv == "":
                    continue
                try:
                    _wp[_nf] = float(_nv)
                except (TypeError, ValueError):
                    _wp[_nf] = None
        _tree = build_tree(_work, assemblies or [], product_name=product_name or "",
                           project_name=product_name or "", derive="auto")
    except Exception as _be:                              # noqa: BLE001
        print(f"[BOM视图] 预计算失败（页面回落为 0/缺口）：{type(_be).__name__}: {_be}")
        return _empty

    # 树节点 → 成本映射。node_key / part_no 双键；同键命中两个不同节点视为不可信，
    # 直接删键（宁缺勿错：金额错比金额缺更坏）。
    _by_key = {}
    _dup = set()

    def _put_key(_k, _node):
        _k = str(_k or "").strip()
        if not _k or _k in _dup:
            return
        _old = _by_key.get(_k)
        if _old is None:
            _by_key[_k] = _node
        elif _old is not _node:
            _by_key.pop(_k, None)
            _dup.add(_k)

    def _walk(_n):
        for _c in (_n.get("children") or []):
            if not isinstance(_c, dict):
                continue
            _put_key(_c.get("node_key"), _c)
            _put_key(_c.get("part_no"), _c)
            _walk(_c)

    _walk(_tree)

    _parts_view = {}
    for _p in _parts:
        _c = (_by_key.get(str(_p.get("node_key") or "").strip())
              or _by_key.get(str(_p.get("part_no") or "").strip()))
        if not _c:
            continue
        _md = _c.get("mat_detail") or {}
        _miss_price = bool(_needs_unit_price(_p)
                           and isinstance(_md, dict) and _md.get("ok") is False)
        _mat = round(_f(_c.get("mat")), 4)
        _labor = round(_f(_c.get("labor")), 4)
        _hours = round(_f(_c.get("hours")), 4)
        _flags = {"missing_price": _miss_price, "cost_missing": False}
        _reason = (str(_md.get("reason") or "缺物料单价") if _miss_price else "")
        # 回写部件行：随 extra_json 落 cad_parse_parts，页面接口直接读。
        _p["mat"] = _mat
        _p["labor"] = _labor
        _p["hours"] = _hours
        _p["subtotal"] = round(_mat + _labor, 4)
        _p["gap_flags"] = dict(_flags)
        _p["gap_reason"] = _reason
        for _k in (str(_p.get("node_key") or "").strip(),
                   str(_p.get("part_no") or "").strip()):
            if _k and _k not in _dup:
                _parts_view[_k] = {"mat": _mat, "labor": _labor, "hours": _hours,
                                   "subtotal": round(_mat + _labor, 4),
                                   "gap_flags": dict(_flags),
                                   "gap_reason": _reason,
                                   "mat_detail": dict(_md) if isinstance(_md, dict) else {},
                                   "children": len(_c.get("children") or [])}

    # ★ 2026-11-26（用户口径「异常提醒统一入口，闭环在解析时检查」）：
    #   解析落库的唯一漏斗里跑一次行级缺口判定，gap_fields/gap_flags 随 extra_json
    #   一起落 cad_parse_parts；树接口、缺口弹窗、导出、订单 BOM 读同一份结果。
    #   ★ 不再在解析期调用 unify_single_drawing_no：那是读接口的单产品图框「展示归一」，
    #     不是这一行真有图号；拿展示值判缺口会把真实缺图号的行洗成 0 缺口。
    #   失败不阻断落库：保留空摘要，页面接口会用同一入口兜底重算。
    try:
        from business_logic.biz_row_gap import apply_row_gaps as _apply_gaps
        _gap_summary = _apply_gaps(
            _parts, costs=_parts_view,
            force_erp=bool(erp_check),
            erp_ctx=None if erp_check else {"checked": False, "bad": set(),
                                            "codes": 0, "error": ""})
    except Exception as _ge:                                 # noqa: BLE001
        print("[BOM视图] 行级缺口判定失败（不阻断落库）：%s: %s"
              % (type(_ge).__name__, _ge))
        _gap_summary = {"version": "", "rows": len(_parts), "gap_rows": 0,
                        "gap_fields": 0, "missing_price": 0, "missing_erp": 0,
                        "erp_checked": False, "erp_error": ""}

    _products = {}
    _products_by_name = {}
    # ★ 2026-11-30：产品层身份/外廓由解析主链路显式带进来（product_meta）。
    #   树根节点的 part_no 有时是 `frame_0` 这种内部前缀，绝不能当产品件号落库；
    #   产品图号/规格以 product_meta 为权威，缺了才回退树节点。
    _pm = product_meta if isinstance(product_meta, dict) else {}
    for _pn in (_tree.get("children") or []):
        if not isinstance(_pn, dict):
            continue
        _prefix = str(_pn.get("product_prefix") or "").strip()
        _name = str(_pn.get("name") or "").strip()
        _ca, _cb, _cp, _cg = _count_nodes(_pn.get("children") or [])
        _tree_part_no = str(_pn.get("part_no") or "").strip()
        _tree_draw_no = str(_pn.get("drawing_no") or "").strip()
        _part_no = str(_pm.get("part_no") or _pm.get("drawing_no") or "").strip()
        if not _part_no:
            # frame_* 是树内部前缀，不是产品件号；宁可留空让页面显 —，也不落假件号
            _part_no = "" if (_tree_part_no.startswith("frame_")
                              or _tree_part_no == _prefix) else _tree_part_no
        if not _part_no:
            # ★ 2026-12-04（用户实报「产品图号对不上图纸图片」）：product_meta 与树根
            #   都没带件号时，页面「图号」列回落到 product_prefix（`frame_0` 这种内部
            #   id）。产品件号 = 本图所有部件号的公共前缀（`BTT1174-01-2` → `BTT1174`），
            #   这跟图纸图框 ITEM NO# 一致，是唯一可自证的兜底。
            _hdr_cnt = {}
            for _sp in (_parts or []):
                _spn = str((_sp or {}).get("part_no") or "").strip()
                if "-" not in _spn:
                    continue
                _hdr = _spn.split("-")[0].strip()
                if _hdr and not _hdr.lower().startswith("frame"):
                    _hdr_cnt[_hdr] = _hdr_cnt.get(_hdr, 0) + 1
            if _hdr_cnt:
                _part_no = max(_hdr_cnt, key=_hdr_cnt.get)
        _draw_no = str(_pm.get("drawing_no") or "").strip()
        if not _draw_no:
            _draw_no = ("" if (_tree_draw_no.startswith("frame_")
                               or _tree_draw_no == _prefix) else _tree_draw_no)
        def _pmv(k, d=None):
            v = _pm.get(k)
            return d if v in (None, "") else v
        _row = {
            "prefix": _prefix, "name": _name,
            # ★ 2026-11-30（BTT1174 实报「产品没有规格/件号/图号」）：产品身份与
            #   外廓是解析产物的一部分，必须随 bom_view 一起落库。树接口/保存回读
            #   不能只靠 assemblies_json 的合成根（重解析会把根冲掉），否则产品行
            #   下次打开又变成 —。字段优先取 product_meta，其次树节点原值。
            "part_no": _part_no,
            "drawing_no": _draw_no or _part_no,
            "spec": str(_pmv("spec", _pn.get("spec")) or "").strip(),
            "spec_source": str(_pmv("spec_source", _pn.get("spec_source")) or "").strip(),
            "net_l": _pmv("net_l", _pn.get("net_l")),
            "net_w": _pmv("net_w", _pn.get("net_w")),
            "net_h": _pmv("net_h", _pn.get("net_h")),
            "net_src": str(_pmv("net_src", _pn.get("net_src")) or ""),
            "sort_code": str(_pn.get("sort_code") or "").strip(),
            "sort_name": str(_pn.get("sort_name") or "").strip(),
            "bom_template_code": str(_pn.get("bom_template_code") or "").strip(),
            "bom_template_name": str(_pn.get("bom_template_name") or "").strip(),
            "procs": list(_pn.get("procs") or []),
            "mat": round(_f(_pn.get("mat")), 4),
            "labor": round(_f(_pn.get("labor")), 4),
            "hours": round(_f(_pn.get("hours")), 4),
            "subtotal": round(_f(_pn.get("mat")) + _f(_pn.get("labor")), 4),
            "counts": {"asm": _ca, "buy": _cb, "proc": _cp, "gap": _cg},
        }
        if _prefix or not _name:
            _products[_prefix] = _row
        if _name:
            _products_by_name[_name] = _row

    # ★ 2026-11-27（用户口径「BOM 页补齐材料费/人工费/综合损耗/三项期间费用/合计」）：
    #   装配树根节点的 cost 是唯一报价口径（cost_summary）。随 bom_view 一起落库，
    #   页面打开直接读，不再让前端按行汇总或在浏览器里套费率。
    _cost_raw = _tree.get("cost") if isinstance(_tree.get("cost"), dict) else {}
    _cost_view = {}
    for _ck in ("mat", "labor", "base", "waste", "sales", "admin", "finance", "period", "total"):
        _cost_view[_ck] = round(_f(_cost_raw.get(_ck)), 4)
    for _rk in ("waste_rate", "sales_rate", "admin_rate", "finance_rate"):
        _cost_view[_rk] = round(_f(_cost_raw.get(_rk)), 6)

    _project = {
        "mat": round(_f(_tree.get("mat")), 4),
        "labor": round(_f(_tree.get("labor")), 4),
        "hours": round(_f(_tree.get("hours")), 4),
        "subtotal": round(_f(_tree.get("mat")) + _f(_tree.get("labor")), 4),
        "cost": _cost_view,
    }

    # ★ 2026-11-21（用户全前端审计口径）：底部「派生汇总」不再由前端遍历行做
    #   分组/合计/去重。解析落库时一次算好 by_component / proc_summary，
    #   页面只渲染数组。缺口仍用现有的 gaps 平铺表，不再让前端按 type 分组。
    _derived = derive_bom_panels(_parts)
    return {"version": 1, "parts": _parts_view, "products": _products,
            "products_by_name": _products_by_name, "project": _project,
            "derived_view": _derived, "gap_summary": _gap_summary}


def _is_owner_body(p, owner):
    """判断这一行子件**本身就是**那个部件（不是挂在部件下的普通子件）。

    开料清单常见写法：分组表头是「35mm软包床靠/15mm刨花双面/M11暖白/4*8」，
    组内那一行子件名也叫「软包床靠」—— 部件名是从表头认出来的，子件名又恰好同名，
    于是它被挂到了自己下面，形成「部件 软包床靠 → 子件 软包床靠」的同名两层；
    而且这一行会按板件再算一次材料费，和挂在同部件下的外购材质行（0.5 件板材）重复计价。
    命中即把它提升为部件节点（spec/工序/备注并入），子件表移除该行。
    """
    if not owner:
        return False
    owner = str(owner).strip()
    for v in (str(p.get("name") or "").strip(), str(p.get("part_no") or "").strip()):
        if not v:
            continue
        if v == owner:
            return True
        if re.sub(r"^\d+(?:\.\d+)?\s*mm\s*", "", v).strip() == owner:
            return True
    return False
def _owner_name(sp):
    """确定这一行所属的「部件名」。

    - 组合串里有成品/部件段（『35mm软包床靠/15mm刨花双面/…』的『35mm软包床靠』）
      → 去掉厚度前缀当部件名（**软包床靠**）—— 用户 2026-10-08 确认它就是部件名称。
    - 没有部件段（纯基材串『18mm刨花双面/M11暖白/4*8』）→ 用基材名当部件名
      （这份开料清单的第二组没写显式部件名，只能退到基材；有命名规则后可再套）。
    """
    asm = str(sp.get("asm") or "").strip()
    if asm:
        nm = re.sub(r"^\d+(?:\.\d+)?\s*mm\s*", "", asm).strip()
        return nm or asm
    return str(sp.get("base") or "").strip()
def _is_bare_material_owner(sp, owner):
    """这个「部件名」其实只是个裸材质名，不能拿来当部件。
    ★ 阶段二：正文见 business_logic.biz_bom_tree_build._is_bare_material_owner（本函数为兼容入口）。"""
    from business_logic.biz_bom_tree_build import _is_bare_material_owner as _impl
    return _impl(sp, owner)

