# -*- coding: utf-8 -*-
"""料别标签词表（S料 / R料）—— 解析、落库、树、前端共用同一套归一规则。

背景
----
图纸明细表备注右侧有一列独立料别，实际写法并不统一：
``R`` / ``R料`` / ``R 料`` / ``Ｒ料`` / ``S料`` ……。旧实现只认
``^[SR]料$``，换一种写法就丢标签，BOM 树名称后空白。

口径
----
- 只认词表里的明确标签，不从名称/材质猜；
- 输出统一为 ``R料`` / ``S料``，空值仍为空；
- 新增写法只改 ``TAG_ALIASES``，解析、落库、树、推送自动生效。
"""
from __future__ import annotations

import re

#: 原始写法 → 统一标签。键已做去空白/全角转半角/大写处理。
TAG_ALIASES = {
    "R": "R料",
    "R料": "R料",
    "R料件": "R料",
    "S": "S料",
    "S料": "S料",
    "S料件": "S料",
}

#: 对外可选的标签全集（前端/校验用）
TAG_OPTIONS = ("R料", "S料")

_FULLWIDTH = str.maketrans({"Ｒ": "R", "ｒ": "R", "Ｓ": "S", "ｓ": "S"})
_TRIM = " \t\r\n\u3000;；,，.。:：-_/"


def normalize_material_tag(value) -> str:
    """任意原始写法 → ``R料`` / ``S料``；不命中返回空串，绝不猜。"""
    s = str(value or "").strip().translate(_FULLWIDTH).upper()
    if not s:
        return ""
    s = re.sub(r"[\s\-_/]+", "", s).strip(_TRIM)
    if s in TAG_ALIASES:
        return TAG_ALIASES[s]
    # 容忍「R料（...）」「S料-外购」这类后缀说明
    m = re.match(r"^([RS])料", s)
    return (m.group(1) + "料") if m else ""
