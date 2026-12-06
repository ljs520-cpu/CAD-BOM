# -*- coding: utf-8 -*-
"""解析落库前的 ERP 编码匹配（2026-11-30 统一规则版）。

规则（唯一入口）
----------------
    产品：名称 + 长/宽/高  → `erp_goods_product`（fGoodsName + fnl/fnw/fnh）
    部件：名称 + 长/宽/高  → `erp_goods_part`  （fGoodsName + fnl/fnw/fnh）
    材料：名称 + 长/宽/高  → `material_master`  （name + length_mm/width_mm/height_mm）

自定义规则（`config/bom_rules.json → erp_code_rules`）
----------------------------------------------------
    用户可加“适用类型 + 匹配字段 + 匹配方式 + 内容 + ERP编号”规则；优先级数字
    越小越先命中，第一条命中即停。自定义规则优先于上面的内置名称/尺寸规则，
    但 approved/manual/autocode/erp_synced/erp_pushed 与 manual_clear 状态仍受保护。

数据来源
--------
    只读本地同步表（erp_goods_product / erp_goods_part / material_master 内存单例），
    **解析过程中不调用任何 ERP 接口**；ERP 同步是另一条后台任务，不在本漏斗里。

内置兜底
--------
    只在**唯一命中**时写编码；同名多编码、尺寸对不上、名称缺失、维度缺失时
    一律留空，绝不按“名称唯一”或模糊包含去猜。已有 approved/manual/autocode/
    erp_synced/erp_pushed 编码的行不覆盖——那些是人工确认或 ERP 已建档的号。

维度口径
--------
    · 产品/部件优先用行上的 net_l/net_w/net_h；全为空时解析 spec。
    · 材料行 net_* 是 0（派生材料不继承宿主尺寸），不拿 spec 顶——spec 是宿主
      板件尺寸，不是物料库里的采购规格。行/库两边都为 0 时按“名称唯一 + 均无
      尺寸”处理，仍有多码则留空。
    · 只要一边有尺寸、另一边为 0，就不算匹配；两边都有尺寸时必须三项全等
      （容差 0.01mm）。
"""
from __future__ import annotations

import re
import os
import time

from business_logic.biz_erp_types import classify_goods_type

_GT_PRODUCT = 1
_GT_MATERIAL = 2
_GT_PART = 3
_DIM_TOL = 0.01
_PROTECTED_STATUS = {"approved", "manual", "autocode", "erp_synced", "erp_pushed"}

_CUSTOM_FIELD_ALIASES = {
    "name": "name", "名称": "name",
    "material": "material", "material_key": "material", "物料": "material",
    "spec": "spec", "规格": "spec",
    "part_no": "part_no", "drawing_no": "part_no", "件号": "part_no", "图号": "part_no",
    "match_key": "match_key", "fid": "match_key", "业务键": "match_key",
    "part_type": "part_type", "部件类型": "part_type",
    "category_code": "sort_code", "sort_code": "sort_code", "分类编号": "sort_code",
    "any": "any", "全部": "any",
}
_CUSTOM_MATCH_TYPES = {"exact", "contains", "prefix", "regex"}
_CUSTOM_MATCH_LOGIC = {"all", "any"}
# 字段对照：图纸行字段 vs ERP 主数据字段（2026-12-01 用户要「名称+厚度/颜色」可配）
# ★ 2026-12-02：加 drawing_no（图号），且取消「名称必选」——用户口诀「勾哪个就用哪个」。
#   图号在 ERP 货品档/部件档里没有列，走 ERP 的图号主档 drawing_spec（source='erp'）：
#   图号唯一命中 → 取该条的 name 当名称桶 → 再按其余勾选字段比货品档取编号。
_MASTER_FIELDS = {"name", "drawing_no", "thickness", "color", "spec",
                  "length", "width", "height"}

_CACHE = {"ts": 0.0, "url": "", "data": None}
_TTL = 120.0


def _norm_text(v):
    return "".join(str(v or "").split()).lower()


def _patterns_of(rule):
    """规则里的匹配内容：列表优先，否则按中英文逗号/顿号/分号拆。"""
    raw = rule.get("patterns")
    if isinstance(raw, (list, tuple)):
        vals = [str(x) for x in raw]
    else:
        raw = str(raw if raw is not None else rule.get("pattern") or "")
        vals = re.split(r"[,，、;；\n]+", raw)
    return [x.strip() for x in vals if x.strip()]


def _custom_condition(raw):
    """单条条件归一：{match_field, match_type, patterns}；无效返回 None。"""
    if not isinstance(raw, dict):
        return None
    patterns = _patterns_of(raw)
    if not patterns:
        return None
    field = _CUSTOM_FIELD_ALIASES.get(
        str(raw.get("match_field") or "name").strip().lower(), "name")
    mtype = str(raw.get("match_type") or "exact").strip().lower()
    if mtype not in _CUSTOM_MATCH_TYPES:
        mtype = "exact"
    return {"match_field": field, "match_type": mtype, "patterns": patterns}


def _rule_conditions(raw):
    """兼容旧单条件规则：conditions 数组优先，缺失时把顶层三层字段当一条条件。"""
    if not isinstance(raw, dict):
        return []
    rows = raw.get("conditions")
    conds = []
    if isinstance(rows, list):
        for c in rows:
            norm = _custom_condition(c)
            if norm:
                conds.append(norm)
    if not conds:
        one = _custom_condition(raw)
        if one:
            conds.append(one)
    return conds


