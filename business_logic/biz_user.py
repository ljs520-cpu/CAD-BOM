# -*- coding: utf-8 -*-
"""biz_user —— 应用用户表 / ERP 用户同步 / 免密登录身份（2026-10-23）。

口径
----
    app_user.user_code = 用户代码（主键）
    app_user.user_name = 用户名

    · 用户数据优先从 ERP「表单接口」拉取（config_app.json 的 erp_api，数夫 sfapi
      BaseFormInter/GetData，form=ADM001 / inter=ADM_USRMST），只读；
    · erp_api.base_url 为空时，回落到 erp.user_sql 指定的 SQL 查询（旧行为不变）；
    · 同步只 upsert：ERP 有、本地没有 → 新增；两边都有 → 更新；本地多出来的不删除；
    · 「登录」是免密选择展示身份，不做鉴权、不签发令牌、不保存密码。

字段别名
--------
    ERP 视图列名允许 user_code / code / emp_code / 用户代码 …
    user_name 允许 user_name / name / emp_name / 用户名 / 姓名 …
"""

import datetime as dt
import os as _os
import sys as _sys

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT, _os.path.join(_ROOT, "business_logic"), _os.path.join(_ROOT, "common")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

from sqlalchemy import text

DEFAULT_USER_SQL = "SELECT user_code, user_name FROM v_erp_user"

USER_TABLE_SQL = """
CREATE TABLE app_user (
    user_code  NVARCHAR(64)  NOT NULL,
    user_name  NVARCHAR(128) NOT NULL,
    enabled    BIT           NOT NULL DEFAULT 1,
    source     NVARCHAR(32)      NULL,
    synced_at  DATETIME          NULL,
    updated_at DATETIME          NULL,
    CONSTRAINT PK_app_user PRIMARY KEY (user_code)
)"""

_CODE_KEYS = ("user_code", "usercode", "code", "user_id", "userid", "emp_code",
              "employee_code", "job_number", "用户代码", "用户编码", "人员代码", "工号",
              # ★ 2026-10-23 数夫 sfapi（ADM_USRMST）实测返回小写 fusrid / fusrname
              "fusrid", "fusrno", "fusr_no")
_NAME_KEYS = ("user_name", "username", "name", "emp_name", "employee_name",
              "real_name", "用户名称", "用户名", "姓名", "人员名称",
              "fusrname", "fusr_name")
_ENABLED_KEYS = ("enabled", "is_enabled", "isenabled", "active", "is_active",
                 "status", "启用", "是否启用")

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


def _enabled(v):
    """ERP 的启用标记归一：空 = 启用；0/false/停用/禁用 = 停用。"""
    if v is None or _s(v) == "":
        return True
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return int(v) != 0
    return _s(v).lower() not in ("0", "false", "no", "off", "n", "disabled",
                                 "停用", "禁用", "否", "离职", "注销", "无效", "冻结")


def _norm_user(d):
    """ERP 单行 → (本地行, 警告列表)。纯函数，不碰数据库。"""
    raw = {str(k).strip().lower(): v for k, v in (d or {}).items()}
    code = _fit(_pick(raw, _CODE_KEYS), 64)
    if not code:
        raise ValueError("缺 user_code（用户代码）")
    name = _fit(_pick(raw, _NAME_KEYS), 128)
    warns = []
    if not name:
        name = code
        warns.append("用户名为空，暂用用户代码代替")
    return {
        "user_code": code,
        "user_name": name,
        "enabled": _enabled(_pick(raw, _ENABLED_KEYS)),
    }, warns


def _row_dict(r):
    d = dict(r or {})
    for k in ("synced_at", "updated_at"):
        v = d.get(k)
        if isinstance(v, (dt.datetime, dt.date)):
            d[k] = v.strftime("%Y-%m-%d %H:%M:%S")
    d["user_code"] = _s(d.get("user_code"))
    d["user_name"] = _s(d.get("user_name"))
    d["enabled"] = bool(d.get("enabled"))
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


def _source_url():
    return _s(_erp_cfg().get("source_connection"))


def _user_sql(cfg=None):
    """ERP 用户查询：配置覆盖 > 默认视图。"""
    cfg = _erp_cfg() if cfg is None else (cfg or {})
    return _s(cfg.get("user_sql")) or DEFAULT_USER_SQL


