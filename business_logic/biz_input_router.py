# -*- coding: utf-8 -*-
"""biz_input_router —— 多模态输入的**唯一分派入口**（P2-1）。

为什么存在（2026-11-16）
------------------------
改造前，BOM 的输入按格式裂成互不相通的三条链路：
  · PDF  → `biz_pdf_pipeline.process_one_pdf`（product 树 + 全套事实注入/预分类/审计）
  · 图片 → `biz_vlm_parse.vlm_parse_drawing_image`（管线条更短，无 page_facts）
  · DWG  → `biz_cad_recognize.CAD图层解析_analyze`（几何链）
  · 表格 → `biz_bom_xlsx_parse.parse_workpiece_list / parse_material_list /
             parse_erp_order_bom`（**完全独立**，不产 AuditReport、不走 VLM）
  · 纯文本 → 无入口（用户丢 txt/md 时只能自己去改写）

后果：同一份 BOM 换个格式提交，校验口径、缺口统计、失败提示全不一样，
上层（web_api / 前端）也没法问「这东西到底会走哪条链、产出什么形状」。

职责边界（本模块**只做三件事**）
--------------------------------
1. **判定**：按扩展名判定 kind（pdf / img / cad / xlsx / text / unknown）；
2. **路由**：把 kind 映射到具体适配器，并声明该适配器的必填参数与返回形状；
3. **统一审计口径**：无论哪条链路，都能挂同一个 `common.parse_audit.AuditReport`。

它**不做**解析、不做归一、不改任何数据形状 —— 各链路返回形状本来就不同
（PDF 是 product 树，xlsx 是 parts 列表），强行统一要重构整条收尾链，
不在本批范围；这里只保证「从哪个口进来、走哪条链、审计挂在哪个字段」有唯一答案。

用法
----
    from business_logic.biz_input_router import detect_kind, route_plan
    plan = route_plan("D:/图纸/001.pdf")          # 纯查询，不 import 重模块、不解析
    >>> {"kind": "pdf", "adapter": "...", "requires": [...], "returns": "product_tree"}

    # 真正执行（显式声明 dry_run=False，且由调用方提供所需参数）
    res = route_input("D:/拆单/工件清单.xlsx", dry_run=False, sheet_kind="workpiece")
"""

import os

# kind → (中文名, 模块, 属性, 必填参数, 返回形状, 产不产 AuditReport)
ADAPTERS = {
    "pdf": ("PDF 图纸", "business_logic.biz_pdf_pipeline", "process_one_pdf",
            ("pdf_path", "mode", "client"), "product_tree", True),
    "img": ("图片图纸", "business_logic.biz_vlm_parse", "vlm_parse_drawing_image",
            ("image_path", "client"), "product_tree", True),
    "cad": ("CAD(DWG/DXF)", "business_logic.biz_cad_recognize", "CAD图层解析_analyze",
            ("path",), "parts_list", False),
    "xlsx": ("表格清单", "business_logic.biz_bom_xlsx_parse", "parse_workpiece_list",
             ("path",), "parts_list", True),
    "text": ("纯文本", "", "", (), "", False),
    "unknown": ("未知", "", "", (), "", False),
}

_EXT_KIND = {
    ".pdf": "pdf",
    ".png": "img", ".jpg": "img", ".jpeg": "img", ".bmp": "img",
    ".tif": "img", ".tiff": "img", ".webp": "img",
    ".dwg": "cad", ".dxf": "cad",
    ".xlsx": "xlsx", ".xls": "xlsx", ".xlsm": "xlsx", ".csv": "xlsx",
    ".txt": "text", ".md": "text",
}

# 表格清单的三种口径 → biz_bom_xlsx_parse 里的函数名
_XLSX_SHEET_KINDS = {
    "workpiece": "parse_workpiece_list",     # 工件清单 / 开料清单（最贴近 BOM）
    "material": "parse_material_list",       # 物料清单
    "erp_order": "parse_erp_order_bom",      # ERP 订单 BOM 导出
}


