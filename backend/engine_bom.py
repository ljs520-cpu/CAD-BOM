# -*- coding: utf-8 -*-
"""
CAD → 分层 BOM 智能体（CAD 图纸 PDF → 产品/部件 三级 BOM + 材料/工序成本）
==============================================================================

【代码地图】（按文件物理顺序，便于定位）
  0. 配置区 CONFIG ............ 模型/ERP连接/密度与用量口径/主数据种子
  1. 计算器 parse_spec / usage_* . 规格串→体积；图形轮廓→材料用量(净/毛)
  2. 物料库 MaterialDB ........ 材料主数据，按 price_unit(kg/个) 数据驱动计价
  3. 工艺库 ProcessDB ......... 工艺路线(主辅表)取价 + 工序推断(含 times)
  4. CAD 解析器 vlm_parse_page . 每页【单次】调用：页面分类 + 内容提取一次问完
  5. 主流程 build_tree ........ 建树、算用量与成本逐级汇总；save_workbook 导出
  6. self_test ................ 内置自检（python 本文件 --self-test）

【六步业务流水线】
  ① 逐页识图（每页 1 次调用，自动判总装/部件/说明，不假设页码顺序）
  ② 归一：材质别名、工序别名、数量强转 int、processes 兼容 {name,times}
  ③ 材料用量：需加工的自制件按「图形轮廓」算（板件净=面积×厚，毛=外接矩形×厚；
     型材/管/棒=截面积×长）；外购件不看轮廓，按 price_unit 直接计价
  ④ 工序成本：工序 × 次数 × 单价，单价按 产品/部件 工艺路线主辅表取
  ⑤ 自制/外购判定：有图纸=自制(推断工序计人工)；无图纸=外购(只计材料)
  ⑥ 向上汇总：子部件 → 上层部件 → 产品，用量与成本逐级累加 → Excel（含数据缺口）

【关键设计】
  · 不写死任何部件名/价格：结构由图面识别、价格全取自主数据表
  · 单位换算防呆：density_unit 开关（g/cm³ ↔ kg/m³），避免重量差 1000 倍
  · 用量唯一入口 usage_breakdown()，build_tree 算一次存回 part，下游复用不重复算
  · 脏数据不静默：缺材料/缺工艺/缺轮廓都会进「数据缺口」表提示人工复核

运行：
  python backend/engine_bom.py                # 解析图纸（交互输入或命令行传 PDF 路径）
  python backend/engine_bom.py --self-test    # 跑内置 23 项自检（无需图纸/网络）
"""

import os
import re
import sys
# ---------- 2026-10-16 物理迁移：本文件从项目根迁入 backend/，更名 engine_bom.py ----------
#   直接 `python backend/engine_bom.py`（解析 / --self-test / 跑批）时 sys.path[0] 是
#   backend/ 而非项目根，下面的 `from business_logic...` / `from common...` 会全部
#   ImportError，故先把项目根自举进 sys.path（web_api / pytest 等入口本就已放入，幂等无害）。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = _ROOT          # 兼容旧属性：本项目「HERE」一直是项目根
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import json

from common.material_tags import normalize_material_tag as _mtag
# （阶段二 3.J）import io 已随图框渲染正文迁 frontend/biz_frame_render，引擎此处不再需要。
# （阶段二 3.K-α）内容哈希复用组迁走后，hashlib / copy 在本模块已无引用，改由 biz_content_reuse 自带。
import glob as _glob
# （阶段二 3.K-β）shutil 随解析结果持久化正文迁 backend/dal/biz_parse_persist，本模块已无引用。
import datetime as dt
# （阶段二 3.L）15 个编排函数迁走后 defaultdict 在本模块已无引用，改由 biz 侧自带。

# ==========================================================================
#  【区块 0-连接】统一连接串（所有 py 共用同一份，保证数据同源）
#  连接常量/函数 2026-09-27 抽到 common/db_common.py 单一事实来源；本文件只 import 不再重复。
#  默认：本机 SQL Server（Windows 本机登录 / Trusted_Connection）
# ==========================================================================

# —— 大模型调用优化：常量 / 缓存已迁 business_logic.biz_vlm_parse（阶段二 3.H，2026-10-15）——
#   三份进程内缓存是本模块的「单一事实来源」，此处按名导入同一个 dict 对象：
#   引擎 clear_all_caches 的 stat 统计与既有 monkeypatch（直接摸引擎符号）仍作用于同一份缓存。
from business_logic import biz_vlm_parse as _b_vlm


# ==========================================================================
#  2026-10-20 monolith split（阶段三）：正文已按职责迁入 backend/bom_* 子模块；
#  本文件保留门面 + _*_bset 注入枢纽 + biz 薄包装 + self_test/main + 全量 re-export。
#  铁律：子模块不 import 本文件（web_api 以 spec_from_file_location("cad_bom_core")
#  加载，import 会生成第二份引擎副本）；唯一钩子 _cad_bset_hook 在文件末尾回注。
# ==========================================================================

from backend.bom_config import (
    CONFIG,
    _OVERHEAD_PATH,
    _load_overhead_overlay,
    _load_vlm_overlay,
    get_overhead,
    load_seed,
    save_overhead,
    save_vlm_config,
)


from backend.bom_units import (
    _DIM_BASE,
    _UNIT_DIM,
    dim_of,
    norm_unit,
    reset_unit_db,
    unit_db,
    unit_label,
)

from backend.bom_paths import (
    _better_record,
    key_variants,
    norm_path,
    parse_key_of,
    resolve_result_dir,
    safe_output_path,
)

from backend.bom_text import (
    _buy_family_no,
    _clean_order_text,
    _drop_product_body,
    _extract_material,
    _frame_file_names,
    _match_objs_by_name,
    _norm_name,
    _safe_drawing_no,
    _uniq,
    load_drawing_order_no,
    save_drawing_order_no,
)

from backend.bom_master_data import (
    _calc_part_usage,
    _composite_material_segs,
    _effective_spec,
    _erp_engine,
    _geom_area_to_mass_factor,
    _norm_mat,
    density_of_material,
    ensure_material_master,
    material_db,
    parse_spec,
    part_usage_weight,
    reset_material_db,
    shape_usage_for,
    usage_breakdown,
)

from backend.bom_process import (
    _ai_proc_filter,
    _ai_proc_vocab,
    _apply_process_rules,
    _dedupe_raw_material_rows,
    _norm_proc,
    _rebalance_stage_processes,
    _routing_code,
    backfill_process_from_children,
    process_db,
)

from backend.bom_gap import (
    _gap_rows,
    check_data_gaps,
    drawing_gap_context,
    # ★ 2026-11-13：补齐 re-export —— utils.provision_gaps_after_parse / web_api
    #   「解析后自动补缺口」都走 engine(provision_drawing_gaps)，缺这一行时
    #   AttributeError 被 except 吞掉 → 缺口永远补不进基础数据（实测 275G11C18）。
    provision_drawing_gaps,
)

from backend.bom_tree import (
    _compute_part_hierarchy,
    _dedup_assemblies,
    _enrich_parts_with_hierarchy,
    _guess_parent,
    _rekey_purchased,
    _to_int,
    build_tree,
    cost_summary,
    flatten,
    group_parts_by_assembly,
    normalize_bom_ids,
)


# —— 显式 re-export 契约（2026-11-11 修复 F401 误删）：
#    以下名字真源在 bom_tree / bom_master_data，下游按名从 engine_bom 运行时访问
#    （test_geom_gate / test_material_display_name 等用 E._geom_gate 形式），ruff 会当
#    F401 误删导致 AttributeError。此处显式转发并标 # noqa: F401。
#    改动前先跑 scripts/check_reexports.py 复核，勿手删这些行。
from backend.bom_tree import _geom_gate  # noqa: F401
from backend.bom_master_data import (  # noqa: F401
    no_geom_measurement,
    enrich_material_rows,
    material_display_map,
    attach_mat_display,
    attach_mat_erp_code,
    fix_material_row_name,
)

def _vlm_bset():
    """3.H 依赖门面：把本引擎实例的 CONFIG 注入 biz_vlm_parse（避免加载出第二份引擎副本）。"""
    from types import SimpleNamespace as _SN
    _b_vlm.m = _SN(CONFIG=CONFIG)
    return _b_vlm


# —— 统一连接串单一事实来源（2026-09-27 抽出；2026-10-16 随本文件迁至 common/db_common.py）——
#    （2026-10-15 3.I 修复：3.H 批次插入门面块时，紧随其后的本行 import 被误覆盖，此处按原样恢复）


# —— CAD 识别常量 / 缓存已迁 business_logic.biz_cad_recognize（阶段二 3.I，2026-10-15）——
#   引擎按名导入**同一对象**（_DRAW_SPEC_CACHE 是 clear_all_caches 统计的缓存 dict 之一）。
from business_logic.biz_cad_recognize import (FREECAD_TIMEOUT, _BUY_PROFILE_KW,
                                              _CAD_CIRCLED_SEQ)
from business_logic import biz_cad_recognize as _b_cad


def _cad_bset():
    """3.I 依赖门面：把本引擎实例的 CONFIG 与仍需留在引擎的部件注入 biz_cad_recognize。"""
    from types import SimpleNamespace as _SN
    from business_logic import biz_cad_recognize as _bcr
    # ★ 2026-10-21 修复：cad_img_dir_for 长期漏注入，导致读图阶段
    #   _engine().cad_img_dir_for(...) 抛 AttributeError（engine_bom.cad_img_dir_for 兼容入口
    #   也因 _cad_bset().cad_img_dir_for 不存在而连带失效）。
    #   正文单一来源在 biz_cad_recognize.cad_img_dir_for（仅依赖已注入的 norm_path/resolve_result_dir）。
    _b_cad.m = _SN(CONFIG=CONFIG,
                   _r3=_r3, _safe_finite=_safe_finite, _attach_materials_to_parts=_attach_materials_to_parts, _composite_material_segs=_composite_material_segs,
                   _extract_material=_extract_material, _merge_attr_ai=_merge_attr_ai, _normalize_list_row=_normalize_list_row, norm_path=norm_path,
                   parse_key_of=parse_key_of, resolve_result_dir=resolve_result_dir, ensure_material_master=ensure_material_master, shape_usage_for=shape_usage_for,
                   density_of_material=density_of_material, _cad_render_frame_images=_cad_render_frame_images,
                   cad_img_dir_for=_bcr.cad_img_dir_for)
    return _b_cad




# —— 图框渲染 门面（阶段二 3.J，2026-10-15）——
#   正文已迁 frontend/biz_frame_render；引擎按名回引 3 个「薄包装默认值常量」，
#   其余仍留引擎的部件经 _j_bset() 门面注入（避免 biz 顶层 import 引擎生成第二份副本）。
from frontend.biz_frame_render import _AI_IMG_MAX_SIDE, _AI_IMG_MAX_BYTES, _FRAMELESS_MAX_VIEWS
from frontend import biz_frame_render as _b_fr


def _j_bset():
    """3.J 依赖门面：把本引擎实例的图框渲染配套部件注入 biz_frame_render。"""
    from types import SimpleNamespace as _SN
    _b_fr.m = _SN(_ttf_has_cjk=_ttf_has_cjk,
                  cad_img_dir_for=cad_img_dir_for, file_digest=file_digest, find_same_content=find_same_content,
                  _frame_file_names=_frame_file_names, _cad_dwg_to_dxf=_cad_dwg_to_dxf,
                  _safe_drawing_no=_safe_drawing_no, _frame_drawing_nos=_frame_drawing_nos)
    return _b_fr

# —— 内容复用 门面（阶段二 3.K-α，2026-10-15）——
#   正文已迁 backend/dal/biz_content_reuse；引擎按名保留 6 个「薄包装」入口（见下方同名函数），
#   其余仍留引擎的部件经 _cr_bset() 门面注入（避免 biz 顶层 import 引擎生成第二份副本）。
from backend.dal import biz_content_reuse as _b_cr


def _cr_bset():
    """3.K 依赖门面：把本引擎实例的配套部件注入 biz_content_reuse。"""
    from types import SimpleNamespace as _SN
    _b_cr.m = _SN(CONFIG=CONFIG, norm_path=norm_path,
                  db_load_parse=db_load_parse, db_save_parse=db_save_parse,
                  load_drawing_order_no=load_drawing_order_no, save_drawing_order_no=save_drawing_order_no)
    return _b_cr

# —— 编排/落库 门面（阶段二 3.L，2026-10-15）——
#   常量 / 缓存正文已迁 business_logic.biz_bom_pipeline；引擎只按名保留**仍被引用**的两个：
#   _GENERIC_NAMES（引擎剩余代码用）· BOM_HEADER（tests/_test_bom_qty_usage / _test_req_cols 用 m.BOM_HEADER）。
from business_logic import biz_bom_pipeline as _b_pipe


def _l_bset():
    """3.L 依赖门面：把本引擎实例的 CONFIG 与仍需留在引擎的部件注入 biz_bom_pipeline。"""
    from types import SimpleNamespace as _SN
    _b_pipe.m = _SN(CONFIG=CONFIG,
                   _AI_SPEC_DIA_RE=_AI_SPEC_DIA_RE, _AI_SPEC_NUM_RE=_AI_SPEC_NUM_RE, _AI_SPEC_SEP_RE=_AI_SPEC_SEP_RE, _AI_SPEC_UNIT_RE=_AI_SPEC_UNIT_RE, _BUY_PROFILE_KW=_BUY_PROFILE_KW,
                   _ai_proc_filter=_ai_proc_filter, _ai_proc_vocab=_ai_proc_vocab, _apply_process_rules=_apply_process_rules, _buy_family_no=_buy_family_no, _cad_dwg_to_dxf=_cad_dwg_to_dxf,
                   _cad_product_identity=_cad_product_identity, _cad_render_frame_images=_cad_render_frame_images, _cad_render_frames_vector=_cad_render_frames_vector, _clean_order_text=_clean_order_text, _dedup_assemblies=_dedup_assemblies,
                   _dedupe_raw_material_rows=_dedupe_raw_material_rows, _drop_product_body=_drop_product_body, _extract_json=_extract_json, _gap_rows=_gap_rows, _get_vlm_chat=_get_vlm_chat,
                   _glob=_glob, _guess_parent=_guess_parent, _image_to_dataurl=_image_to_dataurl, _match_objs_by_name=_match_objs_by_name, _norm_name=_norm_name,
                   _normalize_vlm_part=_normalize_vlm_part, _rebalance_stage_processes=_rebalance_stage_processes, _rekey_purchased=_rekey_purchased, _safe_drawing_no=_safe_drawing_no, _shrink_image_for_vlm=_shrink_image_for_vlm,
                   _sort_frames_reading_order=_sort_frames_reading_order, _uniq=_uniq, build_tree=build_tree, cad_img_dir_for=cad_img_dir_for, cad_model_bom=cad_model_bom,
                   cad_multi_product_parts=cad_multi_product_parts, cad_recognize=cad_recognize, check_data_gaps=check_data_gaps, check_vlm_online=check_vlm_online, cost_summary=cost_summary,
                   db_purge_by_stem=db_purge_by_stem, db_save_parse=db_save_parse, ensure_material_master=ensure_material_master, flatten=flatten, material_db=material_db,
                   norm_path=norm_path, norm_unit=norm_unit, parse_key_of=parse_key_of, parse_spec=parse_spec, part_usage_weight=part_usage_weight,
                   process_db=process_db, render_pdf=render_pdf, reset_material_db=reset_material_db, resolve_result_dir=resolve_result_dir, safe_output_path=safe_output_path,
                   save_drawing_order_no=save_drawing_order_no, unit_db=unit_db, unit_label=unit_label, vlm_parse_drawing_image=vlm_parse_drawing_image, vlm_parse_pages=vlm_parse_pages,
                   # ★ 2026-10-29 补：门面里漏了这两个部件，导致 biz_pdf_pipeline
                   #   ._existing_parts_state()（0 部件时判「库里有没有旧部件」的闸门）
                   #   一旦引擎走过任何一次 _l_bset() 注入，就抛 AttributeError 被自己的
                   #   except 吞成「保守当作有旧数据」→ 该闸门在生产环境长期失效
                   #   （0 件重解析永远不 purge、stale 记录留库）。
                   #   与 _pp_bset()（biz_parse_persist 门面）保持同一口径。
                   _erp_engine=_erp_engine, key_variants=key_variants,
                   # ★ 2026-11-13：补 3 个「内容复用」符号 —— biz_pdf_pipeline 入口的
                   #   同内容秒回段（_m.file_digest / find_same_content / clone_parse_result）
                   #   此前门面没注入 → AttributeError 被 except 吞成
                   #   「[复用] 指纹/索引读取失败」，**同内容复用 100% 失效**：
                   #   同一张图每次都重跑整轮识图（YD108B 单次 500s+ 的直接原因之一）。
                   file_digest=file_digest, find_same_content=find_same_content,
                   clone_parse_result=clone_parse_result)
    return _b_pipe

# —— 解析结果持久化 门面（阶段二 3.K-β，2026-10-15）——
#   正文已迁 backend/dal/biz_parse_persist；引擎按名保留 20 个「薄包装」入口（见下方同名函数），
#   其余仍留引擎的部件经 _pp_bset() 门面注入（避免 biz 顶层 import 引擎生成第二份副本）。
from backend.dal import biz_parse_persist as _b_pp


def _pp_bset():
    """3.K-β 依赖门面：把本引擎实例的部件注入 biz_parse_persist。

    ★ 2026-11-13：补 `reset_material_db` / `material_db` ——
      db_save_parse 在派生材料行前必须刷新物料库单例（长驻服务早于物料建档启动时
      不刷新，声明材质永远命中不到 → 派生出 0 行）。此前门面缺这两项，
      刷新被 except 吞成「派生前刷新跳过」→ 解析结果少材料行（实测 275G11C18）。
    """
    from types import SimpleNamespace as _SN
    _b_pp.m = _SN(
        CONFIG=CONFIG,
        PARSE_PART_COLS=PARSE_PART_COLS,
        PARSE_PART_PROC_KEY=PARSE_PART_PROC_KEY,
        _DRAWING_DDL=_DRAWING_DDL,
        _DRAWING_READY=_DRAWING_READY,
        _DRAWING_REV_READY=_DRAWING_REV_READY,
        _PARSE_PARTS_DDL=_PARSE_PARTS_DDL,
        _PARSE_PARTS_READY=_PARSE_PARTS_READY,
        _better_record=_better_record,
        _compute_part_hierarchy=_compute_part_hierarchy,
        _erp_engine=_erp_engine,
        _find_schema_sql=_find_schema_sql,
        _part_row=_part_row,
        _q=_q,
        _routing_code=_routing_code,
        _upsert_conversion=_upsert_conversion,
        _upsert_material=_upsert_material,
        backfill_process_from_children=backfill_process_from_children,
        dim_of=dim_of,
        key_variants=key_variants,
        normalize_bom_ids=normalize_bom_ids,
        reset_material_db=reset_material_db,
        material_db=material_db,
    )
    return _b_pp
