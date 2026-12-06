# -*- coding: utf-8 -*-
"""biz_erp_dict —— ERP 字典本地副本（单位等）迁到 SQL Server（2026-11-06）。

背景
----
原来单位字典存在 `data/erp_dict.db`（SQLite 单文件），有 4 个调用点各自
`sqlite3.connect()` 读它：

    ① frontend/biz_erp_catalog.SoonforCatalog.sync_units_to_db  —— 写入
    ② frontend/biz_assembly_diagram._load_erp_unit_map           —— 读 {名称: 代号}
    ③ backend/bom_master_data 的单位覆盖层                        —— 读 {代号: 名称}
    ④ backend/web_api 的 /api/erp/sync_units 与 /api/erp/unit_dict —— 写 / 读

同一个字典被四处按各自的口径读，SQLite 又不在主库备份/权限体系里 ——
一旦 .db 文件丢了或版本不一致，单位换算就会静默失配（材料费记 0）。
用户 2026-11-06 口径：**全部改用 SQL Server 存储，不再有 .db 文件**。

本模块是这张表的**唯一读写入口**，四个调用点都改调这里。

表结构（SQL Server）
--------------------
    erp_dict_unit
        funitcode   NVARCHAR(32)  NOT NULL   -- ERP 单位代号（S99 / PCS …）
        funitname   NVARCHAR(64)  NOT NULL   -- ERP 单位名称（个 / 把 …）
        synced_at   DATETIME      NOT NULL   -- 同步时间（原 SQLite 存 unix 秒，这里存 DATETIME）
        CONSTRAINT PK_erp_dict_unit PRIMARY KEY (funitcode)

    ★ synced_at 类型从 INTEGER(unix) 改成 DATETIME：SQL Server 里存时间戳本来
      就该用 DATETIME，前端要显示时再格式化。读出来的对外形态统一成
      "YYYY-MM-DD HH:MM:SS" 字符串，避免调用方各自处理 datetime。

    颜色字典（2026-11-25，用户口径「加个颜色表」）
    ------------------------------------------------
        erp_dict_color
            fclrcode  NVARCHAR(64)  NOT NULL   -- ERP 颜色代号（COP011_FrmClr）
            fclrname  NVARCHAR(128) NOT NULL   -- ERP 颜色名称（COPM_ClrMst）
            synced_at DATETIME      NOT NULL
        与单位同构：只 upsert 不删本地行；物料/产品/部件把这两个字段一起落库。
"""

import datetime as dt
import os as _os
import sys as _sys

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT, _os.path.join(_ROOT, "business_logic"), _os.path.join(_ROOT, "common")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

from sqlalchemy import text

TABLE = "erp_dict_unit"

# ★ 2026-11-25 用户口径「通用接口加个 COP011_FrmClr / COPM_ClrMst，同步
#   fClrCode 颜色代号 / fClrName 颜色，加个颜色表」：
#   颜色字典与单位字典同构（代号 PK + 名称），单独一张表，读写入口仍只在本模块。
COLOR_TABLE = "erp_dict_color"

TABLE_SQL = """
CREATE TABLE erp_dict_unit (
    funitcode  NVARCHAR(32) NOT NULL,
    funitname  NVARCHAR(64) NOT NULL,
    synced_at  DATETIME     NOT NULL,
    CONSTRAINT PK_erp_dict_unit PRIMARY KEY (funitcode)
)"""

COLOR_TABLE_SQL = """
CREATE TABLE erp_dict_color (
    fclrcode  NVARCHAR(64)  NOT NULL,
    fclrname  NVARCHAR(128) NOT NULL,
    synced_at DATETIME      NOT NULL,
    CONSTRAINT PK_erp_dict_color PRIMARY KEY (fclrcode)
)"""

_ENGINES = {}
# 单位 / 颜色各自一张表：ready 集合按表分开（错用同一个会在建第二张表时被幂等短路）
_READY = set()
_COLOR_READY = set()

