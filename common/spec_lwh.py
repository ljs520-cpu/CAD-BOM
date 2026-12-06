# -*- coding: utf-8 -*-
"""规格串 → 净长 / 净宽 / 净高（mm）—— 全项目**唯一**口径（2026-11-07 收敛）。

为什么单独一个模块
------------------
用户口径（2026-11-07）：「传递给 erp 的净长、净宽、净高，需要把规格拆出来传给 ERP，
在最开始解析的时候就得按这个长宽高来存储到数据库里面」。

此前这套拆分散在 `biz_erp_autocode.spec_lwh`（推送时现算，不落库），
于是三件事全是断的：
  1. 解析落库（cad_parse_parts）没有净尺寸真列 → 库里查不到、SQL 统计不了；
  2. 复核页 nl/nw/nh 每次现算，界面改规格后要重开页面才刷新；
  3. 推送 ERP 的 GoodsInter 报文**根本没带** fnh/fnl/fnw → ERP 侧建档后净尺寸全空。
现在解析落库、复核载荷、ERP 报文三处共用本模块，一个输入永远一个输出。

ERP 侧口径（实测基准，不是猜的）
--------------------------------
拿本地 `erp_goods_info` 81909 行「fSizeDesc + fnl/fnw/fnh」当回归基准
（ERP 自己按规格填的净尺寸，非零样本 65898 行）：

    规则                          非零样本   完全一致
    三数【按书写顺序】直填           65898     92.1%
    三数【按大小降序】填             65898     75.3%
    旧 biz_erp_autocode.spec_lwh     65898     75.3%

差的 17 个百分点全在**顺序**：ERP 是照规格书写顺序填的（`2440*1220*18` →
2440/1220/18），而旧实现先 `sort(reverse=True)`，把 `120*250*4t` 排成 250/120/4。
本模块的填空顺序 = **书写顺序**，不再排序。

语义位优先（仅当规格带 t / L / Ø 标记时）
----------------------------------------
`Ø325.3×壁2.618×L984.999` 这种带语义标记的，槽位有明确含义，按标记填：
    Ø / DIA（直径）→ NetW      t（壁厚/厚度）→ NetH      L（长度）→ NetL
纯数字 token 再按书写顺序填空槽。

★ ERP 字段模型只有三槽，信息可能四维（`120×250×4t×3977L` = 截面宽+高+壁厚+长），
  必然丢一个 —— 丢的是「截面第二维」。这是数夫字段的硬限制，如实接受，
  绝不为塞满三格去猜哪个才是「宽」。

铁律
----
1. **判不出就填 0，绝不猜**。0 = 「这个槽位没有值」，不是「尺寸是 0」。
2. 0 值 token **占槽位**：`0*0*16MM` 的第三位才是 16（实测 ERP 正是 (0,0,16)），
   若把 0 当「没值」跳过，16 会被顶到净长位 —— 位错。
3. 牌号护栏：`316L` / `Q235B` 的数字不是尺寸（dim_tokens 已剔首 token，
   这里再挡单 token 整串就是牌号、以及长度位恰好等于牌号数字的情形）。
4. 圆料护栏：`Ø50*1.5` 没写 L 时，第二数是壁厚不是长度（比直径小且 ≤20mm）。
5. 纯函数、无 IO、无随机，可单测可缓存。
"""
import re

from common.spec_geom import dim_tokens as _dim_tokens

__all__ = ["lwh", "lwh_of_row", "meter_length_mm", "format_lwh", "grade_nums"]

# 槽位名（顺序即填空顺序：净长 → 净宽 → 净高）
_SLOTS = ("L", "W", "H")


def format_lwh(length, width, thick) -> str:
    """反向拼规格串 ``L*W*T``（原序，不重排），与 ``lwh`` 同一模块口径。

    展开层、图纸 IR 层、对账层原先各自写 ``"%g*%g*%g"``；格式分叉后同一块板
    会得到三个 spec，下游按字符串匹配永远对不上。统一到这里。
    """
    return "%g*%g*%g" % (length, width, thick)

