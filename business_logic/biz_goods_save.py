# -*- coding: utf-8 -*-
"""biz_goods_save —— 手工新增货品资料并推送数夫 ERP（FGData_Inter / PtData_Inter）。

口径（2026-11-05 用户反馈「必填字段没有全」）
--------------------------------------------
    · 接口文档把「标准单位 fStdUnit」「交易单位 fBusinessUnit」列为**必传**：
      名称/代号必须有一项有值；本模块只传代号，所以这两个必须给出可用的单位代号。
    · 手工表单以前只发 8 个字段、且缺 fBusinessUnit / fGoodsOUnit / fSrcType，
      默认值还用了 ERP 不认的 PC / STD —— 推一次错一次。现在缺的字段按
      frontend.biz_erp_push.ERP_DICT 里**实推验证过**的值补齐（SET / 1 / P …），
      与自动推送 parts_to_tbms / products_to_tbms 保持一致。
    · 空字符串一律不上送（保留 ERP 默认值）；必填项在本地就挡下来，
      不带病打到 ERP。单位代号若本地单位字典可用（data/erp_dict.db 有数据），
      会先核对是不是 ERP 里真有的单位 —— 直接挡掉「PC 无效」这类错误。
    · dry_run=True 只构造 payload 不发送，界面「预览请求」用。
    · 本模块只写 ERP，不写本地库。
"""

from __future__ import annotations

import os as _os
import re as _re
import time as _time
import uuid as _uuid

_REQUIRED_LABELS = {
    "fGoodsCode": "货品代号",
    "fGoodsName": "货品名称",
    "fStdUnit": "标准单位",
    "fBusinessUnit": "交易单位",
}

_FIELD_LABELS = {
    "fGoodsCode": "货品代号", "fGoodsName": "货品名称", "fAlias": "别名",
    "fSizeDesc": "规格", "fSortCode": "货品类别", "fClrCode": "颜色代号",
    "fRmQltCode": "材质代号", "fStdUnit": "标准单位", "fBusinessUnit": "交易单位",
    "fGoodsOUnit": "库存单位", "fSrcType": "来源类型", "fRemark": "备注",
    "fEdition": "版本", "fCostMethod": "成本计价方法", "fPurFlag": "采购策略",
    "fProFlag": "生产策略", "fStdToBusUnit": "单位换算比率",
    "fIfCategory": "是否类货品", "fIfUse": "是否启用",
    "fnl": "净长(mm)", "fnw": "净宽(mm)", "fnh": "净高(mm)",
    "fBL": "备长(mm)", "fBW": "备宽(mm)", "fBH": "备厚(mm)",
}

_CODE_RE = _re.compile(r"^[\x21-\x7E]+$")       # ASCII 可见字符，不含空格/中文
_MAX_CODE = 35                                   # 数夫 fGoodsCode 上限

# 手工表单允许上送的字符串字段（顺序即 payload 阅读顺序）
_STR_FIELDS = (
    "fGoodsCode", "fGoodsName", "fAlias", "fEName", "fSizeDesc", "fQuickQuery",
    "fSortCode", "fClrCode", "fClrName", "fRmQltCode", "fRmQltName",
    "fSrcType", "fIfCategory", "fIfUse", "fStdUnit", "fGoodsOUnit",
    "fBusinessUnit", "fBusinessUnitName", "fPurFlag",
    "fEdition", "fFgType", "fDevProperty", "fProFlag", "fCFlag",
    "fCostMethod", "fGrpCode", "fDesignType", "fQCMode", "fRemark",
)
_NUM_FIELDS = (
    "fStdToBusUnit", "fNetWeight", "fGrossWeight", "fOutMultiple",
    "fEconomicQty", "fLT", "fCtnL", "fCtnW", "fCtnH", "fPackCtn", "fPackPcs",
    "fCuft", "fCuM3",
    # ★ 2026-12-04（用户实报「新增的部件 ERP 接口漏传了尺寸 fnl/fnw/fnh」）：
    #   《部件资料保存接口文档-v1》fnl 净长 / fnw 净宽 / fnh 净高（decimal, mm），
    #   fBL 备长 / fBW 备宽 / fBH 备厚。旧表没有这 6 个 → 手工新增部件的报文
    #   永远不带尺寸，ERP 里部件档的净尺寸恒为 0。
    "fnl", "fnw", "fnh", "fBL", "fBW", "fBH",
)

