# -*- coding: utf-8 -*-
"""材质「声明串」结构化拆解 —— 纯字符串层，零项目依赖。

★ 2026-10-31（用户口径「这几步应该在解析层就提取处理了」）
------------------------------------------------------------------
图纸的材质栏/设计说明栏经常把**一整句采购描述**塞进一个格子，实测真数据
（cad_parse_parts.material）：

  亚特兰特·象牙白（调色）混油·北美樱桃        ← 造型·颜色+工艺·基材（连写）
  亚特兰特，颜色：象牙白，材质：北美樱桃      ← 带标签的多字段声明
  亚特兰特，颜色：FT-1705，材质：吸塑门板     ← 标签 + 色号 + 工艺+构件
  MFC (暖白三聚氰胺板)                        ← 代号 + 括号说明（花色+基材）
  GF796面料+高密度海绵                        ← 型号+材料 + 修饰词+材料
  E0级雅灰                                    ← 环保等级 + 花色

这些串原来**整串当材质计价键**往下走，后果（已实测，material_db().rows 全中）：
  · 自动建档出 price=0 的长键（「亚特兰特，颜色：象牙白，材质：北美樱桃」
    「MFC (暖白三聚氰胺板)」都是这么进库的）→ 材料费静默记 0；
  · 缺口页刷出「缺物料[MFC (暖白三聚氰胺板)]」这类谁都看不懂的条目；
  · 键长超 material_master.material_code NVARCHAR(32) → MSSQL 2628 截断，
    整笔「自动补数据缺口」回滚（2026-10-31 事故）。

正确做法（本模块）：在解析层就把声明串拆成
  材质 / 颜色色号 / 饰面工艺 / 型号造型 / 环保等级 / 括号补充说明
几个桶，**只有材质桶的值才配当计价键**；颜色、色号、等级、花色名本身不单独
算材料钱（工艺的钱在工序链，花色靠型号定位）。

★ 兼容与保守（铁律：不改既有契约、宁可不拆也不瞎拆）
------------------------------------------------------------------
  · 只认**结构证据**：标签（材质：/颜色：/工艺：…）、`·` 连写、`+` 并列、
    `X（说明）` 括号、E0级/ENF 等级前缀、字母数字型号前缀。
    没有结构证据 → 返回 None，调用方保持原行为（整串仍当材质、如实报缺口）。
    这条专门用来保护 `304/316L`、`316L，Q235`、`银镜+铝框` 这类**正常的**
    复合材质写法不被切碎。
  · 「某段是不是可计价材料名」不写死词表，由调用方注入谓词
    （biz_part_type 的 _is_known_material / _strip_surface / 材料词后缀），
    避免同一口径在两处各存一份、加词只加一边。
  · 只增不改：本模块不碰计价、不写库，输出交给调用方落字段。
"""

import re

# ---- 声明标签（材质：/颜色：/…）→ 值桶 -----------------------------------
# ★ 2026-11-25（用户口径「材质标注标签→归类桶」随类型匹配规则上线删除）：
#   不再维护可被外部枚举的 {标签词: 桶} 映射表，也不再进「词典」页；
#   标签只作**解析期的结构证据** —— 每组标签各自编译一条「标签：值」正则，
#   桶是正则的编译期分组，命中即知道这一段声明的是哪个桶。
_LABEL_GROUPS = (
    ("material", ("材质", "材料", "基材", "板芯", "芯材", "主材")),
    ("color", ("颜色", "色号", "花色", "色彩", "配色")),
    ("surface", ("工艺", "饰面", "表面处理", "表面工艺", "饰面工艺")),
    ("model", ("门板造型", "造型", "型号", "款式", "系列", "花色名")),
    ("grade", ("环保等级", "甲醛等级", "等级")),
)
# 标签必须**整段开头 + 紧跟冒号**才认（否则「材料费」「颜色样板」会被误切）。
# (桶, 正则)；长标签在前，防止「门板造型」被「造型」抢先匹配。
_LABEL_PATTERNS = tuple(
    (bucket, re.compile(r"^\s*(%s)\s*[:：]\s*(.+)$" % "|".join(
        sorted(words, key=len, reverse=True)), re.S))
    for bucket, words in _LABEL_GROUPS)


