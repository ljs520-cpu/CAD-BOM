# -*- coding: utf-8 -*-
"""biz_unit —— 单位库 / ERP 单位主数据同步（2026-11-04）。

口径（与 business_logic/biz_material、biz_process、biz_goods_sort 对称）
---------------------------------------------------------------------
    unit_alias.alias = 单位名称（中文写法，主键，ERP fUnitName）
    unit_alias.unit  = 单位代号（ERP fUnitCode；本地内置键如 t/box/piece）

    · 单位数据从数夫 sfapi「表单接口」拉取（config_app.json 的 erp_api_unit，
      BaseFormInter/GetData，form=ADM009_FrmUnit / inter=ADM009_FrmUnit_QUERY），只读；
    · 同步只 upsert，**且默认只补本地没有的别名**：
        - 别名本地没有          → 新增（unit=ERP 代号）
        - 别名已有、代号相同    → 不变
        - 别名已有、代号不同    → **默认不覆盖**，只计入冲突并提示；
                                  要按 ERP 覆盖得传 force=True（界面按住 Shift 点）。
      为什么默认不覆盖：`unit` 是算价链路用的**内部归一键**（`backend/bom_units.norm_unit`
      的返回值直接拿去查 unit_conversion / 物料用量单位）。ERP 代号（PCS/SET…）和本地
      内置键（piece/set…）写法不同，一覆盖就会让既有换算查不到 → 材料费静默记 0。
      冲突列出来给人看，比机器替人改口径安全。
    · 本地多出来的别名不删除（ERP 停用单位不影响历史 BOM）。

字段映射（ERP → 本表）
----------------------
    fUnitName → alias   (单位名称, PK)
    fUnitCode → unit    (单位代号)

    ★ 数夫返回字段全小写（funitname / funitcode），与用户/物料/工序接口一致，
      键统一小写去空白后匹配别名表。
"""

import os as _os
import sys as _sys

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT, _os.path.join(_ROOT, "business_logic"), _os.path.join(_ROOT, "common")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

from sqlalchemy import text

UNIT_TABLE_SQL = """
CREATE TABLE unit_alias (
    alias       NVARCHAR(32)  NOT NULL,
    unit        NVARCHAR(16)  NOT NULL,
    note        NVARCHAR(128) NULL,
    updated_at  DATETIME DEFAULT (GETDATE()),
    CONSTRAINT PK_unit_alias PRIMARY KEY (alias)
)"""

# ERP 字段 → 本表列 的别名（键统一小写去空白后匹配，兼容大小写/中英文）
_UNIT_ALIASES = {
    "alias": ("funitname", "funit_name", "unit_name", "funitmc",
              "单位名称", "单位名", "别名"),
    "unit":  ("funitcode", "funit_code", "unit_code", "funitno",
              "单位代号", "单位编码", "单位"),
}

# 落库时写进 note，便于区分手工维护的行
_SYNC_NOTE = "ERP 同步"

_READY = set()
_ENGINES = {}