def _api_cfg():
    """sfapi 用户接口配置：优先独立段 erp_api_user，未配则回退 erp_api 通用段。

    ★ 2026-11-16（用户「那得加到配置文件，然后代码得读取配置文件」）：
      原先这里是 `_mc.api_cfg(None)` —— 用户同步没有独立段，直接借用 erp_api 通用段
      （当时注释写「用户无独立 erp_api_user 段」），于是 ERP 配置页那行「用户同步（读）」
      永远读不到值、显示空白。现在 config_app.json 有 erp_api_user 段，这里优先读它；
      该段的 path / form_code / inter_code 全部留空时仍回退 erp_api，旧部署行为不变。
    """
    from common import master_crud as _mc
    own = {}
    try:
        from common import app_config as _ac
        own = dict(_ac.erp_api_user_settings_dict() or {})
    except Exception:                                            # noqa: BLE001
        own = {}
    # 只有「本段自己填了接口三件套之一」才算启用独立段；否则一律沿用 erp_api
    if own.get("path") or own.get("form_code") or own.get("inter_code"):
        return _mc.api_cfg("user")
    return _mc.api_cfg(None)


def _has_enabled(row):
    """该行是否带「启用/停用」字段（决定同步时要不要给出「全部按启用导入」提示）。"""
    keys = {str(k).strip().lower() for k in dict(row or {}).keys()}
    return any(k in keys for k in _ENABLED_KEYS)


def _fetch_from_api(cfg):
    """从数夫 sfapi 取用户（★ 2026-10-30 收拢：common.master_crud.fetch_from_api）。"""
    from common import master_crud as _mc
    return _mc.fetch_from_api(cfg)


def _engine(url=None):
    """按连接串缓存 engine（★ 2026-10-30 收拢：common.master_crud.engine）。"""
    from common import master_crud as _mc
    return _mc.engine(url, _ENGINES, _local_url)


# ---------------------------------------------------------------- 建表
def ensure_table():
    """幂等建 app_user。失败抛异常，由 API 翻译成 500。
    ★ 2026-10-30 收拢：common.master_crud.ensure_table。"""
    from common import master_crud as _mc
    return _mc.ensure_table("app_user", USER_TABLE_SQL,
                            engine_factory=_engine, ready=_READY, label="用户")


# ---------------------------------------------------------------- 同步
def _existing(conn):
    """本地现有用户行 → {code: row}。
    ★ 2026-10-30 收拢：common.master_crud.existing。"""
    from common import master_crud as _mc
    return _mc.existing(conn, "app_user",
                        ("user_code", "user_name", "enabled", "source"),
                        "user_code")


def _local_count():
    """本地 app_user 现有行数（决定是否值得真的去打 ERP）。
    ★ 2026-10-30 收拢：common.master_crud.local_count。"""
    from common import master_crud as _mc
    return _mc.local_count("app_user", _engine)


def _insert(conn, row, source="erp"):
    conn.execute(text(
        "INSERT INTO app_user (user_code, user_name, enabled, source, synced_at, updated_at) "
        "VALUES (:code, :name, :enabled, :src, GETDATE(), GETDATE())"),
        {"code": row["user_code"], "name": row["user_name"],
         "enabled": bool(row["enabled"]), "src": source})


def _update(conn, old, row, changes, source="erp"):
    params = {"code": old["user_code"], "src": source}
    sets = []
    if "user_name" in changes:
        sets.append("user_name=:name")
        params["name"] = row["user_name"]
    if "enabled" in changes:
        sets.append("enabled=:enabled")
        params["enabled"] = bool(row["enabled"])
    sets += ["source=:src", "synced_at=GETDATE()", "updated_at=GETDATE()"]
    conn.execute(text("UPDATE app_user SET %s WHERE user_code=:code" % ", ".join(sets)), params)


def _empty_stats():
    """同步统计骨架（★ 2026-10-30 收拢：common.master_crud.empty_stats）。"""
    from common import master_crud as _mc
    return _mc.empty_stats()