def _match_label(text):
    """`材质：北美樱桃` → ("material", "北美樱桃")；不是声明标签段 → (None, "")。

    桶由所属正则给出，模块里不再存在「标签词 → 桶」的独立映射表。
    """
    for bucket, pat in _LABEL_PATTERNS:
        m = pat.match(str(text or ""))
        if m:
            return bucket, _clean(m.group(2))
    return None, ""


# 顶层分隔符：`·`/`・`/中间点、逗号（半/全）、顿号、分号、加号、换行。
# ⚠ 故意**不切 `/`**：「304/316L」是复合牌号（现网按整体认材质），切开丢一半键。
_SPLIT_RE = re.compile(r"[·・\n\r]+|[，,;；、]+|\+")
_PAREN_RE = re.compile(r"[（(]\s*([^（()）]*?)\s*[)）]")
# 环保等级：E0级 / ENF / E1 级 / ENF级（只在全串开头或整段开头认）
_GRADE_RE = re.compile(r"^\s*(ENF|E0|E1|E2)\s*级?\s*(?:标准|环保)?\s*(.*)$", re.I)
# 型号/色号代号：GF796 / FT-1705 / TS24-C / M11
_CODE_RE = re.compile(r"^\s*([A-Za-z]{1,6}[\-]?[A-Za-z0-9]{0,6}(?:[\-][A-Za-z0-9]{1,6})*)\s*(.*)$")
# 花色后缀：雅灰、暖白、象牙白、牛仔蓝 —— 这些收尾是颜色名，不是材料
_COLOR_SUFFIX = ("白", "黑", "灰", "红", "蓝", "绿", "黄", "棕", "褐", "紫",
                 "橙", "粉", "银", "金", "米", "胡桃")
# 贴着材料名的形容前缀（高密度海绵 / 实木多层贴皮）：**保留原文**只做识别辅助，
# 防止把「高密度海绵」悄悄降成库里的 25# 普通海绵（密度不同就是不同物料）。
_MAT_PREFIX = ("高密度", "中密度", "低密度", "超薄", "加厚", "实木多层", "进口", "国产")


def _clean(s):
    return re.sub(r"\s+", " ", str(s or "")).strip().strip("·-—\u3000 ")


def _is_color(text):
    """裸段像不像「颜色/花色名」（调用方会先给材料名判定机会）。"""
    t = _clean(text)
    if not t or len(t) > 12:
        return False
    if not re.search(r"[\u4e00-\u9fff]", t):
        return False                                 # 纯代号（FT-1705/8308）走型号桶
    return len(t) >= 2 and t.endswith(_COLOR_SUFFIX)


def _is_code(text):
    """整段就是字母数字代号（8308 / FT-1705 / GF796）→ 型号/色号，不是颜色也不是材料。"""
    t = _clean(text)
    return bool(t) and len(t) <= 12 \
        and not re.search(r"[\u4e00-\u9fff]", t) \
        and bool(re.match(r"^[A-Za-z0-9][A-Za-z0-9\-/]*$", t))


def _split_top(s):
    """按分隔符切段，**括号内的分隔符不切**（`待补材质(顶板,18mm板)` / `MFC（暖白，三聚氰胺板）`
    这种整体是一段，切开就碎了）。"""
    out, buf, depth = [], [], 0
    for ch in s:
        if ch in "（(":
            depth += 1
        elif ch in "）)":
            depth = max(0, depth - 1)
        if depth == 0 and _SPLIT_RE.match(ch):
            if "".join(buf).strip():
                out.append(_clean("".join(buf)))
            buf = []
            continue
        buf.append(ch)
    if "".join(buf).strip():
        out.append(_clean("".join(buf)))
    return out



def _paren_split(text):
    """`X（Y）` → (X, [Y…])；没有括号就原样返回。"""
    notes = []

    def _take(m):
        notes.append(_clean(m.group(1)))
        return " "

    return _clean(_PAREN_RE.sub(_take, text)), [n for n in notes if n]


def _strip_grade(text):
    """剥掉环保等级前缀 → (等级, 剩余)。"""
    m = _GRADE_RE.match(text or "")
    if not m:
        return "", text
    g = m.group(1).upper()
    return (g + "级") if g != "ENF" else "ENF", _clean(m.group(2))