def _load_custom_rules():
    """读取用户自定义 ERP 编号规则（bom_rules → erp_code_rules）。

    返回已排序、已校验的最小规则字典；配置缺失/损坏时返回空列表，不影响内置兜底。
    这里只读本地 JSON/本地主数据，不调用 ERP。
    """
    try:
        from business_logic import bom_rules as _BR
        rows = _BR.get_rules("erp_code_rules") or []
    except Exception:                                             # noqa: BLE001
        return []
    if not isinstance(rows, list):
        return []
    out = []
    for idx, r in enumerate(rows):
        if not isinstance(r, dict):
            continue
        enabled = r.get("enabled", True)
        if enabled is False or str(enabled).strip().lower() in ("false", "0", "no", "off"):
            continue
        code = str(r.get("code") or "").strip()
        conds = _rule_conditions(r)
        mode = str(r.get("match_mode") or "conditions").strip().lower()
        if mode in ("same_name", "same", "同名直配", "同名"):
            fields = ["name"]
            mode = "master"
        elif mode in ("master", "字段", "字段对照", "主数据"):
            mode = "master"
            raw_fields = r.get("master_fields")
            if isinstance(raw_fields, str):
                raw_fields = re.split(r"[,，、;；\s]+", raw_fields)
            fields = []
            for f in (raw_fields if isinstance(raw_fields, (list, tuple)) else ["name"]):
                key = str(f or "").strip().lower()
                if key in _MASTER_FIELDS and key not in fields:
                    fields.append(key)
            # ★ 2026-12-02 用户口径「勾哪个条件就用哪个条件匹配」：不再强制补名称。
            #   一项都没勾的规则没有判据，直接跳过（不让它变成"全都命中"）。
            if not fields:
                continue
        else:
            mode = "conditions"
            fields = []
        # 字段对照不需要固定编号，也不填关键词条件：编号由主数据唯一命中后带出。
        if mode == "master":
            conds = []
            code = ""
        elif not code or not conds:
            continue
        try:
            gt = int(float(r.get("goods_type") or 0))
        except (TypeError, ValueError):
            gt = 0
        if gt not in (0, 1, 2, 3):
            gt = 0
        logic = str(r.get("match_logic") or "all").strip().lower()
        if logic not in _CUSTOM_MATCH_LOGIC:
            logic = "all"
        try:
            priority = int(float(r.get("priority") if r.get("priority") not in (None, "") else 100))
        except (TypeError, ValueError):
            priority = 100
        out.append({
            "id": str(r.get("id") or "erp_%03d" % (idx + 1)),
            "goods_type": gt,
            "match_logic": logic,
            "match_mode": mode,
            "master_fields": fields,
            "conditions": conds,
            "code": code,
            "priority": priority,
            "_idx": idx,
        })
    out.sort(key=lambda x: (x["priority"], x["_idx"]))
    return out


def _custom_text(row, field):
    """取自定义规则要匹配的文本；any=全字段拼接，避免前端再拼一套口径。"""
    keys = {
        "part_no": ("part_no", "drawing_no"),
        "sort_code": ("sort_code", "category_code"),
        "match_key": ("match_key", "fid"),
        "any": ("name", "material", "spec", "part_no", "drawing_no", "match_key",
                "fid", "part_type", "sort_code", "category_code"),
    }.get(field, (field,))
    return " ".join(str((row or {}).get(k) or "") for k in keys)


def _custom_hit(row, condition):
    text = _custom_text(row, condition["match_field"])
    ntext = _norm_text(text)
    mtype = condition["match_type"]
    for pat in condition["patterns"]:
        npat = _norm_text(pat)
        if mtype == "exact" and ntext == npat:
            return True
        if mtype == "contains" and npat and npat in ntext:
            return True
        if mtype == "prefix" and npat and ntext.startswith(npat):
            return True
        if mtype == "regex":
            try:
                if re.search(pat, text, re.I):
                    return True
            except re.error:
                continue
    return False


def _row_thickness(row):
    """图纸行厚度：显式 thickness → net_h → spec 最后一段（2440*1220*16）。"""
    t = _num(row.get("thickness")) or _num(row.get("net_h"))
    if t:
        return t
    spec = str(row.get("spec") or "").strip()
    if not spec:
        return 0.0
    nums = re.findall(r"[0-9]+(?:\.[0-9]+)?", spec)
    return _num(nums[-1]) if nums else 0.0


def _row_color(row):
    """图纸行颜色：显式颜色/饰面 → 材质文本 → 名称（颜色码常写在料名里，如 H7596_4）。"""
    for k in ("color", "clr_name", "texture", "finish", "material_note", "material", "name"):
        v = str(row.get(k) or "").strip()
        if v:
            return v
    return ""


def _color_key(v):
    import unicodedata as _ud
    s = _ud.normalize("NFKC", str(v or "")).lower()
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", s)


def _rec_thickness(rec):
    """ERP 记录厚度：字段优先；字段为 0 时从名称里的 t=18 / 18mm / 长*宽*厚 末段解析。"""
    th = _num(rec[5])
    if th > 0:
        return th
    name = str(rec[1] or "")
    for pat in (r"t\s*=\s*[φΦ]?\s*([0-9]+(?:\.[0-9]+)?)",
                r"([0-9]+(?:\.[0-9]+)?)\s*mm"):
        m = re.search(pat, name, re.I)
        if m:
            return _num(m.group(1))
    spec = str(rec[7] or "")
    if re.search(r"[*×xX]", spec):
        nums = re.findall(r"[0-9]+(?:\.[0-9]+)?", spec)
        if len(nums) >= 3 and 0 < _num(nums[-1]) <= 60:
            return _num(nums[-1])
    return 0.0


def _row_drawing_no(row):
    """行的图号：drawing_no 优先，退回 part_no（家具图里件号常与图号同义）。"""
    for k in ("drawing_no", "part_no"):
        v = str((row or {}).get(k) or "").strip()
        if v:
            return v
    return ""


