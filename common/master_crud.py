# -*- coding: utf-8 -*-
"""common/master_crud —— 主数据同步骨架 **唯一实现**（2026-10-30 收敛）。

背景：ERP 主数据同步（物料/工序/用户/产品类别/确认项…）在每个 biz_*.py 里
复制了一份几乎相同的骨架：_local_url / _erp_cfg / _engine / _api_cfg /
_fetch_from_api / ensure_table / _local_count / _existing / _empty_stats。
用 difflib 实测：`_empty_stats` 4 份逐字相同、`_local_url`/`_erp_cfg` 4 份一致、
`_local_count` 仅表名不同、`ensure_table` 仅表名/DDL 不同 —— 改 ERP 接口
或表结构时，改一处忘其余几处就静默分叉（biz_user._api_cfg 已分叉到 51%）。

本模块把这些**模式**收拢为参数化实现；各 biz_*.py 保留同名薄封装
（对外接口不变），只传各自的表名/DDL/别名，**零行为变化**。

约定：
· 所有函数不碰任何业务常量，表名/DDL/配置段名由调用方传入；
· `_engine` 的缓存字典与 `_READY` 集合由调用方持有（模块级），函数接收。
"""
from __future__ import annotations

import os
import threading

#: 进程级共享引擎池（``cache=None`` 的调用方共用；按连接串分键，本地库/ERP 库天然隔离）
_SHARED_ENGINES: dict = {}
_SHARED_LOCK = threading.RLock()

#: 诊断开关（默认关闭）：置 1 时 ``cache=None`` 还原为旧行为（每次新建空字典）。
#: 只用于 T1.2 的 A/B 对比——证明共享池到底省了多少重登录开销，别在生产常开。
_NO_SHARED = os.environ.get("CAD_BOM_NO_SHARED_ENGINE") == "1"


# ---------------------------------------------------------------- 基础
def local_url():
    """本地库连接串（与主连接池同源）。"""
    from common.db_common import db_url
    return db_url()


def erp_cfg():
    """ERP 连接配置（erp 段）；读取失败返回 {}，不阻断。"""
    try:
        from common.app_config import erp_settings_dict
        return erp_settings_dict()
    except Exception:                                                # noqa: BLE001
        return {}


def engine(url=None, cache=None, url_fn=None):
    """按连接串缓存 engine（只读 ERP/本地同步用，与主连接池互不影响）。

    ★ 2026-11-13（P1 T1.2）：``cache=None`` 时改用**进程级共享池**，不再每次调用
      新建一个空 dict —— 后者等于每次 ``create_engine`` 一个新连接池且永不释放。
      实测 ``web_api.py`` 有 9 处 ``engine(cache={})``，即每个请求都新建一个池，
      这是「同一连接串存在 N 份 engine」的最坏形态（连接泄漏 + 首次连接开销重复付）。

    传入 ``cache`` 的调用方（11 个主数据模块各自的 ``_ENGINES``）保持原语义：用它的
    字典缓存，不被强行合并 —— 合并会把多个池收敛成一个，池容量随之下降，需按方案
    2.5「引擎共享后连接池参数不当」逐模块复核后再迁移。
    """
    url = str(url or (url_fn() if url_fn else local_url()))
    if cache is None:
        cache = {} if _NO_SHARED else _SHARED_ENGINES
    hit = cache.get(url)
    if hit is not None:
        return hit
    with _SHARED_LOCK:
        hit = cache.get(url)          # 双检：并发下只让一个线程建池
        if hit is not None:
            return hit
        from sqlalchemy import create_engine
        cache[url] = create_engine(url, pool_pre_ping=True)
        return cache[url]


def shared_engine_ids() -> dict:
    """诊断：共享池里每个连接串对应的 engine id（核对「同一连接串只有一份」用）。"""
    return {u: id(e) for u, e in list(_SHARED_ENGINES.items())}


def reset_shared_engines(dispose: bool = False) -> int:
    """清空共享池（主数据换代 / 测试隔离用）；``dispose=True`` 同时释放连接。"""
    with _SHARED_LOCK:
        n = len(_SHARED_ENGINES)
        if dispose:
            for e in _SHARED_ENGINES.values():
                try:
                    e.dispose()
                except Exception as _de:                         # noqa: BLE001
                    print(f"[共享池] dispose 跳过（{type(_de).__name__}: {_de}）")
        _SHARED_ENGINES.clear()
        return n