def sync_users(dry_run=False, force=False):
    """从 ERP 拉取用户 → upsert 到 app_user（只读 ERP，不删除本地行）。

    数据源优先级：
      ① erp_api.base_url 非空 → 走数夫 sfapi 接口（ADM001 / ADM_USRMST）；
      ② 否则 → 走 erp.user_sql 指定的 SQL 查询（旧行为，向后兼容）。

    ★ 2026-10-23 用户口径：本地 app_user 已有数据时**默认跳过拉取**，
      直接返回「拉取数据 0 条」，避免每次打开登录框都打 ERP、也避免源不可用时刷红。
      需要强制刷新时传 force=True。

    返回 {ok, mode, source, sql, api, dry_run, skipped?, stats, message, hint?, errors, warnings}。
    源查询失败不抛异常，返回 ok=False，便于前端直接展示原因。
    """
    ensure_table()
    if not force:
        local_n = _local_count()
        if local_n > 0:
            stats = _empty_stats()
            stats["total"] = local_n
            return {
                "ok": True, "mode": "skip", "skipped": True,
                "source": "本地已有用户（已跳过拉取）",
                "sql": "", "api": None, "dry_run": bool(dry_run),
                "local_total": local_n, "stats": stats,
                "message": "拉取数据 0 条（本地已有 %d 条用户，已跳过重复同步）" % local_n,
                "errors": [], "warnings": [],
                "error_count": 0, "warning_count": 0,
            }
    api = _api_cfg()
    use_api = bool(_s(api.get("base_url")))
    src = "" if use_api else _source_url()
    sql = "" if use_api else _user_sql()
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
        hint = ("请检查 config_app.json 的 erp_api（base_url / username / password / "
                "form_code / inter_code），以及本机能否访问 %s"
                % (_s(api.get("base_url")) or "ERP 接口")
                if use_api else
                "请检查 config_app.json 的 erp.user_sql（及 erp.source_connection）；"
                "查询结果至少要有 user_code、user_name 两列")
        msg = "读取 ERP 用户失败：%s: %s" % (type(e).__name__, str(e)[:300])
        return {**base, "ok": False, "message": msg, "hint": hint,
                "stats": _empty_stats(),
                "errors": [{"row": 0, "item": "", "message": msg}], "warnings": []}

    # 源正常返回但没有行：这是「0 条」，不是错误（用户要求提示「拉取数据 0 条」）
    if not rows:
        return {**base, "ok": True,
                "message": "拉取数据 0 条（源未返回任何用户）",
                "stats": _empty_stats(), "errors": [], "warnings": [],
                "error_count": 0, "warning_count": 0}

    cfg = _erp_cfg()
    max_rows = int(cfg.get("max_rows") or 200000)
    truncated = bool(max_rows > 0 and len(rows) > max_rows)
    if truncated:
        rows = rows[:max_rows]

    src_rows, errors, warnings, seen = [], [], [], {}
    # 接口源常见：ADM_USRMST 只回 fusrid/fusrname，没有启用状态 → 全部按启用导入，需提示
    if use_api and rows and not _has_enabled(rows[0]):
        warnings.append({"row": 0, "item": "",
                         "message": "接口未提供「启用/停用」字段，本次全部按启用导入"})
    for i, r in enumerate(rows):
        raw = {str(k).strip().lower(): v for k, v in dict(r).items()}
        try:
            row, warns = _norm_user(raw)
            key = row["user_code"].lower()
            if key in seen:
                warnings.append({"row": i + 2, "item": row["user_code"],
                                 "message": "用户代码重复，已以后一条为准"})
                src_rows[seen[key]] = row
            else:
                seen[key] = len(src_rows)
                src_rows.append(row)
            for w in warns:
                warnings.append({"row": i + 2, "item": row["user_code"], "message": w})
        except Exception as e:                                   # noqa: BLE001
            errors.append({"row": i + 2, "item": "", "message": "%s: %s" % (type(e).__name__, e)})

    stats = _empty_stats()
    stats.update({"total": len(rows), "source_rows": len(rows), "failed": len(errors)})
    src_tag = "erp_api" if use_api else "erp"

    try:
        with _engine().begin() as c:
            existing = _existing(c)
            for row in src_rows:
                key = row["user_code"].lower()
                old = existing.get(key)
                try:
                    if old is None:
                        stats["inserted"] += 1
                        if not dry_run:
                            _insert(c, row, src_tag)
                        existing[key] = row
                        continue
                    changes = []
                    if row["user_name"] != _s(old.get("user_name")):
                        changes.append("user_name")
                    if bool(row["enabled"]) != bool(old.get("enabled")):
                        changes.append("enabled")
                    if changes:
                        stats["updated"] += 1
                        if not dry_run:
                            _update(c, old, row, changes, src_tag)
                        existing[key] = {**old, **{k: row[k] for k in changes}}
                    else:
                        stats["unchanged"] += 1
                except Exception as e:                           # noqa: BLE001
                    stats["failed"] += 1
                    errors.append({"row": 0, "item": row["user_code"],
                                   "message": "%s: %s" % (type(e).__name__, e)})
            stats["skipped"] = stats["unchanged"]
    except Exception as e:                                       # noqa: BLE001
        stats["failed"] += 1
        errors.append({"row": 0, "item": "", "message": "写库失败：%s: %s" % (type(e).__name__, e)})

    if stats["inserted"] == 0 and stats["updated"] == 0 and stats["failed"] == 0:
        # 拉到数据但都是已有的：用户口径同样叫「拉取数据 0 条」
        msg = "拉取数据 0 条（%d 条已是最新）" % stats["unchanged"]
    else:
        msg = ("预览：源 %d 条，新增 %d / 更新 %d / 不变 %d / 失败 %d"
               if dry_run else
               "源 %d 条：新增 %d / 更新 %d / 不变 %d / 失败 %d") % (
                   stats["source_rows"], stats["inserted"], stats["updated"],
                   stats["unchanged"], stats["failed"])
    if truncated:
        msg += "；已按 max_rows=%d 截断" % max_rows
    return {**base, "ok": not errors, "message": msg,
            "truncated": truncated, "stats": stats,
            "errors": errors[:100], "warnings": warnings[:100],
            "error_count": len(errors), "warning_count": len(warnings)}


