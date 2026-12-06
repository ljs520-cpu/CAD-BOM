# -*- coding: utf-8 -*-
"""ERP 对接相关路由：状态、连接测试、BOM推送、主数据同步、编码自动生成。

★★ 2026-11-07 P0 修复（事故记录，务必先读）
   本模块是「七区重构」时新写的路由壳，但里面 17 处 `_erp.xxx` / `_erp_push.xxx`
   引用的函数**在对应业务模块里根本不存在**（例：`_erp.review_tree`、`_erp.verify_review`、
   `_erp.auto_code`、`_erp_push.push_bom` …）。本 router 在 web_api.py 第 182 行就被
   `include_router` 挂载，**早于** web_api.py 内部 `@app.get("/api/erp/review-tree")` 等
   真实实现的注册位置（第 4989 行起）→ FastAPI 按注册顺序匹配，先注册的赢 →
   13 个 ERP 接口全部 500（含复核树、取号、检查匹配）。线上表现是复核页整页打不开。

   修法：本模块**不再自己实现 ERP 逻辑**，全部委托给 `backend.web_api` 里已经存在且
   经线上验证的函数。用 `inject_core(...)` 在挂载前把真实函数注进来（与 bom_router 同
   一套约定），避免模块级 `import backend.web_api` 造成循环导入。

   ★ 铁律：router 里只做「参数解析 + 错误翻译 + 调已注入的真实函数」，
     绝不凭空写一个业务函数名 —— 名字写错在本 router 不会报 ImportError，
     只会在请求时 AttributeError → 500，非常难在启动日志里发现。
"""
from fastapi import APIRouter, HTTPException, Request

router = APIRouter(prefix="/api/erp", tags=["ERP对接"])

# 真实实现容器：由 inject_core 注入（见 web_api.py 末尾），键名即函数名。
_IMPL = {}


def inject_core(**kw):
    """注入真实实现函数（由 backend/web_api.py 在 include_router 之前调用）。

    用法（web_api.py 末尾）：
        erp_router.inject_core(
            erp_status=erp_status, erp_test=erp_test, erp_review=erp_review, ...
        )
    """
    for k, v in (kw or {}).items():
        if callable(v):
            _IMPL[k] = v


def _impl(name):
    """取已注入的真实实现；缺失时给明确错误而不是 AttributeError。"""
    fn = _IMPL.get(name)
    if not callable(fn):
        raise HTTPException(
            500,
            "ERP 路由未注入实现：%s（请检查 backend/web_api.py 末尾的 "
            "erp_router.inject_core(...) 是否漏传）" % name)
    return fn


def _erp_call(name, *args, **kwargs):
    """统一错误翻译：用户输入问题 → 400；其余 → 500。

    ★ 保留原 `_erp_call(fn, ...)` 的兼容签名：第一个参数既可以是已注入的函数名
      （str），也可以直接传 callable。
    """
    fn = _impl(name) if isinstance(name, str) else name
    try:
        return fn(*args, **kwargs)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except HTTPException:
        raise
    except Exception as e:                                    # noqa: BLE001
        raise HTTPException(500, f"ERP 操作失败：{type(e).__name__}: {e}")


def _erp_push_call(name, *args, **kwargs):
    """推送专用错误翻译（同上，兼容 str / callable）。"""
    fn = _impl(name) if isinstance(name, str) else name
    try:
        return fn(*args, **kwargs)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except HTTPException:
        raise
    except Exception as e:                                    # noqa: BLE001
        raise HTTPException(500, f"ERP 推送失败：{type(e).__name__}: {e}")


# ---------- 基础状态类 ----------
@router.get("/status")
def erp_status():
    """ERP 源、六类主数据行数、物料编码覆盖度、绑定数、最近同步批次。"""
    return _erp_call("erp_status")


@router.get("/test")
def erp_test():
    """连接测试：验证 ERP 只读连接与六类数据源查询是否可用（不写库）。"""
    return _erp_call("erp_test")


