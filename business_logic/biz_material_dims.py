# -*- coding: utf-8 -*-
"""物料库长宽高回填 + BOM 材料行净尺寸重算（2026-11-23）。

用户口径
--------
「材料不取尺寸存档，只能取物料库的尺寸；物料库得把长宽高取过来。」
「ERP主档与净尺寸优先级 规则不存在；BOM解析出来也是错误的。」

职责边界
--------
1. **app_material（ERP 物料库 7.5 万行）**：从 `erp_goods_info.fnl/fnw/fnh`
   回填 `length_mm/width_mm/height_mm`。旧 `sync_materials` 本地已有数据就跳过
   拉取，导致 75236 行尺寸永远空；本模块在跳过分支也能补，不重新打 ERP。
2. **material_master（BOM 物料库 920 行）**：新增长/宽/高三列，按
   ERP编码/物料库编码/唯一名称从 ERP 主档回填；BOM 材料行只读这里。
3. **cad_parse_parts 材料行**：把已经错误继承宿主板件尺寸的 `net_l/net_w/net_h`
   重算为物料库尺寸；物料库没有就留 0（前端显示「—」），绝不回退 spec。
   只动材料行，自制件/图纸件原值不动。

查询/写库全部走 project 既有 engine/num_parse/net_dims，不另起连接或口径。
"""
import json
import threading
import time

from sqlalchemy import text

from common.db_common import engine
from common.net_dims import (
    erp_index,
    invalidate_material_lib_index,
    is_material_row,
    net_dims_with_source,
)

__all__ = [
    "backfill_app_material_dims",
    "backfill_material_master_dims",
    "clear_inherited_material_spec_notes",
    "recompute_bom_material_dims",
]

_BACKFILL_LOCK = threading.Lock()
# ★ 2026-11-23 性能：物料库 12.3 万行、app_material 12.7 万行，旧回填把全部
# UPDATE 塞进一个事务 → 行锁累积几分钟，BOM 树/订单 BOM 预览读物料库被卡住。
# 现按 500 行一批提交，锁只覆盖当前批。
_UPDATE_BATCH = 500
_REFRESH_TTL = 600.0
_REFRESH_CACHE = {"at": 0.0, "result": None}


def _run_updates(sql, updates, batch_size=_UPDATE_BATCH):
    """分批提交 UPDATE（executemany），避免单个长事务锁住整张物料表。"""
    for _start in range(0, len(updates), batch_size):
        with engine().begin() as c:
            c.execute(text(sql), updates[_start:_start + batch_size])


def _num(v):
    try:
        return float(v) if v is not None and str(v).strip() != "" else 0.0
    except (TypeError, ValueError):
        return 0.0


def _dims(v):
    """ERP/物料库三元组 → 至少一个 > 0 才返回，否则 None。"""
    if not v:
        return None
    out = tuple(_num(x) for x in v)
    return out if any(out) else None


def _name_key(v):
    return "".join(str(v or "").split()).upper()


def _match(idx, codes=(), names=()):
    for code in codes:
        c = str(code or "").strip()
        if c and c in idx["by_code"]:
            d = _dims(idx["by_code"][c])
            if d:
                return d
    for name in names:
        n = _name_key(name)
        if n and n in idx["by_name"]:
            d = _dims(idx["by_name"][n])
            if d:
                return d
    return None


# ---------------------------------------------------------------- app_material
def backfill_app_material_dims(dry_run=False, batch=None):
    """从 ERP 主档回填 app_material 的长宽高（只补三列全空的行）。"""
    from business_logic import biz_material as _bm
    _bm.ensure_table(allow_ddl=not dry_run)
    idx = batch if isinstance(batch, dict) and "by_code" in batch else erp_index(force=True)
    with engine().connect() as c:
        rows = c.execute(text(
            "SELECT goods_code, goods_name FROM app_material "
            "WHERE length_mm IS NULL AND width_mm IS NULL AND height_mm IS NULL"
        )).mappings().all()
    filled = 0
    updates = []
    for r in rows:
        d = _match(idx, codes=(r["goods_code"],), names=(r["goods_name"],))
        if not d:
            continue
        updates.append({"c": r["goods_code"], "l": d[0], "w": d[1], "h": d[2]})
        filled += 1
    if updates and not dry_run:
        _run_updates(
            "UPDATE app_material SET length_mm=:l, width_mm=:w, height_mm=:h "
            "WHERE goods_code=:c",
            updates)
    return {
        "ok": True, "table": "app_material", "candidates": len(rows),
        "filled": filled, "dry_run": bool(dry_run),
        "message": "预览：可回填 %d 条" % filled if dry_run
                   else "app_material 回填长宽高 %d 条（候选 %d 条）" % (filled, len(rows)),
    }


