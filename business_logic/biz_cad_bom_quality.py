"""CAD BOM 边界校验：保留原文，未知值不补 1，不把候选数据当作生产确认。

无数据库、网络和模型依赖；供 CAD 主链路及离线审计命令共用。
数量是父阶用量，绝不乘产品套数，也不按视图出现次数累计。
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from copy import deepcopy

from business_logic.biz_cad_bom_export import json_safe
from common.cad_text_codec import decode_unicode_escapes
from common.num_parse import to_number

_EMPTY = frozenset(
    {"", "none", "null", "nan", "n/a", "待定", "待确认", "?", "？", "-", "--"}
)
_QTY = re.compile(
    r"^(?:\d+(?:\.\d*)?|\.\d+|\d{1,3}(?:,\d{3})+(?:\.\d+)?)\s*(?:件|个|只|根|块|张|套|米|m|kg)?$",
    re.IGNORECASE,
)
_COUNT_UNITS = frozenset(
    {"件", "个", "只", "根", "块", "张", "套", "piece", "pcs", "ea", "set"}
)


def clean_value(value):
    """解码 CAD Unicode/全角字符，保留编号前导零及备注语义。"""
    if value is None:
        return ""
    if isinstance(value, str) and ("\\" in value or "{" in value):
        from backend.cad_dxf import clean_mtext

        value = " ".join(clean_mtext(value))
    value = unicodedata.normalize("NFKC", decode_unicode_escapes(str(value)))
    return re.sub(r"\s+", " ", value.replace("\x00", "")).strip()


def quantity(value):
    """仅接收有限正数或完整数量串；范围/公式/备品表达式必须人工确认。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (OverflowError, ValueError):
            return None
    else:
        text = clean_value(value)
        if not _QTY.fullmatch(text):
            return None
        number = to_number(
            re.sub(
                r"\s*(?:件|个|只|根|块|张|套|米|m|kg)$", "", text, flags=re.IGNORECASE
            ),
            None,
        )
    return (
        number if number is not None and math.isfinite(number) and number > 0 else None
    )


def spec_key(value):
    """去重只统一分隔符/空格；不排序尺寸轴、不丢木纹方向、不猜单位。"""
    return (
        re.sub(r"\s+", "", clean_value(value))
        .replace("×", "*")
        .replace("x", "*")
        .replace("X", "*")
    )


def quality_meta(part):
    """写入持久化扩展列；兼容 extra_json 已经是 JSON 文本的历史数据。"""
    extra = part.get("extra_json")
    if isinstance(extra, str):
        try:
            parsed = json.loads(extra)
        except (ValueError, TypeError):
            parsed = None
        extra = parsed if isinstance(parsed, dict) else {"original_extra_json": extra}
    elif not isinstance(extra, dict):
        extra = {} if extra is None else {"original_extra_json": extra}
    part["extra_json"] = extra
    if not isinstance(extra.get("cad_bom"), dict):
        extra["cad_bom"] = {}
    return extra["cad_bom"]


def capture_source(part, raw):
    """在旧清单归一器默认数量之前留证，随后恢复真实数量与待确认信号。"""
    meta = quality_meta(part)
    meta.setdefault(
        "raw",
        json_safe(
            {
                key: raw.get(key)
                for key in (
                    "name",
                    "code",
                    "spec",
                    "material",
                    "qty",
                    "unit",
                    "remark",
                    "_src",
                    "_seq",
                    "_frame",
                    "_frame_index",
                    "pos",
                    "evidence",
                    "confidence",
                    "source",
                    "view",
                    "_pending",
                    "candidate_id", "source_evidence", "field_evidence", "part_role",
                    "supply_owner", "finish_approval", "layout", "block_path", "thickness_mm",
                )
                if key in raw
            }
        ),
    )
    for key in ("candidate_id", "source_evidence", "field_evidence", "part_role",
                "supply_owner", "finish_approval", "thickness_mm"):
        if key in raw:
            part[key] = deepcopy(raw[key])
            meta[key] = json_safe(raw[key])
    q = quantity(raw.get("qty"))
    part["qty"] = q
    if q is None:
        part["qty_pending"] = True
        part["qty_unmarked"] = True
    for key in ("qty_pending", "qty_unmarked"):
        if raw.get(key):
            part[key] = True
    meta.setdefault(
        "quantity_basis",
        (raw.get("_qty_basis") or "explicit") if q is not None else "unconfirmed",
    )
    return part


