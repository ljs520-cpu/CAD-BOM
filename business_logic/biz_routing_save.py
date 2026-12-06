# -*- coding: utf-8 -*-
"""biz_routing_save —— 向数夫 ERP 新增「制程资料」（MRoutingData_Inter，2026-11-04）。

接口（用户给的《制程资料保存接口文档-v1》）
--------------------------------------------
    POST http://<erp>/sfapi/action?code=MRoutingData_Inter
    Authorization: Basic base64(用户名:密码)      ← 与其它 sfapi 接口共用 erp_api 账号

请求体
------
    {
      "DataId": "uuid",
      "Datas": {"TbMst": [{
          "fMRCode": "...", "fMRName": "...",      ← 必填
          ...其余选填字段按文档...
      }]},
      "SyncDate": "2026-11-04 19:30:00"
    }

返回体：{"Succeed": "1", "Status": "200", "ErrorMessage": "..."}
  Succeed=1 才算成功；失败时 ErrorMessage 原样回给界面，不许静默。

口径
----
    · 只发「用户填了的字段」：空字符串一律不上送，避免把 ERP 的默认值冲掉；
    · 枚举字段（是否启用/移转方式/制程类型…）在本地先校验取值，错值直接 400，
      不带病打到 ERP；
    · 操作人/操作日期：表单没填时用 erp_api_routing 的 f_user_code / f_user_name
      兜底（Administrator / System Manager），日期取当前时间；
    · dry_run=True 只构造 payload 不发送，界面用来「先看一眼要发什么」；
    · 本模块**只写 ERP，不碰本地库** —— 制程是 ERP 主数据，本地 routing_detail
      只存「工序行」，不存制程定义（见 biz_routing_sync 的两类行说明）。
"""

import datetime as _dt
import os as _os
import sys as _sys
import uuid as _uuid

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT, _os.path.join(_ROOT, "business_logic"), _os.path.join(_ROOT, "common")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

SAVE_PATH = "/sfapi/action?code=MRoutingData_Inter"

_REQUIRED = ("fMRCode", "fMRName")

# 允许上送的字符串字段（顺序 = 文档顺序，便于 payload 阅读）
_STR_FIELDS = (
    "fMRCode", "fMRName", "fQuickQuery", "fMRDesc", "fIfOutMR", "fIfUse",
    "fCFlag", "fCreatorID", "fCreator", "fSFMethod", "fMoveType", "fStkCode",
    "fCtlPrcFnSeq", "fMrOpenCond", "fCtlPrcWtSeq", "fMrWtCond", "fProcessSch",
    "fIfAssembleMR",
)

# 枚举取值（文档给的口径；不在表里的值直接拒绝，别让 ERP 收到半截配置）
_ENUMS = {
    "fIfOutMR": ("0", "1"),                      # 是否托外制程
    "fIfUse": ("0", "1"),                        # 是否启用
    "fCFlag": ("0", "1"),                        # 审核状态
    "fSFMethod": ("1", "2"),                     # 现场生产模式：派工单 / 流程卡
    "fMoveType": ("1", "2"),                     # 移转方式：流程移转 / 入库
    "fCtlPrcFnSeq": ("0", "1"),                  # 制程内工序完工条件
    "fMrOpenCond": ("0", "1", "2"),              # 制程间工序开工条件
    "fCtlPrcWtSeq": ("0", "1", "2", "3"),        # 制程内工序派工条件
    "fMrWtCond": ("0", "1", "2"),                # 制程间工序派工条件
    "fProcessSch": ("1", "2", "3"),              # 加工流程方案
    "fIfAssembleMR": ("1", "2", "3", "4"),       # 制程类型
}

_FIELD_LABELS = {
    "fMRCode": "制程代号", "fMRName": "制程名称", "fQuickQuery": "速查码",
    "fMRDesc": "备注", "fIfOutMR": "是否托外制程", "fSNo": "显示顺序号",
    "fIfUse": "是否启用", "fCFlag": "审核状态", "fCreatorID": "操作人代号",
    "fCreator": "操作人", "fCDate": "操作日期", "fSFMethod": "现场生产模式",
    "fMoveType": "移转方式", "fStkCode": "仓库代号",
    "fCtlPrcFnSeq": "制程内工序完工条件", "fMrOpenCond": "制程间工序开工条件",
    "fCtlPrcWtSeq": "制程内工序派工条件", "fMrWtCond": "制程间工序派工条件",
    "fProcessSch": "加工流程方案", "fIfAssembleMR": "制程类型",
}

_MAX_STR = 64


