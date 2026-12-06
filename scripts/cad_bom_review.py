"""离线 DWG/DXF → 待审核 BOM；不会访问模型服务或写数据库/ERP。

python scripts/cad_bom_review.py drawing.dwg --output-dir outputs/review
python scripts/cad_bom_review.py drawing.dwg --llm-json model.json --strict
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def run(source, output_dir, llm_json=None):
    from business_logic.biz_cad_bom_export import export_report
    from business_logic.biz_cad_bom_quality import (
        deduplicate_ai_parts,
        parts_from_records,
        validate_parts,
        drawing_quality,
    )

    source = Path(source).resolve()
    if source.suffix.lower() not in {".dwg", ".dxf"}:
        raise ValueError("仅支持 DWG/DXF")
    if not source.is_file():
        raise FileNotFoundError(source)
    os.environ.setdefault("CAD_BOM_NO_DB_DICT", "1")
    from backend.cad_parser import analyze

    warnings = []

    class Capture(logging.Handler):
        def emit(self, record):
            warnings.append(record.getMessage())

    handler = Capture(level=logging.WARNING)
    logger = logging.getLogger("ezdxf")
    logger.addHandler(handler)
    transcript = io.StringIO()
    try:
        with contextlib.redirect_stdout(transcript):
            analysis = analyze(str(source), use_ai=False)
    finally:
        logger.removeHandler(handler)
    metadata = {
        "source": str(source),
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "reader": analysis.get("layer1_reader"),
        "frames": len(analysis.get("frames") or []),
        "source_unit": (analysis.get("raw") or {}).get("units"),
        "unit_gaps": analysis.get("unit_gaps") or [],
        "reader_warnings": warnings,
        "note": "这是图面明示信息的待审核清单。尺寸标注/重复视图不是完整拆单依据；字段校验不等于生产放行。",
    }
    attrs = analysis.get("attributes") or []
    # 优先真表格；设计标注只作缺表格时的候选，不与真表重复计数。
    has_table = any(str(row.get("name") or "").strip() and row.get("qty") is not None
                    for row in attrs if isinstance(row, dict))
    records = attrs if has_table else analysis.get("design_bom_rows") or []
    parts = parts_from_records(records, "attrib" if has_table else "design_text")
    if llm_json:
        model_path = Path(llm_json)
        records = json.loads(model_path.read_text(encoding="utf-8-sig"))
        model_parts = parts_from_records(records, "ai")
        # 模型独立输出作为一个替代审稿版本，避免与矢量行叠加双计。
        parts = deduplicate_ai_parts(model_parts)
        metadata["llm_json"] = str(model_path.resolve())
        metadata["llm_json_sha256"] = hashlib.sha256(
            model_path.read_bytes()
        ).hexdigest()
    # 与主链路复用同一归框规则；来源坐标不能跨框给部件补尺寸或数量。
    from backend.cad_ai import _frame_idx_min_of
    from business_logic.biz_cad_recognize import _tag_parts_by_frame

    frames = analysis.get("frames") or []
    for part in parts:
        raw = part["extra_json"]["cad_bom"].get("raw") or {}
        index = _frame_idx_min_of(raw.get("pos"), frames)
        if index is not None:
            part["frame_idx"] = index
    _tag_parts_by_frame(
        parts, {"frames": frames, "multi_products": analysis.get("products") or []}
    )
    parts, report = validate_parts(parts)
    report, metadata = drawing_quality(report, analysis, metadata)
    drawing_issues = list(warnings)
    if metadata["unit_gaps"]:
        drawing_issues.append("部分图框的尺寸/单位尚需复核，详见 meta.unit_gaps")
    if not parts:
        drawing_issues.append(
            "未提取到可审核部件；需要补充明细表或人工拆单，不能视为部件数为零"
        )
    if drawing_issues:
        report["checks_passed"] = False
    report["drawing_issues"] = drawing_issues
    paths = export_report(parts, report, metadata, output_dir)
    Path(output_dir, "parser.log").write_text(transcript.getvalue(), encoding="utf-8")
    return report, paths


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument(
        "--output-dir", type=Path, default=ROOT / "outputs" / "cad_bom_review"
    )
    parser.add_argument(
        "--llm-json",
        type=Path,
        help="按项目提示词生成的 JSON 数组，离线验证；不调用模型",
    )
    parser.add_argument(
        "--strict", action="store_true", help="字段或图纸存在待确认项时返回退出码2"
    )
    args = parser.parse_args(argv)
    try:
        report, paths = run(args.source, args.output_dir, args.llm_json)
    except (OSError, TypeError, ValueError, RuntimeError, ImportError) as error:
        print(f"解析失败：{type(error).__name__}: {error}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "rows": report["rows"],
                "review_rows": report["review_rows"],
                "checks_passed": report["checks_passed"],
                "production_released": False,
                "files": [str(p.resolve()) for p in paths],
            },
            ensure_ascii=False,
        )
    )
    return 2 if args.strict and not report["checks_passed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
