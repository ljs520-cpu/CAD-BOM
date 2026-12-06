# -*- coding: utf-8 -*-
"""business_logic.biz_dim_chain —— 尺寸链聚类 / 分段值语义分类 / 缺段确定性修复。

为什么存在
----------
现有链路（cad_dxf → cad_frames → cad_dim_anchor）已把 DIMENSION 的
actual_measurement 取值并锚定到轮廓，但**没有任何模块把一堆散标注重新组织成
「一条尺寸链」**：同一视图中、同一条尺寸线、同一方向、连续排列的一串分段值。

没有链，就答不了板式家具 BOM 最核心的一问 ——「这段墙被 18 板厚分成了几个柜、
各宽多少」。2026-11-16 亚振无锡 602# 图纸只能靠人工锁定基线（定稿版 SPEC 表是
人肉填的 (frame, axis, base) 三元组），本模块把那次人工判断固化成算法。

三步：
  ① cluster_chains()    按 (图框, 投影轴, **尺寸线坐标**, layer) 聚链，并在大间隙处断开；
  ② classify_segments() 给每个分段值打语义标签（板厚/门缝/收口/柜宽/其他）；
  ③ repair_chain()      按**相邻段的几何间隙**确定性补回漏标的板厚段。

三个踩过的坑（都已在实现里修正，改代码前先读）
----------------------------------------------
· **基线必须取 defpoint，不能取 pos（文字中点）**
  实测亚振无锡 C 立面主墙竖向链：
      pos.x       = 138318 → 只聚到 5 段（只剩柜宽，18 板厚全丢）
      defpoint.x  = 138368 → 聚到 9 段 = 283+18+363+18+453+18+503+490+18 ✅
  AutoCAD 为避让文字重叠，会把同链各段文字错开排版，pos 各不相同；
  同一条链共用一根尺寸线，defpoint 一致。取 pos 聚链 = 系统性丢板厚段。

· **缺段判据必须用「相邻段几何间隙」，不能用「跨度 − 分段合计」**
  反例：base 6613 的链由 4 段组成，前两段在 x 128842~129296、后两段在
  x 130034~130488，中间 737.8mm 空档 —— 那是**两个独立柜共用一条尺寸线**，
  不是漏标板厚。用全局 span−total 会算出 737.8 = 41×18，凭空补出 41 块板
  （实测确实补出来了，链从 4 段变 45 段）。正确做法：gap 远超板厚 → 链在此断开。

· **不按「差不多少就抹平」**
  放样误差（2.01 / 662.16 这类）必须留着让人看见；抹平后 BOM 每个数字都对不上
  图纸，比缺段更糟。修复只认 gap ≈ k×板厚（k 很小）这一条硬判据，补不动的
  原样留着并写进 issues。

只依赖 dims 的通用字段（value / pos / defpoint / defpoint2 / defpoint3），
不依赖 dimtype 位码（那是复合位，读它反而容易错）。
"""
from __future__ import annotations

from dataclasses import dataclass, field

# ---- 默认参数（可被 bom_rules["dim_chain_rules"] 覆盖）----
# 判据与「板式家具」品类绑定：18 主流板厚，2mm 门缝，40~60 收口/压条，
# 150~1400 单柜合理宽度。跨品类改规则，不要改代码。
_DEF = {
    "chain_thickness_mm": 18.0,  # 尺寸链板厚基准（链中反复出现的那一个值）
    "thickness_tol": 0.7,        # 板厚 / 间隙识别容差
    "seam_max_mm": 3.2,          # ≤ 此值视为门缝
    "trim_min_mm": 40.0,         # 收口下界
    "trim_max_mm": 60.0,         # 收口上界
    "body_min_mm": 150.0,        # 单柜宽度下界
    "body_max_mm": 1400.0,       # 单柜宽度上界（超此值多为整体连柜，需人工确认）
    "base_tol_mm": 1.0,          # 同一条尺寸线允许的坐标抖动
    "axis_min_ratio": 0.85,      # 测量点在主轴上投影占比 ≥ 此值才判为该轴
    "min_segments": 2,           # 少于 2 段不成链
    "max_gap_mm": 100.0,         # 相邻段间隙 > 此值 → 链断开（不同柜 / 不同墙段）
    "max_repair_k": 2,           # 单处最多补几块板厚；更多属异常，拒绝修复
    "tol_rel": 0.005,            # 尺寸等式相对容差（0.5%，由 biz_dimension_solver 消费）
    "low_confidence_threshold": 0.5,  # 无约束尺寸的置信度上限
}

