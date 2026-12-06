# -*- coding: utf-8 -*-
"""container —— 轻量依赖容器（P1 T1.2 地基）。

方案 2.1 现状：11 个业务模块各自持有 ``_ENGINES = {}``，同一连接串在不同模块
各建一份 engine，单例口径与生命周期不统一（C1 / R4）。本模块提供**按角色单例**
的取用点：

    eng = container.engine("erp", lambda: _erp_engine())

同一 ``role`` 在进程内只构造一次；构造失败不缓存（下次重试），避免坏句柄残留
（与 P0 的 Redis 断路器同一思路）。

**本轮边界**：只提供取用点与登记，**不接线** 11 个模块 —— 引擎共享会改变
连接池并发与回收行为（方案 2.5「引擎共享后连接池参数不当」），须单独一轮
带并发复核与 26 接口回归。届时逐模块把 ``_ENGINES`` 换成 ``container.engine``。
"""
from __future__ import annotations

import threading


class Container:

    def __init__(self):
        self._lock = threading.RLock()
        self._singletons: dict[str, object] = {}
        self._factories: dict[str, object] = {}

    def engine(self, role: str, factory=None):
        """按角色取单例；``factory`` 仅在首次构造时使用。

        构造抛异常时**不缓存失败结果**：下一轮会重新尝试（避免把一次性故障
        固化成永久坏句柄）。
        """
        with self._lock:
            if role in self._singletons:
                return self._singletons[role]
            if factory is None:
                factory = self._factories.get(role)
            if factory is None:
                raise ValueError(f"角色 {role!r} 未注册构造器，且本次未传入 factory")
            obj = factory()
            self._singletons[role] = obj
            self._factories[role] = factory
            return obj

    def bind(self, role: str, factory) -> None:
        """预绑定构造器（不立即构造，首次取用时才建）。"""
        with self._lock:
            self._factories[role] = factory

    def has(self, role: str) -> bool:
        return role in self._singletons

    def drop(self, role: str) -> bool:
        """丢弃单例（下一次取用重新构造）；主数据换代 / 连接失效时用。"""
        with self._lock:
            return self._singletons.pop(role, None) is not None

    def describe(self) -> dict:
        with self._lock:
            return {
                role: {
                    "built": role in self._singletons,
                    "type": type(self._singletons[role]).__name__ if role in self._singletons else "",
                    "bound": role in self._factories,
                }
                for role in sorted(set(self._singletons) | set(self._factories))
            }


#: 进程级容器
container = Container()
