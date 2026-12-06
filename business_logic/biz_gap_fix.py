# -*- coding: utf-8 -*-
"""biz_gap_fix —— AI 补缺 / 补料 / 富化回填（权威数据不被覆盖）。

2026-10-20 自 business_logic/biz_bom_pipeline.py 拆出：_apply_gap_fix（部件级按 ref/名称匹配回填）、
_apply_frame_enrich（部件级按名称匹配）、_cad_finalize_enrich（cad 模式合并工序收口：
enrich 一次性回填 or _ai_read_frames 单入口回退）、_ai_supplement_bom（旧全量补料入口）。

2026-10-20 monolith split：正文自 business_logic/biz_bom_pipeline.py 按职责迁出，
门面 biz_bom_pipeline 保留全量同名 re-export，调用方无感。
"""
# 自举：直接 import 本模块（测试/工具）时项目根可能不在 sys.path
import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT, _os.path.join(_ROOT, "business_logic"), _os.path.join(_ROOT, "common")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)


import json
import os
import re

from business_logic.biz_ai_read import (
    _AI_READ_IMG_MAX_SIDE,
)
from common.vlm_prompt_bits import VISION_FIRST_RULE

def _ai_upsert_bought_price(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_master_upsert.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "_ai_upsert_bought_price", spy) 即生效
    （与引擎侧 _l_bset()._ai_upsert_bought_price() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._ai_upsert_bought_price(*_a, **_k)


def _ai_upsert_conversion(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_master_upsert.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "_ai_upsert_conversion", spy) 即生效
    （与引擎侧 _l_bset()._ai_upsert_conversion() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._ai_upsert_conversion(*_a, **_k)


def _ai_upsert_material_price(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_master_upsert.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "_ai_upsert_material_price", spy) 即生效
    （与引擎侧 _l_bset()._ai_upsert_material_price() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._ai_upsert_material_price(*_a, **_k)


def _norm_ai_spec(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_master_upsert.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "_norm_ai_spec", spy) 即生效
    （与引擎侧 _l_bset()._norm_ai_spec() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._norm_ai_spec(*_a, **_k)


def _ai_read_frames(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_ai_read.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "_ai_read_frames", spy) 即生效
    （与引擎侧 _l_bset()._ai_read_frames() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._ai_read_frames(*_a, **_k)


def _collect_ai_images(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_ai_read.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "_collect_ai_images", spy) 即生效
    （与引擎侧 _l_bset()._collect_ai_images() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._collect_ai_images(*_a, **_k)


def _frame_img_part(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_ai_read.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "_frame_img_part", spy) 即生效
    （与引擎侧 _l_bset()._frame_img_part() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._frame_img_part(*_a, **_k)


def _vlm_chat_hb(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_ai_read.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "_vlm_chat_hb", spy) 即生效
    （与引擎侧 _l_bset()._vlm_chat_hb() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._vlm_chat_hb(*_a, **_k)


