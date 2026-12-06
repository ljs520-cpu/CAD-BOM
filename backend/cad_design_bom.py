# -*- coding: utf-8 -*-
"""设计施工图 → BOM 候选行（方法层 A/B 阶段，可复用纯函数）。

## 为什么需要这个模块（和 cad_text.extract_text_bom 的分工）

`cad_text.extract_text_bom` 走的是**表格路径**：把全图 TEXT 按 y 聚类成行、
按 x 间隙拆列、按 code 列分割 —— 它的前提是"图纸上画了一张表"。
亚振无锡这份**设计施工图**没有表：`TABLE/ACAD_TABLE=0`、带属性 INSERT=0，
14 个 `2026新图框1` 是图框实例，模型空间包含 TEXT 和 MTEXT 柜体布置标注
（"顶封板折到后口到底""A208亮漆柜体""碗碟篮客供"）。
表格路径在它上面跑出 `rows=[]`，**召回率 0%** —— 不是链路卡住，是判据用错了。

本模块是**标注路径**：不假设表格结构，直接从散落文字里按词表认部件/五金，
将“无背板”保存为约束、将客供保存为供货责任，用规格模式剥掉 φ8×32 再找计数词。
产出的是**候选行**（`_src="design_text"`），每行都带来源坐标与待确认项。

## 不臆造（这是本模块的第一原则）

图纸没写的字段一律留 None，并写进 `_pending`：
  · 没有计数词 → qty=None（绝不按"图上出现 1 次"当数量 1）
  · 没有尺寸关联 → 长宽厚留空（尺寸链在 cad_dim_chain 里单独算，不在此硬塞）
  · 命中断言词但语境否定 → 直接不出行，而不是出 0 行
"""
import hashlib
import json
import re

from common.panel_roles import (ROLE_VIEW_RULE, classify_role, pick_lwh,
                                spec_text)
from common.drawing_views import canonical_view, projection_axes_used_by_role

# ── 词表 ──────────────────────────────────────────────────────────────────
# 部件/构件（图纸明文标注的板式家具部件）。顺序敏感：先长后短，避免"顶封板"被
# "封板"先命中 —— 下面 pick_part 按列表顺序首个命中即停，长词必须排在短词前面。
PART_WORDS = (
    "见光板辅板", "顶封板", "固定封板", "安装辅助条",
    "见光板", "层板", "顶板", "底板", "旁板", "封板", "门板", "挡板", "背板",
    "侧板", "踢脚线", "台面", "柜体", "抽屉",
)

# 五金/外购件。客供/甲供不排除（仍记行），但在备注标"非我方供货"。
HW_WORDS = (
    "碗碟篮", "锅具篮", "调味拉篮", "高升拉篮", "拉篮", "铰链", "拉手", "滑轨",
    "反弹器", "快装层板连接件", "偏心连接件", "预埋件", "连接件公件", "连接件母件",
    "螺丝", "螺栓",
)

# 材质声明词：图纸明写的板材/油漆/木皮牌号，进 material 字段。
MAT_TOKENS = (
    "AZ08", "Z-105", "雅灰白", "哑光白", "桃花芯", "艳阳花木皮", "多层板",
    "高密度板", "实木多层", "金属", "古铜色", "古桐色", "油性漆", "混油", "免漆",
    "艺术玻璃",
)

# 孔位/工艺标注（属工序信息，不进 BOM 数量）。
CRAFT_RE = re.compile(r"(背开|沉孔|通孔|开孔|封边|铣型|排钻|开料|磨边|抛光|切管|弯曲|焊接|喷涂|拉丝|车削)")

# 图纸明确计数词：*2 / ×3 / 2件 / 3只 …
QTY_RE = re.compile(r"(?:[×x*]\s*(\d+)\s*(?:件|个|只|根|块|张|套)?|(\d+)\s*(?:件|个|只|根|块|张|套))")

# 规格/孔径语境：φ8*32、φ13×4、10*12 —— 这些数字是尺寸，不是件数。
SPEC_NOISE_RE = re.compile(r"[φΦØ]?\s*\d+(?:\.\d+)?(?:\s*[×xX*]\s*\d+(?:\.\d+)?)+")

# 否定/非物料语境：命中则不出行（"无背板"不能变成一条背板 BOM）。
#   客供/甲供保留并记录供货责任；据打样单独记录为饰面确认要求。
# ★ 2026-11-17 修（只锚开头导致漏判）：旧模式带 `^`，只有"无背板"出现在**句首**才生效；
#   实测标注常写成"柜体无背板""上部不装封板"，否定在句中 → 不命中 → "背板"照样出行。
#   去掉 `^` 后要求否定词与部件词紧邻，所以"免漆背板"（免+漆）不会被误判。
NEG_RE = re.compile(r"(无|不要|不装|去除|取消|免)(背板|封板|门板|拉手)")

# 客供/甲供标记（不排除，只标记）
EXTERNAL_RE = re.compile(r"(客供|甲供|业主自购|甲方自购)")
APPROVAL_RE = re.compile(r"(?:根据|据)?打样(?:色板)?")

# Protect material names before looking for short part nouns (多层板 ≠ 层板).
_MATERIAL_WORDS = ("实木多层板", "高密度板", "中密度板", "多层板", "密度板",
                   "刨花板", "饰面板", "胶合板", "颗粒板", "人造板")
_MATERIAL_LABEL_RE = re.compile(r"^(?:材质|材料|基材|油漆颜色|面料|光泽度)\s*[:：]")


