# -*- coding: utf-8 -*-
"""图框级部件收割：无明细栏的图纸，从「每个图框 = 一个部件」的标题栏还原 BOM 行。

★ 为什么需要（2026-10-21，K03 餐边柜实测）
------------------------------------------------
K03 一类拼版图册：明细表只有一张「五金转置表」，挂在图框**外面**；
图框里 **没有明细栏**，但每个图框的标题栏都写着「部件名称」
（底板 / 抽屉 / 活动层板 / 柜门 / 玻璃 / 岩板 / 洞洞板 …），
图框右下角还有该部件的材质/颜色/数量说明：

    洞洞板：1PC/套
    材质：1mm铁板
    颜色：铁质磨砂黑色洞洞板

旧路径只认「明细栏」，这些信息全被当成标题栏噪声丢掉 → 产品下只剩五金，
部件（板件/玻璃/岩板…）一个都没有。本模块把「一框一部件」确定性收回来：

· 标题栏「部件名称」的取值 = 部件名（右侧同行的那个文字）；
· 图内 `nPC/套` 标注 = 数量（一框有且只有一个数量才认，多个 → 留空交给模型/人工）；
· `材质：` / `颜色：` / `岩板型号：` = 物料属性；
· 「三视图 / 结构图」是产品本体的视图，不是部件 → 不产行（但留给 VLM 读数量）。

★ 不造数
------------------------------------------------
· 名称只取标题栏真实写着的；空 → 不出行（留给 VLM 或人工）。
· 数量：图纸写了一个明确值才填；没写 → 留空（下游按 1 件/套兜底，与原口径一致）。
· 材质：只取图上写明的；木作部件没有单独材质时取产品主材（= 该列材质），
  这是「主材」的既有语义，不是编造。
· 自制/外购：有独立图框 = 有部件图 → 木作件判自制；玻璃/岩板/金属/镜类按外购
  （行业惯例整件采购，名称或材质命中即判），绝不把玻璃算成自制板件。
"""

import re

# —— 标题栏 ——
_PART_LABEL = "部件名称"
_SPEC_LABEL = "规格"
_MAT_LABEL = "材料"

# 「三视图 / 结构图」= 产品本体视图，不是可下单的部件
_GENERAL_NAMES = ("三视图", "结构图", "总装图", "装配图", "总图", "组装图",
                  "安装图", "爆炸图", "外观图", "效果图", "示意图", "分解图")

# 数量标注：`洞洞板：1PC/套`、`2PC/套左右对做`、`材质：1mm铁板`（后者不匹配）
_QTY_RE = re.compile(r"(\d{1,2})\s*(?:PCS?|件|套|张|个)\s*/\s*套", re.I)
_MAT_NOTE_RE = re.compile(r"材\s*质\s*[:：]\s*([^\n\r；;]+)")
_COLOR_NOTE_RE = re.compile(r"颜\s*色\s*[:：]\s*([^\n\r；;]+)")
_ROCK_SPEC_RE = re.compile(r"(岩板型号|玻璃型号|规格)\s*[:：]\s*([^\n\r；;]+)")

# 外购特征：玻璃 / 岩板 / 金属 / 镜 / 石材（整件采购，不拆原材料）
_BUY_WORDS = ("玻璃", "岩板", "金属", "镜", "不锈钢", "岩", "石", "铁", "铝", "钢")


def _xy(t):
    pos = t.get("pos") or []
    if len(pos) != 2 or pos[0] is None or pos[1] is None:
        return None
    return float(pos[0]), float(pos[1])


def _txt(t):
    return str(t.get("text") or "").strip()


def _compact(s):
    return re.sub(r"[\s\r\n\t]+", "", str(s or ""))


def _inside(t, fr):
    p = _xy(t)
    if p is None or not fr:
        return False
    return (float(fr["x0"]) <= p[0] <= float(fr["x1"])
            and float(fr["y0"]) <= p[1] <= float(fr["y1"]))


def _label_pos(ins, label):
    for t in ins:
        if _compact(_txt(t)) == label:
            return _xy(t)
    return None


def _title_value(ins, label):
    """标题栏「标签 → 同行右侧的第一个取值」。"""
    lab = None
    for t in ins:
        if _compact(_txt(t)) == label:
            lab = t
            break
    if lab is None:
        return ""
    lx, ly = _xy(lab)
    best = None
    for t in ins:
        p = _xy(t)
        s = _txt(t)
        if p is None or not s or _compact(s) == label:
            continue
        if p[0] > lx + 20 and abs(p[1] - ly) <= 30:
            if best is None or p[0] < _xy(best)[0]:
                best = t
    return _txt(best) if best is not None else ""


