# -*- coding: utf-8 -*-
"""日志清理路由（2026-12-01）。

用户口径：「日志支持自动清除和手工清除日志」。
  · GET  /api/logs/summary  日志体积/清理策略（前端只渲染）
  · POST /api/logs/clear    手工清空：历史归档 + 运行日志弹窗记录
  · POST /api/logs/auto     立即跑一次自动策略（测试/管理用）

自动清理线程在 backend.web_api 启动时拉起，规则见 common/log_cleanup.py。
"""
from fastapi import APIRouter

router = APIRouter(prefix="/api/logs", tags=["工具类"])


@router.get("/summary")
def logs_summary():
    from common import log_cleanup
    return log_cleanup.summary()


@router.post("/clear")
def logs_clear(body: dict = None):
    """手工清理；默认同时清空 ERP 运行日志弹窗的上一轮记录。"""
    from common import log_cleanup
    include_erp = True if not isinstance(body, dict) else bool(body.get("include_erp", True))
    res = log_cleanup.cleanup(manual=True)
    if include_erp:
        try:
            from backend import erp_auto_pull
            res["erp"] = erp_auto_pull.clear_log()
        except Exception as e:                            # noqa: BLE001
            res["erp_error"] = "%s: %s" % (type(e).__name__, e)
    res["ok"] = not bool(res.get("erp_error"))
    return res


@router.post("/auto")
def logs_auto():
    """立即按自动策略清一次（主要用于验证；日常由后台线程按日执行）。"""
    from common import log_cleanup
    return log_cleanup.auto_cleanup_if_due(force=True)
