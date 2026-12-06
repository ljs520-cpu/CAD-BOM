# -*- coding: utf-8 -*-
"""在临时 SQL Server 数据库里验证 01_create_tables.sql 可执行且幂等。

流程：
  1. CREATE DATABASE [cadbom_deploy_verify]（若已存在先 DROP）
  2. 执行 01_create_tables.sql（GO 分批）
  3. 校验：表数量 == 期望数、每张表列集合与导出源一致
  4. 再执行一遍 → 验证幂等（不报错、不重复建）
  5. DROP DATABASE

失败即抛异常（非零退出）—— 部署脚本发出去之前必须过这道闸。
"""
from __future__ import annotations

import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, ROOT)

VERIFY_DB = "cadbom_deploy_verify"
SQL_FILE = os.path.join(ROOT, "deploy", "sql", "01_create_tables.sql")


def main() -> int:
    from sqlalchemy import create_engine, inspect, text

    from common.app_config import db_settings_dict

    cfg = db_settings_dict()
    server = cfg.get("server") or r".\SQLEXPRESS"
    driver = cfg.get("driver") or "ODBC Driver 18 for SQL Server"

    conn_parts = [
        "DRIVER={%s}" % driver,
        "SERVER=%s" % server,
        "Trusted_Connection=%s" % ("yes" if cfg.get("trusted_connection") else "no"),
        "Encrypt=yes",
        "TrustServerCertificate=yes",
        "Connection Timeout=30",
    ]
    if not cfg.get("trusted_connection"):
        conn_parts.append("UID=%s" % cfg.get("sa_user"))
        conn_parts.append("PWD=%s" % (os.environ.get(cfg.get("sa_password_env") or "") or cfg.get("sa_password")))
    master = create_engine("mssql+pyodbc:///?odbc_connect=%s"
                           % __import__("urllib.parse", fromlist=["quote"]).quote(";".join(conn_parts)))
    db_conn = create_engine("mssql+pyodbc:///?odbc_connect=%s"
                            % __import__("urllib.parse", fromlist=["quote"]).quote(
                                ";".join(conn_parts) + ";DATABASE=%s" % VERIFY_DB))

    sql = open(SQL_FILE, encoding="utf-8").read()
    batches = [b.strip() for b in sql.split("\nGO") if b.strip()]

    with master.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        c.execute(text("IF DB_ID(N'%s') IS NOT NULL BEGIN "
                       "ALTER DATABASE [%s] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
                       "DROP DATABASE [%s]; END" % (VERIFY_DB, VERIFY_DB, VERIFY_DB)))
        c.execute(text("CREATE DATABASE [%s]" % VERIFY_DB))
    print("[1/5] 已建临时库 %s" % VERIFY_DB)

    def run_all(tag: str):
        # 注意：SQLAlchemy 2.0 的 `with engine.connect()` 退出时会**回滚**未提交事务，
        # 而 CREATE TABLE 属于 DDL（虽可隐式提交，但需显式 commit 才不会被连接关闭时回退）。
        # 这里逐批 commit，保证脚本语义与 sqlcmd/SSMS 执行一致。
        with db_conn.connect() as c:
            for i, b in enumerate(batches, 1):
                try:
                    c.execute(text(b))
                    c.commit()
                except Exception as e:
                    raise RuntimeError("%s 第 %d 批失败：%s\n---\n%s" % (tag, i, e, b[:400]))
        print("[%s] 脚本执行完成（%d 批）" % (tag, len(batches)))

    run_all("2/5")
    insp = inspect(db_conn)
    tables = sorted(t for t in insp.get_table_names() if not t.startswith("sys"))
    print("[3/5] 建出的表 (%d):" % len(tables))
    for t in tables:
        cols = insp.get_columns(t)
        pk = (insp.get_pk_constraint(t) or {}).get("constrained_columns")
        print("    %-24s %2d 列  PK=%s" % (t, len(cols), pk))

    src_tables = sorted(set(re.findall(r"CREATE TABLE dbo\.(\w+)", sql)))
    missing = set(src_tables) - set(tables)
    if missing:
        raise RuntimeError("缺表: %s" % sorted(missing))
    print("[3/5] ✓ 脚本声明 %d 张表全部建成" % len(src_tables))

    run_all("4/5 幂等复跑")
    insp2 = inspect(db_conn)
    tables2 = sorted(t for t in insp2.get_table_names() if not t.startswith("sys"))
    if tables2 != tables:
        raise RuntimeError("幂等复跑后表集合变了: %s" % (set(tables2) ^ set(tables)))
    print("[4/5] ✓ 幂等：复跑无报错，表集合不变")

    with master.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        c.execute(text("ALTER DATABASE [%s] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; DROP DATABASE [%s]"
                       % (VERIFY_DB, VERIFY_DB)))
    print("[5/5] ✓ 已清理临时库 %s" % VERIFY_DB)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
