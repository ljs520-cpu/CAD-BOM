# -*- coding: utf-8 -*-
"""BOM 核心流程路由：历史记录、估价、BOM 树、确认操作。"""
import copy
import json
import os
import logging
import re
from itertools import islice
from typing import Dict, Any, List
from urllib.parse import quote

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from backend.utils import build_vlm_client as _build_vlm_client

router = APIRouter(prefix="/api", tags=["BOM核心"])
_log = logging.getLogger(__name__)

# 共享对象（由主文件启动后注入）
m = None  # 引擎实例
_state = None  # 全局状态
_valuation_list = None  # 估价列表函数
_valuation_for = None  # 单张估价函数
_valuation_from_quote = None  # 单张估价：读已落库报价快照
_no_record_msg = None  # 无记录错误提示函数
_load_parse_record = None  # 加载解析记录函数
_normalize_record = None  # 记录归一化函数
_validate_record_save = None  # 保存校验函数
_persist_record_save = None  # 保存持久化函数
_ds = None  # 图纸状态模块
_cfm = None  # 确认模块
_confirm_fn = None  # 主文件「人工确认/修正 BOM 行」完整实现
_confirm_gaps_fn = None  # 主文件「缺口确认→状态推进」完整实现
_record_full_fn = None   # 完整版 record()（含 tree/images_info/stats/gaps），由 web_api 注入
_build_tree_for = None   # 主文件按 key 重建产品树的唯一入口（导出要用它取 product/parts）


def inject_core(engine, state, valuation_list, valuation_for, no_record_msg,
                load_parse_record=None, normalize_record=None,
                validate_record_save=None, persist_record_save=None,
                ds=None, cfm=None, confirm_fn=None,
                confirm_gaps_fn=None, record_full=None, build_tree_for=None,
                valuation_from_quote=None):
    """主文件启动后调用，注入核心依赖。"""
    global m, _state, _valuation_list, _valuation_for, _no_record_msg
    global _load_parse_record, _normalize_record, _validate_record_save, _persist_record_save
    global _ds, _cfm, _confirm_fn, _confirm_gaps_fn, _record_full_fn
    global _build_tree_for, _valuation_from_quote
    m = engine
    _state = state
    _valuation_list = valuation_list
    _valuation_for = valuation_for
    _valuation_from_quote = valuation_from_quote
    _no_record_msg = no_record_msg
    _load_parse_record = load_parse_record
    _normalize_record = normalize_record
    _validate_record_save = validate_record_save
    _persist_record_save = persist_record_save
    _ds = ds
    _cfm = cfm
    _confirm_fn = confirm_fn
    _confirm_gaps_fn = confirm_gaps_fn
    _record_full_fn = record_full
    _build_tree_for = build_tree_for


# ---------- 历史记录 / 估价列表 ----------
@router.get("/history")
def history(refresh: int = 0):
    """解析历史列表（界面「历史记录」页用）。"""
    return _valuation_list(refresh=bool(refresh))


@router.get("/valuations")
def valuations(refresh: int = 0):
    """已解析图纸的估价汇总（首页看板用）。"""
    return _valuation_list(refresh=bool(refresh))


@router.get("/valuation/{key}")
def valuation_one(key: str, refresh: int = 0):
    """单产品估价：默认优先读已落库报价快照（毫秒级、不重跑建树）。

    ★ 2026-11-24（用户实报「读取数据太久了」）：本接口原先每次都
      `_valuation_for(key)` → build_tree（冷态还含模板/部件名 AI 匹配，实测
      1.9~29s）；而 BOM 页打开时 `loadHistory()` 会无条件顺带触发它，和
      `/api/cad_parse_parts/tree` 抢 CPU/数据库，实测两请求并发时 tree 从
      0.4s 拖到 6s。报价结果本来已存 `quote_result`，默认直接读快照；
      只有显式 `?refresh=1` 才走实时重算。
    """
    try:
        rec = m.db_load_parse(key)
    except Exception as e:
        raise HTTPException(500, f"读取解析记录失败：{e}")
    if not rec:
        raise HTTPException(404, _no_record_msg(key))
    if not refresh and _valuation_from_quote:
        try:
            from business_logic.biz_cost_quote import list_quotes
            q = next((x for x in list_quotes()
                      if str(x.get("pdf_name") or "") == key), None)
            if q:
                return _valuation_from_quote(key, q)
        except Exception as e:                                    # noqa: BLE001
            _log.warning("[valuation] 读报价快照失败，退实时重算：%s", e)
    return _valuation_for(key)


# ---------- 记录操作 ----------
@router.post("/record/{key}/requote")
def requote(key: str, body: dict = None):
    """重新算价并落库：把总价与明细快照覆盖写进 quote_result。"""
    from business_logic import biz_cost_quote as qt
    body = body or {}
    actor = str(body.get("actor") or "界面")
    try:
        q = qt.save_quote(key, actor=actor, note="界面手动重新算价")
        if not q.get("ok"):
            return {"ok": False, "error": q.get("error", "重新算价失败")}
        # 2026-11-21：把算术校验矛盾透出给界面（此前 arith 结论被丢弃，
        #   带矛盾的报价也回「✅ 已重新算价入库」）
        return {"ok": True, "total": q.get("total"),
                "arithmetic_errors": q.get("arithmetic_errors") or [],
                "msg": qt.quote_receipt_message(q, prefix="✅ 已重新算价入库")}
    except Exception as e:
        return {"ok": False, "error": f"重新算价失败：{e}"}


@router.post("/record/{key}/order-no")
def record_order_no(key: str, body: dict = None):
    """设置图纸订单号（落库 drawing_master，空串表示清空）。

    ★ 2026-11-25（用户实报「填了订单号页面还是空」）：订单号落在 drawing_master，
    但 BOM 树接口 /api/cad_parse_parts/tree 有 1800s 缓存（cad_tree_v7:<key>），
    不清缓存的话页头 summary 还在用旧值（订单号为空）→ 保存成功却看不见。
    写成功后必须把该图的树缓存删掉，下一次读才会带新订单号。
    ★ 2026-11-30（用户实报「test1 改成 test 保存后页面还是 test1」）：树缓存键
    已升到 cad_tree_v14:<key>，旧代码只清 v3/v7 → 保存成功但页面读旧缓存。
    这里统一清掉记录缓存 + 所有现役树缓存键；v14 的签名同时纳入订单号，
    即使漏清也会因签名变化自动失效。
    """
    body = body or {}
    try:
        ok = m.save_drawing_order_no(key, str(body.get("order_no", "")),
                                     src="界面手工录入")
        if not ok:
            return {"ok": False, "error": "订单号落库失败"}
        try:
            from business_logic.biz_cache import cache_delete as _cd
            # 记录缓存（/api/record/{key}）不把订单号计入签名，必须显式删
            _cd(str(key))
            for _ck in ("cad_tree_v3:", "cad_tree_v7:", "cad_tree_v14:"):
                _cd(_ck + str(key))
        except Exception:                                        # noqa: BLE001
            pass
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.get("/bom-trees")
def bom_trees():
    """BOM 树列表（已存档的）。"""
    try:
        from business_logic.biz_bom_sheet_export import list_trees
        return {"ok": True, "rows": list_trees()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.get("/quote/{key}")
def quote_detail(key: str):
    """报价明细快照。"""
    try:
        rec = m.db_load_parse(key)
    except Exception as e:
        raise HTTPException(500, f"读取解析记录失败：{e}")
    if not rec:
        raise HTTPException(404, _no_record_msg(key))
    return _valuation_for(key)


@router.get("/quotes")
def quotes_list():
    """报价列表。"""
    return _valuation_list(refresh=False)


# ---------- BOM 操作类 ----------
@router.get("/record/{key}")
def record_detail(key: str):
    """单条解析记录详情。"""
    # 优先走完整版（含 tree/images_info/stats/gaps）——由 web_api.record 注入
    if _record_full_fn is not None:
        return _record_full_fn(key)
    try:
        rec = _load_parse_record(key)
        if not rec:
            raise HTTPException(404, _no_record_msg(key))
        parts, asms, changed = _normalize_record(key, rec)
        return {"ok": True, "key": key, "record": rec, "parts": parts, "assemblies": asms}
    except HTTPException:
        raise
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.post("/record/{key}/save")
def record_save(key: str, body: dict):
    """整份 BOM（部件行 + 装配结构）回写落库，支持增行/删行/改字段。"""
    try:
        rec, cleaned, asm_rows = _validate_record_save(key, body)
        by = str((body or {}).get("by") or "").strip()
        out = _persist_record_save(key, rec, cleaned, asm_rows, by=by)
        return {"ok": True, "rows": out["n_parts"], "added": out["added"],
                "changed": out["changed"], "deleted": out["deleted"],
                "assemblies": out["n_asms"],
                "status": _ds.get_status(key) if _ds else None,
                "master_msg": out.get("master_msg", ""),
                "prov_msg": out["prov_msg"],
                "quote_msg": out["quote_msg"],
                "tree_msg": out["tree_msg"],
                "n_samples": out.get("n_samples", 0),
                "quality": _cfm.quality_report(out.get("parts") or []) if _cfm else None,
                "warns": out["warns"]}
    except HTTPException:
        raise
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.post("/record/{key}/gap-fill-log")
def record_gap_fill_log(key: str, body: dict = None):
    """补缺口审计记录：字段 old/new + 物料单价变化，落 gap_fill_log。"""
    from backend import gap_fill_log as _gfl
    try:
        return _gfl.record(key, body or {})
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.get("/record/{key}/gap-fill-logs")
def record_gap_fill_logs(key: str, limit: int = 20):
    """读取某张图纸最近 N 条补缺口记录。"""
    from backend import gap_fill_log as _gfl
    try:
        return _gfl.list_records(key, limit=limit)
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.post("/record/{key}/delete")
def record_delete(key: str):
    """删除解析记录。"""
    try:
        m.db_delete_parse(key)
        return {"ok": True, "msg": "记录已删除"}
    except Exception as e:
        return {"ok": False, "error": f"删除失败：{e}"}


@router.post("/record/{key}/confirm")
def record_confirm(key: str, body: dict = None):
    """人工确认/修正 BOM 行（委托主文件完整实现）。"""
    if _confirm_fn is None:
        raise HTTPException(501, "BOM 确认实现未注入")
    return _confirm_fn(key, body or {})


@router.get("/erp/code_candidates")
def erp_code_candidates(q: str = "", goods_type: int = 0, limit: int = 60):
    """规则弹窗的 ERP 编号候选：只读本地同步表/物料快照，不调 ERP 接口。"""
    from business_logic.biz_erp_code_match import search_erp_codes
    try:
        return search_erp_codes(q=q, goods_type=goods_type, limit=limit)
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"ERP编号候选读取失败：{e}")


