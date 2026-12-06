# -*- coding: utf-8 -*-
"""CAD 三视图口径（唯一实现处）：视图别名归一、投影闭合校验、视图标题去重计数。

## 为什么存在

2026-11-20 之前的分散实现各有一套视图词表：

  · `backend/cad_design_bom.py::VIEW_RE` 只认「厨房A立面图 / 侧剖图」这类固定写法，
    图上写「正视图 / 俯视图」就归不了类；
  · `business_logic/biz_drawing_preflight.py::_VIEW_KW` 用 `text.count(关键词)` 计数，
    同一张「平面图」标题在模板里重复两次就算成两张平面图；
  · `common/panel_roles.py::ROLE_VIEW_RULE` 里的 front/side/plan 没有统一的别名来源。

本模块把「三视图」的定义收到一处，供上述三处共同引用：

  ① `canonical_view(text)` —— 任意图纸标题 → `front` / `side` / `plan` / 空串；
  ② `view_hits(text)` —— 按行抽出视图标题，按（视图, 归一标题）去重，
     同一标题重复出现只算一次（解决重复计数）；
  ③ `projection_checks(dims)` —— 三视图投影一致性：宽度（立面↔平面）、
     高度（立面↔侧视）、深度（侧视↔平面）必须闭合，且每个视图自身要有
     能闭合的矩形（长+宽/高）；缺边、冲突、零/负值都返回 issue。

只做纯函数，不读图、不写库、不抛异常。
"""
from __future__ import annotations

import re
from functools import lru_cache

from common.num_parse import to_finite

# 规范视图名与对外中文标签（报告/日志用）
VIEW_LABELS = {"front": "正视图(立面)", "side": "侧视图(平面图)",
               "plan": "俯视图(侧立面)",
               "section": "剖面图(内部结构)", "detail": "大样图(放大)"}
# 投影三视图：只有这三类参与 canonical_view 的尺寸闭合与投影互证
VIEWS = ("front", "side", "plan")
# 非投影视图（2026-12-02 用户口径）：剖面看内部结构、大样是放大，
# 它们回答「图上画了什么」，不参与长宽高的互证，缺了也不判不合规。
EXTRA_VIEWS = ("section", "detail")

# 别名按长度降序匹配：'侧立面' 必须先于 '立面' 命中，不能落成 front。
# ★ 2026-12-02 用户口径（最终版，覆盖当天上午的旧口径）：
#   「正视图和立面图是一个意思，侧立面和俯视图一个意思，平面图和侧视图一个意思，
#     然后侧切图、平切图、剖面图都是看内部结构，大样图就是放大的意思」
#   ① 侧立面 → plan（与俯视图同类）、平面图 → side（与侧视图同类）；
#      这是用户厂里的实际叫法，不是国标三分 —— 不要按制图教科书「纠正」回去。
#   ② 侧切图/平切图 从投影视图挪到 section（只在图上给内部结构，不给长宽高）。
#   ③ 带方向前缀的「剖」（侧剖/竖剖/横剖/平剖）仍按投影归 side/plan ——
#      横剖给宽+深、竖剖给高+深，归到 section 会让投影互证丢两个来源。
#   ④ 「大样/详图/放大图」归 detail，只回答「这里放大了」，不参与闭合校验。
_ALIASES_RAW = [
    # 正视 / 立面（正视图 = 立面图）
    ("正视图", "front"), ("主视图", "front"), ("前视图", "front"),
    ("正面图", "front"), ("正立面图", "front"), ("正立面", "front"),
    ("立面图", "front"), ("立面", "front"), ("前视", "front"),
    ("主视", "front"), ("FRONT", "front"),
    # 侧视族（2026-12-02 用户口径：平面图 与 侧视图 是同一个意思 → 一起归 side）
    ("侧视图", "side"), ("侧面图", "side"),
    ("平面图", "side"),
    ("侧剖图", "side"), ("侧剖", "side"), ("侧视", "side"), ("侧面", "side"),
    ("左视图", "side"), ("右视图", "side"), ("竖剖", "side"), ("SIDE", "side"),
    # 俯视族（2026-12-02 用户口径：侧立面 与 俯视图 是同一个意思 → 一起归 plan）
    ("俯视图", "plan"), ("顶视图", "plan"),
    ("侧立面图", "plan"), ("侧立面", "plan"),
    ("平面", "plan"), ("俯视", "plan"), ("顶视", "plan"),
    ("横剖", "plan"), ("平剖图", "plan"), ("PLAN", "plan"), ("TOP VIEW", "plan"),
    # 剖切看内部结构（2026-12-02 用户口径：侧切图、平切图、剖面图都是看内部结构）
    # ★ 只挪「切」字族：带方向前缀的「剖」（侧剖/竖剖/横剖/平剖）仍按投影归
    #   side/plan —— 横剖给宽+深、竖剖给高+深，归 section 会让投影互证丢两个来源。
    ("侧切图", "section"), ("平切图", "section"),
    ("侧切", "section"), ("平切", "section"),
    ("剖面图", "section"), ("剖视图", "section"), ("断面图", "section"),
    ("纵剖图", "section"), ("局部剖", "section"), ("剖面", "section"),
    ("剖视", "section"), ("断面", "section"), ("纵剖", "section"),
    # 大样 / 详图：放大表达
    ("大样图", "detail"), ("节点图", "detail"), ("放大图", "detail"),
    ("局部放大", "detail"), ("大样", "detail"), ("详图", "detail"),
]
VIEW_ALIASES = sorted(_ALIASES_RAW, key=lambda kv: len(kv[0]), reverse=True)

