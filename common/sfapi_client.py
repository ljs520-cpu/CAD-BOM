# -*- coding: utf-8 -*-
"""sfapi_client —— 数夫 sfapi 通用取数客户端（BaseFormInter/GetData）。

一句话
------
任何「表单接口取数」都走这里：业务模块只传表单号 / 接口号 / 返回字段，
不再各写一套 urllib。IP、端口、账号、超时全部读配置，代码里不出现硬编码地址。

配置（config_app.json → erp_api 段；环境变量优先级更高）
---------------------------------------------------------
    base_url            http://<ERP_SERVER>:1203         ← IP/端口只在配置中改
    path                /sfapi/BaseFormInter/GetData
    username / password Basic Auth 账号
    timeout / retries / retry_delay
    form_code           ADM001        （取数默认值，调用时可覆盖）
    inter_code          ADM_USRMST
    return_fields       fUsrName
    oth_where           1=1
    f_user_code         Administrator
    f_user_name         System Manager

环境变量：CAD_BOM_ERP_API_URL / CAD_BOM_ERP_API_USER / CAD_BOM_ERP_API_PWD

返回契约（2026-10-23 实测）
---------------------------
    {"Status":200,"Succeed":1,
     "Data":{"InterDataList":[
        {"fFormCode":"ADM001","fInterCode":"ADM_USRMST",
         "Data":[{"fusrid":"005425","fusrname":"李明"}, ...]}]},
     "ErrorMessage":null}

    ★ 关键：返回字段名是**小写**（fusrid / fusrname），不是请求里的 fUsrName。
      实测请求 fReturnFields="fUsrName" 时，服务端仍回 fusrid + fusrname 两列。

用法
----
    from common import sfapi_client as sf

    r = sf.get_form_inter_data(inter_code="ADM_USRMST")
    for row in r["rows"][:3]:
        print(row["fusrid"], row["fusrname"])

    # 一次取多个接口（服务端 InterInfoList 支持多元素）
    r = sf.get_multi([{"fInterCode": "ADM_USRMST", "fReturnFields": "fUsrName"}])

    # 原样调用任意 sfapi 路径 / 任意 payload
    sf.post_json({"fFormCode": "ADM001", ...}, path="/sfapi/xxx")

命令行自检
----------
    python -m common.sfapi_client            # 打印配置 + 取前 3 条
    python -m common.sfapi_client --n 10     # 取前 10 条
"""

import base64
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request

# 允许直接 `python common/sfapi_client.py` 运行（把项目根加入 sys.path）
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

DEFAULT_PATH = "/sfapi/BaseFormInter/GetData"


class SfapiError(RuntimeError):
    """网络 / HTTP / 业务失败统一异常，便于上层一次性捕获并翻译成人话。"""


_LOG = logging.getLogger("cad_bom.erp")


def _net_reason(e, url):
    """网络层失败 → 可直出的中文诊断。

    ★ 2026-11-16（同步报错排查）：原先文案是 `网络错误：{异常类名}: {异常}`，
      含 ConnectionResetError 这类英文类名 → 被 common/api_errors 的正则判为
      「技术明细」→ 对外统一脱敏成「服务内部错误…（trace=xxx）」，用户在同步弹窗里
      只看到一句 trace，误以为是本地数据问题。这里改成分型的中文诊断：
        · 不含英文异常类名 / 绝对路径 / SQL → 不会被脱敏，真因直达界面；
        · 原始异常对象由调用方写服务端日志（_LOG.warning），排障信息不丢。
    """
    if isinstance(e, ConnectionResetError):
        return ("ERP 在 TCP 握手后立即断开了 HTTP 请求（%s）。本机实测：换 UA、短连接、"
                "空 body、错误密码、无认证头、根路径 / —— 全部被同样断开，说明是 ERP 服务端"
                "或中间网络设备在 HTTP 层拒绝访问，不是本地数据问题。请 ERP 管理员确认："
                "① ERP 服务是否真的在运行（不能只看端口在 listen）；"
                "② ERP 前面是否有代理 / 防火墙 / IPS 在约 1 秒内掐断请求；"
                "③ ERP 端连接数或授权许可是否已满；"
                "④ 跨网段（本机 192.168.28.x → ERP 192.168.21.x）是否只放行了 TCP 握手"
                "而未放行 HTTP 内容。" % url)
    if isinstance(e, ConnectionRefusedError):
        return ("ERP 拒绝连接（%s）：端口未监听或服务已停止。请确认 ERP 服务已启动、"
                "base_url 的 IP 与端口正确。" % url)
    if isinstance(e, TimeoutError):
        return ("ERP 请求超时（%s）：ERP 端长时间无响应，通常是该接口查询数据量过大、"
                "数据库执行慢或网络中断。可稍后重试，或让 ERP 侧检查该接口。" % url)
    if isinstance(e, urllib.error.URLError):
        return ("无法连接 ERP（%s）：网络不可达或地址解析失败。请确认 ERP 服务在线、"
                "本机与 ERP 同网段或路由可达。" % url)
    return ("调用 ERP 失败（%s）：网络层异常，请检查 ERP 服务与网络连通性。" % url)