# 材质牌号清单（本厂图纸常见）：命中就把「牌号里的数字」从尺寸候选里剔掉。
_GRADE_VALUES = {"195", "215", "235", "345", "420", "201", "202", "301", "304",
                 "310", "316", "321", "430", "904", "2205", "2507",
                 "1060", "3003", "5052", "6061", "6063", "7075", "59", "62", "12"}
_GRADE_TOKEN = re.compile(r"(?i)^(?:sus|spe|al|q|adc|h)?(\d{2,4})[a-z]{0,2}\d?$")
# 整串只有一个 token 且它就是牌号（`316L` / `SUS304`）→ 不是尺寸串。
# ★ 数字部分必须落在 _GRADE_VALUES 白名单里才算牌号：否则 `2392mm`（2392 不在白名单）
#   会被 `\d{2,4}+[a-z]{1,3}` 整串匹配成牌号 → 真尺寸被丢掉（实测踩过）。
_GRADE_ONLY = re.compile(r"(?i)^(?:sus|spe|q|al|adc|h)?\s*(\d{2,4})\s*[a-z]{1,3}\s*$")

# 「6米/支」「2.4米/支」「6米根」「3米/条」—— 型材/线条的采购计量写法。
# dim_tokens 会把「6米」整条当中文描述剔掉 → 旧实现在这类规格恒返 (0,0,0)，
# 而 ERP 里同一批货品被人手填成 1000 / 6 / 3 三种互斥的值（脏数据，无口径可言）。
# 这里按物理正确取「米数 × 1000 = 净长 mm」：6米/支 → 6000。
_METER_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:米|m)\s*(?:/|\s|每|1)?\s*(?:支|根|条|个)", re.I)

# 维度串里「待补」是**占位轴**，不是无意义中文：
#   560×待补×20  → 560×0×20（20 必须落净高，不能被顶到净宽）
#   560×待补×待补 → 560×0×0
# `8(待补)` / `18(待补)` 的括号是尾注，数字本身仍是尺寸：
#   590×600×8(待补) → 590×600×8（旧实现把含中文的整 token 剔掉 → 8 丢失）
_PLACEHOLDER_SLOT_RE = re.compile(
    r"(^|[*xX×])\s*待补\s*(?=[*xX×]|$)")
_TRAILING_PAREN_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*[（(][^()（）]*[)）]")
_TRAILING_EST_RE = re.compile(
    r"[（(]\s*(?:mm|MM|毫米)?\s*[，,]?\s*(?:估|估算|估计|约)\s*[)）]\s*$")
_APPROX_PREFIX_RE = re.compile(r"^(?:约|大约|约计|预估|估算|约摸|≈|~)\s*")

# ★ 2026-11-28（BTT1174 实测）：英制分数直径/边长（Ø5/8" / 3/4" / 1/4"）旧实现整个
#   token 被丢弃，只剩后面的壁厚 0.7 → `Ø5/8"x0.7` 被读成净长 0.7、净宽 0，
#   中横管/立管的净宽永远 0。这里在 token 化之前统一换成 mm 数值。
_INCH_FRAC_RE = re.compile(
    r"(?i)(?P<dia>Ø|⌀|φ|Φ|DIA\s*)?\s*(?P<a>\d+)\s*/\s*(?P<b>\d+)\s*[\"″]")


def _inch_fraction_mm(m):
    try:
        v = float(m.group("a")) / float(m.group("b")) * 25.4
    except (TypeError, ValueError, ZeroDivisionError):
        return m.group(0)
    s = ("%.4f" % v).rstrip("0").rstrip(".")
    return ("DIA" if (m.group("dia") or "").strip() else "") + s


def _normalize_inch_fractions(s):
    return _INCH_FRAC_RE.sub(_inch_fraction_mm, str(s or ""))



