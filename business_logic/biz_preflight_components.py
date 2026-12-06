"""Read-only checks of drawing annotations; never turn global hints into part facts."""
import json
import math
import re

from backend import cad_design_bom as design

MAX_TEXTS = 20000
MAX_ROWS = 300
NUMBER = r"\d+(?:\.\d+)?"
UNIT = r"mm|cm|毫米|厘米|英寸|inch|in|米|m"
SIZE_RE = re.compile(rf"(?<![\d.φΦØ∅-])({NUMBER})\s*({UNIT})?\s*[xX×*]\s*"
                     rf"({NUMBER})\s*({UNIT})?\s*[xX×*]\s*({NUMBER})\s*({UNIT})?(?![\d.])", re.IGNORECASE)
THICK_RE = re.compile(rf"(?:厚度?\s*[:：=]?\s*({NUMBER})|({NUMBER})\s*(?:mm\s*厚|厚|mm\s*底板|t\b)|"
                      rf"THK\s*[:：=]?\s*({NUMBER}))", re.IGNORECASE)
HOLE_RE = re.compile(rf"[φΦØ∅]\s*({NUMBER})", re.IGNORECASE)
CONNECTION_RE = re.compile(r"三合一|偏心连接|榫卯|焊接|卡扣|螺接|螺丝|螺栓|胶合")
LIMITS = [
    "按可读文字标注列出候选；无名称标注的纯轮廓不能在本体检中确定板件或五金身份。",
    "同一标注多处出现不等于多件；候选条数不作为生产数量，不合并不同位置的同名件。",
    "属性按块实例关联；矩形轮廓、圆孔和尺寸仅在归属唯一时关联；歧义时保留待确认。",
    "圆形候选坐标以关联矩形左下角为基准；孔深、加工面、配合件和装配关系仍需确认。",
    "不运行视觉模型或 OCR；遮挡、重叠字、扫描像素、文字炸成线条及无标注非标件需人工核对。",
    "不检查 ERP 是否存在、库存、价格、加工公差、结构强度或五金安装可行性。",
]

# 检查项清单：前端「可识别范围」和说明文档共用这一份口径。
# scope：board=只对部件/板件执行，hardware=只对五金/外购件执行，both=两类都执行。
CHECK_RULES = (
    {"rule": "C01", "label": "名称", "scope": "both"},
    {"rule": "C02", "label": "数量", "scope": "both"},
    {"rule": "C03", "label": "材质/饰面声明", "scope": "both"},
    {"rule": "C04", "label": "长×宽×厚 / 型号规格", "scope": "both"},
    {"rule": "C05", "label": "厚度", "scope": "board"},
    {"rule": "C06", "label": "开孔", "scope": "both"},
    {"rule": "C07", "label": "连接方式", "scope": "both"},
    {"rule": "C08", "label": "供货责任", "scope": "both"},
    {"rule": "C09", "label": "矩形轮廓关联", "scope": "board"},
    {"rule": "C10", "label": "尺寸标注一致性", "scope": "board"},
)
_SCOPE = {item["rule"]: item["scope"] for item in CHECK_RULES}


def capability_matrix():
    """本次板件/五金检查能认什么、按哪些规则判 —— 由代码词表直接生成，避免文档漂移。"""
    return {
        "boards": list(design.PART_WORDS),
        "boards_joint": ["顶底板"],
        "hardware": list(design.HW_WORDS),
        "hardware_alias": {"门把手": "拉手"},
        "hardware_joint": ["偏心连接件预埋件"],
        "materials": list(design.MAT_TOKENS),
        "material_labels": ["材质", "材料", "基材"],
        "negation_subjects": ["背板", "封板", "门板", "拉手"],
        "checks": [dict(item) for item in CHECK_RULES],
    }


def unavailable(reason):
    return {"status": "na", "reason": reason, "items": [], "constraints": [],
            "declarations": [], "summary": {"total": 0}, "limits": list(LIMITS),
            "capabilities": capability_matrix(), "geometry_evidence": {}}


def _instance_key(source):
    return (source.get("layout") or "Model", json.dumps(source.get("block_path") or [], sort_keys=True))