# ---------------------------------------------------------------- 查询 / 登录
def list_users(q="", limit=500):
    """登录下拉用：只返回启用用户，支持按代码/姓名模糊查。"""
    ensure_table()
    limit = max(1, min(int(limit or 500), 5000))
    conds = ["enabled = 1"]
    params = {"lim": limit}
    q = _s(q)
    if q:
        esc = q.replace("[", "[[]").replace("%", "[%]").replace("_", "[_]")
        conds.append("(user_code LIKE :q OR user_name LIKE :q)")
        params["q"] = "%" + esc + "%"
    with _engine().connect() as c:
        rows = c.execute(text(
            "SELECT TOP (:lim) user_code, user_name, enabled, source, synced_at, updated_at "
            "FROM app_user WHERE %s ORDER BY user_name, user_code" % " AND ".join(conds)),
            params).mappings().all()
    return {"ok": True, "rows": [_row_dict(r) for r in rows], "total": len(rows)}


def login(user_code="", user_name=""):
    """免密登录：按代码优先、姓名兜底定位用户（姓名重名必须传代码）。"""
    code = _s(user_code)
    name = _s(user_name)
    if not code and not name:
        raise ValueError("缺少 user_code 或 user_name")
    ensure_table()
    cols = "user_code, user_name, enabled, source, synced_at, updated_at"
    with _engine().connect() as c:
        row = None
        if code:
            row = c.execute(text(
                "SELECT %s FROM app_user WHERE user_code = :v" % cols),
                {"v": code}).mappings().first()
        if row is None and name:
            hits = c.execute(text(
                "SELECT %s FROM app_user WHERE user_name = :v" % cols),
                {"v": name}).mappings().all()
            if len(hits) > 1:
                raise ValueError("用户名「%s」对应 %d 个用户，请改传用户代码" % (name, len(hits)))
            row = hits[0] if hits else None
    if row is None:
        raise ValueError("用户表中没有「%s」，请先同步 ERP 用户" % (code or name))
    if not bool(row.get("enabled")):
        raise ValueError("用户「%s」已停用" % (row.get("user_name") or row.get("user_code")))
    return {"ok": True, "user": _row_dict(row), "auth": "none",
            "note": "免密登录：仅建立展示身份，不做鉴权、不签发令牌"}