def annotation_key(row):
    """Observation identity, never a material/SKU identity.

    Coincident copies on different layers may collapse, spatially separate labels
    in the same view must survive. Instance paths distinguish mirrored/array parts.
    """
    pos = row.get("pos")
    evidence = row.get("source_evidence") or []
    if pos is None and evidence:
        pos = evidence[0].get("position")
    position = tuple(round(float(v), 4) for v in pos[:2]) if pos else None
    return (str(row.get("name") or "").strip(),
            re.sub(r"\s+", "", str(row.get("remark") or "")),
            str(row.get("view") or ""), row.get("layout") or "Model",
            json.dumps(row.get("block_path") or (evidence[0].get("block_path") if evidence else []) or [],
                       sort_keys=True, ensure_ascii=False),
            position,
            tuple((evidence[0].get("text_span") or []) if evidence else []),
            (evidence[0].get("source_sha256") or evidence[0].get("source_file")) if evidence else None)


def _claims(text):
    """All nonoverlapping nouns with local negation; no implicit piece counts."""
    masked = text
    for word in _MATERIAL_WORDS:
        masked = masked.replace(word, " " * len(word))
    if _MATERIAL_LABEL_RE.match(masked):
        return []
    words = [(w, "五金/外购", w) for w in HW_WORDS]
    words += [(w, "部件", w) for w in PART_WORDS]
    words += [("门把手", "五金/外购", "拉手"), ("顶底板", "部件", "顶底板")]
    words += [("偏心连接件预埋件", "五金/外购", "偏心连接件预埋件")]
    matches = []
    for word, category, name in sorted(words, key=lambda item: len(item[0]), reverse=True):
        for m in re.finditer(re.escape(word), masked):
            if any(m.start() < end and m.end() > start for start, end, *_ in matches):
                continue
            if word == "柜体" and NEG_RE.search(text):
                continue  # "柜体无背板" is a scoped constraint, not a new cabinet.
            if word in ("顶板", "底板") and text[m.end():].startswith("开孔"):
                continue
            prefix = text[max(0, m.start()-4):m.start()]
            negative = bool(re.search(r"(?:无|不要|不装|去除|取消|免)$", prefix))
            matches.append((m.start(), m.end(), name, category, negative))
    claims = []
    for match in sorted(matches):
        start, end, name, *_ = match
        if any(previous[2] == name and not re.search(r"[，,；;＋+、\n]", text[previous[1]:start])
               for previous in claims):
            continue  # “柜体：AZ08免漆柜体” describes one subject twice.
        claims.append(match)
    return claims

# 明文规格：φ8*32 这类孔径/规格串
SPEC_RE = re.compile(r"(?:φ|Φ|Ø)\s*\d+(?:\.\d+)?\s*[*×x]\s*\d+|(?<![\d.])\d+\s*MM\s*底板", re.I)

# 视图/产品标题（判断这条标注属于哪张图）
VIEW_RE = re.compile(
    r"(厨房[ABC]?\s*(立面图|平面图|侧剖图)|0[1-9][A-E]\s*立面|[A-E]\s*侧剖图"
    r"|厨房橱柜|厨房地柜平面图|厨房吊柜平面图)")

# 复合词误命中要挡掉的两处（"层板连接件"不是层板，"底板开孔"不是底板）：
#   这两条是实测踩出来的，不是理论推导 —— 亚振图上"快装层板连接件"会被"层板"命中。
_PART_FALSE_HIT = (("层板", "连接件"), ("底板", "底板开孔"))


# ── 文本清洗 ──────────────────────────────────────────────────────────────
_MC_MAP = {"c": "Ø", "C": "Ø", "d": "°", "D": "°", "p": "±", "P": "±"}


def clean_text(s):
    """洗掉 DXF/MTEXT 控制码，返回人可读的纯文本。

    四类脏东西（都是真实图纸里见过的）：
      \\U+4E2D  Unicode 转义 → 还原成字
      %%C %%D %%P   AutoCAD 符号转义 → Ø / ° / ±
      \\fSimSun|b1; \\C1; \\W1;   MTEXT 格式码 → 整段删
      \\P   MTEXT 换行 → 空格
    """
    if not s:
        return ""
    s = str(s)
    s = re.sub(r"\\U\+([0-9A-Fa-f]{4})", lambda m: chr(int(m.group(1), 16)), s)
    s = re.sub(r"%%([cCdDpP])", lambda m: _MC_MAP.get(m.group(1), ""), s)
    s = re.sub(r"\\[A-Za-z][^;]*;", "", s)      # \fSimSun|b1; \C1; \W1; …
    s = s.replace("\\P", " ")
    s = s.replace("{", "").replace("}", "")
    s = s.replace("\n", " ").replace("\r", " ")
    return re.sub(r"\s+", " ", s).strip()


# ── 单条标注的三个抽取 ───────────────────────────────────────────────────
def qty_from_text(t):
    """图纸明写的件数。返回 (qty, 依据文案)；没有计数词返回 (None, 说明)。

    **先剥规格再找计数**：`φ8*32` 里的 8 和 32 会被 *N 模式误读成 8 件，
    全图 157 处 Φ 规格就会凭空造出上百件"数量"。
    """
    t = SPEC_NOISE_RE.sub(" ", str(t or ""))
    m = QTY_RE.search(t)
    if m:
        return int(m.group(1) or m.group(2)), "标注计数：" + m.group(0)
    return None, "图纸未标注数量"


