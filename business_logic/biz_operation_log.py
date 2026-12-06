# -*- coding: utf-8 -*-
"""biz_operation_log —— 操作日志（2026-11-07）。

记录谁、什么时候、做了什么操作、操作哪个对象、成功还是失败。
小型业务部署：直接写 SQL Server，不需要 ELK 那一套。
"""
from sqlalchemy import text
from business_logic.biz_process import _engine


# 操作类型枚举（常用，方便筛选）
ACTION_LOGIN = "login"
ACTION_UPLOAD = "upload"
ACTION_PARSE = "parse"
ACTION_SAVE_BOM = "save_bom"
ACTION_DELETE_RECORD = "delete_record"
ACTION_SYNC_ERP = "sync_erp"
ACTION_PUSH_ERP = "push_erp"
ACTION_EDIT_MATERIAL = "edit_material"
ACTION_EDIT_PROCESS = "edit_process"
ACTION_EXPORT = "export"
ACTION_OTHER = "other"


def ensure_table():
    """建表（如果不存在）。"""
    with _engine().connect() as c:
        c.execute(text("""
            IF NOT EXISTS (SELECT * FROM sys.tables WHERE name = 'operation_log')
            CREATE TABLE operation_log (
                id BIGINT IDENTITY(1,1) PRIMARY KEY,
                op_time DATETIME DEFAULT GETDATE(),
                user_name NVARCHAR(64) NULL,
                action NVARCHAR(32) NOT NULL,
                target_type NVARCHAR(32) NULL,
                target_key NVARCHAR(256) NULL,
                description NVARCHAR(512) NULL,
                success BIT DEFAULT 1,
                error_msg NVARCHAR(512) NULL,
                ip NVARCHAR(64) NULL
            )
        """))
        c.commit()


def log(
    action: str,
    target_type: str = None,
    target_key: str = None,
    description: str = None,
    success: bool = True,
    error_msg: str = None,
    user_name: str = None,
    ip: str = None,
):
    """记一条操作日志。

    用法：
        log(ACTION_UPLOAD, "drawing", "xxx.pdf", "上传图纸")
        log(ACTION_SYNC_ERP, "process", None, "同步ERP工序库", success=False, error_msg="超时")
    """
    try:
        ensure_table()
        with _engine().connect() as c:
            c.execute(text("""
                INSERT INTO operation_log
                    (user_name, action, target_type, target_key, description, success, error_msg, ip)
                VALUES
                    (:user_name, :action, :target_type, :target_key, :description, :success, :error_msg, :ip)
            """), {
                "user_name": user_name or "anonymous",
                "action": action,
                "target_type": target_type,
                "target_key": target_key,
                "description": description,
                "success": 1 if success else 0,
                "error_msg": error_msg,
                "ip": ip,
            })
            c.commit()
    except Exception:
        # 日志失败不能影响主流程
        pass


def list_logs(limit: int = 100, action: str = None, user_name: str = None):
    """查日志列表（前端用）。"""
    ensure_table()
    sql = "SELECT TOP (:limit) * FROM operation_log WHERE 1=1"
    params = {"limit": limit}
    if action:
        sql += " AND action = :action"
        params["action"] = action
    if user_name:
        sql += " AND user_name = :user_name"
        params["user_name"] = user_name
    sql += " ORDER BY op_time DESC"

    with _engine().connect() as c:
        rows = c.execute(text(sql), params).fetchall()
        cols = c.execute(text("""
            SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_NAME = 'operation_log' ORDER BY ORDINAL_POSITION
        """)).fetchall()
        col_names = [r[0] for r in cols]
        result = []
        for row in rows:
            result.append(dict(zip(col_names, row)))
        return result
