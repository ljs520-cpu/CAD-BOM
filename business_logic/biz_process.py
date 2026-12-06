# -*- coding: utf-8 -*-
"""biz_process —— 应用工序（工艺路线）表 / ERP 工序主数据同步（2026-10-23）。

口径（与 business_logic/biz_user、business_logic/biz_material 对称）
---------------------------------------------------------------
    app_process.process_code = 工序代号（主键，ERP fprccode / 工序编号）
    app_process.process_name = 工序名称（ERP fprcname）

    · 工序数据优先从 ERP「表单接口」拉取（config_app.json 的 erp_api_process，
      数夫 sfapi BaseFormInter/GetData，form=Formcommon / inter=PRCMST），只读；
    · erp_api_process.base_url 为空时，回落到 erp.routing_master_sql 指定的 SQL 查询
      （默认从 routing_detail 取工序清单，向后兼容）；
    · 同步只 upsert：ERP 有、本地没有 → 新增；两边都有 → 更新；本地多出来的不删除；
    · 与 BOM 算价的 routing_master / routing_detail 区分：routing_master 是产品/部件级
      路由（主辅表，承载工序明细与计价）；本表是「工序库」全量副本，供检索与绑定。

字段映射（ERP → 本表）
----------------------
    fPrcCode  → process_code  (PK, 工序代号/ERP 编号)
    fPrcName  → process_name  (工序名称)
    fStdHUp   → price         (工序标准工价(小时) / 工序单价)
    routing_code → 'product:*'  (工艺路线编号默认通配，类比 unit_conversion.material_key='*')
    currency  → 'RMB'         (币种默认 RMB)
    price_unit → 取材料的计价单位（本接口不返回，列预留 NULL；按物料绑定/算价时解析）

    ★ 实测：数夫返回字段全小写（fprccode / fstdhup / fprcname）；
      与用户/物料接口一致，键统一小写去空白后匹配别名表。

移转方式 / 仓库代号（2026-11-06 用户口径新加）
--------------------------------------------
    fMoveType → move_type  (1=流程移转, 2=入库)
    fStkCode  → stk_code   (仓库代号)

    ★★ 关键实测：这两个字段**不在 PRCMST 上**。PRCMST 无论怎么传
       fReturnFields 都只回 fprccode / fprcname / fstdhup 三列
       （实测 fMoveType / fmovetype / fPrcMoveType / fStkCode / fStoreCode
        等十余种写法全部被静默忽略，返回列数不变）。
       真正的来源是 BOM009_FrmMRouting（制程），它能稳定返回
       fmovetype / fstkcode，且按 fPrcCode 与工序一一对应
       （实测 70 行里 56 行有工序代号，工序代号无重复、移转方式无冲突）。

    所以同步分两段：
      ① PRCMST  → 工序主数据（代号/名称/工价），照旧；
      ② BOM009  → 按 fPrcCode 把 move_type / stk_code 回填到 ①的行上。
    BOM009 取不到时**不阻断**：主数据照常落库，两列留空并给 warning ——
    宁可字段空着，也不能因为附属字段把工序库整体同步搞失败。
"""

import datetime as dt

import os as _os
import sys as _sys

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT, _os.path.join(_ROOT, "business_logic"), _os.path.join(_ROOT, "common")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

from sqlalchemy import text

from common.num_parse import to_float

PROCESS_TABLE_SQL = """
CREATE TABLE app_process (
    process_code  NVARCHAR(64)  NOT NULL,
    process_name  NVARCHAR(256) NOT NULL,
    routing_code  NVARCHAR(64)  NULL DEFAULT 'product:*',
    price         FLOAT              NULL,
    currency      NVARCHAR(8)       NULL DEFAULT 'RMB',
    price_unit    NVARCHAR(32)       NULL,
    move_type     INT                NULL,
    stk_code      NVARCHAR(32)       NULL,
    source        NVARCHAR(32)       NULL,
    synced_at     DATETIME           NULL,
    updated_at    DATETIME           NULL,
    CONSTRAINT PK_app_process PRIMARY KEY (process_code)
)"""

