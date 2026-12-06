# -*- coding: utf-8 -*-
"""技能-部件分配：证据打分引擎（P2 · 证据矩阵可配置化 + 多标签置信 + 主动学习）。

设计来源：docs/技能部件分配算法分析.html §4「证据加权投票」/ §5「优化与算法」。

★ 定位（先讲清楚，避免误解）：
  本模块**不改动** `classify_item` 的判定结果。那是已经 511 项回归锁定的优先级
  引擎，它的**条件性优先级**（金属牌号只推翻 panel 泛构件词，不越界推翻产品域词 /
  五金标准件）无法用纯 argmax 打分表达 —— 强行替换会让「304 合页」从 hardware 掉进
  raw metal。所以本模块提供一条**并行、可解释、零回归**的证据链路：

    ① EVIDENCE 证据矩阵：把「每个 token / 牌号 / spec 对各桶的支持度」从散落的
       if/return 抽成**一张可配置、可标定的表**，调参与加品类只改表不改逻辑；
    ② score_item 多标签打分：返回全桶得分分布 + 首选 + 边际 + 绝对置信 + 弃权信号，
       补上「永远给一个自信答案」的缺陷（低置信可转人工复核，而非静默采用）；
    ③ geometry_hint 几何弱信号：消费行上**已有**的几何字段，或从 spec 抽厚度/长宽比
       作弱消歧（前向兼容：将来解析阶段把 bbox/厚度带进 _items 即自动生效）；
    ④ review_candidates 主动学习：挑出**歧义最大**的件排序输出，供人工标注，
       标注积累后即可切多标签分类模型（article §5.4 过渡路径）。

  未来若积累足够标注：EVIDENCE 的支持度可作多标签模型的初始权重 / 伪标签，
  届时可让 classify_item 委托 score_item（接口已对齐，输出含 top/margin/置信）。

权重与支持度对应文章 §4 公式：S(k|x) = Σ_e s(e,k) · w(e) · idf(e) · p_shared(e)
本模块把 idf/p_shared 折进 support 里（关键词专属度用长度近似，与 biz_skills._idf
同思路），保持可解释、可手调。

线程安全：纯函数 + 只读表，无共享可变状态，可并发调用。
"""

import re

from business_logic.biz_skill_dispatch import (
    _KIND_KEYWORDS, _MATERIAL_RULES, _SPEC_RULES, _is_generic_code, _field,
)


# ============ 1. 证据强度矩阵（可配置 · P2 的单一事实来源）============

# 证据类型权重 w(e)（article §4 表）
W_MATERIAL_GRADE = 1.5     # 材质牌号（最硬证据：金属板与板式板 spec 语法完全一致）
W_SPEC = 1.0               # spec 形态（具体形态：5+5 / Ø50*1.5 / M6 / 12mm岩板…）
W_SPEC_PANEL_GENERIC = 0.3 # spec 泛三维（长×宽×厚，几乎啥都匹配）—— 弱信号
W_KEYWORD_SPECIFIC = 0.8   # 具体品类关键词（玻璃/岩板/铰链/海绵…）
W_KEYWORD_GENERIC = 0.4    # 泛构件词（层板/侧板/门板…，只说明「板状件」，弱）
W_MAKE_TYPE = 0.6          # make_type 兜底（外购且无工序）
W_GEOMETRY = 0.5           # 几何弱信号（薄板/厚板、长宽比）

# 支持度 s(e,k)（关键：一条词可同时弱支持多个桶，见 article §4「层板」例）
SUP_MAT_METAL = 0.95       # 金属牌号对 metal
SUP_MAT_CROSS = 0.02       # 金属牌号对其余桶的微弱串扰
SUP_PANEL_GENERIC = 0.55   # 泛构件词对 panel
SUP_PANEL_GENERIC_XMETAL = 0.05   # 泛构件词对 metal 的微弱交叉（层板也可能是金属件）
SUP_KEYWORD = 1.0          # 具体关键词对其所属桶
SUP_MAKE_HARDWARE = 0.6    # 外购无工序 → hardware
SUP_GEOM_SHEET = 0.6       # 薄板（金属/玻璃倾向）
SUP_GEOM_BOARD = 0.6       # 厚板（板式倾向）

# 弃权阈值：绝对置信（首选得分占比）低于它 → 建议人工复核，不静默采用
ABSTAIN_SHARE = 0.55
# 边际阈值：首选与次选得分差过小 → 判别不可靠，建议人工复核
ABSTAIN_MARGIN = 0.20
# 绝对证据量阈值：首选总分低于它（只有泛三维 spec / 几何这类弱信号撑着）→ 弃权。
# 单纯「占比」不够：一个只有泛三维 spec 的垃圾行，首选占比仍是 1.0（别的桶都是 0），
# 但证据量微弱，不该自信。8 以上具体关键词/牌号（≈0.8~1.5）即可过线。
MIN_CONF_MASS = 0.70


