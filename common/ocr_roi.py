# -*- coding: utf-8 -*-
"""ocr_roi —— 对图框 PNG 做「关键区域裁剪 + OCR」，产出结构化文本。

解决的问题（2026-11-03 用户实报）：
  VLM 要读 6 张图，但只喂了 4 张（Top-N 面积排序掉了小图框）；
  而且整页渲染给 VLM，它要在密密麻麻的图面上"看到"球标号、名称、规格，
  相当于让人在 1 米外看手机屏幕上的 Excel 表格 —— 大部分细节看不见。

方案：**先从矢量坐标算出关键区域像素裁剪框** → **只渲关键区域** → **OCR** →
  **把 OCR 结果当 VLM prompt 上下文**。VLM 不再"从零看图"，而是"看图 + 看 OCR 参考答案 + 校验补缺"。

关键区域：
  · 球标区（leader 引线端点 → 中心裁剪框）
  · 明细表区（块 bbox → 整块裁剪框，可降采样）
  · 标题栏区（titleblock 块 bbox）
  · 剖面规格表（profile 区域，DWG 里是右下角带状区域）

OCR 引擎复用 pdf_vector_facts.py 的 RapidOCR（单例），避免多份初始化。

返回结构化字典：
{
    "balloons": [{"label": "1", "cx": 2000, "cy": 1333, "roi": (1930,1263,2070,1403),
                  "ocr": "1 侧板 18mm", "score": 0.92}],
    "table": {"roi": (0,2285,4000,2666), "ocr_lines": ["1 侧板 Q235 18×1200×3000", ...]},
    "title": {"roi": ..., "ocr_fields": {"drawing_no": "WPDZ-2022-12", "product": "电视柜", ...}}
}
"""
import time
from typing import Optional, List, Tuple


# OCR 引擎惰性单例（和 pdf_vector_facts 共用同一份）
_ENGINE = None


def _ocr_engine():
    """复用 pdf_vector_facts 单例 RapidOCR。缺依赖抛 RuntimeError（调用方降级）。"""
    global _ENGINE
    if _ENGINE is not None:
        return _ENGINE
    try:
        from backend.pdf_vector_facts import ocr_engine as _impl
        _ENGINE = _impl()
        return _ENGINE
    except Exception as exc:                                    # noqa: BLE001
        raise RuntimeError("OCR 不可用：%s: %s" % (type(exc).__name__, exc))


def _ocr_array(eng, arr):
    """对 numpy 数组 OCR → 简化条目 [{t,x0,y0,x1,y1,s}]。
    复用 pdf_vector_facts._ocr_array 的输出格式，保证兼容。"""
    try:
        from backend.pdf_vector_facts import _ocr_array as _impl
        import numpy as np
        return _impl(eng, arr, 1.0, np)
    except Exception:
        return []


def ocr_png_roi(png_path: str, roi: Tuple[int, int, int, int],
                zoom: float = 2.0, min_score: float = 0.5):
    """裁 PNG 的 ROI 区域并 OCR。

    参数：
      png_path —— 图框 PNG 路径（_recs[i]["file"]）
      roi      —— (x0, y0, x1, y1) 像素裁剪框
      zoom     —— OCR 前放大倍数（小字多放几倍）
      min_score —— 置信度阈值

    返回 OCR 条目列表 [{t, x0, y0, x1, y1, s}]；裁剪/OCR 失败返回 []。
    """
    try:
        from PIL import Image
        import numpy as np
        eng = _ocr_engine()

        img = Image.open(png_path).convert("RGB")
        arr_full = np.array(img)
        x0, y0, x1, y1 = roi
        if x1 <= x0 or y1 <= y0 or x1 > arr_full.shape[1] or y1 > arr_full.shape[0]:
            return []
        arr = arr_full[y0:y1, x0:x1]
        if arr.size == 0:
            return []

        # 裁剪区域放大（RapidOCR det_rec 默认缩图但细节多放大更准）
        if zoom and zoom > 1.0:
            h, w = arr.shape[:2]
            arr = np.array(Image.fromarray(arr).resize(
                (int(w * zoom), int(h * zoom)), Image.LANCZOS))

        items = _ocr_array(eng, arr)
        # 坐标转回原图坐标系
        for it in items:
            it["x0"] = it.get("x0", 0) / zoom + x0
            it["y0"] = it.get("y0", 0) / zoom + y0
            it["x1"] = it.get("x1", 0) / zoom + x0
            it["y1"] = it.get("y1", 0) / zoom + y0
        return items
    except Exception:                                          # noqa: BLE001
        return []


