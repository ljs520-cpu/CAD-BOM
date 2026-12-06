# -*- coding: utf-8 -*-
"""common/drawing_units —— 图纸【坐标单位】检测唯一事实源（2026-11-09）。

与 common/units.py 的分工
------------------------
· common/units.py 解决「计量单位属于什么量纲」（kg/m/m²、张/根/盒…），
  服务于用量/采购/换算。
· 本模块解决「这张图纸的原始坐标 1 单位 = 多少毫米」，服务于几何量测。
  纯轮廓家具图没有明细栏，全靠坐标量尺寸，一旦坐标单位认错（米/厘米/英寸
  当成毫米），所有尺寸与报价整体差 10 / 1000 / 25.4 倍，且是静默大错。

旧实现的三个缺陷（本次修复）
--------------------------
1. ezdxf 主路径默认「原生坐标恒为 mm」，既不读 $INSUNITS 也不做量级推断，
   非 mm 图纸静默错，且 <1mm 的异常量级根本不检查。
2. 可疑只标记、不修正，也不区分「声明与画法冲突」。
3. PDF calibrate_scale 取多个标注因子的**最大值**，单个离群标注即可把比例拉偏。

检测口径（多证据融合，不允许只信单一信号）
----------------------------------------
证据①  $INSUNITS 声明（DXF 头部；DWG 转 DXF 后同样可读）
证据②  整体外廓坐标量级（家具真实外廓合理区间 5mm~50000mm，典型 200~8000mm）
证据③  图面文本单位线索（mm/cm/m/inch…）
裁决：
· 声明有效且其换算结果落在合理区间 → 用声明；
· 声明与量级冲突（声明换算后出界）→ 以量级为准并标 suspicious，不盲信声明；
· 无声明 → 量级推断；多个量级候选都成立（固有歧义，如原始外廓 240 可能是
  240mm 小件或 240cm 柜）→ 按家具行业铁律默认 mm，但标 suspicious 让人工确认；
· 最终换算结果仍出界 → suspicious=True，绝不静默计价。
"""
from __future__ import annotations

import math
import statistics

# --------------------------------------------------------------------------
# $INSUNITS 代码 → 1 单位 = ? 毫米（与 AutoCAD/FreeCAD importDXF 同一张表）
# 仅家具图纸可能出现的长度单位；未列出的天文/微观单位按未指定处理。
# --------------------------------------------------------------------------
INSUNITS_CODE_TO_MM = {
    0: 1.0,            # 未指定 → 按 mm
    1: 25.4,           # inch
    2: 304.8,          # foot
    3: 1_609_344.0,    # mile
    4: 1.0,            # mm
    5: 10.0,           # cm
    6: 1000.0,         # m
    7: 1_000_000.0,    # km
    8: 25.4 / 1000.0,  # microinch
    9: 25.4 / 1000.0,  # mil
    10: 914.4,         # yard
    13: 0.001,         # micrometer
    14: 100.0,         # decimeter
    15: 10_000.0,      # decameter
    16: 100_000.0,     # hectometer
}

# 候选坐标单位（量级推断只在家具图纸现实可遇到的四种里做）
CANDIDATE_UNITS = (
    ("mm", 1.0),
    ("cm", 10.0),
    ("m", 1000.0),
    ("inch", 25.4),
)

# 家具真实整体外廓的合理区间（mm）与典型区间
MIN_REAL_MM = 5.0
MAX_REAL_MM = 50_000.0
TYPICAL_MIN_MM = 200.0
TYPICAL_MAX_MM = 8_000.0
MIDDLE_MIN_MM = 50.0
MIDDLE_MAX_MM = 20_000.0

# 行业铁律先验：同分/歧义时 mm 优先
_MM_PRIOR_BONUS = 0.3
# 声明/文本证据一致的加分
_EVIDENCE_BONUS = 2.0


def insunits_to_mm(code):
    """$INSUNITS 代码 → mm/单位；未知/未指定返回 (1.0, False)。

    返回 (factor, declared)：declared=True 表示这是一条真实声明（非 0/None）。
    """
    try:
        c = int(code)
    except (TypeError, ValueError):
        return 1.0, False
    if c == 0:
        return 1.0, False
    return INSUNITS_CODE_TO_MM.get(c, 1.0), True


def parse_text_unit_hint(text):
    """从文本线索归一到 (label, factor)；识别不了返回 None。

    支持 mm/毫米、cm/厘米、m/米、inch/in/英寸/″。
    注意单字符 'm' 用边界匹配，避免吞掉 mm/cm。
    """
    if not text:
        return None
    s = str(text).strip().lower()
    if s in ("mm", "毫米"):
        return ("mm", 1.0)
    if s in ("cm", "厘米"):
        return ("cm", 10.0)
    if s in ("m", "米"):
        return ("m", 1000.0)
    if s in ("inch", "in", "英寸", "″", '"'):
        return ("inch", 25.4)
    return None


