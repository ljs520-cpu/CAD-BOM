# -*- coding: utf-8 -*-
"""⑤ 通用区 · 迭代 / 去重工具（iter_utils）。

跨模块复用的保序去重原语。

去重来源（2026-10-17 · 通用区去重）
--------------------------------------
  · backend/engine_bom.py          `_uniq(seq)`  L429  → 本模块 `uniq`
  · business_logic/biz_bom_pipeline.py  嵌套 `_dedup(pool)`  L721  → 本模块 `dedup_by`

调用方保留原函数名/签名做「薄包装」委托，**零行为变更**。
"""

from typing import Any, Callable, Hashable, Iterable


def uniq(seq: Iterable[Hashable]) -> list:
    """保序去重（元素需可哈希）。

    合并「确定性抽取」与「AI 补全」结果时，避免把同一项重复落库 / 重复计价。
    语义与 engine_bom._uniq 完全一致。
    """
    seen, out = set(), []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def dedup_by(seq: Iterable[Any], key: Callable[[Any], Hashable]) -> list:
    """按 key 函数保序去重（key 的返回值需可哈希）。

    一个 key 只保留首次出现的元素；key 结果为假（空串 / None / 0）的项直接跳过。
    语义与 biz_bom_pipeline._dedup 完全一致（原 key = _norm_name(name) or str(ref).strip()）。
    """
    seen, out = set(), []
    for x in seq:
        k = key(x)
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(x)
    return out
