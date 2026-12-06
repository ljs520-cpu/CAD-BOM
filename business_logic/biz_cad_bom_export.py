"""可审计的 CAD BOM 交付文件；字段检查与生产放行状态分别输出。"""

from __future__ import annotations

import json
import math
import os
import tempfile
from pathlib import Path


def json_safe(value):
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    return value


def _atomic_write(destination, writer):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(
        prefix=".cad-bom-", suffix=destination.suffix, dir=destination.parent
    )
    os.close(fd)
    try:
        writer(Path(name))
        os.replace(name, destination)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def export_report(parts, report, metadata, directory):
    """写 JSON/Excel。Excel 外部文本强制为字符串，图纸备注不会变成公式。"""
    from openpyxl import Workbook

    directory = Path(directory)
    payload = json_safe({"meta": metadata, "quality": report, "parts": parts})
    json_path = directory / "bom_review.json"
    xlsx_path = directory / "bom_review.xlsx"
    _atomic_write(
        json_path,
        lambda p: p.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False),
            encoding="utf-8",
        ),
    )
    wb = Workbook()
    sheet = wb.active
    sheet.title = "BOM待审核"
    columns = [
        ("name", "名称"),
        ("part_no", "编号"),
        ("drawing_no", "来源图号"),
        ("spec", "规格尺寸(原文)"),
        ("material", "基材"),
        ("qty", "父阶数量"),
        ("unit", "单位"),
        ("parent", "父阶"),
        ("product_prefix", "产品"),
        ("remark", "备注"),
        ("confidence", "置信度"),
        ("_src", "来源"),
        ("supply_owner", "供货责任"),
        ("finish_approval", "颜色/饰面确认方式"),
        ("part_role", "板件角色"),
        ("candidate_id", "标注候选标识"),
    ]

    def append(ws, values):
        ws.append(values)
        for cell in ws[ws.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = "s"

    append(
        sheet, [label for _, label in columns] + ["复核状态", "复核原因", "原始证据"]
    )
    for part in payload["parts"]:
        raw = (part.get("extra_json") or {}).get("cad_bom", {}).get("raw", {})
        append(
            sheet,
            [part.get(key) for key, _ in columns]
            + [
                "待确认" if part.get("need_review") else "字段检查通过/待生产审核",
                "；".join(part.get("review_reasons") or []),
                json.dumps(raw, ensure_ascii=False),
            ],
        )
    gaps = wb.create_sheet("校验问题")
    append(gaps, ["行号", "问题码", "字段", "问题"])
    for issue in report["issues"]:
        append(gaps, [issue.get(k) for k in ("row", "code", "field", "message")])
    info = wb.create_sheet("解析说明")
    append(info, ["项目", "值"])
    for key, value in {
        **metadata,
        "checks_passed": report["checks_passed"],
        "production_released": False,
    }.items():
        append(
            info,
            [
                key,
                json.dumps(json_safe(value), ensure_ascii=False)
                if isinstance(value, (dict, list))
                else value,
            ],
        )
    for ws in wb:
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        for col in ws.columns:
            ws.column_dimensions[col[0].column_letter].width = min(
                65, max(14, max(len(str(c.value or "")) for c in col[:100]) + 2)
            )
    _atomic_write(xlsx_path, lambda p: wb.save(p))
    wb.close()
    return json_path, xlsx_path
