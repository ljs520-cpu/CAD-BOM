# -*- coding: utf-8 -*-
"""行级缺口口径（2026-12-01）：部件不报缺材质。

用户口径「部件没有材质不需要报缺材质」：自制部件（part/asm）的材质是可选
图面信息，不能因为空着就挂 material 缺口挡保存/推送；只有外购件缺采购物料
键且缺价时才提示选物料。纯函数断言，不连数据库、不调 ERP。
"""
from business_logic.biz_row_gap import row_gap_items


def _fields(row, cost=None):
    return [g["field"] for g in row_gap_items(row, cost or {})]


def test_selfmade_part_reports_no_material_gap():
    """自制部件：无材质键、无价格，不产生 material 缺口。"""
    row = {"kind": "asm", "name": "门板", "make_type": "自制",
           "material": "", "erp_material_code": "", "spec": "", "qty": 1}
    assert "material" not in _fields(row)


def test_selfmade_leaf_part_reports_no_material_gap():
    """自制叶子部件（part 兜底身份）同样不报材质缺口。"""
    row = {"name": "连接板", "make_type": "自制", "material": "",
           "erp_material_code": "", "spec": "300*200*5", "qty": 1}
    assert "material" not in _fields(row)


def test_purchased_without_price_key_reports_material():
    """外购件缺物料键且缺价：仍提示选物料（采购物料键）。"""
    row = {"kind": "mat", "name": "铰链", "make_type": "外购",
           "material": "", "erp_material_code": "", "qty": 1}
    cost = {"gap_flags": {"missing_price": True}}
    fields = _fields(row, cost)
    assert "material" in fields
    item = next(g for g in row_gap_items(row, cost) if g["field"] == "material")
    assert item["kind"] == "material"


def test_product_root_reports_no_material():
    """产品行不挂材质/物料缺口（材质由子件汇总）。"""
    row = {"kind": "product", "name": "餐边柜", "material": "",
           "erp_material_code": "", "qty": 1}
    assert "material" not in _fields(row)


def test_product_missing_code_reports_erp_gap():
    """产品行缺 ERP 编号也要提示（2026-12-01 用户口径）。"""
    row = {"kind": "product", "name": "餐边柜", "erp_material_code": "", "qty": 1}
    fields = _fields(row)
    assert "erp_material_code" in fields
    assert "material" not in fields


def test_product_with_code_no_erp_gap():
    """产品行已有有效编号，不报 ERP 编码缺口。"""
    row = {"kind": "product", "name": "餐边柜", "erp_material_code": "001000001"}
    assert "erp_material_code" not in _fields(row)