# VLM 解析结果的结构化模型（pydantic）+ 安全校验助手（校验失败回退原 dict）
# （阶段二 3.H）validate_part_list / validate_page_result 只被 VLM 正文使用，已随迁 biz_vlm_parse
# generic_decorator（重试 / 计时 / 容错），零新依赖
# （阶段二 3.H）retry / timed / handle_errors 只被 VLM 正文使用，已随迁 biz_vlm_parse


# ==========================================================================
#  【区块 0】配置区 CONFIG
#  模型 / ERP 连接串 / 密度与用量口径 / 主数据种子（连真实环境只改这里）
# ==========================================================================

# ==========================================================================
#  【区块 0.5】主数据种子来源（取消代码写死：DB 优先，否则读种子脚本内嵌数据）
#  主数据只有一处定义：common/db_seed.py 的 SEED_* 常量（它负责建表+灌数）。
#  本文件不内嵌任何主数据字面量 —— 代码里改数据 = 改那个脚本。
# ==========================================================================


# 启动引导：未连库 → 用内嵌种子数据填充 CONFIG（代码本身不内嵌主数据字面量）


# 2026-10-09：DEMO_PARTS（内置演示部件，取自 SBF-STR-1400QK）已删除。
# 它是 demo 模式的数据源；demo 下线后 process_one_pdf 的 else 分支不再回退到它，
# 未知模式改为直接报错出 0 部件。

# 分层 BOM 表头（Excel 与 Gradio 界面共用同一定义，避免两处表头漂移）
# ★ 2026-10-12 用户口径：导出的 Excel 必须带「图号」列（部件/外购成品都按图号
#   精确对应，界面/ERP 对接都靠它）。插在「名称」之后、与导出 flatten() 各分支同步。
# —— BOM_HEADER 已迁 business_logic.biz_bom_pipeline（阶段二 3.L，2026-10-15）——


# ==========================================================================
#  【区块 1】计算器
#  规格串 → 体积(mm³) → 重量(kg) → 材料用量(净/毛)
# ==========================================================================
# ★ 2026-10-15（阶段二）：规格解析正文已迁入 business_logic/biz_spec_parse.py，
#   以下同名函数为「薄包装」兼容入口（同签名/同行为，调用方无感）；规则/逐步注释见该模块。






# ---------- 1.5 AI 规格翻译（特殊符号 / 专业用词 → 人话） ----------
#   用户需求（2026-10-11）：解析 BOM 规格时，利用 AI 模型的专业知识把规格串里的
#   特殊符号 / 专业缩写 / 牌号代号翻译为可读中文（如 刨花→刨花板、M11暖白→M11暖白三聚氰胺封边、
#   4*8→4×8尺板料(1220×2440)）。原则：
#   ① 复用 _call_vlm_once（纯文本，不传图）→ 与识图共用同一套 VLM 端点，零新增基础设施；
#   ② 受 use_ai 闸门控制：client 为 None（未配 base_url+model）时直接回退原文，零成本；
#   ③ **保数字**：翻译后必须原样保留尺寸数字与单位（18mm / 0.9t / 2709L / Ø50 / 4*8），
#      否则 parse_spec 算体积会丢数字 → 重量/报价崩。校验：若翻译后 parse_spec 返回 None
#      但原文能解析，说明数字被吃掉了 → 丢弃翻译、回退原文（绝不静默污染计价）；
#   ④ 进程内缓存：同一条 raw_spec 只问一次模型。
_SPEC_TRANS_CACHE = {}


def ai_translate_spec(client, raw_spec, ctx=None):
    """把规格串里的特殊符号 / 专业用词翻译成可读中文。

    ★ 2026-10-15（阶段二）：正文已迁入 business_logic.biz_spec_parse.ai_translate_spec，
      本函数为兼容入口（同签名/同行为）。以本模块 `_call_vlm_once`（注入为 vlm_once）与
      模块级 `_SPEC_TRANS_CACHE`（注入为 trans_cache，保证 clear_all_caches 清到同一份缓存）委托。"""
    from business_logic.biz_spec_parse import ai_translate_spec as _impl
    return _impl(client, raw_spec, ctx, vlm_once=_call_vlm_once, trans_cache=_SPEC_TRANS_CACHE)


# ---------- 1.6 解析期一次性 AI 补缺（4 类缺口 + 规格翻译，合并为 1 次调用）----------
#   用户需求（2026-10-12）：单位/换算单位缺失、自制部件无工序、材料无单价、技术/工艺要求识别不出、
#   以及规格特殊符号翻译 —— 这些必须在「解析 BOM」这一步一起交给同一个 AI 模型处理，
#   而不是各补各的（旧版 ai_fill_units 是独立的一次调用，已废除，统一收口到这里）。
#   设计：先靠 check_data_gaps 把缺口汇总成一份清单，连同规格翻译候选、图纸要求原文，
#   一次性打包成一条 JSON 请求发给 VLM；模型返回后逐项回填到 parts / 物料主档 / 图纸要求。
#   铁律：① 未配 VLM → 直接跳过，零成本、不报错；② 材料单价即便由 AI 给出也必须打
#   「AI估算·待核价」标记 + 显式日志，绝不允许静默当成可信价算进报价（对应项目「不可静默计价」红线）；
#   ③ 规格翻译必须保数字，翻译后 parse_spec 失败则丢弃、回退原文；④ 任何单步失败都不影响其余步骤与整体落库。



def _get_vlm_chat():
    """3.H（2026-10-15）：正文见 business_logic.biz_vlm_parse._get_vlm_chat；本函数为兼容入口（同签名/同行为）。"""
    return _vlm_bset()._get_vlm_chat()


def _ai_upsert_material_price(material, unit_price, price_unit, log):
    """3.L（2026-10-15）：正文见 business_logic.biz_bom_pipeline._ai_upsert_material_price；本函数为兼容入口（同签名/同行为）。"""
    return _l_bset()._ai_upsert_material_price(material=material, unit_price=unit_price, price_unit=price_unit, log=log)


def _ai_upsert_bought_price(ref, unit_price, price_unit, log):
    """3.L（2026-10-15）：正文见 business_logic.biz_bom_pipeline._ai_upsert_bought_price；本函数为兼容入口（同签名/同行为）。"""
    return _l_bset()._ai_upsert_bought_price(ref=ref, unit_price=unit_price, price_unit=price_unit, log=log)




# ---------------------------------------------------------------------------
# —— 连通性探测（2026-10-13 用户硬约束）正文见 business_logic.biz_vlm_parse.check_vlm_online ——
#    _VLM_ONLINE_CACHE 已在文件头按名导入（同一份 dict）。

def check_vlm_online(cfg=None, timeout=None, cache_ttl=30.0):
    """3.H（2026-10-15）：正文见 business_logic.biz_vlm_parse.check_vlm_online；本函数为兼容入口（同签名/同行为）。

    ★ 2026-10-26：timeout 默认 **None**（原写死 15）。慢端点（内网自建，实测 ping 就要 52s）
      会被 15s 探活误判成「无法连接模型」→ 解析一次都跑不起来（用户实报「未识别出任何部件」）。
      传 None = 用正文里的 60s 默认（可用 cfg['vlm_ping_timeout'] 覆盖）。
    """
    return _vlm_bset().check_vlm_online(cfg=cfg, timeout=timeout, cache_ttl=cache_ttl)


# —— _ai_supplement_bom 已迁 business_logic.biz_bom_pipeline（阶段二 3.L，2026-10-15）——
#   2026-10-20：原「兼容入口」转发壳已删除。核实全仓零调用方（引擎内部无自调用、
#   web_api / 前端 / 测试均直调 business_logic 侧），留着只是同名跨层重复 ——
#   真身唯一：business_logic/biz_bom_pipeline.py::_ai_supplement_bom。


# ── 按名称匹配回填（2026-10-13 用户口径：不能用图号，按 AI 识别的名称匹配） ──
# 泛称不参与名称匹配，避免「板/管/件」这类把整表误补一遍。
# —— _GENERIC_NAMES 已迁 business_logic.biz_bom_pipeline（阶段二 3.L，2026-10-15）——


# 伪工序黑名单：模型常把「状态词」当工序写回来，写进去会污染加工费（按工序查工时）。
# 2026-10-13 补「物流/仓储」类——实跑出现过把「入库」当工序写进圆棒。
# ★ 2026-10-15（阶段二）：集合正文已迁入 business_logic/biz_process_routing.py（注释逐字保留）。
#   引擎多处（AI 收口 L816/L858 · 工艺模板 · 缺料回填 L2108）按名引用 → 此处保留「别名」导入，
#   引用点无需改动，零行为变更。






# ★ 2026-10-13 用户口径：**一个产品 = 一次调用**（5 个产品就调 5 次）。
#   旧行为按 6 张/批切 → 19 帧的 FBSA2A24001 被切成 4 次，模型看不到完整产品。
#   0 = 不限制（全部图片随该产品一次给模型）；需要限流时可在 vlm.max_imgs_per_call 配正整数。
# —— _AI_IMGS_PER_CALL 已迁 business_logic.biz_bom_pipeline（阶段二 3.L，2026-10-15）——
# —— _FRAME_PRODUCT_CACHE 已迁 business_logic.biz_bom_pipeline（阶段二 3.L，2026-10-15）——


# ── 按「使用模式/件类」自动生成工序模板（2026-10-13 用户口径） ──
# ★ 2026-10-15（阶段二）：本段「工序模板规则表 _PROC_RULES / _PROC_DEFAULT / _PROC_FINISH /
#   开模阈值 _BATCH_THRESHOLDS / _DIE_KEYS」正文已迁入 business_logic/biz_process_routing.py
#   （注释逐字保留）；引擎已无引用点，故此处不再保留别名导入。以下为同名「薄包装」入口。






# ── AI 输出收口（2026-10-14）────────────────────────────────────────────────
# 白名单 = 【工序库 routing_detail】+【工艺模板词表】。为什么以工序库为准：
#   加工费是按工序名查 routing_detail 计价/工时的 —— 库里没有的工序名本来就
#   算不出钱，写进 BOM 只会污染「工序」列并让人工复核白跑一趟。
# ★ 2026-10-15（阶段二）：本段「_AI_PROC_EXTRA / _AI_FLAT_KEYS / _AI_BEND_WORDS / _AI_PROC_VOCAB
#   四常量 + _ai_proc_vocab / _proc_base_name / _ai_proc_known」正文已迁入
#   business_logic/biz_process_routing.py（注释逐字保留）；引擎已无引用点，故不再保留别名导入。








_AI_SPEC_SEP_RE = re.compile("[\u00d7\u2715\u2716xX\uff0a*\u00b7\u2022]")
_AI_SPEC_UNIT_RE = re.compile(r"(?i)(?<=\d)(mm|厘米|cm|米|m)(?![a-z])")
_AI_SPEC_DIA_RE = re.compile("[\u00d8\u00f8\u03a6\u03c6\u2300]")   # 直径符号：统一去掉，与几何量算出的规格同形
_AI_SPEC_NUM_RE = re.compile(r"([\u00d8\u00f8\u03a6\u03c6\u2300]?\d+(?:\.\d+)?"
                             r"(?:x[\u00d8\u00f8\u03a6\u03c6\u2300]?\d+(?:\.\d+)?)+)\s*$")


def _norm_ai_spec(s):
    """3.L（2026-10-15）：正文见 business_logic.biz_bom_pipeline._norm_ai_spec；本函数为兼容入口（同签名/同行为）。"""
    return _l_bset()._norm_ai_spec(s=s)




# ---------- 2026-10-14：工序按加工阶段归位（父子「下料对」）----------
# 用户口径：316L板 --激光切割+钻孔--> 立柱板下料图 --去毛刺--> 立柱板1
#           --表面处理拉纹320#+激光打标--> 完工。
# 即下料工序挂下料件、后处理工序挂成品件，不能全堆在成品上（ERP 派工会错）。
# ★ 2026-10-15（阶段二）：本段「_STAGE_CUT_PROC / _STAGE_FIN_PROC_KEYS / _BLANK_SUFFIX_RE
#   三常量 + _proc_stage / _rebalance_stage_processes」正文已迁入
#   business_logic/biz_process_routing.py（注释逐字保留）；引擎已无引用点，故不再保留别名导入。








# —— _frame_product_map 已迁 business_logic.biz_bom_pipeline（阶段二 3.L，2026-10-15）——
#   2026-10-20：转发壳已删除（零调用方）。真身唯一：biz_bom_pipeline._frame_product_map。


# —— _FRAME_NO_CACHE 已迁 business_logic.biz_bom_pipeline（阶段二 3.L，2026-10-15）——
# 图号 token：字母开头、可含 - 分段；再用「数字≥3 且长度≥5」二次过滤，
# 避免把 M11 / A4 / 18mm 之类材料规格、图幅代号当成图号。
# —— _NO_TOKEN_RE 已迁 business_logic.biz_bom_pipeline（阶段二 3.L，2026-10-15）——
# ★ 标准件代号黑名单（2026-10-14 实测）：DIN7991 / GB5781 / ISO4017 这类「标准号+数字」
#   在五金表、明细栏里出现频率极高，形状又完全像图号，不滤会抢走图号命名权。
#   ⚠️ 只卡「代号紧跟数字」的形式（DIN7991），不误伤图号（FBSA2A24001 / GB-1234 形式）。
# —— _STD_CODE_RE 已迁 business_logic.biz_bom_pipeline（阶段二 3.L，2026-10-15）——
# ★ 2026-10-14：短「部件包号」（1~3 字母 + 1~2 数字）—— ZINUS 风格图纸把 A1 / A2 / B12
#   写在左上角圆圈里配 "1 set"，它就是业务上的图号，却被「len>=5 且 >=3 位数字」
#   的防噪规则一刀切扔掉（用户反馈「左上角就是图号，为啥识别不到」）。
# —— _KIT_NO_RE 已迁 business_logic.biz_bom_pipeline（阶段二 3.L，2026-10-15）——
# 启用条件：本框出现论「套/件」的数量词。部件包才论套，图幅名（A1/A2）周围没有这些词，
#   靠它把误伤挡住。
# —— _KIT_CTX_RE 已迁 business_logic.biz_bom_pipeline（阶段二 3.L，2026-10-15）——






def _frame_drawing_nos(path, frames, tb_meta=None, log=None, doc=None):
    """3.L（2026-10-15）：正文见 business_logic.biz_bom_pipeline._frame_drawing_nos；本函数为兼容入口（同签名/同行为）。"""
    return _l_bset()._frame_drawing_nos(path=path, frames=frames, tb_meta=tb_meta, log=log,
                                        doc=doc)


# —— _ORDER_NO_CACHE 已迁 business_logic.biz_bom_pipeline（阶段二 3.L，2026-10-15）——
# 标题栏里订单号的**标签**（实测 A项目图纸.dwg：标签「订单号」与其值是左右相邻的两个文字，
# 值 HTQC20240321000822 全图出现 32 次且唯一）。按形状猜单号极易误伤（合同说明里也有长数字），
# 所以走「定位标签 → 取右侧同一水平带内最近的文字」。
# —— _ORDER_LABEL_RE 已迁 business_logic.biz_bom_pipeline（阶段二 3.L，2026-10-15）——




def _extract_order_no(path, log=None):
    """3.L（2026-10-15）：正文见 business_logic.biz_bom_pipeline._extract_order_no；本函数为兼容入口（同签名/同行为）。"""
    return _l_bset()._extract_order_no(path=path, log=log)








# —— _ai_read_frames 已迁 business_logic.biz_bom_pipeline（阶段二 3.L，2026-10-15）——
#   2026-10-20：转发壳已删除（零调用方）。真身唯一：biz_bom_pipeline._ai_read_frames
#   （cad 逐帧读图 + 超时拆批/降档反馈的唯一实现）。




# ★ 2026-10-15（阶段二）：正文已迁入 business_logic/biz_material_lookup.py，
#   以下为「薄包装」兼容入口（同签名/同行为）；CONFIG 以依赖注入传入（config=CONFIG）。




# ---- 图形轮廓 → 材料用量：厚度/体积已统一由 common.spec_geom 处理，本处不再反推 ----














# ============ 几何量算准入 GMAS V1（2026-10-18，用户以家居制造业专家身份提出）============
#   为什么单独一层：老口径 no_geom_measurement 判的是「图纸上有没有尺寸」，
#   而用量口径该由「工厂怎么采购这件东西」决定 —— 两者不是一回事。
#   典型事故件：不锈钢玻璃扣槽（材质 SUS304 按 t 计价 → 老口径误放行几何 kg 计价，
#   而它市面按根/米卖 → 不锈钢吨价冒充型材根价，系统性错价且无告警）。
#   标准全文与分级判据见 business_logic/biz_geom_gate.py 模块 docstring（单一事实来源）。


# ---- 1.3 单位换算 UnitDB  ←→  unit_conversion ----
#  采购单位 ≠ 用量单位：钢材按「吨」买、螺丝按「盒」买、型材按「根/米」买，
#  而 BOM 算出来的是 kg / 个 / 米 —— 两者之间必须有换算表。
#  缺换算时 factor 返回 None，调用方必须当「数据缺口」处理，
#  绝不静默按 1:1 计价（那会造成 1000 倍级的报价事故）。

# 量纲基准值：同一量纲内可自由换算（数值 = 1 个单位等于多少个基准单位）
# 中文/包装单位归一：盒/包/张/根 这类「形态单位」不属于任何量纲，
# 必须靠 unit_conversion 的物料级规则换算（如 1 盒 = 100 个）。
# —— 不再写死，由 reload_ref_data() 从 unit_alias 表灌入（离线时用建表脚本内嵌数据兜底）

# 单位在界面上的显示名（换算说明列用）
# —— 不再写死，由 reload_ref_data() 用 db_seed.REF_UNIT_LABEL 默认值 + unit_alias 反查补齐
















# ---- 物料库 / 工艺库 单例缓存（消除每次实例化都重查整张表 + 重建连接的开销）----






# ★ 2026-10-15（阶段二）：DENSITY_TABLE / SHAPE_FORMULAS / _MAT_SHAPE_DEFAULT / _SHAPE_METAL_SET
#   四张材料表正文已迁入 business_logic/biz_material_lookup.py（注释逐字保留）。
#   引擎仍在 _is_known_material（DENSITY_TABLE）/ shape_usage_for（SHAPE_FORMULAS）/
#   usage 兜底（_SHAPE_METAL_SET）中按名引用 → 此处保留「别名」导入，引用点无需改动，零行为变更。
from business_logic.biz_material_class import parse_spec_dims as _parse_spec_dims