def _attribute_record(entity, evidence, template):
    from backend.cad_text import (
        _attr_field_of,
        _is_mingxi_row,
        _is_titleblock,
        _map_attribs,
    )
    attributes = list(entity.attribs)
    raw = {a.dxf.tag: a.dxf.text for a in attributes}
    if not raw:
        return None
    if not _is_mingxi_row(entity.dxf.name, raw) and (template or _is_titleblock(entity.dxf.name, raw)):
        return None
    fields = _map_attribs(raw)
    if not fields.get("name") or not design._claims(fields["name"]):
        return None
    point = next((a.dxf.insert for a in attributes if _attr_field_of(a.dxf.tag) == "name"), entity.dxf.insert)
    sources = {}
    for attr in attributes:
        field = _attr_field_of(attr.dxf.tag)
        if field:
            sources.setdefault(field, []).append({**evidence, "handle": attr.dxf.handle,
                "tag": attr.dxf.tag, "value": attr.dxf.text,
                "position": [float(attr.dxf.insert.x), float(attr.dxf.insert.y)]})
    if not sources.get("spec") and fields.get("spec"):
        sources["spec"] = [source for field in ("length", "width", "thickness") for source in sources.get(field, [])]
    return {**evidence, "text": fields["name"], "pos": [float(point.x), float(point.y)],
            "layer": entity.dxf.get("layer", "0"), "_fields": fields, "_field_sources": sources,
            "_raw_attributes": raw}


def collect_dxf(doc, source_file, geometry=None, contour=None, layer_is_aux=None):
    """Reuse the production instance walker, including xref/clipping safeguards."""
    from backend.cad_entity_evidence import walk_instances
    texts, issues, kinds, structured_instances = [], [], {}, set()
    # 全图几何证据：只用于「图纸体检」的语义信号与不可识别原因说明，
    # 不进入板件候选判定。块内图元经 walk_instances 展开，所以这里能看见嵌套块里的轮廓。
    stats = {"closed_poly": 0, "circle": 0, "dimension": 0, "insert": 0, "attrib": 0}
    for entity, evidence, template in walk_instances(
            doc.modelspace(), {"source_file": str(source_file)}, issues):
        kind = entity.dxftype()
        kinds[kind] = kinds.get(kind, 0) + 1
        if kind == "INSERT":
            stats["insert"] += 1
        elif kind == "ATTRIB":
            stats["attrib"] += 1
        elif kind in ("LWPOLYLINE", "POLYLINE"):
            if getattr(entity, "closed", False) or getattr(entity, "is_closed", False):
                stats["closed_poly"] += 1
        elif kind == "CIRCLE":
            stats["circle"] += 1
        elif kind == "DIMENSION":
            stats["dimension"] += 1
        if geometry is not None and not template:
            geometry.collect(entity, evidence)
        if contour is not None and not template:
            try:
                layer = entity.dxf.get("layer", "0") if entity.dxf.hasattr("layer") else "0"
            except Exception:  # noqa: BLE001
                layer = "0"
            if not (layer_is_aux and layer_is_aux(layer)):
                contour.collect(entity, evidence)
        if kind == "INSERT":
            record = _attribute_record(entity, evidence, template)
            if record:
                texts.append(record)
                structured_instances.add(_instance_key(evidence))
            if len(texts) >= MAX_TEXTS:
                issues.append({"code": "text_limit", "message": f"文字扫描达到 {MAX_TEXTS} 条上限"})
                break
            continue
        if kind not in ("TEXT", "MTEXT", "ATTRIB"):
            continue
        if kind == "ATTRIB" and _instance_key(evidence) in structured_instances:
            continue
        try:
            text = entity.plain_text() if kind == "MTEXT" else entity.dxf.text
            point = entity.dxf.insert
            pos = [float(point.x), float(point.y)]
            if not all(math.isfinite(v) for v in pos):
                continue
        except (AttributeError, TypeError, ValueError):
            continue
        texts.append({**evidence, "text": text, "pos": pos,
                      "layer": entity.dxf.get("layer", "0"),
                      "text_role": "titleblock_template" if template and kind != "ATTRIB" else "annotation"})
        if len(texts) >= MAX_TEXTS:
            issues.append({"code": "text_limit", "message": f"文字扫描达到 {MAX_TEXTS} 条上限，剩余内容未检查"})
            break
    if any(layout.name != "Model" and len(layout) for layout in doc.layouts):
        issues.append({"code": "paper_space", "message": "存在布局空间实体；本次 DXF 板件检查仅扫描模型空间"})
    for kind in ("ACAD_PROXY_ENTITY", "IMAGE", "OLE2FRAME", "SPLINE", "WIPEOUT"):
        if kinds.get(kind):
            issues.append({"code": kind.lower(), "message": f"发现 {kind} ×{kinds[kind]}；未用于板件/孔位的语义判定"})
    return texts, issues, kinds, stats


