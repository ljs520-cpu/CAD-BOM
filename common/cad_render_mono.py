# -*- coding: utf-8 -*-
"""cadrender 黑白纸面渲染：白底 + 黑线，且不丢 ACI7 白色几何。

背景
----
BTT1174 实测：模型里柜架/货架线条是 ACI 7（白/黑随背景），标题栏和尺寸线
另有一批深色实体。单次 ``background="white"`` 渲染时，白色线条 = 白底 →
货架整片消失；反过来只渲黑底，深色线又会消失。

做法
----
同一张纸渲染两遍：
  · 白底：保留深色实体；
  · 黑底：保留白色实体；
  · 反相黑底图后与白底图取逐像素 **较暗值**（min）→ 白纸黑线。
这样不依赖实体颜色，也不改原 DXF / 不影响 VLM 原图。
"""
from __future__ import annotations

import io
from typing import Any


def compose_png(white_png: bytes, black_png: bytes) -> bytes:
    """白底图 + 黑底图 → 白底黑线 PNG（保留两种颜色体系的线）。"""
    from PIL import Image, ImageChops, ImageOps

    with Image.open(io.BytesIO(white_png)) as iw, Image.open(io.BytesIO(black_png)) as ib:
        gw = iw.convert("L")
        gb = ib.convert("L")
        if gw.size != gb.size:
            gb = gb.resize(gw.size)
        # white: 背景255/深色线0；black: 背景0/白线255
        # invert(black): 背景255/白线0；min → 两种线都变黑，背景仍白
        merged = ImageChops.darker(gw, ImageOps.invert(gb)).convert("RGB")
        out = io.BytesIO()
        merged.save(out, format="PNG", optimize=True)
        return out.getvalue()


def render_white_paper(doc: Any, sheet: str, width: int, **options: Any) -> bytes:
    """渲染一张纸面图，返回白底黑线 PNG；任一 pass 失败则退回白底原图。"""
    opts = dict(options)
    opts.pop("background", None)
    opts.setdefault("format", "png")
    white = doc.render(sheet, width=int(width), background="white", **opts)
    try:
        black = doc.render(sheet, width=int(width), background="black", **opts)
    except Exception:                                    # noqa: BLE001
        return white
    try:
        return compose_png(white, black)
    except Exception:                                    # noqa: BLE001
        return white