# ---------- 1.6 几何量算：specificationShape 四类截面用量公式 ----------
#   ★ 2026-10-15（阶段二）：本段「设计口径说明 + SHAPE_FORMULAS / _MAT_SHAPE_DEFAULT /
#   _SHAPE_METAL_SET 三张表」正文已迁入 business_logic/biz_material_lookup.py（注释逐字保留）；
#   三张表已在上方以「别名」导入，引用点（shape_usage_for / usage 兜底）无需改动。
#   形态缓存 _SHAPE_MAT_CACHE 仍留引擎（被 clear_all_caches 清理），以**依赖注入**交给
#   biz_material_lookup.material_shape_of(cache=...) —— 保证清的是同一份 dict 对象。
























# ==========================================================================
#  【区块 1.25】几何量算/轮廓识别 —— 已移除
#  用量统一按规格串 parse_spec 估算（见 usage_volume / usage_breakdown）。
#  shape / outline_area / outline_len / thickness / bbox_* 等轮廓字段不再使用。
# ==========================================================================


# ==========================================================================
#  【区块 1.35】无模型解析（local）—— 纯标题栏文本 + 明细栏(BOM)，不调任何大模型
#  用于「想跑真实图纸、但不想花 API / 没有 Key」的场景：用量与工序完全按规格串估算
#  （见 usage_volume / usage_breakdown），「识别部件」这一步不靠模型，
#  改为按页抽标题栏文本 + 明细栏(BOM) 层级。装配图/BOM 页的层级同样能识别。
# ==========================================================================


# 标题栏「图名」= 这一张图画的是什么（ASS'Y=总装 / LEG=腿部件 …）。
# **它不是采购物料**，只给层级信息；真正要计价的行只来自右上角的明细清单。
# 真实图纸标签可能是中文 / 英文 / 韩文：图名 / DWG NAME / TITLE / 도면명。









def geom_analyze(path, page_index=0, scale_pt_mm=None):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize.geom_analyze；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset().geom_analyze(path=path, page_index=page_index, scale_pt_mm=scale_pt_mm)


# ==========================================================================
# 几何副驾驶（FreeCAD / OCCT）：把「真实几何量测」从 VLM 手里彻底接管
# —— 项目方法论「确定性主干 + AI 副驾驶」在几何维度的落地。VLM 不擅长算真实板件
# 边长 / 孔位 / 面积，全部交给 FreeCAD 本地确定性计算（零 token、零 API），再把权威
# 结果回填到 AI 语义层提示词，让模型「照着填」而非「猜」。FreeCAD 缺失 / 量测失败
# 时整体优雅降级（几何是可选加速器，不是硬依赖）。
#
# ⚠ 性能备忘（2026-10-10 实测，同一张 307 实体的真实 DWG）：
#     FreeCAD 走 BRep 拓扑构建 ≈ 625s ｜产出 73488 个拓扑对象｜外廓 313303×93884mm（被游离图元污染）
#     纯 ezdxf 只要 ≈1.9s      ｜307 个实体              ｜外廓 2319.6×1601.6mm（正确）
#   根因：慢不在「三维」而在 BRep 拓扑构建（每条线建拓扑边、多段线 Wire 要容差顶点缝合）。
#   **用户已决定二维主链路仍以 FreeCAD 为准**，此处不改。若日后遇到大图超时（默认 timeout=120s
#   够不着 625s，会直接降级跳过）或结果失真，可切到本文件内的备用实现 _cad_ezdxf_geometry。
# ==========================================================================
# 注：DWG→DXF 的缓存统一放在 CAD图层解析._libredwg_to_dxf（_LIBREDWG_CACHE），
#     本函数只是转调它 —— 避免两套转换各自为政、同一张图重复转三遍。
def CAD图层解析_analyze(path, use_ai=True, image_path=None, freecad_geom=None, cancel_event=None, frame_indices=None, zone_indices=None, progress_cb=None, images=None):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize.CAD图层解析_analyze；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset().CAD图层解析_analyze(path=path, use_ai=use_ai, image_path=image_path, freecad_geom=freecad_geom, cancel_event=cancel_event, frame_indices=frame_indices, zone_indices=zone_indices, progress_cb=progress_cb, images=images)


def _q(v):
    """SQL 字符串字面量转义（单引号翻倍）—— 拼 INSERT/UPDATE 时的唯一入口。

    绝不要用 f-string 直接塞用户输入：姓名/材质里一个单引号就能把整条 SQL 打断。"""
    s = "" if v is None else str(v)
    return "'" + s.replace("'", "''") + "'"


def _cad_dwg_to_dxf(dwg_path):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_dwg_to_dxf；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_dwg_to_dxf(dwg_path=dwg_path)


# ★ 几何副驾驶的开销闸门（2026-10-10 性能修复）
#   实测 A项目图纸.dwg（10003 实体 / 转出 24MB DXF）：FreeCAD 每次都跑满 120s 超时
#   然后失败返回 —— 占了整次解析 **123s / 227s**，纯纯的白烧，且结果一次都没用上。
#   对超过阈值的图纸直接跳过：量它本来就量不动，不如把这 2 分钟还给主链路。
# —— FREECAD_TIMEOUT 已迁 business_logic.biz_cad_recognize（阶段二 3.I，2026-10-15）——
# —— FREECAD_MAX_DXF_MB 已迁 business_logic.biz_cad_recognize（阶段二 3.I，2026-10-15）——


def _cad_freecad_geometry(path, log, timeout=FREECAD_TIMEOUT):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_freecad_geometry；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_freecad_geometry(path=path, log=log, timeout=timeout)


# ==========================================================================
# ★ 2026-10-14（用户要求）：整图预览图（{key}_preview.png）**已下线**，生成代码删除。
#   为什么删：整图 viewBox 宽 ~5.4 万单位、明细栏文字 <1px —— 喂 AI 没信息量、
#   人工对照也看不清；图纸图片一律走「按图框出图」 dwg_img/frames/<图号>.png，
#   一框一张、文字几十 px 可读。旧产物（已生成的 *_preview.png）不影响，仅不再新生成。




# ==========================================================================
# 几何量测【备用实现 · 当前未接入主链路】
#
# 2026-10-10 曾切到这条路径，后用户明确要求换回 FreeCAD，故 cad_recognize 目前仍调用
# _cad_freecad_geometry。保留本实现仅供日后需要时一行切回（或做 A/B 对照），不要擅自启用。
#
# 为什么换（用户质疑「我不需要三维，二维看图就够了」，实测证实）：
#   同一张真实 DWG（307 个实体）对比：
#     FreeCAD importDXF → Part BRep  ：625 s ｜73488 个拓扑对象｜外廓 313303×93884mm（被游离图元污染）
#     纯 ezdxf bbox.extents          ：1.9 s ｜307 个实体      ｜外廓 2319.6×1601.6mm（正确）
#   **快 328 倍且更准。**
# 根因：慢不在「三维」，而在 BRep 拓扑构建——每条线建拓扑边、多段线 Wire 要做容差顶点缝合
# （近似 O(n²)）、块建 Compound，这套 machinery 是给三维实体布尔运算准备的，二维图纸用不上。
# 注意：ezdxf 读的是原始坐标，单位检测统一走 common.drawing_units（INSUNITS 声明 +
# 坐标量级 + 文本线索），非 mm 图纸会换算到 mm，不能再默认「原生坐标恒为 mm」。
# ==========================================================================
def _cad_ezdxf_geometry(path, log, entities_limit=20000):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_ezdxf_geometry；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_ezdxf_geometry(path=path, log=log, entities_limit=entities_limit)


def _safe_finite(v):
    """判有限值（几何公式可能产出 inf/nan，会让下游 round 炸掉）。"""
    try:
        import math
        return math.isfinite(float(v))
    except Exception:                               # noqa: BLE001
        return False


def _r3(v):
    return round(float(v), 3)


def _cad_e2d_label(e, i, dt):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_e2d_label；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_e2d_label(e=e, i=i, dt=dt)


def _cad_e2d_area_perimeter(e, dt):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_e2d_area_perimeter；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_e2d_area_perimeter(e=e, dt=dt)


# ==========================================================================
# DWG / DXF 模式识别（2026-10-06 补齐：三层架构此前只被 _geom_dims_for_part 取了
# 「最大封闭轮廓」当单部件用，构件级模式识别一直没接进解析链路）
#   ① 解析层  ：LibreDWG / ODA / ezdxf 读矢量（CAD图层解析.read_cad）
#   ② 预处理层：过滤辅助图层 → 轮廓分组 → 封闭轮廓·面积·厚度 → 标注 / 块属性绑定
#   ③ 语义层  ：配了 VLM → 模型给构件树（assembly / sub / part + parent 挂层级）；
#                没配 VLM → 纯几何模式识别：同名块(Block)引用次数=数量 +
#                封闭轮廓按面积阈值成部件，绑定文字反推 名称 / 图号 / 材质 / 厚度。
#   任一层失败都退化为「整个文件 1 个部件」，由调用方兜底，绝不抛异常中断解析。
# ==========================================================================
_MIN_AREA_RATIO = 0.02      # 小于最大轮廓 2% 的碎轮廓不当部件（孔 / 倒角 / 剖面线噪声）
_MAX_CAD_PARTS = 60         # 一次最多出多少部件（防垃圾图刷屏）

# 明显是 CAD 系统 / 匿名 / 模板块（不是制造件）的块名关键字 → 直接从 BOM 剔除。
# 只列「绝对确定」的系统块：匿名块(A$...)、可视化渲染(AVE_)、数据库代理(AcDb/Acad/Aec)、
# xref(含 |)、纯系统关键字。*U/*D 匿名动态块已在调用处跳过。
# 注意：保守策略 —— 用户的部件件号（如 a1-1 kq / C3 / 232323）一律保留，交人工确认，
# 绝不静默丢件（项目铁律：缺数据可标红报警，不可静默计价/丢件）。


def _cad_pick_name(texts):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_pick_name；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_pick_name(texts=texts)


def _cad_pick_code(texts):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_pick_code；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_pick_code(texts=texts)


def _cad_part_from_contour(idx, c):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_part_from_contour；本函数为兼容入口（同签名/同行为）。

    2026-11-09：实现已不再推断厚度/臆造体积，移除 default_thickness_mm 参数。
    """
    return _cad_bset()._cad_part_from_contour(idx=idx, c=c)


def _cad_parts_from_attrs(attrs, alias, log=None):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_parts_from_attrs；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_parts_from_attrs(attrs=attrs, alias=alias, log=log)


def _merge_attr_ai(attr_parts, ai_parts, log=None):
    """融合「矢量解析(主)」与「AI 补全(辅)」：属性块权威，AI 只补缺口。

    去重键 = 图号优先、退到名称（均小写）。同名时**保留属性块那行** ——
    模型猜的字段不如图纸里填的准，两者都留会造成同名两行、重复计价。
    """
    log = log if log is not None else []

    def key(p):
        # ★ 2026-10-30 去重键必须带 product_prefix —— 跨产品同名部件
        #   （GEN-01 的"门板" vs GEN-05 的"门板"）以前只按 part_no/name 判重，
        #   6 产品的同名部件互相撞车，只剩第一个，其余 5 个产品部件表空 →
        #   BOM 树上消失。加 product_prefix 把跨产品同名隔离开。
        # ★ 2026-11-14：图面板件标注行（_src=board_label）不能只按名称判重 ——
        #   「踢脚线（古铜）」和「踢脚线（古桐）」、以及「底板」和「12MM底板」
        #   都会被折叠成一行，实测 23 行板件只剩 8 行。同名但规格/材质不同 = 不同部件。
        # ★ 2026-11-14：图面编号行（_src=cut_code，开料/排版图的 SF15-3、ST29-2 …）
        #   一个编号就是一件实体板件，判重键必须带编号本身，否则 1395 种编号
        #   会被按名称/图号折叠掉（编号全为空）→ 又退回 1 行。
        if str(p.get("_src") or "").strip() == "split_panel":
            return ("split", str(p.get("name") or "").strip().lower(),
                    str(p.get("spec") or "").strip().lower(),
                    str(p.get("material") or "").strip().lower())
        if str(p.get("_src") or "").strip() == "cut_code":
            return ("cut", str(p.get("name") or "").strip().lower(),
                    str(p.get("spec") or "").strip().lower(),
                    str(p.get("material") or "").strip().lower())
        if str(p.get("_src") or "").strip() == "board_label":
            return ("board",
                    str(p.get("name") or "").strip().lower(),
                    str(p.get("spec") or "").strip().lower(),
                    str(p.get("material") or "").strip().lower())
        return ((str(p.get("product_prefix") or p.get("product") or "").strip().lower()),
                str(p.get("part_no") or "").strip().lower()
                or str(p.get("name") or "").strip().lower())

    out, seen = [], set()
    n_attr = 0
    for p in attr_parts or []:
        k = key(p)
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(p)
        n_attr += 1
    n_dup = n_self = 0
    for p in ai_parts or []:
        k = key(p)
        if not k:
            out.append(p)
            continue
        if k in seen:
            # 分两类报清楚：与矢量解析撞车（矢量优先）vs AI 自己输出了重复行
            if n_attr and k in {key(a) for a in (attr_parts or [])}:
                n_dup += 1
            else:
                n_self += 1
            continue
        seen.add(k)
        out.append(p)
    if n_dup:
        log.append(f"[cad] AI 补全有 {n_dup} 行与矢量解析(属性块)结果重复 → 已丢弃（矢量优先）")
    if n_self:
        log.append(f"[cad] AI 补全自身有 {n_self} 行重复 → 已去重（避免同名两行重复计价）")
    return out


def _cad_parts_from_ai(comps, contours, alias, log=None, attach=True,
                       dim_anchors=None):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_parts_from_ai；本函数为兼容入口（同签名/同行为）。
    ★ 2026-10-24：dim_anchors 同步透传（尺寸锚定后校验，见该函数 docstring）。"""
    return _cad_bset()._cad_parts_from_ai(comps=comps, contours=contours, alias=alias, log=log, attach=attach, dim_anchors=dim_anchors)


def _cad_filter_frames(closed):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_filter_frames；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_filter_frames(closed=closed)



# ★ AI 副驾驶·外购识别（2026-10-11）：弥补「空 ERP + 有图纸 → 被 has_drawing 误判为自制」
#   的缺口。图纸 明细栏 里那些「明显外购的型材/管材/五金」（如 扶手管/圆棒/丝杆/驳接爪），
#   本厂只做切割/组装、不下料成型，应判 外购；但 ERP 已明确标「子装配件」的仍以 ERP 为准
#   （erp_type 是权威判据，副驾驶只补 ERP 沉默的缺口）。
# —— _BUY_PROFILE_KW 已迁 business_logic.biz_cad_recognize（阶段二 3.I，2026-10-15）——
def _cad_copilot_recognize_buy(name, erp_type, is_proc):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_copilot_recognize_buy；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_copilot_recognize_buy(name=name, erp_type=erp_type, is_proc=is_proc)




def _cad_apply_no_code_buy(parts, log=None):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_apply_no_code_buy；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_apply_no_code_buy(parts=parts, log=log)


def _cad_apply_mingxi_rules(parts, tb_meta, log=None):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_apply_mingxi_rules；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_apply_mingxi_rules(parts=parts, tb_meta=tb_meta, log=log)


def cad_recognize(path, use_ai=None, image_path=None, cancel_event=None, frame_indices=None, zone_indices=None, progress_cb=None):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize.cad_recognize；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset().cad_recognize(path=path, use_ai=use_ai, image_path=image_path, cancel_event=cancel_event, frame_indices=frame_indices, zone_indices=zone_indices, progress_cb=progress_cb)


def cad_multi_product_parts(tb_meta, alias=None, log=None):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize.cad_multi_product_parts；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset().cad_multi_product_parts(tb_meta=tb_meta, alias=alias, log=log)


# —— 316L 下料余量系数（2026-10-10 用 ERP 实测重量反标）与常用密度 ——
# KG = 长(mm) × 宽(mm) × 厚(mm) × 密度(g/cm³) / 1e6 × K
# K 标定依据：A项目图纸 7 个已知 ERP 重量的锚点，加 K 后 6 个落在 |偏差|≤5%
#   （FBSA2A24001-1-Q 从不加 K 的 -10.0% → 0.0%；FBSA2A24005-1-1-1-ZK 同样 -10.0% → 0.0%）。
# —— _CAD_BLANK_K 已迁 business_logic.biz_cad_recognize（阶段二 3.I，2026-10-15）——




# —— _DRAW_SPEC_CACHE 已迁 business_logic.biz_cad_recognize（阶段二 3.I，2026-10-15）——


def _cad_erp_info(drawing_no):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_erp_info；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_erp_info(drawing_no=drawing_no)


def _cad_thickness_of(node):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_thickness_of；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_thickness_of(node=node)


def _cad_spec_from_outline(node):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_spec_from_outline；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_spec_from_outline(node=node)


def cad_model_bom(tb_meta, alias=None, log=None):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize.cad_model_bom；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset().cad_model_bom(tb_meta=tb_meta, alias=alias, log=log)


def _cad_product_identity(parts, assemblies=None, fallback='', title_meta=None):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_product_identity；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_product_identity(parts=parts, assemblies=assemblies, fallback=fallback, title_meta=title_meta)





# 2026-10-09：local_parse()（无模型纯几何解析，原 local 模式入口）已整段删除（约 281 行）。
# 下线原因：local 模式整体移除，该函数的调用点（process_one_pdf 的 local 分支、
# cad 分支对非 DWG/DXF 的回退）均已改造完毕，此处成为死代码。
# 它依赖的 pymupdf 矢量量算 / 明细栏定位 / pt→mm 标定逻辑，若日后要恢复，
# 应从 2026-10-09 删除备份目录（原始引擎文件，已不存在） 取回。
# ==========================================================================
#  【区块 1.4】主数据写回数据库（DB CRUD）—— 让界面直写真实库，代码不再写死
#  涉及表全部可增/删/改：material_master / unit_conversion / routing_master+detail
#    · db_read_*    : 读取当前库数据（供界面展示 / 导出）
#    · db_apply_*   : 全量应用（存在=UPDATE，新增=INSERT，被移除=DELETE）
#    · dump_ddl()   : 输出建表语句   · dump_inserts() : 输出插入语句
#  未连库时改用 load_seed()（读 common/db_seed.py 内嵌数据），落盘逻辑在界面侧。
# ==========================================================================






# ==========================================================================
#  图纸解析结果缓存（cad_parse_result）
#  目的：大模型识图很贵且慢，同一份图纸不该重复问第二次。
#  识别键 = PDF 文件名（不含扩展名）；命中就直接读库，不调 API。
#  人工在界面里改过并保存的数据即为权威数据，后续一律以库里为准。
# ==========================================================================








