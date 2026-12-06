# -*- coding: utf-8 -*-
"""饰面清单取数（finish_takeoff）——把立面/大样图上的饰面表读成可复核的行。

背景（2026-12-01，OpenTakeoff 借鉴）：
  `cad_drawing_family` 早已把 architecture_elevation / architecture_multiview
  的 `bom_policy` 声明成 `finish_takeoff`，但代码里没有提取器 —— 路线只是配置。
  这里补上纯确定性实现：先找「编号/饰面/位置/规格/数量/单位」表头，再按列读行；
  读不到数量就显式 withhold，不按面积/1 件静默兜底。

输出行与 BOM 行同构（code/name/spec/qty/unit/material/category/_src/...），
并带 `decision` / `field_decisions` / `withheld` / `field_evidence`，
可直接进 `biz_cad_bom_quality.parts_from_records` 的溯源链。
"""
from __future__ import annotations

import re

_KIND_CN = "饰面清单"

_FINISH_ROLE_WORDS = {
    "code": ("编号", "編號", "代码", "代碼", "代号", "代號", "code", "no", "序号", "序號"),
    "name": ("饰面", "飾面", "饰面名称", "材料", "材质", "材質", "finish", "material"),
    "location": ("位置", "部位", "空间", "空間", "房间", "房間", "区域", "區域", "location", "room"),
    "spec": ("规格", "規格", "做法", "说明", "說明", "备注", "備註", "spec", "description"),
    "qty": ("数量", "數量", "面积", "面積", "qty", "quantity", "area"),
    "unit": ("单位", "單位", "unit", "uom"),
}
_T2S = {"號": "号", "稱": "称", "質": "质", "數": "数", "備": "备", "規": "规",
        "圖": "图", "項": "项", "單": "单", "編": "编", "碼": "码", "顏": "颜",
        "標": "标", "準": "准", "類": "类", "總": "总", "裝": "装", "戶": "户",
        "購": "购", "價": "价", "產": "产", "開": "开", "關": "关", "鐵": "铁",
        "鋼": "钢", "銅": "铜", "鋁": "铝", "註": "注", "紙": "纸", "線": "线",
        "點": "点", "圓": "圆", "徑": "径", "說": "说", "聯": "联", "貨": "货"}
_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{1,24}$")


def _norm(s):
    t = re.sub(r"[\s\r\n\t]+", "", str(s or ""))
    t = "".join(_T2S.get(ch, ch) for ch in t)
    return t.replace("：", "").replace(":", "").lower()


def _role(text):
    s = _norm(text)
    if not s:
        return None
    for role, words in _FINISH_ROLE_WORDS.items():
        for w in words:
            if s == _norm(w) or (len(_norm(w)) >= 2 and _norm(w) in s):
                return role
    return None


def _xy(t):
    pos = t.get("pos") or []
    if len(pos) != 2 or pos[0] is None or pos[1] is None:
        return None
    return float(pos[0]), float(pos[1])


def _txt(t):
    return str(t.get("text") or "").strip()


def _header_rows(texts, y_tol=30.0):
    """找饰面表表头行 → [{y, x0, x1, roles:[(x, role)], texts:[]}]。"""
    items = []
    for t in texts or []:
        p = _xy(t)
        s = _txt(t)
        if p is None or not s:
            continue
        r = _role(s)
        if r:
            items.append((p[0], p[1], s, r))
    if not items:
        return []
    items.sort(key=lambda v: -v[1])
    groups = []
    for x, y, s, r in items:
        if groups and abs(groups[-1]["y"] - y) <= y_tol:
            groups[-1]["items"].append((x, y, s, r))
            groups[-1]["y"] = sum(v[1] for v in groups[-1]["items"]) / len(groups[-1]["items"])
        else:
            groups.append({"y": y, "items": [(x, y, s, r)]})
    out = []
    for g in groups:
        roles = sorted([(x, r) for x, _y, _s, r in g["items"]], key=lambda v: v[0])
        # 同一角色相邻列去重；表头至少要同时有「饰面/材料」+ 位置/编号/数量之一。
        uniq = []
        for x, r in roles:
            if uniq and uniq[-1][1] == r and abs(x - uniq[-1][0]) <= 80:
                continue
            uniq.append((x, r))
        if not uniq:
            continue
        rs = {r for _x, r in uniq}
        if "name" not in rs:
            continue
        if len(uniq) < 3 or not (rs & {"code", "location", "qty", "spec"}):
            continue
        out.append({"y": g["y"], "roles": uniq,
                    "texts": [s for _x, _y, s, _r in g["items"]],
                    "x0": min(x for x, _r in uniq),
                    "x1": max(x for x, _r in uniq)})
    return out