# ------------------------------------------------------------- material_master
def _ensure_material_master_columns():
    """确保 material_master 有 length/width/height 三列（幂等）。"""
    from common import master_data_crud as _crud
    try:
        _crud.ensure_columns()
    except Exception as e:                                          # noqa: BLE001
        print("[物料库] 补长宽高列失败：%s: %s" % (type(e).__name__, e))
        raise


def backfill_material_master_dims(dry_run=False, batch=None):
    """从 ERP 主档回填 material_master 的长宽高。

    查找顺序：ERP编码(erp_goods_code) / 物料库编码(material_code) / match_key(编码)
    → 名称 / match_key（ERP 同名唯一才认）。不解析 spec_note，不猜尺寸。
    """
    _ensure_material_master_columns()
    idx = batch if isinstance(batch, dict) and "by_code" in batch else erp_index(force=True)
    with engine().connect() as c:
        rows = c.execute(text(
            "SELECT match_key, material_code, erp_goods_code, name, "
            "length_mm, width_mm, height_mm FROM material_master "
            "WHERE length_mm IS NULL AND width_mm IS NULL AND height_mm IS NULL"
        )).mappings().all()
    candidates = 0
    updates = []
    for r in rows:
        if _dims((r["length_mm"], r["width_mm"], r["height_mm"])):
            continue
        candidates += 1
        d = _match(
            idx,
            codes=(r["erp_goods_code"], r["material_code"], r["match_key"]),
            names=(r["name"], r["match_key"]),
        )
        if not d:
            continue
        updates.append({"mk": r["match_key"], "l": d[0], "w": d[1], "h": d[2]})
    if updates and not dry_run:
        _run_updates(
            "UPDATE material_master SET length_mm=:l, width_mm=:w, height_mm=:h "
            "WHERE match_key=:mk",
            updates)
        invalidate_material_lib_index()
    return {
        "ok": True, "table": "material_master", "candidates": candidates,
        "filled": len(updates), "dry_run": bool(dry_run),
        "message": "预览：可回填 %d 条" % len(updates) if dry_run
                   else "material_master 回填长宽高 %d 条（候选 %d 条）"
                        % (len(updates), candidates),
    }


# --------------------------------------------------------- cad_parse_parts
def clear_inherited_material_spec_notes(dry_run=False):
    """清掉物料库里「从宿主自制板件复制过去」的 spec_note 尺寸存档。

    判定很窄、只看证据：material_master.spec_note 同时等于
      · 某条外购材料行的 spec，且该行 material = material_master.match_key；
      · 该材料行的宿主（parent 同名、make_type=自制）的 spec。
    三条同时成立 = 这段规格就是宿主板件尺寸，不是材料自身规格；清空，保留 NULL。
    材料自身规格（如 M6*15 / 22*0.5）没有宿主同名同规格证据，不动。
    """
    _ensure_material_master_columns()
    sql = """
        UPDATE m SET m.spec_note=NULL
        FROM material_master m
        JOIN (
            SELECT DISTINCT mat.material AS mk, mat.spec AS sp
            FROM cad_parse_parts mat
            JOIN cad_parse_parts host
              ON host.name=mat.parent AND host.make_type='自制'
             AND host.spec=mat.spec
            WHERE mat.make_type='外购' AND ISNULL(mat.spec,'')<>''
        ) x ON x.mk=m.match_key AND x.sp=m.spec_note
        WHERE m.spec_note IS NOT NULL AND m.spec_note<>''
    """
    with engine().connect() as c:
        n = int(c.execute(text(
            "SELECT COUNT(*) FROM material_master m JOIN ("
            "SELECT DISTINCT mat.material AS mk, mat.spec AS sp "
            "FROM cad_parse_parts mat JOIN cad_parse_parts host "
            "ON host.name=mat.parent AND host.make_type='自制' AND host.spec=mat.spec "
            "WHERE mat.make_type='外购' AND ISNULL(mat.spec,'')<>''"
            ") x ON x.mk=m.match_key AND x.sp=m.spec_note "
            "WHERE m.spec_note IS NOT NULL AND m.spec_note<>''"
        )).scalar() or 0)
    if n and not dry_run:
        with engine().begin() as c:
            c.execute(text(sql))
    return {"ok": True, "cleared": 0 if dry_run else n,
            "candidates": n, "dry_run": bool(dry_run),
            "message": ("预览：%d 条宿主尺寸存档可清" if dry_run
                        else "已清 %d 条从宿主板件复制的规格存档") % n}


def _material_flag(row):
    ex = row.get("_ex") or {}
    merged = dict(row)
    merged["category"] = ex.get("category") or merged.get("category")
    merged["_selfmat"] = ex.get("_selfmat")
    merged["tab"] = "material" if (ex.get("_selfmat") is True
                                   or str(ex.get("category") or "") == "材料") else merged.get("tab")
    return merged