# ★ 2026-11-13 性能：基础数据页每次进来都拉一次 /api/erp/unit_dict（84 行），
#   实测 838ms —— 钱都花在 ensure_table 的建表检查 + 独立连接上，与行数无关。
#   单位字典只在同步时变 → 进程内缓存 60s，upsert_units 写完立即失效。
_UNITS_CACHE = {"data": None, "ts": 0.0}
_UNITS_TTL = 60.0

# 颜色字典同口径缓存（体量更小，同样只在同步时变）
_COLORS_CACHE = {"data": None, "ts": 0.0}
_COLORS_TTL = 60.0


def reset_colors_cache():
    """颜色字典变了（同步写入）→ 立即失效。"""
    _COLORS_CACHE["data"] = None
    _COLORS_CACHE["ts"] = 0.0


def reset_units_cache():
    """单位字典变了（同步 / 迁移写入）→ 立即失效。"""
    _UNITS_CACHE["data"] = None
    _UNITS_CACHE["ts"] = 0.0


def _s(v):
    if v is None:
        return ""
    return str(v).strip()


def _engine():
    from common import master_crud as _mc
    return _mc.engine(url=_mc.local_url(), cache=_ENGINES)


def ensure_table():
    """幂等建表（失败抛异常，由调用方翻译成 500）。"""
    from common import master_crud as _mc
    return _mc.ensure_table(TABLE, TABLE_SQL, engine_factory=_engine,
                            ready=_READY, label="ERP字典")


def ensure_colors_table():
    """幂等建 erp_dict_color（失败抛异常，由调用方翻译成 500）。"""
    from common import master_crud as _mc
    return _mc.ensure_table(COLOR_TABLE, COLOR_TABLE_SQL, engine_factory=_engine,
                            ready=_COLOR_READY, label="ERP颜色字典")


def _fmt(v):
    """把 DATETIME / date / 字符串统一成 'YYYY-MM-DD HH:MM:SS'。"""
    if isinstance(v, dt.datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, dt.date):
        return v.strftime("%Y-%m-%d 00:00:00")
    return _s(v)


# ---------------------------------------------------------------- 写
# ---------------------------------------------------------------- 写（单位 / 颜色共用）
def _norm_pairs(rows, code_aliases, name_aliases, code_len, name_len):
    """ERP 行 → [(代号, 名称)]；没代号的行无法做主键，静默跳过。"""
    norm = []
    for r in rows or []:
        d = {str(k).strip().lower(): v for k, v in dict(r or {}).items()}
        code = ""
        for k in code_aliases:
            code = _s(d.get(k))
            if code:
                break
        name = ""
        for k in name_aliases:
            name = _s(d.get(k))
            if name:
                break
        code = code[:code_len]
        if not code:
            continue
        norm.append((code, name[:name_len] or code))
    return norm


def _write_pairs(table, code_col, name_col, norm, dry_run):
    """[(代号, 名称)] → upsert 到 table。只增/改，不删本地行。"""
    added = updated = unchanged = 0
    errors = []
    if dry_run:
        existing = _all_pairs(table, code_col, name_col)
        for code, name in norm:
            if code not in existing:
                added += 1
            elif existing[code] != name:
                updated += 1
            else:
                unchanged += 1
        return {"ok": True, "count": len(norm), "added": added, "updated": updated,
                "unchanged": unchanged, "errors": errors}

    now = dt.datetime.now()
    try:
        with _engine().begin() as c:
            existing = {}
            for r in c.execute(text(
                    "SELECT %s, %s FROM %s" % (code_col, name_col, table))).fetchall():
                existing[_s(r[0])] = _s(r[1])
            for code, name in norm:
                if code not in existing:
                    try:
                        c.execute(text(
                            "INSERT INTO %s (%s, %s, synced_at) VALUES (:c, :n, :t)"
                            % (table, code_col, name_col)),
                            {"c": code, "n": name, "t": now})
                        added += 1
                        existing[code] = name
                    except Exception as e:                       # noqa: BLE001
                        # 并发下可能被别人插了 → 退化成 update，不当作失败
                        errors.append({"item": code, "message": "%s: %s"
                                       % (type(e).__name__, str(e)[:120])})
                        c.execute(text(
                            "UPDATE %s SET %s=:n, synced_at=:t WHERE %s=:c"
                            % (table, name_col, code_col)), {"c": code, "n": name, "t": now})
                        updated += 1
                        existing[code] = name
                elif existing[code] != name:
                    c.execute(text(
                        "UPDATE %s SET %s=:n, synced_at=:t WHERE %s=:c"
                        % (table, name_col, code_col)), {"c": code, "n": name, "t": now})
                    updated += 1
                    existing[code] = name
                else:
                    unchanged += 1
    except Exception as e:                                       # noqa: BLE001
        return {"ok": False, "count": len(norm), "added": added, "updated": updated,
                "unchanged": unchanged, "errors": errors,
                "message": "写库失败：%s: %s" % (type(e).__name__, str(e)[:200])}
    return {"ok": True, "count": len(norm), "added": added, "updated": updated,
            "unchanged": unchanged, "errors": errors}