@router.get("/test_conn")
def erp_test_conn(full: bool = False):
    """sfapi 分层探针（2026-11-16）：地址来源 → TCP → HTTP。

    与 /test 的区别：/test 验的是 SQL 源；本接口验的是前端「ERP 连接」里那份
    base_url 到底有没有生效、TCP 通不通、HTTP 是否被 ERP 侧拒绝。
    """
    return _erp_call("erp_test_http", full=full)


@router.get("/review")
def erp_review(key: str = "", limit: int = 5000):
    """BOM 复核：不传 key 返回全部图纸汇总 + 缺口清单；传 key 只复核该图纸。"""
    return _erp_call("erp_review", key=key, limit=limit)


@router.get("/log")
def erp_log(limit: int = 100):
    """ERP 操作日志。"""
    return _erp_call("erp_log", limit=limit)


# ---------- 配置类 ----------
@router.get("/config")
def erp_config_panel():
    """面板数据：每个按钮组 → 当前生效的 IP / 请求路径 / 表单号 / 接口号 / 账号。"""
    return _erp_call("erp_config_panel")


@router.post("/config")
def erp_config_save(body: dict = None):
    """保存面板改动 → config_erp.json（原子写，密码不回显、留空=不改）。"""
    return _erp_call("erp_config_save", body=body or {})


@router.post("/config/clear")
def erp_config_clear(body: dict = None):
    """清掉某一行的独立地址/账号/密码 → 该行重新继承「ERP 通用接口」。"""
    return _erp_call("erp_config_clear", body=body or {})


@router.post("/config/enabled")
def erp_config_set_enabled(body: dict = None):
    """启用 / 禁用某段接口（默认启用；读接口禁用后按既有契约回落 SQL）。"""
    return _erp_call("erp_config_set_enabled", body=body or {})


@router.post("/config/normalize")
def erp_config_normalize():
    """归一化配置文件。"""
    return _erp_call("erp_config_normalize")


@router.get("/account_sets")
def erp_account_sets_get():
    """账套列表 + 当前账套（共用集成 / 顶栏显示）。"""
    return _erp_call("erp_account_sets_get")


@router.post("/account_sets")
def erp_account_sets_save(body: dict = None):
    """保存账套名称列表与当前账套。body: {"names": [...], "current": "..."}"""
    return _erp_call("erp_account_sets_save", body=body or {})


# ---------- 主数据同步类 ----------
@router.post("/sync")
def erp_sync(body: dict = None):
    """手动触发主数据同步。"""
    return _erp_call("erp_sync", body=body or {})


@router.get("/sync_goods")
def erp_sync_goods(request: Request, goods_type: str = "", full: int = 0):
    """按货品类型增量同步（默认 1 产品 / 2 材料 / 3 部件，分表落库）。

    例：/api/erp/sync_goods?goods_type=2  只同步材料；
        /api/erp/sync_goods?goods_type=all 同步 1~9；
        /api/erp/sync_goods?full=1         全量补缺（**只允许本机触发**）。

    ★ 2026-11-27（用户口径「全量只能自己手工触发，不允许其他人调用」）：
      增量默认只同步 fCDate/fModiDate 五分钟内新增或修改的货品；
      full=1 的全量接口只放行本机回环地址，局域网/其他机器一律 403。
    """
    if full:
        host = (request.client.host if request.client else "") or ""
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise HTTPException(403, "全量同步只允许在本机（127.0.0.1）触发")
    return _erp_call("erp_sync_goods", goods_type=goods_type, full=bool(full))


@router.get("/list_goods")
def erp_list_goods(active_only: bool = True, limit: int = 5000, offset: int = 0,
                   keyword: str = "", goods_type: str = ""):
    """查询本地货品列表。"""
    return _erp_call("erp_list_goods", active_only=active_only, limit=limit,
                     offset=offset, keyword=keyword, goods_type=goods_type)


@router.get("/goods_last_synced")
def erp_goods_last_synced():
    """上次货品同步时间。"""
    return _erp_call("erp_goods_last_synced")


@router.post("/backfill_fif_category")
def erp_backfill_fif_category(body: dict = None):
    """回填存量货品的 fIfCategory（是否类货品 0/1）。

    增量同步只插新码，存量行补列后是 NULL；这里按 fGoodsCode 分批反查 ERP 回写。
    body 可选：{"type": "1,3", "chunk": 800, "limit": null}
    """
    return _erp_call("erp_backfill_fif_category", body=body or {})


