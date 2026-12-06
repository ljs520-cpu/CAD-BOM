# -*- coding: utf-8 -*-
"""frame_roi —— 从 DWG 矢量坐标计算像素裁剪区域（Region Of Interest）。

解决的问题：
  渲染管线（biz_frame_render._cad_render_frame_images）按图框渲 PNG，返回像素 w/h；
  DWG 解析管线（cad_dxf.py）暴露引线端点、块 bbox、文本坐标（模型空间）；
  两边坐标系不同，中间缺一层映射——"这个球标在那张 PNG 的哪个像素位置"。

本模块职责**单一**：给定「图框 DWG bbox + 渲染后的像素尺寸 + 一个或多个矢量坐标」，
  算出对应的像素裁剪框（绝对/相对 PNG 原点）。调用方用它来：
    · 只裁球标附近区域做球标号 OCR（不渲整图给 VLM 看球标号）
    · 只裁明细表区域做行级 OCR（明细表位置从块 bbox 定位）
    · 只裁标题栏区域做图号/规格 OCR（复用 pdf_vector_facts._title_clip 思路）

坐标约定：
  DWG 模型空间坐标系：x 向右，y 向上（AutoCAD 惯例）
  PNG 像素坐标系：x 向右，y 向下（图片惯例）
  y 轴需要翻转：y_px = (frame_y1 - dwg_y) * y_ratio

用法：
  >>> from common.frame_roi import frame_transform, point_to_px, bbox_to_px, expand
  >>> T = frame_transform(frame_bbox=(0,0,54000,36000), px_size=(4000,2666))
  >>> point_to_px(T, (27000, 18000))     # DWG 中心点 → PNG 中心
  (2000, 1333)
  >>> bbox_to_px(T, (26500, 17500, 27500, 18500), pad=50)  # 球标 bbox + padding
  (1963, 1289, 2037, 1377)
  >>> expand(bbox=(1963,1289,2037,1377), pad=100, max_size=(4000,2666))  # 扩大并约束边界
  (1863, 1189, 2137, 1477)
"""
from typing import Optional, Tuple, List


def frame_transform(
    frame_bbox: Tuple[float, float, float, float],
    px_size: Tuple[int, int],
):
    """构建从 DWG 模型空间 → PNG 像素的变换字典。

    参数：
      frame_bbox —— (x0, y0, x1, y1) DWG 图框 bbox（模型空间坐标）
      px_size   —— (w, h) PNG 像素宽高（从 _recs[i]["w"/"h"] 来）

    返回 dict {"ox","oy","sx","sy","fw","fh","pw","ph"}：
      ox, oy — 图框左下角 DWG 原点（y 翻转后当 PNG 原点）
      sx, sy — 每 DWG 单位对应像素数
      fw, fh — DWG 图框宽高
      pw, ph — PNG 像素宽高
    """
    fx0, fy0, fx1, fy1 = (float(v) for v in frame_bbox)
    pw, ph = int(px_size[0]), int(px_size[1])
    fw = fx1 - fx0
    fh = fy1 - fy0
    if fw <= 0 or fh <= 0 or pw <= 0 or ph <= 0:
        raise ValueError(f"invalid frame: bbox={frame_bbox} px={px_size}")
    return {
        "ox": fx0, "oy": fy0,          # DWG 图框原点（左下角）
        "sx": pw / fw,                   # x 方向像素/DWG单位
        "sy": ph / fh,                   # y 方向像素/DWG单位（翻转已计入）
        "fw": fw, "fh": fh,
        "pw": pw, "ph": ph,
    }


def point_to_px(T: dict, pt: Tuple[float, float]) -> Tuple[int, int]:
    """DWG 点 → PNG 像素点（y 轴自动翻转）。

    T 来自 frame_transform()。pt 是 DWG 模型空间 (x, y)。
    """
    ox, oy, sx, sy = T["ox"], T["oy"], T["sx"], T["sy"]
    pw, ph = T["pw"], T["ph"]
    dx = float(pt[0]) - ox
    dy = float(pt[1]) - oy
    # DWG y 向上 → PNG y 向下：dy_positive_in_dwg_bottom_means_closer_to_top
    px = dx * sx
    py = ph - dy * sy
    return (int(round(px)), int(round(py)))