def _known_material(t, km):
    """这段是不是材料名；允许带 高密度/实木多层 这类形容前缀（返回原文，不缩词）。"""
    if km(t):
        return True
    for p in _MAT_PREFIX:
        if t.startswith(p) and len(t) > len(p) and km(t[len(p):]):
            return True
    return False


def _strip_code(text, km):
    """`GF796面料` → (代号, 剩余)；剩余**必须**是材料名才认（否则 316 会被切碎）。"""
    m = _CODE_RE.match(text or "")
    if not m:
        return "", text
    code, rest = _clean(m.group(1)), _clean(m.group(2))
    if not rest or not km(rest):
        return "", text
    if len(code) < 2 or not re.search(r"\d", code):
        return "", text                    # 纯字母（MDF/PVC）是材料缩写，不是型号
    return code, rest


def parse_decl(raw, known_material=None, strip_surface=None, material_suffix=None):
    """把材质声明串拆成结构化桶；**没有结构证据 → 返回 None**（调用方保持原样）。

    参数（全部可选，由 biz_part_type 注入唯一口径的词表判定）
      known_material(text) -> bool    这段是不是可计价的材料名
      strip_surface(text)  -> (剩余, 工艺词或 "")   摘出饰面工艺词
      material_suffix(text)-> str     这段结尾所命中的「材料品种词」（用于
                                      暖白三聚氰胺板 → 花色 暖白 + 基材 三聚氰胺板）

    返回 dict：
      material  主材质（第一个可用材质候选，可能仍不是库里现成的键）
      materials 全部材质候选（图纸出现顺序，去重）
      color / surface / model / grade / notes（括号补充说明）/ raw（原串）
    """
    s = _clean(raw)
    if not s or len(s) < 3:
        return None
    # 缺口/占位文案（「待补材质(顶板,18mm板)」这类）不是图纸声明，绝不能来拆：
    # 那是历史占位行的键，拆了会把「待补材质」这个信号也弄没。
    if "待补" in s or "AI估算" in s:
        return None
    _km = known_material or (lambda x: False)
    _ss = strip_surface or (lambda x: (x, ""))
    _ms = material_suffix or (lambda x: "")

    head_grade, s2 = _strip_grade(s)
    segs = [x for x in _split_top(s2) if x]
    if not segs:
        return None

    buckets = {"material": [], "color": [], "surface": [], "model": [], "grade": []}
    notes, residual = [], []       # residual: [(段序号, 文本)]，靠位置判身份
    labelled = 0                   # 命中标签的段数 = 最硬的结构证据
    paren = 0                      # 带括号说明的段数（MFC（暖白三聚氰胺板））
    dotted = ("·" in s) or ("・" in s) or ("\n" in str(raw or "") or "\r" in str(raw or ""))
    plussed = "+" in s
    if head_grade:
        buckets["grade"].append(head_grade)

    def _mat_with_color(txt):
        """`暖白三聚氰胺板` → 花色进 color、基材进 material；拆不出就原样回材质桶。"""
        w = _ms(txt)
        if w and len(txt) > len(w):
            pre = _clean(txt[:-len(w)])
            if pre and _is_color(pre):
                buckets["color"].append(pre)
                buckets["material"].append(w)
                return
        buckets["material"].append(txt)

    for _i, t in enumerate(segs):
        # 1a 带标签：材质：/颜色：/工艺：/造型：/等级：
        _bucket, val = _match_label(t)
        if _bucket is not None:
            labelled += 1
            core, inner = _paren_split(val)
            notes.extend(inner)
            rest, surf = _ss(core)
            if surf:
                buckets["surface"].append(surf)
            if not rest:
                continue
            if _bucket == "material":
                _mat_with_color(rest)
            else:
                buckets[_bucket].append(rest)
            continue
        # 1b 括号说明：`MFC（暖白三聚氰胺板）` / `象牙白（调色）`
        core, inner = _paren_split(t)
        if inner:
            paren += 1
            _inner_mat = False
            for _iv in inner:
                _nn, _n_surf = _ss(_iv)
                if _n_surf:
                    buckets["surface"].append(_n_surf)
                # 括号里是材料名 → 它是对主词的**解释**（MFC = 三聚氰胺贴面板），
                # 两边都留进材质候选，调用方按「库里有没有价」挑主键。
                # 认不出材料的（调色/见光）→ 只当补充说明，不参与计价。
                # ⚠ 2026-10-31 收紧：只有「**以材料品种词结尾**」或「**短句（≤8 字）**」
                #   才算解释。实测 `E0级雅灰(美卓系列无钢印 9mm背板）` 括号里是
                #   品牌系列+工艺+厚度+构件一整句采购说明，含 9mm+板 会被判成材料名，
                #   于是原句又回到材质桶 → 假物料建档。这种一律只当补充说明。
                if _known_material(_nn, _km) and (_ms(_nn) or len(_nn) <= 8):
                    _mat_with_color(_nn)
                    _inner_mat = True
                elif _is_color(_nn):
                    buckets["color"].append(_nn)
                else:
                    notes.append(_iv)
            t = core
            if not t:
                continue
            # ★ 2026-11-08 修复：「代号 + 括号里给出基材/花色」时，括号外的纯代号
            #   是**型号**（MFC（暖白三聚氰胺板）→ model=MFC / material=三聚氰胺板）。
            #   旧代码把 core 继续往下送，1e 的 _known_material('MFC') 命中 → MFC
            #   被塞进材质候选：型号丢了，还多出一条查不到价的假物料候选。
            if _inner_mat and _is_code(t):
                buckets["model"].append(t)
                continue
        # 1c 型号代号前缀：GF796面料
        code, rest = _strip_code(t, _km)
        if code:
            buckets["model"].append(code)
            t = rest
        # 1d 饰面工艺（可能在串尾：象牙白混油）
        rest, surf = _ss(t)
        if surf:
            buckets["surface"].append(surf)
            t = rest or t
        # 1e 材料名（允许 高密度/实木多层 这类形容前缀）
        if _known_material(t, _km):
            _mat_with_color(t)
            continue
        # 1f 纯代号段（8308 / FT-1705）：型号/色号，不是颜色也不是材料
        if _is_code(t):
            buckets["model"].append(t)
            continue
        # 1g 颜色 / 花色名
        if _is_color(t):
            buckets["color"].append(t)
            continue
        # 1h 段内自带等级
        g, rest2 = _strip_grade(t)
        if g:
            buckets["grade"].append(g)
            if rest2:
                residual.append((_i, rest2))
            continue
        residual.append((_i, t))

    # —— 2) 裸段归位：连接方式本身就是结构证据，图上惯例是「造型 → 颜色 → 基材」——
    #     · 有结构证据时：末段且材质桶还空 → 基材（北美樱桃）；首段且后面还有内容
    #       → 型号/花色名（亚特兰特）；其余按颜色/说明处理。
    #     · 没有结构证据（如 `316L，Q235`）→ **整体退回 None**，保持历史行为。
    has_shape = bool(labelled) or dotted or plussed or bool(paren) \
        or bool(buckets["grade"]) or bool(buckets["surface"]) or bool(notes)
    if not has_shape:
        return None
    _n = len(segs)
    for j, r in residual:
        if r in buckets["surface"] or r in buckets["color"] or r in buckets["model"]:
            continue                       # 已经在别的桶里了，别再当基材登记一遍
        if j == _n - 1 and not buckets["material"]:
            buckets["material"].append(r)
        elif j == 0 and _n >= 2:
            buckets["model"].append(r)
        elif _is_color(r):
            buckets["color"].append(r)
        else:
            notes.append(r)

    got = {k: v for k, v in buckets.items() if v}
    # 只剩一个桶 = 这本来就不是声明串（例：纯材料名、纯构件名），别乱拆。
    if len(got) < 2 and not labelled:
        return None
    mats = list(dict.fromkeys(buckets["material"]))
    return {
        "material": mats[0] if mats else "",
        "materials": mats,
        "color": "、".join(list(dict.fromkeys(buckets["color"]))),
        "surface": "、".join(list(dict.fromkeys(buckets["surface"]))),
        "model": "、".join(list(dict.fromkeys(buckets["model"]))),
        "grade": "、".join(list(dict.fromkeys(buckets["grade"]))),
        "notes": list(dict.fromkeys(notes)),
        "raw": s,
    }