@router.post("/materials_migrate")
def erp_materials_migrate():
    """把已拉到的材料（fGoodsType=2）一次性并入本地物料库，并清空货品资料材料表。"""
    return _erp_call("erp_materials_migrate")


@router.get("/categories")
def erp_categories():
    """货品分类列表。"""
    return _erp_call("erp_categories")


@router.get("/catalog")
def erp_catalog(kind: str = "parts"):
    """货品目录。"""
    return _erp_call("erp_catalog", kind=kind)


@router.get("/sync_units")
def erp_sync_units():
    """同步单位字典。"""
    return _erp_call("erp_sync_units")


@router.get("/unit_dict")
def erp_unit_dict():
    """单位字典。"""
    return _erp_call("erp_unit_dict")


@router.get("/sync_colors")
def erp_sync_colors(dry_run: int = 0):
    """同步 ERP 颜色库（COP011_FrmClr / COPM_ClrMst）→ 本地 erp_dict_color。

    dry_run=1 只预览差异，不写库。
    """
    return _erp_call("erp_sync_colors", body={"dry_run": bool(dry_run)})


@router.get("/color_dict")
def erp_color_dict(q: str = "", limit: int = 2000):
    """颜色字典（本地 erp_dict_color，未同步时提示先同步）。"""
    return _erp_call("erp_color_dict", q=q, limit=limit)


# ---------- ERP 推送类 ----------
@router.post("/push_bom/{key}")
def erp_push_bom(key: str, body: dict = None):
    """推送「标准 BOM」到数夫 ERP。"""
    return _erp_call("erp_push_bom", key=key, body=body or {})


@router.post("/push_bor/{key}")
def erp_push_bor(key: str, body: dict = None):
    """推送「标准 BOR」（工艺路线）到数夫 ERP。"""
    return _erp_call("erp_push_bor", key=key, body=body or {})


@router.get("/bor_structure/{key}")
def erp_bor_structure(key: str):
    """BOR 结构确认（读本地 BOR 台账，首次自动生成）。"""
    return _erp_call("erp_bor_structure", key=key)


@router.post("/bor_save/{key}")
def erp_bor_save(key: str, body: dict = None):
    """保存 BOR 台账人工调整（制程顺序/加工次数/加工单价/启停/新增行）。"""
    return _erp_call("erp_bor_save", key=key, body=body or {})


@router.post("/bor_feed/{key}")
def erp_bor_feed(key: str, body: dict = None):
    """BOM 页＋投料制程：台账写投料行，并成对补同名加工制程行。"""
    _p = body or {}
    return _erp_call("erp_bor_feed", key=key, body=_p)


# ---------- 订单 BOM 柜类接口（OrdBOM_CabinetsInter） ----------
@router.post("/order_bom_audit/{key}")
def erp_order_bom_audit(key: str, body: dict = None):
    """订单 BOM 字段体检：不发送 ERP，逐项列出取不到/部分取到的字段。"""
    return _erp_call("erp_order_bom_audit", key=key, body=body or {})


@router.post("/order_bom_preview/{key}")
def erp_order_bom_preview(key: str, body: dict = None):
    """订单 BOM 报文 dry-run 预览（不发送 ERP）。"""
    return _erp_call("erp_order_bom_preview", key=key, body=body or {})


@router.post("/order_bom_push/{key}")
def erp_order_bom_push(key: str, body: dict = None):
    """推送订单 BOM 柜类接口（body 带 order_no；真推，无 dry-run）。"""
    return _erp_call("erp_order_bom_push", key=key, body=body or {})


@router.post("/push_auto/{key}")
def erp_push_auto(key: str, body: dict = None):
    """一键推送：按产品资料的「类货品」标记自动选通道。

    fIfCategory=1（类货品）→ 订单 BOM；0/空（非类）→ 标准 BOM + 标准 BOR。
    """
    return _erp_call("erp_push_auto", key=key, body=body or {})


