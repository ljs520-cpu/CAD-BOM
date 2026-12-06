# -*- coding: utf-8 -*-
"""biz_erp_push —— 向数夫 ERP 推送「标准 BOM」与「标准 BOR」（反向）。

与 biz_erp_fill / biz_erp_autocode 的方向相反：
  · fill / autocode 是 **只读 ERP**（取编号 / 取主数据 / 复核）；
  · 本模块是 **回写 ERP**（把本地 BOM / BOR 推到数夫建档）。

两条接口（用户 2026-11-04 给）
------------------------------
  POST http://<ERP_SERVER>:1203/sfapi/action?code=SFStdBOM   （标准 BOM）
  POST http://<ERP_SERVER>:1203/sfapi/action?code=SFStdBOR   （标准 BOR）

Basic Auth（与所有 sfapi 接口共用 erp_api.username/password 配置）。

BOM payload 契约（实测）
-------------------------
  {
    "DataId": "uuid",
    "SyncData": "2026-11-04 15:30:00",
    "Datas": {
      "BomMst":  [{"fGoodsCode":"主物料ERP编码","fMkDesc":"备注"}],
      "SubItem": [{"fGoodsCode":"父阶ERP编码","fSubGoodsCode":"子阶ERP编码",
                   "fMrCode":"制程代号","fNetQty":1.0,"fUseRate":0.0,
                   "fPrcCode":"工序代号","fRemark":""}],
      "MrItem":  [{"fGoodsCode":"主物料","fSeqSNo":1,"fMRCode":"工序编码",
                   "fMoveType":"1","fStkCode":""}]
    }
  }
  ① BomMst / SubItem 必填；MrItem 暂未实现（BOR 才需要，走 SFStdBOR）。
  ② fMoveType 枚举接口文档写 "1"/"2"，JSON 示例出现 "b" —— 待 ERP 方确认后再补。
  ③ ★ 成败判定：ERP **没有** BOM 读接口（实测 BOM001/002/003 全 404），
     且失败时也可能回 Succeed=1 + Status=404 + ErrorMessage 有值 —— 
     所以判成败必须看 ErrorMessage 是否为空 + Status，不能只看 Succeed。

BOR payload 契约
----------------
  {
    "DataId": "uuid",
    "SyncData": "2026-11-04 15:30:00",
    "Datas": [
      {"fGoodsCode":"主物料ERP编码","fMrCode":"工序编码",
       "fWorkSNo":1,"fPrcCode":"工艺路径",
       "fMachiningTime":0.0,"fMachiningUP":0.0}
    ]
  }

字段映射（2026-11-06 用户口径校正）
----------------------------------
  BomMst.fGoodsCode      ← 被建 BOM 的**主物料**（上级）。★ 必须覆盖 SubItem 里
                           出现的每一个父阶，否则 ERP 找不到 BOM 头 → 整单报错。
  SubItem.fGoodsCode     ← **父阶** ERP 编号
  SubItem.fSubGoodsCode  ← **子阶** ERP 编号
  SubItem.fNetQty        ← 子件装配**件数**（node.qty；别用 usage，那是材料消耗量）
  SubItem.fUseRate       ← 0.0（设计里没标损耗率）
  SubItem.fMrCode        ← 该子件对应**制程代号**基础资料（routing_detail.mr_code，
                            如 BLN41=开料、BLN49=组装）。取不到就留空，绝不猜。
  SubItem.fPrcCode       ← 工序代号（routing_detail.proc_code，如 BLN1148）。
                            ★ fMrCode 是制程、fPrcCode 是工序，两者一对多，别填反。

设计原则
--------
  · 先 dry_run=True 预览 payload（前端展示将发送什么、缺多少字段）；
  · 用户确认后 dry_run=False 真正推送；
  · 推送结果逐行返回：成功/失败/错误原因，不允许静默；
  · 配置全部从 config_app.json 的 erp_api 段 + 环境变量读，代码不硬编码地址。
"""

import datetime as _dt
import hashlib as _hashlib
import json as _json
import os as _os
import re
import sys as _sys
import threading as _threading
import time as _time
import uuid as _uuid

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT, _os.path.join(_ROOT, "business_logic"), _os.path.join(_ROOT, "common"),
           _os.path.join(_ROOT, "backend")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)


# ---------------------------------------------------------------- 路径常量
_BOM_PATH = "/sfapi/action?code=SFStdBOM"
_BOR_PATH = "/sfapi/action?code=SFStdBOR"

# BOM 树产品节点缓存（BOR 页产品行要和 BOM 页同源，见 _load_tree_product）
_PROD_CACHE = {}

# BOR 整份结构缓存：图纸 → (输入指纹, 结构)，指纹见 _bor_input_fp
_BOR_CACHE = {}
# ★ 2026-12-05（「BOR 加载很慢」）：进程重启后第一屏仍要重算整棵 BOM 树（冷态 5.5s，
#   其中 530 次 pyodbc execute 占 3.3s）。结构只由 `_bor_input_fp` 决定，指纹没变就没必要
#   重算 —— 落一份磁盘快照，重启后命中即回（约 0.05s），输入一变自动失效。
_BOR_DISK_DIR = _os.path.join(
    _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), ".cache", "bor_view")

# fUseRate 缓存（综合利用率，全库统一一个值）
_USE_RATE_CACHE = None

# ERP 主数据后台预热去重（同一 slot 同时只拉一次）
_PREFETCHING = set()
_PREFETCH_LOCK = _threading.Lock()
# ERP 制程基础资料缓存（制程名 → fMRCode），避免每次推送都查 ERP
_MR_MASTER_CACHE = None
_MR_MASTER_CACHE_AT = 0.0
# ERP 工序基础资料缓存（工序名 → fPrcCode），来源 PRCMST
_PRC_MASTER_CACHE = None
_PRC_MASTER_CACHE_AT = 0.0
# 取失败（含 ERP 不可达）时只做 60 秒负缓存：同一轮推送不重复打 ERP，
# ERP 恢复后下一次推送又能重新取，不必重启服务。
_MASTER_CACHE_TTL = 60.0
# ★ 2026-12-05（用户实报「BOR 加载很慢」）：ERP 两个主数据接口单次 21 秒，
#   旧实现只有进程内缓存 —— 服务一重启，第一张图打开 BOR 就要白等 2×21 秒
#   （cProfile：_erp_codes_for_proc → _erp_mr_master / _erp_prc_master 各一次 HTTP 占 42s）。
#   现在成功结果落盘到 `.cache/erp_master.json`，重启后直接读盘；TTL 内不再打 ERP。
_MASTER_DISK_TTL = 1800.0
_MASTER_DISK_PATH = _os.path.join(
    _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), ".cache", "erp_master.json")
# ERP 主数据请求超时：页面不能为它等 21 秒，8 秒拿不到就按空表降级（下次再取）
_MASTER_HTTP_TIMEOUT = 8
# 本地工序名 → routing_detail.process_category（用于按制程名映射）
_PROC_CAT_CACHE = {}

# 本地工序名 → ERP 制程名（BOM009_FrmMRouting 的 fMRName）。
# 这些是家具板式/板木的常用工艺，按「工段」粒度落到 ERP 的 13 个制程；
# 人工配置 config/erp_process_map.json 仍优先覆盖。
_PROC_NAME_TO_ERP_MR = {
    "开料": "开料工段",
    "封边": "封边工段",
    "排钻": "钻孔工段",
    "钻孔": "钻孔工段",
    "孔位": "钻孔工段",
    "组装": "试装工段",
    "试装": "试装工段",
    "总装": "试装工段",
    "包装": "包装工段",
    "包装制程": "包装工段",
    "入库": "包装工段",
    "成型": "木工工段",
    "木工": "木工工段",
    "吸塑": "吸塑工段",
    "表面": "深加工工段",
    "机加工制程": "深加工工段",
    "软包": "木工工段",
    "外协": "外协加工",
}
# 本地工序名 → ERP 工序名 的同义词表已并入
# `config/erp_process_map.json` 的 `proc_map` 段（唯一真值，改配置即生效）；
# 代码里不再留第二份，避免两处映射打架。

# BOR 状态列文案（`_push_state` 的原因码 → 中文）。全部行都进 BOR，
# 这里的差异只是「进 ERP 时码齐不齐」，不是「推不推」。
_PUSH_TEXT = {
    "ok": "可推ERP",
    "nocode": "ERP无码",
    "disabled": "已停用",
    "stale": "已失效",
}

# 物料编码 → ERP 真实品号 的解析缓存（本地号码 → M-xxx / 原样）
_CODE_FIX_CACHE = {}


# ---------------------------------------------------------------- 配置
def _erp_cfg():
    """SFAPI 共用配置（地址/账号/超时）。

    ★ 2026-11-04（用户口径「ERP 配置要能维护对应按钮的 ip 和请求」）：
      在 erp_api 段之上叠加 `erp_api_bom` 段（同机，只覆盖要回写的两个路径），
      没配就仍用本模块的 _BOM_PATH / _BOR_PATH 常量 —— 旧行为不变。
    """
    try:
        from common.app_config import (erp_api_settings_dict,
                                       erp_api_bom_settings_dict)
        cfg = dict(erp_api_settings_dict() or {})
    except Exception:                                                # noqa: BLE001
        return {}
    try:
        own = dict(erp_api_bom_settings_dict() or {})
    except Exception:                                                # noqa: BLE001
        own = {}
    for k in ("base_url", "username", "password", "timeout"):
        if not own.get(k):
            own[k] = cfg.get(k)
    cfg.update({k: v for k, v in own.items() if v not in ("", None)})
    cfg["path"] = str(own.get("path") or _BOM_PATH)
    cfg["bor_path"] = str(own.get("bor_path") or _BOR_PATH)
    try:
        from common import app_config as _ac2
        if not _ac2.api_section_enabled("erp_api_bom"):
            cfg["base_url"] = ""
            cfg["__api_disabled__"] = "接口已禁用：erp_api_bom"
    except Exception:                                                # noqa: BLE001
        pass
    return cfg


def _cfg_check(cfg):
    """必填项检查：缺 base_url 就拒绝 —— 别 silent-fail 到 SFAPI 客户端。"""
    if isinstance(cfg, dict) and cfg.get("__api_disabled__"):
        return str(cfg.get("__api_disabled__"))
    url = str(cfg.get("base_url") or "").strip().rstrip("/")
    if not url:
        return "未配置 ERP 地址：config_app.json 的 erp_api.base_url（或环境变量 CAD_BOM_ERP_API_URL）为空"
    return ""


# ---------------------------------------------------------------- 制程代号字典
_MR_DICT_CACHE = None


def _master_disk_load(slot):
    """读落盘的 ERP 主数据（slot='mr' / 'prc'）：返回 dict 或 None。"""
    try:
        with open(_MASTER_DISK_PATH, "r", encoding="utf-8") as f:
            blob = _json.load(f) or {}
        item = blob.get(slot) or {}
        at = float(item.get("at") or 0)
        data = item.get("data") or {}
        if not data or _time.time() - at > _MASTER_DISK_TTL:
            return None
        return {str(k): str(v) for k, v in data.items() if str(k).strip()}
    except Exception:                                                # noqa: BLE001
        return None


def _master_disk_save(slot, data):
    """把 ERP 主数据落盘（两个 slot 同文件，读改写，失败不影响主流程）。"""
    if not data:
        return
    try:
        _os.makedirs(_os.path.dirname(_MASTER_DISK_PATH), exist_ok=True)
        blob = {}
        if _os.path.exists(_MASTER_DISK_PATH):
            try:
                with open(_MASTER_DISK_PATH, "r", encoding="utf-8") as f:
                    blob = _json.load(f) or {}
            except Exception:                                        # noqa: BLE001
                blob = {}
        blob[slot] = {"at": _time.time(), "data": data}
        tmp = _MASTER_DISK_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            _json.dump(blob, f, ensure_ascii=False)
        _os.replace(tmp, _MASTER_DISK_PATH)
    except Exception as e:                                           # noqa: BLE001
        print("[bor] ERP 主数据落盘失败（不影响本次）：%r" % (e,))


def invalidate_master_cache(disk=True):
    """丢掉 ERP 制程/工序主数据缓存（推送前、ERP 里刚建完码时用）。

    进程内缓存清空；disk=True 时连落盘一起删，下一次会重新打 ERP。
    """
    global _MR_MASTER_CACHE, _PRC_MASTER_CACHE, _MR_MASTER_CACHE_AT, _PRC_MASTER_CACHE_AT
    _MR_MASTER_CACHE = None
    _PRC_MASTER_CACHE = None
    _MR_MASTER_CACHE_AT = 0.0
    _PRC_MASTER_CACHE_AT = 0.0
    if disk:
        try:
            _os.remove(_MASTER_DISK_PATH)
        except Exception:                                            # noqa: BLE001
            pass


def _prefetch_master(slot):
    """后台预热 ERP 主数据：页面渲染不等它，拉完落盘，下次打开就有码表。"""
    with _PREFETCH_LOCK:
        if slot in _PREFETCHING:
            return
        _PREFETCHING.add(slot)

    def _run():
        try:
            if slot == "mr":
                _erp_mr_master(nonblock=False)
            else:
                _erp_prc_master(nonblock=False)
        except Exception:                                            # noqa: BLE001
            pass
        finally:
            with _PREFETCH_LOCK:
                _PREFETCHING.discard(slot)

    try:
        _threading.Thread(target=_run, daemon=True).start()
    except Exception:                                                # noqa: BLE001
        with _PREFETCH_LOCK:
            _PREFETCHING.discard(slot)


def _erp_mr_master(nonblock=False):
    """ERP 制程基础资料：**制程名 → fMRCode**（BOM009_FrmMRouting）。

    ★ 这是 fMRCode 的唯一权威来源。本地 routing_detail.mr_code 曾是一套
      错位编号（BLN41「开料」，ERP 里没有 BLN41；BLN20 才是开料），
      导致推送报「投料制程[BLN41]无效」。判定制程码对不对，只认这张表。

    ★ ERP 里工序名同名多义（「开料」在 BLN15/BLN19/BLN20 都有），
      所以**不能按工序名全局反查制程**；必须先用 process_category
      匹配制程名，再在该制程内找工序码。

    返回 {制程名: fMRCode}；ERP 不可达时返回 {}（调用方自行降级）。
    """
    global _MR_MASTER_CACHE, _MR_MASTER_CACHE_AT
    # ★ 2026-11-30 用户实报「一键推送 test002 只报 trace」：ERP 短暂不可达时
    #   旧代码会把空 {} 永久缓存住，ERP 恢复后整个进程仍按空表判「无制程」，
    #   只能重启服务才恢复。现在空结果只缓存 60 秒，恢复后自动重取。
    if _MR_MASTER_CACHE:
        return _MR_MASTER_CACHE
    if (_MR_MASTER_CACHE is not None
            and _time.time() - _MR_MASTER_CACHE_AT < _MASTER_CACHE_TTL):
        return {}
    _disk = _master_disk_load("mr")
    if _disk:
        # ★ 2026-12-05：重启后先吃落盘结果 —— 页面不再为 21 秒的 ERP 请求白等。
        _MR_MASTER_CACHE = _disk
        _MR_MASTER_CACHE_AT = _time.time()
        return _disk
    if nonblock:
        # 页面渲染路径：不等人，后台拉一次；这一屏按「没有码表」渲染（状态列会标缺码）。
        _prefetch_master("mr")
        return {}
    out = {}
    try:
        from common import sfapi_client as sf
        cfg = _erp_cfg()
        payload = {
            "fFormCode": "BOM009_FrmMRouting",
            "InterInfoList": [{"fInterCode": "Query",
                               "fReturnFields": "fPrcName,fPrcCode,fMRName,fMRCode",
                               "fOthWhere": "1=1", "fOrderBy": ""}],
            "fUserCode": "Administrator", "fUserName": "System Manager",
        }
        r = sf.post_json(payload, path="/sfapi/BaseFormInter/GetData",
                         cfg=cfg, timeout=_MASTER_HTTP_TIMEOUT)
        rows = []
        for it in (r.get("Data") or {}).get("InterDataList") or []:
            rows.extend(it.get("Data") or [])
        for x in rows:
            mr = str(x.get("fmrcode") or "").strip()
            mrn = str(x.get("fmrname") or "").strip()
            if mr and mrn:
                out.setdefault(mrn, mr)
    except Exception:                                                # noqa: BLE001
        out = {}
    _MR_MASTER_CACHE = out
    _MR_MASTER_CACHE_AT = _time.time()
    if out:                       # 空表别落盘：ERP 抽风时不要把「没码」当结论固化 30 分钟
        _master_disk_save("mr", out)
    return out


def _erp_prc_master(nonblock=False):
    """ERP 工序基础资料：**工序名 → fPrcCode**（PRCMST）。

    ★ 2026-11-26 实测定案：BOM009_FrmMRouting 只返回 13 条工段级制程，
      不返回工序行；工序代号必须从 PRCMST 取。旧实现拿本地
      routing_detail.proc_code（BLN1159 等）去填 fPrcCode，ERP 里没有这些号，
      导致推送失败 / 制程码对不上。
    返回 {工序名: fPrcCode}；ERP 不可达时返回 {}。
    """
    global _PRC_MASTER_CACHE, _PRC_MASTER_CACHE_AT
    # ★ 同上：ERP 不可达时不能把空 {} 永久锁死在进程里；
    #   空结果做 60 秒负缓存，ERP 恢复后下一次推送自动重取。
    if _PRC_MASTER_CACHE:
        return _PRC_MASTER_CACHE
    if (_PRC_MASTER_CACHE is not None
            and _time.time() - _PRC_MASTER_CACHE_AT < _MASTER_CACHE_TTL):
        return {}
    _disk = _master_disk_load("prc")
    if _disk:
        _PRC_MASTER_CACHE = _disk
        _PRC_MASTER_CACHE_AT = _time.time()
        return _disk
    if nonblock:
        _prefetch_master("prc")
        return {}
    out = {}
    try:
        from common import sfapi_client as sf
        cfg = _erp_cfg()
        payload = {
            "fFormCode": "Formcommon",
            "InterInfoList": [{"fInterCode": "PRCMST",
                               "fReturnFields": "fPrcCode,fPrcName,fStdHUp",
                               "fOthWhere": "1=1", "fOrderBy": ""}],
            "fUserCode": "Administrator", "fUserName": "System Manager",
        }
        r = sf.post_json(payload, path="/sfapi/BaseFormInter/GetData",
                         cfg=cfg, timeout=_MASTER_HTTP_TIMEOUT)
        rows = []
        for it in (r.get("Data") or {}).get("InterDataList") or []:
            rows.extend(it.get("Data") or [])
        for x in rows:
            prc = str(x.get("fprccode") or "").strip()
            prn = str(x.get("fprcname") or "").strip()
            if prc and prn:
                out.setdefault(prn, prc)
    except Exception:                                                # noqa: BLE001
        out = {}
    _PRC_MASTER_CACHE = out
    _PRC_MASTER_CACHE_AT = _time.time()
    if out:
        _master_disk_save("prc", out)
    return out


def _proc_category(name):
    """本地工序名 → routing_detail.process_category（只读缓存）。"""
    key = str(name or "").strip()
    if not key:
        return ""
    if key in _PROC_CAT_CACHE:
        return _PROC_CAT_CACHE[key]
    try:
        from sqlalchemy import text as _t
        from common.db_common import engine
        with engine().connect() as c:
            row = c.execute(_t(
                "SELECT TOP 1 process_category FROM routing_detail "
                "WHERE proc_name = :n AND ISNULL(process_category,'') <> ''"
            ), {"n": key}).first()
        cat = str(row[0] or "").strip() if row else ""
    except Exception:                                                # noqa: BLE001
        cat = ""
    _PROC_CAT_CACHE[key] = cat
    return cat


def _rules_fp():
    """规则/映射文件指纹：bom_rules.json、erp_process_map.json 任一改动 → 指纹变。

    树缓存、BOR 缓存都以它作失效条件，避免"改了规则还看老工序"。
    """
    out = []
    for rel in ("config/bom_rules.json", "config/erp_process_map.json"):
        try:
            out.append("%.3f" % _os.path.getmtime(_os.path.join(_ROOT, rel)))
        except Exception:                                          # noqa: BLE001
            out.append("-")
    return "|".join(out)


def _bor_input_fp(key):
    """BOR 结构的输入指纹：解析行 + 台账人工行 + 规则文件。

    ★ 2026-12-04（用户实报「BOR 加载太慢」）：`bor_structure` 每次打开都要重算
      候选（SAP 规则引擎 + 材料派生 + 约 190 次 SQL）并整表 sync 一遍，热态也要 3-5 秒。
      这里只取 sync 自己不会改的东西作指纹 —— 自动行的 updated_at 每次 sync 都会变，
      拿它当指纹等于永远不命中。
        · 解析行：COUNT + MAX(updated_at)（重解析才变）
        · 台账人工行：COUNT + 人工行 MAX(updated_at)（BOR 保存/删除/加制程才变）
        · 规则文件 mtime
    """
    from common.db_common import engine as _db_engine
    from sqlalchemy import text as _sql
    try:
        with _db_engine().connect() as c:
            p = c.execute(_sql(
                "SELECT COUNT(*) AS n, CONVERT(varchar(23), MAX(updated_at), 121) AS mt"
                " FROM cad_parse_parts WHERE pdf_name=:k"), {"k": key}).mappings().first()
            b = c.execute(_sql(
                "SELECT COUNT(*) AS n,"
                " CONVERT(varchar(23), MAX(CASE WHEN ISNULL(source,'sync')='manual'"
                " THEN updated_at END), 121) AS mt"
                " FROM bor_structure WHERE pdf_name=:k"), {"k": key}).mappings().first()
    except Exception:                                              # noqa: BLE001
        return ""
    # ★ 2026-12-06：加工制程的**维度与名字**都回到本地规则口径（mr_name = 包装/焊接/
    #   五金落料+加工/管材落料/管材加工），不再按 ERP 制程码合并、也不再翻成工段名。
    #   视图输出变了而输入（解析行/台账/规则 mtime）没变 → 旧磁盘快照会把
    #   「深加工工段」端回来，版本号强制整批失效一次。
    return "v4|%s|%s|%s|%s|%s" % (p["n"], p["mt"], b["n"], b["mt"], _rules_fp())


def _bor_disk_path(key):
    _h = _hashlib.md5(str(key or "").encode("utf-8")).hexdigest()
    return _os.path.join(_BOR_DISK_DIR, _h + ".json")


def _bor_disk_get(key, fp):
    """指纹一致才认；任何异常一律当未命中（BOR 不能因为缓存坏了打不开）。"""
    if not key or not fp:
        return None
    try:
        with open(_bor_disk_path(key), "r", encoding="utf-8") as f:
            d = _json.load(f)
        if isinstance(d, dict) and d.get("fp") == fp and isinstance(d.get("payload"), dict):
            return d["payload"]
    except Exception:                                              # noqa: BLE001
        return None
    return None


def _bor_disk_put(key, fp, payload):
    if not key or not fp or not isinstance(payload, dict):
        return
    try:
        _os.makedirs(_BOR_DISK_DIR, exist_ok=True)
        p = _bor_disk_path(key)
        tmp = p + "." + _uuid.uuid4().hex[:8] + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            _json.dump({"fp": fp, "payload": payload}, f, ensure_ascii=False)
        _os.replace(tmp, p)
    except Exception:                                              # noqa: BLE001
        pass


def _master_ready():
    """两张 ERP 码表是否可用（进程里或磁盘上有）。

    ★ 决定「能不能拿本轮候选去改写台账」：码表缺一张，候选里的 code 就会退成
      `M:/L:` 本地占位，这时 sync 会把台账里已有的真码擦掉。
    """
    global _MR_MASTER_CACHE, _PRC_MASTER_CACHE
    if not _MR_MASTER_CACHE:
        _MR_MASTER_CACHE = _master_disk_load("mr") or None
    if not _PRC_MASTER_CACHE:
        _PRC_MASTER_CACHE = _master_disk_load("prc") or None
    return bool(_MR_MASTER_CACHE and _PRC_MASTER_CACHE)


def _erp_codes_for_proc(name, nonblock=False):
    """本地工序名 → (ERP fMRCode, ERP fPrcCode)。

    只返回 ERP 主数据里真实存在的代号；任一段查不到就留空，绝不拿本地
    routing_detail 的旧编号硬填。这是 BOM/BOR 推送前唯一允许的代号来源。

    nonblock=True（页面渲染）：不为了一个状态列去等 ERP，缺码表时先按空渲染，
    后台预热，下一屏就准。
    """
    pn = str(name or "").strip()
    if not pn:
        return "", ""
    mr_names = _erp_mr_master(nonblock=nonblock)
    prc_names = _erp_prc_master(nonblock=nonblock)
    if not mr_names and not prc_names:
        return "", ""

    mr_name = _PROC_NAME_TO_ERP_MR.get(pn) or ""
    if not mr_name:
        # ★ 2026-12-04：配置按**人能看懂的名字**写（制程名/工序名），别逼人先知道
        #   它在 routing_detail 里被归成哪个 process_category（「焊接」的 category
        #   叫「焊接數控」，按 category 查会漏）。原名优先，category 仍兜底。
        _map = local_erp_process_map()
        mr_name = _map.get(pn) or _map.get(_proc_category(pn)) or ""
    mr = str(mr_names.get(mr_name) or "").strip()

    prc_name = local_erp_proc_map().get(pn) or pn
    prc = _prc_code_of(prc_names, prc_name)
    if not prc:
        prc = _prc_code_of(prc_names, pn)
    return mr, prc