def _normalize_spec_placeholders(s):
    """规格串预处理：尾注括号剥掉；独立「待补」占位轴换成 0。

    ★ 2026-11-26（用户实报：AI 估的「约650×550(mm，估)」净长/宽只出 550/0）：
      旧实现剥掉括号后留下「约650×550」，`dim_tokens` 把带「约」字的 650 当牌号剔掉，
      只剩第二个数 550。估算前缀不是尺寸语义，必须先剥掉再做 token 化。
    """
    s = str(s or "")
    # 8(待补) / 18（待补）→ 8 / 18；只剥数字后紧跟的括号，不动其它描述
    s = _TRAILING_PAREN_RE.sub(r"\1", s)
    # 150mm(估) / 120mm（估算）→ 150mm / 120mm；单位在括号外，不能按数字尾注规则丢
    s = _TRAILING_EST_RE.sub("", s)
    # 约650×550 / ≈650×550 / ~650×550 → 650×550；只剥开头，不动中间描述
    s = _APPROX_PREFIX_RE.sub("", s).strip()
    # 只替换被乘号分隔的独立「待补」，不碰「待补材质」这类描述
    s = _PLACEHOLDER_SLOT_RE.sub(lambda m: (m.group(1) or "") + "0", s)
    return s



def meter_length_mm(spec):
    """计量写法 → 净长 mm；不是计量写法返回 None。

    `6米/支` → 6000.0；`2.4米/支` → 2400.0；`6米根` → 6000.0；其它 → None。

    ★ 只在「没有别的纯数字维度」时才认：`6米/支 30*30` 这种混写交给常规解析，
      否则整条被压成 (6000,0,0) 会把截面尺寸丢掉。
    """
    s = str(spec or "")
    m = _METER_RE.search(s)
    if not m:
        return None
    try:
        v = float(m.group(1))
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    rest = s[:m.start()] + s[m.end():]
    if _tokens_of(rest):        # 余下还有尺寸 token → 不按计量写法整条替换
        return None
    return v * 1000.0


# ---------------------------------------------------------------- token 分类
# 单 token 形态：可选语义前缀（DIA / D / t / l）+ 数字 + 可选单位后缀（mm/cm/m/t/l）
# ★ 前缀必须有：spec_geom.dim_tokens 会把「壁2.618」规范成 `t2.618`、「L984.999」
#   规范成 `L984.999`（前缀写法），只认后缀会把这两类整条读成「没有厚度/没有长度」
#   （实测 Ø325.3×壁2.618×L984.999 曾返回 (0, 325.3, 0)，壁厚和长度全丢）。
_TOK_RE = re.compile(r"^(DIA|D|d|T|t|L|l)?([0-9]+(?:\.[0-9]+)?)(mm|cm|m|t|l)?$", re.I)


def _tokens_of(spec):
    """规格串 → [(kind, value)]，kind ∈ ``DIA`` / ``T`` / ``L`` / ``N``（纯数字）。

    顺序 = 书写顺序（dim_tokens 保留原序）。值为 0 的 token **保留**（占槽位）。
    """
    out = []
    for t in _dim_tokens(spec):
        m = _TOK_RE.match(str(t).strip())
        if not m:
            continue
        pre, num_s, unit = m.group(1), m.group(2), (m.group(3) or "")
        try:
            v = float(num_s)
        except (TypeError, ValueError):
            continue
        if v < 0 or v > 1_000_000:
            continue
        upre = (pre or "").upper()
        uunit = (unit or "").upper()
        # 前缀与后缀语义一致（前缀优先，`t2.618` / `L984.999` 就是靠前缀识别的）
        mark = upre or uunit
        if mark == "DIA" or upre in ("D", "DIA"):
            kind = "DIA"                        # DIA50 / D20 / Ø20（dim_tokens 已转 DIA）
        elif mark == "T":                       # 4t / t2.618（壁厚）
            kind = "T"
        elif mark == "L":                       # 3977L / L984.999（长度）
            kind = "L"
        elif mark == "CM":                      # 30cm → 300mm
            kind, v = "N", v * 10.0
        elif mark == "M":                       # 2m → 2000mm
            kind, v = "N", v * 1000.0
        else:
            kind = "N"
        out.append((kind, v))
    return out