def _kinds():
    """全部桶（含 other），保持 dispatch 的顺序。"""
    ks = [k for k, _ in _KIND_KEYWORDS]
    if "other" not in ks:
        ks.append("other")
    return ks


# ============ 2. 几何弱信号 ============

# 从 spec 抽「长×宽×厚」里的厚度（第三个数），单位 mm。
_THIRD_DIM = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:mm)?\s*[xX*×]\s*\d+(?:\.\d+)?\s*(?:mm)?\s*[xX*×]\s*"
    r"(\d+(?:\.\d+)?)\s*(?:mm)?", re.I)
# 显式几何字段（将来解析阶段带 bbox/厚度进来即自动生效）
_TH_KEYS = ("thickness", "thickness_mm", "厚", "厚度", "厚mm")
_LW_KEYS = ("area", "area_m2", "面积")


def geometry_hint(item):
    """从行上抽几何弱信号 → dict（可为空）。

    优先消费**显式几何字段**（thickness/厚度/area…，前向兼容解析阶段下传）；
    没有则退回从 spec 的「长×宽×厚」抽厚度。返回 {thickness, aspect, kind_hint}，
    kind_hint ∈ {"sheet","board",""}：薄片(sheet) 倾向金属/玻璃，厚板(board) 倾向板式。
    """
    out = {"thickness": None, "aspect": None, "kind_hint": ""}
    # 显式厚度
    for k in _TH_KEYS:
        v = _field(item, k)
        if v:
            m = re.search(r"\d+(?:\.\d+)?", str(v))
            if m:
                out["thickness"] = float(m.group(0))
                break
    # spec 抽厚度（仅当没有显式厚度）
    if out["thickness"] is None:
        spec = _field(item, "spec", "spec_note", "规格", "尺寸")
        if spec:
            m = _THIRD_DIM.search(str(spec))
            if m:
                out["thickness"] = float(m.group(2))
    th = out["thickness"]
    if th is not None:
        if th <= 3.0:
            out["kind_hint"] = "sheet"
        elif th >= 15.0:
            out["kind_hint"] = "board"
    return out


# ============ 3. 多标签证据打分 ============