def _prc_code_of(prc_names, name):
    """工序名 → ERP fPrcCode：先精确匹配，再忽略空格匹配。

    ★ 2026-12-04（用户实报「工序我已经在 ERP 加了」）：
      ERP 里新加的这批工序名带空格（`沖單邊孔 (第二次)`、`攻牙 1/4''`、`CO2 點焊`），
      本地是紧凑写法，精确查会落空 → 明明建了码还是「ERP无码」。
      这里只做空格归一，不做别的猜测（繁简仍走 `proc_map`）。
    """
    nm = str(name or "").strip()
    if not nm:
        return ""
    v = str(prc_names.get(nm) or "").strip()
    if v:
        return v
    key = "".join(nm.split())
    if not key:
        return ""
    for k, code in (prc_names or {}).items():
        if "".join(str(k or "").split()) == key:
            return str(code or "").strip()
    return ""


_MAP_DATA_CACHE = {}


def _process_map_data():
    """`config/erp_process_map.json` 的解析结果（按 mtime 缓存，改配置不用重启）。

    制程映射、工序映射、unmapped_policy 三个消费者共用这一次读盘 —— 同一个文件
    只有一个入口，别各读各的。
    """
    path = _os.path.join(_ROOT, "config", "erp_process_map.json")
    try:
        mt = "%.3f" % _os.path.getmtime(path)
    except Exception:                                        # noqa: BLE001
        return {}
    hit = _MAP_DATA_CACHE.get("d")
    if hit and hit[0] == mt:
        return hit[1]
    try:
        import json as _json
        with open(path, "r", encoding="utf-8") as f:
            data = _json.load(f)
    except Exception:                                        # noqa: BLE001
        data = {}
    if not isinstance(data, dict):
        data = {}
    _MAP_DATA_CACHE["d"] = (mt, data)
    return data


def _map_section(name):
    """取映射文件的一个段落：`_` 开头的注释键、空值一律跳过。"""
    raw = _process_map_data().get(name)
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k, v in raw.items():
        key = str(k or "").strip()
        val = str(v or "").strip()
        if not key or key.startswith("_") or not val or val.startswith("_"):
            continue
        out[key] = val
    return out


def local_erp_process_map():
    """本地制程名 → ERP 制程名 的人工映射（`config/erp_process_map.json` 的 `map`）。

    返回 {本地 process_category: ERP fMRName}。
    文件缺失或损坏 → 返回 {}（调用方按「未映射」处理，绝不猜）。
    """
    return _map_section("map")


def local_erp_proc_map():
    """本地工序名 → ERP 工序名 的人工映射（同一文件的 `proc_map` 段）。

    ★ 2026-12-04（用户口径「BOR 的产品、部件的加工制程和工序都得推」）：
      五金/管材类工序（激光切割、沖單邊孔、攻牙、入拉帽、切管…）在 ERP 的 PRCMST
      里没有主数据，本地只能落 `L:工序名` 占位码，推送必被 ERP 的 fPrcCode 校验拒单。
      实施在 `proc_map` 里补一行「本地工序名 → ERP 工序名」，`_erp_codes_for_proc`
      随即给出真码，状态列自动从「ERP无码」变「可推ERP」。不猜、不硬编码进代码。
    """
    return _map_section("proc_map")


def unmapped_policy():
    """未映射时的处置口径：block（默认，拦下）/ warn（照推并告警）。"""
    p = str(_process_map_data().get("unmapped_policy") or "block").strip()
    return p if p in ("block", "warn") else "block"


def mr_master_gap():
    """对账：本地 routing_detail 的制程名 → ERP 制程名/代号 的映射缺口。

    返回:
      {"ok": ERP 是否可达,
       "erp_names": [ERP 制程名...],
       "policy": "block|warn",
       "map": {本地制程名: ERP制程名},
       "unmapped": [{"local","mr_code","rows","expect","hint"}],   # 未映射（要人确认）
       "mismatch": [{"local","mr_code","expect"}],                  # 已映射但本地码与 ERP 不符
       "mapped_ok": [{"local","mr_code","expect"}]}

    为什么要它：本地 mr_code 是 BLN15…/xz001，ERP fMRCode 是 Z01…Z24，两套零交集；
    按本地码硬推必报「投料制程[BLNxx]无效」。这里只做**对账与判定**，不猜映射。
    """
    erp = _erp_mr_master()
    out = {"ok": bool(erp), "erp_names": sorted(erp), "policy": unmapped_policy(),
           "map": local_erp_process_map(), "unmapped": [], "mismatch": [], "mapped_ok": []}
    if not erp:
        return out
    try:
        from sqlalchemy import text as _text

        from common.db_common import engine as _engine
        with _engine().connect() as c:
            rows = c.execute(_text(
                "SELECT process_category, mr_code, COUNT(*) AS n FROM routing_detail "
                "GROUP BY process_category, mr_code")).all()
    except Exception:                                        # noqa: BLE001
        return out
    for cat, mr, n in rows:
        name = str(cat or "").strip()
        code = str(mr or "").strip()
        if not name:
            continue
        erp_name = out["map"].get(name)
        if not erp_name:
            # 未映射：给出 ERP 里名字带共性的候选，只作提示
            hint = [x for x in out["erp_names"] if any(
                x[i:i + 2] in name for i in range(max(0, len(x) - 1)))] if name else []
            out["unmapped"].append({"local": name, "mr_code": code, "rows": n,
                                    "expect": None, "hint": hint[:4]})
            continue
        expect = erp.get(erp_name)
        row = {"local": name, "mr_code": code, "expect": expect}
        if expect and code and code == expect:
            out["mapped_ok"].append(row)
        else:
            out["mismatch"].append(row)
    return out


# ---------------------------------------------------------------- 树里抽数据
def _load_tree(key):
    """读取指定图纸的层级树 (product, parts)。失败返回带 ok=False 的 dict。"""
    try:
        from backend import web_api as _wa
        # 订单BOM 加载/体检只读已落库的解析记录与材料主档，不在请求链路重复 upsert 7 万行。
        product, parts = _wa._build_tree_for(key, persist_materials=False)
        return {"ok": True, "product": product or {}, "parts": parts or []}
    except Exception as e:                                            # noqa: BLE001
        return {"ok": False, "msg": "读取层级树失败：%s: %s" % (type(e).__name__, e)}


def _load_bor_rows(key):
    """BOR 的产品节点 + 部件行：与页面同一套工序规则（人工优先）。

    ★ 2026-12-03（用户实报「BOR 数据有问题，65 个父阶全是包装工段」）：
      BOR 原来走 `_load_tree`（build_tree 现场派生材料），节点上没有工序 →
      `_route_groups` 全空 → 每行都回退到全图投料制程「包装工段」。
      页面读的是 cad_parse_parts + 规则补显，这里复用同一份行与同一个规则函数
      （`_apply_proc_rules_rows`），工序必然与 BOM 树一致，也不用再建一次树。
      解析结果行缺失（刚解析/半落库）时直查 cad_parse_parts，和页面同一条 SQL。
    """
    from backend import web_api as _wa
    from common.db_common import engine as _db_engine
    rec = _wa.m.db_load_parse(key) or {}
    # ★ 2026-12-04（用户口径「BOR 得入到数据库，解析的时候所有字段」）：
    #   **库是唯一真源**。JSON 录制里的 parts 没有 node_key / erp_match_status，
    #   走它 `_parent_key` 只能退回 ERP 货品码 —— 同名零件跨父件又并成一行，
    #   层级当场塌掉（实报：46 个根、65 行被判失效）。这里先查库，录制只补装配体。
    parts, asms = [], []
    try:
        from sqlalchemy import text as _sql_text
        with _db_engine().connect() as c:
            rows = c.execute(_sql_text(
                "SELECT " + ", ".join(_wa._CPP_COLS_READ) +
                " FROM cad_parse_parts WHERE pdf_name=:k"
                " ORDER BY ISNULL(level,9999), level, parent, seq"), {"k": key}).mappings().all()
        parts = [dict(r) for r in rows]
        # ★ 2026-12-04（用户实报「材料被当成了部件」）：直查只拿到 extra_json 字符串，
        #   category / _selfmat 没摊到行上，`_is_material_row` 于是全判 False ——
        #   图纸里外购的管塞/拉帽/立管（node_type='P' 但 category=材料）在 BOM 页是
        #   「材料」，到 BOR 就变成 0 道制程的「部件」。与 BOM 树同一真源：平铺。
        for _p in parts:
            _ex = _p.get("extra_json")
            if isinstance(_ex, str) and _ex.strip():
                try:
                    import json as _json_ex
                    _ex = _json_ex.loads(_ex)
                except (ValueError, TypeError):
                    _ex = {}
            if isinstance(_ex, dict):
                for _k in ("category", "_selfmat", "_mat_of", "bom_level"):
                    if _p.get(_k) in (None, "") and _ex.get(_k) not in (None, ""):
                        _p[_k] = _ex[_k]
    except Exception as e:                                        # noqa: BLE001
        print("[bor_candidates] 直查 cad_parse_parts 失败：%r" % (e,))
    if rec.get("parts"):
        _p_rec, asms, _ = _wa._normalize_record(key, rec)
        if not parts:
            parts = _p_rec
        else:
            # ★ 2026-12-04：库里有的是解析行（含 node_key/编码/匹配状态），
            #   录制里额外有现场派生的材料行（`-M1`）与装配体 —— 按节点键并一份，
            #   库行优先，缺的结构节点从录制补回来。只取一边都会丢：走库丢材料，
            #   走录制丢 node_key。
            _have = {str(x.get("node_key") or x.get("part_no") or x.get("name") or "").strip()
                     for x in parts if isinstance(x, dict)}
            parts += [x for x in (_p_rec or []) if isinstance(x, dict)
                      and str(x.get("node_key") or x.get("part_no") or x.get("name") or "").strip()
                      not in _have]
    if not parts:
        raise ValueError("「%s」还没有解析结果，先去首页解析" % key)
    _wa._apply_proc_rules_rows(parts, asms, tag="bor_candidates")
    # 装配体（页面树的「柜体」这类分组节点）也要进 BOR：它有 组装/总装 工序。
    # 保存链路传进来的树天然含装配节点，这里补齐，两条入口行集合才一致。
    _seen = {str(p.get("node_key") or p.get("part_no") or p.get("name") or "").strip()
             for p in parts if isinstance(p, dict)}
    for _a in (asms or []):
        if not isinstance(_a, dict):
            continue
        _kk = str(_a.get("node_key") or _a.get("part_no") or _a.get("name") or "").strip()
        if not _kk or _kk in _seen:
            continue
        _seen.add(_kk)
        parts.append(_a)
    # 产品行与 BOM 页同源（名称/编码/产品级工序全部取树上的 product 节点）
    _prod = _load_tree_product(key)
    # ★ 2026-12-04：材料行不落 cad_parse_parts（解析时是现场派生的），库路径下
    #   整层材料会消失。树上有它们，按 node_key 补进来 —— 材料也是 BOR 的一层，
    #   必须在台账里（页面材料行、材料编码都靠它）。
    _mats = []

    def _walk_mat(_n):
        for _c in (_n.get("children") or []):
            if not isinstance(_c, dict):
                continue
            if _c.get("is_material") or _is_material_row(_c):
                _mats.append(_c)
            _walk_mat(_c)

    _walk_mat(_prod)
    for _m in _mats:
        _mk = str(_m.get("node_key") or _m.get("part_no") or _m.get("name") or "").strip()
        if not _mk or _mk in _seen:
            continue
        _seen.add(_mk)
        parts.append(_m)
    return {"type": "product",
            "name": str(_prod.get("name") or rec.get("product_name") or "").strip(),
            "erp_material_code": str(_prod.get("erp_material_code") or "").strip(),
            "procs": [x for x in (_prod.get("procs") or []) if isinstance(x, dict)],
            # ★ 2026-12-04：BOR 树的父子层级直接取 BOM 树（产品 → 部件 → 子件），
            #   不再只拿产品一条光杆；材料/自制件都按树的挂法还原。
            "children": list(_prod.get("children") or [])}, parts


def _load_tree_product(key):
    """BOM 树的产品节点（名称 / ERP 编码 / 产品级工序）。

    ★ 2026-12-03 晚（用户实报「产品也有加工制程和工序，你没有体现出来」）：
      BOR 的产品行必须和 BOM 页那一行同源 —— 名称、编码、产品级制程
      （包装制程这类）都取 `_build_tree_for` 产出的 product 节点，否则两页打架。
    ★ 建树一次要 1s 上下，BOR 每次打开/保存都会问到，按「图纸 + 规则文件 mtime」
      缓存一份；规则一改 mtime 变、缓存自动失效，不会用旧工序。
    """
    try:
        _mt = _rules_fp()
    except Exception:                                                 # noqa: BLE001
        _mt = ""
    ck = (str(key), _mt)
    if ck in _PROD_CACHE:
        return _PROD_CACHE[ck]
    try:
        from backend import web_api as _wa
        res = _wa._build_tree_for(key, persist_materials=False)
        root = (res[0] if isinstance(res, tuple) else res) or {}
    except Exception:                                                 # noqa: BLE001
        return {}
    if not isinstance(root, dict):
        return {}
    node = root
    if str(root.get("type") or "") != "product":
        node = {}
        for ch in (root.get("children") or []):
            if isinstance(ch, dict) and str(ch.get("type") or "") == "product":
                node = ch
                break
        node = node or root
    if len(_PROD_CACHE) > 16:
        _PROD_CACHE.clear()
    _PROD_CACHE[ck] = node
    return node


def _product_procs(name):
    """产品级工序兜底：树上没带 procs 时，走 craft_rules 的产品级规则（goods_type=1）。"""
    nm = str(name or "").strip()
    if not nm:
        return []
    try:
        from business_logic import bom_rules as _br
        row = {"name": nm, "part_no": "", "material": "", "spec": "", "goods_type": 1}
        _br.apply_rule_fields(row, 1, clear=False, fields=("process", "template"))
        return [x for x in (row.get("procs") or []) if isinstance(x, dict) and x.get("name")]
    except Exception:                                                 # noqa: BLE001
        return []


def _bor_product_code(key, product):
    """产品 ERP 编码：树上有就用；没有按产品名复用 `_attach_product_erp` 的三级回退。"""
    code = _product_goods_code(product)
    if code:
        return code
    nm = str((product or {}).get("name") or "").strip()
    if not nm:
        return ""
    try:
        from backend import web_api as _wa
        node = {"type": "product", "name": nm, "erp_material_code": ""}
        _wa._attach_product_erp({"children": [node]}, key)
        return str(node.get("erp_material_code") or "").strip()
    except Exception:                                                 # noqa: BLE001
        return ""


def _product_goods_code(product):
    """取 product 行的 ERP 物料编码 (fGoodsCode)。没配就返回空串。

    ★ 2026-11-06 修：build_tree 的根是 **project**（文件名那一行，本就没有物料编码），
      而 ERP 主物料是它下面的 **product** 节点。旧代码直接读根节点 →
      恒为空 → 全部报「产品行缺 erp_material_code」，这正是用户遇到的报错。
      现在：根是 product 就直接取；根是 project 就取第一个 product 子节点。
    """
    if not isinstance(product, dict):
        return ""
    code = str(product.get("erp_material_code") or "").strip()
    if code:
        return code
    for ch in (product.get("children") or []):
        if isinstance(ch, dict) and str(ch.get("type") or "") == "product":
            c2 = str(ch.get("erp_material_code") or "").strip()
            if c2:
                return c2
    return ""


def _product_nodes(product):
    """列出树里的 product 节点（多产品图纸会有多个）。"""
    if not isinstance(product, dict):
        return []
    if str(product.get("type") or "") == "product":
        return [product]
    return [c for c in (product.get("children") or [])
            if isinstance(c, dict) and str(c.get("type") or "") == "product"]


def _product_code_report(product):
    """列出每个 product 节点是否有 ERP 编码 —— 供报错/警告点名到具体产品。

    为什么需要：实测 26 张图里有 8 张推不了，全部是「product 节点没取号」，
    其中 A项目图纸 / A项目图纸-V1/R1/V3 各有 4 个 product、WPDZ 整装图也有 4 个。
    旧报错只说「产品行缺 erp_material_code」，用户在 4 个产品里根本不知道该给谁取号。
    更隐蔽的是 MIXED（部分有号）：旧实现静默只推有号的那几张 BOM，
    没号的几个产品连 warning 都没有 → 用户以为全推了。

    返回 (coded, missing)：coded=[(name, code)]，missing=[name]。
    """
    coded, missing = [], []
    for p in _product_nodes(product):
        nm = str(p.get("name") or "").strip() or "(未命名产品)"
        cd = _node_code(p)
        (coded if cd else missing).append((nm, cd) if cd else nm)
    return coded, missing


# 不进 BOM 子件的节点类型：project(文件根本身)/product(它是主物料，不是子件)/
# 外购成品(ERP 口径仍是可买货品，保留)/process(工序行，进 BOR 不进 BOM)
_SKIP_TYPES = ("project", "product")


def _node_code(node):
    """节点自己的 ERP 编码。★ 占位脏值（'0' / '-' / 'N/A' …）一律当「没编码」，
    否则会被原样推成 fSubGoodsCode（见 _PLACEHOLDER_CODE 的说明）。"""
    c = str((node or {}).get("erp_material_code") or "").strip()
    return "" if _is_placeholder_code(c) else c


# ------------------------------------------------- 物料编码 → ERP 真实品号
# ★ 2026-11-06 实测铁律（B12217 真实推送报「子件品号[3500200010]无效」）：
#   数夫的**材料档品号固定带 `M-` 前缀**（fGoodsType=2），同一个号**不带**前缀的那条
#   是**产品档**（fGoodsType=1）。而本地的号来自拆单系统，全都不带前缀：
#     · material_master.material_code = 3500200010（类=材料，语义是「材料」，不含 M-）
#     · part_structure_template.item_code = 3500200010（部件模板叶子）
#   直接把本地号当 fSubGoodsCode 推出去 → ERP 在货品表里查「材料 3500200010」查不到
#   （查到的是产品档，类型不符）→ 整单回滚报「子件品号[xxx]无效」。
#
#   归一规则（**只做确定能对上的替换，绝不猜**）：
#     · 已以 `M-` 开头 → 原样（本地已经是对的）；
#     · 不以 `M-` 开头、且 `M-<码>` 在 erp_goods_info 里存在 → 换成 `M-<码>`；
#     · 其余原样返回。**不能无脑加前缀**：ERP 的 type=2 里有大量不带 M- 的码
#       （实测 889000014 / 942003044 等 69850 条），加了反而无效；
#       本地没同步到的码也不动 —— 让 ERP 自己报错暴露主数据缺口，别静默改号。
def _load_code_map(codes):
    """批量把候选编码 `M-<码>` 在 erp_goods_info 里的存在性读进 _CODE_FIX_CACHE。"""
    todo = []
    for c in codes:
        c = str(c or "").strip()
        # ★ 占位脏值不参与 M- 前缀探测：它本来就不是货号，"M-0" 不可能存在
        if c and not _is_placeholder_code(c) and not c.upper().startswith("M-") \
                and c not in _CODE_FIX_CACHE:
            todo.append(c)
    if not todo:
        return
    found = set()
    try:
        from sqlalchemy import text as _sql_text
        from common.db_common import engine as _engine
        with _engine().connect() as conn:
            for i in range(0, len(todo), 500):
                chunk = todo[i:i + 500]
                ph = ",".join(":c%d" % j for j in range(len(chunk)))
                params = {"c%d" % j: "M-" + v for j, v in enumerate(chunk)}
                for r in conn.execute(_sql_text(
                        "SELECT fGoodsCode FROM erp_goods_info "
                        "WHERE fGoodsCode IN (%s)" % ph), params):
                    found.add(str(r[0] or "").strip())
    except Exception:                                        # noqa: BLE001
        # 表不存在/连不上 → 全部原样，不阻断推送（ERP 会如实报缺口）
        for c in todo:
            _CODE_FIX_CACHE.setdefault(c, c)
        return
    for c in todo:
        _CODE_FIX_CACHE[c] = ("M-" + c) if ("M-" + c) in found else c


def _erp_code(code):
    """本地物料编码 → ERP 真实品号（规则见上，命中即换，不命中原样）。"""
    c = str(code or "").strip()
    if not c or _is_placeholder_code(c):     # ★ 占用位码当「没号」，见 _PLACEHOLDER_CODE
        return ""
    if c.upper().startswith("M-"):
        return c
    if c not in _CODE_FIX_CACHE:
        _load_code_map([c])
    return _CODE_FIX_CACHE.get(c, c)


# ------------------------------------------------- 占位脏码黑名单（2026-11-06 实测）
# ★ 用户实报：M25x25 推送 payload 出现 11 行 `fSubGoodsCode = "0"`（17 → 28 行）。
#   根因**不在树结构**：`material_master` 里「方管」「钢板」两行的 `material_code`
#   存的是占位脏值 `'0'`（`erp_goods_code`/`erp_pushed` 全 NULL，从没建过档），
#   `_master_code_by_key` 把它当「唯一命中」返回 → `_material_sub_code` 原样推出，
#   ERP 侧会去找品号「0」。按项目铁律「宁报缺口，不静默错绑」，这里挡掉。
#
#   判据刻意保守：只认**确定不是货号**的占位串，绝不猜（不拦 096/037 这类真号）：
#     · 纯 0 / 0.0 及其变体（'0'、'00'、'0.0'、'0.00'）
#     · 无意义的破折号/占位词（'-'、'--'、'N/A'、'NA'、'无'、'null'、'none'、'undefined'）
#   ★ 命中即当「缺编码」处理（返回空）→ 走缺口点名，让用户去复核页取号或补主档，
#     而不是把 '0' 推给 ERP。数据本身不用改（用户主档允许这样存，只是不能当货号推）。
_PLACEHOLDER_CODE = re.compile(
    r"^(?:"
    r"0+(?:\.0+)?|"                                     # 0 / 00 / 0.0
    r"-{1,2}|"                                          # - / --
    r"n/?a|"                                            # NA / N/A
    r"null|none|undefined|"                             # 各语言空值字面量
    r"无|空|待定|未知|暫無|暂无"                        # 中文占位词
    r")$",
    re.IGNORECASE,
)


def _is_placeholder_code(code):
    """这个编码是不是「占位脏值」（不是真货号，绝不能推到 ERP）。"""
    c = str(code or "").strip()
    return bool(c) and bool(_PLACEHOLDER_CODE.match(c))


def _is_material_row(node):
    """这一行是不是**材料行**（category=材料 / 派生材料 / 模板叶子）。

    ★ 只有材料行才允许走 M- 前缀归一：非材料行（产品/部件）的裸号可能是
      真实存在的产品档（实测 3500200010 既是材料号又有一模一样的产品档），
      给它们加前缀会指到另一个货品上。
    """
    n = node or {}
    if str(n.get("category") or "").strip() == "材料":
        return True
    return bool(n.get("_selfmat")) or bool(n.get("_mat_of"))


# --------------------------------------------- 材料行编码兜底（2026-11-06 修穿透）
# ★ 用户实报（001-1 (1) 推 SFStdBOM）：
#     「Q235（外购）（该节点缺 ERP 编码（已穿透，其子件挂到上级 02000013））」× 9 条。
#   页面上下级关系是对的、编码在复核页也看得到，唯独推送时被判成「缺编码」。
#
#   真因（实测三步定位）：
#     ① **派生材料行是 build_tree 现场生成的**（category=材料 / _selfmat=True /
#        _mat_of=宿主件名），它的 `erp_material_code` 天生为空 —— 它不在落库的
#        parts 里，没有任何环节给它回填过编码。
#     ② 复核页之所以「看得到编码」，是每行都跑 `_erp.match_part()`
#        （material → part_type → part_no → name 依次查 material_master），
#        Q235 行由 match_key='Q235' 命中主档拿到 037000002。
#     ③ 推送走的是 `_node_code()`（只读节点自己的 erp_material_code）→ 恒空 →
#        穿透。**两条链路口径不一致**就是全部原因。
#
#   修法：推送侧补同一件事 —— 节点自身无码时，**只对材料行**用与复核页完全相同的
#   字段序（part_no → material）反查物料主档，拿到本地号再走 M- 归一。
#   为什么不用 name 兜底：派生行 name 是「Q235（外购）」这种**拼出来的显示名**，
#   按名字匹配会把不同规格/不同宿主的材料并成一条，而 part_no/material 是
#   图纸真实材质键（本例 part_no=Q235、material=Q235）——只认它们才安全。
_MATERIAL_KEY_CACHE = {}