# 尺寸/规格别名：解析与前端用 net_l/net_w/net_h、spec（口径见 common/net_dims.py），
# 接口字段是 fnl/fnw/fnh、fSizeDesc。键先按 lower + 去下划线归一后比较。
_DIM_ALIAS = {
    "netl": "fnl", "netw": "fnw", "neth": "fnh",
    "netlength": "fnl", "netwidth": "fnw", "netheight": "fnh",
    "blankl": "fBL", "blankw": "fBW", "blankh": "fBH",
    "spec": "fSizeDesc", "sizedesc": "fSizeDesc", "specnote": "fSizeDesc",
    "sortcode": "fSortCode",
}

_ENUMS = {
    # ★ 2026-11-05 接口字典实拍：0-自制 1-外购 2-客户提供；生产策略 F/O/P/N。
    "fSrcType": ("0", "1", "2"),
    "fProFlag": ("F", "O", "P", "N"),
    "fIfCategory": ("0", "1"),
    "fIfUse": ("0", "1"),
}

_UNIT_DB = _os.path.join(
    _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
    "data", "erp_dict.db")
# ★ 2026-11-06：_UNIT_DB 已不再使用（单位字典改存 SQL Server 的 erp_dict_unit 表，
#   见 business_logic/biz_erp_dict.py）。常量留着仅为兼容可能有外部脚本引用。


