# -*- coding: utf-8 -*-
"""尺寸链重建 · 语义分类 · 确定性补链（方法层）—— 2026-11-17

来源：亚振无锡项目图纸（AC1018 / AutoCAD 2004）自主 BOM 解析方法论的第 C/D/E 三阶段，
提炼为**可复用纯函数层**。适用对象：**没有明细表、只有尺寸标注**的设计施工图
（这类图纸 ATTRIB 明细块为 0、TABLE 实体为 0，任何"收明细表"的路径都返回 0 行）。

为什么单独成层，而不是塞进 cad_dim_anchor：
  · cad_dim_anchor 回答「**这个数值属于哪块板**」——证据是几何贴边（测量点落在轮廓边上）；
  · 本层回答「**这条标注线上的一串数值怎么组成链、链断了该补什么**」——证据是
    投影轴共线 + 算术闭合。
  两者证据类型不同、失效条件也不同（前者怕轮廓缺失，后者怕标注漏检），
  混在一起会让"值→件"和"链→构造"两种判决互相污染，所以拆开。

三阶段（顺序固定，与图纸无关）：

    C 重建 build_chains()：把散落的 DIMENSION 按
         (图框, 投影轴, 标注线位置, 图层)
       聚类成一条条**共线尺寸链**。同一条链上的分段首尾相接，跨度 = 链的真实总长。
       实测亚振图：1085 个标注 → 497 条链（绝大多数链只有 1 段，这正是"设计图不是
       尺寸施工图"的表现，也是为什么必须靠 E 阶段补）。

    D 分类 classify()：按家具板式构造的**尺寸语义**给值贴标签
         18（±tol）      → 板厚   （柜体/层板/旁板的标准厚度，全图 400+ 处）
         ≤3.2            → 门缝   （门板之间/门与柜体之间的工艺缝）
         40~60           → 收口   （见光板/封板的收口尺寸）
         150~1400        → 柜宽   （单个柜体的净宽区间）
         其它            → 其它
       标签只用于**补链时判"断点两侧是不是柜宽"**，绝不回写图纸没写的东西。

    E 补链 fill_chain_gaps()：**只用一条判据**（刻意保守，宁缺不臆造）
         缺口（跨度 − Σ分段）≈ k×板厚  且  链上存在"两侧都是柜宽"的断点，
         且该**断点的坐标空白宽度 ≈ 板厚**
       → 在该断点补板厚段。
       实补段数 = min(k, 可用断点数, MAX_INSERT) —— **不减去"链上已有板厚段数"**。
       那曾是本方法的第一版口径（min(k − 已有板厚段数, 断点数)），实测是错的：
       亚振链 f3|90|122940.92 的 span=770 / covered=752 / gap=18，分段 12·18·348·356·18，
       断点在 10764.28 宽 18.00、两侧都是柜宽 —— 几何已经把话说死是缺一块板，
       但"已有 2 个板厚段"会把 1−2=−1 算成 0 → 漏判。根因：已有板厚段早已计入
       covered，它们不是重复计数，不能拿来抵扣 k。那两种语境（链内重复 vs 链间缺块）
       混成一个数是错误的，所以本层按几何自洽判，可见 fill_chain_gaps 的 docstring。
       （`mode="arith_deduct"` 保留旧口径仅供对照，生产不用。）

所有函数**不读文件、不联网、不依赖项目其它模块**，输入是
``prepared["dims"]`` / ``prepared["frames"]`` 这种 dict 列表，输出是纯 dict，
便于单测与跨项目复用。
"""


def is_linear_dimension(d):
    """Only resolved linear/aligned dimensions can constrain panel lengths.

    Legacy dictionaries without a DXF type remain compatible. Angular, radial,
    diameter and ordinate values must not become lengths between two edges.
    """
    if d.get("state") == "unresolved" or d.get("dimension_unit") == "degree":
        return False
    kind = d.get("type")
    if kind in (None, ""):
        return True
    try:
        return (int(kind) & 15) in (0, 1)
    except (TypeError, ValueError):
        return False

