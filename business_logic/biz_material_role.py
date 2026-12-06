# -*- coding: utf-8 -*-
"""biz_material_role —— 板材/封边料角色纠偏（2026-11-19）。

用户口径（原话）：「实木多层贴艳阳花木皮就是封边材料，免漆AZ08/木皮根据打样色板才是板材」。
识图时这两段被填反了：`material`（这一列是**板芯/板材**）填了封边料，`edge`（这一列是
**封边/见光面处理**）填了板材。

判据（保守，只动「两边都有值且角色明显对调」的行，单边有值一律不碰）：
  · 封边料特征 —— 含「封边」/「木皮」/「PVC」/「ABS」（封边条、木皮条都是按米计的边料）
  · 板材特征   —— 含「免漆」/「饰面」/「三聚氰胺」/「刨花板」/「多层板」/「密度板」
                 /「板」字 / 色号形如 `AZ08`
两边特征互斥（一边像封边料、另一边像板材）才互换；角色相同或判不出就不动，
并把这行的原文写进 `_material_role_swap` 证据位，便于审计「为什么换了」。

不改数量、不改用量，只交换 material / edge 两个字段的值。
"""
from __future__ import annotations

import re

_EDGE_WORDS = ("封边", "木皮", "pvc", "abs")
_BOARD_WORDS = ("免漆", "饰面", "三聚氰胺", "刨花板", "多层板", "密度板", "密度纤维",
                "颗粒板", "生态板", "爱格板", "板")
_AZ = re.compile(r"AZ\d+", re.I)


def _s(v):
    return str(v or "").strip()


def _is_edge_like(v):
    low = v.lower()
    if any(w in low for w in _EDGE_WORDS):
        # 「实木多层板贴木皮」这种既是板又是贴皮的说法，只在没「板」字时算封边料
        return "板" not in low
    return False


def _is_board_like(v):
    low = v.lower()
    if any(w in low for w in _BOARD_WORDS):
        return True
    return bool(_AZ.search(v))


def fix_material_role(row):
    """就地纠偏一行；返回 True=发生过交换。"""
    m, e = _s(row.get("material")), _s(row.get("edge"))
    if not m or not e:
        return False                      # 单边有值：信息不足，不猜
    if m == e:
        return False
    if _is_edge_like(m) and _is_board_like(e) and not _is_board_like(m):
        row["material"], row["edge"] = e, m
        row["_material_role_swap"] = {"material": m, "edge": e,
                                      "why": "material 是封边料、edge 是板材 → 按角色对调"}
        return True
    if _is_board_like(m) and _is_edge_like(e) and not _is_edge_like(m):
        return False                      # 本来就是对的位置
    return False


def apply_material_role_fix(parts, log=None):
    """整批纠偏。返回改动行数。"""
    n = 0
    for p in (parts or []):
        try:
            if fix_material_role(p):
                n += 1
        except Exception:                                    # noqa: BLE001
            continue
    if n and log:
        log("[材质角色] 板材/封边料填反 → 已对调 %d 行" % n)
    return n