def add_issue(part, code, field, message):
    meta = quality_meta(part)
    issue = {"code": code, "field": field, "message": message}
    if issue not in meta.setdefault("issues", []):
        meta["issues"].append(issue)
    part["need_review"] = True
    reasons = list(part.get("review_reasons") or [])
    if message not in reasons:
        reasons.append(message)
    part["review_reasons"] = reasons


def drawing_quality(report, drawing, metadata):
    """Persist drawing-level evidence and unresolved constraints alongside rows."""
    report, metadata = deepcopy(report), deepcopy(metadata or {})
    for key in ("source_identity", "parse_issues", "design_constraints", "material_declarations"):
        metadata[key] = json_safe(drawing.get(key) or ([] if key != "source_identity" else {}))
    for issue in metadata["parse_issues"]:
        report["issues"].append({"row": None, "code": issue["code"], "field": "drawing",
                                 "message": issue["message"], "evidence": issue.get("evidence")})
    for constraint in metadata["design_constraints"]:
        if constraint.get("scope") is None:
            report["issues"].append({"row": None, "code": "unresolved_constraint_scope",
                "field": "drawing", "message": f"{constraint.get('subject', '')}否定约束尚未绑定柜体实例",
                "evidence": constraint.get("source_evidence")})
    report["checks_passed"] = report["checks_passed"] and not report["issues"]
    metadata["bom_quality"] = report
    return report, metadata


def face_coverage(metadata, log=None):
    """Missing faces require an explicit project requirement, never a fixed ABCD."""
    metadata = dict(metadata or {})
    faces = sorted({str(p.get("face") or "").strip().upper()
                    for p in metadata.get("multi_products") or [] if p.get("face")})
    metadata["faces_found"] = faces
    expected = metadata.get("expected_faces")
    if isinstance(expected, (list, tuple, set)) and expected:
        expected = sorted({str(f).strip().upper() for f in expected if str(f).strip()})
        metadata["expected_faces"] = expected
        metadata["faces_missing"] = sorted(set(expected) - set(faces))
        metadata["face_coverage_state"] = "incomplete" if metadata["faces_missing"] else "complete"
    else:
        metadata["faces_missing"] = []
        metadata["face_coverage_state"] = "requirements_unknown"
    if faces and log is not None:
        message = "[cad] 图面覆盖：已识别 %s" % "、".join(faces)
        if metadata["face_coverage_state"] == "requirements_unknown":
            message += "；项目未声明应有图面，不推断缺面"
        elif metadata["faces_missing"]:
            message += "；项目要求中缺少 %s" % "、".join(metadata["faces_missing"])
        log.append(message)
    return metadata


def apply_drawing_qty_hints(part):
    """图面层板夹数量口径：铝框门 2 扇 × 每扇 2 个 = 4 个。

    2026-11-21 用户实报「隔板托不止一个」：旧逻辑把图纸未标数量的五金
    一律留空/按 1 件，BOM 里 `带胶圈隔板托` 只有 1 件。图面标注原文是
    「铝框门内的层板夹为带胶圈隔板托」，铝框门是左右 2 扇、每扇门内
    上下各 1 个层板夹位，合计 4 个；这不是拍脑袋的默认 1，而是按门扇
    布局推算，并保留复核提示。只对「隔板托/层板夹」且备注出现铝框门
    的行生效，其他五金仍走缺数量待核对。
    """
    if not isinstance(part, dict):
        return part
    name = "%s %s" % (part.get("name") or "", part.get("part_no") or "")
    note = "%s %s %s" % (
        part.get("remark") or "",
        part.get("spec_note") or "",
        (quality_meta(part).get("raw") or {}).get("remark") or "",
    )
    if "隔板托" not in name and "层板夹" not in name:
        return part
    if "铝框" not in note:
        return part
    if quantity(part.get("qty")) is not None:
        return part
    part["qty"] = 4.0
    part["usage"] = 4.0
    part["usage_unit"] = part.get("usage_unit") or part.get("unit") or "个"
    part["qty_pending"] = False
    part["qty_unmarked"] = False
    meta = quality_meta(part)
    meta["quantity_basis"] = "door_layout_inference"
    issues = [i for i in meta.get("issues") or [] if i.get("code") != "unconfirmed_qty"]
    meta["issues"] = issues
    add_issue(
        part,
        "inferred_qty",
        "qty",
        "数量按铝框门 2 扇 × 每扇 2 个层板夹推算为 4 个，需核对实物",
    )
    part["review_reasons"] = [
        r for r in (part.get("review_reasons") or []) if "数量" not in str(r)
    ] + ["数量按铝框门层板夹布局推算为 4 个，需核对实物"]
    return part


