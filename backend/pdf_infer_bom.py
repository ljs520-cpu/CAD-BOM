# -*- coding: utf-8 -*-
"""非结构类 PDF（家具三视图/外观图）→ 视觉推断 BOM。

为什么单独一个模块
------------------
`pdf_bom_build` 是「钢结构 PDF」规则主干：剖面表、檩条、螺栓、榀数。
家具三视图（如 B12217-CP-15 软包床头柜）没有剖面表，规则主干必出 0 行；
旧版只打一条「AI 复核跳过：无 BOM 行」，于是整份 PDF 看起来「没识别出来数据」。

这里把「图纸里有产品实体、但没有可读明细表」的 PDF 交给视觉模型做**推测**
（复用 `biz_vlm_parse.vlm_infer_render_bom` 的渲染图模板，要求必须输出装配体和部件），
再把模型返回的 `purchased/parts` 归一成主链同构的 BOM 行。所有行明确标记
`_inferred=True`、`remark` 写「VLM 依据图面推断，尺寸为估算」，不伪装成图面实测。
"""
from __future__ import annotations

import os
import re
from typing import List, Optional, Tuple


def _clean(v, n: int = 160) -> str:
    s = re.sub(r"\s+", " ", str(v or "")).strip().strip('"').strip("'")
    return s[:n]


def _norm_spec(raw) -> str:
    """`约828*250*18mm(估)` → `828×250×18`；不能稳定抽出三维数字就保留原文。"""
    s = _clean(raw, 80)
    nums = re.findall(r"\d+(?:\.\d+)?", s)
    if len(nums) >= 3:
        return "×".join(nums[:3])
    return s.replace("*", "×").replace("x", "×").replace("X", "×")


def _num(v) -> float:
    try:
        f = float(v)
        return f if f > 0 else 0.0
    except Exception:                                        # noqa: BLE001
        return 0.0


def _safe_int(v) -> int:
    try:
        return max(1, int(round(float(v))))
    except Exception:                                        # noqa: BLE001
        return 1


def _page_image(path: str) -> str:
    """把 PDF 首页渲染成图；优先复用 `pdf_img/page_00.png`。"""
    try:
        from backend.bom_paths import parse_key_of, resolve_result_dir
        out_dir = os.path.join(resolve_result_dir(parse_key_of(path)), "pdf_img")
    except Exception:                                        # noqa: BLE001
        out_dir = os.path.join(os.path.dirname(os.path.abspath(path)), "pdf_img")
    out = os.path.join(out_dir, "page_00.png")
    if os.path.isfile(out) and os.path.getsize(out) > 1024:
        return out
    os.makedirs(out_dir, exist_ok=True)
    from backend.pdf_vector_facts import render_page_image
    render_page_image(path, out, page_index=0, zoom=1.6)
    return out if os.path.isfile(out) else ""


def _rows_from_payload(data: dict) -> Tuple[List[dict], List[dict]]:
    """把 VLM 的 purchased/parts + assemblies 归一成主链 part/assembly 行。"""
    data = data or {}
    assemblies = []
    for a in (data.get("assemblies") or []):
        if not isinstance(a, dict):
            continue
        name = _clean(a.get("name"))
        if not name:
            continue
        assemblies.append({
            "name": name,
            "part_no": _clean(a.get("part_no")),
            "qty": _safe_int(a.get("qty") or 1),
            "type": "assembly",
            "_src": "pdf_vlm",
            "_inferred": True,
        })
    raw_parts = data.get("purchased") or data.get("parts") or []
    rows = []
    for p in raw_parts:
        if not isinstance(p, dict):
            continue
        name = _clean(p.get("name"))
        if not name:
            continue
        parent = _clean(p.get("parent"))
        make = _clean(p.get("make_type")) or (
            "自制" if re.search(r"板|材|木|软包|海绵|衬", name) else "外购")
        row = {
            "name": name,
            "spec": _norm_spec(p.get("spec")),
            "qty": _safe_int(p.get("qty") or 1),
            "unit": _clean(p.get("unit")) or "件",
            "material": _clean(p.get("material")),
            "make_type": make,
            "parent": parent,
            "part_no": _clean(p.get("part_no")),
            "source": parent or "PDF识图推断",
            "confidence": 0.55,
            "remark": "VLM 依据图面推断，尺寸/数量为估算，需人工核对",
            "_src": "pdf_vlm",
            "_inferred": True,
        }
        rows.append(row)
    # 有 parent 但没有同名装配体时，补一个装配体行，保证树能挂上
    known = {a["name"] for a in assemblies}
    for r in rows:
        p = r.get("parent") or ""
        if p and p not in known:
            assemblies.append({
                "name": p, "part_no": "", "qty": 1, "type": "assembly",
                "_src": "pdf_vlm", "_inferred": True,
            })
            known.add(p)
    return rows, assemblies


