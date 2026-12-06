# -*- coding: utf-8 -*-
"""当前登录用户上下文（ContextVar）—— 让深层落库代码知道「这是谁触发的」。

为什么用 ContextVar 而不是把 user 参数一路传下去：
  解析人是**归属信息**，不是业务输入。db_save_parse 被四条解析模式 + 界面人工保存
  共十余处调用，逐层加参数会把每个调用点都改一遍（回归面 = 全部落库路径）。
  与 common/cancel_ctx.py 同一套路：入口 set 一次，深层 check/read，零签名侵入。

线程注意点（★ 别踩）：
  threading.Thread **不继承**父线程的 ContextVar 值 —— 解析 worker 是新线程，
  必须在 worker 内部自己 set（web_api._parse_worker 从任务态里取用户再绑），
  否则深层读到的是空值，解析人静默丢失。
"""

import contextvars as _cv

_USER = _cv.ContextVar("wb_cur_user", default=None)      # (user_code, user_name)


def set_user(user_code, user_name):
    """绑定当前用户，返回 token（用完 reset）。两者都空则不绑定。"""
    code = str(user_code or "").strip()[:64]
    name = str(user_name or "").strip()[:128]
    if not code and not name:
        return None
    return _USER.set((code, name))


def reset_user(token):
    if token is None:
        return
    try:
        _USER.reset(token)
    except Exception:                                     # noqa: BLE001
        pass


def current_user():
    """返回 (user_code, user_name)；未绑定 → ("", "")。"""
    return _USER.get() or ("", "")


def has_user():
    code, name = current_user()
    return bool(code or name)