# 2026-11-26 性能：view_of_point 对「每条标注 × 每条文字」都重算一次 canonical_view，
#   4.6MB 图纸实测被调 325 万次、占体检 15s 里的 10s（别名 upper() 和 find 全是重复劳动）。
#   这里把别名的匹配串与大小写预展开一次，再给整函数加 LRU —— 纯函数、输入是标题文本，安全。
_ALIAS_KEYS = tuple(
    (alias, view, alias.upper() if alias.isascii() else alias)
    for alias, view in VIEW_ALIASES
)

# 投影对应关系：(视图A, 边A, 视图B, 边B, 轴名)
PROJECTION_PAIRS = (
    ("front", "w", "plan", "w", "宽度"),
    ("front", "h", "side", "h", "高度"),
    ("side", "d", "plan", "d", "深度"),
)

# 每个视图闭合所需的两条边
VIEW_CLOSURE = {
    "front": ("w", "h"),
    "side": ("d", "h"),
    "plan": ("w", "d"),
}


# 单条边 → 所属投影轴（值非法时也要能定位到「哪个轴不可用」）
EDGE_AXIS = {
    ("front", "w"): "宽度", ("plan", "w"): "宽度",
    ("front", "h"): "高度", ("side", "h"): "高度",
    ("side", "d"): "深度", ("plan", "d"): "深度",
}


def canonical_view(text):
    """图纸标题 / 文本片段 → 规范视图；认不出返回空串（绝不猜）。

    取**出现位置最靠前**的别名；同位置取最长（'侧立面' 优于 '立面'）。
    纯函数 + LRU：同一批标题在标注归位里会被反复问，结果直接复用。
    """
    return _canonical_view_cached(str(text or "").strip())


@lru_cache(maxsize=16384)
def _canonical_view_cached(t):
    if not t:
        return ""
    up = t.upper()
    best = None                       # (pos, -len, view)
    for alias, view, needle in _ALIAS_KEYS:
        pos = up.find(needle)
        if pos < 0:
            continue
        cand = (pos, -len(alias), view)
        if best is None or cand < best:
            best = cand
    return best[2] if best else ""


def _norm_title(s):
    """标题归一：去空白、去编号前缀（01/A/（1）之类），用于去重。"""
    t = re.sub(r"\s+", "", str(s or ""))
    t = re.sub(r"^[（(【\[]?\s*(?:0?[1-9]|[A-Za-z])?\s*[）)】\]]?\s*", "", t)
    return t


def _alias_spans(line):
    """一行文本里所有不重叠的视图别名命中：[(start,end,view,alias)]。"""
    up = line.upper()
    taken = [False] * len(line)
    spans = []
    for alias, view in VIEW_ALIASES:                 # 已按长度降序
        needle = alias.upper() if alias.isascii() else alias
        start = 0
        while True:
            pos = up.find(needle, start)
            if pos < 0:
                break
            end = pos + len(alias)
            if not any(taken[pos:end]):
                spans.append((pos, end, view, alias))
                for i in range(pos, end):
                    taken[i] = True
            start = pos + 1
    return sorted(spans)


def view_hits(text):
    """按行/分句抽视图标题，返回 [{view,title}]，同（view,归一标题）只保留一次。

    输入通常是 OCR/文本图层拼接的整段字符串（行之间用 \\n）。同一行里并排写
    「立面图 平面图 侧视图」也能各自抽出（按别名出现位置切窗），不会因缺少
    换行只认出第一个视图。重复标题（模板里同一标题出现两次）只计一次。
    """
    raw = str(text or "")
    lines = [x.strip() for x in re.split(r"[\n\r；;。]+", raw) if x.strip()]
    seen, hits = set(), []
    for line in lines:
        for pos, end, view, alias in _alias_spans(line):
            title = line[max(0, pos - 8):min(len(line), end + 8)]
            key = (view, _norm_title(title))
            if key in seen:
                continue
            seen.add(key)
            hits.append({"view": view, "title": title})
    return hits


def view_counts(text):
    """三视图去重后的标题数，返回 {front:n, side:n, plan:n}（不含剖面/大样）。"""
    counts = {v: 0 for v in VIEWS}
    for hit in view_hits(text):
        if hit["view"] in counts:                 # section/detail 不占三视图名额
            counts[hit["view"]] += 1
    return counts