def spec_from_text(t):
    """明文规格（孔径串 / `8MM底板` 这种），没有返回 None。"""
    m = SPEC_RE.search(str(t or ""))
    return m.group(0) if m else None


def mat_from_text(t):
    """命中的材质声明词列表（可能多个：`AZ08亮漆柜体` → AZ08）。

    ★ 2026-11-17 修（长短词互相吞）：MAT_TOKENS 里 "实木多层" 与 "多层板" 互相包含，
    旧实现按列表顺序 `k in t` 逐个判，`实木多层板` 会同时命中两个 →
    material 写成「多层板 / 实木多层」，同一个牌号被记两遍，去重后计价仍按两条算。
    改为**长词优先**：命中过的区间不再允许短词重复命中。
    """
    t = str(t or "")
    if not t:
        return []
    hits = []
    for k in sorted(MAT_TOKENS, key=len, reverse=True):
        if k in t:
            hits.append(k)
            t = t.replace(k, " ")        # 抹掉已命中的长词，短词不再重复命中
    return sorted(hits, key=lambda x: MAT_TOKENS.index(x))


def craft_from_text(t):
    """命中的工艺词，去重排序。"""
    if not t:
        return []
    return sorted(set(CRAFT_RE.findall(str(t))))


def pick_part(t):
    """返回命中的部件名；命中否定语境或复合词误命中时返回 None。"""
    t = str(t or "")
    if NEG_RE.search(t):
        return None
    for _, _, name, category, negative in _claims(t):
        if category == "部件" and not negative:
            return name
    return None


def _role_of(name):
    """构件名 → 规范角色（01–07 / 中侧板 / 顶封板…）；认不出返回空串。"""
    role = classify_role(name)
    return "" if role == "other" else role


def pick_hardware(t):
    """返回命中的五金名；客供/甲供**不排除**（只标记），但图纸明说"无/不装"的不出行。

    ★ 2026-11-17 修（规则自相矛盾）：旧实现注释写"五金不受否定语境约束"，直接跳过
    NEG_RE —— 而 NEG_RE 里恰恰列了"拉手"。"无拉手"于是照样出一条拉手行，
    等于程序自己否定自己。否定的适用范围是"图纸明说不要的项"，与"客供/甲供"
    （图上要、但我方不供）是两件事，不能一起放过。
    """
    t = str(t or "")
    if NEG_RE.search(t):
        return None
    for _, _, name, category, negative in _claims(t):
        if category == "五金/外购" and not negative:
            return name
    return None


# ── 视图归属 ──────────────────────────────────────────────────────────────
def view_of_point(x, y, frames=None, texts=None):
    """这条标注属于哪张图。

    归属顺序（实测决定，不是拍脑袋）：
      ① 点落最小包含图框（复用 cad_dim_chain.frame_of_point：亚振 14 个框互相重叠，
         取最近中心会分错框）；
      ② 在**该框范围内**找最近的视图标题（"厨房A立面图""A 侧剖图"…）——
         这是用户真正看得懂的定位；
      ③ 框内没有视图标题才退回框自己的 title；
      ④ 最后才用块名 —— 亚振 14 个框块名全是 `2026新图框1`，拿它当归属等于没归属
         （实测第一版就掉进这个坑：33 行 view 全写 "2026新图框1"）。
    """
    fr = None
    if frames:
        try:
            from .cad_dim_chain import frame_of_point
            fr = frame_of_point(x, y, frames)
        except Exception:                                   # noqa: BLE001
            fr = None
    # ② 框内最近的视图标题
    if fr is not None and texts:
        x0 = float(fr.get("x0")); x1 = float(fr.get("x1"))
        y0 = float(fr.get("y0")); y1 = float(fr.get("y1"))
        lo_x, hi_x = min(x0, x1), max(x0, x1)
        lo_y, hi_y = min(y0, y1), max(y0, y1)
        best, bd = None, None
        for t in texts:
            txt = str(t.get("text") or "")
            if not canonical_view(txt):
                continue
            pos = t.get("pos") or (None, None)
            if pos[0] is None or pos[1] is None:
                continue
            px, py = float(pos[0]), float(pos[1])
            if not (lo_x <= px <= hi_x and lo_y <= py <= hi_y):
                continue                                    # 必须落在同一框内
            d = (x - px) ** 2 + (y - py) ** 2
            if bd is None or d < bd:
                bd, best = d, clean_text(txt)
        if best:
            return best
    # ③ 框自身标题（非块名才算）
    if fr is not None:
        title = str(fr.get("title") or "").strip()
        if title and "图框" not in title:
            return title
    # ④ 全局最近的视图标题 —— **只在不分框时用**。
    #    分框时跨框借标题是错的：实测会把这框的"底板"记到隔壁框的"厨房A立面图"上，
    #    等于给行贴了一个假的归属。有框但框内没有标题，就老老实实写块名。
    if not frames:
        best, bd = None, None
        for t in (texts or []):
            if not canonical_view(str(t.get("text") or "")):
                continue
            pos = t.get("pos") or (None, None)
            if pos[0] is None:
                continue
            d = (x - float(pos[0])) ** 2 + (y - float(pos[1])) ** 2
            if bd is None or d < bd:
                bd, best = d, clean_text(str(t.get("text") or ""))
        if best:
            return best
    if fr is not None:
        idx = fr.get("idx")
        nm = str(fr.get("name") or "").strip()
        return "图框#%s %s" % (idx, nm) if idx is not None else (nm or "图框")
    return "未归属视图"