def inspect_dxf(doc, source_file, layer_is_aux=None):
    try:
        from business_logic.biz_preflight_geometry import DrawingGeometry
        geometry = DrawingGeometry(doc.units)
        # ★ 2026-11-30（用户口径「图号不需要检查，也不需要检查缺口」）：
        #   不再跑 ContourQuality 的逐端点断头/缺口拓扑；矢量/几何结果统一由
        #   ①图纸检查阶段的 cad_precheck 产出，这里只做板件/五金字段检查。
        texts, issues, kinds, stats = collect_dxf(
            doc, source_file, geometry, None, layer_is_aux=layer_is_aux)
        issues.extend({"code": "reader_warning", "message": "源图读取警告：" + message}
                      for message in getattr(doc, "_cad_reader_warnings", []))
        report = inspect_components(texts, drawing_unit=doc.units or None, issues=issues, geometry=geometry)
        report["geometry_evidence"] = stats
        report["contour_quality"] = {
            "status": "skipped",
            "reason": "2026-11-30 用户口径：图纸检查不检查轮廓断点/缺口",
        }
        return report, kinds
    except Exception as error:  # noqa: BLE001 -- preflight reports file-reader failures as data
        return unavailable(f"板件/五金检查未完成：{type(error).__name__}: {str(error)[:120]}"), {}


def _local_text(row):
    """A size/quantity after another noun cannot belong to this noun."""
    text = row.get("remark") or ""
    evidence = (row.get("source_evidence") or [{}])[0]
    span = evidence.get("text_span")
    if not span:
        return text
    claims = design._claims(text)
    if len(claims) <= 1:
        return text
    start, end = span
    stop = next((c[0] for c in claims if c[0] >= end), len(text))
    return text[start:stop]


def _check(rule, label, status, value, reason, scope=None):
    return {"rule": rule, "label": label, "status": status, "value": value, "reason": reason,
            "scope": scope or _SCOPE.get(rule, "both")}


def _explicit_value(text, labels):
    match = re.search(rf"(?:{labels})\s*[:：]\s*([^，,；;]+)", text)
    if not match:
        return None
    # A following count/field/process is not part of the material name or model.
    return re.split(rf"\s+(?={NUMBER}\s*(?:件|个|只|根|块|张|套)|[φΦØ∅]|"
                    r"材质|材料|基材|型号|规格|厚度|孔|通孔|沉孔|螺接|客供|甲供)",
                    match[1], maxsplit=1)[0].strip() or None


def _positive_number(value):
    match = re.fullmatch(rf"\s*({NUMBER})\s*(?:{UNIT}|件|个|只|根|块|张|套)?\s*", str(value or ""), re.IGNORECASE)
    number = float(match[1]) if match else None
    return number if number and math.isfinite(number) and number > 0 else None


def _unit_factor(unit):
    if isinstance(unit, int):
        try:
            from ezdxf.units import conversion_factor
            return conversion_factor(unit, 4) if unit else None
        except (ValueError, TypeError, ZeroDivisionError):
            return None
    return {"mm": 1, "毫米": 1, "cm": 10, "厘米": 10, "m": 1000, "米": 1000,
            "in": 25.4, "inch": 25.4, "英寸": 25.4}.get(str(unit or "").lower())