def score_item(item):
    """对单个候选件做多标签证据加权 → 打分字典。

    返回 {scores:{kind:float}, evidence:[str], top:kind, margin:float,
           abs_share:float, abstain:bool, geometry:dict}。
    · scores：各桶总分（全桶，非只取一个标签）
    · top：首选桶（与 classify_item 的判定方向一致，但这里是「打分视角」）
    · margin：首选 - 次选（判别是否可靠）
    · abs_share：首选得分 / 总分（绝对置信，回答「像不像」而非「比谁高」）
    · abstain：低置信/低边际 → 建议人工复核
    """
    scores = {k: 0.0 for k in _kinds()}
    ev = []

    name = _field(item, "name", "名称")
    mat = _field(item, "material", "material_name", "材质", "材料")
    spec = _field(item, "spec", "spec_note", "规格", "尺寸")
    blob = " ".join(x for x in (name, mat) if x)

    # ① 材质牌号（最硬证据）
    if mat:
        for kind, rx in _MATERIAL_RULES:
            if rx.match(str(mat).strip()):
                scores[kind] = scores.get(kind, 0.0) + SUP_MAT_METAL * W_MATERIAL_GRADE
                ev.append("材质牌号「%s」→ %s(%.2f)" % (str(mat).strip(), kind,
                                                      SUP_MAT_METAL * W_MATERIAL_GRADE))
                for k in scores:
                    if k != kind:
                        scores[k] += SUP_MAT_CROSS * W_MATERIAL_GRADE
                break

    # ② 关键词（具体 vs 泛构件，泛构件弱支持 panel + 微交叉 metal）
    for kind, kws in _KIND_KEYWORDS:
        for w in kws:
            if w and w in blob:
                if _is_generic_code(w) and kind == "panel":
                    scores["panel"] = scores.get("panel", 0.0) + \
                        SUP_PANEL_GENERIC * W_KEYWORD_GENERIC
                    scores["metal"] = scores.get("metal", 0.0) + \
                        SUP_PANEL_GENERIC_XMETAL * W_KEYWORD_GENERIC
                    ev.append("泛构件词「%s」弱支持 panel(%.2f)"
                              % (w, SUP_PANEL_GENERIC * W_KEYWORD_GENERIC))
                else:
                    scores[kind] = scores.get(kind, 0.0) + \
                        SUP_KEYWORD * W_KEYWORD_SPECIFIC
                    ev.append("关键词「%s」→ %s(%.2f)" % (w, kind,
                                                         SUP_KEYWORD * W_KEYWORD_SPECIFIC))
                break   # 每桶取首个命中词（与 dispatch 一致，避免刷词累积）

    # ③ spec 形态（泛三维「长×宽×厚」是弱信号：它几乎啥都匹配，不能当强判据）
    if spec:
        for kind, rx in _SPEC_RULES:
            if rx.search(spec):
                w = W_SPEC_PANEL_GENERIC if kind == "panel" else W_SPEC
                scores[kind] = scores.get(kind, 0.0) + w
                ev.append("spec 形态 → %s(%.2f)" % (kind, w))
                break

    # ④ make_type 兜底
    mk = _field(item, "make_type", "自制/外购")
    if mk == "外购" and not _field(item, "processes", "procs", "工序"):
        scores["hardware"] = scores.get("hardware", 0.0) + \
            SUP_MAKE_HARDWARE * W_MAKE_TYPE
        ev.append("外购无工序 → hardware(%.2f)" % (SUP_MAKE_HARDWARE * W_MAKE_TYPE))

    # ⑤ 几何弱信号
    g = geometry_hint(item)
    if g["kind_hint"] == "sheet":
        scores["metal"] = scores.get("metal", 0.0) + SUP_GEOM_SHEET * W_GEOMETRY
        scores["glass"] = scores.get("glass", 0.0) + SUP_GEOM_SHEET * W_GEOMETRY
        ev.append("薄片(厚%.1f) → metal/glass 弱信号" % g["thickness"])
    elif g["kind_hint"] == "board":
        scores["panel"] = scores.get("panel", 0.0) + SUP_GEOM_BOARD * W_GEOMETRY
        ev.append("厚板(厚%.1f) → panel 弱信号" % g["thickness"])

    # 汇总
    total = sum(scores.values())
    if total <= 0:
        return {"scores": scores, "evidence": ev, "top": "other", "margin": 0.0,
                "abs_share": 0.0, "abstain": True, "geometry": g}
    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], _kinds().index(kv[0])
                                                   if kv[0] in _kinds() else 99))
    top, top_s = ranked[0]
    second_s = ranked[1][1] if len(ranked) > 1 else 0.0
    margin = top_s - second_s
    abs_share = top_s / total if total > 0 else 0.0
    abstain = (abs_share < ABSTAIN_SHARE) or (margin < ABSTAIN_MARGIN) \
        or (top_s < MIN_CONF_MASS)
    return {"scores": scores, "evidence": ev, "top": top, "margin": round(margin, 3),
            "abs_share": round(abs_share, 3), "abstain": bool(abstain),
            "geometry": g}


# ============ 4. 主动学习：挑歧义最大的件供人工标注 ============

def review_candidates(items, top=20):
    """按「判别难度」排序，返回最值得人工标注的候选件（主动学习闭环起点）。

    难度 = 绝对置信低 + 边际小（首选与次选拉不开）。这些行是模型最容易错、
    人工纠正价值最高、也最适合当多标签训练样本的。返回 [{item, top, abs_share,
    margin, abstain, scores}]（item 为原 dict 引用，便于回写标注）。
    """
    scored = []
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        r = score_item(it)
        scored.append({"item": it, "top": r["top"], "abs_share": r["abs_share"],
                       "margin": r["margin"], "abstain": r["abstain"],
                       "scores": r["scores"]})
    # 难度：先按是否弃权（弃权=最不确定）分组，再按置信低、边际小排序
    scored.sort(key=lambda d: (0 if d["abstain"] else 1, d["abs_share"], d["margin"]))
    return scored[: max(1, int(top))]


def to_jsonl(rows):
    """review_candidates 结果 → JSONL 文本（追加到标注文件用）。

    只导出可序列化的标量，item 保留 name/spec/material 供人工对照。"""
    import json
    lines = []
    for r in (rows or []):
        it = r.get("item") or {}
        lines.append(json.dumps({
            "name": _field(it, "name", "名称"),
            "spec": _field(it, "spec", "spec_note", "规格", "尺寸"),
            "material": _field(it, "material", "material_name", "材质", "材料"),
            "suggested": r.get("top"),
            "abs_share": r.get("abs_share"),
            "margin": r.get("margin"),
            "abstain": r.get("abstain"),
        }, ensure_ascii=False))
    return "\n".join(lines)
