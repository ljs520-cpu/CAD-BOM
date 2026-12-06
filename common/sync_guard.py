# -*- coding: utf-8 -*-
"""ERP 同步闸门：进程级互斥 + 冷却（2026-11-06）。

用户口径：「加载都不要触发 ERP 的 api 接口，而且不允许连续点击，需要控制」。

为什么要有这一层
----------------
前端把按钮 disable 只在「单次请求期间」有效，请求一结束就能立刻再点；
多开一个标签页、刷新后重放、或直接 POST 接口都能绕过去。结果就是连点
N 次 → 连打 N 次数夫 sfapi，慢且可能把 ERP 拖垮（fOthWhere 大 IN 尤其贵）。

规则（按 name 隔离，不同同步按钮互不影响）
------------------------------------------
  · 互斥：同一 name 已有同步在跑 → 直接拒绝，不排队、不并发；
  · 冷却：上次**完成**后 cooldown 秒内再点 → 拒绝并返回还需等几秒；
  · 只在真正的「手动同步入口」调用，任何页面加载 / 只读接口都不经过这里。

用 try/finally 保证异常时也释放，否则一次失败会把按钮永久锁死。
"""

import threading
import time

_LOCK = threading.Lock()
_STATE = {}                      # name -> {"running": bool, "last_done": float}


def _st(name):
    return _STATE.setdefault(name, {"running": False, "last_done": 0.0})


def acquire(name, cooldown=5.0):
    """尝试占用同步名额。

    返回 (ok, reason, retry_after)：
      ok=True            → 可以执行，调用方**必须**在 finally 里 release(name)
      ok=False, "running"  → 已有同步进行中（retry_after 为 0）
      ok=False, "cooldown" → 冷却未过（retry_after = 还需等待的秒数，向上取整）
    """
    now = time.time()
    with _LOCK:
        st = _st(name)
        if st["running"]:
            return False, "running", 0.0
        wait = float(cooldown or 0) - (now - st["last_done"])
        if wait > 0:
            return False, "cooldown", wait
        st["running"] = True
        return True, "", 0.0


def release(name):
    """释放名额并把「上次完成时间」记为现在（冷却从这里起算）。"""
    with _LOCK:
        st = _st(name)
        st["running"] = False
        st["last_done"] = time.time()


def status(name, cooldown=5.0):
    """只读查询当前占用状态（前端/测试用），不改变状态。"""
    now = time.time()
    with _LOCK:
        st = _st(name)
        return {
            "running": bool(st["running"]),
            "cooldown_left": max(0.0, float(cooldown or 0) - (now - st["last_done"])),
        }


def reset(name=None):
    """清空状态（测试之间隔离用；生产不调用）。"""
    with _LOCK:
        if name is None:
            _STATE.clear()
        else:
            _STATE.pop(name, None)


class guard:
    """上下文管理器写法（可选）：with guard("xxx") as ok: ..."""

    def __init__(self, name, cooldown=5.0):
        self.name = name
        self.cooldown = cooldown
        self.ok = False
        self.reason = ""
        self.retry_after = 0.0

    def __enter__(self):
        self.ok, self.reason, self.retry_after = acquire(self.name, self.cooldown)
        return self

    def __exit__(self, *exc):
        if self.ok:
            release(self.name)
        return False
