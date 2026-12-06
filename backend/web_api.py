# -*- coding: utf-8 -*-
"""
CAD → BOM 智能体 · Web 界面（FastAPI + 原生 HTML/CSS/JS）
============================================================
浅色卡片界面：拖拽上传 CAD 图纸、解析（VLM 模型 / DWG 模式识别 / 清单模式）、
解析历史、BOM 确认（树 + 明细 + 派生视图 + 大图，支持增删改查）、
基础数据 CRUD（按文件名过滤）、历史估价看板、24 项自检、VLM 配置。
核心计价逻辑全部来自 backend/engine_bom.py（本文件零重复实现）。

运行：python web_gui.py   →  http://127.0.0.1:8011 （本机）
局域网访问（2026-11-19 用户口径：默认开启、不需要口令）：
    默认监听 0.0.0.0（所有网卡），本机 IP 直接可访问 http://<本机局域网IP>:8011/
    只给本机用时：set WEB_HOST=127.0.0.1
    口令机制已移除（WEB_API_TOKEN 不再生效）。
  本地排障要看 /docs：set WEB_DOCS=1。
"""
import os
import io
import re
import sys
import base64
import json
import inspect
import threading
import time
import importlib.util
import hashlib
import datetime

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from typing import Any, Dict, List
import uvicorn

# ---------- 操作日志（2026-11-07） ----------
from business_logic.biz_operation_log import log as _op_log
from business_logic.biz_operation_log import (
    ACTION_LOGIN, ACTION_DELETE_RECORD,
)
# ---------- 缓存（Redis 优先，自动降级内存） ----------
from business_logic.biz_cache import cache_get, cache_set, cache_delete
from business_logic.biz_row_gap import is_price_gap as _is_price_gap
from business_logic.biz_row_gap import warm_prices as _warm_gap_prices


def invalidate_cad_tree_cache(key):
    """删除本图纸所有历史/当前树缓存版本。

    ★ 2026-11-30（用户实报「填了单价，又要处理缺口」）：
      树缓存键 2026-11-30 从 v12 升到 v13，但补价/保存/取号等失效点仍只删
      v3/v12，下一页继续命中旧 v13 的 gap_flags → 用户填完单价仍被催补价。
      这里统一收口所有版本，新增版本只改这一处。
    """
    for _prefix in ("cad_tree_v3:", "cad_tree_v12:", "cad_tree_v13:",
                    "cad_tree_v14:", "cad_tree_v26:", "cad_tree_v27:",
                    "cad_tree_v28:", "cad_tree_v29:", "cad_tree_v30:", "cad_tree_v31:",
                    "cad_tree_v32:"):
        try:
            cache_delete(_prefix + str(key))
        except Exception:                                      # noqa: BLE001
            pass

# ---------- 载入估价核心（本文件只做界面与转发，不重复计价逻辑） ----------
_DIR = os.path.dirname(os.path.abspath(__file__))
# ★ 2026-10-16（引擎物理迁移）：引擎已迁入 backend/engine_bom.py、CAD 解析器迁入
#   backend/cad_parser.py，二者就在本文件所在目录；而 web/ 静态资源、docs/、
#   config_overlay.json、schema.sql 都在**项目根**。故 HERE 统一取项目根
#   （= 本文件所在目录 backend/ 的上一级），所有资源路径相对项目根拼。
HERE = os.path.dirname(_DIR)
# 2026-10-19：诊断日志统一收进 logs/，避免根目录被运行时文件污染
os.makedirs(os.path.join(HERE, "logs"), exist_ok=True)
# 短名模块（图纸前置检查 / 解析模式说明 / 报价落库 / BOM树状表 …）与 business_logic 包都在项目根，
# 故必须在下面这些短名 import 之前把项目根放进 sys.path。
if HERE not in sys.path:
    sys.path.insert(0, HERE)
SRC = os.path.join(HERE, "backend", "engine_bom.py")
_spec = importlib.util.spec_from_file_location("cad_bom_core", SRC)
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)

# ★ 2026-11-11 代码审查：引擎门面「补齐」——生产运行期防 AttributeError。
#   web_api 以 spec_from_file_location("cad_bom_core") 加载引擎，之后所有 m.xxx 调用
#   都按名解析。引擎做 import 精简时，一旦删掉某个仍在用的 re-export，
#   `m.attach_mat_display` 之类会直接 AttributeError，而调用点被 try/except 静默吞掉
#   → 界面上「材质显示名」悄悄没了，日志里没有堆栈，极难定位（实测已发生）。
#   这里从**真实定义模块**把仍需用到的符号补进 m：引擎没导出就补，导出了就不动。
#   跨模块依赖一律懒加载（本项目铁律，防循环导入）。
def _patch_engine_facade():
    from backend import bom_master_data as _bmd
    for _name in ("attach_mat_display", "attach_mat_erp_code",
                  "enrich_material_rows", "material_display_map"):
        if not hasattr(m, _name) and hasattr(_bmd, _name):
            setattr(m, _name, getattr(_bmd, _name))


_patch_engine_facade()


def _boot_stamp():
    """启动指纹：把引擎关键文件的 mtime 打进日志。

    为什么加：引擎在**进程启动时**一次性载入（importlib exec_module），之后改文件
    不重启不生效。2026-10-19 实录——服务进程冻结在修复前的代码上，用户连撞
    NameError/0 部件，而日志看不出进程有多旧。现在启动时打印各文件 mtime，
    「日志里的错误」与「代码修复时间」一对照就知道要不要重启。
    """
    import datetime as _dt
    _parts = []
    for _rel in ("backend/engine_bom.py", "backend/cad_parser.py",
                 "business_logic/biz_cad_recognize.py",
                 "business_logic/biz_bom_pipeline.py",
                 "frontend/biz_frame_render.py"):
        try:
            _mt = os.path.getmtime(os.path.join(HERE, _rel))
            _parts.append("%s=%s" % (_rel.split("/")[-1],
                                     _dt.datetime.fromtimestamp(_mt).strftime("%m-%d %H:%M:%S")))
        except Exception:
            _parts.append("%s=?" % _rel.split("/")[-1])
    print("[boot] 引擎载入完成（PID %d）｜代码指纹：%s｜改代码后必须重启服务才生效"
          % (os.getpid(), " ".join(_parts)), flush=True)


_boot_stamp()

# ---------- 2026-10-06 新增三个能力模块 ----------
from business_logic import biz_drawing_preflight as pf      # 解析前的图纸体检（CAD 需要具备什么条件）
from docs import 解析模式说明 as pm      # 三种解析模式的说明（界面/接口/文档同源）
from business_logic import biz_cost_quote as qt          # 报价落库：算出来的价真正写进数据库
from business_logic import biz_bom_sheet_export as bt         # BOM 树状表落库 + Excel 导出（确认后的树要存档）
# （2026-10-15 web_api 薄化步1）越层业务正文下沉到业务逻辑区，界面只留同名转发壳：
from business_logic import biz_process_routing as _zpr   # 工序名归一 / 工序列表重建
from business_logic import biz_cad_recognize as _zcad     # 源 DWG/DXF 定位
from business_logic import biz_vlm_parse as _zvlm         # VLM 原始报错 → 中文动作提示
from business_logic import biz_gap_detect as _zgaps       # 记录页缺口 / 订单号 / 价目表装配
from business_logic import biz_confirm as _cfm            # 人工确认态 + AI 反馈闭环（确认样本库）
from common import cancel_ctx as _cx                      # 取消上下文：把 cancel_event 带到引擎内层
from common import user_ctx as _ux                        # 用户上下文：把「谁点的解析」带到落库层
from common import run_log as _rl                         # 2026-11-19：统一运行日志（logs/run）
# ★ 关键：让报价落库复用本文件的引擎实例。否则它是 import 进来的第二份 材料算价主函数，
#   主数据缓存 / 费率配置各存一份，会出现「改了单价，重算还是老价」。
qt.m = m

# ★ 2026-11-13（P1 T1.3）：路径常量下沉到 common/app_paths.py，router 才能自己算路径
# UPLOAD_DIR 是 common/app_paths.py 里的 **import 期快照**，这里只保留兼容引用；
# 运行时一律走 _upload_root()（live 口径），别再新增对快照的直接读取。
from common.app_paths import WEB_DIR  # UPLOAD_DIR 快照引用已删（统一走 _upload_root() live 口径）
from common.num_parse import money2 as _money2   # 2026-11-23 金额统一口径（与报价/BOM 落库同口径）
from common.material_tags import normalize_material_tag as _mtag


def _upload_root():
    """当前生效的上传目录（live 口径，跟 config_app.json / 环境变量走）。

    ★ 2026-11-14 P2-3：以前这里和下面的 /files 挂载都读 app_paths 的 import 期
    快照 `UPLOAD_DIR`，而 `_preflight_target` 早已改走 live 的
    `common.app_config.upload_dir()` → 同一个目录两套口径：storage.upload_dir /
    环境变量 CAD_BOM_UPLOAD_DIR 改过之后，会出现「上传落在这里、静态服务和体检
    回退去那里找」。统一走本函数；快照只留兼容引用。
    """
    from common.app_config import upload_dir as _upload_dir
    return _upload_dir()


os.makedirs(_upload_root(), exist_ok=True)


# ---------- ★ 2026-10-15：控制台句柄失效不再拖垮业务 ----------
class _TolerantStream:
    """包装 stdout/stderr：写不进去就静默丢弃，绝不抛异常。

    故障实录：后台起的 web_gui.py，父进程管道被回收后 stdout 句柄失效，
    引擎算价时 `_flush_gaps()` 的一句 print() 在 flush 时抛
    `OSError: [Errno 22] Invalid argument`（Windows 对失效句柄的报错），
    被 _valuation_for 的 except 吞成「估价失败」—— 实测 HLBT15 / R1 /
    Module Sofa-Seat module 三张图**数据完全正常**，重启进程即全部恢复。
    一句日志打印绝不该让整张图纸算不出价，故在进程启动时统一装这层保护。
    """

    def __init__(self, inner):
        self._inner = inner

    def write(self, s):
        try:
            return self._inner.write(s)
        except (OSError, ValueError):
            return len(s) if isinstance(s, str) else 0

    def flush(self):
        try:
            self._inner.flush()
        except (OSError, ValueError):
            pass

    def isatty(self):
        try:
            return self._inner.isatty()
        except (OSError, ValueError):
            return False

    def __getattr__(self, name):
        return getattr(self._inner, name)


for _sn in ("stdout", "stderr"):
    _cur = getattr(sys, _sn, None)
    if _cur is not None and not isinstance(_cur, _TolerantStream):
        setattr(sys, _sn, _TolerantStream(_cur))

# ---------- 访问策略 ----------
# ★ 2026-11-19（用户口径「我不需要 token 的逻辑，本机 IP 要能访问」）：
#   ① 默认监听 0.0.0.0，本机 IP / 局域网直接可访问；
#   ② 口令机制已整体移除：不再读 WEB_API_TOKEN / web_api_token，不再有 401/403 校验；
#   ③ 只给本机用：set WEB_HOST=127.0.0.1；
#   ④ 文档页仍默认关闭（/docs、/openapi.json 会把全部接口结构暴露给能连上端口的人）。
_WEB_DOCS = os.getenv("WEB_DOCS", "").strip() == "1"
from fastapi.responses import JSONResponse as _JSONResponse


class _SafeJSONResponse(_JSONResponse):
    """把 DXF 读出来的孤立代理项还原成正常中文再编码。

    ★ 2026-12-02（用户实报「图纸检查失败: Internal Server Error」）：
      `整装图纸订单.dwg` 的文字层有 70 处 `\\udce8\\udcbd\\udca8` —— GBK/UTF-8
      字节被 surrogateescape 解码后的残留（这三个本该是「轨」）。业务函数本身
      正常返回，是 JSONResponse.render() 的 `.encode("utf-8")` 抛
      UnicodeEncodeError，uvicorn 只吐纯文本 500，前端只看到 Internal Server Error。
      这里先按 surrogateescape 写回原始字节、再按 utf-8 解码：
      \\udce8\\udcbd\\udca8 → E8 BD A8 → 「轨」；仍不合法才退化成 �。
    """

    def render(self, content) -> bytes:
        s = json.dumps(content, ensure_ascii=False, allow_nan=False,
                       indent=None, separators=(",", ":"))
        try:
            return s.encode("utf-8")
        except UnicodeEncodeError:
            return (s.encode("utf-8", "surrogateescape")
                     .decode("utf-8", "replace").encode("utf-8"))


app = FastAPI(
    title="CAD识别",
    docs_url="/docs" if _WEB_DOCS else None,
    redoc_url="/redoc" if _WEB_DOCS else None,
    openapi_url="/openapi.json" if _WEB_DOCS else None,
    default_response_class=_SafeJSONResponse,
)


# ---------- 全局异常处理（2026-11-07 优化：不再静默吞错） ----------
import logging as _logging
import traceback as _tb_mod

# ★ 2026-11-11 代码审查：模块级 logger。影响业务数字/数据完整性的 except
#   一律用 `_api_log.warning(..., exc_info=True)`，不允许 `except: pass`。
#   纯装饰性（图标/排序/配色）的静默必须标注 `# silent-by-design: <原因>`。
#   ★ 名字不能叫 `_log`：:375 行会把 task_manager 的 `_log()` 函数导入本模块，
#     同名会覆盖成函数对象，调 `.warning()` 直接 AttributeError（已踩）。
_api_log = _logging.getLogger("cad_bom.api")


@app.middleware("http")
async def _global_exception_log(request, call_next):
    """统一捕获所有未处理异常，写入日志，避免静默失败。"""
    import logging
    _logger = logging.getLogger("cad_bom.api")
    try:
        response = await call_next(request)
        return response
    except Exception as e:
        _logger.error(
            f"API未捕获异常 | {request.method} {request.url.path} | {type(e).__name__}: {e}\n{_tb_mod.format_exc()}"
        )
        raise

# ---------- 响应出口脱敏（2026-11-07 审计 R1） ----------
# 本文件有 118 处把异常对象拼进对外文案（HTTPException(500, f"…{e}") /
# {"ok":False,"error":str(e)}），明细常含连接串、绝对路径、SQL 片段。
# 逐点改会误伤「缺少业务主键」这类必须给用户看的中文校验提示，且回归面过大，
# 故统一在 HTTP 响应出口拦：只脱敏含异常技术特征的文案，业务提示原样放行；
# 原始明细 + trace 写服务端日志。WS_DEBUG_ERRORS=1 全量回显（本地排障用）。
# ★ 定义在 _global_exception_log 之后 → 注册顺序更靠外，能包住所有响应。
from common.api_errors import (                                  # noqa: E402
    expose_detail as _expose_detail,
    sanitize_payload as _sanitize_payload,
)


@app.middleware("http")
async def _error_sanitize_mw(request, call_next):
    response = await call_next(request)
    if _expose_detail():
        return response
    # 只碰 JSON：图片 / Excel / HTML / 流式下载一律原样放行
    if "application/json" not in response.headers.get("content-type", ""):
        return response
    try:
        if hasattr(response, "body"):
            raw = response.body
        else:
            raw = b"".join([chunk async for chunk in response.body_iterator])
    except Exception:                                            # noqa: BLE001
        return response                       # body 尚未消费成功，原样放回
    # ★ 快速路径：成功响应（非 5xx 且体里没有错误字段）不做 JSON 解析，
    #   避免给 /api/table/* 这类大响应每次都加一次 loads/dumps 开销。
    if response.status_code < 500 and not any(
            k in raw for k in (b'"error"', b'"detail"', b'"msg"',
                               b'"message"', b'"reason"')):
        return _json_out(request, response, raw)
    try:
        data = json.loads(raw)
    except Exception:                                            # noqa: BLE001
        # 解析不了也要重建：body_iterator 已消费，直接 return response 会返回空 body
        return _json_out(request, response, raw)
    where = f"{request.method} {request.url.path}"
    changed = _sanitize_payload(data, where, response.status_code)
    return _json_out(
        request, response,
        json.dumps(data, ensure_ascii=False).encode("utf-8") if changed else raw,
    )


def _rebuild_json_response(response, raw: bytes):
    """body_iterator 一旦被消费就必须重建 Response，否则客户端拿到空 body。

    用 raw_headers 逐条 append（不用 dict），保住 set-cookie 这类可重复 header。
    content-length / content-type 由 Response 自己按新 body 重算。
    """
    from starlette.responses import Response as _Resp
    _skip = {b"content-length", b"content-type"}
    resp = _Resp(content=raw, status_code=response.status_code,
                 media_type="application/json",
                 background=getattr(response, "background", None))
    for k, v in getattr(response, "raw_headers", []):
        if k.lower() not in _skip:
            resp.raw_headers.append((k, v))
    return resp


# ---------- JSON 出口 gzip（2026-11-27 P3） ----------
# BOM 树 605KB、/api/history 体积也不小，局域网无所谓，跨机/无线是实打实的秒级。
# 只压已物化 body 的 application/json；图片、Excel、HTML、流式下载原样放行。
#
# ⚠ 2026-11-27 实测坑：原来单独注册一条 `@app.middleware` 做 gzip，body 永远拿不到 ——
#   本项目已有多条 BaseHTTPMiddleware，`call_next` 返回的是 _StreamingResponse（没有
#   .body），于是中间件静默跳过，605KB 的树照样裸传。改为在 `_error_sanitize_mw`
#   已经物化 body 的位置顺手压缩（那里本来就要读 body 做错误脱敏）。
_GZIP_MIN_BYTES = 1024


def _json_out(request, response, raw: bytes):
    """JSON 出口：脱敏后重建 + 客户端收 gzip 且体积够大时压缩。"""
    resp = _rebuild_json_response(response, raw)
    try:
        if len(raw) < _GZIP_MIN_BYTES:
            return resp
        if "gzip" not in (request.headers.get("accept-encoding") or "").lower():
            return resp
        if response.headers.get("content-encoding"):
            return resp
        import gzip as _gz
        packed = _gz.compress(raw, 6)
        if len(packed) >= len(raw):
            return resp
        out = Response(content=packed, status_code=response.status_code,
                       media_type="application/json",
                       background=getattr(response, "background", None))
        for k, v in getattr(resp, "raw_headers", []):
            if k.lower() in (b"content-length", b"content-type", b"content-encoding",
                             b"vary"):
                continue
            out.raw_headers.append((k, v))
        out.raw_headers.append((b"content-encoding", b"gzip"))
        out.raw_headers.append((b"vary", b"Accept-Encoding"))
        return out
    except Exception:                                            # noqa: BLE001
        return resp


# ---------- 挂载拆分的路由模块（2026-11-07 拆分） ----------
# ⚠️ 注意：路由挂载必须放在文件末尾，等所有辅助函数定义完之后再注入
# 这里先只启用不依赖内部函数的基础 router，复杂的在文件末尾统一挂载
from backend.routers import config_router
config_router.inject_engine(m)
app.include_router(config_router.router)

# 基础数据（材料/工艺/单位/分类等）的 16 个路径由本文件下方的真实实现直接注册，
# 不再单独建 router：早期的 basic_data_router 是重复坏副本（含多个不存在的函数名、
# 错误返回契约，且会因注册顺序抢占正确实现），已删除整个文件。

# ---------- ★ 2026-11-05 全局表格重构：引入 Jinja2 + 静态资源 ----------
# 静态资源（tables.css / col-resize.js 等）
STATIC_DIR = os.path.join(WEB_DIR, "static")
if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
# Jinja2 模板（用原生 jinja2.Environment，绕过 fastapi.templating.Jinja2Templates
# 在 starlette 新版里的缓存 bug：TypeError: unhashable type: 'dict'）
_TEMPLATE_DIR = os.path.join(HERE, "templates")
if os.path.isdir(_TEMPLATE_DIR):
    from jinja2 import Environment, FileSystemLoader
    _tpl_env = Environment(loader=FileSystemLoader(_TEMPLATE_DIR), autoescape=True)
else:
    _tpl_env = None


# ---------- Pydantic 请求模型（FastAPI 自动校验 + 生成 OpenAPI 文档） ----------
# extra="ignore"：前端多传/少传字段都不报错，向后兼容现有请求体。
class VLMConfigIn(BaseModel):
    """/api/config 写入体：VLM 连接配置。"""
    model_config = ConfigDict(extra="ignore")
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    enable_thinking: bool = False    # 2026-10-14：思考模式开关


class OverheadIn(BaseModel):
    """/api/overhead 写入体：费用比例（销售/管理/财务/损耗率）。"""
    model_config = ConfigDict(extra="ignore")
    rates: dict = {}
    file: str = ""          # 可选：当前图纸文件名，改完费率顺带重新算价入库


class PreflightIn(BaseModel):
    """/api/preflight 写入体：解析前的图纸体检。"""
    model_config = ConfigDict(extra="ignore")
    path: str = ""
    unit: str = "auto"
    mode: str = "vlm"
    # ★ 2026-10-29：体检对象改为「当前文件」。前端点「数据库解析记录」切换当前文件后，
    #   只上发 key（文件名），由后端回溯该记录入库时记的原始图纸路径，不再体检上一次上传的那份。
    key: str = ""

# ---------- 任务管理（已提取到 backend/task_manager.py） ----------
# ★ 2026-11-08 修复（全量测试 14 个收集期 ImportError / 服务无法启动）：
#   task_manager 实际导出的是带下划线的 _log/_progress/_set_error/_get_error，
#   旧代码却写 log/progress/set_error/get_error → ImportError: cannot import
#   name 'log'。与 backend/utils.py、stdout_capture.py 的导入口径保持一致。
from backend.task_manager import (
    _TASKS, _FILE_LOCKS, _PARSE_LOCK, _lock_key,
    _task, _new_task, _req_user,
    _release_file_lock, _new_model3d_task,
    _log, _progress, _set_error, _get_error, current_filename,
    # ★ 2026-11-08：拆分层未做**兼容再导出**，旧调用方（含回归测试、外部脚本）
    #   `import web_api; web_api._thread_task.set(tid)` 直接 AttributeError。
    #   底层 ContextVar 必须是同一个对象，否则任务日志路由不到池线程。
    _thread_task,
)

# ---------- stdout 捕获（已提取到 backend/stdout_capture.py） ----------
from backend.stdout_capture import capture_stdout as _capture_stdout
from backend import stdout_capture as _stdout_capture
# 兼容再导出：这两个容器由 capture_stdout 原地增删（不重新赋值），
# 直接持有同一对象即可让旧调用方观察到「捕获已释放」状态。
_CAP_WRITERS = _stdout_capture._CAP_WRITERS
_CAP_REAL = _stdout_capture._CAP_REAL


# ⚠ 2026-10-12 删除 _heartbeat（心跳线程）。
#   正解是让引擎自己上报真实节点，每个阶段推进时 pct/stage 都会变。


# ★ 2026-11-13 T1.3/T1.4：`/` `/logo.png` `/user-icon.svg` 的**声明与实现**都已搬到
#   backend/routers/static_router.py（依赖只有 WEB_DIR，已下沉到 common/app_paths.py）。
#   这三条不走委托注入，web_api 里不再保留同名函数。


# ---------- 工具函数（已提取到 backend/utils.py） ----------
from backend.utils import (
    build_vlm_client as _build_vlm_client,
    provision_gaps_after_parse as _provision_gaps_after_parse,
    tb_log_path as _tb_log_path,
)


# ---------- 概览 / 上传（已搬入 parse_router.py） ----------
# 以下路由已搬入 parse_router.py，此处删除旧实现：
# - /api/overview
# - /api/upload


def _worker_mark(msg):
    """2026-10-14 诊断打点：worker 停在 67% 却无异常、未落库 —— 必须知道它走到哪。

    现象：`running=False / stage=完成 / pct=100 / error 空 / done_key 空`，
    说明进了 finally，但既没走完（done_key 没设）也没异常。只可能是
    BaseException（SystemExit 之类）或线程被杀。打点落盘一眼看出断点。

    2026-11-24：有解析任务上下文时，打点并入该图纸的归集日志
    （logs/parse/<图纸名>.log，tag=mark）；无任务上下文才回落共享 worker_mark.log。"""
    _fn = current_filename()
    if _fn:
        try:
            from common import parse_log as _pl
            _pl.append_line(_fn, msg, tag="mark")
            return
        except Exception:              # noqa: BLE001 — silent-by-design: 归集写失败回落共享文件
            pass
    try:
        # 2026-10-20：日志路径改读配置（common/app_config.py → config_app.json）
        from common.app_config import log_path as _lp
        _mark = _lp("worker_mark")
    except Exception:              # noqa: BLE001 — silent-by-design: 配置读取失败回落默认路径
        _mark = os.path.join(HERE, "logs", "worker_mark.log")
    try:
        with open(_mark, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
    except Exception:              # noqa: BLE001 — silent-by-design: 打点写入失败不打断解析
        pass


def _worker_preflight(path, mode, force, force_reason):
    """worker 起手探测（_parse_worker() 起手段，2026-10-15 本文件内部结构优化）。

    所有模式统一先探测模型连通性（连不上立即中止，不静默降级）；vlm/img 在此建 VLM
    client（漏建 → 下游拿到 client=None 会静默返回 0 部件且不报错）；按模式/开关打印横幅。
    返回 (client, ok)：ok=False 表示已写任务 error（_set_error）且已打印原因，调用方应立即 return。
    """
    # ★ 2026-10-13 用户硬约束：解析开始先探测模型连通性，连不上立即中止
    #   （「没成功不进行下一步」），不再像以前那样静默降级到纯矢量解析、
    #   让用户以为跑完了其实 AI 没调。所有模式统一先 ping，连不上直接 return。
    _cx.check_cancelled()                     # 2026-10-21：探测前先看是否已取消
    _ok, _detail = m.check_vlm_online()
    _cx.check_cancelled()                     # 探测最长 60s（慢端点）—— 回来先看是否已被取消
    # ★ 2026-10-26：慢端点（探活超时但已连上）也放行 —— 只提示、不中止：
    #   旧口径把「探活超时」判成「模型未连接」→ 解析 15 秒即中止（内网 qwen 端点 ping 就要 52s，
    #   等于一次都跑不起来，用户看到的却是「未识别出任何部件」）。
    _log(("🔌 已连接视觉模型：" if _ok else "❌ 模型未连接：") + _detail)
    if not _ok:
        # ★ 2026-12-02：CAD 模式「矢量解析为主、AI 补缺口」——模型限流(429)/不可用
        #   不该连坐纯几何解析（实测 429 时整单中止，连图里有几个板件都看不到）。
        #   明确告警后按纯矢量继续（非静默降级：日志里能看到 AI 语义层已跳过）。
        if mode == "cad":
            _log("⚠ CAD 模式继续纯矢量解析：AI 语义层本次跳过（几何/BOM 规则照常）")
        else:
            _set_error(_detail)
            return None, False
    if _detail.startswith("⚠"):
        _log("⏱ 端点较慢，本次解析可能需要较长时间（可换更快的模型或在「配置」页调大超时）")
    # ★ 2026-12-02：连得上 ≠ 能读图。文本模型接图片会返 200 + 空内容，文字 ping 照样通过；
    #   选成默认后整场解析只剩几何层（A12 实测部件 26→11、14 行只有 3 行有规格、示意图全废），
    #   267 秒后看结果才发现。这里用一张内嵌小图实测，不通就明确报错，不浪费一整轮解析。
    if _ok:
        _vis_ok, _vis_detail = _zvlm.probe_vision()
        if not _vis_ok:
            if mode == "cad":
                _log("⚠ " + _vis_detail + "；CAD 按纯矢量解析继续，AI 语义层跳过")
            else:
                _set_error(_vis_detail)
                _log("❌ " + _vis_detail)
                return None, False
        else:
            _log(_vis_detail)
    # 2026-10-09：demo（演示数据）模式已下线，整个分支删除。
    # 想验证链路请直接上传一张真实图纸，或跑 python backend/engine_bom.py --self-test
    # vlm 要真实调用视觉大模型，必须在这里把 client 建出来；
    # 漏了这步 → 下游拿到 client=None 会静默返回 0 部件且不报错（曾踩此坑）
    client = None
    if mode in ("vlm", "img", "genbom"):
        client, err = _build_vlm_client(m)
        if err:
            _set_error(err)
            _log("❌ " + err)
            return None, False
        _log(f"🔌 已连接视觉模型 {m.CONFIG.get('vlm', {}).get('model', '')}")
    if mode == "cad":
        # ★ 2026-10-13 修正：解析开始已统一探测模型连通性（见上方门禁），连不上不会到这里。
        #   因此不再有「未配置模型→警告继续」分支：要么已连上、AI 必跑，要么早已中止。
        _vc = m.CONFIG.get("vlm", {}) or {}
        _log("🗂 DWG/DXF 模式识别：①解析层 → ②预处理层 → ③语义层"
             f"（模型 {_vc.get('model','')}；矢量解析为主，AI 补缺口）")
    if force:
        _log("🔁 已开启「强制识别图纸」（触发来源：%s）：忽略缓存、重新识图"
             % (force_reason or "用户勾选"))
    _log(f"📂 开始解析：{os.path.basename(path)}（模式 {mode}）")
    if mode == "cad":
        # ★ 2026-11-19：解析一开头就把「本进程里有没有删除护栏钩子」摊开。没有这一行，
        #   服务器上的表现就是「5% 之后莫名失败、0 部件」，排查成本极高。
        from common import delete_guard as _dgw
        _dgn = _dgw.detect()
        if _dgn:
            _log("⚠ " + _dgn + "。临时文件清理已按尽力而为处理（删不掉不影响解析结果）")
    return client, True


def _log_parse_failure(e):
    """解析线程常规异常诊断（_parse_worker() `except Exception` 段，2026-10-15 本文件内部结构优化）。"""
    _set_error(f"{type(e).__name__}: {e}")
    # 2026-10-10：把 traceback 也打进日志 —— 只给一行「TypeError: xxx」
    # 用户根本无从判断是配置错、网络超时还是模型返回异常。
    import traceback
    _tb = traceback.format_exc()
    _log(f"❌ 解析失败：{_get_error()}")
    for ln in _tb.strip().splitlines()[-6:]:
        _log("   " + ln)
    # 2026-10-14 诊断：线程内异常除了进日志，再落盘一份完整 traceback。
    # （排查「日志停在 67%、error 为空、没落库」这类被吞掉的失败时必须留证据）
    # 2026-11-24：按图纸文件归集（logs/parse/<图纸名>_parse_traceback.log，追加不覆盖）。
    try:
        from common import parse_log as _pl
        if not _pl.write_traceback(current_filename(), _tb, "parse_traceback"):
            with open(_tb_log_path("parse_traceback"), "w",
                      encoding="utf-8") as _f:
                _f.write(_tb)
    except Exception:                                        # noqa: BLE001
        pass
    _log("💡 常见原因：① 模型 base_url/api_key 未配置或失效 ② 页面太多/图片过大导致超时"
         " ③ 网络不通。可在「配置」页降低每批页数或改用本地模型。")


def _log_base_exception(e):
    """解析线程 BaseException 诊断（_parse_worker() `except BaseException` 段，2026-10-15 本文件内部结构优化）。"""
    # 2026-10-14 诊断：SystemExit / KeyboardInterrupt / MemoryError 之类不走
    # `except Exception`，会直接落到 finally → 界面只看到「完成但没结果」。
    import traceback
    _set_error(f"{type(e).__name__}: {e}")
    _worker_mark("!! BaseException: %s\n%s" % (_get_error(), traceback.format_exc()))
    try:
        from common import parse_log as _pl
        if not _pl.write_traceback(current_filename(), traceback.format_exc(),
                                   "parse_traceback"):
            with open(_tb_log_path("parse_traceback"), "w",
                      encoding="utf-8") as _f:
                _f.write(traceback.format_exc())
    except Exception:                                        # noqa: BLE001
        pass


def _finish_parse(path, res, t0):
    """解析成功收尾（_parse_worker() 成功段，2026-10-15 本文件内部结构优化）。

    建构件树 → 落库（键=图纸名）→ 登记内容摘要 → 补缺口 → 完成日志。
    """
    _progress(85, "建构件树")
    product, parts, missing = res
    _progress(92, "落库 / 补数据缺口")
    n_asm = len((product or {}).get("children") or [])
    # ★ 2026-11-19（用户口径「树形统计只分部件和外购材料，自制的一律算部件」）：
    #   口径唯一实现见 common/bom_row_count.py（前端 isBuyRow / 落库快照 / 这里共用），
    #   避免三处各写一套判据再对不上。
    from common.bom_row_count import split_counts as _split_counts
    n_self, n_buy = _split_counts(parts, [{}] * n_asm)
    n_part = len(parts or [])          # 总行数（含外购）—— 落库自检与空结果守卫仍按总行数
    n_gap = len(missing or [])
    _log(f"🌲 已建构件树：部件 {n_self} 个（自制）· 外购材料 {n_buy} 个 · {n_gap} 项数据缺口")
    # 落库键：统一用文件名（bom 清单模式已删除，不再按图号成组）。
    # ★ 2026-10-12（用户口径：按图纸解析）：勾选大分区/图框只影响本次解析范围，
    #   落库键**永远=图纸名**，不再生成 #sel: 独立键 —— 旧版同一张图会落两条记录
    #   （全量 + 勾选子集），界面列表里就是「数据重复了」。
    key = os.path.splitext(os.path.basename(path))[0]
    st = _task()
    if st:
        st["done_key"] = key
    # 2026-10-14：解析成功后登记「内容 → 结果键」，同名/改名副本下次直接复用
    try:
        _dg2 = m.file_digest(path)
        if _dg2:
            m.register_content_digest(_dg2, key, n_part)
    except Exception as _e:                                    # noqa: BLE001
        _log("（内容索引登记跳过：%s）" % type(_e).__name__)
    # 2026-10-13：图纸要求（技术要求/工艺要求）折叠面板已按用户指令下线，
    #   STATE["requirements"] 与相关展示逻辑一并移除。
    _t_prov = time.time()
    _provision_gaps_after_parse(m, key)          # 解析完仅补本地基础数据缺口；不调用 ERP 取号
    _log(f"⏱ [计时] 自动补缺口（基础数据维护）用时 {time.time()-_t_prov:.1f}s")
    # ★ 2026-10-26：0 部件时不能谎报「已落库」—— 旧逻辑 0 部件也打印成功，
    #   用户以为解析好了，点开却是「未识别出任何部件」（实测 26040271 混油门单）。
    if n_part == 0:
        _log(f"⚠ 本次解析「{key}」**0 个部件**（原因见上方 [cad] 日志：AI 未配置/超时/未返回部件）；"
             f"库里已有的旧数据**未被覆盖**")
        try:
            _rl.event("parse.empty_result", status="warn", duration_s=time.time() - t0,
                      outs={"parts": 0, "gap": n_gap},
                      extra={"key": key, "note": "0 部件：解析成功但无产出（旧数据未覆盖）"})
        except Exception:                                    # noqa: BLE001
            pass
    else:
        _log(f"✅ 已落库为「{key}」（总用时 {time.time()-t0:.1f}s），可到 BOM 确认 页查看")
        try:
            _rl.event("parse.persisted", outs={"key": key, "parts": n_part,
                                              "self": n_self, "buy": n_buy, "gap": n_gap},
                      duration_s=time.time() - t0,
                      extra={"note": "建树 + 落库 + 补缺口完成后"})
        except Exception:                                    # noqa: BLE001
            pass
        # ★ 2026-11-05（用户：解析完成时落库报价快照）：解析成功且确有部件 → 立即算价入库，
        #   估价列表首屏直接复用快照（不再 14 张「未估价占位」）。save_quote→compute_quote
        #   只读刚落库的 BOM 树算价（model-free），在后台 worker 线程跑，不阻塞界面。
        #   快照失败绝不影响「解析成功」——只记日志，不抛异常。
        try:
            _t_sq = time.time()
            _sq = qt.save_quote(key, actor="解析完成", note="解析完成自动落库报价快照")
            if _sq.get("ok"):
                _log(f"💾 已落库报价快照（合计 ¥{round(_sq.get('total', 0) or 0, 2)}，"
                     f"{_sq.get('part_count', 0)} 件 / {_sq.get('gap_count', 0)} 缺口），用时 {time.time() - _t_sq:.1f}s")
            else:
                _log(f"⚠ 报价快照落库跳过：{_sq.get('error', '算价失败')}")
            # 2026-11-21：算术矛盾此前只在 item["arithmetic_check"] 里，没人读 ——
            #   解析阶段就矛盾（明细材料费 ≠ 头材料费 / 行小计 ≠ 材料+人工）是最高价值的
            #   诊断信号，落到日志里才有机会被修。
            _ae = _sq.get("arithmetic_errors") or []
            if _ae:
                _log("⚠ 报价算术校验矛盾 %d 项：%s" % (len(_ae), "；".join(_ae[:3])))
            try:
                _rl.event("quote.snapshot", status=("ok" if _sq.get("ok") else "error"),
                          duration_s=time.time() - _t_sq,
                          outs={"ok": bool(_sq.get("ok")),
                                "total": _sq.get("total"),
                                "part_count": _sq.get("part_count"),
                                "gap_count": _sq.get("gap_count")},
                          error=(None if _sq.get("ok") else str(_sq.get("error") or "算价失败")))
            except Exception:                                # noqa: BLE001
                pass
        except Exception as _e:                                 # noqa: BLE001
            _log(f"⚠ 报价快照落库异常（已忽略，不影响解析结果）：{type(_e).__name__}: {_e}")

        # ★ 2026-11-24（用户口径「在解析的时候就生成示意图，没必要分两步、有步骤重复」）：
        #   解析落库后立刻按**刚落库的同一份 BOM** 生成总装三维示意（轴测图 + B-Rep/GLB +
        #   交互预览页），BOM 页与 3D 页进来直接命中缓存秒开，不再让用户手动点「📊 总装3D建模」，
        #   也避免同一份图纸「解析一次、3D 再读一次尺寸」的重复。
        #   use_ai=False：尺寸全部取 BOM 确认值，不重复调模型读图/补尺寸。
        # ★ 2026-11-25（用户实报「解析过程没有产生 3D」）：首次失败自动按 force 重试一次
        #   （OpenCASCADE 子进程偶发被并发/重启打断），重试仍失败才降级为「可手动生成」。
        try:
            _t_asm = time.time()
            from frontend import biz_assembly_diagram as _asm_d

            def _asm_log(_m):
                _log("🖼 " + str(_m))

            def _asm_prog(_p, _s):
                _progress(min(97, 92 + int((float(_p or 0)) * 5 / 100.0)), "示意图 · %s" % (_s or ""))

            _asm_r = _asm_d.build(key, view="iso", use_ai=False, force=False,
                                  log=_asm_log, progress=_asm_prog)
            if not _asm_r.get("ok"):
                _log("⚠ 示意图首次生成未成功：%s → 自动重试一次（force=True）"
                     % (_asm_r.get("reason") or "未知原因"))
                _asm_r = _asm_d.build(key, view="iso", use_ai=False, force=True,
                                      log=_asm_log, progress=_asm_prog)
            if _asm_r.get("ok"):
                _st_asm = _asm_r.get("stats") or {}
                _log("🖼 示意图已生成（总装三维 · %d 件 · 包络 %s×%s×%s mm · %s），用时 %.1fs%s"
                     % (int(_st_asm.get("parts") or 0),
                        round(float((_asm_r.get("spec") or {}).get("W") or 0)),
                        round(float((_asm_r.get("spec") or {}).get("D") or 0)),
                        round(float((_asm_r.get("spec") or {}).get("H") or 0)),
                        _asm_r.get("layout_mode") or "", time.time() - _t_asm,
                        "（命中缓存）" if _asm_r.get("from_cache") else ""))
            else:
                _log("⚠ 示意图未生成：%s（解析结果已保存，可在 BOM 浮窗点「生成当前页」重试）"
                     % _asm_r.get("reason", "未知原因"))
        except Exception as _e:                                # noqa: BLE001
            _log("⚠ 示意图生成异常（不影响解析结果）：%s: %s"
                 % (type(_e).__name__, str(_e)[:160]))


def _parse_worker(task_id, path, mode, force=False, frame_indices=None, zone_indices=None,
                  force_reason="", pre_logs=None, skill_prompt="", skill_target="",
                  skill_ids=None):
    # ★ 2026-10-16c：用 ContextVar 携带 task_id，使本线程（及其 contextvars 子线程，
    #   如 vlm_parse_pages 的批并发池线程）内所有 _log/_progress/_set_error 都落到
    #   正确的任务状态上——并发多任务互不串台，批内日志也不再静默丢失。
    _tok = _thread_task.set(task_id)
    st = _TASKS.get(task_id)
    if not st:
        _thread_task.reset(_tok)
        return
    # ★ 2026-10-21：取消事件进 ContextVar —— VLM 识图批并发 / LibreDWG 子进程 /
    #   语义层等内层节点可无签名侵入地 check_cancelled()，不必等整段跑完。
    _ctok = _cx.set_cancel_event(st["cancel"])
    # ★ 2026-10-24：发起人进 ContextVar —— 深层 db_save_parse 据此写「解析人」，
    #   不必给十余个落库调用点逐个加参数。线程不继承父线程 ContextVar，
    #   所以必须在 worker 线程内自己绑（值从任务态取，任务态在 /api/parse 里写）。
    _utok = _ux.set_user(st.get("user_code", ""), st.get("user_name", ""))
    st.update(running=True, key="", done_key="", error="", log=list(pre_logs or []),
              pct=0, stage="准备中", started_at=time.time(), last_tick=time.time())
    # ⚠ 不再 st["cancel"].clear()：那会清掉「请求已返回、worker 刚启动时用户就点了取消」
    #   的取消指令（事件在 _new_task 创建时本就是干净的）。
    # update 之后再判一次，避免竞态把刚取消的任务重新标成 running。
    if st["cancel"].is_set():
        st.update(running=False, error="__CANCELLED__", stage="已取消")
        _release_file_lock(st["filename"], task_id)
        _thread_task.reset(_tok)
        _cx.reset_cancel_event(_ctok)
        _ux.reset_user(_utok)
        return
    t0 = time.time()
    # ★ 2026-10-22（用户口径：专家×技能页选的必须生效）：所选技能挂到本次解析上下文，
    #   CAD 侧由 cad_skill_expert 装配专家规则 + 跑所选专家机检。ContextVar 按线程隔离，
    #   并发解析的技能选择互不串台；下方 finally 复位。
    try:
        from backend import cad_skill_expert as _cse
        _sk_tok = _cse.set_active_skills(skill_ids or [])
    except Exception:                                        # noqa: BLE001
        _cse, _sk_tok = None, None
    _trace = None                                            # 2026-11-19：运行日志句柄（起手前为空）
    try:
        # ★ 2026-12-03（服务器部署「重新解析找不到原图」）：解析前把原图固化到 upload_dir。
        #   浏览器上传的图本来就在 upload_dir → 直接复用（0 拷贝）；文件夹/历史路径进来的
        #   图才落一次（同卷 os.link 硬链接，跨卷才 copy），之后 pdf_path 永远指向服务器副本。
        try:
            from backend.upload_service import ensure_source_copy as _ensure_src
            _src = _ensure_src(path, os.path.splitext(os.path.basename(path))[0])
            if _src and _src != path:
                _log("📌 原图已固化到上传目录：%s" % os.path.basename(_src))
                path = _src
                st["file"] = _src
        except Exception as _se:                                 # noqa: BLE001
            _log("⚠ 原图固化跳过：%s: %s" % (type(_se).__name__, _se))
        _worker_mark("worker start: %s mode=%s force=%s task=%s"
                     % (os.path.basename(path), mode, force, task_id))
        # 起手探测（连通性门禁 / 建 VLM client / 模式横幅）——下沉 _worker_preflight（本文件内部结构优化）
        # ★ 2026-11-04：force=True → 主动删缓存产物（解析中间文件 / model3d / assembly），
        #   不是只 skip cache。清完后从 process_one_pdf 开始跑，引擎内部的 _FACTS_VER /
        #   _try_reuse 都走正常 fresh 路径。
        # ★ 2026-12-01：不再删 cad_parse_result 主记录。重解析要几分钟，旧实现先 DELETE
        #   会导致历史列表在这段时间少一条；force 已跳过复用，结束由 db_save_parse 覆盖。
        if force:
            _key = os.path.splitext(os.path.basename(path))[0]
            _manual_n = _purge_manual_rows_on_reparse(_key)
            if _manual_n:
                _log("🧹 重解析清理人工新增行 %d 条（避免旧行混进新 BOM/3D）" % _manual_n)
            # ★ 2026-11-25：初版用 include_asm=False 保旧图，副作用是重解析命中旧 3D 缓存；
            #   现改为 meta —— 只删装配缓存签名（*.json / *.occt.sig），PNG/GLB/STEP/STL
            #   先留着。解析成功后 _finish_parse 一定按新 BOM 重建；失败/被打断时旧图仍可看。
            _cleared = _clear_all_cache_for_key(_key, include_asm="meta")
            _log("🧹 清缓存：%d 条（%s）" % (len(_cleared),
                  "、".join(os.path.basename(c) if not c.startswith("DB") else c for c in _cleared[-3:])))
        client, _pre_ok = _worker_preflight(path, mode, force, force_reason)
        if not _pre_ok:
            return
        _cx.check_cancelled()
        # ★ 2026-11-19：本次解析的运行日志（logs/run/<时间>_<模式>_<文件名>.jsonl/.log）
        _trace = _rl.start_run("parse", path, key=os.path.splitext(os.path.basename(path))[0],
                               mode=mode, force=bool(force), task_id=task_id,
                               force_reason=force_reason or "",
                               user=st.get("user_name") or "")
        _trace.event("parse.options", outs={"mode": mode, "force": bool(force),
                                           "frame_indices": len(frame_indices or []),
                                           "zone_indices": len(zone_indices or []),
                                           "skills": len(skill_ids or [])})
        # 解析主流程：把引擎内部的 print 诊断实时转发到前端日志（解决「日志太少」），
        # 同时把 cancel 事件传给引擎，使其在阶段边界能响应「取消解析」。
        if skill_prompt:
            _log("🧠 本次采用解析技能（target=%s），已用其提示词覆盖默认模板" % (skill_target or "any"))
        with _capture_stdout():
            # progress_cb → 引擎内部阶段进度实时回推界面（渲染 / 分批识图 / 归一化 …）
            _worker_mark(">>> process_one_pdf 进入")
            _t_parse = time.time()
            res = m.process_one_pdf(path, mode, client, force=force,
                                    cancel_event=st["cancel"], progress_cb=_progress,
                                    frame_indices=frame_indices,
                                    zone_indices=zone_indices,
                                    skill_prompt=skill_prompt, skill_target=skill_target,
                                    skill_ids=skill_ids)
            _worker_mark("<<< process_one_pdf 返回")
            _log("⏱ [计时] 识图+归一（含 VLM 调用）用时 %.1fs" % (time.time() - _t_parse))
            try:
                _seq = list(res) if isinstance(res, (list, tuple)) else [res]
                _prod = _seq[0] if len(_seq) > 0 else None
                _parts0 = _seq[1] if len(_seq) > 1 else None
                _missing = _seq[2] if len(_seq) > 2 else None
                _trace.event("parse.process_one_pdf", duration_s=time.time() - _t_parse,
                             ins={"path": os.path.basename(str(path)), "mode": mode},
                             outs={"parts": len(_parts0 or []),
                                   "missing": len(_missing or []),
                                   "product": (_prod.get("product_name")
                                               if isinstance(_prod, dict) else None)},
                             extra={"note": "引擎 process_one_pdf 的返回（落库前）"})
            except Exception:                                        # noqa: BLE001
                pass
            if st["cancel"].is_set():
                raise InterruptedError("用户取消了解析")
            # 成功收尾（建构件树 / 落库 / 登记内容摘要 / 补缺口 / 完成日志）——下沉 _finish_parse
            _finish_parse(path, res, t0)
    except InterruptedError:
        st["cancel"].set()
        _set_error("__CANCELLED__")
        _log("🛑 已取消解析（已停止后续处理）")
        if _trace is not None:
            _trace.event("parse.cancelled", status="skip", ins={"path": os.path.basename(str(path))})
    except Exception as e:                                   # noqa: BLE001
        if _trace is not None:
            _trace.error("parse.failed", e, duration_s=time.time() - t0,
                         ins={"path": os.path.basename(str(path)), "mode": mode})
        if st["cancel"].is_set():
            # 取消过程中被上层包装/转换出来的异常，一律记为「已取消」，别让界面报成解析失败
            _set_error("__CANCELLED__")
            _log("🛑 已取消解析（%s）" % type(e).__name__)
        else:
            _log_parse_failure(e)          # 常规异常诊断 ——下沉本文件 helper（内部结构优化）
    except BaseException as e:                               # noqa: BLE001
        if _trace is not None and not isinstance(e, Exception):
            _trace.error("parse.base_exception", e, duration_s=time.time() - t0)
        if st["cancel"].is_set():
            _set_error("__CANCELLED__")
            _log("🛑 已取消解析")
        else:
            _log_base_exception(e)         # BaseException 诊断 ——下沉本文件 helper（内部结构优化）
    finally:
        _worker_mark("finally: error=%r done_key=%r task=%s"
                     % (_get_error(), st.get("done_key"), task_id))
        st["running"] = False
        _cancel = st["cancel"].is_set()
        st["pct"] = 100 if (not st["error"] and not _cancel) else st["pct"]
        st["stage"] = "已取消" if _cancel else ("完成" if not st["error"] else "失败")
        if _trace is not None:
            # 收尾状态：ok / skip（取消）/ error（失败）；总耗时与最终产出规模一次写清
            _trace.close(status=("skip" if _cancel else ("error" if st.get("error") else "ok")),
                         outs={"done_key": st.get("done_key") or "",
                               "error": st.get("error") or ""})
        # 释放文件名锁（仅当仍指向本任务），允许同名文件被再次解析
        _release_file_lock(st["filename"], task_id)
        if _cse is not None and _sk_tok is not None:
            _cse.reset_active_skills(_sk_tok)
        _thread_task.reset(_tok)   # 同线程 reset，任务上下文不残留
        _cx.reset_cancel_event(_ctok)
        _ux.reset_user(_utok)


def _resolve_parse_force(body, mode):
    """解析请求的「强制识别 / 分区 / 图框」归一（parse() 纯归一分支，2026-10-15 本文件内部结构优化）。

    返回 (force, force_reason, frame_indices, zone_indices)。优先级：
    用户勾选强制 > 用户明确不强制 > 后端自动强制（勾了分区/图框必重跑）。
    注：内部 `_log` 直写 STATE 日志，消息与顺序保持原样。
    """
    # force_user = 用户自己勾的；force = 最终生效值（可能被下面自动强制顶成 True）。
    #   force_reason 会带进 worker 日志，用户一眼看出「是谁开的强制」。
    force_user = bool(body.get("force", False))
    # 2026-10-15：force_off = 前端「改为不强制（沿用缓存）」的**显式反向意图**。
    #   勾了大分区时后端默认自动强制（缓存按文件名复用，不重跑会出老结果），
    #   但用户要求「选了大分区，我也可以在前端取消强制」。优先级：
    #   用户勾选强制 > 用户明确不强制 > 后端自动强制。
    force_off = bool(body.get("force_off", False))
    force = force_user
    force_reason = "用户勾选「强制识别图纸」" if force_user else ""
    # frame_indices：前台勾选的图框下标。给了 ≠ 空表才算「用户已显式选择」，
    # 空 list 表示不干预（沿用后台自动判定），语义上要和「一个都没勾」区分开。
    _fi = body.get("frame_indices") or None
    _zi = body.get("zone_indices") or None
    # 2026-10-15：分区/图框只对 DWG/DXF 有意义。旧实现不看 mode → 在 cad 勾过分区后
    #   切到 vlm/img，前端那栏被隐藏、勾选却残留上发 → 后端无条件自动强制重识图
    #   （实测 _worker_mark.log 13 次解析全部 force=True，PDF/PNG 也中招）。
    if mode != "cad":
        _fi, _zi = None, None
    if _fi is not None:
        _fi = [int(x) for x in _fi]
        # ⚠ 与缓存冲突：结果按文件名复用，勾选变了但文件名没变就不会重跑。
        #   这里自动按强制处理，避免出现「改了勾选，出来的还是老样子」。
        if not force and not force_off:
            force = True
            force_reason = "已勾选指定图框（勾选变了必须重跑，否则出来的还是老样子）"
        # 同时勾了分区时，最终图纸数 = 分区内图框 ∩ 勾选图框（后端取交集），
        # 这里说清楚，别让用户以为 40 张都会解析。
        _log("🖼 本次勾选 %d 个图框%s" % (len(_fi),
             "（将与勾选的分区取交集）" if _zi else ""))
    # zone_indices：前台勾选的大分区下标（客户方案/方案图纸/生产图纸，见 /api/cad/frames 的 zones）。
    # 与 frame_indices 同口径：空 list = 不干预 = 解析整个 DWG。
    if _zi is not None:
        _zi = [int(x) for x in _zi]
        if not force and not force_off:
            force = True
            force_reason = "已勾选大分区（分区过滤结果按文件名缓存，不重跑会出老结果）"
        if _zi:
            _log("🗺 本次只保留勾选的 %d 个分区矢量（别区线条/文字/属性块整体剔除）：%s"
                 % (len(_zi), _zi))
    if force_off and not force:
        _log("⏭ 已按前端选择取消强制：本次沿用已有 / 缓存结果（勾了分区也不重跑）")
    return force, force_reason, _fi, _zi


def _try_reuse_same_content(path, key0):
    """同内容图纸结果复用（parse() 同内容复用段，2026-10-15 本文件内部结构优化）。

    内容 SHA1 命中已有结果 → 整份复制（一次模型都不调，故不受 VLM 门禁约束）。
    命中且复用成功返回响应 dict；未命中 / 复用失败返回 None（调用方继续走正常解析流程）。
    """
    try:
        _dg = m.file_digest(path)
        _hit = m.find_same_content(_dg, exclude_key=key0) if _dg else None
    except Exception:                                    # noqa: BLE001
        _dg, _hit = "", None
    if not _hit:
        return None
    _src_key, _src_payload = _hit
    st = _task()
    if st:
        st.update(running=False, done_key=key0, error="", log=list(st["log"]),
                  pct=100, stage="完成（复用同内容结果）",
                  started_at=time.time(), last_tick=time.time())
    _log("♻️ 该文件内容与「%s」完全一致（SHA1 %s…）→ 直接复用其解析结果，不重新识图"
         % (_src_key, str(_dg)[:8]))
    # 复用分支在**请求线程**里落库 → 这里就地绑一次发起人（worker 分支由 _parse_worker 绑）
    _utok = _ux.set_user(st.get("user_code", ""), st.get("user_name", "")) if st else None
    try:
        _ok2, _np, _na = m.clone_parse_result(_src_payload, key0, path, src_key=_src_key,
                                              log=st["log"] if st else None)
    finally:
        _ux.reset_user(_utok)
    if _ok2:
        m.register_content_digest(_dg, key0, _np)
        _provision_gaps_after_parse(m, key0)  # 同内容复用同样只补本地基础数据，不调用 ERP 取号
        _log("✅ 已落库为「%s」（%d 个部件，含 %d 个装配结构，与「%s」逐字段一致）"
             % (key0, _np, _na, _src_key))
        return {"ok": True, "reused_from": _src_key, "done_key": key0,
                "parts": _np, "assemblies": _na}
    _log("⚠️ 复用失败 → 转为正常解析流程")
    return None


def skills_list():
    """技能注册表：返回内置专家技能 + 已配置的 VLM 模型列表。

    前端三处用到：①「专家 × 技能」卡页展示；②「开始解析」技能选择器（applies=parse）；
    ③「生成三维模型」技能选择器（applies=model3d）+ 模型选择器（models）。
    提示词文本不下发前端（体积大），选中后由后端按 id 取。

    ★ 2026-10-18：附 triggers / gotchas / check_count（L1 触发层 + Gotchas）。
      卡页据此展示「何时该用它」与「这个专家会挑什么毛病」——
      让技能选择从"看名字猜"变成"看触发条件对不对"。

    ★★ 2026-11-07 首屏提速（实测本接口 240ms / 125KB，`list_models` 冷启 0.4s）：
      ① **`_method_md` 是重字段**（18 个技能合计 47KB，占整个响应 81%），而前端
         列表页/gallery/选择器**一个字都没用到**它 —— 它只在「看方法」弹窗里用，
         那个弹窗本来就走 `/api/skills/{id}` 拿全量。所以列表接口里剔除掉，
         只留 `method_len`（方法论字数，卡页要显示「N 字方法论」这类摘要）。
         实测响应 57KB → 10KB，序列化 + 传输接近归零。
      ② `enable_thinking` 等模型字段前端只用 id/name/model/is_default/has_key，
         保持原样不动（体积可忽略），避免影响三维模型选择器。
      ★ 语义不变：想看完整方法论 → `GET /api/skills/{id}`（rendered_prompt + method 都在）。"""
    from business_logic import biz_skills as _SK
    skills = _SK.list_skills(with_detail=True)
    # 剔除重字段，只留长度摘要（前端卡页若要显示字数，读 method_len 即可）
    for _s in skills:
        _md = _s.pop("_method_md", None)
        try:
            _s["method_len"] = len(str(_md or ""))
        except Exception:                                    # noqa: BLE001
            _s["method_len"] = 0
    models = _SK.list_models()
    return {"ok": True, "skills": skills, "models": models,
            "active_model": _SK.active_model()}


def skill_detail(skill_id: str):
    """单个技能的完整方法论（弹窗「看方法」用）。

    返回结构化 method（目标/步骤/材料词表/单位口径/工序口径/硬规则/正例/校验项）
    + 由该 method 渲染出的实际提示词全文 —— 保证「展示的方法」==「下发的指令」。"""
    from business_logic import biz_skills as _SK
    s = _SK.get_skill(skill_id)
    if not s:
        raise HTTPException(404, "技能不存在：" + skill_id)
    m = s.get("method") or {}
    # 渲染实际下发的提示词：可组合片段走合成体，完整策略直接用自身 prompt
    try:
        if s.get("composable"):
            rendered, tgt = _SK.compose_prompt([skill_id], s.get("applies") or "parse")
        else:
            rendered, tgt = (s.get("prompt") or ""), (s.get("target") or "")
    except Exception:
        rendered, tgt = (s.get("prompt") or ""), (s.get("target") or "")
    s.pop("domain_block", None)
    return {"ok": True, "skill": s, "method": m,
            "rendered_prompt": rendered, "target": tgt,
            "checks": m.get("checks") or []}


def skill_recommend(body: dict):
    """按内容推荐品类专家（文件名 / 图纸说明 / 物料名均可）。

    通用性关键：不该要求用户记住"沙发该选哪个专家"——按文本自动挑。

    ★ 2026-10-18：改为**可解释推荐** —— 同时返回每个技能的置信度与命中依据
      （品类词/触发词/材料词各命中什么、几次）。理由：对齐业界置信度路由实践，
      置信度若不给依据，用户无法判断该不该信这个自动决策；
      前端可据此显示"为什么推荐"，而不是黑盒给一个数组。"""
    from business_logic import biz_skills as _SK
    text = str(body.get("text") or "")
    applies = str(body.get("applies") or "parse")
    detail = _SK.recommend_skills_detail(text, applies)
    ids = [d["id"] for d in detail]
    # 与 recommend_skills_detail 保持同一份结果（它内部已做 expand_required）
    return {"ok": True, "ids": ids,
            "detail": detail,
            "skills": [s for s in _SK.list_skills(applies) if s["id"] in ids]}


def skills_match(body: dict):
    """按「专家匹配规则」自动选默认专家（文件名 / 图纸类型 / 内容）。

    用户口径（2026-11-26）：上传弹窗不再要求手工勾选专家；由后端按设置页的
    `skill_match_rules` 决定默认组合，前端只展示匹配结果。解析入口也调用同一个
    匹配器，预览与实际解析不会出现两套逻辑。
    """
    from business_logic import biz_skill_match as _SM
    filename = str((body or {}).get("filename") or "")
    if not filename:
        import os as _os
        filename = _os.path.basename(str((body or {}).get("path") or ""))
    mode = str((body or {}).get("mode") or "vlm").strip().lower()
    content = str((body or {}).get("content") or "")
    return _SM.match(filename=filename, mode=mode, content=content)


def skill_validate(body: dict):
    """输出后机检：按所选技能的方法论复核大模型产出的 BOM 行。

    body: {"skills":["exp_sofa",...], "rows":[{"name","spec","unit","process"},...]}
    返回 {"ok","issues","stats","repair_prompt"}；repair_prompt 非空表示建议定点复问。"""
    from business_logic import biz_skills as _SK
    ids = body.get("skills") or []
    if not isinstance(ids, list):
        ids = [ids] if ids else []
    rows = body.get("rows") or []
    res = _SK.validate_output(ids, rows)
    res["repair_prompt"] = _SK.repair_prompt(ids, res.get("issues") or [])
    return res


def _labels_path():
    """标注文件路径（JSONL）。

    标签是**耐久的训练数据**（喂 biz_skill_ml 训练多标签模型），不是可再生缓存 →
    放 result_root（app_config 统一路径），绝不放 cache_dir（会被 FIFO GC 掉）。"""
    import os
    from common import app_config as _AC
    p = os.path.join(_AC.result_root(), "skill_labels.jsonl")
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
    except Exception:                                        # noqa: BLE001
        pass
    return p


def skill_review(body: dict):
    """低置信复核：对一批 BOM 行跑证据打分，标出「该人工确认」的行（主动学习入口）。

    body: {"rows":[{"name","spec","material","make_type"}, ...]}
    返回 {"ok","labels":[桶名...],"labels_cn":[中文名...],"candidates":[{name,spec,material,suggested,
          abs_share,margin,abstain}],"flagged","total"}。
    前端据此给低置信行高亮 + 让用户纠正（回写标签文件喂模型）。纯计算，不落盘。

    ★ 2026-10-22 两修（用户实拍弹窗反馈）：
      ① 按 (name,spec,material,make_type) 去重后再打分 —— 打分特征就这四元组，
        BOM 里 M6X12 出 3 行就得 3 条一模一样的候选，61 件里 44 件是重复，纯冗余；
        去重后勾一行 = 给该类部件标一次，语义也更对。
      ② labels 同序附中文 labels_cn —— 桶名（hardware/metal…）是内部键，
        用户界面上「英文让用户无法选择」；显示中文、提交仍用英文桶名（JSONL 口径不变）。
    """
    from business_logic import biz_skill_evidence as _EV
    from business_logic.biz_skill_dispatch import _KIND_ORDER, _KIND_CN
    rows = body.get("rows") or []
    seen, uniq = set(), []
    for r in rows:
        k = (r.get("name", ""), r.get("spec") or r.get("spec_note", "") or "",
             r.get("material", ""), r.get("make_type", ""))
        if k in seen:
            continue
        seen.add(k)
        uniq.append(r)
    cand = _EV.review_candidates(uniq, top=max(1, len(uniq)))
    out = []
    for c in cand:
        it = c.get("item") or {}
        out.append({"name": it.get("name", ""),
                    "spec": it.get("spec") or it.get("spec_note", "") or "",
                    "material": it.get("material", ""),
                    "make_type": it.get("make_type", ""),
                    "suggested": c.get("top"), "abs_share": c.get("abs_share"),
                    "margin": c.get("margin"), "abstain": bool(c.get("abstain"))})
    return {"ok": True, "labels": list(_KIND_ORDER),
            "labels_cn": [_KIND_CN.get(k, k) for k in _KIND_ORDER],
            "candidates": out,
            "flagged": sum(1 for o in out if o["abstain"]), "total": len(out)}


def skill_save_labels(body: dict):
    """把人工纠正的标签追加进标注文件（JSONL），供后续训练多标签模型。

    body: {"records":[{"name","spec","material","make_type","labels":["panel",...]}]}
    只有带 labels 的行才落盘（labels=[] 的不算已标注）。返回 {"ok","saved","path"}。"""
    from business_logic import biz_skill_ml as _ML
    recs = body.get("records") or []
    keep = [r for r in recs if (r.get("labels") or [])]
    if not keep:
        return {"ok": True, "saved": 0, "path": _labels_path()}
    path = _labels_path()
    _ML.save_labels(path, keep)
    return {"ok": True, "saved": len(keep), "path": path}


def parse(body: dict, request: Request = None):
    path = str(body.get("path") or "").strip()
    mode = str(body.get("mode") or "").strip()
    # ★ 2026-12-03（服务器部署口径）：允许只传 key，由服务器回溯原始图纸。
    #   前端不再把「本机路径」当事实来源 —— 换机器/换部署目录/记录里的旧路径失效时，
    #   重新解析仍然解析服务器上那份，不会报「找不到原始图纸文件」。
    _key_req = str(body.get("key") or "").strip()
    if _key_req and not path:
        path, _via, _tried = _preflight_target("", _key_req)
        if not path:
            raise HTTPException(400, "服务器上找不到该图的原始文件，请重新上传：%s" % _key_req)
        if not mode:
            _ext = os.path.splitext(path)[1].lower()
            mode = ("cad" if _ext in (".dwg", ".dxf") else
                    ("img" if _ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp") else "vlm"))

    # 模式合法性先归一（技能校正依赖它，否则会把未知模式当成"技能不生效"）
    if mode not in ("vlm", "cad", "img", "genbom"):
        mode = "vlm"
    # ★ 2026-10-16c（技能系统）：开始解析可选【多个】技能 → 后端合成一条提示词覆盖默认模板。
    #   多选不能简单拼接：一次解析只发一次 VLM 请求，重复/冲突的指令会让输出崩坏（见 biz_skills.compose_prompt）。
    skill_prompt, skill_target = "", ""
    skill_note = ""
    skill_match = None
    _ids = body.get("skills")
    if not isinstance(_ids, list):
        _one = (body.get("skill") or "").strip()
        _ids = [_one] if _one else []
    _ids = [str(x).strip() for x in _ids if str(x).strip()]
    _ids_raw = list(_ids)
    # ★ 2026-11-26：用户不再手工勾选专家 —— 只要请求里没有品类专家，就统一按
    #   「设置 → 解析规则 → 专家匹配规则」自动匹配（文件名 / 图纸类型）。
    #   解析策略仍可单独传（如 skills=[parse_eng_vlm]），自动专家与策略合并生效。
    _explicit_expert = False
    try:
        from business_logic import biz_skills as _SK_pre
        _explicit_expert = any(
            ((_SK_pre.get_skill(x) or {}).get("role") == "category") for x in _ids)
    except Exception:                                        # noqa: BLE001
        _explicit_expert = False
    if not _explicit_expert and path:
        try:
            from business_logic import biz_skill_match as _SKM
            _fname = os.path.basename(str(path))
            skill_match = _SKM.match(filename=_fname, mode=mode)
            _auto_ids = list(skill_match.get("expert_ids") or [])
            if _auto_ids:
                # 保留调用方显式传的解析策略；专家全部由规则决定。
                _ids = _auto_ids + [x for x in _ids if x not in _auto_ids]
                _ids_raw = list(_ids)
                print("[技能] 专家匹配：文件名「%s」/类型 %s → 规则「%s」（%s）→ %s"
                      % (_fname, mode, skill_match.get("rule_id") or "",
                         skill_match.get("reason") or "", ", ".join(_auto_ids)))
        except Exception as _e_auto:
            print("[技能] 专家匹配失败（不影响解析）：%s" % str(_e_auto)[:80])
    if _ids:
        from business_logic import biz_skills as _SK
        # ★ 按模式校正：品类专家 target=vlm_pages，在 img/genbom 模式会被静默忽略，
        #   这里自动换/补兜底策略，保证"选了就一定生效"。
        _ids, skill_target, skill_note = _SK.fit_mode(_ids, mode)
        if mode == "cad" and not _ids and _ids_raw:
            # ★ 2026-10-22（用户口径：专家×技能页选的必须生效）：CAD 不走「一条 VLM
            #   提示词整体覆盖」，fit_mode 会返回空；这里保留所选 id，由 cad_skill_expert
            #   按「策略 / 品类」装配专家规则，并在解析输出上跑所选专家的机检。
            _ids = list(_ids_raw)
            skill_note = ("CAD 模式：所选技能由「技能专家读图」按件/品类装配"
                          "（不改整体提示词契约）")
        if skill_match:
            _m_note = "专家自动匹配：规则「%s」（%s）→ %s" % (
                skill_match.get("rule_id") or "", skill_match.get("reason") or "",
                "、".join(skill_match.get("expert_ids") or []))
            skill_note = _m_note + (("；" + skill_note) if skill_note else "")
        if _ids and mode != "cad":
            skill_prompt, skill_target = _SK.compose_prompt(_ids, "parse")
            if skill_prompt:
                print("[技能] 解析采用 %d 个技能 → 合成一条提示词（target=%s，%d 字）"
                      % (len(_ids), skill_target, len(skill_prompt)))
        if skill_note:
            print("[技能] %s" % skill_note)
    # cad = DWG/DXF 模式识别（三层架构：解析层 → 预处理层 → 语义层）
    # img = 以图识别BOM结构（单张图纸/照片）
    # 2026-10-09：local / demo / bom(清单 xlsx) 已下线，合法模式：vlm / cad / img / genbom
    # genbom = 渲染效果图 → 推测内部部件 BOM（可插拔生图后端：ComfyUI+FLUX / VLM 回退）
    # 所有模式均要求单文件（bom 清单模式已删除，不再接受文件夹路径）
    _path_ok = bool(path) and os.path.isfile(path)
    # img / genbom 模式额外校验扩展名（只收图片，避免误传 PDF/DWG 跑到图片识图链路）
    if mode in ("img", "genbom") and not str(path).lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".bmp")):
        raise HTTPException(400, "以图识别BOM结构模式仅支持图片文件（png/jpg/jpeg/webp/bmp）")
    if not _path_ok:
        raise HTTPException(400, "文件/文件夹不存在，请检查路径")
    # ---------- 2026-10-16c：同名文件并发拦截 ----------
    #   按**文件名**（basename）加锁：同文件名已被别人解析中 → 返回 already_parsing，
    #   前端据此提示「有人已在解析该文件」并退出进度界面；不同文件名互不影响，各自并发。
    #   检查 + 注册放进同一把锁，杜绝两人同时点同名文件都通过检查的竞态（TOCTOU）。
    fn = os.path.basename(path)
    _lk = _lock_key(path)
    _uc, _un = _req_user(body, request)      # 发起人：解析历史要记「谁解析的」
    with _PARSE_LOCK:
        _existing = _FILE_LOCKS.get(_lk)
        if _existing and _TASKS.get(_existing, {}).get("running"):
            return {"ok": False, "already_parsing": True, "filename": fn,
                    "task_id": _existing,
                    "message": "该图纸正在解析中（%s），已接入现有进度" % fn}
        # 注册新任务（同时建立文件名锁）；请求线程此刻也要写该 task 的日志（归一/复用分支）
        task_id = _new_task(path, _uc, _un)
    _thread_task.set(task_id)   # 请求线程自己的日志也落到本任务（复用分支要写日志）
    # 2026-10-15：每次启动解析都从空日志开始（旧实现沿用上一次的日志，
    #   同内容复用分支看起来像「这次又跑了一遍」）。
    _TASKS[task_id]["log"] = []
    # 强制 / 分区 / 图框 归一 ——纯归一分支下沉 _resolve_parse_force（本文件内部结构优化）
    force, force_reason, _fi, _zi = _resolve_parse_force(body, mode)
    # ---------- 2026-10-14：同内容图纸直接复用结果（内容一样 → 金额/结构/结果一样）----------
    # 为什么放在这里（VLM 门禁之前）：复用**一次模型都不调**，所以无权关心模型连不连得上。
    # 实测魔搭令牌过期（401 A0211）期间，同内容副本会被门禁中止成 0 结果 —— 这正是
    # 用户说的「第三个没结果」。同内容就该出同样的结果，且不该二次调用模型。
    # force=True 是用户主动要求重新识图 → 不走复用。
    _key0 = os.path.splitext(os.path.basename(path))[0]
    if not force:
        # 同内容复用段 ——下沉 _try_reuse_same_content（本文件内部结构优化）
        _reuse = _try_reuse_same_content(path, _key0)
        if _reuse is not None:
            # 复用成功：标记完成并释放文件名锁，返回 task_id 供前端继续轮询
            _release_file_lock(fn, task_id)
            _reuse["task_id"] = task_id
            return _reuse

    # 启动前写的说明日志要带进 worker：旧实现 worker 一上来 STATE.update(log=[])
    #   整段清空 → 用户只看到「已开启强制识别图纸」，永远看不到是谁开的。
    if skill_note:
        _TASKS[task_id]["log"].append("🧠 " + skill_note)
    _pre_logs = list(_TASKS[task_id]["log"])
    try:
        threading.Thread(target=_parse_worker,
                         args=(task_id, path, mode, force, _fi, _zi, force_reason, _pre_logs,
                               skill_prompt, skill_target, (_ids or None)),
                         daemon=True).start()
    except Exception as _te:                                     # noqa: BLE001
        # 线程都起不来就别把锁和任务挂住，否则该图永远显示「正在解析」
        _TASKS[task_id]["running"] = False
        _TASKS[task_id]["error"] = "启动解析线程失败：%s" % _te
        _release_file_lock(fn, task_id)
        raise HTTPException(500, "启动解析线程失败：%s: %s" % (type(_te).__name__, _te))
    return {"ok": True, "task_id": task_id, "mode": mode, "skill_note": skill_note,
            "skill_match": skill_match}


def parse_status(task_id: str = ""):
    st = _TASKS.get(task_id)
    if not st:
        # 无 task_id 或任务已不在注册表：返回空闲态（前端据此关闭进度界面，不报错）
        return {"running": False, "log": [], "done_key": "", "error": "",
                "pct": 0, "stage": "无活动任务", "elapsed": 0, "task_id": task_id}
    return {"running": st["running"], "log": st["log"][-400:],
            "done_key": st["done_key"], "error": st["error"],
            # 进度（前端据此画真实百分比进度条，而不是只会转圈）
            "pct": st["pct"], "stage": st["stage"],
            "elapsed": round(time.time() - st["started_at"], 1) if st["started_at"] else 0,
            "task_id": task_id}


def parse_cancel(task_id: str = ""):
    """取消解析：立即回执，不等 worker 收尾（2026-10-21）。

    旧实现只 set(cancel) —— 引擎要等当前耗时节点（VLM 单批可达数分钟 / LibreDWG
    转换 / 语义层）跑完才在阶段边界响应，前端轮询一直看到 running=True，
    用户感受就是「点了没反应」。现在：
      · 立刻把任务标成已取消（error=__CANCELLED__、running=False）→ 前端下一次
        轮询即可关掉进度界面；
      · 同时 set(cancel)，worker 在内层检查点快速退出并释放文件名锁；
      · 已完成的中间结果不会入库（worker 取消后不会再走 _finish_parse）。
    """
    st = _TASKS.get(task_id)
    if not st:
        return {"ok": False, "error": "任务不存在或已结束"}
    st["cancel"].set()
    if st["running"]:
        st["error"] = "__CANCELLED__"
        st["stage"] = "已取消"
        st["running"] = False
        st["last_tick"] = time.time()
        st["log"].append("🛑 收到取消指令：立即停止（后台线程正在收尾，中间结果不入库）")
    return {"ok": True, "task_id": task_id}


# ---------- BOM 明细回写的字段契约 ----------
# 前端表格能改的字段（其余如 features / bbox_len / raw / outline_* 属解析中间量，不进表格）
_PART_FIELDS = ("part_no", "node_key", "name", "spec", "material",
                "material_tag", "qty", "usage",
                # ★ 2026-12-04：树表两列必须进保存白名单，否则前端改了 feed_route
                #   一保存就被旧值覆盖（加工制程/投料制程都落 extra_json）。
                "process_routes", "feed_route",
                "usage_unit", "make_type", "parent", "parent_key",
                "unit", "shape", "thickness", "note",
                # ★ 2026-11-20：图号是图纸来源字段，前端图号列直接编辑它；
                #   漏在白名单里 = 改完保存即丢，part_no 又不能顶替，必须放进来。
                "drawing_no",
                # ★ 2026-10-21 ERP 映射列：前端可手工改正，保存时不能丢
                #   （漏在这份白名单里 → 只进 extra_json 或直接消失）
                "erp_material_code", "erp_match_status", "erp_type",
                # ★ 2026-10-29 数夫分类编号 SortCode（ERP 自动取号规则键）：
                #   解析层读出 / 复核取号回写，前端可手工改正，漏在白名单 → 保存即丢列
                "sort_code",
                # ★ 2026-11-05 ERP 工序代号 proc_code：树形表「ERP编号」列显示此值。
                #   CAD 解析时无此列 → 同步 ERP 工序主数据 PRCMST 自动回填；
                #   前端可手工改正，漏在白名单 → 保存即丢列。
                "proc_code",
                # ★ 2026-10-28 产品归属（图框身份）：门单/柜单多产品逐帧 VLM 打标，
                #   前端按它分组出多个独立示意图；漏在白名单 → 保存时丢列
                "product_prefix",
                # ★ 2026-10-30c 派生材料行归属（用户口径「可修改所属部件」）：
                #   _mat_of/_host_key = 宿主（加工出它的自制件）行键；_selfmat = 派生材料行；
                #   _manually_hosted = 人工改挂过宿主（重派生按 _host_key 幂等跳过，不覆盖）。
                #   漏在白名单 → 保存即丢归属，改挂的宿主一保存就回弹。
                "_mat_of", "_host_key", "_selfmat", "_manually_hosted",
                # ★ 2026-11-28（用户实报「手工新增的材料保存后看不到」）：
                #   界面「+ 新增材料 / + 新增部件」建的行带 _manual_added。
                #   漏在白名单 → 合并时新行只剩白名单字段、标记丢失 →
                #   派生层（biz_selfmat_clean._is_auto_row）把人工新增行当自动派生行剥离 → 保存后消失。
                "_manual_added",
                # ★ 2026-11-02（用户口径「BOM 树的数据列都能改，且影响基础数据」）：
                #   category=材料 是「这行是材料行」的身份（丢了会被当普通部件）；
                #   purchase_unit 是材料采购口径（BOM 上改单位要跟着落库）；
                #   _selfmat_decomposed = 宿主已拆成材料行（树里不再按自身材质重复计价）；
                #   part_type 是「类型」列（以前漏了 → 界面改了保存即丢）。
                "category", "purchase_unit", "_selfmat_decomposed", "part_type",
                # ★ 2026-11-25：缺口清单会把 BOM 模板列为缺项（biz_row_gap.row_gap_items），
                #   前端也能改；漏在白名单 → 界面改模板保存即丢，审计记了假变更。
                "bom_template_code",
                # ★ 2026-11-06（用户实报「产品列修改不了」）：产品行名字改后按
                #   product_prefix 同步到每行 product_name 随保存落库；
                #   build_tree 分组命名取第一个非空 product_name，漏在白名单 → 改名保存即丢。
                "product_name",
                # ★ 2026-11-05（用户口径「派生材料也得入库」）：部件结构模板下阶行带
                #   _from_template 标记 —— 落库后重派生据此保留（不当自动派生行剥掉）。
                #   漏在白名单 → 保存即丢标记，下次建树模板再复制一遍，材料行重复。
                #   _tpl_parent = 模板里的原始分支名：parent 落库后会被分层BOM 改写成图号
                #   （「台面板」→「B12217-A1」），幂等比对靠它才认得回原来那一支。
                "_from_template", "_tpl_parent",
                # ★ 2026-11-07 净长/净宽/净高（推 ERP 的 fnl/fnw/fnh）——
                #   用户口径「传递给 erp 的净长净宽净高，需要把规格拆出来传给 erp」：
                #   这三列是**解析落库就定值**的（common/net_dims 唯一口径），
                #   前端 BOM 表可改（人工纠正 ERP 主档没维护/图纸没标的尺寸），
                #   漏在白名单 → 界面改了保存即丢，推 ERP 又是旧值。
                #   net_src 随行带了来源标记（erp/spec/manual），不让人改。
                "net_l", "net_w", "net_h")
# 需要强转数字的列；contenteditable 取回的一律是字符串，不转会写坏 NUMERIC/DECIMAL 列
_PART_NUM = {"qty": float, "usage": float, "thickness": float,
             # ★ 2026-11-07 净尺寸（mm）：contenteditable 取回的是字符串，不转会写坏 DECIMAL 列
             "net_l": float, "net_w": float, "net_h": float}
_PART_NUM_DEFAULT = {"qty": 1.0, "usage": 0.0, "thickness": 0.0}
# ★ 2026-11-07：净尺寸**没有**默认值。界面清空净尺寸列 = 用户在说「这个尺寸我填错了/不适用」，
#   必须写 NULL（= 没值），绝不能回填 0 —— 0 在 ERP 里是「尺寸就是 0」。
#   同时 `_PART_NUM_DEFAULT[field]` 在 dict.get 的默认参数位是**无条件求值**，
#   缺键会直接 KeyError 把整份 BOM 保存打成 500。
_PART_NUM_NO_DEFAULT = ("net_l", "net_w", "net_h")

# ★ 2026-11-28（用户实报「一键保存有逻辑bug」）：下面这些字段读接口会**推断着给界面看**，
#   不是库里的真值 ——
#     · qty：解析没件数时回落 usage（_mk_node 的口径，1 件 vs 3.066 m² 根本不是一个量纲）
#     · net_l/net_w/net_h：空值被下发成 0.0
#     · part_type / bom_template_code：判定规则在现场补空
#     · proc_code：ERP 工序主数据同步后补
#     · usage/usage_unit/unit：派生材料行随几何重算
#   旧逻辑把这些值一起写回库 → 用户什么都没改，点一次「一次性保存」数量/单位/金额全变，
#   再点一次又变（实测同一份数据连存两次 changed=27→29，7 行继续漂移）。
#   现在只看前端上报的 `_edited_fields`：没声明改过的字段一律保留库值。
_INFERRED_ONLY_ON_EDIT = {
    "qty", "usage", "usage_unit", "unit",
    "net_l", "net_w", "net_h",
    "part_type", "bom_template_code", "proc_code",
    # ★ 分类编号：读接口按行身份/ERP 取号规则会改写（CP001 → TY01），
    #   旧逻辑把它当人工值回写 → 用户没动分类，保存一次 24 行分类全换了。
    "sort_code",
}


def _edited_set(row):
    """前端声明的「这一行哪些字段是人改过的」。没带声明 → 空集合（视为没改）。"""
    v = row.get("_edited_fields")
    if isinstance(v, str):
        v = [x for x in v.split(",")]
    if not isinstance(v, (list, tuple, set)):
        return set()
    return {str(x).strip() for x in v if str(x).strip()}


def _declares_edits(row):
    """这一行是否带「改动声明」（新前端每行都带，老页面/脚本不带）。
    带声明才启用严格口径；不带 → 保持旧行为，绝不静默吞掉人工改动。"""
    return "_edited_fields" in row


def _sort_options_from_index(idx):
    """把 biz_erp_autocode.sort_index() 的类别行转成前端下拉。

    ★ 2026-11-25：BOM 表类别列要按行身份过滤（产品 1 / 材料 2 / 部件 3），
      旧接口只回 code+name，前端只能全量展示，部件行能选到材料类别。
      这里补 type（fgoodstype），仍只用编号+名称，不下发任何业务计算结果。
    """
    out = {}
    for x in ((idx or {}).get("rows") or []):
        code = str(x.get("fsortcode") or "").strip()
        if not code:
            continue
        out[code] = {
            "code": code,
            "name": str(x.get("fsortname") or "").strip(),
            "type": str(x.get("fgoodstype") or "").strip().upper(),
        }
    return sorted(out.values(), key=lambda x: (x["code"].startswith("RWD"), x["code"]))



def _to_num(value, field):
    """单元格值 → 数字；空串返回 None（由调用方决定回落策略），非数字抛 400。

    兼容 float 接收 NoneValueError 之外的类型错误，异常一律转成 HTTP 400，
    避免 SQLite / SQL Server 的「nvarchar 转 numeric 失败」在界面上变成 500。
    """
    text = "" if value is None else str(value).strip()
    if text == "":
        return None
    try:
        f = float(text)
    except (TypeError, ValueError):
        raise HTTPException(400, f"字段「{field}」的值 “{text}” 不是合法数字")
    # ★ 2026-11-08 修复：原实现先调 _PART_NUM[field](text)（qty 现映射到 float，
    #   对任何数字都成功）→ 后面的 `if _PART_NUM[field] is int` 判断**永远为假**，
    #   整数校验形同虚设，qty=2.5 被静默放行、数量悄悄变小数。
    # ★ 2026-11-19 用户口径推翻上面那条：**数量允许小数**（实报「数量不能是整数」）——
    #   按面积/长度折算出来的件数、套裁拆分下来的 0.864 件，本来就是小于 1 或带小数的
    #   数量；旧校验把它判 400，整份 BOM 保存直接失败（界面只弹「不是整数」）。
    #   列本身是 decimal(18,4)，能存 4 位小数。归一规则：整数值 → int（库里整洁），
    #   真小数按 4 位四舍五入（超出列精度会被 SQL 侧截断/报错）。
    if field == "qty":
        return int(f) if float(f).is_integer() else round(float(f), 4)
    return _PART_NUM[field](f) if field in _PART_NUM else f


def _norm_procs(value):
    """（2026-10-15 七区薄化）正文已下沉 business_logic.biz_process_routing.norm_procs。"""
    return _zpr.norm_procs(value)


def _rebuild_procs(names, old_part):
    """（2026-10-15 七区薄化）正文已下沉 business_logic.biz_process_routing.rebuild_procs。"""
    return _zpr.rebuild_procs(names, old_part)


def _safe_int(value, default):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _proc_price_map():
    """（2026-10-15 七区薄化·步2）正文已下沉 business_logic.biz_cost_quote.proc_price_map。"""
    _z = importlib.import_module("business_logic.biz_cost_quote")
    _z.m = m                      # 显式注入本文件的引擎实例（避免生成第二份引擎副本）
    return _z.proc_price_map()


# ---------- 单产品估价计算（被 /api/valuations、/api/valuation/{key}、/api/history 复用） ----------
def _valuation_for(name):
    """（2026-10-15 七区薄化）正文已下沉 business_logic.biz_cost_quote.valuation_for。

    qt.m = m 已在文件头注入统一引擎实例，故 biz 侧经 _engine() 取到的就是本文件的引擎；
    这里额外显式注入一次，保证任何加载顺序下都指向同一实例（不产生第二份副本）。
    """
    _zqt = importlib.import_module("business_logic.biz_cost_quote")
    _zqt.m = m
    return _zqt.valuation_for(name, root=HERE)


def _valuation_from_quote(name, q):
    """用已落库的报价快照（quote_result）拼一条列表项，**不重算**。

    ★ 2026-10-30（用户口径「数据都存在数据库里了，为啥每次都重新计算一遍」）：
      历史/估价列表原先对每张图纸跑 build_tree，只为拿几个金额。而金额早就在
      quote_result 里（每次「重新算价/确认入库」都会写这张表）。这里直接读快照：
        · 字段与 _valuation_for 对齐（前端 renderHistory/renderDbRec 逐字未改）；
        · stale='待重算'（主数据/费率改过）原样带出，界面照旧显示红色「· 待重算」；
        · 不返回 parts 明细（列表页不用），避免为了明细把树重建一遍。
      需要“现在重算”的入口仍在：POST /api/record/{key}/requote。
    """
    def _n(v):
        try:
            return round(float(v or 0), 2)
        except (TypeError, ValueError):
            return 0.0
    return {
        "name": name,
        "ok": True,
        "product": str(q.get("product_name") or "") or name,
        "mat": _n(q.get("mat")), "labor": _n(q.get("labor")),
        "base": _n(q.get("base")), "waste": _n(q.get("waste")),
        "sales": _n(q.get("sales")), "admin": _n(q.get("admin")),
        "finance": _n(q.get("finance")), "period": _n(q.get("period")),
        "total": _n(q.get("total")),
        "stale": str(q.get("stale") or ""),
        "quoted_at": str(q.get("priced_at") or ""),
        "from_quote": True,
        # 列表页不用明细；显式给空列表，避免调用方读 item["parts"] 时 undefined
        "parts": [],
    }


def _valuation_placeholder(name):
    """没算过价的图纸（库里没有 quote_result 行）→ 给一条「未估价」占位项，**不现算**。

    ★ 2026-10-31（用户口径：首屏不要加载全库数据，点对应卡页再慢加载）：
      占位分支原先调 `_valuation_for` → build_tree → 模板展开 → 部件名 AI 匹配，
      实测每张要问一次大模型（单张冷算 ~50s，其中模型 48s），N 张串在首屏 = 卡死。
      现在首屏只读快照，占位项字段与 `_valuation_from_quote` 逐一对齐（金额全 0），
      带 pending_valuation=True 让界面显示「未估价」；真要看金额 → 点「打开 →」
      走 /api/valuation/{key} 单张实算，或由「重新算价/确认入库」把金额写进快照。
    """
    return {
        "name": name,
        "ok": True,
        "product": "",
        "mat": 0.0, "labor": 0.0, "base": 0.0, "waste": 0.0,
        "sales": 0.0, "admin": 0.0, "finance": 0.0, "period": 0.0, "total": 0.0,
        "stale": "",
        "quoted_at": "",
        "from_quote": False,
        "pending_valuation": True,
        "parts": [],
    }


# ---------- 解析历史 / 估价汇总列表（/api/history 与 /api/valuations 共用正文） ----------
def _valuation_list(refresh=False):
    """列出全部已解析图纸的估价汇总：[{估价分项 + count/source/time/status}, ...]。

    2026-10-15 去重：/api/history 与 /api/valuations 原是两份逐行相同的函数体
    （db_list_parse → get_status_many 批量读状态 → _valuation_for 逐张估价 →
    item.update 合并 count/source/time/status），收敛为本函数；两个端点退化为
    薄包装，仅保留各自 docstring 语义。读取解析记录失败抛 500，与原行为一致。

    ★ 2026-10-30：「逐张建树」改为「优先读 quote_result 快照」。
      原因：页面一打开就调本接口，N 张图纸 × 每个产品都要跑模板展开/材质分层/
      材料派生 → 控制台刷屏、首屏慢，而这些金额本来就已落库。
      refresh=True（?refresh=1）才退回逐张重算，作为数据核对用的旁路。

    ★ 2026-10-30 之二：未算过价的图纸（库里没有 quote_result 行）才现算，
      并在返回项里带 from_quote=False，界面可据此区分「快照」与「实算」。

    ★★ 2026-10-31（用户口径「服务启动不需要加载数据库所有数据 · 点对应卡页慢加载」）：
      「才现算」这一步实测是首屏 12.9~23.5s 的全部来源 —— 11 张图纸里 8 张没有快照，
      每张都要 build_tree → 模板展开 → 部件名 AI 匹配（单张冷算 ~50s，其中模型 48s）。
      现在默认**一张都不算**：有快照读快照，没快照回退成 pending_valuation 占位（金额 0，
      界面显示「未估价」）。只有 ?refresh=1 才走逐张实算的核对旁路。
    """
    try:
        rows = m.db_list_parse() or []
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"读取解析记录失败：{e}")
    out = []
    stmap = ds.get_status_many([r[0] for r in rows])   # 批量读状态，避免列表页 N 次查询
    qmap = {}
    if not refresh:
        try:
            qmap = {str(q.get("pdf_name") or ""): q for q in qt.list_quotes()}
        except Exception as _qe:                             # noqa: BLE001
            print(f"[估价列表] 读报价快照失败（退回逐张实算）：{type(_qe).__name__}: {_qe}")
            qmap = {}
    _reused = 0
    _pend = 0
    # ★ 2026-11-07 首屏提速（实测 /api/history 0.5~0.9s → 目标 <0.3s）：
    #   ① `result_root()` 是**读配置文件**的函数，原来在 26 行的循环里每行都调 4 次
    #      （自身 + dirname ×2 + uploads 拼接）→ 26×4 = 104 次配置读取，纯浪费。
    #      目录只跟配置有关、跟行无关 → 循环外算一次。
    #   ② 「0 部件 → parse_failed」原来是**每行一条** SELECT（N+1），实测 8~10 条
    #      0 部件图 → 10 次独立往返。改成**一次批量**拿全表映射（只查需要的名字）。
    try:
        from common.app_config import result_root as _rr
        _RROOT = _rr()
        _DIRS = (os.path.join(os.path.dirname(_RROOT), "uploads"),
                 os.path.dirname(_RROOT), _RROOT)
    except Exception:                                        # noqa: BLE001
        _DIRS = ()
    # 只预取「0 部件」这些行的 requirements_json（批量一条 SQL，见下）
    _cnt0 = [row[0] for row in rows if not row[1]]
    _pf_map = {}
    if _cnt0:
        try:
            from sqlalchemy import text as _sql_text2
            with m._engine()._erp_engine().connect() as _c0:
                for _i in range(0, len(_cnt0), 400):
                    _chunk = _cnt0[_i:_i + 400]
                    _ph = ",".join(f":p{j}" for j in range(len(_chunk)))
                    _prm = {f"p{j}": v for j, v in enumerate(_chunk)}
                    for _nm, _rj in _c0.execute(_sql_text2(
                            "SELECT pdf_name, requirements_json FROM cad_parse_result "
                            f"WHERE pdf_name IN ({_ph})"), _prm):
                        _pf_map[str(_nm or "")] = str(_rj or "")
        except Exception:                                    # noqa: BLE001
            # 影响数据完整性：这里失败会让首页「解析要求」列整批空白，
            # 且用户会误以为图纸本来就没写要求。必须留堆栈。
            _api_log.warning("requirements_json 批量查询失败，解析要求列将为空（%d 张图纸）"
                         % len(_cnt0), exc_info=True)
            _pf_map = {}
    for row in rows:
        # 2026-10-24 解析人：db_list_parse 第 6 元素 parsed_by（用户名，老记录为空串）
        name, cnt, src, t, _ = row[0], row[1], row[2], row[3], row[4]
        _by = str(row[5]) if len(row) > 5 else ""
        # ★ 2026-11-13 修复：第 7 元素 = 真实图纸路径 pdf_path。
        #   旧缺陷：把 row[2] 的 source（解析模式 cad/manual/img…）当文件路径做 isfile，
        #   模式字符串永远不是文件 → 全部误报「源文件已删除」整行标红。
        _ppath = str(row[6] or "") if len(row) > 6 else ""
        if _ppath.strip().lower() in ("none", "null", "nan"):
            _ppath = ""
        _q = qmap.get(name)
        if _q is not None:
            item = _valuation_from_quote(name, _q)
            _reused += 1
        elif refresh:
            item = _valuation_for(name)          # 核对旁路：逐张实算（慢，含模型调用）
        else:
            item = _valuation_placeholder(name)  # ★ 首屏不实算：显示「未估价」
            _pend += 1
        # ★ 2026-11-19（用户口径）：列表也带出「部件 / 外购材料」两个数，
        #   口径与 BOM 树形表同源（common/bom_row_count.split_counts）；解析行读不出来
        #   时两个字段为 None，界面退回显示总件数（count）。
        _n_self = row[7] if len(row) > 7 else None
        _n_buy = row[8] if len(row) > 8 else None
        item.update({"count": cnt, "source": src, "time": str(t or "")[:19],
                     "status": stmap.get(name, ds.S_PENDING_BOM),
                     "parsed_by": _by,
                     "asm_count": _n_self, "buy_count": _n_buy})
        # ★ 2026-11-24（用户口径「之前旧的得删除掉了」）：历史弹窗要能区分旧记录，
        #   前端只按后端给的 old 标记决定「清理旧记录」，不在页面上自己算日期。
        try:
            import datetime as _dt
            _age_days = (time.time() - _dt.datetime.strptime(
                item["time"], "%Y-%m-%d %H:%M:%S").timestamp()) / 86400.0
            item["age_days"] = round(_age_days, 1)
            item["old"] = _age_days > 7
        except Exception:                                     # noqa: BLE001
            item["age_days"] = None
            item["old"] = False
        # ★ 2026-11-04：源文件存在性校验 —— 源文件删了但 DB 还有记录 → 前端显示 stale
        #   导致文件删了前端还能加载（因为从 DB 读、不看磁盘）。
        #   扫描顺序：记录的真实 pdf_path → 上传目录（uploads/）→ 项目根 → result_root 同级。
        #   只校验存在性，不阻止用户打开（记录里的 parts_json 仍可读）。
        #   ★ 2026-11-13 修复：改用真实 pdf_path 判存在；source 只是解析模式，不能当路径。
        #   pdf_path 为空（人工修订 / 图片 / 生成BOM / 老记录未存路径）→ 无路径可校验，
        #   不标「源文件已删除」，避免把本来就没存磁盘路径的记录误标红。
        try:
            if _ppath:
                _stem = os.path.splitext(str(name))[0]
                _ext = os.path.splitext(str(name))[1] or ".dwg"
                _found = os.path.isfile(_ppath)
                if not _found:
                    _found = any(os.path.isfile(os.path.join(d, _stem + _ext))
                                 for d in _DIRS)
                if not _found:
                    item["stale"] = "源文件已删除"
        except Exception:                                     # noqa: BLE001
            pass
        # ★ 2026-10-20：0 部件的图纸标出来（占位记录 parse_failed）。
        #   前端据此显示「识别失败 · 0 个部件」，用户一眼看到是识别问题，
        #   而不是以为图没解析过。缺列（老库）时静默跳过。
        #   ★ 2026-11-07：改成读**循环外批量取好的** _pf_map（原来每行一条 SELECT）。
        if not cnt:
            _rj = _pf_map.get(str(name or ""), "")
            if _rj and '"parse_failed": true' in _rj.replace("True", "true"):
                item["parse_failed"] = True
        out.append(item)
    if _reused or _pend:
        print(f"[估价列表] 复用已落库报价快照 {_reused}/{len(rows)} 张，"
              f"未估价占位 {_pend} 张（首屏不重算、不调模型；"
              f"要强制实算用 ?refresh=1）")
    return out


# ---------- 解析历史 / 记录 ----------
def history(refresh: int = 0):
    """解析历史列表（界面「历史记录」页用）。正文共用 _valuation_list。

    ★ 2026-10-30：默认**读报价快照**（quote_result），不逐张建树重算。
      页面一打开就调本接口，以前等于把整库图纸全量重算一遍。?refresh=1 强制实算。
    """
    return _valuation_list(refresh=bool(refresh))


# ---------- 历史估价汇总（已搬入 bom_router.py） ----------
# 以下路由已搬入 bom_router.py，此处删除旧实现：
# - /api/valuations
# - /api/valuation/{key}
# - /api/record/{key}/requote
# - /api/record/{key}/order-no
# - /api/record/{key}/translate-specs
# - /api/quote/{key}
# - /api/quotes


# ---------- BOM 树状表落库 + 导出（2026-10-06） ----------
class BomSaveIn(BaseModel):
    """BOM 树状表入库体：确认人 + 是否同时重算报价。"""
    model_config = ConfigDict(extra="ignore")
    actor: str = ""
    requote: bool = True


def _normalize_record(key, rec):
    """（2026-10-15 七区薄化·步3）正文已下沉 backend.dal.biz_parse_persist.normalize_record。"""
    _z = importlib.import_module("backend.dal.biz_parse_persist")
    _z.m = m                      # 显式注入本文件的引擎实例（避免生成第二份引擎副本）
    return _z.normalize_record(key, rec)


def _rec_product_name(rec):
    """解析记录里的「产品名称」（标题栏 / AI 判定），缺省空串。

    建树时它就是产品（总装图）行的名字；空着才让 build_tree 退到别的口径。
    与文件名相同也无妨 —— build_tree 内部本来就是「有名字就用，没名字才兜底」。"""
    return str((rec or {}).get("product_name") or "").strip()


def _attach_product_erp(tree, key, parts=None):
    """给产品树节点补 erp_material_code（界面「ERP编码」列 / BOM 推送主物料编码）。

    ★ 2026-11-05（用户实报「产品行 ERP编码 是空的，对应推的品号就是这个 ERP 编号」）：
      build_tree 的产品节点是建树合成的节点、parts 里没有对应行 → erp_material_code
      恒空；产品资料推送（FGData_Inter）生成的品号也只进了 erp_goods_info，没绑回来。
      这里按产品名回填，来源三级回退（只补空，人工绑定的已有值不动）：
      ① parts 同名行已有编码（解析行/绑定表写过的）；
      ② erp_bom_link 的 tree|product|… 行（复核页人工绑定 / 自动取号写入）；
      ③ erp_goods_info 同名产品（fgoodstype=1）的 fGoodsCode —— 推产品资料的品号就在这。
    外购成品节点（type=外购成品）同理 —— 它也是产品行。"""
    if not isinstance(tree, dict):
        return tree
    prods = [c for c in (tree.get("children") or [])
             if isinstance(c, dict) and str(c.get("type") or "") in ("product", "外购成品")]
    names = [str(p.get("name") or "").strip() for p in prods]
    names = [n for n in names if n]
    if not names:
        return tree
    # ② erp_bom_link：row_key = tree|product|<文件名>›<产品名>
    link_codes = {}
    try:
        from business_logic import biz_erp_fill as _fill
        from sqlalchemy import text as _t
        _fill.ensure_tables()
        with _fill._engine().connect() as c:
            for r in c.execute(_t(
                    "SELECT row_key, material_code FROM erp_bom_link "
                    "WHERE pdf_name=:k AND row_key LIKE 'tree|product|%'"), {"k": key}):
                _nm = str(r[0] or "").split("›")[-1].strip()
                _code = str(r[1] or "").strip()
                if _nm and _code and _nm not in link_codes:
                    link_codes[_nm] = _code
    except Exception:                                          # noqa: BLE001
        pass
    # ③ erp_goods_info：同名产品（fgoodstype=1）的 fGoodsCode —— 产品资料推送品号
    goods_codes = {}
    try:
        from common.db_common import engine as _eng
        from sqlalchemy import text as _t
        _ph = ",".join(":n%d" % i for i in range(len(names)))
        _params = {"n%d" % i: v for i, v in enumerate(names)}
        with _eng().connect() as c:
            for r in c.execute(_t(
                    "SELECT fGoodsName, fGoodsCode FROM erp_goods_info "
                    "WHERE fGoodsType='1' AND fGoodsName IN (%s)" % _ph), _params):
                _nm = str(r[0] or "").strip()
                _code = str(r[1] or "").strip()
                if _nm and _code and _nm not in goods_codes:
                    goods_codes[_nm] = _code
    except Exception:                                          # noqa: BLE001
        pass
    # ① parts 同名行已有编码
    part_codes = {}
    for p in (parts or []):
        _nm = str(p.get("name") or "").strip()
        _code = str(p.get("erp_material_code") or "").strip()
        if _nm and _code and _nm not in part_codes:
            part_codes[_nm] = _code
    for _pd in prods:
        if str(_pd.get("erp_material_code") or "").strip():
            continue
        _nm = str(_pd.get("name") or "").strip()
        _code = part_codes.get(_nm) or link_codes.get(_nm) or goods_codes.get(_nm) or ""
        if _code:
            _pd["erp_material_code"] = _code

    # ★ 2026-11-06：把 erp_bom_link 里**所有节点**（部件/材料）的 ERP 编码
    #   填到树节点上。按完整路径匹配（row_key 末尾路径），不是按名字——同名部件
    #   （如 LEG 1 和 LEG 2 下都有"横方焊管"）在 ERP 里是不同编码。
    #
    # ★★ 2026-11-06 修复（「21 个节点没父子关系」的第二真因）：
    #   row_key 的真实格式是 `tree|<tab>|<根名>›<产品>›…›<节点名>`，
    #   旧代码写 `_rk.split("›", 1)[1]` —— 只切掉**第一个** ›，
    #   拿到的是 `A项目图纸 - V1›LEG 1`（根名连同 `tree|assembly|` 前缀一起被留在了
    #   左半边然后被丢弃），而 DFS 里拼的 `_my_path` 是
    #   `001-1 (1)›A项目图纸 - V1›LEG 1` —— 两边永远对不上，
    #   于是**这一段兜底一次都没生效过**，合成装配层（UPPER 1/LEG 1/LEG 2…）
    #   全部没有 erp_material_code → 推标准 BOM 时它们的子件无处挂。
    #   正确做法：先按 `|` 剥离 `tree|<tab>|` 前缀（最多切 2 刀），剩下的才和
    #   DFS 路径同构；再保留「去根名」后的后缀匹配，兼容根名≠文件名的老数据。
    try:
        from business_logic import biz_erp_fill as _fill2
        from sqlalchemy import text as _t2
        _fill2.ensure_tables()
        # path_suffix -> code（tree|… 剥离前缀后的 › 分隔路径）
        path_link = {}
        with _fill2._engine().connect() as c:
            for r in c.execute(_t2(
                    "SELECT row_key, material_code FROM erp_bom_link WHERE pdf_name=:k"
                ), {"k": key}):
                _rk = str(r[0] or "")
                _cd = str(r[1] or "").strip()
                if not _cd or "›" not in _rk:
                    continue
                if _rk.startswith("tree|"):
                    # tree|<tab>|<根名>›<产品>›…›<名>  →  取第三个 | 之后的整段
                    _seg = _rk.split("|", 2)
                    _suffix = _seg[2].strip() if len(_seg) > 2 else ""
                else:
                    _suffix = _rk.split("›", 1)[1].strip()
                if _suffix:
                    path_link[_suffix] = _cd
        # DFS 遍历时维护路径，按路径后缀匹配（row_key 里多一层 project 名前缀）
        def _fill(node, path):
            if not isinstance(node, dict):
                return
            _nm = str(node.get("name") or "").strip()
            _my_path = (path + "›" + _nm) if path else _nm
            if not str(node.get("erp_material_code") or "").strip():
                # ① 全路径精确命中（新数据的标准情形）
                _cd = path_link.get(_my_path, "")
                if not _cd:
                    # ② 去根名后缀匹配：存的是「产品›…›名」，树里带根名
                    for _k, _v in path_link.items():
                        if _my_path.endswith("›" + _k):
                            _cd = _v
                            break
                if not _cd:
                    # ③ 再退一层：存的路径比树里长（根名不同），取尾部对齐
                    for _k, _v in path_link.items():
                        if _k.endswith("›" + _my_path):
                            _cd = _v
                            break
                if _cd:
                    node["erp_material_code"] = _cd
            for ch in (node.get("children") or []):
                _fill(ch, _my_path)
        _fill(tree, "")

        # ★★ 2026-11-06 修复（「21 个节点没父子关系」的第三真因）：
        #   erp_bom_link 里还有一类绑定 row_key = `<seq>|<part_no>|<name>`
        #   —— 那是「ERP 补齐写入 / 取号」按 parts 下标写进去的（biz_erp_fill._row_key）。
        #   旧代码只读了 tree|… 那一类，这类**从来没被读回树节点**，
        #   于是复核页显示「ERP 编码 02000012」（它走 links 表），推 BOM 的树里却是空
        #   （它走 parts.erp_material_code + tree|绑定）→ 两个页面口径打架，
        #   用户看到的就是「明明有编号，同步标准 BOM 却说没编号」。
        #   补：按 (图号, 名称) 建索引回填，图号优先（同名不同件号很常见）。
        #   ★ 2026-11-06 再修：树节点名常带图号后缀（"承重柱(CH-ZD-01)"），
        #     而绑定表里存的是部件名（"承重柱"）+ part_no（CH-ZD-01）——
        #     拿名字硬比必然对不上。所以**以 part_no 为第一匹配键**（它两边一致），
        #     名字只在 part_no 为空时才兜底。
        seq_link = {}
        try:
            from business_logic import biz_erp_fill as _fill3
            with _fill3._engine().connect() as c:
                for r in c.execute(_t2(
                        "SELECT part_no, name, material_code FROM erp_bom_link "
                        "WHERE pdf_name=:k AND row_key NOT LIKE 'tree|%%' "
                        "  AND ISNULL(material_code,'') <> ''"), {"k": key}):
                    _pn = str(r[0] or "").strip()
                    _nm = str(r[1] or "").strip()
                    _cd = str(r[2] or "").strip()
                    if not _cd:
                        continue
                    if _pn:
                        seq_link.setdefault(("p", _pn), _cd)
                    if _nm:
                        seq_link.setdefault(("n", _nm), _cd)
        except Exception:                                            # noqa: BLE001
            seq_link = {}

        if seq_link:
            def _fill2_seq(node):
                if not isinstance(node, dict):
                    return
                if not str(node.get("erp_material_code") or "").strip():
                    _pn = str(node.get("part_no") or "").strip()
                    _nm = str(node.get("name") or "").strip()
                    _cd = seq_link.get(("p", _pn)) if _pn else ""
                    if not _cd and _nm:
                        _cd = seq_link.get(("n", _nm), "")
                    if _cd:
                        node["erp_material_code"] = _cd
                for ch in (node.get("children") or []):
                    _fill2_seq(ch)
            _fill2_seq(tree)
    except Exception:                                                # noqa: BLE001
        pass
    return tree


def _apply_product_view_meta(product, rec):
    """把 `bom_view.products` 的产品身份回填到 build_tree 的产品节点。

    ★ 2026-11-30（BTT1174 订单 BOM 实报 FgItem.fW/fD/fH 为空）：
      `_build_tree_for` 走的是 `engine_bom.build_tree`，它的产品节点只有
      name/part_no=frame_0，没有 `bom_view` 里已算好的件号/图号/规格/净尺寸/
      ERP 类别/BOM 模板/工序；订单 BOM 的 `_find_product_node` 又只认这棵树，
      于是产品规格 2118×985×1586 在报文里变成空。产品元数据只认 bom_view
      产品行，这里按 product_prefix 回填，避免每个出口各拼一套。
    """
    if not isinstance(product, dict):
        return
    products = ((rec or {}).get("bom_view") or {}).get("products") or {}
    if not products:
        return
    stack = [product]
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            continue
        if str(node.get("type") or "") == "product":
            pfx = str(node.get("product_prefix") or node.get("prefix") or "").strip()
            meta = products.get(pfx) or {}
            if meta:
                _nm = str(meta.get("name") or "").strip()
                if _nm and not re.match(r"^frame_\d+$", _nm, re.I):
                    node["name"] = _nm
                for _k in ("part_no", "drawing_no", "spec", "spec_source",
                           "net_l", "net_w", "net_h", "net_src",
                           "erp_material_code", "erp_match_status",
                           "sort_code", "sort_name", "make_type", "material",
                           "bom_template_code", "bom_template_name"):
                    _v = meta.get(_k)
                    if _v not in (None, "", [], {}):
                        node[_k] = _v
                _ps = meta.get("procs") or meta.get("processes") or []
                if _ps:
                    node["procs"] = [dict(_p) if isinstance(_p, dict)
                                     else {"name": str(_p), "times": 1}
                                     for _p in _ps]
                    node["processes"] = [str((_p or {}).get("name") or "")
                                         for _p in node["procs"]
                                         if str((_p or {}).get("name") or "").strip()]
        stack.extend(node.get("children") or [])


def _build_tree_for(key, persist_materials=True):
    """按文件名把库里的部件重新建成树（唯一入口，别在别处再拼一遍）。

    ★ 2026-10-12：project_name=key（文件名）—— 整体文件是「项目」根，
       其下按总装图号(product_prefix)分出多个「产品」（如 双板立柱/单板立柱/扶手管）。"""
    rec = m.db_load_parse(key) or {}
    parts = rec.get("parts") or []
    if not parts:
        raise HTTPException(404, f"「{key}」还没有解析结果，先去首页解析")
    parts, asms, _ = _normalize_record(key, rec)
    # ★ 2026-11-04（用户实报「二层次卧床头柜才是产品的总装图」）：标题栏产品名早在解析期
    #   就落进了 rec["product_name"]，但这里没往下传 → build_tree 的单产品兜底只能退回
    #   文件名，产品行变成「<文件名> 总装图」、真产品名掉到 1.1.1 当部件。
    #   多产品图纸不受影响：product_name 只在「整批无前缀标签」时参与命名。
    product = m.build_tree(parts, assemblies=asms, project_name=key,
                           product_name=_rec_product_name(rec))
    # ★ 2026-11-05：产品节点补 erp_material_code（产品行「ERP编码」列 / BOM 推送主物料）
    _attach_product_erp(product, key, parts)
    # ★ 2026-11-30（BTT1174）：产品件号/图号/规格/净尺寸/ERP 类别/BOM 模板/工序
    #   统一从 `bom_view.products` 回填，订单 BOM 与界面共用同一个产品身份。
    _apply_product_view_meta(product, rec)
    # ★ 2026-11-06：派生材料自动入库——build_tree 现场派生的材料行（方管/钢板/封边条等）
    #   没经过解析期的 ensure_material_master，导致基础数据页材料表只有 PA6/Q235 两行。
    #   现在建树后遍历材料节点，把派生材料 upsert 到 material_master（密度/单位自动补齐）。
    # ★ 2026-11-23：订单BOM 加载/体检只读已落库数据，不再做 7 万行材料主档 upsert
    #   （persist_materials=False）——这是 40 秒耗时的主因，前置解析已保存过材料。
    if persist_materials:
        try:
            from backend.bom_master_data import ensure_material_master as _emm
            _mat_rows = []
            def _collect_mat(nd):
                if isinstance(nd, dict) and str(nd.get("category") or "") == "材料":
                    _mat_rows.append({
                        "name": nd.get("name"),
                        "material": nd.get("material") or nd.get("name"),
                        "spec": nd.get("spec") or nd.get("spec_note"),
                        "usage_unit": nd.get("usage_unit"),
                    })
                for ch in (nd.get("children") or []):
                    _collect_mat(ch)
            _collect_mat(product)
            if _mat_rows:
                _emm(_mat_rows, log=[])
        except Exception as _e:                                    # noqa: BLE001
            # 影响业务数字：派生材料行没入库 → 界面材料数与材料费为 0，必须留堆栈
            _api_log.warning("派生材料自动入库失败（不阻断建树）：%s: %s",
                         type(_e).__name__, _e, exc_info=True)
    return product, parts


# ---------- BOM 树状表路由（已搬入 bom_router.py） ----------
# 以下路由已搬入 bom_router.py，此处删除旧实现：
# - /api/bom/{key}/save
# - /api/bom/{key}
# - /api/bom/{key}/confirm
# - /api/bom/{key}/export
# - /api/bom-trees
# - /api/bom/{key}/node_fields


def parse_modes():
    """三种解析模式的说明（前置 / 流程 / 产出 / 局限），供首页下拉下方动态展示。"""
    return {"items": pm.all_modes(), "order": list(pm.ORDER)}


def _record_pdf_path(key):
    """只取 cad_parse_result.pdf_path（不反序列化 parts/assemblies 大 JSON）。

    重新解析/体检每次点击都要回溯原图；db_load_parse 会把整份解析结果读出来，
    大图一次几 MB，纯属 IO 浪费。查询失败返回 None（调用方再回退完整读）。
    """
    try:
        from common.db_common import engine as _eng
        from sqlalchemy import text as _text
        with _eng().connect() as c:
            row = c.execute(_text(
                "SELECT pdf_path FROM cad_parse_result WHERE pdf_name=:k"),
                {"k": str(key or "")}).first()
        return str((row[0] if row else "") or "").strip()
    except Exception:                                        # noqa: BLE001
        return None


def _preflight_target(path, key):
    """定位「体检对象」到底是盘上哪个文件（2026-10-29）。

    ★ 2026-12-03（服务器部署后「重新解析」报找不到原图）：
      记录里的 pdf_path 可能来自客户端本机（服务器上没有），上传目录里又同时有
      `x.dwg` 与派生的 `x_lrdwg.dxf`；旧逻辑按 mtime 取最新，拿到派生件。
      现在：记录路径 → 上传目录「同名原图」（排除派生件，DWG 优先）→ 结果目录，
      派生件只作最后兜底，并在 via 里写明「原图已丢失」。

    返回 (path, via, tried)：
      · path 非空 → 命中的图纸全路径；via = 人话说明它从哪找到的（前端显示体检对象来源）
      · path 为空 → 没找到，tried = 找过哪些位置（拼进提示，别让用户猜）
    查找顺序：① 本次上传路径（还在盘上）→ ② 该记录入库时记的原始图纸路径
              → ③ 上传目录里的同名原图（DWG > DXF > PDF > 图片，再取最新）
              → ④ 工作内容目录 result_root 里的同名 DWG/DXF → ⑤ 派生件兜底。
    """
    tried = []
    from backend.upload_service import is_derived_file as _derived
    _derived_hit = ""
    p = str(path or "").strip()
    if p and os.path.isfile(p):
        if not _derived(os.path.basename(p)):
            return p, "本次上传的图纸", tried
        _derived_hit = p
        tried.append(f"上传的是派生图纸：{p}")
    if p:
        tried.append(f"上传路径已失效：{p}")

    k = str(key or "").strip()
    if not k:
        return "", "", tried
    # 同一图纸的键变体（带/不带扩展名）+ 各种扩展名都要认
    stems = set()
    for x in (m.key_variants(k) or [k]):
        stems.add(os.path.splitext(str(x))[0].casefold())
    stems.add(os.path.splitext(k)[0].casefold())

    # ② 库记录里的原始路径（cad_parse_result.pdf_path）；派生件不认，留作兜底
    rp = _record_pdf_path(k)
    if rp is None:                                            # SQL 失败才回退整份读取
        try:
            rec = m.db_load_parse(k) or {}
        except Exception:                                     # noqa: BLE001
            rec = {}
        rp = str(rec.get("pdf_path") or "").strip()
    if rp and os.path.isfile(rp):
        if not _derived(os.path.basename(rp)):
            return rp, "入库记录里的原始图纸", tried
        _derived_hit = _derived_hit or rp
        tried.append(f"记录里只有派生图纸：{rp}")
    elif rp:
        tried.append(f"记录里的原始路径已失效：{rp}")

    # ③ 上传目录同名原图：排除派生件，按「DWG > DXF > PDF > 图片」优先，再取最新
    from backend.upload_service import _DRAWING_EXT_RANK as _rank
    best, best_key = "", None
    try:
        from common.app_config import upload_dir as _upload_dir
        _updir = _upload_dir()
        for fn in os.listdir(_updir):
            fp = os.path.join(_updir, fn)
            if not os.path.isfile(fp) or _derived(fn):
                continue
            if os.path.splitext(fn)[0].casefold() not in stems:
                continue
            r = _rank.get(os.path.splitext(fn)[1].lower(), 9)
            try:
                mt = os.path.getmtime(fp)
            except OSError:
                mt = 0.0
            cand = (r, -mt)
            if best_key is None or cand < best_key:
                best, best_key = fp, cand
    except OSError:
        pass
    if best:
        return best, "上传目录里的同名原图", tried
    tried.append(f"上传目录没有 {k} 的原始图纸文件")

    # ④ 工作内容目录（bom / 文件夹解析的记录，原始图纸常在 result_root 下）
    root = str(m.CONFIG.get("result_root", "") or "")
    if root and os.path.isdir(root):
        try:
            c = _find_dwg_source(k, sorted(stems), root)
        except Exception:                                     # noqa: BLE001
            c = ""
        if c:
            return c, "工作内容目录里的同名图纸", tried
        tried.append(f"工作内容目录（{root}）没有 {k} 的 DWG/DXF")

    # ⑤ 只剩派生件：明确告知来源，别假装找到了原图
    if _derived_hit:
        return _derived_hit, "派生图纸（原图已在服务器上丢失）", tried
    return "", "", tried


_REPARSE_IMG_EXT = (".png", ".jpg", ".jpeg", ".webp", ".bmp")


def _reparse_info(key):
    """当前记录「重新解析」所需的最小参数：原文件路径 + 解析模式。

    前端只渲染按钮，路径回溯 / 模式判定都在后端完成：
      · 文件优先走 _preflight_target（库里的 pdf_path → 上传目录同名 → 结果目录）
      · 模式按原文件扩展名判定，避免「重派生落库」把 source 覆盖后丢模式
    """
    path, via, tried = _preflight_target("", key)
    ext = os.path.splitext(str(path or ""))[1].lower()
    if ext in (".dwg", ".dxf"):
        mode = "cad"
    elif ext in _REPARSE_IMG_EXT:
        mode = "img"
    elif ext == ".pdf":
        mode = "vlm"
    else:
        try:
            rec = m.db_load_parse(key) or {}
        except Exception:                                    # noqa: BLE001
            rec = {}
        src = str(rec.get("source") or "").strip().lower()
        mode = src if src in ("cad", "img", "vlm", "genbom") else "vlm"
    return {
        "ready": bool(path),
        "path": path,
        "name": os.path.basename(path) if path else "",
        "mode": mode,
        "via": via,
        "msg": ("将清空该图旧解析、缓存与入库记录，再用原文件重新解析。"
                if path and "派生" not in via else
                ("将用派生的 DXF 重新解析（服务器上原图已丢失，结果可能与原图有差异）。"
                 if path else "找不到原始图纸文件；请重新上传或选择历史。")),
        "tried": list(tried or [])[:6],
    }


def _parse_run_info(key, session=None):
    """按图日志 → 当前记录一轮解析的全程秒数 + 四个管道节点累计秒数。

    口径：取该图最后一次 `[mark] worker start` 会话，时间点来自日志行时间戳；
    step1/2/3 分别取「三层解析完成 / 识图+归一完成 / 报价快照落库」的日志时刻，
    step4 取会话结束（含落库与示意图生成）。前端只渲染数组，不推导时间。
    """
    try:
        from common import parse_log as _pl
        sess = session or _pl.latest_session(key)
        lines = list(sess.get("lines") or [])
        if not lines:
            return {}
        start = time.mktime(time.strptime(str(sess.get("started_at") or ""),
                                         "%Y-%m-%d %H:%M:%S"))
        end = time.mktime(time.strptime(str(sess.get("finished_at") or ""),
                                        "%Y-%m-%d %H:%M:%S"))
        if end < start:
            return {}
        total = round(end - start, 1)

        def _at(pattern):
            hit = None
            for ln in lines:
                if not re.search(pattern, ln):
                    continue
                try:
                    hit = time.mktime(time.strptime(ln[1:20], "%Y-%m-%d %H:%M:%S"))
                except Exception:                            # noqa: BLE001
                    continue
            return None if hit is None else max(0.0, hit - start)

        t1 = _at(r"三层解析（read_cad|① 解析层完成")
        t2 = _at(r"识图\+归一|cad_recognize 全程")
        t3 = _at(r"已落库报价快照|落库 db_save_parse")
        t1 = min(total, t1 if t1 is not None else 0.0)
        t2 = min(total, max(t1, t2 if t2 is not None else t1))
        t3 = min(total, max(t2, t3 if t3 is not None else t2))
        return {
            "total_s": total,
            "timings": [round(t1, 1), round(t2, 1), round(t3, 1), total],
            "completed": bool(sess.get("completed")),
            "started_at": sess.get("started_at") or "",
            "finished_at": sess.get("finished_at") or "",
            "log_path": sess.get("path") or "",
        }
    except Exception:                                        # noqa: BLE001
        return {}


def parse_log_detail(key: str = ""):
    """某张图纸最后一次解析会话的完整日志 + 步骤秒数（历史记录也能看）。"""
    key = str(key or "").strip()
    if not key:
        raise ValueError("缺少图纸名 key")
    from common import parse_log as _pl
    sess = _pl.latest_session(key)
    run = _parse_run_info(key, session=sess)
    return {
        "ok": True,
        "key": key,
        "path": sess.get("path") or "",
        "started_at": sess.get("started_at") or "",
        "finished_at": sess.get("finished_at") or "",
        "lines": list(sess.get("lines") or [])[-1200:],
        "msg": "" if sess.get("lines") else "该图纸还没有落盘解析日志",
        **run,
    }


def preflight(body: PreflightIn, doc=None):
    """🔍 图纸体检：解析前先说清楚这份图纸缺什么（blockers / warnings / hints）。

    ★ 2026-10-29：体检对象跟着「当前文件」走 —— 前端可只上发 key（当前文件名），
    后端按记录回溯原始图纸；path 与 key 同时给时，path 只在「就是要体检这份上传文件」时用。
    """
    if isinstance(body, dict):                      # 兼容 parse_router 委托传入的 dict
        body = PreflightIn(**body)
    key = str(body.key or "").strip()
    path, via, tried = _preflight_target(body.path, key)
    if not path:
        if str(body.path or "").strip():
            # 只报了个路径且不在盘上：保留老行为，交给 pf.preflight 报「文件不存在」硬伤，
            # 让用户在报告里看到原因，而不是弹一个 400。
            path = str(body.path).strip()
            via = "本次上传的图纸"
        elif key:
            why = "；".join(tried) or "记录里没有留下原始路径"
            raise HTTPException(404, f"找不到当前文件「{key}」的图纸本体（{why}）"
                                     "—— 这份记录没留下可访问的原图，请重新上传该图纸后再体检")
        else:
            raise HTTPException(400, "缺少 path（请先在首页上传图纸，"
                                     "或在「数据库解析记录」点选当前文件）")
    try:
        # ★ 2026-11-26：体检结果跨入口共用（第①步 check 与单独体检同源），
        #   同一内容未重新上传时直接命中缓存，不再各自 read_document 一遍。
        rep = pf.cached_preflight(path, body.unit or "auto", body.mode or "vlm")
        if rep is None:
            # doc 为空时不传该关键字：兼容旧调用方/测试里的 preflight spy（不接受 doc）。
            if doc is None:
                rep = pf.preflight(path, unit=body.unit or "auto", mode=body.mode or "vlm")
            else:
                rep = pf.preflight(path, unit=body.unit or "auto", mode=body.mode or "vlm",
                                   doc=doc)
    except Exception as e:                                     # noqa: BLE001
        raise HTTPException(500, f"体检失败：{type(e).__name__}: {e}")
    rep["text"] = pf.preflight_text(rep)
    # ★ 体检对象回显：前端必须显示「体检的是哪份图纸 + 从哪找到的」，杜绝再出现张冠李戴无从发现
    rep["key"] = key
    rep["target_via"] = via
    # ★ 2026-11-14：BOM 结构校验（只读对账）作为体检的附加段。
    #   体检回答「这份图纸能不能解析」，结构校验回答「库里已存的结构对不对」——
    #   两个不同的问题，各占一段，不混进 blockers（否则会把「重解析可解」的文件误报成硬伤）。
    #   只对有入库记录的图纸（key 非空）执行；全程 SELECT，绝不在体检路径里写库。
    #   任何异常都收敛成 struct.ok=False 并**整段不显示**，绝不让它拖垮体检本身。
    rep["struct"] = _struct_check_for(key) if key else {
        "ok": False, "check": None, "reason": "未指定图纸名（当前文件），跳过结构校验"}
    # ★ 2026-11-25（用户口径「步骤不能跳着点、状态存后台和数据库」）：
    #   体检出报告 = 第①步完成，进度落库；第②步的进入资格由后端算，前端不自己判。
    if key:
        try:
            wf.mark(key, 1)
        except Exception as _wf_e:                            # noqa: BLE001
            print(f"[提示] 第①步进度写入跳过：{type(_wf_e).__name__}: {_wf_e}")
    return rep


def _struct_check_for(key: str) -> dict:
    """给体检用的结构校验（只读）。绝不抛、绝不写库、失败即当不可用。"""
    try:
        from backend.routers.gnn_router import _read_parts
        from backend.graph.sources import load_vlm
        from backend.graph.checker import check_structure, ISSUE_LABELS

        parts, asms, err = _read_parts(key)
        if err or not parts:
            return {"ok": False, "check": None, "reason": err or "无部件行"}
        vlm, vlm_info = load_vlm(key)
        rep = check_structure(key, parts, asms, vlm)
        rep["vlm_source"] = vlm_info
        rep["issue_labels"] = ISSUE_LABELS
        rep["summary"] = {
            "rows": rep["rows"],
            "hard": rep.get("hard_count", 0),
            "soft": rep.get("soft_count", 0),
            "by_type": rep.get("counts", {}),
            "verdict": ("结构干净" if not rep.get("counts")
                        else f"{rep.get('hard_count', 0)} 处硬伤 / "
                             f"{rep.get('soft_count', 0)} 处隐患需人工复核"),
        }
        return {"ok": True, "check": rep}
    except Exception as e:                                     # noqa: BLE001
        # silent-by-design: 结构校验是体检的附加段，失败即整段不显示；原因写进 reason 供排查
        return {"ok": False, "check": None,
                "reason": f"结构校验不可用: {type(e).__name__}: {str(e)[:120]}"}


def _find_dwg_source(key, stems, root):
    """（2026-10-15 七区薄化）正文已下沉 business_logic.biz_cad_recognize.find_dwg_source。"""
    return _zcad.find_dwg_source(key, stems, root)


def _record_images(key):
    """图纸大图收集（record() 纯计算段，2026-10-15 本文件内部结构优化）。

    不依赖 STATE / _log / HTTPException，只读引擎 m 与标准库，故可在本文件内独立成段。
    返回 (imgs, url→图号, url→文件名)。
    """
    imgs = []
    _img_no = {}                     # url → 图号（2026-10-14：供前端按图号过滤）
    _img_name = {}                   # url → 文件名
    _no_by_fn = {}                   # 帧图文件名 → 图号（来自图框清单元数据 drawing_frame_meta，最准）
    try:
        root = m.CONFIG.get("result_root", "")
        def _no_from_fn(fn):
            """文件名 → 图号。

            帧图 2026-10-14 起已按图号命名（FBSA2A24001-3.png），且元数据里落了
            drawing_no —— 优先取元数据；其余（page_00 / *_preview / frame_XX）不是图纸，
            不给图号，避免把预览图混进「按图号」的过滤结果里。"""
            _n = _no_by_fn.get(fn)
            if _n:
                return _n
            st = os.path.splitext(os.path.basename(fn or ""))[0]
            # ★ 2026-11-23：出图产物名叫「图号_16位内容指纹」（T209F01V1_56f86e7ba4d3323c.png），
            #   指纹是渲染缓存键，不是图号的一部分 —— 不剥掉，图号列会显示成一长串乱码。
            st = re.sub(r"_[0-9a-f]{8,16}$", "", st, flags=re.I)
            low = st.lower()
            if low.startswith(("page_", "frame_", "sheet_", "tile_")) \
                    or low.endswith(("_preview", "_ai")):
                return ""
            if len(st) >= 5 and sum(c.isdigit() for c in st) >= 3 \
                    and re.match(r"^[A-Za-z]", st):
                return st
            return ""
        def _url(d, fn):
            # ★ 2026-10-11 修正：result_root 含中文（工作内容），Starlette 对 URL 路径里的
            #   非 ASCII 字节（如 果 U+679C 的末字节 0x9C）解码会损坏 → 404。改用 base64
            #   (纯 ASCII) 编码相对路径，路由端解码还原，彻底绕开编码损坏。
            rel = os.path.relpath(d, root).replace("\\", "/")
            sub = rel + "/" + fn
            tok = base64.urlsafe_b64encode(sub.encode("utf-8")).rstrip(b"=").decode()
            # ★ 2026-11-30：同一路径的 PNG 可能被重渲染覆盖，浏览器按 URL 缓存会继续
            #   显示旧图（BTT1174 明细栏 \M+2 乱码就是这么复现的）。mtime 进查询串
            #   只影响缓存键，/api/img 路由仍按 token 取文件。
            try:
                _v = int(os.path.getmtime(os.path.join(d, fn)))
            except OSError:
                _v = 0
            _u = "/api/img/" + tok + (("?v=%d" % _v) if _v else "")
            _img_no.setdefault(_u, _no_from_fn(fn))
            _img_name.setdefault(_u, fn)
            return _u
        # 键变体：扩展名 + 转换后缀（_lrdwg/_oda/_conv）双向互认，新产物按后缀键落盘也能扫到
        stems = {os.path.splitext(str(x))[0] for x in (m.key_variants(key) or [key])}
        # —— ezdxf 预览（兼容 key 带/不带扩展名两种情况）——
        # ★ 2026-10-13「按图框出图」：frames/ 子目录里的一框一图（4000px 级、单色黑、
        #   裁白边）是全项目最清晰的图，排最前做默认预览；点下一页逐框翻看。
        #   由解析期（VLM 前 4 框）+ 解析收尾后台线程（全量框）生成，此处只读现成的。
        for st in stems:
            try:
                d = m.cad_img_dir_for(st)
            except Exception:                                 # noqa: BLE001
                continue
            _fd = os.path.join(d, "frames") if d else ""
            if os.path.isdir(_fd):
                # ★ 2026-10-20：图框清单已改落库 drawing_frame_meta(kind='frames')，
                #   原读本地 <frames>/_frames.json。读库失败 → 按「无清单」处理（降级列目录）。
                _order = []
                _meta_stale = False
                try:
                    from backend.dal.biz_parse_persist import db_load_frame_meta as _lfm
                    _mj = _lfm(st, "frames") or {}
                except Exception:                             # noqa: BLE001  # silent-by-design: 图框清单读库失败按「无清单」降级读本地目录
                    _mj = {}
                # ★ 2026-11-30（用户实报「乱码早上修好又出现」）：库里的帧清单必须
                #   带当前出图后端版本。旧记录（尤其 11-27 vector_crop 的
                #   selection_438…）文件名仍在磁盘上，单看「文件存在」会一直把
                #   旧渲染当新图返回 —— 明细栏的 \M+2 形码就是这么复现的。
                #   版本不匹配一律当无清单，下面按本地清单/最新完整选区重取。
                _native_ver = ""
                try:
                    from backend import cadrender_native as _crn
                    _native_ver = str(getattr(_crn, "_BACKEND_VERSION", "") or "")
                except Exception:                             # noqa: BLE001
                    _native_ver = ""
                _mj_ok = bool(_mj.get("frames")) \
                    and not bool(_mj.get("partial")) \
                    and str(_mj.get("renderer") or "") == "cadrender-native" \
                    and str(_mj.get("renderer_version") or "") == _native_ver
                if _mj and not _mj_ok:
                    _meta_stale = True
                    _mj = {}
                if not _mj.get("frames"):
                    try:
                        with open(os.path.join(_fd, "render_manifest.json"), encoding="utf-8") as _mf:
                            _mj = json.load(_mf)
                        if (bool(_mj.get("partial"))
                                or not (str(_mj.get("renderer") or "") == "cadrender-native"
                                        and str(_mj.get("renderer_version") or "") == _native_ver)):
                            _meta_stale = True
                            _mj = {}
                    except (OSError, ValueError):                  # silent-by-design: 本地清单缺失/损坏只少个排序依据
                        _mj = {}
                # ★ 2026-11-21：库里的旧帧清单可能指向已被清理的图片；若一个文件都不在，
                #   不能直接返回空图，仍要尝试同目录 render_manifest.json（预览图兜底）。
                elif not any(os.path.isfile(str((_x or {}).get("file") or ""))
                             for _x in (_mj.get("frames") or [])):
                    try:
                        with open(os.path.join(_fd, "render_manifest.json"), encoding="utf-8") as _mf:
                            _mj = json.load(_mf)
                        # 旧清单兜底同样必须验版本，否则 5012px 旧帧会从这里复活。
                        if not (str(_mj.get("renderer") or "") == "cadrender-native"
                                and str(_mj.get("renderer_version") or "") == _native_ver):
                            _mj = {}
                    except (OSError, ValueError):                  # silent-by-design: 本地清单缺失/损坏只少个排序依据
                        pass
                for _x in (_mj.get("frames") or []):
                    if not _x.get("file"):
                        continue
                    _order.append(_x.get("file"))
                    # ★ 2026-10-14：帧图按图号命名，图号直接从元数据取（别猜文件名）
                    _no_by_fn[os.path.basename(_x.get("file"))] = \
                        str(_x.get("drawing_no") or "")
                _seen = set()
                for _p in _order:                             # 按元数据顺序（图框序）排
                    if _p and os.path.isfile(_p):
                        _fn = os.path.basename(_p)
                        if _fn not in _seen:
                            _seen.add(_fn)
                            imgs.append(_url(os.path.dirname(_p), _fn))
                # ★ 2026-10-17（V3 出现 79 张）：元数据没覆盖到的文件**不再无脑补进画廊**。
                #   老逻辑把 frames/ 下所有 png 都列出来，而目录里堆着三代命名的历史残留
                #   （frame_XX.png / 图号.png / 图号_02.png）→ 32 张有效图被显示成 79 张。
                #   元数据可靠时**以元数据为准**（它才是「本次解析到底出了哪些图」的事实来源）；
                #   只有元数据缺失/为空时才退回扫目录，保证老数据仍能看图。
                if not _order and not _meta_stale:
                    for fn in sorted(os.listdir(_fd)):        # 元数据缺失 → 兜底扫目录
                        if fn.lower().endswith((".png", ".jpg", ".jpeg", ".webp")) \
                                and fn not in _seen and not fn.startswith("_"):
                            _seen.add(fn)
                            imgs.append(_url(_fd, fn))
                # ★ 2026-11-23（用户实报「图纸图片加载不出来 / 0 0」真因）：
                #   解析期的图框出图走的是「子集渲染」分支（biz_frame_render 里
                #   `out_dir = frames/selection_<hash>`），真图落在 frames 的子目录里，
                #   而这里只扫 frames/ 根 → 明明出过图，接口却返回 0 张。
                #   根目录没有图时兜底扫 selection_* 子目录（多份选区取最近改过的一组）。
                if not imgs:
                    try:
                        _subs = [os.path.join(_fd, x) for x in os.listdir(_fd)
                                 if x.startswith("selection_")
                                 and os.path.isdir(os.path.join(_fd, x))]
                        # ★ 2026-11-30：子集补渲目录（partial=True）不能当全量预览；
                        #   只挑「完整」选区里最新的一组，否则 4 张补渲图会把
                        #   25 张全量图盖掉（BTT1174 实测）。
                        _good = []
                        _stale_good = []
                        for _sd in _subs:
                            try:
                                with open(os.path.join(_sd, "render_manifest.json"),
                                          encoding="utf-8") as _mf:
                                    _sj = json.load(_mf)
                                if _sj.get("partial"):
                                    continue
                                # ★ 2026-11-30（乱码回归根治）：旧完整选区可能没有
                                #   renderer 元数据（11-30 13:45 的 25 张干净图就是
                                #   这种），不能因为「无版本」把它判死；只有显式声明了
                                #   其它 renderer/版本才排除。partial 目录永远不能用。
                                _sr = str(_sj.get("renderer") or "")
                                _sv = str(_sj.get("renderer_version") or "")
                                if _sr and _sr != "cadrender-native":
                                    continue
                                _paths = [str((r or {}).get("file") or "")
                                          for r in (_sj.get("frames") or [])]
                                _paths = [p for p in _paths if p and os.path.isfile(p)]
                                if not _paths:
                                    continue
                                # ★ 2026-12-01（版本升级后图纸预览再次全空）：
                                #   当前版本优先；没有当前版本时，保留最新一套
                                #   「完整」旧版帧图做降级预览，避免渲染内核一升级
                                #   就整栏「尚未选择图纸」。partial 旧图仍禁用。
                                _is_cur = (not _sv) or _sv == _native_ver
                                (_good if _is_cur else _stale_good).append(
                                    (os.path.getmtime(_sd), _paths))
                            except (OSError, ValueError):
                                continue
                        _good.sort(key=lambda t: t[0], reverse=True)
                        _stale_good.sort(key=lambda t: t[0], reverse=True)
                        _subs = [p for _, p in (_good or _stale_good)]
                    except OSError:
                        _subs = []
                    for _sd in _subs:
                        if isinstance(_sd, list):
                            _sfns = [os.path.basename(p) for p in _sd]
                            for fn in _sfns:
                                imgs.append(_url(os.path.dirname(_sd[0]), fn))
                            break
                        try:
                            _sfns = sorted(fn for fn in os.listdir(_sd)
                                           if fn.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
                                           and not fn.startswith("_"))
                        except OSError:
                            continue
                        if _sfns:
                            for fn in _sfns:
                                imgs.append(_url(_sd, fn))
                            break
        for st in stems:
            try:
                d = m.cad_img_dir_for(st)
            except Exception:                                 # noqa: BLE001
                continue
            if os.path.isdir(d):
                # ★ 2026-10-13「按图框出图」：frames/ 一框一图排最前（上方已处理）；
                #   ★ 2026-10-14：{stem}_preview.png 整图已下线，不再进展示列表；
                #   *_ai.png / *.ai.jpg 不进列表。
                _fns = [fn for fn in os.listdir(d)
                        if fn.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
                        and not fn.lower().endswith(("_ai.png", ".ai.jpg"))
                        and not fn.lower().endswith("_preview.png")]
                _fns.sort()
                for fn in _fns:
                    imgs.append(_url(d, fn))
        # ★ 2026-10-14：整图预览（{stem}_preview.png）已下线 —— 不再现渲、不再展示。
        #   上面 frames/ 一框一图已覆盖全部图纸；整图文字 <1px 没有信息量。
        # —— vlm(PDF) 页图兜底 ——
        if root and os.path.isdir(root):
            try:
                pdir = m.pdf_img_dir_for(key)
                if os.path.isdir(pdir):
                    for fn in sorted(os.listdir(pdir)):
                        u = _url(pdir, fn)
                        if fn.lower().endswith((".png", ".jpg", ".jpeg", ".webp")) and u not in imgs:
                            imgs.append(u)
            except Exception:                                 # noqa: BLE001
                pass
    except Exception:                                        # noqa: BLE001
        pass
    return imgs, _img_no, _img_name


def _api_img_url_for_path(path):
    """把白名单目录内的真实图片路径转成前端可用的 /api/img/<base64> URL。"""
    import base64 as _b64
    try:
        real = os.path.realpath(os.path.abspath(str(path or "")))
        if not os.path.isfile(real):
            return ""
        for root in _allowed_file_roots():
            try:
                common = os.path.commonpath((os.path.realpath(root), real))
            except ValueError:
                continue
            if os.path.normcase(common) != os.path.normcase(os.path.realpath(root)):
                continue
            rel = os.path.relpath(real, os.path.realpath(root)).replace("\\", "/")
            tok = _b64.urlsafe_b64encode(rel.encode("utf-8")).rstrip(b"=").decode()
            return "/api/img/" + tok
    except Exception:                                        # noqa: BLE001
        pass
    return ""


def _cached_frame_preview(key, path=""):
    """只读已落盘的图框清单，不做任何渲染。

    检查阶段先看有没有上次解析留下的高清图框：有就直接返回（毫秒级），
    没有才走 cadrender 总览。这样既保住“有高清图就看高清图”，也不会因为
    一次检查把 32 个图框重新光栅化。
    """
    t0 = time.perf_counter()
    out = {"ok": False, "images": [], "kind": "cad_frames", "key": key,
           "page_count": 0, "frame_count": 0, "assembly_count": 0,
           "log": [], "error": "", "deferred": False, "preview_mode": "cached_frames",
           "elapsed_ms": 0, "cache_hit": True}
    try:
        d = m.cad_img_dir_for(key)
        fd = os.path.join(d, "frames") if d else ""
        manifest = os.path.join(fd, "render_manifest.json")
        if not os.path.isfile(manifest):
            out["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)
            return out
        # 源图比清单新 → 同名重传/改图，旧帧不能冒充本次检查结果。
        if path and os.path.isfile(path) \
                and os.path.getmtime(path) > os.path.getmtime(manifest):
            out["log"].append("[cache] 源图比图框清单新，跳过旧帧缓存")
            out["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)
            return out
        with open(manifest, encoding="utf-8") as fh:
            data = json.load(fh)
        # 旧 vector_crop/manifest 没有 renderer 字段；旧 cadrender v2/v3 也必须
        # 按当前版本失效，否则改代码后仍会把上一代帧当成新结果返回。
        _nv = ""
        try:
            from backend import cadrender_native as _crn0
            _nv = str(getattr(_crn0, "_BACKEND_VERSION", "") or "")
        except Exception:                             # noqa: BLE001
            _nv = ""
        if str(data.get("renderer") or "") != "cadrender-native" \
                or str(data.get("renderer_version") or "") != _nv:
            out["log"].append("[cache] 旧渲染清单（版本不符），跳过")
            out["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)
            return out
        recs = data.get("frames") or []
        urls, seen = [], set()
        for rec in recs:
            path = str((rec or {}).get("file") or "")
            if not path or path in seen or not os.path.isfile(path):
                continue
            seen.add(path)
            u = _api_img_url_for_path(path)
            if u:
                urls.append(u)
        out.update({
            "ok": bool(urls), "images": urls,
            "page_count": len(urls), "frame_count": len(recs),
            "assembly_count": len(recs),
            "log": ["[cache] 命中已落盘图框 %d 张（清单 %s）"
                    % (len(urls), os.path.basename(manifest))],
        })
    except Exception as e:                                   # noqa: BLE001
        out["error"] = "%s: %s" % (type(e).__name__, str(e)[:120])
    out["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)
    return out


def _prepare_drawing_images_fast(path, key, max_w=2048):
    """检查阶段的**兜底总览**：仅当矢量/几何预解析失败时才用。

    正常路径已改为 `_prepare_drawing_images` 一次出全量高清图；本函数只在坏文件/
    转码失败时给前端一张可看的图，避免检查步骤空白。它不写 `dwg_img/frames`，
    只写 `dwg_img/check_fast`，不会污染解析阶段的高清图缓存。
    """
    out = {"ok": False, "images": [], "kind": "cadrender_overview", "key": key,
           "page_count": 0, "frame_count": 0, "assembly_count": 0,
           "log": [], "error": "", "deferred": True, "preview_mode": "",
           "elapsed_ms": 0}
    try:
        from backend import cadrender_preview as _crp
        out_dir = os.path.join(m.cad_img_dir_for(key), "check_fast")
        res = _crp.render_overview(path, out_dir, max_w=max_w)
        urls = []
        for rec in (res.get("images") or []):
            u = _api_img_url_for_path((rec or {}).get("file"))
            if u:
                urls.append(u)
        out.update({
            "ok": bool(urls),
            "images": urls,
            "page_count": len(urls),
            "log": list(res.get("log") or []),
            "error": "" if urls else (res.get("error") or "cadrender 未生成总览"),
            "preview_mode": res.get("mode") or "",
            "elapsed_ms": res.get("elapsed_ms") or 0,
            "cache_hit": bool(res.get("cache_hit")),
        })
    except Exception as e:                                   # noqa: BLE001
        out["error"] = "%s: %s" % (type(e).__name__, str(e)[:160])
    return out


def _prepare_drawing_images(path, mode, key, doc=None, doc_path=None,
                            raw=None, frames=None, max_w=8192, limit=None,
                            no_parallel=False, reuse_cached=False):
    """图纸检查阶段独立出图：只做本地渲染/转图，不调用 AI 解析。

    · 图片：直接回源图；
    · PDF：渲染 page_*.png 到 pdf_img/<key>；
    · DWG/DXF：按图框出图到 dwg_img/frames（同一套 _cad_render_frame_images）。
    返回 {ok, images, kind, key, page_count, log, error}；前端只渲染 images。

    ★ 2026-11-26（统一检查/解析图框口径）：raw 由 read_cad 带回时，先用
      `detect_frames_full` 跑与解析阶段完全相同的「块框 + 标题栏几何补框 +
      去容器/超大」，再把全量 frames 交给出图。检查阶段不再只出 3 个块框、
      到解析阶段才发现是 8 框。
    """
    log = []
    out = {"ok": False, "images": [], "kind": "", "key": key,
           "page_count": 0, "frame_count": 0, "assembly_count": 0,
           "log": log, "error": ""}
    try:
        ext = os.path.splitext(str(path or ""))[1].lower()
        if ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"):
            u = _api_img_url_for_path(path)
            if u:
                out.update(ok=True, kind="image", images=[u], page_count=1)
            else:
                out["error"] = "图片不在允许读取的目录内"
            return out
        if ext == ".pdf":
            out_dir = m.pdf_img_dir_for(key)
            files = m.render_pdf(path, out_dir) or []
            # ★ 2026-11-27（用户口径「数据都该建到向量库，别启动就重建」）：
            #   页图刚出盘就增量入向量库（后台线程、跳过已入库路径），
            #   以后打开知识库直接可检索，不需要再点「重建索引」。
            try:
                from backend import knowledge_base as _kb
                _kb.ingest_paths_async(files, source="history")
            except Exception:                                     # noqa: BLE001
                pass
            urls = [u for u in (_api_img_url_for_path(p) for p in files) if u]
            out.update(ok=bool(urls), kind="pdf_pages", images=urls,
                       page_count=len(files), error="" if urls else "PDF 未渲染出页面")
            return out
        if ext in (".dwg", ".dxf"):
            _frames = frames
            if _frames is None and raw is not None:
                try:
                    from backend.cad_frames import detect_frames_full
                    # ★ 2026-11-27 实测否决「体检跳过标题栏补框」：
                    #   BTT1174 的 19 框全部来自标题栏补框（块框 0），跳过即 0 框。
                    #   补框必须保留；preprocess 是它的唯一数据来源，不能省。
                    _full = detect_frames_full(raw, doc=doc)
                    _frames = list(_full.get("frames") or [])
                    log.append(
                        "[cad] 统一图框口径：块框 %d + 标题栏补框 %d → 全量 %d 框"
                        "（去容器 %d / 去超大 %d）"
                        % (int(_full.get("block_n") or 0),
                           int(_full.get("tb_n") or 0), len(_frames),
                           int(_full.get("dropped_container") or 0),
                           int(_full.get("dropped_oversized") or 0)))
                except Exception as _e_fr:                   # noqa: BLE001
                    log.append("[cad] 全量图框检测跳过（回退自动块检测）：%s: %s"
                               % (type(_e_fr).__name__, str(_e_fr)[:120]))
                    _frames = None
            # ★ 2026-11-27（用户口径）：放开固定 10 张截断，体检按全量图框出图。
            #   「五金图纸.dwg 32 图才对」——那 32 个分区图框每一框就是一张产品图，
            #   不再用 cad_frame_role 裁掉 part 框（实测会把 32 误砍到 14）。
            #   图框完整性由 detect_frames_full 保证（含 INSERT 缩小框按比例归一化）。
            _all_n = len(_frames or [])
            out["frame_count"] = _all_n
            out["assembly_count"] = _all_n
            log.append("[cad] 体检按全量图框出图：%d 框（不截断、不按角色裁剪）" % _all_n)
            recs = m._cad_render_frame_images(path, key, log, frames=(_frames or None),
                                              max_w=max_w, limit=limit,
                                              doc=doc, doc_path=doc_path,
                                              no_parallel=no_parallel,
                                              reuse_cached=reuse_cached) or []
            urls = []
            for rec in recs:
                u = _api_img_url_for_path((rec or {}).get("file"))
                if u:
                    urls.append(u)
            # 缓存快路径（frames=None 走 _auto 短路）时 _all_n=0，用实际出图数回填，
            # 否则前端 frame_count 显示 0、用户以为没识别到图框。
            if not out.get("frame_count") and recs:
                out["frame_count"] = len(recs)
                out["assembly_count"] = len(recs)
                log.append("[cad] 体检按全量图框出图：%d 框（缓存快路径，"
                           "图框数取已落盘出图数）" % len(recs))
            out.update(ok=bool(urls), kind="cad_frames", images=urls,
                       page_count=len(urls),
                       error="" if urls else "未识别到可出图的图框/视图")
            return out
        out["error"] = "该格式暂不支持生成图纸预览"
    except Exception as e:                                   # noqa: BLE001
        out["error"] = "%s: %s" % (type(e).__name__, str(e)[:200])
    return out


def _prepare_paper_sheet_images(path, key, doc=None, max_w=4096, limit=None):
    """大图快路出图：按图纸空间 6 张纸逐张裁，不再用 OCS/cadrender 一张总览。

    `_cad_render_paper_sheets` 内部优先走 cadrender 整页 + 边框裁切（A12 6 张 0.1s 级），
    失败才回退旧合成；这里只负责把 recs 转成前端 /api/img URL，后端不重复统计逻辑。
    """
    from frontend import biz_frame_render as _fr
    log = []
    out = {"ok": False, "images": [], "kind": "cad_frames", "key": key,
           "page_count": 0, "frame_count": 0, "assembly_count": 0,
           "log": log, "error": "", "deferred": False,
           "preview_mode": "paper_sheets", "elapsed_ms": 0, "cache_hit": False}
    t0 = time.perf_counter()
    try:
        recs = _fr._cad_render_paper_sheets(
            path, key, log, max_w=max_w, limit=limit, doc=doc) or []
        urls = []
        for rec in recs:
            u = _api_img_url_for_path((rec or {}).get("file"))
            if u:
                urls.append(u)
        out.update(ok=bool(urls), images=urls, page_count=len(urls),
                   frame_count=len(recs), assembly_count=len(recs),
                   error="" if urls else "图纸空间未生成可出图的整页图纸")
    except Exception as e:                                   # noqa: BLE001
        out["error"] = "%s: %s" % (type(e).__name__, str(e)[:200])
        log.append("[cad] 大图纸张出图失败：%s" % out["error"])
    out["elapsed_ms"] = int((time.perf_counter() - t0) * 1000)
    return out


def _check_shared_doc(path):
    """第①步专用：一次 read_cad 拿到 raw + doc，体检与图框检测共用。

    ★ 2026-11-26：检查阶段也要跑解析阶段的全量图框口径，必须拿到 raw
      （preprocess 的 texts/contours）；只拿 ezdxf doc 不够。read_cad 有
      「源文件指纹 + 入参」进程内缓存，解析阶段同 key 再来一次直接命中，
      不会重复转 DWG/读 DXF。
    """
    from backend.cad_frames import read_cad
    raw = read_cad(path, return_doc=True)
    doc = raw.pop("_doc", None)
    return raw, doc


# 检查阶段预览口径（2026-11-30 二次收敛）：
#   ① 图纸检查要把「矢量层 / 几何层 / 生成图纸」一次做完，解析阶段不再重读 CAD、
#   不再重渲同一批图框。检查阶段按全量图框出图落进 frames/，② 语义层直接复用。
#   ★ 2026-11-30 用户口径调整：上限 8192 → 4096。理由：VLM 侧实际 px_cap=4096
#     （backend/cad_frame_vlm.py:42，注释「4k 宽足够看清数量标注/标题栏取值」），
#     体检前端只显示「图纸 N 张」不展示大图（web/workbench.js renderPreflight），
#     8192 是双倍超配；代码实测 24MP 单帧约 500s，4096≈7.5MP。
#     若后续发现读图清晰度不足，把本值改回 8192 即可（缓存指纹含 max_w，自动重渲）。
#   `CAD_CHECK_PREVIEW_LIMIT` 仍作极端兜底，0/空/非法=不限。
_CHECK_PREVIEW_MAX_W = 4096


def _check_preview_limit():
    """体检预览张数上限：默认不限；仅作极端兜底（0/负数=不限）。"""
    try:
        _v = int(str(os.environ.get("CAD_CHECK_PREVIEW_LIMIT") or "0").strip() or 0)
    except Exception:                                   # noqa: BLE001 —— 非法值按不限
        return None
    return _v if _v > 0 else None


def drawing_check(body: dict = None):
    """POST /api/drawing/check：图纸检查 + 独立出图（不进入 AI 解析）。

    用户口径：先体检、先出图；AI 解析必须由用户再点一次「进入 AI 解析」。
    """
    body = body or {}
    path = str(body.get("path") or "").strip()
    _key_req = str(body.get("key") or "").strip()
    if not path and _key_req:
        path, _via, _tried = _preflight_target("", _key_req)
        if not path:
            raise HTTPException(400, "服务器上找不到该图的原始文件，请重新上传：%s" % _key_req)
    if not path:
        raise HTTPException(400, "缺少 path")
    mode = str(body.get("mode") or "").strip()
    if not mode:
        _ext0 = os.path.splitext(path)[1].lower()
        mode = ("cad" if _ext0 in (".dwg", ".dxf") else
                ("img" if _ext0 in (".png", ".jpg", ".jpeg", ".webp", ".bmp") else "vlm"))
    unit = str(body.get("unit") or "auto").strip() or "auto"
    ext = os.path.splitext(path)[1].lower()
    key = m.parse_key_of(path)
    # 同一张图正在解析时不允许再跑体检/出图：两边都会清缓存、写 frames，
    # 并发时解析线程可能读到体检刚替换的中间产物。
    try:
        from backend.task_manager import _FILE_LOCKS as _FL, _TASKS as _TS, _lock_key as _lk
        _tid0 = _FL.get(_lk(key))
        if _tid0 and _TS.get(_tid0, {}).get("running"):
            raise HTTPException(409, "该图纸正在解析，请等本轮结束后再做图纸体检")
    except HTTPException:
        raise
    except Exception:                                        # noqa: BLE001
        pass

    # ★ 2026-11-27「体检还是很卡」底层根治：翻转顺序 —— **先查缓存，未命中才解析**。
    #   旧版无条件先 `_check_shared_doc`（read_cad 全图 14s）+ 出图内 detect_frames_full
    #   （preprocess 全图 14s），即使体检报告与 19 张图框全部命中缓存也照烧 28s+。
    #   这里先不读 doc：preflight 内部查磁盘缓存，_prepare 走 _cad_render_frame_images
    #   的 `_auto` 全量短路（按 frame_boxes 对齐已落盘图）。两者都命中即 0 解析返回。
    #   ★ ezdxf 不支持多线程共享 doc；此处仍是串行，只是把「解析」从必经改成按需。
    # ★ 2026-11-30（用户口径「图纸检查要快，把后面风险往前放；矢量/几何/出图全在检查」）：
    #   ① 先跑纯矢量/几何 analyze（不调 AI）并缓存；
    #   ② 用这份结果按全量图框出高清图，落 frames/；
    #   ③ ②解析入口 take() 直接复用，不再重读 CAD、不重复检测图框、不重复出图。
    #   只有预解析失败（坏文件/转码失败）才回退 cadrender 总览兜底。
    fast_mode = str(os.environ.get("CAD_CHECK_PREVIEW_MODE") or "fast").strip().lower()
    allow_legacy = str(os.environ.get("CAD_CHECK_PREVIEW_ALLOW_LEGACY") or "0").strip() == "1"
    # ★ 2026-11-30（用户口径「矢量层、几何层、生成图纸全部放到图纸检查」）：
    #   检查阶段先跑一次纯矢量/几何 analyze（不调 AI），结果留在 backend.cad_precheck；
    #   ②解析入口 take() 直接复用，不再重读 CAD、不重复检测图框。
    #   失败不阻断体检：回退原链路，只是解析阶段仍会自己跑一遍。
    pre = None
    _render_doc = None
    prep = None
    if ext in (".dwg", ".dxf"):
        _size = os.path.getsize(path)
        # ★ 2026-12-01（A12 实测）：已落盘过「纸张整页图」的大图，直接用 frames 元数据
        #   和缓存图，不再为一次点击 read_cad 122MB + detect + preflight 全量。
        #   只有缓存不存在/不完整时才回到 prepare 快路（首次仍慢一次，之后秒开）。
        if _size > 8 * 1024 * 1024:
            try:
                from frontend import biz_frame_render as _fr0
                _meta0 = _fr0._frame_meta_load(key, "paper_frames") or {}
                _sh0 = _meta0.get("sheets") or []
                _f0 = _meta0.get("frames") or []
                _ok0 = (_len_sh0 := len(_sh0)) >= 2 and len(_f0) >= 2 and all(
                    os.path.isfile(str(x.get("file") or "")) for x in _f0)
                if _ok0:
                    _fp0 = _prepare_paper_sheet_images(
                        path, key, doc=None, max_w=_CHECK_PREVIEW_MAX_W,
                        limit=_check_preview_limit())
                    if len(_fp0.get("images") or []) >= 2:
                        prep = _fp0
                        prep.setdefault("precheck", {"frames": _len_sh0, "contours": 0,
                                                     "closed": 0, "mode": "fast_paper_cache"})
                        pre = {"fast_paper": True, "paper_sheet_count": _len_sh0}
                        print("[体检] 大图纸张图缓存命中：%s（%d 张，%.0fms）"
                              % (os.path.basename(path), _len_sh0,
                                 float(_fp0.get("elapsed_ms") or 0)))
            except Exception as _ce:                            # noqa: BLE001
                print("[体检] 纸张图缓存尝试跳过：%s: %s" % (type(_ce).__name__, _ce))
        if pre is None:
            try:
                from backend import cad_precheck as _pc
                pre = _pc.prepare(path, fast_large=(_size > 8 * 1024 * 1024))
                # ★ 2026-12-01（A12 实测）：precheck 刚解析过的 doc 直接交给体检/出图，
                #   不再让 _prepare/__field_frames 对 122MB DXF 重新 readfile。
                _render_doc = pre.get("_doc") if isinstance(pre, dict) else None
            except Exception as _pce:                                  # noqa: BLE001
                print(f"[提示] 图纸检查矢量/几何预解析跳过：{type(_pce).__name__}: {_pce}")
    rep = preflight(PreflightIn(path=path, mode=mode, unit=unit), doc=_render_doc)
    # 旧缓存报告（pf3）没有图种字段：这里用 cadrender 快速取文字补齐，
    # 不再为了一张图去重跑 122MB 全量体检。
    try:
        from backend.cad_drawing_family import enrich_preflight as _enrich_family
        _enrich_family(rep, path)
    except Exception as _ef:                                       # noqa: BLE001
        print("[体检] 图种补齐跳过：%s: %s" % (type(_ef).__name__, _ef))

    if ext in (".dwg", ".dxf") and pre and pre.get("fast_paper"):
        # 大图快路：体检阶段只做纸张清单，出图按 6 张纸逐张裁；绝不再回全量轮廓。
        if prep is None:
            prep = _prepare_paper_sheet_images(
                path, key, doc=_render_doc,
                max_w=_CHECK_PREVIEW_MAX_W, limit=_check_preview_limit())
        _pn = int(pre.get("paper_sheet_count") or 0) or len(prep.get("images") or [])
        prep.setdefault("precheck", {"frames": _pn, "contours": 0, "closed": 0,
                                     "mode": "fast_paper"})
        if not (prep.get("images") or []):
            prep = _prepare_drawing_images_fast(path, key, max_w=_CHECK_PREVIEW_MAX_W)
            prep.setdefault("precheck", {"frames": _pn, "contours": 0, "closed": 0,
                                         "mode": "fast_paper_fallback"})
    elif ext in (".dwg", ".dxf") and pre:
        # ★ 检查阶段一次性出全量高清图；不再先给一张 cadrender 总览、把逐框高清
        #   推到解析阶段重渲。渲染缓存按 frames/ 目录落盘，解析语义层直接命中。
        prep = _prepare_drawing_images(
            path, mode, key, doc=_render_doc,
            doc_path=(path if _render_doc is not None else None),
            raw=pre.get("raw"),
            frames=(pre.get("frames") or pre.get("view_frames") or None),
            max_w=_CHECK_PREVIEW_MAX_W, limit=_check_preview_limit(),
            no_parallel=True, reuse_cached=True)
        prep.setdefault("preview_mode", "full_frames")
        try:
            _l2 = pre.get("layer2") or {}
            prep.setdefault("precheck", {
                "frames": len(pre.get("frames") or pre.get("view_frames") or []),
                "contours": int(_l2.get("contour_count") or 0),
                "closed": int(_l2.get("closed_count") or 0),
            })
        except Exception:                                          # noqa: BLE001
            pass

    if ext in (".dwg", ".dxf") and pre and fast_mode != "legacy" and not (prep and prep.get("images")):
        # ① 只读已落盘清单，不做任何渲染；有 32 张高清帧也毫秒级返回。
        prep = _cached_frame_preview(key, path)
        # ② 没有高清帧 → cadrender 直读出一张总览。
        if not (prep.get("images") or []):
            prep = _prepare_drawing_images_fast(path, key, max_w=_CHECK_PREVIEW_MAX_W)
        # ③ 只有显式允许回退才跑旧逐框裁图；默认不为一张总览等 60s+。
        if not (prep.get("images") or []) and allow_legacy:
            prep = None
    if prep is None:
        # 非 CAD、或 legacy/回退路径：沿用原来的出图链路。
        prep = _prepare_drawing_images(
            path, mode, key, doc=_render_doc,
            doc_path=(path if _render_doc is not None else None),
            raw=None,
            max_w=_CHECK_PREVIEW_MAX_W, limit=_check_preview_limit(),
            no_parallel=True, reuse_cached=True)
        if not (prep.get("images") or []) and ext in (".dwg", ".dxf"):
            _doc = _doc_path = _raw = None
            try:
                _raw, _doc = _check_shared_doc(path)
                _doc_path = path
            except Exception as _e_doc:                              # noqa: BLE001
                print(f"[提示] 第①步共享 doc 读取跳过：{type(_e_doc).__name__}: {_e_doc}")
            rep = preflight(PreflightIn(path=path, mode=mode, unit=unit), doc=_doc)
            prep = _prepare_drawing_images(
                path, mode, key, doc=_doc, doc_path=_doc_path, raw=_raw,
                max_w=_CHECK_PREVIEW_MAX_W, limit=_check_preview_limit(),
                # ★ 体检出图强制串行矢量裁图。实测全量图自动开 MP 时子进程重载 +
                #   与运行中的服务抢 DXF 缓存锁 → 321s（触到 300s 预算）；
                #   单进程 vector_crop 全量 29 框仅 64.7s，缓存热时 ~1s。
                no_parallel=True, reuse_cached=True)
    rep["prepare"] = prep
    rep["images"] = prep.get("images") or []
    rep["image_kind"] = prep.get("kind") or ""
    rep["page_count"] = prep.get("page_count") or 0
    rep["frame_count"] = prep.get("frame_count") or 0
    rep["assembly_count"] = prep.get("assembly_count") or 0
    rep["preview_mode"] = prep.get("preview_mode") or ""
    rep["preview_deferred"] = bool(prep.get("deferred"))
    rep["precheck"] = prep.get("precheck") or {}
    # 家具多视图：只挂已落盘的结构 JSON，不在体检主链路里跑 20s 的 DXF 提取。
    try:
        _fam = (rep.get("details") or {}).get("drawing_family") or {}
        if _fam.get("family") in ("furniture_multiview", "furniture_assembly"):
            _stem = os.path.splitext(os.path.basename(path))[0]
            _sj = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "解析结果", _stem + "解析结果", "structure.json")
            if os.path.isfile(_sj):
                import json as _json
                with open(_sj, "r", encoding="utf-8") as _f:
                    rep["structure"] = _json.load(_f)
    except Exception as _se:                                      # noqa: BLE001
        print("[体检] 结构 JSON 挂载跳过：%s: %s" % (type(_se).__name__, _se))
    return rep


def drawing_structure(key: str = ""):
    """GET /api/drawing/structure：读取已落盘的结构骨架 JSON（只读）。

    结构由 cad_jewelry_cabinet 在检查阶段生成并缓存；这里不重跑 DXF，
    只按 key 找到 解析结果/<stem>解析结果/structure.json 返回给前端渲染。
    """
    key = str(key or "").strip()
    if not key:
        raise HTTPException(400, "缺少 key")
    safe = os.path.basename(key)
    stem = os.path.splitext(safe)[0]
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "解析结果", stem + "解析结果", "structure.json")
    if not os.path.isfile(path):
        return {"ok": False, "key": stem, "msg": "该图纸没有结构骨架"}
    try:
        with open(path, "r", encoding="utf-8") as f:
            st = json.load(f)
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, "结构骨架读取失败：%s" % e)
    return {"ok": True, "key": stem, "structure": st}


def structure_to_bom(body: dict = None):
    """POST /api/drawing/structure-to-bom：按「单柜」把结构骨架建成一份 BOM 记录。

    根节点是产品（不是 JC-01 部件行），JC-02..JC-11 作为根下直接部件。
    不跑 VLM、不重读 CAD；只把 structure.json 转成 db_save_parse 的 parts。
    """
    body = body or {}
    key = str(body.get("key") or "").strip()
    if not key:
        raise HTTPException(400, "缺少 key")
    payload = drawing_structure(key)
    st = (payload or {}).get("structure") or {}
    comps = st.get("components") or []
    if not comps:
        raise HTTPException(400, "没有可建 BOM 的结构节点")
    # 单柜口径：JC-01 是产品根，不重复建部件行。
    parts = []
    for c in comps:
        cid = str(c.get("id") or "").strip()
        if not cid or cid == "JC-01":
            continue
        qty = c.get("qty")
        try:
            qty = float(qty) if qty not in (None, "") else 1.0
        except Exception:                                        # noqa: BLE001
            qty = 1.0
        parts.append({
            "part_no": cid,
            "name": str(c.get("name") or cid),
            "spec": str(c.get("spec") or ""),
            "material": str(c.get("material") or ""),
            "qty": qty,
            "usage": qty,
            "usage_unit": "个",
            "parent": "",
            "source": "",
            "origin": "A12结构骨架",
            "category": "部件",
            "make_type": "外购" if str(c.get("category") or "") == "lighting" else "自制",
            "procs": [],
            "_material_code_only": True,
        })
    if not parts:
        raise HTTPException(400, "结构节点为空（只剩 JC-01）")
    replace = bool(body.get("replace"))
    try:
        existed = bool(m.db_load_parse(key))
    except Exception:                                            # noqa: BLE001
        existed = False
    if existed and not replace:
        raise HTTPException(409, "记录 %s 已存在；确认覆盖请传 replace=true" % key)
    stem = os.path.splitext(os.path.basename(key))[0]
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    pdf_path = os.path.join(root, "解析结果", "uploads", stem + ".dwg")
    if not os.path.isfile(pdf_path):
        pdf_path = ""
    img_dir = os.path.join(root, "解析结果", stem + "解析结果", "dwg_img")
    if not os.path.isdir(img_dir):
        img_dir = ""
    product_name = str(body.get("product_name") or (stem + " 珠宝展示柜（单柜）"))
    _ov = st.get("overall") or {}
    _spec = "%s*%s*%s" % (_ov.get("w"), _ov.get("h"), _ov.get("d"))
    saved = m.db_save_parse(
        key=key,
        pdf_path=pdf_path,
        product_name=product_name[:64],
        product_no=stem,
        img_dir=img_dir,
        page_count=6,
        parts=parts,
        assemblies=[],
        source="cad",
        register_drawing=True,
        requirements={
            "drawing_family": "furniture_multiview",
            "bom_root": "single_cabinet",
            "structure_key": stem,
            "product_meta": {
                "part_no": stem,
                "drawing_no": stem,
                "spec": _spec,
                "spec_source": "A12结构骨架 overall",
                "net_l": _ov.get("w"),
                "net_w": _ov.get("h"),
                "net_h": _ov.get("d"),
                "net_src": "overall",
            },
        },
        product_meta={
            "part_no": stem,
            "drawing_no": stem,
            "spec": _spec,
            "spec_source": "A12结构骨架 overall",
            "net_l": _ov.get("w"),
            "net_w": _ov.get("h"),
            "net_h": _ov.get("d"),
            "net_src": "overall",
        },
        derive=True,
        fill_codes=False,
    )
    if not saved:
        raise HTTPException(500, "BOM 落库失败（检查数据库连接或记录质量闸门）")
    rec = m.db_load_parse(key) or {}
    return {
        "ok": True, "key": key, "product_name": product_name,
        "root_mode": "single_cabinet",
        "parts": len(rec.get("parts") or parts),
        "created": not existed,
    }


def image_geometry(key: str = ""):
    """GET /api/image/geometry：读图片解析结果里的 AI 轮廓/尺寸摘要。

    轮廓是解析阶段生成的静态产物（ai_geometry.json + ai_outline.png），这里只负责
    做路径白名单校验并转成前端可用的 /api/img URL；没有产物时如实返回 ok=False。
    """
    key = str(key or "").strip()
    if not key:
        raise HTTPException(400, "缺少图片名（key）")
    try:
        from backend import biz_image_geometry as _ig
    except Exception as _e:                                      # noqa: BLE001
        raise HTTPException(500, "图片几何模块不可用：%s" % _e)
    try:
        _dir = m.cad_img_dir_for(key)
    except Exception:                                           # noqa: BLE001
        _dir = ""
    geo = _ig.load_geometry(_dir) if _dir else None
    if not geo:
        return {"ok": False, "key": key, "reason": "该图片尚未生成 AI 轮廓（重新解析图片后生成）"}
    # ★ 2026-11-27（用户实报「3D 跟图片不像，轮廓都没」）：旧版 ai_geometry.json 没有
    #   `contour_valid` 字段，其 contour_norm 来自 `_foreground_mask` 的兜底全屏掩码
    #   —— 实景照片会得到「画布矩形」，看着像有效轮廓。这里一律降级为不可信，
    #   前端不再叠这条假轮廓；重新解析图片后才会生成经过验证的真实轮廓。
    if "contour_valid" not in geo:
        geo["contour_valid"] = False
        geo["contour_reason"] = ("旧版轮廓产物（未经可信性校验，可能是画布矩形）；"
                                 "重新解析该图片可生成真实轮廓。")
        geo["contour_norm"] = []
        geo["outline_path"] = ""
        geo["silhouette_path"] = ""
    for _k, _url_key in (("outline_path", "outline_url"),
                         ("silhouette_path", "silhouette_url"),
                         ("source_image", "source_url")):
        _p = str(geo.get(_k) or "").strip()
        _u = _api_img_url_for_path(_p) if _p else ""
        if _u:
            geo[_url_key] = _u
    geo["key"] = key
    return geo


def manual_confirm_gaps(key: str = "", name: str = "", code: str = "", path: str = ""):
    """GET /api/manual-confirm/gaps：**第一步快检**——明确 / 不明分开说。

    只挑三类：**尺寸取不到 / 名称不知道 / 材质不确定**（后端 gap_fields 优先）。
    只读本地 JSON + 已有解析记录，不碰 ERP / 单价 / 物料库 —— 重度校验在③BOM 校验。
    `name`/`code` 是体检已经读到的图纸身份，直接算「明确」，不重跑 VLM。
    """
    from backend import biz_manual_confirm as _mc
    k = str(key or "").strip()
    if not k:
        raise HTTPException(400, "缺少图纸 key（key）")
    parts = []
    _rec_name = ""
    _ident_code = ""
    try:
        from common import master_crud as _mc0
        from sqlalchemy import text as _txt
        with _mc0.engine().connect() as _c:
            # ★ 2026-11-30（用户实报「快检结论 / 人工确认跟后面的解析不匹配」）：
            #   快检不能只看体检 hint。体检标题栏没读到图名/图号时 hint 为空，但库里
            #   已有产品名 / 图号（B 口径为来源文件名）。这里把当前记录身份一并带下去，
            #   快检的「明确/不明」与②解析结果、弹窗预填值同源。
            _rec_name = str(_c.execute(_txt(
                "SELECT product_name FROM cad_parse_result WHERE pdf_name=:k"),
                {"k": k}).scalar() or "").strip()
            # ★ 2026-11-29：cad_parse_parts **没有 confirm_state 列**（那只是
            #   apply_to_parts 在内存 parts 上打的标记）。带上它会 SQL 42S22，
            #   整个快检静默降级成「无记录」→ 部件级明确/不明全丢。
            rows = _c.execute(_txt(
                "SELECT part_no, name, spec, material, qty, drawing_no, extra_json "
                "FROM cad_parse_parts WHERE pdf_name=:k"), {"k": k}).mappings().all()
            # 材料行（MAT-M1=「10五金底脚」的分析材料派生行）/ 工序行不是部件，
            # 第一步快检不报；gap_fields 从 extra_json 提到顶层。见模块内注释。
            parts = _mc.parts_from_db_rows([dict(r) for r in rows])
            _ident_code = next((str(p.get("_provenance_drawing_no") or "").strip()
                                for p in parts
                                if str(p.get("_provenance_drawing_no") or "").strip()), "")
            if not _ident_code:
                _ident_code = next((str(p.get("drawing_no") or "").strip()
                                    for p in parts if str(p.get("drawing_no") or "").strip()), "")
    except Exception as e:                                  # noqa: BLE001
        # 体检阶段没有记录是正常的：不报错，只返回空缺口 + 全局字段
        print("[人工确认] 读取图纸部件失败（按无记录处理）：%s: %s" % (type(e).__name__, e))
    # ★ 2026-12-01：体检候选始终并入，不再只在“无 BOM 行”时兜底。
    #   历史图纸已有解析行时，体检新读到的缺口仍要在①就能填；同名行以 BOM 行为准，
    #   避免同一个部件出现两行输入框。
    try:
        _pf_parts = _mc.parts_from_preflight(k, path)
        if _pf_parts:
            _names = {str(p.get("name") or "").strip() for p in parts}
            _add = [p for p in _pf_parts
                    if str(p.get("name") or "").strip() not in _names]
            if _add:
                parts = list(parts) + _add
                print("[人工确认] 并入体检候选 %d 项：%s" % (len(_add), k))
    except Exception as _e_pf:                             # noqa: BLE001
        print("[人工确认] 体检候选读取跳过（%s: %s）"
              % (type(_e_pf).__name__, str(_e_pf)[:120]))

    # ★ 2026-11-30：cadrender 替换「图名/图号读取」这一步 —— 0.08s 打开 DWG +
    #   0.003s 读 1780 条文字，不再等出图完成后才从 read_cad 拿。
    #   优先级：库里已有解析身份 > cadrender 快扫 > 体检 hint；拿不到就照旧，不阻断。
    fast_info = None
    if (not _rec_name or not _ident_code) and path:
        try:
            from backend import biz_cadrender_fast as _fast
            _fs = _fast.fast_scan(path)
            if _fs.get("ok"):
                _rec_name = _rec_name or _fs.get("name") or ""
                _ident_code = _ident_code or _fs.get("code") or ""
                fast_info = {k: _fs.get(k) for k in
                             ("ok", "parse_ms", "text_count", "layer_count", "fields")}
        except Exception as e:                              # noqa: BLE001
            print("[cadrender] 快扫跳过：%s: %s" % (type(e).__name__, e))
    out = _mc.collect_gaps(k, parts, {"name": _rec_name or name,
                                      "code": _ident_code or code})
    if fast_info:
        out["fast_scan"] = fast_info
    return out


def manual_confirm_get(key: str = ""):
    """GET /api/manual-confirm：回显当前人工确认值（按图纸 + 全局）。"""
    from backend import biz_manual_confirm as _mc
    k = str(key or "").strip()
    if not k:
        raise HTTPException(400, "缺少图纸 key（key）")
    return _mc.get_overrides(k)


def manual_confirm_save(key: str = "", body: dict = None):
    """POST /api/manual-confirm：保存人工确认值。白名单字段 + 原子落盘。"""
    from backend import biz_manual_confirm as _mc
    k = str(key or "").strip()
    if not k:
        raise HTTPException(400, "缺少图纸 key（key）")
    try:
        return _mc.save_overrides(k, body or {})
    except ValueError as e:
        raise HTTPException(400, str(e))
    except RuntimeError as e:
        raise HTTPException(500, str(e))


def drawing_standard_doc():
    """GET /api/drawing/standard/doc：下载第①步体检所依据的规范规则书。"""
    name = "CAD图纸规范体检规则_20261125_V1.0.docx"
    path = os.path.join(HERE, name)
    if not os.path.isfile(path):
        raise HTTPException(404, "规范规则书尚未生成，请先运行规则抽取")
    return FileResponse(
        path,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=name,
    )


def drawing_standard_pdf():
    """GET /api/drawing/standard/pdf：在线预览第①步体检依据的规范规则书。

    页面只拿 PDF 预览，不下载 Word；PDF 由标准 Word 按需转换并缓存，
    源 Word 更新后会自动重建。
    """
    from backend import standard_doc as _std
    try:
        path = _std.ensure_pdf(HERE)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    except Exception as e:                                     # noqa: BLE001
        raise HTTPException(500, f"规范 PDF 转换失败：{type(e).__name__}: {e}")
    return FileResponse(
        str(path),
        media_type="application/pdf",
        filename=_std.PDF_NAME,
        content_disposition_type="inline",
    )


def _record_gaps(key, parts):
    """（2026-10-15 七区薄化·步21）正文已下沉 business_logic.biz_gap_detect.record_gaps。

    先注入本文件的引擎实例 + `_proc_price_map` 转发壳（后者会同步 `biz_cost_quote.m`，
    避免惰性兜底 `from backend import engine_bom` 生成第二份引擎副本）。
    """
    _zgaps.m = m
    _zgaps.proc_price_map = _proc_price_map
    return _zgaps.record_gaps(key, parts)


def _no_record_msg(key):
    """「没有解析记录」这条 404 的文案（两处共用，2026-11-02 去重）。

    ★ 2026-10-20：文案要带上「为什么没有」——多为「解析出 0 个部件」，
      只说「没有解析记录」用户无从下手。
    ★ 2026-11-02 补第三种因（M25x25-框架图(250)（加密）实报）：模型开着思考，
      思考过程把输出额度吃光 → 正文空 → 整份图纸 0 部件。进度窗里会有红字
      「模型开启了思考模式但未返回正文」，但用户点进来只看到这条 404，
      旧文案会把人误导成「模型不支持图片」。
    """
    return (f"没有「{key}」的解析记录。该图纸解析出 0 个部件，常见三种原因："
            f"①明细表不是图块属性承载 ②所用模型不支持图片 "
            f"③模型思考模式把输出额度吃光（进度窗里有红字）——"
            f"请先在首页重新解析；若是 ③，在模型配置里关闭思考模式或调大该模型的输出上限")




# ---------------------------------------------------------------- /api/record 响应缓存
# ★ 2026-11-05 性能：BOM 确认页每次打开都同步重算整棵树（normalize + sort_index + build_tree
#   + gaps）≈3.2s；单进程无超时 → 一次慢请求会拖垮看门狗重启。同一张图没改就反复重算无意义。
#   按「文件名 + 解析记录内容签名」缓存 payload；用户保存后记录内容变化 → 签名变 → 自动失效。
#   2026-11-07：换成 Redis 缓存，支持多实例部署（Redis 连不上自动降级内存）。
_RECORD_CACHE_TTL = 300.0    # 秒


def _record_sig(rec):
    """按解析记录内容算稳定签名（JSON 拍平，忽略键序/类型差异）。"""
    try:
        blob = json.dumps(rec, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:        # noqa: BLE001
        blob = repr(rec)
    return hashlib.md5(blob.encode("utf-8")).hexdigest()


def record(key: str):
    rec = _load_parse_record(key)
    # ★ 2026-11-05 性能：同一张图没改就反复重算整棵树 ≈3.2s；按「文件名+记录内容签名」缓存，
    #   保存后记录内容变 → 签名变 → 自动失效（Redis 缓存，支持多实例）。
    _sig = _record_sig(rec)
    _now = time.time()
    _hit = cache_get(key)
    if _hit is not None and _hit[0] == _sig and (_now - _hit[1]) < _RECORD_CACHE_TTL:
        return _hit[2]
    # 标识唯一化（幂等）：部件重名 / 材料行件号重复 → 树塌 + 保存 400，读的时候就修掉
    parts, asms, norm_changes = _normalize_record(key, rec)

    # ★ 2026-11-02（用户口径「需要显示中文」）：材质列给界面附一个显示名（物料库中文名）。
    #   material 本身仍是计价键（拆单物料就是 ERP 品号，同名行只有品号能区分），
    #   品号另有「ERP编码」列 —— 这里只是让界面别再打一排数字了。
    # ★ 2026-11-08：必须紧跟 _normalize_record，后续 _fix_usage / sort_name / 建树
    #   都从 parts 派生，晚了就会出现「树上有显示名、列表没有」两套口径。
    # ★ 2026-11-25（用户口径「连续重复操作可删，共用代码与输出结果」）：旧实现是
    #   attach_mat_display(parts) → attach_mat_erp_code(parts) → attach_mat_erp_code(asms)
    #   → fix_material_row_name(parts) 四遍，同一批行对物料库查 3~4 次。现在合并成一次
    #   enrich_material_rows：一次循环、每行一次查库，显示名/名称纠正/编码一次落位
    #   （唯一实现见 backend.bom_master_data，三个旧函数已退化为薄包装）。
    try:
        m.enrich_material_rows(parts, pdf_name=key)
        m.enrich_material_rows(asms, pdf_name=key, fields=("erp",))
    except Exception as _mce:                                    # noqa: BLE001
        print("[record] 材料字段富化失败：%r" % (_mce,))

    # ★ 2026-11-06 用户口径：
    #   ① 部件行（非材料）：用量=数量、单位=个
    #   ② 材料行：数量=用量（材料按重量/长度计价，没有「件数」概念）
    def _fix_usage(_arr):
        for _p in _arr:
            _is_mat = str(_p.get("category") or "") == "材料"
            _u = _p.get("usage")
            _uu = str(_p.get("usage_unit") or "").strip()
            if _is_mat:
                # 材料行：数量=用量（用户口径「用量 0.002kg，数量也应该是 0.002」）
                if _u not in (None, "", 0, 0.0):
                    _p["qty"] = _u
            else:
                # 非材料行（部件）：用量=数量、单位=个
                if _u in (None, "", 0, 0.0):
                    _p["usage"] = _p.get("qty") or 1.0
                if _uu in ("", "—", "-"):
                    _p["usage_unit"] = "个"
    _fix_usage(parts)
    _fix_usage(asms)

    # ★ 2026-11-05：sort_code → sort_name 映射 + sort_options（与 bom_read 同口径）
    #   前端类型列显示 sort_name，下拉选 goods_sort 全部分类
    try:
        from business_logic.biz_erp_autocode import sort_index
        _idx = sort_index()
        _c2n = {str(x.get("fsortcode") or "").strip(): str(x.get("fsortname") or "").strip()
                for x in _idx.get("rows", []) if x.get("fsortcode")}
        _sort_options = _sort_options_from_index(_idx)
        for _p in parts:
            _sc = str(_p.get("sort_code") or "").strip()
            _p["sort_name"] = _c2n.get(_sc, "") if _sc else ""
        for _p in asms:
            _sc = str(_p.get("sort_code") or "").strip()
            _p["sort_name"] = _c2n.get(_sc, "") if _sc else ""
    except Exception:                                          # noqa: BLE001
        _sort_options = []
        for _p in parts:
            _p["sort_name"] = ""
        for _p in asms:
            _p["sort_name"] = ""

    # 树（项目根=文件名，其下按总装图号分产品；前端 buildBomTree 自行分组，此树仅作兜底/参考）
    try:
        tree = m.build_tree(parts, asms, project_name=key,
                            product_name=_rec_product_name(rec))
        # ★ 结构骨架建 BOM 时，产品外廓/件号由 requirements.product_meta 带入；
        #   build_tree 只认 parts，产品层不凭第一个子件规格冒充整柜，这里补回权威值。
        try:
            _pm = (rec.get("requirements") or {}).get("product_meta") or {}
            if _pm and (tree.get("children") or []):
                _prod = tree["children"][0]
                for _k in ("part_no", "drawing_no", "spec", "spec_source",
                           "net_l", "net_w", "net_h", "net_src"):
                    if _pm.get(_k) not in (None, ""):
                        _prod[_k] = _pm[_k]
        except Exception:                                        # noqa: BLE001
            pass
        # ★ 2026-11-05：产品节点补 erp_material_code（界面产品行「ERP编码」列）
        _attach_product_erp(tree, key, parts)
        # ★ 2026-11-06：树节点的 usage/usage_unit 也要修（前端 buildBomTreeFromBackend 直接读
        #   树节点的 usage，不读 curParts）：
        #   ① 材料行：qty=usage
        #   ② 非材料行（部件）：usage=qty、usage_unit=个
        def _fix_tree_node(nd):
            if not isinstance(nd, dict):
                return
            _cat = str(nd.get("category") or "")
            _is_mat = _cat == "材料"
            _u = nd.get("usage")
            _q = nd.get("qty")
            _uu = str(nd.get("usage_unit") or "").strip()
            if _is_mat:
                # 材料行：数量=用量
                if _u not in (None, "", 0, 0.0):
                    nd["qty"] = _u
            else:
                # 非材料行：用量=数量、单位=个
                if _u in (None, "", 0, 0.0):
                    nd["usage"] = _q or 1.0
                if _uu in ("", "—", "-"):
                    nd["usage_unit"] = "个"
            for ch in (nd.get("children") or []):
                _fix_tree_node(ch)
        _fix_tree_node(tree)
    except Exception as e:                                   # noqa: BLE001
        tree = {"name": key, "type": "project", "children": [],
                "error": str(e)}
    # 图纸大图（result_root 挂载在 /files）——纯计算段下沉 _record_images（本文件内部结构优化）
    imgs, _img_no, _img_name = _record_images(key)
    # 数据缺口 / 订单号 / 工序价目表 ——纯计算段下沉 _record_gaps（本文件内部结构优化）
    gap_m, gap_p, gap_rows, n_gaps, order_no, proc_prices = _record_gaps(key, parts)
    # 汇总数：界面卡片头要显示「材料 N · 缺口 N」，不必前端再扫一遍
    # ★ 2026-10-30 口径修正（用户实报 WPDZ「材料 0」）：材料行大多在建树时动态派生
    #   （分析材料·基材/封边条，category=材料），不在落库 parts 里 → 旧口径恒 0。
    #   现改为树内统计（make_leaf 已透传 category），与用户在树形表里看到的材料行数一致；
    #   树构建失败/老数据无派生时回落旧口径。
    n_mat = sum(1 for p in parts if str(p.get("category") or "") == "材料")
    def _count_mat_nodes(nd):
        _n = 1 if str(nd.get("category") or "") == "材料" else 0
        for _c in (nd.get("children") or []):
            _n += _count_mat_nodes(_c)
        return _n
    try:
        if isinstance(tree, dict) and tree.get("children") is not None:
            n_mat = max(n_mat, _count_mat_nodes(tree))
    except Exception:                                        # noqa: BLE001
        pass
    n_self = sum(1 for p in parts if str(p.get("make_type") or "") == "自制")
    n_root = sum(1 for p in parts if not str(p.get("parent") or "").strip())
    # ★ 2026-11-25（用户口径「BOM模板存编号、页面显示名称、接口返回」）：
    #   BOM 页模板下拉只认编号，名称由接口统一补，前端不查表。
    try:
        from business_logic import biz_bom_template as _bt
        _tpl_opts = [{"code": str(r.get("fbomtempcode") or ""),
                      "name": str(r.get("fbomtempname") or r.get("fbomtempcode") or "")}
                     for r in (_bt.list_bom_template(limit=10000).get("rows") or [])]
    except Exception as _tpl_e:                              # noqa: BLE001
        _api_log.warning("[record] BOM模板选项读取失败：%r", _tpl_e)
        _tpl_opts = []
    _resp = {"key": key, "product_name": rec.get("product_name", ""),
            "order_no": order_no,
            "page_count": rec.get("page_count"),
            "source": rec.get("source", ""),
            # ★ 2026-11-05：goods_sort 全量（前端类型列下拉用）—— 与 bom_read 同口径
            "sort_options": _sort_options,
            "bom_template_options": _tpl_opts,
            "parts": parts, "assemblies": asms, "tree": tree,
            "proc_prices": proc_prices,
            "images": imgs,
            "images_info": [{"url": u, "no": _img_no.get(u, ""),
                             "name": _img_name.get(u, "")} for u in imgs],
            "gap_materials": gap_m, "gap_processes": gap_p,
            "gaps": gap_rows,
            "stats": {"parts": len(parts), "assemblies": len(asms),
                      "materials": n_mat, "self_made": n_self,
                      "orphan": n_root, "gaps": n_gaps},
            "norm": {"changed": len(norm_changes),
                     "items": norm_changes[:20],
                     # ★ 2026-10-29 用户口径：BOM 树形表里的**图号可以重复** —— 不再靠改写
                     #   图号（旧 -D2/-D3）消歧，重复行改用内部行键 node_key；这里只报
                     #   「真的动了标识」的两类：材料行补号、空图号补行号。
                     "msg": ("已补全 %d 处缺失标识（材料行按宿主件号编号 / 空图号补行号），"
                             "图号保持图纸原样可重复，重复行由内部行键区分"
                            % len(norm_changes))
                            if norm_changes else ""}}
    cache_set(key, _sig, time.time(), _resp, ttl=int(_RECORD_CACHE_TTL))
    return _resp


def _save_needs_derive(old_parts, new_parts):
    """保存时是否需要重跑「分析材料」派生。

    2026-11-27 用户实报「28 行 BOM 点一次性保存很慢」：保存链路每次都
    build_tree(derive=True)，实测 28 行也要重算 14 条派生材料（约 3s）。
    但用户绝大多数保存只改 ERP 编码 / 分类 / 工序，几何与材质没动；
    db_save_parse 落库的 parts 里已经有派生态材料行，重跑是重复计算。

    这里只做一次内存比较：新增/删除行，或几何/材质/用量等派生输入变了
    才重跑；编码/分类/工序/备注等纯展示字段变化直接复用已有材料行。
    失败时保守返回 True（性能优化绝不能改变 BOM 结果）。
    """
    try:
        old_list = [p for p in (old_parts or []) if isinstance(p, dict)]
        new_list = [p for p in (new_parts or []) if isinstance(p, dict)]
        if not old_list and not new_list:
            return False
        if len(old_list) != len(new_list):
            return True
        # 只有这些字段会进入材料派生（厚度走 net_h / thickness）。
        derive_fields = {
            "name", "material", "spec", "qty", "unit",
            "net_l", "net_w", "net_h", "thickness",
            "part_no", "category", "make_type", "parent",
        }

        def _k(p):
            return str(p.get("node_key") or p.get("part_no") or "").strip()

        old_by_key = {}
        for p in old_list:
            k = _k(p)
            if k:
                old_by_key[k] = p
        matched = 0
        for n in new_list:
            o = old_by_key.get(_k(n))
            if o is None:
                return True
            matched += 1
            for f in derive_fields:
                if (n.get(f) if f in n else None) != (o.get(f) if f in o else None):
                    return True
        return matched != len(old_list)
    except Exception:                                        # noqa: BLE001
        return True


def _merge_part_rows(cleaned, old_parts, by=""):
    """部件行合并（record_save() 纯计算段，2026-10-15 本文件内部结构优化）。

    返回 (new_parts, added, changed, deleted, warns)。

    ★ 2026-10-23（AI 反馈闭环）：AI 推断行（_src='ai'）被人工改过 → 自动标
      confirm_state='edited'（人工修正）。这样「谁改的、改了什么」有留痕，
      改过的行还能沉淀进确认样本库，供后续同类图纸的 AI 沿用口径。
      图纸原生行（_src=attrib/text_bom…）不标 —— 它们本来就不需要人工确认。
    """
    # ---- 序号(以 part_no 为行身份)容错处理 ----
    # 历史 VLM 解析数据常出现「部件号重复」(如 M6 / Q235 被当成 part_no 重复出现) 或个别
    # 空白。若直接 400 拒绝，会导致「点保存即失败、删除无法落库」。改为：
    #   ① 空白 / 重复不再拒绝，用「按 part_no 分桶 + 顺序消费」的贪心匹配，保证每一行
    #      都能唯一对应到一个旧部件（或不重不漏地新增/删除），绝不发生静默丢行；
    #   ② 在返回里附 warns，让前端提示用户「这些部件号有重复/空白，建议校正」。
    # ★ 2026-10-29（用户口径「BOM 树形表里的图号是可以重复的」）：图号不再被改写消歧，
    #   同一图号多行是常态（共用件/借图跨产品）。所以**优先按内部行键 node_key 对行**
    #   —— 它是前端建树/回写的行身份，能精确对上「界面上这一行」；node_key 命中后
    #   把该旧行从图号桶里摘掉，避免同一条被二次消费导致删除计数失真。
    #   老数据没有 node_key → 完全走原来的图号桶路径，行为逐字不变。
    old_by_no, old_by_key = {}, {}
    for p in old_parts:
        old_by_no.setdefault(str(p.get("part_no", "") or "").strip(), []).append(p)
        _k = str(p.get("node_key", "") or "").strip()
        if _k:
            old_by_key.setdefault(_k, []).append(p)

    def _take_row(_rows, _row):
        """从列表里按**对象身份**摘掉一条（dict == 比较会误摘同内容的另一条）。"""
        for _i, _o in enumerate(_rows or []):
            if _o is _row:
                del _rows[_i]
                return

    new_parts, added, changed, seen_dup = [], 0, 0, {}
    warns = []
    for row in cleaned:
        no = str(row.get("part_no", "") or "").strip()
        _rk = str(row.get("node_key", "") or "").strip()
        kb = old_by_key.get(_rk) if _rk else None
        old = kb.pop(0) if kb else None
        if old is not None:
            _take_row(old_by_no.get(str(old.get("part_no", "") or "").strip()), old)
        else:
            bucket = old_by_no.get(no)
            old = bucket.pop(0) if bucket else None      # 顺序消费，避免重复号相互覆盖/丢行
        if old is None:
            seen_dup[no] = seen_dup.get(no, 0) + 1
            if not no:
                warns.append("存在「部件号」为空的行，已按空号归并保存（建议补全部件号）")
            elif seen_dup[no] > 1:
                warns.append(f"部件号重复：「{no}」出现 {seen_dup[no]} 次，已分别保存（建议校正）")
        part = dict(old) if old is not None else {}
        dirty = False
        _edited = _edited_set(row)
        _declared = _declares_edits(row)
        for field in _PART_FIELDS:
            if field not in row:
                continue
            # ★ 展示推断字段：旧行 + 声明了「没改这一格」→ 保留库值（见 _INFERRED_ONLY_ON_EDIT）
            if (old is not None and field in _INFERRED_ONLY_ON_EDIT
                    and _declared and field not in _edited):
                continue
            value = row.get(field)
            if field in _PART_NUM:
                value = _to_num(value, field)
                if value is None:                       # 空值回落：不改时用原值，新增用默认
                    # ★ 净尺寸无默认（清空 = 写 NULL），且默认参数位是无条件求值，
                    #   直接 _PART_NUM_DEFAULT[field] 会 KeyError → 整份保存 500。
                    if field in _PART_NUM_NO_DEFAULT:
                        value = old.get(field) if old is not None else None
                    else:
                        value = (old.get(field, _PART_NUM_DEFAULT[field])
                                 if old is not None else _PART_NUM_DEFAULT[field])
            elif isinstance(value, str):
                value = value.strip()
            # ★ 2026-11-28：空值口径统一（None / "" / 0.0 视为同一个「没填」）——
            #   旧写法把 note=null 与 note="" 、net_l=null 与 0.0 判成两行不同，
            #   一份没动的图纸保存一次就报「修改 27 行」，还让每行都被标人工修正。
            #   这里只影响 dirty 计数，落库值仍按上面算出来的写。
            _ov = part.get(field)
            if old is None:
                dirty = True
            elif not (value == _ov
                      or (value in (None, "") and _ov in (None, ""))
                      or (isinstance(value, (int, float)) and isinstance(_ov, (int, float))
                          and abs(float(value) - float(_ov)) < 1e-9)):
                dirty = True
            part[field] = value
        # ★ 2026-11-28：人工改过的分类要在落库时「说得清」—— 落库前 _carry_prev_row_cols
        #   默认沿用库里的旧分类，只有打了 _sort_force 才让本次值改写。声明里出现了
        #   sort_code 就是用户真的改过分类。
        if _declared and "sort_code" in _edited:
            part["_sort_force"] = True
        # ★ 2026-11-07 净尺寸溯源：人工改过净尺寸 → net_src 置 manual。
        #   net_src 不在 _PART_FIELDS（不让界面直接写），所以这里在保存时按
        #   「净尺寸三值与旧行不同」自动改标记 —— 界面上改过的值要能被认出来，
        #   否则复核页一直显示「来自 ERP 主档」，人以为改不动。
        _nd_changed = False
        for _k in _PART_NUM_NO_DEFAULT:
            _ov = old.get(_k) if old is not None else None
            _nv = part.get(_k)
            try:
                _of = float(_ov) if _ov is not None else None
                _nf = float(_nv) if _nv is not None else None
            except (TypeError, ValueError):
                _of, _nf = _ov, _nv
            if _of != _nf:
                _nd_changed = True
                break
        if _nd_changed:
            part["net_src"] = "manual"
        # 工序：界面现在「一道工序一行」，次数可编辑 → 以 procs=[{name,times}] 为主结构，
        # processes 只是工序名列表（兼容旧逻辑与 infer 兜底），两者同步写回。
        # ★ 2026-11-28：读接口会用判定规则给空行**补工序并回写**，那是展示/补空动作，
        #   不是人工编辑。旧行没声明改过工序时整块跳过 —— 否则每次读+存都把规则补出来的
        #   工序当成「人工改动」，changed 一直是 20+ 行（实测连存两次都报 changed=24）。
        #   规则补空仍由 `_persist_record_save` 里的 apply_rule_fields 负责，不靠这条回写。
        _allow_procs = old is None or not _declared or bool({"procs", "processes"} & _edited)
        if _allow_procs and ("procs" in row or "processes" in row):
            src = row.get("procs")
            if isinstance(src, list) and src:
                procs = []
                for it in src:
                    if isinstance(it, dict):
                        nm = str(it.get("name") or "").strip()
                        try:
                            tm = max(int(float(it.get("times", 1) or 1)), 1)
                        except (TypeError, ValueError):
                            tm = 1
                    else:
                        nm, tm = str(it or "").strip(), 1
                    if nm:
                        procs.append({"name": nm, "times": tm})
                names = _norm_procs([p["name"] for p in procs])
            else:
                names = _norm_procs(row.get("processes"))
                procs = _rebuild_procs(names, old)
            if old is None or (old.get("processes") or []) != names:
                dirty = True
            part["processes"] = names
            part["procs"] = procs
            # ★ 2026-11-28（用户实报「树形表格补了工序，保存还是缺工序」）：
            #   读接口 `api_cad_parse_parts_tree` 每 1800s 缓存刷新时会先清空所有
            #   processes/procs，再按 craft_rules 重算 —— 人工加的「包装」会被规则
            #   覆盖回「开料/封边/排钻」或「外购·无加工」。这里把「人工改过工序」
            #   持久化到 extra_json（自由 JSON，不改表结构），读接口据此跳过重算，
            #   工序才真正以本次保存为准。
            _ex_pm = part.get("extra_json")
            if isinstance(_ex_pm, str):
                try:
                    _ex_pm = json.loads(_ex_pm) if _ex_pm.strip() else {}
                except Exception:                 # noqa: BLE001
                    _ex_pm = {}
            if not isinstance(_ex_pm, dict):
                _ex_pm = {}
            _ex_pm["procs_manual"] = True
            _ex_pm["process_basis"] = "人工编辑"
            part["extra_json"] = _ex_pm
            # 顶层也写一份：_part_row 会把显式字段优先于 extra_json 内层，
            # 否则历史行里残留的「规则引擎（craft_rules）」会盖掉人工标记。
            part["process_basis"] = "人工编辑"
        # —— 用量「人工修订」标记（2026-10-06）——
        # 只有界面上把用量改成「跟引擎算的不一样」才算人工权威值，之后改综合损耗率 /
        # 改规格重新算价时不覆盖它；没改过就允许重算，否则费率改了报价纹丝不动。
        if "usage" in row:
            try:
                _calc_v, _ = m.compute_part_usage(part)
            except Exception:                               # noqa: BLE001
                _calc_v = None
            try:
                _given_v = float(row.get("usage"))
            except (TypeError, ValueError):
                _given_v = None
            # ★ 2026-11-02：前端显式声明 usage_locked（派生材料行实体化时，用量来自
            #   建树几何口径，必须原样采信）优先；否则沿用「与引擎算的不同才算人工值」。
            part["usage_locked"] = bool(row.get("usage_locked")) or bool(
                _given_v is not None and _calc_v is not None
                and abs(_given_v - _calc_v) > max(1e-6, abs(_calc_v) * 1e-4))
        if old is None:
            added += 1
            part.setdefault("node_type", "part")
            part.setdefault("source", "manual")
            part["part_no"] = no
        elif dirty:
            changed += 1
            # ★ 2026-10-23：AI 推断行被人工改过 → 标「人工修正」。
            #   只在**本次真的改了内容**时标（dirty），且只标 AI 行 —— 图纸原生行
            #   不需要确认态。已确认过的行再改仍算修正（口径变了，样本要更新）。
            if _cfm.is_ai_row(old):
                _cfm.set_confirm(part, _cfm.ST_EDITED, by=by,
                                 note="BOM 表内人工修改")
        if part.get("make_type") not in (None, ""):
            part["make_type"] = str(part["make_type"]).strip()
        # ★ 2026-11-27（用户实报「产品/部件的 ERP 编号改完保存又变回去」）：
        #   db_save_parse 落库前会跑 fill_erp_codes_before_save；它只保护
        #   erp_match_status 已标记为 manual/approved 的行。此前界面手工改编码只改了
        #   erp_material_code，状态仍是从主档带下来的 matched/空 → 下次自动匹配
        #   按名称+尺寸找不到就把人工号清空/覆盖。这里按「本次编码确实变了」补标记，
        #   让手工号在重算、重解析、保存后都优先于自动匹配。
        # ★ 2026-11-28（用户实报「我换了材料，ERP编号没有变化」）：
        #   材料行的 ERP 编码是「这个材料在 ERP 里的号」，材料一换旧号就失效。
        #   旧逻辑只按「编码变了」标 manual、按「名称+尺寸」重新匹配 —— 材料行名常是
        #   「新增材料29」这种自定义名，匹配不到；旧号又被 manual 保护原样留在库里。
        #   这里按「material 真的变了」分两种情况：
        #     · 前端已带回新材料的编码（编码与旧号不同）→ 采信，状态记 matched 交给
        #       fill_erp_codes_before_save 按材料键复核（不再标 manual 锁死）；
        #     · 编码还是旧号/为空 → 直接清掉编码与状态，让同一轮 fill 按新材料键重取，
        #       绝不把上一个材料的号带到新行上。
        _old_mat = str((old or {}).get("material") or "").strip()
        _new_mat = str(part.get("material") or "").strip()
        _mat_changed = old is not None and _old_mat != _new_mat
        _is_mat_row = (str(part.get("category") or "").strip() == "材料"
                       or part.get("_selfmat") is True
                       or bool(part.get("_mat_of")))
        if _mat_changed and _is_mat_row:
            _old_erp = str((old or {}).get("erp_material_code") or "").strip()
            _new_erp = str(part.get("erp_material_code") or "").strip()
            if _new_erp and _new_erp != _old_erp:
                part["erp_match_status"] = "matched"
            else:
                part["erp_material_code"] = ""
                part["erp_match_status"] = ""
                part["erp_type"] = ""
        elif "erp_material_code" in row:
            _old_erp = str((old or {}).get("erp_material_code") or "").strip()
            _new_erp = str(part.get("erp_material_code") or "").strip()
            if _new_erp and _new_erp != _old_erp:
                part["erp_match_status"] = "manual"
            elif not _new_erp and _old_erp:
                # ★ 2026-11-28（用户实报「把 ERP 编号都删除了，一次性保存全部
                #   没有回填」）：空值以前被当成「没填、不动」；这里明确记住
                #   「用户主动清空」，既让空号落库，也阻止 fill_erp_codes /
                #   reconcile_links 把旧号按名称又补回来。
                part["erp_match_status"] = "manual_clear"
        # ★ 2026-11-25（用户实报「处理过缺口了还是有缺口」）：界面保存过 = 这行的
        #   分类就是用户要的。落 extra_json.sort_pick 留痕 —— 读侧据此不再把
        #   「默认半成品 BCP01」当成待确认，否则用户选回 BCP01 永远消不掉缺口。
        # ★ 2026-11-28：只在**用户真的改过分类**（声明里带 sort_code）时才留痕。
        #   旧写法「只要有分类就盖章」会把派生材料行也盖一遍 —— 这些行每次派生都
        #   重建，第二遍保存才盖上 sort_pick，连存两次永远有 11 行「变」（实测）。
        _sc_now = str(part.get("sort_code") or "").strip()
        if _sc_now and part.get("_sort_force"):
            _ex_p = part.get("extra_json")
            if isinstance(_ex_p, str):
                try:
                    _ex_p = json.loads(_ex_p) if _ex_p.strip() else {}
                except Exception:                     # noqa: BLE001  # silent-by-design
                    _ex_p = {}
            if not isinstance(_ex_p, dict):
                _ex_p = {}
            _ex_p["sort_pick"] = 1
            part["extra_json"] = _ex_p
        part.pop("_edited_fields", None)     # 前端声明用，不入库、不下发
        new_parts.append(part)

    deleted = sum(len(v) for v in old_by_no.values())   # 未被消费的旧部件 = 删除（精准，不靠估算）
    return new_parts, added, changed, deleted, warns


def _merge_assembly_rows(asm_rows, old_asms):
    """部件（层级）整份替换合并（record_save() 纯计算段，2026-10-15 本文件内部结构优化）。

    # 以「列表顺序」为准逐条回贴：前端发来的是当前完整 assemblies 列表，顺序与加载时一致
    # （编辑原地改、新增追加、删除用 splice，顺序天然对齐）。按索引匹配旧部件以继承
    # features/data 等解析中间量；条目数少于旧 → 多出的旧部件视为被删除。
    # 不做「名称/编码唯一」硬性校验 —— 真实 VLM 解析数据常出现同名部件（如多个「塑料垫」），
    # 强行 400 只会让「保存即失败、删除无法落库」；脏数据交给引擎 grouping 与前端提示暴露。
    # code 严禁把 None 转成字符串 "None"（否则所有无码部件都会碰撞成 "None" 串）。
    """
    new_asms = []
    for i, a in enumerate(asm_rows):
        if not isinstance(a, dict):
            continue
        old = old_asms[i] if i < len(old_asms) else None
        item = dict(old) if old is not None else {}
        item["name"] = str(a.get("name") or "").strip()
        raw_code = a.get("code")
        item["code"] = str(raw_code).strip() if raw_code not in (None, "") else None
        parent_value = a.get("parent")
        item["parent"] = str(parent_value).strip() if parent_value not in (None, "") else None
        # ★ 2026-11-28（用户实报「所属上级都会挂不到」）：parent_key 是宿主行键，
        #   同名行/重新编号后仍能精确挂回；旧逻辑只存 parent 名称，重名即挂错。
        if "parent_key" in a:
            _pk = a.get("parent_key")
            item["parent_key"] = str(_pk).strip() if _pk not in (None, "") else None
        elif "parent" in a:
            item.pop("parent_key", None)
        item["note"] = str(a.get("note") or "").strip()
        # ★ 2026-11-25（用户口径「表格里的部件名称/分类/材料都要能改」）：
        #   这些列以前只在叶子 part 行可编辑，assembly 行改了会被这里丢掉。
        #   assemblies_json 是自由 JSON，补键不改表结构。
        for _k in ("part_no", "node_key", "spec", "material", "erp_material_code",
                   "erp_match_status", "sort_code", "sort_name", "category",
                   "make_type", "drawing_no", "part_type", "bom_template_code",
                   "material_tag"):
            if _k in a:
                item[_k] = "" if a.get(_k) is None else str(a.get(_k)).strip()
        # ★ 2026-12-04：部件行的加工制程是数组、投料制程是字符串，不能按上面
        #   一律 str()；只接受合法形状，避免把 list 写成 "['...']"。
        if "process_routes" in a:
            _prs = a.get("process_routes")
            item["process_routes"] = ([str(x).strip() for x in _prs if str(x).strip()]
                                      if isinstance(_prs, (list, tuple)) else [])
            # ★ 2026-12-04（用户口径「材料不会有加工制程也不能有」）：材料行落库一律空，
            #   前端/老数据带过来的制程值不采信（加工制程只属于部件与产品）。
            from common.net_dims import is_material_node
            if is_material_node(item):
                item["process_routes"] = []
        if "feed_route" in a:
            item["feed_route"] = str(a.get("feed_route") or "").strip()
        # ★ 2026-11-28（用户实报「手工新增的部件保存后看不到」）：
        #   _manual_added 是「这一行是人手工加的」的唯一标记，读取接口靠它把空部件
        #   补进树（api_cad_parse_parts_tree）。上面那份白名单没有它 →
        #   首次保存后标记就丢了 → 下次打开再也认不出这是人工新增行 → 部件消失。
        if a.get("_manual_added"):
            item["_manual_added"] = True
        # 产品归属只在有值时才覆盖：老解析数据的 product_name/prefix 必须保留，
        # 否则多产品分组会把部件并错产品；手工新增的空值不得清掉已有归属。
        for _k in ("product_prefix", "product_name"):
            if _k in a:
                _v = "" if a.get(_k) is None else str(a.get(_k)).strip()
                if _v or not item.get(_k):
                    item[_k] = _v
        # 同 _merge_part_rows：部件行手工改 ERP 编码后也必须打 manual，
        # 否则 fill_erp_codes_before_save 会按名称+尺寸重新匹配并清掉人工号。
        if "erp_material_code" in a:
            _old_erp = str((old or {}).get("erp_material_code") or "").strip()
            _new_erp = str(item.get("erp_material_code") or "").strip()
            if _new_erp and _new_erp != _old_erp:
                item["erp_match_status"] = "manual"
        item["level"] = _safe_int(a.get("level"), 1)
        item["qty"] = _safe_int(a.get("qty"), 1)
        # ★ 2026-11-08（用户口径「每一列都可编辑」）：部件用量/单位/净尺寸随整份替换更新。
        # 旧逻辑只合并 name/code/parent/qty 等，部件行这些列前端改了也会被旧值覆盖。
        item["usage"] = a.get("usage")
        _uu = str(a.get("usage_unit") or "").strip()
        item["usage_unit"] = _uu or None
        for _nk in ("net_l", "net_w", "net_h"):
            _nv = a.get(_nk)
            item[_nk] = _nv if _nv not in ("", None) else None
        if a.get("net_src"):
            item["net_src"] = str(a.get("net_src"))
        if a.get("unit"):
            item["unit"] = str(a.get("unit"))
        # 部件自身的多道工序（如 组装/焊接/表面处理），界面一行一道，可增删改
        if "processes" in a:
            procs = []
            for it in (a.get("processes") or []):
                if isinstance(it, dict):
                    nm = str(it.get("name") or "").strip()
                    try:
                        tm = max(int(float(it.get("times", 1) or 1)), 1)
                    except (TypeError, ValueError):
                        tm = 1
                else:
                    nm, tm = str(it or "").strip(), 1
                if nm:
                    procs.append({"name": nm, "times": tm})
            item["processes"] = procs
            # 只有前端明确声明改过工序才标人工，避免每次整份保存把所有部件
            # 都冻成人工工序、规则以后再也补不进来。
            if (a.get("procs_manual")
                    or bool({"procs", "processes", "processes_json"}
                            & set(a.get("_edited_fields") or []))):
                item["procs_manual"] = True
                item["process_basis"] = "人工编辑"
        new_asms.append(item)
    return new_asms


# ============ BOM 物料级修改 → 基础数据（2026-11-02） ============
# 用户口径：「BOM 树形表的数据列都能修改，且会影响到基础数据」。
# 边界（刻意做窄，绝不动价格/编码）：
#   · 只认**材料行**（category=材料）且前端明确标记改过（_master_fields）；
#   · 只同步 用量单位 / 采购单位 / 规格备注（spec_note）三列 —— 这三列是
#     「这个物料怎么量、怎么买、什么规格」的物料库口径，改了会影响后续所有图纸；
#   · 单价/密度/ERP 编码不在这里改（价格改动走基础数据页，避免误碰报价）；
#   · 库里不存在该物料 → 不在这里插，交给 provision_drawing_gaps 插入占位行（price=0）。
_MASTER_COL = {"usage_unit": "usage_unit", "purchase_unit": "purchase_unit",
               "spec": "spec_note"}
# material_master 的列宽（schema.sql：unit VARCHAR(8) / spec_note VARCHAR(64)）
_MASTER_MAXLEN = {"usage_unit": 8, "purchase_unit": 8, "spec_note": 64}


def _master_plan(rows):
    """BOM 行 → material_master 更新计划（纯计算、不写库，可单测）。

    返回 [{"keys": [...候选物料键...], "values": {列: 值}}]。
    只有前端在 `_master_fields` 里点过名的字段才进计划 —— 派生材料行改个规格/单位
    才同步，普通保存不会把 BOM 的临时口径刷进物料库。
    """
    from common.units import norm_unit
    plan = []
    for row in (rows or []):
        if not isinstance(row, dict):
            continue
        fields = row.get("_master_fields") or []
        if not isinstance(fields, (list, tuple)) or not fields:
            continue
        if str(row.get("category") or "") != "材料":
            continue
        keys = []
        for cand in (row.get("material"), row.get("part_no")):
            key = str(cand or "").strip()
            if key and key not in keys:
                keys.append(key)
        if not keys:
            continue
        values = {}
        for field in fields:
            col = _MASTER_COL.get(str(field))
            if not col:
                continue
            value = row.get(field)
            if col in ("usage_unit", "purchase_unit"):
                value = norm_unit(value)
            else:
                value = str(value or "").strip()
            value = str(value or "")[:_MASTER_MAXLEN.get(col, 64)]
            if value:
                values[col] = value
        if values:
            plan.append({"keys": keys, "values": values})
    return plan


def _sync_master_from_rows(rows):
    """把 BOM 材料行的人工修改写回 material_master（只改存在的行）。返回提示文案。"""
    plan = _master_plan(rows)
    if not plan:
        return ""
    from common.units import norm_unit
    from common import master_data_crud as _crud
    done, failed, patches_done = [], [], []
    for item in plan:
        for key in item["keys"]:
            try:
                cur = _crud.read_table("material_master", {"match_key": key})
                if not cur:
                    continue                       # 库里没有 → 交给缺口补录（只插不改）
                row = cur[0]
                values = {}
                for col, value in item["values"].items():
                    old = row.get(col)
                    if col in ("usage_unit", "purchase_unit"):
                        if norm_unit(old) == value:
                            continue
                    elif str(old or "").strip() == value:
                        continue
                    values[col] = value
                if values:
                    _crud.update_row("material_master", {"match_key": key}, values)
                    done.append("%s（%s）" % (key, "、".join(values.keys())))
                    patches_done.append({"key": key, "values": values})
                break                              # 命中一个键就够了，别重复改
            except Exception as e:                 # noqa: BLE001
                failed.append("%s: %s" % (key, str(e)[:80]))
                break
    if patches_done:
        try:
            # ★ 2026-11-25 性能：只把这几个改过的行**就地**刷进内存物料库，
            #   不再 reset_material_db()（12.3 万行整表重载 4.8s + 派生缓存全废）。
            #   写库已改 updated_at → 单例签名一起刷新，避免紧接着的
            #   refresh_material_db_if_changed() 又判定「库变了」再整表读一遍。
            from backend.bom_master_data import patch_material_rows as _pmr
            _pmr(patches_done)
        except Exception:                          # noqa: BLE001
            try:
                m.reset_material_db()              # 兜底：就地刷新失败才整库换代
            except Exception:                      # noqa: BLE001
                pass
    msg = ""
    if done:
        msg = "物料库已同步 %d 条：%s" % (len(done), "、".join(done[:6])
                                         + ("…" if len(done) > 6 else ""))
    if failed:
        msg += ("；" if msg else "") + "物料库同步失败：%s" % "、".join(failed[:3])
    return msg


def _validate_record_save(key, body):
    """record_save() 入参校验 + 取记录（record_save() 校验段，2026-10-15 本文件内部结构优化）。

    校验顺序与原实现逐字一致（body 是对象 → rows 是数组 → 取记录/404 → 行过滤/400）。
    返回 (rec, cleaned, asm_rows)：rec=解析记录；cleaned=过滤后的部件行；
    asm_rows=原始 assemblies（None 表示不改动，list 表示整份替换）。非法入参抛 HTTPException。
    """
    if not isinstance(body, dict):
        raise HTTPException(400, "请求体必须是 JSON 对象")
    rows = body.get("rows")
    if not isinstance(rows, list):
        raise HTTPException(400, "缺少部件行 rows（必须是数组）")

    rec = _load_parse_record(key)

    cleaned = [r for r in rows if isinstance(r, dict)]
    if len(cleaned) != len(rows):
        raise HTTPException(400, "存在格式非法的行（不是对象）")
    return rec, cleaned, body.get("assemblies")


def _apply_save_rules(new_parts, new_asms, product_name=""):
    """保存前的判定规则统一入口：分类 → 工序 / BOM模板。

    ★ 2026-11-28（用户实报「保存时候没有触发匹配判定规则」）：
      旧实现只对 new_parts 跑 apply_rule_fields，new_asms 完全漏掉；分类也没在
      保存链路重算。这里两部分都补上：
        1) assign_erp_types 只处理 sort_code 为空的行，不覆盖人工分类；
        2) apply_rule_fields(clear=False) 只补空工序/模板，不覆盖人工值。
    """
    cat_filled = 0
    rule_filled = 0
    errors = []
    try:
        from business_logic.biz_erp_types import assign_erp_types as _assign_erp_types
        _cat_parts = [p for p in (new_parts or [])
                      if isinstance(p, dict)
                      and not str(p.get("sort_code") or p.get("sort_code_db") or "").strip()]
        _cat_asms = [a for a in (new_asms or [])
                     if isinstance(a, dict)
                     and not str(a.get("sort_code") or a.get("sort_code_db") or "").strip()]
        if _cat_parts or _cat_asms:
            cat_filled = _assign_erp_types(
                _cat_parts, _cat_asms, product_name=product_name or "") or 0
    except Exception as _cat_e:                                    # noqa: BLE001
        errors.append("分类：%s: %s" % (type(_cat_e).__name__, _cat_e))

    try:
        from business_logic.bom_rules import apply_rule_fields as _apply_rule_fields
        _rule_rows = [x for x in list(new_parts or []) + list(new_asms or [])
                      if isinstance(x, dict)]
        for _rule_row in _rule_rows:
            _tpl_before = str(_rule_row.get("bom_template_code") or "").strip()
            _procs_before = _rule_row.get("procs") if isinstance(_rule_row.get("procs"), list) else []
            _procs_before = _procs_before or (
                _rule_row.get("processes") if isinstance(_rule_row.get("processes"), list) else [])
            try:
                _apply_rule_fields(_rule_row, clear=False)
            except Exception:                                      # noqa: BLE001
                continue
            if ((not _tpl_before and str(_rule_row.get("bom_template_code") or "").strip())
                    or (not _procs_before and _rule_row.get("procs"))):
                rule_filled += 1
    except Exception as _rule_e:                                    # noqa: BLE001
        errors.append("工序/模板：%s: %s" % (type(_rule_e).__name__, _rule_e))
    return {"category": cat_filled, "process": rule_filled, "errors": errors}


def _persist_record_save(key, rec, cleaned, asm_rows, parts_override=None, by="",
                         touch_source=True):
    """record_save() 合并 / 落库 / 三闭环（record_save() 落库段，2026-10-15 本文件内部结构优化）。

    部件行合并 → 部件整份替换 → 写库 → 状态推进「待基础维护」→
    闭环① 同步基础数据 · 闭环② 重算落库 · 闭环③ 树状表入库。返回供组装响应的 dict。

    ★ parts_override：传入时**跳过行合并**，直接用这份 parts 落库
      （批量回填基材用：已在引擎外算好的 parts，不能再被行合并按
      part_no 二次覆盖 —— 留痕字段 material_source 也会被合并丢掉）。
      不传（None）时行为与原来逐字一致，老调用方不受影响。
    ★ by：操作人（人工确认/修改者）。用于确认态留痕与确认样本库。
    ★ touch_source：False = 不改写记录来源（人工确认只动确认态，不动数据出处；
      否则光是复核一遍，历史列表里这条记录就变成「人工修订」了）。
    ★ 2026-10-23：落库后把「已确认/已修正」的行沉淀进确认样本库（AI 反馈闭环）。
    """
    # ---- 部件行合并 ——纯计算段下沉 _merge_part_rows（本文件内部结构优化）----
    _save_t0 = time.time()
    _save_last = [time.time()]

    def _save_mark(_name):
        """保存链路分段计时（2026-11-27 用户实报 28 行仍慢；只写日志不改行为）。"""
        _now = time.time()
        try:
            print("[保存计时] %s %.2fs (累计 %.2fs)"
                  % (_name, _now - _save_last[0], _now - _save_t0), flush=True)
        except Exception:                                    # noqa: BLE001
            pass
        _save_last[0] = _now

    if parts_override is None:
        new_parts, added, changed, deleted, warns = _merge_part_rows(
            cleaned, rec.get("parts") or [], by=by)
    else:
        # 外部已算好的 parts：直接落库。added/deleted 由调用方语义决定（此处不增不删），
        # changed 同样由调用方给（回填接口按「改了几行的材质」回填）。
        new_parts = [dict(p) if isinstance(p, dict) else p for p in (parts_override or [])]
        added, changed, deleted, warns = 0, 0, 0, []


    # ---- 部件（层级）同步：整份替换，保留引擎原有的 data 等键 ----
    # 以「列表顺序」为准逐条回贴（详见 _merge_assembly_rows 说明）。
    if asm_rows is None:
        new_asms = rec.get("assemblies") or []
    else:
        if not isinstance(asm_rows, list):
            raise HTTPException(400, "assemblies 必须是数组")
        new_asms = _merge_assembly_rows(asm_rows, rec.get("assemblies") or [])

    # ★ 2026-11-28（用户口径「前端显示单位名称，入库存单位编码」）：
    #   在保存链路入口把新旧 parts / assemblies 一并归一，避免「旧值 件、新值 piece」
    #   被 _save_needs_derive 误判成几何变化而重跑材料派生；落库漏斗 db_save_parse
    #   还有一层兜底（解析直写路径不经过 record_save）。
    try:
        from business_logic.biz_unit import normalize_unit_fields as _norm_units
        for _p in (new_parts or []):
            if isinstance(_p, dict):
                _norm_units(_p)
        for _a in (new_asms or []):
            if isinstance(_a, dict):
                _norm_units(_a)
        for _p in (rec.get("parts") or []):
            if isinstance(_p, dict):
                _norm_units(_p)
    except Exception as _ue:                                  # noqa: BLE001
        print("[保存] 单位归一跳过（%s: %s）" % (type(_ue).__name__, _ue))

    # ★ 2026-11-27 性能：只改编码/分类/工序时不再重跑材料派生（28 行实测省 ~3s）。
    #   新增/删除行或几何/材质/用量变化才派生，保证 BOM 结果不被性能优化改变。
    _need_derive = _save_needs_derive(rec.get("parts") or [], new_parts)
    # ★ 2026-11-28（用户实报「保存时候没有触发匹配判定规则」）：
    #   旧逻辑只看「材料行缺编码」才 fill_codes=True；新增部件/装配没编码时
    #   整段 ERP 名称+长宽高匹配被跳过。现在 parts / assemblies 任一空编码
    #   都触发同一套 biz_erp_code_match，且 manual/approved 等人工号仍受保护。
    _missing_code_rows = [p for p in list(new_parts) + list(new_asms)
                          if isinstance(p, dict)
                          and not str(p.get("erp_material_code") or "").strip()]
    # 材料编码回填只认材料行；fill_codes 则需要覆盖所有空编码行（部件/装配也要匹配）。
    _missing_material_rows = [p for p in _missing_code_rows
                              if str(p.get("category") or "").strip() == "材料"
                              or bool(p.get("_selfmat"))
                              or str(p.get("bom_level") or "").strip() == "material"]
    if _missing_code_rows:
        print("[保存] ERP编码匹配触发：%d 行缺号（parts+assemblies）"
              % len(_missing_code_rows), flush=True)

    # ★ 2026-11-28：保存前判定规则补空（分类 / 工序 / BOM模板），parts + assemblies 都跑。
    _rule_res = _apply_save_rules(new_parts, new_asms, product_name=_rec_product_name(rec))
    if _rule_res.get("category"):
        print("[保存] 判定规则补分类 %d 行" % _rule_res["category"], flush=True)
    if _rule_res.get("process"):
        print("[保存] 判定规则补空 %d 行（工序 / BOM模板）" % _rule_res["process"], flush=True)
    for _rule_err in (_rule_res.get("errors") or []):
        print("[保存] 判定规则跳过 %s" % _rule_err, flush=True)
    _save_mark("判定规则")

    rec["parts"] = new_parts
    rec["assemblies"] = new_asms
    if touch_source:
        rec["source"] = "manual"
    # ★ 2026-12-02 用户口径「匹配是在落库本地树形表格库之前，不是推 ERP 的时候」：
    #   只要还有启用的 ERP 编号规则，本次落库就必须按规则重算 —— 否则「改了规则再保存」
    #   时本轮恰好不缺号，fill_codes=False 会让规则整段跳过，用户以为规则没生效。
    #   人工/已审核/已推送的号仍由 _PROTECTED_STATUS 保护，不会被规则覆盖。
    _fill_codes = bool(_missing_code_rows)
    if not _fill_codes:
        try:
            from business_logic.biz_erp_code_match import has_enabled_rules as _has_rules
            _fill_codes = bool(_has_rules())
        except Exception as _hre:                              # noqa: BLE001
            print("[保存] 规则开关探测跳过（%s: %s）" % (type(_hre).__name__, _hre))
    _db_save(key, rec, derive=_need_derive, fill_codes=_fill_codes)
    _save_mark("落库")
    # ★ 2026-11-26（用户实报「保存后缺口一直是 2，重新打开也不变」）：
    #   树接口有 120s 内存缓存，保存链路此前没主动失效；靠 updated_at 签名兜底，
    #   快速连续保存 / 仅改 material 这类不改变 JSON 体积的字段时仍可能命中旧响应。
    #   保存是本图数据的唯一事实来源变更点，落库后立刻删树缓存，下一页必读新值。
    try:
        invalidate_cad_tree_cache(key)
    except Exception:                                            # noqa: BLE001
        pass
    # ★ 2026-11-25（用户实报「保存后 ERP 编码又空了 / 一次保存慢」）：
    #   落库漏斗里的 fill_erp_codes_before_save 只认「名称+长宽高唯一命中」，材料行
    #   net_* 为 0 时大多判不出 → 整份 INSERT 把已有编码写成空。这里紧跟落库后用
    #   既有唯一实现 enrich_material_rows 按 material 键回填并落库（只补空行，
    #   人工/ERP 已确认号不动），保证「保存前后编码一致」，缺口判定也不再假阳性。
    #   ★ 2026-11-27 性能：没有空编码就不查物料库（material_db 冷启动约 2.8s）；
    #     有缺号才按 erp 单字段回填，不再重复做名称/显示名纠正。
    if _missing_material_rows:
        try:
            m.enrich_material_rows(_missing_material_rows, pdf_name=key, fields=("erp",))
        except Exception as _ec_e:                               # noqa: BLE001
            print(f"[保存] 材料编码回填跳过（{type(_ec_e).__name__}: {_ec_e}）")
    _save_mark("材料编码回填")
    # ★ 2026-11-30：保存链路是唯一漏斗，但历史数据里仍可能有「表/JSON/树」三种
    #   旧快照；落库后统一做一次只读合并，保证本次保存的最终形态三处一致。
    try:
        from backend.dal.biz_parse_persist import sync_parse_snapshot_from_parts as _snap
        _snap(key)
    except Exception as _snap_e:                                  # noqa: BLE001
        print(f"[保存] 快照同步跳过（{type(_snap_e).__name__}: {_snap_e}）")
    # —— 闭环⓪：BOM 里改的「材料行单位/规格」回写物料库（★ 2026-11-02 用户口径）——
    #   只改人工标记过的材料行字段；必须在重算/建树之前做，顺手让物料库缓存换代，
    #   否则这次报价还在用旧换算口径。
    master_msg = ""
    try:
        master_msg = _sync_master_from_rows(cleaned)
    except Exception as e:                                   # noqa: BLE001
        master_msg = "同步物料库失败：%s: %s" % (type(e).__name__, str(e)[:120])
    _save_mark("回写物料库")
    # —— AI 反馈闭环：把「已确认 / 已修正」的行沉淀进确认样本库 ——
    #   只有人工确认过的行才进样本（未确认的 AI 猜测不能反过来教 AI）。
    #   下次解析同类图纸时，这些口径会被检索出来注入 AI 提示词。
    #   ★ 2026-10-24：按当前确认态**重建**本记录样本（先删后写）—— 只写不删会让
    #     「撤销确认」失效：样本还留在库里，下次解析同类图纸照样注进提示词。
    n_samples = 0
    try:
        n_del, n_samples = _cfm.sync_record_samples(
            key, new_parts, product_name=rec.get("product_name") or key, by=by)
        if n_del:
            print("[确认] 样本库已同步：%s 清理旧样本 %d 条，重建 %d 条"
                  % (key, n_del, n_samples))
    except Exception as e:                                   # noqa: BLE001
        print("[确认] 样本沉淀失败（不影响本次保存）：%s: %s"
              % (type(e).__name__, str(e)[:120]))
    _save_mark("确认样本")
    # 状态机推进：BOM 确认保存后 → 「待基础维护」（下一步去基础数据补单价）
    try:
        if ds.get_status(key) == ds.S_PENDING_BOM:
            ds.set_status(key, ds.S_PENDING_DATA, note="BOM 已确认保存")
    except Exception:                                            # noqa: BLE001
        pass
    # —— 闭环①：BOM 里新增/改名的物料、工序、单位，同步插进基础数据 ——
    #   幂等且按「品号(match_key)」去重：已存在就跳过，绝不重复建行。
    #   插进来的行单价/工时=0，界面标红待补 —— 所以保存后状态才会推进到「待基础维护」。
    prov_msg = ""
    try:
        rep = m.provision_drawing_gaps(new_parts, owner_code=key, owner_type="drawing",
                                        derive_first=_need_derive)
        n_m = int(rep.get("materials", 0) or 0)
        n_u = int(rep.get("units", 0) or 0)
        n_p = int(rep.get("processes", 0) or 0)
        prov_msg = (f"已同步进基础数据：物料 {n_m} · 换算 {n_u} · 工序 {n_p}（红标待补单价）"
                    if (n_m or n_u or n_p) else "基础数据已覆盖该 BOM，无需新增")
    except Exception as e:                                       # noqa: BLE001
        prov_msg = f"同步基础数据失败：{type(e).__name__}: {e}"
    _save_mark("基础数据")
    # —— 闭环②：BOM 一改，立刻重新算价并落库（部件/工序/数量变了，价必须跟着变）——
    # ★ 2026-11-25 性能（用户实报「一次保存后端处理这么久，就这点数据」）：
    #   树只建一次：先按带 project/product 名的口径建好，算价复用同一棵（否则
    #   compute_quote 内部再 build_tree 一次、下面树入库第三次），21 行 BOM 每次建树 3~5s。
    #   算价也不再无条件重置三库（refresh=False）—— 本链路刚落完库，缓存就是最新口径。
    quote_msg = ""
    _prod = None
    try:
        # ★ 2026-11-28（用户口径「算价回写要幂等」）：建树口径必须与
        #   `_pcv`（落库里的 BOM 视图预计算，derive="auto"）一致 —— 都按
        #   「派生材料行参与」建树。旧写法传 derive=_need_derive：本次不需要
        #   重派生时就不派生，同一份 BOM 算出两套金额（实测 8 行 vs 9 行明细），
        #   连存两次 priced_at 一直跳。派生走 derive_cache，同输入命中缓存，不再多花时间。
        _prod = m.build_tree(new_parts, assemblies=new_asms, project_name=key,
                             product_name=_rec_product_name(rec), derive=True)
        _save_mark("建树")
        q = qt.save_quote(key, actor="BOM保存", note="BOM 保存后自动重算",
                          refresh=False, tree=_prod)
        quote_msg = qt.quote_receipt_message(q, prefix="已重新算价入库")
    except Exception as e:                                       # noqa: BLE001
        quote_msg = f"重算失败：{type(e).__name__}: {e}"
    _save_mark("算价")
    # —— 闭环③：确认下来的树状表整棵入库（产品/部件/工序，工序独立成行）——
    #   界面不用多点一次按钮：BOM 保存即视为「确认」，树快照 + 金额一起存档，可审计可导出。
    tree_msg = ""
    try:
        if _prod is None:
            _prod = m.build_tree(new_parts, assemblies=new_asms, project_name=key,
                                 product_name=_rec_product_name(rec), derive=True)
        try:
            _attach_product_erp(_prod, key, new_parts)
        except Exception as _pae:                              # noqa: BLE001
            print(f"[保存] 产品编码回填跳过：{type(_pae).__name__}: {_pae}")
        n_tree = bt.save_tree(key, bt.build_rows(_prod), actor="BOM保存")
        bt.confirm(key, actor="BOM保存")
        tree_msg = f"树状表已入库 {n_tree} 行"
        # ★ 2026-12-03 晚（用户口径「解析的时候就产生 BOR 表和 BOM 表」）：
        #   BOM 表落完立刻按同一棵树生成 BOR 表，不用再点「与BOM同步」。
        #   产品/部件行带加工制程和工序；材料行只有一条投料制程。
        try:
            from business_logic import biz_erp_push as _bep
            from business_logic import biz_bor_store as _bstore
            _ctx, _err = _bep.bor_candidates(key, tree={"ok": True, "product": _prod, "parts": new_parts})
            if _err:
                tree_msg += "；BOR 生成跳过：" + str(_err.get("msg") or "")
            else:
                _d = _bstore.sync(key, _ctx.get("candidates") or [])
                tree_msg += "；BOR 已生成 %d 行（父阶 %d）" % (
                    _d.get("total", 0), (_ctx.get("stats") or {}).get("parents", 0))
        except Exception as _be:                               # noqa: BLE001
            tree_msg += "；BOR 生成失败：%s: %s" % (type(_be).__name__, _be)
    except Exception as e:                                       # noqa: BLE001
        tree_msg = f"树状表入库失败：{type(e).__name__}: {e}"
    _save_mark("树入库")
    return {"n_parts": len(new_parts), "added": added, "changed": changed,
            "deleted": deleted, "n_asms": len(new_asms),
            "parts": new_parts,
            "master_msg": master_msg,
            "prov_msg": prov_msg, "quote_msg": quote_msg, "tree_msg": tree_msg,
            "n_samples": n_samples,
            "warns": sorted(set(warns))}


def record_save(key: str, body: dict):
    """整份 BOM（部件行 + 装配结构）回写落库，支持「增行 / 删行 / 改字段」。

    约定：前端表格是唯一事实来源
      · rows 缺失的旧部件 → 视为删除
      · part_no 已存在 → 覆盖可编辑字段，保留 features / bbox_len / raw 等解析中间量
      · part_no 不存在 → 新增部件
      · 序号为空或重复 → 400，不静默写坏数据

    ★ 2026-10-23（AI 反馈闭环）：body.by 可传操作人；AI 推断行被改动时自动标
      confirm_state='edited'（人工修正），确认过的行会沉淀进确认样本库。
    """
    # 入参校验 + 取记录 ——下沉 _validate_record_save（本文件内部结构优化）
    rec, cleaned, asm_rows = _validate_record_save(key, body)
    # ★ 2026-11-29（体检明细人工确认）：人工值优先级最高 —— 落库前覆盖，
    #   BOM 明细 / 3D 布局 / ERP 推送拿到的都是同一份人工确认值。
    #   覆盖只写非空人工字段，并清掉对应的 gap_fields，③BOM 校验不会重复催。
    try:
        from backend import biz_manual_confirm as _manual
        _manual.apply_to_parts(key, cleaned)
        # ★ 2026-11-30：身份人工值（图名/图号/默认材质）也必须在保存链路生效，
        #   否则弹窗改了图名图号、保存后还是旧值；多产品图不做全局改名（见模块注释）。
        _pn_manual = _manual.apply_identity_to_parts(
            key, cleaned, _rec_product_name(rec),
            asm_rows if isinstance(asm_rows, list) else (rec.get("assemblies") or []))
        if _pn_manual and _pn_manual != _rec_product_name(rec):
            rec["product_name"] = _pn_manual
    except Exception as e:                                  # noqa: BLE001
        print("[人工确认] 覆盖失败（按原值落库）：%s: %s" % (type(e).__name__, e))
    by = str((body or {}).get("by") or "").strip()
    # ★ 2026-11-28（用户口径「产品那一行少了个选产品按钮」）：
    #   产品行是建树合成的节点，parts 里通常没有对应行；选产品后名称要同步到
    #   该产品前缀下的所有行，编码写 erp_bom_link 的 tree|product|… 行
    #   （_attach_product_erp 的 ② 号回退源），否则刷新后产品编码又为空。
    product_msg = ""
    _prod_upd = body.get("product") if isinstance(body.get("product"), dict) else {}
    _pname = str(_prod_upd.get("name") or "").strip()
    _pcode = str(_prod_upd.get("code") or "").strip()
    _pprefix = str(_prod_upd.get("prefix") or "").strip()
    if _pname:
        _old_pname = _rec_product_name(rec)

        def _in_product(p):
            p = p if isinstance(p, dict) else {}
            if _pprefix:
                return str(p.get("product_prefix") or "").strip() == _pprefix
            return str(p.get("product_name") or "").strip() in ("", _old_pname)

        rec["product_name"] = _pname
        for _p in (rec.get("parts") or []):
            if _in_product(_p):
                _p["product_name"] = _pname
        for _r in cleaned:
            if _in_product(_r):
                _r["product_name"] = _pname
        if _pcode:
            try:
                from business_logic import biz_erp_autocode as _ac_prod
                _pr = _ac_prod.persist_codes(
                    key, [], note="BOM 产品行选产品",
                    link_writes=[{
                        "tree_key": ("tree|product|%s›%s" % (key, _pname))[:255],
                        "code": _pcode, "name": _pname, "part_no": "", "seq": 0,
                    }],
                    match_status="manual", source="product_pick") or {}
                if _pr.get("ok") is False:
                    raise RuntimeError(_pr.get("msg") or "绑定表写入失败")
                product_msg = "产品编码已写入绑定表 " + _pcode
            except Exception as _pe:                          # noqa: BLE001
                raise HTTPException(500, "产品编码绑定失败：%s: %s"
                                   % (type(_pe).__name__, str(_pe)[:200]))
        elif "code" in _prod_upd:
            # 手工把产品编码清空：同步清掉绑定行，刷新后不会又把旧号回填回来。
            try:
                from sqlalchemy import text as _sql_text
                from business_logic import biz_erp_fill as _fill_prod
                _row_key = ("tree|product|%s›%s" % (key, _pname))[:255]
                _fill_prod.ensure_tables()
                with _fill_prod._engine().begin() as _pc:
                    _pc.execute(_sql_text(
                        "DELETE FROM erp_bom_link WHERE pdf_name=:k AND row_key=:r"),
                        {"k": key, "r": _row_key})
                product_msg = "产品编码已清空"
            except Exception as _pe:                          # noqa: BLE001
                raise HTTPException(500, "产品编码清空失败：%s: %s"
                                   % (type(_pe).__name__, str(_pe)[:200]))
    # 合并 / 落库 / 三闭环 ——下沉 _persist_record_save（本文件内部结构优化）
    out = _persist_record_save(key, rec, cleaned, asm_rows, by=by)
    # ★ 2026-11-30：保存链路后半段（算价、树入库、产品/绑定回写）仍可能直接
    #   UPDATE cad_parse_parts；这里再做一次最终快照收口，保证「保存返回时」
    #   parts 表 / parts_json / bom_tree 三处已经是同一份结果。
    try:
        from backend.dal.biz_parse_persist import sync_parse_snapshot_from_parts as _snap
        _snap(key)
    except Exception as _snap_e:                              # noqa: BLE001
        print(f"[保存] 最终快照同步跳过（{type(_snap_e).__name__}: {_snap_e}）")
    # ★ 2026-11-25：BOM 保存成功 = 第③步完成，进度落库（第④步的进入资格由后端算）
    # ★ 2026-11-26：保存成功不等于 0 缺口；按统一入口复核，仍有余缺就撤销 s3，
    #   不能出现「保存了一下、还有 8 条图号缺口，却放行第④步」。
    try:
        _s3n = _step3_unified_gap_count(key)
        if _s3n == 0:
            wf.mark(key, 3)
        elif _s3n is not None:
            wf.unmark(key, 3)
    except Exception as _wf_e:                                # noqa: BLE001
        print(f"[提示] 第③步进度写入跳过：{type(_wf_e).__name__}: {_wf_e}")
    return {"ok": True, "rows": out["n_parts"], "added": out["added"],
            "changed": out["changed"], "deleted": out["deleted"],
            "assemblies": out["n_asms"],
            "status": ds.get_status(key),
            "master_msg": out.get("master_msg", ""),
            "product_msg": product_msg,
            "prov_msg": out["prov_msg"],
            "quote_msg": out["quote_msg"],
            "tree_msg": out["tree_msg"],
            "n_samples": out.get("n_samples", 0),
            "quality": _cfm.quality_report(out.get("parts") or []),
            "warns": out["warns"]}


def record_fill_material_candidates(key: str):
    """列出「可填基材」的自制板件 + 板上出现过的板厚 —— 界面弹窗用。

    口径与回填接口完全一致（business_logic.biz_base_material），
    避免界面列出来的行和真能填的行对不上。"""
    rec = _load_parse_record(key)
    parts, _asms, _chg = _normalize_record(key, rec)
    from business_logic import biz_base_material as _bm
    cands = _bm.panel_candidates(parts)
    return {"ok": True, "key": key, "candidates": cands,
            "thicknesses": _bm.available_thicknesses(parts),
            "parents": sorted({c["parent"] for c in cands if c["parent"]})}


def record_fill_material(key: str, body: dict):
    """批量回填基材（材质）到自制板件行 —— 只补空、只补板件、留痕来源。

    ★ 为什么要有这个接口（2026-10-23 实测「无锡26040277…混油柜单」）
      图纸明细栏压根没写材质 → 14 块自制板件 material 全空 → 材料费 0。
      基材种类**不能由程序猜**：18mm 在物料主档里有 PLY18 / MDF18 / PB18 /
      ECO18 / OSB18 / FJW18 / SW18 等 8+ 个候选，猜错就是几百块价差
      （项目铁律：不编造数据；ERP 当前不可达也无法反查）。
      所以由**人在界面上选定基材**，后端只负责「按口径批量执行 + 留痕 + 重算」。

    入参：{material, thickness?, parents?, only_empty?, source?, note?, dry_run?}
      · material    必填，物料主档里的计价键（如 PLY18）
      · thickness   可选，只填该板厚的行（板厚判不出的行一律不匹配）
      · parents     可选，只填这些父部件下的行
      · only_empty  默认 True = 只补材质为空的行；False = 覆盖已有材质（人工显式选择）
      · dry_run     True = 只返回「将改哪些行」，不落库

    落库后走与 BOM 保存完全相同的三闭环（同步基础数据 → 重算报价 → 树状表入库）。
    """
    if not isinstance(body, dict):
        raise HTTPException(400, "请求体必须是 JSON 对象")
    material = str(body.get("material") or "").strip()
    if not material:
        raise HTTPException(400, "请指定基材（物料主档里的计价键，如 PLY18）")

    thickness = body.get("thickness")
    if thickness in (None, "", []):
        want_t = None
    else:
        try:
            want_t = float(thickness)
        except (TypeError, ValueError):
            raise HTTPException(400, f"板厚「{thickness}」不是合法数字")

    parents = body.get("parents") or []
    if not isinstance(parents, list):
        raise HTTPException(400, "parents 必须是数组")
    only_empty = body.get("only_empty", True)
    dry_run = bool(body.get("dry_run"))
    source = str(body.get("source") or "手工指定基材").strip()
    note = str(body.get("note") or "").strip()

    rec = _load_parse_record(key)
    parts, _asms, _chg = _normalize_record(key, rec)

    from business_logic import biz_base_material as _bm
    new_parts, report = _bm.apply_base_material(
        parts, material, thickness=want_t, parents=parents,
        only_empty=bool(only_empty), source=source, note=note, dry_run=dry_run)
    report["candidates"] = _bm.panel_candidates(parts)
    report["thicknesses"] = _bm.available_thicknesses(parts)

    if dry_run:
        report["ok"] = True
        report["msg"] = (f"预演：将给 {report['count']} 行补基材「{material}」"
                         f"（未落库）")
        return report

    if report["count"]:
        out = _persist_record_save(key, rec, [], None, parts_override=new_parts)
        out["changed"] = report["count"]
        report["ok"] = True
        report["saved"] = {"n_parts": out["n_parts"], "status": ds.get_status(key),
                           "prov_msg": out["prov_msg"], "quote_msg": out["quote_msg"],
                           "tree_msg": out["tree_msg"], "warns": out["warns"]}
        report["msg"] = (f"✅ 已给 {report['count']} 行补上基材「{material}」"
                         f"；{out['quote_msg']}；{out['tree_msg']}")
    else:
        report["ok"] = True
        report["saved"] = {}
        report["msg"] = (f"没有可补的行：{len(report['skipped_has_material'])} 行已有材质，"
                         f"{len(report['skipped_not_panel'])} 行不是板件，"
                         f"{len(report['skipped_filtered'])} 行被筛选条件挡掉")
    return report


def _safe_child(parent, *rel):
    """解析 parent/rel 并校验仍落在 parent 内（防 ../ 路径穿越）。

    返回规范绝对路径；若 rel 里嵌了 ../ 逃逸到 parent 之外，返回 None。
    与 /api/img 的 containment 口径（normpath 后 startswith）保持一致，
    是「按 key 取磁盘文件 / 目录」类端点的统一护栏。
    """
    try:
        parent = os.path.realpath(os.path.normpath(str(parent)))
        parts = [str(x) for x in rel]
        if "\x00" in parent or any("\x00" in part for part in parts):
            return None
        cand = os.path.realpath(os.path.normpath(os.path.join(parent, *parts)))
    except (OSError, ValueError):  # silent-by-design: path validation reject
        return None
    if cand == parent or cand.startswith(parent + os.sep):
        return cand
    return None


def _allowed_file_roots():
    """返回运行时允许读取的持久化目录（每次调用重新读取配置）。"""
    from common import app_config as _ac

    roots = []
    for getter in (_ac.result_root, _ac.export_dir, _ac.upload_dir):
        try:
            root = str(getter() or "").strip()
            if not root:
                continue
            root = os.path.realpath(os.path.normpath(root))
            if root not in roots:
                roots.append(root)
        except Exception:                                    # noqa: BLE001
            _api_log.warning("读取文件读取白名单根目录失败", exc_info=True)
    return roots


def _existing_allowed_file(path):
    """解析并返回上传/结果/导出目录内真实存在的普通文件，否则返回 None。"""
    raw = str(path or "").strip()
    if not raw or "\x00" in raw:
        return None
    try:
        candidate = os.path.realpath(os.path.abspath(os.path.expanduser(raw)))
    except (OSError, ValueError):  # silent-by-design: path validation reject
        return None
    if not os.path.isfile(candidate):
        return None
    for root in _allowed_file_roots():
        try:
            common = os.path.commonpath((root, candidate))
        except ValueError:  # silent-by-design: disjoint roots reject
            continue
        if os.path.normcase(common) == os.path.normcase(root):
            return candidate
    return None


def record_delete(key: str):
    """删除一条解析记录 —— DB 7 表全清 + 磁盘解析产物目录一并清。"""
    import shutil
    try:
        m.db_delete_parse(key)
    except Exception as e:                                   # noqa: BLE001
        _op_log(ACTION_DELETE_RECORD, "drawing", key, "删除图纸记录", success=False, error_msg=str(e)[:200])
        raise HTTPException(500, f"DB 删除失败：{e}")
    # 清磁盘解析产物目录（key 可能含 ../ → 用 _safe_child 锁在 result_root 内，防止删到外部目录）
    disk_ok = False
    stem = os.path.splitext(str(key))[0]
    from common.app_config import result_root
    for sub in (f"{stem}解析结果", f"{stem}_parsed"):
        p = _safe_child(result_root(), sub)
        if not p or not os.path.isdir(p):
            continue
        try:
            shutil.rmtree(p)
            disk_ok = True
            break
        except Exception:                                 # noqa: BLE001
            pass
    # ★ 2026-11-25：记录撤回删除 = 该图纸五步进度一并清零（下次重解析从第①步重新开始）
    try:
        wf.reset(key)
    except Exception as _wf_e:                                # noqa: BLE001
        print(f"[提示] 步骤进度清零跳过：{type(_wf_e).__name__}: {_wf_e}")
    _op_log(ACTION_DELETE_RECORD, "drawing", key, "删除图纸记录", success=True)
    return {"ok": True, "disk_cleared": disk_ok}


# --------------------------------------------------------------------------
# 人工确认 + AI 反馈闭环（2026-10-23）
#   确认态写在部件行里（confirm_state/confirm_by/confirm_at）→ 随 parts_json 与
#   cad_parse_parts.extra_json 落库（免改既有表结构）。
#   确认过的行会沉淀进 parse_confirm_sample 样本库 → 下次解析同类图纸时注入
#   AI 提示词（只给口径，尺寸与数量仍按本图实测重算）。
# --------------------------------------------------------------------------
def record_confirm(key: str, body: dict):
    """人工确认 / 修正 BOM 行（主要是 AI 推断行）。

    入参
    ----
    action    : confirm=已确认 / edit=人工修正 / reset=清空确认态
    part_nos  : 要处理的部件号数组；省略 = 全部符合条件的行
    ai_only   : True = 只处理 AI 推断行（默认 False；「一键确认」用 True）
    by        : 操作人（留痕）
    note      : 备注（留痕，且会写进样本的 note，注入提示词时给模型参考）

    返回：标记结果 + 确认命中率 + 本次沉淀的样本条数。
    """
    if not isinstance(body, dict):
        raise HTTPException(400, "请求体必须是 JSON 对象")
    action = str(body.get("action") or "confirm").strip().lower()
    if action not in ("confirm", "edit", "reset"):
        raise HTTPException(400, "action 只能是 confirm / edit / reset")
    part_nos = body.get("part_nos")
    if part_nos is not None and not isinstance(part_nos, list):
        raise HTTPException(400, "part_nos 必须是数组")
    ai_only = bool(body.get("ai_only", False))
    by = str(body.get("by") or "").strip()
    note = str(body.get("note") or "").strip()

    rec = _load_parse_record(key)
    parts, _asms, _chg = _normalize_record(key, rec)
    try:
        new_parts, report = _cfm.mark_parts(parts, part_nos=part_nos,
                                            action=action, by=by, note=note,
                                            ai_only=ai_only)
    except ValueError as e:
        raise HTTPException(400, str(e))

    out = {}
    if report["count"]:
        # 走与 BOM 保存相同的落库链路（三闭环 + 样本沉淀）；
        # touch_source=False：确认只动确认态，不改写记录来源（数据出处仍是被解析的图）。
        out = _persist_record_save(key, rec, [], None, parts_override=new_parts,
                                   by=by, touch_source=False)
    quality = _cfm.quality_report(new_parts)
    return {
        "ok": True,
        "key": key,
        "action": action,
        "changed": report["count"],
        "marked": report["marked"],
        "skipped": report["skipped"][:50],
        "quality": quality,
        "n_samples": out.get("n_samples", 0),
        "quote_msg": out.get("quote_msg", ""),
        "tree_msg": out.get("tree_msg", ""),
        "msg": ("已确认 %d 行（AI 命中率 %.0f%%）" %
                (report["count"], (quality.get("hit_rate") or 0) * 100)
                if action != "reset" else
                "已清除 %d 行的确认态" % report["count"]),
    }


def record_ai_quality(key: str):
    """本图的 AI 确认情况（可观测指标）+ 全库样本统计。

    · quality    —— 本图：AI 行数 / 已确认 / 已修正 / 待确认 / 命中率
    · pending    —— 还没人看过的 AI 行（**真正的风险行**），界面高亮用
    · samples    —— 样本库统计（已沉淀多少条口径、覆盖多少品类）
    """
    rec = _load_parse_record(key)
    parts, _asms, _chg = _normalize_record(key, rec)
    quality = _cfm.quality_report(parts)
    pending = [{"part_no": str(p.get("part_no") or ""),
                "name": str(p.get("name") or ""),
                "parent": str(p.get("parent") or "")}
               for p in parts
               if _cfm.is_ai_row(p) and _cfm.confirm_state(p) == _cfm.ST_PENDING]
    try:
        stats = _cfm.sample_stats()
    except Exception:                                       # noqa: BLE001
        stats = {}
    return {"ok": True, "key": key, "quality": quality,
            "pending": pending, "samples": stats}


def record_provision_gaps(key: str):
    """把当前图纸的数据缺口（缺物料/缺换算/缺工序）物化成 INSERT 入库：
    材料价=0、单位换算默认1:1、工艺路线单价/工时=0，全部以「红标待补」状态落库。
    幂等（先查后插，重复运行不重复插入）。返回各计数。"""
    rec = _load_parse_record(key)
    parts = rec.get("parts") or []
    try:
        det = m.detect_drawing_gaps(parts, owner_code=key, owner_type="drawing", derive_first=True)
        report = m.provision_drawing_gaps(parts, owner_code=key, owner_type="drawing", derive_first=True)
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"补缺口失败：{type(e).__name__}: {e}")
    report["checked_materials"] = len(det["materials"])
    report["checked_processes"] = len(det["processes"])
    report["existing_materials"] = len(det["materials"]) - len(det["missing_materials"])
    report["existing_processes"] = len(det["processes"]) - len(det["missing_processes"])
    return {"ok": True, **report}


def _collect_pending_gaps(key, ctx):
    """按图纸收集「待补红行」清单（record_confirm_gaps() 纯计算段，2026-10-15 本文件内部结构优化）。

    与该图纸计价直接相关的表逐表读出带 `_pending` 标记的行；返回 pending 列表。
    """
    # 与该图纸计价直接相关的表（缺失就是算不出价）
    check_tables = ["material_master", "unit_conversion",
                    "routing_detail", "material_density"]
    pending = []
    for t in check_tables:
        try:
            r = ti.read_response(t, page=1, limit=200, file=key, ctx=ctx)
        except Exception:                                        # noqa: BLE001
            continue
        bad = [x for x in (r.get("rows") or []) if x.get("_pending")]
        if bad:
            pk = ti.crud.pk_of(t)
            pending.append({
                "table": t, "label": ti.TABLE_LABELS.get(t, t), "count": len(bad),
                "items": [{"name": " / ".join(str(x.get(k) or "") for k in pk),
                           "missing": x.get("_pending_cols") or []}
                          for x in bad[:12]],
            })
    return pending


def _advance_gaps_status(key):
    """缺口确认的合法状态推进（record_confirm_gaps() 状态推进段，2026-10-15 本文件内部结构优化）。

    · 待BOM确认 → 待基础维护 → 已确认，按顺序推进（保证走合法迁移，不做 force 硬写）；
    · 状态非法迁移抛 HTTPException(400)。该段只产生状态推进副作用，无返回值。
    """
    cur = ds.get_status(key)
    try:
        if cur == ds.S_PENDING_BOM:
            ds.set_status(key, ds.S_PENDING_DATA, note="BOM 已确认，进入基础数据维护")
            cur = ds.S_PENDING_DATA
        if cur == ds.S_PENDING_DATA:
            ds.set_status(key, ds.S_CONFIRMED, note="缺口已全部补全并确认")
    except ValueError as e:                                      # 状态非法迁移
        raise HTTPException(400, str(e))


def _freeze_quote(key):
    """缺口确认后的「金额定版」闭环（record_confirm_gaps() 金额定版段，2026-10-15 本文件内部结构优化）。

    状态推进到「已确认」后把当前价冻结进库（金额随之定版）；返回给前端展示的消息串。
    """
    try:
        q = qt.save_quote(key, actor="缺口确认", note="缺口确认通过，金额定版")
        # 2026-11-21：回执不再只报金额 —— 报价自相矛盾时必须让定版的人看见
        return qt.quote_receipt_message(q)
    except Exception as e:                                       # noqa: BLE001
        return f"重算失败：{type(e).__name__}: {e}"


# ---------- 缺口确认：该文件待补数据全补齐 → 状态推进到「已确认」 ----------
def record_confirm_gaps(key: str):
    """按文件名检查「待补红行」是否都补齐了。

    · 还有空/0 的关键字段 → 返回 ok=False + 具体清单（哪张表、哪几行、缺哪列），不让蒙混过关；
    · 全部补齐 → 状态机推进：待BOM确认 → 待基础维护 → 已确认。
    """
    _load_parse_record(key)        # 校验：无该图纸记录即 404（返回值此处不使用）
    ctx = _drawing_ctx(key)
    # 待补红行清单 ——纯计算段下沉 _collect_pending_gaps（本文件内部结构优化）
    pending = _collect_pending_gaps(key, ctx)
    if pending:
        return {"ok": False, "status": ds.get_status(key), "pending": pending,
                "msg": "还有待补全的数据（红行），补齐单价/工时/换算系数后再点「缺口确认」"}
    # 全部补齐 → 按顺序推进状态（保证走合法迁移，不做 force 硬写）——下沉 _advance_gaps_status
    _advance_gaps_status(key)
    # —— 闭环：状态推进到「已确认」，把当前价冻结进库（金额随之定版）—— 下沉 _freeze_quote
    quote_msg = _freeze_quote(key)
    return {"ok": True, "status": ds.get_status(key), "quote_msg": quote_msg,
            "msg": "✅ 该文件缺口已全部补全，状态已置为「已确认」"}


def _drawing_ctx(key):
    """（2026-10-15 七区薄化·步2）正文已下沉 business_logic.biz_gap_detect.drawing_ctx。"""
    _z = importlib.import_module("business_logic.biz_gap_detect")
    _z.m = m                      # 显式注入本文件的引擎实例（避免生成第二份引擎副本）
    return _z.drawing_ctx(key)


def drawing_context(key: str):
    return _drawing_ctx(key)


def _db_save(key, rec, derive=True, fill_codes=True):
    """按引擎 db_save_parse 的真实签名安全调用（键名不匹配就报人话）。"""
    sig = inspect.signature(m.db_save_parse)
    cand = {"key": key,
            "parts": rec.get("parts") or [],
            "assemblies": rec.get("assemblies") or [],
            "product_name": rec.get("product_name", ""),
            "source": rec.get("source", "manual"),
            "derive": bool(derive),
            "fill_codes": bool(fill_codes)}
    kwargs = {}
    for p in sig.parameters.values():
        if p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        if p.name in cand and cand[p.name] is not None:
            kwargs[p.name] = cand[p.name]
        elif p.default is p.empty:
            raise HTTPException(500, f"db_save_parse 缺参数 {p.name}（签名：{sig}）")
    _t_db = time.time()
    _res = m.db_save_parse(**kwargs)
    print("[保存计时] db_save_parse_inner %.2fs" % (time.time() - _t_db), flush=True)
    # ★ 2026-11-25（用户实报「之前补齐过缺口，保存后又提示缺」）：前端回传的行里
    #   产品/部件的 erp_material_code 常常是空（这些行是建树节点，parts 里没有对应行），
    #   整份写库就会把之前取好的号冲掉。写完立刻按绑定表补回（只补空，按 seq UPDATE）。
    try:
        _t_rc = time.time()
        _rc = reconcile_parts_from_links(key)
        print("[保存计时] reconcile_links %.2fs" % (time.time() - _t_rc), flush=True)
        if _rc.get("written"):
            print("[保存] 按绑定表补回 %d 行 ERP 编码/分类：%s"
                  % (_rc.get("written"), key))
    except Exception as _rce:                                    # noqa: BLE001
        print("[保存] 绑定回写解析行失败（不影响保存）：%r" % (_rce,))
    return _res


# ---------- 基础数据 CRUD ----------
_BASIC_READ = {"material": m.db_read_materials,
               "conversion": m.db_read_conversions,
               "routing": m.db_read_routing}
_BASIC_APPLY = {"material": m.db_apply_materials,
                "conversion": m.db_apply_conversions,
                "routing": m.db_apply_routing}

# 前端 contenteditable 取回的一律是字符串，写进 DECIMAL/NUMERIC 列必须强转
_BASIC_NUMERIC: dict[str, dict[str, callable]] = {
    "material": {"price": float, "density": float},
    "conversion": {"factor": float, "round_up": int},
    "routing": {"price": float, "hours": float},
}
# 可空的数值列留空写 None；其余列不允许 NULL，留空写 0
_BASIC_NUMERIC_NULLABLE = {"density", "hours"}
# 必填主键：缺失或重复都会让 db_apply_* 静默覆盖/错写，必须显式拦下
_BASIC_REQUIRED = {
    "material": ("match_key",),
    "conversion": ("material_key", "from_unit", "to_unit"),
    "routing": ("owner_code", "owner_type", "proc_name"),
}


def _coerce_rows(section: str, rows: list) -> list:
    """把界面回传的字符串单元格整理成库里能写的类型，并拦下缺主键 / 主键重复。"""
    numeric = _BASIC_NUMERIC.get(section, {})
    required = _BASIC_REQUIRED.get(section, ())
    pk_index: dict[tuple, int] = {}
    out: list[dict] = []
    for idx, row in enumerate(rows or [], start=1):
        if not isinstance(row, dict):
            raise HTTPException(400, f"第 {idx} 行不是对象")
        item = dict(row)
        for col, conv in numeric.items():
            raw = item.get(col)
            if isinstance(raw, str):
                raw = raw.strip().replace(",", "")
            if raw is None or raw == "":
                item[col] = None if col in _BASIC_NUMERIC_NULLABLE else 0
                continue
            try:
                item[col] = conv(raw)
            except (TypeError, ValueError) as exc:
                raise HTTPException(400, f"第 {idx} 行「{col}」必须是数字，当前为 {raw!r}") from exc
        missing = [c for c in required if not str(item.get(c) or "").strip()]
        if missing:
            raise HTTPException(400, f"第 {idx} 行缺少必填主键：{' / '.join(missing)}")
        key = tuple(str(item.get(c) or "").strip() for c in required)
        if key in pk_index:
            raise HTTPException(
                400, f"第 {pk_index[key]} 行与第 {idx} 行主键重复（{' / '.join(required)} 相同）")
        pk_index[key] = idx
        out.append(item)
    return out
def basic_read(section: str):
    fn = _BASIC_READ.get(section)
    if not fn:
        raise HTTPException(404, "unknown section")
    try:
        return fn() or []
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"{type(e).__name__}: {e}")


def _mark_stale_and_requote(key, actor, note):
    """（2026-10-15 七区薄化·步22）正文已下沉 business_logic.biz_cost_quote.requote_after_master_change。

    `qt.m = m` 已在文件头（L59）注入统一引擎实例，故 biz 侧经 `_engine()` 取到的就是本文件的引擎，
    本壳无需再做注入；三处调用方（basic_apply / overhead_write / waste_write）逐字未改。
    """
    return qt.requote_after_master_change(key, actor, note)


def basic_apply(section: str, body: dict):
    fn = _BASIC_APPLY.get(section)
    if not fn:
        raise HTTPException(404, "unknown section")
    rows = body.get("rows") or []
    rows = _coerce_rows(section, rows)
    # ★ 2026-11-07 架构审计（P0 数据丢失）：本端点是**全量覆盖**语义
    #   （db_apply_* 会 DELETE 掉所有未提交的行）。旧实现没有任何防线：
    #     · rows=[]（前端 bug / 误触 / 脚本）→ 删光整张 material_master / unit_conversion；
    #     · 前端处于过滤态或分页、只提交可见的几行 → 其余行被静默删除。
    #   两道防线：① 空提交直接拒；② 按主键预检「将被删除的行」，未显式
    #   allow_delete=true 就拒（真实的全量替换由调用方带确认标记）。
    if not rows:
        raise HTTPException(400, "提交行为空：本接口按「全量覆盖」语义会清空主数据表，已拒绝")
    try:
        old_rows = _BASIC_READ[section]() or []
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(503, f"无法预检现有主数据，已拒绝全量覆盖写入：{type(e).__name__}")
    req_cols = _BASIC_REQUIRED[section]
    old_keys = {tuple(str(r.get(c) or "").strip() for c in req_cols) for r in old_rows}
    new_keys = {tuple(str(r.get(c) or "").strip() for c in req_cols) for r in rows}
    to_delete = old_keys - new_keys
    if to_delete and not body.get("allow_delete"):
        raise HTTPException(
            400,
            f"本次提交将删除 {len(to_delete)} 行主数据（全量覆盖语义：未提交的行会被删）。"
            f"若只改少数几行请改用 /api/table/{{table}} 单行写；确需删行请带 allow_delete=true 重新提交。")
    try:
        fn(rows)
    except HTTPException:
        raise
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"写库失败：{type(e).__name__}: {e}")
    _refresh_engine_caches()          # 与 /api/table 写库后同一套刷新（本文件内部结构优化·去重）
    # —— 闭环：主数据改价影响所有图纸，先把已有报价标成「待重算」，
    #     若前端带了当前文件名，就顺手把这张图重算入库 —— 下沉 _mark_stale_and_requote
    key = str((body or {}).get("file") or "").strip()
    return {"ok": True, "rows": len(rows), "deleted": len(to_delete),
            "quote_msg": _mark_stale_and_requote(key, "主数据改价", "主数据变更后自动重算")}


# ---------- 通用表 CRUD + 分页（基于 master_data_crud.TABLE_META，防注入/越权） ----------
# 所有 TABLE_META 里的表都走同一套接口，前端用下拉选表即可，
# 无需为每个表单独写一套页面（替代旧的 3 个硬编码 section）。
# 表名 / 列名 / 排序列全部来自白名单，写库前按真实列类型强转。
from common import generic_table_api as ti
# 图纸状态机 + 期间费用占比（均以「文件名」唯一键落库）；幂等建表，已存在则跳过
from business_logic import biz_drawing_status as ds
ds.ensure_tables()
# ★ 2026-11-25 用户口径「步骤不能跳着点，状态存后台和数据库」：
#   五步流程顺序锁 + 进度落库（workbench_step），幂等建表，建不出来不阻断启动。
from business_logic import biz_workbench_flow as wf
wf.ensure_tables()
bt.ensure_table()
# ★ 2026-11-23：BOM 模板表（ERP BOM091_FrmBOMTemplateMng / Mst）。
#   启动即建表 —— 否则「基础数据 › 数据表 › BOM模板」在首次同步之前打开会报
#   「对象名 'bom_template' 无效」。建不出来不阻断启动（界面只是少这张表）。
try:
    from business_logic import biz_bom_template as _btpl_boot
    _btpl_boot.ensure_table()
except Exception as _btpl_boot_e:                             # noqa: BLE001
    print(f"[提示] BOM 模板表初始化跳过：{type(_btpl_boot_e).__name__}: {_btpl_boot_e}")
# ★ 2026-11-25：ERP 颜色字典表（COP011_FrmClr / COPM_ClrMst）。
#   启动即建表 —— 否则物料库「颜色」列 / 基础数据查询在首次同步前会报
#   「对象名 'erp_dict_color' 无效」。建不出来不阻断启动。
try:
    from business_logic import biz_erp_dict as _edict_boot
    _edict_boot.ensure_colors_table()
except Exception as _edict_boot_e:                            # noqa: BLE001
    print(f"[提示] ERP 颜色字典表初始化跳过：{type(_edict_boot_e).__name__}: {_edict_boot_e}")
# ★ 2026-11-16 删除：启动时创建「部件结构模板」表（原 biz_part_template.ensure_table()）。
#   模板功能整体下线，不再建表、不再按部件名补下阶。
# ★ 2026-10-21：ERP 映射表 + cad_parse_parts 新列（part_type / ERP 三列）
#   必须在服务启动时补齐 —— 否则「基础数据」页按 TABLE_META 显式 SELECT 新列会报
#   42S22「列名无效」，而写库路径还没跑过迁移。失败不阻断启动（界面只是少这几列）。
try:
    from business_logic import biz_erp_fill as _erp_fill
    _erp_fill.ensure_tables()
    m._ensure_parse_parts_table(m._erp_engine())
except Exception as _erp_boot_e:                             # noqa: BLE001
    print(f"[提示] ERP 映射表/列初始化跳过：{type(_erp_boot_e).__name__}: {_erp_boot_e}")
# ★ 2026-10-30：业务规则库（孔位/铰链/见光边/板材套裁/备损 + 词表）。
#   规则可落库、前端可调；建不出来不阻断（全部回落代码默认值，解析照常）。
try:
    from backend import biz_rule_store as _brs
    _brs.ensure_table()
except Exception as _brs_boot_e:                             # noqa: BLE001
    print(f"[提示] 业务规则库初始化跳过：{type(_brs_boot_e).__name__}: {_brs_boot_e}")
import common.db_common as 数据库公共   # 自检体检要看后端 / 驱动 / 连通性


def _db_diag():
    """数据库连接体检：后端、驱动是否装、能否连上。自检跑不动时一眼看出原因。"""
    info = {"backend": "",
            "url": "", "driver": "", "ok": False, "error": ""}
    try:
        info["backend"] = str(数据库公共.DEFAULT_BACKEND)
        info["url"] = str(数据库公共.db_url())[:160]
    except Exception as e:                                        # noqa: BLE001
        info["error"] = f"读取连接串失败：{e}"
        return info
    # 后端只有 SQL Server 一条路（SQLite 离线模式已于 2026-10-06 移除）
    try:
        import pyodbc
        info["driver"] = "pyodbc %s（%s）" % (getattr(pyodbc, "version", ""), getattr(pyodbc, "libversion", ""))
    except Exception:                                            # noqa: BLE001
        info["driver"] = "pyodbc 未安装"
        info["error"] = ("缺少 pyodbc，连不上 SQL Server。装它：pip install pyodbc；"
                         "并确认 [DB_INSTANCE] / FurnitureCADDB 可连（或用 CAD_BOM_ODBC 指定实例）")
        return info
    try:
        from sqlalchemy import text as _t
        with 数据库公共.engine().connect() as c:
            c.execute(_t("SELECT 1"))
        info["ok"] = True
    except Exception as e:                                        # noqa: BLE001
        info["error"] = f"连不上数据库：{type(e).__name__}: {str(e)[:160]}"
    return info


def _refresh_engine_caches():
    """写库后刷新引擎内存缓存（与旧 basic_apply 一致），失败静默。"""
    for f in ("reload_ref_data", "reset_unit_db", "reset_material_db", "reset_waste_db"):
        try:
            getattr(m, f)()
        except Exception:                                        # noqa: BLE001
            pass
    # ★ 2026-11-07：单位别名表改了 → 编号化用的缓存也要一起失效
    try:
        from business_logic import biz_unit as _bu
        _bu.reset_alias_cache()
    except Exception:                                            # noqa: BLE001
        pass
    # ★ 2026-11-13 性能缓存（基础数据页读链路）：单位字典 120s / 类别下拉 300s ——
    #   写库后必须同步失效，否则界面会拿旧单位名、旧类别下拉。
    try:
        from common import generic_table_api as _ti
        _ti.reset_unit_ctx_cache()
        _ti.reset_sort_options_cache()
    except Exception:                                            # noqa: BLE001
        pass
    # ★ 2026-11-13：ERP 单位字典下拉（list_units 60s 缓存）同步后同样要失效
    try:
        from business_logic import biz_erp_dict as _ed
        _ed.reset_units_cache()
        _ed.reset_colors_cache()
    except Exception:                                            # noqa: BLE001
        pass
    # ★ 2026-11-25：外购件词典表（purchased_item_dict）也走基础数据 CRUD；
    #   改完词条必须让解析进程内的 _DICT 立即重载，不能等重启。
    try:
        from backend import cad_hardware_rules as _hr
        _hr.reload_dict_from_db()
    except Exception:                                            # noqa: BLE001
        pass


def _sync_wrote_rows(out):
    """ERP 同步是否**真的落库改了行**（决定要不要刷引擎缓存）。

    ★ 2026-11-07 架构审计 G4：旧 unit_sync 的判据是 `ok and stats.inserted`，三个漏洞：
      ① force=True 覆盖同名别名的代号时 inserted=0、updated>0 → 单位「名称→编号」映射
        已经变了却不刷缓存，算价继续拿旧换算（材料费静默偏差，重启才恢复）；
      ② dry_run=True 也会统计 inserted/updated → 什么都没写却把整组缓存清掉；
      ③ 部分行失败时 ok=False，但事务里已成功的行照样提交了 → 同样该刷。
    判据只看「非预览 + 确有 insert/update」，不看 ok（ok 只代表有没有报错）。
    """
    if not isinstance(out, dict) or out.get("dry_run"):
        return False
    st = out.get("stats") or {}
    if not isinstance(st, dict):
        return False
    try:
        return (int(st.get("inserted") or 0) + int(st.get("updated") or 0)) > 0
    except (TypeError, ValueError):
        return False


def _after_erp_sync(out):
    """同步真改了行 → 让所有依赖这些主数据的进程内缓存立刻失效。

    覆盖四张被 ERP 同步写入、且被缓存消费的表：
      unit_alias     → _UNIT_ALIAS / 编号化别名缓存（换算口径）
      routing_detail → reload_ref_data 的工序别名 + 路线价
      app_process    → ERP 对应校验的工序代号映射
      app_material   → biz_erp_autocode 的分类编号索引（TTL 120s；取号挂错类别
                       会在数夫建出错货品，而 ERP 没有删除口 → 永久残留）
    宁可多刷一次（相对 7.5 万行的同步本身可忽略），不可漏刷造成静默错价/错号。
    """
    if not _sync_wrote_rows(out):
        return
    _refresh_engine_caches()
    try:
        from business_logic.biz_erp_autocode import invalidate_sort_index
        invalidate_sort_index()
    except Exception:                                            # noqa: BLE001
        pass


def _table_mutate(run, err_prefix):
    """table_upsert() / table_delete() 共用的「执行 + 错误翻译」（2026-10-15 本文件内部结构优化·去重）。

    把通用表写操作的异常统一翻译成 HTTP 状态码，避免两处逐字重复：
      · `KeyError`   → **404**（未知表：TABLE_META 里没有这张表）
      · `ValueError` → **400**（缺主键 / 数字非法 / 主键不全 —— 是用户输入问题，不是服务器错）
      · 其他异常     → **500**（前缀由调用方给：`写库失败` / `删除失败`）
    传入 `run` 为「无参 callable」，故主键组装等前置步骤也一并落在同一套错误翻译内（与内联 try 行为一致）。
    """
    try:
        return run()
    except KeyError as e:                                        # 未知表
        raise HTTPException(404, str(e))
    except ValueError as e:                                      # 缺主键 / 数字非法 → 400
        raise HTTPException(400, str(e))
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"{err_prefix}：{type(e).__name__}: {e}")


def _table_pk(body, request):
    """DELETE 的主键：优先取 JSON 体；也允许用同名 query 参数（前端 DELETE 走 query，最简洁）。"""
    key = dict(body or {})
    key.update({k: v for k, v in request.query_params.items()})
    return key


def table_meta():
    return ti.meta_list()


# ---------- ERP 编码映射 / 补齐（2026-10-21）----------
# 口径：match_key = 设计图纸上的物料编码（BOM 用它匹配）；material_code = ERP 物料编码。
# 所有写操作都先 dry-run 预览差异，前端确认后再 apply；同步只读 ERP 源，绝不回写 ERP。
from business_logic import biz_erp_fill as _erp


def _erp_call(fn, *args, **kwargs):
    """统一错误翻译：用户输入问题 → 400；其余 → 500（带异常类型，便于排障）。"""
    try:
        return fn(*args, **kwargs)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except HTTPException:
        raise
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"ERP 操作失败：{type(e).__name__}: {e}")


# ---------- ERP 路由（已搬入 erp_router.py，采用委托模式） ----------
# 以下路由已搬入 erp_router.py，此处删除旧实现：
# - /api/erp/status
# - /api/erp/test
# - /api/erp/review
# - /api/erp/push_bom/{key}
# - /api/erp/push_bor/{key}
# ... 等等


# ---------- ERP 推送路由（已搬入 erp_router.py，采用委托模式） ----------
# 以下路由已搬入 erp_router.py，此处删除旧实现：
# - /api/erp/push_bom/{key}
# - /api/erp/push_bor/{key}


def _rows_from_parts(parts, key, product_name, asms=None):
    """★ 2026-11-05 快路径：直接从已入库的解析结果 parts 构造复核树行，**不建树**。

    为什么存在：ERP 复核原本每点一次就跑 _build_tree_for（建树+材料派生，实测 3.2s）
    + build_rows（拍平 1.5s）+ sort_index（读 goods_sort 220 行 + app_material 75236 行
    全表建索引 1.1s）→ 6.6s 才出结果。但复核只是**筛选展示已入库的 BOM**：部件、
    分类编号、工序、用量本来就在 parts 里（本例 39/39 行已带 sort_code，全表100%），
    一条都不用重算。实测本函数 <50ms。

    树形层级只用 parts 自带的 parent/category 推，不依赖 build_tree 的合成节点：
      L1 项目 = 文件名
      L2 产品 = product_name 命中的顶层部件（parts 里的真实行，带自己的 sort_code）
      L3 部件 = 其余顶层部件且**有子件**（category='其他'的柜体/抽屉组件）
      L3 部件 = 其余顶层部件且无子件（板件/五金/外购）
      L4 材料 = category='材料' 的行（封边条/水性漆），挂宿主下面
    工序行从 procs/processes 派生，挂宿主下面一层。

    ★ 2026-11-05（用户实报「部件是俩个，进到erp复核就成了0个了」）：部件有两种入库形态：
        A. 内嵌在 parts_json（category='其他' 且有子件的柜体/抽屉行，如无锡混油柜单）——
           上面口径直接判得出；
        B. 只存 assemblies_json（如 S9030-T三视图 / B12217 三视图-Gcon），parts 的 parent
           指向**部件图号** → 上面口径一条都判不出，部件卡页恒 0。
      asms 参数就是形态 B 的部件表（_normalize_record 的第二返回值）：每个部件发一条
      node_type='assembly'、part_idx=None 的树行（身份用 tree|… 树路径，取号/绑定走
      erp_bom_link），子件按 parent∈{部件名, 部件图号} 挂到部件下（含嵌套子部件）。
      形态 A 的记录 assemblies_json 为空 → 本逻辑零影响（不改一行旧行为）。

    行字段与 build_rows 同构（另带 part_idx 供 match_part/persist 精确定位），
    _erp_review_payload 后半段（match_part / annotate_tree / summary）原样可吃。
    """
    import re as _re
    from backend.bom_master_data import clean_material_name as _cmn

    # ★ 2026-11-06：工序行要带上「ERP 工序代号 proc_code / ERP 制程代号 mr_code」，
    #   ★ 2026-11-27 收敛：映射只在 backend.bom_process.proc_code_map() 建一次
    #   （routing_detail 全局模板行优先 → craft_rules.process_codes 覆盖 → 默认兜底，带 TTL 缓存），
    #   本处只做 tuple 适配，禁止再在这里写 SQL。查不到就空串，前端据此显示「未对应」。
    from backend.bom_process import proc_code_map as _pcm_fn
    proc_code_map = {_k: (str(_v.get("proc_code") or ""), str(_v.get("mr_code") or ""))
                     for _k, _v in (_pcm_fn() or {}).items()}

    # ★ 2026-11-23 用户实报「工序代号/制程代号出现空」：routing_detail 里没有
    #   排钻、下料这类工序（同名工序还可能有两套码）。统一规则里配置的
    #   process.process_codes 必须能兜底并覆盖表映射；这里统一合并一次。
    try:
        from business_logic import bom_rules as _br_pc
        for _cr in (_br_pc.load_rules().get("craft_rules") or []):
            _pcodes = ((_cr.get("process") or {}).get("process_codes") or {})
            for _pn, _cv in _pcodes.items():
                _pn = str(_pn or "").strip()
                if not _pn or not isinstance(_cv, dict):
                    continue
                _mr = str(_cv.get("mr_code") or "").strip()
                _op = str(_cv.get("proc_code") or "").strip()
                if _mr or _op:
                    proc_code_map[_pn] = (_op, _mr)
        for _pn, _cv in _br_pc.default_process_code_map().items():
            proc_code_map.setdefault(_pn, (_cv["proc_code"], _cv["mr_code"]))
    except Exception:                                                      # noqa: BLE001
        pass

    def _s(v, n):
        t = "" if v is None else str(v)
        return t[:n]

    def _f(v):
        if v is None or str(v).strip() == "":
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def _procs_of(p):
        out = []
        for k in ("procs", "processes"):
            val = p.get(k)
            if isinstance(val, list):
                for x in val:
                    nm = x.get("name") if isinstance(x, dict) else x
                    tm = x.get("times") if isinstance(x, dict) else 1
                    if nm and str(nm).strip():
                        out.append((str(nm).strip(), _f(tm) or 1.0))
            elif isinstance(val, str) and val.strip():
                for seg in _re.split(r"[、,，/|;；·]+", val):
                    if seg.strip():
                        out.append((seg.strip(), 1.0))
        seen, ded = set(), []
        for nm, tm in out:
            if nm in seen:
                continue
            seen.add(nm)
            ded.append((nm, tm))
        return ded

    parts = list(parts or [])
    pname = str(product_name or "").strip()
    is_mat = [str(p.get("category") or "").strip() == "材料" for p in parts]
    # 有子件的名字 → 判「部件」用（材料行挂在宿主下，宿主名即 parent）
    has_child = set()
    for p in parts:
        par = str(p.get("parent") or "").strip()
        if par:
            has_child.add(par)

    rows = []

    # ★ 2026-11-06 口径统一（用户口径「共用一套生成 fid，材料得匹配 material_master，
    #   没有在触发新增 fid」）：复核树的 fid 也走物料主档，不再 bt._new_fid() 乱生成。
    #   本图已用集合 + 行序号 → 同物料多行自动加 #seq 后缀，保证唯一索引不撞。
    _used_fids = set()

    def _fid_of(p):
        try:
            from common.material_fid import fid_index
            return fid_index().fid_for_tree_row(
                {"name": p.get("name"), "part_no": p.get("part_no"),
                 "material": p.get("material") or p.get("part_type"),
                 "part_type": p.get("part_type"),
                 "category": p.get("category"),
                 # 同名多规格要靠 spec 破歧义（多层板 *3/*5/*9 是不同物料）
                 "spec": p.get("spec") or p.get("spec_note"),
                 "usage_unit": p.get("usage_unit"),
                 "make_type": p.get("make_type"),
                 # 复核树里部件/材料身份由 goods_type 承接（这里 p 是 parts 行，无此列）
                 "goods_type": p.get("goods_type"),
                 "erp_material_code": p.get("erp_material_code")},
                seq=len(rows), used=_used_fids)
        except Exception:                                        # noqa: BLE001
            return bt._new_fid()

    def _mk(i, level, tab, ntype, parent, src=None):
        # src：assemblies_json 里的部件行（parts 里没有对应行 → part_idx=None）
        p = src if src is not None else (parts[i] if i is not None else {})
        rows.append({
            "level": level, "node_type": ntype, "tab": tab, "parent": _s(parent, 255),
            "part_no": _s(p.get("part_no"), 64), "name": _s(p.get("name"), 255),
            "spec": _s(p.get("spec"), 255),
            "part_type": _s(p.get("part_type"), 64),
            "material": _s(_cmn(p.get("material") or ""), 64),
            "shape": _s(p.get("shape"), 64), "make_type": _s(p.get("make_type"), 16),
            "qty": _f(p.get("qty")),
            "net_kg": _f(p.get("w_net")), "gross_kg": _f(p.get("w_gross")),
            "usage": _f(p.get("usage")), "usage_unit": _s(p.get("usage_unit"), 16),
            # ★ 2026-11-23 金额口径收口：这三列进 bom_tree 的 DECIMAL(18,2)，必须与
            #   biz_bom_sheet_export / biz_cost_quote 用同一个 money2（Decimal HALF_UP），
            #   否则同一张图走两条落库路径能差 1 分（口径来源：biz_cost_quote._money）。
            "mat_cost": _money2(float(p.get("mat") or 0)),
            "labor_cost": _money2(float(p.get("labor") or 0)),
            # 小计 = 已舍到分的两分项之和（表内加减必须对得上，同 biz_cost_quote）
            "subtotal": _money2(_money2(float(p.get("mat") or 0))
                                + _money2(float(p.get("labor") or 0))),
            "formula": _s(p.get("formula"), 500),
            "tech_requirement": "；".join(
                str(x).strip() for x in (p.get("tech_requirements") or []) if str(x).strip())[:1000],
            "process_requirement": "；".join(
                str(x).strip() for x in (p.get("process_requirements") or []) if str(x).strip())[:1000],
            "proc_name": "", "proc_times": None, "proc_price": None, "proc_hours": None,
            # ★ 2026-11-06：fid 走物料主档（同图重复物料带 #seq 后缀）
            "fid": _fid_of(p),
            "sort_code": _s(p.get("sort_code"), 32),
            # ★ 精确定位：parts 下标（match_part / persist_codes 写库都用它，
            #   不再靠 (part_no|spec) 反查——空 part_no 的行会撞键）
            "part_idx": i,
        })

    def _mk_proc(host_row, pname_, times):
        # ★ 2026-11-06：工序行是宿主的行级派生 —— fid 沿用宿主物料 fid 并加 #seq
        #   后缀（宿主已占纯 fid → fid_for_tree_row 自动加后缀），能顺着前缀找回宿主。
        # ★ 2026-11-06：按工序名查 routing_detail 带出 ERP 工序代号/制程代号，
        #   ERP 复核页工序卡页直接显示这两列，并据此判「已对应/未对应」。
        _pc, _mc = proc_code_map.get(str(pname_).strip(), ("", ""))
        rows.append({
            "level": int(host_row.get("level") or 1) + 1, "node_type": "process",
            "parent": host_row.get("name") or "",
            "part_no": host_row.get("part_no") or "", "name": host_row.get("name") or "",
            "spec": "", "part_type": "", "material": "", "shape": "", "qty": None,
            "net_kg": None, "gross_kg": None, "usage": None, "usage_unit": "",
            "mat_cost": None, "labor_cost": None, "subtotal": None, "formula": "",
            "tech_requirement": "", "process_requirement": "",
            "proc_name": str(pname_)[:128], "proc_times": times,
            "proc_price": None, "proc_hours": None,
            "erp_op_code": _pc[:64], "erp_mr_code": _mc[:64],
            "fid": _fid_of(host_row), "sort_code": "", "part_idx": None,
        })

    def _mk_bare(level, ntype, parent_nm, name):
        # ★ 2026-11-06：合成产品行 qty=1（一套），否则 ERP 复核弹窗用量列空着；
        #   项目行不需要数量，保持 None。
        rows.append({
            "level": level, "node_type": ntype, "tab": ntype,
            "parent": _s(parent_nm, 255),
            "part_no": "", "name": _s(name, 255), "spec": "", "part_type": "",
            "material": "", "shape": "", "make_type": "",
            "qty": 1 if ntype == "product" else None,
            "net_kg": None, "gross_kg": None, "usage": None, "usage_unit": "",
            "mat_cost": None, "labor_cost": None, "subtotal": None, "formula": "",
            "tech_requirement": "", "process_requirement": "",
            "proc_name": "", "proc_times": None, "proc_price": None, "proc_hours": None,
            # ★ 2026-11-06：项目行（=文件名）/ 合成产品行不是物料，物料主档判不出
            #   → 保留随机 fid（唯一非空即可，不参与物料对齐）。
            "fid": bt._new_fid(), "sort_code": "", "part_idx": None,
        })

    # ---- L1 项目行 = 文件名（前端「全部」页的树根；无货品，不参与对应/取号）----
    _mk_bare(1, "project", "", key)

    # ---- 顶层部件（parent 空的非材料行）----
    top_idx = [i for i, p in enumerate(parts)
               if not is_mat[i] and not str(p.get("parent") or "").strip()]
    prod_i = None
    for i in top_idx:
        if pname and str(parts[i].get("name") or "").strip() == pname:
            prod_i = i
            break
    # 产品行：product_name 命中的那行（拿它自己的 sort_code / spec / qty）；
    #   没有同名行就合成一个空产品行（仍不给分类，判不出仍交人工，绝不瞎填）
    if prod_i is not None:
        _mk(prod_i, 2, "product", "product", key)
    else:
        _mk_bare(2, "product", key, pname or key)
    host_of = {}          # 宿主名 → 行（挂材料/工序用）

    def _emit(i, level, parent_nm):
        nm = str(parts[i].get("name") or "").strip()
        # ★★ 2026-11-06 修复（用户实报两次：「竖矩形焊管明明也是部件，变成了材料」
        #   /「这俩个都是部件，在erp复核里面长边矩形管被当成了材料」）。
        #   旧口径是 `tab = "assembly" if (_cat == "其他" and nm in has_child) else "material"`，
        #   注释写的是「真正的组件只有 category='其他' 且有子件的（柜体/抽屉）」——
        #   但 **cad_parse_parts 根本没有 category='其他' 这回事**：实测 001-1 (1) 的
        #   18 行里只有真原料行（PA6）带 category='材料'，其余 17 行 category 全是空串，
        #   `_cat == "其他"` 恒 False → 所有部件（含 make_type=自制 的 长边矩形管/
        #   竖矩形焊管/上层架整体框架）一律落 tab='material'。
        #   后果不止是「复核页显示错」，因为 tab 是推 ERP 建档 fGoodsType 的**唯一来源**
        #   （biz_erp_push_rows.goods_type_of 只认 tab）：这 15 个自制件在 ERP 里
        #   **已被建成 fGoodsType=2（材料）**，而材料在数夫**不能当 BOM 父阶**
        #   （「部件或可建BOM的材料无制程」）。
        #
        #   现口径与项目内既有判据对齐（三处必须同口径，改任一处先看另两处）：
        #     ① biz_bom_sheet_export.goods_type_of(ntype, category)
        #        → category=='材料' 才是 2=材料，其余 3=部件；
        #     ② bom_tree.goods_type 落库实测：node_type='part' 的 177 行是 gt=3，
        #        只有 21 行 gt=2（全是「（外购）」派生基材行）；
        #     ③ bom_tree._is_asm_row：有子件挂名下 / 装配件单位 才算「结构上的部件」。
        #   ★ 关键区分（这是 11-05 那次改错的地方）：
        #     **「构件身份」g GoodsType（材料/部件）** 与 **node_type（part/assembly）**
        #     是两件事。顶板/底板 这些板件按身份是 3=部件（用户 2026-11-06 明确口径
        #     「自制板件 / 自制门板也是 3=部件」），但它们结构上仍是部件（node_type='part'）
        #     —— 所以这里 tab 给 assembly（身份=部件），node_type 仍给 'part'（结构=部件），
        #     不再像旧代码那样把两者绑死成 `"part" if tab=="material" else "assembly"`。
        _cat = str(parts[i].get("category") or "").strip()
        if _cat == "材料":
            tab, ntype = "material", "part"
        elif _cat == "其他" and nm in has_child:
            tab, ntype = "assembly", "assembly"     # 形态 A 的真组件（柜体/抽屉）
        else:
            # 自制件/板件/外购件/五金：身份=部件(3)，结构=部件(part)
            tab, ntype = "assembly", "part"
        _mk(i, level, tab, ntype, parent_nm)
        host_of[nm] = rows[-1]
        return rows[-1]

    prod_row = rows[1]           # rows[0]=项目行, rows[1]=产品行
    _prod_nm = str(parts[prod_i].get("name") or "").strip() if prod_i is not None else ""
    _prod_par = str(parts[prod_i].get("name") or pname) if prod_i is not None else pname
    if prod_i is not None:
        host_of[_prod_nm] = prod_row

    def _emit_children(host_row, host_nm, host_no=""):
        """★ 深度优先：宿主建完立刻发它的材料行/工序行，行序与 level 一致，
        前端按 level 折树才不会把材料挂到上一个兄弟头上。
        子行匹配 parent ∈ {宿主名, 宿主图号}：形态 A 的材料行 parent=宿主名；
        形态 B（assemblies_json 部件）的材料/部件 parent=部件图号（如 S9030-T-A2）。"""
        hl = int(host_row.get("level") or 2) + 1
        keys = {str(host_nm or "").strip().upper()}
        if str(host_no or "").strip():
            keys.add(str(host_no).strip().upper())
        keys.discard("")
        for j, q in enumerate(parts):
            if not is_mat[j]:
                continue
            if str(q.get("parent") or "").strip().upper() not in keys:
                continue
            _mk(j, hl, "material", "part", host_nm)
        for j, q in enumerate(parts):
            if str(q.get("name") or "").strip() != host_nm:
                continue
            for pn, tm in _procs_of(q):
                _mk_proc(host_row, pn, tm)

    # 产品行自带的材料/工序（封边条/水性漆 挂产品名下时）
    if prod_i is not None:
        _emit_children(prod_row, _prod_nm, str(parts[prod_i].get("part_no") or "").strip())

    # ---- 形态 B：assemblies_json 的显式部件 → 部件行（part_idx=None，tree|… 身份）----
    # 去重：parts 里已有同名/同图号的「其他」部件行（形态 A）就以它为准，不重复发。
    _pasm_keys = set()
    for j, q in enumerate(parts):
        if is_mat[j]:
            continue
        if str(q.get("category") or "").strip() == "其他" \
                and str(q.get("name") or "").strip() in has_child:
            _pasm_keys.add(str(q.get("name") or "").strip().upper())
            _pasm_keys.add(str(q.get("part_no") or "").strip().upper())
    _pasm_keys.discard("")
    _asm_eff = []
    for a in (asms or []):
        _k = {str(a.get("name") or "").strip().upper(),
              str(a.get("part_no") or "").strip().upper()}
        _k.discard("")
        if _k & _pasm_keys:
            continue                        # 形态 A 的部件行已带 part_idx 发过了
        _asm_eff.append(a)
    # 部件键（名称/图号）→ 部件 dict；子件 parent 命中即挂到该部件下
    _asm_by_key = {}
    for a in _asm_eff:
        for k in (str(a.get("name") or "").strip().upper(),
                  str(a.get("part_no") or "").strip().upper()):
            if k:
                _asm_by_key[k] = a
    _asm_kids = {id(a): [] for a in _asm_eff}     # 嵌套子部件
    _part_kids = {id(a): [] for a in _asm_eff}    # 直属非材料子件
    _asm_root = []
    for a in _asm_eff:
        par = str(a.get("parent") or "").strip().upper()
        host = _asm_by_key.get(par) if par else None
        if host is not None and host is not a:
            _asm_kids[id(host)].append(a)
        else:
            _asm_root.append(a)                   # 顶层部件（parent 空/不指向部件）
    for j, q in enumerate(parts):
        par = str(q.get("parent") or "").strip().upper()
        host = _asm_by_key.get(par) if par else None
        if host is None or is_mat[j]:
            continue                              # 材料行由 _emit_children 挂
        _part_kids[id(host)].append(j)

    def _emit_asm(a, level, parent_nm):
        nm = str(a.get("name") or "").strip()
        no = str(a.get("part_no") or "").strip()
        _mk(None, level, "assembly", "assembly", parent_nm, src=a)
        row = rows[-1]                    # _mk 只 append 不返回（与 _emit 同口径）
        host_of[nm] = row
        # 深度优先：子部件 → 子部件（各自带材料/工序）→ 直属材料 → 部件自身工序
        for a2 in _asm_kids.get(id(a)) or []:
            _emit_asm(a2, level + 1, nm or no or parent_nm)
        for j in _part_kids.get(id(a)) or []:
            r = _emit(j, level + 1, nm or no or parent_nm)
            _emit_children(r, str(parts[j].get("name") or "").strip(),
                           str(parts[j].get("part_no") or "").strip())
        _emit_children(row, nm, no)
        for pn_, tm_ in _procs_of(a):
            _mk_proc(row, pn_, tm_)

    for a in _asm_root:
        _emit_asm(a, 3, _prod_par)

    for i in top_idx:
        if i == prod_i:
            continue
        row = _emit(i, 3, _prod_par)
        _emit_children(row, str(parts[i].get("name") or "").strip(),
                       str(parts[i].get("part_no") or "").strip())

    # ★★ 2026-11-06（用户实报「部件没有取过来，这个页面都是由 BOM 表数据来的，数据都丢失了」）：
    #   本图 001-1 (1) 的解析结果 parts 只有 18 条**叶子部件**，一条部件行都没有 ——
    #   它们的 parent 指向 UPPER 1上层架 / UPPER 1 / LEG 1 / LEG 2 / Bridge 1 这 5 个部件，
    #   而这 5 个部件在 parts 里没有对应行（build_tree 是从 parent 关系**现场合成**
    #   assembly 节点，落库只存叶子）。bom_tree 快照里这 5 个部件是在的（10-07 那次
    #   「BOM 保存」写进去的），所以 BOM 页有部件、复核页部件 0 —— 口径打架。
    #   旧口径只认「parts 里有行且 category='其他'」的部件 → 一条都判不出；
    #   又因为所有行都带 parent → top_idx 为空 → 18 条子件全被下面的兜底拍平挂到
    #   产品行（层级、部件、分组全丢）。
    #   修法：把「被引用但没有行」的父名**合成部件行**（与 build_tree 的 assembly 同口径），
    #   再按 parent 把子件产品挂回去。只对孤儿父生效，形态 A / 形态 B 的记录零影响。
    _emitted0 = {r.get("part_idx") for r in rows if r.get("part_idx") is not None}
    _name_up = {str(p.get("name") or "").strip().upper() for p in parts}
    _prod_up = pname.upper()
    # ★ 已由 parts 行（形态 A）或 assemblies_json（形态 B）发过的部件 —— 不能再合成一遍，
    #   否则同一份记录里同名部件会出现两次（实测 M25x25 6 个部件各出 2 遍 = 12）。
    #   ★★ 必须**名称和图号都收**：多产品文件（如 A项目图纸）里 parts 的 parent 是**图号**
    #   （FBSA2A24001-1），而 asms 的 name 是中文名（立柱板1）—— 只按名称比，图号型 parent
    #   会被判成孤儿再合成一遍 → 部件翻倍（实测 35 → 47）。
    _already_asm = set()
    for r in rows:
        if r.get("node_type") != "assembly":
            continue
        for _k in (r.get("name"), r.get("part_no")):
            _v = str(_k or "").strip().upper()
            if _v:
                _already_asm.add(_v)
    _seen_orphan, _orphan_parents = set(), []
    for _p in parts:
        if str(_p.get("category") or "").strip() == "材料":
            continue                     # 材料行的 parent 只是宿主名，不是部件
        _par = str(_p.get("parent") or "").strip()
        _pu = _par.upper()
        if not _par or _pu in _seen_orphan:
            continue
        if _pu in _name_up or _pu == _prod_up:
            continue                     # 有对应行 / 就是产品本身 → 不是孤儿
        if _pu in _already_asm:
            continue                     # 已由形态 A/B 发过 → 不重复合成
        _seen_orphan.add(_pu)
        _orphan_parents.append(_par)
    for _pnm in _orphan_parents:
        # 合成部件行：part_idx=None（parts 里没有它的行，身份走 tree|… 树路径）
        # ★ 2026-11-06：qty 默认 1（一套），否则 ERP 复核弹窗用量列空着
        _mk(None, 3, "assembly", "assembly", _prod_par,
            src={"name": _pnm, "part_no": "", "qty": 1})
        _arow = rows[-1]
        host_of[_pnm] = _arow
        # 深度优先：先子件（各自带材料/工序），再部件自己的材料
        for j, q in enumerate(parts):
            if j in _emitted0 or is_mat[j]:
                continue
            if str(q.get("parent") or "").strip().upper() != _pnm.upper():
                continue
            _r = _emit(j, 4, _pnm)
            _emitted0.add(j)
            _emit_children(_r, str(q.get("name") or "").strip(),
                           str(q.get("part_no") or "").strip())
        _emit_children(_arow, _pnm, "")

    # ★ 兜底：宿主断链的行（parent 指向的名字不在树里 / 非材料却带了 parent）
    #   不能就这么丢了 —— 统一挂到产品行下面，材料不少一行，用量/成本也还在。
    _emitted = {r.get("part_idx") for r in rows if r.get("part_idx") is not None}
    for j, q in enumerate(parts):
        if j in _emitted:
            continue
        if is_mat[j]:
            _mk(j, 3, "material", "part",
                str(q.get("parent") or "").strip() or pname)
        else:
            _emit(j, 3, pname)
    return rows


def _re_base_name(nm, part_no=""):
    """树行显示名 → 基名：剥掉 build_tree 拼在尾部的「(件号)」与「（外购）/（自制）」。

    `bom_tree._disp_name` 的显示名是 `名称(件号)` / `名称(件号)（外购）`，
    而历史 erp_bom_link 里存的是图纸原始名（`柜体`）—— 做绑定兜底匹配时两边要能对齐。

    ★ 只剥**这一行自己的件号**（传入 part_no 精确比对），不按正则乱剥尾部括号：
      `套筒(LM6)` 里 LM6 是件号该剥，但 `clip(Spring)` 里 Spring 是**名字的一部分**
      不能剥 —— 光看字符串分不出这两种，只有拿该行的 part_no 才能判准。
      没给 part_no 时只剥（外购）/（自制）标记，括号一律不动（宁可不匹配，不错配）。
    """
    s = str(nm or "").strip()
    for _tag in ("（外购）", "（自制）", "(外购)", "(自制)"):
        if s.endswith(_tag):
            s = s[:-len(_tag)].rstrip()
            break
    pn = str(part_no or "").strip()
    if pn and pn != s:
        for _suf in ("(%s)" % pn, "（%s）" % pn):
            if s.endswith(_suf) and len(s) > len(_suf):
                s = s[:-len(_suf)].rstrip()
                break
    return s.strip()


def _material_identity(r):
    """复核行 → **物料身份键**（判「是不是同一个货品」）。

    ★ 2026-11-07（用户数据实证「同图号部件取了 3 个不同编码」）：
      ERP 的口径是「同一货品只能有一个品号，数量由 BOM 的 qty 表达」。
      一张图里 `连接板`（图号 FBSA2A24001-3-1）出现在 3 个装配下 —— 那是**同一货品
      的 3 个引用位置**，不是 3 个货品。实测这 3 条被取了 02000013 / 02000026 /
      02000005 三个号，在数夫建了 3 个重复档案（无删除口，永久残留）。
      所以取号前必须按本函数判出的身份去重：一个身份只取一个号，再写回所有实例。

    判定（**有图号就以图号为准**）：
      · part_no 非空 → ("p", 图号大写, 基名大写)
        图号是部件的设计标识，同图号即同部件；基名只为防「同图号不同图」串档。
      · part_no 为空 → ("n", 基名大写, 规格大写)
        没有图号时（外购标准件/派生材料）只能靠 名称+规格 区分
        —— 规格必须参与：`多层板 2440*1220*9` 和 `*18` 是不同物料。

    返回 ""＝判不出身份（不参与去重，按行各自取号，宁可多问一次也不乱并）。
    """
    d = r or {}
    pn = str(d.get("part_no") or "").strip()
    nm = _re_base_name(str(d.get("name") or "").strip(), pn).strip()
    if pn:
        return "p|%s|%s" % (pn.upper(), nm.upper()) if nm else "p|%s|" % pn.upper()
    if not nm:
        return ""
    sp = str(d.get("spec") or d.get("spec_note") or "").strip().upper()
    return "n|%s|%s" % (nm.upper(), sp)


def _is_erp_dim_src(row):
    """复核行净尺寸是否来自 ERP 物料主档（仅用于 net_src 溯源标注，不影响取值）。"""
    try:
        from common.net_dims import is_material_row, _from_erp
        return bool(is_material_row(row) and _from_erp(row) is not None)
    except Exception:                                             # noqa: BLE001
        return False


def _rows_from_built_tree(tree, parts, key, product_name):
    """★ 2026-11-06：从 build_tree 建树结果拍平成 ERP 复核行（含派生材料行）。

    为什么存在：旧快路径 _rows_from_parts 只拍平落库 parts，跳过了 build_tree 现场
    派生的材料行（自制件耗用的 Q235 基材 / 封边条 / 漆），导致 ERP 复核「材料」卡页
    只剩落库的 PA6 一行，用户看不到自制件的派生材料（实测 001-1 (1) 图材料 16 行
    复核页只显示 1 行）。现在直接遍历建树结果，与 BOM 确认页看到的树完全同口径。
    """
    import re as _re
    from backend.bom_master_data import clean_material_name as _cmn

    rows = []
    # node_key → parts 下标（用于 match_part / 写库精确定位）
    nk2idx = {}
    for i, p in enumerate(parts):
        nk = str(p.get("node_key") or p.get("part_no") or p.get("name") or "").strip()
        if nk and nk not in nk2idx:
            nk2idx[nk] = i
    # ★★ 2026-11-06（产品行 part_idx 丢失的修复）：
    #   build_tree 的产品节点是**合成节点**（name=产品名、node_key/part_no 空），
    #   按 node_key 永远对不上 parts 行 → 旧快路径「产品行 = parts 里同名那行」
    #   的 part_idx 没了，连带 sort_code/spec 也回填不到（见下面 _src 回落）。
    #   这里补一张 名称 → 顶层 parts 下标 的映射（只认 parent 空的顶层行，
    #   避免把同名的子件错配成产品）。唯一命中才用，同名多行不猜。
    _prod2idx, _dup = {}, set()
    for i, p in enumerate(parts):
        if str(p.get("parent") or "").strip():
            continue
        _nm = str(p.get("name") or "").strip().upper()
        if _nm:
            if _nm in _prod2idx:
                _dup.add(_nm)
            else:
                _prod2idx[_nm] = i
    for _nm in _dup:
        _prod2idx.pop(_nm, None)
    _used_fids = set()

    def _fid_of(nd):
        try:
            from common.material_fid import fid_index
            return fid_index().fid_for_tree_row(
                {"name": nd.get("name"), "part_no": nd.get("part_no"),
                 "material": nd.get("material"),
                 "part_type": nd.get("part_type"),
                 "category": nd.get("category"),
                 "spec": nd.get("spec"),
                 "usage_unit": nd.get("usage_unit"),
                 "make_type": nd.get("make_type"),
                 "erp_material_code": nd.get("erp_material_code")},
                seq=len(rows), used=_used_fids)
        except Exception:
            import uuid as _uuid
            return _uuid.uuid4().hex[:16]

    def _procs_of_node(nd):
        out = []
        for k in ("procs", "processes"):
            val = nd.get(k)
            if isinstance(val, list):
                for x in val:
                    nm = x.get("name") if isinstance(x, dict) else x
                    tm = x.get("times") if isinstance(x, dict) else 1
                    if nm and str(nm).strip():
                        out.append((str(nm).strip(), float(tm) if tm else 1.0))
            elif isinstance(val, str) and val.strip():
                for seg in _re.split(r"[、,，/|;；·]+", val):
                    if seg.strip():
                        out.append((seg.strip(), 1.0))
        seen, ded = set(), []
        for nm, tm in out:
            if nm in seen:
                continue
            seen.add(nm); ded.append((nm, tm))
        return ded

    # 工序代号映射（与 _rows_from_parts 同口径；★ 2026-11-27 统一走 bom_process.proc_code_map，
    # 顺带修掉旧写法的连接泄漏：with connect() 里面又 new 了一个连接）
    from backend.bom_process import proc_code_map as _pcm_fn2
    proc_code_map = {_k: (str(_v.get("proc_code") or ""), str(_v.get("mr_code") or ""))
                     for _k, _v in (_pcm_fn2() or {}).items()}

    # ★ 2026-11-06：bom_tree id 映射（level_path → id），取号后按 id 更新 erp_code
    bt_id_map = {}
    try:
        from common.master_crud import engine as _bt_eng
        from sqlalchemy import text as _bt_txt
        with _bt_eng().connect() as _bc:
            for _r in _bc.execute(_bt_txt(
                    "SELECT id, level_path FROM bom_tree WHERE pdf_name=:k AND level_path<>''"
            ), {"k": key}).mappings().all():
                _lp = str(_r.get("level_path") or "").strip()
                if _lp:
                    bt_id_map[_lp] = _r.get("id")
    except Exception:
        bt_id_map = {}

    def _walk(nd, level, parent_nm):
        ntype = str(nd.get("type") or "")
        cat = str(nd.get("category") or "").strip()
        # tab 判定（与 _rows_from_parts 同口径）
        if ntype == "project":
            tab = "project"
        elif ntype == "product":
            tab = "product"
        elif cat == "材料":
            tab = "material"
        elif ntype == "assembly":
            tab = "assembly"
        else:
            # part 部件：自制件/板件/外购件 → 身份=部件(3)，结构=part
            tab = "assembly"
        nk = str(nd.get("node_key") or "").strip()
        pidx = nk2idx.get(nk)
        nm = str(nd.get("name") or "").strip()
        # ★ 2026-11-06：合成产品节点（node_key 空）按产品名回落到顶层 parts 行
        #   （唯一命中才用；同名多行不猜 → 保持 part_idx=None 交人工）。见上面
        #   _prod2idx 的注释：没有这一步，产品行的 part_idx/sort_code 会全丢。
        if pidx is None and ntype == "product" and not nk:
            pidx = _prod2idx.get(nm.upper())
        _mat = str(nd.get("material") or "").strip()
        # ★★ 2026-11-06 修复（build_tree 不透传图纸行上的分类编号/构件类型）：
        #   实测 001-1 (1)：parts 20 行里 18 行带 sort_code、18 行带 part_type，
        #   但 build_tree 出来的 39 个节点 **sort_code 0/39、part_type 0/39**。
        #   后果两条：
        #     ① 复核载荷 86 行 sort_code 全空 → 每行都落 _erp_review_payload 的
        #        「真缺分类」兜底去调 sort_index()（goods_sort 220 行 + app_material
        #        7.5万行全表建索引），接口实测 0.24s → 2.69s；
        #     ② 兜底是按名称/关键词猜分类，会让取号拿到与图纸不同的分类编号
        #        （用户口径「分类编号以图纸为准」，绝不能用推断值顶掉真实值）。
        #   有 part_idx 的行直接按图纸行回填（只填空值，nd 自带的不覆盖）。
        _src = parts[pidx] if pidx is not None else {}
        # ★ 2026-11-07 净长/净宽/净高：默认原样透传图纸行落库值（解析时已按
        #   common/net_dims 定值）。
        # ★ 2026-11-23 用户口径「材料只能取物料库尺寸」：材料行在读时也重算一次，
        #   防止存量库还留着从宿主板件继承的 1450×280×20；自制件仍原样透传，保留人工改值。
        _nl, _nw, _nh, _nsrc = (_src.get("net_l"), _src.get("net_w"),
                                _src.get("net_h"), str(_src.get("net_src") or ""))
        try:
            from common.net_dims import is_material_row as _is_mat, net_dims_with_source as _nd_src
            _probe = dict(_src or {})
            _probe.update({k: v for k, v in nd.items() if v not in (None, "")})
            _probe["category"] = cat or _probe.get("category")
            if _is_mat(_probe):
                _dims, _nsrc = _nd_src(_probe)
                _nl, _nw, _nh = _dims
        except Exception:                                        # noqa: BLE001  # silent-by-design: 读时重算失败就保留落库值，不阻断复核页
            pass
        rows.append({
            "level": level,
            "node_type": "process" if False else (ntype if ntype in ("project", "product", "assembly") else "part"),
            "tab": tab, "parent": parent_nm[:255],
            "part_no": str(nd.get("part_no") or nd.get("drawing_no") or "")[:64],
            "name": nm[:255],
            "spec": (str(nd.get("spec") or "")
                     or str(_src.get("spec") or ""))[:255],
            # ★ 2026-11-06：part_type / sort_code 同样回落图纸行（见上 _src 注释）
            "part_type": (str(nd.get("part_type") or "")
                          or str(_src.get("part_type") or ""))[:64],
            "material": _cmn(_mat)[:64],
            "shape": str(nd.get("shape") or "")[:64],
            "make_type": str(nd.get("make_type") or "")[:16],
            "qty": nd.get("qty"),
            "net_kg": nd.get("w_net"), "gross_kg": nd.get("w_gross"),
            # ★ 非材料/工序行 usage 空时兜底 qty、单位=个（与 BOM 确认页同口径）
            "usage": (nd.get("usage") if nd.get("usage") not in (None, 0)
                      else (nd.get("qty") if cat != "材料" else nd.get("usage"))),
            "usage_unit": (str(nd.get("usage_unit") or "")[:16]
                           or ("个" if cat != "材料" else "")),
            # ★ 2026-11-23 金额口径收口（同 _mk 处注释）：金额列走 money2
            "mat_cost": _money2(float(nd.get("mat") or 0)),
            "labor_cost": _money2(float(nd.get("labor") or 0)),
            # 小计 = 已舍到分的两分项之和（同 _mk 处口径）
            "subtotal": _money2(_money2(float(nd.get("mat") or 0))
                                + _money2(float(nd.get("labor") or 0))),
            "formula": str(nd.get("formula") or "")[:500],
            "tech_requirement": str(nd.get("tech_requirement") or "")[:1000],
            "process_requirement": str(nd.get("process_requirement") or "")[:1000],
            "proc_name": "", "proc_times": None, "proc_price": None, "proc_hours": None,
            "erp_op_code": "", "erp_mr_code": "",
            "erp_material_code": str(nd.get("erp_material_code") or "")[:64],
            "fid": _fid_of(nd),
            "sort_code": (str(nd.get("sort_code") or "")
                          or str(_src.get("sort_code") or ""))[:32],
            "part_idx": pidx,
            "bt_id": bt_id_map.get(str(nd.get("level_path") or "").strip()),
            # ★ 2026-11-07 净长/净宽/净高：**原样透传图纸行落库值**（解析时已按
            #   common/net_dims 定值，外购材料来自 ERP 主档）。不在这里重算 ——
            #   重算会把人工改过的值冲掉，且建树节点上根本没有 net_* 键。
            "net_l": _nl, "net_w": _nw,
            "net_h": _nh, "net_src": _nsrc,
        })
        # 工序行：挂在宿主下面一层
        for pn, tm in _procs_of_node(nd):
            _pc, _mc = proc_code_map.get(pn, ("", ""))
            rows.append({
                "level": level + 1, "node_type": "process", "tab": "process",
                "parent": nm,
                "part_no": str(nd.get("part_no") or "")[:64],
                "name": nm[:255], "spec": "", "part_type": "", "material": "",
                "shape": "", "make_type": "", "qty": None,
                "net_kg": None, "gross_kg": None, "usage": None, "usage_unit": "",
                "mat_cost": None, "labor_cost": None, "subtotal": None, "formula": "",
                "tech_requirement": "", "process_requirement": "",
                "proc_name": pn[:128], "proc_times": tm,
                "proc_price": None, "proc_hours": None,
                "erp_op_code": _pc[:64], "erp_mr_code": _mc[:64],
                "fid": _fid_of(nd), "sort_code": "", "part_idx": None,
            })
        # 递归 children
        for ch in (nd.get("children") or []):
            _walk(ch, level + 1, nm)

    _walk(tree, 1, "")
    return rows


def _erp_reason_text(status):
    """树形复核里每行的缺编码原因文案（与 biz_erp_fill.check_bom 口径一致）。

    ★ 2026-11-08 P0 修复：重构时本函数被误删，但 _erp_review_payload 里
      4 处调用还在 → 每次打开复核页都抛 NameError，被外层 except 包成
      「ERP 匹配失败：name '_erp_reason_text' is not defined」，整页空白。
    """
    return {
        "manual_missing": "人工锁定的 ERP 编码在物料库中不存在",
        "ambiguous": "名称在物料库命中多条，需人工绑定",
        "not_found": "图纸编码与名称均未命中物料库",
        "no_erp_code": "已匹配到物料行，但该行缺 ERP 编码",
        # 自动取号的中间态（不是失败）：号已拿到并锁进绑定表，
        # 但数夫物料库要等建档才查得到 → 界面显示「已取号·待建档」而非红灯。
        "autocode": "已自动取号，等 ERP 建档后物料库才查得到",
    }.get(status, "")


# ---------- ERP 复核载荷分段计时（2026-11-16） ----------
# 用户实报「ERP 核对打开太慢」。复核是**打开即实时**跑：建树 + 读 7.5 万行物料库 +
# 逐件匹配 + 实时查 fOthWhere，四段都可能成为大头，靠猜没法优化。这里按段打累计
# 耗时到 stdout（与 cad_geometry 的 [cad·计时] 同一套做法），现场日志即证据。
_ERP_T = [None]


def _erp_t(mark):
    import time as _t
    now = _t.time()
    base = _ERP_T[0] or now
    print("[erp·计时] %-18s 累计 %.2fs" % (mark, now - base), flush=True)


def _review_rows_from_bom_tree(key, parts):
    """ERP 复核快路径：直接读已入库的 `bom_tree`，不再 build_tree / build_rows 重算。

    2026-11-24 用户实报「点复核 ERP 要等很久，按道理就是加载已有界面」：
    旧实现每次打开都 `build_tree`（首次要等 UnitDB 去 ERP 拉全量单位换算，约 24s）
    + `bt.build_rows`（约 7s）+ `_rows_from_built_tree`（约 5s），数据明明已在
    bom_tree 里却全部重算一遍。

    这里把 bom_tree 行还原成复核行：
      · 过滤 `proc_name=外购·无加工` 的工序行（与 _rows_from_built_tree 同口径，
        69→60；其它行逐字段与旧载荷一致）；
      · part_idx 按「parent + 去（外购）/件号后缀的基名」对齐当前 parts，
        材料行（刨花板/封边条）因此能精确拿到下标，不会全部撞到第一行；
      · 分类编号、五金 qty/usage、净尺寸用当前 parts 覆盖树快照里的旧值；
      · bom_tree 比 cad_parse_parts 旧时返回 None，调用方自动回退重建。
    """
    try:
        loaded = bt.load_tree(key) or {}
        rows = list(loaded.get("rows") or [])
        if len(rows) < 10:
            return None
        # —— 新鲜度：bom_tree 的 updated_at 不能早于 cad_parse_parts ——
        try:
            from sqlalchemy import text as _txt
            with m._erp_engine().connect() as _c:
                _pmax = _c.execute(_txt(
                    "SELECT MAX(updated_at) FROM cad_parse_parts WHERE pdf_name=:k"),
                    {"k": key}).scalar()
            _tmax = max((r.get("updated_at") for r in rows if r.get("updated_at")),
                        default=None)
            if _pmax and _tmax and _tmax < _pmax:
                return None
        except Exception:                                          # noqa: BLE001
            pass                                                   # 查不了新鲜度就按树可用

        def _base(p):
            return _re_base_name(p.get("name"), p.get("part_no"))

        # ★ 2026-11-28：快照行不带 id（bt.load_tree 的 COLS 只读业务列），
        #   但取号回写 bom_tree.erp_code 必须按 id 定位。这里按 level_path
        #   补一次映射，否则取号只写 erp_bom_link，bom_tree 里仍留着旧的
        #   占位号（实测五金配件 erp_code 还是 wjpj，页面/导出两边不一致）。
        bt_id_map = {}
        try:
            from common.master_crud import engine as _bt_eng
            from sqlalchemy import text as _bt_txt
            with _bt_eng().connect() as _bc:
                for _r0 in _bc.execute(_bt_txt(
                        "SELECT id, level_path FROM bom_tree WHERE pdf_name=:k "
                        "AND ISNULL(level_path,'')<>''"), {"k": key}).mappings().all():
                    _lp0 = str(_r0.get("level_path") or "").strip()
                    if _lp0:
                        bt_id_map[_lp0] = _r0.get("id")
        except Exception:                                          # noqa: BLE001
            bt_id_map = {}

        by_parent_base, by_base, by_part_no = {}, {}, {}
        for _i, _p in enumerate(parts or []):
            _b = _base(_p)
            _par = str(_p.get("parent") or "").strip()
            _pn = str(_p.get("part_no") or "").strip()
            if _pn:
                by_part_no.setdefault(_pn, []).append(_i)
            if not _b:
                continue
            by_base.setdefault(_b, []).append(_i)
            if _par:
                by_parent_base.setdefault((_par, _b), []).append(_i)

        out = []
        for r in rows:
            _nt = str(r.get("node_type") or "").strip()
            _proc = str(r.get("proc_name") or "").strip()
            if _nt == "process" and _proc == "外购·无加工":
                continue
            _par = str(r.get("parent") or "").strip()
            _b = _base(r)
            _pidx = None
            if _nt in ("part", "product"):
                # 件号是图纸内的唯一行键；外购件的 parent 是部件名，不是
                # parts.part_no，按 parent+基名永远对不上，会丢掉 sort_code。
                _pn = str(r.get("part_no") or "").strip()
                _pn_cands = by_part_no.get(_pn) or []
                if len(_pn_cands) == 1:
                    _pidx = _pn_cands[0]
                if _pidx is None:
                    _cands = by_parent_base.get((_par, _b)) or by_base.get(_b) or []
                    if len(_cands) == 1:
                        _pidx = _cands[0]
            _src = parts[_pidx] if _pidx is not None else {}
            try:
                _gt = int(r.get("goods_type") or 0)
            except (TypeError, ValueError):
                _gt = 0
            if _nt in ("project", "product", "process", "assembly"):
                _tab = _nt
            elif _nt == "part":
                _tab = "material" if _gt == 2 else "assembly"
            else:
                _tab = "material"
            nr = dict(r)
            nr["seq"] = len(out)
            nr["part_idx"] = _pidx
            nr["tab"] = _tab
            nr["bt_id"] = bt_id_map.get(str(r.get("level_path") or "").strip())
            # 分类编号以当前部件行为准（bom_tree 快照可能是旧分类）
            nr["sort_code"] = (str(_src.get("sort_code") or "").strip()
                               or str(r.get("sort_code") or "").strip())
            # 外购五金在 build_rows 里被兜底成 qty=1；复核旧载荷显示空，
            # 当前 parts 里 qty 为空时按空还原。
            if _src and _nt == "part" and _gt != 2 and _src.get("qty") is None:
                nr["qty"] = None
                nr["usage"] = None
            for _k in ("net_l", "net_w", "net_h"):
                _v = _src.get(_k)
                nr[_k] = _v if _v is not None else (0 if _gt == 2 else None)
            out.append(nr)
        return out or None
    except Exception as _e:                                        # noqa: BLE001
        print(f"[erp·复核快路径] 跳过（{type(_e).__name__}: {_e}）", flush=True)
        return None


def _fill_review_sort_codes(rows, product_name=""):
    """把 BOM 树读接口已经在用的 ERP 分类回填到复核行。

    ★ 2026-12-01（用户实报「BTT1174 一次性保存全部后仍有缺口」）：
      `bom_tree` 快照里外购件行的 sort_code 常为空，而 BOM 树接口会按
      craft_rules 重新落出 020/TY01；复核快路径直接读 bom_tree，于是
      `_erp_review_payload` 把这些外购件当成「缺分类编号」跳过，
      material_master 也拿不到分类，批量取号永远补不完。
      这里复用同一个 assign_erp_types 出口（不另写分类规则），按行身份
      把 kind 标好：外购明细行是材料，自制/装配行是部件。分类结果同时
      回写 tab，材料行交给材料通道，避免被 GoodsInter 当部件重复建档。
    """
    if not rows:
        return 0
    from business_logic.biz_erp_types import assign_erp_types
    erp_rows = []
    for r in rows:
        nt = str(r.get("node_type") or "").strip()
        if nt not in ("product", "assembly", "part"):
            continue
        if nt == "part" and (str(r.get("make_type") or "").strip() == "外购"
                             or r.get("is_material")):
            r["kind"] = "mat"
        elif nt in ("product", "assembly", "part"):
            r["kind"] = "part"
        erp_rows.append(r)
    if not erp_rows:
        return 0
    filled = assign_erp_types(erp_rows, [], product_name=product_name or "") or 0
    for r in erp_rows:
        try:
            gt = int(r.get("goods_type") or 0)
        except (TypeError, ValueError):
            gt = 0
        if gt == 2 and str(r.get("node_type") or "") in ("part", "assembly"):
            r["tab"] = "material"
            r["is_material"] = True
    return filled


def _erp_review_cache_path(key):
    """复核载荷磁盘缓存路径（按 key+数据指纹分文件，跨进程/重启仍可命中）。"""
    import hashlib, os
    try:
        from sqlalchemy import text as _txt
        with m._erp_engine().connect() as _c:
            _p = _c.execute(_txt(
                "SELECT MAX(updated_at) FROM cad_parse_parts WHERE pdf_name=:k"),
                {"k": key}).scalar()
            _t = _c.execute(_txt(
                "SELECT MAX(updated_at) FROM bom_tree WHERE pdf_name=:k"),
                {"k": key}).scalar()
            try:
                _l = _c.execute(_txt(
                    "SELECT MAX(updated_at) FROM erp_bom_link WHERE pdf_name=:k"),
                    {"k": key}).scalar()
            except Exception:                                      # noqa: BLE001
                _l = None
        _code = os.path.getmtime(__file__)
        _raw = "|".join(str(x) for x in (key, _p, _t, _l, _code))
        _h = hashlib.sha1(_raw.encode("utf-8")).hexdigest()[:24]
        _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        _dir = os.path.join(_root, ".cache", "erp_review_payload")
        os.makedirs(_dir, exist_ok=True)
        return os.path.join(_dir, _h + ".json")
    except Exception:                                              # noqa: BLE001
        return None


def _erp_review_payload(key, check_erp=True, check_categories=False):
    """ERP 复核载荷入口：只读打开态（check_erp=False）走磁盘缓存。

    用户口径「点复核就是加载已有界面」：只要 key 对应的 cad_parse_parts /
    bom_tree / erp_bom_link 没变，就直接回上次算好的整份载荷（约 60KB），
    不再每次重跑 material_index / net_dims / sort_index（合计 4–8s）。
    数据一变（updated_at 变化）哈希就变，自动重算；写库/解析后不会读到旧页面。
    """
    _cache_path = None
    if not check_erp and not check_categories:
        _cache_path = _erp_review_cache_path(key)
        if _cache_path:
            try:
                import json, os, time
                if os.path.exists(_cache_path) and time.time() - os.path.getmtime(_cache_path) < 300:
                    with open(_cache_path, encoding="utf-8") as _f:
                        _cached = json.load(_f)
                    if isinstance(_cached, dict) and _cached.get("ok"):
                        return _cached
            except Exception:                                      # noqa: BLE001
                pass
    out = _erp_review_payload_compute(
        key, check_erp=check_erp, check_categories=check_categories)
    if _cache_path:
        # compute 走回退时可能刚 bt.save_tree 刷新了 bom_tree；按最新指纹落缓存
        _cache_path = _erp_review_cache_path(key)
    if _cache_path and isinstance(out, dict) and out.get("ok"):
        try:
            import json, os, tempfile
            _dir = os.path.dirname(_cache_path)
            _fd, _tmp = tempfile.mkstemp(dir=_dir, suffix=".tmp")
            with os.fdopen(_fd, "w", encoding="utf-8") as _f:
                json.dump(out, _f, ensure_ascii=False, default=str)
            os.replace(_tmp, _cache_path)
        except Exception:                                          # noqa: BLE001
            pass
    return out


def _erp_review_payload_compute(key, check_erp=True, check_categories=False):
    """当前文件的「树形 BOM ERP 复核」载荷：层级树 + 每行 ERP 对应状态 + 取号所需字段。

    ★ 「校验 ERP」口径（2026-11-21 用户要求「只检查有没有类别」）：
      传 check_categories=True 时**不打 ERP**，只核对每行分类编号是否填了、
      且是否存在于本地 goods_sort（ERP 产品类别同步表）。
      结果逐行写 category_status/category_ok，汇总写 summary.cat_*；
      erp_pair_meta.source='category'。

    ★ 快照链路已彻底移除（用户「把快照逻辑删除」）：不复有落库快照 / localStorage
      缓存层 / X-Erp-Snap 回传。复核页**打开即实时查 ERP**（build_erp_pair_check 跑
      fOthWhere），把结果经 annotate_erp_pair 贴回每一行，返回给前端直接展示。
      显式「校验 ERP」按钮（/api/erp/review-verify）仍走 sync_guard 互斥+冷却闸门，
      避免连续点击并发打 ERP；加载（/api/erp/review-tree）每次实时查，无缓存。

    ★ 2026-11-05 快路径（用户口径「BOM 数据都在库里了，复核只是筛选」）：
      直接读已入库的解析结果 parts 构造行，**不再**跑 _build_tree_for（建树+派生 3.2s）
      / build_rows（1.5s）/ sort_index（75k 行全表 1.1s）。行上带 part_idx，
      match_part / persist_codes 按下标精确定位，不再靠 (part_no|spec) 反查撞键。
      实测 6.6s → 0.6s，且部件层级来自 parts 自带的 parent/category（不再被建树拍平）。

    ★ 2026-10-29：从路由里抽成函数 —— 「自动取号」接口要用**与界面完全同一份**行口径
    （fid、部件下标 part_idx、分类编号 sort_code、长宽高 nl/nw/nh）。两处各算一遍必然
    对不上号，写库就会张冠李戴，所以只留这一个算法出口。"""
    import time as _tm
    _ERP_T[0] = _tm.time()
    try:
        rec = m.db_load_parse(key) or {}
        _praw = rec.get("parts") or []
        if not _praw:
            raise HTTPException(404, f"「{key}」还没有解析结果，先去首页解析")
        parts, asms, _ = _normalize_record(key, rec)
        product_name = _rec_product_name(rec)
        _erp_t("①读库+归一化")
        # ★ 2026-11-24 用户口径「复核 ERP 就是加载已有界面」：
        #   先读已入库的 bom_tree（与保存修改同口径），不再每次 build_tree + build_rows。
        #   bom_tree 过期（比 cad_parse_parts 旧）时返回 None，走下面原重建路径并回写。
        tree_rows = _review_rows_from_bom_tree(key, parts)
        if tree_rows:
            _erp_t("①b已入库树快路径")
            product = {"name": product_name or key}
        else:
            # ★ 2026-11-06：直接建树后拍平（含派生材料行 Q235），不再用 _rows_from_parts
            #   拍平落库 parts（那条路看不到 build_tree 现场派生的材料行，材料卡页只剩 1 行）。
            #   derive_cache 有缓存，同图二次打开命中缓存 <0.5s。
            built_tree = m.build_tree(parts, asms, project_name=key,
                                      product_name=product_name)
            _erp_t("②建树 build_tree")
            # ★ 2026-11-06 用户口径「build_tree() 建树需要落库」：现场建出的树（含派生材料行）
            #   顺便拍平落 bom_tree 表——与 BOM 确认页「保存修改」同口径（bt.build_rows + save_tree）。
            #   这样 ERP 复核读到的树和 BOM 确认页一致，且下次打开可直接读库。
            try:
                _flat = bt.build_rows(built_tree)
                bt.save_tree(key, _flat, actor="ERP复核")
            except Exception as _save_e:                                    # noqa: BLE001
                print(f"[warn] ERP复核建树后落库失败（不阻断复核）：{type(_save_e).__name__}: {_save_e}")
            tree_rows = _rows_from_built_tree(built_tree, parts, key, product_name)
            _erp_t("③树落库+拍平")
            product = {"name": product_name or key}
    except HTTPException as e:
        return {"ok": False, "msg": e.detail if hasattr(e, "detail") else str(e)}
    except Exception as e:                                            # noqa: BLE001
        return {"ok": False, "msg": "构建层级树失败：%s" % e}
    try:
        _fill_review_sort_codes(tree_rows, product_name=product_name)
        _erp_t("①c分类回填")
    except Exception as _fse:                                         # noqa: BLE001
        print(f"[erp·分类回填] 跳过（{type(_fse).__name__}: {_fse}）", flush=True)
    try:
        idx = _erp.material_index()
        links = _erp.load_links(key)

        def _link_for_part(_i, _p):
            """按 part_idx 取绑定；行键里的 part_no 被人工改成「08门板」时，
            `_row_key(i,p)` 会算成 `21|08|08门板`，与库里的 `21|08门板|08门板`
            对不上。先按标准键取，未命中再按「行号 + 名称」唯一兜底。"""
            _lk0 = links.get(_erp._row_key(_i, _p)) or {}
            if _lk0:
                return _lk0
            _nm = str(_p.get("name") or "").strip()
            _cands = [(k2, v2) for k2, v2 in (links or {}).items()
                      if str(k2).startswith("%d|" % _i)
                      and str((v2 or {}).get("name") or "").strip() == _nm]
            return _cands[0][1] if len(_cands) == 1 else {}

        _erp_t("④物料索引+绑定")
        # ★ 2026-11-05 快路径：分类编号/长宽高直接用行内已入库的值，
        #   **不再**调 sort_index()（它会读 goods_sort 220 行 + app_material 75236 行
        #   全表建索引，实测 1.1s）。本例 39/39 行都已带 sort_code，纯属白读。
        #   spec_lwh 只做字符串拆解（无库访问），仍逐行现算以兼容规格改动。
        try:
            from business_logic import biz_erp_autocode as _ac
        except Exception:                                              # noqa: BLE001
            _ac = None
        # ★ 按 parts 下标建索引（不再按 part_no|spec 反查——空 part_no 的行会撞键，
        #   行内带 part_idx 后一一对上，写库 persist_codes 也用同一把下标）
        erp_by_idx, st = {}, {"matched": 0, "manual": 0, "ambiguous": 0,
                              "not_found": 0, "no_erp_code": 0, "manual_missing": 0,
                              "autocode": 0}
        for i, p in enumerate(parts):
            _lk = _link_for_part(i, p)
            res = _erp.match_part(p, idx, _lk)
            row = res.get("row") or {}
            code = str(row.get("material_code") or "").strip()
            status = res["status"]
            # ★ 2026-11-25（用户实报「一次性保存全部后还有 ERP 编码缺口」）：
            #   物料库把未取号的物料写成 material_code='0'（ERP 的占位值），
            #   旧逻辑按 truthy 判断成「已有编码」→ can_autocode=False，
            #   缺口处理直接跳过，页面永远补不上。这里把 '0'/'0.0' 视为空编码，
            #   并从 matched 降为 no_erp_code，让它进入正常取号/建档链路。
            _p_code = str(p.get("erp_material_code") or "").strip()
            if _p_code in ("0", "0.0") or not _is_erp_code(_p_code):
                _p_code = ""
            if code in ("0", "0.0") or not _is_erp_code(code):
                code = ""
            if str(p.get("_manual_added") or "").strip().lower() == "true":
                # 人工新增行不能从物料索引继承一个“看起来已对应”的旧号；
                # 只能信行本身保存的 erp_material_code（没有就重新取号建档）。
                code = ""
            # 用户主动清空 ERP 编号（manual_clear）：行上即使还残留着别的真号
            # 也不能当成已对应，必须重新取号建档。新增部件/材料都走这一条。
            if str(p.get("erp_match_status") or "").strip() == "manual_clear":
                _p_code, code = "", ""
            if status in ("matched", "matched_by_name", "manual") and not _p_code:
                # 占位号（DB01 / zcb…）不是 ERP 真号：必须降为“无编码”，
                # 否则 can_autocode=False，新增部件/材料永远不会触发 ERP 建档。
                status = "no_erp_code"
            # ★ 2026-11-23：推 ERP 建档并回读通过后，绑定状态落 approved（GoodsInter
            #   fcflag=1 已审核）。优先级高于 match_part 的 matched/manual_missing：
            #   即使物料库已同步到这个新号，也要把状态显示成「已审核」；否则用户
            #   只看到「已对应」，仍无法区分“ERP 真的审核过”还是“本地物料库有号”。
            if str(_lk.get("match_status") or "") == "approved" and _lk.get("material_code"):
                status = "approved"
                code = code or str(_lk.get("material_code") or "").strip()
            # ★ 2026-10-29 「已取号·待 ERP 建档」：本系统自动取到的新编码在物料库里
            #   还不存在（要等采购/库管在数夫建了档才查得到）→ match_part 会报
            #   manual_missing（红灯「编码不存在」）。这属于正常中间态，单独标 autocode，
            #   别让人以为取号失败了。判据：绑定行是取号写的（match_status=autocode）。
            elif str(_lk.get("match_status") or "") == "autocode" and _lk.get("material_code"):
                # ★ 2026-11-26：绑定状态已经是「已取号·待建档」时，即使本地物料索引
                #   刚好缓存了这个号（match_part 报 matched），也不能当成已对应。
                #   否则 needs_create 会跳过，订单 BOM 把 ERP 里不存在的号原样下发。
                status = "autocode"
                code = code or str(_lk.get("material_code") or "").strip()
            erp_by_idx[i] = {
                "status": status,
                "erp_material_code": _p_code or code,
                "suggested_code": code,
                "reason": _erp_reason_text(status),
                "reason_code": status,
                "locked": bool(_lk.get("locked")),
                # —— 2026-10-29 取号所需：部件下标（写库定位键）+ 分类编号 + 长宽高 ——
                "part_idx": i,
                "sort_code": str(p.get("sort_code") or "").strip(),
                "sort_note": str(_lk.get("note") or "") if status == "autocode" else "",
            }
            if status == "manual":
                st["manual"] += 1
            if status == "autocode":
                st["autocode"] += 1
            if status in ("matched", "matched_by_name", "manual", "approved") and code:
                st["matched"] += 1
            elif status == "ambiguous":
                st["ambiguous"] += 1
            elif status in ("not_found", "manual_missing"):
                st["not_found"] += 1
            elif status in ("matched", "matched_by_name", "manual"):
                st["no_erp_code"] += 1
        _erp_t("⑤逐件 match_part")
    except Exception as e:                                            # noqa: BLE001
        return {"ok": False, "msg": "ERP 匹配失败：%s" % e}

    # ★ 2026-11-04（用户实报「工序显示的不是工序」）：工序行的真名只存在 proc_name 里
    #   （name 沿用宿主件名），白名单漏了它 → 工序卡页只能看到宿主名。带上次数一起给前端。
    _cols = ("seq", "level", "node_type", "parent", "part_no", "name", "spec",
             "part_type", "material", "make_type", "qty", "usage", "usage_unit",
             "net_kg", "gross_kg", "proc_name", "proc_times",
             "erp_op_code", "erp_mr_code",
             # ★ 2026-11-08 净尺寸：复核载荷必须带 net_l/net_w/net_h/net_src，
             #   否则前端看不到、推 ERP 的取号也拿不到落库真值（用户口径「复核里也要有长宽高」）。
             "net_l", "net_w", "net_h", "net_src")
    # ★ 2026-11-05：fid 直接用行内现生成的（每行唯一）。旧逻辑还去 bom_tree 反查
    #   「表里已存的 fid」好让反复取号可对账，但那张表是更早一版解析的快照（本例
    #   56 行 vs 当前 39 行，部件名都对不上），反查恒不命中、白花 0.18s，去掉。
    # ★★ 2026-11-06 历史绑定兜底索引（复核实测 50 条 tree| 绑定失联）：
    #   复核树口径从 `_rows_from_parts` 换成 `build_tree` 之后，**产品节点从
    #   「图纸根一个产品」变成「按图号前缀拆出的多个产品」**（如 A项目图纸 - V1
    #   被拆成 双板立柱-左 / 双板立柱-双边 / 单板立柱 …），树路径整条变了 →
    #   历史 erp_bom_link 里的 tree|… 键在本次载荷里一条都找不到（实测旧口径
    #   33/33 命中、新口径 0/33）。行名也从「柜体」变成显示名「柜体(A-1)」。
    #   后果很重：这些行会被判成「未取号」→ 人去重复点取号，会在 ERP **新建一套
    #   重复编码**（数夫无删除口，建错永久残留，项目铁律）。
    #   所以按绑定表**已有**的 part_no / name 做二级索引兜底：树行 (图号, 基名)
    #   唯一命中原绑定时，把旧键的取号结果挂到当前行上（只读回显，不改库键）。
    #   唯一命中才用 —— 同名多行/图号重复一律不猜，宁可让用户重新确认。
    _bk_idx = {}
    for _rk2, _l2 in (links or {}).items():
        if not str(_rk2).startswith("tree|"):
            continue
        _pn2 = str((_l2 or {}).get("part_no") or "").strip()
        _nm2 = _re_base_name(str((_l2 or {}).get("name") or "").strip(), _pn2).upper()
        _pn2 = _pn2.upper()
        if _pn2 and _nm2:
            _bk_idx.setdefault((_pn2, _nm2), []).append((_rk2, _l2))
        elif _nm2:
            _bk_idx.setdefault(("", _nm2), []).append((_rk2, _l2))
    # 当前树行 → 兜底命中的旧绑定（(图号,基名) → 唯一一条才算）
    _cur_bk = {}
    _bk_used = set()
    for _ri3, _tr3 in enumerate(tree_rows):
        _pn3 = str(_tr3.get("part_no") or "").strip()
        _nm3 = _re_base_name(str(_tr3.get("name") or "").strip(), _pn3).upper()
        _pn3 = _pn3.upper()
        _cands = []
        if _pn3 and _nm3:
            _cands = _bk_idx.get((_pn3, _nm3)) or []
        if not _cands and _nm3:
            _cands = _bk_idx.get(("", _nm3)) or []
        if len(_cands) == 1 and _cands[0][0] not in _bk_used:
            _cur_bk[_ri3] = _cands[0]
            _bk_used.add(_cands[0][0])
    # 「兜底没吃下」的判定要在当前 tree_key 算完之后做（见下面 _stale_links）

    merged = []
    _anc = []          # 按 level 维护的祖先名栈 → 行路径（产品/部件行的稳定身份）
    # —— 先算每行的 卡页/树路径/tree_key 基键（合并循环里直接取用）——
    _row_tp = []
    for tr in tree_rows:
        _nt = str(tr.get("node_type") or "")
        _lv = int(tr.get("level") or 1)
        _anc = _anc[:max(0, _lv - 1)]
        while len(_anc) < _lv - 1:
            _anc.append("")
        _anc.append(str(tr.get("name") or "").strip())
        _path0 = "›".join([x for x in _anc if x])
        # ★★ 2026-11-06：卡页归属**直接读树行自带的 tab**，不再由 node_type 反推。
        #   两码已解耦（见 _emit 注释）：tab = 构件身份（材料2/部件3，直接决定 ERP
        #   fGoodsType），node_type = 结构角色（part 部件 / assembly 组件）。
        #   旧实现 `"assembly" if _nt=="assembly" else "material"` 会把
        #   「身份=部件、结构角色=part」的板件/自制件反推成材料卡页，
        #   于是复核页部件卡页恒 0、材料卡页塞满自制件 —— 用户两次实报的就是它。
        _tab0 = str(tr.get("tab") or "").strip()
        if not _tab0:                                   # 兜底：老数据没带 tab
            _tab0 = ("project" if _nt == "project" else
                     "product" if _nt == "product" else
                     "process" if _nt == "process" else
                     "assembly" if _nt == "assembly" else "material")
        _base0 = ("tree|%s|%s" % (_tab0, _path0))[:255] \
            if _tab0 in ("product", "assembly") else ""
        _row_tp.append((_tab0, _path0, _base0))
    # ★ 2026-11-05 同名兄弟去重（实测 木饰面单 有两个「二层次卧床背景」部件，图号
    #   26040272-02/-03 不同）：树路径完全相同 → tree|… 键撞车，人工绑定/取号写同一条
    #   erp_bom_link 会互相覆盖（一个号静默丢）。重复键按 图号（无图号/仍撞按序号）
    #   加 #后缀 区分；图号在库里，数据不变则键稳定。唯一键不加后缀，老绑定不受影响。
    _grp = {}
    for _ri2, (_t2, _p2, _b2) in enumerate(_row_tp):
        if _b2:
            _grp.setdefault(_b2, []).append(_ri2)
    _suf = {}
    for _b2, _ris in _grp.items():
        if len(_ris) < 2:
            continue
        _used = set()
        for _n, _ri2 in enumerate(_ris, 1):
            _pn = str(tree_rows[_ri2].get("part_no") or "").strip()
            _s2 = _pn if _pn and _pn not in _used else str(_n)
            _used.add(_s2)
            _suf[_ri2] = "#" + _s2
    for _ri, tr in enumerate(tree_rows):
        _tab, _path, _tkey = _row_tp[_ri]
        if _tkey:
            _tkey = (_tkey + _suf.get(_ri, ""))[:255]
        # ★ 2026-11-05：行内带 part_idx → 直接按下标取 match_part 结果，
        #   不再按 (part_no|spec) 反查（空 part_no 的行会撞键，一料多行也会串）
        er = erp_by_idx.get(tr.get("part_idx")) if tr.get("part_idx") is not None else None
        # ★ 2026-11-04（用户口径「产品和部件都需要参与」）：产品/部件行用「树路径」当
        #   稳定身份 —— 人工绑定与取号结果写在 erp_bom_link 的 tree|… 行上，刷新仍在。
        # ★ 2026-11-05 快路径：产品/部件行本身就是真实部件行（有 part_idx），
        #   会先从 erp_by_idx 拿到匹配结果，但那条路只认 _row_key(i,p) 的绑定、
        #   读不到 tree|… 的绑定 → 这里补一次：只要 tree_key 有绑定就用绑定覆盖，
        #   否则保留 match_part 的结果（不重复跑匹配）。
        #   （_tkey 已在循环头按行算好，含同名去重 #后缀）
        if _tkey:
            _lk = links.get(_tkey) or {}
            if not _lk and _ri in _cur_bk:
                # ★ 2026-11-06：路径变了导致旧键失联时，用 (图号,基名) 唯一命中的旧绑定
                #   兜底回显（见上面 _bk_idx 注释）。只读回显，不迁移库里的键。
                _lk = _cur_bk[_ri][1] or {}
            if _lk:
                _res = _erp.match_part({
                    "name": tr.get("name"), "part_no": tr.get("part_no"),
                    "spec": tr.get("spec"), "part_type": tr.get("part_type"),
                    "erp_material_code": _lk.get("material_code") or "",
                }, idx, _lk)
                _st = _res.get("status") or "not_found"
                _code = str((_res.get("row") or {}).get("material_code") or "").strip()
                if str(_lk.get("match_status") or "") == "approved" and _lk.get("material_code"):
                    _st = "approved"
                    _code = _code or str(_lk.get("material_code") or "").strip()
                elif str(_lk.get("match_status") or "") == "autocode" and _lk.get("material_code"):
                    # ★ 2026-11-26：与上面 part_idx 分支同一口径。绑定表明确是
                    #   「已取号·待建档」，本地索引命中也不能升级成 matched。
                    _st = "autocode"
                    _code = _code or str(_lk.get("material_code") or "").strip()
                er = {"status": _st, "erp_material_code": _code, "suggested_code": _code,
                      "reason": _erp_reason_text(_st), "reason_code": _st,
                      "locked": bool(_lk.get("locked")),
                      "part_idx": (er or {}).get("part_idx"),
                      # ★ 2026-11-28：绑定存在时 match_part 对树行（part_idx=None）
                      #   给不出分类，旧实现直接把 er.sort_code 覆盖成空 →
                      #   取号/建档成功后复核页分类反而消失，自动建档因缺 fSortCode 被拒。
                      #   分类以树行落库值为准，绑定只提供 ERP 号/状态。
                      "sort_code": ((er or {}).get("sort_code")
                                    or str(tr.get("sort_code") or "").strip()),
                      "sort_note": str(_lk.get("note") or "") if _st == "autocode" else "",
                      "tree_key": _tkey}
            elif er is None:
                # ★ 2026-11-05（用户实报「部件是俩个，进到erp复核就成了0个了」）：
                #   assemblies_json 部件行 / 合成产品行在 parts 里没有行（part_idx=None），
                #   没有人工绑定时旧逻辑直接落「na 不参与」→ 部件连匹配/取号都进不去。
                #   改为用行自身字段跑 match_part（与有绑定的树行同一口径）：参与匹配、
                #   缺口统计与取号；取到号写 tree|… 绑定（link_writes 路径，刷新仍在）。
                _res = _erp.match_part({
                    "name": tr.get("name"), "part_no": tr.get("part_no"),
                    "spec": tr.get("spec"), "part_type": tr.get("part_type"),
                    "erp_material_code": str(tr.get("erp_material_code") or ""),
                }, idx, {})
                _st = _res.get("status") or "not_found"
                _code = str((_res.get("row") or {}).get("material_code") or "").strip()
                er = {"status": _st, "erp_material_code": _code, "suggested_code": _code,
                      "reason": _erp_reason_text(_st), "reason_code": _st,
                      "locked": False, "part_idx": None,
                      "sort_code": tr.get("sort_code") or "",
                      "sort_note": "", "tree_key": _tkey}
        if er is None:
            # ★ 2026-11-06：派生材料行（Q235 基材/封边条，不在落库 parts 里）也要参与
            #   ERP 匹配/取号——它们是真实要推 ERP 的物料。只有结构/工序节点才落"不参与"。
            #   ★ 修 bug：这里必须用 _tab（主循环解包出来的当前行 tab），不能用 _tab0——
            #   _tab0 是预计算循环里最后一行的值，不是当前行的，导致条件永远不命中。
            if _tab == "material":
                _res = _erp.match_part({
                    "name": tr.get("name"), "part_no": tr.get("part_no"),
                    "spec": tr.get("spec"), "part_type": tr.get("part_type"),
                    "material": tr.get("material"),
                    "erp_material_code": tr.get("erp_material_code") or "",
                }, idx, {})
                _st = _res.get("status") or "not_found"
                _code = str((_res.get("row") or {}).get("material_code") or "").strip()
                er = {"status": _st, "erp_material_code": _code, "suggested_code": _code,
                      "reason": _erp_reason_text(_st), "reason_code": _st,
                      "locked": False, "part_idx": None,
                      "sort_code": tr.get("sort_code") or "", "sort_note": "",
                      "tree_key": _tkey}
            else:
                # 结构/工序/项目节点不参与 ERP 对应，避免假缺口
                er = {"status": "na", "erp_material_code": "", "suggested_code": "",
                      "reason": "结构/工序/派生节点，不参与 ERP 物料对应", "reason_code": "na",
                      "locked": False, "part_idx": None, "sort_code": "", "sort_note": "",
                      "tree_key": ""}
        _fid = (tr.get("fid") or "").strip() or bt._new_fid()
        _r = {
            **{c: tr.get(c) for c in _cols},
            # ★ 2026-11-04：seq 必须补上（= 本次树行下标，与 save_tree 的 seq=i 同口径）。
            #   旧载荷里 seq 恒为 None → 前端勾选按 data-seq 存、`Number(null)` 变成同一个
            #   键，逐行取号发出去是空数组（「取号并写库」点了没反应）。
            "seq": _ri,
            "path": _path,
            "erp_status": er["status"],
            "erp_material_code": er["erp_material_code"],
            "suggested_code": er["suggested_code"],
            "reason": er["reason"],
            "reason_code": er["reason_code"],
            "locked": er["locked"],
            # —— 2026-10-29 分卡页 + 自动取号所需（全部新增字段，老前端忽略即可）——
            "fid": _fid,
            "part_idx": er.get("part_idx"),
            # 产品/部件行的稳定身份（tree|tab|树路径）：写 erp_bom_link 用它，刷新仍在。
            # ★ 2026-11-05 快路径下产品/部件行本身就是真实部件行（有 part_idx），
            #   会走 erp_by_idx 分支拿不到 er['tree_key'] → 这里用循环头算好的 _tkey
            #   （含同名去重 #后缀），保证同一行反复取号/人工绑定都能对上账
            #   （路径变 = 树结构变了，键变是对的）。
            "tree_key": _tkey,
            "bt_id": tr.get("bt_id"),
            # ★ 2026-12-01：外购明细行有 part_idx 时，erp_by_idx 来自
            #   cad_parse_parts（sort_code 为空），会把 _fill_review_sort_codes
            #   刚回填的 020/TY01 覆盖成空；分类仍以树行为准。
            "sort_code": (str(er.get("sort_code") or "").strip()
                          or str(tr.get("sort_code") or "").strip()),
            "sort_name": tr.get("sort_name") or "",
            "sort_source": tr.get("sort_source") or "",
            # 判定规则算出的货品类型/身份，push_rows 直接用，避免外购件
            # 又被 _guess_row_type 按 make_type=外购 判成材料。
            "goods_type": tr.get("goods_type"),
            "kind": tr.get("kind"),
            "sort_note": er.get("sort_note") or "",
            # 卡页归属（2026-10-29 用户口径：按 产品 / 部件 / 材料 / 工序 分卡页）：
            #   project = 顶层项目行（= 文件名）；product = 产品行；assembly = 部件行；
            #   material = **真·材料行**（category='材料' 的派生基材/封边条/油漆，
            #   如 PA6 / 方管（外购））；process = 工序行。
            # ★★ 2026-11-06 语义修正：tab 的身份是「构件身份 → ERP fGoodsType」，
            #   不是「结构角色」。旧注释写 material = 部件/外购件行，正是把自制件
            #   当材料、进而推成 ERP fGoodsType=2 的源头（见 _emit 的详细说明）。
            #   定位栏（快速搜索）在前端按 part_no/name/spec 过滤，不分卡页。
            # ★ 2026-11-04（用户实报「顶层的项目名没过滤掉」）：旧口径把项目行也塞进
            #   product 卡页，弹窗「产品」页第一行就是文件名，和产品行混在一起看不出
            #   有几个产品。项目行改给独立 tab=project —— 前端卡页只列 产品/部件/材料/工序，
            #   它不再出现在任何分类页里，只在「全部」树形页作为顶层保留。
            "tab": _tab,
            # 材料卡页判据 = 身份是材料（tab），不是 node_type —— 板件/自制件虽然
            # node_type='part'（结构上是部件），身份却是 3=部件，不能算进材料卡页。
            "is_material": _tab == "material",
            # 能不能取 ERP 号：真实部件行 + 产品/部件行（项目行/工序行/派生节点除外）
            "can_autocode": (er["status"] != "na" and not er["erp_material_code"]),
            # 已经有号但还没在 ERP 建档（autocode / not_found / manual_missing）：
            # 不能再取新号，直接把现有号推 GoodsInter 建档。
            "can_archive": bool(
                er["status"] in ("autocode", "not_found", "manual_missing")
                and str(er["erp_material_code"] or "").strip()
                and er["status"] != "na"),
        }
        if _ac is not None and _r["tab"] in ("material", "assembly", "product"):
            try:
                # ★ 2026-11-07 净尺寸唯一入口（推 ERP 的 fnl/fnw/fnh）：
                #   common/net_dims.net_dims 优先用行上已落库的 net_l/net_w/net_h，
                #   没有才现算 —— 外购材料取 ERP 物料主档、自制件解析规格串。
                #   旧实现直接 spec_lwh(spec)：外购材料也被重构规格（用户口径
                #   「这些外购材料不需要解析，物料库都是从 ERP 维护好同步过来的」），
                #   还会把界面改过的净尺寸冲掉。
                from common.net_dims import net_dims_with_source as _nd_src
                # ★ 2026-11-08 修复（复核页长宽高恒为 0 的根因）：
                #   旧代码引用了本函数内**从未定义**的 `_src`（模块级也没有）→
                #   NameError 被下面 except 吞掉 → nl/nw/nh 一律置 0。
                #   且 _row_for_nd=dict(_r) 缺 make_type/category/erp_material_code，
                #   net_dims 判不出「外购材料→取 ERP 主档」。
                #   改为以树行 tr 全字段为底（_rows_from_built_tree 已带 net_l/net_w/
                #   net_h/net_src，见 L4628），再叠复核匹配出的 ERP 品号。
                _row_for_nd = dict(tr)
                _row_for_nd["erp_material_code"] = (
                    _r.get("erp_material_code") or tr.get("erp_material_code") or "")
                # 落库真值优先；仅当三槽**全为 None** 才让 net_dims 现算。
                # ★ 0 是人工清空的真值（common/net_dims.py L185-189 权威口径），
                #   绝不能当空值 pop 掉重算，否则界面改过的 0 会被规格串覆盖。
                if all(_row_for_nd.get(_k) is None
                       for _k in ("net_l", "net_w", "net_h")):
                    for _k in ("net_l", "net_w", "net_h", "nl", "nw", "nh"):
                        _row_for_nd.pop(_k, None)
                # ★ 2026-11-23 修复：net_dims_with_source 返回 ((l,w,h), src) 两元组，
                #   这里却按 4 元解包 → 每次都 ValueError「expected 4, got 2」被 except
                #   吞掉，净尺寸一律回落成落库值/0（复核页「净长宽高全 —」的直接原因）。
                _dims, _nsrc = _nd_src(_row_for_nd)
                _nl, _nw, _nh = _dims
                _r["nl"], _r["nw"], _r["nh"] = _nl, _nw, _nh
                # ★ 2026-11-08：产品/派生节点（build_tree 合成节点）在落库 parts 里
                #   没有对应行 → tr 的 net_* 为空。把现算结果回填载荷，保证复核页
                #   net_l/net_w/net_h 与 nl/nw/nh 两套字段一致、都不缺。
                for _k, _v in (("net_l", _nl), ("net_w", _nw), ("net_h", _nh)):
                    if _r.get(_k) is None:
                        _r[_k] = _v
                _r["net_src"] = str(_nsrc or tr.get("net_src") or "") or \
                    ("erp" if _is_erp_dim_src(_r) else "spec")
            except Exception as _nd_err:                              # noqa: BLE001
                # 不静默归零：回落树行落库真值 + 打日志，避免 again 变成「看不见的 0」
                print("[warn] ERP复核净尺寸计算失败：%s: %s"
                      % (type(_nd_err).__name__, _nd_err))
                _r["nl"] = tr.get("net_l") or 0
                _r["nw"] = tr.get("net_w") or 0
                _r["nh"] = tr.get("net_h") or 0
        merged.append(_r)
    # ★ 2026-11-06 历史绑定失联统计（复核树换 build_tree 后树路径变了）：
    #   ① 当前载荷里原样命中 → 正常；
    #   ② 没命中但 (图号,基名) 唯一命中 → 已由 _cur_bk 回显（不算失联）；
    #   ③ 两样都没有 = 结构真的变了（多产品图纸被拆成多个产品节点，产品行换了名）。
    #   第③类必须显式报给界面：这些行看起来「未取号」，人一激动就重复取号，
    #   在数夫会新建重复编码（无删除口、建错永久残留）。只报数量+样例，绝不自动猜配。
    _cur_tk_set = set()
    for _r5 in merged:
        if _r5.get("tree_key"):
            _cur_tk_set.add(_r5["tree_key"])
    _bk_keys = {_cur_bk[k][0] for k in _cur_bk}
    _stale_links = []
    for _rk6, _l6 in (links or {}).items():
        if not str(_rk6).startswith("tree|"):
            continue
        if _rk6 in _cur_tk_set or _rk6 in _bk_keys:
            continue
        _stale_links.append({
            "row_key": str(_rk6)[:200],
            "name": str((_l6 or {}).get("name") or "")[:80],
            "part_no": str((_l6 or {}).get("part_no") or "")[:64],
            "material_code": str((_l6 or {}).get("material_code") or "")[:64],
        })
    # ★ 2026-11-05 惰性兜底：分类编号已在库里（本例 39/39 行自带 sort_code）就不去
    #   load sort_index() —— 那一下要读 goods_sort 220 行 + app_material 75236 行
    #   全表建索引（实测 1.1s），只为极少数没分类的行兜底，白读。
    #   只有**真缺**分类的行才加载一次、只判这些行（不写库），判不出仍交人工选。
    _need = [r for r in merged
             if r.get("tab") in ("material", "assembly", "product") and not r.get("sort_code")]
    if _need and _ac is not None:
        # ★ 2026-11-05（部件 2→0 修复的配套）：part_idx=None 的产品/部件树行（形态 B 的
        #   assemblies_json 部件、合成产品行）在 parts 里没有对应行，行上只有 名称/图号/
        #   数量，没有物料/类型/分类可查 → 按用户口径直接走行类型兜底（部件→02 半成品、
        #   产品→留空交人工）。为这几行去 sort_index() 读 goods_sort + app_material 全表
        #   （实测 6s，比复核本身慢几十倍）纯属白读：传空索引让 resolve_sort_code 的
        #   ①②③ 直接跳过、直落兜底④，零库访问、判定口径仍是同一个函数。
        _tree_need = [r for r in _need if r.get("part_idx") is None]
        _part_need = [r for r in _need if r.get("part_idx") is not None]
        try:
            if _tree_need:
                _eidx = {"rows": [], "code2name": {}, "name2codes": {},
                         "code2sortname": {}, "ok": False}
                for _r in _tree_need:
                    _sc, _src, _note = _ac.resolve_sort_code(_r, _eidx)
                    _r["sort_code"] = _sc or ""
                    _r["sort_source"] = _src
                    _r["sort_note"] = _note or ""
            if _part_need:
                # 真实部件行真缺分类才读一次类别表（名称/物料库还能救回来）。
                # ★ 传整行（含 node_type/tab）：与 build_datas/取号完全同一判定口径。
                #   旧的缩减字段表没带 node_type/tab → 「实木框架组件」这类名字带
                #   “木/板”的部件行被名称关键词误判成材料（096），而按行类型该兜底
                #   成半成品（02）；产品行也会被误填 096，而产品本该留空交人工。
                _sort_idx = _ac.sort_index()
                for _r in _part_need:
                    _sc, _src, _note = _ac.resolve_sort_code(_r, _sort_idx)
                    _r["sort_code"] = _sc or ""
                    _r["sort_source"] = _src
                    _r["sort_note"] = _note or ""
        except Exception:                                              # noqa: BLE001
            pass
    # ★ 快照链路已移除：打开复核页即实时查 ERP（build_erp_pair_check 跑 fOthWhere），
    #   结果经 annotate_erp_pair 贴回每行。无落库快照 / localStorage 缓存。
    erp_match = None
    erp_pair_meta = {"source": "none", "checked_at": "", "ok": False}
    from business_logic import biz_erp_match as _em
    # ★ 2026-11-16 修「ERP 核对打开太慢」（用户实报）：分段计时实测 14.0s 里
    #   ⑥实时查 ERP fOthWhere 占 12.5s；①读库 0.10 / ②建树 0.00 / ③落库拍平 0.89 /
    #   ④物料索引 0.04 / ⑤逐件匹配 0.00 —— 打开慢的代价几乎全在这一次 fOthWhere。
    #   而界面本来就写着「ℹ 尚未校验对应状态 → 点「🔍 校验 ERP」」，
    #   所以打开态只给本地匹配结果、不顺手打 ERP；要「已对应/未对应」两档就点校验
    #   按钮（/api/erp/review-verify，那边 check_erp=True，且带互斥+冷却闸门）。
    if not check_erp:
        merged, erp_match = _em.annotate_erp_pair(merged, None)
        erp_pair_meta = {"source": "none", "checked_at": "", "ok": False}
        _erp_t("⑥跳过实时查ERP(打开态)")
    else:
        try:
            result, _res = _em.build_erp_pair_check(product, parts, merged)
            _erp_t("⑥实时查 ERP fOthWhere")
            if result is not None:
                merged, erp_match = _em.annotate_erp_pair(merged, result)
                erp_pair_meta = {"source": "live", "checked_at": result.get("checked_at", ""),
                                 "ok": True}
            else:
                merged, erp_match = _em.annotate_erp_pair(merged, None)
                _why = str(getattr(_em, "LAST_ERROR", "") or "").strip()
                erp_pair_meta = {"source": "failed", "checked_at": "", "ok": False,
                                 "message": ("ERP 校验失败：%s" % _why) if _why
                                            else "ERP 校验接口无结果"}
        # silent-by-design: 复核校验异常降级为 erp_pair_meta.message 回传前端，不中断列表
        except Exception as _ee:                                           # noqa: BLE001
            merged, erp_match = [{**t, "erp_live": None, "erp_pair": ""} for t in merged], None
            erp_pair_meta = {"source": "failed", "checked_at": "", "ok": False,
                             "message": "复核校验异常：%s: %s" % (type(_ee).__name__, _ee)}
    # 带料行 = ERP 状态非 na 的行（即原始 parts 里真实存在的料行；派生/结构节点已标 na）
    parts_only = [t for t in merged if t["erp_status"] != "na"]
    total = len(parts_only)
    matched = sum(1 for t in parts_only
                  if t["erp_status"] in ("matched", "matched_by_name", "manual", "approved")
                  and t["erp_material_code"])
    gaps = sum(1 for t in parts_only
               if t["erp_status"] in ("not_found", "manual_missing", "ambiguous", "no_erp_code"))
    not_found = sum(1 for t in parts_only if t["erp_status"] in ("not_found", "manual_missing"))
    no_erp = sum(1 for t in parts_only if t["erp_status"] == "no_erp_code")
    ambiguous = sum(1 for t in parts_only if t["erp_status"] == "ambiguous")
    manual = sum(1 for t in parts_only if t["erp_status"] == "manual")
    autocompleted = sum(1 for t in parts_only if t["erp_status"] == "autocode")
    # ★ 2026-11-06（用户口径「只需要 erp已对应 / erp未对应 的状态过滤当前界面数据，
    #   通过接口 fOthWhere 查询」）：两档计数直接由 fOthWhere 实时校验结果（erp_pair）
    #   汇总 —— 这是界面唯一的「对应状态」口径。unknown（接口没查成）单列，不并进两档。
    erp_yes = sum(1 for t in merged if t.get("erp_pair") == "yes")
    erp_no = sum(1 for t in merged if t.get("erp_pair") == "no")
    approved = sum(1 for t in parts_only
                   if t["erp_status"] == "approved" and t["erp_material_code"])
    matched_lib = sum(1 for t in parts_only
                      if t["erp_status"] in ("matched", "matched_by_name", "manual")
                      and t["erp_material_code"])
    # ★ 2026-11-23：approved 是「GoodsInter 建档成功 + 回读命中」的终态，
    #   不能算 unknown；物料库匹配行同理（编码已经在 ERP 物料库查得）。
    erp_unknown = sum(1 for t in merged
                      if t.get("erp_pair") in ("", None)
                      and t.get("erp_status") not in ("na", "approved")
                      and not (t.get("erp_status") in ("matched", "matched_by_name", "manual")
                               and t.get("erp_material_code")))
    # 可取号行 = 真实部件行里还没拿到 ERP 编码的（产品/部件派生/工序行都不算）
    codable = sum(1 for t in merged if t.get("can_autocode"))
    _ac_meta = {"ok": False, "url": "", "base_url": "", "ready": False,
                "sort_total": 0, "sort_ok": False, "message": "自动取号模块未加载"}
    if _ac is not None:
        try:
            _cfg = _ac.autocode_cfg() or {}
            # ★ 2026-11-05：类别条数只取 COUNT(*)（约 2ms）。旧实现这里复用 _sort_idx
            #   （= sort_index() 全表建索引 1.1s）就为显示一个「类别表 N 条」，
            #   而它现在已是惰性加载，没跑过就会 NameError → 整个复核 500。
            _sort_cnt = 0
            try:
                from business_logic.biz_goods_sort import _engine as _gs_eng
                from sqlalchemy import text as _gs_txt
                with _gs_eng().connect() as _c:
                    _sort_cnt = int(_c.execute(
                        _gs_txt("SELECT COUNT(*) FROM goods_sort")).scalar() or 0)
            except Exception:                                          # noqa: BLE001
                _sort_cnt = 0
            _ac_meta.update({
                "ok": True,
                "base_url": str(_cfg.get("base_url") or ""),
                "url": str(_cfg.get("base_url") or "") + str(_cfg.get("path") or _ac._DEFAULT_PATH),
                "ready": bool(_cfg.get("base_url") and _cfg.get("username") and _cfg.get("password")),
                "sort_total": _sort_cnt,
                "sort_ok": _sort_cnt > 0,
                "message": str(_cfg.get("base_url") or "未配置 sfapi 地址（继承 ERP 接口配置）")
                           if _cfg.get("base_url") else
                           "未配置自动编号接口地址 → 请检查「配置 · ERP 接口」的 base_url/账号",
            })
        except Exception as _e:                                              # noqa: BLE001
            _ac_meta["message"] = "自动取号配置读取失败：%s: %s" % (type(_e).__name__, _e)

    # ---- 2026-11-21「校验 ERP」只查类别：本地 goods_sort 存在性，不打 ERP ----
    cat_ok = cat_missing = cat_unknown = cat_unchecked = 0
    cat_codes = None
    cat_filled = 0
    if check_categories:
        try:
            from business_logic.biz_goods_sort import _engine as _gs_eng
            from sqlalchemy import text as _gs_txt
            with _gs_eng().connect() as _c:
                cat_codes = {str(x[0] or "").strip()
                             for x in _c.execute(_gs_txt(
                                 "SELECT fsortcode FROM goods_sort")).all()
                             if str(x[0] or "").strip()}
        except Exception:                                          # noqa: BLE001
            cat_codes = None
        for t in merged:
            if str(t.get("tab") or "") not in ("product", "assembly", "material"):
                t["category_status"] = "na"
                t["category_ok"] = None
                continue
            sc = str(t.get("sort_code") or "").strip()
            if not sc:
                status = "missing"
                cat_missing += 1
            else:
                cat_filled += 1
                if cat_codes is None:
                    status = "unchecked"
                    cat_unchecked += 1
                elif sc in cat_codes:
                    status = "ok"
                    cat_ok += 1
                else:
                    status = "unknown"
                    cat_unknown += 1
            t["category_status"] = status
            t["category_ok"] = (status == "ok")
        erp_pair_meta = {
            "source": "category", "checked_at": _tm.strftime("%Y-%m-%d %H:%M:%S"),
            "ok": cat_codes is not None,
            "cat_ok": cat_ok, "cat_filled": cat_filled, "cat_missing": cat_missing,
            "cat_unknown": cat_unknown, "cat_unchecked": cat_unchecked,
            "cat_total": cat_ok + cat_missing + cat_unknown + cat_unchecked,
            "message": ("类别检查只核对分类编号是否存在，不查 ERP 货品编码"
                        if cat_codes is not None else
                        "类别表 goods_sort 读取失败，未完成类别检查"),
        }

    # ---- 2026-11-21「新增产品/部件」候选：后端统一判定，前端只渲染 ----
    push_candidates = 0
    push_candidate_goods = 0
    try:
        from business_logic.biz_erp_push_rows import needs_create as _needs_create
        from business_logic.biz_erp_push_rows import _row_identity as _push_ident
        _push_codes, _push_nocode_ids = set(), set()
        for _t in merged:
            _t["push_candidate"] = bool(_needs_create(_t))
            if _t["push_candidate"]:
                push_candidates += 1
                _code = str(_t.get("erp_material_code") or _t.get("code") or "").strip()
                if _code and str(_t.get("sort_code") or "").strip():
                    _push_codes.add(_code)
                elif not _code and str(_t.get("sort_code") or "").strip():
                    _push_nocode_ids.add(_push_ident(_t))
        push_candidate_goods = len(_push_codes) + len(_push_nocode_ids)
    except Exception as _pe:                                    # noqa: BLE001
        # 候选判定失败不阻断复核；前端会显示 0 个候选，避免误建。
        for _t in merged:
            _t["push_candidate"] = False
        push_candidates = push_candidate_goods = 0
        print(f"[warn] 新增产品/部件候选判定失败：{type(_pe).__name__}: {_pe}")

    return {
        "ok": True, "key": key,
        "product": (product or {}).get("name") if isinstance(product, dict) else str(product or ""),
        "summary": {
            "rows": total, "matched": matched, "gaps": gaps,
            "coverage": round(matched / total * 100, 1) if total else 0.0,
            "manual": manual, "not_found": not_found,
            "no_erp_code": no_erp, "ambiguous": ambiguous,
            # —— 2026-10-29 分卡页 + 取号 ——
            "autocode": autocompleted, "codable": codable,
            # —— 2026-11-06 两档对应状态（前端「ERP已对应 / ERP未对应」筛选的口径）——
            "erp_yes": erp_yes, "erp_no": erp_no, "erp_unknown": erp_unknown,
            "approved": approved, "matched_lib": matched_lib,
            "rest": max(0, len(merged) - erp_yes - erp_no - approved - matched_lib),
            # —— 2026-11-21 校验 ERP 只查类别 ——
            "cat_check": bool(check_categories),
            "cat_ok": cat_ok, "cat_filled": cat_filled, "cat_missing": cat_missing,
            "cat_unknown": cat_unknown, "cat_unchecked": cat_unchecked,
            "cat_total": cat_ok + cat_missing + cat_unknown + cat_unchecked,
            "push_candidates": push_candidates,
            "push_candidate_goods": push_candidate_goods,
            "tree_rows": len(merged),
            # ★ 2026-11-06 历史绑定失联提示（复核树换口径后树路径变了）：
            #   这些绑定的编码没法安全地回显到某一行（图号/基名都不唯一命中），
            #   界面必须明示「N 条历史绑定因树结构变化失联」——否则人看到「未取号」
            #   会去重复取号，在数夫**新建重复编码**（无删除口，建错永久残留）。
            #   只报数量与样例，绝不自动猜配（猜错 = 号挂到别的物料上）。
            "stale_links": len(_stale_links),
            "stale_link_sample": _stale_links[:8],
            "products": sum(1 for t in merged if t.get("tab") == "product"),
            "asms": sum(1 for t in merged if t.get("tab") == "assembly"),
            "materials": sum(1 for t in merged if t.get("tab") == "material"),
            "processes": sum(1 for t in merged if t.get("tab") == "process"),
        },
        "erp_match": erp_match,
        "erp_pair_meta": erp_pair_meta,   # 加载/校验均为 live/failed；界面据此提示「本次校验时间」
        "autocode": _ac_meta,
        "tree": merged,
    }


# ---------- ERP 复核路由（已搬入 erp_router.py，采用委托模式） ----------
# 以下路由已搬入 erp_router.py，此处删除旧实现：
# - /api/erp/review-tree
# - /api/erp/review-verify
# - /api/erp/review-sort-save


# ---------- ERP 复核分类保存路由（已搬入 erp_router.py，采用委托模式） ----------
# 以下路由已搬入 erp_router.py，此处删除旧实现：
# - /api/erp/review-sort-save


# ---------- ERP 取号路由（已搬入 erp_router.py，采用委托模式） ----------
# 以下路由已搬入 erp_router.py，此处删除旧实现：
# - /api/erp/autocode/sorts
# - /api/erp/autocode


#: ★ 2026-11-14 P1-2：真打 ERP 的取号必须过服务端闸门。本文件其它 ERP 入口
#:   （goods_sort_sync / material_autocode_preview / erp_sync_goods /
#:   erp_review_verify）都有闸门，理由写在 common/sync_guard.py 顶部：前端禁用只挡
#:   单页，多标签页、刷新重放、直接 POST 都绕得过去。取号会消耗数夫流水，并发还会
#:   「同一分类拿到同一个号」→ /api/erp/autocode 与 /api/erp/fill/{key} 共用同一个名字。
_ERP_AUTOCODE_GUARD = "erp_autocode"


def _erp_autocode_core(key, fids=None, seqs=None, overrides=None,
                       dry=False, force=False, select_all=False, payload=None):
    """取号/补齐的**唯一实现**：按行 fid 组装报文 → 调 ERP → 按 fid 回填。

    两个入口共用本函数：
      · /api/erp/autocode  —— 复核页勾选若干行取号（fids/seqs 指定）；
      · /api/erp/fill/{key} ——「ERP 补齐写入」：自动挑出本次复核树里缺 ERP 编码的
        部件行（select_all=True），只按 fid 调接口，拿回编号后按 fid 回填。

    payload：**调用方刚算好的复核载荷**。fid 是每次建树新生成的 uuid —— 调用方算一遍树、
    再让这里重算一遍，两棵树的 fid 必然对不上，前端传来的 fid 全部「该行已不在当前树里」
    （用户实报「处理完缺口还是提示没处理、也不报错」）。同一份 payload 传进来即可对齐。

    ⚠ 数夫的流水号是**按分类**前进的：同一分类取两次会拿到同一个号（要等 ERP 建档才跳号）。
      所以同分类多行会在结果里标 dup，让界面提醒「这批只有第一行能用」。"""
    fids = list(fids or [])
    seqs = list(seqs or [])
    overrides = overrides or {}
    try:
        from business_logic import biz_erp_autocode as _ac
    except Exception as e:                                            # noqa: BLE001
        return {"ok": False, "msg": "自动编号模块不可用：%s: %s" % (type(e).__name__, e)}

    payload = payload if (isinstance(payload, dict) and payload.get("ok")) \
        else _erp_review_payload(key)
    if not payload.get("ok"):
        return payload
    by_fid, by_seq = {}, {}
    for r in payload.get("tree") or []:
        f = str(r.get("fid") or "").strip()
        if f:
            by_fid[f] = r
        s = r.get("seq")
        if s is not None:
            try:
                by_seq[int(s)] = r
            except (TypeError, ValueError):
                pass
    # overrides：人工为某行选的「分类编号」。键**既可以是 seq（行号，推荐，跨请求稳定）
    # 也可以是 fid** —— 但 fid 每次重建树都可能变，所以后端负责把 seq 换成**本次**报文里
    # 真正用到的 fid，前端不用关心这个细节。
    # ★ 2026-10-29 修正：这段必须在 by_fid/by_seq 建好之后做（原先放在上面，引用了
    #   根本不存在的 by_seq_pre/by_fid_pre → 前端只要带 overrides（弹窗里选了类别）
    #   就 NameError 500，人工选分类这条路等于没通过）。
    ov_in = overrides
    _ov_norm = {}
    for k, v in ov_in.items():
        v = str(v or "").strip()
        if not v:
            continue
        _r = None
        try:
            _r = by_seq.get(int(k))
        except (TypeError, ValueError):
            _r = None
        if _r is None:
            _r = by_fid.get(str(k))
        if _r is None:
            # 行号/fid 都对不上（树重新解析过）→ 原样留着键，让下面 _add 记一条跳过原因，
            # 而不是静默把人工选的类别丢掉
            _ov_norm[str(k)] = v
            continue
        _ov_norm[str(_r.get("fid") or k)] = v
    overrides = _ov_norm
    picked, seen, skipped = [], set(), []

    if select_all:
        # ★ 2026-11-03「ERP 补齐」：候选＝复核树里「真实的部件行（部件/材料）」且还没有
        #   ERP 编码；产品/工序/派生节点不参与。这里**只挑 fid，不按 match_key/名称匹配**。
        tree_rows = payload.get("tree") or []
        # ★ 2026-11-04（用户口径「产品和部件都需要参与」）：产品行也要取号；
        #   只有项目行（文件名）和工序行没有自己的货品。
        _parts = [r for r in tree_rows
                  if r.get("tab") in ("product", "material", "assembly") and r.get("can_autocode")]
        fids = [str(r.get("fid") or "").strip() for r in _parts
                if str(r.get("fid") or "").strip()]
        seqs = []
        for r in _parts:
            if str(r.get("fid") or "").strip():
                continue
            skipped.append({
                "seq": r.get("seq"), "fid": "", "name": r.get("name") or "",
                "part_no": r.get("part_no") or "",
                "error": "缺 fid：无法按 fid 调 ERP；请先保存 BOM 树或重新解析后重试",
            })

    def _add(r):
        """收进「要取号」清单；不收的记进 skipped 并写清原因（前端逐行显示）。"""
        s = r.get("seq")
        try:
            s = int(s) if s is not None else None
        except (TypeError, ValueError):
            s = None
        rid = ("s", s) if s is not None else ("f", str(r.get("fid") or ""))
        if rid in seen:
            return
        _ref = {"seq": s, "fid": str(r.get("fid") or ""),
                "name": r.get("name") or "", "part_no": r.get("part_no") or ""}
        if r.get("tab") in ("project", "process"):
            skipped.append(dict(_ref, error="项目行/工序行不取物料号"))
            return
        if r.get("erp_status") == "na":
            skipped.append(dict(_ref, error="派生/结构节点，没有对应部件行，不取号"))
            return
        if r.get("erp_material_code") and not force:
            skipped.append(dict(_ref, error="已有 ERP 编码 %s（要重取请勾选强制）"
                                % r["erp_material_code"]))
            return
        # ★ 2026-11-06：强制重取时，部件行如果还挂着旧的 02（半成品/材料）分类，
        #   清掉让 resolve_sort_code 重新兜底成 03（部件）——之前取号 bug 把部件错分到 02，
        #   行上留着旧 sort_code 不清的话，重取还是用 02，白跑一次。
        if force and r.get("tab") == "assembly" and \
           str(r.get("sort_code") or "").strip() == "02":
            r["sort_code"] = ""
            r["_sort_fixed"] = True
        seen.add(rid)
        picked.append(r)

    for s in seqs:
        r = by_seq.get(s)
        if r is None:
            skipped.append({"seq": s, "fid": "", "name": "",
                            "error": "第 %d 行已不在当前树里（重新解析过？请刷新复核页）" % s})
            continue
        _add(r)
    for f in fids:
        r = by_fid.get(f)
        if r is None:
            skipped.append({"seq": None, "fid": f, "name": "",
                            "error": "该行已不在当前树里（重新解析过？请刷新复核页）"})
            continue
        _add(r)
    if not picked:
        return {"ok": False, "key": key,
                "msg": "没有可取号的行（%d 行被跳过）" % len(skipped),
                "skipped": skipped}

    # ★★ 2026-11-07 物料身份去重（**防 ERP 重复编码，最高优先**）：
    #   同一货品（同图号同名 / 无图号则同名同规格）在一张图里可能被多个装配引用
    #   （实测 `连接板` FBSA2A24001-3-1 在 左/右/双边 三个立柱下各一次）。
    #   旧口径逐行取号 → 3 个实例拿了 02000013/02000026/02000005 **三个不同号**，
    #   在数夫建了 3 份重复档案（无删除口、永久残留）。
    #   现在：一个物料身份**只发一条报文取一个号**，拿回后按 fid 回填到该身份下的
    #   **每个实例行**，写库时各实例写同一个号 —— 数量差异由 BOM 的 qty 表达，
    #   这才是 ERP 的语义。判不出身份的行（_material_identity 返回 ""）各自取号，不并。
    _id_of = {}
    _id_groups = {}
    for _r in picked:
        _mid = _material_identity(_r)
        if _mid:
            _id_of[str(_r.get("fid") or "")] = _mid
            _id_groups.setdefault(_mid, []).append(_r)
    _primary = []            # 每个身份只取第一行去真正取号
    _dup_rows = []           # 同身份的其余实例：不取号，等回填
    for _r in picked:
        _mid = _material_identity(_r)
        if _mid and _id_groups.get(_mid) and _id_groups[_mid][0] is not _r:
            _dup_rows.append(_r)
            continue
        _primary.append(_r)
    if _dup_rows:
        for _r in _dup_rows:
            _mid2 = _material_identity(_r)
            _head = (_id_groups.get(_mid2) or [{}])[0]
            skipped.append({
                "seq": _r.get("seq"), "fid": str(_r.get("fid") or ""),
                "name": _r.get("name") or "", "part_no": _r.get("part_no") or "",
                "error": "与其他实例是同一物料（图号/名称相同），共用它的编码"
                         "（第 %s 行）—— 数量已由 BOM 数量表达" % _head.get("seq"),
                "shared_with": str(_head.get("fid") or ""),
            })

    idx = _ac.sort_index()
    if dry:
        datas, bmeta = _ac.build_datas(_primary, idx, overrides)
        # 预览时就告诉用户「哪几个分类在本批里有多行」——那些分类 ERP 只会给同一个号，
        # 真取号时会自动本地顺延。让人在发请求前就知道会出现非连续号，避免事后怀疑。
        _grp = {}
        for d in datas:
            _grp.setdefault(str(d.get("SortCode") or ""), []).append(d)
        _multi = [sc for sc, g in _grp.items() if sc and len(g) > 1]
        _sh_cnt = sum(1 for _r in _dup_rows)
        return {"ok": True, "key": key, "dry_run": True,
                "url": str((payload.get("autocode") or {}).get("url") or ""),
                "request": {"Datas": datas},
                "results": list(bmeta["meta"].values()),
                "blocked": bmeta["blocked"],
                "multi_sort_codes": _multi,
                "skipped": skipped,
                "shared_rows": _sh_cnt,                 # 同物料共用编码的实例行数
                "unique_materials": len(_id_groups),    # 本批物料身份数
                "msg": "预览：将发送 %d 行（%d 行被拦截、%d 行跳过）"
                       % (len(datas), len(bmeta["blocked"]), len(skipped))
                       + ("；同物料多实例 %d 行共用编码（%d 个物料身份）——不重复取号"
                          % (_sh_cnt, len(_id_groups)) if _sh_cnt else "")
                       + ("；分类 %s 本批多行，取号后会本地顺延成不同号"
                          % "、".join(_multi) if _multi else "")}

    # 非 dry 才发网络：先快速探活，ERP 不可达时数秒内失败，避免并发取号逐个等满超时。
    from common import sfapi_client as _sfprobe
    try:
        _sfprobe.ensure_reachable()
    except Exception as e:                                            # noqa: BLE001
        return {"ok": False, "key": key,
                "msg": "ERP 不可达，未发起取号：%s" % e,
                "results": [], "skipped": skipped}

    # ★ 只让每个物料身份的**第一行**去取号（同身份其余实例等回填，不重复取）
    res = _ac.take_codes(_primary, index=idx, overrides=overrides)
    # fid → parts 下标（写库定位键）：fid 只是本次取号的事务号，不能拿来写库
    by_fid_pick = {str(r.get("fid") or ""): r for r in picked}
    fid2idx = {k: r.get("part_idx") for k, r in by_fid_pick.items()}
    # —— 物料身份回填：把「同一身份取到的一个号」铺到该身份下的每个实例行 ——
    #   ★ 这是「防 ERP 重复编码」的落点：主行拿到号后，同身份的其余行**共用同一个号**
    #     写库（而不是各自取一个新号在数夫建重复档案）。实例数量差异由 BOM qty 表达。
    _code_of_head = {}
    for r in (res.get("results") or []):
        if r.get("code") and not r.get("dup"):
            _code_of_head[str(r.get("fid") or "")] = str(r["code"])
    _sc_of_head = {}
    for r in (res.get("results") or []):
        if r.get("code") and not r.get("dup"):
            _sc_of_head[str(r.get("fid") or "")] = str(r.get("sort_code") or "")
    _expanded = []           # 待写库的「行 + 编码」：主行 + 所有共用该编码的实例
    for _r in picked:
        _fid = str(_r.get("fid") or "")
        _mid = _id_of.get(_fid)
        if _mid:
            _head_fid = str((_id_groups.get(_mid) or [{}])[0].get("fid") or "")
            _cd = _code_of_head.get(_head_fid) or ""
            if _cd:
                _expanded.append({"fid": _fid, "code": _cd,
                                  "sort_code": _sc_of_head.get(_head_fid) or "",
                                  "name": _r.get("name") or "",
                                  "shared": _head_fid != _fid})
                continue
            # 该身份没取到号 → 落到下面统一处理（可能挂 error）
        for r in (res.get("results") or []):
            if str(r.get("fid") or "") == _fid:
                _expanded.append(dict(r, shared=False))
                break
    writes, link_writes, code_by_fid = [], [], {}
    dup_skipped = []
    for r in _expanded:
        if not r.get("code"):
            continue
        # ★ 2026-11-05（用户实报「出现了重复 erp 编号」）：dup 行**绝不写库**。
        #   以前只管标 dup 提示，号照样写进 cad_parse_parts / erp_bom_link，
        #   结果两行拿到同一个 02000001（还是 ERP 老档案「榻榻米翻转门板」的号），
        #   复核页看着"已取号"，ERP 里却指向别的物料。
        #   现在 take_codes 已做本地顺延；顺延不了的行留 dup=True → 这里拦下不写。
        #   ★ 2026-11-07：物料身份内**共用同一个号**是业务正确（同一货品），
        #     但那是「不同行不同物料」的判据之外 —— 共用行的 dup 标记不拦。
        if r.get("dup") and not r.get("shared"):
            dup_skipped.append({"fid": r.get("fid"), "code": r.get("code"),
                                "name": r.get("name") or "",
                                "error": r.get("error") or "编号重复，未写入"})
            continue
        fid = str(r.get("fid") or "")
        i = fid2idx.get(fid)
        if i is None:
            # ★ 2026-11-04：产品/部件行没有 parts 下标，但有稳定的树路径键
            #   （tree|tab|路径）→ 编号写进 erp_bom_link，刷新复核页仍在。
            src = by_fid_pick.get(fid) or {}
            tkey = str(src.get("tree_key") or "").strip()
            if not tkey:
                r["error"] = (r.get("error") or "") + "｜号已取到但该行不在原始部件里，未写库"
                continue
            code_by_fid[fid] = r["code"]
            link_writes.append({"tree_key": tkey, "code": r["code"],
                                "sort_code": r.get("sort_code") or "",
                                "name": src.get("name") or r.get("name") or "",
                                "part_no": src.get("part_no") or "",
                                "seq": src.get("seq")})
            continue
        code_by_fid[fid] = r["code"]
        writes.append({"index": i, "code": r["code"], "sort_code": r.get("sort_code") or ""})
    # ★ 2026-11-06：按 bt_id 更新 bom_tree.erp_code（用户要求：取号 API 传 id，按 id 写回）
    bt_writes = []  # (bt_id, code)
    for r in _expanded:
        if (r.get("dup") and not r.get("shared")) or not r.get("code"):
            continue
        fid = str(r.get("fid") or "")
        src = by_fid_pick.get(fid) or {}
        bt_id = src.get("bt_id")
        if bt_id:
            bt_writes.append((bt_id, r["code"]))
    if bt_writes:
        try:
            from common.master_crud import engine as _bt_eng
            from sqlalchemy import text as _bt_txt
            with _bt_eng().begin() as _bc:
                for _bid, _cd in bt_writes:
                    _bc.execute(_bt_txt(
                        "UPDATE bom_tree SET erp_code=:c WHERE id=:i"
                    ), {"c": _cd, "i": _bid})
        except Exception:
            pass

    persisted = 0
    link_written = 0
    persist_msg = ""
    persist_ok = True
    if writes or link_writes:
        try:
            # 老的 persist_codes 桩（测试/外部调用）只认两个位置参数 → 没有树行时不传新参
            pr = (_ac.persist_codes(key, writes, link_writes=link_writes)
                  if link_writes else _ac.persist_codes(key, writes)) or {}
            persisted = int(pr.get("written") or 0)
            link_written = int(pr.get("link_written") or 0)
            persist_ok = bool(pr.get("ok", True))
            persist_msg = str(pr.get("msg") or "")
            if not persist_ok and not persist_msg:
                persist_msg = "写库失败（原因未知）"
        except Exception as e:                                        # noqa: BLE001
            persist_ok = False
            persist_msg = "写库失败：%s: %s" % (type(e).__name__, str(e)[:160])
    # ★ 2026-11-07 去重结果要如实透出：让人看得见「这些行共用同一个号、没有重复取号」
    _shared_cnt = sum(1 for e in _expanded if e.get("shared"))
    _uniq_cnt = len([1 for _m, _g in _id_groups.items() if _g])
    _dup_msg = ""
    if _shared_cnt:
        _dup_msg = ("｜同物料多实例已合并：%d 行共用 %d 个编码（不再重复取号，防止数夫建重码）"
                    % (_shared_cnt, _uniq_cnt))
    return {"ok": bool(res.get("ok")), "key": key, "dry_run": False,
            "url": res.get("url") or "", "message": (res.get("message") or "") + _dup_msg,
            "results": res.get("results") or [], "blocked": res.get("blocked") or [],
            "dup_sort_codes": res.get("dup_sort_codes") or [],
            "dup_skipped": dup_skipped,
            "shared_rows": _shared_cnt,          # 共用编码的实例行数
            "unique_materials": _uniq_cnt,       # 本批涉及的物料身份数
            "assign": res.get("assign") or {},
            "occupied_note": res.get("occupied_note") or "",
            "skipped": skipped, "request": res.get("request"),
            "persisted": persisted + link_written, "link_written": link_written,
            "persist_ok": persist_ok,
            "persist_msg": persist_msg, "persist_error": "" if persist_ok else persist_msg,
            "written": [{"index": w["index"], "code": w["code"],
                         "sort_code": w["sort_code"]} for w in writes],
            "written_tree": [{"tree_key": w["tree_key"], "code": w["code"]}
                             for w in link_writes],
            "review": ({"summary": (payload.get("summary") or {}),
                        "written_codes": sorted(code_by_fid.values())}
                       if (writes or link_writes) else None)}


# ---------- ERP 取号/匹配路由（已搬入 erp_router.py，采用委托模式） ----------
# 以下路由已搬入 erp_router.py，此处删除旧实现：
# - /api/erp/autocode
# - /api/erp/check-match
# - /api/erp/search
# - /api/erp/auto_bind_goods


# ---------- ERP 自动绑定路由（已搬入 erp_router.py，采用委托模式） ----------
# 以下路由已搬入 erp_router.py，此处删除旧实现：
# - /api/erp/auto_bind_goods


# ---------- ERP 批量推送 CAD 部件路由（已搬入 erp_router.py，采用委托模式） ----------
# 以下路由已搬入 erp_router.py，此处删除旧实现：
# - /api/erp/push_cad_parts


# ==========================================================================
# ★ 2026-11-06（用户口径）：复核页「推数夫ERP（当前文件）」= 把**当前界面筛出的
#   ERP未对应行**用现号批量建档，进度可看，成功回填 erp已对应。
#   取代原来的 /api/erp/batch_add_goods（那条读 cad_parse_parts 全库 + autocode 重取号，
#   与界面两档状态口径不一致；前端按钮已按用户口径删除）。
# ==========================================================================
def _erp_pair_counts(out, summary):
    """按后端逐行 row_updates 更新两档计数；前端不再 filter 重算。"""
    if not isinstance(out, dict) or not isinstance(summary, dict):
        return out
    prev_yes = int(summary.get("erp_yes") or 0)
    prev_no = int(summary.get("erp_no") or 0)
    updates = out.get("row_updates") or []
    yes_add = sum(1 for u in updates if str(u.get("was_pair") or "") != "yes")
    no_rem = sum(1 for u in updates if str(u.get("was_pair") or "") == "no")
    counts = dict(summary)
    counts["erp_yes"] = prev_yes + yes_add
    counts["erp_no"] = max(0, prev_no - no_rem)
    out["pair_counts"] = counts
    return out


def erp_push_rows(body: dict = None):
    """把界面筛出的「ERP未对应」行 → 用现号批量建档（GoodsInter）+ 回读 + 绑回。

    body:
      key:      当前文件 key（绑回解析行要用；空则不绑）
      rows:     要建档的行 [{seq, uid?, name, code, sort_code, tab, spec,
                            make_type, part_idx, tree_key, part_no}]
                —— code 必须已存在（界面 erp_pair='no' 的行天然有编号），
                   这里**不重新取号**：重复取号 = 抢别人的号，ERP 无删除口。
      dry_run:  true 只组报文预览，不推 ERP、不写库
      only:     可选，"no"（默认，只处理未对应）/ "all"（不筛，交前端自己筛）

    返回：{ok, stats, items, row_codes, yes_uids, fail_uids, message, bind}
    """
    from common import master_crud as _mc
    body = body or {}
    rows = body.get("rows") or []
    if not isinstance(rows, list) or not rows:
        return {"ok": False, "message": "没有要建档的行（请先在复核页筛「仅 ERP未对应」）"}
    key = str(body.get("key") or "").strip()
    dry = bool(body.get("dry_run", False))
    auto_code = bool(body.get("auto_code", False))
    only_product_part = bool(body.get("only_product_part", False))
    only_needs_create = bool(body.get("only_needs_create", False))
    try:
        from business_logic.biz_erp_push_rows import push_rows
    except Exception as e:                                        # noqa: BLE001
        return {"ok": False, "message": "模块加载失败：%s" % e}
    try:
        cfg = _mc.api_cfg("goods") or {}
        out = push_rows(rows, dry_run=dry, key=key, cfg=cfg,
                        auto_code=auto_code, only_product_part=only_product_part,
                        only_needs_create=only_needs_create)
    except Exception as e:                                        # noqa: BLE001
        return {"ok": False, "message": "建档失败：%s: %s" % (type(e).__name__, e)}
    return _erp_pair_counts(out, body.get("summary"))


# ---------------- 后台任务版（进度可看：与三维重建同款「提交→轮询」UX） ----------------
# 一次批量建档在 ERP 侧要几十秒（GoodsInter 分片 + 回读），同步接口会让界面像卡死；
# 用户口径「进度可查看」→ 走 _TASKS 注册表 + 轮询，与 /api/model3d/status 同构。
_PUSH_TASK_LOCK = threading.Lock()


def erp_push_rows_async(body: dict = None):
    """提交「把界面未对应行批量建档」的后台任务，立即返回 task_id。

    body 同 /api/erp/push_rows（rows / key / dry_run）。
    前端用 /api/erp/push_rows_status?task_id=… 轮询 pct / stage / 逐行日志与结果。
    """
    body = body or {}
    rows = body.get("rows") or []
    if not isinstance(rows, list) or not rows:
        return {"ok": False, "message": "没有要建档的行（请先在复核页筛「仅 ERP未对应」）"}
    key = str(body.get("key") or "").strip()
    dry = bool(body.get("dry_run", False))
    auto_code = bool(body.get("auto_code", False))
    only_product_part = bool(body.get("only_product_part", False))
    only_needs_create = bool(body.get("only_needs_create", False))

    tid = _new_model3d_task(key or "erp_push_rows")   # 只借任务注册表，不占文件名锁
    st = _TASKS.get(tid) or {}
    st.update(running=True, pct=2, stage="准备中", started_at=time.time(),
              last_tick=time.time(), log=[], error="", result=None)

    def _worker():
        _tok = _thread_task.set(tid)
        try:
            _progress(5, "校验 %d 行" % len(rows))
            _log("📄 文件：%s · 待建档 %d 行 · %s"
                 % (key or "(未指定)", len(rows), "dry-run 预览" if dry else "真推 ERP"))
            from common import master_crud as _mc
            from business_logic.biz_erp_push_rows import push_rows
            cfg = _mc.api_cfg("goods") or {}
            out = push_rows(rows, dry_run=dry, key=key, cfg=cfg,
                            auto_code=auto_code, only_product_part=only_product_part,
                            only_needs_create=only_needs_create,
                            progress=lambda p, s="": _progress(p, s),
                            log=lambda m: _log(m))
            out = _erp_pair_counts(out, body.get("summary"))
            st["result"] = out
            st["stats"] = out.get("stats") or {}
            _progress(100, out.get("message") or "完成")
            _log(("✅ " if out.get("ok") else "⚠ ") + str(out.get("message") or ""))
            if not out.get("ok"):
                _set_error(str(out.get("message") or "建档未成功"))
        except Exception as e:                                    # noqa: BLE001
            _log("❌ 建档异常：%s: %s" % (type(e).__name__, e))
            _set_error("%s: %s" % (type(e).__name__, e))
        finally:
            elapsed = round(time.time() - st.get("started_at", time.time()), 1)
            st["running"] = False
            st["stage"] = "完成" if not st.get("error") else "失败"
            st["elapsed"] = elapsed
            st["finished_at"] = time.time()
            _log("⏱ 总用时 %.1f s" % elapsed)
            _thread_task.reset(_tok)

    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True, "task_id": tid}


def erp_push_rows_status(task_id: str = ""):
    """批量建档进度（与 /api/model3d/status 同构）。完成后 result 带 items/row_codes。"""
    st = _TASKS.get(task_id)
    if not st:
        return {"running": False, "log": [], "error": "", "pct": 0,
                "stage": "无活动任务", "elapsed": 0, "task_id": task_id, "result": None}
    elapsed = (st.get("elapsed")
               if (not st.get("running") and st.get("elapsed") is not None)
               else (round(time.time() - st.get("started_at", 0), 1)
                     if st.get("started_at") else 0))
    return {"running": bool(st.get("running")), "log": (st.get("log") or [])[-400:],
            "error": st.get("error") or "", "pct": st.get("pct") or 0,
            "stage": st.get("stage") or "", "elapsed": elapsed,
            "finished_at": st.get("finished_at"), "task_id": task_id,
            "result": (st.get("result") if not st.get("running") else None)}


def erp_sync(body: dict = None):
    """ERP → 本地六类主数据全量同步（只读）。

    body={dry_run:true} 只预览；body={datasets:["material", ...]} 限定范围，
    缺省为全部六类：material / unit_conversion / routing_master /
    routing_detail / material_density / unit_alias。
    """
    body = body or {}
    dry = bool(body.get("dry_run", False))
    r = _erp_call(_erp.sync_all, dry_run=dry, datasets=body.get("datasets"))
    if not dry:
        _refresh_engine_caches()          # 主数据变了 → 物料/单位/工序缓存全部热刷新
    return r


def erp_log(limit: int = 100):
    return {"rows": _erp_call(_erp.recent_logs, limit=limit)}


def erp_fill_bom(key: str, body: dict = None):
    """「ERP 补齐写入」：只按行 fid 调 ERP 接口 → 拿回 ERP 编号 → 按 fid 回填本地 BOM 行。

    口径（2026-11-03 用户明确，不自行发挥）：
      · 传参是 **fid**，ERP 接口返回 **ERP 编号**；不再按 match_key / 名称等其它字段匹配；
      · 返回的编号按 fid 对回本次复核树的行（fid → 部件下标），再写回 cad_parse_parts；
      · fid 缺失 / 缺分类编号 / 接口失败 / 没返回编号 都逐行明确报错，绝不静默成功；
      · 只补 ERP 编码，不改数量/用量/规格/材质。

    注意（数夫接口实际约束，已在界面上如实提示）：GetAutoCodeValue 除 fID 外还要求
    分类编号与长宽高；分类编号判不出的行会被**拦截并列出原因**（不发、不猜类别）,
    需人工在复核页「分类编号」列选好再补。

    body={dry_run:true}（默认）→ 只返回将发送的行与被拦下的原因；false → 真调接口并写库。
    """
    body = body or {}
    dry = bool(body.get("dry_run", True))
    k = str(key or "").strip()
    if not k:
        return {"ok": False, "mode": "fid_fill", "msg": "缺少 key（当前文件）"}
    if dry:
        # 只组报文、不打 ERP → 不占闸门名额。
        r = _erp_autocode_core(k, select_all=True, dry=True, force=False)
    else:
        # ★ 2026-11-14 P1-2：dry_run=false 才是真向数夫取号，与
        #   /api/erp/autocode 共用同一个闸门名（两条路径都消耗流水号）。
        from common import sync_guard as _sg
        ok, reason, wait = _sg.acquire(_ERP_AUTOCODE_GUARD, cooldown=5.0)
        if not ok:
            return {"ok": False, "mode": "fid_fill", "throttled": True,
                    "reason": reason, "retry_after": round(wait, 1),
                    "results": [], "blocked": [], "skipped": [],
                    "msg": ("⏳ 取号/补齐正在进行中，请稍候" if reason == "running"
                            else "⏳ 操作太频繁，请 %.0f 秒后再试" % max(1, wait))}
        try:
            r = _erp_autocode_core(k, select_all=True, dry=False, force=False)
        finally:
            _sg.release(_ERP_AUTOCODE_GUARD)
    if not isinstance(r, dict):
        return {"ok": False, "mode": "fid_fill", "msg": "ERP 补齐返回格式异常"}
    r["mode"] = "fid_fill"
    results = r.get("results") or []
    blocked = r.get("blocked") or []
    skipped = r.get("skipped") or []
    # 实际发出去的 = 全部候选行 - 被拦下的行（两种模式的结果里都含 blocked 行，统一口径）
    sent = max(0, len(results) - len(blocked))
    got = len([x for x in results if str(x.get("code") or "").strip()])
    written = int(r.get("persisted") or 0)
    r["stats"] = {"rows": len(results), "sent": max(0, sent),
                  "blocked": len(blocked), "skipped": len(skipped),
                  "got": got, "written": written, "changed": written}
    # 没有任何可发送行时给一句直白结论（前端据此禁用「确认写入」）
    if r.get("ok") and not blocked and not skipped and not results and not dry:
        r["ok"] = False
        r["msg"] = r.get("msg") or r.get("message") or "ERP 补齐：没有可补齐的行"
    return r


def erp_links(key: str):
    rows = _erp_call(_erp.load_links, key)
    return {"rows": list(rows.values())}


def erp_link(key: str, body: dict):
    """人工绑定：body={seq:行号, material_code:"ERP编码"}；编码传空 = 解除锁定。"""
    r = _erp_call(_erp.manual_link, key,
                  (body or {}).get("seq"), (body or {}).get("material_code"),
                  (body or {}).get("note", ""))
    _refresh_engine_caches()
    return r


# ---------- 应用用户 / 免密登录（2026-10-23）----------
# 口径：app_user 是本地用户表（user_code / user_name）；用户数据由 ERP 指定查询同步（只读）。
#       「登录」= 选择展示身份，免密、不做鉴权、不签发令牌。
from business_logic import biz_user as _user
from business_logic import biz_material as _mat
from business_logic import biz_process as _proc
from business_logic import biz_routing_sync as _route
from business_logic import biz_goods_sort as _gsort
from business_logic import biz_unit as _unit
from business_logic import biz_bom_template as _btpl


def user_list(q: str = "", limit: int = 500):
    """登录下拉：启用用户列表（按代码/姓名模糊查）。"""
    return _erp_call(_user.list_users, q=q, limit=limit)


# ---------- 应用物料库 / ERP 物料同步（2026-10-23）----------
# 口径：app_material 是本地物料库副本（goods_code / goods_name / 三单位 / 品牌 / 颜色 /
#       规格 / 换算 / 单价）；物料数据由 ERP 指定表单接口同步（只读），逻辑与用户同步一致。
def material_sync(body: dict = None):
    """ERP → app_material + material_master 同步（只读 ERP，只 upsert）。

    body={dry_run:true} 只预览；body={force:true} 本地已有数据也强制重新拉取。
    默认：app_material / material_master 都已齐才跳过；material_master 空/落后
    （旧库只清了页面表）仍会拉一次补齐。
    """
    body = body or {}
    out = _erp_call(_mat.sync_materials,
                    dry_run=bool(body.get("dry_run", False)),
                    force=bool(body.get("force", False)))
    # ★ 2026-11-07 G4：app_material 的 sort_name 是自动取号的分类索引输入，
    #   同步完不失效 → 120s 内取号可能挂到旧类别（ERP 无删除口，建错永久残留）。
    _after_erp_sync(out)
    # ★ 2026-11-28：material_master 也写了，MaterialDB 单例必须换代；
    #   否则页面/选料仍读旧 12 万（或旧 85 行）缓存。
    if (not out.get("dry_run")
            and int((out.get("stats") or {}).get("material_master_inserted") or 0) > 0):
        try:
            from backend.bom_master_data import reset_material_db
            reset_material_db()
        except Exception:                                      # noqa: BLE001
            pass
        try:
            from common import net_dims as _nd
            _nd.invalidate_material_lib_index()
            _nd.invalidate_erp_index()
        except Exception:                                      # noqa: BLE001
            pass
    return out


def material_list(q: str = "", limit: int = 500):
    """物料检索：唯一读 material_master（字段名兼容旧 app_material 响应）。"""
    return _erp_call(_mat.list_materials, q=q, limit=limit)


def material_price_lookup(body: dict = None):
    """缺口弹窗批量取价：按 material_master.match_key 精确查（PK 命中）。

    ★ 2026-11-25：旧前端逐个走 /api/table/material_master?q=...（六列 LIKE），
      12.3 万行下单次 4~8 秒，31 行串行直接卡一两分钟；这里一次精确批量。
    """
    body = body or {}
    keys = body.get("keys") or body.get("match_keys") or []
    if isinstance(keys, str):
        keys = [x for x in keys.split(",") if x.strip()]
    return _mat.price_lookup(keys)


def material_refresh_dims(body: dict = None):
    """物料库长宽高回填 + BOM 材料行净尺寸重算（只读本地 ERP 主档，不打 ERP 接口）。

    body={dry_run:true} 只预览；默认执行 app_material → material_master → cad_parse_parts。
    """
    from business_logic import biz_material_dims as _md
    body = body or {}
    return _erp_call(_md.refresh_all, dry_run=bool(body.get("dry_run", False)))


# ---------- 应用工序库 / ERP 工序同步（2026-10-23）----------
# 口径：app_process 是本地工序库副本（process_code / process_name / routing_code /
#       price）；工序数据由 ERP 指定表单接口同步（只读），逻辑与用户/物料同步一致。
def process_sync(body: dict = None):
    """ERP → app_process 同步（只读 ERP，只 upsert）。

    body={dry_run:true} 只预览；body={force:true} 本地已有数据也强制重新拉取。
    默认：本地 app_process 有数据 → 跳过拉取，返回「拉取数据 0 条」。
    """
    body = body or {}
    out = _erp_call(_proc.sync_processes,
                    dry_run=bool(body.get("dry_run", False)),
                    force=bool(body.get("force", False)))
    _after_erp_sync(out)          # 工序代号映射变了 → ERP 对应校验不能拿旧缓存
    return out


def process_list(q: str = "", limit: int = 500):
    """工序检索：按代号/名称/工艺路线编号模糊查。"""
    return _erp_call(_proc.list_processes, q=q, limit=limit)


# ---------- 工艺路线明细 / ERP 制程同步（2026-11-04）----------
# 口径：routing_detail 的 ERP工序代号 / ERP制程代号 / 制程名称由数夫
#       BOM009_FrmMRouting 回填；工艺路线编号固定 'product:*'（通配产品路线）。
#       只 upsert，不删本地行；本地单价/工时不动。
def routing_sync(body: dict = None):
    """ERP → routing_detail 同步（固定 product:*，只 upsert）。

    body={dry_run:true} 只预览；body={force:true} 已填的 ERP 代号也按 ERP 覆盖。
    默认：ERP 工序代号/制程代号只补空；制程名称按 ERP 刷新；缺的工序自动新增（单价/工时待补）。
    """
    body = body or {}
    out = _erp_call(_route.sync_routing,
                    dry_run=bool(body.get("dry_run", False)),
                    force=bool(body.get("force", False)))
    # routing_detail 的 proc_name 被 reload_ref_data 灌成工序别名缓存，改了必须热刷新
    _after_erp_sync(out)
    return out


# ---------- 新增制程资料（数夫 MRoutingData_Inter，2026-11-04）----------
# 口径：制程是 ERP 主数据，本接口只写 ERP、不写本地 routing_detail（明细表只存工序行）。
#       body={"item":{fMRCode,fMRName,...}, "dry_run":true/false}
def routing_save(body: dict = None):
    """新增一条制程到 ERP（MRoutingData_Inter）。dry_run=true 只回显将发送的 payload。"""
    from business_logic import biz_routing_save as _route_save
    body = body or {}
    return _erp_call(_route_save.save_routing,
                     item=body.get("item") or {k: v for k, v in body.items()
                                               if k != "dry_run"},
                     dry_run=bool(body.get("dry_run", False)))


# ---------- 产品类别树（2026-10-26；2026-10-29 加货品类型 fgoodstype）----------
# 口径：goods_sort 是本地产品类别树副本（fsortcode / fsortname / fpsortcode / fgoodstype）；
#       类别数据由 ERP 表单接口同步（只读），逻辑与用户/物料/工序同步一致。
#       fgoodstype（1产品/2材料/3部件…）用来把一棵树拆成基础数据页的三个类别标签页。
def goods_sort_sync(body: dict = None):
    """ERP → goods_sort 同步（只读 ERP，只 upsert）。

    body={dry_run:true} 只预览；body={force:true} 绕过快照强制重拉 ERP。
    ★ 2026-11-06（用户「同步类别失效」）：默认不再「本地有数据就跳过」——
      每次都真比对增量 upsert（ERP 有/变 → 新增/更新）；速度靠进程内快照
      （_SNAPSHOT_TTL=300s 内复用上次拉取结果，不重复打 ERP）。
    """
    body = body or {}
    # ★ 2026-11-06（用户「不允许连续点击，需要控制」）：互斥 + 冷却。
    #   前端按钮禁用只挡住单页连点，多标签页/刷新重放/直接 POST 都绕得过去，
    #   所以闸门放服务端；被拦时返回 ok=false + throttled，不排队、不并发打 ERP。
    from common import sync_guard as _sg
    ok, reason, wait = _sg.acquire("goods_sort_sync", cooldown=5.0)
    if not ok:
        return {"ok": False, "throttled": True, "reason": reason,
                "retry_after": round(wait, 1),
                "message": ("⏳ 同步正在进行中，请稍候" if reason == "running"
                            else "⏳ 操作太频繁，请 %.0f 秒后再试" % max(1, wait)),
                "stats": {}, "errors": [], "warnings": []}
    try:
        _res = _erp_call(_gsort.sync_goods_sort,
                         dry_run=bool(body.get("dry_run", False)),
                         force=bool(body.get("force", False)))
    finally:
        _sg.release("goods_sort_sync")
    # ★ 2026-11-05：goods_sort 变 → sort_index 分类索引缓存立即失效
    try:
        from business_logic.biz_erp_autocode import invalidate_sort_index
        invalidate_sort_index()
    except Exception:                                     # noqa: BLE001
        pass
    # ★ 2026-11-13：基础数据页的类别下拉缓存（只读 goods_sort）也要跟着失效
    try:
        from common import generic_table_api as _ti
        _ti.reset_sort_options_cache()
    except Exception:                                     # noqa: BLE001
        pass
    return _res


def goods_sort_list(q: str = "", limit: int = 2000):
    """产品类别检索：按代号/名称/上级代号模糊查（扁平行，前端可自递归成树）。"""
    return _erp_call(_gsort.list_goods_sort, q=q, limit=limit)


def goods_sort_tree(q: str = "", limit: int = 5000):
    """产品类别树：按 fpsortcode 递归成嵌套树（含环检测，孤儿归根）。"""
    return _erp_call(_gsort.tree_goods_sort, q=q, limit=limit)


# ---------- BOM 模板（2026-11-23；ERP BOM091_FrmBOMTemplateMng / Mst）----------
# 口径（用户「通用接口加个BOM模板，加个表，然后拉取ERP按钮拉取，基础数据也多个表格展示」）：
#   bom_template 是 ERP BOM 模板的本地只读副本（模板代号/名称/审核状态/建立日期/审核人），
#   只做 upsert，不删除本地行；页面展示走通用表接口，这里只提供同步与查询两个入口。
def bom_template_sync(body: dict = None):
    """ERP → bom_template 同步（只读 ERP，只 upsert）。body={dry_run:true} 只预览。"""
    body = body or {}
    from common import sync_guard as _sg
    ok, reason, wait = _sg.acquire("bom_template_sync", cooldown=5.0)
    if not ok:
        return {"ok": False, "throttled": True, "reason": reason,
                "retry_after": round(wait, 1),
                "message": ("⏳ 同步正在进行中，请稍候" if reason == "running"
                            else "⏳ 操作太频繁，请 %.0f 秒后再试" % max(1, wait)),
                "stats": {}, "errors": [], "warnings": []}
    try:
        return _erp_call(_btpl.sync_bom_template,
                         dry_run=bool(body.get("dry_run", False)),
                         force=bool(body.get("force", False)))
    finally:
        _sg.release("bom_template_sync")


def bom_template_list(q: str = "", limit: int = 2000):
    """BOM 模板检索：按代号/名称/审核人模糊查。"""
    return _erp_call(_btpl.list_bom_template, q=q, limit=limit)


# ---------- 单位别名库 / ERP 单位同步（2026-11-04）----------
# 口径：unit_alias 是「单位名称 → 内部归一键」的翻译表，算价链路靠它把中文写法
#       （公斤/张/包）归一到 unit_conversion 认识的键。ERP 的单位代号（PCS/SET…）
#       和本地内置键（piece/set…）写法不同，**默认只补本地没有的别名，同名不同代号
#       只报冲突不覆盖** —— 一覆盖就会让既有换算查不到、材料费静默记 0。
#       要按 ERP 覆盖得显式 force=true（界面按住 Shift 点本按钮）。
def unit_sync(body: dict = None):
    """ERP → unit_alias 同步（只读 ERP，只 upsert）。

    body={dry_run:true} 只预览；body={force:true} 同名别名的代号也按 ERP 覆盖。
    """
    body = body or {}
    out = _erp_call(_unit.sync_units,
                    dry_run=bool(body.get("dry_run", False)),
                    force=bool(body.get("force", False)))
    # ★ 2026-11-07 G4：别名表改了必须让算价立即生效，不重启服务。
    #   旧判据漏了「force 覆盖(updated>0)」「部分失败(ok=False 但已提交)」，
    #   又会误刷「dry_run 预览」——统一交给 _after_erp_sync。
    _after_erp_sync(out)
    return out


def unit_list(q: str = "", limit: int = 500, offset: int = 0):
    """单位别名检索：按单位名称/代号模糊查；offset 分页供前端下拉懒加载。"""
    return _erp_call(_unit.list_units, q=q, limit=limit, offset=offset)


# ---------- 单位编号化（2026-11-07：前端显示名称 / 数据库存编号 / ERP对应状态）----------
# 用户口径：「得转换为单位别名的单位，前端显示名称，数据库存编号，把 erp 同步下来的
#   单位全部都替换，别名就是编号，然后多个状态，erp对应，erp未对应」。
#   · 别名表 unit_alias.alias = 名称（前端显示），unit_alias.unit = 编号（库里存）；
#   · material_master 的三个单位列一律存编号，ERP 回填 / 价格导入 / 表格写入都先转编号；
#     ★ unit_conversion 的 from_unit/to_unit 是主键一部分，绝不编号化（旧规则会查不到、
#       还会插出重复行），那张表由 UnitDB.norm_unit 自行归一；
#   · 每个值带状态 erp对应（编号能在 erp_dict_unit 里找到）/ erp未对应 / 未填。
def unit_alias_map():
    """单位下拉 + 显示名 + ERP对应状态的一份完整字典（前端预热用）。

    返回 [{code, name, alias, state, label, erp_code, erp_name, color}]；
    code 为库里该存的值，name 为界面该显示的值。读不到字典时返回空数组。
    """
    try:
        return {"ok": True, "rows": _unit.unit_options(),
                "code_to_name": _unit.code_alias_map()}
    except Exception as e:                                       # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, str(e)[:200]),
                "rows": [], "code_to_name": {}}


def unit_normalize_material(body: dict = None):
    """把存量中文/ERP 单位写法全部替换为编号（幂等）。

    body={dry_run:true} 只预览；默认真正写库。识别不了的值（㎡、元/个 等复合写法）
    保留原值并列进 unmatched，界面按「ERP未对应」提示人工处理。
    """
    body = body or {}
    out = _erp_call(_unit.convert_material_units, dry_run=bool(body.get("dry_run", False)))
    if out.get("ok") and out.get("replaced"):
        _unit.reset_alias_cache()
        _refresh_engine_caches()
    return out


# ---------- 类别新增 / BOM 类别分析与绑定（2026-11-04，数夫写型 action SortData_Inter）----------
# 口径：这是**全程序唯一一处允许往 ERP 写主数据**的通道 —— 新增产品类别，别处照旧只读。
#       「不猜类别」红线在这里同样生效：判不出的行只列出来给人挑，绝不编一个代号发过去；
#       已在本地类别表里的代号一律不重发（数夫按代号判重，重发等于改别人已有的名字）。
#       地址/账号继承 erp_api（同一台数夫、同一套 Basic Auth），本通道只覆盖 path，
#       不落任何新凭证，接口状态里也绝不回显账号密码。
from business_logic import biz_erp_sort_save as _sortsave


def _sort_rows_for(key):
    """分析行 = 库里存的那份 parts（唯一写得回去的东西），不是重建出来的树。

    两个口径（2026-11-04 用户修「派生行也是入库的」后统一了）：
      ① 全按 parts 下标给 index —— 自动派生行（_selfmat）也给，因为 detach_derived_rows
        现在会收集旧派生行业务字段快照（sort_code/erp_material_code 等），重派生后继承回来，
        绑得住；
      ② 行名对不上仍跳过 —— 下标漂时宁可少写也别把 A 的编号绑到 B 上。
    """
    rec = m.db_load_parse(key) or {}
    rows = []
    for i, p in enumerate(rec.get("parts") or []):
        d = dict(p)
        # ★ 2026-11-04：不再用 auto 跳过 —— 派生行也给 index
        d["index"] = i
        d["part_idx"] = i
        rows.append(d)
    return rows


def _sort_api_note():
    """接口就绪情况 —— 只回地址与路径，凭证一个字段都不回。"""
    cfg = _sortsave.sort_save_cfg()
    base = str(cfg.get("base_url") or "").strip()
    path = str(cfg.get("path") or "").strip()
    return {"ready": bool(base), "url": (base.rstrip("/") + path) if base else "",
            "message": "" if base else
                       "未配置 ERP 地址：请先在基础数据页填好接口地址（erp_api.base_url）"}


def _sort_analyze_core(key):
    if not key:
        raise ValueError("缺少 key（当前文件）")
    plan = _sortsave.plan_categories(_sort_rows_for(key))
    plan["key"] = key
    plan["api"] = _sort_api_note()
    return plan


def _sort_rows_all(files=None):
    """全库行：所有解析结果的 parts 拼成一份（每行带 file 与文件内 part_idx）。

    为什么要拼成一份：类别是**全厂主数据**，同一类东西在 26 张图上叫同一个名字
    只能建一个类别。按文件逐个分析会把「多层板」建 26 遍（2026-11-04 实测的
    038/043/047 三个重复就是这么来的）。拼起来后 plan_categories 的
    「按（类型, 名字）聚合」天然完成去重。
    """
    want = [str(x).strip() for x in (files or []) if str(x or "").strip()]
    if want:
        keys = want
    else:
        keys = []
        for row in (m.db_list_parse() or []):
            k = str((row[0] if isinstance(row, (list, tuple)) else row) or "").strip()
            if k:
                keys.append(k)
    rows, used_keys = [], []
    for k in keys:
        rec = m.db_load_parse(k) or {}
        parts = list(rec.get("parts") or [])
        if not parts:
            continue
        used_keys.append(k)
        for i, p in enumerate(parts):
            d = dict(p)
            d["index"] = i
            d["part_idx"] = i
            d["file"] = k
            rows.append(d)
    return rows, used_keys


def _sort_analyze_all_core(files=None, min_rows=2):
    """全库 BOM → 分类 → 去重 → 待建/候选/判不出 四份清单（只读，不发 ERP）。"""
    rows, keys = _sort_rows_all(files)
    plan = _sortsave.plan_categories_global(rows, min_rows=min_rows)
    plan["files"] = keys
    plan["api"] = _sort_api_note()
    return plan


def _sort_create_core(items, dry_run=True, sync=False):
    """人工/清单批量新增类别 → 闸门 →（可选）发 ERP。

    每条都过 make_category：类型合法、名字像类别名、父级真实存在、代号不重发 ——
    分析器已经生成的条目也重新过一遍，因为「前端传来的类别行」不可信（可能被人改过）。
    sync=True（2026-11-05 全库批量新增）：发成功后自动回读 ERP 类别树，
    否则界面上刚建的类别要等下一次手动同步才看得见（用户实报「ERP 没看到数据」）。
    """
    ss = _sortsave
    rows, problems = [], []
    for it in (items or []):
        it = dict(it or {})
        made, note = ss.make_category(
            it.get("fGoodsType") or it.get("goods_type") or "",
            it.get("fSortName") or it.get("sort_name") or it.get("name") or "",
            it.get("fPSortCode") or it.get("parent_code") or "",
            it.get("fSortCode") or it.get("sort_code") or "")
        if made:
            rows.append(made)
        else:
            problems.append(note)
    res = ss.post_save(rows, dry_run=dry_run)
    res["rejected"] = problems
    if problems and not rows:
        res["ok"] = False
        res["message"] = "没有可发的类别：" + "；".join(problems[:3])
    if sync and not dry_run and res.get("ok") and (res.get("sent") or []):
        try:
            s = _gsort.sync_goods_sort(force=True)
            res["sync"] = {"ok": bool(s.get("ok")), "message": s.get("message") or "",
                           "total": (s.get("stats") or {}).get("total")}
        except Exception as e:                                    # noqa: BLE001
            res["sync"] = {"ok": False, "message": "回读类别树失败：%s" % str(e)[:160]}
    return res


def _sort_apply_core(key, dry_run=True, force=False, bind_only=False):
    """一键跑通：分析这张图 → 新建类别发 ERP → 回读类别树 → 把分类编号绑回 BOM 行。

    dry_run=True（默认）只出「将会发什么、将会绑哪些行」，一个字节都不往外写。
    真发的顺序不能换：先问 ERP 要最新类别树（拦重复代号）→ 发新类别 →
    再回读一次（新代号要在本地看得见）→ 最后才写 sort_code（号没发成功就不许绑）。

    ★ 2026-11-23（用户口径）bind_only=True：只按规则绑 **ERP 现有类别** ——
      跳过 post_save（一个类别都不新建、不碰 SortData_Inter），create 清单只作为
      「缺类别、需人工处理」的数量回传（create_skipped）。判不出的行照旧只列 blocked。
    """
    ss = _sortsave
    plan = _sort_analyze_core(key)
    out = {"ok": True, "key": key, "dry_run": bool(dry_run), "plan": plan,
           "api": plan.get("api") or {}, "push": None, "sync": None,
           "bind_only": bool(bind_only), "create_skipped": 0,
           "planned": 0, "written": 0, "persist_ok": False, "persist_msg": "",
           "message": ""}
    if not plan.get("index_ok") and not force:
        out.update(ok=False, stage="index",
                   message="本地类别表读不到（%s）：先去基础数据页同步「产品类别树」。"
                           "看不到现有类别就拦不住重号，这一批不往外发。"
                           % (plan.get("index_message") or "表是空的"))
        return out
    # bind_only 不新建类别、不碰 SortData_Inter → ERP 地址没配也能把现有类别绑上
    if not out["api"].get("ready") and not dry_run and not bind_only:
        out.update(ok=False, stage="api", message=out["api"].get("message") or "")
        return out

    create_all = plan.get("create") or []
    # bind_only：只绑现有类别。缺的类别不新建，只把数量回传（人工去建/去复核页挑）。
    create = [] if bind_only else create_all
    out["create_skipped"] = len(create_all) if bind_only else 0
    res = ss.post_save(create, dry_run=dry_run) if create else {
        "ok": True, "sent": [], "skipped": [], "url": "", "request": None,
        "message": ("只绑现有类别：%d 个缺失类别未新建" % len(create_all))
        if bind_only and create_all else "没有要新增的类别"}
    sent = {str(x.get("fSortCode") or "").strip().lower() for x in (res.get("sent") or [])}
    out["push"] = {"sent": res.get("sent") or [], "skipped": res.get("skipped") or [],
                   "succeed": res.get("succeed"), "status": res.get("status"),
                   "url": res.get("url") or "", "message": res.get("message") or "",
                   "request": res.get("request")}
    if create and not res.get("ok"):
        # 一个类别都没发出去 → 一个新号都不许绑（绑了就是给 BOM 挂一个 ERP 里不存在的号）
        out.update(ok=False, stage="push", message=res.get("message") or "新增类别失败")
        return out

    # 要绑的行：① 判到现有类别的；② 这次真的发成功了的新类别盖到的行
    # expect_name 一起带上：写库那一步要核行名，下标漂了宁可拦下不绑错（见 persist_sort_codes）
    wanted = [{"index": r.get("part_idx"), "sort_code": r.get("sort_code"),
               "expect_name": r.get("name") or ""}
              for r in (plan.get("bind") or []) if r.get("part_idx") is not None]
    for c in create:
        if str(c.get("fSortCode") or "").strip().lower() not in sent:
            continue
        wanted += [{"index": r.get("part_idx"), "sort_code": c.get("fSortCode"),
                    "expect_name": r.get("name") or ""}
                   for r in (c.get("rows") or []) if r.get("part_idx") is not None]
    seen_idx, writes = set(), []
    for w in wanted:
        if w["index"] in seen_idx:
            continue
        seen_idx.add(w["index"])
        writes.append(w)
    out["planned"] = len(writes)
    # 判到类别但没有写回落点的行（自动派生的封边条/基材/油漆、装配行）：不写库，
    # 但要在结果里点名 —— 否则界面上「写回 0 行」看着像失败了。
    out["no_locator"] = sum(1 for r in (plan.get("bind") or [])
                            if r.get("part_idx") is None)
    out["no_locator"] += sum(1 for c in create for r in (c.get("rows") or [])
                             if r.get("part_idx") is None)

    if dry_run:
        out["stage"] = "preview"
        out["message"] = (
            ("预览：只绑现有类别 %d 行（%d 个缺失类别不新建）" % (len(writes), out["create_skipped"]))
            if bind_only else
            ("预览：将新增 %d 个类别（实发 %d 个）、绑定 %d 行分类编号"
             % (len(create), len(res.get("sent") or []), len(writes))))
        return out

    # 回读类别树：新代号要在本地看得见，否则下一次分析又会把它们当「要新建」重复发
    try:
        sync = _gsort.sync_goods_sort(force=True)
        out["sync"] = {"ok": bool(sync.get("ok")), "mode": sync.get("mode"),
                       "message": sync.get("message") or "",
                       "total": (sync.get("stats") or {}).get("total")}
    except Exception as e:                                        # noqa: BLE001
        out["sync"] = {"ok": False, "message": "回读类别树失败：%s: %s"
                       % (type(e).__name__, str(e)[:160])}

    if writes:
        w = ss.persist_sort_codes(key, writes)
        out["written"] = int(w.get("written") or 0)
        out["persist_ok"] = bool(w.get("ok"))
        out["persist_msg"] = w.get("msg") or ""
        out["persist_skipped"] = w.get("skipped") or []
    out["stage"] = "applied"
    out["ok"] = bool(res.get("ok")) and (out["persist_ok"] or not writes)
    _head = (res.get("message") or "")
    if bind_only and out["create_skipped"]:
        _head = "只绑现有类别（%d 个缺失类别未新建）" % out["create_skipped"]
    elif bind_only:
        _head = "按规则绑定 ERP 现有类别（未新建任何类别）"
    out["message"] = "%s；绑定分类编号 %d 行%s" % (
        _head, out["written"],
        ("（另有 %d 行本来就是这个号）" % (out["planned"] - out["written"]))
        if out["planned"] > out["written"] else "")
    if out["persist_msg"]:
        out["message"] += "｜" + out["persist_msg"]
    return out


def goods_sort_analyze(body: dict = None):
    """分析一张图纸的 BOM 类别：能绑现有类别 / 要新建类别 / 判不出（要人工挑）三份清单。

    body={key} —— 行取解析结果 parts（唯一能写回 sort_code 的那份数据），
    判类口径与「ERP 复核取号」完全相同（biz_erp_autocode.resolve_sort_code 三级判定）。
    """
    body = body or {}
    return _erp_call(_sort_analyze_core, str(body.get("key") or "").strip())


def goods_sort_create(body: dict = None):
    """往 ERP 新增类别（SortData_Inter）。

    body={items:[{fGoodsType,fSortCode,fSortName,fPSortCode}...], dry_run:bool, sync:bool}
      · 默认 dry_run=true：只过闸门 + 组包给人看，不打接口；
      · 代号留空 → 按「父级前缀 + 流水」生成；父级留空 → 挂该货品类型的大类根；
      · 类型只能 1 产品 / 2 材料 / 3 部件，名字不像类别名的一律拦下（ERP 是全厂主数据）；
      · sync=true → 发成功后立刻回读 ERP 类别树（界面马上看得见新类别）。
    """
    body = body or {}
    items = body.get("items")
    if isinstance(items, dict):
        items = [items]
    if not items and (body.get("sort_name") or body.get("fSortName") or body.get("name")):
        items = [body]
    return _erp_call(_sort_create_core, items or [],
                     dry_run=bool(body.get("dry_run", True)),
                     sync=bool(body.get("sync", False)))


def _sort_bind_rest_core(dry_run=True, min_rows=2):
    """判不出的行 → 新建/复用「其它」兜底类别 → 全部绑上（2026-11-05 用户口径）。

    「225 行判断不出来就触发新增一个其它类绑定即可」——不再让人逐行挑：
      ① 全库分析把 blocked（编码 / 规格串 / 图纸页名 / 单件专名）捞出来；
      ② `ensure_other_category` 在材料根下建「其它」（已有同类就复用，不重复建）；
      ③ 按文件把 sort_code 写回解析结果。
    只动 sort_code，不碰数量/用量/ERP 物料编号。
    """
    rows, keys = _sort_rows_all(None)
    plan = _sortsave.plan_categories_global(rows, min_rows=min_rows)
    blocked = [b for b in (plan.get("blocked") or [])
               if b.get("file") and b.get("part_idx") is not None]
    bind_rows = [b for b in (plan.get("bind") or [])
                 if b.get("file") and b.get("part_idx") is not None
                 and _sortsave._s(b.get("sort_code"))]
    out = {"ok": True, "dry_run": bool(dry_run), "planned": len(blocked),
           "bind_rows": len(bind_rows), "files": len(keys), "code": "",
           "written": 0, "written_bind": 0, "note": "",
           "api": _sort_api_note(), "sync": None, "problems": [], "message": ""}
    if not blocked and not bind_rows:
        out["message"] = "没有要兜底绑定的行（%s）" % (plan.get("message") or "")
        return out
    code, note = _sortsave.ensure_other_category("2", dry_run=dry_run)
    out["code"], out["note"] = code, note
    if not code:
        out["ok"] = False
        out["message"] = note
        return out
    if dry_run:
        out["message"] = ("预览：%d 行判不出的将绑到兜底类别 %s（%s）；另 %d 行已判到类别待写回"
                          % (len(blocked), code, note, len(bind_rows)))
        return out
    # 先回读类别树，让新建的兜底类在本地可见（下次 ensure 就复用它，不再新建）
    try:
        s = _gsort.sync_goods_sort(force=True)
        out["sync"] = {"ok": bool(s.get("ok")), "message": s.get("message") or "",
                       "total": (s.get("stats") or {}).get("total")}
    except Exception as e:                                        # noqa: BLE001
        out["sync"] = {"ok": False, "message": "回读类别树失败：%s" % str(e)[:160]}
    by_file, bind_by_file = {}, {}
    for b in blocked:
        by_file.setdefault(b["file"], []).append(
            {"index": b["part_idx"], "sort_code": code, "expect_name": b.get("name") or ""})
    for b in bind_rows:
        bind_by_file.setdefault(b["file"], []).append(
            {"index": b["part_idx"], "sort_code": _sortsave._s(b.get("sort_code")),
             "expect_name": b.get("name") or ""})
    total, total_bind, problems = 0, 0, []
    for f, ws in by_file.items():
        r = _sortsave.persist_sort_codes(f, ws)
        total += int(r.get("written") or 0)
        problems += (r.get("skipped") or [])
    for f, ws in bind_by_file.items():
        r = _sortsave.persist_sort_codes(f, ws)
        total_bind += int(r.get("written") or 0)
        problems += (r.get("skipped") or [])
    out["written"] = total
    out["written_bind"] = total_bind
    out["problems"] = problems[:20]
    out["problem_count"] = len(problems)
    out["message"] = ("兜底类别 %s：%d 行判不出的已绑到它（写回 %d 行）"
                      "；另 %d 行判到类别的也写回 %d 行（%d 个文件）"
                      % (code, len(blocked), total, len(bind_rows), total_bind,
                         len(set(list(by_file) + list(bind_by_file))))
                      + ("；拦下 %d 条" % len(problems) if problems else ""))
    return out


def goods_sort_bind_rest(body: dict = None):
    """判不出类别的行统一绑到「其它」兜底类别（用户口径：不用人工挑，建一个其它类绑定即可）。

    body={dry_run:true} 只预览（默认）；dry_run:false 真写解析结果。
    """
    body = body or {}
    try:
        min_rows = max(1, int(body.get("min_rows") or 2))
    except (TypeError, ValueError):
        min_rows = 2
    return _erp_call(_sort_bind_rest_core,
                     bool(body.get("dry_run", True)), min_rows)


def goods_sort_apply_all(body: dict = None):
    """全库 BOM 一次性新增到 ERP（2026-11-05 用户口径：不要按钮、不要勾选，一次跑到底）。

    内部一次做完：全库分析 → 按「类型 + 名字」去重 → 词表命中的直接建 +
    形态合规的候选一起发 SortData_Inter → 自动回读类别树。
    body={min_rows:2, dry_run:false}；dry_run=true 只组包看会发什么。
    红线仍在：名字是编码/规格串/图纸页名的行（blocked）一律不发；
    只出现 1 次的单件专名默认不收（min_rows=2），要放行得显式把 min_rows 调到 1。
    """
    body = body or {}
    try:
        min_rows = max(1, int(body.get("min_rows") or 2))
    except (TypeError, ValueError):
        min_rows = 2
    dry_run = bool(body.get("dry_run", False))
    try:
        plan = _sort_analyze_all_core(None, min_rows)
    except Exception as e:                                        # noqa: BLE001
        return {"ok": False, "stage": "analyze", "message": "全库分析失败：%s" % str(e)[:200]}
    items = []
    for c in (plan.get("create") or []):
        items.append({k: c.get(k) for k in
                      ("fGoodsType", "fSortCode", "fSortName", "fPSortCode")})
    for c in (plan.get("candidates") or []):
        if not c.get("sendable"):
            continue
        items.append({k: c.get(k) for k in
                      ("fGoodsType", "fSortCode", "fSortName", "fPSortCode")})
    out = {"ok": True, "stage": "apply", "dry_run": dry_run,
           "stats": plan.get("stats") or {}, "files": plan.get("files") or [],
           "planned": len(items), "create": items,
           "api": plan.get("api") or {}, "result": None, "message": ""}
    if not items:
        out["message"] = "全库可建的类别已经全部建完，没有要新增的（%s）" % (plan.get("message") or "")
        return out
    res = _erp_call(_sort_create_core, items, dry_run=dry_run, sync=True)
    out["result"] = res
    out["ok"] = bool(res.get("ok"))
    out["sent"] = res.get("sent") or []
    out["skipped"] = res.get("skipped") or []
    out["sync"] = res.get("sync") or {}
    out["message"] = ("一次性新增 %d 个类别：%s" % (len(res.get("sent") or []),
                                                res.get("message") or ""))
    return out


def goods_sort_merge(body: dict = None):
    """重复类别归类 / 清除 / 修改合并（2026-11-05）。

    body={dry_run:true} 只预览；dry_run:false 真执行（单事务 + 生成回滚 SQL）。
    「同名」不等于「重复」：只有同类别名 + 同货品类型 + 同父级才算真重复并清除；
    同名但分属标准材料树 / 外协工艺树的，只在判定层归一到主号，数据一行不删。
    """
    body = body or {}
    try:
        from business_logic import biz_goods_sort_merge as _merge
    except Exception as e:                                        # noqa: BLE001
        return {"ok": False, "message": "合并模块不可用：%s" % e}
    dry = bool(body.get("dry_run", True))
    return _erp_call(_merge.plan if dry else _merge.apply)


def erp_material_apply_all(body: dict = None):
    """全库 BOM 材料行 → 去脏 → 按分类编号取品号 → 一次性插入 ERP 材料资料（2026-11-05）。

    用户口径「去除错误数据，用分类编号获取到品号编号后，一次性触发插入材料的数据」，
    2026-11-05 补充口径「物料表品号唯一、解析里有找到就匹配上没有在缺口补充、
    BOM 表可重复」→ 先按品名双源查 ERP（有=绑现号不插），已取号未建档的行用现号补
    建档，未命中才缺口取号插入，最后把品号绑回解析行（block_names 挡住已删错误品名）：
    body={dry_run:true, rounds:1, limit:300, files:[key...]}
      · dry_run=true（默认）只清洗 + 取号（只读）+ 组包预览，**不发 GoodsInter**；
      · dry_run=false 一次调用内跑完「清洗 → GetAutoCodeValue 按分类取号 →
        本地递增分配不重复品号 → 一次性 POST GoodsInter（fGoodsType=2 材料）→
        回读 ERP 货品资料校验」，无前端按钮/勾选（与 /api/goods-sort/apply-all 同口径）；
      · rounds：保留参数（真实写入已改为一次分配到位，见下），不再多轮重发；
      · limit：最多插多少条（安全阀）。

    ★ 2026-11-05 实测修正（重要）：
      ① 建材料**不能**用 FGData_Inter —— 那是「产品资料保存」接口，报文没有 fGoodsType，
         ERP 会把货品归到 fGoodsType=1（产品桶）、丢弃 fSortCode、不进材料主表
         BOM005_RMMst → 用户在 ERP 材料页看不到，且取号流水永不前进（缺口补不完）。
         改用 GoodsInter（货品资料接口）：fGoodsType=2 + fcflag=1 + fSortCode
         → 实测建成材料、挂上分类、进材料主表 ✅。
      ② GetAutoCodeValue 对新建分类**恒返回同一个号**，建档+审核后也不推进
         → 同分类多个材料靠**本地递增**（末 6 位流水 +1）分配，且递增候选号先回读
         ERP 确认未被占用（品号是唯一键）。

    错误数据两处都挡：①《材料资料保存接口文档》示例里的随机假值
    （cvjh / qjvy / 654321.123456 …，该文档实际是产品资料保存的副本）绝不进报文；
    ② BOM 脏行（占位/待核价、编码或规格串当名称、已有 ERP 品号、重复行、判不出
    分类编号的行）一律拦下 —— 分类编号判不出绝不猜（同 biz_erp_autocode 红线）。
    """
    body = body or {}
    dry = bool(body.get("dry_run", True))
    try:
        rounds = max(1, int(body.get("rounds") or 1))
    except (TypeError, ValueError):
        rounds = 1
    try:
        limit = max(1, int(body.get("limit") or 300))
    except (TypeError, ValueError):
        limit = 300
    files = body.get("files") or []
    if isinstance(files, str):
        files = [files]
    rows, _used = _sort_rows_all(files)
    from business_logic import biz_erp_material_save as _msave
    return _erp_call(_msave.apply_all, rows,
                     dry_run=dry, rounds=rounds, limit=limit,
                     block_names=body.get("block_names"))


def goods_sort_analyze_all(body: dict = None):
    """全库 BOM 类别分析：所有解析结果 → 分类 → 去重 → 待建/候选/判不出。

    body={files?:[key...], min_rows?:2}
      · 不传 files = 全库所有解析结果（26 个文件一遍扫完）；
      · 返回 create（词表命中，可直接建）/ candidates（形态合规但词表没命中，
        全库出现 ≥min_rows 行，交给人勾选）/ bind / blocked；
      · 只读，不写 ERP、不写库。
    """
    body = body or {}
    files = body.get("files") or []
    if isinstance(files, str):
        files = [files]
    try:
        min_rows = int(body.get("min_rows") or 2)
    except (TypeError, ValueError):
        min_rows = 2
    return _erp_call(_sort_analyze_all_core, files, max(1, min_rows))


def goods_sort_apply(body: dict = None):
    """一键把这张图的 BOM 类别跑通：分析 → 新类别发 ERP → 回读类别树 → 绑回 sort_code。

    body={key, dry_run:bool(默认 true), force:bool}
      · dry_run=true 只回「将发哪些类别、将绑哪些行」，不写 ERP、不写库；
      · force=true 才允许在本地类别表读不到时继续（重号拦不住，默认拦）；
      · 发失败的类别不会被绑（BOM 上不挂 ERP 里不存在的号）；
      · 判不出的行只出现在 blocked 清单里，由人在复核页挑，程序不代挑。
    """
    body = body or {}
    key = str(body.get("key") or "").strip()
    if not key:
        return {"ok": False, "message": "缺少 key（当前文件）"}
    return _erp_call(_sort_apply_core, key,
                     dry_run=bool(body.get("dry_run", True)),
                     force=bool(body.get("force", False)),
                     bind_only=bool(body.get("bind_only", False)))


# ★ 2026-11-16 删除：部件结构模板接口（part_template_tree / part_template_import）。
#   用户口径「页面 + 解析补下阶一起删」：对应配置段 part_template、模板表、
#   biz_part_template / biz_part_name_match 模块与前端入口一并下线。


# ---------- ERP 单价入库（2026-10-29）----------
# 用户口径：ERP 导出的「品号 / 单价」表要把单价写进物料库，
# 外购材料才不会一直挂「待补单价」。板材按**张**计价、用量仍按㎡，
# 由物料级换算（1张=长×宽㎡）桥接——复用系统既有的双单位机制。
def _bpi():
    """惰性取单价导入模块（模块缺失/导入失败都不拖垮整个 API）。"""
    from business_logic import biz_price_import as m
    return m


def price_report():
    """当前物料库里 3/6/9 开头（ERP 品号）的单价现状。"""
    try:
        m = _bpi()
        rows = m.price_report()
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"读取单价现状失败：{type(e).__name__}: {e}")
    return {"ok": True, "rows": rows, "total": len(rows)}


def price_import(body: dict = None):
    """从 ERP 单价 CSV 写单价进物料库。

    body={path:"D:/xxx/单价.csv"} 指定文件；body={dry_run:true} 只解析不落库。
    落库内容：单价、计价单位(采购单位)、单价依据；**不动**品名/规格/类别。
    同时按规格备注建「㎡→张」换算（板材按张计价、用量按㎡）。
    """
    body = body or {}
    try:
        m = _bpi()
        path = (body.get("path") or "").strip()
        if not path:
            raise HTTPException(400, "缺少 path（ERP 单价 CSV 路径）")
        stat = m.import_price_csv(path, dry_run=bool(body.get("dry_run", False)))
    except HTTPException:
        raise
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"导入单价失败：{type(e).__name__}: {e}")
    return stat


def user_sync(body: dict = None):
    """ERP → app_user 同步（只读 ERP，只 upsert）。

    body={dry_run:true} 只预览；body={force:true} 本地已有数据也强制重新拉取。
    默认：本地 app_user 有数据 → 跳过拉取，返回「拉取数据 0 条」。
    """
    body = body or {}
    return _erp_call(_user.sync_users,
                     dry_run=bool(body.get("dry_run", False)),
                     force=bool(body.get("force", False)))


def user_login(body: dict = None, request: Request = None):
    """免密登录：优先按 user_code，名字兜底（重名需传代码）。"""
    body = body or {}
    ip = request.client.host if request else None
    result = _erp_call(_user.login,
                     user_code=body.get("user_code") or body.get("code") or "",
                     user_name=body.get("user_name") or body.get("username")
                     or body.get("name") or "")
    # 操作日志
    try:
        ok = result.get("ok") if isinstance(result, dict) else False
        _op_log(
            ACTION_LOGIN,
            target_type="user",
            target_key=body.get("user_code") or body.get("user_name") or body.get("username"),
            description="用户登录",
            success=ok,
            user_name=body.get("user_name") or body.get("username"),
            ip=ip,
        )
    except Exception:
        pass
    return result


def table_read(table: str, page: int = 1, limit: int = 50, order: str = "", q: str = "",
               file: str = "", filters: str = ""):
    """通用读：分页 + 搜索 + 按图纸(文件)过滤 + 字段筛选。

    file=图纸文件名时只返回与该图纸相关的行；
    filters=JSON 数组 [{"col":"sort_code","val":"002"}]（列名白名单校验，值包含匹配）。
    """
    # 外购件词典首次打开：表不存在就建表并种入内置 59 类，用户才能在界面改。
    if table == "purchased_item_dict":
        try:
            from backend import cad_hardware_rules as _hr
            _hr.ensure_dict_table()
        except Exception:                                    # noqa: BLE001  silent-by-design
            pass
    flts = []
    if filters:
        try:
            flts = json.loads(filters)
        except Exception:                                        # noqa: BLE001
            raise HTTPException(400, 'filters 必须是 JSON 数组：[{"col":"列名","val":"值"}]')
        if not isinstance(flts, list):
            raise HTTPException(400, 'filters 必须是 JSON 数组：[{"col":"列名","val":"值"}]')
    ctx = None
    if file:
        try:
            ctx = _drawing_ctx(file)
        except Exception:                                        # noqa: BLE001
            ctx = None
    try:
        return ti.read_response(table, page, limit, order, q, file=file or None, ctx=ctx, filters=flts)
    except KeyError as e:                                       # 未知表
        raise HTTPException(404, str(e))
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"{type(e).__name__}: {e}")


def table_upsert(table: str, body: dict):
    # 执行 + 错误翻译 ——下沉 _table_mutate（本文件内部结构优化·去重）
    action = _table_mutate(lambda: ti.upsert(table, body), "写库失败")
    _refresh_engine_caches()
    return {"ok": True, "action": action}


def table_delete(table: str, request: Request, body: dict = None):
    # 主键组装 + 删除 + 错误翻译 ——下沉 _table_pk / _table_mutate（本文件内部结构优化·去重）
    n = _table_mutate(lambda: ti.delete(table, _table_pk(body, request)), "删除失败")
    _refresh_engine_caches()
    return {"ok": True, "deleted": n}

# ---------- 自检 / 配置 ----------
# ★ 2026-11-11 代码审查：`api_route` 声明多方法时，FastAPI 用「函数名 + 路径」推导
#   operationId，不区分 HTTP 方法 → `/api/selftest` 的 GET 与 POST 拿到**同一个**
#   operationId `selftest_api_selftest_get`。OpenAPI 生成器（openapi-generator 等）
#   视 operationId 为唯一键，重复会直接报错或把两个方法合并成一个。
#   改为每个方法一个独立注册函数（各自函数名 → 唯一 operationId），
#   **对外路径与方法完全不变**，前端无感。
@app.get("/api/selftest", tags=["工具类"])
def selftest_get():
    return _selftest_impl()


@app.post("/api/selftest", tags=["工具类"])
def selftest_post():
    return _selftest_impl()


# ---------- 工作台五步流程：顺序锁 + 进度落库（2026-11-25 用户口径） ----------
@app.get("/api/workbench/flow", tags=["工具类"])
def workbench_flow(key: str = ""):
    """读某张图纸的五步进度。

    返回 {steps, flags, cur, allow_max, msg}：
      allow_max = 允许进入的最远步骤（前端只能点 <= 它的步骤条），
      msg       = 还差哪一步的人话提示。
    """
    return wf.get_flow(key)


@app.post("/api/workbench/enter", tags=["工具类"])
def workbench_enter(body: dict = None):
    """进入第 N 步；跳步 → 400，提示「第 N 步要等第 N-1 步完成后才能进入」。"""
    body = body or {}
    key = str(body.get("key") or "").strip()
    if not key:
        raise HTTPException(400, "缺少 key（当前图纸名）")
    try:
        step = int(body.get("step") or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "step 必须是 1~5 的整数")
    # ★ 2026-12-01：第④步起必须再过一次统一缺口；s3 可能是旧版本留下的 true，
    #   不能只信 flags。树接口复核失败 (None) 时交回原顺序锁，不误拦。
    #   订单号不计入这里 —— 它是第④步订单 BOM 的输入，由 writeAll 负责提示。
    if step >= 4:
        _s3n = _step3_unified_gap_count(key)
        if _s3n is not None and _s3n > 0:
            raise HTTPException(400, "第3步「BOM校验」还有 %d 条缺口，先处理再进入" % _s3n)
    try:
        return wf.enter(key, step)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"步骤进度写入失败：{type(e).__name__}: {e}")


# ---------- 工序单价：BOM 页工序弹窗直接改价（2026-11-25 用户口径） ----------
@app.post("/api/process/price", tags=["工具类"])
def process_price_save(body: dict = None):
    """把工序单价写回价目表（product:* 通配路线），写完清缓存、下次建树按新价算。

    body = {"prices": [{"name": "开料", "price": 0.6}]}
    返回 set_proc_prices 的结果（updated / inserted / items / errors）。
    """
    body = body or {}
    items = body.get("prices") if isinstance(body.get("prices"), list) else body.get("rows")
    if not isinstance(items, list) or not items:
        raise HTTPException(400, "缺少 prices（要写的工序单价列表）")
    try:
        from business_logic.biz_routing_sync import set_proc_prices
        return set_proc_prices(items)
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"工序单价写入失败：{type(e).__name__}: {e}")


# ---------- 第③步 BOM 校验：后端权威判定 + 打标（2026-11-25 修流程死锁） ----------
def _step3_unified_gap_count(key: str):
    """第③步唯一缺口数：树接口的统一行级缺口。

    ★ 2026-12-01 用户实报「处理完缺口仍进不去第④步」：订单号是第④步
      订单 BOM 的输入，不是 BOM 行级缺口。旧口径把它算进第③步，
      导致「缺价 0 / 缺 ERP 编码 0」的图纸永远卡在 allow_max=3。
      订单号缺失由第④步在勾选订单 BOM 时拦截并提示填写。

    返回 None 表示树接口复核失败（调用方不要据此改流程状态）。

    ★ 2026-12-02（用户实报部署后 POST /api/workbench/enter 请求超时）：
      旧实现直接调 api_cad_parse_parts_tree —— 缓存未命中就整树重建
      （本机 1.5~3s，数据库跨机后十几秒），而这里只需要一个缺口数。
      改成只读树缓存：命中就取 summary.gap_fields_tree；未命中返回 None
      （调用方按「复核失败」放行，不误拦）。
      真正的把关仍在 verify_step3（后端重算、0 缺口才打 s3）和保存/推送链路，
      这里只是「树刚算过、缺口数还热」时的顺手前置拦截。
    """
    try:
        from business_logic.biz_cache import cache_get
        got = cache_get("cad_tree_v32:" + key)
        if not got or not isinstance(got, (list, tuple)) or len(got) < 3:
            # ★ 2026-12-03：Redis 只在服务进程里预热/写入；测试/独立脚本进程里
            #   缓存恒空。缺口数消费方（verify_step3 / enter / gap_process_all）
            #   都传的是真实图纸名，这里允许按同一口径**读接口现算一次**：
            #   复核失败（图纸不存在/接口异常）才返回 None 放行，不再把
            #   「缓存冷」误判成「复核失败」导致 0 缺口也被跳过校验。
            if not key:
                return None
            try:
                _t = api_cad_parse_parts_tree(pdf_name=key) or {}
                _s = _t.get("summary") or {}
                if isinstance(_s, dict) and "gap_fields_tree" in _s:
                    return int(_s.get("gap_fields_tree") or 0)
            except Exception as _te:                          # noqa: BLE001
                print("[workbench/step3] 缓存冷读树失败（按复核失败处理）：%r" % (_te,))
            return None
        t = got[2] if isinstance(got[2], dict) else {}
        s = t.get("summary") or {}
        if not isinstance(s, dict) or "gap_fields_tree" not in s:
            return None
        return int(s.get("gap_fields_tree") or 0)
    except Exception as e:                                    # noqa: BLE001
        print("[workbench/step3] 统一缺口复核失败（不阻断）：%r" % (e,))
        return None


@app.post("/api/workbench/verify_step3", tags=["工具类"])
def workbench_verify_step3(body: dict = None):
    """第③步「BOM 校验」的确认入口：后端重算缺口，0 缺口才允许打 s3、放行第④步。

    ★ 2026-11-25 用户实报「这里还校验啥 / 0 缺口却显示待校验、进不去第④步」：
      旧逻辑 s3 只在「一次性保存」(record_save) 成功时打标（biz 层 wf.mark(key,3)），
      而 0 缺口的图纸没有任何行要改 → 不会触发保存 → s3 永远不亮 → allow_max 卡在 3，
      第③步主按钮「进入生成 BOM」反被顺序锁拦下（死锁）。
      这里给前端一个与「保存」等价的校验确认：缺口数以 record_gaps 为准（与页面
      「缺口」卡片同源），=0 才 mark；>0 原样返回清单，前端弹缺口面板去处理。

    body = {"key": "图纸名"}；返回 {ok, gaps, gap_rows, marked, flow, message}。
    """
    body = body or {}
    key = str(body.get("key") or "").strip()
    if not key:
        raise HTTPException(400, "缺少 key（当前图纸名）")
    rec = _load_parse_record(key)
    parts = (rec or {}).get("parts") or []
    gap_rows, gaps = [], 0
    try:
        _gm, _gp, gap_rows, gaps, _ono, _pp = _record_gaps(key, parts)
        _gaps = int(gaps or 0)
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"缺口复核失败：{type(e).__name__}: {e}")
    # ★ 页面第③步卡片上的「缺口 N」读的是树口径（summary.missing_price / missing_erp /
    #   missing_order_no），与 data_gaps_view 的缺口表是两套计数。校验必须**和用户眼睛看到
    #   的数一致**，否则会出现「卡片 1 条缺口却校验通过」。这里复用树接口的 summary 做权威数。
    _ui_gaps, _ui_detail, _order_missing = None, {}, False
    try:
        _t = api_cad_parse_parts_tree(pdf_name=key) or {}
        _s = _t.get("summary") or {}
        _order_missing = bool(_s.get("missing_order_no"))
        _ui_detail = {
            "missing_price": int(_s.get("missing_price") or 0),
            "missing_erp": int(_s.get("missing_erp") or 0),
            "missing_material": int(_s.get("missing_material") or 0),
            "missing_order_no": 1 if _order_missing else 0,
            "gap_fields": int(_s.get("gap_fields") or 0),
            "gap_fields_tree": int(_s.get("gap_fields_tree") or 0),
            "gap_rows_tree": int(_s.get("gap_rows_tree") or 0),
        }
        # ★ 2026-12-01：第③步只按 BOM 行级缺口（gap_fields_tree）校验；
        #   订单号不是行级缺口，留给第④步订单 BOM 写入前提示，避免
        #   「缺价 0 / 缺 ERP 编码 0」却因未填订单号卡死在 allow_max=3。
        _ui_gaps = int(_ui_detail["gap_fields_tree"]
                       if _s.get("gap_fields_tree") is not None
                       else _ui_detail["gap_fields"])
        # 缺口行也取树口径（页面「缺口」表就是这份），data_gaps_view 为空时才用它
        _trows = _t.get("gaps") or []
        if _trows:
            gap_rows = _trows
    except Exception as _ve:                                 # noqa: BLE001
        print("[workbench/verify_step3] 树口径缺口复核失败，回落 data_gaps_view：%r" % (_ve,))
    _final = int(_ui_gaps) if _ui_gaps is not None else _gaps
    marked = False
    if _final <= 0:
        try:
            marked = bool(wf.mark(key, 3))
        except Exception:                                    # noqa: BLE001
            marked = False
    else:
        # ★ 2026-11-26：统一入口判出缺口时，旧版本已经打上的 s3 必须撤销；
        #   否则页面显示「还有 8 条缺口」，流程却仍然放行第④步。
        try:
            wf.unmark(key, 3)
        except Exception as _ue:                             # noqa: BLE001
            print("[workbench/verify_step3] 撤销 s3 失败：%r" % (_ue,))
    return {
        "ok": _final <= 0,
        "gaps": _final,
        "gaps_view": _gaps,
        "ui_detail": _ui_detail,
        "order_missing": _order_missing,
        "gap_rows": (gap_rows or [])[:200],
        "marked": marked,
        "flow": wf.get_flow(key),
        "message": ("校验通过，可进入第 4 步" if _final <= 0
                    else "还有 %d 条缺口，先处理再校验" % _final)
        + ("；订单号未填，第④步订单 BOM 写入前会提示填写" if _final <= 0 and _order_missing else ""),
    }


def _selftest_impl():
    """自检 + 数据库体检：即使自检跑不动，也返回可诊断的原因，而不是干巴巴 500。"""
    diag = _db_diag()
    try:
        res = m.self_test()
    except Exception as e:                                   # noqa: BLE001
        return {"ok": False, "passed": 0, "failed": 0, "total": 0, "items": [],
                "diag": diag,
                "text": (f"❌ 自检执行不了：{type(e).__name__}: {e}\n\n"
                         f"多半是数据库连不上 —— 见下方「数据库体检」。")}
    lines = [f"防呆自检：通过 {res['passed']} / 共 {res['total']} 项"
             + ("  ✅ 全部通过" if res["failed"] == 0 else f"  ❌ 失败 {res['failed']} 项")]
    for it in res["items"]:
        mark = "✓" if it["ok"] else "✗"
        lines.append(f"  [{mark}] {it['name']}  {it['detail']}")
    if not diag["ok"]:
        lines.append("")
        lines.append(f"⚠️ 数据库体检：后端={diag['backend']}｜驱动={diag['driver']}")
        lines.append(f"   原因：{diag['error']}")
        lines.append("   → 数据库不可用会让依赖库数据的检查项失败（离线兜底数据可跑通其余项）。")
    return {"ok": True, "text": "\n".join(lines), "passed": res["passed"],
            "failed": res["failed"], "total": res["total"],
            "items": res["items"], "diag": diag}


# ---------- 2026-10-14 模型配置多套入库（vlm_model_config 表；用户：支持保存多个模型配置，解析时选模型） ----------
# 之前 config_overlay.json 只存 1 套，换模型=全量覆盖；现在多套并存、解析页下拉随选随切。
_VLM_MODELS_TBL = {"ready": False}


def _ensure_vlm_models_table():
    """幂等建表 dbo.vlm_model_config。数据库不可用返回 False（接口层各自报错，不静默）。"""
    if _VLM_MODELS_TBL["ready"]:
        return True
    try:
        import common.db_common as _D
        from sqlalchemy import text as _t
        with _D.engine().begin() as c:
            c.execute(_t("""
                IF OBJECT_ID(N'dbo.vlm_model_config', N'U') IS NULL
                CREATE TABLE dbo.vlm_model_config (
                    id          INT IDENTITY(1,1) PRIMARY KEY,
                    name        NVARCHAR(100) NOT NULL,
                    base_url    NVARCHAR(500) NOT NULL DEFAULT '',
                    model       NVARCHAR(200) NOT NULL DEFAULT '',
                    api_key     NVARCHAR(500) NOT NULL DEFAULT '',
                    api_key_env NVARCHAR(100) NOT NULL DEFAULT '',
                    note        NVARCHAR(500) NOT NULL DEFAULT '',
                    is_default  BIT           NOT NULL DEFAULT 0,
                    created_at  DATETIME2     NOT NULL DEFAULT SYSDATETIME(),
                    updated_at  DATETIME2     NOT NULL DEFAULT SYSDATETIME()
                )"""))
            # 2026-10-14：思考模式开关列（老库在线加列，幂等；NOT NULL 必须带默认值）
            c.execute(_t("""IF COL_LENGTH(N'dbo.vlm_model_config', N'enable_thinking') IS NULL
                            ALTER TABLE dbo.vlm_model_config
                            ADD enable_thinking BIT NOT NULL
                                CONSTRAINT DF_vlm_model_config_et DEFAULT 0"""))
        _VLM_MODELS_TBL["ready"] = True
        return True
    except Exception:                                        # noqa: BLE001
        return False


def _vlm_models_apply(row):
    """把一套模型配置写进当前进程 CONFIG['vlm']（解析链路 _build_vlm_client 直读它）。

    2026-10-14：思考模式开关也要一起生效 —— 布尔值必须**无条件覆盖**（不能用「非空才写」
    的老规则，否则从「开思考」的模型切到「关思考」的模型时，CONFIG 里会残留 True）。"""
    cfg = m.CONFIG.setdefault("vlm", {})
    for _k in ("base_url", "model", "api_key", "api_key_env"):
        _v = str(row.get(_k) or "").strip()
        if _v:
            cfg[_k] = _v
    cfg["enable_thinking"] = bool(row.get("enable_thinking"))
    # ★ 2026-11-11（审计 P0）：不再把密钥写进 os.environ。
    #   进程环境对子进程、崩溃转储、任意依赖库都可见；biz_vlm_parse 已优先读
    #   cfg["api_key"]，密钥只留在 CONFIG 内存中即可，无需污染环境变量。
    # ★ 冻结 exe（PyInstaller 单目录包）防护：DB 默认配置只在内存生效，**不回写** overlay 文件，
    #   否则本机 qwen38 / 真实 api_key 会被写进分发目录的 config_overlay.json；
    #   一旦把运行目录整包拷给「无本地库」的目标机，就会泄露凭据（脱敏版必须保持）。
    #   开发态（非冻结）保持原行为：选中即落盘 overlay，重启后仍是这套。
    #   注意：UI 配置页手动保存走 config_write → m.save_vlm_config()，不经过此函数，
    #   故目标机用户填入自己的 key 仍可正常落盘，不受影响。
    if getattr(sys, "frozen", False):
        return cfg
    try:
        m.save_vlm_config()      # 选中即落盘 overlay：重启后仍是这套
    except Exception:                                        # noqa: BLE001
        pass
    _overlay_set_thinking(cfg.get("enable_thinking"))   # 开关单独落盘，重启不丢
    return cfg


def _overlay_set_thinking(on):
    """把思考模式开关写进 config_overlay.json（save_vlm_config 只管 base_url/model/api_key）。

    ★ 2026-10-15（B2 通用区去重）：实现已抽入 common/config_overlay.set_vlm_thinking，
      本函数仅作「薄包装」委托（失败静默，行为不变）。"""
    path = getattr(m, "_OVERHEAD_PATH", None) or os.path.join(HERE, "config_overlay.json")
    from common.config_overlay import set_vlm_thinking
    set_vlm_thinking(path, on)


class VLMModelIn(BaseModel):
    """/api/vlm/models 保存体：id>0=更新该套，否则新增。api_key 留空=沿用库里旧值。"""
    model_config = ConfigDict(extra="ignore")
    id: int = 0
    name: str = ""
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    api_key_env: str = ""
    note: str = ""
    is_default: bool = False
    enable_thinking: bool = False    # 2026-10-14：思考模式（思维链）开关，默认关


# ---------- VLM 模型配置（T1.4 2026-11-13：路由声明已搬入 config_router.py，实现留在本文件） ----------
def vlm_models_list():
    """模型配置列表；密钥只返回是否存在，不返回原值。"""
    if not _ensure_vlm_models_table():
        return {"ok": False, "items": [], "error": "数据库不可用，无法读取模型配置"}
    import common.db_common as _D
    from sqlalchemy import text as _t
    try:
        with _D.engine().connect() as c:
            rows = c.execute(_t("""SELECT id,name,base_url,model,api_key,api_key_env,note,is_default,
                                       enable_thinking
                                   FROM vlm_model_config ORDER BY is_default DESC, id""")).mappings().all()
    except Exception as e:                                   # noqa: BLE001
        return {"ok": False, "items": [], "error": str(e)}
    items = [{"id": r["id"], "name": r["name"], "base_url": r["base_url"] or "",
              "model": r["model"] or "", "has_key": bool(str(r["api_key"] or "").strip()),
              "api_key_env": r["api_key_env"] or "", "note": r["note"] or "",
              "is_default": bool(r["is_default"]),
              "kind": "image" if _zvlm.is_image_model(r["model"]) else "chat",
              "enable_thinking": bool(r["enable_thinking"])} for r in rows]
    return {"ok": True, "items": items,
            "active_model": str((m.CONFIG.get("vlm", {}) or {}).get("model") or "")}


def vlm_models_save(p: VLMModelIn):
    if not _ensure_vlm_models_table():
        return {"ok": False, "error": "数据库不可用，无法保存模型配置"}
    import common.db_common as _D
    from sqlalchemy import text as _t
    _name = (p.name or "").strip() or (p.model or "").strip() or "未命名配置"
    if p.is_default and _zvlm.is_image_model(p.model):
        return {"ok": False, "error": "这是图像生成模型，不能设为图纸解析 VLM；请选用对话/视觉模型",
                "kind": "image"}
    try:
        with _D.engine().begin() as c:
            if p.is_default:
                c.execute(_t("UPDATE vlm_model_config SET is_default=0"))
            if p.id:
                _old = c.execute(_t("SELECT api_key FROM vlm_model_config WHERE id=:i"),
                                 {"i": p.id}).scalar()
                _key = (p.api_key or "").strip() or str(_old or "")   # 留空=沿用旧 Key
                c.execute(_t("""UPDATE vlm_model_config
                                SET name=:n, base_url=:b, model=:mo, api_key=:k, api_key_env=:e,
                                    note=:no, is_default=:d, enable_thinking=:th,
                                    updated_at=SYSDATETIME()
                                WHERE id=:i"""),
                          {"n": _name, "b": p.base_url.strip(), "mo": p.model.strip(), "k": _key,
                           "e": p.api_key_env.strip(), "no": p.note.strip(),
                           "d": 1 if p.is_default else 0, "i": p.id,
                           "th": 1 if p.enable_thinking else 0})
                _rid = int(p.id)
            else:
                # 2026-10-14 修：INSERT+SCOPE_IDENTITY 跨 execute 批次拿不到值
                #（pyodbc 每个 execute 是独立批次，报「does not return rows」/返回 None）；
                # 改用 OUTPUT INSERTED.id 在同一批次里带回自增 id。
                _rid = int(c.execute(_t("""INSERT INTO vlm_model_config
                            (name,base_url,model,api_key,api_key_env,note,is_default,
                             enable_thinking)
                            OUTPUT INSERTED.id
                            VALUES (:n,:b,:mo,:k,:e,:no,:d,:th)"""),
                          {"n": _name, "b": p.base_url.strip(), "mo": p.model.strip(),
                           "k": p.api_key.strip(), "e": p.api_key_env.strip(),
                           "no": p.note.strip(), "d": 1 if p.is_default else 0,
                           "th": 1 if p.enable_thinking else 0}).scalar())
            _row = dict(c.execute(_t("""SELECT id,name,base_url,model,api_key,api_key_env,note,
                                       enable_thinking
                                        FROM vlm_model_config WHERE id=:i"""),
                                  {"i": _rid}).mappings().one())
    except Exception as e:                                   # noqa: BLE001
        return {"ok": False, "error": str(e)}
    if p.is_default:
        _vlm_models_apply(_row)   # 设为默认 = 立即生效（写入 CONFIG + overlay）
    return {"ok": True, "id": _rid}


def vlm_models_select(rid: int):
    """解析时选模型：is_default 唯一化 + 写进当前进程 CONFIG（下次解析即用这套）。

    ★ 2026-11-27：图像生成模型（Qwen-Image / DALL·E / Seedream 等）没有 chat provider，
      选为解析 VLM 只会让后续图纸解析全红。这里直接拒绝，而不是让用户先看到「已切换」。
    """
    if not _ensure_vlm_models_table():
        return {"ok": False, "error": "数据库不可用"}
    import common.db_common as _D
    from sqlalchemy import text as _t
    _img_warn = ""
    try:
        with _D.engine().begin() as c:
            _row = c.execute(_t("""SELECT id,name,base_url,model,api_key,api_key_env,note,
                                          enable_thinking
                                   FROM vlm_model_config WHERE id=:i"""),
                             {"i": rid}).mappings().first()
            if not _row:
                return {"ok": False, "error": "配置不存在（id=%s）" % rid}
            if _zvlm.is_image_model(_row["model"]):
                # ★ 2026-12-02 用户要求放开硬拦截：允许选用，但如实告知后果。
                #   生图模型没有 chat provider，选为解析 VLM 后图纸解析会全红。
                _img_warn = ("注意：这是图像生成模型，只能出图不能读图；"
                             "已允许选用，但图纸解析会失败")
            c.execute(_t("UPDATE vlm_model_config SET is_default=CASE WHEN id=:i THEN 1 ELSE 0 END"),
                      {"i": rid})
            _row = dict(_row)
    except Exception as e:                                   # noqa: BLE001
        return {"ok": False, "error": str(e)}
    cfg = _vlm_models_apply(_row)
    out = {"ok": True, "model": cfg.get("model"), "name": _row.get("name")}
    if _img_warn:
        out["warning"] = _img_warn
        out["kind"] = "image"
    return out


def vlm_models_delete(rid: int):
    if not _ensure_vlm_models_table():
        return {"ok": False, "error": "数据库不可用"}
    import common.db_common as _D
    from sqlalchemy import text as _t
    try:
        with _D.engine().begin() as c:
            c.execute(_t("DELETE FROM vlm_model_config WHERE id=:i"), {"i": rid})
    except Exception as e:                                   # noqa: BLE001
        return {"ok": False, "error": str(e)}
    return {"ok": True}


def vlm_models_ping(rid: int):
    """★ 2026-10-26「点谁测谁」的**权威实现**：按库中该行配置探测。

    背景（实测事故）：行内「🔌 测试」曾只靠前端把行数据 POST 给 /api/vlm/ping，
    而服务跑旧代码时该分支不存在 → 无论点哪行都测成「当前生效配置」——
    用户点「外网千问AI」却看到「数夫内网 ✅ 通过」，误判配置可用。
    本端点从 vlm_model_config 按 id 直读该行（**含存储的 api_key**，前端列表
    可能过期/缺 Key），交 vlm_probe_cfg_fast 流式探测（2026-10-27：首字即判定，
    百毫秒级；不认流式的端点自动回退旧完整探测）；只读，绝不写 CONFIG/overlay/库。"""
    if not _ensure_vlm_models_table():
        return {"ok": False, "configured": False, "error": "数据库不可用"}
    import common.db_common as _D
    from sqlalchemy import text as _t
    try:
        with _D.engine().connect() as c:
            row = c.execute(_t("""SELECT name,base_url,model,api_key,api_key_env,enable_thinking
                                  FROM vlm_model_config WHERE id=:i"""),
                             {"i": rid}).mappings().first()
    except Exception as e:                                   # noqa: BLE001
        return {"ok": False, "configured": False, "error": str(e)}
    if not row:
        return {"ok": False, "configured": False, "error": "配置不存在（id=%s）" % rid}
    out = _vlm_probe_cfg_fast({"base_url": row["base_url"] or "",
                               "model": row["model"] or "",
                               "api_key": str(row["api_key"] or ""),
                               "api_key_env": row["api_key_env"] or "",
                               "enable_thinking": bool(row["enable_thinking"])})
    out["name"] = row["name"]          # 回带行名，前端标题可证明「测的就是这一行」
    return out


def _vlm_models_load_default():
    """启动时把库里的默认配置应用到 CONFIG（DB 是用户最后一次选择，优先于 overlay）；
    库里没有默认或库不可用时保持 config_overlay.json 现状，不影响 CAD 矢量解析。"""
    try:
        if not _ensure_vlm_models_table():
            return
        import common.db_common as _D
        from sqlalchemy import text as _t
        with _D.engine().connect() as c:
            _row = c.execute(_t("""SELECT id,name,base_url,model,api_key,api_key_env,note,
                                       enable_thinking
                                   FROM vlm_model_config WHERE is_default=1 ORDER BY id""")).mappings().first()
        if _row and not _zvlm.is_image_model(_row["model"]):
            _vlm_models_apply(dict(_row))
    except Exception:                                        # noqa: BLE001
        pass


_vlm_models_load_default()


def _vlm_probe_client():
    """（2026-10-15 七区薄化·步18）正文已下沉 business_logic.biz_vlm_parse.vlm_probe_client。"""
    _zvlm.m = m                   # 显式注入本文件的引擎实例（避免生成第二份引擎副本）
    return _zvlm.vlm_probe_client()


def _vlm_list_models(client, model):
    """（2026-10-15 七区薄化·步18）正文已下沉 business_logic.biz_vlm_parse.vlm_list_models。"""
    _zvlm.m = m
    return _zvlm.vlm_list_models(client, model)


def _vlm_chat_fail_detail(e2, names, base, list_err, inlist_txt):
    """（2026-10-15 七区薄化·步18）正文已下沉 business_logic.biz_vlm_parse.vlm_chat_fail_detail。"""
    _zvlm.m = m
    return _zvlm.vlm_chat_fail_detail(e2, names, base, list_err, inlist_txt)


def _vlm_probe_cfg(cfg):
    """（2026-10-26）按传入配置探测——正文已下沉 business_logic.biz_vlm_parse.vlm_probe_cfg。"""
    _zvlm.m = m
    return _zvlm.vlm_probe_cfg(cfg)


def _vlm_probe_cfg_fast(cfg):
    """（2026-10-27）流式「首字即判定」快速探测——正文在 biz_vlm_parse.vlm_probe_cfg_fast。

    与 _vlm_probe_cfg 同契约（多 latency_ms / probe 两个字段），内部遇到不认流式的端点
    会自动回退 vlm_probe_cfg，所以调用方无需再兜一层。"""
    _zvlm.m = m
    return _zvlm.vlm_probe_cfg_fast(cfg)


class VLMProbeIn(BaseModel):
    """/api/vlm/ping 探测体（2026-10-26）：模型明细行「🔌 测试」逐套探测用。
    传 base_url+model 即按该套配置探测（不写 CONFIG）；不传（或全空）则测当前生效配置。"""
    model_config = ConfigDict(extra="ignore")
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    api_key_env: str = ""
    enable_thinking: bool = False


# ---------- VLM 模型连通性一键测（配置页「🔌 连接测试」按钮用；2026-10-11 按钮从解析页移到配置卡） ----------
# ★ 2026-11-11 代码审查：同 /api/selftest —— api_route 多方法会让 GET/POST 抢到同一个
#   operationId（`vlm_ping_api_vlm_ping_get`），OpenAPI 客户端生成器会报重复键。
#   拆成两个注册函数，路径与方法不变。
def vlm_ping_get(p: VLMProbeIn = None):
    return _vlm_ping_impl(p)


def vlm_ping_post(p: VLMProbeIn = None):
    return _vlm_ping_impl(p)


def _vlm_ping_impl(p: VLMProbeIn = None):
    """轻量探测视觉大模型是否真能连通：建客户端 → 先 models.list，失败再退化为极小 chat 探测。
    这样「切换模型后到底连没连上」一眼可见，而不是等跑解析才发现没生效。

    2026-10-26：支持 POST body 带 base_url/model/api_key/… **按传入配置逐套探测**
    （模型明细行「🔌 测试」按钮点谁测谁）；不带 body（GET / 空 POST）维持原行为，
    测当前生效配置。探测只读，绝不写 CONFIG / overlay。"""
    # —— 按传入配置探测（明细行「🔌 测试」）——
    if p is not None and (p.base_url or "").strip() and (p.model or "").strip():
        return _vlm_probe_cfg_fast({
            "base_url": p.base_url, "model": p.model, "api_key": p.api_key,
            "api_key_env": p.api_key_env, "enable_thinking": bool(p.enable_thinking),
        })
    # —— 原行为：测当前生效配置（全局「🔌 连接测试」三态用）——
    # 前置（配置校验 / 建 client / 探测超时）——下沉 _vlm_probe_client（本文件内部结构优化）
    client, vlm, _early = _vlm_probe_client()
    if _early is not None:
        return _early
    model = (vlm.get("model") or "").strip()
    base = (vlm.get("base_url") or "").strip()
    # ① models.list 诊断段（含两条 ★ 教训）——下沉 _vlm_list_models（本文件内部结构优化）
    names, list_err, _inlist = _vlm_list_models(client, model)

    # ② 决定性探测：极小 chat，成功才算真连上
    #   2026-10-14：开思考时 max_tokens=1 会被思考过程吃光 → 正文为空但 HTTP 仍 200
    #   → 旧版会报「✅ 已连通」的**假绿灯**，用户一点解析才发现什么都出不来。
    #   现在按开关给足预算，并在开思考时校验正文非空，保证「开/关都真能出结果」。
    _think = bool(vlm.get("enable_thinking"))
    _mt = 256 if _think else 1
    from common.vlm_client import thinking_flags   # 三种关思考写法一起发（2026-11-02 收口）
    _extra = thinking_flags(_think)
    try:
        # timeout=45（原 20）：2026-10-26 实测内网 strata 服务槽位排队可达 ~32s（推理仅 ~3s），
        # 20s 会把「忙但能用」误报成「连接失败」。
        _resp = client.chat.completions.create(
            model=model, messages=[{"role": "user", "content": "ping"}],
            max_tokens=_mt, timeout=45, extra_body=_extra)
        _txt = (getattr(_resp.choices[0].message, "content", "") or "").strip()
        if _think and not _txt:
            return {"ok": False, "configured": True, "model": model,
                    "detail": (f"⚠️ 模型能连通，但开启思考模式后没返回正文"
                               f"（思考过程耗尽了探测预算 {_mt} token）{_inlist}"
                               f"\n👉 请在配置页关闭该模型的思考模式，或换用输出上限更大的模型"),
                    "models": names[:30]}
        return {"ok": True, "configured": True, "model": model,
                "detail": (f"✅ 真实调用通过（base={base}；思考模式：{'开' if _think else '关'}）{_inlist}"
                           "｜ 注：模型列表免 Key 也能拉取，故以真实 chat 探测为准"),
                "models": names[:30]}
    except Exception as e2:                   # noqa: BLE001
        # 失败诊断（备选模型 / TCP 预检 / 常见原因）——下沉 _vlm_chat_fail_detail
        return {"ok": False, "configured": True, "model": model,
                "detail": _vlm_chat_fail_detail(e2, names, base, list_err, _inlist),
                "models": names[:30]}


# ---------- 费用比例（销售/管理/财务/损耗率，运行时可调 + 落盘） ----------
def overhead_read():
    # 库里有就以 DB 为准（用户要求「三项期间费用占比也要存到数据库」），库不可用回落引擎配置
    try:
        base = dict(m.get_overhead())
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"{type(e).__name__}: {e}")
    try:
        r = ds.get_rate("*")
        if r:
            base.update({"sales": r["sales_rate"], "admin": r["admin_rate"],
                         "finance": r["finance_rate"], "waste_rate": r["waste_rate"],
                         "source": "db"})
    except Exception:                                        # noqa: BLE001
        pass
    return {"overhead": base}


def overhead_write(payload: OverheadIn):
    if isinstance(payload, dict):                  # 兼容 misc_router 委托传入的 dict
        payload = OverheadIn(**payload)
    rates = payload.rates or {}
    db_err = ""
    if rates:
        try:
            ds.save_rate(
                "*",
                float(rates.get("sales", ds.DEFAULT_RATE["sales_rate"])),
                float(rates.get("admin", ds.DEFAULT_RATE["admin_rate"])),
                float(rates.get("finance", ds.DEFAULT_RATE["finance_rate"])),
                float(rates.get("waste_rate", ds.DEFAULT_RATE["waste_rate"])),
            )
        except Exception as e:                                # noqa: BLE001
            db_err = str(e)          # 库不可用不阻断：仍写引擎 overlay，保持旧行为
    try:
        m.save_overhead(rates)       # 同步给引擎运行时（落 config_overlay，保证计价即时生效）
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"{type(e).__name__}: {e}")
    # —— 闭环：费率一改，所有报价都可能变 → 先全局标「待重算」，带文件名就顺手重算入库 ——
    # 下沉 _mark_stale_and_requote（与 basic_apply 共用·本文件内部结构优化·去重）
    key = str(payload.file or "").strip()
    quote_msg = _mark_stale_and_requote(key, "费率变更", "费用比例变更后自动重算")
    return {"ok": True, "overhead": overhead_read()["overhead"], "db_error": db_err,
            "quote_msg": quote_msg,
            "msg": ("✅ 三项期间费用占比已存库" if not db_err
                    else f"⚠️ 已写入引擎，但存库失败：{db_err}")}


# ---------- 综合损耗率（全局 + 按材料分项，基础数据页维护，2026-10-06） ----------
class WasteIn(BaseModel):
    """综合损耗率写入体：全局值 + 分项行（material_waste_rate 表）。"""
    model_config = ConfigDict(extra="ignore")
    global_rate: float = None
    items: list = []
    file: str = ""


def waste_read():
    """读综合损耗率：全局值（overhead_rate.waste_rate）+ 全部分项行。"""
    try:
        r = ds.get_rate("*")
        g = float(r.get("waste_rate", ds.DEFAULT_RATE["waste_rate"])) if r else \
            float(m.get_overhead().get("waste_rate", ds.DEFAULT_RATE["waste_rate"]))
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"{type(e).__name__}: {e}")
    try:
        items = [{"match_key": k, "waste_rate": v} for k, v in sorted(ds.get_waste_rates().items())]
    except Exception:                                        # noqa: BLE001
        items = []
    return {"global_rate": g, "items": items}


def waste_write(payload: WasteIn):
    """保存综合损耗率：改全局 / 改分项都行，改完立刻重算当前图纸并入库存。"""
    if isinstance(payload, dict):                  # 兼容 misc_router 委托传入的 dict
        payload = WasteIn(**payload)
    saved_items, err = 0, ""
    if payload.global_rate is not None:
        try:
            cur = ds.get_rate("*") or dict(ds.DEFAULT_RATE)
            ds.save_rate("*", float(cur.get("sales_rate", ds.DEFAULT_RATE["sales_rate"])),
                         float(cur.get("admin_rate", ds.DEFAULT_RATE["admin_rate"])),
                         float(cur.get("finance_rate", ds.DEFAULT_RATE["finance_rate"])),
                         float(payload.global_rate))
            m.save_overhead({"waste_rate": float(payload.global_rate)})
        except Exception as e:                               # noqa: BLE001
            err = f"全局损耗率保存失败：{e}"
    for it in (payload.items or []):
        key = str((it or {}).get("match_key") or "").strip()
        if not key:
            continue
        try:
            ds.save_waste_rate(key, float((it or {}).get("waste_rate") or 0),
                               str((it or {}).get("note") or ""))
            saved_items += 1
        except Exception as e:                               # noqa: BLE001
            err = (err + "；" if err else "") + f"{key}：{e}"
    # 缓存 + 闭环重算（损耗率直接放大材料用量，必须联动报价）
    try:
        m.reset_waste_db()
    except Exception:                                        # noqa: BLE001
        pass
    _refresh_engine_caches()
    key_file = str(payload.file or "").strip()
    # 闭环重算下沉 _mark_stale_and_requote（与 basic_apply 共用·本文件内部结构优化·去重）
    quote_msg = _mark_stale_and_requote(key_file, "综合损耗率变更", "损耗率变更后自动重算")
    return {"ok": not err, "saved_items": saved_items, "error": err,
            "quote_msg": quote_msg,
            "msg": ("✅ 综合损耗率已保存（分项 " + str(saved_items) + " 行）" if not err
                    else "⚠️ " + err)}


# ---------- 业务规则库（孔位/铰链/见光边/套裁/备损 + 词表，2026-10-30） ----------
class BizRuleIn(BaseModel):
    """/api/biz-rules 写入体：整体覆盖某条规则键（值可以是 dict 或 list）。"""
    model_config = ConfigDict(extra="ignore")
    key: str = ""
    value: Any = None
    note: str = ""
    file: str = ""          # 可选：改完顺带重算该图纸报价


def biz_rules_read():
    """读全部工艺规则（库覆盖 + 代码默认，带来源标记）。"""
    try:
        from backend import biz_rule_store as brs
        return brs.dump_all()
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"{type(e).__name__}: {e}")


def biz_rules_write(payload: BizRuleIn):
    """保存一条工艺规则：落库 → 规则世代 +1（派生缓存自动失效）→ 报价标待重算。"""
    if isinstance(payload, dict):                  # 兼容 misc_router 委托传入的 dict
        payload = BizRuleIn(**payload)
    try:
        from backend import biz_rule_store as brs
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"规则库不可用：{type(e).__name__}: {e}")
    # value 为空 → 删除库内覆盖，回落代码默认值（前端「恢复默认」用）
    if not (payload.value or {}):
        ok, err = brs.clear_rule(payload.key)
    else:
        ok, err = brs.save(payload.key, payload.value or {}, payload.note or "")
    if not ok:
        raise HTTPException(400, err)
    # ★ 2026-10-30（用户报「PU皮 判成构件」→ 词表开放给用户改）：
    #   词表一改就改**判定**，而判定决定这一行算不算材料费。三条红线在服务端兜住：
    #     ① 三张表互斥（同词进两张 = 判例看遍历顺序，同一图纸两次报价能不同）；
    #     ② 有采购价的词进「构件类型词」→ 等于把一行真成本抹掉（本次事故根因）；
    #     ③ 词表作用于**解析期**，库里已存的 BOM 行不会自己回改 → 提醒重新解析。
    warn = ""
    if str(payload.key) in ("type_words", "material_words", "surface_words") \
            and isinstance(payload.value, list):
        try:
            from backend.bom_master_data import material_db, _norm_mat
            _cur = {k: set(v or []) for k, v in (
                (k, brs.get(k)) for k in
                ("type_words", "material_words", "surface_words"))}
            _others = set()
            for k, v in _cur.items():
                if k != payload.key:
                    _others |= v
            _dup = sorted(w for w in payload.value if w in _others)
            if _dup:
                warn += "⚠ 这些词同时在另一张表里：%s —— 一个词只能属于一类。" % " / ".join(_dup[:8])
            if payload.key == "type_words":
                #   红线口径与 tests/test_part_type_words.py 共用一份常量
                #   （common.part_type_words.MATERIAL_PURCHASE_UNITS）：
                #   **按度量单位采购**又有真价（封边条 0.5 元/m、PLY18 175 元/张）
                #   → 进类型表等于抹掉一行材料费，必须警告。
                #   按 个/套/付 采购的（铰链 6 元/个、滑轨 12 元/付）走的是五金计价链，
                #   类型表里本来就有 铰链/脚轮/支撑杆 这类词，不必吓人，只提一句。
                try:
                    from common.part_type_words import MATERIAL_PURCHASE_UNITS as _MU
                except Exception:                                # noqa: BLE001
                    _MU = frozenset({"m", "m2", "kg", "t", "张", "米"})
                _rows = material_db().rows
                _byunit, _bycount = [], []
                for w in payload.value:
                    _r = _rows.get(_norm_mat(w)) or {}
                    try:
                        _p = float(_r.get("price") or 0.0)
                    except Exception:                            # noqa: BLE001
                        _p = 0.0
                    if _p <= 0 or "AI估算" in str(_r.get("spec_note") or ""):
                        continue                                 # 模型估的价≠公司采购价
                    _u = str(_r.get("purchase_unit") or "").strip().lower()
                    (_byunit if _u in _MU else _bycount).append(
                        "%s(%s元/%s)" % (w, _r.get("price"), _r.get("purchase_unit")))
                if _byunit:
                    warn += ("⚠ 这些词在物料档里**按材料单位有采购价**，放进构件类型表会让这些行"
                             "不再算材料费：%s。" % " / ".join(_byunit[:8]))
                if _bycount:
                    warn += ("（提示：%s 也有价，但按件采购、由五金/外购件链计价，"
                             "放进类型表一般不影响算钱。）" % " / ".join(_bycount[:6]))
        except Exception:                                        # noqa: BLE001
            pass
        warn += "（词表在解析期生效：已解析过的图纸要重新解析才会按新词表拆分类型/材质）"
    # 规则影响面：孔位→工时、铰链→五金量、见边→封边条、套裁→张数、备损→采购量。
    # 全部进材料/人工成本 → 必须让旧报价失效，否则前端显示的还是旧钱。
    try:
        from backend import derive_cache as _dc
        _dc.clear()
    except Exception:                                        # noqa: BLE001
        pass
    quote_msg = _mark_stale_and_requote(
        str(payload.file or "").strip(), "工艺规则变更", "工艺规则变更后自动重算")
    return {"ok": True, "gen": brs.rules_gen(), "quote_msg": quote_msg,
            "msg": ("✅ 规则已存库（缓存已失效，报价已标记待重算）" + warn)}


def _glossary_overhead_item():
    """「词典」页里的第一组：费用比例（销售/管理/财务/损耗）。

    数算在后端：库里存的是小数（0.10），页面按百分比显示（10.0），
    换算只在这里做，前端拿到 pct 直接塞输入框。
    """
    try:
        oh = dict(overhead_read().get("overhead") or {})
    except Exception:                                        # noqa: BLE001  silent-by-design: 读不到就退回默认值
        oh = {}
    def _pct(k, dflt):
        try:
            return round(float(oh.get(k, dflt)) * 100, 2)
        except Exception:                                    # noqa: BLE001
            return round(dflt * 100, 2)
    return {
        "title": "费用比例",
        "kind": "rates",
        "rule_key": "overhead",
        "source": str(oh.get("source") or "config"),
        "desc": "销售 / 管理 / 财务费用 =（材料费 + 人工费）× 各自比例；损耗率并进材料费。改完报价自动标记待重算。",
        "items": [
            {"k": "sales", "label": "销售费用率", "pct": _pct("sales", 0.10), "unit": "%",
             "tag": "占 材料费+人工费"},
            {"k": "admin", "label": "管理费用率", "pct": _pct("admin", 0.05), "unit": "%",
             "tag": "占 材料费+人工费"},
            {"k": "finance", "label": "财务费用率", "pct": _pct("finance", 0.05), "unit": "%",
             "tag": "占 材料费+人工费"},
            {"k": "waste_rate", "label": "加工损耗率", "pct": _pct("waste_rate", 0.03), "unit": "%",
             "tag": "并进 材料费"},
        ],
    }


def glossary_read():
    """词表总览：工作台「基础数据 → 词典」直接渲染（可编辑项带 rule_key，只读项给出处）。

    费用比例排在第一位（它是估值口径的入口，不是词表），由本函数拼进去；
    biz_rule_store 不依赖费率配置。
    """
    try:
        from backend import biz_rule_store as brs
        out = {"overhead_rates": _glossary_overhead_item()}
        out.update(brs.glossary())
        return {"glossary": out}
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"{type(e).__name__}: {e}")


# 词表 id → (rule_key, 字段路径)。字段为 None 表示整条规则就是一个词数组；
# 有路径的（锁纹理词 / 贵重五金词）只改规则 dict 里的一个字段，其余参数原样保留。
_GLOSSARY_TARGET = {
    "panel_words": ("panel_words", None),
    "type_words": ("type_words", None),
    "material_words": ("material_words", None),
    "surface_words": ("surface_words", None),
    "grain_locked_words": ("nesting", "grain_locked_words"),
    "precious_words": ("purchase_loss", "precious_words"),
    # ★ 2026-12-03（用户口径「门禁与三张构件词一并收到派生材料入口」）：
    #   派生门禁词与拆串/计价用的三张构件词，原先是代码内置只读，现在同一张映射表里可写。
    "purchased_words": ("material_gate", "purchased_words"),
    "selfmade_words": ("material_gate", "selfmade_words"),
    "form_words": ("form_words", None),
    "panel_part_words": ("panel_part_words", None),
    "door_part_words": ("door_part_words", None),
}
_GLOSSARY_EDGE_GROUPS = ("none_words", "four_words", "three_words")


def glossary_save(payload):
    """保存一组词表：{id, group_key?, words: [...]}。

    为什么不让前端直接 POST /api/biz-rules：词表在规则库里不是独立结构
    （锁纹理词住在 nesting、贵重五金词住在 purchase_loss），前端要拼整份 dict
    就会把别的参数一起回写，风险太高。映射留在后端，前端只提交「这个词表有哪些词」。
    """
    payload = payload or {}
    if not isinstance(payload, dict):
        raise HTTPException(400, "请求体必须是对象")
    pid = str(payload.get("id") or "").strip()
    if not pid:
        raise HTTPException(400, "缺少词表 id")

    # 费用比例不是词数组（4 个百分比），换算与落库都在后端：页面只交 {sales:10, ...}
    if pid == "overhead_rates":
        raw = payload.get("rates") or {}
        if not isinstance(raw, dict):
            raise HTTPException(400, "rates 必须是对象")
        rates, bad = {}, []
        for k in ("sales", "admin", "finance", "waste_rate"):
            if k not in raw:
                bad.append(k + "（缺）")
                continue
            try:
                v = float(raw.get(k))
            except Exception:                                # noqa: BLE001
                bad.append(k + "（不是数字）")
                continue
            if v < 0 or v > 100:
                bad.append("%s=%s（超出 0~100）" % (k, v))
                continue
            rates[k] = round(v / 100.0, 6)
        if bad:
            raise HTTPException(400, "费用比例不合法：%s" % "、".join(bad))
        res = overhead_write(OverheadIn(rates=rates))
        parts = ["%s %.2f%%" % (k, rates[k] * 100) for k in
                 ("sales", "admin", "finance", "waste_rate")]
        return {"ok": True, "id": pid, "count": len(rates), "rule_key": "overhead",
                "quote_msg": res.get("quote_msg", ""),
                "msg": "✅ 费用比例已保存（%s）；%s" % (
                    " / ".join(parts),
                    (res.get("quote_msg") or "报价已标记待重算"))}

    words = [str(w).strip() for w in (payload.get("words") or [])
             if str(w).strip()]
    try:
        from backend import biz_rule_store as brs
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"规则库不可用：{type(e).__name__}: {e}")

    note = "词表·%s" % pid
    if pid == "edge_sides":
        gk = str(payload.get("group_key") or "").strip()
        if gk not in _GLOSSARY_EDGE_GROUPS:
            raise HTTPException(400, "见光边词表必须指定分组：%s" % " / ".join(_GLOSSARY_EDGE_GROUPS))
        cur = dict(brs.get("edge_sides") or {})
        cur[gk] = words
        tgt_key, tgt_field = "edge_sides", gk
        value = cur
    elif pid in _GLOSSARY_TARGET:
        tgt_key, tgt_field = _GLOSSARY_TARGET[pid]
        if tgt_field:
            cur = dict(brs.get(tgt_key) or {})
            cur[tgt_field] = words
            value = cur
        else:
            value = words
    else:
        raise HTTPException(400, "该词表是代码内置只读项，不能在线修改：%s" % pid)

    ok, err = brs.save(tgt_key, value, note)
    if not ok:
        raise HTTPException(400, err)
    # 词表一改就改判定（material / 构件 / 表面 / 封边边数），派生缓存必须失效，
    # 否则页面还按旧判定出数；已落库的 BOM 行不会自动回改，要重新解析才生效。
    try:
        from backend import derive_cache as _dc
        _dc.clear()
    except Exception:                                        # noqa: BLE001  silent-by-design: 清缓存失败不影响词表落库
        pass
    return {"ok": True, "id": pid, "group_key": tgt_field or "",
            "count": len(words), "rule_key": tgt_key,
            "msg": "✅ 已保存 %s（%d 个词）；词表在解析期生效，已解析过的图纸需重新解析"
                   % (pid, len(words))}


# ---------- 图纸状态机（文件名唯一，替代原「修订」字段） ----------
def status_transitions():
    """状态机的合法迁移表，供前端渲染可选按钮。"""
    return {"all": list(ds.STATUS_ALL),
            "transitions": {k: list(v) for k, v in ds.TRANSITIONS.items()}}


def status_list():
    return {"items": ds.list_all_status(),
            "all": list(ds.STATUS_ALL),
            "transitions": {k: list(v) for k, v in ds.TRANSITIONS.items()}}


def status_read(key: str):
    cur = ds.get_status(key)
    return {"pdf_name": key, "status": cur,
            "next": list(ds.TRANSITIONS.get(cur, ()))}


def status_set(key: str, body: dict):
    new = str((body or {}).get("status", "")).strip()
    note = str((body or {}).get("note", "") or "")
    force = bool((body or {}).get("force", False))
    try:
        old, now_ = ds.set_status(key, new, note=note, force=force)
    except ValueError as e:                                  # 非法流转 / 未知状态
        raise HTTPException(400, str(e))
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"状态写入失败：{type(e).__name__}: {e}")
    # —— 闭环：状态回退到「待基础维护」意味着数据被动过，已入库的金额不再可信 ——
    quote_msg = ""
    try:
        if now_ == ds.S_PENDING_DATA:
            qt.mark_stale(key)
            quote_msg = "已把该图纸的报价标记为「待重算」"
    except Exception as e:                                   # noqa: BLE001
        quote_msg = f"标记待重算失败：{type(e).__name__}: {e}"
    return {"ok": True, "pdf_name": key, "from": old, "status": now_,
            "quote_msg": quote_msg,
            "next": list(ds.TRANSITIONS.get(now_, ()))}


def api_geom(path: str, page: int = 0, scale: float = None):
    """DWG/DXF/PDF 矢量几何提取（调试/尺寸抽取用）。path=本地文件全路径。"""
    target = _existing_allowed_file(path)
    if not target:
        raise HTTPException(400, "图纸文件不存在或不在允许的上传/结果目录内")
    try:
        return m.geom_analyze(target, page_index=page, scale_pt_mm=scale)
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"几何提取失败：{type(e).__name__}: {e}")


def api_CAD图层解析(path: str, ai: int = 0, img: str = None,
                    frame_indices: str = None, zone_indices: str = None):
    """DWG/DXF 三层架构：①LibreDWG+ezdxf 解析 ②几何预处理 ③(可选)AI语义。

    frame_indices / zone_indices：逗号分隔下标（如 "13,14,44" / "2"），与 /api/parse 同口径
    —— 调试入口也遵守大分区过滤铁律，保证任何路径出的数据都经过勾选过滤。"""
    target = _existing_allowed_file(path)
    if not target:
        raise HTTPException(400, "图纸文件不存在或不在允许的上传/结果目录内")
    image_target = None
    if img:
        image_target = _existing_allowed_file(img)
        if not image_target:
            raise HTTPException(400, "关联图片不存在或不在允许的上传/结果目录内")
    try:
        _fi = [int(x) for x in (frame_indices or "").split(",") if x.strip()] or None
        _zi = [int(x) for x in (zone_indices or "").split(",") if x.strip()] or None
        return m.CAD图层解析_analyze(target, use_ai=bool(ai), image_path=image_target,
                                    frame_indices=_fi, zone_indices=_zi)
    except Exception as e:                                   # noqa: BLE001
        from common import delete_guard as _dgp
        _extra = ("（运行环境的删除护栏拦了临时文件清理，非图纸问题：请用普通 cmd／"
                  "「启动服务.bat」重启服务）") if _dgp.is_delete_guard_error(e) else ""
        raise HTTPException(500, f"三层解析失败：{type(e).__name__}: {e}{_extra}")


def api_cad_dim_chains(path: str, expand: int = 0, min_bodies: int = 1,
                       frame: str = None, limit: int = 200):
    """列出图纸的尺寸链（可展开成柜体/板件），供前台核对与预览。

    走 read_cad（与主解析同一套抽取口径），因此拿到的 dims 与解析层完全一致。
    尺寸链本身由 biz_dim_chain 负责：聚类 → 值语义分类 → 缺段确定性修复。
    """
    target = _existing_allowed_file(path)
    if not target:
        _api_log.warning("[cad/dim-chains] 图纸文件不存在或不在允许目录：%r", path)
        raise HTTPException(400, "图纸文件不存在或已被清理，请重新上传图纸后再分析尺寸链")

    try:
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        from backend.cad_frames import read_cad as _read_cad                      # noqa: PLC0415
        from backend.cad_frames import detect_frames as _detect_frames           # noqa: PLC0415
        from business_logic import biz_dim_chain as _DC                          # noqa: PLC0415
        from business_logic import biz_cabinet_expand as _CE                    # noqa: PLC0415
    except Exception as _ie:                                                     # noqa: BLE001
        raise HTTPException(500, f"尺寸链模块加载失败：{type(_ie).__name__}: {_ie}")

    try:
        # ★ 2026-11-20（同图纸同入参复用）：带上 return_doc 让图框检测复用同一份 doc，
        #   不再 read_cad 读完 28s 后又 _detect_frames 重读一遍 DXF。
        prepared = _read_cad(target, return_doc=True)
    except HTTPException:
        raise
    except Exception as _re:                                                     # noqa: BLE001
        raise HTTPException(500, f"图纸解析失败：{type(_re).__name__}: {_re}")

    dims = prepared.get("dims") or []
    if not dims:
        _doc = prepared.pop("_doc", None)          # 没有标注也要释放 doc
        return {"ok": True, "stats": {}, "chains": [],
                "message": "该图纸未提取到任何尺寸标注"}

    # 产品三视图尺寸必须按图框 + 标注坐标匹配；这里必须把 frames 一起带上，
    # 否则所有链的 frame 都是空，产品 H/D 无法按同 x 区间落到柜宽段。
    _doc = prepared.pop("_doc", None)
    try:
        frames = _detect_frames(target, doc=_doc) or []
    except Exception:                                            # noqa: BLE001
        frames = []
    finally:
        _doc = None
    chains, stats = _DC.analyze(dims, frames=frames or None)
    if frame:
        chains = [c for c in chains if c.frame == frame]
    if min_bodies > 1:
        chains = [c for c in chains if len(c.bodies()) >= int(min_bodies)]

    # 闭链优先、体量大的优先 —— 这是人能直接看的顺序
    chains = sorted(chains, key=lambda c: (not c.closed, -len(c.bodies()), -c.span))
    limited = chains[:max(int(limit), 1)]

    products = []
    try:
        from backend.cad_product_dims import resolve_products as _resolve_products
        products = _resolve_products(dims, frames, prepared.get("texts") or [])
    except Exception as _pe:                                     # noqa: BLE001
        _api_log.warning("[cad/dim-chains] 产品尺寸求解失败：%s: %s",
                         type(_pe).__name__, str(_pe)[:120])

    out = {
        "ok": True,
        "stats": stats,
        "total_chains": len(chains),
        "returned": len(limited),
        "products": products,
        "chains": [c.to_dict() for c in limited],
    }

    if expand:
        walls, wstats = _CE.expand(limited, products=products)
        out["expand_stats"] = wstats
        out["walls"] = [
            {
                "wall_id": w.wall_id,
                "chain_ref": w.chain_ref,
                "frame": w.frame, "axis": w.axis, "base": w.base,
                "span_mm": w.span_mm,
                "issues": w.issues,
                "cabinets": [
                    {
                        "cabinet_id": c.cabinet_id,
                        "kind": c.kind,
                        "width_mm": c.width_mm,
                        "height_mm": c.height_mm,
                        "depth_mm": c.depth_mm,
                        "n_doors": c.n_doors,
                        "source": c.source_note,
                        "issues": c.issues,
                        "panels": [
                            {"name": pn.name, "spec": pn.spec, "qty": pn.qty,
                             "thickness_mm": pn.thickness_mm,
                             "material": pn.material,
                             "basis": pn.basis, "confidence": pn.confidence}
                            for pn in c.panels
                        ],
                    }
                    for c in w.cabinets
                ],
            }
            for w in walls
        ]
    return out


def api_cad_frames(path: str, min_w: float = None, min_h: float = None, legacy: int = 0):
    """列出自动判定的图框候选，供前台勾选后再解析。

    min_w / min_h 可覆盖默认尺寸阈值 —— 自动判定漏掉小图框或多认了明细栏时，
    前台调这两个数能立刻看到候选变化，不必改代码重启。
    """
    target = _existing_allowed_file(path)
    if not target:
        # ★ 2026-11-09：别把磁盘路径拼进对外文案。common/api_errors 的脱敏正则
        #   命中 "C:/" 会把这条纯业务提示误判成内部异常，用户看到的是
        #   「服务内部错误，请联系管理员」（实测 /api/cad/frames 400 被吞成这句话，
        #   排障时完全看不出其实是源文件不在了）。路径只写服务端日志。
        _api_log.warning("[cad/frames] 图纸文件不存在或不在允许目录：%r", path)
        raise HTTPException(400, "图纸文件不存在或已被清理，请重新上传图纸后再检测图框")
    try:
        # 2026-10-14：默认走「图框快扫」—— 不 readfile，只扫原始组码。
        #   实测：旧路径 7.3s（HTTP 冷启 17.4s）→ 快扫 <1s，图框/产品/分区结果一致。
        #   旧路径保留为 legacy=1 兜底；快扫出错也自动降级，绝不硬失败。
        # ★ 2026-10-18：_load_cad_layers_module() 从「每请求必调」改为「仅降级时调」——
        #   它会 importlib 全新执行一份 cad_parser（实测 ≈0.25s），而快扫 happy path
        #   只用它读两个阈值；detailed() 内部的 _rules() 早已从同一文件继承同口径的
        #   MIN_W/MIN_H。省掉这次冷启导入，首击再快一截；cad_parser.py 真缺失时
        #   快扫路径也不再被它连累（只有降级路径才依赖它）。
        data = None
        engine = "图框快扫"
        _fw = _fh = None
        if not legacy:
            try:
                if HERE not in sys.path:
                    sys.path.insert(0, HERE)
                from business_logic import frame_quick_scan as _FQ                                    # noqa: PLC0415
                data = _FQ.detailed(target, cache=True,
                                    min_w=float(min_w) if min_w else None,
                                    min_h=float(min_h) if min_h else None)
                if data:
                    _fw, _fh = _FQ.MIN_W, _FQ.MIN_H     # _rules() 已继承项目口径
            except Exception as _fe:                                     # noqa: BLE001
                data = None
                print("[cad/frames] 图框快扫失败，降级旧路径：%r" % (_fe,))
        if data is None:
            engine = "ezdxf全解析"
            _mod = _load_cad_layers_module()
            # 文字标题栏（无属性块/无图框块那类图）里「值归谁」有歧义时，才用 VLM 做归属兜底。
            # 未配置模型 → ai_cfg 为空 → 完全走确定性规则，行为不变。
            try:
                _vlm_cfg = dict(m.CONFIG.get("vlm", {}) or {})
            except Exception:
                _vlm_cfg = {}
            data = _mod.list_frame_candidates(
                target,
                min_w=float(min_w) if min_w else _mod._FRAME_MIN_W,
                min_h=float(min_h) if min_h else _mod._FRAME_MIN_H,
                ai_cfg=_vlm_cfg if (_vlm_cfg.get("base_url") and _vlm_cfg.get("model")) else None)
            _fw, _fh = _mod._FRAME_MIN_W, _mod._FRAME_MIN_H
        return {"ok": True,
                "project": data.get("project", ""),
                "count": len(data.get("frames") or []),
                "frames": data.get("frames") or [],
                "groups": data.get("groups") or [],
                # 大分区（客户方案/方案图纸/生产图纸）：前台按分区勾选 = 只保留该区矢量
                "zones": data.get("zones") or [],
                "thresholds": {"min_w": float(min_w) if min_w else _fw,
                               "min_h": float(min_h) if min_h else _fh},
                "engine": engine}
    except HTTPException:
        raise
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"图框检测失败：{type(e).__name__}: {e}")


_CAD_LAYERS_CACHE = {"key": None, "mod": None}


def _load_cad_layers_module():
    """按 importlib 载入 CAD图层解析 —— 与 geom 载入同一套路，避免被 importlib 载入本模块时相对路径失效。

    按 (路径, mtime) 缓存模块实例：图框检测与随后的解析会用同一个实例，
    才能共用 CAD图层解析 里的 `_LIBREDWG_CACHE`（否则同一份 DWG 要转两遍，白等 ~10s）。
    文件一改 mtime 变 → 自动重新载入，开发时不用重启服务。
    """
    import importlib.util as _ilu
    _p = os.path.join(HERE, "backend", "cad_parser.py")
    if not os.path.isfile(_p):
        raise HTTPException(500, "backend/cad_parser.py 缺失")
    try:
        _key = (os.path.abspath(_p), int(os.stat(_p).st_mtime))
    except Exception:                                        # noqa: BLE001
        _key = None
    if _key and _CAD_LAYERS_CACHE.get("key") == _key and _CAD_LAYERS_CACHE.get("mod") is not None:
        return _CAD_LAYERS_CACHE["mod"]
    _sp = _ilu.spec_from_file_location("cad_bom_frames", _p)
    _m = _ilu.module_from_spec(_sp)
    _sp.loader.exec_module(_m)
    if _key:
        _CAD_LAYERS_CACHE["key"] = _key
        _CAD_LAYERS_CACHE["mod"] = _m
    return _m


# ---------- 说明文档（三类文档写作法） ----------
def _load_docgen():
    """载入 docs/ 里的三类文档生成器（/help 与 /api/doc 共用这一个出口）。

    ★ 2026-11-04（用户实报「点 ❔ 使用提示报错了」）：另一路把 `docs/文档生成.py`
      改名成 `docs/doc_generator.py`，但这两个入口还按老名字找文件 → 现场
      FileNotFoundError → /help 直接 500。两个名字都试（先新名后老名）：
      目标机上已装的旧目录里只有老名字那份，不能只认新名。
    """
    last = ""
    for _nm in ("doc_generator.py", "文档生成.py"):
        p = os.path.join(HERE, "docs", _nm)
        if not os.path.isfile(p):
            continue
        try:
            _spec = importlib.util.spec_from_file_location("docgen", p)
            mod = importlib.util.module_from_spec(_spec)
            _spec.loader.exec_module(mod)
            return mod
        except Exception as e:                                   # noqa: BLE001
            last = "%s: %s（%s）" % (type(e).__name__, e, _nm)
    raise RuntimeError(last or "文档生成器缺失：docs/doc_generator.py / docs/文档生成.py 都不在")


# ★ 2026-11-13 T1.4：路由声明已搬到 backend/routers/static_router.py（委托模式）
def help_page():
    """「❔ 使用提示」新界面：文到 AI 阅读风格的单文件 HTML（左侧导航 + 搜索 + 右侧目录）。

    2026-10-16：原先「使用提示」是页面内一个 620px 窄弹窗 + 极简 markdown 渲染，
    三类文档挤在一起、没有目录与搜索。现改为独立阅读页，点击顶部「❔ 使用提示」
    直接 window.open('/help') 弹出。内容仍由 docs/ 的文档生成器现场生成（与代码同源）。
    """
    try:
        mod = _load_docgen()
        return HTMLResponse(mod.build_help_html(),
                            headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"{type(e).__name__}: {e}")


# 使用提示配图：/help 页面引用的 help_img/ 目录
_HELP_IMG_DIR = os.path.join(HERE, "docs", "help_img")
if os.path.isdir(_HELP_IMG_DIR):
    app.mount("/help_img", StaticFiles(directory=_HELP_IMG_DIR), name="help_img")


def doc(kind: str):
    """按「三类文档写作法」现场生成说明文档：guide(操作)/product(产品)/dev(代码)。"""
    if kind not in ("guide", "product"):
        raise HTTPException(400, "kind 仅支持 guide / product")
    try:
        mod = _load_docgen()
        return {"content": mod.build_doc(kind)}
    except Exception as e:                                   # noqa: BLE001
        raise HTTPException(500, f"{type(e).__name__}: {e}")


# ---------- 三维重建（PDF 三视图 → 板件装配 → GLB + 离线预览页） ----------
from frontend import biz_3d_reconstruct as m3d          # 确定性矢量重建引擎（无 AI 猜测）

M3D_OUT = m3d.OUT_DIR
os.makedirs(M3D_OUT, exist_ok=True)
try:
    app.mount("/model3d-files", StaticFiles(directory=M3D_OUT), name="model3d-files")
except Exception:                                            # noqa: BLE001  # silent-by-design: 静态目录挂载失败仅影响下载，不影响主服务
    pass


class Model3DIn(BaseModel):
    """/api/model3d/build 写入体。"""
    model_config = ConfigDict(extra="ignore")
    path: str = ""              # PDF 全路径（前端先 /api/upload 得到）
    thickness: float = 18.0     # 默认板厚（推断值，可在界面调）
    # ai / vlm 字段 2026-10-17 废弃：AI 副驾驶常开、双链路由后端择优；
    #   前端可能仍传这两个字段（pydantic extra=ignore 兜底），后端不再读取。
    skill: str = ""             # ★ 技能系统：重建类技能 id（兼容单选）
    skills: list = []           # ★ 技能系统：重建类技能 id 列表（多选，优先于 skill）
    model: str = ""             # ★ 技能系统：指定 VLM 模型（vlm_model_config.id / .model）
    force: bool = False         # ★ 2026-11-04：勾「清缓存」→ 主动删旧产物 + 重建；不勾 → 读缓存跳过


def _purge_manual_rows_on_reparse(key):
    """重解析起手清掉「人工新增占位行」。

    ★ 2026-11-28（用户实报「新增了很多材料/部件，重解析也不会删除」）：
      force 重解析只删了 cad_parse_result，cad_parse_parts 仍是上一轮的行；
      解析成功会整表覆盖，但解析 0 件/失败时按原口径保留旧数据 →
      人工新增的「新增材料/新增部件」一直留在 BOM 和 3D 里。
      这里只删 extra_json `_manual_added=true` 的行，图纸解析出来的行不碰；
      解析失败时旧图纸数据仍在，人工占位行按用户本次重解析的语义清掉。
    """
    if not key:
        return 0
    try:
        from sqlalchemy import text
        from backend.dal.biz_parse_persist import _engine
        eng = _engine()._erp_engine()
        with eng.begin() as c:
            r = c.execute(text(
                "DELETE FROM cad_parse_parts WHERE pdf_name=:k "
                "AND LOWER(JSON_VALUE(extra_json, '$._manual_added'))='true'"
            ), {"k": key})
            return int(r.rowcount or 0)
    except Exception as e:                                       # noqa: BLE001
        print("[重解析] 清理人工新增行跳过（%s: %s）" % (type(e).__name__, e),
              flush=True)
        return 0


def _clear_all_cache_for_key(key, include_asm=True, keep_preview=True):
    """★ 2026-11-04：主动清缓存 —— 给定文件 key（basename，如 M25x25-框架图...），
    删除解析/三维/装配三条路径的**缓存产物**（不删 cad_parse_result 解析主记录）。
    这是「勾清缓存」的后端入口，替代之前靠 `force=True` 隐式 skip cache 的做法。

    删什么：
      · 解析结果/<key>*/        — PDF facts（OCR/矢量抽取的结构化中间数据）
      · 导出/三维模型/<key>*     — m3d.生成 产物（GLB / HTML / meta json）
      · 导出/装配示意图/<md5(key)>* — 三种模式：
          include_asm=True  删全部（PNG/STEP/STL/GLB/HTML/JSON）
          include_asm="meta" 只删缓存签名（*.json / *.freecad.sig），旧图/模型先留着
          include_asm=False 完全不动装配示意图
      · DB cad_parse_result     — **不删**（解析/3D 共用本函数，删了历史就少一条；
                                   重解析 force 本来就不复用旧结果，结束由 db_save_parse 覆盖）
      · DB model3d_result       — 删三维重建记录

    ★ 2026-11-26（用户实报「已经提前产生图框了又重新产生」）：
      force 重解析原先整目录 rmtree，把第①步「图纸检查与出图」刚生成的
      dwg_img/frames、pdf_img/page_*.png 一并删掉 → 解析阶段只能 0/8 重新光栅化。
      出图资产是按「源文件指纹 + 图框布局」缓存的确定性产物，不属于解析业务结果：
      keep_preview=True 时只清目录里的业务产物，保留 dwg_img / pdf_img。

    ★ 2026-11-25（用户实报「解析过程没有产生 3D、浮窗看不到数据」）：
      force 重解析原先连「装配示意图」一起删 → 解析一失败/被服务重启打断，浮窗就空着。
      现解析侧传 "meta"：只清签名不删旧图；解析成功后 _finish_parse 按新 BOM 重建，
      失败/被打断时旧图仍能显示。旧图不删，也避免「重新解析后 3D 反而变空」。
    """
    # ★ 2026-11-04 修「解析起手 NameError: name 'hashlib' is not defined」：
    #   本函数用到的 glob / hashlib / shutil 在 web_api 都不是模块级导入（sqlalchemy
    #   的 text 同样是局部导入），少一个就在「勾了清缓存」时把整条解析打崩。
    #   glob 缺会崩在第 1 步、text 缺只会被下面的 try 吞成「DB 删除跳过」——
    #   看着像清成功了，其实旧解析记录还在，下次照样秒回旧结果。
    import glob
    import hashlib
    import shutil
    from sqlalchemy import text
    from backend.dal.biz_parse_persist import _engine
    _hash = hashlib.md5(key.encode("utf-8")).hexdigest()[:10]
    cleared = []
    # 1. 解析结果目录（key 可能含 ../ 穿越 → 先剥掉目录成分，再对每个命中做 realpath
    #    containment 锁在 解析结果/ 内，防止 glob 逃逸后 rmtree 删到外部目录）
    _base = os.path.realpath("解析结果")
    _k = key.split("/")[0].split("\\")[0]
    if os.path.isdir(_base):
        for d in glob.glob(os.path.join(_base, f"{_k}*")):
            _rp = os.path.realpath(d)
            if _rp == _base or not _rp.startswith(_base + os.sep) or not os.path.isdir(_rp):
                continue
            if not keep_preview:
                shutil.rmtree(_rp, ignore_errors=True)
                cleared.append(d)
                continue
            # 只清业务产物，保留第①步已出的图框/页图缓存（来源指纹失效后由出图侧自行重渲）
            _kept = []
            try:
                _names = os.listdir(_rp)
            except Exception:                                # noqa: BLE001
                _names = []
            for _name in _names:
                _p = os.path.join(_rp, _name)
                if _name in ("dwg_img", "pdf_img"):
                    _kept.append(_name)
                    continue
                try:
                    if os.path.isdir(_p):
                        shutil.rmtree(_p, ignore_errors=True)
                    elif os.path.isfile(_p):
                        os.remove(_p)
                except Exception:                            # noqa: BLE001
                    pass
            cleared.append(d + ("（保留 %s）" % "/".join(_kept) if _kept else ""))
    # 2. 三维重建产物
    for p in glob.glob(os.path.join("导出", "三维模型", f"{_hash}*")):
        if os.path.isfile(p):
            os.remove(p)
            cleared.append(p)
    # 3. 示意图产物（现在 base = md5(key)_view）
    if include_asm:
        keep_files = (include_asm == "meta")
        for p in glob.glob(os.path.join("导出", "装配示意图", f"{_hash}*")):
            if not os.path.isfile(p):
                continue
            # ★ 2026-11-25：meta 模式只删「缓存签名」，PNG/HTML/GLB/STEP/STL 先留作兜底；
            #   .json 覆盖 asm meta 与 brep meta/constraints；.occt.sig 覆盖 OpenCASCADE 指纹。
            if keep_files and not p.lower().endswith((".json", ".occt.sig", ".freecad.sig")):
                continue
            os.remove(p)
            cleared.append(p)
    # 4. DB 记录
    try:
        eng = _engine()._erp_engine()
        with eng.begin() as c:
            # ★ 2026-12-01（用户实报「解析的 BTT 记录不见了」的根因）：
            #   本函数同时被「force 重解析」和「force 三维重建」调用。旧实现无条件
            #   DELETE cad_parse_result，导致：
            #     ① 重解析开始先删旧记录，解析要 3~4 分钟，期间 /api/history 少一条；
            #     ② 三维重建也会删解析主记录，明明只重建 3D，却顺手把 BOM 历史删掉。
            #   force 解析本身已跳过内容/文件名复用（process_one_pdf 的 force=True），
            #   结束时 db_save_parse 会在同一主键上覆盖写；失败则保留旧 BOM 才是兜底。
            #   因此这里只清三维重建记录，绝不再删解析主表。
            # ★ 2026-11-04 修：这里原来按 model_key=:k 删，但 model_key 存的是
            #   md5 随机哈希、库里根本没有等于文件名的行 → 这条 DELETE 永远删不到
            #   东西（用户勾「清缓存」后旧的三维记录还留在「最近重建」里）。
            #   正确口径是按 source_pdf 末尾的文件名匹配，把该文件的三维记录删干净。
            c.execute(text("DELETE FROM model3d_result WHERE source_pdf LIKE :pat ESCAPE '\\'"),
                      {"pat": "%" + key.replace("\\", "\\\\").replace("%", "\\%")
                       .replace("_", "\\_") + "%"})
        cleared.append(f"DB 三维记录（{key}）")
    except Exception as e:
        cleared.append(f"DB 三维删除跳过（{e}）")
    return cleared


def _model3d_worker(tid, path, thickness, skill_prompt="", model="", force=False):
    """三维重建后台线程：跑 m3d.生成，进度/日志/取消经 _log/_progress 落到任务状态。

    与 _parse_worker 同款模式（ContextVar 携带 task_id → _log/_progress/_set_error
    自动落对任务），但独立任务注册表、不进解析文件名锁。

    ★ 2026-11-04：force=True 时先调 _clear_all_cache_for_key 删旧产物再重建。

    ★ 2026-10-17：**双链路常开**（m3d.生成 内部）——矢量实测（懂尺寸不懂结构，
    桌凳类会漏成几块饰面板）+ 语义装配（懂结构但尺寸粗、件数少），两条都跑，
    按「结构合理性」静默择优，前端不再给 vlm/ai 开关（用户口径：数据推理合理、
    准确即可，不要一堆选项）。两条链路返回同构 result，下游（预览/GLB/历史/
    板件清单）完全共用。
    """
    _thread_task.set(tid)
    st = _TASKS.get(tid)
    if not st:
        return
    # 2026-10-21：与解析同款 —— 取消事件进 ContextVar，内层可 check_cancelled()
    _ctok = _cx.set_cancel_event(st["cancel"])
    st.update(running=True, key="", done_key="", error="", log=[],
              pct=0, stage="准备中", started_at=time.time(), last_tick=time.time())
    if st["cancel"].is_set():
        st.update(running=False, error="__CANCELLED__", stage="已取消")
        _cx.reset_cancel_event(_ctok)
        return
    t0 = time.time()
    try:
        _log("📐 输入：%s（板厚 %.1f mm，双链路：矢量实测 + 语义装配）"
             % (os.path.basename(path), thickness))
        # ★ 2026-11-24（用户口径「3D 建模不需要重新 AI 解析尺寸，按 BOM 确认尺寸进行」）：
        #   这条链路是「PDF 三视图直读」，与 BOM 确认页无关。图纸已有 BOM 确认净尺寸时，
        #   如实提示走「📊 总装3D建模 / 交互三维」那条路（那里直接用 BOM 确认尺寸搭盒）。
        try:
            from frontend import biz_assembly_diagram as _asmd
            _rec0 = _asmd.load_record(os.path.basename(path).rsplit(".", 1)[0])
            if _rec0:
                _nrm0 = _asmd.normalize_parts(_rec0)
                _bn0 = sum(1 for _p in (_nrm0.get("parts") or [])
                           if _p.get("dims_src") == "bom")
                if _bn0 >= 3:
                    _log("💡 该图纸 BOM 已有 %d 件确认尺寸 —— 按 BOM 确认尺寸建 3D 请用"
                         "「📊 总装3D建模」（本链路按 PDF 三视图重新读尺寸）" % _bn0)
        except Exception:                                      # noqa: BLE001
            pass

        if skill_prompt:
            # ★ 2026-11-02：技能分两类 —— 「从零读图」契约（含 envelope/parts）才会覆盖
            #   语义识图提示词；「补充/校对」类（命名修正/补充板件）只作用于矢量副驾驶。
            #   日志必须说实话，否则用户以为语义链路仍按技能输出（实报「三维重建报错」）。
            try:
                from frontend.biz_3d_vlm_extract import _is_extraction_prompt as _is_ext
                _ext = _is_ext(skill_prompt)
            except Exception:                                  # noqa: BLE001
                _ext = True
            if _ext:
                _log("🧠 本次采用重建技能（覆盖 AI 副驾驶提示词）")
            else:
                _log("🧠 所选技能是「补充/校对」类（不含 envelope/parts）→ 语义识图"
                     "按默认提取契约；技能仍作用于矢量副驾驶")
        if model:
            _log("🤖 本次指定 VLM 模型：%s" % model)
        # ★ 2026-11-04：force=True → 主动删三条路径的缓存，从零重建
        if force:
            _key = os.path.basename(path).rsplit(".", 1)[0]
            _cleared = _clear_all_cache_for_key(_key)
            _log("🧹 清缓存：%d 条（%s）" % (len(_cleared),
                  "、".join(os.path.basename(c) if not c.startswith("DB") else c for c in _cleared[-3:])))
        _progress(8, "双链路重建（矢量实测 + 语义装配）")
        # m3d.生成 内部是确定性流水线（比例尺互验→三视图识别→分板建模）+ VLM 语义装配，
        # 不回推内部阶段进度，这里按节奏近似推进 + 透传引擎内部 print 日志，让用户看到“在动”。
        with _capture_stdout():
            r = m3d.生成(path, 板厚=thickness,
                         model=(model or None), skill_prompt=(skill_prompt or None))
        if st["cancel"].is_set():
            raise InterruptedError("用户取消了重建")
        if not r.get("ok"):
            _set_error(r.get("reason", "无法从该 PDF 还原三维模型"))
            raise RuntimeError(r.get("reason", "无法从该 PDF 还原三维模型"))
        st["done_key"] = r.get("key", "")
        st["result"] = r
        _progress(100, "完成")
        _log("✅ 重建完成：%d 件板件 · 置信度 %d%% · %s"
             % (len(r.get("parts") or []), round((r.get("confidence") or 0) * 100),
                r.get("route", "双链路择优")))
    except InterruptedError:
        st["cancel"].set()
        _set_error("__CANCELLED__")
        _log("🛑 已取消重建")
    except Exception as e:                                       # noqa: BLE001
        if st["cancel"].is_set():
            _set_error("__CANCELLED__")
            _log("🛑 已取消重建")
        else:
            _log("❌ 三维重建失败：%s: %s" % (type(e).__name__, e))
            if not st["error"]:
                _set_error("%s: %s" % (type(e).__name__, e))
    finally:
        elapsed = round(time.time() - st.get("started_at", t0), 1)
        _cancel = st["cancel"].is_set()
        st["running"] = False
        st["pct"] = 100 if (not st["error"] and not _cancel) else st["pct"]
        st["stage"] = "已取消" if _cancel else ("完成" if not st["error"] else "失败")
        st["elapsed"] = elapsed
        st["finished_at"] = time.time()
        # ★ 用户要求：记录完成秒数 + 完成时间（卡页也要留痕）
        _log("⏱ 总用时 %.1f s（完成于 %s）"
             % (elapsed, time.strftime("%Y-%m-%d %H:%M:%S")))
        _cx.reset_cancel_event(_ctok)


def model3d_build(body: Model3DIn):
    """上传/指定矢量三视图 PDF → 后台重建三维板件模型（GLB + 自包含预览页）。

    改为后台任务 + 前端轮询（与「开始解析」同款进度 UX）：
    · 立即返回 task_id，重建在 daemon 线程跑，不阻塞请求、不卡 UI；
    · 前端用 /api/model3d/status 轮询真实进度，完成后自动关闭进度窗并记录用时。
    """
    if isinstance(body, dict):                      # 兼容 visual_router 委托传入的 dict
        body = Model3DIn(**body)
    path = (body.path or "").strip().strip('"')
    if not path or not os.path.isfile(path):
        raise HTTPException(400, f"文件不存在：{path}")
    if not path.lower().endswith(".pdf"):
        raise HTTPException(400, "三维重建目前只支持矢量 PDF 三视图（AutoCAD 导出）")
    # ★ 2026-10-16c（技能系统）：重建类技能（可多选）→ 合成一条提示词覆盖 AI 副驾驶默认提示词
    _skill_prompt = ""
    _ids = body.skills if isinstance(getattr(body, "skills", None), list) else []
    if not _ids:
        _ids = [body.skill] if (body.skill or "").strip() else []
    _ids = [str(x).strip() for x in _ids if str(x).strip()]
    if _ids:
        from business_logic import biz_skills as _SK
        _skill_prompt, _tgt = _SK.compose_prompt(_ids, "model3d")
        if _skill_prompt:
            print("[技能] 三维重建采用 %d 个技能 → 合成一条提示词（%d 字）"
                  % (len(_ids), len(_skill_prompt)))
    _model = (body.model or "").strip()
    _force = body.force
    tid = _new_model3d_task(path)
    _thread_task.set(tid)   # 启动前的日志（技能合成等）落到本任务
    threading.Thread(target=_model3d_worker,
                     args=(tid, path, body.thickness, _skill_prompt, _model, _force),
                     daemon=True).start()
    return {"ok": True, "task_id": tid}


def model3d_status(task_id: str = ""):
    """三维重建进度（与 /api/parse/status 同款）：真实百分比进度 + 日志 + 完成结果。"""
    st = _TASKS.get(task_id)
    if not st:
        return {"running": False, "log": [], "done_key": "", "error": "",
                "pct": 0, "stage": "无活动任务", "elapsed": 0, "task_id": task_id}
    elapsed = (st.get("elapsed")
               if (not st["running"] and st.get("elapsed") is not None)
               else (round(time.time() - st["started_at"], 1) if st["started_at"] else 0))
    return {"running": st["running"], "log": st["log"][-400:],
            "done_key": st["done_key"], "error": st["error"],
            "pct": st["pct"], "stage": st["stage"], "elapsed": elapsed,
            "finished_at": st.get("finished_at"), "task_id": task_id,
            # 完成后才返回结果（前端据此填充预览/信息栏/历史），进行中不返回以免重复推送
            "result": (st.get("result") if not st["running"] and not st["error"] else None)}


def model3d_cancel(task_id: str = ""):
    """取消三维重建：立即回执（同 /api/parse/cancel，2026-10-21）。"""
    st = _TASKS.get(task_id)
    if not st:
        return {"ok": False, "error": "任务不存在或已结束"}
    st["cancel"].set()
    if st["running"]:
        st["error"] = "__CANCELLED__"
        st["stage"] = "已取消"
        st["running"] = False
        st["last_tick"] = time.time()
        st["log"].append("🛑 收到取消指令：立即停止（后台线程正在收尾）")
    return {"ok": True, "task_id": task_id}


def model3d_preview(key: str):
    """自包含三维预览页（内嵌 three.js，可直接新窗口打开 / 发给别人）。"""
    p = _safe_child(M3D_OUT, f"{key}.html")
    if not p or not os.path.isfile(p):
        raise HTTPException(404, "预览不存在（请先 /api/model3d/build）")
    return FileResponse(p, media_type="text/html")


def model3d_glb(key: str):
    """GLB 模型文件（可导入 Blender / Windows 3D 查看器 / 数夫等）。"""
    p = _safe_child(M3D_OUT, f"{key}.glb")
    if not p or not os.path.isfile(p):
        raise HTTPException(404, "GLB 不存在")
    return FileResponse(p, media_type="model/gltf-binary", filename=f"{key}.glb")


def model3d_parts(key: str):
    """板件清单 JSON（尺寸/材质/位置，可对接算价）。

    ★ 2026-10-20：数据源改为库表 model3d_result（原 <导出目录>/三维模型/<key>.json）；
    库内无记录时回退读旧磁盘文件，兼容改造前已生成的历史模型。"""
    try:
        from backend.dal.biz_parse_persist import db_load_model3d as _load3d
        _d = _load3d(key)
        if _d:
            return _d
    except Exception:                                        # noqa: BLE001
        pass
    p = _safe_child(M3D_OUT, f"{key}.json")
    if not p or not os.path.isfile(p):
        raise HTTPException(404, "板件清单不存在")
    with io.open(p, "r", encoding="utf-8") as f:
        return json.load(f)


def model3d_history():
    """三维重建历史（按时间倒序）。库表为主，磁盘旧文件兜底合并。

    ★ 2026-11-04（用户口径「无法打开文件得删除掉数据，最近重建记录只能保留
      一个文件名一条数据」）——两条硬规则：
      ① 打不开的记录（预览页与 GLB 都不在磁盘上）→ 直接删库 + 清磁盘残留，
         不再让用户点到 404「预览不存在」；
      ② 同一个源文件（source_pdf）只保留**最新**一条 —— 重建每次都换随机
         md5 key，不去重的话同一个 PDF 会堆十几张同名卡片。
    """
    import glob as _glob
    out = []
    try:
        from backend.dal.biz_parse_persist import db_list_model3d as _list3d
        out = list(_list3d(200) or [])
    except Exception:                                        # noqa: BLE001
        out = []
    _seen = {str(x.get("key") or "") for x in out}
    if os.path.isdir(M3D_OUT):
        for f in sorted(os.listdir(M3D_OUT), reverse=True):
            if not f.endswith(".json"):
                continue
            _k = f[:-5]
            if _k in _seen:
                continue
            try:
                with io.open(os.path.join(M3D_OUT, f), "r", encoding="utf-8") as fh:
                    r = json.load(fh)
                out.append({"key": r.get("key"), "name": r.get("name"),
                            "spec": r.get("spec"),
                            "parts_n": len(r.get("parts") or []),
                            "confidence": r.get("confidence"),
                            "created": r.get("created"),
                            "source_pdf": r.get("source_pdf")})
            except Exception:                                # noqa: BLE001
                pass

    def _有产物(key, x=None):
        """这条记录在磁盘上还有产物吗（预览页或 GLB 至少有一个）。
        2026-11-07：Hi3D/procedural 的文件在 HI3D_OUT 目录，也要检查。"""
        if not key:
            return False
        # 普通三维重建产物
        if (os.path.isfile(os.path.join(M3D_OUT, key + ".html"))
                or os.path.isfile(os.path.join(M3D_OUT, key + ".glb"))):
            return True
        # Hi3D/procedural 产物（key 格式：xxx_procedural）
        if (os.path.isfile(os.path.join(HI3D_OUT, key + ".html"))
                or os.path.isfile(os.path.join(HI3D_OUT, key + ".glb"))):
            return True
        return False

    def _归组键(x):
        """同一源文件归一组：优先 source_pdf 全路径，其次名称。"""
        _src = str(x.get("source_pdf") or "").strip()
        if _src:
            return os.path.normcase(os.path.abspath(_src))
        return "name:" + str(x.get("name") or x.get("key") or "")

    # —— ① 打不开的记录：删库 + 清磁盘残留 ——
    _dead = [str(x.get("key") or "") for x in out
             if str(x.get("key") or "") and not _有产物(str(x.get("key")), x)]
    if _dead:
        try:
            from backend.dal.biz_parse_persist import db_delete_model3d as _del3d
            _del3d(_dead)
        except Exception:                                    # noqa: BLE001
            pass
        for k in _dead:
            for p in _glob.glob(os.path.join(M3D_OUT, k + "*")):
                try:
                    os.remove(p)
                except OSError:                             # noqa: BLE001
                    pass
        _dset = set(_dead)
        out = [x for x in out if str(x.get("key") or "") not in _dset]
        print("[三维历史] 已清理打不开的记录 %d 条：%s" % (len(_dead), "、".join(_dead[:5])))

    # ★ key 是 md5 随机哈希，按文件名排等于随机序 → 必须按 created 倒序
    #   （缺 created 的老记录排最后，用文件名兜底稳定次序）
    out.sort(key=lambda x: (x.get("created") or "", x.get("key") or ""), reverse=True)

    # —— ② 同一源文件只留最新一条（其余从库里删掉，避免下次又冒出来）——
    _groups = set()
    _dup = []
    _keep = []
    for x in out:
        g = _归组键(x)
        if g in _groups:
            _dup.append(str(x.get("key") or ""))
            continue
        _groups.add(g)
        _keep.append(x)
    if _dup:
        try:
            from backend.dal.biz_parse_persist import db_delete_model3d as _del3d
            _del3d(_dup)
        except Exception:                                    # noqa: BLE001
            pass
        print("[三维历史] 同名文件只保留最新一条，清理旧记录 %d 条" % len(_dup))
    return _keep[:50]


# ---------- Hi3D 帧门 3D（2026-11-13 下线） ----------
# ★ 用户口径：「帧门 3D (procedural)」会报错、也没人用，去掉该代码。
#   /api/hi3d/* 全链路（build / status / cancel / preview / glb + worker + 盒规格取数）
#   一并删除，前端入口同步移除。只保留产物目录常量：model3d_history 判断历史记录
#   「磁盘上还有没有产物」时仍会查这里（兼容改造前生成过的老文件，避免误删旧记录）。
HI3D_OUT = os.path.join(HERE, "outputs", "hi3d")
os.makedirs(HI3D_OUT, exist_ok=True)
try:
    app.mount("/hi3d-files", StaticFiles(directory=HI3D_OUT), name="hi3d-files")
except Exception:                                            # noqa: BLE001  # silent-by-design: 静态目录挂载失败仅影响历史产物读取
    pass


# ---------- 总装图三维示意图（DWG 总装 BOM → OpenCASCADE 搭建 → AI 补缺） ----------
# 纯新增链路：只读解析记录（ERP 源只读口径不变），不写库、不改既有解析/算价/三维重建。
# 三种示意图（轴测 / 爆炸 / 三视图）共用同一份确定性布局与 OpenCASCADE B-Rep，靠签名缓存复用。
from frontend import biz_assembly_diagram as asm_dia

ASM_OUT = asm_dia.OUT_DIR
os.makedirs(ASM_OUT, exist_ok=True)

_ASSEMBLY_MEDIA = {
    ".png": "image/png",
    ".json": "application/json",
    ".glb": "model/gltf-binary",
    ".glb.gz": "application/gzip",
    ".html": "text/html",
    ".step": "application/step",
    ".stl": "model/stl",
    ".geom.json": "application/json",
}


class AssemblyDiagramIn(BaseModel):
    """/api/assembly/diagram 写入体。"""
    model_config = ConfigDict(extra="ignore")
    key: str = ""               # 解析记录 key（图纸名）
    view: str = "iso"           # iso=轴测 / explode=爆炸 / threeview=三视图
    ai: bool = True             # AI 补缺（只填空白，已有尺寸绝不改写）
    model: str = ""             # 指定 VLM（vlm_model_config.id / .model），空=当前生效
    force: bool = False         # 忽略缓存强制重生成
    product: str = ""           # ★ 2026-10-28 指定 product_prefix 时只渲染该产品（门单逐产品出独立 PNG）


def _assembly_worker(tid, key, view, use_ai, model, force, product=""):
    """示意图后台线程：与 _model3d_worker 同款（ContextVar 携带 task_id → 日志/进度落对任务）。"""
    _thread_task.set(tid)
    st = _TASKS.get(tid)
    if not st:
        return
    _ctok = _cx.set_cancel_event(st["cancel"])
    st.update(running=True, key="", done_key="", error="", log=[],
              pct=0, stage="准备中", started_at=time.time(), last_tick=time.time())
    if st["cancel"].is_set():
        st.update(running=False, error="__CANCELLED__", stage="已取消")
        _cx.reset_cancel_event(_ctok)
        return
    t0 = time.time()
    try:
        _log("🧊 输入：%s（%s · AI %s）"
             % (key, asm_dia.VIEWS.get(view, view), "补缺" if use_ai else "关闭"))
        if model:
            _log("🤖 本次指定 VLM 模型：%s" % model)
        with _capture_stdout():
            r = asm_dia.build(key, view=view, use_ai=use_ai,
                              model=(model or None), force=force,
                              product=(product or ""),
                              cancel=st["cancel"], log=_log, progress=_progress)
        if st["cancel"].is_set():
            raise InterruptedError("用户取消了示意图生成")
        if not r.get("ok"):
            _set_error(r.get("reason") or "无法生成示意图")
            raise RuntimeError(r.get("reason") or "无法生成示意图")
        st["done_key"] = key
        st["result"] = r
        _progress(100, "完成")
        _st = r.get("stats") or {}
        _log("✅ 完成：%s · %d 件 · AI 补 %d 项 · OpenCASCADE %s%s"
             % (r.get("label") or view, _st.get("parts") or 0, _st.get("ai_filled") or 0,
                "OK" if _st.get("freecad") else "降级",
                "（缓存命中）" if r.get("from_cache") else ""))
    except InterruptedError:
        st["cancel"].set()
        _set_error("__CANCELLED__")
        _log("🛑 已取消示意图生成")
    except Exception as e:                                       # noqa: BLE001
        if st["cancel"].is_set():
            _set_error("__CANCELLED__")
            _log("🛑 已取消示意图生成")
        else:
            _log("❌ 示意图生成失败：%s: %s" % (type(e).__name__, e))
            if not st["error"]:
                _set_error("%s: %s" % (type(e).__name__, e))
    finally:
        elapsed = round(time.time() - st.get("started_at", t0), 1)
        _cancel = st["cancel"].is_set()
        st["running"] = False
        st["pct"] = 100 if (not st["error"] and not _cancel) else st["pct"]
        st["stage"] = "已取消" if _cancel else ("完成" if not st["error"] else "失败")
        st["elapsed"] = elapsed
        st["finished_at"] = time.time()
        _log("⏱ 总用时 %.1f s（完成于 %s）"
             % (elapsed, time.strftime("%Y-%m-%d %H:%M:%S")))
        _cx.reset_cancel_event(_ctok)


def assembly_diagram(body: AssemblyDiagramIn):
    """总装图 BOM → 后台生成示意图（轴测 / 爆炸 / 三视图），立即返回 task_id。

    前端点击按钮后轮询 /api/assembly/status，完成后弹窗展示 PNG + 下载链接。
    """
    if isinstance(body, dict):                      # 兼容 visual_router 委托传入的 dict
        body = AssemblyDiagramIn(**body)
    key = (body.key or "").strip()
    if not key:
        raise HTTPException(400, "缺少图纸名（key）")
    view = (body.view or "iso").strip().lower()
    if view not in asm_dia.VIEWS:
        raise HTTPException(400, "不支持的示意图类型：%s" % view)
    tid = _new_model3d_task(key)     # 复用任务注册表（不进解析文件名锁）
    _thread_task.set(tid)
    threading.Thread(target=_assembly_worker,
                     args=(tid, key, view, bool(body.ai),
                           (body.model or "").strip(), bool(body.force),
                           (body.product or "").strip()),
                     daemon=True).start()
    return {"ok": True, "task_id": tid, "view": view}


def assembly_status(task_id: str = ""):
    """示意图生成进度（与 /api/model3d/status 同构，前端可共用轮询逻辑）。"""
    st = _TASKS.get(task_id)
    if not st:
        return {"running": False, "log": [], "done_key": "", "error": "",
                "pct": 0, "stage": "无活动任务", "elapsed": 0, "task_id": task_id,
                "result": None}
    elapsed = (st.get("elapsed")
               if (not st["running"] and st.get("elapsed") is not None)
               else (round(time.time() - st["started_at"], 1) if st["started_at"] else 0))
    return {"running": st["running"], "log": st["log"][-400:],
            "done_key": st["done_key"], "error": st["error"],
            "pct": st["pct"], "stage": st["stage"], "elapsed": elapsed,
            "finished_at": st.get("finished_at"), "task_id": task_id,
            "result": (st.get("result") if not st["running"] and not st["error"] else None)}


def assembly_cancel(task_id: str = ""):
    """取消示意图生成：立即回执（OpenCASCADE 子进程会被杀掉）。"""
    st = _TASKS.get(task_id)
    if not st:
        return {"ok": False, "error": "任务不存在或已结束"}
    st["cancel"].set()
    if st["running"]:
        st["error"] = "__CANCELLED__"
        st["stage"] = "已取消"
        st["running"] = False
        st["last_tick"] = time.time()
        st["log"].append("🛑 收到取消指令：立即停止（后台线程正在收尾）")
    return {"ok": True, "task_id": task_id}


def assembly_file(name: str, download: int = 0):
    """示意图产物（PNG / STEP / STL / GLB / 交互预览 HTML）——文件名只允许 ASCII 白名单。"""
    raw = (name or "").strip()
    safe = os.path.basename(raw)
    if not raw or raw != safe or ".." in raw:
        raise HTTPException(400, "非法文件名")
    media = ""
    for ext, mt in _ASSEMBLY_MEDIA.items():
        if raw.lower().endswith(ext):
            media = mt
            break
    if not media:
        raise HTTPException(400, "不支持的文件类型")
    p = os.path.join(ASM_OUT, raw)
    if not os.path.isfile(p):
        raise HTTPException(404, "示意图文件不存在（请先生成）")
    # ★ 2026-11-29（用户实报「重解析后 3D 还是变形」）：示意图/GLB 文件名由记录键
    #   哈希固定，重建后 URL 不变 —— 浏览器会拿旧的 PNG/GLB 缓存，看起来像没修。
    #   统一要求每次回源校验（ETag/Last-Modified 仍生效，未变时只回 304）。
    return FileResponse(p, media_type=media, filename=(raw if download else None),
                        headers={"Cache-Control": "no-cache, max-age=0"})


def assembly_history(key: str = "", limit: int = 80):
    """总装示意图历史 —— 「最近产物」统一数据源的示意图半边。

    ★ 2026-11-13 用户口径：最新生成的总装示意图必须和三维重建记录一样能查、能看。
    口径：
      · 以磁盘 meta json 为事实（不依赖内存状态，重启后照样查得到）；
      · 只收「整图」（meta["product"] 为空）—— 逐产品图是同一条记录的明细，不单独成卡；
      · 同一 key+view 只留 ts 最新的一份（旧产物被覆盖/重建后不会冒出两条）；
      · 返回体与 /api/assembly/diagram 的 result 同构，前端可直接喂给工作台渲染。
    """
    if not os.path.isdir(ASM_OUT):
        return []
    want = (key or "").strip()
    best = {}
    try:
        names = os.listdir(ASM_OUT)
    except OSError:
        return []
    for f in names:
        if not f.lower().endswith(".json"):
            continue
        base = os.path.join(ASM_OUT, f[:-5])
        try:
            meta = asm_dia._load_meta(base)
        except Exception:                                    # noqa: BLE001
            meta = None
        if not isinstance(meta, dict):
            continue
        if str(meta.get("product") or "").strip():
            continue
        k = str(meta.get("key") or "")
        v = str(meta.get("view") or "")
        if not k or v not in asm_dia.VIEWS:
            continue
        if want and k != want:
            continue
        try:
            r = asm_dia._result(meta, v, base, from_cache=True)
        except Exception:                                    # noqa: BLE001
            continue
        if not r.get("ok"):
            continue
        r["kind"] = "asm"
        sig = (k, v)
        old = best.get(sig)
        if old is None or (r.get("ts") or 0) >= (old.get("ts") or 0):
            best[sig] = r
    out = sorted(best.values(), key=lambda x: (x.get("ts") or 0), reverse=True)
    try:
        out = out[:max(1, min(200, int(limit or 80)))]
    except (TypeError, ValueError):
        out = out[:80]
    return out


# ───────────────────────────────────────────────────────────────────
# 数夫 Soonfor ERP 对接（产品/部件资料推送）
# ★ 2026-11-04：旧模块 frontend.biz_erp_push —— 推产品/部件资料到 Soonfor。
#   注意别名用 _fs（Soonfor），别和上方 biz_erp_fill 的 _erp 覆盖！
#   覆盖会导致 L3238 `_erp.material_index()` AttributeError（真实 bug 修复）。
# ───────────────────────────────────────────────────────────────────
try:
    from frontend import biz_erp_push as _fs_push                # Soonfor 旧模块（产品/部件推送）
except Exception as _e_erp:                                       # noqa: BLE001
    _fs_push = None
    _E_ERP_IMPORT_ERROR = _e_erp  # 导入失败原因；成功路径不进这段


class ErpPushIn(BaseModel):
    """ERP 推送请求体"""
    key: str = Field("", description="装配体 key（从哪个 meta 读 parts/products）")
    meta_path: str = Field("", description="可选：直接传 meta JSON 文件路径")
    push_products: bool = Field(True)
    push_parts: bool = Field(True)
    # ERP 认证（可选：不传则用默认）
    base_url: str = Field("")
    username: str = Field("")
    password: str = Field("")


class ErpManualPushIn(BaseModel):
    """手动新增部件/产品 → 立即推 ERP"""
    kind: str = Field(..., description="'part' | 'product'")
    items: list = Field(..., description="TbMst 数组")
    base_url: str = Field("")
    username: str = Field("")
    password: str = Field("")
    dry_run: bool = Field(False, description="true=只回显将发送的 payload，不推 ERP")


def _soonfor_auth(body):
    """推送凭据：请求里显式传的 > config_app.json 的 erp_api_goods 段 > 代码默认值。

    ★ 2026-11-04：以前前端不传时直接用 `_fs_push.DEFAULT_*`（写死在模块里），
      界面上改 IP/账号根本不生效。现在配置段优先，留空才回落默认 —— 旧调用不变。
    """
    try:
        auth = _fs_push.auth_from_config()
    except Exception:                                             # noqa: BLE001
        auth = _fs_push.SoonforAuth(base_url=_fs_push.DEFAULT_BASE_URL,
                                    username=_fs_push.DEFAULT_USERNAME,
                                    password=_fs_push.DEFAULT_PASSWORD)
    if body.base_url:
        auth.base_url = body.base_url
    if body.username:
        auth.username = body.username
    if body.password:
        auth.password = body.password
    return auth


def erp_push_all(body: ErpPushIn):
    """一键把当前 BOM 的部件 + 产品资料推送到数夫 Soonfor ERP。"""
    if isinstance(body, dict):                      # 兼容 erp_router 委托传入的 dict
        body = ErpPushIn(**body)
    if not _fs_push:
        return {"ok": False, "error": f"biz_erp_push 导入失败: {_E_ERP_IMPORT_ERROR}"}
    # 1. 读 meta
    meta = {}
    # ★ 2026-11-07 审计：meta_path 是请求体完全可控的任意路径，旧代码
    #   `os.path.isfile(body.meta_path)` + `json.load(open(...))` 等于开放
    #   「读服务器上任意 JSON 文件」（配置/密钥/其它图纸结果）。
    #   现只认 ASM_OUT（装配示意图输出目录）内的 *_iso.json：
    #   ① 只取 basename 丢掉传入目录 ② realpath 必须落在白名单目录内
    #   ③ 扩展名/后缀白名单。前端未使用该字段（已核实），收紧零影响。
    if body.meta_path:
        import pathlib as _pl
        _out = _pl.Path(getattr(m, "ASM_OUT", "导出/装配示意图")).resolve()
        _name = _pl.Path(body.meta_path).name
        if not _name.endswith("_iso.json"):
            return {"ok": False, "error": "meta_path 只允许 *_iso.json"}
        _cand = (_out / _name).resolve()
        try:
            _cand.relative_to(_out)
        except ValueError:
            return {"ok": False, "error": "meta_path 越界（只允许装配示意图目录）"}
        if _cand.is_file():
            with open(_cand, encoding="utf-8") as _f:
                meta = json.load(_f)
    if not meta and body.key:
        # 找 ASM_OUT 下最新 iso meta（顺手改成 with，避免文件句柄泄漏）
        import pathlib as _pl
        out = _pl.Path(getattr(m, "ASM_OUT", "导出/装配示意图"))
        metas = sorted(out.glob("*_iso.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for mp in metas:
            with open(mp, encoding="utf-8") as _f:
                d = json.load(_f)
            if body.key in (d.get("key") or ""):
                meta = d; break
        if not meta and metas:
            with open(metas[0], encoding="utf-8") as _f:
                meta = json.load(_f)
    if not meta:
        raise HTTPException(400, "未找到装配体 meta（请先生成 assembly diagram）")

    parts = meta.get("parts") or []
    products = meta.get("products") or meta.get("distinct_products") or []
    if not parts and not products:
        raise HTTPException(400, "meta 里没有 parts/products")

    # 2. 认证：显式传参 > config_app.json(erp_api_goods) > 代码硬编码默认
    auth = _soonfor_auth(body)
    if not auth.username:
        return {"ok": False, "error": "未配置 ERP 用户名：请在 config_app.json 的 erp_api_goods 段填写，或设置环境变量 CAD_BOM_ERP_API_GOODS_USER"}

    # 3. 推送
    report = _fs_push.push_all_to_erp(parts, products, auth,
                                  push_parts_flag=body.push_parts,
                                  push_products_flag=body.push_products)
    return {"ok": report.get("success", False), "report": report}


def erp_push_manual(body: ErpManualPushIn):
    """前端表单手动新增：单条或批量部件/产品资料 → 推 ERP。

    ★ 2026-11-05：字段补齐/校验收进 business_logic.biz_goods_save
      （交易单位 fBusinessUnit、库存单位 fGoodsOUnit、来源类型 fSrcType 等
      手工表单以前没发，ERP 必填校验过不去）。dry_run=true 只回 payload 预览。
    """
    if isinstance(body, dict):                      # 兼容 erp_router 委托传入的 dict
        body = ErpManualPushIn(**body)
    if not _fs_push:
        return {"ok": False, "error": f"biz_erp_push 导入失败: {_E_ERP_IMPORT_ERROR}"}
    if body.kind not in ("part", "product"):
        raise HTTPException(400, "kind 必须是 part 或 product")
    if not body.items:
        raise HTTPException(400, "items 不能为空")
    auth = _soonfor_auth(body)
    if not auth.username:
        return {"ok": False, "error": "未配置 ERP 用户名：请在 config_app.json 的 erp_api_goods 段填写，或设置环境变量 CAD_BOM_ERP_API_GOODS_USER"}
    from business_logic import biz_goods_save as _gsave
    try:
        out = _gsave.save_goods(body.kind, body.items, auth=auth,
                                dry_run=bool(body.dry_run))
    except ValueError as e:
        raise HTTPException(400, str(e))
    out["response"] = out.get("erp_response")
    # ★ 2026-11-05（用户实报「产品行 ERP编码 是空的，对应推的品号就是这个ERP编号」）：
    #   手动推成功的产品资料同样要把品号绑回本地解析行（同名产品），
    #   否则 BOM 树产品行 / ERP复核页的「ERP编码」列还是空的。
    if out.get("ok") and not body.dry_run and body.kind == "product":
        try:
            from business_logic.biz_goods_save import bind_product_codes
            out["bind"] = bind_product_codes(body.items)
        except Exception as e:                                # noqa: BLE001
            out["bind"] = {"ok": False, "message": "品号回绑失败：%s" % e}
    return out


# ---------- 2026-11-04：ERP 对接配置面板（基础数据 › 维护 › ERP 配置） ----------
# 用户口径：「ERP配置放维护组，这里还得能维护对应按钮的 ip 和请求」。
# 行定义/白名单校验都在 business_logic/biz_erp_config.py；这里只做 HTTP 包装。
from business_logic import biz_erp_config as _erp_cfgmod


def erp_config_panel():
    """面板数据：每个按钮组 → 当前生效的 IP / 请求路径 / 表单号 / 接口号 / 账号。"""
    try:
        return _erp_cfgmod.snapshot()
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"读取 ERP 配置失败：{type(e).__name__}: {e}")


def erp_config_save(body: dict = None):
    """保存面板改动 → config_app.json（原子写，密码不回显、留空=不改）。

    body: {"sections": {"erp_api_material": {"base_url": "...", "path": "..."}}}
    """
    body = body or {}
    patch = body.get("sections") if isinstance(body, dict) else None
    if patch is None:
        patch = body if isinstance(body, dict) else {}
    # ★ 2026-11-16 审计：本轮排查里出现过「页面没刷新 → 保存时把地址回写成旧 IP」导致
    #   base_url 在域名/内网 IP 之间来回跳。每次写入都把 base_url 的「旧 → 新」记进日志，
    #   下次配置莫名变回去时能第一时间看出是哪个入口写的。
    try:
        _old_base = ""
        try:
            from common import app_config as _acfgmod
            _raw = _acfgmod.load_app_config() or {}
            _old_base = str((_raw.get("erp_api") or {}).get("base_url") or "")
        # silent-by-design: 读旧配置/写审计日志失败不影响保存主流程（仅诊断信息）
        except Exception:                                          # noqa: BLE001
            pass
        _want = ""
        for _sec, _kv in (patch or {}).items():
            if isinstance(_kv, dict) and "base_url" in _kv:
                if _sec == "erp_api" or not _want:
                    _want = str(_kv.get("base_url") or "")
        _api_log.info("[ERP配置写入] base_url %r → %r（提交段：%s）",
                      _old_base, _want or "(未提交)",
                      ",".join(sorted((patch or {}).keys())) or "-")
    # silent-by-design: 读旧配置/写审计日志失败不影响保存主流程（仅诊断信息）
    except Exception:                                              # noqa: BLE001
        pass
    try:
        res = _erp_cfgmod.save(patch)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"保存 ERP 配置失败：{type(e).__name__}: {e}")
    out = _erp_cfgmod.snapshot()
    out["written"] = res.get("written", {})
    out["changed"] = res.get("changed", False)
    return out


def erp_config_clear(body: dict = None):
    """清掉某一行的独立地址/账号/密码 → 该行重新继承「ERP 通用接口」。"""
    body = body or {}
    try:
        res = _erp_cfgmod.clear_fields(body.get("section"), body.get("keys") or [])
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"清除 ERP 配置失败：{type(e).__name__}: {e}")
    out = _erp_cfgmod.snapshot()
    out["cleared"] = res
    return out


def erp_config_set_enabled(body: dict = None):
    """启用 / 禁用某段接口（默认启用；页面小开关调用）。"""
    body = body or {}
    try:
        res = _erp_cfgmod.set_enabled(body.get("section"), bool(body.get("enabled", True)))
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"切换 ERP 接口状态失败：{type(e).__name__}: {e}")
    out = _erp_cfgmod.snapshot()
    out.update({"changed": res.get("changed", False), "section": res.get("section"),
                "enabled": res.get("enabled", True)})
    return out


def erp_account_sets_get():
    """账套列表 + 当前账套（顶栏与共用集成面板用）。"""
    try:
        return _erp_cfgmod.account_sets()
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"读取账套失败：{type(e).__name__}: {e}")


def erp_account_sets_save(body: dict = None):
    """保存账套名称列表与当前账套 → config_erp.json 的 erp_api 段。

    body: {"names": ["账套A", "账套B"], "current": "账套A"}
    """
    body = body or {}
    try:
        return _erp_cfgmod.save_account_sets(body.get("names") or [],
                                            body.get("current") or "")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"保存账套失败：{type(e).__name__}: {e}")


# ──────────────────────────────────────────────────────────────────────
# ★ 2026-11-05：材料/原料推送（RmData_Inter）—— 单条 + 批量
# 用户口径：material_master 里 erp_pushed=0 的行 → 一键推到数夫 RmData_Inter；
#          推成功后把 ERP 生成的 fGoodsCode 写回 erp_goods_code，同时 erp_pushed=1。
# ──────────────────────────────────────────────────────────────────────

class ErpMaterialPushIn(BaseModel):
    """材料推送请求（单条或批量）。

    入口三选一（或混合）：
      ① match_key="PLY18"  → 从 material_master 按 match_key 读完整行再推；
      ② items=[{...}]       → 直接传原始 material_master 行数组（绕过读库）；
      ③ push_all_unbound=true → 忽略 ①②，把 material_master 里所有 erp_pushed=0 的行都推。
    """
    match_key: str = Field("", description="单条推送：material_master.match_key")
    items: list = Field([], description="批量：直接传 material_master 行数组")
    push_all_unbound: bool = Field(False, description="true=推所有 erp_pushed=0 的材料")
    base_url: str = Field("")
    username: str = Field("")
    password: str = Field("")
    dry_run: bool = Field(False, description="true=只预览 payload，不真推 ERP")


def _erp_pushed(v) -> bool:
    """兼容 erp_pushed=1/'1'/True/None 的宽松判断（SQL Server BIT 可能返回 bool/int）"""
    if v is None:
        return False
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    s = str(v).strip().lower()
    return s in ("1", "true", "yes", "y", "已推")


# ★ 2026-11-05：material_master erp_match_status 状态枚举（4 种）
#   数据库存英文 code，返回给前端时自动映射中文 label + 颜色
ERP_STATUS_ENUMS = {
    "parsed_missing":  "解析补全数据",   # 默认：DB 里新行还没同步 ERP（sort_code/price_unit 可能还是空）
    "erp_synced":      "ERP同步数据",    # ERP 已有编码 / 物料信息（字典同步回来的）
    "erp_pushed":      "已推送ERP成功",  # 推到 Soonfor ERP 建档成功
    "erp_failed":      "ERP推送失败",    # 推 ERP 失败，带 error_msg
    "erp_not_material": "非采购物料（不推送）",  # ★ 2026-11-23 图纸件/件号/自制件，永不进批量推送
    "manual_clear":    "手工清空待取号",  # ★ 2026-11-28 用户在界面删空 ERP 编号，保留删号意图
}
# 默认状态（新行 import 进来就是解析补全数据）
ERP_STATUS_DEFAULT = "parsed_missing"
# 哪些状态会被推送按钮选中（只推这两种）
ERP_STATUS_PUSHABLE = {"parsed_missing", "erp_failed"}


def _is_erp_code(s):
    """material_code 是 ERP 真实编码：纯 ASCII（不含中文/特殊符号）+ ≥5 字符。
    CAD 解析出来的 match_key 含中文/*/×/空格 → 不是 ERP 编码"""
    import re as _re
    if not s or len(s) < 5:
        return False
    return not _re.search(r'[^\x00-\x7F×\s*/\\*]', s)


def _normalize_erp_status(row: dict) -> str:
    """给行算 erp_match_status（DB 里可能空，按现有字段推断）。

    优先级：erp_pushed=True → erp_pushed → erp_synced → parsed_missing
    """
    if _erp_pushed(row.get("erp_pushed")):
        return "erp_pushed"
    ec = str(row.get("erp_goods_code") or "").strip()
    mc = str(row.get("material_code") or "").strip()
    if ec or _is_erp_code(mc):
        return "erp_synced"
    return ERP_STATUS_DEFAULT


def _erp_status_cn(code: str) -> str:
    return ERP_STATUS_ENUMS.get(str(code or "").strip(), ERP_STATUS_ENUMS[ERP_STATUS_DEFAULT])


def erp_push_material(body: ErpMaterialPushIn):
    """推送 1 条或多条材料/原料到 Soonfor ERP RmData_Inter。

    行为：
      · dry_run=true  → 返回即将发送的 TbMst 数组，不调用 ERP；
      · 非 dry_run    → 调 SoonforERP.push_materials()，成功后把 fGoodsCode 写回
                        material_master.erp_goods_code，同时 erp_pushed=1。
    """
    if isinstance(body, dict):                      # 兼容 erp_router 委托传入的 dict
        body = ErpMaterialPushIn(**body)
    if not _fs_push:
        return {"ok": False, "error": f"biz_erp_push 导入失败: {_E_ERP_IMPORT_ERROR}"}
    auth = _soonfor_auth(body)
    if not auth.username:
        return {"ok": False, "error": "未配置 ERP 用户名"}

    # 0. 迁移兜底：确保 material_master 有 erp_pushed / erp_goods_code 两列
    try:
        from common import master_data_crud as _mc0
        _mc0.ensure_columns()
    except Exception:  # noqa: BLE001
        pass

    # 1. 组 items（match_key / items / push_all_unbound 三选一或混合）
    items = list(body.items or [])
    sources = {"items": len(items)}

    if body.push_all_unbound or body.match_key:
        from common import master_data_crud as _mc
        local_rows = _mc.read_table("material_master") or []
        sources["match_key"] = 0
        sources["push_all_unbound"] = 0
        for r in local_rows:
            mk = str(r.get("match_key") or "").strip()
            if body.match_key and mk == body.match_key:
                sources["match_key"] += 1
                items.append(r)
                continue
            if body.push_all_unbound:
                # ★ 2026-11-05：只推 erp_match_status ∈ {parsed_missing, erp_failed} 的
                #   （解析补全数据 + ERP推送失败），已同步/已推过的跳过
                status = str(r.get("erp_match_status") or "").strip() or _normalize_erp_status(r)
                if status in ERP_STATUS_PUSHABLE:
                    sources["push_all_unbound"] += 1
                    items.append(r)
        if not body.match_key and not body.push_all_unbound and not items:
            raise HTTPException(400, "请传 match_key / items / push_all_unbound 三者之一")
        if not items:
            return {"ok": False, "error": "没有可推送的材料（ERP已同步/已推送的跳过了）",
                    "sources": sources}

    # 2. 转 TbMst
    tbms = _fs_push.materials_to_tbmst(items)

    if body.dry_run:
        return {"ok": True, "dry_run": True, "count": len(tbms),
                "tbms": tbms, "sources": sources}

    # 3. 调 ERP —— ★ 2026-11-05 改逐条推。原因：RmData_Inter 批量接口里
    #   只要有 1 条字段不合法（如 fStdUnit 空串），整批全炸，440 条全丢。
    #   逐条推能做到「部分成功写回 + 失败明细返回」，用户能看到哪条挂了。
    erp = _fs_push.SoonforERP(auth)
    report = {"ok": True, "count": len(tbms), "sources": sources,
              "pushed": 0, "failed": 0, "skipped": 0, "fail_items": []}
    _mc2 = None
    written = 0
    for tbm in tbms:
        mk = tbm.get("__local_match_key")
        gk = tbm.get("fGoodsCode")
        try:
            resp = erp.push_materials([{k: v for k, v in tbm.items()
                                        if not k.startswith("__local")}])
            succeed = bool(resp.get("Succeed") or resp.get("succeed"))
        except Exception as e:                                        # noqa: BLE001
            succeed = False
            resp = {"Status": type(e).__name__, "ErrorMessage": str(e)}

        if succeed:
            report["pushed"] += 1
            # 写回本地 material_master：状态 = erp_pushed，ERP 编码同步
            try:
                if _mc2 is None:
                    from common import master_data_crud as _mc2     # noqa: F811
                _mc2.read_table("material_master", {"match_key": mk})
                upd = {
                    "erp_pushed": 1,
                    "erp_goods_code": gk,
                    "erp_match_status": "erp_pushed",
                }
                # material_code（用户可见 ERP 编码列）也同步 —— 用 ERP 返回的 fGoodsCode
                #   之前只写 erp_goods_code（系统内部列），用户看不见
                upd["material_code"] = gk
                _mc2.update_row("material_master", {"match_key": mk}, upd)
                written += 1
            except Exception as e2:                                   # noqa: BLE001
                report.setdefault("writeback_errors", []).append(
                    f"{mk}: {type(e2).__name__}: {e2}")
        else:
            report["failed"] += 1
            # 失败也写回状态 —— 下次推可以过滤掉
            try:
                if _mc2 is None:
                    from common import master_data_crud as _mc2     # noqa: F811
                report["last_error"] = resp.get("ErrorMessage") or resp.get("Status") or str(resp)
                _mc2.update_row("material_master", {"match_key": mk}, {
                    "erp_match_status": "erp_failed",
                })
            except Exception:                                        # noqa: BLE001
                pass
            report["fail_items"].append({
                "match_key": mk, "fGoodsCode": gk,
                "fGoodsName": tbm.get("fGoodsName"),
                "fSortCode": tbm.get("fSortCode"),
                "fStdUnit": tbm.get("fStdUnit"),
                "error": (resp.get("ErrorMessage") or resp.get("Status") or str(resp))[:200],
            })

    report["written"] = written
    report["ok"] = (report["pushed"] > 0)      # 至少推成 1 条就算成功（混合场景）
    report["fail_items"] = report["fail_items"][:50]  # 上限 50 条，防前端炸
    return report


def material_autofill(body: dict = None):
    """自动补全 material_master 行的 sort_code（ERP 类别编号）。

    用户在基础数据页的 sort_code 列选了下拉后，如果没选（或想让系统自动猜），
    调这个接口：后端按 name / category / match_key 自动匹配 goods_sort 分类编号，
    落库到 material_master.sort_code，并返回 sort_name 让前端立即显示中文名。

    body: {match_key} 必填；{apply} 默认 True 落库，False 只预览不落库
    返回: {ok, match_key, sort_code, sort_name, auto_filled:bool, msg}
    """
    body = body or {}
    mk = str(body.get("match_key") or "").strip()
    if not mk:
        raise HTTPException(400, "请传 match_key")
    apply = bool(body.get("apply", True))

    from common import master_data_crud as _mc
    rows = _mc.read_table("material_master", {"match_key": mk})
    if not rows:
        return {"ok": False, "match_key": mk, "msg": f"material_master 里找不到 match_key={mk}"}
    row = rows[0]

    name = str(row.get("name") or "").strip()
    category = str(row.get("category") or "").strip()
    existing = str(row.get("sort_code") or "").strip()

    auto_filled = False
    used = existing
    if not existing:
        # 自动匹配：复用前端推送里的 fallback 链（与 materials_to_tbmst 口径一致）
        try:
            fb_name = _fs_push._fallback_sort_by_name(category) if _fs_push else ""
            fb_mat = _fs_push._fallback_sort_by_material(mk) if _fs_push else ""
            sc = _fs_push._sort_code(name, material=mk) if _fs_push else ""
            used = fb_name or fb_mat or sc
        except Exception:                                            # noqa: BLE001
            used = ""
        auto_filled = bool(used and not existing)

    # 查 sort_name
    sort_name = ""
    if used:
        try:
            from business_logic.biz_erp_autocode import sort_index as _si
            _idx = _si()
            sort_name = (_idx.get("code2name") or {}).get(used, "")
        except Exception:                                            # noqa: BLE001
            pass

    if apply and used and used != existing:
        _mc.update_row("material_master", {"match_key": mk}, {"sort_code": used})

    return {
        "ok": True, "match_key": mk,
        "sort_code": used, "sort_name": sort_name,
        "auto_filled": auto_filled,
        "was_empty": not bool(existing),
        "msg": ("✅ 已自动匹配分类编号 %s (%s)" % (used, sort_name) if used
                else "⚠️ 自动匹配没找到合适的分类编号，请在下拉里手工选（goods_sort 表里没有能命中此材料的分类）"),
    }


def material_autofill_all(body: dict = None):
    """批量：给所有 sort_code 为空的 material_master 行自动匹配分类编号。

    body: {only_empty:true/false} 默认 true，只补空的；false 覆盖已有的
    返回: {ok, total, filled, unchanged, failed, items:[...]}
    """
    body = body or {}
    only_empty = bool(body.get("only_empty", True))
    apply = bool(body.get("apply", True))

    from common import master_data_crud as _mc
    all_rows = _mc.read_table("material_master") or []

    items = []
    filled = unchanged = failed = 0
    for row in all_rows:
        mk = str(row.get("match_key") or "").strip()
        if not mk:
            continue
        existing = str(row.get("sort_code") or "").strip()
        if only_empty and existing:
            unchanged += 1
            continue

        name = str(row.get("name") or "").strip()
        category = str(row.get("category") or "").strip()
        try:
            fb_name = _fs_push._fallback_sort_by_name(category) if _fs_push else ""
            fb_mat = _fs_push._fallback_sort_by_material(mk) if _fs_push else ""
            sc = _fs_push._sort_code(name, material=mk) if _fs_push else ""
            used = fb_name or fb_mat or sc
            sort_name = ""
            if used:
                try:
                    from business_logic.biz_erp_autocode import sort_index as _si
                    _idx = _si()
                    sort_name = (_idx.get("code2name") or {}).get(used, "")
                except Exception:                                    # noqa: BLE001
                    pass
            if used and used != existing:
                if apply:
                    _mc.update_row("material_master", {"match_key": mk}, {"sort_code": used})
                filled += 1
                items.append({"match_key": mk, "sort_code": used, "sort_name": sort_name,
                               "prev": existing, "ok": True})
            else:
                unchanged += 1
        except Exception as e:                                        # noqa: BLE001
            failed += 1
            items.append({"match_key": mk, "sort_code": "", "sort_name": "",
                           "error": str(e), "ok": False})

    return {"ok": True, "total": len(all_rows), "filled": filled,
            "unchanged": unchanged, "failed": failed, "items": items[:100],
            "msg": f"共 {len(all_rows)} 行：自动匹配 {filled} · 无变化 {unchanged} · 失败 {failed}"
                   + ("（预览模式，未落库）" if not apply else "")}


def material_autocode_preview(body: dict = None):
    """批量获取 ERP 编号（预览，不落库）· 服务端闸门。

    ★ 用户「不允许连续点击，需要控制」：这是 ERP 入口，闸门必须在服务端
      （前端禁用只挡单页，多标签页 / 刷新重放 / 直接 POST 都绕得过去）。
    """
    from common import sync_guard as _sg
    ok, reason, wait = _sg.acquire("material_autocode_preview", cooldown=5.0)
    if not ok:
        return {"ok": False, "throttled": True, "reason": reason,
                "retry_after": round(wait, 1), "items": [],
                "msg": ("⏳ 取号正在进行中，请稍候" if reason == "running"
                        else "⏳ 操作太频繁，请 %.0f 秒后再试" % max(1, wait))}
    try:
        return _material_autocode_preview_core(body or {})
    finally:
        _sg.release("material_autocode_preview")


def _material_autocode_preview_core(body):
    """取号预览主体。

    ★ 2026-11-06 修复「我就俩条数据…也没有回填数据」：
      以前读 material_master **全表**（实测 804 行）→ 筛出 647 行 → 只取字典序
      前 50 行 → 当前图纸的 PA6 / Q235 排在第 176 / 184 位，**永远不在弹窗里**，
      用户看到的是一堆无关材料，自然觉得没取到、没回填。
      现在支持 body.file=图纸名：按 _drawing_ctx(file)["materials"] 过滤，
      与基础数据表格 loadTable() 的「按图纸过滤」完全同口径（同一份 ctx）。

    流程：先自动匹配 sort_code → 调数夫 GetAutoCodeValue 取真实 ERP 编码
    → 返回候选列表（不落库）。前端勾选后调 confirm 才写回 material_code。

    body: {match_keys:[...], file:"图纸名", limit:50}
    """
    import time as _time
    _t0 = _time.time()
    stages = []

    def _stage(name, count, detail=""):
        stages.append({"name": name, "count": count, "detail": str(detail),
                       "elapsed": round(_time.time() - _t0, 2)})

    from common import master_data_crud as _mc
    all_rows = _mc.read_table("material_master") or []

    # ERP 真实编码判断：纯 ASCII + ≥5 字符（不含中文/×/空格/特殊符号）
    def _is_erp_code(s):
        import re as _re
        if not s or len(s) < 5: return False
        return not _re.search(r'[^\x00-\x7F×\s*/\\*]', s)

    # 选行：match_keys 指定 OR 筛「需要 ERP 编号」的行
    #   需要 ERP 编号 = ERP 编码缺失（erp_goods_code 空 且 material_code 不是真实 ERP 编码）
    #   —— 不管 erp_match_status 是什么，只要没 ERP 真实编码都能取号
    # ★ 2026-11-06 放宽：之前只筛 parsed_missing / erp_failed；
    #   现在所有 erp_match_status != erp_pushed 的行都可以取号（ERP 未匹配的都能补齐）
    limit = int(body.get("limit") or 50)
    mk_list = body.get("match_keys") or []
    file = str(body.get("file") or "").strip()
    scope = "全库"

    # ★ 按图纸过滤（与基础数据表格 loadTable() 的 file= 同口径）：
    #   FILE_FILTER[material_master] = (match_key, materials)，materials 来自 _drawing_ctx。
    if file:
        try:
            _ctx = _drawing_ctx(file) or {}
            _allow = {str(x) for x in (_ctx.get("materials") or [])}
        except Exception:                                          # noqa: BLE001
            _allow = set()
        all_rows = [r for r in all_rows
                    if str(r.get("match_key") or "") in _allow]
        scope = "图纸「%s」" % file
        limit = max(limit, 500)   # 当前图纸材料有限，绝不能被全库 limit=50 截断

    if mk_list:
        rows = [r for r in all_rows if str(r.get("match_key") or "") in mk_list]
        # ★ 2026-11-06 修复：单行/指定行取号不要再报"全库"——用户点某一行的「获取编号」，
        #   看到弹窗写"全库·逐行取号中"会以为系统把整张表跑了一遍，其实只跑 mk_list 这几行。
        scope = "指定 %d 行" % len(rows) if rows else "指定行（未匹配到）"
    else:
        rows = []
        for r in all_rows:
            raw_status = str(r.get("erp_match_status") or "").strip()
            status = raw_status or _normalize_erp_status(r)
            mc = str(r.get("material_code") or "").strip()
            ec = str(r.get("erp_goods_code") or "").strip()
            # ERP 真实编码 → 不需要取号
            if ec or _is_erp_code(mc):
                continue
            # 已推到 ERP 的 → 不需要取号
            if status == "erp_pushed":
                continue
            rows.append(r)
        rows = rows[:limit]

    _stage("筛选待取号行", len(rows),
           "%s：候选 %d 行" % (scope, len(all_rows)))
    if not rows:
        return {"ok": False, "items": [], "stages": stages, "scope": scope,
                "msg": "没有需要获取 ERP 编号的材料行（%s）" % scope}

    # 先自动补 sort_code（行里已有的 sort_code 不动，空的补）
    for r in rows:
        if not str(r.get("sort_code") or "").strip():
            mk = str(r.get("match_key") or "")
            name = str(r.get("name") or mk)
            cat = str(r.get("category") or "")
            try:
                fb = _fs_push._fallback_sort_by_name(cat) if _fs_push else ""
                fm = _fs_push._fallback_sort_by_material(mk) if _fs_push else ""
                sc = _fs_push._sort_code(name, material=mk) if _fs_push else ""
                r["sort_code"] = fb or fm or sc or ""
            except Exception:                                        # noqa: BLE001
                r["sort_code"] = ""
    _stage("匹配分类编号", sum(1 for r in rows if str(r.get("sort_code") or "").strip()),
           "缺分类 %d 行会被拦下" % sum(1 for r in rows if not str(r.get("sort_code") or "").strip()))

    # 转 GetAutoCodeValue Datas（用 match_key 当 fid，保证回显能对上）
    try:
        from business_logic.biz_erp_autocode import build_datas as _bd, take_codes_unique as _tcu
        # 给每行加 fid = match_key，让 build_datas 用 match_key 当 fID
        # 给每行加 fid —— 优先用 DB 里已存的 fid，fallback match_key，最后 fallback uuid 保证每行唯一
        #   保证 ERP GetAutoCodeValue 批量请求里每行 fID 不一样，取号结果能对上
        import uuid as _uuid
        def _row_fid(r):
            f = str(r.get("fid") or "").strip()
            if f: return f[:40]
            mk = str(r.get("match_key") or "").strip()
            if mk: return mk[:40]
            return _uuid.uuid4().hex[:16]
        preview_rows = [dict(r, fid=_row_fid(r)) for r in rows]
        datas, meta = _bd(preview_rows)
    except Exception as e:                                          # noqa: BLE001
        return {"ok": False, "items": [], "stages": stages, "scope": scope,
                "msg": f"构造取号请求失败：{type(e).__name__}: {e}"}
    _stage("构造取号请求", len(datas), "GetAutoCodeValue Datas")

    # blocked：缺 sort_code 的行
    blocked = meta.get("blocked") or []
    blocked_mks = [str(b.get("fid") or "") for b in blocked]

    # 取号
    # ★ 2026-11-05 用户口径「fID 不一样，只能一次次循环调用」+「并发调用」：
    #   以前把整个 datas 一条报文发出去 → 数夫对同一分类只算一次号，
    #   N 行全拿同一个 AutoCode（复核页看着就是「重复编号」）。
    #   现在走 take_codes_unique：同分类一个对象一条报文、并发投递，
    #   拿到基准号后本地顺延 + 回读 ERP 校验占用，号互不重复才返回。
    try:
        # ★ 2026-11-11：移除与 8364 行重复的 `import take_codes_unique as _tcu`
        #   （同一函数作用域，首次导入已绑定；重复导入是 pyflakes F811 噪音）。
        resp = _tcu([{"fid": d.get("fID"), "SortCode": d.get("SortCode")}
                     for d in datas])
    except Exception as e:                                          # noqa: BLE001
        return {"ok": False, "items": [], "stages": stages, "scope": scope,
                "msg": f"调 ERP 取号失败：{type(e).__name__}: {e}"}
    _stage("调数夫 GetAutoCodeValue + 唯一性回读", len(resp.get("codes") or {}),
           str(resp.get("message") or "")[:80])

    codes = resp.get("codes") or {}   # {match_key: AutoCode}
    erp_msg = resp.get("message") or ""
    # take_codes_unique 没有 succeed 字段：有号就算成功（逐条发时只部分成功也照常返回）
    erp_succeed = bool(resp.get("codes"))
    dup_mks = {str(d.get("fid") or "") for d in (resp.get("dups") or [])}

    # 组装结果（预览，不落库）
    items = []
    for r in rows:
        mk = str(r.get("match_key") or "").strip()
        sc = str(r.get("sort_code") or "").strip()
        sort_name = ""
        if sc:
            try:
                from business_logic.biz_erp_autocode import sort_index as _si
                _idx = _si()
                sort_name = (_idx.get("code2name") or {}).get(sc, "")
            except Exception:                                        # noqa: BLE001
                pass
        code = codes.get(mk, "")
        blocked_reason = ""
        if mk in blocked_mks:
            blocked_reason = next((b.get("blocked") or "缺分类编号"
                                   for b in blocked if str(b.get("fid")) == mk), "缺分类编号")
        # ★ 顺延失败（候选号全被占）的行不能当「取到了」—— 号会重复，落库=抢别人品号
        dup_reason = ""
        if mk in dup_mks:
            dup_reason = "号仍重复（候选号在 ERP 全被占用），已拒绝写库"
        items.append({
            "match_key": mk,
            "name": str(r.get("name") or "").strip(),
            "sort_code": sc,
            "sort_name": sort_name,
            "candidate_code": "" if dup_reason else code,
            "blocked": bool(blocked_reason),
            "blocked_reason": blocked_reason or dup_reason,
            "status": ("blocked" if (blocked_reason or dup_reason)
                       else ("pending" if code else "no_code")),
        })

    _stage("生成候选清单", len(items), "拿到号 %d" % sum(1 for i in items if i["candidate_code"]))
    got = sum(1 for i in items if i["candidate_code"])
    no = sum(1 for i in items if not i["candidate_code"] and not i["blocked"])
    blk = sum(1 for i in items if i["blocked"])

    return {
        "ok": erp_succeed or bool(got),
        "throttled": False,
        "erp_succeed": erp_succeed,
        "erp_message": erp_msg,
        "scope": scope,
        "file": file,
        "stages": stages,
        "elapsed": round(_time.time() - _t0, 2),
        "all_rows": len(all_rows),
        "total": len(rows),
        "got": got,
        "no_code": no,
        "blocked": blk,
        "items": items,
        "assign": resp.get("assign") or {},
        "call_modes": resp.get("call_modes") or {},
        "dup_skipped": [d.get("fid") for d in (resp.get("dups") or [])],
        "msg": f"{scope} 共 {len(rows)} 行：拿到 ERP 编号 {got} · 分类无编码规则 {no} · 缺分类编号 {blk}"
               + ("｜已按唯一性顺延 %d 个号" % (resp.get("assign") or {}).get("changed", 0)
                  if (resp.get("assign") or {}).get("changed") else "")
               + ("｜⚠ %d 行号仍重复已拦下" % len(resp.get("dups") or [])
                  if resp.get("dups") else "")
    }


def material_autocode_confirm(body: dict = None):
    """确认并写回 ERP 编号（把 autocode_preview 的 candidate_code 落库）。

    body: {items:[{match_key, material_code, sort_code}], ...}
          或 {match_keys:[mk1,mk2,...]} —— 从 material_code 当前值回填（适用于
              autocode_preview 的候选 ERP 编号已被前端写入 material_code 字段的场景）
    """
    body = body or {}
    from common import master_data_crud as _mc

    items = body.get("items") or []
    confirmed = 0
    skipped = 0
    failed = 0
    details = []

    for it in items:
        mk = str(it.get("match_key") or "").strip()
        mc = str(it.get("material_code") or it.get("candidate_code") or "").strip()
        sc = str(it.get("sort_code") or "").strip()
        if not mk:
            skipped += 1
            continue
        if not mc:
            # 没拿到编号 → 也不写，保留待处理
            skipped += 1
            details.append({"match_key": mk, "ok": False, "msg": "没有 ERP 编号，跳过"})
            continue
        upd = {
            "material_code": mc,
            "erp_match_status": "erp_synced",  # ERP 已有这个料（我们刚给它建了号）
        }
        if sc:
            upd["sort_code"] = sc
            # ★ 关键修复：sort_code 有值 → 用 goods_sort 全称回填 category
            #   之前 category 存短名（"封边"/"五金"/"板"），用户要求和 ERP 类别编号
            #   下拉框里的全称一致（"封边带"/"其他五金"/"板材类"）
            try:
                from business_logic.biz_erp_autocode import sort_index as _si
                _idx = _si()
                code2name = (_idx.get("code2name") or {})
                if sc in code2name:
                    upd["category"] = code2name[sc]
            except Exception:                                        # noqa: BLE001
                pass
        try:
            n = _mc.update_row("material_master", {"match_key": mk}, upd)
            if n:
                confirmed += 1
                details.append({"match_key": mk, "ok": True, "material_code": mc,
                                "sort_code": sc, "category": upd.get("category",""), "erp_status": "erp_synced"})
            else:
                skipped += 1
                details.append({"match_key": mk, "ok": False, "msg": "行不存在"})
        except Exception as e:                                      # noqa: BLE001
            failed += 1
            details.append({"match_key": mk, "ok": False, "error": str(e)[:120]})

    return {
        "ok": True, "confirmed": confirmed, "skipped": skipped, "failed": failed,
        "details": details[:200],
        "msg": f"已确认写回 {confirmed} 条 · 跳过 {skipped} 条 · 失败 {failed} 条"
    }


def _material_erp_code(row: dict) -> str:
    """行上已有的真实 ERP 编码（没有则空串）。

    ★ 2026-12-02：先认 erp_goods_code。material_code 里历史存过 098/782/841/8881
    这类 3~4 位短码（ERP 真实存在），旧写法只按 `_is_erp_code`（≥5 字符）筛，
    会把有档的物料当缺码重新取号，等于往 ERP 里造重复档。
    """
    ec = str(row.get("erp_goods_code") or "").strip()
    if ec:
        return ec
    mc = str(row.get("material_code") or "").strip()
    return mc if _is_erp_code(mc) else ""


def erp_push_material_autocode(body: dict = None):
    """推送材料到 ERP（逐行「取号 + 建档」一体）★ 2026-11-23 用户口径。

    用户要求：界面不再有「获取编号」这个单独动作 —— 推的时候服务端逐行来：
    ① 调数夫 GetAutoCodeValue 取**这一行**的号；
    ② 立刻调 RmData_Inter 新增把号占住（数夫流水号要等建档后才前进，
       一批号先取完再推，同分类会反复拿到同一个号）；
    ③ 写回 material_master 的编码与推送状态，再处理下一行。
    取不到号的行（缺分类编号 / 接口没返回号）不推，单独列出来。

    body:
        match_keys / match_key  指定行（行级「📤 推」= 单行）
        push_all_unbound=true   推全部可推行（parsed_missing / erp_failed）
        file                    按图纸过滤（与基础数据表格同口径，可选）
        dry_run=true            只出计划：不取号、不写库、不推 ERP
    """
    body = body or {}
    from common import sync_guard as _sg
    ok, reason, wait = _sg.acquire("erp_push_material_autocode", cooldown=3.0)
    if not ok:
        return {"ok": False, "throttled": True, "reason": reason,
                "retry_after": round(wait, 1), "pushed": 0, "autocoded": 0,
                "msg": ("⏳ 推送正在进行中，请稍候" if reason == "running"
                        else "⏳ 操作太频繁，请 %.0f 秒后再试" % max(1, wait))}
    try:
        return _erp_push_material_autocode_core(body)
    finally:
        _sg.release("erp_push_material_autocode")


def _erp_conn_down(text):
    """ERP 连接层失败：后面的行不再逐行等满超时，直接停。"""
    low = str(text or "").lower()
    return any(k in low for k in (
        "timed out", "timeout", "urlopen error", "connection refused",
        "connection reset", "取号接口调用失败", "网络", "errno 10061", "errno 10060"))


def _erp_push_material_autocode_core(body):
    import time as _t
    _t0 = _t.time()
    from common import master_data_crud as _mc
    all_rows = _mc.read_table("material_master") or []
    dry_run = bool(body.get("dry_run"))

    # ---- 1. 选行 ----
    mks = [str(x).strip() for x in (body.get("match_keys") or []) if str(x).strip()]
    mk_one = str(body.get("match_key") or "").strip()
    if mk_one and mk_one not in mks:
        mks.append(mk_one)
    file = str(body.get("file") or "").strip()

    if mks:
        rows = [r for r in all_rows if str(r.get("match_key") or "").strip() in mks]
        # ★ 2026-11-23 用户口径「只处理当前页面数据」：前端把当前页的行 match_key 传上来，
        #   本页之外的待推行一律不碰；page_scope 只影响提示文案。
        scope = (("当前页 %d 行" if body.get("page_scope") else "指定 %d 行") % len(rows))
        if not rows:
            return {"ok": False, "pushed": 0, "autocoded": 0, "scope": scope,
                    "msg": "material_master 里找不到这些 match_key"}
    else:
        if not body.get("push_all_unbound"):
            raise HTTPException(400, "请传 match_keys / match_key / push_all_unbound=true 之一")
        rows = [r for r in all_rows
                if (str(r.get("erp_match_status") or "").strip()
                    or _normalize_erp_status(r)) in ERP_STATUS_PUSHABLE]
        scope = "全部待推材料"
        if file:
            try:
                _ctx = _drawing_ctx(file) or {}
                _allow = {str(x) for x in (_ctx.get("materials") or [])}
                rows = [r for r in rows if str(r.get("match_key") or "") in _allow]
                scope = "图纸「%s」待推材料" % file
            except Exception:                                      # noqa: BLE001
                pass

    if not rows:
        return {"ok": False, "pushed": 0, "autocoded": 0, "scope": scope, "file": file,
                "msg": "没有可推送的材料（%s）" % scope}

    # ---- 1.5 批量一次最多处理 limit 行 ----
    # 逐行取号要一条一条打 GetAutoCodeValue 再回读校验，741 行一次跑会把 ERP 和
    # HTTP 都拖死；默认 50 行/次，剩下的行数用 remaining 告诉前端「再点一次继续」。
    remaining = 0
    if not mks:
        limit = max(1, int(body.get("limit") or 50))
        if len(rows) > limit:
            remaining = len(rows) - limit
            rows = rows[:limit]
            scope += "（前 %d 行）" % limit

    # ---- 2. 哪些行要先取号（只有缺真号的行才取）----
    need = [r for r in rows if not _material_erp_code(r)]
    plan = [{
        "match_key": str(r.get("match_key") or "").strip(),
        "name": str(r.get("name") or "").strip(),
        "sort_code": str(r.get("sort_code") or "").strip(),
        "material_code": _material_erp_code(r),
        "need_code": not _material_erp_code(r),
    } for r in rows]

    if dry_run:
        return {"ok": True, "dry_run": True, "scope": scope, "file": file,
                "count": len(rows), "need_code": len(need), "plan": plan[:200],
                "remaining": remaining,
                "msg": "🔍 预览（未取号、未推 ERP）：%s，其中 %d 行需先取号%s"
                       % (scope, len(need),
                          ("；另有 %d 行下次再推" % remaining) if remaining else "")}

    # ---- 3. 逐行「取一个号 → 立刻新增占号 → 再取下一个」----
    # ★ 2026-11-23 用户口径：数夫 GetAutoCodeValue 的流水号要等该号在 ERP 建档后才前进，
    #   同一分类连着取会反复返回同一个号。所以必须一行一行来：
    #   取号（单行）→ 立刻 RmData_Inter 新增把号占住 → 流水前进 → 再取下一行。
    if not _fs_push:
        return {"ok": False, "pushed": 0, "autocoded": 0, "scope": scope, "file": file,
                "error": f"biz_erp_push 导入失败: {_E_ERP_IMPORT_ERROR}",
                "msg": "推送模块不可用，未取号、未新增"}
    auth = _soonfor_auth(ErpMaterialPushIn())
    if not auth.username:
        return {"ok": False, "pushed": 0, "autocoded": 0, "scope": scope, "file": file,
                "msg": "未配置 ERP 用户名，未取号、未新增"}
    try:
        from business_logic import biz_erp_autocode as _ac
        from business_logic import biz_erp_push_rows as _pushrows
        from business_logic import biz_erp_material_save as _ms
        from common import master_data_crud as _mc0
        _mc0.ensure_columns()          # material_master 的 erp_pushed / erp_goods_code 两列
    except Exception as e:                                    # noqa: BLE001
        return {"ok": False, "pushed": 0, "autocoded": 0, "scope": scope, "file": file,
                "error": f"{type(e).__name__}: {e}",
                "msg": "取号/推送依赖初始化失败"}

    import uuid as _uuid
    erp = _fs_push.SoonforERP(auth)
    blocked, fail_items = [], []
    autocoded = pushed = failed = written = 0
    _used_codes = set()

    def _row_fid(r):
        """取号的 fID：优先库里的 fid，其次 match_key（都保证每行唯一）。"""
        f = str(r.get("fid") or "").strip()
        if f:
            return f[:40]
        mk = str(r.get("match_key") or "").strip()
        return mk[:40] if mk else _uuid.uuid4().hex[:16]

    for r in rows:
        mk = str(r.get("match_key") or "").strip()
        code = _material_erp_code(r)
        _st = str(r.get("erp_match_status") or "").strip()

        # ★ 2026-12-01（实测「管塞」上次失败留下的 020000001 实为「五金底脚」）：
        #   erp_failed 的本地码不能直接拿来重推；先回读 ERP 货品名。
        #   - 同名：号确实存在，标记 matched，不再重复建；
        #   - 异名：清掉错码，重新取一个空闲号（否则会把别人的号写进 BOM）。
        if code and _st == "erp_failed":
            try:
                ex, _trust = _ms.code_exists2([code])
                _names = {str((x or {}).get("name") or "").strip()
                          for x in (ex.get(code) or []) if isinstance(x, dict)}
                _want = str(r.get("name") or mk).strip()
                if code in (ex or {}) and _names:
                    if _want in _names:
                        try:
                            _mc.update_row("material_master", {"match_key": mk}, {
                                "erp_match_status": "matched", "material_code": code})
                        except Exception:                      # noqa: BLE001
                            pass
                        continue
                    _mc.update_row("material_master", {"match_key": mk}, {
                        "material_code": "", "erp_match_status": "parsed_missing"})
                    code = ""
            except Exception:                                  # noqa: BLE001
                pass

        # ---- 3.1 取号（只取这一行的号，拿到就立刻用掉）----
        if not code:
            fid = _row_fid(r)
            try:
                datas, meta = _ac.build_datas([dict(r, fid=fid)])
            except Exception as e:                             # noqa: BLE001
                blocked.append({"match_key": mk, "name": str(r.get("name") or ""),
                                "reason": "构造取号请求失败：%s" % str(e)[:80]})
                continue
            if not datas:                                      # 缺分类编号 → 不取
                m = (meta.get("meta") or {}).get(fid) or {}
                blocked.append({"match_key": mk, "name": str(r.get("name") or ""),
                                "sort_code": str(m.get("sort_code") or ""),
                                "reason": str(m.get("blocked") or "缺分类编号")})
                continue
            m = (meta.get("meta") or {}).get(fid) or {}
            sc = str(m.get("sort_code") or "").strip()
            # ★ 2026-12-01（实测 020000001 已被「五金底脚」占用）：材料不能直接吃
            #   GetAutoCodeValue 返回的号，必须先回读占用、被占就按号段顺延；
            #   与部件 push_rows 共用同一个 _take_one_code，避免两套取号口径。
            code, why = _pushrows._take_one_code(sc, _used_codes)
            if not code:
                reason = "取号失败：%s" % str(why or "接口未返回编号")[:120]
                blocked.append({"match_key": mk, "name": str(r.get("name") or ""),
                                "sort_code": sc, "reason": reason})
                if _erp_conn_down(reason):
                    break
                continue
            _used_codes.add(code)
            upd = {"material_code": code, "erp_match_status": "autocode"}
            if sc:
                upd["sort_code"] = sc
                sname = ((meta.get("index") or {}).get("code2name") or {}).get(sc)
                if sname:
                    upd["category"] = sname
            try:
                if not _mc.update_row("material_master", {"match_key": mk}, upd):
                    blocked.append({"match_key": mk, "name": str(r.get("name") or ""),
                                    "reason": "编号写回失败：行不存在"})
                    continue
            except Exception as e:                             # noqa: BLE001
                blocked.append({"match_key": mk, "name": str(r.get("name") or ""),
                                "reason": "编号写回失败：%s" % str(e)[:80]})
                continue
            autocoded += 1
            r = dict(r, material_code=code, sort_code=sc or r.get("sort_code") or "")

        # ---- 3.2 立刻新增到 ERP（占住这个号，ERP 流水才会前进）----
        try:
            tbm = _fs_push.materials_to_tbmst([dict(r, material_code=code)])[0]
        except Exception as e:                                 # noqa: BLE001
            failed += 1
            fail_items.append({"match_key": mk, "fGoodsCode": code,
                               "fGoodsName": str(r.get("name") or ""),
                               "error": "构造报文失败：%s" % str(e)[:120]})
            continue
        try:
            resp = erp.push_materials([{k: v for k, v in tbm.items()
                                        if not k.startswith("__local")}])
            succeed = bool(resp.get("Succeed") or resp.get("succeed"))
        except Exception as e:                                 # noqa: BLE001
            succeed = False
            resp = {"Status": type(e).__name__, "ErrorMessage": str(e)}

        if succeed:
            pushed += 1
            try:
                _mc.update_row("material_master", {"match_key": mk}, {
                    "erp_pushed": 1,
                    "erp_goods_code": code,
                    "erp_match_status": "erp_pushed",
                    "material_code": code})
                written += 1
            except Exception as e:                             # noqa: BLE001
                fail_items.append({"match_key": mk, "fGoodsCode": code,
                                   "error": "推送成功但写回失败：%s" % str(e)[:100]})
        else:
            failed += 1
            err = str(resp.get("ErrorMessage") or resp.get("Status") or resp)[:200]
            try:
                _mc.update_row("material_master", {"match_key": mk},
                               {"erp_match_status": "erp_failed"})
            except Exception:                                  # noqa: BLE001
                pass
            fail_items.append({"match_key": mk, "fGoodsCode": code,
                               "fGoodsName": str(r.get("name") or ""),
                               "fSortCode": tbm.get("fSortCode"),
                               "fStdUnit": tbm.get("fStdUnit"),
                               "error": err})
            if _erp_conn_down(err):
                break

    return {
        "ok": pushed > 0,
        "scope": scope, "file": file,
        "count": len(rows),
        "autocoded": autocoded,
        "pushed": pushed,
        "failed": failed,
        "written": written,
        "fail_items": fail_items[:50],
        "blocked": blocked[:50],
        "remaining": remaining,
        "error": "",
        "elapsed": round(_t.time() - _t0, 2),
        "msg": "%s：取号 %d 行 · 新增 ERP %d 条 · 失败 %d · 未取到号 %d%s"
               % (scope, autocoded, pushed, failed, len(blocked),
                  (" · 还剩 %d 行待推" % remaining) if remaining else ""),
    }


def erp_config_normalize():
    """一键清理子段的重复 base_url/username → 让它们自动继承顶行。"""
    try:
        res = _erp_cfgmod.normalize_inheritance()
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"清理 ERP 配置失败：{type(e).__name__}: {e}")
    out = _erp_cfgmod.snapshot()
    out["normalize"] = res
    return out


# ---------- 2026-11-04：ERP 产品资料同步（基础数据页展示用） ----------
# 用 POM006_FrmFoolproofRulesSet + WindowsOpenGoods 拉全字段 → upsert 本地 erp_goods_info
from business_logic import biz_erp_goods_sync as _gsync


def erp_sync_goods(body: dict = None, goods_type: str = "", full: bool = False):
    """触发 ERP 产品资料同步（从数夫拉 → 本地按货品类型分表落库）。

    ★ 2026-11-16（用户口径「拉 1/2/3，按不同类型入库，可以分表」）：
      默认只同步 1 产品 / 2 材料 / 3 部件，每类各自分片增量（fOthWhere 带
      fGoodsType='N'），落库路由到 erp_goods_product / material / part；
      4~9 及遗留字母进 erp_goods_other，**默认不拉**，需要时显式传类型。

    ★ 2026-11-27（用户口径「按 fCDate/fModiDate 只同步五分钟前新增或修改的，
      全量只能自己手工触发」）：
      full=False（默认）→ 增量：只处理 5 分钟窗口内新建/修改过的货品；
      full=True        → 全量补缺（**路由层只放行本机 127.0.0.1**，见 erp_router）。

    可选入参：
        goods_type / body.type：'1'|'2'|'3'|'4'..'9'|'all'|'1,3'
        body.where：显式 SQL 片段（手工兜底，给了就忽略类型与时间窗）
        body.full / full：布尔，全量模式
    """
    body = body or {}
    raw_where = body.get("where")
    where = str(raw_where).strip() if raw_where is not None else None
    if where == "":
        where = None
    gt = str(body.get("type") or body.get("types") or goods_type or "").strip()
    _full = bool(full or body.get("full"))
    from common import sync_guard as _sg
    # ★ 2026-12-03（自动拉取实报「部件分类库 操作太频繁」）：闸门按类型隔离。
    #   原来所有 goods_type 共用 `erp_goods_sync`，产品→部件→部件分类库连续三步
    #   间隔不足 8 秒，后两步必被自己的冷却拦掉。按类型分 key 后，同一类仍防连点，
    #   不同类可以顺序拉，互不误伤。
    _guard_key = "erp_goods_sync:%s" % ((gt or "default").strip().lower())
    ok, reason, wait = _sg.acquire(_guard_key, cooldown=8.0)
    if not ok:
        return {"ok": False, "throttled": True, "reason": reason,
                "retry_after": round(wait, 1),
                "msg": ("⏳ 拉取正在进行中，请稍候" if reason == "running"
                        else "⏳ 操作太频繁，请 %.0f 秒后再试" % max(1, wait)),
                "error": "同步被闸门拦截（防连点）"}
    try:
        return _gsync.sync(where=where, types=(gt or None), full=_full)
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"同步 ERP 产品资料失败：{type(e).__name__}: {e}")
    finally:
        _sg.release(_guard_key)


def erp_list_goods(active_only: bool = True, limit: int = 5000, offset: int = 0,
                   keyword: str = "", goods_type: str = ""):
    """读本地 erp_goods_info（基础数据页展示用）。"""
    return _gsync.list_local(active_only=active_only, limit=limit, offset=offset,
                             keyword=keyword or None, goods_type=goods_type or None)


def erp_goods_last_synced():
    """最近一次同步时间（基础数据页状态栏）。"""
    return {"last_synced": _gsync.last_synced()}


def erp_backfill_fif_category(body: dict = None, goods_type: str = ""):
    """回填存量货品的 fIfCategory（是否类货品 0/1）。

    ★ 2026-11-26 用户口径「拉取产品数据需要加 fIfCategory，是否类货品」：
      增量同步只插「本地没有的码」，存量行的这一列补列后一直是 NULL，
      产品资料页看不到值。这里按 fGoodsCode 分批反查 ERP（只拉两列）再回写。

    body 可选：{"type": "1,3", "chunk": 800, "limit": null}
    """
    body = body or {}
    gt = str(body.get("type") or body.get("types") or goods_type or "").strip()
    chunk = body.get("chunk")
    limit = body.get("limit")
    from common import sync_guard as _sg
    ok, reason, wait = _sg.acquire("erp_goods_backfill_category", cooldown=8.0)
    if not ok:
        return {"ok": False, "throttled": True, "reason": reason,
                "retry_after": round(wait, 1),
                "msg": ("⏳ 回填正在进行中，请稍候" if reason == "running"
                        else "⏳ 操作太频繁，请 %.0f 秒后再试" % max(1, wait)),
                "error": "回填被闸门拦截（防连点）"}
    try:
        return _gsync.backfill_fif_category(
            types=(gt or ("1", "3")),
            chunk=int(chunk or 800),
            limit=(int(limit) if limit else None))
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"回填是否类货品失败：{type(e).__name__}: {e}")
    finally:
        _sg.release("erp_goods_backfill_category")


def erp_materials_migrate():
    """把货品资料里已拉到的材料一次性并入本地物料库（★2026-11-23 口径切换）。

    迁移后 erp_goods_material 清空 —— 「ERP货品资料」只剩产品(1)/部件(3)，
    材料统一在「物料库」维护（尺寸进 length_mm/width_mm/height_mm，价格不覆盖）。
    """
    from common import sync_guard as _sg
    ok, reason, wait = _sg.acquire("erp_materials_migrate", cooldown=5.0)
    if not ok:
        return {"ok": False, "throttled": True, "reason": reason,
                "msg": "⏳ 迁移正在进行中，请稍候" if reason == "running"
                       else "⏳ 操作太频繁，请 %.0f 秒后再试" % max(1, wait)}
    try:
        return _gsync.migrate_materials_to_library()
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"材料并入物料库失败：{type(e).__name__}: {e}")
    finally:
        _sg.release("erp_materials_migrate")


def erp_categories():
    """返回内置分类编码映射表（供前端表单下拉用）。

    ★ 2026-11-07：分类编码不再用静态字典 —— `PART_TYPE_TO_SORTCODE_KEY` /
      `MATERIAL_TO_RMQCODE` 在「七区重构」里已随 `frontend/biz_erp_push.py` 一起移除
      （现役实现改走 `biz_erp_autocode.resolve_sort_code` 动态解析），
      这里原来直接访问这两个名字 → AttributeError → 整个接口 500。
      现在改成**有则用、无则降级**，绝不让一个下拉接口把整页打挂。
    """
    if not _erp:
        return {"part_types": {}, "materials": {}, "erp_dict": {},
                "part_type_values": [], "material_values": [], "degraded": True}
    out = {"part_types": {}, "materials": {}, "erp_dict": {},
           "part_type_values": [], "material_values": []}
    # ERP_DICT 在 frontend/biz_erp_push.py（重构后 biz_erp_fill 不再持有）
    try:
        from frontend.biz_erp_push import ERP_DICT as _D
        out["erp_dict"] = dict(_D or {})
    except Exception:                                             # noqa: BLE001
        _D = {}
    # 静态映射若还在就带上（兼容旧部署），不在就返回空 + degraded 标记
    _ptk = getattr(_erp, "PART_TYPE_TO_SORTCODE_KEY", None)
    _rmq = getattr(_erp, "MATERIAL_TO_RMQCODE", None)
    if isinstance(_ptk, dict) and _D:
        out["part_types"] = {k: _D.get(v, "") for k, v in _ptk.items()}
        out["part_type_values"] = sorted({v for v in out["part_types"].values() if v})
    if isinstance(_rmq, dict):
        out["materials"] = dict(_rmq)
        out["material_values"] = sorted({v for v in _rmq.values() if v})
    out["degraded"] = not (out["part_types"] or out["materials"])
    # 分类下拉的真实来源：ERP 分类表（goods_sort），供前端渲染
    try:
        from business_logic import biz_erp_autocode as _acmod
        _idx = _acmod.sort_index() or {}
        _c2n = _idx.get("code2name") or {}
        out["sorts"] = [{"fsortcode": k, "fname": v} for k, v in sorted(_c2n.items())]
        out["sort_count"] = len(out["sorts"])
    except Exception:                                             # noqa: BLE001
        pass
    return out


def erp_catalog(kind: str = "parts"):
    """从 Soonfor ERP BaseFormInter/GetData 拉现有基础资料。
    kind=parts  → 拉现有部件清单 (InterCode=Pt)
    kind=products → 拉现有产品清单 (InterCode=FG)
    """
    try:
        from frontend import biz_erp_catalog
        cat = biz_erp_catalog.SoonforCatalog()
        if kind == "parts":
            rows = cat.list_parts()
        elif kind == "products":
            rows = cat.list_products()
        else:
            return {"ok": False, "error": f"未知 kind={kind}"}
        return {"ok": True, "kind": kind, "count": len(rows), "rows": rows}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}


def erp_sync_units():
    """从数夫 Soonfor ERP ADM009_FrmUnit 拉单位字典 → 写本地库。

    ★ 2026-11-06：存储从 data/erp_dict.db（SQLite）改为 SQL Server 的
       erp_dict_unit 表（business_logic/biz_erp_dict.py）。唯一键 funitcode；
       重复同步只更新 funitname / synced_at。
    """
    try:
        from frontend import biz_erp_catalog
        cat = biz_erp_catalog.SoonforCatalog()
        return cat.sync_units_to_db()
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}


def erp_unit_dict():
    """读本地单位字典（前端下拉用）。★ 2026-11-06：改读 SQL Server erp_dict_unit。"""
    try:
        from business_logic import biz_erp_dict as _dict
        res = _dict.list_units()
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error") or "读取失败",
                    "rows": [], "count": 0}
        if not res.get("rows"):
            return {"ok": False, "error": "未同步（先点「🔄 同步单位字典」）",
                    "rows": [], "count": 0}
        return res
    except Exception as e:
        return {"ok": False, "error": str(e)[:300], "rows": []}


def erp_sync_colors(body: dict = None):
    """ERP 颜色库（COP011_FrmClr / COPM_ClrMst）→ 本地 erp_dict_color。

    ★ 2026-11-25 用户口径「通用接口加个 fFormCode=COP011_FrmClr + fInterCode=COPM_ClrMst，
      同步 fClrCode/fClrName，加个颜色表」。只 upsert，不删本地行；body={dry_run:true} 只预览。
    """
    body = body or {}
    from common import sync_guard as _sg
    ok, reason, wait = _sg.acquire("erp_color_sync", cooldown=5.0)
    if not ok:
        return {"ok": False, "throttled": True, "reason": reason,
                "retry_after": round(wait, 1),
                "message": ("⏳ 颜色库同步正在进行中，请稍候" if reason == "running"
                            else "⏳ 操作太频繁，请 %.0f 秒后再试" % max(1, wait)),
                "count": 0, "stats": {}, "errors": []}
    try:
        from business_logic import biz_erp_dict as _dict
        out = _dict.sync_colors(dry_run=bool(body.get("dry_run", False)))
        out.setdefault("stats", {
            "total": out.get("count", 0),
            "inserted": out.get("added", 0),
            "updated": out.get("updated", 0),
            "unchanged": out.get("unchanged", 0),
        })
        return out
    except Exception as e:                                       # noqa: BLE001
        return {"ok": False, "mode": "erp_api", "count": 0,
                "message": "颜色库同步失败：%s: %s" % (type(e).__name__, str(e)[:200]),
                "stats": {}, "errors": []}
    finally:
        _sg.release("erp_color_sync")


def erp_color_dict(q: str = "", limit: int = 2000):
    """读本地颜色字典（前端颜色下拉）。未同步 → ok=False + 可执行提示。"""
    try:
        from business_logic import biz_erp_dict as _dict
        res = _dict.list_colors(q=q, limit=limit)
        if not res.get("ok"):
            return {"ok": False, "rows": [], "count": 0,
                    "error": res.get("error") or "读取失败"}
        if not res.get("rows") and not q:
            return {"ok": False, "rows": [], "count": 0,
                    "error": "未同步（先点「🔄 同步颜色库」）"}
        return res
    except Exception as e:                                       # noqa: BLE001
        return {"ok": False, "rows": [], "count": 0, "error": str(e)[:300]}


# ---------- 静态挂载：解析结果目录（图纸大图 / 导出文件） ----------
_ROOT = m.CONFIG.get("result_root", "")
try:
    if _ROOT and os.path.isdir(_ROOT):
        app.mount("/files", StaticFiles(directory=_ROOT), name="files")
    else:
        app.mount("/files", StaticFiles(directory=_upload_root()), name="files")
except Exception:                                            # noqa: BLE001
    pass


# ---------- 安全文件服务（替代 StaticFiles 的中文路径问题） ----------
# ★ 2026-10-11：result_root 含中文（如 工作内容），Starlette 的 StaticFiles 对中文路径
#   解码 / 目录穿越校验不稳（实测图纸大图 404、原始中文 URL 400）→ 整张图加载不出、
#   导出的 Excel 也下载不了。改用显式 decode + FileResponse，支持中文路径并做穿越防护。
def serve_img(token: str, size: int = 0, theme: str = "original"):
    import base64 as _b64
    _tok = token.strip()
    # 兼容旧调用：若不是 base64（含非 safe 字符），按原文 subpath 处理
    try:
        _pad = _tok + "=" * (-len(_tok) % 4)
        _dec = _b64.urlsafe_b64decode(_pad).decode("utf-8")
    except Exception:
        _dec = token
    for _root in _allowed_file_roots():
        full = _safe_child(_root, _dec)
        if full and os.path.isfile(full):
            if size or theme != "original":
                from common.drawing_preview import drawing_preview
                try:
                    full = drawing_preview(full, size=size, theme=theme)
                except (OSError, ValueError) as exc:
                    raise HTTPException(400, "图片预览生成失败") from exc
            return FileResponse(full, stat_result=os.stat(full),
                                headers={"Cache-Control": "private, max-age=0, must-revalidate"})
    raise HTTPException(404, "文件不存在")


_WARM_STATE = {"running": False, "done": False, "seconds": 0.0, "started": 0.0}


def _warm_async_enabled():
    """预热是否走后台（默认是）。WEB_WARM_ASYNC=0 退回旧的「监听前同步预热」。"""
    return os.getenv("WEB_WARM_ASYNC", "1").strip().lower() not in ("0", "false", "no", "off")


def _warm_first_screen():
    """首屏预热：列表页首查缓存 + 物料库 / 净尺寸 / fid / 单位 / 分类 / ERP 物料索引。"""
    _WARM_STATE.update(running=True, done=False, started=time.time())
    try:
        _wt0 = time.time()
        _t = time.time()
        try:
            m.db_list_parse()
            _d1 = time.time() - _t
        except Exception:                    # noqa: BLE001
            _d1 = -1.0
        _t = time.time()
        try:
            ds.get_status_many([])
            _d2 = time.time() - _t
        except Exception:                    # noqa: BLE001
            _d2 = -1.0
        _t = time.time()
        try:
            qt.list_quotes()
            _d3 = time.time() - _t
        except Exception:                    # noqa: BLE001
            _d3 = -1.0
        _valuation_list(False)
        # ★ 2026-11-23 用户实报「打开图纸慢，明明没几条数据」：
        #   BOM 树接口的 4s 冷启动来自两份 12.3 万行物料索引（MaterialDB 4s、
        #   net_dims 2.5s）。它们与具体图纸无关，放在监听前预热，用户点开图纸时
        #   直接命中缓存；不预热则第一张图每次都要等这两份全表扫描。
        _t = time.time()
        try:
            from backend.bom_master_data import material_db as _mdb_warm
            _mdb_warm()
            _d4 = time.time() - _t
        except Exception:                    # noqa: BLE001
            _d4 = -1.0
        _t = time.time()
        try:
            from common.net_dims import material_lib_index as _nd_warm
            _nd_warm()
            _d5 = time.time() - _t
        except Exception:                    # noqa: BLE001
            _d5 = -1.0
        # ★ 2026-11-25（用户实报「一次保存后端处理这么久，就这点数据」）：
        #   保存链路里还有两份全表索引是懒加载的 —— 物料主档 fid 索引（实测 3.3s 首载）
        #   和单位换算库（2.2s 首载）。不在启动前预热，用户第一次点保存就全压在这一次里。
        _t = time.time()
        try:
            from common.material_fid import fid_index as _fid_warm
            _fid_warm()
            _d6 = time.time() - _t
        except Exception:                    # noqa: BLE001
            _d6 = -1.0
        _t = time.time()
        try:
            from backend.bom_units import unit_db as _udb_warm
            _udb_warm()
            _d7 = time.time() - _t
        except Exception:                    # noqa: BLE001
            _d7 = -1.0
        # ★ 2026-11-25：树状表入库（bt.build_rows）会给缺 sort_code 的行现算分类，
        #   首次要走 goods_sort 全表建索引（实测 1~6s）。这跟具体图纸无关，提前预热。
        _t = time.time()
        try:
            from frontend.biz_erp_push import _get_sort_index as _sort_warm
            _sort_warm()
            _d8 = time.time() - _t
        except Exception:                    # noqa: BLE001
            _d8 = -1.0
        # ★ 2026-11-25：ERP 复核载荷 / 缺口处理要用的物料主档索引（12.3 万行，首载 2.6s）。
        _t = time.time()
        try:
            from business_logic.biz_erp_fill import material_index as _erpidx_warm
            _erpidx_warm()
            _d9 = time.time() - _t
        except Exception:                    # noqa: BLE001
            _d9 = -1.0
        # ★ 2026-12-03：BOR 树要 ERP 制程/工序码（_erp_mr_master/_erp_prc_master 各一次 HTTP），
        #   冷进程首次要 20s+；后台先取好，用户点 BOR 卡页不再等。
        _t = time.time()
        try:
            from business_logic import biz_erp_push as _bep_warm
            _bep_warm._erp_mr_master()
            _bep_warm._erp_prc_master()
            _d10 = time.time() - _t
        except Exception:                    # noqa: BLE001
            _d10 = -1.0
        print(f"[预热] 首屏列表预热完成 {time.time()-_wt0:.2f}s"
              f"（db_list={_d1:.2f}s status={_d2:.2f}s quotes={_d3:.2f}s"
              f" 物料库={_d4:.2f}s 净尺寸索引={_d5:.2f}s"
              f" fid索引={_d6:.2f}s 单位库={_d7:.2f}s 分类索引={_d8:.2f}s"
              f" ERP物料索引={_d9:.2f}s ERP制程工序={_d10:.2f}s）", flush=True)
    except Exception as _e:                  # noqa: BLE001
        print(f"[预热] 首屏列表预热失败（不影响服务）：{type(_e).__name__}: {_e}", flush=True)
    _WARM_STATE.update(running=False, done=True,
                       seconds=round(time.time() - _WARM_STATE["started"], 2))


@app.on_event("startup")
def _warm_on_startup():
    """监听已开始后再预热：端口立刻可用，页面不必先等索引建完。"""
    if not _warm_async_enabled():
        return                     # WEB_WARM_ASYNC=0：main() 里已同步跑过一遍
    threading.Thread(target=_warm_first_screen, name="warm-first-screen",
                     daemon=True).start()


@app.on_event("startup")
def _log_cleanup_on_startup():
    """日志自动清理：启动即检查，之后每 6 小时检查；每个自然日最多跑一次。"""
    try:
        from common import log_cleanup
        log_cleanup.start_background()
    except Exception as _e:                                  # noqa: BLE001
        print("[日志清理] 自动清理线程启动失败（不影响服务）：%s: %s"
              % (type(_e).__name__, _e), flush=True)


@app.get("/api/warm/status")
def api_warm_status():
    """预热进度（排障用）：首屏慢时先看这里是不是还在建索引。"""
    return dict(_WARM_STATE)


def main():
    import errno as _errno
    import socket as _socket
    import webbrowser as _wb

    # ★ 2026-10-17 技术栈修正：端口不再两处硬编码，统一从 common.config_overlay.WEB_PORT 取
    #   （2026-11-29 用户口径：固定 8011，不再支持 WEB_PORT 覆盖；导入失败兜底 8011）。
    try:
        from common.config_overlay import WEB_PORT as _CFG_PORT
    except Exception:                                            # noqa: BLE001
        _CFG_PORT = 8011
    # ★ 2026-11-19（用户口径「本机 IP 要能访问、不要 token 逻辑」）：默认监听所有网卡，
    #   局域网/本机 IP 直接可访问；只给本机用时显式 set WEB_HOST=127.0.0.1。
    # ★ 2026-11-25（用户口径「ip 改成 *:8011」）：WEB_HOST 接受 `*` / `0.0.0.0` 两种写法，
    #   实际绑定都是 0.0.0.0，启动日志统一显示 `*:8011`（netstat 里仍是 0.0.0.0:8011）。
    _HOST_RAW = (os.getenv("WEB_HOST", "").strip() or "*")
    _HOST = "0.0.0.0" if _HOST_RAW in ("*", "0.0.0.0") else _HOST_RAW
    _HOST_LABEL = "*" if _HOST == "0.0.0.0" else _HOST
    _PORT = _CFG_PORT
    # 本机浏览器仍用回环地址打开（0.0.0.0 不是真实可点地址）。
    _URL = f"http://127.0.0.1:{_PORT}/"

    def _port_in_use(host, port):
        try:
            with _socket.create_connection((host, port), timeout=1.0):
                return True
        except OSError:
            return False

    def _ensure_local_redis():
        """启动后端前确保本地 Redis(127.0.0.1:6379) 已在；未起则拉起项目内便携实例。
        拉起失败不阻断后端——biz_cache 有内存降级兜底。"""
        import subprocess as _sp
        try:
            if _port_in_use("127.0.0.1", 6379):
                return
            rdir = os.path.join(HERE, "redis")
            exe = os.path.join(rdir, "app", "redis-server.exe")
            conf = os.path.join(rdir, "redis.conf")
            if not (os.path.exists(exe) and os.path.exists(conf)):
                return
            data_dir = os.path.join(rdir, "data")
            os.makedirs(data_dir, exist_ok=True)
            _sp.Popen([exe, conf], cwd=data_dir,
                       creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0))
            print("[启动] 本地 Redis 已拉起 (127.0.0.1:6379)", flush=True)
        except Exception as _e:  # noqa: BLE001
            print(f"[启动] 本地 Redis 拉起失败，降级内存缓存：{type(_e).__name__}: {_e}", flush=True)

    def _open_browser():
        try:
            _wb.open_new(_URL)
        except Exception:
            pass

    def _already_running():
        # 端口被占 → 说明服务已在运行。
        # ★ 2026-11-24（用户实报「为啥超时了」）：这里原来会**打开浏览器**再 SystemExit(0)。
        #   看门狗对子进程退出是无条件 2 秒重启，于是第二个看门狗会「起进程 → 打开浏览器 →
        #   退出 → 2 秒后再起」，每 2 秒完整 import 一遍后端（几秒 CPU）并弹一次浏览器，
        #   把正在服务的那个实例拖到整体慢 ~100 倍：实测模板同步 0.11s→10.24s、
        #   产品/物料两步各卡满 300s 客户端超时（`完成 612.0s · 失败 2/6`）。
        #   现在：不碰浏览器，只打印后以退出码 0 退出；run_server 见 rc=0 就一并停下。
        print(f"\n[提示] 端口 {_PORT} 已被占用 —— 已有实例在运行，本实例直接退出：{_URL}", flush=True)
        raise SystemExit(0)

    _ensure_local_redis()

    # ★ 2026-11-19：首次部署且缺域配置时，按对应模板生成（已存在绝不覆盖）。
    try:
        from common.app_config import ensure_deploy_config as _ensure_cfg
        _ensure_cfg()
    except Exception:                                            # noqa: BLE001
        pass

    # 0.0.0.0 不是可连接地址，探测端口一律用回环地址
    if _port_in_use("127.0.0.1" if _HOST == "0.0.0.0" else _HOST, _PORT):
        _already_running()

    # 端口空闲：启动服务，并在约 1.5s 后自动打开浏览器
    import threading, time
    try:
        from common.version import banner as _ver_banner
        print("[版本] " + _ver_banner(), flush=True)
    except Exception:
        pass
    threading.Thread(target=lambda: (time.sleep(1.5), _open_browser()), daemon=True).start()
    # ★ 2026-11-19（用户实报「点开 BOM 页 /api/history 第一位要 19 秒」）：
    #   离线实测本接口的业务逻辑并不慢 —— db_list_parse 0.37s、list_quotes 0.09s、
    #   _valuation_list 0.06s（热态 HTTP 0.07~0.32s）。慢在两件与查询无关的事：
    #   ① 进程冷启动：SQLAlchemy 连接池首连 + 报价快照/状态批量读全压在第一个请求里；
    #   ② 服务里正在跑保存（保存同步做「分析材料」重派生 + 树整棵入库 + 报价重算，
    #      十几秒），同进程的其它请求排在它后面。
    #   ①在**监听之前同步预热**（不能放后台线程：线程和首个请求并发抢连接池，
    #   实测把首请求从 0.3s 拖到 4.3s）。②属于保存链路的耗时，不在列表接口里。
    # ★ 2026-11-27（P2）：预热不再串在 uvicorn.run 之前 —— 实测进程 14:02:42 起、
    #   端口 14:03:26 才可连（44.1s，其中预热 27.70s），期间页面直接「连不上」。
    #   现在由 startup 钩子起后台线程跑（见 _warm_first_screen）：预热只影响
    #   「第一次打开图纸」的耗时，不该挡住端口。要退回旧的阻塞式：WEB_WARM_ASYNC=0。
    if not _warm_async_enabled():
        _warm_first_screen()
    # ★ 2026-11-16 删除：部件名 AI 匹配结论落库缓存（原 biz_part_name_match.enable_db_cache）。
    #   该模块的唯一业务调用方是部件结构模板，模板功能下线后一并移除。
    # 读请求不再隐式执行 ALTER TABLE；启动时一次性完成运行期结构检查。
    try:
        from common.generic_table_api import ensure_runtime_schema as _ensure_rt_schema
        _failures = _ensure_rt_schema()
        if _failures:
            _api_log.warning("运行期库结构检查有 %d 项失败（服务继续启动）", len(_failures))
    except Exception:                                          # noqa: BLE001
        _api_log.warning("运行期库结构检查初始化失败（服务继续启动）", exc_info=True)
    # ★ 2026-11-21（用户口径「后台五分钟自动拉取」）：ERP 主数据定时任务。
    #   必须放在 uvicorn.run **之前**起线程吗？不必——线程只对 127.0.0.1 发 HTTP，
    #   但早一轮拉取对首屏更有用；这里启动，线程首轮会等监听生效（失败只记录不退出）。
    try:
        from backend import erp_auto_pull as _eap
        _eap.start()
    except Exception as _e:                                    # noqa: BLE001
        _api_log.warning("ERP 自动拉取线程启动失败（不影响服务）：%s: %s",
                         type(_e).__name__, _e)
    try:
        _lan = ""
        if _HOST == "0.0.0.0":
            try:                                   # 顺带把本机 IP 打出来，方便直接复制访问地址
                _ip = _socket.gethostbyname(_socket.gethostname())
                if _ip and not _ip.startswith("127."):
                    _lan = f"  |  本机IP访问 http://{_ip}:{_PORT}/"
            except Exception:                                    # noqa: BLE001
                pass
        print(f"[启动] 正在监听 {_HOST_LABEL}:{_PORT}  （本机 {_URL}）{_lan}", flush=True)
        uvicorn.run(app, host=_HOST, port=_PORT, log_level="warning")
    except OSError as _e:
        _msg = str(_e)
        if getattr(_e, "errno", None) in (_errno.EADDRINUSE, 10048) or "10048" in _msg or "Address already in use" in _msg:
            _already_running()
        else:
            print(f"\n[错误] 服务启动失败: {_e}", flush=True)
        raise SystemExit(1)


# =====================================================================
# ★ 2026-11-05 全局表格重构 —— 两个示例路由
# =====================================================================
#
# 路由 1：/demo/goods-sort —— 扁平表 + HTMX 分页
# 路由 2：/demo/bom-tree     —— 树形表 + Alpine.js 展开/折叠
#
# 这两个页面用 Jinja2 模板渲染，是之后迁移其他表的模板。
# 旧页面（index.html 的 SPA 单页）继续走 FileResponse，不受影响。
# =====================================================================
if _tpl_env is not None:
    from common.table_helpers import Column, Pagination, build_tree, flatten_tree

    # ---- 示例 1：goods_sort 扁平表 + HTMX 分页 ----
    _GS_COLUMNS = [
        Column(key="fsortcode", title="分类编码", width="110px"),
        Column(key="fsortname", title="分类名称", width="160px"),
        Column(key="fgoodstype", title="ERP 类型", width="90px", align="center"),
        Column(key="fpsortcode", title="父级编码", width="110px"),
        Column(key="updated_at", title="更新时间", width="180px", align="right"),
    ]

    def _render(tpl_name: str, ctx: dict) -> HTMLResponse:
        tpl = _tpl_env.get_template(tpl_name)
        return HTMLResponse(tpl.render(**ctx))

    @app.get("/demo/goods-sort", tags=["工具类"])
    async def demo_goods_sort(request: Request, page: int = 1, size: int = 15):
        """goods_sort 分页表 —— HTMX 增量加载。"""
        import pandas as pd
        from common.db_common import engine as _eng
        eng = _eng()
        df = pd.read_sql("SELECT fsortcode, fsortname, fgoodstype, fpsortcode, updated_at FROM goods_sort ORDER BY fsortcode", eng)
        items = df.to_dict(orient="records")
        total = len(items)
        start = (page - 1) * size
        pager = Pagination(page=page, size=size, total=total, items=items[start:start + size])
        return _render("pages/goods_sort.html", {
            "columns": _GS_COLUMNS,
            "pager": pager,
            "hx_endpoint": "/demo/goods-sort",
            "page_title": "ERP 物料分类（goods_sort）",
        })

    # ---- 示例 2：bom_tree 树形表 + Alpine.js 展开/折叠 ----
    @app.get("/demo/bom-tree", tags=["工具类"])
    async def demo_bom_tree(request: Request, pdf_name: str = None):
        """BOM 树 —— 全量渲染 + Alpine.js 展开折叠，不分页。"""
        import pandas as pd
        from common.db_common import engine as _eng
        eng = _eng()
        # ★ 2026-11-07 审计：旧写法靠 `'` 翻倍拼 WHERE，仍是可注入的字符串拼接；
        #   改为 SQLAlchemy text() + 绑定参数，并显式指定列名（空结果时 DataFrame 也有列）。
        from sqlalchemy import text as _sqltext
        _cols = ["pdf_name", "seq", "level", "parent", "part_no", "drawing_no", "name", "material",
                 "node_type", "part_type", "make_type", "qty", "subtotal", "updated_at"]
        sql = "SELECT " + ", ".join(_cols) + " FROM bom_tree"
        params = {}
        if pdf_name:
            sql += " WHERE pdf_name = :pdf"
            params["pdf"] = pdf_name
        sql += " ORDER BY pdf_name, level, seq"
        with eng.connect() as _c:
            _rows = [dict(r) for r in _c.execute(_sqltext(sql), params).mappings().all()]
        df = pd.DataFrame(_rows, columns=_cols)
        # ★ parent 字段存的是父节点的 name，不是 seq —— 用 (pdf_name, name) 建映射找父节点 _id
        df["_id"] = df.apply(lambda r: f"{r['pdf_name']}|{r['seq']}", axis=1)
        # 同一 pdf 内 name → 父节点 _id（level 小 1 且 name 等于 parent 字段）
        df_parents = df.copy()
        df_parents["_parent_target"] = df_parents.apply(lambda r: f"{r['pdf_name']}|{r['parent']}" if pd.notna(r['parent']) and r['parent'] else None, axis=1)
        # 建立 (pdf_name, name) → _id 的字典
        name_to_id = {}
        for _, r in df.iterrows():
            key = (r['pdf_name'], str(r['name']).strip())
            name_to_id.setdefault(key, r['_id'])
        # 回填 _parent_id：在同一 pdf 内找 name == parent 的节点
        def _find_parent(r):
            p = r.get('parent')
            if not p or (isinstance(p, float) and pd.isna(p)):
                return None
            return name_to_id.get((r['pdf_name'], str(p).strip()))
        df["_parent_id"] = df.apply(_find_parent, axis=1)
        flat = df.to_dict(orient="records")
        tree = build_tree(flat, id_key="_id", parent_key="_parent_id")
        flat_list = flatten_tree(tree, id_key="_id")
        # ★ 彻底清理 pandas/numpy 非标量类型 —— Jinja2 |tojson 要求纯 JSON-safe
        import numpy as _np, math as _math, decimal as _decimal
        def _clean(v):
            if v is None: return None
            if hasattr(v, 'strftime'): return v.strftime("%Y-%m-%d %H:%M:%S")
            if isinstance(v, _np.generic): v = v.item()
            if isinstance(v, _decimal.Decimal): v = float(v)
            if isinstance(v, float) and (_math.isnan(v) or _math.isinf(v)): return None
            return v
        for node in flat_list:
            for k, v in list(node.items()):
                node[k] = _clean(v)
        columns = [
            Column(key="name", title="名称", width="280px"),
            # ★ 2026-11-14 来源图号：用户口径「图号必须跟图纸对上」—— 单列显示真图号，
            #   与「件号」分开；缺号留空（缺口面板另有清单），绝不拿件号顶替。
            Column(key="drawing_no", title="图号", width="140px"),
            Column(key="part_no", title="件号", width="140px"),
            Column(key="node_type", title="类型", width="70px", align="center"),
            Column(key="part_type", title="构件分类", width="110px"),
            Column(key="material", title="材质", width="100px"),
            Column(key="qty", title="用量", width="80px", align="right"),
            Column(key="make_type", title="自/外", width="80px", align="center"),
            Column(key="subtotal", title="小计", width="100px", align="right",
                   render=lambda v, r: f"¥{float(v):,.2f}" if v else ""),
        ]
        return _render("pages/bom_tree.html", {
            "columns": columns,
            "flat_list": flat_list,
            "page_title": "BOM 树（树形展开）",
        })


# =====================================================================
# 路由注入（★ 必须放在文件**末尾**）
#   2026-11-07 修复 P0：这段原在上方 2300 行附近，但 inject_core / inject_parse
#   引用了 _load_parse_record / _validate_record_save / _persist_record_save，
#   而它们定义在后面 → 模块级 NameError → `import backend.web_api` 直接失败。
#   线上服务当时只是还持着旧的内存代码，所以看着正常；**下次重启即起不来**。
#   铁律：任何 inject_*/include_router 都必须放在它引用的所有函数之后。
# =====================================================================
# ---------- 挂载 BOM 核心路由（依赖辅助函数定义完成后挂载） ----------
# ★ 2026-11-07 修复 P0：inject_core 原在 `_load_parse_record` 定义**之前**调用，
#   模块级 NameError → `import backend.web_api` 直接失败，重启即起不来
#   （运行中的进程只是还拿着旧的内存代码，所以看不出问题）。
#   铁律：inject_core 必须放在它引用的**所有**辅助函数之**后**。
def _load_parse_record(key):
    """按图纸名取解析记录；不存在即 404（record / record_save / record_confirm_gaps /
    record_provision_gaps 共用，2026-10-15 本文件内部结构优化·去重）。"""
    rec = m.db_load_parse(key) or {}
    if not rec:
        raise HTTPException(404, _no_record_msg(key))
    return rec


# ---------- 挂载 BOM 核心路由（依赖辅助函数定义完成后挂载） ----------
from backend.routers import bom_router
from business_logic import biz_drawing_status as _ds_mod
from business_logic import biz_confirm as _cfm_mod
bom_router.inject_core(
    engine=m,
    state=None,
    valuation_list=_valuation_list,
    valuation_for=_valuation_for,
    valuation_from_quote=_valuation_from_quote,
    no_record_msg=_no_record_msg,
    load_parse_record=_load_parse_record,
    normalize_record=_normalize_record,
    validate_record_save=_validate_record_save,
    persist_record_save=_persist_record_save,
    ds=_ds_mod,
    cfm=_cfm_mod,
    confirm_fn=record_confirm,
    confirm_gaps_fn=record_confirm_gaps,
    record_full=record,
    # ★ 2026-11-16：导出 Excel 与 BOM 确认页必须同一份 product/parts
    #   （_build_tree_for 是唯一建树入口，别在导出路由里另拼一套）
    build_tree_for=_build_tree_for,
)
app.include_router(bom_router.router)

# ---------- 挂载图纸解析路由 ----------
# 上传路由保持单文件参数；目录与审计日志在每次请求时读取运行时配置，
# 避免配置切换后仍写向进程启动时的旧目录。
from backend.upload_service import save_upload_file as _save_upload_file_impl


async def _save_upload_file(file):
    from common.app_config import upload_dir as _upload_dir
    res = await _save_upload_file_impl(
        file, upload_dir=_upload_dir(), op_log=_op_log)
    # 同名文件重传会原子覆盖源文件：旧检查阶段的矢量/几何预解析必须同步失效，
    # 否则①检查/②解析可能命中上一版内容。解析记录/产物由前端 record_delete 清理。
    try:
        from backend import cad_precheck as _pc
        _pc.drop((res or {}).get("path"))
    except Exception as _pce:                                      # noqa: BLE001
        print(f"[提示] 上传后预解析缓存失效跳过：{type(_pce).__name__}: {_pce}")
    return res

from backend.routers import parse_router
parse_router.inject_core(
    engine=m,
    save_upload_file=_save_upload_file,
    impl={
        "parse": parse,
        "parse_status": parse_status,
        "parse_cancel": parse_cancel,
        "parse_modes": parse_modes,
        "parse_log": parse_log_detail,
        "preflight": preflight,
        "drawing_check": drawing_check,
        "drawing_structure": drawing_structure,
        "structure_to_bom": structure_to_bom,
        "drawing_standard_doc": drawing_standard_doc,
        "drawing_standard_pdf": drawing_standard_pdf,
        "image_geometry": image_geometry,
        "manual_confirm_gaps": manual_confirm_gaps,
        "manual_confirm_get": manual_confirm_get,
        "manual_confirm_save": manual_confirm_save,
        "skills_list": skills_list,
        "skill_detail": skill_detail,
        "skill_recommend": skill_recommend,
        "skills_match": skills_match,
        "skill_validate": skill_validate,
        "skill_review": skill_review,
        "skill_save_labels": skill_save_labels,
        "api_geom": api_geom,
        "api_CAD图层解析": api_CAD图层解析,
        "api_cad_frames": api_cad_frames,
    },
)
app.include_router(parse_router.router)

# ---------- 挂载尺寸链路由（墙段→柜体→板件 预览）----------
from backend.routers import dim_chain_router
dim_chain_router.inject_core(impl={
    "api_cad_dim_chains": api_cad_dim_chains,
})
app.include_router(dim_chain_router.router)

# ---------- 挂载 3D/可视化 + 工具类路由 ----------
from backend.routers import visual_router
visual_router.inject_core(impl={
    "model3d_build": model3d_build,
    "model3d_status": model3d_status,
    "model3d_cancel": model3d_cancel,
    "model3d_preview": model3d_preview,
    "model3d_glb": model3d_glb,
    "model3d_parts": model3d_parts,
    "model3d_history": model3d_history,
    "assembly_diagram": assembly_diagram,
    "assembly_status": assembly_status,
    "assembly_cancel": assembly_cancel,
    "assembly_file": assembly_file,
    "assembly_history": assembly_history,
})
app.include_router(visual_router.router)

from backend.routers import misc_router
misc_router.inject_core(impl={
    "serve_img": serve_img,
    "doc": doc,
    "table_meta": table_meta,
    "table_read": table_read,
    "table_upsert": table_upsert,
    "table_delete": table_delete,
    "overhead_read": overhead_read,
    "overhead_write": overhead_write,
    "waste_read": waste_read,
    "waste_write": waste_write,
    "biz_rules_read": biz_rules_read,
    "biz_rules_write": biz_rules_write,
    "glossary_read": glossary_read,
    "glossary_save": glossary_save,
    "status_transitions": status_transitions,
    "status_list": status_list,
    "status_read": status_read,
    "status_set": status_set,
    "user_login": user_login,
})
app.include_router(misc_router.router)

# ---------- 根路径与静态资源（2026-11-13 T1.4 搬出） ----------
from backend.routers import static_router
static_router.inject_core(impl={
    "help_page": help_page,
})
app.include_router(static_router.router)

# ---------- VLM 模型配置：实现留在本文件，路由声明在 config_router（T1.4 2026-11-13） ----------
# 注入的是本文件的同名函数，不做任何包装 —— 异常、返回值、DB 行为与原 @app.* 注册完全一致。
config_router.inject_core(impl={
    "vlm_models_list": vlm_models_list,
    "vlm_models_save": vlm_models_save,
    "vlm_models_select": vlm_models_select,
    "vlm_models_delete": vlm_models_delete,
    "vlm_models_ping": vlm_models_ping,
    "_vlm_ping_impl": _vlm_ping_impl,
})

# =====================================================================
# ERP 委托实现（★ 2026-11-08 P0 修复：「七区重构」误删，必须保留）
#   事故：重构脚本把「已搬入 erp_router」的 @app.* 端点连同**函数体一起删除**，
#   但 erp_router 是**委托模式**——它只做参数解析/错误翻译，真实逻辑靠
#   inject_core(...) 注入本文件里的同名函数。删除后：
#     ① import backend.web_api 在 inject_core 处 NameError → 服务重启即起不来；
#     ② 即便注释掉注入，/api/erp/status、review-tree、autocode、push_bom
#        等 12 个接口也会因「ERP 路由未注入实现」全部 500。
#   这些函数体含关键业务逻辑（推 BOM 前重建树、校验冷却闸门、
#   分类编号回写、取号行定位），**不能**用简单的 lambda 转发到 biz 模块替代。
#   ★ 这里只保留**普通函数**（不加 @app.* 装饰器），路径由 erp_router 统一注册，
#     避免同路径双注册与「先注册者赢」的遮蔽问题。
#   ★ 必须放在所有被引用 helper（_erp_review_payload / _erp_autocode_core /
#     _build_tree_for / _normalize_record / cache_delete / bt / m）之后。
# =====================================================================
from business_logic import biz_erp_push as _erp_push


def _erp_push_call(fn, *args, **kwargs):
    """推送专用错误翻译：ValueError → 400，其余 → 500（与 _erp_call 口径一致）。"""
    try:
        return fn(*args, **kwargs)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except HTTPException:
        raise
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"ERP 推送失败：{type(e).__name__}: {e}")


def erp_status():
    """ERP 源、六类主数据行数、物料编码覆盖度、绑定数、最近同步批次。"""
    return _erp_call(_erp.status)


def erp_test():
    """连接测试：验证 ERP 只读连接与六类数据源查询是否可用（不写库）。"""
    return _erp_call(_erp.test_source)


def erp_test_http(full: bool = False):
    """sfapi 接口分层探针：地址来源 → TCP → HTTP（只读，不发业务写请求）。

    ★ 2026-11-16 新增（用户「改了 IP 但同步仍报错」）：
      同步弹窗只报「ERP 在 TCP 握手后立即断开 HTTP 请求」，这句话分不清两种完全不同的故障：
        ① 前端改的 IP 没传到同步（配置/继承问题 —— 本系统可修）；
        ② IP 正确，但 ERP 服务端或中间网络设备在 HTTP 层拒绝（ERP 管理员的事）。
      本探针把三段分开报，并列出**每个同步段实际会用的地址**，让「没跟着顶行变」的段一眼可见。
    """
    import base64
    import socket
    import time
    import urllib.error
    import urllib.parse
    import urllib.request

    from common import app_config as _acfg
    from common import master_crud as _mc

    def _nz(v):
        return str(v or "").strip().rstrip("/")

    try:
        raw = _acfg.load_app_config()
    # silent-by-design: 探针把失败写进 out 返回给前端做诊断，不作为异常抛出
    except Exception as e:                                        # noqa: BLE001
        return {"ok": False, "error": "读取配置失败：%s" % e}
    top = dict(raw.get("erp_api") or {})
    top_url = _nz(top.get("base_url"))

    # 每个同步入口 → (自己所在的段, api_cfg 的 kind, 中文名)
    SECS = [("erp_api", None, "顶行连接设置（所有段默认继承）"),
            ("unit", "unit", "单位别名表 / ERP 单位字典"),
            ("goods_sort", "goods_sort", "产品类别库"),
            ("goods_info", "goods_info", "产品资料（货品增量）"),
            ("material", "material", "物料库 BOM005"),
            ("process", "process", "工序库"),
            ("routing", "routing", "ERP 制程 / 工艺路线"),
            ("goods", "goods", "货品新增（写接口）")]
    secs = []
    for section, kind, label in SECS:
        own = dict(raw.get(section) or {})
        try:
            cfg = _mc.api_cfg(kind) if kind else top
        # silent-by-design: 探针把失败写进 out 返回给前端做诊断，不作为异常抛出
        except Exception:                                         # noqa: BLE001
            cfg = {}
        bu = _nz(cfg.get("base_url"))
        src = "本段自填" if _nz(own.get("base_url")) else ("顶行 erp_api" if top_url else "未配置")
        secs.append({"section": section, "label": label, "base_url": bu,
                     "path": str(cfg.get("path") or ""), "source": src,
                     "agrees_with_top": (bu == top_url)})

    out = {"ok": False, "base_url": top_url,
           "url": "", "sections": secs, "sections_ok": all(s["agrees_with_top"] for s in secs),
           "tcp": {"ok": False}, "http": {"ok": False},
           "verdict": "", "hints": []}

    # 用「单位」段做真实探测（它是同步第一步，且与其它段同源）
    try:
        probe = _mc.api_cfg("unit") or top
    # silent-by-design: 探针把失败写进 out 返回给前端做诊断，不作为异常抛出
    except Exception:                                             # noqa: BLE001
        probe = top
    pbu = _nz(probe.get("base_url"))
    url = pbu + str(probe.get("path") or "/sfapi/BaseFormInter/GetData")
    out["url"] = url
    if not pbu.startswith("http"):
        out["verdict"] = "地址未配置：同步会直接失败并报「未配置 base_url」"
        out["hints"] = [
            "在「ERP 连接」的 IP / 地址里填 http://主机:端口（例 http://<ERP_SERVER>:1203），点保存",
            "列表「连接来源」列若显示「独立地址」，说明那一行没用顶行设置 —— 点 ✕ 清掉它才会继承"]
        return out

    parts = urllib.parse.urlsplit(url)
    host = parts.hostname
    port = parts.port or (443 if parts.scheme == "https" else 80)
    t0 = time.time()
    try:
        with socket.create_connection((host, port), timeout=3):
            out["tcp"] = {"ok": True, "host": host, "port": port,
                          "ms": round((time.time() - t0) * 1000, 1)}
    # silent-by-design: 探针把失败写进 out 返回给前端做诊断，不作为异常抛出
    except OSError as e:                                          # noqa: BLE001
        out["tcp"] = {"ok": False, "host": host, "port": port,
                      "ms": round((time.time() - t0) * 1000, 1),
                      "error": "%s: %s" % (type(e).__name__, e)}
        out["verdict"] = "TCP 不可达：地址/端口不对、网段隔离或 ERP 未启动"
        out["hints"] = [
            "本机自测：Test-NetConnection %s -Port %s" % (host, port),
            "当前生效地址 = %s（来自：%s）" % (pbu, "子段自填" if not top_url else "顶行 erp_api"),
            "确认 ERP 地址是不是改了网段 / 端口（数夫默认 1203）"]
        return out

    # TCP 已通 → 再打一次真实 HTTP，区分「服务端拒绝」与「地址写错」
    u = str(probe.get("username") or "")
    p = str(probe.get("password") or "")
    # ★ 2026-11-16 修复（用户「请求都是正常，页面显示连接不通」）：
    #   旧探针发空对象 `{}`（2 字节）—— 数夫 sfapi 收到空业务参数会**挂起不返回** →
    #   urllib 8s timeout → 页面误报「连接不通」，而 Postman 发完整 JSON 却 200 OK（356ms）。
    #   根因不是网络，是空 body 让服务端无从应答。改为发一个**最小只读业务请求**
    #   （Formcommon / 取一条只读接口，字段与 Postman 成功请求一致）。
    #   判定口径：只要收到 HTTP 应答（200 + JSON，哪怕业务层 Status=404/参数错误），
    #   就说明「地址 + TCP + HTTP 这一层通了」；业务层 Status 单独放在 http.business_status 告知。
    probe_payload = {
        "FormCode": str(probe.get("form_code") or "Formcommon"),
        "InterInfoList": [{
            "InterCode": str(probe.get("inter_code") or "BOM_PricMst"),
            "ReturnFields": str(probe.get("return_fields") or "fPriccode"),
            "fOthWhere": str(probe.get("oth_where") or "1=1"),
            "fOrder": "", "IfOpenCustomFld": False,
        }],
        "UserCode": "Administrator", "UserName": "System Manager",
    }
    body_bytes = json.dumps(probe_payload, ensure_ascii=False).encode("utf-8")
    # ★ 把「这次到底发出去了什么」原样记下来（自证真的发了 POST）。
    req_line = "POST %s HTTP/1.1" % (urllib.parse.urlsplit(url).path or "/")
    out["request"] = {
        "line": req_line,
        "method": "POST",
        "path": urllib.parse.urlsplit(url).path or "/",
        "host_header": "%s:%s" % (host, port),
        "headers": {"Content-Type": "application/json", "Accept": "application/json",
                    "Content-Length": str(len(body_bytes)),
                    "Authorization": ("Basic ***" if u else "（未发）")},
        "body": json.dumps(probe_payload, ensure_ascii=False), "body_bytes": len(body_bytes),
        "note": "探针发最小只读业务 JSON（与 Postman 成功请求同结构）——空对象 {} 会让数夫服务端挂起超时",
    }
    req = urllib.request.Request(url, data=body_bytes, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Accept": "application/json"})
    if u:
        req.add_header("Authorization", "Basic "
                       + base64.b64encode(("%s:%s" % (u, p)).encode("utf-8")).decode("ascii"))
    t1 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            body = resp.read(500).decode("utf-8", "replace")
            # 业务层 Status/Succeed 与「HTTP 通不通」分开呈现：
            # 数夫对未配置的接口会回 HTTP200 + {Status:404,ErrorMessage:...}，
            # 这仍证明地址/TCP/HTTP 全通，只是探针用的接口号没配权限（不影响连接结论）。
            biz_status = None
            biz_msg = None
            try:
                _j = json.loads(body)
                if isinstance(_j, dict):
                    biz_status = _j.get("Status")
                    biz_msg = _j.get("ErrorMessage")
            except Exception:                                     # noqa: BLE001
                pass
            out["http"] = {"ok": True, "status": resp.status,
                           "ms": round((time.time() - t1) * 1000, 1), "body_head": body,
                           "business_status": biz_status, "business_error": biz_msg}
            out["ok"] = True
            out["verdict"] = "HTTP %s 可通 —— 地址与网络都没问题" % resp.status
            if biz_status not in (None, 200, 0, "0"):
                out["hints"] = [
                    "HTTP 已通（%sms 收到应答），连接没问题" % out["http"]["ms"],
                    "业务层 Status=%s：%s" % (biz_status, str(biz_msg or "")[:120]),
                    "这只是探针用的只读接口未配置/无权限，不影响连接判定；真正同步请用各段自己的接口号",
                ]
    # silent-by-design: 探针把失败写进 out 返回给前端做诊断，不作为异常抛出
    except urllib.error.HTTPError as e:                           # 有状态码 = 服务端在应答
        out["http"] = {"ok": False, "status": e.code, "reason": str(e.reason),
                       "ms": round((time.time() - t1) * 1000, 1)}
        if e.code in (401, 403):
            out["verdict"] = "HTTP %s 认证失败：地址通，账号/密码不对" % e.code
            out["hints"] = ["核对「ERP 连接」的用户名/密码（数夫常见 sf）",
                            "点密码框输入新密码再保存（留空 = 不改）"]
        else:
            out["verdict"] = "HTTP %s：地址通，接口/表单号被服务端拒绝" % e.code
            out["hints"] = ["核对「请求路径 / 表单号 / 接口号」",
                            "ERP 侧要放开 BaseFormInter/GetData 的该表单权限"]
    # silent-by-design: 探针把失败写进 out 返回给前端做诊断，不作为异常抛出
    except Exception as e:                                        # noqa: BLE001
        reason = getattr(e, "reason", None) or e
        reset = isinstance(reason, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError))
        out["http"] = {"ok": False, "ms": round((time.time() - t1) * 1000, 1),
                       "error": "%s: %s" % (type(reason).__name__, reason),
                       "reset_after_tcp": bool(reset or "10054" in str(reason))}
        if out["http"]["reset_after_tcp"]:
            # ★ 2026-11-16 二次判定：握手成功、但**一个字节都不发**时对端是否也主动关闭。
            #   是 → 该端口只是 TCP 在 listen，从不承载 HTTP（数夫 C/S 私有协议端口的典型表现），
            #   那就不是「ERP 在 HTTP 层拒绝」，而是「这个地址/端口根本不是 Web 接口」。
            #   这一步把「写错端口」和「服务端拦截 HTTP」彻底分开。
            silent = {"connected": False}
            s2 = None
            try:
                s2 = socket.socket()
                s2.settimeout(2.0)
                s2.connect((host, port))
                s2.settimeout(1.2)
                silent["connected"] = True
                try:
                    chunk = s2.recv(64)
                    silent["closed_without_data"] = (chunk == b"")
                    silent["first_bytes"] = chunk[:16].hex() if chunk else ""
                # silent-by-design: 探针把失败写进 out 返回给前端做诊断，不作为异常抛出
                except socket.timeout:
                    silent["closed_without_data"] = False
                    silent["note"] = "1.2 秒内对端既不发也不关（可能是长连接协议）"
                # silent-by-design: 探针把失败写进 out 返回给前端做诊断，不作为异常抛出
                except OSError as e2:
                    silent["closed_without_data"] = True
                    silent["note"] = "%s: %s" % (type(e2).__name__, e2)
            # silent-by-design: 探针把失败写进 out 返回给前端做诊断，不作为异常抛出
            except OSError as e2:
                silent["error"] = "%s: %s" % (type(e2).__name__, e2)
            finally:
                try:
                    if s2:
                        s2.close()
                # silent-by-design: 探针把失败写进 out 返回给前端做诊断，不作为异常抛出
                except Exception:                                 # noqa: BLE001
                    pass
            out["tcp"]["silent_test"] = silent

            if silent.get("closed_without_data"):
                # 措辞要点：**先说确实发了 HTTP POST 且被 RST**，静默测试只作辅证。
                # 单凭「不发数据也被关」不能证明不是 HTTP 端口，必须两条件同时成立才下结论。
                out["verdict"] = (
                    "已发出 %s（body 2 字节）→ 连接被重置；且该端口在不发任何数据时也会主动关闭。"
                    "两条同时成立，判定 %s:%s 不是 HTTP / sfapi 服务端口"
                    % (req_line, host, port))
                out["hints"] = [
                    "依据是两条实测：① 合法 HTTP POST 被 RST ② 空连接 1.2 秒内也被对端主动关闭",
                    "当前生效地址是 %s —— 如果 ERP 用的是域名（如 crm.xxx.com:1203），"
                    "把这里换成域名再测，很多环境只对外网/域名开 1203" % pbu,
                    "向 ERP 管理员/实施要 sfapi 的完整地址：协议 + 主机 + 端口 + 虚拟目录",
                    "改地址 → 保存 → 再点「🔌 测试连接」，只有 HTTP 200 才说明这一层通了",
                    "常见错误：把 ERP 客户端连接端口（C/S 私有协议）当成 Web/sfapi 端口填进来"]
            elif silent.get("connected") and not silent.get("closed_without_data"):
                out["verdict"] = ("TCP 通、HTTP 被对端断开，且该端口在静默时保持连接 —— "
                                  "更像是服务端/中间设备在 HTTP 层拒绝（ERP 管理员核查）")
                out["hints"] = [
                    "发给 ERP 管理员：端口能握手但 HTTP 被 RST",
                    "ERP 前面的代理 / 防火墙 / IPS 是否拦了本地出口",
                    "ERP 端「连接数或授权」是否已满",
                    "若 ERP 换了机器/网段，把新地址填进「ERP 连接」后点保存（当前生效：%s）" % pbu]
            else:
                out["verdict"] = "HTTP 请求失败且静默测试异常，见 tcp.silent_test"
        else:
            out["verdict"] = "HTTP 请求失败：%s" % type(reason).__name__
            out["hints"] = ["当前生效地址 %s；确认该地址就是 ERP 的实际接口地址" % pbu]
    return out


def erp_review(key: str = "", limit: int = 5000):
    """BOM 复核：不传 key 返回全部图纸汇总 + 缺口清单；传 key 只复核该图纸。"""
    if key:
        return _erp_call(_erp.review_one, key)
    return _erp_call(_erp.review_all, limit=max(1, min(int(limit or 5000), 20000)))


def _flow_mark_written(key, result, dry):
    """★ 2026-11-25：ERP 真实写入成功 → 第④步「生成BOM」完成（预览/失败不算）。

    步骤进度落库后，第⑤步「撤回」的进入资格才成立 —— 顺序锁不在前端判。
    """
    if dry or not isinstance(result, dict) or not result.get("ok"):
        return
    try:
        wf.mark(key, 4)
    except Exception as _wf_e:                                # noqa: BLE001
        print(f"[提示] 第④步进度写入跳过：{type(_wf_e).__name__}: {_wf_e}")


def erp_push_bom(key: str, body: dict = None):
    """推送「标准 BOM」到数夫 ERP (SFStdBOM action)。

    body: {"dry_run": true/false} 默认 true 只预览 payload。
    本接口只使用行上已有的 ERP 编码，不自动取号；缺号请在复核页手工取号或绑定。
    """
    body = body or {}
    dry = bool(body.get("dry_run", True))

    # 推 BOM 前重新建树 + 落库（与 ERP 复核同口径），否则读的是 bom_tree 旧快照，
    # 派生材料行的 erp_material_code 是空的。
    # ★ 2026-11-14 P1-1：以前建树失败只记日志然后照推 —— 等于把 bom_tree
    #   的旧快照写进数夫（ERP 侧不可回滚），用户看到「推送成功」但结构/编码和
    #   当前解析结果不一致。现在：真写（dry_run=false）失败关闭；只有预览
    #   （dry_run=true）允许降级，并在返回里显式标 stale_tree 让前端提示。
    stale_tree = ""
    try:
        cache_delete(key)
        rec = m.db_load_parse(key) or {}
        parts, asms, _ = _normalize_record(key, rec)
        # ★ 2026-11-25：推送前同样纠正存量材料行名称（与界面/导出同一口径，
        #   name 取物料库中文名、material 留库键），避免 ERP 收到「名称=品号」的 BOM。
        try:
            m.fix_material_row_name(parts)
        except Exception:                                          # noqa: BLE001
            pass
        _tree = m.build_tree(parts, asms, project_name=key,
                             product_name=_rec_product_name(rec))
        _flat = bt.build_rows(_tree)
        bt.save_tree(key, _flat, actor="推BOM前")
    except Exception as _e:                                            # noqa: BLE001
        _api_log.warning("推BOM前建树落库失败：%s: %s",
                         type(_e).__name__, _e, exc_info=True)
        stale_tree = "%s: %s" % (type(_e).__name__, _e)
        if not dry:
            raise HTTPException(
                409, "推 BOM 前重建 BOM 树失败，已中止推送（不推旧快照）：%s。"
                     "请先重开该文件 / 重跑解析，确认复核页树正常后再推。"
                     % stale_tree)

    result = _erp_push_call(_erp_push.push_std_bom, key, dry_run=dry)
    if stale_tree and isinstance(result, dict):
        result["stale_tree"] = True
        result.setdefault("warnings", []).append(
            "⚠ 本次预览用的仍是上一次的 BOM 树（重建失败：%s）；真实推送会先重建，"
            "重建失败会直接中止" % stale_tree)

    # 结构校验：材料档(fGoodsType=2)作父阶的问题加到 warnings 里
    try:
        from business_logic import biz_erp_match as _em
        product, _parts = _build_tree_for(key)
        struct = _em._check_parent_goods_type(product)
        if struct.get("count"):
            for row in struct["rows"]:
                result.setdefault("warnings", []).append(
                    "「%s」(%s) 在 ERP 是材料档(fGoodsType=2)不能作父阶，"
                    "有 %d 个子件将被上提——请在 ERP 复核页对该行重新取号为部件档(fGoodsType=3)"
                    % (row["name"], row["code"], row["child_count"]))
            result.setdefault("struct_issues", []).extend(struct["rows"])
    except Exception as _e:                                            # noqa: BLE001
        # ★ 2026-11-08：原为 `except Exception: pass`，结构校验失败被静默吞掉，
        #   用户看到「推送成功」却没有任何父阶告警。至少留一条可排查日志。
        # ★ 2026-11-14 P3-4：同函数上面走 _api_log、这里走 print，口径不一致；
        #   本文件已有 _TolerantStream 说明 print 不是可靠出口 → 统一走日志。
        _api_log.warning("推BOM后结构校验失败：%s: %s",
                         type(_e).__name__, _e, exc_info=True)

    _flow_mark_written(key, result, dry)
    return result


def erp_push_bor(key: str, body: dict = None):
    """推送「标准 BOR」（工艺路线）到数夫 ERP (SFStdBOR action)。"""
    body = body or {}
    dry = bool(body.get("dry_run", True))
    result = _erp_push_call(_erp_push.push_std_bor, key, dry_run=dry)
    _flow_mark_written(key, result, dry)
    return result


def erp_bor_structure(key: str):
    """BOR 结构确认：父阶货品 → 制程/工序（读本地 bor_structure 台账，不发 ERP）。

    ★ 2026-12-03（用户口径「BOR 是另外的数据源，后端得加表结构，然后与 BOM 结构数据有交互」）：
      BOR 落独立台账表（business_logic/biz_bor_store.py），首次打开自动按
      BOM 父阶 × 工艺路线生成；之后页面上的调整都保存在表里。
    """
    return _erp_push.bor_structure(key)


def erp_bor_save(key: str, body: dict = None):
    """保存 BOR 台账人工调整（制程顺序/加工次数/加工单价/启停/新增行）。"""
    return _erp_push.bor_save(key, body or {})


def erp_bor_feed(key: str, body: dict = None):
    """BOM 页＋投料制程：台账写投料行 + 同名加工制程行。"""
    return _erp_push.bor_feed(key, body or {})


def erp_order_bom_audit(key: str, body: dict = None):
    """订单 BOM 柜类接口（OrdBOM_CabinetsInter）字段体检。

    body: {"order_no": "..."} 可选；不传则读树/解析记录里的 order_no。
    只构造报文 + 逐字段体检，不发送 ERP。
    """
    body = body or {}
    try:
        from business_logic import biz_erp_order_bom as _ob
        return _ob.audit_order_bom(key, order_no=body.get("order_no"))
    except Exception as e:                                            # noqa: BLE001
        return {"ok": False, "msg": "订单 BOM 字段体检失败：%s: %s" % (type(e).__name__, e)}


def erp_order_bom_preview(key: str, body: dict = None):
    """订单 BOM 柜类接口 dry-run：返回字段体检 + 报文预览，不发 ERP。"""
    body = body or {}
    try:
        from business_logic import biz_erp_order_bom as _ob
        return _ob.order_bom_preview(key, order_no=body.get("order_no"))
    except Exception as e:                                            # noqa: BLE001
        return {"ok": False, "msg": "订单 BOM 报文预览失败：%s: %s" % (type(e).__name__, e)}


def erp_order_bom_push(key: str, body: dict = None):
    """推送订单 BOM 柜类接口。body: {"order_no": "..."}

    ★ 2026-11-26（用户口径「允许重推，dry-run 不知道干嘛也不需要」）：
      本接口只有真推，不再接受 dry_run 参数；要预览报文走 erp_order_bom_preview，
      要字段明细走 erp_order_bom_audit。二者都是用户主动点的只读入口。
      真推前若仍有必填缺口（fordno、产品尺寸、板件净尺寸/数量、封边边号等），
      biz_erp_order_bom.order_bom_push 会拦截，不把半截报文发给 ERP。
    """
    body = body or {}
    # ★ 2026-12-02（订单 BOM 报错 FgItem.fW/fD/fH 为空）：推送前先落盘产品成品外廓。
    #   尺寸属于图纸级事实，落 drawing_master，随图纸走；不传则沿用已保存值。
    _dims = body.get("dims") or {}
    if isinstance(_dims, dict) and any(_dims.get(x) not in (None, "") for x in ("fw", "fd", "fh")):
        try:
            from backend.dal.biz_parse_persist import db_save_product_dims as _save_dims
            _save_dims(key, _dims.get("fw"), _dims.get("fd"), _dims.get("fh"))
        except Exception as _de:                                       # noqa: BLE001
            print("[订单BOM] 产品尺寸落库失败：%s: %s" % (type(_de).__name__, _de))
    try:
        from business_logic import biz_erp_order_bom as _ob
        result = _ob.order_bom_push(key, order_no=body.get("order_no"))
    except Exception as e:                                            # noqa: BLE001
        return {"ok": False, "msg": "推送订单 BOM 失败：%s: %s" % (type(e).__name__, e)}
    _flow_mark_written(key, result, False)
    return result


def erp_push_auto(key: str, body: dict = None):
    """一键推送：按产品资料的「类货品」标记（fIfCategory）自动选通道。

    ★ 2026-11-27 用户口径：
      · 产品 ERP 编号是类货品（fIfCategory=1）→ 订单 BOM（OrdBOM_CabinetsInter）
      · 不是类货品（0/空）→ 标准 BOM（SFStdBOM）+ 标准 BOR（SFStdBOR）
    标记为空按非类处理，返回里带 if_category 明示，不静默当类货品。
    """
    body = body or {}
    try:
        from business_logic import biz_erp_push as _pp
        result = _pp.push_auto(key, order_no=body.get("order_no") or "")
    except Exception as e:                                            # noqa: BLE001
        return {"ok": False, "msg": "一键推送失败：%s: %s" % (type(e).__name__, e)}
    try:
        _flow_mark_written(key, result, False)
    except Exception:                                                 # noqa: BLE001
        pass
    return result


def erp_review_tree(key: str = ""):
    """树形 BOM ERP 复核：打开即实时查 ERP（fOthWhere），把对应状态贴回每行。"""
    if not key:
        return {"ok": False, "msg": "缺少 key（当前文件）"}
    return _erp_review_payload(key, check_erp=False)


def erp_review_verify(body: dict = None):
    """校验 ERP 复核：2026-11-21 用户口径「只检查有没有类别」。

    不再打 ERP fOthWhere，只读本地 goods_sort 判断每行分类编号是否存在；
    不消耗 ERP、不占接口冷却，结果回在 summary.cat_* / erp_pair_meta。
    """
    body = body or {}
    key = str(body.get("key") or "").strip()
    if not key:
        return {"ok": False, "msg": "缺少 key（当前文件）", "throttled": False}
    out = _erp_review_payload(key, check_erp=False, check_categories=True)
    out["throttled"] = False
    return out


def erp_review_sort_save(body: dict = None):
    """复核页「分类编号」单独写库（不取 ERP 号、不打 ERP 接口）。

    按 seq 找复核树行 → part_idx → 写回解析结果的 sort_code。派生/结构节点
    没有可写回的部件行，明确列进 skipped，不静默丢。
    """
    body = body or {}
    key = str(body.get("key") or "").strip()
    overrides = body.get("overrides") or {}
    if not key:
        return {"ok": False, "msg": "缺少 key（当前文件）", "written": 0}
    if not isinstance(overrides, dict) or not overrides:
        return {"ok": False, "msg": "没有要保存的分类编号", "written": 0}
    try:
        payload = _erp_review_payload(key, check_erp=False)
    except Exception as e:                                                  # noqa: BLE001
        return {"ok": False, "msg": "读取复核树失败：%s: %s" % (type(e).__name__, e),
                "written": 0}
    if not payload.get("ok"):
        return {"ok": False, "msg": payload.get("msg") or "读取复核树失败", "written": 0}

    by_seq = {}
    for r in payload.get("tree") or []:
        s = r.get("seq")
        if s is None:
            continue
        try:
            by_seq[int(s)] = r
        except (TypeError, ValueError):
            continue

    writes, skipped = [], []
    for k, v in overrides.items():
        code = str(v or "").strip()
        if not code:
            continue
        try:
            s = int(k)
        except (TypeError, ValueError):
            skipped.append("第 %s 行：行号无效" % k)
            continue
        r = by_seq.get(s)
        if not r:
            skipped.append("第 %d 行已不在当前树里（重新解析过？请刷新复核页）" % s)
            continue
        i = r.get("part_idx")
        if i is None:
            skipped.append("第 %d 行「%s」是派生/结构节点，没有可写回的部件行"
                           % (s, str(r.get("name") or "")[:24]))
            continue
        writes.append({"index": int(i), "sort_code": code,
                       "expect_name": str(r.get("name") or "")})
    if not writes:
        return {"ok": False, "written": 0, "skipped": skipped,
                "msg": "没有可写回的部件行" + ("：" + "；".join(skipped[:2]) if skipped else "")}
    try:
        from business_logic import biz_erp_sort_save as _ss
        res = _ss.persist_sort_codes(key, writes)
    except Exception as e:                                                  # noqa: BLE001
        return {"ok": False, "written": 0, "skipped": skipped,
                "msg": "写库失败：%s: %s" % (type(e).__name__, e)}
    skipped += [str(x) for x in (res.get("skipped") or [])]
    return {"ok": bool(res.get("ok")), "written": int(res.get("written") or 0),
            "skipped": skipped, "msg": str(res.get("msg") or "")}


def erp_autocode_sorts(q: str = "", limit: int = 300):
    """分类编号候选（取号弹窗人工选类别用）：读本地 goods_sort 表。"""
    try:
        from business_logic import biz_erp_autocode as _ac
    except Exception as e:                                            # noqa: BLE001
        return {"ok": False, "msg": "自动编号模块不可用：%s" % e, "rows": []}
    idx = _ac.sort_index()
    rows = idx.get("rows") or []
    kw = str(q or "").strip().lower()
    if kw:
        rows = [r for r in rows
                if kw in str(r.get("fsortcode") or "").lower()
                or kw in str(r.get("fsortname") or "").lower()]
    lim = max(1, min(int(limit or 300), 2000))
    return {"ok": bool(idx.get("ok")), "message": idx.get("message") or "",
            "total": len(idx.get("rows") or []), "rows": rows[:lim]}


def erp_autocode(body: dict = None):
    """给「匹配不上 ERP」的 BOM 行批量取新编号（数夫 GetAutoCodeValue）。

    行内容（分类编号 / 规格长宽高）一律后端重算，不信前端文本；前端只能
    通过 overrides 显式改分类编号。dry_run=true 只组装报文不发 HTTP。
    """
    body = body or {}
    key = str(body.get("key") or "").strip()
    if not key:
        return {"ok": False, "msg": "缺少 key（当前文件）"}
    # 行定位：seq（树行号，同一份解析结果里稳定）为主，fid 为辅。
    # 不能只认 fid：树没导出/确认过时 fid 每次重建都是新 uuid → 整批对不上。
    fids = [str(x).strip() for x in (body.get("fids") or []) if str(x or "").strip()]
    seqs = []
    for x in (body.get("seqs") or []):
        try:
            seqs.append(int(x))
        except (TypeError, ValueError):
            continue
    if not fids and not seqs:
        return {"ok": False, "msg": "没有要取号的行（seqs / fids 都为空）"}
    dry = bool(body.get("dry_run", False))
    force = bool(body.get("force", False))
    ov = body.get("overrides") or {}
    if dry:
        # 只组装报文、不打 ERP → 不占闸门名额（预览允许连点）。
        return _erp_autocode_core(key, fids=fids, seqs=seqs,
                                  overrides=ov, dry=True, force=force)
    from common import sync_guard as _sg
    ok, reason, wait = _sg.acquire(_ERP_AUTOCODE_GUARD, cooldown=5.0)
    if not ok:
        return {"ok": False, "throttled": True, "reason": reason,
                "retry_after": round(wait, 1), "results": [], "skipped": [],
                "msg": ("⏳ 取号正在进行中，请稍候" if reason == "running"
                        else "⏳ 操作太频繁，请 %.0f 秒后再试" % max(1, wait))}
    try:
        return _erp_autocode_core(key, fids=fids, seqs=seqs,
                                  overrides=ov, dry=False, force=force)
    finally:
        _sg.release(_ERP_AUTOCODE_GUARD)


def _refresh_bom_view_after_price(key):
    """单价回填后重算并持久化 BOM 视图。

    `/api/cad_parse_parts/tree` 只读解析落库时保存的 `cad_parse_result.bom_view_json`；
    旧实现改完 `material_master` 只删树缓存，不重算 bom_view，下一屏仍拿旧价
    → 用户已经补过单价，缺口却继续出现（本轮实报）。这里按当前部件行重算一次，
    让 `mat_detail.price/missing_price` 与新单价一致。
    """
    rec = m.db_load_parse(key) or {}
    parts = rec.get("parts") or []
    if not parts:
        return False
    parts, asms, _ = _normalize_record(key, rec)
    from backend.bom_tree import precompute_bom_view as _pcv
    from backend.dal.biz_parse_persist import db_save_bom_view as _sbv
    _bv = _pcv(parts, asms, product_name=_rec_product_name(rec) or key)
    if not (_bv.get("parts") or _bv.get("products")):
        return False
    _sbv(key, _bv)
    # ★ 2026-11-30（test002 实报「补完单价又冒出来」）：调用方不一定记得删树缓存，
    #   重算 bom_view 后必须由本函数自己失效一次，否则下一屏继续读旧 gap_flags。
    invalidate_cad_tree_cache(key)
    return True


def _material_keys_need_erp_code(key):
    """从**真实落库明细**取还缺 ERP 编码的派生材料键（不再从复核树推断）。

    ★ 2026-11-26（用户实报「保存填写好数据了，缺口还在，ERP 也没回填」）：
      复核树对派生材料行的 erp_material_code 是 `_erp.match_part()` **从物料库现算**的
      展示值：物料库有 002000001 就显示已对应、can_autocode=False。但 `cad_parse_parts`
      里该行编码仍是空 → BOM 表判缺口；而 `gap_process_all` 又拿复核树建 `_mat_keys`，
      看到 can_autocode=False 直接跳过，形成「复核页有号、BOM 页没号、缺口永远补不上」。
      这里改为直接查 cad_parse_parts，只认落库值为空/0 的派生材料行。
    """
    from common import master_crud as _mc
    from sqlalchemy import text as _txt
    _sql_selfmat = """
        SELECT DISTINCT LTRIM(RTRIM(p.material)) AS material
        FROM cad_parse_parts p
        WHERE p.pdf_name=:k
          AND ISNULL(p.material,'') <> ''
          AND p.make_type LIKE N'%外购%'
          AND (p.erp_material_code IS NULL
               OR LTRIM(RTRIM(p.erp_material_code))=''
               OR p.erp_material_code IN ('0', '0.0')
               -- ★ 2026-11-28：界面上的占位号（DB01/zcb…）不是 ERP 真号，
               --   用户把它们删空后如果不落库，仍会卡在「已有号但不建档」；
               --   长度 <5 的短号一律按缺号处理，交给后面的取号/建档。
               OR LEN(LTRIM(RTRIM(p.erp_material_code))) < 5)
          AND (JSON_VALUE(p.extra_json, '$._selfmat')='true'
               OR JSON_VALUE(p.extra_json, '$.bom_level')='material'
               -- 外购五金/管材/包装等明细用料：extra_json.category=材料（与
               --   bom_master_data._is_derived_material_row 同一判据），旧只认
               --   _selfmat/bom_level 标记会把这批缺码外购料漏掉，材料接口收不到候选。
               OR JSON_VALUE(p.extra_json, '$.category')='材料')
          -- 用户手工删空的行：只有物料库本身也没有真号（或只有短占位号）时
          -- 才重新取号；物料库里已有老号时不再拿老号回填，尊重「删空」。
          AND (ISNULL(p.erp_match_status,'') <> 'manual_clear'
               OR NOT EXISTS (
                   SELECT 1 FROM material_master mm
                   WHERE mm.match_key=LTRIM(RTRIM(p.material))
                     AND ISNULL(mm.material_code,'') <> ''
                     AND LEN(LTRIM(RTRIM(mm.material_code))) >= 5))
    """
    # ★ 2026-11-28（用户口径「新增材料后没有回填 ERP 编号，一次性保存批量取号」）：
    #   缺口面板新加的材料挂在一行自制/部件上时，旧 SQL 只认 _selfmat 派生材料，
    #   永远进不了批量取号。这里补一条「图纸引用到的 material_master 且还没有编号」，
    #   与上面的派生材料键合并；取号完成后再按外购行回写 cad_parse_parts。
    _sql_master = """
        SELECT DISTINCT LTRIM(RTRIM(p.material)) AS material
        FROM cad_parse_parts p
        JOIN material_master m ON m.match_key = LTRIM(RTRIM(p.material))
        WHERE p.pdf_name=:k
          AND ISNULL(p.material,'') <> ''
          AND (ISNULL(m.material_code,'') = ''
               OR LEN(LTRIM(RTRIM(m.material_code))) < 5
               -- 上次取号/建档失败：即使码已写到本地，也要重新走新增 ERP。
               OR m.erp_match_status IN ('parsed_missing','erp_failed'))
          AND ISNULL(m.sort_code,'') <> ''
    """
    try:
        with _mc.engine().connect() as _c:
            keys = [str(r[0]).strip() for r in _c.execute(_txt(_sql_selfmat), {"k": key}).all()
                    if str(r[0] or "").strip()]
            keys += [str(r[0]).strip() for r in _c.execute(_txt(_sql_master), {"k": key}).all()
                     if str(r[0] or "").strip()]
            return list(dict.fromkeys(keys))
    except Exception as _e:                                       # noqa: BLE001
        print("[缺口] 读材料缺码行失败（%s: %s）" % (type(_e).__name__, _e))
        return []


def _material_keys_with_sort(mat_keys):
    """只保留 material_master 里已有分类编号的材料键。

    ★ 2026-12-01（BTT1174 一次保存仍有缺口）：`_material_keys_need_erp_code`
      从 cad_parse_parts.material 取键，会把「方管/小方管」这类**部件名**也
      当材料键返回；它们由 erp_autocode 的部件通道建档，再走 RmData 会因
      material_master.sort_code 为空而挡成 blocked。这里以 material_master
      真实分类为准过滤：没有分类的键不猜、不新建，交给部件通道/人工。
    """
    keys = [str(x).strip() for x in (mat_keys or []) if str(x).strip()]
    if not keys:
        return []
    try:
        from common import master_crud as _mc
        from sqlalchemy import text as _txt, bindparam as _bp
        with _mc.engine().connect() as _c:
            _rows = _c.execute(
                _txt("""
                    SELECT match_key FROM material_master
                     WHERE match_key IN :mks
                       AND ISNULL(sort_code,'') <> ''
                """).bindparams(_bp("mks", expanding=True)),
                {"mks": keys}).all()
        _ok = {str(r[0]).strip() for r in _rows if str(r[0] or "").strip()}
        return [x for x in keys if x in _ok]
    except Exception as _e:                                      # noqa: BLE001
        print("[缺口] 材料分类过滤失败（%s: %s）" % (type(_e).__name__, _e))
        return keys


def _sync_material_sort_codes(rows, mat_keys):
    """把复核行已算出的材料分类补到 material_master，供 RmData 取号使用。

    仅补空，不覆盖人工分类；材料分类与界面「ERP 类别」保持同一份值。
    """
    from common import master_crud as _mc
    from sqlalchemy import text as _txt
    by_key = {}
    for tr in (rows or []):
        if not isinstance(tr, dict):
            continue
        if str(tr.get("tab") or "").strip() != "material":
            # 用户已人工确认「待补充物料」是一个材料：允许它把复核行的 020 分类
            # 补进 material_master，否则 sort_code 永远为空，RmData 取号被挡。
            if not str(tr.get("name") or "").strip().startswith(
                    ("待补充物料", "待补材质")):
                continue
        mk = str(tr.get("material") or "").strip()
        if not mk:
            # 复核树的材料行 name 带「（外购）」后缀、material 为空；
            # material_master 的 match_key 是去掉后缀的名称（如「待补充物料」）。
            mk = (str(tr.get("name") or "").strip()
                  .replace("（外购）", "").replace("(外购)", "").strip())
        sc = str(tr.get("sort_code") or "").strip()
        if mk and sc:
            by_key.setdefault(mk, (sc, str(tr.get("sort_name") or "").strip()))
    keys = [str(x).strip() for x in (mat_keys or []) if str(x).strip()]
    if not keys or not by_key:
        return 0
    written = 0
    try:
        with _mc.engine().begin() as tx:
            for mk in keys:
                hit = by_key.get(mk)
                if not hit:
                    continue
                sc, sname = hit
                res = tx.execute(_txt("""
                    UPDATE material_master
                       SET sort_code=:sc,
                           category=CASE WHEN ISNULL(category,'')='' THEN :cat ELSE category END
                     WHERE match_key=:mk AND ISNULL(sort_code,'')=''
                """), {"sc": sc, "cat": sname, "mk": mk})
                written += int(getattr(res, "rowcount", 0) or 0)
    except Exception as _e:                                       # noqa: BLE001
        print("[缺口] 材料分类回填失败（%s: %s）" % (type(_e).__name__, _e))
    return written


def _backfill_material_codes_to_parts(key, mat_keys):
    """把刚批量取到/新增成功的物料编码回写到 BOM 外购材料行（只补空）。

    ★ 2026-11-28：erp_push_material_autocode 只写 material_master；旧 gap_process_all
    在取号前回写一次，取号后的新码没有第二次回写，页面仍会把该材料判成缺 ERP。
    """
    from common import master_crud as _mc
    from sqlalchemy import text as _txt
    keys = [str(x).strip() for x in (mat_keys or []) if str(x).strip()]
    if not keys:
        return 0
    written = 0
    try:
        with _mc.engine().begin() as tx:
            for mk in keys:
                row = tx.execute(_txt("""
                    SELECT TOP 1 material_code, erp_match_status
                    FROM material_master WHERE match_key=:mk
                """), {"mk": mk}).mappings().first()
                code = str((row or {}).get("material_code") or "").strip()
                if not code or not _is_erp_code(code):
                    continue
                # 用户手工删空的编号不能被「老号回填」：只有这次真取到的新号
                # （material_master 状态 autocode）才允许回写 manual_clear 行。
                allow_manual = str((row or {}).get("erp_match_status") or "").strip() \
                    in ("autocode", "erp_pushed")
                res = tx.execute(_txt("""
                    UPDATE cad_parse_parts
                       SET erp_material_code=:code,
                           erp_match_status=CASE
                               WHEN ISNULL(erp_match_status,'')='' THEN 'autocode'
                               WHEN erp_match_status='manual_clear' AND :allow_manual=1
                               THEN 'autocode'
                               ELSE erp_match_status END,
                           updated_at=GETDATE()
                     WHERE pdf_name=:k AND material=:mk
                       AND make_type LIKE N'%外购%'
                       AND (erp_material_code IS NULL
                            OR LTRIM(RTRIM(erp_material_code))=''
                            OR erp_material_code IN ('0','0.0'))
                       AND (ISNULL(erp_match_status,'') <> 'manual_clear'
                            OR :allow_manual=1)
                """), {"code": code, "k": key, "mk": mk,
                       "allow_manual": 1 if allow_manual else 0})
                written += int(getattr(res, "rowcount", 0) or 0)
    except Exception as _e:                                        # noqa: BLE001
        print("[缺口] 取号后回写材料编码失败（%s: %s）" % (type(_e).__name__, _e))
    if written:
        try:
            from backend.dal.biz_parse_persist import sync_parse_snapshot_from_parts as _snap
            _snap(key)
        except Exception as _se:                                  # noqa: BLE001
            print("[快照同步] 材料编码回写后同步跳过：%s: %s" % (type(_se).__name__, _se))
    return written


def _bind_manual_material_rows(key, prices=None):
    """给「物料键为空」的手工材料行补 material 键，并在 material_master 建档。

    ★ 2026-11-28（用户实报「手工新增材料，处理全部缺口、一次性保存全部，
      没回填 ERP 编号/单价」）：
      手工新增的料 `material=''`，既进不了 `_material_keys_need_erp_code`（要求
      material 非空），也进不了单价循环（match_key 为空直接失败）。这里按行名
      补一个 **可复用的 match_key**，并写入 material_master（material_code 先留空，
      让后续 `erp_push_material_autocode` 统一取号建档），然后把前端填的单价
      挂到这个键上，交给下面已有的单价循环回填。

    prices 里的空 match_key 项按 name / rows[].name 精确匹配到本次补键的行；
    匹配成功后就地写回 p["match_key"]，调用方继续走原有单价回填，不再另写一套。
    返回 {"ok","bound","created","linked_prices","keys","errors"}。
    """
    from common import master_crud as _mc
    from sqlalchemy import text as _txt
    from business_logic import biz_unit as _bu

    out = {"ok": True, "bound": 0, "created": 0, "linked_prices": 0,
           "rebound": 0, "keys": [], "created_rows": [], "errors": []}
    _prices = [p for p in (prices or []) if isinstance(p, dict)]
    _blank_prices = [p for p in _prices
                     if not str(p.get("match_key") or "").strip()]

    def _nm(v):
        return "".join(str(v or "").split()).lower()

    _price_by_name = {}
    for p in _blank_prices:
        _names = [p.get("name")]
        _names += [r.get("name") for r in (p.get("rows") or []) if isinstance(r, dict)]
        for _n in _names:
            _k = _nm(_n)
            if _k:
                _price_by_name.setdefault(_k, p)

    try:
        with _mc.engine().connect() as c:
            rows = c.execute(_txt("""
                SELECT seq, part_no, fid, name, spec, usage_unit, purchase_unit,
                       sort_code, erp_material_code, erp_match_status, make_type,
                       material,
                       JSON_VALUE(extra_json, '$._manual_added') AS manual_added,
                       JSON_VALUE(extra_json, '$._selfmat') AS selfmat,
                       JSON_VALUE(extra_json, '$.bom_level') AS bom_level
                FROM cad_parse_parts
                WHERE pdf_name=:k
                  AND ((material IS NULL OR LTRIM(RTRIM(material))='')
                       OR JSON_VALUE(extra_json, '$._manual_added')='true')
                  AND (make_type LIKE N'%外购%'
                       OR JSON_VALUE(extra_json, '$._selfmat')='true'
                       OR JSON_VALUE(extra_json, '$.bom_level')='material')
                ORDER BY seq
            """), {"k": key}).mappings().all()
    except Exception as e:                                        # noqa: BLE001
        out["ok"] = False
        out["errors"].append("读手工材料行失败：%s" % e)
        return out
    if not rows:
        return out

    try:
        from business_logic.biz_erp_autocode import sort_index as _sort_index
        _sort_names = _sort_index().get("code2name") or {}
    except Exception:                                             # noqa: BLE001
        _sort_names = {}

    def _unit(v):
        raw = str(v or "").strip()
        if not raw:
            return "piece"
        try:
            return (_bu.to_code(raw) or raw)[:8]
        except Exception:                                          # noqa: BLE001
            return raw[:8]

    def _price_of(p):
        try:
            v = float(p.get("price") if p.get("price") is not None else p.get("new"))
            return v if v > 0 else None
        except (TypeError, ValueError):
            return None

    _key_by_name = {}
    _created = []
    _patched = []
    try:
        with _mc.engine().begin() as tx:
            for r in rows:
                name = str(r.get("name") or "").strip()
                if not name:
                    out["errors"].append("第 %s 行名称为空，无法建物料键" % r.get("seq"))
                    continue
                old_mk = str(r.get("material") or "").strip()
                manual = str(r.get("manual_added") or "").strip().lower() == "true"
                mk = name[:500]
                if manual and old_mk:
                    # 手工新增材料若被历史选择带成了别人的物料键（例如新增材料30
                    # 指向板材 989000684），先按行名找回/新建自己的物料键；否则
                    # ERP 会拿板材老号回填，永远不会触发“新增材料”建档。
                    # ★ 2026-11-28（用户实报「换了材料保存没更新」）：用户在树表里
                    #   **主动选的物料**不能被这里抢回去 —— 物料库里有价或有正式编码
                    #   （如 989000684 板材 ¥20/张、DB01）就是真实计价键，原样保留；
                    #   只有占位档（价 0 且无码、名字也不一致）才按行名重建。
                    _old_hit = tx.execute(_txt("""
                        SELECT TOP 1 name
                        FROM material_master WHERE match_key=:mk
                    """), {"mk": old_mk}).mappings().first()
                    if _old_hit and _nm(_old_hit.get("name")) == _nm(name):
                        # 同行名才是用户主动选中的物料；名字不一致说明这个键是
                        # 历史带过来的别人家料（如板材 989000684），必须按行名重建。
                        mk = old_mk
                seq = r.get("seq")
                hit = tx.execute(_txt("""
                    SELECT TOP 1 match_key, name, material_code, price,
                           sort_code, category, usage_unit, purchase_unit, spec_note,
                           erp_match_status
                    FROM material_master WHERE match_key=:mk
                """), {"mk": mk}).mappings().first()
                if not hit:
                    # 同名已在物料主档（例如之前 material-create 已建过）→ 复用
                    # 它的 match_key，避免同一物料重复建档、重复取号。
                    hit = tx.execute(_txt("""
                        SELECT TOP 1 match_key, name, material_code, price,
                               sort_code, category, usage_unit, purchase_unit, spec_note,
                               erp_match_status
                        FROM material_master
                        WHERE name=:name
                        ORDER BY CASE WHEN ISNULL(material_code,'')<>'' THEN 0 ELSE 1 END,
                                 CASE WHEN price>0 THEN 0 ELSE 1 END, match_key
                    """), {"name": name[:64]}).mappings().first()
                if hit:
                    mk = str(hit.get("match_key") or mk).strip()
                force = 1 if manual else 0
                rebind = 1 if (manual and old_mk and old_mk != mk) else 0
                _row_code = str(r.get("erp_material_code") or "").strip()
                _code_foreign = 0
                if manual and _is_erp_code(_row_code):
                    # 若这个编号已经属于物料库里另一个物料，说明行上的“真号”
                    # 是历史选料带过来的旧料号，不能拿它去新增当前材料。
                    _other = tx.execute(_txt("""
                        SELECT TOP 1 match_key FROM material_master
                        WHERE material_code=:code AND match_key<>:mk AND name<>:name
                    """), {"code": _row_code, "mk": mk, "name": name[:64]}).first()
                    _code_foreign = 1 if _other else 0
                # 手工新增材料自己的物料档还是空码时，行上现存的任何“真号”
                # 都是历史带过来的旧料号，必须清掉；否则 3.4 取了新号也回写
                # 不进去（回写只补空号），页面永远停在旧料号上。
                _mm_pending = str((hit or {}).get("erp_match_status") or "").strip() \
                    in ("parsed_missing", "erp_failed", "autocode")
                clear_code = 1 if (manual and (
                    not _is_erp_code(_row_code)
                    or _code_foreign
                    or not hit
                    or not _is_erp_code(hit.get("material_code"))
                    or _mm_pending
                )) else 0
                if rebind:
                    out["rebound"] += 1
                    for p in _prices:
                        if str(p.get("match_key") or "").strip() != old_mk:
                            continue
                        _pnames = [p.get("name")]
                        _pnames += [x.get("name") for x in (p.get("rows") or [])
                                    if isinstance(x, dict)]
                        if any(_nm(x) == _nm(name) for x in _pnames if x):
                            p["match_key"] = mk
                u = _unit(r.get("usage_unit") or r.get("purchase_unit"))
                pu = _unit(r.get("purchase_unit") or u)
                sc = str(r.get("sort_code") or "").strip()[:32]
                spec = str(r.get("spec") or "").strip()[:64]
                pe = _price_by_name.get(_nm(name))
                pv = _price_of(pe) if pe else None
                if hit:
                    mk = str(hit.get("match_key") or mk).strip()
                    upd = {}
                    if not str(hit.get("sort_code") or "").strip() and sc:
                        upd["sort_code"] = sc
                    if not str(hit.get("usage_unit") or "").strip():
                        upd["usage_unit"] = u
                    if not str(hit.get("purchase_unit") or "").strip():
                        upd["purchase_unit"] = pu
                    if not str(hit.get("spec_note") or "").strip() and spec:
                        upd["spec_note"] = spec
                    if not str(hit.get("category") or "").strip():
                        upd["category"] = _sort_names.get(sc) or "材料" if sc else "材料"
                    if pv and float(hit.get("price") or 0) <= 0:
                        upd["price"] = pv
                    clear_mm = 1 if (clear_code and (
                        not _is_erp_code(hit.get("material_code"))
                        or _code_foreign
                        or _mm_pending)) else 0
                    if clear_mm:
                        upd["material_code"] = ""
                        upd["erp_match_status"] = "parsed_missing"
                    if upd:
                        tx.execute(_txt("""
                            UPDATE material_master SET
                                sort_code=COALESCE(NULLIF(:sc,''), sort_code),
                                usage_unit=COALESCE(NULLIF(usage_unit,''), :u),
                                purchase_unit=COALESCE(NULLIF(purchase_unit,''), :pu),
                                spec_note=COALESCE(NULLIF(spec_note,''), :spec),
                                category=COALESCE(NULLIF(category,''), :cat),
                                price=CASE WHEN :pv>0 AND price<=0 THEN :pv ELSE price END,
                                material_code=CASE WHEN :clear_mm=1 THEN '' ELSE material_code END,
                                erp_match_status=CASE WHEN :clear_mm=1 THEN 'parsed_missing'
                                                      ELSE erp_match_status END,
                                updated_at=GETDATE()
                            WHERE match_key=:mk
                        """), {"sc": upd.get("sort_code", ""),
                               "u": upd.get("usage_unit", ""),
                               "pu": upd.get("purchase_unit", ""),
                               "spec": upd.get("spec_note", ""),
                               "cat": upd.get("category", ""),
                               "pv": upd.get("price", 0),
                               "clear_mm": clear_mm,
                               "mk": mk})
                        _patched.append({"key": mk, "values": dict(upd)})
                else:
                    cat = _sort_names.get(sc) or "材料"
                    tx.execute(_txt("""
                        INSERT INTO material_master
                            (material_code, match_key, name, price, usage_unit,
                             purchase_unit, price_unit, category, spec_note,
                             sort_code, erp_match_status, erp_pushed,
                             created_at, updated_at)
                        VALUES ('', :mk, :name, :price, :u, :pu, :pu, :cat,
                                :spec, :sc, 'parsed_missing', 0,
                                GETDATE(), GETDATE())
                    """), {"mk": mk, "name": name[:64], "price": pv or 0,
                           "u": u, "pu": pu, "cat": cat, "spec": spec, "sc": sc})
                    _created.append({
                        "key": mk, "name": name[:64], "price": pv or 0,
                        "usage_unit": u, "purchase_unit": pu,
                        "category": cat, "spec_note": spec, "sort_code": sc,
                        "material_code": "",
                    })
                # 落回 BOM 行：空键补键；手工新增材料重绑到自己的键并清占位号。
                cond = "pdf_name=:k AND seq=:seq" if seq is not None else "pdf_name=:k AND fid=:fid"
                prm = {"k": key, "seq": seq, "fid": str(r.get("fid") or ""),
                       "mk": mk, "sc": sc, "force": force, "clear_code": clear_code}
                tx.execute(_txt("""
                    UPDATE cad_parse_parts SET
                        material=:mk,
                        sort_code=CASE WHEN ISNULL(LTRIM(RTRIM(sort_code)),'')='' THEN :sc ELSE sort_code END,
                        erp_material_code=CASE WHEN :clear_code=1 THEN '' ELSE erp_material_code END,
                        erp_match_status=CASE WHEN :clear_code=1 THEN 'parsed_missing'
                                              ELSE erp_match_status END,
                        updated_at=GETDATE()
                    WHERE """ + cond + """
                      AND (material IS NULL OR LTRIM(RTRIM(material))='' OR :force=1)
                """), prm)
                _key_by_name.setdefault(_nm(name), set()).add(mk)
                out["bound"] += 1
                out["keys"].append(mk)
    except Exception as e:                                        # noqa: BLE001
        out["ok"] = False
        out["errors"].append("补物料键/建档失败：%s" % e)
        return out

    out["created"] = len(_created)
    out["created_rows"] = _created
    # 把前端空键单价挂到刚补的键上；同名多键视为歧义，不猜。
    for p in _blank_prices:
        _cands = _key_by_name.get(_nm(p.get("name"))) or set()
        if not _cands:
            for _r in (p.get("rows") or []):
                if isinstance(_r, dict):
                    _cands = _cands | (_key_by_name.get(_nm(_r.get("name"))) or set())
        _cands = {x for x in _cands if x}
        if len(_cands) == 1:
            p["match_key"] = next(iter(_cands))
            out["linked_prices"] += 1
        elif len(_cands) > 1:
            out["errors"].append("%s：同名对应多个物料键，单价未自动写入"
                                 % (p.get("name") or "?"))
    # 兜底：行上其实已经有 material 键（只是前端缺口行没带出来）→ 按行名找回，
    # 不再把价判成「物料键为空」。
    _still = [p for p in _blank_prices if not str(p.get("match_key") or "").strip()]
    if _still:
        try:
            with _mc.engine().connect() as c:
                _byname = {}
                for _r in c.execute(_txt("""
                    SELECT name, material FROM cad_parse_parts
                    WHERE pdf_name=:k AND ISNULL(material,'') <> ''
                """), {"k": key}).mappings().all():
                    _byname.setdefault(_nm(_r["name"]), set()).add(
                        str(_r["material"]).strip())
            for p in _still:
                _c = _byname.get(_nm(p.get("name"))) or set()
                _c = {x for x in _c if x}
                if len(_c) == 1:
                    p["match_key"] = next(iter(_c))
                    out["linked_prices"] += 1
        except Exception as _be:                                  # noqa: BLE001
            out["errors"].append("按行名找回物料键失败：%s" % _be)
    for p in _blank_prices:
        if not str(p.get("match_key") or "").strip():
            out["errors"].append("%s：没有可挂的物料键，单价未写入"
                                 % (p.get("name") or "?"))

    # 写库成功后再维护内存物料库；新行/改过的行都不重载 12.3 万行。
    try:
        from backend.bom_master_data import add_material_row as _add, patch_material_rows as _patch
        for _r in _created:
            _add(_r)
        if _patched:
            _patch(_patched)
    except Exception:                                             # noqa: BLE001
        pass
    return out


def gap_process_all(key: str, body: dict = None):
    """「一次性处理全部缺口」的后端编排（2026-11-25 用户口径）。

    前端只上交「人填的东西」（订单号 / 单价 / 行内字段值），缺口怎么补由后端按**类型**分派：
      · 订单号        → 落 drawing_master（图纸级，第③步页头 / 缺口面板共用）
      · 物料单价      → 回填 material_master（同一物料的所有行一次到位，前端不再逐条打接口）
      · ERP 编号缺口  → ① 先查 ERP 已有货品并回写 erp_material_code（不占号、不建档）
                       ② 材料行（基材/封边/外购材料）仍缺 → 取号 + 新增 ERP 材料档（RmData_Inter）
                       ③ 自制部件仍缺 → 取部件编号（GetAutoCodeValue）

    每一步都独立 try：某一类失败只进 errors，不影响其他类型；行内字段仍走 record_save。
    body={order_no, prices:[{match_key,price,unit}], dry_run}
    """
    body = body or {}
    k = str(key or "").strip()
    if not k:
        return {"ok": False, "msg": "缺少 key（当前文件）"}
    from sqlalchemy import text as _txt
    dry = bool(body.get("dry_run", False))
    # ★ 2026-11-26：缺口面板里的单行「新增到 ERP」只处理当前 fid；
    #   不传时仍是整张图「处理全部缺口」。
    _only_fids = {str(x).strip() for x in (body.get("fids") or []) if str(x).strip()}
    # ★ 2026-11-26：缺口面板的行来自 /api/cad_parse_parts/tree，fid 形如
    #   「图纸名#21」（part_idx），而复核载荷的 fid 是 ERPPart GUID，二者对不上。
    #   单行动作同时接受「part_idx 列表 + 树行 fid 里的 #序号」作为稳定键，
    #   避免复核缓存失效、树重建后前端按钮静默找不到行。
    _only_idxs = {str(x).strip() for x in (body.get("part_idxs") or []) if str(x).strip()}
    for _x in _only_fids:
        _suf = _x.rsplit("#", 1)[-1].strip() if "#" in _x else ""
        if _suf.isdigit():
            _only_idxs.add(_suf)
        elif _x.isdigit():
            _only_idxs.add(_x)

    def _only_match(_tr):
        if not _only_fids and not _only_idxs:
            return True
        if str(_tr.get("fid") or "").strip() in _only_fids:
            return True
        _pi = str(_tr.get("part_idx") if _tr.get("part_idx") is not None else "").strip()
        return bool(_pi and _pi in _only_idxs)

    # ★ 2026-12-02 用户口径「补缺口需要勾选是否类货品传到接口」：
    #   缺口面板只给产品/部件行勾（材料作子件不能是类货品），前端按行回传
    #   {"seq:<parts.seq>": "1"}（合成产品行没有 seq，用 {"name:<行名>": "1"}）。
    #   空值/非法值一律不注入 → 报文不发该字段，老行为不变。
    _ifc_map = {str(_k).strip(): str(_v).strip()
                for _k, _v in (body.get("if_category") or {}).items()
                if str(_v).strip() in ("0", "1")}
    _ifc_stat = {"requested": len(_ifc_map), "applied": 0}

    def _inject_ifcat(_rows):
        if not _ifc_map:
            return 0
        _hit = 0
        for _tr in (_rows or []):
            _seq = str(_tr.get("seq") if _tr.get("seq") is not None else "").strip()
            _nm = str(_tr.get("name") or "").strip()
            _v = _ifc_map.get("seq:" + _seq) if _seq else None
            if not _v and _nm:
                _v = _ifc_map.get("name:" + _nm)
            if _v:
                _tr["fIfCategory"] = _v
                _hit += 1
        _ifc_stat["applied"] += _hit
        return _hit
    out = {"ok": True, "key": k, "order": None, "prices": None,
           "erp_bind": None, "erp_material": None, "erp_autocode": None,
           "erp_archive": None, "errors": [], "msg": ""}

    # ★ 2026-11-25（用户实报「部件/产品补过缺口，处理全部缺口还重复要补」）：
    #   取号/复核页确认只写 erp_bom_link，parts 里的编码一直是空 —— 缺口统计读 parts，
    #   于是补过的行每次都被重新算成缺口。处理前先按绑定表把编码/分类落回 parts（只补空）。
    #   dry_run 是预览，不允许写库。
    if not dry:
        try:
            _rc = reconcile_parts_from_links(k)
            if _rc.get("written"):
                out["erp_reconcile"] = _rc
        except Exception as _rce:                                # noqa: BLE001
            out["errors"].append("绑定回写解析行失败：%s" % _rce)

    # ---- 0) 单位换算（缺口面板里「1 套 = ? 个」） ----
    # ★ 2026-11-30（test002 用户实报「处理全部缺口里要能填一套换多少个」）：
    #   单价已补但用量单位≠物料采购单位时，缺口不是单价，是 unit_conversion 缺行。
    #   前端只提交 material/from_unit/to_unit/factor，后端统一 upsert 到基础表，
    #   再 reset UnitDB + 重算 bom_view，避免用户补完还被重复催价。
    _convs = body.get("conversions") or []
    _conv_ok, _conv_fail = 0, []
    out["conversions"] = {"ok": 0, "failed": [], "total": len(_convs)}
    if _convs and not dry:
        from common import master_data_crud as _mdc
        from backend.bom_units import norm_unit as _nu
        for _cv in _convs:
            if not isinstance(_cv, dict):
                continue
            _mk = str(_cv.get("material") or "").strip()
            _fu = _nu(_cv.get("from_unit") or "")
            _tu = _nu(_cv.get("to_unit") or "")
            try:
                _factor = float(_cv.get("factor"))
            except (TypeError, ValueError):
                _factor = 0
            if not _mk or not _fu or not _tu or _fu == _tu:
                _conv_fail.append("%s：物料/单位不完整" % (_mk or "?"))
                continue
            if _factor <= 0:
                _conv_fail.append("%s：换算系数必须 >0" % _mk)
                continue
            try:
                _mdc.upsert_row("unit_conversion", {
                    "material_key": _mk,
                    "from_unit": _fu,
                    "to_unit": _tu,
                    "factor": _factor,
                    "dimension": "",
                    "round_up": 0,
                    "note": "缺口面板人工补换算（1 %s = %g %s）"
                            % (_tu, _factor, _fu),
                })
                _conv_ok += 1
            except Exception as _cve:                            # noqa: BLE001
                _conv_fail.append("%s：%s" % (_mk, _cve))
        out["conversions"] = {"ok": _conv_ok, "failed": _conv_fail,
                              "total": len(_convs)}
        if _conv_fail:
            out["errors"].append("单位换算 %d 条失败" % len(_conv_fail))
        if _conv_ok:
            try:
                m.reset_unit_db()
            except Exception as _rue:                            # noqa: BLE001
                out["errors"].append("单位库刷新失败：%s" % _rue)

    # ---- 1) 订单号 ----
    if "order_no" in body:
        _on = str(body.get("order_no") or "").strip()
        try:
            ok = bool(m.save_drawing_order_no(k, _on, src="界面手工录入"))
            if ok:
                invalidate_cad_tree_cache(k)
            out["order"] = {"ok": ok, "order_no": _on}
            if not ok:
                out["errors"].append("订单号落库失败")
        except Exception as e:                                   # noqa: BLE001
            out["order"] = {"ok": False, "order_no": _on}
            out["errors"].append("订单号：%s" % e)

    # ---- 1b) 产品成品外廓（缺口面板里填的宽/深/高）----
    # ★ 2026-12-02：订单 BOM 的 FgItem.fW/fD/fH 无任何数据源，缺口面板也没有入口，
    #   于是每次推送都被必填体检拦。尺寸按图纸级落到 drawing_master。
    _dims = body.get("dims") or {}
    if isinstance(_dims, dict) and any(_dims.get(x) not in (None, "") for x in ("fw", "fd", "fh")):
        out["dims"] = {"ok": False}
        try:
            from backend.dal.biz_parse_persist import db_save_product_dims as _save_dims
            _ok = bool(_save_dims(k, _dims.get("fw"), _dims.get("fd"), _dims.get("fh")))
            out["dims"] = {"ok": _ok, "fw": _dims.get("fw"), "fd": _dims.get("fd"),
                           "fh": _dims.get("fh")}
            if not _ok:
                out["errors"].append("产品尺寸落库失败")
        except Exception as e:                                   # noqa: BLE001
            out["errors"].append("产品尺寸：%s" % e)

    # ---- 2) 单价回填物料库（同一 match_key 的所有行一起有价）----
    _prices = [p for p in (body.get("prices") or []) if isinstance(p, dict)]
    # ★ 2026-11-28（用户实报「手工新增材料、一次性保存全部没有回填」）：
    #   空物料键的手工材料行先补键+建档，空键单价才有地方落；否则下面
    #   `if not mk` 会把价直接判失败，ERP 取号也永远扫不到这些行。
    if not dry and (_prices or not body.get("skip_erp")):
        try:
            _mm = _bind_manual_material_rows(k, _prices)
            if _mm.get("bound") or _mm.get("created") or _mm.get("linked_prices"):
                out["manual_materials"] = {
                    "ok": bool(_mm.get("ok")),
                    "bound": _mm.get("bound", 0),
                    "created": _mm.get("created", 0),
                    "linked_prices": _mm.get("linked_prices", 0),
                    "rebound": _mm.get("rebound", 0),
                    "errors": _mm.get("errors") or [],
                }
            if not _mm.get("ok"):
                out["errors"].extend(_mm.get("errors") or ["手工材料补键失败"])
        except Exception as _bme:                                 # noqa: BLE001
            out["manual_materials"] = {"ok": False, "bound": 0, "created": 0,
                                       "linked_prices": 0,
                                       "errors": ["%s: %s" % (type(_bme).__name__, _bme)]}
            out["errors"].append("手工材料补键/建档失败：%s" % _bme)
    _okn = 0
    if _prices:
        _okn, _fail, _ok_prices = 0, [], []
        from common import master_data_crud as _mdc
        for p in _prices:
            mk = str(p.get("match_key") or "").strip()
            try:
                pv = float(p.get("price") if p.get("price") is not None else p.get("new"))
            except (TypeError, ValueError):
                _fail.append("%s：单价不是数字" % (mk or "?"))
                continue
            if not mk or pv <= 0:
                _fail.append("%s：物料键或单价为空" % (mk or "?"))
                continue
            try:
                # ★ 2026-11-28（用户实报「选历史补缺口却报 material_code 不能为 NULL」）：
                #   价格回填只允许改**已存在**的物料主档。旧实现用 ti.upsert，主键查不到
                #   就 INSERT，但只带 match_key/price，material_code 等 NOT NULL 列全是
                #   NULL → SQL Server 515。历史选择只回写行的 ERP 编号，不会自动建
                #   material_master；价格键与主档不一致时应当明确失败，不能悄悄建空档。
                # ★ 2026-11-30（用户实报「填了单价，又要处理缺口」）：
                #   只 UPDATE price 不改 updated_at，物料库磁盘快照签名（行数+MAX(updated_at)）
                #   不会变；服务重启后照样命中旧快照（价 0）→ 填过的价又变缺。
                #   价格是主数据变更，必须同时 touch updated_at，让快照/签名失效重读。
                _n = _mdc.update_row("material_master", {"match_key": mk},
                                     {"price": pv, "updated_at": datetime.datetime.now()})
                if not _n:
                    _fail.append("%s：物料库无此物料，未回填单价（请先在物料库新增/选择该物料）" % mk)
                    continue
                _okn += 1
                _ok_prices.append({"key": mk, "values": {"price": pv}})
            except Exception as e:                               # noqa: BLE001
                _fail.append("%s：%s" % (mk, e))
        out["prices"] = {"ok": _okn, "failed": _fail, "total": len(_prices)}
        if _fail:
            out["errors"].append("单价回填 %d 条失败" % len(_fail))
        # ★ 2026-11-25 性能：只是改了价格，刷新范围收窄到**回填的那几行**（就地 patch
        #   + 世代递增让派生缓存失效）。旧实现 _refresh_engine_caches() 重载
        #   ref_data/单位库/物料库/损耗库；次轮改成 reset_material_db() 仍是 12.3 万行
        #   整表重载 4.8s —— 与「改一条单价」完全不对等，且把随后 requote 的建树
        #   拖成全冷（实测一次提交 save+gap+requote 里它占 6s）。
        try:
            from backend.bom_master_data import patch_material_rows as _pmr
            _pmr(_ok_prices)
        except Exception:                                        # noqa: BLE001
            try:
                m.reset_material_db()                            # 兜底：就地刷新失败才整库换代
            except Exception:                                    # noqa: BLE001
                pass
        invalidate_cad_tree_cache(k)
        # ★ 2026-11-25（用户实报「单价已经补过，为什么还继续补」）：
        #   只改 material_master + 删树缓存不够，页面读的是落库 bom_view 里的旧
        #   mat_detail；必须重算 bom_view，否则同一单价缺口会一直挂到重解析。
        if _okn or _conv_ok:
            try:
                _vr = bool(_refresh_bom_view_after_price(k))
                if isinstance(out.get("prices"), dict):
                    out["prices"]["view_refreshed"] = _vr
                if isinstance(out.get("conversions"), dict):
                    out["conversions"]["view_refreshed"] = _vr
            except Exception as _rv_e:                            # noqa: BLE001
                if isinstance(out.get("prices"), dict):
                    out["prices"]["view_refreshed"] = False
                    out["prices"]["view_error"] = "%s: %s" % (type(_rv_e).__name__, _rv_e)
                if isinstance(out.get("conversions"), dict):
                    out["conversions"]["view_refreshed"] = False
                    out["conversions"]["view_error"] = "%s: %s" % (type(_rv_e).__name__, _rv_e)
                _api_log.warning("补缺口后重算 BOM 视图失败：%r", _rv_e)

    # 只有单位换算、没有单价回填时，上面的 `if _prices` 分支不会执行；
    # 这里单独重算一次，否则 unit_conversion 写了但页面还读旧 bom_view。
    if _conv_ok and not _okn and not _prices:
        try:
            _vr2 = bool(_refresh_bom_view_after_price(k))
            if isinstance(out.get("conversions"), dict):
                out["conversions"]["view_refreshed"] = _vr2
        except Exception as _rv2_e:                              # noqa: BLE001
            if isinstance(out.get("conversions"), dict):
                out["conversions"]["view_refreshed"] = False
                out["conversions"]["view_error"] = "%s: %s" % (
                    type(_rv2_e).__name__, _rv2_e)
            _api_log.warning("单位换算后重算 BOM 视图失败：%r", _rv2_e)

    # ---- 3) ERP 编号缺口：先查已有，再按 材料 / 自制 分流 ----
    if not body.get("skip_erp"):
        # 3.0 缺口判定用 **ERP 复核载荷**（与复核页 / 取号弹窗同一份树）：
        #     tab=material 的材料行 → 走「取号 + 新增 ERP 材料」；
        #     tab=product/assembly 的产品/部件行 → 走「取部件/产品编号」。
        #     这样"缺哪些行"跟界面上看到的完全一致，且取号用的 fid/seq 就是那份树里的。
        _mat_keys, _auto_fids = [], []
        _archive_rows = []          # ★ 2026-11-28：这个必须在 if 外初始化，否则跳过复核树时会 UnboundLocal
        _archive_pending = 0
        try:
            # ★ 2026-11-25 性能门控：库里一个空编码行都没有 → 必然没有 ERP 编号缺口，
            #   直接跳过复核树（那张树要建 3s，是「保存后处理缺口」最大的一笔开销）。
            #   ★ 2026-11-26：还要看绑定表里有没有「已取号·待建档」的号；
            #   只按空值判断会把门板 BNLBJ022 这类非空无效号漏掉。
            _n_empty, _n_archive, _n_mat_empty = 0, 0, 0
            try:
                with m._erp_engine().connect() as _c:
                    _n_empty = int(_c.execute(_txt(
                        "SELECT COUNT(*) FROM cad_parse_parts WHERE pdf_name=:k "
                        "AND (erp_material_code IS NULL "
                        "OR LTRIM(RTRIM(erp_material_code))='' "
                        "OR erp_material_code IN ('0','0.0') "
                        "OR LEN(LTRIM(RTRIM(erp_material_code))) < 5)"), {"k": k}).scalar() or 0)
                    _n_archive = int(_c.execute(_txt(
                        "SELECT COUNT(*) FROM erp_bom_link WHERE pdf_name=:k "
                        "AND match_status IN ('autocode','not_found','manual_missing') "
                        "AND ISNULL(material_code,'')<>''"), {"k": k}).scalar() or 0)
                # ★ 2026-11-28：新增材料挂在自制/部件行时，部件自身可能已有号，
                #   只看 cad_parse_parts 空值会误判“无缺口”；材料主档空码也要计入。
                _n_mat_empty = 0 if _only_fids else len(_material_keys_need_erp_code(k))
            except Exception:                                    # noqa: BLE001
                _n_empty = -1                                     # 查不出来就按「有缺口」走全量
            if _only_fids:
                _skip_erp_now = False
            elif _n_empty == 0 and _n_archive == 0 and _n_mat_empty == 0:
                out["erp_skip"] = "本图部件/材料行都已有 ERP 编码，且没有待建档号，无需复核树"
                _skip_erp_now = True
            else:
                _skip_erp_now = False
        except Exception as e:                                   # noqa: BLE001
            out["errors"].append("读复核树失败：%s" % e)
            _skip_erp_now = False
        if not _skip_erp_now:
            # ★ 2026-11-26：材料缺口键只认 cad_parse_parts 的真实空值，
            #   不用复核树 can_autocode（它会把物料库现算出来的展示码当成已回填）。
            #   单行 fids 动作只处理部件/产品，不顺手扫全图材料。
            _mat_keys = [] if _only_fids else _material_keys_need_erp_code(k)
            _archive_rows = []
            try:
                from business_logic import biz_erp_push_rows as _pr0
                _pf = _erp_review_payload(k, check_erp=False) or {}
                if not _pf.get("ok"):
                    raise ValueError(_pf.get("msg") or "复核树不可用")
                _inject_ifcat(_pf.get("tree"))
                for _tr in (_pf.get("tree") or []):
                    _f = str(_tr.get("fid") or "").strip()
                    if not _only_match(_tr):
                        continue
                    # 已有号但未建档：逐行「新增」处理当前 fid；全图「一次性保存
                    # 全部」只自动建档**本系统取过的 autocode 号**，历史/人工号仍
                    # 留给「选历史」逐行确认，避免把测试号批量建成 ERP 脏档。
                    if (_tr.get("can_archive") and _tr.get("erp_material_code")
                            and str(_tr.get("tab") or "") in ("product", "assembly")):
                        _archive_pending += 1
                        if _only_fids or str(_tr.get("erp_status") or "") == "autocode":
                            _archive_rows.append(_tr)
                    if not _tr.get("can_autocode"):
                        continue
                    _tab = str(_tr.get("tab") or "")
                    # 材料身份（外购五金/管材/包装，fGoodsType=2）全局批量只走 3.4 材料
                    #   接口 RmData，这里只收产品(1)/部件(3) 进 GoodsInter，避免同一批料
                    #   在材料、部件两个通道被重复尝试建档。单行（_only_fids）是用户明确
                    #   点某一行，保留既有 push_rows 通道按身份处理，不在这里剔除。
                    if (_tab in ("product", "assembly")
                            and (not _only_fids or _pr0.goods_type_of(_tr) != "2")):
                        if _f and _f not in _auto_fids:
                            _auto_fids.append(_f)
            except Exception as e:                               # noqa: BLE001
                out["errors"].append("读复核树失败：%s" % e)

        if _mat_keys or _auto_fids or _archive_rows:
            # 3.1 本图缺编码行先查 ERP 已有货品 → 有就回写（不占号）
            #     ★ 单行 fids 动作不跑整图 auto_bind：那会把别的行也一起改掉。
            if not _only_fids:
                try:
                    r = erp_auto_bind_goods({"file": k, "dry_run": dry})
                    out["erp_bind"] = {"ok": bool(r.get("ok")), "stats": r.get("stats") or {},
                                       "msg": r.get("msg") or ""}
                except Exception as e:                           # noqa: BLE001
                    out["erp_bind"] = {"ok": False, "msg": "%s: %s" % (type(e).__name__, e)}
                    out["errors"].append("ERP 已有货品回写失败")

            # 3.2 回写后重新判定仍缺的行（材料仍按真实落库空值；只重算产品/部件 fid）
            if not dry:
                try:
                    from business_logic import biz_erp_push_rows as _pr0
                    _mat_keys = [] if _only_fids else _material_keys_need_erp_code(k)
                    _pf = _erp_review_payload(k, check_erp=False) or {}
                    _inject_ifcat(_pf.get("tree"))
                    _auto_fids, _archive_rows = [], []
                    _archive_pending = 0
                    for _tr in (_pf.get("tree") or []):
                        _f = str(_tr.get("fid") or "").strip()
                        if not _only_match(_tr):
                            continue
                        if (_tr.get("can_archive") and _tr.get("erp_material_code")
                                and str(_tr.get("tab") or "") in ("product", "assembly")):
                            _archive_pending += 1
                            if _only_fids or str(_tr.get("erp_status") or "") == "autocode":
                                _archive_rows.append(_tr)
                        if not _tr.get("can_autocode"):
                            continue
                        _tab = str(_tr.get("tab") or "")
                        # 材料身份(fGoodsType=2)全局批量归 3.4 材料通道；单行保留既有通道。
                        if (_tab in ("product", "assembly")
                                and (not _only_fids or _pr0.goods_type_of(_tr) != "2")):
                            if _f and _f not in _auto_fids:
                                _auto_fids.append(_f)
                except Exception as e:                           # noqa: BLE001
                    out["errors"].append("重新判定缺口失败：%s" % e)

            # 3.2.5 已有号但 ERP 未建档（autocode / not_found / manual_missing）：
            #       用现号走 GoodsInter，不再 GetAutoCodeValue 取新号；建成后回读并绑回。
            #       ★ 2026-11-26 用户实报「门板在 ERP 找不到，推订单 BOM 时 fgoodscode
            #       没传」：门板 BNLBJ022 就是卡在这一步 —— 旧流程只对空号取号，
            #       非空但未建档的号既不取号也不建档，订单 BOM 一直带着无效号下发。
            if _archive_rows:
                try:
                    from business_logic import biz_erp_push_rows as _pr
                    _ar = _pr.push_rows(
                        _archive_rows, dry_run=dry, key=k,
                        bind=True, verify=True, auto_code=False, only_needs_create=True)
                    out["erp_archive"] = {
                        "ok": bool(_ar.get("ok")),
                        "rows": len(_archive_rows),
                        "pushed": (_ar.get("stats") or {}).get("pushed", 0),
                        "failed": (_ar.get("stats") or {}).get("failed", 0),
                        "skipped": (_ar.get("stats") or {}).get("skipped", 0),
                        "msg": _ar.get("message") or "",
                    }
                    if not _ar.get("ok"):
                        _bad = [str((x or {}).get("reason") or (x or {}).get("message") or "")
                                for x in (_ar.get("items") or []) if not (x or {}).get("ok")]
                        out["errors"].append("ERP 现号建档未完全成功：%s"
                                             % ("；".join([x for x in _bad if x][:5])
                                                or _ar.get("message") or "未知原因"))
                    elif not dry:
                        # 这批 autocode 号已经建档成功，剩余提示只统计仍需
                        # 人工确认的历史号，别让用户点完还看到“再逐行选历史”。
                        _archive_pending = max(0, _archive_pending - len(_archive_rows))
                except Exception as e:                           # noqa: BLE001
                    out["erp_archive"] = {"ok": False, "msg": "%s: %s" % (type(e).__name__, e)}
                    out["errors"].append("ERP 现号建档失败：%s" % e)

            # 3.3 材料行先看物料库有没有现成 ERP 编码 —— 有就回写 BOM 行（不占号、不新增档），
            #     没有的才进「取号 + 新增 ERP 材料」（用户口径：ERP 编号缺口才触发新增材料）
            if _mat_keys:
                _need_push = []
                # RmData 取号读 material_master 的 sort_code；复核行已按
                # craft_rules 算出 020/TY01，但旧快照里 material_master 还是空。
                # 先补分类，再走“已有编码回写 / 取号建档”，避免 30 行全被
                # 「缺分类编号」挡在门外。
                if not dry:
                    try:
                        _sc_rows = _sync_material_sort_codes(
                            (_pf.get("tree") if isinstance(_pf, dict) else []) or [],
                            _mat_keys)
                        if _sc_rows:
                            out["material_sort_backfill"] = {"rows": _sc_rows}
                    except Exception as _sce:                    # noqa: BLE001
                        out["errors"].append("材料分类回填失败：%s" % _sce)
                # 补分类后只保留有真实分类的材料键：方管/小方管是部件，
                # 由上面的 erp_autocode 处理，避免这里再建一份错分类材料。
                _mat_keys = _material_keys_with_sort(_mat_keys)
                try:
                    from common import master_crud as _mc3
                    _eng3 = _mc3.engine()
                    _back = 0
                    with _eng3.begin() as _tx:
                        for _mk in _mat_keys:
                            _hit = _tx.execute(_txt("""
                                SELECT TOP 1 material_code, erp_match_status
                                FROM material_master WHERE match_key=:mk
                            """), {"mk": _mk}).mappings().first()
                            _code = str((_hit or {}).get("material_code") or "").strip()
                            _mm_status = str((_hit or {}).get("erp_match_status") or "").strip()
                            _need_create = _mm_status in ("parsed_missing", "erp_failed", "autocode")
                            if _code and _is_erp_code(_code) and not _need_create:
                                _allow_manual = 1 if str(
                                    (_hit or {}).get("erp_match_status") or ""
                                ).strip() == "autocode" else 0
                                _cond = ("SELECT COUNT(*) FROM cad_parse_parts WHERE pdf_name=:k AND material=:mk "
                                         "AND make_type LIKE N'%外购%' "
                                         "AND (erp_material_code IS NULL OR LTRIM(RTRIM(erp_material_code))='' "
                                         "OR erp_material_code IN ('0','0.0')) "
                                         "AND (ISNULL(erp_match_status,'') <> 'manual_clear' "
                                         "OR :allow_manual=1)")
                                if not dry:
                                    _res = _tx.execute(_txt("""
                                        UPDATE cad_parse_parts SET
                                            erp_material_code=:code,
                                            erp_match_status=CASE
                                                WHEN ISNULL(erp_match_status,'')='' THEN 'matched'
                                                WHEN erp_match_status='manual_clear' AND :allow_manual=1
                                                THEN 'matched'
                                                ELSE erp_match_status END,
                                            updated_at=GETDATE()
                                        WHERE pdf_name=:k AND material=:mk
                                          AND make_type LIKE N'%外购%'
                                          AND (erp_material_code IS NULL OR LTRIM(RTRIM(erp_material_code))=''
                                               OR erp_material_code IN ('0','0.0'))
                                          AND (ISNULL(erp_match_status,'') <> 'manual_clear'
                                               OR :allow_manual=1)
                                    """), {"code": _code, "k": k, "mk": _mk,
                                           "allow_manual": _allow_manual})
                                    _back += int(getattr(_res, "rowcount", 0) or 0)
                                else:
                                    _back += int(_tx.execute(
                                        _txt(_cond),
                                        {"k": k, "mk": _mk, "allow_manual": _allow_manual}
                                    ).scalar() or 0)
                            else:
                                _need_push.append(_mk)
                    out["erp_material_backfill"] = {"rows": _back}
                    _mat_keys = _need_push
                except Exception as e:                           # noqa: BLE001
                    out["errors"].append("材料编码回写失败：%s" % e)

            # 3.4 材料行：取号 + 新增 ERP 材料档（RmData_Inter）
            if _mat_keys:
                try:
                    r = erp_push_material_autocode({"match_keys": _mat_keys, "dry_run": dry,
                                                    "page_scope": False})
                    _blk = [{"match_key": x.get("match_key"), "name": x.get("name"),
                             "reason": x.get("reason") or x.get("error") or ""}
                            for x in (r.get("blocked") or [])[:20]]
                    _fail = [{"match_key": x.get("match_key"), "name": x.get("fGoodsName"),
                              "error": x.get("error") or ""}
                             for x in (r.get("fail_items") or [])[:20]]
                    out["erp_material"] = {"ok": bool(r.get("ok")), "pushed": r.get("pushed", 0),
                                           "autocoded": r.get("autocoded", 0),
                                           "failed": r.get("failed", 0),
                                           "blocked": _blk, "fail_items": _fail,
                                           "msg": r.get("msg") or "", "rows": len(_mat_keys)}
                    if not dry:
                        _back2 = _backfill_material_codes_to_parts(k, _mat_keys)
                        if _back2:
                            _bf = out.setdefault("erp_material_backfill", {"rows": 0})
                            _bf["rows"] = int(_bf.get("rows") or 0) + _back2
                    if not r.get("ok"):
                        out["errors"].append("ERP 材料新增未完成：%s"
                                             % (r.get("msg") or "取号/建档未返回成功"))
                except Exception as e:                       # noqa: BLE001
                    out["erp_material"] = {"ok": False, "msg": "%s: %s" % (type(e).__name__, e)}
                    out["errors"].append("ERP 材料新增失败")
            # 3.5 产品/部件：没选历史编号（空号）的行 → 后端逐条「取号 → 单次新增
            #   GoodsInter」占号建档。复用 push_rows(auto_code=True)：
            #     · 不同 ERP 类别一起进来，按名称/通用类兜底解析分类；
            #     · 同类别逐个「取 1 号 → 单次 post_inter 建档占号 → 再取下一个」，不撞同号；
            #     · 产品 fGoodsType=1、部件=3；材料档走 3.4 的 RmData_Inter，不在本步。
            #   已有号且回读在 ERP 的行跳过不重复建；解析不到分类的带原因进 skipped。
            if _auto_fids:
                try:
                    from business_logic import biz_erp_push_rows as _pr
                    # 复用本函数刚算的 _pf（不重算树），fid 才能对得上。
                    _auto_rows = [_tr for _tr in (_pf.get("tree") or [])
                                  if str(_tr.get("fid") or "").strip() in _auto_fids]
                    _ar = _pr.push_rows(
                        _auto_rows, dry_run=dry, key=k,
                        bind=True, verify=True, auto_code=True,
                        only_needs_create=True)
                    # 前端 skipped 读 error 字段；push_rows 用 reason，这里映射对齐。
                    _sk = [dict(s, error=s.get("reason") or s.get("error") or "")
                           for s in (_ar.get("skipped") or [])]
                    # ★ 2026-12-01 用户口径「点一次全部处理完」：同一请求内对
                    #   **明确失败** 的行再重试（不重试 unverified，避免重复取号）。
                    #   旧实现 11 个部件只建成 4 个也返回成功，用户必须再点一次才补 7 行。
                    _retry_rounds = 0
                    _retry_rows = list(_ar.get("retry_rows") or [])
                    _all_items = list(_ar.get("items") or [])
                    _agg = dict(_ar.get("stats") or {})
                    while _retry_rows and not dry and _retry_rounds < 2:
                        _retry_rounds += 1
                        _ar2 = _pr.push_rows(
                            _retry_rows, dry_run=False, key=k,
                            bind=True, verify=True, auto_code=True,
                            only_needs_create=True)
                        _all_items.extend(_ar2.get("items") or [])
                        _s2 = _ar2.get("stats") or {}
                        for _k2 in ("pushed", "failed", "verified", "skipped",
                                    "yes_rows", "fail_rows", "autocoded",
                                    "autofailed", "resolved", "unresolved"):
                            _agg[_k2] = int(_agg.get(_k2) or 0) + int(_s2.get(_k2) or 0)
                        _retry_rows = list(_ar2.get("retry_rows") or [])
                    out["erp_autocode"] = {
                        "ok": not int(_agg.get("failed") or 0) and bool(
                            _agg.get("verified") or _agg.get("pushed")),
                        "rows": len(_auto_rows),
                        "pushed": _agg.get("pushed", 0),
                        "failed": _agg.get("failed", 0),
                        "skipped": _agg.get("skipped", 0),
                        "retry_rounds": _retry_rounds,
                        "items": _all_items,
                        "skipped_rows": _sk[:20],
                        "msg": _ar.get("message") or "", "dry_run": dry}
                    if not out["erp_autocode"]["ok"] and not dry:
                        _bad = [str((x or {}).get("reason") or "")
                                for x in _all_items if (x or {}).get("status") == "failed"]
                        out["errors"].append("ERP 产品/部件新增未完成：%s"
                                             % ("；".join([x for x in _bad if x][:5])
                                                or _ar.get("message") or "未知原因"))
                except Exception as e:                           # noqa: BLE001
                    out["erp_autocode"] = {"ok": False, "msg": "%s: %s" % (type(e).__name__, e)}
                    out["errors"].append("ERP 产品/部件新增失败：%s" % e)
        else:
            out["erp_skip"] = "本图没有 ERP 编号缺口"

        # 全局动作自动处理本系统取到的 autocode 号；历史/人工旧号仍逐行确认，
        # 避免把测试号批量建成 ERP 脏档（口径见 3.2.5 注释）。
        if _archive_pending and not _only_fids:
            out["erp_archive_hint"] = (
                "%d 行已有旧号但 ERP 未建档（一次性保存会自动建档本系统取号，"
                "历史号请逐行「选历史」确认）" % _archive_pending)

    # ---- 清树缓存：写过 drawing_master / cad_parse_parts 后页面不能再读旧缺口 ----
    if any([out["order"], out["prices"], out.get("erp_material_backfill"),
            out["erp_bind"], out["erp_material"], out["erp_autocode"],
            out.get("erp_archive")]):
        invalidate_cad_tree_cache(k)
        # ★ 2026-11-30：缺口处理里的 material 回写 / 绑定表 reconcile / 取号
        #   都只 UPDATE cad_parse_parts；这里统一把权威字段并回 parts_json 与
        #   bom_tree.erp_code，避免「表里有码、JSON/树里没码」的第二个入口。
        try:
            from backend.dal.biz_parse_persist import sync_parse_snapshot_from_parts as _snap
            out["snapshot_sync"] = _snap(k)
        except Exception as _se:                                  # noqa: BLE001
            out["snapshot_sync"] = {"ok": False, "msg": str(_se)}

    # ---- 汇总人话 ----
    bits = []
    if out["order"]:
        bits.append("订单号" + ("已保存" if out["order"]["ok"] else "失败"))
    if out["prices"]:
        bits.append("单价回填 %d 条" % out["prices"]["ok"])
    if out.get("manual_materials"):
        _mm1 = out["manual_materials"]
        if _mm1.get("bound") or _mm1.get("created"):
            bits.append("手工材料补键 %d 行 / 建档 %d 行"
                        % (_mm1.get("bound", 0), _mm1.get("created", 0)))
        if _mm1.get("rebound"):
            bits.append("手工材料重绑 %d 行" % _mm1.get("rebound", 0))
    if out.get("erp_material_backfill", {}).get("rows"):
        bits.append("物料编码回写 %d 行" % out["erp_material_backfill"]["rows"])
    if out["erp_material"]:
        bits.append("ERP 材料新增 %s 行" % out["erp_material"].get("pushed", 0))
    if out.get("erp_archive"):
        _ar1 = out["erp_archive"]
        bits.append("ERP 现号建档 %s 行" % _ar1.get("pushed", 0))
    if out.get("erp_archive_hint"):
        bits.append(out["erp_archive_hint"])
    if out["erp_autocode"]:
        _ac1 = out["erp_autocode"]
        bits.append("部件取号 %s 行%s" % (_ac1.get("pushed", 0),
                                        ("（%s 行跳过）" % _ac1.get("skipped")) if _ac1.get("skipped") else ""))
    if out["erp_bind"]:
        _st = out["erp_bind"].get("stats") or {}
        if _st.get("hit"):
            bits.append("ERP 已有回写 %s 行" % _st.get("hit"))
    # ★ 2026-12-01（BTT1174 实报「点了一次性保存，仍显示已处理但 BOM 还有待补充物料」）：
    #   本函数只处理“后端能自动做”的缺口（订单/单价/编码）；缺材质占位行必须人工选物料，
    #   不能在这里假装闭环。这里用与第③步同一个树口径复核一次剩余缺口，明确告诉前端。
    try:
        _remain = _step3_unified_gap_count(k)
    except Exception:                                          # noqa: BLE001
        _remain = None
    if _remain is not None:
        out["remaining_gaps"] = int(_remain)
        if _remain:
            bits.append("仍有 %d 个缺口需在③页人工处理（缺材质/单价等）" % _remain)
    if _ifc_map:
        out["if_category"] = dict(_ifc_stat)
        if _ifc_stat["applied"]:
            bits.append("是否类货品：%d 行随建档上送" % _ifc_stat["applied"])
        elif not dry:
            bits.append("是否类货品：勾了 %d 行，但本图没有要新建的档" % _ifc_stat["requested"])
    out["msg"] = ("；".join(bits) if bits else "没有需要后端处理的缺口")
    out["ok"] = not out["errors"]
    return out


@app.post("/api/gap/process_all/{key}", tags=["工具类"])
def gap_process_all_api(key: str, body: dict = None):
    """「一次性处理全部缺口」：订单号 / 单价回填物料库 / ERP 编号（取号+建档）由后端分派。"""
    return gap_process_all(key, body or {})


def erp_check_match(key: str = ""):
    """ERP 编号匹配检查（产品/部件/工序）：校验 BOM 的 ERP 编号是否存在。"""
    if not key:
        return {"ok": False, "msg": "缺少 key（当前文件）"}
    try:
        product, parts = _build_tree_for(key)
    except HTTPException as e:
        return {"ok": False, "msg": e.detail if hasattr(e, "detail") else str(e)}
    except Exception as e:                                            # noqa: BLE001
        return {"ok": False, "msg": "构建层级树失败：%s" % e}
    try:
        from business_logic import biz_erp_match as em
        res = em.check_erp_match(product, parts)
    except Exception as e:                                            # noqa: BLE001
        return {"ok": False, "msg": "ERP 编号匹配检查失败：%s" % e}
    return {"ok": True, "key": key, **res}


def erp_search(q: str = "", limit: int = 20):
    """人工绑定用：按 ERP 编码 / 图纸编码 / 名称模糊查物料。"""
    return {"rows": _erp_call(_erp.search_materials, q=q, limit=limit)}


def erp_auto_bind_goods(body: dict = None):
    """批量查 ERP 货品是否存在 → 有的自动回写 cad_parse_parts.erp_material_code。

    流程（一步跑完）：
      1. 拉 cad_parse_parts 里所有 erp_material_code 为空的行
      2. 收集部件名集合 → 用 ERP 通用查询接口（POM006/WindowsOpenGoods）oth_where 批量查
      3. ERP 里有的 → UPDATE 回写 erp_material_code
      4. 返回命中 / 未命中 / 多匹配 统计 + 明细

    body={dry_run:true} 只预览，不落库。
    body={file:"图纸名"} 只处理这一张图纸的行（2026-11-25：缺口处理只碰当前图纸）。
    """
    from common import master_crud as _mc
    from sqlalchemy import text as _txt
    body = body or {}
    dry = bool(body.get("dry_run", False))
    file = str(body.get("file") or "").strip()
    eng = _mc.engine()

    _where = ("WHERE (erp_material_code IS NULL OR LTRIM(RTRIM(erp_material_code))='') "
              "AND ISNULL(erp_match_status,'') <> 'manual_clear'")
    _params = {}
    if file:
        _where += " AND pdf_name=:file"
        _params["file"] = file
    with eng.connect() as c:
        rows = c.execute(_txt("""
            SELECT pdf_name, seq, name, part_no, make_type, sort_code
            FROM cad_parse_parts
            """ + _where), _params).mappings().all()
        total = len(rows)
        if not rows:
            return {"ok": True, "msg": "✅ %s全部已有 ERP 编码" % (("图纸「%s」" % file) if file else "cad_parse_parts "),
                    "stats": {"hit": 0, "miss": 0, "multi": 0, "total": 0}}

        # 收集部件名
        unique_names = sorted(set((r['name'] or '').strip() for r in rows if r['name']))
        # ERP 查（分批 IN，每批最多 100 个名）
        erp_by_name = {}
        erp_cfg = _mc.api_cfg("goods_info")
        for i in range(0, len(unique_names), 100):
            batch = unique_names[i:i+100]
            name_list = "','".join(n.replace("'", "''") for n in batch)
            cfg_q = {**erp_cfg, "oth_where": f"fGoodsName IN ('{name_list}')",
                     "return_fields": "fGoodsCode,fGoodsName,fSortName,fGoodsType"}
            try:
                erp_rows, _ = _mc.fetch_from_api(cfg_q)
                for er in erp_rows:
                    code = str(er.get('fgoodscode') or er.get('fGoodsCode') or '').strip()
                    name = str(er.get('fgoodsname') or er.get('fGoodsName') or '').strip()
                    if code and name:
                        erp_by_name.setdefault(name.lower(), []).append(code)
            except Exception:                                     # noqa: BLE001
                pass

        # 匹配
        SYNONYM = {'钢方管': '方管', '镀锌钢管': '钢管', '不锈钢铰链': '铰链',
                   '电镀锌合页': '合页', '铰链': '合页'}
        stats = {'hit': 0, 'miss': 0, 'multi': 0, 'total': total}
        details = []
        updates = []
        for row in rows:
            pname = (row['name'] or '').strip().lower()
            if not pname: continue
            pname = SYNONYM.get(pname, pname)
            found = erp_by_name.get(pname)
            if not found:
                for ename, elist in erp_by_name.items():
                    if pname in ename or ename in pname:
                        found = elist; break
            if found and len(found) == 1:
                stats['hit'] += 1
                updates.append((found[0], row['pdf_name'], row['seq']))
                details.append({"pdf": row['pdf_name'], "seq": row['seq'],
                                "name": row['name'], "erp_code": found[0], "action": "bind"})
            elif found and len(found) > 1:
                stats['multi'] += 1
                details.append({"pdf": row['pdf_name'], "seq": row['seq'],
                                "name": row['name'], "candidates": found, "action": "multi"})
            else:
                stats['miss'] += 1
                details.append({"pdf": row['pdf_name'], "seq": row['seq'],
                                "name": row['name'], "sort_code": row['sort_code'],
                                "make_type": row['make_type'], "action": "miss"})

        # 回写 —— ★ 2026-11-11 代码审查：改批量 executemany。
        #   旧写法 N 行 = N 次数据库往返（WPDZ 125 行就 125 次）；SQLAlchemy 的
        #   Connection.execute(text, [dict, ...]) 会把同一条语句按参数数组一次性送过去，
        #   事务语义（全部成功或整体回滚）与逐行执行完全一致。
        if updates and not dry:
            _params = [{"code": code, "pdf": pdf, "seq": seq}
                       for code, pdf, seq in updates]
            with eng.begin() as tx:
                tx.execute(_txt("""
                    UPDATE cad_parse_parts SET erp_material_code=:code, updated_at=GETDATE()
                    WHERE pdf_name=:pdf AND seq=:seq
                """), _params)

    return {"ok": True, "stats": stats, "details": details[:200],
            "msg": ("✅ dry-run 预览" if dry
                    else f"✅ 已回写 {stats['hit']} 行 | 多匹配 {stats['multi']} | 未命中 {stats['miss']}")}


#: 品名同义词：查 ERP 货品表前把本地叫法归一成 ERP 叫法（★ 2026-11-14 P2-2 从
#: erp_push_cad_parts 函数体提到模块级，便于按客户实际叫法增删）。
#: 只做**精确**同义词归一；包含式模糊匹配只能给候选，不能自动绑定。
_CAD_PART_SYNONYM = {'钢方管': '方管', '镀锌钢管': '钢管', '不锈钢铰链': '铰链',
                     '电镀锌合页': '合页', '铰链': '合页'}


def erp_push_cad_parts(body: dict = None):
    """批量查 cad_parse_parts 里 ERP 没有的产品/部件/材料 → autocode 取号 → 批量推 ERP。

    三步走：
      1. oth_where 查 ERP 货品表有没有 → 有的直接回写 cad_parse_parts.erp_material_code
      2. 剩下的 cad_parse_parts 有 sort_code 的行 → autocode 取候选 ERP 编号（不落库）
      3. 取到候选编号的 → 批量推 ERP（外购→RmData_Inter，自制→PtData_Inter，产品→FGData_Inter）
         推送成功后把 ERP 返回的料号回写 cad_parse_parts.erp_material_code

    body={dry_run:true} → 只预览，不落库不推 ERP。
    返回 stats + details（每行的 action/bind/autocode/push/miss 状态）。
    """
    from common import master_crud as _mc
    from sqlalchemy import text as _txt
    body = body or {}
    dry = bool(body.get("dry_run", False))
    eng = _mc.engine()

    # --- Step 1: 查 cad_parse_parts 待处理 ---
    with eng.connect() as c:
        rows = c.execute(_txt("""
            SELECT pdf_name, seq, name, part_no, make_type, sort_code, proc_code,
                   material, spec, qty, usage_unit
            FROM cad_parse_parts
            WHERE (erp_material_code IS NULL OR LTRIM(RTRIM(erp_material_code))='')
        """)).mappings().all()

    # --- Step 2: oth_where 查 ERP 已有的 → 回写 ---
    details = []
    bound = 0  # 本次 oth_where 新绑定的
    # ★ 2026-11-14 架构审查 P2-1：ERP 查询失败必须显式记账。以前这里是
    #   `except Exception: pass` —— 查询临时挂了也和「ERP 里确实没有」分不清，
    #   行会被标成 miss，接着 Step3 取号、Step4 建档，等于对数夫做不可逆的误建档。
    query_errors = []          # 每批失败原因（人话，进 msg / warnings）
    unknown_names = set()      # 查询失败批次里的品名 → 逐行标 query_failed

    if rows:
        unique_names = sorted(set((r['name'] or '').strip() for r in rows if r['name']))
        erp_by_name = {}
        erp_cfg = _mc.api_cfg("goods_info")
        for i in range(0, len(unique_names), 100):
            batch = unique_names[i:i+100]
            name_list = "','".join(n.replace("'", "''") for n in batch)
            cfg_q = {**erp_cfg, "oth_where": f"fGoodsName IN ('{name_list}')",
                     "return_fields": "fGoodsCode,fGoodsName,fSortName,fGoodsType"}
            try:
                erp_rows, _ = _mc.fetch_from_api(cfg_q)
                for er in erp_rows:
                    code = str(er.get('fgoodscode') or er.get('fGoodsCode') or '').strip()
                    name = str(er.get('fgoodsname') or er.get('fGoodsName') or '').strip()
                    if code and name:
                        erp_by_name.setdefault(name.lower(), []).append(code)
            except Exception as e:                                     # noqa: BLE001
                _api_log.warning("push_cad_parts 查 ERP 货品失败（本批 %d 个品名按"
                                 "「未确认」处理：不取号、不建档）：%s: %s",
                                 len(batch), type(e).__name__, e, exc_info=True)
                query_errors.append("%s: %s" % (type(e).__name__, e))
                unknown_names.update(batch)

        updates = []
        for row in rows:
            raw_name = (row['name'] or '').strip()
            pname = raw_name.lower()
            if not pname: continue
            pname = _CAD_PART_SYNONYM.get(pname, pname)
            if raw_name in unknown_names:
                # ★ P2-1 失败关闭：这一行的 ERP 查询压根没成功，不能当成「ERP 没有」
                details.append({"pdf": row['pdf_name'], "seq": row['seq'],
                                "name": row['name'], "make_type": row['make_type'],
                                "sort_code": row['sort_code'],
                                "action": "query_failed",
                                "error": "查 ERP 货品表失败，未确认是否已存在"
                                         "——本次不取号、不建档，请重跑或人工绑定"})
                continue
            found = erp_by_name.get(pname)
            exact = bool(found)
            if not found:
                # ★ 2026-11-14 架构审查 P2-2：包含式模糊匹配（"板" 匹到 "板材类"、
                #   "铰链" 匹到 "不锈钢铰链"）以前直接取 found[0] 回写
                #   cad_parse_parts.erp_material_code —— 绑错料号后面推送/库存/成本
                #   全部张冠李戴，且回写后很难发现。现在只给候选，等人工确认。
                for ename, elist in erp_by_name.items():
                    if pname in ename or ename in pname:
                        found = elist
                        exact = False
                        break
            if found and exact and len(found) == 1:
                updates.append((found[0], row['pdf_name'], row['seq']))
                details.append({"pdf": row['pdf_name'], "seq": row['seq'],
                                "name": row['name'], "action": "bind", "erp_code": found[0]})
            elif found and exact and len(found) > 1:
                details.append({"pdf": row['pdf_name'], "seq": row['seq'],
                                "name": row['name'], "action": "multi", "candidates": found})
            elif found:
                details.append({"pdf": row['pdf_name'], "seq": row['seq'],
                                "name": row['name'], "make_type": row['make_type'],
                                "sort_code": row['sort_code'], "action": "fuzzy",
                                "candidates": found[:10],
                                "error": "只按品名包含关系匹到候选，需人工确认后再绑定"
                                         "——本次不自动回写、不取号"})
            else:
                details.append({"pdf": row['pdf_name'], "seq": row['seq'],
                                "name": row['name'], "make_type": row['make_type'],
                                "sort_code": row['sort_code'], "action": "miss",
                                "fid": f"{row['pdf_name']}|{row['seq']}"})

        if updates and not dry:
            # ★ 2026-11-11：同 `erp_auto_bind_goods`，改批量 executemany（N 次往返 → 1 次）
            _params = [{"code": code, "pdf": pdf, "seq": seq}
                       for code, pdf, seq in updates]
            with eng.begin() as tx:
                tx.execute(_txt("""
                    UPDATE cad_parse_parts SET erp_material_code=:code, updated_at=GETDATE()
                    WHERE pdf_name=:pdf AND seq=:seq
                """), _params)
            bound = len(updates)

    # --- Step 3: autocode 取候选编号（给没命中 ERP 但有 sort_code 的） ---
    autocode_n = 0
    autocode_ok = 0
    autocode_err = ""
    try:
        from business_logic.biz_erp_autocode import build_datas, post_autocode
        # ★ 2026-11-14 P2-1/P2-2：只有「已确认 ERP 里没有」的行才进取号；
        #   query_failed（查询没成功）与 fuzzy（只有模糊候选）都不取号、不建档。
        miss_rows = [d for d in details if d['action'] == 'miss']
        # 构造 autocode 输入（每个 miss 行带 sort_code）
        ac_rows = []
        for d in miss_rows:
            sc = (d.get('sort_code') or '').strip()
            if not sc: continue
            fid = f"{d['pdf']}|{d['seq']}"
            ac_rows.append({"fid": fid, "SortCode": sc})
        autocode_n = len(ac_rows)
        if ac_rows and not dry:
            datas = build_datas(ac_rows)
            cfg = _mc.api_cfg("autocode")
            if not cfg.get("base_url"):
                from common.app_config import erp_api_settings_dict
                cfg = {**cfg, **(erp_api_settings_dict() or {})}
            ac_out = post_autocode(datas, cfg=cfg)
            ac_codes = ac_out.get("codes") or {}
            # 合并回 details
            for fid, code in ac_codes.items():
                for d in details:
                    if d.get('fid') == fid:
                        if code:
                            d['action'] = 'autocode_ok'
                            d['candidate_code'] = code
                            autocode_ok += 1
                        else:
                            d['action'] = 'autocode_fail'
                            d['error'] = 'ERP 返回空编号'
                        break
            # 没拿到号的 miss 行
            for d in details:
                if d['action'] == 'miss' and d.get('fid'):
                    d['action'] = 'autocode_fail'
                    d['error'] = ac_out.get("message", "未拿到编号")
    except Exception as e:                                         # noqa: BLE001
        autocode_err = str(e)

    # --- Step 4: 推送 ERP（有 autocode 候选编号的） ---
    push_n = push_ok = push_fail = 0
    push_backfill = 0
    push_err = ""
    if not dry:
        push_rows = [d for d in details if d['action'] == 'autocode_ok']
        push_n = len(push_rows)
        if push_rows:
            try:
                # ★ 2026-11-11 审计 P0-3 收尾：这里曾硬编码 ERP 账号密码
                #   (`{"username": "sf", "password": "[REDACTED]"}`)，与 biz_erp_push.py
                #   同批清理时漏掉了这一处。凭据只能来自 config_app.json 的
                #   erp_api_goods 段或环境变量；两者都没有就明确报错，
                #   绝不悄悄用默认账号推到客户 ERP。
                from business_logic import biz_goods_save as _gsave
                from common import master_crud as _mc2
                from frontend import biz_erp_push as _ep
                auth = _mc2.api_cfg("goods")
                if not auth.get("username") or not auth.get("password"):
                    _auth = _ep.auth_from_config(auth)
                    auth = {**auth, "username": _auth.username,
                            "password": _auth.password}
                # 构造 items（FG/Pt/Rm 三类）
                items = []
                for d in push_rows:
                    mt = d.get('make_type') or '外购'
                    code = d['candidate_code']
                    name = d['name']
                    sc = d.get('sort_code') or '096'
                    item = {"fGoodsCode": code, "fGoodsName": name, "fSortCode": sc,
                            "fSrcType": "1" if mt == '外购' else "0",
                            "fStdUnit": "个", "fBusinessUnit": "SET",
                            "fGoodsOUnit": "SET", "fRemark": "CAD自动新增"}
                    items.append(item)
                # 批量推（统一走 FGData_Inter，ERP 按 sort_code 路由到正确类型）
                push_out = _gsave.save_goods("product", items, auth=auth, dry_run=False)
                # ★ 2026-11-11 代码审查：旧写法在循环里**每行开一个事务**
                #   （N 行 = N 次 begin/commit + N 次往返），且部分行成功时状态割裂。
                #   改为先收集成功项，再一个事务一次 executemany 回写。
                _bind_params = []
                for i, d in enumerate(push_rows):
                    if i < len(push_out) and push_out[i].get("ok"):
                        push_ok += 1
                        push_backfill += 1
                        d['action'] = 'push_ok'
                        _bind_params.append({"code": d['candidate_code'],
                                             "pdf": d['pdf'], "seq": d['seq']})
                    else:
                        push_fail += 1
                        d['action'] = 'push_fail'
                        d['error'] = str(push_out[i])[:120] if i < len(push_out) else 'ERP 无返回'
                if _bind_params:
                    with eng.begin() as tx2:
                        tx2.execute(_txt("""
                            UPDATE cad_parse_parts SET erp_material_code=:code, updated_at=GETDATE()
                            WHERE pdf_name=:pdf AND seq=:seq
                        """), _bind_params)
            except Exception as e:                                 # noqa: BLE001
                push_fail = push_n
                push_err = str(e)

    # --- 汇总 ---
    by_act = {}
    for d in details:
        by_act[d['action']] = by_act.get(d['action'], 0) + 1

    stats = {
        "total": len(rows),
        "bound_othwhere": bound,        # Step2 oth_where 绑定
        "multi": by_act.get('multi', 0), # oth_where 多匹配
        "query_failed": by_act.get('query_failed', 0),  # ★ 查 ERP 失败，未确认
        "fuzzy": by_act.get('fuzzy', 0),                # ★ 只有模糊候选，待人工
        "autocode_n": autocode_n,
        "autocode_ok": autocode_ok,
        "autocode_fail": autocode_n - autocode_ok,
        "push_n": push_n,
        "push_ok": push_ok,
        "push_fail": push_fail,
        "push_backfill": push_backfill, # 推送成功后回写 cad_parse_parts 行数
    }

    # ★ 2026-11-14 P2-1：有任何一批 ERP 查询没成功 → 整体 ok=False（别让调用方
    #   把「没查成」当「查过了没有」）。已确认的行照常处理，失败关闭只针对未确认批。
    return {"ok": not query_errors, "stats": stats, "details": details[:300],
            "warnings": (["查 ERP 货品表失败 %d 批，相关行按「未确认」处理，"
                          "本次不取号不建档：%s" % (len(query_errors), query_errors[0])]
                         if query_errors else []),
            "msg": (("✅ dry-run 预览" if dry
                     else f"✅ 查ERP绑定 {bound} | autocode取号 {autocode_ok}/{autocode_n} | "
                          f"推ERP成功 {push_ok}/{push_n} | 回写 {push_backfill} 行")
                    + (f" | push_err: {push_err[:100]}" if not dry and push_err else "")
                    + (f" | autocode_err: {autocode_err[:100]}" if autocode_err else "")
                    + (f" | 查ERP失败 {len(query_errors)} 批 / "
                       f"{by_act.get('query_failed', 0)} 行未确认"
                       if query_errors else ""))}


# ---------- 挂载 ERP 路由（★ 必须在本文件末尾）----------
# ★ 2026-11-07 P0 修复（事故记录）：
#   erp_router 原在第 182 行就 include_router，但它内部调用的 17 个函数
#   （_erp.review_tree / _erp.verify_review / _erp.auto_code / _erp_push.push_bom …）
#   在业务模块里**根本不存在** → 因为 router 先注册，FastAPI 按注册顺序匹配，
#   先注册的赢 → 13 个 /api/erp/* 接口全部 500，复核页整页打不开。
#   修法：erp_router 改为「委托模式」，由这里注入本文件里已验证的真实实现。
#   挂载也必须放在文件末尾 —— 真实实现（erp_review_tree 等）定义在 3674~9540 行，
#   挂载在 182 行时它们还不存在。
from backend.routers import erp_router

erp_router.inject_core(
    erp_status=erp_status,
    erp_test=erp_test,
    erp_test_http=erp_test_http,
    erp_review=erp_review,
    erp_log=erp_log,
    erp_config_panel=erp_config_panel,
    erp_config_save=erp_config_save,
    erp_config_clear=erp_config_clear,
    erp_config_set_enabled=erp_config_set_enabled,
    erp_config_normalize=erp_config_normalize,
    erp_account_sets_get=erp_account_sets_get,
    erp_account_sets_save=erp_account_sets_save,
    erp_sync=erp_sync,
    erp_sync_goods=erp_sync_goods,
    erp_list_goods=erp_list_goods,
    erp_goods_last_synced=erp_goods_last_synced,
    erp_backfill_fif_category=erp_backfill_fif_category,
    erp_materials_migrate=erp_materials_migrate,
    erp_categories=erp_categories,
    erp_catalog=erp_catalog,
    erp_sync_units=erp_sync_units,
    erp_unit_dict=erp_unit_dict,
    erp_sync_colors=erp_sync_colors,
    erp_color_dict=erp_color_dict,
    erp_push_bom=erp_push_bom,
    erp_push_bor=erp_push_bor,
    erp_bor_structure=erp_bor_structure,
    erp_bor_save=erp_bor_save,
    erp_bor_feed=erp_bor_feed,
    erp_order_bom_audit=erp_order_bom_audit,
    erp_order_bom_preview=erp_order_bom_preview,
    erp_order_bom_push=erp_order_bom_push,
    erp_push_auto=erp_push_auto,
    erp_push_cad_parts=erp_push_cad_parts,
    erp_push_rows=erp_push_rows,
    erp_push_rows_async=erp_push_rows_async,
    erp_push_rows_status=erp_push_rows_status,
    erp_push_all=erp_push_all,
    erp_push_manual=erp_push_manual,
    erp_push_material=erp_push_material,
    erp_push_material_autocode=erp_push_material_autocode,
    erp_material_apply_all=erp_material_apply_all,
    erp_review_tree=erp_review_tree,
    erp_review_verify=erp_review_verify,
    erp_review_sort_save=erp_review_sort_save,
    erp_autocode_sorts=erp_autocode_sorts,
    erp_autocode=erp_autocode,
    erp_check_match=erp_check_match,
    erp_search=erp_search,
    erp_auto_bind_goods=erp_auto_bind_goods,
    erp_fill_bom=erp_fill_bom,
    erp_links=erp_links,
    erp_link=erp_link,
)
app.include_router(erp_router.router)

# ---------- 挂载主数据路由（委托模式，替代已删除的旧坏 basic_data_router）----------
# 只注入本文件已验证的真实函数，HTTP 入口由 master_data_router 统一注册；
# 内部 helper（_sort_*、_bpt、_bpi 等）保留在本文件，不随入口搬走。
from backend.routers import master_data_router
master_data_router.inject_core(impl={
    "user_list": user_list,
    "user_sync": user_sync,
    "material_sync": material_sync,
    "material_list": material_list,
    "material_price_lookup": material_price_lookup,
    "material_refresh_dims": material_refresh_dims,
    "process_sync": process_sync,
    "process_list": process_list,
    "routing_sync": routing_sync,
    "routing_save": routing_save,
    "goods_sort_sync": goods_sort_sync,
    "goods_sort_list": goods_sort_list,
    "goods_sort_tree": goods_sort_tree,
    "bom_template_sync": bom_template_sync,
    "bom_template_list": bom_template_list,
    "goods_sort_analyze": goods_sort_analyze,
    "goods_sort_create": goods_sort_create,
    "goods_sort_bind_rest": goods_sort_bind_rest,
    "goods_sort_apply_all": goods_sort_apply_all,
    "goods_sort_merge": goods_sort_merge,
    "goods_sort_analyze_all": goods_sort_analyze_all,
    "goods_sort_apply": goods_sort_apply,
    "unit_sync": unit_sync,
    "unit_list": unit_list,
    "unit_alias_map": unit_alias_map,
    "unit_normalize_material": unit_normalize_material,
    "price_report": price_report,
    "price_import": price_import,
    # T1.4 2026-11-13：基础数据分节读写 + 物料补码/对齐（声明已搬入 master_data_router）
    "basic_read": basic_read,
    "basic_apply": basic_apply,
    "material_autofill": material_autofill,
    "material_autofill_all": material_autofill_all,
    "material_autocode_preview": material_autocode_preview,
    "material_autocode_confirm": material_autocode_confirm,
})
app.include_router(master_data_router.router)

# ★ 2026-11-21（用户口径「后台五分钟自动拉取，页面显示最新数据时间」）：
#   ERP 主数据自动拉取 —— 路由 + 后台 daemon 线程。线程在 main() 起服务时启动，
#   跑的就是下面这些 HTTP 接口（与手点「📥 拉取ERP」同一条链路）。
from backend.routers import erp_auto_pull_router
app.include_router(erp_auto_pull_router.router)

# ★ 2026-12-01（用户口径「日志支持自动清除和手工清除日志」）：
#   日志体积/清理接口；自动清理线程在 main() 启动时拉起（daily，最近 14 天/100MB）。
from backend.routers import log_router
app.include_router(log_router.router)

# ★ 2026-11-21（用户口径「用户登录得记录到浏览器中保存」）：
#   登录的人服务端也存一份（data/current_user.json），刷新/换浏览器/换 IP 都不用重选。
#   浏览器 localStorage 仍照旧写，同源刷新不发请求。
from backend.routers import user_session_router
app.include_router(user_session_router.router)


# ==========================================================================
# ★ 2026-11-09：cad_parse_parts 直查 + 批量更新（BOM 结构确认表格用）
#   用户口径：BOM 结构确认表格的数据源必须是 cad_parse_parts 数据库表直查，
#   按 pdf_name 过滤；所有列都可编辑，改完批量写库。
# ==========================================================================

# cad_parse_parts 所有可读写列（SELECT 返回 + UPDATE 接收）
_CPP_COLS_READ = [
    "pdf_name", "seq", "part_no", "drawing_no", "name", "spec", "material",
    "qty", "usage", "usage_unit", "purchase_unit", "source",
    "make_type", "processes_json", "extra_json", "source_flag",
    "level", "parent", "node_type", "part_type", "material_tag",
    "erp_material_code", "erp_match_status", "erp_type",
    "product_prefix", "sort_code", "proc_code",
    "parent_erp_code", "parent_name", "fid",
    "net_l", "net_w", "net_h", "net_src",
    "created_at", "updated_at",
]
# 可写列（用户编辑可以改这些；seq/pdf_name 当联合主键不允许改）
_CPP_COLS_WRITE = [c for c in _CPP_COLS_READ
                   if c not in ("pdf_name", "seq", "created_at", "updated_at")]

# ★ 2026-11-25（用户实报「产品和部件以前补齐过缺口，界面还显示补 ERP 编码、缺口数还算它们」）：
#   根因是**两套数据源**——取号/人工绑定写 `erp_bom_link`，而产品/部件行是建树时合成的
#   节点，`persist_codes` 的 link_writes 明确「只写 erp_bom_link，不碰 cad_parse_parts」；
#   BOM 结构树（/api/cad_parse_parts/tree）只读 cad_parse_parts 的 erp_material_code，
#   于是这些行在界面上永远「缺 ERP 编码」，已经补过的也照样算缺口。
#   下面这组函数把绑定表的已批准结果整理成（件号+名 / 名）两级索引，读时补齐展示与缺口
#   判定；不写库（写库对齐走 reconcile_parts_from_links，保存/处理缺口时调）。
_LINK_SORT_NOTE = re.compile(r"分类编号\s*([A-Za-z0-9_\-.]+)")
_LINK_VIEW_CACHE = {}
_LINK_VIEW_LOCK = threading.Lock()
_LINK_OK_STATUS = ("approved", "autocode", "matched", "manual")

# ★ 2026-11-25（用户实报「这几个部件我明明补过，还让我补」）：解析器与复核树的**叫法不同**，
#   同一块板在 parts 里叫「中隔板 / 左下门板 / 右下门板 / 门板」，在复核树（binding 表）里
#   叫「中侧板 / 左门板 / 右门板 / 门板组件」—— 按名字精确匹配永远对不上，用户补过的号
#   在 BOM 树上就是看不见。这里只登记这几组已核实的同物异名（保守白名单，不做模糊匹配）：
#     · 中隔板 = 中侧板、左下门板 = 左门板、右下门板 = 右门板 → 编码 + 分类都能借用；
#     · 门板 ≠ 门板组件（后者是装配层）→ 只借分类（TY01 木制部件大类），编码不借。
_LINK_ALIAS = {
    "中隔板": ("中侧板",),
    "左下门板": ("左门板",),
    "右下门板": ("右门板",),
    "门板": ("门板组件",),
}
_LINK_ALIAS_SORT_ONLY = ("门板",)


def _link_norm_name(v):
    """名字归一：去空白/括号后缀（「拉手（外购）」→「拉手」）、去前导件号
    （重解析版本把件号写进名字：「01顶板」「04中侧板」→「顶板」「中侧板」），大写比较。"""
    s = str(v or "").strip().upper()
    s = re.sub(r"[（(][^）)]*[）)]", "", s)
    s = re.sub(r"^\d{1,3}\s*[-_.、]*\s*", "", s)     # 「01顶板」→「顶板」
    return s.strip()


def _link_view(pdf_name):
    """erp_bom_link → 编码视图（进程内缓存 60s）。连不上/无表返回 None。"""
    key = str(pdf_name or "").strip()
    if not key:
        return None
    now = time.time()
    hit = _LINK_VIEW_CACHE.get(key)
    if hit and (now - hit[0]) < 60:
        return hit[1]
    # ★ 2026-11-25（用户实报「补过缺口还让补」的真正主因）：同一张图重复解析会落成
    #   「xxx(2)」这条新记录，而绑定表是按 pdf_name 精确写的 —— 用户在 xxx 上补齐的
    #   33 条绑定，(2) 一条都看不到 → 界面重新报 20 个缺口。这里按「去 (N) 后缀的基名」
    #   再读一遍绑定表并合并（本 key 自己的行优先），行级仍按（件号+名）唯一匹配才补。
    _keys = [key]
    _base = re.sub(r"\(\d+\)$", "", key).strip()
    if _base and _base != key:
        _keys.append(_base)
    try:
        from business_logic import biz_erp_fill as _ef
        links = {}
        for _k in reversed(_keys):               # 先基名，再被本 key 覆盖
            links.update(_ef.load_links(_k) or {})
    except Exception:                                            # noqa: BLE001
        return None
    by_pn, by_name = {}, {}
    for _l in links.values():
        if not isinstance(_l, dict):
            continue
        code = str(_l.get("material_code") or "").strip()
        st = str(_l.get("match_status") or "").strip().lower()
        if not code or st not in _LINK_OK_STATUS:
            continue
        _m = _LINK_SORT_NOTE.search(str(_l.get("note") or ""))
        sort = _m.group(1) if _m else ""
        pn = str(_l.get("part_no") or "").strip().upper()
        nm = _link_norm_name(_l.get("name"))
        item = (code, sort, st)
        if pn and nm:
            by_pn.setdefault((pn, nm), []).append(item)
        if nm:
            by_name.setdefault(nm, []).append(item)
    view = {"by_pn": by_pn, "by_name": by_name}
    with _LINK_VIEW_LOCK:
        _LINK_VIEW_CACHE[key] = (now, view)
    return view


def _apply_link_view(pdf_name, items, overwrite=False):
    """按绑定表补齐行/树节点的 erp_material_code / sort_code（默认只补空）。

    匹配优先级：（件号+名）→ 名（唯一才用）。同名多码视为歧义，不猜；
    但多个候选的**分类编号一致**时，分类照补（产品/部件常常只有分类是同一个）。
    返回补齐条数。
    """
    view = _link_view(pdf_name)
    if not view:
        return 0
    n = 0
    for it in items or []:
        if not isinstance(it, dict):
            continue
        # 显式清空 ERP 编号的行不再按绑定表/名称补回旧号（保留用户删号意图）。
        if str(it.get("erp_match_status") or "").strip().lower() == "manual_clear":
            continue
        pn = str(it.get("part_no") or "").strip().upper()
        nm = _link_norm_name(it.get("name"))
        if not nm:
            continue
        _c = view["by_pn"].get((pn, nm)) if pn else None
        cand = list(dict.fromkeys(_c)) if _c else None
        if not cand:
            c2 = list(dict.fromkeys(view["by_name"].get(nm) or []))
            cand = c2 if len(c2) == 1 else None
        if not cand:
            # 同物异名白名单（见 _LINK_ALIAS 注释）
            for _a in _LINK_ALIAS.get(nm, ()):
                # 同一件在绑定表里常有两行（旧 row_key + 树路径键），去重后才是唯一
                c3 = list(dict.fromkeys(view["by_name"].get(_a) or []))
                if len(c3) == 1:
                    cand = list(c3)
                    if nm in _LINK_ALIAS_SORT_ONLY:
                        cand = [(None, c3[0][1], c3[0][2])]
                    break
        _code, _sort = "", ""
        if cand:
            _code = cand[0][0]
            _sort = cand[0][1]
        else:
            # 同名多码：码不敢猜，分类一致时仍可补
            c2 = list(dict.fromkeys(view["by_name"].get(nm) or []))
            _sorts = {x[1] for x in c2 if x[1]}
            if len(c2) > 1 and len(_sorts) == 1:
                _sort = next(iter(_sorts))
        _hit = False
        if _code and (overwrite or not str(it.get("erp_material_code") or "").strip()):
            it["erp_material_code"] = _code
            if not str(it.get("erp_match_status") or "").strip():
                it["erp_match_status"] = cand[0][2] if cand else "approved"
            _hit = True
        # ★ 2026-11-25（实测踩坑）：分类编号**不再**由绑定表 note 补。note 里的
        #   「分类编号 001」是取号当时的旧分类，实测把 `test002（无编号）(2)` 的部件
        #   全部写成 001（通用类别），而建树口径给的是 TY01（通用部件）—— 两套口径
        #   打架时以**解析/建树**为准（那是用户界面上看到的分类）。只在显式覆盖时写。
        if _sort and overwrite:
            it["sort_code"] = _sort
            _hit = True
        if _sort and overwrite and "_db_sort" in it:
            it["_db_sort"] = _sort                  # 库内真值口径同步（缺口判定只认它）
        if _sort and ("sort_code_db" in it) and (overwrite or not str(it.get("sort_code_db") or "").strip()):
            it["sort_code_db"] = _sort              # 树节点展示口径（只补空，库内真值优先）
        if _hit:
            n += 1
    return n


def reconcile_parts_from_links(pdf_name):
    """把 erp_bom_link 的已批准编码/分类落回 cad_parse_parts（只补空，按 seq 精确 UPDATE）。

    为什么必须落库：BOM 结构树 / 缺口统计 / 推 ERP 都读 cad_parse_parts.erp_material_code，
    而产品/部件取号只写绑定表 → 不落库，界面就永远「缺 ERP 编码」（用户实报）。
    只 UPDATE 变化的行，不走 db_save_parse 全量重写（那会把一次保存拖成数秒）。
    返回 {"ok": bool, "written": int}。
    """
    key = str(pdf_name or "").strip()
    if not key:
        return {"ok": False, "written": 0, "msg": "缺少 key"}
    try:
        from backend import engine_bom as m
        from sqlalchemy import text as _t
        with m._erp_engine().connect() as c:
            rows = c.execute(_t(
                "SELECT seq, part_no, name, erp_material_code, erp_match_status, sort_code "
                "FROM cad_parse_parts WHERE pdf_name=:k ORDER BY seq"), {"k": key}
            ).mappings().all()
    except Exception as e:                                        # noqa: BLE001
        return {"ok": False, "written": 0, "msg": "读解析行失败：%s" % e}
    if not rows:
        return {"ok": True, "written": 0}
    todo = []
    for r in rows:
        # 用户显式清空的号不再从绑定表补回来；否则「删号 → 保存」永远等于没删。
        if str(r["erp_match_status"] or "").strip().lower() == "manual_clear":
            continue
        _before = (str(r["erp_material_code"] or ""), str(r["sort_code"] or ""))
        _it = {"part_no": r["part_no"], "name": r["name"],
               "erp_material_code": _before[0], "sort_code": _before[1],
               "erp_match_status": "", "_db_sort": _before[1]}
        if not _apply_link_view(key, [_it], overwrite=False):
            continue
        _after = (str(_it.get("erp_material_code") or ""), str(_it.get("sort_code") or ""))
        if _after == _before:
            continue
        # ★ 2026-11-25（实测踩坑）：`_apply_link_view` 只保证「补到的值」，没补的字段是空串。
        #   旧实现把空串原样写回 → 产品行的 sort_code（CP001）被清成 ''、编码形同丢字段。
        #   但 sort_code 也不该由这里写：绑定表 note 里的「分类编号」是取号当时的旧值
        #   （实测把 `(2)` 的部件写成 001=通用类别，而树算出来的是 TY01=通用部件）。
        #   分类由解析行/建树口径负责，这里**只落 ERP 编码**。
        if not _after[0]:
            continue
        todo.append((int(r["seq"]), _after[0]))
    if not todo:
        return {"ok": True, "written": 0}
    written = 0
    try:
        import datetime as _dt
        _now = _dt.datetime.now()
        with m._erp_engine().begin() as c:
            for _seq, _code in todo:
                c.execute(_t(
                    "UPDATE cad_parse_parts SET "
                    "erp_material_code=CASE WHEN :code<>'' THEN :code ELSE erp_material_code END, "
                    "erp_match_status=CASE WHEN :code<>'' THEN 'approved' "
                    "ELSE erp_match_status END, updated_at=:t "
                    "WHERE pdf_name=:k AND seq=:seq"),
                    {"code": _code, "t": _now, "k": key, "seq": _seq})
                written += 1
    except Exception as e:                                        # noqa: BLE001
        return {"ok": False, "written": 0, "msg": "写回失败：%s" % e}
    if written:
        invalidate_cad_tree_cache(key)
        try:
            cache_delete("erp_review:" + key)
        except Exception:                                        # noqa: BLE001
            pass
        with _LINK_VIEW_LOCK:
            _LINK_VIEW_CACHE.pop(key, None)
        try:
            from backend.dal.biz_parse_persist import sync_parse_snapshot_from_parts as _snap
            _snap(key)
        except Exception as _se:                                  # noqa: BLE001
            print("[快照同步] reconcile 后同步跳过：%s: %s" % (type(_se).__name__, _se))
    return {"ok": True, "written": written}


def api_cad_parse_parts(pdf_name: str = "", fid: str = "",
                        limit: int = 500):
    """直查 cad_parse_parts 数据库表 — BOM 结构确认表格数据源。

    三种过滤（优先级递减）：
      1. fid=  → 单条（pdf_name|seq 格式）
      2. pdf_name= → 按文件名过滤（主场景）
      3. 都不传 → 全库（limit 兜底）
    """
    from common import master_crud as _mc
    from sqlalchemy import text as _txt

    eng = _mc.engine()
    cols = ", ".join(_CPP_COLS_READ)
    with eng.connect() as c:
        if fid and ("#" in fid or "|" in fid):
            sep = "#" if "#" in fid else "|"
            pdf, sq = fid.split(sep, 1)
            row = c.execute(_txt(f"""
                SELECT {cols} FROM cad_parse_parts
                WHERE pdf_name=:pdf AND seq=:sq
            """), {"pdf": pdf, "sq": int(sq)}).mappings().first()
            return {"ok": True, "rows": [dict(row)] if row else []}
        if pdf_name:
            rows = c.execute(_txt(f"""
                SELECT TOP {limit} {cols} FROM cad_parse_parts
                WHERE pdf_name=:pdf_name
                ORDER BY seq
            """), {"pdf_name": pdf_name}).mappings().all()
        else:
            rows = c.execute(_txt(f"""
                SELECT TOP {limit} {cols} FROM cad_parse_parts
                ORDER BY pdf_name, seq
            """)).mappings().all()
    return {"ok": True, "rows": [dict(r) for r in rows]}


def api_cad_parse_parts_create_assemblies(body: dict = None):
    """把 BOM 页「隐式部件」补建成 cad_parse_parts 的正式部件行。

    背景：隐式部件只存在于后端建树（由子行的 parent 推导），
    cad_parse_parts 里没有对应行，所以它的「类型」下拉选完后
    普通 PUT 更新会报「行不存在」，刷新即回退。
    本接口负责补建真实行；node_key 写进 extra_json，保持前端树键稳定。
    """
    import json as _json
    from common import master_crud as _mc
    from sqlalchemy import text as _txt

    body = body or {}
    rows = body.get("rows") or []
    if not rows:
        return {"ok": True, "inserted": 0, "updated": 0, "failed": 0, "errors": []}
    if len(rows) > 100:
        return {"ok": False, "inserted": 0, "updated": 0, "failed": len(rows),
                "errors": ["单次最多补建 100 个隐式部件"]}

    eng = _mc.engine()
    inserted = updated = failed = 0
    errors = []
    results = []
    _pdfs = sorted({str(r.get("pdf_name") or "").strip() for r in rows
                    if str(r.get("pdf_name") or "").strip()})
    # ★ 2026-11-24（BOM 版本管理）：补建隐式部件前先留基线。
    for _pdf in _pdfs:
        try:
            from business_logic.biz_bom_version import ensure_baseline_version as _ebv
            _ebv(_pdf, eng=eng)
        except Exception as _bve:                             # noqa: BLE001
            print("[BOM版本] 基线跳过：%s: %s" % (type(_bve).__name__, _bve))
    with eng.begin() as tx:
        for row in rows:
            pdf = str(row.get("pdf_name") or "").strip()
            nm = str(row.get("name") or "").strip()
            key = str(row.get("node_key") or row.get("part_no") or nm).strip()
            if not pdf or not nm:
                failed += 1
                errors.append("补建部件缺少 pdf_name/name")
                continue
            _parent = str(row.get("parent") or "").strip()
            _ppfx = str(row.get("product_prefix") or "").strip()
            # 幂等：重复点保存 / 网络重试时，已补建过的同名同级行直接更新类别
            _ex = tx.execute(_txt("""
                SELECT seq FROM cad_parse_parts
                WHERE pdf_name=:pdf_name AND ISNULL(name,'')=:name
                  AND ISNULL(parent,'')=:parent
                  AND ISNULL(product_prefix,'')=:product_prefix
                ORDER BY seq
            """), {"pdf_name": pdf, "name": nm, "parent": _parent,
                   "product_prefix": _ppfx}).first()
            _sort = str(row.get("sort_code") or "").strip()
            _ptype = str(row.get("part_type") or "").strip()
            if _ex:
                tx.execute(_txt("""
                    UPDATE cad_parse_parts
                    SET sort_code=:sort_code, part_type=:part_type, updated_at=GETDATE()
                    WHERE pdf_name=:pdf_name AND seq=:seq
                """), {"sort_code": _sort or None, "part_type": _ptype or None,
                       "pdf_name": pdf, "seq": int(_ex[0])})
                updated += 1
                results.append({"name": nm, "seq": int(_ex[0]), "updated": True})
                continue

            _seq = tx.execute(_txt("""
                SELECT ISNULL(MAX(seq), -1) + 1 FROM cad_parse_parts WHERE pdf_name=:pdf_name
            """), {"pdf_name": pdf}).scalar()
            _seq = int(_seq or 0)
            _ex_json = {"node_key": key}
            try:
                _ex0 = row.get("extra_json")
                if isinstance(_ex0, dict):
                    _ex_json.update(_ex0)
                elif isinstance(_ex0, str) and _ex0.strip():
                    _ex_json.update(_json.loads(_ex0) or {})
            except Exception:                                 # noqa: BLE001  # silent-by-design: extra_json 损坏按无额外字段处理，类别仍照常保存
                pass
            _ex_json["node_key"] = key
            _ex_json.setdefault("_shadow_materialized", True)
            _lvl = str(row.get("level") if row.get("level") not in (None, "") else 1)
            _qty = row.get("qty")
            _usage = row.get("usage")
            try:
                _qty = float(_qty) if _qty not in (None, "") else 1.0
            except (TypeError, ValueError):
                _qty = 1.0
            try:
                _usage = float(_usage) if _usage not in (None, "") else 1.0
            except (TypeError, ValueError):
                _usage = 1.0
            _fid = f"{pdf}#{_seq}"
            tx.execute(_txt("""
                INSERT INTO cad_parse_parts
                (pdf_name, seq, part_no, name, spec, material, part_type, qty,
                 usage, usage_unit, purchase_unit, source, make_type, level,
                 parent, product_prefix, node_type, sort_code, drawing_no,
                 net_l, net_w, net_h, net_src, extra_json, source_flag,
                 fid, updated_at)
                VALUES
                (:pdf_name, :seq, :part_no, :name, :spec, :material, :part_type, :qty,
                 :usage, :usage_unit, :purchase_unit, :source, :make_type, :level,
                 :parent, :product_prefix, 'A', :sort_code, :drawing_no,
                 :net_l, :net_w, :net_h, :net_src, :extra_json, 'manual',
                 :fid, GETDATE())
            """), {
                "pdf_name": pdf, "seq": _seq,
                "part_no": str(row.get("part_no") or nm),
                "name": nm,
                "spec": str(row.get("spec") or ""),
                "material": str(row.get("material") or ""),
                "part_type": _ptype or None,
                "qty": _qty, "usage": _usage,
                "usage_unit": str(row.get("usage_unit") or "piece"),
                "purchase_unit": str(row.get("purchase_unit") or ""),
                "source": str(row.get("source") or ""),
                "make_type": str(row.get("make_type") or "自制"),
                "level": _lvl,
                "parent": _parent,
                "product_prefix": _ppfx,
                "sort_code": _sort or None,
                "drawing_no": str(row.get("drawing_no") or ""),
                "net_l": row.get("net_l"), "net_w": row.get("net_w"),
                "net_h": row.get("net_h"),
                "net_src": str(row.get("net_src") or ""),
                "extra_json": _json.dumps(_ex_json, ensure_ascii=False),
                "fid": _fid,
            })
            inserted += 1
            results.append({"name": nm, "seq": _seq, "fid": _fid, "inserted": True})

    if inserted or updated:
        try:
            from business_logic.biz_bom_version import record_bom_version as _record_bv
            for _pdf in _pdfs:
                _record_bv(_pdf, source="manual", note="BOM 表格保存（补建隐式部件）",
                           eng=eng)
        except Exception as _bve:                             # noqa: BLE001
            print("[BOM版本] 记录跳过：%s: %s" % (type(_bve).__name__, _bve))
    return {"ok": failed == 0, "inserted": inserted, "updated": updated,
            "failed": failed, "errors": errors[:10], "rows": results}


def api_cad_parse_parts_update(body: dict = None):
    """批量更新 cad_parse_parts —— BOM 结构确认表格改完写库。

    body = {"rows": [{"fid": "pdf_name|seq", "col1": val1, ...}, ...]}
    每次提交最多 200 行，每行最多 15 列修改（安全闸，避免一次炸库）。
    """
    from common import master_crud as _mc
    from sqlalchemy import text as _txt

    body = body or {}
    rows = body.get("rows") or []
    if not rows:
        return {"ok": True, "updated": 0}

    # 安全闸
    if len(rows) > 200:
        return {"ok": False, "msg": f"单次最多 200 行，收到 {len(rows)}"}

    eng = _mc.engine()
    ok = fail = 0
    errors = []

    # ★ 2026-11-11 代码审查：改「按 SQL 分组 + executemany」批量回写。
    #   旧写法每行一条 UPDATE = N 次往返（界面批量改一次分类就是 200 次）。
    #   同一批编辑通常只改同一组列，分组后往往只剩 1~2 条语句。
    #   事务语义不变（整批一次提交）；错误粒度用一次预查询保住「行不存在」判定。
    _groups = {}          # sql -> [params, ...]
    _keys = []            # [(pdf_name, seq), ...] 用于存在性预查
    _code_sync = []       # [(pdf_name, seq, code), ...] 改了 ERP 编号要同步 bom_tree
    for row in rows:
        fid = str(row.get("fid") or "")
        # ★ 兼容两种分隔符：cad_parse_parts 存 #，历史/旧代码用 |
        sep = None
        if "#" in fid: sep = "#"
        elif "|" in fid: sep = "|"
        if not sep:
            errors.append(f"fid 格式错: {fid}")
            fail += 1
            continue
        pdf, sq = fid.split(sep, 1)
        try:
            sq = int(sq)
        except ValueError:
            errors.append(f"seq 非数字: {fid}")
            fail += 1
            continue

        sets = []
        params = {"pdf_name": pdf, "seq": sq}
        for col in _CPP_COLS_WRITE:
            if col in row:
                val = row[col]
                # 清洗：None / 空字符串 / 数字
                if val is None or val == "":
                    params[col] = None
                elif isinstance(val, bool):
                    params[col] = "1" if val else "0"
                elif isinstance(val, (int, float)):
                    params[col] = float(val)
                else:
                    params[col] = str(val)
                sets.append(f"{col}=:{col}")

        if not sets:
            ok += 1  # 没改任何列也算"成功"
            continue

        if "erp_material_code" in row:
            _code_sync.append((pdf, sq, params.get("erp_material_code")))

        sets.append("updated_at=GETDATE()")
        sql = f"UPDATE cad_parse_parts SET {', '.join(sets)} WHERE pdf_name=:pdf_name AND seq=:seq"
        _groups.setdefault(sql, []).append(params)
        _keys.append((pdf, sq))

    _pdfs = sorted({p for p, _ in _keys})
    # ★ 2026-11-24（BOM 版本管理）：先记库内旧状态基线，再执行 UPDATE；
    #   否则第一次启用版本功能时旧版本会被新内容直接盖掉，无法对比。
    for _pdf in _pdfs:
        try:
            from business_logic.biz_bom_version import ensure_baseline_version as _ebv
            _ebv(_pdf, eng=eng)
        except Exception as _bve:                             # noqa: BLE001
            print("[BOM版本] 基线跳过：%s: %s" % (type(_bve).__name__, _bve))

    if _groups:
        # 一次预查询判定哪些 (pdf_name, seq) 真的存在（保住原「fid=xxx 行不存在」报错）
        _existing = set()
        if _keys:
            # SQL Server 元组 IN 不够通用 → 按 pdf_name 分组查回所有 seq
            _pdfs = sorted({p for p, _ in _keys})
            _ph2 = ",".join(f":pdf{i}" for i in range(len(_pdfs)))
            _prm2 = {f"pdf{i}": p for i, p in enumerate(_pdfs)}
            with eng.connect() as _qconn:
                for _r in _qconn.execute(
                        _txt(f"SELECT pdf_name, seq FROM cad_parse_parts WHERE pdf_name IN ({_ph2})"),
                        _prm2):
                    _existing.add((_r[0], _r[1]))
        # ★ 2026-11-19 审查修复（P1「已保存 N 行」是假成功）：
        #   旧写法把**所有** UPDATE 组塞进同一个 eng.begin()：任一组失败（列超长、
        #   触发器拒绝、类型不合）→ **整批回滚**，而先前那几组已经 ok += len(_good)
        #   记成成功 → 前端弹「✅ 已保存 120 行（5 行失败）」，紧接着 openBom 回读库，
        #   用户看到「一行都没改」，且 errors 只在 ok=false 时才显示 → 无从追查。
        #   改成**每组一个事务**：失败的组自己回滚，成功的组确实落库，
        #   回传的 updated/failed 与库里真实结果一致。每组都是同列集的单行 UPDATE 批量，
        #   组与组之间没有「必须同生共死」的一致性要求（缺的是同一件事：说真话）。
        for sql, params_list in _groups.items():
            # 拆出「行不存在」的，不让它们混进 executemany（否则 rowcount 对不上）
            _good, _bad = [], []
            for p in params_list:
                (_good if (p["pdf_name"], p["seq"]) in _existing else _bad).append(p)
            for p in _bad:
                fail += 1
                errors.append(f"fid={p['pdf_name']}#{p['seq']} 行不存在")
            if not _good:
                continue
            try:
                with eng.begin() as tx:
                    tx.execute(_txt(sql), _good)
                ok += len(_good)          # 提交完成之后才计数，不再「先记账后回滚」
            except Exception as e:                              # noqa: BLE001
                fail += len(_good)
                errors.append(f"批量更新失败({len(_good)}行): {str(e)[:80]}")

    resp = {"ok": True, "updated": ok, "failed": fail,
            "errors": errors[:10]}  # 最多回传 10 条错误
    # ★ 2026-11-27（用户实报「产品 ERP 编号改成 test1，推订单 BOM 还是旧号」）：
    #   行编辑只写 cad_parse_parts，而订单 BOM 的 FgItem.fGoodsCode / PtItem.fgoodscode
    #   第一优先读 bom_tree.erp_code；且两表 seq 口径不同（cad 的 0 是产品行，
    #   树的 1 才是产品行），所以按 part_no（空则 name）定位再回写。
    if ok and _code_sync:
        try:
            _synced = 0
            with eng.begin() as _tx:
                for _p, _sq, _code in _code_sync:
                    _row = _tx.execute(_txt(
                        "SELECT name, part_no FROM cad_parse_parts "
                        "WHERE pdf_name=:p AND seq=:s"), {"p": _p, "s": _sq}).first()
                    if not _row:
                        continue
                    _name = str(_row[0] or "").strip()
                    _pn = str(_row[1] or "").strip()
                    if _pn:
                        _cond, _v = "part_no=:v", _pn
                    elif _name:
                        _cond, _v = "name=:v", _name
                    else:
                        continue
                    _synced += (_tx.execute(_txt(
                        "UPDATE bom_tree SET erp_code=:c WHERE pdf_name=:p AND " + _cond
                    ), {"c": _code, "p": _p, "v": _v}).rowcount or 0)
            resp["tree_code_synced"] = _synced
        except Exception as _se:                                 # noqa: BLE001
            print("[ERP编号] bom_tree 同步跳过：%s: %s" % (type(_se).__name__, _se))
    # ★ 2026-11-23 用户口径「材料只能取物料库尺寸」：保存后立刻把本批图纸的
    #   材料行净尺寸按物料库重算，忽略前端传来的宿主尺寸/手工值；自制件不动。
    if ok:
        try:
            from business_logic.biz_material_dims import recompute_bom_material_dims as _recalc
            _touched_pdfs = sorted({p for p, _ in _keys})
            if _touched_pdfs:
                resp["material_dims"] = _recalc(pdf_names=_touched_pdfs)
        except Exception as _e:                                 # noqa: BLE001
            resp["material_dims"] = {"ok": False, "message":
                                     "材料净尺寸重算失败：%s: %s" % (type(_e).__name__, str(_e)[:120])}
    # ★ 2026-11-19（第二轮审查·P2）：明细改完顺手把 drawing_master 的两个计数快照刷成
    #   同一口径（按 cad_parse_parts 现算）。旧实现只有「解析保存」会写这两列，界面改明细
    #   从来不刷 → 「基础数据 → 图纸」里的部件/外购材料与 BOM 表长期不一致。
    #   刷新失败不回滚已保存的明细，也不改本接口的成败口径（明细才是主体）。
    if ok:
        try:
            from backend.dal.biz_parse_persist import db_refresh_drawing_counts as _refresh_cnt
            _touched = sorted({p for p, _ in _keys})
            if _touched:
                _c = _refresh_cnt(_touched, eng=eng)
                if _c:
                    resp["counts"] = {k: {"asm_count": v[0], "buy_count": v[1]}
                                      for k, v in _c.items()}
        except Exception as _ce:  # silent-by-design: 计数快照刷新失败不能让已提交的明细回滚，下次保存/解析会再刷
            print("[提示] drawing_master 计数刷新跳过：%s: %s" % (type(_ce).__name__, _ce))
    # ★ 2026-11-30：批量明细更新同样只写 cad_parse_parts；统一收口到快照，
    #   否则 parts_json / bom_tree 会和表里刚改的编码、分类、工序脱节。
    if ok:
        try:
            from backend.dal.biz_parse_persist import sync_parse_snapshot_from_parts as _snap
            _snaps = {}
            for _pdf in sorted({p for p, _ in _keys}):
                _snaps[_pdf] = _snap(_pdf)
            resp["snapshot_sync"] = _snaps
        except Exception as _se:                                  # noqa: BLE001
            resp["snapshot_sync"] = {"ok": False, "msg": str(_se)}
    # ★ 2026-11-24（BOM 版本管理）：人工保存后按 cad_parse_parts 记一版。
    #   放在材料净尺寸重算 / 计数刷新之后，保证版本快照就是本次最终落库形态。
    if ok and _pdfs:
        try:
            from business_logic.biz_bom_version import record_bom_version as _record_bv
            for _pdf in _pdfs:
                _vr = _record_bv(_pdf, source="manual",
                                 note="BOM 表格保存（人工修订）", eng=eng)
                if _vr.get("created"):
                    resp.setdefault("versions", []).append(
                        {"pdf_name": _pdf, "version_no": _vr.get("version_no")})
        except Exception as _bve:                             # noqa: BLE001
            print("[BOM版本] 记录跳过：%s: %s" % (type(_bve).__name__, _bve))
    return resp

# —— 辅助：列出所有 pdf_name（给前端文件选择下拉用）——
def api_cad_parse_parts_files():
    """返回 cad_parse_parts 里所有 pdf_name + 每行数量 —— 前端文件选择下拉。"""
    from common import master_crud as _mc
    from sqlalchemy import text as _txt

    eng = _mc.engine()
    with eng.connect() as c:
        rows = c.execute(_txt("""
            SELECT pdf_name, COUNT(*) AS cnt,
                   MAX(updated_at) AS last_update
            FROM cad_parse_parts
            GROUP BY pdf_name
            ORDER BY MAX(updated_at) DESC
        """)).mappings().all()
    return {"ok": True, "files": [
        {"pdf_name": r["pdf_name"], "row_count": r["cnt"],
         "last_update": str(r["last_update"]) if r["last_update"] else ""}
        for r in rows]}


# AI 补缺口最容易臆造的五金/辅料叫法（这些件在板式家具图上通常只画符号或干脆不画，
# 模型就会凭「常规做法」补出来）。只在「无编号 + 无数量 + 无规格」时作为剔除依据。
_AI_HW_WORDS = (
    "连接件", "三合一", "螺母", "螺栓", "螺丝", "螺钉", "自攻", "膨胀", "钉",
    "铰链", "合页", "层板托", "托架", "卡扣", "拉手", "滑轨", "导轨", "垫片",
    "支撑", "调节脚", "脚垫", "挂件", "胶", "封边条", "三节轨", "弹跳",
)


def is_derived_material_row(row):
    """是否为「派生材料行」（基材/封边条/油漆…由板件派生，不是独立采购件）。

    ★ 2026-11-25（用户实报「部件我补过 ERP 编号了，又重复补充」）：派生材料行的
      统计口径历史上在四处各写一份（_kind / _flags_for / gap 字段 / enrich），
      宽严还不一致。现在缺口判定收敛到 business_logic.biz_row_gap，
      本函数仍作为 web_api 内识别派生材料行的唯一口径。
    """
    if not isinstance(row, dict):
        return False
    return (str(row.get("category") or "").strip() == "材料"
            or row.get("_selfmat") is True
            or str(row.get("kind") or "").strip() in ("mat", "material"))


def ai_row_drop_reason(row):
    """读时判定「AI 补缺口臆造、图面无任何依据的行」→ 返回原因串；None 表示保留。

    ★ 2026-11-23（用户实报「柜体…那里有层板托和三合一，图纸都没有对应信息，
      怎么产生的数据」）：模型在 ③ 补缺口阶段会凭常识补图上根本没画的件 ——
      实测「圆弧切角柜_三视图_1比1」的图面文字 88 条只有 MB-01~MB-07 + 明细表
      （圆弧顶板/左右侧板/中隔板/层板/背板/门板），没有任何「三合一连接件」
      「层板托」「柜体」字样，但 parts 里多出两行：
        · 三合一连接件：_src=ai、confidence 0.5、remark「板式家具常规连接」、
          evidence 空，issues 自带 low_confidence + missing_evidence；
        · 层板托：_src=ai、confidence 0.6、remark「MB-05 层板需支撑」、
          evidence 只写「MB-05 层板」（指的是那块层板，不是这个托）。
      这两行还各自带出一个空壳父级（柜体 / 门板组件），BOM 树上就多出两个
      既无子件又无尺寸的「隐式」节点。

    口径（用户：「图纸上没有的数字不许进 BOM」）：AI 行同时满足
      ① 图面没给编号（raw.code 空）、② 图面没给数量（raw.qty 空）、
      ③ 图面没给规格（raw.spec 空）、④ 名字是五金/辅料类或置信度低且无证据
    → 判为臆造行，BOM 展示剔除（库内保留，页顶「AI 推断 N 行」仍可复核）。
    纯函数、零 I/O，供 api_cad_parse_parts_tree 复用并单测。
    """
    if not isinstance(row, dict):
        return None
    ex = row.get("_ex") if isinstance(row.get("_ex"), dict) else {}
    if str(ex.get("_src") or "").strip() != "ai":
        return None
    _inner = ex.get("extra_json") if isinstance(ex.get("extra_json"), dict) else {}
    raw = ((_inner.get("cad_bom") or {}).get("raw") or {}) if _inner else {}
    if not isinstance(raw, dict):
        raw = {}
    if str(raw.get("code") or raw.get("part_no") or "").strip():
        return None                       # 图面/明细表给了编号 → 是真件
    # ★ 2026-11-25（用户实报「五金脚和拉手也消失了」）：已挂物料主数据的行**不是凭空臆造**。
    #   实测「拉手」行：AI 从主视图门缝矩形框识别（evidence 有、qty 空），但物料库已按名称
    #   对上 ERP 编码 099000001 —— 隐藏它等于把已经对上的五金从 BOM 里删掉。判定口径：
    #   只要行上有 `erp_material_code` 或 `material`（主数据绑定），就不算「图面无依据」。
    if (str(row.get("erp_material_code") or "").strip()
            or str(row.get("material") or "").strip()):
        return None
    _q = raw.get("qty")
    if _q not in (None, "", 0, "0"):
        return None                       # 图面给了数量 → 是真件
    if str(raw.get("spec") or "").strip():
        return None                       # 图面给了规格 → 是真件
    nm = str(row.get("name") or "").strip()
    ev = str(raw.get("evidence") or "").strip()
    _conf = ex.get("confidence")
    try:
        _cf = float(_conf)
    except (TypeError, ValueError):
        _cf = None
    _low = _cf is None or _cf < 0.6
    if any(w in nm for w in _AI_HW_WORDS):
        return "ai_phantom_hardware（图上无该件文字/编号/数量）"
    if _low and not ev:
        return "ai_no_evidence（模型低置信且无图面依据）"
    return None


def mat_row_drop_reason(host_row, is_prod_host=False):
    """读时判定「派生材料行是否为假行应剔除」，返回原因串；None 表示保留。

    纯函数、零 I/O，供 api_cad_parse_parts_tree 复用并单测。口径：
      · 宿主是产品总装行 → 剔除（product_host）；
      · 找不到宿主 → 保留（不动展示）；
      · 宿主 qty<=0 且**无声明材质** → 剔除（zero_qty_no_material）；
      · 宿主 qty<=0 但有声明材质 → **保留**（2026-11-21 抽屉面板修复）；
      · 宿主规格全 0/全空且无声明材质、无净尺寸 → 剔除（zero_spec_no_material）。
    """
    if is_prod_host:
        return "product_host"
    if not host_row:
        return None
    hmat = str(host_row.get("material") or host_row.get("_declared_material") or "").strip()
    try:
        hq = float(host_row.get("qty"))
    except (TypeError, ValueError):            # silent-by-design: 数量非数字按未知处理，不冒充 0
        hq = None
    if hq is not None and hq <= 0 and not hmat:
        return "zero_qty_no_material"
    hspec = str(host_row.get("spec") or "").strip()
    hnums = re.findall(r"\d+(?:\.\d+)?", hspec)
    h_all_zero = bool(hnums) and all(float(n) <= 0 for n in hnums)
    h_no_geom = (not hspec
                 and host_row.get("net_l") in (None, "", 0)
                 and host_row.get("net_w") in (None, "", 0)
                 and host_row.get("net_h") in (None, "", 0))
    if not hmat and (h_all_zero or h_no_geom):
        return "zero_spec_no_material"
    return None


def api_bom_preview_tree(body: dict = None):
    """编辑中的临时 BOM 结构预览。

    前端新增/删除/改父级后，把当前 rows 发来；后端 `build_tree` 重建并补齐展示字段，
    前端只接收结果渲染。正常页面加载仍走 `api_cad_parse_parts_tree` 的库内视图。
    """
    b = body if isinstance(body, dict) else {}
    parts = b.get("parts") or b.get("rows") or []
    assemblies = b.get("assemblies") or []
    if not isinstance(parts, list) or not isinstance(assemblies, list):
        raise HTTPException(400, "parts/assemblies 必须是数组")
    try:
        from backend.bom_tree import build_tree as _bt, decorate_bom_tree as _dbt
        _pp = b.get("proc_prices") or {}
        _tree = _bt(parts, assemblies,
                    product_name=str(b.get("product_name") or ""),
                    project_name=str(b.get("pdf_name") or b.get("key") or ""),
                    derive="auto")
        _tree = _dbt(_tree, parts, _pp)
        return {"ok": True, "tree": _tree}
    except Exception as e:                                    # noqa: BLE001
        _api_log.exception("[bom/preview-tree] 预览建树失败")
        raise HTTPException(500, "预览建树失败：%s: %s" % (type(e).__name__, e))


def api_bom_diff(body: dict = None):
    """BOM 保存前差异清单：前端只传编辑前后 rows，逐字段比较由后端完成。"""
    b = body if isinstance(body, dict) else {}
    base = b.get("base") or b.get("parts0") or []
    cur = b.get("cur") or b.get("parts") or []
    if not isinstance(base, list) or not isinstance(cur, list):
        raise HTTPException(400, "base/cur 必须是数组")
    try:
        from backend.bom_tree import diff_bom_rows as _diff
        fields = b.get("fields")
        return {"ok": True, "diff": _diff(base, cur, fields=fields)}
    except Exception as e:                                    # noqa: BLE001
        _api_log.exception("[bom/diff] 计算差异失败")
        raise HTTPException(500, "计算差异失败：%s: %s" % (type(e).__name__, e))


def api_bom_versions(pdf_name: str = ""):
    """BOM 版本列表（同一 pdf_name 的每次保存快照，最新在前）。"""
    if not pdf_name:
        return {"ok": False, "msg": "必须传 pdf_name", "versions": []}
    try:
        from business_logic.biz_bom_version import list_versions
        return list_versions(pdf_name, ensure_baseline=True)
    except Exception as e:                                    # noqa: BLE001
        _api_log.exception("[bom/versions] 读取版本失败")
        return {"ok": False, "msg": "读取版本失败：%s: %s"
                % (type(e).__name__, str(e)[:120]), "versions": []}


def api_bom_version_diff(pdf_name: str = "", a: int = 0, b: int = 0):
    """同一文件两个 BOM 版本的差异（A→B，逐字段旧值/新值）。"""
    if not pdf_name:
        return {"ok": False, "msg": "必须传 pdf_name"}
    if not a or not b:
        return {"ok": False, "msg": "必须传 a / b 两个版本号"}
    try:
        from business_logic.biz_bom_version import diff_versions
        return diff_versions(pdf_name, int(a), int(b))
    except Exception as e:                                    # noqa: BLE001
        _api_log.exception("[bom/version-diff] 计算版本差异失败")
        return {"ok": False, "msg": "计算版本差异失败：%s: %s"
                % (type(e).__name__, str(e)[:120])}


def _apply_proc_rules_rows(raw, assemblies=None, tag="cad_parse_parts/tree"):
    """工序唯一真源（内存补显）：人工保存 `procs_manual` 优先，其余按 craft_rules 重算。

    ★ 2026-12-03：从 BOM 树接口原样抽出，BOR 候选（`biz_erp_push.bor_candidates`）
      必须走同一套规则 —— 否则 BOR 拿到的节点没有工序，整棵 BOR 会回退到全图投料制程
      （用户实报「BOR 数据有问题，65 个父阶全是包装工段」）。
      只改传入的行，不写库：读接口每次打开不能重写 processes_json（见下方 2026-11-28 注释）。
    """
    _pt_before, _manual_proc = {}, {}
    try:
        import json as _json
        for _r in (raw or []):
            _seq0 = _r.get("seq")
            _ex0 = _r.get("extra_json")
            if isinstance(_ex0, str):
                try:
                    _ex0 = _json.loads(_ex0) if _ex0.strip() else {}
                except Exception:                  # noqa: BLE001
                    _ex0 = {}
            # 人工保存的工序优先：标记在 extra_json 顶层，或被旧代码嵌进 extra_json.extra_json
            _manual_pm = False
            if isinstance(_ex0, dict):
                _cands = [_ex0]
                if isinstance(_ex0.get("extra_json"), dict):
                    _cands.append(_ex0["extra_json"])
                _manual_pm = any(bool((_c or {}).get("procs_manual"))
                                 or str((_c or {}).get("process_basis") or "") == "人工编辑"
                                 for _c in _cands)
            if _manual_pm:
                # 直查 cad_parse_parts 只有 processes_json，必须从 JSON 还原
                _pj0 = _r.get("processes_json")
                try:
                    _names_pj = (json.loads(_pj0) if isinstance(_pj0, str) and _pj0.strip()
                                 else list(_pj0 or []))
                except Exception:                  # noqa: BLE001
                    _names_pj = []
                if not isinstance(_names_pj, list):
                    _names_pj = []
                _names0 = list(_r.get("processes") or _names_pj or [])
                _procs0 = list(_r.get("procs") or [])
                if not _procs0:
                    _procs0 = [{"name": str(_n).strip(), "times": 1}
                               for _n in _names0 if str(_n).strip()]
                _manual_proc[_seq0] = (_names0, _procs0)
            else:
                _pt_before[_seq0] = _json.dumps(_r.get("processes") or [], ensure_ascii=False)
                _r["processes"] = []
                _r["procs"] = []
        from business_logic.biz_process_routing import _apply_process_rules as _apr
        _apr(raw, (assemblies or []), log=[], config=None)
        for _r in (raw or []):
            _seq1 = _r.get("seq")
            if _seq1 in _manual_proc:
                _names0, _procs0 = _manual_proc[_seq1]
                _r["processes"] = _names0
                _r["procs"] = _procs0
                _r["processes_json"] = json.dumps(_names0, ensure_ascii=False)
                _r["process_basis"] = "人工编辑"
                _r["_process_rule_filled"] = False
                continue
            _after = _json.dumps(_r.get("processes") or [], ensure_ascii=False)
            _r["processes_json"] = _after
            _r["_process_rule_filled"] = bool(_after != _pt_before.get(_seq1))
        _changed = [_r for _r in (raw or []) if _r.get("_process_rule_filled")]
        if _changed:
            _api_log.debug("[%s] 规则补显工序 %d 行（不写库）", tag, len(_changed))
    except Exception as _pre:                                  # noqa: BLE001
        _api_log.warning("[%s] 统一规则补工序失败（不影响页面）：%r", tag, _pre)


def api_cad_parse_parts_tree(pdf_name: str = ""):
    """★ cad_parse_parts 直查 + 组装树 —— BOM 结构确认表格数据源（替代 /api/record/{key}）。

    后端直接 SELECT cad_parse_parts 表（按 pdf_name 过滤），把每行转成 curParts 兼容结构：
      · kind 推断（product/part/mat/asm）
      · level/parent/children 组装层级
      · 返回与 /api/record/{key} 完全兼容的字段结构（r.parts, r.tree, r.assemblies 等）
    前端 openBom 拿到后，renderBomGrid / buildBomTree / BOM 导出 全部不用改。

    只有一个过滤参数：pdf_name（文件名）。
    """
    from common import master_crud as _mc
    from sqlalchemy import text as _txt
    from business_logic import biz_tree_snapshot as _tsnap

    if not pdf_name:
        return {"ok": False, "msg": "必须传 pdf_name 过滤"}

    eng = _mc.engine()

    # ★ 2026-11-24（用户实报「读取数据太久了」）：本接口每次 GET 都要重建
    #   parts/tree + 缺口/工序价目/分类清单，首次冷态实测 1.5~3s；同一张图纸在
    #   没有改数据时反复打开是纯浪费。按「部件表行数 + 部件 updated_at +
    #   解析记录 updated_at + bom_view 体积」做签名，命中直接回上次响应；
    #   保存/重解析会更新 updated_at，签名变即自动失效。
    _tree_cache_key = "cad_tree_v33:" + pdf_name
    _tree_sig = ""
    # ★ 2026-11-29（用户实报「图纸预览消失看不到了」）：
    #   images/images_info 是 _record_images 现场扫盘算出来的，但原缓存签名只看
    #   cad_parse_parts/cad_parse_result 的 updated_at；帧图后补、目录被清理时
    #   数据库没变，缓存仍返回旧的空 images，界面就一直「尚未选择图纸」。
    #   这里把现场图片清单也纳入签名，图片增删/改名会立刻让树缓存失效；
    #   _pre_imgs 同时供后面组装响应复用，避免同一请求扫两遍盘。
    _pre_imgs = None
    _img_sig = ""
    try:
        _pre_imgs = _record_images(pdf_name)
        _img_sig = hashlib.md5(
            json.dumps(_pre_imgs, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
    except Exception as _ie:                                    # noqa: BLE001
        print("[cad_parse_parts/tree] 预览图签名计算失败（不影响主流程）：%r" % (_ie,))
    # ★ 2026-11-30：订单号是 drawing_master 的独立状态，不在 parts/record 的
    # updated_at 里；不纳入签名时「改了订单号仍命中旧树缓存」。
    _ono_db = ""
    try:
        _ono_db = str(m.load_drawing_order_no(pdf_name) or "").strip()
    except Exception as _oe:                                    # noqa: BLE001
        print("[cad_parse_parts/tree] 订单号签名读取失败（不影响主流程）：%r" % (_oe,))
    # ★ 2026-11-30：规则里的「制程名称」可修改；文件 mtime/size 必须进树签名，
    #   否则保存规则后仍命中 1800s 旧树缓存，页面一直显示旧制程。
    _rules_sig = ""
    try:
        from business_logic import bom_rules as _br
        _rfile = getattr(_br, "_RULES_FILE", "")
        if _rfile and os.path.exists(_rfile):
            _rules_sig = "%s:%s" % (os.path.getmtime(_rfile), os.path.getsize(_rfile))
    except Exception:                                          # noqa: BLE001
        _rules_sig = ""
    try:
        with eng.connect() as _cc:
            _p = _cc.execute(_txt(
                "SELECT COUNT(*) AS n, "
                "CONVERT(varchar(33), MAX(updated_at), 126) AS t "
                "FROM cad_parse_parts WHERE pdf_name=:k"),
                {"k": pdf_name}).mappings().first()
            _r = _cc.execute(_txt(
                "SELECT TOP 1 CONVERT(varchar(33), updated_at, 126) AS t, "
                "DATALENGTH(bom_view_json) AS bl, DATALENGTH(parts_json) AS pl, "
                "DATALENGTH(assemblies_json) AS al "
                "FROM cad_parse_result WHERE pdf_name=:k "
                "ORDER BY updated_at DESC"),
                {"k": pdf_name}).mappings().first()
            _tree_sig = "%s|%s|%s|%s|%s|%s|%s|%s|%s|v39-codes" % (
                (_p or {}).get("n", 0), (_p or {}).get("t", ""),
                (_r or {}).get("t", ""), (_r or {}).get("bl", 0),
                (_r or {}).get("pl", 0), (_r or {}).get("al", 0),
                _img_sig, _ono_db, _rules_sig)
        _hit = cache_get(_tree_cache_key)
        # ★ 2026-11-27（P3）：TTL 120s → 600s → 1800s。缓存键已含 cad_parse_parts 的
        #   行数/MAX(updated_at)、图纸/记录版本与图片清单；数据真的变了 sig 会变，不靠 TTL 兜底；
        #   工序规则/保存/重解析都显式删过 cad_tree_*:*，TTL 只兜「Redis 重启/失效」。
        if _hit and _hit[0] == _tree_sig and (time.time() - float(_hit[1] or 0)) < 1800:
            return _hit[2]
        # ★ 2026-12-02（用户口径「树形 BOM 就是已有数据在数据库，本来就没必要重建」）：
        #   内存/Redis 未命中时先看库内快照。服务重启、Redis 清空、换机部署后，
        #   第一次打开也只是一次查询，不再整棵树重算（跨机重算十几秒 → 前端超时）。
        #   签名一致才回，过期数据一律走重算，不会拿旧树糊弄。
        _snap = _tsnap.load(pdf_name, _tree_sig)
        if _snap is not None:
            try:
                cache_set(_tree_cache_key, _tree_sig, time.time(), _snap, ttl=1800)
            except Exception:                                  # noqa: BLE001
                pass
            return _snap
    except Exception as _ce:                                    # noqa: BLE001
        _tree_sig = ""                                          # 缓存不可用不影响主流程
        print("[cad_parse_parts/tree] 缓存读取失败（不影响读取）：%r" % (_ce,))

    with eng.connect() as c:
        rows = c.execute(_txt(f"""
            SELECT {', '.join(_CPP_COLS_READ)}
            FROM cad_parse_parts WHERE pdf_name=:pdf_name
            ORDER BY ISNULL(level, 9999), level, parent, seq
        """), {"pdf_name": pdf_name}).mappings().all()

    raw = [dict(r) for r in rows]
    # ★ 2026-11-28（用户实报「手工新增的部件保存后看不到」）：
    #   cad_parse_parts 只存叶子/材料行，装配本体只存在于 cad_parse_result.assemblies_json。
    #   刚点「+ 新增部件」造出来的行（_manual_added）还没挂子件，下面
    #   mark_structural_assemblies 判「有没有子行 parent 指向它」必然落空 → 不标 asm
    #   → 整行不进树 → 用户保存后看不到自己刚加的那一行（材料行是 parts 行才有幸免）。
    #   这里把带 _manual_added 的装配行补成 asm 行参与建树/展示；字段模板取本文件已有的
    #   一行（键集齐全，避免后续 _mk_node 直接取键时 KeyError）。
    _manual_asms = []
    _rec_pname = ""
    _rec_pno = ""
    _root_meta = None
    _pj_rows = []
    try:
        with eng.connect() as _ca:
            _arow = _ca.execute(_txt(
                "SELECT TOP 1 product_name, product_no, assemblies_json, parts_json, requirements_json "
                "FROM cad_parse_result "
                "WHERE pdf_name=:k ORDER BY updated_at DESC"), {"k": pdf_name}).fetchone()
            if _arow:
                _rec_pname = str(_arow[0] or "").strip()
                _rec_pno = str(_arow[1] or "").strip()
                _alist = json.loads((_arow[2] if _arow else None) or "[]")
                _pj_rows = json.loads((_arow[3] if _arow else None) or "[]")
                _req = json.loads((_arow[4] if _arow else None) or "{}")
                _root_meta = next(
                    (a for a in _alist if isinstance(a, dict)
                     and not a.get("parent_code")
                     and (a.get("_synthetic_root")
                          or str(a.get("name") or "").strip() == _rec_pname)),
                    None)
            else:
                _alist = []
                _req = {}
    except Exception as _ae:                                  # noqa: BLE001  # silent-by-design: 装配清单读不到不影响既有树
        _alist = []
        _pj_rows = []
        _req = {}
        print("[cad_parse_parts/tree] 装配清单读取跳过：%r" % (_ae,))
    _pm0 = (_req or {}).get("product_meta") or {}
    _exist_keys = {str(r.get("node_key") or r.get("part_no") or "").strip() for r in raw}
    # parts_json 里保留了保存时的显式 parent/parent_key；cad_parse_parts 的 parent 列
    # 是后来由层级计算写的（历史版本会把它抹空）。人工行只在这两个来源都为空时才判根。
    _pj_by_key = {}
    for _pj in (_pj_rows or []):
        if not isinstance(_pj, dict):
            continue
        for _pk in (str(_pj.get("node_key") or "").strip(),
                    str(_pj.get("part_no") or "").strip(),
                    str(_pj.get("name") or "").strip()):
            if _pk:
                _pj_by_key.setdefault(_pk, _pj)
    # ★ 2026-11-28：除了 _manual_added 的空部件，人工材料行的 _host_key /
    #   parent_key 还可能在引用一个**没有 _manual_added 标记**的部件（历史行、
    #   模板生成的部件）。只把 _manual_added 补进树，那个宿主节点仍然不存在，
    #   材料行就挂不上去。这里把「被 raw 行显式引用为宿主」的装配也一并补入。
    _referenced_host_keys = set()
    for _r0 in raw:
        try:
            _ex0 = json.loads(_r0.get("extra_json") or "{}")
        except Exception:                                    # noqa: BLE001
            _ex0 = {}
        if isinstance(_ex0, dict):
            for _hk in ("_host_key", "parent_key"):
                _hv = str(_ex0.get(_hk) or "").strip()
                if _hv:
                    _referenced_host_keys.add(_hv)
    _tpl = dict(rows[0]) if rows else {}
    for _a in _alist:
        if not isinstance(_a, dict):
            continue
        _ak = str(_a.get("node_key") or _a.get("part_no") or _a.get("code") or "").strip()
        if not _ak or _ak in _exist_keys:
            continue
        _akeys = {_ak, str(_a.get("part_no") or "").strip(),
                  str(_a.get("code") or "").strip()}
        if not (_a.get("_manual_added") or (_akeys & _referenced_host_keys)):
            continue
        _r = dict(_tpl)
        _r.update({
            "kind": "asm", "node_key": _ak,
            "part_no": str(_a.get("part_no") or _a.get("code") or _ak),
            "name": str(_a.get("name") or ""), "spec": str(_a.get("spec") or ""),
            "parent": str(_a.get("parent") or ""),
            "parent_key": str(_a.get("parent_key") or ""),
            "level": str(_a.get("level") or 1),
            "product_prefix": str(_a.get("product_prefix") or ""),
            "qty": _a.get("qty") if _a.get("qty") not in (None, "") else 1,
            "usage": _a.get("usage"), "usage_unit": str(_a.get("usage_unit") or "piece"),
            "make_type": str(_a.get("make_type") or "自制"), "category": "部件",
            "material": str(_a.get("material") or ""), "sort_code": "",
            "proc_code": "", "fid": "", "seq": 9999, "processes_json": "[]",
            # extra_json 绝不能沿用模板行（那是产品行的 extra，带产品自己的 node_key）：
            # 下面 for r in raw 会用 extra_json 重建 _ex，再据此定 node_key / 是否材料行。
            "extra_json": "{}",
            "_ex": {}, "_manual_added": bool(_a.get("_manual_added")),
        })
        # 只记录、不塞进 raw：装配本体从不入 cad_parse_parts，混进 raw 会同时污染
        # 下发的 parts 与节点身份（raw 行要过 _kind / node_key 归一那一套，装配行不该走）。
        # 真正挂进树的位置在下面 prod["roots"] 组装之后。
        _manual_asms.append(_r)
        _exist_keys.add(_ak)
    if _manual_asms:
        print("[cad_parse_parts/tree] 补入人工新增部件 %d 行：%s"
              % (len(_manual_asms), "、".join(str(x.get("name")) for x in _manual_asms)), flush=True)
    if not raw:
        return {"ok": True, "pdf_name": pdf_name,
                "product_name": pdf_name,
                "parts": [], "assemblies": [],
                "tree": {"name": pdf_name, "level": 0,
                         "bom_template_code": "", "bom_template_name": "",
                         "children": []},
                "curProducts": [], "stats": {"parts": 0, "assemblies": 0, "gaps": 0},
                "summary": {"self": 0, "buy": 0, "gaps": 0, "gap_rows": 0,
                            "missing_price": 0, "missing_erp": 0, "gap_total": 0,
                            "parts": 0, "assemblies": 0, "materials": 0,
                            "products": 0, "total": 0},
                "source": "cad_parse_parts直查"}

    # —— 字段清洗：字符串化 None / 转数字 ——
    # ★ 2026-11-11 代码审查：这里原有一份本地 `_num`（严格 → None），是同名 11 份
    #   语义分裂的最后一处。收口到 common/num_parse.to_float，跨模块一律懒加载导入。
    from common.num_parse import to_float as _num

    # —— 推断 kind：product/asm/part/mat ——
    #   ★ 2026-11-11 缺陷修复（代码审查发现）：旧实现只凭 make_type + product_prefix
    #     臆断，实测三张真实图纸 **part 恒为 0**：
    #       WPDZ-（1）→ {asm:64, mat:61}、A项目V5 → {asm:20, mat:43}、001（1）→ {mat:74}
    #     · 库内 node_type **全量只有 'P'（893/893）**，"product/asm" 分支永远进不去；
    #     · 「自制 + 有 product_prefix → asm」把**多产品文件里的每个自制部件**都误判成部件
    #       （WPDZ 的「亚特兰特门板」是板件部件，只因带 GEN-01 前缀就被当装配）；
    #     · 「外购 → mat」把 001 的 Washer/螺丝/螺母等**真实五金部件**全当材料；
    #     · `sc`（sort_code）赋值后从未使用 —— 注释里的规则根本没实现，是死代码。
    #   正确口径 = `_count_rows`（biz_pdf_pipeline.py:79，S24/S29/S30 唯一事实来源）：
    #     category == "材料" 或 _selfmat is True → 派生材料行（mat）
    #     其余 → 部件行（part）
    #   这两项**都已在库**：cat/selfmat 落在 cad_parse_parts.extra_json 里
    #   （extra_json.category / extra_json._selfmat），全库 893 行 0 解析失败。
    #   「是否部件(asm)」看结构不看 make_type：**有子行指向它**才是部件（见下文
    #   _kind 之后的 has_child 修正）。product 只在文件真有多产品前缀分组时由分组层产出。

    # ★ 2026-11-26（用户口径「外购材料得改成叫材料，不是选部件而是选材料，
    #   在解析的时候就一次性改好」）：存量/新解析都先按同一份身份判定，
    #   把「无子行的采购叶子行」标成材料；有子行的外购装配件仍是结构部件。
    try:
        from common.bom_identity import purchased_leaf_material_ids as _buy_mat_ids_fn
        _bought_mat_ids = _buy_mat_ids_fn(raw)
    except Exception:                                        # noqa: BLE001
        _bought_mat_ids = set()

    def _kind(r):
        ex = r.get("_ex") or {}
        cat = str(ex.get("category") or "").strip()
        selfmat = ex.get("_selfmat") is True or cat == "材料"
        if selfmat or id(r) in _bought_mat_ids:
            return "mat"                       # 材料行（含采购叶子件，不是新部件）
        return "part"                          # 其余一律部件（含自制板件 / 外购五金）

    # —— 加衍生字段 ——
    for r in raw:
        # extra_json → dict（category / _selfmat 的唯一来源，供 _kind 与前端读）
        try:
            r["_ex"] = json.loads(r.get("extra_json") or "{}") or {}
        except Exception:                                    # noqa: BLE001  # silent-by-design: extra_json 损坏按空对象处理，展示层不阻断
            r["_ex"] = {}
        # ★ 2026-11-26：图片 BOM 的 AI 尺寸标记必须在 _kind / 材料行 net_dims 重算**之前**
        #   平铺回行上。否则 _probe 拿不到 _ai_image_bom/ai_dims，材料行又按「采购主档
        #   查不到 → 0」显示；产品根的 outline_mm 也进不了 build_tree 的产品节点。
        for _ik in ("_ai_image_bom", "_estimated", "_is_product_root",
                    "ai_dims", "outline_mm"):
            if r.get(_ik) in (None, "", False, []) and _ik in r["_ex"]:
                r[_ik] = r["_ex"][_ik]
        if id(r) in _bought_mat_ids:
            r["_ex"]["category"] = "材料"
        r["kind"] = _kind(r)
        # ★ 2026-11-23 用户口径「材料只能取物料库尺寸，不取尺寸存档」：
        #   BOM 结构确认页是直查 cad_parse_parts，存量材料行还带着宿主板件的净尺寸；
        #   这里对材料行按同一 net_dims 口径重算（物料库/ERP 主档，查不到留空），
        #   自制件/图纸件不动。落库由 biz_material_dims.recompute_bom_material_dims 负责。
        if r["kind"] == "mat":
            try:
                from common.net_dims import net_dims_with_source as _nd_src
                _probe = dict(r)
                _probe["category"] = str((r.get("_ex") or {}).get("category") or "材料")
                _probe["_selfmat"] = True
                _dims, _nsrc = _nd_src(_probe)
                r["net_l"], r["net_w"], r["net_h"] = _dims
                r["net_src"] = _nsrc
            except Exception:                                    # noqa: BLE001  # silent-by-design: 读时重算失败保留原值，不阻断 BOM 页
                pass
        # ★ 2026-11-13（用户红标注「有材质没带下去」）：这几个键是材料行的身份/证据
        #   （_selfmat 派生行标记、_mat_of 宿主、_declared_material 图纸声明材质原文）。
        #   旧实现只解析到 r["_ex"]，而 curParts 就是平铺的 raw → 前端材质列拿不到声明
        #   材质，占位行即便知道「图纸说用 201# 0.6漆板」也只能显示「—」。
        #   这里平铺到行上：**只补空键，不覆盖任何已有字段**。
        for _k in ("_selfmat", "_mat_of", "_host_key", "_declared_material",
                   "_mat_placeholder", "_mat_disp", "origin", "_is_standard",
                   # ★ 2026-11-28：人工新增行的宿主行键也必须平铺 —— 库里 parent
                   #   被历史层级计算写过空值时，仍能按 parent_key 精确挂回宿主。
                   "parent_key", "_manual_added",
                   # ★ 2026-11-24：派生材料行的宿主件数必须平铺 —— 读时
                   #   compute_part_usage 用它把单件几何用量放大到整件；缺这个键会
                   #   把门板×2 的基材/封边退回单件值（数量 2 但用量只有 0.647/3.181）。
                   "_host_qty",
                   # ★ 2026-11-24：封边条等派生材料的用量是几何算准后锁定的（usage_locked），
                   #   必须平铺到行上，读时重算才能识别「保留原值」；unit 同步平铺供口径判断。
                   "usage_locked", "unit", "purchase_unit", "_qty_src",
                   # ★ 2026-11-20：图面中文标注/备注证据从 extra_json 平铺回行上。
                   #   remark 是 AI/明细表给的该行图面原文；spec_note 是规格证据。
                   "remark", "spec_note", "note",
                   # ★ 2026-11-20（P0/P3）：BOM 统一契约字段从 extra_json 平铺回行上，
                   #   否则页面/导出拿不到配置、版本、来源、PMI 引用与证据链。
                   "config_id", "config_label", "option_set", "variant_attrs",
                   "config_conflict", "revision", "bom_source", "bom_level",
                   "pmi_ref", "provenance"):
            if r.get(_k) in (None, "", False, 0) and _k in r["_ex"]:
                r[_k] = r["_ex"][_k]
        # ★ 2026-11-28：历史保存把人工行的 parent 列抹空后，parts_json 里仍是用户
        #   选中的宿主。只对人工行、且当前父键为空时做只读回填，不覆盖任何已有归属。
        if r.get("_manual_added") and not str(r.get("parent") or "").strip():
            _pj = _pj_by_key.get(str((r.get("_ex") or {}).get("node_key") or "").strip())
            if _pj is None:
                _pj = _pj_by_key.get(str(r.get("part_no") or "").strip())
            if isinstance(_pj, dict):
                if str(_pj.get("parent") or "").strip():
                    r["parent"] = str(_pj.get("parent")).strip()
                if str(_pj.get("parent_key") or "").strip():
                    r["parent_key"] = str(_pj.get("parent_key")).strip()
        # ★ 2026-11-20（用户实报「标注中文没进备注」）：备注列统一取 note →
        #   remark → spec_note，过滤「图纸未标注/分析材料」和整图变更长文。
        #   不把 remark 直接当 note：有些旧行的 remark 是整张图的 19 条变更报告。
        try:
            from business_logic.biz_cad_notes import annotation_note as _anno_note
            r["note"] = _anno_note(r)
        except Exception:                                    # noqa: BLE001  # silent-by-design: 备注推导失败不阻断 BOM 加载
            r.setdefault("note", str(r.get("note") or r.get("remark") or ""))
        # ★ 2026-11-13（用户口径：占位行红线已撤）：材料行 material 空、图纸却声明了材质时，
        #   读时把声明材质补进 material / name（201# 0.6漆板）—— 存量旧行也按新口径显示，
        #   不必等整张图重解析；行名仍叫「待补材质」时一并换掉。只补空值，不动已有材质。
        _dm = str(r.get("_declared_material") or "").strip()
        if _dm and (r.get("_selfmat") is True or str(r.get("category") or "") == "材料"):
            if not str(r.get("material") or "").strip():
                r["material"] = _dm
            if str(r.get("name") or "").strip() in ("待补材质", "待补充物料"):
                r["name"] = _dm
        # ★ 2026-11-25：历史记录里的短哨兵「待补材质」在读路径统一显示为新名，
        #   存量图不重解析也能看到「待补充物料」；只改显示名，不动 part_no/归属。
        if str(r.get("name") or "").strip() == "待补材质":
            r["name"] = "待补充物料"
        # ★ 保留 cad_parse_parts 自带的 fid（pdf_name#seq 格式），别覆盖！
        if not r.get("fid"):
            r["fid"] = f"{r['pdf_name']}#{r['seq']}"
        r["level"] = int(float(r["level"])) if r.get("level") else 0
        r["qty"] = _num(r.get("qty")) or 0
        r["usage"] = _num(r.get("usage")) or 0
        r["net_l"] = _num(r.get("net_l"))
        r["net_w"] = _num(r.get("net_w"))
        r["net_h"] = _num(r.get("net_h"))
        # ★ 2026-11-19（用户实报「解析出来了重复数据」）：库里没有 node_key 列，
        #   同名部件的行键全退化成 part_no（几块板都叫「左旁板」→ 同一个键）——
        #   前端 byKey 建树会互相覆盖、材料行也会挂到错的那一块。
        #   落库时派生层已把唯一行键写进 extra_json.node_key（左旁板#2），这里**优先用它**，
        #   老数据（extra 里没有）才回落到 part_no/fid。
        r["node_key"] = (str((r.get("_ex") or {}).get("node_key") or "").strip()
                         or r.get("part_no") or r.get("fid") or f"seq{r['seq']}")
        r["name"] = r.get("name") or ""
        r["spec"] = r.get("spec") or ""
        r["make_type"] = r.get("make_type") or ""
        r["parent"] = r.get("parent") or ""
        r["product_prefix"] = r.get("product_prefix") or ""

    # ★ 2026-11-20（用户实报「餐边柜/柜体下面挂待补材质」「背板 0 也挂材料行」）：
    #   存量库里的旧派生行不会因为派生函数改了口径就自动消失 —— BOM 确认页是纯直查，
    #   重开页面仍会看到上一轮落库的假材料行。这里在**读时**剔除两类已确认的假行，
    #   只影响展示，不删库、不改写：
    #     ① 宿主是产品总装行（PRODUCT 证据 / 产品占位行 / level1+parent空+产品名匹配）；
    #     ② 宿主数量为 0，或宿主规格全 0/全空且无声明材质、无净尺寸（零尺寸占位板）。
    #   新解析的数据已由 derive_analysis_materials() 从源头拦住，这里是存量兜底。
    _prod_hosts = set()
    for _r in raw:
        if _r.get("kind") not in ("part", "product"):
            continue
        _ex = _r.get("_ex") or {}
        _sn = str(_ex.get("spec_note") or "").strip()
        _raw_ev = ((_ex.get("cad_bom") or {}).get("raw") or {}).get("evidence") or ""
        _lv = str(_r.get("level") or "").strip()
        _par = str(_r.get("parent") or "").strip()
        _nm = str(_r.get("name") or "").strip()
        _is_prod = (str(_sn).upper().startswith("PRODUCT")
                    or str(_raw_ev).upper().startswith("PRODUCT")
                    or (_lv in ("1", "1.0") and not _par and len(pdf_name) >= 3
                        and _nm and (pdf_name in _nm or _nm in pdf_name)))
        if _is_prod:
            _prod_hosts.add(_nm)
    _host_by_name = {}
    for _r in raw:
        if _r.get("kind") in ("part", "product"):
            _host_by_name.setdefault(str(_r.get("name") or "").strip(), _r)
    # ★ 2026-11-21：判定口径抽到 mat_row_drop_reason() 纯函数（可单测、单一真源）。
    #   零数量但有声明材质的自制件保留材料行，避免「抽屉面板 qty=0 派生材料被隐藏」。
    _bad_row_ids = set()
    for _m in raw:
        if _m.get("kind") != "mat":
            continue
        # ★ 2026-11-28（用户实报「在部件下加了材料，保存后还是没显示材料」）：
        #   人工点「+ 新增材料」建的行也是 category=材料，但它的宿主往往是刚建的**空部件**
        #   （spec/材质/净尺寸全空）→ mat_row_drop_reason 判成「零规格无材质的假派生行」，
        #   读接口直接把它剔掉，库里明明有、界面就是没有。
        #   人工新增行（材料行自己带 _manual_added，或宿主是人工新增的空部件）一律保留：
        #   它没填数据只是缺口，不是假行。
        _m_ex = _m.get("_ex") or {}
        if _m.get("_manual_added") or _m_ex.get("_manual_added"):
            continue
        _host_nm = str(_m.get("_mat_of") or _m.get("parent") or "").strip()
        if not _host_nm:
            continue
        _host_row = _host_by_name.get(_host_nm)
        if isinstance(_host_row, dict) and (_host_row.get("_ex") or {}).get("_manual_added"):
            continue
        if mat_row_drop_reason(_host_row,
                              _host_nm in _prod_hosts) is not None:
            _bad_row_ids.add(id(_m))
    if _bad_row_ids:
        raw = [r for r in raw if id(r) not in _bad_row_ids]

    # ★ 2026-11-23（既有缺陷修复）：这三行原先缩进在 `if _bad_row_ids:` 里，用的还是
    #   未定义的局部名 `r` —— 只要有假材料行被剔除就抛 NameError，整页 500。
    for r in raw:
        r["erp_material_code"] = r.get("erp_material_code") or ""
        r["proc_code"] = r.get("proc_code") or ""
        r["sort_code"] = r.get("sort_code") or ""
        # ★ 2026-11-25（用户实报「产品和部件补过缺口，处理全部缺口里却没有 ERP 类别」）：
        #   解析阶段已按「ERP规则·类型根兜底」在内存里补过 sort_code（产品 CP001 / 部件
        #   BCP01…，extra_json.sort_source 标着来源），但那一份**没有落库**；
        #   缺口判定如果吃这份推断值，就永远认为分类齐全 → 用户看不到可补项、补了也不落库。
        #   这里留一份「库里真实值」，缺口判定与表格显示都只认它。
        r["_db_sort"] = str(r.get("sort_code") or "").strip()
        # ★ 2026-11-25（用户实报「ERP 类别看不到/两条记录显示不一致」）：表格「ERP类别」
        #   列读 `sort_code_db`（库内真值），缺省才回落树推断的 `sort_code`。这里把
        #   库真值直接带到展示字段，避免 `(2)` 这类「库已补 TY01、树推断 001」的两套值
        #   打架（前端 `??` 对空字符串不回落，会显示成空/旧值）。
        r["sort_code_db"] = r["_db_sort"]

    # ★ 2026-11-25：绑定表兜底回填（只补空）。取号/复核页确认的编码只落在 erp_bom_link，
    #   parts 里的产品/部件行是建树合成的、没有对应行 → 不补就永远显示「补 ERP 编码」。
    try:
        _lv_n = _apply_link_view(pdf_name, raw, overwrite=False)
        if _lv_n:
            print("[cad_parse_parts/tree] 按 erp_bom_link 回填 %d 行编码/分类：%s"
                  % (_lv_n, pdf_name))
    except Exception as _lve:                                    # noqa: BLE001
        print("[cad_parse_parts/tree] 绑定回填失败（不影响读取）：%r" % (_lve,))

    # ★ 2026-11-23（用户实报「柜体…层板托/三合一，图纸没有对应信息」）：
    #   读时剔除 AI 补缺口臆造、图面无编号/数量/规格的行（只影响展示，不删库）；
    #   这些行原本还各自带出一个空壳父级（柜体 / 门板组件），剔完父级也自然消失。
    _ai_why = {}
    _ai_dropped = []
    for r in raw:
        _w = ai_row_drop_reason(r)
        if _w:
            _ai_why[id(r)] = _w
    if _ai_why:
        for r in raw:
            if id(r) in _ai_why:
                _why = _ai_why[id(r)]
                print("[BOM读时] 剔除 AI 臆造行：%s（%s）｜%s"
                      % (r.get("name"), _why, pdf_name))
                # ★ 2026-11-25（用户口径「只修静默剔除，先不动数据」）：剔除不能只在
                #   服务端日志里留痕 —— 界面必须看得见「哪些行被隐藏、为什么」，
                #   否则用户只会看到五金/门板凭空消失。这里把这些行原样回传（不含
                #   `_ex`，只带展示字段），前端在 BOM 页顶部给提示条 + 明细弹窗。
                _ai_dropped.append({
                    "name": str(r.get("name") or ""),
                    "spec": str(r.get("spec") or ""),
                    "qty": r.get("qty"),
                    "unit": str(r.get("usage_unit") or r.get("unit") or ""),
                    "reason": _why,
                    "detail": str(r.get("detail") or "")[:120],
                })
        raw = [r for r in raw if id(r) not in _ai_why]

    # ★ 2026-11-25（用户口径「解析过程有些重复操作可以删除，共用代码以及输出结果，
    #   杜绝重复计算和重复逻辑」）：旧写法把材料字段拆成三段、在三处各跑一遍 ——
    #     ① 行循环里逐行 `attach_mat_display([r])`（N 次调用、N 次查库）
    #     ② 同循环里逐行 `fix_material_row_name([r])`（再 N 次调用、再 N 次查库）
    #     ③ gap 计算前 `attach_mat_erp_code(cur_parts)`（同批行第 3 遍、第 3 次查库）
    #   同一张图一次请求对 material_master 做 ~3N 次查找。现在整批只调一次唯一实现
    #   （backend.bom_master_data.enrich_material_rows）：一次循环、每行一次查库，
    #   显示名/名称纠正/ERP 编码一次落位，编码回写仍是单条 UPDATE。
    #   位置在**两类读时剔除之后**：与原 `attach_mat_erp_code(cur_parts)` 的落库范围一致
    #   （不替已被隐藏的假行写库），又早于建树，树上节点同样拿得到中文名。
    try:
        m.enrich_material_rows(raw, pdf_name=pdf_name)
    except Exception as _mce:                                    # noqa: BLE001
        print("[cad_parse_parts/tree] 材料字段富化失败：%r" % (_mce,))

    # —— 派生材料行「重新指回真正那块板」（读时纠正，不写库）——
    # ★ 2026-11-19（用户实报「解析出来了重复数据…这俩个左右旁板都没派生材料出来」）：
    #   存量行的 `_host_key` 是派生当时写下的**裸名字**（那块板的 node_key 还没编号），
    #   而宿主 node_key 现在已是「左旁板#7」。断链后建树只能按 parent 名字挂料 →
    #   所有同名板的料全挤到**第一块**同名板下面（实测 8.1/8.3/8.7 各挂 11 条一样的料），
    #   真正的第二/第三块板一条料都没有（用户看到的正是 135/139 空料）。
    #   纠正顺序（只在唯一命中时改，宁可不改也不乱挂）：
    #     ① `_host_key` 已经等于某个宿主 node_key → 本来就对，只把 parent 指过去；
    #     ② 同名宿主唯一 → 指向它；
    #     ③ 同名多块 → 先按 spec 相同筛；仍多块 → 再按「料名 == 宿主声明材质」筛；
    #     ④ 还是分不出来（同规格同材质的多份板）→ 保持原样，留给重解析按唯一行键定。
    _host_index = {}          # 名字 -> [(node_key, spec, material)]
    _host_keys = set()
    for _r0 in raw:
        if _r0.get("kind") == "mat":
            continue
        _hk0 = str(_r0.get("node_key") or "").strip()
        if not _hk0:
            continue
        _host_keys.add(_hk0)
        _ent = (_hk0, str(_r0.get("spec") or "").strip(),
                str(_r0.get("material") or "").strip(),
                str(_r0.get("product_prefix") or "").strip())
        for _nm0 in (str(_r0.get("name") or "").strip(),
                     str(_r0.get("part_no") or "").strip()):
            if _nm0:
                _lst = _host_index.setdefault(_nm0, [])
                if _ent not in _lst:
                    _lst.append(_ent)

    for _r in raw:
        if _r.get("kind") != "mat":
            continue
        _hk = str(_r.get("_host_key") or _r.get("_mat_of") or "").strip()
        _sp = str(_r.get("spec") or "").strip()
        _mn = str(_r.get("name") or "").strip()
        if _hk and _hk in _host_keys and len(_host_index.get(_hk, [])) <= 1:
            # 行键已经唯一指向一块板（且该名字下没有同名兄弟）→ 本来就对，不动
            continue
        _cand = list(_host_index.get(_hk) or _host_index.get(
            str(_r.get("parent") or "").strip()) or [])
        if not _cand:
            continue
        # ① 先按**规格**在全图同名宿主里找：料行 spec == 宿主 spec 是派生时写死的
        #    （材料行的规格就是被加工那块板的规格），这条证据最硬，命中唯一就直接定。
        if _sp:
            _by_spec = [x for x in _cand if x[1] == _sp]
            if _by_spec:                      # 命中多条也先收缩到这里，后面两步继续在同人规格里分
                _cand = _by_spec
        # ② 规格仍分不出时，用「料名 == 宿主声明材质」再筛（如 539×680 两块板一贴桃花一贴面）
        if len(_cand) > 1 and _mn:
            _cand = [x for x in _cand if x[2] == _mn] or _cand
        # ③ 还分不出才看产品段：同段优先，避免跨段乱指
        if len(_cand) > 1:
            _pf = str(_r.get("product_prefix") or "").strip()
            if _pf:
                _cand = [x for x in _cand if x[3] == _pf] or _cand
        if len(_cand) != 1:
            continue                    # 分不出来：保持原样，不乱挂
        _pick = _cand[0]
        _r["_host_key"] = _pick[0]
        _r["_mat_of"] = _pick[0]
        if _pick[3]:
            _r["product_prefix"] = _pick[3]    # 产品归属跟随新宿主
        # parent 仍是中文名（界面「所属部件」列照旧可读），精确归属靠 _host_key
    # —— 用量口径归一（读时纠正存量旧值，不写库）——
    # ★ 2026-11-13（用户红标注「侧板和子件的数据反了」）：库里存量行是上一轮的旧派生结果
    #   —— 母件（侧板）usage=0.5642 平方、派生材料行 usage=2 个，页面直接平铺就正好反着显示。
    #   这里按口径在**读时**重算（只动 usage / usage_unit 两个展示字段）：
    #     · 派生材料行(mat) → 材料耗量（面积 m² / 长度 m / 重量 kg），走 bom_master_data 唯一入口；
    #     · 有材料子行的母件 → 件数（个），材料耗量归它下面的材料行。
    #   重算不出（无几何/无规格）就保留原值，绝不编一个数。
    try:
        from backend import bom_master_data as _bmd
        _mat_hosts = set()
        for r in raw:
            if r.get("kind") == "mat":
                _pn = str(r.get("parent") or "").strip()
                if _pn:
                    _mat_hosts.add(_pn)
        for r in raw:
            if r.get("kind") == "mat":
                try:
                    _u, _uu = _bmd.compute_part_usage(dict(r))
                except Exception:                            # noqa: BLE001  # silent-by-design: 算不出耗量就保留库里的原 usage，绝不编一个数（下面 if 会挡住 None）
                    _u = _uu = None
                if _u and _uu in ("m2", "m", "kg"):
                    r["usage"], r["usage_unit"] = _u, _uu
            else:
                _keys = {str(r.get("name") or "").strip(),
                         str(r.get("part_no") or "").strip(),
                         str(r.get("node_key") or "").strip()}
                _keys.discard("")
                if _keys & _mat_hosts:
                    r["usage"], r["usage_unit"] = float(r.get("qty") or 1), "piece"
        # ★ 2026-11-24 用户口径「材料行的数量与用量必须一致」：
        #   材料行用量是耗量（m² / m / kg），数量列再显示件数 1 会出现
        #   「刨花板 数量 1 / 用量 0.4542 平方」以及 ERP 取 qty=1 推错。
        #   这里对按面积/长度/重量计量的材料行统一 qty=usage；按件计量的材料行不动。
        for r in raw:
            if str(r.get("kind") or "") != "mat":
                continue
            if str(r.get("usage_unit") or "") in ("m2", "m", "kg"):
                _u = _num(r.get("usage"))
                if _u and _u > 0:
                    r["qty"] = _u
    except Exception:                                        # noqa: BLE001  # silent-by-design: 存量可用量回填失败不阻断树构建
        pass
    # —— kind 结构修正：有子行指向它 = 结构部件(asm) ——
    #   ★ 2026-11-11 代码审查：收敛到 common/bom_identity.mark_structural_assemblies。
    #     判据只有「本文件内有行的 parent 解析到它」（part_no / node_key / name 任一）；
    #     派生材料行(mat) 与产品行不升级。禁止用 make_type / node_type 推部件。
    #   ★ 注意这是「树结构上的部件」，不是 backend/bom_tree._is_asm_row 的
    #     「计价部件」（那个判错会直接改钱），两者语义不同，别合并。
    from common.bom_identity import mark_structural_assemblies as _mark_asm
    _mark_asm(raw)
    # ★ 2026-11-28（用户实报「手工新增的部件保存后看不到」）：上面那步只把「被别的行
    #   parent 指向」的行升成 asm —— 人工刚加的空部件还没有子件，判据必然落空，
    #   会一直当部件行混在 parts 里、树里没有它的位置。人工新增（_manual_added）的
    #   装配行一律锁定为 asm：它就是用户眼前那个待填内容的空部件。
    for _r in _manual_asms:
        _r["kind"] = "asm"
        _r["type"] = "assembly"

    # ★ 2026-11-20（用户实报「层级标注错误，应该 1.1、1.2…都在下柜下面」）：
    #   块引用统计出来的整柜通用件（尖尾牙/内外牙/木栓/圆木棒堵孔件）图面上只有
    #   「块名 + 数量」，没有归属证据，识别层只能把它们挂到产品级（parent=产品名），
    #   于是和「下柜」「上柜」平级、编号算成 1/2/3/4。
    #   BOM 确认页是纯直查 + 本函数自建树（不走 bom_tree.build_tree），所以在**这里**
    #   下沉：挂到本产品第一个结构部件（主柜体，按 level/seq 顺序取第一个 asm）。
    #   只动本次响应的 parent/source，不写库；行数守恒，不丢行。
    _asm_names = {str(r.get("name") or "").strip() for r in raw
                  if str(r.get("kind") or "") == "asm" and str(r.get("name") or "").strip()}
    _all_names = {str(r.get("name") or "").strip() for r in raw} | \
                 {str(r.get("part_no") or "").strip() for r in raw}
    _prod_names = set()
    for _r in raw:
        _sn = str(_r.get("spec_note") or "").strip()
        _ev = ((_r.get("_ex") or {}).get("cad_bom") or {}).get("raw") or {}
        if (str(_sn).upper().startswith("PRODUCT")
                or str(_ev.get("evidence") or "").upper().startswith("PRODUCT")):
            _nm = str(_r.get("name") or "").strip()
            if _nm:
                _prod_names.add(_nm)
        if (str(_r.get("level") or "") in ("1", "1.0")
                and not str(_r.get("parent") or "").strip()
                and str(_r.get("name") or "").strip()):
            _prod_names.add(str(_r.get("name") or "").strip())   # 第一层根行 = 产品行
    # 主柜体：优先取本产品第一个结构部件行；没有对应行时（图里只有图号、行被
    # 隐式引用）取**第一个出现的隐式部件名**（下柜在前，按 level/seq 顺序），
    # 绝不按子件数量取，避免把整柜通用件挂到上柜。
    _main_asm = ""
    for _r in raw:
        if str(_r.get("kind") or "") == "asm":
            _mn = str(_r.get("name") or "").strip()
            if _mn and _mn not in _prod_names:
                _main_asm = _mn
                break
    if not _main_asm:
        for _r in raw:
            _p = str(_r.get("parent") or "").strip()
            if _p and _p not in _all_names and _p not in _prod_names:
                _main_asm = _p
                break
    if _main_asm:
        _sink_n = 0
        for _r in raw:
            if str(_r.get("kind") or "") != "part":
                continue
            _nm = str(_r.get("name") or "").strip()
            if not _nm or _nm in _asm_names or _nm in _prod_names:
                continue                      # 自身是部件 / 产品行，不动
            _par = str(_r.get("parent") or "").strip()
            if _par and _par not in _prod_names and (_par in _asm_names or _par in _all_names):
                continue                      # 已挂在部件下，不动
            _t = " ".join([str(_r.get("spec_note") or ""), str(_r.get("remark") or "")])
            _is_blk = ("block_name" in _t or "块引用" in _t)
            if not _is_blk:
                _ev2 = ((_r.get("_ex") or {}).get("cad_bom") or {}).get("raw") or {}
                _is_blk = "block_name" in str(_ev2.get("evidence") or "")
            # 第二类无归属证据：图面文字标注派生的小件（「外漏自攻丝孔位使用8mm主材质
            # 圆木棒堵孔」→ 圆木棒堵孔件），同样只说了做法、没说装在哪一柜。
            _is_note = bool(re.search(r"堵孔|自攻|孔位|客户自备|另配|自备", _t))
            if not (_is_blk or _is_note):
                continue                  # 既非块引用统计、也无安装说明 → 不猜归属
            _r["_reparent_from"] = _par
            _r["parent"] = _main_asm
            _r["source"] = _main_asm
            _r["_reparent_reason"] = "块引用统计件无归属证据，按主柜体下沉"
            _sink_n += 1
        if _sink_n:
            print("[层级] 块引用孤立件 %d 行 → 下沉到主装配「%s」" % (_sink_n, _main_asm))

    # —— 组装树（按 parent + level）——
    # ★ 2026-11-10 缺陷修复（用户实报「275G11C18 在 BOM 树形表只能看到俩行数据」）：
    #   旧实现三处硬伤，任何一处都能把整棵树塌成「项目 → 产品 → 空」。
    #
    #   【缺陷 A · P0 根判定把行丢掉】旧 roots = `not parent or parent == product_prefix`。
    #     但 `_compute_part_hierarchy`（biz_bom_tree_build:531）把 parent 写成
    #     **父部件的 part_no / 中文名**，不是 product_prefix；而装配行（node_type=A）
    #     从不入 cad_parse_parts（db_write_parse_parts 只遍历 parts）→ 父节点在图里
    #     根本不存在 → 这些行的 parent 既非空也不等于前缀 → **被判为无根直接丢弃**。
    #     实测 275G11C18：4 行全是 parent='275G11C18 BB3'（「壁龛主体」的 part_no），
    #     pp='' → roots 空集 → 树只剩「产品-__」1 节点，界面就是那 2 行。
    #     修法：**parent 解析不到父行的行必须当根**（宁可挂散，绝不丢行）。
    #
    #   【缺陷 B · P0 父节点缺失不该平铺】只当根会让 4 个部件平铺在产品下，层级
    #     （level=2 说明是「某部件的下阶」）白丢。修法：为「被引用但本文件无对应行」
    #     的父名补**隐式部件节点**（与前端 buildBomTree __IMPL__、后端 build_tree 隐式
    #     装配同口径），子行挂到它下面 —— 层级与用户在设计图上看到的一致。
    #
    #   【缺陷 C · P1 产品名露脏值】pp=='__' 时旧名写死「产品-__」，界面上一句脏话。
    #     修法：退回 pdf_name / 产品名 / 「未命名产品」。
    #
    #   判据一律「本文件内是否真有这行」，不看 level 数字（父行缺失时 level 也失真）。
    # ★ 2026-11-17（用户实报「解析多了个亚振无锡项目图纸的产品」）：
    #   派生材料行（分析材料）落库时只带 parent=宿主中文名、product_prefix 为空 —— 按
    #   product_prefix 分组时这几十行自成一撮（pp='__'），下面又拿 pdf_name 兜底命名
    #   → 界面凭空多出一个「亚振无锡项目图纸 · 装配结构 23 · 明细行 38」的总装图产品，
    #   而它下面的封板/顶封板/柜体其实都属于 01A/01B/01C 三个立面。
    #   口径与 build_tree 的「无前缀行不是独立产品」一致：**读取时按宿主就近归组**
    #   （宿主行在哪个产品，材料行就归哪个；认不出宿主才落到行数最多的产品），
    #   存量数据不必重解析即可自愈，也不改写库里的任何值（只改本次响应的行）。
    _ph_re = re.compile(
        r"^(未编号|未命名|未识别|未知产品|产品\d+|ROW\d*|GEN-\d+)(-\d+)?$", re.I)
    _real_pp = {str(r.get("product_prefix") or "").strip() for r in raw
                if str(r.get("product_prefix") or "").strip()
                and not _ph_re.match(str(r.get("product_prefix") or "").strip())}
    if _real_pp:
        _host_pp = {}
        for r in raw:
            _pf = str(r.get("product_prefix") or "").strip()
            if not _pf:
                continue
            for _k in (str(r.get("node_key") or "").strip(),
                       str(r.get("part_no") or "").strip(),
                       str(r.get("name") or "").strip()):
                if _k:
                    _host_pp.setdefault(_k, _pf)
        _pp_rows = {}
        for r in raw:
            _pf = str(r.get("product_prefix") or "").strip()
            if _pf:
                _pp_rows[_pf] = _pp_rows.get(_pf, 0) + 1
        _fallback_pp = max(_pp_rows, key=_pp_rows.get) if _pp_rows else ""
        # 前缀 → 「整段命中」正则（两侧非字母/数字），按长度降序 = 最长前缀优先
        _pp_pat = {p: re.compile(r"(?<![0-9A-Za-z])" + re.escape(p) + r"(?![0-9A-Za-z])")
                   for p in sorted(_real_pp, key=len, reverse=True) if p}
        _moved_pp = {}
        for r in raw:
            if str(r.get("product_prefix") or "").strip():
                continue
            _hit = ""
            for _c in (str(r.get("parent") or "").strip(), str(r.get("source") or "").strip(),
                       str(r.get("part_no") or "").strip(), str(r.get("name") or "").strip(),
                       str(r.get("drawing_no") or "").strip()):
                if not _c:
                    continue
                if _c in _host_pp:                       # ① 就地命中宿主行
                    _hit = _host_pp[_c]
                    break
                # ② 图号式父指针：FBSA2A24001-1 → FBSA2A24001（前缀最长的先撞）
                # ★ 2026-11-19 审查修复：旧判据是**任意位置子串**命中，会误归组 ——
                #   例：前缀 "01A" 能把父名 "101A柜体"、"柜体-201A" 也算进来，这一行就被塞进
                #   另一个立面产品下（层级与归属都错）。图号式命中只在**整段**成立：
                #   两侧都不是字母/数字（"-"、"."、空格、中文都算段边界），仍按最长前缀优先。
                _pref = next((p for p in _pp_pat if _pp_pat[p].search(_c)), "")
                if _pref:
                    _hit = _pref
                    break
            _pf = _hit or _fallback_pp                  # ③ 兜底：行数最多的产品
            if not _pf:
                continue
            r["product_prefix"] = _pf
            _moved_pp[_pf] = _moved_pp.get(_pf, 0) + 1
        if _moved_pp:
            print("[cad_parse_parts/tree] 无产品前缀的 %d 行已按宿主归入已有产品"
                  "（不单列为产品，避免凭空多出总装图）：%s"
                  % (sum(_moved_pp.values()),
                     "、".join("%s %d 行" % (k, v) for k, v in _moved_pp.items())))

    # ★ 2026-11-19（用户实报「缺单价/缺 ERP 编号的红标没了」）：
    #   `/api/cad_parse_parts/tree` 是 BOM 页的首选数据源，但此前只产结构字段，
    #   没有 build_tree 的 mat / labor / mat_detail。前端 buildAmtMaps 依赖
    #   mat_detail.ok===false 才会写 matGap，于是缺单价的 cell-gap / row-gap 全消失。
    #   这里用同一份 raw 行跑一次 build_tree 取「成本字段映射」，只回填到树节点，不改 raw、
    #   不改接口原有的结构/排序；失败时静默降级（页面仍可用，只是没有金额/缺口）。
    # ★ 2026-11-21（用户口径「页面加载的数据，应该在解析 BOM 时就一起算好」）：
    #   成本/缺价/产品汇总已随解析落库写进 cad_parse_parts.extra_json 与
    #   cad_parse_result.bom_view_json（见 backend.bom_tree.precompute_bom_view）。
    #   页面加载不再跑 build_tree；成本只从库字段 / bom_view 读取。
    _cost_by_key = {}

    def _is_buy_node(_n):
        """外购材料/标准件唯一判定：后端算一次，前端不再用 make_type/category 分类。"""
        if not isinstance(_n, dict):
            return False
        if str(_n.get("make_type") or "") == "外购":
            return True
        if _n.get("_selfmat") is True or _n.get("_is_standard") is True:
            return True
        return str(_n.get("category") or "").strip() in ("材料", "五金")

    # ★ 2026-11-25（用户口径「BOM模板只能从规则出来，统一唯一入口」）：
    #   树的模板字段只读 bom_rules.match_bom_template（craft_rules 唯一真源）。
    #   删掉旧的三层兜底：类型规则 biz_type_rules → craft → 根级 default_bom_template_code。
    try:
        from business_logic import biz_bom_template as _bt
        from business_logic import bom_rules as _br
        _tpl_names = _bt.name_map()
        for _r in raw:
            _code = ""
            try:
                _code = str(_br.match_bom_template(_r) or "").strip()
            except Exception:                            # noqa: BLE001  # silent-by-design: 单行规则匹配失败不阻断整棵树
                _code = ""
            _r["bom_template_code"] = _code
            _r["bom_template_name"] = (_tpl_names.get(_code) or _code) if _code else ""
    except Exception as _tple:                             # noqa: BLE001
        print("[cad_parse_parts/tree] BOM 模板字段补齐失败：%r" % (_tple,))
        for _r in raw:
            _r.setdefault("bom_template_code", "")
            _r.setdefault("bom_template_name", "")

    products = {}
    for r in raw:
        pp = r["product_prefix"] or "__"
        if pp not in products:
            products[pp] = {"prefix": pp, "name": "", "rows": [], "roots": []}
        if not products[pp]["name"] and r["kind"] == "product":
            products[pp]["name"] = r["name"]
        products[pp]["rows"].append(r)

    # ★ 2026-11-28（BTT1174）：cad_parse_parts 里没有产品行（产品根只在
    #   cad_parse_result.product_name + assemblies_json 的合成根），直查接口按
    #   「第一层根行」猜产品名会猜成床板橫管。单产品文件直接采用解析记录的产品名。
    _real_pps = [pp for pp in products if pp not in ("__", "")]
    if _rec_pname and len(products) == 1:
        products[next(iter(products))]["name"] = _rec_pname
        _root_meta = _root_meta or {}

    # ★ 2026-11-19（用户口径「餐边柜才是总装图」）：
    #   实测 test.dwg：门套横板那张图框标题栏是空的 → 补号成占位前缀「未编号」，
    #   于是产品级出现两行 ——「未编号 · 总装图（ROW26 门套横板）」压在真总装图
    #   「K03QQ3818下 K03QQ3819上 / 餐边柜」上面（用户截图红框指的就是这行）。
    #   口径：**占位前缀组不是产品**，整组降级并入唯一真总装图 —— 其根行 parent 改成
    #   真产品根名 → 界面上只剩「餐边柜 · 总装图」，门套横板变成它的「部件自制图纸」。
    #   只在「恰好 1 个真产品组」时动手；真·多产品图纸（≥2 个真前缀）完全不受影响。
    _PH_PREFIX_RE = re.compile(
        r"^(未编号|未命名|未识别|未知产品|产品\d+|ROW\d*|GEN-\d+)(-\d+)?$", re.I)

    def _grp_has_root(_g, _k):
        """组里有没有「根行」（parent 为空 / parent 等于本组前缀）——有根才是真产品。"""
        for _r in _g["rows"]:
            _rp = str(_r.get("parent") or "").strip()
            if not _rp or _rp == _k:
                return True
        return False

    _host_keys = []
    for _k, _g in products.items():
        if _k == "__":
            # 无前缀组：只要自带根行就是真产品（test 的「餐边柜」就落在这个组里，
            #   _kind() 只产出 mat/part、从不产出 product，所以不能按 kind 判）
            if _grp_has_root(_g, ""):
                _host_keys.append(_k)
        elif _k.strip() and not _PH_PREFIX_RE.match(_k.strip()):
            _host_keys.append(_k)
    if len(_host_keys) == 1 and len(products) > 1:
        _host = products[_host_keys[0]]
        _host_root = ""
        for r in _host["rows"]:
            _rp = str(r.get("parent") or "").strip()
            if (not _rp or _rp == _host_keys[0]) and str(r.get("name") or "").strip():
                _host_root = str(r["name"]).strip()
                break
        _merged_pfx = []
        _merged_rows = 0
        for _k in list(products):
            if _k == _host_keys[0] or _k == "__":
                continue
            if not _PH_PREFIX_RE.match(str(_k).strip()):
                continue
            _g = products.pop(_k)
            _merged_rows += len(_g["rows"])
            for r in _g["rows"]:
                _rp = str(r.get("parent") or "").strip()
                # 该组自己的根（parent 空 / parent == 本组前缀）→ 挂到真总装图根下
                if (not _rp or _rp == _k) and _host_root and r["kind"] in ("product", "asm"):
                    r["parent"] = _host_root
                r["product_prefix"] = "" if _host_keys[0] == "__" else _host_keys[0]
                _host["rows"].append(r)
            _merged_pfx.append(_k)
        if _merged_pfx:
            _api_log.warning(
                "[cad_parse_parts/tree] 占位前缀组 %s 不是产品 → 整组并入真总装图「%s」"
                "（%d 行降级为部件）",
                _merged_pfx, _host.get("name") or _host_root or _host_keys[0], _merged_rows)

    # ★ 2026-11-19 性能缺陷：同一个请求里 _load_parse_record 被调了两次
    #   （下面取装配中文名一次、补齐 gaps/工序价目再一次）。db_load_parse 每次都要
    #   连库 + 补列 + key variants + 读 parts_json，实测单张图纸 0.3~0.9s，纯属重复。
    #   只缓存成功结果：失败时后面那处仍会重试并打日志（补齐段失败必须可见）。
    _rec_once = {}

    def _parse_record_once():
        if "rec" not in _rec_once:
            _rec_once["rec"] = _load_parse_record(pdf_name) or {}
        return _rec_once["rec"]

    _bv_once = {}

    def _get_bom_view():
        """解析落库时预计算的 BOM 视图；老数据缺失时一次性回填并持久化。"""
        if "v" in _bv_once:
            return _bv_once["v"]
        _bv = {}
        try:
            _rec_v = _parse_record_once()
            _bv = _rec_v.get("bom_view") or {}
            if not _bv:
                from backend.bom_tree import precompute_bom_view as _pcv
                # 用本接口已清洗/归组的 raw（product_prefix、parent、kind 都已就位），
                # 而不是 db_load_parse 的平铺行 —— 后者缺 product_prefix，建树结果会跑偏。
                _bv = _pcv(raw, _rec_v.get("assemblies") or [],
                           product_name=_rec_v.get("product_name") or pdf_name)
                _rec_v["bom_view"] = _bv
                try:
                    if _bv.get("parts") or _bv.get("products"):
                        from backend.dal.biz_parse_persist import db_save_bom_view as _sbv
                        _sbv(pdf_name, _bv)
                        _api_log.warning("[cad_parse_parts/tree] 老数据 BOM 视图已一次性回填：%s", pdf_name)
                except Exception as _bse:              # noqa: BLE001
                    _api_log.warning("[cad_parse_parts/tree] BOM 视图回填失败：%r", _bse)
        except Exception as _bve:                       # noqa: BLE001
            _api_log.warning("[cad_parse_parts/tree] BOM 视图读取失败：%r", _bve)
            # 没有 cad_parse_result 记录的孤立行（历史遗留）：无列可落，只能本请求现算
            # 一次兜底；有记录的正常数据不会走这条。
            try:
                from backend.bom_tree import precompute_bom_view as _pcv2
                _bv = _pcv2(raw, [], product_name=pdf_name)
            except Exception as _bve2:                # noqa: BLE001
                _api_log.warning("[cad_parse_parts/tree] 孤立行成本兜底失败：%r", _bve2)
                _bv = {}
        _bv_once["v"] = _bv
        return _bv

    # ★ 缺陷 B 辅助：父指针是**图号**时，界面上该显示**部件中文名**。cad_parse_parts
    #   没有装配行，但 cad_parse_result 的 assemblies_json 里有（「壁龛主体」的
    #   part_no 就是 '275G11C18 BB3'）→ 用它把图号还原成可读名。读不到就显示图号本身。
    _pno2name = {}
    _asm_qty = {}
    try:
        _rec_hdr = _parse_record_once()
        for _a in (_rec_hdr.get("assemblies") or []):
            _pn = str(_a.get("part_no") or "").strip()
            _nm = str(_a.get("name") or "").strip()
            if _pn and _nm:
                _pno2name.setdefault(_pn, _nm)
            try:
                _q = max(1, int(float(_a.get("qty") or 1)))
            except (TypeError, ValueError):
                _q = 1
            for _k in (_pn, _nm):
                if _k:
                    _asm_qty.setdefault(_k, _q)
    except Exception:                                        # noqa: BLE001  # silent-by-design: 部件号映射失败按空表处理，不阻断建树
        _pno2name = {}
        _asm_qty = {}

    # ★ 2026-11-25 用户口径「工序只能从规则出来，统一唯一入口」；2026-12-03 抽成
    #   `_apply_proc_rules_rows`：BOR 候选走同一个函数，两边的工序必然一致。
    _apply_proc_rules_rows(raw, (_parse_record_once().get("assemblies") or []))

    def _relevel(n, d):
        """子树 level 重算（只改显示层级，不动 i/键）。"""
        n["level"] = d
        for c in (n.get("children") or []):
            _relevel(c, d + 1)

    # 2. 每个产品内，按 parent 组装 children
    def _asm_in_product(_ma, pp, _prod):
        """人工/补入部件属于哪个产品：前缀优先，其次产品名；单产品文件兜底归唯一组。"""
        _mp = str(_ma.get("product_prefix") or "").strip()
        if not _mp:
            return pp in ("__", "")
        if _mp == pp:
            return True
        _pn = str((_prod or {}).get("name") or "").strip()
        if _pn and _mp == _pn:
            return True
        if _rec_pname and _mp == _rec_pname and len(products) == 1:
            return True
        # 单产品文件的历史手工行可能带产品名，而 parts 的 product_prefix 为空
        # （pp='__'）——只有一个产品时不能因为前缀字符串不同就把它整行丢掉。
        return len(products) == 1
    for pp, prod in products.items():
        all_rows = prod["rows"]
        # 本文件真实存在的「可当父」的行键：part_no / node_key / name 三样都收
        # （上游三种写法都可能出现在 parent 里，见 _compute_part_hierarchy 的
        #   _name2pno 反查：优先图号，中文名兜底）
        own_keys = set()
        for r in all_rows:
            for _k in (str(r.get("part_no") or "").strip(),
                       str(r.get("node_key") or "").strip(),
                       str(r.get("name") or "").strip()):
                if _k:
                    own_keys.add(_k)
        # ★ 2026-11-19（用户实报「左右旁板没派生材料 / 料挂错板」）**审查补修**：
        #   上一版「mat 行一律优先按 _host_key 建边」有两个反向缺陷，都会在这一屏里发作：
        #   ① 整行消失：上面「读时宿主重绑」认不出宿主时是 **continue 保持原样**
        #      （10476/10494 两处），于是**失效的旧行键**（例如 ROW4）还留在行上。这个键
        #      本组没有任何行能命中 → 该料行既不进根（roots 看 parent 中文名，能在
        #      own_keys 里命中）、也没有节点命中它的桶 → **整行不显示**（＝用户看到的
        #      「左右旁板都没派生材料」）。
        #   ② 重复挂载：_host_key 为空的老数据回落 parent 中文名，同名多块板时同一个桶
        #      被**每个同名节点各挂一次** → 一批料重复 N 遍（＝用户看到的「重复数据」）。
        #   口径：**_host_key 只有真的指向本组某一行才算精确边**，否则一律回落 parent 中文名；
        #   并且「一个子行桶只挂一次、一行只渲染一次」（见 build_children 的 _claimed/_rendered）。
        _grp_host_keys = set()
        for r in all_rows:
            if r.get("kind") == "mat":
                continue          # 材料行是叶子，不能当宿主（否则料↔料互相指成环）
            for _k in (str(r.get("part_no") or "").strip(),
                       str(r.get("node_key") or "").strip(),
                       str(r.get("name") or "").strip()):
                if _k:
                    _grp_host_keys.add(_k)

        # ★ 2026-11-28（用户实报「在部件下加了材料，保存后还是没显示材料」）：
        #   人工新增的部件只活在 assemblies_json（`_manual_asms`），不在 all_rows 里 →
        #   own_keys / _grp_host_keys 都认不到它 → 在它下面建的材料行 parent 命中不了任何
        #   宿主，被判成「父键解析不到」的根行，最后只能挂在产品根层（层级错、看着像丢了）。
        #   这里把本产品名下的人工部件键（名字 / node_key / part_no）提前并进这两张表，
        #   材料行就能按真实父键被分桶，后面补的部件节点再把桶接走。
        for _ma in _manual_asms:
            if not _asm_in_product(_ma, pp, prod):
                continue
            for _k in (str(_ma.get("name") or "").strip(),
                       str(_ma.get("node_key") or "").strip(),
                       str(_ma.get("part_no") or "").strip()):
                if _k:
                    own_keys.add(_k)
                    _grp_host_keys.add(_k)

        def _eff_parent(r, _hosts=_grp_host_keys):
            """有效父键：优先 row 上显式 parent_key（精确行身份），再材料宿主键，最后 parent。"""
            _pk = str(r.get("parent_key") or "").strip()
            if _pk and _pk in _hosts:
                return _pk
            if r.get("kind") == "mat":
                _hk = str(r.get("_host_key") or r.get("_mat_of") or "").strip()
                if _hk and _hk in _hosts:
                    return _hk
            return str(r.get("parent") or "").strip()
        by_parent = {}
        for r in all_rows:
            by_parent.setdefault(_eff_parent(r), []).append(r)

        def _procs_of(r):
            """processes_json → [{name,times}]。前端 procsOf 两种写法都吃，
            但给对象数组最稳（timing 不会丢）。"""
            _raw = r.get("processes_json")
            if not _raw:
                return []
            try:
                _v = _raw if isinstance(_raw, (list, tuple)) else json.loads(_raw)
            except Exception:                                # noqa: BLE001  # silent-by-design: processes_json 损坏按无工序处理
                return []
            if not isinstance(_v, (list, tuple)):
                return []
            out = []
            for _x in _v:
                if isinstance(_x, dict) and _x.get("name"):
                    out.append({"name": str(_x["name"]),
                                "times": max(1, int(_x.get("times") or 1))})
                elif isinstance(_x, str) and _x.strip():
                    out.append({"name": _x.strip(), "times": 1})
            return out

        # ★ 2026-11-10 缺陷 D（P0，**界面只剩 2 行的直接原因**）：
        #   前端 buildBomTreeFromBackend（web/index.html:3845）只认 `node.type`：
        #   `if(prod.type==='product'){...} else if(prod.type==='外购成品'){...}`
        #   —— 其它一律**跳过整棵子树**。而本接口此前从未产出 `type` 字段
        #   （`build_tree` 有：project/product/assembly/part/外购成品，本函数没有），
        #   于是 curProducts/curRoots 恒为空 → renderBomGrid 落到兜底分支
        #   （`if(!curProducts.length)curProducts=[{...}]`）→ 界面 =「项目行 + 1 个空产品行」
        #   = 用户看到的 **2 行**。与树有没有搭对**无关**：A/B/C 修好之后哪怕树是 6 节点，
        #   只要没 type，前端照样只渲 2 行（实测确认）。
        #   口径：与 build_tree 完全对齐，另补前端要吃的 level_path / qty / usage / detail。
        # ★ 2026-11-25 用户口径「解析的时候不要产生其它类型名，统一叫部件」：
        #   树节点 type 只出 product / assembly —— 叶子件与装配件在界面上同称「部件」，
        #   不再出现「部件」这一类型；内部 kind 仍保留 part/asm，前端按 kind 分辨
        #   叶子件（保留 ＋投料）与装配层（＋子部件），行为不变。
        _TYPE_OF_KIND = {"product": "product", "asm": "assembly",
                         "part": "assembly", "mat": "assembly"}

        # 一次批量取本地物料价，_mk_node 判缺价时直接命中缓存（不查 ERP）
        _warm_gap_prices(all_rows, _cost_by_key)

        def _mk_node(r, depth, _type_of_kind=_TYPE_OF_KIND):
            """一行 → 树节点（不含 children，下面按父键补）。"""
            _cost = (_get_bom_view().get("parts", {}).get(str(r.get("node_key") or "").strip())
                     or _get_bom_view().get("parts", {}).get(str(r.get("part_no") or "").strip())
                     or _cost_by_key.get(str(r.get("node_key") or ""))
                     or _cost_by_key.get(str(r.get("part_no") or ""))
                     or {})
            _ex = r.get("_ex") or {}
            _note = str(r.get("note") or _ex.get("remark") or "")
            _mnote = str(_ex.get("material_note") or "")
            if _mnote and _mnote not in _note:
                _note = (_note + "；" + _mnote) if _note else _mnote
            # ★ 2026-11-21（用户口径「前端不参与任何计算」）：
            #   缺口判定/小计/下游异常数全部在这里算成字段，前端只取值渲染。
            _pc = str(r.get("proc_code") or "").strip()
            _mc = str(r.get("erp_material_code") or "").strip()
            _md = (_ex.get("mat_detail")
                   or _cost.get("mat_detail") or {})
            _mat = float(_cost.get("mat") or 0)
            _labor = float(_cost.get("labor") or 0)
            # ★ 2026-12-02（用户实报「有现价了还需要一直补缺口」）：
            #   本地物料库已有价 → 不算单价缺口；mat_detail.ok=False 只代表
            #   明细没匹配上（多为单位换算），不能据此反复催用户填价。
            _missing_price = _is_price_gap(r, _cost, _md)
            _is_ph = str(r.get("name") or "").strip().startswith(
                ("待补充物料", "待补材质"))
            _missing_erp = (not bool(_pc or _mc)) and not _is_ph
            _gap_flags = {
                "missing_price": _missing_price,
                "missing_erp": _missing_erp,
                "cost_missing": bool(not _cost or _cost.get("gap_flags", {}).get("cost_missing")),
            }
            _gap_reason = (str(_cost.get("gap_reason") or _md.get("reason") or "缺物料单价")
                           if _missing_price else "")
            # ★ 2026-11-25 用户口径「净高和板厚是一个意思」「材料的用量就等于数量」：
            #   · 板厚：板材的净高即厚度，行上没有 thickness 时用净高定值，两格同值；
            #   · 数量：解析没识别出件数（空/0）时回落用量，不再给界面留「数量 0」。
            _qty_n = r.get("qty")
            try:
                if (_qty_n in (None, "") or float(_qty_n) <= 0) and float(r.get("usage") or 0) > 0:
                    _qty_n = r.get("usage")
            except (TypeError, ValueError):                  # noqa: BLE001  # 脏值按原值下发，不猜
                pass
            _thick_n = _ex.get("thickness")
            if _thick_n in (None, ""):
                _thick_n = r.get("thickness")
            if _thick_n in (None, ""):
                try:
                    _nh_n = float(r.get("net_h") or 0)
                except (TypeError, ValueError):              # noqa: BLE001
                    _nh_n = 0
                if 0 < _nh_n <= 60 and (
                        str(_ex.get("category") or "").strip() == "板件"
                        or str(r.get("make_type") or "").strip() == "自制"):
                    _thick_n = _nh_n
            if _thick_n in (None, ""):
                # 材料行（基材/封边条母料）：材料自身没有净高，厚度取规格末位（1500×550×18 → 18）
                if (str(_ex.get("category") or "").strip() == "材料"
                        or _ex.get("_selfmat") is True):
                    try:
                        _tk_n = float(re.split(r"[×xX*]", str(r.get("spec") or ""))[-1].strip())
                    except (ValueError, IndexError):         # noqa: BLE001
                        _tk_n = 0
                    if 0 < _tk_n <= 60:
                        _thick_n = _tk_n
            return {
                "kind": r["kind"],
                "type": _type_of_kind.get(r["kind"], "part"),
                "i": r["seq"],              # 用 seq 当索引
                "name": r["name"],
                "spec": r["spec"],
                "qty": _qty_n,
                # 板厚（mm）：板材 = 净高，见上方口径注释；非板材/无净高时留空
                "thickness": (_thick_n if _thick_n not in (None, "", 0) else None),
                "usage": r["usage"],
                "usage_unit": r.get("usage_unit") or "",
                "make_type": r["make_type"],
                "part_no": r.get("part_no") or "",
                # ★ 2026-12-01：树节点必须带真实来源图号；前端「图号」列与跳图都读它。
                #   _mk_node 之前漏了这个字段，后置归一才把部件行补成首个子件号。
                "drawing_no": str(r.get("drawing_no") or "").strip(),
                "node_key": r["node_key"],
                "parent": str(r.get("parent") or ""),
                "parent_key": str(r.get("parent_key") or ""),
                "erp_material_code": r["erp_material_code"],
                "proc_code": r["proc_code"],
                "sort_code": r["sort_code"],
                "product_prefix": r["product_prefix"],
                "material": r.get("material") or "",
                # ★ 2026-11-20（材质来源可解释）：基材在 material，饰面/色号在 texture；
                #   图面找不到整串时 material_note 写明「由哪两条原文独立说明拼出来的」。
                "texture": str(_ex.get("texture") or r.get("texture") or ""),
                "material_note": str(_ex.get("material_note") or r.get("material_note") or ""),
                "material_raw": str(_ex.get("material_raw") or r.get("material_raw") or ""),
                "material_ai_unverified": bool(_ex.get("material_ai_unverified") or False),
                "part_type": r.get("part_type") or "",
                # 备注右侧独立料别列（S料/R料）：无值为空串，前端不渲染占位
                "material_tag": _mtag(r.get("material_tag") or _ex.get("material_tag")),
                # ★ 2026-12-04：树表两列 —— 加工制程属本阶，投料制程引用父阶制程。
                #   ★ 同日（用户口径「材料不会有加工制程也不能有」）：材料行恒为空，
                #     与 _is_mat_node 同口径（category=材料 / 派生材料 _selfmat）。
                "process_routes": ([] if (
                    str(_ex.get("category") or "").strip() == "材料"
                    or _ex.get("_selfmat") is True)
                    else [str(x).strip() for x in (
                        r.get("process_routes") or _ex.get("process_routes")
                        or r.get("process_categories") or []) if str(x).strip()]),
                "feed_route": str(r.get("feed_route") or _ex.get("feed_route") or "").strip(),
                # ★ 2026-11-23：规则绑定的 ERP BOM 模板（代号 + 名称，前端只渲染）
                "bom_template_code": str(r.get("bom_template_code") or ""),
                "bom_template_name": str(r.get("bom_template_name") or ""),
                # ★ 2026-11-21（前端零分类）：外购材料/标准件判据随节点下发，
                #   前端只读 counts，不再用 make_type/category 自己分类。
                "category": str(_ex.get("category") or ""),
                "_selfmat": bool(_ex.get("_selfmat") is True),
                "_is_standard": bool(_ex.get("_is_standard") is True),
                # ★ 2026-11-20：图面中文标注 → 前端「备注」列（部件行都读它）
                "note": _note,
                "spec_note": str(r.get("spec_note") or ""),
                # ★ 2026-11-20：尺寸证据/需复核标记 —— 没有图面标注的板件必须让用户看见「待补」来源
                "spec_source": str(_ex.get("spec_source") or r.get("spec_source") or ""),
                "size_check": str(_ex.get("size_check") or r.get("size_check") or ""),
                "dim_evidence": _ex.get("dim_evidence") or r.get("dim_evidence") or None,
                # ★ 2026-11-19：材料行的精确宿主行键（前端按它挂树，不再按中文名撞车）
                "_host_key": str(r.get("_host_key") or ""),
                "_mat_of": str(r.get("_mat_of") or ""),
                "procs": _procs_of(r),
                "net_l": r["net_l"], "net_w": r["net_w"], "net_h": r["net_h"],
                # ★ 2026-11-23：净尺寸来源随节点下发（material/missing/spec/manual…）。
                #   前端「来源」标签只读这个字段；不要靠 net 值猜来源。
                "net_src": str(r.get("net_src") or ""),
                # ★ 2026-11-19：成本字段与 record/build_tree 同源，供前端
                #   buildAmtMaps 生成 matGap（缺单价红标）与材料费/加工费金额。
                "mat": _mat,
                "labor": _labor,
                "hours": float(_cost.get("hours") or 0),
                "subtotal": round(_mat + _labor, 4),
                "mat_detail": _md or None,
                "gap_flags": _gap_flags,
                "gap_reason": _gap_reason,
                "fid": r["fid"],
                "level": depth,
                "children": [],
            }

        def _phantom_node(name, depth, sample):
            """父名被引用、但本文件没有对应行 → 补一个可编辑的补位部件节点。

            name 展示用中文名（查 _pno2name 把图号还原）；part_no 保留原父指针值，
                前端补建真行时仍按原值挂回原链，不破坏归属。节点是真实树行，
                不再对外标记“隐式”。
            """
            _no = str(name or "")
            _disp = _pno2name.get(_no) or _no
            # ★ 2026-11-26（用户实报「软包组件应该是三个」）：隐式部件节点的
            #   用量不能一律写 1 —— `cad_parse_result.assemblies_json` 已存了
            #   模板给出的部件用量（如软包按三块分区 = 3），这里按图号/中文名取回；
            #   取不到才保持旧的 1（隐式结构占位）。
            try:
                _aq = max(1, int(float(_asm_qty.get(_no) or _asm_qty.get(_disp) or 1)))
            except (TypeError, ValueError):
                _aq = 1
            return {
                "kind": "asm", "type": "assembly", "i": None, "name": _disp, "spec": "", "qty": _aq,
                # ★ 2026-11-13（用户红标注「隐式部件为啥为空」）：隐式部件虽然部件表没这行，
                #   但它在树里是真实的一级，**用量/用量单位不该留空**：
                #   套数 = 1（由子件归属推出的那一级，不会被多套复用；有真行时以真行为准），
                #   单位写单位字典代号 piece（旧值写 "个" 不在字典里 → 前端 uDisp 兜不到 → 显示「—」）。
                #   净尺寸仍留空：隐式部件是结构占位、自身没有几何，绝不按子件外廓编一个尺寸出来
                #   （前端会给这三格带「为什么空」的说明）。
                "usage": _aq, "usage_unit": "piece", "make_type": "自制", "part_no": _no,
                "node_key": _no, "erp_material_code": "", "proc_code": "",
                "parent": "", "parent_key": "",
                "sort_code": "", "product_prefix": (sample or {}).get("product_prefix", ""),
                "material": "", "part_type": "", "material_tag": "",
                "bom_template_code": "",
                "bom_template_name": "", "note": "", "spec_note": "", "procs": [],
                "net_l": None, "net_w": None, "net_h": None, "net_src": "",
                "mat": 0, "labor": 0, "subtotal": 0,
                "gap_flags": {"missing_price": False, "missing_erp": False,
                              "cost_missing": False},
                "gap_reason": "",
                "fid": "", "level": depth, "children": [],
                "_phantom": True,   # 内部构建标记，API/缓存下发前移除；前端不依赖
            }

        # 递归构建：rows 是「有效父键 == 本节点键」的那批行
        # ★ 审查补修（防重复渲染 / 防父子成环）：
        #   · _rendered：同一个原始行**只渲染一次**（同名行、自指行、parent 成环都只渲一遍）；
        #   · _claimed ：同一个「子行桶」list **只挂一次** —— 两块同名板共用一个桶时，
        #     旧实现会把同一批料挂到两块板下面，界面就是一堆重复行。
        _rendered = set()
        _claimed = set()

        def build_children(rows, depth, parent_node=None, _by_parent=by_parent):
            out = []
            for r in rows:
                if id(r) in _rendered:
                    continue
                _rendered.add(id(r))
                node = _mk_node(r, depth)
                # ★ 2026-11-28（用户实报「所属上级一直错」）：父级在这里由**真实树边**
                #   反推，而不是读 cad_parse_parts.parent 的旧字符串。parent_key 同时
                #   下发，前端重挂/加子行时可精确复用，不靠重名。
                if parent_node is not None and node.get("kind") != "product" \
                        and node.get("type") != "product":
                    node["parent"] = str(parent_node.get("name") or "")
                    node["parent_key"] = str(parent_node.get("node_key") or "")
                # ★ 缺陷 A+B 收口：先找真子行；找不到真子行时再看有没有「被它引用的
                #   幽灵父名」——即别的行 parent == 本行 name/part_no 但本文件无该行时，
                #   这些行已在 by_parent[name] 里，正常能命中，无需特判。
                ch = None
                for _k in (r["node_key"], str(r.get("part_no") or "").strip(),
                           str(r.get("name") or "").strip()):
                    if _k and _by_parent.get(_k):
                        _b = _by_parent[_k]
                        if id(_b) in _claimed:
                            continue    # 这批子行已挂在别的（同名）节点下，不重复挂
                        ch = _b
                        break
                if ch:
                    _claimed.add(id(ch))
                    node["children"] = build_children(ch, depth + 1, node)
                node["has_children"] = len(node["children"]) > 0
                node["children_count"] = len(node["children"])
                out.append(node)
            return out

        # ★ 缺陷 A：根 = parent 为空 / parent 等于本组前缀 / parent 在本文件内解析不到。
        #   第三类是本次实报的真凶：父行（装配行）压根没入库 → 不判根就整批丢行。
        roots = []
        for r in all_rows:
            _p = _eff_parent(r)      # ★ 材料行按**有效父键**判根（见上面 _eff_parent）
            if (not _p) or _p == pp or _p not in own_keys:
                roots.append(r)

        # ★ 2026-11-19（用户口径「餐边柜才是总装图」）：
        #   产品本体 = 组内 **level 最小（=1）且有名字** 的那行 —— 它就是这张总装图。
        #   之前产品名一律退成 pdf_name，于是界面上先出一层「test 总装图」空壳，
        #   真总装图「餐边柜」反被压在它下面。这里把本体找出来，后面让产品行直接
        #   用它（名字/图号/数量/费用全带上，children 提为产品 children，不再两层同名）。
        _prod_row, _minlv = None, 99
        # ★ 2026-11-24（用户实报「为啥多了条数据 圆弧切角边柜，怎么来的」）：
        #   AI 直出的产品本体行（extra_json._is_product_row=true）在库里排在部件之后
        #   （test001 的 seq=26），旧逻辑「组内 level 最小 + 名字非空」取到的是 seq=0 的
        #   WJ-02（外购拉手）→ 真产品行反过来留在 roots 里，界面产品节点下多出一条
        #   同名「圆弧切角边柜」。这里改为**产品证据行优先**，多条时优先与解析记录
        #   product_name 同名的那条，再退旧的 level 最小逻辑。
        _prod_ev = []
        for _r in roots:
            _ex = _r.get("extra_json")
            if isinstance(_ex, str):
                try:
                    _ex = json.loads(_ex) if _ex.strip() else {}
                except Exception:                      # noqa: BLE001
                    _ex = {}
            if isinstance(_ex, dict) and _ex.get("_is_product_row"):
                _prod_ev.append(_r)
        if _pm0:
            # 结构骨架建 BOM：产品根是「单柜」虚拟根，第一层部件（JC-02）不是产品本体。
            _prod_row, _minlv = None, 99
            prod.pop("_root_is_product", None)
        elif _prod_ev:
            try:
                _rec_pn0 = str((_parse_record_once() or {}).get("product_name") or "").strip()
            except Exception:                          # noqa: BLE001
                _rec_pn0 = ""
            _ev = ([r for r in _prod_ev
                    if _rec_pn0 and str(r.get("name") or "").strip() == _rec_pn0]
                   or _prod_ev)[0]
            _prod_row, _minlv = _ev, 1
            prod["_root_is_product"] = True
        else:
            for _r in roots:
                _lv = str(_r.get("level") or "").strip()
                _iv = int(_lv) if _lv.isdigit() else 99
                if _iv < _minlv and str(_r.get("name") or "").strip():
                    _minlv, _prod_row = _iv, _r
        if _prod_row is not None and _minlv == 1 and (pp == "__" or _prod_ev):
            prod["name"] = str(_prod_row["name"]).strip()
            prod["_root_seq"] = _prod_row.get("seq")

        prod["roots"] = build_children(roots, 1, {
            "name": str(prod.get("name") or _rec_pname or pdf_name),
            "node_key": "__product__"})

        # ★ 2026-11-28（用户实报「手工新增的部件保存后看不到 / 所属上级挂不到」）：
        #   人工部件只存在于 assemblies_json，必须补成真实树节点；但它不能一律
        #   挂根层 —— 用户是在某一行上点「+部件」，它的 parent_key 就是那一行。
        #   这里先建节点、再接父子，既保留空部件，也保留嵌套手工部件。
        _tree_nodes = {}

        def _index_tree(_ns):
            for _n in _ns or []:
                for _k in (str(_n.get("node_key") or "").strip(),
                           str(_n.get("part_no") or "").strip(),
                           str(_n.get("name") or "").strip()):
                    if _k:
                        _tree_nodes.setdefault(_k, _n)
                _index_tree(_n.get("children") or [])

        _index_tree(prod["roots"])
        _ma_nodes = {}
        _ma_src = {}
        for _ma in _manual_asms:
            if not _asm_in_product(_ma, pp, prod):
                continue
            _mk = str(_ma.get("node_key") or _ma.get("part_no") or "")
            if not _mk:
                continue
            _mn = _phantom_node(str(_ma.get("name") or ""), 1,
                                {"product_prefix": ("" if pp == "__" else pp)})
            _mn["node_key"] = _mk
            _mn["part_no"] = str(_ma.get("part_no") or _mk)
            _mn["drawing_no"] = str(_ma.get("drawing_no") or "").strip()
            _mn["_phantom"] = False          # assemblies 里真有这条记录，不是隐式占位
            _mn["_manual_added"] = bool(_ma.get("_manual_added"))
            _mn["material"] = str(_ma.get("material") or "")
            _mn["make_type"] = str(_ma.get("make_type") or "自制")
            _mn["sort_code"] = str(_ma.get("sort_code") or "")
            _mn["qty"] = _ma.get("qty") if _ma.get("qty") not in (None, "") else 1
            _mn["parent"] = ""
            _mn["parent_key"] = ""
            # 这个部件节点是在 `build_children(roots, 1)` **之后**才补进来的，
            # 它下面的材料/子件桶要在这里接走；否则子行只能落到产品根层。
            _mb = (by_parent.get(_mn["node_key"]) or by_parent.get(_mn["part_no"])
                   or by_parent.get(str(_ma.get("name") or "")) or [])
            if _mb:
                _mn["children"] = build_children(_mb, 2, _mn)
                _mn["has_children"] = True
                _mn["children_count"] = len(_mn["children"])
            _ma_nodes[_mk] = _mn
            _ma_src[_mk] = _ma
            _tree_nodes.setdefault(_mk, _mn)

        for _mk, _mn in _ma_nodes.items():
            _ma = _ma_src.get(_mk) or {}
            _pk = str(_ma.get("parent_key") or "").strip()
            _pn = str(_ma.get("parent") or "").strip()
            _target = _ma_nodes.get(_pk) if _pk else None
            if _target is None and _pn:
                for _cand in _ma_nodes.values():
                    if _pn in (str(_cand.get("node_key") or ""),
                               str(_cand.get("part_no") or ""),
                               str(_cand.get("name") or "")):
                        _target = _cand
                        break
            if _target is None and (_pk or _pn):
                _target = _tree_nodes.get(_pk) or _tree_nodes.get(_pn)
            if _target is not None and _target is not _mn:
                _target.setdefault("children", [])
                # 如果目标节点已有同名同键子节点（重复保存），不要重复追加。
                if not any(str((x or {}).get("node_key") or "") == _mk
                           for x in _target["children"] if isinstance(x, dict)):
                    _target["children"].append(_mn)
                _target["has_children"] = True
                _target["children_count"] = len(_target["children"])
                _mn["parent"] = str(_target.get("name") or _pn)
                _mn["parent_key"] = str(_target.get("node_key") or _pk)
            else:
                _mn["parent"] = str(prod.get("name") or _rec_pname or pdf_name)
                _mn["parent_key"] = "__product__"
                prod["roots"].append(_mn)

        # ★ 审查补修（P0 兜底「宁可挂散，绝不丢行」）：上面任何一条判据没覆盖到的行
        #   （宿主键失效、父子成环被跳过、桶被同名兄弟抢走……）一律补挂到根层，并且
        #   **打日志报数量** —— 静默丢行正是「左右旁板没派生材料」查不出来的原因。
        _in_tree = set()

        def _collect_i(_n):
            for _c in (_n.get("children") or []):
                if _c.get("i") is not None:
                    _in_tree.add(_c["i"])
                _collect_i(_c)

        for _n in prod["roots"]:
            if _n.get("i") is not None:
                _in_tree.add(_n["i"])
            _collect_i(_n)
        _lost = [r for r in all_rows if r.get("seq") not in _in_tree]
        if _lost:
            _api_log.warning(
                "[cad_parse_parts/tree] 产品 %s 有 %d 行没能按父键挂进树，已补挂根层：%s"
                "（多为 _host_key 失效或 parent 指向本文件不存在的行）",
                pp or pdf_name, len(_lost),
                "、".join(str(r.get("name") or r.get("part_no") or r.get("seq"))
                          for r in _lost[:12]))
            prod["roots"].extend(build_children(_lost, 1))

        # ★ 缺陷 B：把「幽灵父」的行从根层摘出，改挂到一个隐式部件节点下，
        #   保住 level=2 的层级语义（否则 4 个部件平铺在产品下，看着像 4 个直属件）。
        # ★ 2026-11-23（用户口径「其实柜体就是产品，取消这个隐式新增的柜体」）：
        #   「柜体」是产品本体，不是产品下面的一级部件。单产品图里遇到这个幽灵父，
        #   直接把它的子件提到产品直属层（level=1 → 前端 1.1），不再造隐式柜体节点。
        try:
            from common.bom_identity import is_product_body_name as _is_body_name
        except Exception:                                 # noqa: BLE001
            _is_body_name = lambda _s: str(_s or "").strip() in ("柜体", "柜身", "主柜")
        _orphan_by_phantom = {}
        for n in prod["roots"]:
            # 该节点自身的父名（从原始行取，_mk_node 没带 parent）
            _rn = str(n.get("name") or "")
            _pname = ""
            for r in all_rows:
                if r["seq"] == n.get("i"):
                    _pname = str(r.get("parent") or "").strip()
                    break
            if _pname and _pname != pp and _pname not in own_keys:
                _orphan_by_phantom.setdefault(_pname, []).append(n)
        if _orphan_by_phantom:
            _kept = [n for n in prod["roots"]
                     if n not in [x for v in _orphan_by_phantom.values() for x in v]]
            for _pname, _kids in _orphan_by_phantom.items():
                _pname_prod = (_pname == str(prod.get("name") or "").strip()
                               or _pname == str(prod.get("part_no") or "").strip())
                if (_is_body_name(_pname) or _pname_prod) and (
                        prod.get("_root_seq") is not None or _pname_prod):
                    # 产品行已经是本图总装根：产品名/图号被当成父名的行，其子件上提一级，
                    # 不再造同名“分组”节点（BTT1174 的 TT床 重复行就是这样来的）。
                    for c in _kids:
                        c["level"] = 1
                        _relevel(c, 1)
                    _kept.extend(_kids)
                    _api_log.warning(
                        "[cad_parse_parts/tree] 产品 %s 的同名父级「%s」折叠为产品本体（%d 个直属件）",
                        prod.get("name") or pdf_name, _pname, len(_kids))
                    continue
                _ph = _phantom_node(_pname, 1, None)
                _ph["children"] = _kids
                _ph["parent"] = str(prod.get("name") or _rec_pname or pdf_name)
                _ph["parent_key"] = "__product__"
                for c in _kids:
                    c["level"] = 2
                    c["parent"] = _pname
                    c["parent_key"] = _ph.get("node_key") or _pname
                    _relevel(c, 2)
                _ph["has_children"] = True
                _ph["children_count"] = len(_kids)
                _kept.append(_ph)
            # 保持原始顺序：真行按**自己的 seq** 排（与 SQL 的 level/parent/seq 一致），
            #   隐式部件没有 seq → 落到它第一个子节点的位置。
            # ★ 2026-11-19 审查修复：旧写法对**每个**节点都取「子节点最小 seq」当排序键，
            #   于是「板A(seq1，下阶 seq90)」的键是 90、「板B(seq2，下阶 seq3)」的键是 3
            #   → B 排到 A 前面，A 落到自己下阶之后，界面顺序与部件表/导出的行序对不上。
            def _order_key(_n):
                if _n.get("i") is not None:
                    return _n["i"]
                _ks = [c.get("i") for c in (_n.get("children") or [])
                       if c.get("i") is not None]
                return min(_ks) if _ks else 9999

            _kept.sort(key=_order_key)
            prod["roots"] = _kept

        # 产品名兜底（缺陷 C）
        # ★ 2026-11-19（用户口径「餐边柜才是总装图」）：
        #   本接口的 _kind() 只产出 mat/part、从不产出 product，分组时
        #   products[...]["name"] 永远填不上 → 产品级标题只能退成 pdf_name：
        #   界面就是「test 总装图」这一层空壳压着真总装图「餐边柜」。
        #   上面已按 raw 行 level 找出总装图本体（_root_seq）→ 这里定位到树节点，
        #   让产品行直接代表它（同名行不再重复出现在它下面）。
        _seq = prod.get("_root_seq")
        if _seq is not None:
            for _n in (prod.get("roots") or []):
                if _n.get("i") == _seq:
                    prod["_root_node"] = _n
                    break
        # ★ 2026-11-23（用户实报「产品应该叫圆弧切角边柜」）：
        #   产品行的 name 是图号 CJ-002；解析记录里的 product_name 已从图面文字
        #   提取为中文成品名。单产品图优先用该中文名做界面产品标题，图号仍保留在
        #   drawing_no 列。多产品图不套用（记录名通常是文件名/多产品容器名）。
        if len(products) == 1:
            try:
                _rec_pn = str((_parse_record_once() or {}).get("product_name") or "").strip()
            except Exception:                              # noqa: BLE001
                _rec_pn = ""
            _pn_now = str(prod.get("name") or "").strip()
            if (_rec_pn and re.search(r"[\u4e00-\u9fff]", _rec_pn)
                    and (not _pn_now or not re.search(r"[\u4e00-\u9fff]", _pn_now)
                         or _pn_now == pdf_name)):
                prod["name"] = _rec_pn
        # ★ 2026-11-27（用户实报「有产品名称没出来，匹配出来」）：
        #   多产品 DWG 的产品前缀是 frame_0/frame_1 这种**内部唯一键**（每个图框一个，
        #   见 biz_cad_recognize 的 `_key = "frame_%d"`），不是产品名。解析时每个部件行
        #   已带 `product_name`（图框标题栏 ⟶ 「双板立柱-左」），bom_view 预计算也把
        #   products[prefix].name 存好了 —— 旧兜底却直接拿 prefix 当名字，
        #   界面上 5 个产品全叫 frame_0..4，真名字被藏掉。
        #   这里按「bom_view 的产品名 → 中文前缀 → 文件名」补齐，`frame_N` 绝不上屏。
        if not prod["name"]:
            _bv_name = ""
            try:
                _bv_name = str(((_get_bom_view().get("products") or {})
                                .get(pp) or {}).get("name") or "").strip()
            except Exception:                          # noqa: BLE001
                _bv_name = ""
            if _bv_name and not re.match(r"^frame_\d+$", _bv_name, re.I):
                prod["name"] = _bv_name
            elif pp != "__" and not re.match(r"^frame_\d+$", str(pp), re.I):
                prod["name"] = pp
            else:
                prod["name"] = pdf_name or "未命名产品"

    # 3. 构建 curRoots / curProducts（前端用的格式）
    cur_products = []
    for pp, prod in products.items():
        _pfx = pp if pp != "__" else ""      # "__" 是内部占位，绝不能漏到界面（图号会显示 __）
        _rn = prod.get("_root_node")
        # ★ 2026-11-30（BTT1174 订单 BOM 实报「FgItem.fW/fD/fH 为空」）：
        #   `precompute_bom_view` 已经把产品身份（件号/图号/规格/净尺寸/ERP 类别/
        #   BOM 模板/工序）算在 `bom_view.products[prefix]`，但这里构造产品节点时
        #   只用 `_root_meta`（assemblies_json 里的合成根）兜底；BTT 的 assemblies
        #   没有合成根/产品同名行，`_root_meta=None`，规格和尺寸就一路丢到 0。
        #   产品级元数据必须以 bom_view 的产品行为唯一来源，下面与 `_rn` 回填合并。
        _bv_prod = {}
        try:
            _bv_prod = ((_get_bom_view().get("products") or {}).get(pp) or {})
        except Exception:                          # noqa: BLE001
            _bv_prod = {}
        # ★ 2026-11-25（用户口径「产品默认入库」）：
        #   产品工序统一走 common.bom_identity：默认工序从「全部产品 *」规则读，
        #   当前为「入库」，并剔除解析器从板件继承的开料/下料/封边/排钻；
        #   入库只是产品行上的一道工序，不能变成子节点，产品 level/level_path 仍是 1。
        from common.bom_identity import normalize_product_processes as _prod_proc_norm
        _pd = {
            "qty": 1, "type": "product",
            "kind": "product",
            "level": 1, "level_path": "1", "level_fixed": True,
            "mat": 0, "labor": 0,
            "drawing_no": _pfx,
            "product_prefix": _pfx,
            "name": prod["name"],
            "usage": 1, "usage_unit": "个",
            "spec": "",
            "detail": "",
            # ★ 2026-11-23：产品行同样可能被类型匹配规则绑定 BOM 模板
            "bom_template_code": "",
            "bom_template_name": "",
            # ★ 2026-11-21 审查补修（口径来源：下面 11354 白名单从 pdata 拷 `"make_type"`，
            #   但 _pd 从来没写过它 → 产品节点的该键是**死项**，前端表头「自制/外购」
            #   徽章取不到值；产品行本身是总装图（自制），与隐式柜体节点
            #   （11107 行 `"make_type": "自制"`）同口径，因此基础值直接给自制。
            "make_type": "自制",
        }
        # ★ 2026-11-30（BTT1174）：产品级字段从 bom_view 产品行回填。
        #   只补空值，不覆盖后续解析记录/合成根的更强证据；`frame_N` 是内部键，
        #   不能当产品名/件号上屏。
        if _bv_prod:
            _bv_name = str(_bv_prod.get("name") or "").strip()
            if _bv_name and not re.match(r"^frame_\d+$", _bv_name, re.I):
                _pd["name"] = _bv_name
                prod["name"] = _bv_name
            for _k in ("part_no", "drawing_no", "spec", "spec_source",
                       "net_l", "net_w", "net_h", "net_src",
                       "erp_material_code", "erp_match_status",
                       "sort_code", "sort_name", "make_type", "material",
                       "bom_template_code", "bom_template_name"):
                _v = _bv_prod.get(_k)
                if _v not in (None, "", [], {}):
                    _pd[_k] = _v
            _bv_procs = _bv_prod.get("procs") or _bv_prod.get("processes") or []
            if _bv_procs:
                _pd["procs"] = _prod_proc_norm(_bv_procs)
            if _bv_prod.get("qty") not in (None, "", 0, 0.0):
                _pd["qty"] = _bv_prod.get("qty")
        # ★ 2026-11-28：产品外廓从 assemblies_json 的合成根/根装配搬到产品节点，
        #   否则第③步产品行永远空（BTT1174 的 2118/1586/985 就丢在这里）。
        if _rec_pname and len(products) == 1:
            _pd["name"] = _rec_pname
            prod["name"] = _rec_pname
        if _root_meta:
            if _root_meta.get("spec"):
                _pd["spec"] = str(_root_meta.get("spec") or "")
                _pd["spec_source"] = _root_meta.get("spec_source") or ""
            for _nk in ("net_l", "net_w", "net_h"):
                if _root_meta.get(_nk) not in (None, "", 0, 0.0):
                    _pd[_nk] = _root_meta[_nk]
            if _root_meta.get("net_src"):
                _pd["net_src"] = _root_meta["net_src"]
        _roots = prod["roots"]
        _root_src = next((r for r in (prod.get("rows") or [])
                          if isinstance(r, dict) and r.get("_is_product_root")), {})
        if _rn is not None:
            # ★ 2026-11-23（用户实报「产品数量 0 也有问题，兜底数量 1」）：
            #   产品行来自文本 BOM，qty=0 只是「数量待核对」的占位；产品是总装件，
            #   数量不可能为 0。后端统一兜底为 1，前端/导出/ERP 不再各自补。
            _pq = _rn.get("qty", 1)
            try:
                _pq = float(_pq)
            except (TypeError, ValueError):
                _pq = 1
            if _pq <= 0:
                _pq = 1
            _pu = _rn.get("usage", 1)
            try:
                _pu = float(_pu)
            except (TypeError, ValueError):
                _pu = 1
            if _pu <= 0:
                _pu = _pq
            # ★ 2026-11-24：产品是总装件，「用量」就是套数 1 —— 解析期 AI 行把产品
            #   当板材算过面积（test001 的 usage=1.3905 / unit=m2），直接下发会让
            #   产品节点显示「用量 1.3905 平方」。这里有产品证据时统一回套数/个。
            _uunit = _rn.get("usage_unit") or "个"
            if prod.get("_root_is_product"):
                _pu = _pq
                _uunit = "个"
            # 产品行 = 该总装图节点本身：图号/数量/用量/材料费/加工费/工序直接带上，
            # children 提为产品的 children（否则界面出现「餐边柜」上下两行同名）
            _pd.update({
                "qty": _pq, "usage": _pu,
                # ★ 2026-11-21 审查补修：总装图节点自带 make_type（外购成品产品不能被
                #   重写成自制），取不到才用基础值。
                "make_type": _rn.get("make_type") or "自制",
                "usage_unit": _uunit,
                "drawing_no": _rn.get("part_no") or _pfx,
                "erp_material_code": (_rn.get("erp_material_code")
                                      or _pd.get("erp_material_code") or ""),
                "material": _rn.get("material") or _pd.get("material") or "",
                "mat": _rn.get("mat", 0), "labor": _rn.get("labor", 0),
                "hours": _rn.get("hours", 0), "mat_detail": _rn.get("mat_detail"),
                "procs": _prod_proc_norm(_rn.get("procs") or _pd.get("procs") or []),
                # ★ 2026-11-28：产品外廓以解析记录里的合成根为准；`_rn` 可能是
                #   被误当产品的第一层部件行（BTT1174 的床板橫管），不能覆盖真外廓。
                "net_l": ((_root_meta or {}).get("net_l")
                          if (_root_meta or {}).get("net_l") not in (None, "", 0, 0.0)
                          else (_rn.get("net_l")
                                if _rn.get("net_l") not in (None, "", 0, 0.0)
                                else _pd.get("net_l"))),
                "net_w": ((_root_meta or {}).get("net_w")
                          if (_root_meta or {}).get("net_w") not in (None, "", 0, 0.0)
                          else (_rn.get("net_w")
                                if _rn.get("net_w") not in (None, "", 0, 0.0)
                                else _pd.get("net_w"))),
                "net_h": ((_root_meta or {}).get("net_h")
                          if (_root_meta or {}).get("net_h") not in (None, "", 0, 0.0)
                          else (_rn.get("net_h")
                                if _rn.get("net_h") not in (None, "", 0, 0.0)
                                else _pd.get("net_h"))),
                "spec": (str((_root_meta or {}).get("spec") or "")
                         or _rn.get("spec") or _pd.get("spec") or ""),
                "spec_source": ((_root_meta or {}).get("spec_source")
                                or _rn.get("spec_source") or _pd.get("spec_source") or ""),
                # ★ 2026-11-26：图片 BOM 的产品外廓/AI 标记随产品节点下发，
                #   3D 总装与页面“AI 估算”标识需要；只搬已有值，不造假。
                "outline_mm": _rn.get("outline_mm") or _root_src.get("outline_mm"),
                "ai_dims": _rn.get("ai_dims") or _root_src.get("ai_dims"),
                "_estimated": (_rn.get("_estimated") if _rn.get("_estimated") is not None
                               else _root_src.get("_estimated")),
                "_ai_image_bom": (_rn.get("_ai_image_bom") if _rn.get("_ai_image_bom") is not None
                                  else _root_src.get("_ai_image_bom")),
                # ★ 2026-11-23：尺寸证据链随产品节点下发；没有证据的节点一律空尺寸。
                "dim_evidence": _rn.get("dim_evidence") or _root_src.get("dim_evidence") or None,
                # ★ 2026-12-03：net_src 只留一份（上一处重复键会静默丢值），
                #   优先级与上方 spec/net 三维一致：产品行 product_meta → 产品行 → 解析行。
                "net_src": ((_root_meta or {}).get("net_src")
                            or _rn.get("net_src") or _pd.get("net_src") or ""),
                # ★ 2026-11-23：产品行 BOM 模板随产品节点一起下发
                "bom_template_code": _rn.get("bom_template_code") or _pd.get("bom_template_code") or "",
                "bom_template_name": _rn.get("bom_template_name") or _pd.get("bom_template_name") or "",
                "detail": _rn.get("detail") or "",
                # ★ 2026-11-20（P0/P3）：产品行也带配置/版本/来源，供页头与导出使用。
                "config_id": _rn.get("config_id") or "",
                "config_label": _rn.get("config_label") or "",
                "revision": _rn.get("revision") or "",
                "bom_source": _rn.get("bom_source") or "",
                "pmi_ref": _rn.get("pmi_ref") or [],
                "option_set": _rn.get("option_set") or {},
                "variant_attrs": _rn.get("variant_attrs") or {},
                "config_conflict": bool(_rn.get("config_conflict")),
                "bom_level": _rn.get("bom_level") or "product",
                "provenance": _rn.get("provenance") or {},
            })
            # ★ 2026-11-30（BTT1174）：产品「件号」取标题栏根图号，不能取第一个
            #   子装配 BTT1174-01。`_rn` 可能是首层子件，只有记录根/合成根才是权威。
            _pno = str((_root_meta or {}).get("part_no")
                       or (_root_meta or {}).get("code")
                       or (_root_meta or {}).get("drawing_no")
                       or _rec_pno or "").strip()
            if _pno:
                _pd["part_no"] = _pno
                _pd["drawing_no"] = _pno
                prod["part_no"] = _pno
            # 其余根节点（隐式部件「柜体」/并入的「门套横板」/「组装拉手」）继续挂在
            # 产品下，绝不因为「产品行代表本体」而丢行 —— 丢掉就是用户看到的「只剩 3 行」。
            _roots = list(_rn.get("children") or []) + [
                _n for _n in (prod.get("roots") or []) if _n is not _rn]
        # ★ 2026-11-30（BTT1174）：产品件号统一由记录根/合成根决定，必须放在
        #   `_rn` 分支之外 —— 没有根节点时 `_rn` 为空，但产品行仍要显示 BTT1174；
        #   有 `_rn` 时也不能被首个子件 BTT1174-01 覆盖。
        _pno = str((_root_meta or {}).get("part_no")
                   or (_root_meta or {}).get("code")
                   or (_root_meta or {}).get("drawing_no")
                   or _rec_pno or "").strip()
        if _pno:
            _pd["part_no"] = _pno
            _pd["drawing_no"] = _pno
            prod["part_no"] = _pno
        # ★ 2026-11-21（解析时已算好）：产品汇总取 bom_view，不再每次页面加载建树/累加。
        _bv = _get_bom_view()
        _cpv = ((_bv.get("products") or {}).get(_pfx)
                or (_bv.get("products_by_name") or {}).get(str(prod.get("name") or "").strip())
                or {})
        if _cpv:
            _pd["mat"] = float(_cpv.get("mat") or 0)
            _pd["labor"] = float(_cpv.get("labor") or 0)
            _pd["subtotal"] = float(_cpv.get("subtotal") or 0)
            # ★ 2026-11-30（BTT1174）：装配根被重解析冲掉时，bom_view 里落过库的
            #   产品身份/外廓仍是可用回退。只补空值，不覆盖 assemblies 根的权威值。
            if not str(_pd.get("spec") or "").strip() and _cpv.get("spec"):
                _pd["spec"] = str(_cpv.get("spec") or "")
                _pd["spec_source"] = str(_cpv.get("spec_source") or "")
            for _nk in ("net_l", "net_w", "net_h"):
                if _pd.get(_nk) in (None, "", 0, 0.0) \
                        and _cpv.get(_nk) not in (None, "", 0, 0.0):
                    _pd[_nk] = _cpv.get(_nk)
            if not str(_pd.get("net_src") or "").strip() and _cpv.get("net_src"):
                _pd["net_src"] = str(_cpv.get("net_src") or "")
            if not str(_pd.get("part_no") or "").strip() and _cpv.get("part_no"):
                _pd["part_no"] = str(_cpv.get("part_no") or "")
                _pd["drawing_no"] = str(_cpv.get("drawing_no")
                                        or _cpv.get("part_no") or "")
                prod["part_no"] = _pd["part_no"]
            if not str(_pd.get("sort_code") or "").strip() and _cpv.get("sort_code"):
                _pd["sort_code"] = str(_cpv.get("sort_code") or "")
                _pd["sort_name"] = str(_cpv.get("sort_name") or "")
            if not str(_pd.get("bom_template_code") or "").strip() \
                    and _cpv.get("bom_template_code"):
                _pd["bom_template_code"] = str(_cpv.get("bom_template_code") or "")
                _pd["bom_template_name"] = str(_cpv.get("bom_template_name") or "")
            if not (_pd.get("procs") or []) and _cpv.get("procs"):
                _pd["procs"] = list(_cpv.get("procs") or [])
        # ★ 2026-11-23（用户实报「尺寸数据错乱，图纸里面没有数据，不允许出现这样的值」）：
        #   旧实现在这里把产品行 spec/净尺寸**继承给隐式柜体**。柜体没有自己的
        #   dim_evidence，继承后与产品重复 1500/550/900，用户看到两行同尺寸且以为
        #   是图纸数据。现在柜体已折叠为产品本体，不再存在该节点；保留这段说明，
        #   禁止再把产品尺寸透传给任何没有证据的子节点。子节点尺寸只认自己的
        #   spec_source / dim_evidence（板件走 board_geometry）。
        # ★ 2026-11-21（用户口径「前端不参与任何计算」）：产品行的
        #   部件/外购材料/工序/异常行计数全部在这里算好，前端只显示。
        def _count_nodes(_nodes):
            _asm_n = _buy_n = _proc_n = _gap_n = 0
            for _n in _nodes or []:
                if not isinstance(_n, dict):
                    continue
                if _is_buy_node(_n):
                    _buy_n += 1
                else:
                    _asm_n += 1
                if str(_n.get("kind") or "") == "asm":
                    if not _n.get("_phantom"):
                        _proc_n += len(_n.get("procs") or []) or 1
                else:
                    _proc_n += len(_n.get("procs") or [])
                if (_n.get("gap_flags") or {}).get("missing_price"):
                    _gap_n += 1
                _a2, _b2, _p2, _g2 = _count_nodes(_n.get("children") or [])
                _asm_n += _a2
                _buy_n += _b2
                _proc_n += _p2
                _gap_n += _g2
            return _asm_n, _buy_n, _proc_n, _gap_n
        _ca, _cb, _cp, _cg = _count_nodes(_roots)
        _cnt = _cpv.get("counts") if _cpv else None
        if isinstance(_cnt, dict):
            _ca = int(_cnt.get("asm") or 0)
            _cb = int(_cnt.get("buy") or 0)
            # proc / gap 以本接口当前树为准：bom_view 可能是改缺口规则前的旧快照，
            # 继续读它的 counts.gap 会把已不算缺口的部件行又显示出来。
        _pd["counts"] = {"asm": _ca, "buy": _cb, "proc": _cp, "gap": _cg}
        _pd["subtotal"] = round(float(_pd.get("mat") or 0)
                                + float(_pd.get("labor") or 0), 4)
        _missing_erp = not bool(str(_pd.get("erp_material_code") or "").strip())
        if str(_pd.get("name") or "").strip().startswith(("待补充物料", "待补材质")):
            # 缺材质占位行不是 ERP 编码缺口：它要补的是材质/单价，
            # 不能永远以「待确认 erp_material_code」挡在一次性保存里。
            _missing_erp = False
        _pd["gap_flags"] = {
            "missing_price": _is_price_gap(_pd, None, _pd.get("mat_detail")),
            "missing_erp": _missing_erp,
            "cost_missing": False,
        }

        # ★ 2026-11-21（前端零计算）：产品根排序由后端做；前端按数组顺序渲染。
        # ★ 2026-11-25（用户实报「树形表里面只有外购材料」）：原规则把
        #   「组装|拉手|五金|配件」排到第 2 位 → 产品下面第一层就是「组装拉手」，
        #   展开只看到铰链/门吸/电源适配器（全是外购件），柜体（K03…下/上）被排到
        #   后面且默认折叠，界面观感就是「树里只有外购材料」。
        #   恢复旧 bom_tree 口径：柜体级在前，五金/拉手类兜最后。
        def _root_order(_n):
            _nm = str((_n or {}).get("name") or "")
            if _nm == "上柜":
                return 0
            if _nm == "下柜":
                return 1
            if re.search(r"组装|拉手|五金|配件", _nm):
                return 1000
            return 999

        _roots = sorted(_roots, key=_root_order)
        # ★ 2026-11-30（BTT1174 实见）：装配记录里的“产品同名/同图号”节点
        #   与产品根是同一个总装件，不能再作为子部件重复一层。把它的子件提为
        #   产品直属件，节点本身删除；否则界面会出现产品 TT床 下面又一行 TT床。
        _pkey = str(_pd.get("part_no") or prod.get("part_no") or "").strip()
        if _pkey:
            _dedup_roots = []
            for _n in _roots:
                _nk = str((_n or {}).get("part_no") or "").strip()
                if (_n is not _rn and str((_n or {}).get("type") or "") == "assembly"
                        and _nk == _pkey and (_n.get("children") or [])):
                    _dedup_roots.extend(_n["children"])
                    continue
                _dedup_roots.append(_n)
            _roots = _dedup_roots
        # ★ 2026-11-25（用户口径「层级应该得计算成 1，1.1，1.1.1 跟之前一样，在解析的时候就得算出来」）：
        #   `bom_tree.level_path` 解析落库时已算好（1/1.1/1.1.1/1.1.1.1），但本接口是
        #   cad_parse_parts 直查重建，节点上从来没有 level_path → 前端「层级」列只能退
        #   成 level 数字（1/2/3），与界面看到的旧版 1.1.1 口径不一致。
        #   这里按**最终树结构**（含幽灵父上提、丢行补挂、根排序）统一重编号：
        #   产品 = 1，其直属件按顺序 1.1/1.2…，下一层 1.1.1…，level 同步为段数。
        def _renumber_level_path(_nodes, _prefix, _level):
            for _i, _n in enumerate(_nodes or [], 1):
                if not isinstance(_n, dict):
                    continue
                _path = "%s.%d" % (_prefix, _i)
                _n["level"] = _level
                _n["level_path"] = _path
                _renumber_level_path(_n.get("children") or [], _path, _level + 1)
        _renumber_level_path(_roots, "1", 2)
        cur_products.append({
            "prefix": _pfx,
            "name": prod["name"],
            "roots": _roots,
            "pdata": _pd,
        })

    # 4. curParts / curAsms 平铺列表（所有行，前端 buildBomTree 用）
    # ★ 2026-11-17（加载提速）：把服务端派生的 `_ex`（extra_json 解析后的 dict）剔出响应。
    #   它在本函数内部只用三件事：判 kind、给行平铺 _selfmat/_mat_of/_declared_material 等、
    #   上面建树时读 category —— 全部已做完，往下再没人读它。
    #   而它和 extra_json 是同一份内容的两个副本：实测本图 115 行时 _ex 73.1KB +
    #   extra_json 82.1KB = parts 总体积的 62%，前端 grep 全文对 _ex / extra_json 零命中。
    #   删掉它不改任何可见行为，但少传 73KB（原整包 449KB 的 16%）。
    for _r in raw:
        _r.pop("_ex", None)
    cur_parts = [r for r in raw if not (r.get("_manual_added") and r.get("kind") == "asm")]
    # ★ 2026-11-28：人工新增的空部件只补进树（上面 raw 末尾那批），不进下发的 parts ——
    #   装配本体从不入 cad_parse_parts，混进去会让「保存 → 写部件表」把部件当部件落库。
    # ★ 2026-11-25：平铺行同步 level/level_path（与树同源），前端「层级」列在
    #   任何兜底路径（按 parts 渲染）上也是 1 / 1.1 / 1.1.1 口径。
    _path_by_seq = {}
    _parent_by_seq = {}

    def _walk_path(_nodes):
        for _n in _nodes or []:
            if not isinstance(_n, dict):
                continue
            if _n.get("i") is not None:
                _path_by_seq[str(_n["i"])] = (_n.get("level"), _n.get("level_path"))
                # ★ 2026-11-28：平铺 parts 也要拿到树上的真实父键。前端保存用的是
                #   state.parts（不是树节点）；这里不回填，用户选中的宿主到保存时又只剩
                #   一个中文名，同名行仍会挂错。
                _parent_by_seq[str(_n["i"])] = (_n.get("parent"), _n.get("parent_key"))
            _walk_path(_n.get("children") or [])

    for _p in cur_products:
        _walk_path(_p.get("roots") or [])
    for _r in cur_parts:
        _lp = _path_by_seq.get(str(_r.get("seq")))
        if _lp:
            _r["level"], _r["level_path"] = _lp
        elif str(_r.get("kind") or "") == "product":
            # 产品本体行不在 roots 里（它被提为产品节点），平铺行补成 1
            _r["level"], _r["level_path"] = 1, "1"
        _pp = _parent_by_seq.get(str(_r.get("seq")))
        if _pp:
            _r["parent"], _r["parent_key"] = _pp
    cur_asms = [r for r in raw if r["kind"] in ("asm", "product")]
    # ★ 2026-11-26（用户实报「柜体框架组件挂不了工序」）：
    #   cad_parse_parts 只存叶子/材料行，部件本体只存在 cad_parse_result.assemblies_json。
    #   树里虽然按子件 parent 合成了「柜体框架组件」等部件节点，但接口 assemblies 为空 →
    #   前端 findAsm 找不到可回写对象，工序列的「＋工序」点了只会弹「没有可编辑工序」。
    #   这里把落库的部件记录补进返回体，前端按 part_no/name 能找回真实部件；保存时
    #   仍走原 assemblies 清单，不改变 BOM 结构。
    try:
        _db_asms = _parse_record_once().get("assemblies") or []
    except Exception:                                        # noqa: BLE001
        _db_asms = []
    _asm_ids = set()
    for _a in cur_asms:
        for _k in (_a.get("node_key"), _a.get("part_no"), _a.get("name")):
            if str(_k or "").strip():
                _asm_ids.add(str(_k).strip())
    for _a in _db_asms:
        if not isinstance(_a, dict):
            continue
        _nm = str(_a.get("name") or "").strip()
        _pn = str(_a.get("part_no") or "").strip()
        _nk = str(_a.get("node_key") or _pn or _nm).strip()
        if not (_nm or _pn) or any(k in _asm_ids for k in (_nk, _pn, _nm) if k):
            continue
        _row = dict(_a)
        _row.setdefault("node_key", _nk)
        _row.setdefault("part_no", _pn)
        _row.setdefault("name", _nm)
        _row.setdefault("type", "assembly")
        _row.setdefault("kind", "asm")
        _row.setdefault("qty", 1)
        _row.setdefault("processes", list(_row.get("procs") or []))
        cur_asms.append(_row)
        for _k in (_nk, _pn, _nm):
            if _k:
                _asm_ids.add(_k)

    # ★ 2026-11-26（用户实报「判定规则设置了部件工序，BOM 里还是空工序」）：
    #   规则引擎已经把工序写到 assemblies_json，但树里的部件节点是按子件 parent
    #   合成出来的占位节点，建节点时没有把部件自己的 procs 带上去 → 界面永远显示
    #   「＋工序」。这里按 图号/名称 建立部件工序索引，建树后统一回填；显示与落库同源。
    _asm_procs = {}
    # ★ 2026-11-27（用户实报「五金底脚保存不了」）：部件本体只存在
    #   assemblies_json。树节点若是按子件 parent 合成的隐式部件（_phantom），
    #   编码为空 → 后面的 _apply_link_view 会按名称从 erp_bom_link 补一个自动
    #   取号（如 020000003）；而用户在部件分类库写进部件记录的分类码（wjdj）
    #   只存在 assemblies_json。保存本身成功，但每次刷新都显示绑定表的号，
    #   看起来永远没保存。这里把部件记录的编码/状态/分类一并回填到同源树节点，
    #   让显示与落库同源；真实行已有值时不覆盖。
    _asm_meta = {}
    for _a in _db_asms + cur_asms:
        if not isinstance(_a, dict):
            continue
        _nm = str(_a.get("name") or "").strip()
        _pn = str(_a.get("part_no") or "").strip()
        _nk = str(_a.get("node_key") or _pn or _nm).strip()
        _meta = {
            "drawing_no": str(_a.get("drawing_no") or "").strip(),
            "erp_material_code": str(_a.get("erp_material_code") or "").strip(),
            "erp_match_status": str(_a.get("erp_match_status") or "").strip(),
            "sort_code": str(_a.get("sort_code") or "").strip(),
            "sort_name": str(_a.get("sort_name") or "").strip(),
            "make_type": str(_a.get("make_type") or "").strip(),
        }
        _ps = []
        for _p in (_a.get("procs") or _a.get("processes") or []):
            if isinstance(_p, dict):
                _nm_p = str(_p.get("name") or "").strip()
                try:
                    _tm = max(1, int(float(_p.get("times") or 1)))
                except (TypeError, ValueError):
                    _tm = 1
            else:
                _nm_p, _tm = str(_p or "").strip(), 1
            if _nm_p:
                _ps.append({"name": _nm_p, "times": _tm})
        for _k in (_nk, _pn, _nm):
            if _k:
                _asm_meta.setdefault(_k, _meta)
                if _ps:
                    _asm_procs.setdefault(_k, _ps)

    # 部件行自身没有 drawing_no 时，按同图号的明细行补；一份图纸下的件同号。
    _asm_dno = {}
    for _p in cur_parts:
        _d = str(_p.get("drawing_no") or _p.get("drawing_no_db") or "").strip()
        if not _d:
            continue
        for _k in (str(_p.get("node_key") or "").strip(),
                   str(_p.get("part_no") or "").strip(),
                   str(_p.get("name") or "").strip()):
            if _k:
                _asm_dno.setdefault(_k, _d)

    # 5. 根项目节点
    # ★ 缺陷 D 续：产品列必须带 type='product' / product_prefix / level_path，
    #   否则 buildBomTreeFromBackend 的 `prod.type==='product'` 分支永远进不去。
    cur_tree = {
        "name": pdf_name,
        "type": "project",
        "level": 0,
        "level_path": "1",
        "bom_template_code": "", "bom_template_name": "",
        "mat": 0, "labor": 0,
        "children": [dict({
                      "name": p["name"], "prefix": p["prefix"],
                      "type": "product",
                      "product_prefix": p["prefix"],
                      "level": 1, "level_path": "1",
                      "children": p["roots"],
                  }, **{k: v for k, v in (p.get("pdata") or {}).items()
                        if k in ("spec", "spec_source", "net_l", "net_w", "net_h",
                                 "qty", "usage", "usage_unit", "make_type", "material",
                                 "detail", "dim_evidence", "net_src",
                                 # 2026-11-26：图片 BOM 产品外廓/AI 标记随产品节点下发
                                 "outline_mm", "ai_dims", "_estimated", "_ai_image_bom",
                                 "level_fixed",
                                 "mat", "labor", "subtotal", "counts",
                                 "gap_flags", "gap_reason",
                                 "drawing_no", "part_no", "erp_material_code", "procs",
                                 "sort_code", "sort_name", "erp_match_status",
                                 "mat", "labor", "hours", "mat_detail",
                                 "config_id", "config_label", "revision",
                                 "bom_source", "option_set", "variant_attrs",
                                 "bom_level", "provenance",
                                 "bom_template_code", "bom_template_name")})
                     for p in cur_products],
    }

    # 结构骨架建 BOM：产品外廓/件号从 requirements_json.product_meta 回填，
    # 不能让产品行显示第一个子件的规格。
    try:
        _pm_tree = (_req or {}).get("product_meta") or {}
        if _pm_tree:
            for _pn in (cur_tree.get("children") or []):
                if str(_pn.get("type") or "") != "product":
                    continue
                for _k in ("part_no", "drawing_no", "spec", "spec_source",
                           "net_l", "net_w", "net_h", "net_src"):
                    if _pm_tree.get(_k) not in (None, ""):
                        _pn[_k] = _pm_tree[_k]
                _pj = (_pn.get("pdata") if isinstance(_pn.get("pdata"), dict) else None)
                if _pj:
                    for _k in ("part_no", "drawing_no", "spec", "spec_source",
                               "net_l", "net_w", "net_h", "net_src"):
                        if _pm_tree.get(_k) not in (None, ""):
                            _pj[_k] = _pm_tree[_k]
    except Exception:                                            # noqa: BLE001
        pass

    # 把 assemblies_json 里的部件编码/分类/工序回填到树节点（只补空；隐式部件以部件记录为准）。
    def _attach_asm_procs(_n):
        if not isinstance(_n, dict):
            return
        if _n.get("kind") == "asm" or _n.get("type") == "assembly":
            _keys = (str(_n.get("node_key") or "").strip(),
                     str(_n.get("part_no") or "").strip(),
                     str(_n.get("name") or "").strip())
            _meta = next((_asm_meta[k] for k in _keys if k and _asm_meta.get(k)), None)
            if _meta:
                _synth = bool(_n.get("_phantom")) or _n.get("i") is None
                for _f in ("drawing_no", "erp_material_code", "erp_match_status",
                           "sort_code", "sort_name", "make_type"):
                    _v = str(_meta.get(_f) or "").strip()
                    if _v and (_synth or not str(_n.get(_f) or "").strip()):
                        _n[_f] = _v
            if not str(_n.get("drawing_no") or "").strip():
                _n["drawing_no"] = next(
                    (_asm_dno[k] for k in _keys if k and _asm_dno.get(k)), "")
            _hit = next((_asm_procs[k] for k in _keys if k and _asm_procs.get(k)), None)
            if _hit:
                if not (_n.get("procs") or _n.get("processes")):
                    _n["procs"] = [dict(_p) for _p in _hit]
                    _n["processes"] = [str(_p.get("name") or "") for _p in _hit
                                       if str(_p.get("name") or "").strip()]
                _n["process_basis"] = "assemblies_json（规则引擎落库）"
        for _c in (_n.get("children") or []):
            _attach_asm_procs(_c)

    _attach_asm_procs(cur_tree)

    # ★ 2026-11-21（用户实报「上柜/下柜没有出来尺寸」）：
    #   产品行的 extra_json 里若带 assembly_dims（上/下柜分段尺寸），要落到树里的
    #   同名装配节点，否则界面「净长/净宽/净高」三列只能是空的。数据由解析期的
    #   侧板分界（cad_board_dims）或一次性回填写入，不在前端猜。
    try:
        _prod_rows = {}
        for _r in raw:
            _is_prod = bool(_r.get("_is_product_row")) or str(_r.get("kind") or "") == "product"
            if not _is_prod:
                _ex0 = _r.get("extra_json")
                if isinstance(_ex0, str):
                    try:
                        _ex0 = json.loads(_ex0)
                    except Exception:                      # noqa: BLE001
                        _ex0 = {}
                _is_prod = bool((_ex0 or {}).get("_is_product_row")) if isinstance(_ex0, dict) else False
            # 旧库产品行没有 kind='product'，而是 seq=0 的 asm 行；按 seq 兜底。
            if not _is_prod and _r.get("seq") == 0:
                _is_prod = True
            if _is_prod:
                _prod_rows[str(_r.get("name") or "").strip()] = _r
        for _p in cur_products:
            _pname = str(_p.get("name") or "").strip()
            _pr = _prod_rows.get(_pname)
            if not _pr:
                continue
            _ex = _pr.get("extra_json")
            if isinstance(_ex, str):
                try:
                    _ex = json.loads(_ex)
                except Exception:                          # noqa: BLE001
                    _ex = {}
            _ad = (_ex.get("assembly_dims") if isinstance(_ex, dict) else None) or {}
            if not isinstance(_ad, dict):
                continue
            for _c in (_p.get("roots") or []):
                if not isinstance(_c, dict):
                    continue
                _d = _ad.get(str(_c.get("name") or "").strip())
                if not isinstance(_d, dict):
                    continue
                _c["spec"] = str(_d.get("spec") or "").strip() or _c.get("spec")
                for _ax in ("net_l", "net_w", "net_h"):
                    if _d.get(_ax) not in (None, ""):
                        _c[_ax] = _d.get(_ax)
                _c["spec_source"] = str(_d.get("source") or "cad_front_section")
                _c["dim_evidence"] = {"assembly_section": str(_d.get("basis") or "")}
    except Exception as _ade:                                # noqa: BLE001
        print("[cad_parse_parts/tree] 装配段尺寸补齐失败：%r" % (_ade,))

    # 统计
    # ★ 2026-11-24 用户口径：分类只有「部件 / 材料 / 工序」，所有构件统一叫「部件」。
    #   `_kind` 只产出 mat/part；旧界面把 part 单列、部件数恒 0 —— 现在
    #   part（自制板件 + 外购五金）一律算**部件**，另给工序数（各行 procs 条目合计）。
    # ★ 2026-11-30（SJ酒店1 多产品实测）：cad_parse_parts 只存叶子/材料行，
    #   产品节点是 cur_tree 里合成的，raw 里没有 kind=product → 旧公式恒 0。
    #   界面「产品数」读 stats.products，4 个产品会显示成 0。先数树，再兜底 raw。
    n_prod = sum(1 for _c in (cur_tree.get("children") or [])
                 if isinstance(_c, dict) and _c.get("type") == "product")
    if n_prod == 0:
        n_prod = sum(1 for r in raw if r["kind"] == "product")
    n_asm = sum(1 for r in raw if r["kind"] == "asm")
    n_part = sum(1 for r in raw if r["kind"] == "part")
    n_mat = sum(1 for r in raw if r["kind"] == "mat")
    n_proc = 0
    for r in raw:
        _pr = (r.get("_ex") or {}).get("procs") or []
        if isinstance(_pr, list):
            n_proc += len(_pr)

    # ★ 2026-11-25（用户口径「解析过程有些重复操作可以删除，共用代码以及输出结果」）：
    #   树节点也要挂材质显示名（前端「材质」列渲染的是 tree，不是平铺 parts）。
    #   旧写法逐节点 `attach_mat_display([node])` —— 同一材料（刨花板 t=18 之类）在树里
    #   出现十几次就查库十几次。现在**共享一份** {材料键: 显示名}（来自平铺行那次富化），
    #   每个键只查一次库；节点只赋值不查库，miss 的键才回退单点补齐。
    _disp_map = {}
    try:
        _disp_map = m.material_display_map([r.get("material") for r in raw])
    except Exception as _mde0:                                   # noqa: BLE001
        print("[cad_parse_parts/tree] 材质显示名映射构建失败：%r" % (_mde0,))

    def _walk_mat_disp(_nodes):
        for _nd in _nodes or []:
            if not isinstance(_nd, dict):
                continue
            _k = str(_nd.get("material") or "").strip()
            if _k:
                _v = _disp_map.get(_k)
                if _v is None:
                    # 树节点材料不在平铺行里（理论不该有）：单点补一次，仍不逐节点查库
                    try:
                        m.attach_mat_display([_nd])
                        _v = _nd.get("_mat_disp")
                    except Exception:                            # noqa: BLE001
                        _v = None
                    _disp_map[_k] = _v
                if _v:
                    _nd["_mat_disp"] = _v
            _walk_mat_disp(_nd.get("children") or [])

    try:
        _walk_mat_disp([cur_tree])
    except Exception as _mde:                                    # noqa: BLE001
        print("[cad_parse_parts/tree] 材质显示名补齐失败：%r" % (_mde,))

    # ★ 2026-11-25（用户实报「部件的加工费都没看到」）：部件的开料/封边/排钻钱是记在
    #   它下面的基材/封边条子行上的（工序移挂基材 8 处），部件行自己是 0 → 界面「部件」
    #   行材料费/加工费全显示 ¥0.00，看着像没算钱。这里自底向上把子行成本汇总回父行：
    #   **只对自身成本为 0 的父行汇总**（产品行、已算过钱的装配行原样不动，不会重复加）。
    #   前端只渲染，不做任何求和。
    def _rollup_child_cost(_nd, _depth=0):
        if not isinstance(_nd, dict) or _depth > 12:
            return
        for _c in (_nd.get("children") or []):
            _rollup_child_cost(_c, _depth + 1)
        _kids = _nd.get("children") or []
        if not _kids:
            return
        try:
            _own_m = float(_nd.get("mat") or 0)
            _own_l = float(_nd.get("labor") or 0)
        except (TypeError, ValueError):
            _own_m = _own_l = 0.0
        if _own_m or _own_l:
            return                      # 自身已有成本：不覆盖、不重复汇总
        _m = _l = 0.0
        for _c in _kids:
            try:
                _m += float((_c or {}).get("mat") or 0)
                _l += float((_c or {}).get("labor") or 0)
            except (TypeError, ValueError):
                pass
        if _m or _l:
            _nd["mat"] = round(_m, 4)
            _nd["labor"] = round(_l, 4)
            _nd["subtotal"] = round(_m + _l, 4)
            _nd["_cost_rolled"] = True   # 界面可据此提示「含子行」

    try:
        _rollup_child_cost(cur_tree)
    except Exception as _rce:                                    # noqa: BLE001
        print("[cad_parse_parts/tree] 子行成本汇总失败：%r" % (_rce,))

    # ★ 2026-11-27（用户口径「保存后要有统计页、点筛选也要分类汇总」）：
    #   汇总全部在后端算，前端只渲染。金额口径：
    #   · 行金额只认「自身成本」（被子行汇总覆盖的 _cost_rolled 行不再重复加）；
    #   · 产品金额按子树累计明细，父子不重复；
    #   · 工序不是独立行，按 display_procs 的次数/金额汇总。
    def _flatten_stat_nodes(_node, _out, _depth=0):
        if not isinstance(_node, dict) or _depth > 12:
            return
        _out.append(_node)
        for _ch in (_node.get("children") or []):
            _flatten_stat_nodes(_ch, _out, _depth + 1)

    def _own_amount(_node):
        if _node.get("_cost_rolled"):
            return 0.0
        try:
            return float(_node.get("subtotal") or 0)
        except (TypeError, ValueError):
            return 0.0

    def _node_qty(_node, _group):
        try:
            if _group == "材料" and _node.get("usage") not in (None, "", 0):
                return float(_node.get("usage") or 0)
            return float(_node.get("qty") or 0)
        except (TypeError, ValueError):
            return 0.0

    def _product_amount(_node):
        _amt = 0.0
        for _ch in (_node.get("children") or []):
            if not isinstance(_ch, dict):
                continue
            if str(_ch.get("gap_group") or "") == "产品":
                continue
            _amt += _own_amount(_ch) + _product_amount(_ch)
        return _amt


    _is_img_bom = any(bool(r.get("_ai_image_bom")) for r in raw if isinstance(r, dict))
    _resp = {
        "ok": True,
        "pdf_name": pdf_name,
        "product_name": (cur_products[0].get("name") if cur_products else pdf_name) or pdf_name,
        "parts": cur_parts,          # ★ curParts 直接 = cad_parse_parts 行
        "assemblies": cur_asms,
        "tree": cur_tree,
        # ★ 2026-11-17（BOM 结构确认页加载提速，第一刀）删掉 "curProducts"：
        #   它和 products 是同一份对象，序列化后原样多传一遍（本图 115 行时 73.8KB，
        #   占整包 449KB 的 16%）；前端 renderBomGrid 用的是 r.tree + 本地
        #   buildBomTree() 自建的 curProducts，全站零处读 r.curProducts。
        # ★ 第二刀删掉 "products"：后端建树中间结构（prefix/name/roots/pdata），
        #   实测与本图 tree 各 63.8KB —— 同一批产品的两套表示，前端只用 r.tree，
        #   web/index.html 里对 products 的引用只有 stats.products（数字）。
        "source": "img" if _is_img_bom else "cad_parse_parts直查",
        "stats": {
            "parts": n_part, "assemblies": n_asm,
            "materials": n_mat, "products": n_prod,
            "total": len(raw),
            "gaps": 0,
        },
        "gap_materials": [], "gap_processes": [],
        # ★ 2026-11-27：分类汇总（后端算好，前端只渲染；点筛选/保存后直接读这份）
        "stats_cat": {},
        "order_no": "", "norm": {"changed": False},
        # ★ 2026-11-25：读时被「AI 臆造行」规则隐藏的行（只影响展示，库内仍在）。
        "ai_dropped": _ai_dropped,
    }

    # ★ 2026-11-25：详情页「重新解析」参数由后端回溯，不把路径判定和扩展名规则复制到前端。
    try:
        _resp["reparse"] = _reparse_info(pdf_name)
    except Exception as _rpe:                                # noqa: BLE001
        _resp["reparse"] = {"ready": False, "path": "", "mode": "vlm",
                            "msg": "回溯原始图纸失败：%s" % str(_rpe)[:120]}
        print("[cad_parse_parts/tree] 重新解析参数回溯失败：%r" % (_rpe,))

    # ★ 2026-11-25：第②步卡片与管道节点要显示真实秒数，时间从该图的落盘解析日志取。
    try:
        _resp["parse_run"] = _parse_run_info(pdf_name)
    except Exception as _pre:                                # noqa: BLE001
        _resp["parse_run"] = {}
        print("[cad_parse_parts/tree] 解析秒数回溯失败：%r" % (_pre,))

    # ★ 2026-11-09 修「解析完没有图框和图片」：前端 openBom() 优先走本直查接口，
    #   但本接口只产 parts/tree —— 没有 images / images_info / gaps / sort_options
    #   等展示字段，前端 `curImgs=normImgs(r)` 拿到空数组 → 图纸大图一整栏空白
    #   （实测 275G11C18：record 有 4 张帧图且 /api/img 可取到 217852 字节 PNG，
    #    直查却返回 0 张）。缺口栏、类型下拉、工序单价同理全空。
    #   口径：parts/tree/assemblies/products 仍以 cad_parse_parts 直查为准。
    #   ⚠ 不要图省事直接调 record()：实测全量建树 + 缓存层要 15~32s，会把 BOM 页
    #   拖成半分钟。这里只跑 record 的轻量纯计算段（实测 _record_images 0.03s、
    #   _record_gaps 首击 1.4s/热态 0.05s、sort_index 1.1s、主数据单行 0.01s）。
    #   各段独立 try：任一失败都不影响直查主流程。
    try:
        # 复用缓存签名阶段已经扫好的图片清单，避免同一请求重复扫盘 / 读图框元数据。
        if _pre_imgs is not None:
            _imgs, _img_no, _img_name = _pre_imgs
        else:
            _imgs, _img_no, _img_name = _record_images(pdf_name)
        _resp["images"] = _imgs
        _resp["images_info"] = [
            {"url": u, "no": _img_no.get(u, ""), "name": _img_name.get(u, "")}
            for u in _imgs]
    except Exception as _re:                                    # noqa: BLE001
        print("[cad_parse_parts/tree] 图纸大图补齐失败：%r" % (_re,))

    try:
        _rec = _parse_record_once()
        # ★ 2026-11-25（去重）：这里只要 `norm_ch`（归一化补了多少处标识）。
        #   旧写法还顺手 `attach_mat_display(_parts_r)` —— 结果从未被任何地方使用
        #   （响应里只有 cur_parts/cur_tree），纯属同一次请求里的第 4 遍材料富化作答。
        _parts_r, _asms_r, _norm_ch = _normalize_record(pdf_name, _rec)
        _gm, _gp, _grows, _ngaps, _ono, _pp = _record_gaps(pdf_name, cur_parts)
        # ★ 2026-11-25b：订单号权威源是 drawing_master（db_save_order_no / db_load_order_no），
        #   解析记录里的 order_no 列可能为空（重落库/克隆记录后尤其明显）。
        # ★ 2026-11-30（用户实报「test1 改成 test 保存后页面还是 test1」）：
        #   原逻辑只在 _ono 为空时才读 DB → 解析记录里留着旧的 test1 时，
        #   DB 的新值 test 永远被遮住。现在 DB 有值就优先，DB 空才回退记录值。
        if _ono_db:
            _ono = _ono_db
        elif not str(_ono or "").strip():
            try:
                _ono = str(m.load_drawing_order_no(pdf_name) or "").strip() or _ono
            except Exception:                                    # noqa: BLE001
                pass
        _resp.update({"gaps": _grows, "gap_materials": _gm,
                      "gap_processes": _gp, "order_no": _ono,
                      "proc_prices": _pp,
                      "norm": {"changed": bool(_norm_ch),
                               "items": [str(x) for x in _norm_ch[:20]],
                               "msg": ("已补全 %d 处缺失标识" % len(_norm_ch))
                                      if _norm_ch else ""}})
        _resp["stats"]["gaps"] = _ngaps
    except Exception as _re:                                    # noqa: BLE001
        # 影响业务数字：缺口数 / 工序价目 / 归一化结果都在这里补齐，
        # 失败会让界面上的 gaps 与价格悄悄变成 0，必须带堆栈。
        _api_log.warning("[cad_parse_parts/tree] 缺口/工序价目补齐失败：%r", _re,
                     exc_info=True)

    try:
        from business_logic.biz_erp_autocode import sort_index
        _idx = sort_index()
        _c2n = {str(x.get("fsortcode") or "").strip(): str(x.get("fsortname") or "").strip()
                for x in _idx.get("rows", []) if x.get("fsortcode")}
        _resp["sort_options"] = _sort_options_from_index(_idx)
        for _p in cur_parts:                 # 类型列显示中文名（与 record 同口径）
            _p["sort_name"] = _c2n.get(str(_p.get("sort_code") or "").strip(), "")
    except Exception as _re:                                    # noqa: BLE001
        print("[cad_parse_parts/tree] 分类清单补齐失败：%r" % (_re,))

    # ★ 2026-11-28（用户口径「单位都得是下拉，前端显示名称、入库编码」）：
    #   单位字典是后端主数据，随 BOM 树一次性下发；前端只把 code→name 画成下拉，
    #   不维护第二份单位表，也不在前端做中文→编号的猜测。
    try:
        from business_logic import biz_unit as _bu
        _resp["unit_options"] = _bu.unit_options()
        _resp["unit_name_to_code"] = _bu.alias_map()
    except Exception as _re:                                    # noqa: BLE001
        print("[cad_parse_parts/tree] 单位字典下发失败：%r" % (_re,))

    try:
        from business_logic import biz_bom_template as _bt
        _resp["bom_template_options"] = [
            {"code": str(r.get("fbomtempcode") or ""),
             "name": str(r.get("fbomtempname") or r.get("fbomtempcode") or "")}
            for r in (_bt.list_bom_template(limit=10000).get("rows") or [])]
    except Exception as _re:                                    # noqa: BLE001
        print("[cad_parse_parts/tree] BOM模板选项补齐失败：%r" % (_re,))

    try:
        with _mc.engine().connect() as _c:
            _dm = _c.execute(_txt(
                "SELECT product_name, page_count FROM drawing_master "
                "WHERE pdf_name=:k"), {"k": pdf_name}).mappings().first()
        if _dm:
            _resp["product_name"] = _dm["product_name"] or pdf_name
            _resp["page_count"] = _dm["page_count"]
    except Exception as _re:                                    # noqa: BLE001
        print("[cad_parse_parts/tree] 产品名补齐失败：%r" % (_re,))

    # ★ 2026-11-20（用户实报「类型都没取到」「图号应该都是一个」）：
    #   产品名解析完后再落类型（否则「餐边柜」行拿不到标题栏产品名，会被当部件）；
    #   单产品图框全部行统一 drawing_no，part_no 行键保持不动。
    try:
        from business_logic.biz_erp_types import assign_erp_types, unify_single_drawing_no
        _pnm = str(_resp.get("product_name") or "").strip()
        _dno = ""
        # ★ 2026-11-20（用户实报「俩边图号没有对应上」）：
        #   右侧图纸抽屉显示的「图号 T209F01V1」来自 images_info.no（图框标题栏图号），
        #   才是这张图的来源图号；K03QQ3818下/K03QQ3819上 是产品编号，不是图号。
        #   单张图/同号多图框时，直接用图框 no 做 drawing_no，不再先拿产品行 part_no。
        _frame_nos = []
        for _info in (_resp.get("images_info") or []):
            if not isinstance(_info, dict):
                continue
            _v = str(_info.get("no") or "").strip()
            if _v and _v not in _frame_nos:
                _frame_nos.append(_v)
        # ★ 2026-11-21：图纸帧图缓存可能被清理/重建，images_info 为空时图号不能跟着丢
        #   （否则又会回退成产品编号 K03QQ3818下…）。图框清单表里还留着标题栏图号。
        if not _frame_nos:
            try:
                from backend.dal.biz_parse_persist import db_load_frame_meta
                _fm = db_load_frame_meta(pdf_name, "frame_nos") or {}
                for _v in (_fm.get("nos") or []):
                    _v = str(_v).strip()
                    if _v and _v not in _frame_nos:
                        _frame_nos.append(_v)
            except Exception:                                  # noqa: BLE001
                pass
        # ★ 2026-12-01：多图框（BTT1174 25 框）不是一个来源号，禁止把空白行
        #   统一成首个子件 BTT1174-01；每个部件只认自己图框图号。
        _multi_frame = len(_frame_nos) > 1
        if len(_frame_nos) == 1:
            _dno = _frame_nos[0]
        if not _dno and not _multi_frame:
            for _p in cur_parts:
                _v = str(_p.get("drawing_no") or "").strip()
                # 产品名兜底值不是图号；不能把它当标题栏图号再统一给全表。
                if _v and not (_pnm and _v == _pnm):
                    _dno = _v
                    break
        # 旧库只有产品装配行的 part_no 存着标题栏图号 → 单产品时用它统一
        if not _dno and not _multi_frame:
            for _p in cur_parts:
                if (str(_p.get("name") or "").strip() == _pnm
                        and str(_p.get("part_no") or "").strip()):
                    _pn2 = str(_p.get("part_no") or "").strip()
                    if _pnm and _pn2 == _pnm:
                        continue
                    _dno = _pn2
                    break
        # ★ 2026-11-20：新版 CAD 解析没有产品行，但上/下柜部件行的 part_no
        #   就是标题栏两段图号（K03QQ3818下 / K03QQ3819上）；单张图只有一个来源，
        #   拼成一个 drawing_no，不能再让每行回退自己的 part_no。
        if not _dno and not _multi_frame:
            _dnos = []
            _stack = [cur_tree]
            while _stack:
                _n = _stack.pop(0)          # 按树的前后顺序，图号不因 DFS 倒序
                if not isinstance(_n, dict):
                    continue
                if str(_n.get("type") or "").lower() in ("assembly", "asm"):
                    _no = str(_n.get("part_no") or "").strip()
                    if re.match(r"^[A-Z0-9]{5,}(上|下)?$", _no) and _no not in _dnos:
                        _dnos.append(_no)
                _stack.extend(_n.get("children") or [])
            if _dnos:
                _dno = " ".join(_dnos)
        _ptree = ([{"name": _pnm, "drawing_no": _dno, "is_product": True}]
                  if _pnm else [])
        _idx2 = locals().get("_idx") or {}
        # ★ 2026-11-25（用户实报「类别列只显示编号、像没分类」）：_idx 在部分分支没
        #   取到 → code2name 为空 → 已落库的分类（001/020）回显不出中文名。
        #   index 为空时补一次（sort_index 自带缓存，不额外压库）。
        if not (_idx2.get("rows")):
            try:
                from business_logic.biz_erp_autocode import sort_index as _si2
                _idx2 = _si2() or {}
            except Exception:                          # noqa: BLE001  # silent-by-design
                _idx2 = {}
        assign_erp_types(cur_parts, product_name=_pnm, product_tree=_ptree, index=_idx2)
        # ★ 2026-12-01（用户实报「BOM 树明明有分类，处理全部缺口仍报缺」）：
        #   旧库的 sort_code 可能是空的，但树接口已按 craft_rules 命中了最终分类；
        #   这份分类是解析定稿，不是「待人工确认」的临时推断。库值空时把它同步到
        #   `_db_sort` / `sort_code_db`，缺口判定和表格 ERP 类别使用同一份值，
        #   不再出现「树上有通用部件、缺口还说没有分类」的两套口径。
        def _promote_rule_sort(_rows):
            for _r in (_rows or []):
                if not isinstance(_r, dict):
                    continue
                if str(_r.get("_db_sort") or "").strip():
                    continue
                _sc = str(_r.get("sort_code") or "").strip()
                _src = str(_r.get("sort_source") or "").strip()
                if _sc and _src.startswith("ERP规则"):
                    _r["_db_sort"] = _sc
                    _r["sort_code_db"] = _sc
        _promote_rule_sort(cur_parts)
        # ★ 2026-11-26：图号展示归一只改显示；缺口判定必须用归一前的源值，
        #   否则单产品图框「把每行补成产品图号」会把真实缺图号洗成 0 缺口。
        for _gp in cur_parts:
            _gp["drawing_no_db"] = str(_gp.get("drawing_no") or "").strip()
        if not _multi_frame:
            unify_single_drawing_no(cur_parts, product_tree=_ptree, title_drawing_no=_dno,
                                    source_file=str(_resp.get("pdf_name") or pdf_name or ""),
                                    product_name=_pnm, frame_nos=_frame_nos)
        # B 口径：标题栏没有真图号时，DWG 文件名就是可追溯的来源图纸号；
        # 缺口判定读 drawing_no_db，这里把它同步成来源文件名，避免“展示有值、缺口仍报”两套。
        for _gp in cur_parts:
            # 单产品图框的图号可能是读接口按标题栏/来源文件补出来的；源值列不能
            # 因为旧库这一列为空就继续报缺，否则展示有值、缺口仍 8 行。
            if (not str(_gp.get("drawing_no_db") or "").strip()
                    and str(_gp.get("drawing_no") or "").strip()):
                _gp["drawing_no_db"] = str(_gp.get("drawing_no") or "").strip()
        # 树节点（产品/部件）与 cur_parts 是两份对象：类型/图号也要落到
        # 树节点上，否则「下柜/上柜/组装拉手」这些装配行仍然空白。
        _tree_parts, _tree_asms = [], []
        def _walk_type_nodes(nodes):
            for _n in nodes or []:
                if not isinstance(_n, dict):
                    continue
                _ty = str(_n.get("type") or "").strip().lower()
                if _ty == "product":
                    _n["_is_product_row"] = True
                    _tree_parts.append(_n)
                elif _ty in ("assembly", "asm"):
                    _tree_asms.append(_n)
                elif _ty in ("part", "mat"):
                    _tree_parts.append(_n)
                _walk_type_nodes(_n.get("children"))
        _walk_type_nodes((_resp.get("tree") or {}).get("children"))
        # ★ 2026-12-01（BTT1174 实报「产品 TT床 ERP 编码空、处理全部缺口漏了产品」）：
        #   build_tree 的产品节点与 cur_products 是两份对象，产品资料推送的品号
        #   CP001000009 已在 erp_goods_info/erp_bom_link 里，但直查接口从未调用
        #   _attach_product_erp → 产品节点 ERP 编码恒空、gap_flags.missing_erp 恒真，
        #   页面显示“补 ERP 编码”，但一次性保存的复核树里产品其实已经有号。
        #   这里在树节点上补一次（只补空，不覆盖人工绑定）。
        try:
            _attach_product_erp(_resp.get("tree"), pdf_name, parts=cur_parts)
        except Exception as _pae:                              # noqa: BLE001
            print("[cad_parse_parts/tree] 产品 ERP 编码回填失败：%r" % (_pae,))
        if _tree_parts or _tree_asms:
            assign_erp_types(_tree_parts, _tree_asms, product_name=_pnm,
                             product_tree=_ptree, index=_idx2)
            _promote_rule_sort(_tree_parts + _tree_asms)
            if not _multi_frame:
                unify_single_drawing_no(_tree_parts, _tree_asms, product_tree=_ptree,
                                        title_drawing_no=_dno,
                                        source_file=str(_resp.get("pdf_name") or pdf_name or ""),
                                        product_name=_pnm)
            for _tn in _tree_parts + _tree_asms:
                if (not str(_tn.get("drawing_no_db") or "").strip()
                        and str(_tn.get("drawing_no") or "").strip()):
                    _tn["drawing_no_db"] = str(_tn.get("drawing_no") or "").strip()
        # ★ 2026-11-30：树节点不再按“是否隐式/是否有独立记录”分叉。
        #   每一行都按自身真实类型走同一个 craft_rules 入口；产品按产品规则，
        #   部件按部件或材料规则，BOM 模板与工序也由同一引擎补。
        try:
            from business_logic.bom_rules import apply_rule_fields as _tree_rule_fields
            from business_logic.biz_bom_template import name_map as _tree_tpl_names
            _tree_tpl_map = _tree_tpl_names() or {}
            _tree_rule_rows, _tree_rule_products = [], []

            def _collect_rule_nodes(_nodes):
                for _n in _nodes or []:
                    if not isinstance(_n, dict):
                        continue
                    _ty = str(_n.get("type") or "").strip().lower()
                    _kd = str(_n.get("kind") or "").strip().lower()
                    if _ty == "product":
                        _n["_is_product_row"] = True
                        _tree_rule_products.append(_n)
                    # 材料行不参与产品/部件三类主字段，避免把材料规则误挂到树节点。
                    if _ty != "project" and _kd != "mat":
                        _tree_rule_rows.append(_n)
                    _collect_rule_nodes(_n.get("children"))

            _collect_rule_nodes((_resp.get("tree") or {}).get("children"))
            if _tree_rule_products:
                assign_erp_types(_tree_rule_products, [], product_name=_pnm,
                                 product_tree=_ptree, index=_idx2)
            for _n in _tree_rule_rows:
                _tree_rule_fields(_n, clear=False)
                _tpl = str(_n.get("bom_template_code") or "").strip()
                if _tpl:
                    _n["bom_template_name"] = _tree_tpl_map.get(_tpl) or _tpl
        except Exception as _tre:
            print("[cad_parse_parts/tree] 树节点规则落值失败（不影响读取）：%r" % (_tre,))
        # ★ 2026-12-01：产品节点编码补齐/缺失后，gap_flags 必须在同一份节点上重算；
        #   否则产品编码已填、页面仍挂「缺 ERP」，或产品缺号又不进缺口统计。
        #   这里再补一次：assign_erp_types / apply_rule_fields 之后节点可能被重算，
        #   产品编码必须在最终节点上落住。
        try:
            _attach_product_erp(_resp.get("tree"), pdf_name, parts=cur_parts)
        except Exception as _pae2:                             # noqa: BLE001
            print("[cad_parse_parts/tree] 产品 ERP 编码二次回填失败：%r" % (_pae2,))
        for _pn in (_resp.get("tree") or {}).get("children") or []:
            if not isinstance(_pn, dict):
                continue
            if str(_pn.get("type") or "").strip() not in ("product", "外购成品"):
                continue
            _pcode = str(_pn.get("erp_material_code") or "").strip()
            _gf_p = dict(_pn.get("gap_flags") or {})
            _gf_p["missing_erp"] = not bool(_pcode)
            _pn["gap_flags"] = _gf_p
            if _pcode:
                _pn["gap_fields"] = [x for x in (_pn.get("gap_fields") or [])
                                     if not (isinstance(x, dict)
                                             and x.get("field") == "erp_material_code")]
                _pn["withheld"] = [
                    x for x in (_pn.get("withheld") or [])
                    if not (isinstance(x, dict)
                            and str(x.get("field") or "") == "erp_material_code")]
                if str((_pn.get("decision") or {}).get("field") or "") == "erp_material_code":
                    _pn["decision"] = {}
        # 产品行 pdata 与树节点是两份对象：把树节点的 ERP 类别/图号回灌 pdata，
        # 产品行的「类型」列才显示「餐边柜」而不是兜底「产品」。
        _prod_nodes = [n for n in ((_resp.get("tree") or {}).get("children") or [])
                       if isinstance(n, dict)]
        for _cp in (locals().get("cur_products") or []):
            _pd = _cp.get("pdata") or {}
            _hit = next((n for n in _prod_nodes
                         if str(n.get("name") or "").strip() == str(_cp.get("name") or "").strip()
                         or str(n.get("name") or "").strip() == str(_cp.get("prefix") or "").strip()
                         or str(n.get("part_no") or "").strip() == str(_cp.get("prefix") or "").strip()),
                        None)
            if _hit:
                for _k in ("sort_code", "sort_name", "drawing_no"):
                    if _hit.get(_k) and not _pd.get(_k):
                        _pd[_k] = _hit[_k]
        # ★ 2026-11-25（用户实报「类别列只显示编号、像没分类」）：名字表必须取全量
        #   类别库 —— _idx2 在部分分支只有子集（缺少 001/020），按它回显会让已落库的
        #   分类只剩编号。sort_index 自带缓存，这里取一次即可。
        _c2n2 = {str(x.get("fsortcode") or "").strip(): str(x.get("fsortname") or "").strip()
                 for x in (_idx2.get("rows") or []) if x.get("fsortcode")}
        try:
            from business_logic.biz_erp_autocode import sort_index as _si3
            for _x3 in (_si3().get("rows") or []):
                _c3 = str(_x3.get("fsortcode") or "").strip()
                if _c3 and _c3 not in _c2n2:
                    _c2n2[_c3] = str(_x3.get("fsortname") or "").strip()
        except Exception:                              # noqa: BLE001  # silent-by-design
            pass
        for _p in cur_parts:
            _s3 = _c2n2.get(str(_p.get("sort_code") or "").strip(), "")
            if _s3:
                _p["sort_name"] = _s3
        for _p in _tree_parts:
            _s3 = _c2n2.get(str(_p.get("sort_code") or "").strip(), "")
            if _s3:
                _p["sort_name"] = _s3
    except Exception as _te:                                     # noqa: BLE001
        print("[cad_parse_parts/tree] ERP 类型/图号补值失败：%r" % (_te,))

    # ★ 2026-11-21（用户口径「前端不参与任何计算」）：
    #   行级小计、缺价/缺 ERP 判定、下游异常数、页头汇总全部在这里算成 JSON 字段。
    #   前端只做字段取值和 HTML 渲染，不再判断 mat_detail / 拼 gap_materials。
    def _cost_for_row(_r):
        _pcm = _get_bom_view().get("parts") or {}
        return (_pcm.get(str(_r.get("node_key") or "").strip())
                or _pcm.get(str(_r.get("part_no") or "").strip())
                or _cost_by_key.get(str(_r.get("node_key") or ""))
                or _cost_by_key.get(str(_r.get("part_no") or ""))
                or {})

    # ★ 2026-11-26（用户口径「异常提醒是不是没有统一入口，让它闭环在解析时检查」）：
    #   行级缺口判定统一到 business_logic.biz_row_gap；本接口不再维护第二套规则。
    #   解析落库时 precompute_bom_view 已用同一入口算好 gap_fields；这里按当前成本/编码
    #   再跑一次同一入口，覆盖“补完价 / 绑完码但还没重新解析”的旧快照。
    from business_logic.biz_row_gap import apply_row_gaps as _apply_row_gaps

    _gap_costs = {}
    for _r in cur_parts:
        _c = _cost_for_row(_r)
        _r["mat"] = round(float(_c.get("mat") or 0), 4)
        _r["labor"] = round(float(_c.get("labor") or 0), 4)
        _r["hours"] = round(float(_c.get("hours") or 0), 4)
        _r["subtotal"] = round(_r["mat"] + _r["labor"], 4)
        for _gk in (str(_r.get("node_key") or "").strip(),
                    str(_r.get("part_no") or "").strip()):
            if _gk:
                _gap_costs[_gk] = _c
    # ★ 2026-11-27（BTT1174 实测）：树接口是**读**路径，不能同步回查 ERP 主档。
    #   旧实现 force_erp=True → code_exists2 对 25 个码分 2 个数据源、每批 20s 超时
    #   × 2 次重试，ERP 不通时一次树请求卡满 120s（前端表现为 BOM 树打不开）。
    #   解析落库时已经用同一入口算过 gap_fields；读接口只按「空编码」判缺口，
    #   非空编码保持原样（checked=False 不会把没查通的码误报成不存在）。
    _gap_summary = _apply_row_gaps(cur_parts, costs=_gap_costs,
                                   force_erp=False,
                                   erp_ctx={"checked": False})

    def _walk_fill(_n):
        if not isinstance(_n, dict):
            return 0
        _self_gap = int(bool((_n.get("gap_flags") or {}).get("missing_price")))
        _desc_n = 0
        _first_tip = ""
        for _ch in (_n.get("children") or []):
            _sub = _walk_fill(_ch)
            _desc_n += _sub
            if not _first_tip and _sub:
                _first_tip = (str(_ch.get("name") or _ch.get("node_key") or "")
                              + "：" + str((_ch.get("gap_reason") or "缺物料单价")))
        _n["desc_gap_n"] = _desc_n
        _n["desc_gap_tip"] = _first_tip
        # ★ 2026-11-21（前端零计算）：组装工序「×N」的直接部件数也由后端给。
        _n["n_direct"] = len([x for x in (_n.get("children") or [])
                              if str((x or {}).get("type") or "") == "part"])
        return _desc_n + _self_gap

    for _pr in cur_products:
        for _rt in (_pr.get("roots") or []):
            _walk_fill(_rt)

    # ★ 2026-11-21（用户全前端审计口径）：BOM 树每个节点的
    #   「类别徽标 / 子件计数 / 派生规格 / 工序明细及金额 / 母件用量显示」
    #   全部由后端算好，前端只读字段渲染。避免 buildAmtMaps、asmProcs、
    #   _derivedSpec、procRow 金额、hasMatKid 等逻辑继续留在 web/index.html。
    _proc_price = _resp.get("proc_prices") or {}
    _row_by_key = {}
    for _rr in (cur_parts or []):
        if not isinstance(_rr, dict):
            continue
        for _kk in (str(_rr.get("node_key") or "").strip(),
                    str(_rr.get("part_no") or "").strip(),
                    str(_rr.get("name") or "").strip()):
            if _kk:
                _row_by_key.setdefault(_kk, _rr)

    def _is_mat_node(_n):
        return (str((_n or {}).get("type") or "") == "material"
                or str((_n or {}).get("category") or "").strip() == "材料"
                or bool((_n or {}).get("_selfmat")))

    def _classify_node(_n, _depth):
        if _depth == 1:
            if _is_mat_node(_n):
                return "材料"
            if str(_n.get("make_type") or "") == "外购" or _n.get("_is_standard"):
                return "外购件"
            return "部件自制图纸"
        _cat = str(_n.get("category") or "").strip()
        if _cat == "工序件":
            return "工序件"
        if _cat == "原材料":
            return "原材料"
        if _is_mat_node(_n):
            return "材料"
        if str(_n.get("make_type") or "") == "外购" or _n.get("_is_standard"):
            return "外购件"
        _k = str(_n.get("type") or _n.get("kind") or "")
        return "部件自制" if _k in ("asm", "assembly") else "自制件"

    def _spec_of_node(_n):
        _s = str((_n or {}).get("spec") or "").strip()
        if _s:
            return _s
        _r0 = _row_by_key.get(str((_n or {}).get("node_key") or "").strip()) or {}
        return str(_r0.get("spec") or "").strip()

    def _derived_spec_of(_n):
        _set = []
        _stack = [(_ch, 1) for _ch in ((_n.get("children") or []))]
        while _stack:
            _ch, _d = _stack.pop(0)
            if not isinstance(_ch, dict) or _d > 8:
                continue
            _s = _spec_of_node(_ch)
            if _s and _s not in _set:
                _set.append(_s)
            for _cc in (_ch.get("children") or []):
                _stack.append((_cc, _d + 1))
        if not _set:
            return "", ""
        if len(_set) == 1:
            return _set[0], "该部件/产品无图纸规格，此值由下级规格汇总派生（仅展示）"
        return _set[0] + " 等 " + str(len(_set)) + " 种", \
            "该部件/产品无图纸规格，此值由下级规格汇总派生（仅展示）"

    def _proc_display(_n, _depth):
        _kind = "asm" if str(_n.get("type") or _n.get("kind") or "") in (
            "assembly", "asm") else "part"
        # ★ 2026-11-25（用户实报「这四个五金咋变成了部件」）：与 backend/bom_tree.py 的
        #   _proc_display 同一口径 —— 外购件不参与本厂装配，不给它补「组装×部件数」，
        #   解析期带来的「投料/组装」也不在成品件上显示（投料是领料动作，不是加工）。
        _is_buy_node = (str(_n.get("make_type") or "") == "外购"
                        or bool(_n.get("_is_standard"))
                        or str(_n.get("category") or "").strip() in ("材料", "五金"))
        _arr = list(_n.get("procs") or [])
        # ★ 2026-11-25（用户口径「工序只能从规则出来」）：
        #   删除装配节点「无工序 → 组装×部件数」兜底；规则没命中就空。
        _out = []
        for _p in _arr:
            if isinstance(_p, dict):
                _nm = str(_p.get("name") or "").strip()
                _tm = max(1, int(_p.get("times") or 1) or 1)
            else:
                _nm = str(_p or "").strip()
                _tm = 1
            if not _nm:
                continue
            if _is_buy_node and _kind == "asm" and _nm in ("投料", "组装"):
                continue
            _u = _proc_price.get(_nm) or {}
            if not _u:
                # ★ 2026-11-25：同 bom_tree._proc_display —— 图上是原始工序名（排钻），
                #   价目表按标准名（打孔）存，按原名查不到会显示 ¥0.00 却按别名算钱。
                from backend.bom_process import _norm_proc as _np
                _u = _proc_price.get(_np(_nm)) or {}
            if not isinstance(_u, dict):
                _u = {}
            _price = round(float(_u.get("price") or 0), 4)
            _unit = str(_u.get("unit") or "").strip()
            _hours = round(float(_u.get("hours") or 0), 4)
            _base = (float(_n.get("qty") or 1) if _kind == "asm"
                     else (float(_n.get("usage") or 0) if _unit == "kg"
                           else float(_n.get("qty") or 1)))
            _amount = round(_price * _tm * _base, 4)
            _out.append({"name": _nm, "times": _tm, "unit": _unit,
                         "price": _price, "hours": _hours, "base": round(_base, 4),
                         "amount": _amount, "priced": _price > 0})
        return _out

    from backend.bom_tree import build_save_row as _build_save_row
    # ★ 2026-11-27（用户实报「工序汇总没看到制程」）：工序名 → 工序代号 / 制程代号 / 制程类别，
    #   一次取好放闭包里给所有节点复用（bom_process.proc_code_map 带 TTL 缓存，嵌套调用不查库）。
    try:
        from backend.bom_process import proc_code_map as _pcm_fn
        _PROC_META = _pcm_fn() or {}
    except Exception:                                                    # noqa: BLE001
        _PROC_META = {}
    # ★ 2026-11-30（用户口径「制程名称加一列」）：BOM 页「＋制程」弹窗的
    #   制程名称列也直接读这张唯一映射，前端只按工序名查表，不自己推。
    try:
        _resp["process_routes"] = {
            str(_n): str((_rec or {}).get("process_category") or "")
            for _n, _rec in (_PROC_META or {}).items()
            if str(_n or "").strip() and str((_rec or {}).get("process_category") or "").strip()
        }
    except Exception:                                                    # noqa: BLE001
        _resp["process_routes"] = {}

    def _decorate_node(_n, _depth):
        if not isinstance(_n, dict):
            return
        _kids = [x for x in (_n.get("children") or []) if isinstance(x, dict)]
        _is_mat = _is_mat_node(_n)
        _has_mat_kid = any(_is_mat_node(x) for x in _kids)
        _is_asm = str(_n.get("type") or _n.get("kind") or "") in ("assembly", "asm")
        _md = _n.get("mat_detail") or {}
        _decomp = (str(_md.get("usage_unit") or "") == "—"
                   and bool(re.search(r"已拆为分析材料行", str(_md.get("reason") or "")))
                   and not _is_mat)
        _n["node_class"] = _classify_node(_n, _depth)
        _n["is_asm"] = _is_asm
        _n["is_material"] = _is_mat
        # ★ 2026-11-27（用户口径「处理全部缺口按产品/部件/材料/工序分类展示字段」）：
        #   分组事实在后端定一次（与 _is_mat_node / type 同口径），前端只按 gap_group 摆行。
        _n["gap_group"] = (
            "产品" if str(_n.get("type") or _n.get("kind") or "") in ("product", "project")
            else "材料" if _is_mat
            else "工序" if str(_n.get("type") or _n.get("kind") or "") in ("process", "proc")
            else "部件")
        _n["child_asm_count"] = len([
            x for x in _kids if str(x.get("type") or x.get("kind") or "") in ("assembly", "asm")])
        _n["child_part_count"] = len([
            x for x in _kids if str(x.get("type") or x.get("kind") or "") not in ("assembly", "asm")])
        _n["has_mat_child"] = bool(_has_mat_kid)
        _n["is_decomposed"] = bool(_decomp)
        _ds, _dt = _derived_spec_of(_n)
        _n["derived_spec"] = _ds
        _n["derived_spec_tip"] = _dt
        _dp = _proc_display(_n, _depth)
        # ★ 2026-11-27（用户实报「工序汇总没看到制程」）：工序 chip 与分类汇总都要能显示制程，
        #   按工序名补 ERP 工序代号 / 制程代号 / 制程类别；查不到就是空串，前端显示「未对应」。
        for _d in _dp:
            if not isinstance(_d, dict):
                continue
            _pm = _PROC_META.get(str(_d.get("name") or "").strip()) or {}
            _d["proc_code"] = str(_pm.get("proc_code") or "")
            _d["mr_code"] = str(_pm.get("mr_code") or "")
            _d["process_category"] = str(_pm.get("process_category") or "")
        _n["display_procs"] = _dp
        _n["proc_count"] = len(_dp)
        # ★ 2026-11-30（用户口径「BOM 表工序隐藏、加制程列」）：同一份 display_procs
        #   的 process_category 去重后下发；规则显式配了制程优先用规则值。
        _raw_cats = []
        _live_matched = False
        _rr = (_row_by_key.get(str(_n.get("node_key") or "").strip())
               or _row_by_key.get(str(_n.get("part_no") or "").strip())
               or _row_by_key.get(str(_n.get("name") or "").strip()) or {})
        # ★ 2026-12-06（用户口径「两边加工制程得一致，BOM 的加工制程是对的」）：
        #   BOM 列与 BOR「加工制程名」必须同一份产出 → 这里直接复用 BOR 台账/推送用的
        #   `_rule_route_groups`，取它产出的 `mr_name`。不能只摊平 `match_process_rules`
        #   的 route_categories：规则命中但没有工序的制程会被摊出来（床板小方管 =
        #   「机加工制程」），而 `_rule_route_groups` 按「一道制程下必须有工序」过滤，
        #   BOR 没有、BOM 有，就是用户看到的「两边不一样」。
        try:
            from business_logic.biz_erp_push import _rule_route_groups as _rrg
            _rule_row = dict(_rr) if isinstance(_rr, dict) else {}
            for _rk in ("name", "part_no", "node_key", "category", "make_type",
                        "material", "procs", "processes", "spec", "edge"):
                if not _rule_row.get(_rk) and _n.get(_rk):
                    _rule_row[_rk] = _n.get(_rk)
            # ★ 2026-12-06（两列不一致的真实根因）：树节点的 procs 被裁成 {name,times}，
            #   丢了 route_categories；`_rule_route_groups` 拿不到工序所属制程就会退回
            #   `match_process_rules` 按 name 泛匹配（「床板小方管」命中切管 → 机加工制程），
            #   而 BOR 侧行上 procs 带 route_categories（焊接 / 管材加工）→ 两边必然不同列。
            #   这里用 display_procs 的 mr_code（本地制程名；只有当它是纯 ERP 码时才退
            #   process_category）把 route_categories 补回去，与 BOR 行等价。
            _dp_route = {}
            for _x in (_n.get("display_procs") or []):
                _xn = str((_x or {}).get("name") or "").strip()
                _mc = str((_x or {}).get("mr_code") or "").strip()
                _pc = str((_x or {}).get("process_category") or "").strip()
                _xc = _pc if (_mc and re.match(r"^[A-Za-z]{2,5}\d{2,}$", _mc)) else _mc
                if _xn and _xc:
                    _dp_route.setdefault(_xn, _xc)
            if _dp_route:
                _p2 = []
                for _x in (_rule_row.get("procs") or []):
                    if not isinstance(_x, dict):
                        _p2.append(_x)
                        continue
                    _x2 = dict(_x)
                    if not (_x2.get("route_categories") or []):
                        _rc = _dp_route.get(str(_x2.get("name") or "").strip())
                        if _rc:
                            _x2["route_categories"] = [_rc]
                    _p2.append(_x2)
                if _p2:
                    _rule_row["procs"] = _p2
            from business_logic.bom_rules import match_process_rules as _mpr
            # 规则命中即算 live：哪怕分组为空（有规则但没工序）也不许再退回
            # display_procs/processes 猜制程，否则又变成 BOM 有、BOR 没有。
            _live_matched = bool(_mpr(_rule_row) or [])
            for _g in (_rrg(_rule_row, nonblock=True) or []):
                _gn = str((_g or {}).get("mr_name") or "").strip()
                if _gn and _gn not in _raw_cats:
                    _raw_cats.append(_gn)
        except Exception:                                        # noqa: BLE001
            _raw_cats = []
        if not _raw_cats and isinstance(_rr, dict):
            # 规则没命中（老数据/人工行）才用落库值，避免整列空着。
            _raw_cats = [str(x).strip() for x in (_rr.get("process_routes") or [])
                         if str(x).strip()]
        if not _raw_cats and isinstance(_rr, dict):
            # 产品根 / assemblies_json 节点，或规则命中但没落 route_categories 的情况，
            # 仍用落库行的 process_categories 兜底，避免产品行制程空着。
            _raw_cats = _rr.get("process_categories") or []
            if not _raw_cats:
                for _nm in (_rr.get("processes") or []):
                    _c = str((_PROC_META.get(str(_nm or "").strip()) or {}).get("process_category") or "").strip()
                    if _c and _c not in _raw_cats:
                        _raw_cats.append(_c)
                    if _raw_cats:
                        break
        _cats = []
        if isinstance(_raw_cats, (list, tuple)):
            for _c in _raw_cats:
                _c = str(_c or "").strip()
                if _c and _c not in _cats:
                    _cats.append(_c)
        if not _cats and not _live_matched:
            for _d in _dp:
                _c = str((_d or {}).get("process_category") or "").strip()
                if _c and _c not in _cats:
                    _cats.append(_c)
                if _cats:
                    break
        if not _cats and not _live_matched:
            # 部件节点没有 priced display_procs 时，仍按节点 processes 与唯一映射补主制程。
            for _nm in (_n.get("processes") or []):
                _c = str((_PROC_META.get(str(_nm or "").strip()) or {}).get("process_category") or "").strip()
                if _c and _c not in _cats:
                    _cats.append(_c)
                if _cats:
                    break
        # ★ 2026-12-04：本阶允许多道加工制程，不再截成第一道；投料制程单独存。
        # ★ 2026-12-04（用户口径「材料不会有加工制程也不能有」）：材料行恒为空。
        if _is_mat:
            _cats = []
        _n["process_routes"] = list(_cats)
        _n["process_categories"] = list(_cats)
        _n["process_category_text"] = "、".join(_cats)
        _n["_feed_pref"] = (str(_rr.get("feed_route") or "").strip()
                            if isinstance(_rr, dict) else "")
        _n["feed_route"] = ""
        _show_qty = bool(_decomp or _has_mat_kid)
        _n["qty_display"] = round(float(_n.get("qty") or 0), 4)
        _n["usage_display"] = (round(float(_n.get("qty") or 0), 4) if _show_qty
                              else round(float(_n.get("usage") or 0), 4))
        _n["usage_unit_display"] = "个" if _show_qty else str(_n.get("usage_unit") or "")
        # 预生成落库行：前端对派生材料行的编辑/保存只读这个对象，不再拼业务字段。
        _n["save_row"] = _build_save_row(_n, cur_parts)
        # ★ 2026-11-24：树节点也要带 gap_fields —— 新版工作台的「处理全部缺口」是遍历
        #   data.tree 的行（flattenTree），不带这一项，弹窗就永远显示 0 行待补。
        _r0 = (_row_by_key.get(str(_n.get("node_key") or "").strip())
               or _row_by_key.get(str(_n.get("part_no") or "").strip())
               or _row_by_key.get(str(_n.get("name") or "").strip()))
        if _r0:
            _is_ph_node = str(_n.get("name") or "").strip().startswith(
                ("待补充物料", "待补材质"))
            _gf_list = _r0.get("gap_fields") or []
            if _is_ph_node:
                # 占位行的 ERP 编码不是可自动补的缺口；它缺的是材质/单价。
                _gf_list = [x for x in _gf_list
                            if not (isinstance(x, dict)
                                    and x.get("field") == "erp_material_code")]
            _n["gap_fields"] = _gf_list
            _n["gap_flags"] = _r0.get("gap_flags") or _n.get("gap_flags")
            if _is_ph_node:
                # ★ 2026-12-01：树节点 gap_flags 是建树时拷贝的旧快照；
                #   占位行必须显式清掉 missing_erp，否则表头统计 0、行上仍报缺。
                _gf_n = dict(_n.get("gap_flags") or {})
                _gf_n["missing_erp"] = False
                _n["gap_flags"] = _gf_n
            # ★ 2026-12-01：decision/withheld 随节点下发；前端只渲染“待确认”，
            #   状态/原因/候选全部由后端给，不在浏览器推断。
            _ex0 = _r0.get("extra_json")
            if isinstance(_ex0, str):
                try:
                    _ex0 = json.loads(_ex0 or "{}")
                except Exception:                     # noqa: BLE001
                    _ex0 = {}
            if isinstance(_ex0, dict):
                _n["decision"] = (_ex0.get("decision")
                                  if isinstance(_ex0.get("decision"), dict) else {})
                _n["withheld"] = (_ex0.get("withheld")
                                  if isinstance(_ex0.get("withheld"), list) else [])
                _n["source_evidence"] = (_ex0.get("source_evidence")
                                        if isinstance(_ex0.get("source_evidence"), list) else [])
                if _is_ph_node:
                    # 占位行的 withheld 仍写着 erp_material_code（历史快照），
                    # 前端 gapCell 会优先渲染它 → 用户看到“待确认 ERP 编码”但统计 0。
                    # 这里只对占位行剔除 ERP 项；缺材质仍由 gap_fields.material 展示。
                    _n["withheld"] = [
                        x for x in (_n.get("withheld") or [])
                        if not (isinstance(x, dict)
                                and str(x.get("field") or "") == "erp_material_code")]
                    if str((_n.get("decision") or {}).get("field") or "") in ("", "erp_material_code"):
                        _n["decision"] = {}
            # ★ 2026-12-01：饰面清单路线与普通 BOM 产品同构树节点，但语义不同；
            #   后端只下发事实，前端渲染“饰面”徽标，不在浏览器猜。
            _n["finish_takeoff"] = bool(
                _n.get("_finish_takeoff") or _n.get("finish_takeoff")
                or str(_n.get("bom_policy") or "") == "finish_takeoff")
            # 库里真实分类（_db_sort）单独带出去：表格「类别」列与缺口口径都只认它，
            # 不用内存里那份没落库的类型根兜底值。材料行不参与分类缺口，显示现有值即可。
            _n["sort_code_db"] = (str(_r0.get("_db_sort") or "").strip()
                                  or (str(_n.get("sort_code") or "").strip() if _is_mat else ""))
            if not str(_n.get("erp_material_code") or "").strip():
                _n["erp_material_code"] = _r0.get("erp_material_code") or ""
            if not str(_n.get("sort_code") or "").strip():
                _n["sort_code"] = _r0.get("sort_code") or ""
            if not str(_n.get("bom_template_code") or "").strip():
                _n["bom_template_code"] = _r0.get("bom_template_code") or ""
            # 图号展示值与源值分开：表格显示 unify 后的 drawing_no，
            # 缺口弹窗编辑必须回到 drawing_no_db（否则用户看到一个假图号）。
            if "drawing_no_db" in _r0:
                _n["drawing_no_db"] = _r0.get("drawing_no_db")
        # ★ 2026-11-25（用户实报「产品/部件补过缺口，界面还让补」）：柜体/门板组件/层板/
        #   中侧板/三合一连接件这些是**建树合成的节点**，parts 里没有同名行（或名字不同），
        #   编码只在 erp_bom_link 里 → 这里按绑定表再补一次，补上了就不再算缺口。
        _lv = _apply_link_view(pdf_name, [_n], overwrite=False)
        if _lv and not str(_n.get("sort_code_db") or "").strip():
            _n["sort_code_db"] = str(_n.get("sort_code") or "").strip()
        if _lv or bool(str(_n.get("erp_material_code") or "").strip()):
            _gf = dict(_n.get("gap_flags") or {})
            _has_code = bool(str(_n.get("erp_material_code") or "").strip())
            _gf["missing_erp"] = (not _has_code and not
                                  str(_n.get("name") or "").strip().startswith(
                                      ("待补充物料", "待补材质")))
            _n["gap_flags"] = _gf
            if _has_code:
                # 编码已补齐 → 缺口清单里不应再出现「ERP 编码」
                _n["gap_fields"] = [x for x in (_n.get("gap_fields") or [])
                                    if not (isinstance(x, dict)
                                            and x.get("field") == "erp_material_code")]
                # ★ 2026-12-01（BTT1174 截图实报「ERP 编号已回填却整列红字」）：
                #   withheld 是解析时的旧决策快照；编码已落库后仍原样下发，
                #   前端 gapCell 优先渲染 withheld → 行上一直挂「待确认 erp_material_code」。
                #   这里按当前事实清掉编码类 withheld/decision 残留。
                _n["withheld"] = [
                    x for x in (_n.get("withheld") or [])
                    if not (isinstance(x, dict)
                            and str(x.get("field") or "") == "erp_material_code")]
                if str((_n.get("decision") or {}).get("field") or "") == "erp_material_code":
                    _n["decision"] = {}
        for _c in _kids:
            _decorate_node(_c, _depth + 1)
        # ★ 2026-12-01（用户实报「下床板後方管制程名称是 —」）：装配件自身没有
        #   工序时，制程名称取直接子件的制程：优先取自制部件子行（组装/焊接），
        #   再退到材料子行（机加工）。只补展示分类，不伪造工序明细/价格。
        if not _n.get("process_categories") and not _is_mat and _kids:
            _pick = None
            for _c in _kids:
                if str(_c.get("kind") or "") == "part" and _c.get("process_categories"):
                    _pick = _c
                    break
            if _pick is None:
                for _c in _kids:
                    if _c.get("process_categories"):
                        _pick = _c
                        break
            if _pick is not None:
                _pc2 = [str(x).strip() for x in (_pick.get("process_categories") or [])
                        if str(x).strip()]
                if _pc2:
                    _n["process_categories"] = _pc2[:1]
                    _n["process_category_text"] = "、".join(_pc2[:1])

    for _pr in cur_products:
        for _rt in (_pr.get("roots") or []):
            _decorate_node(_rt, 1)

    # ★ 2026-11-25（用户实报「产品和部件的 ERP 类别补不进处理全部缺口」）：
    #   cur_tree 里的产品节点是 L13932 新建的 dict（只有 children 指向 p["roots"]），
    #   上面只装饰 roots → 产品节点本体永远没有 gap_fields / sort_code，
    #   于是「处理全部缺口」里看不到产品行，产品类别也没地方补。
    #   这里给每个产品节点补挂一次（与 _decorate_node 同口径：node_key→part_no→name）。
    _PROD_PATCH_KEYS = ("sort_code", "erp_material_code", "bom_template_code")
    for _ctn in (cur_tree.get("children") or []):
        if not isinstance(_ctn, dict):
            continue
        # ★ 2026-11-27（用户实报「BOM 分类汇总有产品却说产品 0 行」）：
        #   分组必须先定，再谈缺口。旧代码把 gap_group 写在 `if not _r0p: continue` **之后**，
        #   BTT1174 这类没有产品行的图（产品节点是建树新建的 dict，parts 里查不到）
        #   直接 continue，gap_group 恒为 None → stats_cat 的产品桶与 _products_stat 双空。
        #   树根 children 就是产品层，这里无条件打标，与 _decorate_node 的 type 口径一致。
        _ctn["gap_group"] = "产品"
        _r0p = (_row_by_key.get(str(_ctn.get("node_key") or "").strip())
                or _row_by_key.get(str(_ctn.get("part_no") or "").strip())
                or _row_by_key.get(str(_ctn.get("name") or "").strip()))
        # 产品节点是树根新建的 dict，不经过 _decorate_node；加工制程在这里补齐，
        # 产品根没有投料制程（没有父阶）。
        _pc_list = [str(x).strip() for x in ((_r0p or {}).get("process_routes")
                                             or (_r0p or {}).get("process_categories") or [])
                    if str(x).strip()]
        _pc_cat = _pc_list[0] if _pc_list else ""
        if not _pc_cat:
            for _pn in ((_r0p or {}).get("processes") or []):
                _pc_cat = str((_PROC_META.get(str(_pn or "").strip()) or {}).get("process_category") or "").strip()
                if _pc_cat:
                    break
        if not _pc_cat:
            for _pn in (_ctn.get("procs") or []):
                _pc_cat = str((_PROC_META.get(str((_pn or {}).get("name") or "").strip()) or {}).get("process_category") or "").strip()
                if _pc_cat:
                    break
        if _pc_cat and not _pc_list:
            _pc_list = [_pc_cat]
        try:
            from business_logic.bom_rules import match_process_rules as _pmpr
            _pm = _pmpr(_ctn) or []
            _prc = []
            for _x in _pm:
                for _c in ((_x or {}).get("route_categories") or []):
                    _c = str(_c or "").strip()
                    if _c and _c not in _prc:
                        _prc.append(_c)
            if _prc:
                _pc_list = _prc
        except Exception:                                        # noqa: BLE001
            pass
        if _pc_list:
            _ctn["process_routes"] = list(_pc_list)
            _ctn["process_categories"] = list(_pc_list)
            _ctn["process_category_text"] = "、".join(_pc_list)
            _ctn["feed_route"] = ""
            if not _ctn.get("display_procs"):
                _ctn["display_procs"] = [{
                    "name": str((_pn or {}).get("name") or "").strip(),
                    "times": (_pn or {}).get("times") or 1,
                    "price": 0, "hours": 0, "base": 1, "amount": 0,
                    "priced": False, "process_category": _pc_cat,
                } for _pn in (_ctn.get("procs") or [])
                    if str((_pn or {}).get("name") or "").strip()]
        if not _r0p:
            continue
        _ctn["gap_fields"] = _r0p.get("gap_fields") or []
        _ctn["gap_flags"] = _r0p.get("gap_flags") or _ctn.get("gap_flags")
        _ex0p = _r0p.get("extra_json")
        if isinstance(_ex0p, str):
            try:
                _ex0p = json.loads(_ex0p or "{}")
            except Exception:                         # noqa: BLE001
                _ex0p = {}
        if isinstance(_ex0p, dict):
            _ctn["decision"] = (_ex0p.get("decision")
                                if isinstance(_ex0p.get("decision"), dict) else {})
            _ctn["withheld"] = (_ex0p.get("withheld")
                                if isinstance(_ex0p.get("withheld"), list) else [])
        _ctn["finish_takeoff"] = bool(
            _ctn.get("_finish_takeoff") or _ctn.get("finish_takeoff")
            or str(_ctn.get("bom_policy") or "") == "finish_takeoff")
        _ctn["sort_code_db"] = str(_r0p.get("_db_sort") or "").strip()
        for _pk in _PROD_PATCH_KEYS:
            if not str(_ctn.get(_pk) or "").strip():
                _ctn[_pk] = _r0p.get(_pk) or ""
        # ★ 2026-11-25：产品行是树根新建的 dict，parts 里的产品行分类常为空，
        #   而取号时「分类编号 CP001」只记在绑定表 note 里 → 按绑定表补，界面才看得到类别。
        _lvp = _apply_link_view(pdf_name, [_ctn], overwrite=False)
        if _lvp and not str(_ctn.get("sort_code_db") or "").strip():
            _ctn["sort_code_db"] = str(_ctn.get("sort_code") or "").strip()
        if _lvp:
            _gf = dict(_ctn.get("gap_flags") or {})
            _has = bool(str(_ctn.get("erp_material_code") or "").strip())
            _gf["missing_erp"] = (not _has and not
                                  str(_ctn.get("name") or "").strip().startswith(
                                      ("待补充物料", "待补材质")))
            _ctn["gap_flags"] = _gf
            if _has:
                _ctn["gap_fields"] = [x for x in (_ctn.get("gap_fields") or [])
                                      if not (isinstance(x, dict)
                                              and x.get("field") == "erp_material_code")]

    # ★ 2026-11-25（用户口径「材料和封边条维护过基础数据，后端得把材料数据去重」）：
    #   一块板派生「基材行 + 封边条行」，6 块板 = 12 条材料行，同一个物料（material）
    #   在补缺口清单里重复列 6 遍（实测 13 行其实只有 2 个物料）。这里按物料合并：
    #     · 第一条保留 gap_fields，带 gap_merge（涉及几块板 / 合计用量 / 同物料 node_key）
    #     · 其余 gap_fields 清空、标 gap_merge_of —— 弹窗里只补一次，保存时写到同物料所有行
    #   合并在 _decorate_node 之后做，节点挂了 gap_fields 才有得并。
    _merge_nodes = []

    def _collect_merge_nodes(_ns):
        for _mn in _ns or []:
            if not isinstance(_mn, dict):
                continue
            _merge_nodes.append(_mn)
            _collect_merge_nodes(_mn.get("children") or [])

    for _pr in cur_products:
        _collect_merge_nodes(_pr.get("roots") or [])

    _mat_lead = {}
    for _mn in _merge_nodes:
        if not _is_mat_node(_mn):
            continue
        # 缺材质占位行不能按“待补充物料”这个假物料名合并：12 个部件各自缺的
        # 材质不同，合并后只显示 1 行、且一次填写会把同一材质写到 12 个无关部件。
        if str(_mn.get("name") or "").strip().startswith(("待补充物料", "待补材质")):
            continue
        _mkey = str(_mn.get("material") or "").strip() or str(_mn.get("name") or "").strip()
        if not _mkey or not (_mn.get("gap_fields") or []):
            continue
        _nk = str(_mn.get("node_key") or "")
        _board = _nk.split("-M")[0] if "-M" in _nk else _nk
        _usage = 0.0
        try:
            _usage = round(float(_mn.get("usage") or 0), 4)
        except Exception:                                        # noqa: BLE001
            _usage = 0.0
        _lead = _mat_lead.get(_mkey)
        if _lead is None:
            _mat_lead[_mkey] = _mn
            _mn["gap_merge"] = {
                "key": _mkey, "count": 1, "keys": [_nk], "boards": [_board],
                "usage": _usage, "usage_unit": str(_mn.get("usage_unit") or ""),
            }
            continue
        _mg = dict(_lead.get("gap_merge") or {})
        _mg["count"] = int(_mg.get("count") or 1) + 1
        _mg["keys"] = list(_mg.get("keys") or []) + [_nk]
        _mg["boards"] = list(_mg.get("boards") or []) + [_board]
        _mg["usage"] = round(float(_mg.get("usage") or 0) + _usage, 4)
        _lead["gap_merge"] = _mg
        _mn["gap_merge_of"] = str(_lead.get("node_key") or _lead.get("name") or "")
        _mn["gap_merge_of_name"] = str(_lead.get("name") or "")
        _mn["gap_fields"] = []


    # ★ 2026-12-04（加工制程 / 投料制程拆分）：
    #   process_routes 只放本阶加工制程；子件 feed_route 只能从父阶 process_routes
    #   里选，不合法回退父阶第一道，父阶没有制程则留空 —— 绝不新增父阶制程。
    def _own_routes_of(_n):
        # ★ 2026-12-04（用户口径「材料不会有加工制程也不能有」）：材料是采购件，本阶无制程。
        if _is_mat_node(_n):
            return []
        _out = []
        for _x in ((_n.get("process_routes") or _n.get("process_categories") or [])):
            _x = str(_x or "").strip()
            if _x and _x not in _out:
                _out.append(_x)
        return _out

    def _codes_of(_n, _routes):
        """这两个节点字段就是 BOM 表「加工制程代号 / 工序代号」两列的底稿。

        ★ 2026-12-06（用户口径「BOM/BOR 两张表的底层字段都得有加工制程代号和工序代号」）：
          一律取 ERP 主数据里的真码，与 BOR 台账同一来源：
            加工制程代号 = _erp_codes_for_proc(本地制程名)[0]（焊接 → BLN06）
            工序代号     = _erp_codes_for_proc(工序名)[1]    （CO2點焊 → 21）
          不能拿 _PROC_META.proc_code（EC01 这类本地码）冒充 —— BOR 侧给的是 ERP 工序号，
          两边必须同码，否则同一道工序在两张表里是两串编号。
        """
        _mrc, _prcc = [], []
        try:
            from business_logic.biz_erp_push import _erp_codes_for_proc as _ecp

            def _hit(key, slot):
                try:
                    return str((_ecp(key, nonblock=True) or ("", ""))[slot] or "").strip()
                except Exception:                                # noqa: BLE001
                    return ""

            for _rt in (_routes or []):
                _c0 = _hit(_rt, 0)
                if _c0 and _c0 not in _mrc:
                    _mrc.append(_c0)
            # 制程整组没配到码时，退到工序上的制程段再试一次（同一道制程下取首个非空）。
            for _d in (_n.get("display_procs") or []):
                _pn2 = str((_d or {}).get("name") or "").strip()
                if not _pn2:
                    continue
                if not _mrc:
                    _c0 = _hit(_pn2, 0)
                    if _c0 and _c0 not in _mrc:
                        _mrc.append(_c0)
                _c2 = _hit(_pn2, 1)
                if _c2 and _c2 not in _prcc:
                    _prcc.append(_c2)
        except Exception:                                        # noqa: BLE001
            pass
        return "/".join(_mrc), "/".join(_prcc)

    def _fix_feed_routes(_n, _parent_routes):
        if not isinstance(_n, dict):
            return
        _own = _own_routes_of(_n)
        _n["process_routes"] = _own
        _n["process_categories"] = list(_own)
        _n["process_category_text"] = "、".join(_own)
        _n["process_mr_codes"], _n["process_proc_codes"] = _codes_of(_n, _own)
        _pref = str(_n.get("_feed_pref") or "").strip()
        _n["feed_route"] = (_pref if _pref in _parent_routes
                            else (_parent_routes[0] if _parent_routes else ""))
        _n["save_row"] = _build_save_row(_n, cur_parts)
        for _c in (_n.get("children") or []):
            _fix_feed_routes(_c, _own)

    for _pn in (cur_tree.get("children") or []):
        if not isinstance(_pn, dict):
            continue
        _pown = _own_routes_of(_pn)
        _pn["process_routes"] = _pown
        _pn["process_categories"] = list(_pown)
        _pn["feed_route"] = ""
        _pn["process_mr_codes"], _pn["process_proc_codes"] = _codes_of(_pn, _pown)
        for _rt in (_pn.get("children") or []):
            _fix_feed_routes(_rt, _pown)

    # 产品节点：总装图徽标 / 部件与外购材料计数 / 组装次数（detail 里的 组装×N）
    for _pn in (cur_tree.get("children") or []):
        if not isinstance(_pn, dict):
            continue
        _cnt = _pn.get("counts") or {}
        _pn["node_class"] = "总装图"
        _pn["child_asm_count"] = int(_cnt.get("asm") or 0)
        _pn["child_part_count"] = int(_cnt.get("buy") or 0)
        _pn["proc_count"] = int(_cnt.get("proc") or 0)
        _detail = str(_pn.get("detail") or "").strip()
        _m = re.search(r"组装\s*×\s*(\d+)", _detail)
        _pn["assembly_times"] = int(_m.group(1)) if _m else 0
        _pn["qty_display"] = round(float(_pn.get("qty") or 0), 4)
        _pn["usage_display"] = round(float(_pn.get("usage") or 0), 4)
        _pn["usage_unit_display"] = str(_pn.get("usage_unit") or "")

    # 把树节点的展示字段回挂到平铺行（curParts/curAsms）。前端编辑某行时仍能
    # 直接读 display_procs / node_class / qty_display，不必自己重建这些字段。
    _disp_by_key = {}

    def _collect_disp(_n):
        if not isinstance(_n, dict):
            return
        for _k in (str(_n.get("node_key") or "").strip(),
                   str(_n.get("part_no") or "").strip()):
            if _k:
                _disp_by_key.setdefault(_k, _n)
        for _c in (_n.get("children") or []):
            _collect_disp(_c)

    for _pr in cur_products:
        for _rt in (_pr.get("roots") or []):
            _collect_disp(_rt)
    for _row in (cur_parts + cur_asms):
        if not isinstance(_row, dict):
            continue
        _dn = (_disp_by_key.get(str(_row.get("node_key") or "").strip())
               or _disp_by_key.get(str(_row.get("part_no") or "").strip()))
        if _dn:
            for _fk in ("node_class", "display_procs", "process_categories", "process_routes",
                        "feed_route", "process_category_text",
                        "derived_spec", "derived_spec_tip",
                        "child_asm_count", "child_part_count", "proc_count",
                        "has_mat_child", "is_decomposed", "is_asm", "is_material",
                        "qty_display", "usage_display", "usage_unit_display"):
                _row[_fk] = _dn.get(_fk)
        # 产品根/合成节点不一定进 _disp_by_key；平铺行仍按自己的工序名补一次
        # 去重制程，保证表格每一行与订单 BOM 使用同一套 proc_code_map 口径。
        if not _row.get("process_categories"):
            _cats = []
            _names = [str(x or "").strip() for x in (_row.get("processes") or [])]
            if not _names:
                _names = [str((d or {}).get("name") or "").strip()
                          for d in (_row.get("display_procs") or []) if isinstance(d, dict)]
            for _nm in _names:
                _cat = str((_PROC_META.get(_nm) or {}).get("process_category") or "").strip()
                if _cat and _cat not in _cats:
                    _cats.append(_cat)
            if _cats:
                _row["process_categories"] = _cats[:1]
                _row["process_category_text"] = "、".join(_cats[:1])

    # ★ 2026-11-24：树口径的缺口项/行数（工作台「处理全部缺口」按树行展示，
    #   和平铺 parts 口径会差产品行/隐式行那几项）。前端按钮数字只读这两个字段。
    _tg = [0, 0]

    def _count_tree_gap(_n):
        if not isinstance(_n, dict):
            return
        _gfn = len(_n.get("gap_fields") or [])
        if _gfn:
            _tg[0] += _gfn
            _tg[1] += 1
        for _c in (_n.get("children") or []):
            _count_tree_gap(_c)

    for _pn in (cur_tree.get("children") or []):
        _count_tree_gap(_pn)

    _non_prod = [r for r in cur_parts if str(r.get("kind") or "") != "product"]
    # ★ 2026-12-01（BTT1174 一次性保存后仍有 12 行「待确认 erp_material_code」）：
    #   缺材质占位行没有真实物料可建档，ERP 编码不是它能补的字段；统一从
    #   gap_flags/gap_fields 里剔除，只保留「缺材质/缺单价」。
    for _r0p in _non_prod:
        if not str(_r0p.get("name") or "").strip().startswith(("待补充物料", "待补材质")):
            continue
        _gf0 = dict(_r0p.get("gap_flags") or {})
        _gf0["missing_erp"] = False
        _r0p["gap_flags"] = _gf0
        _r0p["gap_fields"] = [x for x in (_r0p.get("gap_fields") or [])
                              if not (isinstance(x, dict)
                                      and x.get("field") == "erp_material_code")]
    _buy_n = sum(1 for r in _non_prod if _is_buy_node(r))
    _self_n = len(_non_prod) - _buy_n
    _missing_price_n = sum(1 for r in _non_prod
                           if (r.get("gap_flags") or {}).get("missing_price"))
    _missing_erp_n = sum(1 for r in _non_prod
                         if (r.get("gap_flags") or {}).get("missing_erp"))
    # ★ 2026-12-01（BTT1174 实报「缺口 0 行、BOM 里还有 12 行待补充物料」）：
    #   缺材质占位行不再混进 missing_erp，但必须单独有一个可展示的计数，
    #   否则页面只能看到“缺价 0 / 缺 ERP 0”，误以为数据已闭合。
    _missing_material_n = sum(
        1 for r in _non_prod
        if any(isinstance(x, dict) and x.get("field") == "material"
               for x in (r.get("gap_fields") or [])))
    # ★ 2026-11-25：产品行也有缺口了（ERP 分类），两套计数都按全部行算，口径一致。
    _gap_item_n = sum(len(r.get("gap_fields") or []) for r in cur_parts)
    _gap_row_n = sum(1 for r in cur_parts if (r.get("gap_fields") or []))
    # ★ 2026-11-24：工序数按树节点 proc_count 合计（板件工序是建树时按统一规则
    #   补算的，cad_parse_parts.extra_json.procs 只有部分材料行带，不能作为口径）。
    def _count_procs(_n):
        if not isinstance(_n, dict):
            return 0
        return int(_n.get("proc_count") or 0) + sum(
            _count_procs(_c) for _c in (_n.get("children") or []))

    _tree_proc_n = sum(_count_procs(_pn) for _pn in (cur_tree.get("children") or []))
    if _tree_proc_n:
        n_proc = _tree_proc_n

    _summary = {
        "self": _self_n,
        "buy": _buy_n,
        # ★ 2026-11-26：`gaps` 历史上是“缺价行数”，不是全量缺口；
        #   现在行级缺口已有唯一入口，这里改成同口径的缺口行数，
        #   避免第④步/历史列表显示 0、BOM 页却显示 8。
        "gaps": _gap_row_n,
        "gap_rows": _gap_row_n,
        "missing_price": _missing_price_n,
        "missing_erp": _missing_erp_n,
        "missing_material": _missing_material_n,
        "gap_fields": _gap_item_n,
        "gap_fields_tree": _tg[0],
        "gap_rows_tree": _tg[1],
        "gap_total": _gap_item_n,
        "parts": n_part,
        "assemblies": n_asm,
        "components": n_part + n_asm,
        "procs": n_proc,
        "materials": n_mat,
        "products": n_prod,
        "total": len(raw),
    }
    # ★ 2026-11-30（用户口径「红色框的统计看板删掉」）：
    #   材料费/人工费/综合损耗/销售/管理/财务/合计不再回填到树接口；
    #   成本仍由解析/保存链路的 bom_view 计算供导出/ERP 使用，页面③不再展示。
    # ★ 2026-11-25（用户实报「解析的时候页面没有订单号，也没有补订单号的缺口」）：
    #   订单号 = 订单 BOM 的 fordno 批号，是**图纸级**必填项（不属于任何一行）。
    #   放这里让页头、缺口面板都能直接显示/补，前端不再自己判空。
    _order_no_now = str(_resp.get("order_no") or "").strip()
    _summary["order_no"] = _order_no_now
    _summary["missing_order_no"] = not bool(_order_no_now)
    _stat_nodes: List[Dict[str, Any]] = []
    try:
        # ★ 2026-11-27（用户实报「产品汇总里多出一条和图名一样的行」）：
        #   汇总从 cur_tree 的 children 展开，**不含根节点本身** —— 根是 type='project'
        #   的虚拟项目容器，被分组兜底归成「产品」后，产品 items 会多一行
        #   "BTT1174大貨圖紙(1)"、total_rows 多 1。产品层就是 children 这一层。
        for _rt0 in (cur_tree.get("children") or []):
            _flatten_stat_nodes(_rt0, _stat_nodes)
    except Exception as _fne:                                    # noqa: BLE001
        print("[cad_parse_parts/tree] 汇总节点展开失败：%r" % (_fne,))
        _stat_nodes = []

    _groups = {k: {"rows": 0, "qty": 0.0, "amount": 0.0, "items": {}}
               for k in ("产品", "部件", "材料", "工序")}
    for _sn in _stat_nodes:
        _g = str(_sn.get("gap_group") or "")
        if _g not in _groups:
            # ★ 2026-11-27 兜底：gap_group 只由 _decorate_node / 产品补挂写，树里还有少量
            #   直接拼出来的 dict（历史快照、派生节点）没这字段 → 按 type/kind 同口径推一次，
            #   否则这些行会从四类汇总里整批消失（BTT1174 曾因此「产品 0 行」）。
            _t = str(_sn.get("type") or _sn.get("kind") or "")
            if _t in ("product", "project"):
                _g = "产品"
            elif _t in ("process", "proc"):
                _g = "工序"
            elif _sn.get("is_material") or _t in ("material", "mat"):
                _g = "材料"
            elif _t:
                _g = "部件"
        if _g not in _groups:
            continue
        _rec = _groups[_g]
        _qty = _node_qty(_sn, _g)
        _amt = _own_amount(_sn)
        _rec["rows"] += 1
        _rec["qty"] += _qty
        _rec["amount"] += _amt
        _nm = str(_sn.get("name") or "").strip() or "未命名"
        _it = _rec["items"].setdefault(
            _nm, {"name": _nm, "rows": 0, "qty": 0.0,
                  "unit": str(_sn.get("usage_unit") or ""), "amount": 0.0})
        _it["rows"] += 1
        _it["qty"] += _qty
        _it["amount"] += _amt

    # ★ 2026-11-28（用户口径「字段直接存库、后端读取，不重复计算」）：
    #   工序汇总按 (pdf_name, 数据签名) 持久化到 bom_proc_summary；签名命中直接读表，
    #   不再每次从整棵树展开 display_procs。写入的仍是下面这套原口径计算，
    #   不新增第二套统计规则。
    _proc_items = None
    try:
        from backend.bom_proc_summary import load as _ps_load, save as _ps_save
        if _tree_sig:
            _proc_items = _ps_load(pdf_name, _tree_sig)
    except Exception as _pse:                                  # noqa: BLE001
        _api_log.warning("[cad_parse_parts/tree] 工序汇总持久化读取失败：%r", _pse)
        _ps_load = _ps_save = None
    if _proc_items is None:
        _proc_items = {}
        for _sn in _stat_nodes:
            _dps = _sn.get("display_procs") or []
            if not isinstance(_dps, list):
                continue
            for _pp in _dps:
                if not isinstance(_pp, dict):
                    continue
                _pnm = str(_pp.get("name") or "").strip() or "未命名工序"
                _pit = _proc_items.setdefault(
                    _pnm, {"name": _pnm, "rows": 0, "qty": 0.0, "unit": "次",
                           "amount": 0.0, "proc_code": "", "mr_code": "",
                           "process_category": "", "related_parts": []})
                for _k in ("proc_code", "mr_code", "process_category"):
                    if not _pit.get(_k):
                        _pit[_k] = str(_pp.get(_k) or "").strip()
                _host = str(_sn.get("name") or "").strip()
                if _host and _host not in _pit["related_parts"]:
                    _pit["related_parts"].append(_host)
                _pit["rows"] += 1
                try:
                    _pit["qty"] += float(_pp.get("times") or 1)
                    _pit["amount"] += float(_pp.get("amount") or 0)
                except (TypeError, ValueError):
                    pass
        if _tree_sig and _ps_save:
            try:
                _ps_save(pdf_name, _tree_sig, _proc_items)
            except Exception as _psw:                          # noqa: BLE001
                _api_log.warning("[cad_parse_parts/tree] 工序汇总持久化写入失败：%r", _psw)
    _groups["工序"]["items"] = _proc_items
    _groups["工序"]["rows"] = sum(x["rows"] for x in _proc_items.values())
    _groups["工序"]["qty"] = sum(x["qty"] for x in _proc_items.values())
    _groups["工序"]["amount"] = sum(x["amount"] for x in _proc_items.values())

    _products_stat = []
    for _pn in _stat_nodes:
        if str(_pn.get("gap_group") or "") != "产品":
            continue
        # ★ 2026-11-27：产品金额 = 该产品 subtotal（建树时已含子树滚动成本），
        #   不能再加子树自身成本，否则一张单会被算两遍（实测 615.81 → 1222.12）。
        try:
            _pr_amt = float(_pn.get("subtotal") or 0)
        except (TypeError, ValueError):
            _pr_amt = 0.0
        if _pr_amt <= 0:
            _pr_amt = _own_amount(_pn) + _product_amount(_pn)
        _sub = []
        _flatten_stat_nodes(_pn, _sub)
        _products_stat.append({
            "name": str(_pn.get("name") or "").strip() or "未命名产品",
            "sort_name": str(_pn.get("sort_name") or "").strip() or "未分类",
            "rows": max(0, len(_sub) - 1),
            "amount": round(_pr_amt, 2),
        })

    _sorts_stat: Dict[str, Dict[str, Any]] = {}
    for _ps in _products_stat:
        _sk = _ps["sort_name"]
        _si = _sorts_stat.setdefault(_sk, {"name": _sk, "products": 0, "rows": 0, "amount": 0.0})
        _si["products"] += 1
        _si["rows"] += _ps["rows"]
        _si["amount"] += _ps["amount"]

    def _items_out(_rec):
        _arr = sorted((_rec.get("items") or {}).values(),
                      key=lambda x: (-float(x.get("amount") or 0), x.get("name") or ""))
        # ★ 2026-11-27：工序项带 process_category / mr_code / proc_code，前端「制程」列直接渲染；
        #   2026-11-28：related_parts 已随 bom_proc_summary 持久化（首次按树 display_procs
        #   归并后写库，后续直接读表），前端「关联部件」列只渲染，不自己遍历树。
        #   其它分类这几项恒空串/空数组，字段保持同构，前端不用分支。
        return [{"name": x["name"], "rows": x["rows"], "qty": round(float(x["qty"]), 4),
                 "unit": x["unit"], "amount": round(float(x["amount"]), 2),
                 "proc_code": str(x.get("proc_code") or ""),
                 "mr_code": str(x.get("mr_code") or ""),
                 "process_category": str(x.get("process_category") or ""),
                 "related_parts": [str(y) for y in (x.get("related_parts") or [])],
                 "related_part_count": len(x.get("related_parts") or [])}
                for x in _arr[:200]]

    # ★ 2026-11-27：部件金额只算「顶层部件」（产品的一级子件）的合计成本，
    #   嵌套部件已含在上级部件成本里，再加就重复；部件行数/数量仍全量统计。
    _top_asm_amt = 0.0
    for _pn3 in _stat_nodes:
        if str(_pn3.get("gap_group") or "") != "产品":
            continue
        for _ch3 in (_pn3.get("children") or []):
            if not isinstance(_ch3, dict):
                continue
            if str(_ch3.get("gap_group") or "") != "部件":
                continue
            try:
                _top_asm_amt += float(_ch3.get("subtotal") or 0)
            except (TypeError, ValueError):
                pass
    _groups["部件"]["amount"] = _top_asm_amt

    _stats_cat = {
        "total_rows": len(_stat_nodes),
        "total_amount": round(sum(x["amount"] for x in _products_stat), 2)
        if _products_stat else round(sum(v["amount"] for v in _groups.values()), 2),
        "groups": {k: {"rows": v["rows"], "qty": round(v["qty"], 4),
                       "amount": round(v["amount"], 2), "items": _items_out(v)}
                   for k, v in _groups.items()},
        "sorts": sorted(_sorts_stat.values(), key=lambda x: -float(x["amount"] or 0)),
        "products": sorted(_products_stat, key=lambda x: -float(x["amount"] or 0)),
    }
    _resp["stats_cat"] = _stats_cat

    _resp["summary"] = _summary
    _resp["gap_summary"] = dict(_gap_summary or {})
    _resp["stats"].update(_summary)
    # ★ 2026-11-21：data_gaps_view 偶尔拿不到行（record 与 cad_parse_parts 两套 shape），
    #   但页面缺口红标 50 个是真实的。这里用已预计算的 gap_flags 兜底成缺口表行，
    #   保证「页头缺口数 / 底部缺口表 / Excel 数据缺口」同源，前端只渲染。
    # ★ 2026-12-01（BTT1174 实报「缺口有 12 条但面板没数据」）：
    #   旧兜底只认 missing_price，缺材质占位行（missing_material）被漏掉，
    #   于是 summary.gaps=12、gaps=[]，前端缺口面板空白。按 gap_fields 全量兜底。
    if not (_resp.get("gaps") or []) and (
            _missing_price_n or _missing_material_n or _missing_erp_n):
        _fallback_gaps = []
        _gap_type_label = {
            "material": "缺材质/物料",
            "erp_material_code": "缺 ERP 编码",
            "__price__": "缺物料单价",
            "__conversion__": "缺单位换算",
            "sort_code": "缺 ERP 分类",
        }
        for _r in _non_prod:
            _fields = [x for x in (_r.get("gap_fields") or []) if isinstance(x, dict)]
            if not _fields:
                continue
            _nm = str(_r.get("name") or _r.get("part_no") or "").strip()
            _sp = str(_r.get("spec") or "").strip()
            _item = (_nm + (" · " + _sp if _sp else "")) if _nm else (_sp or "缺少字段")
            _pno = str(_r.get("part_no") or _r.get("node_key") or _nm).strip()
            for _f in _fields:
                _ty = _gap_type_label.get(str(_f.get("field") or ""), "缺" + str(_f.get("label") or "字段"))
                _fallback_gaps.append({"type": _ty, "item": _item,
                                       "parts": [_pno] if _pno else []})
        _resp["gaps"] = _fallback_gaps
        _resp["stats"]["gaps"] = len(_fallback_gaps)
    # ★ 2026-11-24（用户实报「门板数量是 2」而按部件汇总还是左右门板各 1）：
    #   派生汇总以前直接读 `bom_view_json` 里的旧 `derived_view`（解析落库时算一次），
    #   页面主体却是直查 `cad_parse_parts` —— 手工/补丁改了行（如左右门板合并为
    #   门板×2、底板 550→490）后，表格已变、底部汇总仍是旧分组，两套数字。
    #   这里改为**按当前 parts 现算**；纯分组/计数，O(n)，不调模型、不建树。
    try:
        from backend.bom_tree import derive_bom_panels as _dbp
        _dv = _dbp(cur_parts)
    except Exception:                                         # noqa: BLE001
        _dv = {"total_parts": len(cur_parts), "by_component": [], "proc_summary": []}
    # 缺口按类型分组也由后端做；前端只渲染，不再自己 groupBy。
    _dv = dict(_dv or {})
    _dv.setdefault("total_parts", len(cur_parts))
    _gap_by_type = {}
    for _g in (_resp.get("gaps") or []):
        if not isinstance(_g, dict):
            continue
        _gap_by_type.setdefault(str(_g.get("type") or ""), []).append(_g)
    _dv["gaps_by_type"] = [{"type": _t, "rows": _rows}
                           for _t, _rows in _gap_by_type.items()]
    _dv["gap_rows"] = len(_resp.get("gaps") or [])
    _resp["derived_view"] = _dv
    _prj = _get_bom_view().get("project") or {}
    cur_tree["gap_rows"] = _missing_price_n
    cur_tree["mat"] = round(float(_prj.get("mat") or 0), 4)
    cur_tree["labor"] = round(float(_prj.get("labor") or 0), 4)
    cur_tree["subtotal"] = round(float(_prj.get("subtotal") or 0), 4)

    # ★ 2026-11-30（用户口径）：树里没有“隐式分组/隐式装配”这种对外身份，
    #   所有节点按真实部件/材料/产品下发；内部构建标记不进入 API/缓存。
    def _strip_internal_layout_flags(_nodes):
        for _n in _nodes or []:
            if not isinstance(_n, dict):
                continue
            for _k in ("_phantom", "_implicit", "_synth", "_auto_group"):
                _n.pop(_k, None)
            _strip_internal_layout_flags(_n.get("children"))
    _strip_internal_layout_flags((_resp.get("tree") or {}).get("children"))

    # ★ 2026-12-04（用户口径「材料不会有加工制程也不能有」）：出口最后一道 ——
    #   扁平行（页面表格）与树节点一起收口，材料/派生材料行的本阶加工制程恒为空。
    #   投料制程 feed_route 保留（子件引用父阶制程，材料同样允许）。
    def _clear_mat_routes(_rows):
        for _p in _rows or []:
            if not isinstance(_p, dict):
                continue
            if (str(_p.get("type") or "") == "material"
                    or str(_p.get("category") or "").strip() == "材料"
                    or bool(_p.get("_selfmat")) or bool(_p.get("is_material"))):
                if _p.get("process_routes") or _p.get("process_categories"):
                    _p["process_routes"] = []
                    _p["process_categories"] = []
                    _p["process_category_text"] = ""
    _clear_mat_routes(cur_parts)
    _clear_mat_routes((_resp.get("parts") or []))
    try:
        def _walk_clear(_ns):
            _clear_mat_routes(_ns)
            for _x in (_ns or []):
                if isinstance(_x, dict):
                    _walk_clear(_x.get("children"))
        _walk_clear((_resp.get("tree") or {}).get("children"))
    except Exception as _mce:                                  # noqa: BLE001
        print("[cad_parse_parts/tree] 材料制程清理失败（不影响主流程）：%r" % (_mce,))

    # ★ 2026-12-06（用户口径「两边加工制程得一致，BOM 的加工制程是对的」）：
    #   BOM 页「加工制程」列显示 process_routes 原值（本地规则名），BOR 页
    #   「加工制程名」也落同一个名字（bor_structure.mr_name）—— 两边逐行同名。
    #   早先版本在这里翻成 ERP 工段名（process_mr，焊接 → 深加工工段）下发，
    #   与用户认可的 BOM 口径相反，已整段删除；ERP 工段名只用于推送。

    if _tree_sig:
        try:
            cache_set(_tree_cache_key, _tree_sig, time.time(), _resp, ttl=1800)
        except Exception as _ce:                                # noqa: BLE001
            print("[cad_parse_parts/tree] 缓存写入失败（不影响读取）：%r" % (_ce,))
        # ★ 2026-12-02：同一份响应同步落库，进程重启/换机部署后也直接命中，不再重算。
        try:
            _tsnap.save(pdf_name, _tree_sig, _resp)
        except Exception as _se:                                # noqa: BLE001
            print("[cad_parse_parts/tree] 快照落库失败（不影响读取）：%r" % (_se,))
    return _resp


# ==========================================================================
# ★ 2026-11-23：图纸「图框整图」重建
#   用户实报 BOM 页右侧图纸抽屉 0/0、白板一块。真因是解析期的出图产物落在
#   frames/selection_<hash>/ 子目录（或事后被清理），BOM 页只认 frames/ 根目录。
#   这里给一个可点的重建入口：后台按「全量图框」出图（frames=None → 落根目录 +
#   写库 meta），前端轮询状态、完成后自动重开 BOM 页即可看图。
# ==========================================================================
_FRAME_JOBS = {}
_FRAME_LOCK = threading.Lock()


def _frame_build_src(pdf_name):
    """找该图纸的源文件（dwg/dxf/pdf）：先 uploads，再解析结果目录。"""
    _root = (m.CONFIG.get("result_root") or "")
    try:
        _stems = [pdf_name, os.path.splitext(pdf_name)[0]]
        _src = _find_dwg_source(pdf_name, _stems, _root)
        if _src and os.path.isfile(_src):
            return _src
    except Exception:                                         # noqa: BLE001
        pass
    _cands = [
        os.path.join(_root, "uploads", pdf_name + ext)
        for ext in (".dwg", ".DWG", ".dxf", ".DXF", ".pdf", ".PDF")
    ]
    for _p in _cands:
        if os.path.isfile(_p):
            return _p
    return ""


def api_cad_frames_status(pdf_name: str = ""):
    """只读：本次/上次「重建图纸图」任务状态 + 当前实际出图张数。"""
    pdf_name = (pdf_name or "").strip()
    if not pdf_name:
        return {"ok": False, "msg": "必须传 pdf_name"}
    with _FRAME_LOCK:
        job = dict(_FRAME_JOBS.get(pdf_name) or {})
    try:
        _imgs, _nos, _names = _record_images(pdf_name)
    except Exception:                                         # noqa: BLE001
        _imgs, _nos, _names = [], {}, {}
    job.update({"ok": True, "pdf_name": pdf_name,
                "images": len(_imgs), "frame_nos": _nos, "names": _names,
                "src": _frame_build_src(pdf_name)})
    return job


def api_cad_frames_build(body: dict = None):
    """后台重建图框整图（落 frames/ 根目录）。前端轮询 GET /api/frames/status。"""
    body = body or {}
    pdf_name = (body.get("pdf_name") or "").strip()
    if not pdf_name:
        raise HTTPException(400, "必须传 pdf_name")
    src = _frame_build_src(pdf_name)
    if not src:
        raise HTTPException(400, "找不到该图纸的源文件（uploads 里没有 dwg/dxf/pdf），请重新上传图纸")
    with _FRAME_LOCK:
        job = _FRAME_JOBS.get(pdf_name)
        if job and job.get("running"):
            return {"ok": True, "started": False, "msg": "已在出图中，请稍候"}

        def _run():
            _log = []
            try:
                _recs = m._cad_render_frame_images(src, pdf_name, _log,
                                                   frames=None, max_w=8192) or []
                _imgs, _nos, _names = _record_images(pdf_name)
                _state, _msg = "done", "出图完成：%d 张（图框 %d 个）" % (len(_imgs), len(_recs))
            except Exception as e:                            # noqa: BLE001  # 任务异常写入 job.log，由状态接口回显
                _log.append("[图纸出图] 失败：%s: %s" % (type(e).__name__, e))
                _state, _msg = "error", "出图失败：%s" % (str(e)[:200])
            finally:
                with _FRAME_LOCK:
                    _j = _FRAME_JOBS.get(pdf_name) or {}
                    _j.update({"running": False, "state": _state, "msg": _msg,
                               "log": _log[-25:],
                               "finished_at": time.strftime("%Y-%m-%d %H:%M:%S")})
                    _FRAME_JOBS[pdf_name] = _j

        _FRAME_JOBS[pdf_name] = {"running": True, "state": "running",
                                 "msg": "正在按图框出图（单框 10~30s）",
                                 "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                 "src": src}
        threading.Thread(target=_run, name="frame-build", daemon=True).start()
    return {"ok": True, "started": True, "msg": "已开始重建图纸图（按图框高清出图）"}


# ==========================================================================
# cad_parse_parts → material_master 同步
#   用户口径：cad_parse_parts 有部件/材料行，但 material_master 部件库缺失。
#   根因：db_apply_materials 定义了但没有任何调用方 —— cad_parse_parts 落库后
#   从来没自动同步到 material_master。现在补一个 sync 接口 + 定时触发。
# ==========================================================================
def api_cpp_sync_material_master(body: dict = None):
    """★ 把 cad_parse_parts 里的**可采购物料** → 同步到 material_master。

    规则：
      · 只同步 make_type IN ('外购','自制') 且有 name 的行（产品行不同步），
        且必须通过 `is_procurable_material` 准入（自制件/工序件/图纸件/纯位号一律不写）
      · **排除「待补材质」占位行**（2026-11-11 代码审查）：它们是「这里有材料没补」
        的可视载体，material 留空、没有单价，写进物料主档会变成一条永远算不出钱的假档。
      · category 判定优先用 extra_json（与 _count_rows / _kind 同源），
        不再只凭 make_type + sort_code 前缀臆断。
      · ★ 2026-11-23：**只同步可采购物料**（material_identity_key 非空的行）。
        自制板件/工序件/图纸件/纯图纸位号一律不同步 —— 物料库只该有外购材料。
      · match_key = 物料身份键（材料行取材质键、外购件取件名），不再是 cad_parse_parts.fid
      · fid = make_fid(match_key)（保住「物料主档 ↔ BOM 行」对齐）
      · 已存在 → UPDATE material_master（按 match_key）；**空值不覆盖已有值**
        （`COALESCE(NULLIF(:x,''), 原值)`），否则解析行 sort_code 为空会把人工补好的
        ERP 类别编号清掉
      · 不存在 → INSERT（material_code 留空：ERP 编码只能由 ERP 回写）
      · 去重：同物料键多条 cad_parse_parts 行 → 只写一条 material_master，取信息最全的那行
      · 写入前按 material_master 实陈列宽裁切（material_code 32 / name 64 /
        spec_note 64 / sort_code 32 / fid 40）。

    body: {"pdf_name": "275G11C18"} 可选，不传同步全库
    """
    from common import master_crud as _mc
    from sqlalchemy import text as _txt

    body = body or {}
    pdf_name = (body.get("pdf_name") or "").strip()

    eng = _mc.engine()
    with eng.connect() as c:
        # 1. 取 cad_parse_parts
        # ★ 2026-11-11：SQL 补 extra_json（category 判定的唯一真源）并排除占位行。
        #   占位行 name/part_no 都是短哨兵「待补材质」，material 留空，绝不能进主档。
        _CPP_SYNC_COLS = """name, material, spec, make_type, sort_code, fid,
                       pdf_name, seq, source_flag, node_type, net_l, net_w, net_h,
                       extra_json, part_no"""
        _CPP_SYNC_WHERE = """name IS NOT NULL AND LTRIM(RTRIM(name))<>''
                  AND make_type IN ('外购','自制')
                  AND ISNULL(name,'') NOT IN (N'待补材质', N'待补充物料')
                  AND ISNULL(part_no,'') NOT IN (N'待补材质', N'待补充物料')"""
        if pdf_name:
            rows = c.execute(_txt(f"""
                SELECT {_CPP_SYNC_COLS}
                FROM cad_parse_parts
                WHERE pdf_name=:pdf_name AND {_CPP_SYNC_WHERE}
            """), {"pdf_name": pdf_name}).mappings().all()
        else:
            rows = c.execute(_txt(f"""
                SELECT {_CPP_SYNC_COLS}
                FROM cad_parse_parts
                WHERE {_CPP_SYNC_WHERE}
            """)).mappings().all()

        # 2. 取现有 material_master 的 match_key
        existing = {
            r["match_key"]: r for r in c.execute(_txt("""
                SELECT match_key FROM material_master
            """)).mappings().all()
        }

        # ★ match_key 策略（2026-11-23 修正）：用**物料身份键**，不是 cad_parse_parts.fid。
        #   旧写法 match_key = fid（`001 (1)#13` / `275G11C18#2` 这种行级键）+ 只排除
        #   「待补材质」，于是自制板件、工序件、图纸件、同一板件的每个实例都被建成
        #   一条"物料" —— 物料库因此堆了上千条非外购材料，也是「看 test 却出现
        #   不相干物料」的库端根源。现在：
        #     ① 复用 common.material_fid.material_identity_key 统一取键（材料行取材质键、
        #        外购件取件名），与建档 create() 同一口径；
        #     ② 复用 is_procurable_material 准入闸挡掉自制件/图纸件/纯图纸位号；
        #     ③ fid 列仍写 make_fid(键)，保住「物料主档 ↔ BOM 行」对齐。
        from common.material_fid import material_identity_key, make_fid

        def _sid(r) -> str:
            """这条解析行对应的物料身份键；不是采购物料 → ''（不同步）。"""
            return material_identity_key({
                "name": r.get("name"), "material": r.get("material"),
                "part_no": r.get("part_no"), "make_type": r.get("make_type"),
            }, category=_category(r))

        # 5. 推断 category
        #   ★ 2026-11-11 代码审查：旧实现只凭 make_type == '自制' 就判「部件」、
        #     其余按 sort_code 前缀猜 —— 但 cad_parse_parts 里 113 行在
        #     extra_json.category 标的是「材料」，旧口径会把它们判成
        #     「部件 / 半成品 / 五金配件」，物料主档与 BOM 树口径分家。
        #     现在先认 extra_json（与 _count_rows / _kind 同一真源），
        #     sort_code 前缀只作为**非材料行**的细分（这是 ERP 分类编码，仍有意义）。
        import json as _json

        def _category(r) -> str:
            try:
                ex = _json.loads(r.get("extra_json") or "{}") or {}
            except (ValueError, TypeError):               # silent-by-design: extra_json 坏了按「无类别」走 sort_code 兜底，不中断导出
                ex = {}
            if str(ex.get("category") or "").strip() == "材料" \
                    or ex.get("_selfmat") is True \
                    or str(r.get("name") or "").strip() in ("待补材质", "待补充物料"):
                return "材料"
            mt = r.get("make_type") or ""
            sc = (r.get("sort_code") or "").strip()
            if mt == "自制":
                return "部件"
            # 外购：看 sort_code 前缀
            if sc.startswith("02"):
                return "半成品"
            if sc.startswith(("07", "08", "09")):
                return "五金/配件"
            return "材料"

        # 4. 去重：同物料键合并（同键多行 = 同一物料在多个板件上复用，只写一条）
        #    ★ 2026-11-23：不能"最后一行胜"。同一物料在多行里字段完整度不同
        #      （A 行有 sort_code 没 spec、B 行反过来），盲取末行会把能用的信息丢掉。
        #      按「非空字段数」留信息最全的那行，同分保留先出现的。
        by_key: dict = {}

        def _rich(r) -> int:
            return sum(1 for f in ("name", "material", "spec", "sort_code")
                       if str(r.get(f) or "").strip())

        rich: dict = {}
        for r in rows:
            _k = _sid(r)
            if not _k:
                continue
            if _k not in by_key or _rich(r) > rich[_k]:
                by_key[_k] = r
                rich[_k] = _rich(r)

        # 6. 批量 upsert（match_key = 物料身份键）
        #    ★ 2026-11-11 代码审查：改「按 UPDATE / INSERT 分组 + executemany」。
        #      旧写法 897 行就是 897 次往返；现在至多 2 次（同类 SQL 合并）。
        #    ★ 2026-11-19 代码审查：修掉两处「假成功」。
        #      (a) 列宽。material_code 是 nvarchar(32)，旧写法把 fid 原样塞进去，
        #          spec 只截到 200（spec_note 列只有 64）。实测 1016 行可同步数据里有
        #          23 行 fid 长 33~40 字符（中文长图纸名#序号、32 位哈希#序号），
        #          executemany 撞列宽报「字符串或二进制数据将在列 material_code 中被截断」
        #          → 整组 INSERT 当场中断，这 23 个材料永远进不了物料主档，
        #          而前端照样弹「✅ 当前文件+全库同步完成」。
        #      (b) 计数。SQL Server 默认 XACT_ABORT OFF：第 N 行报错只终止那一条语句，
        #          前 N-1 行仍会在退出 with 时提交，可旧代码 inserted 仍是 0、
        #          skipped 记整组 → 回传数字与库里真实行数对不上。
        #      现在：先按列宽裁切；UPDATE / INSERT 各自一个事务；整组失败时先回读库里
        #      已经写进去多少，再逐行补齐，只有真的写不进去的行才计 failed 并点名。
        inserted = updated = failed = 0
        errors = []

        # material_master 列宽（sys.columns.max_length 对 nvarchar 是字节数，这里换成字符数）
        _MM_W = {"material_code": 32, "match_key": 500, "name": 64, "category": 32,
                 "spec_note": 64, "sort_code": 32, "fid": 40}

        def _fit(v, n: int) -> str:
            s2 = "" if v is None else str(v)
            return s2 if len(s2) <= n else s2[:n]

        def _code(fid: str) -> str:
            """material_code 是 **ERP 物料编码**，这里一律留空。

            ★ 2026-11-23 修根因：旧实现把本地 fid（`275G11C18#2` / `001 (1)#13` /
            `HLBD15-A1-2` 这类图纸件号、或 SUS304/HANDLE 这类英文材质键）直接写成
            material_code，超长的再截断加 #sha1。后果：
              ① 「ERP编码」列被本地 fid 填满，看着像已取号，其实是假码；
              ② 后端 _is_erp_code 把「ASCII ≥5 字符」判成 erp_synced，这些行在
                 「推材料至 ERP」里被判"已同步"静默跳过 —— 用户以为推了，ERP 里没有；
              ③ 每次同步都刷新一遍假码，永远清不干净。
            material_code 只能由 ERP 材质主数据同步 / 推送成功回写。本地身份用 fid 列。
            """
            return ""

        _upd, _ins = [], []
        for k, r in by_key.items():
            cat = _category(r)
            # 计量口径：复用缺口补档的同一套推断（金属 kg / 面材 m² / 条材 m），
            # 不再一律写「个」—— 写成「个」会让几何量算拿不到重量，材料费静默记 0。
            try:
                from business_logic.biz_gap_detect import infer_material_units
                _uu, _pu, _fac, _note = infer_material_units(k)
            except Exception:                                  # noqa: BLE001
                _uu, _pu = "个", "个"
            p = {"code": _code(k), "key": _fit(k, _MM_W["match_key"]),
                 "fid": _fit(make_fid(k), _MM_W["fid"]),
                 "name": _fit(r["name"], _MM_W["name"]),
                 "cat": _fit(cat, _MM_W["category"]),
                 # ★ 2026-11-23 用户口径「材料不取尺寸存档」：部件行 spec 是**宿主板件尺寸**，
                 #   不是材料自身规格；不能再写进物料库 spec_note。
                 #   物料规格/长宽高只能来自 ERP 物料主档（biz_material_dims 回填）。
                 "spec": "",
                 "sort_code": _fit(r.get("sort_code"), _MM_W["sort_code"]),
                 "u": _fit(_uu, 16) or "个", "pu": _fit(_pu, 16) or "个"}
            (_upd if k in existing else _ins).append(p)

        _UPD_SQL = """
            UPDATE material_master SET
                name     = COALESCE(NULLIF(:name, ''), name),
                category = COALESCE(NULLIF(:cat, ''), category),
                spec_note= COALESCE(NULLIF(:spec, ''), spec_note),
                sort_code= COALESCE(NULLIF(:sort_code, ''), sort_code),
                updated_at=GETDATE()
            WHERE match_key=:key
        """
        _INS_SQL = """
            INSERT INTO material_master
                (material_code, match_key, name, category, spec_note,
                 sort_code, fid, price, usage_unit, purchase_unit,
                 created_at, updated_at)
            VALUES
                (:code, :key, :name, :cat, :spec, :sort_code,
                 :fid, 0, :u, :pu,
                 GETDATE(), GETDATE())
        """

        def _in_master(key: str) -> bool:
            """回读：这条 match_key 现在到底在不在库里（整组失败时用来定真数）。"""
            with eng.connect() as c2:
                return c2.execute(_txt(
                    "SELECT 1 AS hit FROM material_master WHERE match_key=:key"
                ), {"key": key}).first() is not None

        def _apply(label: str, sql: str, group: list, readback: bool = True) -> int:
            """整组一个事务；整组失败就回读已写入的行、逐行补齐。返回真实写进去的行数。

            readback=False（UPDATE 用）：目标行本来就在库里，回读只能证明"行存在"，
            证明不了"这一行更新成功" —— 那就逐行重试并按结果计数，不虚报。
            """
            nonlocal failed
            if not group:
                return 0
            try:
                with eng.begin() as tx:
                    tx.execute(_txt(sql), group)
                return len(group)
            # silent-by-design: 失败已记入 errors 并退化成逐行补齐，不是把错吞掉
            except Exception as e:                          # noqa: BLE001
                errors.append(f"{label} 整组失败（{len(group)} 行），逐行补齐："
                              f"{str(e)[:80]}")
            done = 0
            for p in group:
                if readback and _in_master(p["key"]):
                    done += 1        # 报错前已经提交的那几行，别重复计也别再写
                    continue
                try:
                    with eng.begin() as tx:
                        tx.execute(_txt(sql), p)
                    done += 1
                # silent-by-design: 失败已计 failed 并点名到 errors，前端会把原因显示出来
                except Exception as e2:                     # noqa: BLE001
                    failed += 1
                    errors.append(f"{label} 失败 fid={p['key']}: {str(e2)[:80]}")
            return done

        inserted = _apply("INSERT", _INS_SQL, _ins)
        updated = _apply("UPDATE", _UPD_SQL, _upd, readback=False)
        # skipped 只留给「根本没进写入分组」的行；写失败的已单独计 failed，不重复记
        skipped = len(by_key) - inserted - updated - failed

    ok = failed == 0
    if failed:
        _mark = "⚠"
        _tailmsg = f" 失败{failed}行"
    elif errors:
        _mark = "⚠"
        _tailmsg = "（整组失败，已逐行补齐）"
    else:
        _mark = "✅"
        _tailmsg = ""
    return {"ok": ok, "inserted": inserted, "updated": updated,
            "failed": failed, "skipped": skipped, "errors": errors[:10],
            "scanned": len(rows), "deduped": len(by_key),
            "msg": (f"{_mark} scanned={len(rows)} deduped={len(by_key)} "
                    f"inserted={inserted} updated={updated} skipped={skipped}{_tailmsg}")}


# ---------- BOM 直查/写库 5 条：声明在 bom_router，实现在本文件（T1.4 2026-11-13） ----------
# 必须放在文件末尾：注入要引用本文件下方才定义的 api_cad_parse_parts 等函数。
bom_router.inject_impl({
    "api_cad_parse_parts": api_cad_parse_parts,
    "api_cad_parse_parts_update": api_cad_parse_parts_update,
    "api_cad_parse_parts_create_assemblies": api_cad_parse_parts_create_assemblies,
    "api_cad_parse_parts_files": api_cad_parse_parts_files,
    "api_bom_preview_tree": api_bom_preview_tree,
    "api_bom_diff": api_bom_diff,
"api_cad_parse_parts_tree": api_cad_parse_parts_tree,
    "api_bom_versions": api_bom_versions,
    "api_bom_version_diff": api_bom_version_diff,
    "api_cad_frames_status": api_cad_frames_status,
    "api_cad_frames_build": api_cad_frames_build,
    "api_cpp_sync_material_master": api_cpp_sync_material_master,
})


# ---------- 知识库（DINOv2 + FAISS 图纸相似检索，2026-11-26） ----------
# 路由独立导入服务层，不注入本文件；模型/权重缺失只在调用接口时返回错误，
# 不影响主服务启动。
try:
    from backend.routers import kb_router
    app.include_router(kb_router.router)
except Exception as _kb_e:                                  # noqa: BLE001
    print(f"[提示] 知识库路由挂载失败：{type(_kb_e).__name__}: {_kb_e}")


# ---------- 以图搜同款 / 比价找货源（设置 → 舆情管理，2026-11-26） ----------
# 独立服务层（只依赖 backend.biz_image_sourcing），不注入本文件；Playwright 走系统 Edge。
try:
    from backend.routers import sourcing_router
    app.include_router(sourcing_router.router)
except Exception as _sc_e:                                   # noqa: BLE001
    print(f"[提示] 以图搜同款路由挂载失败（不影响主服务）：{type(_sc_e).__name__}: {_sc_e}")


# ---------- GNN 结构推理器（可选旁路，2026-11-13） ----------
# ★ 必须放在文件末尾：include_router 要引用本文件下方才定义的函数（注入顺序铁律）。
# ★ 整段 try/except 兜底：gnn 是可选增强，任何导入/注册异常都只告警，
#   绝不因它让 `import backend.web_api` 失败（否则下次重启整站起不来）。
# ★ 默认 config.enabled=false，挂上路由也不产生任何 DB/计算开销。
try:
    from backend.routers import gnn_router
    app.include_router(gnn_router.router)
except Exception as _gnn_e:                                  # noqa: BLE001
    print(f"[提示] GNN 路由挂载失败（不影响主服务）：{type(_gnn_e).__name__}: {_gnn_e}")


if __name__ == "__main__":
    main()