def _master_hit(row, rec, fields):
    """图纸行 vs 一条 ERP 主数据记录；任一字段任一侧缺失即不算命中（不猜）。"""
    for f in fields:
        if f == "name":
            if _name_key(row.get("name")) != _name_key(rec[1]):
                return False
        elif f == "drawing_no":
            # ★ 2026-12-02：ERP 货品档没有图号列，图号在 _master_code 里已过
            #   drawing_spec 图号主档（唯一命中才往下走），这里不再比第二遍。
            continue
        elif f == "thickness":
            a, b = _row_thickness(row), _rec_thickness(rec)
            if a <= 0 or b <= 0 or abs(a - b) > 0.05:
                return False
        elif f == "color":
            a, b = _color_key(_row_color(row)), _color_key(rec[6])
            if not a or not b:
                return False
            if a != b and not (min(len(a), len(b)) >= 2 and (a in b or b in a)):
                return False
        elif f == "spec":
            a, b = _norm_text(row.get("spec")), _norm_text(rec[7])
            if not a or not b or a != b:
                return False
        elif f in ("length", "width", "height"):
            idx = {"length": 2, "width": 3, "height": 4}[f]
            a, b = _num(row.get("net_" + f[0])), _num(rec[idx])
            if a <= 0 or b <= 0 or abs(a - b) > _DIM_TOL:
                return False
        else:
            return False
    return True


def _master_code(row, goods_type, rule, index):
    """字段对照：按名称桶取候选，全部勾选字段都相等且编号唯一才返回。

    ★ 2026-12-02（用户口径「勾哪个条件就用哪个条件匹配」+「树形表格有图号」）：
      勾了 `drawing_no` 时，行图号先过 ERP 图号主档 `drawing_spec`（source=erp）：
      唯一命中 → 用该条的 name 换名称桶（ERP 货品档只认名称，不认图号）；
      图号查不到或一对多 → 直接留空，绝不拿行的名称硬凑。
    """
    if not index:
        return ""
    fields = rule.get("master_fields") or ["name"]
    probe = row
    if "drawing_no" in fields:
        dn = _row_drawing_no(row)
        specs = (index.get("drawing") or {}).get(_name_key(dn)) or []
        if len(specs) != 1:
            return ""
        # ★ 名称桶必须来自图号主档：ERP 货品档只能按名称索引，没有图号列。
        #   勾不勾 `name` 都要换 —— 否则「只勾图号」会拿行的脏名称去查桶，永远查不到。
        probe = dict(row or {})
        probe["name"] = specs[0].get("name") or probe.get("name")
    nk = _name_key(probe.get("name"))
    if not nk:
        return ""
    books = {_GT_PRODUCT: ("product",), _GT_MATERIAL: ("material",),
             _GT_PART: ("part",)}.get(goods_type, ("product", "material", "part"))
    codes = []
    master = index.get("master") or {}
    for book in books:
        for rec in (master.get(book) or {}).get(nk) or []:
            if _master_hit(probe, rec, fields) and rec[0] not in codes:
                codes.append(rec[0])
    return codes[0] if len(codes) == 1 else ""


def _match_custom(row, goods_type, custom_rules, index=None):
    """按优先级逐条匹配自定义规则；关键词条件按 all/any，字段对照直接比主数据。"""
    for rule in (custom_rules or []):
        if rule["goods_type"] and rule["goods_type"] != goods_type:
            continue
        if rule.get("match_mode") == "master":
            code = _master_code(row, goods_type, rule, index)
            if code:
                return code
            continue
        conds = rule.get("conditions") or _rule_conditions(rule)
        if not conds:
            continue
        if str(rule.get("match_logic") or "all").lower() == "any":
            hit = any(_custom_hit(row, c) for c in conds)
        else:
            hit = all(_custom_hit(row, c) for c in conds)
        if hit:
            return rule["code"]
    return ""



def invalidate_code_index():
    """ERP 货品/物料库同步后调一次，下次落库重新建索引。"""
    _CACHE["data"] = None
    _CACHE["ts"] = 0.0
    _CACHE["url"] = ""


def _name_key(v):
    """名称归一：NFKC（全角括号/字母折半角）+ 去所有空白 + 小写；不做同义词/包含匹配。"""
    import unicodedata as _ud
    return "".join(_ud.normalize("NFKC", str(v or "")).split()).lower()


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    return f if f > 0 else 0.0


def _dims3(a, b, c):
    return (_num(a), _num(b), _num(c))


def _row_dims(row, goods_type):
    """行 → (长, 宽, 高)。材料行不拿 spec 兜底（spec 是宿主尺寸）。"""
    l, w, h = _dims3(row.get("net_l"), row.get("net_w"), row.get("net_h"))
    if any((l, w, h)) or goods_type == _GT_MATERIAL:
        return l, w, h
    spec = str(row.get("spec") or "").strip()
    if not spec:
        return 0.0, 0.0, 0.0
    try:
        from business_logic.biz_erp_autocode import spec_lwh
        return _dims3(*spec_lwh(spec))
    except Exception:                                             # noqa: BLE001
        return 0.0, 0.0, 0.0


def _dims_match(lib_dims, row_dims):
    """严格三项匹配；两边都为 0 视为“都没有尺寸”，放过给名称唯一性判。"""
    lib = tuple(_num(v) for v in (lib_dims or ()))
    row = tuple(_num(v) for v in (row_dims or ()))
    if len(lib) != 3 or len(row) != 3:
        return False
    if all(v <= 0 for v in lib) and all(v <= 0 for v in row):
        return True
    if any(v <= 0 for v in lib) or any(v <= 0 for v in row):
        return False
    return all(abs(a - b) <= _DIM_TOL for a, b in zip(lib, row))


def _add(idx, name, dims, code):
    nk = _name_key(name)
    cd = str(code or "").strip()
    if not nk or not cd:
        return
    idx.setdefault(nk, []).append((tuple(dims), cd))


