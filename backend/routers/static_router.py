# -*- coding: utf-8 -*-
"""根路径与静态资源路由（工具类，无 /api 前缀）。

为什么单开一个 router：`/`、`/logo.png`、`/user-icon.svg` 不能挂在已有的
`misc_router`（它 `prefix="/api"`，挂进去会变成 `/api/logo.png`）。

★ 2026-11-13（P1 T1.3/T1.4）：这三条**实现也搬到这里了**，不再走委托注入 ——
  它们的依赖只有 `WEB_DIR`，而 `WEB_DIR` 已下沉到 common/app_paths.py。
  剩下的 `/help` 仍用委托模式（依赖 `_load_docgen`，暂未下沉）。
⚠ 搬实现时同步删掉了 web_api 里的同名函数；如果别处还要调用它们，必须先补引用。
"""
import gzip as _gzip
import os
import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response

from common.app_paths import WEB_DIR

router = APIRouter(tags=["工具类"])

_IMPL = {}


def inject_core(impl):
    """主文件启动后注入真实实现函数表（目前只有 /help 走这条路）。"""
    global _IMPL
    _IMPL = dict(impl or {})


def _need(name):
    fn = _IMPL.get(name)
    if fn is None:
        # 503 而不是 200 空响应：注入漏了要立刻可见，不能静默返回错误内容
        raise HTTPException(503, "静态路由未注入实现：%s" % name)
    return fn


# index.html 现在 900KB 量级（SPA 全内联），每次刷新都全量重传就是「页面打开慢」的
# 第一笔开销。口径：
#   · Cache-Control 用 no-cache（每次都回源校验），不用 no-store —— no-store 会让
#     浏览器连 ETag 都不带，900KB 每次重新传一遍；改成可校验后没改动就是 304（0 字节体）。
#     「改了前端立刻生效」仍然成立：内容一变 ETag 就换号。
#   · 客户端接受 gzip 时给压缩体（900KB → ~200KB 量级），压缩结果按 (mtime,size) 缓存，
#     同一次改动只压一遍。
_INDEX_GZ = {}


def _http_date(seconds):
    """HTTP 日期（RFC 7231 IMF）：用标准库，不依赖 Starlette 私有函数。"""
    from email.utils import formatdate

    return formatdate(seconds, usegmt=True)


def _index_etag(stat_result):
    return '"idx-%x-%x"' % (stat_result.st_mtime_ns, stat_result.st_size)


def _index_gzipped(path, stat_result):
    stamp = (stat_result.st_mtime_ns, stat_result.st_size)
    body = _INDEX_GZ.get(stamp)
    if body is None:
        with open(path, "rb") as fh:
            raw = fh.read()
        body = _gzip.compress(raw, 6)
        _INDEX_GZ.clear()               # 只留当前版本：换文件不越攒越多
        _INDEX_GZ[stamp] = body
    return body


def _etag_matches(header_value, etag):
    """按 RFC 9110 宽松比对：允许 W/ 弱标记、多候选与 *。"""
    if not header_value:
        return False
    if header_value.strip() == "*":
        return True
    def norm(v):
        v = v.strip()
        return v[2:].strip() if v[:2] == "W/" else v
    want = norm(etag)
    return any(norm(part) == want for part in header_value.split(","))


# ★ 2026-11-26：HTML 里的 `?v=20261126m06` 是手改的版本号，历史上出现过两次
#   "CSS 改了、页面还是老的"—— 手改版本号会忘、也会撞上浏览器对内联引用的复用。
#   这里改成**启动后按文件 mtime 自动灌版本号**：改 css/js 不用再手工 bump，
#   而且 css/js 的 mtime 一起进 ETag，css 一动 HTML 必然重新下发。
_ASSET_VER_NAMES = ("workbench.css", "workbench-custom.css", "workbench.js")


def _asset_ver(name):
    """静态文件版本号：用 mtime 秒数，读不到就给空串。"""
    p = os.path.join(WEB_DIR, name)
    try:
        return str(int(os.stat(p).st_mtime))
    except OSError:
        return ""


def _html_with_versions(path):
    """把 HTML 里 `xxx.css?v=...` / `xxx.js?v=...` 的版本号替换成该文件真实 mtime。"""
    with open(path, "r", encoding="utf-8") as fh:
        html = fh.read()
    for name in _ASSET_VER_NAMES:
        ver = _asset_ver(name)
        if not ver:
            continue
        pat = "(" + re.escape(name) + r"\?v=)[0-9A-Za-z_.\-]+"
        html = re.sub(pat, lambda m, v=ver: m.group(1) + v, html)
    return html