def bbox_to_px(T: dict, bbox: Tuple[float, float, float, float],
               pad: int = 0) -> Tuple[int, int, int, int]:
    """DWG bbox → PNG 像素裁剪框 (x0, y0, x1, y1)。

    参数：
      bbox —— (x0, y0, x1, y1) DWG bbox（模型空间，y 向上）
      pad  —— 像素 padding（四周扩 pad 像素，防止裁到边缘）
    """
    bx0, by0, bx1, by1 = (float(v) for v in bbox)
    # 分别转左下和右上（y 翻转后 by1 变成更靠上 = 更小的 y 像素）
    p0 = point_to_px(T, (bx0, by0))    # DWG 左下 → PNG 左下
    p1 = point_to_px(T, (bx1, by1))    # DWG 右上 → PNG 右上
    # 像素坐标里：p1.y < p0.y（因为 DWG 右上 y 最大，翻转后 y_pixel 最小）
    x0 = min(p0[0], p1[0]) - pad
    x1 = max(p0[0], p1[0]) + pad
    y0 = min(p0[1], p1[1]) - pad       # 像素的 y 方向最小 = PNG 顶部
    y1 = max(p0[1], p1[1]) + pad       # 像素的 y 方向最大 = PNG 底部
    # 边界约束
    x0 = max(0, x0); y0 = max(0, y0)
    x1 = min(T["pw"], x1); y1 = min(T["ph"], y1)
    if x1 <= x0 or y1 <= y0:
        return (0, 0, 0, 0)
    return (x0, y0, x1, y1)


def expand(bbox: Tuple[int, int, int, int], pad: int,
           max_size: Optional[Tuple[int, int]] = None) -> Tuple[int, int, int, int]:
    """像素 bbox 四周扩 pad，并约束到 [0, max_w] × [0, max_h]。"""
    x0, y0, x1, y1 = bbox
    x0 -= pad; y0 -= pad; x1 += pad; y1 += pad
    x0 = max(0, x0); y0 = max(0, y0)
    if max_size:
        mw, mh = max_size
        x1 = min(mw, x1); y1 = min(mh, y1)
    if x1 <= x0 or y1 <= y0:
        return (0, 0, 0, 0)
    return (x0, y0, x1, y1)


def roi_for_balloon(T: dict, leader_points: List[List[float]],
                    box_size_px: int = 120) -> Tuple[int, int, int, int]:
    """引线端点序列 → 球标像素裁剪框（以球标端为中心，box_size_px 正方形）。

    leader_points 来自 raw["leaders"][i]["points"]，是 DWG 模型空间坐标列表。
    球标端 = 最后一个点（引线定义：[箭头尖端, ...折点, 球标端]）。
    """
    if not leader_points or len(leader_points) < 1:
        return (0, 0, 0, 0)
    balloon_pt = leader_points[-1]          # DWG 球标端点
    cx, cy = point_to_px(T, balloon_pt)
    half = box_size_px // 2
    return expand((cx - half, cy - half, cx + half, cy + half),
                  pad=10, max_size=(T["pw"], T["ph"]))


def roi_for_table(T: dict, table_insert_bbox: Tuple[float, float, float, float],
                  pad_ratio: float = 0.05) -> Tuple[int, int, int, int]:
    """明细表块 bbox → 像素裁剪框（按比例扩 padding）。

    明细表的块名通常含 bom/spec/明细，cad_dxf.py 已经算出了它的 bbox。
    pad_ratio=0.05 → 四周各扩 5%（防止裁漏标题行/尾部统计行）。
    """
    px_bbox = bbox_to_px(T, table_insert_bbox, pad=0)
    if px_bbox == (0, 0, 0, 0):
        return px_bbox
    bw = px_bbox[2] - px_bbox[0]
    bh = px_bbox[3] - px_bbox[1]
    pad_px = int(max(bw, bh) * pad_ratio)
    return expand(px_bbox, pad_px, max_size=(T["pw"], T["ph"]))


def roi_for_titleblock(T: dict, tb_insert_bbox: Tuple[float, float, float, float],
                       pad_ratio: float = 0.1) -> Tuple[int, int, int, int]:
    """标题栏块 bbox → 像素裁剪框。通常在图框右下角，扩 10%。"""
    return roi_for_table(T, tb_insert_bbox, pad_ratio=pad_ratio)


def clip_image(png_path: str, roi: Tuple[int, int, int, int],
               out_path: Optional[str] = None):
    """裁剪 PNG 里 ROI 区域，返回 (裁剪后的 numpy 数组, out_path)。
    roi=(x0,y0,x1,y1) 是像素坐标（y 向下）。

    返回 (numpy.ndarray 或 None, out_path 或 None)。失败返回 (None, None)，不抛。
    """
    try:
        from PIL import Image
        import numpy as np
        img = Image.open(png_path).convert("RGB")
        arr = np.array(img)
        x0, y0, x1, y1 = roi
        if x1 <= x0 or y1 <= y0:
            return None, None
        # PIL crop 用 (left, top, right, bottom) — 和我们的 roi 格式一致
        cropped = img.crop((x0, y0, x1, y1))
        if out_path:
            cropped.save(out_path)
        return np.array(cropped), out_path
    except Exception:                                          # noqa: BLE001
        return None, None