# 板式家具常用板厚（mm）。柜体/层板/旁板/顶底板普遍 18，背板 5/9，门板 18/25，
# 也有 12/15/16 的薄板。**D 阶段的语义标签"板厚"认这一整组** —— 旧实现只认 18，
# 把 5/9/25 全判成"其它"，与模块自述的「背板 5/9、门板 18/25」自相矛盾。
PLATE_THICKNESS = (5.0, 9.0, 12.0, 15.0, 16.0, 18.0, 25.0)

# 补链用的板厚（E 阶段只补这一种）。**与 PLATE_THICKNESS 是两件事**：
# 前者是"这个尺寸属于板厚类"，后者是"漏掉的那一块按 18 补"。
UNIT_MM = 18.0

# 补链判据容差（mm）。LibreDWG 转出的测量值有 ±0.5 抖动，取 0.6 足够且不会把
# 门缝（≤3.2）或收口（40~60）误当成板厚。
TOL_MM = 0.6

# 同一链的标注线位置合并容差（mm）。同一条链上的分段标注线必须在同一条基线上，
# 但 CAD 里常有 ±1 的绘制误差，2mm 合并不会把相邻两条链（间距通常 ≥150）并掉。
BASE_TOL_MM = 2.0

# 投影轴判定的垂直/水平容差（mm）。起止点在某轴上的投影差小于它即视为该轴。
AXIS_TOL_MM = 1.0

# 单条链最多补几段（防止一条异常链被算术缺口灌进几十段）
MAX_INSERT = 6

# 算术缺口允许的最大"板厚倍数"（k 上限）。**这是实测标定的关键参数**：
#   · 补链的语义是「两个柜宽之间漏画了一块 18 板」→ k 正常是 1~5（亚振 W-C1 是 5）；
#   · k 很大（实测出现过 27/41/45/53）意味着这条链的分段被**整体漏检**，不见了
#     几百毫米的一段——那不是"漏一块板"，是"链没连起来"，补 18 只会造出假构造；
#   · 18 是家具图最常见的值，任何几百毫米的缺口都能凑成 18 的整数倍（737.80/18=40.99
#     恰好整除），所以"整数倍"判据在大缺口下几乎恒成立，必须再用 k 上限兜住。
MAX_K = 8


def _pt(p, i):
    """取坐标点第 i 个分量；容错 list/tuple/None。"""
    try:
        return float(p[i])
    except Exception:                                    # noqa: BLE001
        return None


def _value(d):
    v = d.get("value")
    if v is None:
        return None
    try:
        v = abs(float(v))
    except Exception:                                    # noqa: BLE001
        return None
    return v if v > 0 else None


def axis_of(d, tol=AXIS_TOL_MM):
    """投影轴：0=水平（量 x 方向）、90=垂直（量 y 方向）、None=斜标注或缺依据。

    **优先用 angle 组码（DXF 50，标注线角度）**，缺角度才退回测量点判定。
    为什么必须优先角度 —— 亚振图实测：1085 个标注里 639 个（59%）的
    defpoint2/defpoint3 与 value 不自洽（value=400，两点 dx=400 但 dy=317，斜距 510），
    拿测量点判轴会把这 639 个全判成"斜标注"排除，链只剩 446 个值。
    角度字段与 value 同源，是唯一稳定的判轴依据。

    斜标注（角度非 0/90 的正交族）仍然排除：它们的值不参与任何一条共线链，
    强行归类会让链的跨度（span）凭空变大，进而伪造出算术缺口。
    """
    ang = d.get("angle")
    if ang is not None:
        try:
            a = float(ang) % 180.0
        except Exception:                                # noqa: BLE001
            a = None
        if a is not None:
            # 角度判轴容差：CAD 里正交标注常带 ±0.5° 的绘制误差
            if a <= 0.5 or a >= 179.5:
                return 0
            if abs(a - 90.0) <= 0.5:
                return 90
            return None
    p2, p3 = d.get("defpoint2"), d.get("defpoint3")
    if not p2 or not p3:
        return None
    x2, y2 = _pt(p2, 0), _pt(p2, 1)
    x3, y3 = _pt(p3, 0), _pt(p3, 1)
    if None in (x2, y2, x3, y3):
        return None
    dx, dy = abs(x3 - x2), abs(y3 - y2)
    if dy <= tol and dx > tol:
        return 0
    if dx <= tol and dy > tol:
        return 90
    return None