# ERP 字段 → 本表列 的别名（键统一小写去空白后匹配，兼容大小写/中英文）
_PROC_ALIASES = {
    "process_code": ("fprccode", "fprc_code", "process_code", "prc_code",
                     "工序代号", "工序编码", "代号", "erp编号", "编号"),
    "process_name": ("fprcname", "fprc_name", "process_name", "prc_name",
                     "工序名称", "工序名", "名称"),
    "price":        ("fstdhup", "fstd_h_up", "std_h_up", "stdhup",
                     "工序标准工价", "工序单价", "工价", "标准工价", "单价"),
    # 工艺路线编号：接口一般不返回，缺省取 'product:*'（通配，对所有产品生效）
    "routing_code": ("routing_code", "froutecode", "工艺路线编号", "工艺路线"),
    # 计价单位：取材料的计价单位（本接口不返回，列预留；按物料绑定/算价时解析）
    "price_unit":   ("price_unit", "fbusinessunitname", "计价单位"),
    # 移转方式：1-流程移转, 2-入库（2026-11-06 用户口径新加）
    "move_type":    ("fmovetype", "fmove_type", "movetype", "fMoveType", "移转方式"),
    # 仓库代号（2026-11-06 用户口径新加）
    "stk_code":     ("fstkcode", "fstk_code", "stkcode", "fStkCode", "仓库代号", "仓库"),
}

# 同步后要逐字段比对是否变化的列（决定 UPDATE 还是跳过）
_COMPARE_FIELDS = ("process_name", "routing_code", "price", "price_unit",
                   "move_type", "stk_code")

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


def _num(v):
    """转数值（FLOAT 列用）。空/非数 → None。

    ★ 2026-11-11 收口到 common/num_parse.to_float（语义逐字一致）。
    """
    return to_float(v)


def _int(v):
    """转整数（INT 列用，如 move_type）。空/非数 → None。"""
    if v is None or _s(v) == "":
        return None
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _pick(d, keys):
    """按别名顺序取第一个有值的字段（d 的键已小写去空白）。"""
    for k in keys:
        if k in d and d[k] is not None and _s(d[k]) != "":
            return d[k]
    return None


def _norm_process(d):
    """ERP 单行 → (本地行, 警告列表)。纯函数，不碰数据库。"""
    raw = {str(k).strip().lower(): v for k, v in (d or {}).items()}
    code = _fit(_pick(raw, _PROC_ALIASES["process_code"]), 64)
    if not code:
        raise ValueError("缺 process_code（工序代号/ERP 编号）")
    name = _fit(_pick(raw, _PROC_ALIASES["process_name"]), 256)
    warns = []
    if not name:
        name = code
        warns.append("工序名称为空，暂用工序代号代替")
    routing_code = _fit(_pick(raw, _PROC_ALIASES["routing_code"]), 64) or "product:*"
    row = {
        "process_code": code,
        "process_name": name,
        "routing_code": routing_code,
        "price": _num(_pick(raw, _PROC_ALIASES["price"])),
        "currency": "RMB",
        "price_unit": _fit(_pick(raw, _PROC_ALIASES["price_unit"]), 32),
        "move_type": _int(_pick(raw, _PROC_ALIASES["move_type"])),
        "stk_code": _fit(_pick(raw, _PROC_ALIASES["stk_code"]), 32),
    }
    return row, warns


def _row_dict(r):
    d = dict(r or {})
    for k in ("synced_at", "updated_at"):
        v = d.get(k)
        if isinstance(v, (dt.datetime, dt.date)):
            d[k] = v.strftime("%Y-%m-%d %H:%M:%S")
    d["process_code"] = _s(d.get("process_code"))
    d["process_name"] = _s(d.get("process_name"))
    d["routing_code"] = _s(d.get("routing_code")) or "product:*"
    d["price"] = d.get("price")
    d["currency"] = _s(d.get("currency")) or "RMB"
    d["price_unit"] = _s(d.get("price_unit"))
    d["move_type"] = d.get("move_type")
    d["stk_code"] = _s(d.get("stk_code"))
    d["source"] = _s(d.get("source"))
    return d


# ---------------------------------------------------------------- 连接 / 配置
def _local_url():
    """本地库连接串（★ 2026-10-30 收拢：common.master_crud.local_url）。"""
    from common import master_crud as _mc
    return _mc.local_url()


def _erp_cfg():
    """ERP 连接配置（★ 2026-10-30 收拢：common.master_crud.erp_cfg）。"""
    from common import master_crud as _mc
    return _mc.erp_cfg()


