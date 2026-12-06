# -*- coding: utf-8 -*-
"""尺寸链路由（委托模式）：把 DIMENSION 还原成尺寸链，并展开成柜体/板件。

为什么单独一个 router
---------------------
尺寸链是板式家具 BOM 的前置能力（墙段 → 柜体 → 板件），但当前主解析链路
（cad_parser.analyze）不依赖它，贸然接进主流程会动到已验证的回归基线。
故先做成**独立诊断/预览接口**：不改主链路，前台可单独调用看链是否合理，
确认后再决定是否接入 analyze。

本模块只做 HTTP 参数解析与错误翻译，真实实现由主文件 inject_core 注入。
"""
from fastapi import APIRouter

from backend.routers.delegate import Delegate

router = APIRouter(prefix="/api", tags=["尺寸链"])

_delegate = Delegate()
inject_core = _delegate.inject
_call = _delegate.call


@router.get("/cad/dim-chains")
def cad_dim_chains(path: str = "", expand: int = 0, min_bodies: int = 1,
                   frame: str = None, limit: int = 200):
    """列出图纸的尺寸链（可同时展开成柜体/板件）。

    path       —— 图纸路径（须在允许目录内）
    expand     —— 1 = 同时展开墙段/柜体/板件
    min_bodies —— 只返回柜宽段数 ≥ 该值的链（默认 1）
    frame      —— 只看某个图框（按图框名过滤）
    limit      —— 最多返回多少条链（默认 200）
    """
    return _call("api_cad_dim_chains", path=path, expand=expand,
                 min_bodies=min_bodies, frame=frame, limit=limit)
