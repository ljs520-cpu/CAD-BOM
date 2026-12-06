# -*- coding: utf-8 -*-
"""pdf_bom_structure —— 结构图 BOM 的「所属部件 + 主材长度/材质」确定性补强。

用户实报（2026-11-03）：
  「结构图解析，产生BOM数据，没有挂所属部件，且我选不到」「还有就是没有调用派生材料的程序」。

根因：
  · pdf_bom_build 的行 parent 恒空、也从不产出部件行 → 十几个部件全落「未分类」，
    界面「所属部件」下拉框里一个部件都没有（部件 0），想手选也选不到；
  · 部件行 material 恒空 → 派生材料程序（biz_analysis_materials）对非板件只认
    「声明材质命中物料库」，命中不了 → 一条材料行都不出（材料 0，缺口也不报）。

本模块只做两件事，依据全部来自图纸自身（图注部件名 + 尺寸链 + 剖面表），认不出就原样返回：
  ① 部件分组：图注部件名 → 结构部件（承重框架 / 山墙框架 / 屋面连杆 / 柱间支撑 /
     基座锚固 / 连接紧固件），给部件行挂 parent，并产出 assemblies 部件行 ——
     与 VLM 总装图的 assemblies 同构，落库后「所属部件」下拉即可选。
     分组是程序口径（结构图本身没有部件明细栏），remark 里写明依据，界面可改。
  ② 主材长度与材质：主材下料长度按尺寸链推 —— 与三维摆位（biz_3d_frame_asm）
     **同一个函数**，保证三入口同口径；规格改写成机器可算的「宽×高×t t×长」
     （rect_tube 截面公式能按米/千克算），并挂声明材质「方管」（物料库已有建档、
     按米计）→ 下游 derive_analysis_materials 正常派生材料行。
     库价未补时材料费记 0 并如实报缺价，绝不静默估价。

兼容红线：任何一步判不准 / 模块缺失 / 抛异常 → 返回原 rows、空部件列表，
行为与改动前完全一致（老图纸 / 无尺寸链的图不受影响）。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "frontend"), os.path.join(_ROOT, "common")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# 声明材质键：图面从不标钢牌号，不猜牌号；「方管」是物料库已有的型材档（按米计，
# 单价由采购补录）。库没这一档时派生不出材料行 → 宿主行如实报缺材质，行为可解释。
_TUBE_MATERIAL = "方管"

# 主材才有「下料长度」：连接件/基座/紧固件按件计，不推长度
_LEN_KEYS = ("eave", "rise", "slope", "span", "depth", "brace", "bayspan")


# ---- 2026-11-03 统一映射表 ----
# 从 common.frame_members 导入，PDF / CAD 路径共用同一份 —— 不再各持一份漂移。
# 向后兼容：这里重新赋值为模块级变量，下游调用者零改动。
from common.frame_members import (                          # noqa: E402
    _TYPE_TO_MATERIAL_HINT as _TYPE_TO_MATERIAL_HINT,
    _ROLE_TO_TYPE_HINT as _ROLE_TO_TYPE_HINT,
    _ASM_ABBR as _ASM_ABBR,
    _PART_ABBR as _PART_ABBR,
    _FAMILY_GROUPS as _FAMILY_GROUPS,
    _TYPE_BY_NAME as _TYPE_BY_NAME,
    group_of as _group_of,
)


def _fmt(v):
    s = "%g" % float(v)
    return s


def enhance_rows(rows, facts, log=None):
    """就地补强 rows：部件归属 + 主材下料长度/材质。返回挂上 parent 的行数（诊断用）。

    ① 先按部件名挂部件（所有行都可挂，包括连接件/紧固件）；
    ② 再给「有剖面规格 + 有尺寸链」的主材推下料长度，规格改写为
       「宽×高×t t×长」，挂声明材质「方管」，让下游派生材料程序接得上。
    任何异常 → 原样返回 0（调用方行为不变）。
    """
    log = log if log is not None else []
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    if not rows:
        return 0
    n_linked = 0
    for r in rows:
        g = _group_of(r.get("name"))
        if g:
            if not str(r.get("parent") or "").strip():
                r["parent"] = g[0]
            n_linked += 1
        if not str(r.get("part_type") or "").strip():
            t = _type_of(r.get("name"))
            if t:
                r["part_type"] = t
    # —— A3：非主材行按 part_type 推断声明材质，让派生材料程序能过闸门 ——
    try:
        n_hint = _attach_type_material_hint(rows)
    except Exception as exc:                                   # noqa: BLE001
        log.append("[pdf] 构件形态→材质推断跳过（%s: %s）"
                   % (type(exc).__name__, str(exc)[:80]))
        n_hint = 0
    # —— A5：结构图无明细栏时分配建议图号（结构标识，不猜真实工程图号）——
    try:
        n_pno = _attach_suggested_part_no(rows)
    except Exception as exc:                                   # noqa: BLE001
        log.append("[pdf] 建议图号分配跳过（%s: %s）"
                   % (type(exc).__name__, str(exc)[:80]))
        n_pno = 0
    try:
        n_len = _attach_lengths(rows, facts)
    except Exception as exc:                                   # noqa: BLE001
        log.append("[pdf] 主材长度/材质补强跳过（%s: %s）"
                   % (type(exc).__name__, str(exc)[:80]))
        n_len = 0
    try:
        n_proc = _attach_processes(rows)
    except Exception as exc:                                   # noqa: BLE001
        log.append("[pdf] 主材工序补强跳过（%s: %s）"
                   % (type(exc).__name__, str(exc)[:80]))
        n_proc = 0
    if n_linked:
        _hit = {}
        for r in rows:
            g = _group_of(r.get("name"))
            if g:
                _hit[g[0]] = 1
        log.append("[pdf] 部件分组：%d 行挂入结构部件（%s）"
                   % (n_linked, "、".join(k for k in (_f for _k, _f, _w in
                                                     _FAMILY_GROUPS) if k in _hit)))
    # —— A3/A5 的 log ——
    if n_hint:
        log.append("[pdf] 构件形态→材质推断：%d 非主材行按 part_type 挂声明材质（confidence=low，"
                   "让派生材料程序能过闸门；缺口如实报「声明材质[X]未入库」）" % n_hint)
    if n_pno:
        log.append("[pdf] 建议图号分配：%d 行按「父部件缩写-部件名缩写-序号」结构标识"
                   "（结构图无明细栏，不猜真实工程图号）" % n_pno)
    if n_len:
        log.append("[pdf] 主材长度/材质：%d 行按尺寸链推下料长度（规格改写 W×H×t t×L，"
                   "挂声明材质「%s」→ 下游派生材料行；长度待核对）"
                   % (n_len, _TUBE_MATERIAL))
    if n_proc:
        log.append("[pdf] 主材工序：%d 行按规则挂加工工序（随材料行一起计价，"
                   "避免拆成材料行后加工费凭空消失）" % n_proc)
    return n_linked


def _type_of(name):
    """部件名 → 构件形态（项目词表里的类型词）；认不出返回 ""（该行类型留空）。"""
    low = str(name or "").lower()
    if not low:
        return ""
    for keys, t in _TYPE_BY_NAME:
        if any(k.lower() in low for k in keys):
            return t
    return ""


def _attach_type_material_hint(rows):
    """A3：非主材行按 part_type 推断声明材质。

    结构图很多自制行（基座板、屋脊角、十字撑、悬挂管）图面既没标截面也没标材质，
    但 part_type/role 能说清形态。我们不猜截面尺寸（截面图未标 → 留空，缺口如实暴露），
    只按 part_type 挂一个声明材质，让 derive_analysis_materials 能过闸门（非板件只要
    有声明材质就会派）——派生材料程序确实跑了、缺口也显式登记了（"缺基材（声明材质[]未入库）"）。

    逻辑顺序：
      ① part_type 为空但名字含管/撑 → 先补 part_type=方管（_ROLE_TO_TYPE_HINT）；
      ② part_type 有值但 material 空 + make_type=自制 + material 没被 _attach_lengths 挂过
         → 按 _TYPE_TO_MATERIAL_HINT 推断 material，标 confidence=low + remark 追加说明。
    标准件/外购件不挂（它们本来就不该派生材料行）。

    返回挂上材质声明的行数。
    """
    n = 0
    for r in rows:
        low = str(r.get("name") or "").lower()
        # ① part_type 为空但名字里有管/撑 → 补 part_type=方管
        if not str(r.get("part_type") or "").strip():
            for keys, t in _ROLE_TO_TYPE_HINT:
                if any(k.lower() in low for k in keys):
                    r["part_type"] = t
                    break
        # ② 自制 + material 空 + part_type 非空 → 推断 material
        if str(r.get("make_type") or "").strip() != "自制":
            continue
        if str(r.get("material") or "").strip():
            continue                     # _attach_lengths 已经挂过了 → 不动
        pt = str(r.get("part_type") or "").strip()
        if not pt:
            continue
        hinted = None
        for t, _k, m in _TYPE_TO_MATERIAL_HINT:
            if t == pt:
                hinted = m
                break
        if not hinted:
            continue                     # 这个 part_type 没有推断口径（如 "标准件" → None）
        r["material"] = hinted
        r["_mat_lib_key"] = hinted
        r["confidence"] = "low"           # 声明材质是推断，用户可改
        _r = str(r.get("remark") or "").strip()
        note = "；图面未标材质，按构件形态「%s」推断为「%s」（待人工确认）" % (pt, hinted)
        r["remark"] = (_r + note) if _r else note.strip("；")
        n += 1
    return n


def _attach_suggested_part_no(rows):
    """A5：结构图无明细栏时分配建议图号。

    结构图本身没有 A1/A2 这种工程图号，部件行 part_no 全空 → 建树 group_parts_by_assembly
    会把"图号全空的显式部件"当占位删掉，部件全退回未分类。同时界面"图号"列也显示不出来。

    解法：给 part_no 仍为空的行分配一个**可读的结构标识**：
      父部件缩写(2-3) + 部件名缩写(2-3) + 在该父部件下的序号(2位，01起)
    例：CH-CZ-01（承重框架下第 1 个承重柱）、SH-XZ-01（山墙框架下第 1 个侧柱）。
    不猜真实工程图号（猜错会误导），只给一个结构可读标识，用户可在界面里改。

    返回分配了 part_no 的行数。
    """
    # 先按 parent 分组计数（同 parent 下同部件名 → 递增序号）
    from collections import defaultdict
    _cnt = defaultdict(int)
    # part_no 已非空的跳过（ROW1-ROW16 是之前通用分配的，不覆盖）
    _already = sum(1 for r in rows if str(r.get("part_no") or "").strip())
    if _already >= len(rows) * 0.7:       # 70% 以上已有 part_no → 不重分配（兼容老数据）
        return 0
    n = 0
    for r in rows:
        if str(r.get("part_no") or "").strip():
            continue
        fname = str(r.get("parent") or "").strip()
        if not fname:
            continue
        name = str(r.get("name") or "").strip()
        # 父部件缩写
        abbr_a = _ASM_ABBR.get(fname, fname[:2] or "XX")
        # 部件名缩写（先中先得）
        abbr_p = ""
        for keys, a in _PART_ABBR:
            if any(k in name for k in keys):
                abbr_p = a
                break
        if not abbr_p:
            abbr_p = name[:2] or "XX"
        # 序号（同 parent + 同部件名递增）
        key = (fname, name)
        _cnt[key] += 1
        seq = _cnt[key]
        pno = "%s-%s-%02d" % (abbr_a, abbr_p, seq)
        r["part_no"] = pno
        n += 1
    return n


def _attach_processes(rows):
    """主材行挂加工工序：只按 craft_rules 的 match_process_rules 落值。

    ★ 2026-11-25（用户口径「三个字段只能从规则出来」）：旧 proc_db().infer()
      的件类模板/兜底不是真源；且「已有工序不覆盖」会让旧值留在 BOM。这里改为
      规则覆盖、规则没命中清空；仅自制件参与，外购件不加工。
    返回落值的行数。
    """
    try:
        from business_logic.bom_rules import apply_rule_fields
    except Exception:                                          # noqa: BLE001
        return 0
    n = 0
    for r in rows:
        if str(r.get("make_type") or "") != "自制":
            continue
        _w = apply_rule_fields(r, clear=True, fields=("process",))
        if "processes" in _w:
            n += 1
    return n


def _attach_lengths(rows, facts):
    """主材下料长度：尺寸链推算（与三维摆位同一函数），规格改写 + 挂声明材质。

    只动同时满足这些条件的行：自制 + 名字命中主材族 + 规格是「宽×高×(t)」剖面 +
    尺寸链能推出该族长度。连接件/紧固件/无剖面规格的行一律不动。
    返回改写行数。
    """
    from frontend.biz_3d_frame_asm import (envelope_of, section_of,
                                           _family, _len_of)
    dims = (facts or {}).get("dimensions") or {}
    env = envelope_of(dims)
    if not env:
        return 0
    changed = 0
    for r in rows:
        if str(r.get("make_type") or "") != "自制":
            continue
        spec = str(r.get("spec") or "").strip()
        if not spec or "t×" in spec or "×t" in spec:
            continue                       # 已带长度/壁厚标记的规格不二次改写
        fam = _family(r.get("name"))
        if not fam or fam[1] not in _LEN_KEYS:
            continue
        sect = section_of(spec)
        if not sect:
            continue
        w, h, t = (float(x) for x in sect)
        length = float(_len_of(fam[1], env, sect) or 0.0)
        if length < 100.0:
            continue                       # 推不出合理长度（<0.1m）→ 不改
        # 规格改写：截面 + 长度。长度必须带 L 标记（如 3977L）——
        #   下料长度口径 part_length_m 只认「带 L 的 token」或「只剩一个维度」的规格串，
        #   不带标记 → 材料行算不出米数（用量恒 None，材料费永远 0）；
        #   带 L 标记后几何口径也正确地把这行当**型材**（plate_dims：带 L/壁厚=型材/棒料），
        #   不会被误当成 3977×250×4 的板件去算面积。
        if t > 0:
            new_spec = "%s×%s×%st×%dL" % (_fmt(w), _fmt(h), _fmt(t),
                                          int(round(length)))
        else:
            new_spec = "%s×%st×%dL" % (_fmt(w), _fmt(h), int(round(length)))
        r["spec"] = new_spec
        r["length_mm"] = int(round(length))
        r["material"] = r["material"] or _TUBE_MATERIAL
        # ★ 「方管」同时在构件形态词表里，而落库兜底拆分只看「物料档里有没有真价」
        #   （库里这档单价还是 0）→ 材质列会被摘成类型列、材质清空。解析当次不受影响，
        #   但**读库回来再派生**时宿主已经没有材质键 → 材料行一条也重建不出来
        #   （实测：落库往返后材料行 5→0、下料长度口径退回件数）。
        #   所以显式声明「这个值就是物料档的计价键」（值本身，不是布尔），
        #   由 engine_bom._part_row 认这个标记、保留材质列。
        r["_mat_lib_key"] = _TUBE_MATERIAL
        # 构件形态：剖面表给的矩形管截面 → 形态就是「方管」（与材质同词，
        # 落库时由类型/材质拆分规则自动互斥，界面两列都看得见）
        if not str(r.get("part_type") or "").strip():
            r["part_type"] = _TUBE_MATERIAL
        note = "；下料长度按尺寸链推算 %dmm（待核对）" % int(round(length))
        if str(r.get("material") or "") == _TUBE_MATERIAL:
            note += ("；材质图面未标，按剖面表截面挂「%s」型材 → 由分析材料派生用料行"
                     "（库价未补则材料费记 0 并报缺价）" % _TUBE_MATERIAL)
        _r = str(r.get("remark") or "").strip()
        r["remark"] = (_r + note) if _r else note.strip("；")
        changed += 1
    return changed


def family_assemblies(rows, product=""):
    """按已挂的 parent 产出 assemblies 部件行（与 VLM 总装图 assemblies 同构）。

    只给「确实分到组的」产部件行；一组一行，qty=1（部件行上的数量已是全图总量，
    部件行只是结构归组，不重复乘数量 —— remark 里写明）。没有可归组行 → 返回 []。
    """
    out, seen = [], set()
    for r in (rows or []):
        if not isinstance(r, dict):
            continue
        fname = str(r.get("parent") or "").strip()
        if not fname or fname in seen:
            continue
        g = _group_of(r.get("name"))
        if not g or g[0] != fname:
            continue                       # parent 不是本模块的部件口径 → 不产行
        seen.add(fname)
        # ★ part_no 必须非空：建树（group_parts_by_assembly）把「图号为空的显式部件」
        #   当占位部件删掉、部件全部退回未分类（实测 6 个部件全被删、树塌平）。
        #   结构图没有部件图号 → 用部件名充当行键（不编造图号；界面「图号」列显示的
        #   就是部件名，与「所属部件」下拉的取值 node_key||part_no||name 一致）。
        out.append({
            "name": fname,
            "part_no": fname,
            "qty": 1,
            "parent": "",
            "category": "部件",
            "node_type": "A",
            "level": 1,
            "make_type": "自制",
            "unit": "件",
            "product_prefix": str(product or ""),
            "product_name": str(product or ""),
            "source": "pdf_vector",
            "remark": "结构图无部件明细栏，按图注部件名归组（程序口径，可改）：%s"
                      % g[1],
            "detail": "结构图无部件明细栏，按图注部件名归组（程序口径，可改）：%s"
                      % g[1],
        })
    return out


__all__ = ["enhance_rows", "family_assemblies", "_group_of"]
