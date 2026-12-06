# -*- coding: utf-8 -*-
"""pdf_vector_facts —— 矢量 PDF 图纸的确定性取数（对标 DWG 三层架构的 ①+②）。

背景（2026-10-31，M25X25 框架图）：
  有些 PDF 是 CAD 直接导出的**矢量图**：没有任何文字层（字全被轮廓化），
  没有明细表、没有件号，只有图形 + 标注。这类图纸直接丢给通用 VLM「看图猜 BOM」，
  规格和数量全靠运气；而 DWG 那条链路能稳定出结构 BOM，靠的是「先把图面事实
  确定性地抽出来，AI 只做复核/补缺」。本模块就是给 PDF 补上这一层：

    ① 文字事实：整页 OCR（2×）→ 标题栏区域再以 4× 精认（小字：版本/幅面/标准号）
    ② 几何事实：矢量路径聚合成「字」，按剖面规格表的排版把 宽/高/厚 认出来
    ③ （可选）AI 复核：交给 pdf_bom_build.review_pdf_bom，只补缺、不改主干

  产出的是「事实」，不是 BOM：标题栏、技术要求、总尺寸、剖面规格、部件标注、
  紧固件 —— 建 BOM 的推理放在 pdf_bom_build，两边解耦，便于单测和回滚。

依赖（都很重，全部惰性导入）：pymupdf、numpy、rapidocr_onnxruntime。
缺任何一项 → 抛 PdfFactsUnavailable，调用方回退旧 VLM 路径（不破坏现有契约）。
"""
import json
import math
import os
import re
import time

_FACTS_VER = 4   # 软版本号（加在缓存 key 里，用来一次性强制作废旧缓存）
                 # 真正的缓存失效主要靠 _rule_fingerprint() 检测本文件 + pdf_bom_build.py + pdf_bom_structure.py 的 mtime/size
                 # v4：cross bar 识别扩展到屋面交叉支撑 / cross brace / cross bar assemble / 屋面斜撑 / 屋面拉杆
                 # v3：剖面表数螺栓孔 + 紧固件标注带引线端点（螺丝数量口径改的取数依据）
                 # v2：技术要求去碎片（重叠 OCR 片段不再吃掉「表面质量依据」那行）


def _rule_fingerprint():
    """自动检测"解析规则源码是否变了"：本模块 + pdf_bom_build + pdf_bom_structure 的 mtime/size 哈希。

    之前靠手动递增 _FACTS_VER 触发缓存失效，改完正则/规则忘加就继续吃旧缓存（已多次触发漏件）。
    现在指纹自动跟踪，改规则自动作废，同时保留 _FACTS_VER 作为一次性"硬作废"手柄。"""
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        targets = [
            os.path.join(here, "pdf_vector_facts.py"),
            os.path.join(here, "pdf_bom_build.py"),
            os.path.join(here, "pdf_bom_structure.py"),
        ]
        parts = []
        for p in targets:
            try:
                st = os.stat(p)
                parts.append("%s:%d:%d" % (os.path.basename(p), int(st.st_mtime), int(st.st_size)))
            except OSError:
                parts.append("%s:0:0" % os.path.basename(p))
        import hashlib
        raw = "|".join(parts)
        return hashlib.md5(raw.encode("utf-8")).hexdigest()[:10]
    except Exception:                                          # noqa: BLE001
        return "0" * 10

# 整页 OCR：2× 渲染 + det 最长边 1600。实测（M25 A2 图，27750 个矢量对象）：
#   默认参数 110.9s（det 把整页缩到 736 反而更慢 + rec 批量 padding 巨大）；
#   det=max/1600 + rec_batch_num=1 → 约 40~45s，识别条数持平（108~127 条）。
_OCR_ZOOM = 2.0
_OCR_DET_SIDE = 1600
_OCR_MIN_SCORE = 0.5

# 标题栏区域 OCR：4× 才认得出 A.0 / DIN ISO 8015 这类小字（实测 4.8s / 38 条）。
_TITLE_ZOOM = 4.0

# 剖面表里的小字识别（宽度/高度/厚度）：单块裁剪 8×（实测够清晰，面积比 10× 小 1/3）。
_CROP_ZOOM = 8.0

_ENGINE = None


class PdfFactsUnavailable(RuntimeError):
    """PDF 事实提取不可用（缺依赖 / 打不开 / OCR 初始化失败）。

    调用方看到这个异常应当**回退旧的 VLM 路径**，而不是把整次解析判死。"""


def _need(mod_name, what):
    try:
        return __import__(mod_name)
    except Exception as exc:                                  # noqa: BLE001
        raise PdfFactsUnavailable("缺少依赖 %s（%s）：%s" % (mod_name, what, exc))


def _pymupdf():
    try:
        import pymupdf
        return pymupdf
    except Exception:                                          # noqa: BLE001
        try:
            import fitz as pymupdf
            return pymupdf
        except Exception as exc:                               # noqa: BLE001
            raise PdfFactsUnavailable("缺少依赖 pymupdf（PDF 渲染）：%s" % exc)


def ocr_engine():
    """RapidOCR 单例（参数是实测最优组合，见文件头注释）。

    ★ 坑：RapidOCR 的 UpdateParameters 有个怪癖 —— 只传 det_* / rec_* 里的任意一项，
      会去 kwargs 里找 model_path 抛 KeyError；必须同时显式传
      det_model_path=None / rec_model_path=None 才算「用默认模型」。"""
    global _ENGINE
    if _ENGINE is not None:
        return _ENGINE
    try:
        from rapidocr_onnxruntime import RapidOCR
    except Exception as exc:                                   # noqa: BLE001
        raise PdfFactsUnavailable("缺少依赖 rapidocr_onnxruntime（OCR）：%s" % exc)
    try:
        _ENGINE = RapidOCR(det_limit_type="max", det_limit_side_len=_OCR_DET_SIDE,
                           det_model_path=None, rec_batch_num=1, rec_model_path=None)
    except Exception:                                          # noqa: BLE001
        # 版本不兼容就退回默认参数（慢，但能跑）
        _ENGINE = RapidOCR()
    return _ENGINE


# ============================ 通用小工具 ============================

def _cancelled(cancel_event):
    if cancel_event is None:
        return False
    try:
        if callable(cancel_event):
            return bool(cancel_event())
        return bool(cancel_event.is_set())
    except Exception:                                          # noqa: BLE001
        return False


def _guard(cancel_event):
    if _cancelled(cancel_event):
        raise InterruptedError("用户取消了解析")


def _pcb(progress_cb, frac, text):
    """进度回调：frac∈[0,1]，由调用方换算成绝对百分比（本模块不猜阶段区间）。"""
    if not progress_cb:
        return
    try:
        progress_cb(max(0.0, min(1.0, float(frac))), str(text))
    except Exception:                                          # noqa: BLE001
        pass


def _norm_text(s):
    return re.sub(r"\s+", "", str(s or ""))


def _img_from_pixmap(pix, np):
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    if pix.n > 3:
        arr = arr[:, :, :3]
    return np.ascontiguousarray(arr)


def _ocr_array(engine, img, zoom, np, dx=0.0, dy=0.0, min_score=_OCR_MIN_SCORE):
    """一张图 → [{t,x0,y0,x1,y1,s}]，坐标换算回页面 pt（图像像素 / zoom + 偏移）。"""
    res, _elapse = engine(img)
    items = []
    for row in res or []:
        try:
            box, text, score = row[0], row[1], row[2]
        except Exception:                                      # noqa: BLE001
            continue
        text = str(text or "").strip()
        if not text:
            continue
        try:
            sc = float(score)
        except Exception:                                      # noqa: BLE001
            sc = 0.0
        if sc < min_score:
            continue
        xs = [float(p[0]) / zoom + dx for p in box]
        ys = [float(p[1]) / zoom + dy for p in box]
        items.append({"t": text, "x0": min(xs), "y0": min(ys),
                      "x1": max(xs), "y1": max(ys), "s": round(sc, 3)})
    return items