def base_of(d, axis):
    """标注线位置（链的共线坐标）：水平链取 y，垂直链取 x。

    优先用 defpoint（尺寸线经过点），缺则退回 pos（文字中点）。
    """
    for key in ("defpoint", "pos"):
        p = d.get(key)
        if p:
            v = _pt(p, 1 if axis == 0 else 0)
            if v is not None:
                return v
    return None


def seg_of(d, axis):
    """起止点在该轴上的投影 → (lo, hi)；缺测量点返回 None。"""
    p2, p3 = d.get("defpoint2"), d.get("defpoint3")
    if not p2 or not p3:
        return None
    a = _pt(p2, 0) if axis == 0 else _pt(p2, 1)
    b = _pt(p3, 0) if axis == 0 else _pt(p3, 1)
    if a is None or b is None:
        return None
    return (min(a, b), max(a, b))


def classify(value, unit=UNIT_MM, tol=TOL_MM, plates=PLATE_THICKNESS):
    """尺寸的家具构造语义（只贴标签，不改数值、不生成数据）。

    容错：value 可能是 None/字符串/"18mm" 这类脏值（上游不同读取器给出的类型不一），
    转不成数字就当"未知"，绝不抛异常 —— 本模块要在解析主链路上跑，
    一个脏标注不该让整张图解析失败。

    "板厚"认 PLATE_THICKNESS 整组（5/9/12/15/16/18/25），不是只认 18：
    只认 18 会把背板 5/9、门板 25 全判成"其它"，与模块自述口径矛盾；
    而"补链补 18"是另一件事（fill_chain_gaps 的 unit 参数），不受这里影响。
    """
    if value is None:
        return "未知"
    try:
        v = abs(float(value))
    except (TypeError, ValueError):
        return "未知"
    if any(abs(v - t) <= tol for t in (plates or (unit,))):
        return "板厚"
    if v <= 3.2:
        return "门缝"
    if 40.0 <= v <= 60.0:
        return "收口"
    if 150.0 <= v <= 1400.0:
        return "柜宽"
    return "其它"


def frame_of_point(x, y, frames, fallback=True):
    """点落框归属：返回**面积最小**的包含框（多框重叠时取最内层）。

    亚振图 14 个图框互相重叠（13996 宽的框横跨旁边 8957 的框），取"最近中心"
    会把同一视图的标注分到错误图框；取最小包含框才符合"标注跟着它所在的图"。

    fallback —— **两种语义必须分开，不能一个函数糊弄两种用途**：
      True（默认，给设计标注用）：没有包含框时退回最近中心。
        理由：设计施工图有大量标注画在图框外（实测亚振 509 条文字里 64 条在框外），
        一律丢弃会让召回率下降，归到最近框至少不丢行。
      False（**尺寸链必须用这个**）：没有包含框就返回 None。
        理由：尺寸链的 span/gap 是**按框内分段坐标算的**，把框外的标注塞进框内链，
        会把该链的跨度一下子拉大、凭空造出算术缺口 —— 亚振实测最左侧第 15 张图
        （x[92002,99976]）整张在 14 个图框之外，它的标注全部会被 fallback 归到最近的
        图框 1，直接污染图框 1 的链。尺寸链只认"确凿落在框内"。
    """
    if x is None or y is None or not frames:
        return None
    best, best_area = None, None
    for f in frames:
        try:
            if (float(f["x0"]) <= x <= float(f["x1"])
                    and float(f["y0"]) <= y <= float(f["y1"])):
                a = (float(f["x1"]) - float(f["x0"])) * (float(f["y1"]) - float(f["y0"]))
                if best_area is None or a < best_area:
                    best, best_area = f, a
        except Exception:                                # noqa: BLE001
            continue
    if best is not None:
        return best
    if not fallback:
        return None
    bd = None
    for f in frames:
        try:
            cx = (float(f["x0"]) + float(f["x1"])) / 2.0
            cy = (float(f["y0"]) + float(f["y1"])) / 2.0
            dd = (x - cx) ** 2 + (y - cy) ** 2
            if bd is None or dd < bd:
                bd, best = dd, f
        except Exception:                                # noqa: BLE001
            continue
    return best