def _html_file(filename, request: Request = None):
    """SPA / 工作台 HTML 的统一出口：no-cache + ETag + gzip，保留旧页行为。"""
    path = os.path.join(WEB_DIR, filename)
    if not os.path.isfile(path):
        raise HTTPException(404, "页面缺失：%s" % filename)
    stat_result = os.stat(path)
    html = _html_with_versions(path)
    vers = tuple(_asset_ver(n) for n in _ASSET_VER_NAMES)
    # ETag 必须把 css/js 的 mtime 算进去，否则"只改 css 不改 html"时 ETag 不变 → 304 旧页
    etag = '"idx-%x-%x-%s"' % (stat_result.st_mtime_ns, stat_result.st_size,
                               "".join(v or "0" for v in vers))
    stamp = (stat_result.st_mtime_ns, stat_result.st_size, vers)
    headers = {"Cache-Control": "no-cache", "ETag": etag,
               "Vary": "Accept-Encoding",
               "Last-Modified": _http_date(stat_result.st_mtime)}
    if request is not None and _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    body = html.encode("utf-8")
    accept = (request.headers.get("accept-encoding") if request is not None else "") or ""
    if "gzip" in accept.lower():
        packed = _INDEX_GZ.get(stamp)
        if packed is None:
            packed = _gzip.compress(body, 6)
            _INDEX_GZ.clear()               # 只留当前版本：换文件不越攒越多
            _INDEX_GZ[stamp] = packed
        headers["Content-Encoding"] = "gzip"
        return Response(content=packed, media_type="text/html; charset=utf-8", headers=headers)
    return Response(content=body, media_type="text/html; charset=utf-8", headers=headers)


@router.get("/")
def index(request: Request = None):
    """工作台是唯一入口；旧站 index.html 与 /embed/{page} 已整套下线（2026-11-25）。"""
    return _html_file("workbench.html", request)


@router.get("/workbench")
def workbench(request: Request = None):
    return _html_file("workbench.html", request)


# ★ 2026-11-27（P3）：workbench.js 480KB / 两份 css 各 78KB，原来 FileResponse 裸传：
#   既不压缩（跨机/无线直接多等 1~2s），也没有 ETag（no-cache 下每次刷新都全量重传）。
#   这里统一走「mtime+size 作 ETag + 接受 gzip 就给压缩体」，压缩结果按版本缓存。
_ASSET_GZ = {}


def _asset_gzip(path, stat_result):
    stamp = (stat_result.st_mtime_ns, stat_result.st_size)
    body = _ASSET_GZ.get(stamp)
    if body is None:
        with open(path, "rb") as fh:
            body = _gzip.compress(fh.read(), 6)
        _ASSET_GZ.clear()               # 只留当前版本，换文件不越攒越多
        _ASSET_GZ[stamp] = body
    return body


def _asset_response(path, media_type, request=None):
    """静态文本资源出口：no-cache + ETag(304) + 按 Accept-Encoding 给 gzip。"""
    stat_result = os.stat(path)
    etag = '"asset-%x-%x"' % (stat_result.st_mtime_ns, stat_result.st_size)
    accept = (request.headers.get("accept-encoding") if request is not None else "") or ""
    common = {"Cache-Control": "no-cache", "ETag": etag, "Vary": "Accept-Encoding"}
    if request is not None and _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=common)
    if "gzip" in accept.lower():
        common["Content-Encoding"] = "gzip"
        return Response(content=_asset_gzip(path, stat_result),
                        media_type=media_type, headers=common)
    return FileResponse(path, media_type=media_type, headers=common)


@router.get("/workbench.css")
def workbench_css(request: Request = None):
    p = os.path.join(WEB_DIR, "workbench.css")
    if not os.path.isfile(p):
        raise HTTPException(404, "workbench.css 缺失")
    return _asset_response(p, "text/css", request)


@router.get("/workbench-custom.css")
def workbench_custom_css(request: Request = None):
    p = os.path.join(WEB_DIR, "workbench-custom.css")
    if not os.path.isfile(p):
        raise HTTPException(404, "workbench-custom.css 缺失")
    return _asset_response(p, "text/css", request)


@router.get("/workbench.js")
def workbench_js(request: Request = None):
    p = os.path.join(WEB_DIR, "workbench.js")
    if not os.path.isfile(p):
        raise HTTPException(404, "workbench.js 缺失")
    return _asset_response(p, "application/javascript; charset=utf-8", request)


def _brand_icon():
    """品牌 favicon 文件（web/favicon.png）。"""
    return os.path.join(WEB_DIR, "favicon.png")


@router.get("/favicon.ico")
def favicon():
    """浏览器默认请求；有品牌图就复用，没有就给 204，避免控制台 404 噪声。"""
    p = _brand_icon()
    if os.path.isfile(p):
        return FileResponse(p, media_type="image/png",
                            headers={"Cache-Control": "public, max-age=86400"})
    return Response(status_code=204)


@router.get("/favicon.png")
def favicon_png():
    """HTML <link rel="icon"> 引用的品牌图标。"""
    p = _brand_icon()
    if not os.path.isfile(p):
        raise HTTPException(404, "favicon 缺失")
    return FileResponse(p, media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


@router.get("/logo.png")
def logo():
    """导航栏品牌 Logo。

    为什么单开一条路由而不用 StaticFiles：web/ 目录从来没有做过静态挂载
    （index.html 本身走 FileResponse），为一张 11KB 的图新挂一个静态目录不划算；
    而且本项目在 StaticFiles + 中文路径上踩过坑，显式 FileResponse 更稳。
    """
    p = os.path.join(WEB_DIR, "sofor-logo.png")
    if not os.path.isfile(p):
        raise HTTPException(404, "logo 缺失")
    return FileResponse(p, media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


@router.get("/user-icon.svg")
def user_icon():
    """顶栏「用户登录」头像图标（免密登录入口）。"""
    p = os.path.join(WEB_DIR, "user-icon.svg")
    if not os.path.isfile(p):
        raise HTTPException(404, "用户图标缺失")
    return FileResponse(p, media_type="image/svg+xml",
                        headers={"Cache-Control": "public, max-age=86400"})


@router.get("/help")
def help_page():
    return _need("help_page")()