# ── 主函数 ────────────────────────────────────────────────────────────────
def _mk_row(name, category, text, x, y, layer, view):
    qty, qsrc = qty_from_text(text)
    mats = mat_from_text(text)
    crafts = craft_from_text(text)
    ext = EXTERNAL_RE.search(text)
    pending = []
    if qty is None:
        pending.append(qsrc)
    pending.append("尺寸未关联（长宽厚留空，尺寸链见 dim_chains）")
    if ext:
        pending.append("非我方供货：%s" % ext.group(0))
    approval = APPROVAL_RE.search(text)
    if approval:
        pending.append("颜色/饰面需打样确认")
    return {
        # 字段名与 cad_text 的 BOM 行对齐，下游可直接混用
        "code": None,
        "name": name,
        # ★ 2026-11-17 修（category 从未写入）：本函数接收了 category 参数却没用它，
        #   62 行候选行的 category 全是 None → 下游无法区分板件行与五金行，
        #   五金的「外购」属性只能靠「无图号=外购」兜底，而那条规则会把板件也翻成外购。
        "category": category,
        "spec": spec_from_text(text),
        "qty": qty,
        "material": " / ".join(mats) if mats else None,
        "remark": text[:120],
        "process": " / ".join(crafts) if crafts else None,
        "view": view,
        "source": ("文字标注[%.0f,%.0f] %s" % (x, y, layer or "")).strip(),
        "pos": [x, y],
        "source_type": "图纸明示-文字标注",
        "_src": "design_text",          # 标记来源路径，便于下游区分表格行/标注行
        "_seq": 0,
        "_pending": pending,
        "supply_owner": "客户/甲方" if ext else None,
        "finish_approval": "打样确认" if approval else None,
        "part_role": _role_of(name),
        "spec_source": "verbatim" if spec_from_text(text) else "",
    }