# 语义标签
K_THICK = "thickness"    # 板厚
K_SEAM = "seam"          # 门缝
K_TRIM = "trim"          # 收口 / 压条
K_BODY = "body"          # 柜体宽度
K_OTHER = "other"        # 其他（大跨度整体尺寸、孔距等）


def _params():
    """读规则配置，缺项落回 _DEF（配置坏了也不炸主流程）。"""
    p = dict(_DEF)
    try:
        from business_logic.bom_rules import get_rules as _get_rules
        cfg = _get_rules("dim_chain_rules") or {}
        # 兼容旧配置键 thickness_mm；新键 chain_thickness_mm 优先。
        if "thickness_mm" in cfg and "chain_thickness_mm" not in cfg:
            cfg = dict(cfg, chain_thickness_mm=cfg.get("thickness_mm"))
        for k, v in (cfg or {}).items():
            if k in p:
                try:
                    p[k] = type(p[k])(v)
                except (TypeError, ValueError):
                    pass
    except Exception as _e:                                  # noqa: BLE001
        # 读配置失败只退回内置默认值，绝不阻断尺寸链解析（silent-by-design），
        # 但必须留痕 —— 静默降级会让「规则改了却没生效」无从查起。
        print("[尺寸链] 规则 dim_chain_rules 读取失败，退回内置默认值：%s: %s"
              % (type(_e).__name__, _e))
    return p


# ============================ 数据结构 ============================
@dataclass
class ChainSegment:
    """链中的一个分段。

    start/end 是该段在投影轴上的区间（图面坐标 mm）。
    ★ 几何区间是**唯一可信的连续性证据**：图纸漏标某个 18 时，那 18mm 的空档
      仍然存在于几何上，只是没有对应的标注值 —— 这正是修复的落点。
    """
    value: float
    start: float
    end: float
    kind: str = K_OTHER
    dim_index: int = -1          # 回指 dims 下标，便于追溯原始实体
    synthesized: bool = False    # True = repair_chain 补出来的，图纸没有这一标

    @property
    def span_mm(self) -> float:
        return abs(self.end - self.start)


@dataclass
class DimChain:
    """一条尺寸链（同一图框 / 同一轴 / 同一尺寸线的一串连续标注）。"""
    frame: str
    axis: str                    # 'h' 水平 / 'v' 垂直
    base: float                  # 尺寸线坐标（水平链取 y，垂直链取 x）
    layer: str = ""
    segments: list = field(default_factory=list)      # List[ChainSegment]
    issues: list = field(default_factory=list)        # 未修复的疑点（人工复核）
    repaired: list = field(default_factory=list)      # 已执行的修复动作说明
    totals: list = field(default_factory=list)        # 被剔除的「总尺寸」标注值

    # ---- 派生量 ----
    @property
    def span(self) -> float:
        """链首段起点到末段终点的总跨度（含段间空档）。"""
        if not self.segments:
            return 0.0
        return round(max(s.end for s in self.segments) - min(s.start for s in self.segments), 2)

    @property
    def total(self) -> float:
        """各分段**值**之和（不含空档）。"""
        return round(sum(s.value for s in self.segments), 2)

    @property
    def gaps(self) -> float:
        """段间空档总量 = 跨度 − 分段合计。"""
        return round(self.span - self.total, 2)

    @property
    def delta(self) -> float:
        """闭合差。≈0 = 各段值与几何完全吻合，链路可信。"""
        return self.gaps

    @property
    def closed(self) -> bool:
        return abs(self.delta) <= 0.6

    def bodies(self):
        """柜宽段（BOM 里「一个柜」的最小来源）。"""
        return [s for s in self.segments if s.kind == K_BODY]

    def text(self):
        """人类可读串：283 + 18 + 363 + …（补出来的段加 * 标记）。"""
        return " + ".join(
            ("%g*" % s.value if s.synthesized else "%g" % s.value)
            for s in self.segments)

    def to_dict(self):
        return {
            "frame": self.frame,
            "axis": self.axis,
            "base": round(self.base, 2),
            "layer": self.layer,
            "span": self.span,
            "total": self.total,
            "gap": self.gaps,
            "closed": self.closed,
            "n": len(self.segments),
            "text": self.text(),
            "segments": [
                {"value": round(s.value, 3), "kind": s.kind,
                 "start": round(s.start, 2), "end": round(s.end, 2),
                 "synthesized": s.synthesized, "dim_index": s.dim_index}
                for s in self.segments
            ],
            "bodies": [round(s.value, 2) for s in self.bodies()],
            "totals": list(self.totals),
            "issues": list(self.issues),
            "repaired": list(self.repaired),
        }