def _sizes(text, fields, drawing_unit, qty):
    from common.spec_geom import plate_dims
    spec = str(fields.get("spec") or text)
    size = SIZE_RE.search(spec)
    if not size:
        return None, False
    numbers = [float(size[i]) for i in (1, 3, 5)]
    units = [size[i] for i in (2, 4, 6)]
    shared_unit = units[2] if not units[0] and not units[1] else None
    factors = [_unit_factor(u or shared_unit) or _unit_factor(fields.get("unit")) or _unit_factor(drawing_unit)
               for u in units]
    values = [n*(factor or 1) for n, factor in zip(numbers, factors)]
    if not all(math.isfinite(v) and v > 0 for v in values):
        return None, False
    # Reuse the owning parser's thickness/quantity disambiguation; an explicit
    # unit per thickness or named attributes is stronger than a bare third number.
    explicit = bool(units[2] or fields.get("thickness"))
    ordered = sorted(values, reverse=True) if explicit else values
    parsed_spec = "x".join(str(v) for v in ordered) + ("t" if explicit else "")
    length, width, thickness, known = plate_dims(parsed_spec, qty=None if explicit else qty)
    return [length, width, thickness if known else None], all(factors)


def _inspect(row, drawing_unit):
    text = _local_text(row)
    fields = row.get("_fields") or {}
    hardware = row.get("category") == "五金/外购"
    checks = [_check("C01", "名称", "ok", row.get("part_role") or row["name"],
                     "命中 cad_design_bom 部件/五金词表；保留原文及位置")]
    qty = _positive_number(fields["qty"]) if "qty" in fields else row.get("qty")
    qty_state = "weak" if row.get("qty_pending") else ("ok" if qty and qty > 0 else "missing")
    checks.append(_check("C02", "数量", qty_state, qty,
                         "公母件 1:1 推导，待人工确认" if row.get("qty_pending") else
                         ("本标注明写正数件数" if qty_state == "ok" else "未读到正数件数；规格数字不作为数量")))
    material = fields.get("material") or row.get("material")
    explicit_mat = _explicit_value(text, "材质|材料|基材")
    if explicit_mat:
        material = explicit_mat
    if hardware and not material:
        # 五金通常只写型号/品牌，不写板材牌号；未声明材质记为「本项不适用」，
        # 不把每一件标准五金都标成「信息不全」（数量/规格缺失仍会照常拦截）。
        checks.append(_check("C03", "材质/饰面声明", "na", None,
                             "五金标注未声明材质；本项不作为缺失项，不借用其他件材质"))
    else:
        checks.append(_check("C03", "材质/饰面声明", "ok" if material else "missing", material,
                             "同一标注中的材质词或显式材质值；牌号/饰面仍需核定" if material else
                             "本标注未读到材质；不借用全图其他件的材料"))
    if hardware:
        model = re.search(r"\bM\d+(?:[xX×*]\d+)?\b", text, re.IGNORECASE)
        spec = fields.get("spec") or _explicit_value(text, "型号|规格") or (model[0] if model else row.get("spec"))
        checks.append(_check("C04", "型号/规格", "ok" if spec else "missing", spec,
                             "仅确认规格文字存在，未确认标准、品牌、承载或安装兼容性", scope="hardware"))
    else:
        dims, mm = _sizes(text, fields, drawing_unit, qty)
        valid = bool(dims and all(v and v > 0 for v in dims))
        checks.append(_check("C04", "长×宽×厚", "ok" if valid and mm else "weak" if valid else "missing", dims,
                             "读取同一标注的三维规格，未做轮廓几何校验" if valid and mm else
                             "有三维规格但毫米单位未确认" if valid else "未读到三个正数尺寸；不从邻近尺寸猜测",
                             scope="board"))
        thick = THICK_RE.search(text)
        thickness = dims[2] if valid else _positive_number(fields.get("thickness")) or (
            float(next(g for g in thick.groups() if g)) if thick else None)
        checks.append(_check("C05", "厚度", "ok" if thickness and thickness > 0 else "missing", thickness,
                             "三维规格第三项或明确厚度标注；未校验材质与板厚是否匹配", scope="board"))
    diameters = [float(m[1]) for m in HOLE_RE.finditer(text) if float(m[1]) > 0]
    hole_note = bool(diameters or re.search(r"孔|排钻", text))
    checks.append(_check("C06", "开孔", "weak" if hole_note else "na", diameters or None,
                         "有开孔/孔径文字；孔中心、基准、深度及所属实体仍待核对" if hole_note else
                         "本标注无开孔信息；不能据此判定实物无孔"))
    # 件名本身不是「连接方式」证据：一条「螺栓 M6x20 4个 螺接」只应记「螺接」，
    # 不能把被检对象的名字再当成它自己的连接方式；但同一词在「螺丝固定」这类
    # 真实连接描述里再次出现时，保留后一次（只移除与件名对应的首次命中）。
    connection = CONNECTION_RE.findall(text)
    if row.get("name") in connection:
        connection.remove(row["name"])
    checks.append(_check("C07", "连接方式", "weak" if connection else "na", list(dict.fromkeys(connection)) or None,
                         "只读取连接词，未验证连接双方、孔距、紧固规格及装配可行性" if connection else
                         "本标注无连接方式；未推断装配关系"))
    if row.get("supply_owner"):
        checks.append(_check("C08", "供货责任", "ok", row["supply_owner"], "客供/甲供仍保留候选，不作为我方采购结论"))
    required = [c for c in checks if c["rule"] in ("C02", "C03", "C04", "C05")]
    status = "incomplete" if any(c["status"] == "missing" for c in required) else "review"
    pending = list(row.get("_pending") or [])
    if "qty" in fields and qty:
        pending = [p for p in pending if "未标注数量" not in p]
    if not hardware and valid:
        pending = [p for p in pending if not p.startswith("尺寸未关联")]
        pending.append("已读取规格文字；与实体轮廓的对应关系待确认")
    field_sources = row.get("_field_sources") or {}
    for check in checks:
        field = {"C01": "name", "C02": "qty", "C03": "material", "C04": "spec", "C05": "thickness"}.get(check["rule"])
        if field_sources.get(field):
            check["sources"] = field_sources[field]
            check["reason"] += "；来自同一块实例的属性字段"
    return {"id": row.get("candidate_id"), "name": row.get("part_role") or row["name"],
            "category": row["category"], "status": status, "checks": checks,
            "text": row.get("remark"), "attributes": row.get("_raw_attributes"), "position": row.get("pos"),
            "layout": row.get("layout"), "source": row.get("source_evidence") or [],
            "pending": pending}