# 视图旁「名称」兜底时要排除的标题栏/说明区用词（不是部件名）
_NOT_A_NAME = {
    "技术要求", "产品结构", "修改记录", "序号", "变更人", "日期", "版次", "比例",
    "材料", "规格", "单位", "数量", "备注", "说明", "注", "注意", "装配", "安装",
    "主视", "俯视", "侧视", "左视", "右视", "后视", "前视", "剖视", "局部放大",
    "大样图", "示意图", "明细表", "标题栏", "公司", "家居有限公司", "装订线",
}


def _name_from_view(ins, label_x, x0=None):
    """标题栏「部件名称」为空时，从**图面区**（标题栏左侧）取唯一的短中文名。

    实测 K03 的 46/48 号图框：标题栏部件名空着，但视图旁写着「大抽屉」。
    只认「唯一一个」2~8 字的纯中文短词 —— 出现两个候选（左门/右门、大/小抽屉）就
    说不清，返回空交给 VLM/人工，绝不瞎猜。技术要求/修改记录等标题栏文字按 x 排除；
    图框最左边的「装订线」按 x0 排除。
    """
    cands = []
    _lo = float(x0) + 500.0 if x0 is not None else None
    for t in ins or []:
        p = _xy(t)
        s = _compact(_txt(t))
        if p is None or not s or p[0] >= float(label_x) - 1200:
            continue
        if _lo is not None and p[0] < _lo:
            continue
        if not (2 <= len(s) <= 8) or not all("\u4e00" <= ch <= "\u9fff" for ch in s):
            continue
        if s in _NOT_A_NAME:
            continue
        if s not in cands:
            cands.append(s)
    return cands[0] if len(cands) == 1 else ""


def _notes_of(ins):
    """帧内说明性文字（材质/颜色/数量/岩板型号）—— 只取含这些关键词的短句。"""
    out = []
    for t in ins:
        s = _txt(t)
        if not s:
            continue
        if ("材质" in s or "颜色" in s or "岩板型号" in s or "玻璃型号" in s
                or _QTY_RE.search(s)):
            out.append(s)
    return out


def _qty_of(ins, name):
    """数量：优先「名称：nPC/套」，其次帧内唯一的独立数量标注。

    多个不同数量（同一框里既是 1PC 又是 2PC，通常是两种门/两个视图）= 说不清，
    返回 None 交给模型/人工 —— 宁缺不错。"""
    vals = []
    for t in ins:
        s = _txt(t)
        for m in _QTY_RE.finditer(s):
            vals.append(int(m.group(1)))
    if not vals:
        return None
    uniq = sorted(set(vals))
    if len(uniq) == 1:
        return uniq[0]
    # 名称旁的数量优先（`玻璃：2PC/套`）
    for t in ins:
        s = _txt(t)
        if name and name in s:
            m = _QTY_RE.search(s)
            if m:
                return int(m.group(1))
    return None


def _is_general(name):
    return _compact(name) in {_compact(x) for x in _GENERAL_NAMES}


def _is_buy(name, material):
    blob = "%s %s" % (name or "", material or "")
    return any(w in blob for w in _BUY_WORDS)


def harvest_frame_parts(texts, frames, log=None):
    """逐图框 → 部件身份。[{index, frame, name, kind, qty, material, color, spec, notes}]"""
    log = log if log is not None else []
    out = []
    for i, fr in enumerate(frames or []):
        ins = [t for t in (texts or []) if _inside(t, fr)]
        name = _title_value(ins, _PART_LABEL)
        if not name:
            _lp = _label_pos(ins, _PART_LABEL)
            if _lp is not None:
                try:
                    name = _name_from_view(ins, _lp[0], x0=fr.get("x0"))
                except (TypeError, ValueError):
                    name = ""
        notes = _notes_of(ins)
        material = ""
        color = ""
        spec = _title_value(ins, _SPEC_LABEL)
        for s in notes:
            m = _MAT_NOTE_RE.search(s)
            if m and not material:
                material = m.group(1).strip()
            m = _COLOR_NOTE_RE.search(s)
            if m and not color:
                color = m.group(1).strip()
            m = _ROCK_SPEC_RE.search(s)
            if m and not spec:
                spec = m.group(2).strip().rstrip("；; ")
        if not material:
            material = _title_value(ins, _MAT_LABEL)
            if material == "*":
                material = ""
        if not name:
            kind = "unnamed"
        elif _is_general(name):
            kind = "general"
        else:
            kind = "part"
        out.append({"index": i, "frame": fr, "name": name, "kind": kind,
                    "qty": _qty_of(ins, name) if kind == "part" else None,
                    "material": material, "color": color, "spec": spec,
                    "notes": notes})
    n_part = sum(1 for r in out if r["kind"] == "part")
    n_gen = sum(1 for r in out if r["kind"] == "general")
    if log is not None:
        log.append("[cad] 图框部件收割：%d 个图框 → %d 个部件 / %d 张产品视图（三视图/结构图）"
                   " / %d 个未命名（明细栏缺失，名称取自标题栏「部件名称」）"
                   % (len(out), n_part, n_gen,
                      sum(1 for r in out if r["kind"] == "unnamed")))
    return out


