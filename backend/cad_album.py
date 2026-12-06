# -*- coding: utf-8 -*-
"""拼版产品图册（说明页 + 五金明细表 + 多图框）→ BOM。

K03 系列（2026-10-21 实测）一张 DWG 里是 10 条「产品带」（5 种规格 × 上柜/下柜），每条带：
  · 左：产品说明页  —— 产品名称 / 产品规格 / 新品号 / SPU编号 / 主材 / 产品颜色
  · 中：五金明细表  —— **转置表**：行 = 编码项（小抽屉滑轨/铰链/门吸…），列 = 材质
  · 右：N 张源氏图框 —— 只有标题栏 + 三视图 + 尺寸，**没有明细栏**

明细表挂在图框之外，所以任何「按图框收明细栏」的路径（_frame_rows /
extract_frame_text_bom / extract_multi_products）都只能收到 0 行 → 整张图 0 部件。
本模块按「带」确定性还原：说明页给身份，五金表给编码，图框只提供图纸归属。

一个产品 = 一条带 × 一列材质：SPU编号 是每列材质一个真实编码（K03QQ3819 / Y09QQ0001 …），
同一规格的上下柜、不同材质都是不同 SKU，不能把它们并成一行 BOM（五金编码按材质不同：
枪黑铰链 vs 镀镍铰链），也不能把 4 列并成一个产品（会把 4 套五金加在一起）。

★ 不造数：数量图纸没写 → qty 留空（下游按 1 件/套兜底）；编码为空的行如实留空，
  不拿名称当编码；空表（K03 的 5 条上柜五金表）只出说明页里真实写了的辅材，不补五金。
"""

import re

from backend.cad_hardware_rules import (
    normalize_text, _canon_of, _part_type_of, _category_of, _unit_of,
)

# —— 说明页标签 ——
_NAME_RE = re.compile(r"^产品名称\s*[:：]\s*(.+)$")
_SPEC_RE = re.compile(r"^产品规格\s*[:：]\s*(.+)$")
_VER_RE = re.compile(r"^新品号\s*[:：]\s*(.+)$")
_SPU_LABEL_RE = re.compile(r"^SPU\s*编号\s*[:：]?\s*$", re.I)
_MAT_LABEL_RE = re.compile(r"^主\s*材\s*[:：]?\s*$")
_COLOR_LABEL_RE = re.compile(r"^产品颜色\s*[:：]?\s*$")
_AUX_LABEL_RE = re.compile(r"^辅\s*材\s*[:：]?\s*$")

# —— 五金表 ——
# ★ 2026-10-29（P1-1 零代码适配）：标签后缀原来是写死的「编码」——新厂家写
#   「滑轨型号」「铰链规格」「拉手品牌」就整表读不出。后缀只表示「这是外购件属性行」，
#   真正的品类判定交给外购词典 canon，词干不在词典里（如「产品名称」）直接丢弃。
_HW_CODE_LABEL_RE = re.compile(r"^(.+?)(?:编码|型号|规格|名称|品牌|代号|参数)$")
# 表头同义：K03 写「产品材质」，别的厂家写「材质」「产品颜色」「颜色」。
_HW_HEADER_WORDS = ("产品材质", "材质", "产品颜色", "颜色")
_CODE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-\./]{2,}$")
# ★ 2026-10-29：辅材说明区不再用 6 类白名单硬编码 —— 归一化后按外购件词典识别，
#   新厂家写「镜子」「亚克力」「灯带」都能进 BOM；「XX编码」行仍归五金表
#   （_parse_hw_page）解析，这里跳过避免重复。
_NOTE_LABEL_RE = re.compile(r"^(.{1,12}):(.*)$")
_CODE_LABEL_RE = re.compile(r"编码$")
_NOTE_LABEL_HINT = ("要求", "备注", "说明")


def _xy(t):
    pos = t.get("pos") or []
    if len(pos) != 2 or pos[0] is None or pos[1] is None:
        return None
    return float(pos[0]), float(pos[1])


def _txt(t):
    return str(t.get("text") or "").strip()


