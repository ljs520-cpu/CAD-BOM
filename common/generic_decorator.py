# -*- coding: utf-8 -*-
"""generic_decorator（仅依赖标准库 + 数据库公共，零新依赖）。

把项目里四处散落的「重试 / 开库连接 / 计时 / 容错」 boilerplate 抽成四个可复用装饰器：

  · @retry          —— 超时/限流/网络抖动 → 指数退避重试（替换各处的手写 for 重试循环）
  · @db_session     —— 自动开/关 SQLAlchemy 连接并注入给函数（替换重复的 with engine()...as c:）
  · @timed          —— 打印函数耗时（性能观测，零侵入）
  · @handle_errors  —— 把异常转成安全兜底返回值，避免单点异常拖垮整批（如批量解析某一页崩了）

设计底线：**不破坏现有调用方式**。
  · @db_session 通过新增的 `conn=None` 关键字把连接交给函数；业务调用方照旧传参，
    未传 conn 时由装饰器开连接注入；外部已传 conn（嵌套事务）则直接复用。
  · 其余装饰器只在「外层」默默做事，被装饰函数的入参/返回值不变。
"""
# --- 七区归类（2026-10-15）：真实实现已迁至 common/generic_decorator.py；此处把项目根加入 sys.path，
#     使其中的 `from common.db_common import engine` 等中文模块导入在任何入口下都能解析。---
import os as _zone_os, sys as _zone_sys
_zone_root = _zone_os.path.dirname(_zone_os.path.dirname(_zone_os.path.abspath(__file__)))
if _zone_root not in _zone_sys.path:
    _zone_sys.path.insert(0, _zone_root)

import functools
import time

from common.db_common import engine


def retry(max_attempts=3, backoff=1.0, factor=2.0, exceptions=(Exception,), on_retry=None):
    """失败自动重试：退避间隔 = backoff * factor**(n-1) 秒。

    最后一次仍失败则抛出最后一次捕获到的异常。默认捕获所有 Exception；
    可传 exceptions=(Timeout, ConnectionError) 之类收窄范围。

    on_retry(attempt, exc, wait)：可选回调，在每次「准备重试」时调用。
    2026-10-10 加：原先重试全程静默（只 sleep），大模型调用失败时会让界面看起来
    「卡死且无日志」。传回调即可把失败原因与等待时长打进日志。
    """
    def deco(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            last = None
            for attempt in range(1, max_attempts + 1):
                try:
                    return func(*args, **kwargs)
                except exceptions as e:
                    last = e
                    if attempt < max_attempts:
                        wait = backoff * (factor ** (attempt - 1))
                        if on_retry:
                            try:
                                on_retry(attempt, e, wait)
                            except Exception:      # noqa: BLE001
                                pass               # 回调只做提示，绝不能影响重试逻辑
                        time.sleep(wait)
            raise last
        return wrapper
    return deco


def timed(label=None):
    """打印函数耗时（毫秒）。label 缺省用函数名。零侵入，不影响返回值。"""
    def deco(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            t0 = time.perf_counter()
            try:
                return func(*args, **kwargs)
            finally:
                cost = (time.perf_counter() - t0) * 1000
                print(f"[timed] {label or func.__name__} 耗时 {cost:.1f} ms")
        return wrapper
    return deco


def db_session(begin=True):
    """自动开/关 SQLAlchemy 连接并注入给被装饰函数（首参 conn）。

    被装饰函数需新增 `conn=None` 形参：
      · 外部已传 conn → 直接复用（嵌套事务安全，不做开关）；
      · 未传 → 由装饰器开连接并注入。
      · begin=True  → engine().begin()（写操作，自动提交/回滚）
      · begin=False → engine().connect()（只读）
    """
    def deco(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            conn = kwargs.get("conn")
            if conn is not None:
                return func(*args, **kwargs)          # 复用外部传入的连接
            eng = engine()
            if begin:
                with eng.begin() as c:
                    return func(*args, conn=c, **kwargs)
            with eng.connect() as c:
                return func(*args, conn=c, **kwargs)
        return wrapper
    return deco


def handle_errors(fallback=None, log=True):
    """把异常转成兜底返回值，避免单点异常拖垮整批（如批量解析某页崩了）。

    fallback 可为：
      · 一个值（异常时原样返回）；
      · 一个 callable(exc) -> 值（可按异常类型定制兜底）。
    """
    def deco(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except InterruptedError:
                # 2026-10-21：InterruptedError 是「用户取消」信号，必须上抛，
                # 不能兜底成 ("other", None) 让批内继续跑（否则取消要等整批结束）。
                raise
            except Exception as e:
                if log:
                    print(f"[handle_errors] {func.__name__} 捕获异常：{type(e).__name__}: {e}")
                if callable(fallback):
                    return fallback(e)
                return fallback
        return wrapper
    return deco


__all__ = ["retry", "timed", "db_session", "handle_errors"]
