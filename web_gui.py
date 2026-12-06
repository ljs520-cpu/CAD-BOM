# -*- coding: utf-8 -*-
"""web_gui.py —— 兼容壳（七区重构 · web_api 物理迁移后）。

真正的实现已迁到 backend/web_api.py（② 后端区）。
本文件保留同名兼容壳，作用是让既有引用**零改动**继续可用 ——
  · `run_server.py` / `start_server.bat`：按 <项目根>/web_gui.py 路径托管子进程；
  · 历史脚本（如 `patches/_fill_verify.py`，该目录已于 2026-10-15 删除）：`import web_gui as w`；
  · `tests/_test_force_reason_20261015.py`：`spec_from_file_location("webui", <根>/web_gui.py)`；
  · 其他历史脚本/文档中的 `web_gui` 名称引用。

机制：`import web_gui` → 把 `sys.modules["web_gui"]` 换成真实模块（故 `w.app` / `w.m` /
`w.STATE` 等属性与旧版完全一致）；按路径 `spec_from_file_location` 加载时走模块级
`__getattr__` 转发。直接 `python web_gui.py` 则调用 `_real.main()` 起 FastAPI。

（与 `PDF三维重建.py` 的兼容壳同一套写法，项目既有约定。）
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

# PyInstaller launches this same executable for isolated CadQuery workers.
# Dispatch before importing the web server so a timed-out geometry job cannot
# start a second FastAPI instance or share its process state.
if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "--cad-runner-worker":
    from frontend.runner_exec import worker_main
    raise SystemExit(worker_main(sys.argv[1:]))

import backend.web_api as _real          # noqa: E402

if __name__ == "__main__":
    _real.main()
else:
    # `import web_gui` 得到的就是真实模块对象（属性面 100% 一致，零调用方改动）
    sys.modules[__name__] = _real


def __getattr__(name):
    """兜底转发：按路径 spec_from_file_location 加载本壳时，属性访问转发到真实模块。"""
    return getattr(_real, name)
