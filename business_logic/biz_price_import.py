# -*- coding: utf-8 -*-
"""ERP 单价表（CSV）→ 物料库：单价 + 采购口径 + 物料级换算。

起因（2026-10-29 用户口径）
--------------------------
「这里有对应 erp 品号对应的单价」——用户给了 ERP 导出的单价表（157 行 / 23 个品号）。
此前从 4 份拆单 Excel 导入的外购材料，单价一律是 0（拆单表里没有价格），
界面标红「待补单价」，报价时材料费记 0 并进「数据缺口」。现在把 ERP 的价补进去。

单价口径（**每个品号一条规则，理由写进 price_basis，可回溯可改**）
----------------------------------------------------------
① 板材（用量单位=㎡，且规格是「长*宽*厚」的整张规格）→ ERP 按**张**计价、用量按**平方米**
   - 证据 1：ERP 物料副本里 7500+ 条板材都是 price_unit=张 / qty_unit=平方米 / stock_unit=张；
     同一套 ERP 里 18mm 2440×1220 中密度板单价 125 元/张，与本次 18mm 混油多层板 161.95 同量级。
   - 证据 2：按「张」折算单价：18mm≈54 元/㎡、9mm 澳松≈28 元/㎡、3mm≈17.8 元/㎡ —— 与行情一致；
     若按「㎡」直接读，18mm 会变成 162 元/㎡（贵 2~3 倍，明显不对）。
   - 落地：purchase_unit=张 + 一条物料级换算「1 张 = 长×宽 ㎡」（长宽取物料库规格备注）。
     用量单位仍是 ㎡ —— BOM 的用量口径一个字没动，只改「怎么买、多少钱」。
② 计件件（用量单位=piece）→ ERP 单价即每件价（挂件 0.43 元/只、条灯 63.02 元/根）。
③ 面积但不是整张规格（封边木皮 30*0.5）→ 单价按「平方米」写入，备注写明
   「ERP 若为按卷/按米计价，需补一条换算」—— 宁可把口径标出来，也别静默按错单位算钱。

只更新单价与采购口径，不动名称/规格/类别；本地没有的品号不建档（没有规格就没法折算单张面积）。
重复执行结果一致（幂等）。
"""
import csv
import datetime as dt
import os

# ================================================================ 基础工具
_ENGINES = {}
_READY = set()

# 单价口径标签（写进 price_basis，界面上能看出这个价是按什么算的）
KIND_SHEET = "板材·按张"
KIND_PIECE = "计件·按件"
KIND_AREA = "面积·按平方米"

# 面积单位的各种写法 → 统一 m2（与 biz_part_template._norm_unit 同口径）
_AREA_UNITS = {"m2", "m²", "㎡", "平方米", "平米", "平方"}


def _s(v):
    return ("" if v is None else str(v)).strip()


def _norm_area_unit(u):
    return "m2" if _s(u).lower() in _AREA_UNITS else _s(u).lower()


def _canon_area_unit(u):
    """用量/计价单位归一（中文写法、内部键、unit_alias 编号都认）。

    口径来源：material_master 的三个单位列自 2026-11-07「显示名称 / 库存编号」
    改造后存的是 unit_alias **编号**，面积类编号不是字面 "m2"。旧判定只认
    m2/㎡/平方米 等写法，编号进来就落到「计件」分支：板材按件计价、
    平米→张 换算不建 —— 材料费差一个数量级。这里先过 bom_units.norm_unit
    （运行时 unit_alias 表优先）再按量纲判定，与 bom_master_data 取单位同口径。
    """
    s = _s(u)
    if not s:
        return ""
    k = _norm_area_unit(s)
    if k == "m2":
        return "m2"
    try:
        from backend.bom_units import norm_unit as _nu, dim_of as _dim
        kn = _norm_area_unit(_nu(s))
        if kn == "m2" or _dim(s) == "area" or _dim(_nu(s)) == "area":
            return "m2"
        return kn or k
    except Exception:                                        # noqa: BLE001
        return k


def _url():
    from common.db_common import db_url
    return str(db_url())


def _engine():
    url = _url()
    if url not in _ENGINES:
        from sqlalchemy import create_engine
        _ENGINES[url] = create_engine(url, pool_pre_ping=True)
    return _ENGINES[url]


# ================================================================ 读 CSV
def _read_text(path):
    """读文本：utf-8-sig 优先，退回 gbk（ERP 导出常见两种编码）。"""
    with open(path, "rb") as fh:
        raw = fh.read()
    for enc in ("utf-8-sig", "gbk", "gb18030", "utf-16"):
        try:
            return raw.decode(enc)
        except Exception:                                    # noqa: BLE001
            continue
    return raw.decode("utf-8", errors="replace")