def describe_net_error(e, url=""):
    """公开入口：把网络层异常翻译成可直出的中文诊断。

    给不走 post_json、但自己发 urllib 请求的旁路模块用（如 frontend/biz_erp_catalog
    拉单位字典），避免它们 `except Exception: return []` 把「ERP 不可达」伪装成「空列表」。
    """
    return _net_reason(e, url)


# ---------------------------------------------------------------- 配置
def _cfg():
    """读取 erp_api 配置段（缺失时返回 {}，绝不抛——配置问题不能拖垮服务）。"""
    try:
        from common.app_config import erp_api_settings_dict
        return erp_api_settings_dict() or {}
    except Exception:                                            # noqa: BLE001
        return {}


def _env(*names):
    """按顺序取第一个非空环境变量。"""
    for n in names:
        v = os.environ.get(n)
        if v is not None and str(v).strip() != "":
            return str(v).strip()
    return ""


def base_url(cfg=None):
    """接口根地址，如 http://<ERP_SERVER>:1203（去掉末尾斜杠）。"""
    cfg = _cfg() if cfg is None else (cfg or {})
    return str(cfg.get("base_url") or "").rstrip("/")


def endpoint(cfg=None, path=None):
    """完整 URL；path 为空时取配置里的默认路径。"""
    cfg = _cfg() if cfg is None else (cfg or {})
    return base_url(cfg) + str(path or cfg.get("path") or DEFAULT_PATH)


def _auth_header(cfg):
    """Basic Auth 头。用户名为空时不发认证头（由服务端决定是否放行）。"""
    u = _env(cfg.get("username_env") or "CAD_BOM_ERP_API_USER") or str(cfg.get("username") or "")
    if not u:
        return ""
    p = _env(cfg.get("password_env") or "CAD_BOM_ERP_API_PWD") or str(cfg.get("password") or "")
    token = base64.b64encode(("%s:%s" % (u, p)).encode("utf-8")).decode("ascii")
    return "Basic " + token