def _compact(s):
    """去掉所有空白（含换行）——判定标签、材质名用。"""
    return re.sub(r"[\s\r\n\t]+", "", str(s or ""))


def _dedupe(texts):
    """同一个文字在块内展开/重复插入时会落多条完全相同的记录 → 去重。"""
    out, seen = [], set()
    for t in texts or []:
        p = _xy(t)
        if p is None:
            continue
        s = _txt(t)
        if not s:
            continue
        k = (round(p[0], 1), round(p[1], 1), s)
        if k in seen:
            continue
        seen.add(k)
        out.append(t)
    return out


def _values_right(texts, y, x, ytol=20.0, xmin=None):
    """同一行、标签右侧的取值（SPU编号 / 主材 / 颜色这种「标签 + 多列取值」行）。"""
    out = []
    for t in texts:
        p = _xy(t)
        s = _txt(t)
        if p is None or not s:
            continue
        if abs(p[1] - y) > ytol:
            continue
        if p[0] <= x + 25 or (xmin is not None and p[0] < xmin):
            continue
        out.append((p[0], s))
    out.sort(key=lambda v: v[0])
    vals, seen_x = [], set()
    for vx, s in out:
        k = round(vx, 0)
        if k in seen_x:
            continue
        seen_x.add(k)
        vals.append(s)
    return vals


def _parse_spec_page(texts, anchor_y):
    """一张产品说明页 → {name, spec, version, spu_codes, materials, colors, aux}。

    说明页 x 带不再写死 8500~13800：以「产品名称/产品规格」等真实标签为左边界，
    以同带「产品材质」五金表头为右边界；找不到边界才退回旧值。换厂家/换图幅时
    说明页整体平移，仍能按标签锚点取到值。
    """
    info = {"y": anchor_y, "x": 0.0, "name": "", "spec": "", "version": "",
            "spu_codes": [], "materials": [], "colors": [], "aux": []}
    _labels = []
    for t in texts:
        p = _xy(t)
        s = _txt(t)
        if p is None or abs(p[1] - anchor_y) > 1600:
            continue
        if (_NAME_RE.match(s) or _SPEC_RE.match(s) or _VER_RE.match(s)
                or _SPU_LABEL_RE.match(s) or _MAT_LABEL_RE.match(s)
                or _COLOR_LABEL_RE.match(s) or _AUX_LABEL_RE.match(s)
                or _compact(s).upper().startswith("SPU编号")
                or _compact(s).startswith(("主材:", "产品颜色", "辅材:"))):
            _labels.append(p)
    _x0 = min((p[0] for p in _labels), default=8500.0)
    _x1 = max((p[0] for p in _labels), default=0.0)
    _hw_x = None
    for t in texts:
        p = _xy(t)
        s = _compact(_txt(t))
        if p is None or s not in _HW_HEADER_WORDS:
            continue
        if abs(p[1] - anchor_y) > 2500:
            continue
        if p[0] > _x0 + 300 and (_hw_x is None or p[0] < _hw_x):
            _hw_x = p[0]
    x_lo = _x0 - 300.0
    x_hi = (_hw_x - 100.0) if _hw_x is not None else (_x1 + 4200.0)
    if x_hi <= x_lo:
        x_lo, x_hi = 8500.0, 13800.0
    info["x"] = _x0
    band = [t for t in texts if abs((_xy(t) or (0, 0))[1] - anchor_y) <= 1600
            and x_lo <= (_xy(t) or (0, 0))[0] <= x_hi]
    for t in band:
        s = _txt(t)
        p = _xy(t)
        m = _NAME_RE.match(s)
        if m and not info["name"]:
            info["name"] = m.group(1).strip()
            continue
        m = _SPEC_RE.match(s)
        if m and not info["spec"]:
            info["spec"] = m.group(1).strip()
            continue
        m = _VER_RE.match(s)
        if m and not info["version"]:
            info["version"] = m.group(1).strip()
            continue
        c = _compact(s)
        if _SPU_LABEL_RE.match(s) or c.upper() == "SPU编号:" or c.upper() == "SPU编号":
            info["spu_codes"] = _values_right(band, p[1], p[0])
        elif _MAT_LABEL_RE.match(s) or c.startswith("主材:"):
            info["materials"] = [_compact(v) for v in _values_right(band, p[1], p[0])]
        elif _COLOR_LABEL_RE.match(s) or c.startswith("产品颜色"):
            # 颜色是多行文字（"原木色\n（木蜡油）"），基线比其它列高 ~50 → 放宽 ytol
            info["colors"] = [_compact(v) for v in _values_right(band, p[1], p[0], ytol=60)]
        elif _AUX_LABEL_RE.match(s) or c.startswith("辅材:"):
            info["aux"] = [_compact(v) for v in _values_right(band, p[1], p[0])]
    return info


