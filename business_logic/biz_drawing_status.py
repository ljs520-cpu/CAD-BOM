# -*- coding: utf-8 -*-
"""图纸状态机 + 期间费用占比持久化（均以「文件名」为唯一键，落库）。

设计要点：
  · **文件名唯一**：drawing_status 以 pdf_name 作主键（唯一），按文件名读取 / 流转。
  · **状态机**：待BOM确认 → 待基础维护 → 已确认；已确认可回退到「待基础维护」（主数据被改动 / 缺口重现时）。
    只允许合法迁移，非法流转直接拒绝并给出人话提示，避免状态被随意写脏。
  · **期间费用占比**：销售 / 管理 / 财务 三项（+损耗率）按 scope 唯一落库；
    scope='*' 是全局默认值，也可以存某张图纸的专属值（同样以文件名为 key）。

表（幂等建表，已存在则跳过，不影响既有 13 张业务表）：
    drawing_status(pdf_name PK, status, note, updated_at)
    overhead_rate(scope PK, sales_rate, admin_rate, finance_rate, waste_rate, updated_at)
"""
# --- 七区归类（2026-10-15）：真实实现已迁至 business_logic/biz_drawing_status.py ---
import os as _zone_os, sys as _zone_sys
_zone_root = _zone_os.path.dirname(_zone_os.path.dirname(_zone_os.path.abspath(__file__)))
if _zone_root not in _zone_sys.path:
    _zone_sys.path.insert(0, _zone_root)

import datetime as dt

from sqlalchemy import text as _sqltext

from common.db_common import engine
from common.generic_decorator import db_session


# ============ 状态机定义 ============
S_PENDING_BOM = "待BOM确认"
S_PENDING_DATA = "待基础维护"
S_CONFIRMED = "已确认"

STATUS_ALL = (S_PENDING_BOM, S_PENDING_DATA, S_CONFIRMED)

# 允许的迁移路径（有限状态机，单向推进 + 一处回退）
TRANSITIONS = {
    S_PENDING_BOM: (S_PENDING_DATA,),
    S_PENDING_DATA: (S_CONFIRMED,),
    S_CONFIRMED:    (S_PENDING_DATA,),     # 主数据被改坏 / 缺口重现 → 退回补全
}

# 默认占比（库里没有时的兜底，与引擎 get_overhead 口径一致：0.1 / 0.05 / 0.05 / 0.03）
DEFAULT_RATE = {"sales_rate": 0.10, "admin_rate": 0.05,
                "finance_rate": 0.05, "waste_rate": 0.03}


_DDL = {
    "drawing_status": (
        "CREATE TABLE drawing_status ("
        " pdf_name NVARCHAR(255) NOT NULL PRIMARY KEY,"
        " status NVARCHAR(32) NOT NULL,"
        " note NVARCHAR(500) NULL,"
        " updated_at DATETIME NULL)"
    ),
    "overhead_rate": (
        "CREATE TABLE overhead_rate ("
        " scope NVARCHAR(255) NOT NULL PRIMARY KEY,"
        " sales_rate DECIMAL(9,6) NOT NULL,"
        " admin_rate DECIMAL(9,6) NOT NULL,"
        " finance_rate DECIMAL(9,6) NOT NULL,"
        " waste_rate DECIMAL(9,6) NOT NULL,"
        " updated_at DATETIME NULL)"
    ),
    # 分项综合损耗率：按材料键(match_key) 单独维护，覆盖全局 waste_rate。
    # 基础数据页可直接 CRUD 这张表 —— 「综合损耗率」不再只有全局一个数。
    "material_waste_rate": (
        "CREATE TABLE material_waste_rate ("
        " match_key NVARCHAR(255) NOT NULL PRIMARY KEY,"
        " waste_rate DECIMAL(9,6) NOT NULL,"
        " note NVARCHAR(500) NULL,"
        " updated_at DATETIME NULL)"
    ),
}


def ensure_tables():
    """幂等建表：库里已有则跳过。失败静默（不至于拖垮整个服务启动）。"""
    try:
        from sqlalchemy import inspect as _sa_inspect
        insp = _sa_inspect(engine())
        exist = set(insp.get_table_names())

        @db_session(begin=True)
        def _run(conn=None):
            for name, ddl in _DDL.items():
                if name not in exist:
                    conn.execute(_sqltext(ddl))

        _run()
        return True
    except Exception:                                            # noqa: BLE001
        return False