# ============================ 高层：整图框 OCR 编排 ============================

def ocr_frame_key_regions(
    png_path: str,
    frame_bbox: Tuple[float, float, float, float],
    px_size: Tuple[int, int],
    leaders: Optional[List[dict]] = None,
    table_inserts: Optional[List[dict]] = None,
    titleblock_inserts: Optional[List[dict]] = None,
    log: Optional[list] = None,
) -> dict:
    """对一张图框 PNG 做关键区域裁剪 OCR，返回结构化字典。

    这是**主入口函数**：从图框 DWG bbox + 渲染像素尺寸 → frame_roi 映射 →
    各关键区域裁剪 → OCR → 结构化输出。

    参数：
      png_path             —— 图框 PNG 路径
      frame_bbox           —— DWG 模型空间图框 bbox (x0,y0,x1,y1)
      px_size              —— PNG 像素 (w, h)
      leaders              —— 引线列表（cad_dxf.py 原始结构），取 .points[-1] 作球标坐标
      table_inserts        —— 明细表块列表，取 .bbox 作裁剪框
      titleblock_inserts   —— 标题栏块列表，取 .bbox 作裁剪框

    返回 dict {"balloons", "table", "title", "log"}；所有键都可能为空。
    任何内部失败不影响调用方（OCR 失败 = 对应键为空，不是整个解析失败）。
    """
    from common.frame_roi import (
        frame_transform, roi_for_balloon, roi_for_table, roi_for_titleblock,
    )

    _log = log if log is not None else []
    t0 = time.time()
    result = {"balloons": [], "table": [], "title": []}

    # 1. 构建坐标映射
    try:
        T = frame_transform(frame_bbox, px_size)
    except Exception as exc:                                  # noqa: BLE001
        _log.append(f"[ocr_roi] 坐标映射失败: {exc}")
        return result
    _log.append(f"[ocr_roi] 图框映射: {frame_bbox} → px{px_size} ({T['sx']:.4f} px/DWG单位)")

    # 2. 球标区（从引线端点裁剪）
    balloon_rois = []
    if leaders:
        for lidx, ld in enumerate(leaders):
            pts = ld.get("points") or []
            if len(pts) < 2:
                continue
            roi = roi_for_balloon(T, pts, box_size_px=120)
            if roi == (0, 0, 0, 0):
                continue
            balloon_rois.append((lidx, roi, pts[-1]))

    if balloon_rois:
        _log.append(f"[ocr_roi] 球标裁剪 {len(balloon_rois)} 个引线端点")
        for lidx, roi, dwg_pt in balloon_rois:
            items = ocr_png_roi(png_path, roi, zoom=3.0)
            # 取置信度最高的条目当球标号
            best = None
            best_score = 0.0
            for it in items:
                s = float(it.get("s", 0) or 0)
                if s > best_score:
                    best_score = s
                    best = it
            label = (best.get("t") if best else "") or ""
            result["balloons"].append({
                "leader_idx": lidx,
                "dwg_pt": list(dwg_pt),
                "roi": roi,
                "label": label.strip(),
                "score": round(best_score, 3),
                "all_ocr": [{"t": it.get("t", ""), "s": round(float(it.get("s", 0)), 3)}
                            for it in items],
            })
        labels = [b["label"] for b in result["balloons"] if b["label"]]
        _log.append(f"[ocr_roi] 球标 OCR 完成（{time.time()-t0:.1f}s）: {len(labels)} 个有标号 → {labels[:10]}")

    # 3. 明细表（块 bbox 裁剪）
    if table_inserts:
        for ins in table_inserts:
            bb = ins.get("bbox")
            if not bb:
                continue
            roi = roi_for_table(T, bb)
            if roi == (0, 0, 0, 0):
                continue
            _log.append(f"[ocr_roi] 明细表块 {ins.get('name')}: DWG bbox={bb} → ROI={roi}")
            items = ocr_png_roi(png_path, roi, zoom=2.0)
            result["table"].append({
                "block_name": ins.get("name", ""),
                "dwg_bbox": bb,
                "roi": roi,
                "ocr_items": [{"t": it.get("t", ""), "s": round(float(it.get("s", 0)), 3),
                               "y0": round(float(it.get("y0", 0)), 0)}
                              for it in items],
            })

    # 4. 标题栏（块 bbox 裁剪）
    if titleblock_inserts:
        for ins in titleblock_inserts:
            bb = ins.get("bbox")
            if not bb:
                continue
            roi = roi_for_titleblock(T, bb)
            if roi == (0, 0, 0, 0):
                continue
            _log.append(f"[ocr_roi] 标题栏块 {ins.get('name')}: DWG bbox={bb} → ROI={roi}")
            items = ocr_png_roi(png_path, roi, zoom=4.0)   # 标题栏小字多放几倍
            result["title"].append({
                "block_name": ins.get("name", ""),
                "dwg_bbox": bb,
                "roi": roi,
                "ocr_items": [{"t": it.get("t", ""), "s": round(float(it.get("s", 0)), 3)}
                              for it in items],
            })

    # 没引线也没明细表也没标题栏 → 退化为整图 OCR（pdf_vector_facts 原来的路径）
    if not (balloon_rois or table_inserts or titleblock_inserts):
        _log.append("[ocr_roi] 图框里没引线/明细表/标题栏 → 跳过关键区域 OCR（交给整图 VLM）")

    _log.append(f"[ocr_roi] 关键区域 OCR 总耗时 {time.time()-t0:.1f}s")
    return result