def _hw_page_from_table_ir(texts, hx, hy):
    """P1-1 通用兜底：用坐标聚类（TableIR）还原一张五金表；还原不了返回 None。

    与 `_parse_hw_page` 的差别：不依赖「XX编码」后缀、不依赖固定列宽，只要求
    「表头行左侧是材质词 + 数据行左侧能 canon 到外购件」。
    """
    try:
        from backend.cad_table_ir import build_table_ir
    except Exception:                                  # noqa: BLE001
        return None
    # 带内文字（以表头为锚，向上 300 / 向下 2400，不设 x 上限）
    band = []
    for t in texts:
        p = _xy(t)
        if p is None or p[0] < hx - 200:
            continue
        if not (hy - _NOTE_WIN_DOWN <= p[1] <= hy + _NOTE_WIN_UP):
            continue
        band.append(t)
    if len(band) < 4:
        return None
    ir = build_table_ir(band, row_tol=25.0, col_tol=60.0)
    if not ir:
        return None
    if ir.table_kind in ("legend", "titleblock", "notes"):
        return None

    hdr_r, mats = None, []
    for r, row in enumerate(ir.rows):
        if not row or row[0] is None:
            continue
        if str(row[0].text).strip() not in _HW_HEADER_WORDS:
            continue
        hdr_r = r
        for ci in range(1, len(row)):
            cell = row[ci]
            if cell is None or not str(cell.text).strip():
                continue
            _x = ir.col_x[ci] if ci < len(ir.col_x) else cell.x
            _mat = str(cell.text).strip()
            # 同一材质列可能被 TableIR 拆成相邻两列（文字抖动/重复插入）；
            # 按 x 近邻去重，避免同一材质出现两次、col 索引整体错位。
            if mats and abs(_x - mats[-1][0]) < 80 and _mat == mats[-1][1]:
                continue
            mats.append((_x, _mat))
        break
    if hdr_r is None or not mats:
        return None

    rows = []
    for r in range(hdr_r + 1, len(ir.rows)):
        row = ir.rows[r]
        if not row or row[0] is None:
            continue
        stem = str(row[0].text).strip()
        if _canon_of(stem) is None:          # 左列不是外购件 → 不是五金表数据行
            continue
        m = _HW_CODE_LABEL_RE.match(stem)
        name = m.group(1).strip() if m else stem
        for mi, (cx, mat) in enumerate(mats):
            # 按材质列 x 就近取值，不用 ci-1（表头有空列/重复列时会错位）
            cell = None
            for ci, c in enumerate(row):
                if c is None or not str(c.text).strip() or ci == 0:
                    continue
                x = ir.col_x[ci] if ci < len(ir.col_x) else c.x
                if abs(x - cx) <= 60:
                    cell = c
                    break
            if cell is None or not str(cell.text).strip():
                continue
            val = str(cell.text).strip()
            parts = val.split(None, 1)
            code, desc = "", val
            if parts and _CODE_TOKEN_RE.match(parts[0]) and re.search(r"\d", parts[0]):
                code = parts[0]
                desc = parts[1].strip() if len(parts) > 1 else ""
            rows.append({"col": mi, "material": mat, "name": name,
                         "code": code, "spec": desc})
    if not rows:
        return None
    return {"y": hy, "materials": mats, "rows": rows}