def _preload_master_codes(keys):
    """一次性把一批材质键的 material_code 读进 `_MATERIAL_KEY_CACHE`（分片 500）。

    ★ 为什么必须批量：`_master_code_by_key` 单键查库，一张 44 行的图里派生材料行
      能有 16+ 条，逐行查 = 16 次往返（实测每次 3~8ms，叠加到推送链路上可观）。
      这里在建树前把整棵树里所有材料行的 part_no / material 一次捞完，
      后续 `_master_code_by_key` 全部命中缓存、零查询。读库失败静默跳过
      （缓存不写 → 调用方退化成单键查，行为不变，仍不阻断推送）。
    """
    todo = []
    for k in (keys or []):
        k = str(k or "").strip()
        if k and k not in _MATERIAL_KEY_CACHE:
            todo.append(k)
    todo = list(dict.fromkeys(todo))
    if not todo:
        return
    try:
        from sqlalchemy import text as _sql_text
        from common.db_common import engine as _engine
        with _engine().connect() as conn:
            for i in range(0, len(todo), 500):
                chunk = todo[i:i + 500]
                ph = ",".join(":m%d" % j for j in range(len(chunk)))
                params = {"m%d" % j: v for j, v in enumerate(chunk)}
                hits = {}
                for r in conn.execute(_sql_text(
                        "SELECT match_key, material_code FROM material_master "
                        "WHERE match_key IN (%s) "
                        "AND material_code IS NOT NULL AND material_code<>''" % ph),
                        params).fetchall():
                    mk = str(r[0] or "").strip()
                    mc = str(r[1] or "").strip()
                    # ★ 主档里存占位脏值（实测「方管」「钢板」两行 material_code='0'，
                    #   erp_goods_code/erp_pushed 全 NULL = 从没建过档）→ 当「没有码」，
                    #   不能让 _master_code_by_key 把它当唯一命中返回（那会把 BOM 挂到品号 0）。
                    if mk and mc and not _is_placeholder_code(mc):
                        hits.setdefault(mk, set()).add(mc)
                for k in chunk:
                    s = hits.get(k) or set()
                    # 唯一命中才算数（多值 → 留空，交缺口点名；口径见 _master_code_by_key）
                    _MATERIAL_KEY_CACHE[k] = s.pop() if len(s) == 1 else ""
    except Exception:                                            # noqa: BLE001
        pass


def _master_code_by_key(key):
    """按图纸材质键（part_no / material）查物料主档的 material_code。

    只认**唯一命中**：主档里同一 match_key 出现多行（同名不同规格）时返回 ""，
    宁可让它被点名成缺口，也不随便挑一条把 BOM 指错物料。
    ★ 主档里的**占位脏值**（'0' 等）已由 `_preload_master_codes` 过滤掉，这里再兜一层，
      防止缓存被别的路径直接写入脏值（见 _PLACEHOLDER_CODE 的实测说明）。
    读库失败返回 ""（不阻断推送，ERP 会如实报缺口）。
    """
    k = str(key or "").strip()
    if not k:
        return ""
    if k in _MATERIAL_KEY_CACHE:
        mc = _MATERIAL_KEY_CACHE[k]
        return "" if _is_placeholder_code(mc) else mc
    _preload_master_codes([k])
    mc = _MATERIAL_KEY_CACHE.get(k, "")
    return "" if _is_placeholder_code(mc) else mc


def _iter_nodes(node):
    """DFS 遍历树，逐节点 yield（含传进来的根）。非 dict 子项直接跳过。"""
    if not isinstance(node, dict):
        return
    yield node
    for ch in (node.get("children") or []):
        for x in _iter_nodes(ch):
            yield x


def _material_sub_code(node):
    """材料行 → SubItem 里该用的 ERP 品号（两层兜底，越靠前越可信）。

    ① 节点自带 erp_material_code（有就以它为准，走 M- 归一）；
    ② 无码时用图纸材质键 part_no / material 反查物料主档取 material_code，
       再走 M- 归一 —— 与复核页 `match_part` 完全同口径。

    ★ 为什么不对 ② 的结果再做「本地快照（erp_goods_info）里必须存在」的二次校验：
      实测本地快照严重不全（material_master 里 467 个有号的物料，快照只命中 6 个），
      而 `verify_codes` 向 ERP 实时回读时 037000002 这类号**都真实存在**
      （ERP 材料库 BOM005_RMMst 返回 '037000002 / Q235（外购）'，fGoodsType=2）。
      拿快照当闸门会把真号判成假号 → 又把材料行推回「缺编码」。
      所以反查到的号一律交给 ERP 自己校验：号真存在就建成，号是假的 ERP 会明确报
      「子件品号[xxx]无效」—— 那是**显式缺口**；而穿透是**静默丢结构**
      （材料行直接从 BOM 里消失）。按项目铁律，宁报错不丢行。
    """
    c = _node_code(node)
    if c:
        return _erp_code(c)
    for kf in ("part_no", "material"):
        k = str((node or {}).get(kf) or "").strip()
        if not k:
            continue
        mc = _master_code_by_key(k)
        if mc:
            return _erp_code(mc)
    return ""


def _sub_code(node):
    """子件在 SubItem 里该用的 ERP 品号。

    · 材料行 → `_material_sub_code`（自带码 / 主档反查 / M- 归一 三层兜底）；
    · 其余行 → 原样用自己的 erp_material_code（做前缀归一但不反查主档，
      避免把产品/部件指到同名的材料档上去）。
    """
    if _is_material_row(node):
        return _material_sub_code(node)
    return _node_code(node)


# ------------------------------------------------ 父阶资格（ERP 货品类型）
# ★★ 2026-11-06 归因实验结论（B12217 真实推送，三组对照）：
#   · ERP 报 `BKJ_BOM_HPCS_BOM_JGSB(026000005,049000001,)` = 「非类货品的子件不能是
#     类货品 / 部件或可建 BOM 的材料无制程」—— 这两个号都是 fGoodsType=2（材料）。
#   · A 组（只让产品当父阶，材料全当叶子）→ Succeed=true，仅提示 BJ003 无子件；
#   · C 组（产品 + BJ003(部件 type=3) 各建一张 BOM，材料一律当叶子）→
#     `Succeed=true, ErrorMessage=""` 完全通过。
#
#   所以硬规则是：
#     fGoodsType=2（材料）  → **绝不能当父阶**，只能当子件叶子；
#     fGoodsType=1（产品）/ 3（部件） → 可以当父阶，但**必须有自己的子件**
#       （否则 ERP 报「底层可做BOM的货品或部件无子件」）。
#   本地把部件建成材料档很常见（049000001 柜体侧板、026000005 柜体底板 都是 type=2），
#   按名字/category 判不出来 → 只能以 ERP 货品类型为准。
_GOODS_TYPE_CACHE = {}


def _load_goods_types(codes):
    """批量把编码 → fGoodsType 读进缓存（查不到记 None，调用方按「未知」放行）。"""
    todo = [str(c or "").strip() for c in codes]
    todo = [c for c in todo if c and c not in _GOODS_TYPE_CACHE]
    if not todo:
        return
    try:
        from sqlalchemy import text as _sql_text
        from common.db_common import engine as _engine
        with _engine().connect() as conn:
            for i in range(0, len(todo), 500):
                chunk = todo[i:i + 500]
                ph = ",".join(":g%d" % j for j in range(len(chunk)))
                params = {"g%d" % j: v for j, v in enumerate(chunk)}
                for r in conn.execute(_sql_text(
                        "SELECT fGoodsCode, fGoodsType FROM erp_goods_info "
                        "WHERE fGoodsCode IN (%s)" % ph), params):
                    _GOODS_TYPE_CACHE[str(r[0] or "").strip()] = str(r[1] or "").strip()
    except Exception:                                        # noqa: BLE001
        pass
    for c in todo:
        _GOODS_TYPE_CACHE.setdefault(c, None)


def _goods_type(code):
    """取 ERP 货品类型（'1'产品 / '2'材料 / '3'部件 …）；未知返回 ''。"""
    c = str(code or "").strip()
    if not c:
        return ""
    if c not in _GOODS_TYPE_CACHE:
        _load_goods_types([c])
    return str(_GOODS_TYPE_CACHE.get(c) or "")


def _can_be_parent(code):
    """这个编码能否当 BOM 父阶（进 BomMst / 挂 MrItem）。

    材料档(type=2) → 不行（实测必报错，见上方实验）；产品/部件 → 行。
    类型查不到（本地没同步该货品 / 库读不到）→ **放行**，让 ERP 如实报缺口，
    绝不因为本地缺数据就悄悄把结构改平。
    """
    gt = _goods_type(code)
    return gt != "2"


RANK_UNKNOWN = 9       # 「本地查不到该货品类型」，不是「部件/更高级」的同义词


def _type_rank(code):
    """货品类型的「结构层级序」：材料 0 < 产品 1 < 部件 2；本地查不到 → RANK_UNKNOWN(9)。

    ★ 2026-11-06 实测铁律「非类货品的子件不能是类货品」（D 组实验）：
      BJ003（部件 fGoodsType=3）挂在 B12217-CP-15-Gcon（产品 type=1）下 →
      ERP 回 Succeed=true 但 ErrorMessage 报
      「BOM已产生，审核未检查通过:(B12217-CP-15-Gcon/BJ003)非类货品的子件不能是类货品」；
      把这条父子关系去掉、让 BJ003 只做自己的 BOM 头 → `ErrorMessage=""` 完全通过。
      而材料（type=2）挂在产品下、挂在部件下都通过（A/C 组）。

      所以规则是：**子件的层级必须 ≤ 父阶的层级**
        · 材料(0) 挂产品(1)/部件(2)  → 允许；
        · 部件(2) 挂产品(1)          → **禁止**（部件必须自立 BOM 头）。

    ★★ 2026-11-06 修正（「21 个节点没父子关系」的真因）：
      9 是「未知」不是「最高层级」。旧实现直接用数值比较 `rank(子) > rank(父)`，
      未知类型(9) 就恒大于产品(1) → 每个**本地 ERP 货品表里查不到的部件**都被
      误判成「部件不能当子件」，全被踢出去自立 BOM 头，父阶因此一个子件都不剩、
      被从 BomMst 摘除 → 最终报「没有可推送的父子关系」。
      实测 001-1 (1)：02000013/02000032 等 16 个部件编码确实存在，
      但 `erp_goods_info` 里查不到（ERP 侧还没同步/建档），于是全部误伤。
      → 判「能不能当子件」必须**显式排除未知**，见 `_child_blocked()`。
    """
    return {"2": 0, "1": 1, "3": 2}.get(_goods_type(code), RANK_UNKNOWN)


def _child_blocked(child_code, parent_code):
    """子件是否被 ERP 规则禁止挂在 parent 下（「非类货品的子件不能是类货品」）。

    ★ 2026-12-04 实测回归（BTT1174，差点改错）：
      曾按 fIfCategory 放宽（19 个部件 fIfCategory=NULL → 全部放行挂到 CP001000009 下），
      ERP 对 BLNBJ427 仍回 `(CP001000009/BLNBJ427)非类货品的子件不能是类货品` ——
      **ERP 的「类货品」就是 fGoodsType=3（部件）**，与 fIfCategory 无关。
      fIfCategory 那套只用于 `push_auto` 选订单 BOM / 标准 BOM 通道，别混用。

    ★ 2026-11-06 实测铁律（D 组实验）：BJ003（部件 type=3）挂产品(type=1)下 →
      ERP 回「BOM已产生，审核未检查通过:…非类货品的子件不能是类货品」；
      去掉这条父子关系、让 BJ003 只做自己的 BOM 头 → 完全通过。
      材料（type=2）挂产品下、挂部件下都通过。
      → 子件层级必须 ≤ 父阶层级：材料(0) < 产品(1) < 部件(2)。

    查不到类型（本地没同步）→ 放行：未知只代表本地缺数据，绝不代表它更高层。
    """
    cr = _type_rank(child_code)
    pr = _type_rank(parent_code)
    if cr == RANK_UNKNOWN or pr == RANK_UNKNOWN:
        return False
    return cr > pr







def _collect_codes(node, out):
    """收集树里所有节点的 erp_material_code（供一次性批量解析）。"""
    if not isinstance(node, dict):
        return out
    c = _node_code(node)
    if c:
        out.append(c)
    for ch in (node.get("children") or []):
        _collect_codes(ch, out)
    return out



def _node_qty(node):
    """BOM 用量 fNetQty：**材料子件取 usage，部件子件取 qty（件）**。

    ★ 2026-12-04 修（BTT1174 推 SFStdBOM 后发现）：
      ERP 的 BOM 子件数量按**子件主档单位**计价。HR鐵板主档单位是 M2，
      之前一律发 qty=2.0（装配件数）→ ERP 按「2 平方米」领料，
      实际是 2×0.002773㎡，差三个数量级。材料行必须用 usage（m2/m/kg）。

    ★ 部件/产品子件仍用 qty —— 实测承重柱 usage=0 而 qty=12，
      旧代码 `usage or qty` 恰好靠 0 是 falsy 才没出错，属运气。
    """
    keys = ("usage", "qty") if _is_material_row(node) else ("qty", "usage")
    for k in keys:
        try:
            v = float(node.get(k))
        except (TypeError, ValueError):
            continue
        if v > 0:
            return v
    return 1.0


def _use_rate():
    """fUseRate = 综合利用率（百分比）= 100 - 损耗率×100。

    ★ 业务确认口径：fUseRate 存的是**利用率**，不是损耗率。
      本地损耗率来自 overhead_rate.waste_rate（当前 0.03），
      对应利用率 100 - 3 = 97。
      取不到 → 兜 100（即不考虑损耗，保证 BOM 能建起来）。
      结果缓存，避免逐行查库。
    """
    global _USE_RATE_CACHE
    if _USE_RATE_CACHE is not None:
        return _USE_RATE_CACHE
    rate = 100.0
    try:
        from sqlalchemy import text as _sql_text
        from common.db_common import engine as _engine
        with _engine().connect() as c:
            v = c.execute(_sql_text(
                "SELECT TOP 1 waste_rate FROM overhead_rate "
                "WHERE waste_rate IS NOT NULL")).scalar()
        if v is not None:
            f = float(v)
            rate = round(100.0 - (f * 100.0 if f < 1 else f), 2)
            rate = max(0.0, min(100.0, rate))
    except Exception:                                            # noqa: BLE001
        rate = 100.0
    _USE_RATE_CACHE = rate
    return rate


def _split_proc_names(raw):
    """把工序名拆成可查字典的原子名。

    ★ CAD 里常见「铣型/开孔」「钻孔/封边」这种**一条记录多个工序**的拼接串，
      ERP 基础资料里只有单个工序（铣型→BLN18/BLN1123，没有「铣型/开孔」）。
      不拆 → 整串查字典必然落空，fMrCode 空 → ERP 报「投料制程[]无效」。

    拆分规则：按 / 、 ／ | 切；同时保留原串（万一 ERP 真配了带斜杠的工序名）。
    保序去重，长名在前（先试整串，再试拆分片段）。
    """
    s = str(raw or "").strip()
    if not s:
        return []
    parts = [s]
    for sep in ("/", "／", "、", "|"):
        if sep in s:
            for piece in s.split(sep):
                p = piece.strip()
                if p and p not in parts:
                    parts.append(p)
    return parts


def _collect_procs(node):
    """取节点自身的工序名列表（去重保序）。

    ★ 只认 node['procs'] / node['processes']（build_tree 已算好），
      绝不解析 detail（那是子节点工序的拼接串，会冒出一堆重复垃圾）。
    ★ 拼接串（铣型/开孔）会被拆成原子名，见 _split_proc_names。
    """
    out, seen = [], set()
    # ★ 2026-11-26：`processes` 是真实加工工序，`procs` 可能混入派生材料的
    #   “组装 ×1” 继承值；先取 processes，再补 procs，避免把原材料误挂到组装。
    for src in ("processes", "procs"):
        for it in (node.get(src) or []):
            nm = str((it.get("name") if isinstance(it, dict) else it) or "").strip()
            for p in _split_proc_names(nm):
                if p not in seen:
                    seen.add(p)
                    out.append(p)
    # ★ 2026-11-26：派生材料行的 procs 可能把父件的“组装”带进来，
    #   且排在开料/封边前。按真实加工顺序重排，避免原材料被误挂到组装。
    return [x for _, x in sorted(
        enumerate(out),
        key=lambda kv: (_PROC_ORDER.get(kv[1], 99), kv[0]),
    )]


def _collect_procs_deep(node, max_depth=3):
    """递归收集**整棵子树**的工序名（去重保序），用于给自制件补 fMrCode。

    ★ 为什么需要：CAD 树里「自制件 → 外购原材料」两层是常态，
      工序往往挂在**外购原材料**那行（激光切割/开料/封边），
      而真要被制造的是上层自制件。只看自身 procs 会漏掉全部工序。
    限 max_depth 防止把远房子孙的工序也算到头上（默认 3 层足够）。
    """
    out, seen = [], set()

    def rec(n, d):
        for src in ("processes", "procs"):
            for it in (n.get(src) or []):
                nm = str((it.get("name") if isinstance(it, dict) else it) or "").strip()
                for p in _split_proc_names(nm):
                    if p not in seen:
                        seen.add(p)
                        out.append(p)
        if d >= max_depth:
            return
        for c in (n.get("children") or []):
            if isinstance(c, dict):
                rec(c, d + 1)

    rec(node, 0)
    return [x for _, x in sorted(
        enumerate(out),
        key=lambda kv: (_PROC_ORDER.get(kv[1], 99), kv[0]),
    )]


# 工序排序：板件加工顺序优先，未知工序追加在末尾；最后必须是包装/入库。
_PROC_ORDER = {"投料": 0, "开料": 1, "封边": 2, "排钻": 3, "钻孔": 3, "孔位": 3,
               "组装": 4, "试装": 4, "总装": 4, "包装": 5, "入库": 5}


def _erp_route_for_nodes(nodes):
    """从节点集合的工序生成 ERP 制程序列 [(fMRCode, fPrcCode, 工序名)]。

    ERP 的 fMRCode 是**工段级制程**（BOM009_FrmMRouting 只有 13 条），
    本地 routing_detail.mr_code 是另一套旧编号（BLN15…/xz001），不能直接推。
    本函数统一经 `_erp_codes_for_proc()` 换成 ERP 真号；同一 fMRCode 只保留
    第一道，保证 MrItem/SubItem 的父子制程约束成立。
    """
    names, seen = [], set()
    for n in (nodes or []):
        if not isinstance(n, dict):
            continue
        for src in ("processes", "procs"):
            for it in (n.get(src) or []):
                nm = str((it.get("name") if isinstance(it, dict) else it) or "").strip()
                for pn in _split_proc_names(nm):
                    if pn and pn not in seen:
                        seen.add(pn)
                        names.append(pn)
        # ★ 2026-12-04：部件节点可能只有 process_routes（工序挂在材料/规则），
        #   没有 processes/procs；父阶制程集合必须仍能从本阶 routes 建出来，
        #   否则子件的 feed_route 找不到合法父阶制程。
        for rn in (n.get("process_routes") or n.get("process_categories") or []):
            rn = str(rn or "").strip()
            if rn and rn not in seen:
                seen.add(rn)
                names.append(rn)
    names = [x for _, x in sorted(
        enumerate(names),
        key=lambda kv: (_PROC_ORDER.get(kv[1], 99), kv[0]),
    )]

    route, have_mr = [], set()
    for pn in names:
        mr, prc = _erp_codes_for_proc(pn)
        if not mr or mr in have_mr:
            continue
        have_mr.add(mr)
        route.append((mr, prc, pn))
    return route


def _split_feed(route):
    """把制程序列拆成「1 个投料制程 + N 个加工制程」。

    ★ 2026-12-03 用户口径：
      父阶的制程序列里 **第一道 = 投料制程**（子件在这里投入生产），
      其余 = 加工制程（BOR 树按加工制程 → 工序展开）。
      BOM 的 MrItem 只挂投料制程；SubItem.fMrCode 也全部收敛到它 ——
      这正是 ERP 报「(父/子)生产制程中未包含投料制程」的校验口径。
    返回 (feed, process_route)：feed = (mr, prc, name) 或 None。
    """
    rs = [r for r in (route or []) if r and str(r[0] or "").strip()]
    if not rs:
        return None, []
    return rs[0], rs[1:]