# ============================ ① 轴与几何区间 ============================
def _axis_interval(dim, p):
    """判定标注投影轴，返回 (axis, lo, hi)。

    用 defpoint2/defpoint3（DXF 13/14 组 = 线性标注的真实测量点）判轴：
    两点在哪个轴上距离大，这条标注量的就是哪个方向。
    缺 13/14 组时退回 defpoint + defpoint3（斜标注的几何兜底）。
    """
    p2, p3 = dim.get("defpoint2"), dim.get("defpoint3")
    if p2 and p3:
        try:
            x2, y2, x3, y3 = float(p2[0]), float(p2[1]), float(p3[0]), float(p3[1])
        except (IndexError, TypeError, ValueError):
            return None, 0.0, 0.0
        dx, dy = abs(x2 - x3), abs(y2 - y3)
        s = dx + dy
        if s <= 0:
            return None, 0.0, 0.0
        if dx / s >= p["axis_min_ratio"]:
            return "h", min(x2, x3), max(x2, x3)
        if dy / s >= p["axis_min_ratio"]:
            return "v", min(y2, y3), max(y2, y3)
        return None, 0.0, 0.0          # 斜标注（对齐标注）不入链
    d1, d2 = dim.get("defpoint"), dim.get("defpoint3")
    if d1 and d2:
        try:
            x1, y1, x2b, y2b = float(d1[0]), float(d1[1]), float(d2[0]), float(d2[1])
        except (IndexError, TypeError, ValueError):
            return None, 0.0, 0.0
        if abs(x1 - x2b) >= abs(y1 - y2b):
            return "h", min(x1, x2b), max(x1, x2b)
        return "v", min(y1, y2b), max(y1, y2b)
    return None, 0.0, 0.0


def _base_of(dim, axis, lo, hi):
    """尺寸线坐标 —— 聚链主键。

    ★ 必须优先 defpoint（DXF 10 组 = 尺寸线经过点）：同一条链共用一根尺寸线，
      该值一致。**绝不能用 pos（文字中点）** —— 为避让重叠，同链各段文字错开
      排版，用它会系统性丢掉板厚段（实测只聚到 5 段而非 9 段）。

    只有 defpoint 缺失时才退到两测量点中点（此时本就不太可靠，链会碎，但不会错补）。
    """
    dp = dim.get("defpoint")
    if dp:
        try:
            return float(dp[1]) if axis == "h" else float(dp[0])
        except (IndexError, TypeError, ValueError):
            pass
    return (lo + hi) / 2.0


# ============================ ② 聚类 ============================
def _frame_name_of(dim, frames):
    """标注归属图框名。frames 为 assign_to_frames 的 bucket 时直接用其 frame。"""
    if isinstance(frames, dict) and frames.get("frame"):
        return str(frames["frame"])
    if isinstance(frames, (list, tuple)):
        pos = dim.get("pos")
        if not pos or len(pos) < 2:
            return ""
        try:
            x, y = float(pos[0]), float(pos[1])
        except (TypeError, ValueError):
            return ""
        for f in frames:
            try:
                if float(f["x0"]) <= x <= float(f["x1"]) and float(f["y0"]) <= y <= float(f["y1"]):
                    return str(f.get("name") or "")
            except (KeyError, TypeError, ValueError):
                continue
    return ""


