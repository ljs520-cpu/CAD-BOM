# -*- coding: utf-8 -*-
"""CAD→BOM 的 AI 载荷「LLM 友好格式」转换器。

输入：_ai_semantic_impl 已经算好的 standard_payload（contours / blocks / layers /
      texts / drawing_meta / dimensions_mm / already_confirmed / freecad_geometry /
      dimension_anchors / extraction_mode / human_confirmed_samples）。

输出：一份**自描述、按推理单元聚合、带权威度标记**的载荷，专门降低 VLM 的误读率：
  · 每个候选构件是一个独立推理单元（几何 + 实测尺寸 + 邻近文字 + 邻近标注 内联在一起），
    模型不必再跨「contours 表」和「全局 texts 表」两张列表做交叉引用；
  · 每个尺寸块都标了「来自哪、信不信得过」（size_source / source / how_to_read 图例）；
  · 英文缩写键改为自描述中文键（candidate_parts / assembly_blocks /
    structural_layers / drawing_text_clues / product / drawn_dimensions_mm），
    并附 how_to_read 图例 —— 模型读图例即可，不依赖提示词里可能过时的【载荷字段】说明。

⚠ 这是 standard_payload 的**纯重表达（reshape）**：不增删任何线索。
   线索保全由 validate_clues 严格校验 —— 与 tests/test_ai_payload_lean.py 同源的质量门，
   区别是它从「模型行数」这种会抖动的指标，改成「线索保全率」（规格串/材质词/实测尺寸
   一条不丢）。

⚠ 下列键被提示词运行时追加的附录**按原名引用**，必须原样保留，不能改名：
   already_confirmed（硬规则#9）/ freecad_geometry（FreeCAD 警告串）/
   dimension_anchors（DIM_ANCHOR_RULES）/ human_confirmed_samples（确认样本规则）/
   extraction_mode。改名会令那些附录指向空字段。
"""
import copy
import json


# 自描述图例：模型读这份图例就能理解每个字段，无需回看提示词。
_HOW_TO_READ = {
    "schema": "LLM 友好载荷 v1：每个字段自描述，下同。",
    "product": "图纸身份（图号/名称/材质/技术要求），来自标题栏，权威。",
    "already_confirmed": "属性块 ATTRIB 已直读确认的产品/部件（权威数据）。规则：不要重复输出、不要改写其字段；你只补它们之外的构件，全覆盖则返空数组。",
    "freecad_geometry": "FreeCAD/OCCT 实测的权威尺寸（板件长/宽/厚、面积、孔位）。凡涉及尺寸必须以它为准，切勿凭像素或轮廓估算。",
    "candidate_parts": "候选构件列表。每个对象是一个独立的推理单元，所有与它的线索都内联在一起。",
    "candidate_parts[].ref_index": "回填下标：你输出 JSON 的 contour_ref 填它，指回该构件。",
    "candidate_parts[].shape": "几何：area=面积, perimeter=周长, bbox=[x0,y0,x1,y1], est_size_mm=[估算长,估算宽]（仅参考，非实测）。",
    "candidate_parts[].measured_sizes_mm": "绑到该轮廓的 DIMENSION 实测值（最可信的尺寸来源，降序前若干）。空数组=无实测，按图面标注判。",
    "candidate_parts[].thickness_mm": "仅在真测到时出现；缺省即未测到，切勿猜。",
    "candidate_parts[].repeat_count": "同规格去重合并后的重复数 = 数量强线索（不要自己再加总）。",
    "candidate_parts[].nearby_text": "贴在该轮廓旁的原文文字（构件名/材质名主要来源）。",
    "candidate_parts[].nearby_dims": "贴在该轮廓旁的尺寸标注原文。",
    "candidate_parts[].size_source": "measured=有 DIMENSION 实测（信）；bbox_estimate=仅包围盒估算（可信度低，勿直接当 spec）。",
    "assembly_blocks": "块引用按块名聚合：name=块名，count=出现次数（数量最硬线索；图框/符号块已剔）。",
    "structural_layers": "图层名（常隐含结构范畴，如‘五金’‘软包’）。",
    "drawing_text_clues": "全图文字（已剔标题栏/图签噪声，规格串优先；每条带坐标归属）。构件名与材质名主要取这里。",
    "drawn_dimensions_mm": "全图尺寸标注真实值链（‘值×次数’）。",
    "drawn_dimensions_note": "尺寸链仅作核对，禁止直接拼成 spec；spec 必须来自 drawing_text_clues / block_attribs 的明确写法。",
    "block_attribs": "带 ATTRIB 的块：block_name + 原样 attribs（标签=值权威配对，如 写上内尺=189*889）。规格必须取自这里，而非尺寸链。",
    "dimensions_mm_note": "（兼容旧键）尺寸链仅核对警示，见 drawn_dimensions_note。",
    "dimension_chain_groups": "共线链分组（方法层 C/D/E 产出）：每行=同一图框/投影轴/基线的一串标注，含段数、跨度、闭合差与分段值。用来看「哪几个值属于同一段」，禁止据链拼 spec。",
    "dimension_chain_note": "链分组仅作轮廓核对；spec 必须来自 drawing_text_clues / block_attribs。",
    "dimension_anchors": "尺寸标注→面板的空间锚定证据（尺寸的权威出处，优先于 drawn_dimensions_mm）。",
    "extraction_mode": "fill_gap=你补矢量解析够不到的构件；vision_primary=你作主提取器（无 ATTRIB 且含图）。",
    "human_confirmed_samples": "人工确认过的同类图纸口径样本（仅参考写法/口径，尺寸数量按本图实测重算）。",
}