def _query_goods(c, table, text_fn):
    """产品/部件同步表：优先带颜色/规格列，老库缺列时回退五列。"""
    try:
        return c.execute(text_fn(
            "SELECT fGoodsCode, fGoodsName, fnl, fnw, fnh, fClrName, fSizeDesc "
            "FROM %s WHERE fActive=1" % table
        )).all()
    except Exception:                                             # noqa: BLE001
        return c.execute(text_fn(
            "SELECT fGoodsCode, fGoodsName, fnl, fnw, fnh FROM %s WHERE fActive=1" % table
        )).all()


def _master_add(index, book, name, rec):
    nk = _name_key(name)
    if not nk or not rec or not rec[0]:
        return
    index.setdefault("master", {}).setdefault(book, {}).setdefault(nk, []).append(rec)


def _load_index():
    """读三本库 → {ok, product, part, material}；失败返回 ok=False（不阻断落库）。"""
    try:
        from common import db_common as _D
        from sqlalchemy import text as _t
    except Exception as e:                                        # noqa: BLE001
        return {"ok": False, "message": "数据库驱动不可用：%s" % e,
                "product": {}, "part": {}, "material": {}}
    url = ""
    try:
        url = str(_D.db_url())
    except Exception:                                             # noqa: BLE001
        url = ""
    if _CACHE["data"] is not None and _CACHE["url"] == url \
            and time.time() - _CACHE["ts"] < _TTL:
        return _CACHE["data"]

    out = {"ok": True, "message": "", "product": {}, "part": {}, "material": {},
           "material_exact": {}, "drawing": {},
           "master": {"product": {}, "part": {}, "material": {}}}
    try:
        # 只读索引：READ UNCOMMITTED，避免与 ERP 定时同步 UPDATE 行锁互等
        # （实测默认隔离级别下 material_master 全表读会被同步任务卡住 160s+）
        with _D.engine().execution_options(
                isolation_level="READ UNCOMMITTED").connect() as c:
            for table, key in (("erp_goods_product", "product"),
                               ("erp_goods_part", "part")):
                try:
                    rows = _query_goods(c, table, _t)
                except Exception as e:                            # noqa: BLE001
                    # 老库缺分表 → 该本库为空，其它两类照常工作
                    print("[ERP编码] %s 读取失败，按空库处理：%s: %s"
                          % (table, type(e).__name__, e), flush=True)
                    continue
                for row in rows:
                    code, name, l, w, h = row[:5]
                    color = row[5] if len(row) > 5 else ""
                    spec = row[6] if len(row) > 6 else ""
                    _add(out[key], name, _dims3(l, w, h), code)
                    _master_add(out, key, name,
                                (str(code or "").strip(), str(name or "").strip(),
                                 _num(l), _num(w), _num(h), _num(h),
                                 str(color or "").strip(), str(spec or "").strip()))
            try:
                # ★ 2026-12-02：ERP 图号主档（drawing_spec，source='erp'）。
                #   货品档/部件档 15 列里没有图号，图号只能从这本主档认：
                #   图号唯一命中 → 取其 name 当名称桶，再对货品档取编号。
                rows = c.execute(_t(
                    "SELECT drawing_no, name, spec, material, erp_type "
                    "FROM drawing_spec")).all()
                for dn, nm, sp, ma, et in rows:
                    _k = _name_key(dn)
                    if not _k:
                        continue
                    out["drawing"].setdefault(_k, []).append({
                        "drawing_no": str(dn or "").strip(),
                        "name": str(nm or "").strip(),
                        "spec": str(sp or "").strip(),
                        "material": str(ma or "").strip(),
                        "erp_type": str(et or "").strip(),
                    })
            except Exception as e:                                # noqa: BLE001
                print("[ERP编码] drawing_spec 图号主档读取失败，图号字段不可用：%s: %s"
                      % (type(e).__name__, e), flush=True)
            try:
                # ★ 2026-11-27（用户口径「库里有存数据为什么还要请求 ERP」）：
                #   material_master 的 12.4 万行已经在进程级 MaterialDB 单例里，
                #   旧实现每次缓存过期还要再全表 SELECT 一遍（冷态实测 4.97s）。
                #   这里直接复用内存行建材料索引，不再重复扫库；产品/部件两本小表
                #   仍按需查库（它们不在 MaterialDB 的快照里）。
                from backend.bom_master_data import material_db as _material_db
                _mdb = _material_db()
                for _key, _m in (_mdb.rows or {}).items():
                    _cd = str(_m.get("material_code") or "").strip()
                    if not _cd:
                        continue
                    # ★ 2026-12-02（订单 BOM 实报 fgoodscode「M-1」ERP 主档查不到）：
                    #   名称规则(master_fields)只认 ERP 已申报编号 erp_goods_code；
                    #   material_code 可能只是本地占位行的图纸代号（M-1 / DB01）。
                    #   旧逻辑拿 material_code 当编号 → 写成 matched → 绕过缺口面板，
                    #   然后被 ERP 主档校验拦死（用户「处理缺口还是有问题」）。
                    _erp_cd = str(_m.get("erp_goods_code") or "").strip()
                    _dims = _dims3(_m.get("length_mm"), _m.get("width_mm"),
                                   _m.get("height_mm"))
                    _add(out["material"], _m.get("name"), _dims, _cd)
                    _master_add(out, "material", _m.get("name"), (
                        _erp_cd, str(_m.get("name") or "").strip(),
                        _num(_m.get("length_mm")), _num(_m.get("width_mm")),
                        _num(_m.get("height_mm")),
                        _num(_m.get("std_thickness")) or _num(_m.get("height_mm")),
                        str(_m.get("clr_name") or _m.get("finish") or "").strip(),
                        str(_m.get("spec_note") or "").strip()))
                    _nk_key = _name_key(_key)
                    if _nk_key and _nk_key != _name_key(_m.get("name")):
                        _add(out["material"], _key, _dims, _cd)
                    for _ek in (_m.get("fid"), _key, _cd):
                        _nk = _name_key(_ek)
                        if not _nk:
                            continue
                        out["material_exact"].setdefault(_nk, []).append(
                            (tuple(_dims), _cd))
            except Exception as e:                                # noqa: BLE001
                print("[ERP编码] material_master 内存索引失败，回退查库：%s: %s"
                      % (type(e).__name__, e), flush=True)
                try:
                    rows = c.execute(_t(
                        "SELECT material_code, erp_goods_code, name, match_key, fid, "
                        "length_mm, width_mm, height_mm, std_thickness, "
                        "clr_name, finish, spec_note FROM material_master"
                    )).all()
                    for code, erp_code, name, match_key, fid, l, w, h, th, clr, fin, spec \
                            in rows:
                        cd = code or erp_code
                        _add(out["material"], name, _dims3(l, w, h), cd)
                        # ★ 2026-12-02：名称规则只认 erp_goods_code（空则 _master_add 跳过）
                        _master_add(out, "material", name, (
                            str(erp_code or "").strip(), str(name or "").strip(),
                            _num(l), _num(w), _num(h),
                            _num(th) or _num(h),
                            str(clr or fin or "").strip(), str(spec or "").strip()))
                        if _name_key(match_key) and _name_key(match_key) != _name_key(name):
                            _add(out["material"], match_key, _dims3(l, w, h), cd)
                        for ek in (fid, match_key, code):
                            nk = _name_key(ek)
                            if not nk:
                                continue
                            out["material_exact"].setdefault(nk, []).append(
                                (tuple(_dims3(l, w, h)), cd))
                except Exception as e2:                            # noqa: BLE001
                    print("[ERP编码] material_master 读取失败，按空库处理：%s: %s"
                          % (type(e2).__name__, e2), flush=True)
    except Exception as e:                                        # noqa: BLE001
        return {"ok": False, "message": "数据库连接失败：%s" % e,
                "product": {}, "part": {}, "material": {}, "material_exact": {}}
    _CACHE.update(ts=time.time(), url=url, data=out)
    return out


