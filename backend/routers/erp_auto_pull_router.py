# -*- coding: utf-8 -*-
"""ERP 主数据自动拉取的路由（2026-11-21）。

只做三件事：读状态 / 改配置 / 手动触发一次。真正的拉取逻辑在
`backend/erp_auto_pull.py`（后台 daemon 线程，每 5 分钟一轮）。
"""
from fastapi import APIRouter

router = APIRouter(prefix="/api/erp/auto_pull", tags=["工具类"])


def _eap():
    from backend import erp_auto_pull as _m
    return _m


@router.get("/status")
def auto_pull_status():
    """页面轮询用：上次拉取时间、成功几项、下次时间、是否正在跑。"""
    st = _eap().status()
    st["ok"] = True
    return st


@router.post("/run")
def auto_pull_run():
    """手动立刻跑一轮（异步返回，进度看 /status）。"""
    t = _eap().trigger_now()
    st = _eap().status()
    st["ok"] = True
    st["started"] = bool(t and t.is_alive())
    return st


@router.post("/config")
def auto_pull_config(body: dict = None):
    """改配置：{"enabled": true/false, "interval_sec": 300}。"""
    b = body or {}
    try:
        st = _eap().set_config(enabled=b.get("enabled"),
                               interval_sec=b.get("interval_sec"))
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    st["ok"] = True
    return st