def _norm(s):
    return _compact(s).lower()


def _same_part(a, b):
    """只认**规范化后完全相同**的部件名。

    不做「包含即同一」：实测两个方向都会误合并 ——
      · 「玻璃」被「玻璃移门」吞掉（短名包含）；
      · 「大抽屉」被五金行「大抽屉滑轨」吞掉（长名包含）。
    宁可留两行让人一眼看出，也不要把不同部件合并成一行。
    """
    x, y = _norm(a), _norm(b)
    return bool(x) and x == y


def _band_of(cy, bands, band_tol=1900.0):
    """图框中心 → 最近的说明页带。

    图框行与说明页行之间有一个固定错位（K03 实测 1117 或 1472），而相邻带间距
    ≥3833 —— 所以「就近」是唯一稳的判定。旧的 2600 容差会把相邻带的图框吸进来
    （实测 1500 上柜同时收了 900 上柜的洞洞板/玻璃），必须改就近。
    """
    if not bands:
        return None
    best = min(bands, key=lambda b: abs(float(b) - cy))
    return best if abs(float(best) - cy) <= band_tol else None


def attach_parts_to_band_products(products, harvested, band_tol=1900.0, log=None):
    """把图框部件行挂到「带」上的每个产品（一列材质一个 SKU）。

    products 必须是 cad_album 产出的（带 `_album_band` = 说明页 y）。
    同一带的所有材质列共享同一批图框 → 每个 SKU 各挂一份，材质取该列主材。
    已有同名行（五金表/辅材说明里的玻璃、岩板…）不重复添加，只补空数量。
    """
    log = log if log is not None else []
    added = 0
    touched = 0
    by_band = {}
    for p in products or []:
        if p.get("_album_band") is None:
            continue
        by_band.setdefault(round(float(p["_album_band"]), 1), []).append(p)
    # 图框 → 带（就近唯一归属）；同带同名只留信息最全的一条
    per_band = {}
    for h in harvested or []:
        if h.get("kind") != "part" or not h.get("name"):
            continue
        fr = h.get("frame") or {}
        cy = (float(fr.get("y0", 0)) + float(fr.get("y1", 0))) / 2.0
        b = _band_of(cy, list(by_band.keys()), band_tol)
        if b is None:
            continue
        bucket = per_band.setdefault(b, [])
        old = next((x for x in bucket if _same_part(h["name"], x["name"])), None)
        if old is None:
            bucket.append(dict(h))
        else:
            for k in ("qty", "material", "color", "spec"):
                if not old.get(k) and h.get(k):
                    old[k] = h[k]
    for band_y, prods in by_band.items():
        parts = per_band.get(band_y) or []
        if not parts:
            continue
        for prod in prods:
            rows = prod.setdefault("rows", [])
            prod_mat = str(prod.get("material") or "").strip()
            for h in parts:
                hit = None
                for r in rows:
                    if _same_part(h["name"], r.get("name") or ""):
                        hit = r
                        break
                if hit is not None:
                    if h.get("qty") and not str(hit.get("qty") or "").strip():
                        hit["qty"] = h["qty"]
                    if h.get("material") and not str(hit.get("material") or "").strip():
                        hit["material"] = h["material"]
                    continue
                buy = _is_buy(h["name"], h.get("material") or "")
                rows.append({
                    "block_name": "", "count": 1, "_src": "frame",
                    "name": h["name"],
                    "code": "",
                    "material": h.get("material") or ("" if buy else prod_mat),
                    "spec": h.get("spec") or "",
                    "unit": "",
                    "remark": (h.get("color") or ""),
                    "edge": "", "edge_code": "", "grain": "", "hardware": "",
                    "weight": "",
                    "qty": h.get("qty") or "",
                    "category": "外购件" if buy else "板件",
                    "make_type": "外购" if buy else "自制",
                    "_frame_index": h["index"],
                    "_band_y": band_y,
                })
                added += 1
            prod["row_count"] = len(rows)
            touched += 1
    if log is not None and (added or touched):
        log.append("[cad] ★ 图框结构：%d 条产品带 → 补入 %d 行部件"
                   "（板件=自制/按列主材，玻璃·岩板·金属=外购；数量只认图上写明的）"
                   % (len(by_band), added))
    return {"bands": len(by_band), "added": added, "products": touched}
