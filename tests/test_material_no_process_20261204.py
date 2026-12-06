# -*- coding: utf-8 -*-
"""不变量：材料行没有加工制程（用户口径 2026-12-04）。

「材料不会有加工制程也不能有，派生规则和前端得控制住」——
材料是采购件，本阶加工制程只属于部件与产品；投料制程（引用父阶）不受影响。
"""
from backend.bom_tree import build_tree, decorate_bom_tree


def _node(nm, cat, routes, kids=None):
    return {
        "name": nm, "part_no": nm, "node_key": nm, "category": cat,
        "type": "material" if cat == "材料" else "part",
        "process_routes": list(routes), "process_categories": list(routes),
        "children": kids or [], "qty": 1, "usage": 1, "usage_unit": "个",
    }


def test_material_routes_cleared_part_kept():
    tree = {"children": [
        _node("产品X", "产品", [], [
            _node("部件A", "部件", ["焊接"], [_node("材料B", "材料", ["开料"])]),
            _node("材料C", "材料", ["五金落料"]),
        ])
    ]}
    decorate_bom_tree(tree, [])
    prod = tree["children"][0]
    part = prod["children"][0]
    mat = part["children"][0]
    mat2 = prod["children"][1]
    assert mat["process_routes"] == []          # 材料：清空
    assert mat2["process_routes"] == []
    assert part["process_routes"]               # 部件：仍有本阶制程
    # 投料制程（引用父阶）不受影响，材料仍能引用部件/父阶的制程
    assert mat["feed_route"] in (part["process_routes"] + [""])


def test_derived_material_row_has_no_routes():
    """派生出来的材料行（_selfmat）同样不许带制程。"""
    tree = {"children": [
        _node("产品Y", "产品", [], [
            _node("部件D", "部件", [], []),
        ])
    ]}
    mat = _node("板件-D", "材料", ["开料"])
    mat["_selfmat"] = True
    tree["children"][0]["children"].append(mat)
    decorate_bom_tree(tree, [])
    assert tree["children"][0]["children"][1]["process_routes"] == []