def _api_cfg():
    """sfapi 工序接口配置（erp_api_process + 继承 erp_api）。
    ★ 2026-10-30 收拢：common.master_crud.api_cfg("process")。"""
    from common import master_crud as _mc
    return _mc.api_cfg("process")


def _process_sql(cfg=None):
    """ERP 工序查询（SQL 回落）：配置覆盖 > 默认从 routing_detail 取工序清单。"""
    cfg = _erp_cfg() if cfg is None else (cfg or {})
    return _s(cfg.get("routing_master_sql")) or (
        "SELECT DISTINCT d.proc_name AS process_code, d.proc_name AS process_name, "
        "'product:*' AS routing_code, d.unit_price AS price, "
        "d.price_unit AS price_unit, ISNULL(d.currency,'RMB') AS currency "
        "FROM routing_detail d")


def _fetch_from_api(cfg):
    """从数夫 sfapi 取工序（★ 2026-10-30 收拢：common.master_crud.fetch_from_api）。"""
    from common import master_crud as _mc
    return _mc.fetch_from_api(cfg)


# ---------------------------------------------------------------- 移转方式 / 仓库代号
# ★★ 2026-11-06：PRCMST 不返回 fMoveType/fStkCode（实测十余种字段名写法全被忽略），
#    真正的来源是 BOM009_FrmMRouting。这里单独取一次，按工序代号回填。
_MOVE_TYPE_LABEL = {1: "流程移转", 2: "入库"}


def _fetch_move_fields():
    """从 BOM009_FrmMRouting 取 {工序代号: (move_type, stk_code)}。

    返回 (mapping, meta)。**任何异常都吞掉并降级成空 mapping** ——
    这是附属字段，拿不到不能拖垮主数据同步（调用方只记 warning）。

    meta 形如 {"ok": bool, "rows": n, "mapped": n, "message": str}，供界面提示用。
    """
    from common import sfapi_client as _sf
    from common import master_crud as _mc
    meta = {"ok": False, "rows": 0, "mapped": 0, "message": ""}
    try:
        cfg = _mc.api_cfg("routing")          # erp_api_routing：BOM009_FrmMRouting / Query
        # 只取需要的 5 列。★ 顺序无关，ERP 按列名回；但都写全便于日后扩列。
        res = _sf.get_form_inter_data(
            form_code=_s(cfg.get("form_code")) or "BOM009_FrmMRouting",
            inter_code=_s(cfg.get("inter_code")) or "Query",
            return_fields="fPrcCode,fPrcName,fMRCode,fMRName,fMoveType,fStkCode",
            oth_where=_s(cfg.get("oth_where")) or "1=1",
            order=_s(cfg.get("order")),
            if_open_custom_fld=cfg.get("if_open_custom_fld"),
            f_user_code=_s(cfg.get("f_user_code")) or "Administrator",
            f_user_name=_s(cfg.get("f_user_name")) or "System Manager")
    except Exception as e:                                       # noqa: BLE001
        meta["message"] = "取移转方式/仓库代号失败：%s: %s" % (type(e).__name__, str(e)[:200])
        return {}, meta

    if not res.get("ok"):
        meta["message"] = ("取移转方式/仓库代号失败：%s"
                           % str(res.get("message") or "")[:200])
        return {}, meta

    rows = res.get("rows") or []
    meta["rows"] = len(rows)
    out, conflict = {}, 0
    for r in rows:
        raw = {str(k).strip().lower(): v for k, v in dict(r or {}).items()}
        code = _fit(_pick(raw, _PROC_ALIASES["process_code"]), 64)
        if not code:
            continue                      # 制程定义行（只有 fMRCode 没有 fPrcCode）
        mt = _int(_pick(raw, _PROC_ALIASES["move_type"]))
        sc = _fit(_pick(raw, _PROC_ALIASES["stk_code"]), 32)
        if mt is None and not sc:
            continue                      # 两个都没值 → 没必要占位
        old = out.get(code.upper())
        if old and old != (mt, sc):
            # 同一工序在不同制程下取值不同：不猜，保留第一条并计数
            conflict += 1
            continue
        out[code.upper()] = (mt, sc)
    meta["ok"] = True
    meta["mapped"] = len(out)
    if conflict:
        meta["message"] = "%d 个工序在多个制程下移转方式/仓库不同，已取首条" % conflict
    return out, meta


