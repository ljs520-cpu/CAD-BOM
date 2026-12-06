# -*- coding: utf-8 -*-
"""
make_type 规则引擎 —— 明细栏备注列驱动的自制/外购判定
=====================================================

★ 2026-10-19 用户口径（KAI Bed 图纸）：
  「备注写了有图纸，那么那个 NO 就是自制部件图纸号；
   没有写有图纸就是外购件」

为什么需要这条规则（而不是复用「无图号=外购」）：
  有些图纸的明细栏 NO 列**永远有值** —— 自制件写图纸号（L5/A2/B1），
  外购件写序号（1/2/3）。此时「无图号=外购」完全失效（所有行都有号），
  必须靠**备注列**区分：备注写「有图纸」→ 本厂出图（自制），
  没写 → 买回来的成品/标准件（外购）。

通用性设计：
  关键词不硬编码。DEFAULT_RULES 是默认配置，调用方可传入自定义 rules
  覆盖/扩展。每条规则指定：检查字段、关键词列表、命中后的 make_type、
  是否标记 no_is_drawing（NO 列值是图纸号而非序号）、优先级。

优先级（数字越大越优先，同优先级按列表顺序）：
  100  图纸明确写的（备注列关键词）—— 最高优先级，图纸自己写死的信号
   90  ERP 权威结论（erp_type / make_type_detail 非空）—— 不动
   50  确定性信号（无图号=外购、标准件号=外购）
   10  启发式（名称/材质关键词）

保护（越了界就会制造新事故）：
  ① ERP 已给出结论的行不动（erp_type / make_type_detail 非空）—— ERP 权威；
  ② AI 转录的行不动（_src='ai'）—— 模型未必摘录备注字段；
  ③ 已是目标 make_type 的不动（幂等，可重复调用）；
  ④ 只在 remark 非空时判定 —— 空备注不猜，交给下游规则处理。
"""

import re

# ---------------------------------------------------------------- 默认规则配置

DEFAULT_RULES = [
    {
        "id": "remark_selfmade",
        "desc": "备注含「有图纸」→ 自制，NO 即图纸号",
        "field": "remark",
        "keywords": ["有图纸"],
        "make_type": "自制",
        "no_is_drawing": True,       # NO 列值是图纸号，不是序号
        "priority": 100,
    },
    {
        "id": "remark_bought",
        "desc": "备注含「外购/采购」→ 外购",
        "field": "remark",
        "keywords": ["外购", "采购"],
        "make_type": "外购",
        "no_is_drawing": False,
        "priority": 100,
    },
    {
        "id": "remark_borrowed",
        "desc": "备注含「借用」→ 外购(借用件)",
        "field": "remark",
        "keywords": ["借用"],
        "make_type": "外购",
        "make_type_detail": "借用件",
        "no_is_drawing": False,
        "priority": 100,
    },
]


def _match_rule(part, rule):
    """检查 part 是否命中单条规则。命中返回 True。"""
    field = rule.get("field", "remark")
    val = str(part.get(field) or "").strip()
    if not val:
        return False
    for kw in rule.get("keywords", []):
        if kw in val:
            return True
    return False


def _is_protected(part):
    """AI 转录行 / 几何候选行 → 不动。"""
    # ★ 2026-11-10：删除「ERP 权威（erp_type/make_type_detail 非空 → 不动）」
    #   用户口径：ERP 结论也可以被规则覆盖，不再无条件保护。
    if str(part.get("_src") or "").strip() in ("ai", "geo"):
        # geo = 几何候选行（2026-10-31）：名称/材质/图号故意留空等人工确认，
        # 任何自动判定都不该替人工给这几行定性。
        return True
    return False


def _thickness_of(part):
    """从 part 上取板厚 mm（兼容 thickness_mm / thickness / spec 提取）。"""
    for key in ("thickness_mm", "thickness", "t"):
        v = part.get(key)
        if v:
            try:
                f = float(v)
                if f > 0:
                    return f
            except (TypeError, ValueError):
                pass
    # spec 形如 "600×400×18" → 取最后一段
    spec = str(part.get("spec") or "")
    m = re.search(r"[×x*]\s*(\d+(?:\.\d+)?)\s*$", spec)
    if m:
        try:
            return float(m.group(1))
        except (TypeError, ValueError):
            pass
    return 0.0


def match_in_material_db(part, mdb):
    """部件名称(+厚度)在物料库命中 → 外购。

    匹配键（用户口径 2026-11-09）：
      · 没厚度 → 只用部件名称匹配物料库行；
      · 有厚度 → 名称 + 厚度 同时命中。

    命中条件：物料库某行的 key 或 name 同时包含部件名称和（有厚度时）厚度。
    板材原材料行（如 "18mm刨花板"）名称不含部件名（"门板"/"铰链"），不会误命中。
    """
    if not mdb or not hasattr(mdb, "rows"):
        return None
    rows = getattr(mdb, "rows", None) or {}
    if not rows:
        return None
    pname = str(part.get("name") or "").strip()
    if len(pname) < 2:
        return None
    t = _thickness_of(part)
    tp = ("%dmm" % int(round(t))) if t > 0 else None
    for k, v in rows.items():
        ks = str(k)
        nm = str((v or {}).get("name") or "") if isinstance(v, dict) else ""
        full = ks + " " + nm
        if pname not in full:
            continue
        if tp and (tp not in full and ("%d mm" % int(round(t))) not in full):
            continue
        return ks
    return None