def recompute_bom_material_dims(pdf_names=None, dry_run=False, batch=None):
    """重算 cad_parse_parts 材料行净尺寸：只取物料库（ERP 兜底），不取 spec。

    pdf_names：可选文件名列表；不传 = 全库重算（893 行量级，可随时跑）。
    """
    idx = batch if isinstance(batch, dict) and "by_code" in batch else erp_index(force=True)
    where, params = "", {}
    if pdf_names:
        names = [str(x).strip() for x in pdf_names if str(x or "").strip()]
        if not names:
            return {"ok": True, "scanned": 0, "updated": 0, "message": "没有文件名"}
        ph = ",".join(":p%d" % i for i in range(len(names)))
        params = {"p%d" % i: n for i, n in enumerate(names)}
        where = "WHERE pdf_name IN (%s)" % ph
    with engine().connect() as c:
        rows = c.execute(text(
            "SELECT pdf_name, seq, name, material, spec, make_type, extra_json, "
            "erp_material_code, net_l, net_w, net_h, net_src "
            "FROM cad_parse_parts %s ORDER BY pdf_name, seq" % where
        ), params).mappings().all()

    updates = []
    scanned = 0
    for r in rows:
        try:
            ex = json.loads(r["extra_json"] or "{}") or {}
        except Exception:                                            # noqa: BLE001
            ex = {}
        row = {
            "pdf_name": r["pdf_name"], "seq": r["seq"],
            "name": r["name"], "material": r["material"], "spec": r["spec"],
            "make_type": r["make_type"], "extra_json": r["extra_json"],
            "erp_material_code": r["erp_material_code"],
            # 故意把旧的 net_* 丢掉：材料行不允许再使用存档/宿主尺寸
            "_ex": ex,
        }
        if not is_material_row(_material_flag(row)):
            continue
        scanned += 1
        d, src = net_dims_with_source(row, batch=idx)
        old = (r["net_l"], r["net_w"], r["net_h"])
        if tuple(_num(x) for x in old) == tuple(d) and str(r["net_src"] or "") == src:
            continue
        updates.append({
            "pdf": r["pdf_name"], "seq": r["seq"],
            "l": d[0], "w": d[1], "h": d[2], "src": src,
        })
    if updates and not dry_run:
        _run_updates(
            "UPDATE cad_parse_parts SET net_l=:l, net_w=:w, net_h=:h, "
            "net_src=:src, updated_at=GETDATE() "
            "WHERE pdf_name=:pdf AND seq=:seq",
            updates)
    by_src = {}
    for u in updates:
        by_src[u["src"]] = by_src.get(u["src"], 0) + 1
    return {
        "ok": True, "scanned": scanned, "updated": len(updates),
        "by_src": by_src, "dry_run": bool(dry_run),
        "message": ("预览：材料行 %d 条，将更新 %d 条" if dry_run
                    else "材料行 %d 条，已更新 %d 条") % (scanned, len(updates)),
    }


def refresh_all(dry_run=False, force=False):
    """一键：app_material → material_master → 清宿主尺寸存档 → BOM 材料行。

    ★ 2026-11-23：后台自动拉取每 5 分钟跑一次，这里再每次全量回填 12 万行
    等于自己锁自己。默认结果缓存 10 分钟；只有显式强制同步（force=True）
    或预览（dry_run）才重新跑。
    """
    if not force and not dry_run and _REFRESH_CACHE["result"] is not None:
        if (time.monotonic() - _REFRESH_CACHE["at"]) < _REFRESH_TTL:
            return _REFRESH_CACHE["result"]
    with _BACKFILL_LOCK:
        # 再查一次：等锁期间别的请求可能已经跑完，直接复用，避免排队重跑
        if not force and not dry_run and _REFRESH_CACHE["result"] is not None:
            if (time.monotonic() - _REFRESH_CACHE["at"]) < _REFRESH_TTL:
                return _REFRESH_CACHE["result"]
        # 14.7 万行 ERP 主档只建一次索引，三段回填共用，避免同一轮读三遍。
        idx = erp_index(force=True)
        a = backfill_app_material_dims(dry_run=dry_run, batch=idx)
        m = backfill_material_master_dims(dry_run=dry_run, batch=idx)
        s = clear_inherited_material_spec_notes(dry_run=dry_run)
        b = recompute_bom_material_dims(dry_run=dry_run, batch=idx)
        result = {"ok": True, "app_material": a, "material_master": m,
                  "spec_notes": s, "bom": b}
        if not dry_run:
            _REFRESH_CACHE["at"] = time.monotonic()
            _REFRESH_CACHE["result"] = result
        return result