_RULES_PROBE = {"ts": 0.0, "has": False}


def has_enabled_rules():
    """落库前是否需要跑规则：只要存在启用的 erp_code_rules 就必须跑。

    ★ 2026-12-02 用户口径「匹配是在落库本地树形表格之前，不是推送 ERP 的时候」：
      旧逻辑（web_api._save_parse_record）只在「本轮有行缺编码」时 fill_codes=True，
      于是「改了规则 → 再保存」时已编码的行根本不重算，用户看到的现象就是规则没生效。
      这里给落库漏斗一个轻量开关；人工/已审核号仍由 _PROTECTED_STATUS 保护，不会被
      自定义规则冲掉。30s 缓存，避免每次保存都读一遍 JSON。
    """
    now = time.time()
    if now - _RULES_PROBE["ts"] < 30.0:
        return _RULES_PROBE["has"]
    has = bool(_load_custom_rules())
    _RULES_PROBE.update(ts=now, has=has)
    return has


def invalidate_rules_probe():
    """规则增删改后调一次，下一次落库立刻按新规则算（不等 30s 缓存过期）。"""
    _RULES_PROBE.update(ts=0.0, has=False)


def _dims_text(l, w, h):
    vals = [_num(v) for v in (l, w, h)]
    if not any(vals):
        return ""
    out = []
    for v in vals:
        if v <= 0:
            break
        out.append(str(int(round(v))) if abs(v - round(v)) < 0.01 else ("%.2f" % v))
    return "×".join(out)


_MATERIAL_CAND_CACHE = {"sig": None, "ts": 0.0, "items": []}


def _material_candidates():
    """material_master → 候选项缓存；规则页每次弹窗/输入不再全量重扫 3.6 万行。"""
    try:
        from backend.bom_master_data import material_db as _material_db
        rows = _material_db().rows or {}
    except Exception:                                             # noqa: BLE001
        return []
    sig = (id(rows), len(rows))
    now = time.time()
    if _MATERIAL_CAND_CACHE["sig"] == sig and now - _MATERIAL_CAND_CACHE["ts"] < 600:
        return _MATERIAL_CAND_CACHE["items"]
    items = []
    for key, m in rows.items():
        m = m or {}
        code = str(m.get("material_code") or m.get("erp_goods_code") or "").strip()
        if not code:
            continue
        name = str(m.get("name") or "").strip() or str(key or "").strip()
        spec = str(m.get("spec_note") or "").strip() or _dims_text(
            m.get("length_mm"), m.get("width_mm"), m.get("height_mm"))
        extra = str(m.get("match_key") or m.get("fid") or key or "").strip()
        items.append((code, name, spec, extra))
    items.sort(key=lambda x: x[0].lower())
    _MATERIAL_CAND_CACHE.update(sig=sig, ts=now, items=items)
    return items