def apply_make_type_rules(parts, rules=None, log=None, mdb=None, has_table=True):
    """按优先级从高到低应用 make_type 规则。

    参数：
        parts      部件 dict 列表（就地修改）
        rules      自定义规则列表；None 时用 DEFAULT_RULES
        log        日志列表（可选）
        has_table  这张图**有没有明细栏**（用户口径 2026-11-17）。
                   备注列规则（remark_selfmade / remark_bought / remark_borrowed）
                   的前提是「图上有明细栏、栏里有备注列」。没有明细栏的图
                   （设计施工图/方案总图）上，行的 remark 只是图面标注原文，
                   拿「备注含借用/外购」去判会把标注文字当成明细备注 → 全部误判。
                   所以 has_table=False 时**只保留与备注列无关的规则**（物料库命中）。
                   物料库那条不依赖图纸内容，照常执行。

    返回：
        命中规则的行数
    """
    rules = rules if rules is not None else DEFAULT_RULES
    log = log if log is not None else []
    if not parts or not rules:
        return 0

    # 按优先级降序排列（同优先级保持列表顺序）
    sorted_rules = sorted(rules, key=lambda r: -r.get("priority", 0))
    if not has_table:
        # 只砍「靠明细栏备注列」的规则；自定义规则若 field 不是 remark 也保留
        _dropped = [r.get("id") for r in sorted_rules
                    if str(r.get("field") or "remark") == "remark"]
        sorted_rules = [r for r in sorted_rules
                        if str(r.get("field") or "remark") != "remark"]
        log.append("[make_type] 图上没有明细栏 → 跳过备注列规则 %d 条"
                   "（备注列不存在，图面标注原文不能当备注用）：%s"
                   % (len(_dropped), " / ".join([str(x) for x in _dropped])))
        if not sorted_rules:
            return 0

    n_hit = 0
    rule_stats = {}
    for p in parts:
        if not isinstance(p, dict):
            continue
        if _is_protected(p):
            continue
        # ★ 最高优先级（用户口径 2026-11-09）：物料库命中 = 外购。
        #   能在物料库找到（名称[+厚度]）的件都是采购回来的成品/标准件，
        #   不再往下走备注列/无图号等启发式。板材原材料行名称不含部件名，不会误命中。
        if mdb is not None:
            hit_key = match_in_material_db(p, mdb)
            if hit_key:
                cur_mt = str(p.get("make_type") or "").strip()
                if cur_mt != "外购":
                    p["make_type"] = "外购"
                    p["_make_rule"] = "mdb_match"
                    p["_make_reason"] = "物料库命中(%s)" % hit_key
                    p["_mdb_key"] = hit_key
                    n_hit += 1
                    rule_stats["mdb_match"] = rule_stats.get("mdb_match", 0) + 1
                continue
        for rule in sorted_rules:
            if not _match_rule(p, rule):
                continue
            target_mt = rule.get("make_type", "")
            cur_mt = str(p.get("make_type") or "").strip()
            # 幂等：已是目标 make_type 且已标记 → 跳过
            if cur_mt == target_mt and p.get("_make_rule") == rule["id"]:
                break
            # 同优先级规则只生效第一条（避免「有图纸」和「外购」同时命中时冲突）
            p["make_type"] = target_mt
            p["_make_rule"] = rule["id"]
            p["_make_reason"] = rule.get("desc", rule["id"])
            if rule.get("no_is_drawing"):
                p["_no_is_drawing"] = True
            if rule.get("make_type_detail"):
                p["make_type_detail"] = rule["make_type_detail"]
            n_hit += 1
            rid = rule["id"]
            rule_stats[rid] = rule_stats.get(rid, 0) + 1
            break  # 每条规则只命中一次，取最高优先级

    if n_hit and log is not None:
        detail = " / ".join(f"{rid}×{cnt}" for rid, cnt in rule_stats.items())
        log.append(f"[make_type] 备注列规则生效：{n_hit} 行（{detail}）")
    return n_hit


def is_drawing_no(part):
    """NO 列值是否是图纸号（而非序号）。

    用于前端展示和下游层级构建：
    - True → NO 是图纸号，可用于匹配部件图框、构建父子关系
    - False → NO 只是序号，不可作为图号使用
    """
    return bool(part.get("_no_is_drawing"))


def get_make_reason(part):
    """获取 make_type 的判定原因（用于前端展示）。"""
    return str(part.get("_make_reason") or "")