def _table_for_header(texts, hdr):
    """以表头为锚取表区文字并还原 TableIR；读不出返回 None。"""
    try:
        from backend.cad_table_ir import build_table_ir
    except Exception:                                  # noqa: BLE001
        return None
    band = []
    for t in texts:
        p = _xy(t)
        if p is None:
            continue
        x, y = p
        if not (hdr["x0"] - 600 <= x <= hdr["x1"] + 2600):
            continue
        # 表头在数据上方（CAD y 向下为负），向下留 2200；表头在下方时向上留 300。
        if not (hdr["y"] - 2200 <= y <= hdr["y"] + 300):
            continue
        band.append(t)
    if len(band) < 4:
        return None
    ir = build_table_ir(band, row_tol=28.0, col_tol=70.0)
    if not ir:
        return None
    return ir


def _cell(row, col_x, x, tol=70.0):
    """按列 x 取最近的单元格。"""
    best = None
    for ci, c in enumerate(row or []):
        if c is None or not str(c.text).strip():
            continue
        cx = col_x[ci] if ci < len(col_x) else c.x
        if abs(cx - x) > tol:
            continue
        d = abs(cx - x)
        if best is None or d < best[0]:
            best = (d, c)
    return best[1] if best else None


def extract_finish_takeoff(prepared, log=None):
    """返回 (rows, meta)。rows 为饰面清单行；无表头返回 ([], meta)。"""
    log = log if log is not None else []
    texts = (prepared or {}).get("texts") or []
    headers = _header_rows(texts)
    meta = {"headers": len(headers), "rows": 0, "kind": _KIND_CN,
            "finish_tables": len(headers), "notes": []}
    if not headers:
        meta["notes"].append("未找到「饰面/材料 + 位置/编号/数量」表头")
        return [], meta

    rows = []
    for hi, hdr in enumerate(headers[:12]):
        ir = _table_for_header(texts, hdr)
        if ir is None:
            continue
        # 找 TableIR 里与表头 y 最近的行
        hdr_r = None
        for r, row in enumerate(ir.rows):
            if not row:
                continue
            ys = [c.y for c in row if c is not None]
            if not ys:
                continue
            if min(abs(y - hdr["y"]) for y in ys) <= 35:
                hdr_r = r
                break
        if hdr_r is None:
            continue
        header_cells = []
        for ci, c in enumerate(ir.rows[hdr_r] or []):
            if c is None or not str(c.text).strip():
                continue
            role = _role(c.text)
            if role:
                header_cells.append((role, ir.col_x[ci] if ci < len(ir.col_x) else c.x, c))
        roles = {r for r, _x, _c in header_cells}
        if "name" not in roles:
            continue
        # 每张表区域只读一次；读到空行（跨表标题/图框文字）即停，避免把下一张表吞进来。
        for r in range(hdr_r + 1, len(ir.rows)):
            row = ir.rows[r]
            cells = [c for c in (row or []) if c is not None and str(c.text).strip()]
            if not cells:
                continue
            got = {}
            for role, cx, _hc in header_cells:
                c = _cell(row, ir.col_x, cx)
                if c is not None:
                    got[role] = c
            name_cell = got.get("name")
            if name_cell is None:
                continue
            name = str(name_cell.text).strip()
            if not name or len(name) > 80:
                continue
            # 表头复读/下一张表头：名称与表头词相同 → 停
            if _role(name) == "name" and _norm(name) in {_norm(x) for x in hdr["texts"]}:
                break
            code = str((got.get("code").text if got.get("code") else "") or "").strip()
            loc = str((got.get("location").text if got.get("location") else "") or "").strip()
            spec = str((got.get("spec").text if got.get("spec") else "") or "").strip()
            qty = str((got.get("qty").text if got.get("qty") else "") or "").strip()
            unit = str((got.get("unit").text if got.get("unit") else "") or "").strip()
            if not code and not name:
                continue
            row = {
                "code": code, "name": name, "spec": spec, "material": name,
                "location": loc, "qty": qty, "unit": unit,
                "category": "饰面", "part_type": "饰面材料", "make_type": "外购",
                "_src": "finish_takeoff", "_table_kind": "finish_schedule",
                "_table_kind_cn": _KIND_CN,
                "_table": "finish-%d-%d" % (hi, r),
                "_table_title": " / ".join(hdr["texts"][:2]),
            }
            boxes = []
            for role, c in got.items():
                if c.bbox:
                    boxes.append({"field": role, "bbox": list(c.bbox),
                                  "text": str(c.text).strip()})
            if boxes:
                row["field_evidence"] = {b["field"]: [b] for b in boxes}
                bb = (min(b["bbox"][0] for b in boxes), min(b["bbox"][1] for b in boxes),
                      max(b["bbox"][2] for b in boxes), max(b["bbox"][3] for b in boxes))
                row["_tx0"], row["_ty0"], row["_tx1"], row["_ty1"] = bb
            try:
                from business_logic.biz_row_origin import (
                    set_decision, withhold, D_ACCEPTED, D_MISSING)
                set_decision(
                    row, D_ACCEPTED, reason="饰面表按表头列读行",
                    evidence=boxes, method="text_table.finish_schedule",
                    actor="deterministic", confidence=0.85,
                    rule_id="finish_schedule.header_columns")
                if not code:
                    withhold(row, "code", reason="饰面表无编号列或该行未写编号",
                             status=D_MISSING, method="text_table.finish_schedule",
                             actor="deterministic")
                if not qty:
                    withhold(row, "qty", reason="图纸未给数量/面积，需现场复核",
                             status=D_MISSING, method="text_table.finish_schedule",
                             actor="deterministic")
                    row["qty_pending"] = True
            except Exception:                              # noqa: BLE001
                row.setdefault("decision", {"status": "accepted"})
            rows.append(row)
        # 读到表头后，把同 x 带该表区域从后续表头扫描里排除的粗粒度做法：
        # 由 `_header_rows` 的 y 分组保证每张表最多一个表头；堆叠表由 y 差自然分开。

    meta["rows"] = len(rows)
    if rows:
        log.append("[cad] 饰面清单：%d 张表 → %d 行（数量缺失行已标 withheld）"
                   % (len(headers), len(rows)))
    return rows, meta