def _bom_parents(product, drawing_key="", warnings=None):
    """把树摊成「父 → 子」两层关系，产出 BomMst + SubItem。

    ★ 2026-11-06 用户口径（关键修正）：
      · SubItem.fGoodsCode    = **父阶** ERP 编号
      · SubItem.fSubGoodsCode = **子阶** ERP 编号
      · SubItem.fMrCode       = 该子件对应**制程代号**基础资料（routing_detail.mr_code）
    旧实现三处都错：① 根本没写 fGoodsCode；② 拍平的 parts 丢了父子关系；
      ③ fMrCode 恒传空串。

    多层 BOM 处理：ERP 标准 BOM 是「一个主物料一张 BOM」，
    所以每个**有编码的父节点**各自出一张（BomMst 一行 + 它直属子件若干行）。
    无编码的中间层（实测 assembly 组装件普遍无编码）**穿透**：
    它的子件挂到最近的「有编码的祖先」名下，并在 warning 里点名，
    避免静默丢行 —— 这是 ERP 主数据缺口，需要人工补编码后重推。
    """
    warnings = warnings if isinstance(warnings, list) else []
    bom_master, subitems = [], []
    skipped = []          # 缺编码、被穿透的节点
    stat = {"parents": 0, "subs": 0, "code_fixed": 0}

    # ★ 一次性把树上所有编码的「ERP 真实品号」解析进缓存（材料要补 M- 前缀，
    #   见 _erp_code 的说明）。批量读库，避免逐行查。
    _all_codes = _collect_codes(product, [])
    _load_code_map(_all_codes)
    for _c in _all_codes:
        if _CODE_FIX_CACHE.get(_c, _c) != _c:
            stat["code_fixed"] += 1

    # ★★ 2026-11-06（用户实报 Q235（外购）缺编码已穿透）：
    #   派生材料行自身没有 erp_material_code（build_tree 现场生成，没人回填），
    #   要用 part_no / material 反查物料主档补号（见 _material_sub_code）。
    #   这里把整棵树里所有材料行的材质键**一次性批量**读进缓存 ——
    #   否则 44 行的图里 16 条材料行 = 16 次单键查库，白白拖慢推送。
    _mat_keys = []
    for _n in _iter_nodes(product):
        if not _is_material_row(_n) or _node_code(_n):
            continue                      # 自带编码的行不需要反查
        for _kf in ("part_no", "material"):
            _kv = str(_n.get(_kf) or "").strip()
            if _kv:
                _mat_keys.append(_kv)
    _preload_master_codes(_mat_keys)

    # 该图的制程序列（去重保序）—— 只允许 ERP 真实存在的工段码。
    # 旧逻辑取 drawing_routing().mr_code / mr_code_dict()，那是本地
    # routing_detail 的 BLN15…/xz001 旧编号，ERP 里不存在；BOM 推送会因
    # 「投料制程无效」或 SP 内部 SQL 异常失败。这里统一从 ERP 主数据换号。
    route = _erp_route_for_nodes(list(_iter_nodes(product)))
    # ★ 2026-12-04：BOM 的父/子制程 = 子件 feed_route 引用的**父阶加工制程**；
    #   不再取全图第一道，也不再跨父阶统一收敛。父阶没有该制程就不写，
    #   由 ERP 如实报缺口，绝不替它新增一道制程。

    def _emit(parent_code, child, owner_path, parent_node=None):
        """把 child 作为 parent_code 的一个子件写进 SubItem。"""
        procs = _collect_procs(child)
        _p_routes = _erp_route_for_nodes([parent_node]) if isinstance(parent_node, dict) else []
        _p_mr_set = {r[0] for r in _p_routes if r and r[0]}
        _p_first = _p_routes[0] if _p_routes else ("", "", "")
        mr, prc, mr_src = "", "", ""
        # ★ 子件自己的 feed_route 才是它在父阶哪道制程投入；只允许命中父阶已有制程。
        _feed_name = str(child.get("feed_route") or "").strip()
        if _feed_name:
            _fm, _fp = _erp_codes_for_proc(_feed_name)
            if _fm and _fm in _p_mr_set:
                mr, mr_src = _fm, "feed"
                for _pn in list(procs) + list(_collect_procs_deep(child)):
                    _m, _p = _erp_codes_for_proc(_pn)
                    if _m == _fm and _p:
                        prc = _p
                        break
                if not prc:
                    prc = _fp
        # 没有合法投料引用时，落到父阶第一道加工制程（ERP 校验要求 fMrCode 在父阶 MrItem 内）；
        # 父阶没有制程则留空，不做全图兜底。
        if not mr and _p_first[0]:
            mr, prc, mr_src = _p_first[0], _p_first[1], "parent_route"
        subitems.append({
            "fGoodsCode": parent_code,                 # ★ 父阶 ERP 编号
            # ★ 子阶 ERP 编号 —— 材料行必须过 _sub_code 归一（材料档带 M- 前缀，见说明）
            "fSubGoodsCode": _sub_code(child),
            "fMrCode": mr,                             # ★ 制程代号（基础资料）
            "fNetQty": _node_qty(child),
            # ★ 综合利用率 = 100 - 损耗率。本地损耗率取 overhead_rate.waste_rate
            #   （当前 0.03 → 3%），对应利用率 97。业务确认口径：fUseRate 存的是
            #   利用率百分比，不是损耗率。取不到损耗率时兜 100（即不考虑损耗）。
            "fUseRate": _use_rate(),
            "fPrcCode": prc,                           # 工序代号（同源基础资料）
            "fRemark": "",
            "_src": {"name": child.get("name") or "",
                     "type": child.get("type") or "",
                     "procs": procs,
                     "mr_ok": bool(mr),
                     "mr_src": mr_src,          # self/subtree/route/clamp
                     "path": owner_path},
        })
        stat["subs"] += 1

    def walk(node, parent_code, path):
        """DFS。parent_code = 最近一个**有编码**的祖先的 ERP 编号（可为空）。"""
        name = str(node.get("name") or "")
        my_path = (path + "/" + name) if path else name
        for ch in (node.get("children") or []):
            if not isinstance(ch, dict):
                continue
            ctype = str(ch.get("type") or "")
            if ctype in _SKIP_TYPES:
                # 多产品图纸：产品节点自己出一张 BOM，不当作别人的子件
                if ctype == "product":
                    walk(ch, _node_code(ch), my_path)
                else:
                    walk(ch, parent_code, my_path)
                continue
            ccode = _sub_code(ch)     # 材料行做 M- 归一（它当了父阶时口径要一致）
            if ccode and parent_code:
                # ★★ 2026-11-06 实测铁律「非类货品的子件不能是类货品」：
                #   子件的层级必须 ≤ 父阶的层级（材料0 < 产品1 < 部件2）。
                #   实测：BJ003 是部件(type=3)，挂在产品 B12217-CP-15-Gcon(type=1) 下
                #   → ERP 返回 Succeed=true 但 ErrorMessage 报
                #   「BOM已产生，审核未检查通过:(B12217-CP-15-Gcon/BJ003)非类货品的子件不能是类货品」；
                #   D 组把这条去掉、让 BJ003 只做自己的 BOM 头 → 完全通过。
                #   处理：部件/产品这类「类货品」不当别人的子件，自成 BOM 头。
                #   未知类型（RANK_UNKNOWN=9）→ 一律放行，让 ERP 如实报，不静默改结构。
                #   ★ 必须走 _child_blocked 显式排除未知，不能直接比数值（见该函数注释）。
                if _child_blocked(ccode, parent_code):
                    stat["self_bom"] = stat.get("self_bom", 0) + 1
                    warnings.append(
                        "「%s」（%s，ERP 货品类型 %s）不能作为「%s」（类型 %s）的子件 —— "
                        "ERP 规则「非类货品的子件不能是类货品」，已让它独立建 BOM，"
                        "不作为上级子件"
                        % (ch.get("name") or ccode, ccode, _goods_type(ccode),
                           parent_code, _goods_type(parent_code)))
                    walk(ch, ccode, my_path)      # 它自己当父阶，往下展开
                    continue
                _emit(parent_code, ch, my_path, node)
                # 子件自己有编码，但**只有「非材料档」才能继续当父阶**：
                #   type=2 材料一旦当父阶，ERP 必报
                #   「非类货品的子件不能是类货品 / 部件或可建BOM的材料无制程」。
                #   材料当父阶时它下面的子件**穿透**挂到当前父阶上（结构拍平一层）。
                if _can_be_parent(ccode):
                    walk(ch, ccode, my_path)
                else:
                    if (ch.get("children") or []):
                        warnings.append(
                            "「%s」在 ERP 是材料档（fGoodsType=2），不能作 BOM 父阶 —— "
                            "其下 %d 个子件已上提到父阶「%s」（ERP 规则，非数据缺陷）"
                            % (ch.get("name") or ccode, len(ch.get("children") or []),
                               parent_code))
                    walk(ch, parent_code, my_path)
            elif ccode and not parent_code:
                # 父阶没编码（顶层缺失）→ 这条关系推不了，记缺口
                skipped.append({"name": name or "(根)", "child": ch.get("name") or "",
                                "node_type": str(node.get("type") or ""),
                                "reason": "父阶缺 ERP 编码，无法建立父子关系"})
                walk(ch, ccode, my_path)
            else:
                # 中间层无编码 → 穿透，子件挂到最近有编码的祖先
                skipped.append({"name": ch.get("name") or "",
                                "child": "",
                                "node_type": ctype,
                                "kids": len(ch.get("children") or []),
                                "reason": "该节点缺 ERP 编码（已穿透，其子件挂到上级 %s）"
                                          % (parent_code or "（无）")})
                walk(ch, parent_code, my_path)

    for prod in _product_nodes(product):
        pcode = _node_code(prod)
        if pcode:
            bom_master.append({"fGoodsCode": pcode, "fMkDesc": ""})
            stat["parents"] += 1
        walk(prod, pcode, "")
    # ★★ 2026-11-06 实测（A项目图纸 - V4）：BomMst 里出现过**同一个 fGoodsCode 两行**
    #   （`096000030` ×2）—— 多个 product 节点被回填了同一个 ERP 编码（同产品多版本
    #   图纸 / 产品行与总装行都拿到同一号）。ERP 收到重复主物料会报
    #   「主物料重复」或后行覆盖前行，是一颗定时炸弹。
    #   BomMst 的语义是「哪些物料要建 BOM 头」，天然是集合，必须按编码唯一。
    _mst_uniq, _mst_seen = [], set()
    for _m in bom_master:
        _gc = str(_m.get("fGoodsCode") or "").strip()
        if not _gc or _gc in _mst_seen:
            continue
        _mst_seen.add(_gc)
        _mst_uniq.append(_m)
    if len(_mst_uniq) != len(bom_master):
        warnings.append(
            "BomMst 有 %d 行主物料编码重复，已按编码去重（%d → %d）—— "
            "通常是多个产品节点被回填了同一个 ERP 编码，建议核对产品行的编码。"
            % (len(bom_master) - len(_mst_uniq), len(bom_master), len(_mst_uniq)))
        bom_master = _mst_uniq
        stat["parents"] = len(bom_master)
    # ★★ 2026-11-06 核心修复：BomMst 必须覆盖**每一个**在 SubItem 里当父阶的物料。
    #   旧实现只给 product 出一行 BomMst，而 SubItem 里出现的是多层父阶
    #   （实测 B12217：父阶有 B12217-CP-15-Gcon / 049000001 / 026000005 / BJ003 共 4 个，
    #    BomMst 只有 1 行）→ ERP 找不到 049000001 等父阶的 BOM 头，
    #    整单报错「主物料不存在 / BOM 结构不完整」。这就是用户遇到的触发报错。
    #   顺序：product 在前，其余按 SubItem 首次出现顺序补（保持稳定，便于人工核对）。
    _mst_have = {str(r.get("fGoodsCode") or "") for r in bom_master}
    for r in subitems:
        pc = str(r.get("fGoodsCode") or "").strip()
        if pc and pc not in _mst_have:
            bom_master.append({"fGoodsCode": pc, "fMkDesc": ""})
            _mst_have.add(pc)
            stat["parents"] += 1

    # ★★ 2026-11-06 实测第二道闸：**没有子件的父阶不能进 BomMst**。
    #   ERP 报「(BJ003)部件或可建BOM的材料无制程,(BJ003)底层可做BOM的货品或部件无子件」。
    #   产生原因：某父阶的子件全被上提/穿透走了（或该层本来就没有可推的子件）。
    #   处理：把这类父阶从 BomMst 摘掉（连带 MrItem 也自然不生成），
    #        并记 warning 说明 —— 绝不硬造一条空 BOM 头骗过校验。
    _has_child = {str(r.get("fGoodsCode") or "").strip() for r in subitems}
    _kept, _dropped = [], []
    for mst in bom_master:
        pc = str(mst.get("fGoodsCode") or "").strip()
        if pc and pc not in _has_child:
            _dropped.append(pc)
            continue
        _kept.append(mst)
    if _dropped:
        bom_master = _kept
        stat["parents"] = len(bom_master)
        warnings.append("以下父阶没有任何可推的子件，已从 BomMst 摘除（ERP 要求"
                        "「可建BOM的货品必须有子件」）：%s" % "、".join(_dropped[:8]))

    # 缺工序制程代号的子件（能推出父/子编码，只是 fMrCode 空）
    no_mr = [r for r in subitems if not r["fMrCode"] and (r["_src"].get("procs") or [])]
    if no_mr:
        warnings.append("%d 个子件的工序在 ERP 制程基础资料里找不到对应 fMrCode（已留空，"
                        "BOM 父子结构不受影响）：%s"
                        % (len(no_mr), "、".join(sorted({r["_src"]["name"] for r in no_mr})[:6])))
    if not any(r["fMrCode"] for r in subitems) and subitems:
        warnings.append("所有子件的 fMrCode（制程代号）都为空 —— 本地工序未挂到制程基础资料。")

    # ★ MrItem：父阶挂的制程集合（用户口径 2026-11-06）
    # ★ 2026-12-04：MrItem 用**每个父阶自己的 process_routes**，不是全图制程集合。
    _parent_routes = {}
    for _n in _iter_nodes(product):
        if not isinstance(_n, dict):
            continue
        _pc = _node_code(_n)
        if not _pc:
            continue
        _mrs = [r[0] for r in _erp_route_for_nodes([_n]) if r and r[0]]
        if _mrs:
            _cur = _parent_routes.setdefault(_pc, [])
            for _mr in _mrs:
                if _mr not in _cur:
                    _cur.append(_mr)
    mritems = _mritem_rows(bom_master, drawing_key=drawing_key,
                           warnings=warnings, route=route,
                           parent_routes=_parent_routes)
    stat["mritems"] = len(mritems)

    return {"BomMst": bom_master, "SubItem": subitems, "MrItem": mritems,
            "route": route, "parent_routes": _parent_routes,
            "skipped": skipped, "stat": stat}


def _mritem_rows(bom_master, drawing_key="", warnings=None, route=None,
                 ledger_rows=None, parent_routes=None):
    """构造 MrItem：**该父阶自己的完整加工制程序列**（ERP 校验 BOR 的唯一依据）。

    ★ 2026-12-04（加工制程 / 投料制程拆分）：
      parent_routes = {父阶ERP码: [该父阶自己的加工制程码]}，由 BOM 树节点的
      `process_routes` 经 ERP 映射得到；子件的 `feed_route` 只写 SubItem.fMrCode，
      不再冒充父阶 MrItem 的制程。父阶没有自己的制程时不再拿全图首道兜底。
    """
    warnings = warnings if isinstance(warnings, list) else []
    feed, procs = _split_feed(list(route or []))
    strict_parent = parent_routes is not None
    chains = {}
    for r in (ledger_rows or []):
        g = str(r.get("fGoodsCode") or "").strip()
        m = str(r.get("fMrCode") or "").strip()
        if not (g and m):
            continue
        _c = chains.setdefault(g, [])
        if m not in _c:
            _c.append(m)
    if not chains:
        for _pc, _mrs in (parent_routes or {}).items():
            _pc = str(_pc or "").strip()
            _vals = [str(x).strip() for x in (_mrs or []) if str(x).strip()]
            if _pc and _vals:
                chains[_pc] = list(dict.fromkeys(_vals))
    if not chains and not feed and not strict_parent:
        if bom_master:
            warnings.append("该图没有可用的 ERP 制程映射 —— "
                            "MrItem（投料制程）为空，BOM 推送会被 ERP 拒绝。")
        return []
    if not chains and procs:
        warnings.append("BOM 只挂投料制程 %s（%s）；其余 %d 道加工制程归 BOR。"
                        % (feed[0], feed[2] or "投料", len(procs)))
    rows, _miss = [], 0
    for mst in (bom_master or []):
        pc = str(mst.get("fGoodsCode") or "").strip()
        if not pc:
            continue
        _chain = chains.get(pc) or []
        if not _chain:
            if strict_parent or not feed:
                _miss += 1
                continue
            _chain = [feed[0]]
            _miss += 1
        _n = len(_chain)
        for i, mr in enumerate(_chain):
            rows.append({
                "fGoodsCode": pc,
                "fSeqSNo": i + 1,
                "fMRCode": mr,
                "fMoveType": "2" if i == _n - 1 else "1",
                "fStkCode": "",
                "_src": {"is_last": i == _n - 1, "ledger": bool(chains.get(pc))},
            })
    if _miss:
        warnings.append(
            "%d 个父阶没有自己的加工制程（BOM 树 process_routes 为空），"
            "MrItem 已跳过；请先在规则/BOR 补父阶加工制程。" % _miss)
    return rows


def _align_subitem_mr(subitems, mritems):
    """SubItem.fMrCode 只收敛到**父阶 MrItem 已存在的制程**。

    ★ 2026-12-04：不再把全部子件强制改成父阶第一道 —— 每个子件有自己的
      feed_route，可以落在父阶不同的加工制程上。只有当前值不在父阶制程集合里
      （旧数据/没选投料）才回退第一道，并把 fPrcCode 清空。
    返回改动行数。
    """
    chains = {}
    for r in (mritems or []):
        g = str(r.get("fGoodsCode") or "").strip()
        m = str(r.get("fMRCode") or "").strip()
        if not (g and m):
            continue
        try:
            seq = int(r.get("fSeqSNo") or 1)
        except (TypeError, ValueError):
            seq = 1
        cur = chains.get(g)
        if cur is None:
            chains[g] = (seq, [m])
        else:
            cur[1].append(m)
            if seq < cur[0]:
                chains[g] = (seq, cur[1])
    n = 0
    for s in (subitems or []):
        hit = chains.get(str(s.get("fGoodsCode") or "").strip())
        if not hit:
            continue
        allowed, first = set(hit[1]), hit[1][0]
        cur = str(s.get("fMrCode") or "").strip()
        if cur in allowed:
            continue
        s["fMrCode"] = first
        s["fPrcCode"] = ""
        n += 1
    return n



def _bor_rows_by_parent(bom_master, mritems):
    """ERP 标准 BOR：**每个父阶只允许 1 条制程**（fWorkSNo 固定为 1）。

    ★ 2026-11-26 实测结论（不要再按“产品多工序”构造 BOR）：
      - 单行 BOR 任意制程都能成功；
      - 同一货品发 2 行（fWorkSNo=1、2…）必报「顺序号不连续」；
      - 同一货品只发 1 行，换另一个货品再发 1 行，两个货品都成功；
      - 根因是 ERP 的 BOM MrItem 里，每个父阶实际只保留第一条制程，
        BOR 第 2 行起找不到对应顺序号。
    所以 BOR 按 **BomMst 的每个父阶各 1 行** 构造，制程取该父阶 MrItem 的第一条
    （与 BOM 实际落库的 MrItem 顺序号 1 对齐）。
    """
    first_by_goods = {}
    for r in (mritems or []):
        pc = str(r.get("fGoodsCode") or "").strip()
        if not pc:
            continue
        try:
            seq = int(r.get("fSeqSNo") or 1)
        except (TypeError, ValueError):
            seq = 1
        cur = first_by_goods.get(pc)
        if cur is None or seq < cur[0]:
            first_by_goods[pc] = (seq, r)

    rows, skipped = [], []
    for mst in (bom_master or []):
        pc = str(mst.get("fGoodsCode") or "").strip()
        if not pc:
            continue
        hit = first_by_goods.get(pc)
        if not hit:
            skipped.append({"goods": pc, "reason": "该父阶没有 MrItem 制程"})
            continue
        mr = str(hit[1].get("fMRCode") or "").strip()
        prc = str(((hit[1].get("_src") or {}).get("proc_code")) or "").strip()
        if not mr or not prc:
            skipped.append({"goods": pc, "reason": "MrItem 缺 fMRCode/fPrcCode"})
            continue
        rows.append({
            "fGoodsCode": pc,
            "fMrCode": mr,
            "fWorkSNo": 1,          # ★ 每个父阶各自从 1 起，且只能有 1 行
            "fPrcCode": prc,
            "fMachiningTime": 0.0,
            "fMachiningUP": 0.0,
            "_src": {"seq": 0, "name": (mst.get("fMkDesc") or ""),
                     "proc_code": prc},
        })
    return rows, skipped


def _resp_ok(resp):
    """判数夫 action 响应的成败 —— **别只看 Succeed**。

    实测坑（2026-11-06）：接口不存在时 ERP 回
      {"Status":404,"Succeed":1,"ErrorMessage":"没有以下接口配置…"}
    Succeed=1 却完全没干活。所以三条同时成立才算成功：
      ① Succeed ∈ {1, true, ok, success}
      ② Status 不是 4xx/5xx
      ③ ErrorMessage 为空，或只是「执行成功」这类正面措辞
    返回 (ok: bool, 说明: str)。
    """
    if not isinstance(resp, dict):
        return False, "ERP 返回非 JSON 对象"
    succeed = resp.get("Succeed")
    status = resp.get("Status")
    err_msg = str(resp.get("ErrorMessage") or "").strip()
    _st = str(status).strip() if status is not None else ""
    status_bad = bool(_st) and (_st.startswith("4") or _st.startswith("5"))
    err_bad = bool(err_msg) and ("执行成功" not in err_msg) and ("成功" != err_msg)
    ok = (str(succeed).strip().lower() in ("1", "true", "ok", "success")
          and not status_bad and not err_bad)
    return ok, ("Succeed=%s, Status=%s, ErrorMessage=%s"
                % (succeed, status, err_msg or "(空)"))


def _coalesce_subitems(subitems):
    """**同 (父阶, 子件, 制程) 必须合并成 1 行** —— ERP 硬约束，不是选择。

    ★ 2026-12-04 实测（BTT1174 推 SFStdBOM）：
      ERP 回 `违反了 PRIMARY KEY 约束"PK_t_BOMD_BOMItem"`，重复键 =
      `(父货品ID, 子货品ID, 制程码)` —— `t_BOMD_BOMItem` 的主键就是这三列，
      同父同子同制程出现两行，整单 404，一条都进不去。

    ★ 与 2026-11-06 用户口径「不同部件落到同一材料档各占一行」的调和：
      用户真正要的是**不丢可追溯性**（哪个部件用了多少）。现在：
        · `fNetQty` 求和（父阶总额正确）；
        · 各来源部件名 × 用量写进 `fRemark`（ERP 行上直接看得见）；
        · `_src.dup_names` 仍给前端提示「这行由 N 个部件合并」。
      「各占一行」在 ERP 主键面前根本无法落库，只能这样表达。
    """
    if not subitems:
        return []
    out, merged = [], {}
    for r in subitems:
        pc = str(r.get("fGoodsCode") or "").strip()
        sc = str(r.get("fSubGoodsCode") or "").strip()
        if not pc or not sc:
            continue
        key = (pc, sc, str(r.get("fMrCode") or "").strip())
        hit = merged.get(key)
        if hit is None:
            merged[key] = r
            out.append(r)
            continue
        # 首次合并：保留行自身的来源也写进备注（否则只记了后来者）
        _hn = str((hit.get("_src") or {}).get("name") or "").strip()
        if _hn and not str(hit.get("fRemark") or "").strip():
            hit["fRemark"] = "%s×%s" % (_hn, hit.get("fNetQty") or 0)
        try:
            hit["fNetQty"] = float(hit.get("fNetQty") or 0) + float(r.get("fNetQty") or 0)
        except (TypeError, ValueError):
            pass
        _src = r.get("_src") or {}
        _nm = str(_src.get("name") or "").strip()
        if _nm:
            _piece = "%s×%s" % (_nm, r.get("fNetQty") or 0)
            _old = str(hit.get("fRemark") or "").strip()
            hit["fRemark"] = (_old + "；" + _piece if _old else _piece)[:500]
        _h = hit.get("_src")
        if isinstance(_h, dict):
            _h["dup_group"] = int(_h.get("dup_group") or 1) + 1
            _h.setdefault("dup_names", [])
            _h["dup_names"].append(_nm)
    return out


def _material_codes_in_bom(bom_master):
    """返回这批 BOM 母件里「在 ERP 材料库存在」的编码集合。

    ★ 2026-12-04：ERP `SFStdBOM` 只允许产品/部件作父阶，材料档(fGoodsType=2)作母件报
      `BKJ_BOM_HPCS_BOM_JGSB(码,)`「数据验证异常」，整批推送全失败。材料库里查得到 =
      材料档；查不到（或查询本身失败）一律当作可推，宁可少剔不误杀。
    """
    codes = [str(r.get("fGoodsCode") or "").strip() for r in (bom_master or [])]
    codes = [c for c in codes if c]
    if not codes:
        return set()
    try:
        from common import sfapi_client as _sf_m
        from common import master_crud as _mc_m
        _rcfg = _mc_m.api_cfg("material", extra_inherit=("username",)) or {}
    except Exception:                                                  # noqa: BLE001
        return set()
    hit = set()
    for i in range(0, len(codes), 30):
        part = codes[i:i + 30]
        _in = ",".join("'%s'" % c.replace("'", "''") for c in part)
        try:
            r = _sf_m.get_form_inter_data(
                form_code="BOM005_FrmRM", inter_code="BOM005_RMMst",
                return_fields="fGoodsCode", oth_where="a.fGoodsCode IN (%s)" % _in,
                cfg=_rcfg or None, include_raw=False)
        except Exception:                                              # noqa: BLE001
            return set()
        if not r.get("ok"):
            return set()
        for x in (r.get("rows") or []):
            c = str(x.get("fgoodscode") or "").strip()
            if c:
                hit.add(c)
    return hit


def _bom_payload(bom_master, subitems, mritems=None):
    """标准 BOM payload。

    ★ 2026-11-06：改为接收 bom_master 列表（可能多张 BOM —— 多产品图纸 /
      每个有编码的层级各一张），不再写死单行主物料。
    ★ 2026-11-06：补 MrItem（父阶挂的制程集合），此前恒为空数组。
    ★ 2026-11-06：SubItem 按 (父,子) 聚合 —— 见 `_coalesce_subitems`。
    """
    subitems = _coalesce_subitems(subitems)
    now = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    payload = {
        "DataId": str(_uuid.uuid4()),
        "SyncData": now,
        "Datas": {
            "BomMst": [{k: v for k, v in r.items() if not k.startswith("_")}
                       for r in (bom_master or [])],
            "SubItem": [{k: v for k, v in r.items() if not k.startswith("_")}
                        for r in subitems],
            "MrItem": [{k: v for k, v in r.items() if not k.startswith("_")}
                       for r in (mritems or [])],
        },
    }
    return payload


def _bor_payload(product_code, bor_rows):
    """标准 BOR payload。"""
    now = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    payload = {
        "DataId": str(_uuid.uuid4()),
        "SyncData": now,
        "Datas": [{k: v for k, v in r.items() if not k.startswith("_")}
                  for r in bor_rows],
    }
    return payload


# ---------------------------------------------------------------- 推送入口
def _check_code_name_pairs(rows, key=""):
    """检查 bom_tree 快照里「编码 ↔ 名称」是否自相矛盾，返回被判定为脏绑定的编码集合。

    ★ 背景（2026-11-06）：`bom_tree.erp_code` 是**历史写入值**，曾出现过整片错误回填，
      实测 M25x25-框架图 的产品行存 `260402772-2-102`，而 ERP 里该码的商品名是
      「二层次卧床头柜」—— 根本不是这张图的产品（本图产品码应为 `M25x25-250-Model`）。
      这类脏绑定如果被机械装配，BOM 会安静地挂到别人的主物料上，比报错危险得多。

    判据（只判**能判死**的，宁放过不误杀）：
      · 编码在 `erp_goods_info` 里查不到 → **不判**（可能 ERP 还没建档，属正常中间态）；
      · 查得到 → 比名字：树节点名与 ERP 商品名互相包含即视为一致（树名常带图号后缀，
        如「承重柱(CH-ZD-01)」vs ERP「承重柱」）；都不包含 → 判脏。
    """
    _pairs = []
    for r in rows:
        _cd = str(r.get("erp_code") or "").strip()
        _nm = str(r.get("name") or "").strip()
        if _cd and _nm:
            _pairs.append((_cd, _nm))
    if not _pairs:
        return set()
    _codes = sorted({c for c, _ in _pairs})
    try:
        _good = _erp_goods_names(_codes)
    except Exception:                                            # noqa: BLE001
        return set()                   # 库读不到 → 一律不判脏（绝不因本地缺数据改结构）

    def _norm(s):
        """去掉括号后缀/空白，只留主名，便于「承重柱(CH-ZD-01)」↔「承重柱」互认。"""
        s = str(s or "").strip()
        for _ch in ("(", "（"):
            if _ch in s:
                s = s.split(_ch)[0]
        return s.replace(" ", "").replace("\u3000", "").strip().lower()

    bad = set()
    for cd, nm in _pairs:
        erp_name = _good.get(cd)
        if not erp_name:
            continue                   # 查不到 → 不判
        a, b = _norm(nm), _norm(erp_name)
        if not a or not b:
            continue
        if a in b or b in a:
            continue                   # 互相包含 → 一致
        bad.add(cd)
    return bad