def _drop_totals(segs):
    """剔掉「总尺寸」标注：区间完整包含 ≥2 个其它段者。

    一条链上常同时标着总长与各分段（如 2182 与 283/363/…）。总长不是分段，
    混进来会让 body 列表多出一个 2182 的假柜。这里把它挑出来，值记到 chain.totals
    供校核用（span 与总长标注应一致）。
    """
    totals = []
    if len(segs) < 3:
        return segs, totals
    keep = []
    for i, s in enumerate(segs):
        inner = 0
        for j, o in enumerate(segs):
            if i == j:
                continue
            if s.start - 0.7 <= o.start and o.end <= s.end + 0.7:
                inner += 1
        if inner >= 2:
            totals.append(round(s.value, 2))
        else:
            keep.append(s)
    return (keep if keep else segs), totals


def cluster_chains(dims, frames=None, tol=None, max_gap=None):
    """把 DIMENSION 列表聚成尺寸链。

    dims    —— raw["dims"] 条目（需含 value / pos / defpoint / defpoint2 / defpoint3）
    frames  —— 可选；detect_frames 的 list，或 assign_to_frames 的单个 bucket

    ★ 为什么按 layer 一起分组：同一尺寸线上下常叠着两套标注（轮廓标注 + 孔位标注），
      layer 不同、语义也不同。混在一起会把「孔距 300」当成「柜宽 300」。

    返回 (chains, skipped)。skipped 是被丢弃原因的计数，便于诊断（不静默丢数据）。
    """
    p = _params()
    tol = p["base_tol_mm"] if tol is None else tol
    max_gap = p["max_gap_mm"] if max_gap is None else max_gap

    skipped = {"no_value": 0, "diagonal": 0, "no_axis": 0}
    groups = {}
    for i, d in enumerate(dims or []):
        v = d.get("value")
        if v is None:
            skipped["no_value"] += 1
            continue
        try:
            val = float(v)
        except (TypeError, ValueError):
            skipped["no_value"] += 1
            continue
        if val <= 0:
            skipped["no_value"] += 1
            continue
        axis, lo, hi = _axis_interval(d, p)
        if not axis:
            skipped["diagonal"] += 1     # 斜标注 / 缺定义点，不是链段
            continue
        base = _base_of(d, axis, lo, hi)
        frame_name = _frame_name_of(d, frames)
        layer = str(d.get("layer") or "")
        # 基线量化到 tol 网格，避免 12556.3 / 12555.8 分裂成两条链
        groups.setdefault((frame_name, axis, layer, round(base / tol)), []).append(
            (lo, hi, val, i, base))

    chains = []
    # ---- 阶段 A：按 base 粗分组（同一条尺寸线上的标注）----
    for (frame_name, axis, layer, bkey), items in list(groups.items()):
        uniq = {}
        for lo, hi, val, i, base in items:
            key = (round(lo / tol), round(hi / tol))
            # 同区间取绝对值较小者（分段值更可能正确；总尺寸另有剔除逻辑）
            if key not in uniq or val < uniq[key][2]:
                uniq[key] = (lo, hi, val, i, base)
        segs = [ChainSegment(value=round(r[2], 4), start=r[0], end=r[1], dim_index=r[3])
                for r in sorted(uniq.values(), key=lambda r: (r[0], r[1]))]
        segs = _dedupe_overlap(segs)
        if not segs:
            continue

        # 阶段 B：按区间连通性切分（同一 base 上可能有互不相干的几段墙）
        for part in _split_by_gap(segs, max_gap):
            kept, totals = _drop_totals(part)
            chains.append(DimChain(
                frame=frame_name, axis=axis,
                base=round(_dominant_base(part, dims), 2),
                layer=layer, segments=kept, totals=totals))

    # ---- 阶段 C：全局缝合（跨 base 组）----
    # AutoCAD 会把同一面墙的标注分到**两根相差 0.03mm 的尺寸线**上，
    # 粗分组后落在不同 group 里，但区间首尾相接 → 必须合回一条链。
    # 实测亚振 A 立面地柜：base 12556.14 段(x 102911~105174) 与
    # base 12556.11 段(x 105174~106208) 是同一面墙，缝合后才是完整链。
    chains = _stitch_chains(chains, max_gap)

    # ---- 阶段 D：总尺寸标注归位 ----
    # 436 这类「含两侧板厚的整体标注」被 AutoCAD 放在另一根尺寸线上，
    # 粗分组时自成一条链。它其实是总尺寸，不该当分段，要归到被它覆盖的链上。
    chains = _attach_totals(chains, dims, max_gap)

    for ch in chains:
        if len(ch.segments) < p["min_segments"]:
            ch.issues.append("单段标注（整段体量，按连柜待人工确认门数/分仓）")

    chains = [c for c in chains if c.segments]
    chains.sort(key=lambda c: (c.frame, c.axis, -c.base))
    return chains, skipped