def search_erp_codes(q="", goods_type=0, limit=60):
    """搜索本地 ERP 主数据里的编号候选（规则页弹窗用，不调 ERP 接口）。

    产品/部件读 `erp_goods_product` / `erp_goods_part` 的同步表；
    材料直接复用进程内 material_master 快照。返回 code/name/type/spec。
    """
    term = str(q or "").strip().lower()
    try:
        gt = int(goods_type or 0)
    except (TypeError, ValueError):
        gt = 0
    if gt not in (0, 1, 2, 3):
        gt = 0
    try:
        lim = max(1, min(int(limit or 60), 100))
    except (TypeError, ValueError):
        lim = 60
    items = []
    errors = []
    seen = set()

    def add(code, name, kind, spec="", extra=""):
        cd = str(code or "").strip()
        nm = str(name or "").strip() or cd
        if not cd:
            return
        key = (kind, cd)
        if key in seen:
            return
        hay = ("%s %s %s %s" % (cd, nm, spec, extra)).lower()
        if term and term not in hay:
            return
        seen.add(key)
        items.append({
            "code": cd,
            "name": nm,
            "goods_type": kind,
            "type_label": {1: "产品", 2: "材料", 3: "部件"}[kind],
            "spec": str(spec or ""),
            "extra": str(extra or ""),
        })

    # 产品/部件：本地同步表；个别老库缺表只跳过该类，不阻断材料候选。
    if gt in (0, 1, 3):
        try:
            from common import db_common as _D
            from sqlalchemy import text as _t
            with _D.engine().execution_options(
                    isolation_level="READ UNCOMMITTED").connect() as c:
                for table, kind in (("erp_goods_product", _GT_PRODUCT),
                                    ("erp_goods_part", _GT_PART)):
                    if gt not in (0, kind):
                        continue
                    try:
                        top_n = max(lim, 60)
                        sql = ("SELECT TOP %d fGoodsCode, fGoodsName, fnl, fnw, fnh "
                               "FROM %s WHERE fActive=1" % (top_n, table))
                        params = {}
                        if term:
                            like = "%" + term.replace("[", "[[]").replace("%", "[%]") \
                                .replace("_", "[_]") + "%"
                            sql += " AND (fGoodsCode LIKE :kw OR fGoodsName LIKE :kw)"
                            params["kw"] = like
                        rows = c.execute(_t(sql), params).all()
                        for code, name, l, w, h in rows:
                            add(code, name, kind, _dims_text(l, w, h))
                    except Exception as e:                        # noqa: BLE001
                        errors.append("%s：%s: %s" % (table, type(e).__name__, e))
        except Exception as e:                                    # noqa: BLE001
            errors.append("产品/部件本地表：%s: %s" % (type(e).__name__, e))

    # 材料：material_master 内存快照；无关键词时只取前 N 条，不再全量遍历 3.6 万行。
    if gt in (0, 2):
        try:
            from backend.bom_master_data import material_db as _material_db
            _rows = _material_db().rows or {}
            _mat_lim = max(lim * 2, 80)
            _matched = 0
            if term:
                for code, name, spec, extra in _material_candidates():
                    hay = ("%s %s %s %s" % (code, name, spec, extra)).lower()
                    if term not in hay:
                        continue
                    add(code, name, _GT_MATERIAL, spec, extra)
                    _matched += 1
                    if _matched >= _mat_lim:
                        break
            else:
                for key, m in _rows.items():
                    m = m or {}
                    code = str(m.get("material_code") or m.get("erp_goods_code") or "").strip()
                    if not code:
                        continue
                    name = str(m.get("name") or "").strip() or str(key or "").strip()
                    spec = str(m.get("spec_note") or "").strip() or _dims_text(
                        m.get("length_mm"), m.get("width_mm"), m.get("height_mm"))
                    extra = str(m.get("match_key") or m.get("fid") or key or "").strip()
                    add(code, name, _GT_MATERIAL, spec, extra)
                    _matched += 1
                    if _matched >= _mat_lim:
                        break
        except Exception as e:                                    # noqa: BLE001
            errors.append("material_master：%s: %s" % (type(e).__name__, e))

    items.sort(key=lambda x: (
        0 if term and x["code"].lower().startswith(term) else 1,
        0 if term and term in x["name"].lower() else 1,
        x["code"].lower(),
    ))
    total = len(items)
    return {"ok": True, "items": items[:lim], "total": total,
            "q": term, "goods_type": gt, "limit": lim,
            "truncated": total > lim, "errors": errors}


def _exact_code(index, keys):
    """按业务键（物料键 / fid / match_key / part_no）在 material_exact 里取唯一编码。"""
    exact = index.get("material_exact") or {}
    for ek in keys:
        nk = _name_key(ek)
        if not nk:
            continue
        codes = []
        for _dims, code in (exact.get(nk) or []):
            if code not in codes:
                codes.append(code)
        if len(codes) == 1:
            return codes[0]
    return ""


def _candidate_payload(cands, reason="", limit=8):
    """ERP 主数据候选 → 可读列表（code + 尺寸 + 原因），前端不再只看到空号。"""
    out = []
    for item in (cands or [])[:max(0, int(limit or 8))]:
        try:
            lib_dims, code = item
        except (TypeError, ValueError):
            continue
        code = str(code or "").strip()
        if not code:
            continue
        dims = []
        if isinstance(lib_dims, (list, tuple)):
            for v in lib_dims[:4]:
                try:
                    dims.append(round(float(v), 4))
                except (TypeError, ValueError):
                    dims.append(v)
        out.append({"code": code, "dims": dims, "reason": str(reason or "")})
    return out


def _detail(status, reason="", candidates=None, rule_id="", source=""):
    return {
        "status": str(status or ""),
        "reason": str(reason or ""),
        "candidates": list(candidates or []),
        "rule_id": str(rule_id or ""),
        "source": str(source or ""),
    }


_RULE_CODE_CACHE = {"mtime": None, "map": {}}