# ============ 安全 upsert（本文件三张表共用的唯一写法） ============
def _is_dup_key(exc):
    """异常是不是「主键冲突」（SQL Server 2627 / 文案「重复键」）。"""
    s = str(exc)
    return "2627" in s or "重复键" in s or "duplicate key" in s.lower()


def _safe_upsert(conn, update_sql, insert_sql, params):
    """先 UPDATE，影响 0 行才 INSERT；INSERT 撞上主键（并发）再补一次 UPDATE。

    ★ 2026-10-30 用户实报「全局损耗率保存失败：违反了 PRIMARY KEY 约束 PK_overhead_rate，
      重复键值为 (*)」：原写法是「先 SELECT 查在不在 → 在就 UPDATE、不在就 INSERT」。
      同一个保存被连点两次（或两处入口写同一条 scope='*'）时，两个请求都读到「不存在」，
      于是双双 INSERT，后到的那条撞主键报错 —— 而值其实已经被前一条写进去了，
      界面显示「保存失败」、实际却已生效，是最让人困惑的一类 bug。
      UPDATE 命中 0 行才 INSERT，把「查 + 判 + 改」并成一次往返；真撞上键说明别人刚插完，
      补一次 UPDATE 即以本次值为准（实测冲突后同一事务仍可继续执行，无需换连接）。
    """
    if conn.execute(_sqltext(update_sql), params).rowcount:
        return
    try:
        conn.execute(_sqltext(insert_sql), params)
    except Exception as exc:                                       # noqa: BLE001
        if not _is_dup_key(exc):
            raise
        conn.execute(_sqltext(update_sql), params)


# ============ 图纸状态（文件名唯一） ============
def can_transit(frm, to):
    return to in TRANSITIONS.get(frm, ())


def get_status(pdf_name):
    """读某张图纸的状态；未登记时视为「待BOM确认」。"""
    return get_status_many([pdf_name]).get(pdf_name, S_PENDING_BOM)


@db_session(begin=False)
def get_status_many(pdf_names, conn=None):
    """批量读状态（避免列表页 N 次查询）。"""
    out = {}
    names = [n for n in pdf_names if n]
    if not names:
        return out
    try:
        rows = conn.execute(_sqltext(
            "SELECT pdf_name, status FROM drawing_status")).all()
        for r in rows:
            out[r[0]] = r[1]
    except Exception:                                            # noqa: BLE001
        pass
    return {n: out.get(n, S_PENDING_BOM) for n in names}


@db_session(begin=True)
def set_status(pdf_name, new_status, note="", force=False, conn=None):
    """流转状态。非法迁移抛 ValueError（除非 force）。返回 (旧状态, 新状态)。"""
    if new_status not in STATUS_ALL:
        raise ValueError(f"未知状态：{new_status}（可用：{' / '.join(STATUS_ALL)}）")
    old = _read_status(conn, pdf_name) or S_PENDING_BOM
    if old != new_status and not force and not can_transit(old, new_status):
        raise ValueError(
            f"不能从「{old}」直接流转到「{new_status}」，允许的下一步："
            + (" / ".join(TRANSITIONS.get(old, ())) or "（已终态）"))
    now = dt.datetime.now()
    _safe_upsert(
        conn,
        "UPDATE drawing_status SET status=:s, note=:n, updated_at=:t WHERE pdf_name=:k",
        "INSERT INTO drawing_status (pdf_name, status, note, updated_at) "
        "VALUES (:k, :s, :n, :t)",
        {"s": new_status, "n": note, "t": now, "k": pdf_name})
    return old, new_status


def _read_status(conn, pdf_name):
    try:
        r = conn.execute(_sqltext(
            "SELECT status FROM drawing_status WHERE pdf_name=:k"), {"k": pdf_name}).first()
        return r[0] if r else None
    except Exception:                                            # noqa: BLE001
        return None


