# -*- coding: utf-8 -*-
"""配置相关路由：系统配置、VLM模型管理、费用参数。"""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict

router = APIRouter(prefix="/api", tags=["配置管理"])

# 引擎实例（由主文件启动后注入）
m = None

def inject_engine(engine_module):
    """主文件启动后调用，注入引擎实例 m。"""
    global m
    m = engine_module


# ---------- Pydantic 请求模型 ----------
class VLMConfigIn(BaseModel):
    """/api/config 写入体：VLM 连接配置。"""
    model_config = ConfigDict(extra="ignore")
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    enable_thinking: bool = False


@router.get("/app-config")
def app_config_read():
    """部署级配置只读快照（数据库 / 日志 / 存储路径）。"""
    try:
        from common.app_config import describe
        cfg = describe()
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    try:
        from common.version import as_dict as _ver_dict
        version = _ver_dict()
    except Exception:
        version = None
    return {"ok": True, "config": cfg, "version": version}


class AppConfigIn(BaseModel):
    """页面「数据库 / 存储 / 日志」保存体（只认 app_config._APP_WRITABLE）。"""
    model_config = ConfigDict(extra="ignore")
    db: dict = {}
    logs: dict = {}
    storage: dict = {}


@router.post("/app-config")
def app_config_write(payload: AppConfigIn):
    """保存页面修改的数据库 / 存储 / 日志配置。

    与 ERP 接口配置分开：库/目录写错会让整站连错库，所以走专用入口，
    只接受白名单键；密码留空 = 不改。保存后下一次读配置立即生效。
    """
    try:
        from common.app_config import describe, save_app_config
        patch = payload.model_dump()
        res = save_app_config(patch)
        return {"ok": True, "written": res.get("written", {}),
                "changed": res.get("changed", False),
                "files": res.get("files", {}),
                "config": describe()}
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, "保存系统配置失败：%s: %s" % (type(e).__name__, e))


def _mask_key(k: str) -> str:
    """密钥掩码：只露末 4 位，供用户确认当前生效的是哪把 key。"""
    k = (k or "").strip()
    if not k:
        return ""
    if len(k) <= 4:
        return "****"
    return "****" + k[-4:]


@router.get("/config")
def config_read():
    vlm = m.CONFIG.get("vlm", {})
    _key = str(vlm.get("api_key") or "")
    return {"base_url": vlm.get("base_url", ""), "model": vlm.get("model", ""),
            # ★ 2026-11-11（审计 P0-2）：不再明文回传密钥。
            #   原实现把 api_key 直接返回给任何能连上端口的人，配合无认证监听
            #   等于把模型额度公开。现在只回掩码 + 是否已配置。
            "api_key": "",
            "api_key_masked": _mask_key(_key),
            "api_key_set": bool(_key),
            "api_key_env": vlm.get("api_key_env", ""),
            "enable_thinking": bool(vlm.get("enable_thinking"))}


@router.post("/config")
def config_write(payload: VLMConfigIn):
    cfg = m.CONFIG.setdefault("vlm", {})
    for f in ("base_url", "model", "api_key"):
        v = (getattr(payload, f) or "").strip()
        # 掩码回灌保护：前端把 api_key_masked 原样提交时，绝不能覆盖真实密钥。
        if f == "api_key" and (not v or v.startswith("****")):
            continue
        if v:
            cfg[f] = v
    cfg["enable_thinking"] = bool(getattr(payload, "enable_thinking", False))
    # ★ 2026-11-11（审计 P0-4）：不再把密钥写进 os.environ。
    #   进程环境对子进程（run_server 会用 Popen 拉起 web_gui）、崩溃转储、
    #   任意依赖库都可见；biz_vlm_parse / engine_bom 已改为优先读 cfg["api_key"]。
    # 把思考模式开关写进 config_overlay.json
    try:
        import os
        _here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        path = getattr(m, "_OVERHEAD_PATH", None) or os.path.join(_here, "config_overlay.json")
        from common.config_overlay import set_vlm_thinking
        set_vlm_thinking(path, cfg["enable_thinking"])
    except Exception:
        pass  # 失败静默，不影响主流程
    try:
        m.save_vlm_config()
    except Exception as e:
        return {"ok": False, "error": f"配置已在当前进程生效，但落盘失败：{e}"}
    return {"ok": True, "model": cfg.get("model")}


@router.get("/cache/stats")
def cache_stats():
    from business_logic.biz_cache import cache_stats as _cache_stats
    try:
        return _cache_stats()
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.get("/operation-log")
def operation_log(limit: int = 100):
    from business_logic.biz_operation_log import list_logs
    try:
        rows = list_logs(limit=limit)
        return {"ok": True, "rows": rows}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ===================== VLM 模型配置（T1.4 2026-11-13 从 web_api 搬入） =====================
# 只搬「声明」，实现仍由主文件 inject_core 注入：这 7 条依赖 web_api 的
# `_ensure_vlm_models_table` / `_vlm_models_apply` / `_vlm_probe_cfg_fast` 等模块级符号，
# 连实现一起搬会重演 2026-11-08「七区重构」的 NameError 事故。
# 注入调用**不做异常翻译**（原样冒泡 → FastAPI 500），保证与原行为逐字节一致：
# 这些实现内部已自行 try/except 返回 {"ok": false, "error": ...}，不能被边界层改成 400。
_IMPL = {}


def inject_core(impl):
    """主文件启动后注入真实实现函数表（键 = web_api 里的函数名）。"""
    global _IMPL
    _IMPL = dict(impl or {})


def _impl(name):
    fn = _IMPL.get(name)
    if fn is None:
        from fastapi import HTTPException
        raise HTTPException(501, "实现未注入：%s" % name)
    return fn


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
    enable_thinking: bool = False


class VLMProbeIn(BaseModel):
    """/api/vlm/ping 探测体：传 base_url+model 即按该套配置探测（不写 CONFIG）；
    全空则测当前生效配置。"""
    model_config = ConfigDict(extra="ignore")
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    api_key_env: str = ""
    enable_thinking: bool = False


@router.get("/vlm/models")
def vlm_models_list():
    """模型配置列表；密钥只返回是否存在，不返回原值。"""
    return _impl("vlm_models_list")()


@router.post("/vlm/models")
def vlm_models_save(p: VLMModelIn):
    return _impl("vlm_models_save")(p=p)


@router.post("/vlm/models/{rid}/select")
def vlm_models_select(rid: int):
    """解析时选模型：is_default 唯一化 + 写进当前进程 CONFIG（下次解析即用这套）。"""
    return _impl("vlm_models_select")(rid=rid)


@router.delete("/vlm/models/{rid}")
def vlm_models_delete(rid: int):
    return _impl("vlm_models_delete")(rid=rid)


@router.post("/vlm/models/{rid}/ping")
def vlm_models_ping(rid: int):
    """「点谁测谁」权威实现：按库中该行配置探测，只读，不写 CONFIG/overlay/库。"""
    return _impl("vlm_models_ping")(rid=rid)


@router.get("/vlm/ping")
def vlm_ping_get(p: VLMProbeIn = None):
    return _impl("_vlm_ping_impl")(p=p)


@router.post("/vlm/ping")
def vlm_ping_post(p: VLMProbeIn = None):
    return _impl("_vlm_ping_impl")(p=p)