def _erp_goods_codes_exist(codes):
    """返回在 `erp_goods_info` 里真实存在的编码集合（批量，分片 500）。

    读库失败直接抛异常 —— 调用方据此决定「不过滤」（见 `_filter_real_codes`），
    绝不把本地读不到当成「编码是假的」。
    """
    _cl = sorted({str(c or "").strip() for c in (codes or []) if str(c or "").strip()})
    if not _cl:
        return set()
    from sqlalchemy import text as _sql_text
    from common.db_common import engine as _engine
    out = set()
    with _engine().connect() as conn:
        for i in range(0, len(_cl), 500):
            chunk = _cl[i:i + 500]
            ph = ",".join(":r%d" % j for j in range(len(chunk)))
            params = {"r%d" % j: v for j, v in enumerate(chunk)}
            for r in conn.execute(_sql_text(
                    "SELECT fGoodsCode FROM erp_goods_info "
                    "WHERE fGoodsCode IN (%s)" % ph), params):
                out.add(str(r[0] or "").strip())
    return out


def _erp_goods_names(codes):
    """返回 {编码: ERP 商品名}（只含查得到的）。读库失败抛异常。"""
    _cl = sorted({str(c or "").strip() for c in (codes or []) if str(c or "").strip()})
    if not _cl:
        return {}
    from sqlalchemy import text as _sql_text
    from common.db_common import engine as _engine
    out = {}
    with _engine().connect() as conn:
        for i in range(0, len(_cl), 500):
            chunk = _cl[i:i + 500]
            ph = ",".join(":g%d" % j for j in range(len(chunk)))
            params = {"g%d" % j: v for j, v in enumerate(chunk)}
            for r in conn.execute(_sql_text(
                    "SELECT fGoodsCode, fGoodsName FROM erp_goods_info "
                    "WHERE fGoodsCode IN (%s)" % ph), params):
                out[str(r[0] or "").strip()] = str(r[1] or "").strip()
    return out


def _filter_real_codes(subitems):
    """只保留「父阶 + 子阶编码在 ERP 货品表里都真实存在」的父子关系。

    ★ 为什么必须过滤（2026-11-06 实测）：`bom_tree` 快照里的 erp_code 有相当一部分是
      「本地取号 → 等 ERP 建档」的中间态号（0200xxxx 系列）。实测 6 张图的快照配对里，
      **0 条**的父子两侧编码都能在 `erp_goods_info` 查到；而现场建树的配对是 100% 查得到。
      把快照当基线推上去 = 让 ERP 给不存在的货品建 BOM，必然整单失败。

    读不到货品表时**不过滤**（返回原列表）—— 本地缺数据不代表编码是假的，
    交给 ERP 自己报错，别在本系统里静默删行。
    """
    if not subitems:
        return []
    _codes = set()
    for r in subitems:
        for _k in ("fGoodsCode", "fSubGoodsCode"):
            _c = str(r.get(_k) or "").strip()
            if _c:
                _codes.add(_c)
    if not _codes:
        return []
    try:
        _real = _erp_goods_codes_exist(_codes)
    except Exception:                                            # noqa: BLE001
        return list(subitems)
    out = []
    for r in subitems:
        _p = str(r.get("fGoodsCode") or "").strip()
        _c = str(r.get("fSubGoodsCode") or "").strip()
        if _p in _real and _c in _real:
            out.append(r)
    return out


def _subitems_from_db(key, warnings):
    """从 bom_tree 表**按层级号 level_path** 还原 SubItem 父子关系。

    ★★ 2026-11-06 用户口径（本次真因，原话「不是用图号，而是它本身就有层级」）：
      父阶**不该靠 parent_erp_code 这一列**去猜 —— 那一列是「落库那一刻父节点恰好
      有编码才写得进」的派生物，覆盖率天然不全（实测 001-1 (1) 37/39、
      M25x25 只有 20/36）；也不能靠图号/名称匹配（同名部件在 LEG1、LEG2 下是
      不同编码，比名字必错）。

      真正的层级事实是 `level_path`（"1" / "1.1" / "1.1.1"，由
      `_assign_level_path` 按树结构打号，每图内唯一、天然带父子信息）：
        · 父阶 level_path = 自己 level_path 去掉最后一段（"1.1.1" → "1.1"）；
        · 拿这个父路径回本图查同 level_path 的行，它的 erp_code 才是父阶编码。
      验证：001-1 (1) 37 条可推出、与库里的 parent_erp_code 100% 一致、0 冲突；
      M25x25 20 条同样 0 冲突 —— 说明这不是"另一种猜法"，而是同一事实的完整版。

    仍保留 parent_erp_code 作为**兜底**：万一老数据的 level_path 缺失/断号，
    退回用它（有就比没有强）。两条都取不到的父子关系本来就不该推。

    工序行（node_type='process'）不参与 —— 它不是 BOM 结构节点，也没有层级号。
    """
    try:
        from common.master_crud import engine as _eng
        from sqlalchemy import text as _txt
        with _eng().connect() as c:
            rows = c.execute(_txt(
                "SELECT seq, id, parent_id, level_path, erp_code, parent_erp_code, "
                "       name, qty, usage, node_type, goods_type "
                "FROM bom_tree WHERE pdf_name=:k "
                "AND ISNULL(node_type,'')<>'process' "
                "ORDER BY seq"
            ), {"k": key}).mappings().all()
    except Exception:
        return []
    if not rows:
        return []

    # level_path → 本行 erp_code（本图内唯一定位"某个结构节点的编码"）
    # ★ 占位脏值（'0' 等）不能进映射，否则会被当成父/子编码推给 ERP
    _by_path = {}
    for r in rows:
        _lp = str(r.get("level_path") or "").strip()
        _cd = str(r.get("erp_code") or "").strip()
        if _lp and _cd and not _is_placeholder_code(_cd):
            _by_path.setdefault(_lp, _cd)

    # ★ 2026-11-06：`bom_tree.parent_id`（本图父行 id）→ 本行父阶编码。
    #   这是用户口径「fid 为父阶 id 来搭建上下级」的落地数据；写入端在
    #   `biz_bom_sheet_export._backfill_parent_id`（按 level_path 回填，口径同源）。
    #   ★ 它可以**指到没编码的父行**（空码的 assembly 很常见）—— 那种情况父阶编码
    #     仍是空的，要继续往上找到最近有码的祖先，所以这里存成「按 id 跳一层」的映射，
    #     由 _parent_code_by_id 沿链上溯，而不是直接当最终父阶编码用。
    _code_by_id, _pid_by_id = {}, {}
    for r in rows:
        try:
            _rid = int(r.get("id"))
        except (TypeError, ValueError):
            continue
        _cd = str(r.get("erp_code") or "").strip()
        if _cd and not _is_placeholder_code(_cd):
            _code_by_id[_rid] = _cd
        try:
            _pid = int(r.get("parent_id"))
        except (TypeError, ValueError):
            _pid = None
        if _pid is not None:
            _pid_by_id[_rid] = _pid

    def _parent_code_by_id(_rid, _limit=32):
        """沿 parent_id 链上溯，返回最近一个有编码的祖先编码（到顶返回 ""）。"""
        _seen = set()
        _cur = _pid_by_id.get(_rid)
        while _cur is not None and len(_seen) < _limit:
            if _cur in _seen:          # 环（理论上不会有，防御）
                return ""
            _seen.add(_cur)
            _cd = _code_by_id.get(_cur)
            if _cd:
                return _cd
            _cur = _pid_by_id.get(_cur)
        return ""

    # ★★ 项目根节点（node_type='project'）**不是货品**，绝不能当 BOM 父阶。
    #   它的 erp_code 往往是随手编的（实测 M25x25 / A项目图纸 的项目根都是 "A"），
    #   按层级号机械推父阶时，"1.1"（产品）的父就是 "1"（项目）→ 会推出
    #   「A → 260402772-2-102」这种关系，ERP 会去给项目"建 BOM 头"，
    #   必然报主物料无效。产品本来就该是各张 BOM 的顶层，没有父阶。
    _project_codes = {str(r.get("erp_code") or "").strip()
                      for r in rows if str(r.get("node_type") or "") == "project"}
    _project_codes = {c for c in _project_codes if c and not _is_placeholder_code(c)}

    # ★★ 名称一致性闸门（2026-11-06，用户口径「不是用图号，而是它本身就有层级」的延伸）：
    #   bom_tree 里的 erp_code 是历史写入值，可能被错误回填过。实测 M25x25-框架图：
    #   产品行存的是 `260402772-2-102`，而 ERP 里这个码的名字是「二层次卧床头柜」——
    #   完全不是这张图的产品（本图产品在 ERP 里叫「M25X25框架图-250」，码是
    #   `M25x25-250-Model`）。按层级号机械装配就会把 BOM 挂到**别人的产品**上，
    #   ERP 侧表现为「推上去了但整张 BOM 挂错主物料」，比报错更危险（静默错）。
    #   判据：编码在 erp_goods_info 里查得到、且它的商品名与本行 name 明显对不上
    #   → 判为脏绑定，**这一行的码不参与装配**（该行退回「缺编码」，让人重新取号）。
    #   名字对不上的判定要宽松（树节点名常带图号后缀「承重柱(CH-ZD-01)」，
    #   ERP 名只有「承重柱」）→ 用「互相包含」而不是相等。
    _name_mismatch = _check_code_name_pairs(rows, key)

    subitems = []
    _via_lp = _via_col = _via_pid_n = _dropped_proj = _dropped_dirty = 0
    for r in rows:
        if str(r.get("node_type") or "") == "project":
            continue                      # 项目行本身不发
        child_code = str(r.get("erp_code") or "").strip()
        if not child_code or _is_placeholder_code(child_code):
            continue                      # 子件自己没编码（或是占位脏值）→ 这条关系推不了
        # ★ 材料行（goods_type=2）跳过名字检查：树节点叫"Q235（外购）"，
        #   ERP 里 037000002 可能叫"冷板/钢板"，名字对不上但编码是对的
        if child_code in _name_mismatch and int(r.get("goods_type") or 0) != 2:
            _dropped_dirty += 1
            continue                      # 脏绑定（编码存在但名字对不上）→ 不参与装配
        # ① parent_id 链（用户口径「fid 为父阶 id 来搭建上下级」的显式数据，
        #    能跨过「中间层没编码」直连最近有码的祖先，比逐层比 level_path 更直接）
        parent_code = ""
        _via_pid = False
        try:
            _rid = int(r.get("id"))
        except (TypeError, ValueError):
            _rid = None
        if _rid is not None and _rid in _pid_by_id:
            parent_code = _parent_code_by_id(_rid)
            if parent_code:
                _via_pid = True
        # ② 按层级号推出父路径 → 查父阶编码（parent_id 缺失时的主力，
        #    也是回填 parent_id 的口径来源，两者结果应当一致）
        _lp = str(r.get("level_path") or "").strip()
        if not parent_code and _lp and "." in _lp:
            parent_code = _by_path.get(_lp.rsplit(".", 1)[0], "")
            if parent_code:
                _via_lp += 1
        # ③ 层级号取不到（老数据/断号）→ 退回落库时写下的 parent_erp_code
        if not parent_code:
            parent_code = str(r.get("parent_erp_code") or "").strip()
            if _is_placeholder_code(parent_code):    # 占位脏值当没有
                parent_code = ""
            if parent_code:
                _via_col += 1
        if _via_pid:
            _via_pid_n += 1
        if not parent_code:
            continue
        if parent_code in _project_codes:
            # 父阶是项目根 → 这个节点是顶层产品，自己就是 BOM 头，没有父阶
            _dropped_proj += 1
            continue
        # 材料行做 M- 归一（只材料行，见 _is_material_row 的说明）
        try:
            _gt = int(r.get("goods_type") or 0)
        except (TypeError, ValueError):
            _gt = 0
        sub_c = _erp_code(child_code) if _gt == 2 else child_code
        # fNetQty 取装配件数 qty，**不能**用 usage（那是材料消耗量 m/kg/㎡）
        _qv = r.get("qty")
        if _qv is None:
            _qv = r.get("usage")
        qty = _qv if _qv is not None else 1
        subitems.append({
            "fGoodsCode": parent_code,
            "fSubGoodsCode": sub_c,
            "fNetQty": float(qty or 1),
            "fMrCode": "",
            "_via": ("parent_id" if _via_pid else
                     ("level_path" if _lp and "." in _lp and parent_code
                      else "parent_erp_code")),
        })
    if warnings is not None and subitems:
        if _via_col:
            warnings.append(
                "bom_tree 快照里有 %d 条父子关系是靠 parent_erp_code 列兜的"
                "（%d 条按 parent_id 显式父指针还原、%d 条按 level_path 层级号还原）"
                "—— 层级号缺失的行建议重存一次 BOM 树。"
                % (_via_col, _via_pid_n, _via_lp))
        if _dropped_dirty:
            warnings.append(
                "bom_tree 快照里有 %d 行的 ERP 编码与商品名对不上（编码存在但属于别的货品），"
                "这些行的绑定已作废、不参与本次装配 —— 请在复核页重新确认编码。"
                % _dropped_dirty)
    return subitems


def push_std_bom(key, dry_run=True):
    """向数夫推送「标准 BOM」。

    返回
    ----
    {
      "ok":           bool,   # 整体是否成功（dry_run 时看 payload 能否构造；apply 时看 ERP Succeed=1）
      "msg":          str,    # 失败/警告摘要
      "dry_run":      bool,
      "product_code": str,    # 主物料 ERP 编码（取 product 节点，不是文件根）
      "bom_count":    int,    # BomMst 行数（多产品/多层时 >1）
      "sub_count":    int,    # SubItem 行数
      "skipped":      [..],   # 被跳过的行（缺 erp_material_code 的父/子阶）
      "warnings":     [..],   # 警告（fMrCode 缺失/多义、中间层穿透…）
      "payload":      dict,   # 实际将发送的 JSON（dry_run 时用于展示）
      "erp_response": dict,   # ERP 原始响应（apply 时填）
      "sent":         int,    # SubItem 实际发送行数（apply 时）
      "mr_stat":      dict,   # fMrCode 命中统计 {with_mr, without_mr}
    }
    """
    cfg = _erp_cfg()
    cfg_err = _cfg_check(cfg)
    if cfg_err:
        return {"ok": False, "msg": cfg_err, "dry_run": dry_run}

    tree = _load_tree(key)
    if not tree.get("ok"):
        return {"ok": False, "msg": tree.get("msg") or "读取 BOM 树失败",
                "dry_run": dry_run}

    product = tree["product"]
    product_code = _product_goods_code(product)
    if not product_code:
        _coded, _missing = _product_code_report(product)
        if _missing:
            _hint = ("该图纸有 %d 个产品节点、%d 个缺 ERP 编码，缺号的是：%s。"
                     "请先在 ERP 复核页对**这几个产品**跑「ERP 补齐写入」取号。"
                     % (len(_missing) + len(_coded), len(_missing),
                        "、".join(_missing[:6]) + ("等" if len(_missing) > 6 else "")))
        else:
            _hint = ("该图纸没有任何 product 节点（可能只有外购成品/部件），"
                     "ERP 标准 BOM 需要一个主物料，请先确认图纸结构。")
        return {"ok": False,
                "msg": ("产品行缺 erp_material_code —— 无法推送 BOM "
                        "（主物料 ERP 编码是 fGoodsCode 必填项）。" + _hint),
                "missing_products": _missing, "coded_products": _coded,
                "dry_run": dry_run}

    warnings = []
    # ★ 多产品图纸「部分有号」必须点名，否则静默只推有号的几张，用户以为全推了。
    #   实测 A项目图纸 - V4/V5 各 8 个 product、只有 4 个有号。
    _coded_p, _missing_p = _product_code_report(product)
    if _missing_p and _coded_p:
        warnings.append(
            "多产品图纸：%d 个产品有 ERP 编码（%s），另有 %d 个**缺号未推**（%s）—— "
            "缺号的请先在 ERP 复核页取号后重推，否则这几张 BOM 会缺。"
            % (len(_coded_p), "、".join(n for n, _ in _coded_p[:4])
               + ("等" if len(_coded_p) > 4 else ""),
               len(_missing_p),
               "、".join(_missing_p[:6]) + ("等" if len(_missing_p) > 6 else "")))

    # 先用原来的逻辑构建 BomMst/MrItem/SubItem
    built = _bom_parents(product, drawing_key=key, warnings=warnings)
    bom_master = built["BomMst"]
    mritems = built.get("MrItem") or []
    route = built.get("route") or []
    skipped = built["skipped"]
    # ★★ 2026-11-06 合并口径的最终版（用户原话「不是用图号，而是它本身就有层级」）：
    #
    #   两个数据源各有各的事实，不能谁盖谁：
    #     ① 现场建树（_bom_parents）= **基线**。它按当前解析数据实时 DFS 算，
    #        有真正的层级（父子关系来自树结构本身），编码来自 parts/绑定回填。
    #        实测它的编码在 erp_goods_info 里 100% 查得到（001-2/M25x25/A项目图纸/
    #        B12217/无锡柜单 全是 100%）。
    #     ② bom_tree 快照（_subitems_from_db）= **补充**。它的编码常是本地取号写的
    #        「待建档」号（0200xxxx 系列），实测配对里 **0 条**两侧编码都真实存在；
    #        直接用它当基线 = 把 BOM 建在 ERP 里根本不存在的货品上，比报错更糟。
    #
    #   所以：**树源为基线，DB 只补它没有的、且两侧编码都真实存在的**关系。
    #   （原先反向：DB 为基线、树源补充 —— 那会把 0200xxxx 脏号推上去。）
    subitems = list(built["SubItem"])
    _db_rows = _subitems_from_db(key, warnings)
    if _db_rows:
        _db_ok = _filter_real_codes(_db_rows)
        _base_pairs = {(str(r.get("fGoodsCode") or "").strip(),
                        str(r.get("fSubGoodsCode") or "").strip())
                       for r in subitems}
        _added = 0
        for r in _db_ok:
            kp = (str(r.get("fGoodsCode") or "").strip(),
                  str(r.get("fSubGoodsCode") or "").strip())
            if kp not in _base_pairs:
                subitems.append(r)     # 快照里有、树源没算出来的关系 → 补上
                _base_pairs.add(kp)
                _added += 1
        if len(_db_ok) != len(_db_rows):
            warnings.append(
                "bom_tree 快照里 %d 条父子关系被忽略（编码在 ERP 货品表里查不到，"
                "多为本地取号后尚未建档的号）—— 建档后重新推送即可补上。"
                % (len(_db_rows) - len(_db_ok)))
        if _added:
            warnings.append("已从 bom_tree 快照补入 %d 条你手工确认过的父子关系。" % _added)
        # BomMst/MrItem 必须跟着合并后的 SubItem 重新对齐：
        #   SubItem 里当父阶的必须有 BOM 头；BomMst 里没有子件的父阶必须摘除。
        _mst_have = {str(r.get("fGoodsCode") or "") for r in bom_master}
        for r in subitems:
            pc = str(r.get("fGoodsCode") or "").strip()
            if pc and pc not in _mst_have:
                bom_master.append({"fGoodsCode": pc, "fMkDesc": ""})
                _mst_have.add(pc)
        _has_child = {str(r.get("fGoodsCode") or "").strip() for r in subitems}
        _kept = [m for m in bom_master
                 if str(m.get("fGoodsCode") or "").strip() in _has_child]
        if len(_kept) != len(bom_master):
            _dropped = [str(m.get("fGoodsCode") or "") for m in bom_master
                        if str(m.get("fGoodsCode") or "").strip() not in _has_child]
            warnings.append("以下父阶没有任何可推的子件，已从 BomMst 摘除（ERP 要求"
                            "「可建BOM的货品必须有子件」）：%s" % "、".join(_dropped[:8]))
        bom_master = _kept
        # MrItem 必须按新的 BomMst 重算（旧的是按合并前的 BomMst 算的）
        mritems = _mritem_rows(bom_master, drawing_key=key,
                               warnings=warnings, route=route,
                               parent_routes=built.get("parent_routes"))
        # 快照那批行的 fMrCode 恒为空（bom_tree 没有制程列）→ 用树源补，
        # 否则本来填好的 fMrCode 会被冲成 0。
        _mr_fill = {}
        for r in built["SubItem"]:
            _k2 = (str(r.get("fGoodsCode") or "").strip(),
                   str(r.get("fSubGoodsCode") or "").strip())
            if r.get("fMrCode"):
                _mr_fill.setdefault(_k2, r)
        _filled = 0
        for r in subitems:
            if not r.get("fMrCode"):
                _k2 = (str(r.get("fGoodsCode") or "").strip(),
                       str(r.get("fSubGoodsCode") or "").strip())
                _src = _mr_fill.get(_k2)
                if _src:
                    r["fMrCode"] = _src.get("fMrCode") or ""
                    r["fPrcCode"] = _src.get("fPrcCode") or ""
                    _filled += 1
        if _filled:
            warnings.append("已从当前工艺路线补全 %d 条子件的 fMrCode（bom_tree 快照不含制程）。"
                            % _filled)
    if not subitems:
        # ★ 2026-11-06 修「交互很差」：旧文案只说「N 个中间层节点缺 ERP 编码」，
        #   用户完全不知道该给谁取号、也不知道这些节点是不是真有编码。
        #   现在按「最该补号的那一层」点名 —— assembly/部件层缺号才是真缺口
        #   （取号后子件就能挂上）；材料叶子缺号不影响父子结构（它只是没建材料主档）。
        _asm_missing = [s for s in skipped
                        if s.get("node_type") in ("assembly", "part")
                        and (s.get("kids") or 0) > 0]
        _leaf_missing = [s for s in skipped if s not in _asm_missing]
        _parts = []
        if _asm_missing:
            _parts.append(
                "%d 个有子件的中间层缺 ERP 编码：%s —— 给它们取号后，下层子件才能挂上"
                % (len(_asm_missing),
                   "、".join(x.get("name") or "(未命名)" for x in _asm_missing[:6])
                   + ("等" if len(_asm_missing) > 6 else "")))
        if _leaf_missing:
            _parts.append(
                "%d 个无子件的叶子行缺编码：%s —— 只影响材料主档，不影响父子结构"
                % (len(_leaf_missing),
                   "、".join(x.get("name") or "(未命名)" for x in _leaf_missing[:4])
                   + ("等" if len(_leaf_missing) > 4 else "")))
        return {"ok": False,
                "msg": ("没有可推送的父子关系 —— " + "；".join(_parts)
                        if _parts else "没有可推送的父子关系 —— BOM 树里没有可用的父/子编码对。"),
                "dry_run": dry_run, "skipped": skipped, "warnings": warnings,
                "missing_parents": [x.get("name") for x in _asm_missing]}

    # ★★ 2026-11-06 用户口径：**不同部件落到同一材料档，各占一行投料是正常的**，
    #   不做合并（合并会丢「哪个部件用多少」，行数也跟树里对不上）。
    #   这里只清理残缺行（父/子编码为空），并把「同料不同件」的组标注出来供核对。
    _raw_n = len(subitems)
    subitems = _coalesce_subitems(subitems)
    _dup_groups = sum(1 for r in subitems if (r.get("_src") or {}).get("dup_group"))
    if _dup_groups:
        warnings.append(
            "有 %d 行是「同一父阶 + 同一子件 + 同一制程、来自不同部件」的投料 —— "
            "已按 ERP 主键 (父,子,制程) 合并：数量求和，来源部件名×用量记入 fRemark。"
            % _dup_groups)
    if len(subitems) != _raw_n:
        warnings.append(
            "报文行数 %d → %d（同父同子同制程合并 / 父或子编码为空剔除）。"
            % (_raw_n, len(subitems)))

    # ★ 2026-12-04：MrItem 必须与 BOR 台账同源，否则 SFStdBOR 必报
    #   「货品[X]制程BLN06 以下制程不存在于BOM的生产制程中」（BOM 只挂 BLN01 时实测）。
    #   台账有数据 → 按台账给每个父阶列全制程序列；没有 → 保留上面算好的投料单行。
    try:
        _ledger = _bor_rows_from_ledger(key)
    except Exception:                                                  # noqa: BLE001
        _ledger = []
    if _ledger:
        mritems = _mritem_rows(bom_master, drawing_key=key, warnings=warnings,
                               route=route, ledger_rows=_ledger)
        _n_align = _align_subitem_mr(subitems, mritems)
        warnings.append(
            "MrItem 与 BOR 台账同源：%d 个父阶、%d 道制程%s。"
            % (len({r.get("fGoodsCode") for r in mritems}), len(mritems),
               "，已对齐 %d 条子件的投入制程" % _n_align if _n_align else ""))

    if not mritems:
        return {"ok": False,
                "msg": ("没有可用的 ERP 制程映射 —— 已阻止推送，避免把本地旧制程码"
                        "（BLN15…/xz001）写进 ERP。请确认 ERP 制程基础资料可访问后重试。"),
                "dry_run": dry_run, "skipped": skipped, "warnings": warnings,
                "payload": _bom_payload(bom_master, subitems, [])}

    with_mr = sum(1 for r in subitems if r.get("fMrCode"))
    no_mr = len(subitems) - with_mr
    if no_mr:
        warnings.append("fMrCode 覆盖 %d/%d：%d 个子件未挂到制程基础资料。"
                        % (with_mr, len(subitems), no_mr))
    if len(skipped) > 20:
        warnings.append("另有 %d 个中间层节点缺编码被穿透（详见 skipped）。" % len(skipped))

    # ★ 2026-12-04（ERP 实报 `SP:Sp_BOM011_BOMCheck Line:67 最大递归 100`）：装配体节点
    #   与它的子件复用了同一个货品码（历史 autocode 绑定，如「床板橫管」装配体 BTT1174-14
    #   和叶子 BTT1174-14-1 都绑 BLNBJ420），BOM 里就成了「自己是自己的子件」→ ERP
    #   递归展开死循环，整批推送被 SP 终止。自引用行剔除，因此没有子件的母件从 BomMst
    #   摘掉（子件上提到上层，与「装配体只是分组、不独立建货品」的口径一致）。
    _sr_idx = [i for i, r in enumerate(subitems)
               if str(r.get("fGoodsCode") or "").strip()
               and str(r.get("fGoodsCode") or "").strip() == str(r.get("fSubGoodsCode") or "").strip()]
    if _sr_idx:
        _sr_codes = sorted({str(subitems[i].get("fGoodsCode")).strip() for i in _sr_idx})
        subitems = [r for i, r in enumerate(subitems) if i not in set(_sr_idx)]
        _still = {str(r.get("fGoodsCode") or "").strip() for r in subitems}
        _gone = [str(m.get("fGoodsCode") or "") for m in bom_master
                 if str(m.get("fGoodsCode") or "").strip() not in _still]
        bom_master = [m for m in bom_master if str(m.get("fGoodsCode") or "").strip() in _still]
        mritems = [m for m in mritems if str(m.get("fGoodsCode") or "").strip() in _still]
        warnings.append(
            "⚠ %d 个货品把自己当子件（装配体与子件同码，历史绑定）：%s —— 已剔除自引用行%s"
            % (len(_sr_codes), "、".join(_sr_codes[:8]),
               ("，其中 %d 个父阶因此没有子件已从 BomMst 摘除" % len(_gone)) if _gone else ""))
        if not bom_master or not subitems:
            return {"ok": False,
                    "msg": "剔除自引用后已没有可推的 BOM 行 —— 请检查装配体与子件是否共用货品码。",
                    "dry_run": dry_run, "skipped": skipped, "warnings": warnings,
                    "payload": _bom_payload(bom_master, subitems, [])}

    # ★ 2026-12-04（实报 `BKJ_BOM_HPCS_BOM_JGSB(020000023,)`）：ERP 不允许**材料档
    #   (fGoodsType=2) 作 BOM 母件**，报文里带上去直接 404「数据验证异常」。
    #   本地「鐵綫 → 待补充物料」这类材料派生材料的链，会在 BomMst 里挂出一个材料母件。
    #   这里按 ERP 材料库核对母件，整条（BomMst / SubItem / MrItem）剔出去并如实告警 ——
    #   不剔的话整批 94 行全部推送失败，一条都进不去。
    _mat_parents = _material_codes_in_bom(bom_master)
    if _mat_parents:
        _before = (len(bom_master), len(subitems), len(mritems))
        bom_master = [m for m in bom_master
                      if str(m.get("fGoodsCode") or "").strip() not in _mat_parents]
        subitems = [r for r in subitems
                    if str(r.get("fGoodsCode") or "").strip() not in _mat_parents]
        mritems = [m for m in mritems
                   if str(m.get("fGoodsCode") or "").strip() not in _mat_parents]
        warnings.append(
            "⚠ %d 个材料档不能作 BOM 母件，已整条剔除（ERP 只允许产品/部件作父阶）：%s"
            "；报文 %s → %s"
            % (len(_mat_parents), "、".join(sorted(_mat_parents)[:8]),
               "/".join(str(x) for x in _before),
               "/".join(str(x) for x in (len(bom_master), len(subitems), len(mritems)))))
        if not bom_master or not subitems:
            return {"ok": False,
                    "msg": "剔除材料母件后已没有可推的 BOM 行 —— 请检查派生材料链（材料不应再有下阶）。",
                    "dry_run": dry_run, "skipped": skipped, "warnings": warnings,
                    "payload": _bom_payload(bom_master, subitems, [])}

    payload = _bom_payload(bom_master, subitems, mritems)
    out = {
        "ok": True,
        "msg": "",
        "dry_run": bool(dry_run),
        "product_code": product_code,
        "bom_count": len(bom_master),
        "sub_count": len(subitems),
        "mr_count": len(mritems),
        "skipped": skipped,
        "warnings": warnings,
        "payload": payload,
        "erp_response": None,
        "sent": len(subitems),
        "mr_stat": {"with_mr": with_mr, "without_mr": no_mr},
    }

    if dry_run:
        out["msg"] = ("dry-run：将向 SFStdBOM 推送 %d 个主物料（BomMst）"
                      " + %d 条父子关系（SubItem，fMrCode 已填 %d 条）"
                      " + %d 条父阶制程（MrItem）。未发送到 ERP。"
                      % (len(bom_master), len(subitems), with_mr, len(mritems)))
        return out

    # —— 真正推送 ——
    try:
        from common import sfapi_client as sf
    except Exception as e:                                            # noqa: BLE001
        out.update(ok=False, msg="sfapi 客户端不可用：%s" % e)
        return out

    try:
        resp = sf.post_json(payload, path=cfg.get("path") or _BOM_PATH, cfg=cfg)
    except Exception as e:                                            # noqa: BLE001
        out.update(ok=False, msg="推送 SFStdBOM 失败：%s" % e)
        return out

    out["erp_response"] = resp
    ok, detail = _resp_ok(resp)
    out["ok"] = ok
    if ok:
        out["msg"] = ("✅ 推送 SFStdBOM 成功：%d 个主物料 + %d 条父子关系（%s）"
                      % (len(bom_master), len(subitems), detail))
    else:
        out["msg"] = "❌ 推送 SFStdBOM 失败：%s" % detail
    return out