def inspect_components(texts, drawing_unit=None, issues=None, geometry=None):
    """No database, model calls, derived dimensions or BOM mutations."""
    groups = {}
    for text in texts:
        groups.setdefault(text.get("layout") or "Model", []).append(text)
    rows, constraints, declarations = [], [], []
    for group in groups.values():
        candidates, meta = design.extract_design_bom({"texts": group})
        records = {(_instance_key(t), t.get("handle")): t for t in group if t.get("_fields")}
        for row in candidates:
            source = (row.get("source_evidence") or [{}])[0]
            record = records.get((_instance_key(source), source.get("handle")))
            if record:
                for key in ("_fields", "_field_sources", "_raw_attributes"):
                    row[key] = record[key]
        rows.extend(candidates)
        constraints.extend(meta["constraints"])
        # 只有材质声明、没有构件名的文字：保留下来单独展示，绝不自动拼给任何板件。
        declarations.extend(meta.get("material_declarations") or [])
    items = [_inspect(row, drawing_unit) for row in rows]
    reported_issues = list(issues or [])
    if geometry is not None:
        try:
            geometry.bind(items)  # Check every candidate before limiting display rows.
        except Exception as error:  # noqa: BLE001 -- optional geometry cannot discard readable annotations
            reported_issues.append({"code": "geometry_unavailable", "message":
                                    f"几何关联未完成：{type(error).__name__}，标注检查结果仍可核对"})
        reported_issues.extend(geometry.issues)
    return {"status": "checked", "reason": "标注证据检查完成；待核对项不代表可直接生产",
            "summary": {"total": len(items),
                        "boards": sum(i["category"] == "部件" for i in items),
                        "hardware": sum(i["category"] == "五金/外购" for i in items),
                        "incomplete": sum(i["status"] == "incomplete" for i in items),
                        "review": sum(i["status"] == "review" for i in items),
                        "excluded": len(constraints), "shown": min(len(items), MAX_ROWS)},
            "items": items[:MAX_ROWS], "constraints": constraints[:MAX_ROWS],
            "declarations": declarations[:MAX_ROWS],
            "issues": reported_issues, "limits": list(LIMITS),
            "capabilities": capability_matrix(), "geometry_evidence": {}}
