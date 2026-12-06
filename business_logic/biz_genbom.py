# -*- coding: utf-8 -*-
"""genbom 模式：渲染效果图 → 推测内部部件 BOM。

管线：
  1. 取可插拔的「生图适配器」(backend.biz_image_gen)，把效果图转成更易抽 BOM 的内部结构图
     （爆炸图 / 剖切 / 部件标注；ComfyUI+FLUX 出图，或 FreeCAD 从模型出图，或 VLM 直接回退）。
  2. 对每张生成图跑标准 VLM 抽 BOM；对原渲染图跑「推测内部部件」推理(vlm_infer_render_bom)。
  3. 合并 parts，全部打 _inferred 标记；汇总 assumptions / data_gaps。
  4. 返回给 process_one_pdf，由其显式落库（genbom 即使 0 件也落库，避免估价 404）。

返回元组 (parts, recognized, parse_dir, parse_src, assumptions, data_gaps, adapter_name, note)：
  - parse_src 固定为 "genbom"
  - adapter_name / note 描述生图后端情况（供落库元数据 & 日志）
"""
from __future__ import annotations

import os

from backend import engine_bom as _eng
from backend.biz_image_gen import (
    get_image_gen_adapter, NotConfigured, NotApplicable, ImageGenError,
)
from business_logic.biz_vlm_parse import vlm_infer_render_bom
from business_logic.biz_bom_pipeline import _finalize_vlm_parse
from backend.biz_render_bom_cv import extract_bom_from_render


def _try_cv_fallback(image_path, cfg):
    """OpenCV + 领域模板兜底：无需大模型/联网，对常见品类（浴室柜等）从渲染图推 BOM。"""
    cv_cfg = (cfg or {}).get("cv_fallback") or {}
    if not cv_cfg.get("enabled"):
        return [], [], []
    # 图不存在就无需兜底（也避免在真实磁盘上凭空建目录 / 触发 cv2 噪声日志）
    if not os.path.isfile(str(image_path)):
        return [], [], []
    category = cv_cfg.get("category") or "auto"
    if category == "auto":
        # TODO：后续可按文件名关键词 / 图像特征自动分类；当前默认浴室柜。
        category = "bathroom_vanity"
    try:
        # 标注图与爆炸图/原图落同一 dwg_img，方便人工对照
        res = extract_bom_from_render(image_path, category=category,
                                      out_dir=_gen_out_dir(image_path))
        return (res.get("parts") or [], res.get("assumptions") or [], res.get("data_gaps") or [])
    except Exception:                                # noqa: BLE001 —— CV 兜底失败不影响主流程
        return [], [], []


def _gen_out_dir(pdf_path):
    """爆炸图/内部结构图的落盘目录 = <result_root>/<stem>解析结果/dwg_img
    （即 D:\\Desktop\\工作内容\\9月\\{文件名}解析结果\\dwg_img）。

    ★ 2026-10-16（用户口径）：爆炸图要能在 dwg_img 里直接翻看 —— 与 CAD 出图同目录，
      人工对照「渲染效果图 vs 生成的爆炸图 vs 抽出的 BOM」只看一个文件夹即可，
      不再另开 genbom_images 子目录（那样图会散在两个地方找不到）。
      这里统一走 cad_img_dir_for()（单一事实来源），避免各模式各拼一套路径。"""
    stem = _eng.parse_key_of(pdf_path)
    try:
        d = _eng.cad_img_dir_for(stem)
        if d:
            os.makedirs(d, exist_ok=True)
            return d
    except Exception:                                # noqa: BLE001 —— 取不到就退回本地兜底
        pass
    d = os.path.join(os.path.dirname(str(pdf_path)) or ".", "dwg_img")
    os.makedirs(d, exist_ok=True)
    return d


