# -*- coding: utf-8 -*-
"""普通 TEXT/MTEXT 明细表直读 —— 补齐 ATTRIB 属性块之外的子装配 BOM。

为什么需要这一层（2026-11-28 BTT1174-15 实测）
------------------------------------------------
BTT1174 的楼梯详图（图号 BTT1174-15，标题「樓梯平面圖」）把明细表直接画成
TEXT/MTEXT 文字，而不是图块 ATTRIB。旧主链只读 `_cad_parts_from_attrs`，
于是 25 个图框里明明有楼梯表，落库的 `parts_json` 却没有一根梯子管；
下游 CAD 内核再换十次也不可能把不存在的数据建出来。

本模块只做**确定性表格识别**，不调模型：
  1. 找表头「序號 / 名稱 / 材料規格 / 成品用料 / 數量 / 備註」；
  2. 用表头各列 x 坐标做列归属，按 y 聚成行；
  3. 用表右侧最近图号（如 BTT1174-15）绑定父件；
  4. 输出原始行（name/spec/qty/...），交给现有 `_normalize_list_row`
     走同一套 BOM 契约，不另造一套字段。
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

_CODE_RE = re.compile(r"^[A-Z]{2,}\d{3,}-\d{1,3}$", re.I)
_MIF_RE = re.compile(r"\\M\+[0-9A-Fa-f]{4}")
_UNICODE_RE = re.compile(r"\\U\+([0-9A-Fa-f]{4})")


def _text(value: Any) -> str:
    s = str(value or "")
    s = _MIF_RE.sub("", s)
    s = _UNICODE_RE.sub(lambda m: chr(int(m.group(1), 16)), s)
    s = s.replace("\\P", " ").replace("\r", " ").replace("\n", " ")
    return " ".join(s.split()).strip()


def _compact(value: Any) -> str:
    """只用于表头/列名匹配：去掉所有空白并统一繁体。"""
    s = _text(value).replace(" ", "")
    return (s.replace("號", "号").replace("稱", "称")
             .replace("規", "规").replace("數", "数")
             .replace("質", "质").replace("備", "备")
             .replace("註", "注"))


def _table_items(texts: Iterable[dict]) -> List[dict]:
    """把 l2.texts / DXF 文字统一成 {text,x,y}。"""
    out: List[dict] = []
    for t in texts or []:
        if not isinstance(t, dict):
            continue
        s = _text(t.get("text") or t.get("value") or t.get("contents") or "")
        if not s:
            continue
        pos = t.get("pos")
        if not isinstance(pos, (list, tuple)) and isinstance(t.get("insert"), (list, tuple)):
            pos = t["insert"]
        x = y = None
        if isinstance(pos, (list, tuple)) and len(pos) >= 2:
            try:
                x, y = float(pos[0]), float(pos[1])
            except (TypeError, ValueError):
                x = y = None
        if x is None:
            try:
                x, y = float(t.get("x")), float(t.get("y"))
            except (TypeError, ValueError):
                continue
        out.append({"text": s, "x": x, "y": y})
    return out


def _header_columns(items: Sequence[dict], header: dict) -> List[dict]:
    """同一 y 上的表头列；只取 header 右侧 1200mm 内，避免串到隔壁表。"""
    row = [t for t in items
           if abs(float(t["y"]) - float(header["y"])) < 3.0
           and abs(float(t["x"]) - float(header["x"])) < 1200.0]
    labels = {_compact(t["text"]) for t in row}
    if not ({"名称"} & labels and "材料规格" in labels and "数量" in labels):
        return []
    return sorted(row, key=lambda t: float(t["x"]))


def _near_code(items: Sequence[dict], cols: Sequence[dict], header: dict) -> Optional[dict]:
    """找表右侧最近的图号：BTT1174-15 在图框右下，y 比表头低、x 比表尾大。"""
    codes = [t for t in items if _CODE_RE.fullmatch(_text(t["text"]))]
    if not codes:
        return None
    last_x = float(cols[-1]["x"])
    cand = [c for c in codes
            if float(c["x"]) > last_x - 20.0
            and float(header["y"]) - 2500.0 < float(c["y"]) < float(header["y"]) + 300.0]
    if not cand:
        return None
    # 纵向优先（表在图号上方），横向次之；防止串到 2m 外的另一张表。
    return min(cand, key=lambda c: abs(float(c["y"]) - float(header["y"])) * 2.0
               + abs(float(c["x"]) - last_x))


def _title_near(items: Sequence[dict], code: dict) -> str:
    """图号左侧、同一水平线的标题，如「樓梯平面圖」。"""
    titles = [t for t in items
              if abs(float(t["y"]) - float(code["y"])) < 15.0
              and float(code["x"]) - 1200.0 < float(t["x"]) < float(code["x"])]
    return _text(max(titles, key=lambda t: float(t["x"]))["text"]) if titles else ""


def _short_title(title: str, fallback: str) -> str:
    s = _text(title)
    s = re.sub(r"(平面|立面|剖切|剖面|立体|立體|放大|详|詳)?[圖图]$", "", s).strip()
    s = re.sub(r"[（(].*?[）)]$", "", s).strip()
    return s or fallback


def _row_cells(items: Sequence[dict], cols: Sequence[dict], header: dict,
               code: dict) -> List[dict]:
    """表头下方、图号上方按 y 聚行；seq 单独一行时并入下一行。"""
    x0, x1 = float(cols[0]["x"]) - 80.0, float(cols[-1]["x"]) + 80.0
    body = [t for t in items
            if float(code["y"]) + 5.0 < float(t["y"]) < float(header["y"]) - 5.0
            and x0 <= float(t["x"]) <= x1]
    clusters: List[Tuple[float, List[dict]]] = []
    for t in sorted(body, key=lambda t: -float(t["y"])):
        if clusters and abs(clusters[-1][0] - float(t["y"])) < 10.0:
            clusters[-1][1].append(t)
        else:
            clusters.append((float(t["y"]), [t]))

    rows: List[dict] = []
    pending_seq = ""
    for _y, ts in clusters:
        cells: Dict[int, List[str]] = {}
        for t in ts:
            ci = min(range(len(cols)),
                     key=lambda i: abs(float(t["x"]) - float(cols[i]["x"])))
            # 数量列右侧的长备注（激光切割/割2-Ø6.0…）常与数量同一条文字带里，
            # 按“比数量表头再右 20mm”切到备注列，避免把备注里的孔径/孔数当数量。
            if ci == 4 and len(cols) > 5 and float(t["x"]) > float(cols[4]["x"]) + 20.0:
                ci = 5
            cells.setdefault(ci, []).append(_text(t["text"]))
        vals = [" ".join(cells.get(i, [])).strip() for i in range(len(cols))]
        seq = vals[0] if len(vals) > 0 else ""
        if not vals[1] and seq and not pending_seq:
            pending_seq = seq
            continue
        if not vals[1]:
            continue
        if pending_seq:
            seq = seq or pending_seq
            pending_seq = ""
            vals[0] = seq
        rows.append({"vals": vals, "y": _y})
    return rows


def _parse_qty(qty_cell: str) -> Tuple[int, str]:
    """「2 激光切割...」→ (2, 备注)；没有数字按 1（外购件由调用方标待核对）。"""
    s = _text(qty_cell)
    m = re.search(r"\d+", s)
    if not m:
        return 1, s
    qty = max(1, int(m.group()))
    return qty, (s[m.end():].strip())


def tables_from_texts(texts: Iterable[dict]) -> List[dict]:
    """从任意文字坐标集合识别明细表。

    Returns: [{"code","title","name","rows":[raw part dict...]}]
    """
    items = _table_items(texts)
    headers = [t for t in items if _compact(t["text"]) == "序号"]
    found: Dict[str, dict] = {}
    for h in headers:
        cols = _header_columns(items, h)
        if not cols:
            continue
        code = _near_code(items, cols, h)
        if not code:
            continue
        code_s = _text(code["text"]).upper()
        title = _title_near(items, code)
        name = _short_title(title, code_s)
        rows: List[dict] = []
        for row in _row_cells(items, cols, h, code):
            vals = row["vals"]
            if len(vals) < 5 or not vals[1]:
                continue
            # 表内序号只用于人工阅读；BOM 行键必须稳定唯一，按行序生成 1..N。
            seq = str(len(rows) + 1)
            qty, qty_tail = _parse_qty(vals[4])
            finished = _text(vals[3]) if len(vals) > 3 else ""
            make_type = "外购" if ("外购" in finished or "外購" in finished) else "自制"
            remark = " ".join(x for x in (qty_tail, _text(vals[5]) if len(vals) > 5 else "") if x)
            rows.append({
                "code": seq,
                "code_from_seq": True,
                "name": _text(vals[1]),
                "spec": _text(vals[2]),
                "drawing_no": code_s,
                "parent_code": code_s,
                "parent_name": name,
                "bom_source": "cad_text_table",
                "_src": "text_table",
                "_table": code_s,
                "make_type": make_type,
                "category": "外购件" if make_type == "外购" else "部件",
                "qty": qty,
                "unit": "件",
                "cut_length_raw": "" if make_type == "外购" else finished,
                "remark": remark,
            })
        if not rows:
            continue
        # 同一图号若被相邻表头重复命中，保留行数更多的那张。
        old = found.get(code_s)
        if old is None or len(rows) > len(old.get("rows") or []):
            found[code_s] = {"code": code_s, "title": title, "name": name, "rows": rows}
    return list(found.values())


def tables_from_dxf(path: str) -> List[dict]:
    """DWG/DXF → 文字明细表；复用项目现有 DWG→DXF 链。"""
    if not path:
        return []
    try:
        from backend.cad_dxf import resolve_dxf
        dxf = resolve_dxf(str(path))
        if not dxf:
            return []
        import ezdxf
        doc = ezdxf.readfile(dxf)
    except Exception:                                        # noqa: BLE001
        return []
    texts: List[dict] = []
    try:
        for e in doc.modelspace():
            if e.dxftype() not in ("TEXT", "MTEXT"):
                continue
            try:
                s = e.plain_text() if e.dxftype() == "MTEXT" else str(e.dxf.text or "")
                ins = e.dxf.insert
                x, y = float(ins[0]), float(ins[1])
            except Exception:                                # noqa: BLE001
                continue
            if s.strip():
                texts.append({"text": s, "x": x, "y": y})
    except Exception:                                        # noqa: BLE001
        return []
    return tables_from_texts(texts)


def table_for_code(tables: Sequence[dict], code: str) -> Optional[dict]:
    code_s = _text(code).upper()
    for t in tables or []:
        if _text(t.get("code")).upper() == code_s:
            return t
    return None
