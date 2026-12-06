# -*- coding: utf-8 -*-
"""单张产品图 / 效果图的几何预处理：轮廓、像素框、整体尺寸估算。

为什么要有这一层
----------------
图片不是工程图：没有图框、比例尺、尺寸标注。VLM 能猜出「大概是什么、由哪些件组成」，
但**不能**从像素里稳定给出长宽高；而 BOM / 总装示意图需要的是三个确定的数。

本模块只做「可从像素确定的部分」：
    · 前景轮廓（最大连通体，归一化多边形，给前端叠图）；
    · 像素包围盒 / 宽高比 / 填充率（判断图里到底有没有一个完整产品）；
    · 轮廓剪影 + 标注图落盘。

尺寸部分单独由 `estimate_overall` 处理：优先采信 VLM 的品类先验（例如三人位沙发），
没有就给品类常规值；所有结果都带 `estimated=True` 和 `confidence`，绝不冒充实测。
单张照片无法恢复绝对尺度，这是物理限制；要精确必须给参考尺寸（后续可加标定）。
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional

import cv2
import numpy as np


# 品类常规尺寸（长 × 深 × 高，mm）。来源：家具行业常见成品外廓，只作为「冷启动先验」，
# 不作为精确值；用户给参考尺寸或工程图标注时，下面的 estimate_overall 会优先用那些值。
_CATEGORY_PRIORS = (
    (("三人", "3人", "三座"), (2100, 950, 850), "三人位沙发"),
    (("双人", "2人", "两座"), (1700, 950, 850), "双人位沙发"),
    (("单人", "1人", "单座", "休闲椅", "躺椅"), (1000, 900, 850), "单人沙发/休闲椅"),
    (("沙发", "sofa"), (1800, 900, 850), "沙发"),
    (("床", "bed"), (2000, 1800, 500), "床"),
    (("餐桌", "table"), (1600, 900, 750), "餐桌"),
    (("椅", "chair"), (450, 500, 900), "椅"),
    (("柜", "cabinet", "wardrobe"), (1200, 550, 1800), "柜类"),
    (("茶几", "coffee"), (1200, 600, 450), "茶几"),
)


def _imread(path: str) -> Optional[np.ndarray]:
    """支持中文路径的图片读取。"""
    try:
        data = np.fromfile(path, dtype=np.uint8)
        if data.size == 0:
            return None
        return cv2.imdecode(data, cv2.IMREAD_COLOR)
    except Exception:  # noqa: BLE001
        return None


def _imwrite(path: str, image: np.ndarray) -> bool:
    try:
        ext = os.path.splitext(path)[1] or ".png"
        ok, buf = cv2.imencode(ext, image)
        if not ok:
            return False
        buf.tofile(path)
        return True
    except Exception:  # noqa: BLE001
        return False


def _corners_are_background(mask: np.ndarray, k: float = 0.06) -> bool:
    """四角是否都为背景 —— 区分「白底产品图」与「实景照片」的唯一可靠判据。

    ★ 2026-11-27（用户实报「3D 跟图片不像、轮廓都没」）：`图片1.png` 是室内实景
      拍照（地板/墙/窗/背景杂物），色差法把整张图都判成前景，兜底分支又返回
      `np.ones*255`，于是「轮廓」= 画布矩形（bbox_px 恰好 1536×921、fill_ratio
      0.76 看起来还挺像真的）。下游拿这个矩形轮廓去拉伸，3D 只能得到一块板。

      白底产品图的四角必然是背景；实景照片的四角是墙/地板（前景）。这个判据
      比「填充率」「与背景色差」都稳，因为后者在杂背景上全图命中。
    """
    h, w = mask.shape[:2]
    kh = max(3, int(h * k))
    kw = max(3, int(w * k))
    for ys, xs in ((slice(0, kh), slice(0, kw)),
                   (slice(0, kh), slice(w - kw, w)),
                   (slice(h - kh, h), slice(0, kw)),
                   (slice(h - kh, h), slice(w - kw, w))):
        if float((mask[ys, xs] > 0).mean()) > 0.5:
            return False
    return True


def _mask_plausible(mask: Optional[np.ndarray]) -> bool:
    """掩码是否「像一个产品」而不是「整张画布」。"""
    if mask is None:
        return False
    h, w = mask.shape[:2]
    ratio = float((mask > 0).sum()) / float(h * w)
    if ratio < 0.02 or ratio > 0.97:
        return False
    if not _bbox_not_touching_border(mask):
        return False
    return _corners_are_background(mask)


def _foreground_mask(img: np.ndarray) -> Optional[np.ndarray]:
    """估前景：白底产品图优先用颜色/明度分离，复杂背景再退回色差 + GrabCut。

    返回 None 表示**分不出来**。绝不返回「全屏前景」—— 那会把整张画布当产品轮廓，
    是比没有轮廓更糟的假数据（下游会当真轮廓去建 3D）。
    """
    h, w = img.shape[:2]
    border = max(6, int(min(h, w) * 0.035))
    strips = np.concatenate([
        img[:border, :, :].reshape(-1, 3),
        img[-border:, :, :].reshape(-1, 3),
        img[:, :border, :].reshape(-1, 3),
        img[:, -border:, :].reshape(-1, 3),
    ])
    bg = np.median(strips, axis=0)
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    bg_hsv = cv2.cvtColor(np.uint8([[bg]]), cv2.COLOR_BGR2HSV)[0, 0]
    bg_s, bg_v = int(bg_hsv[1]), int(bg_hsv[2])

    # 白底/浅底产品图：背景低饱和高亮，产品通常有颜色或比背景暗；
    # 不能只用「与背景色差」——那样会把浅灰投影一起算进轮廓（实测沙发上沿被抬到画布边缘）。
    if bg_v >= 200 and bg_s <= 30:
        color_mask = (((hsv[:, :, 1] > 28) & (hsv[:, :, 2] < 250))
                      | (gray < 120)).astype(np.uint8) * 255
        color_mask = cv2.morphologyEx(color_mask, cv2.MORPH_CLOSE,
                                      cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)))
        color_mask = cv2.morphologyEx(color_mask, cv2.MORPH_OPEN,
                                      cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)))
        if _mask_plausible(color_mask):
            return color_mask

    dist = np.linalg.norm(img.astype(np.float32) - bg.reshape(1, 1, 3), axis=2)
    # 复杂背景：色差法先圈大致区域，再让 GrabCut 收边。
    thr = max(22.0, float(np.percentile(dist, 25)) * 1.8)
    diff_mask = (dist > thr).astype(np.uint8) * 255
    diff_mask = cv2.morphologyEx(diff_mask, cv2.MORPH_CLOSE,
                                 cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)))
    diff_mask = cv2.morphologyEx(diff_mask, cv2.MORPH_OPEN,
                                 cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)))
    if _mask_plausible(diff_mask):
        return diff_mask

    try:
        rect = (max(2, int(w * 0.02)), max(2, int(h * 0.02)),
                max(4, int(w * 0.96)), max(4, int(h * 0.96)))
        grab = np.zeros((h, w), np.uint8)
        bgd, fgd = np.zeros((1, 65), np.float64), np.zeros((1, 65), np.float64)
        cv2.grabCut(img, grab, rect, bgd, fgd, 3, cv2.GC_INIT_WITH_RECT)
        grab_mask = np.where((grab == cv2.GC_FGD) | (grab == cv2.GC_PR_FGD), 255, 0).astype(np.uint8)
        grab_mask = cv2.morphologyEx(grab_mask, cv2.MORPH_CLOSE,
                                     cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7)))
        combined = cv2.bitwise_or(diff_mask, grab_mask)
        if _mask_plausible(combined):
            return combined
    except Exception:  # noqa: BLE001
        pass
    return None


def _bbox_not_touching_border(mask: np.ndarray) -> bool:
    h, w = mask.shape[:2]
    ys, xs = np.where(mask > 0)
    if len(xs) == 0:
        return False
    return bool(xs.min() > 1 and ys.min() > 1 and xs.max() < w - 2 and ys.max() < h - 2)


def _largest_object(mask: np.ndarray) -> Optional[np.ndarray]:
    cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return None
    return max(cnts, key=cv2.contourArea)


def _category_prior(text: str):
    low = str(text or "").lower()
    for keys, dims, label in _CATEGORY_PRIORS:
        if any(str(k).lower() in low for k in keys):
            return dims, label
    return (1600, 700, 800), "通用家具"


def _positive(v):
    try:
        f = float(v)
        return f if f > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def _overall_from_hint(hint: Any) -> Optional[tuple]:
    if not isinstance(hint, dict):
        return None
    for keys in (("length_mm", "depth_mm", "height_mm"),
                 ("length", "depth", "height"),
                 ("L", "W", "H"), ("l", "w", "h")):
        vals = tuple(_positive(hint.get(k)) for k in keys)
        if any(vals):
            return vals
    return None


def estimate_overall(category: str = "", hint: Any = None) -> Dict[str, Any]:
    """整体外廓尺寸：VLM 有结构化值优先；否则按品类常规先验。

    单张图片没有比例尺，无法仅凭像素恢复绝对尺寸；返回 `estimated=True` 是硬约束。
    """
    hint_dims = _overall_from_hint(hint)
    prior, label = _category_prior(category)
    source = "vlm_prior"
    confidence = "中"
    if hint_dims:
        dims = hint_dims
        source = "vlm"
        if isinstance(hint, dict) and str(hint.get("confidence") or "").strip() in ("高", "中", "低"):
            confidence = str(hint.get("confidence")).strip()
    else:
        dims = prior
        confidence = "低" if category else "低"
    # 任何来源都要过一道物理护栏，防止模型把 650 当 6500 或把 0 当尺寸。
    dims = tuple(max(50.0, min(6000.0, v)) if v else 0.0 for v in dims)
    return {
        "length_mm": round(dims[0], 1),
        "depth_mm": round(dims[1], 1),
        "height_mm": round(dims[2], 1),
        "source": source,
        "confidence": confidence,
        "estimated": True,
        "prior_label": label,
        "note": ("单张照片无绝对比例尺；尺寸按%s常规外廓%s估算，需实测/参考尺寸校准"
                % (label, " / VLM 品类先验" if source == "vlm" else "")),
    }


def _dimension_label(v: float) -> str:
    return ("%d" % round(v)) if v else "?"


def _draw_annotated(img: np.ndarray, polygon: np.ndarray, bbox, overall: dict,
                    category: str) -> np.ndarray:
    out = img.copy()
    cv2.polylines(out, [polygon], True, (34, 197, 94), 3, cv2.LINE_AA)
    x, y, w, h = bbox
    cv2.rectangle(out, (x, y), (x + w, y + h), (37, 99, 235), 2)
    l, d, hh = (overall.get("length_mm") or 0, overall.get("depth_mm") or 0,
                overall.get("height_mm") or 0)
    font = cv2.FONT_HERSHEY_SIMPLEX
    scale = max(0.5, min(1.0, out.shape[1] / 1400.0))
    thick = max(1, int(scale * 2))
    # 顶部：品类 + 长；左侧：高；底部：深。标签全部留画布内，避免中文/尺寸互相压住。
    top_y = max(22, y - 12)
    label_x = max(8, x + 4)
    if category:
        cv2.putText(out, category[:28], (label_x, max(18, top_y - 24)),
                    font, scale * 0.9, (15, 23, 42), thick, cv2.LINE_AA)
    cv2.putText(out, "L %s mm (est)" % _dimension_label(l), (label_x, top_y),
                font, scale, (37, 99, 235), thick, cv2.LINE_AA)
    hx = x - 150 if x > 170 else x + 8
    cv2.putText(out, "H %s mm" % _dimension_label(hh), (hx, y + max(30, h // 2)),
                font, scale, (37, 99, 235), thick, cv2.LINE_AA)
    cv2.putText(out, "D %s mm (est)" % _dimension_label(d),
                (label_x, min(out.shape[0] - 10, y + h + 28)),
                font, scale, (37, 99, 235), thick, cv2.LINE_AA)
    return out


def analyze(path: str, category: str = "", overall_hint: Any = None,
            out_dir: str = "") -> Dict[str, Any]:
    """生成轮廓 / 剪影 / 标注图，并返回可直接序列化的几何摘要。"""
    img = _imread(path)
    if img is None:
        raise ValueError("图片读取失败：%s" % path)
    h, w = img.shape[:2]
    # 大图先缩到 1600，轮廓坐标按原图比例回算；剪影/标注保持缩略尺寸，避免写 8K 大图。
    max_side = 1600
    scale = min(1.0, float(max_side) / float(max(h, w)))
    work = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA) if scale < 1 else img.copy()
    wh, ww = work.shape[:2]
    mask = _foreground_mask(work)
    contour = _largest_object(mask) if mask is not None else None
    valid, reason = False, ""
    if mask is None:
        reason = ("未能从图片分离出产品前景：背景过杂（实景照片/地面墙面与产品连成一片）。"
                  "轮廓提取需要白底产品图；尺寸仍按品类先验估算。")
    elif contour is None:
        reason = "未找到闭合产品轮廓；尺寸仍按品类先验估算。"
    else:
        area = float(cv2.contourArea(contour))
        if area < 0.015 * float(wh * ww):
            contour = None
            reason = ("产品轮廓只占画布 %.1f%%，面积过小无法提取；尺寸仍按品类先验估算。"
                      % (100.0 * area / float(wh * ww)))
        else:
            valid = True
    overall = estimate_overall(category=category, hint=overall_hint)

    out_dir = out_dir or os.path.join(os.path.dirname(path), "ai_geometry")
    os.makedirs(out_dir, exist_ok=True)
    overlay_path = os.path.join(out_dir, "ai_outline.png")
    silhouette_path = os.path.join(out_dir, "ai_silhouette.png")
    json_path = os.path.join(out_dir, "ai_geometry.json")

    contour_norm, bbox_norm, bbox_px = [], {}, {}
    ratio = fill_ratio = 0.0
    if valid:
        # 轮廓向外扩 2px，避免描边压住产品边缘。
        mask = np.zeros((wh, ww), np.uint8)
        cv2.drawContours(mask, [contour], -1, 255, thickness=cv2.FILLED)
        mask = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)), iterations=1)
        x, y, bw, bh = cv2.boundingRect(contour)
        eps = max(1.0, 0.002 * cv2.arcLength(contour, True))
        approx = cv2.approxPolyDP(contour, eps, True).reshape(-1, 2)
        ratio = float(bw) / float(bh) if bh else 0.0
        fill_ratio = float(cv2.contourArea(contour)) / float(bw * bh) if bw and bh else 0.0
        # 坐标回原图（前端只用来画叠图；存归一化坐标最稳）
        contour_norm = [[round(float(px) / ww, 6), round(float(py) / wh, 6)]
                        for px, py in approx.tolist()]
        bbox_norm = {"x": round(x / ww, 6), "y": round(y / wh, 6),
                     "w": round(bw / ww, 6), "h": round(bh / wh, 6)}
        bbox_px = {"x": int(x), "y": int(y), "w": int(bw), "h": int(bh)}
        annotated = _draw_annotated(work, cv2.approxPolyDP(contour, eps * 2, True),
                                    (x, y, bw, bh), overall, category)
        _imwrite(overlay_path, annotated)
        rgba = cv2.cvtColor(work, cv2.COLOR_BGR2BGRA)
        rgba[:, :, 3] = mask
        _imwrite(silhouette_path, rgba)

    result = {
        "ok": True,
        "source_image": os.path.abspath(path),
        "image_width": w,
        "image_height": h,
        "work_width": ww,
        "work_height": wh,
        # ★ 2026-11-27：轮廓分不出来时**不产假轮廓**。旧实现兜底返回全屏前景，
        #   实景照片会得到「bbox = 整个画布」的矩形轮廓，下游当真轮廓去建 3D，
        #   结果是一块板 —— 这正是用户报的「轮廓都没」。现在如实标记。
        "contour_valid": bool(valid),
        "contour_reason": reason or "",
        "bbox_px": bbox_px,
        "bbox_norm": bbox_norm,
        "contour_norm": contour_norm,
        "aspect_wh": round(ratio, 4),
        "fill_ratio": round(fill_ratio, 4),
        "category": category or overall.get("prior_label") or "",
        "overall": overall,
        "estimated": True,
        "outline_path": os.path.abspath(overlay_path) if valid else "",
        "silhouette_path": os.path.abspath(silhouette_path) if valid else "",
        "json_path": os.path.abspath(json_path),
        "note": overall.get("note"),
    }
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    return result


def front_profile_mm(geom: Optional[dict], width_mm: float = 0.0,
                     height_mm: float = 0.0) -> Optional[dict]:
    """可信轮廓 → **正视剖面**（X-Z，mm，原点左下），供 3D 拉伸使用。

    只认 `contour_valid=True` 的几何：不可信轮廓（画布矩形）在这里被直接拒绝，
    下游回退到品类先验剖面，绝不拿假轮廓建 3D。

    调用方给 width_mm/height_mm 时按该尺寸缩放；不给就用 overall 的长/高。
    图片屏幕坐标 y 向下 → 剖面 z 向上，必须翻转。

    ★ 归一化基准是**产品包围盒**（bbox_norm）而不是整张画布：轮廓在画布里通常只占
      一部分（合成测试图占 67%×65%），按画布缩放会得到 1400×552 这种「比产品小一圈」
      的剖面。产品外形 = 产品 bbox 本身，必须让轮廓填满 W×H。
    """
    if not isinstance(geom, dict) or not geom.get("contour_valid"):
        return None
    cn = geom.get("contour_norm") or []
    if len(cn) < 3:
        return None
    overall = geom.get("overall") or {}
    W = float(width_mm or overall.get("length_mm") or 0.0)
    H = float(height_mm or overall.get("height_mm") or 0.0)
    if W <= 0 or H <= 0:
        return None
    bb = geom.get("bbox_norm") or {}
    try:
        bx, by = float(bb.get("x") or 0.0), float(bb.get("y") or 0.0)
        bwd, bht = float(bb.get("w") or 0.0), float(bb.get("h") or 0.0)
    except (TypeError, ValueError):
        return None
    if bwd <= 1e-9 or bht <= 1e-9:
        return None
    # ★ 视角闸门：轮廓宽高比与产品 W:H 差太远 = 这张图不是正视/正投影（3/4 实景、
    #   俯拍 …）。直接把斜视角轮廓按 W×H 拉伸会把沙发拉成「长胖的板」，
    #   宁可不给轮廓（回退品类先验剖面），也不能给出一个方向错的形状。
    try:
        aspect_img = float(geom.get("aspect_wh") or 0.0)
    except (TypeError, ValueError):
        aspect_img = 0.0
    if aspect_img > 0:
        aspect_prod = W / H
        if abs(aspect_img - aspect_prod) / aspect_prod > 0.40:
            return None
    pts = []
    for q in cn:
        try:
            u, v = float(q[0]), float(q[1])
        except (TypeError, ValueError, IndexError):
            return None
        pts.append([(u - bx) / bwd * W, (1.0 - (v - by) / bht) * H])
    if len(pts) < 3:
        return None
    from common.part_profile import from_points
    return from_points(pts, source="image_contour")


def load_geometry(out_dir: str) -> Optional[dict]:
    path = os.path.join(out_dir, "ai_geometry.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None