def genbom_parse(pdf_path, client, cfg=None, log=None, cancel_event=None,
                 skill_prompt="", **opts):
    """渲染效果图 → 推测内部部件 BOM。详见模块 docstring。

    skill_prompt：技能系统注入的「推测 BOM」提示词；为空则用默认渲染模板。"""
    _log = log if callable(log) else (lambda *a, **k: None)
    parse_key = _eng.parse_key_of(pdf_path)

    # ① 生成内部结构图（可插拔后端）
    adapter = get_image_gen_adapter(cfg)
    gen_imgs = []
    adb_name = adapter.name
    adb_note = ""
    try:
        gen_imgs = adapter.generate(pdf_path, _gen_out_dir(pdf_path),
                                    model_path=opts.get("model_path"))
        if gen_imgs:
            _log(f"[genbom] 生图后端「{adb_name}」产出 {len(gen_imgs)} 张内部结构图")
        else:
            _log(f"[genbom] 生图后端「{adb_name}」未产出图 → 走 VLM 直接推测")
    except (NotConfigured, NotApplicable) as e:
        adb_note = f"生图后端不可用：{e}（已回退 VLM 直接推测）"
        _log("[genbom] " + adb_note)
    except ImageGenError as e:
        adb_note = f"生图后端异常：{e}（已回退 VLM 直接推测）"
        _log("[genbom] " + adb_note)
    except Exception as e:  # noqa: BLE001
        adb_note = f"生图后端异常：{type(e).__name__}: {e}（已回退 VLM 直接推测）"
        _log("[genbom] " + adb_note)

    # ② 抽 BOM：生成图走标准抽取；原渲染图走「推测内部部件」
    results = []  # 每项是 (ptype, pdata, asm, gap)
    for img in gen_imgs:
        if cancel_event and cancel_event.is_set():
            raise InterruptedError("用户取消了解析")
        try:
            results.append(_eng.vlm_parse_drawing_image(img, client, skill_prompt2=skill_prompt))
        except Exception as e:  # noqa: BLE001
            _log(f"[genbom] 生成图抽 BOM 失败（跳过）：{type(e).__name__}: {str(e)[:120]}")

    # 原渲染图：推测内部部件（即使有生成图也跑，合并补全）
    try:
        results.append(vlm_infer_render_bom(pdf_path, client, skill_prompt=skill_prompt))
    except Exception as e:  # noqa: BLE001
        _log(f"[genbom] 渲染图推测失败：{type(e).__name__}: {str(e)[:120]}")

    # ③ 合并归一（genbom 自己负责落库，故 _finalize_vlm_parse(save=False) 不重复落库）
    parts, recognized, all_asm, all_gap = [], None, [], []
    for (ptype, pdata, asm, gap) in results:
        all_asm.extend(asm or [])
        all_gap.extend(gap or [])
        if ptype in ("assembly", "part") and pdata:
            _p, _r, _d, _s, _req = _finalize_vlm_parse(
                [(ptype, pdata)], parse_key, pdf_path, source="genbom", save=False)
            parts.extend(_p)
            if _r:
                recognized = _r

    # 每个页面都会补一条产品根行；合并后只保留第一条，否则 bom_tree 的
    # 「唯一同名根件折叠成产品节点」判据会失效（产品行规格又变空）。
    roots = [p for p in parts if isinstance(p, dict) and p.get("_is_product_root")]
    if len(roots) > 1:
        keep = roots[0]
        parts = [p for p in parts if not (isinstance(p, dict) and p.get("_is_product_root"))]
        parts.append(keep)

    # ④ 全部标记 AI 推测
    for p in parts:
        p["_inferred"] = True
        p.setdefault("source", "genbom")

    # ⑤ OpenCV + 领域模板兜底/增强（无需大模型，解决「VLM 对渲染图 0 件」的问题）
    cv_parts, cv_asm, cv_gap = _try_cv_fallback(pdf_path, cfg)
    if cv_parts:
        if not parts:
            _log(f"[genbom] VLM 未推出 BOM，启用 OpenCV 领域模板兜底：{len(cv_parts)} 件")
        else:
            _log(f"[genbom] VLM 已推出 {len(parts)} 件，CV 兜底再补 {len(cv_parts)} 件")
        for p in cv_parts:
            p["_inferred"] = True
            p.setdefault("source", "render_cv")
        parts.extend(cv_parts)
        all_asm.extend(["以下部件由 OpenCV + 领域模板兜底识别（无需大模型/联网）"] + cv_asm)
        all_gap.extend(cv_gap)

    assumptions = (["本 BOM 由渲染效果图经 AI 推测（OpenCV 兜底）生成，非来自制造图纸，需人工确认"]
                   + list(all_asm))
    data_gaps = list(all_gap)
    parse_dir = _gen_out_dir(pdf_path)
    return (parts, recognized, parse_dir, "genbom",
            assumptions, data_gaps, adb_name, adb_note)
