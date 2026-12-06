# -*- coding: utf-8 -*-
"""规格串几何解析 —— 全项目**唯一**口径（2026-10-30 收敛）。

为什么要收敛
------------
同一个规格串至少有 4 套并行实现，对同一行给出互相矛盾的答案。实测
`446x390x3`（部件 qty=3，图纸意思是「446×390，3 件」）：

    biz_analysis_materials._dims        → (446, 390, 0)   缺厚度 → 报「待补材质」
    biz_furnishing_usage._dims_of       → (446, 390, 18)  当 18mm 板去套裁
    biz_material_class.parse_spec_dims  → (446, 390, 3)   当 3mm 板分类
    biz_part_template._spec_dims        → (446, 390, 3)   当 3mm 板建模板

一张图出三份口径：材料层说缺材质、用量层按 18mm 排板、材质分类按 3mm 走，
报价自然对不上，而且**没有一处会报错**。本模块把它们收敛成一套，其它模块
只保留薄封装（同签名委托到这里）。

口径铁律
--------
① **绝不猜板厚**。解析不出厚度 → ``T=0`` 且 ``known=False``，由调用方如实报
   缺口；不允许任何一层私自回落 18mm（旧 ``_dims_of`` 就是这么干的）。
② 第三维若 ≤4mm 且与 ``qty`` 相等 → 判为**数量**而非厚度（``446x390x3`` + 3 件）。
   判据收紧，避免把 3mm/5mm 背板误判成数量。
③ 纯函数、无 IO、无随机：同一输入永远同一输出，可单测、可缓存。

几何 vs 工艺
------------
``plate_dims`` 是**几何口径**（这块料多大）；``edge_sides``/``edge_len_m`` 是
**工艺口径**（哪几条边见光、封边多长）。两者必须用同一套尺寸，否则「边长求和」
会拿 A 层的 L/W 去乘 B 层的边集合 —— 这正是旧版封边长度虚高 2.6 倍的成因。
"""
import re

__all__ = [
    "to_num", "dim_tokens", "parse", "volume_mm3", "plate_area_m2",
    "plate_dims", "span_mm", "is_panel", "edge_sides", "edge_len_m",
    "PANEL_WORDS", "EDGE_NONE", "EDGE_FOUR", "EDGE_THREE",
]

# ---------------------------------------------------------------- 数字 / 分词
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
# 牌号格式：316L / 304 / 2205（数字+短字母）或 Q235B / SUS304 / DIN7991
_GRADE_RE = re.compile(r"^(?:\d{1,4}[A-Za-z]{1,3}|[A-Za-z]{1,5}\d{1,4}[A-Za-z]{0,2})$")
# 单位后缀（mm/cm/m/T）不算牌号 —— '985mm' 是真尺寸
_UNIT_SUFFIX = {"MM", "CM", "M", "T"}
_DIA_SYMS = ["\u00d8", "\u2300", "\u2205", "\u03c6", "\u03a6"]      # Ø ⌀ ∅ φ Φ


# 合法数字 token：数字 + 可选单位/标记后缀（mm/cm/m/t/l）。**不做**「剔掉非数字后硬转」——
# 那样 `FB2024-01`（图号）会被抽成 202401，长边判定直接把 2000 盖掉。
_NUM_TOKEN_RE = re.compile(r"(?i)^\s*[tl]?\s*(\d+(?:\.\d+)?)\s*(?:mm|cm|m|t|l)?\s*$")


def to_num(tok):
    """从 token 抽一个'合法'数值；不像尺寸就返回 None。

    只接受「数字 + 可选单位后缀」这一种形态：
      · ``985mm`` / ``18T`` / ``2709L`` / ``2.618``  → 数字
      · ``316L`` / ``Q235B``                        → None（牌号）
      · ``FB2024-01`` / ``1013756608.2412.5``       → None（图号/批号）
    旧实现「剔掉所有非数字再 float」会把图号里的数字拼成一个巨大尺寸，
    实测 `FB2024-01 2000x600x18` 的门板长边被判成 202401mm。
    """
    m = _NUM_TOKEN_RE.match(str(tok))
    if not m:
        return None
    try:
        v = float(m.group(1))
    except ValueError:
        return None
    if v > 1_000_000 or v <= 0:          # 外形上限 1000 m
        return None
    return v


