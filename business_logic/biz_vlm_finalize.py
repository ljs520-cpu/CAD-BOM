# -*- coding: utf-8 -*-
"""biz_vlm_finalize —— VLM 解析收尾（标题栏元数据 / 解析结果定版 / 降级渲染）。

2026-10-20 自 business_logic/biz_bom_pipeline.py 拆出：_build_vlm_tb_meta、_finalize_vlm_parse、
_render_bom_fallback。

2026-10-20 monolith split：正文自 business_logic/biz_bom_pipeline.py 按职责迁出，
门面 biz_bom_pipeline 保留全量同名 re-export，调用方无感。
"""
# 自举：直接 import 本模块（测试/工具）时项目根可能不在 sys.path
import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT, _os.path.join(_ROOT, "business_logic"), _os.path.join(_ROOT, "common")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)


import os
import re
from common.spec_lwh import guess_thickness as _guess_image_thickness

def pdf_img_dir_for(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_frame_map.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "pdf_img_dir_for", spy) 即生效
    （与引擎侧 _l_bset().pdf_img_dir_for() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp.pdf_img_dir_for(*_a, **_k)


def _collect_ai_images(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_ai_read.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "_collect_ai_images", spy) 即生效
    （与引擎侧 _l_bset()._collect_ai_images() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._collect_ai_images(*_a, **_k)


def _ai_supplement_bom(*_a, **_k):
    """跨模块透传（2026-10-20 拆分）：正文在 business_logic/biz_gap_fix.py。

    经门面 business_logic.biz_bom_pipeline 属性调用时解析 —— 与单体时期
    「模块内全局名」语义一致：monkeypatch.setattr(P, "_ai_supplement_bom", spy) 即生效
    （与引擎侧 _l_bset()._ai_supplement_bom() 同一 Pattern；常量不走壳，直接静态 import）。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._ai_supplement_bom(*_a, **_k)


def _engine():
    """引擎依赖门面：委托 business_logic.biz_bom_pipeline._engine()。

    注入状态（m）只存在于门面一份（backend.engine_bom._l_bset 注入）；
    子模块不 import 门面顶层，避免 spec_from_file_location 双载时状态分裂。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._engine()


# ★ 2026-11-08（P0-1）：BOM 行有效性过滤
#   参考 AutoXtractor（djdhairya）的 is_bom_table 关键词过滤思路：
#   BOM 行 = 名称 + 至少一个结构化字段（图号/材质/规格/数量）。
#   明显不是 BOM 行的：技术要求条目、工艺说明、标题栏署名、纯尺寸标注。
#   规则保守，宁可漏放不误杀——只砍**明确**不是部件的行。
_NON_BOM_NAME_PREFIX = (
    "技术要求", "工艺要求", "技术说明", "工艺说明",
    "注：", "注:", "备注：", "备注:", "说明：", "说明:",
    "其余", "未注", "全部", "其余倒角", "未注倒角",
    "表面处理：", "表面处理:", "喷漆：", "喷塑：",
)


def _filter_non_bom_rows(parts):
    """过滤掉 VLM 误判的非 BOM 行（技术要求/工艺说明/标题栏署名）。

    规则：
      1. 名称为空 → 丢弃
      2. 名称以 _NON_BOM_NAME_PREFIX 开头 → 丢弃（技术要求、备注、表面处理说明等）
      3. 名称长度 > 40 且没有 part_no/code/spec/material/qty 中任何一个 → 丢弃（像一句话说明）

    返回过滤后的新 list（不修改原 list）。
    """
    if not parts:
        return parts
    kept = []
    dropped = 0
    for p in parts:
        name = str(p.get("name") or "").strip()
        if not name:
            dropped += 1
            continue
        # 规则 2：明显的说明性文字前缀
        if any(name.startswith(prefix) for prefix in _NON_BOM_NAME_PREFIX):
            dropped += 1
            continue
        # 规则 3：超长且无任何结构化字段 → 像一句话说明，不是部件行
        # 注意：qty 不算（VLM 总是兜底 qty=1，没有区分度）
        has_struct = any([
            str(p.get("part_no") or "").strip(),
            str(p.get("code") or "").strip(),
            str(p.get("spec") or "").strip(),
            str(p.get("material") or "").strip(),
        ])
        if len(name) > 25 and not has_struct:
            dropped += 1
            continue
        kept.append(p)
    if dropped:
        print(f"[BOM过滤] 砍掉 {dropped} 条非部件行（技术要求/说明/空名），保留 {len(kept)} 条")
    return kept


