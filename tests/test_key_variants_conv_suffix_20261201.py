# -*- coding: utf-8 -*-
"""2026-12-01 预览空白回归：键变体必须认转换后缀 _lrdwg/_oda/_conv 双向。"""
from backend.bom_paths import key_variants


def test_variants_cover_conv_suffix_both_ways():
    v = set(key_variants("test002（无编号）(2).dwg"))
    # 去扩展名 / 去后缀 + 各转换后缀 + 扩展名互认
    assert "test002（无编号）(2)" in v
    assert "test002（无编号）(2)_lrdwg" in v
    assert "test002（无编号）(2)_oda" in v
    assert "test002（无编号）(2)_conv" in v


def test_variants_strip_existing_conv_suffix():
    v = set(key_variants("test002（无编号）(2)_lrdwg"))
    assert "test002（无编号）(2)" in v          # 后缀键能回认原始名
    assert "test002（无编号）(2)_lrdwg" in v
    assert "test002（无编号）(2)_oda" in v


def test_variants_no_blank_no_dup():
    out = key_variants("A项目图纸.dwg")
    assert out == list(dict.fromkeys(out))    # 去重保序
    assert all(out)
    assert len(out) == len(set(out))
