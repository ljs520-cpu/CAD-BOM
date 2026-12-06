# -*- coding: utf-8 -*-
"""parts_snapshot —— parts 行的稳定快照与逐字段比对（P0 T0.8 基线机制）。

用途
----
方案 T0.8 要求「固化四模式各若干样本的 parts 快照（字段级 JSON）」，作为后续所有
阶段逐字段比对基线。真实图纸样本需在联网/连库环境跑解析后抓取，本模块只提供**机制**：

  · ``snapshot_parts``：把 parts 列表转成稳定结构（键排序、数值定精度、剔易变键），
    同一份输入在任何进程/机器上产出同一个 dict；
  · ``diff_snapshots``：逐行逐字段比对两份快照，输出差异清单（字段级）；
  · ``save_snapshot`` / ``load_snapshot``：JSON 落盘与读回（UTF-8、无 BOM）。

不做的事
--------
不改变任何业务值、不参与解析链路；纯只读工具，供测试与回归脚本调用。
"""
from __future__ import annotations

import json

#: 天然易变 / 无审计价值的键：进程相关内容不进快照，否则基线永远比不平
VOLATILE_KEYS = frozenset({
    "_rows_token", "_cache_key", "mtime", "ts", "updated_at",
})

#: 数值定精度：避开浮点表示差异（1.85 vs 1.8500000000000001）
NUM_PRECISION = 6


def _stable_value(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        try:
            return round(float(v), NUM_PRECISION)
        except (TypeError, ValueError):
            return str(v)
    if isinstance(v, (list, tuple)):
        return [_stable_value(x) for x in v]
    if isinstance(v, dict):
        return {str(k): _stable_value(v[k]) for k in sorted(v, key=str)}
    if v is None:
        return None
    return str(v)


def snapshot_parts(parts, drop_fields=()):
    """把 parts 列表转成稳定快照（list[dict]，键排序、数值定精度）。

    drop_fields：额外要剔除的字段（如某模式专属的内存键）。
    """
    drop = VOLATILE_KEYS | frozenset(drop_fields or ())
    out = []
    if not isinstance(parts, (list, tuple)):
        return out
    for p in parts:
        if not isinstance(p, dict):
            continue
        row = {}
        for k in sorted(p, key=str):
            if k in drop:
                continue
            row[str(k)] = _stable_value(p[k])
        out.append(row)
    return out


def diff_snapshots(base, current, max_items=50):
    """逐行逐字段比对；返回差异清单 [{seq, key, base, current}]。

    行数不一致本身先记一条 ``{"seq": None, "key": "__rows__"}``。
    """
    diffs = []
    if len(base) != len(current):
        diffs.append({"seq": None, "key": "__rows__",
                      "base": len(base), "current": len(current)})
    for i in range(min(len(base), len(current))):
        b, c = base[i], current[i]
        for k in sorted(set(b) | set(c), key=str):
            bv, cv = b.get(k, "<missing>"), c.get(k, "<missing>")
            if bv != cv:
                diffs.append({"seq": i, "key": k, "base": bv, "current": cv})
                if len(diffs) >= max_items:
                    return diffs
    return diffs


def save_snapshot(path, snapshot, meta=None):
    """写快照 JSON（UTF-8 无 BOM），可附带模式/来源等元信息。"""
    payload = {"meta": meta or {}, "parts": snapshot}
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2, sort_keys=True)
    return path


def load_snapshot(path):
    """读快照 JSON → (meta, parts)。"""
    with open(path, encoding="utf-8") as f:
        payload = json.load(f)
    if isinstance(payload, list):
        return {}, payload
    return payload.get("meta") or {}, payload.get("parts") or []