def dim_tokens(spec):
    """规格串 → 维度 token 列表：先剔材质牌号/中文描述/限位注释，再切分。

    规则（确定性，不猜）：
      ① 含中文的 token 一律剔除（'316L不锈钢板' 是描述不是尺寸）；
      ② 含 ≤≥<> 比较符的 token 剔除（'L≤3000' 是限位注释）；
      ③ 首个 token 若是牌号格式且后面还有 token → 剔除；
      ④ DIA/D 前缀的直径 token（Ø20/φ20/D20）永不剔除。
    """
    if not spec:
        return []
    tmp = str(spec)
    for sym in _DIA_SYMS:
        tmp = tmp.replace(sym, "DIA")
    # 中文前缀尺寸词 → 标准 token（必须在剔中文之前做，否则整条被当描述丢掉）
    tmp = re.sub(r"直径\s*(\d+(?:\.\d+)?)", r"DIA\1", tmp)
    tmp = re.sub(r"(?:长度|长)\s*(\d+(?:\.\d+)?)", r"L\1", tmp)
    # 壁厚：'壁2.618' / '壁厚2' / '18厚' 都要能认（单字「壁」是 _walk 生成规格的写法）
    tmp = re.sub(r"(?:壁厚|厚度|壁|厚)\s*(\d+(?:\.\d+)?)", r"t\1", tmp)
    for _s in ["*", "x", "X", "\u00d7", "\u2715", "\u00b7", " "]:
        tmp = tmp.replace(_s, "*")
    toks = [t for t in tmp.split("*") if t]
    toks = [t for t in toks
            if not _CJK_RE.search(t) and not any(c in t for c in "\u2264\u2265<>")]
    if len(toks) > 1:
        _t0 = toks[0]
        _is_dia = _t0.upper().startswith("DIA") or (
            _t0 and _t0[0] in "Dd" and len(_t0) > 1 and _t0[1].isdigit())
        if not _is_dia and _GRADE_RE.match(_t0):
            _suf = "".join(ch for ch in _t0 if ch.isalpha()).upper()
            if _suf and _suf not in _UNIT_SUFFIX:
                toks = toks[1:]
    return toks


# 三维尺寸段：自由文本里「数字x数字x数字」（物料库备注 / 规格串）—— 唯一实现处
# （bom_master_data._effective_spec 与 biz_gap_detect._lib_dim_segment 曾各有一份，
#  改一处忘一处 = 尺寸段提取口径漂移，2026-10-30 收拢到本模块）
_DIM_TRIPLE_RE = re.compile(
    r"\d+(?:\.\d+)?\s*[xX×*＊]\s*\d+(?:\.\d+)?\s*[xX×*＊]\s*\d+(?:\.\d+)?")


def first_dim_triple(text):
    """从文本（物料库 spec_note / 规格串）提取第一个三维尺寸段，如 '155x50x3'。

    找不到返回 ''。只认「纯数字×数字×数字」一种形态，绝不在备注里猜尺寸：
    '316L异型方管155x50x3 L≤3000 按根采购' → '155x50x3'；
    'AI估算·待核价' → ''（不误抓 '250g'、单价数字）。
    """
    m = _DIM_TRIPLE_RE.search(str(text or ""))
    return m.group(0) if m else ""


def parse(spec):
    """规格串 → {'dims':[...], 'thick':t, 'length':L, 'diameter':D}。

    只做「分类」，不做几何假设：分不出就是 None，由调用方决定怎么报缺口。
    """
    toks = dim_tokens(spec)
    thick = length = diameter = None
    dims = []
    for t in toks:
        if t.upper().startswith("DIA"):
            v = to_num(t[3:])
            if v is not None:
                diameter = v
            continue
        if t and t[0] in "Dd" and len(t) > 1 and t[1].isdigit():     # D20 当直径
            v = to_num(t[1:])
            if v is not None:
                diameter = v
            continue
        has_digit = any(c.isdigit() for c in t)
        low = t.lower()
        if "t" in low and has_digit and "l" not in low:
            v = to_num(t)
            if v is not None:
                thick = v
        elif "l" in low and has_digit and "t" not in low:
            v = to_num(t)
            if v is not None:
                length = v
        else:
            v = to_num(t)
            if v is not None:
                dims.append(v)
    # 圆棒：直径 + 单个维度（无显式 L）→ 该维度是长度
    if diameter is not None and length is None and len(dims) == 1:
        length = dims[0]
    return {"dims": dims, "thick": thick, "length": length, "diameter": diameter}


# ---------------------------------------------------------------- 体积 / 面积
_PI = 3.141592653589793


