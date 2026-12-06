# -*- coding: utf-8 -*-
"""款式方案总图解析（散标注 → BOM 行）——「26款大配饰屋(1)」这类图纸的专用路径。

★ 为什么需要这条路径（2026-10-20 实测立论）
------------------------------------------------
家具厂的「款式方案总图」长这样：**一张 DWG 里排 20~30 个图框，每个图框一款**，
框内**没有明细表**（既没有 ATTRIB，也没有表头+数据行的表格结构），
部件信息以**散标注**形式写在视图旁边：

    主视图 / 俯视图 / A-A剖面图      ← 视图名（噪声）
    25*25*1.2双面双排A柱             ← 构件 + 规格（真信息）
    1.0冷板折弯                      ← 规格 + 工艺（真信息）
    喷塑银灰色                       ← 表面处理（真信息）
    2026.10.07                       ← 日期（噪声）
    A7                               ← 款式角标（图号栏，噪声但是身份线索）

旧的三条路径在这类图纸上**结构性失效**，原因各不相同（实测）：
  ① ②b 属性块直读 → 0 行（真实 ATTRIB 为空，这图压根没用属性块承载明细）；
  ② ②b-2 全图文本 BOM → 3 行垃圾（跨 25 框混成一团，只捞到 A22/A11/A8 三个角标）；
  ③ ③ AI 语义层 → 喂图 4xx（当前模型 qwen38-27b-fp8 是**纯文本模型**不支持图片），
     降级纯文本后拿到「全图混在一起的 120 条文字」，跨框污染。
更糟的是 ② 的 3 行垃圾里 A22 恰好带 code+spec → `_attr_useful > 0` →
**AI 语义层被整个跳过** → 最终 0 部件。

本模块提供第四条路径：**逐图框收割散标注 → 还原成与明细表同构的 rows**。
产出物直接喂给下游 `cad_multi_product_parts`（它只认 rows 的结构，不关心 rows 怎么来的）。

★★ 核心口径：同一款式组 = 同一角标族
------------------------------------------------
实测版面（26款大配饰屋(1).dwg，25 个图框）：

    上排： [框1 A0 大框]        [框7 A1][框8 A3][框14 A4][框19 A5][框23 A6]
    下排： [框0 A7][框2 A8][框3][框4][框5 A11][框6]  [框9 A14]...[框24 A30]

  · **款式号**在图框右下角（标题栏「图号」栏），形如 A0/A7/A11/A24/A27/0/BT-14。
    A27/0 说明是「款式号/页码」两级编号 —— 同款式的多页共用款式号前缀。
  · **无角标的框**（框3/框4/框6）图号栏是空的 → 按**同一横带内向左就近**归属
    （CAD 惯例：续图/附页跟在主图之后；框3/框4→A8，框6→A11）。
  · 用户口径「同一列就是一组」= **同一款式组 = 同一角标族**，不是 25 个独立产品。

★★ 为什么角标必须靠「位置」而不是「内容」识别
------------------------------------------------
`_drawing_no_from_texts`（cad_frames）按「右下 45%×30% 投票」取图号，在这张图上
抓到的却是标题栏外的一串淘宝 URL 碎片 `EzkFdxC2dBPytw1LJ5NqvbZ-bEqkYSK4BjcaoN2`
（长≥5 且数字≥3 → 恰好过了 `_TB_TOKEN_PAT` 的门槛）→ products 变成 1 个、图号是那串乱码。

本模块的取法（**已实测 21/25 框稳定命中**）：
    框**内** 且 fx>0.75 且 fy<0.25 的位置，找形如 `^[A-Z]{1,3}[0-9]{1,3}(/[0-9]+)?$` 的 token
    → A0 / A11 / A24 / A27/0 / BT-14
注意不能沿用 `_TB_SHEET_PAT`（`^[AB][0-4][+]?$`）—— 它把 A0/A1/A3/A4 当成图幅号排除了，
而这里 A0..A30 恰恰是**款式号**。
⚠ 判定必须**先确认文字落在本框内**（绝对坐标），否则别的框的角标会被算进来
  （实测踩过：漏了这步 → 25 框全被判成同一个款式）。

★★ 散标注的分类口径（确定性，不依赖模型）
------------------------------------------------
每条散标注按下列顺序判类（先命中先定），全部是**纯规则**：
  ① 视图名 / 剖切标记 / 日期 / URL / 图幅号 / 表头词 → **噪声**，丢弃；
  ② 表面处理词（喷塑/转印/木纹/包面/油漆…）→ 归到框级 `surface_treatment`；
  ③ 工艺/注记（折弯/制作/加强/拉铆/通孔/内凹…）→ 归到框级 remark；
  ④ 含尺寸的构件标注（25*25*1.2双面双排A柱 / 1.0冷板 / 5mm银镜860*115）→ **一行**：
     name=构件名、spec=规格串、material=材质词（冷板/方管/密度板/银镜/钢筋…）；
  ⑤ 纯构件名（顶椽子/侧梁/地柜/立柱连杆/屋顶网片…）→ **一行**：name=构件名；
  ⑥ 其余（说明性长句）→ 归到框级 remark。

④⑤ 产出的行与 `_build_attr_row`（cad_text）**完全同构**，下游零改动即可消费。
"""

