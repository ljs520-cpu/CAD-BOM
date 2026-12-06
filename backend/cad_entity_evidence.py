"""CAD instance traversal and dimension evidence, without application services."""
import hashlib
import logging
import math
from pathlib import Path
import re
import threading

from common.cad_text_codec import decode_unicode_escapes


def source_identity(path):
    p = Path(path)
    result = {"source_file": str(p.resolve())}
    if p.is_file():
        result["source_sha256"] = hashlib.sha256(p.read_bytes()).hexdigest()
    return result


def read_document(path, encoding=None):
    """Keep reader warnings scoped to the current parse, also under concurrency."""
    import ezdxf
    messages = []
    thread_id = threading.get_ident()

    class Capture(logging.Handler):
        def emit(self, record):
            if record.thread == thread_id and len(messages) < 100:
                message = record.getMessage()
                if message not in messages:
                    messages.append(message)

    handler = Capture(logging.WARNING)
    logger = logging.getLogger("ezdxf")
    logger.addHandler(handler)
    try:
        doc = ezdxf.readfile(path, encoding=encoding) if encoding else ezdxf.readfile(path)
        doc._cad_reader_warnings = messages
        return doc
    finally:
        logger.removeHandler(handler)


def is_title_block(block):
    if re.search(r"(?i)(bom|spec|frame|sheet|图框|明细|标题|清单|title)", block.name):
        return True
    # A table template can have an anonymous name. Require multiple field labels,
    # rather than interpreting a part's single material annotation as a title block.
    labels = set()
    for e in block:
        if e.dxftype() in ("TEXT", "MTEXT", "ATTDEF"):
            text = e.plain_text() if e.dxftype() == "MTEXT" else e.dxf.get("text", "")
            text = decode_unicode_escapes(text)
            for label in ("产品名称", "图号", "Drawing No", "Project Title", "材料名称", "工艺要求"):
                if label in text:
                    labels.add(label)
    return len(labels) >= 2


def walk_instances(layout, source, issues, check_cancelled=lambda: None,
                   max_depth=12, max_entities=100000):
    """Yield (entity in world coordinates, evidence, title-template flag).

    Definition handles identify source entities; block_path identifies instances.
    Templates expose text only, keeping borders/logos out of panel geometry.
    Clipped/xref/non-transformable content is explicitly reported as incomplete.
    """
    from ezdxf.math import Matrix44
    count = 0
    halted = False
    title_cache = {}

    def issue(code, evidence, message):
        entry = {"code": code, "evidence": evidence, "message": message}
        if entry not in issues:
            issues.append(entry)

    def walk(entity, matrix, path, names, template=False, inherited_layer="0"):
        nonlocal count, halted
        if halted:
            return
        check_cancelled()
        count += 1
        evidence = {**source, "handle": entity.dxf.get("handle"),
                    "layout": layout.name, "block_path": path,
                    "transform": list(matrix)}
        if count > max_entities:
            issue("instance_limit", evidence, "块展开超过实体上限，剩余内容待核对")
            halted = True
            return
        kind = entity.dxftype()
        effective_layer = entity.dxf.get("layer", "0")
        if effective_layer == "0" and path:
            effective_layer = inherited_layer
        if kind != "INSERT":
            if template and kind not in ("TEXT", "MTEXT", "ATTRIB"):
                return
            if not path:
                yield entity, evidence, template
                return
            try:
                copy = entity.copy()
                copy.transform(matrix)
                copy.dxf.layer = effective_layer
                if kind == "DIMENSION" and (entity.dxf.dimtype & 15) not in (2, 5):
                    before = _finite(entity.get_measurement())
                    after = _finite(copy.get_measurement())
                    cached = _finite(entity.dxf.get("actual_measurement"))
                    evidence["source_actual_measurement"] = cached
                    if before and after is not None and cached is not None:
                        copy.dxf.actual_measurement = cached * abs(after / before)
            except Exception as error:
                issue("entity_transform", evidence, f"{kind} 实例变换失败：{error}")
                return
            yield copy, evidence, template
            return

        name = entity.dxf.name
        block = entity.block()
        if block is None:
            issue("missing_block", evidence, f"块定义缺失：{name}")
            return
        if name not in title_cache:
            title_cache[name] = is_title_block(block)
        is_template = template or title_cache[name]
        if name in names or len(path) >= max_depth:
            issue("block_recursion", evidence, f"块循环或嵌套超过上限：{name}")
            return
        if block.block.dxf.get("flags", 0) & 12:
            issue("external_reference", evidence, f"外部参照未内联：{name}")
            return
        # ezdxf virtual expansion does not apply XCLIP. Do not silently read
        # invisible/clipped parts as physical instances.
        if entity.has_extension_dict and "ACAD_FILTER" in entity.get_extension_dict():
            issue("clipped_block", evidence, f"块包含裁剪边界，需核对可见范围：{name}")
            return
        variants = entity.multi_insert() if entity.mcount > 1 else (entity,)
        for index, insert in enumerate(variants):
            step = {"handle": entity.dxf.get("handle"), "name": name, "array_index": index}
            child_path = path + [step]
            world = Matrix44.chain(insert.matrix44(), matrix)
            try:
                copy = insert if not path and entity.mcount <= 1 else insert.copy().transform(matrix)
                insert_evidence = {**evidence, "block_path": child_path,
                                   "transform": list(world)}
                yield copy, insert_evidence, is_template
            except Exception as error:
                issue("insert_transform", evidence, str(error))
            # Attribute coordinates are already in the parent's space.
            attribute_matrix = matrix
            for attrib in insert.attribs:
                yield from walk(attrib, attribute_matrix, child_path, names + (name,),
                                is_template, effective_layer)
            for child in block:
                if child.dxftype() in ("ATTDEF", "ATTRIB"):
                    continue  # Only actual instance attributes carry filled values.
                yield from walk(child, world, child_path, names + (name,),
                                is_template, effective_layer)

    # 顺序说明（2026-11-20 实测）：旧版按 layout 原序直接 walk，大图前几个 INSERT
    # 会先展开几十万颗五金/阵列，`max_entities` 在到达图框和 DIMENSION 之前就触发，
    # 结果 raw["dims"]/raw["texts"] 全为空，产品/柜体三视图规格直接消失。
    # 现在先收口**顶层非 INSERT**（标注/文字/轮廓），再走标题栏 INSERT，最后才展开
    # 其余块；这样 10 万实体上限只截断块内深层硬件，不再吃掉整张图纸的标注。
    # 同一层实体只遍历一遍，句柄/证据不变，raw 记录顺序只影响列表顺序不影响语义。
    top = list(layout)
    title_insert_ids = set()
    for entity in top:
        if entity.dxftype() != "INSERT":
            continue
        try:
            _name = entity.dxf.name
            if _name not in title_cache:
                _block = entity.block()
                title_cache[_name] = bool(_block is not None and is_title_block(_block))
            if title_cache[_name]:
                title_insert_ids.add(id(entity))
        except Exception:                                    # noqa: BLE001
            continue

    # ① 顶层非 INSERT：DIMENSION / TEXT / 轮廓，必须先于任何块展开收口。
    for entity in top:
        if entity.dxftype() != "INSERT":
            yield from walk(entity, Matrix44(), [], ())
    # ② 标题栏块：只含标题/属性文本，展开成本低，必须先于大块五金阵列。
    for entity in top:
        if entity.dxftype() == "INSERT" and id(entity) in title_insert_ids:
            yield from walk(entity, Matrix44(), [], ())
    # ③ 其余 INSERT：按原序展开，受 max_entities 预算约束。
    for entity in top:
        if entity.dxftype() == "INSERT" and id(entity) not in title_insert_ids:
            yield from walk(entity, Matrix44(), [], ())


