# -*- coding: utf-8 -*-
"""缺口判价以本地物料库现价为准（2026-12-02 用户实报「有现价了还需要一直补缺口」）。

口径：mat_detail.price > 0，或任一计价键（物料名 / ERP 品号）在 material_master 有价
      → 不算单价缺口；取价只读本地库（新增材料接口 RmData_Inter 不传价格）。
"""
import pytest

from business_logic import biz_row_gap as g


@pytest.fixture(autouse=True)
def _clean_cache():
    g._PRICE_CACHE.clear()
    yield
    g._PRICE_CACHE.clear()


def _row(material="实木多层贴皮", **kw):
    row = {"name": "实木多层贴皮 2390*600", "make_type": "外购", "material": material,
           "qty": 1, "usage": 1.47702, "usage_unit": "m2", "spec": "2390*600"}
    row.update(kw)
    return row


def _cost(md=None, missing_price=True):
    return {"gap_flags": {"missing_price": missing_price}, "mat_detail": md or {}}


def _priced(*keys, price=30.0):
    for k in keys:
        g._PRICE_CACHE[k] = (price, g._now_ts())


def test_priced_material_not_gap():
    """物料库有价 → 不报单价缺口（旧逻辑：mat_detail.ok=False 也报）。"""
    _priced("实木多层贴皮")
    row = _row()
    cost = _cost({"material": "实木多层贴皮", "ok": False, "reason": "单位换算"})
    assert g.is_price_gap(row, cost) is False
    assert [x for x in g.row_gap_items(row, cost) if x["kind"] == "price"] == []


def test_no_price_still_gap():
    """物料库也没价 → 仍报单价缺口，不静默按 0 计价。"""
    _priced("实木多层贴皮", price=0.0)
    row = _row()
    cost = _cost({"material": "实木多层贴皮", "ok": False})
    assert g.is_price_gap(row, cost) is True
    assert [x["field"] for x in g.row_gap_items(row, cost) if x["kind"] == "price"] \
        == ["__price__"]


def test_detail_price_skips_lookup():
    """mat_detail.price 有值 → 直接算有价，不查库。"""
    row = _row()
    assert g.has_unit_price(row, {"material": "实木多层贴皮", "price": 18.5}) is True


def test_erp_code_fallback_key():
    """外购行 material 为空时，ERP 物料编码作为计价键。"""
    _priced("004000163")
    row = _row(material="", erp_material_code="004000163")
    assert g._pricing_key(row, {}) == "004000163"
    assert g.has_unit_price(row, {}) is True


def test_second_row_price_counts():
    """统一口径：名字行 0 价、ERP 品号行有价 → 仍算有价（新增 ERP 会改物料库）。"""
    _priced("实木多层贴皮", price=0.0)
    _priced("002000001", price=20.0)
    row = _row(erp_material_code="002000001")
    assert g.pricing_keys(row, {}) == ["实木多层贴皮", "002000001"]
    assert g.has_unit_price(row, {}) is True


def test_apply_row_gaps_clears_price_flag():
    """批量入口：有价行 gap_flags.missing_price 归零，汇总也跟着归零。"""
    _priced("实木多层贴皮")
    row = _row(node_key="n1")
    costs = {"n1": _cost({"material": "实木多层贴皮", "ok": False})}
    out = g.apply_row_gaps([row], costs=costs, erp_ctx={"checked": False})
    assert row["gap_flags"]["missing_price"] is False
    assert out["missing_price"] == 0