import re


# ==========================================================================
# 噪声词表
# ==========================================================================

# 视图名 / 剖面名 —— 不是部件，是"这张图画的是哪个方向"
_VIEW_WORDS = (
    "主视图", "俯视图", "侧视图", "左视图", "右视图", "后视图", "底视图",
    "轴测图", "立体图", "透视图", "示意图", "端面图", "剖面图", "剖视图",
    "详图", "局部放大", "放大图", "节点图", "大样",
)

# 工艺/注记关键词（命中即归 remark，不单独成部件行）
_PROCESS_WORDS = (
    "折弯", "制作", "加强", "拉铆", "铆", "通孔", "开槽", "内凹", "加焊", "焊接",
    "打安装螺丝", "安装螺丝", "方便穿线", "到底", "留槽", "留孔", "出线孔",
    "穿线孔", "密缝", "缝隙", "间距", "均匀", "现场", "盖着", "包面",
    "编制网", "铁丝方向", "方向相反", "不封口", "两端都有", "两侧都有",
    "左上", "右上", "外加", "其余均", "填充处",
    "LOGO", "logo",
)

# 表面处理（材质/表面工艺）关键词 → 归框级 surface_treatment
_SURFACE_WORDS = (
    "喷塑", "喷漆", "烤漆", "转印", "木纹", "包面", "绒布", "油漆", "银灰色",
    "电泳", "拉丝", "镜面", "仿木", "原木", "免漆",
)

# 材质词（用于从构件标注里拆材质）—— 长的排前面，先匹配到最长的
_MATERIAL_WORDS = (
    "冷轧板", "镀锌板", "密度板", "多层板", "亚克力", "冷板", "方管", "钢管",
    "圆管", "角钢", "槽钢", "扁钢", "方钢", "钢板", "铝板", "银镜",
    "PVC", "ABS", "钢筋", "圆钢", "玻璃", "岩板", "大理石", "铝",
    "镜", "钢", "铁", "锌", "管", "板", "木", "绒", "布", "藤",
)

# 表头词（明细表/配件表的列名，不算部件）
_HEADER_WORDS = (
    "配件图号", "配件数量", "配件", "图号", "代号", "序号", "项次",
    "名称", "品名", "规格", "材质", "材料", "单位", "数量", "备注",
    "打样批准", "设计人电话", "设计人", "审核人", "校对人", "批准人",
    "版本号", "版次", "图纸名称", "日期", "比例",
)

# 尺寸串：25*25*1.2 / 30*30*1.0 / 5mm / 1.0 / 180*50 / 860*115
_DIM_RE = re.compile(
    r"\d+(?:\.\d+)?"
    r"(?:\s*[*x×X]\s*\d+(?:\.\d+)?)*"
    r"(?:\s*(?:mm|MM|cm|CM|m|M))?")