def _magnitude_score(converted_mm):
    """整体外廓换算到 mm 后的典型度评分；出界返回 0。"""
    if converted_mm < MIN_REAL_MM or converted_mm > MAX_REAL_MM:
        return 0.0
    if TYPICAL_MIN_MM <= converted_mm <= TYPICAL_MAX_MM:
        return 3.0
    if MIDDLE_MIN_MM <= converted_mm < TYPICAL_MIN_MM or \
       TYPICAL_MAX_MM < converted_mm <= MIDDLE_MAX_MM:
        return 2.0
    return 1.0


def magnitude_candidates(max_dim, declared_factor=None, text_factor=None):
    """对每个候选坐标单位打分，按总分降序返回。

    每条：{label, factor, converted_mm, magnitude_score, evidence_bonus,
           score, plausible}
      magnitude_score 纯量级典型度（0~3，出界=0）——只反映坐标画法事实；
      evidence_bonus  声明/文本命中的加分（外部证据，与量级事实分开）；
      score          总分 = 纯量级分 + mm 先验 + 证据分。
    """
    out = []
    try:
        d = float(max_dim)
    except (TypeError, ValueError):
        d = 0.0
    if not math.isfinite(d) or d <= 0:
        return out
    for label, factor in CANDIDATE_UNITS:
        converted = d * factor
        mag = _magnitude_score(converted)
        bonus = 0.0
        if label == "mm":
            bonus += _MM_PRIOR_BONUS
        if declared_factor is not None and factor == float(declared_factor):
            bonus += _EVIDENCE_BONUS
        if text_factor is not None and factor == float(text_factor):
            bonus += _EVIDENCE_BONUS
        out.append({"label": label, "factor": factor,
                    "converted_mm": round(converted, 3),
                    "magnitude_score": mag, "evidence_bonus": round(bonus, 3),
                    "score": round(mag + bonus, 3), "plausible": mag > 0})
    out.sort(key=lambda r: r["score"], reverse=True)
    return out


