# -*- coding: utf-8 -*-
"""解析规则的「用户自定义层」。

背景（用户 2026-11-17 口径）：
  「解析规则」页原本只读 —— 85 条规则由 scripts/gen_rule_catalog.py 从审计报告
  生成静态 JSON（web/static/data/rule_catalog.json），前端只能看、不能加。用户要求
  「有些规则我是要用户自定义和添加的」。

本模块管的就是**用户自己那部分规则**，与审计目录并行、互不覆盖：
  · 存储：biz_rule_config · rule_key = "rule_catalog_custom"（JSON 数组），
    复用 biz_rule_store 的读取/写入/世代号（保存即 rules_gen()+1，派生缓存自动失效）；
  · 每条规则字段见 _FIELDS；
  · **生效口径（绝不假装生效）**：
      to_prompt=True  → 该条会被拼进 VLM 解析提示词（见 prompt_block()）
      to_prompt=False → 只在页面上做管理台账，解析链路一个字节都不读
  · 内置 85 条**不允许**经这里改（那是审计报告的真源，改它等于伪造审计结论）。

ID 规则：Z01、Z02…（Z 前缀一眼区分「用户自定义」与内置 R01–R87）。
"""

import datetime as _dt

from backend import biz_rule_store as _store

KEY = "rule_catalog_custom"

# 允许用户填的字段（前端表单与后端落库都按这份走，未列字段一律丢弃）
_FIELDS = (
    "id", "stage", "name", "role", "trigger", "input", "output",
    "boundary", "config", "to_prompt", "enabled", "note", "created_at", "updated_at",
)

_MAX_ITEMS = 500
_LEN_MAX = 800


def _clean(item, keep_id=None):
    """只保留白名单字段 + 裁剪长度，防前端塞进来任意 JSON。"""
    out = {}
    for k in _FIELDS:
        if k in item:
            v = item.get(k)
            if isinstance(v, str):
                out[k] = v.strip()[:_LEN_MAX]
            elif isinstance(v, bool):
                out[k] = v
            elif v is None:
                out[k] = ""
            else:
                out[k] = str(v)[:_LEN_MAX]
    if keep_id:
        out["id"] = keep_id
    # 布尔字段缺省：enabled 默认开，to_prompt 默认关（不勾就不许进提示词）
    out["enabled"] = bool(out.get("enabled", True))
    out["to_prompt"] = bool(out.get("to_prompt", False))
    return out


def list_all():
    """取全部自定义规则（按 id 排序）。库不可用时返回空列表，不报错。"""
    try:
        raw = _store.get(KEY) or []
    except Exception:                                        # noqa: BLE001
        raw = []
    if not isinstance(raw, list):
        return []
    items = [x for x in raw if isinstance(x, dict)]
    return sorted(items, key=lambda x: str(x.get("id") or ""))


def _save(items):
    ok, err = _store.save(KEY, items, note="解析规则·用户自定义层")
    return ok, err


def _next_id(items):
    mx = 0
    for it in items:
        s = str(it.get("id") or "")
        if s.startswith("Z") and s[1:].isdigit():
            mx = max(mx, int(s[1:]))
    return "Z%02d" % (mx + 1)


def add(item):
    """新增一条。返回 (ok, err, item)。"""
    items = list_all()
    if len(items) >= _MAX_ITEMS:
        return False, "自定义规则已达上限 %d 条" % _MAX_ITEMS, None
    name = str((item or {}).get("name") or "").strip()
    if not name:
        return False, "规则名不能为空", None
    # 用户填了 id 就沿用（校验格式不重复），否则自动发号
    want = str((item or {}).get("id") or "").strip().upper()
    if want:
        if not want.startswith("Z"):
            want = "Z" + want.lstrip("Z")
        if any(str(x.get("id")) == want for x in items):
            return False, "规则编号 %s 已存在" % want, None
    else:
        want = _next_id(items)
    now = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rec = _clean(item or {}, keep_id=want)
    rec["name"] = name
    rec["created_at"] = now
    rec["updated_at"] = now
    items.append(rec)
    ok, err = _save(items)
    if not ok:
        return False, err, None
    return True, "", rec


def update(rule_id, patch):
    """改一条（按 id 定位）。返回 (ok, err, item)。"""
    rid = str(rule_id or "").strip().upper()
    items = list_all()
    hit = None
    for it in items:
        if str(it.get("id") or "") == rid:
            hit = it
            break
    if hit is None:
        return False, "规则 %s 不存在" % rid, None
    merged = dict(hit)
    for k, v in (patch or {}).items():
        if k in _FIELDS:
            merged[k] = v
    merged = _clean(merged, keep_id=rid)
    if not str(merged.get("name") or "").strip():
        return False, "规则名不能为空", None
    merged["created_at"] = hit.get("created_at") or ""
    merged["updated_at"] = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    idx = items.index(hit)
    items[idx] = merged
    ok, err = _save(items)
    if not ok:
        return False, err, None
    return True, "", merged


def delete(rule_id):
    rid = str(rule_id or "").strip().upper()
    items = list_all()
    keep = [x for x in items if str(x.get("id") or "") != rid]
    if len(keep) == len(items):
        return False, "规则 %s 不存在" % rid
    ok, err = _save(keep)
    return ok, err


def prompt_block():
    """拼给 VLM 提示词的自定义规则块。

    只取 enabled=True 且 to_prompt=True 的条目；一条都没勾 → 返回空串
    （**空串时调用方不许加任何分隔符/标题**，保证不勾就等于零影响）。
    """
    items = [x for x in list_all()
             if x.get("enabled", True) and x.get("to_prompt", False)]
    if not items:
        return ""
    lines = ["", "【用户自定义规则（来自「解析规则」页，人工维护，优先级高于上述通用口径）】"]
    for i, it in enumerate(items, 1):
        parts = ["%d) %s" % (i, str(it.get("name") or "").strip())]
        for label, key in (("作用", "role"), ("触发", "trigger"),
                           ("输入", "input"), ("输出", "output"),
                           ("边界", "boundary"), ("备注", "note")):
            val = str(it.get(key) or "").strip()
            if val:
                parts.append("%s：%s" % (label, val))
        lines.append(" · " + "；".join(parts))
    return "\n".join(lines)


def dump():
    """给前端的整包：规则数组 + 生效统计。"""
    items = list_all()
    return {
        "items": items,
        "count": len(items),
        "prompt_count": sum(1 for x in items
                            if x.get("enabled", True) and x.get("to_prompt", False)),
        "fields": list(_FIELDS),
    }
