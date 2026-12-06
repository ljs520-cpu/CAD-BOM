# -*- coding: utf-8 -*-
"""专家匹配规则：按「文件名 / 图纸类型 / 内容关键词」自动选默认专家。

用户口径（2026-11-26）：
  “通过不同类型或者文件名，默认匹配用啥专家，不需要我自己手工选专家。”

设计边界：
  · 规则只负责「选哪几位专家」，不重复 biz_skills 的品类打分逻辑；
  · 命中后统一走 `biz_skills.expand_required()` 补齐强制搭配（沙发/床垫/卫浴/
    门窗/玻璃等），保证交到解析链路的组合是完整的；
  · 规则是列表型，落 `config/bom_rules.json` 的 `skill_match_rules`，
    设置页「解析规则 → 专家匹配规则」可启停 / 编辑 / 新增；
  · 匹配顺序：priority 升序，第一条命中即停；没有命中走 `match_by=default`
    的兜底规则；连兜底规则都没有时回退到板式家居专家（exp_panel）。

规则字段：
  {
    "id": "sm_sofa",
    "name": "沙发 → 沙发专家",
    "enabled": true,
    "priority": 10,
    "match_by": "filename" | "mode" | "content" | "default",
    "keywords": ["沙发", "贵妃"],   # filename / content 用
    "modes": ["cad"],               # mode 用：cad / vlm / img / genbom
    "expert_ids": ["exp_sofa"],
    "is_default": false,
    "description": "文件名命中即用沙发专家，并自动补软体/板式/五金"
  }
"""

from __future__ import annotations

import os
import re

MATCH_VERSION = "2026-11-26.1"
CATEGORY = "skill_match_rules"
DEFAULT_EXPERT = "exp_panel"
MATCH_BY_LABELS = {
    "filename": "文件名",
    "mode": "图纸类型",
    "content": "图纸内容",
    "default": "兜底默认",
}
MODE_LABELS = {
    "cad": "CAD 图纸（DWG / DXF / 矢量 PDF）",
    "vlm": "VLM 视觉大模型",
    "img": "图片 / 扫描件",
    "genbom": "效果图推测 BOM",
}


