# -*- coding: utf-8 -*-
"""表种门禁：先判这张表是什么，再决定能不能按 BOM 读。

背景（2026-12-01，OpenTakeoff 借鉴）：
  `cad_text.extract_text_bom` 过去只认「code/seq + name + qty + ≥3 roles」，
  只要表头像明细表就可能被读成 BOM。家具图纸里同页还常有五金明细、材料图例、
  标题栏、技术要求；它们的表头也含名称/规格/数量，误读后会把五金/图例混进部件。
  这里不改表格聚类，只在读数前后加一道可解释的「表种」判断：
    · bom       明细表/部件表 → 允许走 BOM；
    · hardware  五金/配件转置表 → 只允许 album 的五金路径；
    · legend    材料/颜色/饰面图例 → 不是 BOM；
    · titleblock 标题栏 → 不是 BOM；
    · notes     技术要求/说明 → 不是 BOM；
    · unknown   证据不够 → 保留旧行为，交下游复核，绝不因门禁误杀真 BOM。

原则：只根据图纸上印的表头/标题判，不靠模型猜；unknown 不拒绝。
"""
from __future__ import annotations

import re

K_BOM = "bom"
K_HARDWARE = "hardware"
K_LEGEND = "legend"
K_TITLEBLOCK = "titleblock"
K_NOTES = "notes"
K_UNKNOWN = "unknown"

_KIND_CN = {
    K_BOM: "明细表",
    K_HARDWARE: "五金/配件表",
    K_LEGEND: "材料/饰面图例",
    K_TITLEBLOCK: "标题栏",
    K_NOTES: "技术要求/说明",
    K_UNKNOWN: "未判定表",
}

_T2S = {"號": "号", "稱": "称", "質": "质", "數": "数", "備": "备", "規": "规",
        "圖": "图", "項": "项", "單": "单", "編": "编", "碼": "码", "顏": "颜",
        "標": "标", "準": "准", "類": "类", "總": "总", "裝": "装", "戶": "户",
        "購": "购", "價": "价", "產": "产", "開": "开", "關": "关", "鐵": "铁",
        "鋼": "钢", "銅": "铜", "鋁": "铝", "註": "注", "紙": "纸", "線": "线",
        "點": "点", "圓": "圆", "徑": "径", "說": "说", "聯": "联", "貨": "货"}


def _norm(s):
    t = re.sub(r"[\s\r\n\t]+", "", str(s or ""))
    t = "".join(_T2S.get(ch, ch) for ch in t)
    return t.replace("：", "").replace(":", "").lower()


_BOM_ROLES = {"code", "seq", "name", "qty", "spec", "material", "remark",
              "unit", "make_type", "finished_material"}
_CODE_ROLES = {"code", "seq"}
_QTY_ROLES = {"qty"}

_HW_WORDS = ("五金", "配件", "外购件", "标准件", "紧固件", "铰链", "滑轨",
             "拉手", "门吸", "螺丝", "螺栓", "型号", "品牌", "供应商", "单价")
_LEGEND_WORDS = ("图例", "色卡", "色板", "饰面", "颜色", "材质", "材料编号",
                 "油漆", "木皮", "面料", "岩板", "玻璃")
_TITLE_WORDS = ("图号", "图名", "比例", "日期", "版本", "版次", "设计", "制图",
                "审核", "批准", "校对", "更改", "共张", "第张", "重量")
_NOTE_WORDS = ("技术要求", "技术说明", "说明", "注意事项", "备注", "注：")


def _roles_set(header_roles):
    """兼容 [(x, role)] / [{'role':...}] / ['code','name'] 三种输入。"""
    out = set()
    for item in header_roles or []:
        if isinstance(item, str):
            out.add(item)
        elif isinstance(item, dict):
            out.add(str(item.get("role") or ""))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            out.add(str(item[1] or ""))
    return {x for x in out if x}


def _has_words(texts, words):
    hay = " ".join(_norm(t) for t in (texts or []))
    return any(_norm(w) in hay for w in words)


def classify_table_kind(header_roles=None, header_texts=None, title_texts=None,
                        row_count=0, has_code=None, has_qty=None):
    """返回 `{kind, kind_cn, reason, confidence}`。

    has_code/has_qty 可显式传入（调用方已经算过）；不给则从 roles 推断。
    `unknown` 是合法结果：门禁只拦“证据明确不是 BOM”的表，不拦不确定表。
    """
    roles = _roles_set(header_roles)
    if has_code is None:
        has_code = bool(roles & _CODE_ROLES)
    if has_qty is None:
        has_qty = bool(roles & _QTY_ROLES)
    hdr = list(header_texts or [])
    title = list(title_texts or [])
    reasons = []

    # 1) 标题栏：没有数量列，且标题/表头出现两个以上标题栏词。
    _title_hits = sum(1 for w in _TITLE_WORDS if _has_words(hdr + title, (w,)))
    if not has_qty and _title_hits >= 2:
        reasons.append("标题栏词命中%d个且无数量列" % _title_hits)
        return _out(K_TITLEBLOCK, reasons, 0.9)

    # 2) 技术要求/说明：没有数量列，标题明确是说明。
    if not has_qty and _has_words(title, _NOTE_WORDS):
        reasons.append("标题为技术要求/说明且无数量列")
        return _out(K_NOTES, reasons, 0.85)

    # 3) 材料/饰面图例：没有数量列，出现图例/颜色/饰面词。
    if not has_qty and _has_words(hdr + title, _LEGEND_WORDS):
        reasons.append("表头/标题含图例/颜色/饰面词且无数量列")
        return _out(K_LEGEND, reasons, 0.8)

    # 4) 五金/配件表：有数量，但**没有 code 列**，且表头/标题有五金词。
    #    有 code 列的外购件明细仍按 BOM 读，避免把正常外购件误杀。
    if has_qty and not has_code and _has_words(hdr + title, _HW_WORDS):
        reasons.append("有数量但无图号/序号列，表头含五金/配件词")
        return _out(K_HARDWARE, reasons, 0.8)

    # 5) 明细表：有数量 + 有行首(code/seq) + 有名称；或角色覆盖 4 个以上。
    if has_qty and has_code and "name" in roles:
        reasons.append("数量+行首+名称齐全")
        return _out(K_BOM, reasons, 0.85)
    if len(roles & _BOM_ROLES) >= 4 and has_qty:
        reasons.append("BOM 角色覆盖%d个且含数量" % len(roles & _BOM_ROLES))
        return _out(K_BOM, reasons, 0.7)

    reasons.append("表种证据不足，保留旧行为")
    return _out(K_UNKNOWN, reasons, 0.0)


def _out(kind, reasons, conf):
    return {"kind": kind, "kind_cn": _KIND_CN.get(kind, kind),
            "reason": "；".join(reasons), "confidence": round(conf, 3)}


def is_bom_table(kind):
    """门禁放行：明确 BOM 或证据不足的 unknown；五金/图例/标题栏/说明不放行。"""
    return str(kind or K_UNKNOWN) in (K_BOM, K_UNKNOWN)