def upsert_units(rows, dry_run=False):
    """ERP 单位行 → upsert 到 erp_dict_unit。

    rows：ERP 原始行列表，键已小写（funitcode / funitname）；
          也接受 {'code':..,'name':..} 形态，方便非 ERP 调用方直接传。
    返回 {ok, count, added, updated, unchanged, errors, message}。
    """
    ensure_table()
    norm = _norm_pairs(rows, ("funitcode", "code"), ("funitname", "name"), 32, 64)
    if not norm:
        return {"ok": False, "count": 0, "added": 0, "updated": 0,
                "unchanged": 0, "errors": [],
                "message": "ERP 返回空列表（没有可用的 funitcode/funitname）"}
    res = _write_pairs(TABLE, "funitcode", "funitname", norm, dry_run)
    if res.get("ok"):
        reset_units_cache()            # 写进去了 → 前端下拉的缓存立即失效
    res["label"] = "单位"
    res["message"] = ("预览：%d 条（新增 %d / 更新 %d / 不变 %d）"
                      % (res["count"], res["added"], res["updated"], res["unchanged"])
                      if dry_run and res.get("ok") else res.get("message")
                      or "同步 %d 条（新增 %d / 更新 %d / 不变 %d）"
                      % (res["count"], res["added"], res["updated"], res["unchanged"]))
    return res


def upsert_colors(rows, dry_run=False):
    """ERP 颜色行（fClrCode / fClrName）→ upsert 到 erp_dict_color。

    返回结构与 upsert_units 相同，便于 ERP 配置面板 / 同步弹窗统一渲染。
    """
    ensure_colors_table()
    norm = _norm_pairs(rows, ("fclrcode", "clr_code", "code"),
                       ("fclrname", "clr_name", "name"), 64, 128)
    if not norm:
        return {"ok": False, "count": 0, "added": 0, "updated": 0,
                "unchanged": 0, "errors": [],
                "message": "ERP 返回空列表（没有可用的 fClrCode/fClrName）"}
    res = _write_pairs(COLOR_TABLE, "fclrcode", "fclrname", norm, dry_run)
    if res.get("ok"):
        reset_colors_cache()
    res["label"] = "颜色"
    res["message"] = ("预览：%d 条（新增 %d / 更新 %d / 不变 %d）"
                      % (res["count"], res["added"], res["updated"], res["unchanged"])
                      if dry_run and res.get("ok") else res.get("message")
                      or "同步 %d 条（新增 %d / 更新 %d / 不变 %d）"
                      % (res["count"], res["added"], res["updated"], res["unchanged"]))
    return res