def _bor_rows_from_ledger(key):
    """BOR 台账 → ERP BOR 行（**每道工序 1 行**，fWorkSNo 在货品内从 1 连续）。"""
    try:
        from business_logic import biz_bor_store as _store
    except Exception:                                                  # noqa: BLE001
        return []
    out, seq_by_goods = [], {}
    try:
        rows = _store.push_rows(key)
    except Exception:                                                  # noqa: BLE001
        return []
    for r in rows:
        goods = str(r.get("goods_code") or "").strip()
        mr = str(r.get("mr_code") or "").strip()
        prc = str(r.get("proc_code") or "").strip()
        if not (goods and mr and prc):
            continue
        # ★ 顺序号必须连续：ERP 对同一货品的多行 BOR 校验 fWorkSNo 1..N，
        #   全给 1 会报「顺序号不连续」。按台账的制程顺序（push_rows 已排序）编号。
        seq_by_goods[goods] = seq_by_goods.get(goods, 0) + 1
        out.append({
            "fGoodsCode": goods,
            "fMrCode": mr,
            "fWorkSNo": seq_by_goods[goods],
            "fPrcCode": prc,
            "fMachiningTime": float(r.get("times") or 0),
            "fMachiningUP": float(r.get("unit_price") or 0),
            "_src": {"seq": seq_by_goods[goods] - 1, "name": r.get("proc_name") or "",
                     "proc_code": prc, "ledger": True},
        })
    return out


def push_std_bor(key, dry_run=True):
    """向数夫推送「标准 BOR」（工艺路线）。

    与 push_std_bom 同口径，只是 payload 结构不同。
    ★ 2026-12-03：优先读 BOR 台账（`bor_structure` 表），页面确认的那条就是推的这条。
    """
    cfg = _erp_cfg()
    cfg_err = _cfg_check(cfg)
    if cfg_err:
        return {"ok": False, "msg": cfg_err, "dry_run": dry_run}

    tree = _load_tree(key)
    if not tree.get("ok"):
        return {"ok": False, "msg": tree.get("msg") or "读取 BOM 树失败",
                "dry_run": dry_run}

    product = tree["product"]
    product_code = _product_goods_code(product)
    if not product_code:
        return {"ok": False, "msg": "产品行缺 erp_material_code —— 无法推送 BOR（需要主物料编码）。",
                "dry_run": dry_run}

    warnings = []
    # ★ 2026-12-03（用户口径「BOR 是另外的数据源」）：有 BOR 台账就直接推台账，
    #   不再为 BOR 重跑整棵 BOM 的父/子编码校验（`_bom_parents` 会遍历全树、
    #   查货品类型、补 M- 前缀，只为得到 MrItem；台账已经把结论固化下来了）。
    ledger_rows = _bor_rows_from_ledger(key)
    if ledger_rows:
        bor_rows, skipped = ledger_rows, []
        warnings.append("BOR 取本地台账：%d 个父阶、%d 道工序（每道工序 1 行）。"
                        % (len({r.get("fGoodsCode") for r in bor_rows}), len(bor_rows)))
        # ★ 2026-12-04 实测（BTT1174）：ERP 硬校验「货品没有 BOM 就不能有 BOR」——
        #   报错原样是「货品[X]制程Y 以下制程不存在于BOM的生产制程中」。
        #   建不了标准 BOM 的货品只有两类：
        #     ① 产品（type=1）：ERP 规则「非类货品的子件不能是类货品」不让部件挂它
        #        下面 → 没子件 → 建不了 BOM（BTT1174 的 CP001000009 就是）；
        #     ② 没有下阶的自制件（BTT1174 的 BLNBJ427 扁鐵）。
        #   这些货品的 BOR 只能先在 ERP 外维护，硬推会让整单 404、把已对的 17 个也打回。
        try:
            _built = _bom_parents(product, drawing_key=key, warnings=[])
            _parents = {str(m.get("fGoodsCode") or "").strip()
                        for m in (_built.get("BomMst") or [])}
            # ★ 2026-12-04：材料档(fGoodsType=2)在 ERP 建不了标准 BOM —— push_std_bom 里
            #   已按材料库核对后整条剔除。它的 BOR 必然过不了 ERP「制程必须存在于 BOM 的
            #   生产制程中」的校验（BTT1174 实测：一行 020000023 制程 BLN12 让 59 行全 404），
            #   所以这里同样先剔掉，只跳过它自己，不连累其它父阶。
            _mat = _material_codes_in_bom(_built.get("BomMst") or [])
            if _mat:
                _parents -= _mat
        except Exception:                                          # noqa: BLE001
            _parents = set()
        if _parents:
            _drop = sorted({r["fGoodsCode"] for r in ledger_rows
                            if r["fGoodsCode"] not in _parents})
            if _drop:
                bor_rows = [r for r in bor_rows if r["fGoodsCode"] in _parents]
                warnings.append(
                    "以下货品在 ERP 建不了标准 BOM（无下阶 / 部件不能挂在产品下），"
                    "本次跳过它们的 BOR：%s。要推它们需先调整 ERP 货品类型"
                    "（部件改材料档）或给产品挂可建 BOM 的子件。"
                    % "、".join(_drop))
    else:
        built = _bom_parents(product, drawing_key=key, warnings=warnings)
        bom_master = built.get("BomMst") or []
        route = _erp_route_for_nodes(list(_iter_nodes(product)))
        mritems = built.get("MrItem") or _mritem_rows(
            bom_master, drawing_key=key, warnings=warnings, route=route,
            parent_routes=built.get("parent_routes"))
        bor_rows, skipped = _bor_rows_by_parent(bom_master, mritems)
    if not bor_rows:
        return {"ok": False, "msg": "没有工序行可推送 —— 本产品 BOM 里没找到可映射到 ERP 的工序。",
                "dry_run": dry_run, "skipped": skipped,
                "warnings": warnings + ["ERP 制程/工序主数据不可用或工序未映射。"]}

    # ★ 2026-12-04 实测（BTT1174）：ERP 还校验「同一制程下工序代码不能重复」——
    #   报错原样是「货品:BLNBJ427制程:BLN06工序:10 工序重复」。台账里同一件同一制程
    #   常有重复工序行（多轮识别/多次保存累积），推之前按 (货品,制程,工序码) 去重，
    #   并把 fWorkSNo 重排成 1..N，避免顺序号冲突或空洞。
    _seen, _dedup = set(), []
    for _r in bor_rows:
        _k = (str(_r.get("fGoodsCode") or "").strip(),
              str(_r.get("fMrCode") or "").strip(),
              str(_r.get("fPrcCode") or "").strip())
        if _k in _seen:
            continue
        _seen.add(_k)
        _dedup.append(_r)
    if len(_dedup) != len(bor_rows):
        warnings.append("BOR 台账里同一货品同一制程的重复工序行已去重：%d → %d 行"
                        "（ERP 会以「工序重复」整单退回）。"
                        % (len(bor_rows), len(_dedup)))
        bor_rows = _dedup
    _seq = {}
    for _r in bor_rows:
        _k = (str(_r.get("fGoodsCode") or "").strip(),
              str(_r.get("fMrCode") or "").strip())
        _seq[_k] = _seq.get(_k, 0) + 1
        _r["fWorkSNo"] = _seq[_k]

    if not ledger_rows:
        warnings.append(
            "BOR 无台账，按 BOM 的投料制程兜底（每父阶 1 行）；"
            "想让多个加工制程上 ERP，请先在 BOR 结构页确认并保存。")
    if all(not (r.get("fMrCode") or "").strip() for r in bor_rows):
        warnings.append("所有工序行的 fMrCode（制程 ERP 编码）为空 —— ERP 侧无法关联工艺。")

    payload = _bor_payload(product_code, bor_rows)
    out = {
        "ok": True,
        "msg": "",
        "dry_run": bool(dry_run),
        "product_code": product_code,
        "bor_count": len(bor_rows),
        "bor_goods": len(bor_rows),
        "skipped": skipped,
        "warnings": warnings,
        "payload": payload,
        "erp_response": None,
        "sent": len(bor_rows),
    }

    if dry_run:
        out["msg"] = ("dry-run：将向 SFStdBOR 推送 %d 个父阶、共 %d 行工序"
                      "（每道工序 1 行，顺序号连续）。未发送到 ERP。"
                      % (len({r.get("fGoodsCode") for r in bor_rows}), len(bor_rows)))
        return out

    try:
        from common import sfapi_client as sf
    except Exception as e:                                            # noqa: BLE001
        out.update(ok=False, msg="sfapi 客户端不可用：%s" % e)
        return out

    try:
        resp = sf.post_json(payload, path=cfg.get("bor_path") or _BOR_PATH, cfg=cfg)
    except Exception as e:                                            # noqa: BLE001
        out.update(ok=False, msg="推送 SFStdBOR 失败：%s" % e)
        return out

    out["erp_response"] = resp
    ok, detail = _resp_ok(resp)
    out["ok"] = ok
    if ok:
        out["msg"] = ("✅ 推送 SFStdBOR 成功：%d 个父阶、%d 行工序（%s）"
                      % (len({r.get("fGoodsCode") for r in bor_rows}), len(bor_rows), detail))
    else:
        out["msg"] = "❌ 推送 SFStdBOR 失败：%s" % detail
    return out


# ---------------------------------------------------------------- BOR 结构（独立台账）
def _proc_prices(drawing_key):
    """该图工序单价：proc_name → unit_price（同工序取先出现且非零的那条）。

    ★ 2026-12-03：单价挂在**工序**上（routing_detail.unit_price），不是制程上；
      之前按 mr_code 取价，而台账里的 mr_code 是 ERP 工段码、routing_detail 是本地旧码，
      永远匹配不到 → 单价恒为 0。
    """
    k = str(drawing_key or "").strip()
    if not k:
        return {}
    try:
        from sqlalchemy import text as _t
        from common.db_common import engine
        with engine().connect() as c:
            rows = c.execute(_t(
                "SELECT d.proc_name, d.unit_price FROM routing_master m "
                "JOIN routing_detail d ON d.routing_code = m.routing_code "
                "WHERE m.owner_type='drawing' AND m.owner_code=:k "
                "  AND ISNULL(d.proc_name,'') <> '' ORDER BY d.seq"), {"k": k}).all()
    except Exception:                                                  # noqa: BLE001
        return {}
    out = {}
    for name, up in rows:
        n = str(name or "").strip()
        try:
            v = float(up or 0)
        except (TypeError, ValueError):
            v = 0.0
        if n and (n not in out or (not out[n] and v)):
            out[n] = v
    return out


def _rule_route_groups(row, nonblock=False):
    """一行的**规则真源**制程分组：`craft_rules.process.routes`。

    ★ 2026-12-03（用户实报「BOR 制程和工序对不上」的真实原因）：
      `_route_groups` 只拿到扁平工序名，再按工序名用 `_erp_codes_for_proc` 猜制程；
      而同一工序名在不同制程下都有（开料在 BLN01/BLN20），猜出来的制程和规则里
      配的「这道工序属于哪个加工制程」两回事。规则页 `routes` 才是唯一真源。
    行的 `procs`（人工保存或规则落值）只负责「哪几道工序、各几次」；**工序属于
    哪个加工制程**优先取 proc 自己的 `route_categories`，其次按同名规则工序回查，
    最后才退回该行投料制程 —— 绝不按工序名跨制程乱配。

    返回 [{"mr": ERP制程码或 M:名, "mr_name": 名, "procs":[...]}]，**一个 mr 只一条**：
    本地多个 process_category 落到同一个 ERP 工段码时并成一道制程（用户口径
    「一个投料制程就是一个加工制程，加工制程不允许重复」）。
    """
    if not isinstance(row, dict):
        return []
    try:
        from business_logic.bom_rules import match_process_rules as _mpr
        rule_items = _mpr(row) or []
    except Exception:                                            # noqa: BLE001
        rule_items = []

    def _first_route(_it):
        for _c in ((_it or {}).get("route_categories") or []):
            _s = str(_c or "").strip()
            if _s:
                return _s
        return ""

    # 规则工序名 → 制程名（同名取首个有制程的；规则内多条同名时保留首条）
    by_name, by_price = {}, {}
    for _it in rule_items:
        _nm = str((_it or {}).get("name") or "").strip()
        _rt = _first_route(_it)
        if _nm and _rt and _nm not in by_name:
            by_name[_nm] = _rt
        if _nm and _nm not in by_price:
            _up = (_it or {}).get("unit_price")
            if _up not in (None, ""):
                by_price[_nm] = _up

    procs = [x for x in (row.get("procs") or []) if isinstance(x, dict) and x.get("name")]
    if not procs:
        procs = [x for x in (row.get("processes") or []) if str(x or "").strip()]
        procs = [{"name": str(x).strip(), "times": 1} for x in procs]
    # 行上 procs 是「人工/规则落值」的权威，缺工序时再用规则 items 兜
    if not procs:
        procs = [dict(_it) for _it in rule_items if str((_it or {}).get("name") or "").strip()]

    own_routes = [str(x).strip() for x in (row.get("process_routes") or []) if str(x).strip()]
    by_route, order = {}, []
    for _it in procs:
        nm = str((_it.get("name") if isinstance(_it, dict) else _it) or "").strip()
        if not nm:
            continue
        route = _first_route(_it) if isinstance(_it, dict) else ""
        # ★ 2026-12-04：工序归不到制程时只回退本阶加工制程；投料制程是关系字段，
        #   不是本阶加工路线，绝不能拿来兜底造一道制程。
        # ★ 2026-12-06（用户口径「解析没有把逻辑考虑全，思考数据闭环」）：
        #   旧兜底字面量「默认制程」是 ERP BOM009_FrmMRouting 里**根本没有**的假制程
        #   （13 条全是工段：BLN01…BNL13）→ BOR 页显示「默认制程」、推送落 M: 占位码
        #   必被拒单，BOM 页也没有对应制程，两边永远对不上。外购件（管塞）只有一道
        #   「投料」占位工序就是触发现场。归不到制程就不造制程：父阶行照留（BOR 可人工补）。
        route = route or by_name.get(nm) or (own_routes[0] if own_routes else "")
        if not route:
            continue
        try:
            tm = max(1, int((_it or {}).get("times") or 1)) if isinstance(_it, dict) else 1
        except (TypeError, ValueError):
            tm = 1
        if route not in by_route:
            by_route[route] = []
            order.append(route)
        # ★ 2026-12-04：同一制程下同名工序合并（次数相加），不能重复 append；
        #   旧写法让「开料」在一个制程里出现 N 次，后续生成 N 个同名 group，
        #   候选唯一键冲突后只留最后一条，BOR 行数凭空少一半。
        _hit = next((x for x in by_route[route] if x["name"] == nm), None)
        if _hit:
            _hit["times"] = max(1, int(_hit["times"]) + tm)
        else:
            # ★ 2026-12-04：规则单价一路带到台账 —— BOR 加工价必须等于 excel，
            #   不能被全局价目表的近似价覆盖（`沖單邊孔` 全局 0.6 / excel 0.05）。
            by_route[route].append({"name": nm, "times": tm,
                                    "price": by_price.get(nm)})

    # ★ 2026-12-06（用户口径「BOM 的加工制程和 BOR 加工制程不一样，两边得一致，
    #   BOM 的加工制程是对的」）：**一道本地制程就是一道制程**，不再按 ERP 制程码合并。
    #   旧实现把 焊接 / 五金落料+加工 / 管材落料 / 管材加工 全按 ERP 码并成
    #   BLN06 深加工工段 —— BOR 页四道制程塌成一道、名字也换成工段名，与 BOM
    #   「加工制程」列的 chip 永远对不上（用户截图实报）。
    #   ERP 码只表达「这道制程能不能推」，不参与分组；制程名就用本地规则名。
    groups = []
    for route in order:
        mr, _ = _erp_codes_for_proc(route, nonblock=nonblock)
        mr_key = mr or ("M:" + route)
        plist, seen_pk = [], set()
        for _it in by_route[route]:
            _, prc = _erp_codes_for_proc(_it["name"], nonblock=nonblock)
            pk = prc or ("L:" + _it["name"])
            if pk in seen_pk:
                # 同义工序（组装/试装）映射到同一个 ERP 工序码：台账唯一键只允许
                # 一行，把次数累加到首条，不能整条丢掉（否则整组可能变空）。
                _hit = next((x for x in plist if x["key"] == pk), None)
                if _hit:
                    _hit["times"] = max(1, int(_hit["times"]) + int(_it["times"]))
                continue
            seen_pk.add(pk)
            plist.append({"prc": prc, "name": _it["name"],
                          "key": pk, "times": _it["times"],
                          "price": _it.get("price")})
        # ★ 2026-12-04：组内一个可保留工序都没有时（如规则给的工序名全被映射
        #   到同一个 ERP 码又被去重），不再生成空组；否则同一制程会在候选里
        #   重复出现两份，唯一键冲突后只留最后一条。
        if plist:
            groups.append({"mr": mr_key, "mr_name": route, "procs": plist})
    return groups




