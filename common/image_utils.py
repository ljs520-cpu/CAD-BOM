# -*- coding: utf-8 -*-
"""⑤ 通用区 · 图像工具（image_utils）。

图片 → VLM 输入的统一处理：**降采样压缩** 与 **data-url / 多模态 part 编码**。

去重来源（2026-10-15 · B2 通用区去重）
--------------------------------------
本函数此前在三处各写一份，此处收敛为单一实现：
  · backend/engine_bom.py  `_shrink_image_for_vlm`（L5109）/ `_image_to_dataurl`（L8752）
  · backend/cad_parser.py     `_img_part`（L1777）

调用方保留原函数名做「薄包装」委托（见各自文件的同名函数），**零行为变更**：
  · 引擎 `_image_to_dataurl` 仍写 `_VLM_IMG_CACHE` 缓存后转 data-url（前缀固定 image/png）；
  · CAD `_img_part` 仍按扩展名猜 mime、猜不出回退 image/png；
  · 引擎 `_shrink_image_for_vlm` 仍用模块常量 `_AI_IMG_MAX_SIDE/_AI_IMG_MAX_BYTES` 作默认。
"""

# VLM 单张图的体积/边长上限（与引擎常量同值，作为通用缺省）
DEFAULT_MAX_BYTES = 3 * 1024 * 1024      # 单张喂给 VLM 的体积上限，超了先降采样
DEFAULT_MAX_SIDE = 1800                  # 降采样后的最长边（px），保证明细表文字仍可辨

# ★ 2026-10-18 跨模式统一的像素预算与离散档位。
#   VLM 视觉 token 数 ∝ 像素面积，这是四条链路共同的唯一成本驱动。CAD 模式实测
#   1600px 档位下明细栏文字仍逐行可辨，故 2.0Mpx 定为默认单图预算（≈1414×1414）。
DEFAULT_PIXEL_BUDGET = 2_000_000
#   离散档位（升序，向下取档）—— 档位化而非任意边长，保证 `<stem>.ai{N}.jpg`
#   缓存键有限且稳定：同一张图不会因浮点抖动反复生成新缓存。0 表示原图直传。
_TX_TIERS = (1200, 1600, 2400)

# ★ 2026-10-26：单图总像素硬上限（内存级等比降采样，不落盘、不产生中间图）。
#   背景：doubao-seed 视觉模型单图上限 3600 万 px，门单图框 10832×7386=8000 万 px
#   直接 HTTP 400 → 两轮降级全挂 → 纯文本兜底 0 部件（实测）。
#   2026-10-19「原图直传」口径保留：常规图（≤上限）原样直传零重采样；只有**超大图**
#   才在内存里等比压到上限内（只丢像素不丢内容，明细栏文字仍可辨）。取 2400 万
#   （=3600 万上限留 1/3 余量，另防 base64 后体积膨胀）。
DEFAULT_MAX_PIXELS = 24_000_000


def bytes_to_dataurl(raw, mime="image/png"):
    """原始 bytes → data URL（base64）。"""
    import base64
    return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode())


def file_to_dataurl(path, mime=None):
    """文件 → data URL。mime 为 None 时按扩展名猜测，猜不出回退 image/png。"""
    if mime is None:
        import mimetypes
        mime = mimetypes.guess_type(path)[0] or "image/png"
    with open(path, "rb") as fh:
        return bytes_to_dataurl(fh.read(), mime)