@db_session(begin=False)
def list_all_status(conn=None):
    try:
        rows = conn.execute(_sqltext(
            "SELECT pdf_name, status, note, updated_at FROM drawing_status")).all()
        return [{"pdf_name": r[0], "status": r[1], "note": r[2] or "",
                 "updated_at": str(r[3] or "")} for r in rows]
    except Exception:                                            # noqa: BLE001
        return []


# ============ 期间费用占比（三项，落库） ============
@db_session(begin=False)
def get_rate(scope="*", conn=None):
    """读占比；没有则用内置默认值（不写库）。"""
    try:
        r = conn.execute(_sqltext(
            "SELECT sales_rate, admin_rate, finance_rate, waste_rate "
            "FROM overhead_rate WHERE scope=:s"), {"s": scope}).first()
    except Exception:                                            # noqa: BLE001
        return dict(DEFAULT_RATE)
    if not r:
        return dict(DEFAULT_RATE)
    return {"sales_rate": float(r[0]), "admin_rate": float(r[1]),
            "finance_rate": float(r[2]), "waste_rate": float(r[3])}


@db_session(begin=True)
def save_rate(scope, sales_rate, admin_rate, finance_rate, waste_rate, conn=None):
    """写入占比（按 scope 唯一 upsert）。返回落库后的值。"""
    vals = {"s": scope, "a": float(sales_rate), "b": float(admin_rate),
            "c": float(finance_rate), "d": float(waste_rate), "t": dt.datetime.now()}
    try:
        _safe_upsert(
            conn,
            "UPDATE overhead_rate SET sales_rate=:a, admin_rate=:b, finance_rate=:c, "
            "waste_rate=:d, updated_at=:t WHERE scope=:s",
            "INSERT INTO overhead_rate (scope, sales_rate, admin_rate, finance_rate, "
            "waste_rate, updated_at) VALUES (:s, :a, :b, :c, :d, :t)", vals)
    except Exception as exc:                                       # noqa: BLE001
        raise RuntimeError(f"写入 overhead_rate 失败（表是否已建？）：{exc}") from exc
    return {"sales_rate": float(sales_rate), "admin_rate": float(admin_rate),
            "finance_rate": float(finance_rate), "waste_rate": float(waste_rate)}


# ============ 分项综合损耗率（按材料键，2026-10-06） ============
@db_session(begin=False)
def get_waste_rates(conn=None):
    """读全部分项损耗率 → {match_key: rate}。表还没建/读失败返回空 dict（不阻断）。"""
    try:
        rows = conn.execute(_sqltext(
            "SELECT match_key, waste_rate FROM material_waste_rate")).all()
    except Exception:                                            # noqa: BLE001
        return {}
    return {str(r[0]): float(r[1]) for r in rows if r[0]}


@db_session(begin=True)
def save_waste_rate(match_key, waste_rate, note="", conn=None):
    """写/改一条分项损耗率（按 match_key upsert）。"""
    key = str(match_key or "").strip()
    if not key:
        raise ValueError("match_key 不能为空")
    vals = {"k": key, "w": float(waste_rate), "n": note or "",
            "t": dt.datetime.now()}
    try:
        _safe_upsert(
            conn,
            "UPDATE material_waste_rate SET waste_rate=:w, note=:n, updated_at=:t "
            "WHERE match_key=:k",
            "INSERT INTO material_waste_rate (match_key, waste_rate, note, updated_at) "
            "VALUES (:k, :w, :n, :t)", vals)
    except Exception as exc:                                       # noqa: BLE001
        raise RuntimeError(f"写入 material_waste_rate 失败（表是否已建？）：{exc}") from exc
    return {"match_key": key, "waste_rate": float(waste_rate)}


@db_session(begin=True)
def delete_waste_rate(match_key, conn=None):
    """删一条分项损耗率；删了就回落到全局 waste_rate。"""
    key = str(match_key or "").strip()
    if not key:
        return 0
    r = conn.execute(_sqltext(
        "DELETE FROM material_waste_rate WHERE match_key=:k"), {"k": key})
    return int(getattr(r, "rowcount", 0) or 0)


if __name__ == "__main__":
    print("ensure_tables:", ensure_tables())
    print("all status:", list_all_status())
    print("global rate:", get_rate())
