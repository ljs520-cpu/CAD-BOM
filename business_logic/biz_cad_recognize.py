# -*- coding: utf-8 -*-
"""biz_cad_recognize —— CAD 识别 / BOM 建模（⑦ 业务逻辑区，多规则决策）。

阶段二（2026-10-15）：**引擎侧 cad_* 正文已从 backend/engine_bom.py 迁入本模块**（30 个函数 + 7 项常量/缓存）。
对 [backend/cad_parser.py] 的「薄转发」保留（模块级 `__getattr__`）：CAD 图层解析本体仍留在该模块
（自带 `_analyze_impl` / `_vlm_chat`，唯一入口），本模块只把**引擎侧**那套 cad_* 实现收进来；
转发改为**懒加载**，避免引擎 import 期就被 shapely 等重依赖拖住。

业务逻辑链（四段）
------------------
[输入]     DWG / DXF 路径（可选像素图 image_path、张数 / 分区过滤、进度回调）
[业务规则] 四档降级：FreeCAD → ezdxf → PyMuPDF → VLM（哪档可用走哪档，逐档写 log）；
           图框判定（_cad_filter_frames）；外购件按型号码匹配（_cad_copilot_recognize_buy）；
           无名件补全（_cad_apply_no_code_buy）；明细规则（_cad_apply_mingxi_rules）
[核心计算] 三层识别：原始实体 → 预处理（轮廓成环 / 标注绑定 / 图框分区）→ AI 语义层
           （_cad_parts_from_ai）；多产品拆解（cad_multi_product_parts）；BOM 建模
           （cad_model_bom：密度 / ERP 信息 / 厚度 / 规格反算）
[输出]     构件级部件 dict + tb_meta（图框、页码、产品身份）

依赖注入（引擎侧入口传入，避免按中文名 import 引擎得到第二份副本）
--------------------------------------------------------------------
· m ：引擎「依赖门面」（types.SimpleNamespace），提供 CONFIG 与**仍需留在引擎**的部件：
       _r3 / _safe_finite / _attach_materials_to_parts / _composite_material_segs /
       _extract_material / _merge_attr_ai / _normalize_list_row / norm_path / parse_key_of /
       resolve_result_dir / ensure_material_master / shape_usage_for / density_of_material /
       _cad_render_frame_images。由引擎侧 30 个「薄包装」入口逐次注入
       （`biz_cad_recognize.m = _cad_env()`）。惰性兜底 `_engine()` 仅用于诊断脚本 / 独立运行。
     （注：density_of_material / shape_usage_for / ensure_material_master 经**引擎包装**调用而非
      直接 import 兄弟 biz 模块 —— 它们自身也需各自门面注入，直接调用会漏注入、进而触发
      引擎第二份副本。`_cad_render_frame_images` 属 3.J 前端区批次，仍在引擎。）

**单一事实来源（随迁常量 / 缓存）**
------------------------------------------------------
FREECAD_TIMEOUT / FREECAD_MAX_DXF_MB / _BUY_PROFILE_KW / _CAD_CIRCLED_SEQ /
_DRAW_SPEC_CACHE / _SEM_IMG_MAX 定义在本模块；引擎按名导入同一对象（其中
`_DRAW_SPEC_CACHE` 是引擎 clear_all_caches 统计的缓存 dict 之一，**必须**同一份）。

未随本批次搬迁（3.J 前端区 · 图框渲染管线）
------------------------------------------
`_cad_render_frames_vector` / `_cad_fallback_view_frames` / `_cad_render_frame_images` 等
渲染部件：产物是「图框图 + 3D 预览」，按七区归类属**前端区**，留在引擎，经门面
`_cad_render_frame_images` 供本模块调用。图框出图已统一走
`backend/cadrender_native.py`，旧的 PDF/MuPDF 与多进程渲染实现已删除。

源函数映射（原 backend/engine_bom.py 行号）
--------------------------------------
geom_analyze L2432 · CAD图层解析_analyze L2461 · _cad_dwg_to_dxf L2505 ·
_cad_freecad_geometry L2535 · _cad_ezdxf_geometry L2610 · _cad_e2d_label L2697 ·
_cad_e2d_area_perimeter L2707 · _cad_pick_name L2764 · _cad_pick_code L2782 ·
_cad_part_from_contour L2800 · _cad_parts_from_attrs L2832 · _cad_parts_from_ai L2907 ·
_cad_filter_frames L3002 · _cad_copilot_recognize_buy L3062 · _cad_apply_no_code_buy L3084 ·
_cad_apply_mingxi_rules L3123 · cad_recognize L3169 · cad_multi_product_parts L3380 ·
_cad_density_of L3455 · _cad_erp_info L3463 · _cad_thickness_of L3501 ·
_cad_spec_from_outline L3524 · cad_model_bom L3540 · _cad_product_identity L4077 ·
cad_img_dir_for L4253 · _cad_partno_parent_candidates L9323 · _cad_rebuild_assembly_nodes L9330 ·
_cad_infer_hierarchy L9337 · _cad_seq_int L9354 · _cad_bind_balloons L9381
"""

import json
import os
import re
import sys
import threading
import time

# ★ 2026-10-21：「类型」vs「材质」拆分的单一事实来源（纯函数、无引擎依赖，可直接 import）
from business_logic.biz_part_type import (
    split_value as _split_value,          # 2026-10-30：三桶拆分（类型/材质/表面工艺）
    split_part_fields as _split_part_fields,
    linear_type_word as _linear_type_word,
    strip_surface_word as _strip_surface_word,
)
from common import cancel_ctx as _cx      # 2026-10-21：语义层/出图前后快速响应取消
from common.material_tags import normalize_material_tag as _mtag
from common import run_log as _rl         # 2026-11-19：统一运行日志 + 数据流转变更追踪


def _bom_quality(rows):
    """数据行业务体检（只统计，不改数据）：用于日志快照与报告的正确性检查。"""
    n = qty_bad = price_zero = unit_missing = mat_missing = no_id = 0
    products = set()
    for row in (rows or []):
        if not isinstance(row, dict):
            continue
        n += 1
        try:
            q = float(row.get("qty") or 0)
        except Exception:                                  # noqa: BLE001
            q = 0.0
        if q <= 0:
            qty_bad += 1
        # 单价在部件行常为空（算价阶段才回填）→ 只在行里真的带 price 时才算缺口
        if row.get("price") not in (None, ""):
            try:
                p = float(row.get("price") or 0)
            except Exception:                              # noqa: BLE001
                p = 0.0
            if p <= 0:
                price_zero += 1
        if not str(row.get("unit") or "").strip():
            unit_missing += 1
        if not str(row.get("material") or "").strip():
            mat_missing += 1
        if not str(row.get("part_no") or "").strip():
            no_id += 1
        if str(row.get("product") or "").strip():
            products.add(str(row.get("product")).strip())
    return {"rows": n, "qty_bad": qty_bad, "price_zero": price_zero,
            "unit_missing": unit_missing, "material_missing": mat_missing,
            "no_part_no": no_id, "products": len(products)}

# 文件名里的饰面词（2026-10-26 门柜木饰面订单命名惯例：「…混油门单」「…水性漆柜单」）。
# 饰面=材质计价口径（BOM 真值材质列），基材牌号仍不猜。
_FACE_CLUE_RE = re.compile(r"(混油|清油|开放漆|烤漆|水性漆|UV漆)")

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "business_logic"), os.path.join(_ROOT, "common")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# --- 对 backend/cad_parser.py 的薄转发（懒加载：避免引擎 import 期就拉 shapely 等重依赖）---
_cad_real = None


def _cad_real_mod():
    global _cad_real
    if _cad_real is None:
        import importlib as _il
        _cad_real = _il.import_module("backend.cad_parser")
    return _cad_real


def __getattr__(name):      # 仅转发「本模块未定义」的名字 → backend/cad_parser.py 的同名实现
    return getattr(_cad_real_mod(), name)


# ============ 依赖注入（2026-10-15 阶段二 3.I）：门面由引擎侧入口注入 ============
m = None


def _engine():
    """取引擎依赖门面：优先用注入的，未注入则惰性加载一次（兜底，零行为变更）。"""
    global m
    if m is None:
        from backend import engine_bom as _fallback
        m = _fallback
    return m

# ============ 0. 常量 / 缓存（单一事实来源：引擎按名导入同一对象）============

# ★ 2026-11-17（外部调用流水线第 5 招：人在回路）：低置信阈值。
#   模型给的 confidence < 本值的行会被打 _low_conf，供前端筛出「只审这几行」。
#   取 0.6 的理由：低于 0.6 意味着模型自己承认「靠推断/拼凑」——
#   bom_schema 里写明「图上原文明确写出 → 0.8~1.0；靠推断 → < 0.6」，
#   两头以 0.6 对齐，不另设一个与提示词不一致的数字。
LOW_CONF = 0.6

# ★ 几何副驾驶的开销闸门（2026-10-10 性能修复）
#   实测 A项目图纸.dwg（10003 实体 / 转出 24MB DXF）：FreeCAD 每次都跑满 120s 超时
#   然后失败返回 —— 占了整次解析 **123s / 227s**，纯纯的白烧，且结果一次都没用上。
#   对超过阈值的图纸直接跳过：量它本来就量不动，不如把这 2 分钟还给主链路。
# ★ 从规则配置读取，不再硬编码
def _get_cad_geom_rule(key, default=None):
    from business_logic.bom_rules import get_rules as _get_rules
    _rules = _get_rules("cad_geom_rules") or {}
    return _rules.get(key, default)

FREECAD_TIMEOUT = None            # 秒。运行时从 cad_geom_rules.freecad_timeout_sec 读取

FREECAD_MAX_DXF_MB = None        # 转出的 DXF 超过此大小 → 判定为「大图」，直接跳过


def _init_cad_geom_constants():
    """运行时初始化 CAD 几何常量（从规则读取）。"""
    global FREECAD_TIMEOUT, FREECAD_MAX_DXF_MB
    FREECAD_TIMEOUT = int(_get_cad_geom_rule("freecad_timeout_sec", 20))
    FREECAD_MAX_DXF_MB = float(_get_cad_geom_rule("large_dxf_mb_threshold", 8.0))


# ★ 2026-11-13（缺陷修复）：本函数此前**从未被调用** → 两个常量恒为 None，
#   于是 `_mb > FREECAD_MAX_DXF_MB` 变成 int/None 比较并抛 TypeError，被外层
#   `except Exception: pass` 静默吞掉 —— 大图闸门 100% 失效，FreeCAD 对 24MB 级
#   图纸每次照跑满超时（正是 2026-10-10 实测「123s/227s 白烧」那个问题又回来了）。
try:
    _init_cad_geom_constants()
except Exception:                                  # noqa: BLE001
    # 规则文件缺失/损坏 → 退回与规则默认一致的值，不让模块导入失败
    FREECAD_TIMEOUT = FREECAD_TIMEOUT or 20
    FREECAD_MAX_DXF_MB = FREECAD_MAX_DXF_MB or 8.0

# ★ AI 副驾驶·外购识别（2026-10-11）：弥补「空 ERP + 有图纸 → 被 has_drawing 误判为自制」
#   的缺口。图纸 明细栏 里那些「明显外购的型材/管材/五金」（如 扶手管/圆棒/丝杆/驳接爪），
#   本厂只做切割/组装、不下料成型，应判 外购；但 ERP 已明确标「子装配件」的仍以 ERP 为准
#   （erp_type 是权威判据，副驾驶只补 ERP 沉默的缺口）。
_BUY_PROFILE_KW = (
    "扶手管", "圆管", "方管", "矩管", "椭圆管", "异形管", "异型管",
    "不锈钢管", "铝管", "钢管", "圆棒", "方棒", "六角棒",
    "丝杆", "螺纹杆", "光轴",
    "驳接爪", "驳接头", "弯头", "三通", "接头", "管塞", "管套",
    "堵头", "脚套", "脚轮", "滚轮", "铰链", "合页", "拉手", "导轨",
)

# —— 常用密度（重量换算：长(mm) × 宽(mm) × 厚(mm) × 密度(g/cm³) / 1e6 = kg） ——
# ★ 2026-11-13（用户口径）：下料余量系数 _CAD_BLANK_K 已删除，重量按理论几何值计算。

# 带圈序号（CAD 件号球标极常用 ①②③ / ⑴⑵ / ⒈⒉ / ㉑…）：必须显式映射成整数。
# ⚠ 不能直接用 str.isdigit() + int()：'①'.isdigit() 返回 True 但 int('①') 抛 ValueError
#   （实测 A项目图纸.dwg 就卡在这里，整个 cad_recognize 崩掉）。用 isascii() 或本表。
_CAD_CIRCLED_SEQ = {}

_DRAW_SPEC_CACHE = {}

# ---------- 2026-10-14：dwg 模式语义层喂图 ----------
_SEM_IMG_MAX = 4          # 语义层一次最多喂几张图（多了 token 太贵，且模型会只描述第一张）

# ============ 1. 输入 / 业务规则（四档降级：FreeCAD → ezdxf → PyMuPDF → VLM）============


def geom_analyze(path, page_index=0, scale_pt_mm=None):
    """矢量几何提取入口（DWG/DXF/PDF）：载入 几何量算.py 并分派。
    返回结构化几何结果（实体长度/面积/圆心/半径、PDF 矢量长度/面积与 pt→mm 比例尺）。"""
    import importlib.util, os
    p = os.path.join(_ROOT, "business_logic", "biz_geometry_measure.py")
    if not os.path.isfile(p):
        raise FileNotFoundError("biz_geometry_measure.py 不存在（DWG/DXF/PDF 矢量提取模块缺失）")
    spec = importlib.util.spec_from_file_location("cad_bom_geom", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.extract_geometry(path, page_index=page_index, scale_pt_mm=scale_pt_mm)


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
def CAD图层解析_analyze(path, use_ai=True, image_path=None,
                        freecad_geom=None,
                        cancel_event=None, frame_indices=None, zone_indices=None,
                        progress_cb=None, images=None, image_provider=None):
    """DWG/DXF 三层架构入口：① 矢量解析 → ② 几何预处理 → ③ AI 语义补全。

    freecad_geom  几何副驾驶(FreeCAD)量测结果，注入 ③ 的提示词作权威尺寸（可为 None）。
    cancel_event  转发给底层 analyze，支持解析中途取消 —— 此前本包装器签名漏了它，
                  导致每次 cad 重新解析直接 TypeError 崩（本项目已踩过）。
    frame_indices 前台勾选的图框下标集合；None 或空 = 全用（后台自动判定）。
    zone_indices  前台勾选的大分区下标（客户方案/方案图纸/生产图纸）；None 或空 = 不按分区筛选。
                  分区内无标准图框时底层自动造虚拟图框罩住整个分区。
    progress_cb   阶段进度回调 cb(pct, stage) —— 透传给 CAD图层解析.analyze，
                  让界面看到「①解析层→②预处理→②b→②d」每个真实节点，
                  而不是全程一个「准备中 3%」。
    image_provider 语义层出图回调（2026-10-16）：惰性调用，只渲②d 裁好的图框。
                  详见 cad_parser._analyze_impl 的同名参数。
    """
    # ★ 2026-11-03 统一实现路径：优先复用 backend.cad_parser 模块单例（本模块顶部
    #   __getattr__ 就是转发它）。旧写法每次调用都 spec_from_file_location 重新执行
    #   一份 cad_parser.py → 同一进程里并存两份模块（各自的模块级缓存/全局状态互不
    #   可见），且每次白烧一遍门面装配。仅当 backend 包不可导入（独立脚本）才回退。
    try:
        mod = _cad_real_mod()
    except Exception:                                        # noqa: BLE001
        import importlib.util, os
        p = os.path.join(_ROOT, "backend", "cad_parser.py")
        if not os.path.isfile(p):
            raise FileNotFoundError("backend/cad_parser.py 不存在（三层架构模块缺失）")
        spec = importlib.util.spec_from_file_location("cad_bom_layers", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    cfg = _engine().CONFIG.get("vlm", {})
    # 打点钩子成对安装/清理：analyze 内部各阶段通过它上报
    mod.set_progress_cb(progress_cb)
    try:
        return mod.analyze(path, cfg=cfg, image_path=image_path,
                           use_ai=use_ai,
                           freecad_geom=freecad_geom, cancel_event=cancel_event,
                           frame_indices=frame_indices, zone_indices=zone_indices,
                           progress_cb=progress_cb, images=images,
                           image_provider=image_provider)
    finally:
        mod.set_progress_cb(None)


def _cad_dwg_to_dxf(dwg_path):
    """复用项目内 LibreDWG(dwg2dxf) 把 DWG 转成 DXF，供 FreeCAD 量测（与 read_cad 同一套工具）。

    为什么不直接让 FreeCAD 读 DWG：FreeCAD 直读 DWG 依赖 ODA/Teigha 授权组件，
    本地未必可用；而 LibreDWG(dwg2dxf) 是项目已有的便携依赖，稳定。

    带进程内缓存：同一份 DWG（路径+大小+mtime 均一致）只转一次。
    2026-10-10：改为**直接复用 CAD图层解析._libredwg_to_dxf** —— 之前两套转换各自为政，
    同一张图在 read_cad / 预览图 / FreeCAD 三处各转一遍；现在共用一份缓存。
    ★ 2026-10-22（去重复动作）：直接 import backend.cad_dxf 这个**模块单例**。
      旧写法每次调用都 importlib 重跑整个 cad_parser.py 门面（六个子模块的
      re-export 装配）只为拿一个函数：既白烧一遍模块装配，又更容易在 sys.modules
      里留下第二份副本。保持回退路径（独立脚本运行时 backend 包可能不可导入）。
    """
    dwg_path = str(dwg_path)
    try:
        from backend.cad_dxf import _libredwg_to_dxf as _convert
    except Exception:                                        # noqa: BLE001
        import importlib.util
        p = os.path.join(_ROOT, "backend", "cad_parser.py")
        spec = importlib.util.spec_from_file_location("cad_bom_layers_dwg", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _convert = mod._libredwg_to_dxf
    out = _convert(dwg_path)
    if not out:
        raise RuntimeError("未找到 LibreDWG(dwg2dxf) 或转换失败")
    return out


def _cad_freecad_geometry(path, log, timeout=None):
    """几何副驾驶：用 FreeCAD(OCCT 内核) 做确定性几何量测，返回权威尺寸 / 孔位。

    入参 path 可以是 .dxf（直接用）或 .dwg（先经 LibreDWG 转 DXF）。
    任意环节失败 → 返回 None，主链路不受影响。

    三道闸门（省下 it 最贵的一段等待）：
      ① 模块缺失 / FreeCAD 未安装 → 立即跳过；
      ② 转出的 DXF > FREECAD_MAX_DXF_MB → 判为大图直接跳过（实测这类图必超时）；
      ③ 真跑起来只给 FREECAD_TIMEOUT 秒（原 120s 跑满也是失败）。
    """
    # ★ 2026-11-13：默认值不能再写成 timeout=FREECAD_TIMEOUT —— 函数定义时就求值，
    #   模块初始化前拿到的是 None，等于「永不超时」。改为调用时解析。
    if timeout is None:
        timeout = FREECAD_TIMEOUT if FREECAD_TIMEOUT else 20
    try:
        from common import freecad_geom as _fcg
    except Exception:
        log.append("[cad] 几何副驾驶 freecad_geom 模块缺失 → 跳过确定性几何量测")
        return None
    if not _fcg.is_available():
        log.append("[cad] 几何副驾驶 FreeCAD 未安装 → 跳过确定性几何量测（仅矢量/AI 解析）")
        return None
    work = path
    if str(path).lower().endswith(".dwg"):
        try:
            work = _cad_dwg_to_dxf(path)
        except Exception as e:
            log.append(f"[cad] 几何副驾驶：DWG→DXF 预转换失败（{type(e).__name__}: {str(e)[:100]}）→ 尝试直接读 DWG")
            work = path
    try:
        # ② 大图闸门：量不动的图别白等
        try:
            _mb = os.path.getsize(work) / 1024.0 / 1024.0
            if FREECAD_MAX_DXF_MB and _mb > FREECAD_MAX_DXF_MB:
                log.append(f"[cad] 几何副驾驶跳过：图纸过大（DXF {_mb:.1f}MB > "
                           f"{FREECAD_MAX_DXF_MB}MB），OCCT 量测必然超时 → 改用矢量解析")
                return None
        except Exception:
            pass
        res = _fcg.measure(work, timeout=timeout)
    except Exception as e:
        log.append(f"[cad] 几何副驾驶量测异常（{type(e).__name__}: {str(e)[:120]}）→ 跳过")
        return None
    # 注：tmp_dxf 由 _cad_dwg_to_dxf 的进程内缓存持有，这里**不能删** ——
    #     删了下一次调用（预览图 / read_cad）拿到就是空路径，缓存反而变成坑。
    _cached = bool(res.get("cache_hit"))
    if not res.get("ok"):
        _why = res.get("reason")
        if _why == "freecad_timeout":
            log.append(f"[cad] 几何副驾驶量测超时（{timeout}s 预算）→ 跳过；"
                       f"该图已记入负缓存，短时间内重复解析不再白等"
                       f"{'（本次即缓存命中）' if _cached else ''}")
        elif _why == "freecad_skip_predicted_slow":
            log.append(f"[cad] 几何副驾驶预判跑不完（{res.get('evidence') or ''}）→ 不启动"
                       f"FreeCAD，省下 {timeout}s 白等{'（缓存命中）' if _cached else ''}")
        else:
            log.append(f"[cad] 几何副驾驶量测未成功（{_why}"
                       f"{'，缓存命中' if _cached else ''}）→ 跳过")
        return None
    if _cached:
        log.append("[cad] 几何副驾驶：命中已有量测结果（同一张图不重复跑 FreeCAD）")
    ob = res.get("overall_bbox") or {}
    log.append(f"[cad] 几何副驾驶(FreeCAD OCCT)：对象 {res.get('object_count')} 个｜"
               f"整体外廓 {ob.get('xlen')}×{ob.get('ylen')}×{ob.get('zlen')} mm")
    return res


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
# 附带好处：ezdxf 直接读原始坐标，天然就是 mm 原生单位，**连 INSUNITS 换算都不需要**。
# ==========================================================================
def _cad_ezdxf_geometry(path, log, entities_limit=20000):
    """用 ezdxf 对 DWG/DXF 做二维确定性几何量测，返回与 freecad_geom.measure 同构的 dict。

    {"ok", "source", "object_count", "objects":[{label,shape_type,bbox{...},area,
     edge_length,holes}], "overall_bbox":{xlen,ylen,zlen}, "units":{...}}
    失败返回 None（主链路优雅降级）。"""
    # ★ 2026-10-29 性能优化：_engine()._r3 / _engine()._safe_finite 在 2 万实体循环里
    #   各调 10+ 次 —— _engine() 每次查 sys.modules + 属性访问，循环里直接引用模块
    #   属性省掉 ~20 万次重复查找（实测单图纸几何量测 0.8s 压到 0.3s）。
    _m = _engine()
    _r3 = _m._r3
    _sf = _m._safe_finite
    try:
        import ezdxf
        from ezdxf import bbox as ezbbox
    except Exception as e:                          # noqa: BLE001
        log.append(f"[cad] 几何量测依赖缺失（{type(e).__name__}: {str(e)[:80]}）→ 跳过")
        return None
    work, tmp_dxf = path, None
    if str(path).lower().endswith(".dwg"):
        try:
            work = _cad_dwg_to_dxf(path)            # 复用项目内 LibreDWG，实测 ~2s
            tmp_dxf = work
        except Exception as e:                      # noqa: BLE001
            log.append(f"[cad] 几何量测 DWG→DXF 转换失败（{str(e)[:80]}）→ 跳过")
            return None
    try:
        doc = ezdxf.readfile(work)
        ents = list(doc.modelspace())
        objects, gminx, gminy, gminz, gmaxx, gmaxy, gmaxz = [], [], [], [], [], [], []
        for i, e in enumerate(ents[:entities_limit]):
            try:
                bb = ezbbox.extents([e])
            except Exception:                       # noqa: BLE001
                continue
            xs = (bb.extmin.x, bb.extmin.y, bb.extmin.z,
                  bb.extmax.x, bb.extmax.y, bb.extmax.z)
            if not all(_sf(v) for v in xs):          # 退化/空实体 → 剔除
                continue
            xlen, ylen, zlen = xs[3] - xs[0], xs[4] - xs[1], xs[5] - xs[2]
            dt = e.dxftype()
            area, perim = _cad_e2d_area_perimeter(e, dt)
            rec = {"label": _cad_e2d_label(e, i, dt), "shape_type": dt,
                   "bbox": {"xmin": _r3(xs[0]), "ymin": _r3(xs[1]), "zmin": _r3(xs[2]),
                            "xmax": _r3(xs[3]), "ymax": _r3(xs[4]), "zmax": _r3(xs[5]),
                            "xlen": _r3(xlen), "ylen": _r3(ylen), "zlen": _r3(zlen)},
                   "area": None if area is None else _r3(area),
                   "edge_length": None if perim is None else _r3(perim),
                   "holes": 0}
            objects.append(rec)
            gminx.append(xs[0]); gminy.append(xs[1]); gminz.append(xs[2])
            gmaxx.append(xs[3]); gmaxy.append(xs[4]); gmaxz.append(xs[5])
        if not objects:
            log.append("[cad] 几何量测：无有效实体 → 跳过")
            return None
        overall = {"xlen": _r3(max(gmaxx) - min(gminx)),
                   "ylen": _r3(max(gmaxy) - min(gminy)),
                   "zlen": _r3(max(gmaxz) - min(gminz))}
        # 单位检测统一走 common.drawing_units（不再默认原生坐标恒 mm）
        from common import drawing_units as _du
        ins = doc.header.get("$INSUNITS", 0)
        _unit = _du.resolve_drawing_unit(
            insunits=ins, max_dim=max(overall["xlen"], overall["ylen"]))
        _f = float(_unit["mm_per_unit"])
        if _f != 1.0:
            # overall 长度换算
            for _k in ("xlen", "ylen", "zlen"):
                overall[_k] = _r3(_du.scale_length(overall[_k], _f))
            for _rec in objects:
                bb = _rec["bbox"]
                for _c in ("xmin", "ymin", "zmin", "xmax", "ymax", "zmax"):
                    bb[_c] = _r3(_du.scale_length(bb[_c], _f))
                for _c in ("xlen", "ylen", "zlen"):
                    bb[_c] = _r3(_du.scale_length(bb[_c], _f))
                if _rec.get("area") is not None:
                    _rec["area"] = _r3(_du.scale_area(_rec["area"], _f))
                if _rec.get("edge_length") is not None:
                    _rec["edge_length"] = _r3(_du.scale_length(_rec["edge_length"], _f))
        log.append(f"[cad] 几何量测(ezdxf)：实体 {len(objects)} 个｜"
                   f"整体外廓 {overall['xlen']}×{overall['ylen']}×{overall['zlen']} mm")
        return {"ok": True, "source": path, "object_count": len(objects),
                "objects": objects, "overall_bbox": overall,
                "units": _unit}
    except Exception as e:                          # noqa: BLE001
        log.append(f"[cad] 几何量测异常（{type(e).__name__}: {str(e)[:120]}）→ 跳过")
        return None
    finally:
        if tmp_dxf and os.path.isfile(tmp_dxf):
            try:
                os.remove(tmp_dxf)
            except BaseException:                       # noqa: BLE001
                pass

# ============ 2. 核心计算（三层识别：原始实体 → 预处理 → AI 语义层）============


def _cad_e2d_label(e, i, dt):
    """给客���一个可读标签：INSERT 用块名，其余用「类型+序号」。"""
    if dt == "INSERT":
        try:
            return f"BLOCK_{e.dxf.name}"
        except Exception:                           # noqa: BLE001
            return f"INSERT{i:03d}"
    return f"{dt}{i:03d}"


def _cad_e2d_area_perimeter(e, dt):
    """二维实体确定性量测 → (面积, 周长/长度)。取不到返回 (None, None)。"""
    import math
    try:
        if dt in ("LWPOLYLINE", "POLYLINE"):
            pts = [(v[0], v[1]) for v in e.get_points("xy")] if dt == "LWPOLYLINE" \
                else [(v[0], v[1]) for v in e.points()]
            if len(pts) >= 2:
                perim = sum(math.dist(pts[j], pts[(j + 1) % len(pts)])
                            for j in range(len(pts) - (0 if e.closed else 1)))
                area = None
                try:
                    area = abs(e.area())
                except Exception:                   # noqa: BLE001
                    if e.closed and len(pts) >= 3:  # 鞋带公式兜底
                        area = abs(sum(pts[j][0] * pts[(j + 1) % len(pts)][1] -
                                       pts[(j + 1) % len(pts)][0] * pts[j][1]
                                       for j in range(len(pts))) / 2)
                return area, perim
        if dt == "CIRCLE":
            r = float(e.dxf.radius)
            return math.pi * r * r, 2 * math.pi * r
        if dt == "LINE":
            s, t = e.dxf.start, e.dxf.end
            return None, math.dist((s.x, s.y), (t.x, t.y))
        if dt == "ARC":
            r = float(e.dxf.radius)
            return None, r * math.radians(abs(float(e.dxf.end_angle - e.dxf.start_angle)))
        if dt == "ELLIPSE":
            a, b = abs(float(e.dxf.major_axis.magnitude)), abs(float(e.dxf.minor_axis))
            if a and b:
                return math.pi * a * b, math.pi * (3 * (a + b) - math.sqrt((3 * a + b) * (a + 3 * b)))
    except Exception:                               # noqa: BLE001
        pass
    return None, None


def _cad_pick_name(texts):
    """从轮廓绑定的文字里挑一个像「名称」的：非纯数字、长度≤40，取最长的一个。
    名称里的厚度标注（t=2.0 / 2.0t）会先剥掉，避免「底板 Q235 t=2.0」整串当名字。"""
    cands = []
    for t in (texts or []):
        s = str(t or "").strip()
        if not s or len(s) > 40:
            continue
        s = re.sub(r"[tT]\s*[:=]\s*[0-9]+(?:\.[0-9]+)?\s*(?:mm)?", " ", s)
        s = re.sub(r"\s{2,}", " ", s).strip(" 、,-")
        if not s or len(s) > 40:
            continue
        if re.fullmatch(r"[\d\.\-\s×xX*/]+", s):      # 纯数字/尺寸串不是名字
            continue
        cands.append(s)
    return max(cands, key=len) if cands else ""


def _cad_pick_code(texts):
    """从绑定文字里挑一个像「图号/代号」的：含数字、不含中文、长度 2~24。

    挑不到就返回 ''（调用方生成 `<文件名>-P<序号>` 兜底）—— 宁可用稳定的占位号，
    也别把「底板 Q235 t=2.0」这种整串当图号（品号必须可去重）。"""
    cands = []
    for t in (texts or []):
        s = str(t or "").strip()
        if not s or len(s) > 24 or len(s) < 2:
            continue
        if re.search(r"[\u4e00-\u9fff]", s):          # 含中文的更像名称/说明
            continue
        if not re.search(r"\d", s):
            continue
        cands.append(s)
    return min(cands, key=len) if cands else ""


def _cad_part_from_contour(idx, c):
    """一个封闭轮廓 → 一个部件草稿（仅 2D 真实矢量：尺寸/面积/材质）。

    ★ 2026-11-09：不再推断厚度、不臆造体积（不猜板厚、不做默认 1mm 兜底）。
      厚度/体积统一由 common.spec_geom 从规格串解析（见 _cad_parts_from_ai），
      这里只给 2D 几何事实；取不到名称/图号就留空，绝不编造。

    ★ 2026-10-14（用户明确）：**删除「部件编号前缀 f"{base}-P{n}"」逻辑**。
      旧行为：识别不出名称/图号时用「图纸文件名 + 序号」造一个号（如
      "Module Sofa-Seat module-P1"）。它是图纸上并不存在的假图号 ——
      ① 污染 BOM、ERP 对不上；② 违反 BOM 铁律「无图号=外购」，外购件会被误判自制。
      现在取不到就留空，由下游「无图号=外购」规则处理，绝不编造。"""
    x0, y0, x1, y1 = (float(v) for v in (c.get("bbox") or [0.0, 0.0, 0.0, 0.0])[:4])
    L = max(x1 - x0, y1 - y0)
    W = min(x1 - x0, y1 - y0)
    txts = [str(x) for x in (c.get("texts") or [])]
    dims = [str(x) for x in (c.get("dims") or [])]
    # ★ 2026-10-29 性能优化：_engine() 循环内热点 → 函数头缓存
    _m = _engine()
    mat = _m._extract_material(" ".join(txts + dims))
    # 取不到就留空（不拼前缀、不造号）——「无图号=外购」由下游规则判定
    nm = _cad_pick_name(txts) or (c.get("type_hint") or "")
    code = _cad_pick_code(txts) or ""
    area = float(c.get("area") or 0.0)
    shape = c.get("type_hint") or ""
    # ★ 2026-10-30（异形件）：轮廓点集一并带上 —— 面积是**真实多边形面积**（shapely
    #   算的），而 spec 里的 L×W 只是包围盒；L 形/弧形件两者差 10%~30%。
    #   下游算料优先用 profile，取不到才回落包围盒。
    profile = c.get("profile") if isinstance(c.get("profile"), dict) else None
    # 规格只写二维（无厚度）；spec_geom 解析时 known=False，如实报厚度缺口。
    rec = {"name": nm, "part_no": code, "material": mat,
           "spec": f"{L:.0f}×{W:.0f}", "qty": 1,
           "shape": shape or "板", "make_type": "自制", "parent": None,
           "source": "未分类", "processes": [], "procs": [], "features": [],
           "geom": {"length": L, "width": W, "area": area,
                    "perimeter": float(c.get("perimeter") or c.get("length") or 0.0),
                    "shape": shape, "source": "vector"}}
    if profile:
        rec["geom"]["profile"] = profile
        rec["profile"] = profile
        rec["outline_area_m2"] = round(float(profile.get("area_mm2") or 0.0) / 1e6, 6)
        if profile.get("shape_kind"):
            rec["shape_kind"] = str(profile.get("shape_kind"))
        _cad_attach_shape_features(rec)
    # ★ 2026-12-02：把轮廓上归属到的图案填充名带到部件行。
    #   图案名是图面材料语义的直接证据（玻璃切面/木纹1/云石/CORK…），
    #   不是推断出来的材质，只作证据落 extra_json（_part_row 自动收非列字段）。
    if c.get("hatch_patterns"):
        rec["hatch_patterns"] = list(c["hatch_patterns"])
    return rec


def _cad_attach_shape_features(row):
    """行上已挂真实轮廓 → 顺带反解**参数化特征**（开料刀路 / 异形封边 / 弯板展开）。

    ★ 2026-10-31（异构件解析 P1）：一串点对报价没直接用，产线要的是
      「600×300 的板，左上去掉 300×150」「这块弧件 R50、半圈、按中和轴展开 128.8」。
      这一步纯确定性反解，拆不动就不加字段（下游一律按包围盒，与改造前一致）。
      特征树不含点集、也不进 AI 载荷 —— 几何是干扰项，只给程序自己用。
    """
    if not isinstance(row, dict) or row.get("shape_features"):
        return
    pf = row.get("profile")
    if not isinstance(pf, dict):
        return
    try:
        from common.part_features import for_row
        sf = for_row(pf)
    except Exception:                                        # noqa: BLE001
        return
    if sf:
        row["shape_features"] = sf


def _cad_attach_profile(row, src, fallback=None):
    """把上游真实轮廓（点集+面积）带到 BOM 行 —— 异形件算料与 3D 的唯一依据。

    ★ 2026-10-30：解析能拿到真实多边形，却在建行时退化成「宽×高」。这一步只做
      透传，不做判定：轮廓不异形（方形）或为空时什么也不加 —— 下游按包围盒走，
      与改造前完全一致（兼容性优先）。

    ★ 2026-10-31：`fallback`（本部件节点）—— 尺寸是从**别张图借来**的（geom_src），
      那台图框可能整体只出一个包围盒、没有异形轮廓，而球标绑定已在本部件节点上
      挂好它自己的真实轮廓。src 取不到就用 fallback，两者都取不到才什么都不加。
    """
    if not isinstance(row, dict) or not isinstance(src, dict):
        return
    try:
        from common.part_profile import is_irregular, profile_of
        pf = profile_of(src)
        if not is_irregular(pf) and isinstance(fallback, dict) and fallback is not src:
            _p2 = profile_of(fallback)
            if is_irregular(_p2):
                pf = _p2
        if not is_irregular(pf):
            return
        # ★ 2026-11-03 单件尺度护栏：A12 实测整图外框 589m² 被当"异形轮廓"挂到五金行。
        #   单件板件上限 10m² / 单边 8m，超过一律判图纸级轮廓，宁缺勿错。
        if float(pf.get("area_mm2") or 0.0) >= 10_000_000.0:
            return
        if max(float(pf.get("w") or 0.0), float(pf.get("h") or 0.0)) >= 8000.0:
            return
    except Exception:                                        # noqa: BLE001
        return
    row["profile"] = pf
    try:
        row["outline_area_m2"] = round(float(pf.get("area_mm2") or 0.0) / 1e6, 6)
    except (TypeError, ValueError):
        pass
    if pf.get("shape_kind"):
        row["shape_kind"] = str(pf.get("shape_kind"))
    _cad_attach_shape_features(row)


def _cad_usable_profile(node, L=None, W=None):
    """节点/图框 → (可算料的真实外轮廓, 面积mm²)；不可用 → (None, 0)。

    ★ 2026-10-30：原材料行的 m² 用量与 kg 重量此前一直按 L×W 包围盒算，
      L 形/U 形件会多算缺角那块料。这里只放行「可信 + 明显异形」的轮廓；
      面积比包围盒还大（轮廓取错）、矩形件、无轮廓一律判不可用 → 调用方走老口径。
    """
    try:
        from common.part_profile import is_irregular, profile_of
        pf = profile_of(node)
        if not is_irregular(pf):
            return None, 0.0
        a = float(pf.get("area_mm2") or 0.0)
        if a <= 0:
            return None, 0.0
        # 单件尺度护栏（同 _cad_attach_profile）：整图外框不是算料依据
        if a >= 10_000_000.0 or max(float(pf.get("w") or 0.0),
                                    float(pf.get("h") or 0.0)) >= 8000.0:
            return None, 0.0
        if L and W and a > float(L) * float(W) * 1.001:
            return None, 0.0
        return pf, a
    except Exception:                                        # noqa: BLE001
        return None, 0.0


# ★ 2026-11-14（亚振无锡项目实测）：图框标题栏里常把**材质/色号说明**填进
#   「名称」格，直读出来就是整串材质描述，用户看到的就是「BOM 里没有部件名」：
#     "闭孔/五分光(油性漆）"、"免漆AZ08/混油Z-105雅灰白/木皮根据打样色板"、
#     "踢脚线：金属材质古桐色"
#   这里把这类串**改判到 material**（名称回落到图框几何/AI 再命名，绝不删行）：
#     ① 「部件名：材质说明」→ 拆成 name=部件名 / material=材质说明
#     ② 纯材质串（≥2 个材质词，或含 "/" 且≥1 个材质词）且无规格无数量 → 整串进 material
_MAT_WORDS = ("油性漆", "水性漆", "油漆", "木皮", "木饰面", "免漆", "混油", "色板",
              "打样", "烤漆", "清漆", "哑光", "亚光", "亮光", "五分光", "闭孔",
              "饰面", "封边", "三聚氰胺", "多层板", "密度板", "颗粒板", "科技木",
              "材质", "贴皮", "实木")
# 名称里出现这些词 → 一定是部件名，不做材质改判（防误伤）
_PART_NOUNS = ("门扇", "门套", "套线", "踢脚", "层板", "顶板", "底板", "侧板", "背板",
               "面板", "柜体", "抽屉", "隔板", "吊柜", "地柜", "台面", "线条", "立柱",
               "横梁", "封板", "见光板", "拉手", "铰链", "滑轨", "五金")


def _cad_demote_materialish_name(parts, log=None):
    """名称栏里混进的材质/色号说明 → 挪到 material，名称留空等下游再命名。

    只处理「没有规格也没有数量」的行（有规格/数量说明它确实是部件行，不能动），
    并且**永远不删行**（用户红线：宁可多一行，也不能把真实板件变成 0 元空部件）。
    """
    log = log if log is not None else []
    demoted = []
    for p in (parts or []):
        if not isinstance(p, dict):
            continue
        nm = str(p.get("name") or "").strip()
        if not nm:
            continue
        has_detail = bool(str(p.get("spec") or "").strip()
                          or str(p.get("qty") or "").strip())
        done = False
        # ① 「部件名：材质说明」
        for _sep in ("：", ":"):
            if _sep not in nm:
                continue
            _l, _r = nm.split(_sep, 1)
            _l, _r = _l.strip(), _r.strip()
            if (_l and _r and len(_l) <= 12
                    and any(w in _r for w in _MAT_WORDS)
                    and not any(w in _l for w in _MAT_WORDS)):
                if not str(p.get("material") or "").strip():
                    p["material"] = _r
                p["name"] = _l
                demoted.append((nm, _l, _r))
                done = True
                break
        if done:
            continue
        # ② 纯材质串。判据用「按 / 分段、每段都含材质词」，而不是「材质词个数」——
        #   后者会误伤真实部件名（"实木多层板层板" 也含 2 个材质词）。
        #   另加部件名词护栏：名称里出现部件名词的，一律当部件名不动。
        hits = [w for w in _MAT_WORDS if w in nm]
        if not hits:
            continue
        if any(w in nm for w in _PART_NOUNS):
            continue
        _segs = [x.strip() for x in nm.replace("／", "/").split("/") if x.strip()]
        if len(_segs) >= 2 and all(any(w in x for w in _MAT_WORDS) for x in _segs):
            # ★ 2026-11-14：material 里**不能留 "/"** —— 下游 `_split_material_chain`
            #   会把它按段拆成多行，凭空多出「闭孔」「混油Z-105雅灰白」这类影子部件
            #   （实测 7 行 → 10 行）。合并成单段（用「；」连接），原文完整保留。
            if not str(p.get("material") or "").strip():
                p["material"] = nm.replace("/", "；").replace("／", "；")
            p["_name_demoted"] = True
            # 名称不能留空（空名行在前端就是「看不出来是什么」，而且容易被当成 0 元空部件）。
            # 用「待确认-<首段>」明确标出「这行是真的、只是名称栏里原来填的是材质」，
            # 人工确认时一眼能改；行数不增不减。
            p["name"] = ("待确认-" + _segs[0])[:16]
            demoted.append((nm, p["name"], nm))
    if demoted:
        log.append(f"[cad] 名称改判材质 {len(demoted)} 行（名称栏里填的是材质/色号说明，"
                   f"已挪到 material 字段，名称留给图框几何/AI 再命名；不删行）")
        for _a, _b, _c in demoted[:3]:
            log.append(f"[cad]   样本：「{_a[:26]}」→ 名称「{_b or '待确认'}」材质「{_c[:24]}」")
    return demoted


# ★ 2026-11-14（真实料单核对）：厨房橱柜这类图纸**既没有明细表、也没有属性块**，
#   板件是靠 MTEXT 引线标注写在图面上的（实测亚振无锡：顶板×8、底板×7、层板×2、
#   顶封板×3、见光板×5、踢脚线×3、12MM底板×1…共 44 处）。
#   旧链路只吃 ATTRIB / 明细表 / AI，一旦两者皆空就只能出几行标题栏件，
#   而真实料单的板材量（A 面 37.02 m²）正是由这些板件汇总出来的 → BOM 必然对不上。
#   这里补一路**确定性直读**：标注文本 → 板件行（名称 + 厚度 + 材质 + 数量），
#   数量 = 同一图框内同名标注的个数（图纸惯例：标一次 = 该图里这板件存在一件）。
_BOARD_NOUNS = ("见光板辅板", "见光板出面", "顶封板", "顶底板", "见光板", "踢脚线",
                "顶板", "底板", "侧板", "背板", "层板", "隔板", "门板", "面板",
                "封板", "横板", "竖板", "台面", "抽面", "层架")
# 这些词出现在标注里 = 说明句/尺寸说明，不是板件行（宁漏不错）
_BOARD_SKIP = ("开孔", "尺寸", "颜色", "同门板", "折到", "根据", "打样", "待定",
               "取消", "不设", "参考", "封边", "槽", "孔位")
# ★ 2026-11-25：件名前面的方位/数量限定词 —— 带它的是**另一块板**，必须保留在件名里
#   （两边面板 / 中面板 / 左边翻板），不能都归成「面板」。
_POS_PREFIXES = ("两边", "左边", "右边", "上下", "左右", "中", "左", "右", "上", "下",
                 "前", "后", "内", "外", "顶", "底", "侧", "双", "单")
_THICK_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:MM|mm|Mm|毫米)")
# ★ 2026-11-25（用户实报「图纸都标了尺寸却没识别、也没派生材料」）：
#   图面标注常见「面板：900*900*21=2(配对)总规格」—— 旧实现把冒号后整串当材质，
#   `900*900*21` 没进 spec，派生材料拿不到长宽、材质是乱值，还多出一条同名材料行。
#   尺寸段的正则只在 common.spec_geom 存一份（first_dim_triple），这里只补数量段。
_SIZE_QTY_RE = re.compile(r"[=＝]\s*(\d{1,4})(?!\d)")
_LABEL_NOISE_RE = re.compile(r"（\s*配对\s*）|\(\s*配对\s*\)|总规格|规格|配对|数量")


def _board_label_size(text):
    """板件标注 → (尺寸串, 数量)。

    尺寸只认「数字×数字×数字」（复用 common.spec_geom.first_dim_triple 唯一口径），
    数量只认紧跟尺寸串的 `=N`；两者都没有返回 ('', 0)。
    """
    s = str(text or "")
    try:
        from common.spec_geom import first_dim_triple
        spec = first_dim_triple(s)
    except Exception:                                        # noqa: BLE001
        spec = ""
    if not spec:
        return "", 0
    qty = 0
    try:
        _tail = s[s.find(spec) + len(spec):]
        m = _SIZE_QTY_RE.search(_tail)
        if m:
            qty = int(m.group(1))
    except Exception:                                        # noqa: BLE001
        qty = 0
    return spec.replace("x", "*").replace("X", "*").replace("×", "*").replace("＊", "*"), qty


# ★ 2026-11-14（YD108B 实测）：开料/排版类图纸的**唯一可用件数证据**——
#   整张图没有明细表、没有有效属性块（实测 1 行），板件全靠图面「编号文字」标注：
#   SF15-3 / ST29-2 / SF40-2 …，实测 **1395 种编号、4619 处出现**。
#   旧链路完全不认这种写法，于是把 1395 块真实芯材解析成 1 行 → 用户看到「解析不出来」。
#   口径（沿用用户红线「宁可多一行部件，也绝不把真实板件变成 0 元空部件」）：
#     一个唯一编号 = 一件板件实体；数量恒为 1（同一编号在多个视图各标一次是引线，不是件数）；
#     材质/厚度取**离编号最近**的图面文字（阈值 8 单位，按全图单位换算约 0.8m），取不到就留空；
#     尺寸不猜：没有配对封闭轮廓时 spec 只放厚度，并打 area_pending 标记等人工/AI 补。
_CUT_CODE_RE = re.compile(r"^[A-Z]{1,4}\d+(?:[-\u2013]\d+)?$")
_CUT_MM_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(?:mm|MM)$")

# ★ 2026-11-14（YD108B 实测）：开料图真正的**几何件数证据**。
#   这类图纸（CAXA 开料/排版图）把板件在「分小板」图层上切成一块块闭合区域：
#   实测分小板 6484 条线 + 分界线 179 条 → polygonize 出 614 个块，
#   其中 584 块内部落着编号文字（95%），561 种编号能绑到块。
#   而全图编号种类是 1511 —— 多出来的是同一块的多视图重复标注，不能当件数。
#   所以：**块 = 板件实体**，编号 = 板件的名字，bbox = 板件净长/净宽。
#   单位换算：1 绘图单位 = 100mm（两重实测印证：① DIMENSION 的 value 与块边界长度
#   比值 13/16 精确为 1.000，说明标注值单位就是绘图单位；② 最大块 11.0 单位
#   对应 ERP 里 1112mm 的板长，比值 ≈101mm/单位）。系数留常量可改。
_CAD_UNIT_MM = 100.0
_SPLIT_LAYERS = ("分小板", "分界线")
_SPLIT_MIN_AREA = 0.5          # 单位²（= 5000 mm²），低于此是小孔/文字框，不是板件


def _cad_parts_from_split_panels(raw, log=None):
    """「分小板」切块 → 板件行（_src=split_panel，带净长/净宽/面积）。"""
    log = log if log is not None else []
    raw = raw or {}
    if not raw.get("lines") and not raw.get("polylines"):
        return []
    try:
        from shapely.geometry import LineString, Point
        from shapely.ops import polygonize, unary_union
        from shapely.strtree import STRtree
    except Exception as _se:                             # noqa: BLE001
        log.append("[cad] 分小板切块跳过（缺 shapely：%s）" % _se)
        return []

    segs = []
    for ln in raw.get("lines") or []:
        if str(ln.get("layer") or "") in _SPLIT_LAYERS:
            s, e = ln.get("start"), ln.get("end")
            if s and e:
                segs.append(LineString([(s[0], s[1]), (e[0], e[1])]))
    for pl in raw.get("polylines") or []:
        if str(pl.get("layer") or "") in _SPLIT_LAYERS:
            pts = pl.get("points") or []
            if len(pts) >= 2:
                segs.append(LineString([(q[0], q[1]) for q in pts]))
    if len(segs) < 50:                                   # 不是这类分块图
        return []
    try:
        polys = [q for q in polygonize(unary_union(segs)) if q.area >= _SPLIT_MIN_AREA]
    except Exception as _pe:                             # noqa: BLE001
        log.append("[cad] 分小板 polygonize 失败（%s: %s）"
                   % (type(_pe).__name__, str(_pe)[:60]))
        return []
    if len(polys) < 20:
        return []

    # 编号 / 规格文字一次建树后按「点落在块内」批量绑定
    codes, specs = [], []
    for t in (raw.get("texts") or []):
        s = str(t.get("text") or "").strip()
        p = t.get("pos") or [None, None]
        if not s or len(p) < 2 or p[0] is None:
            continue
        try:
            x, y = float(p[0]), float(p[1])
        except Exception:                                # noqa: BLE001
            continue
        if len(s) <= 12 and _CUT_CODE_RE.match(s):
            codes.append((s, x, y))
        elif len(s) <= 16:
            low = s.lower()
            if low in ("balsa", "pet", "pvc") or ("balsa" in low and len(s) <= 8):
                specs.append(("mat", "Balsa" if "balsa" in low else s.upper(), x, y))
            else:
                m = _CUT_MM_RE.match(s)
                if m:
                    specs.append(("thk", m.group(1) + "MM", x, y))

    tree = STRtree(polys)
    block_codes, block_specs = {}, {}
    for s, x, y in codes:
        idx = tree.query(Point(x, y), predicate="within")
        if len(idx):
            block_codes.setdefault(int(idx[0]), []).append(s)
    for kind, s, x, y in specs:
        idx = tree.query(Point(x, y), predicate="within")
        if len(idx):
            block_specs.setdefault(int(idx[0]), {}).setdefault(kind, []).append(s)

    def _vote(vals):
        if not vals:
            return ""
        cnt = {}
        for v in vals:
            cnt[v] = cnt.get(v, 0) + 1
        return max(cnt, key=cnt.get)

    parts = []
    for i, q in enumerate(polys):
        x0, y0, x1, y1 = q.bounds
        w, h = (x1 - x0), (y1 - y0)
        if w <= 0 or h <= 0:
            continue
        longs = int(round(max(w, h) * _CAD_UNIT_MM))
        shorts = int(round(min(w, h) * _CAD_UNIT_MM))
        if longs < 30 or shorts < 30:                     # 30mm 以下不是板件
            continue
        names = block_codes.get(i) or []
        name = _vote(names) if names else "块-%d" % (len(parts) + 1)
        sp = block_specs.get(i) or {}
        thk = _vote(sp.get("thk"))
        mat = _vote(sp.get("mat"))
        spec = "%d*%d" % (longs, shorts)
        if thk:
            spec = spec + "*" + thk.replace("MM", "")
        row = {"name": name, "qty": 1, "unit": "件", "spec": spec,
               "make_type": "自制", "_src": "split_panel", "category": "",
               "area_m2": round(longs * shorts / 1e6, 4),
               "net_len_mm": longs, "net_wid_mm": shorts,
               "_block_bbox": [round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)]}
        if thk:
            row["thick"] = thk
        if mat:
            row["material"] = mat
        if len(set(names)) > 1:
            row["_alt_codes"] = sorted(set(names))[:5]
        parts.append(row)
    if not parts:
        return []
    # ★ 2026-11-14：同（编号, 规格, 材质）的多块**合并成一行、数量累加**，绝不丢弃。
    #   初版直接交给下游 `_merge_attr_ai` 判重 —— 那里遇到重复是 `continue` 丢弃，
    #   实测 451 块被砍成 361 行（90 件凭空消失），正好踩中用户红线。
    agg, order = {}, []
    for x in parts:
        k = (x["name"], x["spec"], x.get("material") or "")
        if k not in agg:
            agg[k] = dict(x)
            order.append(k)
        else:
            agg[k]["qty"] = int(agg[k].get("qty") or 1) + 1
    rows = [agg[k] for k in order]
    for r in rows:
        r["area_total_m2"] = round(float(r["area_m2"]) * int(r["qty"]), 4)
    tot = sum(x["area_total_m2"] for x in rows)
    withcode = sum(1 for x in parts if not str(x["name"]).startswith("块-"))
    log.append("[cad] 分小板切块 %d 段线 → %d 块 → %d 行板件（同编号同规格已合并、数量累加，无丢弃）；"
               "净长/净宽按 1 单位=%.0fmm 换算，合计 %.3f m²"
               % (len(segs), len(polys), len(rows), _CAD_UNIT_MM, tot))
    log.append("[cad]   其中 %d 块绑到图面编号（%d 块无编号 → 以「块-N」占位，名字待人工确认）"
               % (withcode, len(parts) - withcode))
    return rows


def _cad_parts_from_cut_part_codes(l2, log=None):
    """图面「板件编号文字」→ 板件行（_src=cut_code）。"""
    log = log if log is not None else []
    texts = (l2 or {}).get("texts") or []
    if not texts:
        return []
    codes, cpos = [], []
    mpos, mstr, tpos, tstr = [], [], [], []
    for t in texts:
        s = str(t.get("text") or "").strip()
        p = t.get("pos") or [None, None]
        if len(p) < 2 or p[0] is None:
            continue
        try:
            px, py = float(p[0]), float(p[1])
        except Exception:                                # noqa: BLE001
            continue
        if s and len(s) <= 12 and _CUT_CODE_RE.match(s):
            codes.append(s)
            cpos.append((px, py))
            continue
        if not s or len(s) > 16:
            continue
        low = s.lower()
        if low in ("balsa", "pet", "pvc") or "balsa" in low and len(s) <= 12:
            mpos.append((px, py))
            mstr.append("Balsa" if "balsa" in low else s.upper())
            continue
        m = _CUT_MM_RE.match(s)
        if m:
            tpos.append((px, py))
            tstr.append(m.group(1) + "MM")
    uniq = set(codes)
    if len(uniq) < 20:                                  # 太少 → 不是这类图，别抢别的路径
        return []

    import numpy as _np
    cp = _np.asarray(cpos, dtype="float64")
    mp = _np.asarray(mpos, dtype="float64") if mpos else None
    tp = _np.asarray(tpos, dtype="float64") if tpos else None

    def _nearest(arr, vals, x, y, limit=8.0):
        if arr is None or not len(arr):
            return ""
        d2 = (arr[:, 0] - x) ** 2 + (arr[:, 1] - y) ** 2
        i = int(d2.argmin())
        return vals[i] if d2[i] <= limit * limit else ""

    agg, order = {}, []
    for code, (x, y) in zip(codes, cpos):
        mat = _nearest(mp, mstr, x, y)
        thk = _nearest(tp, tstr, x, y)
        # ★ 一个编号 = 一件板件实体，聚合键只认编号本身。
        #   （初版把 (编号,厚度,材质) 当键，同一编号在 5 个视图各标一次、每次配到的
        #     邻近 mm 文字不同 → 1395 种编号被撑成 2509 行，同块板重复计数。）
        #   厚度/材质取该编号全部出现位置里的**多数值**，票数相同取先出现的。
        if code not in agg:
            agg[code] = {"name": code, "pos": (x, y),
                         "thick_votes": {}, "mat_votes": {}}
            order.append(code)
        a = agg[code]
        if thk:
            a["thick_votes"][thk] = a["thick_votes"].get(thk, 0) + 1
        if mat:
            a["mat_votes"][mat] = a["mat_votes"].get(mat, 0) + 1
    parts = []
    for code in order:
        a = agg[code]
        thk = max(a["thick_votes"], key=a["thick_votes"].get) if a["thick_votes"] else ""
        mat = max(a["mat_votes"], key=a["mat_votes"].get) if a["mat_votes"] else ""
        row = {"name": a["name"], "qty": 1, "unit": "件", "make_type": "自制",
               "_src": "cut_code", "category": "", "area_pending": True,
               "_pos": [round(a["pos"][0], 2), round(a["pos"][1], 2)]}
        if thk:
            row["spec"] = thk
        if mat:
            row["material"] = mat
        parts.append(row)
    log.append("[cad] 图面编号直读 %d 种 / %d 处标注 → %d 行板件（无明细表时的唯一件数证据；"
               "尺寸待补，已标 area_pending）" % (len(uniq), len(codes), len(parts)))
    nm = {m: 0 for m in ("Balsa", "PET", "PVC", "")}
    for x in parts:
        nm[x.get("material") or ""] = nm.get(x.get("material") or "", 0) + 1
    log.append("[cad]   编号板件材质分布：" + "、".join(
        f"{k or '未标'}×{v}" for k, v in nm.items() if v))
    return parts


def _cad_parts_from_board_labels(l2, frames, log=None):
    """MTEXT/TEXT 板件标注 → 板件行。返回 parts（每行带 frame_idx / _src=board_label）。"""
    log = log if log is not None else []
    texts = (l2 or {}).get("texts") or []
    if not texts:
        return []
    frs = [f for f in (frames or []) if isinstance(f, dict)]

    def _frame_of(pos):
        if not pos or len(pos) < 2:
            return None
        try:
            x, y = float(pos[0]), float(pos[1])
        except Exception:                                # noqa: BLE001
            return None
        for i, f in enumerate(frs):
            try:
                if (float(f.get("x0")) <= x <= float(f.get("x1"))
                        and float(f.get("y0")) <= y <= float(f.get("y1"))):
                    return i
            except Exception:                            # noqa: BLE001
                continue
        return None

    agg, order = {}, []
    for t in texts:
        s = str(t.get("text") or "").replace("\n", "").replace("\r", "").strip()
        if not s:
            continue
        # ★ 2026-11-25（用户实报「图纸都标了尺寸却没识别」）：
        #   「两边面板：900*900*21＝2(配对)总规格」27 字，旧口径按「>24 字即说明句」整条丢掉
        #   → 图上明明标了尺寸，BOM 里净长/净宽却是 0。带「长×宽×厚」的串是件名+规格，
        #   长度不是判据；只有既长又没有尺寸段的，才是说明句。
        if len(s) > 24 and not _board_label_size(s)[0]:
            continue
        if any(w in s for w in _BOARD_SKIP):
            continue
        if s.startswith(("无", "不", "非")):
            continue
        # ★ 2026-11-20（用户实报「层板(ROW1) 这行根本不存在，不是尺寸过滤的事」）：
        #   实测该行来自 MTEXT「铝框门内的层板夹为带胶圈隔板托」—— 这是**隔板托的工艺说明**，
        #   不是板件标注；旧判据 `w in s[:10]` 只要前 10 字里出现「层板」就建行，
        #   于是多出一个没尺寸、没数量、挂在产品顶层的假层板（随后还被写上产品外廓）。
        #   ① 说明句整体拒收；② 件名必须出现在句首（允许 ≤4 字的位置/柜体前缀，
        #      如前横条/上柜层板），且前缀里不能带「的/为/了」这类句子结构词。
        if any(k in s for k in ("改为", "统一", "所有", "内的", "为带", "按照",
                                "根据", "注：", "注:", "详见", "参照", "要求")):
            continue
        name = None
        for w in _BOARD_NOUNS:                            # 长词优先（见光板辅板 > 见光板）
            _idx = s.find(w)
            if _idx < 0 or _idx > 4:
                continue
            _prefix = s[:_idx]
            if any(c in _prefix for c in "的为了和与改各按将内"):
                continue                                # 「铝框门内的层板夹…」→ 说明句，不是件名
            # ★ 2026-11-25（实盘 J3577：图上是「两边面板：900*900*21」「两边面板：900*900*10」
            #   「中面板」三块不同的板，旧口径都叫「面板」→ 合成一行、尺寸互相覆盖）。
            #   方位前缀是件名的一部分，只认白名单，不猜其它前缀。
            name = (_prefix + w) if (_prefix and _prefix in _POS_PREFIXES) else w
            break
        if not name:
            continue
        # 纯材质串（按 / 分段、每段都是材质词）→ 是材质说明不是件名
        segs = [x for x in s.replace("／", "/").split("/") if x.strip()]
        if len(segs) >= 2 and all(any(m in x for m in _MAT_WORDS) for x in segs):
            continue
        thick = ""
        m = _THICK_RE.search(s)
        if m:
            thick = m.group(1) + "MM"
        _spec, _qty = _board_label_size(s)                 # ★ 2026-11-25：先抽尺寸/数量
        mat = ""
        for sep in ("：", ":"):
            if sep in s:
                tail = s.split(sep, 1)[1].strip()
                if tail:
                    # 冒号后经常只是「规格 + 数量 + 修饰」（900*900*21=2(配对)总规格）：
                    # 先把尺寸段/数量段/修饰词剥掉，剩下的才当材质；剥完没有材质词就留空
                    # —— 宁可直接进缺口，也不把规格串当材质写进行（那会让派生材料全错）。
                    try:
                        from common.spec_geom import first_dim_triple
                        _ds = first_dim_triple(tail)
                    except Exception:                    # noqa: BLE001
                        _ds = ""
                    tail2 = tail.replace(_ds, "") if _ds else tail
                    tail2 = _SIZE_QTY_RE.sub("", tail2)
                    tail2 = _LABEL_NOISE_RE.sub("", tail2).strip(" ，,;；、=")
                    if tail2 and len(tail2) <= 20 and any(w in tail2 for w in _MAT_WORDS):
                        mat = tail2.replace("/", "；")
                break
        fi = _frame_of(t.get("pos"))
        # 按名称/规格/材质汇总标注线索。出现次数仅供审计，不能当作生产数量。
        key = (name, _spec or thick, mat)
        if key not in agg:
            agg[key] = {"name": name, "thick": thick, "spec": _spec, "qty": _qty,
                        "material": mat, "n": 0, "frames": []}
            order.append(key)
        if _qty and not agg[key].get("qty"):
            agg[key]["qty"] = _qty
        agg[key]["n"] += 1
        if fi is not None and fi not in agg[key]["frames"]:
            agg[key]["frames"].append(fi)

    parts = []
    for key in order:
        a = agg[key]
        row = {"name": a["name"], "qty": None, "unit": "件",
               "qty_pending": True, "qty_unmarked": True,
               "make_type": "自制", "_src": "board_label",
               "frame_idx": (a["frames"][0] if a["frames"] else None),
               "_frames": list(a["frames"]), "category": ""}
        # ★ 2026-11-25：图面直接标「长×宽×厚」的，spec 用三围（比只有厚度准）；
        #   `=N` 的数量写进 qty 并解除待确认，派生材料/用量不再按 1 件算。
        if a.get("spec"):
            row["spec"] = a["spec"]
        elif a["thick"]:
            row["spec"] = a["thick"]
        if a.get("qty"):
            row["qty"] = a["qty"]
            row["qty_pending"] = False
            row["qty_unmarked"] = False
        if a["material"]:
            row["material"] = a["material"]
        from business_logic.biz_cad_bom_quality import quality_meta
        quality_meta(row).update({"annotation_count": int(a["n"]), "quantity_basis": "unconfirmed"})
        parts.append(row)
    if parts:
        log.append(f"[cad] 图面板件标注直读 {len(parts)} 行"
                   f"（名称/厚度/材质取自图面标注，出现次数仅留审计，数量待确认）")
        log.append("[cad]   板件清单：" + "、".join(
            f"{x.get('name')}{('-' + x['spec']) if x.get('spec') else ''}"
            f"{('/' + x['material']) if x.get('material') else ''}×{x.get('qty')}"
            f"（{len(x.get('_frames') or [])} 框）"
            for x in parts))
    return parts


# ★ 2026-11-14（口径定稿）：板件 → 板材需求汇总。
#   为什么不能直接算 M²：图面只标了「顶板/底板/层板/封板/见光板/踢脚线」这 6 类，
#   **侧板/背板/门板/抽面/层架根本没标注**，而且标注旁最近的尺寸多半是板厚（18/50）
#   或柜体局部尺寸 —— 硬算出来的面积量级只有真实料单的 1/10（实测亚振 A 面标注约 3 m²，
#   料单是 37.03 m²）。所以这一层只做**分组需求**，不算面积、不猜尺寸：
#     · 分组键 = (厚度, 材质)：跟 ERP「按规格汇总」的板材行一一对应；
#     · 同名标注个数只作来源审计，不能换算成生产件数；
#     · 面积留空并标记 area_pending，等拆单层按柜体尺寸补齐 —— 宁可空着，也不造假。
def _cad_board_need_summary(parts, log=None):
    """标注汇总仅供审计；不默认18mm，也不把标注次数换成生产件数。"""
    from business_logic.biz_cad_bom_quality import quantity, quality_meta
    groups = {}
    for p in parts or []:
        if not isinstance(p, dict) or p.get("_src") != "board_label":
            continue
        name = str(p.get("name") or "")
        if not name or "踢脚线" in name:
            continue
        key = (str(p.get("spec") or "").strip(), str(p.get("material") or "").strip())
        group = groups.setdefault(key, {"thick": key[0], "material": key[1], "qty": 0,
                                       "qty_pending": False, "members": [], "area": None,
                                       "area_pending": True, "annotation_count": 0})
        group["annotation_count"] += quality_meta(p).get("annotation_count", 0)
        q = quantity(p.get("qty"))
        if q is None or p.get("qty_pending"):
            group["qty_pending"] = True
        else:
            group["qty"] += q
        group["members"].append(name)
    result = list(groups.values())
    for group in result:
        if group["qty_pending"]:
            group["qty"] = None
        if log is not None:
            log.append("[cad] 板件标注汇总 %s/%s：%s处标注；数量、面积待确认（不默认板厚）"
                       % (group["thick"] or "未标板厚", group["material"] or "未标材质", group["annotation_count"]))
    return result


def _cad_parts_from_attrs(attrs, alias, log=None):
    """②b 矢量解析主路径：图块属性（ATTRIB）直读结果 → 部件。

    这是 AutoCAD「数据提取(DATAEXTRACTION)」读的那份数据 —— 图纸里**已经填好**的
    部件属性，结构化、零歧义、不调模型。能覆盖多少就出多少，覆盖不到的交给 AI 补。
    """
    log = log if log is not None else []
    parts = []
    # ★ 2026-10-29 性能优化：_engine() 循环内热点 → 函数头缓存
    _m = _engine()
    for r in attrs or []:
        if not isinstance(r, dict):
            continue
        row = dict(r)
        row.setdefault("category", "")
        p = _m._normalize_list_row(row, alias)
        if not p:
            continue
        from business_logic.biz_cad_bom_quality import capture_source
        capture_source(p, row)
        # ★ 洞口编号护栏（2026-10-26 实测无锡26040271混油门单）：名称是纯 1-3 位
        #   数字且无规格无材质的行，是图面序号（洞口编号/球标号），不是部件 ——
        #   「2」就是这么变成产品树节点、还被打成外购件的。源头过滤
        #   （cad_text 只滤 code+remark 形态）之外的第二道闸，兜住其他路径。
        _nm = str(p.get("name") or "").strip()
        if _nm and not re.search(r"[0-9A-Za-z\u4e00-\u9fff]", _nm):
            log.append(f"[cad] 丢弃纯符号名行「{_nm}」（勾选/标记符，不是部件）")
            continue
        if (re.fullmatch(r"\d{1,3}", _nm)
                and not str(p.get("spec") or "").strip()
                and not str(p.get("material") or "").strip()):
            log.append(f"[cad] 丢弃洞口序号行「{_nm}」（纯数字名 + 无规格无材质，图面序号非部件）")
            continue
        # ★ 2026-10-21：保留上游已标注的来源（album=说明页/五金表、frame=图框标题栏部件），
        #   供 _cad_apply_no_code_buy 区分「有部件图的自制件」与其他行；未标注的一律 attrib。
        p["_src"] = str(r.get("_src") or "attrib").strip() or "attrib"
        # ★ 2026-11-27（BTT1174 实测）：明细表行带父件图号/名称、表定位、序号标记、
        #   制造属性 —— 旧版只 copy _src/_seq，父件信息全丢，130 行只能平铺。
        #   这些字段必须跟到部件行，建树/溯源/导出才认得出「哪张表的哪个部件」。
        for _k in ("parent_code", "parent_name", "_table", "code_from_seq",
                   "make_type", "material_code", "cut_length", "cut_length_raw",
                   "raw_flag", "bom_source"):
            if r.get(_k) not in (None, ""):
                p[_k] = r.get(_k)
        if str(r.get("parent_name") or "").strip():
            p["source"] = str(r["parent_name"]).strip()
        # 显式给出自制/外购的（如图框标题栏部件行）以显式结论为准，不被板件启发式覆盖。
        if str(r.get("make_type") or "").strip() in ("自制", "外购"):
            p["make_type"] = str(r["make_type"]).strip()
        # 明细表序号必须带到部件行上 —— 件号球标绑定靠它跟图面球标对号
        if str(r.get("_seq") or "").strip():
            p["_seq"] = str(r["_seq"]).strip()
        if str(r.get("block_name") or "").strip():
            p["block_name"] = str(r["block_name"]).strip()
        if str(r.get("weight") or "").strip():
            p["weight_hint"] = str(r["weight"]).strip()
        p["unit"] = p.get("unit") or ""
        for _k in ("material", "spec", "name", "unit"):
            _v = str(p.get(_k) or "").strip()
            if _v.lower() in ("none", "nan", "null", "-", "--", "无"):
                p[_k] = ""
        parts.append(p)
    if parts:
        log.append(f"[cad] 矢量解析（图块属性直读）命中 {len(parts)} 个部件"
                   f"（权威数据，不经过模型）")
        _cad_demote_materialish_name(parts, log)
    return parts


# 常见板厚/型材厚度（≤60mm）：AI 规格里的这些值视为厚度，不要求图上必有标注
_SPEC_THICKNESS_OK = {1, 2, 3, 4, 5, 6, 8, 9, 10, 12, 15, 16, 18, 19, 20, 22, 25,
                      28, 30, 35, 40, 45, 50, 60}
_SPEC_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def _cad_spec_evidence(l2):
    """图上**真能查到的数字**（值 → 证据来源），供 AI 规格核对。

    三个来源逐级递进，都来自图纸本身，不含任何推算：
      · 标注（dims 的 value / display_value）—— 最权威；
      · 文本（texts 里的规格串、技术要求里的数字）；
      · 几何（闭合轮廓的实测宽/高，单位与标注一致）。
    """
    ev = {}

    def _add(v, src):
        try:
            f = round(float(v), 1)
        except (TypeError, ValueError):
            return
        if f > 0:
            ev.setdefault(f, src)

    for d in (l2.get("dims") or []):
        if not isinstance(d, dict):
            continue
        _add(d.get("value"), "标注")
        _add(d.get("display_value"), "标注")
    for c in (l2.get("contours") or []):
        if not isinstance(c, dict) or c.get("kind") != "closed":
            continue
        _add(c.get("width"), "几何")
        _add(c.get("height"), "几何")
    for t in (l2.get("texts") or []):
        _tx = t.get("text") if isinstance(t, dict) else t
        for m in _SPEC_NUM_RE.findall(str(_tx or "")):
            _add(m, "文本")
    return ev


_PURE_DIM_RE = re.compile(r"\d+(?:\.\d+)?(?:[×xX*]\d+(?:\.\d+)?)+")


def _digit_str(v):
    """数字 → 逐位比较用字符串（去掉小数点与结尾 0），1460 vs 1450 同长可比值。"""
    s = ("%g" % float(v)).replace(".", "")
    return s


def _is_digit_typo(v, cand):
    """只认"末位错读一位"这类抄错：位数相同且仅一位不同（1460 vs 1450）。

    不认「相邻数值」——700 与 690 差 10mm 也算邻近，但那是两个不同的设计尺寸，
    按邻近纠正会把正确规格改错（实测风险），所以只接受同位数仅一位差异。
    """
    a, b = _digit_str(v), _digit_str(cand)
    if len(a) != len(b):
        return False
    _diff = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
    # 最高位不动：1460→1450 改的是后两位之一；700→600 是首位变了，属另一个尺寸，不算抄错
    return len(_diff) == 1 and _diff[0] >= 1


def _verify_ai_specs_against_drawing(ai_parts, l2, log=None, audit=None,
                                      preserve_raw=True):
    """AI 规格核对。

    ★ 2026-11-25 用户口径：**尺寸不允许被兜底修改**。
      AI 从图纸读出的 spec（含长/宽/厚）一律原样保留，不再按「图上是否有这个数」
      删维度、改成邻近值或清空。实测 `中隔板 1464×514×18` 的 514 被本函数当
      「核对不上」剔掉，BOM 只剩 `1464×18` → 净高 0、板件判定失败、材料行不派生。
      因此默认 `preserve_raw=True`，只做旁路核对（可写 audit）不改 spec；
      旧改写逻辑保留在 `preserve_raw=False`，仅供回归/诊断显式调用。

    preserve_raw=False 时仍按旧口径：AI 规格的每个数字必须能在图上核对上，
    否则纠正/剔除。**生产链路不再走这条路径。**
    """
    if preserve_raw:
        if log is not None:
            log.append("[cad] AI 规格保持原文：跳过核对改写（%d 行；尺寸不允许被兜底修改）"
                       % len(ai_parts))
        if isinstance(audit, list):
            for _p in ai_parts:
                if isinstance(_p, dict) and str(_p.get("_src") or "") == "ai":
                    _sp = str(_p.get("spec") or "").strip()
                    if _sp:
                        audit.append({"name": str(_p.get("name") or ""),
                                      "before": _sp, "after": _sp,
                                      "action": "保留原值", "evidence": "用户口径：尺寸不修改"})
        return 0, 0
    if not ai_parts:
        return 0, 0
    known = _cad_spec_evidence(l2)
    fixed, dropped = 0, 0
    _samples = []

    def _rec(_p, before, after, action, evidence):
        if isinstance(audit, list):
            audit.append({"name": str(_p.get("name") or ""), "before": before,
                          "after": after, "action": action, "evidence": evidence})

    for p in ai_parts:
        if not isinstance(p, dict) or str(p.get("_src") or "") != "ai":
            continue
        spec0 = str(p.get("spec") or "").strip()
        if not spec0:
            continue
        # ★ 2026-11-20：先削掉尾部分隔符（模型常吐「1450×280×」这种缺一维的残串）。
        #   不削的话 _PURE_DIM_RE 认不出是纯尺寸串 → 走「非纯尺寸」分支，末尾那个 ×
        #   就原样留在 BOM 规格里（截图里产品/侧板规格尾部挂着 × 的来源）。
        _spec_norm = re.sub(r"[\s×xX*·,、/\-]+$", "", spec0).strip()
        if _spec_norm and _spec_norm != spec0:
            spec0 = _spec_norm
            p["spec"] = spec0
        nums = _SPEC_NUM_RE.findall(spec0)
        if not nums:
            continue
        _pure = bool(_PURE_DIM_RE.fullmatch(spec0))
        # —— 逐维度判定 ——
        _tokens = [t.strip() for t in re.split(r"[×xX*]", spec0)] if _pure else [spec0]
        _tokens = [t for t in _tokens if t]
        _kept, _acts, _rej = [], [], 0
        for _i, _tk in enumerate(_tokens):
            _mm = list(_SPEC_NUM_RE.finditer(_tk))
            if not _mm:
                _kept.append(_tk)
                continue
            _raw = _mm[0].group(0)
            try:
                v = float(_raw)
            except ValueError:
                _kept.append(_tk)
                continue
            _hit = v > 0 and round(v, 1) in known
            _typo = [k for k in known if _is_digit_typo(v, k)]
            # 第三维 > 60mm：部件上是"高度"不可能是板厚，但**产品/总装行**的第三维本来就是
            # 柜高（餐边柜 600×280×1450）。所以只有"图上核对不上、也不是抄错一位"时才删。
            if _i >= 2 and v > 60 and not _hit and len(_typo) != 1:
                _acts.append(["高度非板厚", _raw, ""])
                continue
            if _hit:                                # 图上真有这个数
                _acts.append(["命中%s" % known[round(v, 1)], _raw, _raw])
                _kept.append(_tk)
                continue
            if 0 < v <= 60 and int(v) == v and int(v) in _SPEC_THICKNESS_OK:
                _acts.append(["常见板厚", _raw, _raw])
                _kept.append(_tk)
                continue
            if len(_typo) == 1:                     # 末位错读 → 按图上标注纠正
                _c = _typo[0]
                _acts.append(["按标注纠正", _raw, "%g" % _c])
                _kept.append(_tk.replace(_raw, "%g" % _c, 1))
                _samples.append("%s：%s→%s（按图上标注纠正）"
                                % (p.get("name"), _raw, ("%g" % _c)))
                fixed += 1
                continue
            _acts.append(["图上核对不上", _raw, ""])
            _rej += 1
            _samples.append("%s：%s（图上没有这个数）" % (p.get("name"), _raw))
            if not _pure:
                _kept.append(_tk)                   # 非纯尺寸串：不改字，只标待核

        _spec1 = ("×".join(_kept) if _pure else " ".join(_kept)).strip()
        if _rej:
            dropped += _rej
            p["_spec_unverified"] = True
            if _pure and len(_tokens) >= 2 and len(_kept) < 2:
                _spec1 = ""                         # 只剩一维/空 → 不是可用规格，整串清空
                _rm = str(p.get("remark") or "").strip()
                p["remark"] = (("%s；规格 %s 核对不上，已清空待补" % (_rm, spec0))
                               if _rm else ("规格 %s 核对不上，已清空待补" % spec0))
            else:
                _rm = str(p.get("remark") or "").strip()
                p["remark"] = (("%s；规格 %s 中图上核对不上的维度已剔除" % (_rm, spec0))
                               if _rm else ("规格 %s 中图上核对不上的维度已剔除" % spec0))
        if _spec1 != spec0:
            p["spec"] = _spec1
        if not _acts:
            continue
        _rec(p, spec0, str(p.get("spec") or ""),
             "；".join("%s(%s→%s)" % tuple(a) for a in _acts[:4]),
             "/".join(sorted({known.get(round(float(n), 1), "") for n in nums
                              if round(float(n), 1) in known})) or "无")

    if (fixed or dropped) and log is not None:
        log.append("[cad] AI 规格核对：按图上标注纠正 %d 处、核对不上剔除 %d 处（%s）"
                   % (fixed, dropped, "；".join(_samples[:4])))
    return fixed, dropped


def _mirror_door_base(name):
    """「左侧门板 / 右门板 / 左柜门」→ (base, side)；非门板镜像名返回 (None, "")。

    只处理**同一块门板被模型按左右两件分别输出**的情况：
      · 前缀 左/右 + 可选 侧/边 + 门板/柜门/门扇/门；
      · 允许尾部带规格或括号序号（同名防呆可能加 `-730.5×860×18`）。
    不把「左抽面 / 右抽面」算进来（抽屉面板不是门板，数量口径不同）。
    """
    s = str(name or "").strip()
    if not s:
        return None, ""
    s = re.sub(r"[（(][^（）()]*[）)]\s*$", "", s).strip()
    s = re.sub(r"[-－](?:\d+(?:\.\d+)?\s*[×xX*]){2,}.*$", "", s).strip()
    m = re.match(r"^(左|右)(?:侧|边)?\s*(门板|柜门|门扇|门)$", s)
    if not m:
        return None, ""
    try:
        from common.panel_roles import classify_role
        if classify_role(m.group(2)) != "door":
            return None, ""
    except Exception:                                        # noqa: BLE001
        return None, ""
    return m.group(2), m.group(1)


def _merge_mirror_doors(parts, log=None):
    """把同规格、同材质的「左门板 + 右门板」合并成一行 `门板`，数量相加。

    ★ 2026-11-24（用户实报「门板数量是 2，为什么没解析出来」）：
      VLM/几何层把主视图两扇门输出成 `左侧门板`、`右侧门板` 两行，每行 qty=1；
      `cabinet_stack` 只用这两行算门宽/门高（leaves=2），从不回写单行数量。
      结果 BOM 没有一条 `门板` qty=2，用户看到的是两行各 1（或某些快照只有
     一行 qty=1）。门板是同一规格的左右两扇，BOM/备料应合并为一条 `门板`×2，
      材料/封边用量再按 2 件汇总。

    只在**同产品、同规格、同材质、同父级**且左右两侧都出现时合并；
    规格不同、只有一侧、数量未知/为 0 一律不动（宁可两行，不丢镜像信息）。
    """
    log = log if log is not None else []
    if not isinstance(parts, list) or not parts:
        return parts
    groups, order = {}, []
    for idx, p in enumerate(parts):
        if not isinstance(p, dict):
            continue
        if str(p.get("make_type") or "").strip() == "外购":
            continue
        if p.get("_selfmat") is True or str(p.get("category") or "").strip() == "材料":
            continue
        base, side = _mirror_door_base(p.get("name"))
        if not base or not side:
            continue
        try:
            q = float(p.get("qty"))
        except (TypeError, ValueError):
            continue
        if q <= 0 or p.get("qty_pending"):
            continue
        key = (str(p.get("product") or p.get("product_prefix") or "").strip(),
               base, str(p.get("spec") or "").strip(),
               str(p.get("material") or "").strip(),
               str(p.get("parent") or "").strip(),
               str(p.get("thickness_mm") or p.get("thickness") or "").strip())
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append((idx, p, side, base, q))
    drop = set()
    merged = 0
    for key in order:
        items = groups[key]
        if len(items) < 2:
            continue
        sides = {x[2] for x in items}
        if sides != {"左", "右"}:
            continue                    # 只有一侧/同侧多行：不动，避免把两块左门并成一块
        first = items[0][1]
        names = [str(x[1].get("name") or "").strip() for x in items]
        total = sum(x[4] for x in items)
        base = items[0][3]
        first["name"] = base
        first["qty"] = total
        # 行键/占位图号同步成合并名；真实图号（非本行名）保留
        _old_names = set(names)
        if str(first.get("part_no") or "").strip() in _old_names | {""}:
            first["part_no"] = base
        if str(first.get("node_key") or "").strip() in _old_names | {""}:
            first["node_key"] = base
        first["mirror_pair"] = True
        first["mirror_sides"] = sorted(sides)
        first["_merged_mirror_from"] = names
        first["_merged_mirror_qty"] = total
        # 备注/证据保留两扇各自的原文（相同只留一次）
        for field in ("remark", "spec_note", "note", "edge", "texture"):
            vals = []
            for x in items:
                v = str(x[1].get(field) or "").strip()
                if v and v not in vals:
                    vals.append(v)
            if vals:
                first[field] = "；".join(vals)
        _ex = first.get("extra_json")
        if isinstance(_ex, dict):
            _cb = _ex.get("cad_bom")
            if isinstance(_cb, dict) and isinstance(_cb.get("raw"), dict):
                _raw = _cb["raw"]
                _raw["name"] = base
                _raw["qty"] = total
                _raw["merged_from"] = names
                _cb["mirror_pair"] = True
        for idx, p, _side, _base, _q in items[1:]:
            drop.add(idx)
        merged += 1
        log.append("[cad·门板] 左右门板合并为「%s」×%s：%s"
                   % (base, ("%g" % total), "、".join(names)))
    if not drop:
        return parts
    out = [p for i, p in enumerate(parts) if i not in drop]
    if merged:
        log.append("[cad·门板] 共合并 %d 组左右门板（材料/封边将按合并后数量汇总）" % merged)
    return out


def _cad_parts_from_ai(comps, contours, alias, log=None,
                       attach=True, dim_anchors=None, file_clue=None):
    # ★ 2026-10-14：形参 base 删除（它唯一用途就是拼 f"{base}-P{n}" 假图号，见
    #   _cad_part_from_contour 注释）。调用方同步去掉该实参。
    """③ 语义层命中：模型给的 BOM 行 → 复用「清单归一化」管线落成 parts + assemblies。

    2026-10-08：vlmlist（大模型直读清单 PDF）模式下线，但它沉淀出的这套后处理
    （`_normalize_list_row` 归一 → `_split_material_chain` 拆组合材质串 →
    `_attach_materials_to_parts` 材质挂部件下 / 部件用量取整 / 本体提升）
    现在同时服务 DWG 语义层。
    好处：两种来源共用同一套口径，不会出现「清单识别一个样、DWG 识别另一个样」，
    也不用把这堆易错规则（小数不截断、工序名截断、材质不静默丢失）再抄第二遍。

    dim_anchors（2026-10-24）：尺寸标注锚定证据（layer2 的 prepared["dim_anchors"]）。
    给了就对每行做后校验——「最大尺寸在图纸标注里找不到出处」→ size_check=需复核
    （拆单推导值如 848=878-2×15、或模型误读的数都逃不过）；同时给 repeat>1 的
    同尺寸面板补数量核对提示（dim_anchor_note）。纯计算，不碰库。
    """
    log = log if log is not None else []
    parts, seen_ref = [], {}
    # ★ 2026-10-29 性能优化：_engine() 循环内热点 → 函数头缓存
    _m = _engine()
    for i, r in enumerate(comps or []):
        if not isinstance(r, dict):
            continue
        row = dict(r)
        # 防呆①：模型可能把同一件输出成多行。去重键必须是「名称+规格」而不是
        # contour_ref —— 实测：床架里十几根不同规格的型钢共用同一个外轮廓
        # （模型给它们都填了同一个 contour_ref），按 ref 去重会把 44 行砍成 5 行。
        # ★ 2026-11-12 复核（275G11C18）：这里**不要**把 level 加进签名。
        #   实测该图模型给了「level=1 顶板 / level=2 顶板（parent=顶板）」同名同规格
        #   两条 —— 那是模型把部件本体又抄了一遍（自环），不是两个节点。放进签名会
        #   让自环子件复活，再被防呆②改名成两个同名行、parent 指向自己 → 树自环。
        #   真正该修的是 cad_ai.ai_structural_assemblies 的「无真子件也提层」，
        #   见 backend/cad_ai.py 同批次注释。
        _sig = (str(row.get("name") or "").strip().lower(),
                str(row.get("spec") or "").strip().lower(),
                str(row.get("code") or "").strip().lower(),
                str(row.get("material") or "").strip(),
                str(row.get("unit") or "").strip(),
                str(row.get("texture") or "").strip(),
                str(row.get("edge") or "").strip(),
                str(row.get("make_type") or "").strip(),
                str(row.get("parent") or "").strip() if row.get("parent") != row.get("name")
                else next((str(c.get("parent") or "") for c in comps
                           if isinstance(c, dict) and c.get("name") == row.get("name")
                           and c.get("parent") != c.get("name")), ""))
        if _sig in seen_ref:
            from business_logic.biz_cad_bom_quality import add_issue, quantity, quality_meta
            from common.num_parse import to_finite
            from business_logic.biz_cad_bom_export import json_safe
            hit = seen_ref[_sig]
            q1, q2 = quantity(hit.get("qty")), quantity(row.get("qty"))
            if q1 != q2:
                add_issue(hit, "quantity_conflict", "qty", "同一模型结果的重复行数量冲突")
                quality_meta(hit).setdefault("quantity_conflicts", []).append([q1, q2])
                hit["qty_pending"] = True
            # ★ 2026-11-25：重复行不再合并模型工序（工序只由规则落值，最后统一收口）。
            remark = str(row.get("remark") or "").strip()
            if remark and remark not in str(hit.get("remark") or ""):
                hit["remark"] = (str(hit.get("remark") or "") + "；" + remark).strip("；")
            c1 = to_finite(hit.get("confidence"))
            c2 = None if isinstance(row.get("confidence"), bool) else to_finite(row.get("confidence"))
            hit["confidence"] = min(c1, max(0, min(1, c2))) if c1 is not None and c2 is not None else None
            if hit["confidence"] is not None and hit["confidence"] < LOW_CONF:
                hit["_low_conf"] = True
            quality_meta(hit).setdefault("duplicate_sources", []).append(json_safe(dict(row)))
            continue
        # 模型显式给的 parent / make_type 先摘出来 —— _normalize_list_row 会把
        # 板件的 parent 默认设成 material，得在这之后覆盖回去
        ai_parent = str(row.get("parent") or "").strip()
        ai_make = str(row.get("make_type") or "").strip()
        p = _m._normalize_list_row(row, alias)
        if not p:
            continue
        from business_logic.biz_cad_bom_quality import capture_source
        capture_source(p, row)
        p["_tier"] = 3          # ③ 视觉/语义层来源（三条取数路径账本，见 cad_tier_policy）
        # ★ 2026-10-23：标记 _src='ai'，让下游两条**早已写明但从未生效**的保护真正起作用：
        #   · _cad_apply_no_code_buy 的保护②「AI 转录的行不动」
        #   · biz_make_type_rules._is_protected 的保护②「AI 转录的行不动」
        #   之前 AI 行从来没有 _src 标记 → 保护形同虚设 → 凡是「无图号」的行全被翻成外购。
        #   实测床头柜（图纸本身没有任何图号，明细栏也无图号列）：18 个板件 + 3 个部件行
        #   被整批翻成外购，材料费恒 0、板材用量算不出来；模型判定其实完全正确
        #   （板件=自制、五金=外购），只是被这条规则翻掉了。
        p["_src"] = "ai"
        # ★ 2026-12-01：VLM 行保留真实 producer。中央转换层若再转一次，会读
        #   `_origin` 写 origin.producer，不再被统一覆盖成 cad_bom_quality。
        try:
            from business_logic import biz_row_origin as _RO
            _RO.tag(p, "vlm", "business_logic.biz_cad_recognize",
                    "_cad_parts_from_ai", rule="vlm_row",
                    detail=str(row.get("name") or ""))
        except Exception:                                  # noqa: BLE001
            pass
        if ai_make in ("自制", "外购"):
            p["make_type"] = ai_make
        if ai_parent:
            p["parent"] = ai_parent
            p["source"] = ai_parent      # build_tree 用 source 归组，必须同步
        # 轮廓回填（可选）：模型给了 contour_ref 才回填真实 2D 矢量几何，
        # 没给就不猜 —— 轮廓只提供长宽/面积，厚度/体积不在这里臆造
        g = None
        try:
            gi = int(str(row.get("contour_ref")).strip())
            if 0 <= gi < len(contours):
                g = contours[gi]
        except (TypeError, ValueError):
            g = None
        if g is not None:
            cp = _cad_part_from_contour(i, g)
            p["geom"] = cp["geom"]
            p["shape"] = cp["shape"]
            # ★ 2026-12-02：轮廓上归属到的图案填充名跟着 contour_ref 落到 AI 行，
            #   随行落 extra_json —— 图案名是图面材质语义的直接证据，不是推断值。
            if cp.get("hatch_patterns"):
                p["hatch_patterns"] = list(cp["hatch_patterns"])
            if not p["spec"]:
                p["spec"] = cp["spec"]
            if not p["material"]:
                p["material"] = cp["material"]
            # ★ 2026-10-29 修复（尺寸源时序 bug）：_normalize_list_row 在 L615 已经
            #   跑完了，但那时 AI comp 的 row 里**没有 geom**（geom 现在才回填）→
            #   part.length/width 保持 None。这里从刚回填的 geom 里再补一次，让
            #   真实几何尺寸（比 VLM 猜的 spec 更准）覆盖/填充。
            #   之前 attr 路径（geom 随 row 一起进 normalize）已经在引擎层修好，
            #   AI+contour 路径是时序问题，必须在回填后就地补。
            _g = p.get("geom") or {}
            # ★ 2026-11-25 用户口径：AI 已读出的确定性长宽不得再被轮廓包围盒改写。
            #   之前这里无条件用 geom 覆盖 length/width，规格串虽保留原值，净尺寸
            #   却可能被轮廓带着走（规格/净尺寸两套数）。现在只在 L/W 缺失时补。
            if (_g.get("length") and _g.get("width")
                    and not (p.get("length") and p.get("width"))):
                p["length"] = float(_g["length"])
                p["width"] = float(_g["width"])
        # ★ 2026-11-09：厚度统一从规格串解析（spec_geom 唯一口径，不猜板厚）。
        #   spec 无厚度 → 不设置 thickness，下游如实报缺口，不做兜底。
        try:
            from common.spec_geom import plate_dims as _pdims
            _dL, _dW, _dT, _known = _pdims(p.get("spec") or "", p.get("qty"))
            if _known and _dT:
                p["thickness"] = float(_dT)
        except Exception:                                        # noqa: BLE001
            pass
        p["unit"] = p.get("unit") or ""
        # ★ 2026-11-17（外部调用流水线第 3+5 招：JSON 锁字段 + 置信度人在回路）：
        #   模型每行可带 confidence（0~1）与 evidence（图面原文依据）。
        #   过去 CAD 主链路**完全没有置信度**，人工只能 33 行全审；有它之后
        #   「只复核低置信项」才成立。
        #   · 没给 → 保持 None，**绝不默认 1.0**（伪造置信度比没有更糟：
        #     1.0 会让这行直接跳过人工复核）；
        #   · 给了 → 落到 p["confidence"]（part_schema 已登记的占位字段）；
        #   · < LOW_CONF → 打 _low_conf 标记，供下游筛选送审。
        _conf = row.get("confidence")
        if _conf is not None:
            try:
                _conf = float(_conf)
                import math
                if isinstance(row.get("confidence"), bool) or not math.isfinite(_conf):
                    raise ValueError("confidence must be finite")
                p["confidence"] = max(0.0, min(1.0, _conf))
                if p["confidence"] < LOW_CONF:
                    p["_low_conf"] = True
            except (TypeError, ValueError):
                pass
        _ev = row.get("evidence")
        if isinstance(_ev, (dict, list)):
            # ★ 2026-12-01：模型返回结构化证据时不再压成字符串；保留原文/帧号/bbox，
            #   下游 quality 层与前端 tooltip 都按 source_evidence[] 统一消费。
            _evs = _ev if isinstance(_ev, list) else [_ev]
            _clean = []
            for _x in _evs:
                if not isinstance(_x, dict):
                    continue
                _d = dict(_x)
                _d.setdefault("source", "vlm")
                _d.setdefault("producer", "biz_cad_recognize._cad_parts_from_ai")
                _clean.append(_d)
            if _clean:
                p["source_evidence"] = _clean
                _txt = "；".join(str(x.get("text") or x.get("quote") or "").strip()
                                for x in _clean if str(x.get("text") or x.get("quote") or "").strip())
                if _txt:
                    p["spec_note"] = _txt[:60]
        else:
            _ev = str(_ev or "").strip()
            if _ev:
                # spec_note 是 part_schema 已登记的「规格来源标注」键（ASSOCIATION_KEYS），
                # 正好承载「这行依据的图面原文」，且不影响既有落库列。
                p["spec_note"] = _ev[:60]
                p["source_evidence"] = [{
                    "source": "vlm", "text": _ev,
                    "producer": "biz_cad_recognize._cad_parts_from_ai",
                }]
        if p.get("source_evidence"):
            # 同步进 quality meta：落库 extra_json 后，快检/前端仍能拿到同一份证据。
            try:
                from business_logic.biz_cad_bom_quality import quality_meta
                quality_meta(p)["source_evidence"] = list(p["source_evidence"])
            except Exception:                              # noqa: BLE001
                pass
        # ★ 2026-10-21：图纸 ATTRIB 提取的 material 同样混装「构件类型」——
        #   方管/PLY18/银镜 占住材质列会让计价查不到密度/单价。在此拆字段
        #   （必须在上面 parent/source 归组之后：parent 可能就取着材质串当分组名，
        #   先拆会把板件的材料分组父节点清空、整棵树塌平）。
        _split_part_fields(p)
        parts.append(p)
        seen_ref[_sig] = p
    # ★ 2026-11-17（人在回路）：把低置信行汇总给日志 —— 人工只需复核这几行，
    #   不必逐行读图。没有 confidence 的行不报（不伪造置信度，也不假装它们可信）。
    _low = [p for p in parts if p.get("_low_conf")]
    if _low:
        log.append("[cad·置信度] 低置信 %d/%d 行（<%.2f，模型自评靠推断），"
                   "建议只复核这些：%s"
                   % (len(_low), len(parts), LOW_CONF,
                      "、".join(str(p.get("name") or "?")[:12] for p in _low[:8])
                      + ("…" if len(_low) > 8 else "")))
    elif parts and all(p.get("confidence") is not None for p in parts):
        log.append("[cad·置信度] %d 行全部 ≥%.2f（模型自评均可信；仍建议抽查）"
                   % (len(parts), LOW_CONF))
    if not parts:
        return [], None
    # 防呆②：多行同名会让 BOM 无法区分（实测模型把 UPPER 1 套在 5 行上）。
    # 同名且规格不同 → 在名字后补规格；同名且规格也相同 → 补序号。
    _seen = {}
    for p in parts:
        nm = str(p.get("name") or "").strip()
        if not nm:
            continue
        _seen[nm] = _seen.get(nm, 0) + 1
    for p in parts:
        nm = str(p.get("name") or "").strip()
        if not nm or _seen.get(nm, 0) < 2:
            continue
        sp = str(p.get("spec") or "").strip()
        if sp:
            p["name"] = f"{nm}-{sp}"
        else:
            _seen[nm + "#"] = _seen.get(nm + "#", 0) + 1
            p["name"] = f"{nm}-{_seen[nm + '#']}"
    if any(_seen.get(str(p.get("name") or "").split("-")[0], 0) > 1 for p in parts):
        log.append("[cad] 检测到多行同名 → 已自动用规格/序号区分，请在 BOM 确认页复核命名")
    # ★ 2026-10-24：尺寸锚定后校验（有锚定证据时才跑；见函数 docstring）
    if dim_anchors:
        try:
            from backend.cad_dim_anchor import flag_parts_against_anchors as _fpa
            _fpa(parts, dim_anchors, log)
        except Exception as _fa_e:                          # noqa: BLE001
            log.append("[cad] 尺寸锚定后校验异常（不阻断）：%s: %s"
                       % (type(_fa_e).__name__, str(_fa_e)[:100]))
    if not attach:
        return parts, None
    # 组合材质串 → 基材 + 封边条，并产出部件清单（assemblies 绝不能是 None，
    # 否则前端 buildBomTree 会把所有 parent 判为找不到宿主、材质平铺到根）
    parts = _merge_mirror_doors(parts, log)
    parts, assemblies = _m._attach_materials_to_parts(parts, log)
    # ★ 2026-10-26：门单饰面收口（文件名线索，基材仍不猜）。
    #   实测 13:45 解析（无锡26040271混油门单）：模型把文件名饰面抄成「混油门」
    #   （非口径词，自动建档后 price=0 → 材料费 0），门扇-1/雷拓移门整行空材质。
    #   BOM 真值（订单BOM.xlsx 材质列）口径 =「混油」。统一收口：
    #   ① 文件名抽饰面词（混油/清油/开放漆/烤漆/水性漆/UV漆）；
    #   ② 行材质为空 → 回填饰面词；
    #   ③ 行材质含饰面词但不等（混油门）→ 归一到饰面词。
    # ★ 2026-10-26：门单饰面收口改走公共口 apply_face_clue（AI 行在此收口；
    #   ②b 属性块/几何路径的行由 biz_pdf_pipeline 落库前统一收口，见该文件）。
    apply_face_clue(parts, file_clue, log)
    # ★ 2026-10-26：材质缺口显性化（实测无锡26040271混油门单：图面无任何材质标注
    #   → 12 行 material 全空 → 材料费静默记 0，用户以为「规格没产生材料」）。
    #   基材仍不猜（铁律：18mm 有 PLY18/MDF18/PB18… 多个候选，猜错就是几百块价差），
    #   但必须把后果亮出来，引导用户走 BOM 页「回填基材」。
    try:
        _selfmade = [p for p in (parts or []) if str(p.get("make_type") or "") == "自制"]
        _no_mat = [p for p in _selfmade if not str(p.get("material") or "").strip()]
        if _selfmade and len(_no_mat) == len(_selfmade):
            log.append("[cad] ⚠ 全图未读到任何材质标注 → %d 行自制件 material 全空，"
                       "材料费将为 0。文件名含饰面字样（如「混油」）可先回填饰面，"
                       "基材请在 BOM 确认页用「回填基材」人工选定" % len(_no_mat))
        elif _no_mat:
            log.append("[cad] ⚠ %d/%d 行自制件缺材质（材料费记 0）：请在 BOM 确认页回填基材"
                       % (len(_no_mat), len(_selfmade)))
    except Exception:                                       # noqa: BLE001
        pass
    return parts, (assemblies or None)


def apply_face_clue(parts, file_clue, log=None):
    """★ 2026-10-26 门单饰面收口（公共口，AI 行与 ②b 属性块/几何行都要过）。

    文件名抽饰面词（混油/清油/开放漆/烤漆/水性漆/UV漆）：
      ① 行材质为空 → 回填饰面词；
      ② 行材质含饰面词但不等（如「混油门」）→ 归一到饰面词。
    基材牌号仍不猜（铁律），单价仍需人工核价。
    返回 (n_fill, n_norm, face)；face=None 表示文件名无饰面线索。"""
    _fm = _FACE_CLUE_RE.search(str(file_clue or ""))
    if not _fm:
        return 0, 0, None
    _face = _fm.group(1)
    _n_fill = _n_norm = 0
    for _p in (parts or []):
        _mat = str(_p.get("material") or "").strip()
        if not _mat:
            _p["material"] = _face
            _n_fill += 1
        elif _face in _mat and _mat != _face:
            _p["material"] = _face
            _n_norm += 1
    if (_n_fill or _n_norm) and log is not None:
        try:
            log.append("[cad] 饰面收口：文件名「%s」→ material=「%s」"
                       "（回填空行 %d · 归一变体 %d；基材/单价仍需人工核价）"
                       % (file_clue, _face, _n_fill, _n_norm))
        except Exception:                                    # noqa: BLE001
            pass
    return _n_fill, _n_norm, _face


def _cad_filter_frames(closed):
    """剔掉「图框级」轮廓 —— 真图纸里 polygonize 会把图纸外框/图签框析成几十个
    几乎一样的巨型多边形（实测一份普通装配图：2074 个封闭轮廓里绝大多数是图框变体），
    不剔掉的话「部件」就全是 20m×5m 的图纸大小。

    判据（命中任一即丢）：
      · 旧规则（单帧主导整张图时兜底）：包围盒宽高都 ≥ 全图 80%，或面积 ≥ 全图包围盒 50%。
      · 新规则（主力，2026-10-07 修正）：图框是「包围了大量其它轮廓」的巨型闭合环。
        真图纸常把整张图按视图切成几个等大图框，单个图框只包 ~50% 轮廓；而最大的真实部件
        最多只包 ~15%，二者差一个数量级。用「bbox 内质心占比 ≥ 40%」即可干净分离。
        计算量控制：只对「面积 ≥ 最大轮廓 10%」的大轮廓做质心计数（图框必然是最大那批）。
    """
    if len(closed) < 2:
        return closed, 0
    cents = [(c["centroid"][0], c["centroid"][1]) for c in closed]
    total = len(cents)
    if total == 0:
        return closed, 0
    max_area = max((c.get("area") or 0) for c in closed)
    # 全图跨度（旧规则兜底：单帧主导整张图时也能剔）
    xs0 = min(c["bbox"][0] for c in closed)
    ys0 = min(c["bbox"][1] for c in closed)
    xs1 = max(c["bbox"][2] for c in closed)
    ys1 = max(c["bbox"][3] for c in closed)
    fw, fh = max(xs1 - xs0, 1e-9), max(ys1 - ys0, 1e-9)
    farea = fw * fh
    keep, dropped = [], 0
    for c in closed:
        x0, y0, x1, y1 = c["bbox"]
        w, h = x1 - x0, y1 - y0
        area = c.get("area") or 0
        # 旧规则兜底
        if w >= fw * 0.8 and h >= fh * 0.8:
            dropped += 1
            continue
        if area >= farea * 0.5:
            dropped += 1
            continue
        # 新规则（主力）：包围了绝大多数其它轮廓 → 图框
        if area >= max_area * 0.1:
            inside = sum(1 for (cx, cy) in cents if x0 <= cx <= x1 and y0 <= cy <= y1)
            if inside / total >= 0.40:
                dropped += 1
                continue
        keep.append(c)
    return (keep if keep else closed), dropped

# ============ 3. 页面/构件识别 + BOM 建模（外购匹配 · 明细规则 · 密度/ERP/规格反算）============


def _cad_copilot_recognize_buy(name, erp_type, is_proc):
    """空 ERP 且被 has_drawing 误判为自制的，用领域判定纠回 外购。

    返回 make_type_detail（如 '采购件'），不匹配返回 ''。绝不覆盖 ERP 权威结论。
    """
    if erp_type or is_proc:
        return ""
    nm = str(name or "")
    if any(k in nm for k in _BUY_PROFILE_KW):
        return "采购件"
    return ""


def _absorb_ai_into_label_rows(parts, log=None):
    """AI 补全行与图面标注行同名时，回填缺失字段并去掉 AI 重复行。

    AI 只有在“图上没有明细栏/属性块”时才补结构行；四边形标注行
    （board_label / design_text）是确定性证据，不能被 AI 重复成两行。
    只做同名精确匹配，不做包含/模糊匹配，避免把「层板」和「不带灯层板」
    这类相近但可能不同的件合并错。
    """
    _ai_by_name = {}
    for p in (parts or []):
        if not isinstance(p, dict):
            continue
        if str(p.get("_src") or "").strip() != "ai":
            continue
        nm = re.sub(r"\s+", "", str(p.get("name") or "")).strip().lower()
        if nm:
            _ai_by_name.setdefault(nm, []).append(p)

    used, changed_log = set(), []
    for p in (parts or []):
        if not isinstance(p, dict):
            continue
        if str(p.get("_src") or "").strip() not in ("board_label", "design_text"):
            continue
        nm = re.sub(r"\s+", "", str(p.get("name") or "")).strip().lower()
        cand = _ai_by_name.get(nm) or []
        if not cand:
            continue
        ai = cand.pop(0)
        changed = []
        for field in ("spec", "material", "qty", "unit"):
            if not p.get(field) and ai.get(field) not in (None, ""):
                p[field] = ai[field]
                changed.append(field)
        # 即使 AI 没补到字段，同名 AI 行也只保留确定性标注行，避免重复计价。
        used.add(id(ai))
        if changed:
            p["ai_filled"] = sorted(set(list(p.get("ai_filled") or []) + changed))
            p["ai_confidence"] = ai.get("confidence")
            p["ai_evidence"] = ai.get("evidence")
            changed_log.append("%s(%s)" % (p.get("name") or "", "/".join(changed)))

    if not used:
        return parts
    out = [p for p in (parts or [])
           if not (isinstance(p, dict) and str(p.get("_src") or "").strip() == "ai"
                   and id(p) in used)]
    if log is not None:
        log.append("[cad] AI 补全与图面标注同名 %d 行 → 回填缺失字段并去重：%s"
                   % (len(used), "、".join(changed_log[:12])))
    return out


def _drop_board_labels_covered_by_detail(parts, log=None):
    """明细栏已经列出的板件 → 丢弃同名的图面标注行。

    ★ 2026-11-23（圆弧切角柜实测）：明细栏 MB-01..MB-07 已给出
      「名称/规格/数量/单位/材质」，图面还另标了 顶板/侧板/隔板。
      两套行同时进 BOM → 标注行没有材质，派生出一堆「待补材质」占位，
      用户看到的就是「板件名称没派生材料」。明细栏是完整确定性数据，
      应作为唯一真源；图面标注仅在明细栏缺少该件时保留。
    """
    _table_names = []
    for p in (parts or []):
        if not isinstance(p, dict):
            continue
        if str(p.get("_src") or "").strip() not in ("text_bom", "frame_text_bom"):
            continue
        _nm = re.sub(r"\s+", "", str(p.get("name") or ""))
        if _nm:
            _table_names.append(_nm)
    if not _table_names:
        return parts
    out, dropped = [], []
    for p in (parts or []):
        if isinstance(p, dict) and str(p.get("_src") or "").strip() == "board_label":
            _nm = re.sub(r"\s+", "", str(p.get("name") or ""))
            if _nm and any((_nm in t) or (t in _nm) for t in _table_names):
                dropped.append(str(p.get("name") or ""))
                continue
        out.append(p)
    if dropped and log is not None:
        log.append("[cad] 明细栏已覆盖的图面标注行 %d 条 → 丢弃（明细栏为唯一真源）：%s"
                   % (len(dropped), "、".join(dropped[:12])))
    return out


def _has_bom_table(parts=None, attr_useful=0, rmeta=None):
    """★ 2026-11-17（用户口径）：图上到底有没有**明细栏**。

    「备注列有图纸 / 备注写外购·采购 / 备注写借用 / 没图号=外购」这四条判据，
    全都建立在**这张图有一张明细栏**这个前提上 —— 有栏才有备注列、才有图号列。
    **没有明细栏的图（设计施工图/方案总图）上，这四条一条都不成立**：
    图纸本来就不往板件上写图号，板件也没有备注列，拿它们判只会把整柜板材判成外购。

    判据用「确定性证据」，不猜：
      ① 属性块明细有效行 > 0（带名称/图号 + 规格/数量）
      ② parts 里存在 `_src` 为 text_bom / frame_text_bom 的行（文字明细表直读）
      ③ 图册路径的明细元数据 rmeta 非空
    """
    try:
        if int(attr_useful or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    for p in (parts or []):
        if isinstance(p, dict) and str(p.get("_src") or "").strip() in ("text_bom",
                                                                        "frame_text_bom"):
            return True
    return bool(rmeta)


def _cad_apply_no_code_buy(parts, log=None, has_table=True):
    """「明细行没有图号 = 外购」。

    ## 前提：这张图**有明细栏**（用户口径 2026-11-17）

    有栏才有图号列。**没有明细栏的图（设计施工图/方案总图）上这条根本不成立** ——
    图纸本来就不往板件上写图号，拿「无图号」判会把整柜板材判成采购件。
    所以先由 `has_table` 闸门放行，没有明细栏就整条规则不执行。

    为什么还需要这条规则：图纸明细栏本身没有「自制/外购」列，ERP 的 erp_type 也常为空，
    于是只能靠名称关键词猜（副驾驶那套），猜不准就整批误判。而「这一行有没有图号」
    是**图纸自己写死的确定性信号** —— 有图号说明本厂出图（自制），没图号说明是
    买回来的成品/标准件（外购）。

    保护（越了界就会制造新事故）：
      ① **AI 转录的行不动**（_src='ai'）—— 模型未必摘录图号字段，若照样判，
         会把所有 AI 补出来的行整批误判成外购；
      ② 已是外购的不动（幂等，可重复调用）。
      ★ 2026-11-10：原「ERP 权威保护（erp_type/make_type_detail 非空 → 不动）」已删除
        —— 用户口径：ERP 结论也可以被规则覆盖，不再无条件保护。

    ⚠ 必须在材质归组（_attach_materials_to_parts）**之前**执行 ——
      归组要用 make_type 决定「外购件不拆原材料」，顺序反了就会给外购件挂上 RAW 行。
    """
    if not has_table:
        if log is not None:
            log.append("[cad] 图上没有明细栏（无属性块明细行/文字明细表）→ "
                       "跳过「无图号=外购」：这张图本来就不写图号，"
                       "该判据不适用（make_type 由名称与来源规则决定）")
        return 0
    n = 0
    for p in (parts or []):
        if not isinstance(p, dict):
            continue
        if str(p.get("make_type") or "").strip() == "外购":
            continue
        if str(p.get("_src") or "").strip() in ("ai", "frame", "detail", "geo",
                                                  "board_label", "cut_code", "split_panel",
                                                  "design_text"):
            # frame = 图框标题栏收割的部件行：每个图框本身就是该部件的部件图/细节图，
            # 属于「有部件图 → 自制」，图框没有图号栏不代表外购，不能被「无图号=外购」翻掉。
            # detail = 门板/附件明细表直读行（2026-10-29）：表里本来就只有规格没有图号，
            # 这些是柜体自制件，不能按「无图号」判外购。
            # geo = 几何候选行（2026-10-31）：名称/材质/图号**故意留空**等人工确认，
            # 拿「无图号=外购」翻成外购等于替人工做了判断，必须保持原样。
            # design_text = 设计标注候选行（2026-11-17）：图纸本来就不在板件上写图号，
            # 其「板件=自制 / 五金=外购」已由 cad_design_bom 的 category 判定并写入
            # make_type；这里若再按「无图号」翻，会把 62 行**全部**（含层板/旁板/顶板）
            # 判成采购件 —— 实测就是这么发生的。
            continue
        # ★ 2026-10-20 修复：明细表确定性规则（_cad_apply_mingxi_rules）已按「图号同前缀」判为
        #   自制的件（same_prefix_nested=True），其部件号就是成品图号前缀，本身**有图号**，
        #   不应被「无图号=外购」翻回外购。这同时是方案总图散标注路径（款式组前缀 code）正确
        #   落「自制」的前提 —— 归一化后 code/drawing_no 已被丢弃，no_code_buy 仅靠 same_prefix_nested
        #   这一上游判定来保留自制结论。
        if p.get("same_prefix_nested"):
            continue
        # ★ 2026-11-23：明细栏「编码」列是图面批注编号，不是「图号」。这类行
        #   本来就有确定标识，不能套用「没图号=外购」；板件自制/五金外购由
        #   名称与材质规则判。
        if p.get("code_is_annotation"):
            continue
        # ★ 2026-11-10：删除「ERP 权威（erp_type/make_type_detail 非空 → 不动）」
        #   用户口径：ERP 结论也可以被规则覆盖，不再无条件保护。
        _no = str(p.get("drawing_no") or p.get("code") or "").strip()
        if not _no:
            p["make_type"] = "外购"
            p["_buy_reason"] = "无图号（用户口径：明细行没图号即外购）"
            n += 1
    if n and log is not None:
        log.append("[cad] 无图号=外购：%d 行明细栏没写图号 → 判为外购"
                   "（AI 转录行不动）" % n)
    return n


def _cad_apply_mingxi_rules(parts, tb_meta, log=None, has_table=True):
    """明细表确定性规则（2026-10-10）：矢量解析已抽出明细表行后，按
    「图号前缀 / 借用 / 标准件」判定 make_type 与层级，作为确定性主干。

    ★ 2026-11-17（用户口径）：本规则**只对明细表里的行成立** ——
    它读的是「图号」和「备注」这两列。没有明细栏的图（设计施工图/方案总图）
    上这两个字段根本不存在，进来的 code/remark 是图面标注原文（如「借用隔壁柜做法」
    「外购成品」），拿正则去匹配只会制造假判定。所以先由 `has_table` 闸门放行，
    没有明细栏就整条不执行。

    规则（与上文解析逻辑一致）：
      ① 备注含「借用」→ 外购(借用件)；
      ② 图号为 DIN / LM / GB / ISO / JIS 等标准件号 → 外购(标准件)；
      ③ 图号前缀与成品图号相同（如 FHLBS17A260414027A-2 / -3）→ 自制，自动嵌套于成品下；
      ④ 其余维持矢量解析给的默认（通常外购）。
    仅当 tb_meta 提供了成品图号时才启用 ③。
    """
    log = log if log is not None else []
    if not parts:
        return parts
    if not has_table:
        log.append("[cad] 图上没有明细栏 → 跳过明细表确定性规则"
                   "（图号前缀 / 借用 / 标准件）：这张图没有图号列和备注列，"
                   "图面标注原文不能当明细表字段用")
        return parts
    prod_code = str((tb_meta or {}).get("drawing_no") or "").strip()
    prefix = re.split(r"[-_]", prod_code)[0] if prod_code else ""
    if prefix:
        log.append(f"[cad] 明细表确定性规则：成品图号 {prod_code} → 前缀 {prefix}（"
                   f"同前缀子件判为自制并自动嵌套）")
    n_self, n_buy_borrow, n_std = 0, 0, 0
    for p in parts:
        code = str(p.get("part_no") or p.get("code") or "").strip()
        note = str(p.get("remark") or "").strip()
        if "借用" in note:
            p["make_type"] = "外购"
            p["make_type_detail"] = "借用件"
            n_buy_borrow += 1
            continue
        # 标准件号：DIN / LM / GB / ISO / JIS 开头。\b 在此不可用（DIN7991 中 N 与 7
        # 都是单词字符，无词边界），改用「前缀后接 数字 / 非单词符 / 行尾」的先行断言，
        # 既能命中 DIN7991 / LM6-14 / GB/T / ISO9001，又不会误伤 DININGTABLE 这类。
        if code and re.match(r"^(DIN|LM|GB|ISO|JIS)(?=\d|[^\w]|$)", code, re.I):
            p["make_type"] = "外购"
            p["make_type_detail"] = "标准件"
            n_std += 1
            continue
        if prefix and code.startswith(prefix):
            p["make_type"] = "自制"
            p["same_prefix_nested"] = True
            n_self += 1
    if prefix or n_buy_borrow or n_std:
        log.append(f"[cad] 明细表规则生效：自制 {n_self} / 外购(借用件) {n_buy_borrow} / "
                   f"外购(标准件) {n_std}")
    return parts


def _fallback_geo_parts(l2, log=None):
    """几何语义兜底：l2.contours + l2.dims → parts（门扇 / 门套 / 框料）。

    适用场景：CAD 无 ATTRIB 属性块 + AI 未配置/调用失败 → 矢量解析 0 部件。
    cad_geometry._filter_aux 修复后辅助层闭合 polyline 已保留，
    细长假料的 bbox 短边 ≈ 真实板厚。

    ★ 2026-10-29 柜单语义护栏（无锡26040277 柜单）：几何阈值在柜单上也能命中
    （柜门板 / 柜侧板 / 柜顶底板长得像门扇 / 竖套 / 横套），先按文件名判定柜类则跳过。

    返回：list[dict] parts（含 name 匹配 _DOOR_FRAME_ANY_RE + size=[L,W,H]），
    或 None 表示兜底条件不满足。
    """
    contours = [c for c in (l2.get("contours") or []) if c.get("kind") == "closed"]
    dims = l2.get("dims") or []
    if len(contours) < 10 or len(dims) < 10:
        return None
    dim_vals = sorted({round(float(d["value"]), 1)
                       for d in dims if d.get("value") is not None})
    if not dim_vals:
        return None

    # ===== 柜/门语义判定（零回归护栏）=====
    _CABINET_KW = ("柜", "衣柜", "书柜", "酒柜", "床头柜", "鞋柜", "橱柜",
                   "餐边柜", "电视柜", "衣柜单", "柜单")
    _file_hint = str(os.path.basename(l2.get("src_path") or l2.get("dxf_path") or ""))
    if any(kw in _file_hint for kw in _CABINET_KW):
        if log is not None:
            log.append("[cad] 全局几何兜底跳过：文件名判定为柜类（柜单不适用门部件几何阈值）")
        return None

    def _nearest_dim(target, bbox=None, tol=20):
        """空间邻近 + 数值最近两步匹配：先筛这个轮廓附近的标注，再找数值最接近的。

        ★ 缺陷修复（2026-11-09）：旧实现只做全局数值匹配——图另一头有个同数值
          标注也会绑过来。正确做法：标注是有空间位置的，先看标注文字落在轮廓
          bbox 外扩范围内（或尺寸界线起点挨着轮廓边），再在这些空间邻近的标注里
          找数值最接近的，不会把远处同数值标注错绑。
        """
        # 第一步：空间邻近筛选（bbox 外扩 80mm 内的标注才算候选）
        candidates = []
        if bbox:
            bx0, by0, bx1, by1 = bbox
            pad = 80.0
            for d in dims:
                if d.get("value") is None:
                    continue
                pos = d.get("pos")
                near = False
                if pos:
                    px, py = float(pos[0]), float(pos[1])
                    if bx0 - pad <= px <= bx1 + pad and by0 - pad <= py <= by1 + pad:
                        near = True
                # 尺寸界线起点挨着轮廓边也算
                if not near:
                    for dpk in ("defpoint", "defpoint2"):
                        dp = d.get(dpk)
                        if dp:
                            dx, dy = float(dp[0]), float(dp[1])
                            if bx0 - 20 <= dx <= bx1 + 20 and by0 - 20 <= dy <= by1 + 20:
                                near = True
                                break
                if near:
                    candidates.append(round(float(d["value"]), 1))
        # 没空间信息（bbox 为空）→ 退到全局匹配（旧行为兜底）
        pool = candidates if candidates else dim_vals
        best, best_d = None, 999999
        for v in pool:
            d = abs(v - target)
            if d < best_d:
                best, best_d = v, d
        return best if best_d < tol else None

    # ===== 第一遍：识别门扇（area 1.5~2.5M）和门套（area > 2.5M）=====
    leafs_raw, frame_panels = [], []
    for c in sorted(contours, key=lambda x: x.get("area", 0), reverse=True):
        area = c.get("area", 0)
        x0, y0, x1, y1 = c["bbox"]
        w_bbox = round(x1 - x0, 1)
        h_bbox = round(y1 - y0, 1)
        if 1.5e6 <= area < 2.5e6:
            leafs_raw.append((w_bbox, h_bbox, c))
        elif area >= 2.5e6:
            frame_panels.append((w_bbox, h_bbox, c))

    parts = []
    _seen_keys = set()

    def _add_part(name, L, W, H, thick, make_type, bbox, **kw):
        # 去重：name + L + W + H 相同只加一次
        key = (name, round(L, 1), round(W, 1), round(H, 1))
        if key in _seen_keys:
            return
        _seen_keys.add(key)
        parts.append({
            "id": "%s-%02d" % (name[:2], len(parts)),
            "name": name,
            "L": round(L, 1), "W": round(W, 1), "H": round(H, 1),
            "size": [round(L, 1), round(W, 1), round(H, 1)],  # _door_assemblies 需要
            "thickness_mm": thick, "make_type": make_type,
            "qty": kw.get("qty", 1),
            "material": kw.get("material", "木材"),
            "product_key": None, "type_hint": kw.get("type_hint", ""),
            "bbox": bbox,
        })

    # 门扇
    for w_bbox, h_bbox, c in leafs_raw:
        W_dim = _nearest_dim(w_bbox, bbox=c["bbox"], tol=20) or w_bbox
        H_dim = _nearest_dim(h_bbox, bbox=c["bbox"], tol=20) or h_bbox
        _add_part("门扇", W_dim, 40, H_dim, 40, "self", c["bbox"], type_hint="door_leaf")

    # 门套（整块）
    for w_bbox, h_bbox, c in frame_panels:
        long_side = max(w_bbox, h_bbox)
        short_side = min(w_bbox, h_bbox)
        L = _nearest_dim(long_side, bbox=c["bbox"], tol=15) or long_side
        H = _nearest_dim(short_side, bbox=c["bbox"], tol=15) or short_side
        _add_part("门套", L, 155, H, 155, "purchase", c["bbox"], type_hint="frame")

    # ===== 第二遍：细长框料（ratio>3, area 0.05~1.5M）→ 竖套/横套 =====
    # 先算门扇的典型高度和宽度（用于判断框料朝向）
    typical_leaf_h = 0.0
    typical_leaf_w = 0.0
    if leafs_raw:
        hs = [max(w, h) for w, h, _ in leafs_raw]
        ws = [min(w, h) for w, h, _ in leafs_raw]
        typical_leaf_h = sum(hs) / len(hs)
        typical_leaf_w = sum(ws) / len(ws)

    door_count = len(leafs_raw) or 1
    jamb_qty = 2 * door_count   # 每个门洞 2 根竖套
    lintel_qty = door_count     # 每个门洞 1 根横套

    vertical_jams = []   # (长, 截面宽, 截面厚)
    horizontal_lintels = []

    for c in contours:
        area = c.get("area", 0)
        if area < 2e4 or area > 2e6:
            continue               # 太小（噪声）或太大（已是门扇/门套）跳过
        x0, y0, x1, y1 = c["bbox"]
        w_bbox = round(abs(x1 - x0), 1)
        h_bbox = round(abs(y1 - y0), 1)
        long_side = max(w_bbox, h_bbox)
        short_side = min(w_bbox, h_bbox)
        if short_side < 10:
            continue               # 截面 < 10mm 是线条/套线，不是框料
        ratio = long_side / max(short_side, 1)
        if ratio < 2.0:
            continue               # 不是长条

        # 用 cad_geometry 推断的厚度（类型感知：细长框料取短边）
        thick = c.get("thickness_mm", 1.0)
        if thick <= 1.0:
            thick = short_side      # 兜底：框料厚 = 短边

        # 按长度分类
        if typical_leaf_h > 0 and abs(long_side - typical_leaf_h) / typical_leaf_h < 0.25:
            # ≈ 门扇高 → 竖套
            vertical_jams.append((long_side, short_side, thick, c["bbox"]))
        elif typical_leaf_w > 0 and abs(long_side - typical_leaf_w) / typical_leaf_w < 0.35:
            # ≈ 门扇宽 → 横套
            horizontal_lintels.append((long_side, short_side, thick, c["bbox"]))
        else:
            # 没门扇参照时：长 ≥ 1800 → 竖套；长 < 1800 → 横套
            if long_side >= 1800:
                vertical_jams.append((long_side, short_side, thick, c["bbox"]))
            else:
                horizontal_lintels.append((long_side, short_side, thick, c["bbox"]))

    # 竖套：优先 cad_geometry thickness_mm 合理的（细长框料类型感知 → thick=short_side）
    if vertical_jams:
        # 评分：thick 和 short_side 接近度 + long_side 接近 typical_leaf_h
        def _score_jam(item):
            L, W, T, bb = item
            # thick 应 ≈ short_side（cad_geometry 类型感知输出）
            thick_ok = abs(T - W) < 2.0
            # 长度应 ≈ 门扇高
            h_score = abs(L - typical_leaf_h) / max(typical_leaf_h, 1) if typical_leaf_h > 0 else 0
            s = 0.0
            s += 100.0 if thick_ok else 0.0
            s -= h_score * 20.0
            s += min(W, 100) / 100.0   # 截面越大越好（过滤噪声）
            return s
        best = max(vertical_jams, key=_score_jam)
        vL, vW, vT, _ = best
        _add_part("竖套", vL, vT, vW, vT, "purchase", (0, 0, 0, 0),
                  qty=jamb_qty, type_hint="frame_jamb")

    # 横套
    if horizontal_lintels:
        def _score_lintel(item):
            L, W, T, bb = item
            thick_ok = abs(T - W) < 2.0
            # 横套长 ≈ 门扇宽 + 2×竖套厚（如果有竖套参考）
            if vertical_jams:
                ref_v = max(vertical_jams, key=lambda x: abs(x[0] - typical_leaf_h))
                expected_L = (typical_leaf_w if typical_leaf_w > 0 else 750) + 2 * ref_v[2]
                l_score = abs(L - expected_L) / max(expected_L, 1)
            else:
                l_score = 0.0
            s = 0.0
            s += 100.0 if thick_ok else 0.0
            s -= l_score * 20.0
            s += min(W, 120) / 120.0
            return s
        best = max(horizontal_lintels, key=_score_lintel)
        hL, hW, hT, _ = best
        _add_part("横套", hL, hT, hW, hT, "purchase", (0, 0, 0, 0),
                  qty=lintel_qty, type_hint="frame_lintel")

    return parts if parts else None


def _frame_geo_parts(l2, ptree, log=None):
    """按图框 bbox 切分 CAD 轮廓 → 每个产品（图号）独立的门扇/门框几何件。

    为什么需要：门单的 BOM 明细常残缺（无锡26040271 实测 4 个产品只有 21 行，
    主卫组只剩「产品名 + 加固板」、次卧组只剩「门套板」，01 组也缺第二根竖套板），
    但图纸里每张图框都画了完整的门扇立面 + 门框料（竖套/横套/套线）。
    仅靠 BOM 出图 → 4 个产品只拼出 1 个门洞，且洞口宽靠 800mm 默认值，模型不准。

    做法：用 product_tree 的 frame(x0,y0,x1,y1) 把 contours 分到各图框，
    逐图框按 bbox 长短边分类：
      · 门扇 —— 短边 ≥400 且面积 ≥0.8M（实测 771×2321 / 736×2321）
      · 竖套 —— 长 ≥2000、截面 ≤130（实测 40×2390 / 50×2330 / 40×2435）
      · 横套 —— 长 600~1500、截面 ≤150（实测 815×40 / 751×50 / 1150×85）
      · 套线 —— 截面 ≤22 的长条（实测 10×2350 / 9.5×2330）
    同一类多根时取截面最大（套板 > 套线）作代表，qty 按门洞惯例（竖套×2、横套×1）。

    ★ 2026-10-29 柜单语义护栏（无锡26040277 柜单）：几何阈值在柜单上也能命中
    （柜门板 455×2372 过"门扇"、柜侧板 25×2390 过"竖套"、柜顶底板 890×149 过"横套"），
    所以先用产品名 + 文件名判定领域，柜类直接跳过，零回归。

    返回：{product_prefix: [part, ...]}；无图框 / 无几何时返回 {}。
    """
    if not l2 or not ptree:
        return {}
    contours = [c for c in (l2.get("contours") or []) if c.get("kind") == "closed"]
    if not contours:
        return {}

    # ===== 柜/门语义判定（零回归护栏）=====
    _CABINET_KW = ("柜", "衣柜", "书柜", "酒柜", "床头柜", "鞋柜", "橱柜",
                   "餐边柜", "电视柜", "衣柜单", "柜单")
    _DOOR_KW = ("门单", "混油门", "木门", "防盗门", "入户门", "卧室门",
                "垭口", "门洞", "门窗", "钢木门", "防火门", "隐形门",
                "门柜木饰面", "套装门")
    # 文件名（订单级，最准）和产品名合判
    _file_hint = str(os.path.basename(l2.get("src_path") or l2.get("dxf_path") or ""))
    _names_hint = " ".join(str(n.get("name") or "") for n in ptree if isinstance(n, dict))
    _all_hint = (_file_hint + " " + _names_hint).lower()
    _is_cabinet = any(kw in _all_hint for kw in _CABINET_KW)
    _is_door = any(kw in _all_hint for kw in _DOOR_KW)
    # 优先级：柜 > 门（"门柜木饰面订单"里文件名如果有"柜单"则柜优先；
    #   纯门单订单名一般是"XX混油门单"，不带柜）
    if _is_cabinet and not _is_door:
        if log is not None:
            log.append("[cad] 图框几何补强跳过：语义判定为柜类（柜关键词优先命中），"
                       "门部件阈值在柜面板/侧板/顶底板上会误触发")
        return {}
    if _is_cabinet and _is_door:
        # 同时命中 → 看文件名的后缀（订单惯例："混油门单" vs "混油柜单"）
        if "柜单" in _file_hint or "柜" in os.path.splitext(_file_hint)[0][-6:]:
            if log is not None:
                log.append("[cad] 图框几何补强跳过：文件名后缀判定为柜单")
            return {}
        # 门单继续，柜关键词可能只是订单名里的"门柜木饰面"泛指
    # 都不命中 → 默认启用（比如文件名只是"A项目图纸"的无提示场景，保持历史行为）

    out = {}
    for node in ptree:
        if not isinstance(node, dict):
            continue
        prefix = str(node.get("drawing_no") or "").strip()
        fr = node.get("frame") or {}
        x0, y0 = fr.get("x0"), fr.get("y0")
        x1, y1 = fr.get("x1"), fr.get("y1")
        if not prefix or None in (x0, y0, x1, y1):
            continue
        # 图框内轮廓（留 1mm 容差，图框块与轮廓常共边）
        inside = [c for c in contours
                  if c["bbox"][0] >= x0 - 1 and c["bbox"][2] <= x1 + 1
                  and c["bbox"][1] >= y0 - 1 and c["bbox"][3] <= y1 + 1]
        if not inside:
            continue

        leafs, jambs, lintels, trims = [], [], [], []
        for c in inside:
            bx0, by0, bx1, by1 = c["bbox"]
            w = abs(bx1 - bx0)
            h = abs(by1 - by0)
            long_side, short_side = max(w, h), min(w, h)
            area = c.get("area", 0)
            ratio = long_side / max(short_side, 1)
            thick = c.get("thickness_mm", 0) or 0
            if short_side >= 400 and area >= 8e5:
                leafs.append((area, long_side, short_side, thick, c["bbox"]))
            elif long_side >= 2000 and short_side <= 130 and ratio >= 8:
                jambs.append((short_side, long_side, thick, c["bbox"]))
            elif 600 <= long_side <= 1500 and short_side <= 150 and ratio >= 3:
                lintels.append((long_side, short_side, thick, c["bbox"]))
            elif short_side <= 22 and long_side >= 1000:
                trims.append((short_side, long_side, thick, c["bbox"]))

        ps = []
        leaf_w = 0.0
        if leafs:
            _, lh, lw, lt, bbox = max(leafs)          # 面积最大 = 门扇立面
            lt = lt if lt > 1.0 else 40.0
            leaf_w = lw
            ps.append({
                "id": "%s-L1" % prefix, "name": "门扇",
                "L": round(lw, 1), "W": round(lt, 1), "H": round(lh, 1),
                "size": [round(lw, 1), round(lt, 1), round(lh, 1)],
                "thickness_mm": round(lt, 1), "make_type": "自制", "qty": 1,
                "material": "木材", "product": prefix, "product_prefix": prefix,
                "product_key": prefix,
                "type_hint": "door_leaf", "geo_src": "frame_bbox", "bbox": bbox,
            })

        jw = jt = 0.0
        if jambs:
            jw, jl, jt, bbox = max(jambs)             # 截面最大 = 套板（非套线）
            jt = jt if jt > 1.0 else jw
            ps.append({
                "id": "%s-J1" % prefix, "name": "门套竖板",
                "L": round(jl, 1), "W": round(jw, 1), "H": round(jw, 1),
                "size": [round(jl, 1), round(jw, 1), round(jw, 1)],
                "thickness_mm": round(jt, 1), "make_type": "自制", "qty": 2,
                "material": "木材", "product": prefix, "product_prefix": prefix,
                "product_key": prefix,
                "type_hint": "frame_jamb", "geo_src": "frame_bbox", "bbox": bbox,
            })

        if lintels:
            # 横套长 ≈ 洞口宽 = 门扇宽 + 2×竖套截面；有门扇时按此挑最接近的一根
            if leaf_w > 0 and jw > 0:
                expected = leaf_w + 2.0 * jw
                hl, hw, ht, bbox = min(lintels, key=lambda x: abs(x[0] - expected))
            else:
                hl, hw, ht, bbox = max(lintels, key=lambda x: x[0])
            ht = ht if ht > 1.0 else hw
            ps.append({
                "id": "%s-H1" % prefix, "name": "门套横板",
                "L": round(hl, 1), "W": round(hw, 1), "H": round(hw, 1),
                "size": [round(hl, 1), round(hw, 1), round(hw, 1)],
                "thickness_mm": round(ht, 1), "make_type": "自制", "qty": 1,
                "material": "木材", "product": prefix, "product_prefix": prefix,
                "product_key": prefix,
                "type_hint": "frame_lintel", "geo_src": "frame_bbox", "bbox": bbox,
            })

        if trims:
            tw, tl, tt, bbox = max(trims, key=lambda x: x[1])
            ps.append({
                "id": "%s-T1" % prefix, "name": "套线",
                "L": round(tl, 1), "W": round(tw, 1), "H": round(tw, 1),
                "size": [round(tl, 1), round(tw, 1), round(tw, 1)],
                "thickness_mm": round(tt if tt > 1.0 else tw, 1),
                "make_type": "自制", "qty": 2,
                "material": "木材", "product": prefix, "product_prefix": prefix,
                "product_key": prefix,
                "type_hint": "frame_trim", "geo_src": "frame_bbox", "bbox": bbox,
            })

        if ps:
            out[prefix] = ps
            if log is not None:
                log.append("[cad] 图框几何 %s「%s」→ %s"
                           % (prefix, str(node.get("name") or "")[:16],
                              "、".join("%s %.0f×%.0f" % (p["name"], p["L"], p["W"])
                                        for p in ps)))
    return out


def _apply_frame_geo(parts, geo, log=None):
    """把图框几何件并入 parts：结构件按图号替换，五金/无尺寸杂项保留。

    规则（保守，只动有几何证据的图号）：
      · 该图号有几何件 → 删掉同图号下「结构件」（门扇/套板/套线/门套/线条/门档…），
        并入几何件（尺寸来自 CAD 实测，比残缺 BOM 规格准）；
      · 五金件（铰链/拉手/合页/门锁/加固板等）不参与立面布局，原样保留，BOM 金额不丢；
      · 没有几何件的图号 → 完全保持原样（零回归）。
    """
    if not geo:
        return parts
    _STRUCT_RE = re.compile(
        r"(门扇|套板|套线|门套|竖套|横套|门框|线条|门档|门挡|门梃|收口|垭口|顶板|横板|帽头)")
    kept, dropped = [], 0
    for p in (parts or []):
        prod = str(p.get("product") or p.get("product_key") or "").strip()
        if prod in geo and _STRUCT_RE.search(str(p.get("name") or "")):
            dropped += 1
            continue
        kept.append(p)
    for prod, gps in geo.items():
        kept.extend(gps)
    if log is not None and dropped:
        log.append("[cad] ★ 图框几何替换 %d 条残缺结构件（%d 个图框有实测几何），"
                   "尺寸改由 CAD bbox 决定" % (dropped, len(geo)))
    return kept


# =========================== 2026-10-29 设计说明文字补强 ===========================
# 图纸里 MTEXT 写着"门板造型亚特兰特、材质北美樱桃、颜色象牙白混油" ——
# 这些明明就是 CAD 文件明文，cad_parser 已经读进 l2.texts，直接正则解析，
# 根本不走 VLM。cad_recognize 之前只靠几何推断 → 全是"门套竖板 / 木材"这种
# 无语义词，现在这层直接把设计说明栏的 key:value 按图框 bbox 归位后填进 parts。
_DESIGN_KEY_RE = re.compile(r"^([\u4e00-\u9fa5A-Za-z0-9]{2,12})\s*[：:；;]\s*(.+)$")
_COLOR_HINT_RE = re.compile(r"(混油|吸塑|油漆|饰面|烤漆|免漆|覆膜|UV|水性漆)")
_NAME_KEYS = ("门板造型", "门板型号", "板材类型")


def _set_once(p, key, val):
    """附属字段（颜色/型号/工艺）只填空位：上游或人工已写过的不覆盖（2026-10-31）。"""
    val = str(val or "").strip()
    if val and not str(p.get(key) or "").strip():
        p[key] = val
    return p


def _explode_note_value(k, v):
    """设计说明栏一个格子里塞了整句声明 → 拆成多个 key:value（2026-10-31）。

    ★ 实测（WPDZ-2022-12.28 整装图纸）MTEXT 就写成一行：
        门板造型：亚特兰特，颜色：象牙白，材质：北美樱桃
      旧版把**整句**当成「门板造型」的值，于是
        · p["material"] = 整句     → 物料库里长键自动建档、price=0、材料费静默 0，
                                      键长还会撞爆 material_master.material_code(32)
        · p["name"] = 整句 + "门板" → 部件名叫「亚特兰特，颜色：象牙白，材质：北美樱桃门板」
      现在就地拆：造型只留「亚特兰特」，颜色/材质/工艺/等级各归各 key。

    判定口径**只在 biz_part_type 一处**（这里不另拆一份词表，避免两处漂移）：
    走 `split_value` = 声明拆解 + 每个材质段再走一次三桶，所以
    「材质：吸塑门板」= 工艺 吸塑 + 构件 门板，**不会**把 吸塑门板 当材料名登记。
    拆不出结构证据的（象牙白 / 8308 / 混油多层板）整值原样留给这个 key，老行为不变。
    """
    sv = _split_value(v)
    _mat = str(sv.get("material") or "").strip()
    _dec = {b: str(sv.get(b) or "").strip()
            for b in ("color", "model", "grade", "surface", "part_type")
            if str(sv.get(b) or "").strip()}
    if not _dec and (_mat == v or not _mat):
        return [(k, v)]
    _own = {"材质": _mat, "材料": _mat, "基材": _mat, "柜体材质": _mat,
            "颜色": _dec.get("color", ""), "色号": _dec.get("color", ""),
            "花色": _dec.get("color", ""), "工艺": _dec.get("surface", "")}.get(k, "")
    out = [(k, _own or _dec.get("model") or _mat or _dec.get("part_type") or v)]
    _seen = {out[0][0]}
    for _lbl, _val in (("材质", _mat), ("颜色", _dec.get("color", "")),
                       ("工艺", _dec.get("surface", "")),
                       ("环保等级", _dec.get("grade", ""))):
        if not _val or _lbl in _seen:
            continue
        _seen.add(_lbl)
        out.append((_lbl, _val))
    # 型号/造型代号即使不是本格的标题也留着（「材质：GF796面料」里的 GF796 别丢）
    if _dec.get("model") and k not in ("门板造型", "门板型号"):
        out.append(("门板型号", _dec["model"]))
    return out


def _note_put(dst, k, v):
    """写设计说明 kv：同 key 保留更长值（老口径），但**声明整句先拆再写**。"""
    for _k2, _v2 in _explode_note_value(k, v):
        if not _v2:
            continue
        if _k2 not in dst or len(_v2) > len(dst.get(_k2, "")):
            dst[_k2] = _v2



def _parse_design_note_texts(l2, ptree):
    """把 l2.texts 按产品图框 bbox 归位，解析设计说明栏的 key:value 对。

    返回 {product_no: {"材质": "北美樱桃", "颜色": "象牙白混油", "门板造型": "亚特兰特", ...}}
    """
    _fbox = {}                      # _fb 已被循环变量占，改叫 _fbox 避免变量名覆盖 bug
    _prod_map = {}
    for p in ptree or []:
        _pid = str(p.get("drawing_no") or "").strip()
        _frame = p.get("frame") or {}
        if _pid and _frame:
            try:
                _fbox[_pid] = (float(_frame.get("x0", 1e18)), float(_frame.get("y0", 1e18)),
                               float(_frame.get("x1", -1e18)), float(_frame.get("y1", -1e18)))
            except Exception:
                continue
            _prod_map[_pid] = p.get("name") or _pid

    def _in_frame(x, y, fb):
        return fb[0] - 50 <= x <= fb[2] + 50 and fb[1] - 50 <= y <= fb[3] + 50

    _out = {}
    for t in (l2 or {}).get("texts") or []:
        if not isinstance(t, dict):
            continue
        _txt = str(t.get("text") or "").strip()
        if not _txt:
            continue
        _pos = t.get("pos") or (0, 0)
        try:
            _x, _y = float(_pos[0]), float(_pos[1])
        except Exception:
            continue
        # 找属于哪个产品图框（点落在哪个 bbox 里）
        _hit = None
        for _pid2, _box in _fbox.items():
            if _in_frame(_x, _y, _box):
                _hit = _pid2; break
        if not _hit:
            continue
        _lines = [ln.strip() for ln in _txt.split("\n") if ln.strip()]
        _kv = {}
        for _ln in _lines:
            _m = _DESIGN_KEY_RE.match(_ln)
            if _m:
                _k, _v = _m.group(1), _m.group(2).strip()
                # 清理 value 尾部的中文分号残留（图里有时写成 "顶线；平板"）
                _v = _v.rstrip("；;，,。. ")
                if _v:
                    _kv[_k] = _v
        if _kv and _hit:
            _d = _out.setdefault(_hit, {})
            for _k, _v in _kv.items():
                # 同 key 保留更长值（老口径）+ 一格整句声明先拆成多个 key（2026-10-31）
                _note_put(_d, _k, _v)
    return _out


def _looks_like_product_root(row, product_name=""):
    """产品总装行判据（只用于补产品尺寸 / 标结构根，不删行）。

    证据优先级：
      1. 上游显式 `_is_product_row` / `_frame_placeholder`；
      2. AI 产品行 `spec_note` 或 `cad_bom.raw.evidence` 以 `PRODUCT` 开头
         （实测 `K03Q03818下` 产品行就是 `PRODUCT K03Q03818下`）；
      3. level=1、parent 为空、名称与文件产品名相同/包含（旧数据兼容）。
    注意：`node_type=P + product_prefix` 只是图号归属，不是产品证据 ——
    亚振实测 18 条顶层板件都有前缀，旧判据会把侧板/背板当产品根。
    """
    if not isinstance(row, dict):
        return False
    if row.get("_is_product_row") or row.get("_frame_placeholder"):
        return True
    # ★ 2026-11-20（实数据反证）：旧条件「node_type=P + product_prefix + parent 空」
    #   把亚振 18 条顶层板件（侧板/背板/踢脚线/层板/门锁…）全判成产品根，
    #   单图框时会把整柜外廓 W×D×H 写到一块侧板上。产品前缀只是图号归属，
    #   不是产品证据 —— 必须由 _frame_placeholder / PRODUCT 证据 / 产品名匹配认定。
    _sn = str(row.get("spec_note") or "").strip()
    if _sn.upper().startswith("PRODUCT"):
        return True
    _ex = row.get("extra_json")
    if isinstance(_ex, dict):
        _raw = ((_ex.get("cad_bom") or {}).get("raw") or {})
        if str(_raw.get("evidence") or "").upper().startswith("PRODUCT"):
            return True
    _lv = str(row.get("level") or "").strip()
    _par = str(row.get("parent") or "").strip()
    _nm = str(row.get("name") or "").strip()
    _pn = str(product_name or "").strip()
    if _lv in ("1", "1.0") and not _par and _nm and _pn:
        _kn = re.sub(r"[\s\u3000]+", "", _nm).lower()
        _kp = re.sub(r"[\s\u3000]+", "", _pn).lower()
        if _kn and (_kn == _kp or (len(_kn) >= 3 and _kn in _kp)):
            return True
    # ★ 2026-11-20（实测 K03QQ3818 餐边柜）：AI 行**没有 level 字段**（返回的是
    #   parent 扁平表），旧判据只认 level=1 → 产品根认不出来，三视图 W×D×H
    #   无处落值，界面产品行规格/净长净宽净高全空。
    #   补两条无 level 证据：① parent 为空 + 名称等于标题栏产品名
    #   （餐边柜）；② parent 为空 + part_no 命中产品图号（K03QQ3818下 …）。
    if not _par and _nm:
        _kn = re.sub(r"[\s\u3000]+", "", _nm).lower()
        _kp = re.sub(r"[\s\u3000]+", "", _pn).lower()
        if _kn and _kp and (_kn == _kp or (len(_kn) >= 3 and _kn in _kp)):
            return True
    return False


def _overall_dims_from_text(texts):
    """图纸文字里的产品整体尺寸 → (宽, 深, 高, raw) 或 None。

    ★ 2026-11-30（BTT1174 实测）：`組立尺寸:2118x985x1586mm` 与三维包络
      2118×985×1586 同序（宽×深×高）。旧实现把組立尺寸当成「长×深(高)×宽」
      会把 1586 写进深度、985 写进高度，规格串变成 2118x1586x985 —— 与标题栏
      不一致，三维也会按错轴序搭盒。现统一由 cad_text.overall_dims_from_texts
      解析，只认明确标签，保持原序。
    """
    try:
        from backend.cad_text import overall_dims_from_texts
        got = overall_dims_from_texts(texts)
    except Exception:                                     # noqa: BLE001
        got = None
    if got:
        return got["width"], got["depth"], got["height"], got["raw"]
    return None


def _apply_overall_dims_from_text(parts, assemblies, texts, product_name,
                                  product_code="", log=None):
    """把图纸「組立尺寸」落到唯一产品根（装配行 + 产品部件行）。

    只认**唯一根**：有多个无父装配时不猜，直接跳过并记日志。
    """
    got = _overall_dims_from_text(texts)
    if not got:
        return 0
    width, depth, height, raw = got
    pname = str(product_name or "").strip()
    pcode = str(product_code or "").strip()

    def _is_root(a):
        if not isinstance(a, dict) or a.get("parent_code") or a.get("parent"):
            return False
        code = str(a.get("code") or "").strip()
        name = str(a.get("name") or "").strip()
        # ★ 2026-11-30：产品图号必须**精确等于**根图号。
        #   旧写法 `code.startswith(pcode + "-")` 把 BTT1174-01…A5 全判成根，
        #   roots=17 → 不走合成根 → 产品行永远没有 spec；子装配也被误当产品根。
        if pcode and code == pcode:
            return True
        return bool(pname and name == pname)

    roots = [a for a in (assemblies or []) if _is_root(a)]
    if not roots and pname and isinstance(assemblies, list):
        # ★ 2026-11-28（BTT1174）：这张图的子装配都是 BTT1174-xx、没有一条
        #   code == BTT1174 的产品根；产品根只存在于标题栏文字。补最小合成根，
        #   build_tree 会把无父的子装配仍挂在这个产品节点下。
        root = {"code": pcode or "", "name": pname, "qty": 1,
                "_synthetic_root": True}
        assemblies.append(root)
        roots = [root]
        if log is not None:
            log.append("[cad·整体尺寸] 无产品根，补合成根：%s / %s"
                       % (pname, pcode or "无图号"))
    if len(roots) != 1:
        if log and roots:
            log.append("[cad·整体尺寸] 根装配 %d 个，不猜归属：%s" % (len(roots), raw))
        return 0
    root = roots[0]
    spec = "%gx%gx%g" % (width, depth, height)
    root["spec"] = spec
    root["spec_source"] = "drawing_text_overall"
    # 产品行口径：净长/净宽/净高，顺序与标题栏原序一致
    root["net_l"], root["net_w"], root["net_h"] = width, depth, height
    root["net_src"] = "cad_text_overall"
    # 产品占位部件行只认精确产品图号/产品名，不能把 BTT1174-01 子装配也刷成产品尺寸
    for p in (parts or []):
        if not isinstance(p, dict):
            continue
        pc = str(p.get("code") or p.get("part_no") or "").strip()
        pn = str(p.get("name") or "").strip()
        if (pcode and pc == pcode and not p.get("parent_code")) \
                or (pname and pn == pname):
            p["spec"] = spec
            p["spec_source"] = "drawing_text_overall"
            p["net_l"], p["net_w"], p["net_h"] = width, depth, height
            p["net_src"] = "cad_text_overall"
    if log:
        log.append("[cad·整体尺寸] 图纸文字落产品根：%s → %s（宽/深/高）"
                   % (raw, spec))
    return 1


def _assign_product_root_specs(parts, assemblies, products, product_tree=None,
                               product_name="", log=None):
    """三视图产品尺寸 → 产品总装行 / 柜体装配行的 `spec`（2026-11-20）。

    用户口径：餐边柜、柜体必须直接从 X/Y 三视图读出 W×D×H，不能只在板件行有尺寸。
    数据链：`cad_product_dims.resolve_products()` 已按柜宽链 + 同 x 垂直链算出
    W/H/D；这里只做**归属与落值**：
      · 产品总装行（parts 里的 PRODUCT 行 / 产品占位行）→ 整组外廓 W×D×H；
      · 中间装配行「柜体」若存在 → 同一组外廓（单产品/单柜体才落，多个柜体不猜）；
      · 中间装配行不存在但部件的 parent 指向「柜体」→ 补一条虚拟装配行，
        让树里有可显示尺寸的柜体节点，而不是 `__phantom` 空白节点。
    任一轴缺失时不补 0；`product_spec()` 只拼已有轴。
    """
    if not parts:
        return 0
    from backend.cad_product_dims import product_envelope

    prods_all = [p for p in (products or []) if isinstance(p, dict) and p.get("width")]
    # 同一张图里可能同时识别出主视图产品和侧视图/局部视图片段（如 1500 主柜 +
    # 490 侧板视图）。产品行只接受**三视图闭合**的产品；把缺 D 的片段并进外廓
    # 会把宽度算成 1500+490+间隙=2454.3（实测圆弧切角柜），必须先从候选里剔除。
    prods = [p for p in prods_all if p.get("projection_ok")] or prods_all
    if not prods:
        return 0
    # 按图框分组：同一图框的多段柜宽 → 一个产品外廓
    groups = {}
    for p in prods:
        groups.setdefault(p.get("frame_idx"), []).append(p)
    env_by_frame = {fi: product_envelope(v) for fi, v in groups.items()}
    env_all = product_envelope(prods) if len(groups) == 1 else None

    root_rows = [r for r in parts if _looks_like_product_root(r, product_name)]
    root_asms = [a for a in (assemblies or []) if _looks_like_product_root(a, product_name)]

    def _not_a_board_row(r):
        """图面标注行（层板/侧板…）不是产品根，绝不能把产品外廓写到它头上。

        ★ 2026-11-20 实测：board_label 的「层板(ROW1)」被单图框身份继承打上了
          product_prefix='K03QQ3818下 K03QQ3819上'，于是被下面按前缀匹配进
          `_tops` 当成产品根 → 层板规格被写成 600×280×1450（用户实报「层板也是没有的」）。
        """
        if str(r.get("_src") or "") == "board_label":
            return False
        # 明细表「编码」列 = 图面批注编号，是平铺部件行，不能当产品根/柜体根。
        if r.get("code_is_annotation"):
            return False
        if re.match(r"^ROW\d+", str(r.get("part_no") or "").strip(), flags=re.I):
            return False
        return True

    root_rows = [r for r in root_rows if _not_a_board_row(r)]
    # ★ 2026-11-20（实报 K03QQ3818餐边柜）：AI 产品行 name=图号、spec_note=图号，
    #   既不是 PRODUCT 证据也不等于标题栏产品名「餐边柜」→ _looks_like_product_root
    #   认不出；同时 VLM 又补了一条「未编号」_frame_placeholder 根 → 产品行规格空白。
    #   这里只用**产品树身份**兜底：单产品图框的 drawing_no/name 去匹配顶层行，
    #   绝不按「谁有下级」猜根（会把门套横板之类中间件误当产品）。
    if not root_rows:
        _pt = [p for p in (product_tree or []) if isinstance(p, dict) and p.get("is_product")]
        if len(_pt) == 1:
            _no = str(_pt[0].get("drawing_no") or "").strip()
            _nm = str(_pt[0].get("name") or "").strip()
            # 图号栏常是「K03QQ3818下 K03QQ3819上」多型号并列：按空白/逗号拆成
            # 独立编号再匹配，否则整串永远不等于单条产品行的「K03QQ3818下」。
            _keys = [k for k in (_no, _nm) if k]
            for _s in (_no, _nm):
                for _tok in re.split(r"[\s,，、/;；]+", _s):
                    if len(_tok) >= 3 and _tok not in _keys:
                        _keys.append(_tok)
            # ★ 2026-11-20：AI 行没有 level（扁平 parent 表）→ 旧 `level in (1,1.0)` 会把
            #   K03QQ3818 餐边柜的产品行滤掉 → 产品尺寸永远落不上。改判「无 parent 的顶层行」，
            #   匹配键补上 part_no（图号栏原文就写在 part_no 里）。
            _tops = [r for r in parts
                     if not str(r.get("parent") or "").strip() and _not_a_board_row(r)]
            _matches = []
            for r in _tops:
                _ids = (str(r.get("name") or "").strip(),
                        str(r.get("part_no") or "").strip(),
                        str(r.get("spec_note") or "").strip(),
                        str(r.get("product_prefix") or r.get("product") or "").strip())
                if any(k and any(k in x for x in _ids if x) for k in _keys):
                    _matches.append(r)
            if len(_matches) == 1:
                root_rows = _matches
                # 无下级部件的占位根只是图框标记，已有真实产品根时让位
                root_asms = [a for a in root_asms if not a.get("_frame_placeholder")]
    # ★ 2026-11-23（用户实报「产品尺寸又没出来」，test002）：该图没有图框
    #   （②d 图框检测 0 个 → 产品树 0 个节点），产品行是**文本 BOM** 抽出来的
    #   seq=0 / level=1 / parent 空 / 件号 CJ-002 —— 既没有 PRODUCT 证据，
    #   也不等于标题栏产品名（test002（无编号））→ `_looks_like_product_root`
    #   认不出 → root_rows 空 → 这里直接 return 0，三视图外廓无处可落，
    #   界面产品行/柜体行净长净宽净高永远是「—」。
    #   单产品图（产品尺寸只落在一个图框组里）时，parent 为空且带 level 的
    #   唯一顶层行 = 本图总装件号；中间那层「柜体」是装配层、不是根。
    if not root_rows and not root_asms and len(groups) == 1:
        _tops = [r for r in parts if isinstance(r, dict)
                 and not str(r.get("parent") or "").strip()
                 and _not_a_board_row(r)
                 and str(r.get("level") or "").strip() in ("1", "1.0", "")]
        _child_parents = {str(r.get("parent") or "").strip()
                          for r in parts if isinstance(r, dict)}
        if len(_tops) == 1 and len(_child_parents) > 1:
            root_rows = _tops
            if log:
                log.append("[cad·产品尺寸] 无图框单产品图：按唯一顶层行认定产品根 %s"
                           % (str(_tops[0].get("part_no") or _tops[0].get("name") or "")))
    if not root_rows and not root_asms:
        return 0

    def _pick_env(row):
        """按行上可用的归属证据选产品外廓；分不出就返回 None（不猜）。"""
        fi = row.get("frame_idx")
        if fi in env_by_frame:
            return env_by_frame[fi]
        _pn = str(row.get("product_prefix") or row.get("product") or "").strip()
        _nm = str(row.get("name") or "").strip()
        # 产品行的图号前缀能反查同前缀部件的 frame_idx：唯一图框时直接取该框外廓。
        # 亚振的「01A立面」产品行没有 frame_idx，但下属板件有，靠这条才能对上。
        if _pn:
            _pf = {p.get("frame_idx") for p in parts
                   if str(p.get("product_prefix") or p.get("product") or "").strip() == _pn
                   and p.get("frame_idx") is not None}
            if len(_pf) == 1:
                _fi = next(iter(_pf))
                if _fi in env_by_frame:
                    return env_by_frame[_fi]
        _matching_frames = []
        # 图号/产品名 ↔ 产品视图标题（如 01A立面 / 厨房A立面图）
        for fi, items in groups.items():
            _hit = False
            for ip in items:
                _view = str(ip.get("view") or "")
                if _pn and (_pn in _view or _view in _pn):
                    _hit = True
                    break
                if _nm and (_nm in _view or _view in _nm):
                    _hit = True
                    break
            if _hit:
                _matching_frames.append(fi)
        if len(_matching_frames) == 1:
            return env_by_frame[_matching_frames[0]]
        # 只有唯一一个「A/B/C」系列候选时才按系列归属；亚振同一系列跨 2 个图框
        # （地柜 + 吊柜），按系列硬配会把 5 段柜的产品行缩成第 1 段 400×680，必须放弃。
        _series = ""
        for ip in prods:
            _view0 = str(ip.get("view") or "")
            if _nm and _view0 and _nm in _view0:
                _series = str(ip.get("series") or "").upper()
                break
        if _series:
            _series_frames = [fi for fi, items in groups.items()
                              if any(str(ip.get("series") or "").upper() == _series
                                     for ip in items)]
            if len(_series_frames) == 1:
                return env_by_frame[_series_frames[0]]
        if env_all:
            return env_all
        if len(env_by_frame) == 1:
            return next(iter(env_by_frame.values()))
        return None

    filled = 0
    chosen = []
    # ★ 2026-11-20：只让「身份对产品」的行吃产品外廓。
    #   库里曾出现 上柜/下柜（部件）与 层板（图面标注行）都被写成 600x280x1450 ——
    #   它们只是「顶层行」，不是产品。产品行在场时，其余顶层行一律不写产品规格。
    _pname0 = str(product_name or "").strip()
    _pno0 = ""
    try:
        _pno0 = str((product_tree or [{}])[0].get("drawing_no") or "").strip()
    except Exception:                                          # noqa: BLE001
        _pno0 = ""

    def _identity_hit(r):
        _n = str(r.get("name") or "").strip()
        _c = str(r.get("part_no") or "").strip()
        if _pname0 and _n == _pname0:
            return True
        if _pno0 and _c and (_c == _pno0 or _c in _pno0):
            return True
        return bool(r.get("_is_product_row"))

    _cands = list(root_rows) + list(root_asms)
    _hits = [r for r in _cands if _identity_hit(r)]
    if _hits:
        _cands = _hits
    for r in _cands:
        if not _not_a_board_row(r):
            continue
        # 双保险：名字本身就是板件（层板/侧板/背板…）的行不是产品根。
        # 产品名不同名、又不带产品图号时，板件名一律拒收产品外廓。
        _rn = str(r.get("name") or "").strip()
        if (_rn and _rn != str(product_name or "").strip()
                and re.match(r"^(活动)?(层板|侧板|背板|顶板|底板|门板|抽屉面板|横条|立板)", _rn)):
            if log:
                log.append("[cad·产品尺寸] 跳过板件行，不写产品外廓：%s" % _rn)
            continue
        env = _pick_env(r)
        # P1 硬门禁：三视图必须同时闭合（W/H/D 齐全）才给产品行落规格。
        # 缺任一轴时产品行保持空白，绝不拼两轴、绝不补 0。
        if not env or not env.get("spec") or not env.get("projection_ok"):
            continue
        _old = str(r.get("spec") or "").strip()
        # ★ 2026-11-20（用户口径「餐边柜是产品那一级，长宽高 600/280/1450 必须出来」）：
        #   产品行规格以**三视图标注+坐标**为唯一权威，AI/轮廓猜出来的值一律覆盖。
        #   实测产品行的 spec 被轮廓包围盒写成 560×280（一块层板的外形），
        #   产品名字段也确实不参与尺寸 —— 不覆盖就永远是错的。
        if _old != env["spec"]:
            r["spec"] = env["spec"]
            r["spec_source"] = "product_three_view"
            r["dim_evidence"] = {
                "product": env.get("basis"),
                "n_products": env.get("n_products"),
                "frame_idx": env.get("frame_idx"),
                "overridden_spec": _old or None,
            }
            filled += 1
            if log and _old:
                log.append("[cad·产品尺寸] 产品行规格按三视图纠正：%s → %s"
                           % (_old, env["spec"]))
        r["_is_product_row"] = True
        # ★ 2026-11-23（用户实报「产品数量 0」/「产品应该叫圆弧切角边柜」）：
        #   产品是总装件：数量不可能为 0，统一兜底 1（原始 qty=null/0 是「待核对」占位）；
        #   名称还是图号时，用标题栏/图面提取的产品名替换，图号保留在 part_no/drawing_no。
        _q0 = r.get("qty")
        try:
            _q0f = float(_q0)
        except (TypeError, ValueError):
            _q0f = 0
        if _q0f <= 0:
            r["qty"] = 1
            r["qty_source"] = "product_default_one"
            if log:
                log.append("[cad·产品数量] %s 数量缺失/为 0 → 产品兜底 1"
                           % (str(r.get("name") or r.get("part_no") or "")))
        _nm0 = str(r.get("name") or "").strip()
        _no0 = str(r.get("part_no") or "").strip()
        _pn0 = str(product_name or "").strip()
        if (_pn0 and re.search(r"[\u4e00-\u9fff]", _pn0)
                and (not _nm0 or _nm0 == _no0)):
            r["_name_before"] = _nm0
            r["name"] = _pn0
            if log:
                log.append("[cad·产品名] 产品行名称由图号改为图面名称：%s → %s"
                           % (_nm0 or "空", _pn0))
        # ★ 2026-11-25（用户口径「工序只能从规则出来」）：
        #   产品工序不再在这里归一并硬塞「入库」——统一由末尾 apply_rule_fields
        #   按 craft_rules 的 all_product_type / 具体类型规则落值；没命中就留空。
        # ★ 2026-11-20：产品行 = 本厂总装件，一律自制。
        #   实测「餐边柜」产品行被「无图号=外购」/名称规则判成外购，
        #   界面显示为采购成品，产品级节点不该是买回来的。
        if str(r.get("make_type") or "").strip() != "自制":
            r["make_type_before"] = r.get("make_type")
            r["make_type"] = "自制"
            r["make_type_detail"] = r.get("make_type_detail") or "产品总装"
            r["_make_reason"] = "产品总装行（本厂自制）"
            if log:
                log.append("[cad·产品尺寸] 产品行制造类型改为自制：%s（原 %s）"
                           % (r.get("name") or "", r.get("make_type_before") or "空"))
        # ★ 2026-11-20：产品行必须是根 —— 清掉任何 parent/source 指向子部件（下柜/上柜）的值。
        #   实测 _cad_infer_hierarchy 按图号前缀把产品行挂到了「下柜」下面，界面成了
        #   总装图 → 下柜 → 餐边柜，产品行也就落不到三视图规格。
        if str(r.get("parent") or "").strip() or str(r.get("source") or "").strip():
            r["_parent_overridden"] = r.get("parent")
            r["parent"] = ""
            if "source" in r:
                r["source"] = ""
            if log:
                log.append("[cad·产品尺寸] 产品行提升为根：%s（原 parent=%s）"
                           % (r.get("name") or "", r.pop("_parent_overridden", "") or ""))
        chosen.append(r)

    # 柜体装配行：有同名 assembly 就补 spec；没有就补一条虚拟装配行。
    body_names = set()
    for p in parts:
        _par = str(p.get("parent") or "").strip()
        if _par and any(k in _par for k in ("柜体", "柜身", "主柜", "地柜", "吊柜")):
            body_names.add(_par)
    asm_by_name = {str(a.get("name") or "").strip(): a for a in (assemblies or [])}
    if len(chosen) == 1 and len(body_names) == 1:
        body = next(iter(body_names))
        env = _pick_env(chosen[0])
        if env and env.get("spec") and env.get("projection_ok"):
            a = asm_by_name.get(body)
            if a is not None:
                if not str(a.get("spec") or "").strip():
                    a["spec"] = env["spec"]
                    a["spec_source"] = "product_three_view"
                    a["_is_product_body"] = True
                    filled += 1
            elif isinstance(assemblies, list):
                assemblies.append({
                    "name": body, "part_no": body,
                    "parent": str(chosen[0].get("name") or "").strip(),
                    "qty": 1, "make_type": "自制", "material": "",
                    "spec": env["spec"], "unit": "件", "usage_unit": "件",
                    "level": 2, "node_type": "A",
                    "product_prefix": chosen[0].get("product_prefix") or "",
                    "spec_source": "product_three_view",
                    "_is_product_body": True,
                    "_synthetic_body": True,
                    "detail": "由三视图产品尺寸补的柜体结构节点（W×D×H 来自标注+坐标）",
                })
                filled += 1
    if log and filled:
        log.append("[cad·产品尺寸] 产品/柜体行落 W×D×H %d 条（三视图标注+坐标）" % filled)
    return filled


def _assign_product_specs(parts, l2, log=None, product_tree=None, assemblies=None,
                          product_name=""):
    """产品尺寸 → 板件规格：唯一补 spec 的入口（2026-11-19）。

    规则：
      1. 产品尺寸只来自 backend.cad_product_dims（标注值 + CAD 坐标）；
      2. **先产品**：design_text 行先按 frame_idx + x 区间归到某个柜体；
      3. **再板件**：每个柜体调 assign_specs_by_role，按角色从三视图取封闭边；
      4. 图上已明写 spec 的行不动；产品三视图缺项的，规格留空并保留「尺寸未关联」。
    不再有「按柜型默认高/深」「跨视图拼分量」的兜底。
    """
    products = (l2 or {}).get("product_dims") or []
    if not products or not parts:
        return parts
    try:
        from backend.cad_design_bom import (assign_specs_by_role,
                                            merge_cross_view_duplicates)
        from backend.cad_product_dims import ProductIndex, dims_by_view, series_of
        from business_logic.biz_cad_bom_quality import quality_meta
    except Exception as exc:                                   # noqa: BLE001
        if log:
            log.append("[cad·产品尺寸] 依赖导入失败（保持缺口）：%s: %s"
                       % (type(exc).__name__, str(exc)[:80]))
        return parts

    rows = [p for p in parts
            if isinstance(p, dict) and p.get("_src") == "design_text"]
    # 一行只能归一个产品：同图框里地柜/吊柜两排 x 区间会重叠，
    # 归属规则（x 在柜宽段内优先、柜体最窄优先）统一由 ProductIndex 提供。
    idx = ProductIndex(products)
    groups = {}
    for r in rows:
        if str(r.get("spec") or "").strip():
            continue
        x = None
        try:
            x = float(((quality_meta(r).get("raw") or {}).get("pos") or [None])[0])
        except (TypeError, ValueError, IndexError):
            x = None
        prod = idx.match_row(r.get("frame_idx"), x, series_of(r.get("view")))
        if prod is None:
            continue
        groups.setdefault(id(prod), (prod, []))[1].append(r)

    filled = 0
    for prod, group in groups.values():
        dv = dims_by_view(prod)
        if not (dv.get("front") or dv.get("plan")):
            continue
        n = assign_specs_by_role(group, dv)
        if n:
            filled += n
            for r in group:
                if r.get("spec_source") == "derived":
                    r["dim_evidence"]["product"] = {
                        "frame_idx": prod.get("frame_idx"),
                        "series": prod.get("series"),
                        "x0": prod.get("x0"), "x1": prod.get("x1"),
                        "basis": prod.get("basis"),
                    }
    if log and filled:
        log.append("[cad·产品尺寸] 标注行按「产品→板件」补规格 %d 行"
                   "（来源标注值+CAD坐标，缺项不猜）" % filled)
    # ★ 2026-11-20：规格补齐后做跨视图同件去重（数量取 max，避免三视图重复计量）。
    #   只处理 _src=design_text 的行，明细表/其他来源原样保留。
    n_merged = merge_cross_view_duplicates(parts, scope="design_text")
    if log and n_merged:
        log.append("[cad·产品尺寸] 跨视图同件去重 %d 行（同柜体+同角色+同规格，数量取 max）"
                   % n_merged)
    # ★ 2026-11-20：产品总装行 / 柜体装配行落 W×D×H（餐边柜、柜体不能只有“—”）
    _assign_product_root_specs(parts, assemblies, products, product_tree,
                               product_name=product_name, log=log)
    # ★ 2026-11-23（用户口径「其实柜体就是产品，取消这个隐式新增的柜体」）：
    #   `_assign_product_root_specs` 会把部件 parent 的「柜体」补成装配行/透产品尺寸。
    #   产品行已存在时，柜体只是产品本体，不是下一级部件：删装配、板件改挂产品直属。
    try:
        from common.bom_identity import fold_product_body as _fold_body
        _fold_body(parts, assemblies, log=log)
    except Exception as _fbe:                                # noqa: BLE001
        if log:
            log.append("[cad·结构] 柜体折叠产品跳过（%s: %s）"
                       % (type(_fbe).__name__, str(_fbe)[:80]))
    return parts


def _apply_design_bom_rows(parts, l2, ptree=None, log=None):
    """设计标注候选行 → parts（方法层 A/B 的落地点）。

    ## 为什么需要这一步

    亚振这类**设计施工图**没有明细表：`TABLE/ACAD_TABLE=0`、带属性 INSERT=0，
    表格路径（cad_text.extract_text_bom）必然产出 0 行，BOM 召回率 0%。
    `cad_design_bom` 从散落标注里认出了 33 行候选（21 部件 + 12 五金），
    但如果不接进 parts，这些行就白算了。

    ## 只在料单确实为空时注入

    判据 = parts 里「有名称且数量非空」的行 < 3。**有真明细表的图绝不注入** ——
    标注猜出来的行混进真料单，比不补更糟。这条口径来自用户：
    「判据错误导致的假改善比不改善更糟」。

    ## 不臆造数量

    图纸没写数量的行 `qty` 保持 None，**不默认成 1**。下游算价时会走缺口流程
    提示人工补，而不是悄悄按 1 件算出一个假金额。
    """
    rows = (l2 or {}).get("design_bom_rows") or []
    # ⚠ 入参 parts 可能是 None（上游异常路径），绝不能原样 return None ——
    #   下游 `parts = _apply_design_bom_rows(...)` 拿到 None 后遍历即崩。
    _base = list(parts or [])
    if not rows:
        return _base
    # ★ 2026-11-20（实解析事故防线）：AI 超时返回 0 行时，cad_design_bom 会把
    #   同一张图里散落的「层板/背板/侧板/柜体/门板/抽屉/滑轨/拉手/螺丝/预埋件」
    #   汇成 30 条无规格、无材质、无数量的通用词。这不是料单，落库就是垃圾数据
    #   （实测 17:22 那次覆盖了 48 行正确餐边柜 BOM）。这类候选行一律不注入。
    _generic_names = {"层板", "背板", "侧板", "柜体", "门板", "抽屉", "滑轨",
                      "拉手", "螺丝", "预埋件", "底板", "顶板"}
    _generic = [r for r in rows if isinstance(r, dict)
                and str(r.get("name") or "").strip() in _generic_names
                and not str(r.get("spec") or "").strip()
                and not str(r.get("material") or "").strip()
                and r.get("qty") is None]
    if len(_generic) >= 20 and len(_generic) >= len(rows) * 0.8:
        if log is not None:
            log.append("[cad] ⚠ 设计标注候选 %d 行中 %d 行是无规格/无材质/无数量的"
                       "通用词（AI 未产出真实构件），按垃圾行跳过，不注入 BOM"
                       % (len(rows), len(_generic)))
        return _base
    # 同名标注汇总/几何占位不是料单。用有原文与视图的逐条标注替代，防止
    # “11行板件汇总”挡住62条具体标注（含五金），也不让汇总与明细双计。
    _candidate_src = {"board_label", "contour", "geo_candidate", "shape", "design_text"}
    if _base and all(p.get("_src") in _candidate_src for p in _base if isinstance(p, dict)):
        _base = [p for p in _base if p.get("_src") == "design_text"]
    _valid = 0
    for p in _base:
        if not isinstance(p, dict):
            continue
        # ★ 2026-11-28：AI 回填过的图面标注行已经补齐规格/材质/数量，
        #   不能再按“候选行”排除，否则 4 行实证会被判成料单为空，
        #   又注入 4 行无数量 design_text，形成同名双行（275G11C18 实测）。
        _ai_backed_label = (str(p.get("_src") or "") in ("board_label", "design_text")
                            and bool(p.get("ai_filled")))
        if ((p.get("_src") not in _candidate_src) or _ai_backed_label) \
                and str(p.get("name") or "").strip() and p.get("qty") is not None:
            _valid += 1
    if _valid >= 3:
        return _base                      # 已有可用料单，不掺候选行
    _root = ""
    try:
        _roots = (ptree or {}).get("roots") or []
        if _roots:
            if len(_roots) == 1:
                _root = str(_roots[0].get("name") or _roots[0].get("drawing_no") or "").strip()
    except Exception:                                        # noqa: BLE001
        _root = ""
    out = list(_base)
    from backend.cad_design_bom import annotation_key

    def observation_key(row):
        return ("candidate", row["candidate_id"]) if row.get("candidate_id") else annotation_key(row)

    _seen = set()
    for p in out:
        if isinstance(p, dict):
            _seen.add(observation_key(p))
    _n = 0
    for r in rows:
        nm = str(r.get("name") or "").strip()
        if not nm:
            continue
        # 沿用上游标注身份；落地时不能再按名称/原文合并不同位置的板件。
        _key = observation_key(r)
        if _key in _seen:
            continue
        _pend = "；".join([str(x) for x in (r.get("_pending") or []) if x])
        _cat = str(r.get("category") or "").strip()
        # 五金/外购行必须落「外购」：客供拉篮被标成自制 → 不进采购清单、
        # 还会被拆原材料（外购件不拆料，判错方向就多出一批虚假板材用量）。
        # ★ 2026-11-21（用户实报「圆木棒堵孔件被判自制」）：旧判据只看 category
        #   前缀，图面做法说明派生的标准件（堵孔件/木栓/圆木棒…）category="其他"
        #   → 一律落自制。改为「词表驱动」：外购词典（cad_hardware_rules，含 DB
        #   覆盖词）认得出的名字一律外购，新增标准件只补词典、不再按单名写分支。
        #   结构件有护栏（门板/抽面/侧板…），不会被外购词典抢占。
        from backend.cad_hardware_rules import is_purchased_by_name as _is_purchased
        _is_hw = (_cat.startswith("五金") or _cat.startswith("外购")
                  or _is_purchased(nm))
        _row = {
            "name": nm,
            "spec": r.get("spec") or "",
            "qty": r.get("qty"),                     # None 就是 None，不默认 1
            "material": r.get("material") or "",
            # ★ 2026-11-17 修（旧实现无条件写 "自制"）：客供五金（碗碟篮/调味拉篮）
            #   被当成自制件 → 不进采购、被拆原材料、按工序报工。分类由 category 决定。
            "category": _cat,
            "make_type": "外购" if _is_hw else "自制",
            "product": _root,
            "view": str(r.get("view") or ""),
            "remark": str(r.get("remark") or ""),
            "geo_src": "design_text",                # 标来源，下游可筛
            "_src": "design_text",
        }
        # ⚠ 只用 part_schema 登记过的键（spec_note / qty_pending / qty_unmarked 在
        #   ASSOCIATION_KEYS 里）。自造 note 这类键不会被归一化，也落不进 extra_json
        #   的真语义位 —— 写了等于丢。
        if _pend:
            _row["spec_note"] = _pend[:120]
        if r.get("qty") is None:
            _row["qty_pending"] = True               # 数量待人工确认
            _row["qty_unmarked"] = True              # 图纸本身没标数量
        from business_logic.biz_cad_bom_quality import capture_source
        capture_source(_row, r)
        # 坐标只用于来源归框，不用于推算尺寸/数量。重叠框取最小包含框。
        from backend.cad_ai import _frame_idx_min_of
        _fi = _frame_idx_min_of(r.get("pos"), (l2 or {}).get("frames") or [])
        if _fi is not None:
            _row["frame_idx"] = _fi
        out.append(_row)
        _seen.add(_key)
        _n += 1
    if log and _n:
        log.append("[cad·设计标注] 料单为空（有效行 %d < 3）→ 注入标注候选 %d 行"
                   "（数量未标注的保持空，不按 1 件算；来源标 design_text）" % (_valid, _n))
    return out


def _apply_design_notes(parts, l2, ptree, log=None):
    """设计说明栏文字补强 → 把 MTEXT 里明写的材质/颜色/门板造型填进 parts。

    做法：
    - 材质键（"材质"/"柜体材质"）→ 该产品所有 parts.material 补这个值
      （parts 里没填或是"木材/金属"等通用兜底词才替换；AI/VLM 已经有明确值不覆盖）。
    - "颜色"键若含饰面工艺（混油/吸塑/油漆/烤漆）→ 门板类 parts.material = "颜色+材质"
    - "门板造型"键 → 门板类 parts.name 补这个词（亚特兰特门板 / 8308 门板）
    """
    if not parts or not ptree:
        return parts
    _notes = _parse_design_note_texts(l2, ptree)
    if not _notes:
        return parts
    _door_name_re = re.compile(r"(门扇|门板|柜门板|面板)")
    _filled, _touched = 0, 0
    for p in parts:
        _prod = str(p.get("product") or p.get("product_prefix") or "").strip()
        _n = _notes.get(_prod)
        if not _n:
            continue
        _touched += 1
        _is_door = bool(_door_name_re.search(str(p.get("name") or "")))
        _changed = False
        # 1) 材质/颜色/造型/工艺 各归各字段
        _cur_mat = str(p.get("material") or "").strip()
        if not _cur_mat:
            _base_mat = re.sub(r"\s+", " ", str(_n.get("材质") or "")).strip()
            _color = re.sub(r"\s+", " ", str(_n.get("颜色") or "")).strip()
            _model = re.sub(r"\s+", " ", str(_n.get("门板造型") or _n.get("门板型号") or "")).strip()
            _proc = re.sub(r"\s+", " ", str(_n.get("工艺") or "")).strip()
            # 颜色栏常自带工艺（"象牙白混油"）→ 摘出来，剩下的才是色号。
            # decl=True：混油/清油/开放漆 只在**附属字段**里当工艺摘，
            # 材质列本身仍按 2026-10-26 门单口径保留饰面真值。
            _color, _cproc = _strip_surface_word(_color, decl=True)
            if _cproc:
                _proc = _proc or _cproc
            if _is_door and _model:
                # ★ 2026-10-31（用户口径「这几步应该在解析层就提取处理了」）：
                #   旧写法把「造型·颜色·材质」拼成一整串塞进 material，当计价键用
                #   → 库里长键自动建档、price=0（材料费静默 0）、还会撞爆
                #   material_master.material_code NVARCHAR(32)（MSSQL 2628）。
                #   现在材质列只放**基材**，造型/色号/工艺各写各的字段。
                if _base_mat:
                    p["material"] = _base_mat
                    _changed = True
                    _filled += 1
                _set_once(p, "model", _model)
                _set_once(p, "color", _color)
                _set_once(p, "surface", _proc)
            elif str(_n.get("柜体") or "").strip():
                # 柜体件（侧板/顶板/背板/开放柜*）走「柜体」材质，不是门板的颜色+基材
                _cab = re.split(r"[（(]", str(_n.get("柜体")))[0].strip()
                if _cab:
                    p["material"] = _cab; _changed = True; _filled += 1
            elif _base_mat:
                p["material"] = _base_mat
                _changed = True
                _filled += 1
                _set_once(p, "color", _color)
                _set_once(p, "surface", _proc or
                          (_color if _COLOR_HINT_RE.search(_color) else ""))
            else:
                # 图面只写了颜色和工艺、没写基材（混油吸塑门单常见）：
                # 材质留空 → 由「末级自制部件下挂材质」按板厚挑真板材，
                # 不再拿「颜色+工艺」当材质挂一条查不到价的假物料。
                _set_once(p, "color", _color)
                _set_once(p, "surface", _proc)
        # 2) 门板名补造型（cad_recognize 几何推断出来的叫"门扇"，设计说明写的叫"亚特兰特门板"）
        if _is_door and not p.get("make_type"):
            p["make_type"] = "自制"; _changed = True
        # 明细表直读的部件名已带规格区分（门板-1416×474），改名会把多行塌成一行 → 不改
        if _is_door and _n.get("门板造型") and p.get("geo_src") != "detail_text":
            _cur = str(p.get("name") or "")
            _model = _n.get("门板造型")
            # 只接受**短造型名**（亚特兰特/8308）：整句声明即便漏到这里也不许进部件名
            if _model and len(_model) <= 12 and _model not in _cur \
                    and not re.search(r"[:：，,·、]", _model):
                p["name"] = _model + "门板"; _changed = True
        if _changed:
            pass  # 循环尾部不做计数，_filled 已计
    if log and (_filled or _touched):
        log.append("[cad·设计说明] ★ MTEXT 文字补强：%d 个产品有设计说明栏，"
                   "触达 %d 个 parts（新增/替换 material %d / 补门板名）"
                   % (len(_notes), _touched, _filled))
    return parts


def _count_rows(parts):
    """部件数统一口径（委托 business_logic.biz_pdf_pipeline._count_rows，单一事实来源）。

    不在此复刻实现：biz_pdf_pipeline._count_rows 是 S22/S29/S30 三处一致的唯一真源，
    本模块通过**懒加载**委托它（遵循本项目跨模块依赖一律懒加载的约定，避免循环导入），
    彻底消除两份实现的语义漂移风险（2026-11-09 优化：删除本地复刻，改委托）。
    """
    from business_logic.biz_pdf_pipeline import _count_rows as _cr
    return _cr(parts)


def _tag_parts_by_frame(parts, tb_meta, log=None, assemblies=None):
    """给每行部件打「产品归属」（product_prefix = 该框图号 + product_name）。

    ★ 2026-11-16（亚振无锡项目图纸实测）：板件标注直读 / 图框几何 / AI 补全这三条路径
      产出的部件**不带任何产品字段**，下游 build_tree 只认 product_prefix / product，
      于是整批部件全落进 `__NOPREFIX__` → 14 张图纸在前端显示成「1 个产品」，
      而参考 BOM 是 4 个产品（A/B/C/D 面）。
      修法：tb_meta.multi_products 已经是「1 图框 = 1 张图纸 = 图号 + 名称」，
      按部件自己的 frame_idx（或 _frames 列表）反查图框 bbox → 直接抄图号/名称。

    ★ 2026-11-16 二次修（逐帧 VLM 路径实测）：逐帧 VLM 产出的 product 是**模型自报的
      图名**（「厨房A立面图」/「602#厨房橱柜」），`_cad_vlm_per_frame` 又给它们编成
      `未编号 / 未编号-2 … 未编号-14` 一共 14 个占位前缀 → 前端仍出现「14 个产品」。
      所以这里把「未编号-N / 未命名 / 产品N」这类**占位前缀**也视为空归属，
      用图框真实图号覆盖（真实图号只来自标题栏，不来自模型）。
      已有真实图号（01A立面 …）的行不动，绝不覆盖多产品明细路径的归属。
    """
    frames = (tb_meta or {}).get("frames") or []
    mps = (tb_meta or {}).get("multi_products") or []
    if not frames or not mps:
        return 0
    key_of = {}
    for p in mps:
        fr = p.get("frame") or {}
        d = str(p.get("drawing_no") or "").strip()
        if not fr or not d:
            continue
        try:
            k = (round(float(fr.get("x0", 0)), 1), round(float(fr.get("y0", 0)), 1))
        except Exception:                                  # noqa: BLE001
            continue
        key_of[k] = (d, str(p.get("name") or "").strip())

    def _is_placeholder(s):
        """空 / 模型自报的占位前缀 → 视为没有归属（判据与图号统一同一套）。"""
        from business_logic.biz_erp_types import is_placeholder_drawing_no as _iph
        return _iph(s)

    # ★ 2026-11-16 三次修（逐帧 VLM 的行**不带 frame_idx**，只在 product_prefix 上写了
    #   模型自报的产品名占位「未编号-N」）：tb_meta["frame_products"] 由 _cad_vlm_per_frame
    #   产出，每条带 product_prefix + frame bbox。用它把「占位前缀 → 图框 bbox」建起来，
    #   再与 multi_products 的 bbox 对齐，就能把 178 行 AI 部件全部落到真实图号上。
    pf_key = {}
    for m in ((tb_meta or {}).get("frame_products") or []):
        pf = str(m.get("product_prefix") or "").strip()
        fr = m.get("frame") or {}
        if not pf or not fr:
            continue
        try:
            pf_key[pf] = (round(float(fr.get("x0", 0)), 1),
                          round(float(fr.get("y0", 0)), 1))
        except Exception:                                # noqa: BLE001
            continue

    tagged = 0
    for p in list(parts or []) + list(assemblies or []):
        cur = str(p.get("product_prefix") or p.get("product") or "").strip()
        if not _is_placeholder(cur):
            # 已有真实图号、但节点名还是占位（早一轮打标只改了 prefix）→ 把名字对齐
            if _is_placeholder(p.get("name")):
                p["name"] = str(p.get("product_name") or "").strip() or cur
            continue
        idxs = []
        if p.get("frame_idx") is not None:
            idxs.append(p.get("frame_idx"))
        for i in (p.get("_frames") or []):
            if i not in idxs:
                idxs.append(i)
        cand_keys = []
        for i in idxs:
            try:
                fr = frames[int(i)]
                cand_keys.append((round(float(fr.get("x0", 0)), 1),
                                  round(float(fr.get("y0", 0)), 1)))
            except Exception:                              # noqa: BLE001
                continue
        if cur in pf_key:                                  # 无 frame_idx → 按占位前缀反查
            cand_keys.append(pf_key[cur])
        for k in cand_keys:
            got = key_of.get(k)
            if got:
                # 部件节点名也被编成占位（实测 asm 里有 name="未编号-4"）→ 一并换成真实产品名
                if _is_placeholder(p.get("name")):
                    p["name"] = got[1] or got[0]
                p["product_prefix"] = got[0]
                p["product"] = got[0]
                p["product_name"] = got[1]
                # 行自带 drawing_no 仍是占位 → 同步成真实图号，下游不再二次判占位
                if _is_placeholder(p.get("drawing_no")):
                    p["drawing_no"] = got[0]
                    p["drawing_no_generated"] = False
                tagged += 1
                break
    if tagged and log is not None:
        log.append("[cad] 部件按图框归属产品 %d 行（product_prefix=图框图号，"
                   "build_tree 才能按产品分组）" % tagged)
    return tagged


def _dedup_parts_in_product(parts, log=None):
    """同产品同父阶重复视图去重；完整判据及冲突留证见质量模块。"""
    from business_logic.biz_cad_bom_quality import deduplicate_ai_parts
    return deduplicate_ai_parts(parts, log)


def cad_recognize(path, use_ai=None, image_path=None,
                  cancel_event=None, frame_indices=None, zone_indices=None,
                  progress_cb=None, pre_analysis=None):
    """DWG / DXF 模式识别主入口 → (parts, assemblies, log, tb_meta) 四元组。

    2026-10-10 起返回 4 元组：第 4 项 tb_meta 为标题栏元数据（图号/名称/材料/比例/
    版本/工艺路线/表面处理），供 _cad_product_identity 取最高优先级产品身份、并供
    _cad_apply_mingxi_rules 取成品图号推导前缀。

    use_ai=None 时自动判断：配了 base_url + model 才调语义层，否则纯矢量解析。
    ★ 2026-10-31：全部取数路径都读不出部件时，先按图面几何登记「待确认构件」候选行；
    配了 VLM 时再让模型按图面证据回填这些行的名称/材质/规格/数量（形状只当行锚点，
    不作为身份依据），回填成功的行进入「AI 待确认」人工确认闭环；
    连显著封闭轮廓都没有才返回空 parts（调用方按 0 部件处理）。
    zone_indices 前台勾选的大分区下标（detect_zones）；None 或空 = 不按分区筛选。
    pre_analysis ①图纸检查阶段已算好的矢量/几何结果（backend.cad_precheck）；
                 给了就直接复用；没给时先 take ①的缓存，仍未命中才由 precheck 补算
                 一次（不再在②里另走 CAD图层解析_analyze 分支）。
    progress_cb(pct, stage) 阶段进度回调，透传给三层解析与后续规则处理。
    """
    # ★ 2026-10-16：进度契约改为「阶段区间 + 单调守卫」算法，根治百分比倒退。
    #   旧做法：每个调用点手填魔数（72/70/69/80/74/79），增删步骤极易写错 → 进度条倒退
    #   （70→69、80→74）。新做法：每个阶段拥有绝对百分比区间 [start,end]（见下表），
    #   调用点只报 stage + 阶段内进度 frac∈[0,1]，百分比 = start + frac*(end-start)；
    #   再加「单调守卫」：实际下发值 = max(本次, 历史最大)，保证全局非递减——
    #   任一步骤区间设计错误或临时乱序都被兜住，永远不会倒退。
    #   FreeCAD 是 OCCT 阻塞调用，自身不回报子进度（算法上无 fractional 信号），
    #   故只在进入时打区间起点（≤20s 窗口有「测量中」动效），区间终点由后续阶段自然推进。
    _CAD_STAGE_BANDS = {
        "normalize":    (70, 72),   # 三层解析结果归一化部件
        "freecad":      (72, 76),   # 2026-10-31 起不再发射（量测调用已停；区间保留以便回滚）
        "requirements": (76, 78),   # 图纸要求（技术/工艺）确定性抽取
        "ai":           (78, 90),   # AI 语义层（按需出图→调用模型→完成，含模型等待）
        "fuse_done":    (90, 93),   # 矢量/AI 融合完成
        "rules":        (93, 97),   # 明细规则与材质归组
        # ★ 2026-10-31：矢量 PDF 专用链路（与上面 DWG 阶段互斥，不会同时出现）
        "pdf_facts":    (70, 88),   # 标题栏/剖面表/图注/尺寸识别（OCR + 矢量）
        "pdf_build":    (88, 90),   # 结构规则建 BOM（榀数/跨数推算 + 待核数量）
        "pdf_ai":       (90, 95),   # AI 读图复核（只补缺/校验，含模型等待）
        "pdf_done":     (95, 97),   # BOM 完成
    }
    _CAD_STAGE_TEXT = {
        "normalize":    "cad · 三层解析完成，正在归一化部件",
        "freecad":      "③ 几何副驾驶 · FreeCAD 确定性量测中",
        "requirements": "③ 图纸要求（技术/工艺）抽取中",
        "ai":          "③ AI + 轮廓一次分析",
        "fuse_done":    "cad · 矢量/AI 融合完成",
        "rules":        "cad · 明细规则与材质归组完成",
        "pdf_facts":    "pdf · 标题栏/剖面表/图注/尺寸识别中",
        "pdf_build":    "pdf · 结构规则建 BOM",
        "pdf_ai":       "③ AI 读图复核 BOM（只补缺/校验）",
        "pdf_done":     "pdf · BOM 完成",
    }
    _pg_last = [0]

    def _pg(stage, frac=0.0, extra=""):
        """阶段化进度回报：stage=阶段名，frac=阶段内进度[0,1]，extra=附加文案。"""
        if not progress_cb:
            return
        _s, _e = _CAD_STAGE_BANDS[stage]
        _f = max(0.0, min(1.0, float(frac)))
        _pct = int(round(_s + (_e - _s) * _f))
        if _pct < _pg_last[0]:                      # 单调守卫：绝不倒退
            _pct = _pg_last[0]
        _pg_last[0] = _pct
        _txt = _CAD_STAGE_TEXT.get(stage, stage)
        if extra:
            _txt = _txt + " · " + str(extra)
        try:
            progress_cb(_pct, _txt)
        except Exception:                           # noqa: BLE001
            pass

    log = []
    _t0 = time.time()          # ★ 2026-10-16：整轮 cad_recognize 计时（提速攻坚用）
    # ★ 2026-10-29 性能优化：cad_recognize 主函数里 _engine() 被调 20+ 次
    #   循环/嵌套路径里尤其密集 → 入口缓存一份
    _m = _engine()
    alias = _m.CONFIG.get("material_alias", {})
    cfg = _m.CONFIG.get("vlm", {}) or {}
    # ★ 2026-10-29 性能优化：parse_key_of(path) 在主函数里被调 3 次（L1019/L1132/L1811）
    #   → 入口缓存一次，所有闭包/子调用复用
    _key = _m.parse_key_of(path)
    if use_ai is None:
        use_ai = bool(cfg.get("base_url") and cfg.get("model"))
    # ===== ★ 2026-10-31：矢量 PDF 走「PDF 专用链路」（与 DWG 三层解析同构）=====
    #   背景（用户口径「参考 dwg 解析逻辑，让程序代码自己识别 PDF 的 BOM 结构」）：
    #   PDF 不是 DWG/DXF，下面的 DXF 解析对它无意义；而通用 VLM 直接看图猜 BOM，
    #   规格/数量全靠运气。这里改成与 DWG 同一套路：
    #     ① 图面事实（标题栏/剖面规格表/图注/尺寸 —— OCR + 矢量，确定性）
    #     ② 结构规则建 BOM（榀数/跨数推算，图纸没明细表 → 数量一律待核对）
    #     ③ VLM 只读图复核/补缺（材质为 * 绝不猜）
    #   输出 (parts, None, log, tb_meta) 与 DWG 完全同构 → 下游规则/落库/建树零改动。
    if os.path.splitext(str(path or ""))[1].lower() == ".pdf":
        log.append("[cad] 输入是 PDF → 走 PDF 矢量链路（标题栏/剖面表/图注 → 结构 BOM）")
        if frame_indices or zone_indices:
            log.append("[cad] 单张 PDF 不支持按图框/分区筛选 → 已忽略这两个参数")
        try:
            from backend.pdf_bom_build import recognize_pdf_bom
            from backend.pdf_vector_facts import PdfFactsUnavailable
        except Exception as _ie:                                # noqa: BLE001
            log.append("[cad] PDF 链路模块加载失败（%s: %s）→ 0 部件；"
                       "请改用 vlm 模式解析 PDF"
                       % (type(_ie).__name__, str(_ie)[:120]))
            return [], None, log, {"_pdf_vector": True}
        try:
            _pdf_parts, _pdf_asms, _pdf_log, _pdf_meta = recognize_pdf_bom(
                path, use_ai=use_ai, cfg=cfg, cancel_event=cancel_event,
                progress_cb=lambda _st, _fr=0.0: _pg(_st, _fr),   # 阶段文案已含动作，不叠后缀
                log=log)
        except InterruptedError:
            raise
        except PdfFactsUnavailable as _pe:
            log.append("[cad] PDF 矢量解析不可用（%s）→ 0 部件；"
                       "请改用 vlm 模式解析这张 PDF" % str(_pe)[:160])
            return [], None, log, {"_pdf_vector": True}
        _pg("pdf_done", 1.0)
        log.append("[cad] PDF 链路完成：%d 个部件（用时 %.1fs）"
                   % (len(_pdf_parts or []), time.time() - _t0))
        return _pdf_parts, (_pdf_asms or None), log, (_pdf_meta or {})
    # ★ 2026-10-16：几何副驾驶（FreeCAD 确定性量测）已移出此处，统一在融合步
    #   「AI + 轮廓一次分析」段调用（与 AI 语义层、矢量轮廓同批），不再单列一步。
    # ★ 2026-10-12：移除「生成图纸预览图」步骤（用户要求）。cad 模式主路径是矢量解析，
    #   预览图只用于人工对照 / 当 AI 参考图，去掉后不影响任何解析与 BOM 结果；
    #   image_path 若由外部显式传入仍照常透传给语义层，否则保持 None。
    _t_an = time.time()
    _pre = pre_analysis
    if _pre is None:
        try:
            from backend import cad_precheck as _pc
            _pre = _pc.take(path, frame_indices, zone_indices)
            # 大图检查快路只算了「纸张 + 原始矢量」，没有 layer2/产品树；
            # 语义解析必须重新跑完整 analyze，不能拿它当解析结果。
            if _pre is not None and _pre.get("_check_only"):
                _pre = None
            if _pre is None:
                # ②里不再另起一条 CAD图层解析_analyze 分支：①没算过才补算一次，
                # 补算仍走同一个 precheck（纯矢量/几何，不调 AI），算完即缓存。
                _pre = _pc.prepare(path, frame_indices, zone_indices)
        except Exception as _pce:                                # noqa: BLE001
            log.append("[cad] 检查阶段预解析读取/补算跳过（%s: %s）"
                       % (type(_pce).__name__, str(_pce)[:100]))
    if _pre is None:
        log.append("[cad] ①图纸检查未产出矢量/几何结果，且本次无法补算 → 不兜底，结果为 0 部件")
        return [], None, log, {}
    res = _pre
    _pf = res.get("frames") or res.get("view_frames") or []
    log.append("[cad] 复用图纸检查阶段的矢量/几何结果（%d 框 / %d 轮廓，"
               "不重复读 CAD、不重复检测图框）"
               % (len(_pf),
                  int((res.get("layer2") or {}).get("contour_count") or 0)))
    print("[cad·计时] 复用检查阶段矢量/几何结果，跳过 analyze（累计 %.1fs）"
          % (time.time() - _t0))
    _t_an = time.time() - _t0
    try:
        _raw_k = res.get("raw") or {}
        _l2k = res.get("layer2") or {}
        _rl.event("cad.analyze", duration_s=time.time() - _t_an,
                  ins={"path": os.path.basename(str(path)),
                       "file_bytes": os.path.getsize(path) if os.path.exists(str(path)) else None},
                  outs={"entities": _raw_k.get("entity_total"),
                        "contours": _l2k.get("contour_count"),
                        "closed_contours": _l2k.get("closed_count"),
                        "texts": len(_raw_k.get("texts") or []),
                        "dims": len(_raw_k.get("dims") or []),
                        "frames": len((res.get("frames") or []) if isinstance(res, dict) else [])},
                  extra={"layer1_reader": res.get("layer1_reader")})
    except Exception:                                     # noqa: BLE001
        pass
    _cx.check_cancelled()                                   # 2026-10-21
    l2 = res.get("layer2") or {}
    tb_meta = res.get("titleblock_meta") or {}
    # ★ 2026-11-30（BTT1174 全量重解析复现）：预解析结果可能来自旧缓存/旧口径，
    #   `titleblock_meta` 为空但 `raw.texts` 里「TT床 / BTT1174 / 組立尺寸」全在。
    #   标题栏是产品身份与规格的唯一权威，缺了就在这里按原始文字重算一次 ——
    #   不能等下游 _apply_overall_dims 因为拿不到 pname/pcode 而静默不建根。
    if not (tb_meta.get("drawing_no") and tb_meta.get("spec")):
        try:
            from backend.cad_text import extract_titleblock as _ext_tb
            _tb_raw = _ext_tb(res.get("raw") or {})
            if _tb_raw:
                tb_meta = dict(tb_meta or {})
                for _tk, _tv in _tb_raw.items():
                    if _tv not in (None, "", [], {}) and not tb_meta.get(_tk):
                        tb_meta[_tk] = _tv
                if not tb_meta.get("root_code") and tb_meta.get("drawing_no"):
                    tb_meta["root_code"] = tb_meta["drawing_no"]
                if not tb_meta.get("root_name") and tb_meta.get("name"):
                    tb_meta["root_name"] = tb_meta["name"]
                log.append("[cad·标题栏] 预解析缺标题栏 → 按原始文字回填：%s / %s / %s"
                           % (tb_meta.get("drawing_no") or "空",
                              tb_meta.get("name") or "空",
                              tb_meta.get("spec") or "空"))
        except Exception as _tbe:                         # noqa: BLE001
            log.append("[cad·标题栏] 原始文字回填跳过（%s: %s）"
                       % (type(_tbe).__name__, str(_tbe)[:80]))
    # ★ 2026-11-23（用户实报「产品应该叫圆弧切角边柜，文字提取没到位」）：
    #   test002 标题栏没有「产品名称」ATTRIB，产品名是自由 TEXT（圆弧切角边柜）。
    #   标题栏 name 为空/是图号（CJ-002）时，用图面成品名词补一次；只认唯一候选。
    try:
        _nm0 = str((tb_meta or {}).get("name") or "").strip()
        if not _nm0 or not re.search(r"[\u4e00-\u9fff]", _nm0):
            from backend.cad_frames import product_name_from_texts as _pname_txt
            _pn_txt = _pname_txt((l2 or {}).get("texts") or [])
            if _pn_txt:
                tb_meta = dict(tb_meta or {})
                tb_meta["name"] = _pn_txt
                log.append("[cad·产品名] 标题栏无中文名，图面文字提取：%s → %s"
                           % (_nm0 or "空", _pn_txt))
    except Exception as _pne:                            # noqa: BLE001
        log.append("[cad·产品名] 图面文字提取跳过（%s: %s）"
                   % (type(_pne).__name__, str(_pne)[:80]))
    # 预览图路径随元数据一并返回（parse.json / 界面可据此展示图片对照）
    if image_path:
        tb_meta = dict(tb_meta)
        tb_meta["preview_png"] = image_path
    log.append(f"[cad] 解析层={res.get('layer1_reader') or '?'}｜轮廓 {l2.get('contour_count', 0)}"
               f"（封闭 {l2.get('closed_count', 0)}）｜块 {len(l2.get('blocks') or [])}"
               f"｜图层 {len(l2.get('layers') or [])}（过滤辅助线图元 {l2.get('filtered_out') or 0} 条）")
    _pg("normalize", 1.0)
    print("[cad·计时] ②b 属性块直读 + 归一化完成，累计 %.1fs" % (time.time() - _t0))

    # ===== 语义出图回调（S6 ezdxf 读取 DXF 完成之后才定义）=====
    # ★ 2026-11-09 调整顺序：以前在 S6 之前就定义，现在挪到读取完 DXF 之后，
    #   和作废框剔除（①解析层内部，同样在 S6 之后）放在同一阶段。
    #   仍然是惰性回调：这里只是定义，真正执行在后面 AI 融合步骤按需出图时。
    def _sem_provider(frames=None, dxf_path="", zones=None, cad_merge=False, full=True,
                      progress_cb=None, cancel_cb=None, target_frames=None):
        _fs = (list(frames) if frames else [])
        if not _fs and zones:
            # 选中分区内没有标准图框 → 按分区矩形造虚拟框，至少让 AI 看到选中区域，
            # 而不是退回「全图视图聚类」把别区内容一起喂进去。
            _fs = [{"x0": z.get("x0"), "y0": z.get("y0"),
                    "x1": z.get("x1"), "y1": z.get("y1"),
                    "name": str(z.get("name") or "分区")} for z in zones
                   if all(k in z for k in ("x0", "y0", "x1", "y1"))]
            if _fs:
                log.append(f"[cad] 选中分区内无标准图框 → 按 {len(_fs)} 个分区矩形出图")
        try:
            # ★ 2026-11-26（步骤重排）：目标框只算一次。主流程在图框检测/产品归组
            #   之后已经算好 _frames_tgt，这里直接复用；只有单独调用本回调
            #   （没有传 target_frames）时才现场补算，避免同一次解析算两遍。
            if target_frames is not None:
                _fs_eff = list(target_frames)
            else:
                # ★ 2026-11-17 按需出图：先算目标框，再渲。旧写法把 frames 原样全渲，
                #   1609 框的图纸单框 90~137s → 40 小时级，模型实际只要几张。
                _fs_eff, _fs_stat = _select_target_frames(
                    _fs, _products if isinstance(_products, list) else None,
                    log, tag="语义层")
            # ★ 2026-10-16 合并工序：cad_merge 要把【选中图框】一次性喂给模型
            #   （省掉旧流程逐帧读图的 N 次调用）。
            # ★ 2026-10-22（用户口径：AI 一定要参与）：① 已有有效属性行时，AI 只做
            #   「补缺/校验」，不需要全量图 → 只渲前 _SEM_IMG_MAX 张，避免为校验付
            #   整册渲染成本；① 为空（视觉主提取）时才全量（= 目标框全给）。
            _limit = None if (cad_merge and full) else _SEM_IMG_MAX
            _recs = _m._cad_render_frame_images(
                path, _key, log,
                frames=(_fs_eff or None), limit=_limit,
                progress_cb=progress_cb, cancel_cb=cancel_cb)
            _imgs = [str(x.get("file") or "") for x in (_recs or [])
                     if x.get("file") and os.path.isfile(str(x.get("file") or ""))]
        except InterruptedError:
            raise                                         # 取消必须穿透（2026-11-09）
        except Exception as _re:                              # noqa: BLE001
            # ★ 2026-11-16：日志带出错栈（只留 4 帧、文件名+行号）。旧版只打
            #   「类型: 消息」，实测 亚振无锡项目图纸 出现
            #   TypeError: can only concatenate tuple (not "str") to tuple，但
            #   直接调 _cad_render_frame_images 完全成功 → 差异只在回调组合上，
            #   没有栈根本定位不到行。栈信息对排障是刚需，不影响解析结果。
            _bt = ""
            try:
                import traceback as _tb
                _bt = " <- ".join(
                    "%s:%d" % (str(_fr.filename).replace("\\", "/").rsplit("/", 1)[-1],
                               _fr.lineno)
                    for _fr in _tb.extract_tb(_re.__traceback__)[-4:])
            except Exception:                             # noqa: BLE001
                _bt = ""
            log.append(f"[cad] 语义层出图失败（不阻断）：{type(_re).__name__}: {str(_re)[:80]}")
            if _bt:
                log.append(f"[cad]   出图调用栈：{_bt}")
            log.append("[cad]   出图入参：key=%s(%r) frames=%s(%d) limit=%r"
                       % (type(_key).__name__, str(_key)[:60], type(_fs).__name__,
                          len(_fs or []), _limit))
            return []
        if _imgs:
            log.append(f"[cad] 语义层喂图 {len(_imgs)} 张（按需渲染，"
                       + ("全部选中图框（① 无有效数据 → 视觉主提取）" if _limit is None else
                          f"只取选中图框前 {_SEM_IMG_MAX} 张（①② 已有数据 → 视觉只补缺/校验）")
                       + "）→ AI 直接读图提取"
                       + "（层级/图号/规格/用量/工艺均出自图面，不靠坐标猜）")
            # ★ 2026-11-16：喂图前确认模型真能读图（详见 common/vlm_client.model_supports_vision）。
            #   现场证据：默认 vlm 是魔搭 deepseek-ai/DeepSeek-V4.1-Flash（纯文本 LLM），
            #   每张图照发、日志照写「语义层喂图 2 张 → AI 直接读图提取」，实测该端点
            #   收到图只回空字符串 —— 图号/名称实际一个字没读到。这里只做**明面告警**，
            #   不改既有流程（图仍按原口径送），避免"看起来在读图、其实在猜文本"。
            try:
                from common.vlm_client import model_supports_vision
                _vcfg = (getattr(_m, "CONFIG", {}) or {}).get("vlm", {}) or {}
                _vis = model_supports_vision(_vcfg, log=log)
                if _vis is False:
                    log.append("[cad] ⚠ 当前 vlm 模型无视觉能力（图片被端点静默忽略）："
                               "本轮图号/名称/材质只能来自文本，明细栏读不到 → "
                               "请把 vlm 换成实测能读图的模型"
                               "（如 qwen3.8-flash-next-iq3_s / Qwen/Qwen3-VL-8B-Instruct / "
                               "glm-4v-plus / doubao-seed-1-6-vision-250815）")
            except InterruptedError:
                raise
            except Exception:                          # noqa: BLE001
                pass
        else:
            log.append("[cad] ⚠ 语义层无图可用 → AI 退回纯文本，图号/规格等可能为空")
        return _imgs

    # ===== ②d 多产品（2026-10-10）：一张 DWG 常含 N 张图框 = N 个产品 =====
    #   旧版把全图明细表混在一起聚合 → 多图框图纸的归属全乱、产品身份被最后一个标题栏覆盖。
    #   挂在 tb_meta 上带出去：cad_recognize 仍是 4 元组（老调用方/测试脚本不受影响）。
    _frames = res.get("frames") or []
    # ★ 2026-11-10：把图框注入 prepared(l2)，供 AI 载荷给 texts/blocks/attrib_blocks
    #   计算 frame_id（标签-值按图框配对，不跨框串味）。l2 是 res["layer2"] 的引用，
    #   加一个键不影响其它消费者；无图框时为空、frame_id 一律 None。
    if _frames and isinstance(l2, dict):
        l2["frames"] = list(_frames)
    _products = res.get("products") or []
    _ptree = res.get("product_tree") or []
    # ★ 2026-11-14 护栏（YD108B 实测）：图框数是**图内小板块**而非真图纸框时，
    #   detect_frames 会产出 1609 框 → 449 个根产品 / 952 个节点，之后再被
    #   [补图号] 批量补成「未编号、未编号-2 … 未编号-504」，整条多产品链路都在空转：
    #     · 多产品分支：1609 张图框 → 449 个产品，每个产品都没有明细行 → 0 部件
    #     · 模型层级：952 个根 / 955 个节点，全部是几何噪声
    #   判据（宁可漏判不可误判）：图框数 > 200（真多产品图纸实测门单/柜单 ≤ 60 框）
    #   且有效属性明细行 ≤ 2（真多产品每框都有明细行）。命中即退回单产品路径。
    _attr_valid = 0
    for _a0 in (res.get("attributes") or []):
        if isinstance(_a0, dict) and str(_a0.get("name") or "").strip():
            _attr_valid += 1
    if len(_frames) > 200 and _attr_valid <= 2:
        log.append("[cad] 图框 %d 个 > 200 且有效属性明细行仅 %d → 判为「单图多视图/开料排版图」，"
                   "丢弃 %d 个幽灵产品与模型层级，退回单产品路径"
                   % (len(_frames), _attr_valid, len(_products)))
        _products, _ptree = [], []
        res["model_tree"] = {}
    # ★ 2026-10-21：拼版产品图册（说明页 + 五金转置表 + 无明细栏图框）确定性路径。
    #   「K03…餐边柜」这类图：10 条产品带 = 5 规格 × 上/下柜，每条带左说明页（身份）
    #   + 中五金明细表（编码，行=项目/列=材质）+ 右 N 张只有三视图的图框。
    #   明细表在**图框外** → _frame_rows 全 0 → 旧路径 0 部件。这里按带重建 products，
    #   整体替换 product_tree，并作废旧 model_tree（它是由垃圾 text_bom 算的），
    #   让下游 cad_multi_product_parts 走 ②d 多产品路径。
    _album_taken = False
    _finish_taken = False
    _ainfo = {}
    _prep = res.get("layer2") or {}
    # ★ 2026-10-22（用户口径）：三条取数路径（① 原生属性 → ② 几何/规则 → ③ 视觉）都要经过、
    #   AI 一定要参与；①② 优先，③ 只补空缺/校验、绝不覆盖。纯新增账本模块，惰性导入，
    #   导入失败不影响任何解析结果（调用处都判 None）。
    try:
        from backend import cad_tier_policy as _tier
    except Exception:                                    # noqa: BLE001
        _tier = None
    try:
        from backend.cad_album import looks_like_album_drawing, extract_album_products
        _prep = res.get("layer2") or {}
        if _frames and looks_like_album_drawing(_products, _frames, _prep):
            _ap, _ainfo = extract_album_products(_prep, _frames, log)
            if _ap:
                _products = _ap
                _ptree = _ap
                _album_taken = True
                res["model_tree"] = {}
                log.append("[cad] ★ 拼版产品图册：%d 条产品带 / %d 张五金表 → %d 个产品 / %d 行"
                           "（说明页给身份，五金转置表给编码；旧 model_tree 已作废）"
                           % (_ainfo.get("bands", 0), _ainfo.get("hw_pages", 0),
                              _ainfo.get("products", 0), _ainfo.get("rows", 0)))
            else:
                log.append("[cad] 拼版产品图册判定命中，但按带收割 0 行 → 退回普通多产品路径")
    except Exception as _alb_e:                            # noqa: BLE001
        log.append("[cad] 拼版图册解析异常（不阻断，退回普通多产品路径）：%s: %s"
                   % (type(_alb_e).__name__, str(_alb_e)[:160]))
    if _album_taken and _tier is not None:
        _a12 = _tier.audit([r for p in (_products or []) for r in (p.get("rows") or [])])
        log.append("[cad] ★ 取数路径 ①+②：" + _tier.ledger_line(_a12)
                   + "（属性块/明细栏 + 图框标题栏/五金转置表；③ 视觉随后参与校验/补缺）")
    # ★ 2026-12-01：architecture_elevation / multiview 的 bom_policy=finish_takeoff
    #   过去只有路由声明、没有提取器。这里补上饰面清单确定性路径：按表头读行，
    #   数量缺失显式 withheld，不按面积/1 件静默兜底。
    try:
        from backend.cad_finish_takeoff import (
            looks_like_finish_drawing, extract_finish_products)
        if (not _album_taken) and looks_like_finish_drawing(
                _prep, _frames, _products):
            _fp, _finfo = extract_finish_products(_prep, _frames, log)
            if _fp:
                _products = _fp
                _ptree = _fp
                _finish_taken = True
                res["model_tree"] = {}
                log.append("[cad] ★ 饰面清单取数：%d 张表 → %d 个产品 / %d 行"
                           "（bom_policy=finish_takeoff，旧 model_tree 已作废）"
                           % (_finfo.get("finish_tables", 0),
                              _finfo.get("products", 0), _finfo.get("rows", 0)))
            else:
                log.append("[cad] 饰面清单判定命中，但表头列读不出行 → 退回普通路径")
    except Exception as _fin_e:                            # noqa: BLE001
        log.append("[cad] 饰面清单解析异常（不阻断，退回普通路径）：%s: %s"
                   % (type(_fin_e).__name__, str(_fin_e)[:160]))
    # ★ 2026-12-01（OpenTakeoff symbolsweep 借鉴）：配置了符号模板库才跑 sweep；
    #   高置信直接匹配、近匹配 withheld 带候选、其余按负样本拒绝。只做归类审计，
    #   不改 BOM 行，避免在尚无真实模板库时用符号去造数。
    try:
        from backend.cad_symbol_sweep import sweep_prepared
        _stpl = (cfg or {}).get("symbol_templates") if isinstance(cfg, dict) else None
        if _stpl:
            _sw = sweep_prepared(_prep, _stpl)
            res["symbol_sweep"] = {
                "total": int(_sw.get("total") or 0),
                "matched": len(_sw.get("matched") or []),
                "withheld": len(_sw.get("withheld") or []),
                "none": len(_sw.get("none") or []),
                "withheld_items": (_sw.get("withheld") or [])[:20],
                "accept": _sw.get("accept"), "near": _sw.get("near"),
            }
            log.append("[cad·符号] sweep %d 个 INSERT：匹配 %d / 待确认 %d / 拒绝 %d"
                       % (res["symbol_sweep"]["total"], res["symbol_sweep"]["matched"],
                          res["symbol_sweep"]["withheld"], res["symbol_sweep"]["none"]))
    except Exception as _sym_e:                            # noqa: BLE001
        log.append("[cad·符号] sweep 异常（不阻断）：%s: %s"
                   % (type(_sym_e).__name__, str(_sym_e)[:160]))
    # ★ 2026-10-21（用户口径）：图册类图纸没有明细栏 → 用 VLM 读「三视图 + 细节图」补结构。
    #   确定性收割（标题栏部件名 / nPC/套 / 材质）已经拿到大部分数据，这里只补
    #   「图上没写明或多义」的数量与「标题栏没名字」的细节图；只填空值，不覆盖、不造数。
    #   代价：只渲「每条带一张三视图 + 未命名细节图」，成图按源指纹缓存，二次解析零渲染。
    # ★ 2026-10-22（用户口径）：三条路径都要经过、AI 一定要参与 —— ①② 已给全数量时
    #   本阶段不跳过，改为「校验」模式（已有值只比对不覆盖，见 cad_frame_vlm.plan_frames）。
    _vlm_ready = bool(use_ai and cfg.get("base_url") and cfg.get("model")
                      and cfg.get("album_vlm", True))
    _hv = (_ainfo or {}).get("_harvested") or []
    if _album_taken and _vlm_ready:
        try:
            from backend.cad_frame_vlm import enrich_album_with_vlm
            _vst = enrich_album_with_vlm(
                _products, _frames, (res.get("layer2") or {}).get("texts") or [],
                path, _m.norm_path(os.path.join(_m.cad_img_dir_for(_key), "ai_frames")),
                _hv, cfg=cfg, log=log,
                cancel_event=cancel_event,
                progress_cb=(lambda _f, _t: _pg("ai", _f, extra=_t)),
                max_frames=int(cfg.get("album_vlm_max_frames") or 12),
                struct_max_frames=int(cfg.get("album_struct_max_frames") or 8),
                struct_batch=int(cfg.get("album_struct_batch") or 4),
                budget_s=int(cfg.get("album_vlm_budget_s") or 1800))
            if (_vst or {}).get("qty") or (_vst or {}).get("named") \
                    or (_vst or {}).get("struct_calls"):
                _pg("ai", 1.0, extra="VLM 读图完成")
        except InterruptedError:
            raise
        except Exception as _v_e:                          # noqa: BLE001
            log.append("[cad] VLM 读图阶段异常（不阻断，确定性结果照常）：%s: %s"
                       % (type(_v_e).__name__, str(_v_e)[:160]))
    if _album_taken and _tier is not None:
        _a123 = _tier.audit([r for p in (_products or []) for r in (p.get("rows") or [])])
        log.append("[cad] ★ 取数路径账本（③ %s）："
                   % ("已参与：①②优先，③只补缺/校验" if _vlm_ready
                      else "未配置模型，仅①②，AI 未参与")
                   + _tier.ledger_line(_a123))
    # ★ 2026-10-20：款式方案总图（散标注→BOM）确定性兜底路径。
    #   （图册路径已接管时跳过 —— 否则同一个 K03 会被方案总图逻辑再顶掉一遍）
    #   「26款大配饰屋(1)」这类图：25 个图框、无明细表、属性块残缺 → 旧三条路径全失效。
    #   判定（looks_like_scheme_drawing）成立后，用 extract_scheme_products 逐框收割散标注、
    #   按款式角标分组还原成与明细表同构的 products，并**整体替换** product_tree，
    #   让下游 cad_multi_product_parts 直接产出部件（不再走 extract_text_bom 的垃圾根）。
    try:
        from backend.cad_scheme import looks_like_scheme_drawing, extract_scheme_products
        _prep = res.get("layer2") or {}
        _attrs_raw = res.get("attributes") or []
        if (not _album_taken) and (not _finish_taken) and _frames and looks_like_scheme_drawing(
                _products, _frames, _attrs_raw, _prep):
            _sp, _sinfo = extract_scheme_products(_prep, _frames, log)
            if _sp:
                _products = _sp
                _ptree = _sp
                if _tier is not None:
                    _a12s = _tier.audit([r for p in _sp for r in (p.get("rows") or [])])
                    log.append("[cad] ★ 取数路径 ①+②：" + _tier.ledger_line(_a12s)
                               + "（款式方案逐框收割；③ 视觉语义层随后参与补缺/校验）")
                # ★ 必须同时作废旧 model_tree：它在 _analyze_impl 里是**基于旧的
                #   extract_text_bom 垃圾 products 算的**（实测只有 1 个根 / 1 个节点，
                #   根名还是淘宝 URL 碎片）。而 biz_pdf_pipeline 只要
                #   `model_tree.node_count` 为真就走 cad_model_bom 主路径、**不进**
                #   cad_multi_product_parts 兜底 → 方案总图辛苦收割的 33 行会全部丢掉、
                #   最终落 0 部件（2026-10-20 实测踩到）。方案总图的行没有明细表归属
                #   关系，model_tree 对它本就不适用，清空即让下游走 ②d 多产品路径。
                res["model_tree"] = {}
                log.append("[cad] ★ 款式方案总图：识别为 %d 个款式组 → 已接管 product_tree"
                           "（旧 model_tree 已作废，改走 ②d 多产品路径）" % len(_sp))
            else:
                log.append("[cad] 款式方案总图判定命中，但逐框收割 0 行 → 退回普通多产品路径")
    except Exception as _sch_e:                            # noqa: BLE001
        log.append("[cad] 方案总图解析异常（不阻断，退回普通多产品路径）：%s: %s"
                   % (type(_sch_e).__name__, str(_sch_e)[:160]))
    # ★ 2026-10-13（用户明确）：把【勾选分区过滤后的图框列表】随 tb_meta 带出去——
    #   按图框出图 / VLM 逐帧识别都只吃这批框（勾了「生产图纸 32 张」就出 32 张，
    #   绝不偷偷渲染未勾选的框）。空 = 前端没勾分区/图框，出图路径自行检测（旧行为）。
    if _frames:
        tb_meta = dict(tb_meta)
        tb_meta["frames"] = _frames
    if _ptree:
        tb_meta = dict(tb_meta)
        tb_meta["multi_products"] = _products
        tb_meta["product_tree"] = _ptree
        tb_meta["frame_count"] = len(_frames)
        log.append(f"[cad] 多产品：{len(_frames)} 张图框 → {len(_products)} 张图纸 → "
                   f"{len(_ptree)} 个根产品（同图号多图纸已合并；-Q/-ZK 工艺图单独成行）")
    # ★ 模型计算层级（2026-10-10 主口径）：明细表归属关系算出来的树，不用图号前缀猜
    _mtree = res.get("model_tree") or {}
    if (_mtree.get("roots") or []):
        tb_meta = dict(tb_meta)
        tb_meta["model_tree"] = _mtree
        log.append(f"[cad] 模型层级：{_mtree.get('root_count') or len(_mtree['roots'])} 个根 / "
                   f"{_mtree.get('node_count', 0)} 个节点（父子关系取自明细表，非图号前缀启发式）")

    # ===== 2026-10-16 口径：几何量测 + 技术要求/工艺要求抽取 + AI 语义层，
    #      统一收口到「AI + 轮廓一次分析」融合步（几何副驾驶不再单列一步；
    #      ②b 属性块直读只管明细/标题栏 ATTRIB；③ AI 语义层也不再藏在 analyze 内部）=====
    _attrs = res.get("attributes") or []
    attr_parts = _cad_parts_from_attrs(_attrs, alias, log)
    # ★ 2026-11-14：①c 图面「板件编号」直读（开料/排版图专用）。
    #   触发条件收紧，绝不抢别的图纸：属性块直读结果 ≤ 2 行（说明图上没有明细表），
    #   且图面编号种类 ≥ 20（该函数内部自判）。命中即接管 —— YD108B 实测把
    #   「1 部件」修正为 1395 种编号对应的板件行。
    try:
        _cut_parts = _cad_parts_from_cut_part_codes(l2, log)
    except Exception as _ce:                             # noqa: BLE001
        _cut_parts = []
        log.append(f"[cad] 图面编号直读失败（{type(_ce).__name__}: {str(_ce)[:60]}）")
    if _cut_parts and len(attr_parts or []) <= 2:
        attr_parts = list(_cut_parts) + list(attr_parts or [])
        log.append("[cad] ★ 取数路径 ①c：图面编号直读接管（%d 行），属性块 %d 行降为补充"
                   % (len(_cut_parts), len(attr_parts) - len(_cut_parts)))
    # ★ 2026-11-14：①d 分小板切块（**优先级高于 ①c**）。
    #   ①c 只认编号，给不出尺寸；①d 用「分小板」图层把板件切成块，块 = 实体、
    #   bbox = 净长/净宽，于是每个部件都带尺寸和面积。实测 614 块 / 584 块有编号，
    #   而编号种类 1511（其余是同块多视图重复标注）→ 以块为准，行数才不虚高。
    try:
        _sp_parts = _cad_parts_from_split_panels(res.get("raw") or {}, log)
    except Exception as _spe:                            # noqa: BLE001
        _sp_parts = []
        log.append(f"[cad] 分小板切块失败（不阻断）：{type(_spe).__name__}: {str(_spe)[:60]}")
    if _sp_parts and len(_sp_parts) >= 20:
        attr_parts = list(_sp_parts) + [x for x in (attr_parts or [])
                                        if str(x.get("_src") or "") != "cut_code"]
        log.append("[cad] ★ 取数路径 ①d：分小板切块接管（%d 行，均带净长/净宽/面积）；"
                   "编号直读行已让位" % len(_sp_parts))
    # ★ 2026-11-14：①b 图面板件标注直读（补「无明细表 + 无属性块」的橱柜类图纸）。
    #   **无条件尝试**：① 属性块往往只覆盖标题栏那几件（实测亚振无锡只有 3 行外购），
    #   而顶板/底板/层板/封板/见光板全写在图面标注里 —— 不补就永远是 4~7 行，
    #   与真实料单（板件汇总 37.02 m²）根本对不上。
    #   去重口径：同名且同图框的已有行不再重复添加（annotation 只是同一块板的另一种写法）。
    try:
        _board_parts = _cad_parts_from_board_labels(l2, _frames, log)
    except Exception as _be:                             # noqa: BLE001
        _board_parts = []
        log.append(f"[cad] 板件标注直读失败（{type(_be).__name__}: {str(_be)[:60]}）")
    if _board_parts:
        _seen_key = set()
        for _p0 in (attr_parts or []):
            _nm0 = str(_p0.get("name") or "").strip()
            if _nm0:
                _seen_key.add((_p0.get("frame_idx"), _nm0))
        _added = 0
        for _bp in _board_parts:
            # ★ 2026-11-16 根因修复（亚振无锡项目图纸实测）：这里曾用 `_key` 当去重键
            #   局部变量，把外层「图纸解析键」(_key = parse_key_of(path)) 覆盖成
            #   (frame_idx, name) 元组。而 _sem_provider 闭包在后面还要拿 _key 算
            #   <key>解析结果/dwg_img/frames 目录 → os.path.join(tuple, "frames") 报
            #   TypeError: can only concatenate tuple (not "str") to tuple
            #   → 语义层出图 0 张 → 模型只收到 26k 字符文本、一张图都看不到
            #   （「图框几何」和明细栏全靠文本猜）。改名 _bkey，外层 _key 不再被污染。
            _bkey = (_bp.get("frame_idx"), str(_bp.get("name") or ""))
            if _bkey in _seen_key:
                continue
            attr_parts = list(attr_parts or []) + [_bp]
            _seen_key.add(_bkey)
            _added += 1
        if _added:
            log.append(f"[cad] 板件标注并入 {_added} 行（① 属性 {len(_attrs)} 行没覆盖到的板件，"
                       f"来自图面标注；同名同框不重复计）")
        try:
            _need = _cad_board_need_summary(attr_parts, log)
            if _need and isinstance(tb_meta, dict):
                tb_meta["board_need"] = _need
        except Exception as _ne:                         # noqa: BLE001
            log.append(f"[cad] 板材需求汇总失败（不阻断）：{type(_ne).__name__}: {str(_ne)[:60]}")
    # ★ 2026-10-20 属性块「有效性」判定：原来只看 `_attrs` 非空就跳过 AI 语义层。    #   实测事故「26款大配饰屋(1)」：属性块只提到 3 行**残缺**数据（首行仅
    #   spec="2026.10.07"，另两行几乎全空），却因 `_attrs` 非空被判「已覆盖全部部件」
    #   → AI 语义层被跳过 → 而这正是无明细表的方案总图类图纸的**唯一出路** → 0 部件。
    #   判定标准：至少有一行带**实质标识**（图号/件号 或 名称），且有规格或数量。
    _attr_useful = 0
    for _p in (attr_parts or []):
        _has_id = bool(str(_p.get("part_no") or "").strip()
                       or str(_p.get("drawing_no") or "").strip()
                       or str(_p.get("name") or "").strip())
        _has_detail = bool(str(_p.get("spec") or "").strip()
                            or str(_p.get("qty") or "").strip())
        if _has_id and _has_detail:
            _attr_useful += 1
    if _attrs and _attr_useful == 0:
        log.append(f"[cad] 属性块虽有 {len(_attrs)} 行，但**无一行带实质标识"
                   f"（图号/名称 + 规格/数量）→ 判定为残缺，不足以覆盖部件，"
                   f"AI 语义层照常执行（这类图纸往往没有明细表，AI 是唯一出路）")
    elif _attrs:
        log.append(f"[cad] 属性块有效行 { _attr_useful }/{len(attr_parts)}"
                   f"（有图号/名称 + 规格/数量的才算数）")
    # ★ 2026-11-19：数据输出落日志（① 矢量/属性块阶段产出的部件行）
    _rl.event("cad.vector_parts", outs=_bom_quality(attr_parts),
              snapshot={"useful": _attr_useful, "attrs": len(_attrs or [])},
              extra={"note": "属性块 + 裁板码 + 分板 + 板件标注合并后的部件行"})
    # ★ 2026-10-31（用户口径「轮廓和几何不能作为判断依据，是干扰项」）：
    #   解析时不再跑 FreeCAD(OCCT) 量测。它的产物只有两处去处：
    #     ① AI 载荷里的 freecad_geometry —— 已整体移出载荷；
    #     ② tb_meta["freecad_overall_mm"] —— 全仓没有任何读取方。
    #   ≤20s 的阻塞换不来任何消费者，故停调（函数保留：日后要恢复只改这一行）。
    #   `geom` 仍以 None 往下传，保持函数签名与调用方兼容。
    geom = None
    # —— 图纸要求（技术要求/工艺要求）：2026-10-17 起不再做确定性抽取 ——
    #   原 extract_drawing_requirements 对「立柱板下料图」类图纸误捞无关文字/尺寸标注 →
    #   技术要求数据异常。现改为仅由 AI 看图回报（ai_semantic 经 tb_meta["_ai_enrich"] 带出，
    #   _cad_finalize_enrich 再合并进 tb_meta["requirements"]；无 enrich 时回退 _ai_read_frames
    #   读图补充），与「识别不出 → 交给 AI 模型补充」设计一致。故此处不再写 tb_meta["requirements"]。
    _pg("requirements", 1.0)        # 进度占位（requirements 真正由 AI 层产出并经 enrich 带出）
    if _tier is not None:
        log.append("[cad] ② 几何/规则：轮廓/明细/层级/材质规则已执行"
                   "（几何只给尺寸线索，不猜名称；命名行来自①或③）")

    # ★ 2026-11-19（用户口径：调 VLM 不需要给它工具链，工具链那行删掉）：
    #   前端 #log 只报**大模型是哪个、开没开**，不再罗列 ezdxf/libredwg/图框检测这类
    #   内部实现名 —— 与「调用模型」这件事无关，界面上属于代码噪音。
    try:
        _mcfg = cfg or {}
        _ai_note = ("VLM %s @ %s" % (_mcfg.get("model"), _mcfg.get("base_url"))
                    if (_mcfg.get("model") and _mcfg.get("base_url"))
                    else "VLM 未配置")
        log.append("[cad] 大模型：%s（use_ai=%s）"
                   % (_ai_note, "开" if use_ai else "关"))
    except Exception:                                    # noqa: BLE001
        pass

    # ===== 辅路径：AI 语义补全（与矢量轮廓、几何量测同批，一步分析）=====
    ai_parts = []
    _pmeta = []                       # 逐帧 VLM 的产品清单（图框角色判定结果），末尾占位用
    _imgs = []                        # 语义层渲过的图；0 部件时给候选行回填复用
    if not use_ai:
        # 区分「调用方主动关 AI」与「配置缺模型」——2026-11-03 实测 A12 常被误读成
        # 「没配模型」，其实是本文件运行脚本时传了 use_ai=False。
        _vlm_cfg = (_m.CONFIG.get("vlm") or {})
        _why = ("调用方显式关闭 AI（use_ai=False）"
                if not (_vlm_cfg.get("base_url") and _vlm_cfg.get("model"))
                else "调用方显式关闭 AI（use_ai=False；vlm 配置可用但本轮未调用）")
        log.append("[cad] %s → 仅用矢量解析结果" % _why)
        l3 = {"ok": False, "skipped": True, "reason": _why}
    elif _album_taken and _vlm_ready:
        # ★ 2026-10-22（用户口径：三条路径都要经过、AI 一定要参与）：图册的 ③ 由
        #   enrich_album_with_vlm（读总图补缺/校验）承担；这里不再跑通用语义层 ——
        #   否则会把全部图框再渲一遍（cad_merge 全量），纯属重复付费。
        log.append(f"[cad] ③ AI 语义层：图册已由「VLM 读图」阶段参与"
                   f"（② 已产出 {len(_products or [])} 个产品），不重复跑通用语义层")
        l3 = {"ok": True, "skipped": True, "reason": "图册专用 VLM 阶段已参与"}
    else:
        if _attr_useful > 0:
            # ★ 2026-10-22（用户口径：AI 一定要参与）：① 已覆盖也照常调用，但只做
            #   「补缺/校验」—— 与①重复的行在 _merge_attr_ai 里丢弃，① 永远优先。
            log.append(f"[cad] ③ AI 语义层参与（① 属性块已直读有效 {_attr_useful} 行 → "
                       f"视觉只补空缺/校验，与①冲突的行一律丢弃）")
        # ★ 2026-10-28 门单/柜单多产品：无明细栏 → 部件 100% 来自 VLM。
        #   整图合并调用分不清「哪些部件属于哪张图框」→ 多产品被合并成 1 个。
        #   标记 _no_bom_multi，下方 AI 语义层走「逐帧 VLM」分支（见 _cad_vlm_per_frame）。
        _pt_roots = _ptree or []
        # ★ 2026-11-16（亚振无锡项目图纸实测，用户口径「一共四个产品，还是没搞对解析」）：
        #   has_bom 只认**真实明细行**（row_count>0 或 rows 非空）。
        #   旧判据里「drawing_no 存在且非补号」也算有 BOM —— 而这张图的标题栏**自带图号**
        #   （01A立面 / 01B立面 / 01C立面，修好标题栏提取后才拿到），于是 3 个根被判
        #   「有 BOM」→ 逐帧 VLM 分支被关掉 → 退回整图合并调用 → 27 行 AI 部件全部
        #   不带 frame_idx → 下游 build_tree 只能归到 __NOPREFIX__ → 前端看起来还是 1 个产品。
        #   图号只是身份，不是「这张图纸有明细栏」的证据；明细证据只有 rows / row_count。
        _pt_has_bom = any(
            (int(r.get("row_count") or 0) > 0) or bool(r.get("rows"))
            for r in _pt_roots)
        # ★ 2026-11-09（算法体检 D7 · 门单/柜单常见形态被漏判）：
        #   旧口径 `bool(_frames)` —— 只认「检测到图框块」的图纸。但门单/柜单
        #   恰恰**大量没有图框块**（一张 DWG 里画了 N 个门/柜，只是布局排开，
        #   没画图框线），这类图纸 `_frames` 为空、却有多个产品树根 +
        #   有 `view_frames`（视图聚类兜底框）。此时逐帧 VLM 分支被关掉 →
        #   退回整图合并 → 多个产品又被合并成 1 个（正是逐帧 VLM 要解决的问题）。
        #   故：有图框块 或 有视图聚类兜底框，都视为「可逐帧」。
        #   注意 `_vf` 在下方才定义，这里必须先从 res 取（保持单一取值口径）。
        _vf_probe = res.get("view_frames") or []
        _no_bom_multi = (len(_pt_roots) > 1 and not _pt_has_bom
                         and (bool(_frames) or bool(_vf_probe)))
        # 按需出图：走到这里才出图，且只出 ②d 裁好的那批图框（勾了分区/图框 → 只有选中区域）
        _imgs = []
        _pre_img_by_idx = {}
        # ★ 2026-10-19（性能）：0 图框图纸直接用①解析层算好的「视图聚类兜底框」
        #   （res["view_frames"]，cluster_views 在解析层就地算，零额外 I/O）——
        #   旧行为是出图阶段把 14MB DXF 整个重读一遍再聚类（~16s/次）。
        #   日志口径与旧版一致，方便对照。
        _vf = res.get("view_frames") or []
        if not (res.get("frames") or []) and _vf:
            log.append(f"[cad] 未检测到图框块 → 按视图聚类兜底出图 {len(_vf)} 张"
                       f"（图纸没放图框，供 AI 读图用）")
        _vlm_can_run = bool(use_ai and (cfg or {}).get("base_url")
                            and (cfg or {}).get("model"))
        if callable(_sem_provider) and _vlm_can_run:
            _cx.check_cancelled()                     # 2026-10-21：出图前先看取消

            def _render_prog(_done, _total, _elapsed, _note):
                # ★ 2026-11-09：出图阶段心跳 —— 旧版出图整段无日志/无进度，
                #   大图 12 框能静默 900s+（用户实报 78% 卡 940s）。
                try:
                    _frac = (float(_done) / float(_total)) if _total else 1.0
                except Exception:                     # noqa: BLE001
                    _frac = 0.0
                _pg("ai", 0.35 * max(0.0, min(1.0, _frac)), extra="按需出图·%s" % _note)

            def _render_cancel():
                _cx.check_cancelled()

            # ★ 2026-11-09（用户口径）：出图统一提到 VLM 之前，不管逐帧/整图分支。
            #   逐帧 VLM 分支（_no_bom_multi）需要全量图框 → full=True 不限张数。
            _full_now = (_attr_useful == 0) or bool(_no_bom_multi)
            _pg("ai", 0.0, extra="按需出图（只渲选中图框）")
            _t_img = time.time()
            try:
                # 逐帧分支需要带 index 的 recs 来建 frame_idx→file 映射
                _frames_now = list(res.get("frames") or _vf)
                # ★ 2026-11-26（步骤重排）：目标框只在图框检测/产品归组之后算一次。
                #   逐帧预渲与语义层共用同一份 _frames_tgt，不再各算一遍。
                _frames_tgt = None
                if _frames_now:
                    _frames_tgt, _fs_stat2 = _select_target_frames(
                        _frames_now, _products if isinstance(_products, list) else None,
                        log, tag="目标框计划")
                    log.append("[cad] 出图步骤：图框检测 %d → 目标框 %d → 先查同源缓存，"
                               "缺几张只补渲几张（不再整批重渲）"
                               % (len(_frames_now), len(_frames_tgt)))
                if _no_bom_multi and use_ai:
                    # 直接调底层拿 recs（含 index），_sem_provider 包一层只返 file 列表
                    try:
                        _recs_pre = _m._cad_render_frame_images(
                            path, _key, log,
                            frames=(_frames_tgt if _frames_tgt is not None else _frames_now),
                            limit=None,
                            progress_cb=_render_prog, cancel_cb=_render_cancel) or []
                    except InterruptedError:
                        raise
                    except Exception as _re0:          # noqa: BLE001
                        log.append("[cad] 逐帧预渲失败（不阻断）：%s: %s"
                                   % (type(_re0).__name__, str(_re0)[:80]))
                        _recs_pre = []
                    _imgs = [str(x.get("file") or "") for x in _recs_pre
                             if x.get("file") and os.path.isfile(str(x.get("file") or ""))]
                    # 建 frame_idx → image_path 映射，传给 _cad_vlm_per_frame 复用
                    _pre_img_by_idx = {}
                    _pre_img_by_idx = _render_record_frame_map(
                        _recs_pre, _frames_tgt, _frames_now, log)
                else:
                    _pre_img_by_idx = {}
                    _imgs = list(_sem_provider(
                        frames=_frames_now,
                        dxf_path=str((res.get("raw") or {}).get("source") or ""),
                        zones=list((res.get("raw") or {}).get("_zones") or []),
                        cad_merge=True,
                        full=_full_now,
                        progress_cb=_render_prog,
                        cancel_cb=_render_cancel,
                        target_frames=_frames_tgt) or [])
            except InterruptedError:
                raise                                 # 取消不能被下面的兜底吞掉
            except Exception as _ie:                      # noqa: BLE001
                print("[cad] 语义层按需出图失败（不阻断）：%s: %s"
                      % (type(_ie).__name__, str(_ie)[:120]))
                _imgs = []
                _pre_img_by_idx = {}
            print("[cad·计时] 语义层出图 %.1fs（%d 张）" % (time.time() - _t_img, len(_imgs)))
        else:
            # ★ 2026-11-19（用户口径「按需出图，不需要调用 VLM」）：出图与 VLM 解耦。
            #   本轮不调模型（use_ai=False 或没配 base_url/model）→ 一张都不预渲：
            #   旧版只看 callable(_sem_provider)，配置里没有模型也照样把图框全渲一遍
            #   （1609 框图纸 90~137s/框 = 数十小时级纯浪费）。
            #   图框图片改为界面真正要看时按需渲染（同一份盘上缓存，二次命中 ~0.2s）。
            log.append("[cad] 按需出图：本轮不调 VLM（use_ai=%s、模型=%s）→ 跳过预渲，"
                       "图框图片改由界面按需渲染"
                       % ("开" if use_ai else "关",
                          "已配置" if ((cfg or {}).get("base_url")
                                      and (cfg or {}).get("model")) else "未配置"))
            _pg("ai", 0.5, extra="按需出图 · 未调模型，跳过预渲")
        _cx.check_cancelled()                         # 2026-10-21：出图通常最久，出完先判取消
        _pg("ai", 0.5, extra="调用模型补全缺口")
        # ★ 2026-10-22（用户口径：无明细栏也要拆出名称/规格/数量/工序）：把技能系统
        #   按「本图真实出现的品类」装配的专家口径拼进提示词。装配失败不影响原流程。
        _skill_prompt = ""
        try:
            from backend import cad_skill_expert as _EX2
            # fallback_name：产品名全空时用**文件名**当产品信号（Module Sofa-Seat
            # module.dwg 这类无名图册靠它命中沙发专家，否则一律落板式家居默认）。
            _skill_prompt = _EX2.cad_skill_prompt(
                _products, (l2.get("texts") or []), log,
                fallback_name=os.path.splitext(os.path.basename(str(path or "")))[0])
        except Exception as _se:                      # noqa: BLE001
            log.append("[cad] 技能装配失败（不阻断，走原提示词）：%s: %s"
                       % (type(_se).__name__, str(_se)[:100]))
            _skill_prompt = ""
        # ★ 2026-10-29：一阶部件名词汇表已由 cad_skill_prompt() 内部统一装配
        #   （语义知识归专家 skill 管，不在 cad_recognize 主流程重复）。
        # ★ 2026-11-23（用户口径）：面芯材 SS/PS 标注规则不是通用口径，已下架；
        #   不再向解析提示词注入任何面芯材专用说明，普通明细表/家具图纸按通用链路走。
        # ★ 2026-10-16 合并工序：cad_merge=True → 单次调用除 components 外顺带产出 enrich
        #   （数据补全），省掉旧流程独立的 _ai_supplement_bom + _ai_read_frames；
        #   模型若没返回 enrich，上层会回退旧的多 VLM 补缺（零回归）。
        # ★ 2026-10-23（AI 反馈闭环）：检索「人工确认过的同类图纸口径」并注入提示词。
        #   只给写法与口径（命名 / 规格格式 / 材质键 / 单位），尺寸与数量仍按本图实测重算。
        _cfm_samples = []
        try:
            from business_logic import biz_confirm as _CFM
            _stem = os.path.splitext(os.path.basename(str(path or "")))[0]
            _pnames = []
            for _pp in (_products or []):
                _pnames.append(str((_pp or {}).get("name") or ""))
            for _pp in (attr_parts or []):
                _pnames.append(str(_pp.get("name") or ""))
            _prod_txt = " ".join([_stem] + [n for n in _pnames if n])
            _cfm_samples = _CFM.similar_samples(product_name=_prod_txt,
                                                 part_names=_pnames, limit=12)
            if _cfm_samples:
                _CFM.mark_samples_hit([s.get("sample_key") for s in _cfm_samples])
                log.append("[cad] 注入人工确认口径 %d 条（同类历史图纸；"
                           "尺寸与数量仍按本图实测重算）" % len(_cfm_samples))
        except Exception as _ce:                      # noqa: BLE001
            log.append("[cad] 确认样本检索失败（不阻断，走原提示词）：%s: %s"
                       % (type(_ce).__name__, str(_ce)[:100]))
            _cfm_samples = []
        # ★ 2026-10-28 无明细表多产品 → 逐帧 VLM（按图框归属）；否则走原有整图合并调用。
        _enr_box = {}                     # 逐帧 VLM 合并后的 enrich（下游挂 tb_meta）
        # ★ 2026-11-09（D7 配套）：无图框块的图纸（门单/柜单常见）用视图聚类兜底框，
        #   结构与 detect_frames 输出同构（name/x0/y0/x1/y1/pos）→ 可直接逐帧。
        _frames_use = list(_frames or _vf or [])
        if _no_bom_multi and use_ai:
            _pg("ai", 0.0, extra="逐帧 VLM（按图框归属）")
            log.append(f"[cad] ③ AI 语义层：无明细表多产品（{len(_frames_use)} 张"
                       f"{'图框' if _frames else '视图兜底框'}）→ "
                       f"逐帧 VLM 读取，按图框打产品标")
            # ★ 2026-10-29（用户口径）：没有明细栏，就得先判断「这张图框是不是产品总装图」
            #   —— 判出来的角色决定「哪些图框成产品、哪些只是某产品的下级图」。
            _roles = _frame_roles(_frames_use, l2, log)
            _pp, _pa, _pmeta = _cad_vlm_per_frame(
                _frames_use, path, l2, cfg, alias, geom, log,
                cancel_event=cancel_event,
                file_clue=os.path.splitext(os.path.basename(
                    str(l2.get("src_path") or "")))[0],
                skill_prompt=_skill_prompt, confirmed_samples=(_cfm_samples or None),
                dim_anchors=l2.get("dim_anchors"), roles=_roles,
                progress_cb=progress_cb, enrich_out=_enr_box,
                prebuilt_img_by_idx=_pre_img_by_idx,
                pct_lo=84, pct_span=6)      # 出图已占用 78→84，逐帧 VLM 用 84→90
            if _pmeta:
                tb_meta = dict(tb_meta)
                tb_meta["frame_products"] = _pmeta
                _np = sum(1 for m in _pmeta if m.get("role") == "assembly")
                log.append(f"[cad] 图框角色汇总：{len(_pmeta)} 个产品"
                           f"（其中判定为产品总装图 {_np} 个）/ "
                           f"{sum(int(m.get('parts') or 0) for m in _pmeta)} 部件")
            if _pp:
                ai_parts = _pp
                log.append(f"[cad] 逐帧 VLM 合计 {len(_pp)} 部件 / {len(_pmeta)} 个图框产品")
            else:
                log.append("[cad] ⚠ 逐帧 VLM 未产出部件（各图框渲染/模型均失败）→ "
                           "退回整图合并兜底（多产品可能被合并，需复查 VLM 配置/超时）")
        if not ai_parts:
            _t_ai = time.time()
            l3 = _cad_real_mod().ai_semantic(
                l2, cfg=cfg, image_path=image_path, images=(_imgs or None),
                known=_attrs, freecad_geom=geom, cad_merge=True,
                skill_prompt=_skill_prompt,
                confirmed_samples=(_cfm_samples or None))
            _cx.check_cancelled()                         # 2026-10-21：模型返回后立即判取消
            print("[cad·计时] AI 语义层调用 %.1fs" % (time.time() - _t_ai))
            _pg("ai", 1.0, extra="完成（%s）"
                  % ("命中" if (l3 or {}).get("ok") else "未命中"))
            # ★ 2026-11-20（用户口径「AI 应该只识别一次」）：
            #   整图 ai_semantic 已经读过这张图 —— 无论它这次有没有返回 enrich，
            #   都不许再让 biz_gap_fix 回退到 _ai_read_frames 把同一批图读第二遍
            #   （实测一次解析两次 VLM，行数 34/30/27 漂移）。缺的字段由确定性规则补，
            #   要再读图只能在界面手动重跑。
            if l3 is not None:
                tb_meta = dict(tb_meta)
                tb_meta["_vision_primary"] = True
                tb_meta["_vision_scope"] = "whole_image"
        else:
            # ★ 2026-10-28 逐帧 VLM 已产出 ai_parts（按图框打了 product 标）；
            #   给 l3 一个占位「已命中」壳，下游融合步 comps 为空 → 不会重算 ai_parts。
            l3 = {"ok": True, "mode": "vision_primary", "components": [],
                  "reason": "逐帧 VLM 已产出部件"}
            # ★ 2026-10-31（用户口径：VLM 与专家团合并给大模型，不是跳过）：
            #   逐帧 VLM 每次调用都已要求同时返回 enrich，这里把各产品合并后的补全段
            #   随 l3 带出 → 下方统一挂到 tb_meta["_ai_enrich"]，_cad_finalize_enrich
            #   直接回填（工序/规格/单位/技术要求），零额外读图。
            if _enr_box.get("enrich"):
                l3["enrich"] = _enr_box["enrich"]
                log.append("[cad] ③ 逐帧 VLM 同一次调用已产出 enrich → "
                           "专家团补缺直接回填（不再二次读图）")
            # 模型这次没吐 enrich（异常/漏字段）时仍打标记：上层不再二次读图，
            # 要补缺可手动重跑（用户实报「VLM 识图后专家团又读一遍」纯重复开销）。
            tb_meta = dict(tb_meta)
            tb_meta["_vision_primary"] = True
            _pg("ai", 1.0, extra="逐帧 VLM 完成")
    # —— AI 结果归一化（保持原逻辑不变）——
    _hw_whole = False   # ★ 修复 UnboundLocalError：l3 为空或 l3.ok 为 False 时该变量不会被下方分支赋值
    # ★ 2026-11-10：保留模型原始 comps，供三级层级契约落地（结构行 → assemblies）。
    _ai_comps = []
    if l3:
        if not l3.get("ok"):
            log.append(f"[cad] AI 补全未命中（{l3.get('reason', '未知原因')}）→ 仅用矢量解析结果")
            if not attr_parts and l3.get("raw"):
                log.append(f"[cad] 模型原始返回（前 400 字，用于调提示词）：{str(l3['raw'])[:400]}")
        else:
            comps = l3.get("components") or []
            if l3.get("mode") == "vision_primary":
                log.append("[cad] 无明细表(ATTRIB 为空) → 启用视觉主提取：VLM 直接读"
                           "图纸图像+几何，作为主提取器产出 BOM（不再只补缺口）")
            _hw_whole = False
            if comps:
                _hw_whole = True
                _ai_comps = comps
                ai_parts, _ = _cad_parts_from_ai(
                    comps, l2.get("contours") or [],
                    alias, log, attach=False,
                    dim_anchors=l2.get("dim_anchors"),
                    file_clue=os.path.splitext(os.path.basename(
                        str(l2.get("src_path") or "")))[0])
                log.append(f"[cad] AI 补全（模型 {cfg.get('model', '')}）{len(comps)} 行"
                           f" → 归一化 {len(ai_parts)} 个部件")
                # ★ 2026-11-20：AI 规格必须逐位核对上图纸（1460 vs 1450 实报）
                _audit = []
                try:
                    _fx, _fd = _verify_ai_specs_against_drawing(ai_parts, l2, log, _audit)
                    if _audit:
                        _rl.event("cad.ai_spec_verify",
                                  status=("warn" if (_fx or _fd) else "ok"),
                                  ins={"ai_parts": len(ai_parts)},
                                  outs={"corrected": _fx, "rejected": _fd},
                                  extra={"rows": _audit[:60]})
                except Exception as _vx:                 # noqa: BLE001
                    log.append("[cad] AI 规格核对跳过（%s: %s）"
                               % (type(_vx).__name__, str(_vx)[:80]))
            else:
                log.append("[cad] AI 补全返回 0 行（矢量解析已覆盖，或图面确无可识别构件）")

    # ★ 2026-10-16 合并工序：把单次 ai_semantic 的 enrich 经 tb_meta 带出去，
    #   process_one_pdf 据此一次性回填（零额外 VLM 调用）；无 enrich（模型未返回 / 跳过 AI /
    #   未配 VLM）则上层回退旧 _ai_supplement_bom + _ai_read_frames。挂到 tb_meta 而非改签名，
    #   避免破坏其它 4 元组调用方；后续 dict(tb_meta) 重建会自动携带此键。
    _enr = (l3 or {}).get("enrich") if l3 else None
    if _enr:
        tb_meta = dict(tb_meta)
        tb_meta["_ai_enrich"] = _enr
        log.append("[cad] 合并工序：单次调用已产出 enrich（待 process_one_pdf 一次性回填）")

    # ===== 融合：矢量解析优先，AI 补缺口 =====
    # ★ 2026-11-27（BTT1174 实测，用户实报「有明细栏还解析成垃圾」）：
    #   文本明细表已经给出 80 行、14 个子装配、每行带 `_parent_code` 时，它就是
    #   图纸的**唯一权威结构**；AI 再吐 16 行 `code=1..N` 的补充行，part_no 与
    #   矢量行的 `BTT1174-01-3` 不同键 → 两者都留下，树里就出现「拉帽(3)」重复、
    #   `床板橫管#1` 幽灵、材料挂到裸序号 `2/3` 上。
    #   融合口径改为：明细表完整（≥10 行且 80% 行有父图号）→ AI 只做 enrich/校验，
    #   **不再并入结构行**；明细表缺失时才让 AI 补。
    _attr_n = len(attr_parts or [])
    _attr_with_parent = sum(1 for _p in (attr_parts or [])
                            if str(_p.get("parent_code") or _p.get("_parent_code") or "").strip())
    if _attr_n >= 10 and _attr_with_parent >= int(_attr_n * 0.8):
        if ai_parts:
            log.append("[cad] 明细表完整（%d 行、%d 行有父图号）→ AI %d 行结构行不并入（只保留 enrich/校验）"
                       % (_attr_n, _attr_with_parent, len(ai_parts)))
        # ★ 2026-11-28（use_ai=True 实测）：结构行不并入后，模型原始 comps 仍被下面
        #   三级契约拿去提升 assemblies，导致完整明细表上多出 18 个 AI 空壳部件
        #   （左前右后立管/工具包/包装材料…），部件数不变但部件树被污染。
        #   完整明细表是唯一结构权威：结构行和层级都不得来自模型，只保留 enrich。
        if _ai_comps:
            log.append("[cad] 明细表完整 → AI %d 行层级契约不并入（结构以明细表为准）"
                       % len(_ai_comps))
        _ai_comps = []
        ai_parts = []
    parts = _m._merge_attr_ai(attr_parts, ai_parts, log)
    # ★ 2026-11-28（use_ai=True 实测）：没有明细栏时 AI 会补「顶板/底板」，
    #   图面标注又已有同名行，直接并列会出现两行同名、一行有尺寸一行没有。
    #   同名时只把 AI 的缺失字段回填到确定性标注行，并丢弃 AI 重复行。
    parts = _absorb_ai_into_label_rows(parts, log)
    # ★ 2026-11-23：明细栏完整的图纸，图面「顶板/侧板/隔板」标注只是同一批板件的
    #   另一种写法；明细栏已给出名称/规格/材质，标注行只会制造无材质占位。
    parts = _drop_board_labels_covered_by_detail(parts, log)
    # ★ 2026-11-19：记录「矢量行 + AI 行 → 融合结果」的增删改（业务正确性看这里）
    _rl.diff("cad.merge", attr_parts, parts, note="融合前=矢量/属性块行，融合后=合并结果")
    _rl.event("cad.ai_parts", outs=_bom_quality(ai_parts),
              extra={"note": "AI 语义层产出（未融合）"})
    _parts_after_merge = [dict(p) for p in (parts or []) if isinstance(p, dict)]
    # ★ 2026-11-25（用户实报：重解析后 07背板/08门板仍是 490×864×18，模型正面开口）：
    #   VLM 把左视图的 490（进深方向外距）当成板件宽度，轴序串台。这里在三视图
    #   标题定位的坐标系里，用**闭合轮廓 + 线性标注**重算板件规格；三条尺寸链
    #   （宽 1500=18+723+18+723+18、高 900=18+2+860+2+18、深 490=18+454+18）
    #   全部闭合才写回，且只改 `_src=ai` 的板件行，矢量/人工行不碰。
    try:
        from backend.cad_panel_dims import apply_panel_specs
        _panel_prods = {str(p.get("product") or p.get("product_name") or "")
                        for p in parts
                        if isinstance(p, dict) and str(p.get("_src") or "") == "ai"}
        if len(_panel_prods) <= 1:
            _n_panel_fix = apply_panel_specs(parts, l2, log.append)
            if _n_panel_fix:
                log.append("[cad] 板件尺寸轴序已按图纸闭合链重算 %d 行" % _n_panel_fix)
        else:
            log.append("[cad] 多产品图（%d 个）暂不做整图板件尺寸仲裁，避免跨产品串轴"
                       % len(_panel_prods))
    except Exception as _pdx:                       # noqa: BLE001
        import traceback as _pdtb
        _pd_last = [f.strip() for f in _pdtb.format_exc().strip().splitlines()
                    if f.strip().startswith("File ")][-3:]
        log.append("[cad] 板件尺寸仲裁异常（保留原 BOM，不阻断）：%s: %s | 栈尾 %s"
                   % (type(_pdx).__name__, str(_pdx)[:100], " ← ".join(_pd_last))[:400])
    # ★ 2026-11-10：把 AI 输出的「level 0/1/2 + parent」层级契约翻译成内部结构。
    #   旧链路把 comps 全拍成平级 parts，assemblies 恒空；随后 _clean_ghost_parents
    #   又把「parent 指向的行本身也是 parts 里一行」判成幽灵清空 —— 模型明明给了
    #   完整树，落库却成了 6 行平铺部件 / 0 个装配结构（275G11C18 实测）。
    #   做法：level=1 结构行提升为 assemblies，本体行从 parts 移出（避免同名两层）。
    #   闸门只在完整三级契约时命中，其余图纸逐字段零改动。
    _ai_asms, _ai_drop = [], set()
    _text_asms = []
    if _ai_comps:
        try:
            from backend.cad_ai import ai_structural_assemblies
            _ai_asms, _ai_drop, _ai_applied = ai_structural_assemblies(_ai_comps, log)
            if not _ai_applied:
                # ★ 2026-11-20（AI 只给扁平 parent 表、没给 level 的情况）：
                #   三级契约必然不命中 → 上柜/下柜被当部件、parent 又被幽灵清洗清空，
                #   部件层整批消失。这里从 parent 反推部件，保住产品→上下柜→板件。
                from backend.cad_ai import ai_flat_assemblies
                _fa, _fd, _fa_applied = ai_flat_assemblies(
                    _ai_comps, product_name=str((tb_meta or {}).get("name") or ""), log=log)
                if _fa_applied:
                    _ai_asms, _ai_drop, _ai_applied = _fa, _fd, True
            if _ai_applied:
                _n0 = len(parts)
                parts = [p for p in parts
                         if str(p.get("name") or "").strip() not in _ai_drop
                         and str(p.get("part_no") or "").strip() not in _ai_drop]
                if len(parts) != _n0:
                    log.append("[cad·AI] 部件本体行 %d → 提升为 assembly 节点（部件表 %d → %d 行）"
                               % (_n0 - len(parts), _n0, len(parts)))
        except Exception as _ae:                            # noqa: BLE001
            _ai_asms, _ai_drop = [], set()
            log.append("[cad·AI] 层级契约落地失败（不阻断，回落旧行为）：%s: %s"
                       % (type(_ae).__name__, str(_ae)[:100]))
    # ★ 2026-11-28（BTT1174-15 实测）：明细表不一定是 ATTRIB 属性块 —— 楼梯详图的
    #   「序號/名稱/材料規格/成品用料/數量」是普通 TEXT/MTEXT，旧主链完全看不到，
    #   于是总装 BOM 里没有梯子，任何 3D 内核都不可能建出来。这里在属性块/AI 融合后
    #   补一遍**普通文字明细表**：只补现有 BOM 里没有的父件图号，绝不覆盖已有行。
    try:
        from backend.cad_text_bom import tables_from_texts as _text_tables
        _known_parents = {str(p.get("parent_code") or "").strip()
                          for p in parts if isinstance(p, dict)}
        _known_parents |= {str(a.get("part_no") or "").strip()
                           for a in _ai_asms if isinstance(a, dict)}
        _missing_tables = [t for t in _text_tables((l2 or {}).get("texts") or [])
                           if str(t.get("code") or "").strip()
                           and str(t.get("code") or "").strip() not in _known_parents]
        _text_rows = [r for t in _missing_tables for r in (t.get("rows") or [])]
        if _text_rows:
            _tp = _cad_parts_from_attrs(_text_rows, alias, log)
            _seen = {(str(p.get("parent_code") or ""), str(p.get("part_no") or ""))
                     for p in parts if isinstance(p, dict)}
            _tp = [p for p in _tp
                   if (str(p.get("parent_code") or ""), str(p.get("part_no") or "")) not in _seen]
            if _tp:
                parts.extend(_tp)
            _root = str((tb_meta or {}).get("drawing_no")
                        or (tb_meta or {}).get("root_code")
                        or (tb_meta or {}).get("code") or alias or "").strip()
            for t in _missing_tables:
                _text_asms.append({
                    "part_no": str(t.get("code") or ""),
                    "name": str(t.get("name") or t.get("title") or ""),
                    "qty": 1, "make_type": "自制", "category": "部件",
                    "drawing_no": str(t.get("code") or ""),
                    "product": _root, "product_prefix": _root,
                    "_src": "text_table",
                    "bom_source": "cad_text_table", "_text_table": True,
                })
            log.append("[cad·文本明细] 属性块之外补 %d 张表 / %d 行（%s）"
                       % (len(_missing_tables), len(_tp),
                          "、".join(str(t.get("code") or "") for t in _missing_tables)))
    except Exception as _tt_e:                                # noqa: BLE001
        log.append("[cad·文本明细] 跳过（不阻断）：%s: %s"
                   % (type(_tt_e).__name__, str(_tt_e)[:100]))
    # ★ 2026-11-03：图签上的视图名（FRONT ELEVATION / PLAN SECTION…）不是部件。
    #   必须在层级/物料归组之前丢，否则会被当成叶子行下发、还会带出假父件。
    _cad_drop_view_title_rows(parts, log)
    # ★ 2026-11-13（用户口径）：品类归一 _cad_normalize_category 已删除，category 保持原值。
    # ★ 2026-10-29 图框级几何补强（门单多产品）：BOM 明细残缺（某产品只剩产品名行 /
    #   只有 1 根套板 / 缺第二根竖套）时，按 product_tree 的图框 bbox 切分 CAD 轮廓，
    #   逐图框推断门扇/竖套/横套/套线实测尺寸，替换该图号下残缺的结构件。
    #   没有几何证据的图号保持不变（零回归）。
    try:
        _geo = _frame_geo_parts(l2, _ptree, log)
        if _geo:
            parts = _apply_frame_geo(parts, _geo, log)
    except Exception as _ge:                                  # noqa: BLE001
        log.append("[cad] 图框几何补强异常（不阻断）：%s: %s" % (type(_ge).__name__, _ge))
    # ★ 2026-10-29 门板/附件明细表直读：图纸在图框旁明写「门板 高*宽*数量」和
    # ★ 2026-11-13（用户口径）：门板/附件明细表直读（_apply_detail_tables）已删除——
    #   4 份真实样本候选块 0 / 明细行 0，该规则当前不产生任何 BOM 行。
    # ★ 2026-10-29 设计说明文字补强：图纸 MTEXT 里明写的"门板造型亚特兰特 / 材质北美樱桃 /
    #   颜色象牙白混油"，cad_parser 已经读进 l2.texts，直接按图框 bbox 归位 → 正则
    #   解析 key:value → 填进 parts.material / parts.name。**不走 VLM，零 token 零耗时**。
    try:
        parts = _apply_design_notes(parts, l2, _ptree, log)
    except Exception as _de:                                  # noqa: BLE001
        log.append("[cad] 设计说明补强异常（不阻断）：%s: %s" % (type(_de).__name__, _de))
    # ★ 2026-11-17（方法层 A/B 落地）：料单为空的设计施工图 → 用标注候选行兜底。
    #   亚振实测：表格路径 0 行，标注路径 33 行（21 部件 + 12 五金）。
    #   只在「有名称且数量非空」的行 < 3 时注入 —— 有真明细表的图绝不掺候选行。
    try:
        parts = _apply_design_bom_rows(parts, l2, _ptree, log)
        parts = _assign_product_specs(
            parts, l2, log,
            product_tree=(tb_meta or {}).get("product_tree") or _ptree,
            assemblies=_ai_asms,
            product_name=str((tb_meta or {}).get("name") or ""))
        _apply_overall_dims_from_text(
            parts, _ai_asms, (l2 or {}).get("texts") or [],
            str((tb_meta or {}).get("name") or ""),
            str((tb_meta or {}).get("root_code") or
                (tb_meta or {}).get("code") or ""), log)
    except Exception as _dbe:                                 # noqa: BLE001
        log.append("[cad] 设计标注候选注入异常（不阻断）：%s: %s"
                   % (type(_dbe).__name__, _dbe))
    # ★ 2026-10-29 外购件确定性补齐（整图 VLM 路径：单一产品根）。
    #   逐帧路径已在 _cad_vlm_per_frame 内按图框补过；此处对整图文字补一次。
    #   ★ 同日修订：不再限制 `_attr_useful == 0` —— 有明细表也要查缺（实测有明细表的
    #     图纸同样会漏灯带/滑轨/门吸）。明细表已读到的外购行由 _existing_by_canon
    #     查重，不会重复补；只补缺失行 + 校准/回填空数量。
    if _hw_whole:
        try:
            from backend.cad_hardware_rules import ensure_hardware_rows as _ehr
            # ★ 2026-11-03：l2["texts"] 是 dict（layer/layout/type/text…），直接 str()
            #   会把整段 dict repr 当文字传下去 —— A12 实测「灯带/玻璃/磁吸」三行的 spec
            #   变成 `'DIM-D-IMP','layout':'Layout1'…`（dict 被「：」切开后尾巴当值）。
            #   这里只取 text 字段，dict/str 两种形态都兼容。
            _txt = [str((t or {}).get("text") or "").strip() if isinstance(t, dict)
                    else str(t or "").strip()
                    for t in (l2.get("texts") or [])]
            _hw_new = _ehr(parts, _txt, log=log, product_tags=None,
                           conservation=True)
            if _hw_new:
                parts.extend(_hw_new)
                log.append(f"[cad] 外购件规则（整图）补 {len(_hw_new)} 行"
                           f"（有明细表也查缺，已读到的行不重复）")
        except Exception as _hwe:                                  # noqa: BLE001
            log.append(f"[cad] 外购件补行异常（不阻断）:{type(_hwe).__name__}: {str(_hwe)[:80]}")
    if _tier is not None and not _album_taken:
        # 三条路径都已执行：① 属性块/明细栏 → ② 几何/规则 → ③ AI 补缺；账本可逐项核对。
        log.append("[cad] ★ 取数路径账本（①→②→③ 都已执行）："
                   + _tier.ledger_line(_tier.audit(parts))
                   + "｜③ 与①②冲突的行已丢弃（矢量优先）")
    _pg("fuse_done", 1.0, extra="（%d 个部件）" % _count_rows(parts)[0])
    print("[cad·计时] ③ 语义层 + 融合完成，累计 %.1fs" % (time.time() - _t0))
    if not parts:
        # ★ 2026-10-29 新增：几何语义兜底 —— 当 ATTRIB=0（无属性块）+ AI 未配置/调用失败时，
        #   用 cad_geometry contours（cad_geometry._filter_aux 修复后辅助层门扇轮廓已保留）
        #   + dims 尺寸值构建 parts。比旧「纯几何轮廓识别」更精准：
        #   · 面积阈值分类型（门套 / 门扇 / 框料）
        #   · 尺寸值从 dims 取最接近 bbox 的值（而非 bbox 粗糙值）
        #   · 字段齐全（id/name/L/W/H/thickness_mm/make_type/qty/material）
        try:
            _fb = _fallback_geo_parts(l2, log)
            if _fb:
                parts = _fb
                log.append(f"[cad] ★ 几何语义兜底构建 {len(parts)} 个部件（无属性块 + AI 不可用时）")
        except Exception as _fe:                              # noqa: BLE001
            log.append(f"[cad] 几何语义兜底异常（不阻断）：{type(_fe).__name__}: {_fe}")
        if not parts:
            # 2026-10-08 去兜底：不再退化成「整个文件 1 个部件」，也不再转纯几何轮廓识别
            # （那份结果实测 58 行，8 个轮廓 + 50 个图纸模板块名，混进 BOM 比没有更糟）。
            # 2026-10-12：0 部件必须**说清是哪条路空的**。实测 001(1).dwg 连跑 36→0→0，
            #   根因就是这份图 ATTRIB=0（部件全靠 AI 视觉主提取）而 AI 单次调用无重试。
            #   现在 _vlm_chat 有 3 次退避重试、ai_semantic 有缓存回退，这里再把失败原因
            #   逐条写进日志 —— 用户看到 0 部件时知道该去查模型还是查图纸。
            log.append("[cad] 矢量解析与 AI 补全均无结果 → 不臆造 BOM；先按图面几何登记候选行")
            _r = (l3 or {}).get("reason") or ""
            if _r:
                log.append(f"[cad] 0 部件原因：AI 层 = {_r}"
                           f"（ATTRIB 直读 {len(attr_parts)} 行 → 此类图纸部件全靠 AI）")
            if (l2 or {}).get("contour_count") == 0:
                log.append("[cad] 0 部件原因：轮廓数为 0 —— 图纸可能全是文字表格"
                           "（外单图常见），需走明细表文字提取或 AI 视觉主提取")
            # ★ 2026-10-29：②d 已判出「几张图框 = 几个产品总装图」，0 部件时把这个期望值
            #   写进日志，用户一眼看出「是模型没读出来，不是图纸只有一个产品」。
            #   （此处不补占位产品：0 部件必须保持诚实上报，补了会把模型故障伪装成空产品。）
            if _pmeta:
                log.append("[cad] 图框角色判定本应有 %d 个产品（%s），但一个部件都没读出来 → "
                           "请检查 VLM 配置/超时/渲染，或改用逐帧读图"
                           % (len(_pmeta),
                              "、".join(str(m.get("product_name") or m.get("product_prefix"))
                                        for m in _pmeta[:8])))
            # ★ 2026-10-31（用户口径「让程序把几何变成『这里有 N 个未命名的封闭形状，
            #   待人工确认』的候选行」）：所有取数路径都空时，别再直接 0 部件 ——
            #   程序自己看图面几何，把显著封闭轮廓**登记**成候选行（只登记几何事实，
            #   不猜名称/材质/图号）。几何不进 AI 载荷，但程序侧用它做确定性登记没问题。
            try:
                from backend.cad_geo_candidates import build_candidate_rows as _geo_cand
                # 候选行按图框归属产品：逐帧 VLM 判出的产品图框优先，其次 parser 的多产品树
                _cand = _geo_cand(l2, product_frames=(_pmeta or _ptree), log=log)
                if _cand:
                    parts = _cand
                    log.append("[cad] ★ 几何候选行：%d 个未命名封闭形状已登记为「待确认构件」"
                               "（名称/材质/图号待人工补，补全前金额为 0）" % len(parts))
                    # ★ 2026-10-31（用户口径「N 个未命名的封闭形状，请人工确认，
                    #   VLM 可以填写上去数据信息」）：候选行只登记了形状，追加一次
                    #   VLM 读图回填 —— 「第几行 + 外接尺寸 + 所属产品」只当行锚点，
                    #   名称/材质/图号/数量必须来自图面证据（形状不参与身份判断）。
                    #   回填成功的行转「AI 待确认」（可点确认），填不动的保持几何只读。
                    if not use_ai:
                        log.append("[cad] 候选行回填：未配置模型 → 只登记几何，不做 VLM 回填")
                    else:
                        _fill_imgs = [str(p) for p in (_imgs or [])
                                      if p and os.path.isfile(str(p))]
                        if not _fill_imgs:
                            # 逐帧/图册路径下语义层没留图 → 按产品图框补渲一次（有缓存）
                            _fs_fill = []
                            for _mm in (_pmeta or []):
                                _fr0 = (_mm or {}).get("frame")
                                if isinstance(_fr0, dict):
                                    _fs_fill.append(_fr0)
                            if not _fs_fill:
                                _fs_fill = list(_frames or res.get("view_frames") or [])
                            if _fs_fill:
                                try:
                                    _recs0 = _m._cad_render_frame_images(
                                        path, _key, log, frames=_fs_fill,
                                        limit=int(cfg.get("geo_fill_max_images") or 8)) or []
                                    _fill_imgs = [str(x.get("file") or "") for x in _recs0
                                                  if x.get("file")
                                                  and os.path.isfile(str(x.get("file") or ""))]
                                except Exception as _rfe:          # noqa: BLE001
                                    log.append("[cad] 候选行回填补渲图失败"
                                               "（不阻断，改纯文字）：%s: %s"
                                               % (type(_rfe).__name__, str(_rfe)[:80]))
                        try:
                            from backend.cad_geo_candidate_fill import (
                                fill_candidates_with_vlm as _geo_fill)
                            _fst = _geo_fill(parts, prepared=l2, cfg=cfg,
                                             images=_fill_imgs, log=log)
                            if _fst.get("filled"):
                                log.append("[cad] ★ 候选行 VLM 回填完成：%d/%d 行已填图面数据"
                                           "（仍为待人工确认；未填的行保持几何只读）"
                                           % (_fst["filled"], len(parts)))
                        except InterruptedError:
                            raise
                        except Exception as _fe2:                  # noqa: BLE001
                            log.append("[cad] 候选行 VLM 回填异常"
                                       "（不阻断，保留几何只读行）：%s: %s"
                                       % (type(_fe2).__name__, str(_fe2)[:120]))
                else:
                    log.append("[cad] 几何候选行：图面没有足够显著的封闭轮廓可登记 → 保持 0 部件")
                    return [], None, log, tb_meta
            except InterruptedError:
                raise                       # 用户取消必须上抛，不能被下面的兜底吞掉
            except Exception as _ce:                          # noqa: BLE001
                log.append("[cad] 几何候选行异常（不阻断）：%s: %s"
                           % (type(_ce).__name__, str(_ce)[:160]))
                return [], None, log, tb_meta
    # ★ 2026-11-17（用户口径）：**先判有没有明细栏，有才启用下面三条明细表规则**。
    #   「备注列有图纸 / 备注写外购·采购 / 备注写借用 / 没图号=外购」全都建立在
    #   「这张图有一张明细栏」这个前提上 —— 有栏才有备注列、才有图号列。
    #   **没有明细栏的图（设计施工图/方案总图）上，这四条一条都不成立**：
    #   图纸本来就不往板件上写图号，图面标注原文也不是"备注"。
    #   所以闸门在**这三条规则之前算一次**，同一判据同时约束：
    #     ① _cad_apply_mingxi_rules（图号前缀 / 借用 / 标准件）
    #     ② apply_make_type_rules 的备注列三规则
    #     ③ _cad_apply_no_code_buy（无图号=外购）
    _has_tb = _has_bom_table(parts, attr_useful=_attr_useful)
    if not _has_tb:
        log.append("[cad] 图上没有明细栏（无属性块明细行/文字明细表）→ "
                   "本轮四条明细栏判据全部不启用：图号前缀 / 借用 / 标准件 / "
                   "备注列 / 无图号=外购")
    # 2026-10-10：明细表确定性规则（图号前缀/借用/标准件）→ 修正 make_type 与层级，
    # 作为确定性主干；AI 仅补矢量解析覆盖不到的缺口（已在 _merge_attr_ai 阶段剔除重复）。
    if tb_meta:
        _cad_apply_mingxi_rules(parts, tb_meta, log, has_table=_has_tb)
    # ★ 2026-10-19 用户口径（KAI Bed 图纸）：备注列 make_type 规则。
    #   「备注写了有图纸 → NO 是自制部件图纸号；没写有图纸 → 外购件」
    #   必须在 _cad_apply_no_code_buy **之前** —— 有备注「有图纸」时 NO 是图纸号
    #   不是序号，不能被「无图号=外购」误判（KAI Bed 的 NO 列永远有值）。
    #   也必须在 _cad_apply_mingxi_rules **之后** ——  mingxi 规则的「借用」判定
    #   已由规则引擎的 remark_borrowed 规则覆盖，但 mingxi 还管层级，顺序不能反。
    try:
        from business_logic.biz_make_type_rules import apply_make_type_rules
        _mdb = None
        try:
            from backend.bom_master_data import material_db as _mdb_fn
            _mdb = _mdb_fn()
        except Exception:                            # noqa: BLE001
            pass
        apply_make_type_rules(parts, log=log, mdb=_mdb, has_table=_has_tb)
    except Exception as _mt_e:                                # noqa: BLE001
        log.append(f"[make_type] 规则引擎异常（不阻断）：{type(_mt_e).__name__}: {_mt_e}")
    # ★ 用户口径（2026-10-11）：明细行**没图号 = 外购**。
    #   必须在材质归组之前 —— 归组拿 make_type 决定「外购件不挂原材料」。
    #   ★ 2026-11-17（用户口径）：同一条规则的前提是「图上有明细栏」，
    #     没有明细栏的图（设计施工图）整条不执行 —— 见 _has_bom_table。
    _cad_apply_no_code_buy(parts, log, has_table=_has_tb)
    # ★ 2026-11-14（料单核对）：图面标注直读的**柜体板件**（顶板/底板/层板/封板/见光板…）
    #   一定自制 —— 图纸本来就不在板件上写图号，靠「无图号=外购」判会把整柜板材判成采购件，
    #   而真实料单里这些是自制件拆出来的板材（A 面 37.02 m²）。
    #   踢脚线/层架这类成品件不在此列，仍按名称规则走。
    # ★ 2026-11-23：明细栏（text_bom/frame_text_bom）里的板件同样适用。明细栏的
    #   「编码」列是 ERP 物料编号，不是板件图号，不能拿「没图号」把 7 行板件判成外购；
    #   名称以板件词结尾且基材为木质（刨花板/密度板 → PB18/MDF18）即自制。
    _SELF_BOARD = ("顶板", "底板", "层板", "顶封板", "封板", "见光板", "顶底板",
                   "侧板", "背板", "隔板", "门板", "面板", "横板", "竖板", "抽面", "台面")
    for _p in (parts or []):
        if not isinstance(_p, dict):
            continue
        _src = str(_p.get("_src") or "").strip()
        if _src not in ("board_label", "text_bom", "frame_text_bom"):
            continue
        _nm = str(_p.get("name") or "")
        _nm_norm = re.sub(r"\s+", "", _nm)
        if _src == "board_label":
            _hit = any(w in _nm for w in _SELF_BOARD)
        else:
            _mv = str(_p.get("material") or "").upper()
            _wood = any(k in _mv for k in ("刨花", "密度", "多层", "实木", "MDF",
                                          "MELAMINE", "中纤", "夹板", "PB18", "PB"))
            _hit = _wood and any(_nm_norm.endswith(w) for w in _SELF_BOARD)
        if _hit:
            _p["make_type"] = "自制"
            _p["_make_reason"] = "板件名称+木质基材：柜体自制件（图纸不写板件图号属正常）"
    # 2026-10-10：① 图号前缀推导父子层级；② 轮廓+绑定标注回填 spec（几何量算的前提）。
    #   必须放在材质归组**之前** —— parent 决定材料挂到哪个部件下；
    #   spec 决定 usage_breakdown 能不能量算出用量。
    # ★ 2026-11-19：规则/几何/设计说明段结束 → 与融合结果对比，落变更
    try:
        _rl.diff("cad.rules", _parts_after_merge, parts,
                 note="融合 → 明细栏判据 / make_type / 无图号外购 / 板件自制 / 图框几何 / 设计说明")
    except Exception:                                     # noqa: BLE001
        pass
    _parts_before_hier = [dict(p) for p in (parts or []) if isinstance(p, dict)]
    _t_h = time.time()
    # ★ 2026-11-10：把 AI 提升出的部件清单传进去 —— _clean_ghost_parents 据此
    #   认出「parent 指向的是真实部件」而不是「部件名冒充父」，不再清掉链接。
    _cad_infer_hierarchy(parts, (_ai_asms or None),
                         product_no=str(tb_meta.get("drawing_no") or ""),
                         product_name=str(tb_meta.get("name") or ""), log=log)
    print("[cad·计时] 层级推导 _cad_infer_hierarchy %.1fs" % (time.time() - _t_h))
    # ② 件号球标三段绑定回填规格：球标序号 ↔ 明细表序号 ↔ 引线箭头 ↔ 轮廓。
    #   比名称抠数字可靠一个量级 —— 图号里的数字是订单流水号，不是尺寸。
    _t_b = time.time()
    _cad_bind_balloons(parts, l2.get("leaders") or [], l2.get("texts") or [],
                       l2.get("dims") or [], l2.get("contours") or [], log=log)
    print("[cad·计时] 球标绑定 _cad_bind_balloons %.1fs" % (time.time() - _t_b))
    # ★ 2026-11-19：层级推导 + 球标回填规格 → 落 parent/spec 变化
    try:
        _rl.diff("cad.hierarchy", _parts_before_hier, parts,
                 note="层级推导(_cad_infer_hierarchy) + 球标绑定(_cad_bind_balloons)")
    except Exception:                                     # noqa: BLE001
        pass
    _parts_before_mat = [dict(p) for p in (parts or []) if isinstance(p, dict)]
    # ★ 2026-11-20（用户实报「水曲柳/南洋金檀木胡桃色在 CAD 里没找到对应文字」）：
    #   先把 AI 拼出来、图面没有整串的材质拆回原文（基材 + 饰面），
    #   再进材质归组；否则会凭空拆出第二条外购材料行。
    _t_mt = time.time()
    try:
        _nmtex = _verify_material_texts(parts, l2, log)
        if _nmtex:
            print("[cad·计时] 材质原文校验 %d 行" % _nmtex)
    except Exception as _mtx:                             # noqa: BLE001
        log.append("[cad·材质原文] 校验失败（不阻断）：%s: %s"
                   % (type(_mtx).__name__, str(_mtx)[:100]))
    # 物料主档自动建档：缺密度/计量单位时写回数据库（用户口径「缺数据就自行插入数据库」）。
    #   必须在材质归组**之前** —— 归组后的材料行要按 kg 计量才能几何量算。
    _t_mm = time.time()
    _m.ensure_material_master(parts, log)
    print("[cad·计时] 物料主档建档 ensure_material_master %.1fs" % (time.time() - _t_mm))
    # 统一走一次材质归组（组合材质串拆分 / 外购材料挂部件下 / 部件用量取整 / 本体提升）
    _t_am = time.time()
    parts = _merge_mirror_doors(parts, log)
    parts, assemblies = _m._attach_materials_to_parts(parts, log)
    # ★ 2026-11-10：AI 结构部件与材质归组产生的部件合并（按名字去重，不造第二层）。
    #   ⚠ 必须**AI 结构行优先**：材质归组按 parent 也会生成同名的「壁龛主体」，
    #   但那条没有 product/图号归属，会在下方 orphan assembly 清理里被当孤儿丢掉；
    #   若先放它再把 _ai_structural 那条去重掉，整条部件又归零（实测踩过）。
    if _ai_asms or _text_asms:
        from backend.cad_ai import merge_structural_assemblies
        assemblies = merge_structural_assemblies(
            list(_ai_asms or []) + list(_text_asms or []), assemblies)
    print("[cad·计时] 材质归组 _attach_materials_to_parts %.1fs" % (time.time() - _t_am))
    # ★ 2026-11-19：材质归组会新增「材料行」并改 make_type/工序归属 → 变更全落盘
    try:
        _rl.diff("cad.materials", _parts_before_mat, parts,
                 note="材质归组(_attach_materials_to_parts)；a 侧含新增材料行")
    except Exception:                                     # noqa: BLE001
        pass
    # ===== ★ 2026-10-29（用户口径：没明细栏就得判断图纸是不是产品总装图）=====
    #   逐帧 VLM 判出「N 张图框 = N 个产品」后，可能出现两种残局：
    #     · 某个总装图 VLM 一个构件都没读出（模型漏读/渲图失败/超时）；
    #     · 该框只有并入的下级图，本身没产出。
    #   旧行为：这个产品在 build_tree 里没有 product_prefix 分组 → **整产品凭空消失**
    #   （实测无锡26040271 门单：4 张总装图只剩 2 个，主卫/次卧不见了）。
    #   现在：补一条**部件口占位行**让它在 BOM 里露脸、可被人工补录。
    #   为什么放 assemblies 而不是 parts（实测两者金额都是 0，但形态差别很大）：
    #     放 parts → 与产品同名子节点重复一层 + 触发「缺物料[]」假缺口 + 幽灵工序；
    #     放 assemblies → 走 build_asm 累加（下属 0 件 = 0 元），节点干净、零缺口、零工序，
    #     且 _group_root_make_type 按部件表分支返回「自制」，不会被误判外购成品。
    #   铁律：占位行不带任何材料/工序 → 金额恒 0，绝不静默估价，只做「此处有产品待补」。
    # ===== ★ 2026-10-29 双路产品级 assembly 占位 =====
    #   路径 A（VLM 覆盖）：use_ai=True 时 _pmeta 已由逐帧 VLM 判出「N 张图框=N 个产品」，
    #     _frame_placeholder_rows 补占位行让总装图（VLM 0 构件）也能在 BOM 里露脸。
    #   路径 B（非 AI 也必须工作）：直接从 parts.product 分组 + tb_meta.product_tree 查产品名
    #     补产品级 assembly 占位 —— 保证即便没走 VLM，cad_parser 已判出的 4 个图框也能被 build_tree
    #     分组展示，绝不会再出现「无锡26040271 4 图框只出 1 个产品」的退化。
    _new_assemblies = list(assemblies or [])
    if _pmeta:
        _ph = _frame_placeholder_rows(_pmeta, parts, _new_assemblies)
        if _ph:
            _new_assemblies.extend(_ph)
            log.append("[cad·AI] ★ 总装图 0 构件 → 补 %d 条产品占位行（金额 0，待人工补录）：%s"
                       % (len(_ph), "、".join(p["name"] for p in _ph[:10])))

    # 路径 B：parts.product 字段直接分组 → 产品级 assembly 占位
    _ptree = (tb_meta or {}).get("product_tree") or []
    _pt_map = {str(p.get("drawing_no") or "").strip(): p for p in _ptree
               if isinstance(p, dict) and str(p.get("drawing_no") or "").strip()}
    _prod_group = {}
    for p in parts:
        _pk = str(p.get("product") or p.get("product_prefix") or "").strip()
        if _pk:
            _prod_group.setdefault(_pk, []).append(p)
    # 已经被路径 A 补过的图号不再补（避免重复 product 节点）
    _aids = {str(a.get("product") or a.get("part_no") or "").strip()
             for a in _new_assemblies if a.get("_frame_placeholder")}
    _ph2 = []
    for _pid in sorted(_prod_group.keys()):
        if _pid in _aids:
            continue
        _lbl = (_pt_map.get(_pid) or {}).get("name") or _pid
        _ph2.append({
            "name": _lbl, "part_no": _pid, "qty": 1, "parent": "",
            "product_prefix": _pid, "product": _pid, "product_name": _lbl,
            "level": 1, "node_type": "P", "make_type": "自制",
            "material": "", "spec": "", "unit": "套", "usage_unit": "套",
            "process_basis": "cad图框判定",
            "processes": [],
            "_frame_placeholder": True,
            "detail": "cad_parser 判为产品总装图（%d 个部件），已由 cad_recognize 图框几何补强填充"
                      % len(_prod_group[_pid]),
        })
    if _ph2:
        _new_assemblies.extend(_ph2)
        log.append("[cad·图框] ★ parts.product 分组 → 补 %d 条产品 assembly 占位（非 AI 路径）：%s"
                   % (len(_ph2), "、".join(p["name"] for p in _ph2)))

    # 清理 orphan assemblies（无 product 归属也无 parent，且是旧材质分层残留）
    _valid_prods = set(_prod_group.keys()) | {str(a.get("product") or "").strip()
                                              for a in _new_assemblies if a.get("_frame_placeholder")}
    _cleaned = []
    for a in _new_assemblies:
        if a.get("_frame_placeholder"):
            _cleaned.append(a); continue
        # ★ 2026-11-10：AI 层级契约提升的部件没有 product/图号归属，但它是模型
        #   显式给出的结构节点，不是「旧材质分层残留的孤儿」——不得按孤儿丢弃，
        #   否则 275G11C18 的「壁龛主体」在这里又被清掉、部件重新归零。
        if a.get("_ai_structural"):
            _cleaned.append(a); continue
        # ★ 2026-11-28：普通文字明细表补出的子装配也是图纸明写的结构节点
        #   （BTT1174-15 楼梯），不是旧材质分层残留；不得按孤儿丢弃。
        if a.get("_text_table"):
            _cleaned.append(a); continue
        _ap = str(a.get("product") or a.get("product_prefix") or "").strip()
        if _ap and _ap not in _valid_prods and a.get("parent"):
            # parent 指向 parts 里有 product 的部件 → 让它继续挂着，parent 会带上产品归属
            _cleaned.append(a); continue
        if not _ap and not a.get("parent") and not a.get("product_prefix"):
            # 完全孤儿（parent='' product=''）→ 看 part_no 能不能在 parts 里找到归属
            _pkey = str(a.get("part_no") or "").strip()
            _find = next((p for p in parts
                          if str(p.get("part_no") or "").strip() == _pkey), None)
            if _find:
                a["product"] = _find.get("product") or ""
                a["product_prefix"] = _find.get("product_prefix") or a["product"]
            else:
                # 真孤儿，丢掉，让 build_tree 别冒出幽灵顶层
                log.append("[cad·清理] orphan assembly 丢弃（part_no=%s）：%s"
                           % (_pkey, a.get("name")))
                continue
        _cleaned.append(a)
    assemblies = _cleaned
    if tb_meta.get("drawing_no"):
        log.append(f"[cad] 标题栏图号 {tb_meta.get('drawing_no')}｜名称 "
                   f"{tb_meta.get('name','')}｜材料 {tb_meta.get('material','')}"
                   f"｜表面处理 {tb_meta.get('surface_treatment','')}")
    _n_part = _count_rows(parts)[0]
    log.append(f"[cad] 合计 {_n_part} 个部件（含 {len(assemblies or [])} 个装配结构；"
               f"矢量 {len(attr_parts)} + AI {len(ai_parts)}）")
    _pg("rules", 1.0, extra="（%d 部件，含 %d 装配结构）"
          % (_n_part, len(assemblies or [])))
    print("[cad·计时] cad_recognize 全程 %.1fs（%d 部件，含 %d 装配结构）"
          % (time.time() - _t0, _n_part, len(assemblies or [])))

    # ★ 2026-10-29 make_type 归一化兜底 —— AI 偶回英文（self/purchase/buy/custom...），
    # 下游只认「自制」/「外购」中文。这里一刀切映射，避免散落在各入口。
    _MT_SELF = {"self", "自制", "custom", "fabricated", "in-house", "selfmade", "custom-made"}
    _MT_BUY  = {"purchase", "外购", "buy", "purchased", "outsourced", "off-the-shelf", "otc"}
    _mt_fix = 0
    for _p in (parts or []):
        _v = str((_p.get("make_type") or "")).strip().lower()
        if _v in _MT_SELF and _v not in ("自制",):
            _p["make_type"] = "自制"; _mt_fix += 1
        elif _v in _MT_BUY and _v not in ("外购",):
            _p["make_type"] = "外购"; _mt_fix += 1
    if _mt_fix:
        log.append(f"[cad] make_type 归一化：{_mt_fix} 处英文→中文")

    # ★ 2026-11-16：部件 → 产品归属打标（必须在所有取数路径汇合之后、返回之前）。
    #   板件标注/图框几何/AI 补全都不写 product_prefix → build_tree 只出 1 个产品。
    _parts_before_final = [dict(p) for p in (parts or []) if isinstance(p, dict)]
    try:
        _tag_parts_by_frame(parts, tb_meta, log, assemblies=assemblies)
        parts = _dedup_parts_in_product(parts, log)
        # ★ 2026-11-20：产品归属打标后才拿得到 frame_idx。非 AI 路径的产品占位行是在
        #   _assign_product_specs() 之后才补进 assemblies 的，这里再落一次三视图 W×D×H；
        #   第一次已落值的行 spec 非空，本函数只补空、不覆盖，合成柜体行也不会重复。
        _pdims = (l2 or {}).get("product_dims") or []
        if _pdims:
            _assign_product_root_specs(
                parts, assemblies, _pdims,
                (tb_meta or {}).get("product_tree") or [],
                product_name=str((tb_meta or {}).get("name") or ""), log=log)
        # ★ 2026-11-28：三视图没有闭合时，主图文字「組立尺寸」是产品根的最后权威。
        #   放在三视图之后 = 文字整体尺寸覆盖局部/轮廓推测值。
        _apply_overall_dims_from_text(
            parts, assemblies, (l2 or {}).get("texts") or [],
            str((tb_meta or {}).get("name") or ""),
            str((tb_meta or {}).get("root_code") or
                (tb_meta or {}).get("code") or ""), log)
        # ★ 2026-11-20（用户口径「其他板件的尺寸也要解析出来，图上没有的数字不许进 BOM」）：
        #   AI 写的 590×451 这类无出处尺寸不能留。用前视/俯视的**标注 + 轮廓**确定性
        #   回填板件规格：标注对齐的轴取标注值，只有轮廓的轴打「需复核」，
        #   量不到的轴留「待补」（绝不拿产品外廓或 AI 数字凑第三维）。
        try:
            # ★ 2026-11-25（用户口径「图纸都标了尺寸却没识别、攻破尺寸障碍」）：
            #   ① ezdxf 只产 polylines（无 contours 键）→ 闭合多段线转 bbox 轮廓再喂；
            #   ② 文字规格（件名：长×宽×厚=N PCS）走通用通道，装配图也能补尺寸。
            from backend.cad_board_dims import (
                contours_from_polylines as _cfp,
                resolve_board_dims as _rbd)
            _cons = (l2 or {}).get("contours") or _cfp(l2 or {})
            _rbd(parts, _cons, (l2 or {}).get("dims") or [], _pdims,
                 texts=(l2 or {}).get("texts") or [], log=log)
        except Exception as _rbd_e:                          # noqa: BLE001
            log.append("[cad·板件尺寸] 确定性回填跳过（%s: %s）"
                       % (type(_rbd_e).__name__, str(_rbd_e)[:80]))
    except Exception as _tpf_e:                            # noqa: BLE001
        log.append("[cad] 部件产品归属打标失败（不阻断）：%s: %s"
                   % (type(_tpf_e).__name__, str(_tpf_e)[:80]))

    # 缺面判断依据项目明确配置的 expected_faces；没有配置时仅报告已观察到的面。
    from business_logic.biz_cad_bom_quality import face_coverage
    tb_meta = face_coverage(tb_meta, log)

    # 所有取数/去重完成后统一校验；报告与原文进入持久化扩展列，沿用旧返回签名。
    # ★ 2026-11-23（用户口径「CAD SelectSimilar」）：同块/同形轮廓只标一处时，
    #   按 CAD 同类对象计数补数量；只补空/待确认，已有数量不覆盖，仍标复核。
    try:
        from business_logic.biz_cad_similar import apply_select_similar
        parts = apply_select_similar(parts, l2 or {}, log)
    except Exception as _ss_e:                             # noqa: BLE001
        log.append("[cad·SelectSimilar] 跳过（%s: %s）"
                   % (type(_ss_e).__name__, str(_ss_e)[:80]))
    from business_logic.biz_cad_bom_quality import validate_parts, drawing_quality
    parts, quality_report = validate_parts(parts)
    _cad_mark_confidence(parts, log)
    quality_report["review_rows"] = sum(bool(p.get("need_review")) for p in parts)
    quality_report["checks_passed"] = quality_report["checks_passed"] and not quality_report["review_rows"]
    quality_report, tb_meta = drawing_quality(quality_report, res, tb_meta)
    log.append("[cad·质量] %d 行，%d 行待复核；字段检查通过=%s；尚未生产审核"
               % (len(parts), quality_report["review_rows"], quality_report["checks_passed"]))
    # ★ 2026-11-20（用户实报：「类型都没取到」「图号应该都是一个」）：
    #   ① 类型只按 goods_sort（ERP 类别树）落 sort_code，取不到落该货品类型根类别，
    #      不跨类型匹配；产品/材料/部件三类都非空。
    #   ② 单产品图框的全部行共用标题栏图号（写 drawing_no，不动 part_no 行键）。
    try:
        from business_logic.biz_erp_types import assign_erp_types, unify_single_drawing_no
        _ptree_final = (tb_meta or {}).get("product_tree") or []
        _pname_final = str((tb_meta or {}).get("name") or "").strip()
        if isinstance(tb_meta, dict) and not tb_meta.get("file"):
            tb_meta["file"] = str(path or "")
        assign_erp_types(parts, assemblies, product_name=_pname_final,
                         product_tree=_ptree_final, log=log)
        # ★ 2026-12-02（用户实报「图号跟图纸图片对不上」）：行图号必须以**帧图号**为准。
        #   这里只读缓存（出图时已落库），不重跑文字投票/VLM，解析主链路零额外成本；
        #   缓存还没生成时返回 [] → 保持原标题栏/文件名口径，不猜。
        _fnos = []
        try:
            from business_logic.biz_frame_map import frame_nos_cached as _fnc
            _fnos = _fnc(path, (tb_meta or {}).get("frames") or [], tb_meta)
        except Exception:                                    # noqa: BLE001
            _fnos = []
        _nd = unify_single_drawing_no(
            parts, assemblies, product_tree=_ptree_final,
            title_drawing_no=str((tb_meta or {}).get("drawing_no") or ""),
            source_file=str((tb_meta or {}).get("file") or path or ""),
            product_name=_pname_final, frame_nos=_fnos)
        if _nd:
            _eff_no = next((str(r.get("drawing_no") or "").strip()
                            for r in list(parts or []) + list(assemblies or [])
                            if isinstance(r, dict) and str(r.get("drawing_no") or "").strip()), "")
            log.append("[cad·图号] 单产品图框：%d 行图号统一为 %s" % (_nd, _eff_no))
    except Exception as _et_e:                                # noqa: BLE001
        log.append("[cad·类型/图号] 落值失败（不阻断）：%s: %s"
                   % (type(_et_e).__name__, str(_et_e)[:80]))
    # ★ 2026-11-25（用户口径「分类/工序/BOM模板只能从 craft_rules 出来」）：
    #   解析落库前的最后一道统一收口：三个字段一律按规则覆盖，规则没命中就清空。
    #   放在 assign_erp_types 之后（此时每行已有 goods_type），本次解析不会再把
    #   AI 工序、封边/备注关键词、旧模板、根级默认模板带进 BOM。
    try:
        from business_logic.bom_rules import apply_rule_fields as _apply_rule_fields
        _n_proc = _n_tpl = 0
        for _r in list(parts or []) + list(assemblies or []):
            if not isinstance(_r, dict):
                continue
            # 分类已由 assign_erp_types 走 _pick_category 规则命中并校验 ERP 类别
            # （剔除类型根）；这里只收口工序 + BOM模板，不再二次覆盖分类编号。
            _w = _apply_rule_fields(_r, clear=True, fields=("process", "template"))
            if "processes" in _w:
                _n_proc += 1
            if "bom_template_code" in _w:
                _n_tpl += 1
        log.append("[cad·规则收口] 工序 %d 行、BOM模板 %d 行（规则未命中即留空）"
                   % (_n_proc, _n_tpl))
    except Exception as _rf_e:                                # noqa: BLE001
        log.append("[cad·规则收口] 跳过（不阻断）：%s: %s"
                   % (type(_rf_e).__name__, str(_rf_e)[:80]))
    # ★ 2026-11-19：最终产出落日志（全链路的收口事件 + 打标/去重/校验的变更）
    try:
        _rl.diff("cad.final.cleanup", _parts_before_final, parts,
                 note="产品归属打标 + 同产品去重 + validate_parts 校验")
        _rl.event("cad.final", outs=dict(_bom_quality(parts),
                                         assemblies=len(assemblies or [])),
                  snapshot={"checks_passed": quality_report.get("checks_passed"),
                            "review_rows": quality_report.get("review_rows")},
                  extra={"note": "cad_recognize 返回值（落库前的最终数据）"})
    except Exception:                                     # noqa: BLE001
        pass
    # ★ 2026-11-20（P0/P3）：BOM 统一契约 —— 每行补 config_id / revision /
    #   bom_source / bom_level / pmi_ref / provenance，并把配置矩阵挂到 tb_meta
    #   供 BOM 页与 ERP/MES 导出使用。失败只记日志，绝不阻断解析。
    try:
        from common.bom_contract import attach_bom_contract
        _cfg_matrix = attach_bom_contract(
            parts, assemblies, tb_meta, source="cad_2d",
            pmi=(tb_meta or {}).get("pmi") if isinstance(tb_meta, dict) else None)
        if isinstance(tb_meta, dict):
            tb_meta["config_matrix"] = [
                {"config_id": k, **v} for k, v in sorted(_cfg_matrix.items())
            ]
        if log:
            log.append("[cad·BOM契约] 配置 %d 个，parts %d / assemblies %d 已补配置/版本/来源/证据链"
                       % (len(_cfg_matrix), len(parts or []), len(assemblies or [])))
    except Exception as _bc_e:                                 # noqa: BLE001
        if log:
            log.append("[cad·BOM契约] 失败（不阻断）：%s: %s"
                       % (type(_bc_e).__name__, str(_bc_e)[:80]))
    return parts, (assemblies or None), log, tb_meta


def cad_multi_product_parts(tb_meta, alias=None, log=None):
    """②d 多产品：一张 DWG 里 N 张图框 → N 份独立 BOM。

    解决的问题（2026-10-10）：旧版把**全图**明细表混在一起聚合，于是
      ① 产品身份被最后一张图框的标题栏覆盖（多产品图纸只认出最后一个）；
      ② 明细表行分不清归属，A 产品的子件算到 B 产品头上；
      ③ 工艺图（-Q 下料 / -ZK 展开）被当成叶子，原材料链断掉。
    现在按 ②d 切好的产品树，逐根产品只吃**自己子树**里的明细表行。

    后处理链与单产品完全一致（确定性主干，不调模型）：
      _cad_parts_from_attrs → _cad_apply_mingxi_rules → _cad_infer_hierarchy
      → ensure_material_master → _attach_materials_to_parts

    返回 [{drawing_no, name, material, surface_treatment, level, node_count,
           parts, assemblies}]；产品树为空 → 返回 []（调用方退化为旧的单产品路径）。
    """
    tree = (tb_meta or {}).get("product_tree") or []
    if not tree:
        return []
    # ★ 2026-10-29 性能优化：函数里 alias + 循环内 ensure_material_master + attach 都调 _engine()
    _m = _engine()
    alias = alias if alias is not None else _m.CONFIG.get("material_alias", {})
    log = log if log is not None else []
    out = []
    # ★ 2026-11-23（第 14 轮审查·契约缺口）：逐产品累计配置矩阵（见下面 attach 注释）
    _matrix_all = {}
    for root in tree:
        # 收集该根产品整棵子树的明细行（各节点只贡献自己那一层，无自引用重复）
        rows, node_count = [], 0

        def _collect(_n):
            nonlocal node_count
            node_count += 1
            rows.extend(_n.get("rows") or [])
            for _c in (_n.get("children") or []):
                _collect(_c)
        _collect(root)

        parts = _cad_parts_from_attrs(rows, alias, log)
        rmeta = {"drawing_no": root.get("drawing_no") or "", "name": root.get("name") or "",
                 "material": root.get("material") or "", "scale": root.get("scale") or "",
                 "version": root.get("version") or "",
                 "process_route": root.get("process_route") or "",
                 "surface_treatment": root.get("surface_treatment") or ""}
        # ★ 2026-11-17（用户口径）：先判有没有明细栏，有才启用明细表规则（同单产品口径）。
        #   判据一次算好，下面混溪规则/备注列规则/无图号规则三处共用同一结论。
        _has_tb2 = _has_bom_table(parts, rmeta=rmeta)
        if not _has_tb2:
            log.append("[cad] 图上没有明细栏（无属性块明细行/文字明细表）→ "
                       "本轮四条明细栏判据全部不启用：图号前缀 / 借用 / 标准件 / "
                       "备注列 / 无图号=外购")
        if rmeta.get("drawing_no"):
            _cad_apply_mingxi_rules(parts, rmeta, log, has_table=_has_tb2)
        # ★ 2026-10-19：备注列 make_type 规则（与单产品路径同口径）
        try:
            from business_logic.biz_make_type_rules import apply_make_type_rules
            _mdb = None
            try:
                from backend.bom_master_data import material_db as _mdb_fn
                _mdb = _mdb_fn()
            except Exception:                            # noqa: BLE001
                pass
            apply_make_type_rules(parts, log=log, mdb=_mdb, has_table=_has_tb2)
        except Exception as _mt_e:                            # noqa: BLE001
            log.append(f"[make_type] 规则引擎异常（不阻断）：{type(_mt_e).__name__}: {_mt_e}")
        # ★ 2026-10-29 外购件确定性补齐 · 挂接点③（图册/多产品/方案总图路径）。
        #   实测 K03：album 已把滑轨/铰链/门吸/玻璃/岩板读成行，但 qty 全空 → 下游
        #   静默按 1 件计价；灯带被 album 显式跳过。这里在 parts 归一化之后做
        #   ① 声明补行 ② 数量校准 ③ 空数量按标准回填（R2b），并就地校准已有行。
        #   必须在 _cad_apply_no_code_buy 之前（补的行也要走「无图号=外购」同口径）。
        try:
            from backend.cad_hardware_rules import ensure_hardware_rows as _ehr
            _txt_hw = [str(x) for x in (root.get("texts") or [])]
            _hw_new = _ehr(parts, _txt_hw, log=log,
                           product_tags={"product_name": rmeta["name"]},
                           conservation=True)
            if _hw_new:
                parts.extend(_hw_new)
                log.append("[cad] 外购件规则为「%s」补 %d 行（图册/多产品路径）"
                           % (rmeta["name"] or rmeta["drawing_no"], len(_hw_new)))
        except Exception as _hwe:                             # noqa: BLE001
            log.append(f"[cad] 外购件补行异常（不阻断）：{type(_hwe).__name__}: {str(_hwe)[:80]}")
        # 同单产品口径：没图号=外购（前提是有明细栏），且在材质归组之前
        _cad_apply_no_code_buy(parts, log,
                               has_table=_has_bom_table(parts, rmeta=rmeta))
        _cad_infer_hierarchy(parts, None, product_no=str(rmeta.get("drawing_no") or ""),
                             product_name=str(rmeta.get("name") or ""), log=log)
        _m.ensure_material_master(parts, log)
        parts = _merge_mirror_doors(parts, log)
        parts, assemblies = _m._attach_materials_to_parts(parts, log)
        # 打产品归属标：缓存命中时（parts 从库里读回、没有 product_tree）靠它还原多产品结构
        # ★ 2026-10-21（图册路径专用，其余多产品图纸行为不变）：图册的 SPU 图号在 5 个规格间
        #   复用（K03QQ3819 同时是 2100/1800/1500/900/600 五个上柜的编码），拿图号当
        #   product_prefix 会被 build_tree 按前缀合并回 1 个产品。这里只打 product_name，
        #   build_tree 的 _grp(pf, pn) 会用 pn 分组 → 40 个「规格×材质」SKU 各自成节点，
        #   也绝不伪造新图号。
        _album_root = bool(root.get("_album_band"))
        for _p in parts:
            _p["_product_no"] = rmeta["drawing_no"]
            _p["_product_name"] = rmeta["name"]
            if _album_root:
                _p["product_prefix"] = ""
                _p["product_name"] = rmeta["name"]
        # 无明细表的产品（单件图，本体即成品）**也要出**，否则一张 DWG 里 13 个产品
        # 只剩 4 个，用户以为解析漏了。用 has_bom=False 标出来，界面显示「无下级明细」。
        # ★ 2026-11-23（第 14 轮审查·P1 契约缺口）：多产品路径的部件行以前**从未**过
        #   common.bom_contract —— cad_recognize 末尾那次 attach 只覆盖「单产品路径」的
        #   parts，而 biz_pdf_pipeline 在 _multi 非空时把 parts 整批换成这里产出的行
        #   （实测 26 张图里 8 张是多产品，见 biz_erp_order_bom 多产品警告注释）
        #   → 落库/导出的行没有 config_id / revision / bom_source / bom_level / pmi_ref /
        #     provenance（BOM 页契约列空白、材料行无从继承、ERP/MES 按 config_id 归集对不上），
        #   而 tb_meta["config_matrix"] 还停留在被丢弃的那批行上。
        #   口径：逐产品 attach —— 标题栏身份用**该产品根**自己的 图号/名称/版本
        #   （本函数的立论就是「每张图框有自己标题栏」，产品身份不能被最后一帧覆盖），
        #   文件级信息（file/文件名/pmi）沿用入参 tb_meta。
        _tb_one = dict(tb_meta) if isinstance(tb_meta, dict) else {}
        _tb_one["name"] = rmeta["name"] or _tb_one.get("name") or ""
        _tb_one["drawing_no"] = rmeta["drawing_no"] or _tb_one.get("drawing_no") or ""
        if rmeta.get("version"):
            _tb_one["version"] = rmeta["version"]
        try:
            from common.bom_contract import attach_bom_contract as _attach_contract
            _mt1 = _attach_contract(
                parts, assemblies, _tb_one, source="cad_2d",
                pmi=_tb_one.get("pmi")
                if isinstance(_tb_one.get("pmi"), (dict, list)) else None)
            for _k, _v in (_mt1 or {}).items():
                _matrix_all[_k] = _v
        except Exception as _bc1_e:                             # noqa: BLE001
            log.append("[cad·BOM契约] 多产品行补契约失败（不阻断）：%s: %s"
                       % (type(_bc1_e).__name__, str(_bc1_e)[:80]))
        out.append({"drawing_no": rmeta["drawing_no"], "name": rmeta["name"],
                    "material": rmeta["material"],
                    "surface_treatment": rmeta["surface_treatment"],
                    "version": rmeta["version"],
                    "level": 0, "node_count": node_count,
                    "has_bom": bool(parts),
                    "parts": parts, "assemblies": assemblies})
    if out and isinstance(tb_meta, dict) and _matrix_all:
        # ★ 2026-11-23：cad_recognize 里写的那次 config_matrix 用的是**单产品路径**的行，
        #   多产品接管 parts 后那批行已被丢弃 → 矩阵必须换成真正落库的这批行，
        #   否则 BOM 页/ERP 导出按 config_id 归集时对不上（biz_pdf_pipeline 配置矩阵页）。
        tb_meta["config_matrix"] = [
            {"config_id": _k, **_v} for _k, _v in sorted(_matrix_all.items())
        ]
    if out:
        _nb = sum(1 for m in out if m.get("has_bom"))
        log.append(f"[cad] 多产品拆分完成：{len(out)} 个产品（{_nb} 个带明细表、"
                   f"{len(out) - _nb} 个为无下级明细的单件图）/ "
                   f"{sum(len(m.get('parts') or []) for m in out)} 个部件")
    return out


def _frame_title_texts(f, texts, pad_x=80.0, pad_y=190.0):
    """图框内文字 + 紧贴图框右/下的标题栏文字（标题栏常画在图框外）。"""
    if not f:
        return []
    try:
        x0, y0 = float(f.get("x0", 0)), float(f.get("y0", 0))
        x1, y1 = float(f.get("x1", 0)), float(f.get("y1", 0))
    except (TypeError, ValueError):
        return []
    out = []
    for t in texts or []:
        if not isinstance(t, dict):
            continue
        p = t.get("pos")
        if not p or len(p) != 2:
            continue
        try:
            x, y = float(p[0]), float(p[1])
        except (TypeError, ValueError):
            continue
        if x0 - 10 <= x <= x1 + pad_x and y0 - pad_y <= y <= y1 + 10:
            out.append(t)
    return out


def _frame_product_label(f, l2, idx):
    """从图框内的文字里抽取产品名（如「二层主卧单开门」）；抽不到用「产品 N」兜底。

    ★ 2026-11-30（SJ酒店1 实测）：标题栏「产品名称 PR.NAME / 床架」画在图框
      右侧外沿，旧版只取框内文字 → 名称落到图面最长句（材料说明/安装提示）。
      现在标题栏身份按「框内 + 右/下外沿」取，图面兜底仍只取框内，避免把
      相邻图例栏的「纹理走向 / 实木」当产品名。
    """
    # ★ 2026-10-29 修复（用户实报：6 个产品里「餐边柜/鞋柜」被叫成
    #   「18硬背板（实木多层贴皮）」）：无图框块图纸的图框是「整张图纸块」，
    #   产品名已由整块识别从图块顶部标题带取到（cad_sheet_frames.title_of，
    #   带停用词/坏字符过滤）—— 这是本图纸**最硬**的身份证据：
    #   比"标题栏猜名字"稳（这类图纸没有正式标题栏），也比模型自己起的名字稳
    #   （模型会把图面上最显眼的板材标注当产品名）。有 title 就直接用。
    if f and f.get("sheet_block"):
        _sb_title = str(f.get("title") or "").strip()
        if _sb_title:
            return _sb_title
    try:
        from backend.cad_frame_role import frame_texts as _in_frame
        from backend.cad_frames import _title_meta_from_texts as _tb_meta
    except Exception:                                        # noqa: BLE001
        _in_frame = _tb_meta = None
    texts = (l2 or {}).get("texts") or []
    pairs = []
    if _in_frame and f:
        pairs = [{"text": s, "pos": [x, y]} for (x, y, s) in _in_frame(texts, f)]
    inside = [p["text"] for p in pairs]
    # ① 标题栏产品身份：先查框内，再查紧贴框右/下的标题栏（最权威：图纸自己填的）
    if _tb_meta and f:
        try:
            _m = _tb_meta(_frame_title_texts(f, texts)) or {}
            _nm = str(_m.get("name") or "").strip()
            if _nm:
                return _nm
        except Exception:                                    # noqa: BLE001
            pass
    if not inside:
        # 旧口径（x/cx/bbox_x）保留一份：别的调用方可能传的是别的文字结构
        for t in texts:
            if not isinstance(t, dict):
                continue
            try:
                tx = float(t.get("x") or t.get("cx") or t.get("bbox_x") or 0)
                ty = float(t.get("y") or t.get("cy") or t.get("bbox_y") or 0)
            except (TypeError, ValueError):
                continue
            x0, y0 = float(f.get("x0", 0)), float(f.get("y0", 0))
            x1, y1 = float(f.get("x1", 0)), float(f.get("y1", 0))
            if x0 - 2 <= tx <= x1 + 2 and y0 - 2 <= ty <= y1 + 2:
                s = str(t.get("text") or t.get("s") or t.get("str") or "").strip()
                if s:
                    inside.append(s)
    if not inside:
        return "产品 %d" % (idx + 1)
    # ② 关键词命中优先（门/卧室/卫生间/书房/客厅/阳台/厨房/移门/垭口…）；限短串避免误吞整段说明
    _kw = ("主卧", "次卧", "主卫", "次卫", "卫生间", "书房", "客厅", "餐厅", "厨房",
           "阳台", "玄关", "卧室", "移门", "垭口", "哑口", "套")
    for kw in _kw:
        for s in inside:
            if kw in s and 1 <= len(s) <= 24:
                return s
    # ③ 最长短串兜底
    cand = [s for s in inside if s and not s.isdigit() and 1 <= len(s) <= 24]
    if cand:
        return max(cand, key=len)
    # ④ 最后手段（★ 用户口径「第N套字眼不该出现」→ 用中性「产品 N」，绝不写「第N套」）
    return "产品 %d" % (idx + 1)


def _vlm_frame_cap():
    """按需出图的框数上限（环境变量可调，默认 24 —— 真多产品图纸实测 ≤ 24 张图框）。"""
    try:
        return max(1, int(str(os.environ.get("CAD_VLM_FRAME_CAP") or "24").strip() or 24))
    except Exception:                                        # noqa: BLE001
        return 24


def _render_record_frame_map(records, selected, all_frames, log):
    """显式将渲染请求下标映射回全量图框，禁止用成功返回的次序猜归属。"""
    def bounds(frame):
        return tuple(float(frame[k]) for k in ("x0", "y0", "x1", "y1"))

    def identity(frame):
        return (str(frame.get("layout") or "Model"), bounds(frame))

    result = {}
    for record in records or []:
        local = record.get("index")
        if not isinstance(local, int) or not 0 <= local < len(selected):
            log.append("[cad] 出图记录缺有效 index，无法确认图框归属")
            continue
        target = selected[local]
        candidates = [i for i, frame in enumerate(all_frames) if frame is target]
        if not candidates:
            candidates = [i for i, frame in enumerate(all_frames)
                          if identity(frame) == identity(target)]
        path = str(record.get("file") or "")
        if len(candidates) == 1 and os.path.isfile(path):
            result[candidates[0]] = path
        elif len(candidates) != 1:
            log.append("[cad] 图框坐标归属不唯一，停止复用该图像")
    return result


def _select_target_frames(frames, products=None, log=None, cap=None, tag=""):
    """★ 2026-11-17 按需出图：只挑「实际要喂给模型的框」，不再全量逐框渲染。

    为什么必须有这一步（用户实报「渲染到第 3/1609 框已耗 271s」）：
      YD108B 这类图纸 detect_frames 会产出 1609 个「图内小板块」框，旧代码在 VLM
      之前把 `_kept`（剔会签后 1609 个）一次性全渲一遍；单框 90~137s ⇒ 40 小时级，
      而模型实际只会拿到几张图（`_SEM_IMG_MAX=4`）。这里改成先算目标框再出图。

    目标框口径（确定性，不猜）：
      ① 有产品归属 → 每个产品的图框（`products[i]["frame"]` / `frame_idx`）；
      ② 没有产品归属（幽灵产品被 >200 框护栏丢弃）→ 按**面积最大**的 N 个框
         （真图纸/整张图纸块一定是最大的那几个；小板块是图内碎块）。
      ③ `len(frames) <= cap` 时原样返回 —— 正常图纸（≤ 24 框）行为零变化。

    返回 (frames 列表, 统计 dict)。统计给日志/埋点用，不含图片。
    """
    _cap = int(cap or _vlm_frame_cap())
    _all = list(frames or [])
    _stat = {"total": len(_all), "cap": _cap, "mode": "all", "kept": len(_all),
             "dropped": 0}
    if not _all or len(_all) <= _cap:
        return _all, _stat
    _idx = set()
    for p in (products or []):
        if not isinstance(p, dict):
            continue
        _fi = p.get("frame_idx")
        if isinstance(_fi, int) and 0 <= _fi < len(_all):
            _idx.add(_fi)
            continue
        _f = p.get("frame") or {}
        try:
            _b = (round(float(_f.get("x0", 0)), 1), round(float(_f.get("y0", 0)), 1),
                  round(float(_f.get("x1", 0)), 1), round(float(_f.get("y1", 0)), 1))
            _lt = str(_f.get("layout") or "Model")
        except Exception:                                    # noqa: BLE001
            continue
        for i, fr in enumerate(_all):
            try:
                if (str(fr.get("layout") or "Model") == _lt
                        and (round(float(fr.get("x0", 0)), 1), round(float(fr.get("y0", 0)), 1),
                        round(float(fr.get("x1", 0)), 1),
                        round(float(fr.get("y1", 0)), 1)) == _b):
                    _idx.add(i)
                    break
            except Exception:                                # noqa: BLE001
                continue
    if _idx:
        _kept = [i for i in sorted(_idx)][:_cap]
        _stat.update(mode="product", kept=len(_kept), dropped=len(_all) - len(_kept))
    else:
        def _area(i):
            fr = _all[i]
            try:
                _w = float(fr.get("x1", 0)) - float(fr.get("x0", 0))
                _h = float(fr.get("y1", 0)) - float(fr.get("y0", 0))
                return abs(_w * _h)
            except Exception:                                # noqa: BLE001
                return 0.0
        _kept = sorted(range(len(_all)), key=_area, reverse=True)[:_cap]
        _stat.update(mode="largest", kept=len(_kept), dropped=len(_all) - len(_kept))
    _out = [_all[i] for i in _kept]
    if log is not None:
        log.append("[cad] 按需出图%s：目标框 %d/%d（跳过 %d 个非目标框；"
                   "判据=%s；CAD_VLM_FRAME_CAP=%d 可调）"
                   % (("（%s）" % tag) if tag else "", len(_out), len(_all),
                      len(_all) - len(_out),
                      "产品图框" if _stat["mode"] == "product" else "面积最大",
                      _cap))
    return _out, _stat


def _frame_roles(frames, l2, log):
    """★ 2026-10-29（用户口径「没明细栏就得判断图纸是不是产品总装图」）：
    逐图框判角色 → [{role, role_cn, is_product, name, evidence}]，与 frames 同长同序。

    明细栏在不在，判据完全不同：
      · 有明细栏 → 明细栏本身就是「这张图描述一个可装配产品」的权威证据（cad_frame_role
        直接返回 assembly，不猜）；
      · 无明细栏 → 只能靠**标题栏身份 + 图面视图构成**判（立面图 + 横剖图 + 竖剖图 = 画的是
        整产品；只有大样/下料视图 = 某个产品的下级，不是独立产品）。
    判定异常绝不阻断解析：全部退化成 unknown（= 每个图框都当产品，与旧行为一致）。
    """
    roles = []
    try:
        from backend.cad_frame_role import classify as _classify
        from backend.cad_frame_role import frame_texts as _in_frame
        from backend.cad_frames import _title_meta_from_texts as _tb_meta
    except Exception as _ie:                                 # noqa: BLE001
        log.append("[cad] 图框角色判定模块不可用（不阻断，按旧口径每个图框都当产品）："
                   "%s: %s" % (type(_ie).__name__, str(_ie)[:80]))
        return [{"role": "unknown", "role_cn": "未判定", "is_product": True,
                 "name": "", "evidence": ["角色判定模块不可用"]} for _ in (frames or [])]
    texts = (l2 or {}).get("texts") or []
    try:
        _max_area = max((abs(float(f.get("x1", 0)) - float(f.get("x0", 0)))
                         * abs(float(f.get("y1", 0)) - float(f.get("y0", 0)))
                         for f in (frames or [])), default=0.0)
    except Exception:                                        # noqa: BLE001
        _max_area = 0.0
    for idx, f in enumerate(frames or []):
        try:
            inside = [{"text": s, "pos": [x, y]} for (x, y, s) in _in_frame(texts, f)]
            # 标题栏可能画在图框右侧/下方外沿（SJ酒店1 的「产品名称PR.NAME」
            # 就在图面框外 9 单位）；只给身份判定用，视图证据仍取框内，
            # 避免相邻图例栏的「剖面及填充说明」把产品判成 detail。
            meta = _tb_meta(_frame_title_texts(f, texts)) or {}
            # 极小图框 + 图例词 = 标题条/材料说明栏：不能从旁边大图的标题栏
            # 继承产品名/图号，否则会被判成产品（SJ酒店1 的 46×83 图例条）。
            _joined_in = "".join(re.sub(r"\s+", "", s) for s in
                                 [p["text"] for p in inside] if s)
            try:
                _fa = abs(float(f.get("x1", 0)) - float(f.get("x0", 0)))\
                    * abs(float(f.get("y1", 0)) - float(f.get("y0", 0)))
            except Exception:                                # noqa: BLE001
                _fa = 0.0
            _legend_like = (_fa > 0 and _max_area > 0 and _fa <= 0.15 * _max_area
                            and any(w in _joined_in for w in
                                    ("图例", "填充说明", "材料说明", "材料表",
                                     "剖面及填充说明", "五金配件说明", "工艺说明")))
            if _legend_like:
                meta = _tb_meta(inside) or {}
            # ★ 2026-10-29（无图框块图纸）：这类图纸没有正式标题栏，产品名由
            #   「整张图纸块」从图块顶部标题带取（f["title"]）。它是真实身份证据，
            #   必须交给 classify —— 否则每一框都因「无标题栏身份」判成「未判定」，
            #   日志刷一屏「角色判定：未判定」，用户看到的就是「角色判断失败」。
            _sb_title = (str(f.get("title") or "").strip()
                         if (f or {}).get("sheet_block") else "")
            # 图块标题优先于标题栏猜测（与 _frame_product_label 同口径：这类图纸的
            # 标题栏猜测会把板材标注当产品名）。
            r = _classify(frame=f, texts=inside,
                          name=_sb_title or str(meta.get("name") or "").strip(),
                          drawing_no=str(meta.get("drawing_no") or ""))
            if _sb_title:
                try:
                    r.setdefault("evidence", []).append(
                        "整张图纸块标题「%s」（无图框块图纸，按整块识别）" % _sb_title)
                except Exception:                            # noqa: BLE001
                    pass
        except Exception as _e:                              # noqa: BLE001
            r = {"role": "unknown", "role_cn": "未判定", "is_product": True,
                 "name": "", "evidence": ["判定异常：%s" % type(_e).__name__]}
        roles.append(r)
        log.append("[cad] 图框 %d 角色判定：%s%s｜%s"
                   % (idx + 1, r.get("role_cn"),
                      ("（名称 %s）" % r["name"]) if r.get("name") else "",
                      "；".join(r.get("evidence") or []) or "无证据"))
    return roles


def _frame_placeholder_rows(products_meta, parts, assemblies):
    """★ 2026-10-29（用户口径：没明细栏就得判断图纸是不是产品总装图）· 后半段。

    逐帧 VLM 判出「N 张图框 = N 个产品」后可能出现残局：某个总装图**一个构件都没读出**
    （模型漏读 / 渲图失败 / 超时），或该框只是并入别的产品的下级图本身没产出。
    旧行为：这个产品在 build_tree 里没有 product_prefix 分组 → **整产品凭空消失**
    （实测无锡26040271 门单：4 张总装图只剩 2 个，主卫/次卧不见了）。
    现在：给它补一条**部件口占位行**，让产品在 BOM 里露脸、可被人工补录。

    为什么放 assemblies 而不是 parts（两种都实测过，金额都是 0，形态差别很大）：
      放 parts → 与产品同名的子节点重复一层 + 触发「缺物料[]单价/密度」假缺口
                 + 幽灵工序「激光切割×1」；
      放 assemblies → 走 build_asm 累加（下属 0 件 = 0 元），节点干净、零缺口、零工序，
                 且 bom_tree._group_root_make_type 按部件表分支返回「自制」，
                 不会被误判成外购成品。
    铁律：占位行不带材料、不带工序 → 金额恒 0，绝不静默估价，只表达「此处有产品、待补」。

    已有真实行的产品不补（判据：该 product_prefix 下已有部件，或部件表里已有同号行）。
    """
    out = []
    _parts = list(parts or [])
    _asms = list(assemblies or [])
    for m in (products_meta or []):
        if int(m.get("parts") or 0) > 0:
            continue                            # 读出构件的产品已有真实行，不占位
        pid = str(m.get("product_prefix") or "").strip()
        lbl = str(m.get("product_name") or pid or "").strip()
        if not pid or not lbl:
            continue
        if any(str(x.get("product_prefix") or "").strip() == pid for x in _parts) \
                or any(str(x.get("part_no") or "").strip() == pid for x in _asms):
            continue                            # 该框已有真实行（例：只读出部件没读出部件）
        out.append({
            "name": lbl, "parent": "", "qty": 1, "make_type": "自制",
            "material": "", "spec": "", "unit": "套", "usage_unit": "套",
            "part_no": pid, "level": 1, "node_type": "P",
            "product_prefix": pid, "product": pid, "product_name": lbl,
            "frame_idx": m.get("frame_idx"),
            "_frame_placeholder": True,
            "detail": "图框判定为%s；VLM 未读出下级构件 → 待人工补录"
                      % (m.get("role_cn") or "产品总装图"),
        })
    return out


def _name_key(s):
    """名称归一键（只用于「是不是同一个名字」判定）：去空白/换行/全角空格。"""
    return re.sub(r"[\s\u3000]+", "", str(s or ""))


def _drop_non_component_rows(parts, asms, label, other_labels, log=None):
    """剔掉「不是这个产品的部件」的行 —— 逐帧 VLM 特有的一类脏数据。

    ★ 2026-10-29（用户实报：6 个产品里两个叫成板材名、主卧柜下挂了个空部件「次卧衣柜」）：
      模型读完一张图会顺手输出多类**不属于部件**的行：
        ① **产品自建行**：name 就是产品名本身（「餐边柜」）—— 与 BOM 的产品节点重复；
        ② **隔壁产品引用**：图面写着别的产品名（「次卧衣柜」），模型当成一个部件 →
           实测主卧柜下多出一个「次卧衣柜」部件；
        ③ **空名字行**：没有名称的残行，界面上一行空白；
        ④ **虚假部件名**：name == part_no 且 parent 为空 → 模型把 CAD 列名（附件/门板/图号/名称/规格…）
           或子件名直接抄成了部件名，真部件总有一个像 GEN-01 / A1 这样的图号，
           不会拿自己的名字当图号。剔掉后，挂在它名下的部件重定向到产品根；
        ⑤ **表头列名部件**：name 是 CAD 明细表的表名/列名（门板/附件/数量/备注/图号/名称/规格…），
           这些词不可能是真部件（本函数内置表头词表，不用 cad_sheet_frames._TITLE_STOP ——
           那张表还含柜体/背板/层板等真实部件名）。

    判据保守：只按「名字完全相同」剔（去空白/换行/全角空格后），不做模糊匹配——
    名字不同的行一律保留（宁可留一行错的让人改，也不误删真部件）。

    返回 (parts, asms)，就地不改原列表。
    """
    # CAD 明细表列名/表名 —— 这些词不可能是真部件/产品名
    # ★ 不直接复用 cad_sheet_frames._TITLE_STOP：那是「产品名不可能长这样」的词表，
    #   里面混了大量**真实部件名**（柜体/背板/层板/立板/收口/踢脚/见光/拉手/铰链…），
    #   套到这里会把 VLM 输出的真解部件「柜体」当表头剔掉（测试也按保留断言）。
    _CAD_HEADER_WORDS = ("门板", "附件", "造型", "颜色", "材质", "数量", "备注", "说明",
                         "图号", "比例", "名称", "尺寸", "序号", "高度", "宽度", "深度",
                         "厚度", "规格", "顶视", "底视", "正视", "侧视", "剖视", "大样",
                         "节点", "平面", "立面", "剖面")
    _CAD_HEADER_SET = {str(x).strip() for x in _CAD_HEADER_WORDS}

    _self = _name_key(label)
    _others = {_name_key(x) for x in (other_labels or []) if _name_key(x)}
    _others.discard(_self)

    # ---- 第一步：识别并剔除虚假部件 ----
    # 虚假部件特征：
    #   a) name == part_no（拿自己名字当图号） AND parent 为空（被当成产品根但不是真产品）
    #   b) name 是 CAD 表头列名（附件/数量/备注/图号/名称/规格…）
    # 真部件如 "主卧L型衣柜" pn="GEN-01" —— name != pn；真产品如 "主卧L型衣柜" —— name != pn。
    _fake_asm_names = set()
    _filtered_asms = []
    n_fake = 0
    for a in (asms or []):
        _nm = str(a.get("name") or "").strip()
        _pn = str(a.get("part_no") or "").strip()
        _par = str(a.get("parent") or "").strip()
        _is_fake = False
        # 判据 a：name == pn 且 parent 为空
        if _nm and _pn and _nm == _pn and not _par:
            _is_fake = True
        # 判据 b：name 是 CAD 表头列名（且 parent 为空 → 不可能是某个真实部件的子部件）
        if _nm and _nm in _CAD_HEADER_SET and not _par:
            _is_fake = True
        if _is_fake:
            _fake_asm_names.add(_nm)
            n_fake += 1
        else:
            _filtered_asms.append(a)

    # ---- 第二步：过滤部件（原有三规则 + 虚假部件名）----
    def _keep_asm(rows):
        out, n_empty, n_self, n_cross, n_header = [], 0, 0, 0, 0
        for r in (rows or []):
            k = _name_key(r.get("name"))
            if not k:
                n_empty += 1
                continue
            if _self and k == _self:
                n_self += 1
                continue
            if k in _others:
                n_cross += 1
                continue
            if k in _fake_asm_names:
                n_header += 1
                continue
            out.append(r)
        return out, n_empty, n_self, n_cross, n_header

    # ---- 第三步：过滤部件（同样规则 + parent 重定向）----
    def _keep_part(rows):
        out, n_empty, n_self, n_cross = [], 0, 0, 0
        for r in (rows or []):
            k = _name_key(r.get("name"))
            if not k:
                n_empty += 1
                continue
            if _self and k == _self:
                n_self += 1
                continue
            if k in _others:
                n_cross += 1
                continue
            out.append(r)
        return out, n_empty, n_self, n_cross

    parts_kept, n_pe, n_ps, n_pc = _keep_part(parts)
    asms_kept, n_ae, n_as, n_ac, n_ah = _keep_asm(_filtered_asms)

    # ---- 第四步：把挂在虚假部件下的部件 parent/source 重定向 ----
    n_redirect = 0
    for p in parts_kept:
        _par = str(p.get("parent") or "").strip()
        _src = str(p.get("source") or "").strip()
        if _par in _fake_asm_names:
            p["parent"] = ""
            n_redirect += 1
        if _src in _fake_asm_names:
            p["source"] = ""
        # 子件名本身就是虚假部件名（如子件 name="附件"）→ 整条子件丢弃
        _pnk = _name_key(p.get("name"))
        if _pnk in _fake_asm_names:
            p["_skip"] = True

    parts_kept = [p for p in parts_kept if not p.get("_skip")]

    # ---- 第五步：同产品下重名部件去重（保留 product_name 完整的那条）----
    # ★ 2026-10-30 去重键必须带 product_prefix —— 不同产品的同名部件
    #   （GEN-01 的"柜体" vs GEN-03 的"柜体" vs GEN-05 的"柜体"）以前只按
    #   (name, parent) 判重 → 跨产品同名被合并掉，只剩 GEN-01 那一份，
    #   GEN-03/05 部件表空 → 产品在 BOM 树上消失。
    _seen = {}
    for i, p in enumerate(parts_kept):
        _pfx = str(p.get("product_prefix") or p.get("product") or "").strip()
        _key = (_pfx,
                _name_key(p.get("name")),
                str(p.get("parent") or "").strip())
        _has_pnm = bool(str(p.get("product_name") or "").strip())
        if _key in _seen:
            prev_i = _seen[_key]
            prev = parts_kept[prev_i]
            prev_has_pnm = bool(str(prev.get("product_name") or "").strip())
            # 谁有 product_name 就保留谁；新老都有或都没有 → 保留先出现的（丢弃新的）
            if _has_pnm and not prev_has_pnm:
                parts_kept[prev_i] = None   # 老的没 pnm → 丢弃老的，保留新的
                _seen[_key] = i
            else:
                parts_kept[i] = None        # 老的有 pnm 或同级 → 丢弃新的
        else:
            _seen[_key] = i
    parts_kept = [p for p in parts_kept if p is not None]

    # ---- 汇总日志 ----
    if log is not None:
        try:
            _msgs = []
            if n_ps or n_as:
                _msgs.append("产品自建行 %d" % (n_ps + n_as))
            if n_pc or n_ac:
                _msgs.append("别的产品名 %d" % (n_pc + n_ac))
            if n_pe or n_ae:
                _msgs.append("空名字 %d" % (n_pe + n_ae))
            if n_ah or n_fake:
                _msgs.append("虚假部件 %d（%s）" % ((n_ah + n_fake),
                             "、".join(sorted(_fake_asm_names)) if _fake_asm_names else "header列名"))
            if n_redirect:
                _msgs.append("重定向父件 %d" % n_redirect)
            if _msgs:
                log.append("[cad] 逐帧 VLM 产品「%s」剔除非部件行（脏数据清理）：%s"
                           % (label, "；".join(_msgs)))
        except Exception:
            pass

    return parts_kept, asms_kept


_ENRICH_LIST_KEYS = ("unit_fixes", "price_fixes", "bought_price_fixes",
                     "spec_translations", "part_enrich",
                     "purchased_items")


def _merge_ai_enrich(enriches, log=None):
    """合并多个产品各自返回的 enrich（同一次调用里的数据补全段）。

    逐帧 VLM 每产品调一次模型，每次都顺带产出 enrich（规格/单位/单价/技术要求）。
    这里把 N 份合成一份交给下游 _apply_gap_fix / _apply_frame_enrich —— 补缺动作
    因此发生在**同一次调用**内，不再有第二遍读图。

    去重口径：列表项按 JSON 序列化完全相同才合并（同名部件的不同 spec 保留两条，
    由下游按 ref 逐行回填）；requirements / notes 按文本去重。首见优先。
    返回 None = 所有产品都没产出可用内容（上层走旧回退）。
    """
    items = [e for e in (enriches or []) if isinstance(e, dict) and e]
    if not items:
        return None
    out = {}
    for k in _ENRICH_LIST_KEYS:
        seen, rows = set(), []
        for e in items:
            for it in (e.get(k) or []):
                if not isinstance(it, dict) or not it:
                    continue
                try:
                    sig = json.dumps(it, ensure_ascii=False, sort_keys=True, default=str)
                except (TypeError, ValueError):
                    sig = repr(it)
                if sig in seen:
                    continue
                seen.add(sig)
                rows.append(it)
        if rows:
            out[k] = rows
    _req = {"tech_requirements": [], "process_requirements": []}
    for e in items:
        r = e.get("requirements") or {}
        if not isinstance(r, dict):
            continue
        for key in ("tech_requirements", "process_requirements"):
            for x in (r.get(key) or []):
                s = str(x or "").strip()
                if s and s not in _req[key]:
                    _req[key].append(s)
    if _req["tech_requirements"] or _req["process_requirements"]:
        out["requirements"] = _req
    _cc = {"purchased_checked": False, "notes": []}
    for e in items:
        c = e.get("completeness_check") or {}
        if not isinstance(c, dict):
            continue
        _cc["purchased_checked"] = bool(
            _cc["purchased_checked"] or c.get("purchased_checked"))
        for n in (c.get("notes") or []):
            s = str(n or "").strip()
            if s and s not in _cc["notes"]:
                _cc["notes"].append(s)
    if _cc["notes"] or _cc["purchased_checked"]:
        out["completeness_check"] = _cc
    if not out:
        return None
    if log is not None:
        _rq = out.get("requirements") or {}
        log.append("[cad] 逐帧 VLM 合并 enrich（同一次调用内完成专家团补缺）："
                   "单位 %d · 单价 %d · 部件补全 %d · 图纸要求 %d 条"
                   "（工序不由 AI 返回；来自 %d 个产品）"
                   % (len(out.get("unit_fixes") or []),
                      len(out.get("price_fixes") or []) + len(out.get("bought_price_fixes") or []),
                      len(out.get("part_enrich") or []),
                      len(_rq.get("tech_requirements") or [])
                      + len(_rq.get("process_requirements") or []),
                      len(items)))
    return out


def _frame_dims_block(l2, dims_by_frame, fids):
    """本产品这批图框的尺寸证据文本；算不出返回 None（调用方按无尺寸处理）。"""
    if not dims_by_frame:
        return None
    try:
        from backend import cad_ai as _cai
        return _cai._format_frame_dims(dims_by_frame, (l2 or {}).get("dim_chains"), fids)
    except Exception as _fde:                                # noqa: BLE001
        print("[cad] 本框尺寸格式化失败（不阻断）：%s: %s"
              % (type(_fde).__name__, str(_fde)[:80]))
        return None


def _product_context_block(meta, roles, fids, n_imgs, frame_dims=None):
    """逐产品上下文：先说清「这批图都是同一个产品」，再让模型一次输出一套 BOM。

    参数 frame_dims：本产品这批图框**内部**的实测尺寸（文本块，可为 None）。
    ★ 2026-11-17（用户口径「图里的尺寸得让模型抓到」）：逐帧 VLM 每帧吃的是同一份
      全图预构建载荷 —— 1085 个标注被压成 60 个扁平值，模型无从判断哪几个属于
      手上这张图。裁到本产品图框内之后，「本图尺寸」才成为可用证据。
    """
    name = str((meta or {}).get("product_name") or "").strip() or "未命名产品"
    no = str((meta or {}).get("product_prefix") or "").strip()
    lines = ["—— 本批图的产品归属（最高优先级，先看这里）——",
             "随附 %d 张图，**全部属于同一个产品**：产品名「%s」%s"
             % (n_imgs, name, ("，产品图号「%s」" % no) if no else "")]
    if n_imgs == len(fids):
        lines.append("图片与图框一一对应（按随附顺序）：")
        for k, i in enumerate(fids):
            r = roles[i] if i < len(roles) else {}
            tag = "本产品主图" if i == (meta or {}).get("frame_idx") else "并入本产品的下级图"
            lines.append("  · 第 %d 张 = 图框 %d（%s，%s）"
                         % (k + 1, i + 1, (r or {}).get("role_cn") or "未判定", tag))
    else:
        lines.append("图框构成：%s" % "、".join("图框 %d" % (i + 1) for i in fids))
    if frame_dims:
        lines += [
            "",
            "—— 本产品图框内的实测尺寸（从 DIMENSION 直读，只作核对）——",
            frame_dims,
            "用法：上面每个值都是本产品这几张图上**真实量出来**的标注值。"
            "读图时用它们核对构件尺寸（如板长/柜宽/洞口），不要凭空估。",
            "⚠ 但**禁止**把若干尺寸拼接成图上不存在的规格串 —— spec 必须来自图面文字"
            "或块属性里明写的写法（与 dimensions_mm_note 同一铁律）。",
        ]
    lines += [
        "输出要求（违反即判错）：",
        "1) 把这批图当成**同一个产品的一套图纸**，一次性合并输出这一套 BOM —— "
        "同一部件在多张图重复出现时只输出一行（规格取最完整、数量取图上标注值，不重复累加）；",
        "2) 若你输出 level 0/1 的产品/部件行，产品行 name 用「%s」%s；"
        % (name, ("、code 用「%s」" % no) if no else ""),
        "   **不要**把产品名/产品图号写进每个部件的 name/code —— 部件按图面自己的名称/图号写；",
        "3) 不要把「产品本身」当成部件行（level=2）输出，也不要混入不属于本产品的构件；",
        "4) components 与 enrich 都只针对本产品，一次给全。",
    ]
    return "\n".join(lines)


def _vlm_concurrency(cfg=None):
    """逐帧 VLM 的**并发帧数**（算法体检 D3）。

    ★ 2026-11-09（D3 · 串行 12 帧 = 2.8h 静默）：
      旧口径严格串行：12 个产品 × 单帧最坏 1080s ≈ 3h，界面只有一条「模型推理中」。
      帧与帧之间**完全独立**（各自 images + extra_context，共享的只有预构建 payload
      与只读 prepared），天然可并行。
    ★ 2026-11-09（D4 · 并发≠无限）：必须**有界**，原因三条都是实测硬约束：
      ① 本地 vLLM（单卡、默认 `--max-num-seqs` 有限）：并发上去只会排队 + 抢占 KV
         cache，实测反而更慢且易 OOM → 本地端点**强制退化为 1**；
      ② 云端端点按 QPS/TPM 限流：并发超过配额 → 429 轮询重试，比串行更慢；
      ③ 每条在途请求都持有一份图片 base64 payload（逐帧 1 张约 3~6MB），并发 N
         等于 N 份常驻内存。
    取值优先级：显式 env `CAD_VLM_CONCURRENCY` > cfg['vlm']['concurrency'] > 默认。
    默认：本地端点（base_url 指向 127.0.0.1/localhost）→ 1；远程端点 → 3（保守，
    对齐云端常见 TPM 配额；真要大并发让用户显式配)。
    返回 int ≥ 1。
    """
    _raw = None
    try:
        _raw = os.environ.get("CAD_VLM_CONCURRENCY")
    except Exception:                                        # noqa: BLE001
        _raw = None
    if not (str(_raw or "").strip()):
        try:
            _raw = (cfg or {}).get("concurrency")
        except Exception:                                    # noqa: BLE001
            _raw = None
    if str(_raw or "").strip():
        try:
            return max(1, int(float(str(_raw).strip())))
        except (TypeError, ValueError):
            pass
    _base = str((cfg or {}).get("base_url") or "").lower()
    if any(_h in _base for _h in ("127.0.0.1", "localhost", "0.0.0.0", "::1")):
        return 1                       # 本地 vLLM：并发只会抢 KV cache，串行最快
    return 3


def _vlm_dynamic_budget(n_frames, frame_to, concurrency, total_to=0.0):
    """动态 AI 阶段总预算（秒）—— 算法体检 D4。

    ★ 2026-11-09（D4 · 静态预算与并发数打架）：旧口径 `CAD_VLM_TOTAL_TIMEOUT`
      固定 1800s，是按「串行」拍的；一旦并发 3 帧，12 帧的理论耗时 ≈
      ceil(12/3)×1080 ≈ 4320s，1800s 会把**还没轮到的帧**判成总超时跳过
      —— 并发白开，还平白丢部件。
    新口径 = ceil(N/c) × 单帧预算（即真实墙钟上界），再与用户显式配的总预算取小：
      · 用户配了 `CAD_VLM_TOTAL_TIMEOUT` → 那是他的明确意愿（宁缺部件也不等），尊重；
      · 没配 → 用动态值，不因为并发而误杀。
    n_frames    产品/帧数 N
    frame_to    单帧预算（秒）
    concurrency 并发帧数 c
    total_to    用户显式总预算；0/None = 未配置 → 用动态值
    返回 float（秒）；frame_to<=0（不限单帧）→ 返回用户值或 0（不限）。
    """
    try:
        _n = max(0, int(n_frames))
    except (TypeError, ValueError):
        _n = 0
    try:
        _c = max(1, int(concurrency))
    except (TypeError, ValueError):
        _c = 1
    try:
        _ft = max(0.0, float(frame_to or 0.0))
    except (TypeError, ValueError):
        _ft = 0.0
    try:
        _ut = max(0.0, float(total_to or 0.0))
    except (TypeError, ValueError):
        _ut = 0.0
    if _ft <= 0:
        return _ut                        # 单帧不限 → 总预算只能靠用户显式配
    _rounds = (_n + _c - 1) // _c        # ceil(N/c)：真实串行轮数 = 墙钟上界
    _dyn = _rounds * _ft
    if _ut > 0:
        return min(_ut, _dyn)
    return _dyn


def _cad_vlm_per_frame(frames, path, l2, cfg, alias, geom,
                       log, cancel_event=None, file_clue=None,
                       skill_prompt="", confirmed_samples=None, dim_anchors=None,
                       roles=None, progress_cb=None, enrich_out=None,
                       prebuilt_img_by_idx=None, pct_lo=78, pct_span=12):
    """★ 2026-10-28 门单/柜单多产品：逐帧 VLM 读取，每帧部件打 product 标。

    一张 DWG 含 N 张图框（=N 个产品），但图纸无明细栏、部件 100% 来自 VLM。
    整图单次合并调用无法区分「哪些部件属于哪张图框」→ 多产品被合并成 1 个。
    这里逐帧渲染 + 逐帧调 VLM，给每帧产出的部件打 product_prefix / product /
    product_name 标，让下游按图框还原出 N 个独立产品（各自出一张示意图）。

    ★ 2026-10-29（用户口径：没明细栏就得判断图纸是不是产品总装图）：
      「一个图框 = 一个产品」不再无条件成立 —— 由 `roles`（_frame_roles 判出来的
      图框角色）决定哪些图框是**产品**：
        · 产品总装图 / 未判定 → 各自成一个产品（未判定保守当产品，与旧行为一致）；
        · 部件图 / 工艺图 / 纯节点大样图 → **不单独成产品**，读出来的构件
          **就近挂到距离最近的那个总装图产品**下（图不丢、件不丢，只是不再凭空
          多出一个产品）。
      产品名取标题栏「产品名称」（含竖排栏），取不到才退关键词、「第N套」。

    仅对「无明细表的多产品图纸」生效（调用方 cad_recognize 已用 _no_bom_multi 选通），
    其他图纸不走这里，行为不变。

    ★ 2026-10-31（用户口径「vlm 和专家团的功能一起合并给大模型，不是跳过」）：
      每次产品调用都走 cad_merge=True —— 同一次请求里既要 components，也要 enrich
      （工序/规格/单位/单价/技术要求），专家团补缺不再另起一轮读图。
      逐产品上下文（_product_context_block）把「这几张图是同一个产品、一次性合并输出」
      说在前面；各产品返回的 enrich 合并去重后放进 enrich_out["enrich"]。

    返回 (parts, assemblies, products_meta)：
      products_meta = [{product_prefix, product_name, frame_idx, frame, parts,
                        role, role_cn, evidence}]，
      供前端逐产品出图 / 落库分组。parts 全空时返回 ([], [], [])（调用方退回整图合并兜底，不丢件）。
      enrich_out：可选出参 dict；有内容时写入 enrich_out["enrich"]（合并后的补全段）。
    """
    if not frames:
        return [], [], []
    out_parts, out_asms, meta = [], [], []
    _enr_parts = []                        # 各产品本次调用顺带返回的 enrich
    # ★ 2026-10-29 性能优化：函数里 parse_key_of + 逐帧渲染都调 _engine() → 入口缓存
    _m = _engine()
    key = _m.parse_key_of(path)
    contours = (l2 or {}).get("contours") or []
    # ★ 2026-11-17（用户口径「图里的尺寸得让模型抓到」）：把尺寸标注按图框索引一次，
    #   各产品按自己的图框切片。不裁的话每帧看到的都是全图 60 个扁平值，
    #   模型无法判断哪几个属于手上这张图 —— 等于没给尺寸。
    l2 = {**(l2 or {}), "frames": list(frames)}
    _dims_by_frame = {}
    try:
        from backend import cad_ai as _cai
        # 必须传 frames：frame_idx 要与下面 _fids（同一套下标）对齐。
        _dims_by_frame = _cai._index_dims_by_frame(l2, frames)
    except Exception as _die:                                # noqa: BLE001
        _dims_by_frame = {}
        print("[cad] 尺寸按框索引失败（不阻断，退回全图尺寸）：%s: %s"
              % (type(_die).__name__, str(_die)[:80]))

    # ---- 图框 → 产品归属：非产品图框就近并入某个总装图 ----
    roles = list(roles or [])
    while len(roles) < len(frames):
        roles.append({})

    def _center(fr):
        try:
            return ((float(fr.get("x0", 0)) + float(fr.get("x1", 0))) / 2.0,
                    (float(fr.get("y0", 0)) + float(fr.get("y1", 0))) / 2.0)
        except (TypeError, ValueError):
            return (0.0, 0.0)

    _prod_idx = [i for i in range(len(frames))
                 if roles[i].get("is_product", True) is not False]
    if not _prod_idx:                       # 全被判非产品 → 保守回退：每框各自成产品
        _prod_idx = list(range(len(frames)))
        log.append("[cad] ⚠ 图框角色判定把本批图框全判成非产品 → 回退旧口径（每框一个产品）")
    _owner = {}
    for i in range(len(frames)):
        if i in _prod_idx:
            _owner[i] = i
            continue
        cx, cy = _center(frames[i])
        _owner[i] = min(_prod_idx,
                        key=lambda j: ((_center(frames[j])[0] - cx) ** 2
                                       + (_center(frames[j])[1] - cy) ** 2) ** 0.5)
    _by_prod = {j: [] for j in _prod_idx}   # 产品图框 → 实际吃进的图框下标（含并入的）
    for i, j in _owner.items():
        _by_prod.setdefault(j, []).append(i)

    # ★ 2026-10-29（用户口径「如果没有图号，需要命名一个图号然后跟产品上图号对上」）：
    #   标题栏没图号的框 → 按「订单号/文件名编号 + 序号」补一个产品图号（TS2026010312-01…），
    #   补出来的号同时当 product_prefix 用 —— 于是 BOM 树「图号」列显示的是能与图纸核对上的
    #   编号，而不是凭空冒出来的 F0/F1。旧行为保留为兜底：补不到号仍然用 "F%d"。
    #   惰性导入 + 异常兜底：补号模块出问题也不能影响逐帧 VLM（退回 F%d 老口径）。
    _no_by_idx = {}
    _fl = []
    try:
        from backend.cad_drawing_no import frame_texts_of as _fr_txt
        from backend.cad_drawing_no import mint_from_products as _mint_no
        from backend.cad_drawing_no import order_no_from_items as _no_from_items
        _l2_texts = (l2 or {}).get("texts") or []
        _fl = []
        for _i, _f in enumerate(frames):
            _r = roles[_i] or {}
            _in = _fr_txt(_f, _l2_texts, with_pos=True)      # [(x, y, 文本), ...]
            _fl.append({"frame": _f, "texts": [s for (_x, _y, s) in _in],
                        "drawing_no": str(_r.get("drawing_no") or "").strip(),
                        "name": str(_r.get("name") or "").strip(),
                        # 基号：按坐标配对取本框标题栏「订单号/工程编号」的值（图森竖排写法）
                        "order_no": str(_r.get("order_no") or "").strip()
                                    or _no_from_items(_in),
                        "row_count": 0,
                        "is_product": _r.get("is_product", True) is not False})
        _mint_no(_fl, src_path=(file_clue or path or ""), log=log)
        for _i, _q in enumerate(_fl):
            _no_by_idx[_i] = str(_q.get("drawing_no") or "").strip()
    except Exception as _mn_e:                       # noqa: BLE001
        log.append("[cad] 补图号模块不可用（不阻断，产品编号退回 F%%d）：%s: %s"
                   % (type(_mn_e).__name__, str(_mn_e)[:80]))

    _meta_by_prod = {}
    _pid_used = {}
    for idx in _prod_idx:
        f = frames[idx]
        r = roles[idx] or {}
        _base_pid = str(_no_by_idx.get(idx) or "").strip() or ("F%d" % idx)
        _sb_title = (str(f.get("title") or "").strip()
                     if (f or {}).get("sheet_block") else "")
        # 产品名优先级：整张图纸块标题 > 角色判定抽到的标题栏名 > 图面兜底。
        # 图块标题是这张图纸里唯一「系统自己认出来、且不会读错」的名字。
        label = (_sb_title or str(r.get("name") or "").strip()
                 or _frame_product_label(f, l2, idx))
        # ★ 2026-11-30（SJ酒店1 实测）：床架/床头柜同属一张 A3 图纸，标题栏
        #   图号都是 2026-11-06，但它们是**两个产品**。若 product_prefix 直接
        #   复用图号，逐帧 VLM 的两个产品会被 build_tree 合并成一个。前缀按
        #   (图号, 产品名) 唯一化；drawing_no 仍保留真实图号，不伪造。
        _nm_key = re.sub(r"\s+", " ", str(label or "")).strip()
        _pid = _base_pid
        if (_base_pid in _pid_used
                and _pid_used[_base_pid][0] != _nm_key):
            _pid = "%s-%d" % (_base_pid, idx + 1)
        _pid_used.setdefault(_base_pid, (_nm_key, _pid))
        _meta_by_prod[idx] = {"product_prefix": _pid, "product_name": label,
                              "frame_idx": idx, "frame": f, "parts": 0,
                              # 图号 = 补出来的号（有真图号时就是真图号）；generated 标出
                              # 它是系统补的、不是图纸印的，界面/日志要能说清来源
                              "drawing_no": _base_pid,
                              "drawing_no_generated": bool(
                                  (_fl[idx] if idx < len(_fl) else {}).get(
                                      "drawing_no_generated")),
                              "drawing_no_src": str(
                                  (_fl[idx] if idx < len(_fl) else {}).get(
                                      "drawing_no_src") or ""),
                              "role": r.get("role") or "unknown",
                              "role_cn": r.get("role_cn") or "未判定",
                              "evidence": r.get("evidence") or [],
                              "merged_frames": [i for i in _by_prod[idx] if i != idx]}
    for idx in sorted(_owner):
        if _owner[idx] != idx:
            _r = roles[idx] or {}
            log.append("[cad] 图框 %d 判定为%s（%s）→ 不单独成产品，构件并入最近的总装图产品 %s"
                       % (idx + 1, _r.get("role_cn") or "非产品图",
                          "；".join(_r.get("evidence") or []) or "无证据",
                          _meta_by_prod.get(_owner[idx], {}).get("product_name")
                          or "F%d" % _owner[idx]))

    # ★ 2026-10-29 算法优化：payload 预构建 —— 逐帧 VLM N 个产品循环调 ai_semantic，
    # 但 prepared/cfg/geom/skill_prompt/confirmed_samples 完全不变，只有每个产品的
    # images 不同 → payload 每次重算一遍纯属浪费。这里预构建一次 text content，
    # 循环里只换 images + 传预构建 content，省 N-1 次轮廓精简 + 载荷组装 + 重复日志。
    _prebuilt_content, _prebuilt_vision = None, False
    try:
        _cad_mod = _cad_real_mod()
        # ★ 2026-10-31：cad_merge=True → 提示词尾部追加 AI_ENRICH_APPEND，
        #   模型在同一次回答里除 components 外顺带产出 enrich（专家团补缺并入本次调用）。
        _prebuilt_content, _prebuilt_vision = _cad_mod._ai_build_text_content(
            l2, cfg=cfg, known=[],
            cad_merge=True, skill_prompt=skill_prompt,
            confirmed_samples=(confirmed_samples or None),
            use_llm_friendly=bool((cfg or {}).get("use_llm_friendly")),
            has_images=True, log_payload=True,
            vision_primary_override=True)
        log.append("[cad] 逐帧 VLM payload 预构建完成（后续 %d 个产品复用；"
                   "本次调用同时产出 components + enrich）" % len(_prod_idx))
    except Exception as _pb_e:                              # noqa: BLE001
        _prebuilt_content, _prebuilt_vision = None, False
        log.append("[cad] payload 预构建失败（不阻断，逐帧现算）：%s: %s"
                   % (type(_pb_e).__name__, str(_pb_e)[:80]))

    # ★ 2026-10-31（用户口径「这些步骤都应该在 VLM 之前操作」）：**先渲完整批图框**再进循环。
    #   旧写法在产品循环里逐次调 _cad_render_frame_images，于是
    #     · 每个产品都把「细线染色 / 清晰度自适应 / 尺寸块增强 / 虚线加粗 / 包围盒预处理」
    #       整套前奏重跑一遍（实测 A12：1172 图元预处理 7.3s、扫描 13987 个线件、8 框分两批
    #       各烧 342s）；
    #     · 每次只传**子集** → 出图缓存的「帧布局指纹」对不上 → 永不复用，多进程并行也起不来；
    #     · 每次重渲前都要清空出图目录里的 png → 上一产品刚拿到的图被删，最后只剩 4/8 框。
    #   现在渲一次（不传 limit = 全量，落库记录不再带 partial）→ 循环里零渲染，
    #   后面给前端看的「按图框出图」直接命中同一份缓存。
    _img_by_idx = {}
    # 与出图函数同一口径先剔掉会签/签字栏：它不渲图，留着会让按下标回映整体错位
    _kept_all = [i for i in range(len(frames))
                 if not any(k in str((frames[i] or {}).get("name") or "")
                            for k in ("会签", "签字"))]
    # ★ 2026-11-17 按需出图：只渲「目标框」——
    #   产品图框优先（每个产品一张，身份靠标题栏），并入的非产品框次之，
    #   总预算 CAD_VLM_FRAME_CAP（默认 24）。旧写法渲 `_kept_all` 全量，1609 框的
    #   图纸单框 90~137s ⇒ 40 小时级，而模型每个产品只吃 1~2 张图。
    _kept = _kept_all
    _cap_fr = _vlm_frame_cap()
    if len(_kept_all) > _cap_fr:
        _own = [i for i in _kept_all if i in set(_prod_idx)]
        _merged = [i for i in _kept_all if i not in _own]
        _kept = (_own + _merged)[:_cap_fr]
        log.append("[cad] 按需出图（逐帧 VLM）：目标框 %d/%d（产品框 %d + 并入框 %d，"
                   "上限 %d）→ 不再全量逐框渲染"
                   % (len(_kept), len(_kept_all),
                      len([i for i in _kept if i in set(_prod_idx)]),
                      len([i for i in _kept if i not in set(_prod_idx)]), _cap_fr))
    if prebuilt_img_by_idx:
        # ★ 2026-11-09：主流程已在 VLM 之前统一出图，直接复用，零重复渲染
        _img_by_idx = {k: v for k, v in prebuilt_img_by_idx.items()
                       if k in _kept and v and os.path.isfile(v)}
        log.append("[cad] 逐帧 VLM：复用主流程预渲图 %d/%d 框（VLM 之前已出图）"
                   % (len(_img_by_idx), len(frames)))
    _missing_kept = [i for i in _kept if i not in _img_by_idx
                     or not os.path.isfile(_img_by_idx[i])]
    if _missing_kept:
        if progress_cb:
            try:
                progress_cb(pct_lo, "③ AI 逐帧 VLM · 渲 %d 个目标框（按需出图）" % len(_kept))
            except Exception:                                   # noqa: BLE001
                pass
        _t_r0 = time.time()
        _rkw = {}
        if progress_cb:
            _rkw["progress_cb"] = (lambda _d, _t2, _e2, _n2: progress_cb(
                pct_lo, "③ AI 逐帧 VLM · %s" % _n2))
        if cancel_event is not None:
            _rkw["cancel_cb"] = _cx.check_cancelled
        try:
            _cx.check_cancelled()
            _recs_all = _m._cad_render_frame_images(
                path, key, log, frames=[frames[i] for i in _missing_kept], **_rkw) or []
            for _p, _r in enumerate(_recs_all):
                _gi2 = _r.get("index")
                if not isinstance(_gi2, int):
                    log.append("[cad] 出图记录缺少 index，不能按返回顺序猜测图框归属")
                    continue
                if 0 <= _gi2 < len(_missing_kept):
                    _fp = str(_r.get("file") or "")
                    if _fp and os.path.isfile(_fp):
                        _img_by_idx[_missing_kept[_gi2]] = _fp
            log.append("[cad] 逐帧 VLM：出图（染色/增强/裁剪预处理 + 渲染）已在 VLM 之前"
                       "一次做完 → %d/%d 框有图，用时 %.1fs，后续 %d 个产品零渲染"
                       % (len(_img_by_idx), len(frames), time.time() - _t_r0, len(_prod_idx)))
        except InterruptedError:
            raise
        except Exception as _re0:                              # noqa: BLE001
            log.append("[cad] 逐帧 VLM 全量出图失败（不阻断，退回逐产品渲染）：%s: %s"
                       % (type(_re0).__name__, str(_re0)[:80]))

    log.append(f"[cad] 逐帧 VLM 开始：{len(_prod_idx)} 个产品待处理"
               + ("（payload 预构建已完成，后续复用）" if _prebuilt_content else ""))

    # ★ 2026-11-09：AI 调用心跳 —— 旧版单张图一次 ai_semantic 最长可静默 360~840s。
    #   放到工作线程里跑，主线程每 15s 写一条「模型推理中 · 已用 Xs」，
    #   取消/帧超时会**真正打断在途 HTTP 请求**（见下方 D2 修复）。
    def _call_beat(_pct, _label, _fn, _timeout=0.0):
        import threading
        import contextvars
        _box = {}

        def _run():
            try:
                _box["r"] = _fn()
            except BaseException as _be:         # noqa: BLE001
                _box["e"] = _be

        # ★ 2026-11-09（算法体检 D2 —— 僵尸请求根治）：
        #   旧写法只「不再等待」：主线程抛 TimeoutError 后，工作线程里的
        #   `urlopen(...).read()` 仍在跑到底 → 僵尸请求占着服务端并发位，
        #   逐帧 N 个产品时把端点打满，越超时越慢。
        #   现在给本帧一个**帧级 Event**，并与任务级 cancel_event 合成
        #   `_cx.LinkedEvent` 注入工作线程上下文（vlm_client 透过
        #   current_cancel_event() 拿到它，看门线程一置位就 close() 在途响应）。
        #   超时/取消分支里先 set 这个帧级事件，再抛异常 → 请求真的被掐断。
        _frame_abort = threading.Event()
        _outer = cancel_event if cancel_event is not None else _cx.current_cancel_event()
        _linked = _cx.LinkedEvent(_frame_abort, _outer)

        # ★ 2026-11-09：必须带 copy_context() —— task_manager 用 ContextVar 携带 task_id，
        #   裸 threading.Thread 会丢上下文（日志/进度挂不到当前任务）。
        #   再在**子上下文内**把合成事件绑上（vlm_client 透过 current_cancel_event() 取）。
        _ctx = contextvars.copy_context()

        def _run_ctx():
            _cx.set_cancel_event(_linked)
            _run()

        _th = threading.Thread(target=_ctx.run, args=(_run_ctx,), daemon=True)
        _t0 = time.time()
        _th.start()
        # ★ 2026-11-09（D2 轮询收敛）：轮询片 = min(1s, 距截止剩余) ——
        #   旧写法 `join(timeout=15)` 导致「已超时却要再等最多 15s 才发现」，
        #   取消按钮也要等最多 15s 才有反应。心跳仍按 15s 一条（见 _last_beat）。
        _last_beat = [0.0]
        while _th.is_alive():
            _wait = 1.0
            if _timeout:
                _wait = max(0.05, min(_wait, _timeout - (time.time() - _t0)))
            _th.join(timeout=_wait)
            # ★ 2026-11-09：取消按钮的秒级响应 —— 先置帧级事件（打断在途请求），
            #   再抛异常让界面立刻收到「已取消」。
            if (cancel_event is not None and cancel_event.is_set()) or _cx.is_cancelled():
                _frame_abort.set()
                raise InterruptedError("用户取消（AI 推理中止，已打断在途请求）")
            if _th.is_alive() and progress_cb and (time.time() - _last_beat[0]) >= 15.0:
                _last_beat[0] = time.time()
                try:
                    progress_cb(_pct, "%s · 模型推理中 · 已用 %.0fs"
                                % (_label, time.time() - _t0))
                except Exception:                 # noqa: BLE001
                    pass
            # ★ 2026-11-09：单帧硬超时 —— ai_semantic 最坏 360+240+240=840s 才降级完，
            #   12 帧串行可静默 2.8h。超时即放弃该帧，由调用方按「该帧失败」继续下一帧。
            #   ★ D2：先 set 帧级事件 → 在途 HTTP 请求被 close() 真正中断（不再留僵尸）；
            #   另有 deadline 从下层保证请求本身不超过预算（双保险）。
            if _timeout and _th.is_alive() and (time.time() - _t0) > _timeout:
                _frame_abort.set()
                raise TimeoutError("单帧 VLM 超时 %.0fs（已打断在途请求，继续其余帧）"
                                   % _timeout)
        if "e" in _box:
            raise _box["e"]
        return _box.get("r")

    def _vlm_limits():
        """单帧超时 / 用户显式总预算（秒）。可用 CAD_VLM_FRAME_TIMEOUT、
        CAD_VLM_TOTAL_TIMEOUT 覆盖（0 = 不限）。

        ★ 2026-11-09（D4）：第二个返回值现在是「用户显式总预算」，0 = 没配 → 让
          _vlm_dynamic_budget 按 ceil(N/并发)×单帧 自动算，避免固定 1800s 把并发的
          后半批帧误判成总超时（旧默认 1800 是按串行拍的）。
        """
        try:
            _ft = max(60.0, float(os.environ.get("CAD_VLM_FRAME_TIMEOUT") or "600"))
        except Exception:                             # noqa: BLE001
            _ft = 600.0
        _raw_tt = str(os.environ.get("CAD_VLM_TOTAL_TIMEOUT") or "").strip()
        if not _raw_tt:
            return _ft, 0.0                 # 未配置 → 交给动态预算
        try:
            _tt = max(0.0, float(_raw_tt))
        except Exception:                             # noqa: BLE001
            _tt = 0.0
        return _ft, _tt

    _frame_to, _total_cfg = _vlm_limits()
    # ★ 2026-11-09（D3+D4）：有界并发 + 动态总预算。
    _conc = _vlm_concurrency(cfg)
    _total_to = _vlm_dynamic_budget(len(_prod_idx), _frame_to, _conc, _total_cfg)
    log.append("[cad] 逐帧 VLM 并发 %d%s，AI 阶段总预算 %.0fs（%d 帧 · 单帧 %.0fs%s）"
               % (_conc,
                  "（本地端点强制串行，避免抢 KV cache）" if _conc == 1 else "",
                  _total_to or 0.0, len(_prod_idx), _frame_to,
                  "，用户显式配置" if _total_cfg else "，按并发自动计算"))

    _t_vlm = time.time()
    _ok_n, _fail_n, _fail_notes = 0, 0, []
    # ★ 2026-11-09（算法体检 D3/D4 · 有界并发）：共享状态（log / 计数 / out_* /
    #   _img_by_idx）全部由本锁保护；**每个帧的计算结果先落各自 result 容器**，
    #   主线程再按图框顺序提交 —— 这样并发不改变 BOM 行序（下游 normalize/分组
    #   依赖顺序稳定），只是把墙钟时间从「N × 单帧」压到「ceil(N/c) × 单帧」。
    _state_lock = threading.Lock()
    _done_n = [0]
    _live = {"ok": 0, "fail": 0}

    def _safe_progress(_pct, _msg):
        """线程安全的进度上报（并发帧 / 心跳线程都可能来调）。"""
        if not progress_cb:
            return
        try:
            with _state_lock:
                progress_cb(_pct, _msg)
        except Exception:                         # noqa: BLE001
            pass

    def _report(_label, _extra=""):
        """进度上报 —— 并发下用**完成计数**，不再用循环序号（序号会乱序）。"""
        if not progress_cb:
            return
        with _state_lock:
            _d = _done_n[0]
            _ok, _fail = _live["ok"], _live["fail"]
        _f = (_d + 0.0) / max(1, len(_prod_idx))
        _safe_progress(int(round(pct_lo + pct_span * _f)),
                       f"③ AI 逐帧 VLM {_d}/{len(_prod_idx)} · {_label}"
                       f"{_extra} · 已用 {time.time()-_t_vlm:.0f}s"
                       f"（成功 {_ok} / 失败 {_fail}）")

    # ★ 2026-11-09（D3 · 并发前的预热）：五金补行要用的两个模块提前**一次**导入。
    #   旧写法在每帧的 try 里 `from backend.cad_hardware_rules import ...` —— 命中
    #   sys.modules 后很便宜，但**首次**导入 backend 包（连带 shapely 等重依赖）
    #   实测 1.4s，且发生在「模型已返回、正在转部件」这一步 → 并发下表现为
    #   「第一波全部完成 → 集体卡 1.4s → 第二波才启动」的假串行，把并行收益吃光。
    #   放在帧外预热一次，帧内只做名字引用。
    try:
        from backend.cad_hardware_rules import ensure_hardware_rows as _ehr_fn
        from backend.cad_frame_role import frame_texts as _ft_fn
    except Exception as _imp_e:                              # noqa: BLE001
        _ehr_fn, _ft_fn = None, None
        log.append("[cad] 五金规则模块导入失败（不阻断，逐帧跳过五金补行）：%s: %s"
                   % (type(_imp_e).__name__, str(_imp_e)[:80]))

    def _frame_work(_i, idx):
        """跑**一个产品帧**的全部工作（渲图兜底 → 调模型 → 转部件 → 五金补行）。

        ★ 2026-11-09（D3）：抽成独立函数是为了并发 —— 旧版整段写在 for 循环体里，
          只能串行。函数内**只读共享输入**（frames/l2/geom/预构建 payload），
          产出全部装进 `_res` 返回，不直接改任何共享状态（除 _img_by_idx 回填，
          已加锁）→ 帧之间零竞争。
        ★ 旧版的 `continue` 在这里一律变成 `return _res`（ok=False + note）。
        """
        _res = {"i": _i, "idx": idx, "ok": False, "parts": [], "asms": [],
                "enrich": None, "note": "", "logs": [], "label": "",
                "comps": 0}
        f = frames[idx]
        m = _meta_by_prod[idx]
        pid = m["product_prefix"]
        label = m["product_name"]
        _res["label"] = label
        _fids = _by_prod[idx]
        _lg = _res["logs"]                 # 本帧私有日志缓冲（并发安全，主线程按序合并）
        # ★ 2026-11-16（用户口径「调大模型的操作都要前端可以看到」）：
        #   backend.cad_ai 里的过程消息（喂几张图 / 调哪个模型 / 耗时 / 降级重试）
        #   原先是 print 到控制台，前端日志面板收不到。这里把本帧日志缓冲注册成
        #   该线程的日志回调 → 这些消息随本帧一起回到主线程、进前端 #log 面板。
        try:
            from backend.cad_ai import set_log_sink as _set_sink
            _set_sink(lambda _s: _lg.append(str(_s)))
            _res["_sink_on"] = True
        except Exception:                                  # noqa: BLE001
            pass
        # ★ 进度节点：逐帧 VLM 每个产品都上报，让界面看到 N/M 进展 + 已用秒数
        _report(label)
        print(f"[cad·AI] 逐帧 VLM {_i+1}/{len(_prod_idx)} · 产品「{label}」"
              f"（图框 {idx + 1}·{m.get('role_cn') or '未判定'}，含并入 {len(_fids) - 1} 框）")
        # 本产品 + 并入它的下级图框：图已在循环前一次渲好，这里只按下标取文件
        with _state_lock:
            _imgs = [_img_by_idx[i] for i in _fids
                     if i in _img_by_idx and os.path.isfile(_img_by_idx[i])]
        _missing_fids = [i for i in _fids if not _img_by_idx.get(i)
                         or not os.path.isfile(_img_by_idx[i])]
        if _missing_fids:
            # 补齐缺失视图，不能因已有一张图就漏掉同产品其他视图。
            # 兜底（= 旧行为）：这批框在预渲染里一张也没拿到（会签栏被过滤 / 该框渲染失败）
            #   → 仍单独渲一次，绝不因为优化把产品读成 0 部件。
            _rkw2 = {}
            if progress_cb:
                _rkw2["progress_cb"] = (lambda _d, _t2, _e2, _n2: _report(
                    label, "· 补渲 %s" % _n2))
            if cancel_event is not None:
                _rkw2["cancel_cb"] = _cx.check_cancelled
            try:
                _recs = _m._cad_render_frame_images(
                    path, key, _lg, frames=[frames[i] for i in _missing_fids], limit=len(_missing_fids),
                    **_rkw2)
                for _p, _r in enumerate(_recs or []):
                    _fp = str(_r.get("file") or "")
                    if not (_fp and os.path.isfile(_fp)):
                        continue
                    _gi2 = _r.get("index")
                    if not isinstance(_gi2, int) or not 0 <= _gi2 < len(_missing_fids):
                        _lg.append("[cad] 补图记录缺有效 index，无法确认图框归属")
                        continue
                    _gi2 = _missing_fids[_gi2]
                    with _state_lock:
                        _img_by_idx[_gi2] = _fp       # 回填映射：后续产品不再重渲
                _imgs = list(dict.fromkeys(_img_by_idx[i] for i in _fids
                    if _img_by_idx.get(i) and os.path.isfile(_img_by_idx[i])))
            except InterruptedError:
                raise
            except Exception as _re:                       # noqa: BLE001
                _lg.append(f"[cad] 逐帧渲染第 {idx + 1} 张图框失败（跳过该框）："
                           f"{type(_re).__name__}: {str(_re)[:80]}")
                _imgs = []
        _unresolved = [i for i in _fids if not _img_by_idx.get(i)
                       or not os.path.isfile(_img_by_idx[i])]
        if _unresolved:
            _res["note"] = "缺失图框 %s，停止本产品的不完整读图" % ",".join(str(i + 1) for i in _unresolved)
            _lg.append("[cad] " + _res["note"])
            return _res
        if not _imgs:
            _res["note"] = "图框%d 无图（渲染失败/被过滤）" % (idx + 1)
            _lg.append(f"[cad] ⚠ 逐帧 VLM：产品「{label}」无图可用 → 该框 0 部件")
            _report(label, "· 无图跳过")
            return _res
        try:
            if cancel_event is not None:
                _cx.check_cancelled()                  # 2026-10-21
            # ★ 2026-11-09（算法体检 D2 收口）：本帧的**绝对预算到期时刻**也交给
            #   ai_semantic → _ai_chat_with_degrade → vlm_client.chat(deadline=)：
            #     · 每次 socket 超时被切成 min(单轮超时, 剩余帧预算) → 请求不会跑超预算；
            #     · 预算耗尽时不再起降级轮（旧口径会把 360+240+240=840s 全跑完）；
            #     · 看门线程到点置 abort → Linux 上在途请求被真正掐断。
            #   与 _call_beat 的 _frame_abort 是双保险：那一层管「上层不等了」，
            #   这一层管「下层请求本身不超预算」，合起来才没有僵尸请求。
            _frame_dl = (time.time() + _frame_to) if _frame_to else None
            # ★ 2026-11-17（用户实报「跟踪日志发现重复传递内容给大模型 → 数据重复」）：
            #   旧口径每个产品都把**整份图纸**载荷（实测 31178 字符）原样发一遍：
            #     ① N 个产品 × 3 万字符 prefill → 逐帧 360s 超时的直接推手；
            #     ② 本产品模型能看见**别框**的构件名/规格 → 照着写 → BOM 行跨产品重复。
            #   这里按「本产品 + 并入框」（_fids）收敛 texts/attrib_blocks；
            #   构建失败（极少）退回全量预构建 —— 宁可多传，不能读成 0 部件。
            _scoped_content = None
            try:
                _scoped_content, _ = _cad_real_mod()._ai_build_text_content(
                    l2, cfg=cfg, known=[], cad_merge=True, skill_prompt=skill_prompt,
                    confirmed_samples=(confirmed_samples or None),
                    use_llm_friendly=bool((cfg or {}).get("use_llm_friendly")),
                    has_images=True, log_payload=False,
                    vision_primary_override=True,
                    # 单产品（整张图纸一个框）没有可去重的东西：收敛只会把本产品
                    # 真正要读的文字换成摘要 → 不收敛，保持原载荷。
                    frame_scope=(set(_fids) if len(_prod_idx) > 1 else None))
            except Exception as _sc_e:                     # noqa: BLE001
                _lg.append("[cad] 逐帧载荷收敛失败（退回全量载荷）：%s: %s"
                           % (type(_sc_e).__name__, str(_sc_e)[:80]))
            if _scoped_content:
                # 日志也要能容错：预构建载荷可能是任何 content 形状（测试桩给的是
                # ["prebuilt"]），取字符数失败不能把整帧拖挂。
                try:
                    _full_len = len(str((_prebuilt_content or [{}])[0].get("text") or ""))
                    _sc_len = len(str(_scoped_content[0].get("text") or ""))
                    _lg.append(
                        "[cad] 逐帧载荷：产品「%s」%d 字符（全图 %d 字符，收敛 %.0f%%；"
                        "图框 %s）" % (label, _sc_len, _full_len,
                                      (100.0 * _sc_len / _full_len if _full_len else 0.0),
                                      ",".join(str(i + 1) for i in _fids)))
                except Exception:                        # noqa: BLE001
                    _lg.append("[cad] 逐帧载荷：产品「%s」已按图框收敛（字符数不可读）"
                               % label)
            l3 = _call_beat(
                int(round(pct_lo + pct_span * (_i / max(1, len(_prod_idx))))) + 1,
                f"③ AI 逐帧 VLM {_i+1}/{len(_prod_idx)} · {label}",
                lambda: _cad_real_mod().ai_semantic(
                    l2, cfg=cfg, image_path=None, images=_imgs,
                    known=[], freecad_geom=geom, cad_merge=True,
                    skill_prompt=skill_prompt,
                    confirmed_samples=(confirmed_samples or None),
                    _text_prebuilt=(_scoped_content or _prebuilt_content),
                    _vision_prebuilt=_prebuilt_vision,
                    extra_context=_product_context_block(
                        m, roles, _fids, len(_imgs),
                        frame_dims=_frame_dims_block(l2, _dims_by_frame, _fids)),
                    deadline=_frame_dl),
                _timeout=_frame_to)
        except InterruptedError:
            raise
        except Exception as _ae:                         # noqa: BLE001
            _res["note"] = "图框%d 模型失败（%s）" % (idx + 1, type(_ae).__name__)
            _lg.append(f"[cad] 逐帧 VLM 产品「{label}」模型调用失败（跳过该框）："
                       f"{type(_ae).__name__}: {str(_ae)[:80]}")
            _report(label, "· 模型失败")
            return _res
        # ★ 2026-10-31：enrich 与 components 同一次返回；即使组件为空也保留
        #   （技术要求/工序补全仍可用），按产品收齐后统一合并。
        _enr = (l3 or {}).get("enrich")
        if isinstance(_enr, dict) and _enr:
            _res["enrich"] = _enr
        comps = (l3 or {}).get("components") or []
        if not (l3 or {}).get("ok") or not comps:
            _res["note"] = "图框%d 未命中（%s）" % (
                idx + 1, (l3 or {}).get("reason", "") or "无组件")
            _lg.append(f"[cad] 逐帧 VLM 产品「{label}」未命中"
                       f"（{(l3 or {}).get('reason', '')}）→ 该框 0 部件")
            _report(label, "· 未命中")
            return _res
        pf_parts, pf_asms = _cad_parts_from_ai(
            comps, contours, alias, _lg, attach=True,
            dim_anchors=dim_anchors, file_clue=file_clue)
        # ★ 2026-10-29：剔掉模型自带的「产品自建行 / 别的产品名 / 空名字」残行
        #   （见 _drop_non_component_rows：实测产品行会变成挂在产品下面的同名部件，
        #   主卧柜下会多出一个「次卧衣柜」部件）。
        _other_labels = [mm.get("product_name") for _j, mm in _meta_by_prod.items()
                         if _j != idx]
        pf_parts, pf_asms = _drop_non_component_rows(
            pf_parts, pf_asms, label, _other_labels, _lg)
        # ★ 按图框打产品标：下游（normalize_parts / 装配示意图）靠 product_prefix 分组
        # ★ 2026-11-14 同时下推「来源图号」（用户口径「所有数据必须关联来源图号」）：
        #   pid 就是本图框的图号；drawing_no_generated 标出它是不是 cad_drawing_no
        #   按产品名补的占位号 —— 落库侧（backend.engine_bom._part_row）据此决定
        #   是写真图号还是写空+缺口，绝不把占位号当来源写进库。
        _pid_gen = bool((_meta_by_prod.get(idx) or {}).get("drawing_no_generated"))
        _p_drawing_no = str((_meta_by_prod.get(idx) or {}).get("drawing_no") or pid)
        for p in pf_parts:
            p["product_prefix"] = pid
            p["product"] = pid
            p["product_name"] = label
            # ★ 2026-11-30：逐帧结果必须带帧下标 —— 缓存回放/产品前缀变化时，
            #   下游按 frame_idx 分组，不能再靠 product_prefix 猜归属（否则
            #   同图号多产品（床架/床头柜）会把部件全并进第一个产品）。
            p["frame_idx"] = idx
            p["_frames"] = list(_fids)
            if not str(p.get("drawing_no") or "").strip():
                p["drawing_no"] = _p_drawing_no
            p["drawing_no_generated"] = _pid_gen
        for _a in (pf_asms or []):
            if isinstance(_a, dict):
                _a["frame_idx"] = idx
                _a["_frames"] = list(_fids)
        # ★ 2026-10-29 外购五金确定性补齐（用户口径：很多外购材料没出来）：
        #   图框文字里的「合页；DTC」「拉手；客户自备」「滑轨；DTC阻尼滑轨」是确定性
        #   声明，直接出外购行，不交给模型碰运气（实测 WPDZ：GEN-01 读到、GEN-03~06
        #   整组漏）；另含 按弹/活层 标注数量校准与「抽屉→滑轨」标准兜底。
        try:
            if not (_ehr_fn and _ft_fn):
                raise RuntimeError("五金规则模块未就绪")
            _ft_list = [s for (_x, _y, s) in _ft_fn((l2 or {}).get("texts") or [], frames[idx])]
            _hw_rows = _ehr_fn(pf_parts, _ft_list, log=_lg,
                            product_tags={"product_prefix": pid, "product": pid,
                                          "product_name": label},
                            conservation=True)
            if _hw_rows:
                pf_parts.extend(_hw_rows)
                _lg.append(f"[cad] 五金规则为「{label}」补 {len(_hw_rows)} 行外购件")
        except Exception as _hwe:                              # noqa: BLE001
            _lg.append(f"[cad] 五金声明补行异常（不阻断）:{type(_hwe).__name__}: {str(_hwe)[:80]}")
        _res["parts"] = pf_parts
        _res["asms"] = pf_asms or []
        _res["comps"] = len(comps)
        _res["ok"] = True
        _lg.append(f"[cad] 逐帧 VLM 产品「{label}」（图框 {idx + 1}·{m['role_cn']}，"
                   f"含并入 {len(_fids) - 1} 框）：{len(comps)} 行 → "
                   f"{len(pf_parts)} 部件（product={pid}）")
        _report(label, f"· 完成 {len(pf_parts)} 部件")
        return _res

    def _commit(_res):
        """把一帧结果**按图框顺序**并入共享状态（只在主线程调用，天然串行）。"""
        _i, idx = _res["i"], _res["idx"]
        m = _meta_by_prod[idx]
        for _s in _res.get("logs") or []:
            log.append(_s)
        if _res.get("ok"):
            out_parts.extend(_res["parts"])
            out_asms.extend(_res["asms"] or [])
            m["parts"] = len(_res["parts"])
            if _res.get("enrich"):
                _enr_parts.append(_res["enrich"])
        else:
            _fail_notes.append(_res.get("note") or ("图框%d 未知失败" % (idx + 1)))
        with _state_lock:
            _done_n[0] += 1
            _live["ok" if _res.get("ok") else "fail"] += 1

    # ============ 驱动：有界并发（CAD_VLM_CONCURRENCY，本地端点退化 1） ============
    _n_total = len(_prod_idx)
    _commit_next = 0
    _submitted = 0
    _pending = {}
    _fut_i = {}

    def _submit(_ex):
        nonlocal _submitted
        import contextvars as _cvmod
        while _submitted < _n_total and len(_pending) < _conc:
            # ★ 2026-11-09：AI 阶段总预算 —— 单帧超时之外再兜一层。
            #   并发后这道闸只决定「还提不提交新帧」，已在途的帧由各自的
            #   deadline + 帧级 abort 收尾（不会因为这里 break 而变成僵尸）。
            #   ★ D9：超预算时**一次性**把剩余帧批量记失败（不再逐帧 continue 刷屏）。
            if _total_to and (time.time() - _t_vlm) > _total_to:
                break
            _i = _submitted
            # ★ 2026-11-09（D3 必做的上下文搬运）：ThreadPoolExecutor 的工作线程
            #   **不会继承调用方 ContextVar**（它不是 threading.Thread 的 copy_context
            #   路径）。task_manager 的 task_id / 取消事件全靠 ContextVar 传递，
            #   不搬的话池内 `_cx.is_cancelled()` 永远 False → 「取消按钮失效」，
            #   日志也挂不到当前任务。故每帧提交时各带一份独立的上下文副本运行
            #   （Context 不能被两个线程同时进入，必须每次新 copy）。
            _ctx_i = _cvmod.copy_context()

            def _run_in_ctx(_ctx=_ctx_i, _i=_i):
                try:
                    return _ctx.run(_frame_work, _i, _prod_idx[_i])
                finally:
                    # 线程池线程会被复用：必须清掉本线程的日志回调，
                    # 否则下一个任务的过程消息会写到已结束帧的缓冲里（丢日志/错位）。
                    try:
                        from backend.cad_ai import set_log_sink as _rm_sink
                        _rm_sink(None)
                    except Exception:                      # noqa: BLE001
                        pass

            _fut = _ex.submit(_run_in_ctx)
            _pending[_i] = _fut
            _fut_i[id(_fut)] = _i
            _submitted += 1

    if _n_total:
        from concurrent.futures import ThreadPoolExecutor, wait as _fut_wait, FIRST_COMPLETED
        _ready = {}
        # ★ 2026-11-09（D3 · 取消不能等池子）：旧写法 `with ThreadPoolExecutor(...)`——
        #   一旦 in-body raise（用户取消 / 帧任务抛 InterruptedError），`__exit__`
        #   会 shutdown(wait=True) **一直等到所有在途帧跑完**，取消按钮又变回「点了没反应」。
        #   改为显式 shutdown(wait=False, cancel_futures=True)：立刻放弃未启动的帧，
        #   在途帧由外层 cancel_event 触发各自 _call_beat 的帧级 abort（≤1s 内收尾）。
        _ex = ThreadPoolExecutor(max_workers=max(1, _conc),
                                 thread_name_prefix="cad-vlm")
        try:
            _submit(_ex)
            while _pending:
                _dset, _ = _fut_wait(list(_pending.values()),
                                     return_when=FIRST_COMPLETED)
                for _fut in _dset:
                    _k = _fut_i.pop(id(_fut), None)
                    if _k is None:
                        continue
                    _pending.pop(_k, None)
                    _ready[_k] = _fut
                # 按图框顺序提交已完成的结果 —— BOM 行序与串行版逐字节一致
                while _commit_next in _ready:
                    _fut = _ready.pop(_commit_next)
                    try:
                        _r = _fut.result()
                    except InterruptedError:
                        raise                       # 取消：直接上抛，finally 收尾
                    except Exception as _fe:          # noqa: BLE001
                        # ★ 2026-11-30（SJ酒店1）：缓存回放帧 TypeError 只报类型，
                        #   看不到是哪一步 → 逐帧失败无法定位。把异常文本 + 栈顶
                        #   3 帧写进失败原因（不阻断其余帧）。
                        import traceback as _tb_f
                        _tb_lines = _tb_f.extract_tb(_fe.__traceback__)
                        _tb_top = " <- ".join(
                            f"{str(_l.filename).split(chr(92))[-1]}:{_l.lineno}"
                            for _l in _tb_lines[-3:]) if _tb_lines else ""
                        _err_txt = f"{type(_fe).__name__}: {str(_fe)[:160]}"
                        if _tb_top:
                            _err_txt += f" @ {_tb_top}"
                        _r = {"i": _commit_next, "idx": _prod_idx[_commit_next],
                              "ok": False, "parts": [], "asms": [], "enrich": None,
                              "logs": [], "comps": 0, "label": "",
                              "note": "图框%d 帧任务异常（%s）"
                                      % (_prod_idx[_commit_next] + 1, _err_txt)}
                    _commit(_r)
                    _commit_next += 1
                _submit(_ex)
        finally:
            _ex.shutdown(wait=False, cancel_futures=True)
    # 未提交的帧（预算耗尽 / 上面 raise 后残留）→ 一次性批量记失败
    if _commit_next < _n_total:
        _rest = list(_prod_idx[_commit_next:])
        _fail_n_extra = len(_rest)
        for _ri in _rest:
            _fail_notes.append("图框%d 跳过（AI 阶段总超时 %.0fs）"
                               % (_ri + 1, _total_to))
        log.append(f"[cad] ⚠ 逐帧 VLM 已用 {time.time()-_t_vlm:.0f}s 超过总预算 "
                   f"{_total_to:.0f}s → 剩余 {_fail_n_extra} 个产品全部跳过"
                   f"（已成功的 {_live['ok']} 个产品保留）")
        _safe_progress(pct_lo + pct_span, "③ AI 逐帧 VLM · 剩余全部跳过（AI 阶段总超时）")

    _ok_n, _fail_n = _live["ok"], _live["fail"] + (_n_total - _commit_next)
    meta = [_meta_by_prod[i] for i in _prod_idx]
    # ★ 2026-11-09（用户口径「单张失败不阻塞其余，最终给出成功 N / 失败 M + 原因」）
    # ★ 2026-11-09 算法体检修复 D10：旧写法只留前 6 条，>6 帧失败时原因被吞掉，
    #   排查「整批逐帧全挂」看不到全貌；改为全量列出。
    log.append(f"[cad] 逐帧 VLM 汇总：成功 {_ok_n} / 失败 {_fail_n}"
               f"（共 {len(_prod_idx)} 个产品，并发 {_conc}，"
               f"耗时 {time.time()-_t_vlm:.0f}s）"
               + ("；失败原因：" + "、".join(_fail_notes) if _fail_notes else ""))
    if progress_cb:
        try:
            progress_cb(pct_lo + pct_span,
                        f"③ AI 逐帧 VLM 完成：成功 {_ok_n} / 失败 {_fail_n}")
        except Exception:                                # noqa: BLE001
            pass
    if enrich_out is not None:
        enrich_out["enrich"] = _merge_ai_enrich(_enr_parts, log)
    # ★ 2026-11-17（用户实报「出现重复数据 · 6 个同名空部件」）：
    #   逐帧 VLM 是「一个图框 = 一个产品」口径，14 个图框各产一条部件行；
    #   而本图实际只有 3 个产品面（A/B/C 立面），同一面在 01A/01B/01C 多个图框
    #   重复出现 → 落库 14 条同名 assemblies（A面×7 / B面×4 / C面×3），
    #   界面上就是同一个名字的 6 个空部件并列。
    #   ★ 去重键**优先用产品前缀（图号/面）**：一个面对应一个产品节点，
    #   同面不同图框读出的标题名（「厨房A立面图」「602#厨房橱柜」）不该各占一个节点。
    #   无前缀的退回名称。各 product 的 parts 已自带 product_prefix，去重不丢件。
    if out_asms:
        _seen_asm = set()
        _dedup_asms = []
        for _a in out_asms:
            if not isinstance(_a, dict):
                _dedup_asms.append(_a)
                continue
            _pfx = str(_a.get("product_prefix") or _a.get("product") or "").strip()
            _ak = _pfx if _pfx else str(_a.get("name") or "").strip()
            if _ak in _seen_asm:
                continue
            _seen_asm.add(_ak)
            _dedup_asms.append(_a)
        if len(_dedup_asms) != len(out_asms):
            log.append("[cad] 部件行去重 %d → %d 行（同产品面在多图框重复出现，保留首个）"
                       % (len(out_asms), len(_dedup_asms)))
            out_asms = _dedup_asms
    return out_parts, out_asms, meta


def _cad_density_of(mat):
    """材质 → 密度 g/cm³；认不出返回 None（不猜，宁可标缺）。"""
    return _engine().density_of_material(mat) or None


def _cad_erp_info(drawing_no):
    """查 ERP 图纸规格表 drawing_spec → (spec, erp_type)。

    erp_type 是**自制/外购**的权威判据：ERP 里写作「子装配件」（本厂做）与
    「子装配件(采购)」（外购）。比「借图」可靠 —— 借图只说明图纸借别的产品用，
    不代表这件的来源：立柱板1 借图仍是本厂下料件，橡胶垫片1 借图却是采购件。


    为什么需要：图框文本里只有 6/40 张图写了 T=xx，其余板厚图纸上没有，
    只能取 ERP 物料主数据的规格（写作「T=14MM」「L=2400MM」）。
    表不存在 / 查不到 → 返回 ""（不报错，静默降级到「缺板厚」）。
    """
    no = str(drawing_no or "").strip()
    if not no:
        return ("", "")
    if no in _DRAW_SPEC_CACHE:
        return _DRAW_SPEC_CACHE[no]
    info = ("", "")
    try:
        import sqlalchemy as sa
        import common.db_common as D
        # ★ 健壮性：ODBC 登录加 5s 超时，DB 不可达时快速降级（静默返回空），
        #   否则 eng.connect() 在无超时下会一直挂起，把整张图解析卡死。
        _url = D.db_url()
        if "Connection Timeout" not in _url and "Connect Timeout" not in _url:
            _url = _url + "%3BConnection+Timeout%3D5"
        eng = sa.create_engine(_url)
        with eng.connect() as c:
            r = c.execute(sa.text("SELECT TOP 1 spec, erp_type FROM dbo.drawing_spec "
                                  "WHERE drawing_no=:n"), {"n": no}).first()
        info = (str((r[0] if r else "") or "").strip(),
                str((r[1] if r else "") or "").strip())
    except Exception:
        info = ("", "")
    _DRAW_SPEC_CACHE[no] = info
    return info


def _cad_thickness_of(node):
    """板厚(mm) 取源 —— 显式几何厚度优先，规格串/ERP 统一走 spec_geom，都没有就 None。

    ★ 2026-11-09：规格串解析改用 common.spec_geom.plate_dims（全项目唯一口径），
      不再用局限的 T=xxMM 正则；绝不猜板厚，判不出返回 None 标缺口，不做兜底。
    """
    n = node or {}
    if n.get("thickness_mm") is not None:
        return float(n["thickness_mm"]), "图纸文本"
    from common.spec_geom import plate_dims as _pdims
    for cand, src in ((str(n.get("spec") or ""), "规格串"),
                     (_cad_erp_info(n.get("drawing_no"))[0], "ERP规格")):
        if not cand:
            continue
        try:
            _L, _W, t, known = _pdims(cand, n.get("qty"))
        except Exception:                                        # noqa: BLE001
            continue
        if known and t and 0.3 <= float(t) <= 60:
            return float(t), src
    return None, ""


def _cad_spec_from_outline(node):
    """模型节点 → 规格串。优先图纸标注规格，其次几何主体轮廓 L×W×T。

    ⚠ 明细表 ATTRIB 里**没有尺寸字段**（实测 54 行明细只有 14 行有 spec，且全是标准件），
    自制板件的尺寸只能从图面几何取 —— 这是「尺寸不对」的根因所在。
    """
    n = node or {}
    th, _src = _cad_thickness_of(n)
    ol = n.get("outline") or {}
    L, W = ol.get("L"), ol.get("W")
    if L and W:
        return "%gx%g%s" % (round(float(L), 1), round(float(W), 1),
                            ("x%g" % round(float(th), 2)) if th else "")
    return ""


def _mat_name_key(s):
    """材质名归一键（单一事实来源：business_logic.biz_material_lookup）。

    懒加载同 _cad_erp_info：biz 模块不依赖引擎门面是否注入了该属性
    （注入的 SimpleNamespace 只带计价链路要用的少数入口）。
    """
    from business_logic.biz_material_lookup import _material_name_key as _impl
    return _impl(s)


def _subtree_itemizes_material(n, seg):
    """部件子树里是否已有「会出材料行的叶子件」携带同一材质段。

    ★ 2026-10-19（用户实报 A项目图纸-V5：BOM「316L材料」行材料费恒 0、
      还刷「缺物料[316L]件/根单价」假缺口，去基础数据找不到对应外购件数据）：
      容器部件（最后一层部件）自身的材质，通常已由下属叶子件逐条列出 ——
      夹具组件件(316L) 的真实用料，就是 后夹板展开图 下的「316L板 858.5x40x5」。
      部件级再出一行材料行 = **重复行**：部件无几何 → 用量恒空 → 材料费恒 0，
      假缺口还把用户引去物料库找一个本不该存在的「外购件」数据。
      部件用量以下属为准，本行不出。

    判据（保守，只砍确定重复的行，绝不误伤真用料）：
      · 只数**叶子件**（无子件，或只有工序图子件）—— 真实用料的最小单元；
      · 工序图(-Q/-ZK)是父件的工序态、与父件同材质，不算独立用料 → 不计；
      · 标准件不计（按个采购，从不拆材质行，它的「材质」不是材料行项目）；
      · 中间部件的材质由其下属叶子件体现 → 递归下钻；
      · 材质串按 _composite_material_segs 拆段后归一比对（316L+Q235B → 两段）。
    """
    key = _mat_name_key(seg)
    if not key:
        return False
    # ★ 2026-10-29 性能优化：递归内调用 _engine() → 入口缓存
    _m = _engine()

    def _carries(nd):
        if nd.get("is_standard"):
            return False
        cm = str(nd.get("material") or "").strip()
        if not cm:
            return False
        for s in (_m._composite_material_segs(cm) or [cm]):
            if _mat_name_key(s) == key:
                return True
        return False

    stack = [c for c in (n.get("children") or []) if not c.get("is_process")]
    while stack:
        c = stack.pop()
        _kids = [gc for gc in (c.get("children") or []) if not gc.get("is_process")]
        if _kids:
            stack.extend(_kids)          # 中间部件：用料在下级，继续下钻
        elif _carries(c):
            return True                  # 叶子件携带同一材质 → 用料已在下属列出
    return False


def cad_model_bom(tb_meta, alias=None, log=None):
    """★★ 模型计算 BOM（2026-10-10 主口径）：层级/部件/材料/尺寸/用量全部来自图纸。

    取代 cad_multi_product_parts（后者依赖 build_product_tree 的图号前缀启发式 +
    vlmlist 专用的 _attach_materials_to_parts，会把材质值造成 part_no=316L 的假部件行）。

    四条口径（对应用户 2026-10-10 的四点要求）：
      ① 层级 —— 由明细表归属关系算（谁有明细表谁就是父），level 从 0 起；
         第一层**不标「产品」身份**，只给 level + category（项目/部件/标准件/工序件）。
      ② 部件 —— parent 一律用**父节点图号**（旧版用中文名「夹具主体」，跟部件图号对不上）；
      ③ 材料 —— 材质不再独立成部件行，改为挂在自制件/工序件下的**原材料行**（kg 计重）；
      ④ 尺寸 —— 明细表没尺寸字段，改从图框内主体视图几何取 L×W + 文本取板厚 T；
      ⑤ 用量 —— 原材料行 kg = L×W×T×密度/1e6×1.111；标准件行 = 明细表件数。

    返回 (parts, assemblies, tree_meta)
      parts      —— 扁平行（含重复出现的借图件），可直接喂 build_tree / 落库
      assemblies —— 部件清单（parent→部件名），供前端 buildBomTree 用
      tree_meta  —— {project_name, root_count, node_count, raw_rows, missing_size}
    """
    tree = (tb_meta or {}).get("model_tree") or {}
    roots = tree.get("roots") or []
    _root_no_set = {str(r.get("drawing_no") or "").strip() for r in roots}  # 总装图根图号集合
    if not roots:
        return [], None, {}
    # ★ 2026-10-29 性能优化：函数内循环里多处 _engine() 调用 → 入口缓存
    _m = _engine()
    alias = alias if alias is not None else _m.CONFIG.get("material_alias", {})
    log = log if log is not None else []

    parts, asm_seen = [], {}
    _last_level_asm_nos = set()  # 非根、且「有子件但子件都无更深部件」的图号（=最后一层部件）
    n_missing_size, n_raw = 0, 0

    raw_attached = set()    # 已出原材料行的「几何归属节点 key」→ 每张物理料只出一行
    _surf_logged = set()    # 2026-10-30：工艺值只解释一次（喷塑 50 行不刷 50 条日志）

    def _valid_geom(nd):
        """这台有「可用几何」吗：主体视图有效 + 板厚已知（图框文本或 ERP 规格）。"""
        ol = nd.get("outline") or {}
        if not (ol.get("valid") and ol.get("L") and ol.get("W")):
            return False
        return _cad_thickness_of(nd)[0] is not None

    def _walk(n, parent_no, root_no=""):
        nonlocal n_missing_size, n_raw
        # ★ 2026-10-10 修正：直接子件的 parent 必须保留 = 根图号，不能置空。
        #   旧逻辑把根产品直接子件（立柱板1 / 夹具主体 / 套筒 …）的 parent 强置 ""，
        #   导致扁平 parts/assemblies 丢失父子关系 —— 前端 buildBomTree「认不出父」，
        #   13 张图纸各自浮到根层、被当成 13 个独立「产品」，整棵树塌成平铺。
        #   根图号本身一定进 asm_seen（见下方 n.get("children") 分支），build_tree /
        #   group_parts_by_assembly 都能用 rec_map[图号] 把它解析成装配节点，
        #   不会多一层也不会建空壳节点。故此处原样保留 parent_no 即可。
        no = str(n.get("drawing_no") or "").strip()
        name = str(n.get("name") or "").strip() or no
        mat = str(n.get("material") or "").strip()
        spec = str(n.get("spec") or "").strip()
        is_proc = bool(n.get("is_process"))
        is_std = bool(n.get("is_standard"))
        cat = str(n.get("category") or "部件")
        # ★ 2026-10-12 层级/材质口径：判定本节点是不是「最后一层部件」
        #   — 有非工序子件(=它是装配件) 且 没有任何子件自身也是装配件(子件都只是
        #     部件/外购/工序图) → 它就是最末级部件(部件B)；否则是中间部件(部件A)。
        #   把「最后一层部件」图号登记进 _last_level_asm_nos，供下级外购材料的
        #   「上级是末级部件才拆材质」判定使用。
        _nc = n.get("children") or []
        _has_nonproc = any(not c.get("is_process") for c in _nc)
        _has_asm_child = any((not c.get("is_process"))
                             and any(not gc.get("is_process") for gc in (c.get("children") or []))
                             for c in _nc)
        is_last_level_asm = bool(_has_nonproc) and not _has_asm_child
        is_leaf = not _has_nonproc
        if is_last_level_asm and no and no not in _root_no_set:
            _last_level_asm_nos.add(no)
        # ---- 尺寸：谁提供几何？本件 → 否则它的下料/展开工序图 ----
        #   ★ 成品图多视图（主视+剖视+局部放大），主体视图很容易取错（实测「前夹板」
        #     在成品图上取到 838×5，把板厚当成了宽度）；下料图(-Q)/展开图(-ZK)只画
        #     一个毛坯轮廓，才是可信的用料尺寸。故优先征用工序图的几何。
        geom_src = None
        if not is_std:
            for c in n.get("children") or []:     # 工序图优先（见上）
                if c.get("is_process") and _valid_geom(c):
                    geom_src = c
                    break
            if geom_src is None and _valid_geom(n):
                geom_src = n
        erp_spec, erp_type = _cad_erp_info(no)
        # ---- 规格：明细表 spec → 几何 L×W×T → ERP 规格 ----
        #   ⚠ 部件（有非工序子件）不填几何尺寸：总装图的轮廓是整个装配体，
        #     不是材料尺寸（实测「双板立柱-左」取到 19448×10497，就是整个大图框）。
        #   ★ 2026-10-10（用户：图纸有尺寸，没出来）：geom_src 在无已知板厚时为 None，
        #     但节点自身往往有 outline(L×W) → 必须回退到 n 本身取尺寸，否则 spec 全空、
        #     图纸明明有尺寸却显示「缺尺寸」。管·棒类(扶手管)真实长度藏在图标注里，再启发式补 Ø×壁×L。
        _dd = n.get("dims") or []
        _olmax = max((n.get("outline") or {}).get("L") or 0,
                     (n.get("outline") or {}).get("W") or 0)
        _geom_node = geom_src or n
        _spec_from_geom = _cad_spec_from_outline(_geom_node) or ""
        if not spec and not is_std and cat in ("部件", "工序件"):
            spec = _spec_from_geom
        _dims_remark = ""
        if _dd:
            _mx = max(_dd)
            if not is_std and cat in ("部件", "工序件") and _olmax > 0 and _mx > 3 * _olmax:
                # 管·棒类：最大标注≈长度；截面宽≈直径；最小小尺寸≈壁厚
                _walls = [v for v in _dd if 0.5 <= v <= 6 and v != _olmax]
                _wall = min(_walls) if _walls else None
                _tube = ("Ø%g×壁%g×L%g" % (_olmax, _wall, _mx)) if _wall \
                        else ("Ø%g×L%g" % (_olmax, _mx))
                if not spec or spec == _spec_from_geom:   # 用管·棒规格替代截面框尺寸
                    spec = _tube
                _dims_remark = " 图标注:" + "/".join(str(round(v, 1)) for v in _dd)
            elif not spec:
                _dims_remark = " 图标注:" + "/".join(str(round(v, 1)) for v in _dd)
        if not spec and not is_std:
            spec = erp_spec
        if not spec and not is_std and cat in ("部件", "工序件"):
            n_missing_size += 1
        # ---- 自制/外购：权威判据是 ERP 件类型，其次才是图纸证据 ----
        #   ⚠ 不能只看「借图」：借图只说明图纸借别的产品用，不代表来源 ——
        #     立柱板1 借图仍是本厂下料件，橡胶垫片1 借图却是采购件（ERP 标「采购」）。
        #     实测旧逻辑把橡胶垫片1 在 A 产品下判自制、在 B 产品下判外购，同一件两个结论。
        # ★ 2026-11-27（BTT1174 实测）：明细表「成品用料」列是图纸自己的制造判定，
        #   有「自製/外購」时优先采信；旧逻辑只看 has_drawing，上封口鐵片(自製)
        #   没有独立图框 → 被误判外购、进而被 promote_bought_leaf_materials 改成材料。
        _mk = str(n.get("make_type") or "").strip()
        # ★ 2026-12-01 撤销按名称强制外购：明细表写「自製」就是本厂部件，
        #   名称不能覆盖制造判定，否则上封口鐵片会被误改成材料。
        if _mk in ("自制", "自製"):
            make, make_detail = "自制", "明细表成品用料"
        elif _mk in ("外购", "外購"):
            make, make_detail = "外购", "明细表成品用料"
        # ★ 2026-12-04（用户口径「这个明细栏没写外购的都是部件」）：
        #   明细表「成品用料」列写了尺寸（立管 1596 = 下料长度）或「自製」，就是本厂部件；
        #   旧版只看 has_drawing，像「立管」这种没有独立图框的管件被兜底判成外购，
        #   接着被管材材料规则改成材料行（BTT1174-03-M3），用户看到的「立管」就成了材料。
        #   `cut_length_raw` 只在非外購行才有值（cad_text_bom 写行时外購会置空），
        #   所以它非空 = 这张明细表没写外購 = 部件。
        elif n.get("cut_length_raw") or n.get("finished_material"):
            make, make_detail = "自制", "明细表成品用料"
        elif is_std:
            make, make_detail = "外购", "标准件"
        elif "采购" in erp_type:
            make, make_detail = "外购", "采购件"
        elif erp_type:
            make, make_detail = "自制", "本厂件"
        elif n.get("has_drawing") or is_proc:
            make, make_detail = "自制", ("工序件" if is_proc else "本厂件")
        else:
            make, make_detail = "外购", ("借用件" if n.get("borrowed") else "")
        # ★ 2026-12-01（用户口径「下床板後方管制程名称取不到」）：部件行自身没有
        #   明细表制造判定时，只要下面有自制子件，它就是本厂装配件，不是外购件；
        #   否则父件被打成外购、子件工序挂不到父行，BOM 制程列永远「—」。
        if (not _mk and cat == "部件" and _nc
                and any((not c.get("is_process"))
                        and str(c.get("make_type") or "").strip() in ("自制", "自製")
                        for c in _nc)):
            make, make_detail = "自制", "下级自制件装配"
        # ★ AI 副驾驶补充（2026-10-11）：空 ERP + 有图纸 被 has_drawing 误判为自制的，
        #   用领域判定把「明显外购的型材/管材/五金」纠回 外购（不覆盖 ERP 权威结论）。
        # ★ 2026-12-01（BTT1174「下床板後方管」实报）：有自制子件的部件是**本厂装配件**，
        #   不能因为名字里带「管」就被副驾驶判成外购型材 —— 判成外购后只会挂「投料」，
        #   子件的组装/切管工序挂不到父行，制程列就一直是「—」。
        _has_selfmade_child = (cat == "部件" and bool(_nc)
                               and any((not c.get("is_process"))
                                       and str(c.get("make_type") or "").strip() in ("自制", "自製")
                                       for c in _nc))
        if make == "自制" and not erp_type and not _has_selfmade_child:
            _cop = _cad_copilot_recognize_buy(name, erp_type, is_proc)
            if _cop:
                make, make_detail = "外购", _cop
                log.append(f"[copilot] 外购识别：{no or name}（{name}）空 ERP 但为外购型材/五金 → 外购")
        # ★ 2026-10-21（用户口径）：图纸提取的原始值里有「构件类型」和「材质」两类，
        #   必须拆成两个字段 —— 否则 方管/PLY18/银镜 这类类型值占住 material，
        #   真材质（316L/Q235）被覆盖，计价查不到密度/单价 → 材料费静默记 0。
        #   · part_type = 构件/板件类型（方管 / PLY18 / 银镜 / 木饰面…），仅展示与工艺用；
        #   · material  = 真材质（316L / Q235 / 多层板…），**计价键**；
        #   · material_raw 保留原始串，信息不丢（缺口文案能显示图纸原文）。
        #   拆分后 material 为空的自制部件，仍由 attach_selfmade_material_layer 按
        #   「最后一层自制部件下挂材质」补材料行 —— 与用户要求的材质逻辑一致。
        _sv = _split_value(mat)
        _pt, _mat2, _surf = _sv["part_type"], _sv["material"], _sv["surface"]
        if _surf and _surf not in _surf_logged:
            _surf_logged.add(_surf)
            # ★ 2026-10-30（复核报告 P6）：材质列写的是工艺（喷塑/烤漆…）不再挂假材料行
            log.append(f"[cad·模型] 「{mat}」是表面工艺 → 不当材料计价（记 surface_treatment），"
                       f"材质走末级部件下挂补真材质：{no or name}")
        row = {
            "part_no": no or name,
            # ★ 2026-11-27（BTT1174 实测）：模型 BOM 节点里的 drawing_no 是「部件号」
            #   （BTT1174-01-4），不是来源图纸号；来源图纸是这一行所属明细表标题
            #   （parent_no = BTT1174-01）。旧版整行不带 drawing_no → 落库后 80 行全空，
            #   用户看到的就是「解析异常」。来源图号必须在这里绑定，不能靠下游猜。
            "drawing_no": str(parent_no or no or "").strip(),
            "name": name,
            # ★ 2026-11-16（用户口径「解析时不需要跟 ERP 库命中，都得给我解析出来」）：
            #   材质串被拆成 part_type/surface 后 material 常为空（实测 31 行：
            #   图面写的是「AZ08免漆」→ 拆成 型号AZ08 + 表面免漆 → material="" ），
            #   结果图面明明读到了材质，输出里却一片空白。拆不出真材质时**回落原文**，
            #   信息一个字都不丢；库匹配（单价/编码/密度）是下游的事，不参与解析判定。
            "material": _mat2 or mat,
            "part_type": _pt,
            "material_raw": (mat if (_pt or _surf) else ""),   # 原值被摘走时才留原文
            # ★ 2026-12-04（用户实报「标签没显示到 BOM 树名称后」）：
            #   明细表备注列右侧的 S料/R料 是独立料别；模型 BOM 手工组 row 时漏了它，
            #   126 行解析结果里 28 个 tag 全被丢掉，界面名称后自然空白。
            "material_tag": _mtag(n.get("material_tag")),
            "spec": spec,
            "qty": int(n.get("qty") or 1),
            # ★ 2026-12-01（用户实报「材料用量没有取到明细栏」）：明细表
            #   「成品用料」里的 2022 是下料长度，不是截面尺寸；必须随行落库，
            #   供材料行按长度算用量，不能再拿截面包围盒面积当 m²。
            "cut_length": n.get("cut_length") or n.get("finished_material"),
            "cut_length_raw": n.get("cut_length_raw") or n.get("finished_material"),
            # ★ 2026-10-10：右下的明细栏(图纸部件表)已带「数量」→ 直接作为 BOM 用量列。
            #   usage = 该件在其父件明细表里的件数；用量单位按品类：部件=piece，
            #   原材料(几何量算)=kg（见下方 原材料行分支）。
            "usage": int(n.get("qty") or 1),
            "usage_unit": "piece",
            "unit": "件",
            "make_type": make,
            "make_type_detail": make_detail,
            "category": cat,
            "node_type": cat[:8],
            "level": int(n.get("level") or 0),
            "parent": parent_no or "",
            "source": parent_no or "",
            "remark": (str(n.get("remark") or "")) + _dims_remark,
            "drawing_dims": list(_dd),
            "seq": str(n.get("seq") or ""),
            "processes": [],
            "procs": [],
            "features": [],
            "edge": "",
            "texture": "",
            "surface_treatment": str(n.get("surface_treatment") or "") or _surf,
            "process_route": str(n.get("process_route") or ""),
            "_key": str(n.get("key") or ""),
            "_is_process": is_proc,
            "_is_standard": is_std,
            "_borrowed": bool(n.get("borrowed")),
            "_has_drawing": bool(n.get("has_drawing")),
        }
        # 尺寸证据挂行上，界面/报告可追溯
        ol = (geom_src or {}).get("outline") or {}
        if ol:
            row["outline_mm"] = {"L": ol.get("L"), "W": ol.get("W")}
            row["geom_from"] = ("本图" if geom_src is n
                                else str((geom_src or {}).get("drawing_no") or ""))
        else:
            # 外形有效但缺板厚（管/棒类非板件）→ 几何没被征用，外形也要留在行上，
            # 否则界面上「为什么量不出重量」完全查不到依据。
            _ol0 = n.get("outline") or {}
            if _ol0.get("valid") and _ol0.get("L") and _ol0.get("W"):
                row["outline_mm"] = {"L": _ol0.get("L"), "W": _ol0.get("W")}
                row["geom_from"] = "本图(未量算)"
        # ★ 2026-10-30（异形件）：真实轮廓（点集+面积+形状）→ BOM 行。
        #   只透传不判定；方形/无轮廓的行与改造前完全一样。
        _cad_attach_profile(row, geom_src if geom_src is not None else n, n)
        if geom_src is not None:
            _th, _thsrc = _cad_thickness_of(geom_src)
            if _th is not None:
                row["thickness_mm"] = _th
                row["thickness_from"] = _thsrc
        # —— 有子件的上层部件只进 assemblies，不再单独出子件行 ——
        #   模型 BOM 里每个部件既是「一行 BOM」也是「别人的父」。若两种身份都出，
        #   build_tree 会建成两个节点：asm 节点「夹具主体(FBSA2A24006-1)」+ 部件行
        #   「FBSA2A24006-1」，界面上同一个件出现两遍（实测 13 根里 6 个部件都重复）。
        # 有子节点 → 走装配节点。⚠ 判据必须是「有没有子节点」而不是「分类是不是部件」：
        #   立柱板1 是子件，但它挂着下料图(-Q)和原材料行。若只把「装配结构」登记进
        #   assemblies，build_tree 认不出「FBSA2A24001-1」这个父，会把它下属的 -Q/原材料
        #   甩到根层，另外再造一个同名的隐式装配节点 —— 实测就是这么裂成两半的。
        if n.get("children"):
            # ★ 2026-10-21：部件行同样拆分类型/材质（否则部件级「方管」占住材质列，
            #   末级部件下挂材质时拿不到真材质、只能补「待补材质」行）
            _asv = _split_value(mat)
            _apt, _amat, _asurf = _asv["part_type"], _asv["material"], _asv["surface"]
            asm_seen[(root_no, no or name)] = {
                "name": name or no, "part_no": no or name,
                # 部件节点自身的图号 = 它的图纸来源号（BTT1174-01 等）
                "drawing_no": str(no or "").strip(),
                # 同部件行口径：拆不出真材质就回落图面原文，不因库里没有就留空
                "material": _amat or mat, "part_type": _apt,
                "surface_treatment": _asurf,
                "material_raw": (mat if (_apt or _asurf) else ""),
                # ★ 2026-12-04：部件节点也要带料别，否则 build_asm 取不到，名称后无标签。
                "material_tag": _mtag(n.get("material_tag")),
                "spec": spec,
                "make_type": make, "qty": int(n.get("qty") or 1),
                "usage": int(n.get("qty") or 1), "usage_unit": "piece",
                "parent": parent_no or "", "processes": [],
                "category": cat, "_root": root_no, "_key": str(n.get("key") or ""),
                # 单件重量带在部件上，供同族离群检测与界面展示（部件行也要能看出多重）
                "weight_kg": row.get("weight_kg"),
                "size_check": row.get("size_check"),
                "size_check_note": row.get("size_check_note"),
            }
        else:
            row["_root"] = root_no
            # 父件由明细表归属算出 → 锁死，禁止 group_parts_by_assembly 按图号前缀改写
            if parent_no:
                row["_parent_locked"] = 1
            parts.append(row)
        # ---- 原材料行：挂在「对应材质的部件」下（用户 2026-10-10：对应材质的部件得挂材料）----
        #   判定从「必须有几何」放宽到「只要有材质 + 非标准件」：
        #     · 有几何（L/W/厚/密度齐全）→ 几何量算 kg，作为用量(unit=kg)；
        #     · 有材质但几何暂不可量（管/棒类无板厚、或仅明细表登记无独立图）→
        #       仍挂材料行（满足「得挂材料」），kg 留空并标缺口，绝不静默漏挂。
        #   ★ 几何量算根据父阶进行量算：叶子件的 kg 算完后由 _rollup 卷到父阶部件
        #     （部件行 weight_kg = 子件几何kg×qty 之和），父阶材料用量即由此得出。
        #   每张物理料只出一行：挂到「几何归属节点」(geom_src，即下料/展开工序图或本件)
        #   下，用 raw_attached 按 geom_src.key 去重，避免父件征用工序图几何后重复出两行。
        # ★ 2026-10-12 材质拆分口径（用户：只拆「最后一层部件」+叶子部件）：
        #   旧逻辑给每个自制件都拆材料 → 中间部件(部件A，下面还挂部件B)也拆自己的材质，
        #   与明细栏重复、且中间部件本无独立用料（它的用料=子部件）。现在：
        #     · 叶子部件(无子件)            → 永远拆（真实用料，几何量算）；
        #     · 最后一层部件(部件B，有子件但子件都无更深部件) → 拆自己的材质；
        #     · 中间部件(部件A，下面还挂部件) → 不拆，只读明细栏（避免与子部件重复计价）；
        #     · 外购材料(无图号)            → 仅上级是「最后一层部件」才几何量算+材质拆分
        #       （上级是中间部件或总装图→买来即用，按件计，不拆材质）。
        #   标准件(is_std)永远不拆（螺钉/垫片按件采购，拆材质无意义）。
        _splittable = False
        # ★ 2026-10-21：拆完字段后，只有**真材质**才够格出原材料行。
        #   原值是构件类型（方管/PLY18/银镜）时 _mat2 为空 → 不出材料行，
        #   改由 attach_selfmade_material_layer 按「末级自制部件下挂材质」补
        #   「待补材质」行 + 上报缺口（而不是造一条 material=方管 的假材料行）。
        if (not is_std) and _mat2:
            if make == "外购":
                _splittable = bool(parent_no) and (parent_no in _last_level_asm_nos)
            else:
                _splittable = is_leaf or is_last_level_asm
        if _splittable:
            gsrc = geom_src if geom_src is not None else (n if _valid_geom(n) else None)
            gk = str((gsrc or n).get("key") or "")
            gno = str((gsrc or n).get("drawing_no") or "").strip()
            gname = str((gsrc or n).get("name") or "").strip() or gno
            gol = (gsrc or n).get("outline") or {} if gsrc is not None else {}
            th, _thsrc = _cad_thickness_of(gsrc or n)
            L, W = gol.get("L"), gol.get("W")
            # ★ 2026-10-30：异形件原材料行也按真实外轮廓面积计料（矩形/取不准 → 0）
            _pf, _pf_area_mm2 = _cad_usable_profile(
                gsrc if gsrc is not None else n, L, W)
            parent_spec = spec or str(n.get("spec") or "")   # 父部件规格（管/棒含 Ø/壁厚/L）
            # ★ 2026-10-11（用户口径）：复合材质串（304/316L）拆成多条独立材料行；
            #   用量按「材料库 spec_shape 公式 + 父部件尺寸」算：板件=m²(平方)、管/棒=kg。
            for seg in (_m._composite_material_segs(_mat2) or [_mat2]):
                rk = gk + "/" + seg
                if rk in raw_attached:        # 同一张物理料每材质只出一行
                    continue
                # ★ 2026-10-19（用户实报「316L材料」行恒 0 + 假缺口）：容器部件的材质
                #   已由下属叶子件逐条列出时，部件级材料行就是重复行（无几何→用量恒空→
                #   恒 0 还刷「缺件单价」），用户为此去基础数据找一个本不该存在的
                #   外购件数据。仅限部件（有子件）；叶子件自身就是真实用料，不躲。
                if not is_leaf and _subtree_itemizes_material(n, seg):
                    log.append(f"[cad·模型] 部件材料行去重：{no or name} 的 {seg} "
                               f"已由下属部件/工序件列出，跳过部件级重复行（用量以下属为准）")
                    continue
                raw_attached.add(rk)
                # ★ 2026-10-21（用户实报「圆棒(316) 被挂了 316板，按面积计量 0.00」）：
                #   圆柱的包围盒同样是 L×W(×th)，几何兜底分不出棒和板 —— 构件名/类型
                #   命中 管/棒/型材 时必须锁死线性口径：只准截面公式按 kg，
                #   判不出就出「316材料」缺口行（用量待补），绝不冒充「316板」按 m² 计。
                _tword = _linear_type_word(name) or _linear_type_word(_pt)
                usage, unit, shape, note = _m.shape_usage_for(
                    parent_spec, seg,
                    geom={"L": L, "W": W, "th": th,
                          "area_mm2": _pf_area_mm2 or None} if (L and W) else None,
                    linear=bool(_tword))
                _base = {
                    "part_no": "RAW-%s" % seg,
                    # 原材料是明细表某一行派生出来的，来源图纸仍是该明细表的标题
                    # （parent_no = BTT1174-06），不是宿主部件号 BTT1174-06-3。
                    "drawing_no": str(parent_no or root_no or "").strip(),
                    "material": seg,
                    # 线性构件把类型词落到 part_type：界面可展示，且重算路径
                    # （bom_master_data.part_usage_for）靠它再次加 linear 锁。
                    "part_type": (_pt or _tword),
                    "spec": parent_spec,
                    "qty": int(n.get("qty") or 1),
                    "make_type": "外购",
                    "make_type_detail": "原材料",
                    "category": "原材料",
                    "node_type": "原材料",
                    "level": int(n.get("level") or 0) + 1,
                    "parent": gno or gname,
                    "source": gno or gname,
                    "processes": [], "procs": [], "features": [], "edge": "", "texture": "",
                    "seq": "", "surface_treatment": "", "process_route": "",
                    "_key": rk + "/RAW",
                    # ★ 2026-10-12：必须带 _root（归属根图号）——process_one_pdf 按 _root
                    #   把部件分到各产品，缺了它整行落进空组被**静默丢弃**（实测全部
                    #   原材料行消失、下料图下面永远空空如也）。
                    "_root": root_no,
                    "_is_process": False, "_is_standard": False,
                    "_borrowed": False, "_has_drawing": False,
                }
                if unit == "m2":              # 板件：用量=平方；kg 仍算出供父阶卷算/展示
                    kg_w = None
                    # 面积优先真实外轮廓（异形件），否则包围盒 —— 与 m² 用量同一口径
                    _kg_area_mm2 = _pf_area_mm2 or (
                        float(L) * float(W) if (L and W) else 0.0)
                    if _kg_area_mm2 and th and _cad_density_of(seg):
                        kg_w = round(_kg_area_mm2 * float(th)
                                     * float(_cad_density_of(seg)) / 1e6, 4)
                    _base.update({
                        "name": "%s板" % seg, "unit": "m2",
                        "usage": usage, "usage_unit": "m2", "usage_qty": usage,
                        "weight_kg": kg_w,
                        "remark": "几何量算(板件/平方)：%s" % note,
                        "outline_mm": {"L": L, "W": W}, "thickness_mm": th,
                    })
                    if _pf:
                        # 轮廓随行落库（extra_json 透传）→ 重算用量/3D 仍按真实外形
                        _base["profile"] = _pf
                        _base["outline_area_m2"] = round(_pf_area_mm2 / 1e6, 6)
                        if _pf.get("shape_kind"):
                            _base["shape_kind"] = str(_pf.get("shape_kind"))
                        _cad_attach_shape_features(_base)
                    # ★ 2026-11-08（用户口径）：CAD 阶段不再直接产生原材料行
                    #   全部走 derive_analysis_materials 派生（统一规则引擎口径）
                    # parts.append(_base)
                    n_raw += 1
                    if kg_w:
                        (gsrc or n)["_own_kg"] = kg_w   # 挂在几何归属节点，供子树重量卷算(父阶量算)
                elif unit == "kg":            # 管/棒：用量=千克（净重口径，specificationShape 公式）
                    _base.update({
                        "name": "%s材料" % seg, "unit": "kg",
                        "usage": usage, "usage_unit": "kg", "usage_qty": usage,
                        "weight_kg": usage,
                        "remark": "几何量算：%s" % note,
                        "outline_mm": {"L": L, "W": W}, "thickness_mm": th,
                    })
                    # ★ 2026-11-08（用户口径）：CAD 阶段不再直接产生原材料行
                    #   全部走 derive_analysis_materials 派生（统一规则引擎口径）
                    # parts.append(_base)
                    n_raw += 1
                    if usage:
                        (gsrc or n)["_own_kg"] = usage
                else:                         # 缺口：材质已挂，用量待补（不静默漏挂、不静默算错）
                    _gap = note or "缺截面/密度"
                    _base.update({
                        "name": "%s材料" % seg, "unit": "kg",
                        "usage": 0.0, "usage_unit": "kg", "usage_qty": None,
                        "weight_kg": None,
                        "remark": "材质已挂；%s" % _gap,
                        "size_gap_reason": "几何量算未成（%s），材料行已挂、用量待补" % _gap,
                    })
                    parts.append(_base)
                    n_raw += 1
                    (gsrc or n)["_raw_gap"] = _gap
            # ★ 2026-10-12（用户口径：立柱板1 下面是有「部件立柱下料图」的，没出来）：
            #   原材料行的挂载点（下料图 -Q / 展开图 -ZK 工序图，或本件）升格为「部件」
            #   装配节点，板材行挂它名下。不升格的后果：RAW 行 parent(=下料图号) 在
            #   build_tree 里解析不到部件 → 下料图号被当成隐式部件浮到产品顶层，
            #   与下料图部件行裂成两半（实测）。升格后结构：
            #     立柱板1(部件) → 立柱板下料图(部件) → 316L板(原材料, 几何量算)
            #   ⚠ 必须放在本 if _splittable: 块内（gsrc/gno/gname 仅在块内定义）；
            #   放外面会在 _splittable=False 时触发 UnboundLocalError，整棵模型 BOM 崩掉。
            _hg = gsrc if gsrc is not None else n
            _hgno = str(gno or gname or "").strip()
            # ★ 2026-11-27（BTT1174 实测）：只有当挂载点**本身就是装配/下料图**
            #   （有子节点）时才升格为上层部件；叶子子件（立管/中橫管/床板橫管…）不要
            #   为了挂一条原材料就升格 —— 实测 14 个子装配被拆出 8 个幽灵部件
            #   `BTT1174-06-3 立管`、`BTT1174-14-1 床板橫管`，材料再挂到裸序号上。
            #   叶子的原材料由 derive_analysis_materials 按 `_host_key` 直接挂叶子。
            if _hgno and n.get("children") and not _hg.get("_as_asm") \
                    and (root_no, _hgno) not in asm_seen \
                    and _hgno != str(parent_no or "").strip():
                _hg["_as_asm"] = True      # 本尊不再出部件行（见上方 else 分支的并轨逻辑）
                # ★ 2026-10-21：升格出来的装配节点同样拆分类型/材质
                _hsv = _split_value(_hg.get("material") or "")
                _hpt, _hmat = _hsv["part_type"], _hsv["material"]
                asm_seen[(root_no, _hgno)] = {
                    "name": gname or _hgno, "part_no": _hgno,
                    # 同理回落原文
                    "material": _hmat or str(_hg.get("material") or ""),
                    "part_type": _hpt,
                    "surface_treatment": _hsv["surface"],
                    "material_raw": (str(_hg.get("material") or "")
                                     if (_hpt or _hsv["surface"]) else ""),
                    "spec": str(_hg.get("spec") or ""),
                    "make_type": "自制", "qty": 1,
                    "usage": 1, "usage_unit": "piece",
                    # 挂回它自己的上级（下料图的上级=立柱板1）→ build_tree 按图号嵌套
                    "parent": str(_hg.get("parent_no") or parent_no or ""),
                    "processes": [], "category": "部件",
                    "_root": root_no, "_key": str(_hg.get("key") or ""),
                    "weight_kg": None, "size_check": None, "size_check_note": None,
                }
                log.append(f"[cad·模型] 原材料挂载点升格部件：{_hgno}（{gname}）"
                           f"→ 挂上级 {asm_seen[(root_no, _hgno)]['parent'] or '产品顶层'}")
        # ---- 缺尺寸原因分类：不再笼统报「缺 N 行」，要说清到底缺什么 ----
        #   实测 A项目图纸 18 行缺规格其实是三类，处理方式完全不一样：
        #   ① 无独立图（圆棒/橡胶垫片/驳接爪）—— 只有明细表一行，图纸里查不到，
        #      几何法无解，必须人工或 ERP 补 → 不要假装能算出来。
        #   ② 有外形无板厚（扶手管、单板立柱-单边）—— 管/棒类非板件，L×W×T 公式
        #      根本不适用；把图上标注一起附上，人工确认一个数就能算。
        #   ③ 外形未分离（多视图/异形板）—— 轮廓取错了（如 1621×30，真值约 157 宽），
        #      需人工核对，不能拿错尺寸去算重量。
        if not spec and not is_std and cat in ("部件", "工序件"):
            _ol0 = n.get("outline") or {}
            _th0 = _cad_thickness_of(n)[0]
            if not n.get("has_drawing") and not _ol0.get("L"):
                why = "无独立图（仅明细表登记），规格需人工或 ERP 补"
            elif not _ol0.get("valid"):
                why = "外形未分离（多视图/异形板），几何暂不可用"
            elif _ol0.get("L") and _ol0.get("W") and not _th0:
                why = ("有外形 %gx%g，缺板厚/截面参数（管·棒类非板件）"
                       % (round(float(_ol0["L"]), 1), round(float(_ol0["W"]), 1)))
                _dm = [str(x) for x in (n.get("dims") or [])][:12]
                if _dm:
                    why += "；图标注 " + "/".join(_dm)
            else:
                why = "缺尺寸"
            row["size_gap_reason"] = why
        # 装配节点是在量算之前建的 → 重量/复核标记要在这里回补，否则部件行显示为空
        _a = asm_seen.get((root_no, no or name))
        if _a is not None and n.get("children"):
            for _k in ("weight_kg", "size_check", "size_check_note", "_raw_gap"):
                if row.get(_k) is not None:
                    _a[_k] = row[_k]
        for c in n.get("children") or []:
            _walk(c, no or name, root_no)

    # 逐根产品单独走一遍 —— 借图件（FBSA2A24001-1 同时被 -01/-05/-06 借用）在多个产品下
    # 图号完全相同，若混在一棵 build_tree 里，所有产品的同名子件会被合并到同一个节点
    # （实测 6 张「立柱板下料图」全挤到「立柱板1」下）。按根分组后各自成树，互不干扰。
    def _rollup(n, root_no):
        """自底向上把子件重量卷到部件行上 → (kg, 未计重子件列表)。

        为什么部件行的重量之前全是空的：cad_model_bom 只给「有几何的部件」算 kg，
        部件（夹具主体/夹具组件/双板立柱-XX）依赖总装图轮廓，而总装图是多视图拼的，
        轮廓取出来是 19448×10497（整个大图框），valid=False 直接放弃 → 重量 None。
        但部件的用料重量其实**不用猜**，把子件重量加起来就是，且比量几何更准：
        子件用的是下料图(-Q)/展开图(-ZK)的毛坯尺寸，本身就是采购/下料的口径。

        必须跳过的两类子节点（否则重量翻倍或语义错）：
          · 工序件(-Q 下料图 / -ZK 展开图) —— 是同一个部件的**工序态**，不是子件；
            它的几何已被父件征用算成父件的 own_kg，再加一次就是 2 倍
            （实测立柱板1 own=7.9468，若把 -Q 当子件加上 → 15.89，直接翻倍）。
          · 无重量的外购/标准件 —— 采购按件计，kg 未知；不参与求和，但登记进
            rolled_gap，避免「少算了还看不出来」。
        """
        own = n.get("_own_kg")
        sub, gaps = 0.0, []
        for c in (n.get("children") or []):
            if c.get("is_process"):
                continue
            kg, g = _rollup(c, root_no)
            gaps.extend(g)
            q = int(c.get("qty") or 1)
            if kg:
                sub += float(kg) * q
            else:
                gaps.append("%s%s" % (str(c.get("name") or c.get("drawing_no") or "?"),
                                      ("×%d" % q) if q > 1 else ""))
        kg = round(float(own), 4) if own else (round(sub, 4) if sub else None)
        _no = str(n.get("drawing_no") or "").strip()
        _nm = str(n.get("name") or "").strip() or _no
        _a = asm_seen.get((root_no, _no or _nm))
        if _a is not None:
            if kg:
                _a["weight_kg"] = kg
                _a["weight_from"] = ("本件几何" if own else "子树卷算")
            if gaps:
                _a["rolled_gap"] = "未计重子件：" + "、".join(gaps[:8])
        return kg, gaps

    n_rolled = 0
    for r in roots:
        _rno = str(r.get("drawing_no") or "").strip()
        _walk(r, "", _rno)
        _rollup(r, _rno)
    n_rolled = sum(1 for v in asm_seen.values() if v.get("weight_from") == "子树卷算")

    # ---- 同族离群检测：「不静默输出错误重量」的最后一道闸 ----
    #   同一个名称的件（立柱板/前夹板/后夹板…）单重不会相差几倍。差 3 倍以上，
    #   99% 是几何取错了（多视图没切开，把两个视图的包围盒当成一个部件）。
    #   实测 A项目图纸：立柱板族 7.95/7.95/**31.71** → 31.71 被标出（真值 16.999，
    #   该图外形是阶梯板，包围盒法确实不适用），其余族全部干净。
    by_name = {}
    for p in list(parts) + [v for v in asm_seen.values()]:
        w = p.get("weight_kg")
        if w and p.get("category") in ("部件", "工序件"):
            # 族名 = 名称去掉结尾序号（立柱板1 / 立柱板2 / 立柱板 → 同一族「立柱板」）
            fam = re.sub(r"[\d\-]+$", "", str(p.get("name") or "")).strip() or str(p.get("name"))
            by_name.setdefault(fam, []).append((p, float(w)))
    n_flag = 0
    for _nm, lst in by_name.items():
        if len(lst) < 3:
            continue
        vals = sorted(w for _, w in lst)
        med = vals[len(vals) // 2]
        if med <= 0:
            continue
        for p, w in lst:
            if w > med * 3 or w < med / 3:
                p["size_check"] = "需复核"
                p["size_check_note"] = ("同族「%s」中位单重 %.3fkg，本件 %.3fkg（%.1f 倍）→ "
                                        "几何可能取错（多视图未分离/异形板），请人工核对"
                                        % (_nm, med, w, w / med))
                n_flag += 1

    # 部件清单：只保留「有子节点」的图号（真正的装配件）。
    # ⚠ 必须**剔掉在 parts 里已经出现过的图号** —— 模型 BOM 里每个部件本身就是一行
    #   （parent 指向它），再往 assemblies 里塞一份，build_tree 会把它建成两个节点：
    #   「夹具主体(FBSA2A24006-1)」+「FBSA2A24006-1」，界面上同一个件出现两遍。
    assemblies = [v for v in asm_seen.values()]

    # ---- 产品归并（2026-10-12 修正：每个总装图=一个产品，不再按图号前缀合并）----
    #   旧逻辑用「最长公共前缀(LCP≥7)」把 FBSA2A24006/05/01 三个双板立柱变体并成
    #   「双板立柱(FBSA2A2400)」一个产品 → 3 张总装图塌缩成 1 个产品、子件全平铺，
    #   与用户「每个图的总装图=一个产品」不符。现在每个模型树根(=一张总装图)就是它
    #   自己的产品：product_prefix=根图号，其下子件/原材料按 _root 归属各自归位、
    #   互不合并（借图件留在各自父产品下，不会跨产品合并）。
    #   仅给每行追加 product_prefix / product_name 两个「标签字段」，绝不改动 parent /
    #   source / level 等既有字段，build_tree / 导出 / 落库口径完全不变。
    # ⚠ 空图号的根不能进映射，否则 _pref_map[""] 存在会让空行命中空前缀
    # ★ 2026-11-09：每个图框独立成一个产品，彻底删除按图号合并的旧逻辑。
    _pref_map = {}
    _pref_name = {}
    for _i, _r in enumerate(roots):
        _no = str(_r.get("drawing_no") or "").strip()
        _nm = str(_r.get("name") or "").strip()
        # 每个图框唯一前缀：frame_0 / frame_1 ...
        _key = "frame_%d" % _i
        if _no:
            _pref_map[_no] = _key          # 图号 → 产品前缀
            _pref_name[_key] = _nm or _no
        # 也按节点自己的 _root 字段映射（部件行的 _root 是根节点标识）
        _root_id = str(_r.get("node_key") or _r.get("id") or _no).strip()
        if _root_id:
            _pref_map[_root_id] = _key
    def _prod_prefix_of(row):
        # 行的「所属产品」由 _root（它在模型树里归属的根图号）决定；
        # 原材料行(RAW-*) 的 _root 是子件图号(如 FBSA2A24001-1)而非根图号，
        # 逐级去掉尾段直到命中某产品根图号，保证它跟父件归到同一产品。
        #
        # ★ 2026-10-20 修复「凭空多出一个总装图」：
        #   旧代码在剥离前把候选键压缩成一个 `_root or parent or part_no`，
        #   于是「_root 为空 + parent 是中文名」的材料行只拿到 parent（如「立柱板下料图」），
        #   中文名没有 -/_ 尾段可剥 → 立刻 break → 返回 ""。
        #   part_no（FBSA2A24001-1-Q-M1，本身就能逐级剥到 FBSA2A24001）根本没被尝试过。
        #   这些行随后落进 __NOPREFIX__ 组，build_tree 的单产品兜底又用 product_name
        #   (=文件名) 给该组命名 → 界面上凭空生出「<文件名> 总装图 · 部件5·部件5」，
        #   且它不对应任何真实图纸，删不掉也解释不通。
        #   现在对**每个**候选键各自走一遍剥离链，任一命中即归属。
        _cands = []
        for key in (row.get("_root"), row.get("parent"), row.get("part_no"),
                    row.get("drawing_no"), row.get("name")):
            k = str(key or "").strip()
            if k and k not in _cands:
                _cands.append(k)
        # 先精确命中（图号本身就是某产品根）
        for k in _cands:
            if k in _pref_map:
                return _pref_map[k]
        # 再逐级剥离：每个候选各自剥，别只剥第一个
        for k in _cands:
            while k:
                _prev = k
                k = re.sub(r'[-_][^-_]+$', '', k)
                if k in _pref_map:
                    return _pref_map[k]
                if k == _prev:        # 已无可剥离的尾段（如 RAW-316L → RAW），防死循环
                    break
        return ""
    for _row in list(parts) + list(assemblies):
        _pf = _prod_prefix_of(_row)
        _row["product_prefix"] = _pf
        _row["product_name"] = _pref_name.get(_pf, _pf)

    # 缺尺寸原因分桶 —— 「缺 N 行」是没法干活的说法，要拆成能分工的三类：
    #   无独立图 → 采购/ERP 补规格；外形未分离 → 拆单员核对视图；有外形缺截面 → 补一个数。
    _gap_kinds = {}
    for _p in parts:
        _r = str(_p.get("size_gap_reason") or "")
        if not _r:
            continue
        for _tag in ("无独立图", "外形未分离", "有外形"):
            if _r.startswith(_tag):
                _gap_kinds[_tag] = _gap_kinds.get(_tag, 0) + 1
                break
        else:
            _gap_kinds["缺尺寸"] = _gap_kinds.get("缺尺寸", 0) + 1

    # ★ 2026-11-30（BTT1174 实报「产品没有规格/件号/图号」）：
    #   模型 BOM 路径会用这里返回的 roots 重建产品层，并**丢弃 cad_recognize 产出的
    #   合成产品根**。标题栏 `組立尺寸` 只存在于 tb_meta，若 roots 不带 spec，
    #   产品行到落库时就永远是空规格。这里把标题栏身份/外廓显式挂到根元数据。
    _tb_spec = str((tb_meta or {}).get("spec") or "").strip()
    _tb_code = str((tb_meta or {}).get("root_code")
                   or (tb_meta or {}).get("drawing_no") or "").strip()
    _tb_name = str((tb_meta or {}).get("name") or "").strip()
    _tb_dims = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", _tb_spec)[:3]]
    _tb_l, _tb_w, _tb_h = (_tb_dims + [None, None, None])[:3]

    def _root_meta(r):
        _no = str(r.get("drawing_no") or "").strip()
        _spec = str(r.get("spec") or "").strip()
        _is_tb_root = bool(_tb_code and _no == _tb_code)
        _l = _w = _h = None
        if _is_tb_root and _tb_spec:
            _spec = _spec or _tb_spec
            _l, _w, _h = _tb_l, _tb_w, _tb_h
        return {"drawing_no": _no,
                "name": str(r.get("name") or (_tb_name if _is_tb_root else "")),
                "material": str(r.get("material") or ""),
                "surface_treatment": str(r.get("surface_treatment") or ""),
                "spec": _spec,
                "spec_source": ("drawing_text_overall" if (_is_tb_root and _tb_spec)
                                else ""),
                "net_l": _l, "net_w": _w, "net_h": _h,
                "net_src": ("cad_text_overall" if (_is_tb_root and _tb_spec) else "")}

    meta = {"project_name": str(tree.get("project_name") or ""),
            "root_count": len(roots),
            "node_count": len(parts) + len(assemblies),
            "part_rows": _count_rows(parts)[0], "asm_rows": len(assemblies),
            "raw_rows": n_raw,
            "missing_size": n_missing_size,
            "size_check_flag": n_flag,
            "rolled_rows": n_rolled,
            # 缺尺寸按原因分类（几何无解 / 缺截面 / 外形未分离），供报告分桶展示
            "size_gap_kinds": _gap_kinds,
            # 根产品清单 —— 调用方据此把「按根分组」的 parts/assemblies 各自建一棵树
            "roots": [_root_meta(r) for r in roots]}
    log.append(f"[cad·模型] 层级由明细表归属计算：{len(roots)} 个根 / "
               f"{len(parts)} 行（含原材料 {n_raw} 行）｜"
               f"子树卷算补重量 {n_rolled} 个部件｜"
               f"缺尺寸 {n_missing_size} 行｜同族离群待复核 {n_flag} 行")
    return parts, (assemblies or None), meta


def _delete_guard_hint(e):
    """异常由**运行环境注入的删除护栏**造成时，返回给用户看的说明；否则 None。

    ★ 2026-11-19 服务器实录：日志「三层解析失败 (OSError: [safe-delete]
      [SAFE_DELETE_FAIL_CLOSED] ... windows-sandbox-recycle-bin-unavailable) → 0 部件」。
      既不是图纸问题也不是代码问题，而是**服务进程是在会注入 sitecustomize 删除钩子的
      终端里启动的**（钩子把删除改成「移回收站 + 批量删除守卫」，服务器盘的回收站不可用
      → fail-closed 抛错）。临时文件清理已改为尽力而为（见 common/delete_guard），
      这里只把成因讲清楚，免得用户以为是图纸坏了。
    """
    from common import delete_guard as _dg
    if not _dg.is_delete_guard_error(e):
        return None
    return ("[cad] ⚠ 这是**运行环境的文件删除护栏**在拦临时文件清理，不是图纸问题："
            "服务进程里被注入了 sitecustomize 型「安全删除」钩子（删除先移回收站、再过"
            "批量删除守卫），该盘的回收站不可用时会直接报错。临时文件清理已改为尽力而为"
            "（删不掉就留着，不打断解析）；请用普通 cmd 或双击「启动服务.bat」启动服务，"
            "不要在会注入删除护栏的开发/代理终端里起进程。")


def _cad_product_identity(parts, assemblies=None, fallback="", title_meta=None):
    """从 DWG 矢量解析结果里推「这张图的产品名/图号」。

    2026-10-09 修的坑：cad 模式以前**从不回写** CONFIG["product_name"]，于是任何 DWG
    解析出来的产品根节点都顶着上一次残留的值（默认值 SBF-STR-1400QK 是 demo 时代的
    样例产品），跟当前图纸毫无关系；一旦图里恰好有同号部件，界面上就出现两个一样
    的名字，且无法解释「为什么它叫这个」。

    取名口径（可信度从高到低，全部取自图纸本身）：
      ① 顶层总装节点（parent 为空 且 node_type=='P'）的 part_no —— 这就是总装件图号
      ② 顶层总装节点的 name（图号缺失时，至少有中文产品名）
      ③ 部件表 assemblies 里 parent 为空的那一项
      ④ 都推不出来 → 用 fallback（一般是文件名 stem）
     注意：绝不回退到 CONFIG 旧值 —— 那正是这个 bug 的来源。
    """
    def _clean_product_name(v):
        """洗掉分页/序号尾巴：解析器给顶层件起名时可能带上 -P1 / _P12 / -1，
        那是分页器的产物，不是产品名的一部分。"""
        v = str(v or "").strip()
        # 只削「分页后缀」(-P1 / _P12)。绝不能再削纯数字尾巴 ——
        # CP-15 / SBF-STR-1400QK 这类真图号末尾的数字是有含义的。
        return re.sub(r"[-_]P\d+$", "", v).strip()

    def _looks_like_code(s):
        """像图号/代号：含字母或数字、不是纯中文、长度 2~40、不是尺寸串。"""
        s = str(s or "").strip()
        if not (2 <= len(s) <= 40):
            return False
        if re.search(r"[\u4e00-\u9fff]", s):
            return False          # 纯中文名不算图号（那是名称不是代号）
        if re.fullmatch(r"[\d.\-*xXtTlL°%\s]+", s):
            return False          # 25*12.5*0.9t*2709L 这类是规格串，不是图号
        return True

    cands = []          # [(优先级, 值)]
    for p in (parts or []):
        if str(p.get("parent") or "").strip():
            continue
        if str(p.get("node_type") or "").upper() not in ("P", ""):
            continue
        no = str(p.get("part_no") or "").strip()
        nm = str(p.get("name") or "").strip()
        if _looks_like_code(no):
            cands.append((0, no))
        if nm:
            cands.append((1, nm))
    for a in (assemblies or []):
        if str(a.get("parent") or "").strip():
            continue
        no = str(a.get("part_no") or "").strip()
        nm = str(a.get("name") or "").strip()
        if _looks_like_code(no):
            cands.append((2, no))
        if nm:
            cands.append((3, nm))
    # 标题栏元数据（图块属性直读）最高优先级：它才是这张图真正的产品身份，
    # 避免被明细表里的借用件/标准件图号抢走根节点名（详见 2026-10-10 明细表修复）。
    if title_meta:
        tno = str(title_meta.get("drawing_no") or "").strip()
        tnm = str(title_meta.get("name") or title_meta.get("drawing_name") or "").strip()
        if _looks_like_code(tno):
            cands.insert(0, (-1, tno))
        if tnm:
            cands.insert(0, (-2, tnm))
    if cands:
        cands.sort(key=lambda x: x[0])
        return _clean_product_name(cands[0][1])
    return _clean_product_name(str(fallback or ""))


def cad_img_dir_for(stem):
    """DWG/DXF 预览图目录：<result_root>/<stem>解析结果/dwg_img。

    与 vlm(PDF) 的 pdf_img 对称 —— PDF 走 page_XX.png，DWG/DXF 走这里的一张整体预览图，
    便于人工做「图纸 vs 解析出 BOM」的图片对照。"""
    return _engine().norm_path(os.path.join(_engine().resolve_result_dir(stem), "dwg_img"))

# ============ 4. 输出（层级推断 / 装配节点重建 / 气泡标注绑定）============


def _cad_partno_parent_candidates(no):
    """件号 → 可能的父件代号（长的排前面，越具体越优先）。
    ★ 阶段二：正文见 business_logic.biz_bom_tree_build._cad_partno_parent_candidates（本函数为兼容入口）。"""
    from business_logic.biz_bom_tree_build import _cad_partno_parent_candidates as _impl
    return _impl(no)


def _cad_rebuild_assembly_nodes(parts, log=None):
    """中间组件层确定性重建（靠「≥2 个子件共享同一前缀代号」重建）。
    ★ 阶段二：正文见 business_logic.biz_bom_tree_build._cad_rebuild_assembly_nodes（本函数为兼容入口）。"""
    from business_logic.biz_bom_tree_build import _cad_rebuild_assembly_nodes as _impl
    return _impl(parts, log)


def _cad_infer_hierarchy(parts, assemblies=None, product_no="", product_name="", log=None):
    """按图号前缀自动推导父子层级。
    ★ 阶段二：正文见 business_logic.biz_bom_tree_build._cad_infer_hierarchy（本函数为兼容入口）。"""
    from business_logic.biz_bom_tree_build import _cad_infer_hierarchy as _impl
    return _impl(parts, assemblies, product_no, product_name, log)


def _cad_seq_int(s):
    """明细表序号 / 图面球标 → int；不是序号返回 None。

    支持 ASCII 数字（"7"）、带圈序号（"①"→1）、以及 "①-2"/"12a" 这类取前导数字。
    """
    s = str(s or "").strip()
    if not s:
        return None
    if s.isascii() and s.isdigit():
        try:
            return int(s)
        except Exception:
            return None
    if len(s) == 1 and s in _CAD_CIRCLED_SEQ:
        return _CAD_CIRCLED_SEQ[s]
    if len(s) == 1 and s.isdigit():
        # 单个非 ASCII 数字（全角 ７ 等）→ 用 unicodedata 折成 ASCII 再试
        try:
            import unicodedata
            _a = unicodedata.normalize("NFKC", s)
            return int(_a) if _a.isdigit() else None
        except Exception:
            return None
    _m = re.match(r"^(\d+)", s)
    return int(_m.group(1)) if _m else None


def _cad_row_face_dims(p):
    """部件行**已知**的「面内两维」（长, 宽，降序）；取不到 → ()。

    只用于异形轮廓的一致性校验：行的规格是明细表给的话，轮廓宽高必须和它对得上，
    否则说明引线箭头指到了邻件上 —— 宁可不挂形状，也不把 A 件的轮廓挂到 B 件。
    """
    try:
        L = float(p.get("length") or 0)
        W = float(p.get("width") or 0)
    except (TypeError, ValueError):
        L = W = 0.0
    if L > 0 and W > 0:
        return max(L, W), min(L, W)
    _ol = p.get("outline_mm") or {}
    try:
        L = float(_ol.get("L") or 0)
        W = float(_ol.get("W") or 0)
    except (TypeError, ValueError):
        L = W = 0.0
    if L > 0 and W > 0:
        return max(L, W), min(L, W)
    try:
        from common.spec_geom import parse as _sp_parse
        _d = _sp_parse(p.get("spec")) or {}
        vals = sorted([float(v) for v in (_d.get("dims") or []) if v], reverse=True)
    except Exception:                                        # noqa: BLE001
        return ()
    return (vals[0], vals[1]) if len(vals) >= 2 else ()


def _cad_attach_balloon_profile(p, c, n, log):
    """球标绑到的轮廓是**异形** → 把真实轮廓（点集+面积+形状）挂到部件行。

    ★ 2026-10-31（异构件无法解析的根因之一）：三段绑定早就把
      「明细表序号 ↔ 球标 ↔ 引线箭头 ↔ 轮廓」连好了，却只取轮廓的**包围盒宽高**
      写进 spec —— 点集在这一步被扔掉。实测一张 26款大配饰屋图纸有 67 个异形闭合
      轮廓，BOM 行里带真实轮廓的 0 个：算料按 L×W（多算缺角那块），3D 建个大方块。
      本函数只做透传 + 一道尺寸一致性护栏，不参与识别、不喂模型。
    """
    if not isinstance(c, dict) or not isinstance(p, dict) or p.get("profile"):
        return False
    try:
        from common.part_profile import is_irregular, profile_of
        pf = profile_of(c)
    except Exception:                                        # noqa: BLE001
        return False
    if not is_irregular(pf):
        return False
    try:
        pw, ph = float(pf.get("w") or 0), float(pf.get("h") or 0)
        _area = float(pf.get("area_mm2") or 0)
    except (TypeError, ValueError):
        return False
    if pw <= 0 or ph <= 0 or _area <= 0:
        return False
    fd = _cad_row_face_dims(p)
    if fd:
        if abs(max(pw, ph) - fd[0]) > 0.08 * fd[0] or abs(min(pw, ph) - fd[1]) > 0.08 * fd[1]:
            log.append(f"[球标] 序号{n} 轮廓 {pw:g}×{ph:g} 与该行的 {fd[0]:g}×{fd[1]:g} 对不上"
                       f"→ 真实轮廓不挂（引线箭头可能指到邻件）")
            return False
    p["profile"] = pf
    p["_profile_src"] = f"球标{n}→引线→轮廓"
    p["outline_area_m2"] = round(_area / 1e6, 6)
    if pf.get("shape_kind"):
        p["shape_kind"] = str(pf.get("shape_kind"))
    _cad_attach_shape_features(p)
    _hint = ""
    if p.get("shape_features"):
        try:
            from common.part_features import summary_cn
            _hint = "·" + summary_cn(p["shape_features"])
        except Exception:                                    # noqa: BLE001
            _hint = ""
    log.append(f"[球标] 序号{n} {p.get('name', '')} → 异形真实轮廓 "
               f"{pf.get('shape_kind')} 面积 {pf.get('fill_ratio')} 填充率"
               f"·{_area / 1e6:.4f}m²（包围盒 {pw:g}×{ph:g}）{_hint}")
    return True


def _cad_bind_balloons(parts, leaders, texts, dims, contours, log=None):
    """件号球标 → 引线 → 部件轮廓 三段确定性绑定，从图面证据回填规格。

    链条（每段都有唯一性校验，任何一环断裂就放弃并留痕，绝不猜）：
      ① 明细表序号(N) ↔ 图面球标文本(N)（纯数字文本，层 dim）；
      ② 球标 → 引线：引线末端与球标文本距离 ≤80mm，取最近一条；
      ③ 引线箭头端(第一顶点) → 轮廓：bbox 包含尖端取面积最大，否则 30mm 内最近；
         共尖引线（分支式球标共用箭头段）先解析到主干引线的真箭头再找轮廓；
      ④ 证据 → 规格：bbox 宽高 + **落在该轮廓 bbox 内部**的线性标注值
         （dimtype & 7 ∈ {0,1}，角度/半径值一律排除；只认两类：与 bbox 宽/高
         吻合的「确认型」，和明显小于短边的「厚度型」）。
         实测教训：图面「80」是双板总宽标注（定义点只跨 40），若按「bbox 外扩
         30mm 内的标注都算证据」会被当成第三维 → 算出 954*80*40 这种假规格。
         恰好 2 个值 → 填「长*宽」并注明缺一维；恰好 3 个 → 填完整三维；
         >3 个 → 证据歧义，不填（宁缺勿错，交人工/副驾驶）。
      ⑤ 绑到的轮廓若是**异形**（L/U/弧/切角，填充率<97%）→ 把真实点集/面积挂到行上
         （见 `_cad_attach_balloon_profile`）。这一步对**已有规格的明细表行也做**：
         规格里的两个数是包围盒，异形件缺的那块料只有点集说得清。
    """
    import math as _m
    log = log if log is not None else []
    if not leaders or not texts or not contours:
        return parts
    # ① 明细表序号 → 部件行
    seq_map = {}
    for p in parts or []:
        _v = _cad_seq_int(p.get("_seq") or p.get("seq"))
        if _v is not None:
            seq_map.setdefault(_v, p)
    if not seq_map:
        return parts
    # ② 图面球标（纯数字文本且值命中明细表序号）
    # ★ 2026-10-19 防重复（用户实测日志同一条 [球标] 连打 3 遍）：同一颗球标文本
    #   在图里常被画两遍（双击复制 / TEXT+MTEXT 叠放），不去重就重复绑定重复记日志 ——
    #   且「歧义不填」分支不填 spec，挡不住后续重放，重复会无限叠加。
    balloons = []
    _seen_bal = set()
    for t in texts or []:
        _v = _cad_seq_int(t.get("text"))
        pos = t.get("pos")
        if not pos or _v is None:
            continue
        if _v not in seq_map:
            continue
        _k = (_v, round(float(pos[0]), 1), round(float(pos[1]), 1))
        if _k in _seen_bal:
            continue
        _seen_bal.add(_k)
        balloons.append((_v, pos))
    if not balloons:
        return parts

    lds = [g.get("points") for g in leaders if len(g.get("points") or []) >= 2]

    def _seg_dist(p, a, b):
        dx, dy = b[0] - a[0], b[1] - a[1]
        L2 = dx * dx + dy * dy
        if L2 <= 1e-12:
            return _m.hypot(p[0] - a[0], p[1] - a[1])
        t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L2))
        return _m.hypot(p[0] - (a[0] + t * dx), p[1] - (a[1] + t * dy))

    def _path_dist(p, pts):
        return min(_seg_dist(p, pts[i], pts[i + 1]) for i in range(len(pts) - 1))

    n_fill2 = n_fill3 = 0
    n_prof = 0              # 挂上真实轮廓（异形件）的行数
    _bound_n = set()          # 同一序号只绑一次：一颗部件一颗球标，重复位置/重复放置不重算不重记
    for n, pos in balloons:
        p = seq_map[n]
        _need_spec = not str(p.get("spec") or "").strip()
        # ② 球标 → 最近引线（末端 ≤80mm）
        cand = [pts for pts in lds
                if _m.hypot(pts[-1][0] - pos[0], pts[-1][1] - pos[1]) <= 80]
        if not cand:
            continue
        cand.sort(key=lambda pts: _m.hypot(pts[-1][0] - pos[0], pts[-1][1] - pos[1]))
        if n in _bound_n:
            continue          # 该序号已绑定过（找到引线即算）——重复球标不再重算/重复记日志
        _bound_n.add(n)
        pts = cand[0]
        tip = pts[0]
        # ③a 共尖引线：箭头端恰好落在另一条引线路径上 → 真箭头在那条的起点
        for other in lds:
            if other is pts:
                continue
            if _seg_dist(tip, other[0], other[1]) <= 0.5 or _path_dist(tip, other) <= 0.5:
                tip = other[0]
                break
        # ③b tip → 轮廓（退化轮廓/点轮廓 w 或 h < 1mm 不参与 —— 实测会接走总长标注）
        c = None
        inside = []
        for c2 in contours:
            if c2.get("is_outline"):
                continue      # 整图外框：bbox 兜住所有引线箭头，会把 589m² 外框绑成部件
            b = c2.get("bbox")
            if not b or len(b) < 4:
                continue
            if (c2.get("width") or 0) < 1 or (c2.get("height") or 0) < 1:
                continue
            if b[0] - 0.5 <= tip[0] <= b[2] + 0.5 and b[1] - 0.5 <= tip[1] <= b[3] + 0.5:
                inside.append((c2.get("area") or 0, id(c2), c2))
        if inside:
            inside.sort(key=lambda x: (-x[0], x[1]))
            c = inside[0][2]
        else:
            best = None
            for c2 in contours:
                if c2.get("is_outline"):
                    continue
                b = c2.get("bbox")
                if not b or len(b) < 4:
                    continue
                if (c2.get("width") or 0) < 1 or (c2.get("height") or 0) < 1:
                    continue
                dx = max(b[0] - tip[0], 0.0, tip[0] - b[2])
                dy = max(b[1] - tip[1], 0.0, tip[1] - b[3])
                d = _m.hypot(dx, dy)
                if d <= 30 and (best is None or d < best[0]):
                    best = (d, c2)
            c = best[1] if best else None
        if c is None:
            if _need_spec:
                log.append(f"[球标] 序号{n} {p.get('name','')} 引线箭头落点周边 30mm 无轮廓"
                           f"→ 规格证据缺失，留空报警")
            continue
        # ★ 2026-10-31（异构件）：绑到的轮廓若是异形，把真实点集/面积挂到行上。
        #   明细表已给规格的也要挂 —— 规格里那两个数是**包围盒**，缺角/弧形那块料
        #   只有点集说得清；这一步只补形状，不回写规格（规格以明细表为准）。
        if _cad_attach_balloon_profile(p, c, n, log):
            n_prof += 1
        if not _need_spec:
            continue
        # ④ 证据值集合 = bbox 宽高 + bbox 外扩 30mm 内的线性标注值
        w = round(float(c.get("width") or 0), 1)
        h = round(float(c.get("height") or 0), 1)
        vals = set()
        if w >= 1:
            vals.add(w)
        if h >= 1:
            vals.add(h)
        x0, y0, x1, y1 = c["bbox"]
        for dm in dims or []:
            try:
                if int(str(dm.get("type") or 0)) & 7 not in (0, 1):
                    continue                          # 角度(2)/直径(3)/半径(4) 排除
            except (ValueError, TypeError):
                continue
            v = dm.get("value")
            pp = dm.get("pos")
            if not isinstance(v, (int, float)) or not pp:
                continue
            # 文字中点必须**落在轮廓 bbox 内**（不外扩）：外扩会把邻件标注收进来
            if not (x0 <= pp[0] <= x1 and y0 <= pp[1] <= y1):
                continue
            vv = round(float(v), 1)
            _short = min(w, h) if w and h else 0
            if w and h and (abs(vv - w) <= 1 or abs(vv - h) <= 1):
                vals.add(vv)                          # 确认型：与 bbox 宽/高吻合
            elif _short and 1 <= vv < _short * 0.6:
                vals.add(vv)                          # 厚度型：明显小于短边
        vals = {v for v in vals if v >= 1}
        p["_spec_evidence"] = {"balloon": n, "bbox": [w, h],
                               "linear_dims": sorted(vals)}
        sv = sorted(vals, reverse=True)
        if len(sv) == 3:
            p["spec"] = "*".join(f"{v:g}" for v in sv)
            # ★ 2026-10-29 直接用 sv 三个值填 L/W/H（sv 降序 = 长/宽/厚），
            #   省下游 parse_spec_dims 再解析一遍。
            p["length"], p["width"], p["thickness"] = float(sv[0]), float(sv[1]), float(sv[2])
            p["_spec_src"] = f"球标{n}→引线→轮廓（三维证据）"
            n_fill3 += 1
            log.append(f"[球标] 序号{n} {p.get('name','')} → 轮廓 {w:g}×{h:g}"
                       f"+线性标注 → 规格 {p['spec']}")
        elif len(sv) == 2:
            p["spec"] = "*".join(f"{v:g}" for v in sv)
            p["length"], p["width"] = float(sv[0]), float(sv[1])
            p["_spec_src"] = f"球标{n}→引线→轮廓（缺一维，多为厚度，待人工/图纸补齐）"
            n_fill2 += 1
            log.append(f"[球标] 序号{n} {p.get('name','')} → 轮廓 {w:g}×{h:g}"
                       f"→ 规格 {p['spec']}（缺一维，多为厚度，待人工/图纸补齐）")
        else:
            # 日志只展示前 12 个证据值（完整列表始终在 _spec_evidence 里）——
            # 绑到巨型图框级轮廓时会吞 99 个标注值，全量打日志就是一堵数字墙
            _show = sv[:12] + (["…共%d个" % len(sv)] if len(sv) > 12 else [])
            log.append(f"[球标] 序号{n} {p.get('name','')} → 轮廓 {w:g}×{h:g}，"
                       f"证据值 {_show} → 歧义不填")
    if n_fill3 or n_fill2 or n_prof:
        log.append(f"[球标] 三段绑定完成：完整规格 {n_fill3} 行 / 缺一维 {n_fill2} 行"
                   f"·真实异形轮廓 {n_prof} 行（未绑定的留空报警，绝不硬猜）")
    return parts


# ============ 输出（源 DWG/DXF 定位 · 2026-10-15 自 web_gui.py 下沉）============
def find_dwg_source(key, stems, root):
    """在 result_root 下查找源 DWG/DXF（用于缺预览时最好补渲染一次）。

    key 参数保留是为了与旧调用方（web_gui.py `_find_dwg_source(key, stems, root)`）同签名，
    正文并不使用它。搜索顺序：① root 下 `{stem}.dwg/.dxf`；② root 下 `{stem}解析结果/`；
    ③ root 的下一级子目录中同名文件。
    """
    if not root:
        return ""
    for st in stems:
        for ext in (".dwg", ".dxf"):
            c = os.path.join(root, st + ext)
            if os.path.isfile(c):
                return c
            c2 = os.path.join(root, st + "解析结果", st + ext)
            if os.path.isfile(c2):
                return c2
    try:
        for d in os.listdir(root):
            dd = os.path.join(root, d)
            if not os.path.isdir(dd):
                continue
            for st in stems:
                for ext in (".dwg", ".dxf"):
                    p = os.path.join(dd, st + ext)
                    if os.path.isfile(p):
                        return p
    except Exception:                                         # noqa: BLE001
        pass
    return ""


_VIEW_WORD_RE = re.compile(
    r"(?<![A-Za-z])(ELEVATION|SECTION|PLAN|VIEW|DETAIL|PERSPECTIVE|AXONOMETRIC)(?![A-Za-z])",
    re.IGNORECASE)
_SCALE_RE = re.compile(r"(?:比例|SCALE)?\s*1\s*[:：]\s*\d+")


def _cad_drop_view_title_rows(parts, log=None):
    """丢掉「视图标题」冒充的部件行（2026-11-03 A12 实测）。

    A12 是 6 页 A3 图册、模型空间只有 1 行真实属性块；AI 视觉读图把图签上的视图名
    （FRONT ELEVATION / LIGHT ELEVATION / PLAN SECTION-1/2 / SECTION / W&J Vertical
    niches）当成了部件行，remark 恰好就是「立面图 1:30」这类图名+比例。

    判据（双条件同时成立才丢）：
      ① 无规格、无材质 —— 不是任何真实构件行的形态；
      ② 名称含视图关键字（ELEVATION/SECTION/PLAN/VIEW/DETAIL…）
         或 remark 带比例标注（1:30）。
    ★ 不能把 part_no 当证据：AI 会把图签分区号（A12/B/B1/D/E/F）填成 part_no，
      实测这 6 行的 part_no 正是分区号而不是图号。
    只删不补：被删行写进日志，数量可核对。真构件哪怕名字里有 SECTION 字样，
    只要带了规格/材质就不会命中①。
    """
    log = log if log is not None else []
    kept, dropped = [], set()
    for p in (parts or []):
        name = str(p.get("name") or "").strip()
        remark = str(p.get("remark") or "")
        empty_row = not str(p.get("spec") or "").strip() \
            and not str(p.get("material") or "").strip()
        looks_view = bool(_VIEW_WORD_RE.search(name)) or bool(_SCALE_RE.search(remark))
        if empty_row and looks_view:
            dropped.add(name)
            continue
        kept.append(p)
    if dropped:
        # ★ 这些视图名常被 AI 当成「分组父件」（实测 G9/K187/Skirting 的 parent 就是
        #   FRONT ELEVATION、ST/PR 型材挂在 LIGHT ELEVATION）。节点删了、引用还在会让
        #   下游把部件挂到不存在的节点上或再生成幽灵层 → 统一改挂顶层（产品根）。
        _refixed = 0
        for p in kept:
            for k in ("parent", "source"):
                if str(p.get(k) or "").strip() in dropped:
                    p[k] = ""
                    _refixed += 1
        parts[:] = kept
        log.append("[cad·清理] 视图标题冒充部件 %d 行已丢弃（无规格/材质且是图名）：%s"
                   "；挂在这些图名下的 %d 处 parent/source 已改挂顶层"
                   % (len(dropped), "、".join(sorted(dropped)[:8]), _refixed))
    return len(dropped)


def _cad_mark_confidence(parts, log=None):
    """给部件行补 confidence / need_review / review_reasons（只加字段，不改值）。

    2026-11-03 立规：CAD 结果要么有证据、要么显式「需人工确认」，不允许把
    「几何凑出来的封闭形状 + 猜的名字」当确定结论下发。评分（确定性链路封顶 0.95）：
      +0.30 规格（非占位符）      +0.20 材质
      +0.15 数量已确认（非 qty_pending）  +0.15 名称非泛化
      +0.10 图号/位号非空        +0.05 有工艺/封边/纹理线索
    低于 0.60、关键字段缺失、或来源是纯几何候选 → need_review=True。
    """
    _GENERIC = {"", "未命名", "未命名部件", "未命名封闭形状", "待确认", "部件", "件",
               "未命名\u96f6\u4ef6", "\u96f6\u4ef6"}
    _PLACE = {"", "?", "？", "待定", "tbd", "n/a", "na", "*", "0", "0*0", "0*0*0"}
    n_rev = 0
    for p in (parts or []):
        reasons = list(p.get("review_reasons") or [])
        score = 0.0
        spec = str(p.get("spec") or "").strip()
        if spec and spec.lower() not in _PLACE:
            score += 0.30
        else:
            reasons.append("规格缺失")
        if str(p.get("material") or "").strip():
            score += 0.20
        else:
            reasons.append("材质缺失")
        try:
            qty = float(p.get("qty") or 0)
        except Exception:                                     # noqa: BLE001
            qty = 0.0
        if qty > 0 and not p.get("qty_pending"):
            score += 0.15
        else:
            reasons.append("数量待确认")
        name = str(p.get("name") or "").strip()
        if name and name not in _GENERIC and "未命名" not in name:
            score += 0.15
        else:
            reasons.append("名称泛化/缺失")
        if str(p.get("part_no") or "").strip():
            score += 0.10
        else:
            reasons.append("无图号/位号")
        if (p.get("processes") or p.get("procs") or p.get("edge")
                or p.get("texture") or p.get("features")):
            score += 0.05
        if str(p.get("_src") or "") in ("contour", "geo_candidate", "shape"):
            reasons.append("来源=纯几何候选")
        conf = p.get("confidence")
        if str(p.get("_src") or "") == "ai":
            import math
            if not isinstance(conf, (int, float)) or isinstance(conf, bool) or not math.isfinite(conf):
                conf = None
                reasons.append("模型未提供有效置信度")
            elif conf < LOW_CONF:
                reasons.append("模型低置信度")
        else:
            conf = max(0.0, min(0.95, round(score, 2)))
        p["confidence"] = conf
        p["need_review"] = bool(p.get("need_review") or conf is None or conf < 0.60 or reasons)
        p["review_reasons"] = list(dict.fromkeys(reasons))
        if p["need_review"]:
            n_rev += 1
    if log is not None and n_rev:
        log.append("[cad·置信度] 低置信度 %d 行需人工确认（阈值 0.60）" % n_rev)
    return n_rev

def _verify_material_texts(parts, layer2, log=None):
    """材质串必须能在图面原文里找到；AI 拼接出来的「A/B」要拆回原文。

    用户实报（2026-11-20）：`水曲柳/南洋金檀木胡桃色` 在 CAD 里根本没有这行字 ——
    实际是图纸两条独立变更说明（「5.增加水曲柳材质」「1.新增南洋金檀木胡桃色材质」），
    VLM 把它们拼成一个材质串，下游再按 / 拆成两条材料行 → 凭空多出第二种基材。
    本函数做三件事：
      ① 整串在任一图面文本里出现过 → 保留（真复合材质）；
      ② 逐段都能在图面找到、但整串没有 → 说明是合并出来的：取第一段非饰面词当基材，
         其余进 texture，并写明来源，不再当复合材质拆行；
      ③ 一段都找不到 → 标 material_ai_unverified/需复核，绝不静默当真。
    """
    import re as _re
    items = []
    for t in (layer2 or {}).get("texts") or []:
        items.append(str(t.get("text") if isinstance(t, dict) else t))
    tb = (layer2 or {}).get("titleblock") or {}
    for k in ("material_lines", "tech_notes", "hardware_lines"):
        items.extend(str(x) for x in (tb.get(k) or []))
    pa = (layer2 or {}).get("paper_annotations") or {}
    for t in (pa.get("texts") or []):
        items.append(str(t.get("text") if isinstance(t, dict) else t))
    hay = "\n".join(items)
    if not hay:
        return 0
    finish_re = _re.compile(r"(色$|色号|木纹|饰面|贴面|油漆|喷漆|喷塑|烤漆|电镀|拉丝|阳极|"
                            r"哑光|亚光|亮光|开放漆|封闭漆|三聚氰胺|防火板|耐磨层)")
    fixed = 0
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        m = str(p.get("material") or "").strip()
        if not m or "/" not in m.replace("／", "/"):
            continue
        if m in hay:
            continue
        segs = [s.strip() for s in m.replace("／", "/").split("/") if s.strip()]
        prefix = ""
        mm = _re.match(r"^([^（(]*)\(([^()（）]+)\)$", m)
        if mm:
            prefix = mm.group(1).strip()
            segs = [s.strip() for s in mm.group(2).replace("／", "/").split("/") if s.strip()]
        present = [s for s in segs if s in hay]
        if present:
            core = next((s for s in present if not finish_re.search(s)), present[0])
            base = (prefix + "(" + core + ")") if prefix else core
            rest = [s for s in present if s != core]
            p["material_raw"] = m
            p["material"] = base
            if rest:
                tex = "/".join(rest)
                old = str(p.get("texture") or "").strip().strip("↑→←↓/ ")
                p["texture"] = (old + "/" + tex) if old and tex not in old else (old or tex)
            note = ("图面无整串「%s」：该串是 AI 合并多条图面说明；"
                    "按原文回退为基材 %s%s（不按 / 拆成第二种基材）"
                    % (m, base, ("，饰面/色号 " + "/".join(rest)) if rest else ""))
            _hits = []
            for _line in items:
                # 一条 MTEXT 里常常是多行变更说明：只摘出真正含该材质词的那一行，
                # 不要把整段技术说明都塞进备注（实测会把「抽盒/拉门扣手」等无关行带进来）。
                for _part in str(_line or "").splitlines():
                    _s = _part.strip()
                    if _s and any(_seg in _s for _seg in present) and _s not in _hits:
                        _hits.append(_s)
            if _hits:
                note += "；图面原文是 %s（独立说明，不是一整串）" % "、".join(
                    "「%s」" % x[:80] for x in _hits[:3])
            p["material_note"] = note
            rm = str(p.get("remark") or "").strip()
            if note not in rm:
                p["remark"] = (rm + "；" + note) if rm else note
            fixed += 1
            if log is not None:
                log.append("[cad·材质原文] %s：%s → %s（%s）"
                           % (str(p.get("name") or "")[:24], m, base, "；".join(rest) or "无饰面"))
        else:
            p["material_ai_unverified"] = True
            p["need_review"] = True
            p.setdefault("review_reasons", []).append("材质串图面未找到：%s" % m)
            if log is not None:
                log.append("[cad·材质原文] ⚠ %s 的材质「%s」图面找不到原文 → 标需复核"
                           % (str(p.get("name") or "")[:24], m))
    # ★ 2026-12-02（用户口径「注意落库数据质量会不会漏材质」）：无「/」的材质串
    #   同样要验原文。AI 常把一条图面说明截成半截 —— 实测 A12 门板图面写
    #   「双层超白钢化夹胶玻璃 P5A防盗 4+1.52 SGP+4=9.52mm P5A」，落库成
    #   「4=9.52mm P5A」，基材名整段丢掉（原文就在 hay 里，不是拆分函数吃掉的）。
    #   只用**包含关系**回填，且原文至少两倍长（丢的是一大截才补）；
    #   「磁铁」「金属」这类短词太泛，一律不动，绝不猜。
    _exact = {str(t).strip() for t in items if str(t).strip()}
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        m = str(p.get("material") or "").strip()
        if len(m) < 6 or "/" in m.replace("／", "/") or m in _exact:
            continue
        cands = [t for t in _exact
                 if m in t and len(t) <= 60 and len(t) >= 2 * len(m)]
        if not cands:
            continue
        full = min(cands, key=len)
        p["material_raw"] = m
        p["material"] = full
        note = "材质串按图面原文还原：「%s」→「%s」（AI 截断，基材名不能丢）" % (m, full)
        p["material_note"] = note
        _rm = str(p.get("remark") or "").strip()
        if note not in _rm:
            p["remark"] = (_rm + "；" + note) if _rm else note
        fixed += 1
        if log is not None:
            log.append("[cad·原文还原] %s：截断串「%s」→ 原文「%s」"
                       % (str(p.get("name") or "")[:24], m, full))
    if fixed and log is not None:
        log.append("[cad·原文还原] 共 %d 行材质串按图面原文/基材回填" % fixed)
    return fixed
