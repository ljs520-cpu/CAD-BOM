# -*- coding: utf-8 -*-
"""分类判定回归（2026-12-01）：只走判定规则 + ERP 匹配规则，不做猜类兜底。

- ①行内分类 / ②物料库类别 / ③goods_sort 名称唯一命中，三级都拿不到 → 返回空交人工。
- 通用类（CP001/TY01/外协通用）、关键词其它类、唯一「其它」类都不再作为兜底。
- ③名称唯一命中仍然有效。只注入内存索引，不连数据库、不调 ERP。
"""
from business_logic.biz_erp_autocode import resolve_sort_code

_ROWS = [
    {"fsortcode": "001", "fsortname": "板材类", "fpsortcode": "P", "fgoodstype": "2"},
    {"fsortcode": "CP001", "fsortname": "通用类别", "fpsortcode": "", "fgoodstype": "1"},
    {"fsortcode": "TY01", "fsortname": "通用部件", "fpsortcode": "", "fgoodstype": "3"},
    {"fsortcode": "540", "fsortname": "外协通用", "fpsortcode": "", "fgoodstype": "2"},
]


def _index():
    return {
        "rows": _ROWS,
        "code2name": {r["fsortcode"]: r["fsortname"] for r in _ROWS},
        "code2type": {r["fsortcode"]: r["fgoodstype"] for r in _ROWS},
        "name2codes": {r["fsortname"].lower(): [r["fsortcode"]] for r in _ROWS},
        "code2sortname": {},
    }


def test_unmatched_product_returns_empty():
    code, _, note = resolve_sort_code(
        {"name": "TT床", "tab": "product"}, _index(), fallback=True)
    assert code == ""
    assert "缺分类" in note


def test_unmatched_part_returns_empty():
    code, _, _ = resolve_sort_code(
        {"name": "支架", "tab": "assembly", "make_type": "自制"}, _index())
    assert code == ""


def test_unmatched_material_falls_back_to_020():
    # ★ 2026-12-04 口径变更（用户要求）：「加个外购判定规则，没有取到号就挂个其他五金 020」。
    #   外购/材料三级都匹配不上时不再交人工，直接兜底 020 取号；
    #   自制部件与产品仍然返回空（挂材料分类会建成错误类型档，数夫没有删除口）。
    code, src, note = resolve_sort_code(
        {"name": "螺絲", "category": "材料", "make_type": "外购"}, _index())
    assert code == "020"
    assert "020" in note


def test_material_without_fallback_still_empty():
    # fallback=False（判「要不要新建类别」的场景）不兜底，否则类别计划会把兜底当结论
    code, _, _ = resolve_sort_code(
        {"name": "螺絲", "category": "材料", "make_type": "外购"}, _index(),
        fallback=False)
    assert code == ""


def test_generic_class_is_not_a_fallback():
    # 即便索引里存在通用类，名称未命中也不许落到通用类
    for row in ({"name": "TT床", "tab": "product"},
                {"name": "支架", "tab": "assembly", "make_type": "自制"}):
        code, _, _ = resolve_sort_code(row, _index())
        assert code not in ("CP001", "TY01")


def test_unique_name_match_still_applies():
    code, src, _ = resolve_sort_code(
        {"name": "板材类", "category": "材料", "make_type": "外购"}, _index())
    assert code == "001"
    assert src == "名称匹配"