def _merge_ocr_items(base, extra):
    """两轮 OCR 合并：同一段文字且中心距离 ≤8pt → 用后一轮（分辨率更高）。

    不能用「文字相同」直接去重 —— 标题栏里 `*`、`0` 这类值会重复出现多次；
    按几何位置判同一处才安全。"""
    out = [dict(it) for it in base]
    for it in extra:
        key = _norm_text(it.get("t"))
        cx = (it["x0"] + it["x1"]) / 2.0
        cy = (it["y0"] + it["y1"]) / 2.0
        hit = -1
        for i, old in enumerate(out):
            if _norm_text(old.get("t")) != key:
                continue
            ox = (old["x0"] + old["x1"]) / 2.0
            oy = (old["y0"] + old["y1"]) / 2.0
            if abs(ox - cx) <= 8 and abs(oy - cy) <= 8:
                hit = i
                break
        if hit >= 0:
            out[hit] = dict(it)
        else:
            out.append(dict(it))
    return out


def _text_layer_items(page):
    """PDF 带文字层时直接读 span（零 OCR 成本）；坐标同样是页面 pt。"""
    items = []
    try:
        data = page.get_text("dict") or {}
    except Exception:                                          # noqa: BLE001
        return items
    for block in data.get("blocks") or []:
        for line in block.get("lines") or []:
            for span in line.get("spans") or []:
                text = str(span.get("text") or "").strip()
                if not text:
                    continue
                x0, y0, x1, y1 = span.get("bbox") or (0, 0, 0, 0)
                items.append({"t": text, "x0": float(x0), "y0": float(y0),
                              "x1": float(x1), "y1": float(y1), "s": 1.0})
    return items


# ============================ 标题栏 ============================

# 标签词：既用来找字段，也用来把「值」里混进的标签排除掉
_LABEL_RE = re.compile(
    r"名称|图号|物号|图样代号|部件名称|材质|材料|比例|重量|阶段|版本|幅面|视角|"
    r"姓名|日期|设计|审核|工艺|标准化|批准|订单号|订单编号|"
    r"\bName\b|\bCode\b|\bItem\s*ID\b|\bMateria\w*|\bMaterial\b|\bScale\b|\bWeight\b|"
    r"\bStage\b|\bVersion\b|\bRev\b|\bFormat\b|\bSize\b|\bView\b|\bDesigner\b|\bDate\b|"
    r"\bDesign\b|\bReview\b|\bTech\.?\b|\bStand\.?\b|\bApprove\b|\bPage\b|订单", re.I)

_TITLE_FIELDS = [
    ("name",        re.compile(r"名称|部件名称|图样名称|^Name$", re.I)),
    ("drawing_no",  re.compile(r"图号|图样代号|^Code$|Drawing\s*No", re.I)),
    ("material",    re.compile(r"材质|材料|Materia", re.I)),
    ("scale",       re.compile(r"比例|^Scale$", re.I)),
    ("weight",      re.compile(r"重量|^Weight$", re.I)),
    ("stage",       re.compile(r"阶段|^Stage$", re.I)),
    ("version",     re.compile(r"版本|^Rev|^Version$", re.I)),
    ("format",      re.compile(r"幅面|^Format$|^Size$", re.I)),
    ("order_no",    re.compile(r"订单号|订单编号|Order\s*No", re.I)),
]

_REQ_LABELS = [
    (re.compile(r"公差原则|Tolerancing\s*Principle", re.I), "公差原则"),
    (re.compile(r"未注.{0,6}公差|General\s*Tolerances", re.I), "未注一般公差"),
    (re.compile(r"表面质量|Surface\s*Quality", re.I), "表面质量依据"),
]
_STD_RE = re.compile(
    r"(?:DIN|EN|GB/?T|JB/?T|IS[O0])\s*(?:(?:IS[O0])\s*)?\d{3,5}(?:\s*-\s*[A-Za-z0-9]+)?",
    re.I)


def _row_candidates(items, lab, max_gap=45.0, max_items=3):
    """同一行、标签右侧、间隔不超过 max_gap 的候选值（按 x 排序）。"""
    cy = (lab["y0"] + lab["y1"]) / 2.0
    h = max(4.0, lab["y1"] - lab["y0"])
    row = []
    for it in items:
        if it is lab:
            continue
        if abs((it["y0"] + it["y1"]) / 2.0 - cy) > max(7.0, 0.75 * h):
            continue
        if it["x0"] < lab["x1"] - 2.0:
            continue
        row.append(it)
    row.sort(key=lambda d: d["x0"])
    out, last_x = [], lab["x1"]
    for it in row:
        if it["x0"] - last_x > max_gap:
            break
        out.append(it)
        last_x = it["x1"]
        if len(out) >= max_items:
            break
    return out


