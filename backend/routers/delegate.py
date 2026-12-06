# -*- coding: utf-8 -*-
"""委托路由的共享实现表：把 `_IMPL` + `_call` 的重复模板收口到一处。

4 个 router 只做 HTTP 参数解析与错误翻译，真实实现由主文件注入。
此前各自复制了一份 `_IMPL` / `inject_core` / `_call`；这里统一语义：

    HTTPException 原样透传；ValueError → 400；其余 → 500；未注入 → 501。
"""
from fastapi import HTTPException


class Delegate:
    def __init__(self):
        self._impl = {}

    def inject(self, impl):
        """主文件启动后注入真实实现函数表。"""
        self._impl = dict(impl or {})

    def get(self, name):
        """取注入函数（不调用、不翻译异常）；需要直调的端点用。"""
        return self._impl.get(name)

    def call(self, impl_name, **kwargs):
        fn = self._impl.get(impl_name)
        if fn is None:
            raise HTTPException(501, f"实现未注入：{impl_name}")
        try:
            return fn(**kwargs)
        except HTTPException:
            raise
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            raise HTTPException(500, f"{type(e).__name__}: {e}")
