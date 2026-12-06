# -*- coding: utf-8 -*-
"""缺口补齐记录（2026-11-25）。

用户口径「补缺口也要有记录」：每次确认保存，把**谁、什么时候、哪张图纸、
哪些物料行的哪些字段从什么改成什么、哪些物料单价从多少改成多少**落到
gap_fill_log；失败也记，error_msg 保留原因。查询走同一张表，前端在
「补缺口记录」里按时间倒序展示。

为什么单独建表，不塞 operation_log：
  · operation_log.description 只有 512 字符，31 行 × 79 项装不下；
  · 字段级 old/new 需要结构化保存，后续审计/回溯要能按图纸筛。
"""
import json
from datetime import datetime

from sqlalchemy import text

from common import master_crud as _mc

_TABLE_READY = False
_MAX_DETAIL = 120000


def _engine():
    return _mc.engine(_mc.local_url())


def ensure_table():
    global _TABLE_READY
    if _TABLE_READY:
        return
    with _engine().connect() as c:
        c.execute(text("""
            IF OBJECT_ID('dbo.gap_fill_log', 'U') IS NULL
            BEGIN
                CREATE TABLE dbo.gap_fill_log (
                    id BIGINT IDENTITY(1,1) PRIMARY KEY,
                    op_time DATETIME2 NOT NULL DEFAULT GETDATE(),
                    user_name NVARCHAR(64) NULL,
                    pdf_name NVARCHAR(256) NULL,
                    row_count INT NULL,
                    field_count INT NULL,
                    price_count INT NULL,
                    success BIT NULL,
                    detail NVARCHAR(MAX) NULL,
                    error_msg NVARCHAR(1000) NULL
                )
            END
            IF OBJECT_ID('dbo.gap_fill_log', 'U') IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM sys.indexes
                               WHERE name = 'IX_gap_fill_log_pdf_time'
                                 AND object_id = OBJECT_ID('dbo.gap_fill_log'))
            BEGIN
                CREATE INDEX IX_gap_fill_log_pdf_time
                    ON dbo.gap_fill_log (pdf_name, op_time DESC);
            END
        """))
        c.commit()
    _TABLE_READY = True


def record(pdf_name, body=None):
    """写一条补缺口记录；body 由前端 confirmGapFix 组装。"""
    body = body or {}
    rows = body.get("rows") or []
    prices = body.get("prices") or []
    # 计数统一由后端按明细统计，不信任前端传的 fields / price_count（前端只负责渲染）。
    fields = sum(len(x.get("fields") or []) for x in rows)
    price_n = len(prices)
    detail = {
        "rows": rows,
        "prices": prices,
    }
    raw = json.dumps(detail, ensure_ascii=False, default=str)
    if len(raw) > _MAX_DETAIL:
        raw = raw[:_MAX_DETAIL - 20] + "…(已截断)"
    by = str(body.get("by") or "anonymous")[:64]
    err = str(body.get("error") or "")[:1000] or None
    success = bool(body.get("success", True))
    # 有些补缺口只改单价，没有字段修改；这时行数要按单价命中到的 BOM 行统计，
    # 不能因为 rows 为空就记 0 行 —— 用户要看到“哪几行受影响”。
    row_ids = set(str(x.get("rid") or "") for x in rows if x.get("rid"))
    for p in prices:
        for rr in (p.get("rows") or []):
            if rr.get("rid"):
                row_ids.add(str(rr.get("rid")))
    row_count = len(row_ids)
    ensure_table()
    with _engine().connect() as c:
        c.execute(text("""
            INSERT INTO dbo.gap_fill_log
                (user_name, pdf_name, row_count, field_count, price_count,
                 success, detail, error_msg)
            VALUES
                (:user_name, :pdf_name, :row_count, :field_count, :price_count,
                 :success, :detail, :error_msg)
        """), {
            "user_name": by,
            "pdf_name": str(pdf_name or "")[:256],
            "row_count": row_count,
            "field_count": fields,
            "price_count": price_n,
            "success": 1 if success else 0,
            "detail": raw,
            "error_msg": err,
        })
        c.commit()
    return {"ok": True, "rows": row_count, "fields": fields, "prices": price_n}


def list_records(pdf_name, limit=20):
    ensure_table()
    limit = max(1, min(int(limit or 20), 100))
    with _engine().connect() as c:
        res = c.execute(text("""
            SELECT TOP (:lim) id, op_time, user_name, pdf_name,
                   row_count, field_count, price_count, success, detail, error_msg
            FROM dbo.gap_fill_log
            WHERE pdf_name = :k
            ORDER BY op_time DESC, id DESC
        """), {"lim": limit, "k": str(pdf_name or "")}).mappings().all()
    out = []
    for r in res:
        d = dict(r)
        if isinstance(d.get("op_time"), datetime):
            d["op_time"] = d["op_time"].strftime("%Y-%m-%d %H:%M:%S")
        try:
            d["detail"] = json.loads(d.get("detail") or "{}")
        except Exception:
            d["detail"] = {"rows": [], "prices": []}
        d["success"] = bool(d.get("success"))
        out.append(d)
    return {"ok": True, "rows": out}