def to_llm_friendly(standard_payload, prepared=None):
    """把 _ai_semantic_impl 产出的 standard_payload 重表达为 LLM 友好格式。

    纯 reshape，不增删线索；原对象不被修改（deepcopy 后改名）。
    prepared 当前仅用于前向兼容，转换器不依赖它取值。

    ★ 2026-10-31：标准载荷已不再包含 contours（轮廓/几何是干扰项，用户口径），
      此时不输出 candidate_parts，也不在图例里宣传它 —— 免得模型去找一个不存在的字段。
      转换器仍兼容带 contours 的旧载荷（单测/历史数据），有则照常重表达。
    """
    sp = copy.deepcopy(standard_payload) if standard_payload is not None else {}
    out = {"schema": "llm-friendly/v1"}

    # —— 候选构件：把每个 contours 行重表达为自描述、内联绑定的单元 ——
    parts = []
    for c in (sp.get("contours") or []):
        b = c.get("bbox") or []
        est = c.get("size_mm") or []
        measured = c.get("dim_values") or []
        src = "measured" if measured else "bbox_estimate"
        shape = {
            "area": c.get("area"),
            "perimeter": c.get("perimeter"),
            "bbox": [round(v, 1) for v in b] if b else [],
            "est_size_mm": [round(v, 1) for v in est] if est else [],
        }
        row = {
            "ref_index": c.get("i"),
            "shape": shape,
            "measured_sizes_mm": list(measured),
            "repeat_count": c.get("count", 1),
            "nearby_text": list(c.get("texts") or []),
            "nearby_dims": list(c.get("dims") or []),
            "size_source": src,
        }
        if "thickness_mm" in c:
            row["thickness_mm"] = c["thickness_mm"]
        parts.append(row)
    if parts:
        out["candidate_parts"] = parts

    # —— 改名但直传（值不变）——
    out["assembly_blocks"] = [{"name": b.get("block_name"), "count": b.get("count")}
                              for b in (sp.get("blocks") or [])]
    out["structural_layers"] = list(sp.get("layers") or [])
    # 2026-11-10：标准载荷 texts 现为 [{text, pos, frame_id}] 对象；友好格式只取
    # 文本串（drawing_text_clues 历史上就是字符串列表，测试/提示词均按字符串消费）。
    out["drawing_text_clues"] = [t["text"] if isinstance(t, dict) else t
                                 for t in (sp.get("texts") or [])]
    if "drawing_meta" in sp:
        out["product"] = sp["drawing_meta"]
    if "dimensions_mm" in sp:
        out["drawn_dimensions_mm"] = sp["dimensions_mm"]
    # 2026-11-10：尺寸链「仅核对、禁拼 spec」警示，随尺寸链一并带给模型。
    if "dimensions_mm_note" in sp:
        out["drawn_dimensions_note"] = sp["dimensions_mm_note"]
    # 2026-11-10：带 ATTRIB 的块（标签=值权威配对）改名直传，模型规格必须取自这里。
    if "attrib_blocks" in sp:
        out["block_attribs"] = [{
            "block_name": b.get("block_name"),
            "attribs": b.get("attribs") or {},
            "frame_id": b.get("frame_id"),
            "count": b.get("count", 1),
        } for b in (sp.get("attrib_blocks") or [])]

    # —— 以下键被运行时追加的附录按原名引用，必须原样保留 ——
    for keep in ("already_confirmed", "freecad_geometry", "dimension_anchors",
                 "extraction_mode", "human_confirmed_samples",
                 "dimension_chain_groups", "dimension_chain_note",
                 "dimension_annotations", "annotation_audit", "scope_note"):
        if keep in sp:
            out[keep] = sp[keep]
    out["drawing_text_positions"] = [t for t in sp.get("texts", []) if isinstance(t, dict)]
    # 图例只列本轮真实存在的字段（轮廓/几何下线后不再宣传候选构件段）
    _leg = dict(_HOW_TO_READ)
    if "candidate_parts" not in out:
        for _k in [k for k in _leg if k.startswith("candidate_parts")]:
            _leg.pop(_k, None)
    for _k in ("freecad_geometry", "dimension_anchors", "block_attribs",
               "drawn_dimensions_note", "dimensions_mm_note",
               "dimension_chain_groups", "dimension_chain_note",
                 "dimension_annotations", "annotation_audit", "scope_note"):
        if _k not in out:
            _leg.pop(_k, None)
    out["how_to_read"] = _leg
    return out