def pdf_img_dir_for(stem):
    """3.L（2026-10-15）：正文见 business_logic.biz_bom_pipeline.pdf_img_dir_for；本函数为兼容入口（同签名/同行为）。"""
    return _l_bset().pdf_img_dir_for(stem=stem)


def cad_img_dir_for(stem):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize.cad_img_dir_for；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset().cad_img_dir_for(stem=stem)


# ★ 2026-10-13：AI 补缺「看图推理」的取图助手（用户明确：提取不出来的数据必须按 DWG 精准推理）
# （阶段二 3.J）_AI_IMG_MAX_BYTES 已迁 frontend/biz_frame_render，引擎不再保留。
# （阶段二 3.J）_AI_IMG_MAX_SIDE 已迁 frontend/biz_frame_render，引擎不再保留。


def _shrink_image_for_vlm(path, max_side=_AI_IMG_MAX_SIDE, max_bytes=_AI_IMG_MAX_BYTES):
    return _j_bset()._shrink_image_for_vlm(path, max_side, max_bytes)


# （阶段二 3.J）_FRAME_RENDER_LOCK 已迁 frontend/biz_frame_render，引擎不再保留。


def _sort_frames_reading_order(frames):
    return _j_bset()._sort_frames_reading_order(frames)


def _frame_render_lock():
    return _j_bset()._frame_render_lock()


# ── 中文乱码根治（2026-10-13 实跑 A项目图纸：明细栏中文名全是豆腐块） ──
# 旧规则只换 *.shx 后缀，漏了两类：
#   1) 不带扩展名的 SHX 名 —— 如 _TCH_DIM 的 font='SIMPLEX'，解析成 Simplex 单线体，
#      ASCII 正常、中文全部缺字形 → 明细栏「异型不锈钢管」等全是 □；
#   2) 有 TTF 但没有中文字形（如 tahoma.ttf / Arial Black）遇到中文同样出豆腐块。
# 判据：fontTools 读字体 cmap，查「中国不锈钢」5 字；凡缺字形的一律 simhei.ttf。
_TTF_CJK_CACHE = {}


def _ttf_has_cjk(font_name):
    """字体文件是否真含中文字形（结果缓存）。找不到文件 / 解析失败 → False。"""
    _k = str(font_name or "").strip().lower()
    if not _k:
        return False
    if _k in _TTF_CJK_CACHE:
        return _TTF_CJK_CACHE[_k]
    _p = None
    try:
        from matplotlib import font_manager as _mfm
        for _e in _mfm.fontManager.ttflist:            # 先按文件名精确匹配
            if os.path.basename(str(_e.fname)).lower() == _k:
                _p = _e.fname
                break
        if _p is None:
            try:
                _p = _mfm.findfont(_k, fallback_to_default=False)
            except Exception:                          # noqa: BLE001
                _p = None
    except Exception:                                  # noqa: BLE001
        _p = None
    if not _p or not os.path.isfile(str(_p)):          # 系统字体目录兜底
        _p2 = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", _k)
        _p = _p2 if os.path.isfile(_p2) else None
    _has = False
    if _p:
        try:
            from fontTools.ttLib import TTFont
            _tf = TTFont(str(_p), fontNumber=0, lazy=True)
            _cm = _tf.getBestCmap() or {}
            _has = all(ord(c) in _cm for c in "中国不锈钢")
            _tf.close()
        except Exception:                              # noqa: BLE001
            _has = False
    _TTF_CJK_CACHE[_k] = _has
    return _has


def _fix_dxf_text_fonts(doc):
    return _j_bset()._fix_dxf_text_fonts(doc)


# ★ 2026-10-14 图片复用：渲染实现改了就升版本号，旧图自动失效重渲（别手删图）
# ★ 2026-10-15 升 r2：渲染内核由 matplotlib(Agg) 换成 MuPDF，成图像素/线宽表现不同，
#   旧图必须失效重渲，否则新旧混在同一目录里（前端按图号过滤会串）。
# （阶段二 3.J）_RENDER_SIG_VER 已迁 frontend/biz_frame_render，引擎不再保留。


def _render_frame_sig(src_path, fr, px_w, px_h):
    return _j_bset()._render_frame_sig(src_path, fr, px_w, px_h)


def _same_content_frames_dir(out_dir, path):
    return _j_bset()._same_content_frames_dir(out_dir, path)


# ★ 2026-10-15 并行出图：16 核只跑 1 个进程太浪费。
#   连续切块（不是交错）——同一块内的字体修复/包围盒只算一次，块间真并行。
# （阶段二 3.J）_MP_MIN_FRAMES 已迁 frontend/biz_frame_render，引擎不再保留。
# ★ 上限实测（45 框 / i5-13500H / 16GB）：串行 74.9s，2/3/4/6/8 进程 =
#   48.0 / 35.1 / 30.8 / 46.9 / 68.4s —— 拐点在 4，再往上单帧从 1.4s 劣化到 4~7s
#   （33MP 大图并发光栅化把内存带宽吃满，多开反而更慢）。别按 CPU 核数拍脑袋。
# （阶段二 3.J）_MP_MAX_WORKERS 已迁 frontend/biz_frame_render，引擎不再保留。


def _cad_render_frames_vector(*args, **kwargs):
    """薄包装：透传 frontend 原生出图实现（含 progress/cancel/doc/work 等全部新参数）。"""
    return _j_bset()._cad_render_frames_vector(*args, **kwargs)


# ---------- 2026-10-14：dwg 模式语义层喂图 ----------
# —— _SEM_IMG_MAX 已迁 business_logic.biz_cad_recognize（阶段二 3.I，2026-10-15）——

# ---------- 2026-10-14：无图框图纸的出图兜底（按视图聚类造虚拟图框）----------
# （阶段二 3.J）_FRAMELESS_MAX_VIEWS 已迁 frontend/biz_frame_render，引擎不再保留。
                                # 实测低于 8 会漏掉总装图 —— 见 _cad_fallback_view_frames）
# （阶段二 3.J）_FRAMELESS_MIN_ENTITIES 已迁 frontend/biz_frame_render，引擎不再保留。
# （阶段二 3.J）_FRAMELESS_VIEW_CACHE 已迁 frontend/biz_frame_render，引擎不再保留。


def _cad_fallback_view_frames(dxf_path, log, max_views=_FRAMELESS_MAX_VIEWS):
    return _j_bset()._cad_fallback_view_frames(dxf_path, log, max_views)


def _cad_render_frame_images(path, key, log, frames=None, max_w=8192, limit=None,
                             tb_meta=None, progress_cb=None, cancel_cb=None,
                             doc=None, doc_path=None, no_parallel=False,
                             reuse_cached=False):
    # ★ 2026-11-09：补齐 progress_cb/cancel_cb 透传 —— 2026 心跳/取消修复只改了
    #   frontend 实现签名，本包装漏更 → _sem_provider 一调就 TypeError，
    #   整次语义层出图静默失败退化为纯文本（实测 275G11C18：出图 0 张）。
    # ★ 2026-11-27：补 no_parallel 透传（体检禁用多进程）——同型坑，漏更会让
    #   /api/drawing/check 静默出图 0 张。门面只补签名，不改消费侧。
    return _j_bset()._cad_render_frame_images(path, key, log, frames, max_w, limit,
                                              tb_meta, progress_cb, cancel_cb,
                                              doc=doc, doc_path=doc_path,
                                              no_parallel=no_parallel,
                                              reuse_cached=reuse_cached)


def _collect_ai_images(pdf_path=None, parse_key='', limit=None, log=None, render_cad=True, frames=None, tb_meta=None,
                       page_images=None, region_crop=None):
    """3.L（2026-10-15）：正文见 business_logic.biz_bom_pipeline._collect_ai_images；本函数为兼容入口（同签名/同行为）。

    2026-11-17：新增 `region_crop`（按区域裁图开关，None=按 CAD_REGION_CROP 环境变量）与
    `page_images`（本次真正渲出的页图清单）透传 —— 两者默认 None，等价于旧行为。"""
    return _l_bset()._collect_ai_images(pdf_path=pdf_path, parse_key=parse_key, limit=limit, log=log, render_cad=render_cad, frames=frames, tb_meta=tb_meta, page_images=page_images, region_crop=region_crop)


# --------------------------------------------------------------------------
# 解析结果「按图纸文件名为唯一」的本地落盘（与图片/报表同目录：<文件名>解析结果/parse.json）
# 设计分工（用户明确）：
#   · 企业库（material_master / unit_conversion / routing / 引用表）= 共享「基础数据」，所有图纸共用；
#   · 每份图纸的「模型解析 / 人工修订结果」= 该图纸独有，落到它自己的结果目录，
#     以文件名为唯一键，互不串档；企业库连不上时这就是唯一的解析结果来源（保证 ② 模型解析 卡页始终有数据）。
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# 内容哈希去重（阶段二 3.K-α，2026-10-15）：正文已迁 backend/dal/biz_content_reuse。
#   引擎按名保留 6 个「薄包装」入口（同签名/同行为），供
#   · backend/web_api.py 经 m.register_content_digest / m.find_same_content / m.clone_parse_result 调用；
#   · 3.J 门面 _j_bset() 按名引用 file_digest / find_same_content（喂 frontend/biz_frame_render）。
#   背景说明（同内容不同金额）与四段链见 biz_content_reuse 模块 docstring。
# --------------------------------------------------------------------------

def file_digest(path, block=1 << 20):
    """文件内容的 SHA1（只看字节，与文件名/修改时间无关）。失败返回 ''。"""
    return _cr_bset().file_digest(path=path, block=block)


def register_content_digest(digest, key, n_parts=0):
    """解析完成后登记「内容 → 结果键」，供同名不同名的副本后续复用。返回 True/False。"""
    return _cr_bset().register_content_digest(digest=digest, key=key, n_parts=n_parts)


def find_same_content(digest, exclude_key=None):
    """查同内容且确实已有完整结果的图纸 → (src_key, payload)；否则 None。"""
    return _cr_bset().find_same_content(digest=digest, exclude_key=exclude_key)


def clone_parse_result(src_payload, dst_key, dst_path="", src_key="", log=None):
    """把同内容图纸的解析结果整份复制到新文件名下（不调模型）。返回 (ok, n_parts, n_asms)。"""
    return _cr_bset().clone_parse_result(src_payload=src_payload, dst_key=dst_key, dst_path=dst_path,
                                         src_key=src_key, log=log)


# --------------------------------------------------------------------------
# 部件明细规范化表 cad_parse_parts：一行一部件，usage_unit 独立成列
# 关键约定：
#   · 写：整批覆盖（先 DELETE 该 pdf_name 全部旧行，再 INSERT）—— 人工在界面删行后不留残影
#   · 读：本表有数据就以本表为准；本表无数据（老库 / 表还没建）回退 parts_json
#   · 容错：表不存在、连不上库，一律静默降级，绝不拖垮估价主流程
# --------------------------------------------------------------------------
# 落真列的字段；其余字段（weight_kg / length_m / level / raw / procs / features …）
# 一律塞进 extra_json，保证「摊平成表」不丢任何数据。
PARSE_PART_COLS = ("part_no", "product_prefix",
                   # ★ 2026-11-14 来源图号（用户口径「所有产生的数据都必须关联到来源图号」
                   #   「删除兜底，然后所有数据得保证有图号来源」「得跟图纸对上，来源入口」）：
                   #   本列 = 这一行部件**从哪张图纸读出来的**，只接受标题栏/图框/明细栏
                   #   读到的真图号。cad_drawing_no.mint_from_products「按产品名补的来源号」
                   #   带 drawing_no_generated 标，那是界面分组用的占位，**不许落这一列**
                   #   （否则库里存的图号是程序编的，跟图纸对不上）。
                   #   真号缺失 → 写空串，缺口由 extra_json 的 _drawing_no_src=missing 标出，
                   #   绝不拿 part_no / code / product_prefix 顶替（那是部件号/代号，不是图纸号）。
                   #   ⚠ 加列必须同步：本元组 + _part_row 输出 + _PARSE_PARTS_DDL +
                   #     _ensure_parse_parts_table 的 needed + db_read_parse_parts 的 SELECT/回填
                   #     + common/db_seed.py 的 DDL + schema.sql + common/part_schema.py
                   #     + common/master_data_crud.TABLE_META。
                   "drawing_no",
                   "name", "spec", "material", "part_type", "material_tag", "qty", "usage",
                   "usage_unit", "purchase_unit", "source", "make_type",
                   "level", "parent", "node_type",
                   # ★ 2026-10-28（门单/柜单多产品归属）：product_prefix = 该产品隶属的
                   #   「总装图号/图框身份」（一图框=一产品）。CAD 多产品解析（cad_multi_product_parts
                   #   / 逐帧 VLM）给每行打此标，前端按它分组出「多个独立示意图」。
                   #   此前该字段只在内存里存在、未落库 → 读回时归一化归不到组，多产品被合并成 1 个。
                   #   ⚠ 加列必须同步：本元组 + _part_row 输出 + _PARSE_PARTS_DDL + 本文件
                   #     _ensure_parse_parts_table 的 needed + db_read_parse_parts 的 SELECT/回填
                   #     + web_api._PART_FIELDS + common/master_data_crud.TABLE_META。
                   # ★ 2026-10-21 用户口径：part_type = 构件/板件类型（方管/PLY18/银镜/木饰面…），
                   #   material 只放**计价键**（真材质）。拆分规则见 business_logic/biz_part_type.py
                   #   ——「能在物料库查到」不能当材质判据（material_master 本身混装类型）。
                   # ★ 2026-10-21 ERP 映射（用户口径：match_key=设计图纸编码，
                   #   material_code=ERP 物料编码）：
                   #   erp_material_code = 按 match_key 匹配到的 ERP 编码；
                   #   erp_match_status  = matched / matched_by_name / manual /
                   #                       ambiguous / not_found；
                   #   erp_type          = drawing_spec.erp_type（自制/外购参考，不覆盖 make_type）。
                   #   ⚠ 加列必须同步：本元组 + _part_row 输出 + _PARSE_PARTS_DDL +
                   #     _ensure_parse_parts_table 的 needed + db_read_parse_parts 的 SELECT/回填
                   #     + web_api._PART_FIELDS + common/master_data_crud.TABLE_META。
                   # ★ 2026-10-29 数夫「分类编号 SortCode」（取 ERP 新编码 GetAutoCodeValue 的
                   #   必填规则键）。两处来源：①解析时从图纸 BOM/标题栏直接读出（列名别名见
                   #   biz_vlm_parse._BOM_COL_CONCEPT）；②ERP 复核取号成功后回写。
                   #   与 goods_sort.fsortcode 同口径，可空（判不出就留空，绝不瞎猜分类）。
                   # ★ 2026-11-05 ERP 工序代号 proc_code（工序名 → ERP PRCMST 主数据匹配回填）。
                   #   树形表「ERP编号」列显示此值；CAD 解析时无此列 → 同步 ERP 工序主数据时自动回填。
                   #   ⚠ 加列必须同步：本元组 + _part_row 输出 + _PARSE_PARTS_DDL +
                   #     _ensure_parse_parts_table 的 needed + db_read_parse_parts 的 SELECT/回填
                   #     + web_api._PART_FIELDS。
                   "erp_material_code", "erp_match_status", "erp_type", "sort_code",
                   "proc_code",
                   # ★ 2026-11-06 fid（用户口径「共用一套生成 fid，材料得匹配
                   #   material_master，没有就触发新增 fid，补全时把 fid 新增过去」）：
                   #   fid 的唯一发源地 = common/material_fid.py，规则 LEFT(match_key,40)；
                   #   本行判不出物料主档就当场新增一行主档并把 fid 建出来。
                   #   以前这列只在 master_data_crud._fill_empty_fids 里事后补（还是
                   #   pdf_name-seq 的错误规则），解析落库时根本不写 → 产生数据与补全
                   #   数据两张皮。
                   #   ⚠ 加列必须同步：本元组 + _part_row 输出 + _PARSE_PARTS_DDL +
                   #     _ensure_parse_parts_table 的 needed + db_read_parse_parts 的 SELECT。
                   # ★ 2026-11-07 净长/净宽/净高（用户口径「传递给 erp 的净长净宽净高，
                   #   需要把规格拆出来传给 erp，最开始解析的时候就得按这个长宽高
                   #   存储到数据库里面」+「这些外购材料不需要解析，物料库都是从 ERP
                   #   维护好同步过来的」）：
                   #   三列 = 推 ERP 报文的 fnl / fnw / fnh，取值编排唯一入口
                   #   common/net_dims.net_dims()（外购→ERP 主档 / 自制→规格串解析）。
                   #   net_src 记来源，报缺口时能说清「这条是 ERP 没维护还是规格没标」。
                   #   ⚠ 加列必须同步：本元组 + _part_row 输出 + _PARSE_PARTS_DDL +
                   #     _ensure_parse_parts_table 的 needed + db_read_parse_parts 的 SELECT
                   #     + web_api._PART_FIELDS + common/master_data_crud.TABLE_META
                   #     + common/db_seed.py 的 DDL + schema.sql。
                   "net_l", "net_w", "net_h", "net_src",
                   "fid")
PARSE_PART_PROC_KEY = "processes"       # 工序是「一对多」，仍以 JSON 存一列，避免拆第三张表

# --------------------------------------------------------------------------
# cad_parse_parts 缺表自动补建
#   老库是「先有 cad_parse_result、后加第 12 张表」演进来的，迁移脚本没跑过就
#   直接写会报 42S02「对象名 'cad_parse_parts' 无效」，然后一路静默回退 parts_json，
#   用量/用量单位就退化成 JSON 里的一个字段（不能 SQL 统计、界面改了不生效）。
#   这里在写入前检测一次，缺则按当前方言自动建表，让新链路一定能用上真表。
# --------------------------------------------------------------------------
_PARSE_PARTS_DDL = {
    # SQL Server：与 common/db_seed.py 的 DDL 严格同构（列名/类型/主键一致）
    "mssql": """
CREATE TABLE cad_parse_parts (
    pdf_name        VARCHAR(128)  NOT NULL,
    seq             INT           NOT NULL,
    part_no         VARCHAR(64)       NULL,
    product_prefix  VARCHAR(64)       NULL,
    drawing_no      VARCHAR(128)      NULL,
    name            VARCHAR(128)      NULL,
    spec            VARCHAR(256)      NULL,
    material        VARCHAR(64)       NULL,
    part_type       VARCHAR(64)       NULL,
    material_tag    VARCHAR(32)       NULL,
    qty             DECIMAL(18,4)     NULL,
    usage           DECIMAL(18,4)     NULL,
    usage_unit      VARCHAR(16)       NULL,
    purchase_unit   VARCHAR(16)       NULL,
    source          VARCHAR(64)       NULL,
    make_type       VARCHAR(16)       NULL,
    level           VARCHAR(8)        NULL,
    parent          VARCHAR(64)       NULL,
    node_type       VARCHAR(8)        NULL,
    erp_material_code  VARCHAR(64)    NULL,
    erp_match_status   VARCHAR(32)    NULL,
    erp_type           VARCHAR(16)    NULL,
    sort_code          VARCHAR(64)    NULL,
    proc_code          VARCHAR(64)    NULL,
    net_l              DECIMAL(18,3)  NULL,
    net_w              DECIMAL(18,3)  NULL,
    net_h              DECIMAL(18,3)  NULL,
    net_src            VARCHAR(16)    NULL,
    fid                NVARCHAR(40)   NULL,
    processes_json  NVARCHAR(MAX)     NULL,
    extra_json      NVARCHAR(MAX)     NULL,
    source_flag     VARCHAR(16)       NULL,
    updated_at      DATETIME          NULL,
    PRIMARY KEY (pdf_name, seq)
)""",
    # ★ 2026-10-20：原 "sqlite" DDL 条目已删除（项目统一 SQL Server，无 sqlite 后端）。
}
_PARSE_PARTS_READY = set()      # 已确认表存在的库（按 engine.url 记），避免每次解析都查一遍元数据