def validate_parts(parts):
    """复制后校验，返回 (parts, report)。ready 仅表示字段校验通过，仍须生产审核。"""
    result, indices, issues = [], [], []
    for index, original in enumerate(parts or []):
        if not isinstance(original, dict):
            issues.append(
                {
                    "row": index + 1,
                    "code": "invalid_row",
                    "field": "row",
                    "message": "部件行必须是对象",
                }
            )
            continue
        part = deepcopy(original)
        part = apply_drawing_qty_hints(part)
        meta = quality_meta(part)
        meta.setdefault(
            "raw",
            json_safe(
                {
                    key: part.get(key)
                    for key in ("name", "part_no", "spec", "material", "qty", "remark")
                }
            ),
        )
        if meta.get("quantity_basis") == "insert_count":
            add_issue(
                part,
                "insert_count_unconfirmed",
                "qty",
                "数量来自块引用次数，需确认不是同一部件的重复视图",
            )
        if meta.get("quantity_basis") == "paired_inference":
            add_issue(
                part,
                "inferred_qty",
                "qty",
                "数量来自公母配套推导，必须核对图纸或工艺规则",
            )
        if meta.get("quantity_basis") == "explicit_multi_insert":
            add_issue(
                part,
                "quantity_scope",
                "qty",
                "多个块引用带数量属性，需确认属性是单件用量还是汇总数量",
            )
        for key in (
            "name",
            "spec",
            "material",
            "part_no",
            "drawing_no",
            "remark",
            "unit",
            "category",
            "make_type",
            "parent",
            "product_prefix",
            "spec_note",
            "texture",
            "edge",
        ):
            if key in part:
                if part[key] is not None and not isinstance(
                    part[key], (str, int, float)
                ):
                    add_issue(
                        part, "invalid_field_type", key, f"{key} 必须是文本或标量"
                    )
                    part[key] = ""
                text = clean_value(part[key])
                part[key] = "" if text.lower() in _EMPTY else text
        if not part.get("name"):
            add_issue(part, "missing_name", "name", "名称缺失")
        if part.get("_src") == "design_text" and not (
            part.get("product_prefix") or part.get("product")
        ):
            add_issue(
                part,
                "missing_product_context",
                "product_prefix",
                "标注尚未归属到确定的产品图框",
            )
        raw = meta.get("raw") or {}
        for pending in raw.get("_pending") or []:
            add_issue(part, "annotation_pending", "evidence", str(pending))
        q = quantity(part.get("qty"))
        if (
            "qty" in raw
            and quantity(raw["qty"]) is None
            and meta.get("quantity_basis") == "unconfirmed"
        ):
            q = None  # 撤销下游旧逻辑可能再次写入的默认1，不冒充图面数量。
        part["qty"] = q
        if q is None or part.get("qty_pending") or part.get("qty_unmarked"):
            part["qty_pending"] = True
            part["qty_unmarked"] = True
            add_issue(part, "unconfirmed_qty", "qty", "数量缺失、非法或尚未确认")
        unit = clean_value(part.get("unit") or part.get("usage_unit")).lower()
        # ★ 2026-11-19（用户口径「数量不能是整数」）：删掉「计件单位数量不是整数」这条问题。
        #   按面积/长度折算、套裁拆分出来的数量本来就带小数（7.564 件 / 0.86 件），
        #   旧检查把它当质量缺陷标出来，与用户口径冲突；数量是否为整数不再作为判定项，
        #   缺数量（unconfirmed_qty）仍然照旧报。
        if not unit:
            add_issue(part, "missing_unit", "unit", "数量单位缺失")
        if not part.get("spec"):
            add_issue(part, "missing_spec", "spec", "规格缺失")
        else:
            # 只核对完全匹配的长×宽×厚，不解析牌号/孔径为下料尺寸。
            triple = re.fullmatch(
                r"(\d+(?:\.\d+)?)\*(\d+(?:\.\d+)?)\*(\d+(?:\.\d+)?)(mm)?",
                spec_key(part["spec"]),
                re.IGNORECASE,
            )
            if triple:
                dims = [float(triple.group(i)) for i in (1, 2, 3)]
                if any(not math.isfinite(v) or v <= 0 for v in dims):
                    add_issue(
                        part, "invalid_dimension", "spec", "规格尺寸必须是有限正数"
                    )
                for key, expected in zip(("length", "width", "thickness"), dims):
                    if part.get(key) is not None:
                        actual = quantity(part[key])
                        if actual is None or not math.isclose(
                            actual, expected, abs_tol=0.01
                        ):
                            add_issue(
                                part,
                                "dimension_conflict",
                                key,
                                f"{key} 与规格尺寸不一致",
                            )
            elif "自制" == part.get("make_type") and "板" in (
                part.get("category", "") + part.get("name", "")
            ):
                add_issue(
                    part,
                    "incomplete_panel_spec",
                    "spec",
                    "自制板件缺完整的毫米制长宽厚，不能直接下料",
                )
        if not part.get("material"):
            add_issue(
                part, "missing_material", "material", "基材缺失，饰面代码不可替代基材"
            )
        raw = meta.get("raw") or {}
        if not (raw.get("code") or raw.get("part_no") or part.get("drawing_no")):
            add_issue(
                part,
                "missing_code",
                "part_no",
                "图纸未给出部件编号；名称占位不可作为真实料号",
            )
        if part.get("_src") == "ai":
            conf = part.get("confidence")
            valid_conf = (
                isinstance(conf, (int, float))
                and not isinstance(conf, bool)
                and math.isfinite(conf)
                and 0 <= conf <= 1
            )
            if not valid_conf or conf < 0.6:
                add_issue(
                    part,
                    "low_confidence",
                    "confidence",
                    "模型置信度缺失、非法或低于0.6",
                )
            if not valid_conf:
                part["confidence"] = None
            if not (raw.get("evidence") or part.get("spec_note")):
                add_issue(part, "missing_evidence", "evidence", "模型行缺图面文字依据")
        elif part.get("confidence") is not None and (
            not isinstance(part["confidence"], (int, float))
            or isinstance(part["confidence"], bool)
            or not math.isfinite(part["confidence"])
        ):
            part["confidence"] = None
            add_issue(part, "invalid_confidence", "confidence", "置信度必须是有限数值")
        result.append(part)
        indices.append(index + 1)
    by_code = {}
    for part in result:
        code = part.get("part_no")
        if code and code != part.get("name"):
            key = (
                clean_value(part.get("product_prefix")),
                clean_value(part.get("parent")),
                code,
            )
            by_code.setdefault(key, []).append(part)
    for group in by_code.values():
        if len(group) > 1 and any(
            len(
                {
                    spec_key(p.get(key)) if key == "spec" else clean_value(p.get(key))
                    for p in group
                    if clean_value(p.get(key))
                }
            )
            > 1
            for key in ("spec", "material", "unit", "texture")
        ):
            for part in group:
                add_issue(
                    part,
                    "identifier_conflict",
                    "part_no",
                    "同产品同父阶的相同编号对应不同规格/材质/单位/纹理，需核对版本或料号",
                )
    for index, part in zip(indices, result):
        for issue in quality_meta(part).get("issues", []):
            issues.append({"row": index, **issue})
    review_count = sum(bool(p.get("need_review")) for p in result)
    return result, {
        "schema_version": "cad-bom/1",
        "rows": len(result),
        "review_rows": review_count,
        "checks_passed": bool(result) and not issues and not review_count,
        "production_released": False,
        "issues": issues,
    }