def _engine(url=None):
    """按连接串缓存 engine（★ 2026-10-30 收拢：common.master_crud.engine）。"""
    from common import master_crud as _mc
    return _mc.engine(url, _ENGINES, _local_url)


# ---------------------------------------------------------------- 建表
def ensure_table():
    """幂等建 app_process。失败抛异常，由 API 翻译成 500。
    ★ 2026-10-30 收拢：common.master_crud.ensure_table。
    ★ 2026-11-06：老表补 move_type / stk_code 两列。"""
    from common import master_crud as _mc
    # 先建表（新库直接带两列）
    _mc.ensure_table("app_process", PROCESS_TABLE_SQL,
                     engine_factory=_engine, ready=_READY, label="工序")
    # 老表补列：两列分别检查，缺了就 ALTER
    with _engine().begin() as c:
        from sqlalchemy import text as _t
        for col, col_type in (("move_type", "INT NULL"),
                              ("stk_code", "NVARCHAR(32) NULL")):
            has = c.execute(_t(
                "SELECT 1 FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_NAME='app_process' AND COLUMN_NAME=:col"),
                {"col": col}).first() is not None
            if not has:
                c.execute(_t("ALTER TABLE app_process ADD %s %s" % (col, col_type)))
                print("[工序] app_process 缺 %s 列 → 已自动补列" % col)


# ---------------------------------------------------------------- 同步
def _existing(conn):
    """本地现有工序行 → {code: row}。
    ★ 2026-10-30 收拢：common.master_crud.existing。"""
    from common import master_crud as _mc
    return _mc.existing(conn, "app_process",
                        ("process_code", "process_name", "routing_code",
                         "price", "price_unit", "move_type", "stk_code", "source"),
                        "process_code")


def _local_count():
    """本地 app_process 现有行数（决定是否值得真的去打 ERP）。
    ★ 2026-10-30 收拢：common.master_crud.local_count。"""
    from common import master_crud as _mc
    return _mc.local_count("app_process", _engine)


def _move_fields_missing():
    """本地是否「一条 move_type / stk_code 都没有」。

    ★★ 2026-11-06 为什么要这个：这两列是 2026-11-06 才加的，老库已有的行全是
       NULL/空串。而「本地已有数据就跳过拉取」的老规则会让它们**永远补不上** ——
       用户点一万次同步都只回「已是最新」。所以这里单独探测：
       两列全空 = 老库还没补过 → 允许穿透 skip 去补一次。
       补过之后（哪怕只有一条有值）就恢复「跳过」的保守行为。
    """
    try:
        with _engine().connect() as c:
            n = c.execute(text(
                "SELECT COUNT(*) FROM app_process "
                "WHERE move_type IS NOT NULL "
                "   OR (stk_code IS NOT NULL AND LTRIM(RTRIM(stk_code)) <> '')")).scalar()
        return int(n or 0) == 0
    except Exception:                                            # noqa: BLE001
        return False                      # 探测失败就按老规则（跳过），不冒险


def _insert_many(conn, rows, source="erp_api"):
    """批量新增（executemany）：工序量一般不大，但仍批量以保一致与可扩展。"""
    if not rows:
        return
    params = [{
        "code": r["process_code"], "name": r["process_name"],
        "route": r.get("routing_code") or "product:*",
        "price": r.get("price"), "cur": r.get("currency") or "RMB",
        "pu": r.get("price_unit"),
        "mt": r.get("move_type"), "sc": r.get("stk_code"),
        "src": source,
    } for r in rows]
    conn.execute(text(
        "INSERT INTO app_process (process_code, process_name, routing_code, "
        "price, currency, price_unit, move_type, stk_code, source, synced_at, updated_at) "
        "VALUES (:code, :name, :route, :price, :cur, :pu, :mt, :sc, :src, GETDATE(), GETDATE())"),
        params)


