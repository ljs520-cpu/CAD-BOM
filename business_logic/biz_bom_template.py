# -*- coding: utf-8 -*-
"""BOM 模板（ERP 主数据 BOM091_FrmBOMTemplateMng / Mst）同步与查询。

数据源：数夫 sfapi 表单接口
    form_code  = BOM091_FrmBOMTemplateMng
    inter_code = Mst
    return_fields = fBomTempCode,fBomTempName,fCFlag,fCDate,fApprover
字段口径（用户 2026-11-23 给定）：
    fBomTempCode → fbomtempcode   模板代号（本地业务主键）
    fBomTempName → fbomtempname   模板名称
    fCFlag       → fcflag         审核状态（0 未审核 / 1 已审核，原样存代码）
    fCDate       → fcdate         建立日期（ERP 可能回日期或日期时间，统一成 YYYY-MM-DD）
    fApprover    → fapprover      审核人

约定（与 goods_sort / unit 等模块一致）：
    · 只读 ERP、只 upsert 本地，**不删除**本地行（ERP 侧删掉的模板本地保留，便于对照）；
    · 每次同步都真比对（ERP 有本地没有 → 新增；字段变了 → 更新），不做「本地有数据就跳过」；
    · 表结构由 ensure_table 幂等创建，服务启动时也会建一次（见 backend/web_api.py）；
    · 返回结构统一：{ok, mode, source, api, dry_run, stats, message, hint?, errors, warnings}。

本模块只做取数 + 落库 + 查询，不做 HTTP（路由在 backend/routers/master_data_router.py，
实现由 backend/web_api.py 的 bom_template_sync / bom_template_list 注入）。
"""

import datetime as dt

from sqlalchemy import text

BOM_TEMPLATE_TABLE_SQL = """
CREATE TABLE bom_template (
    fbomtempcode NVARCHAR(64)  NOT NULL,
    fbomtempname NVARCHAR(128)     NULL,
    fcflag       NVARCHAR(8)       NULL,
    fcdate       NVARCHAR(32)      NULL,
    fapprover    NVARCHAR(64)      NULL,
    source       NVARCHAR(32)      NULL,
    synced_at    DATETIME          NULL,
    updated_at   DATETIME          NULL,
    CONSTRAINT PK_bom_template PRIMARY KEY (fbomtempcode)
)"""

# 字段别名（ERP 列名 / 中文键都可能返回；rows 键已小写，中文键原样小写不变）
_CODE_KEYS = ("fbomtempcode", "fbomtemp_code", "bomtempcode", "bom_temp_code",
              "模板代号", "模板代码", "模板编码")
_NAME_KEYS = ("fbomtempname", "fbomtemp_name", "bomtempname", "bom_temp_name",
              "模板名称", "模板名", "名称")
_FLAG_KEYS = ("fcflag", "f_cflag", "cflag", "check_flag", "audit_flag",
              "审核状态", "审核标志", "审核")
_DATE_KEYS = ("fcdate", "f_cdate", "cdate", "create_date", "created_date",
              "建立日期", "创建日期", "日期")
_APPROVER_KEYS = ("fapprover", "f_approver", "approver", "auditor",
                  "审核人", "审核者")

_READY = set()
_ENGINES = {}

# 审核状态中文（只作展示/提示，落库仍是 0/1 原始代码，避免与 ERP 语义错位）
FLAG_LABELS = {"0": "未审核", "1": "已审核"}


# ---------------------------------------------------------------- 基础
def _s(v):
    if v is None:
        return ""
    return str(v).strip()


def _fit(v, n):
    return _s(v)[:n]


def _pick(d, keys):
    """按别名顺序取第一个有值的字段（d 的键已小写去空白）。"""
    for k in keys:
        if k in d and d[k] is not None and _s(d[k]) != "":
            return d[k]
    return None