def build_chains(dims, frames=None, base_tol=BASE_TOL_MM):
    """C 阶段：把散标注聚成共线尺寸链。

    聚类键 =(图框编号, 投影轴, 标注线位置四舍五入到 base_tol, 图层)。
    返回链列表，每项：
      {frame_idx, frame, axis, base, layer, span, segs:[{lo, hi, value, text, cls}],
       covered, gap, n_seg}
       span     = 链首末分段的坐标跨度（不是 Σ值，避免漏段时分段值自我印证）
       covered  = Σ分段值（图纸实测值之和）
       gap      = span − covered（漏段/断链的算术缺口）

    只有 1 段的链照样保留 —— 它正是"标注已检出但链没连起来"的证据，
    下游补链与否由 fill_chain_gaps 判，不在这里预筛。
    """
    chains = []
    # ★ 2026-11-17 修（聚类量化边界）：旧实现把 base 量化成桶
    #   `round(base/base_tol)`，桶边界会把相距 ≤tol 的两条标注拆到不同链 ——
    #   base=1002 → round(501.0)=501、base=1003 → round(501.5)=502（banker's rounding
    #   还会把 500.5 舍到 500、501.5 进到 502），差 1mm 却分链，链被拆碎后
    #   span 变小、gap 失真，直接喂坏 E 阶段补链判据。
    #   改为**组内按基线排序后贪心合并**：只跟"上一个已入链的 base"比，
    #   相距 ≤base_tol 就并入，保证"距离 ≤容差 必同链"，且结果与输入顺序无关。
    _raw = {}
    for d in (dims or []):
        if not is_linear_dimension(d):
            continue
        v = _value(d)
        if v is None:
            continue
        ax = axis_of(d)
        if ax is None:
            continue
        base = base_of(d, ax)
        if base is None:
            continue
        seg = seg_of(d, ax)
        if not seg:
            continue
        fi = None
        if frames:
            p = d.get("pos") or d.get("defpoint")
            # ★ fallback=False：框外标注不进任何框的链（见 frame_of_point 注释）
            f = frame_of_point(_pt(p, 0), _pt(p, 1), frames, fallback=False) if p else None
            if f is not None:
                for i, ff in enumerate(frames):
                    if ff is f:
                        fi = i
                        break
        layer = str(d.get("layer") or "")
        _raw.setdefault((fi, ax, layer), []).append((base, v, seg, d))
    for (fi, ax, layer), items in _raw.items():
        items.sort(key=lambda t: t[0])
        cur = None
        for base, v, seg, d in items:
            _seg = {"lo": seg[0], "hi": seg[1], "value": round(v, 2),
                    "text": str(d.get("text") or ""),
                    "cls": classify(v)}
            # ⚠ 与**簇首** base 比，不是与"上一个"比：后者会链式漂移
            #   （1002→1004→1006→…每步都差 ≤2，最后并成跨 20mm 的一条假链）。
            if cur is not None and abs(base - cur["base"]) <= base_tol:
                cur["segs"].append(_seg)
            else:
                cur = {"frame_idx": fi, "axis": ax, "base": base,
                       "layer": layer, "segs": [_seg]}
                chains.append(cur)
    out = []
    for ch in chains:
        segs = sorted(ch["segs"], key=lambda s: s["lo"])
        span = round(segs[-1]["hi"] - segs[0]["lo"], 2) if segs else 0.0
        covered = round(sum(s["value"] for s in segs), 2)
        out.append({
            "frame_idx": ch["frame_idx"],
            "frame": (frames[ch["frame_idx"]] if frames and ch["frame_idx"] is not None else None),
            "axis": ch["axis"],
            "base": round(ch["base"], 2),
            "layer": ch["layer"],
            "span": span,
            "covered": covered,
            "gap": round(span - covered, 2),
            "n_seg": len(segs),
            # 链身份串：给人工锚定表（F 阶段）当稳定主键用
            "key": "f%s|%s|%s|%s" % (ch["frame_idx"], ch["axis"],
                                     round(ch["base"], 2), ch["layer"]),
            "segs": segs,
        })
    out.sort(key=lambda c: (c["frame_idx"] if c["frame_idx"] is not None else -1, c["axis"], c["base"]))
    return out