def parse_price_csv(path):
    """单价表 CSV → 按品号去重的行。

    列序（ERP 导出固定 5 列，**无表头**）：类别编号, 名称, 品号, TS编码, 单价。
    也兼容带表头的一行（表头行里没有纯数字品号 → 自动跳过）。

    返回 {rows:[{code,name,cat_no,cat_name,ts,price}], conflicts:[…], bad:n, total:n}
    conflicts = 同一品号出现不同单价的行（真冲突，要报给用户，不静默取第一条）。
    """
    text = _read_text(path)
    reader = csv.reader(text.splitlines())
    rows, conflicts, bad = [], [], 0
    seen = {}
    for raw in reader:
        cells = [_s(c) for c in raw]
        if len(cells) < 3:
            bad += 1
            continue
        code = cells[2].replace(" ", "")
        price_txt = cells[4] if len(cells) > 4 else ""
        if not code.isdigit():                               # 表头/异常行
            bad += 1
            continue
        try:
            price = float(price_txt)
        except Exception:                                    # noqa: BLE001
            bad += 1
            continue
        rec = {"code": code,
               "cat_no": cells[0],
               "cat_name": cells[1],          # ERP 导出里这一列是**类别名**（如 多层板/中纤板）
               "ts": cells[3] if len(cells) > 3 else "",
               "price": price}
        old = seen.get(code)
        if old is not None:
            if abs(old["price"] - price) > 1e-9:
                conflicts.append({"code": code, "a": old["price"], "b": price})
            continue                                       # 重复行：按品号去重
        seen[code] = rec
        rows.append(rec)
    return {"rows": rows, "conflicts": conflicts, "bad": bad, "total": len(rows)}


# ================================================================ 口径判定
def _sheet_area(spec_note):
    """规格备注 → (单张面积㎡, 说明文字)；不是整张规格时返回 (None, "")。

    整张判定：规格里能解析出**三个**纯尺寸（长*宽*厚）→ 取最大的两个当长宽；
    只有两个（宽*厚，如封边条 30*0.5）→ 不是整张，不给面积（宁缺勿猜）。
    """
    try:
        from business_logic.biz_spec_parse import _spec_dims
        dia, thick, length, dims = _spec_dims(spec_note or "")
    except Exception:                                        # noqa: BLE001
        return None, ""
    if dia is not None or length is not None:
        return None, ""
    if len(dims) < 3:
        return None, ""
    plate = sorted(dims, reverse=True)[:2]
    area = plate[0] * plate[1] / 1_000_000.0
    return area, "1张=%g×%g=%.4f㎡" % (plate[0], plate[1], area)


def decide_basis(rec, mat):
    """一个品号 + 物料库现有行 → 单价口径方案。

    返回 {kind, price_unit, purchase_unit, usage_unit, conversion?, basis, note}
    conversion = {from_unit, to_unit, factor, dimension, round_up, note} 或 None
    """
    uu = _canon_area_unit(mat.get("usage_unit") or mat.get("price_unit"))
    spec = _s(mat.get("spec_note"))
    src = "类别%s %s" % (rec.get("cat_no") or "-", rec.get("cat_name") or "-")
    if rec.get("ts"):
        src += " · %s" % rec.get("ts")
    raw_unit = ""
    pb = _s(mat.get("price_basis"))
    if pb.startswith("拆单单位："):
        raw_unit = pb.replace("拆单单位：", "").strip()

    # ① 整张板材 → 按张计价
    if uu == "m2":
        area, desc = _sheet_area(spec)
        if area:
            return {
                "kind": KIND_SHEET,
                "price_unit": "张", "purchase_unit": "张", "usage_unit": uu,
                "conversion": {"from_unit": "m2", "to_unit": "张", "factor": round(area, 6),
                               "dimension": "area", "round_up": 0,
                               "note": "%s（按物料库规格备注 %s 算）" % (desc, spec)},
                "basis": "ERP单价（%s）：%s 元/张（%s）" % (src, _fmt(rec.get("price")), desc),
                "note": "板材按张计价、用量按平方米（ERP 板材口径）",
            }
        # ③ 面积但不是整张（封边条等）：按平方米写，口径标注清楚
        return {
            "kind": KIND_AREA,
            "price_unit": uu, "purchase_unit": uu, "usage_unit": uu,
            "conversion": None,
            "basis": "ERP单价（%s）：%s 元/%s（按拆单计量单位；规格 %s 非整张，"
                     "若 ERP 实为按卷/按米计价需补换算）"
                     % (src, _fmt(rec.get("price")), raw_unit or uu, spec or "-"),
            "note": "面积口径：非整张规格，未建换算",
        }

    # ② 计件
    return {
        "kind": KIND_PIECE,
        "price_unit": uu or "piece", "purchase_unit": uu or "piece", "usage_unit": uu or "piece",
        "conversion": None,
        "basis": "ERP单价（%s）：%s 元/%s（拆单按%s计量，1%s=1件）"
                 % (src, _fmt(rec.get("price")), raw_unit or (uu or "件"),
                    raw_unit or (uu or "件"), raw_unit or "件"),
        "note": "计件口径：按件计价",
    }