@router.get("/material/search")
def material_search(q: str = "", limit: int = 100, page: int = 1):
    """物料库搜索（供 BOM 材质列 / 缺口弹窗选择物料）。

    2026-11-30：支持分页懒加载（page 从 1 开始，limit 默认 100、上限 200），
    返回真实 total，前端滚动到底继续取下一页；不再固定只给 30 条。
    """
    from backend.bom_master_data import material_db, refresh_material_db_if_changed

    # ★ 2026-11-28：物料库被外部清空/重灌（后台直接改库、ERP 同步）时，
    #   material_db() 的单例不会自己失效，选择器仍会返回旧 12 万行。
    #   这里读前比对一次轻量签名（行数 + MAX(updated_at)），变了才整表重载。
    try:
        refresh_material_db_if_changed()
    except Exception:                                             # noqa: BLE001
        pass

    term = str(q or "").strip().lower()
    try:
        lim = max(1, min(int(limit or 100), 200))
    except (TypeError, ValueError):
        lim = 100
    try:
        pg = max(1, int(page or 1))
    except (TypeError, ValueError):
        pg = 1
    try:
        rows = material_db().rows or {}
    except Exception as e:                                        # noqa: BLE001
        raise HTTPException(500, f"物料库读取失败：{e}")

    def _row(key, d):
        d = d or {}
        k = str(key or "").strip()
        nm = str(d.get("name") or "").strip()
        return {
            "match_key": k,
            "name": nm or k,
            "material_code": str(d.get("material_code") or "").strip(),
            "category": str(d.get("category") or "").strip(),
            "price": d.get("price"),
            "price_unit": str(d.get("price_unit") or "").strip(),
            "usage_unit": str(d.get("usage_unit") or "").strip(),
            "purchase_unit": str(d.get("purchase_unit") or "").strip(),
            "spec_note": str(d.get("spec_note") or "").strip(),
            # ★ 2026-11-28（用户实报「选材料有尺寸和价格，没带回树表」）：
            #   选择器/回填都要尺寸与板厚，这里把物料库的长宽高/标准厚一并返回。
            "std_thickness": d.get("std_thickness"),
            "length_mm": d.get("length_mm"),
            "width_mm": d.get("width_mm"),
            "height_mm": d.get("height_mm"),
        }

    start = (pg - 1) * lim
    if not term:
        total = len(rows)
        out = [_row(k, v) for k, v in islice(rows.items(), start, start + lim)]
        return {"ok": True, "rows": out, "total": total, "q": term, "page": pg,
                "limit": lim}

    # 有关键词：全量匹配后按「键前缀 → 名称命中 → 键名」排序，再做分页。
    # 物料库 3.6 万行仍在内存里扫；先只保存命中的 (key, row) 再排序切片，
    # 避免每页都把上万条完整字典复制一遍。
    hits = []
    for key, row in rows.items():
        d = row or {}
        k = str(key or "").strip()
        nm = str(d.get("name") or "").strip()
        code = str(d.get("material_code") or "").strip()
        if term not in ("%s %s %s" % (k, nm, code)).lower():
            continue
        hits.append((k, d))
    hits.sort(key=lambda p: (0 if p[0].lower().startswith(term) else 1,
                             0 if term in str((p[1] or {}).get("name") or "").lower() else 1,
                             p[0]))
    total = len(hits)
    out = [_row(k, d) for k, d in hits[start:start + lim]]
    return {"ok": True, "rows": out, "total": total, "q": term,
            "page": pg, "limit": lim}


@router.get("/record/{key}/fill-material/candidates")
def record_fill_material_candidates(key: str):
    """列出可填基材的自制板件 + 板上出现过的板厚。"""
    try:
        rec = _load_parse_record(key)
        parts, _asms, _chg = _normalize_record(key, rec)
        from business_logic import biz_base_material as _bm
        cands = _bm.panel_candidates(parts)
        return {"ok": True, "key": key, "candidates": cands,
                "thicknesses": _bm.available_thicknesses(parts),
                "parents": sorted({c["parent"] for c in cands if c["parent"]})}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.get("/record/{key}/ai-quality")