def _build_vlm_tb_meta(page_results):
    """从 vlm/img 的 page_results 汇总出 tb_meta（图纸要求来源），供 _ai_supplement_bom
    做「强制必跑」的图纸要求→AI 过滤补全分支。

    vlm/img 模式下，看过图纸的是【解析期那次 VLM 调用】——所以它抽到的 技术要求/工艺要求
    原文是最权威的来源；这里把它们汇总成 requirements，并把图名/明细等文本片段也一并带上，
    让 _ai_supplement_bom 在确定性抽取结果基础上做复核/补全（而不是等确定性抽取为空才补）。"""
    tech_all, proc_all = [], []
    texts = []
    for ptype, pdata in (page_results or []):
        items = []
        if isinstance(pdata, dict):
            items = [pdata]
        elif isinstance(pdata, list):
            items = pdata
        for d in items:
            if not isinstance(d, dict):
                continue
            for key in ("tech_requirements", "process_requirements"):
                _v = d.get(key)
                if isinstance(_v, list):
                    for x in _v:
                        s = str(x).strip()
                        if s:
                            (tech_all if key == "tech_requirements" else proc_all).append(s)
            # 图名 / 产品 / 型号 / 明细片段：作为 AI 复核补全的「图纸原文」来源
            for k in ("drawing_title", "product", "model", "scale", "rev", "page_no"):
                _s = str(d.get(k) or "").strip()
                if _s:
                    texts.append(f"{k}={_s}")
            for grp in (d.get("assemblies") or [], d.get("purchased") or [], d.get("parts") or []):
                if isinstance(grp, list):
                    for it in grp:
                        if isinstance(it, dict):
                            for fk in ("name", "material", "spec", "part_no"):
                                _s = str(it.get(fk) or "").strip()
                                if _s:
                                    texts.append(_s)
    tech_all = _engine()._uniq(tech_all)[:20]
    proc_all = _engine()._uniq(proc_all)[:20]
    texts = _engine()._uniq(texts)[:40]
    req = {}
    if tech_all:
        req["tech_requirements"] = tech_all
    if proc_all:
        req["process_requirements"] = proc_all
    return {"requirements": req, "drawing_meta": {}, "texts": texts}


def apply_rule_processes(parts, cfg=None):
    """工序唯一入口：只按 craft_rules 的 match_process_rules 落值。

    ★ 2026-11-25（用户口径「这三个字段的入口只能从这个规则出来，其他入口代码都得删除」）：
      · 不再保留 VLM 给的工序：规则没命中就清空（页面报缺口），模型读图不再是工序真源；
      · 外购件不加工，工序清空；
      · 只有规则命中才写，数量口径仍由计价层「单价 × times × 基数(件数/kg)」承担。
    返回改动的行数。
    """
    _cfg = (cfg if cfg is not None else (_engine().CONFIG.get("vlm") or {}))
    if _cfg.get("vlm_process_from_rules") is False:
        return 0
    try:
        from business_logic.bom_rules import match_process_rules
    except Exception:                                        # noqa: BLE001
        return 0
    _n = 0
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        try:
            _procs = match_process_rules(p)
        except Exception:                                    # noqa: BLE001
            _procs = []
        _names = [str(x.get("name") or "").strip() for x in (_procs or [])
                  if isinstance(x, dict) and str(x.get("name") or "").strip()]
        _before = [str((x.get("name") if isinstance(x, dict) else x) or "").strip()
                   for x in (p.get("processes") or [])]
        if _names == _before and p.get("process_basis") == "规则引擎（craft_rules）":
            continue
        # ★ 规则是唯一真源：命中则覆盖，没命中就清空 —— VLM 旧工序不再保留。
        p["processes"] = list(_names)
        p["procs"] = [{"name": _x, "times": 1} for _x in _names]
        p["process_basis"] = ("规则引擎（craft_rules）" if _names else
                              ("外购不加工（规则）" if str(p.get("make_type") or "").strip() == "外购"
                               else "规则未命中（留空）"))
        _n += 1
    return _n


