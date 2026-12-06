# -*- coding: utf-8 -*-
"""当前登录用户的服务端保存（2026-11-21 用户口径「用户登录得记录到浏览器中保存」）。

口径：这是**单机台位**的应用，谁在用是稳定的，不该每次刷新/换浏览器/换访问地址
（127.0.0.1 与局域网 IP 是不同 origin，localStorage 各自独立）都要重选一次。

所以登录结果**双写**：
  · 浏览器 localStorage（cadbom_user）—— 同源刷新立刻恢复，不发请求；
  · 服务端 data/current_user.json —— 换浏览器/换 IP/清缓存也能恢复，跨 origin 一致。

只存展示身份（user_code / user_name / 来源 / 时间），不存密码、不签令牌 ——
与 biz_user.login 的「免密登录：仅建立展示身份，不做鉴权」口径一致。
"""
import json
import os
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE = os.path.join(HERE, "data", "current_user.json")


def _read():
    try:
        with open(STATE, "r", encoding="utf-8") as f:
            d = json.load(f) or {}
        return d if isinstance(d, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:                              # noqa: BLE001 文件坏了按未登录处理
        print("[用户] 当前用户文件读取失败：%s: %s" % (type(e).__name__, e), flush=True)
        return {}


def _write(d):
    try:
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        tmp = STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE)
        return True
    except Exception as e:                              # noqa: BLE001 写不了盘只影响「记住登录」
        print("[用户] 当前用户写盘失败：%s: %s" % (type(e).__name__, e), flush=True)
        return False


def get():
    d = _read()
    user = d.get("user") if isinstance(d.get("user"), dict) else None
    if user and (user.get("user_code") or user.get("user_name")):
        return {"ok": True, "user": user, "saved_at": d.get("saved_at") or ""}
    return {"ok": True, "user": None, "saved_at": ""}


def set_user(user):
    """保存当前用户；user 为 None/空 → 等价退出登录。"""
    if not user or not (user.get("user_code") or user.get("user_name")):
        return clear()
    u = {"user_code": str(user.get("user_code") or ""),
         "user_name": str(user.get("user_name") or "")}
    d = {"user": u, "saved_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())}
    ok = _write(d)
    print("[用户] 已记住当前登录用户：%s（%s）" % (u["user_name"] or u["user_code"], u["user_code"]), flush=True)
    return {"ok": ok, "user": u, "saved_at": d["saved_at"]}


def clear():
    ok = _write({})
    print("[用户] 已清除记住的登录用户", flush=True)
    return {"ok": ok, "user": None, "saved_at": ""}