# 孔径：Ø8 / Φ8 / φ6
_HOLE_RE = re.compile(r"[ØΦφ]\s*\d+(?:\.\d+)?")
# 螺纹：M6 / M8
_THREAD_RE = re.compile(r"M\d+(?:\*\d+)?")

# 纯日期
_DATE_RE = re.compile(r"^\d{4}[.\-/]\d{1,2}[.\-/]\d{1,2}$")
# 款式角标：A0 / A11 / A24 / A27/0 / A30（注意**不含** BT-14 这种带 dash 的）
_SHEET_CODE_RE = re.compile(r"^[A-Z]{1,3}\d{1,3}(?:/\d+)?$")
# 带 dash 的款式副号（BT-14 这类）：不进 _SHEET_CODE_RE，但也是角标噪声，不能当部件
_SHEET_CODE_DASH_RE = re.compile(r"^[A-Z]{1,3}-\d{1,3}$")
# 图幅号（噪声）：A1+ / A0+ / B4（仅用于 _is_noise 排除正文噪声，框内角标识别不套它）
_SHEET_SIZE_RE = re.compile(r"^[AB][0-4][+]?$", re.I)

# 真正构成「一个部件」所必需的构件名词（至少含其一才算独立部件行）。
# 用于剔除「1.0冷板 / 冷板折弯 / 1.8冷板」这类**纯材质/工艺碎片**（无构件名词 → 不是部件）。
# ★ 不含「板/孔/通/筋」：它们是材质词或加工细节，单独出现时不构成部件名。
# ★ 含「管/镜/框/柱/梁…」：方管/银镜/边框/立柱 等是真实构件。
_COMP_NOUNS = (
    "柱", "梁", "柜", "片", "套", "盘", "框", "杆", "网", "架", "门", "腿", "脚",
    "座", "墙", "顶", "椽", "连杆", "镜", "槽", "垫", "管", "丝", "轴", "销", "钉",
    "螺栓", "螺母", "合页", "滑轨", "拉手", "锁", "铰链", "层板", "五金", "配饰",
    "手镯", "手链", "平", "正", "侧", "端", "转角", "斜面", "边框", "卡槽",
)
# URL
_URL_RE = re.compile(r"https?://|www\.|taobao|\.com/|\.htm\?|item\.htm", re.I)
# 剖切标记：孤立的 A / B / C
_CUT_MARK_RE = re.compile(r"^[A-C]$")
# 纯数字/符号（尺寸串，不是构件）
_PURE_NUM_RE = re.compile(r"^[\d.\-*/×x\s]+$")


# ==========================================================================
# ① 款式角标识别
# ==========================================================================