@router.post("/push_cad_parts")
def erp_push_cad_parts(body: dict = None):
    """批量查 cad_parse_parts 里 ERP 没有的物料 → 取号 → 批量推 ERP。"""
    return _erp_call("erp_push_cad_parts", body=body or {})


@router.post("/push_rows")
def erp_push_rows(body: dict = None):
    """批量推送 BOM 行到 ERP（body 带 key / rows / dry_run）。"""
    return _erp_call("erp_push_rows", body=body or {})


@router.post("/push_rows_async")
def erp_push_rows_async(body: dict = None):
    """异步批量推送 BOM 行（body 同 push_rows）。"""
    return _erp_call("erp_push_rows_async", body=body or {})


@router.get("/push_rows_status")
def erp_push_rows_status(task_id: str = ""):
    """查询异步推送任务状态。"""
    return _erp_call("erp_push_rows_status", task_id=task_id)


@router.post("/push_all")
def erp_push_all(body: dict = None):
    """一键推送全部（BOM + BOR + 材料 + 部件）。"""
    return _erp_call("erp_push_all", body=body or {})


@router.post("/push_manual")
def erp_push_manual(body: dict = None):
    """手动推送单条记录。"""
    return _erp_call("erp_push_manual", body=body or {})


@router.post("/push_material")
def erp_push_material(body: dict = None):
    """推送材料资料到 ERP。"""
    return _erp_call("erp_push_material", body=body or {})


@router.post("/push_material_autocode")
def erp_push_material_autocode(body: dict = None):
    """推材料到 ERP（取号 + 建档一体）：先调 GetAutoCodeValue 取号，再 RmData_Inter 新增。"""
    return _erp_call("erp_push_material_autocode", body=body or {})


@router.post("/material/apply-all")
def erp_material_apply_all(body: dict = None):
    """批量应用材料资料到 ERP。"""
    return _erp_call("erp_material_apply_all", body=body or {})


# ---------- 复核 / 取号 ----------
@router.get("/review-tree")
def erp_review_tree(key: str = ""):
    """ERP 侧 BOM 树复核（复核页主数据源）。"""
    return _erp_call("erp_review_tree", key=key)


@router.post("/review-verify")
def erp_review_verify(body: dict = None):
    """复核结果确认（重新实时校验 ERP）。"""
    return _erp_call("erp_review_verify", body=body or {})


@router.post("/review-sort-save")
def erp_review_sort_save(body: dict = None):
    """复核后分类保存。"""
    return _erp_call("erp_review_sort_save", body=body or {})


@router.get("/autocode/sorts")
def erp_autocode_sorts(q: str = "", limit: int = 300):
    """获取可自动编码的分类列表。"""
    return _erp_call("erp_autocode_sorts", q=q, limit=limit)


@router.post("/autocode")
def erp_autocode(body: dict = None):
    """自动编码生成（取号）。"""
    return _erp_call("erp_autocode", body=body or {})


@router.get("/check-match")
def erp_check_match(key: str = ""):
    """检查 BOM 行与 ERP 货品匹配情况。"""
    return _erp_call("erp_check_match", key=key)


@router.get("/search")
def erp_search(q: str = "", limit: int = 20):
    """ERP 货品搜索。"""
    return _erp_call("erp_search", q=q, limit=limit)


@router.post("/auto_bind_goods")
def erp_auto_bind_goods(body: dict = None):
    """自动绑定 BOM 行与 ERP 货品。"""
    return _erp_call("erp_auto_bind_goods", body=body or {})


@router.post("/fill/{key}")
def erp_fill_bom(key: str, body: dict = None):
    """从 ERP 回填编码到 BOM 行（按 fid 精确回填）。"""
    return _erp_call("erp_fill_bom", key=key, body=body or {})


@router.get("/link/{key}")
def erp_links(key: str):
    """获取 BOM 行与 ERP 货品的绑定关系。"""
    return _erp_call("erp_links", key=key)


@router.post("/link/{key}")
def erp_link(key: str, body: dict = None):
    """设置 BOM 行与 ERP 货品的绑定关系（人工绑定 / 解锁）。"""
    return _erp_call("erp_link", key=key, body=body or {})
