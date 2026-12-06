# -*- coding: utf-8 -*-
"""板件基材（材质）批量回填 —— 保守执行器：只补空、只补自制板件、留痕来源。

为什么需要它（2026-10-23 实测「无锡26040277建发青江悦府2-2-102混油柜单」）
------------------------------------------------------------------
解析出来的 20 行里，14 块自制板件的 material **全空** —— 图纸明细栏压根没写
材质，缺口检测如实上报「缺材质 / 缺单价 / 缺密度」14 行。

基材种类**不能由程序猜**：18mm 在物料主档里有 PLY18 / MDF18 / PB18 / ECO18 /
OSB18 / FJW18 / SW18 等 8 个以上候选，猜错就是几百块的价差（项目铁律：不编造
数据；ERP 当前不可达，也无法从订单 BOM 反查）。

所以本模块**不猜**，只做「人工口径的批量执行器」：
  · 用户在界面上选定基材（来自物料主档下拉）+ 可选按厚度 / 部件筛选；
  · 只写进「材质为空」的自制板件行 —— 默认不覆盖已有材质（only_empty=True）；
  · 绝不碰 数量 / 用量 / 规格 / 工序 / 父级 / 制造方式 / 类型；
  · 写完留痕 material_source（来源）+ material_note（说明），可回看可审计；
  · dry_run=True 时只出「将改哪些行」的清单，不落库（前端先预览再确认）。

口径细节
------------------------------------------------------------------
· 「板件」= make_type 自制 **且** 板厚可判定的行。板厚优先取 **spec 的三维标注**
  （板厚必为三维里最小的那个：585x600x18 → 18），其次取显式 thickness 字段
  （但 1mm 是几何量测的伪值，须排除）。判不出板厚 → 不是板件，跳过。
· 板厚取值区间 [_MIN_PANEL_MM, _MAX_PANEL_MM]：太小是伪值，太大（>60mm）
  根本不是板材基材（如 100x100x100 方料）。
· 本模块是**纯函数**：不改传入的 parts，返回新的 parts 副本 + 报告。
"""

import re

from common.num_parse import to_float

# 三维标注：585x600x18 / 976*600*5 / 585×600×18
_SPEC3_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*[×xX*]\s*(\d+(?:\.\d+)?)\s*[×xX*]\s*(\d+(?:\.\d+)?)")

# 板厚下限：1mm 是几何量测的伪厚度（解析时把板厚当 1 写进 thickness 字段），
# 低于此值一律当作「板厚未知」，不猜。
# ★ 从规则配置读取，不再硬编码
def _get_panel_rule(key, default=None):
    from business_logic.bom_rules import get_rules as _get_rules
    _rules = _get_rules("cad_geom_rules") or {}
    return _rules.get(key, default)


def _min_panel_mm():
    return float(_get_panel_rule("min_panel_thickness_mm", 1.5))


def _max_panel_mm():
    return float(_get_panel_rule("max_panel_thickness_mm", 60.0))


# 留痕字段名（写进 parts 行；不是界面可编辑列，随 extra_json 落库）
SRC_FIELD = "material_source"
NOTE_FIELD = "material_note"


def _num(v):
    """严格转 float：空/非数 → None（★2026-11-11 收口到 common/num_parse.to_float）。

    保留本地名字只为减少改动面；语义与 to_float 逐字一致（调用方有
    `any(d is None for d in dims)` 依赖 None，不能换成夹正版）。
    """
    return to_float(v)


def _text(v):
    return str(v or "").strip()


def spec_thickness(part):
    """从 spec 的三维标注里取板厚（mm）；取不到返回 None。

    板厚取三维里**最小的那个**：板材的长>宽>厚恒成立，故
    「585x600x18」与「18x585x600」都能取到 18。
    ★ 2026-11-09（与 common.spec_geom.plate_dims 同口径）：第三维 ≤4mm 且 == 部件 qty
    时判为「数量」而非厚度（如 446x390x3 + qty=3），厚度未知 → 返回 None，否则会把
    数量维误当板厚，导致 is_selfmade_panel / 基材回填 把数量维认成板厚。
    """
    m = _SPEC3_RE.search(_text(part.get("spec")))
    if not m:
        return None
    dims = [_num(m.group(i)) for i in (1, 2, 3)]
    if any(d is None for d in dims):
        return None
    t = min(dims)
    _qty = _num(part.get("qty"))
    if t <= 4 and _qty and abs(t - _qty) < 1e-6:
        return None
    return t if _min_panel_mm() <= t <= _max_panel_mm() else None


def panel_thickness(part):
    """板厚判定：spec 三维标注优先，其次显式厚度字段（thickness_mm / thickness）。

    显式字段里 1mm 是几何伪值（被 min_panel_thickness_mm 挡掉）。
    ★ 2026-11-09（与 biz_furnishing_usage._dims_of / biz_analysis_materials 同口径）：
    thickness_mm 是 CAD 几何量测落库的**权威厚度字段**（biz_cad_recognize 写
    row["thickness_mm"]），原来只读 thickness 字段会漏掉它 —— 导致 CAD 量出的板厚
    在「基材回填 / 板件识别 / 家居用量 / BOM 派生」里全被漏判。这里把两个显式字段
    都读全，让 panel_thickness 成为「部件板厚」唯一真源。
    """
    t = spec_thickness(part)
    if t is not None:
        return t
    for _f in ("thickness_mm", "thickness"):
        t = _num(part.get(_f))
        if t is not None and _min_panel_mm() <= t <= _max_panel_mm():
            return t
    return None