# ---------------------------------------------------------------- 底层 HTTP
def _decode(raw):
    """响应字节 → str：优先 UTF-8，失败回落 GBK（部分国产 ERP 仍回 GBK）。"""
    for enc in ("utf-8", "utf-8-sig", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def post_json(payload, path=None, cfg=None, timeout=None, retries=None, headers=None):
    """POST JSON 到 sfapi（带 Basic Auth），返回解析后的 dict。

    重试策略（与项目 VLM 客户端一致）：网络错误 / 5xx / 429 指数退避重试；
    401 直接抛出友好提示（账号问题重试无意义）；其余 4xx 直接抛出。
    """
    cfg = _cfg() if cfg is None else (cfg or {})
    if isinstance(cfg, dict) and cfg.get("__api_disabled__"):
        raise SfapiError(str(cfg.get("__api_disabled__")))
    url = endpoint(cfg, path)
    if not url.startswith("http"):
        raise SfapiError("未配置 erp_api.base_url（config_app.json），无法调用 ERP 接口")

    timeout = float(timeout if timeout is not None else (cfg.get("timeout") or 20))
    retries = int(retries if retries is not None else (cfg.get("retries") or 2))
    delay = float(cfg.get("retry_delay") or 1.0)

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    hdrs = {"Content-Type": "application/json; charset=utf-8", "Accept": "application/json"}
    auth = _auth_header(cfg)
    if auth:
        hdrs["Authorization"] = auth
    if headers:
        hdrs.update(headers)

    last = None
    for attempt in range(retries + 1):
        _delay = delay
        req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                text = _decode(resp.read())
                try:
                    return json.loads(text)
                except json.JSONDecodeError as e:
                    raise SfapiError("响应不是合法 JSON（%s）：%s"
                                     % (type(e).__name__, text[:300])) from e
        except urllib.error.HTTPError as e:                       # 注意：须先于 URLError
            try:
                txt = _decode(e.read())
            except Exception:                                     # noqa: BLE001
                txt = ""
            if e.code == 401:
                # ★ 2026-12-03（用户实报「处理全部缺口 401」）：部署机最常见的坑是
                #   「username 有、password 留空」（配置注释就建议对外环境清空密码、
                #   改用环境变量）。空密码照样发 Basic，ERP 必回 401，但旧文案只说
                #   「检查账号密码」，看不出到底缺哪一半 → 这里把生效账号与空密码直说。
                _u = _env(cfg.get("username_env") or "CAD_BOM_ERP_API_USER") \
                    or str(cfg.get("username") or "")
                _p = _env(cfg.get("password_env") or "CAD_BOM_ERP_API_PWD") \
                    or str(cfg.get("password") or "")
                raise SfapiError(
                    "认证失败（401）：请检查 config_app.json 的 erp_api.username / password，"
                    "或环境变量 CAD_BOM_ERP_API_USER / CAD_BOM_ERP_API_PWD"
                    "（本次生效账号：%s%s）"
                    % (_u or "空", "，密码为空" if not _p else "")) from e
            last = SfapiError("HTTP %s %s：%s" % (e.code, e.reason, (txt or "")[:300]))
            if e.code < 500 and e.code != 429:                    # 4xx 重试无意义
                raise last from e
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            # ★ 2026-11-16：RST / 拒绝 是**确定性拒绝**（同一时刻连根路径也断），
            #   按 1s、2s 退避只是让「同步 ERP 主数据」弹窗每个失败项白等 3~6 秒，
            #   5 个阶段串下来就能白等半分钟。这里把确定性拒绝的退避降到 0.3 阶梯，
            #   重试次数本身不改（偶发抖动仍能恢复一次）。
            last = SfapiError(_net_reason(e, url))
            _LOG.warning("[sfapi] 网络错误 attempt=%d/%d url=%s 原始异常=%r",
                         attempt + 1, retries + 1, url, e)
            if isinstance(e, (ConnectionResetError, ConnectionRefusedError)):
                # ★ 2026-11-16 实测定案：ERP 的 RST 是**确定性拒绝** —— 同一时刻连
                #   `fOthWhere=1=1` 的最小请求也断，3 次重试全断（单次 ping 4.16s
                #   ＝ 3×1.4s + 2 次退避）。重试救不回来，只是把 1.4s 拖成 6.2s；
                #   ERP 复核要打 2 个接口 → 白等 12.5s，这就是「打开复核 14s」的真因
                #   （本地组装 where+payload+json.dumps 实测仅 0.10ms，与组装无关）。
                #   所以确定性拒绝**一次就抛**，把真因立刻交给上层；偶发抖动由用户
                #   再点一次 / 定时任务下一轮重来承担。
                raise last from e
        if attempt < retries:
            time.sleep(_delay * (attempt + 1))
    raise last or SfapiError("调用失败（未知原因）")


def ensure_reachable(cfg=None, connect_timeout=3.0):
    """快速 TCP 连通性探测：连不上立即抛 SfapiError，避免上层多分片逐个等满超时。

    只做 TCP 层握手，不发 HTTP 请求。返回 "host:port"。
    典型用途：批量分片同步前先探一次，外部 ERP 不可达时在数秒内快速失败，
    而不是让几十上百个分片各自等满 20s 超时与重试（实测 82 片会挂数十分钟）。
    """
    import socket
    import urllib.parse
    url = base_url(cfg)
    if isinstance(cfg, dict) and cfg.get("__api_disabled__"):
        raise SfapiError(str(cfg.get("__api_disabled__")))
    if not url.startswith("http"):
        raise SfapiError("未配置 erp_api.base_url（config_app.json），无法连接 ERP")
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname
    port = parts.port or (443 if parts.scheme == "https" else 80)
    if not host:
        raise SfapiError("erp_api.base_url 无法解析主机：%s" % url)
    try:
        with socket.create_connection((host, port), timeout=connect_timeout):
            return "%s:%s" % (host, port)
    except OSError as e:
        raise SfapiError(
            "ERP 连接失败（%s:%s 在 %.0f 秒内无响应，%s）：请确认 ERP 服务已启动、"
            "网络可达，或检查 erp_api.base_url 的 IP 与端口。"
            % (host, port, connect_timeout, type(e).__name__))


# ---------------------------------------------------------------- 响应解析
def _succeed(resp):
    """业务成功标记：Succeed 兼容 1 / true / "1" / "ok" 等写法。"""
    v = resp.get("Succeed") if isinstance(resp, dict) else None
    if v is None and isinstance(resp, dict):
        v = resp.get("succeed")
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return int(v) == 1
    return str(v).strip().lower() in ("1", "true", "ok", "success", "yes")


def _extract(resp):
    """从响应 envelope 抽行。返回 (bys, flat)：bys 按接口号分组，flat 为全部行。

    兼容三种形态：标准 InterDataList / Data 直接是数组 / 顶层 rows。
    所有行的键统一小写去空白，便于业务层按别名匹配。
    """
    bys, flat = {}, []
    data = resp.get("Data") if isinstance(resp, dict) else None
    if data is None and isinstance(resp, dict):
        data = resp.get("data")

    items = None
    if isinstance(data, dict):
        items = (data.get("InterDataList") or data.get("interDataList")
                 or data.get("InterData"))
    elif isinstance(data, list):
        items = [{"Data": data}]
    if not items and isinstance(resp, dict):
        items = resp.get("rows") or resp.get("Rows")

    for it in (items or []):
        if not isinstance(it, dict):
            continue
        code = str(it.get("fInterCode") or it.get("fintercode") or "").strip()
        rows = it.get("Data")
        if rows is None:
            rows = it.get("data")
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list):
            rows = []
        norm = [{str(k).strip().lower(): v for k, v in r.items()}
                for r in rows if isinstance(r, dict)]
        bys.setdefault(code, []).extend(norm)
        flat.extend(norm)
    return bys, flat


