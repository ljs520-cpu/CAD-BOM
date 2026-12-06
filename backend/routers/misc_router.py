# -*- coding: utf-8 -*-
"""工具类路由（委托模式）：图片、文档、通用表格、费用/损耗、规则、词表、状态、登录。

本模块只做 HTTP 参数解析与错误翻译，真实实现由主文件 inject_core 注入，
避免循环导入，保证与主文件单一事实来源一致。
"""
import os
import re
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse
from sqlalchemy import text as _sql_text

from common import master_data_crud as _crud
from backend.routers.delegate import Delegate

router = APIRouter(prefix="/api", tags=["工具类"])

# ★ 2026-11-08 P1 修复：本模块改成「委托模式」时把**边界安全校验一起删掉了**。
#   现在 web_api.py 的 @app.* 路由注册在前、抢先命中，所以线上暂时没暴露；
#   但只要挂载顺序一变（本项目 11-07 刚因注册顺序出过 P0），未校验的
#   表名 / 图片 token 就会直接打到实现层。HTTP 边界自己必须守住白名单。
# UTF-8 Chinese paths + selection directories + content hashes exceed 128 chars.
# Bound encoded paths while retaining the alphabet and decoded-root checks.
_IMG_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,512}$")
# 非 base64 的历史直传 token（旧链接 /api/img/img1）只能是短文件名；
# 长到 200+ 字符又不解码成相对路径的串，一律判格式非法（400），别落到 404 去。
_IMG_RAW_TOKEN_MAX = 128
_TABLE_META_SQL = ("SELECT COLUMN_NAME, DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS "
                   "WHERE TABLE_NAME = :t ORDER BY ORDINAL_POSITION")


def _assert_table(table):
    """SQL Server 表名不能绑定参数，只能白名单；不在 TABLE_META 里一律 400。"""
    if table not in _crud.TABLE_META:
        raise HTTPException(400, "非法表名：%s" % table)
    return table

_delegate = Delegate()
inject_core = _delegate.inject
_call = _delegate.call


# ---------- 图片服务 ----------
def _img_token_subpath(token):
    """base64url token → 相对子路径；解不出 / 不像路径时返回 None（不做安全判断，只做形状）。

    只用于「是不是一个 base64 子路径 token」的形状判断；真正的根目录白名单与
    穿越检查仍由 serve_img / 回落分支的归一化路径完成（单一职责，不重复实现）。
    """
    import base64
    _t = (token or "").strip()
    if not _t:
        return None
    try:
        _dec = base64.urlsafe_b64decode(
            _t + "=" * (-len(_t) % 4)).decode("utf-8")
    except Exception:                                        # noqa: BLE001
        return None
    _p = _dec.replace("\\", "/")
    if "/" not in _p or _p.startswith("/") or ".." in _p.split("/"):
        return None
    return _p


