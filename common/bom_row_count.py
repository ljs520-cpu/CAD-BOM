# -*- coding: utf-8 -*-
"""BOM 行级统计口径：部件 / 外购材料（唯一判据）。

★ 2026-11-19（用户决策）：树形表里的两个数字改为「部件 / 外购材料」。
  分法只有一条 —— **按要不要自己下料加工**：
    · 外购（make_type=外购 / 标准件 / category ∈ {材料, 五金}）→ 外购材料
    · 其余（部件图纸行、自制件/板件、隐式部件、make_type 为空）→ 部件

  旧口径按树节点类型（asm / part）分，自制板件也被算成「装配结构」，导致部件数偏少、
  明细行数虚高（实测 亚振无锡项目图纸：旧 装配结构 3 / 明细行 140 → 新 部件 43 / 外购材料 100）。

  前端 `web/index.html::isBuyRow`、`backend/web_api.py::_finish_parse`、
  `backend/dal/biz_parse_persist.py`（drawing_master 快照 + 解析历史列表）
  全部走这里，避免三处各写一套判据后再对不上。

★ 2026-11-19（第二轮审查）：同一条判据再加 `split_counts_from_flat`（输入 = 规范化
  明细表 cad_parse_parts 的平铺行）。parts_json 是解析那一刻的快照，用户在 BOM 结构
  确认表格里改 make_type 只写明细表、不回填快照 → 拿快照算出来的计数是死数字。
"""

import json

BUY_CATEGORIES = ("材料", "五金")


def is_buy_row(row):
    """这一行算不算「外购材料」（吃外购/标准件/材料·五金）。"""
    if not row:
        return False
    if str(row.get("make_type") or "").strip() == "外购":
        return True
    if row.get("_is_standard"):
        return True
    return str(row.get("category") or "").strip() in BUY_CATEGORIES


def split_counts(parts, assemblies=None):
    """返回 (部件数-含装配结构且全为自制口径, 外购材料数)。

    部件数 = 自制部件行数 + 装配结构行数（assemblies）；
    外购材料数 = 外购/标准件/材料·五金行数。
    两者相加 = 部件总行数 + 装配结构行数，与树里「部件 + 外购材料」节点数一致。
    """
    _parts = parts or []
    buy = sum(1 for p in _parts if is_buy_row(p))
    self_n = len(_parts) - buy + len(assemblies or [])
    return self_n, buy


def _truthy(v):
    """把不同介质里的布尔统一成 Python 布尔。

    SQL Server 的 JSON_VALUE 只回字符串（"true" / "false"），直接喂给 is_buy_row
    会把 "false" 当真值（非空字符串）→ 外购材料数虚高。这里只归一**介质的表示形式**，
    「这一行算不算外购」的判断仍然只有 is_buy_row 一处。
    """
    if v is None:
        return False
    if isinstance(v, str):
        return v.strip().lower() not in ("", "0", "false", "no", "null")
    return bool(v)


def split_counts_from_flat(rows):
    """cad_parse_parts 的平铺行 -> (自制部件行数, 外购材料数)。**不含**装配结构行。

    与 split_counts 同一条判据（is_buy_row），差别只在输入不是 parts_json，
    而是「规范化明细表」里一行一行 —— 这张表是 BOM 结构确认表格直接读写的对象，
    用户在界面改 make_type 只改这里，所以列表/快照的计数必须以它为准。

    rows 元素支持三种写法（调用方怎么省事怎么给）：
      · dict：{"make_type":..., "category":..., "_is_standard":...}（SQL 只回这 3 列）
      · dict：{"make_type":..., "extra_json": JSON 字符串或 dict}
      · tuple：(make_type, extra_json)
    调用方再自己补装配结构行数：部件数 = 自制部件行数 + len(assemblies_json)
    （装配结构行不入 cad_parse_parts，见 biz_bom_tree_build：子件 node_type 固定 "P"）。
    """
    _rows = list(rows or [])
    buy = 0
    for r in _rows:
        if isinstance(r, dict):
            ex = r.get("extra_json")
        else:
            ex = r[1] if len(r) > 1 else None
        if isinstance(ex, str):
            try:
                ex = json.loads(ex) or {}
            except ValueError:
                ex = {}
        if not isinstance(ex, dict):
            ex = {}
        mt = r.get("make_type") if isinstance(r, dict) else (r[0] if r else None)
        cat = r.get("category", ex.get("category")) if isinstance(r, dict) else ex.get("category")
        std = (r.get("_is_standard", ex.get("_is_standard")) if isinstance(r, dict)
               else ex.get("_is_standard"))
        if is_buy_row({"make_type": mt, "category": cat, "_is_standard": _truthy(std)}):
            buy += 1
    return len(_rows) - buy, buy
