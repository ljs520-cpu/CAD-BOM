# -*- coding: utf-8 -*-
"""bom_cache —— 引擎模块级缓存单例（_MDB/_UDB/_PDB_CACHE/_ENG）。

2026-10-20 拆分：缓存 dict 下沉为独立模块，reset_* 随所属模块走但操作同一对象，
门面与子模块共享同一份缓存（避免 spec_from_file_location 双载时各存一份）。

2026-10-20 monolith split（阶段三）：正文自 backend/engine_bom.py 按职责迁出，
门面保留同名薄包装/兼容入口，调用方无感。
"""
# 自举：按路径 spec_from_file_location 加载或直接运行时，项目根可能不在 sys.path
import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)


_UDB = None
_MDB = None
_PDB_CACHE = {}
_ENG = None