def volume_mm3(spec):
    """规格串 → 体积 mm³。判不出截面返回 None（不臆造）。"""
    if not spec:
        return None
    s = parse(spec)
    dims, thick, length, diameter = s["dims"], s["thick"], s["length"], s["diameter"]
    # 中空圆管：直径+壁厚+长度，π(D−t)tL。必须**先于**实心圆棒判定，
    # 否则 Ø325.3×壁2.618×L984.999 会被当实心棒（653kg vs 真值 20.86kg）。
    if (diameter is not None and thick is not None and length is not None
            and 0 < thick < diameter / 2.0):
        return _PI * (diameter - thick) * thick * length
    if diameter is not None and length is not None:
        r = diameter / 2.0
        return _PI * r * r * length
    if thick is not None and length is not None and len(dims) >= 2:   # 方管
        w, h = dims[0], dims[1]
        iw, ih = max(w - 2 * thick, 0), max(h - 2 * thick, 0)
        return (w * h - iw * ih) * length
    if thick is not None and length is None and len(dims) >= 2:       # 板/块
        v = thick
        for d in dims:
            v *= d
        return v
    if thick is not None and length is not None and len(dims) == 1:
        return dims[0] * thick * length
    if length is not None and thick is None and diameter is None and len(dims) >= 2:
        v = dims[0] * dims[1]
        for d in dims[2:]:
            v *= d
        return v * length
    if len(dims) >= 3:
        v = 1.0
        for d in dims[:3]:
            v *= d
        return v
    return None


def plate_area_m2(spec):
    """板件面积（㎡，毛用量口径）：板面两维相乘 ÷ 1e6。

    圆料(∅)/棒料(带 L)/型材 返回 None —— 它们走长度或质量口径，不按面积计价。
    """
    dims, thick, length, diameter = _spec_parts(spec)
    if not dims:
        return None
    if diameter is not None or length is not None:
        return None
    if thick is None and len(dims) >= 3:      # 无显式厚度：取最大的两维当板面
        plate = sorted(dims, reverse=True)[:2]
    else:
        plate = dims
    if len(plate) >= 2:
        return plate[0] * plate[1] / 1_000_000.0
    return None


def _spec_parts(spec):
    s = parse(spec)
    return s["dims"], s["thick"], s["length"], s["diameter"]


# ---------------------------------------------------------------- 板件口径（唯一）
def _looks_like_qty(third, qty):
    """第三维是不是「数量」而不是「厚度」。

    判据（收紧，避免误伤真正的薄板）：
      · 第三值 ≤ 4mm，且
      · 与 qty 整数相等（qty≥1），或 qty≤1 且第三值≤1
    3mm/5mm 背板通常 qty=1，不会命中。
    """
    try:
        c = float(third)
    except (TypeError, ValueError):
        return False
    if not (0 < c <= 4):
        return False
    try:
        q = int(float(qty)) if qty is not None and str(qty).strip() else 0
    except (TypeError, ValueError):
        q = 0
    return (q >= 1 and int(round(c)) == q) or (c <= 1 and q <= 1)


def plate_dims(spec, qty=None):
    """板件 → ``(L, W, T, known)``，mm；L≥W。

    ``known=False`` 表示**厚度未标注**（T 此时恒为 0），调用方必须如实报缺口，
    不许自己补 18mm。非板件（圆料/型材/棒料）返回 ``(0,0,0,False)``。
    """
    dims, thick, length, diameter = _spec_parts(spec)
    if diameter is not None:
        return 0.0, 0.0, 0.0, False
    if length is not None or (thick is not None and length is not None):
        return 0.0, 0.0, 0.0, False           # 带 L/壁厚的是型材/棒料
    if not dims:
        return 0.0, 0.0, 0.0, False
    if len(dims) >= 3:
        ds = sorted(dims, reverse=True)
        L, W, third = ds[0], ds[1], ds[2]
        if thick is not None:
            return float(L), float(W), float(thick), True   # 显式 18T
        if _looks_like_qty(third, qty):
            return float(L), float(W), 0.0, False           # 数量，厚度未标注
        return float(L), float(W), float(third), True
    if len(dims) == 2:
        L, W = max(dims), min(dims)
        if thick is not None:
            return float(L), float(W), float(thick), True
        return float(L), float(W), 0.0, False               # 2 维：无厚度
    return 0.0, 0.0, 0.0, False


def span_mm(spec):
    """最大边长（mm）—— 铰链档位、门高判定用。取不到返回 0。"""
    dims, thick, length, diameter = _spec_parts(spec)
    vals = [v for v in (dims + [length, diameter, thick]) if v]
    return float(max(vals)) if vals else 0.0


# ---------------------------------------------------------------- 板件识别
# 板件类关键词（唯一词表）。旧的 `_PANEL_HINT` 在两处各写一份且内容不同：
#   analysis_materials 有「线条/套线/门扇/门档/竖套/横套…」
#   furnishing_usage   有「活层/搁板…」
# 结果同一部件一处判板件、一处不判 —— 材料行有、套裁里没有。现取并集。
PANEL_WORDS = (
    "板", "门板", "柜门", "门扇", "门芯", "门页", "侧板", "层板", "顶板", "底板",
    "背板", "踢脚", "收口", "面板", "活层", "搁板", "隔板", "台面", "立板", "竖板",
    "横板", "抽面", "抽屉面板", "封板", "盖板", "抽侧", "抽底", "抽后", "中隔",
    "线条", "套线", "门档", "竖套", "横套", "大板", "压合", "收边", "饰条", "柜体",
)


