# -*- coding: utf-8 -*-
"""P3 多配置变体：配置签名、选项集与配置归属（2026-11-20）。

问题
----
同一产品常有宽度/深度/高度/材质/门型多个变体（餐边柜 2100*451*900 黑胡桃木、
1800*451*900 白蜡木…）。旧链路只按产品名/图号分组，多个变体被折成一行，
或者取“最大外廓”当所有配置，ERP/MES 拿到的 BOM 没有配置标识。

口径
----
1. 配置属性只从图纸已有文字/字段解析（产品名、spec、material），不猜默认值；
2. `config_id` 是稳定哈希，输入 = 产品前缀 + 版本 + 排序后的属性，重跑不变；
3. 同一前缀下有多个不同 `config_id` 时，子件不能靠前缀硬归属：
   能按自身属性唯一匹配的才落，否则标 `config_conflict=True`，留给人工；
4. 没有变体属性的产品也生成 config_id（前缀+版本），保证每行都有配置身份。
"""
from __future__ import annotations

import hashlib
import json
import re

_DIMS_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*[*xX×]\s*(\d+(?:\.\d+)?)\s*[*xX×]\s*(\d+(?:\.\d+)?)")
_MATERIAL_WORDS = (
    "黑胡桃木", "白蜡木", "水曲柳", "南洋金檀木", "松木", "橡木", "樱桃木",
    "多层板", "刨花板", "密度板", "实木", "岩板", "玻璃", "铝合金", "不锈钢",
    "冷轧钢", "镀锌钢", "亚克力",
)
_DOOR_WORDS = ("右开", "左开", "对开", "单开", "双开", "推拉", "平开", "折叠")


def _num(v):
    try:
        return round(float(v), 3)
    except (TypeError, ValueError):
        return None


def _material_from_text(name="", material=""):
    _m = str(material or "").strip()
    if _m:
        return _m
    _n = str(name or "")
    for _w in _MATERIAL_WORDS:
        if _w in _n:
            return _w
    return ""


def parse_variant_attrs(name="", spec="", material=""):
    """从产品名/规格/材质解析变体属性；解析不出就返回空 dict，不填默认值。"""
    attrs = {}
    _txt = "%s %s" % (name or "", spec or "")
    _m = _DIMS_RE.search(_txt)
    if _m:
        _w, _d, _h = (_num(x) for x in _m.groups())
        if _w and _w > 0:
            attrs["width"] = _w
        if _d and _d > 0:
            attrs["depth"] = _d
        if _h and _h > 0:
            attrs["height"] = _h
    _mat = _material_from_text(name, material)
    if _mat:
        attrs["material"] = _mat
    for _k in _DOOR_WORDS:
        if _k in str(name or ""):
            attrs["door_type"] = _k
            break
    return attrs


def option_set(name="", spec="", material=""):
    """对外展示/导出的选项集（只含解析到的属性）。"""
    return parse_variant_attrs(name, spec, material)


def config_label(attrs):
    _a = attrs or {}
    _parts = []
    _w, _d, _h = _a.get("width"), _a.get("depth"), _a.get("height")
    if _w and _d and _h:
        _parts.append("%g×%g×%g" % (_w, _d, _h))
    elif _w and _h:
        _parts.append("%g×%g" % (_w, _h))
    if _a.get("material"):
        _parts.append(str(_a["material"]))
    if _a.get("door_type"):
        _parts.append(str(_a["door_type"]))
    return " / ".join(_parts)