def _s(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    return str(v).strip()


def _erp_dict():
    """与自动推送共用一份实推验证过的默认值；导入失败时用同值兜底。"""
    try:
        from frontend.biz_erp_push import ERP_DICT
        return dict(ERP_DICT)
    except Exception:                                            # noqa: BLE001
        return {
            "std_unit": "SET", "goods_o_unit": "SET", "src_type_part": "0",
            "src_type_prod": "0", "cost_method": "1", "business_unit": "SET",
            "business_unit_name": "", "pur_flag": "P", "std_to_bus_unit": 1,
            "pro_flag": "O",
        }


def unit_dict_codes():
    """本地 ERP 单位字典的代号集合（可选）。没有同步过就返回 None —— 不阻塞任何调用。

    ★ 2026-11-06：数据源从 data/erp_dict.db（SQLite）改为 SQL Server 的
      erp_dict_unit 表（business_logic/biz_erp_dict.py 统一读写）。
    """
    try:
        from business_logic import biz_erp_dict as _dict
        codes = {str(k).strip().upper() for k in (_dict.unit_code_to_name() or {})}
        return codes or None
    except Exception:                                            # noqa: BLE001
        return None


def _check_unit(col, code, codes):
    if not code:
        raise ValueError("缺少必填：%s（%s）" % (_FIELD_LABELS[col], col))
    if codes and code.strip().upper() not in codes:
        raise ValueError("%s「%s」不在 ERP 单位字典里（本地已同步 %d 个）；"
                         "请点「🔄 同步单位字典」后从中选择"
                         % (_FIELD_LABELS[col], code, len(codes)))


def normalize_item(kind, item, erp_dict=None):
    """单条表单 → TbMst 行。纯函数，不碰网络。

    kind='product' 走 FGData_Inter；kind='part' 走 PtData_Inter。
    抛 ValueError 表示必填缺失 / 取值非法（路由层翻成 400，界面直接看原因）。
    """
    if kind not in ("product", "part"):
        raise ValueError("kind 必须是 product 或 part")
    D = erp_dict if erp_dict is not None else _erp_dict()
    raw = {str(k or "").strip(): v for k, v in (item or {}).items() if str(k or "").strip()}
    # 兼容不带 f 前缀的写法（GoodsCode / GoodsName …）
    for k in list(raw):
        if not k.startswith("f") and ("f" + k) in _STR_FIELDS + _NUM_FIELDS:
            raw["f" + k] = raw.pop(k)

    # ★ 2026-12-04（用户实报「新增的部件 ERP 接口漏传了尺寸」）：net_l/net_w/net_h、
    #   spec、sort_code 这类内部/前端字段名与接口字段不同名，进报文前先按别名归一到
    #   fnl/fnw/fnh、fSizeDesc、fSortCode —— 否则尺寸明明有值，报文里就是没这几个键。
    for k in list(raw):
        _tgt = _DIM_ALIAS.get(str(k).lower().replace("_", "").replace("-", ""))
        if _tgt and not _s(raw.get(_tgt)):
            raw[_tgt] = raw[k]

    row = {}
    for col in _STR_FIELDS:
        val = _s(raw.get(col))
        if not val:
            continue
        allowed = _ENUMS.get(col)
        if allowed and val not in allowed:
            raise ValueError("%s（%s）取值「%s」不在允许范围 %s 内"
                             % (_FIELD_LABELS.get(col, col), col, val, "/".join(allowed)))
        row[col] = val

    # ---- 必填自动补齐（与自动推送同一套默认值）----
    # ★ 2026-11-05 用户口径「来源类型得默认自制0」：接口字典 0-自制 1-外购 2-客户提供，
    #   旧默认 1 其实是外购（旧注释写反了）。真外购/客供的行请显式传 fSrcType。
    row.setdefault("fSrcType", D.get("src_type_prod" if kind == "product" else "src_type_part") or "0")
    row.setdefault("fStdUnit", _s(D.get("std_unit")) or "SET")
    row.setdefault("fBusinessUnit", _s(D.get("business_unit")) or "SET")
    # 库存单位没填就跟随标准单位（不要用 ERP_DICT 的 goods_o_unit：那是自动推送按 SET 配的）
    row.setdefault("fGoodsOUnit", row["fStdUnit"])
    row.setdefault("fPurFlag", _s(D.get("pur_flag")) or "P")
    row.setdefault("fIfCategory", "0")
    row.setdefault("fIfUse", "1")
    if kind == "product":
        row.setdefault("fCostMethod", _s(D.get("cost_method")) or "1")
        row.setdefault("fEdition", _time.strftime("%Y.%m"))
        row.setdefault("fCFlag", "0")
        # ★ 2026-11-05 用户口径「生产策略得默认 O-按本订单生产」（fProFlag 必传：
        #   F-按预测计划生产 O-按本订单生产 P-采购 N-不生产）。
        row.setdefault("fProFlag", _s(D.get("pro_flag")) or "O")

    missing = [c for c in _REQUIRED_LABELS if not row.get(c)]
    if missing:
        raise ValueError("缺少必填：%s"
                         % " / ".join(_REQUIRED_LABELS[c] for c in missing))

    # ---- 代号 / 单位校验 ----
    code = row["fGoodsCode"]
    if not _CODE_RE.match(code):
        raise ValueError("货品代号「%s」含中文/空格/特殊字符；ERP 只接受英文字母、"
                         "数字和 -_" % code)
    if len(code) > _MAX_CODE:
        raise ValueError("货品代号长度 %d 超过 ERP 上限 %d 个字符" % (len(code), _MAX_CODE))

    codes = unit_dict_codes()
    _check_unit("fStdUnit", row["fStdUnit"], codes)
    _check_unit("fBusinessUnit", row["fBusinessUnit"], codes)
    if row.get("fGoodsOUnit"):
        _check_unit("fGoodsOUnit", row["fGoodsOUnit"], codes)

    # ---- 数值字段 ----
    for col in _NUM_FIELDS:
        val = _s(raw.get(col))
        if not val:
            continue
        try:
            num = float(val)
        except (TypeError, ValueError):
            raise ValueError("%s（%s）必须是数字，收到「%s」"
                             % (_FIELD_LABELS.get(col, col), col, val))
        row[col] = int(num) if num == int(num) else num
    row.setdefault("fStdToBusUnit", D.get("std_to_bus_unit") or 1)
    if row["fStdToBusUnit"] <= 0:
        raise ValueError("单位换算比率（fStdToBusUnit）必须大于 0")

    # ---- 排序，方便预览时按文档顺序读 ----
    ordered = {k: row[k] for k in _STR_FIELDS + _NUM_FIELDS if k in row}
    return ordered


def build_payload(kind, items, erp_dict=None):
    """表单数组 → 接口请求体（DataId / Datas.TbMst）。"""
    rows = [normalize_item(kind, it, erp_dict=erp_dict) for it in (items or [])]
    if not rows:
        raise ValueError("没有要推送的资料行")
    return {"DataId": _uuid.uuid4().hex, "Datas": {"TbMst": rows}}


def collect_warnings(kind, rows):
    """不阻断、但值得提醒的事情（界面在预览里显示）。"""
    out = []
    for r in rows:
        if not r.get("fSortCode"):
            out.append("%s 没填货品类别（%s 会建成无类别资料，后续做 BOM/算价查不到）"
                       % (r.get("fGoodsCode"), "FGData_Inter" if kind == "product"
                          else "PtData_Inter"))
    return out


def _fill_product_sorts(items, dry_run=False):
    """产品行没填货品类别 → 按名称解析产品类别，判不出兜底「其它」产品类别。

    用户口径（2026-11-05）「得把产品类别传过去」：产品资料必带 fSortCode，
    不许建无类别产品。解析只认产品类别树（fgoodstype=1），与「判不出绑其它」
    既定口径一致；dry_run 只算号不建类（resolve_product_sort_code 内部保证）。
    返回 (items, notes) —— notes 说明每条自动补齐的来源，放进 warnings 展示。
    """
    notes = []
    out = []
    for it in (items or []):
        row = dict(it or {})
        if _s(row.get("fSortCode")):
            out.append(row)
            continue
        nm = _s(row.get("fGoodsName") or row.get("fGoodsCode"))
        try:
            from business_logic.biz_erp_sort_save import resolve_product_sort_code
            code = resolve_product_sort_code(nm, dry_run=dry_run)
        except Exception:                                        # noqa: BLE001
            code = ""
        if code:
            row["fSortCode"] = code
            notes.append("%s 未填产品类别，已按名称解析/兜底绑定 %s" % (nm or "?", code))
        out.append(row)
    return out, notes


def bind_product_codes(items, note="产品资料推送品号回绑"):
    """把推送成功的产品品号（fGoodsCode）绑回本地解析行。

    ★ 2026-11-05（用户实报「产品行 ERP编码 是空的，对应推的品号就是这个ERP编号」）：
      推 ERP 只在数夫建了档，本地 BOM 树产品行 / ERP复核页的 erp_material_code 没人写
      → 界面「ERP编码」列整列空白。按产品名回绑两处（幂等：已有编码不覆盖，
      人工绑定优先）：
        ① erp_bom_link row_key=tree|product|<文件名>›<产品名>（复核页产品行读这里）；
        ② parts 同名顶层行（name=产品名 且 parent 空）的 erp_material_code。
      写库走 biz_erp_autocode.persist_codes —— 与材料推送 bind_rows 同一套动作。

    items: [{fGoodsCode, fGoodsName}] → {ok, files, links, parts, missing, errors}。"""
    rep = {"ok": True, "files": 0, "links": 0, "parts": 0,
           "missing": [], "errors": [], "items": 0}
    try:
        from common.db_common import engine
        from backend import engine_bom as m
        from business_logic import biz_erp_autocode as ac
        from sqlalchemy import text
    except Exception as e:                                       # noqa: BLE001
        return {**rep, "ok": False, "errors": ["依赖载入失败：%s" % e]}
    eng = engine()
    for it in (items or []):
        code = _s(it.get("fGoodsCode"))
        nm = _s(it.get("fGoodsName"))
        if not code or not nm:
            continue
        rep["items"] += 1
        try:
            with eng.connect() as c:
                keys = [str(r[0] or "").strip() for r in c.execute(text(
                    "SELECT pdf_name FROM cad_parse_result WHERE product_name=:n"), {"n": nm})
                    if str(r[0] or "").strip()]
        except Exception as e:                                   # noqa: BLE001
            rep["errors"].append("%s: 查解析记录失败 %s" % (nm, e))
            continue
        if not keys:
            rep["missing"].append(nm)
            continue
        for key in keys:
            try:
                rec = m.db_load_parse(key) or {}
                plist = list(rec.get("parts") or [])
            except Exception as e:                               # noqa: BLE001
                rep["errors"].append("%s: 读解析记录失败 %s" % (key, e))
                continue
            writes = [{"index": i, "code": code,
                       "status": "autocode", "source": "product_push"}
                      for i, p in enumerate(plist)
                      if _s(p.get("name")) == nm and not _s(p.get("parent"))]
            link_writes = [{"tree_key": ("tree|product|%s›%s" % (key, nm))[:255],
                            "code": code, "name": nm, "part_no": "", "seq": 0}]
            try:
                r = ac.persist_codes(key, writes, note=note, link_writes=link_writes,
                                     rec=rec)
                rep["files"] += 1
                rep["links"] += int(r.get("link_written") or 0)
                rep["parts"] += int(r.get("written") or 0)
            except Exception as e:                               # noqa: BLE001
                rep["errors"].append("%s: %s" % (key, e))
    if rep["errors"]:
        rep["ok"] = False
    return rep


def _verify_saved(codes):
    """回读 ERP，确认这些货品代号真的落库；返回缺失的码。

    ★ 2026-12-04（BLNBJ427 实测）：`PtData_Inter` 对个别历史部件会**静默丢弃** ——
      Succeed=True / Status=200，但 `WindowsOpenGoods` 里查不到。只看 Succeed
      会以为建成了，BOM 推送时才发现子件不存在。这里回读一次，缺失的如实写进
      warnings（不自动重推，避免拿错报文盖掉 ERP 现有值）。
    """
    codes = [str(c).strip() for c in (codes or []) if str(c or "").strip()]
    if not codes:
        return []
    try:
        from common import sfapi_client as sf
        from common import master_crud as mc
    except Exception:                                            # noqa: BLE001
        return []
    try:
        rcfg = mc.api_cfg("goods_info", extra_inherit=("username",)) or {}
    except Exception:                                            # noqa: BLE001
        rcfg = {}
    got = set()
    for i in range(0, len(codes), 40):
        _in = ",".join("'%s'" % c.replace("'", "''") for c in codes[i:i + 40])
        try:
            r = sf.get_form_inter_data(
                form_code="POM006_FrmFoolproofRulesSet", inter_code="WindowsOpenGoods",
                return_fields="fGoodsCode", oth_where="a.fGoodsCode IN (%s)" % _in,
                cfg=rcfg or None, include_raw=False)
            if not r.get("ok"):
                return []          # 回读本身失败 → 不当成「缺失」，不制造假告警
            for x in (r.get("rows") or []):
                got.add(str(x.get("fgoodscode") or "").upper())
        except Exception:                                        # noqa: BLE001
            return []
    return [c for c in codes if c.upper() not in got]


def save_goods(kind, items, auth=None, dry_run=False):
    """推送 / 预览。返回 {ok, message, dry_run, payload, erp_response, warnings, error}。"""
    auto_notes = []
    if kind == "product" and items:
        items, auto_notes = _fill_product_sorts(items, dry_run=bool(dry_run))
    payload = build_payload(kind, items)
    rows = payload["Datas"]["TbMst"]
    warnings = collect_warnings(kind, rows) + auto_notes
    code = "FGData_Inter" if kind == "product" else "PtData_Inter"
    base = {"dry_run": bool(dry_run), "mode": "erp_goods",
            "api": {"code": code}, "payload": payload,
            "erp_response": None, "warnings": warnings,
            "row_count": len(rows)}

    if dry_run:
        return {**base, "ok": True,
                "message": "预览：将向 %s 推送 %d 条%s资料（必填已补齐，空字段不上送）"
                           % (code, len(rows), "产品" if kind == "product" else "部件")}

    try:
        from frontend import biz_erp_push as fs
        erp = fs.SoonforERP(auth or fs.auth_from_config())
        resp = erp.push_products(rows) if kind == "product" else erp.push_parts(rows)
    except Exception as e:                                       # noqa: BLE001
        return {**base, "ok": False,
                "message": "调用 ERP %s 失败：%s: %s"
                           % (code, type(e).__name__, str(e)[:300]),
                "error": str(e)[:300]}

    resp = resp if isinstance(resp, dict) else {}
    succeed = resp.get("Succeed")
    status = resp.get("Status")
    err = _s(resp.get("ErrorMessage"))
    ok = _s(succeed).lower() in ("1", "true", "ok", "success")
    if ok:
        msg = "✅ ERP 已接收 %d 条%s资料｜Succeed=%s, Status=%s" % (
            len(rows), "产品" if kind == "product" else "部件", succeed, status)
        # ★ 回读校验：接口说成功不等于落库（PtData_Inter 有静默丢弃的历史档）
        _missing = _verify_saved([r.get("fGoodsCode") for r in rows])
        if _missing:
            warnings = list(warnings) + [
                "⚠ ERP 回读缺失 %d 条：%s —— 接口返回成功但库里查不到"
                "（历史档可能不更新，需改用「货品资料接口 GoodsInter」重推）"
                % (len(_missing), "、".join(_missing[:8]))]
            base["warnings"] = warnings
            base["missing_codes"] = _missing
    else:
        msg = "❌ ERP 未接受：%s｜Succeed=%s, Status=%s" % (
            err or "(无错误信息)", succeed, status)
    return {**base, "ok": ok, "message": msg, "erp_response": resp,
            "response": resp,
            "error": "" if ok else (err or "ERP 返回失败")}