def _engine():
    """引擎依赖门面：委托 business_logic.biz_bom_pipeline._engine()。

    注入状态（m）只存在于门面一份（backend.engine_bom._l_bset 注入）；
    子模块不 import 门面顶层，避免 spec_from_file_location 双载时状态分裂。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._engine()


# ==========================================================================
# ★ 合并回填（2026-10-16）：回填逻辑收敛到下面两个入口，避免两套实现漂移。
#   · _apply_gap_fix   —— 补缺段（unit/conv/price/bought_price/
#                         requirements/spec_translations/part_enrich）；支持传入 by_name/by_ref
#                         【多行】索引（★ 2026-10-16f：由 _ai_read_frames 按产品成组构建，
#                         同名/同图号可对应多行，逐行都补）。
#   · _apply_frame_enrich —— 逐帧读图段（part_enrich 按名称匹配【含部件】+ 图框级 requirements
#                         合并进 tb_meta），与旧 _ai_read_frames 逐条等价。
#   cad 单调用：enrich 非空时 _apply_gap_fix(+_apply_frame_enrich)；enrich 缺失时单入口
#   _ai_read_frames（内部也走 _apply_gap_fix，by_name/by_ref 多行）。
#   vlm/img：经 _finalize_vlm_parse→_ai_supplement_bom（单调用，ref 单值匹配，维持原语义）。
#   ★ 2026-11-25（用户口径「AI 不返回工序」）：两段都不再写 processes；
#     工序只在解析末尾由 business_logic.bom_rules.apply_rule_fields 统一落值。
#   两段的匹配口径刻意不同：补缺按 ref/名称（部件权威），逐帧按名称（含部件，图号常缺/不规范）。
# ==========================================================================
def _deterministic_spec_row(p):
    """该行规格已有**图纸确定性证据**（三视图/标注链/轮廓），AI 不许再改。

    ★ 2026-11-20 实报：board_geometry 已按前视标注把层板写成「560×待补×20」
    （进深图面无标注，只能待补），但 parse_spec 遇到「待补」返回 None，
    旧判据 `parse_spec(spec) is None` 就把它当成「没有规格」，
    让 gapfill 的 AI 值 560x260x20 覆盖上来 —— 图上根本没有 260 这个数。
    所以：只要 spec_source 是确定性来源、或行是产品总装行，AI 的规格一律只读不写。
    """
    if not isinstance(p, dict):
        return False
    if p.get("_is_product_row"):
        return True
    src = str(p.get("spec_source") or "").strip()
    if src and src.lower() not in ("ai", "vlm", "model"):
        return True
    return bool(p.get("dim_evidence"))


def _apply_gap_fix(parts, tb_meta=None, data=None, cfg=None, log=None,
                  by_name=None, by_ref=None):
    """统一「AI 补缺」确定性回填入口（行为与旧 _ai_supplement_bom「③ 应用结果」逐行等价）。

    入参 data = AI 返回的 enrich/gap_fix 段（unit_fixes/price_fixes/bought_price_fixes/
    requirements/spec_translations/part_enrich）。AI 工序字段即使返回也一律忽略。
    by_name / by_ref：★ 2026-10-16f 可选——传入由 _ai_read_frames 构建的【多行】匹配索引
    （同名/同图号可对应多个产品下的多行，逐行都补）；不传则退回旧的「ref 单值」索引
    （cad 单调用主路径维持原语义）。返回 stat dict。副作用：就地改 parts + 物料主档 +
    tb_meta["requirements"]。"""
    log = log if log is not None else []
    parts = list(parts or [])
    cfg = cfg or _engine().CONFIG.get("vlm", {}) or {}
    data = data or {}
    _NOT_A_PROCESS = globals().get("_NOT_A_PROCESS") or set()
    # 回填索引：ref（图号/名称）优先，名称兜底（多行：同名/同图号可对应多行）
    if by_ref is None:
        by_ref = {}
        for p in parts:
            _pn = str(p.get("part_no") or p.get("drawing_no") or p.get("name") or "").strip()
            _nm = str(p.get("name") or "").strip()
            _ref = _pn or _nm
            if _ref:
                by_ref.setdefault(_ref, []).append(p)
    if by_name is None:
        by_name = {}
        for p in parts:
            _nm = _engine()._norm_name(p.get("name"))
            if _nm and len(_nm) >= 2:
                by_name.setdefault(_nm, []).append(p)

    def _find(ref_or_name):
        """返回匹配到的部件列表（多行）。名称优先、图号兜底、字面名称兜底。"""
        if not ref_or_name:
            return []
        _s = str(ref_or_name).strip()
        _nm = _engine()._norm_name(_s)
        if _nm and _nm in by_name:
            return list(by_name[_nm])
        if _s in by_ref:
            return list(by_ref[_s])
        for _lst in by_name.values():
            for p in _lst:
                if str(p.get("name") or "") == _s:
                    return [p]
        return []

    stat = {"units": 0, "prices": 0, "requirements": 0, "specs": 0, "convs": 0,
            "unmatched": 0}
    _conv_dirty = False
    for it in (data.get("unit_fixes") or []):
        _objs = _find(it.get("ref"))
        if not _objs:
            stat["unmatched"] += 1
            continue
        for p in _objs:
            u = _engine().norm_unit(it.get("usage_unit") or "")
        if u in ("件", "个", "套", "块", "张", "米", "m", "kg", "只", "pcs", "piece"):
            p["usage_unit"] = u
            stat["units"] += 1
        cu = _engine().norm_unit(it.get("conv_unit") or "")
        try:
            cf = float(it.get("conv_factor")) if it.get("conv_factor") not in (None, "") else None
        except (TypeError, ValueError):
            cf = None
        if not (cu and cf and cf > 0) or cu == u:
            continue
        _mat = str(p.get("material") or "")
        _mdb = _engine().material_db()
        _in_db = _mat in getattr(_mdb, "rows", {})
        if p.get("usage_locked") and _engine().norm_unit(p.get("usage_unit") or ""):
            _eff = _engine().norm_unit(p.get("usage_unit") or "")
        elif _in_db:
            _eff = _mdb.usage_unit_of(_mat)
        else:
            _eff = u
        if _eff and u and _eff != u:
            log.append(f"[AI补换算] {it.get('ref')} 用量单位 AI={u} ≠ 有效={_eff}，"
                       f"丢弃换算（避免 factor 分母错位）")
            continue
        p["conv_unit"] = cu
        p["conv_factor"] = cf
        stat["convs"] += 1
        if _ai_upsert_conversion(_mat, _eff or u, cu, cf, log):
            _conv_dirty = True
    if _conv_dirty:
        _engine().reset_unit_db()
    for it in (data.get("price_fixes") or []):
        m = str(it.get("material") or "").strip()
        if not m:
            continue
        if _ai_upsert_material_price(m, it.get("unit_price"), it.get("price_unit"), log):
            stat["prices"] += 1
    for it in (data.get("bought_price_fixes") or []):
        _ref = str(it.get("ref") or "").strip()
        if not _ref:
            continue
        if _ai_upsert_bought_price(_ref, it.get("unit_price"), it.get("price_unit"), log):
            stat["prices"] += 1
    # ★ 2026-11-25（用户口径「工序只能从规则出来」）：AI 补缺不再写 assembly_processes。
    #   工序缺口由 craft_rules 匹配；规则没命中就保留缺口，交给规则页配置。
    _rj = data.get("requirements") or {}
    if _rj and tb_meta is not None:
        _tech = [str(x).strip() for x in (_rj.get("tech_requirements") or []) if str(x).strip()]
        _proc = [str(x).strip() for x in (_rj.get("process_requirements") or []) if str(x).strip()]
        if _tech or _proc:
            _r = tb_meta.setdefault("requirements", {})
            if _tech:
                _r["tech_requirements"] = _engine()._uniq((_r.get("tech_requirements") or []) + _tech)[:20]
            if _proc:
                _r["process_requirements"] = _engine()._uniq((_r.get("process_requirements") or []) + _proc)[:20]
            stat["requirements"] = len(_tech) + len(_proc)
    for it in (data.get("spec_translations") or []):
        _objs = _find(it.get("ref"))
        if not _objs:
            stat["unmatched"] += 1
            continue
        for p in _objs:
            tr = _norm_ai_spec(it.get("spec_translated"))
            if not tr:
                continue
            if _engine().parse_spec(tr) is not None or _engine().parse_spec(p.get("spec", "")) is None:
                p["spec_translated"] = tr
                if _engine().parse_spec(tr) is not None and not _deterministic_spec_row(p):
                    p["spec"] = tr
                stat["specs"] += 1
    for it in (data.get("part_enrich") or []):
        # ★ 2026-10-17：ref 为空时按 name 兜底匹配 —— 提示词要求模型「名称写 name 字段、
        #   ref 仅作兜底回传」，严格遵守指令的响应只带 name；旧代码 _find(it.get("ref"))
        #   在 ref 为空时直接判「未匹配」→ 整批 part_enrich 静默丢弃（AI 读了图却补不进去）。
        #   _apply_frame_enrich 一直是名称优先，此处对齐 docstring「按 ref/名称 匹配」。
        _objs = _find(it.get("ref")) or _find(it.get("name"))
        if not _objs:
            stat["unmatched"] += 1
            continue
        for p in _objs:
            # ★ 2026-11-25：part_enrich 里的 processes 不再落值（工序只从规则出来）。
            _sp = _norm_ai_spec(it.get("spec"))
            if _sp and not _deterministic_spec_row(p) \
                    and _engine().parse_spec(p.get("spec", "")) is None:
                p["spec"] = _sp
                stat["specs"] += 1
            _u = _engine().norm_unit(it.get("usage_unit") or "")
            if _u and not _engine().norm_unit(p.get("usage_unit") or ""):
                p["usage_unit"] = _u
                stat["units"] += 1
            _t = [str(x).strip() for x in (it.get("tech_requirements") or []) if str(x).strip()]
            _pr = [str(x).strip() for x in (it.get("process_requirements") or []) if str(x).strip()]
            if _t:
                p["tech_requirements"] = _engine()._uniq((p.get("tech_requirements") or []) + _t)[:20]
                stat["requirements"] += len(_t)
            if _pr:
                p["process_requirements"] = _engine()._uniq((p.get("process_requirements") or []) + _pr)[:20]
                stat["requirements"] += len(_pr)
    if stat["prices"]:
        log.append(f"⚠ [AI补缺] 模型补充了 {stat['prices']} 项材料单价（标记为「AI估算·待核价」）—— "
                    f"这些价格未经人工确认，仅作参考，请尽快在物料库核实！")
    if stat["convs"]:
        log.append(f"⚠ [AI补缺] 模型补充了 {stat['convs']} 项「用量↔采购」换算（标记为「AI补换算·待核」）"
                    f"—— 安全量纲（同量纲/计数↔形态等）已沉淀进换算表；含质量的跨界仅本图部件级生效。请复核！")
    if any(stat.values()):
        log.append(f"[AI补缺] 一次性补录：单位 {stat['units']} · 换算 {stat['convs']} · 单价 {stat['prices']} · "
                    f"图纸要求 {stat['requirements']} · 规格翻译 {stat['specs']}（工序由规则库回填）")
    return stat


def _apply_frame_enrich(parts, assemblies=None, tb_meta=None, part_enrich=None,
                        frame_requirements=None, cfg=None, log=None):
    """统一「逐帧读图」确定性回填入口（行为与旧 _ai_read_frames 逐条等价）。

    part_enrich：AI 返回的逐件补全列表（name 优先、ref 兜底，同名多行全补）；
    frame_requirements：图框级 技术/工艺 要求（合并进 tb_meta["requirements"]）。
    按名称匹配【含部件】——与旧 _ai_read_frames 一致（图号常缺/不规范，名称才是图面读到的键）。
    返回 stat dict。"""
    log = log if log is not None else []
    parts = list(parts or [])
    cfg = cfg or _engine().CONFIG.get("vlm", {}) or {}
    stat = {"specs": 0, "requirements": 0}
    # 匹配索引：ref 与 名称 双索引；部件(assemblies)一并进名称索引（规格/要求回填同样覆盖部件）
    by_ref, by_name = {}, {}
    for p in parts:
        _ref = str(p.get("part_no") or p.get("drawing_no") or p.get("name") or "").strip()
        if _ref:
            by_ref.setdefault(_ref, []).append(p)
        _nm = _engine()._norm_name(p.get("name"))
        if _nm and len(_nm) >= 2:
            by_name.setdefault(_nm, []).append(p)
    for a in (assemblies or []):
        _ref = str(a.get("part_no") or a.get("name") or "").strip()
        if _ref:
            by_ref.setdefault(_ref, []).append(a)
        _nm = _engine()._norm_name(a.get("name"))
        if _nm and len(_nm) >= 2:
            by_name.setdefault(_nm, []).append(a)
    for it in (part_enrich or []):
        _ref = str(it.get("ref") or "").strip()
        _nm = str(it.get("name") or "").strip()
        _objs, _how = _engine()._match_objs_by_name(by_name, by_ref, _nm, _ref)
        if not _objs:
            continue
        # ★ 2026-11-25（用户口径「AI 不返回工序」）：part_enrich 里的 processes 一律丢弃，
        #   工序只在解析末尾由 craft_rules 的 apply_rule_fields 落值。
        _sp = _norm_ai_spec(it.get("spec"))
        _t = [str(x).strip() for x in (it.get("tech_requirements") or []) if str(x).strip()]
        _pr = [str(x).strip() for x in (it.get("process_requirements") or []) if str(x).strip()]
        for p in _objs:
            if _sp and not _deterministic_spec_row(p) \
                    and _engine().parse_spec(p.get("spec", "")) is None:
                p["spec"] = _sp
                stat["specs"] += 1
            if _t:
                p["tech_requirements"] = _engine()._uniq((p.get("tech_requirements") or []) + _t)[:20]
                stat["requirements"] += len(_t)
            if _pr:
                p["process_requirements"] = _engine()._uniq((p.get("process_requirements") or []) + _pr)[:20]
                stat["requirements"] += len(_pr)
    if frame_requirements and tb_meta is not None:
        _cur = tb_meta.get("requirements") or {}
        _gt = [str(x).strip() for x in (frame_requirements.get("tech_requirements") or []) if str(x).strip()]
        _gp = [str(x).strip() for x in (frame_requirements.get("process_requirements") or []) if str(x).strip()]
        if _gt or _gp:
            tb_meta["requirements"] = {
                "tech_requirements": _engine()._uniq(list(_cur.get("tech_requirements") or []) + _gt)[:50],
                "process_requirements": _engine()._uniq(list(_cur.get("process_requirements") or []) + _gp)[:50],
            }
            stat["requirements"] += len(_gt) + len(_gp)
    return stat


def _cad_finalize_enrich(parts, recognized, tb_meta, cfg, log, path, enrich=None,
                         progress_cb=None):
    """★ 2026-10-16 合并工序：cad 模式「AI 读图补缺 + 工序规则」统一收口。

    要么用 cad_recognize 单次 ai_semantic 返回的 enrich 一次性回填（零额外 VLM 调用），
    要么回退到单入口 _ai_read_frames（按产品成组、一次喂图，★ 2026-10-16f 收敛：
    不再 _ai_supplement_bom 全量喂一次 + _ai_read_frames 成组喂一次的二次喂图）。
    两路都接同一套确定性回填(_apply_gap_fix / _apply_frame_enrich) + 去重 + 工序模板 + 工序归位。

    enrich 非空时：enrich["part_enrich"] 中【部件】部分走 _apply_gap_fix（按 ref/名称 匹配 parts），
    【部件】部分走 _apply_frame_enrich([], assemblies, ...)（按名称匹配【含部件】），
    避免对同一部件双重回填（requirements 重复合并）。enrich["requirements"] 由 _apply_gap_fix
    一次性合并进 tb_meta，故 _apply_frame_enrich 不再传 frame_requirements。
    enrich 为空 / 未配置 VLM → 走单入口 _ai_read_frames 回退块（按产品成组读图补缺，覆盖与
    旧 _ai_supplement_bom 完全一致的缺口项，且按产品维度推送更准）。"""
    cfg = cfg or {}
    _have_vlm = bool(cfg.get("base_url") and cfg.get("model"))
    _enrich_keys = ("unit_fixes", "price_fixes", "bought_price_fixes",
                    "requirements", "spec_translations", "part_enrich")
    _has_enrich = bool(enrich) and any(enrich.get(k) for k in _enrich_keys)
    # ★ 2026-10-31：逐帧 VLM 每次调用都已同时产出 components + enrich（专家团
    #   补缺合并进主调用）→ 正常情况走上面的 enrich 分支，零额外读图。
    #   只有模型这次漏返回 enrich 时才落到本标记：仍不再跑 _ai_read_frames
    #   把同一批图读第二遍（用户实报「VLM 识图后为啥还要专家团重复操作」），
    #   需要补缺可在界面手动重跑。
    _vision_primary = bool((tb_meta or {}).get("_vision_primary"))
    # ★ 2026-10-31：矢量 PDF 链路（backend.pdf_bom_build）已在识别阶段用 VLM 读过图
    #   （复核/补缺），这里不再按 DWG 图框二次读图 —— PDF 没有 DWG 图框可渲。
    _pdf_vector = bool((tb_meta or {}).get("_pdf_vector"))

    if _have_vlm and _has_enrich:
        log.append("[cad·合并] 使用单次 ai_semantic 返回的 enrich 一次性回填（零额外 VLM 调用）")
        # 部件级补缺（按 ref/名称 匹配 parts）
        _apply_gap_fix(parts, tb_meta, enrich, cfg, log)
        # 部件级 part_enrich（规格/要求挂在 部件 上）单独走「含部件」匹配（parts=[] 避免重复）
        _apply_frame_enrich([], recognized, tb_meta,
                            part_enrich=enrich.get("part_enrich"),
                            frame_requirements=None, cfg=cfg, log=log)
    elif _have_vlm and _pdf_vector:
        log.append("[cad·合并] 矢量 PDF 链路已在识别阶段完成 AI 读图复核/补缺 → 跳过二次读图")
    elif _have_vlm and _vision_primary:
        log.append("[cad·合并] 逐帧 VLM 本次未返回 enrich（模型漏字段/调用失败）→ "
                   "不二次读图；如需补缺可在界面手动重跑")
    elif _have_vlm:
        # —— 回退：单入口按【产品成组】读图补缺（★ 2026-10-16f 收敛：不再先 _ai_supplement_bom
        #   全量喂一次、再 _ai_read_frames 成组喂一次的二次喂图；全部经 _ai_read_frames 一次成组
        #   完成，覆盖与旧 _ai_supplement_bom 完全一致的缺口项，且按产品维度推送更准）——
        log.append("[cad·合并] enrich 缺失 → 回退单入口 _ai_read_frames（按产品成组·一次喂图）")
        _sel_frames = _engine()._sort_frames_reading_order(
            (tb_meta or {}).get("frames") or [])
        _ai_imgs = _collect_ai_images(path, _engine().parse_key_of(path), limit=None, log=log,
                                      frames=(_sel_frames or None), tb_meta=tb_meta)
        if _ai_imgs:
            _recs, _img_frames, _img_prods = [], [], []
            try:
                _recs = _engine()._cad_render_frame_images(
                    path, _engine().parse_key_of(path), log, tb_meta=tb_meta,
                    frames=(_sel_frames or None), limit=None) or []
            except Exception as _e:                      # noqa: BLE001
                log.append(f"[AI读图] 取图框索引失败（退回逐帧）：{type(_e).__name__}: {str(_e)[:80]}")
            if len(_recs) == len(_ai_imgs) and _recs and _sel_frames:
                # ★ 2026-11-13（用户口径）：图号投票 _frame_product_map 已删除 → 逐帧
                #   产品归属不再推断，frame_products 传 None（由 AI 读图按帧序号自行归属）。
                _img_frames = [_sel_frames[r.get("index", i)]
                               for i, r in enumerate(_recs)]
            _ai_read_frames(parts, tb_meta, cfg, log, frame_files=_ai_imgs,
                            frames=(_img_frames or _sel_frames or None),
                            assemblies=recognized, frame_products=(_img_prods or None),
                            progress_cb=progress_cb)
        else:
            log.append("[cad·合并] 未取到任何图框图 → 跳过 AI 读图（仅确定性规则生效）")
    else:
        log.append("[cad·合并] 未配置 VLM → 跳过 AI 补缺/读图（仅确定性规则生效）")
    # ★ 两路共用：去重 + 工序模板 + 工序归位（与原 ⑩ 块顺序一致）
    for _fn, _nm in (("_dedupe_raw_material_rows", "原材料去重"),
                     ("_apply_process_rules", "工艺模板"),
                     ("_rebalance_stage_processes", "工序归位")):
        try:
            getattr(_engine(), _fn)(parts, recognized, log)
        except Exception as _e:                           # noqa: BLE001
            log.append(f"[{_nm}] 失败（不影响落库）：{type(_e).__name__}: {str(_e)[:120]}")


def _ai_supplement_bom(parts, assemblies=None, tb_meta=None, cfg=None, log=None, images=None,
                       progress_cb=None):
    """解析 BOM 时一次性把 4 类数据缺口 + 规格翻译交给 AI 补（合并为 1 次 VLM 调用）。

    入参：parts（最终归一化部件列表）；assemblies（部件列表，可为 None）；
          tb_meta（图纸标题栏元数据，含已抽取的 requirements；可选，cad 模式才有）；
          cfg（VLM 配置 dict，缺 base_url/model 即跳过）；log（日志列表，None 时用 print）；
          images（★ 2026-10-13：图纸预览图路径列表——喂给模型做「按 DWG 精准推理」，
          用户明确：提取不出来的数据必须让模型看着图推，纯文本上下文不够）。
    返回：补录统计 dict。副作用：就地修改 parts（usage_unit/conv/spec/spec_translated）、
          tb_meta["requirements"]、物料主档（单价带 AI估算·待核价 标记）、并在日志里显式报警。
          ★ 2026-11-25：不再写 processes（工序只由 craft_rules 回填）。

    ★ 2026-10-13 两处根治（用户截图：树形BOM 规格/技术要求/工艺要求大面积为空）：
      ① 旧版把【全部部件】塞进 part_enrich 请求 → 64 个部件时响应超 8192 token 被截断
         → JSON 解析失败 → 整次增强静默跳过。现改为只送【有缺口】的部件（封顶 40、自制优先）。
      ② 旧版纯文本调用，模型根本看不到图。现在把预览图一起喂进去，缺的规格/要求
         让模型按图面视图+标注精准推理（推断条目强制带「〔AI推断〕」前缀，可审计）。
    """
    log = log if log is not None else []
    parts = list(parts or [])
    cfg = cfg or _engine().CONFIG.get("vlm", {}) or {}
    if not (cfg.get("base_url") and cfg.get("model")):
        return {"skipped": "no_vlm"}
    if not parts:
        return {"skipped": "no_parts"}

    # ★ 2026-10-19（用户口径）：降采样已停用 —— `img_max_side` 一律忽略，单次补缺也发原图。
    #   防爆靠的是张数/像素预算与拆批，而不是悄悄把明细栏小字压糊。
    _max_side = 0
    # 兼容旧日志口径：把用户配的值读出来，方便排查「为什么配了没变」
    try:
        _ms_cfg = cfg.get("img_max_side")
        _max_side_cfg = (_AI_READ_IMG_MAX_SIDE if _ms_cfg in (None, "")
                         else max(0, int(_ms_cfg)))
    except (TypeError, ValueError):
        _max_side_cfg = _AI_READ_IMG_MAX_SIDE

    # ★ 2026-10-13：模型偶尔把「外购 / 采购 / 成品」当工序名填进来（那是采购属性，不是加工工序）。
    #   外购件的工序列一旦被填，下游会按它算加工费 → 报价虚高。这里统一过滤。
    # _NOT_A_PROCESS 未使用（pyflakes 警告），移除

    # ---------- ① 汇总缺口 ----------
    by_ref = {}
    for p in parts:
        _pn = str(p.get("part_no") or p.get("drawing_no") or "").strip()
        _nm = str(p.get("name") or "").strip()
        _ref = _pn or _nm
        if _ref:
            by_ref.setdefault(_ref, p)

    # 单位缺口：usage_unit 为空
    unit_items = []
    for p in parts:
        if _engine().norm_unit(p.get("usage_unit") or ""):
            continue
        _ref = str(p.get("part_no") or p.get("drawing_no") or p.get("name") or "").strip()
        if _ref and _ref in by_ref:
            unit_items.append({"ref": _ref, "name": p.get("name", ""),
                               "material": p.get("material", ""), "spec": p.get("spec", "")})

    # 缺换算 / 缺单价 / 缺工序：直接复用 check_data_gaps 的结论，避免重复逻辑
    gaps = _engine().check_data_gaps(parts)
    conv_items = []
    _mdb0 = _engine().material_db()
    for conv, pns in (gaps.get("missing_conversion") or {}).items():
        for _pn in (pns or [])[:1]:
            p = by_ref.get(_pn)
            if p is not None:
                # ★ 2026-10-16：单位口径与 material_cost_detail 一致（库权威 > 图纸/AI 标注），
                #   并补 spec/purchase_unit —— 让 AI 能按「真实用量单位↔采购单位」直接给换算，
                #   不用用户再手填（用户 2026-10-16 明确：换算关系也由 AI 补）。
                _mat0 = p.get("material", "")
                _eu0 = _engine().norm_unit(p.get("usage_unit") or "")
                if p.get("usage_locked") and _eu0:
                    _uu0 = _eu0
                elif _mat0 in getattr(_mdb0, "rows", {}):
                    _uu0 = _mdb0.usage_unit_of(_mat0)
                else:
                    _uu0 = _eu0
                conv_items.append({"ref": _pn, "material": _mat0, "spec": p.get("spec", ""),
                                   "usage_unit": _uu0 or "piece",
                                   "purchase_unit": _mdb0.purchase_unit_of(_mat0),
                                   "need": conv})
    price_items = [{"material": m, "used_by": pns[:3]} for m, pns in (gaps.get("missing_price") or {}).items()]
    # ★ 2026-10-14：外购件「缺件单价」——型号码匹配不上物料库 → 材料费恒 0。
    #   键是型号码（LM6 / DIN7991 …），值是 "名称|规格|图号"，喂给 AI 才知道补哪个件。
    bought_items = []
    for bk, refs in (gaps.get("missing_bought_price") or {}).items():
        _r0 = (refs or [""])[0]
        _nm, _sp, _pn = (_r0.split("|") + ["", "", ""])[:3]
        bought_items.append({"ref": bk, "name": _nm, "spec": _sp, "part_no": _pn,
                             "used_by": (refs or [])[:3]})
    # ★ 2026-11-25（用户口径「AI 不返回工序」）：不再收集「无工序部件」，
    #   工序由 craft_rules 回填；这里只保留规格/技术要求缺口。

    # 规格翻译候选：含特殊符号 / 专业缩写的规格串（保数字校验在回填时做）
    spec_items = []
    _ABBR = re.compile(r"(刨花|双面|暖白|三聚|封边|M11|4\*8|4×8|MFC|MDF|PVC|Q235|Q345|SUS|304|316|镀锌|喷塑|表面|钛|铝合金|6061|6063|45#|20#|聚氨酯|橡胶|硅胶|亚克力)")
    for p in parts:
        sp = str(p.get("spec") or "").strip()
        if not sp:
            continue
        if _ABBR.search(sp) or ("*" in sp and re.search(r"[A-Za-z]", sp)):
            _ref = str(p.get("part_no") or p.get("name") or "").strip()
            if _ref:
                spec_items.append({"ref": _ref, "spec": sp, "material": p.get("material", "")})

    # 图纸要求：★ 2026-10-12 强制必跑分支（用户明确要求：图纸要求→AI 不能做可选 Phase B）。
    # 只要 tb_meta 提供了任何「图纸来源文本」（已抽取的要求 / 图名明细片段 / 标题栏原文），
    # 就把「图纸要求」交给 AI 过滤补全：确定性已抽到的让 AI 复核+补全遗漏，没抽到的让 AI 从原文补。
    req_ctx = ""
    need_req = False
    if tb_meta is not None:
        _req = tb_meta.get("requirements") or {}
        _has_req = bool(_req.get("tech_requirements") or _req.get("process_requirements"))
        _has_src = bool(_has_req or tb_meta.get("texts") or tb_meta.get("drawing_meta")
                        or tb_meta.get("titleblock_meta"))
        if _has_src:
            need_req = True
            _bits = []
            if _has_req:
                if _req.get("tech_requirements"):
                    _bits.append("已抽取的技术要求（请核对并补全遗漏项，返回完整合并列表）："
                                 + " / ".join(str(t)[:60] for t in _req["tech_requirements"]))
                if _req.get("process_requirements"):
                    _bits.append("已抽取的工艺要求（请核对并补全遗漏项，返回完整合并列表）："
                                 + " / ".join(str(t)[:60] for t in _req["process_requirements"]))
            _dm = tb_meta.get("drawing_meta") or {}
            if isinstance(_dm, dict):
                for k in ("技术说明", "工艺说明", "说明", "备注", "技术要求", "工艺要求"):
                    if _dm.get(k):
                        _bits.append(f"{k}：{_dm[k]}")
            if tb_meta.get("texts"):
                _bits.append("图面文字片段：" + " / ".join(str(t)[:40] for t in tb_meta["texts"][:30]))
            req_ctx = "\n".join(_bits)

    # 截断，避免 prompt 爆炸
    unit_items = unit_items[:40]; conv_items = conv_items[:20]
    price_items = price_items[:30]
    spec_items = spec_items[:40]

    # ★ 2026-10-13：逐件推理清单——只送【有缺口】的部件（根因修复：旧版全量塞入导致
    #   64 部件时响应超 8192 token 被截断 → JSON 解析失败 → 整次增强被跳过）。
    #   缺口判定 = 规格/单位/技术要求工艺要求 任一为空；工序不参与（AI 不再返回工序）。
    part_items = []
    for p in parts:
        _ref = str(p.get("part_no") or p.get("drawing_no") or p.get("name") or "").strip()
        if not _ref:
            continue
        _has_spec = bool(str(p.get("spec") or "").strip())
        _has_unit = bool(_engine().norm_unit(p.get("usage_unit") or ""))
        _has_req = bool(p.get("tech_requirements") or p.get("process_requirements"))
        if _has_spec and _has_unit and _has_req:
            continue                        # 规格/单位/要求俱全 → 无缺口，不占 token
        part_items.append({
            "ref": _ref,
            "name": str(p.get("name") or ""),
            "spec": str(p.get("spec") or ""),
            "material": str(p.get("material") or ""),
            "make_type": str(p.get("make_type") or ""),
            "usage_unit": str(p.get("usage_unit") or ""),
        })
    if len(part_items) > 40:
        _selfmade = [x for x in part_items if str(x.get("make_type")) == "自制"]
        _others = [x for x in part_items if str(x.get("make_type")) != "自制"]
        part_items = (_selfmade + _others)[:40]

    if not (unit_items or conv_items or price_items or bought_items
            or spec_items or need_req or part_items):
        return {"skipped": "no_gap"}

    # ---------- ② 组装一次性 prompt ----------
    prompt = (
        "你是资深家具/机械拆单 BOM 数据补全工程师。下面是一份 CAD/BOM 解析后残留的【数据缺口清单】，"
        "请一次性补全，严格只输出一个 JSON 对象，不要任何解释、不要 ``` 围栏。\n\n"
        "JSON 结构：\n"
        "{\n"
        '  "unit_fixes": [{"ref":<部件图号或名称>,"usage_unit":<件/米/kg/套/块/张/只>,"conv_unit":<采购单位或null>,"conv_factor":<数值或null>}],\n'
        '  "price_fixes": [{"material":<材料名>,"unit_price":<数值>,"price_unit":<kg/件/米/套>,"basis":<报价依据一句话>}],\n'
        '  "bought_price_fixes": [{"ref":<外购件物料码/名称>,"unit_price":<数值>,"price_unit":<个/件/根/套>,"basis":<报价依据一句话>}],\n'
        '  "requirements": {"tech_requirements":[<技术要求的逐条文本>],"process_requirements":[<工艺要求的逐条文本>]},\n'
        '  "spec_translations": [{"ref":<部件图号或名称>,"spec_translated":<人话规格，必须原样保留所有尺寸数字与单位>}],\n'
        '  "part_enrich": [{"ref":<部件图号或名称>,"spec":<规格，原样保留尺寸>,"usage_unit":<件/米/kg/套>,"tech_requirements":[<本部件技术要求逐条>],"process_requirements":[<本部件工艺要求逐条>]}]\n'
        "}\n\n"
        "规则：\n"
        "1) 只补你【有把握】的项；拿不准就别出现在对应数组里（空数组表示没有要补的）。\n"
        "2) 单位与换算（★ 用户 2026-10-16：换算关系也由 AI 补，不要让用户手填）：\n"
        "   a) usage_unit 只能从候选 {件,个,套,块,张,米,m,kg,只} 里选。\n"
        "   b) 【换算缺口】每条已给出该件的 usage_unit（用量单位）与 purchase_unit（采购单位）；"
        "只要 usage_unit ≠ purchase_unit，就必须给出 conv_unit（=purchase_unit）与 conv_factor，"
        "含义是「1 个 purchase_unit = 多少 usage_unit」。例：1 盒=100 个→factor=100；1 张板=2.977 ㎡→factor=2.977；"
        "1 根定尺 6 米→factor=6；1 根=1 件→factor=1。\n"
        "   c) 可直接给的：同量纲（kg↔t、m↔mm 等）、计数↔形态（个↔盒/根/套）、米↔根（定尺）、㎡↔张（板材单张面积 1220×2440≈2.977㎡）；"
        "若材料按重量(kg/t)买、而部件按个/张用，请按 spec 估算【单件重量】后给出 factor（1 个=多少 kg）——"
        " 拿不准就把 conv_factor 设为 null，绝不要凑 1。\n"
        "   d) usage_unit = purchase_unit 时 conv_unit/conv_factor 填 null。\n"
        "3) price_fixes：材料单价按行业常见行情给【估算值】，basis 写清楚依据（如『市价·冷轧钢板约 4.5 元/kg』）；不确定就别给。\n"
        "4) requirements（★ 用户 2026-10-13：提取不出来的一定要按图精准推理，不许交白卷）：\n"
        "   a) 【图纸原文】里有的 → 逐条提炼，不加前缀；\n"
        "   b) 原文没有/看不清 → 结合已给的【图纸预览图】按图面视图、尺寸标注、材料与用途做【工程推断】，\n"
        "      每条以「〔AI推断〕」开头（如「〔AI推断〕未注公差按 GB/T 1804-m」），便于人工复核；\n"
        "   c) 严禁凭空编造具体标准号/数值，推断内容必须能由图面合理推出。\n"
        "   若下面同时给了「已抽取的技术要求/工艺要求」，请在原基础上补全遗漏项，返回【完整合并后的列表】（不要丢弃已有项）。\n"
        "5) spec_translations：把特殊符号/缩写翻成人话（例 18mm刨花双面/M11暖白/4*8 → 18mm 双面刨花板·M11暖白三聚氰胺封边·4×8尺板料(1220×2440)），"
        "但【必须原样保留所有尺寸数字与单位】，否则下游算料会错。\n"
        "6) part_enrich：对【需逐件推理的部件】逐件返回。**不要输出 processes/工序字段**——"
        "工序由系统规则库统一生成；spec=该件规格（原样保留尺寸）；"
        "usage_unit=该件计量单位（件/米/kg/套 之一）；数量(qty)已按明细表确定，不要改动。\n"
        "   tech_requirements/process_requirements 取值口径（★ 用户 2026-10-13 明确：提取不出来的数据必须按 DWG 精准推理）：\n"
        "   a) 该部件图有「技术要求/工艺要求」框 → 原样逐条抄录，不加前缀；\n"
        "   b) 图框没有或看不清 → 按图面视图、尺寸标注、材料与用途做【工程推断】补全，\n"
        "      且每条必须以「〔AI推断〕」开头（如「〔AI推断〕板厚6mm，激光下料后折弯焊接」），便于人工复核；\n"
        "   c) 完全没把握才返回空数组。配套的预览图已一并提供，请以图面为准，绝不凭空编造。\n\n"
    )
    if unit_items:
        prompt += "【单位缺口】\n" + json.dumps(unit_items, ensure_ascii=False) + "\n\n"
    if conv_items:
        prompt += ("【换算缺口】\n" + json.dumps(conv_items, ensure_ascii=False)
                   + "\n  说明：每条给出 ref/material/spec/usage_unit（用量单位）/purchase_unit（采购单位）"
                     "与 need（缺口标签，如「个→吨」）。请对每条在 unit_fixes 里按 ref 返回 "
                     "usage_unit + conv_unit(=purchase_unit) + conv_factor，把换算关系补齐"
                     "（见规则 2）。若判断不出可靠换算，conv_factor 给 null。\n\n")
    if price_items:
        prompt += "【材料无单价】\n" + json.dumps(price_items, ensure_ascii=False) + "\n\n"
    if bought_items:
        prompt += ("【外购件缺件单价】\n"
                   + json.dumps(bought_items, ensure_ascii=False)
                   + "\n  说明：这些外购件/标准件在物料库里查不到【按件(个/根/套)计价】的单价，"
                     "导致 BOM 里材料费记 0。请按 ref（物料码或名称）+ spec（规格型号）"
                     "给出该件**单件采购价**与计价单位（个/件/根/套），basis 写清依据。\n"
                     "  注意：ref 若只是材质牌号（如 316L）而无型号，说明图纸没给型号 —— "
                     "请结合名称与规格判断它属于哪类件；确实判断不了就别给，不要拿材质单价冒充件单价。\n\n")
    if spec_items:
        prompt += "【规格待翻译】\n" + json.dumps(spec_items, ensure_ascii=False) + "\n\n"
    if need_req:
        prompt += "【图纸要求（原文，请从中提炼技术要求/工艺要求，没有就返回空数组）】\n" + (req_ctx or "（无可用原文）") + "\n"
    # ★ 2026-10-13：多模态调用——把图纸图一并提供，模型「看着 DWG 推」而不是凭文本猜。
    #   无图时退回纯文本（老行为），保证任何模式下都不会因缺图而崩。
    # ★ 2026-10-16f：去掉「只送前 4 张」的硬截断——用户明确（cad 模式）：
    #   喂图要按产品来、同产品所有图一起送，不能限制只送 4 张；那 4 张「预览图」
    #   只是旧的速度妥协，会丢图导致模型漏补。全部帧按「产品分组」交给模型
    #   （_ai_read_frames 已按产品成组、一个产品一次调用且 _per_call=0 不拆帧），
    #   既保证同产品图全到、又不会把一个产品的图拆成多次调用。
    _imgs = []
    for _ip in (images or []):
        try:
            if _ip and os.path.isfile(str(_ip)):
                # ★ 2026-10-18：复用 cad 路径的 _frame_img_part（按最长边降采样到 _max_side 再编码，
                #   失败回退原图——宁可慢不可丢图）；不再原图直传（优化8 同款口径）。
                _imgs.append(_frame_img_part(str(_ip), _max_side))
        except Exception:                                        # noqa: BLE001
            pass
    _img_note = (f"【图纸预览图】共 {len(_imgs)} 张（与本图纸对应，按图面实际内容推理；"
                 f"图与文字冲突时以图为准）\n") if _imgs else ""

    # ★ 2026-10-13 抗截断：一次塞太多件 → 响应超 max_tokens 被截断 → JSON 解析失败
    #   → 旧版整次增强静默跳过（树形 BOM 那几列全空的真根）。
    #   现在自动降批重试：解析失败就把待推理件砍半再来，最多 3 轮、最少 6 件，
    #   保证「部分能补」而不是「全都不会补」。
    # ★ 2026-11-26（用户口径）：有图时必须先看图再补缺，图面优先于文本清单。
    if _imgs:
        prompt = VISION_FIRST_RULE + "\n" + prompt
    _base_prompt = prompt
    data, txt = None, ""
    _batch = list(part_items)
    for _round in range(3):
        _p = _base_prompt
        if _batch:
            _p += ("【需逐件推理的部件（按 ref 返回 part_enrich：规格/单位/技术要求/工艺要求；"
                   "**不要返回工序**；数量已按明细确定，不要改。以下只列有缺口的件，规格/单位/要求俱全的未列出）】\n"
                   + json.dumps(_batch, ensure_ascii=False) + "\n")
        _p += _img_note
        _user_content = ([{"type": "text", "text": _p}]
                         + [{"type": "image_url", "image_url": {"url": u}} for u in _imgs]
                         ) if _imgs else _p
        if progress_cb:
            progress_cb(70, "AI 补缺推理中（看图补数据缺口）")
        try:
            # 2026-10-16：timeout 300→600 —— 本地 27B 开思考补缺实测 300s 级，
            #   300s 会把慢成功的调用掐断重跑（300+T 二次计费）。与单阶段超时口径统一。
            # ★ 2026-10-18 收口遗留：复用 cad 路径的 _vlm_chat_hb（长调用心跳，消除「AI补缺 卡死无日志」）；
            #   hb_detail 带图数/件数便于排查；其返回/抛异常语义与 _vlm_chat 完全一致。
            resp = _vlm_chat_hb(cfg,
                                [{"role": "system",
                                  "content": "你是 CAD BOM 数据补全助手。只输出一个 JSON 对象，不要解释、不要围栏。"},
                                 {"role": "user", "content": _user_content}],
                                timeout=600, max_tokens=16384, temperature=0.0,
                                hb_tag="[AI补缺]", hb_detail=f"{len(_imgs)} 图·{len(_batch)} 件")
            txt = (resp.get("choices") or [{}])[0].get("message", {}).get("content") or ""
        except Exception as e:                                   # noqa: BLE001
            log.append(f"[AI补缺] VLM 调用失败（跳过，留缺口报警）：{type(e).__name__}: {str(e)[:120]}")
            return {"skipped": "vlm_error"}
        if _round == 0:
            _msg = (f"[AI补缺] {'多模态' if _imgs else '纯文本'}推理："
                    f"{f'已喂 {len(_imgs)} 张预览图，' if _imgs else ''}"
                    f"待推理部件 {len(_batch)} 个（只含有缺口项）")
            print(_msg)
            log.append(_msg)
        data = _engine()._extract_json(txt)
        if isinstance(data, dict):
            break
        if len(_batch) <= 6:
            break
        _batch = _batch[:max(6, len(_batch) // 2)]
        _m = f"[AI补缺] 响应被截断/非 JSON → 降批重试（本轮 {len(_batch)} 件）"
        print(_m)
        log.append(_m)
    if not isinstance(data, dict):
        log.append("[AI补缺] 模型未返回合法 JSON → 跳过")
        return {"skipped": "bad_json"}

    if progress_cb:
        progress_cb(75, "AI 补缺完成，正在回填数据缺口")
    # ---------- ③ 应用结果（委托给统一回填入口 _apply_gap_fix，行为逐行等价）----------
    # ★ 合并工序（2026-10-16）：原「③ 应用结果」整段逻辑已抽到 _apply_gap_fix，
    #   本函数与其共用一份实现、避免漂移；cad 单调用经 ai_semantic 返回的 enrich 也走它。
    stat = _apply_gap_fix(parts, tb_meta, data, cfg, log)
    return stat