def _split_keywords(value):
    """把字符串或列表统一成关键词列表；支持中英文逗号、顿号、分号、竖线分隔。"""
    if isinstance(value, (list, tuple, set)):
        rows = list(value)
    else:
        rows = re.split(r"[,，、;；|\s]+", str(value or ""))
    out = []
    for x in rows:
        s = str(x or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def _normalize_rule(rule):
    """把一条规则归一成匹配器可直接消费的形态；非法条目返回 None。"""
    if not isinstance(rule, dict):
        return None
    rid = str(rule.get("id") or "").strip()
    by = str(rule.get("match_by") or ("default" if rule.get("is_default") else "filename")).strip()
    if by not in MATCH_BY_LABELS:
        by = "filename"
    is_default = bool(rule.get("is_default")) or by == "default"
    if is_default:
        by = "default"
    try:
        priority = int(float(rule.get("priority")))
    except (TypeError, ValueError):
        priority = 999 if is_default else 50
    modes = [str(x).strip().lower() for x in (rule.get("modes") or []) if str(x).strip()]
    expert_ids = [str(x).strip() for x in (rule.get("expert_ids") or []) if str(x).strip()]
    if not expert_ids:
        return None
    return {
        "id": rid,
        "name": str(rule.get("name") or rid or "专家匹配规则").strip(),
        "enabled": rule.get("enabled") is not False,
        "priority": priority,
        "match_by": by,
        "keywords": _split_keywords(rule.get("keywords")),
        "modes": modes,
        "expert_ids": expert_ids,
        "is_default": is_default,
        "description": str(rule.get("description") or "").strip(),
    }


def load_match_rules():
    """读当前生效的专家匹配规则（来自 bom_rules 的 skill_match_rules 类别）。"""
    from business_logic import bom_rules as _br
    raw = _br.get_rules(CATEGORY) or []
    if not isinstance(raw, list):
        return []
    out = []
    for rule in raw:
        norm = _normalize_rule(rule)
        if norm:
            out.append(norm)
    return out


def _text_of(filename):
    """文件名匹配文本：完整文件名 + 去扩展名的主名，兼容「xxx.dwg」「xxx(1).dwg」."""
    name = os.path.basename(str(filename or ""))
    stem = os.path.splitext(name)[0]
    return (name + " " + stem).lower()


def _keyword_hit(text, keywords):
    """返回命中的第一个关键词；`*` 表示全部命中。没有关键词 = 不命中。"""
    for kw in keywords:
        s = str(kw or "").strip()
        if not s:
            continue
        if s == "*":
            return s
        if s.lower() in text:
            return s
    return ""


def _match_one(rule, filename, mode, content):
    """单条规则是否命中；命中返回 (matched_value, reason)，否则 None。"""
    by = rule["match_by"]
    if by == "default":
        return None
    if by == "filename":
        hit = _keyword_hit(_text_of(filename), rule["keywords"])
        if hit:
            return hit, "文件名命中「%s」" % hit
        return None
    if by == "mode":
        mode_s = str(mode or "").strip().lower()
        if mode_s and mode_s in rule["modes"]:
            return mode_s, "图纸类型命中「%s」" % MODE_LABELS.get(mode_s, mode_s)
        return None
    if by == "content":
        hit = _keyword_hit(str(content or "").lower(), rule["keywords"])
        if hit:
            return hit, "图纸内容命中「%s」" % hit
        return None
    return None


def _expert_meta(ids):
    """补专家展示名；读不到就回落 id，不影响匹配结果。"""
    out = []
    try:
        from business_logic import biz_skills as _SK
        for sid in ids:
            s = _SK.get_skill(sid) or {}
            out.append({
                "id": sid,
                "name": str(s.get("name") or sid),
                "avatar": str(s.get("avatar") or ""),
                "category": str(s.get("category") or ""),
            })
    except Exception:                                        # noqa: BLE001
        out = [{"id": sid, "name": sid, "avatar": "", "category": ""} for sid in ids]
    return out


def _expand(ids):
    """补齐强制搭配；失败时保留原组合，绝不因为补齐逻辑异常而丢专家。"""
    try:
        from business_logic import biz_skills as _SK
        return _SK.expand_required(list(ids), "parse")
    except Exception:                                        # noqa: BLE001
        return list(ids), []


def match(filename="", mode="vlm", content="", rules=None):
    """按规则选默认专家，返回可直接给 /api/parse 的结果。

    `rules` 只给单测/预览注入用；生产不传，永远读配置。
    返回值：
      {"ok", "version", "expert_ids", "experts", "rule_id", "rule_name",
       "match_by", "matched_value", "is_default", "reason", "added"}
    """
    rows = load_match_rules() if rules is None else []
    if rules is not None:
        rows = [x for x in (_normalize_rule(r) for r in rules) if x]
    rows = [r for r in rows if r.get("enabled")]

    # 先按 priority 升序找普通规则；兜底规则不参与第一轮。
    normal = sorted([r for r in rows if not r["is_default"]],
                    key=lambda r: (r["priority"], r["id"]))
    hit_rule, hit_value, reason = None, "", ""
    for rule in normal:
        got = _match_one(rule, filename, mode, content)
        if got:
            hit_rule, hit_value, reason = rule, got[0], got[1]
            break

    if hit_rule is None:
        defaults = sorted([r for r in rows if r["is_default"]],
                          key=lambda r: (r["priority"], r["id"]))
        hit_rule = defaults[0] if defaults else None
        if hit_rule:
            reason = "未命中文件名/类型规则，使用兜底默认"
        else:
            hit_rule = {
                "id": "builtin_default",
                "name": "内置兜底",
                "expert_ids": [DEFAULT_EXPERT],
                "match_by": "default",
                "is_default": True,
                "description": "没有可用的专家匹配规则时，默认板式家居专家",
            }
            reason = "没有可用的专家匹配规则，使用内置兜底"

    ids = list(hit_rule.get("expert_ids") or [])
    ids, added = _expand(ids)
    # expand_required 可能追加配套专家；保持主专家在第一位。
    primary = str((hit_rule.get("expert_ids") or [DEFAULT_EXPERT])[0])
    ids = [primary] + [x for x in ids if x != primary]
    return {
        "ok": True,
        "version": MATCH_VERSION,
        "expert_ids": ids,
        "experts": _expert_meta(ids),
        "primary": primary,
        "rule_id": str(hit_rule.get("id") or ""),
        "rule_name": str(hit_rule.get("name") or ""),
        "match_by": str(hit_rule.get("match_by") or ""),
        "matched_value": hit_value,
        "is_default": bool(hit_rule.get("is_default")),
        "reason": reason,
        "added": added,
        "rules_total": len(rows),
    }


def normalize_body(body, base=None):
    """校验/归一设置页提交的规则体；非法抛 ValueError，由路由层转 400。"""
    merged = dict(base or {})
    merged.update(dict(body or {}))
    by = str(merged.get("match_by") or "").strip()
    is_default = bool(merged.get("is_default")) or by == "default"
    if is_default:
        by = "default"
    if by not in MATCH_BY_LABELS:
        raise ValueError("匹配依据必须是 文件名 / 图纸类型 / 图纸内容 / 兜底默认")
    keywords = _split_keywords(merged.get("keywords"))
    modes = [str(x).strip().lower() for x in (merged.get("modes") or []) if str(x).strip()]
    expert_ids = [str(x).strip() for x in (merged.get("expert_ids") or []) if str(x).strip()]
    if not expert_ids:
        raise ValueError("至少要选一位默认专家")
    if by == "filename" and not keywords:
        raise ValueError("按文件名匹配时，关键词不能为空")
    if by == "mode" and not modes:
        raise ValueError("按图纸类型匹配时，至少选一种图纸类型")
    if by == "content" and not keywords:
        raise ValueError("按图纸内容匹配时，关键词不能为空")
    valid = set()
    try:
        from business_logic import biz_skills as _SK
        valid = {str(s.get("id")) for s in _SK.list_skills()
                 if s.get("applies") == "parse" and s.get("role") == "category"}
    except Exception:                                        # noqa: BLE001
        valid = set()
    if valid:
        unknown = [x for x in expert_ids if x not in valid]
        if unknown:
            raise ValueError("不是可用的品类专家：%s" % "、".join(unknown))
    try:
        priority = int(float(merged.get("priority")))
    except (TypeError, ValueError):
        priority = 999 if is_default else 50
    out = dict(merged)
    out.update({
        "match_by": by,
        "keywords": [] if is_default else keywords,
        "modes": [] if is_default else modes,
        "expert_ids": expert_ids,
        "is_default": is_default,
        "priority": priority,
    })
    if not str(out.get("name") or "").strip():
        out["name"] = "兜底默认" if is_default else ("%s → %s" % (
            MATCH_BY_LABELS.get(by, by), "、".join(expert_ids)))
    return out