def _finite(value):
    try:
        v = float(value)
        return v if math.isfinite(v) else None
    except (ValueError, TypeError, OverflowError):
        return None


def dimension_evidence(entity):
    """Keep geometry, cached measurement, style and text separate; reject conflicts.

    value is the usable dimensional constraint, None for conflicting/unsupported
    values. Raw quantities remain in drawing units until the caller normalizes.
    """
    base_type = entity.dxf.dimtype & 15
    unit = "degree" if base_type in (2, 5) else "drawing_unit"
    actual = _finite(entity.dxf.get("actual_measurement"))
    try:
        measured = entity.get_measurement()
        if base_type == 6:
            measured = measured.x if entity.dxf.dimtype & 64 else measured.y
        geometric = _finite(measured)
    except (AttributeError, TypeError, ValueError, ZeroDivisionError):
        geometric = None
    override = str(entity.dxf.get("text", "") or "")
    try:
        style = entity.override()
        settings = {key: style.get(key, default) for key, default in (
            ("dimlfac", 1.0), ("dimdec", 2), ("dimrnd", 0.0),
            ("dimtol", 0), ("dimlim", 0), ("dimtp", 0.0), ("dimtm", 0.0),
            ("dimalt", 0), ("dimpost", ""), ("dimapost", ""))}
    except (AttributeError, KeyError, ValueError):
        settings = {"dimlfac": 1.0, "dimdec": 2, "dimrnd": 0.0}
    factor = _finite(settings["dimlfac"]) if unit != "degree" else 1.0
    precision = max(0, min(8, int(settings["dimdec"] or 0)))
    tolerance = max(10 ** -precision / 2, abs(geometric or actual or 0) * 1e-7)
    problems = []
    if factor is None or factor <= 0:
        problems.append("不支持的尺寸比例，需核定图纸空间及实体覆盖")
    measurement = actual if actual not in (None, 0) else geometric
    if geometric is not None and actual not in (None, 0) and abs(actual-geometric) > tolerance:
        problems.append("缓存测量值与定义点几何值不一致")
    displayed = measurement * factor if measurement is not None and factor and factor > 0 else None
    increment = _finite(settings.get("dimrnd"))
    if displayed is not None:
        if increment and increment > 0:
            displayed = round(displayed / increment) * increment
        displayed = round(displayed, precision)
    explicit_value = None
    if override.strip() and override.strip() != "<>" and "<>" not in override:
        match = re.fullmatch(r"\s*(?:[φΦØ⌀Rr])?\s*([+-]?\d+(?:\.\d+)?)\s*(?:mm|°)?\s*", override)
        explicit_value = _finite(match[1]) if match else None
        if explicit_value is None:
            problems.append("标注文字覆盖无法确定唯一数值")
        elif displayed is None or abs(explicit_value-displayed) > tolerance:
            problems.append("标注文字覆盖与测量显示值冲突")
    # A single space intentionally suppresses dimension text in AutoCAD.
    if override == " ":
        problems.append("标注显示文字已隐藏")
    chosen = measurement * factor if measurement is not None and factor and factor > 0 else None
    if explicit_value is not None:
        chosen = explicit_value
    if chosen is None:
        problems.append("无法读取标注测量值")
    return {"value": round(chosen, 6) if chosen is not None and not problems else None,
            "geom_len": geometric, "actual_measurement": actual,
            "display_value": displayed, "text_override_value": explicit_value,
            "dimension_unit": unit, "dimstyle": entity.dxf.get("dimstyle"),
            "dimension_style": settings, "dimension_issues": problems,
            "state": "unresolved" if problems else "extracted",
            "value_basis": "explicit_override" if explicit_value is not None else "measurement_and_style"}