def sync_colors(dry_run=False):
    """打 ERP 颜色接口（erp_api_color，默认 COP011_FrmClr / COPM_ClrMst）→ 落本地表。

    地址/账号继承 erp_api；base_url 为空直接返回可执行的排查提示，不空打接口。
    """
    from common import master_crud as _mc
    ensure_colors_table()
    api = _mc.api_cfg("color", extra_inherit=("username",))
    if not _s(api.get("base_url")):
        return {"ok": False, "mode": "none", "count": 0,
                "message": "未配置 ERP 接口地址（base_url 为空），无法同步颜色库",
                "hint": "请检查 config_app.json 的 erp_api.base_url（颜色库默认继承它）"
                        "或 erp_api_color.base_url，以及本机能否访问该数夫服务"}
    try:
        rows, _api = _mc.fetch_from_api(api)
    except Exception as e:                                       # noqa: BLE001
        return {"ok": False, "mode": "erp_api", "count": 0,
                "message": "读取 ERP 颜色库失败：%s"
                           % (_s(e)[:300] or "未知异常（ERP 接口未返回原因）"),
                "hint": "请确认表单 %s / 接口 %s 是否有权限取数"
                        % (_s(api.get("form_code")), _s(api.get("inter_code"))),
                "errors": [{"row": 0, "item": "", "message": _s(e)[:300]}]}
    res = upsert_colors(rows, dry_run=dry_run)
    res.update({"mode": "erp_api",
                "source": "ERP 接口 %s（%s / %s）" % (
                    _s(api.get("base_url")), _s(api.get("form_code")), _s(api.get("inter_code"))),
                "api": {"base_url": _s(api.get("base_url")),
                        "form_code": _s(api.get("form_code")),
                        "inter_code": _s(api.get("inter_code")),
                        "return_fields": _s(api.get("return_fields"))},
                "dry_run": bool(dry_run)})
    if not rows:
        res["message"] = "拉取数据 0 条（源未返回任何颜色）"
    return res


# ---------------------------------------------------------------- 读
def _all_pairs(table=TABLE, code_col="funitcode", name_col="funitname"):
    """{代号: 名称}（全量）。表不存在/查询失败 → 空 dict。"""
    try:
        if table == TABLE:
            ensure_table()
        else:
            ensure_colors_table()
        with _engine().connect() as c:
            return {_s(r[0]): _s(r[1]) for r in c.execute(
                text("SELECT %s, %s FROM %s" % (code_col, name_col, table))).fetchall()}
    except Exception:                                            # noqa: BLE001
        return {}


def color_code_to_name():
    """{fClrcode: fClrname} —— 物料/产品/部件落库后按代号显示中文色名用。"""
    return _all_pairs(COLOR_TABLE, "fclrcode", "fclrname")


def color_name_to_code():
    """{fClrname: fClrcode}（重名时后者覆盖前者，与单位同口径）。"""
    out = {}
    for code, name in color_code_to_name().items():
        if name:
            out[name] = code
    return out


def unit_code_to_name():
    """{代号: 名称} —— 原 bom_master_data 里 sqlite 那段的口径。"""
    return _all_pairs()


def unit_name_to_code():
    """{名称: 代号} —— 原 biz_assembly_diagram._load_erp_unit_map 的口径。

    ★ 名称重复时取第一个（与原实现 {name: code for code, name in rows} 一致：
      后出现的会覆盖前面的，所以这里也按查询结果顺序覆盖，保持行为不变）。
    """
    out = {}
    for code, name in _all_pairs().items():
        if name:
            out[name] = code
    return out


def list_units():
    """全量行（前端下拉用），synced_at 已格式化成字符串。

    ★ 2026-11-13 性能：进程内缓存 60s（实测单次 838ms）。单位字典只在 ERP 同步时变，
      upsert_units / migrate_from_sqlite 写完会调 reset_units_cache()。
    """
    import time as _t
    if (_UNITS_CACHE["data"] is not None
            and (_t.time() - _UNITS_CACHE["ts"]) < _UNITS_TTL):
        return _UNITS_CACHE["data"]
    try:
        ensure_table()
        with _engine().connect() as c:
            rows = c.execute(text(
                "SELECT funitcode, funitname, synced_at FROM %s "
                "ORDER BY funitcode" % TABLE)).fetchall()
        out = {"ok": True,
               "rows": [{"code": _s(r[0]), "name": _s(r[1]), "synced_at": _fmt(r[2])}
                        for r in rows],
               "count": len(rows)}
    except Exception as e:                                       # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:200]),
                "rows": []}
    _UNITS_CACHE["data"] = out
    _UNITS_CACHE["ts"] = _t.time()
    return out