def bor_candidates(key, tree=None, nonblock=False):
    """BOR 候选行：**每个父阶** × 投料/加工制程 × 工序（解析完即可落表）。

    ★ 2026-12-03 用户口径：
      · 一个父阶 = 1 个投料制程（BOM MrItem，只进 BOM）+ N 个加工制程（BOR 树）；
      · 加工制程下挂它自己的 n 道工序，**这些工序按规则 routes 归属**，不按工序名猜；
      · 材料行不推 ERP，只留一条占位（kind='material'）。
    ★ 2026-12-04 用户口径修正（「一个投料制程就是一个加工制程，只不过工序多个；
      加工制程不允许重复」）：投料**不是**另一道制程。父阶的制程集合只按 ERP 制程码
      去重，投料点的工序排进它所属那道制程的第一道；BOM 侧的投料口径仍由行的
      `feed_route` 决定（`_split_feed`），与台账无关。
      · 父阶的投料制程以**规则里配的 feed_route** 为准；没配才取该父阶第一个
        加工制程名（只影响显示，「子件在哪个工段投入」必须能追溯到规则）。

    为什么按同一父阶聚合节点：`cad_parse_parts` 同一 node_key 可能被多个装配
    引用（同名板/共用件），逐个节点各出一套会造成「同父阶重复制程」，与台账唯一键
    (pdf_name, goods_key, kind, mr_code, proc_code) 相撞；这里按返回顺序取首个节点，
    其余节点只补它没有的工序。

    工序来源与页面同一真源：传 `tree` 就用节点上的规则结果，否则读 cad_parse_parts
    并跑 `_apply_proc_rules_rows`（人工保存优先，其次 craft_rules）。
    """
    k = str(key or "").strip()
    if not k:
        return None, {"ok": False, "msg": "缺少 key（当前图纸名）", "rows": []}
    warnings, skipped = [], []
    if tree is not None:
        if not tree.get("ok"):
            return None, {"ok": False, "msg": tree.get("msg") or "读取 BOM 树失败",
                          "rows": []}
        product = tree.get("product") or {}
        nodes = list(_iter_nodes(product))
    else:
        try:
            product, nodes = _load_bor_rows(k)
        except Exception as e:                                        # noqa: BLE001
            return None, {"ok": False,
                          "msg": "读取部件行失败：%s: %s" % (type(e).__name__, e),
                          "rows": []}
    prices = _proc_prices(k)
    try:
        from business_logic.biz_routing_sync import proc_price_map as _ppm
        _global = _ppm()
    except Exception:                                                 # noqa: BLE001
        _global = {}

    def _unit_price(_n, _rule_price=None):
        """工序单价：规则里配的 excel 真实价优先，其次全局价目表，最后本图价目表。

        ★ 2026-12-04（用户实报「加工价 1.61，excel 是 0.53」）：两处失真都在这条链上 ——
          `沖單邊孔` 全局价 0.6 盖掉 excel 的 0.05；`CO2拉焊/銅焊/鐵管打扁` 等价目表
          压根没有，一律落 0。规则是 excel 的唯一落地处，价必须先从规则取。
        """
        if _rule_price not in (None, ""):
            try:
                # 规则价 0 也是有效值（excel 里「焊道打磨」并入前道合计后单价为 0），
                # 不能因为 0 就回落到全局价目表，否则 06A00 的 2.80 会变 3.00。
                return float(_rule_price)
            except (TypeError, ValueError):
                pass
        _n = str(_n or "").strip()
        if _n in _global:
            return float(_global[_n] or 0)
        return float(prices.get(_n, 0.0) or 0)

    def _times_of(_p):
        """规则工序次数（默认 1，夹在 1..99）：候选→台账→BOR 加工价/推送共用。"""
        try:
            return max(1, min(int((_p or {}).get("times") or 1), 99))
        except (TypeError, ValueError):
            return 1

    cands, pgroups, keys, materials = [], {}, {}, 0

    def _groups_of(node):
        """该父阶的规则分组；规则没命中时才退回工序名映射（保留旧数据兼容）。

        ★ 2026-12-04：同一道工序可能同时带本地占位（`L:激光切割`，规则没码）和
        ERP 真码（`BLN01 激光切割`，ERP 回填后补上）—— 两条都落台账就是双份工序。
        同制程内按工序名收敛：真码优先，本地占位让位（与人工行让位同一口径）。
        """
        gs = _rule_route_groups(node, nonblock=nonblock)
        # 制程级同名收敛：`M:管材落料`（本地占位）与 `BLN06 管材落料`（ERP 真码）
        # 是同一个制程，两条都留 = 页面同一工段出现两遍、推送 fMrCode 一真一假。
        _gseen, _gout = {}, []
        for _g in gs:
            _gn = str(_g.get("mr_name") or _g.get("mr") or "").strip()
            _mr = str(_g.get("mr") or "")
            if _gn and _gn in _gseen:
                _i = _gseen[_gn]
                if (str(_gout[_i].get("mr") or "").startswith("M:")
                        and not _mr.startswith("M:")):
                    _gout[_i] = _g
                continue
            if _gn:
                _gseen[_gn] = len(_gout)
            _gout.append(_g)
        gs = _gout
        for _g in gs:
            _seen, _out = {}, []
            for _p in (_g.get("procs") or []):
                _nm = str(_p.get("name") or "").strip()
                _k = str(_p.get("key") or "")
                if _nm in _seen:
                    _i = _seen[_nm]
                    if (str(_out[_i].get("key") or "").startswith("L:")
                            and not _k.startswith("L:")):
                        _out[_i] = _p
                    continue
                _seen[_nm] = len(_out)
                _out.append(_p)
            _g["procs"] = _out
        return gs

    # ★ 2026-12-04：BOR 行按结构节点唯一后，父子关系从 BOM 树递归取一份 parents
    #   交给视图层。装配体（BOM 里是 BLNBJxxx 编号）与树节点（BTT1174-01）键不同源，
    #   所以先按树的 node_key 建一份「件号/名称 → 树节点键」映射，行键统一走它。
    parents = {}
    _key_by_partno, _key_by_name = {}, {}

    def _parent_key(node):
        # 旧实现优先 ERP 货品码 → 同名零件跨父件并成一行，BOM 层级塌掉。
        # 现在：节点自己的 node_key → 树里的件号/名称映射 → 编号兜底。
        nk = str(node.get("node_key") or "").strip()
        pn = str(node.get("part_no") or "").strip()
        nm = str(node.get("name") or "").strip()
        for k in (nk, _key_by_partno.get(pn), _key_by_name.get(nm)):
            if k:
                return k
        return _node_code(node) or pn or nm

    def _walk_tree(node, up):
        for ch in (node.get("children") or []):
            if not isinstance(ch, dict):
                continue
            ck = str(ch.get("node_key") or "").strip()
            cp = str(ch.get("part_no") or "").strip()
            cn = str(ch.get("name") or "").strip()
            if ck:
                if cp:
                    _key_by_partno.setdefault(cp, ck)
                if cn:
                    _key_by_name.setdefault(cn, ck)
            if ck and ck != up:
                parents[ck] = up
            _walk_tree(ch, ck or up)

    # ★ 2026-12-04（用户口径「解析的时候所有字段，包括 fGoodsCode 有没有入库」）：
    #   BOR 台账要能独立成数据源 —— 结构（父键/层级）、物料（规格/材质/类型/自制外购）、
    #   编码状态（ERP 码匹配结果）、命中规则都在解析阶段写死，之后看 BOR、推 ERP 只读库。
    #   树节点带的字段比解析行少，按 node_key 用解析行补齐，两个入口产出同一份事实。
    _row_by_key = {}
    for _r in nodes:
        if isinstance(_r, dict):
            _rk = str(_r.get("node_key") or _r.get("part_no") or _r.get("name") or "").strip()
            if _rk:
                _row_by_key.setdefault(_rk, _r)

    def _facts(node, gkey):
        up = str(parents.get(gkey) or "")
        lvl, cur, seen = 0, gkey, set()
        while cur and lvl <= 20:
            nxt = str(parents.get(cur) or "")
            if not nxt or nxt in seen:
                break
            seen.add(cur)
            lvl += 1
            cur = nxt

        def _pick(*names):
            for x in names:
                v = str((node or {}).get(x) or (_row_by_key.get(gkey) or {}).get(x) or "").strip()
                if v:
                    return v
            return ""

        return {"parent_key": up, "lvl": lvl,
                "spec": _pick("spec"),
                "material": _pick("material"),
                "part_type": _pick("part_type"),
                "make_type": _pick("make_type"),
                "erp_match": _pick("erp_match_status", "erp_match"),
                "craft_rule": _pick("craft_rule_name", "material_rule_name")}

    # 产品行（业务上也是父阶）：一个图可以有多产品，逐个产品行出制程/工序
    _prod_nodes = [x for x in _product_nodes(product) if isinstance(x, dict)]
    if not _prod_nodes and str((product or {}).get("type") or "") in ("product", ""):
        _prod_nodes = [product]
    for _pn_node in _prod_nodes:
        _walk_tree(_pn_node, _bor_product_code(k, _pn_node) or str(_pn_node.get("name") or "").strip())
    for _pn_node in _prod_nodes:
        _pn = str(_pn_node.get("name") or "").strip()
        if not _pn or _pn == k:
            continue
        _pc = _bor_product_code(k, _pn_node)
        _pkey = _pc or _pn
        if _pkey in keys:
            continue
        keys[_pkey] = True
        _pp = [x for x in (_pn_node.get("procs") or [])
               if isinstance(x, dict) and x.get("name")]
        if not _pp:
            _pp = _product_procs(_pn)
        _pnode = dict(_pn_node)
        _pnode["procs"] = _pp
        _pgs = _groups_of(_pnode)
        _pbase = {"goods_key": _pkey, "goods_code": _pc, "goods_name": _pn,
                  "part_no": "", "drawing_no": "",
                  # ★ 2026-12-04：产品行不显示材料/加工说明 —— 产品节点的 material
                  #   是标题栏拼接串（"左前右後立管 管塞 Ø45"），remark 也是子件工艺，
                  #   透传上去等于给产品挂了个错材质。
                  "mat": "", "note": "",
                  "is_material": False, "qty": 1.0, "bom_labor": 0.0}
        _pbase.update(_facts(_pn_node, _pkey))
        pgroups[_pkey] = _pgs
        if _pgs:
            for mi, g in enumerate(_pgs, start=1):
                for si, p in enumerate(g["procs"], start=1):
                    # ★ 2026-12-04（用户实报「BOR 制程和工序对不上」续）：
                    #   规则 routes 里配的 times 必须原样落台账。旧写法漏了 times，
                    #   sync 又把自动行强制写成 1 —— 页面/推送两边都变成 1 次，
                    #   BOM 加工费却是按 3 次算的，数永远对不上。
                    cands.append(dict(_pbase, kind="process", mr_seq=mi, seq=si,
                                      # ★ 2026-12-06：制程名（本地规则名）与码一起落台账 ——
                                      #   BOR 页显示它，BOM 页「加工制程」列也是它，两边同源。
                                      mr_code=g["mr"], mr_name=g.get("mr_name") or "",
                                      proc_code=p["key"],
                                      proc_name=p["name"], move_type=1,
                                      times=_times_of(p),
                                      unit_price=_unit_price(p["name"], p.get("price"))))
        else:
            cands.append(dict(_pbase, kind="process", mr_seq=0, seq=0, mr_code="",
                              proc_code="", proc_name="", move_type=0,
                              unit_price=0.0))

    # ★ 2026-12-04：同一材料会在解析行里出现两次 —— 一次是结构键（`上封口鐵片#1-M1`），
    #   一次是材质主档行（node_key = ERP 材质码 11HR...，part_no 仍是 `上封口鐵片-M1`）。
    #   后者在 BOR 里会变成挂在根下的孤立「部件」，按 part_no 判重直接跳过。
    _mat_pns = {str(_n.get("part_no") or "").strip() for _n in nodes
                if isinstance(_n, dict)
                and (bool(_n.get("is_material")) or _is_material_row(_n))}
    _mat_pns.discard("")
    for n in nodes:
        if not isinstance(n, dict):
            continue
        if str(n.get("type") or "").strip() == "product":
            continue
        name = str(n.get("name") or "").strip()
        if not name or name == k:
            continue
        _is_mat0 = bool(n.get("is_material")) or _is_material_row(n)
        if not _is_mat0 and str(n.get("part_no") or "").strip() in _mat_pns:
            continue
        gkey = _parent_key(n)
        if not gkey or gkey in keys:
            continue
        keys[gkey] = True
        is_mat = bool(n.get("is_material")) or _is_material_row(n)
        code = _node_code(n)
        base = {
            "goods_key": gkey,
            "goods_code": code or "",
            "goods_name": name,
            "part_no": str(n.get("part_no") or "").strip(),
            "drawing_no": str(n.get("drawing_no") or "").strip(),
            # ★ 2026-12-03 晚（用户口径「表格加一列材料」）：材质跟着候选走，
            #   页面「材料」列直接显示，不再让前端猜（材料行本身就是材料名）
            # ★ 2026-12-03 深夜（用户实报「材料名称没看到」）：部件大多没声明材质
            #   （material 空），图纸明细里给的是「材料规格」—— 退回 spec，别留白。
            "mat": str(n.get("material") or n.get("spec") or "").strip(),
            # ★ 2026-12-03 晚（用户口径「表格加一列加工说明」「解析的时候就入库了」）：
            #   加工说明 = 图纸備註列（laser 切割/孔位那类），解析阶段就带进候选 →
            #   sync 落 bor_structure.note，页面只读库。
            "note": str(n.get("remark") or "").strip(),
            "is_material": is_mat,
            "qty": float(n.get("qty") or 1),
            "bom_labor": round(float(n.get("labor") or 0), 4),
        }
        base.update(_facts(n, gkey))
        if is_mat:
            materials += 1
            pgroups[gkey] = []
            cands.append(dict(base, kind="material", mr_seq=0, seq=0, mr_code="",
                              proc_code="", proc_name="", move_type=0,
                              unit_price=0.0))
            continue
        gs = _groups_of(n)
        if not gs:
            # ★ 2026-12-04：本阶没有加工制程时只保留空壳父阶，等 BOR 页人工补。
            #   feed_route 是「子件引用父阶哪道制程」，不是本阶的加工制程，
            #   不能再拿它给父阶补一道同名制程（旧实现的根因）。
            pgroups[gkey] = []
            cands.append(dict(base, kind="process", mr_seq=0, seq=0, mr_code="",
                              proc_code="", proc_name="", move_type=0, unit_price=0.0,
                              placeholder=True))
            skipped.append({"name": name,
                            "reason": "本行没有加工制程（规则未命中），已保留父阶行待人工补制程"})
            continue
        pgroups[gkey] = gs
        for mi, g in enumerate(gs, start=1):
            for si, p in enumerate(g["procs"], start=1):
                cands.append(dict(base, kind="process", mr_seq=mi, seq=si,
                                  mr_code=g["mr"], mr_name=g.get("mr_name") or "",
                                  proc_code=p["key"], proc_name=p["name"], move_type=1,
                                  # 次数只对加工有意义；漏传会被 sync 写成 1，
                                  # 与规则/价目表口径不一致。
                                  times=_times_of(p),
                                  unit_price=_unit_price(p["name"], p.get("price"))))
    if skipped:
        warnings.append("%d 个父阶没有规则工序（已保留父阶行，可在 BOR 人工补制程）：%s"
                        % (len(skipped),
                           "、".join(str(x.get("name") or "?") for x in skipped[:8])))
    return {
        "product_code": _bor_product_code(k, product),
        "product_name": str(product.get("name") or "").strip(),
        # ★ 2026-12-04：结构节点 → 父节点（缺失即挂在产品下），视图层据此出树
        "parents": parents,
        "product_keys": [x for x in (
            _bor_product_code(k, _p) or str(_p.get("name") or "").strip() for _p in _prod_nodes) if x],
        "candidates": cands,
        "groups": {c: g for c, g in pgroups.items()},
        "warnings": warnings,
        "skipped": skipped,
        "stats": {"parents": len(pgroups),
                  "groups": sum(len(g) for g in pgroups.values()),
                  "procs": len([c for c in cands if c.get("kind") != "material"]),
                  "materials": materials},
    }, None


def _mr_name_map(nonblock=False):
    """ERP 制程码 → 制程名（反查 BOM009 主数据，只用于显示）。"""
    try:
        return {str(v): str(k)
                for k, v in (_erp_mr_master(nonblock=nonblock) or {}).items()}
    except Exception:                                                  # noqa: BLE001
        return {}