def frame_sheet_code(texts, frame):
    """取图框右下角的款式角标（A0/A11/A27/0/BT-14），取不到返回 ""。

    ★ 口径（实测 21/25 框命中，26款大配饰屋(1).dwg）：
      位置：文字**落在本框内**（绝对坐标判定）且 fx>0.75 且 fy<0.25
            （框内右下角 ≈ 标题栏「图号」栏）；
      形态：`^[A-Z]{1,3}[0-9]{1,3}(/[0-9]+)?$`。
    ⚠ 不能用 cad_frames._TB_SHEET_PAT（`^[AB][0-4][+]?$`）—— 它把 A0/A1/A3/A4
      当图幅号排除，而这里 A0..A30 恰恰是款式号。
    ⚠ 必须先做**框内绝对判定**：漏了这步会把别的框的角标算进来
      （实测踩过：25 框全被判成同一个款式）。

    texts：prepared["texts"]（元素含 text + pos）
    frame：图框 dict（x0/y0/x1/y1）
    """
    if not frame:
        return ""
    x0 = float(frame.get("x0", 0))
    y0 = float(frame.get("y0", 0))
    x1 = float(frame.get("x1", 0))
    y1 = float(frame.get("y1", 0))
    w = (x1 - x0) or 1.0
    h = (y1 - y0) or 1.0
    best = None
    for t in texts or []:
        pos = t.get("pos") or [None, None]
        if len(pos) != 2 or pos[0] is None:
            continue
        s = str(t.get("text") or "").strip()
        if not s or not _SHEET_CODE_RE.match(s):
            continue
        # ★ 2026-10-20 修复：方案总图里 A0..A30 是**款式号**，不是图幅号。
        #   旧版在这里套用 cad_frames._TB_SHEET_PAT（把 A0/A1/A3/A4 当图幅号排除），
        #   导致框1(A0)/框7(A1)/框8(A3)/框14(A4) 的款式号被误杀 → 错归到 A8 组。
        #   方案总图上下文里「框内右下角 + _SHEET_CODE_RE 形态」就是款式角标，
        #   **绝不再用 _SHEET_SIZE_RE 过滤**（该正则仍保留给 _is_noise 排除正文噪声）。
        px, py = float(pos[0]), float(pos[1])
        # ★ 必须落在本框内（绝对判定）
        if not (x0 - 2 <= px <= x1 + 2 and y0 - 2 <= py <= y1 + 2):
            continue
        fx = (px - x0) / w
        fy = (py - y0) / h
        if not (fx > 0.75 and fy < 0.25):
            continue
        # 同一区域多个候选时，取最靠右下角的那个（离「图号」栏最近）
        score = (fx, -fy)
        if best is None or score > best[0]:
            best = (score, s)
    return best[1] if best else ""


def sheet_code_group(code):
    """款式角标 → 款式组键（同一款式号/不同页码归一组）。

    A27/0 与 A27/1 → 'A27'；BT-14 → 'BT-14'；A0 → 'A0'。
    """
    c = str(code or "").strip()
    if not c:
        return ""
    return c.split("/")[0].strip()


# ==========================================================================
# ② 散标注分类
# ==========================================================================

def _is_noise(text):
    """纯噪声（视图名/日期/URL/剖切标记/图幅号/表头词）→ True。"""
    t = re.sub(r"[\s\r\n\t]+", "", str(text or ""))
    if not t:
        return True
    if _DATE_RE.match(t):
        return True
    if _URL_RE.search(t):
        return True
    if _CUT_MARK_RE.match(t):
        return True
    if _SHEET_SIZE_RE.match(t):
        return True
    # 视图名（含 "A-A剖面图" 这种带前缀的）
    for w in _VIEW_WORDS:
        if w in t:
            return True
    # 表头词（明细表/配件表的列名）
    for w in _HEADER_WORDS:
        if t == w:
            return True
    # 纯数字尺寸（不是构件）
    if _PURE_NUM_RE.match(t):
        return True
    return False


def _has_surface_word(text):
    return any(w in text for w in _SURFACE_WORDS)


def _has_process_word(text):
    return any(w in text for w in _PROCESS_WORDS)


def _split_material(text):
    """从标注里拆出材质词（冷板/方管/密度板/银镜/钢筋…），取最长的一个。"""
    hit = ""
    for w in _MATERIAL_WORDS:
        if w in text and len(w) > len(hit):
            hit = w
    return hit


