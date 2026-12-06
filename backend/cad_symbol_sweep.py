# -*- coding: utf-8 -*-
"""符号 sweep：按「块名 + 图层 + 属性键 + 包围盒长宽比」给 INSERT 打分。

背景（2026-12-01，OpenTakeoff 借鉴）：
  OpenTakeoff 的 `symbolsweep.ts` 先给候选符号打分：≥0.92 判匹配，
  0.75~0.92 判 `withheld`（近匹配，需人复核），并披露候选上限与负样本。
  本项目的 CAD 解析结果里 INSERT 没有展开的路径几何，但有
  `block_name/layer/pos/bbox/attribs`，足以做一层**可拒绝**的符号归类：
    · 名称权重最高（同块名是最强证据）；
    · 图层/属性键/长宽比只做加分，不单独定案；
    · 分数落在中间带一律 withheld，绝不静默挑一个模板。
"""
from __future__ import annotations

import re

S_MATCHED = "matched"
S_WITHHELD = "withheld"
S_NONE = "none"

_ACCEPT = 0.92
_NEAR = 0.75
_MAX_CANDIDATES = 5


def _norm(s):
    t = re.sub(r"[\s\r\n\t_-]+", "", str(s or "")).lower()
    return t


def _aspect(bbox):
    if not bbox or len(bbox) < 4:
        return None
    try:
        w = abs(float(bbox[2]) - float(bbox[0]))
        h = abs(float(bbox[3]) - float(bbox[1]))
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    return w / h


def _attr_keys(insert):
    a = insert.get("attribs") if isinstance(insert, dict) else {}
    if not isinstance(a, dict):
        return set()
    return {_norm(k) for k in a.keys() if str(k).strip()}


def _score(insert, tpl):
    """返回 (score, factors)。factors 是前端可读的加分/扣分说明。"""
    factors = []
    score = 0.0
    bin_name = _norm(insert.get("block_name") or insert.get("name"))
    tname = _norm(tpl.get("block_name") or tpl.get("name"))
    if bin_name and tname and bin_name == tname:
        # 同块名是符号归类最强证据；单独命中即可达到采纳阈值，其余特征只加分。
        score += 0.92
        factors.append("块名完全一致 +0.92")
    elif bin_name and tname and (tname in bin_name or bin_name in tname):
        score += 0.50
        factors.append("块名包含 +0.50")
    else:
        factors.append("块名不一致")
    layer = _norm(insert.get("layer"))
    tlayer = _norm(tpl.get("layer"))
    if tlayer and layer:
        if layer == tlayer:
            score += 0.12
            factors.append("图层一致 +0.12")
        elif tlayer in layer or layer in tlayer:
            score += 0.06
            factors.append("图层包含 +0.06")
    keys = _attr_keys(insert)
    tkeys = {_norm(k) for k in (tpl.get("attrib_keys") or [])}
    if tkeys and keys:
        inter = len(keys & tkeys)
        union = len(keys | tkeys)
        if union:
            j = inter / float(union)
            score += 0.18 * j
            factors.append("属性键 Jaccard %.2f +%.2f" % (j, 0.18 * j))
    a = _aspect(insert.get("bbox"))
    ta = tpl.get("aspect")
    if a is not None and ta:
        try:
            ta = float(ta)
        except (TypeError, ValueError):
            ta = None
        if ta and ta > 0:
            ratio = min(a, ta) / max(a, ta)
            score += 0.08 * ratio
            factors.append("长宽比接近 %.2f +%.2f" % (ratio, 0.08 * ratio))
    return round(min(score, 1.0), 4), factors


def sweep_symbols(inserts, templates, accept=_ACCEPT, near=_NEAR,
                  max_candidates=_MAX_CANDIDATES):
    """对 INSERT 列表做可拒绝的模板归类。

    返回 `{matched, withheld, none, candidates, total}`：
      matched  — score >= accept，可直接采用，带证据；
      withheld — near <= score < accept，带 top-N 候选，交人复核；
      none     — 没有近匹配（负样本），不产生任何值。
    """
    templates = [dict(t) for t in (templates or []) if isinstance(t, dict)]
    out = {"matched": [], "withheld": [], "none": [],
           "candidates": [], "total": len(inserts or []),
           "accept": accept, "near": near, "max_candidates": max_candidates}
    for idx, ins in enumerate(inserts or []):
        if not isinstance(ins, dict):
            continue
        scored = []
        for ti, tpl in enumerate(templates):
            sc, factors = _score(ins, tpl)
            if sc <= 0:
                continue
            scored.append({"template_index": ti, "template_id": str(
                tpl.get("id") or tpl.get("block_name") or ""),
                "score": sc, "factors": factors})
        scored.sort(key=lambda v: -v["score"])
        top = scored[:max_candidates]
        best = top[0] if top else None
        base = {
            "insert_index": idx,
            "block_name": str(ins.get("block_name") or ins.get("name") or ""),
            "layer": str(ins.get("layer") or ""),
            "pos": list(ins.get("pos") or [])[:2],
            "bbox": list(ins.get("bbox") or [])[:4] if ins.get("bbox") else None,
            "evidence": [{
                "source": "insert",
                "block_name": str(ins.get("block_name") or ins.get("name") or ""),
                "layer": str(ins.get("layer") or ""),
                "pos": list(ins.get("pos") or [])[:2],
                "bbox": list(ins.get("bbox") or [])[:4] if ins.get("bbox") else None,
                "attrib_keys": sorted(_attr_keys(ins)),
            }],
        }
        if best and best["score"] >= accept:
            rec = dict(base)
            rec.update({"status": S_MATCHED, "symbol_id": best["template_id"],
                        "confidence": best["score"], "confidence_factors": best["factors"],
                        "candidates": top})
            out["matched"].append(rec)
        elif best and best["score"] >= near:
            rec = dict(base)
            rec.update({"status": S_WITHHELD, "symbol_id": "",
                        "confidence": best["score"], "confidence_factors": best["factors"],
                        "candidates": top,
                        "reason": "近匹配 %.2f < 采纳阈值 %.2f，需人工确认模板"
                                  % (best["score"], accept)})
            out["withheld"].append(rec)
            out["candidates"].append({"insert_index": idx, "candidates": top})
        else:
            rec = dict(base)
            rec.update({"status": S_NONE, "symbol_id": "", "confidence": None,
                        "confidence_factors": (best or {}).get("factors") or [],
                        "candidates": top,
                        "reason": "无近匹配，按负样本拒绝"})
            out["none"].append(rec)
    return out


def sweep_prepared(prepared, templates=None, **kw):
    """从 prepared 里取 INSERT 列表做 sweep；templates 为空时只返回空结果。"""
    inserts = []
    for b in (prepared or {}).get("blocks") or []:
        if not isinstance(b, dict):
            continue
        # prepared["blocks"] 是 READ_CAD 的块实例视图；兼容 name/block_name 两种键。
        ins = dict(b)
        if not ins.get("block_name"):
            ins["block_name"] = ins.get("name") or ""
        inserts.append(ins)
    if not templates:
        return {"matched": [], "withheld": [], "none": [], "candidates": [],
                "total": len(inserts), "accept": kw.get("accept", _ACCEPT),
                "near": kw.get("near", _NEAR),
                "max_candidates": kw.get("max_candidates", _MAX_CANDIDATES)}
    return sweep_symbols(inserts, templates, **kw)