def deduplicate_ai_parts(parts, log=None):
    """仅同产品、同父阶、同编号/材质/规格/单位的 AI 多视图行可合并。

    数量不相加；数量冲突留证并送审。矢量/表格行保持不动。
    同名存在多个明确规格时，不将空规格行任意塞给第一种。
    """
    if not parts:
        return parts
    rows = deepcopy(parts)

    def base(p):
        return tuple(
            clean_value(p.get(k)) for k in ("product_prefix", "parent", "level", "name")
        )

    def identity(p, key):
        value = p.get(key)
        if key == "part_no" and value == p.get("name"):
            value = ""
        return spec_key(value) if key == "spec" else clean_value(value)

    fields = (
        "part_no",
        "drawing_no",
        "spec",
        "material",
        "material_raw",
        "unit",
        "texture",
        "edge",
        "surface",
        "make_type",
    )
    groups = {}
    for p in rows:
        if p.get("_src") == "ai":
            groups.setdefault(base(p), []).append(p)
    result, kept, merged = [], {}, 0
    for part in rows:
        b = base(part)
        if (
            part.get("_src") != "ai"
            or not b[-1]
            or b[-1].startswith("待确认-")
            or not (b[0] or b[1])
        ):
            result.append(part)
            continue
        peers = groups[b]
        ambiguous = any(
            not identity(part, key)
            and len({identity(p, key) for p in peers if identity(p, key)}) > 1
            for key in fields
        )
        candidates = [
            p
            for p in kept.get(b, [])
            if all(
                (
                    identity(p, k) == identity(part, k)
                    if k == "texture"
                    else not identity(p, k)
                    or not identity(part, k)
                    or identity(p, k) == identity(part, k)
                )
                for k in fields
            )
        ]
        # ★ 2026-11-19（用户实报「解析出来了重复数据」，截图同一柜体下 572×680×9 的
        #   左/右旁板各出现两遍）：同一块板被多次读取时，**尺寸/单位/图框完全一致**，
        #   材质或图号却各写一版（实木多层贴面 vs 实木多层贴桃花木皮）——严格判据把它们
        #   当成两块板各留一行，界面上就是同规格同名重复。
        #   口径：同图框（drawing_no 相同且非空）+ 同规格 + 同单位 + 无其它同名候选
        #   → 判为同一件，合并并保留字段差异证据（标待复核，不静默吞掉）。
        _loose = None
        if not candidates and not ambiguous:
            _sk = identity(part, "spec")
            _uk = identity(part, "unit")
            _dk = identity(part, "drawing_no")
            if _sk and _uk and _dk:
                _same = [
                    p for p in kept.get(b, [])
                    if identity(p, "spec") == _sk and identity(p, "unit") == _uk
                    and identity(p, "drawing_no") == _dk
                ]
                if len(_same) == 1:
                    _loose = _same[0]
        if _loose is not None:
            candidates = [_loose]
            _meta_l = quality_meta(_loose)
            _diff = {k: [identity(_loose, k), identity(part, k)]
                     for k in fields if identity(_loose, k) != identity(part, k)}
            if _diff:
                _meta_l.setdefault("duplicate_conflicts", []).append(_diff)
                _loose["need_review"] = True
                add_issue(_loose, "duplicate_conflict", "identity",
                          "同图框同规格的重复读取，字段有差异，已合并并标待复核")
        if ambiguous or len(candidates) > 1:
            add_issue(
                part,
                "ambiguous_duplicate",
                "identity",
                "同名部件存在多种规格/材质/编号，无法自动确定重复关系",
            )
        if ambiguous or len(candidates) != 1:
            if not ambiguous:
                kept.setdefault(b, []).append(part)
            result.append(part)
            continue
        hit = candidates[0]
        q1, q2 = quantity(hit.get("qty")), quantity(part.get("qty"))
        if q1 is not None and q2 is not None and q1 != q2:
            meta = quality_meta(hit)
            meta.setdefault("quantity_conflicts", []).append([q1, q2])
            add_issue(
                hit,
                "quantity_conflict",
                "qty",
                "重复视图数量冲突，显示较大值但必须人工确认",
            )
            hit["qty_pending"] = True
        hit["qty"] = (
            max(q for q in (q1, q2) if q is not None)
            if q1 is not None or q2 is not None
            else None
        )
        for key in fields + ("category", "part_type", "sort_code"):
            if not clean_value(hit.get(key)) and clean_value(part.get(key)):
                hit[key] = part[key]
        # ★ 2026-11-19：材质/饰面两版都非空且不同时，保留**更具体的一版**（长串优先，
        #   「实木多层贴桃花木皮」胜过「实木多层贴面」），另一方已记进 duplicate_conflicts。
        for _k in ("material", "material_raw", "texture", "edge", "surface"):
            _a = clean_value(hit.get(_k))
            _b2 = clean_value(part.get(_k))
            if _a and _b2 and _a != _b2 and len(_b2) > len(_a):
                hit[_k] = part[_k]
        for key in ("remark", "spec_note"):
            values = list(
                dict.fromkeys(
                    clean_value(p.get(key))
                    for p in (hit, part)
                    if clean_value(p.get(key))
                )
            )
            if values:
                hit[key] = "；".join(values)
        for key in ("processes", "procs", "review_reasons"):
            values = list(hit.get(key) or [])
            for value in part.get(key) or []:
                if value not in values:
                    values.append(value)
            if values:
                hit[key] = values
        for key in ("need_review", "qty_pending", "qty_unmarked", "_low_conf"):
            if part.get(key):
                hit[key] = True
        # 保守保留较低置信度，缺少模型自评也不能被另一视图的高分遮盖。
        if "confidence" in hit or "confidence" in part:
            values = [p.get("confidence") for p in (hit, part)]
            hit["confidence"] = (
                min(values)
                if all(
                    isinstance(v, (int, float))
                    and not isinstance(v, bool)
                    and math.isfinite(v)
                    for v in values
                )
                else None
            )
        source_meta = quality_meta(part)
        meta = quality_meta(hit)
        meta.setdefault("duplicate_sources", []).append(
            source_meta.get("raw")
            or {k: part.get(k) for k in ("part_no", "qty", "_frame_index", "remark")}
        )
        for issue in source_meta.get("issues", []):
            if issue not in meta.setdefault("issues", []):
                meta["issues"].append(issue)
        hit["_dup_frames"] = int(hit.get("_dup_frames") or 1) + int(
            part.get("_dup_frames") or 1
        )
        merged += 1
    if merged and log is not None:
        log.append(
            f"[cad] 合并同产品同父阶 AI 重复视图 {merged} 行；数量不累加，冲突保留证据待审"
        )
    return result