def detect_kind(path):
    """按扩展名判 kind。未知扩展名 → "unknown"（调用方据此拒绝，不要瞎猜）。"""
    if not path:
        return "unknown"
    ext = os.path.splitext(str(path))[1].lower()
    return _EXT_KIND.get(ext, "unknown")


def route_plan(path, sheet_kind="workpiece"):
    """只查询路由计划，不做任何实际解析（无 import 副作用、零成本）。

    text / unknown 会带 supported=False，上层应当直接报「请转成 PDF / 图片 / 表格」，
    而不是把文件丢进某条链路里静默产出 0 行。
    """
    kind = detect_kind(path)
    name, mod, attr, requires, returns, audited = ADAPTERS.get(
        kind, ADAPTERS["unknown"])
    if kind == "xlsx":
        attr = _XLSX_SHEET_KINDS.get(str(sheet_kind or "workpiece"),
                                     _XLSX_SHEET_KINDS["workpiece"])
    return {
        "path": str(path or ""),
        "exists": bool(path) and os.path.exists(str(path)),
        "kind": kind,
        "kind_name": name,
        "adapter": ("%s:%s" % (mod, attr)) if (mod and attr) else "",
        "requires": list(requires),
        "returns": returns,
        "audited": audited,
        "supported": bool(mod and attr),
    }


def route_input(path, dry_run=True, sheet_kind="workpiece", **kwargs):
    """执行分派。

    dry_run=True（默认）：返回 route_plan，不解析 —— 供 UI 提示「这份文件会走哪条链」。
    dry_run=False：惰性 import 适配器并调用。kwargs 原样透传给适配器
    （如 pdf 需要 client= / mode= / cancel_event=；xlsx 需要 sheet_kind 已在内部选好函数）。

    返回统一的外壳：
        {"plan": {...}, "result": <适配器返回值 或 None>, "error": ""}
    **不改适配器自己的返回形状** —— 形状差异由 plan["returns"] 声明。
    """
    plan = route_plan(path, sheet_kind=sheet_kind)
    if dry_run:
        return {"plan": plan, "result": None, "error": ""}
    if not plan["supported"]:
        return {"plan": plan, "result": None,
                "error": "不支持的输入类型 %r：请转成 PDF / 图片 / DWG / 表格后再解析"
                         % plan["kind"]}
    if not plan["exists"]:
        return {"plan": plan, "result": None, "error": "文件不存在：%s" % path}
    mod_name, _, attr = plan["adapter"].partition(":")
    try:
        __import__(mod_name)
        import sys
        mod = sys.modules[mod_name]
        fn = getattr(mod, attr)
    except Exception as e:                                   # noqa: BLE001
        return {"plan": plan, "result": None,
                "error": "加载适配器 %s 失败：%s: %s" % (plan["adapter"], type(e).__name__, e)}
    try:
        return {"plan": plan, "result": fn(str(path), **kwargs), "error": ""}
    except Exception as e:                                   # noqa: BLE001
        return {"plan": plan, "result": None,
                "error": "适配器 %s 执行失败：%s: %s" % (plan["adapter"], type(e).__name__, e)}


def audit_for(kind, rows=0, total_warn=0, errors=0, warns=0, issues=None,
              pages=0, batches=0, parse_key=""):
    """给任意链路装配一份统一口径的 AuditReport（复用 common.parse_audit）。

    xlsx / 文本这类「无文本层可核」的链路也能用：没有 cross_check 就只按技能机检判负，
    避免出现「表格链路永远没有验证结论」的口径断层。
    """
    from common.parse_audit import AuditReport
    rep = AuditReport(source=str(kind or ""), parse_key=str(parse_key or ""),
                      pages=int(pages or 0), batches=int(batches or 0))
    if rows:
        rep.attach_cross_check({"table_rows": int(rows), "total_warn": int(total_warn),
                                "qty": 0, "material": 0, "missing": 0})
    rep.attach_skill_check({"stats": {"rows": int(rows or 0), "errors": int(errors or 0),
                                      "warns": int(warns or 0)},
                            "issues": list(issues or [])[:20]})
    rep.recompute_verdict()
    return rep


__all__ = ["ADAPTERS", "detect_kind", "route_plan", "route_input", "audit_for"]