def _rule_declared_code(rule_id):
    """派生材料规则里写死的基材料号（rows[0].erp_code）；没写返回空串。

    只读规则配置，不碰 ERP 主档：规则即真值，料号由人工/bom.xlsx 确认过。
    规则文件按 mtime 失效，改规则立即生效（不做长期进程缓存）。
    """
    _rid = str(rule_id or "").strip()
    if not _rid:
        return ""
    try:
        from business_logic.bom_rules import _craft_rows, _clean_mat_rows, _RULES_FILE
        _mt = os.path.getmtime(_RULES_FILE)
    except Exception:                                      # noqa: BLE001
        return ""
    if _RULE_CODE_CACHE.get("mtime") != _mt:
        _m = {}
        try:
            for _r in _craft_rows("material"):
                _rows = _clean_mat_rows(_r.get("rows"))
                _c = str((_rows[0].get("erp_code") if _rows else "") or "").strip()
                if _c:
                    _m[str(_r.get("id") or "").strip()] = _c
        except Exception:                                  # noqa: BLE001
            _m = {}
        _RULE_CODE_CACHE["mtime"] = _mt
        _RULE_CODE_CACHE["map"] = _m
    return _RULE_CODE_CACHE["map"].get(_rid, "")


def _match_one(row, index, product_name="", is_assembly=False, custom_rules=None):
    """单行匹配 → (code, type, stat)。

    stat: matched / protected / no_name / no_candidate / dim_mismatch / ambiguous
    """
    row = row or {}
    # 落库前的行可能没有 goods_type；bom_level 是树层的权威身份，优先认它，
    # 其余交给 classify_goods_type（复用类型规则/材质/自制外购口径）。
    _bl = str(row.get("bom_level") or "").strip().lower()
    _raw_gt = str(row.get("goods_type") or "").strip()
    if _bl == "product" or _raw_gt == "1":
        gt = _GT_PRODUCT
    elif _bl == "material":
        gt = _GT_MATERIAL
    else:
        gt = classify_goods_type(row, product_name=product_name,
                                 is_assembly=is_assembly)
    cur = str(row.get("erp_material_code") or "").strip()
    st = str(row.get("erp_match_status") or "").strip().lower()
    # ★ 2026-11-28（用户实报「我换了材料，ERP编号没有变化」）：材料行的权威身份是
    #   `material`（物料库键），不是自定义显示名（「新增材料29」在物料库里查不到）。
    #   先按物料键取唯一编码；材料行旧手工号与物料库不一致时以物料库为准
    #   （材料换了号也必须跟着换），approved/autocode 等已定版状态仍原样保留。
    _mat_code = _exact_code(index, (row.get("material"),)) if gt == _GT_MATERIAL else ""
    # ★ 2026-11-28（用户实报「把 ERP 编号都删除了，保存又变回来」）：
    #   界面显式清空 ≠ 没填。带 manual_clear 的行保持空号，交给
    #   “一次性保存全部”按分类重新取号；不能在这里按名称/尺寸把旧号补回来。
    if not cur and st == "manual_clear":
        return "", str(row.get("erp_type") or ""), "protected", _detail(
            "protected", "界面显式清空，保持空号待重新取号", source="manual_clear")
    if cur and st in _PROTECTED_STATUS:
        if _mat_code and st == "manual" and cur != _mat_code:
            return _mat_code, str(gt), "matched", _detail(
                "matched", "材料键优先于手工显示名", source="material_key")
        return cur, str(row.get("erp_type") or ""), "protected", _detail(
            "protected", "人工/已审核值，系统不覆盖", source=st or "protected")
    # ★ 2026-12-04（BTT1174 实报「派生材料行料号被清空」）：派生材料规则里写死的
    #   erp_code 是 bom.xlsx 真值（RP圓管 45*1.0*6450MM → 10RP060450106450），
    #   本地物料主档还没建档 —— 但号本身是对的，不能被「主档无同名」清空。
    #   行上没带编码时按 _rule_id 回查规则配置（派生行可能被重建过、编码键丢了），
    #   拿到就视同已定号：只保护、不猜、不覆盖。
    if str(row.get("_rule_id") or "").strip():
        if not cur:
            cur = _rule_declared_code(row.get("_rule_id"))
        if cur:
            return cur, str(row.get("erp_type") or ""), "protected", _detail(
                "protected", "派生材料规则指定的料号，不回退主档匹配", source="rule_code")
    if gt == 0:
        return "", "", "skip", _detail("protected", "产品/工程层不参与 ERP 编码匹配")
    # ★ 2026-11-30（用户口径「产品/部件/材料统一规则，我可自定义，解析不调 ERP」）：
    #   自定义规则优先于内置名称+尺寸兜底；只读本地主数据，第一条命中即停。
    _custom_code = _match_custom(row, gt, custom_rules, index)
    if _custom_code:
        return _custom_code, str(gt), "matched", _detail(
            "matched", "自定义规则命中", source="custom_rule")
    nk = _name_key(row.get("name"))
    if not nk:
        return "", "", "no_name", _detail(
            "missing", "图纸行没有可用名称，无法匹配 ERP 主数据")
    _name_nk = nk
    book = index.get({_GT_PRODUCT: "product", _GT_MATERIAL: "material",
                      _GT_PART: "part"}.get(gt, "")) or {}
    # ★ 2026-11-24：材料行先用图纸上的业务键（fid / match_key / part_no）
    # 精确命中 material_master 的同一业务键；唯一命中就直接采用。
    # 同名多编码（门吸有 21 条）不再因为“名称多义”把已录入的 ERP 编号清空。
    # ★ 2026-11-28（用户实报「我换了材料，ERP编号没有变化」）：材料键本身也参与精确命中，
    #   且优先于显示名 —— 材料行的净尺寸是宿主板件尺寸，不能拿它去卡 2440*1220*12
    #   这类物料库规格。非材料行仍只认 fid / match_key / part_no 三个精确业务键。
    _exact_keys = ((row.get("material"), row.get("fid"), row.get("match_key"), row.get("part_no"))
                   if gt == _GT_MATERIAL
                   else (row.get("fid"), row.get("match_key"), row.get("part_no")))
    _code = _mat_code or _exact_code(index, _exact_keys)
    if _code:
        return _code, str(gt), "matched", _detail(
            "matched", "业务键精确命中", source="exact_key")
    # ★ 2026-11-27：精确键循环会复用 nk；这里必须用回名称键，否则材料行
    #   只要没有 fid/match_key/part_no 就永远查不到名称索引（no_candidate）。
    cands = book.get(_name_nk) or []
    if not cands:
        return "", "", "no_candidate", _detail(
            "withheld", "ERP 主数据没有同名候选", source="name")
    dims = _row_dims(row, gt)
    codes = []
    name_hit = False
    for lib_dims, code in cands:
        name_hit = True
        if _dims_match(lib_dims, dims):
            if code not in codes:
                codes.append(code)
    if not codes:
        return "", "", ("dim_mismatch" if name_hit else "no_candidate"), _detail(
            "withheld", "同名候选存在，但尺寸/厚度都不符",
            candidates=_candidate_payload(cands, "尺寸不符"), source="name+dims")
    if len(codes) > 1:
        return "", "", "ambiguous", _detail(
            "withheld", "同名同尺寸命中多个编码，未替用户选择",
            candidates=_candidate_payload(cands, "同名同尺寸多码"), source="name+dims")
    return codes[0], str(gt), "matched", _detail(
        "matched", "名称 + 尺寸唯一命中", source="name+dims")