def chain_breaks(chain, tol=TOL_MM):
    """链内**坐标断点**：相邻两段之间没有任何分段覆盖的空白区间。

    返回 [{at, size, left, right, left_cls, right_cls, both_cabinet}]，按 size 降序。
    「两侧都是柜宽」是 E 阶段唯一认可的插入位置证据 —— 因为家具立面里两个柜子之间
    唯一的确定性构造就是一块 18 板（中立板/旁板），而相邻的柜宽段正好跨过它。
    """
    segs = sorted((chain or {}).get("segs") or [], key=lambda s: s["lo"])
    brk = []
    for a, b in zip(segs, segs[1:]):
        size = round(b["lo"] - a["hi"], 2)
        if size <= tol:
            continue
        lc, rc = a.get("cls"), b.get("cls")
        brk.append({"at": round(a["hi"], 2), "size": size,
                    "left": a, "right": b,
                    "left_cls": lc, "right_cls": rc,
                    "both_cabinet": (lc == "柜宽" and rc == "柜宽")})
    brk.sort(key=lambda x: -x["size"])
    return brk


def fill_chain_gaps(chain, unit=UNIT_MM, tol=TOL_MM, max_insert=MAX_INSERT, mode="break"):
    """E 阶段：确定性补链（**只用一条判据**，几何自洽）。

    判据（必须同时成立）：
      ① gap = span − covered ≈ k×unit，1 ≤ k ≤ MAX_K（算术闭合，且缺口量级合理）；
      ② 链上存在一个断点，其**坐标空白宽度 ≈ unit**（正好是一块板的厚度），
         且断点左右两侧都是柜宽 —— 即「两个柜子之间有一道恰好 18 的空白」。

    为什么用「断点尺寸 ≈ unit」而不是「k 减去已有板厚段数」：
      实测亚振图链 f3|90|122940.92 —— span=770 / covered=752 / gap=18，
      分段是 12·18·348·356·18，断点在 10764.28 处宽 **18.00**、两侧都是柜宽。
      几何已经把话说死了：这里就是一个 18 的空白 = 缺一块板，必须补。
      但「已有 2 个板厚段」会把 k−n = 1−2 = −1 算成 0 → 漏判。
      原因：已有板厚段早已计入 covered，它们不是"重复计数"，不该拿来抵扣 k。
      那是把两个不同语境（链内重复 vs 链间缺块）混成一个数。
      所以本模块按**几何自洽**判：断点宽 = unit 才补，宽 ≠ unit（如 993）就算算术
      能凑成整数倍也不补 —— 那种情况是整段缺失，补一块 18 只会造出假构造。

    mode（保留分歧的另一口径，不默认启用）：
      "break"      —— 默认，几何自洽（断点宽 = unit 且两侧柜宽）
      "arith_deduct" —— 案例报告里描述的「k − 已有板厚段数」，实测在该图上会漏判，
                       留作对照，不要在生产上切过去。

    返回诊断 dict（补没补、为什么、各分量多少），**不修改入参**：
      {inserted:[{at, value}], k_arith, n_unit_existing, n_candidate,
       gap_before, gap_after, reason}
    """
    ch = chain or {}
    span = float(ch.get("span") or 0.0)
    covered = float(ch.get("covered") or 0.0)
    gap = round(span - covered, 2)
    segs = ch.get("segs") or []
    res = {"inserted": [], "gap_before": gap, "gap_after": gap,
           "k_arith": 0, "n_unit_existing": 0, "n_candidate": 0, "reason": ""}
    # n_unit_existing 的口径是「链上已有几块 **unit 厚** 的板」，不是"几块任意板厚"：
    #   classify 认 5/9/12/15/16/18/25 整组，拿 cls=="板厚" 统计会把 5 背板算成
    #   "已有 18 板"，让 arith_deduct 模式的抵扣数虚高。这里按数值精确判。
    n_unit = sum(1 for s in segs
                 if abs(float(s.get("value") or 0) - float(unit)) <= tol)
    res["n_unit_existing"] = n_unit
    if gap <= tol:
        res["reason"] = "无算术缺口"
        return res
    k = gap / float(unit)
    ki = int(round(k))
    if ki < 1 or abs(k - ki) > tol / float(unit):
        res["reason"] = "缺口 %.2f 不是 %.0f 的整数倍（疑似漏检整段，交人工）" % (gap, unit)
        return res
    res["k_arith"] = ki
    if ki > MAX_K:
        res["reason"] = ("算术缺口 %.2f = %d×%.0f，超出 k 上限 %d → 判为链内分段整体漏检"
                         "（不是漏一块板），补 18 会造出假构造，交人工"
                         % (gap, ki, unit, MAX_K))
        return res
    brk = chain_breaks(ch, tol)
    if mode == "arith_deduct":
        cand = [b for b in brk if b["both_cabinet"]]
        n = max(0, min(ki - n_unit, len(cand), max_insert))
    else:
        # ★ 几何自洽：断点空白正好一块板厚，且两侧都是柜宽
        cand = [b for b in brk
                if b["both_cabinet"] and abs(b["size"] - float(unit)) <= tol]
        n = max(0, min(ki, len(cand), max_insert))
    res["n_candidate"] = len(cand)
    if not cand:
        near = [b for b in brk if b["both_cabinet"]]
        res["reason"] = ("算术缺口 %d×%.0f，但链上没有宽≈%.0f 且两侧柜宽的断点"
                         "（两侧柜宽的断点 %d 个，宽度都不对）→ 不补（防臆造）"
                         % (ki, unit, unit, len(near)))
        return res
    if n <= 0:
        res["reason"] = "无可用插入点"
        return res
    for b in cand[:n]:
        res["inserted"].append({"at": b["at"], "value": round(float(unit), 2),
                                "size": b["size"]})
    res["gap_after"] = round(gap - n * float(unit), 2)
    res["reason"] = ("补 %d×%.0f（算术缺口 k=%d，断点宽 %.2f，两侧柜宽 %d 处）"
                     % (n, unit, ki, cand[0]["size"], len(cand)))
    return res