# ============================ VLM 交叉校验 prompt 构造 ============================

def build_ocr_context_prompt(ocr_result: dict, max_items: int = 40) -> str:
    """把 ocr_frame_key_regions 结果拼成给 VLM 的上下文提示。

    VLM prompt 里插这段 → 让模型"先看 OCR 参考答案再看图"，
    而不是从零猜测球标号/明细表行。

    示例输出：
      --- OCR 关键区域识别（参考答案，可与图面交叉校验）---
      球标（引线端点裁剪）：
        1  侧板  Q235  18×1200×3000  (置信度 0.92)
        2  背板  Q235  12×900×2400   (置信度 0.88)
      明细表（BOM_SPEC 块裁剪）：
        y=2420  1  侧板  18mm  Q235  18×1200×3000
        y=2440  2  背板  12mm  Q235  12×900×2400
      标题栏（TITLE 块裁剪）：
        图号 WPDZ-2022-12
        产品 电视柜
    """
    parts = ["--- OCR 关键区域识别（参考答案，可与图面交叉校验）---"]

    # 球标
    balloons = ocr_result.get("balloons", [])
    if balloons:
        parts.append("球标（引线端点裁剪）：")
        for b in balloons[:max_items]:
            label = (b.get("label") or "").strip()
            conf = b.get("score", 0)
            extras = " ".join(e["t"] for e in (b.get("all_ocr") or [])[:3])
            parts.append(f"  {label or '?':>3}  {extras[:40]}  (置信度 {conf:.2f})")

    # 明细表（按 y0 排序近似行序）
    for tb in ocr_result.get("table", []):
        if tb.get("ocr_items"):
            parts.append(f"明细表（{tb.get('block_name', 'BOM')} 块裁剪）：")
            rows = sorted(tb["ocr_items"], key=lambda x: x.get("y0", 0))
            current_y = None
            for it in rows[:max_items]:
                y = round(it.get("y0", 0))
                if current_y is None or abs(y - current_y) > 40:
                    parts.append(f"  y={y}  {it['t'][:60]}")
                    current_y = y
                else:
                    parts[-1] += f"  {it['t'][:30]}"

    # 标题栏
    for tb in ocr_result.get("title", []):
        if tb.get("ocr_items"):
            parts.append(f"标题栏（{tb.get('block_name', 'TITLE')} 块裁剪）：")
            for it in tb["ocr_items"][:max_items]:
                parts.append(f"  {it['t'][:50]}")

    if len(parts) <= 1:
        return ""
    return "\n".join(parts)
