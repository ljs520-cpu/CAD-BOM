# -*- coding: utf-8 -*-
"""产品/部件/材料建档身份口径（2026-12-01）：一次性保存缺编号行逐条单次新增。

- 产品 fGoodsType=1、部件=3、外购件=2、工序不建档；
- needs_create 只收 product/assembly 的空号或待建档状态，材料/工序不收；
纯函数断言，不连数据库、不调 ERP。
"""
from business_logic.biz_erp_push_rows import goods_type_of, needs_create


def test_goods_type_product_part_buy_process():
    assert goods_type_of({"tab": "product"}) == "1"
    assert goods_type_of({"tab": "assembly"}) == "3"
    assert goods_type_of({"tab": "assembly", "make_type": "外购"}) == "2"
    assert goods_type_of({"tab": "material"}) == "2"
    assert goods_type_of({"tab": "process"}) is None


def test_needs_create_only_product_part_without_code():
    assert needs_create({"tab": "product"}) is True
    assert needs_create({"tab": "assembly"}) is True
    assert needs_create({"tab": "material"}) is False
    assert needs_create({"tab": "process"}) is False


def test_part_channel_excludes_material_identity():
    # 部件/产品通道(GoodsInter)只收 产品1/部件3；材料身份2 归材料通道(RmData)，不重复建档。
    def part_channel_accepts(row):
        return row.get("tab") in ("product", "assembly") and goods_type_of(row) != "2"

    assert part_channel_accepts({"tab": "product"}) is True            # 产品
    assert part_channel_accepts({"tab": "assembly", "make_type": "自制"}) is True  # 部件
    assert part_channel_accepts({"tab": "assembly", "make_type": "外购"}) is False   # 外购料→材料通道
    assert part_channel_accepts({"tab": "material"}) is False         # 材料行


def test_needs_create_excludes_matched():
    # 已有号且已对应 → 不重复新增
    assert needs_create({"tab": "product", "erp_material_code": "001000001",
                         "erp_status": "matched", "erp_pair": "yes"}) is False
    # 有号但未建档（autocode/not_found/manual_missing）→ 待补建
    assert needs_create({"tab": "assembly", "erp_material_code": "BLNBJ003",
                         "erp_status": "autocode", "erp_pair": "no"}) is True