def is_panel(name, spec="", words=None):
    """件名/规格是否板件（要下料/封边/涂装的那种）。五金/外购件返回 False。

    words 可传规则库词表（前端可改）；None 时用本模块内置 PANEL_WORDS。
    """
    s = "%s %s" % (str(name or ""), str(spec or ""))
    return any(k in s for k in (words if words is not None else PANEL_WORDS))


# ---------------------------------------------------------------- 见光边（工艺口径）
# 边集合顺序：(长边1, 长边2, 短边1, 短边2)，1=封边。
EDGE_NONE = (0, 0, 0, 0)
EDGE_FOUR = (1, 1, 1, 1)
EDGE_THREE = (1, 0, 1, 1)

_NONE_WORDS = ("背板", "踢脚", "垫条", "木条", "拉条", "龙骨", "衬条")
_FOUR_WORDS = ("门板", "门扇", "柜门", "抽面", "抽屉面板",
               "面板", "封板", "盖板", "门芯", "门页")
_THREE_WORDS = ("层板", "搁板", "活层", "隔板", "侧板", "立板", "竖板", "横板",
                "顶板", "底板", "台面", "抽侧", "抽底", "抽后", "中隔", "竖套", "横套")


def edge_sides(name, none_words=None, four_words=None, three_words=None,
               default=(1, 1, 0, 0)):
    """件名 → 见光边集合。词表可由规则库传入（前端可改），默认取行业通行口径。

    判定顺序：不封（背板/踢脚）→ 四边封（门板/面板）→ 三边封（层板/侧板/顶底）
    → 调用方兜底 ``default``。顺序即优先级，**先判不封**，否则「背板」命中「板」
    类词会被封边。
    """
    nm = str(name or "")
    for w in (none_words or _NONE_WORDS):
        if w and w in nm:
            return EDGE_NONE
    for w in (four_words or _FOUR_WORDS):
        if w and w in nm:
            return EDGE_FOUR
    for w in (three_words or _THREE_WORDS):
        if w and w in nm:
            return EDGE_THREE
    try:
        d = tuple(1 if v else 0 for v in default)
        return d if len(d) == 4 else (1, 1, 0, 0)
    except (TypeError, ValueError):
        return (1, 1, 0, 0)


def edge_len_m(L, W, sides, qty=1):
    """见光边总长（m）：按边集合逐条累加，再乘件数。

    **不要**用「周长 × 条数」—— 周长是 2L+2W，乘条数在几何上无意义，
    旧版就是 `perim * 2.0` 实算成 8 条边，2000×600 门板封边虚高 2.6 倍。
    """
    a, b, c, d = (list(sides or ()) + [0, 0, 0, 0])[:4]
    one = (a * float(L or 0) + b * float(L or 0)
           + c * float(W or 0) + d * float(W or 0)) / 1000.0
    try:
        q = float(qty or 1)
    except (TypeError, ValueError):
        q = 1.0
    return one * (q if q > 0 else 1.0)


def edge_len_for_part(part, L, W, sides, qty=1):
    """单件见光边总长（m，已乘 qty）—— 派生材料(S28)与家居用量(S30)的唯一口径。

    · 有真实轮廓且异形（shape_kind 非 rect）：真实轮廓周长 × 见光边占比
      （四边封=全周长、三边封=3/4、不封=0），斜边/弧线按真实长度；
    · 矩形件 / 无轮廓（VLM/图片识别）：退到 edge_len_m 按 L/W 逐条求和。

    两边必须共用此函数，否则同一张图同一个异形侧板，BOM 封边条材料行按矩形
    算、家居用量表按真实周长算，两个数字对不上。
    """
    sides = (list(sides or ()) + [0, 0, 0, 0])[:4]
    n_side = sum(1 for s in sides if s)
    prof = None
    if isinstance(part, dict):
        prof = part.get("profile")
        if not isinstance(prof, dict) or not prof.get("points"):
            ol = part.get("outline")
            prof = ol.get("profile") if isinstance(ol, dict) else None
    if isinstance(prof, dict) and str(prof.get("shape_kind") or "") not in ("rect", ""):
        perim = float(prof.get("perimeter_mm") or 0)
        if perim > 0 and n_side > 0:
            return perim * (n_side / 4.0) * (float(qty or 1) or 1.0) / 1000.0
    return edge_len_m(L, W, sides, qty=qty)