def _stitch_chains(chains, max_gap):
    """把被 AutoCAD 拆到不同尺寸线上的同一面墙重新缝合。

    判据：两条链的区间首尾相接或交叠（gap ≤ max_gap），且 frame/axis/layer 一致。
    ★ 缝合后 base 取「覆盖段数最多的那条链」的 base —— 那就是主尺寸线。
      这样同一面墙在结果里只出现一条链，不会一条墙出两个 base。
    """
    if len(chains) <= 1:
        return chains
    # 按 (frame, axis, layer) 分桶，桶内才可能缝合
    buckets = {}
    for c in chains:
        buckets.setdefault((c.frame, c.axis, c.layer), []).append(c)

    out = []
    for cs in buckets.values():
        # 主链：区间最长者
        cs = sorted(cs, key=lambda c: -(max(s.end for s in c.segments)
                                       - min(s.start for s in c.segments)))
        merged = [cs[0]]
        for c in cs[1:]:
            placed = False
            for m in merged:
                m_lo = min(s.start for s in m.segments)
                m_hi = max(s.end for s in m.segments)
                c_lo = min(s.start for s in c.segments)
                c_hi = max(s.end for s in c.segments)
                # ★ 必须**首尾相接**（允许 gap ≤ max_gap），不能只是区间交叠：
                #   不同视图（地柜 / 吊柜 / 侧剖）的标注在 x 上本来就大量重叠，
                #   只判「交叠」会把整张图缝成一条（实测 span 139422mm）。
                gap_c = c_lo - m_hi          # c 在 m 右侧的空档
                gap_m = m_lo - c_hi          # m 在 c 右侧的空档
                if -max_gap <= gap_c <= max_gap and -max_gap <= gap_m <= max_gap:
                    m.segments.extend(c.segments)
                    m.segments.sort(key=lambda s: (s.start, s.end))
                    m.totals.extend(c.totals)
                    placed = True
                    break
            if not placed:
                merged.append(c)
        out.extend(merged)
    return out


def _attach_totals(chains, dims, max_gap):
    """把「整体标注」归位到它所描述的那段墙。

    典型场景（实测亚振 A 立面地柜）：图纸把「18 + 400 + 18」标成一条整体
    436（AutoCAD 放在另一根尺寸线 base 12207），而它左右相邻的 18 / 534 /
    814 / … 在 base 12556。粗分组后 436 自成一条链。若不归位，436 会被当成
    一个柜宽段 —— BOM 里凭空多一个 436 的柜。

    归位判据：
      1. 候选链**段数 = 2** 且**首段是板厚**（整体标注的典型形态：18 + 400）；
      2. 目标链**段数 ≥ 3**（有足够多的细分段，候选才有可能是它的「合并视角」）；
      3. 投影区间端点**精确吻合**目标链的某一端（|Δ| ≤ 1mm）；
      4. 候选值 > 目标链相接端那一小段的和（整体量必然大于内部段）。

    ★ 历史踩坑（都写在这里，改判据前先读）：
      · 只判「端点吻合」→ 566 / 1699 这类**单段真实体量**被误吞，命中数 7→6。
      · 只判「值接近」→ 436 紧邻的是 18 板厚段（436 ≠ 18），值校验把正确
        归位判成失败。故值只作辅助（条件 4），不作主判据。
      · 漏掉「第二段是柜宽量级」→ 「18 + 1699」被当成整体标注吞掉，C 立面
        地柜凭空少一个柜（命中数 6）。
      · **漏掉条件 2（目标链段数 ≥ 3）**→ 「18 + 566」这种「板厚 + 一个柜」
        的正常两段链，会被误当成整体标注吞掉，导致该柜消失。
        真正的整体标注是「把目标链的多段合并成一个数」，目标链必须够长。
    """
    if len(chains) <= 1:
        return chains

    p = _params()
    cands = []
    for c in chains:
        if len(c.segments) != 2:
            continue
        v0, v1 = c.segments[0].value, c.segments[1].value
        # 条件 1：两段且首段是板厚
        if classify_value(v0, p) != K_THICK:
            continue
        # 第二段必须是柜宽量级（排除「板厚 + 收口」这类）
        if classify_value(v1, p) != K_BODY:
            continue
        cands.append(c)
    if not cands:
        return chains

    keep = [c for c in chains if c not in cands]
    for cand in cands:
        c_lo = min(s.start for s in cand.segments)
        c_hi = max(s.end for s in cand.segments)
        c_val = sum(s.value for s in cand.segments)
        best = None
        best_gap = None
        for k in keep:
            # 条件 2：目标链至少 3 段，才有「合并视角」可言
            if len(k.segments) < 3:
                continue
            k_lo = min(s.start for s in k.segments)
            k_hi = max(s.end for s in k.segments)
            # 条件 3：端点精确吻合
            g = min(abs(c_hi - k_lo), abs(k_hi - c_lo))
            if g > 1.0:
                continue
            # 条件 4：候选值必须大于目标链相接端那一小段的和
            touch = [s for s in k.segments
                     if abs(s.end - c_hi) <= max_gap or abs(s.start - c_lo) <= max_gap]
            inner = sum(s.value for s in touch)
            if touch and c_val <= inner + 0.6:
                continue
            if best_gap is None or g < best_gap:
                best = k
                best_gap = g
        if best is not None:
            best.totals.append(round(c_val, 2))
            best.issues.append(
                "含整体标注 %.1f（图纸把多段合并标注；链内按分段口径缺该体量，"
                "实际柜宽需设计师拆分确认）" % c_val)
        else:
            keep.append(cand)     # 归位不了就保留（可能是真的独立体量）
    return keep


