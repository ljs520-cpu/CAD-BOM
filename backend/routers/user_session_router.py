# -*- coding: utf-8 -*-
"""当前登录用户的保存/读取路由（2026-11-21）。

页面刷新、换浏览器、换访问地址（127.0.0.1 / 局域网 IP 是不同 origin）后
都从服务端恢复上次登录的人；口径见 backend/user_session.py。
"""
from fastapi import APIRouter

router = APIRouter(prefix="/api/user", tags=["工具类"])


def _us():
    from backend import user_session as _m
    return _m


@router.get("/current")
def user_current():
    """上次登录的人（没登录过返回 user=None）。"""
    return _us().get()


@router.post("/current")
def user_current_save(body: dict = None):
    """记住当前用户；body={} 或 {"user":null} = 退出登录。"""
    b = body or {}
    u = b.get("user") if isinstance(b.get("user"), dict) else b
    return _us().set_user(u)


@router.post("/logout")
def user_logout():
    return _us().clear()