# ---------------------------------------------------------------- 业务封装
def build_payload(inter_items, form_code=None, f_user_code=None, f_user_name=None,
                  cfg=None, extra=None):
    """组请求体（字段名严格对齐服务端：fInterCode / fIfOpenCustomFld）。"""
    cfg = _cfg() if cfg is None else (cfg or {})
    items = []
    for it in (inter_items or []):
        it = dict(it)
        items.append({
            "fInterCode": str(it.get("fInterCode") or it.get("inter_code") or "").strip(),
            "fReturnFields": (it["fReturnFields"] if "fReturnFields" in it
                              else it.get("return_fields", "")),
            "fOthWhere": (it["fOthWhere"] if "fOthWhere" in it
                          else it.get("oth_where", "1=1")),
            "fOrder": (it["fOrder"] if "fOrder" in it else it.get("order", "")),
            "fIfOpenCustomFld": bool(it.get("fIfOpenCustomFld",
                                            it.get("if_open_custom_fld", False))),
        })
    payload = {
        "fFormCode": form_code or cfg.get("form_code") or "",
        "InterInfoList": items,
        "fUserCode": f_user_code or cfg.get("f_user_code") or "Administrator",
        "fUserName": f_user_name or cfg.get("f_user_name") or "System Manager",
    }
    if extra:
        payload.update(extra)
    return payload