def resolve_drawing_unit(insunits=0, max_dim=None, text_hint=None):
    """融合三类证据，裁决图纸坐标单位。

    参数
    ----
    insunits   DXF $INSUNITS 代码（0/None=未指定）
    max_dim    原始坐标整体外廓最大尺寸（x/y 方向取大）
    text_hint  图面文本单位原始写法（可选）

    返回 dict（结构与旧 units 字段兼容并扩展）
    ----
    {mm_per_unit, policy, suspicious, source_insunits,
     declared_mm_per_unit, text_hint, converted_max_mm,
     candidates, reasons[]}
    """
    declared_factor, declared = insunits_to_mm(insunits)
    text = parse_text_unit_hint(text_hint)
    text_factor = text[1] if text else None

    candidates = magnitude_candidates(
        max_dim,
        declared_factor=declared_factor if declared else None,
        text_factor=text_factor)
    plausible = [c for c in candidates if c["plausible"]]
    reasons = []

    # 量级事实：按【纯量级分】排序（同分 mm 先验优先），与声明/文本证据分开
    mag_ranked = sorted(
        candidates,
        key=lambda c: (c["magnitude_score"],
                       _MM_PRIOR_BONUS if c["label"] == "mm" else 0.0),
        reverse=True)
    top_mag = mag_ranked[0] if mag_ranked else None
    top_score = top_mag["magnitude_score"] if top_mag else 0
    # 纯量级分并列最高的合理候选 ≥2 → 固有量级歧义
    tied = [c for c in mag_ranked
            if c["plausible"] and c["magnitude_score"] == top_score]
    ambiguous = len(tied) >= 2

    factor = 1.0
    policy = "native_mm_default"
    decl_conflict = False

    if declared and not _finite_pos(max_dim):
        # 空图/只有文字时没有尺寸候选，仍保留声明；不能下标访问不存在的候选。
        factor = declared_factor
        policy = "declared_insunits"
        reasons.append("INSUNITS 有明确声明，但无有效几何外廓；尚未进行量级核对")
    elif declared:
        decl_cand = next(
            (c for c in candidates if c["factor"] == declared_factor), None)
        decl_mag = decl_cand["magnitude_score"] if decl_cand else 0
        if decl_mag < top_score:
            # 声明换算出界（0）或量级典型度明显低于最优 → 声明与画法冲突，以量级为准
            decl_conflict = True
            factor = top_mag["factor"] if top_mag else 1.0
            policy = "magnitude_override_declared"
            _dc = (float(max_dim) * declared_factor) if _finite_pos(max_dim) else None
            reasons.append("INSUNITS 声明换算后外廓 %s 的量级典型度不足，"
                           "与坐标画法冲突，改按量级推断为 %s" % (
                               ("%.1fmm" % _dc) if _dc is not None else "未知",
                               top_mag["label"] if top_mag else "mm"))
        else:
            # 声明候选就是量级最优（即使有并列，显式声明也能消解歧义）→ 采用声明
            factor = declared_factor
            policy = "declared_insunits"
            reasons.append("INSUNITS 声明（%s）与坐标量级一致，采用声明，换算后外廓 %.1fmm"
                           % (decl_cand["label"] if decl_cand else str(insunits),
                              float(max_dim) * declared_factor))
    elif top_mag is not None and plausible:
        if ambiguous:
            # 无声明的固有歧义：行业铁律默认 mm，交人工确认
            mm_cand = next((c for c in tied if c["label"] == "mm"), None)
            factor = mm_cand["factor"] if mm_cand else top_mag["factor"]
            policy = "magnitude_ambiguous_default_mm"
            reasons.append("无声明且坐标量级存在多个合理解（%s），按行业铁律默认 mm，"
                           "需人工确认" % "、".join(c["label"] for c in tied))
        else:
            factor = top_mag["factor"]
            policy = "magnitude_inferred"
            reasons.append("无单位声明，按整体外廓量级唯一推断为 %s（×%g）"
                           % (top_mag["label"], top_mag["factor"]))
    else:
        reasons.append("无法获得有效量级，保持 mm 原生坐标")

    # 文本线索佐证/冲突
    if text_factor is not None:
        if float(text_factor) == float(factor):
            reasons.append("文本单位线索与裁决一致（%s）" % text[0])
        else:
            reasons.append("文本单位线索为 %s，与裁决 %g 不一致"
                           % (text[0], factor))

    converted_max = float(max_dim) * factor if _finite_pos(max_dim) else None
    # 有明确声明且被采用时，声明已消解量级歧义、不可疑；只有声明冲突，或无声明的
    # 量级歧义，才需要人工确认
    suspicious = decl_conflict or (ambiguous and not declared)
    if converted_max is not None and not (
            MIN_REAL_MM <= converted_max <= MAX_REAL_MM):
        suspicious = True
        reasons.append("最终外廓 %.1fmm 超出家具合理区间，标记可疑" % converted_max)

    return {
        "mm_per_unit": factor,
        "policy": policy,
        "suspicious": bool(suspicious),
        "source_insunits": int(insunits) if _safe_int(insunits) else 0,
        "declared_mm_per_unit": declared_factor if declared else None,
        "text_hint": text[0] if text else None,
        "converted_max_mm": round(converted_max, 3) if converted_max is not None else None,
        "candidates": candidates,
        "reasons": reasons,
        # 兼容旧字段
        "insunits_mm_per_unit": factor,
        "correction_divisor": (round(factor, 6) if factor != 1.0 else 1.0),
    }


def scale_length(value, factor):
    """线长/坐标按坐标单位因子换算（原始 → mm）。"""
    return value * factor


def scale_area(value, factor):
    """面积按因子平方换算。"""
    return value * factor * factor


def robust_scale_factor(factors):
    """多个标注比例因子的稳健汇总：中位数 + MAD 离群剔除。

    修复旧 calibrate_scale 取最大值的缺陷：单个离群标注不再拉偏整体比例。
    返回 (median, kept)；样本不足返回 (None, [])。
    """
    vals = [float(f) for f in factors if f is not None and math.isfinite(f) and f > 0]
    if not vals:
        return None, []
    if len(vals) == 1:
        return vals[0], vals
    med = statistics.median(vals)
    if len(vals) >= 3:
        mad = statistics.median([abs(v - med) for v in vals])
        if mad > 0:
            kept = [v for v in vals if abs(v - med) <= 3.0 * mad]
            return statistics.median(kept), kept
    return med, vals


def _finite_pos(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return False
    return math.isfinite(x) and x > 0


def _safe_int(v):
    try:
        int(v)
        return True
    except (TypeError, ValueError):
        return False


__all__ = [
    "INSUNITS_CODE_TO_MM",
    "insunits_to_mm",
    "parse_text_unit_hint",
    "magnitude_candidates",
    "resolve_drawing_unit",
    "scale_length",
    "scale_area",
    "robust_scale_factor",
]