def summarize(dims, frames=None):
    """一次性产出「链 + 分类统计 + 补链建议」，供解析结果与提示词共用。

    返回：
      {n_dim, n_used, n_skipped, chains:[...], stats:{板厚:n,...},
       fills:[{chain_key, ...诊断}], n_fill}
    `n_skipped` = 斜标注/缺测量点被排除的数量 —— 这个数要露出来，
    否则"497 条链"会被误读成"497 处构造"。
    """
    used, stats, chains = 0, {}, []
    chains = build_chains(dims, frames=frames)
    for c in chains:
        used += c["n_seg"]
        for s in c["segs"]:
            stats[s["cls"]] = stats.get(s["cls"], 0) + 1
    fills = []
    for c in chains:
        r = fill_chain_gaps(c)
        if r["inserted"] or (r["k_arith"] and not r["inserted"]):
            fills.append(dict(r, chain_key=c["key"], span=c["span"],
                              covered=c["covered"], n_seg=c["n_seg"]))
    n_chain_multi = sum(1 for c in chains if c["n_seg"] > 1)
    return {
        "n_dim": len(dims or []),
        "n_used": used,
        "n_skipped": len(dims or []) - used,
        "n_chain": len(chains),
        "n_chain_multi": n_chain_multi,
        "chains": chains,
        "stats": stats,
        "fills": fills,
        "n_fill": sum(len(f["inserted"]) for f in fills),
    }