def _bbox_value(raw):
    """行/单元格 bbox：表格路径给 _tx0.._ty1，标注/块路径给 pos（退化点框）。"""
    for key in ("bbox", "_bbox", "source_bbox"):
        v = raw.get(key)
        if isinstance(v, (list, tuple)) and len(v) >= 4:
            try:
                return [round(float(x), 4) for x in v[:4]]
            except (TypeError, ValueError):
                pass
    box = [raw.get("_tx0"), raw.get("_ty0"), raw.get("_tx1"), raw.get("_ty1")]
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in box):
        return [round(float(v), 4) for v in box]
    pos = raw.get("pos")
    if isinstance(pos, (list, tuple)) and len(pos) >= 2:
        try:
            x, y = round(float(pos[0]), 4), round(float(pos[1]), 4)
            return [x, y, x, y]
        except (TypeError, ValueError):
            pass
    return []


_EVIDENCE_KEYS = (
    "source", "sheet", "frame", "frame_index", "view", "cell", "text",
    "raw_text", "handle", "layout", "block_path", "position", "bbox",
    "table", "table_kind", "rule", "method",
)


def _evidence_item(item, source, raw):
    """统一证据对象；只留可 JSON 序列化的字段，不把模型长文当结构。"""
    if isinstance(item, str):
        item = {"text": item}
    if not isinstance(item, dict):
        return {}
    out = {}
    for key in _EVIDENCE_KEYS:
        if key not in item:
            continue
        v = item.get(key)
        if key in ("frame", "frame_index", "table") and v in (None, ""):
            continue
        if key in ("block_path", "position") and isinstance(v, (list, tuple)):
            out[key] = list(v)
        elif key in ("bbox",):
            try:
                out[key] = [round(float(x), 4) for x in v[:4]]
            except (TypeError, ValueError, IndexError):
                continue
        elif v not in (None, "", [], {}):
            out[key] = v if isinstance(v, (int, float, bool)) else str(v)
    if not out.get("source"):
        out["source"] = str(source or "")
    if not out.get("frame") and raw.get("_frame_index") not in (None, ""):
        out["frame"] = raw.get("_frame_index")
    if not out.get("view") and raw.get("view"):
        out["view"] = str(raw.get("view"))
    if not out.get("bbox"):
        bb = _bbox_value(raw)
        if bb:
            out["bbox"] = bb
    return out


