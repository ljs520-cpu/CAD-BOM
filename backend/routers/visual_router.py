# -*- coding: utf-8 -*-
"""3D/可视化路由（委托模式）：模型3D、装配示意图。

本模块只做 HTTP 参数解析与错误翻译，真实实现由主文件 inject_core 注入，
避免循环导入，保证与主文件单一事实来源一致。
"""
from fastapi import APIRouter

from backend.routers.delegate import Delegate

router = APIRouter(prefix="/api", tags=["3D可视化"])

_delegate = Delegate()
inject_core = _delegate.inject
_call = _delegate.call


# ---------- 模型3D ----------
@router.post("/model3d/build")
def model3d_build(body: dict = None):
    """启动三维板件模型重建（后台任务，返回 task_id）。"""
    return _call("model3d_build", body=body or {})


@router.get("/model3d/status")
def model3d_status(task_id: str = ""):
    """三维重建进度。"""
    return _call("model3d_status", task_id=task_id)


@router.post("/model3d/cancel")
def model3d_cancel(task_id: str = ""):
    """取消三维重建。"""
    return _call("model3d_cancel", task_id=task_id)


@router.get("/model3d/preview/{key}")
def model3d_preview(key: str):
    """自包含三维预览页。"""
    return _call("model3d_preview", key=key)


@router.get("/model3d/glb/{key}")
def model3d_glb(key: str):
    """GLB 模型文件。"""
    return _call("model3d_glb", key=key)


@router.get("/model3d/parts/{key}")
def model3d_parts(key: str):
    """板件清单 JSON。"""
    return _call("model3d_parts", key=key)


@router.get("/model3d/history")
def model3d_history():
    """三维重建历史。"""
    return _call("model3d_history")


# ---------- 装配示意图 ----------
@router.post("/assembly/diagram")
def assembly_diagram(body: dict = None):
    """后台生成装配示意图，返回 task_id。"""
    return _call("assembly_diagram", body=body or {})


@router.get("/assembly/status")
def assembly_status(task_id: str = ""):
    """示意图生成进度。"""
    return _call("assembly_status", task_id=task_id)


@router.post("/assembly/cancel")
def assembly_cancel(task_id: str = ""):
    """取消示意图生成。"""
    return _call("assembly_cancel", task_id=task_id)


@router.get("/assembly/file/{name}")
def assembly_file(name: str, download: int = 0):
    """示意图产物（PNG/STEP/STL/GLB/HTML）。"""
    return _call("assembly_file", name=name, download=download)


@router.get("/assembly/history")
def assembly_history(key: str = "", limit: int = 80):
    """总装示意图历史（与三维重建记录同一份「最近产物」列表）。"""
    return _call("assembly_history", key=key, limit=limit)