def _panel_len(p, k, default=None):
    if isinstance(p, dict):
        return p.get(k, default)
    return getattr(p, k, default)


def _spec_dims(spec):
    """'680*540.5*18' → [680.0, 540.5, 18.0]（按书写顺序，不排序）。"""
    import re as _re
    return [float(x) for x in _re.findall(r"\d+(?:\.\d+)?", str(spec or ""))[:3]]


def validate_panel_set(panels, cabinet, t=None, back_t=None,
                       inset=True, back_mode="overlay", tol=1.0):
    """跨件尺寸闭合校验：同一柜体的一组板件必须能拼回柜体外形。

    ★ 2026-11-20 新增。旧实现只有 `build_chains` 里「同视图同轴 span vs covered」
    的单链闭合，**没有跨视图/跨件校验** —— 于是「旁板通高 680 + 顶底板通长 1016」
    这种重叠 36mm（2×板厚）的组合能一路走到开料，也能让背板宽 1052 > 柜宽 1016
    静默通过。

    判据（全部确定性，不做经验修正）：
      · 竖通件（侧板/中侧板/收口板）L 必须闭合柜体高：
        顶板内嵌 → 侧板 L=柜高；顶板通长压顶 → 侧板 L=柜高−顶板厚（900−18=882）；
        中侧板始终 L=柜高−2×板厚（上下各一块内嵌板）；
      · 横向件（顶/底/层板）L 必须等于内净宽 W-2×板厚；若 L≈柜体总宽 → 与通高旁板
        重叠 2×板厚，判 blocker；
      · 背板宽/高不得超过柜体外廓；
      · 门板高/宽不得超过柜体外廓。

    返回 [{severity: blocker|warning, code, message, panel}]，空列表 = 闭合。
    """
    from common.panel_roles import classify_role, CROSS_ROLES

    out = []
    W = float(_panel_len(cabinet, "width_mm", 0) or 0)
    H = float(_panel_len(cabinet, "height_mm", 0) or 0)
    D = float(_panel_len(cabinet, "depth_mm", 0) or 0)
    tt = float(t or 0) or 18.0
    inner_w = W - 2 * tt

    for pn in (panels or []):
        name = str(_panel_len(pn, "name", "") or "")
        role = classify_role(name)
        dims = _spec_dims(_panel_len(pn, "spec", ""))
        if len(dims) < 2 or W <= 0 or H <= 0:
            continue
        L, Wd = dims[0], dims[1]
        if L <= 0 or Wd <= 0:
            continue          # 零/负尺寸（图上 "0" 标注）不进闭合判定，按缺口处理

        if role in ("side_left", "side_right", "side") and H > 0:
            # 顶板内嵌：侧板通高；顶板通长压顶：侧板高 = H − 顶板厚（900−18=882）。
            expected_h = H if inset else H - tt
            if abs(L - expected_h) > tol:
                out.append({
                    "severity": "blocker", "code": "height_mismatch", "panel": name,
                    "message": "%s L=%.1f 与%s构造的侧板高 %.1f 不符（差 %.1f）—— "
                               "%s"
                               % (name, L, "顶板内嵌" if inset else "顶板通长压顶",
                                  expected_h, L - expected_h,
                                  "竖通件必须等于柜高" if inset else
                                  "顶板厚 %.0f 压顶，侧板须扣减" % tt)})
        elif role == "mid_side" and H > 0:
            expected_h = H - 2 * tt
            if abs(L - expected_h) > tol:
                out.append({
                    "severity": "blocker", "code": "height_mismatch", "panel": name,
                    "message": "%s L=%.1f 与内高 %.1f 不符（差 %.1f）—— "
                               "中侧板上下各留一块板厚 %.0f" % (
                                   name, L, expected_h, L - expected_h, tt)})

        if role in CROSS_ROLES:
            if inset and abs(L - W) <= tol and abs(L - inner_w) > tol:
                out.append({
                    "severity": "blocker", "code": "overlap_full_width", "panel": name,
                    "message": "%s L=%.1f 取的是柜体总宽，但旁板通高（顶/底板内嵌）—— "
                               "两者在四角重叠 2×%.0f=%.0f，应改为内净宽 %.1f"
                               % (name, L, tt, 2 * tt, inner_w)})
            elif abs(L - (inner_w if inset else W)) > tol:
                out.append({
                    "severity": "warning", "code": "cross_len_mismatch", "panel": name,
                    "message": "%s L=%.1f 与%s构造的期望值 %.1f 不符（差 %.1f）"
                               % (name, L, "内嵌" if inset else "通长",
                                  inner_w if inset else W, L - (inner_w if inset else W))})

        if role == "back":
            if Wd > W + tol:
                out.append({
                    "severity": "blocker", "code": "back_wider_than_cabinet", "panel": name,
                    "message": "背板宽 %.1f 超出柜体总宽 %.1f（超 %.1f）—— 背板不可能比柜体外廓还宽"
                               % (Wd, W, Wd - W)})
            if L > H + tol:
                out.append({
                    "severity": "blocker", "code": "back_taller_than_cabinet", "panel": name,
                    "message": "背板高 %.1f 超出柜体总高 %.1f（超 %.1f）"
                               % (L, H, L - H)})

        if role == "door":
            if L > H + tol:
                out.append({
                    "severity": "blocker", "code": "door_taller_than_cabinet", "panel": name,
                    "message": "门板高 %.1f 超出柜体总高 %.1f" % (L, H)})
            if Wd > W + tol:
                out.append({
                    "severity": "blocker", "code": "door_wider_than_cabinet", "panel": name,
                    "message": "单扇门宽 %.1f 超出柜体总宽 %.1f" % (Wd, W)})

    out.sort(key=lambda x: 0 if x["severity"] == "blocker" else 1)
    return out


