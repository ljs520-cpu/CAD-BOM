# -*- coding: utf-8 -*-
"""BOM 版本快照与差异（解析 / 人工保存共用，2026-11-24）。

用户口径：
  · 解析出来的 BOM 必须有版本管理；
  · 同一个文件（pdf_name）的不同版本可以对比差异。

设计边界：
  · **以 cad_parse_parts 为版本事实来源**：它是 BOM 页直查表，也是人工保存的对象；
    cad_parse_result.parts_json 只是解析快照，人工改完不会同步，拿它做版本会读旧数据。
  · 每次保存后按当前库内 BOM 行生成一份「规范化快照」：只保留与 BOM 有关的字段，
    不存金额、展示态、临时内部键；同一份内容（hash 相同）不重复建版本。
  · 版本号按 pdf_name 独立递增；首次启用时先把库内现状记成 V1 基线，便于后续对比。
  · 差异计算放在后端（前端只渲染），按 node_key 匹配行，逐字段输出旧值/新值。

不负责：回滚（版本只读）；如需回滚另做显式接口，避免误点覆盖。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import sys
import threading
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_TABLE = "cad_bom_version"
_TABLE_READY: set = set()
_TABLE_LOCK = threading.Lock()

# 参与版本快照的字段：顺序稳定，便于 hash / 前端展示
_ROW_FIELDS = (
    "name", "part_no", "node_key", "kind", "spec", "material", "part_type",
    "qty", "usage", "usage_unit", "purchase_unit", "make_type", "parent",
    "level", "product_prefix", "sort_code", "drawing_no", "note",
    "net_l", "net_w", "net_h", "net_src", "erp_material_code", "processes",
)

# 差异展示字段（只展示用户能看懂、且确实属于 BOM 语义的字段）
_DIFF_FIELDS = (
    ("name", "名称"), ("part_no", "图号"), ("spec", "规格"),
    ("material", "材质"), ("part_type", "类型/构件"), ("qty", "数量"),
    ("usage", "用量"), ("usage_unit", "用量单位"), ("purchase_unit", "采购单位"),
    ("make_type", "自制/外购"), ("parent", "所属部件"), ("level", "层级"),
    ("product_prefix", "产品段"), ("sort_code", "分类编号"),
    ("drawing_no", "来源图号"), ("note", "备注"),
    ("net_l", "净长"), ("net_w", "净宽"), ("net_h", "净高"),
    ("erp_material_code", "ERP 编码"), ("processes", "工序"),
)

_SOURCE_LABELS = {
    "baseline": "基线",
    "cad": "CAD 解析",
    "vlm": "模型解析",
    "img": "图片解析",
    "genbom": "生成 BOM",
    "manual": "人工修订",
}


def _engine(eng=None):
    if eng is not None:
        return eng
    from common import db_common as _dbc
    return _dbc.engine()


def _now():
    return _dt.datetime.now()


def _text(v) -> str:
    return "" if v is None else str(v).strip()


def _num_text(v, digits: int = 4) -> str:
    """数值统一成可比较的字符串：2 / 2.0 / "2.0000" 视为同一个值。"""
    if v is None or (isinstance(v, str) and not v.strip()):
        return ""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return _text(v)
    if f != f or f in (float("inf"), float("-inf")):
        return ""
    s = format(f, ".%df" % digits).rstrip("0").rstrip(".")
    return s or "0"


def _int_text(v) -> str:
    if v is None or (isinstance(v, str) and not v.strip()):
        return ""
    try:
        return str(int(float(v)))
    except (TypeError, ValueError):
        return _text(v)


def _json_obj(v) -> dict:
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v.strip():
        try:
            obj = json.loads(v)
            return obj if isinstance(obj, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _json_list(v) -> list:
    if isinstance(v, list):
        return v
    if isinstance(v, str) and v.strip():
        try:
            obj = json.loads(v)
            return obj if isinstance(obj, list) else []
        except (TypeError, ValueError):
            return []
    return []


def _processes(v) -> List[Dict[str, str]]:
    """工序归一：读 processes / processes_json，按名称+次数排序，避免顺序变化被误判为差异。"""
    raw = _json_list(v)
    out = []
    for p in raw:
        if isinstance(p, dict):
            nm = _text(p.get("name") or p.get("proc_name") or p.get("工序") or p.get("code"))
            times = _num_text(p.get("times") or p.get("qty") or p.get("count") or 1)
            if nm:
                out.append({"name": nm, "times": times})
        elif isinstance(p, str) and p.strip():
            out.append({"name": p.strip(), "times": "1"})
    out.sort(key=lambda x: (x["name"], x["times"]))
    return out


def _process_text(v) -> str:
    rows = _processes(v) if not isinstance(v, list) else v
    if not rows:
        return ""
    return "；".join("%s×%s" % (p.get("name", ""), p.get("times", "")) for p in rows)


def _row_view(row: dict, product_name: str = "") -> dict:
    """把 cad_parse_parts 行 / parts_json 行转成稳定的版本快照行。"""
    row = row or {}
    ex = _json_obj(row.get("extra_json"))
    node_key = _text(row.get("node_key") or ex.get("node_key"))
    cat = _text(ex.get("category") or row.get("category"))
    selfmat = ex.get("_selfmat") is True or cat == "材料"
    node_type = _text(row.get("node_type")).upper()
    bom_level = _text(ex.get("bom_level") or row.get("bom_level")).lower()
    if selfmat:
        kind = "material"
    elif bom_level == "product" or _text(row.get("kind")).lower() == "product":
        kind = "product"
    elif (node_type == "A" or _text(row.get("kind")).lower() in ("asm", "assembly")
          or bom_level == "assembly"):
        kind = "assembly"
    elif (not _text(row.get("parent")) and _int_text(row.get("level")) == "1"
          and product_name and _text(row.get("name")) == product_name):
        kind = "product"
    else:
        kind = "part"

    proc = row.get("processes")
    if proc is None:
        proc = row.get("processes_json")

    view = {
        "name": _text(row.get("name")),
        "part_no": _text(row.get("part_no")),
        "node_key": node_key,
        "kind": kind,
        "spec": _text(row.get("spec")),
        "material": _text(row.get("material")),
        "part_type": _text(row.get("part_type")),
        "qty": _num_text(row.get("qty")),
        "usage": _num_text(row.get("usage")),
        "usage_unit": _text(row.get("usage_unit")),
        "purchase_unit": _text(row.get("purchase_unit")),
        "make_type": _text(row.get("make_type")),
        "parent": _text(row.get("parent")),
        "level": _int_text(row.get("level")),
        "product_prefix": _text(row.get("product_prefix")),
        "sort_code": _text(row.get("sort_code")),
        "drawing_no": _text(row.get("drawing_no")),
        "note": _text(row.get("note")),
        "net_l": _num_text(row.get("net_l")),
        "net_w": _num_text(row.get("net_w")),
        "net_h": _num_text(row.get("net_h")),
        "net_src": _text(row.get("net_src")),
        "erp_material_code": _text(row.get("erp_material_code")),
        "processes": _processes(proc),
    }
    return view


def _identity(row: dict) -> str:
    nk = _text(row.get("node_key"))
    if nk:
        return nk
    no = _text(row.get("part_no"))
    if no:
        return no
    return "%s|%s|%s|%s" % (
        _text(row.get("name")), _text(row.get("parent")),
        _text(row.get("spec")), _text(row.get("drawing_no")))


def _make_snapshot(rows: List[dict], product_name: str = "") -> dict:
    """生成规范化快照：key 去重、按 key 排序、hash 覆盖全部 BOM 字段。"""
    views = [_row_view(r, product_name=product_name) for r in (rows or [])
             if isinstance(r, dict)]
    # 同一 node_key 理论上唯一；老数据缺少时用图号/名称兜底，重复追加 #2/#3
    seen = {}
    for v in views:
        base = _identity(v)
        key = base
        n = 2
        while key in seen:
            key = "%s#%d" % (base, n)
            n += 1
        v["key"] = key
        seen[key] = True
    views.sort(key=lambda x: (x.get("key") or "", x.get("name") or ""))

    mats = sum(1 for v in views if v.get("kind") == "material")
    asms = sum(1 for v in views if v.get("kind") == "assembly")
    prods = sum(1 for v in views if v.get("kind") == "product")
    summary = {"total": len(views), "parts": len(views) - mats,
               "materials": mats, "assemblies": asms, "products": prods}
    payload = json.dumps({"product_name": product_name, "rows": views},
                         ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {
        "rows": views,
        "summary": summary,
        "hash": hashlib.sha1(payload.encode("utf-8")).hexdigest(),
        "product_name": product_name,
    }


def _read_current_rows(pdf_name: str, eng) -> Tuple[List[dict], str]:
    """读当前库内 BOM 行：cad_parse_parts 优先；空表时回退 parts_json（老数据）。"""
    rows = []
    product_name = ""
    try:
        from sqlalchemy import text
        with eng.connect() as c:
            rows = [dict(r) for r in c.execute(text(
                "SELECT * FROM cad_parse_parts WHERE pdf_name=:k ORDER BY seq"),
                {"k": pdf_name}).mappings().all()]
            rec = c.execute(text(
                "SELECT product_name, parts_json FROM cad_parse_result WHERE pdf_name=:k"),
                {"k": pdf_name}).mappings().first()
            if rec:
                product_name = _text(rec.get("product_name"))
                if not rows:
                    rows = [r for r in _json_list(rec.get("parts_json"))
                            if isinstance(r, dict)]
    except Exception:
        # 表不存在 / 无权限 → 上层转成空版本或 0，不拖垮保存主流程
        rows = []
    return rows, product_name or pdf_name


def _ensure_table(eng) -> bool:
    """幂等建 cad_bom_version 表；失败返回 False（调用方只跳过版本，不影响 BOM 保存）。"""
    cache_key = getattr(eng, "url", None)
    cache_key = str(cache_key) if cache_key is not None else id(eng)
    with _TABLE_LOCK:
        if cache_key in _TABLE_READY:
            return True
        try:
            from sqlalchemy import inspect, text
            if inspect(eng).has_table(_TABLE):
                _TABLE_READY.add(cache_key)
                return True
            dialect = str(getattr(eng.dialect, "name", "") or "").lower()
            if dialect == "mssql":
                jtype = "NVARCHAR(MAX)"
                vc = "NVARCHAR"
            else:
                jtype = "JSON"
                vc = "VARCHAR"
            ddl = f"""
