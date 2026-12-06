# -*- coding: utf-8 -*-
"""从**运行中的实际数据库**导出权威建表脚本（SQL Server / T-SQL）。

为什么以线上库为准，而不是手写 DDL：
  · 项目里 DDL 有多个来源（common/db_seed.py 的 schema_sql('mssql')、engine_bom.py /
    biz_parse_persist.py / biz_drawing_status.py / biz_cost_quote / biz_bom_sheet_export /
    web_api.py 的自建片段），实测已发现 cad_parse_parts 的 NVARCHAR↔VARCHAR 漂移、
    drawing_master 缺 revision 列。
  · 还存在一张代码里根本没有 CREATE TABLE 的表（drawing_spec）—— 只在运行库里存在。
  所以部署脚本的唯一权威来源 = 线上库实际结构（scripted DDL 可复现）。

导出内容：
  1) 每张表的 CREATE TABLE（列/类型/可空/默认值/主键/唯一约束），保持库里的原样；
  2) 索引（PK/UQ 之外的非聚集索引）；
  3) 表/列注释（extended properties）—— 本项目没用，可留空；
  4) 结尾附带「代码来源映射」注释，说明每张表由谁创建/维护。

用法：
    python deploy/tools/export_schema_from_db.py --out deploy/sql/01_create_tables.sql
    （默认读 config_app.json 的 db 配置；可用 --url 覆盖）
"""
from __future__ import annotations

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# 表 → 维护方（注释用；来源 = 代码里 CREATE TABLE 的位置）
OWNER = {
    "material_master": "common/db_seed.py (schema_sql)",
    "unit_conversion": "common/db_seed.py (schema_sql)",
    "routing_master": "common/db_seed.py (schema_sql)",
    "routing_detail": "common/db_seed.py (schema_sql)",
    "material_density": "common/db_seed.py (schema_sql)",
    "unit_alias": "common/db_seed.py (schema_sql)",
    "cad_parse_result": "common/db_seed.py (schema_sql)",
    "cad_parse_parts": "common/db_seed.py + backend/engine_bom.py (自建补缺)",
    "drawing_master": "common/db_seed.py + backend/engine_bom.py (自建补缺)",
    "drawing_content_index": "backend/dal/biz_parse_persist.py (自建)",
    "drawing_frame_meta": "backend/dal/biz_parse_persist.py (自建)",
    "model3d_result": "backend/dal/biz_parse_persist.py (自建)",
    "app_cache": "backend/dal/biz_parse_persist.py (自建)",
    "drawing_status": "business_logic/biz_drawing_status.py (自建)",
    "overhead_rate": "business_logic/biz_drawing_status.py (自建)",
    "material_waste_rate": "business_logic/biz_drawing_status.py (自建)",
    "quote_result": "business_logic/biz_cost_quote.py (自建)",
    "quote_result_part": "business_logic/biz_cost_quote.py (自建)",
    "bom_tree": "business_logic/biz_bom_sheet_export.py (自建)",
    "vlm_model_config": "backend/web_api.py (自建)",
    "drawing_spec": "⚠ 代码内无 CREATE TABLE（仅运行库存在，历史遗留）",
}

SKIP = {"sys", "sysdiagrams"}


def get_engine(url: str | None):
    if url:
        from sqlalchemy import create_engine
        return create_engine(url)
    from common.db_common import engine
    return engine()


def q(conn, sql: str, **kw):
    return conn.execute(__import__("sqlalchemy").text(sql), kw or None).all()


def _unique_constraints(conn, table: str) -> list[dict]:
    """从 sys.indexes 读唯一约束（MSSQL 驱动的 get_unique_constraints 未实现）。"""
    from sqlalchemy import text
    rows = conn.execute(text("""
        SELECT i.name AS idx_name, c.name AS col_name, ic.key_ordinal
        FROM sys.indexes i
        JOIN sys.index_columns ic
          ON ic.object_id = i.object_id AND ic.index_id = i.index_id
        JOIN sys.columns c
          ON c.object_id = ic.object_id AND c.column_id = ic.column_id
        WHERE i.is_unique_constraint = 1
          AND i.object_id = OBJECT_ID(:t)
        ORDER BY i.name, ic.key_ordinal
    """), {"t": table}).all()
    grouped: dict[str, list[str]] = {}
    for r in rows:
        grouped.setdefault(r[0], []).append(r[1])
    return [{"name": k, "column_names": v} for k, v in grouped.items()]