def _dominant_base(segments, dims):
    """取链内出现次数最多的尺寸线坐标作为 base。

    同一条链可能被 AutoCAD 分到两根尺寸线（相差 0.03mm），主尺寸线 = 覆盖
    段数最多的那条。段到 base 的映射靠 dim_index 回查原始 dim。
    """
    cnt = {}
    for s in segments:
        if s.dim_index < 0 or s.dim_index >= len(dims):
            continue
        d = dims[s.dim_index]
        dp = d.get("defpoint")
        if not dp:
            continue
        try:
            b = float(dp[1]) if abs(s.end - s.start) > 0 else float(dp[0])
        except (IndexError, TypeError, ValueError):
            continue
        # 水平链的 base 是 y，垂直链是 x：用区间方向判断
        axis = "h" if abs(s.end - s.start) and _is_horizontal(d) else "v"
        b = float(dp[1]) if axis == "h" else float(dp[0])
        cnt[round(b, 2)] = cnt.get(round(b, 2), 0) + 1
    if not cnt:
        segs = segments
        return (min(s.start for s in segs) + max(s.end for s in segs)) / 2.0
    return max(cnt.items(), key=lambda kv: kv[1])[0]


def _is_horizontal(dim):
    """标注是否水平（用于取 defpoint 的 y 还是 x）。"""
    p2, p3 = dim.get("defpoint2"), dim.get("defpoint3")
    if not (p2 and p3):
        return True
    try:
        return abs(float(p2[0]) - float(p3[0])) >= abs(float(p2[1]) - float(p3[1]))
    except (IndexError, TypeError, ValueError):
        return True



def _dedupe_overlap(segs):
    """剔除区间几乎完全重合的重复标注（保留先出现的）。"""
    out = []
    for s in segs:
        dup = False
        for o in out:
            if abs(s.start - o.start) <= 1.0 and abs(s.end - o.end) <= 1.0:
                dup = True
                break
        if not dup:
            out.append(s)
    return out