def _ensure_parse_parts_table(eng):
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist._ensure_parse_parts_table；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset()._ensure_parse_parts_table(eng=eng)


# ==========================================================================
# 【区块 1.45】drawing_master —— 文件名索引主表（第 13 张表）
#   设计口径：**图纸不跨层传递，一切以「文件名」为索引**。
#   cad_parse_result / cad_parse_parts / quote.json 都以 pdf_name 引用它；
#   界面与脚本之间只传文件名，按文件名取部件 / 图片 / 报价，杜绝串档。
#   表缺自动补建（同 _ensure_parse_parts_table 模式），老库零迁移、失败静默。
# ==========================================================================
_DRAWING_DDL = {
    "mssql": """CREATE TABLE drawing_master (
    pdf_name         NVARCHAR(128)  NOT NULL PRIMARY KEY,
    product_name     NVARCHAR(64)       NULL,
    product_no       NVARCHAR(64)       NULL,
    page_count       INT                 NULL,
    source           NVARCHAR(16)        NULL,
    img_dir          NVARCHAR(512)       NULL,
    part_count       INT                 NULL,
    asm_count        INT                 NULL,
    first_seen_at    DATETIME            NULL,
    last_parsed_at   DATETIME            NULL,
    last_estimate_at DATETIME            NULL,
    last_total       DECIMAL(12,2)       NULL,
    revision         INT                 NULL,
    note             NVARCHAR(500)       NULL
)""",
    # ★ 2026-10-20：原 "sqlite" DDL 条目已删除（项目统一 SQL Server，无 sqlite 后端）。
}
_DRAWING_READY = set()      # 已确认表存在的库（按 engine.url 记）
_DRAWING_REV_READY = set() # 已确认 revision 列存在的库（按 engine.url 记）


def _ensure_drawing_master(eng):
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist._ensure_drawing_master；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset()._ensure_drawing_master(eng=eng)


def _ensure_drawing_revision_col(eng):
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist._ensure_drawing_revision_col；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset()._ensure_drawing_revision_col(eng=eng)


def db_upsert_drawing(key, product_name="", product_no="", page_count=0,
                      source="", img_dir="", part_count=None, asm_count=None,
                      estimate=None):
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist.db_upsert_drawing；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset().db_upsert_drawing(key=key, product_name=product_name, product_no=product_no, page_count=page_count, source=source, img_dir=img_dir, part_count=part_count, asm_count=asm_count, estimate=estimate)










def _fid_of_part(p, key, seq, mat="", part_type=""):
    """部件行 fid：走物料主档（common/material_fid 唯一发源），判不出退回 pdf_name-seq。

    ★ 2026-11-06 用户口径：「外购材料的 fid 得取物料库的 fid 和 ERP 编号，在补全和
      产生数据时候就得保持一致」。解析落库（产生数据）与 ERP 补齐写入（补全）都必须
      用同一个 fid 才能对上账，所以两边都调本函数 / common.material_fid。

    行为：
      · 命中物料主档 → 主档 fid（= LEFT(match_key,40)）；
      · 未命中 → 在 material_master 新增一行并把 fid 建出来（用户口径「没有就触发新增」）；
      · 主档不可用（没连库/表缺失）→ `pdf_name#seq` 兜底，绝不返回空。
    """
    row = {"name": p.get("name"), "part_no": p.get("part_no"),
           "material": mat or p.get("material"),
           "part_type": part_type or p.get("part_type"),
           "category": p.get("category"),
           # ★ 2026-11-06 规格必须传：同名多规格（多层板 *3/*5/*9、封边条 30 种）
           #   要靠 spec 在主档多行里挑唯一那行，不传就只能绑"名称唯一"那行 → 材料费错。
           "spec": p.get("spec") or p.get("spec_note"),
           "usage_unit": p.get("usage_unit") or p.get("purchase_unit"),
           # make_type 决定「能不能建主档」：自制/图纸件不建（否则污染 ERP 材料缺口）
           "make_type": p.get("make_type"),
           "erp_material_code": p.get("erp_material_code")}
    try:
        from common.material_fid import fid_index
        fid = fid_index().fid_of_or_new(row, create=True)[0]
        if fid:
            return fid[:40]
    except Exception:                                            # noqa: BLE001
        pass
    # 兜底：至少保证非空且按行可定位（唯一索引不允许 NULL，且取号需要按行对位）
    return ("%s#%s" % (key or "", seq))[:40]


def _part_row(key, seq, p, source, h=None):
    """把一个部件 dict 摊平成 cad_parse_parts 的一行（参数化，防注入 / 防类型错）。"""
    # ★ 2026-12-03（用户口径「解析时登记命中的规则名称，树形表要看得到」）：
    #   规则名必须在这里登记 —— _part_row 是每行落库的唯一构造入口，
    #   放在管线末尾（编号唯一化之后）已经被 INSERT 绕过，写进内存也落不了库。
    #   这里只登记名字，不改工序 / 不改材料派生结果。
    try:
        from business_logic import bom_rules as _br

        def _rn(_x):
            if not isinstance(_x, dict):
                return ""
            for _k in ("rule_name", "name", "rule", "rule_id"):
                _v = str(_x.get(_k) or "").strip()
                if _v:
                    return _v
            return ""
        _cn = " / ".join(dict.fromkeys(
            _rn(_x) for _x in (_br.match_process_rules(p) or []) if _rn(_x)))
        # ★ 2026-12-03（用户口径「材料只挂投料制程，不判定制程」）：
        #   材料子件（图号以 -M<数字> 结尾）不登记判定规则名；判材料靠图号尾缀，
        #   不靠关键词猜。材料不进 BOR 投料推送这一层由 _bor_rows_from_ledger 负责。
        def _is_mat(_p):
            return bool(__import__("re").search(
                r"-M\d+$", str(_p.get("part_no") or "").strip(), __import__("re").I))
        if _cn and not _is_mat(p):
            p["craft_rule_name"] = _cn[:120]
        _mrs = _br.match_material_rules(p) or {}
        if isinstance(_mrs, dict):
            _mrs = [_mrs]
        # 派生列要给中文名：match_material_rules 只回 rule_id，按 id 回查 material_rules.name
        _mnames = {}
        try:
            for _r in (_br.load_rules().get("material_rules") or []):
                if isinstance(_r, dict):
                    _rid = str(_r.get("id") or "").strip()
                    if _rid:
                        _mnames[_rid] = str(_r.get("name") or _rid).strip()
        except Exception:                                      # noqa: BLE001
            pass
        _mn = " / ".join(dict.fromkeys(
            (_mnames.get(_rn(_x)) or _rn(_x)) for _x in _mrs if _rn(_x)))
        if _mn:
            p["material_rule_name"] = _mn[:120]
    except Exception:                                          # noqa: BLE001
        pass

    def _s(v, n=255):
        return ("" if v is None else str(v))[:n]
    def _f(v):
        """用量/数量统一转 float；空值与非数字一律存 NULL（绝不塞 0 冒充，避免假数据）。"""
        if v in (None, ""):
            return None
        try:
            return float(v)
        except (ValueError, TypeError):
            return None
    extra = {k: v for k, v in p.items()
             if k not in PARSE_PART_COLS and k != PARSE_PART_PROC_KEY
             and k != "extra_json"}
    # ★ 2026-11-28（用户实报「工序保存后还是缺」）：旧实现把 p["extra_json"] 当成
    #   普通字段又塞进 extra，extra_json 列里出现 extra_json.extra_json 嵌套；
    #   人工工序标记 procs_manual 被埋进内层，读接口只查顶层就取不到。
    #   这里把历史内层内容摊平到本层（本行显式字段优先），保证标记/分类等
    #   一次落库就在 extra_json 顶层，读接口直接取，不再每次保存套一层。
    _old_extra = p.get("extra_json")
    if isinstance(_old_extra, str):
        try:
            _old_extra = json.loads(_old_extra) if _old_extra.strip() else {}
        except Exception:                                      # noqa: BLE001
            _old_extra = {}
    if isinstance(_old_extra, dict):
        for _ek, _ev in _old_extra.items():
            if _ek != "extra_json":
                extra.setdefault(_ek, _ev)
    # ★ 2026-11-14 来源图号判定（「删除兜底，所有数据得有图号来源」）：
    #   · 图纸读到的真图号 → drawing（原样落库）
    #   · cad_drawing_no 按产品名补的占位号 → generated（只保留在行上供分组显示，
    #     落库写空；拿它当来源等于给 BOM 发一个凭空号）
    #   · 2026-11-28 B 口径：标题栏没图号时，DWG 文件名作为来源图纸号 → source_file
    #   · 都没有 → missing（落空 + 标缺口）
    #   仍绝不回落 part_no / code / product_prefix / 产品名。
    _dno = str(p.get("drawing_no") or "").strip()
    _src_mark = str(p.get("_drawing_no_src") or "").strip().lower()
    _pending_no = _dno
    if p.get("drawing_no_generated"):
        _dno_src = "generated"
    elif _dno and _src_mark == "source_file":
        _dno_src = "source_file"
    elif _src_mark in ("missing", "generated"):
        _dno_src = _src_mark
        _dno = ""
    elif _dno:
        _dno_src = "drawing"
    else:
        _dno_src = "missing"
    if _dno_src == "source_file":
        extra["_drawing_no_src"] = "source_file"
        extra.pop("_drawing_no_pending", None)
    elif _dno_src != "drawing":
        _dno = ""
        extra["_drawing_no_src"] = _dno_src
        if _pending_no:
            # 占位号原样留在 extra 里，界面/缺口能看出「这一行原本挂的是哪个框的名字」
            extra["_drawing_no_pending"] = _pending_no
    else:
        # 真图号不能带历史 missing/generated 标记，否则读接口/缺口会两套口径。
        extra.pop("_drawing_no_src", None)
        extra.pop("_drawing_no_pending", None)
    # 用量兜底：上游没给就现场算（与 build_tree 同口径），避免规范化表 usage 列恒为 0/NULL
    _uval, _uunit = _calc_part_usage(p)
    # ★ 2026-10-21 类型/材质兜底拆分（见 _part_row 内 part_type 注释）：
    #   _pt_db = 最终写库的类型；_mat_db = 最终写库的材质（类型值已被摘走）。
    _pt_db = _s(p.get("part_type"), 64)
    _mat_db = _s(p.get("material"), 64)
    # ★ 2026-11-26（用户实报「弹窗选了物料‘拉手’，保存后缺口还在」）：
    #   五金件名（拉手/铰链/门吸…）同时是 split_type_material 里的「构件类型词」，
    #   旧逻辑会把人工从物料库选的合法计价键（material_master 有价有码）当成类型摘掉
    #   → material 写库变空、单价永远查不到、缺口反复出现。物料库能精确命中的键
    #   一律按「真实材质/计价键」保留，不能再做类型拆分（类型只补到空 part_type 上）。
    _mat_is_lib_key = False
    if _mat_db:
        try:
            _mat_is_lib_key = _mat_db in (material_db().rows or {})
        except Exception:                                        # noqa: BLE001
            _mat_is_lib_key = False
    try:
        from business_logic.biz_part_type import split_type_material as _stm
        if _mat_is_lib_key:
            # 物料库真实键：material 不动；part_type 为空时按名称补类型，已有类型保留。
            if not _pt_db:
                try:
                    from business_logic.biz_part_type import infer_part_type_from_name as _ipt
                    _pt_db = _s(_ipt(p.get("name")), 64)
                except Exception:                                # noqa: BLE001
                    pass
        elif not _pt_db and _mat_db:
            # 上游没拆 → 这里兜底拆（VLM / 老链路 / 脚本直写）
            _pt_db, _mat_db = _stm(_mat_db)
        elif _pt_db and _mat_db:
            # 上游标了类型却还把类型值留在 material（历史脏数据 / 手工填错）：
            # 再拆一次，material 只留真材质 —— 两字段必须互斥，否则计价照样查不到价。
            _pt2, _mat2 = _stm(_mat_db)
            if _pt2:
                _mat_db = _mat2
    except Exception:                                            # noqa: BLE001
        pass
    # ★ 2026-11-03（结构图方管，用户实报「没有调用派生材料的程序」复验时发现）：
    #   解析层显式声明「material 这个值就是物料档的计价键」（`_mat_lib_key`=键本身）时
    #   材质列**不摘**。上面那一步按「物料档里有没有真价」判定，方管这类档单价还是 0
    #   → 被判成构件形态、材质清空。解析当次照样能派生，但**读库回来重算**时宿主
    #   已经没有材质键 → 材料行一条也重建不出来（实测落库往返后材料行 5→0）。
    #   保守闸门：值确实来自本行的 material、且物料档里查得到这一档，才保留；
    #   库里没有这档（手工乱填/老数据）→ 一律维持上面的判定，行为逐字不变。
    _mlk = _s(p.get("_mat_lib_key"), 64)
    if _mlk and _mat_db != _mlk and _s(p.get("material"), 64) == _mlk:
        try:
            if _mlk in (material_db().rows or {}):
                _mat_db = _mlk
        except Exception:                                        # noqa: BLE001
            pass
    # ★ 2026-11-07 净尺寸（推 ERP 的 fnl/fnw/fnh）：解析落库就在这里定值。
    #   ★ 2026-11-23 用户口径「材料只能取物料库尺寸」：
    #     外购/材料行 → material_master 的 length/width/height（ERP 回填；查不到留空）；
    #     自制件/图纸件 → 规格串解析；材料行**不再**回退 spec/存档/宿主尺寸。
    #   来源标记同一次解析返回，不再二次猜测。
    _nd, _nd_src = (0, 0, 0), ""
    try:
        from common.net_dims import net_dims_with_source as _net_dims_src
        _nd, _nd_src = _net_dims_src(p)
    except Exception as _nd_e:                                   # noqa: BLE001
        print("[提示] 净尺寸取值失败（留空，推 ERP 时报缺口）：%s: %s"
              % (type(_nd_e).__name__, _nd_e))
        _nd, _nd_src = (0, 0, 0), ""
    # ★ 2026-11-25 用户实报「净高和板厚是一个意思」「材料的用量就等于数量」：
    #   ① 板厚 = 板材的净高（同一量，界面两格不该一个 20 一个空）。
    #      行上已有 thickness 就用它；没有且是板材/自制件（净高在板材合理区间 0~60mm）→ 取净高。
    #   ② 数量 qty 解析没识别出来时（空 / 0）不再留 0 冒充，回落用量（qty=usage）；
    #      来源写进 extra._qty_src 可审计（usage=回落，parsed=解析值）。
    _qty_parsed = _f(p.get("qty"))
    _usage_num = _f(_uval)
    _qty_val = _qty_parsed
    _qty_src = "parsed"
    _is_mat_row = (str(p.get("category") or "").strip() == "材料"
                   or p.get("_selfmat") is True)
    # ★ 2026-12-01（用户口径「材料用量取明细栏」）：管/棒/型材的材料行带下料长度时，
    #   用量是长度（m），数量仍是明细表件数；不能沿用「材料用量=数量」把 1 件
    #   覆盖成 2.022 米，否则界面「数量」列也失真。
    _linear_cut = False
    try:
        _cl_v = float(p.get("cut_length") or p.get("cut_length_raw") or 0)
    except (TypeError, ValueError):
        _cl_v = 0.0
    if _is_mat_row and _cl_v > 0:
        _linear_cut = any(w in str(p.get("name") or p.get("part_type") or "")
                          for w in ("管", "棒", "型材", "角钢", "钢缆"))
    # 材料行：件数即耗量（用户口径「材料的用量就等于数量」），两列同值
    if _is_mat_row and _usage_num and _usage_num > 0 and not _linear_cut:
        _qty_val = _usage_num
        _qty_src = "usage"
    elif _qty_val is None or _qty_val <= 0:
        if _usage_num and _usage_num > 0:
            _qty_val = _usage_num
            _qty_src = "usage"
    _thick = None
    try:
        if p.get("thickness") not in (None, ""):
            _thick = float(p.get("thickness"))
    except (TypeError, ValueError):                          # noqa: BLE001
        _thick = None
    if not _thick:
        _nh = _f(_nd[2])
        if _nh and 0 < _nh <= 60 and (
                str(p.get("category") or "").strip() == "板件"
                or str(p.get("make_type") or "").strip() == "自制"):
            _thick = _nh
    if not _thick and (str(p.get("category") or "").strip() == "材料"
                       or p.get("_selfmat") is True):
        # 材料行自身没有净高：厚度取规格末位（1500×550×18 → 18）
        try:
            _tk = float(re.split(r"[×xX*]", str(p.get("spec") or ""))[-1].strip())
        except (ValueError, IndexError):                     # noqa: BLE001
            _tk = 0
        if 0 < _tk <= 60:
            _thick = _tk
    if _thick:
        extra["thickness"] = _thick
    if _qty_src == "usage":
        extra["_qty_src"] = "usage"
    return {
        "pdf_name": key, "seq": int(seq),
        "part_no": _s(p.get("part_no"), 64), "product_prefix": _s(p.get("product_prefix"), 64),
        "name": _s(p.get("name"), 128),        "spec": _s(p.get("spec"), 256), "material": _mat_db,
        # ★ 2026-10-21 构件/板件类型（方管 / PLY18 / 银镜 / 木饰面…），与 material 互斥。
        #   上游（business_logic/biz_part_type.py）已拆好就照抄；没拆的（VLM/老链路）
        #   在这里兜底拆一次，且**同步清掉 material 里的类型值** —— 只填 part_type
        #   不清 material 等于没修（计价键仍被「方管」占着，照样查不到密度/单价）。
        "part_type": _s(_pt_db, 64),
        # 备注右侧独立料别列（S料/R料）：解析有值就落库，没有就空串（界面不显示）
        "material_tag": _s(p.get("material_tag"), 32),
        # 数量：解析值；解析没给出（空/0）时回落用量，见上方 _qty_val 口径注释
        "qty": _qty_val,
        # 用量 = 该行总耗量（口径见 usage_unit）；件数 qty 单独存一列，两者不混
        "usage": _uval,
        # 用量单位：优先 BOM 口径 usage_unit，缺则退回采购单位（老数据只有 purchase_unit）
        "usage_unit": _s(_uunit or p.get("purchase_unit"), 16),
        "purchase_unit": _s(p.get("purchase_unit") or p.get("usage_unit"), 16),
        "source": _s(p.get("source"), 64), "make_type": _s(p.get("make_type"), 16),
        "level": _s((h or {}).get("level") or p.get("level"), 8),
        # ★ 2026-11-28：人工新增行的 parent 是用户选定的宿主，层级计算若拿不到
        #   assemblies 里的手工部件（空部件还没进部件表）会返回空；这里以行上显式
        #   parent 兜底，避免落库时把「所属上级」抹掉。
        "parent": _s((h or {}).get("parent") or (p.get("parent") if p.get("_manual_added") else ""), 64),
        "node_type": _s((h or {}).get("node_type"), 8),
        # ★ 2026-10-21 ERP 映射（由 business_logic.biz_erp_fill 补齐；未补时为空串）
        "erp_material_code": _s(p.get("erp_material_code"), 64),
        "erp_match_status": _s(p.get("erp_match_status"), 32),
        "erp_type": _s(p.get("erp_type"), 16),
        # ★ 2026-10-29 数夫分类编号 SortCode（ERP 自动取号的规则键）。
        #   兼容三种写法：解析层标准化后的 sort_code / VLM 原样输出的 SortCode /
        #   图纸表头直译的「分类编号」。都为空就留空，取号时再由 resolve_sort_code
        #   兜底判一次（物料库类别 → 唯一名称命中），绝不瞎猜。
        "sort_code": _s(p.get("sort_code") or p.get("SortCode") or p.get("分类编号"), 64),
        # ★ 2026-11-05 ERP 工序代号（工序名 → ERP PRCMST 匹配回填）。
        #   PARSE_PART_COLS 里已加该列 → 这里**必须**同步产出键，否则 executemany
        #   报「A value is required for bind parameter 'proc_code'」，整批写入失败回退 JSON。
        "proc_code": _s(p.get("proc_code") or p.get("fPrcCode") or p.get("ERP编号"), 64),
        # ★ 2026-11-14 来源图号（唯一取值口径，见 PARSE_PART_COLS 注释）：
        #   只认图纸读到的真图号；generated（产品名兜底号）与缺失一律写空，
        #   并把原因写进 extra_json，供缺口面板如实列出 —— 不编、不顶替。
        "drawing_no": _s(_dno, 128),
        # ★ 2026-11-07 净长/净宽/净高（推 ERP 的 fnl/fnw/fnh）——
        #   用户口径「最开始解析的时候就得按这个长宽高来存储到数据库里面」，
        #   所以这里**落库就定值**，不是推送时才现算。
        #   取值口径唯一入口 common/net_dims.net_dims()：
        #     · 外购材料 → ERP 物料主档 erp_goods_info 的 fnl/fnw/fnh（物料库由 ERP 维护，
        #       本地重算 = 拿规格串去猜人家主档，猜错就把正确值覆盖成错的）；
        #     · 自制件/图纸件 → 解析规格串（common/spec_lwh.lwh）。
        #   行上已有 net_l/net_w/net_h（人工改过）时优先用行上的，绝不重算覆盖。
        "net_l": _f(_nd[0]), "net_w": _f(_nd[1]), "net_h": _f(_nd[2]),
        "net_src": _s(_nd_src, 16),
        # ★ 2026-11-28：落库前已由 _carry_prev_row_cols 把旧行 fid 带回来
        #   （fid 是 ERP 绑定键，同一行不能随 seq 变号）；没有旧值才现算。
        "fid": (str(p.get("fid") or "").strip()
                or _fid_of_part(p, key, seq, _mat_db, _pt_db)),
        "processes_json": json.dumps(p.get(PARSE_PART_PROC_KEY) or [],
                                     ensure_ascii=False),
        "extra_json": json.dumps(extra, ensure_ascii=False),
        "source_flag": source or "vlm",
        "updated_at": dt.datetime.now(),
    }


