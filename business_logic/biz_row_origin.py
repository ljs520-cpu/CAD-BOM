# -*- coding: utf-8 -*-
"""biz_row_origin —— 每一行 BOM 数据的**产出溯源**（2026-11-19）。

用户口径：「之后产生的数据都得标记好从那里输出的日志」。

为什么要单独一个模块：
  BOM 一行可能来自 vlm 逐帧识别、属性块直读、明细栏文本、图面标注、柜体展开、
  材料派生六个通道，落库后只剩 name/spec，出错时只能靠人回忆是哪条规则产的。
  这里给每一行写一个结构化的 origin（模块.函数.规则），同时
  ① 留在内存 `_origin`（解析日志逐类汇总用）
  ② 写进 `extra_json.origin`（落库后前端/审计仍能查到）
  ③ 统一 `describe()` 生成一句人话，供日志与 tooltip 直接显示。

不改任何业务数值，只加标记。
"""
from __future__ import annotations

import json
import math

# 决策状态：accepted 才允许无提示下行；其余状态必须带 reason，前端可见。
D_ACCEPTED = "accepted"
D_WITHHELD = "withheld"
D_AMBIGUOUS = "ambiguous"
D_MISSING = "missing"
D_PROTECTED = "protected"
_D_STATUS = (D_ACCEPTED, D_WITHHELD, D_AMBIGUOUS, D_MISSING, D_PROTECTED)

# 产出通道 → 中文标签（前端/日志显示用；与 _origin["channel"] 一一对应）
CH_LABEL = {
    "vlm": "大模型逐帧识图",
    "attr": "属性块直读",
    "text_bom": "明细栏文本",
    "frame_text": "图框文字",
    "design_text": "设计图标注",
    "expand": "柜体展开",
    "derived": "材料派生",
    "manual": "人工录入",
    "unknown": "未标注",
}


def _extra_dict(row):
    """取/建可写的 extra_json（兼容历史 data 里它是 JSON 文本）。"""
    ex = row.get("extra_json")
    if isinstance(ex, str):
        try:
            parsed = json.loads(ex)
        except (ValueError, TypeError):
            parsed = None
        ex = parsed if isinstance(parsed, dict) else {}
    elif not isinstance(ex, dict):
        ex = {}
    row["extra_json"] = ex
    return ex


def _clean_conf(v):
    """置信度只接受有限 0~1；模型给字符串/布尔一律视为没给，不伪造精度。"""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return round(max(0.0, min(1.0, f)), 4)


def _clean_list(v):
    """证据/候选必须是可 JSON 序列化的 list[dict]，单 dict 也接。"""
    if v in (None, "", [], {}):
        return []
    if isinstance(v, dict):
        return [dict(v)]
    if isinstance(v, (list, tuple)):
        return [dict(x) for x in v if isinstance(x, dict)]
    return [{"text": str(v)}]


def _decision_obj(status, reason="", candidates=None, evidence=None, method="",
                  actor="", confidence=None, factors=None, assignment=None,
                  rule_id="", seed_id="", field="", value=None):
    st = str(status or D_ACCEPTED).strip().lower()
    if st not in _D_STATUS:
        st = D_WITHHELD
    return {
        "field": str(field or ""),
        "status": st,
        "reason": str(reason or ""),
        "candidates": _clean_list(candidates),
        "evidence": _clean_list(evidence),
        "method": str(method or ""),
        "actor": str(actor or ""),
        "confidence": _clean_conf(confidence),
        "factors": [str(x) for x in (factors or []) if str(x).strip()],
        "assignment": dict(assignment) if isinstance(assignment, dict) else {},
        "rule_id": str(rule_id or ""),
        "seed_id": str(seed_id or ""),
        "value": value,
    }