def _split_by_gap(segs, max_gap):
    """按区间连通性把一组标注切成若干独立链。

    ★ 这是「两段墙共用一条尺寸线」与「漏标一块板」的分水岭。
      做法不是「看相邻段的间隙」，而是**看区间的连通性**：
      把区间按重叠/相接关系做连通分量，落在不同分量里的就是互不相干的体量。
      为什么不能只看间隙：同一条墙上的标注可能被 AutoCAD 分到**两根尺寸线**
      （实测 base 12556.11 与 12556.14 相差 0.03mm，视觉上是同一根），
      此时两段之间的「间隙」是个大数，但它们其实是同一面墙，必须缝合；
      而 817 图框 base 8656 的链与 base 8662 的链区间分离，是真的两段墙，
      必须拆开。区间连通性 + 间隙上限二者结合，才能同时满足这两条。

      gap ≤ max_gap → 连通（可能是漏标的板厚，交给 repair 判）
      gap > max_gap → 断开（不同柜 / 不同墙段，绝不能补板）
    """
    if not segs:
        return []
    # 按起点排序后做区间合并：维护当前连通块的 [lo, hi]
    parts, cur, cur_lo, cur_hi = [], [], None, None
    for s in sorted(segs, key=lambda x: (x.start, x.end)):
        if cur and (s.start - cur_hi) > max_gap:
            parts.append(cur)
            cur, cur_lo, cur_hi = [], None, None
        cur.append(s)
        if cur_lo is None:
            cur_lo, cur_hi = s.start, s.end
        else:
            cur_lo = min(cur_lo, s.start)
            cur_hi = max(cur_hi, s.end)
    if cur:
        parts.append(cur)
    return parts


def _stitch(parts, max_gap):
    """把因「同墙多根尺寸线」而被拆开的链重新缝合。

    判据：两条链的区间**首尾相接或交叠**（gap ≤ max_gap），且方向、layer 一致。
    实测亚振 A 立面：base 12556.11 段（x 105174~106208）与 base 12556.14 段
    （x 102911~105174）区间正好衔接，是同一面墙被拆成两组，必须缝合。

    ★ 缝合后 base 取「被缝合进来的最大区间链」的 base（即主链），
      避免同一条墙在结果里出现两条链。
    """
    if len(parts) <= 1:
        return parts
    # 按区间总长降序，主链（最长）优先，其它链往主链上贴
    parts = sorted(parts, key=lambda p: (-(max(s.end for s in p) - min(s.start for s in p)),
                                         min(s.start for s in p)))
    merged = [list(parts[0])]
    for part in parts[1:]:
        placed = False
        for m in merged:
            m_lo = min(s.start for s in m)
            m_hi = max(s.end for s in m)
            p_lo = min(s.start for s in part)
            p_hi = max(s.end for s in part)
            if (p_lo - m_hi) <= max_gap and (m_lo - p_hi) <= max_gap:
                m.extend(part)
                placed = True
                break
        if not placed:
            merged.append(list(part))
    return [sorted(m, key=lambda s: (s.start, s.end)) for m in merged]



# ============================ ③ 语义分类 ============================
def classify_value(v, p=None):
    """单值 → 语义标签。纯函数，便于单测与复用。

    顺序有意为之：板厚判据先走（18 也落在别的区间边缘）；
    seam_max(3.2) 与 trim(40~60) 与 18 无重叠，冲突面很小。
    """
    p = p or _params()
    if abs(v - p["chain_thickness_mm"]) <= p["thickness_tol"]:
        return K_THICK
    if v <= p["seam_max_mm"]:
        return K_SEAM
    if p["trim_min_mm"] <= v <= p["trim_max_mm"]:
        return K_TRIM
    if p["body_min_mm"] <= v <= p["body_max_mm"]:
        return K_BODY
    return K_OTHER


def classify_segments(chain, p=None):
    """就地给链内分段打标签，并把「超单柜上限的整体连柜」显式标出来。"""
    p = p or _params()
    for s in chain.segments:
        s.kind = classify_value(s.value, p)

    # 整体连柜：某值远超 body_max（如亚振 1699 连柜会被 1400 上限吃掉）。
    # 不静默丢弃 —— 改判 body 并在 issues 点名，让上层显式处理（拆门 / 分仓）。
    for s in chain.segments:
        if s.kind == K_OTHER and s.value > p["body_max_mm"] > 0:
            s.kind = K_BODY
            chain.issues.append(
                "整体连柜 %.1f 超单柜上限 %.0f（按连柜处理，需确认门数与分仓）"
                % (s.value, p["body_max_mm"]))
    return chain


