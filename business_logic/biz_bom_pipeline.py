# -*- coding: utf-8 -*-
"""biz_bom_pipeline —— 单图纸解析主流程编排（⑦ 业务逻辑区）· 门面。

阶段二（2026-10-15）：正文从 backend/engine_bom.py 迁入本模块（15 个函数 + 11 项常量/缓存）。
阶段三（2026-10-20）：单体 3375 行按职责拆成 6 个 business_logic/biz_* 子模块，本文件退为
**门面**——保留 docstring / imports / 项目根自举 / 注入状态 `m` / `_engine()` + 全量 re-export：

  · business_logic/biz_frame_map.py      图框→产品映射 · 图号识别 · 订单号提取 · 图片目录
                                           （_FRAME_*_CACHE / _STD_CODE_RE / _GENERIC_NAMES 等随迁）
  · business_logic/biz_ai_read.py        AI 读图调度（像素预算/LPT/AIMD/自适应超时）+ 图纸导图
  · business_logic/biz_gap_fix.py        补缺 / 补料 / 富化回填（_apply_gap_fix 家族）
  · business_logic/biz_master_upsert.py  AI 结果回写主数据（材料价/外购价/规格/换算）
  · business_logic/biz_vlm_finalize.py   VLM 解析收尾（tb_meta / finalize / fallback）
  · business_logic/biz_pdf_pipeline.py   主编排 process_one_pdf + save_workbook（BOM_HEADER 随迁）

调用方无感：引擎侧 15 个「薄包装」入口 + tests 的 `P.<符号>` 全部经本门面 re-export 命中；
子模块间跨模块**函数**调用走透传壳（调用时经门面属性解析），patch 门面即生效。
铁律：子模块**不 import 本文件**（web_api 以 spec_from_file_location("cad_bom_core") 加载引擎，
门面 import 链上多一份副本就多一份注入状态）；引擎依赖统一经各子模块自己的 `_engine()`
委托本文件的 `_engine()`——注入状态 `m` 只在门面一份。

依赖注入（引擎侧入口传入，避免按中文名 import 引擎得到第二份副本）
--------------------------------------------------------------------
· m ：引擎「依赖门面」（types.SimpleNamespace），提供 CONFIG 与**仍需留在引擎**的部件：
       `_uniq` / `_safe_drawing_no` / `norm_unit` / `parse_spec` / `parse_key_of` / `material_db` /
       `unit_db` / `process_db` / `check_data_gaps` / `db_save_parse` / `db_purge_by_stem` /
       `cost_summary` / `build_tree` / `flatten` / `cad_recognize` / `vlm_parse_pages` /
       `_cad_render_frame_images` / `render_pdf` / `ensure_material_master` … 数十项。
       由引擎侧 15 个「薄包装」入口逐次注入（`biz_bom_pipeline.m = _l_env()`）。
       惰性兜底 `_engine()` 仅用于诊断脚本 / 独立运行。
     （注：`parse_spec` / `norm_unit` / `part_usage_weight` / `cost_summary` / `build_tree` /
       `cad_*` / `vlm_*` 等经**引擎包装**调用而非直连兄弟 biz 模块 —— 它们自身也需各自门面
       注入，直接调用会漏注入、进而触发引擎第二份副本。）
"""

import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "business_logic"), os.path.join(_ROOT, "common")):
    if _p not in sys.path:
        sys.path.insert(0, _p)


# ============ 依赖注入（2026-10-15 阶段二 3.L）：门面由引擎侧入口注入 ============
m = None