def set_decision(row, status=D_ACCEPTED, field="", reason="", candidates=None,
                 evidence=None, method="", actor="", confidence=None, factors=None,
                 assignment=None, rule_id="", seed_id="", value=None):
    """写一条可审计决策；field 为空表示整行，非空表示某字段。

    这不是异常日志，而是“值 + 状态 + 证据 + 候选 + 规则来源”的单一协议：
      · accepted  → 正常采用；
      · ambiguous → 有多个候选，未替用户选；
      · missing   → 图纸没给，留空；
      · withheld  → 读到了但证据不足/规则不确定，暂时不出值；
      · protected → 人工/已审核值，系统不得覆盖。
    每次写字段决策都会同步 `withheld` 列表（前端只读这一份，不自己推断）。
    """
    if not isinstance(row, dict):
        return row
    d = _decision_obj(status, reason=reason, candidates=candidates,
                      evidence=evidence, method=method, actor=actor,
                      confidence=confidence, factors=factors,
                      assignment=assignment, rule_id=rule_id,
                      seed_id=seed_id, field=field, value=value)
    if field:
        fields = row.setdefault("field_decisions", {})
        if not isinstance(fields, dict):
            fields = {}
            row["field_decisions"] = fields
        fields[d["field"]] = d
        hold = [x for x in (row.get("withheld") or [])
                if isinstance(x, dict) and x.get("field") != d["field"]]
        if d["status"] != D_ACCEPTED:
            hold.append({k: d.get(k) for k in (
                "field", "status", "reason", "candidates", "evidence",
                "method", "actor", "confidence", "factors", "assignment",
                "rule_id", "seed_id", "value")})
        row["withheld"] = hold
    else:
        row["decision"] = d

    # 汇总行状态：任一字段 withheld/ambiguous/missing 都算整行非 accepted。
    holds = row.get("withheld") or []
    if holds:
        st = D_WITHHELD
        reasons = [x.get("reason") for x in holds if x.get("reason")]
        summary = _decision_obj(st, reason="；".join(reasons[:3]),
                                candidates=[c for x in holds for c in (x.get("candidates") or [])],
                                evidence=[e for x in holds for e in (x.get("evidence") or [])],
                                method=method, actor=actor, confidence=confidence,
                                factors=factors, assignment=assignment,
                                rule_id=rule_id, seed_id=seed_id)
    else:
        summary = d if not field else _decision_obj(D_ACCEPTED)
    row["decision"] = summary
    ex = _extra_dict(row)
    ex["decision"] = dict(summary)
    ex["field_decisions"] = dict(row.get("field_decisions") or {})
    ex["withheld"] = list(row.get("withheld") or [])
    return row


def withhold(row, field="", reason="", candidates=None, evidence=None,
             status=D_WITHHELD, **meta):
    """拒绝/暂缓一条字段或整行；reason 必填，调用方不能静默留空。"""
    return set_decision(row, status=status, field=field,
                        reason=reason or "证据不足，暂不输出",
                        candidates=candidates, evidence=evidence, **meta)


def decision(row, field=""):
    """读决策：先内存顶层，再 extra_json；字段不存在返回空 dict。"""
    if not isinstance(row, dict):
        return {}
    if field:
        d = (row.get("field_decisions") or {}).get(field)
        if isinstance(d, dict):
            return d
        ex = _extra_dict(row)
        d = (ex.get("field_decisions") or {}).get(field)
        return d if isinstance(d, dict) else {}
    d = row.get("decision")
    if isinstance(d, dict) and d.get("status"):
        return d
    ex = _extra_dict(row)
    d = ex.get("decision")
    return d if isinstance(d, dict) else {}


def withheld(row):
    """读行上所有非 accepted 字段决策（前端/质量层唯一入口）。"""
    if not isinstance(row, dict):
        return []
    out = row.get("withheld")
    if not isinstance(out, list):
        out = _extra_dict(row).get("withheld") or []
    return [x for x in out if isinstance(x, dict)]