# ---------------------------------------------------------------- 基础
def _s(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    return str(v).strip()


def _fit(v, n):
    return _s(v)[:n]


def _pick(d, keys):
    """按别名顺序取第一个有值的字段（d 的键已小写去空白）。"""
    for k in keys:
        if k in d and d[k] is not None and _s(d[k]) != "":
            return d[k]
    return None


def _norm_unit(d):
    """ERP 单行 → (本地行, 警告列表)。纯函数，不碰数据库。"""
    raw = {str(k).strip().lower(): v for k, v in (d or {}).items()}
    alias = _fit(_pick(raw, _UNIT_ALIASES["alias"]), 32)
    if not alias:
        raise ValueError("缺 alias（单位名称/fUnitName）")
    unit = _fit(_pick(raw, _UNIT_ALIASES["unit"]), 16)
    warns = []
    if not unit:
        # 代号空着不如不写：norm_unit 拿空串当「没命中」，会退回原写法，
        # 比造一条 alias→'' 的假映射好。仍入库，便于看到 ERP 有这个名字。
        unit = alias
        warns.append("单位代号为空，暂用单位名称代替")
    return {"alias": alias, "unit": unit}, warns


def _engine(url=None):
    """本地库 engine（★ 与 biz_process 同一套：common.master_crud.engine）。"""
    from common import master_crud as _mc
    return _mc.engine(url=url or _mc.local_url(), cache=_ENGINES)


def ensure_table():
    """幂建 unit_alias（正常由 db_seed 建好，这里兜老库缺表）。"""
    from common import master_crud as _mc
    return _mc.ensure_table("unit_alias", UNIT_TABLE_SQL,
                            engine_factory=_engine, ready=_READY, label="单位")


def _api_cfg():
    """sfapi 单位接口配置（erp_api_unit + 继承 erp_api 的地址/账号）。"""
    from common import master_crud as _mc
    return _mc.api_cfg("unit")


def _fetch_from_api(cfg):
    from common import master_crud as _mc
    return _mc.fetch_from_api(cfg)


def _existing(conn):
    """本地现有别名 → {alias(小写): row}。"""
    from common import master_crud as _mc
    return _mc.existing(conn, "unit_alias", ("alias", "unit", "note"), "alias")


def _empty_stats():
    from common import master_crud as _mc
    return {**_mc.empty_stats(), "conflicts": 0}


# ---------------------------------------------------------------- 同步
def sync_units(dry_run=False, force=False):
    """从 ERP 拉单位表 → upsert 到 unit_alias（只读 ERP，不删本地行）。

    与物料/工序同步**不同的一点**：单位表体量只有几百行，本地有没有数据都照样拉
    （它的目的本来就是「补缺」，不是省一次大查询）。`force` 的语义也不同：
      force=False → 只补新别名，同名不同代号的行只报冲突、不改（默认，安全）；
      force=True  → 同名别名也按 ERP 代号覆盖（会改变单位归一结果，慎用）。

    返回 {ok, mode, source, api, dry_run, stats, message, hint?, errors, warnings}。
    接口失败不抛异常，返回 ok=False，便于前端直接展示原因。
    """
    ensure_table()
    api = _api_cfg()
    use_api = bool(_s(api.get("base_url")))
    if not use_api:
        return {"ok": False, "mode": "none", "source": "未配置 sfapi 接口",
                "api": None, "dry_run": bool(dry_run), "stats": _empty_stats(),
                "message": "没有可用的单位数据源（未配置 erp_api.base_url）",
                "hint": "请检查 config_app.json 的 erp_api（base_url / username / password）"
                        "，单位接口段 erp_api_unit 会自动继承它的地址与账号",
                "errors": [], "warnings": [], "error_count": 0, "warning_count": 0}
    base = {"mode": "erp_api",
            "source": "ERP 接口 %s（%s / %s）" % (_s(api.get("base_url")),
                                                _s(api.get("form_code")),
                                                _s(api.get("inter_code"))),
            "api": {"base_url": _s(api.get("base_url")),
                    "path": _s(api.get("path")),
                    "form_code": _s(api.get("form_code")),
                    "inter_code": _s(api.get("inter_code")),
                    "return_fields": _s(api.get("return_fields")),
                    "oth_where": _s(api.get("oth_where"))},
            "dry_run": bool(dry_run)}

    try:
        rows, _res = _fetch_from_api(api)
    except Exception as e:                                       # noqa: BLE001
        # ★ 2026-11-16：不再拼 `{异常类名}: {异常}`。类名（RuntimeError / ConnectionResetError）
        #   会被 common/api_errors 判成「技术明细」→ 同步弹窗里只显示「服务内部错误（trace=xxx）」，
        #   用户看到 trace 却查不到东西。str(e) 对 sfapi_client 的 SfapiError 已经是中文诊断，
        #   直接输出即可；真属技术异常时 api_errors 仍会兜底脱敏，不外泄路径/SQL。
        msg = "读取 ERP 单位失败：%s" % (str(e)[:300] or "未知异常（ERP 接口未返回原因）")
        return {**base, "ok": False, "message": msg,
                "hint": "请检查 config_app.json 的 erp_api_unit（form_code / inter_code / "
                        "return_fields）以及本机能否访问 %s" % _s(api.get("base_url")),
                "stats": _empty_stats(),
                "errors": [{"row": 0, "item": "", "message": msg}], "warnings": [],
                "error_count": 1, "warning_count": 0}

    if not rows:
        return {**base, "ok": True, "message": "拉取数据 0 条（接口未返回任何单位）",
                "stats": _empty_stats(), "errors": [], "warnings": [],
                "error_count": 0, "warning_count": 0}

    src_rows, errors, warnings, seen = [], [], [], {}
    for i, r in enumerate(rows):
        raw = {str(k).strip().lower(): v for k, v in dict(r).items()}
        try:
            row, warns = _norm_unit(raw)
            key = row["alias"].lower()
            if key in seen:
                warnings.append({"row": i + 2, "item": row["alias"],
                                 "message": "单位名称重复，已以后一条为准"})
                src_rows[seen[key]] = row
            else:
                seen[key] = len(src_rows)
                src_rows.append(row)
            for w in warns:
                warnings.append({"row": i + 2, "item": row["alias"], "message": w})
        except Exception as e:                                   # noqa: BLE001
            errors.append({"row": i + 2, "item": "",
                           "message": "%s: %s" % (type(e).__name__, e)})

    stats = _empty_stats()
    stats.update({"total": len(rows), "source_rows": len(src_rows), "failed": len(errors)})

    try:
        with _engine().begin() as c:
            existing = _existing(c)
            insert_batch = []
            for row in src_rows:
                key = row["alias"].lower()
                old = existing.get(key)
                try:
                    if old is None:
                        stats["inserted"] += 1
                        if not dry_run:
                            insert_batch.append(row)
                        existing[key] = row
                        continue
                    if _s(old.get("unit")).lower() == row["unit"].lower():
                        stats["unchanged"] += 1
                        continue
                    # 同名不同代号：默认只报冲突，force=True 才覆盖
                    stats["conflicts"] += 1
                    warnings.append({"row": 0, "item": row["alias"],
                                     "message": "本地代号 %s ≠ ERP 代号 %s%s" % (
                                         _s(old.get("unit")), row["unit"],
                                         "（已按 ERP 覆盖）" if force else "（未覆盖）")})
                    if not force:
                        continue
                    stats["updated"] += 1
                    if not dry_run:
                        c.execute(text(
                            "UPDATE unit_alias SET unit=:u, note=:note, "
                            "updated_at=GETDATE() WHERE alias=:a"),
                            {"a": old["alias"], "u": row["unit"], "note": _SYNC_NOTE})
                    existing[key] = {**old, "unit": row["unit"]}
                except Exception as e:                           # noqa: BLE001
                    stats["failed"] += 1
                    errors.append({"row": 0, "item": row["alias"],
                                   "message": "%s: %s" % (type(e).__name__, e)})
            if insert_batch and not dry_run:
                c.execute(text(
                    "INSERT INTO unit_alias (alias, unit, note, updated_at) "
                    "VALUES (:a, :u, :note, GETDATE())"),
                    [{"a": r["alias"], "u": r["unit"], "note": _SYNC_NOTE}
                     for r in insert_batch])
            stats["skipped"] = stats["unchanged"] + (0 if force else stats["conflicts"])
    except Exception as e:                                       # noqa: BLE001
        stats["failed"] += 1
        errors.append({"row": 0, "item": "",
                       "message": "写库失败：%s: %s" % (type(e).__name__, e)})

    if stats["inserted"] == 0 and stats["updated"] == 0 and stats["failed"] == 0:
        msg = "拉取数据 0 条（%d 个别名已是最新%s）" % (
            stats["unchanged"],
            "、%d 条代号冲突未覆盖" % stats["conflicts"] if stats["conflicts"] else "")
    else:
        msg = ("预览：源 %d 条，新增 %d / 覆盖 %d / 不变 %d / 冲突 %d / 失败 %d"
               if dry_run else
               "源 %d 条：新增 %d / 覆盖 %d / 不变 %d / 冲突 %d / 失败 %d") % (
                   stats["source_rows"], stats["inserted"], stats["updated"],
                   stats["unchanged"], stats["conflicts"], stats["failed"])
    if stats["conflicts"] and not force and not dry_run:
        msg += "（按住 Shift 重点本按钮才会按 ERP 覆盖同名代号）"
    return {**base, "ok": not errors, "message": msg, "stats": stats,
            "errors": errors[:100], "warnings": warnings[:100],
            "error_count": len(errors), "warning_count": len(warnings)}


def list_units(q="", limit=200, offset=0):
    """本地单位别名检索（按别名/代号模糊查），支持 offset 分页给下拉懒加载用。

    返回 offset/total，前端据此判断「还有没有下一屏」。limit 夹在 1..500：
    下拉一屏几十条足够，别一次把整表拉进浏览器。
    """
    try:
        n = max(1, min(int(limit or 200), 500))
    except (TypeError, ValueError):
        n = 200
    try:
        off = max(0, int(offset or 0))
    except (TypeError, ValueError):
        off = 0
    like = "%%%s%%" % _s(q).replace("%", "").replace("_", "")
    params = {"n": n, "off": off, "q": _s(q), "like": like}
    where = "WHERE (:q = '' OR alias LIKE :like OR unit LIKE :like)"
    with _engine().connect() as c:
        rows = c.execute(text(
            "SELECT alias, unit, note, updated_at FROM unit_alias " + where +
            " ORDER BY alias OFFSET :off ROWS FETCH NEXT :n ROWS ONLY"), params
        ).mappings().all()
        total = c.execute(text("SELECT COUNT(1) FROM unit_alias " + where),
                          params).scalar() or 0
    return {"ok": True, "count": len(rows), "offset": off, "total": int(total),
            "rows": [dict(r) for r in rows]}


# ---------------------------------------------------------------- 单位编号化（2026-11-07）
# 用户口径：「得转换为单位别名的单位，前端显示名称，数据库存编号，把 erp 同步下来的
# 单位全部都替换，别名就是编号，然后多个状态，erp对应，erp未对应」。
#   · 库里（material_master.usage_unit/purchase_unit/price_unit）存 **编号**
#     （unit_alias.unit：本地内置键 piece/kg/m2… 或 ERP 代号 S052…）；
#   · 前端显示 **名称**（unit_alias.alias 反查：piece→个、S052→把…）；
#   · 每个单位值带状态：编号在 erp_dict_unit 里有对应代号 → 「ERP对应」，
#     只是本地内置键 → 「ERP未对应」（推 ERP 前要先在单位字典里挂上代号）。

_ALIAS_CACHE = {"amap": None, "codes": None, "cmap": None, "erp": None}


def reset_alias_cache():
    """丢掉别名表 + ERP 字典缓存（同步单位字典 / 界面改了别名后调用）。"""
    for k in _ALIAS_CACHE:
        _ALIAS_CACHE[k] = None


def erp_index():
    """(代号大写→名称, 名称→代号) 的缓存索引；读不到 → 两个空 dict。"""
    if _ALIAS_CACHE["erp"] is None:
        try:
            from business_logic import biz_erp_dict as _d
            pairs = {_s(k): _s(v) for k, v in (_d.unit_code_to_name() or {}).items()}
            _ALIAS_CACHE["erp"] = (
                {k.upper(): v for k, v in pairs.items() if k},
                {v: k for k, v in pairs.items() if v},
            )
        except Exception:                                        # noqa: BLE001
            _ALIAS_CACHE["erp"] = ({}, {})
    return _ALIAS_CACHE["erp"]


def alias_map():
    """{别名: 编号}（unit_alias 全量，带缓存）。表读不到 → 空 dict。"""
    if _ALIAS_CACHE["amap"] is None:
        try:
            ensure_table()
            with _engine().connect() as c:
                rows = c.execute(text("SELECT alias, unit FROM unit_alias")).fetchall()
            _ALIAS_CACHE["amap"] = {_s(r[0]): _s(r[1]) for r in rows if _s(r[0])}
        except Exception:                                        # noqa: BLE001
            _ALIAS_CACHE["amap"] = {}
    return _ALIAS_CACHE["amap"]


def _code_set():
    """{编号小写: 编号原样}（判断一个值是不是已经是编号）。"""
    if _ALIAS_CACHE["codes"] is None:
        codes = {}
        for u in alias_map().values():
            if u:
                codes.setdefault(u.lower(), u)
        _ALIAS_CACHE["codes"] = codes
    return _ALIAS_CACHE["codes"]


def code_alias_map():
    """{编号: 显示名}（别名反查，同编号多别名取第一个，按 alias 排序保证稳定）。"""
    if _ALIAS_CACHE["cmap"] is None:
        cmap = {}
        for a in sorted(alias_map()):
            u = alias_map()[a]
            if u and u not in cmap:
                cmap[u] = a
        _ALIAS_CACHE["cmap"] = cmap
    return _ALIAS_CACHE["cmap"]


def _erp_code_names():
    """{ERP单位代号大写: 名称}（erp_dict_unit，读不到 → 空 dict）。"""
    return erp_index()[0]


def _erp_name_codes():
    """{ERP单位名称: 代号}。"""
    return erp_index()[1]


def to_code(v, amap=None, codes=None, erp_names=None):
    """单位写法 → 库里该存的编号；识别不了返回 None（调用方决定保留原值还是报缺口）。

    识别顺序（★ 编号/ERP代号优先于别名，防止 unit_alias 里的脏行劫持）：
      ① 值已经是编号（piece/kg/S052…，大小写不敏感）→ 库内原样大小写；
      ② 值是 ERP 单位代号（PCS/KG/SET…）→ 先翻译成名称再走③（PCS→个→piece）；
      ③ 值本身就是别名（个/套/公斤…）→ unit_alias 编号（个→piece、公斤→kg…）；
      ④ 符号/俗写兜底（㎡→m2、M2→m2、㎏→kg…）；
      ⑤ 都不中 → None（如 元/m³、元/副 这类单价口径复合写法，不猜）。
    纯函数：amap/codes/erp_names 可注入，方便单测。
    """
    s = _s(v)
    if not s:
        return ""
    amap = alias_map() if amap is None else amap
    codes = _code_set() if codes is None else codes
    erp_names = _erp_code_names() if erp_names is None else erp_names
    # ① 已是编号：直接返回（'PCS' 在 unit_alias 里是别名映射到 S99 的脏行，
    #    但 PCS 本身也是 ERP 代号；先判编号/ERP代号才不会被脏别名带去 S99）
    hit = codes.get(s.lower())
    if hit:
        return hit
    # ② ERP 代号 → 名称 → 编号
    name = erp_names.get(s.upper())
    if name and name in amap:
        return amap[name]
    # ③ 别名 → 编号
    if s in amap:
        return amap[s]
    # ④ 符号兜底
    sym = _SYMBOL_ALIAS.get(s)
    if sym:
        return sym
    return None


def is_erp_code(v):
    """编号是否在 ERP 单位字典里有对应（erp对应 / erp未对应 状态判定）。"""
    s = _s(v)
    if not s:
        return False
    erp_names = _erp_code_names()
    if not erp_names:
        return False
    return s.upper() in erp_names


def unit_status(v, amap=None, codes=None, erp_names=None, name_codes=None):
    """一个单位值 → {code, name, state, label, erp_code, erp_name, color}。

    「多个状态：ERP对应 / ERP未对应」的唯一判定口（2026-11-07 用户口径）：
      · 值先归一成编号 code（中文名 → unit_alias.unit）；
      · 名称 name = 编号反查别名，取不到就用原值；
      · 对应成功（任一命中）→ state='erp对应'：
          ① 编号本身就是 ERP 代号（大小写不敏感，如 t→T、S052→S052）；
          ② 编号反查出的名称在 ERP 单位字典里（piece→个→PCS）；
          ③ 原值本身就是 ERP 代号；
      · 都命不中 → state='erp未对应'（本地内置键/复合写法），界面标橙提示人工核对。
    纯函数：字典可注入便于单测。
    """
    raw = _s(v)
    if not raw or raw == "—":
        return {"code": "", "name": "", "state": "未填", "label": "未填",
                "erp_code": "", "erp_name": "", "color": "#94a3b8"}
    amap = alias_map() if amap is None else amap
    codes = _code_set() if codes is None else codes
    erp_names = _erp_code_names() if erp_names is None else erp_names
    name_codes = _erp_name_codes() if name_codes is None else name_codes
    # 反查表按注入的 amap 现算，不碰模块级缓存（保证单测可注入、纯函数）
    cmap = {}
    for a in sorted(amap):
        if amap[a] and amap[a] not in cmap:
            cmap[amap[a]] = a
    code = to_code(raw, amap=amap, codes=codes, erp_names=erp_names) or raw
    name = cmap.get(code) or raw
    # 原值优先（同编号多别名时别让排序靠前的别名抢走 ERP 代号：
    #   例 值「根」与 piece 同组的「支」都能对应 ERP，必须是 根→S015 而非 支→S048）
    cands = [raw, name] + [a for a in sorted(amap) if amap.get(a) == code]
    hit_code, hit_name, by = "", "", ""
    if code.upper() in erp_names:
        hit_code, hit_name, by = code.upper(), erp_names[code.upper()], "code"
    elif raw.upper() in erp_names:
        hit_code, hit_name, by = raw.upper(), erp_names[raw.upper()], "raw"
    else:
        for cand in cands:
            if cand and cand in name_codes:
                hit_code, hit_name, by = name_codes[cand], cand, "name"
                break
    if hit_code:
        # 显示名优先用 ERP 名称（㎡→平方米，比按别名排序反查出来的「平方」更准）
        disp = hit_name or name
        return {"code": code, "name": disp, "state": "erp对应",
                "label": "ERP对应", "erp_code": hit_code,
                "erp_name": hit_name, "by": by, "color": "#059669"}
    return {"code": code, "name": name, "state": "erp未对应",
            "label": "ERP未对应", "erp_code": "", "erp_name": "",
            "by": "", "color": "#d97706"}


def unit_options():
    """前端单位下拉/状态用的一份完整字典（编号为主键）。

    返回 [{code, name, note, state, label, erp_code, erp_name, color}]：
    code  = 库里该存的值；name = 界面该显示的值；state = ERP对应 / ERP未对应。
    """
    out, seen = [], set()
    amap, codes = alias_map(), _code_set()
    erp_names, name_codes = erp_index()
    cmap = code_alias_map()
    for alias in sorted(amap):
        code = amap[alias]
        if not code or code in seen:
            continue
        seen.add(code)
        st = unit_status(code, amap=amap, codes=codes,
                         erp_names=erp_names, name_codes=name_codes)
        out.append({"code": code, "name": cmap.get(code) or st["name"], "alias": alias,
                    "state": st["state"], "label": st["label"],
                    "erp_code": st["erp_code"], "erp_name": st["erp_name"],
                    "color": st["color"]})
    return out


_UNIT_COLS = ("usage_unit", "purchase_unit", "price_unit")
# BOM 行还多一个「基本单位」字段；落库口径与 material_master 一致：库里只存编号，
# 中文名称 / ERP 代号只在前端显示或作为输入写法，不允许把「件/个」写回库。
BOM_UNIT_FIELDS = ("unit",) + _UNIT_COLS


def normalize_unit_fields(obj, fields=BOM_UNIT_FIELDS):
    """把一个行对象里的单位字段就地归一成编号；识别不了的保留原值。

    返回 {field: {"from": 原值, "to": 编号}}，供落库审计用。
    这是 BOM 保存 / material-create / 基础数据写库共用的唯一单位归一入口，
    禁止各处再复制一套「中文→编号」判断。
    """
    if not isinstance(obj, dict):
        return {}
    amap, codes, erp_names = alias_map(), _code_set(), _erp_code_names()
    changed = {}
    for field in fields:
        raw = _s(obj.get(field))
        if not raw:
            continue
        code = to_code(raw, amap=amap, codes=codes, erp_names=erp_names)
        if code and code != raw:
            obj[field] = code
            changed[field] = {"from": raw, "to": code}
    return changed


# 图纸/ERP 里常见的符号与俗写：unit_alias 没有、但语义明确、可安全归一。
# ★ 只做「写法 → 编号」的补充，不往 unit_alias 主数据插行（主数据由 ERP 同步维护）。
#   复合写法（元/个、元/副、元/m³）语义是「单价口径」不是单位，绝不猜。
_SYMBOL_ALIAS = {
    "㎡": "m2", "m²": "m2", "m^2": "m2", "M2": "m2",
    "m³": "m3", "m3": "m3", "M3": "m3",
    "㎏": "kg", "KG": "kg", "㎜": "mm", "MM": "mm",
    "㎝": "cm", "CM": "cm",
}


def convert_material_units(dry_run=False, table="material_master"):
    """把存量行的中文/混杂单位写法全部替换为编号（幂等：已是编号的行不动）。

    用户口径「把 erp 同步下来的单位全部都替换」。识别不了的值（—、元/m³、
    元/副 这类复合写法）保持原样并计入 unmatched，让界面标「ERP未对应」提示人工处理。
    返回 {ok, scanned, replaced, unchanged, unmatched:[{key,col,value}], message}。
    """
    from sqlalchemy import text as _t
    amap, codes, erp_names = alias_map(), _code_set(), _erp_code_names()
    if not amap:
        return {"ok": False, "scanned": 0, "replaced": 0, "unchanged": 0,
                "unmatched": [],
                "message": "unit_alias 别名表为空（先点「同步单位字典」/「同步 ERP 单位库」）"}
    replaced = unchanged = scanned = 0
    unmatched, updates = [], []
    try:
        with _engine().begin() as c:
            cols = ", ".join(("match_key",) + _UNIT_COLS)
            rows = c.execute(_t("SELECT %s FROM %s" % (cols, table))).fetchall()
            for r in rows:
                scanned += 1
                mk = _s(r[0])
                for i, col in enumerate(_UNIT_COLS, start=1):
                    v = _s(r[i])
                    if not v or v == "—":
                        continue
                    code = to_code(v, amap=amap, codes=codes, erp_names=erp_names)
                    if code is None:
                        unmatched.append({"key": mk, "col": col, "value": v})
                        continue
                    if code == v:
                        unchanged += 1
                        continue
                    updates.append({"key": mk, "col": col, "old": v, "new": code})
                    replaced += 1
            if updates and not dry_run:
                for u in updates:
                    c.execute(_t(
                        "UPDATE %s SET %s=:u WHERE match_key=:k" % (table, u["col"])),
                        {"u": u["new"], "k": u["key"]})
    except Exception as e:                                       # noqa: BLE001
        return {"ok": False, "scanned": scanned, "replaced": replaced,
                "unchanged": unchanged, "unmatched": unmatched,
                "message": "写库失败：%s: %s" % (type(e).__name__, str(e)[:200])}
    msg = ("预览：扫 %d 行，替换 %d 处 / 已是编号 %d 处 / 未识别 %d 处"
           if dry_run else
           "扫 %d 行：替换 %d 处 / 已是编号 %d 处 / 未识别 %d 处") % (
        scanned, replaced, unchanged, len(unmatched))
    return {"ok": True, "scanned": scanned, "replaced": replaced,
            "unchanged": unchanged, "unmatched": unmatched[:100],
            "unmatched_count": len(unmatched), "dry_run": bool(dry_run),
            "message": msg}
