# -*- coding: utf-8 -*-
"""2026-12-02 补缺口「是否类货品」→ ERP 建档报文 fIfCategory。"""
from business_logic.biz_erp_material_save import inter_item
from business_logic.biz_erp_push_rows import _stage_rows


def test_inter_item_carries_if_category():
    it = inter_item({"name": "封板", "sort_code": "020", "fIfCategory": "1"},
                    "BLNBJ001", goods_type="3")
    assert it["fIfCategory"] == "1"


def test_inter_item_omits_when_not_chosen():
    # 不勾（None / 空串 / 非法值）一律不发，ERP 用默认 —— 老调用方行为不变
    for v in (None, "", "2", "是"):
        it = inter_item({"name": "封板", "sort_code": "020", "fIfCategory": v},
                        "BLNBJ001", goods_type="3")
        assert "fIfCategory" not in it, v


def test_stage_rows_keeps_if_category():
    rows = [{"uid": "1", "name": "左侧板", "code": "A1", "sort_code": "020",
             "tab": "assembly", "goods_type": "3", "fIfCategory": "1"}]
    groups, _skipped = _stage_rows(rows, dry_run=True)
    g = list(groups.values())[0]
    assert g["fIfCategory"] == "1"


def test_stage_rows_backfills_from_later_same_code():
    # 同品号多行：先到的行没勾，后到的勾了 → 组里要带上（一块板多行只建一个档）
    rows = [
        {"uid": "1", "name": "左侧板", "code": "A1", "sort_code": "020",
         "tab": "assembly", "goods_type": "3"},
        {"uid": "2", "name": "左侧板", "code": "A1", "sort_code": "020",
         "tab": "assembly", "goods_type": "3", "fIfCategory": "1"},
    ]
    groups, _skipped = _stage_rows(rows, dry_run=True)
    assert list(groups.values())[0]["fIfCategory"] == "1"