def extract_design_bom(prepared, frames=None, log=None):
    """从散落文字标注提取 BOM 候选行。

    prepared 只需要 `texts`（每条含 text/pos/layer）；frames 可选（图框字典列表）。
    返回 (rows, meta)。meta 里带计数与视图清单，便于核对召回。

    按原文、名称、位置、视图、布局和块实例识别标注；重合图层副本合并来源证据，
    同视图不同位置的同名板件分别保留。标注身份不等于生产物料身份。
    """
    texts = (prepared or {}).get("texts") or []
    # 2026-11-26 性能：view_of_point 原本是「每条标注 × 每条文字」全量重扫，
    #   5MB 图纸实测退化成 O(n²)——1214 条标注 × 1214 条文字 × 31 个别名 ≈ 325 万次匹配。
    #   归属只认视图标题（立面/平面/侧视…），而标题只取决于文字本身：先筛一遍（通常剩几十条），
    #   标注归位就只在这些候选里找。语义不变：筛进来的就是原实现会认的那些文字。
    title_texts = [
        {"text": str(t.get("text") or ""), "pos": t.get("pos")}
        for t in texts
        if (t.get("pos") or (None, None))[0] is not None
        and canonical_view(str(t.get("text") or ""))
    ]
    rows, seen, skipped_neg = [], {}, 0
    constraints, declarations = [], []
    views = []
    for t in texts:
        raw = str(t.get("text") or "")
        txt = clean_text(raw)
        if not txt:
            continue
        if t.get("text_role") == "titleblock_template" and not (
                re.search(r"\d", txt) or mat_from_text(txt) or CRAFT_RE.search(txt)):
            continue  # Empty template labels such as “铰链” are not filled BOM facts.
        if VIEW_RE.search(txt):
            views.append(txt)
        pos = t.get("pos") or (None, None)
        if pos[0] is None or pos[1] is None:
            continue                                   # 无坐标 → 无法归属视图，不臆造
        x, y = float(pos[0]), float(pos[1])
        view = view_of_point(x, y, frames=frames, texts=title_texts)
        evidence = {key: t[key] for key in (
            "handle", "layout", "block_path", "source_file", "source_sha256", "transform") if key in t}
        evidence.update(position=[x, y], raw_text=raw, text=txt, view=view)
        claims = _claims(txt)
        if not claims and mat_from_text(txt):
            declarations.append({"text": txt, "materials": mat_from_text(txt),
                                 "scope": None, "state": "unresolved",
                                 "source_evidence": [evidence]})
        for ci, (start, end, name, category, negative) in enumerate(claims):
            claim_evidence = {**evidence, "text_span": [start, end], "text_span_basis": "normalized_text"}
            if negative:
                skipped_neg += 1
                constraints.append({"subject": name, "present": False, "scope": None,
                                    "state": "unresolved", "source_evidence": [claim_evidence]})
                continue
            # Quantity belongs to this clause/noun, not the first number in the
            # entire multi-item annotation. A trailing supply note may cover both.
            stop = claims[ci+1][0] if ci+1 < len(claims) else len(txt)
            semantic_text = txt if len(claims) == 1 else txt[start:stop]
            row = _mk_row(name, category, semantic_text, x, y, str(t.get("layer") or ""), view)
            row["remark"] = txt
            if len(claims) > 1 and EXTERNAL_RE.search(txt) and not EXTERNAL_RE.search(semantic_text):
                row["_pending"].append("联合标注的供货责任作用范围需确认")
            local = re.split(r"[，,；;＋+]", txt[end:stop], maxsplit=1)[0]
            row["qty"], why = qty_from_text(txt[start:end] + local)
            row["_pending"] = [p for p in row["_pending"] if p != "图纸未标注数量"]
            if row["qty"] is None:
                row["_pending"].insert(0, why)
            row["layout"] = t.get("layout") or "Model"
            row["block_path"] = t.get("block_path") or []
            row["source_evidence"] = [claim_evidence]
            role = re.search(r"(左|右|中)旁板", txt[start-1 if start else 0:end])
            row["part_role"] = role.group(0) if role else name
            row["field_evidence"] = {
                "name": {"state": "extracted", "value": name, "sources": [claim_evidence]},
                "qty": {"state": "extracted" if row["qty"] is not None else "unresolved",
                        "value": row["qty"], "sources": [claim_evidence]},
            }
            for field in ("material", "spec", "supply_owner", "finish_approval"):
                row["field_evidence"][field] = {
                    "state": "extracted" if row.get(field) else "unresolved",
                    "value": row.get(field), "sources": [claim_evidence]}
            thick = re.search(r"(?<![\d.])(\d+(?:\.\d+)?)\s*MM\s*底板", semantic_text, re.I)
            if thick:
                row["thickness_mm"] = float(thick[1])
                row["field_evidence"]["thickness_mm"] = {"state": "extracted",
                    "value": row["thickness_mm"], "unit": "mm", "sources": [claim_evidence]}
            if name == "顶底板":
                row["_pending"].append("联合角色顶底板：件数及适用实例需核定")
            key = annotation_key(row)
            if key in seen:
                previous = seen[key]
                if claim_evidence not in previous["source_evidence"]:
                    previous["source_evidence"].append(claim_evidence)
                continue
            row["candidate_id"] = "annotation-" + hashlib.sha256(
                json.dumps(key, ensure_ascii=True).encode("utf8")).hexdigest()[:24]
            seen[key] = row
            rows.append(row)
    # ★ 2026-11-20：三视图同一构件去重（同柜体+同角色+同规格只留一行，数量取 max）。
    #   必须在 `_pair_gongmu_rows` 之前做：否则公母配对会拿重复行互相配，越配越多。
    n_merged = merge_cross_view_duplicates(rows)
    # ★ 2026-11-19（用户口径「之后产生的数据都得标记好从那里输出的日志」）：
    #   设计图标注行的产出溯源（通道=设计图标注 / 模块 / 函数 / 词表规则），随行落库。
    try:
        from business_logic import biz_row_origin as _RO
        for _r in rows:
            _RO.tag(_r, "design_text", "backend.cad_design_bom",
                    "extract_design_bom",
                    rule=str(_r.get("category") or "词表命中"),
                    detail=str(_r.get("remark") or "")[:60])
    except Exception:                                # noqa: BLE001
        pass
    for i, r in enumerate(rows, 1):
        r["_seq"] = i
    _pair_gongmu_rows(rows)
    meta = {"n_text": len(texts), "n_row": len(rows), "n_merged": n_merged,
            "n_skipped_neg": skipped_neg, "views": views,
            "constraints": constraints, "material_declarations": declarations,
            "rule": "词表命中→候选行；否定语境不出行；无计数词则数量留空；跨视图同件去重"}
    if log:
        try:
            log("%d 条文字 → %d 条设计标注候选行（否定语境跳过 %d，跨视图合并 %d）"
                % (len(texts), len(rows), skipped_neg, n_merged))
        except Exception:                                   # noqa: BLE001
            pass
    return rows, meta


# 公件/母件配对只给待审核推导值；是否1:1配套必须核对对应工艺/产品。
_GONGMU_RE = re.compile(r"(公件|母件)")
_PREFIX_STRIP_RE = re.compile(r"(公件|母件|公|母|部件|件|\s)+$")


# 视图关键词（只用于拆「柜体身份」，与 drawing_views 的别名表互补）
_VIEW_KIND_RE = re.compile(
    r"(立面|正视|主视|前视|侧视|侧立面|侧剖|竖剖|俯视|顶视|平面|横剖)", re.I)


def _cabinet_token(view):
    """视图名 → 柜体身份（"厨房A立面图" / "厨房A平面图" 都归 "厨房A"）。

    没有视图关键词的视图名（如 "图框#3 2026新图框1"）返回整串：跨图框无法
    证明是同一柜体，宁可不合并。
    """
    v = re.sub(r"\s+", "", str(view or ""))
    m = _VIEW_KIND_RE.search(v)
    return v[:m.start()] if m else v


# 跨视图合并时的补全字段：被合并行有值而保留行缺失时回填（材料费/供货责任不能因
# 「立面写了多层板、平面没写材质」就丢掉）。口径来源：2026-11-20 审查缺陷 —— 立面
# 「顶板 多层板」(无数量) 与 平面「顶板 ×2」(无材质) 合并时，旧实现丢了材质/客供/打样
# 标记，材料费按 0 计，source_evidence 却照常合并，口径自相矛盾。
_MERGE_FILL_FIELDS = (
    "material", "process", "code", "supply_owner", "finish_approval", "thickness_mm"
)
# 冲突字段：两边都写且不同时写进 _pending 交人工确认；(字段名, 中文标签)。
_MERGE_CONFLICT_FIELDS = (("material", "材质"), ("supply_owner", "供货责任"))
_SPEC_SEPS = "*x×X*/／"


