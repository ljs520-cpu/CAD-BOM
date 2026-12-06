# -*- coding: utf-8 -*-
"""图纸预览中文乱码回归：MULTILEADER 的内联 SimSun / Standard(txt) 修复。"""
import ezdxf
from ezdxf.math import Vec2

from frontend.biz_frame_render import _fix_dxf_text_fonts


def test_mleader_cjk_switches_style_and_drops_inline_font():
    doc = ezdxf.new("R2010")
    style = doc.styles.get("Standard")
    style.dxf.font = "txt"
    builder = doc.modelspace().add_multileader_mtext("Standard")
    builder.build(Vec2(10, 10))
    entity = builder.multileader
    entity.context.mtext.default_content = r"{\fSimSun|b0|i0|c134|p2;01顶板}"

    _fix_dxf_text_fonts(doc)

    assert style.dxf.font == "simhei.ttf"
    assert entity.context.mtext.default_content == "01顶板"