def _split_spec_and_name(text):
    """把「25*25*1.2双面双排A柱」拆成 (name, spec, material)。

    规则：
      · 先摘出尺寸串（含 * 号 / mm 单位 / Ø 孔径 / M 螺纹）→ spec；
      · 再摘材质词 → material；
      · 剩下的是构件名 → name（**保留材质词**：屋顶方管 的 name 就该是「屋顶方管」，
        材质另开一列，估价按材质走重量）；
      · name 为空时用 material 兜底（"30*30*1.0方管" → name=方管）；
      · name 为空且无 material 时留空（调用方按「无法成行」丢弃）。

    抽不出尺寸也没有材质时返回 (原文本, "", "") —— 调用方按「纯构件名」处理。
    """
    s = str(text or "").strip()
    if not s:
        return "", "", ""
    specs = []
    # 孔径 / 螺纹 先摘（Ø8孔*2 / M6拉铆）
    for rx in (_HOLE_RE, _THREAD_RE):
        for m in rx.finditer(s):
            specs.append(m.group(0).replace(" ", ""))
    masked = s
    for rx in (_HOLE_RE, _THREAD_RE):
        masked = rx.sub(" ", masked)
    dim = _DIM_RE.search(masked)
    if dim:
        d = dim.group(0).strip()
        if d:
            specs.append(d)
    material = _split_material(s)
    # name = 去掉尺寸后的剩余（**保留材质词**）
    rest = masked
    if dim:
        rest = rest.replace(dim.group(0), " ")
    rest = re.sub(r"[\s]+", "", rest)
    # 去掉残留的符号/数字（尺寸串可能只摘到一部分）
    rest = re.sub(r"[\d.\-*/×xØΦφ]+", "", rest)
    name = rest.strip()
    if not name and material:
        name = material
    spec = " ".join(sp for sp in specs if sp).strip()
    return name, spec, material


def _is_real_part_name(name, material):
    """拆出的 name 是否对应一个真实部件（而非纯材质/工艺碎片）。

    判据：name 至少含一个构件名词（_COMP_NOUNS）。
      · 「1.0冷板」「冷板折弯」→ 只含材质(冷板)+工艺(折弯)，无构件名词 → False（噪声）；
      · 「立柱连杆」「屋顶方管」「边框9多层板」「银镜」→ 含 连杆/管/框/镜 → True（部件）。
    这条过滤是 26款大配饰屋(1) 实测立论的：散标注里大量「1.0冷板/1.8冷板」是材质注记，
    硬当成部件会污染 BOM。
    """
    n = (name or "").strip()
    if not n:
        return False
    return any(c in n for c in _COMP_NOUNS)


def _is_pure_part_name(text):
    """纯构件名（顶椽子/侧梁/地柜/立柱连杆…）→ True。

    判据：不含数字、不含工艺/表面词、长度 2~8 字、至少含 1 个汉字。
    """
    t = re.sub(r"[\s\r\n\t]+", "", str(text or ""))
    if len(t) < 2 or len(t) > 8:
        return False
    if not re.search(r"[\u4e00-\u9fff]", t):
        return False
    if re.search(r"[\d]", t):
        return False
    if _has_surface_word(t) or _has_process_word(t):
        return False
    if any(w in t for w in _VIEW_WORDS):
        return False
    if any(w == t for w in _HEADER_WORDS):
        return False
    return True


def classify_annotations(texts):
    """一框内的散标注 → (rows, surface, remarks)。

    rows：与 cad_text._build_attr_row 同构的行列表（name/code 至少一个非空）。
    surface：框级表面处理（喷塑银灰色 / 木纹转印 / 全部灰色绒布包面 …）。
    remarks：框级工艺/注记。

    ★ 分类顺序（先命中先定）：
      ① 噪声（视图名/日期/URL/剖切标记/图幅号/表头词）→ 丢；
      ② 表面处理词 → surface；
      ③ 工艺/注记词 → remarks；
      ④ 含尺寸的构件标注 → 一行（name+spec+material）；
      ⑤ 纯构件名 → 一行（name）；
      ⑥ 其余长句 → remarks。
    """
    rows = []
    surface = ""
    remarks = []
    seen = set()
    # 去掉「日期/批号前缀」（如 `25.02.28:手链盘加盖布` → `手链盘加盖布`），
    # 否则部件名会被前缀污染成 `:手链盘加盖布`。
    _DATE_PREFIX_RE = re.compile(r"^\d{2,4}[.\-/]\d{1,2}[.\-/]\d{1,2}\s*[:：]?\s*")
    for raw in texts or []:
        t = re.sub(r"[\s\r\n\t]+", " ", str(raw or "")).strip()
        if not t:
            continue
        t = _DATE_PREFIX_RE.sub("", t).strip()
        if not t or _is_noise(t):
            continue
        # 角标本身不是部件（已由调用方单独取走，这里再兜一层）：
        # 普通款号 A0/A11/A27/0 + 带 dash 副号 BT-14（前者过 _SHEET_CODE_RE，后者过 _SHEET_CODE_DASH_RE）
        if (_SHEET_CODE_RE.match(t) and len(t) <= 6) or _SHEET_CODE_DASH_RE.match(t):
            continue
        if _has_surface_word(t):
            if len(t) <= 24 and t not in surface:
                surface = (surface + " " + t).strip() if surface else t
            continue
        if _has_process_word(t):
            if t not in remarks:
                remarks.append(t)
            continue
        name, spec, material = _split_spec_and_name(t)
        if name or spec:
            # ★ 纯材质/工艺碎片（"1.0冷板"/"冷板折弯"，无构件名词）→ 不是部件，丢弃
            if not _is_real_part_name(name, material):
                continue
            key = (name, spec)
            if key in seen:
                continue
            seen.add(key)
            rows.append({"name": name, "spec": spec,
                         "material": material, "remark": ""})
            continue
        if _is_pure_part_name(t):
            if t in seen:
                continue
            seen.add(t)
            rows.append({"name": t, "spec": "", "material": "", "remark": ""})
            continue
        if len(t) <= 60 and t not in remarks:
            remarks.append(t)
    return rows, surface, remarks