# ★ 2026-10-17：biz_vlm_parse 的确定性事实抽取（标题栏/明细表/尺寸/工程页判定）——
#   2026-10-17 晚修复致命疏漏：本模块一直**没有 import** 它，vlm 分支里的
#   `_zvlm._extract_page_facts(...)` 每次都在抛 NameError，被外层 try 静默吞掉
#   → 「权威事实注入」从未在真实管线里生效过（单测直调 biz_vlm_parse 所以没暴露）。
# ★ 2026-10-19：共用「合成件号判定」（RAW-* / -M1 / -D2 不是物料码）——
#   AI 补价建档前据此拒收，避免往共用物料库塞 RAW-316L 这类同名脏行。
# ★ 2026-10-18 深夜：AI读图调度算法（像素预算拆批 / LPT / AIMD / 自适应超时 /
#   跨轮次缓存 / 档位阶梯）—— 治「AI读图一直卡住」，纯确定性零模型成本。


def _engine():
    """取引擎依赖门面：优先用注入的，未注入则惰性加载一次（兜底，零行为变更）。"""
    global m
    if m is None:
        from backend import engine_bom as _fallback
        m = _fallback
    return m


# ==========================================================================
#  2026-10-20 monolith split：正文已按职责迁入 6 个 business_logic/biz_* 子模块；
#  本文件保留门面（docstring/imports/自举/m/_engine）+ 全量 re-export。
#  铁律：子模块不 import 本文件（web_api 以 spec_from_file_location("cad_bom_core")
#  加载引擎，门面 import 链上多一份副本就多一份注入状态）；引擎依赖统一经各
#  子模块自己的 _engine() 委托本文件的 _engine()（m 只在门面一份）。
# ==========================================================================

from business_logic.biz_frame_map import (  # noqa: F401  （门面 re-export：tests/P.符号 按名从本模块导入）
    _FRAMENO_PX_CAP,
    _FRAMENO_VER,
    _FRAME_NO_CACHE,
    _FRAME_PRODUCT_CACHE,
    _KIT_CTX_RE,
    _KIT_NEAR,
    _KIT_NEAR_MAX,
    _KIT_NO_RE,
    _NO_TOKEN_RE,
    _ORDER_LABEL_RE,
    _ORDER_NO_CACHE,
    _SHEET_FMT_RE,
    _STD_CODE_RE,
    _extract_order_no,
    _frame_drawing_nos,
    _frame_no_disk_key,
    _frame_nos_db_key,
    _frame_nos_disk_path,
    pdf_img_dir_for,
)


from business_logic.biz_master_upsert import (  # noqa: F401  （门面 re-export：tests/P.符号 按名从本模块导入）
    _AI_CONV_WRITTEN,
    _FORM_UNITS,
    _SAFE_CROSS,
    _ai_upsert_bought_price,
    _ai_upsert_conversion,
    _ai_upsert_material_price,
    _conv_dimension_safe,
    _norm_ai_spec,
)


from business_logic.biz_ai_read import (  # noqa: F401  （门面 re-export：tests/P.符号 按名从本模块导入）
    _AI_IMGS_PER_CALL,
    _AI_READ_DEFAULT_TIER,
    _AI_READ_HB_EVERY,
    _AI_READ_IMG_MAX_SIDE,
    _AI_READ_MAX_WORKERS,
    _AI_READ_PIXEL_BUDGET,
    _AI_READ_TIMEOUT,
    _AI_READ_TIMEOUT_FLOOR,
    _AI_READ_WORKERS,
    _ai_read_frames,
    _collect_ai_images,
    _frame_img_part,
    _is_timeout_err,
    _vlm_chat_hb,
    export_to_dwg_img,
)


from business_logic.biz_gap_fix import (  # noqa: F401  （门面 re-export：tests/P.符号 按名从本模块导入）
    _ai_supplement_bom,
    _apply_frame_enrich,
    _apply_gap_fix,
    _cad_finalize_enrich,
)


from business_logic.biz_vlm_finalize import (  # noqa: F401  （门面 re-export：tests/P.符号 按名从本模块导入）
    _build_vlm_tb_meta,
    _finalize_vlm_parse,
    _render_bom_fallback,
)


from business_logic.biz_pdf_pipeline import (  # noqa: F401  （门面 re-export：tests/P.符号 按名从本模块导入）
    BOM_HEADER,
    process_one_pdf,
    save_workbook,
)