def _parse_hw_page(texts, header_y):
    """一张五金明细表（转置表）→ {y, x, materials:[(x,材质)], rows:[...]}。

    先按「产品材质」表头锚点定位表实例，用 TableIR 还原（不依赖 13600~16600
    固定 x 带）；TableIR 读不出时才退回旧的后缀正则 + x 带路径。
    """
    hdr = None
    for t in texts:                          # 表头上左角：产品材质 / 材质 / 颜色
        p = _xy(t)
        if p is None or abs(p[1] - header_y) > 1800:
            continue
        if _compact(_txt(t)) in _HW_HEADER_WORDS:
            if hdr is None or abs(p[1] - header_y) < abs(_xy(hdr)[1] - header_y):
                hdr = t
    if hdr is None:
        return {"y": header_y, "x": 0.0, "materials": [], "rows": []}
    hx, hy = _xy(hdr)

    # ① 表实例路径：以表头为锚，横向取到表宽即可，不再写死绝对 x。
    _fb = _hw_page_from_table_ir(texts, hx, hy)
    if _fb is not None:
        _fb["x"] = hx
        return _fb

    # ② 旧路径兜底：K03 等已适配版式仍走后缀正则。
    page = [t for t in texts if abs((_xy(t) or (0, 0))[1] - header_y) <= 1800
            and hx - 600 <= (_xy(t) or (0, 0))[0] <= hx + 4500]
    hdr = None
    for t in page:                          # 表头上左角：产品材质 / 材质 / 颜色
        if _compact(_txt(t)) in _HW_HEADER_WORDS:
            hdr = t
            break
    if hdr is None:
        return {"y": header_y, "x": hx, "materials": [], "rows": []}
    hx, hy = _xy(hdr)
    cols = []
    for t in page:                          # 材质列（x 向右排开）
        p = _xy(t)
        s = _compact(_txt(t))
        if p is None or not s or abs(p[1] - hy) > 20 or p[0] <= hx + 40:
            continue
        if cols and abs(cols[-1][0] - p[0]) < 1.0:
            continue
        cols.append((p[0], s))
    cols.sort(key=lambda c: c[0])

    # 行标签：左列、以「编码」结尾；y 在表头下方到辅材说明之上
    labels = []
    for t in page:
        p = _xy(t)
        s = _compact(_txt(t))
        if p is None or not s or p[0] > hx + 40:
            continue
        m = _HW_CODE_LABEL_RE.match(s)
        if not m:
            continue
        _stem = m.group(1)
        if _canon_of(_stem) is None:       # 词干不在外购词典（「产品名称」等）→ 非五金表标签
            continue
        if not (hy - 1700 <= p[1] <= hy - 50):
            continue
        labels.append((p[1], p[0], _stem))   # name 保留原文词干（「小抽屉滑轨」细分不丢）
    labels.sort(key=lambda v: -v[0])

    # ★ 2026-10-29（P1-1 通用兜底）：标签裸写（「滑轨」「铰链」没有「编码/型号」后缀）
    #   或厂家换了列位时，上面的后缀正则全空 —— 用坐标聚类重建表格，左列能 canon 到
    #   外购件的就当标签行。这是「换厂家零代码适配」的最后一层。
    if not labels:
        _fb = _hw_page_from_table_ir(texts, hx, hy)
        if _fb is not None:
            return _fb

    rows, seen = [], set()
    for ly, lx, label_name in labels:
        for ci, (cx, mat) in enumerate(cols):
            cell = None
            for t in page:
                p = _xy(t)
                s = _txt(t)
                if p is None or not s:
                    continue
                if abs(p[0] - cx) <= 60 and abs(p[1] - ly) <= 25:
                    if cell is None or abs(p[1] - ly) < abs(_xy(cell)[1] - ly):
                        cell = t
            if cell is None:
                continue
            s = _txt(cell)
            parts = s.split(None, 1)
            code, desc = "", s
            if parts and _CODE_TOKEN_RE.match(parts[0]) and re.search(r"\d", parts[0]):
                code = parts[0]
                desc = parts[1].strip() if len(parts) > 1 else ""
            k = (code, label_name, desc, mat, ci)
            if k in seen:
                continue
            seen.add(k)
            rows.append({"col": ci, "material": mat, "name": label_name,
                         "code": code, "spec": desc})
    return {"y": hy, "x": hx, "materials": cols, "rows": rows}