def _source_evidence(raw, source, part):
    """表格类保留行 bbox，标注/块类保留 handle/layout，VLM 保留文本+帧号。

    旧实现把 `raw["evidence"]` 直接压成 `spec_note` 字符串，落库后无法点击回图纸；
    这里统一成 `source_evidence[]`，`spec_note` 只留人话摘要。
    """
    items = raw.get("source_evidence")
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, (list, tuple)):
        items = []
    out = []
    for item in items:
        ev = _evidence_item(item, source, raw)
        if ev:
            out.append(ev)
    # 字段级证据（表头/列/单元格）原样归一，供字段 tooltip 用。
    fe = raw.get("field_evidence")
    field_evidence = {}
    if isinstance(fe, dict):
        for key, val in fe.items():
            vals = val if isinstance(val, (list, tuple)) else [val]
            clean = [_evidence_item(x, source, raw) for x in vals]
            clean = [x for x in clean if x]
            if clean:
                field_evidence[str(key)] = clean
    if field_evidence:
        part["field_evidence"] = field_evidence
    if not out and isinstance(raw.get("evidence"), str):
        ev = _evidence_item({"text": raw.get("evidence")}, source, raw)
        if ev:
            out.append(ev)
    # 表格行即使上游没写 source_evidence，也用行 bbox 补一条，保证可回图纸。
    if not out:
        bb = _bbox_value(raw)
        if bb:
            ev = _evidence_item({"source": source, "bbox": bb,
                                 "table": raw.get("_table")}, source, raw)
            if ev:
                out.append(ev)
    return out, field_evidence