def _s(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    return str(v).strip()


def _api_cfg():
    from common import master_crud as _mc
    return _mc.api_cfg("routing")


# ---------------------------------------------------------------- Payload
def build_payload(item, defaults=None, now=None):
    """表单 dict → MRoutingData_Inter 请求体。纯函数，不碰网络/数据库。

    item: 用户填写的字段（键用文档里的英文名；也接受去掉 f 前缀的写法）
    defaults: {"creator_id":…, "creator":…} —— 表单没填操作人时兜底
    抛 ValueError 表示必填缺失/枚举非法（路由层翻成 400，界面直接显示原因）。
    """
    defaults = defaults or {}
    raw = {}
    for k, v in (item or {}).items():
        key = str(k or "").strip()
        if not key:
            continue
        if key not in _STR_FIELDS and key not in ("fSNo", "fCDate"):
            key = "f" + key
        raw[key] = v

    row = {}
    for col in _STR_FIELDS:
        val = _s(raw.get(col))[:_MAX_STR]
        if not val:
            continue
        allowed = _ENUMS.get(col)
        if allowed and val not in allowed:
            raise ValueError("%s（%s）取值「%s」不在允许范围 %s 内"
                             % (_FIELD_LABELS.get(col, col), col, val, "/".join(allowed)))
        row[col] = val

    missing = [c for c in _REQUIRED if not row.get(c)]
    if missing:
        raise ValueError("缺少必填：%s" % " / ".join(_FIELD_LABELS.get(c, c) for c in missing))

    sno = _s(raw.get("fSNo"))
    if sno:
        try:
            row["fSNo"] = int(float(sno))
        except (TypeError, ValueError):
            raise ValueError("显示顺序号（fSNo）必须是整数，收到「%s」" % sno)

    cdate = _s(raw.get("fCDate"))
    row["fCDate"] = cdate or (now or _dt.datetime.now()).strftime("%Y-%m-%d %H:%M:%S")

    if not row.get("fCreatorID") and _s(defaults.get("creator_id")):
        row["fCreatorID"] = _s(defaults.get("creator_id"))[:_MAX_STR]
    if not row.get("fCreator") and _s(defaults.get("creator")):
        row["fCreator"] = _s(defaults.get("creator"))[:_MAX_STR]

    payload = {
        "DataId": str(_uuid.uuid4()),
        "Datas": {"TbMst": [row]},
        "SyncDate": (now or _dt.datetime.now()).strftime("%Y-%m-%d %H:%M:%S"),
    }
    return payload


def save_routing(item, dry_run=False):
    """新增一条制程到 ERP。返回 {ok, message, dry_run, payload, erp_response}。

    必填/枚举错误抛 ValueError（界面直接看到原因）；网络/ERP 失败返回 ok=False。
    """
    cfg = _api_cfg()
    if not _s(cfg.get("base_url")):
        return {"ok": False, "dry_run": bool(dry_run), "mode": "none",
                "message": "没有可用的 ERP 地址（未配置 erp_api.base_url）",
                "hint": "请检查 config_app.json 的 erp_api（base_url / username / password）",
                "payload": None, "erp_response": None}

    payload = build_payload(item, defaults={
        "creator_id": cfg.get("f_user_code") or "",
        "creator": cfg.get("f_user_name") or "",
    })
    row = payload["Datas"]["TbMst"][0]
    path = _s(cfg.get("save_path")) or SAVE_PATH

    base = {"dry_run": bool(dry_run), "mode": "erp_api",
            "source": "ERP 接口 %s（MRoutingData_Inter）" % _s(cfg.get("base_url")),
            "api": {"base_url": _s(cfg.get("base_url")), "path": path},
            "payload": payload, "erp_response": None}

    if dry_run:
        return {**base, "ok": True,
                "message": "预览：将向 MRoutingData_Inter 新增制程 %s（%s），共 1 条"
                           % (row["fMRCode"], row.get("fMRName") or "")}

    try:
        from common import sfapi_client as sf
        resp = sf.post_json(payload, path=path, cfg=cfg)
    except Exception as e:                                       # noqa: BLE001
        msg = "调用 ERP MRoutingData_Inter 失败：%s: %s" % (type(e).__name__, str(e)[:300])
        return {**base, "ok": False, "message": msg,
                "hint": "请检查 config_app.json 的 erp_api（base_url / 账号密码）"
                        "以及本机能否访问 %s" % _s(cfg.get("base_url"))}

    succeed = resp.get("Succeed") if isinstance(resp, dict) else None
    status = resp.get("Status") if isinstance(resp, dict) else None
    err = _s(resp.get("ErrorMessage") if isinstance(resp, dict) else "")
    ok = _s(succeed).lower() in ("1", "true", "ok", "success")
    if ok:
        msg = "✅ ERP 已新增制程 %s（%s）｜Succeed=%s, Status=%s" % (
            row["fMRCode"], row.get("fMRName") or "", succeed, status)
    else:
        msg = "❌ ERP 未接受：%s｜Succeed=%s, Status=%s" % (
            err or "(无错误信息)", succeed, status)
    return {**base, "ok": ok, "message": msg, "erp_response": resp,
            "error": "" if ok else (err or "ERP 返回失败")}
