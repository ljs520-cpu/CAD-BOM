# -*- coding: utf-8 -*-
"""ocr_bridge —— 把 cad_dxf raw（leaders/inserts）和渲染 _recs 对接成 OCR 结果。

主链路集成点（一行调用，零依赖 parse 内部）：
  在 biz_cad_recognize._sem_provider() 渲完 _recs 之后、把 _imgs 喂给 VLM 之前，
  调 `ocr_bridge.run_ocr_for_recs(_recs, frames, cad_dxf_raw, log)` →
  返回每张图框的 OCR 关键区域识别结果，再拼成 prompt 上下文喂给 VLM。

参数：
  _recs       —— 渲染返回 [{"index","file","w","h","name"}]
  frames      —— analyze 出的图框列表（含 x0,y0,x1,y1 模型空间坐标）
  cad_dxf_raw —— cad_dxf 解析的完整字典（含 "leaders", "inserts", "texts" 等）
  log         —— 可选日志列表

返回 list of {
    "index": 0, "name": "总装图", "png": "xxx.png",
    "frame_bbox": (0,0,54000,36000), "px_size": (4000,2666),
    "ocr": {...},        # ocr_roi.ocr_frame_key_regions 返回的结构
}
"""
import os
from typing import Optional, List, Tuple


def _match_frame(rec: dict, frames: List[dict]) -> Optional[dict]:
    """_recs[i]["index"] 对应 frames[i]["index"]。找不到返回 None。"""
    idx = int(rec.get("index", -1))
    for f in frames or []:
        if int(f.get("index", f.get("i", -1))) == idx:
            return f
    return None


def _filter_inserts_by_name(inserts: List[dict], keywords: Tuple[str, ...]) -> List[dict]:
    """cad_dxf raw["inserts"] → 挑出块名含 bom/spec/frame/title 关键词的。"""
    out = []
    for ins in inserts or []:
        name = str(ins.get("name") or "").lower()
        if any(k.lower() in name for k in keywords) and ins.get("bbox"):
            out.append(ins)
    return out


def run_ocr_for_recs(
    recs: List[dict],
    frames: List[dict],
    cad_dxf_raw: Optional[dict] = None,
    log: Optional[List[str]] = None,
) -> List[dict]:
    """对渲染出的每张图框 PNG 做关键区域裁剪 OCR。

    任何内部失败（OCR 引擎不可用 / png 损坏 / 坐标映射异常）→ 该张跳过，
    返回条目里 ocr={}，不抛、不阻断主链路。

    cad_dxf_raw 为 None 或不含 leaders/inserts → 只返回空结构（无裁剪目标）。
    """
    _log = log if log is not None else []
    if not recs:
        return []

    from common.ocr_roi import ocr_frame_key_regions

    raw = cad_dxf_raw or {}
    leaders = raw.get("leaders") or []
    inserts = raw.get("inserts") or []
    table_inserts = _filter_inserts_by_name(inserts, ("bom", "spec", "明细"))
    tb_inserts = _filter_inserts_by_name(inserts, ("title", "图框", "标题", "会签"))

    _log.append(f"[ocr_bridge] 对接 cad_dxf raw: leaders={len(leaders)}  "
                f"inserts={len(inserts)} (table={len(table_inserts)} tb={len(tb_inserts)})  "
                f"→ 渲染图框 {len(recs)} 张")

    out = []
    for rec in recs:
        png = str(rec.get("file") or "")
        if not png or not os.path.isfile(png):
            continue
        frame = _match_frame(rec, frames)
        if not frame:
            continue
        try:
            fx0 = float(frame.get("x0", 0)); fy0 = float(frame.get("y0", 0))
            fx1 = float(frame.get("x1", 0)); fy1 = float(frame.get("y1", 0))
            if fx1 <= fx0 or fy1 <= fy0:
                continue
            px_w = int(rec.get("w", 0)); px_h = int(rec.get("h", 0))
            if px_w <= 0 or px_h <= 0:
                continue
        except Exception:                                      # noqa: BLE001
            continue

        # 只渲这张图框范围内的 leaders/inserts
        frame_leaders = [
            ld for ld in leaders
            if ld.get("points") and fx0 - 500 <= ld["points"][-1][0] <= fx1 + 500
            and fy0 - 500 <= ld["points"][-1][1] <= fy1 + 500
        ]
        frame_tables = [
            ins for ins in table_inserts
            if ins.get("bbox") and fx0 - 500 <= ins["bbox"][0] <= fx1 + 500
            and fy0 - 500 <= ins["bbox"][1] <= fy1 + 500
        ]
        frame_tbs = [
            ins for ins in tb_inserts
            if ins.get("bbox") and fx0 - 500 <= ins["bbox"][0] <= fx1 + 500
            and fy0 - 500 <= ins["bbox"][1] <= fy1 + 500
        ]

        ocr_result = ocr_frame_key_regions(
            png_path=png,
            frame_bbox=(fx0, fy0, fx1, fy1),
            px_size=(px_w, px_h),
            leaders=frame_leaders,
            table_inserts=frame_tables,
            titleblock_inserts=frame_tbs,
            log=_log,
        )

        out.append({
            "index": int(rec.get("index", -1)),
            "name": str(rec.get("name") or frame.get("name") or ""),
            "png": png,
            "frame_bbox": (fx0, fy0, fx1, fy1),
            "px_size": (px_w, px_h),
            "ocr": ocr_result,
        })

    return out
