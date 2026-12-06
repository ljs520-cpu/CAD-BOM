# -*- coding: utf-8 -*-
"""体检补录链路回归测试（2026-12-01 重构基线）。"""
import json

import pytest

from backend import biz_manual_confirm as mc


@pytest.fixture()
def store(tmp_path, monkeypatch):
    p = tmp_path / "manual_confirm.json"
    monkeypatch.setattr(mc, "STORE", str(p))
    return p


def test_save_get_and_global_precedence(store):
    mc.save_overrides("K1", {
        "identity": {"name": "餐边柜", "code": "K03"},
        "global": {"material": "黑胡桃木"},
        "parts": {"no:P1": {"spec": "600×400", "material": "白蜡木"}},
    })
    got = mc.get_overrides("K1")
    assert got["identity"]["name"] == "餐边柜"
    assert got["global"]["material"] == "黑胡桃木"
    # 图纸级材料覆盖全局默认
    assert got["parts"]["no:P1"]["material"] == "白蜡木"


def test_apply_parts_by_number_and_name_fallback(store):
    mc.save_overrides("K1", {"parts": {
        "no:P1": {"spec": "600×400"},
        "nm:" + mc.name_rid("门板")[3:]: {"material": "黑胡桃木"},
    }})
    p1 = {"part_no": "P1", "spec": "", "gap_fields": [{"field": "spec"}]}
    p2 = {"name": "门板", "material": "", "gap_fields": [{"field": "material"}]}
    mc.apply_to_parts("K1", [p1, p2])
    assert p1["spec"] == "600×400" and p1["confirm_state"] == "manual"
    assert p1["gap_fields"] == []
    assert p2["material"] == "黑胡桃木" and p2["gap_fields"] == []


def test_apply_identity_only_fills_missing(store):
    mc.save_overrides("K1", {"identity": {
        "name": "餐边柜", "code": "K03", "material": "黑胡桃木"}})
    parts = [
        {"product_name": "餐边柜", "drawing_no": "", "_drawing_no_src": "missing",
         "material": ""},
        {"product_name": "餐边柜", "drawing_no": "REAL-01", "_drawing_no_src": "title",
         "material": "白蜡木"},
    ]
    name = mc.apply_identity_to_parts("K1", parts, "餐边柜")
    assert name == "餐边柜"
    assert parts[0]["drawing_no"] == "K03" and parts[0]["material"] == "黑胡桃木"
    assert parts[1]["drawing_no"] == "REAL-01" and parts[1]["material"] == "白蜡木"
    # 默认材质只补 parts，不碰装配体，保持原有语义
    asm = [{"name": "柜体", "material": ""}]
    mc.apply_identity_to_parts("K1", parts, "餐边柜", asm)
    assert asm[0]["material"] == ""


def test_collect_gaps_marks_manual_as_confirmed(store):
    mc.save_overrides("K1", {"identity": {"name": "餐边柜"},
                             "parts": {"no:P1": {"spec": "600×400"}}})
    parts = [{"part_no": "P1", "name": "门板", "spec": "",
              "material": "黑胡桃木", "qty": "2",
              "gap_fields": [{"field": "spec"}]}]
    out = mc.collect_gaps("K1", parts, {"name": "旧名", "code": ""})
    assert out["gap_count"] == 0
    assert out["confirmed_count"] >= 1
    row = out["rows"][0]
    assert row["fields"][0]["confirmed"] is True
    assert row["fields"][0]["manual"] == "600×400"
    assert out["quick"]["clear_count"] >= 1


def test_parts_from_db_rows_promotes_extra_and_skips_material():
    rows = [
        {"part_no": "P1", "name": "门板", "spec": "", "drawing_no": "D1",
         "extra_json": json.dumps({"gap_fields": [{"field": "spec"}],
                                   "decision": {"status": "withheld"},
                                   "withheld": [{"field": "spec"}],
                                   "provenance": {"drawing_no": "PD1"}})},
        {"part_no": "MAT1", "name": "五金底脚",
         "extra_json": json.dumps({"category": "材料"})},
    ]
    out = mc.parts_from_db_rows(rows)
    assert len(out) == 1
    assert out[0]["gap_fields"][0]["field"] == "spec"
    assert out[0]["decision"]["status"] == "withheld"
    assert out[0]["_provenance_drawing_no"] == "PD1"


def test_save_empty_value_removes_override(store):
    mc.save_overrides("K1", {"parts": {"no:P1": {"material": "白蜡木"}}})
    assert "no:P1" in mc.get_overrides("K1")["parts"]
    mc.save_overrides("K1", {"parts": {"no:P1": {"material": ""}}})
    assert "no:P1" not in mc.get_overrides("K1")["parts"]


def test_fields_and_labels_come_from_config(monkeypatch):
    monkeypatch.setattr(mc, "_rule_cfg", lambda: {
        "fields": "name|qty", "label_name": "部件名", "label_qty": "件数",
        "unknown_words": "未填|na", "preflight_statuses": "incomplete"})
    assert mc._fields() == ("name", "qty")
    assert mc._label("name") == "部件名"
    assert mc._is_unknown("未填") is True
    assert mc._is_unknown("黑胡桃木") is False


def test_parts_from_preflight_maps_incomplete_candidates(store, monkeypatch):
    monkeypatch.setattr(mc, "_preflight_report", lambda *a, **k: {
        "components": {"items": [{
            "status": "incomplete", "name": "门板",
            "checks": [
                {"label": "长×宽×厚", "value": "", "status": "missing"},
                {"label": "材质/饰面声明", "value": "黑胡桃木", "status": "ok"},
                {"label": "数量", "value": "", "status": "missing"},
            ],
        }]}})
    rows = mc.parts_from_preflight("K1")
    assert rows[0]["name"] == "门板"
    assert rows[0]["_source"] == "preflight"
    assert [g["field"] for g in rows[0]["gap_fields"]] == ["spec", "qty"]
