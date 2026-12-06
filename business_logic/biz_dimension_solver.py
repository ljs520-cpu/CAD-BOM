# -*- coding: utf-8 -*-
"""biz_dimension_solver —— 尺寸链约束求解器（优化方案 A）。

把「尺寸等式互检」从手写等式升级为**约束图 + 加权最小二乘**：
  · 节点 = 跨度（Span）；边 = 等式 / 求和约束（DimConstraint）。
  · 标注值（明确标注）作为硬约束，高权重；像素测量换算的先验低权重，仅补无标注跨度。
  · 容差用「绝对值 + 相对值」取大者（dim_tolerance），避免 18.5 因四舍五入被误判冲突。
  · 输出每跨度校准值 + 每条约束残差 + 冲突清单 + 置信度 + unresolved_clues，
    与「线索保全率」思想一致：质量看冲突而非「解出来几个数」。

仅依赖 numpy（项目已装 2.5.3）；numpy 缺失时退化为基础解析解（eq 直赋、sum 单未知求解），
其余标 unresolved_clues，不影响主流程。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .biz_drawing_ir import DIM_TOL_REL


def _dim_params():
    """尺寸链规则里的求解容差：绝对/相对容差 + 无约束时的置信度。"""
    from business_logic.bom_rules import get_rules as _get_rules
    cfg = _get_rules("dim_chain_rules") or {}

    def _f(key, default):
        try:
            return float(cfg.get(key, default))
        except (TypeError, ValueError):
            return float(default)

    return (_f("base_tol_mm", 1.0), _f("tol_rel", DIM_TOL_REL),
            _f("low_confidence_threshold", 0.5))


@dataclass
class DimSolveResult:
    lengths: dict                       # span_id -> 校准长度(mm)
    residuals: list = field(default_factory=list)     # [{constraint, type, value, est, resid, tol, ok}]
    conflicts: list = field(default_factory=list)     # 残差超容差的约束
    ok: bool = True
    confidence: float = 1.0
    unresolved_clues: list = field(default_factory=list)


def solve_dimension_chain(spans, constraints, tol_abs=None, tol_rel=None):
    """求解尺寸链。

    spans: List[Span]；constraints: List[DimConstraint]。
    返回 DimSolveResult。
    """
    cfg_abs, cfg_rel, cfg_low = _dim_params()
    if tol_abs is None:
        tol_abs = cfg_abs
    if tol_rel is None:
        tol_rel = cfg_rel
    ids = [s.id for s in spans]
    idx = {sid: i for i, sid in enumerate(ids)}
    n = len(ids)

    # 先验字典
    prior = {}
    for s in spans:
        if s.prior_mm is not None and s.prior_w and s.prior_w > 0:
            prior[s.id] = (float(s.prior_mm), float(s.prior_w))

    # 构造 (A, b, w) 行
    A_rows, b_vec, w_vec = [], [], []
    for s in spans:
        if s.id in prior:
            A_rows.append(_onehot(n, idx[s.id]))
            b_vec.append(prior[s.id][0])
            w_vec.append(prior[s.id][1])
    for c in constraints:
        if c.type == "eq":
            if len(c.spans) != 1 or c.spans[0] not in idx:
                continue
            A_rows.append(_onehot(n, idx[c.spans[0]]))
            b_vec.append(float(c.value))
            w_vec.append(float(c.weight))
        elif c.type == "sum":
            row = [0.0] * n
            ok = True
            for sid in c.spans:
                if sid not in idx:
                    ok = False
                    break
                row[idx[sid]] = 1.0
            if not ok:
                continue
            A_rows.append(row)
            b_vec.append(float(c.value))
            w_vec.append(float(c.weight))

    try:
        import numpy as np
        HAVE_NP = True
    except Exception:                                            # noqa: BLE001
        HAVE_NP = False

    lengths = {sid: (prior[sid][0] if sid in prior else None) for sid in ids}

    if HAVE_NP and A_rows:
        A = np.array(A_rows, dtype=float)
        b = np.array(b_vec, dtype=float)
        w = np.array(w_vec, dtype=float)
        sw = np.sqrt(w)
        x, *_ = np.linalg.lstsq(sw[:, None] * A, sw * b, rcond=None)
        for i, sid in enumerate(ids):
            lengths[sid] = float(x[i])
    else:
        # 退化路径：eq 直赋；sum 仅当恰好一个未知时求解
        for c in constraints:
            if c.type == "eq" and c.spans[0] in lengths:
                lengths[c.spans[0]] = float(c.value)
        for c in constraints:
            if c.type == "sum":
                knowns, unknown = 0.0, None
                for sid in c.spans:
                    if lengths.get(sid) is not None:
                        knowns += lengths[sid]
                    elif unknown is None:
                        unknown = sid
                    else:
                        unknown = "__ambiguous__"
                if unknown not in (None, "__ambiguous__"):
                    lengths[unknown] = float(c.value) - knowns

    # 残差与冲突
    residuals, conflicts, unresolved = [], [], []
    for c in constraints:
        est = None
        if c.type == "eq":
            if c.spans[0] in lengths and lengths[c.spans[0]] is not None:
                est = lengths[c.spans[0]]
        elif c.type == "sum":
            try:
                est = sum(lengths[s] for s in c.spans)
            except (TypeError, KeyError):
                est = None
        if est is None:
            unresolved.append("未解出约束: %s %s = %s" % (c.type, c.spans, c.value))
            continue
        resid = est - float(c.value)
        tol = max(tol_abs, tol_rel * abs(float(c.value)))
        ok = abs(resid) <= tol
        residuals.append({"type": c.type, "spans": c.spans, "value": c.value,
                          "est": round(est, 3), "resid": round(resid, 3),
                          "tol": round(tol, 3), "ok": ok})
        if not ok:
            conflicts.append({"type": c.type, "spans": c.spans, "value": c.value,
                              "est": round(est, 3), "resid": round(resid, 3),
                              "tol": round(tol, 3)})

    # 未参与任何约束且无先验的跨度 → 标 unresolved
    touched = set()
    for c in constraints:
        touched.update(c.spans)
    for sid in ids:
        if sid not in touched and sid not in prior:
            unresolved.append("跨度无约束无先验，无法标定: %s" % sid)

    # 置信度：无约束 → 低置信度阈值（未验证）；否则按最大残差相对容差收敛
    if not constraints:
        confidence = cfg_low
    else:
        max_resid = max((abs(r["resid"]) for r in residuals), default=0.0)
        vals = [abs(c.value) for c in constraints] or [1.0]
        norm = max(tol_abs, tol_rel * (sum(vals) / len(vals)))
        confidence = round(max(0.0, 1.0 - max_resid / norm), 3)

    return DimSolveResult(
        lengths=lengths,
        residuals=residuals,
        conflicts=conflicts,
        ok=(len(conflicts) == 0),
        confidence=confidence,
        unresolved_clues=unresolved,
    )


def _onehot(n, i):
    row = [0.0] * n
    row[i] = 1.0
    return row