# ---- 图片 BOM 的几何/编号收尾（2026-11-26）--------------------------------
_IMAGE_EXT = (".png", ".jpg", ".jpeg", ".bmp", ".webp")


def _is_image_path(path):
    return os.path.splitext(str(path or ""))[1].lower() in _IMAGE_EXT


def _safe_product_no(text):
    """图片没有图号时用文件名生成稳定前缀，避免出现 `-A1` 这种空产品编号。"""
    base = re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fa5]+", "-", str(text or "").strip())
    base = base.strip("-_")
    return base[:40] or "IMG"


def _image_identity(recognized, parts, product_no):
    """图片 BOM 的编号由后端统一生成，不采信模型照抄示例的 YSG/HLBD 编号。

    层级仍按 parent 名称绑定，编号只用于展示与 ERP 前缀，不参与父子判断。
    """
    asm_code = {}
    for i, asm in enumerate(recognized or []):
        if not isinstance(asm, dict):
            continue
        name = str(asm.get("name") or "").strip()
        if not name:
            continue
        code = "%s-A%d" % (product_no, i + 1)
        asm["part_no"] = code
        asm_code[name] = code
    counters = {}
    for i, p in enumerate(parts or []):
        if not isinstance(p, dict):
            continue
        parent = str(p.get("parent") or p.get("source") or "").strip()
        code = ""
        if parent in asm_code:
            n = counters.get(parent, 0) + 1
            counters[parent] = n
            code = "%s-%d" % (asm_code[parent], n)
        if not code:
            code = "%s-U%d" % (product_no, i + 1)
        p["part_no"] = code


def _attach_image_geometry(parts, recognized, pdf_path, parse_key, parse_dir,
                           overall_hint, product_name, product_no):
    """为图片 BOM 附加轮廓/整体尺寸；失败不影响主链，缺尺寸如实留缺口。"""
    if not _is_image_path(pdf_path):
        return None
    try:
        from backend.biz_image_geometry import analyze, estimate_overall
    except Exception:                                        # noqa: BLE001
        return None
    from common.spec_lwh import lwh as _lwh
    try:
        geom_dir = parse_dir or _engine().cad_img_dir_for(parse_key) or ""
        geom = analyze(pdf_path, category=product_name, overall_hint=overall_hint,
                       out_dir=geom_dir)
    except Exception as e:                                    # noqa: BLE001
        print(f"[图片几何] 轮廓提取跳过：{type(e).__name__}: {e}")
        geom = None
    overall = (geom or {}).get("overall") or estimate_overall(product_name, overall_hint)
    if not any(float(overall.get(k) or 0) for k in ("length_mm", "depth_mm", "height_mm")):
        return None
    for p in parts:
        if not isinstance(p, dict):
            continue
        p["_ai_image_bom"] = True
        p["_estimated"] = True
        if not p.get("ai_dims"):
            dims = _lwh(p.get("spec") or "")
            if any(dims):
                p["ai_dims"] = _guess_image_thickness(p.get("name"), p.get("spec"), list(dims))
        elif p.get("ai_dims"):
            p["ai_dims"] = _guess_image_thickness(p.get("name"), p.get("spec"), list(p["ai_dims"]))
    # 产品根行：bom_tree 会把它折叠成产品节点，规格/净尺寸/outline 一起带上去。
    # 已有根行（历史修复/重解析）也要回写：否则上一次空 part_no 会被
    # normalize_bom_ids 补成「图2-U15」，产品号与数据库 product_no 对不上。
    product_root = next((p for p in parts if isinstance(p, dict) and p.get("_is_product_root")), None)
    if product_root is None:
        product_root = {}
        parts.append(product_root)
    product_root.update({
        "part_no": product_no,
        "name": product_name or parse_key,
        "spec": "%d×%d×%d" % (overall["length_mm"], overall["depth_mm"], overall["height_mm"]),
        "material": "",
        "qty": 1,
        "unit": "个",
        "make_type": "自制",
        "category": "产品",
        "parent": "",
        "source": "",
        "processes": [],
        "procs": [],
        "features": [],
        "net_l": overall["length_mm"],
        "net_w": overall["depth_mm"],
        "net_h": overall["height_mm"],
        "net_src": "ai_est",
        "outline_mm": {"L": overall["length_mm"], "W": overall["depth_mm"],
                       "H": overall["height_mm"]},
        "ai_dims": [overall["length_mm"], overall["depth_mm"], overall["height_mm"]],
        "dim_evidence": overall.get("note") or "AI 图像轮廓 + 品类先验估算",
        "_estimated": True,
        "_ai_image_bom": True,
        "_is_product_root": True,
    })
    return {"overall": overall,
            "geometry": {k: (geom or {}).get(k) for k in
                         ("bbox_px", "bbox_norm", "contour_norm", "aspect_wh", "fill_ratio",
                          "outline_path", "silhouette_path", "note")},
            "product_root": product_no}