def looks_like_finish_schedule(prepared):
    """文本层判据：表头含“饰面/位置/部位”等饰面专属语义，且不是家具明细表。

    只数表头组数量会误判：两张上下堆叠的家具明细表（名称/图号/材料/规格/
    数量/单位）也会命中 `name/spec/qty`。这里排除带“名称/品名/图号/件号/
    产品名称”的家具表头，并要求至少一组表头出现“饰面”或 `location` 角色。
    """
    headers = _header_rows((prepared or {}).get("texts") or [])
    for h in headers:
        txt = "".join(h.get("texts") or [])
        if any(w in txt for w in ("名称", "品名", "图号", "圖號", "件号", "件號",
                                  "产品名称", "產品名稱", "物料编码", "物料編碼")):
            continue
        roles = {r for _x, r in (h.get("roles") or [])}
        if "饰面" in txt or "飾面" in txt or "location" in roles:
            return True
    return False


def looks_like_finish_drawing(prepared, frames=None, products=None):
    """路线判据：图的 bom_policy 已声明 finish_takeoff，或文本层命中饰面表。"""
    for p in products or []:
        if isinstance(p, dict) and str(p.get("bom_policy") or "") == "finish_takeoff":
            return True
        if isinstance(p, dict) and str(p.get("drawing_family") or "") in (
                "architecture_elevation", "architecture_multiview"):
            return True
    for fr in frames or []:
        if isinstance(fr, dict) and str(fr.get("bom_policy") or "") == "finish_takeoff":
            return True
    return looks_like_finish_schedule(prepared)


def extract_finish_products(prepared, frames=None, log=None):
    """把饰面行按图框归属包成 products（与 BOM 产品同构），供多产品路径消费。"""
    rows, meta = extract_finish_takeoff(prepared, log=log)
    if not rows:
        return [], meta
    frames = frames or []
    products = []
    if frames:
        fmap = []
        for fr in frames:
            try:
                y0, y1 = float(fr.get("y0")), float(fr.get("y1"))
                x0, x1 = float(fr.get("x0")), float(fr.get("x1"))
            except (TypeError, ValueError):
                continue
            fmap.append((fr, x0, y0, x1, y1))
        for fr, x0, y0, x1, y1 in fmap:
            _rows = []
            for r in rows:
                cx = (float(r.get("_tx0") or 0) + float(r.get("_tx1") or 0)) / 2.0
                cy = (float(r.get("_ty0") or 0) + float(r.get("_ty1") or 0)) / 2.0
                if x0 <= cx <= x1 and y0 <= cy <= y1:
                    _rows.append(r)
            if not _rows:
                continue
            products.append({
                "outline": None, "thickness_mm": None,
                "name": str(fr.get("name") or fr.get("title") or "饰面清单").strip(),
                "drawing_no": str(fr.get("drawing_no") or "").strip(),
                "material": "", "scale": "", "version": "",
                "process_route": "", "surface_treatment": "",
                "rows": _rows, "row_count": len(_rows), "dims": [],
                "frame": fr, "frame_block": str(fr.get("name") or ""),
                "bom_policy": "finish_takeoff",
                "_finish_takeoff": True,
                "texts": [t.get("text") for t in (prepared or {}).get("texts") or []],
            })
    if not products:
        products.append({
            "outline": None, "thickness_mm": None,
            "name": "饰面清单", "drawing_no": "", "material": "",
            "scale": "", "version": "", "process_route": "", "surface_treatment": "",
            "rows": rows, "row_count": len(rows), "dims": [],
            "frame": {}, "frame_block": "",
            "bom_policy": "finish_takeoff", "_finish_takeoff": True,
            "texts": [t.get("text") for t in (prepared or {}).get("texts") or []],
        })
    meta["products"] = len(products)
    return products, meta