def grade_nums(spec):
    """规格串里「像材质牌号」的数字集合（316L→316、Q235B→235、SUS304→304）。

    ★ 2026-12-06（275G11C18 实报「207×195×0.6 的净高是 0」）：
      旧实现把**纯数字** token 也当牌号候选，而 `195` 在 _GRADE_VALUES 里（Q195 牌号），
      于是 `207×195×0.6` 的 195 被护栏剔掉 → 只剩 207/0.6 → (207, 0.6, 0)，厚度丢。
      `207×907×195` 同样丢 195。
      牌号一定带字母（Q235B / SUS304 / 316L），纯数字是尺寸 —— 纯数字不再参与牌号判定。
    """
    out = set()
    for t in re.split(r"[^0-9A-Za-z]+", str(spec or "")):
        if not t or t.isdigit():
            continue
        m = _GRADE_TOKEN.match(t)
        if m and m.group(1) in _GRADE_VALUES:
            out.add(float(m.group(1)))
    return out


def _round_mm(v):
    """mm 值统一保留 3 位小数；整数去掉小数尾巴（2450.0 → 2450）。"""
    try:
        f = round(float(v), 3)
    except (TypeError, ValueError):
        return 0
    return int(f) if abs(f - round(f)) < 1e-9 else f


# ---------------------------------------------------------------- 主函数
def lwh(spec):
    """规格串 → ``(NetL, NetW, NetH)``，单位 mm；判不出的槽位填 0。

    口径（顺序 = ERP 实测基准，见模块头）：

      · ``2440*1220*18``  → (2440, 1220, 18)   三数按书写顺序填
      · ``384*120*424``   → (384, 120, 424)    ★ 不重排（旧版排成 424/384/120）
      · ``1800×600×18``   → (1800, 600, 18)
      · ``0*0*16MM``      → (0, 0, 16)         ★ 0 占槽位，16 不被顶到净长
      · ``525*60mm``      → (525, 60, 0)       两维只填长宽；净高不臆造
      · ``2392mm``        → (2392, 0, 0)
      · ``φ19``           → (0, 19, 0)         ★ 单个直径 → 净宽，不塞进净长
      · ``Ø325.3×壁2.618×L984.999`` → (984.999, 325.3, 2.618)   语义位优先
      · ``120×250×4t×3977L``        → (3977, 120, 4)   截面第二维 250 无处安放
      · ``Ø50*1.5``       → (0, 50, 1.5)       圆料护栏：1.5 是壁厚
      · ``6米/支``        → (6000, 0, 0)       计量写法 → 米数 × 1000
      · ``316L`` / ``M12`` / 空 / ``AI估算·待核价`` → (0, 0, 0)   不是尺寸串就不瞎填
    """
    s = str(spec or "").strip()
    if not s:
        return 0, 0, 0

    # 0. 尾注括号/待补占位预处理（2026-11-21 用户实报「背板/底板长宽高没出全」）
    s = _normalize_spec_placeholders(s)
    # 0b. 英制分数 → mm（Ø5/8"x0.7 这类管材规格）
    s = _normalize_inch_fractions(s)

    # 1. 计量写法（米/支、米/根）—— 型材、线条的采购单位写法
    ml = meter_length_mm(s)
    if ml:
        return _round_mm(ml), 0, 0

    # 2. 整串只是牌号（`316L` / `SUS304`）→ 不是尺寸
    m_g = _GRADE_ONLY.match(s)
    if m_g and m_g.group(1) in _GRADE_VALUES:
        return 0, 0, 0

    toks = _tokens_of(s)
    if not toks:
        return 0, 0, 0

    # 3. 圆料护栏：`Ø50*1.5` 唯一纯数字比直径小且 ≤20mm、且整串无长度标记
    #    → 那是壁厚，不是长度。（`Ø14.5*17` 的 17 > 20 不命中，仍当长度）
    dia_vals = [v for k, v in toks if k == "DIA"]
    if dia_vals and not any(k in ("L", "T") for k, _ in toks):
        if not re.search(r"(?i)(l\s*\d|\dl\b|长|\d米)", s):
            n_vals = [(i, v) for i, (k, v) in enumerate(toks) if k == "N"]
            if len(n_vals) == 1:
                _i, nv = n_vals[0]
                if 0 < nv < dia_vals[0] and nv <= 20:
                    toks[_i] = ("T", nv)

    # 4. 牌号护栏：纯数字里恰好等于牌号数字的，不当尺寸（`1622×157.5×14` 不受影响）
    gnums = grade_nums(s)
    if gnums and len([1 for k, _ in toks if k == "N"]) >= 2:
        toks = [(k, v) for k, v in toks
                if not (k == "N" and any(abs(v - g) < 1e-9 for g in gnums))]

    # 5. 语义位先落（DIA→净宽、T→净高、L→净长；同语义多次出现取最后一个 = 最接近尺寸的）
    slots = {k: None for k in _SLOTS}
    for kind, v in toks:
        if kind == "DIA":
            slots["W"] = v
        elif kind == "T":
            slots["H"] = v
        elif kind == "L":
            slots["L"] = v

    # 6. 纯数字按**书写顺序**填空槽（不排序 —— ERP 实测口径）。
    #    0 值也占槽位（`0*0*16MM` 的 16 必须落在净高，不能被顶到净长）。
    pending = [v for kind, v in toks if kind == "N"]
    for k in _SLOTS:
        if slots[k] is not None or not pending:
            continue
        slots[k] = pending.pop(0)
    # 三槽全满后剩余维度丢弃（ERP 只有三个槽，详见模块头「字段模型硬限制」）

    return tuple(_round_mm(slots[k] or 0) for k in _SLOTS)