CREATE TABLE {_TABLE} (
    pdf_name        {vc}(128)      NOT NULL,
    version_no      INT            NOT NULL,
    content_hash    {vc}(40)       NOT NULL,
    product_name    {vc}(128)          NULL,
    source          {vc}(32)           NULL,
    note            {vc}(500)          NULL,
    row_count       INT                NULL,
    summary_json    {jtype}            NULL,
    parts_json      {jtype}        NOT NULL,
    created_at      DATETIME           NULL,
    created_by_code {vc}(64)           NULL,
    created_by_name {vc}(128)          NULL,
    PRIMARY KEY (pdf_name, version_no)
)"""
            with eng.begin() as c:
                c.execute(text(ddl))
            _TABLE_READY.add(cache_key)
            return True
        except Exception as e:                                   # noqa: BLE001
            print("[BOM版本] 建表跳过：%s: %s" % (type(e).__name__, e))
            return False


def _current_user() -> Tuple[str, str]:
    try:
        from common import user_ctx as _U
        code, name = _U.current_user()
        return _text(code)[:64], _text(name)[:128]
    except Exception:                                        # noqa: BLE001
        return "", ""


def _latest_version(eng, pdf_name: str):
    from sqlalchemy import text
    if _is_topsql(eng):
        sql = ("SELECT TOP 1 version_no, content_hash FROM %s "
               "WHERE pdf_name=:k ORDER BY version_no DESC" % _TABLE)
    else:
        sql = ("SELECT version_no, content_hash FROM %s "
               "WHERE pdf_name=:k ORDER BY version_no DESC LIMIT 1" % _TABLE)
    with eng.connect() as c:
        row = c.execute(text(sql), {"k": pdf_name}).mappings().first()
    if not row:
        return None
    return int(row["version_no"]), str(row["content_hash"] or "")


def _is_topsql(eng) -> bool:
    return str(getattr(eng.dialect, "name", "") or "").lower() == "mssql"


def _insert_snapshot(eng, pdf_name: str, snap: dict, source: str, note: str) -> dict:
    """把快照写成新版本；最新 hash 相同则去重。返回 {created, version_no, ...}。"""
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError
    source = _text(source)[:32] or "manual"
    note = _text(note)[:500]
    code, name = _current_user()

    for _try in range(2):
        latest = _latest_version(eng, pdf_name)
        if latest and str(latest[1] or "") == snap["hash"]:
            return {"created": False, "version_no": int(latest[0]),
                    "content_hash": snap["hash"], "msg": "内容与最新版本一致，不新增版本"}
        next_no = (int(latest[0]) + 1) if latest else 1
        payload = {
            "pdf_name": pdf_name,
            "version_no": next_no,
            "content_hash": snap["hash"],
            "product_name": _text(snap.get("product_name"))[:128],
            "source": source,
            "note": note,
            "row_count": int(snap["summary"].get("total") or 0),
            "summary_json": json.dumps(snap["summary"], ensure_ascii=False),
            "parts_json": json.dumps(snap["rows"], ensure_ascii=False),
            "created_at": _now(),
            "created_by_code": code,
            "created_by_name": name,
        }
        try:
            with eng.begin() as c:
                c.execute(text(
                    "INSERT INTO %s (pdf_name, version_no, content_hash, product_name, "
                    "source, note, row_count, summary_json, parts_json, created_at, "
                    "created_by_code, created_by_name) VALUES "
                    "(:pdf_name, :version_no, :content_hash, :product_name, :source, "
                    ":note, :row_count, :summary_json, :parts_json, :created_at, "
                    ":created_by_code, :created_by_name)" % _TABLE), payload)
            return {"created": True, "version_no": next_no,
                    "content_hash": snap["hash"], "msg": "已新增版本 V%d" % next_no}
        except IntegrityError:
            # 并发保存抢到同一个 version_no：重新取最新号再试一次
            continue
    return {"created": False, "version_no": 0, "content_hash": snap["hash"],
            "msg": "版本号写入冲突，未能新增版本"}


def ensure_baseline_version(pdf_name: str, eng=None) -> dict:
    """版本功能首次启用时，把库内现状记成 V1 基线（只建一次）。"""
    if not pdf_name:
        return {"created": False, "msg": "缺少 pdf_name"}
    eng = _engine(eng)
    try:
        if not _ensure_table(eng):
            return {"created": False, "msg": "版本表不可用"}
        latest = _latest_version(eng, pdf_name)
        if latest:
            return {"created": False, "version_no": int(latest[0]), "msg": "已有版本"}
        rows, prod = _read_current_rows(pdf_name, eng)
        if not rows:
            return {"created": False, "msg": "当前没有 BOM 行，未建基线"}
        snap = _make_snapshot(rows, product_name=prod)
        res = _insert_snapshot(eng, pdf_name, snap, "baseline",
                               "基线快照（版本管理启用时库内状态）")
        return res
    except Exception as e:                                   # noqa: BLE001
        print("[BOM版本] 基线创建跳过：%s: %s" % (type(e).__name__, e))
        return {"created": False, "msg": "基线创建失败：%s" % e}


def record_bom_version(pdf_name: str, source: str = "manual",
                       note: str = "", eng=None) -> dict:
    """保存后按当前 cad_parse_parts 记录一版；内容没变则去重。"""
    if not pdf_name:
        return {"created": False, "msg": "缺少 pdf_name"}
    eng = _engine(eng)
    try:
        if not _ensure_table(eng):
            return {"created": False, "msg": "版本表不可用"}
        rows, prod = _read_current_rows(pdf_name, eng)
        snap = _make_snapshot(rows, product_name=prod)
        return _insert_snapshot(eng, pdf_name, snap, source, note)
    except Exception as e:                                   # noqa: BLE001
        print("[BOM版本] 记录跳过：%s: %s" % (type(e).__name__, e))
        return {"created": False, "msg": "记录失败：%s" % e}


def list_versions(pdf_name: str, ensure_baseline: bool = True, eng=None) -> dict:
    """版本列表（含当前库内状态是否已入版本）。"""
    if not pdf_name:
        return {"ok": False, "msg": "缺少 pdf_name", "versions": []}
    eng = _engine(eng)
    try:
        if not _ensure_table(eng):
            return {"ok": False, "msg": "版本表不可用", "versions": []}
        if ensure_baseline:
            ensure_baseline_version(pdf_name, eng=eng)
        from sqlalchemy import text
        with eng.connect() as c:
            rows = [dict(r) for r in c.execute(text(
                "SELECT version_no, content_hash, product_name, source, note, row_count, "
                "summary_json, created_at, created_by_name FROM %s "
                "WHERE pdf_name=:k ORDER BY version_no DESC" % _TABLE),
                {"k": pdf_name}).mappings().all()]
        current_rows, _prod = _read_current_rows(pdf_name, eng)
        current_hash = _make_snapshot(current_rows, product_name=_prod)["hash"]
        vs = []
        current_no = 0
        for r in rows:
            h = _text(r.get("content_hash"))
            if h == current_hash:
                current_no = int(r.get("version_no"))
            vs.append({
                "version_no": int(r.get("version_no") or 0),
                "content_hash": h,
                "product_name": _text(r.get("product_name")),
                "source": _text(r.get("source")),
                "source_label": _SOURCE_LABELS.get(_text(r.get("source")), _text(r.get("source"))),
                "note": _text(r.get("note")),
                "row_count": int(r.get("row_count") or 0),
                "summary": _json_obj(r.get("summary_json")),
                "created_at": str(r.get("created_at") or ""),
                "created_by_name": _text(r.get("created_by_name")),
                "is_current": h == current_hash,
            })
        return {"ok": True, "pdf_name": pdf_name, "versions": vs,
                "version_count": len(vs), "current_version_no": current_no,
                "current_hash": current_hash,
                "msg": ("当前库内 BOM 已记录为版本" if current_no
                        else "当前库内 BOM 与已有版本不一致（可能被外部直接改库）")}
    except Exception as e:                                   # noqa: BLE001
        print("[BOM版本] 列表失败：%s: %s" % (type(e).__name__, e))
        return {"ok": False, "msg": "版本列表读取失败：%s" % e, "versions": []}


def _load_version(eng, pdf_name: str, version_no: int) -> Optional[dict]:
    from sqlalchemy import text
    with eng.connect() as c:
        r = c.execute(text(
            "SELECT version_no, content_hash, product_name, source, note, row_count, "
            "parts_json, created_at, created_by_name FROM %s "
            "WHERE pdf_name=:k AND version_no=:v" % _TABLE),
            {"k": pdf_name, "v": int(version_no)}).mappings().first()
    if not r:
        return None
    d = dict(r)
    d["rows"] = _json_list(d.pop("parts_json", "[]"))
    d["created_at"] = str(d.get("created_at") or "")
    d["source_label"] = _SOURCE_LABELS.get(_text(d.get("source")), _text(d.get("source")))
    return d


def _field_text(v, field: str = "") -> str:
    if field == "processes":
        return _process_text(v)
    if isinstance(v, list):
        return "；".join(_text(x.get("name") if isinstance(x, dict) else x) for x in v)
    return _text(v)


def _brief(row: dict) -> dict:
    return {k: row.get(k) for k in
            ("key", "name", "part_no", "parent", "qty", "spec", "material",
             "kind", "level", "usage", "usage_unit", "erp_material_code")}


def diff_snapshots(a_snap: dict, b_snap: dict) -> dict:
    """纯函数：比较两份版本快照，返回新增/删除/修改/未变。"""
    a_rows = list((a_snap or {}).get("rows") or [])
    b_rows = list((b_snap or {}).get("rows") or [])
    a_by = {str(r.get("key") or ""): r for r in a_rows if r.get("key")}
    b_by = {str(r.get("key") or ""): r for r in b_rows if r.get("key")}
    added, removed, changed = [], [], []
    unchanged = 0
    for key in sorted(set(b_by) - set(a_by)):
        added.append(_brief(b_by[key]))
    for key in sorted(set(a_by) - set(b_by)):
        removed.append(_brief(a_by[key]))
    for key in sorted(set(a_by) & set(b_by)):
        ar, br = a_by[key], b_by[key]
        fields = []
        for f, label in _DIFF_FIELDS:
            av = _field_text(ar.get(f), f)
            bv = _field_text(br.get(f), f)
            if av != bv:
                fields.append({"field": f, "label": label, "old": av, "new": bv})
        if fields:
            item = _brief(br)
            item["fields"] = fields
            changed.append(item)
        else:
            unchanged += 1
    return {
        "added": added, "removed": removed, "changed": changed,
        "summary": {"added": len(added), "removed": len(removed),
                    "changed": len(changed), "unchanged": unchanged,
                    "field_changes": sum(len(x.get("fields") or []) for x in changed),
                    "total_a": len(a_rows), "total_b": len(b_rows)},
    }


def diff_versions(pdf_name: str, a: int, b: int, eng=None) -> dict:
    """比较同一文件的 V{a} → V{b}。"""
    if not pdf_name:
        return {"ok": False, "msg": "缺少 pdf_name"}
    eng = _engine(eng)
    try:
        if not _ensure_table(eng):
            return {"ok": False, "msg": "版本表不可用"}
        va = _load_version(eng, pdf_name, int(a))
        vb = _load_version(eng, pdf_name, int(b))
        if not va:
            return {"ok": False, "msg": "版本 V%s 不存在" % a}
        if not vb:
            return {"ok": False, "msg": "版本 V%s 不存在" % b}
        diff = diff_snapshots(va, vb)
        meta_keys = ("version_no", "content_hash", "product_name", "source",
                     "source_label", "note", "row_count", "created_at",
                     "created_by_name")
        diff.update({
            "ok": True, "pdf_name": pdf_name,
            "a": {k: va.get(k) for k in meta_keys},
            "b": {k: vb.get(k) for k in meta_keys},
        })
        return diff
    except Exception as e:                                   # noqa: BLE001
        print("[BOM版本] 差异计算失败：%s: %s" % (type(e).__name__, e))
        return {"ok": False, "msg": "差异计算失败：%s" % e}