def _spec_match_key(spec):
    """跨视图去重的规格匹配键。

    口径来源：2026-11-20 审查缺陷 + 亚振无锡项目实测落库数据取证（只读探针）：
      · 实木多层贴面、右旁板写成 `539×680×18` 与 `680×539×18`（长宽颠倒）；
      · 踢脚线写成 `2350×100×10` 与 `2350x100x10`（乘号写法不同）。
    旧键逐字比较（去空格 + upper）合不上 → 同一块板在不同视图各留一行，
    材料费、用量、毛重全部翻倍。现在：
      · 纯尺寸串（数字 + 只含乘号的非数字部分）归一为「排序后的维度多重集」，
        长宽颠倒、乘号写法不同都算同一规格；合并时另提一条待确认告警。
      · 非纯尺寸串（如 `0.8*18暖白`、`18mm`、带颜色/名称的规格）不放宽，
        仍按去空格后逐字大写比较 —— 语义不同的字符不能被排序掩盖。
    """
    s = re.sub(r"\s+", "", str(spec or ""))
    if not s:
        return ""
    nums = re.findall(r"\d+(?:\.\d+)?", s)
    rest = re.sub(r"\d+(?:\.\d+)?", "", s)
    if nums and rest and all(ch in _SPEC_SEPS for ch in rest):
        return "dims:" + "|".join(sorted(nums)) + ":%d" % len(nums)
    return s.upper()


def _spec_literal_sig(spec):
    """去掉乘号后的字面样子：用来判断合并组内尺寸书写顺序是否一致。

    `2350×100×10` 与 `2350x100x10` 签名相同（只是乘号写法不同，不惊动人工）；
    `539×680×18` 与 `680×539×18` 签名不同（长宽颠倒，开料方向要确认）。
    """
    s = re.sub(r"\s+", "", str(spec or ""))
    return "".join(ch for ch in s if ch not in _SPEC_SEPS).upper()


def merge_cross_view_duplicates(rows, tol=1.5, scope=None):
    """跨视图去重：同一柜体、同角色、同规格的构件只保留一行。

    `scope` 限定只处理某类来源（如 "design_text"），但仍从传入的整表里摘除
    被合并行 —— 这样调用方传 parts 全表也不会动到明细表行。

    为什么必须做：三视图会把同一块板画三次（立面一次、平面一次、侧视一次），
    旧链路按标注逐条出行 → 同一块顶板被计 3 次。这里只合并**能证明是同一件**的行：

      · 规格都非空且匹配键相同（空规格不能证明同一件，不合并）；
        纯尺寸串按维度多重集匹配（长宽颠倒/乘号写法算同一规格，另提待确认），
        带文字的规格串仍逐字比较，见 `_spec_match_key`；
      · 柜体身份相同（`_cabinet_token(view)`），不同柜体的同名板绝不合并；
      · 角色 / category 相同；至少一行有数量。

    数量口径：取 **max** 而不是求和（同一件在多视图重复出现，求和就是重复计量）；
    两行数量不一致时写 `qty_basis="cross_view_dedup_max"` 并留 pending 说明，
    人工能看出「图上两处写法不同」。返回合并掉的行数。
    """
    if not rows:
        return 0
    groups, merged = {}, 0
    for r in rows:
        if not isinstance(r, dict):
            continue                                   # 混合列表（含 None/字符串）不参与
        if scope is not None and str(r.get("_src") or "") != str(scope):
            continue                                   # 只合并指定来源的行
        spec = re.sub(r"\s+", "", str(r.get("spec") or ""))
        name = re.sub(r"\s+", "", str(r.get("name") or ""))
        if not spec or not name:
            continue                                   # 证不出同一件 → 不合并
        token = _cabinet_token(r.get("view"))
        if not token:
            continue
        key = (token, name, str(r.get("part_role") or ""),
               str(r.get("category") or ""), _spec_match_key(spec))
        groups.setdefault(key, []).append(r)

    drop = set()
    for key, items in groups.items():
        if len(items) < 2:
            continue
        views = {str(x.get("view") or "") for x in items}
        if len(views) < 2:
            continue                                   # 同视图重复已由 annotation_key 处理
        keeper = max(items, key=lambda x: (x.get("qty") is not None,
                                           float(x.get("qty") or 0)))
        qtys = [float(x["qty"]) for x in items if x.get("qty") is not None]
        if qtys:
            _qty = max(qtys)
            keeper["qty"] = int(_qty) if float(_qty).is_integer() else _qty
        else:
            keeper["qty"] = None
        keeper["merged_rows"] = len(items) - 1
        keeper["merged_views"] = sorted(views)
        # ① 待确认项取并集：被合并行的「客供/打样/尺寸未关联」等告警不能随整行丢弃。
        _p = list(keeper.get("_pending") or [])
        for x in items:
            if x is keeper:
                continue
            for _pp in (x.get("_pending") or []):
                if _pp not in _p:
                    _p.append(_pp)
        # ② 数量冲突告警（取 max 后仍标记人工确认）。
        if len(set(qtys)) > 1:
            keeper["qty_basis"] = "cross_view_dedup_max"
            _p.append("跨视图数量不一致（%s），已取 max=%g，须人工确认"
                      % ("/".join("%g" % q for q in sorted(set(qtys))),
                         float(keeper["qty"])))
        # ③ 补全缺失字段：被合并行有值而保留行缺失时回填，避免丢材料费/客供/打样。
        for _f in _MERGE_FILL_FIELDS:
            if keeper.get(_f) not in (None, ""):
                continue
            for x in items:
                if x is keeper:
                    continue
                v = x.get(_f)
                if v in (None, ""):
                    continue
                keeper[_f] = v
                # 证据链口径（2026-11-20 审查）：补出来的字段必须留痕。旧写法只在
                # keeper 已有该字段条目时才更新 → 保留行完全没有这个字段时，
                # 值补上了、证据没有，审核抽屉看不到材质/客供是从哪一视图抄来的。
                fe = keeper.get("field_evidence")
                if not isinstance(fe, dict):
                    fe = {}
                _st = "extracted"
                _xfe = x.get("field_evidence")
                if isinstance(_xfe, dict) and isinstance(_xfe.get(_f), dict):
                    _cand = str(_xfe[_f].get("state") or "")
                    # 只继承正向证据状态：被合并行自己标 unresolved 却又带着值时，
                    # 不能把 unresolved 拷过来（值与状态自相矛盾，前端会显示矛盾）。
                    if _cand in ("extracted", "derived"):
                        _st = _cand
                fe[_f] = {"state": _st, "value": v,
                          "rule": "跨视图合并补全：保留行缺失，取被合并行证据",
                          "sources": list(x.get("source_evidence") or [])}
                keeper["field_evidence"] = fe
                break
        # ④ 冲突告警：材质/供货两边都写且不同 → 保留面取值，另一面进 _pending。
        for _f, _label in _MERGE_CONFLICT_FIELDS:
            distinct = []
            for x in items:
                v = x.get(_f)
                if v in (None, ""):
                    continue
                if v not in distinct:
                    distinct.append(v)
            if len(distinct) > 1:
                _p.append("跨视图%s不一致（%s），已保留 %s，须人工确认"
                          % (_label, " / ".join(str(v) for v in distinct), keeper.get(_f)))
        # ⑤ 维度颠倒合并要让人工看得见：尺寸集合相同但写法不同
        #     （实测右旁板 539×680×18 / 680×539×18）开料方向、纹理方向未知。
        _lits = {}
        for x in items:
            _s = re.sub(r"\s+", "", str(x.get("spec") or ""))
            _lits.setdefault(_spec_literal_sig(_s), _s)
        if len(_lits) > 1:
            _p.append("跨视图尺寸书写顺序不一致（%s），已按同组维度合并，"
                      "开料方向须人工确认" % " / ".join(_lits.values()))
        keeper["_pending"] = _p
        # 证据合并（同一 dict 不重复追加）
        ev = list(keeper.get("source_evidence") or [])
        for x in items:
            if x is keeper:
                continue
            for e in (x.get("source_evidence") or []):
                if e not in ev:
                    ev.append(e)
        keeper["source_evidence"] = ev
        for x in items:
            if x is not keeper:
                drop.add(id(x))
                x["merged_into"] = keeper.get("candidate_id") or id(keeper)
        merged += len(items) - 1

    if drop:
        rows[:] = [r for r in rows if id(r) not in drop]
        for i, r in enumerate(rows, 1):
            r["_seq"] = i
    return merged


