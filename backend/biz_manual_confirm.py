# -*- coding: utf-8 -*-
"""人工确认覆盖层：体检时填的值，按图纸 / 全局持久化，解析时最高优先级。

存储 `data/manual_confirm.json`，原子替换 + 进程内锁，不动数据库。
绑定键：part_no 优先；无号用 name|spec 哈希；体检候选按名称哈希，
解析出真 BOM 后按同名兜底，保证“先填后解析”也能生效。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
from typing import Any, Dict, List, Optional

STORE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "data", "manual_confirm.json")
_LOCK = threading.RLock()
_BASE_FIELDS = ("name", "spec", "material", "qty", "thickness")
_DEFAULT_RULE = {
    "fields": "name|spec|material|qty",
    "label_name": "名称", "label_spec": "规格 / 尺寸", "label_material": "材质",
    "label_qty": "数量", "label_thickness": "厚度",
    "unknown_words": "待确认|待核对|未知|未识别|未命名|unidentified|unknown|n/a|问号|？|?",
    "preflight_statuses": "incomplete|review",
}
FIELDS = _BASE_FIELDS          # 对外兼容；运行期用 _fields() 读前端配置


def _rule_cfg() -> Dict[str, Any]:
    """补录字段/标签/待确认词走「设置 → 解析规则 → 补录字段」，不在代码里写死。"""
    try:
        from business_logic import bom_rules as _br
        cfg = _br.get_rules("manual_confirm_rules") or {}
    except Exception:                                        # noqa: BLE001
        cfg = {}
    return {**_DEFAULT_RULE, **(cfg if isinstance(cfg, dict) else {})}


def _fields() -> tuple:
    raw = str(_rule_cfg().get("fields") or "").strip()
    order = [x.strip() for x in raw.replace(",", "|").split("|") if x.strip()]
    order = [x for x in order if x in _BASE_FIELDS]
    return tuple(order) or _BASE_FIELDS


def _label(field: str) -> str:
    return str(_rule_cfg().get("label_" + field) or field)


def _unknown_words() -> tuple:
    raw = str(_rule_cfg().get("unknown_words") or "").strip()
    return tuple(x.strip() for x in raw.split("|") if x.strip())


def _preflight_statuses() -> tuple:
    raw = str(_rule_cfg().get("preflight_statuses") or "").strip()
    return tuple(x.strip() for x in raw.split("|") if x.strip())


def _blank() -> Dict[str, Any]:
    return {"version": 1, "global": {"parts": {}, "identity": {}}, "by_key": {}}


def _key(key: Any) -> str:
    return str(key or "").strip()[:180]


def load() -> Dict[str, Any]:
    """读覆盖层；坏文件按空白处理，不阻断解析。"""
    if not os.path.isfile(STORE):
        return _blank()
    try:
        with open(STORE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return _blank()
        data.setdefault("version", 1)
        data.setdefault("global", {}).setdefault("parts", {})
        data.setdefault("global", {}).setdefault("identity", {})
        if not isinstance(data.get("by_key"), dict):
            data["by_key"] = {}
        return data
    except Exception as e:                                  # noqa: BLE001
        logging.getLogger(__name__).warning("人工确认层读取失败：%s: %s",
                                            type(e).__name__, e, exc_info=True)
        return _blank()


def save(data: Dict[str, Any]) -> bool:
    """原子落盘（tmp + os.replace），避免进程与界面同时写坏文件。"""
    try:
        folder = os.path.dirname(STORE)
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix="manual_confirm_", suffix=".json",
                                   dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, STORE)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return True
    except Exception as e:                                  # noqa: BLE001
        logging.getLogger(__name__).warning("人工确认层落盘失败：%s: %s",
                                            type(e).__name__, e, exc_info=True)
        return False


def name_rid(name: Any) -> str:
    raw = str(name or "").strip().lower()
    return "nm:" + hashlib.md5(raw.encode("utf-8")).hexdigest()[:12] if raw else ""


def rid_of(part: Dict[str, Any]) -> str:
    explicit = str((part or {}).get("_rid") or "").strip()
    if explicit:
        return explicit
    pno = str((part or {}).get("part_no") or "").strip()
    if pno:
        return "no:" + pno
    raw = "%s|%s" % (str((part or {}).get("name") or "").strip(),
                     str((part or {}).get("spec") or "").strip())
    return "id:" + hashlib.md5(raw.encode("utf-8")).hexdigest()[:12]


def _extra(raw: Any) -> Dict[str, Any]:
    try:
        ex = json.loads(raw or "{}") if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        ex = {}
    return ex if isinstance(ex, dict) else {}


def parts_from_db_rows(rows: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """`cad_parse_parts` 行 → 快检 parts；排除材料/工序派生行。"""
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        d = dict(r)
        ex = _extra(d.pop("extra_json", ""))
        if str(ex.get("category") or "").strip() in ("材料", "工序"):
            continue
        d["gap_fields"] = ex.get("gap_fields") or []
        for f in ("decision", "field_decisions"):
            d[f] = ex.get(f) if isinstance(ex.get(f), dict) else {}
        d["withheld"] = ex.get("withheld") if isinstance(ex.get("withheld"), list) else []
        d["source_evidence"] = (ex.get("source_evidence")
                                if isinstance(ex.get("source_evidence"), list) else [])
        d["_drawing_no_src"] = ex.get("_drawing_no_src") or ""
        prov = ex.get("provenance") if isinstance(ex.get("provenance"), dict) else {}
        d["_provenance_drawing_no"] = str(prov.get("drawing_no") or "").strip()
        out.append(d)
    return out


def _preflight_report(key: str, path: str = "") -> Dict[str, Any]:
    """按图纸 key 找体检报告；不重跑 VLM / 不读 CAD。"""
    try:
        from business_logic import biz_drawing_preflight as pf
        folder = str(getattr(pf, "_PREFLIGHT_DISK_DIR", "") or "")
    except Exception:                                        # noqa: BLE001
        pf, folder = None, ""
    hits = []
    if folder and os.path.isdir(folder):
        for ent in os.scandir(folder):
            if not ent.name.endswith(".json"):
                continue
            try:
                with open(ent.path, "r", encoding="utf-8") as f:
                    d = json.load(f)
            except Exception:                                # noqa: BLE001
                continue
            if not isinstance(d, dict):
                continue
            stem = os.path.splitext(os.path.basename(str(d.get("file") or "")))[0]
            if stem.strip().lower() == _key(key).lower():
                hits.append((ent.stat().st_mtime, d))
    if hits:
        return max(hits, key=lambda x: x[0])[1]
    if path:
        try:
            hit = pf.cached_preflight(path)
            return hit if isinstance(hit, dict) else {}
        except Exception:                                    # noqa: BLE001
            pass
    return {}


def _check_value(checks, label):
    for c in checks or []:
        if isinstance(c, dict) and str(c.get("label") or "").strip() == label:
            v = c.get("value")
            return str(v).strip() if v not in (None, "", [], {}) else ""
    return ""


def parts_from_preflight(key: str, path: str = "") -> List[Dict[str, Any]]:
    """体检报告里的不完整板件/五金 → 可人工确认的轻量行。"""
    comp = (_preflight_report(key, path) or {}).get("components")
    items = (comp or {}).get("items") if isinstance(comp, dict) else None
    out = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "").strip() not in _preflight_statuses():
            continue
        checks = item.get("checks") or []
        name = str(item.get("name") or _check_value(checks, "名称") or "").strip()
        if not name:
            continue
        gaps = []
        for c in checks:
            if not isinstance(c, dict) or str(c.get("status") or "") != "missing":
                continue
            label = str(c.get("label") or "")
            field = ("qty" if "数量" in label else
                     "material" if "材质" in label else
                     "spec" if ("长×宽×厚" in label or "厚度" in label) else
                     "name" if label == "名称" else "")
            if field and field not in gaps:
                gaps.append(field)
        out.append({
            "part_no": "", "name": name,
            "spec": _check_value(checks, "长×宽×厚") or _check_value(checks, "厚度"),
            "material": _check_value(checks, "材质/饰面声明"),
            "qty": _check_value(checks, "数量"),
            "gap_fields": [{"field": f, "preflight": True} for f in gaps],
            "_rid": name_rid(name), "_source": "preflight",
        })
    return out


def _is_unknown(value: Any) -> bool:
    s = str(value or "").strip().lower()
    if not s or s in ("-", "—", "null", "none"):
        return True
    return any(t.lower() in s for t in _unknown_words())


def _has_gap_field(part: Dict[str, Any], field: str) -> bool:
    return any(isinstance(it, dict) and (
        str(it.get("field") or "").strip() == field or
        (field == "spec" and str(it.get("field") or "") in ("size", "spec", "thickness"))
    ) for it in (part.get("gap_fields") or []))


def _identity_values(key: str, hint: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    data = load()
    k = _key(key)
    kid = (data["by_key"].get(k) or {}).get("identity") or {}
    gid = (data.get("global") or {}).get("identity") or {}
    hint = hint if isinstance(hint, dict) else {}
    cur_name = str(hint.get("name") or hint.get("product_name") or "").strip()
    cur_code = str(hint.get("code") or "").strip()
    mname = str(kid.get("name") or kid.get("product_name")
                or gid.get("product_name") or "").strip()
    return {
        "current": {"name": cur_name[:300], "code": cur_code[:300]},
        "manual": {"name": mname[:300], "code": str(kid.get("code") or "").strip()[:300],
                   "material": str(kid.get("material")
                                   or gid.get("material") or "").strip()[:600]},
        "effective": {"name": (mname or cur_name)[:300],
                      "code": (str(kid.get("code") or "").strip() or cur_code)[:300]},
    }


def collect_gaps(key: str, parts: Optional[List[Dict[str, Any]]],
                 hint: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """第一步快检：明确 / 不明分开说；只读本地 JSON + 已有记录。"""
    data = load()
    k = _key(key)
    by_key = data["by_key"].get(k) or {}
    ov, gp = by_key.get("parts") or {}, (data.get("global") or {}).get("parts") or {}
    ident = _identity_values(k, hint)
    rows, clear, unknown = [], [], []
    hint_given = isinstance(hint, dict)
    global_mat = str(ident["manual"].get("material") or "").strip()

    def add(dst, scope, field, label, value="", manual=False):
        item = {"scope": scope, "field": field, "label": label, "value": value}
        if manual:
            item["manual"] = True
        dst.append(item)

    v = str(ident["effective"].get("name") or "").strip()
    if v and not _is_unknown(v):
        add(clear, "图纸", "name", "产品/图纸名称", v[:80],
            bool(str(ident["manual"].get("name") or "").strip()))
    else:
        add(unknown, "图纸", "name", "产品/图纸名称")
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        rid = rid_of(p)
        manual = {**gp.get(rid, {}), **ov.get(rid, {})}
        fields, _field_names = [], _fields()
        for field in _field_names:
            if field == "thickness":
                continue
            cur = p.get(field)
            if field == "spec" and not (p.get("spec") or "").strip():
                sz = [x for x in (p.get("size") or []) if x not in (None, "", 0, "0")]
                if len(sz) >= 3:
                    cur = "×".join(str(x) for x in sz[:3])
            gap = _is_unknown(cur) or _has_gap_field(p, field)
            if field == "material" and not str(manual.get("material") or "").strip() \
                    and global_mat and gap:
                manual["material"], gap = global_mat, False
            has = bool(str(manual.get(field) or "").strip())
            tag = "%s %s" % (str(p.get("part_no") or p.get("name") or "部件")[:24],
                             _label(field))
            if has:
                add(clear, "部件", field, tag, str(manual[field])[:80], True)
            elif gap:
                add(unknown, "部件", field, tag)
            else:
                add(clear, "部件", field, tag, str(cur)[:80])
            if gap or has:
                fields.append({"field": field, "label": _label(field),
                               "current": str(cur or "").strip(), "gap": bool(gap),
                               "manual": str(manual.get(field) or "").strip(),
                               "confirmed": has})
        if fields:
            rows.append({"rid": rid, "part_no": str(p.get("part_no") or "").strip(),
                         "name": str(p.get("name") or "").strip(),
                         "spec": str(p.get("spec") or "").strip(),
                         "material": str(p.get("material") or "").strip(),
                         "qty": str(p.get("qty") or "").strip(),
                         "source": str(p.get("_source") or "").strip(), "fields": fields})
    if not unknown:
        summary = "快检通过：图纸身份与已读部件字段均明确；深度数据校验在③BOM 校验做。"
    elif not clear:
        summary = "快检发现 %d 处不明，需先人工确认；深度校验放到③BOM 校验。" % len(unknown)
    else:
        summary = ("快检：明确 %d 项，不明 %d 项（见下表）；深度数据校验留到③BOM 校验。"
                   % (len(clear), len(unknown)))
    iu = sum(1 for x in unknown if x.get("scope") == "图纸") if hint_given else 0
    ic = (sum(1 for x in clear if x.get("scope") == "图纸" and x.get("manual"))
          if hint_given else 0)
    return {
        "ok": True, "key": k, "rows": rows,
        "fields": [{"key": f, "label": _label(f)} for f in _fields()],
        "gap_count": (sum(1 for r in rows for f in r["fields"]
                          if f["gap"] and not f["confirmed"]) + iu),
        "confirmed_count": (sum(1 for r in rows for f in r["fields"] if f["confirmed"]) + ic),
        "quick": {"summary": summary, "clear_count": len(clear),
                  "unknown_count": len(unknown), "clear": clear[:20],
                  "unknown": unknown[:20],
                  "stage": "① 快检（只读本地 JSON + 已有记录；ERP / 单价 / 物料库在③BOM 校验）"},
        "global": (data.get("global") or {}).get("identity") or {},
        "identity": by_key.get("identity") or {},
        "current_identity": ident["current"],
        "note": "人工值按 part_no 绑定，跨解析复用；优先级高于 VLM / 规则推断 / ERP 回填。",
    }


def get_overrides(key: str) -> Dict[str, Any]:
    data = load()
    k = _key(key)
    by_key = data["by_key"].get(k) or {}
    return {"ok": True, "key": k,
            "global": (data.get("global") or {}).get("identity") or {},
            "identity": by_key.get("identity") or {},
            "parts": {**((data.get("global") or {}).get("parts") or {}),
                      **(by_key.get("parts") or {})}}


def _write_fields(dst: Dict[str, Any], vals: Any, fields, limit: int):
    if not isinstance(vals, dict):
        return
    for f in fields:
        v = str(vals.get(f) or "").strip()
        if v:
            dst[f] = v[:limit]
        elif f in dst:
            dst.pop(f, None)


def save_overrides(key: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """保存人工确认值；只接受白名单字段，只写非空值。"""
    k = _key(key)
    if not k:
        raise ValueError("缺少图纸 key")
    payload = payload if isinstance(payload, dict) else {}
    with _LOCK:
        data = load()
        slot = data["by_key"].setdefault(k, {})
        _write_fields(slot.setdefault("identity", {}), payload.get("identity"),
                      ("name", "code", "product_name", "material"), 300)
        _write_fields(data["global"].setdefault("identity", {}), payload.get("global"),
                      ("product_name", "material"), 300)
        if isinstance(payload.get("parts"), dict):
            dst = slot.setdefault("parts", {})
            for rid, vals in payload["parts"].items():
                rid = str(rid or "").strip()[:180]
                if not rid or not isinstance(vals, dict):
                    continue
                rec = dst.setdefault(rid, {})
                _write_fields(rec, vals, _fields(), 600)
                if not rec:
                    dst.pop(rid, None)
        ok = save(data)
    if not ok:
        raise RuntimeError("写入失败：data/manual_confirm.json 不可写")
    return get_overrides(k)


def _manual_for(part: Dict[str, Any], ov: Dict[str, Any], gp: Dict[str, Any]):
    rid = rid_of(part)
    manual = {**gp.get(rid, {}), **ov.get(rid, {})}
    if not manual:
        nrid = name_rid(part.get("name"))
        manual = {**gp.get(nrid, {}), **ov.get(nrid, {})} if nrid else {}
    return manual


def _drop_gaps(part: Dict[str, Any], fields):
    drop = {f for f in fields if str(f or "").strip()}
    part["gap_fields"] = [it for it in (part.get("gap_fields") or [])
                          if not (isinstance(it, dict) and str(it.get("field") or "") in drop)]


def apply_to_parts(key: str, parts: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """把人工确认值覆盖到 parts（最高优先级）；必须在 VLM/规则之后、落库之前。"""
    if not parts:
        return parts or []
    data = load()
    k = _key(key)
    ov = (data["by_key"].get(k) or {}).get("parts") or {}
    gp = (data.get("global") or {}).get("parts") or {}
    applied = 0
    fields = _fields()
    for p in parts:
        if not isinstance(p, dict):
            continue
        manual = _manual_for(p, ov, gp)
        hit = any(str(manual.get(f) or "").strip() and
                  str(p.get(f) or "").strip() != str(manual[f]).strip() for f in fields)
        if not hit:
            continue
        for f in fields:
            if str(manual.get(f) or "").strip():
                p[f] = str(manual[f]).strip()
        p["confirm_state"] = "manual"
        _drop_gaps(p, {f for f in fields if str(manual.get(f) or "").strip()})
        applied += 1
    if applied:
        logging.getLogger(__name__).info("人工确认覆盖 %d 行（key=%s）", applied, k)
    return parts


def apply_identity_to_parts(key: str, parts: Optional[List[Dict[str, Any]]],
                            product_name: str = "",
                            assemblies: Optional[List[Dict[str, Any]]] = None) -> str:
    """把本图纸身份人工值覆盖到解析结果，返回最终产品名。"""
    ident = _identity_values(key, None)["manual"]
    pname = str(ident.get("name") or "").strip()
    code = str(ident.get("code") or "").strip()
    mat = str(ident.get("material") or "").strip()
    rows = [x for x in list(parts if isinstance(parts, list) else [])
            + list(assemblies if isinstance(assemblies, list) else [])
            if isinstance(x, dict)]
    part_rows = [p for p in (parts if isinstance(parts, list) else [])
                 if isinstance(p, dict)]
    names = {str(p.get("product_name") or "").strip() for p in rows}
    names.discard("")
    if pname:
        old = str(product_name or "").strip()
        if pname and not old and len(names) == 1:
            old = next(iter(names))
        if not names or names <= {old}:
            for p in rows:
                if str(p.get("product_name") or "").strip() in ("", old):
                    p["product_name"] = pname
            product_name = pname
    if code and len(names) <= 1:
        for p in rows:
            cur = str(p.get("drawing_no") or "").strip()
            src = str(p.get("_drawing_no_src") or "").strip().lower()
            if not ((not cur) or src in ("missing", "generated", "source_file")
                    or (product_name and cur == str(product_name).strip())):
                continue
            p["drawing_no"] = code
            p["drawing_no_generated"] = False
            p["_drawing_no_src"] = "manual"
            p.pop("_drawing_no_pending", None)
            prov = p.get("provenance")
            if isinstance(prov, dict) and not str(prov.get("drawing_no") or "").strip():
                prov["drawing_no"] = code
    if mat:
        for p in part_rows:
            cur = str(p.get("material") or "").strip()
            if cur and not _is_unknown(cur):
                continue
            p["material"] = mat
            p["_material_src"] = "manual"
            p["confirm_state"] = "manual"
            _drop_gaps(p, {"material"})
    return product_name