def _update(conn, old, row, changes, source="erp_api"):
    params = {"code": old["process_code"], "src": source}
    sets = []
    if "process_name" in changes:
        sets.append("process_name=:name"); params["name"] = row["process_name"]
    if "routing_code" in changes:
        sets.append("routing_code=:route"); params["route"] = row["routing_code"]
    if "price" in changes:
        sets.append("price=:price"); params["price"] = row["price"]
    if "price_unit" in changes:
        sets.append("price_unit=:pu"); params["pu"] = row["price_unit"]
    if "move_type" in changes:
        sets.append("move_type=:mt"); params["mt"] = row.get("move_type")
    if "stk_code" in changes:
        sets.append("stk_code=:sc"); params["sc"] = row.get("stk_code")
    sets += ["source=:src", "synced_at=GETDATE()", "updated_at=GETDATE()"]
    conn.execute(text(
        "UPDATE app_process SET %s WHERE process_code=:code" % ", ".join(sets)), params)


def _empty_stats():
    """同步统计骨架（★ 2026-10-30 收拢：common.master_crud.empty_stats）。"""
    from common import master_crud as _mc
    return _mc.empty_stats()


def sync_processes(dry_run=False, force=False):
    """从 ERP 拉取工序主数据 → upsert 到 app_process（只读 ERP，不删除本地行）。

    数据源优先级：
      ① erp_api_process.base_url 非空 → 走数夫 sfapi 接口（Formcommon / PRCMST）；
      ② 否则 → 走 erp.routing_master_sql 指定的 SQL 查询（向后兼容）。

    ★ 与用户/物料同步同口径：本地 app_process 已有数据时**默认跳过拉取**，
      直接返回「拉取数据 0 条」；需要强制刷新时传 force=True。

    返回 {ok, mode, source, sql, api, dry_run, skipped?, stats, message, hint?, errors, warnings}。
    源查询失败不抛异常，返回 ok=False，便于前端直接展示原因。
    """
    ensure_table()
    if not force:
        local_n = _local_count()
        # ★ 2026-11-06：老库两列全空时穿透 skip —— 否则新加的
        #   move_type / stk_code 永远补不上（详见 _move_fields_missing 注释）。
        if local_n > 0 and not _move_fields_missing():
            stats = _empty_stats()
            stats["total"] = local_n
            return {
                "ok": True, "mode": "skip", "skipped": True,
                "source": "本地已有工序（已跳过拉取）",
                "sql": "", "api": None, "dry_run": bool(dry_run),
                "local_total": local_n, "stats": stats,
                "message": "拉取数据 0 条（本地已有 %d 条工序，已跳过重复同步）" % local_n,
                "errors": [], "warnings": [],
                "error_count": 0, "warning_count": 0,
            }
    api = _api_cfg()
    use_api = bool(_s(api.get("base_url")))
    src = "" if use_api else _source_url_process()
    sql = "" if use_api else _process_sql()
    mode = "erp_api" if use_api else ("erp" if src else "local")
    source_label = (
        "ERP 接口 %s（%s / %s）" % (_s(api.get("base_url")),
                                  _s(api.get("form_code")), _s(api.get("inter_code")))
        if use_api else
        ("ERP 独立源" if src else "本地 FurnitureCADDB（未配置外部 ERP 源）"))
    base = {"mode": mode, "source": source_label, "sql": sql,
            "api": ({"base_url": _s(api.get("base_url")),
                     "form_code": _s(api.get("form_code")),
                     "inter_code": _s(api.get("inter_code")),
                     "return_fields": _s(api.get("return_fields")),
                     "oth_where": _s(api.get("oth_where"))} if use_api else None),
            "dry_run": bool(dry_run)}

    try:
        if use_api:
            rows, _api_res = _fetch_from_api(api)
        else:
            with _engine(src or None).connect() as sc:
                rows = sc.execute(text(sql)).mappings().all()
    except Exception as e:                                       # noqa: BLE001
        hint = ("请检查 config_app.json 的 erp_api_process（base_url / username / "
                "password / form_code / inter_code），以及本机能否访问 %s"
                % (_s(api.get("base_url")) or "ERP 接口")
                if use_api else
                "请检查 config_app.json 的 erp.routing_master_sql（及 erp.source_connection）；"
                "查询结果至少要有 proc_name、unit_price 两列")
        msg = "读取 ERP 工序失败：%s: %s" % (type(e).__name__, str(e)[:300])
        return {**base, "ok": False, "message": msg, "hint": hint,
                "stats": _empty_stats(),
                "errors": [{"row": 0, "item": "", "message": msg}], "warnings": []}

    # 源正常返回但没有行：这是「0 条」，不是错误
    if not rows:
        return {**base, "ok": True,
                "message": "拉取数据 0 条（源未返回任何工序）",
                "stats": _empty_stats(), "errors": [], "warnings": [],
                "error_count": 0, "warning_count": 0}

    cfg = _erp_cfg()
    max_rows = int(cfg.get("max_rows") or api.get("max_rows") or 200000)
    truncated = bool(max_rows > 0 and len(rows) > max_rows)
    if truncated:
        rows = rows[:max_rows]

    src_rows, errors, warnings, seen = [], [], [], {}
    for i, r in enumerate(rows):
        raw = {str(k).strip().lower(): v for k, v in dict(r).items()}
        try:
            row, warns = _norm_process(raw)
            key = row["process_code"].lower()
            if key in seen:
                warnings.append({"row": i + 2, "item": row["process_code"],
                                 "message": "工序代号重复，已以后一条为准"})
                src_rows[seen[key]] = row
            else:
                seen[key] = len(src_rows)
                src_rows.append(row)
            for w in warns:
                warnings.append({"row": i + 2, "item": row["process_code"], "message": w})
        except Exception as e:                                   # noqa: BLE001
            errors.append({"row": i + 2, "item": "", "message": "%s: %s" % (type(e).__name__, e)})

    # ★★ 2026-11-06：移转方式 / 仓库代号只能从 BOM009_FrmMRouting 拿（PRCMST 不认这两列），
    #   按工序代号回填。失败不阻断主数据 —— 只降级成 warning。
    move_map, move_meta = _fetch_move_fields()
    if move_meta.get("message"):
        warnings.append({"row": 0, "item": "", "message": move_meta["message"]})
    if move_map:
        _hit = 0
        for _row in src_rows:
            _mv = move_map.get(_row["process_code"].upper())
            if _mv:
                _row["move_type"], _row["stk_code"] = _mv
                _hit += 1
        move_meta["hit"] = _hit
    else:
        move_meta["hit"] = 0

    stats = _empty_stats()
    stats.update({"total": len(rows), "source_rows": len(src_rows), "failed": len(errors)})
    src_tag = "erp_api" if use_api else "erp"

    try:
        with _engine().begin() as c:
            existing = _existing(c)
            insert_batch = []
            for row in src_rows:
                key = row["process_code"].lower()
                old = existing.get(key)
                try:
                    if old is None:
                        stats["inserted"] += 1
                        if not dry_run:
                            insert_batch.append(row)
                        existing[key] = row
                        continue
                    changes = [f for f in _COMPARE_FIELDS
                               if _s(row.get(f)) != _s(old.get(f))]
                    if changes:
                        stats["updated"] += 1
                        if not dry_run:
                            _update(c, old, row, changes, src_tag)
                        existing[key] = {**old, **{k: row[k] for k in changes}}
                    else:
                        stats["unchanged"] += 1
                except Exception as e:                           # noqa: BLE001
                    stats["failed"] += 1
                    errors.append({"row": 0, "item": row["process_code"],
                                   "message": "%s: %s" % (type(e).__name__, e)})
            # 批量落库：新增行一次性 executemany
            if insert_batch and not dry_run:
                _insert_many(c, insert_batch, src_tag)
            stats["skipped"] = stats["unchanged"]
    except Exception as e:                                       # noqa: BLE001
        stats["failed"] += 1
        errors.append({"row": 0, "item": "", "message": "写库失败：%s: %s" % (type(e).__name__, e)})

    if stats["inserted"] == 0 and stats["updated"] == 0 and stats["failed"] == 0:
        msg = "拉取数据 0 条（%d 条已是最新）" % stats["unchanged"]
    else:
        msg = ("预览：源 %d 条，新增 %d / 更新 %d / 不变 %d / 失败 %d"
               if dry_run else
               "源 %d 条：新增 %d / 更新 %d / 不变 %d / 失败 %d") % (
                   stats["source_rows"], stats["inserted"], stats["updated"],
                   stats["unchanged"], stats["failed"])
    if truncated:
        msg += "；已按 max_rows=%d 截断" % max_rows
    # ★ 2026-11-06：把移转方式/仓库代号的回填情况说清楚，避免用户以为「同步成功=两列有值」
    if move_meta.get("ok"):
        msg += "；移转方式/仓库代号回填 %d 条" % int(move_meta.get("hit") or 0)
        if not move_meta.get("hit"):
            msg += "（ERP 制程里这两个字段本身为空）"
    elif move_meta.get("message"):
        msg += "；移转方式/仓库代号未取到（%s）" % move_meta["message"][:60]
    return {**base, "ok": not errors, "message": msg,
            "truncated": truncated, "stats": stats,
            "move_fields": move_meta,
            "errors": errors[:100], "warnings": warnings[:100],
            "error_count": len(errors), "warning_count": len(warnings)}