@router.get("/img/{token}")
def get_image(token: str, size: Annotated[int, Query(ge=0, le=4096)] = 0,
              theme: Literal["original", "dark", "light"] = "original",
              request: Request = None):
    """获取图片（token 支持 base64 子路径，含路径穿越防护）。

    错误分工（2026-11-19 收紧）：400 = token 本身不合法（含 '/', '..', 空串、
    超长无意义串）；404 = token 合法但文件不存在（由 serve_img 给出）。
    """
    # ../、绝对路径分隔符、超长 token 一律在边界挡掉，别指望下游兜底。
    token = (token or "").strip()
    if not _IMG_TOKEN_RE.fullmatch(token):
        raise HTTPException(400, "非法图片 token")
    # 形状校验：base64 子路径必须解出「含 / 的相对路径」；解不出的是历史直传短名。
    # 短名有长度上限（旧链接 img1 这类），长串既不是 base64 子路径也不是短名 → 400。
    _sub = _img_token_subpath(token)
    if _sub is None and len(token) > _IMG_RAW_TOKEN_MAX:
        raise HTTPException(400, "非法图片 token")
    if _delegate.get("serve_img") is None:
        # 未注入时的安全回落：token 已过白名单，拼出的文件名不含 '/' 或 '..'
        from common.app_config import upload_dir as _upload_dir

        base = _upload_dir()
        img_path = os.path.normpath(os.path.join(base, f"{token}.png"))
        if not (img_path == base or img_path.startswith(base + os.sep)):
            raise HTTPException(400, "非法图片 token")
        if not os.path.isfile(img_path):
            raise HTTPException(404, "图片不存在")
        if size or theme != "original":
            # 回落分支也必须按 size/theme 出图：直接把 8K 原图当缩略图回给浏览器，
            # 等于把「图纸加载不出来」原样复现一遍。
            from common.drawing_preview import drawing_preview
            try:
                img_path = drawing_preview(img_path, size=size, theme=theme)
            except (OSError, ValueError) as exc:
                raise HTTPException(400, "图片预览生成失败") from exc
        return FileResponse(img_path, media_type="image/png")
    response = (_call("serve_img", token=token, size=size, theme=theme)
                if size or theme != "original" else _call("serve_img", token=token))
    etag = response.headers.get("etag")
    if request is not None and etag and etag == request.headers.get("if-none-match"):
        from fastapi.responses import Response
        return Response(status_code=304, headers={
            key: response.headers[key] for key in ("etag", "cache-control", "last-modified")
            if key in response.headers})
    return response


# ---------- 文档服务 ----------
@router.get("/doc/{kind}")
def get_doc(kind: str):
    """现场生成说明文档（guide / product / dev）。"""
    return _call("doc", kind=kind)


# ---------- 通用表格 CRUD ----------
@router.get("/table/meta")
def table_meta(table: str = ""):
    """获取表格元数据；指定 table 时用绑定参数读该表的列类型（表名只走白名单）。"""
    if table:
        _assert_table(table)
        try:
            from common import db_common as _db
            with _db.engine().connect() as c:
                rows = c.execute(_sql_text(_TABLE_META_SQL), {"t": table}).mappings().all()
            return {"ok": True, "table": table, "columns": [dict(r) for r in rows]}
        except HTTPException:
            raise
        except Exception as e:                                    # noqa: BLE001
            raise HTTPException(500, f"元数据读取失败：{type(e).__name__}: {e}")
    return _call("table_meta")


@router.get("/table/{table}")
def table_list(table: str, page: int = 1, limit: int = 50,
               order: str = "", q: str = "", file: str = "", filters: str = ""):
    """通用表格分页查询（搜索 / 按图纸过滤 / 字段筛选）。

    filters = JSON 数组 [{"col":"sort_code","val":"002"}]，列名后端白名单校验。
    """
    _assert_table(table)
    return _call("table_read", table=table, page=page, limit=limit,
                 order=order, q=q, file=file, filters=filters)


@router.post("/table/{table}")
def table_create(table: str, body: dict = None):
    """通用表格新增/更新（委托主文件 table_upsert，真实落库）。"""
    _assert_table(table)
    return _call("table_upsert", table=table, body=body or {})


@router.delete("/table/{table}")
def table_delete(table: str, request: Request, body: dict = None):
    """通用表格删除（委托主文件 table_delete，真实落库）。"""
    _assert_table(table)
    return _call("table_delete", table=table, request=request, body=body)


# ---------- 费用参数 ----------
@router.get("/overhead")
def get_overhead():
    """获取期间费用比例。"""
    return _call("overhead_read")


@router.post("/overhead")
def set_overhead(body: dict = None):
    """保存期间费用比例。"""
    return _call("overhead_write", payload=body or {})


# ---------- 综合损耗率 ----------
@router.get("/waste")
def get_waste():
    """获取综合损耗率（全局 + 分项）。"""
    return _call("waste_read")


@router.post("/waste")
def set_waste(body: dict = None):
    """保存综合损耗率。"""
    return _call("waste_write", payload=body or {})


# ---------- 业务规则 ----------
@router.get("/biz-rules")
def biz_rules():
    """获取业务规则。"""
    return _call("biz_rules_read")