def _fmt(v):
    try:
        f = float(v)
    except Exception:                                        # noqa: BLE001
        return str(v)
    if abs(f - round(f)) < 1e-9:
        return "%d" % round(f)
    return ("%.6f" % f).rstrip("0").rstrip(".")


# ================================================================ 落库
def _fetch_materials(codes):
    """按品号取物料库现有行（match_key 或 material_code 都认），**命中的全部行**。

    ★ 2026-11-23：match_key 是主键、material_code 只是普通索引列（非唯一），
    同一 ERP 品号可以对应多条本地物料行（18mm 与 9mm 同品号；或本地行按材质
    命名、品号只写在 material_code）。旧实现只留 rows[0] 却把单价口径写给它
    自己算出的换算行上，另一条行既拿不到换算、又被动改了采购单位。
    """
    from sqlalchemy import text
    out = {}
    if not codes:
        return out
    eng = _engine()
    with eng.connect() as c:
        for code in codes:
            rows = c.execute(text(
                "SELECT material_code, match_key, name, category, price, usage_unit, "
                "purchase_unit, price_unit, spec_note, price_basis FROM material_master "
                "WHERE match_key=:k OR material_code=:k ORDER BY match_key"),
                {"k": code}).mappings().all()
            if rows:
                out[code] = [dict(r) for r in rows]
    return out


def _upsert_conversion(c, material_key, conv):
    """物料级换算：有则改、无则加（幂等，不产生重复行）。

    不依赖主键列名（现库里 unit_conversion 没有 id 字段）→ 用 UPDATE 影响行数判断。
    """
    from sqlalchemy import text
    now = dt.datetime.now()
    params = {"f": float(conv["factor"]), "d": conv.get("dimension"),
              "r": int(conv.get("round_up") or 0), "n": conv.get("note"), "u": now,
              "mk": material_key, "fu": conv["from_unit"], "tu": conv["to_unit"]}
    res = c.execute(text(
        "UPDATE unit_conversion SET factor=:f, dimension=:d, round_up=:r, note=:n, "
        "updated_at=:u WHERE material_key=:mk AND from_unit=:fu AND to_unit=:tu"), params)
    if res.rowcount:
        return "updated"
    c.execute(text(
        "INSERT INTO unit_conversion (material_key, from_unit, to_unit, factor, "
        "dimension, round_up, note, updated_at) "
        "VALUES (:mk, :fu, :tu, :f, :d, :r, :n, :u)"), params)
    return "added"


def _ensure_price_basis_width():
    """price_basis 只有 20 字，装不下「单价口径 + 依据」→ 需要时加宽（幂等，不动已有值）。

    只加宽不改类型语义：nvarchar(20) → nvarchar(128)，已有数据原样保留。
    非 SQL Server（离线/测试库）直接跳过。
    """
    from sqlalchemy import text
    eng = _engine()
    if eng.dialect.name != "mssql":
        return False
    with eng.connect() as c:
        row = c.execute(text(
            "SELECT CHARACTER_MAXIMUM_LENGTH FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_NAME='material_master' AND COLUMN_NAME='price_basis'")).first()
    if not row or row[0] is None or int(row[0]) >= 128:
        return False
    with eng.begin() as c:
        c.execute(text("ALTER TABLE material_master ALTER COLUMN price_basis nvarchar(128) NULL"))
    return True


