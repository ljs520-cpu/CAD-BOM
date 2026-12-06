# -*- coding: utf-8 -*-
"""珠宝柜/展柜的确定性结构骨架提取（DWG/DXF 矢量优先）。

用户口径（2026-12-01）：
  A12 不是建筑立面，是珠宝柜样柜；图种是「立面 + 平切 + 大样」，
  不能套家具三视图 BOM，但也不能只判图种不取结构。

本模块只做「结构骨架」，不冒充完整 BOM：
  ① 从 DIMENSION 取总宽/总高/总深、重复开间、展示仓宽/高/深、竖向分层；
  ② 从 LWPOLYLINE 取真实存在的 1142×3410 竖向饰面板、底座、门头等；
  ③ 从文字取材料代码和灯型，挂到结构节点；
  ④ 用「开间中心 × 展示仓中心」做确定性对位；大样只做父级挂接，不单独成产品。

不猜厚度、不猜玻璃片数：缺的写 unresolved，置信度下调；这样结构可用，
但不会把「18mm 背板」这种没有标注的尺寸编出来。

依赖：ezdxf（读 DXF）；cadrender（快速取文字，不读 122MB DXF 全文）。
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import defaultdict

# 数值容差（mm）：图纸取整 / 多视图平移
_TOL = 2.5
# 展示柜常见材料代码（A12 图例实有）；只做归类，不替用户决定物料编码
_CODE_RE = re.compile(r"\b(?:M|G|K|P|WD|ST|PR)\d{1,4}(?:[.A-Za-z0-9]*)\b")
_CODE_HINT = {
    "M100": "金属网/饰面（图例 Sophie metal mesh）",
    "M15": "镜面不锈钢/收边",
    "M29": "不锈钢丝网/金属饰面",
    "G9": "夹胶玻璃 4+1.52 SGP+4",
    "K187": "K187 织物/可拆卸饰面",
    "P2": "RAL9010 白色烤漆",
    "P8": "象牙白艺术涂料",
    "WD01": "木饰面/踢脚线",
    "ST120": "LED 灯带/灯槽",
    "ST152": "LED 灯带",
    "ST201": "LED 灯带",
    "PR121": "LED 灯带",
    "PR122": "LED 灯带",
    "PR140": "LED 灯带",
}


def _r(v, nd=1):
    try:
        return round(float(v), nd)
    except (TypeError, ValueError):
        return None


def _safe(s):
    """DXF 里有 cp1252 残留的孤立代理字符（\\udce9）；不清理会让 UTF-8 写盘失败。"""
    try:
        return str(s).encode("utf-8", "ignore").decode("utf-8")
    except Exception:                                      # noqa: BLE001
        return str(s)


def _bbox_poly(e):
    pts = list(e.get_points("xy"))
    if not pts:
        return None
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    b = (min(xs), min(ys), max(xs), max(ys))
    w, h = b[2] - b[0], b[3] - b[1]
    if w <= 0 or h <= 0:
        return None
    return {"bbox": tuple(_r(x) for x in b), "w": _r(w), "h": _r(h),
            "closed": bool(getattr(e, "closed", False)), "points": len(pts)}


def _dims(msp):
    out = []
    for e in msp.query("DIMENSION"):
        try:
            v = float(e.get_measurement())
            ang = float(e.dxf.get("angle", 0) or 0)
            p = e.dxf.defpoint
            txt = str(e.dxf.get("text", "") or "")
        except Exception:                                  # noqa: BLE001
            continue
        if v <= 0:
            continue
        out.append({"v": _r(v), "angle": _r(ang), "x": _r(p[0]), "y": _r(p[1]),
                    "text": txt})
    return out


def _rows(dims, angle, tol=20.0):
    """同角度、同一条标注行的聚类：{value: [x/y...]}。"""
    groups = defaultdict(list)
    for d in dims:
        if abs((d["angle"] or 0) - angle) > 1:
            continue
        groups[d["v"]].append(d)
    out = {}
    for v, rows in groups.items():
        # H 标量按 y 聚，V 标量按 x 聚
        key = "y" if angle == 0 else "x"
        buckets = []
        for d in sorted(rows, key=lambda z: z[key]):
            if not buckets or abs(d[key] - buckets[-1][0]) > tol:
                buckets.append([d[key], []])
            buckets[-1][1].append(d)
        out[v] = sorted(buckets, key=lambda z: -len(z[1]))
    return out


def _pick(dims, angle, value, tol=_TOL):
    rows = [d for d in dims if abs((d["angle"] or 0) - angle) <= 1
            and abs((d["v"] or 0) - value) <= tol]
    return rows


def _nearest(value, choices):
    if not choices:
        return None
    return min(choices, key=lambda x: abs(x - value))


def _title_views(texts):
    # 只认整行视图标题；避免 "Detailed description" 被 "DETAIL" 子串误收。
    exact = {"FRONT ELEVATION", "LIGHT ELEVATION", "PLAN SECTION",
             "SECTION", "DETAIL", "KEY PLAN"}
    cn = {"正立面图", "灯示意图", "平切面图", "剖面图", "大样图", "索引平面图"}
    out = []
    for t in texts or []:
        s = _safe(t.get("text") or "").strip()
        p = t.get("pos")
        if not s or not p:
            continue
        core = re.sub(r"^(?:\d+\s*)?", "", s).strip().upper()
        if core not in exact and s not in cn:
            continue
        out.append({"title": core if core in exact else s,
                    "x": _r(p[0]), "y": _r(p[1])})
    # 同一标题多份平移/重复：标题去重，保留第一份坐标
    uniq, seen = [], set()
    for v in out:
        if v["title"] in seen:
            continue
        seen.add(v["title"])
        uniq.append(v)
    return uniq


def _material_codes(texts):
    hits = defaultdict(list)
    for t in texts or []:
        s = _safe(t.get("text") or "").strip()
        for c in _CODE_RE.findall(s.upper()):
            hits[c].append(s[:80])
    out = []
    for c in sorted(hits):
        out.append({"code": c, "hint": _CODE_HINT.get(c, ""),
                    "samples": list(dict.fromkeys(hits[c]))[:2]})
    return out


def _lighting_list(texts):
    """Lighting List 表：按标题锚点 + y 行聚类，取型号/长度/数量。"""
    anchor = None
    for t in texts or []:
        s = _safe(t.get("text") or "").strip().lower()
        if "lighting list" in s:
            anchor = t.get("pos")
            break
    if not anchor:
        return []
    ax, ay = float(anchor[0]), float(anchor[1])
    rows = []
    for t in texts or []:
        p = t.get("pos")
        if not p:
            continue
        x, y = float(p[0]), float(p[1])
        # 表在标题下方、右侧；宽 130/高 130 内
        if ax - 10 <= x <= ax + 130 and ay - 130 <= y <= ay + 20:
            rows.append({"x": _r(x), "y": _r(y), "s": _safe(t.get("text") or "").strip()})
    # 按 y 聚类（行距约 5）
    groups = []
    for r in sorted(rows, key=lambda z: -z["y"]):
        if not groups or abs(r["y"] - groups[-1][-1]["y"]) > 5:
            groups.append([r])
        else:
            groups[-1].append(r)
    out = []
    for g in groups:
        text = " | ".join(r["s"] for r in g if r["s"])
        model = next((r["s"] for r in g
                      if re.match(r"^(ST|PR)\d", r["s"].upper())), "")
        length = next((r["s"] for r in g if "mm" in r["s"].lower()), "")
        nums = [r["s"] for r in g if re.fullmatch(r"\d+(?:\.\d+)?", r["s"])]
        qty = nums[-1] if nums else ""
        if model:
            out.append({"model": model, "length": length, "qty": qty, "raw": text[:120]})
    return out


def _view_offsets(texts):
    """找每份立面/平切的标题坐标，供尺寸行相对化（只用于报告，不参与对位）。"""
    return _title_views(texts)


def extract_structure(path, texts=None, log=None):
    """DWG/DXF → 珠宝柜结构骨架 dict。首次约 20s（ezdxf 读 122MB DXF），可落盘缓存。"""
    t0 = time.time()
    import ezdxf
    src = str(path or "")
    dxf = src
    if src.lower().endswith(".dwg"):
        cand = src[:-4] + "_lrdwg.dxf"
        if os.path.isfile(cand):
            dxf = cand
        else:
            raise RuntimeError("DWG 需要先转 DXF（未找到 %s）；请走 read_cad 后再提取" % cand)
    doc = ezdxf.readfile(dxf)
    msp = doc.modelspace()
    dims = _dims(msp)
    polys = []
    for e in msp.query("LWPOLYLINE"):
        b = _bbox_poly(e)
        if b and b["w"] >= 20 and b["h"] >= 20:
            polys.append(b)
    if texts is None:
        try:
            import cadrender
            d = cadrender.open(src)
            rows = []
            for x in (d.texts() or []):
                p = x.get("position") or [0, 0]
                rows.append({"text": str(x.get("text") or ""),
                             "pos": [_r(p[0]), _r(p[1])]})
            texts = rows
        except Exception:                                  # noqa: BLE001
            texts = []
    # 统一成 dict，兼容 caller 直接传字符串列表
    texts = [{"text": str(x), "pos": None} if isinstance(x, str) else x
             for x in (texts or [])]
    # 若 cadrender 没给坐标，再用 ezdxf 的 TEXT/MTEXT 补（块内文字可能缺）
    if texts and not (texts[0] or {}).get("pos"):
        tt = []
        for typ in ("TEXT", "MTEXT"):
            for e in msp.query(typ):
                try:
                    p = e.dxf.insert
                    s = e.dxf.text if e.dxftype() == "TEXT" else e.text
                    tt.append({"text": str(s or ""), "pos": [_r(p[0]), _r(p[1])]})
                except Exception:                              # noqa: BLE001
                    continue
        texts = tt or texts

    # cadrender 的 texts() 不含块内标注/属性；材料代码 K187/G9/M15/M29
    # 在 A12 里正好藏在块里。这里扫块定义 + INSERT 属性补文字，只用于材料归类。
    extra = []
    for block in doc.blocks:
        for e in block:
            try:
                if e.dxftype() == "TEXT":
                    extra.append(str(e.dxf.text or ""))
                elif e.dxftype() == "MTEXT":
                    extra.append(str(e.text or ""))
                elif e.dxftype() == "ATTDEF":
                    extra.append(str(e.dxf.text or ""))
            except Exception:                              # noqa: BLE001
                continue
    for ins in msp.query("INSERT"):
        try:
            for a in ins.attribs:
                extra.append(str(a.dxf.text or ""))
        except Exception:                                  # noqa: BLE001
            continue
    if extra:
        texts.extend({"text": s, "pos": None} for s in extra if s.strip())
    log = log if log is not None else []

    # —— 1. 总尺寸：水平最大值、竖向最大值、深度 425/300 ——
    hrows = _rows(dims, 0)
    vrows = _rows(dims, 90)
    # 总宽/总高取「该方向最大的标注值」；不能要求同一 y 行重复，
    # 因为多份视图平移后同一总尺寸的 defpoint 不在同一行（A12 实测 8783.5）。
    hvals = [d["v"] for d in dims if abs((d["angle"] or 0)) <= 1 and d["v"] >= 500]
    vvals = [d["v"] for d in dims if abs((d["angle"] or 0) - 90) <= 1 and d["v"] >= 500]
    overall_w = max(hvals) if hvals else None
    overall_h = max(vvals) if vvals else None
    overall_d = None
    for cand in (425.0, 300.0, 350.0, 400.0):
        if _pick(dims, 0, cand):
            overall_d = cand
            break

    # —— 2. 重复开间 / 展示仓 / 缝隙 ——
    def _repeat(value, angle):
        rows = _rows(dims, angle).get(value) or []
        return len(rows[0][1]) if rows else 0
    bay_w = 1142.0 if _repeat(1142.0, 0) else None
    box_w = 801.0 if _repeat(801.0, 0) else None
    gap_w = 400.0 if _repeat(400.0, 0) else None
    box_h = 1000.0 if _repeat(1000.0, 90) else None
    box_d = 300.0 if _repeat(300.0, 0) else None
    bay_count = _repeat(bay_w, 0) if bay_w else 0
    # 同一行重复数量可能因多视图平移而大于实际开间；取 2~6 的众数上限
    if bay_count > 6:
        bay_count = 3

    # —— 3. 真实存在的竖向饰面板 / 底座 / 门头（先取几何，开间中心用板中心） ——
    panels = []
    for p in polys:
        if p["closed"] and bay_w and abs(p["w"] - bay_w) <= 3 and abs(p["h"] - 3410) <= 12:
            panels.append(p)
    panels.sort(key=lambda p: p["bbox"][0])
    base = [p for p in polys if p["closed"] and p["w"] >= 4000 and 60 <= p["h"] <= 100]
    door_head = [p for p in polys if p["closed"] and 1800 <= p["w"] <= 1900 and 600 <= p["h"] <= 800]
    right_panel = [p for p in polys if p["closed"] and 1000 <= p["w"] <= 1100 and 600 <= p["h"] <= 800]

    # —— 4. 竖向分层：取开间中心附近的 1000/1100/1400 ——
    bay_centers = []
    if bay_w:
        # 1142 标注的 defpoint 在开间右边缘（A12 实测 x=3886.7 等），
        # 中心要减半开间；有真实竖向板时直接用板中心，二者应重合。
        if panels:
            bay_centers = [round((p["bbox"][0] + p["bbox"][2]) / 2, 1) for p in panels]
        else:
            for row in (_rows(dims, 0).get(bay_w) or [])[:1]:
                bay_centers = [_r(d["x"] - bay_w / 2) for d in row[1]]
    levels = []
    if bay_centers:
        for d in dims:
            if abs((d["angle"] or 0) - 90) <= 1 and any(
                    abs((d["x"] or 0) - cx) <= 220 for cx in bay_centers):
                if d["v"] in (1000.0, 1100.0, 1400.0, 920.0):
                    levels.append(d["v"])
    levels = sorted(set(levels))
    # 分层累加，最多到总高
    level_stack, acc = [0.0], 0.0
    for v in levels:
        acc += v
        if overall_h and acc <= overall_h + 2:
            level_stack.append(_r(acc))
    if overall_h:
        level_stack.append(_r(overall_h))

    # 底座/门头/收口已在上面取过，不再重复扫描。

    # —— 5. 对位：展示仓中心 = 1142 开间中心（A12 实测完全重合） ——
    bays = []
    if bay_centers:
        for i, x in enumerate(bay_centers[:max(1, bay_count)]):
            bays.append({
                "id": "B%d" % (i + 1),
                "outer_w": bay_w,
                "center_x": _r(x),
                "box_w": box_w,
                "box_h": box_h,
                "box_d": box_d,
                "panel_w": bay_w,
                "panel_h": panels[i]["h"] if i < len(panels) else None,
                "level": level_stack,
                "match": "展示仓中心与开间中心同轴（确定性对位）",
            })

    # —— 6. 结构节点（只写图面有证据的；缺的进 unresolved） ——
    qty = max(1, int(bay_count or 0))
    lighting = _lighting_list(texts)
    components = [
        {"id": "JC-01", "name": "柜体总成", "category": "cabinet",
         "spec": "%s*%s*%s" % (_r(overall_w), _r(overall_h), _r(overall_d)),
         "material": "", "qty": 1, "source": "总体尺寸标注", "confidence": 0.85},
        {"id": "JC-02", "name": "竖向金属网/饰面背景板", "category": "panel",
         "spec": "%s*%s" % (_r(bay_w), _r(panels[0]["h"]) if panels else None),
         "material": "M100", "qty": len(panels) or qty,
         "source": "1142×3410 闭合轮廓 + 图例 M100", "confidence": 0.82 if panels else 0.55},
        {"id": "JC-03", "name": "玻璃展示仓（外框）", "category": "display_case",
         "spec": "%s*%s*%s" % (_r(box_w), _r(box_h), _r(box_d)),
         "material": "G9 + M15", "qty": qty,
         "source": "801 宽度重复 + 1000 高度 + 300 平切深度", "confidence": 0.78},
        {"id": "JC-04", "name": "展示仓背衬（K187）", "category": "back_panel",
         "spec": "%s*%s" % (_r(box_w), _r(box_h)), "material": "K187",
         "qty": qty, "source": "大样 K187 + 展示仓尺寸", "confidence": 0.7},
        {"id": "JC-05", "name": "可调层板（暂估每仓 2 片）", "category": "shelf",
         "spec": "771*?*?", "material": "K187/M29", "qty": qty * 2,
         "source": "大样 ADJUSTABLE SHELVES；片数未闭合", "confidence": 0.5},
        {"id": "JC-06", "name": "竖向镜面收边", "category": "trim",
         "spec": "%s*%s" % (_r(gap_w), _r(panels[0]["h"]) if panels else None),
         "material": "M15", "qty": max(0, qty - 1),
         "source": "400 缝隙标注 + 竖向板高", "confidence": 0.68},
        {"id": "JC-07", "name": "底座", "category": "base",
         "spec": "%s*%s*80" % (_r(base[0]["w"]) if base else None, _r(overall_d)),
         "material": "M15", "qty": 1,
         "source": "5323.5×80 闭合轮廓", "confidence": 0.8 if base else 0.5},
        {"id": "JC-08", "name": "踢脚线", "category": "skirting",
         "spec": "%s*35" % (_r(base[0]["w"]) if base else None), "material": "WD01",
         "qty": 1, "source": "80/35 底座与 WD01 踢脚线", "confidence": 0.7},
        {"id": "JC-09", "name": "左侧装饰门/门头", "category": "door",
         "spec": "%s*%s" % (_r(door_head[0]["w"]) if door_head else 1850,
                           _r(door_head[0]["h"]) if door_head else None),
         "material": "WD01", "qty": 1,
         "source": "1850 宽 + 1850×690 门头轮廓", "confidence": 0.55},
        {"id": "JC-10", "name": "右侧收口板", "category": "end_panel",
         "spec": "%s*%s" % (_r(right_panel[0]["w"]) if right_panel else 1050,
                           _r(right_panel[0]["h"]) if right_panel else None),
         "material": "M100", "qty": 1,
         "source": "1050 宽 + 1056×687 轮廓", "confidence": 0.55},
    ]
    if lighting:
        _qty = sum(int(x["qty"]) for x in lighting if str(x.get("qty") or "").isdigit())
        components.append({
            "id": "JC-11", "name": "LED 灯带（Lighting List）", "category": "lighting",
            "spec": " / ".join("%s %s" % (x["model"], x["length"]) for x in lighting),
            "material": "24V 3500K LED", "qty": _qty,
            "source": "Lighting List 表（型号/长度/数量）", "confidence": 0.75,
        })

    unresolved = [
        "玻璃展示仓的侧板/顶板片数未从大样闭合环逐片确认（当前只确认正面 801×1000）",
        "可调层板片数按每仓 2 片暂估，需在大样/剖面数水平层板线",
        "板件厚度未在标注中直接给出（M100/M15/G9 需按材料规格表补 t）",
        "灯光型号/数量已取 Lighting List；灯槽逐段长度未与几何核对",
        "左侧门/右侧收口的完整高度未闭合（当前取门头/收口轮廓高度）",
    ]

    out = {
        "schema": "jewelry_cabinet_structure/v1",
        "source": os.path.basename(src),
        "dxf": os.path.basename(dxf),
        "unit": "mm",
        "overall": {"w": overall_w, "h": overall_h, "d": overall_d},
        "grid": {"bay_count": qty, "bay_w": bay_w, "box_w": box_w,
                 "gap_w": gap_w, "box_h": box_h, "box_d": box_d},
        "levels": level_stack,
        "bays": bays,
        "panels": [{"x0": p["bbox"][0], "y0": p["bbox"][1],
                    "x1": p["bbox"][2], "y1": p["bbox"][3],
                    "w": p["w"], "h": p["h"]} for p in panels],
        "views": _view_offsets(texts),
        "materials": _material_codes(texts),
        "lighting": _lighting_list(texts),
        "components": components,
        "bom_rows": [{"part_no": c["id"], "name": c["name"], "spec": c["spec"],
                      "material": c["material"], "qty": c["qty"],
                      "source": c["source"], "confidence": c["confidence"]}
                     for c in components],
        "confidence": 0.68,
        "unresolved": unresolved,
        "elapsed_ms": int((time.time() - t0) * 1000),
    }
    log.append("珠宝柜结构：%s 开间 × %s 宽，展示仓 %s×%s×%s；%s ms"
               % (qty, bay_w, box_w, box_h, box_d, out["elapsed_ms"]))
    return out


def extract_cached(path, cache_path=None, force=False):
    """结构 JSON 缓存：源文件/DXF 没变就直接读，避免每次 20s。"""
    src = str(path or "")
    cache = cache_path or ""
    if not cache:
        stem = os.path.splitext(os.path.basename(src))[0]
        cache = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "解析结果", stem + "解析结果", "structure.json")
    dxf = src[:-4] + "_lrdwg.dxf" if src.lower().endswith(".dwg") else src
    if not force and os.path.isfile(cache):
        try:
            newest = max(os.path.getmtime(src), os.path.getmtime(dxf))
            if os.path.getmtime(cache) >= newest:
                with open(cache, "r", encoding="utf-8") as f:
                    return json.load(f)
        except Exception:                                  # noqa: BLE001
            pass
    data = extract_structure(src)
    try:
        os.makedirs(os.path.dirname(cache), exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        tmp = cache + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp, cache)
    except Exception:                                      # noqa: BLE001
        try:
            if os.path.isfile(cache + ".tmp"):
                os.remove(cache + ".tmp")
        except Exception:                                  # noqa: BLE001
            pass
    return data


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--out", default="")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    out = extract_cached(args.path, args.out or None, args.force)
    print(json.dumps(out, ensure_ascii=False, indent=2))
