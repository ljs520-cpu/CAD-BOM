# -*- coding: utf-8 -*-
"""订单 BOM 封边条父阶 ID（2026-12-01）

用户实报：封边条 PtItem.fPId 传的是中文「01顶板」，ERP 用不了、和 bom_tree 对不上。
根因：解析行 name=封边条 / part_no=01-M2，树里是「封边条(1.05.01.0770)（外购）」
/ part_no=1.05.01.0770，精确名称永远匹配不到 → 父阶退回解析行 parent（中文）。
这里只测认领辅助函数，不连数据库。
"""
from business_logic.biz_erp_order_bom import _bt_edge_host, _bt_edge_child


def _bt():
    rows = [
        {"id": "77245", "parent_id": None, "node_type": "product", "name": "圆弧切角边柜",
         "part_no": "test1", "erp_code": "test1"},
        {"id": "77370", "parent_id": "77245", "node_type": "part", "name": "01顶板",
         "part_no": "01", "erp_code": "DB01"},
        {"id": "77371", "parent_id": "77370", "node_type": "part", "name": "刨花板 t=18",
         "part_no": "1.01.01.001", "erp_code": "001000001"},
        {"id": "77372", "parent_id": "77370", "node_type": "part",
         "name": "封边条(1.05.01.0770)（外购）", "part_no": "1.05.01.0770",
         "erp_code": "002000001"},
    ]
    by_key = {}
    for r in rows:
        for k in (r["name"], r["part_no"]):
            by_key.setdefault(k.strip().upper(), []).append(r)
    return {"rows": rows, "by_key": by_key}


def _edge_part():
    return {"name": "封边条", "part_no": "01-M2", "parent": "01顶板",
            "erp_material_code": "002000001", "category": "材料", "usage_unit": "m"}


def test_edge_host_is_board_not_edge_material():
    host = _bt_edge_host(_bt(), _edge_part())
    assert host and host["id"] == "77370"
    assert host["name"] == "01顶板"


def test_edge_child_reuses_tree_id_and_parent():
    used = set()
    row = _bt_edge_child(_bt(), "77370", _edge_part(), used=used)
    assert row and row["id"] == "77372"
    assert row["parent_id"] == "77370"
    assert row["name"] == "封边条(1.05.01.0770)（外购）"
    assert used == {"77372"}


def test_edge_child_does_not_steal_other_board():
    assert _bt_edge_child(_bt(), "77245", _edge_part()) is None
