# -*- coding: utf-8 -*-
"""bom_proc_summary —— 工序统计持久化投影（2026-11-28）。

背景：工作台「工序汇总」原先每次 GET 都从整棵树展开 display_procs，再按宿主
部件名去重；数据不变时属于重复计算。这里把「已经算好的工序汇总」按
(pdf_name, 数据签名) 落库，后端直接读取。签名沿用结构树缓存的
`cad_tree_v7` 签名，保存/重解析改变部件表 updated_at 后自然失效，旧行会被
下一次计算覆盖。

不改变业务口径：写入方仍是 `web_api` 里原来那套 `_proc_items` 计算（按
display_procs 归并），本模块只负责读写，不另造统计算法。
"""
import json

from sqlalchemy import inspect, text
from common.db_common import engine

TABLE = "bom_proc_summary"
_ENSURED = False

_DDL = """
CREATE TABLE bom_proc_summary (
    id BIGINT IDENTITY(1,1) NOT NULL,
    pdf_name NVARCHAR(255) NOT NULL,
    sig NVARCHAR(160) NOT NULL,
    proc_name NVARCHAR(128) NOT NULL,
    row_count INT NOT NULL DEFAULT 0,
    qty DECIMAL(18,4) NOT NULL DEFAULT 0,
    amount DECIMAL(18,2) NOT NULL DEFAULT 0,
    proc_code NVARCHAR(64) NULL,
    mr_code NVARCHAR(64) NULL,
    process_category NVARCHAR(64) NULL,
    related_parts_json NVARCHAR(MAX) NULL,
    updated_at DATETIME2 NOT NULL DEFAULT SYSDATETIME(),
    CONSTRAINT pk_bom_proc_summary PRIMARY KEY (id),
    CONSTRAINT uq_bom_proc_summary UNIQUE (pdf_name, sig, proc_name)
)
"""


def ensure_table():
    """幂等建表；服务进程内只探测一次。"""
    global _ENSURED
    if _ENSURED:
        return True
    try:
        insp = inspect(engine())
        if TABLE not in set(insp.get_table_names()):
            with engine().begin() as c:
                c.execute(text(_DDL))
        else:
            # ★ 2026-11-30：旧表 sig 只有 NVARCHAR(100)，结构树签名实测 101 字符
            #   （28|时间戳|时间戳|行数|字节数|...）→ SQL Server 报「字符串或二进制数据
            #   将在列 sig 中被截断」。这里幂等扩到 160，兼容已建好的库。
            _cols = {str(x.get("name") or ""): x for x in insp.get_columns(TABLE)}
            _sig_len = getattr((_cols.get("sig") or {}).get("type"), "length", None)
            if _sig_len is not None and int(_sig_len) < 160:
                with engine().begin() as c:
                    c.execute(text(
                        "ALTER TABLE " + TABLE +
                        " ALTER COLUMN sig NVARCHAR(160) NOT NULL"))
        with engine().begin() as c:
            if not c.execute(text(
                "SELECT 1 FROM sys.indexes WHERE name='ix_bom_proc_summary_pdf' "
                "AND object_id=OBJECT_ID('" + TABLE + "')")).first():
                c.execute(text(
                    "CREATE INDEX ix_bom_proc_summary_pdf ON " + TABLE +
                    "(pdf_name, sig)"))
        _ENSURED = True
        return True
    except Exception as e:                                       # noqa: BLE001
        print("[bom_proc_summary] ensure_table 失败：%r" % (e,))
        return False


def load(pdf_name: str, sig: str):
    """读取某签名下的工序汇总；无记录返回 None。"""
    if not ensure_table():
        return None
    try:
        with engine().connect() as c:
            rows = c.execute(text(
                "SELECT proc_name, row_count, qty, amount, "
                "proc_code, mr_code, process_category, related_parts_json "
                "FROM " + TABLE + " WHERE pdf_name=:k AND sig=:s "
                "ORDER BY proc_name"), {"k": pdf_name, "s": (sig or "-")}).mappings().all()
    except Exception as e:                                       # noqa: BLE001
        print("[bom_proc_summary] load 失败：%r" % (e,))
        return None
    if not rows:
        return None
    out = {}
    for r in rows:
        try:
            related = json.loads(r.get("related_parts_json") or "[]")
        except Exception:                                        # noqa: BLE001
            related = []
        if not isinstance(related, list):
            related = []
        nm = str(r.get("proc_name") or "").strip() or "未命名工序"
        out[nm] = {
            "name": nm,
            "rows": int(r.get("row_count") or 0),
            "qty": float(r.get("qty") or 0),
            "unit": "次",
            "amount": float(r.get("amount") or 0),
            "proc_code": str(r.get("proc_code") or ""),
            "mr_code": str(r.get("mr_code") or ""),
            "process_category": str(r.get("process_category") or ""),
            "related_parts": [str(x) for x in related],
        }
    return out


def save(pdf_name: str, sig: str, items):
    """用当前签名覆盖该图的工序汇总（items 为 _proc_items dict）。"""
    if not ensure_table():
        return False
    if not items:
        return True
    try:
        with engine().begin() as c:
            c.execute(text("DELETE FROM " + TABLE + " WHERE pdf_name=:k"),
                      {"k": pdf_name})
            for nm, it in items.items():
                c.execute(text(
                    "INSERT INTO " + TABLE + " "
                    "(pdf_name, sig, proc_name, row_count, qty, amount, "
                    " proc_code, mr_code, process_category, related_parts_json) "
                    "VALUES (:k, :s, :n, :rc, :q, :a, :pc, :mc, :cat, :rp)"),
                    {"k": pdf_name, "s": (sig or "-"), "n": str(nm)[:128],
                     "rc": int(it.get("rows") or 0),
                     "q": float(it.get("qty") or 0),
                     "a": float(it.get("amount") or 0),
                     "pc": str(it.get("proc_code") or "")[:64],
                     "mc": str(it.get("mr_code") or "")[:64],
                     "cat": str(it.get("process_category") or "")[:64],
                     "rp": json.dumps(it.get("related_parts") or [],
                                      ensure_ascii=False)})
        return True
    except Exception as e:                                       # noqa: BLE001
        print("[bom_proc_summary] save 失败：%r" % (e,))
        return False