def _source_url_process():
    return _s(_erp_cfg().get("source_connection"))


# ---------------------------------------------------------------- 查询
def list_processes(q="", limit=500):
    """工序检索：按代号/名称/工艺路线编号模糊查。"""
    ensure_table()
    limit = max(1, min(int(limit or 500), 5000))
    conds = []
    params = {"lim": limit}
    q = _s(q)
    if q:
        esc = q.replace("[", "[[]").replace("%", "[%]").replace("_", "[_]")
        conds.append("(process_code LIKE :q OR process_name LIKE :q OR routing_code LIKE :q)")
        params["q"] = "%" + esc + "%"
    where = ("WHERE %s" % " AND ".join(conds)) if conds else ""
    with _engine().connect() as c:
        rows = c.execute(text(
            "SELECT TOP (:lim) process_code, process_name, routing_code, "
            "price, currency, price_unit, move_type, stk_code, source, synced_at, updated_at "
            "FROM app_process %s ORDER BY process_name, process_code" % where),
            params).mappings().all()
    return {"ok": True, "rows": [_row_dict(r) for r in rows], "total": len(rows)}


def process_code_options():
    """统一规则页的工序下拉数据源：工序名 + 可用的制程代号/工序代号候选。

    2026-11-30（用户口径「判定规则也加个制程，BOM 表工序隐藏、制程列去重」）：
    额外返回 `routes`（routing_detail.process_category 去重）作为规则页「制程」
    多选项；前端只渲染，不再自己扫 items 推类别。
    2026-12-03（用户实报「选择孔位没帮我过滤孔位下的工序」）：同一道工序在
    不同工艺路线里可能归不同制程（钻孔同时挂「孔位」「机加工制程」），单值
    `category` 会让规则页的制程下拉挑错行；这里按工序名给出**全量**类别
    `categories`，前端按所选制程过滤候选，不再拿第一个类别冒充全部。
    """
    items = {}
    routes = []

    def _item(name):
        return items.setdefault(name, {"name": name, "category": "", "categories": [],
                                       "price": None, "unit": "", "codes": []})

    try:
        with _engine().connect() as c:
            rows = c.execute(text(
                "SELECT process_name, price, price_unit FROM app_process "
                "ORDER BY process_name")).mappings().all()
        for r in rows:
            nm = _s(r.get("process_name"))
            if not nm:
                continue
            it = _item(nm)
            if it["price"] in (None, ""):
                it["price"] = _num(r.get("price"))
            if not it["unit"]:
                it["unit"] = _s(r.get("price_unit"))
    except Exception as e:                                   # noqa: BLE001
        print("[工序选项] app_process 读取失败，改用工艺路线明细：%s: %s"
              % (type(e).__name__, e))

    try:
        with _engine().connect() as c:
            rows = c.execute(text(
                "SELECT proc_name, mr_code, proc_code, process_category "
                "FROM routing_detail")).mappings().all()
        for r in rows:
            nm = _s(r.get("proc_name"))
            if not nm:
                continue
            it = _item(nm)
            _cat = _s(r.get("process_category"))
            if not it["category"]:
                it["category"] = _cat
            if _cat and _cat not in it["categories"]:
                it["categories"].append(_cat)
            if _cat and _cat not in routes:
                routes.append(_cat)
            mr, pc = _s(r.get("mr_code")), _s(r.get("proc_code"))
            if mr or pc:
                code = {"mr_code": mr, "proc_code": pc}
                if code not in it["codes"]:
                    it["codes"].append(code)
    except Exception as e:                                   # noqa: BLE001
        print("[工序选项] routing_detail 读取失败：%s: %s" % (type(e).__name__, e))

    ordered = sorted(items.values(), key=lambda x: x["name"])
    return {"items": ordered, "total": len(ordered),
            "routes": [{"name": _r} for _r in sorted(routes)]}