# ==========================================================================
# ③ 逐框 → 款式组（产品）
# ==========================================================================

_TEXTS_ARRAY_CACHE = {}


def _texts_arrays(texts):
    """texts → (xs, ys, strs)；按 id 缓存，避免每框重建数组。"""
    if not texts:
        return None
    key = id(texts)
    hit = _TEXTS_ARRAY_CACHE.get(key)
    if hit is not None and hit[0] == len(texts):
        return hit[1]
    import numpy as _np
    xs, ys, strs = [], [], []
    for t in texts:
        pos = t.get("pos") or [None, None]
        if len(pos) != 2 or pos[0] is None:
            continue
        s = str(t.get("text") or "").strip()
        if not s:
            continue
        try:
            xs.append(float(pos[0]))
            ys.append(float(pos[1]))
        except Exception:                              # noqa: BLE001
            continue
        strs.append(s)
    out = (_np.asarray(xs, dtype="float64"), _np.asarray(ys, dtype="float64"), strs)
    if len(_TEXTS_ARRAY_CACHE) > 4:
        _TEXTS_ARRAY_CACHE.clear()
    _TEXTS_ARRAY_CACHE[key] = (len(texts), out)
    return out


def _texts_in_frame(texts, frame, tol=2.0):
    """落在图框矩形内的文字 → [str]（保持出现顺序）。"""
    if not frame:
        return []
    x0 = float(frame.get("x0", 0))
    y0 = float(frame.get("y0", 0))
    x1 = float(frame.get("x1", 0))
    y1 = float(frame.get("y1", 0))
    # ★ 2026-11-14：向量化。原来逐条 float() 转换，504 框 × 26416 条 = 1300 万次
    #   Python 调用，py-spy 直接停在 427 行。改成一次 numpy mask（语义一字不变：
    #   落在 [x0-tol, x1+tol] × [y0-tol, y1+tol] 内、且文字非空）。
    arr = _texts_arrays(texts)
    if arr is None:
        return []
    xs, ys, strs = arr
    if not len(xs):
        return []
    mask = ((xs >= x0 - tol) & (xs <= x1 + tol)
            & (ys >= y0 - tol) & (ys <= y1 + tol))
    return [strs[i] for i in mask.nonzero()[0]]