def import_price_csv(path, dry_run=False, only=None):
    """ERP 单价 CSV → 物料库。返回统计与逐品号明细。

    dry_run=True：只算方案不落库。
    only=[品号]：只处理指定品号（默认全表）。
    """
    from sqlalchemy import text
    parsed = parse_price_csv(path)
    rows = parsed["rows"]
    if only:
        keep = set(str(x) for x in only)
        rows = [r for r in rows if r["code"] in keep]
    mats = _fetch_materials([r["code"] for r in rows])

    plans, skipped = [], []
    for rec in rows:
        matched = mats.get(rec["code"]) or []
        if not matched:
            skipped.append({"code": rec["code"], "name": rec.get("cat_name") or "",
                            "reason": "物料库里没有这个品号，未建档（缺规格就没法折算）"})
            continue
        if float(rec["price"]) <= 0:
            skipped.append({"code": rec["code"], "name": rec.get("cat_name") or "",
                            "reason": "ERP 单价为 0，不写入"})
            continue
        # 逐行定口径：单张面积、用量单位都取自**该行自己的**规格备注；
        # match_key 才是物料库主键，后续换算行必须挂在它下面（见 _upsert_conversion）。
        for mat in matched:
            mk = _s(mat.get("match_key")) or rec["code"]
            d = decide_basis(rec, mat)
            plans.append({"code": rec["code"], "match_key": mk,
                          "name": _s(mat.get("name")) or rec.get("cat_name") or "",
                          "erp_cat": rec.get("cat_name") or "",
                          "price": rec["price"], "kind": d["kind"],
                          "old_price": float(mat.get("price") or 0),
                          "usage_unit": d["usage_unit"], "purchase_unit": d["purchase_unit"],
                          "price_unit": d["price_unit"], "basis": d["basis"],
                          "conversion": d["conversion"], "note": d["note"],
                          "spec_note": _s(mat.get("spec_note"))})

    stat = {"ok": True, "file": os.path.abspath(path), "dry_run": bool(dry_run),
            "csv_rows": parsed["total"], "csv_bad": parsed["bad"],
            "conflicts": parsed["conflicts"], "planned": len(plans),
            "skipped": skipped, "updated": 0, "conversions": 0, "details": []}
    if dry_run:
        stat["details"] = plans
        return stat

    eng = _engine()
    now = dt.datetime.now()
    upd = conv_n = 0
    widened = _ensure_price_basis_width()
    # ★ 2026-11-07：价格导入也要遵守「前端显示名称 / 数据库存编号」——
    #   decide_basis 返回的「张 / 件」是给文案看的，落库前统一换成 unit_alias 编号。
    #   识别不了的值保留原样（不猜）。换算表 unit_conversion 保持原写法：
    #   UnitDB 读取时会 norm_unit 归一，中文与编号等价，改了反而会留下孤儿规则行。
    def _code(v):
        try:
            from business_logic import biz_unit as _bu
            return _bu.to_code(v) or _s(v)
        except Exception:                                        # noqa: BLE001
            return _s(v)
    with eng.begin() as c:
        for p in plans:
            # 按主键 match_key 精确更新：品号只用于匹配（material_code 非唯一），
            # 用 "match_key=:k OR material_code=:k" 会把别的行一起改掉（口径来自别的行）。
            c.execute(text(
                "UPDATE material_master SET price=:p, price_unit=:pu, purchase_unit=:pu2, "
                "price_basis=:pb, updated_at=:u WHERE match_key=:k"),
                {"p": float(p["price"]), "pu": _code(p["price_unit"]),
                 "pu2": _code(p["purchase_unit"]),
                 "pb": p["basis"], "u": now, "k": p["match_key"]})
            upd += 1
            if p.get("conversion"):
                # UnitDB 只按 material_master.match_key 取换算（_load_erp 灌的就是
                # match_key）→ 换算行挂品号会变孤儿行：导入报告写着「已建换算」，
                # 报价端却永远报「缺换算 ㎡→张」、材料费记 0。
                _upsert_conversion(c, p["match_key"], p["conversion"])
                conv_n += 1
    stat["updated"] = upd
    stat["conversions"] = conv_n
    stat["details"] = plans
    stat["price_basis_widened"] = bool(widened)
    _reset_caches()
    return stat


def _reset_caches():
    """让运行中的服务立刻用上新单价/新换算（否则要重启才生效）。"""
    try:
        from backend.bom_master_data import reset_material_db
        reset_material_db()
    except Exception:                                        # noqa: BLE001
        pass
    try:
        from backend.bom_units import reset_unit_db
        reset_unit_db()
    except Exception:                                        # noqa: BLE001
        pass


def price_report():
    """当前物料库里外购材料的单价状态（给界面/自查用）。"""
    from sqlalchemy import text
    eng = _engine()
    out = []
    with eng.connect() as c:
        for r in c.execute(text(
            "SELECT match_key, name, price, price_unit, purchase_unit, usage_unit, "
            "spec_note, price_basis FROM material_master "
            "WHERE match_key LIKE '3%' ORDER BY match_key")).mappings():
            out.append(dict(r))
    return out
