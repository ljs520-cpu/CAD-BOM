# -*- coding: utf-8 -*-
"""OpenTakeoff 借鉴落地回归（2026-12-01）。

覆盖 6 个落地点里可独立验证的部分：
1. decision/withheld 协议；
2. 结构化证据；
3. 表实例索引 / TableIR bbox / 堆叠表 mask；
4. 表种门禁；
5. finish_takeoff 饰面清单；
6. 符号 sweep 阈值与负样本。
"""
import json

from business_logic.biz_row_origin import (
    set_decision, withhold, decision, withheld, D_ACCEPTED, D_MISSING)
from backend.cad_table_ir import build_table_ir
from backend.cad_table_kind import classify_table_kind, is_bom_table
from backend.cad_text import _extract_text_bom_by_header
from backend.cad_finish_takeoff import extract_finish_takeoff
from backend.cad_symbol_sweep import sweep_symbols, S_MATCHED, S_WITHHELD, S_NONE
from backend.cad_album import _parse_hw_page
from backend.biz_manual_confirm import parts_from_db_rows
from business_logic.biz_erp_code_match import match_rows, _name_key


def _texts(*rows):
    return [{"text": s, "pos": (x, y)} for x, y, s in rows]


def _tuples(*rows):
    return [(x, y, s) for x, y, s in rows]


def test_decision_protocol_field_withhold_keeps_row_visible():
    row = {"code": "MB-01", "qty": ""}
    set_decision(row, D_ACCEPTED, evidence=[{"text": "表头列读取"}])
    withhold(row, "qty", reason="图纸未给数量", status=D_MISSING)
    assert decision(row)["status"] == "withheld"
    assert withheld(row)[0]["field"] == "qty"
    assert row["extra_json"]["withheld"][0]["reason"] == "图纸未给数量"


def test_table_ir_cell_bbox_and_kind():
    ir = build_table_ir(_texts(
        (0, 200, "图号"), (300, 200, "名称"), (600, 200, "数量"),
        (0, 120, "MB-01"), (300, 120, "门板"), (600, 120, "2"),
    ))
    assert ir.table_kind == "bom"
    assert ir.region and ir.header_roles
    assert ir.rows[1][0].bbox[0] == 0.0


def test_table_kind_gates_hardware_legend_titleblock():
    hw = classify_table_kind(
        header_roles=[(0, "name"), (300, "qty")],
        header_texts=["五金配件", "数量"], row_count=8)
    legend = classify_table_kind(
        header_roles=[(0, "name")], header_texts=["材料图例", "颜色"], row_count=8)
    title = classify_table_kind(
        header_roles=[(0, "name")], header_texts=["图号", "比例", "日期"], row_count=2)
    assert hw["kind"] == "hardware" and not is_bom_table(hw["kind"])
    assert legend["kind"] == "legend" and not is_bom_table(legend["kind"])
    assert title["kind"] == "titleblock" and not is_bom_table(title["kind"])
    assert is_bom_table("unknown")


def test_text_header_reader_returns_stacked_tables():
    rows = []
    for base, code, name in ((300, "MB-01", "门板"), (100, "MB-02", "侧板")):
        rows += [(0, base, "图号"), (300, base, "名称"),
                 (700, base, "规格"), (1100, base, "数量")]
        rows += [(0, base - 60, code), (300, base - 60, name),
                 (700, base - 60, "600*400"), (1100, base - 60, "2")]
    out = _extract_text_bom_by_header(_tuples(*rows))
    assert {r["code"] for r in out} == {"MB-01", "MB-02"}
    assert len({r["_table"] for r in out}) == 2
    assert all(r["_table_kind"] == "bom" for r in out)
    assert all(r.get("field_evidence") for r in out)


def test_finish_takeoff_parses_rows_and_withholds_missing_qty():
    rows = _texts(
        (0, 200, "编号"), (300, 200, "饰面"), (700, 200, "位置"),
        (1100, 200, "规格"), (1500, 200, "数量"), (1900, 200, "单位"),
        (0, 150, "F-01"), (300, 150, "木饰面"), (700, 150, "客厅"),
        (1100, 150, "12mm"), (1500, 150, ""), (1900, 150, "m2"),
        (0, 100, "F-02"), (300, 100, "硬包"), (700, 100, "主卧"),
        (1100, 100, "皮革"), (1500, 100, "8"), (1900, 100, "m2"),
    )
    out, meta = extract_finish_takeoff({"texts": rows})
    assert meta["rows"] == 2
    f1 = next(r for r in out if r["code"] == "F-01")
    f2 = next(r for r in out if r["code"] == "F-02")
    assert f1["name"] == "木饰面" and f1["qty_pending"] is True
    assert [w["field"] for w in f1["withheld"]] == ["qty"]
    assert f2["qty"] == "8" and not withheld(f2)
    assert f2["field_evidence"]["name"][0]["bbox"][0] == 300.0