def is_selfmade_panel(part):
    """是不是「可填基材的自制板件」：自制 + 板厚可判定。"""
    if not isinstance(part, dict):
        return False
    if _text(part.get("make_type")) != "自制":
        return False
    return panel_thickness(part) is not None


def panel_candidates(parts):
    """列出可填基材的自制板件（给界面下拉/预览用）。

    返回 [{part_no, name, parent, thickness, spec, material}]，按 父部件→板厚→名称 排序。
    """
    out = []
    for p in (parts or []):
        if not is_selfmade_panel(p):
            continue
        out.append({
            "part_no": _text(p.get("part_no")) or _text(p.get("name")),
            "name": _text(p.get("name")),
            "parent": _text(p.get("parent")),
            "thickness": panel_thickness(p),
            "spec": _text(p.get("spec")),
            "material": _text(p.get("material")),
        })
    out.sort(key=lambda x: (x["parent"], x["thickness"], x["name"]))
    return out


def available_thicknesses(parts):
    """可填基材的板件上出现过哪些板厚（升序、去重）—— 给界面做厚度筛选选项。"""
    vals = sorted({panel_thickness(p) for p in (parts or [])
                   if is_selfmade_panel(p)} - {None})
    return vals


def apply_base_material(parts, material, thickness=None, parents=None,
                         only_empty=True, source="手工指定基材", note="",
                         dry_run=False):
    """批量把基材（材质）写进自制板件行。

    参数
    ----
    parts       : parts 行列表（不会被修改）
    material    : 要写入的基材名（物料主档里的计价键，如 PLY18）；为空直接返回空报告
    thickness   : 只填这个板厚的行（None = 不按板厚筛）；板厚判不出的行一律不匹配
    parents     : 只填这些父部件下的行（None / 空 = 不筛）
    only_empty  : True（默认）= 只补材质为空的行；False = 覆盖已有材质（人工显式选择）
    source      : 来源标记，写进 material_source（留痕）
    note        : 备注，写进 material_note
    dry_run     : True = 只出清单不落库

    返回 (new_parts, report)
    ----
    new_parts : 新的 parts 列表（每行是拷贝；未命中的行原样保留）
    report    : 报告 dict —— filled / skipped_* / counts
    """
    new_parts = [dict(p) if isinstance(p, dict) else p for p in (parts or [])]
    report = {
        "material": _text(material),
        "thickness": _num(thickness),
        "parents": [_text(x) for x in (parents or []) if _text(x)],
        "only_empty": bool(only_empty),
        "source": _text(source),
        "note": _text(note),
        "dry_run": bool(dry_run),
        "filled": [], "skipped_has_material": [], "skipped_not_panel": [],
        "skipped_filtered": [],
        "count": 0,
    }
    mat = _text(material)
    if not mat:
        report["error"] = "未指定基材"
        return new_parts, report

    want_t = _num(thickness)
    want_parents = set(report["parents"])

    for idx, p in enumerate(new_parts):
        if not isinstance(p, dict):
            continue
        # ---- 只动自制板件 ----
        if not is_selfmade_panel(p):
            if _text(p.get("make_type")) == "自制":
                report["skipped_not_panel"].append(
                    {"part_no": _text(p.get("part_no")) or _text(p.get("name")),
                     "name": _text(p.get("name")),
                     "reason": "非板件（判不出板厚）"})
            continue
        # ---- 筛选：板厚 ----
        t = panel_thickness(p)
        if want_t is not None and abs((t or 0.0) - want_t) > 0.01:
            report["skipped_filtered"].append(
                {"part_no": _text(p.get("part_no")) or _text(p.get("name")),
                 "name": _text(p.get("name")), "thickness": t,
                 "reason": "板厚不匹配"})
            continue
        # ---- 筛选：父部件 ----
        if want_parents and _text(p.get("parent")) not in want_parents:
            report["skipped_filtered"].append(
                {"part_no": _text(p.get("part_no")) or _text(p.get("name")),
                 "name": _text(p.get("name")), "thickness": t,
                 "reason": "不在所选部件下"})
            continue
        # ---- 只补空（默认）----
        old_mat = _text(p.get("material"))
        if only_empty and old_mat:
            report["skipped_has_material"].append(
                {"part_no": _text(p.get("part_no")) or _text(p.get("name")),
                 "name": _text(p.get("name")), "material": old_mat,
                 "reason": "已有材质，未覆盖"})
            continue
        p["material"] = mat
        p[SRC_FIELD] = report["source"]
        if report["note"]:
            p[NOTE_FIELD] = report["note"]
        report["filled"].append({
            "part_no": _text(p.get("part_no")) or _text(p.get("name")),
            "name": _text(p.get("name")), "parent": _text(p.get("parent")),
            "thickness": t, "old_material": old_mat, "material": mat,
        })

    report["count"] = len(report["filled"])
    return new_parts, report