def validate_view_projection(dims_by_view, tol=1.5):
    """三视图投影闭合校验（尺寸必须由标注/坐标/封闭轮廓互证）。

    返回 {"ok": bool, "issues": [...], "checked_pairs": n, "blockers": [...]}：
      · ok=False 表示存在 blocker（投影不一致 / 非正数 / 非数值）；
      · warning（缺一侧、单视图缺闭合边）不拦，但必须写进报告，不能静默。

    与 `validate_panel_set` 的分工：那个校验「板件规格与柜体构造」是否闭合，
    这个校验「三视图之间」是否闭合 —— 前者管部件，后者管取数源头。
    """
    issues, n_pairs = [], 3
    try:
        from common.drawing_views import PROJECTION_PAIRS, projection_checks
        n_pairs = len(PROJECTION_PAIRS)
        issues = projection_checks(dims_by_view, tol=tol)
    except Exception as e:                                   # noqa: BLE001
        issues = [{"severity": "blocker", "code": "projection_check_failed",
                   "message": "三视图投影校验未执行：%s: %s" % (type(e).__name__, e)}]
    blockers = [x for x in issues if x.get("severity") == "blocker"]
    return {"ok": not blockers, "issues": issues,
            "blockers": blockers, "checked_pairs": n_pairs}


__all__ = ["UNIT_MM", "TOL_MM", "BASE_TOL_MM", "AXIS_TOL_MM", "MAX_INSERT",
           "PLATE_THICKNESS", "axis_of", "base_of", "seg_of", "classify",
           "frame_of_point", "build_chains", "chain_breaks", "fill_chain_gaps",
           "summarize", "validate_panel_set", "validate_view_projection"]