def _finalize_vlm_parse(page_results, parse_key, pdf_path, source="vlm", save=True,
                        img_dir=None, progress_cb=None, order_no="",
                        product_name_hint="", page_images=None):
    """vlm / img 两模式共用的「模型返回 → 归一化 → 落库」收尾。

    输入 page_results: list[(ptype, pdata)]（与 vlm_parse_pages / vlm_parse_drawing_image 对齐）。
    返回 (parts, recognized, parse_dir, source, requirements)。命中缓存的调用方不应走这里。

    ★ 2026-10-22（用户反馈「订单号没抓取到」）：order_no = 调用方提取到的订单号
      （vlm 来自 page_facts 文本层确定性抽取 / 模型识读兜底；img 只有模型识读）。
      原先仅 cad / genbom 分支落订单号，vlm/img 解析完界面上项目名后永远不挂单号。
    ★ 2026-11-02：page_images = 调用方**本次实际渲染出的页图**（vlm 模式的 imgs）。
      给 AI 补缺喂图时优先用它，不再通配 pdf_img 目录 —— 目录是复用的，
      上次解析留下的旧页图会被一起吃进去（实测 1 页的 PDF 送出 2 张，
      第二张是 10-31 的残留页），模型可能照旧图补出不存在的部件。不传＝原行为。"""
    recognized = []
    purchased = []
    parts = []
    assembly_product = None
    overall_hint = None
    _img_bom = bool(source in ("img", "genbom") and _is_image_path(pdf_path))
    _product_no = _safe_product_no(parse_key) if _img_bom else ""
    for ptype, pdata in page_results:
        if ptype == "assembly" and isinstance(pdata, dict):
            if not assembly_product:
                assembly_product = pdata.get("product")
            if pdata.get("overall_dims") and not overall_hint:
                overall_hint = pdata.get("overall_dims")
            if _img_bom:
                # 图片/照片没有可信图号；模型照抄示例的 YSG-001 会把整棵编号带歪。
                # 编号统一由后端按文件名生成，模型只负责 product/assemblies/parts 的语义。
                _engine().CONFIG["product_no"] = _product_no
            elif pdata.get("product_no"):
                _engine().CONFIG["product_no"] = pdata["product_no"]
            recognized += pdata.get("assemblies", []) or []
            purchased += pdata.get("purchased", []) or []
        elif ptype == "part":
            _items, _owner = [], ""
            _pg_tech, _pg_proc = [], []
            if isinstance(pdata, list):
                _items = pdata
            elif isinstance(pdata, dict):
                _owner = str(pdata.get("drawing_title") or pdata.get("parent") or "").strip()
                inner = pdata.get("parts") or pdata.get("data") or []
                if isinstance(inner, list):
                    _items = inner
                # ★ 继承本「部件图」自身的 技术要求/工艺要求 到每个部件（逐件专属，非合并）：
                #   VLM 按「本部件图」schema 返回，一张部件图就是该件的专属要求；
                #   若部件自身已带则保留自身、否则用本图级（一对一，不会串到别的件）。
                _pg_tech = [str(x).strip() for x in (pdata.get("tech_requirements") or []) if str(x).strip()]
                _pg_proc = [str(x).strip() for x in (pdata.get("process_requirements") or []) if str(x).strip()]
            if re.search(r"ASS'?Y|总装|装配图|ASSY", _owner, re.I):
                _owner = ""
            for _p in _items:
                if isinstance(_p, dict):
                    if _owner and not str(_p.get("parent") or "").strip():
                        _p["parent"] = _owner
                    # ★ 逐件专属要求：仅在该部件自身未提供时才继承本图要求（避免合并到无关件）
                    if _pg_tech and not _p.get("tech_requirements"):
                        _p["tech_requirements"] = list(_pg_tech)
                    if _pg_proc and not _p.get("process_requirements"):
                        _p["process_requirements"] = list(_pg_proc)
                    parts.append(_p)
    if assembly_product:
        _engine().CONFIG["product_name"] = assembly_product
    elif str(product_name_hint or "").strip():
        # ★ 2026-10-22：模型没给出产品名 → 用文本层标题栏「产品名称」兜底
        #   （图森标题栏竖排，模型读小字易漏；确定性值比模型猜测可靠）。
        _engine().CONFIG["product_name"] = str(product_name_hint).strip()
        print(f"[{source}] 产品名（文本层标题栏兜底）：{_engine().CONFIG['product_name']}")
    recognized = _engine()._dedup_assemblies(recognized)
    alias = _engine().CONFIG.get("material_alias", {})
    for p in parts:
        _engine()._normalize_vlm_part(p, alias)
        p.setdefault("make_type", "自制")
    # 物料主档自动建档（缺密度/计量单位时补库）：PDF/图片链路同样适用
    try:
        _engine().ensure_material_master(list(parts) + list(purchased or []), None)
    except Exception:
        pass
    mat_db = _engine().material_db()
    for p in purchased:
        _engine()._normalize_vlm_part(p, alias)
        if not p.get("spec"):
            p["spec"] = str(p.get("part_no") or "").strip()
        if not p.get("material"):
            p["material"] = "外购件"
        # 2026-10-09：img 模式允许模型在 purchased 里直接给 make_type（如本厂自制的钣金立柱），
        # 不再一律强制 外购；只有模型没填时才兜底为 外购（vlm 模式明细栏外购件通常不填 → 仍是外购）。
        p.setdefault("make_type", "外购")
        if p.get("make_type") != "外购":
            # ★ 2026-11-25（用户口径「工序只能从规则出来」）：
            #   模型没给工序也不再兜底「激光切割」—— 工序由 apply_rule_processes 统一按
            #   craft_rules 落值；规则没命中就留空（页面报缺口），不再凭件类猜。
            _engine()._normalize_vlm_part(p, alias)
        _engine()._rekey_purchased(p, mat_db)
        parts.append(p)
    # ★ 2026-11-23（用户口径）：工序由规则引擎直接给（数量×规则），VLM 不再处理工序。
    #   必须在 parts（含 purchased 自制件）全部就位、make_type 兜底之后再跑 ——
    #   规则引擎据此区分自制/外购；外购件不加工、规则没命中的行保留原工序不丢。
    _n_rule_proc = apply_rule_processes(parts)
    if _n_rule_proc:
        print(f"[{source}] 工序改由规则引擎匹配：{_n_rule_proc}/{len(parts)} 行"
              "（VLM 工序不再作为权威；数量×规则由计价层承担）")
    # ★ 2026-11-08（P0-1）：BOM 行有效性过滤 —— 砍掉 VLM 把技术要求/工艺说明/标题栏
    #   署名误判成部件行的情况。参考 AutoXtractor 的 is_bom_table 关键词过滤思路。
    parts = _filter_non_bom_rows(parts)
    if _img_bom:
        _image_identity(recognized, parts, _product_no)
    for a in recognized:
        try:
            a["qty"] = int(float(a.get("qty") or 1))
        except (ValueError, TypeError):
            a["qty"] = 1
    _fixed = 0
    for p in parts:
        if not str(p.get("parent") or "").strip():
            g = _engine()._guess_parent(p, recognized)
            if g:
                p["parent"] = g
                p["source"] = g
                _fixed += 1
    if _fixed:
        print(f"[补全] {_fixed} 个部件模型未填「所属部件」→ 已按图号前缀自动挂回部件")
    # img_dir：调用方指定的图片目录优先（2026-10-16 img 模式要求落到 dwg_img，
    #   与 CAD 出图 / genbom 爆炸图同目录）——否则退回 pdf_img 原行为。
    if img_dir:
        parse_dir = img_dir
    else:
        parse_dir = (pdf_img_dir_for(parse_key) if _engine().CONFIG.get("save_images") else "") or ""
    # ★ 2026-10-12：vlm/img 解析同样在落库前把 4 类缺口 + 规格翻译一次性交给 AI 补（合并 1 次调用）。
    #   同时构造 tb_meta（汇总各页 VLM 抽到的 技术要求/工艺要求 + 图名/明细片段），
    #   把「图纸要求→AI 过滤补全」分支做成【强制必跑】（用户明确：cad+vlm 都强制必跑，不能做可选 Phase B）。
    tb_meta = _build_vlm_tb_meta(page_results)
    try:
        # ★ 2026-10-13：把图纸页图一起喂给模型，缺的规格/工序/要求让它「看着图推」
        #   ★ 2026-10-16f：limit=None → 收集全部图纸图（不再只取前 4 张），与「按产品喂图」口径一致
        _ai_imgs = _collect_ai_images(pdf_path, parse_key, limit=None,
                                      page_images=page_images)
        if _ai_imgs:
            print(f"[AI补缺] 多模态看图推理，送 {len(_ai_imgs)} 张图纸："
                  + "、".join(os.path.basename(x) for x in _ai_imgs))
        else:
            print("[AI补缺] 未取到图纸预览图 → 退回纯文本推理")
        _ai_supplement_bom(parts, recognized, tb_meta, _engine().CONFIG.get("vlm", {}), None,
                           images=_ai_imgs, progress_cb=progress_cb)
    except Exception as _ae:
        print(f"[AI补缺] vlm/img 解析期一次性补缺失败（不影响落库）：{type(_ae).__name__}: {str(_ae)[:120]}")
    _req = (tb_meta or {}).get("requirements") or {}
    # ★ 2026-10-16e：材质归组（自制部件下挂材质的外购材料分离 / 部件用量取整 / 本体提升）
    #   此前只有 cad 模式做了，vlm/img「漏了这一步」——补上，使 img 与 cad 一致。
    #   取返回的 parts（材料已分离挂到部件下）；attach 自建的 assemblies 丢弃，
    #   继续沿用 VLM 识别的 recognized 组件树，避免改动现有组件结构、只补齐材质分离。
    from business_logic.biz_material_attach import attach_materials_to_parts
    _attach_log = []
    parts, _ = attach_materials_to_parts(parts, _attach_log)
    for _l in _attach_log:
        print("    " + _l)
    _img_geo = None
    if _img_bom and parts:
        _pname = (_engine().CONFIG.get("product_name") or assembly_product
                  or os.path.splitext(parse_key)[0])
        _img_geo = _attach_image_geometry(
            parts, recognized, pdf_path, parse_key, parse_dir, overall_hint,
            _pname, _product_no)
        if _img_geo:
            _req["image_geometry"] = _img_geo
            print(f"[图片几何] 轮廓 {(_img_geo.get('geometry') or {}).get('bbox_px')} · "
                  f"整体尺寸 {_img_geo['overall']['length_mm']}×"
                  f"{_img_geo['overall']['depth_mm']}×{_img_geo['overall']['height_mm']} mm"
                  f"（{_img_geo['overall']['confidence']}置信，估算）")
    if parts:
        if save:
            # ★ 补齐 vlm/img 路径的「重新解析即清空旧数据」（与 cad 路径 2026-10-12 口径一致）：
            #   无论是否强制 / 是否勾选图框，落库前先清掉该文件名下所有旧解析记录
            #   （全量 / 带扩展名 / #sel 子集，LIKE 'stem%' 一网打尽），再落库本次结果。
            #   放在「有 parts」之后：识别失败(0件)不误删旧的好数据。
            #   （genbom 模式传 save=False，由 process_one_pdf 的 genbom 分支统一落库）
            try:
                _engine().db_purge_by_stem(os.path.splitext(parse_key)[0])
            except Exception as _e:                   # noqa: BLE001
                print(f"[warn] 清旧解析记录失败（不阻断落库）：{type(_e).__name__}: {_e}")
            # ★ 2026-10-22（用户反馈「订单号没抓取到」）：vlm/img 链路补订单号落库
            #   （原仅 cad/genbom 分支有）。必须先 purge 后 save——purge 会连
            #   drawing_master 一起清（含 order_no 三列），顺序反了单号又被抹掉。
            #   空串也写：清掉上一次解析留下的旧值，与 cad 分支同口径（不猜、不补）。
            try:
                _engine().save_drawing_order_no(
                    parse_key, str(order_no or ""), os.path.basename(str(pdf_path or "")))
                if order_no:
                    print(f"[{source}] 订单号：{order_no}（挂在项目名称后面）")
            except Exception as _oe:                  # noqa: BLE001
                print(f"[{source}] 订单号落库失败（不影响解析）：{type(_oe).__name__}: {str(_oe)[:80]}")
            _engine().db_save_parse(parse_key, pdf_path=pdf_path,
                          product_name=_engine().CONFIG.get("product_name", ""),
                          product_no=_engine().CONFIG.get("product_no", ""),
                          img_dir=parse_dir, page_count=len(page_results),
                          parts=parts, assemblies=recognized, source=source,
                          requirements=_req)
    elif not parts:
        print(f"[警告] 「{parse_key}」本次未识别到任何部件 → 不覆盖库内已有解析结果")
    return parts, recognized, parse_dir, source, _req