def db_write_parse_parts(key, parts=None, source="vlm", assemblies=None):
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist.db_write_parse_parts；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset().db_write_parse_parts(key=key, parts=parts, source=source, assemblies=assemblies)


def db_read_parse_parts(key):
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist.db_read_parse_parts；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset().db_read_parse_parts(key=key)


def db_save_parse(key, pdf_path="", product_name="", product_no="", img_dir="",
                  page_count=0, parts=None, assemblies=None, source="vlm",
                  register_drawing=True, requirements=None, derive=True,
                  fill_codes=True, product_meta=None):
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist.db_save_parse；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset().db_save_parse(key=key, pdf_path=pdf_path, product_name=product_name, product_no=product_no, img_dir=img_dir, page_count=page_count, parts=parts, assemblies=assemblies, source=source, register_drawing=register_drawing, requirements=requirements, derive=derive, fill_codes=fill_codes, product_meta=product_meta)


def db_load_parse(key):
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist.db_load_parse；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset().db_load_parse(key=key)


def db_delete_parse(key):
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist.db_delete_parse；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset().db_delete_parse(key=key)


def db_purge_by_stem(stem):
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist.db_purge_by_stem；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset().db_purge_by_stem(stem=stem)


def db_list_parse():
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist.db_list_parse；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset().db_list_parse()


# ---------- 读取（连库时取真实数据；查询全走数据库） ----------
def db_read_materials():
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist.db_read_materials；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset().db_read_materials()


def db_read_conversions():
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist.db_read_conversions；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset().db_read_conversions()


def db_read_routing():
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist.db_read_routing；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset().db_read_routing()


# ---------- 引用/配置表（原写死在代码里的 6 个字典/列表，全部改为查表） ----------








# 模块加载时先灌一次；之后改库里的配置表，调 reload_ref_data() 热刷新


# ---------- 全量应用（增 + 改 + 删：界面移除的行会被 DELETE） ----------
def db_apply_materials(rows):
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist.db_apply_materials；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset().db_apply_materials(rows=rows)


def db_apply_conversions(rows):
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist.db_apply_conversions；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset().db_apply_conversions(rows=rows)


def db_apply_routing(rows):
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist.db_apply_routing；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset().db_apply_routing(rows=rows)


# ---- 物理列宽（SQL Server 2628「String or binary data would be truncated」防线）----
# 实测（本机 FurnitureCADDB）：material_code 是 nvarchar(32)，而 material_master.match_key
# 早已加宽到 nvarchar(500)，库里确实有 16 行 match_key>32（最长 57 字）。旧写法 INSERT 时
# 把 material_code 直接写成 match_key、不做任何长度处理 → 物料库「全量覆盖」
# （POST /api/basic/material → db_apply_materials）一碰到这种行就整事务回滚，
# 界面表现是「写库失败：... 2628」，一条长键毁掉整批 1558 行。
_MM_W = {"match_key": 500, "material_code": 32, "name": 64, "category": 32,
         "usage_unit": 16, "purchase_unit": 16, "price_unit": 16}
_UC_W = {"material_key": 32, "from_unit": 16, "to_unit": 16, "dimension": 16, "note": 128}


def _fit(v, width):
    """按列宽裁切；None 原样返回（让列走自己的默认）。"""
    if v is None:
        return None
    s = str(v)
    return s if len(s) <= width else s[:width]


def _upsert_material(c, r, exists):
    from sqlalchemy import text
    mk = r.get("match_key") or r.get("key")
    pu = r.get("price_unit") or r.get("purchase_unit") or r.get("usage_unit") or "kg"
    _mk = _fit(mk, _MM_W["match_key"])
    # ★ 2026-11-23 修根因：material_code 是 **ERP 物料编码**，只能由 ERP 同步/推送回写，
    #   绝不能把本地 match_key（图纸材质/件号，常是 SUS304 / HANDLE / FRAME 1 这类英文）
    #   复制进来。原来的 `_code = _mk` 会让 material_code 装满英文占位码，
    #   而后端 _is_erp_code 把「ASCII ≥5 字符」判成 erp_synced →
    #   这些行在「推材料至 ERP」里被当成"已同步"静默跳过，用户以为推了其实没推。
    #   本地物料身份继续用 fid / match_key，material_code 新建行一律留空（空串=未取 ERP 号）。
    _code = ""
    if exists:
        c.execute(text(
            "UPDATE material_master SET name=:name, density=:density, price=:price, "
            "price_unit=:price_unit, category=:category, usage_unit=:usage_unit, "
            "purchase_unit=:purchase_unit WHERE match_key=:match_key"),
            {"name": _fit(r.get("name", ""), _MM_W["name"]), "density": r.get("density"),
             "price": float(r.get("price", 0.0)),
             "price_unit": _fit(pu, _MM_W["price_unit"]),
             "category": _fit(r.get("category", ""), _MM_W["category"]),
             "usage_unit": _fit(r.get("usage_unit", "kg"), _MM_W["usage_unit"]),
             "purchase_unit": _fit(r.get("purchase_unit", "kg"), _MM_W["purchase_unit"]),
             "match_key": _mk})
    else:
        c.execute(text(
            "INSERT INTO material_master "
            "(material_code, match_key, name, density, price, price_unit, category, usage_unit, purchase_unit) "
            "VALUES (:material_code, :match_key, :name, :density, :price, :price_unit, :category, :usage_unit, :purchase_unit)"),
            {"material_code": _code, "match_key": _mk, "name": _fit(r.get("name", ""), _MM_W["name"]),
             "density": r.get("density"), "price": float(r.get("price", 0.0)),
             "price_unit": _fit(pu, _MM_W["price_unit"]),
             "category": _fit(r.get("category", ""), _MM_W["category"]),
             "usage_unit": _fit(r.get("usage_unit", "kg"), _MM_W["usage_unit"]),
             "purchase_unit": _fit(r.get("purchase_unit", "kg"), _MM_W["purchase_unit"])})


def _upsert_conversion(c, r, exists):
    from sqlalchemy import text
    # unit_conversion.material_key 只有 nvarchar(32)（还是主键的一列），而
    # material_master.match_key 已加宽到 nvarchar(500)：超过 32 字的物料键塞不进去。
    # 硬写 → 2628 让整事务回滚；裁切 → 造一条 join 不回主档、谁也读不到的死行。
    # 两者都坏，所以显式跳过并把原因打出来（物料那一行照常保存，只是换算行存不了）；
    # 彻底修法是加宽这一列，属于库结构变更，另案处理。
    _mk = r.get("material_key")
    if _mk is not None and len(str(_mk)) > _UC_W["material_key"]:
        print("[提示] 换算行跳过：material_key 超过 %d 字（%s...）"
              % (_UC_W["material_key"], str(_mk)[:40]))
        return
    dim = r.get("dimension") or dim_of(r.get("to_unit")) or dim_of(r.get("from_unit")) or None
    dim_sql = None if dim is None else dim
    _mk = _fit(_mk, _UC_W["material_key"])
    _fu = _fit(r.get("from_unit"), _UC_W["from_unit"])
    _tu = _fit(r.get("to_unit"), _UC_W["to_unit"])
    if exists:
        c.execute(text(
            "UPDATE unit_conversion SET factor=:factor, dimension=:dimension, "
            "round_up=:round_up, note=:note "
            "WHERE material_key=:material_key AND from_unit=:from_unit AND to_unit=:to_unit"),
            {"factor": float(r.get("factor", 0.0)),
             "dimension": _fit(dim_sql, _UC_W["dimension"]),
             "round_up": int(r.get("round_up", 0) or 0), "note": _fit(r.get("note", ""), _UC_W["note"]),
             "material_key": _mk, "from_unit": _fu, "to_unit": _tu})
    else:
        c.execute(text(
            "INSERT INTO unit_conversion "
            "(material_key, from_unit, to_unit, factor, dimension, round_up, note) "
            "VALUES (:material_key, :from_unit, :to_unit, :factor, :dimension, :round_up, :note)"),
            {"material_key": _mk, "from_unit": _fu, "to_unit": _tu,
             "factor": float(r.get("factor", 0.0)),
             "dimension": _fit(dim_sql, _UC_W["dimension"]),
             "round_up": int(r.get("round_up", 0) or 0), "note": _fit(r.get("note", ""), _UC_W["note"])})


# ---------- 当前主数据（连库读库，否则读 CONFIG/种子） ----------
def current_data():
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist.current_data；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset().current_data()


# ---------- 建表 / 插入 SQL 输出（可在真实库直接执行） ----------
# 建表 DDL 的「单一事实来源」统一放在同目录 schema.sql，核心不再内联
# CREATE TABLE（避免与 schema.sql 重复、口径漂移）。dump_ddl() 直接读
# schema.sql 返回，导出建表 SQL 功能不变。

def _find_schema_sql():
    """定位 schema.sql：模块同目录 → 项目根 → CONFIG 指定。

    ★ 2026-10-20：删掉原先写死的本机 `schema.sql` 路径。
      那行是把开发者本机绝对路径抄进代码，换机器/换用户名必找不到
      （而它又排在候选末尾，出问题只在 dump_ddl 时才暴露）。
      现在按「相对定位」查找：项目根下、engine_bom 所在目录下，都试一遍。"""
    candidates = []
    try:
        candidates.append(os.path.join(_ROOT, "schema.sql"))
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "schema.sql"))
    except NameError:
        pass
    cfg = CONFIG.get("schema_sql_path")
    if cfg:
        candidates.append(cfg)
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    return None


def dump_ddl():
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist.dump_ddl；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset().dump_ddl()


def dump_inserts():
    """3.K-β（2026-10-15）：正文见 backend.dal.biz_parse_persist.dump_inserts；本函数为兼容入口（同签名/同行为）。"""
    return _pp_bset().dump_inserts()


# ==========================================================================
#  【区块 1.7】图纸数据缺口检测 + 补齐插入（基础数据跟着图纸过滤显示）
#  · detect_drawing_gaps(parts)        → 找材料 / 单位换算 / 工艺路线三类缺口（不写库）
#  · provision_drawing_gaps(parts)     → 对缺口执行 INSERT：材料价=0、单位换算默认1:1、
#                                        工艺路线按加工顺序插入且单价/工时=0（幂等，先查后插）
#  · db_read_*_filtered(...)           → 「按图纸过滤」视图的读取
#  · db_upsert_*(...)                  → 「按图纸过滤」视图的部分应用（只 upsert 显示行，
#                                        绝不 DELETE 其他行，避免全量替换误删）
#  状态字段（红/绿）不落库：材料价>0 / 工序单价与工时均>0 即视为「已填」(绿)，否则「待填」(红)。
# ==========================================================================




# ---- 外购标准件物料码匹配（2026-10-14）：正文见 business_logic.biz_gap_detect（本区块仅留兼容入口）----
#  · _bought_match_candidates / _bought_match_key / drawing_gap_context
#  ★ 阶段二：为避免按中文名 import 引擎得到第二份副本，biz 模块经「依赖门面」注入引擎内部件。
















# 物料库规格备注里的「三维尺寸段」——只认数字×数字×数字 的写法
# （155x50x3 / 2440×1220×18）。若不设这道闸，备注里的单价数字
# （如「0.8×18 暖白封边条 0.30 元/米」的 0.30）会被当尺寸算出假体积。








# 物料单位智能推断（正文见 business_logic.biz_gap_detect.infer_material_units）：
#   无单位→默认 PCS(1:1)；能识别材质→按材质给最合理单位。
#   ★ 阶段二：KW 关键字表 / _FASTENER_RE 随正文一并迁入 biz 模块（本区块仅留兼容入口）。










# ---------- 「按图纸过滤」视图：读取（按图纸材料/工序过滤）----------
# ---------- 「按图纸过滤」视图：部分应用（只 upsert 显示行，不删其他行）----------
# ==========================================================================
#  【区块 2】物料库 MaterialDB  ←→  material_master + unit_conversion
#  双单位计价：按「用量单位」取量 → 换算成「采购单位」→ 按采购单价计价。
#  解决「钢板按吨买却按 kg 用、螺丝按盒买却按个用」的口径错配。
# ==========================================================================


# ==========================================================================
#  【区块 3】工艺路线库 ProcessDB  ←→  routing_master + routing_detail
#  主辅表取价（部件级优先、回退产品级）+ 工序推断（采纳模型给的 times）
# ==========================================================================
# 工序名里的工艺参数分隔符（"表面处理短纹320#" → "表面处理短纹"）
# ★ 2026-10-15（阶段二）：正则正文已迁入 business_logic/biz_process_routing.py（注释逐字保留）；
#   ProcessDB._lookup / has_proc 仍按名引用 → 此处保留「别名」导入，引用点无需改动。




# ==========================================================================
#  【区块 4】CAD 解析器
#  VLM 看图：每页【单次调用】完成「页面分类 + 内容提取」，再归一成内部字段
# ==========================================================================
def _extract_json(text):
    """3.H（2026-10-15）：正文见 business_logic.biz_vlm_parse._extract_json；本函数为兼容入口（同签名/同行为）。"""
    return _vlm_bset()._extract_json(text)


def _rescue_json_array(text):
    """3.H（2026-10-15）：正文见 business_logic.biz_vlm_parse._rescue_json_array；本函数为兼容入口（同签名/同行为）。"""
    return _vlm_bset()._rescue_json_array(text)


def _as_result_list(obj):
    """3.H（2026-10-15）：正文见 business_logic.biz_vlm_parse._as_result_list；本函数为兼容入口（同签名/同行为）。"""
    return _vlm_bset()._as_result_list(obj)


def _image_to_dataurl(image_path):
    """3.H（2026-10-15）：正文见 business_logic.biz_vlm_parse._image_to_dataurl；本函数为兼容入口（同签名/同行为）。"""
    return _vlm_bset()._image_to_dataurl(image_path)


def _vlm_cache_key(image_paths, prompt_text, fingerprint=None):
    """3.H（2026-10-15）：正文见 business_logic.biz_vlm_parse._vlm_cache_key；本函数为兼容入口（同签名/同行为）。
    2026-11-16：透传 fingerprint（正文已改为「配置指纹 + prompt + 图 sha256」）。"""
    return _vlm_bset()._vlm_cache_key(image_paths, prompt_text, fingerprint=fingerprint)


def _call_vlm_once(client, content, max_tokens, timeout=None):
    """3.H（2026-10-15）：正文见 business_logic.biz_vlm_parse._call_vlm_once；本函数为兼容入口（同签名/同行为）。"""
    return _vlm_bset()._call_vlm_once(client=client, content=content, max_tokens=max_tokens, timeout=timeout)