def _pair_gongmu_rows(rows):
    """同一视图内公件/母件给出1:1配套候选数量，始终标记待审核。

    实测（亚振 602#/01A/01C 三个立面）：图上写「快装层板连接件公件 㱨*32」，
    紧邻的「快装层板连接件母件」没有数量。公母是同一套件的两半，不可能一个 32
    另一个也可能按32配套，但缺乏明确数量/工艺确认不能作为生产事实。
    回填时保留推导说明和待确认信号，人工能看到依据来自哪一行。

    不做的事：不等于「所有五金都能互推」—— 铰链/拉篮/滑轨的数量取决于门扇、
    抽屉、柜体构造，图上没画就推不出，仍保持 None。
    """
    for r in rows:
        # ⚠ 公母标记在**原文**里（remark），不在 name 里：name 是 pick_hardware
        #   命中的词表词「快装层板连接件」，而区分公件/母件的是同一句标注的尾巴
        #   （"快装层板连接件公件 㱨*32"）。旧实现只判 name → 永远不命中。
        _all = "%s %s" % (r.get("name") or "", r.get("remark") or "")
        if _GONGMU_RE.search(_all):
            r["_gm_pre"] = _PREFIX_STRIP_RE.sub("", str(r.get("name") or ""))
    filled = 0
    for r in rows:
        if r.get("qty") is not None:
            continue
        if not r.get("_gm_pre"):
            continue
        _mg = _GONGMU_RE.search("%s %s" % (r.get("name") or "", r.get("remark") or ""))
        if not _mg:
            continue
        _is_gong = _mg.group(1) == "公件"
        _want = "母件" if _is_gong else "公件"
        for g in rows:
            if g is r or g.get("qty") is None or not g.get("_gm_pre"):
                continue
            if _want not in "%s %s" % (g.get("name") or "", g.get("remark") or ""):
                continue
            if str(g.get("_gm_pre") or "") != str(r.get("_gm_pre") or ""):
                continue                                   # 前缀不同 = 不同部件，不配
            if str(g.get("view") or "") != str(r.get("view") or ""):
                continue                                   # 跨柜体不配（会重复计量）
            r["qty"] = g["qty"]
            r["_qty_basis"] = "paired_inference"
            if r.get("field_evidence"):
                r["field_evidence"]["qty"] = {"state": "derived", "value": g["qty"],
                    "rule": "paired_1_to_1_unconfirmed", "sources": g.get("source_evidence") or []}
            r["qty_pending"] = True
            r["qty_unmarked"] = True
            _p = [x for x in (r.get("_pending") or [])
                  if "未标注数量" not in str(x)]
            _p.append("数量按「与%s 1:1 配套」推导（同视图，依据 qty=%s）"
                      % (_want, g["qty"]))
            r["_pending"] = _p
            filled += 1
            break
    return filled