def record_ai_quality(key: str):
    """AI 识别质量报告。"""
    try:
        from business_logic import biz_confirm as _cfm_mod
        rec = _load_parse_record(key)
        parts, _asms, _chg = _normalize_record(key, rec)
        return {"ok": True, "quality": _cfm_mod.quality_report(parts)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.post("/record/{key}/provision-gaps")
def record_provision_gaps(key: str):
    """把 BOM 里缺的基础数据（材料/单位/工序）同步进主数据。"""
    try:
        rec = _load_parse_record(key)
        parts, _asms, _chg = _normalize_record(key, rec)
        rep = m.provision_drawing_gaps(parts, owner_code=key, owner_type="drawing", derive_first=True)
        n_m = int(rep.get("materials", 0) or 0)
        n_u = int(rep.get("units", 0) or 0)
        n_p = int(rep.get("processes", 0) or 0)
        msg = (f"已同步进基础数据：物料 {n_m} · 换算 {n_u} · 工序 {n_p}（红标待补单价）"
               if (n_m or n_u or n_p) else "基础数据已覆盖该 BOM，无需新增")
        return {"ok": True, "msg": msg, "report": rep}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.post("/record/{key}/confirm-gaps")
def record_confirm_gaps(key: str, body: dict = None):
    """确认数据缺口并推进状态（委托主文件完整实现）。"""
    if _confirm_gaps_fn is None:
        raise HTTPException(501, "缺口确认实现未注入")
    return _confirm_gaps_fn(key)


@router.get("/drawing-context/{key}")
def drawing_context(key: str):
    """图纸上下文信息（用于确认页侧边栏）。"""
    try:
        rec = _load_parse_record(key)
        if not rec:
            raise HTTPException(404, _no_record_msg(key))
        return {"ok": True, "key": key, "filename": rec.get("filename", ""),
                "drawing_no": rec.get("drawing_no", ""),
                "parse_mode": rec.get("parse_mode", ""),
                "created_at": rec.get("created_at", "")}
    except HTTPException:
        raise
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ---------- BOM 树操作 ----------
@router.get("/bom/{key}")
def bom_detail(key: str):
    """BOM 树详情。"""
    try:
        rec = _load_parse_record(key)
        if not rec:
            raise HTTPException(404, _no_record_msg(key))
        parts, asms, changed = _normalize_record(key, rec)
        # ★ 2026-11-16 修复：原先只回 parts/assemblies，前端 loadBomTree 读 r.count
        #   → 状态栏恒显示「树状表已入库 undefined 行」。改从 bom_tree 表读真实行数/
        #   确认状态（load_tree 一次查询，实测 0.3s），没有入库时回落未入库文案。
        tree_info = {}
        try:
            from business_logic import biz_bom_sheet_export as bt
            tree_info = bt.load_tree(key) or {}
        except Exception as _e:                              # noqa: BLE001
            print("[warn] 读 bom_tree 统计失败（不阻断详情）：%s: %s"
                  % (type(_e).__name__, _e))
        return {"ok": True, "key": key, "parts": parts, "assemblies": asms,
                "count": int(tree_info.get("count") or 0),
                "confirmed": bool(tree_info.get("confirmed")),
                "confirmed_by": str(tree_info.get("confirmed_by") or "")}
    except HTTPException:
        raise
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.get("/bom/{key}/tree_status")
def bom_tree_status(key: str):
    """状态标签专用轻量接口：只跑一条聚合 SQL。

    不能复用 bom_detail：那条要 _load_parse_record + _normalize_record，再把
    bom_tree 全表行读回来（实测这个标签原本要 1s 级、重记录更久），
    而前端只是显示「已入库 N 行 / 未入库」。
    """
    try:
        from business_logic import biz_bom_sheet_export as bt
        info = bt.tree_status(key)
        if not info:
            return {"ok": True, "key": key, "stored": False, "count": 0,
                    "confirmed": False, "confirmed_by": ""}
        info.setdefault("stored", True)
        info["ok"] = True
        info["key"] = key
        return info
    except Exception as e:                                       # noqa: BLE001
        _log.warning("[bom/tree_status] 读取失败 key=%s err=%r", key, e)
        return {"ok": False, "error": str(e)}


@router.post("/bom/{key}/save")
def bom_save(key: str, body: dict = None):
    """保存 BOM 树。"""
    body = body or {}
    try:
        from business_logic import biz_bom_sheet_export as bt
        result = bt.save_tree(key, rows=body.get("rows", []), actor=body.get("by", ""))
        return {"ok": True, "saved": result}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.post("/bom/{key}/confirm")
def bom_confirm(key: str, body: dict = None):
    """确认 BOM 树。"""
    body = body or {}
    try:
        from business_logic import biz_bom_sheet_export as bt
        bt.confirm(key, actor=body.get("by", ""))
        return {"ok": True, "msg": "BOM 已确认"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.post("/bom/{key}/material-create")
def bom_material_create(key: str, body: dict = None):
    """缺口面板「＋新增」：把物料写进本地物料主档（material_master），只新增不覆盖。

    ★ 2026-11-28（用户口径「新增材料必须分类；字段太少；ERP 编号一次性保存批量回填」）：
      物料库没有的物料，前端在缺口面板里填名称/分类/规格/材质/厚度/单位/单价/供应等 →
      这里建档；sort_code 是硬门槛。ERP 编号可留空，由「一次性保存全部」统一取号建档。
    """
    import hashlib

    from sqlalchemy import text as _txt

    from common import master_crud as _mc

    b = body or {}
    name = str(b.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "物料名称不能为空")

    # ★ 2026-11-28（用户口径「新增材料必须选分类，ERP 编号在一次性保存时批量取号」）：
    #   分类是本接口的硬门槛。旧调用可能只带 category（名称/历史占位），
    #   这里只在它看起来像分类编号时兼容为 sort_code，绝不能把「板材」当编号。
    import re as _re
    sort_code = str(b.get("sort_code") or "").strip().upper()
    category = str(b.get("category") or "").strip()
    if not sort_code and category and _re.fullmatch(r"[A-Za-z0-9_-]{2,32}", category):
        sort_code = category.upper()
    if not sort_code:
        raise HTTPException(400, "请选择物料分类（ERP 分类编号）")
    if not category:
        try:
            from business_logic import biz_erp_autocode as _ac
            _idx = _ac.sort_index() or {}
            category = str((_idx.get("code2name") or {}).get(sort_code) or "").strip()
        except Exception:                                        # noqa: BLE001
            category = ""
    if not category:
        category = sort_code

    code = str(b.get("code") or "").strip()
    mk = str(b.get("match_key") or code
             or ("LM" + hashlib.md5(name.encode("utf-8")).hexdigest()[:10].upper())).strip()
    spec = str(b.get("spec") or b.get("spec_note") or "").strip()
    # ★ 2026-11-28（用户口径「前端显示单位名称，入库存单位编码」）：
    #   前端下拉回传的已经是编号；兼容旧调用直接传「件/个」时仍归一成 piece。
    from business_logic import biz_unit as _bu
    _unit_raw = str(b.get("usage_unit") or b.get("unit") or "piece").strip() or "piece"
    unit = _bu.to_code(_unit_raw) or _unit_raw
    _punit_raw = str(b.get("purchase_unit") or unit).strip() or unit
    purchase_unit = _bu.to_code(_punit_raw) or _punit_raw

    def _num(v, default=None):
        if v is None or str(v).strip() == "":
            return default
        try:
            return float(str(v).replace(",", "").strip())
        except (TypeError, ValueError):
            return default

    price = _num(b.get("price"), 0.0) or 0.0
    density = _num(b.get("density"))
    std_thickness = _num(b.get("std_thickness") or b.get("thickness"))
    length_mm = _num(b.get("length_mm"))
    width_mm = _num(b.get("width_mm"))
    height_mm = _num(b.get("height_mm"))
    brand = str(b.get("brand") or "").strip()
    finish = str(b.get("finish") or "").strip()
    supplier = str(b.get("supplier") or "").strip()
    price_basis = str(b.get("price_basis") or "").strip()

    try:
        with _mc.engine().begin() as tx:
            hit = tx.execute(_txt("SELECT TOP 1 name, material_code FROM material_master WHERE match_key=:k"),
                             {"k": mk}).first()
            if hit:
                return {"ok": True, "exists": True, "match_key": mk,
                        "name": str(hit[0] or name), "sort_code": sort_code,
                        "category": category,
                        "material_code": str(hit[1] or "").strip(),
                        "msg": "物料键已存在，直接复用"}
            tx.execute(_txt("""
                INSERT INTO material_master
                    (match_key, name, price, usage_unit, purchase_unit, price_unit,
                     category, sort_code, spec_note, material_code, brand,
                     std_thickness, finish, supplier, price_basis, density,
                     length_mm, width_mm, height_mm, created_at, updated_at)
                VALUES (:k, :n, :p, :u, :pu, :pu,
                        :c, :sc, :s, :code, :brand,
                        :th, :fin, :sup, :pb, :den,
                        :len, :wid, :hgt, GETDATE(), GETDATE())
            """), {"k": mk, "n": name, "p": price, "u": unit, "pu": purchase_unit,
                   "c": category, "sc": sort_code, "s": spec, "code": code,
                   "brand": brand, "th": std_thickness, "fin": finish,
                   "sup": supplier, "pb": price_basis, "den": density,
                   "len": length_mm, "wid": width_mm, "hgt": height_mm})
    except Exception as e:                                       # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}

    # ★ 2026-11-27（用户实报「速度太慢」）：新行只就地插进内存物料库，
    #   不再 reset_material_db() 整表重载 12.3 万行（实测 ~3.5s）。
    try:
        from backend.bom_master_data import add_material_row as _add_material_row
        _add_material_row({
            "key": mk, "name": name, "price": price,
            "price_unit": purchase_unit, "usage_unit": unit, "purchase_unit": purchase_unit,
            "category": category, "sort_code": sort_code, "spec_note": spec,
            "material_code": code, "brand": brand, "std_thickness": std_thickness,
            "finish": finish, "supplier": supplier, "price_basis": price_basis,
            "density": density, "length_mm": length_mm, "width_mm": width_mm,
            "height_mm": height_mm,
        })
    except Exception as e:                                       # noqa: BLE001
        print("[warn] 新增物料后增量刷新物料库失败：%s: %s" % (type(e).__name__, e))
    return {"ok": True, "exists": False, "match_key": mk, "name": name,
            "sort_code": sort_code, "category": category, "material_code": code,
            "unit": unit, "purchase_unit": purchase_unit, "price": price,
            "msg": "物料已写入本地物料主档；ERP 编号留待一次性保存批量取号"}


@router.get("/bom/{key}/export")
def bom_export(key: str, fmt: str = "xlsx"):
    """导出 BOM 为 Excel（分层BOM / 按部件汇总 / 工序汇总 / 数据缺口）。

    ★ 2026-11-16 修复两处实报故障：
      ① 原先写 bt.export_excel(key)，而签名要 4 个参数 → 每次点导出都
         TypeError「export_excel() missing 3 required positional arguments」，
         导出 100% 失败。现在按 BOM 确认页同一口径取 product/parts/missing。
      ② 成功时也只回 file/msg，而前端要 r.name / r.url 才会触发下载
         → 即使生成成功，浏览器也没动静。现在补 name/url。
    """
    try:
        from business_logic import biz_bom_sheet_export as bt
        from backend import bom_gap as _gap
        if _build_tree_for is None:
            return {"ok": False, "error": "导出未就绪：build_tree_for 未注入"}
        product, parts = _build_tree_for(key)
        missing = _gap.check_data_gaps(parts)
        file_path = bt.export_excel(key, product, parts, missing)
        name = os.path.basename(file_path)
        return {"ok": True, "file": file_path, "name": name,
                "url": "/api/bom/%s/export-file" % quote(str(key), safe=""),
                "msg": "导出成功"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@router.get("/bom/{key}/export-file")
def bom_export_file(key: str):
    """下载导出的 Excel。

    ★ 2026-11-16：不走 /files 静态挂载 —— Starlette StaticFiles 对中文路径
      （「亚振无锡项目图纸_BOM.xlsx」「导出」目录）解码不稳，会 404 或 400，
      项目里图纸大图已因此改用显式 FileResponse。导出文件同样走显式返回。
    """
    try:
        from fastapi.responses import FileResponse
        from business_logic import biz_bom_sheet_export as bt
        p = bt.export_path(key)
        if not p or not os.path.isfile(p):
            raise HTTPException(404, "导出文件不存在，请先点「导出 Excel」")
        return FileResponse(
            p, filename=os.path.basename(p),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, "下载失败：%s" % e)


@router.post("/record/{key}/translate-specs")
def translate_specs(key: str):
    """✨ AI 翻译规格：用 VLM 把 BOM 各部件的 spec 特殊符号/专业用词翻成人话（保数字）。"""
    client, err = _build_vlm_client(m)
    if client is None:
        raise HTTPException(400, "未配置 VLM 模型，无法翻译规格（请在「配置」页填 base_url/model，并确保 api_key 环境变量已设置）："
                                 + (err or ""))
    rec = m.db_load_parse(key) or {}
    parts = rec.get("parts") or []
    if not parts:
        return {"ok": True, "key": key, "translated": 0, "msg": "该记录没有部件可翻译"}
    translated = 0
    for p in parts:
        raw = str(p.get("spec") or "").strip()
        if not raw:
            continue
        new = m.ai_translate_spec(client, raw,
                                  {"name": p.get("name"), "material": p.get("material"),
                                   "part_no": p.get("part_no")})
        if new and new != raw:
            p["spec"] = new
            translated += 1
    m.db_save_parse(key,
                    pdf_path=rec.get("pdf_path", ""),
                    product_name=rec.get("product_name", ""),
                    product_no=rec.get("product_no", ""),
                    img_dir=rec.get("img_dir", ""),
                    page_count=rec.get("page_count") or 0,
                    parts=parts,
                    assemblies=rec.get("assemblies"),
                    source=rec.get("source", ""),
                    register_drawing=False)
    return {"ok": True, "key": key, "translated": translated,
            "msg": f"✅ 已用 AI 翻译 {translated} 行规格（特殊符号/专业用词 → 人话，尺寸数字保留）"}


class _NodePatchIn(BaseModel):
    node_key: str = Field(..., description="唯一行键（bom_tree 生成）")
    fields: Dict[str, Any] = Field(..., description="要回写的字段字典")


@router.post("/bom/{key}/node_fields")
def bom_node_fields(key: str, body: _NodePatchIn):
    """把前端编辑的单节点字段回写到 parts_json。"""
    ALLOW = {"tech_requirement", "process_requirement", "note"}
    fields = {k: v for k, v in (body.fields or {}).items() if k in ALLOW}
    if not fields:
        raise HTTPException(400, f"只允许改 {sorted(ALLOW)} 里的字段")

    try:
        from sqlalchemy import text as _t
        from common.db_common import engine
        with engine().begin() as c:
            row = c.execute(_t("SELECT parts_json FROM cad_parse_result WHERE pdf_name=:k"),
                            {"k": key}).fetchone()
            if not row:
                raise HTTPException(404, f"图纸 {key} 没有解析记录")
            parts = json.loads(row.parts_json or "[]")

            def _patch(nodes):
                for n in nodes:
                    if str(n.get("node_key") or "") == body.node_key:
                        for k, v in fields.items():
                            n[k] = str(v) if v is not None else ""
                            if k == "tech_requirement":
                                n["tech_requirements"] = [x.strip() for x in str(v or "").split("；") if x.strip()]
                            elif k == "process_requirement":
                                n["process_requirements"] = [x.strip() for x in str(v or "").split("；") if x.strip()]
                        return True
                    sub = n.get("children") or []
                    if _patch(sub):
                        return True
                return False

            found = _patch(parts)
            if not found:
                raise HTTPException(404, f"没找到 node_key={body.node_key} 的节点")
            c.execute(_t("UPDATE cad_parse_result SET parts_json=:pj WHERE pdf_name=:k"),
                      {"pj": json.dumps(parts, ensure_ascii=False), "k": key})
        return {"ok": True, "patched": body.node_key, "fields": list(fields)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f"回写节点字段失败：{type(e).__name__}: {e}")


@router.post("/record/{key}/fill-material")
def record_fill_material(key: str, body: dict):
    """批量回填基材（材质）到自制板件行 —— 只补空、只补板件、留痕来源。"""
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
        report["saved"] = {"n_parts": out["n_parts"], "status": _ds.get_status(key) if _ds else None,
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


# ============ BOM 规则引擎 API ============
# 注意：路由顺序很重要——具体路径要放在参数路径前面，否则会被 {category} 匹配掉

# 参数型分类（键值对参数，非规则列表）。前端 PARAM_CATS 与这里必须一致。
# ★ 2026-11-16 审查后仅保留业务代码真实消费的类别；删掉 0 引用的
#   global_settings / vlm_rules / product_group_rules。
# ★ 2026-11-26 恢复 skill_match_rules：列表型，由 biz_skill_match 真实消费，
#   解析前按文件名 / 图纸类型自动选默认专家；不是参数型，不能放进 PARAM_CATS。
# ★ 2026-11-23 合并：删除 dimension_rules（与 dim_chain_rules 重复）与 cabinet_rules
#   （柜体展开规则）。尺寸容差/接缝统一读 dim_chain_rules；柜体展开只保留模块默认值。
PARAM_CATS = ("cad_geom_rules", "cabinet_rules", "confirm_rules",
              "panel_face_rules", "dim_chain_rules", "manual_confirm_rules")


# 2026-11-19（用户口径「用简短的大白话来描述」）：每条内置规则一句话说明。
# 只讲这条规则管什么、影响哪一步，不出现模块名/函数名/参数名。
_PLAIN_ROLE = {
    "X02": "图上的尺寸标注串成一套尺寸时，允许的误差和接缝上下限。",
    "X03": "没写截面形状时按材质猜：板、方管、圆管还是棒料，形状不同重量算法不同。",
    "X04": "认定哪些材质属于金属型材；认不出时记缺口，不按件数硬算钱。",
    "X05": "每种形状怎么算重量（板按长宽厚，管按周长和壁厚）。",
    "X06": "各种材料的密度值，重量等于体积乘密度。",
    "X07": "看部件叫什么名字决定走哪套工序；两条规则冲突时排在前面的生效。",
    "X08": "部件名字认不出时给的最少一套工序，宁可少算也不乱加。",
    "X09": "名字或工艺里出现喷塑、电镀这类词，只走表面处理，不重复算机加工。",
    "X10": "数量少走激光数控，数量大改模具冲压，单件更便宜；这一步对加工费影响最大。",
    "X11": "模型给出的工序名必须在工序库里，库里没有的不算钱，免得白算。",
    "X12": "下料图、展开图上不会有折弯焊接，这类图上出现这些工序一律不采纳。",
    "X14": "标题栏上的标签对应 BOM 的哪一列（产品编号、名称、材料、规格、版次、比例）。",
}


@router.get("/rule_catalog/code_builtin")
def get_rule_catalog_code_builtin():
    """「解析规则」页 · 代码内置规则常量（未进审计目录 85 条的那部分）。

    ★ 2026-11-17（用户问「是不是还有代码没提炼成规则」）：答案是**有**，而且量不小。
    这些常量一直在跑、一直影响 BOM，但在任何页面上都看不到，用户只能看代码猜。
    这里一次性列全：值从模块**实读**（不手抄，避免页面写的和实际跑的不是一个数）。

    返回每条：id / name / role / value（当前真实取值）/ location（文件:行号）/
              editable（能否前端改）/ stage（所属业务阶段）
    """
    out: List[Dict[str, Any]] = []

    def _add(_id, name, role, value, loc, editable, stage, status="生效",
             group="other", setting_cat="", setting_stage=""):
        """固定规则条目。

        ★ 2026-11-23（用户口径「内容一样不要重复写 / 都在前端设置」）：
        group        业务归类（dimension/material/craft/mapping），前端按组归并展示，
                     不再 13 张卡各写一遍同样的关键词/工序列表。
        setting_cat  真能前端设置的类别；空串 = 只读（物理常数/代码结构/字段映射）。
        setting_stage 该类别所在业务阶段，前端「去设置」直接跳过去。
        """
        _v = str(value or "")
        out.append({"id": _id, "name": name, "role": role, "value": _v,
                    "value_brief": (_v[:60] + "…") if len(_v) > 60 else _v,
                    "location": loc, "editable": editable, "stage": stage,
                    "status": status, "group": group,
                    "setting_cat": setting_cat, "setting_stage": setting_stage,
                    # 2026-11-19（用户口径：页面只讲大白话）：给前端一句话说明，
                    # 前端优先显示 plain，role 里的工程术语不再上页面。
                    "plain": _PLAIN_ROLE.get(_id, "")})

    # ① 尺寸链参数（business_logic/bom_rules.dim_chain_rules）—— 唯一真源，真实生效且可改
    # ★ 2026-11-23：旧 dimension_rules 已并入本表；柜体展开规则已删除，不再给设置入口。
    try:
        from business_logic import bom_rules as _BR
        _dc = (_BR.load_rules() or {}).get("dim_chain_rules") or {}
        _add("X02", "尺寸链计算参数",
             "biz_dim_chain.py 求尺寸链时读的容差/接缝/收边/柜体上下限/轴对齐比例/断链间隙/修补次数。现在在 S3 阶段直接设置。",
             "；".join(f"{k}={v}" for k, v in _dc.items()),
             "business_logic/bom_rules.py:665 (dim_chain_rules)", "是（S3 阶段设置）", "S3",
             group="dimension", setting_cat="dim_chain_rules", setting_stage="S3")
    except Exception as _e:                                  # noqa: BLE001
        _log.warning("尺寸链参数读取失败: %s", _e)

    # ② 材质→截面形状（决定重量公式；形状判错 = 公斤数错）
    try:
        from business_logic.biz_material_lookup import _MAT_SHAPE_DEFAULT, _SHAPE_METAL_SET, SHAPE_FORMULAS
        _shape_cnt = {}
        for _m, _s in _MAT_SHAPE_DEFAULT.items():
            _shape_cnt[_s] = _shape_cnt.get(_s, 0) + 1
        _add("X03", "材质→截面形状缺省表", "材质没有 spec_shape 时按这张表定形状，形状决定重量公式（板/方管/圆管/棒料）；形状定错，单件公斤数直接错",
             " / ".join(f"{k}:{v}项" for k, v in sorted(_shape_cnt.items())),
             "business_logic/biz_material_lookup.py:88", "否", "S3", group="material")
        _add("X04", "已知金属型材集合", "这些材质属金属型材，形状判不出时一律显式缺口，绝不冒充「件数」误算",
             f"{len(_SHAPE_METAL_SET)} 个：" + "、".join(sorted(_SHAPE_METAL_SET)),
             "business_logic/biz_material_lookup.py:100", "否", "S3", group="material")
        _add("X05", "重量计算公式组", "按截面族选公式：panel（长×宽×厚）/ rect_tube / round_tube / round_stock",
             "、".join(sorted(SHAPE_FORMULAS.keys())) if isinstance(SHAPE_FORMULAS, dict) else str(SHAPE_FORMULAS),
             "business_logic/biz_material_lookup.py:SHAPE_FORMULAS", "否", "S3", group="material")
        from business_logic.biz_material_lookup import DENSITY_TABLE
        _add("X06", "材料密度常数表", "g/cm³ 物理常数（非估价假设），重量 = 体积 × 密度系数",
             f"{len(DENSITY_TABLE)} 项", "business_logic/biz_material_lookup.py:DENSITY_TABLE", "否", "S3",
             group="material")
    except Exception as _e:                                  # noqa: BLE001
        _log.warning("材料形状/密度口径读取失败: %s", _e)

    # ③ 工序推断（直接决定 BOM 的「工序」列）
    try:
        from business_logic.biz_process_routing import (
            _PROC_FINISH, _BATCH_THRESHOLDS,
            _AI_PROC_EXTRA, _AI_FLAT_KEYS, _AI_BEND_WORDS)
        _add("X07", "工序规则唯一入口", "BOM「工序」列只由 craft_rules 的 process 规则决定；"
             "旧件类关键词模板 / 兜底工序已删除，规则没命中即留空",
             "规则页 › craft_rules（process 范围）",
             "business_logic/bom_rules.py:match_process_rules", "是", "S2",
             group="craft", setting_cat="craft_rules", setting_stage="S2")
        _add("X09", "表面处理工序词", "命中这些词的行走「表面处理」工序链，不计加工费里的机加工序",
             "、".join(_PROC_FINISH), "business_logic/biz_process_routing.py", "否", "S2",
             group="craft")
        _add("X10", "批量→工艺路线阈值", "低于阈值走激光/数控（不用模具），达到阈值改模具冲压（摊销后单件便宜）。这是加工费差异最大的一步，车间口径不同可在 CONFIG 覆盖",
             " / ".join(f"{k}≥{v}" for k, v in _BATCH_THRESHOLDS.items()),
             "business_logic/biz_process_routing.py:79", "否（CONFIG 可覆盖）", "S2", group="craft")
        _add("X11", "AI 工序白名单", "工序名必须落在【工序库 routing_detail】∪ 这张表内：库里没有的工序名算不出钱，写进 BOM 只会污染工序列并让人工复核白跑",
             "、".join(_AI_PROC_EXTRA), "business_logic/biz_process_routing.py:87", "否", "S2",
             group="craft")
        _add("X12", "平面毛坯图禁用工序", "「下料图/展开图」是平面毛坯，图上不可能有折弯/焊接 —— 这两类图上出现这些词一律不采纳",
             f"图别：{'、'.join(_AI_FLAT_KEYS)}；禁用词：{'、'.join(_AI_BEND_WORDS)}",
             "business_logic/biz_process_routing.py:89", "否", "S2", group="craft")
    except Exception as _e:                                  # noqa: BLE001
        _log.warning("工序推断规则读取失败: %s", _e)

    # ④ 面芯材标注：2026-11-23 用户口径「不是通用规则」已从前端/解析提示词删除，
    #    这里不再作为“程序里固定的规则”展示；后端模块仅保留兼容历史数据。
    # ⑤ 帧图/构件标签映射（图纸文字→BOM 字段的落点）
    try:
        from backend.cad_frames import _LABEL_FIELD_MAP
        _add("X14", "图纸标题栏标签→BOM 字段映射", "标题栏上的标签名按这张表落到 BOM 的哪个字段（产品编号/名称/材料/规格/版次/比例）；映射不到的文字一律不进 BOM（宁缺不猜）",
             "、".join(f"{lab}→{field}" for field, lab in _LABEL_FIELD_MAP),
             "backend/cad_frames.py:1384", "否", "S1", group="mapping")
    except Exception as _e:                                  # noqa: BLE001
        _log.warning("标签映射读取失败: %s", _e)

    # 汇总：让前端能一眼看到「目录 85 条 vs 代码内置 N 项」
    return {"ok": True, "items": out, "count": len(out),
            "note": "同一份口径只展示一次；能设置的已给出入口，直接跳到对应阶段。物理常数、"
                    "公式与字段映射属于代码口径，只读留档；确实要改可先存为自定义规则给开发。"}


@router.get("/rule_catalog/custom")
def get_rule_catalog_custom():
    """「解析规则」页 · 用户自定义规则层（与只读审计目录并行）。

    内置 85 条来自静态 rule_catalog.json（审计报告生成，只读）；
    这里返回的是用户自己新增的那部分，见 backend/rule_custom.py。
    """
    from backend import rule_custom as _rc
    return {"ok": True, **_rc.dump()}


@router.post("/rule_catalog/custom")
def add_rule_catalog_custom(body: Dict[str, Any]):
    from backend import rule_custom as _rc
    ok, err, item = _rc.add(body or {})
    if not ok:
        raise HTTPException(400, err)
    return {"ok": True, "msg": f"已新增自定义规则 {item['id']}", "item": item}


@router.put("/rule_catalog/custom/{rule_id}")
def update_rule_catalog_custom(rule_id: str, body: Dict[str, Any]):
    from backend import rule_custom as _rc
    ok, err, item = _rc.update(rule_id, body or {})
    if not ok:
        raise HTTPException(404 if "不存在" in err else 400, err)
    return {"ok": True, "msg": f"规则 {rule_id} 已更新", "item": item}


@router.delete("/rule_catalog/custom/{rule_id}")
def delete_rule_catalog_custom(rule_id: str):
    from backend import rule_custom as _rc
    ok, err = _rc.delete(rule_id)
    if not ok:
        raise HTTPException(404, err)
    return {"ok": True, "msg": f"规则 {rule_id} 已删除"}


@router.get("/type-match/categories")
def type_match_categories():
    """类型匹配规则可选 ERP 类别（只读本地 goods_sort，前端下拉用）。

    ★ 2026-11-25：规则只存 fsortcode；这里返回编号+名称+货品类型，前端只渲染下拉。
    """
    try:
        from business_logic.biz_erp_autocode import sort_index
        idx = sort_index()
    except Exception as e:                                  # noqa: BLE001
        raise HTTPException(500, f"读取 ERP 类别库失败：{type(e).__name__}: {e}")
    out = []
    for r in (idx or {}).get("rows") or []:
        gt = str(r.get("fgoodstype") or "").strip()
        if gt not in ("1", "2", "3"):
            continue
        code = str(r.get("fsortcode") or "").strip()
        name = str(r.get("fsortname") or "").strip()
        if code and name:
            out.append({"sort_code": code, "name": name, "goods_type": int(gt)})
    return {"categories": out}


@router.get("/craft/rule_options")
def craft_rule_options():
    """统一规则弹窗的下拉数据源（工序名 + 制程/工序代号候选）。

    ★ 2026-11-24（用户口径「工序、制程工序都是下拉直接带出来」）：
      选项由后端从工序库 / 工艺路线明细合成，前端只渲染下拉，不再手抄代号。
    """
    from business_logic import biz_process as _bp
    try:
        d = _bp.process_code_options()
        # ★ 2026-11-30（用户口径「工序对应的制程」）：规则页「制程」只做只读
        #   预览，映射必须与 BOM 表共用 proc_code_map；不在这里另算一套。
        _process_routes = {}
        try:
            from backend.bom_process import proc_code_map as _pcm
            for _n, _rec in (_pcm() or {}).items():
                _cat = str((_rec or {}).get("process_category") or "").strip()
                if _n and _cat:
                    _process_routes[str(_n)] = _cat
        except Exception:                                    # noqa: BLE001
            _process_routes = {}
        try:
            from business_logic.biz_routing_sync import proc_price_map as _ppm
            _prices = _ppm()
        except Exception:                                    # noqa: BLE001
            _prices = {}
        return {"ok": True, "items": d.get("items") or [], "total": d.get("total") or 0,
                "routes": d.get("routes") or [], "process_routes": _process_routes,
                # ★ 2026-12-03：加工制程子表要显示单价，取的就是建树计价那张价目表
                #   （product:* 通配路线），BOM / BOR 同一口价。
                "prices": _prices}
    except Exception as e:                                    # noqa: BLE001
        return {"ok": False, "items": [], "total": 0, "routes": [], "process_routes": {},
                "error": "%s: %s" % (type(e).__name__, e)}


@router.get("/rules")
def get_bom_rules():
    """获取全部 BOM 搭建规则（前端规则编辑页用）。"""
    from business_logic import bom_rules as _br
    # ★ 2026-11-30：只给接口响应派生展示值，不能改 load_rules 的缓存；
    #   否则没有显式 route_categories 的旧规则会被冻成固定值，底表/工序改了也不跟随。
    rules = copy.deepcopy(_br.load_rules())
    # ★ 2026-11-30（用户口径「工序对应的制程」）：规则卡展示的制程也由同一张
    #   工序 → process_category 映射派生，避免旧规则卡看不到制程或显示旧手选值。
    try:
        for _r in (rules.get("craft_rules") or []):
            if not isinstance(_r, dict):
                continue
            _p = _r.get("process")
            if isinstance(_p, dict):
                _p["route_categories"] = _br._craft_routes(_r)
    except Exception:                                         # noqa: BLE001
        pass
    return rules


@router.post("/rules/reset")
def reset_bom_rules():
    """重置为默认规则（全部规则回到出厂设置）。"""
    from business_logic import bom_rules as _br
    rules = _br.reset_rules()
    count = sum(len(v) for v in rules.values() if isinstance(v, list))
    return {"ok": True, "msg": f"已重置为默认规则（共 {count} 条）"}


@router.post("/rules/test-match")
def test_rule_match(body: Dict[str, Any]):
    """测试规则匹配：输入部件属性，返回推断的工序和部件类型判断。"""
    from business_logic import bom_rules as _br
    part = body.get("part") or {}
    procs = _br.match_process_rules(part)
    return {
        "part": part,
        "inferred_processes": [p["name"] for p in procs],
        "is_sheet_metal": _br.is_sheet_metal(part),
        "is_tube_or_profile": _br.is_tube_or_profile(part),
    }


def _type_ref_maps():
    """ERP 类别编号/名称 + BOM 模板编号/名称的双向映射（接口层只读，不落库）。

    规则只存 `category_code` / `bom_template_code`；页面显示名全靠这里补。
    读不到基础数据时返回空 dict，接口仍能返回规则本身，不阻断规则页。
    """
    cat_by_code, cat_by_name, cat_gt = {}, {}, {}
    try:
        from business_logic.biz_erp_autocode import sort_index
        for r in (sort_index() or {}).get("rows") or []:
            code = str(r.get("fsortcode") or "").strip()
            name = str(r.get("fsortname") or "").strip()
            gt = str(r.get("fgoodstype") or "").strip()
            if code and name:
                cat_by_code[code] = name
                cat_by_name[(gt, name)] = code
                cat_gt[code] = gt
    except Exception:                                       # noqa: BLE001
        pass
    try:
        from business_logic import biz_bom_template as _bt
        tpl_names = _bt.name_map()
    except Exception:                                       # noqa: BLE001
        tpl_names = {}
    return cat_by_code, cat_by_name, tpl_names, cat_gt


def _old_rule(category, rule_id):
    """取库里现存的这条规则（更新时给校验层做「沿用旧值就放行」判断）。"""
    from business_logic import bom_rules as _br
    try:
        rules = _br.get_rules(category) or []
    except Exception:
        return None
    if isinstance(rules, dict):
        rules = rules.get("rules") or []
    return next((r for r in rules if str(r.get("id")) == str(rule_id)), None)


def _normalize_type_rule_body(body, old=None):
    """类型匹配写入口只收编号：category_code / bom_template_code。

    - 旧客户端仍可能传 category_name：按 (goods_type, name) 反查编号后落库；
    - 编号在基础资料里不存在 → 400，不允许规则指向一个 ERP 里没有的分类；
    - BOM 模板编号不做存在性强校验（模板表可能尚未同步），只去空格；
    - old 传入时，分类编号沿用原值就跳过「类别 ≠ 货品类型」的拦截（见调用处）。
    """
    b = dict(body or {})
    _cat_by_code, _cat_by_name, _tpl_names, _cat_gt = _type_ref_maps()
    if "category_code" in b or "category_name" in b:
        code = str(b.get("category_code") or "").strip()
        name = str(b.get("category_name") or "").strip()
        if not code and name:
            code = _cat_by_name.get((str(b.get("goods_type") or ""), name), "")
        if code and code not in _cat_by_code:
            raise HTTPException(400, "类别编号「%s」不在基础资料里，请重新选择" % code)
        # ★ 2026-12-03（用户口径「判定规则不能设置材料的规则」）：材料分类编号是纯数字，
        #   部件/产品分类是字母开头（TY01/BCP01/CP001）。在判定页挂材料分类，等于把
        #   材料判定又拆回两处 —— 直接指回派生材料规则。
        if code.isdigit():
            raise HTTPException(
                400, "类别「%s」是材料分类：材料的判定统一在「派生材料规则」里配"
                     "（关键词 + 派生成哪些行 + 制程工序都在同一条），判定规则页只管部件和产品" % code)
        if code and str(b.get("goods_type") or "") and _cat_gt.get(code) != str(b.get("goods_type")):
            # 老规则沿用原分类（分类编号没变）时不拦：货品类型整批改判后，
            # 绑定的分类可能仍是旧类型，改工序不该因此失败。
            if not (old and code == str(old.get("category_code") or "").strip()):
                raise HTTPException(400, "类别「%s」不属于当前货品类型，请重新选择" % code)
        b["category_code"] = code
        b.pop("category_name", None)
    if "bom_template_code" in b or "bom_template_name" in b:
        b["bom_template_code"] = str(b.get("bom_template_code") or "").strip()
        b.pop("bom_template_name", None)
    return b


def _normalize_skill_match_rule_body(category, body, rule_id=None):
    """专家匹配规则写入口：字段与可用专家由 biz_skill_match 统一校验。

    与 craft_rules 不同，这类规则没有“只改 enabled/priority”的局部更新语义时也不会
    丢字段：先把库里原规则作为 base 合并，再交给 normalize_body 校验。
    """
    from business_logic import bom_rules as _br
    from business_logic import biz_skill_match as _SM
    base = None
    if rule_id:
        rows = _br.get_rules(category) or []
        base = next((r for r in rows if isinstance(r, dict) and r.get("id") == rule_id), None)
    try:
        return _SM.normalize_body(body, base)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


_ERP_CODE_FIELDS = {
    "name": "name", "名称": "name",
    "material": "material", "material_key": "material", "物料": "material",
    "spec": "spec", "规格": "spec",
    "part_no": "part_no", "drawing_no": "part_no", "件号": "part_no", "图号": "part_no",
    "match_key": "match_key", "fid": "match_key", "业务键": "match_key",
    "part_type": "part_type", "部件类型": "part_type",
    "category_code": "sort_code", "sort_code": "sort_code", "分类编号": "sort_code",
    "any": "any", "全部": "any",
}
_ERP_CODE_TYPES = {"exact", "contains", "prefix", "regex"}
_ERP_CODE_LOGIC = {"all", "any"}
_ERP_MASTER_FIELDS = {"name", "drawing_no", "thickness", "color", "spec",
                      "length", "width", "height"}
_ERP_MASTER_LABELS = {"name": "名称", "drawing_no": "图号", "thickness": "厚度",
                      "color": "颜色", "spec": "规格", "length": "长",
                      "width": "宽", "height": "高"}


def _invalidate_erp_rules_probe(category):
    """ERP 编号规则增删改后立刻失效「有规则吗」的 30s 缓存。

    ★ 2026-12-02：落库漏斗用 `has_enabled_rules()` 决定要不要跑规则；规则刚改完
      若还命中旧缓存（False），用户保存一次仍看不到生效。
    """
    if str(category or "") != "erp_code_rules":
        return
    try:
        from business_logic.biz_erp_code_match import invalidate_rules_probe as _inv
        _inv()
    except Exception:                                        # noqa: BLE001
        pass


def _normalize_erp_condition(raw, idx=1):
    """单条条件：字段 / 匹配方式 / 关键词，返回可直接落库的字典。"""
    if not isinstance(raw, dict):
        raise HTTPException(400, "第 %d 个条件格式错误" % idx)
    field = _ERP_CODE_FIELDS.get(str(raw.get("match_field") or "name").strip().lower())
    if not field:
        raise HTTPException(400, "第 %d 个条件匹配字段不支持" % idx)
    mtype = str(raw.get("match_type") or "exact").strip().lower()
    if mtype not in _ERP_CODE_TYPES:
        raise HTTPException(400, "第 %d 个条件匹配方式不支持" % idx)
    val = raw.get("patterns")
    if isinstance(val, (list, tuple)):
        patterns = [str(x).strip() for x in val if str(x).strip()]
    else:
        val = str(raw.get("pattern") or "").strip()
        patterns = [val] if mtype == "regex" else [
            x.strip() for x in re.split(r"[,，、;；\n]+", val) if x.strip()]
    if not patterns:
        raise HTTPException(400, "第 %d 个条件匹配内容不能为空" % idx)
    if mtype == "regex":
        try:
            re.compile(patterns[0])
        except re.error as e:
            raise HTTPException(400, "第 %d 个条件正则不合法：%s" % (idx, e))
    return {"match_field": field, "match_type": mtype, "patterns": patterns}


def _normalize_erp_code_rule_body(category, body, rule_id=None):
    """ERP 编号自定义规则写入口：关键词规则 + 主数据字段对照规则。

    ★ 2026-11-30：规则只读本地主数据，不校验 ERP 编号是否存在（解析不调 ERP）。
      局部更新（只改 enabled/priority）先合并原规则再校验，避免前端开关把字段清空。
    ★ 2026-12-01：新增 match_mode=master——“图纸字段 vs ERP 主数据字段”对照，
      例如名称相同、名称+厚度相同、名称+颜色相同；编号自动取唯一命中的主数据编号，
      不再要求手填固定 code。master 模式至少含 name（同名是索引锚点）。
    """
    from business_logic import bom_rules as _br
    base = {}
    if rule_id:
        rows = _br.get_rules(category) or []
        base = next((r for r in rows if isinstance(r, dict) and r.get("id") == rule_id), {}) or {}
    payload = body or {}
    b = {**base, **payload}
    mode = str(b.get("match_mode") or "conditions").strip().lower()
    if mode in ("same_name", "same", "同名", "同名直配"):
        b["match_mode"] = "master"
        b["master_fields"] = ["name"]
        mode = "master"
    elif mode in ("master", "字段", "字段对照", "主数据"):
        mode = "master"
    else:
        mode = "conditions"
    try:
        gt = int(float(b.get("goods_type") or 0))
    except (TypeError, ValueError):
        raise HTTPException(400, "适用类型必须是 0/1/2/3")
    if gt not in (0, 1, 2, 3):
        raise HTTPException(400, "适用类型必须是 0/1/2/3")
    try:
        priority = int(float(b.get("priority") if b.get("priority") not in (None, "") else 100))
    except (TypeError, ValueError):
        raise HTTPException(400, "优先级必须是数字")
    _enabled = b.get("enabled", True)
    if isinstance(_enabled, str):
        enabled = _enabled.strip().lower() not in ("false", "0", "no", "off", "")
    else:
        enabled = bool(_enabled)

    if mode == "master":
        raw_fields = b.get("master_fields")
        if isinstance(raw_fields, str):
            raw_fields = [x.strip() for x in re.split(r"[,，、;；\s]+", raw_fields) if x.strip()]
        if not isinstance(raw_fields, list):
            raw_fields = ["name"]
        fields = []
        for f in raw_fields:
            key = str(f or "").strip().lower()
            if key not in _ERP_MASTER_FIELDS:
                raise HTTPException(400, "字段对照项不支持：%s" % f)
            if key not in fields:
                fields.append(key)
        # ★ 2026-12-02 用户口径「我勾选哪个条件就用哪个条件匹配」：
        #   取消「名称必选」的强制补齐 —— 只勾图号/厚度也要能存，不再偷偷加名称。
        if not fields:
            raise HTTPException(400, "字段对照至少要勾一项")
        if len(fields) == 1:
            logic = "all"
            label = _ERP_MASTER_LABELS[fields[0]] + "直配"
        else:
            logic = "all"
            label = " + ".join(_ERP_MASTER_LABELS[k] for k in fields)
        conds = []
        code = ""
    else:
        code = str(b.get("code") or "").strip()
        if not code:
            raise HTTPException(400, "ERP 编号不能为空")
        raw_conds = payload.get("conditions")
        if raw_conds is None:
            if any(k in payload for k in ("match_field", "match_type", "patterns", "pattern")):
                raw_conds = [b]
            else:
                raw_conds = b.get("conditions")
        if isinstance(raw_conds, list) and raw_conds:
            conds = [_normalize_erp_condition(c, i + 1) for i, c in enumerate(raw_conds)]
        else:
            conds = [_normalize_erp_condition(b, 1)]
        logic = str(b.get("match_logic") or "all").strip().lower()
        if logic not in _ERP_CODE_LOGIC:
            raise HTTPException(400, "条件关系必须是 all/any")
        fields = []
        label = ""

    first = conds[0] if conds else {}
    default_name = ("%s：%s" % ("字段对照" if mode == "master" else "关键词", label)
                    if label else code)
    b.update({
        "goods_type": gt,
        "match_mode": mode,
        "master_fields": fields,
        "conditions": conds,
        "match_logic": logic,
        # 兼容旧读取方/旧引擎：顶层保留第一条条件；字段对照模式清空
        "match_field": first.get("match_field", ""),
        "match_type": first.get("match_type", ""),
        "patterns": first.get("patterns", []),
        "pattern": (first.get("patterns") or [""])[0],
        "code": code,
        "priority": priority,
        "enabled": enabled,
        "name": str(b.get("name") or default_name).strip() or default_name,
        "note": str(b.get("note") or "").strip(),
    })
    return b



def _normalize_craft_rule_body(body, old=None):
    """统一工序/类型规则写入口：分类编号必须能在基础资料里按货品类型命中。

    2026-11-25：工序和类型判定合并后，craft_rules 同时承载
    `goods_type / category_code`；这里复用类型写入口的编号校验，
    绝不接受手填类别名，也不接受 ERP 里不存在的分类编号。

    ★ 2026-12-03：材料派生已独立成 material_rules（见 _normalize_material_rule_body），
      这里把历史遗留的 material 键丢掉，不再接受「一条规则既管工序又管材料」。
    ★ 2026-12-03：材料判定整批改判部件后，账上仍绑定材料类目的老规则不能因为
      「类别 ≠ 货品类型」被卡死（改一条工序就 400）。传入 old 时，分类编号没变
      就放行；一旦换绑到别的分类，仍按新类型严格校验。
    """
    b = dict(body or {})
    b = _normalize_type_rule_body(b, old)
    b.pop("material", None)
    if "category_code" in b:
        b["category_code"] = str(b.get("category_code") or "").strip()
    proc = b.get("process")
    if isinstance(proc, dict):
        p = dict(proc)
        p["standard_processes"] = [str(x).strip() for x in (p.get("standard_processes") or []) if str(x).strip()]
        codes = p.get("process_codes")
        p["process_codes"] = codes if isinstance(codes, dict) else {}
        # ★ 2026-12-03：一条规则 = 1 个投料制程 + N 个加工制程（每个制程挂 n 道工序）。
        #   routes 是唯一真源，standard_processes / times / route_categories 由
        #   bom_rules._craft_input 派生；这里只做类型清洗，不做业务推导。
        if "routes" in p:
            groups = []
            for g in (p.get("routes") or []):
                if not isinstance(g, dict):
                    continue
                name = str(g.get("name") or "").strip()
                procs = []
                for it in (g.get("processes") or []):
                    pn = str((it.get("name") if isinstance(it, dict) else it) or "").strip()
                    if not pn:
                        continue
                    try:
                        t = int(float((it or {}).get("times") or 1))
                    except (TypeError, ValueError):
                        t = 1
                    procs.append({"name": pn, "times": t if 1 < t <= 99 else 1})
                if name and procs:
                    groups.append({"name": name, "processes": procs})
            p["routes"] = groups
        if "feed_route" in p:
            p["feed_route"] = str(p.get("feed_route") or "").strip()
        b["process"] = p
    if "priority" in b and b.get("priority") not in (None, ""):
        try:
            b["priority"] = int(float(b["priority"]))
        except (TypeError, ValueError):
            raise HTTPException(400, "优先级必须是数字")
    return b


def _normalize_material_rule_body(body):
    """材料派生规则写入口（扁平结构：命中条件 → 派生哪些材料行）。

    ★ 2026-12-03（用户口径「派生材料应该是个子表格」）：
      一条规则只回答「哪些件→派生哪些料」：
        match / priority / enabled        —— 命中条件
        generate / material_type / needs_leaf_only —— 派生开关与分类
        rows[0]                           —— 基材行（名称留空 / {material} = 取图纸材质）
        rows[1..N]                        —— 附加材料行（名称/规格/单位）
      工序、ERP 分类编号、BOM 模板不在这张表里，改去「判定规则」。
      `name_tpl` 只作旧客户端兼容读入（会折进 rows[0]），`description` 直接丢弃——
      说明文案属判定规则，派生页不再有这一栏。
    """
    from common.app_config import _truthy as _flag  # 复用既有布尔判决：bool("false")==True 会误开

    b = dict(body or {})
    cond = b.get("match") if isinstance(b.get("match"), dict) else {}
    b["match"] = {
        "field": str(cond.get("field") or "name").strip() or "name",
        "keywords": [str(x).strip() for x in (cond.get("keywords") or []) if str(x).strip()],
    }
    if "priority" in b and b.get("priority") not in (None, ""):
        try:
            b["priority"] = int(float(b["priority"]))
        except (TypeError, ValueError):
            raise HTTPException(400, "优先级必须是数字")
    for _k, _default in (("generate", True), ("needs_leaf_only", False), ("enabled", True)):
        if _k in b:
            b[_k] = _flag(b.get(_k), _default)
    rows = []
    for r in (b.get("rows") or []):
        if not isinstance(r, dict):
            continue
        it = {"name": str(r.get("name") or "").strip(),
              "spec": str(r.get("spec") or "").strip(),
              "unit": str(r.get("unit") or "").strip(),
              # ★ 2026-12-03 晚（用户口径「少了部件标识 / ERP编号 / 用量计算」）：
              #   一行材料同时要说明「落成什么」，不再一律当材料行
              "part_flag": str(r.get("part_flag") or "").strip(),
              "erp_code": str(r.get("erp_code") or "").strip(),
              "usage_mode": str(r.get("usage_mode") or "").strip()}
        if it["name"] or it["spec"] or it["unit"]:
            rows.append(it)
    b["rows"] = rows
    b.pop("description", None)
    # ★ 2026-12-04（用户口径「派生材料规则里面都不应该有工序，只能投料制程」）：
    #   派生材料规则只留 `feed_route`（投料制程偏好），`routes/process_codes/
    #   standard_processes` 一律不收 —— 工序归「判定规则」（craft_rules），
    #   派生出来的材料行在 BOM 里只有投料点，套加工工序就是脏数据。
    _p = b.get("process") if isinstance(b.get("process"), dict) else {}
    _feed = str(_p.get("feed_route") or "").strip()
    if _feed:
        b["process"] = {"feed_route": _feed}
    else:
        b.pop("process", None)
    return b


# 2026-11-26 用户口径：层级规则整套退役（工序固定挂材料行），旧接口不再接受读写。
_RETIRED_RULE_CATS = {
    "hierarchy_rules": "层级规则已退役：工序固定挂材料行（2026-11-26）",
}


def _reject_retired_category(category):
    if category in _RETIRED_RULE_CATS:
        raise HTTPException(404, _RETIRED_RULE_CATS[category])


@router.get("/rules/{category}")
def get_bom_rules_by_category(category: str):
    """按类别获取规则：craft_rules（部件类型+材料+工序）/ skill_match_rules
    （专家匹配）/ erp_code_rules（产品/部件/材料统一 ERP 编号自定义规则）/ 参数型等。
    （quantity_rules / filter_rules / cost_rules / global_settings / vlm_rules /
      product_group_rules 已于 2026-11-16 作为 0 引用类别删除；
      skill_match_rules 于 2026-11-26 恢复，消费方 biz_skill_match。）

    参数型分类（PARAM_CATS）额外返回 `param_items`（扁平中文表单项）与 `missing_labels`
    —— 前端直接按中文名渲染，**不再把英文键当标签**（2026-11-13 用户口径）。
    """
    from business_logic import bom_rules as _br

    _reject_retired_category(category)
    if category == "panel_face_rules":
        # 面芯材规则的真源在 biz_panel_face（同一份规则同时驱动提示词与解析），
        # 这里只做转出，不复制默认值，避免两套口径。
        try:
            from business_logic import biz_panel_face as _PF
            r = _PF.panel_face_rules()
            return {"category": category, "rules": r,
                    "param_items": _PF.panel_face_param_items(r),
                    "task_spec": _PF.task_spec(r),
                    "prompt_block": _PF.build_prompt_block(r),
                    "fields": [{"key": k, "label": v} for k, v in _PF.OUTPUT_FIELDS],
                    "unrecognized": _PF.UNRECOGNIZED,
                    "missing_labels": []}
        except Exception as e:                                # noqa: BLE001
            raise HTTPException(500, f"读取面芯材规则失败：{type(e).__name__}: {e}")

    # ★ 2026-11-25（三字段入口唯一化）：旧 type_match_rules 兼容分类已删除，
    #   类型/分类规则只从 craft_rules 读。
    rules = _br.get_rules(category)
    if rules is None:
        raise HTTPException(404, f"规则类别「{category}」不存在")
    # ★ 2026-12-03（用户口径「判定规则和派生材料规则分清楚」）：
    #   材料派生独立成 material_rules 表，一条规则只属于一个语义 ——
    #   不再用 `craft_rules?scope=material` 做视图过滤（两页改同一条，改哪边都怕冲掉另一边）。
    # ★ 2026-11-25（用户口径「规则存编号，前端显示名称，接口返回」）：
    #   craft_rules 在这里补 category_name / bom_template_name。
    if category in ("craft_rules", "material_rules") and isinstance(rules, list):
        if category == "craft_rules":
            _cat_by_code, _cat_by_name, _tpl_names, _cat_gt = _type_ref_maps()
            _fixed = []
            for r in rules:
                if not isinstance(r, dict):
                    _fixed.append(r)
                    continue
                rr = dict(r)
                code = str(rr.get("category_code") or "").strip()
                rr["category_code"] = code
                rr["category_name"] = _cat_by_code.get(code) or str(
                    rr.get("category_name") or "").strip()
                tpl = str(rr.get("bom_template_code") or "").strip()
                rr["bom_template_name"] = (_tpl_names.get(tpl) or tpl) if tpl else ""
                _fixed.append(rr)
        else:
            # ★ 2026-12-03 晚（融合）：材料规则对外走同一套归一化，前端拿到的字段
            #   和老配置一致（rows 三列缺省为空串），不用在前端做兼容判断。
            _fixed = [_br._material_rule_input(r) if isinstance(r, dict) else r for r in rules]

        def _rule_prio(r):
            """规则生效优先级：多范围取最小（数字越小越先命中）。"""
            if not isinstance(r, dict):
                return 999
            vals = []
            for v in [r.get("priority")] + list((r.get("priority_by_scope") or {}).values()):
                try:
                    vals.append(int(float(v)))
                except (TypeError, ValueError):
                    continue
            return min(vals) if vals else 999

        def _rule_order(pair):
            idx, r = pair
            # 启用规则先排；停用规则沉底，避免看起来“最高优先级却不生效”。
            return (0 if isinstance(r, dict) and r.get("enabled") is not False else 1,
                    _rule_prio(r), idx)

        rules = [r for _, r in sorted(enumerate(_fixed), key=_rule_order)]
    out = {"category": category, "rules": rules}
    if category == "craft_rules":
        # 判定规则里的「用量计算」下拉选项由后端给，前端不写死枚举。
        out["usage_modes"] = list(_br.USAGE_MODES)
    elif category == "material_rules":
        # ★ 2026-12-03 晚：材料明细行上的「用量计算」用同一套选项（后端唯一真源）
        out["usage_modes"] = list(_br.USAGE_MODES)
        out["part_flags"] = [{"value": "", "label": "材料行"},
                             {"value": "part", "label": "部件行"},
                             {"value": "purchase", "label": "外购件"}]
    # ★ 2026-11-23（前端只渲染）：启用条数由后端统计，页面不再遍历规则算口径。
    # ★ 2026-11-25：口径扩到全部列表型类别（工作台原生规则页要显示 N 条 / 启用 M 条）。
    if isinstance(rules, list):
        out["summary"] = {
            "total": len(rules),
            "enabled": sum(1 for r in rules
                           if isinstance(r, dict) and r.get("enabled") is not False),
        }
    if category in PARAM_CATS:
        # 扁平中文表单项：中文名 / 说明 / 单位 / 控件类型
        try:
            pi = _br.param_items(category)
            out["param_items"] = pi["items"]
            out["missing_labels"] = pi["missing"]
        except Exception as e:                                # noqa: BLE001
            out["param_items"] = []
            out["missing_labels"] = []
            out["param_error"] = f"{type(e).__name__}: {e}"
    return out


@router.put("/rules/{category}/{rule_id}")
def update_bom_rule(category: str, rule_id: str, body: Dict[str, Any]):
    """更新单条规则（启用/禁用/改优先级/改关键词/改工序）。

    支持两种类型：
    - 列表型规则（craft_rules）：rule_id 是规则的 id，body 是规则字段
    - 参数型规则（cad_geom_rules / confirm_rules / dim_chain_rules / panel_face_rules）：
      rule_id 是参数 key（支持点号路径 `height_color_rule.g_min`），body 是 { value: xxx }

    ★ 2026-11-13：写盘失败必须报错（`RuleSaveError` → 500），
      绝不再出现「界面说已保存、实际没落盘」。
    """
    from business_logic import bom_rules as _br

    _reject_retired_category(category)
    if category == "panel_face_rules":
        # 面芯材规则的唯一落库口是 biz_rule_store（同一份规则也驱动 VLM 提示词），
        # 不走 bom_rules 的 json 文件，避免两套存储各存一份。
        try:
            from business_logic import biz_panel_face as _PF
            from backend import biz_rule_store as _brs
            r = _PF.panel_face_rules()
            ok, err = _PF.set_param_path(r, rule_id, body.get("value"))
            if not ok:
                raise HTTPException(400, err)
            ok2, err2 = _brs.save(_PF.RULE_KEY, r, note="面芯材规则·前端修改")
            if not ok2:
                raise HTTPException(500, f"保存失败：{err2}")
            return {"ok": True, "msg": f"参数 {rule_id} 已更新为 {body.get('value')}",
                    "rules": r, "param_items": _PF.panel_face_param_items(r)}
        except HTTPException:
            raise
        except Exception as e:                                # noqa: BLE001
            raise HTTPException(500, f"面芯材参数更新失败：{type(e).__name__}: {e}")

    if category == "skill_match_rules":
        body = _normalize_skill_match_rule_body(category, body, rule_id)

    if category == "erp_code_rules":
        body = _normalize_erp_code_rule_body(category, body, rule_id)

    if category in PARAM_CATS:
        # 参数型：更新键值对
        try:
            ok = _br.update_param(category, rule_id, body.get("value"))
        except _br.RuleSaveError as e:
            raise HTTPException(500, str(e))
        if not ok:
            raise HTTPException(404, f"参数「{rule_id}」不存在于类别「{category}」")
        return {"ok": True, "msg": f"参数 {rule_id} 已更新为 {body.get('value')}"}

    # 列表型：原来的逻辑
    try:
        if category == "type_match_rules":
            body = _normalize_type_rule_body(body, _old_rule(category, rule_id))
        elif category == "craft_rules":
            body = _normalize_craft_rule_body(body, _old_rule(category, rule_id))
        elif category == "material_rules":
            body = _normalize_material_rule_body(body)
        ok = _br.update_rule(category, rule_id, body)
    except _br.RuleSaveError as e:
        raise HTTPException(500, str(e))
    if not ok:
        raise HTTPException(404, f"规则「{rule_id}」不存在于类别「{category}」")
    _invalidate_erp_rules_probe(category)
    return {"ok": True, "msg": f"规则 {rule_id} 已更新"}


@router.post("/rules/{category}")
def add_bom_rule(category: str, body: Dict[str, Any]):
    """新增一条规则。id 可留空 —— 由 `bom_rules.add_rule` 自动发号并回传。"""
    from business_logic import bom_rules as _br
    _reject_retired_category(category)
    body = dict(body or {})
    try:
        if category == "type_match_rules":
            body = _normalize_type_rule_body(body)
        elif category == "craft_rules":
            body = _normalize_craft_rule_body(body)
        elif category == "material_rules":
            body = _normalize_material_rule_body(body)
        elif category == "skill_match_rules":
            body = _normalize_skill_match_rule_body(category, body)
        elif category == "erp_code_rules":
            body = _normalize_erp_code_rule_body(category, body)
        rule_id = _br.add_rule(category, body)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except _br.RuleSaveError as e:
        raise HTTPException(500, str(e)) from e
    _invalidate_erp_rules_probe(category)
    return {"ok": True, "id": rule_id, "msg": f"规则 {rule_id} 已添加到 {category}"}


@router.delete("/rules/{category}/{rule_id}")
def delete_bom_rule(category: str, rule_id: str):
    """删除一条规则。"""
    from business_logic import bom_rules as _br
    _reject_retired_category(category)
    _br.delete_rule(category, rule_id)
    _invalidate_erp_rules_probe(category)
    return {"ok": True, "msg": f"规则 {rule_id} 已删除"}


# ============ cad_parse_parts 直查/批量更新/落库同步（T1.4 2026-11-13 从 web_api 搬入） ============
# 这 5 条的实现依赖 web_api 的 `_CPP_COLS_READ/WRITE`、`_load_parse_record`、
# `_normalize_record`、`_record_gaps`/`_record_images` 等模块级符号与 `m`（引擎实例），
# 沿用本项目既有委托模式：只搬声明，实现仍由主文件注入。
# 与 `inject_core`（位置参数）并存，单独走 `inject_impl`，互不覆盖。
_EXTRA = {}


def inject_impl(impl):
    """补注入 web_api 内联实现函数表（键 = web_api 里的函数名）。"""
    _EXTRA.update(impl or {})


def _x(name):
    fn = _EXTRA.get(name)
    if fn is None:
        raise HTTPException(501, "实现未注入：%s" % name)
    return fn


@router.get("/cad_parse_parts")
def api_cad_parse_parts(pdf_name: str = "", fid: str = "", limit: int = 500):
    """直查 cad_parse_parts 数据库表 — BOM 结构确认表格数据源。"""
    return _x("api_cad_parse_parts")(pdf_name=pdf_name, fid=fid, limit=limit)


@router.put("/cad_parse_parts")
def api_cad_parse_parts_update(body: dict = None):
    """批量更新 cad_parse_parts —— 表格改完写库。"""
    return _x("api_cad_parse_parts_update")(body=body)


@router.post("/cad_parse_parts/assemblies")
def api_cad_parse_parts_create_assemblies(body: dict = None):
    """把隐式部件补建成 cad_parse_parts 正式部件行（BOM 类型列保存用）。"""
    return _x("api_cad_parse_parts_create_assemblies")(body=body)


@router.get("/cad_parse_parts/files")
def api_cad_parse_parts_files():
    """返回 cad_parse_parts 里所有 pdf_name + 每行数量 —— 前端文件选择下拉。"""
    return _x("api_cad_parse_parts_files")()


@router.post("/bom/preview-tree")
def api_bom_preview_tree(body: dict = None):
    """编辑中的临时 BOM 结构预览（后端建树+展示字段，前端只渲染）。"""
    return _x("api_bom_preview_tree")(body=body)


@router.post("/bom/diff")
def api_bom_diff(body: dict = None):
    """BOM 保存前差异清单（后端逐字段比较，前端只展示）。"""
    return _x("api_bom_diff")(body=body)


@router.get("/bom/versions/list")
def api_bom_versions(pdf_name: str = ""):
    """BOM 版本列表（同一 pdf_name 的每次保存快照）。

    注意路径必须两段（/bom/versions/list）：不能直接用 /bom/versions，
    否则会被上面的 /api/bom/{key} 动态路由先匹配，返回「记录不存在」404。
    """
    return _x("api_bom_versions")(pdf_name=pdf_name)


@router.get("/bom/versions/diff")
def api_bom_version_diff(pdf_name: str = "", a: int = 0, b: int = 0):
    """同一文件两个 BOM 版本的差异（A→B）。"""
    return _x("api_bom_version_diff")(pdf_name=pdf_name, a=a, b=b)


@router.get("/cad_parse_parts/tree")
def api_cad_parse_parts_tree(pdf_name: str = ""):
    """cad_parse_parts 直查 + 组装树 —— BOM 结构确认表格数据源。"""
    return _x("api_cad_parse_parts_tree")(pdf_name=pdf_name)


@router.get("/frames/status")
def api_cad_frames_status(pdf_name: str = ""):
    """图纸图框整图：本次/上次重建任务状态 + 当前出图张数（只读）。"""
    return _x("api_cad_frames_status")(pdf_name=pdf_name)


@router.post("/frames/build")
def api_cad_frames_build(body: dict = None):
    """后台重建图框整图（frames/ 根目录，供 BOM 页图纸抽屉展示）。"""
    return _x("api_cad_frames_build")(body=body)


@router.post("/cad_parse_parts/sync_material_master")
def api_cpp_sync_material_master(body: dict = None):
    """cad_parse_parts 的外购材料/自制部件 → 同步到 material_master。"""
    return _x("api_cpp_sync_material_master")(body=body)


# ---------- 知识沉淀：缺口确认 → 模型提炼 → 人采纳才写技能 ----------
# 用户口径（2026-11-20）：「缺口确认完后，需要进行用模型提炼知识沉淀到技能中」
#   落点 skills/system/references/confirmed_knowledge.md；落盘=先出待采纳清单，人点采纳才写。
@router.post("/record/{key}/distill")
def record_distill(key: str, body: dict = None):
    """用模型把该图纸「已确认/已修正」的行提炼成候选规则（只入待采纳，不写文件）。"""
    from business_logic import biz_knowledge_distill as kd
    _b = body if isinstance(body, dict) else {}
    try:
        return kd.distill(key, use_model=bool(_b.get("use_model", True)))
    except Exception as e:                                   # noqa: BLE001
        _log.exception("[知识提炼] %s 失败", key)
        return {"ok": False, "key": key, "msg": "提炼失败：%s" % e}


@router.get("/knowledge/pending")
def knowledge_pending():
    """待采纳清单（按批次返回，前端逐条勾选采纳/跳过）。"""
    from business_logic import biz_knowledge_distill as kd
    batches = kd.list_pending()
    return {"ok": True, "batches": batches,
            "n": sum(len(b.get("items") or []) for b in batches)}


@router.post("/knowledge/adopt")
def knowledge_adopt(body: dict = None):
    """采纳：把这一批里选中的条目追加进 confirmed_knowledge.md（不选=整批）。"""
    from business_logic import biz_knowledge_distill as kd
    _b = body if isinstance(body, dict) else {}
    trace = str(_b.get("trace") or "").strip()
    if not trace:
        raise HTTPException(400, "缺少 trace（哪一批提炼结果）")
    return kd.adopt(trace, ids=_b.get("ids") or None, by=str(_b.get("by") or ""))

