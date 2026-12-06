# -*- coding: utf-8 -*-
"""CAD 出图公共工具（2026-11-30）。

旧 `ezdxf → PDF 矢量回放 → PyMuPDF 按区域裁切` 链路已删除；图框统一由
`backend/cadrender_native.py` 直接出 PNG。本模块只保留与出图缓存/原子落盘
相关的小工具，避免 frontend 为两个函数反向依赖已删除的矢量实现。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

# 影响成图的策略版本：上层 manifest / 缓存指纹带它，改出图参数必须 bump。
_VECTOR_VERSION = "cadrender-native-6"


def atomic_write(path, data):
    """同目录临时文件 + replace，读取方只会看到完整产物。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def render_policy_signature(max_w=8192):
    """所有上层缓存必须包含影响实际出图的设置。"""
    settings = {k: v for k, v in os.environ.items()
                if k.startswith(("CAD_RENDER_", "CAD_VECTOR_", "CAD_MIN_LW",
                                 "CAD_DYE_THIN", "CAD_RENDER_PLAIN"))}
    return json.dumps([_VECTOR_VERSION, max_w, settings], sort_keys=True)