# ★ 2026-10-29：五金表带窗口。K03 实测「注：灯带试装」「灯带信息:」恒定在表头
#   下方 2040~2090，旧窗口对称 ±1800 直接把整类灯带丢掉；而相邻带最小间距 3718，
#   向下取 2400 不会跨带重复（表头上方基本没有 notes，只留 300 容错）。
_NOTE_WIN_DOWN = 2400.0
_NOTE_WIN_UP = 300.0


def _band_page(texts, anchor_y, x_lo=None, x_hi=None, anchor_x=None):
    """取某条产品带（表头/说明页为锚点）的文字：向下 2400 / 向上 300。

    x 边界默认由 anchor_x 推出（表头/说明页左缘 -300 到 +8100），不再写死
    13400~16200；调用方显式传 x_lo/x_hi 时仍按显式值，兼容旧版式。
    """
    if x_lo is None:
        x_lo = (float(anchor_x) - 300.0) if anchor_x is not None else 0.0
    if x_hi is None:
        x_hi = (float(anchor_x) + 8100.0) if anchor_x is not None else 1e18
    out = []
    for t in texts:
        p = _xy(t)
        if p is None:
            continue
        if not (x_lo <= p[0] <= x_hi):
            continue
        if not (anchor_y - _NOTE_WIN_DOWN <= p[1] <= anchor_y + _NOTE_WIN_UP):
            continue
        out.append(t)
    return out


def _parse_notes(page, log=None):
    """五金页下方的辅材/电工/特殊要求说明 → [{name, spec}]。

    ★ 2026-10-29 修复三处「整类蒸发」：
      ① 「灯带信息:」行值为空时旧版 `continue` 直接丢弃 —— 图注「灯带试装」说明
         该产品带灯带，现在改为出行（spec 标「图纸未写型号」· qty 待核对）；
      ② 标签匹配从 6 类白名单改为外购件词典（玻    璃 / 岩    板 / 洞 洞 板
         这类字间空格已被 normalize_text 折叠）；
      ③ 「XX编码」行仍由 _parse_hw_page 处理，这里跳过，绝不重复出行。
    """
    log = log if log is not None else []
    out, seen = [], set()
    for t in page:
        p = _xy(t)
        s = _txt(t)
        if p is None or not s:
            continue
        sn = normalize_text(s)
        m = _NOTE_LABEL_RE.match(sn)
        if not m:
            continue
        label, val = m.group(1).strip(), m.group(2).strip().rstrip(";")
        if _CODE_LABEL_RE.search(label):
            continue
        canon = _canon_of(label)
        if not canon and not any(h in label for h in _NOTE_LABEL_HINT):
            continue
        name = canon or label
        if not val:
            # 灯带信息栏存在但型号为空：图注「灯带试装」= 该产品带灯带 → 出行待核对
            if name != "灯带":
                continue
            val = "图纸未写型号（图注见「灯带试装」）"
            log.append("[cad] 辅材「灯带」信息栏型号为空，但图注有「灯带试装」→ 出行待核对")
        k = (name, val)
        if k in seen:
            continue
        seen.add(k)
        out.append({"name": name, "spec": val})
    return out


def _row(name, code, spec, material, category):
    """与明细表行同构（下游 _normalize_list_row / _cad_parts_from_attrs 直接吃）。

    ★ 2026-10-29：显式标 make_type=外购 / part_type / category / qty_pending。
      album 行没有属性块，旧版靠下游「无图号=外购」兜；但五金行带编码（HG002H300），
      有 code 就不会走「无图号」分支 → 会被误判自制。这里直接给定外购身份。
      qty_pending=True：图纸没写数量，下游计价/界面必须显式标「待核对」，
      不允许静默按 1 件当准确值。
    """
    canon = _canon_of(name) or name
    is_material = category == "辅材"
    return {
        "block_name": "", "count": 1, "_src": "album",
        "name": name, "code": code, "material": material, "spec": spec,
        "unit": _unit_of(canon) if canon else "",
        "remark": "", "edge": "", "edge_code": "",
        "grain": "", "hardware": "", "weight": "", "qty": "",
        "category": (_category_of(canon) if canon else "") or category,
        "part_type": (_part_type_of(canon) if canon else "")
                     or ("外购材料" if is_material else "五金"),
        "make_type": "外购",
        "qty_pending": True,
    }