def _decision_meta(raw, source, evidence):
    """产出通道 → (method, actor, assignment.source, rule_id, seed_id)。"""
    src = str(source or raw.get("_src") or "unknown")
    method = str(raw.get("_method") or {
        "ai": "vlm", "text_bom": "text_table", "mingxi": "text_table",
        "attr": "block_attr", "board_label": "board_label",
        "design_text": "design_text", "expand": "derived",
        "derived": "derived", "album": "album_table", "manual": "manual",
    }.get(src, src))
    actor = str(raw.get("_actor") or ("agent" if src == "ai" else "system"))
    assign = raw.get("assignment")
    if not isinstance(assign, dict):
        assign = {"source": {
            "ai": "vlm", "text_bom": "drawing", "mingxi": "drawing",
            "attr": "drawing", "board_label": "drawing", "design_text": "drawing",
            "album": "drawing", "expand": "rule", "derived": "rule",
            "manual": "manual",
        }.get(src, "inferred")}
    origin = raw.get("_origin") if isinstance(raw.get("_origin"), dict) else {}
    rule_id = str(raw.get("_rule_id") or raw.get("rule_id") or origin.get("rule") or "")
    seed_id = str(raw.get("_seed_id") or raw.get("seed_id")
                  or raw.get("candidate_id") or "")
    return method, actor, assign, rule_id, seed_id


def _attach_decision(part, raw, source, evidence):
    """把统一 decision 挂到行上；上游显式 withheld 优先，未给的按 accepted。"""
    try:
        from business_logic import biz_row_origin as _RO
    except Exception:                                      # noqa: BLE001
        return part
    method, actor, assign, rule_id, seed_id = _decision_meta(raw, source, evidence)
    status = str(raw.get("decision_status") or _RO.D_ACCEPTED)
    _RO.set_decision(
        part, status=status,
        reason=str(raw.get("decision_reason") or ""),
        method=method, actor=actor,
        confidence=raw.get("confidence"),
        factors=raw.get("confidence_factors") or raw.get("factors"),
        assignment=assign, rule_id=rule_id, seed_id=seed_id,
        evidence=evidence,
    )
    holds = raw.get("withheld")
    if isinstance(holds, list):
        for hold in holds:
            if not isinstance(hold, dict):
                continue
            _RO.withhold(
                part,
                field=str(hold.get("field") or ""),
                reason=str(hold.get("reason") or "上游标记待定"),
                candidates=hold.get("candidates"),
                evidence=hold.get("evidence") or evidence,
                status=str(hold.get("status") or _RO.D_WITHHELD),
                method=str(hold.get("method") or method),
                actor=str(hold.get("actor") or actor),
                confidence=hold.get("confidence"),
                factors=hold.get("factors"),
                assignment=hold.get("assignment") or assign,
                rule_id=str(hold.get("rule_id") or rule_id),
                seed_id=str(hold.get("seed_id") or seed_id),
            )
    return part