def describe_decision(row, field=""):
    """人话描述：`withheld · ERP编码：尺寸不符（候选 2）`。"""
    d = decision(row, field=field)
    if not d:
        return ""
    st = d.get("status") or ""
    label = {"withheld": "暂缓", "ambiguous": "多候选", "missing": "缺值",
             "protected": "保护", "accepted": "采用"}.get(st, st)
    tail = []
    if d.get("reason"):
        tail.append(str(d["reason"]))
    if d.get("candidates"):
        tail.append("候选%d" % len(d["candidates"]))
    return "%s%s" % (label, ("：" + " / ".join(tail)) if tail else "")


def tag(row, channel, module, func, rule="", detail="", parent=None):
    """给一行打产出标记。幂等：同一行重复打标会保留首次来源并追加「再次写入」。"""
    if not isinstance(row, dict):
        return row
    origin = {
        "channel": str(channel or "unknown"),
        "module": str(module or ""),
        "func": str(func or ""),
        "rule": str(rule or ""),
        "detail": str(detail or ""),
    }
    if parent:
        origin["parent"] = str(parent)
    prev = row.get("_origin")
    if isinstance(prev, dict) and prev.get("module") and prev.get("module") != origin["module"]:
        origin["rewritten_from"] = "%s.%s" % (prev.get("module"), prev.get("func"))
    row["_origin"] = origin
    # ★ 2026-11-19：必须同时写**顶层** `origin`。落库时 `_part_row` 的 extra 取自
    #   `p.items()` 里「不在 PARSE_PART_COLS 的键」—— `extra_json` 本身是列名，
    #   只在它里面塞 origin 会被丢掉（实测落库后 extra_json 里 origin=None）。
    row["origin"] = dict(origin)
    _extra_dict(row)["origin"] = dict(origin)
    return row


def get(row):
    """读行的产出标记（先看内存，再回落到 extra_json）。"""
    if not isinstance(row, dict):
        return {}
    o = row.get("_origin")
    if isinstance(o, dict) and o.get("module"):
        return o
    # 落库读回：顶层 origin（_part_row 平进 extra_json），或 extra_json 里的 origin
    o = row.get("origin")
    if isinstance(o, dict) and o.get("module"):
        return o
    ex = row.get("extra_json")
    if isinstance(ex, str):
        try:
            ex = json.loads(ex)
        except (ValueError, TypeError):
            return {}
    if isinstance(ex, dict) and isinstance(ex.get("origin"), dict):
        return ex["origin"]
    return {}


def describe(row, short=False):
    """人话描述：`材料派生 · biz_analysis_materials.derive_analysis_materials`。"""
    o = get(row)
    if not o:
        return ""
    ch = CH_LABEL.get(o.get("channel"), o.get("channel") or "")
    loc = "%s.%s" % (o.get("module") or "?", o.get("func") or "?")
    if short:
        return loc
    rule = ("·%s" % o["rule"]) if o.get("rule") else ""
    detail = ("（%s）" % o["detail"]) if o.get("detail") else ""
    return "%s · %s%s%s" % (ch, loc, rule, detail)


def tally(parts):
    """按产出通道计数，供解析日志一行汇总（不改变数据）。"""
    out = {}
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        o = get(p)
        k = (o.get("channel") or "unknown")
        out[k] = out.get(k, 0) + 1
    return out


def summary_line(parts):
    """`来源：大模型逐帧识图 62 · 明细栏文本 12 · 材料派生 24`（空则返回空串）。"""
    t = tally(parts)
    if not t:
        return ""
    order = ["vlm", "attr", "text_bom", "frame_text", "design_text",
             "expand", "derived", "manual", "unknown"]
    items = []
    for k in order:
        if t.get(k):
            items.append("%s %d" % (CH_LABEL.get(k, k), t[k]))
    for k in t:
        if k not in order:
            items.append("%s %d" % (k, t[k]))
    return "来源：" + " · ".join(items)