def looks_like_album_drawing(products, frames, prepared=None):
    """判定「拼版产品图册」→ True/False。

    判据（实测 K03，宁可漏判不可误判）：
      ① 图框 ≥ 3（单框图纸走旧路径）；
      ② 现有产品**一行明细都没有**（有明细栏的图纸优先走标准路径）；
      ③ 全图至少有 2 组「产品名称/产品规格」说明页标签，且有「产品材质」转置表头。
    """
    frames = frames or []
    if len(frames) < 3:
        return False
    for p in products or []:
        if int(p.get("row_count") or 0) > 0 or (p.get("rows") or []):
            return False
    texts = (prepared or {}).get("texts") or []
    n_name = n_spec = 0
    has_hw = False
    for t in texts:
        s = _txt(t)
        if not s:
            continue
        if _NAME_RE.match(s):
            n_name += 1
        elif _SPEC_RE.match(s):
            n_spec += 1
        elif _compact(s) == "产品材质":
            has_hw = True
    return n_name >= 2 and n_spec >= 2 and has_hw


def extract_album_products(prepared, frames, log=None):
    """拼版产品图册 → (products, info)。products 与多产品路径同构。"""
    log = log if log is not None else []
    texts = _dedupe((prepared or {}).get("texts") or [])
    frames = frames or []

    # ① 说明页（产品名称 是每页唯一的行首标签）
    spec_pages = []
    for t in texts:
        s = _txt(t)
        p = _xy(t)
        if p is None:
            continue
        m = _NAME_RE.match(s)
        if m:
            sp = _parse_spec_page(texts, p[1])
            if sp.get("name") or sp.get("spec"):
                spec_pages.append(sp)
    spec_pages.sort(key=lambda s: -s["y"])

    # ② 五金页（每页一个「产品材质」表头）
    hw_pages = []
    seen_y = []
    for t in texts:
        if _compact(_txt(t)) != "产品材质":
            continue
        p = _xy(t)
        if p is None:
            continue
        if any(abs(p[1] - y) < 30 for y in seen_y):
            continue
        seen_y.append(p[1])
        hw_pages.append(_parse_hw_page(texts, p[1]))
    hw_pages.sort(key=lambda h: -h["y"])

    if not spec_pages:
        return [], {"bands": 0, "products": 0, "rows": 0,
                    "notes": ["未找到产品说明页（产品名称/产品规格）"]}

    # ③ 图框按 y 归属最近的说明页（一页图纸 = 一条产品带）
    frame_centers = []
    for fr in frames:
        try:
            cy = (float(fr.get("y0", 0)) + float(fr.get("y1", 0))) / 2.0
        except (TypeError, ValueError):
            continue
        frame_centers.append((cy, fr))

    products = []
    n_rows = 0
    skipped = 0
    for sp in spec_pages:
        hp = None
        best = 1e18
        for i, h in enumerate(hw_pages):
            d = abs(h["y"] - sp["y"])
            if d < best:
                best, hp = d, h
        if hp is not None and best > 2500:
            hp = None
        if hp is not None:
            # ★ 2026-10-29：改用带窗口（向下 2400），K03 的「灯带信息」距表头 2090
            #   才进得来；旧的对称 ±1800 会把灯带整类丢掉。
            notes = _parse_notes(_band_page(texts, hp["y"], anchor_x=hp.get("x")), log=log)
        else:
            notes = []

        # ★ 2026-10-29：产品带文字也按带窗口取（旧 ±1600 漏掉表尾的灯带/电力轨道，
        #   导致 ensure_hardware_rows 的 R1 声明解析看不到它们）。
        _prod_texts = [_txt(x) for x in _band_page(
            texts, sp["y"], anchor_x=sp.get("x") or 8500.0)]
        hw_mats = [m for _x, m in (hp or {}).get("materials", [])]
        # 列顺序：优先用五金表头（带 x 坐标），没有表头时退回说明页主材顺序
        materials = hw_mats or list(sp.get("materials") or [])
        codes = list(sp.get("spu_codes") or [])
        colors = list(sp.get("colors") or [])
        if not materials:
            materials = [""]                # 材质列缺失也要出产品身份，不丢图纸

        # 图框：取本带最近的框（仅作图纸归属/预览，不参与明细）
        fr_pick = None
        fbest = 1e18
        for cy, fr in frame_centers:
            d = abs(cy - sp["y"])
            if d < fbest and d <= 2500:
                fbest, fr_pick = d, fr
        # ★ 兼容勾选口径：_frames 是前台勾选/分区过滤后的框。本带一个框都没选中 → 不产产品
        #   （与「勾了哪些图框就只解析哪些」一致），绝不偷偷把未勾选的带也带出来。
        if fr_pick is None:
            skipped += 1
            continue

        for ci, mat in enumerate(materials):
            # 说明页主材与五金表列名对齐（同名优先，否则按列序）
            si = ci
            if mat:
                for j, m in enumerate(sp.get("materials") or []):
                    if _compact(m) == _compact(mat):
                        si = j
                        break
            code = codes[si] if si < len(codes) else ""
            color = colors[si] if si < len(colors) else ""
            rows = []
            for r in (hp or {}).get("rows", []):
                if r["col"] != ci:
                    continue
                rows.append(_row(r["name"], r["code"], r["spec"], mat, "五金"))
            for n in notes:
                rows.append(_row(n["name"], "", n["spec"], "", "辅材"))

            base = sp.get("name") or "产品"
            title = " ".join(x for x in (base, sp.get("spec") or "", mat) if x)
            products.append({
                "outline": None, "thickness_mm": None,
                "drawing_no": code,
                "name": title,
                "material": mat,
                "scale": "",
                "version": sp.get("version") or "",
                "process_route": "",
                "surface_treatment": color,
                "rows": rows, "row_count": len(rows),
                "dims": [],
                "texts": _prod_texts,
                "frame": fr_pick or {},
                "frame_block": str((fr_pick or {}).get("name") or ""),
                "_album_band": round(sp["y"], 1),
                "_album_code": code,
            })
            n_rows += len(rows)

    # ★ 2026-10-21（用户口径）：图框里**没有明细栏**，但每个图框的标题栏都写着
    #   「部件名称」（底板/抽屉/活动层板/柜门/玻璃/岩板/洞洞板…），右下角还有
    #   材质/颜色/nPC每套。逐框收割成部件行，挂到同带的产品下 —— 否则产品下只剩
    #   五金，部件一个都不出。数量只认图上写明的，没写留空（下游按 1 兜底）。
    _harvested = []
    try:
        from backend.cad_frame_parts import harvest_frame_parts, attach_parts_to_band_products
        _harvested = harvest_frame_parts(texts, frames, log)
        _hinfo = attach_parts_to_band_products(products, _harvested, log=log)
        n_rows = sum(int(p.get("row_count") or 0) for p in products)
    except Exception as _h_e:                              # noqa: BLE001
        _hinfo = {"added": 0}
        log.append("[cad] 图框部件收割异常（不影响五金/说明页）：%s: %s"
                   % (type(_h_e).__name__, str(_h_e)[:120]))

    info = {"bands": len(spec_pages), "products": len(products), "rows": n_rows,
            "hw_pages": len(hw_pages), "skipped_bands": skipped,
            "frame_parts": int((_hinfo or {}).get("added") or 0), "notes": [],
            # 内部传递：VLM 读图阶段要用逐框收割结果做「哪条带还缺哪个数量」的规划
            "_harvested": _harvested}
    log.append("[cad] ★ 拼版产品图册：%d 条产品带 / %d 张五金表%s → %d 个产品（带×材质）/ %d 行"
               "（说明页给身份，五金转置表给编码，图框标题栏给部件，图框只作图纸归属）"
               % (info["bands"], info["hw_pages"],
                  ("（未勾选图框的 %d 条带已跳过）" % skipped) if skipped else "",
                  info["products"], n_rows))
    return products, info