def extract_scheme_products(prepared, frames, log=None):
    """款式方案总图 → products（每个款式组一个 product，rows 与明细表同构）。

    返回 (products, info)：
      products —— [{drawing_no, name, material, scale, version, process_route,
                    surface_treatment, rows, row_count, dims, texts, frame, ...}]
      info —— {"sheet_codes": {...}, "frame_groups": [...], "orphans": [...], "notes": [...]}

    分组口径（用户「同一列就是一组」= 同一款式组）：
      ① 逐框取款式角标 → 款式组键 = 角标去页码（A27/0 → A27）；
      ② 无角标的框（续图/附页，图号栏空）按**同一横带内向左就近**归属
         （CAD 惯例：续图跟在主图之后；26款实测：框3/框4→A8，框6→A11）；
      ③ 同组所有框的 rows 合并 → 该款式产品的明细。
    """
    log = log if log is not None else []
    frames = frames or []
    if not frames:
        return [], {"sheet_codes": {}, "frame_groups": [], "orphans": [], "notes": []}

    texts = prepared.get("texts") or []

    # ③-1 逐框取角标
    codes = {}
    for i, fr in enumerate(frames):
        codes[i] = frame_sheet_code(texts, fr)

    def _cx(i):
        fr = frames[i]
        return (float(fr.get("x0", 0)) + float(fr.get("x1", 0))) / 2.0

    def _cy(i):
        fr = frames[i]
        return (float(fr.get("y0", 0)) + float(fr.get("y1", 0))) / 2.0

    def _h(i):
        fr = frames[i]
        return max(1.0, float(fr.get("y1", 0)) - float(fr.get("y0", 0)))

    # ③-2 无角标框 → 同一横带内向左就近归属
    owner = {}
    for i in range(len(frames)):
        if codes.get(i):
            owner[i] = sheet_code_group(codes[i])
    orphans = []
    for i in range(len(frames)):
        if owner.get(i):
            continue
        # 同一横带：中心 y 差小于带内框高（放宽到 2 倍，允许带高差）
        cands = [j for j in range(len(frames))
                 if codes.get(j) and j != i
                 and abs(_cy(j) - _cy(i)) < 2.0 * max(_h(j), _h(i))]
        pick = None
        for j in cands:
            if _cx(j) <= _cx(i):                 # 左边优先
                if pick is None or _cx(j) > _cx(pick):
                    pick = j
        if pick is None and cands:              # 左边没有就取最近的一个
            pick = min(cands, key=lambda j: abs(_cx(j) - _cx(i)))
        if pick is not None:
            owner[i] = sheet_code_group(codes[pick])
            orphans.append((i, codes[pick]))

    # ③-3 逐框收割 rows，按款式组聚合
    groups = {}
    order = []
    for i, fr in enumerate(frames):
        key = owner.get(i) or ("__no_code_%d" % i)
        g = groups.get(key)
        if g is None:
            g = {"key": key, "frames": [], "codes": [], "rows": [],
                 "surface": "", "remarks": [], "texts": []}
            groups[key] = g
            order.append(key)
        g["frames"].append(i)
        if codes.get(i):
            g["codes"].append(codes[i])
        ftexts = _texts_in_frame(texts, fr)
        rows, surface, remarks = classify_annotations(ftexts)
        for r in rows:
            r["_frame_index"] = i
            # 框级 remark 挂到该框的行上（不跨框合并，避免张冠李戴）
            if remarks:
                r["remark"] = " / ".join(remarks[:3])
        g["rows"].extend(rows)
        g["texts"].extend(ftexts)
        if surface and not g["surface"]:
            g["surface"] = surface
        for r in remarks:
            if r not in g["remarks"]:
                g["remarks"].append(r)

    # ③-4 组 → product
    products = []
    for key in order:
        g = groups[key]
        if not g["rows"] and not g["surface"]:
            continue
        first = frames[g["frames"][0]]
        rows = []
        for r in g["rows"]:
            # ★ 注款式组前缀 code（"A7-1"/"A27-1"）：
            #   ① 触发下游 _cad_apply_mingxi_rules 的「图号同前缀→自制」判定；
            #   ② part_no 落到 code，避免被 _cad_apply_no_code_buy 的「无图号=外购」误杀
            #      （方案总图散标注描述的都是本厂出图的自制构件，不是买来的成品/标准件）。
            #   无角标的孤儿组（__no_code_N）不注 code，如实交给默认口径。
            _code = ""
            if not key.startswith("__"):
                _code = "%s-%d" % (key, len(rows) + 1)
            rows.append({
                "block_name": "",
                "count": 1,
                "_src": "scheme",
                "name": r.get("name", ""),
                "code": _code,
                "material": r.get("material", ""),
                "spec": r.get("spec", ""),
                "unit": "",
                "remark": r.get("remark", ""),
                "edge": "",
                "edge_code": "",
                "grain": "",
                "hardware": "",
                "weight": "",
                "qty": 1,
                "_seq": str(len(rows) + 1),
                "_frame_index": r.get("_frame_index", g["frames"][0]),
            })
        products.append({
            "outline": None,
            "thickness_mm": None,
            "drawing_no": key,
            "name": ("款式 %s" % key) if not key.startswith("__") else "",
            "material": "",
            "scale": "",
            "version": "",
            "process_route": " / ".join(g["remarks"][:2]) if g["remarks"] else "",
            "surface_treatment": g["surface"],
            "rows": rows,
            "row_count": len(rows),
            "dims": [],
            "texts": g["texts"],
            "frame": first,
            "frame_block": str(first.get("name") or ""),
            "_scheme_codes": g["codes"],
            "_scheme_frames": g["frames"],
        })

    info = {
        "sheet_codes": {str(i): codes[i] for i in codes},
        "frame_groups": [{"key": k, "codes": groups[k]["codes"],
                          "frames": groups[k]["frames"],
                          "rows": len(groups[k]["rows"])} for k in order],
        "orphans": orphans,
        "notes": [],
    }
    log.append("[方案总图] 款式组 %d 个（角标命中 %d/%d 框，续图归属 %d 框）→ %d 行部件"
               % (len(products), sum(1 for i in codes if codes[i]), len(frames),
                  len(orphans), sum(p["row_count"] for p in products)))
    return products, info