def _columns_raw(conn, table: str) -> list[dict]:
    """直查 INFORMATION_SCHEMA 拿**原始类型**（SQLAlchemy 反射给的 type 串带 COLLATE 双引号，
    不是可直接执行的 T-SQL；且会丢 NVARCHAR 长度。故这里自己拼类型串）。"""
    from sqlalchemy import text
    rows = conn.execute(text("""
        SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, NUMERIC_PRECISION,
               NUMERIC_SCALE, IS_NULLABLE, COLUMN_DEFAULT, COLLATION_NAME,
               COLUMNPROPERTY(OBJECT_ID(:t), COLUMN_NAME, 'IsIdentity') AS IS_IDENTITY
        FROM INFORMATION_SCHEMA.COLUMNS
        WHERE TABLE_NAME = :t
        ORDER BY ORDINAL_POSITION
    """), {"t": table}).all()
    out = []
    for r in rows:
        (name, dtype, maxlen, prec, scale, nullable, default, coll, is_identity) = r
        # 组装类型
        if dtype in ("nvarchar", "nchar") and maxlen in (None, -1):
            t = "%s(MAX)" % dtype.upper()
        elif dtype in ("nvarchar", "nchar"):
            t = "%s(%d)" % (dtype.upper(), maxlen)
        elif dtype in ("varchar", "char", "varbinary", "binary"):
            t = "%s(%d)" % (dtype.upper(), maxlen) if maxlen else dtype.upper()
        elif dtype in ("decimal", "numeric"):
            t = "%s(%d,%d)" % (dtype.upper(), prec, scale)
        elif dtype == "datetime2":
            t = "DATETIME2(%d)" % (scale if scale is not None else 7)
        else:
            t = dtype.upper()
        out.append({
            "name": name,
            "type": t,
            "identity": bool(is_identity),
            "nullable": str(nullable).upper() == "YES",
            "default": default,
            "collation": coll,
        })
    return out


def export(url: str | None) -> str:
    from sqlalchemy import inspect

    eng = get_engine(url)
    insp = inspect(eng)
    tables = [t for t in sorted(insp.get_table_names()) if t.lower() not in SKIP]

    out: list[str] = []
    out.append("-- ===========================================================================")
    out.append("-- CAD->BOM 家具算价系统 · SQL Server 建库建表脚本")
    out.append("-- ---------------------------------------------------------------------------")
    out.append("-- 生成方式 : deploy/tools/export_schema_from_db.py（从运行库实际结构导出）")
    out.append("-- 数据库   : SQL Server（ODBC Driver 18 / mssql+pyodbc）")
    out.append("-- 表数量   : %d" % len(tables))
    out.append("-- 幂等     : 所有 CREATE TABLE 前带 IF OBJECT_ID(...) IS NULL 判存，可重复执行")
    out.append("-- 执行方式 : sqlcmd -S <host> -d <db> -E -i 01_create_tables.sql")
    out.append("--           或 SSMS 里整份粘贴执行")
    out.append("--")
    out.append("-- 维护方对照（每张表由哪段代码负责建表/补列）：")
    for t in tables:
        out.append("--   %-24s %s" % (t, OWNER.get(t, "（未登记）")))
    out.append("-- ===========================================================================")
    out.append("")
    out.append("SET XACT_ABORT ON;")
    out.append("GO")
    out.append("")

    with eng.connect() as conn:
        for t in tables:
            cols = _columns_raw(conn, t)
            pk = insp.get_pk_constraint(t) or {}
            uqs = _unique_constraints(conn, t)
            cmt = insp.get_table_comment(t) or {}

            body: list[str] = []
            body.append("IF OBJECT_ID(N'dbo.%s', N'U') IS NULL" % t)
            body.append("CREATE TABLE dbo.%s (" % t)

            parts: list[str] = []
            for c in cols:
                seg = "    %s %s" % (c["name"], c["type"])
                if c.get("identity"):
                    seg += " IDENTITY(1,1)"
                if not c["nullable"]:
                    seg += " NOT NULL"
                default = c.get("default")
                if default is not None:
                    seg += " DEFAULT %s" % default
                parts.append(seg)

            pkc = pk.get("constrained_columns") or []
            if pkc:
                parts.append("    CONSTRAINT PK_%s PRIMARY KEY (%s)" % (t, ", ".join(pkc)))
            for uq in uqs:
                cols_uq = uq.get("column_names") or []
                if cols_uq:
                    parts.append("    CONSTRAINT UQ_%s_%s UNIQUE (%s)"
                                 % (t, uq.get("name", "u"), ", ".join(cols_uq)))
            body.append(",\n".join(parts))
            body.append(");")
            body.append("GO")

            if cmt.get("text"):
                body.append("EXEC sp_addextendedproperty @name = N'MS_Description', "
                            "@value = N'%s', @level0type = N'SCHEMA', @level0name = N'dbo', "
                            "@level1type = N'TABLE', @level1name = N'%s';" % (cmt["text"], t))
                body.append("GO")

            # 非聚集索引
            for idx in insp.get_indexes(t):
                if idx.get("unique"):
                    continue
                colsx = ", ".join(idx.get("column_names") or [])
                if not colsx:
                    continue
                body.append("CREATE INDEX IX_%s_%s ON dbo.%s (%s);"
                            % (t, idx.get("name", "x"), t, colsx))
                body.append("GO")

            out.append("-- " + "-" * 73)
            out.append("-- 表: %s   （维护方: %s）" % (t, OWNER.get(t, "未登记")))
            out.append("-- " + "-" * 73)
            out.extend(body)
            out.append("")

    out.append("-- ===========================================================================")
    out.append("-- 全部建表完成。基础数据（物料/换算/工艺/单位别名等）请另跑：")
    out.append("--     python -m common.db_seed      （幂等 upsert，见 deploy/README.md）")
    out.append("-- ===========================================================================")
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=None, help="覆盖数据库 URL（默认读 config_app.json）")
    ap.add_argument("--out", default=os.path.join(ROOT, "deploy", "sql", "01_create_tables.sql"))
    a = ap.parse_args()
    sql = export(a.url)
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as f:
        f.write(sql)
    print("[导出] %s  (%d 字符)" % (a.out, len(sql)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