def _template_result(path: str, facts: Optional[dict], log: list,
                     reason: str = "") -> Optional[dict]:
    try:
        from backend.pdf_furniture_bom import build_furniture_bom
        res = build_furniture_bom(facts or {})
    except Exception as exc:                                 # noqa: BLE001
        log.append("[pdf] 家具三视图模板失败（%s: %s）"
                   % (type(exc).__name__, str(exc)[:120]))
        return None
    if not res or not res.get("rows"):
        if reason:
            log.append("[pdf] 家具三视图模板不适用：%s" % reason)
        return None
    res["reader"] = res.get("reader") or "家具三视图规则模板（离线兜底）"
    log.append("[pdf] 家具三视图模板兜底：%d 个装配体 / %d 个部件"
               % (len(res.get("assemblies") or []), len(res.get("rows") or [])))
    return res


def infer_pdf_bom(path: str, facts: Optional[dict] = None, cfg: Optional[dict] = None,
                  log: Optional[list] = None, cancel_event=None) -> Optional[dict]:
    """非结构 PDF 的视觉推断；返回 `{rows, assemblies, product, product_no, ...}`。

    只在规则主干 0 行时调用。视觉模型不可用/失败时，退到家具三视图规则模板；
    两者都不可用返回 None，不阻断主链。
    """
    _log = log if log is not None else []
    if cancel_event is not None and getattr(cancel_event, "is_set", lambda: False)():
        raise InterruptedError("用户取消了解析")
    img = _page_image(path)
    if not img:
        _log.append("[pdf] 非结构 PDF 推断：首页渲染失败，转规则模板")
        return _template_result(path, facts, _log, "首页渲染失败")
    try:
        from business_logic.biz_vlm_parse import build_vlm_client, vlm_infer_render_bom
        client, hint = build_vlm_client(cfg)
        if not client:
            _log.append("[pdf] 非结构 PDF 推断：VLM 客户端不可用（%s），转规则模板"
                        % _clean(hint, 120))
            return _template_result(path, facts, _log, "VLM 客户端不可用")
        _log.append("[pdf] 规则主干 0 行 → 非结构家居图，转 VLM 推断内部部件")
        typ, data, asm, gaps = vlm_infer_render_bom(img, client)
        if typ not in ("assembly", "part") or not isinstance(data, dict):
            _log.append("[pdf] 非结构 PDF 推断失败：模型判为 %r，转规则模板" % typ)
            return _template_result(path, facts, _log, "模型未输出装配体")
        rows, assemblies = _rows_from_payload(data)
        if not rows:
            _log.append("[pdf] 非结构 PDF 推断失败：模型未返回部件行，转规则模板")
            return _template_result(path, facts, _log, "模型未返回部件行")
        product = _clean(data.get("product"))
        product_no = _clean(data.get("product_no"))
        title = (facts or {}).get("title") or {}
        if product_no and not title.get("drawing_no"):
            title["drawing_no"] = product_no
        if product and not title.get("name"):
            title["name"] = product
        _log.append("[pdf] 非结构 PDF 推断完成：%d 个装配体 / %d 个部件"
                    % (len(assemblies), len(rows)))
        return {
            "rows": rows,
            "assemblies": assemblies,
            "product": product,
            "product_no": product_no,
            "assumptions": [str(x).strip() for x in (asm or data.get("assumptions") or [])
                            if str(x).strip()],
            "data_gaps": [str(x).strip() for x in (gaps or data.get("data_gaps") or [])
                          if str(x).strip()],
            "reader": "VLM 家具图推断",
        }
    except InterruptedError:
        raise
    except Exception as exc:                                 # noqa: BLE001
        _log.append("[pdf] 非结构 PDF 推断异常（转规则模板）：%s: %s"
                    % (type(exc).__name__, str(exc)[:160]))
        return _template_result(path, facts, _log, "VLM 推断异常")