def count():
    try:
        ensure_table()
        with _engine().connect() as c:
            return int(c.execute(text("SELECT COUNT(*) FROM %s" % TABLE)).scalar() or 0)
    except Exception:                                            # noqa: BLE001
        return 0


def list_colors(q="", limit=2000):
    """颜色字典（前端下拉 / 物料库列选色用），synced_at 已格式化。

    返回 {"ok", "rows":[{code, name, synced_at}], "count"}；本地表还没同步时
    rows 为空但不报错（调用方决定是否回源 ERP）。
    """
    import time as _t
    q = _s(q).lower()
    cached = _COLORS_CACHE["data"]
    if not q and (cached is not None
                  and (_t.time() - _COLORS_CACHE["ts"]) < _COLORS_TTL):
        # ★ 2026-11-25 修：缓存曾按首个调用方的 limit（2000）截断，后续
        #   /api/dict/colors 要全量时也拿到 2000 条，新增颜色继续丢失。
        #   缓存永远存全量，limit 只作用在本次返回的切片上。
        rows = list(cached.get("rows") or [])
        try:
            rows = rows[:max(1, int(limit or 2000))]
        except (TypeError, ValueError):
            rows = rows[:2000]
        return {"ok": True, "rows": rows, "count": len(rows)}
    try:
        ensure_colors_table()
        with _engine().connect() as c:
            rows = c.execute(text(
                "SELECT fclrcode, fclrname, synced_at FROM %s "
                "ORDER BY fclrcode" % COLOR_TABLE)).fetchall()
        items = [{"code": _s(r[0]), "name": _s(r[1]), "synced_at": _fmt(r[2])}
                 for r in rows]
        if q:
            items = [i for i in items
                     if q in i["code"].lower() or q in i["name"].lower()]
        else:
            # 先留全量给缓存，不能先截断再缓存
            _COLORS_CACHE["data"] = {"ok": True, "rows": items, "count": len(items)}
            _COLORS_CACHE["ts"] = _t.time()
            try:
                items = items[:max(1, int(limit or 2000))]
            except (TypeError, ValueError):
                items = items[:2000]
        out = {"ok": True, "rows": items, "count": len(items)}
    except Exception as e:                                       # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:200]),
                "rows": [], "count": 0}
    return out


def count_colors():
    try:
        ensure_colors_table()
        with _engine().connect() as c:
            return int(c.execute(text("SELECT COUNT(*) FROM %s" % COLOR_TABLE)
                                 ).scalar() or 0)
    except Exception:                                            # noqa: BLE001
        return 0


# ---------------------------------------------------------------- 迁移
def migrate_from_sqlite(db_path=None):
    """把老 data/erp_dict.db 里的单位一次性搬进 SQL Server（幂等）。

    搬完**不删** .db 文件：它是历史原件，留着便于对账；程序已不再读它。
    返回 {ok, found, migrated, message}。
    """
    import sqlite3
    db_path = db_path or _os.path.join(_ROOT, "data", "erp_dict.db")
    if not _os.path.isfile(db_path):
        return {"ok": True, "found": 0, "migrated": 0,
                "message": "没有 %s（无需迁移）" % _os.path.basename(db_path)}
    rows = []
    try:
        conn = sqlite3.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT funitcode, funitname FROM erp_dict_unit").fetchall()
        except sqlite3.Error:
            rows = []
        finally:
            conn.close()
    except Exception as e:                                       # noqa: BLE001
        return {"ok": False, "found": 0, "migrated": 0,
                "message": "读 sqlite 失败：%s: %s" % (type(e).__name__, str(e)[:160])}

    if not rows:
        return {"ok": True, "found": 0, "migrated": 0,
                "message": "sqlite 里没有 erp_dict_unit 数据"}

    res = upsert_units([{"funitcode": r[0], "funitname": r[1]} for r in rows])
    return {"ok": bool(res.get("ok")), "found": len(rows),
            "migrated": res.get("added", 0) + res.get("updated", 0),
            "message": "从 sqlite 迁入 %d 条（新增 %s / 更新 %s）"
                       % (len(rows), res.get("added"), res.get("updated"))}