def _encode_image(path, max_side=None, max_pixels=DEFAULT_MAX_PIXELS):
    """一次读取快照，验证后无损编码；只对传输副本等比降采样。"""
    import io
    import math
    from pathlib import Path
    from PIL import Image
    raw = Path(path).read_bytes()
    with Image.open(io.BytesIO(raw)) as im:
        im.load()  # 损坏图片必须显式失败，不能悄悄给模型发空图。
        w, h = im.size
        scale = 1.0
        if max_pixels and float(max_pixels) > 0:
            scale = min(scale, math.sqrt(float(max_pixels) / (w * h)))
        if max_side and float(max_side) > 0:
            scale = min(scale, float(max_side) / max(w, h))
        mime = Image.MIME.get(im.format, "image/png")
        if scale >= 1 and im.format in ("PNG", "JPEG", "WEBP"):
            return raw, mime, (w, h), (w, h)
        nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
        converted = im.convert("RGBA" if "A" in im.getbands() else "RGB")
        if (nw, nh) != (w, h):
            converted = converted.resize((nw, nh), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        converted.save(buf, format="PNG")
        return buf.getvalue(), "image/png", (w, h), (nw, nh)


def _downscale_in_memory_dataurl(path, max_pixels, quality=90):
    """兼容旧调用；超限使用 PNG，避免 JPEG 损害细线和小字。"""
    raw, mime, original, actual = _encode_image(path, max_pixels=max_pixels)
    return bytes_to_dataurl(raw, mime) if original != actual else None


def image_part(path, mime=None, max_side=None, max_pixels=DEFAULT_MAX_PIXELS):
    """本地原图不变，模型传输副本遵守边长/面积上限，PNG 无损保存线条。"""
    raw, actual_mime, _, _ = _encode_image(path, max_side=max_side, max_pixels=max_pixels)
    return {"type": "image_url", "image_url": {
        "url": bytes_to_dataurl(raw, actual_mime), "detail": "high"}}


def image_part_manifest(part, path=""):
    """从真正发送的 bytes 生成审计信息，不能用原文件尺寸冒充传输尺寸。"""
    import base64
    import hashlib
    import io
    from pathlib import Path
    from PIL import Image
    url = part["image_url"]["url"]
    header, encoded = url.split(",", 1)
    raw = base64.b64decode(encoded, validate=True)
    with Image.open(io.BytesIO(raw)) as im:
        im.load()
        size = im.size
    return {"file": Path(path).name, "mime": header.split(";")[0][5:],
            "width": size[0], "height": size[1], "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest()}


# ★ shrink_for_vlm_side 2026-10-29 删除：2026-10-19 已改成空壳 return path（原图直传口径），
#   实测全仓库零外部调用 → 直接删掉，省一个"看起来有用实际没用"的陷阱入口。


# ★ vlm_image_part 2026-10-29 删除：与 cad_ai._img_part 功能重复（path→base64 data url），
#   且缺少 max_pixels 防御阀，全仓库零外部调用（cad_ai 用自己的 _img_part，biz_ai_read 用
#   渲染函数直接 dataurl）。删掉避免"看起来有两套实现实际只一套在跑"的陷阱。


def pixel_budget(path, budget_px=DEFAULT_PIXEL_BUDGET, max_side=DEFAULT_MAX_SIDE):
    """★ 2026-10-18：像素预算 → 实际可用的最长边档位。

    算法（为什么不能只看字节，见 `shrink_for_vlm_side` 的注释）：
      1. 取宽高算面积 px；未超 `budget_px` → 返回 `max_side`（按默认档即可）；
      2. 超了 → 等比缩到面积 ≈ budget，即边长 = sqrt(budget)；
      3. 在 `_TX_TIERS` 的离散档位里**向下取档**，保证同一张图永远命中同一个
         缓存文件，不会因浮点抖动反复重压。

    `budget_px=0` = 关闭预算（原图直传），与 CAD 模式 max_side=0 口径一致。
    """
    try:
        from PIL import Image
        with Image.open(path) as im:
            w, h = im.size
    except Exception:                                            # noqa: BLE001
        return int(max_side or 0)
    return pick_tier(w, h, budget_px=budget_px, max_side=max_side)


def pick_tier(w, h, budget_px=DEFAULT_PIXEL_BUDGET, max_side=DEFAULT_MAX_SIDE):
    """按**真实长宽比**选档：返回 t，使缩后面积 (w·k)×(h·k)（k=t/max(w,h)）≤ budget。

    为什么必须带长宽比（2026-10-18 实测踩坑）：只看面积时 sqrt(budget)=1414px 会把
    「6 Mpx 的 3000×2000」和「63 Mpx 的 12000×5265」判成同一档 —— 前者其实用
    1600 就够（缩后 2.56 Mpx），降档过头白白丢分辨率；后者才该退到 1200。
    两者必须分开算，所以选档要看长宽比而不是纯面积。
    """
    try:
        w, h = int(w), int(h)
    except Exception:                                            # noqa: BLE001
        return int(max_side or 0)
    if w <= 0 or h <= 0 or not budget_px:
        return int(max_side or 0)
    px = w * h
    if px <= budget_px:
        return int(max_side or 0)
    side_max = max(w, h)
    for t in sorted(_TX_TIERS, reverse=True):      # 大档优先：能用大档就别降
        if t >= side_max:
            continue                              # 该档等于原图，救不了超预算
        k = t / float(side_max)
        if px * k * k <= budget_px:
            return t
    return min(_TX_TIERS)


def bytes_pixel_budget(w, h, budget_px=DEFAULT_PIXEL_BUDGET):
    """内存图片（三维链路 `get_pixmap().tobytes()`）：返回建议最长边，0 = 不需降。

    与 `pick_tier` 同源（都看真实长宽比），只是不落盘，由调用方决定用法。
    """
    try:
        w, h = int(w), int(h)
    except Exception:                                            # noqa: BLE001
        return 0
    if not budget_px or w <= 0 or h <= 0 or w * h <= budget_px:
        return 0
    side_max = max(w, h)
    for t in sorted(_TX_TIERS, reverse=True):
        if t >= side_max:
            continue
        if w * h * (t / float(side_max)) ** 2 <= budget_px:
            return t
    return min(_TX_TIERS)


def shrink_image_for_vlm(path, max_side=DEFAULT_MAX_SIDE, max_bytes=DEFAULT_MAX_BYTES):
    """★ 2026-10-19 用户口径变更：**不再降采样、不再写 `<stem>.ai.jpg` 传输版**。

    原职责：图片 >3MB 时压到 max_side 并落 `<stem>.ai.jpg`（治请求体过大/413）。
    用户要求中间图彻底不再产生，故改为**原图直传**：直接返回源路径，零落盘。
    max_side / max_bytes 入参均忽略。失败回退源路径。"""
    return path
