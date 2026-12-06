# -*- coding: utf-8 -*-
"""P0 统一 BOM 契约：每行都必须有配置、版本、来源、PMI 引用与证据链（2026-11-20）。

设计边界
--------
- 这是**薄封装**，不改任何现有计价/拆单字段；只补“这一行是谁、哪个版本、从哪来”的
  身份字段，供 BOM 确认页、ERP/MES 导出和后续 AP242 对账共用。
- `config_id / revision / option_set` 由 :mod:`common.bom_config` 统一生成。
- `pmi_ref` 只存引用 ID，不复制 PMI 语义；AP242 导入时由 `backend.cad_ap242` 提供。
- `provenance` 存最小可追溯信息（文件、图号、图框、视图、行号、证据），不存整行。
"""
from __future__ import annotations

from common.bom_config import assign_config_ids

SOURCE_2D = "cad_2d"
SOURCE_AP242 = "step_ap242"
SOURCE_MANUAL = "manual"


def _kind(row, has_child=False):
    if row.get("_is_product_row") or row.get("_frame_placeholder") \
            or row.get("_synthetic_body") or row.get("_is_product_body"):
        return "product" if not row.get("parent") else "assembly"
    _cat = str(row.get("category") or "").strip()
    if _cat == "材料" or row.get("_mat_of"):
        return "material"
    if has_child or str(row.get("node_type") or "").upper() == "A":
        return "assembly"
    return "part"


def attach_bom_contract(parts=None, assemblies=None, tb_meta=None,
                        source=SOURCE_2D, pmi=None):
    """就地补 P0 字段，返回配置矩阵。

    参数
    ----
    parts/assemblies : list[dict]
    tb_meta          : 图纸标题栏（name/drawing_no/version/material…）
    source           : `cad_2d` / `step_ap242` / `manual`
    pmi              : list[dict] 或 {product_name: [pmi_id...]}
    """
    _parts = list(parts or [])
    _asms = list(assemblies or [])
    _matrix = assign_config_ids(_parts, _asms, tb_meta)
    _tm = tb_meta or {}
    _rev_default = ""
    for _k in ("version", "revision", "rev", "版本"):
        if _tm.get(_k) not in (None, ""):
            _rev_default = str(_tm.get(_k)).strip()
            break
    _file = str(_tm.get("file") or _tm.get("pdf_path") or _tm.get("file_name") or "")
    _drawing_no = str(_tm.get("drawing_no") or "")
    _product_name = str(_tm.get("name") or "")

    _pmi_map = {}
    if isinstance(pmi, dict):
        _pmi_map = {str(k): list(v or []) for k, v in pmi.items()}
    elif isinstance(pmi, list):
        for _x in pmi:
            if isinstance(_x, dict):
                _pid = str(_x.get("id") or _x.get("pmi_id") or "").strip()
                if _pid:
                    _pmi_map.setdefault(str(_x.get("product_name") or ""), []).append(_pid)

    # 先建立父子关系，bom_level 才分得出“部件/板件”。
    _kids = {}
    for _r in _parts + _asms:
        _par = str(_r.get("parent") or "").strip()
        if _par:
            _kids.setdefault(_par, set()).add(str(_r.get("name") or "").strip())

    for _r in _parts + _asms:
        if not isinstance(_r, dict):
            continue
        _r.setdefault("bom_source", source)
        _r.setdefault("revision", _rev_default or str(_r.get("revision") or ""))
        _r.setdefault("bom_level", _kind(_r, bool(_kids.get(str(_r.get("name") or "").strip()))))
        _r.setdefault("pmi_ref", list(
            _pmi_map.get(str(_r.get("name") or "")) or _pmi_map.get(_product_name) or []))
        _prov = {
            "source": source,
            "file": _file,
            "drawing_no": _drawing_no or str(_r.get("drawing_no") or ""),
            "frame_idx": _r.get("frame_idx"),
            "seq": _r.get("seq"),
            "view": _r.get("view") or "",
        }
        if str(_r.get("_drawing_no_src") or "").strip() == "source_file":
            _prov["source_file"] = str(_r.get("drawing_no") or "").strip()
        _ev = _r.get("dim_evidence") or _r.get("source_evidence") or _r.get("_origin")
        if _ev:
            _prov["evidence"] = _ev
        _pv = _r.get("provenance")
        if isinstance(_pv, dict):
            for _pk, _pvv in _prov.items():
                _pv.setdefault(_pk, _pvv)
        else:
            _r["provenance"] = _prov
    return _matrix