def match_rows(rows, index, product_name="", is_assembly=False, custom_rules=None):
    """就地给行填/清 ERP 编码，返回统计。纯函数（index/规则可注入，便于测试）。"""
    stats = {"matched": 0, "protected": 0, "no_name": 0, "no_candidate": 0,
             "dim_mismatch": 0, "ambiguous": 0, "skip": 0, "cleared": 0,
             "custom": 0, "withheld": 0}
    if not index or not index.get("ok"):
        return stats
    try:
        from business_logic import biz_row_origin as _RO
    except Exception:                                      # noqa: BLE001
        _RO = None
    for row in (rows or []):
        if not isinstance(row, dict):
            continue
        code, gtype, st, detail = _match_one(
            row, index, product_name, is_assembly, custom_rules=custom_rules)
        stats[st] = stats.get(st, 0) + 1
        row["erp_match_detail"] = dict(detail or {})
        if _RO is not None and st not in ("skip",):
            try:
                if st == "matched":
                    _RO.set_decision(
                        row, status=_RO.D_ACCEPTED, field="erp_material_code",
                        reason=str((detail or {}).get("reason") or ""),
                        method="erp_code_match", actor="system",
                        assignment={"source": "rule"},
                        rule_id=str((detail or {}).get("rule_id") or ""),
                        evidence=row.get("source_evidence"),
                        value=code,
                    )
                elif st == "protected":
                    _RO.set_decision(
                        row, status=_RO.D_PROTECTED, field="erp_material_code",
                        reason=str((detail or {}).get("reason") or "人工保护"),
                        method="erp_code_match", actor="user",
                        assignment={"source": "manual"}, value=code,
                    )
                else:
                    _RO.withhold(
                        row, field="erp_material_code",
                        reason=str((detail or {}).get("reason") or st),
                        candidates=(detail or {}).get("candidates"),
                        method="erp_code_match", actor="system",
                        assignment={"source": "rule"},
                        rule_id=str((detail or {}).get("rule_id") or ""),
                        evidence=row.get("source_evidence"),
                    )
                    stats["withheld"] += 1
            except Exception:                              # noqa: BLE001
                pass
        if st == "protected" or st == "skip":
            continue
        old = str(row.get("erp_material_code") or "").strip()
        if st == "matched":
            # 自定义规则命中时单独计数，便于「一次性保存」回执区分来源。
            try:
                _gt_int = int(gtype)
            except (TypeError, ValueError):
                _gt_int = 0
            if custom_rules and _match_custom(row, _gt_int, custom_rules, index) == code:
                stats["custom"] += 1
            row["erp_material_code"] = code
            row["erp_match_status"] = "matched"
            row["erp_type"] = gtype
            continue
        # 没匹配：已有非保护编码也要清空，不能把上一轮猜的号带进库
        if old:
            stats["cleared"] += 1
        row["erp_material_code"] = ""
        row["erp_match_status"] = ""
        row["erp_type"] = ""
    return stats


def fill_erp_codes_before_save(parts, assemblies=None, product_name=""):
    """唯一落库漏斗调用：产品/部件/材料按统一规则匹配，没命中留空。

    规则来源：
      · `config/bom_rules.json → erp_code_rules` 用户自定义规则（优先级命中）；
      · 未命中时走内置“名称 + 长宽高唯一”兜底。
    只读本地同步表，**不调用 ERP 接口**。数据库不可用时不动任何行，避免误清编码。

    返回 (stats, message)。
    """
    index = _load_index()
    if not index.get("ok"):
        return {"ok": False}, str(index.get("message") or "索引不可用")
    custom_rules = _load_custom_rules()
    stats = match_rows(parts or [], index, product_name=product_name,
                       is_assembly=False, custom_rules=custom_rules)
    if assemblies:
        asm_stats = match_rows(assemblies, index, product_name=product_name,
                               is_assembly=True, custom_rules=custom_rules)
        for k, v in asm_stats.items():
            stats[k] = stats.get(k, 0) + v
    stats["ok"] = True
    stats["custom_rule_count"] = len(custom_rules)
    msg = ("产品/部件/材料 ERP 编码（本地规则，不调ERP）：命中 %d（自定义 %d），"
           "保护 %d，无同名 %d，尺寸不符 %d，多义 %d，暂缓 %d，清空 %d；自定义规则 %d 条"
           % (stats.get("matched", 0), stats.get("custom", 0),
              stats.get("protected", 0), stats.get("no_candidate", 0),
              stats.get("dim_mismatch", 0), stats.get("ambiguous", 0),
              stats.get("withheld", 0), stats.get("cleared", 0),
              len(custom_rules)))
    return stats, msg