def parts_from_records(records, source):
    """DWG 属性/文字或人工提供的模型 JSON → 现有 parts 契约，离线无需 ERP。"""
    if not isinstance(records, list):
        raise TypeError("提取结果必须是 JSON 数组")
    result = []
    for index, raw in enumerate(records):
        if not isinstance(raw, dict):
            raise TypeError(f"第 {index + 1} 行不是对象")
        raw = dict(raw)
        evidence, field_evidence = _source_evidence(raw, source, {})
        if evidence:
            raw["source_evidence"] = evidence
        if field_evidence:
            raw["field_evidence"] = field_evidence
        part = {
            "name": raw.get("name") or "",
            "part_no": raw.get("code") or raw.get("part_no") or "",
            "drawing_no": raw.get("drawing_no") or "",
            "spec": raw.get("spec") or "",
            "material": raw.get("material") or "",
            "qty": raw.get("qty"),
            "unit": raw.get("unit") or "",
            "remark": raw.get("remark") or "",
            "parent": raw.get("parent") or "",
            "level": raw.get("level"),
            "product_prefix": raw.get("product_prefix") or "",
            "make_type": raw.get("make_type") or "",
            "category": raw.get("category") or "",
            # 「编码」列表头=图面批注编号，不是图号/装配前缀（下游禁止据此重建组件层）
            "code_is_annotation": bool(raw.get("code_is_annotation")),
            "processes": raw.get("processes") or [],
            "texture": raw.get("texture") or "",
            "edge": raw.get("edge") or "",
            "_src": "ai" if source == "ai" else raw.get("_src") or source,
            "confidence": raw.get("confidence"),
            "spec_note": (raw.get("evidence") if isinstance(raw.get("evidence"), str)
                          else "；".join(raw.get("_pending") or [])),
        }
        capture_source(part, raw)
        from business_logic.biz_part_type import split_part_fields

        split_part_fields(part)
        quality_meta(part)["raw"].update(
            {
                key: raw[key]
                for key in ("view", "_pending", "parent", "level")
                if key in raw
            }
        )
        result.append(part)
        # ★ 2026-11-19（用户口径「之后产生的数据都得标记好从那里输出的日志」）：
        #   每条部件行记产出通道 + 模块/函数 + 原始来源标识，落库进 extra_json.origin。
        try:
            from business_logic import biz_row_origin as _RO
            _ch = {"ai": "vlm", "attr": "attr", "text_bom": "text_bom",
                   "frame_text": "frame_text", "mingxi": "text_bom",
                   "design_text": "design_text", "board_label": "frame_text",
                   "album": "album", "expand": "expand"}.get(str(source), str(source) or "unknown")
            _prev = raw.get("_origin") if isinstance(raw.get("_origin"), dict) else {}
            if not _prev and isinstance(raw.get("origin"), dict):
                _prev = raw.get("origin")
            _RO.tag(part, _ch, "business_logic.biz_cad_bom_quality",
                    "parts_from_records", rule=str(source or ""),
                    detail=str(part.get("name") or ""))
            if _prev.get("module"):
                _o = _RO.get(part)
                _o["producer"] = "%s.%s" % (_prev.get("module"), _prev.get("func") or "?")
                _o["producer_channel"] = str(_prev.get("channel") or "")
                _o["producer_rule"] = str(_prev.get("rule") or "")
                part["origin"] = dict(_o)
                _RO._extra_dict(part)["origin"] = dict(_o)
            _attach_decision(part, raw, source, evidence)
        except Exception:                          # noqa: BLE001
            pass
    return result