# ---------------------------------------------------------------- sfapi
def api_cfg(kind=None, inherit=True, extra_inherit=()):
    """sfapi 接口配置：`erp_api_<kind>` 段 + 继承 `erp_api` 段的账号/密码/base_url。

    kind 为 None 时只取 erp_api 段（用户等无独立段的接口）。
    extra_inherit：额外要继承的字段（保留给老调用方，username 已默认继承）。
    读取失败返回 {}，不阻断 SQL 回落。
    """
    try:
        from common.app_config import erp_api_settings_dict
        base = erp_api_settings_dict() or {}
    except Exception:                                                # noqa: BLE001
        return {}
    if not kind:
        try:
            from common import app_config as _ac0
            if not _ac0.api_section_enabled("erp_api"):
                base = dict(base)
                base["base_url"] = ""
                base["__api_disabled__"] = "接口已禁用：erp_api"
        except Exception:                                            # noqa: BLE001
            pass
        return base
    try:
        from common import app_config as _ac
        getter_name = "erp_api_%s_settings_dict" % kind
        getter = getattr(_ac, getter_name, None)
        own = dict(getter() or {}) if getter else {}
    except Exception:                                                # noqa: BLE001
        own = {}
    if not inherit:
        return own
    cfg = dict(base)
    cfg.update(own)
    # ★ 2026-11-05：账号也要继承 —— 各子段默认 username=""，合并后会把 erp_api 的
    #   账号抹掉；取数接口（BaseFormInter/GetData）不校验认证所以一直没暴露，
    #   写接口（/sfapi/action）直接 401。这里只补空值，子段自带账号时优先用子段。
    if not cfg.get("username"):
        cfg["username"] = base.get("username") or ""
    if not cfg.get("password"):
        cfg["password"] = base.get("password") or ""
    if not cfg.get("base_url"):
        cfg["base_url"] = base.get("base_url") or ""
    for k in extra_inherit:
        if not cfg.get(k):
            cfg[k] = base.get(k) or ""
    # ★ 2026-11-30（用户「接口支持禁用和启用，默认启用」）：
    #   禁用的是**该段接口源**，不是把地址删掉。读接口看到 base_url 为空会按既有
    #   契约回落 SQL；写接口没有 SQL 回落，调用时会明确报未配置。
    try:
        from common import app_config as _ac2
        if not _ac2.api_section_enabled("erp_api_%s" % kind):
            cfg["base_url"] = ""
            cfg["__api_disabled__"] = "接口已禁用：erp_api_%s" % kind
    except Exception:                                                # noqa: BLE001
        pass
    return cfg


def fetch_from_api(cfg):
    """从数夫 sfapi 取主数据（rows 键已小写，由各模块别名表统一归一）。

    返回 (rows, api_result)；失败抛 RuntimeError。
    """
    if isinstance(cfg, dict) and cfg.get("__api_disabled__"):
        raise RuntimeError(str(cfg.get("__api_disabled__")))
    from common import sfapi_client
    res = sfapi_client.get_form_inter_data(
        form_code=cfg.get("form_code"), inter_code=cfg.get("inter_code"),
        return_fields=cfg.get("return_fields"), oth_where=cfg.get("oth_where"),
        order=cfg.get("order"), if_open_custom_fld=cfg.get("if_open_custom_fld"),
        f_user_code=cfg.get("f_user_code"), f_user_name=cfg.get("f_user_name"))
    if not res.get("ok"):
        raise RuntimeError(res.get("message") or "sfapi 取数失败")
    return res.get("rows") or [], res


# ---------------------------------------------------------------- 表 / 统计
def ensure_table(table, ddl_sql, engine_factory=None, ready=None,
                 label="", alter_sql=None, alter_when_missing_col=None,
                 eng=None):
    """幂等建表（失败抛异常，由 API 翻译成 500）。

    engine_factory：返回 engine 的可调用对象（默认取 engine(url_fn=local_url)）；
    ready：模块级已建表缓存集合（set）；
    eng：直接传入 engine（与 engine_factory 二选一，biz_confirm 用）；
    alter_sql：老库补列语句（可选，仅表存在时执行一次）；
    alter_when_missing_col：(col, sql) —— 老表缺该列才执行补列 SQL
    （如 goods_sort 的 fgoodstype，2026-10-29 客户库先建表后加列）。
    """
    from sqlalchemy import text
    eng = eng or (engine_factory() if engine_factory else engine(url_fn=local_url))
    key = str(eng.url)
    if ready is not None and key in ready:
        return True
    with eng.begin() as c:
        exists = c.execute(text(
            "SELECT 1 FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_TYPE='BASE TABLE' AND TABLE_NAME=:t"), {"t": table}).first()
        if not exists:
            c.execute(text(ddl_sql))
            if label:
                print("[%s] 库内缺少 %s → 已自动建表" % (label, table))
        elif alter_sql:
            c.execute(text(alter_sql))
        elif alter_when_missing_col:
            col, col_sql = alter_when_missing_col
            has_col = c.execute(text(
                "SELECT 1 FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_NAME=:t AND COLUMN_NAME=:col"),
                {"t": table, "col": col}).first() is not None
            if not has_col:
                c.execute(text(col_sql))
                if label:
                    print("[%s] %s 缺 %s 列 → 已自动补列" % (label, table, col))
    if ready is not None:
        ready.add(key)
    return True


def local_count(table, engine_factory=None):
    """本地表现有行数（决定是否值得真的去打 ERP）。"""
    from sqlalchemy import text
    eng = engine_factory() if engine_factory else engine(url_fn=local_url)
    with eng.connect() as c:
        return int(c.execute(
            text("SELECT COUNT(*) FROM %s" % table)).scalar() or 0)


def existing(conn, table, cols, key_col, key_fn=None):
    """读本地表现有行 → {key: row}（键小写；key_fn 自定义键转换）。"""
    from sqlalchemy import text
    sql = "SELECT %s FROM %s" % (", ".join(cols), table)
    rows = conn.execute(text(sql)).mappings().all()
    out = {}
    for r in rows:
        k = str(r.get(key_col) or "").lower()
        if k and key_fn:
            k = key_fn(k, r)
        if k:
            out.setdefault(k, dict(r))
    return out


def empty_stats():
    """同步统计骨架（各模块统一的返回结构）。"""
    return {"total": 0, "source_rows": 0, "inserted": 0, "updated": 0,
            "unchanged": 0, "skipped": 0, "failed": 0}


def s(v):
    """None → 空串；bool → 1/0；其余 strip。"""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    return str(v).strip()


def fit(v, n):
    return s(v)[:n]


def pick(d, keys):
    """按别名顺序取第一个有值的字段（d 的键已小写去空白）。"""
    for k in keys:
        if k in d and d[k] is not None and s(d[k]) != "":
            return d[k]
    return None


def num(v):
    """转数值；空/非数 → None。"""
    if v is None or s(v) == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None
