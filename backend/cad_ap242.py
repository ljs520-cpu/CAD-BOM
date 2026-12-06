# -*- coding: utf-8 -*-
"""P2 最小 AP242 闭环：STEP AP242 → 装配树 + 材料/PMI 引用（2026-11-20）。

范围（刻意只做“最小闭环”，不做全语义）：
- 读 ISO-10303-21 DATA 段实体；支持嵌套参数、字符串内逗号/转义；
- 解析 PRODUCT / PRODUCT_DEFINITION / NEXT_ASSEMBLY_USAGE_OCCURRENCE → 装配树；
- 解析 DIMENSIONAL_SIZE / 各类 TOLERANCE / LENGTH_MEASURE_WITH_UNIT → PMI 清单；
- 输出与 2D 链路同构的 dict 行，交给 `common.bom_contract` 补 P0 字段。

不做：
- 不做几何拓扑/曲面重建；
- 不把 AP242 PMI 自动覆盖 2D 推断尺寸（冲突只进 `pmi_ref` / 对账，不静默改数）；
- 不解析所有 AP242 子类型，未知实体只计数并进 warnings。
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter

from common.bom_config import parse_variant_attrs

_ENTITY_RE = re.compile(r"#(\d+)\s*=\s*([A-Z][A-Z0-9_]*)\s*\(")


class Entity:
    __slots__ = ("id", "type", "params", "raw")

    def __init__(self, eid, etype, params, raw):
        self.id = eid
        self.type = etype
        self.params = params
        self.raw = raw


def _split_params(body):
    """按顶层逗号切参数；字符串内的逗号和括号不切。"""
    out, buf, depth, quote, i = [], [], 0, False, 0
    while i < len(body):
        ch = body[i]
        if quote:
            buf.append(ch)
            if ch == "'":
                if i + 1 < len(body) and body[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                quote = False
            i += 1
            continue
        if ch == "'":
            quote = True
            buf.append(ch)
        elif ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            out.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
        i += 1
    if buf:
        out.append("".join(buf).strip())
    return out


def _value(tok):
    t = str(tok or "").strip()
    if not t or t in ("$", "*"):
        return None
    if t.startswith("'") and t.endswith("'"):
        return t[1:-1].replace("''", "'")
    if t.startswith("#"):
        return t
    if t.startswith("(") and t.endswith(")"):
        return [_value(x) for x in _split_params(t[1:-1])]
    try:
        return float(t) if "." in t or "E" in t.upper() else int(t)
    except ValueError:
        return t


def _ref(tok):
    s = str(tok or "").strip()
    return int(s[1:]) if s.startswith("#") and s[1:].isdigit() else None


def _iter_entities(text):
    pos = 0
    n = len(text)
    while pos < n:
        m = _ENTITY_RE.search(text, pos)
        if not m:
            break
        eid, etype = int(m.group(1)), m.group(2)
        start = m.end() - 1              # 指向 '('
        depth, quote, i = 0, False, start
        while i < n:
            ch = text[i]
            if quote:
                if ch == "'":
                    if i + 1 < n and text[i + 1] == "'":
                        i += 2
                        continue
                    quote = False
            elif ch == "'":
                quote = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        if i >= n:
            break
        raw = text[start + 1:i]
        yield Entity(eid, etype, _split_params(raw), raw)
        pos = i + 1


def _header(text):
    out = {}
    m = re.search(r"FILE_NAME\s*\((.*?)\)\s*;", text, re.S)
    if m:
        vals = _split_params(m.group(1))
        if vals:
            out["file_name"] = _value(vals[0])
            out["timestamp"] = _value(vals[1]) if len(vals) > 1 else ""
    m = re.search(r"FILE_SCHEMA\s*\(\((.*?)\)\)\s*;", text, re.S)
    if m:
        out["schema"] = _value(m.group(1))
    return out


def _unit_name(units, ref):
    e = units.get(ref)
    if not e:
        return ""
    if e.type == "SI_UNIT":
        prefix = str(e.params[0] or "").replace(".", "").upper()
        base = str(e.params[1] or "").replace(".", "").upper()
        if base == "METRE":
            return {"MILLI": "mm", "CENTI": "cm", "DECI": "dm", "KILO": "km"}.get(
                prefix, "m" if not prefix else prefix.lower() + "m")
        return (prefix.lower() + base.lower()) if prefix else base.lower()
    if e.type == "CONVERSION_BASED_UNIT":
        return str(_value(e.params[0]) or "")
    return e.type


def _measure_value(e, by_id, units=None):
    """LENGTH_MEASURE_WITH_UNIT / MEASURE_REPRESENTATION_ITEM → (value, unit)。"""
    if not e or not e.params:
        return None, ""
    first = e.params[0]
    val = None
    if isinstance(first, str) and first.startswith("#"):
        target = by_id.get(_ref(first))
        if target:
            if target.type == "LENGTH_MEASURE" and target.params:
                val = target.params[0]
            elif target.type == "MEASURE_REPRESENTATION_ITEM" and target.params:
                val = target.params[0]
            elif target.type == "LENGTH_MEASURE_WITH_UNIT":
                return _measure_value(target, by_id, units)
    elif isinstance(first, (int, float)):
        val = first
    elif isinstance(first, str):
        # LENGTH_MEASURE(1800.) / POSITIVE_LENGTH_MEASURE(1800.) 这类嵌套度量
        m = re.match(r"^[A-Z_]+\s*\(\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+)"
                     r"(?:[Ee][-+]?\d+)?)\s*\)$", first.strip())
        if m:
            val = float(m.group(1))
        else:
            val = _value(first)
    try:
        val = float(val) if val is not None else None
    except (TypeError, ValueError):
        pass
    unit = ""
    if len(e.params) > 1:
        uref = _ref(e.params[1]) if isinstance(e.params[1], str) else None
        unit = _unit_name(units or {}, uref) if uref else str(_value(e.params[1]) or "")
    return val, unit


def _numeric_params(params):
    vals = []
    for p in params:
        if isinstance(p, (int, float)):
            vals.append(float(p))
        elif isinstance(p, list):
            vals.extend(_numeric_params(p))
        elif isinstance(p, str) and p.startswith("#"):
            continue
    return vals


def parse_ap242(path):
    """解析 AP242/STEP 文件 → dict。失败抛 ValueError，不返回半截成功。"""
    path = os.path.abspath(str(path))
    with open(path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    if "ISO-10303-21" not in text[:4000]:
        raise ValueError("不是 ISO-10303-21 STEP 文件：%s" % path)
    header = _header(text)
    ents = list(_iter_entities(text))
    by_id = {e.id: e for e in ents}
    types = Counter(e.type for e in ents)

    products, pdfs, pds = {}, {}, {}
    for e in ents:
        if e.type == "PRODUCT" and len(e.params) >= 2:
            products[e.id] = {"id": str(_value(e.params[0]) or e.id),
                              "name": str(_value(e.params[1]) or ""),
                              "description": str(_value(e.params[2]) or "")}
        elif e.type == "PRODUCT_DEFINITION_FORMATION" and e.params:
            pdfs[e.id] = _ref(e.params[2]) if len(e.params) > 2 else None
        elif e.type == "PRODUCT_DEFINITION" and e.params:
            pds[e.id] = _ref(e.params[2]) if len(e.params) > 2 else None

    pd_name = {}
    for pd, pdf in pds.items():
        prod = products.get(pdfs.get(pdf) or 0)
        pd_name[pd] = (prod or {}).get("name") or ("PD_%d" % pd)
    # 兼容“PRODUCT_DEFINITION 直接挂 PRODUCT”的非标准导出
    for e in ents:
        if e.type == "PRODUCT_DEFINITION" and len(e.params) >= 3:
            ref = _ref(e.params[2])
            if ref in products:
                pd_name[e.id] = products[ref]["name"]

    edges = []
    for e in ents:
        if e.type != "NEXT_ASSEMBLY_USAGE_OCCURRENCE" or len(e.params) < 5:
            continue
        parent, child = _ref(e.params[3]), _ref(e.params[4])
        if parent and child:
            edges.append({"parent": parent, "child": child,
                          "qty": 1, "designator": str(_value(e.params[5]) or "")
                          if len(e.params) > 5 else ""})

    child_ids = {x["child"] for x in edges}
    roots = [pd for pd in pd_name if pd not in child_ids]

    def _node(pd, level=1, prefix=""):
        _nm = pd_name.get(pd, "PD_%d" % pd)
        _attrs = parse_variant_attrs(_nm, "", "")
        _pfx = prefix or (_nm.split()[0] if _nm.split() else _nm)
        return {
            "name": _nm,
            "part_no": str(_attrs.get("product_id") or pd),
            "level": level,
            "qty": 1,
            "node_type": "P" if level == 1 else "A",
            "product_prefix": _pfx,
            "_is_product_row": level == 1,
            "make_type": "自制",
            "source": "step_ap242",
            "bom_source": "step_ap242",
            "variant_attrs": _attrs,
            "children": [],
        }

    def _build(pd, level=1, seen=None, prefix=""):
        seen = seen or set()
        if pd in seen:
            return _node(pd, level, prefix)
        seen = set(seen) | {pd}
        node = _node(pd, level, prefix)
        kids = []
        for ed in edges:
            if ed["parent"] == pd:
                kids.append(_build(ed["child"], level + 1, seen, node["product_prefix"]))
        node["children"] = kids
        node["node_type"] = "A" if kids else "P"
        return node

    root_nodes = [_build(pd, 1) for pd in roots]
    if not root_nodes and pd_name:
        root_nodes = [_build(next(iter(pd_name)), 1)]

    # 材料：取 MATERIAL_DESIGNATION 原文；挂到根产品上（无装配引用时全局）
    materials = []
    for e in ents:
        if e.type == "MATERIAL_DESIGNATION" and e.params:
            _m = str(_value(e.params[0]) or "").strip()
            if _m:
                materials.append(_m)
    for _n in root_nodes:
        if materials and not _n.get("material"):
            _n["material"] = materials[0]

    units = {e.id: e for e in ents if e.type in ("SI_UNIT", "CONVERSION_BASED_UNIT")}
    pmi = []
    for e in ents:
        _is_dim = ("DIMENSION" in e.type or "TOLERANCE" in e.type
                   or e.type in ("DATUM", "DATUM_FEATURE", "DRAUGHTING_CALLOUT"))
        if not _is_dim:
            continue
        _name = str(_value(e.params[0]) or "") if e.params else ""
        _val, _unit = None, ""
        # 语义 PMI 通常引用 LENGTH_MEASURE_WITH_UNIT，而不是把数值摊在自己参数里
        for _tok in e.params:
            _r = _ref(_tok) if isinstance(_tok, str) else None
            _t = by_id.get(_r) if _r else None
            if _t and _t.type in ("LENGTH_MEASURE_WITH_UNIT",
                                  "MEASURE_REPRESENTATION_ITEM"):
                _val, _unit = _measure_value(_t, by_id, units)
                if _val is not None:
                    break
        if _val is None:
            _vals = _numeric_params(e.params)
            _val = _vals[0] if _vals else None
        if not _unit and len(e.params) > 1:
            _r = _ref(e.params[1]) if isinstance(e.params[1], str) else None
            if _r and _r in units:
                _unit = _unit_name(units, _r)
        pmi.append({
            "id": "pmi_%d" % e.id,
            "entity": e.type,
            "name": _name,
            "value": _val,
            "unit": _unit,
            "product_name": root_nodes[0]["name"] if root_nodes else "",
        })

    flat = []

    def _flat(node, parent=""):
        _row = {k: v for k, v in node.items() if k != "children"}
        _row["parent"] = parent
        flat.append(_row)
        for c in node.get("children") or []:
            _flat(c, node["name"])

    for r in root_nodes:
        _flat(r)

    return {
        "ok": True,
        "file": path,
        "header": header,
        "products": root_nodes,
        "parts": flat,
        "pmi": pmi,
        "materials": materials,
        "stats": {
            "entities": len(ents),
            "types": {k: v for k, v in types.most_common(20)},
            "products": len(products),
            "assembly_edges": len(edges),
            "pmi": len(pmi),
        },
        "warnings": [] if pmi else ["未找到 PMI/DIMENSIONAL_SIZE/TOLERANCE 实体"],
    }


def to_bom_rows(result):
    """AP242 结果 → 统一 BOM 行（P0 字段在调用方 `attach_bom_contract` 补）。"""
    from common.bom_contract import attach_bom_contract

    parts = list(result.get("parts") or [])
    _file_name = (result.get("header") or {}).get("file_name", "")
    matrix = attach_bom_contract(
        parts, [],
        {"name": _file_name, "file": result.get("file") or "", "drawing_no": _file_name},
        source="step_ap242", pmi=result.get("pmi"))
    return parts, matrix


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("usage: python -m backend.cad_ap242 <file.step> [out.json]")
        raise SystemExit(2)
    res = parse_ap242(sys.argv[1])
    print(json.dumps({k: v for k, v in res.items() if k != "products"}, ensure_ascii=False, indent=2))
    if len(sys.argv) > 2:
        with open(sys.argv[2], "w", encoding="utf-8") as f:
            json.dump(res, f, ensure_ascii=False, indent=2)
