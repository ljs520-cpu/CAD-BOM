# -*- coding: utf-8 -*-
"""对外错误文案脱敏（2026-11-07 审计 R1）。

背景：web_api.py 里有 118 处把异常对象直接拼进对外文案
      （`raise HTTPException(500, f"…{type(e).__name__}: {e}")`、
        `return {"ok": False, "error": str(e)}` …）。这些明细常含
      数据库连接串、服务器绝对路径、SQL 片段、堆栈，会原样回显到浏览器。

设计取舍：不逐个改 118 个业务点（会误伤「缺少业务主键」这类必须给用户看的
中文校验提示，且回归面过大），改为在 **HTTP 响应出口** 统一脱敏：
  · 只拦「含异常技术特征」的文案 → 技术明细换成通用文案 + 8 位 trace；
  · 纯中文业务提示原样放行 → 不损失排障与交互；
  · 原始明细 + trace 写服务端日志（cad_bom.api），可按需关联；
  · 环境变量 WS_DEBUG_ERRORS=1 时全量回显，供本地/内网排障（生产勿开）。

配套中间件见 backend/web_api.py::_error_sanitize_mw。
"""
from __future__ import annotations

import logging
import os
import re
import uuid

_LOG = logging.getLogger("cad_bom.api")

# ★ 2026-11-30（用户实报 trace=e8e9145a 查不到）：web_gui.py 直接起 FastAPI 时
#   没有给 cad_bom.api 配 FileHandler，trace 只落在启动它的控制台里。这里补一个
#   统一的落盘口，后续任何脱敏错误都能按 trace 在 logs/api_errors.log 查到。
def _attach_api_error_file():
    try:
        from logging.handlers import RotatingFileHandler
        from common.app_config import logs_dir
        path = os.path.join(logs_dir(), "api_errors.log")
        for h in _LOG.handlers:
            if isinstance(h, RotatingFileHandler) and getattr(h, "baseFilename", "") == path:
                return
        fh = RotatingFileHandler(path, maxBytes=5 * 1024 * 1024, backupCount=5,
                                 encoding="utf-8")
        fh.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s %(message)s"))
        _LOG.addHandler(fh)
        _LOG.setLevel(logging.ERROR)
    except Exception:                                               # noqa: BLE001
        pass


_attach_api_error_file()


GENERIC = "服务内部错误，请联系管理员（明细见服务端日志）"

# 只脱敏「像内部异常」的文案。中文业务提示（缺少主键、已停用、无权限…）不命中。
_TECH = re.compile(
    r"(Traceback|"
    r"\b(?:[A-Za-z_]*Error|[A-Za-z_]*Exception|KeyError|TypeError|ValueError)\b|"
    r"[A-Za-z]:\\[\\\w./-]|"                 # Windows 绝对路径 C:\...
    r"(?:/usr/|/home/|/var/|/opt/|/mnt/|C:/|D:/)|"  # Unix/盘符路径
    r"\b(?:SELECT|INSERT|UPDATE|DELETE|MERGE|EXEC|DROP)\s|"  # SQL 片段
    r"\b(?:ODBC|OLEDB|pyodbc|sqlalchemy|pymssql|SQL\s?Server|Login failed|"
    r"Driver=|PWD=|password=|UID=|DSN=|Integrated Security|"
    r"Connection refused|timed? ?out|No such file|NoneType|has no attribute|"
    r"IntegrityError|OperationalError|InterfaceError)\b)",
    re.IGNORECASE,
)

# 需要检查并可能脱敏的响应字段名
ERROR_KEYS = ("error", "detail", "msg", "message", "reason")


def expose_detail() -> bool:
    """本地/内网排障开关；生产默认 False。"""
    return os.getenv("WS_DEBUG_ERRORS", "").strip() == "1"


def sanitize_message(msg, where: str = ""):
    """返回可安全外发的文案；命中技术特征则脱敏并留服务端日志。

    非字符串、空串、DEBUG 开关打开、纯业务提示 → 原样返回。
    """
    if not isinstance(msg, str) or not msg or expose_detail():
        return msg
    if not _TECH.search(msg):
        return msg
    trace = uuid.uuid4().hex[:8]
    _LOG.error("[%s] 已脱敏的异常明细 | trace=%s | %s",
               where or "api", trace, msg)
    return f"{GENERIC}（trace={trace}）"


def sanitize_payload(data, where: str = "", status_code: int = 200):
    """就地 sanitize 一个 JSON 响应体（dict / list[dict]）。返回是否改动。"""
    if expose_detail():
        return False
    items = data if isinstance(data, list) else [data]
    changed = False
    for obj in items:
        if not isinstance(obj, dict):
            continue
        for key in ERROR_KEYS:
            val = obj.get(key)
            if not isinstance(val, str) or not val:
                continue
            if status_code >= 500:
                # 5xx 一律不裸奔，即便文案看起来「干净」
                trace = uuid.uuid4().hex[:8]
                _LOG.error("[%s] 5xx 明细已脱敏 | trace=%s | %s",
                           where or "api", trace, val)
                obj[key] = f"{GENERIC}（trace={trace}）"
                changed = True
            else:
                safe = sanitize_message(val, where)
                if safe != val:
                    obj[key] = safe
                    changed = True
    return changed