def get_multi(inter_items, form_code=None, f_user_code=None, f_user_name=None,
              extra=None, cfg=None, raise_on_error=False, include_raw=False):
    """一次调用取多个接口。返回统一结构（ok/rows/bys/count/message/payload）。

    raise_on_error=False（默认）时不抛异常，把失败原因放在 message 里，
    方便 Web 层直接回显给用户；需要严格模式时传 True。
    """
    cfg = _cfg() if cfg is None else (cfg or {})
    payload = build_payload(inter_items, form_code, f_user_code, f_user_name, cfg, extra)
    url = endpoint(cfg)
    try:
        resp = post_json(payload, cfg=cfg)
    except SfapiError as e:
        if raise_on_error:
            raise
        return {"ok": False, "mode": "api", "url": url, "status": None,
                "succeed": False, "rows": [], "bys": {}, "count": 0,
                "message": str(e), "payload": payload}

    succeed = _succeed(resp)
    bys, flat = _extract(resp)
    err_msg = resp.get("ErrorMessage") if isinstance(resp, dict) else None
    ok = succeed and err_msg in (None, "", 0, "0")
    if ok:
        msg = "取到 %d 条" % len(flat)
    else:
        msg = err_msg or ("接口返回失败（Succeed=%s, Status=%s）"
                          % (resp.get("Succeed"), resp.get("Status")))
    out = {"ok": ok, "mode": "api", "url": url,
           "status": resp.get("Status") if isinstance(resp, dict) else None,
           "succeed": succeed, "rows": flat, "bys": bys,
           "count": len(flat), "message": str(msg), "payload": payload}
    if include_raw:
        out["raw"] = resp
    if not ok and raise_on_error:
        raise SfapiError(out["message"])
    return out


def get_form_inter_data(form_code=None, inter_code=None, return_fields=None,
                        oth_where=None, order=None, if_open_custom_fld=None,
                        f_user_code=None, f_user_name=None, extra=None,
                        cfg=None, raise_on_error=False, include_raw=False):
    """单接口取数（最常用）。参数为 None 时回落 config_app.json 的 erp_api 默认值。"""
    cfg = _cfg() if cfg is None else (cfg or {})
    inter = {
        "fInterCode": inter_code or cfg.get("inter_code") or "",
        "fReturnFields": cfg.get("return_fields", "") if return_fields is None else return_fields,
        "fOthWhere": cfg.get("oth_where", "1=1") if oth_where is None else oth_where,
        "fOrder": cfg.get("order", "") if order is None else order,
        "fIfOpenCustomFld": (bool(cfg.get("if_open_custom_fld", False))
                             if if_open_custom_fld is None else bool(if_open_custom_fld)),
    }
    return get_multi([inter], form_code=form_code, f_user_code=f_user_code,
                     f_user_name=f_user_name, extra=extra, cfg=cfg,
                     raise_on_error=raise_on_error, include_raw=include_raw)


def ping(cfg=None):
    """连通性自检：按配置取一次数（默认 1=1，实测约 0.4s）。"""
    r = get_form_inter_data(cfg=cfg, oth_where="1=1")
    return {"ok": r["ok"], "url": r["url"], "count": r["count"], "message": r["message"]}


# ---------------------------------------------------------------- 命令行自检
if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="sfapi 通用客户端自检")
    ap.add_argument("--ping", action="store_true", help="只探连通性")
    ap.add_argument("--form", default=None, help="表单号，默认取配置")
    ap.add_argument("--inter", default=None, help="接口号，默认取配置")
    ap.add_argument("--fields", default=None, help="返回字段，默认取配置")
    ap.add_argument("--where", default=None, help="过滤条件，默认取配置")
    ap.add_argument("--n", type=int, default=3, help="打印前 n 条")
    a = ap.parse_args()

    _c = _cfg()
    print("base_url :", base_url(_c) or "(未配置 erp_api.base_url)")
    print("endpoint :", endpoint(_c))
    print("form/code:", _c.get("form_code"), "/", _c.get("inter_code"))
    print("user     :", _c.get("username"), "(密码已隐藏)")

    if a.ping:
        p = ping()
        print("\nping ok  :", p["ok"], "| rows", p["count"], "|", p["message"])
        sys.exit(0 if p["ok"] else 1)

    r = get_form_inter_data(form_code=a.form, inter_code=a.inter,
                            return_fields=a.fields, oth_where=a.where, cfg=_c)
    print("\nok       :", r["ok"], "| HTTP", r["status"], "| rows", r["count"])
    print("message  :", r["message"])
    for row in r["rows"][:max(1, a.n)]:
        print("   ", row)