@router.post("/biz-rules")
def biz_rules_write(body: dict = None):
    """保存一条业务规则。"""
    return _call("biz_rules_write", payload=body or {})


# ---------- 术语表 ----------
@router.get("/glossary")
def glossary(q: str = ""):
    """词表总览。"""
    return _call("glossary_read")


@router.post("/glossary")
def glossary_save(body: dict = None):
    """改一组词表（id + words；edge_sides 再带 group_key）。

    前端不拼规则内部结构：词表 id → rule_key / 字段路径的映射在后端（glossary_save），
    免得前端要知道「锁纹理词其实是 nesting.grain_locked_words」这种实现细节。
    """
    return _call("glossary_save", payload=body or {})


# ---------- 图纸状态（具体路径须在 /status/{key} 之前注册） ----------
@router.get("/status/transitions")
def status_transitions():
    """状态机合法迁移规则。"""
    return _call("status_transitions")


@router.get("/status/list")
def status_list():
    """所有图纸状态列表。"""
    return _call("status_list")


@router.get("/status/{key}")
def status_get(key: str):
    """获取单张图纸状态。"""
    return _call("status_read", key=key)


@router.put("/status/{key}")
def status_set(key: str, body: dict = None):
    """设置图纸状态。"""
    return _call("status_set", key=key, body=body or {})


# ---------- 用户登录 ----------
@router.post("/user/login")
def user_login(body: dict = None, request: Request = None):
    """免密登录（按工号优先，名字兜底）。"""
    return _call("user_login", body=body or {}, request=request)


# ---------- 颜色字典（数夫 COPM_ClrMst） ----------
_color_cache = {"rows": None, "ts": 0.0}

@router.get("/dict/colors")
def dict_colors(refresh: int = 0):
    """颜色字典：优先读本地 erp_dict_color（同步后秒回），本地空才回源 ERP。

    ★ 2026-11-25 用户口径「加个颜色表」：颜色库已在 biz_erp_dict 落库，
      这里不再每次直连 ERP；本地还没同步时才回退到原 COPM_ClrMst 拉取。
    """
    import time as _time
    try:
        from business_logic import biz_erp_dict as _bd
        if refresh:
            _bd.reset_colors_cache()
        # ★ 2026-11-25 用户实报「新增的颜色没拉到页面」：默认 limit=2000 只回了前
        #   2000 个颜色（本地 6559 个），按代号排序后新增的颜色被截断。颜色字典很小
        #   且下拉需要全量，这里显式取全，截止口径仍由 list_colors 缓存控制。
        local = _bd.list_colors(limit=100000)
        rows = [{"name": r.get("name", ""), "code": r.get("code", "")}
                for r in (local.get("rows") or [])]
        if rows:
            return {"ok": True, "rows": rows, "count": len(rows),
                    "cached": not bool(refresh)}
    except Exception:                                             # noqa: BLE001
        pass                       # 本地表没建好/没同步 → 走下面的 ERP 回退
    if not refresh and _color_cache["rows"] is not None:
        if _time.time() - _color_cache["ts"] < 600:
            return {"ok": True, "rows": _color_cache["rows"], "cached": True}
    try:
        from common import sfapi_client
        r = sfapi_client.get_form_inter_data(
            form_code="COP011_FrmClr",
            inter_code="COPM_ClrMst",
            return_fields="fClrName,fClrCode",
            oth_where="1=1",
        )
        if not r.get("ok"):
            raise HTTPException(502, f"ERP 颜色字典拉取失败：{r.get('message') or '未知错误'}")
        rows = r.get("rows") or []
        # 规范化：[{name, code}]
        out = []
        for row in rows:
            name = str(row.get("fClrName") or row.get("fclrname") or "").strip()
            code = str(row.get("fClrCode") or row.get("fclrcode") or "").strip()
            if name or code:
                out.append({"name": name, "code": code})
        _color_cache["rows"] = out
        _color_cache["ts"] = _time.time()
        return {"ok": True, "rows": out, "cached": False, "count": len(out)}
    except HTTPException:
        raise
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"颜色字典接口异常：{type(e).__name__}: {e}")
