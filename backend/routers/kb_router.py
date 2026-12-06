# -*- coding: utf-8 -*-
"""知识库 HTTP 路由：DINOv2 + FAISS 图纸相似检索。

只做 HTTP 边界：读上传、翻参数、错误翻译；算法与索引全在
backend/knowledge_base.py。路由独立于 web_api，不引入循环依赖。
"""
import re

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse

from backend import knowledge_base as kb

router = APIRouter(prefix="/api/kb", tags=["知识库"])

_ID_RE = re.compile(r"^[a-f0-9]{16}$")


def _detail(exc):
    return str(exc)[:300]


@router.get("/status")
def kb_status():
    """索引状态（不自动重建；新图由解析/上传时增量入库）。"""
    return kb.status()


@router.post("/rebuild")
def kb_rebuild():
    """重建历史图纸索引；后台线程执行，接口立即返回。"""
    started = kb.start_rebuild(force=True)
    return {"ok": True, "started": started,
            "message": "索引重建中" if started else "已有索引重建任务在跑",
            "status": kb.status(auto_start=False)}


@router.post("/search")
async def kb_search(file: UploadFile = File(...)):
    """上传一张图检索，返回相似度最高的 3 张。"""
    data = await file.read()
    if not data:
        raise HTTPException(400, "上传图片为空")
    try:
        return kb.search_upload(data, filename=file.filename or "")
    except kb.KBError as exc:
        raise HTTPException(400, _detail(exc))
    except Exception as exc:                                     # noqa: BLE001
        raise HTTPException(500, "知识库检索失败：%s" % _detail(exc))


@router.post("/upload")
async def kb_upload(file: UploadFile = File(...), category: str = Form(""),
                    category_code: str = Form("")):
    """手工上传图片：同时加入知识库，并返回加入后的 Top3 相似图。"""
    data = await file.read()
    if not data:
        raise HTTPException(400, "上传图片为空")
    try:
        return kb.add_upload(data, filename=file.filename or "",
                             category=category, category_code=category_code)
    except kb.KBError as exc:
        raise HTTPException(400, _detail(exc))
    except Exception as exc:                                     # noqa: BLE001
        raise HTTPException(500, "知识库入库失败：%s" % _detail(exc))


@router.get("/categories")
def kb_categories():
    """图片类型选项：ERP 产品类别 + 知识库已使用的类型。"""
    try:
        return kb.list_categories()
    except kb.KBError as exc:
        raise HTTPException(400, _detail(exc))


@router.post("/image/{image_id}/category")
def kb_image_category(image_id: str, category: str = Form(""),
                      category_code: str = Form("")):
    """给知识库里已有图片改类型（只改元数据）。"""
    if not _ID_RE.fullmatch(image_id or ""):
        raise HTTPException(400, "非法图片 id")
    try:
        return kb.update_category(image_id, category=category,
                                  category_code=category_code)
    except kb.KBError as exc:
        raise HTTPException(404, _detail(exc))


@router.get("/images")
def kb_images(offset: int = Query(0, ge=0), limit: int = Query(12, ge=1, le=60),
              q: str = ""):
    """历史图纸图库（分页）。"""
    try:
        return kb.list_images(offset=offset, limit=limit, q=q)
    except kb.KBError as exc:
        raise HTTPException(400, _detail(exc))


@router.delete("/image/{image_id}")
def kb_delete_image(image_id: str):
    """从知识库删除一张图（连同它的向量），删除后立即可按新索引检索。"""
    if not _ID_RE.fullmatch(image_id or ""):
        raise HTTPException(400, "非法图片 id")
    try:
        return kb.delete_image(image_id)
    except kb.KBError as exc:
        raise HTTPException(400, _detail(exc))
    except Exception as exc:                                     # noqa: BLE001
        raise HTTPException(500, "删除失败：%s" % _detail(exc))


@router.get("/image/{image_id}")
def kb_image(image_id: str, thumb: int = Query(0, ge=0, le=1)):
    """按索引 id 取原图 / 缩略图，路径只来自索引，不接受任意文件路径。"""
    if not _ID_RE.fullmatch(image_id or ""):
        raise HTTPException(400, "非法图片 id")
    try:
        path = kb.resolve_image(image_id, thumb=bool(thumb))
    except kb.KBError as exc:
        raise HTTPException(404, _detail(exc))
    return FileResponse(
        path,
        headers={"Cache-Control": "private, max-age=3600"},
    )