def view_extras(text):
    """非投影视图计数，返回 {section:n, detail:n}（剖面看内部结构、大样是放大）。"""
    counts = {v: 0 for v in EXTRA_VIEWS}
    for hit in view_hits(text):
        if hit["view"] in counts:
            counts[hit["view"]] += 1
    return counts


def _num(v):
    """数值解析统一走 common.num_parse（inf/nan → None）。"""
    return to_finite(v, None)


def projection_checks(dims_by_view, tol=1.5):
    """三视图投影闭合校验。

    `dims_by_view` 结构（与 `cad_design_bom.assign_specs_by_role` 一致）：
        {"front": {"w":1016, "h":680}, "side": {"d":540.5, "h":680},
         "plan":  {"w":1016, "d":540.5}}

    返回 issue 列表，每项：
        {"severity":"blocker|warning", "code":..., "axis":..., "message":...,
         "values": {...}}
    规则：
      · 同一轴在两视图都有值且差 > tol → blocker（投影不一致，尺寸不闭合）；
      · 只有一侧有值 → warning（无法互证，不能作为唯一依据）；
      · 任一值 ≤ 0 或非数值 → blocker；
      · 某视图缺闭合边 → warning（该视图自身不闭合）。
    """
    dv = dims_by_view or {}
    issues = []
    try:
        tol = max(float(tol), 0.0)
    except (TypeError, ValueError):
        tol = 1.5

    # ① 值合法性
    for view in VIEWS:
        vd = dv.get(view) or {}
        if not isinstance(vd, dict):
            issues.append({"severity": "blocker", "code": "view_dims_malformed",
                           "axis": view,
                           "message": "%s 视图尺寸不是字典：%r" % (view, vd)})
            continue
        for edge in VIEW_CLOSURE[view]:
            if edge not in vd or vd.get(edge) in (None, ""):
                continue
            val = _num(vd.get(edge))
            loc = "%s.%s" % (view, edge)
            axis = EDGE_AXIS.get((view, edge), view)
            if val is None:
                issues.append({"severity": "blocker", "code": "dim_not_numeric",
                               "axis": axis, "loc": loc,
                               "message": "%s=%r 不是有效数字" % (loc, vd.get(edge))})
            elif val <= 0:
                issues.append({"severity": "blocker", "code": "dim_nonpositive",
                               "axis": axis, "loc": loc,
                               "message": "%s=%.3f ≤ 0，不能作为尺寸依据" % (loc, val)})

    # ② 投影对应值一致性
    for va, ea, vb, eb, axis in PROJECTION_PAIRS:
        a = _num((dv.get(va) or {}).get(ea))
        b = _num((dv.get(vb) or {}).get(eb))
        if a is None or b is None:
            issues.append({"severity": "warning", "code": "projection_unverifiable",
                           "axis": axis,
                           "message": "%s：%s.%s / %s.%s 缺一侧，投影无法互证"
                           % (axis, va, ea, vb, eb),
                           "values": {"%s.%s" % (va, ea): a, "%s.%s" % (vb, eb): b}})
            continue
        if abs(a - b) > tol:
            issues.append({"severity": "blocker", "code": "projection_mismatch",
                           "axis": axis, "delta": round(a - b, 3),
                           "message": "%s投影不一致：%s.%s=%.3f vs %s.%s=%.3f（差 %.3f > %.1f）"
                           % (axis, va, ea, a, vb, eb, b, a - b, tol),
                           "values": {"%s.%s" % (va, ea): a, "%s.%s" % (vb, eb): b}})

    # ③ 单视图自身闭合（缺边只告警：另一视图可能补上）
    for view in VIEWS:
        vd = dv.get(view) or {}
        if not isinstance(vd, dict) or not vd:
            continue
        missing = [e for e in VIEW_CLOSURE[view] if _num(vd.get(e)) in (None, 0)]
        if missing:
            issues.append({"severity": "warning", "code": "view_not_closed",
                           "axis": view,
                           "message": "%s 视图缺少闭合边 %s，不能单独定义长宽"
                           % (view, "/".join(missing))})
    return issues


def projection_axes_used_by_role(role_rule):
    """从 `ROLE_VIEW_RULE[role]` 推出该角色依赖的轴名集合（宽度/高度/深度）。"""
    edges = set()
    for key in ("L", "W"):
        item = role_rule.get(key) if isinstance(role_rule, dict) else None
        if not item:
            continue
        view, edge = item[0], item[1]
        if edge is None:
            continue
        edges.add((view, edge))
    axes = set()
    for va, ea, vb, eb, axis in PROJECTION_PAIRS:
        if (va, ea) in edges or (vb, eb) in edges:
            axes.add(axis)
    # 单独依赖 side_d / plan_w 的角色（如 back 的 W=plan.w、door 的 W=plan.w）
    if any(e in edges for e in (("side", "d"), ("plan", "d"))):
        axes.add("深度")
    if any(e in edges for e in (("plan", "w"), ("front", "w"))):
        axes.add("宽度")
    if any(e in edges for e in (("side", "h"), ("front", "h"))):
        axes.add("高度")
    return axes