def guess_thickness(name, spec, dims):
    """图片 BOM 的第三轴缺失时，按材质常规厚度补一个**显示用估值**。

    不是精确尺寸：板材 18 / 皮革·面料 1.5；补不到保持 0，由界面继续报缺口。
    只用于 `_estimated` 的图片链路，CAD 规格解析不调用。
    """
    dims = list(dims or [])
    if len(dims) < 3 or float(dims[2] or 0) > 0:
        return dims
    text = str(name or "") + " " + str(spec or "")
    if re.search(r"皮革|真皮|仿皮|PU|面料|布艺|绒布", text, re.I):
        return [dims[0], dims[1], 1.5]
    if re.search(r"海绵|泡棉", text, re.I):
        return [dims[0], dims[1], 50.0]
    if re.search(r"板材|木板|刨花|密度板|多层板|中纤板|夹板|木框|内框|内衬|框架|面板|侧板|前板|背板|顶板|底板|层板|门板|板件", text, re.I):
        return [dims[0], dims[1], 18.0]
    return dims


def lwh_of_row(row):
    """行 dict → (NetL, NetW, NetH)：优先取行上已落库/已算好的值，缺则现算 spec。

    用途：推送 ERP 时行上可能已经带着 ``net_l/net_w/net_h``（落库真列读回）
    或 ``nl/nw/nh``（复核载荷），有就直接用，**不**再拿 spec 重算 ——
    人工在界面改过净尺寸时，重算会把人工值冲掉。

    两组键都不在行上才回落 ``lwh(row["spec"])``。

    ★ 判据是「至少一个槽位非 None」，不是「键存在」—— 上游（push_rows 组报文）
      常把三键一律塞进 dict（值为 None）。按「键存在」判会让 None→0 顶掉现值，
      本该解析规格的行被判成「尺寸全 0」。人工清空写的是 0，所以 0 仍当真值。
    """
    row = row if isinstance(row, dict) else {}
    for keys in (("net_l", "net_w", "net_h"), ("nl", "nw", "nh")):
        if any(row.get(k) is not None for k in keys):
            return tuple(_round_mm(row.get(k)) for k in keys)
    return lwh(row.get("spec") or row.get("spec_note") or "")