def assign_specs_by_role(rows, dims_by_view, *, thickness=18.0, back_thickness=9.0,
                         inset=True, back_inset=False, seam=0.0, door_overlay=0.0,
                         top_front_recess=27.0, shelf_depth_deduct=10.5,
                         projection_tol=1.5, strict_projection=True):
    """设计图纸路径的尺寸补全：按部件角色从三视图取封闭尺寸，写 L×W×H。

    ★ 2026-11-20 新增。本模块原来的 `_mk_row` 只做 `spec_from_text`（正则抄图上
    原串），并固定追加「尺寸未关联（长宽厚留空）」——散标注的三视图永远出不了
    规格。而《柜体部件结构说明》的方法正是「按部件类型取指定视图的封闭尺寸」。

    `dims_by_view` 由调用方（解析编排层）从尺寸链/标注里汇总，结构固定：

        {"front": {"w": 1016, "h": 680},
         "side":  {"d": 540.5},
         "plan":  {"w": 1016, "d": 540.5},
         "door_open_w": 625}            # 可选

    只补 `spec` 为空的行；已有原串规格的行不动（原串是图上明写的，优先级更高）。
    每条补出来的规格都带 `dim_evidence`（规则串）与 `spec_source="derived"`，
    人工复核能直接看到「L/W/H 分别取哪个视图的哪条边」。

    ★ 2026-11-20（严格图面口径）：补规格前先跑三视图投影闭合校验
      `backend.cad_dim_chain.validate_view_projection`。某条轴（宽/高/深）
      在两视图对不上 → 该轴涉及的角色**不补规格**，写 `_pending` 说明冲突，
      避免「拿两张互相矛盾的图硬拼出一个规格」。strict_projection=False
      仅供历史数据回放时显式放宽。

    返回补全行数。
    """
    dv = dims_by_view or {}
    front, side, plan = dv.get("front") or {}, dv.get("side") or {}, dv.get("plan") or {}
    proj = None
    blocked_axes = set()
    if strict_projection:
        from backend.cad_dim_chain import validate_view_projection
        proj = validate_view_projection(dv, tol=projection_tol)
        blocked_axes = {x.get("axis") for x in proj["blockers"]
                        if x.get("code") in ("projection_mismatch", "dim_nonpositive",
                                             "dim_not_numeric")}
        if any(x.get("code") in ("view_dims_malformed", "projection_check_failed")
               for x in proj["blockers"]):
            blocked_axes = {"宽度", "高度", "深度"}     # 结构坏了 → 三个轴都不可信
    dims = {
        "front_w": front.get("w") or plan.get("w"),
        "front_h": front.get("h"),
        "side_d": side.get("d") or plan.get("d"),
        "side_h": side.get("h") or front.get("h"),
        "plan_w": plan.get("w") or front.get("w"),
        "plan_d": plan.get("d") or side.get("d"),
        "door_open_w": dv.get("door_open_w") or plan.get("w"),
        "door_top_gap": dv.get("door_top_gap", seam),
        "door_bottom_gap": dv.get("door_bottom_gap", seam),
    }
    filled = 0
    for r in rows or []:
        if str(r.get("spec") or "").strip():
            continue                                       # 图面原串优先，不覆盖
        role = classify_role(r.get("name"))
        if role == "other":
            continue
        # 该角色依赖的轴若在三视图里对不上，就不拿这张图拼规格
        used = projection_axes_used_by_role(ROLE_VIEW_RULE.get(role, {}))
        conflict = sorted(used & blocked_axes)
        if conflict:
            _msg = "三视图投影不闭合，暂不补规格（冲突轴：%s）" % "、".join(conflict)
            _p = [x for x in (r.get("_pending") or []) if "尺寸未关联" not in str(x)]
            if _msg not in _p:
                _p.append(_msg)
            r["_pending"] = _p
            continue
        lwh = pick_lwh(role, dims, thickness=thickness, back_thickness=back_thickness,
                       inset=inset, back_inset=back_inset, seam=seam,
                       door_overlay=door_overlay,
                       top_front_recess=top_front_recess,
                       shelf_depth_deduct=shelf_depth_deduct)
        if not lwh:
            continue                                       # 视图尺寸不全 → 保持缺口
        if any(float(v) <= 0 for v in lwh[:3]):
            continue                                       # 零/负尺寸不出规格
        L, W, H, rule = lwh
        r["spec"] = spec_text((L, W, H))
        r["part_role"] = role
        r["spec_source"] = "derived"
        r["dim_evidence"] = {"rule": rule,
                             "views": {"front": front, "side": side, "plan": plan},
                             "projection": {"ok": (proj or {}).get("ok", None),
                                            "checked_pairs": (proj or {}).get("checked_pairs", 0)}}
        r["_pending"] = [x for x in (r.get("_pending") or [])
                         if "尺寸未关联" not in str(x)]
        filled += 1
    return filled