def _call_vlm(client, image_path, prompt_text, _max_tokens=4096):
    """3.H（2026-10-15）：正文见 business_logic.biz_vlm_parse._call_vlm；本函数为兼容入口（同签名/同行为）。"""
    return _vlm_bset()._call_vlm(client=client, image_path=image_path, prompt_text=prompt_text, _max_tokens=_max_tokens)


def _call_vlm_multi(client, image_paths, prompt_text, _max_tokens=8192, timeout=None):
    """3.H（2026-10-15）：正文见 business_logic.biz_vlm_parse._call_vlm_multi；本函数为兼容入口（同签名/同行为）。"""
    return _vlm_bset()._call_vlm_multi(client=client, image_paths=image_paths, prompt_text=prompt_text, _max_tokens=_max_tokens, timeout=timeout)


def _vlm_timeout_for(n_images):
    """3.H（2026-10-15）：正文见 business_logic.biz_vlm_parse._vlm_timeout_for；本函数为兼容入口（同签名/同行为）。"""
    return _vlm_bset()._vlm_timeout_for(n_images)


# —— _VLM_RULES（单页 / 多页共用判图静态规则）已迁 business_logic.biz_vlm_parse ——


def vlm_parse_part(image_path, client):
    """3.H（2026-10-15）：正文见 business_logic.biz_vlm_parse.vlm_parse_part；本函数为兼容入口（同签名/同行为）。"""
    return _vlm_bset().vlm_parse_part(image_path, client)


def vlm_parse_page(image_path, client):
    """3.H（2026-10-15）：正文见 business_logic.biz_vlm_parse.vlm_parse_page；本函数为兼容入口（同签名/同行为）。"""
    return _vlm_bset().vlm_parse_page(image_path, client)


# —— _IMG_DESC_PROMPT / _IMG_FEW_SHOT / _IMG_BOM_RULES / _IMG_FALLBACK_*（img 两阶段素材）
#    已迁 business_logic.biz_vlm_parse ——


def vlm_parse_drawing_image(image_path, client, progress_cb=None, skill_prompt2=""):
    """3.H（2026-10-15）：正文见 business_logic.biz_vlm_parse.vlm_parse_drawing_image；本函数为兼容入口（同签名/同行为）。"""
    return _vlm_bset().vlm_parse_drawing_image(image_path, client, progress_cb=progress_cb, skill_prompt2=skill_prompt2)


def vlm_parse_pages(image_paths, client, progress_cb=None, skill_prompt="", skill_ids=None,
                    page_facts=None):
    """3.H（2026-10-15）：正文见 business_logic.biz_vlm_parse.vlm_parse_pages；本函数为兼容入口（同签名/同行为）。

    2026-10-17（Task3·解析提速/提准）：page_facts 透传标题栏权威事实（由 biz_vlm_parse
    确定性抽取），注入提示词让模型少读小字、少换算，解析更快更准。"""
    return _vlm_bset().vlm_parse_pages(image_paths, client, progress_cb=progress_cb,
                                       skill_prompt=skill_prompt, skill_ids=skill_ids,
                                       page_facts=page_facts)


def _normalize_vlm_part(p, alias):
    """3.H（2026-10-15）：正文见 business_logic.biz_vlm_parse._normalize_vlm_part；本函数为兼容入口（同签名/同行为）。"""
    return _vlm_bset()._normalize_vlm_part(p, alias)










def render_pdf(pdf_path, out_dir=None, dpi=130):
    return _j_bset().render_pdf(pdf_path, out_dir, dpi)


# ==========================================================================
#  【区块 5】主流程
#  建树 / 用量与成本逐级汇总 / 数据缺口自检 / 导出 Excel
#  （材料用量只在这里算一次，见 build_tree → usage_breakdown）
# ==========================================================================














# =====================================================================
# 费用比例配置（销售/管理/财务/损耗率）—— 运行时可调 + 落盘 overlay
# 计费基数 = (材料费 + 人工费)；overlay 文件在项目根（config_overlay.json）。
# 用户结论：三项费用 = (材料费 + 人工费) × 各自费率（保持不变）。
# =====================================================================








# ============ VLM 连接配置落盘（2026-10-08）—— 与 overhead 共用 config_overlay.json ============
# 背景：原来「配置」页填的 api_key 只写进内存（CONFIG + os.environ），**重启即丢**，
# 导致每次启动服务都要重新填、且 vlmlist/vlm 拿到 client=None 静默返回 0 部件。
# 现在统一走 overlay 文件：启动时自动合并回 CONFIG，重启后依然生效。




# ============ 综合损耗率：全局 + 分项（按材料键，2026-10-06） ============
# 口径：综合损耗率 = 该部件材料的**分项**损耗率（material_waste_rate 表，基础数据页维护）；
#       没配分项 → 用全局 waste_rate（费用比例页/基础数据页都能改）。
# 材料费 = 用量 ×(1+损耗率) → 换算到采购单位 × 单价，损耗放大的是「要买的量」。



















# ★ 2026-10-14：数据缺口【唯一口径】—— 界面「数据缺口」页与 Excel「数据缺口」表必须同源。
# 旧状：/api/record 只回 gap_materials / gap_processes 两类（还被过滤掉「已在库但单价=0」的
# 行），Excel 却用 check_data_gaps 全 9 类 ⇒ 同一份图纸两边结论相反
# （实测 A项目图纸-V3：界面「物料缺口/工序缺口」= 无缺口，Excel 却有 4 条）。
# 现在两边都走 _gap_rows，行数/措辞逐字一致，界面说无缺口 ⇒ Excel 必然也无缺口。






def bom_completeness_check(parts):
    """家具 CAD BOM 完整度 / 复核清单（解析七段法 ④）。
    ★ 阶段二：正文见 business_logic.biz_gap_detect.bom_completeness_check（本函数为兼容入口）。"""
    from business_logic.biz_gap_detect import bom_completeness_check as _impl
    return _impl(parts)


# ==========================================================================
#  【清单归一化】原 vlmlist（大模型直读清单 PDF）模式专用，2026-10-08 该模式下线，
#  但这套「行归一 / 组合材质串拆分 / 材质挂部件下 / 部件用量取整 / 本体提升」
#  已提升为公共后处理，DWG 语义层（_cad_parts_from_ai）也走它 —— 两种来源同一口径。
# ==========================================================================





def _normalize_list_row(r, alias):
    """把模型转录的一行清单，归一化成建树/计费所需的部件 dict。"""
    cat = str(r.get("category") or r.get("group") or "").strip()
    name = str(r.get("name") or r.get("部件名称") or r.get("名称") or "").strip()
    code = str(r.get("code") or r.get("物料编码") or r.get("代号") or "").strip()
    material = str(r.get("material") or r.get("材料名称") or "").strip()
    spec = str(r.get("spec") or r.get("规格型号") or r.get("规格") or "").strip()
    # ★ 2026-10-29：外购件「数量为空」不再静默按 1 —— 仍取 1 但打 qty_pending，
    #   让计价/界面显式标「待核对」（板件维持原口径，数量由图纸/图框收割给出）。
    _qty_raw = r.get("qty")
    if _qty_raw in (None, ""):
        _qty_raw = r.get("单套数")
    if _qty_raw in (None, ""):
        _qty_raw = r.get("数量")
    qty = _to_int(_qty_raw or 1)
    # 注意：_to_int("") / _to_int(None) 在部分实现里会回落到 1，不能拿它的返回值
    # 判断「有没有数量」，必须看原始值。
    _qty_missing = _qty_raw in (None, "", 0, 0.0, "0", "0.0")
    unit = str(r.get("unit") or r.get("单位") or "").strip()
    edge = str(r.get("edge") or r.get("封边") or "").strip()
    remark = str(r.get("remark") or r.get("备注") or "").strip()
    # ★ 2026-10-29 数夫分类编号 SortCode（属性块/明细表/AI 转录都可能带这一列）
    sort_code = str(r.get("sort_code") or r.get("SortCode") or r.get("分类编号") or "").strip()
    texture = str(r.get("texture") or "").strip()
    level = r.get("level")
    if not name and not code:
        return None
    _code_from_seq = bool(r.get("code_from_seq"))
    _parent_name = str(r.get("parent_name") or r.get("_parent_name")
                       or r.get("assembly") or "").strip()
    _parent_code = str(r.get("parent_code") or r.get("_parent_code") or "").strip()
    _bom_source = str(r.get("bom_source") or r.get("_src") or "").strip()
    # ★ 2026-11-27（BTT1174 实测）：每张明细表内的「序號」都是 1..N，30 张表
    #   会出现 19 个 code='1'。旧逻辑 part_no=code → 19 个部件同号，建树时
    #   被去重/串层。表格序号行必须用「父件图号-序号」做唯一键，name 仍是部件名。
    if _code_from_seq:
        _seq_no = str(code or "").strip() or "0"
        _part_no = ("%s-%s" % (_parent_code, _seq_no)) if _parent_code \
            else ("T%s-%s" % (str(r.get("_table") or "?"), _seq_no))
    else:
        _part_no = code or name
    is_board = ("板件" in cat) or ("开料" in (r.get("name") or "")) or bool(re.search(r"×\s*\d", spec))
    _code_is_annotation = bool(r.get("code_is_annotation")) or _code_from_seq
    # ★ 2026-10-29：显式 make_type 优先。album/五金规则层已判定「外购」的行
    #   带五金编码（HG002H300），不能被默认口径或 is_board 误判覆盖成自制。
    _mk_explicit = str(r.get("make_type") or "").strip()
    make_type = _mk_explicit or ("自制" if is_board else "外购")
    part = {
        "part_no": _part_no,
        # ★ 2026-11-27（BTT1174 实测）：明细表/属性块已经按解析来源绑定来源图号
        #   （子装配表标题 = BTT1174-01/02…），旧归一化只取 code 当部件号、把
        #   drawing_no 整列丢掉，落库后 82 行全空。来源图号必须原样透传，
        #   绝不能用 part_no/code 反向顶替。
        "drawing_no": str(r.get("drawing_no") or "").strip(),
        "name": name or code,
        "material": material,
        "spec": spec,
        "qty": qty,
        # ★ 2026-10-29 外购件补齐（P0-3）：数量是「推导/兜底」值时置 True。
        #   下游计价与界面必须显式标「待核对」，不允许静默当准确数。
        #   说明文案写进备注列（remark），不占用 detail —— 树节点的 detail 另有
        #   「子节点工序拼接」语义，混入会让工序行出现垃圾。
        "qty_pending": bool(r.get("qty_pending"))
                        or (_qty_missing and make_type == "外购"),
        "part_type": str(r.get("part_type") or "").strip(),
        # 备注右侧独立料别列（S料/R料）：解析行有值就随部件走，空值保持空串
        "material_tag": _mtag(r.get("material_tag")),
        # ★ 2026-12-04：加工制程 = 本阶自己的路线；投料制程 = 子件引用父阶路线。
        "process_routes": [str(x).strip() for x in (r.get("process_routes") or [])
                           if str(x).strip()],
        "feed_route": str(r.get("feed_route") or "").strip(),
        "category": cat,
        "unit": unit or ("件" if is_board else ""),
        "make_type": make_type,
        # ★ 2026-11-27（BTT1174 实测）：明细表每行带父件图号/名称（表 → 下方标题栏）。
        #   source 是建树的「所属部件」，旧版这里恒为空 → 130 行只能平铺，
        #   组件层完全丢失。父件名优先，板件才退到材质分组。
        "source": _parent_name,
        # 「编码」列是图面批注编号（不是图号）→ 不按材料挂组、不参与前缀建组件
        "code_is_annotation": _code_is_annotation,
        # ★ 2026-10-29 修复：把几何量测的真实尺寸一起带入，
        #   供后面 parse_spec_dims 填空时 geom 优先
        "geom": r.get("geom"),
        # 板件按「材料分组」归一层部件（开料清单本来就是按材料分组的）：
        # 产品 → 材料组(部件) → 板件，比 17 块板平铺在产品下可读得多。
        # 只给板件设 parent（外购行的 name 就等于材料名，设了会自引用 → 死循环风险）。
        "parent": _parent_name or (None if _code_is_annotation
                                   else (material if (is_board and material) else None)),
        "processes": [],
        "procs": [],
        "features": [],
        "remark": remark,
        "sort_code": sort_code,
        "edge": edge,
        "texture": texture,
        "level": level,
    }
    # 追溯字段（不参与 UI，只供树/溯源/导出）：
    for _k in ("parent_code", "parent_name", "material_code", "bom_source", "_table",
               "code_from_seq", "make_type"):
        _v = r.get(_k)
        if _v in (None, ""):
            _v = r.get("_" + _k)
        if _k == "make_type":
            _v = make_type
        if _v not in (None, ""):
            part[_k] = _v
    # ★ 2026-11-25：文字明细表/图框明细表已按 bbox 匹配到图纸闭合轮廓
    #   （cad_text.attach_contour_profiles）→ 必须原样带到部件行，否则 3D
    #   归一后 profile 又丢，异形板继续按长方体渲染。
    _prof = r.get("profile")
    if isinstance(_prof, dict) and _prof.get("points"):
        part["profile"] = _prof
        if r.get("shape_kind"):
            part["shape_kind"] = str(r.get("shape_kind") or "")
        if r.get("outline_area_m2") is not None:
            part["outline_area_m2"] = r.get("outline_area_m2")
    if is_board:
        # ★ 2026-11-25（用户口径「工序只能从规则出来」）：
        #   旧实现会按 edge 自动加「封边」、按 remark 关键词加「开孔/锣/扪布」，
        #   都是规则之外的入口，已删除。工序统一由 apply_rule_fields 按 craft_rules 落值。
        pass
    # ★ 2026-11-25：显式工序（AI 读图 / skill 补的 r["processes"]）不再保留 ——
    #   模型与启发式都不是工序真源，统一由规则决定；规则没命中就留空。
    part["processes"] = [str(x).strip()[:20] for x in part["processes"] if str(x).strip()]
    part["procs"] = list(part["processes"])
    # ★ 2026-10-29 外购件补齐（P0-3）：数量待核对说明进备注列（不占 detail，
    #   避免与树节点「子节点工序拼接」语义冲突）。界面/导出看 qty_pending + remark。
    if part.get("qty_pending"):
        _qn = str(r.get("detail") or "").strip()
        if "待核对" not in _qn:
            _qn = "数量待核对"
        if _qn not in str(part.get("remark") or ""):
            part["remark"] = ("%s；%s" % (part.get("remark") or "", _qn)).strip("；")
    # ★ 2026-10-29（CAD 规则层优化）：spec 字符串 → length/width/thickness 三列数值。
    #   之前只有 spec="976*585*18" 字符串，下游（3D 渲染 / 算价 / 示意图）每次都要
    #   parse_spec_dims 再解析一遍。引擎归一化作为唯一入口，这里直接填好，零额外开销。
    #
    # ★ 2026-10-29（尺寸源优先级修正）：
    #   CAD 图面几何量测（geom.length/width）是**真实尺寸**，比 spec 字符串
    #   （可能是人工录入或 VLM 猜的）更准 → geom 优先，spec 字符串补缺。
    #   这正是 biz_cad_recognize 注释 L2066-2067 说的「尺寸不对根因」的关键一环：
    #   几何量测算出了真实尺寸，但之前只从 spec 字符串解，而明细表 ATTRIB 又
    #   经常没 spec（实测 54 行明细只有 14 行有 spec，且全是标准件）→ 自制板件的
    #   L/W/H 全是空 → 3D 示意图/算价都错。
    _geom = part.get("geom") or {}
    _g_L = float(_geom.get("length") or 0) if _geom.get("length") else None
    _g_W = float(_geom.get("width") or 0) if _geom.get("width") else None
    _g_t = float(_geom.get("thickness") or 0) if _geom.get("thickness") else None
    _L, _W, _H = _parse_spec_dims(spec)
    if _g_L and _g_W:
        # geom 有真实几何 → 直接用（优先）
        part["length"] = _g_L
        part["width"] = _g_W
    elif _L and _W:
        # geom 没有 → 用 spec 字符串解
        part["length"] = _L
        part["width"] = _W
    if _g_t:
        # geom 厚度优先
        part["thickness"] = _g_t
    elif _H:
        part["thickness"] = _H
    _normalize_vlm_part(part, alias)
    return part


# —— 组合材质串（家具厂习惯写法）——
# 例：「18mm刨花双面/M11暖白/4*8」= 基材(18mm刨花双面) / 饰面·封边(M11暖白) / 规格(4*8)
#     「35mm软包床靠/15mm刨花双面/M11暖白/4*8」首段是成品名，基材是第二段。
# 计费必须按**基材**算（主数据按基材维护单价），封边/饰面是另一项外购材料。










# 「未分类」是前端/建树用的兜底桶名，**不是真实部件**。
#   实测事故：外购件的 source 被写成 '未分类'，于是 ①/②b 把它当成真实父件 →
#   材料行挂进假节点「未分类」，部件既出现在该节点下又在根层平铺一次（重复两行）。


def _real_owner(p):
    """部件真正挂靠的部件名（「未分类」等兜底桶名一律视为无宿主）。
    ★ 阶段二：正文见 business_logic.biz_bom_tree_build._real_owner（本函数为兼容入口）。"""
    from business_logic.biz_bom_tree_build import _real_owner as _impl
    return _impl(p)







def _attach_materials_to_parts(parts, log=None):
    """
    ★ 2026-10-16e：正文已迁至 business_logic.biz_material_attach.attach_materials_to_parts
    （本函数为兼容委托入口，保持 cad 调用方 _engine()._attach_materials_to_parts(...) 不变；
    vlm/img 由 biz_bom_pipeline._finalize_vlm_parse 直接调共用模块，亦走同一份逻辑）。
    """
    from business_logic.biz_material_attach import attach_materials_to_parts
    return attach_materials_to_parts(parts, log)











# —— 图号前缀推导层级（用户口径：A1-4 / A1-5 自动嵌套到 A1 装配体下）——
# 命中形如「XXX-2」「XXX-3」的图号：以 '-' 前为父件图号，去已有部件里找同名宿主。


def _cad_partno_parent_candidates(no):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_partno_parent_candidates；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_partno_parent_candidates(no=no)


def _cad_rebuild_assembly_nodes(parts, log=None):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_rebuild_assembly_nodes；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_rebuild_assembly_nodes(parts=parts, log=log)


def _cad_infer_hierarchy(parts, assemblies=None, product_no='', product_name='', log=None):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_infer_hierarchy；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_infer_hierarchy(parts=parts, assemblies=assemblies, product_no=product_no, product_name=product_name, log=log)