def config_id(attrs=None, revision="", product_prefix=""):
    """稳定配置 ID：前缀 + 版本 + 排序属性；同一输入重跑不变。"""
    _payload = {
        "product_prefix": str(product_prefix or "").strip(),
        "revision": str(revision or "").strip(),
        "attrs": {str(k): v for k, v in sorted((attrs or {}).items())},
    }
    _blob = json.dumps(_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "cfg_" + hashlib.sha1(_blob.encode("utf-8")).hexdigest()[:16]


def _is_product_row(row):
    if not isinstance(row, dict):
        return False
    if row.get("_is_product_row") or row.get("_frame_placeholder"):
        return True
    _sn = str(row.get("spec_note") or "").strip().upper()
    if _sn.startswith("PRODUCT"):
        return True
    _ex = row.get("extra_json")
    if isinstance(_ex, dict):
        _raw = ((_ex.get("cad_bom") or {}).get("raw") or {})
        if str(_raw.get("evidence") or "").upper().startswith("PRODUCT"):
            return True
    return False


def _revision(tb_meta=None, row=None):
    _tm = tb_meta or {}
    for _k in ("version", "revision", "rev", "版本"):
        _v = _tm.get(_k)
        if _v not in (None, ""):
            return str(_v).strip()
    if isinstance(row, dict):
        _v = row.get("revision")
        if _v not in (None, ""):
            return str(_v).strip()
    return ""


def _prefix(row):
    return str((row or {}).get("product_prefix") or (row or {}).get("product") or "").strip()


def assign_config_ids(parts=None, assemblies=None, tb_meta=None):
    """给 parts/assemblies 就地写 config_id / config_label / option_set / variant_attrs。

    返回 {config_id: {"label", "count", "product_prefix", "attrs"}} 配置矩阵。
    """
    _rows = [r for r in list(parts or []) + list(assemblies or []) if isinstance(r, dict)]
    _base_rev = _revision(tb_meta)
    _products = []
    for _r in _rows:
        if _is_product_row(_r):
            _products.append(_r)
    # 没有显式产品行时，用图纸标题栏建一个默认配置，保证子件有归属。
    if not _products and _rows:
        _tm = tb_meta or {}
        _default = {
            "name": str(_tm.get("name") or ""),
            "spec": str(_tm.get("spec") or ""),
            "material": str(_tm.get("material") or ""),
            "product_prefix": str(_tm.get("drawing_no") or ""),
            "revision": _base_rev,
        }
        _products.append(_default)

    _by_prefix = {}
    # prefix -> (config_id, attrs): 该前缀没有产品行时的回落配置（每前缀一个）。
    _fallback = {}
    _matrix = {}
    for _p in _products:
        _attrs = parse_variant_attrs(_p.get("name"), _p.get("spec"), _p.get("material"))
        _rev = _revision(tb_meta, _p) or _base_rev
        _cid = config_id(_attrs, _rev, _prefix(_p))
        _p["config_id"] = _cid
        _p["config_label"] = config_label(_attrs)
        _p["option_set"] = dict(_attrs)
        _p["variant_attrs"] = dict(_attrs)
        _p["revision"] = _rev
        _p["config_conflict"] = False
        _by_prefix.setdefault(_prefix(_p), []).append((_cid, _attrs, _p))
        _matrix.setdefault(_cid, {
            "label": config_label(_attrs), "count": 0,
            "product_prefix": _prefix(_p), "attrs": dict(_attrs),
            "revision": _rev,
        })

    _product_ids = {id(p) for p in _products}

    for _r in _rows:
        if id(_r) in _product_ids:
            continue
        _pfx = _prefix(_r)
        # 冲突标记每次重算：assign_config_ids 会被重复调用（解析后再次导出/复核），
        # 旧写法只置 True 不清零 → 上一轮的 conflict 会残留成假告警。
        _r["config_conflict"] = False
        _cands, _seen_cid = [], set()
        for _c in (_by_prefix.get(_pfx) or []):
            if _c[0] not in _seen_cid:
                _seen_cid.add(_c[0])
                _cands.append(_c)
        if len(_cands) == 1:
            _cid, _attrs, _p = _cands[0]
            _r.setdefault("config_id", _cid)
            _r.setdefault("config_label", _p.get("config_label") or config_label(_attrs))
            _r.setdefault("option_set", dict(_attrs))
            _r.setdefault("variant_attrs", dict(_attrs))
            _r.setdefault("revision", _p.get("revision") or _base_rev)
        elif len(_cands) > 1:
            # 多配置同前缀：先用行自身属性做唯一匹配，匹配不到不猜。
            _own = parse_variant_attrs(
                _r.get("name"), _r.get("spec"), _r.get("material"))
            _hit = [c for c in _cands if c[1] == _own and _own]
            if len(_hit) == 1:
                _cid, _attrs, _p = _hit[0]
                _r.setdefault("config_id", _cid)
                _r.setdefault("config_label", _p.get("config_label") or config_label(_attrs))
                _r.setdefault("option_set", dict(_attrs))
                _r.setdefault("variant_attrs", dict(_attrs))
                _r.setdefault("revision", _p.get("revision") or _base_rev)
            else:
                _r["config_conflict"] = True
        else:
            # 该前缀没有产品行：按**前缀**回落成一个配置，不能按行自身尺寸各建一个。
            # 口径来源：2026-11-20 审查缺陷 + 亚振无锡项目实测（只读探针跑真实落库
            # cad_parse_result.parts_json）：旧写法 129 行产出 56 个配置、其中 21 个
            # 只有 1 行，配置标签是板件尺寸（如 `2350×100×10 / 金属材质古铜色`）——
            # 板件尺寸不是产品变体，tb_meta["config_matrix"]（BOM 页/ERP 导出）被撑爆。
            _fb = _fallback.get(_pfx)
            if _fb is None:
                _tm = tb_meta or {}
                _attrs = parse_variant_attrs(
                    _tm.get("name"), _tm.get("spec"), _tm.get("material"))
                _cid = config_id(_attrs, _base_rev, _pfx)
                _fb = (_cid, _attrs)
                _fallback[_pfx] = _fb
                _matrix.setdefault(_cid, {
                    "label": config_label(_attrs), "count": 0,
                    "product_prefix": _pfx, "attrs": dict(_attrs),
                    "revision": _base_rev,
                })
            _cid, _attrs = _fb
            _r.setdefault("config_id", _cid)
            _r.setdefault("config_label", config_label(_attrs))
            _r.setdefault("option_set", dict(_attrs))
            _r.setdefault("variant_attrs", dict(_attrs))
            _r.setdefault("revision", _base_rev)

    for _r in _rows:
        _cid = _r.get("config_id")
        if _cid in _matrix:
            _matrix[_cid]["count"] += 1
    # 配置矩阵只保留有行的配置：没有产品行时按标题栏合成的默认配置，如果没有任何
    # 行归属它，留在矩阵里就是一个 count=0 的幽灵配置，BOM 页会凭空多一行空配置。
    _matrix = {k: v for k, v in _matrix.items() if v.get("count")}
    return _matrix