def validate_clues(standard_payload, friendly_payload):
    """确定性线索保全校验（质量门）。

    不数「模型返回了几行」（那会随随机性抖动），而是断言 friendly 载荷相对
    standard 载荷**一条线索都没丢**。返回 {"ok":bool, "missing":{...}, "stats":{...}}。
    """
    sp = standard_payload or {}
    fp = friendly_payload or {}
    missing = {}
    stats = {}

    # 1) 全图文字线索（规格串优先已在 _clean 阶段保证）
    #    2026-11-10：标准载荷 texts 现为 [{text, pos, frame_id}] 对象，统一取 .text 比对。
    std_texts = [t["text"] if isinstance(t, dict) else t
                 for t in (sp.get("texts") or [])]
    got_texts = list(fp.get("drawing_text_clues") or [])
    lost = [t for t in std_texts if t not in got_texts]
    missing["texts"] = lost
    stats["texts"] = {"std": len(std_texts), "friendly": len(got_texts),
                      "lost": len(lost)}

    # 2) 块聚合（name+count）
    std_blocks = [(b.get("block_name"), b.get("count")) for b in (sp.get("blocks") or [])]
    got_blocks = [(b.get("name"), b.get("count")) for b in (fp.get("assembly_blocks") or [])]
    lost = [b for b in std_blocks if b not in got_blocks]
    missing["blocks"] = lost
    stats["blocks"] = {"std": len(std_blocks), "friendly": len(got_blocks),
                       "lost": len(lost)}

    # 3) 图层
    std_layers = list(sp.get("layers") or [])
    got_layers = list(fp.get("structural_layers") or [])
    lost = [l for l in std_layers if l not in got_layers]
    missing["layers"] = lost
    stats["layers"] = {"std": len(std_layers), "friendly": len(got_layers),
                       "lost": len(lost)}

    # 4) 全图尺寸链
    if "dimensions_mm" in sp:
        missing["dimensions_mm"] = [] if sp["dimensions_mm"] == fp.get("drawn_dimensions_mm") \
            else [sp["dimensions_mm"]]
    stats["dimensions_mm"] = {"std": sp.get("dimensions_mm"),
                              "friendly": fp.get("drawn_dimensions_mm")}

    # 4b) 尺寸链「仅核对」警示
    if "dimensions_mm_note" in sp:
        missing["dimensions_mm_note"] = [] if sp["dimensions_mm_note"] == \
            fp.get("drawn_dimensions_note") else [sp["dimensions_mm_note"]]
        stats["dimensions_mm_note"] = {"std": sp.get("dimensions_mm_note"),
                                      "friendly": fp.get("drawn_dimensions_note")}

    # 4c) 带 ATTRIB 的块（标签=值权威配对）—— 按 (block_name, attribs) 签名核对保全
    if "attrib_blocks" in sp:
        def _ab_sig(ab):
            return (ab.get("block_name"),
                    json.dumps(ab.get("attribs") or {}, ensure_ascii=False,
                               sort_keys=True))
        std_ab = [_ab_sig(a) for a in (sp.get("attrib_blocks") or [])]
        got_ab = [_ab_sig(b) for b in (fp.get("block_attribs") or [])]
        lost = [s for s in std_ab if s not in got_ab]
        missing["attrib_blocks"] = lost
        stats["attrib_blocks"] = {"std": len(std_ab), "friendly": len(got_ab),
                                  "lost": len(lost)}

    # 5) 每个候选构件的实测尺寸（按 ref_index 对齐）
    std_parts = {c.get("i"): c for c in (sp.get("contours") or [])}
    friendly_lost = []
    for fp_ in (fp.get("candidate_parts") or []):
        ri = fp_.get("ref_index")
        sc = std_parts.get(ri)
        if sc is None:
            continue
        expected = list(sc.get("dim_values") or [])
        got = list(fp_.get("measured_sizes_mm") or [])
        for v in expected:
            if v not in got:
                friendly_lost.append({"ref_index": ri, "value": v})
    missing["measured_sizes"] = friendly_lost
    stats["measured_sizes"] = {"lost": len(friendly_lost)}

    # 6) 权威段逐键保全（already_confirmed / freecad_geometry / dimension_anchors /
    #    extraction_mode / human_confirmed_samples）
    for keep in ("already_confirmed", "freecad_geometry", "dimension_anchors",
                 "extraction_mode", "human_confirmed_samples",
                 "dimension_annotations", "annotation_audit", "scope_note"):
        if keep in sp:
            ok = fp.get(keep) == sp[keep]
            missing[keep] = [] if ok else ["<content-mismatch>"]
            stats[keep] = {"present": ok}

    ok = all(len(v) == 0 for v in missing.values())
    return {"ok": ok, "missing": missing, "stats": stats}
