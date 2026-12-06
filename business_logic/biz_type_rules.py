# -*- coding: utf-8 -*-
"""类型匹配规则的兼容转发层（唯一实现在 business_logic.bom_rules）。

2026-11-25 用户口径「工序和类型判定规则做在一起」：
  · 类型匹配不再单独维护 `type_match_rules`；统一工序规则 `craft_rules` 自带
    `goods_type` / `category_code`，解析与规则页吃同一个 `_RuleEngine` 快照。
  · 旧 31 条历史兜底表已随「三个字段入口唯一化」删除（2026-11-25），
    本模块只做转发，不保存规则副本，也不提供独立页签。
"""

from business_logic import bom_rules as _br

TYPE_LABELS = _br.GOODS_TYPE_LABELS


# 兼容旧调用与测试注入点：真源是 bom_rules.craft_rules 的 goods_type/category_code。
# 返回 None 表示「走引擎默认」；测试可注入 _rules 覆盖。
def _default_rules():
    return None


_rules = _default_rules


def match(row, goods_type=None):
    """关键词命中即返回首条规则（含 goods_type / category_code / BOM模板代号）。

    不传 goods_type 时保持旧调用签名（兼容测试注入的旧 fake）；传了才按类型过滤。
    """
    if _rules is _default_rules:
        if goods_type is None:
            return _br.match_type_rule(row)
        return _br.match_type_rule(row, goods_type=goods_type)
    if goods_type is None:
        return _br.match_type_rule(row, rules=_rules())
    return _br.match_type_rule(row, rules=_rules(), goods_type=goods_type)


def match_for_base(row, base_type):
    """按行基础类型取规则：具体关键词可改类型，`*` 只匹配同类型。"""
    if _rules is _default_rules:
        return _br.match_type_rule_for_base(row, base_type)
    return _br.match_type_rule_for_base(row, base_type, rules=_rules())


def category_hit(row, goods_type):
    """命中类型一致且填了 ERP 类别编号时返回命中信息。"""
    if _rules is _default_rules:
        return _br.category_hit_type_rule(row, goods_type)
    return _br.category_hit_type_rule(row, goods_type, rules=_rules())