def test_finish_products_wrap_rows_into_product():
    from backend.cad_finish_takeoff import extract_finish_products
    rows = _texts(
        (0, 200, "编号"), (300, 200, "饰面"), (700, 200, "数量"),
        (0, 150, "F-01"), (300, 150, "木饰面"), (700, 150, "12"),
    )
    prods, meta = extract_finish_products(
        {"texts": rows}, [{"name": "A12-1", "x0": 0, "y0": 100,
                           "x1": 1000, "y1": 250}])
    assert prods and prods[0]["_finish_takeoff"] is True
    assert prods[0]["bom_policy"] == "finish_takeoff"
    assert prods[0]["rows"][0]["code"] == "F-01"


def test_finish_drawing_does_not_misread_furniture_bom():
    from backend.cad_finish_takeoff import looks_like_finish_drawing
    furniture = _texts(
        (0, 300, "名称"), (300, 300, "图号"), (600, 300, "材料"),
        (900, 300, "规格"), (1200, 300, "数量"), (1500, 300, "单位"),
        (0, 100, "名称"), (300, 100, "图号"), (600, 100, "材料"),
        (900, 100, "规格"), (1200, 100, "数量"), (1500, 100, "单位"),
    )
    assert looks_like_finish_drawing({"texts": furniture}) is False
    finish = _texts(
        (0, 300, "编号"), (300, 300, "饰面"), (700, 300, "位置"),
        (1100, 300, "数量"), (1500, 300, "单位"),
    )
    assert looks_like_finish_drawing({"texts": finish}) is True


def test_symbol_sweep_thresholds_and_negative_sample():
    ins = [
        {"block_name": "HINGE", "layer": "HW", "bbox": [0, 0, 80, 20],
         "attribs": {"型号": "A"}},
        {"block_name": "HINGE_X", "layer": "HW", "bbox": [0, 0, 80, 20],
         "attribs": {"型号": "A"}},
        {"block_name": "SOFA", "layer": "FURN", "bbox": [0, 0, 100, 80],
         "attribs": {}},
    ]
    tpl = [{"id": "hinge", "block_name": "HINGE", "layer": "HW",
            "attrib_keys": ["型号"], "aspect": 4.0}]
    out = sweep_symbols(ins, tpl)
    assert [x["status"] for x in out["matched"]] == [S_MATCHED]
    assert [x["status"] for x in out["withheld"]] == [S_WITHHELD]
    assert [x["status"] for x in out["none"]] == [S_NONE]
    assert out["matched"][0]["confidence"] >= 0.92
    assert out["withheld"][0]["candidates"]
    # 同块名单独出现也必须过采纳线：不能因为缺图层/属性就把精确匹配降级。
    only_name = sweep_symbols([{"block_name": "HINGE"}], tpl)
    assert [x["status"] for x in only_name["matched"]] == [S_MATCHED]


def test_vlm_structured_evidence_survives():
    from business_logic.biz_cad_recognize import _cad_parts_from_ai
    parts, _asms = _cad_parts_from_ai(
        [{"name": "门板", "qty": 1,
          "evidence": {"text": "图面文字", "bbox": [1, 2, 3, 4], "frame": 0}}],
        [], None, attach=False)
    ev = parts[0]["source_evidence"][0]
    assert ev["text"] == "图面文字" and ev["bbox"] == [1, 2, 3, 4]
    assert ev["producer"].endswith("_cad_parts_from_ai")


def test_album_hardware_table_uses_header_anchor_not_fixed_x():
    rows = _texts(
        (20000, 200, "产品材质"), (20500, 200, "黑胡桃木"), (21000, 200, "白蜡木"),
        (20000, 150, "铰链编码"), (20500, 150, "HG-01 阻尼铰链"),
        (21000, 150, "HG-02 阻尼铰链"),
    )
    page = _parse_hw_page(rows, 200)
    assert [m[1] for m in page["materials"]] == ["黑胡桃木", "白蜡木"]
    assert len(page["rows"]) == 2
    assert page["rows"][0]["name"] == "铰链"


def test_parts_from_db_rows_exposes_withheld():
    row = {
        "part_no": "MB-01", "name": "门板",
        "extra_json": json.dumps({
            "decision": {"status": "withheld", "reason": "尺寸多候选"},
            "withheld": [{"field": "spec", "status": "withheld", "reason": "尺寸多候选"}],
            "field_decisions": {"spec": {"status": "withheld"}},
        }, ensure_ascii=False),
    }
    out = parts_from_db_rows([row])
    assert out[0]["withheld"][0]["field"] == "spec"
    assert out[0]["decision"]["status"] == "withheld"


def test_erp_ambiguous_keeps_candidates_and_withholds():
    idx = {"ok": True, "part": {}, "material": {},
           "material_exact": {},
           "product": {_name_key("同名两码"): [
               ((0, 0, 0), "P-1"), ((0, 0, 0), "P-2")]}}
    row = {"bom_level": "product", "name": "同名两码"}
    match_rows([row], idx)
    assert row["erp_match_status"] == ""
    assert row["erp_match_detail"]["status"] == "withheld"
    assert len(row["erp_match_detail"]["candidates"]) == 2
    assert withheld(row)[0]["field"] == "erp_material_code"