# ============================ ④ 缺段修复 ============================
def repair_chain(chain, p=None):
    """按相邻段几何间隙，确定性补回漏标的板厚段。就地修改 chain。

    判据：gap ≈ k×板厚 且 k ≤ max_repair_k。只有这一条。
      满足 → 在 gap 区间内补 k 段板厚（synthesized=True，区间取真实几何空档）；
      不满足 → 原样留着，把疑点写进 issues（绝不抹平）。

    为什么不用「跨度 − 分段合计」：见模块头注释，会把「两柜共用尺寸线」
    误判成漏标 41×18，凭空造板。
    """
    p = p or _params()
    t = p["chain_thickness_mm"]
    if not chain.segments:
        return []

    fixed = []
    segs = chain.segments
    i = 0
    while i < len(segs) - 1:
        a, b = segs[i], segs[i + 1]
        gap = round(b.start - a.end, 2)
        if abs(gap) <= p["thickness_tol"]:
            i += 1
            continue                                   # 严丝合缝，正常
        if gap < -p["thickness_tol"]:
            chain.issues.append(
                "第 %d/%d 段区间重叠 %.2fmm（标注冗余或放样误差，未处理）"
                % (i + 1, i + 2, -gap))
            i += 1
            continue
        k = round(gap / t)
        if k >= 1 and k <= p["max_repair_k"] and abs(k * t - gap) <= p["thickness_tol"]:
            ins = []
            for j in range(k):
                s0 = a.end + j * t
                ins.append(ChainSegment(value=t, start=s0, end=s0 + t,
                                        kind=K_THICK, synthesized=True))
            segs[i + 1:i + 1] = ins
            fixed.append("第 %d/%d 段之间漏标 %.2fmm，补 %d×%g 板厚" % (i + 1, i + 2, gap, k, t))
            i += 1 + k
        else:
            chain.issues.append(
                "第 %d/%d 段间隙 %.2fmm 不符合「k×%g板厚」(k≤%d)，拒绝修复"
                % (i + 1, i + 2, gap, t, p["max_repair_k"]))
            i += 1

    # 修完再核一次：仍有残差就明说，别让人以为已经闭合
    resid = round(chain.span - chain.total, 2)
    if abs(resid) > 0.6 and fixed:
        chain.issues.append("修复后仍有残差 %.2fmm（放样误差或另有遗漏）" % resid)
    chain.repaired.extend(fixed)
    return fixed


# ============================ 便捷入口 ============================
def analyze(dims, frames=None, repair=True):
    """一站式：聚类 → 分类 → 修复。返回 (chains, stats)。

    stats 直接可打印，方便诊断；也用作回归测试的断言面。
    """
    p = _params()
    chains, skipped = cluster_chains(dims, frames=frames)
    n_fixed = 0
    for ch in chains:
        classify_segments(ch, p)
        if repair and repair_chain(ch, p):
            n_fixed += 1
    stats = {
        "chains": len(chains),
        "closed": sum(1 for c in chains if c.closed),
        "repaired": n_fixed,
        "with_bodies": sum(1 for c in chains if c.bodies()),
        "bodies_total": sum(len(c.bodies()) for c in chains),
        "issues": sum(len(c.issues) for c in chains),
        "skipped": dict(skipped),
    }
    return chains, stats


def chains_of_frame(chains, frame_name):
    """取指定图框的链（上层按图框出 BOM 时用）。"""
    return [c for c in chains if c.frame == frame_name]


def main_walls(chains, min_bodies=1):
    """挑出「可当墙段用」的链：至少 min_bodies 个柜宽段，且闭合。

    这是从 540 条原始链里筛出真正墙段的唯一可靠口径 ——
    不闭合的链（缺口无法解释）不能拿来定柜宽，只能进 issues。
    """
    return [c for c in chains if c.closed and len(c.bodies()) >= min_bodies]


if __name__ == "__main__":          # 手工跑：python -m business_logic.biz_dim_chain
    import json
    import sys
    if len(sys.argv) > 1:
        with open(sys.argv[1], encoding="utf-8") as f:
            _dims = json.load(f)
        _chains, _stats = analyze(_dims)
        print(json.dumps(_stats, ensure_ascii=False, indent=2))
        for _c in main_walls(_chains):
            print("%-8s %s base=%8.1f span=%7.1f  %s"
                  % (_c.frame, _c.axis, _c.base, _c.span, _c.text()))