def _bor_view(key, ctx, rows, nonblock=False):
    """台账行 → BOR 树：父阶 → 加工制程 → 工序（材料父阶无子节点）。

    ★ 2026-12-03 用户口径：
      · 加工制程下的**每道工序都推**（push=True），`push_rows` 按工序计数；
      · **材料行不推**，`children` 恒空，只为显示（`material=True`）；
      · 老的 kind='feed' 行仍兼容（只进 BOM，标「只进BOM」）。

    ★ 2026-12-04 用户口径修正（「BOR 的产品、部件的加工制程和工序都是得推送 BOR 的，
      没有说不推送的」）：上面「推」指的是**进 ERP 的工艺路线**；进 BOR 台账这一层
      没有例外，产品/部件/材料/投料/加工制程/工序**全部落行、全部渲染**。
      状态列只是如实告知 ERP 侧码齐不齐（`status`，后端算好）。
    金额全部后端算好下发，前端只显示。
    """
    try:
        from business_logic.biz_routing_sync import proc_price_map as _ppm
        _pmap = _ppm()
    except Exception:                                                 # noqa: BLE001
        _pmap = {}

    def _eff_price(_row):
        """这一行在页面/加工价上显示的单价：**台账价优先**，全局价目表只做 0 兜底。

        ★ 2026-12-05（用户实报「加工价和 excel 对不上」的另一半根因）：
          旧实现反过来了 —— 只要工序名在全局价目表里，就用全局价盖掉台账价
          （`沖單邊孔` 全局 0.6 / excel 0.05、`激光切割` 全局 1.5 / excel 0.15）。
          台账是规则/人工校正后的唯一真值，页面把它显示出来后前端原值回存，
          也不会再被 `save` 判成「改了业务字段」而把整批自动行翻成 manual。
        """
        try:
            _raw = _row.get("unit_price")
            # 明确写 0 也是有效价（excel 里「焊道打磨」并入前道合计后单价为 0），
            # 只有 col 为 NULL（从没定过价）才落全局价目表。
            if _raw not in (None, ""):
                return float(_raw or 0)
        except (TypeError, ValueError):
            return 0.0
        _nm = str(_row.get("proc_name") or "").strip()
        return float(_pmap.get(_nm) or 0)

    def _push_state(_x):
        """这一行能不能进 ERP：返回原因码，状态文案由 `_PUSH_TEXT` 统一翻。

        ★ 2026-12-04（用户口径「BOR 的产品、部件的加工制程和工序都得推」）：
          行**全都进 BOR 台账**（这是铁律，`_bor_view` 不再藏任何行）；这里判的只是
          「能不能进 ERP」，唯一硬门槛是 ERP 基础资料里有没有这个工序码 —— 本地
          `L:工序名` 是没码的占位，ERP 的 fPrcCode 校验会直接拒单，不能硬推。
        """
        if not _x.get("enabled"):
            return "disabled"
        if _x.get("stale"):
            return "stale"
        pc = str(_x.get("proc_code") or "").strip()
        if not pc or pc.startswith("L:"):
            return "nocode"
        return "ok"

    def _pushable(_x):
        """能进 ERP 的工序行（`_push_state` 的布尔视图，全库只有这一个判定）。"""
        return _push_state(_x) == "ok"

    cand_keys = {(c.get("goods_key") or c.get("goods_code"), c.get("kind") or "process",
                  c.get("mr_code") or "", c.get("proc_code")) for c in (ctx.get("candidates") or [])
                 if c.get("goods_key")}
    row_keys = {(r.get("goods_key") or r.get("goods_code"), r.get("kind") or "process",
                 r.get("mr_code") or "", r.get("proc_code")) for r in rows if not r.get("stale")}
    _bl_map = {}
    for _c in (ctx.get("candidates") or []):
        _gk = str(_c.get("goods_key") or "").strip()
        if _gk and _gk not in _bl_map and _c.get("bom_labor") is not None:
            _bl_map[_gk] = float(_c.get("bom_labor") or 0)
    by_goods, stale_n = {}, 0
    for r in rows:
        if r.get("stale"):
            stale_n += 1
            continue
        by_goods.setdefault(str(r.get("goods_key") or r.get("goods_code") or ""), []).append(r)
    tree, push_rows, proc_n, mat_n = [], 0, 0, 0
    order, seen_k = [], set()
    for c in (ctx.get("candidates") or []):
        gk = str(c.get("goods_key") or c.get("goods_code") or "")
        if gk and gk not in seen_k:
            seen_k.add(gk)
            order.append(gk)
    for goods in order + [g for g in by_goods if g not in seen_k]:
        rs = by_goods.get(goods)
        if not rs:
            continue
        rs.sort(key=lambda x: (int(x.get("mr_seq") or 0), int(x.get("seq") or 0),
                               int(x.get("id") or 0)))
        head = rs[0]
        is_mat_goods = all(str(x.get("kind") or "") == "material" for x in rs)
        goods_node = {
            "type": "goods", "level": 0, "goods": goods,
            "code": head.get("goods_code") or "",
            "goods_name": head.get("goods_name") or "",
            "part_no": head.get("part_no") or "",
            "drawing_no": head.get("drawing_no") or "",
            "material": is_mat_goods,
            # ★ 2026-12-03 晚（用户口径「表格加一列材料」）：材质名给到前端，
            #   材料行没有材质就退回材料名，一列对每一行都有意义
            # ★ 2026-12-03（用户实报「材料和加工说明都没挂到部件字段上」）：
            #   原来只取 head（= mr_seq 最小的投料行），投料行没材质/没備註 → 部件行永远空。
            #   改成在这条父阶的所有行里找第一条非空值：材质来自任一工序/材料行，
            #   加工说明来自图纸備註（BTT1174 的「激光切割.割4-Ø10.0單邊孔…」）。
            # ★ 2026-12-04：父阶的材质/加工说明只认**父阶自己的行**，材料子行的
            #   mat 是「管塞 Ø45」这类子件用料 —— 拿来当部件材质就是错的（页面曾把
            #   部件的材料列显示成子件材料名）。
            "mat": next((str(x.get("mat") or x.get("material") or "").strip()
                         for x in rs if str(x.get("kind") or "") != "material"
                         and str(x.get("mat") or x.get("material") or "").strip()),
                        "") or (str(head.get("goods_name") or "") if is_mat_goods else ""),
            "note": next((str(x.get("note") or "").strip()
                          for x in rs if str(x.get("kind") or "") != "material"
                          and str(x.get("note") or "").strip()), ""),
            # ★ 2026-12-03 晚：产品自己也是一个父阶，前端按这个出「产品」徽标
            "is_product": bool(goods) and (
                goods == str(ctx.get("product_code") or "").strip()
                or goods == str(ctx.get("product_name") or "").strip()),
            "amount": 0.0,
            "children": [],
            # 子结构（BOM 树下挂的部件/材料），与 children（制程）分开，前端各自递归
            "kids": [],
            # ★ 2026-12-04：台账里的解析事实原样下发（页面只渲染，不再回查 parts）
            "node_key": head.get("node_key") or goods,
            "parent_key": head.get("parent_key") or "",
            "lvl": head.get("lvl"),
            "spec": head.get("spec") or "",
            "material_decl": head.get("material") or "",
            "part_type": head.get("part_type") or "",
            "make_type": head.get("make_type") or "",
            "erp_match": head.get("erp_match") or "",
            "craft_rule": head.get("craft_rule") or "",
        }
        if is_mat_goods:
            # 材料不推 ERP：不展开制程，也不参与加工价
            mat_n += 1
            tree.append(goods_node)
            continue
        # ★ 2026-12-06（用户口径「两边加工制程得一致，BOM 的加工制程是对的」）：
        #   制程维度改成 **台账里的本地制程名**（`mr_name`，没有才退回 ERP 码）。
        #   旧实现按 ERP 制程码归组 —— 焊接 / 五金落料+加工 / 管材落料 / 管材加工
        #   同码 BLN06，四个本地制程在页面上塌成一行「深加工工段」，BOM 页却是四行
        #   各自的 chip，两边永远对不上。`mr_code` 仍随行下发，只表达「能不能推」。
        by_mr, mr_order = {}, []
        for r in rs:
            mx = str(r.get("mr_name") or r.get("mr_code") or "")
            if mx not in by_mr:
                by_mr[mx] = []
                mr_order.append(mx)
            by_mr[mx].append(r)
        for mr in mr_order:
            if not mr:
                # 空壳父阶（没有规则工序，mr_code=''）只出父阶行，不造假制程行
                continue
            items = sorted(by_mr[mr], key=lambda x: (int(x.get("seq") or 0),
                                                     int(x.get("id") or 0)))
            first = items[0]
            # ★ 2026-12-05（用户实报「BOR 加工制程跟前面加工制程没对上且很多工序都是空的」）：
            #   旧实现把 `L:` 本地占位行整批从视图里删掉 —— ERP 主档一旦拉不到（超时/
            #   未建码），全部工序都变占位，页面上制程/工序就成片消失，看着像「规则没配上」。
            #   台账有什么就显示什么（这是 BOR 的数据源），码齐不齐只用状态列表达。
            if not items:
                continue
            _amt = 0.0
            for x in items:
                try:
                    _t = max(int(x.get("times") or 1), 1)
                except (TypeError, ValueError):
                    _t = 1
                try:
                    _up = _eff_price(x)
                except (TypeError, ValueError):
                    _up = 0.0
                _amt += _t * _up
            try:
                _qty = float(first.get("qty") or 1)
            except (TypeError, ValueError):
                _qty = 1.0
            pushed_items = [x for x in items if _pushable(x)]
            mr_node = {
                "type": "process", "level": 1, "id": first.get("id"),
                "goods": goods, "mr": str(first.get("mr_code") or mr),
                # ★ 2026-12-06：制程名直接用台账的本地制程名（分组键），与 BOM 页
                #   「加工制程」列同一份规则产出；不再翻成 ERP 工段名（焊接→深加工工段）。
                "mr_name": (mr[2:] if mr.startswith("M:") else mr),
                "mr_seq": int(first.get("mr_seq") or 0),
                "proc_name": str(first.get("proc_name") or ""),
                "times": int(first.get("times") or 1),
                "unit_price": round(_eff_price(first), 4),
                "amount": round(_amt, 4),
                "amount_total": round(_amt * _qty, 4),
                # ★ 2026-12-03 深夜（用户实报「材料名称没看到」）：制程行也要带父阶材料，
                #   否则 2~9 列只有第一格有字，材料列整片空白。
                "mat": goods_node["mat"],
                "note": str(head.get("note") or ""),
                "enabled": bool(first.get("enabled")),
                "source": first.get("source") or "sync",
                "stale": bool(first.get("stale")),
                "push": bool(pushed_items),
                # ★ 2026-12-04（用户口径「状态那里不用标记投料制程，到了 BOR 就只有
                #   加工制程的叫法」）：状态列只说 ERP 码齐不齐，不再分投料/加工。
                "status": (_PUSH_TEXT["ok"] if pushed_items else
                           _PUSH_TEXT[_push_state(items[0])] if items else
                           _PUSH_TEXT["nocode"]),
                "push_id": pushed_items[0].get("id") if pushed_items else None,
                "children": [],
            }
            goods_node["amount"] = round(float(goods_node.get("amount") or 0) + _amt, 4)
            goods_node["qty"] = _qty
            goods_node["amount_total"] = round(float(goods_node["amount"]) * _qty, 4)
            if goods in _bl_map:
                goods_node["amount_total"] = round(float(_bl_map[goods]), 4)
            for x in items:
                # ★ 2026-12-05：制程行本身（只有 mr_code、没有工序名）不进工序栏，
                #   否则新增制程会在右栏留一条无名空行（用户看着像「加了个空白工序」）。
                if not str(x.get("proc_name") or "").strip():
                    continue
                proc_n += 1
                if x.get("stale"):
                    stale_n += 1
                if _pushable(x):
                    push_rows += 1
                try:
                    _xt = max(int(x.get("times") or 1), 1)
                except (TypeError, ValueError):
                    _xt = 1
                try:
                    _xu = _eff_price(x)
                except (TypeError, ValueError):
                    _xu = 0.0
                mr_node["children"].append({
                    "type": "proc", "level": 2, "id": x.get("id"),
                    "prc": x.get("proc_code") or "",
                    "proc": x.get("proc_name") or "",
                    # ★ 2026-12-03：加工说明跟着工序行走（图上備註列 → 台账 note）
                    "note": str(x.get("note") or ""),
                    # ★ 2026-12-03 深夜：材料列同理，工序行照抄父阶材料，不留空
                    "mat": goods_node["mat"],
                    "seq": int(x.get("seq") or 0),
                    "times": _xt,
                    "unit_price": _xu,
                    "amount": round(_xt * _xu, 4),
                    "enabled": bool(x.get("enabled")),
                    "stale": bool(x.get("stale")),
                    "push": _pushable(x),
                    "status": _PUSH_TEXT[_push_state(x)],
                })
            goods_node["children"].append(mr_node)
        tree.append(goods_node)
    # ★ 2026-12-04（用户口径「BOR 的产品层级和部件层级没了」）：按 BOM 树的父子关系把
    #   扁平的父阶行重新挂成树（产品 → 部件 → 子件/材料），层级只在这里算一次，
    #   前端拿到 kids 直接缩进渲染，不再猜。
    parents = ctx.get("parents") or {}
    roots = ctx.get("product_keys") or []
    by_node = {str(g.get("goods")): g for g in tree}
    top = []
    for g in tree:
        gk = str(g.get("goods") or "")
        pk = str(parents.get(gk) or (roots[0] if roots else "") or "")
        if pk and pk != gk and pk in by_node:
            by_node[pk].setdefault("kids", []).append(g)
        else:
            top.append(g)

    def _mark(n, lv, seen):
        n["level"] = lv
        # ★ 2026-12-04（用户实报「加工制程没有挂在部件下」）：制程/工序的 level 原来
        #   写死 1/2，前端只按 level 缩进 —— 深一层部件下的制程于是显示成和第 1 层
        #   制程同样缩进，看着像「制程是父、部件是子」。层级一律以父阶为基准重算：
        #   制程 = 父阶+1，工序 = 父阶+2。
        for _mr in (n.get("children") or []):
            _mr["level"] = lv + 1
            for _p in (_mr.get("children") or []):
                _p["level"] = lv + 2
        # ★ 2026-12-04（用户口径「多种材料拼接 20 个字即可，不要太复杂」）：
        #   材料列是给眼睛扫的，超长拼接串统一截到 20 字（完整值仍在 spec/material 字段）。
        _m = str(n.get("mat") or "").strip()
        if len(_m) > 20:
            n["mat"] = _m[:20] + "…"
        for k in (n.get("kids") or []):
            kk = str(k.get("goods") or "")
            if kk in seen:            # 环保护：结构数据坏了也不能把树渲染死
                continue
            _mark(k, lv + 1, seen | {kk})
        # ★ 2026-12-03（用户实报「材料和加工说明都没挂到部件字段上」）：
        #   部件自己的台账行通常是「投料/加工工序」，材质与图纸備註其实落在它的
        #   材料子件上。这里自底向上回填：父阶空就取第一个有值的子件，
        #   让部件行本身也能直接看到 Ø44x2.0 / 「沖壓成型.」。
        if not str(n.get("mat") or "").strip() or not str(n.get("note") or "").strip():
            for k in (n.get("kids") or []):
                # ★ 2026-12-03（用户口径「材料字段要显示下阶的材料名称和规格，不然看不出是啥材料」）：
                #   只拼规格（Ø45）等于没名字，名称取子件名，规格取子件的 mat/spec。
                _nm = str(k.get("goods_name") or k.get("name") or "").strip()
                _sp = str(k.get("mat") or k.get("spec") or "").strip()
                _lab = (_nm + " " + _sp).strip() if _nm else _sp
                if len(_lab) > 20:
                    _lab = _lab[:20] + "…"
                if not str(n.get("mat") or "").strip() and _lab:
                    n["mat"] = _lab
                if not str(n.get("note") or "").strip() and str(k.get("note") or "").strip():
                    n["note"] = k["note"]
                if str(n.get("mat") or "").strip() and str(n.get("note") or "").strip():
                    break

    for r in top:
        _mark(r, 0, {str(r.get("goods") or "")})

    # ★ 2026-12-05（用户口径「BOR 三分屏改成多维树形表格、相同内容合并显示、Excel 格式、
    #   补加工顺序号」）：把树按 Excel 口径**展平成一维行流**，前端只负责「按 g/m 分组
    #   纵向合并 + 折叠」，不再自己遍历三层树。
    #   · 分组键：g = 货品（Excel 前 3 列合并范围），m = 加工制程（中间 3 列合并范围）；
    #   · 顺序号 `seq` = 该制程内工序的先后（1..n，Excel「序號」列），台账原值另存 `seq_raw`；
    #   · 材料父阶不进 BOR（沿用「BOR 的产品/部件显示的材料去掉」）；
    #   · 没有制程的父阶、没有工序的制程都保留空壳行，否则页面上会「整块消失」。
    flat = []

    def _flat_row(kind, n, gk, mk, m, p, seq, pk="", level=None):
        return {
            "kind": kind, "g": gk, "m": mk, "mk": mk, "pk": pk,
            # ★ 2026-12-05：level 传的是**树深度**（产品 0 / 部件 1 / 子件 2…），
            #   BOR 台账行的 level 列恒 0（父阶平铺），直接取会把整张表拍平看不出层级。
            "level": int(level if level is not None else (n.get("level") or 0)),
            "goods_key": gk,
            "goods_name": str(n.get("goods_name") or n.get("code") or gk),
            "spec": str(n.get("spec") or ""),
            "qty": n.get("qty"),
            "mat": str(n.get("mat") or ""),
            "is_product": bool(n.get("is_product")),
            "mr": str((m or {}).get("mr") or ""),
            "mr_name": str((m or {}).get("mr_name") or ""),
            "mr_price": (m or {}).get("unit_price"),
            "mr_amount": (m or {}).get("amount"),
            "mid": (m or {}).get("id"),
            "seq": seq,
            "seq_raw": (p or {}).get("seq"),
            "prc": str((p or {}).get("prc") or ""),
            "proc": str((p or {}).get("proc") or ""),
            "times": (p or {}).get("times"),
            "unit_price": (p or {}).get("unit_price"),
            "amount": (p or {}).get("amount"),
            "note": str((p or {}).get("note") or (m or {}).get("note") or ""),
            "enabled": bool((p or m or {}).get("enabled")),
            "status": str((p or m or {}).get("status") or ""),
            "stale": bool((p or m or {}).get("stale")),
            "push": bool((p or m or {}).get("push")),
            "id": (p or {}).get("id"),
            "proc_id": (p or {}).get("id"),
        }

    def _flat_goods(n, depth=0):
        if n.get("material"):
            return
        gk = str(n.get("goods") or "")
        for mi, m in enumerate(n.get("children") or []):
            mk = gk + "\u0001" + (str(m.get("mr") or "") or ("#%d" % mi))
            # 制程/工序各挂一个稳定行键：前端 DOM 靠它回写 tree，id=0 的新增行也不会撞
            m["_mk"] = mk
            ps = m.get("children") or []
            if not ps:
                flat.append(_flat_row("mr", n, gk, mk, m, None, None, level=depth))
            for pi, p in enumerate(ps, 1):
                pk = mk + "\u0001" + str(p.get("id") or ("#%d" % pi))
                p["_pk"] = pk
                flat.append(_flat_row("proc", n, gk, mk, m, p, pi, pk, level=depth))
        if not (n.get("children") or []):
            flat.append(_flat_row("goods", n, gk, "", None, None, None, level=depth))
        for k in (n.get("kids") or []):
            _flat_goods(k, depth + 1)

    for r in top:
        _flat_goods(r)

    return {
        "ok": True,
        "product_code": ctx.get("product_code") or "",
        "product_name": ctx.get("product_name") or "",
        "tree": top,
        "flat": flat,
        "feed": ctx.get("feed") or None,
        "groups": ctx.get("groups") or [],
        "skipped": ctx.get("skipped") or [],
        "warnings": ctx.get("warnings") or [],
        "stats": {
            "parents": len(tree),
            "groups": sum(len(g["children"]) for g in tree),
            "procs": proc_n,
            "push_rows": push_rows,
            "materials": mat_n,
            "stale": stale_n,
            "amount": round(sum(float(g.get("amount") or 0) * float(g.get("qty") or 1) for g in tree), 4),
            "drift": len(cand_keys - row_keys),
        },
    }


def bor_structure(key, sync_first=True):
    """BOR 结构确认：父阶货品 → 制程/工序（读**BOR 台账表**，不发 ERP）。

    ★ 2026-12-03（用户口径「BOR 是另外的数据源，后端得加表结构，然后与 BOM 结构数据有交互」）：
      BOR 不再每次请求从 BOM 树临时派生，而是落 `bor_structure` 表（见 `biz_bor_store`）：
        · 首次打开 / 表里没有该图 → 按 `bor_candidates` 自动同步一次；
        · 之后读表，页面上的改动（制程顺序、加工次数、加工单价、启停）都在表里；
        · BOM 结构变化后在 `bor_save` 里对齐：新父阶补行、消失的自动行清理（人工行保留）。

    ★ 2026-12-04（用户实报「BOR 加载太慢」）：
      旧实现**每次打开**都重算候选 + 整表 sync + 重读台账，热态 3-5 秒、冷态十几秒。
      现在按 `_bor_input_fp` 缓存整份结构：输入没变直接内存返回（几毫秒），
      命中时不重算候选、也不再 sync（sync 的 UPDATE 会把 updated_at 全刷一遍，纯属白写）。
      BOR 保存 / BOM 重解析 / 规则文件改动 → 指纹变 → 自动失效，不会看到旧结构。
    """
    k = str(key or "").strip()
    from business_logic import biz_bor_store as _store
    fp = _bor_input_fp(k) if k else ""
    if fp:
        hit = _BOR_CACHE.get(k)
        if hit and hit[0] == fp:
            return hit[1]
        # 进程刚起：指纹没变就直接吃磁盘快照，不重算整棵树（冷态 5.5s → 0.05s）
        _disk = _bor_disk_get(k, fp)
        if _disk is not None:
            _BOR_CACHE[k] = (fp, _disk)
            return _disk
    # ★ 2026-12-05（「BOR 加载很慢」根治）：只被页面读取路径调用，ERP 主数据不阻塞。
    #   没码表时状态列先按缺码渲染，后台预热落盘，下一屏就是准的（推送路径仍阻塞取真码）。
    ctx, err = bor_candidates(k, nonblock=True)
    if err:
        return err
    rows = _store.load(k) if k else []
    # 码表不全时不拿本轮候选改写台账（候选的 code 会退成 M:/L: 占位，把真码擦掉）；
    # 表里已有该图就直接按台账渲染，等后台预热完、下次输入变化再对齐。
    if sync_first and ctx.get("candidates") and (_master_ready() or not rows):
        _store.sync(k, ctx["candidates"])
        rows = _store.load(k)
    payload = _bor_view(k, ctx, rows, nonblock=True)
    if k and fp:
        # 用 sync 之后的指纹绑定：下次进来只要输入没变就命中，不再走进这里
        _fp_now = _bor_input_fp(k) or fp
        if len(_BOR_CACHE) > 8:
            _BOR_CACHE.clear()
        _BOR_CACHE[k] = (_fp_now, payload)
        _bor_disk_put(k, _fp_now, payload)
    return payload


def bor_feed(key, payload):
    """BOM 页「＋投料制程」→ 台账补 **1 道**制程（同名已存在则改它）。

    ★ 2026-12-03 用户口径：「BOM 表 + 制程只能加投料制程」；
      ★ 2026-12-04 修正：「一个投料制程就是一个加工制程，加工制程不允许重复」——
      投料制程不再单独成行，它写的就是 BOR 的那道加工制程（工序排第一道），
      前端/后端都不该再各写一遍。
    """
    k = str(key or "").strip()
    body = payload or {}
    goods = str(body.get("goods_key") or body.get("goods_code") or "").strip()
    if not k or not goods:
        return {"ok": False, "msg": "缺少图纸名或父阶货品"}
    from business_logic import biz_bor_store as _store
    if not _store.ensure_table():
        return {"ok": False, "msg": "BOR 台账建表失败"}
    _mr_name = str(body.get("mr_name") or "").strip()
    _mr_code = str(body.get("mr_code") or "").strip()
    _proc = str(body.get("proc_name") or "").strip()
    _pcode = str(body.get("proc_code") or "").strip()
    try:
        _times = max(1, int(body.get("times") or 1))
    except (TypeError, ValueError):
        _times = 1
    try:
        _up = float(body.get("unit_price") or 0)
    except (TypeError, ValueError):
        _up = 0.0
    # 没带 ERP 工序码/单价时按工序名补齐（与 BOM 加工费同一张价目表）
    if _proc:
        try:
            from backend.bom_process import proc_code_map as _pcm
            _rec = (_pcm() or {}).get(_proc) or {}
            if not _pcode:
                _pcode = str(_rec.get("proc_code") or "").strip()
            if not _mr_code and _mr_name:
                _mr_code = str(_rec.get("mr_code") or "").strip()
        except Exception:                                          # noqa: BLE001
            pass
    if not _up:
        try:
            from business_logic.biz_routing_sync import proc_price_map as _ppm
            _up = float((_ppm() or {}).get(_proc) or 0)
        except Exception:                                          # noqa: BLE001
            _up = 0.0
    base = {
        "goods_key": goods,
        "goods_code": str(body.get("goods_code") or "").strip(),
        "goods_name": body.get("goods_name") or "",
        "part_no": body.get("part_no") or "",
        "drawing_no": body.get("drawing_no") or "",
        "proc_name": _proc, "proc_code": _pcode,
        "mr_code": _mr_code, "mr_name": _mr_name,
    }
    rows = _store.load(k)
    # ★ 2026-12-04：BOM 页装配体的 node_key 是 BLNBJxxx，BOR 台账按**树节点键**
    #   （BTT1174-01）落行 —— 按件号认回来，免得同一个父阶在 BOR 里长出两套。
    if rows and not any(str(r.get("goods_key") or "") == goods for r in rows):
        _pn = str(body.get("part_no") or "").strip()
        for _r in rows:
            if _pn and str(_r.get("part_no") or "") == _pn and _r.get("goods_key"):
                goods = str(_r["goods_key"])
                break
    mine = [r for r in rows if str(r.get("goods_key") or "") == goods
            and not r.get("stale")]
    # ★ 2026-12-04（用户口径「一个投料制程就是一个加工制程，加工制程不允许重复」）：
    #   这里只落**一道**制程 —— BOM 选的投料制程就是 BOR 里的那道加工制程本身，
    #   已有同码制程就改它，绝不另插一条同名加工行（旧实现成对写，页面因此两行同名）。
    _mr_key = _mr_code or (("M:" + _mr_name) if _mr_name else "")
    # ★ 2026-12-06：制程维度改成制程名后，同一父阶允许出现多行同 ERP 码（焊接/管材加工
    #   都是 BLN06）—— 只按码认「第一个」会认错制程。先按名精确匹配，再退回码。
    hit = next((r for r in mine
                if _mr_name and str(r.get("mr_name") or "") == _mr_name), None) \
        or next((r for r in mine if str(r.get("mr_code") or "") == _mr_key), None)
    # ★ 2026-12-04：投料制程只能选父阶**已有**的加工制程，不能新增。
    #   这个接口不再写任何制程行；不存在就明确拒绝，前端改为行内下拉只读选择。
    if not hit:
        return {"ok": False,
                "msg": "投料制程必须是父阶已有的加工制程，不能新增；请先在 BOR 页维护父阶制程"}
    view_ctx, _err = bor_candidates(k)
    if _err:
        return _err
    view = _bor_view(k, view_ctx, _store.load(k))
    view["ok"] = True
    return view



def bor_save(key, payload):
    """保存 BOR 台账的人工调整（制程顺序/加工次数/加工单价/启停/新增行/删除行）。

    ★ 2026-12-03 晚（用户口径「与BOM同步删除，我点保存BOR就同步了」）：
      单独的「与BOM同步」按钮已删掉 —— 保存时就按当前 BOM 结构 + 工艺路线
      对齐一次：新父阶/制程补行、BOM 里没有的自动行直接删掉（人工行保留）。
      删除接口也在这里：前端把要删的行 id 放进 deleted 一起提交。
    """
    k = str(key or "").strip()
    from business_logic import biz_bor_store as _store
    body = payload or {}
    rows = body.get("rows") if isinstance(body, dict) else None
    deleted = body.get("deleted") if isinstance(body, dict) else None
    res = _store.save(k, rows or [], deleted or [])
    if not (res or {}).get("ok"):
        return {"ok": False, "msg": (res or {}).get("msg") or "保存 BOR 失败", "rows": []}
    ctx, err = bor_candidates(k)
    if err:
        return err
    # 保存后立刻对齐：BOM 新增/删除的父阶与制程跟上，页面不需要再点同步
    _diff = _store.sync(k, ctx.get("candidates") or [])
    view = _bor_view(k, ctx, _store.load(k))
    _BOR_CACHE.pop(k, None)   # 保存即失效：下次打开按最新台账重建（也别让旧指针留在内存）
    view["saved"] = res.get("saved") or 0
    view["removed"] = res.get("removed") or 0
    view["diff"] = _diff
    return view


# ---------------------------------------------------------------- 一键推送（按类货品分流）
def _product_code_of(key):
    """本图产品行的 ERP 编号：统一从当前树/产品行取，bom_tree 只作旧快照兜底。

    ★ 2026-11-30：旧实现只读 bom_tree.erp_code。BOM 页保存/缺口处理把码写到
    cad_parse_parts 后，bom_tree 未同步 → push_auto 会把「类货品」误判成标准 BOM
    （或反之）。这里与订单 BOM 同一优先级：当前树产品节点 → 解析行产品行 →
    bom_view.products → bom_tree 快照 → erp_bom_link。
    """
    try:
        tree = _load_tree(key)
        if (tree or {}).get("ok"):
            code = _product_goods_code((tree or {}).get("product") or {})
            if code:
                return code
    except Exception:                                             # noqa: BLE001
        pass
    try:
        from backend import engine_bom as _m
        rec = _m.db_load_parse(key) or {}
        prod = next((p for p in (rec.get("parts") or [])
                     if isinstance(p, dict)
                     and (p.get("_is_product_row") or p.get("goods_type") == 1
                          or str(p.get("part_no") or "").strip() == str(rec.get("product_no") or "").strip())),
                    None)
        code = str((prod or {}).get("erp_material_code") or "").strip()
        if code:
            return code
        bv = rec.get("bom_view") or {}
        for p in (bv.get("products") or {}).values():
            code = str((p or {}).get("erp_material_code") or "").strip()
            if code:
                return code
    except Exception:                                             # noqa: BLE001
        pass
    try:
        from business_logic import biz_erp_order_bom as _ob
        bt = _ob._bom_tree_index(key)
        p = (bt or {}).get("product") or {}
        code = str(p.get("erp_code") or "").strip()
        if code:
            return code
        link = _ob._bom_link_index(key)
        code = _ob._link_code(link, p.get("part_no"), p.get("name"))
        if code:
            return code
    except Exception:                                             # noqa: BLE001
        pass
    return ""


def _if_category_of(code):
    """产品资料的「类货品」标记：erp_goods_info.fIfCategory，1=类 / 0 或空=非类。"""
    if not code:
        return ""
    try:
        from sqlalchemy import text
        from common.master_crud import engine
        with engine().connect() as c:
            row = c.execute(text(
                "SELECT fIfCategory FROM erp_goods_info WHERE fGoodsCode=:c"
            ), {"c": code}).first()
        return str(row[0] or "").strip() if row else ""
    except Exception:                                             # noqa: BLE001
        return ""


def push_auto(key, order_no="", dry_run=False):
    """一键推送：按产品资料的「类货品」标记自动选通道。

    用户口径（2026-11-27）：
      · 产品 ERP 编号是类货品（fIfCategory=1）→ 订单 BOM（OrdBOM_CabinetsInter）
      · 不是类货品（0 / 空）→ 标准 BOM（SFStdBOM）+ 标准 BOR（SFStdBOR）
    标记为空时按「非类」处理，但返回值里带 if_category="" 明示，不静默当类货品。
    """
    code = _product_code_of(key)
    cat = _if_category_of(code)
    base = {"product_code": code, "if_category": cat}
    # ★ 2026-11-30 用户实报「一键推送 test002 等 87 秒后只报 trace」：
    #   一键推送要查 ERP 制程主数据，ERP 断网时旧路径会逐个 60 秒超时。
    #   复用 sfapi_client.ensure_reachable 先做 3 秒 TCP 探测，不可达立即返回
    #   真实原因；ERP 恢复后自动继续，不缓存失败状态。
    try:
        from common import sfapi_client as _sf
        _sf.ensure_reachable(_erp_cfg(), connect_timeout=3.0)
    except Exception as _e:                                          # noqa: BLE001
        _route = "order_bom" if cat == "1" else "std_bom_bor"
        _label = ("订单 BOM（类货品）" if cat == "1"
                  else "标准 BOM + 标准 BOR（非类货品）")
        return dict(base, ok=False, msg="ERP 不可达，已阻止一键推送：%s" % _e,
                    route=_route, route_label=_label)
    if cat == "1":
        from business_logic import biz_erp_order_bom as _ob
        res = _ob.order_bom_push(key, order_no=order_no)
        ok = bool(res.get("ok")) if isinstance(res, dict) else True
        # ★ 2026-11-30（用户实报「一键推送失败：未知原因」）：订单 BOM 的真实
        #   ERP 错误在 result.msg/message/error 里，旧代码只返回 ok，前端拿不到原因。
        _msg = ""
        if isinstance(res, dict):
            _msg = str(res.get("msg") or res.get("message") or res.get("error") or "").strip()
        if not ok and not _msg:
            _msg = "订单 BOM 推送失败（ERP 未返回具体原因）"
        return dict(base, ok=ok, msg=_msg,
                    route="order_bom",
                    route_label="订单 BOM（类货品）", result=res)
    res_bom = push_std_bom(key, dry_run=dry_run)
    res_bor = push_std_bor(key, dry_run=dry_run)
    ok_bom = bool(res_bom.get("ok")) if isinstance(res_bom, dict) else False
    ok_bor = bool(res_bor.get("ok")) if isinstance(res_bor, dict) else False
    # ★ 同上：把失败子项的真实 msg 汇总到顶层，前端不再显示「未知原因」。
    _msgs = []
    if not ok_bom:
        _msgs.append("标准 BOM：" + str((res_bom or {}).get("msg")
                                        or "ERP 未返回具体原因"))
    if not ok_bor:
        _msgs.append("标准 BOR：" + str((res_bor or {}).get("msg")
                                        or "ERP 未返回具体原因"))
    _msg = ("标准 BOM + 标准 BOR 已推送" if ok_bom and ok_bor
            else "；".join(_msgs))
    return dict(base, ok=ok_bom and ok_bor, msg=_msg,
                route="std_bom_bor",
                route_label="标准 BOM + 标准 BOR（非类货品）",
                bom=res_bom, bor=res_bor)