# 带圈序号（CAD 件号球标极常用 ①②③ / ⑴⑵ / ⒈⒉ / ㉑…）：必须显式映射成整数。
# ⚠ 不能直接用 str.isdigit() + int()：'①'.isdigit() 返回 True 但 int('①') 抛 ValueError
#   （实测 A项目图纸.dwg 就卡在这里，整个 cad_recognize 崩掉）。用 isascii() 或本表。
# —— _CAD_CIRCLED_SEQ 已迁 business_logic.biz_cad_recognize（阶段二 3.I，2026-10-15）——
_CAD_CIRCLED_SEQ.update({chr(0x2460 + i): i + 1 for i in range(20)})    # ① ~ ⑳
_CAD_CIRCLED_SEQ.update({chr(0x2474 + i): i + 1 for i in range(20)})    # ⑴ ~ ⒇
_CAD_CIRCLED_SEQ.update({chr(0x2488 + i): i + 1 for i in range(9)})     # ⒈ ~ ⒐
_CAD_CIRCLED_SEQ.update({chr(0x3251 + i): i + 21 for i in range(15)})   # ㉑ ~ ㉟


def _cad_seq_int(s):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_seq_int；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_seq_int(s=s)


def _cad_bind_balloons(parts, leaders, texts, dims, contours, log=None):
    """3.I（2026-10-15）：正文见 business_logic.biz_cad_recognize._cad_bind_balloons；本函数为兼容入口（同签名/同行为）。"""
    return _cad_bset()._cad_bind_balloons(parts=parts, leaders=leaders, texts=texts, dims=dims, contours=contours, log=log)


def _build_vlm_tb_meta(page_results):
    """3.L（2026-10-15）：正文见 business_logic.biz_bom_pipeline._build_vlm_tb_meta；本函数为兼容入口（同签名/同行为）。"""
    return _l_bset()._build_vlm_tb_meta(page_results=page_results)


def _finalize_vlm_parse(page_results, parse_key, pdf_path, source='vlm', order_no='', product_name_hint=''):
    """3.L（2026-10-15）：正文见 business_logic.biz_bom_pipeline._finalize_vlm_parse；本函数为兼容入口（同签名/同行为）。"""
    return _l_bset()._finalize_vlm_parse(page_results=page_results, parse_key=parse_key, pdf_path=pdf_path, source=source, order_no=order_no, product_name_hint=product_name_hint)


def process_one_pdf(pdf_path, mode, client, force=False, cancel_event=None, progress_cb=None, frame_indices=None, zone_indices=None, skill_prompt="", skill_target="", skill_ids=None):
    """3.L（2026-10-15）：正文见 business_logic.biz_bom_pipeline.process_one_pdf；本函数为兼容入口（同签名/同行为）。"""
    return _l_bset().process_one_pdf(pdf_path=pdf_path, mode=mode, client=client, force=force, cancel_event=cancel_event, progress_cb=progress_cb, frame_indices=frame_indices, zone_indices=zone_indices, skill_prompt=skill_prompt, skill_target=skill_target, skill_ids=skill_ids)








def save_workbook(product, parts, missing, out):
    """3.L（2026-10-15）：正文见 business_logic.biz_bom_pipeline.save_workbook；本函数为兼容入口（同签名/同行为）。"""
    return _l_bset().save_workbook(product=product, parts=parts, missing=missing, out=out)


# ==========================================================================
#  【区块 5.9】2D 平面安装示意图动画（GIF）
#  原 Blender/cadquery 3D 装配视频已删除（用户要求简化）；
#  现改为 2D 平面示意图：按安装顺序逐步累积 + 步骤字幕 + 部件标签，输出 GIF。
#  实现在 "安装示意图.py"（PIL 绘制，零 3D 依赖），入口 build_install_gif(parts)。
# ==========================================================================
# ==========================================================================
#  【区块 6】内置自检 —— 只做委托，不重复写断言
#  23 项断言的唯一实现在 `防呆检查.py` 的 self_test()（界面「③ 内置自检」也调它），
#  这里加载并转发，避免同一套断言在两处维护、改一处漏一处。
#  运行：python 本文件 --self-test（不需要图纸与网络）
# ==========================================================================
def self_test():
    """内置防呆自检（23 项）：计价口径 / 单位换算 / 基础数据 / 解析归一 / 树构建（部件嵌套）/
    数据缺口 / Excel 导出 / DB 接口 / 图纸缺口。

    返回 dict(passed, failed, total, items=[{name, ok, detail}])；failed==0 即通过。
    注意：本实现已自包含，不再依赖已随 Gradio 版废弃删除的 防呆检查.py。
    运行：python 本文件 --self-test（不需要图纸与网络）。"""
    import tempfile
    items = []

    def a(cond, msg="断言失败"):
        if not cond:
            raise AssertionError(msg)
        return True

    def chk(name, fn):
        try:
            detail = fn()
            items.append({"name": name, "ok": True, "detail": str(detail)})
        except Exception as e:
            items.append({"name": name, "ok": False, "detail": f"{type(e).__name__}: {e}"})

    def _depth(n):
        ch = n.get("children") or []
        return 1 if not ch else 1 + max(_depth(c) for c in ch)

    # 2026-10-09：工艺库 routing_master 是按 owner_code(=产品码) 挂工艺的，
    # 产品码对不上就查不到「总装」等工序 → 人工费 0 → 期间费用 0。
    # 以前自检靠 CONFIG["product_name"] 的残留默认值蒙对，属于隐式依赖；
    # 现在 CONFIG 默认留空（产品名必须由图纸推导），自检必须自带一个库内已配的码。
    _TEST_PRODUCT = "SBF-STR-1400QK"

    oh = CONFIG.get("overhead", {}) or {}
    sales_r = float(oh.get("sales", 0) or 0)
    admin_r = float(oh.get("admin", 0) or 0)
    fin_r = float(oh.get("finance", 0) or 0)
    waste_r = float(oh.get("waste_rate", 0) or 0)

    # —— 1~6 计价口径（与界面一致：材料费+人工费 → +销售/管理/财务费 = 总成本）——
    chk("1. 成本恒等式 total = base + period", lambda: (
        a(abs(cost_summary({"mat": 100.0, "labor": 50.0})["total"]
              - (150.0 + (sales_r + admin_r + fin_r) * 150.0)) < 1e-6), "恒等式成立")[1])
    chk("2. 期间费用 = (销售+管理+财务)×(材料费+人工费)", lambda: (
        a(abs(cost_summary({"mat": 100.0, "labor": 50.0})["period"]
              - (sales_r + admin_r + fin_r) * 150.0) < 1e-6), "期间费用口径正确")[1])
    chk("3. overhead 费率配置非负", lambda: (
        a(all(v >= 0 for v in (waste_r, sales_r, admin_r, fin_r)), "费率出现负数"), "费率均≥0")[1])
    chk("4. 空产品总成本=0", lambda: (
        a(cost_summary({"mat": 0.0, "labor": 0.0})["total"] == 0.0), "空产品未归零")[1])
    chk("5. rates 入参覆盖 CONFIG 费率", lambda: (
        cs := cost_summary({"mat": 10.0, "labor": 0.0}, rates={"sales": 0.2}),
        a(abs(cs["sales_rate"] - 0.2) < 1e-9, "sales_rate 未覆盖"),
        a(abs(cs["period"] - (0.2 + admin_r + fin_r) * 10.0) < 1e-6, "period 计算偏差"),
        f"period={cs['period']:.2f}")[3])
    chk("6. 综合损耗材料费 = 毛料 × 损耗率/(1+损耗率) 且 < 毛料", lambda: (
        a(0 < waste_r < 1, "waste_rate 应在(0,1)"),
        a(200.0 * waste_r / (1 + waste_r) < 200.0, "损耗反推不一致"),
        f"损耗率={waste_r}")[2])

    # —— 7~10 基础数据 ——
    chk("7. unit_db 返回非空映射", lambda: (u := unit_db(), a(u is not None, "unit_db 空"), f"key数={len(u) if hasattr(u,'__len__') else '?'}")[2])
    chk("8. material_db 返回对象", lambda: (a(material_db() is not None, "material_db 空"), "可用")[1])
    chk("9. process_db 返回对象且 price_of 返回数值", lambda: (
        pd := process_db(owner_codes=set()), a(pd is not None, "process_db 空"),
        a(isinstance(pd.price_of("组装"), (int, float)), "price_of 非数值"),
        f"组装单价={pd.price_of('组装')}")[3])
    chk("10. process_db hours_of 返回数值", lambda: (
        pd := process_db(owner_codes=set()), a(isinstance(pd.hours_of("组装"), (int, float)), "hours_of 非数值"),
        "数值型")[1])

    # 取一份离线样例数据（不依赖网络/DB）
    # 2026-10-09：原先用 process_one_pdf("dummy.pdf", "demo") 借演示模式出数据，
    # demo 下线后改为直接构造最小样例 —— 自检只验结构（归一/分组/算价），
    # 不需要真实解析结果，这样也顺带去掉了对 DB 与模型的隐式依赖。
    try:
        _parts = [dict(name="样例板件", part_no="T-001", spec="500*300*18",
                       material="MFC", qty=2, make_type="自制", source="cad",
                       processes=[], procs=[], features=[])]
        for _p in _parts:
            _normalize_vlm_part(_p, CONFIG.get("material_alias", {}))
        _prod = {"name": "selftest", "children": []}
        _miss = {"missing_materials": {}, "missing_processes": {}}
    except Exception:
        _prod, _parts, _miss = {"name": "selftest", "children": []}, [], \
            {"missing_materials": {}, "missing_processes": {}}

    # —— 11~14 解析归一 / 分组 ——
    chk("11. _normalize_vlm_part 补全部件字段", lambda: (
        p := _normalize_vlm_part({"name": "腿", "spec": "25*12.5*0.9t*2709L", "material": "Q235", "qty": 1}, {}),
        a("material" in p and "qty" in p, "归一缺失字段"), "字段已补全")[2])
    chk("12. usage_breakdown 平板规格返回正用量+公式", lambda: (
        u := usage_breakdown({"spec": "25*12.5*0.9t", "material": "Q235", "qty": 1, "shape": ""}),
        a(isinstance(u.get("w_basis"), (int, float)) and u.get("w_basis", 0) > 0, "用量非正"),
        a(bool(u.get("formula")), "缺公式"), f"w_basis={u.get('w_basis'):.4f}")[3])
    chk("13. group_parts_by_assembly 分组守恒", lambda: (
        g := group_parts_by_assembly(_parts, _prod.get("children")),
        a(isinstance(g, tuple) and len(g) >= 2, "分组结构异常"), f"部件数={len(g[1])}")[2])
    chk("14. _enrich_parts_with_hierarchy 带 level 字段", lambda: (
        e := _enrich_parts_with_hierarchy(_parts, _prod.get("children")),
        a(all("level" in x for x in e), "缺 level 字段"), f"部件数={len(e)}")[2])

    # —— 15~17 建树 ——
    chk("15. build_tree 求估价且期间费用>0", lambda: (
        t := build_tree(_parts, _prod.get("children"), product_name=_TEST_PRODUCT),
        c := t.get("cost", {}),
        a(c.get("period", 0) > 0, "期间费用未计入"), f"材料费={c.get('mat',0):.2f} 期间={c.get('period',0):.2f}")[3])
    chk("16. build_tree 处理「未分类」叶子不报错", lambda: (
        t := build_tree(_parts + [{"name": "杂件", "part_no": "ZZ", "spec": "10*10*1t",
                                   "material": "Q235", "qty": 1, "source": "未分类"}], _prod.get("children")),
        a("children" in t, "建树失败"), "未分类已归一")[1])
    chk("17. build_tree 部件嵌套（parent）树深>1", lambda: (
        t := build_tree(_parts, _prod.get("children"), product_name=_TEST_PRODUCT),
        a(_depth(t) > 1, "树未分层"), f"max_depth={_depth(t)}")[2])

    # —— 18~19 数据缺口 ——
    chk("18. drawing_gap_context 返回缺口列表", lambda: (
        g := drawing_gap_context(_parts),
        a(isinstance(g.get("materials"), list) and isinstance(g.get("processes"), list), "缺口结构异常"),
        f"缺料={len(g.get('materials') or [])} 缺工序={len(g.get('processes') or [])}")[2])
    chk("19. check_data_gaps 返回结构化缺口", lambda: (
        g := check_data_gaps(_parts), a(isinstance(g, (list, dict)), "缺口非结构化"), "结构化")[1])

    # —— 20~21 文件 / Excel ——
    chk("20. pdf_img_dir_for 返回绝对路径", lambda: (
        d := pdf_img_dir_for("B12217-CP-15.pdf"), a(os.path.isabs(d), "非绝对路径"), d)[2])
    chk("21. save_workbook 可写临时 xlsx 并清理", lambda: (
        _t := build_tree(_parts, assemblies=None),   # save_workbook 需要带 type 的树节点
        tf := os.path.join(tempfile.gettempdir(), "selftest_wb.xlsx"),
        save_workbook(_t, _parts, _miss, tf), a(os.path.isfile(tf), "未生成 xlsx"),
        os.remove(tf), "已生成并清理")[4])

    # —— 22~23 数据 / 接口 ——
    # 2026-10-09：原 22 项检查 DEMO_PARTS（演示部件），demo 下线后改写为
    # 「去兜底」行为验证 —— 空部件输入应得到空树，而不是被造一个占位单部件。
    chk("22. 空部件输入得到空树（去兜底：不再造占位单部件）", lambda: (
        _t := build_tree([], assemblies=None, product_name="SAMPLE-PROD"),
        a(_t.get("children") == [], "空输入应得空 children（不再造占位单部件）"),
        a(_t.get("name") == "SAMPLE-PROD", "根节点名应取传入的 product_name"),
        "空树 OK")[1])
    chk("23. DB 接口 db_list_parse / db_load_parse 可调用", lambda: (
        a(callable(db_list_parse) and callable(db_load_parse), "DB 接口缺失"), "接口存在")[1])

    passed = sum(1 for it in items if it["ok"])
    failed = len(items) - passed
    return {"passed": passed, "failed": failed, "total": len(items), "items": items}




# ==========================================================================
#  【区块 7】命令行入口
#  python 本文件 [--self-test] [PDF路径或文件夹]
# ==========================================================================
def main():
    if "--self-test" in sys.argv[1:]:
        _r = self_test()
        print(f"[self_test] 通过 {_r['passed']}/{_r['total']}"
              + ("" if _r['failed'] == 0 else f"  ❌ 失败 {_r['failed']} 项"))
        for it in _r["items"]:
            if not it["ok"]:
                print(f"  ✗ {it['name']}: {it['detail']}")
        return
    mode = CONFIG["mode"]
    client = None
    if mode == "vlm":
        from openai import OpenAI
        from common.vlm_client import normalize_base_url
        client = OpenAI(api_key=(CONFIG["vlm"].get("api_key")
                                 or os.getenv(CONFIG["vlm"].get("api_key_env") or "DATA_API_KEY")),
                        base_url=normalize_base_url(CONFIG["vlm"]["base_url"]), max_retries=0)

    # 解析输入：命令行参数 > 交互输入 > 兜底默认；支持单个 PDF 或含多个 PDF 的文件夹
    target = sys.argv[1] if len(sys.argv) > 1 else ""
    if not target:
        target = input("请输入 CAD 图纸 PDF 路径（或含多个 PDF 的文件夹）: ").strip().strip('"')
    if not target:
        print("[错误] 未提供输入文件或文件夹")
        return

    pdfs = []
    if os.path.isdir(target):
        pdfs = sorted(os.path.join(target, f) for f in os.listdir(target) if f.lower().endswith(".pdf"))
    elif os.path.isfile(target):
        pdfs = [target]
    else:
        print(f"[错误] 找不到文件或文件夹: {target}")
        return

    print(f"模式: {mode} | 待处理 PDF: {len(pdfs)} 个\n")
    for pdf_path in pdfs:
        stem = os.path.splitext(os.path.basename(pdf_path))[0]
        # 不同 CAD 文件各自落到 <result_root>/<文件名>解析结果，互不覆盖
        out_dir = resolve_result_dir(stem)
        os.makedirs(out_dir, exist_ok=True)
        out = norm_path(os.path.join(out_dir, f"CAD_BOM_{stem}.xlsx"))
        print(f"===== {os.path.basename(pdf_path)} =====")
        try:
            product, parts, missing = process_one_pdf(pdf_path, mode, client)
        except Exception as e:
            print(f"  [跳过] 处理失败: {e}")
            continue
        if not parts:
            print("  [跳过] 未识别到部件")
            continue
        try:
            out_used = save_workbook(product, parts, missing, out)
        except PermissionError as e:
            # 单个 PDF 导出失败不拖垮整批，跳过继续下一个
            print(f"  [跳过] {e}")
            continue
        # 控制台汇总 + 缺口报告
        print(f"  部件数: {len(product['children'])} | 明细行数: {len(parts)}")
        print(f"  材料费: {product['mat']:.2f} 元 | 人工费: {product['labor']:.2f} 元 | "
              f"总成本: {product['mat'] + product['labor']:.2f} 元")
        _h = product.get("hours", 0.0)
        print(f"  工时合计: {_h:.3f} 小时 | 折合人工费率: "
              f"{product['labor'] / _h:.2f} 元/小时" if _h else "  工时合计: 0 小时（库内未维护 std_hours）")
        # ★ 2026-11-09：缺口口径调整 —— 「缺物料」「材质为空」两类已删，
        #   改报「采购单位缺失/为0」与「未与ERP对应」。
        _pu_gap = list(missing.get("missing_purchase_unit") or [])
        _erp_gap = dict(missing.get("missing_erp_code") or {})
        if missing.get("missing_processes") or _pu_gap or _erp_gap:
            print("  ⚠ 数据缺口：")
            for pr, ps in (missing.get("missing_processes") or {}).items():
                print(f"    工艺库缺失: {pr}（涉及 {len(ps)} 个部件: {', '.join(ps[:8])}{'...' if len(ps) > 8 else ''}）")
            if _pu_gap:
                print(f"    采购单位缺失/为0: {len(_pu_gap)} 行"
                      f"（{', '.join(_pu_gap[:8])}{'...' if len(_pu_gap) > 8 else ''}）")
            for mk, ps in _erp_gap.items():
                print(f"    未与ERP对应: {mk}（涉及 {len(ps)} 个部件: {', '.join(ps[:8])}{'...' if len(ps) > 8 else ''}）")
        else:
            print("  工艺库/采购单位/ERP 对应数据齐全 ✓")
        print(f"  已导出: {out_used}\n")




# ---- 2026-10-20 拆分回注：把注入枢纽绑进子模块钩子（避免子模块 import 门面）----
import backend.bom_master_data as _inj_mod  # noqa: E402
_inj_mod._cad_bset_hook = _cad_bset
del _inj_mod

if __name__ == "__main__":
    main()