def _norm_flag(v):
    """审核状态归一：True/1/1.0 → "1"，False/0/0.0 → "0"，其它原样（最多 8 字符）。"""
    if isinstance(v, bool):
        return "1" if v else "0"
    s = _fit(v, 8)
    if s in FLAG_LABELS:
        return s
    if s.endswith(".0") and s[:-2] in FLAG_LABELS:
        return s[:-2]
    if s == "是":
        return "1"
    if s == "否":
        return "0"
    return s


_DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S",
                 "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M", "%Y-%m-%dT%H:%M:%S",
                 "%Y%m%d")


def _norm_date(v):
    """建立日期归一成 YYYY-MM-DD；解析不了就原样保留（最多 32 字符，不丢信息）。"""
    if isinstance(v, (dt.datetime, dt.date)):
        return v.strftime("%Y-%m-%d")
    s = _fit(v, 32)
    if not s:
        return ""
    s2 = s.split(".")[0].replace("T", " ")      # 去掉毫秒 / ISO 的 T
    for fmt in _DATE_FORMATS:
        try:
            return dt.datetime.strptime(s2, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s


def _norm_row(d):
    """ERP 单行 → (本地行, 警告列表)。纯函数，不碰数据库。"""
    raw = {str(k).strip().lower(): v for k, v in (d or {}).items()}
    code = _fit(_pick(raw, _CODE_KEYS), 64)
    if not code:
        raise ValueError("缺 fbomtempcode（ERP 模板代号）")
    name = _fit(_pick(raw, _NAME_KEYS), 128)
    warns = []
    if not name:
        name = code
        warns.append("模板名称为空，暂用模板代号代替")
    return {
        "fbomtempcode": code,
        "fbomtempname": name,
        "fcflag": _norm_flag(_pick(raw, _FLAG_KEYS)),
        "fcdate": _norm_date(_pick(raw, _DATE_KEYS)),
        "fapprover": _fit(_pick(raw, _APPROVER_KEYS), 64),
    }, warns


def _row_dict(r):
    d = dict(r or {})
    for k in ("synced_at", "updated_at"):
        v = d.get(k)
        if isinstance(v, (dt.datetime, dt.date)):
            d[k] = v.strftime("%Y-%m-%d %H:%M:%S")
    for k in ("fbomtempcode", "fbomtempname", "fcflag", "fcdate", "fapprover", "source"):
        d[k] = _s(d.get(k))
    d["fcflag_label"] = FLAG_LABELS.get(d["fcflag"], d["fcflag"])
    return d


# ---------------------------------------------------------------- 连接 / 配置
def _local_url():
    from common import master_crud as _mc
    return _mc.local_url()


def _api_cfg():
    """sfapi BOM 模板接口配置（erp_api_bom_template + 继承 erp_api 的 base_url/账号）。"""
    from common import master_crud as _mc
    return _mc.api_cfg("bom_template", extra_inherit=("username",))


def _fetch_from_api(cfg):
    """从数夫 sfapi 取 BOM 模板（rows 键已小写）。失败抛 RuntimeError。"""
    from common import master_crud as _mc
    return _mc.fetch_from_api(cfg)


def _engine(url=None):
    from common import master_crud as _mc
    return _mc.engine(url, _ENGINES, _local_url)


# ---------------------------------------------------------------- 建表
def ensure_table():
    """幂等建 bom_template。失败抛异常，由 API 翻译成 500。"""
    from common import master_crud as _mc
    return _mc.ensure_table(
        "bom_template", BOM_TEMPLATE_TABLE_SQL, engine_factory=_engine,
        ready=_READY, label="BOM 模板")


def _existing(conn):
    from common import master_crud as _mc
    return _mc.existing(
        conn, "bom_template",
        ("fbomtempcode", "fbomtempname", "fcflag", "fcdate", "fapprover", "source"),
        "fbomtempcode")


def _empty_stats():
    from common import master_crud as _mc
    return _mc.empty_stats()


def _insert(conn, row, source="erp"):
    conn.execute(text(
        "INSERT INTO bom_template (fbomtempcode, fbomtempname, fcflag, fcdate, "
        "fapprover, source, synced_at, updated_at) "
        "VALUES (:code, :name, :flag, :cdate, :approver, :src, GETDATE(), GETDATE())"),
        {"code": row["fbomtempcode"], "name": row["fbomtempname"],
         "flag": row["fcflag"] or None, "cdate": row["fcdate"] or None,
         "approver": row["fapprover"] or None, "src": source})


def _update(conn, old, row, changes, source="erp"):
    params = {"code": old["fbomtempcode"], "src": source}
    sets = []
    for col, key in (("fbomtempname", "name"), ("fcflag", "flag"),
                     ("fcdate", "cdate"), ("fapprover", "approver")):
        if col in changes:
            sets.append("%s=:%s" % (col, key))
            params[key] = row[col] or None
    sets += ["source=:src", "synced_at=GETDATE()", "updated_at=GETDATE()"]
    conn.execute(text("UPDATE bom_template SET %s WHERE fbomtempcode=:code"
                      % ", ".join(sets)), params)


# ---------------------------------------------------------------- 同步
def sync_bom_template(dry_run=False, force=False):
    """从 ERP 拉取 BOM 模板 → upsert 到本地 bom_template（只读 ERP，不删除本地行）。

    force 参数为与其它主数据同步保持同一签名的兼容项：BOM 模板体量小、变动少，
    每次调用都直接取 ERP 全量，不做快照缓存（避免展示过期模板）。

    返回 {ok, mode, source, api, dry_run, stats, message, hint?, errors, warnings}。
    """
    ensure_table()
    api = _api_cfg()
    use_api = bool(_s(api.get("base_url")))
    base = {"mode": "erp_api" if use_api else "local",
            "source": ("ERP 接口 %s（%s / %s）" % (_s(api.get("base_url")),
                                                   _s(api.get("form_code")),
                                                   _s(api.get("inter_code")))
                       if use_api else "未配置 ERP 接口地址（无法同步 BOM 模板）"),
            "api": ({"base_url": _s(api.get("base_url")),
                     "form_code": _s(api.get("form_code")),
                     "inter_code": _s(api.get("inter_code")),
                     "return_fields": _s(api.get("return_fields")),
                     "oth_where": _s(api.get("oth_where"))} if use_api else None),
            "dry_run": bool(dry_run)}

    if not use_api:
        hint = ("请检查 config_app.json 的 erp_api.base_url（BOM 模板接口默认继承它），"
                "以及本机能否访问该数夫服务地址")
        return {**base, "ok": False,
                "message": "未配置 ERP 接口地址（base_url 为空），无法同步 BOM 模板",
                "hint": hint, "stats": _empty_stats(),
                "errors": [{"row": 0, "item": "", "message": "未配置 ERP 接口地址"}],
                "warnings": []}

    try:
        rows, _res = _fetch_from_api(api)
    except Exception as e:                                       # noqa: BLE001
        msg = "读取 ERP BOM 模板失败：%s" % (_s(e)[:300] or "未知异常（ERP 接口未返回原因）")
        hint = ("请确认 ERP 服务可用（%s），以及表单 %s / 接口 %s 是否有权限取数"
                % (_s(api.get("base_url")) or "ERP 接口",
                   _s(api.get("form_code")), _s(api.get("inter_code"))))
        return {**base, "ok": False, "message": msg, "hint": hint,
                "stats": _empty_stats(),
                "errors": [{"row": 0, "item": "", "message": msg}], "warnings": []}

    if not rows:
        return {**base, "ok": True,
                "message": "拉取数据 0 条（源未返回任何 BOM 模板）",
                "stats": _empty_stats(), "errors": [], "warnings": [],
                "error_count": 0, "warning_count": 0}

    cfg = _api_cfg()
    max_rows = int(cfg.get("max_rows") or 200000)
    truncated = bool(max_rows > 0 and len(rows) > max_rows)
    if truncated:
        rows = rows[:max_rows]

    src_rows, errors, warnings, seen = [], [], [], {}
    for i, r in enumerate(rows):
        raw = {str(k).strip().lower(): v for k, v in dict(r).items()}
        try:
            row, warns = _norm_row(raw)
            key = row["fbomtempcode"].lower()
            if key in seen:
                warnings.append({"row": i + 2, "item": row["fbomtempcode"],
                                 "message": "模板代号重复，已以后一条为准"})
                src_rows[seen[key]] = row
            else:
                seen[key] = len(src_rows)
                src_rows.append(row)
            for w in warns:
                warnings.append({"row": i + 2, "item": row["fbomtempcode"], "message": w})
        except Exception as e:                                   # noqa: BLE001
            errors.append({"row": i + 2, "item": "", "message": "%s: %s" % (type(e).__name__, e)})

    stats = _empty_stats()
    stats.update({"total": len(rows), "source_rows": len(rows), "failed": len(errors)})
    src_tag = "erp_api"

    try:
        with _engine().begin() as c:
            existing = _existing(c)
            for row in src_rows:
                key = row["fbomtempcode"].lower()
                old = existing.get(key)
                try:
                    if old is None:
                        stats["inserted"] += 1
                        if not dry_run:
                            _insert(c, row, src_tag)
                        existing[key] = row
                        continue
                    changes = []
                    for col in ("fbomtempname", "fcflag", "fcdate", "fapprover"):
                        if _s(row[col]) != _s(old.get(col)):
                            changes.append(col)
                    if changes:
                        stats["updated"] += 1
                        if not dry_run:
                            _update(c, old, row, changes, src_tag)
                        existing[key] = {**old, **{k: row[k] for k in changes}}
                    else:
                        stats["unchanged"] += 1
                except Exception as e:                           # noqa: BLE001
                    stats["failed"] += 1
                    errors.append({"row": 0, "item": row["fbomtempcode"],
                                   "message": "%s: %s" % (type(e).__name__, e)})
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
    return {**base, "ok": not errors, "message": msg, "truncated": truncated,
            "stats": stats, "errors": errors[:100], "warnings": warnings[:100],
            "error_count": len(errors), "warning_count": len(warnings)}


# ---------------------------------------------------------------- 查询
def name_map():
    """模板代号 → 模板名称（BOM 规则/树只存代号，展示统一查这一份）。

    查不到表或没有数据时返回空 dict，不阻断 BOM 页加载；调用方用代号兜底。
    """
    ensure_table()
    with _engine().connect() as c:
        rows = c.execute(text(
            "SELECT fbomtempcode, fbomtempname FROM bom_template")).mappings().all()
    out = {}
    for r in rows:
        code = _s(r.get("fbomtempcode"))
        if code:
            out[code] = _s(r.get("fbomtempname")) or code
    return out


def list_bom_template(q="", limit=2000):
    """BOM 模板检索：按代号 / 名称 / 审核人模糊查。"""
    ensure_table()
    limit = max(1, min(int(limit or 2000), 10000))
    conds, params = [], {"lim": limit}
    q = _s(q)
    if q:
        esc = q.replace("[", "[[]").replace("%", "[%]").replace("_", "[_]")
        conds.append("((CAST(fbomtempcode AS NVARCHAR(MAX)) LIKE :q) "
                     "OR (CAST(fbomtempname AS NVARCHAR(MAX)) LIKE :q) "
                     "OR (CAST(fapprover AS NVARCHAR(MAX)) LIKE :q))")
        params["q"] = "%" + esc + "%"
    where_sql = (" WHERE " + " AND ".join(conds)) if conds else ""
    with _engine().connect() as c:
        rows = c.execute(text(
            "SELECT TOP (:lim) fbomtempcode, fbomtempname, fcflag, fcdate, fapprover, "
            "source, synced_at, updated_at FROM bom_template%s "
            "ORDER BY fbomtempcode" % where_sql), params).mappings().all()
    return {"ok": True, "rows": [_row_dict(r) for r in rows], "total": len(rows)}