# ============ 3. 编排 / 输出（解析模式分派 → 建树 → 算量 → 补缺 → 报价 → 落库 → 导出）============


def _render_bom_fallback(image_path, client, ptype, pdata, asm, gap, tag, skill_prompt=""):
    """当图面被判成 other（渲染图 / 照片，非工程图）时，改用「AI 推测内部部件 BOM」。

    ★ 2026-10-16：用户口径「AI 没推出 BOM —— 得用 AI 识图推测数据」。工程图模板对渲染图
      一律判 other → 0 件；这里在 img / vlm 两条链路上补一层兜底：只要模型没给出可用结构，
      就用 vlm_infer_render_bom（渲染图专用提示词）让模型基于外观**推测**出 BOM。
      兜底失败（模型仍判 other / 调用出错）则原样返回，不阻断主流程。
    """
    if ptype in ("assembly", "part") and pdata:
        return ptype, pdata, asm, gap
    try:
        from business_logic.biz_vlm_parse import vlm_infer_render_bom
        _rt, _rd, _rasm, _rgap = vlm_infer_render_bom(
            image_path, client, skill_prompt=skill_prompt)
        if _rt in ("assembly", "part") and _rd:
            print(f"[{tag}] 图面判为 {ptype!r}（非工程图）→ 已改用 AI 识图推测内部部件 BOM")
            return _rt, _rd, _rasm, _rgap
        print(f"[{tag}] 渲染图推测仍为 {_rt!r} → 保持原结果")
    except Exception as e:                                       # noqa: BLE001 —— 兜底失败不影响主流程
        print(f"[{tag}] 渲染图推测回退失败：{type(e).__name__}: {str(e)[:120]}")
    return ptype, pdata, asm, gap