def _clean_field_value(field, raw):
    """把 OCR 原文洗成字段值；不合格返回 ''（宁缺毋滥，绝不用标签词当值）。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    if _norm_text(s) in ("*", "＊", "-", "—", "/"):
        return ""                     # 图纸上本身就是「未填」
    if _LABEL_RE.search(s):
        return ""
    if field == "scale":
        t = re.sub(r"\s+", "", s).replace("：", ":")
        return t if re.fullmatch(r"\d{1,3}:\d{1,4}(?:\.\d+)?", t) else ""
    if field == "format":
        t = re.sub(r"\s+", "", s).upper()
        return t if re.fullmatch(r"A[0-4]", t) else ""
    if field == "version":
        t = re.sub(r"\s+", "", s).upper()
        return t if re.fullmatch(r"[A-Z][.\-]\d+(?:[.\-]\d+)?", t) else ""
    if field == "drawing_no":
        t = re.sub(r"\s+", "", s)
        return t if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-_./]{1,39}", t) else ""
    if field == "name":
        if re.fullmatch(r"[\d.+\-*xX×\s]+", s):
            return ""
        return s if 2 <= len(s) <= 60 else ""
    # material / weight / stage / order_no：自由文本，但必须含有效字符
    if not re.search(r"[0-9A-Za-z\u4e00-\u9fff]", s):
        return ""
    return s if len(s) <= 40 else s[:40]


_PRODUCT_SPEC_RE = re.compile(
    r"(\d{2,5})\s*(?:W|宽)\s*[*×xX]\s*(\d{1,4})\s*(?:D|深)\s*[*×xX]\s*(\d{1,4})\s*(?:H|高)",
    re.I)
_PRODUCT_CODE_RE = re.compile(r"[A-Za-z]{1,4}\d{3,}[A-Za-z0-9]*(?:-[A-Za-z0-9]+){1,4}")


def _text_near_label(items, labels, max_dx=110.0, max_dy=22.0):
    """标题栏「标签 → 值」取邻近文本，兼容值在标签正上方/下方（俯视坐标差 6~8pt）。

    现有 `_row_candidates` 只认同一行；这份 PDF 的「产品名称:」与值
    「B12217-CP-15」相差 6.2pt，「部件名称:」与「三视图」相差 7.1pt，
    通用正则又会被裸 `NAME` 抢到「三视图」，所以这里按标签词精确兜底。
    """
    labs = []
    for it in items:
        t = str(it.get("t") or "").strip()
        if any(lab in t.upper() or lab in t for lab in labels):
            labs.append(it)
    for lab in sorted(labs, key=lambda d: (len(str(d.get("t") or "")), d["y0"], d["x0"])):
        cy = (lab["y0"] + lab["y1"]) / 2.0
        cands = []
        for it in items:
            if it is lab:
                continue
            t = str(it.get("t") or "").strip()
            if not t or any(lab in t.upper() or lab in t for lab in labels):
                continue
            if abs((it["y0"] + it["y1"]) / 2.0 - cy) > max_dy:
                continue
            if it["x0"] < lab["x1"] - 2.0 or it["x0"] - lab["x1"] > max_dx:
                continue
            cands.append(it)
        cands.sort(key=lambda d: (abs((d["y0"] + d["y1"]) / 2.0 - cy), d["x0"]))
        for c in cands:
            v = _clean_field_value("name", c["t"])
            if v and not re.fullmatch(r"[\d.×*xX\s\-]+", v):
                return v
    return ""


def _extract_product_spec(items):
    """产品规格 `1500W*250D*828H` → (1500,250,828) 与规范文本；找不到返回空。"""
    flat = " ".join(str(it.get("t") or "") for it in items)
    m = _PRODUCT_SPEC_RE.search(flat)
    if not m:
        return None
    try:
        w, d, h = int(m.group(1)), int(m.group(2)), int(m.group(3))
    except Exception:                                          # noqa: BLE001
        return None
    if not (w > 0 and d > 0 and h > 0):
        return None
    return {"width": w, "depth": d, "height": h,
            "text": "%dW*%dD*%dH" % (w, d, h)}


def _best_product_code(items):
    """标题栏产品编号：优先「整条文字就是编号」的项，避免把技术说明里的
    `搭配软包床靠扪BST726-023PU` 当成产品编号（实测踩过）。"""
    cands = []
    for it in items:
        t = str(it.get("t") or "").strip()
        for m in _PRODUCT_CODE_RE.finditer(t):
            code = m.group(0)
            cands.append({
                "code": code,
                "exact": t == code,
                "y": float(it.get("y0") or 0),
            })
    if not cands:
        return ""
    exact = [c for c in cands if c["exact"]]
    pool = exact or cands
    # 标题栏在页面下方（PDF 坐标 y 向下增大）；取最靠下的一条
    return max(pool, key=lambda c: c["y"])["code"]


def _enrich_product_title(items, title):
    """家具/产品类 PDF 标题栏补强：产品名称、图号、部件名称、规格、材质、技术要求。"""
    product = _text_near_label(items, ("产品名称", "PRODUCT NAME"))
    part_name = _text_near_label(items, ("部件名称", "COMPONENT NAME"))
    all_text = " ".join(str(it.get("t") or "") for it in items)
    code = _best_product_code(items)
    spec = _extract_product_spec(items)

    junk = {"CUSTOMER SIGNATURE", "PRODUCT NAME", "COMPONENT", "SIGNATURE",
            "DATE", "DESIGNER", "SCALE", "SHEET", "TITLE", "DRAWING"}
    product = str(product or "").strip()
    if product.upper() in junk or product.upper() in ("CUSTOMER",):
        product = ""
    # 产品名：优先图面产品名；没有/被英文栏名污染时用产品编号
    if product:
        title["name"] = product
    elif code:
        title["name"] = code
    if code:
        title["drawing_no"] = code
    if part_name:
        title["part_name"] = part_name
    if spec:
        title["spec"] = spec["text"]
        title["overall_dims"] = spec

    # 材质：技术说明里的 MFC/多层板/实木/不锈钢等，只取图面明写的基材
    m = re.search(r"(MFC|三聚氰胺|多层板|刨花板|密度板|实木|不锈钢|铝合金|亚克力)", all_text, re.I)
    if m and not title.get("material"):
        title["material"] = m.group(1).upper() if m.group(1).lower() == "mfc" else m.group(1)

    # 技术要求：`1.MFC材质...` `2.搭配...` 这类编号句，保留原文，不臆造
    tech = list((title.get("requirements") or {}).get("tech_requirements") or [])
    for it in items:
        t = str(it.get("t") or "").strip()
        if re.match(r"^\d+\s*[.、．]\s*\S{4,}", t) and any(
                k in t for k in ("材质", "封边", "软包", "搭配", "工艺", "五金", "拉手", "滑轨")):
            if t not in tech:
                tech.append(t[:160])
    title["requirements"] = {
        "tech_requirements": tech[:12],
        "process_requirements": (title.get("requirements") or {}).get("process_requirements") or [],
    }
    return title


def _pick_field_value(items, field, label_re):
    """在标签右侧找值；先按单项校验，再按「拼接后的整行」校验（比例/标准号常被 OCR 拆开）。"""
    labs = [it for it in items if label_re.search(it.get("t") or "")]
    # 标签本身也可能是「图号Code」这种合并项：优先选最像标签的（文字最短）
    labs.sort(key=lambda d: (len(_norm_text(d["t"])), d["y0"], d["x0"]))
    for lab in labs:
        cands = _row_candidates(items, lab)
        for c in cands:
            v = _clean_field_value(field, c["t"])
            if v:
                return v
        joined = "".join(str(c["t"]).strip() for c in cands)
        v = _clean_field_value(field, joined)
        if v:
            return v
    return ""


def _extract_title(items):
    title = {}
    for field, lab_re in _TITLE_FIELDS:
        title[field] = _pick_field_value(items, field, lab_re)
    # 页码：`第1页共1页` / `Page 1 of 1` 单独抽，不参与通用标签匹配
    pages = ""
    for it in items:
        t = _norm_text(it.get("t"))
        m = re.search(r"第(\d{1,3})页(?:共(\d{1,3})页)?", t)
        if not m:
            m = re.search(r"Page(\d{1,3})of(\d{1,3})", t, re.I)
        if m:
            pages = "%s/%s" % (m.group(1), m.group(2) or m.group(1))
            break
    title["pages"] = pages

    # 技术要求：标签（中文）+ 下方/右侧标准号拼成一条；再补图面上零散的其它标准号
    tech, seen = [], set()
    for lab_re, label in _REQ_LABELS:
        lab = next((it for it in items if lab_re.search(it.get("t") or "")), None)
        if not lab:
            continue
        std = _requirement_std(items, lab)
        if not std:
            continue
        line = "%s %s" % (label, std)
        if line not in seen:
            seen.add(line)
            tech.append(line)
    for it in items:
        m = _STD_RE.search(it.get("t") or "")
        if not m:
            continue
        std = _norm_std(m.group(0))
        if any(std in x for x in tech):
            continue
        if std not in seen:
            seen.add(std)
            tech.append(std)
    title["requirements"] = {"tech_requirements": tech, "process_requirements": []}
    return _enrich_product_title(items, title)


def _requirement_std(items, lab):
    """技术要求的标准号不一定和标签同一行（实测标签在上、标准号在下一行）。

    做法：在标签下方 0~46pt、横向 [x0-25, x0+220] 的范围里按行拼句，
    取「含标准号 + 行首离标签最近」的那条 —— 同一行可能并列两个标准号
    （公差原则 DIN ISO 8015 / 未注一般公差 DIN ISO 2768-mk），按列归属才不会张冠李戴。
    `DIN ISO` + `1302` 这种被 OCR 拆开的也能拼回来。"""
    lx0, ly0 = lab["x0"], lab["y0"]
    near = [it for it in items
            if it is not lab
            and ly0 - 6 <= it["y0"] <= ly0 + 46
            and lx0 - 25 <= it["x0"] <= lx0 + 220]
    near.sort(key=lambda d: (round((d["y0"] + d["y1"]) / 2.0), d["x0"]))
    lines, cur = [], None
    for it in near:
        cy = (it["y0"] + it["y1"]) / 2.0
        if cur is not None and abs(cy - cur["cy"]) <= 6:
            cur["items"].append(it)
        else:
            cur = {"cy": cy, "items": [it]}
            lines.append(cur)
    best = None
    for ln in lines:
        ln["items"].sort(key=lambda d: d["x0"])
        # 同一行可能有 OCR 拆出来的重叠碎片（如 `DIN ISO` 里又认出一个 `IN`），
        # 中心落在已保留项横向范围内的短条目直接丢掉，否则拼接后正则对不上。
        kept = []
        for it in ln["items"]:
            c = (it["x0"] + it["x1"]) / 2.0
            if any(k["x0"] <= c <= k["x1"] for k in kept):
                continue
            kept.append(it)
        text = "".join(str(it.get("t") or "").strip() for it in kept)
        m = _STD_RE.search(text)
        if not m:
            continue
        d = abs(kept[0]["x0"] - lx0) + abs(ln["cy"] - ly0) * 0.5
        if best is None or d < best[0]:
            best = (d, m.group(0))
    if best:
        return _norm_std(best[1])
    m = _STD_RE.search(str(lab.get("t") or ""))
    return _norm_std(m.group(0)) if m else ""


def _norm_std(s):
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    s = re.sub(r"\bIS0\b", "ISO", s, flags=re.I)
    s = re.sub(r"^(?:ISO)\s+ISO\s+", "ISO ", s, flags=re.I)   # `ISO ISO 2768` 这种重复
    s = re.sub(r"(IS[O0])(\d)", r"\1 \2", s)                  # `ISO1302` → `ISO 1302`
    return s


# ============================ 尺寸 ============================

def _extract_dimensions(items):
    """总长 / 总宽 / 柱距 / 榀数 / 檐高 / 脊高（全部来自图面标注，缺就不填）。"""
    nums = []
    for it in items:
        t = str(it.get("t") or "").replace(",", "").replace(" ", "")
        if not re.fullmatch(r"\d{3,5}", t):
            continue
        v = int(t)
        if not (500 <= v <= 99999):
            continue
        w = it["x1"] - it["x0"]
        h = it["y1"] - it["y0"]
        nums.append({"v": v, "vertical": h > w * 1.1,
                     "x": (it["x0"] + it["x1"]) / 2.0, "y": (it["y0"] + it["y1"]) / 2.0})

    out = {}
    horiz = {n["v"] for n in nums if not n["vertical"]}
    vert = {n["v"] for n in nums if n["vertical"]}

    total = max([v for v in horiz if v >= 10000 and v % 500 == 0] or [0])
    if not total:
        total = max([v for v in vert if v >= 10000 and v % 500 == 0] or [0])
    if total:
        out["total_length"] = total

    widths = [v for v in horiz if v >= 8000 and v != total]
    if widths:
        out["width"] = max(widths)

    bay = 0
    if total:
        divs = [v for v in horiz if 2000 <= v <= 9000 and total % v == 0]
        if divs:
            bay = max(set(divs), key=lambda v: (divs.count(v), v))
    if bay:
        out["bay"] = bay
        out["bay_count"] = total // bay
        out["frame_count"] = total // bay + 1

    eaves = [v for v in vert if 2000 <= v <= 8000]
    if eaves:
        out["eave_height"] = min(eaves)
    ridges = [v for v in vert if 8000 < v <= 12000]
    if ridges:
        out["ridge_height"] = max(ridges)

    # 半边宽（如 5435 + 5805 = 11240）：只作证据，BOM 推理不依赖
    if out.get("width") and out.get("bay"):
        w, bay = out["width"], out["bay"]
        halves = sorted({v for v in horiz if v != bay and 0.35 * w <= v <= 0.65 * w})
        pair = next(((a, b) for i, a in enumerate(halves) for b in halves[i + 1:]
                     if abs(a + b - w) <= max(2, w * 0.01)), None)
        if pair:
            out["width_parts"] = list(pair)
    return out


# ============================ 标注（部件名/紧固件）============================

# 顺序即优先级：`Pin for base plate` 必须先于 `base plate`，
# `Gable base plate` 必须先于广义 baseplate。
_CALLOUT_ALIASES = [
    ("base_pin",     "基座固定销", re.compile(r"基座固定销|pin\s*for.*base\s*plate|\bpin\b", re.I)),
    ("gable_base",   "山墙基座",   re.compile(r"山墙基座|gable\s*base\s*plate", re.I)),
    ("wall_base",    "边墙基座",   re.compile(r"边墙基座|\bbaseplates?\b|\bbase\s*plate\b", re.I)),
    ("hanger_tube",  "左右悬挂管", re.compile(r"左右悬挂管|gable\s*hanging|tube\s*\(?left", re.I)),
    ("gable_column", "侧柱",       re.compile(r"侧柱|gable\s*upright|gable\s*jamb", re.I)),
    ("ridge",        "屋脊角",     re.compile(r"屋脊角|ridge\s*connector", re.I)),
    ("cross_bar",    "十字撑",     re.compile(r"十字撑|cross\s*bar(?:\s+\w+)*|\bcross\s*brace\b|屋面(?:交叉|斜撑|拉杆|撑)", re.I)),
    ("roof_purlin",  "屋面方管",   re.compile(r"屋面方管|roof\s*purlin", re.I)),
    ("eave_purlin",  "屋檐方管",   re.compile(r"屋檐方管|eave\s*purlin", re.I)),
    ("column",       "承重柱",     re.compile(r"承重柱|\bside\s*leg\b|upright\s*support", re.I)),
    ("rafter",       "斜梁",       re.compile(r"斜梁|roof\s*beam", re.I)),
]
_FEATURE_ALIASES = [
    ("cable_hole", "钢缆安装孔", re.compile(r"钢缆安装孔|holes?\s*for\s*cable", re.I)),
]
_BOLT_RE = re.compile(r"M\d{1,2}\s*[X×*]\s*\d{2,3}", re.I)
_BOLT_WHOLE_RE = re.compile(r"M\d{1,2}\s*[X×*]\s*\d{2,3}(?:螺丝|螺栓)?", re.I)


def _extract_callouts(items, page_w, page_h):
    """部件标注 → canonical key；同 key 只留一次。剖面表区域里的英文标题也算命中，
    但它们只用于「确认这个部件存在」，不改变结论。

    新增：每条记录带 ocr_score_min / ocr_score_avg —— RapidOCR 对这条标注文字的最低/平均分，
    供下游 pdf_bom_build 生成 BOM 行时做 confidence_numeric 分项评分。向后兼容：
    旧消费者忽略这两个新字段即可。"""
    found, features, bolts = {}, {}, {}
    band_x1 = page_w * 0.32
    for it in items:
        t = str(it.get("t") or "")
        if not t:
            continue
        _sc = float(it.get("s", 0.0) or 0.0)
        m = _BOLT_RE.search(t)
        if m:
            # 必须是「整条就是规格」或明确带 bolt/螺丝 字样的标注；
            # 否则产品名 `M25X25框架图-250` 也会被当成 M25X25 螺栓（实测踩过）。
            if not (_BOLT_WHOLE_RE.fullmatch(t.strip())
                    or re.search(r"bolt|screw|螺丝|螺栓", t, re.I)):
                continue
            spec = re.sub(r"\s+", "", m.group(0)).upper().replace("×", "X").replace("*", "X")
            rec = bolts.setdefault(spec, {"spec": spec, "n": 0, "at": [],
                                           "_scores": []})
            rec["n"] += 1
            rec["_scores"].append(_sc)
            # 标注落在图面哪儿（pt）：pdf_bom_build 顺着引线端点认这套螺栓拧在哪个节点
            box = [round(it["x0"], 1), round(it["y0"], 1),
                   round(it["x1"], 1), round(it["y1"], 1)]
            if box not in rec["at"] and len(rec["at"]) < 8:
                rec["at"].append(box)
            continue
        if t.strip() in ("1", "2", "3", "4", "5", "6", "7", "8", "9"):
            continue
        for key, name, pat in _CALLOUT_ALIASES:
            if not pat.search(t):
                continue
            src = "profile" if (it["x0"] < band_x1 and it["y0"] > page_h * 0.74) else "callout"
            rec = found.setdefault(key, {"key": key, "name": name, "labels": [], "n": 0,
                                         "source": src, "at": [], "_scores": []})
            if name not in rec["labels"]:
                rec["labels"].append(name)
            if t not in rec["labels"]:
                rec["labels"].append(t[:40])
            rec["n"] += 1
            rec["_scores"].append(_sc)
            # 每一次命中落在图面哪儿：剖面表表头和真图注同名（「2侧柱」vs「侧柱」），
            # 谁当节点标注要由 pdf_bom_build 按位置筛，这里只负责把坐标留住。
            box = [round(it["x0"], 1), round(it["y0"], 1),
                   round(it["x1"], 1), round(it["y1"], 1)]
            if box not in rec["at"] and len(rec["at"]) < 8:
                rec["at"].append(box)
            break
        else:
            for key, name, pat in _FEATURE_ALIASES:
                if pat.search(t):
                    rec = features.setdefault(key, {"key": key, "name": name, "labels": [],
                                                    "n": 0, "_scores": []})
                    if t not in rec["labels"]:
                        rec["labels"].append(t[:40])
                    rec["n"] += 1
                    rec["_scores"].append(_sc)
                    break
    order = {k: i for i, (k, _n, _p) in enumerate(_CALLOUT_ALIASES)}
    callouts = sorted(found.values(), key=lambda d: order.get(d["key"], 99))
    for c in callouts:
        c["labels"] = c["labels"][:4]
        _finalize_ocr_score(c)
    for f in features.values():
        _finalize_ocr_score(f)
    for b in bolts.values():
        _finalize_ocr_score(b)
    return callouts, sorted(features.values(), key=lambda d: d["key"]), sorted(bolts.values(),
                                                                              key=lambda d: d["spec"])


def _finalize_ocr_score(rec):
    """把 _scores 原始 list 换成 ocr_score_min / ocr_score_avg / ocr_score_n，
    然后删掉内部字段 _scores —— 对外只暴露稳定的、可 JSON 序列化的字段。"""
    scores = rec.pop("_scores", [])
    if scores:
        rec["ocr_score_min"] = round(min(scores), 3)
        rec["ocr_score_avg"] = round(sum(scores) / len(scores), 3)
        rec["ocr_score_n"] = len(scores)


# ============================ 剖面规格表（矢量字形）============================

def _merge_rects(pymupdf, rects):
    """把同一个字被拆成的多个小路径（描边/斜杠/点）合并成一个包围盒。

    ★ 坑：剖面表里的虚线会掉出一堆 0.1~0.5pt 的实心小方块，按包围盒直接聚类会被
      它们淹没 —— 入口已按 `min(w,h)>=1 且 w*h>=2` 过滤掉。"""
    n = len(rects)
    if n <= 1 or n > 2500:              # 超大表不合并（防御性上限，正常剖面表 <300）
        return rects
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(n):
        a = rects[i]
        for j in range(i + 1, n):
            b = rects[j]
            if abs(a.x0 - b.x0) > 20 or abs(a.y0 - b.y0) > 20:
                continue
            inter = a & b
            if inter.is_empty:
                continue
            ma = min(a.width * a.height, b.width * b.height)
            if ma > 0 and (inter.width * inter.height) / ma >= 0.5:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri
    groups = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(rects[i])
    out = []
    for g in groups.values():
        r = pymupdf.Rect(g[0])
        for x in g[1:]:
            r |= x
        out.append(r)
    return out


def _group_rects(pymupdf, rects, vertical=False):
    """把字形按「同一行/同一列」聚成数字串。返回 [{rect, n}]。"""
    n = len(rects)
    parent = list(range(n))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(n):
        a = rects[i]
        for j in range(i + 1, n):
            b = rects[j]
            if vertical:
                ox = min(a.x1, b.x1) - max(a.x0, b.x0)
                gap = max(b.y0 - a.y1, a.y0 - b.y1)
                ok = ox > 0.4 * min(a.width, b.width) and gap <= 1.5 * max(a.width, b.width)
            else:
                oy = min(a.y1, b.y1) - max(a.y0, b.y0)
                gap = max(b.x0 - a.x1, a.x0 - b.x1)
                ok = oy > 0.4 * min(a.height, b.height) and gap <= 1.2 * max(a.height, b.height)
            if ok:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri
    groups = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    out = []
    for idxs in groups.values():
        r = pymupdf.Rect(rects[idxs[0]])
        for i in idxs[1:]:
            r |= rects[i]
        out.append({"rect": r, "n": len(idxs)})
    return out


def _recognize_num(img, deg, engine, np, lo, hi):
    """裁好的一小块图 → 旋正 → 识别成数字；不在 [lo,hi] 的值一律丢掉。

    ★ 不要把 page/pixmap 传进来逐块渲染：这张图有 2.8 万个矢量对象，
      每次 get_pixmap(clip=…) 都要重走一遍显示列表（实测 30+ 块 = 40s）。
      调用方先把整条剖面带渲染一次，这里只做 numpy 切片。"""
    if img is None or getattr(img, "size", 0) == 0:
        return None
    if deg:
        img = np.ascontiguousarray(np.rot90(img, 1 if deg == 90 else 3))
    try:
        rec = engine.text_recognizer([img])[0][0]
        text, score = rec[0], float(rec[1])
    except Exception:                                          # noqa: BLE001
        return None
    v = _num_from_text(text)
    if v is None or not (lo <= v <= hi):
        return None
    return {"v": v, "s": score, "t": str(text)}


def _num_from_text(text):
    t = re.sub(r"\s+", "", str(text or ""))
    if not t:
        return None
    t = t.replace("O", "0").replace("o", "0").replace("l", "1").replace("I", "1")
    t = t.replace(",", ".").replace("。", ".")
    if not re.fullmatch(r"\d{1,4}(?:\.\d{1,2})?", t):
        return None
    try:
        return float(t)
    except Exception:                                          # noqa: BLE001
        return None


def _first_num(crop, cands, engine, np, lo, hi, min_score=0.25):
    """按候选顺序（最重要/最可能在前）试旋转，拿到第一个可信数字就返回。"""
    for rect, rots in cands:
        img = crop(rect)
        for deg in rots:
            got = _recognize_num(img, deg, engine, np, lo, hi)
            if got and got["s"] >= min_score:
                return got
    return None


def _profile_labels(items, page_h):
    """找剖面表下方的「序号+部件名」标签（如 `1承重柱 斜梁`）。"""
    cands = []
    for it in items:
        if it["y0"] < page_h * 0.55:
            continue
        t = _norm_text(it.get("t"))
        if len(t) < 3 or len(t) > 20 or t.startswith("第"):
            continue
        m = re.match(r"^(\d{1,2})([\u4e00-\u9fffA-Za-z].*)$", t)
        if not m:
            continue
        # 排除尺寸/规格串（`1:88.8499`、`120`、`5000`）
        if not re.search(r"[\u4e00-\u9fffA-Za-z]", m.group(2)):
            continue
        cands.append({"sec": int(m.group(1)), "text": t, "raw": str(it.get("t") or ""),
                      "x0": it["x0"], "x1": it["x1"], "y0": it["y0"], "y1": it["y1"]})
    if len(cands) < 2:
        return []
    # 同一行聚类（剖面表标签都在一条水平线上）
    cands.sort(key=lambda d: (d["y0"], d["x0"]))
    rows, cur = [], [cands[0]]
    for c in cands[1:]:
        if abs(c["y0"] - cur[-1]["y0"]) <= 30:
            cur.append(c)
        else:
            rows.append(cur)
            cur = [c]
    rows.append(cur)
    row = max(rows, key=len)
    if len(row) < 2:
        return []
    row.sort(key=lambda d: d["x0"])
    return row


def _profile_band(pymupdf, items, page):
    """剖面表所在的那条带 + 标签行 y（没有剖面表 → (None, 0)）。

    `_extract_profiles` 与「紧固件引线」都要用它：前者在带里认字，
    后者要丢掉带里的端点（表格线不是引线）。"""
    labels = _profile_labels(items, page.rect.height)
    if not labels:
        return None, 0.0
    row_y = min(l["y0"] for l in labels)
    band = pymupdf.Rect(0, 0, page.rect.width, page.rect.height)
    span = max(1.0, max(l["x1"] for l in labels) - min(l["x0"] for l in labels))
    band.x0 = max(0.0, min(l["x0"] for l in labels) - span * 0.3 - 30)
    band.x1 = min(page.rect.width, max(l["x1"] for l in labels) + span * 0.3 + 60)
    band.y0 = max(0.0, row_y - 120)
    band.y1 = min(page.rect.height, max(l["y1"] for l in labels) + 30)
    return band, row_y


_HOLE_MIN = 2.0        # 孔的圆至少这么大（pt）——再小的是虚线点、文字笔画
_HOLE_MAX = 14.0       # 剖面表里的螺栓孔就这个量级
_HOLE_ARC = 4          # 整圆最少 4 段贝塞尔；1~2 段是方管圆角，不是孔
_HOLE_MERGE = 3.5      # 圆心离这么近算同一个孔（通孔常画内外两圈/两半圆）


def _count_holes(drawings, x_lo, x_hi, y_lo, row_y):
    """数一个剖面格里的螺栓孔（矢量整圆）。返回 0 = 这一格没画孔。

    ★ 只按尺寸筛不够：方管剖面的四个**圆角**是 1~2 段弧、直径和孔差不多，
      实测 60×60 屋面方管会被数成 4 个孔。整圆要 4 段贝塞尔，圆角不用，
      所以按「同一圆心上的曲线段数合计 ≥4」判孔，圆角自然落榜。"""
    cand = []
    for d in drawings:
        r = d.get("rect")
        if r is None or d.get("fill") is not None:
            continue
        w, h = r.width, r.height
        if not (_HOLE_MIN <= min(w, h) and max(w, h) <= _HOLE_MAX):
            continue
        if max(w, h) / max(0.1, min(w, h)) > 1.7:
            continue
        its = d.get("items") or []
        if not its or any(it[0] != "c" for it in its):
            continue
        cx, cy = (r.x0 + r.x1) / 2.0, (r.y0 + r.y1) / 2.0
        if not (x_lo <= cx <= x_hi and r.y0 >= y_lo and r.y1 <= row_y - 3):
            continue
        cand.append({"c": (cx, cy), "rect": r, "n": len(its)})

    parent = list(range(len(cand)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, a in enumerate(cand):
        for j in range(i + 1, len(cand)):
            b = cand[j]
            if abs(a["c"][0] - b["c"][0]) > _HOLE_MERGE or abs(a["c"][1] - b["c"][1]) > _HOLE_MERGE:
                continue
            if math.hypot(a["c"][0] - b["c"][0], a["c"][1] - b["c"][1]) <= _HOLE_MERGE:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[rj] = ri
    groups = {}
    for i in range(len(cand)):
        groups.setdefault(find(i), []).append(i)
    holes = 0
    for idxs in groups.values():
        if sum(cand[i]["n"] for i in idxs) < _HOLE_ARC:
            continue
        box = cand[idxs[0]]["rect"]
        for i in idxs[1:]:
            box |= cand[i]["rect"]
        if max(box.width, box.height) / max(0.1, min(box.width, box.height)) > 1.7:
            continue
        if max(box.width, box.height) > 2.0 * _HOLE_MAX:
            continue
        holes += 1
    return holes


_LEAD_MIN_LEN = 6.0    # 引线至少这么长（比这短的是尺寸刻度、字里的小折线）
_LEAD_HOPS = 8
_LEAD_TURN = 0.75      # 折线只认顺直延续（转角 <41°），否则会把整张图的线串起来


def _fastener_leads(drawings, fasteners, band_box):
    """沿紧固件标注上的引线走到另一端 → 就地写回 f["leads"]=[{x,y}…]。

    图面只标规格不标颗数，但引线指出了「这套螺栓拧在哪个节点」；
    端点交给 pdf_bom_build 去就近认节点件，这里只负责把线走通。
    """
    if not fasteners:
        return
    adj = {}
    for d in drawings:
        if d.get("fill") is not None:
            continue
        for it in (d.get("items") or []):
            if it[0] != "l":
                continue
            p, q = it[1], it[2]
            if p.distance_to(q) < _LEAD_MIN_LEN:
                continue
            a = (round(p.x, 1), round(p.y, 1))
            b = (round(q.x, 1), round(q.y, 1))
            adj.setdefault(a, []).append(b)
            adj.setdefault(b, []).append(a)
    for f in fasteners:
        ends = []
        for x0, y0, x1, y1 in (f.get("at") or []):
            for a, nb in adj.items():
                if not (x0 - 14 <= a[0] <= x1 + 14 and y0 - 14 <= a[1] <= y1 + 14):
                    continue
                for c in nb:
                    prev, cur = a, c
                    for _h in range(_LEAD_HOPS):
                        nxt = _straight_on(adj, cur, prev)
                        if nxt is None:
                            break
                        prev, cur = cur, nxt
                    if band_box and (band_box[0] - 6 <= cur[0] <= band_box[2] + 6
                                     and band_box[1] - 6 <= cur[1] <= band_box[3] + 6):
                        continue                     # 落进剖面表 = 表格线，不是引线
                    pos = {"x": round(cur[0], 1), "y": round(cur[1], 1)}
                    if pos not in ends and len(ends) < 8:
                        ends.append(pos)
        f["leads"] = ends


def _straight_on(adj, cur, prev):
    """从 cur 出发、接着 prev→cur 的方向，挑最顺直的下一段终点。"""
    vx, vy = cur[0] - prev[0], cur[1] - prev[1]
    n1 = math.hypot(vx, vy)
    if n1 <= 0:
        return None
    best, best_cos = None, _LEAD_TURN
    for nxt in adj.get(cur, []):
        if nxt == prev:
            continue
        wx, wy = nxt[0] - cur[0], nxt[1] - cur[1]
        n2 = math.hypot(wx, wy)
        if n2 <= 0:
            continue
        cos = (vx * wx + vy * wy) / (n1 * n2)
        if cos > best_cos:
            best, best_cos = nxt, cos
    return best


def _extract_profiles(pymupdf, page, drawings, items, engine, np):
    """剖面规格表 → [{names, width, height, thickness, spec}]。

    排版规律（实测这类明细栏式剖面表都长这样）：
      · 宽度数字（120/100/60）横排，位于各剖面正下方、标签上方；
      · 高度数字（250/150/80/60）竖排，紧贴该剖面左侧；
      · 厚度数字（4/3/2.5）小号孤立字形，通常在剖面右侧或正上方。
    用「宽度数字"作为每个剖面的锚点，比用表格线/剖面轮廓稳得多
    （轮廓线会横跨多格，表格线常缺失）。"""
    page_h = page.rect.height
    labels = _profile_labels(items, page_h)
    if not labels:
        return []

    band, row_y = _profile_band(pymupdf, items, page)
    if band is None:
        return []

    raw = []
    for d in drawings:
        r = d.get("rect")
        if r is None or d.get("fill") is None:
            continue
        if not band.intersects(r):
            continue
        if not (1.0 <= r.width <= 40 and 1.0 <= r.height <= 40 and r.width * r.height >= 2):
            continue
        raw.append(pymupdf.Rect(r))
    glyphs = _merge_rects(pymupdf, raw)
    if not glyphs:
        return []

    hgroups = _group_rects(pymupdf, glyphs, vertical=False)
    width_cands = [g for g in hgroups
                   if 2 <= g["n"] <= 4 and g["rect"].height < 9
                   and g["rect"].width < 20 and g["rect"].y0 > row_y - 45]
    if not width_cands:
        return []

    # 每个标签配一个「宽度数字」锚点（标签框可能正好压住数字，不能用 x0 硬排序）
    used, anchors = set(), []
    for lab in labels:
        best, best_d = None, 1e9
        for i, g in enumerate(width_cands):
            if i in used:
                continue
            r = g["rect"]
            cx = (r.x0 + r.x1) / 2.0
            cy = (r.y0 + r.y1) / 2.0
            if not (lab["x0"] - 30 <= cx <= lab["x1"] + 120):
                continue
            if abs(cy - row_y) > 70:
                continue
            d = abs(cx - (lab["x0"] + lab["x1"]) / 2.0)
            if d < best_d:
                best, best_d = (i, g), d
        if best:
            used.add(best[0])
            anchors.append((lab, best[1]["rect"]))
    if not anchors:
        return []
    anchors.sort(key=lambda x: (x[1].x0 + x[1].x1) / 2.0)

    # ★ 整条剖面带只渲染一次：这张图有 2.8 万个矢量对象，逐块 get_pixmap(clip=…)
    #   每次都要重走一遍显示列表 —— 实测 30+ 块要 40s，整条带一次渲染不到 1s。
    try:
        pix = page.get_pixmap(matrix=pymupdf.Matrix(_CROP_ZOOM, _CROP_ZOOM),
                              alpha=False, clip=band)
        band_img = _img_from_pixmap(pix, np)
    except Exception:                                          # noqa: BLE001
        return []
    z = _CROP_ZOOM

    def crop(rect, pad=1.0):
        x0 = max(0, int((rect.x0 - pad - band.x0) * z))
        y0 = max(0, int((rect.y0 - pad - band.y0) * z))
        x1 = min(band_img.shape[1], int((rect.x1 + pad - band.x0) * z) + 1)
        y1 = min(band_img.shape[0], int((rect.y1 + pad - band.y0) * z) + 1)
        if x1 <= x0 or y1 <= y0:
            return None
        return band_img[y0:y1, x0:x1]

    centers = [(r.x0 + r.x1) / 2.0 for _lab, r in anchors]
    out = []
    for idx, (lab, wrect) in enumerate(anchors):
        cx = centers[idx]
        x_lo = (centers[idx - 1] + cx) / 2.0 if idx else cx - 60
        x_hi = (centers[idx + 1] + cx) / 2.0 if idx + 1 < len(centers) else cx + 70
        cell = [r for r in glyphs if x_lo <= (r.x0 + r.x1) / 2.0 <= x_hi]

        width = _first_num(crop, [(wrect, (0, 270, 90))], engine, np, 20, 2000)

        vcell = _group_rects(pymupdf, cell, vertical=True)
        hcands = [g for g in vcell
                  if 2 <= g["n"] <= 4 and g["rect"].width < 9
                  and g["rect"].height < 25
                  and (g["rect"].x0 + g["rect"].x1) / 2.0 < cx - 5]
        hcands.sort(key=lambda g: (g["rect"].x0 + g["rect"].x1) / 2.0, reverse=True)
        hrect = hcands[0]["rect"] if hcands else None
        height = (_first_num(crop, [(hrect, (270, 90))], engine, np, 10, 3000)
                  if hrect else None)

        # 厚度：只在本剖面自己的「格子」里找 —— 用全表字形会把相邻剖面的
        # 高度数字（如 250 的 "50"）误当成厚度（实测 120×250×4 被读成 120×250×50）。
        # 位置规律：要么在剖面中心右侧 22~80pt、要么在正上方（上下数字串竖排）。
        # ★ 竖排的多字形要整体认（60×60×2.5 的 "2.5" 是两行横躺数字，按单字形只能认出 2/5）。
        def _thick_zone(r):
            if not (1.5 <= min(r.width, r.height) and max(r.width, r.height) <= 13):
                return None
            if not (1.3 <= max(r.width, r.height) / max(0.1, min(r.width, r.height)) <= 2.9):
                return None
            if hrect is not None and (r & hrect).get_area() > 0:
                return None
            if (r & wrect).get_area() > 0:
                return None
            if r.y1 > row_y - 5:
                return None
            rcx = (r.x0 + r.x1) / 2.0
            rcy = (r.y0 + r.y1) / 2.0
            right = cx + 22 <= rcx <= cx + 80
            above = abs(rcx - cx) <= 16 and r.y1 <= row_y - 55
            if not (right or above):
                return None
            return min(abs(rcx - (cx + 45)) + abs(rcy - (row_y - 65)),
                       abs(rcx - cx) + abs(rcy - (row_y - 98)) * 1.2)

        stacks = sorted((d, gr["rect"]) for gr in vcell if gr["n"] >= 2
                        for d in [_thick_zone(gr["rect"])] if d is not None)
        singles = sorted((d, r) for r in cell
                         for d in [_thick_zone(r)] if d is not None)
        t_cands = ([(r, (270, 90, 0)) for _d, r in stacks[:1]]
                   + [(r, (0, 270)) for _d, r in singles[:2]])
        thickness = _first_num(crop, t_cands, engine, np, 0.4, 100)

        names = [n for n in re.split(r"[、,，/;；\s]+", lab["raw"][len(str(lab["sec"])):])
                 if n]
        holes = _count_holes(drawings, x_lo, x_hi, band.y0, row_y)
        wv = width["v"] if width else None
        hv = height["v"] if height else None
        tv = thickness["v"] if thickness and thickness["s"] >= 0.2 else None
        parts = [str(_fmt_num(x)) for x in (wv, hv) if x is not None]
        spec = "×".join(parts) if parts else ""
        if spec and tv is not None:
            spec = spec + "×" + _fmt_num(tv)
        out.append({"section": lab["sec"], "names": names,
                    "width": wv, "height": hv, "thickness": tv,
                    "spec": spec, "holes": holes,
                    "confidence": {"width": round(width["s"], 2) if width else 0.0,
                                   "height": round(height["s"], 2) if height else 0.0,
                                   "thickness": round(thickness["s"], 2) if thickness else 0.0}})
    return out


def _fmt_num(v):
    if v is None:
        return ""
    if abs(float(v) - round(float(v))) < 1e-6:
        return str(int(round(float(v))))
    return ("%.2f" % float(v)).rstrip("0").rstrip(".")


# ============================ 缓存 ============================

def _cache_path(pdf_path):
    try:
        from backend.bom_paths import resolve_result_dir, norm_path
        stem = os.path.splitext(os.path.basename(str(pdf_path)))[0].strip()
        return norm_path(os.path.join(resolve_result_dir(stem), "pdf_vector_facts.json"))
    except Exception:                                          # noqa: BLE001
        return ""


def _cache_key(pdf_path):
    try:
        st = os.stat(pdf_path)
        # ver（软版本）+ rule_fingerprint（源码改动）+ PDF 自己 mtime/size
        return "%s|%s|%s|%s" % (_FACTS_VER, _rule_fingerprint(),
                                int(st.st_mtime), int(st.st_size))
    except Exception:                                          # noqa: BLE001
        return ""


def _load_cache(pdf_path):
    path = _cache_path(pdf_path)
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if str(data.get("cache_key") or "") != _cache_key(pdf_path):
            return None
        facts = data.get("facts") or {}
        return facts if facts.get("source") == "pdf_vector" else None
    except Exception:                                          # noqa: BLE001
        return None


def _save_cache(pdf_path, facts):
    path = _cache_path(pdf_path)
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"cache_key": _cache_key(pdf_path), "facts": facts},
                      fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:                                          # noqa: BLE001
        pass


# ============================ 主入口 ============================


def cached_facts(pdf_path):
    """只读磁盘上已抽好的图面事实；没有 / 版本不符 → None，**绝不触发 OCR**。

    ★ 2026-11-03：复用闸门要用「现规则能不能算出真实数量」做判据，
      但那条链路在秒级复用路径里绝不能开图做 OCR，所以给个只读入口。
    """
    try:
        return _load_cache(pdf_path) or None
    except Exception:                                          # noqa: BLE001
        return None


def extract_facts(pdf_path, page_index=0, ocr_items=None, engine=None, log=None,
                  cancel_event=None, progress_cb=None, use_cache=True):
    """从矢量 PDF 抽一张「事实表」。

    参数：
      ocr_items   —— 已识别好的文字条目（[{t,x0,y0,x1,y1,s}]，页面 pt）。测试注入用；
                     给了就完全跳过 OCR（但仍走矢量剖面提取）。
      engine      —— 注入 OCR 引擎（测试/复用）；缺省用单例。
      progress_cb —— cb(frac∈[0,1], text)，调用方换算成绝对百分比。
    返回 facts dict；失败抛 PdfFactsUnavailable，取消抛 InterruptedError。
    """
    pymupdf = _pymupdf()
    _log = log if log is not None else []
    t_all = time.time()

    if use_cache and ocr_items is None:
        cached = _load_cache(pdf_path)
        if cached:
            _log.append("[pdf矢量] 命中事实缓存（标题/规格/尺寸无需重算）→ 省一次 OCR")
            return cached

    try:
        doc = pymupdf.open(str(pdf_path))
    except Exception as exc:                                   # noqa: BLE001
        raise PdfFactsUnavailable("打不开 PDF：%s: %s" % (type(exc).__name__, exc))
    try:
        if page_index < 0 or page_index >= len(doc):
            raise PdfFactsUnavailable("PDF 只有 %d 页，取不到第 %d 页" % (len(doc), page_index + 1))
        page = doc[page_index]
        page_w, page_h = page.rect.width, page.rect.height
        t_v = time.time()
        try:
            drawings = page.get_drawings()
        except Exception:                                      # noqa: BLE001
            drawings = []
        _log.append("[pdf矢量] 矢量对象 %d 个（读取 %.1fs）" % (len(drawings), time.time() - t_v))
        text_len = len((page.get_text("text") or "").strip())
        has_text = text_len >= 20

        _guard(cancel_event)
        if ocr_items is not None:
            items = [dict(it) for it in ocr_items]
            ocr_mode = "injected"
            _log.append("[pdf矢量] 使用注入的文字条目 %d 条（跳过 OCR）" % len(items))
        elif has_text:
            items = _text_layer_items(page)
            ocr_mode = "text_layer"
            _log.append("[pdf矢量] 检测到文字层（%d 字）→ 直接读 span，不做 OCR" % text_len)
        else:
            items = []
            ocr_mode = "rapidocr"
        if ocr_mode == "rapidocr":
            _log.append("[pdf矢量] 无文字层（全轮廓化）→ 整页 OCR %.0f×（det 最长边 %d）"
                        % (_OCR_ZOOM, _OCR_DET_SIDE))
            _pcb(progress_cb, 0.05, "整页 OCR（文字全轮廓化，需先认字）")
            _guard(cancel_event)
            np = _need("numpy", "OCR 图像数组")
            eng = engine or ocr_engine()
            pix = page.get_pixmap(matrix=pymupdf.Matrix(_OCR_ZOOM, _OCR_ZOOM), alpha=False)
            img = _img_from_pixmap(pix, np)
            t0 = time.time()
            items = _ocr_array(eng, img, _OCR_ZOOM, np)
            _log.append("[pdf矢量] 整页 OCR：%d 条（%.1fs）" % (len(items), time.time() - t0))
            _guard(cancel_event)

            # 标题栏小字再以 4× 精认一轮（版本 A.0 / 幅面 A3 / DIN ISO 标准号常漏）
            clip = _title_clip(pymupdf, page, items)
            if clip is not None:
                _pcb(progress_cb, 0.45, "标题栏小字精认（4×）")
                t_title = time.time()
                try:
                    pix2 = page.get_pixmap(matrix=pymupdf.Matrix(_TITLE_ZOOM, _TITLE_ZOOM),
                                           alpha=False, clip=clip)
                    img2 = _img_from_pixmap(pix2, np)
                    more = _ocr_array(eng, img2, _TITLE_ZOOM, np, dx=clip.x0, dy=clip.y0,
                                      min_score=0.45)
                    items = _merge_ocr_items(items, more)
                    _log.append("[pdf矢量] 标题栏精认：%d 条 → 合并后 %d 条（%.1fs）"
                                % (len(more), len(items), time.time() - t_title))
                except InterruptedError:
                    raise
                except Exception as exc:                       # noqa: BLE001
                    _log.append("[pdf矢量] 标题栏精认失败（不阻断）：%s: %s"
                                % (type(exc).__name__, str(exc)[:80]))

        _guard(cancel_event)
        _pcb(progress_cb, 0.7, "解析标题栏 / 标注 / 尺寸")
        title = _extract_title(items)
        dims = _extract_dimensions(items)
        _od = (title.get("overall_dims") or {})
        if _od:
            dims.update({"product_width": _od.get("width"),
                         "product_depth": _od.get("depth"),
                         "product_height": _od.get("height")})
        callouts, features, fasteners = _extract_callouts(items, page_w, page_h)

        profiles = []
        prof_band, _prof_row_y = _profile_band(pymupdf, items, page)
        if drawings:
            _pcb(progress_cb, 0.8, "剖面规格表：矢量字形认宽/高/厚")
            try:
                np = _need("numpy", "OCR 图像数组")
                eng = engine or ocr_engine()
                profiles = _extract_profiles(pymupdf, page, drawings, items, eng, np)
                _log.append("[pdf矢量] 剖面规格：%d 组%s"
                            % (len(profiles),
                               "（" + "；".join("%s=%s/%d孔"
                                               % ("/".join(p["names"]), p["spec"] or "?",
                                                  p.get("holes") or 0)
                                               for p in profiles) + "）" if profiles else ""))
            except InterruptedError:
                raise
            except PdfFactsUnavailable as exc:
                _log.append("[pdf矢量] 剖面规格跳过（OCR 不可用）：%s" % exc)
            except Exception as exc:                           # noqa: BLE001
                _log.append("[pdf矢量] 剖面规格提取失败（不阻断）：%s: %s"
                            % (type(exc).__name__, str(exc)[:80]))

        if fasteners and drawings:
            try:
                _fastener_leads(drawings, fasteners, None if prof_band is None else
                                (prof_band.x0, prof_band.y0, prof_band.x1, prof_band.y1))
                _log.append("[pdf矢量] 紧固件引线：%s"
                            % "；".join("%s→%d 端点" % (f["spec"], len(f.get("leads") or []))
                                       for f in fasteners))
            except Exception as exc:                           # noqa: BLE001
                _log.append("[pdf矢量] 紧固件引线失败（不阻断）：%s: %s"
                            % (type(exc).__name__, str(exc)[:80]))

        kept = [{"t": it["t"], "x0": round(it["x0"], 1), "y0": round(it["y0"], 1),
                 "x1": round(it["x1"], 1), "y1": round(it["y1"], 1)}
                for it in items if it.get("s", 1.0) >= _OCR_MIN_SCORE][:400]

        facts = {
            "source": "pdf_vector",
            "ver": _FACTS_VER,
            "page": {"index": page_index, "count": len(doc),
                     "width": round(page_w, 2), "height": round(page_h, 2),
                     "has_text_layer": has_text, "text_chars": text_len},
            "vector": {"paths": len(drawings)},
            "ocr": {"mode": ocr_mode, "items": len(items), "zoom": _OCR_ZOOM},
            "title": title,
            "dimensions": dims,
            "profiles": profiles,
            # 剖面表那条带（pt）：建 BOM 时用它把「2侧柱」这类表头排除在节点标注之外
            "profile_band": ([] if prof_band is None else
                             [round(prof_band.x0, 1), round(prof_band.y0, 1),
                              round(prof_band.x1, 1), round(prof_band.y1, 1)]),
            "callouts": callouts,
            "features": features,
            "fasteners": fasteners,
            "text_items": kept,
        }
        _log.append("[pdf矢量] 事实：标题「%s」/ 尺寸 %s / 标注 %d / 剖面 %d / 紧固件 %d（%.1fs）"
                    % (title.get("name") or "?", dims or {}, len(callouts), len(profiles),
                       len(fasteners), time.time() - t_all))
        if use_cache and ocr_mode != "injected":
            _save_cache(pdf_path, facts)
        _pcb(progress_cb, 1.0, "图纸事实提取完成")
        return facts
    finally:
        try:
            doc.close()
        except Exception:                                      # noqa: BLE001
            pass


def _title_clip(pymupdf, page, items):
    """标题栏区域：以「名称/Name」标签为锚点，取右下方整块。找不到返回 None。"""
    anchor = None
    for it in items:
        t = _norm_text(it.get("t"))
        if t in ("名称Name", "名称", "Name", "部件名称Name", "图样名称Name"):
            anchor = it
            break
    if anchor is None:
        # 退一步：右下角有「图号/Code」也行（有的图没有名称栏）
        for it in items:
            if "图号" in _norm_text(it.get("t")) and it["x0"] > page.rect.width * 0.4:
                anchor = it
                break
    if anchor is None:
        return None
    x0 = max(0.0, anchor["x0"] - 14)
    y0 = max(0.0, anchor["y0"] - 22)
    x1 = page.rect.width - 2
    y1 = page.rect.height - 2
    if x1 - x0 < 120 or y1 - y0 < 60:
        return None
    return pymupdf.Rect(x0, y0, x1, y1)


def render_page_image(pdf_path, out_path, page_index=0, zoom=1.6):
    """整页渲染成 PNG（给 AI 复核用 —— 视觉接口要的是文件路径，不是 numpy 数组）。

    2026-10-31：1.6×（A2 → 约 2694×1906）足够看清部件标注，又不至于让 VLM
    预填充过久；失败返回 ''，由调用方决定是否跳过复核。"""
    pymupdf = _pymupdf()
    try:
        doc = pymupdf.open(str(pdf_path))
        try:
            if page_index < 0 or page_index >= len(doc):
                return ""
            page = doc[page_index]
            os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
            pix = page.get_pixmap(matrix=pymupdf.Matrix(float(zoom), float(zoom)), alpha=False)
            pix.save(str(out_path))
            return str(out_path)
        finally:
            doc.close()
    except Exception:                                          # noqa: BLE001
        return ""


__all__ = ["PdfFactsUnavailable", "extract_facts", "ocr_engine", "render_page_image"]
