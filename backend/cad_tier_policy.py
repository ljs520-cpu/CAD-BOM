# -*- coding: utf-8 -*-
"""取数路径闸门：① 原生属性 → ② 几何/规则 → ③ 视觉推理（2026-10-22 用户口径）。

用户口径（原文）
--------------
「代码一定要这三条路线，保证数据准确，如果前俩个都没有数据再让 ai 推理数据出来。」

三条路径的准确率与成本（用户给出的口径）
------------------------------------
  ① 原生属性   DXF/DWG 里已经填好的 ATTRIB / 明细栏图面文字，≈100%；
               一次性建库后边际成本 ≈0。
  ② 几何/规则  图框归属、标题栏部件名、轮廓量测、材质/层级/自制外购规则，70~90%；
               规则一次性开发，之后边际成本 ≈0。
  ③ 视觉推理    VLM 读图，85~95%；每张图都要付推理算力与时间。

本模块**只做闸门与账本，不改解析结果**：
  · row_tier：给一行定位来源层级（显式 `_tier` 优先，否则看 `_src` / `_qty_src`）；
  · audit：统计 ①②③ 各产出多少行、数量列各由谁提供、还缺多少；
  · vision_gate：①② 之后仍有空值才允许 ③；没有空缺就不该付推理成本；
  · ledger_line：一条可核对的日志（哪一层给了多少行、数量列来自谁、还缺什么）。

兼容性：纯新增模块、无重依赖；调用方全部惰性 import，异常时照旧走原路径。
"""

TIER_ATTR = 1
TIER_GEOM = 2
TIER_VISION = 3
TIERS = (TIER_ATTR, TIER_GEOM, TIER_VISION)
TIER_NAME = {TIER_ATTR: "① 原生属性",
             TIER_GEOM: "② 几何/规则",
             TIER_VISION: "③ 视觉推理"}

FIELDS = ("name", "code", "spec", "material", "qty")
_FIELD_TEXT = {"name": "名称", "code": "编码", "spec": "规格",
               "material": "材质", "qty": "数量"}


def is_blank(v):
    """空值判定。0 / "0" 不算空（数量 0 是另一种问题，不能被静默补掉）。"""
    if v is None:
        return True
    if isinstance(v, str):
        return not v.strip()
    return False


def row_tier(row):
    """一行部件的来源层级。显式 `_tier` 优先 —— 采集端最清楚自己走的是哪条路。"""
    if not isinstance(row, dict):
        return TIER_ATTR
    try:
        t = int(row.get("_tier") or 0)
        if t in TIER_NAME:
            return t
    except (TypeError, ValueError):
        pass
    s = str(row.get("_src") or "").strip().lower()
    if s in ("frame", "scheme", "rule", "geom", "vector"):
        return TIER_GEOM
    if s in ("ai", "vlm", "vision"):
        return TIER_VISION
    return TIER_ATTR          # attrib / album / 明细栏文字 / 未标注


def qty_tier(row):
    """数量这一列由哪条路给出；空 → None。

    行可以来自②（图框标题栏），数量却由③补 —— 账本必须如实显示③，
    否则「AI 只补了 3 处」这件事在汇总里会消失。
    """
    if not isinstance(row, dict) or is_blank(row.get("qty")):
        return None
    if str(row.get("_qty_src") or "").strip().lower() in ("vlm", "ai"):
        return TIER_VISION
    return row_tier(row)


def audit(rows):
    """→ {rows, tiers:{1,2,3}, qty:{1,2,3}, blank:{field: n}}。"""
    out = {"rows": 0, "tiers": {t: 0 for t in TIERS},
           "qty": {t: 0 for t in TIERS}, "blank": {f: 0 for f in FIELDS}}
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        out["rows"] += 1
        out["tiers"][row_tier(r)] += 1
        qt = qty_tier(r)
        if qt:
            out["qty"][qt] += 1
        for f in FIELDS:
            if is_blank(r.get(f)):
                out["blank"][f] += 1
    return out


def vision_gate(rows, fields=("name", "qty")):
    """①② 之后仍有空值 → (True, {字段: 空缺行数})；全无空缺 → (False, {})。"""
    a = audit(rows)
    need = {f: a["blank"][f] for f in fields if a["blank"][f]}
    return bool(need), need


def ledger_line(a, fields=("name", "qty")):
    """可核对的账本：每层行数 / 数量列来源 / 仍缺什么。"""
    t = (a or {}).get("tiers") or {}
    q = (a or {}).get("qty") or {}
    b = (a or {}).get("blank") or {}
    s = ("① 原生属性 %d 行 → ② 几何/规则 %d 行 → ③ 视觉推理 %d 行"
         % (t.get(TIER_ATTR, 0), t.get(TIER_GEOM, 0), t.get(TIER_VISION, 0)))
    s += "｜数量列 ① %d / ② %d / ③ %d" % (
        q.get(TIER_ATTR, 0), q.get(TIER_GEOM, 0), q.get(TIER_VISION, 0))
    miss = ["%s %d" % (_FIELD_TEXT.get(f, f), b.get(f, 0)) for f in fields if b.get(f)]
    s += ("；仍空缺：" + "、".join(miss)) if miss else "；无空缺（③ 无需调用）"
    return s
