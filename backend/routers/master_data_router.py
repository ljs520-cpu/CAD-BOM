# -*- coding: utf-8 -*-
"""主数据路由（委托模式）：用户、物料/工序/工艺路线、产品类别、单位、部件模板、单价。

本模块只做 HTTP 参数解析与错误翻译，真实实现由主文件 inject_core 注入，
避免循环导入，保证与主文件单一事实来源一致。这是删除旧「坏 basic_data_router」
后用正确委托模式重建的版本，不凭空写业务函数名。
"""
from fastapi import APIRouter, HTTPException

from backend.routers.delegate import Delegate

router = APIRouter(prefix="/api", tags=["主数据"])

_delegate = Delegate()
inject_core = _delegate.inject
_call = _delegate.call


def _raw(name):
    """直调注入函数，**不做异常翻译** —— 用于实现内部已自行兜底成
    ``{"ok": false, "error": ...}`` 的端点（翻译会把 200 兜底体变成 400/500，
    属于行为变更）。异常原样冒泡，由 FastAPI 按原语义返回 500。"""
    fn = _delegate.get(name)
    if fn is None:
        raise HTTPException(501, "实现未注入：%s" % name)
    return fn


# ---------- 用户 ----------
@router.get("/user/list")
def user_list(q: str = "", limit: int = 500):
    return _call("user_list", q=q, limit=limit)


@router.post("/user/sync")
def user_sync(body: dict = None):
    return _call("user_sync", body=body)


# ---------- 物料 ----------
@router.post("/material/sync")
def material_sync(body: dict = None):
    return _call("material_sync", body=body)


@router.get("/material/list")
def material_list(q: str = "", limit: int = 500):
    return _call("material_list", q=q, limit=limit)


@router.post("/material/price_lookup")
def material_price_lookup(body: dict = None):
    """按 match_key 批量精确取价（缺口弹窗专用，避免模糊 LIKE 拖垮 12 万行表）。"""
    return _call("material_price_lookup", body=body or {})


@router.post("/material/refresh_dims")
def material_refresh_dims(body: dict = None):
    """物料库长/宽/高回填 + BOM 材料行净尺寸重算（本地 ERP 主档，不打接口）。"""
    return _call("material_refresh_dims", body=body)


# ---------- 工序 ----------
@router.post("/process/sync")
def process_sync(body: dict = None):
    return _call("process_sync", body=body)


@router.get("/process/list")
def process_list(q: str = "", limit: int = 500):
    return _call("process_list", q=q, limit=limit)


# ---------- 工艺路线 ----------
@router.post("/routing/sync")
def routing_sync(body: dict = None):
    return _call("routing_sync", body=body)


@router.post("/routing/save")
def routing_save(body: dict = None):
    return _call("routing_save", body=body)


# ---------- 产品类别 ----------
@router.post("/goods-sort/sync")
def goods_sort_sync(body: dict = None):
    return _call("goods_sort_sync", body=body)


@router.get("/goods-sort/list")
def goods_sort_list(q: str = "", limit: int = 2000):
    return _call("goods_sort_list", q=q, limit=limit)


@router.get("/goods-sort/tree")
def goods_sort_tree(q: str = "", limit: int = 5000):
    return _call("goods_sort_tree", q=q, limit=limit)


@router.post("/goods-sort/analyze")
def goods_sort_analyze(body: dict = None):
    return _call("goods_sort_analyze", body=body)


@router.post("/goods-sort/create")
def goods_sort_create(body: dict = None):
    return _call("goods_sort_create", body=body)


@router.post("/goods-sort/bind-rest")
def goods_sort_bind_rest(body: dict = None):
    return _call("goods_sort_bind_rest", body=body)


@router.post("/goods-sort/apply-all")
def goods_sort_apply_all(body: dict = None):
    return _call("goods_sort_apply_all", body=body)


@router.post("/goods-sort/merge")
def goods_sort_merge(body: dict = None):
    return _call("goods_sort_merge", body=body)


@router.post("/goods-sort/analyze-all")
def goods_sort_analyze_all(body: dict = None):
    return _call("goods_sort_analyze_all", body=body)


@router.post("/goods-sort/apply")
def goods_sort_apply(body: dict = None):
    return _call("goods_sort_apply", body=body)


# ---------- BOM 模板（ERP BOM091_FrmBOMTemplateMng / Mst） ----------
@router.post("/bom-template/sync")
def bom_template_sync(body: dict = None):
    return _call("bom_template_sync", body=body)


@router.get("/bom-template/list")
def bom_template_list(q: str = "", limit: int = 2000):
    return _call("bom_template_list", q=q, limit=limit)


# ---------- 单位 ----------
@router.post("/unit/sync")
def unit_sync(body: dict = None):
    return _call("unit_sync", body=body)


@router.get("/unit/list")
def unit_list(q: str = "", limit: int = 500, offset: int = 0):
    return _call("unit_list", q=q, limit=limit, offset=offset)


@router.get("/unit/alias_map")
def unit_alias_map():
    return _call("unit_alias_map")


@router.post("/unit/normalize_material")
def unit_normalize_material(body: dict = None):
    return _call("unit_normalize_material", body=body)


# ---------- 部件结构模板（2026-11-16 下线：页面与解析补下阶一起删除）----------


# ---------- 单价 ----------
@router.get("/price/report")
def price_report():
    return _call("price_report")


@router.post("/price/import")
def price_import(body: dict = None):
    return _call("price_import", body=body)


# ============ 基础数据分节读写 / 物料补码（T1.4 2026-11-13 从 web_api 搬入） ============
# 这 6 条的实现依赖 web_api 的 `_BASIC_READ`/`_BASIC_APPLY`/`_BASIC_REQUIRED`、
# `_coerce_rows`/`_mark_stale_and_requote`/`_refresh_engine_caches` 等模块级符号，
# 所以只搬声明，实现仍由主文件注入；走 `_raw` 保持原异常语义（见 `_raw` 注释）。
@router.get("/basic/{section}")
def basic_read(section: str):
    return _raw("basic_read")(section=section)


@router.post("/basic/{section}")
def basic_apply(section: str, body: dict):
    return _raw("basic_apply")(section=section, body=body)


@router.post("/material/autofill")
def material_autofill(body: dict = None):
    return _raw("material_autofill")(body=body)


@router.post("/material/autofill_all")
def material_autofill_all(body: dict = None):
    return _raw("material_autofill_all")(body=body)


@router.post("/material/autocode_preview")
def material_autocode_preview(body: dict = None):
    return _raw("material_autocode_preview")(body=body)


@router.post("/material/autocode_confirm")
def material_autocode_confirm(body: dict = None):
    return _raw("material_autocode_confirm")(body=body)