# ==========================================================================
# ④ 判定「这是不是方案总图」
# ==========================================================================

def looks_like_scheme_drawing(products, frames, attrs=None, prepared=None):
    """判定当前图纸是否属于「款式方案总图」类 → True/False。

    判据（全部来自实测，宁可漏判不可误判 —— 误判会把普通图纸的明细表顶掉）：
      ① 图框数 ≥ 3（单框图纸走旧路径）；
      ② 属性块**没有**有效明细行（attrs 为空，或没有一行带 name+spec）；
      ③ 至少 2 个图框能取到款式角标（A0/A11/A27/0 形态）；
      ④ 散标注密度足够（平均每框 ≥ 2 条非噪声标注）—— 空图框不算方案图。
    """
    frames = frames or []
    if len(frames) < 3:
        return False
    # ★ 2026-11-14（YD108B 实测）：开料/排版类图纸会把图块当成图框，实测出 504 框，
    #   于是「逐框 × 全图文字」变成 504×26416 的 O(n²)，白吃 200s，还造出 504 个空产品
    #   （最终仍是 1 个部件、0 个装配结构 = 用户说的「解析不出来」）。方案总图实测 5~30 框，
    #   超过 60 框一律判为不是方案图 —— 宁可漏判（退回旧路径），不可误判（空转 + 幽灵产品）。
    if len(frames) > 60:
        return False
    # ② 属性块有效性
    if attrs:
        useful = 0
        for r in attrs:
            if not isinstance(r, dict):
                continue
            if str(r.get("name") or "").strip() and (
                    str(r.get("spec") or "").strip() or str(r.get("code") or "").strip()):
                useful += 1
        if useful >= 2:
            return False          # 有正经明细表 → 不是方案总图，走旧路径
    texts = (prepared or {}).get("texts") or []
    n_code = 0
    n_anno = 0
    for fr in frames:
        if frame_sheet_code(texts, fr):
            n_code += 1
        c = 0
        for s in _texts_in_frame(texts, fr):
            if not _is_noise(s) and not (len(s) <= 6 and _SHEET_CODE_RE.match(s)):
                c += 1
        n_anno += c
    if n_code < 2:
        return False
    if n_anno < 2 * len(frames):
        return False
    return True
