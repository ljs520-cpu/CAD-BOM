"""CAD「选择类似对象」→ BOM 数量补全（确定性，不调模型）。

用户口径（2026-11-23）：
  · 图纸里同一个五金/板件只标一次，不必每个实例都重复标注；
  · 按 AutoCAD SelectSimilar 的思路，用**块引用**或**同形轮廓**找到同类对象，
    出现次数就是数量；找不到同类/证据不唯一时宁可留空，不默认 1。

边界：
  · 只补 qty 为空/待确认的行，已有明确数量不覆盖；
  · 块名必须唯一匹配，轮廓必须同视图同形；三视图重复件按「单视图最大计数」计，
    不把正视/侧视/俯视三张图的数量相加；
  · 产出只写 `qty_basis` 与证据，仍标 need_review，交人工确认后再进 ERP。
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict

from common.cad_text_codec import decode_unicode_escapes
from common.num_parse import to_number

_EMPTY = frozenset({"", "none", "null", "nan", "n/a", "待定", "待确认", "?", "？", "-", "--"})
_SYMMETRY = re.compile(r"(左右|两侧|双边|对称|双面|各一|左右组合)")
_TWO_PREFIX = re.compile(r"(?<!\d)2\s*[-*×xX]\s*(?:M|m)\s*\d")


def _clean(value):
    if value is None:
        return ""
    text = decode_unicode_escapes(str(value))
    return re.sub(r"\s+", "", text).strip().lower()


def _num(value):
    return to_number(re.sub(r"[^\d.+-]", "", str(value or "")), None)


def _raw_meta(part):
    """兼容 part.extra_json / part.extra_json.extra_json 两层历史结构。"""
    val = part.get("extra_json")
    if isinstance(val, str):
        try:
            import json
            val = json.loads(val)
        except (ValueError, TypeError):
            val = {}
    if not isinstance(val, dict):
        return {}
    inner = val.get("extra_json")
    if isinstance(inner, str):
        try:
            import json
            inner = json.loads(inner)
        except (ValueError, TypeError):
            inner = {}
    cad = (inner or {}).get("cad_bom") if isinstance(inner, dict) else None
    if not isinstance(cad, dict):
        cad = val.get("cad_bom") if isinstance(val.get("cad_bom"), dict) else {}
    return cad or {}


def _cad_meta(part):
    """返回真正会被 biz_cad_bom_quality 读取的 cad_bom 字典并保证可写。"""
    val = part.get("extra_json")
    if not isinstance(val, dict):
        val = {}
        part["extra_json"] = val
    inner = val.get("extra_json")
    if not isinstance(inner, dict):
        inner = {}
        val["extra_json"] = inner
    cad = inner.get("cad_bom")
    if not isinstance(cad, dict):
        cad = val.get("cad_bom") if isinstance(val.get("cad_bom"), dict) else {}
        inner["cad_bom"] = cad
    return cad


def _raw_qty(part):
    raw = (_raw_meta(part).get("raw") or {})
    if isinstance(raw, dict) and raw.get("qty") not in _EMPTY:
        return _num(raw.get("qty"))
    return None


def _qty_missing(part):
    """只有空数量/待确认才允许补；已有明确数量（含图纸 1 件）不覆盖。"""
    if part.get("qty_pending") or part.get("qty_unmarked"):
        return True
    if _raw_qty(part) is not None:
        return False
    raw = (_raw_meta(part).get("raw") or {})
    if isinstance(raw, dict) and "qty" in raw and raw.get("qty") not in _EMPTY:
        return False
    q = _num(part.get("qty"))
    return q is None or q <= 1


def block_counts(prepared, limit=500):
    """按块名聚合 INSERT 次数；等价于 CAD SelectSimilar 选同名块。"""
    try:
        from backend.cad_ai import summarize_blocks
        return {b["block_name"]: int(b["count"])
                for b in (summarize_blocks(prepared.get("blocks"), limit=limit) or [])
                if b.get("block_name") and int(b.get("count") or 0) > 0}
    except Exception:                                        # noqa: BLE001
        counts = Counter()
        for b in (prepared.get("blocks") or []):
            nm = str((b or {}).get("block_name") or "").strip()
            if nm and not nm.startswith("*"):
                counts[nm] += 1
        return dict(counts)


def _block_match(part, counts):
    """唯一块名匹配；多候选不猜。"""
    explicit = str(part.get("block_name") or "").strip()
    if explicit and explicit in counts:
        return explicit, counts[explicit]
    key = _clean(part.get("name"))
    if not key:
        return None, 0
    exact = [nm for nm in counts if _clean(nm) == key]
    if exact:
        return exact[0], counts[exact[0]]
    near = [nm for nm in counts
            if len(key) >= 4 and (_clean(nm).find(key) >= 0 or key.find(_clean(nm)) >= 0)]
    if len(near) == 1:
        return near[0], counts[near[0]]
    return None, 0


def _doc_text(parts):
    chunks = []
    for p in parts or []:
        for k in ("name", "part_no", "spec", "remark", "spec_note"):
            if p.get(k):
                chunks.append(str(p.get(k)))
    return "\n".join(chunks)


def _symmetry_qty(part, doc_text):
    """图纸只标一处、但文字明确写左右/2-M → 左右各 1。"""
    name = "%s %s" % (part.get("name") or "", part.get("part_no") or "")
    if not any(k in name for k in ("连接铁片", "预埋件", "预埋五金")):
        return None
    if _SYMMETRY.search(doc_text) or _TWO_PREFIX.search(doc_text):
        return 2
    return None


def _contour_signature(c):
    if not isinstance(c, dict) or c.get("kind") != "closed":
        return None
    w, h = _num(c.get("width")), _num(c.get("height"))
    if not w or not h or w < 5 or h < 5:
        return None
    if str(c.get("line_role") or "") not in ("", "visible_outline"):
        return None
    return (round(min(w, h), 1), round(max(w, h), 1))


def _view_index(c, views):
    """轮廓质心落在哪个视图框；找不到返回 None（不按最近框硬塞）。"""
    centroid = c.get("centroid") or []
    if len(centroid) < 2 or not views:
        return None
    x, y = _num(centroid[0]), _num(centroid[1])
    for i, v in enumerate(views):
        bb = v.get("bbox") or []
        if len(bb) >= 4 and bb[0] <= x <= bb[2] and bb[1] <= y <= bb[3]:
            return i
    return None


def contour_counts(prepared):
    """同视图同形轮廓计数：{signature: (max_count, view_idx)}。

    三视图的同一块板会在多个视图出现 —— 取**单视图最大**而不是总和，
    避免正视/侧视/俯视把 1 块板算成 3 块。
    """
    views = prepared.get("views") or []
    by_sig = defaultdict(Counter)
    for c in (prepared.get("contours") or []):
        sig = _contour_signature(c)
        if not sig:
            continue
        vi = _view_index(c, views)
        if vi is None:
            continue
        by_sig[sig][vi] += 1
    out = {}
    for sig, per_view in by_sig.items():
        vi, n = max(per_view.items(), key=lambda kv: kv[1])
        if n >= 2:
            out[sig] = (n, vi)
    return out


def _part_face_dims(part):
    nums = []
    for k in ("outline_mm", "size", "net_l", "net_w", "net_h"):
        v = part.get(k)
        if isinstance(v, dict):
            nums += [_num(v.get(x)) for x in ("L", "W", "H", "l", "w", "h")]
        elif isinstance(v, (list, tuple)):
            nums += [_num(x) for x in v]
        elif v:
            nums.append(_num(v))
    for src in (part.get("spec"), part.get("spec_translated")):
        nums += [_num(x) for x in re.findall(r"\d+(?:\.\d+)?", str(src or ""))]
    nums = [n for n in nums if n and n >= 5]
    if len(nums) < 2:
        return None
    nums = sorted(nums, reverse=True)
    # 板件三值 [长,宽,厚]：取两个大边作为面内尺寸，厚度不参与同形匹配。
    return (round(nums[1], 1), round(nums[0], 1))


def _match_contour(part, cc):
    face = _part_face_dims(part)
    if not face:
        return None, 0
    hits = []
    for sig, (n, vi) in cc.items():
        a, b = face
        if (abs(sig[0] - min(a, b)) <= max(1.0, min(a, b) * 0.02)
                and abs(sig[1] - max(a, b)) <= max(1.0, max(a, b) * 0.02)):
            hits.append((sig, n, vi))
    if len(hits) != 1:
        return None, 0
    sig, n, vi = hits[0]
    return sig, n


def apply_select_similar(parts, prepared, log=None):
    """给缺数量的 BOM 行补 CAD SelectSimilar 数量；返回同一列表（原地改）。"""
    log = log if isinstance(log, list) else []
    counts = block_counts(prepared)
    cc = contour_counts(prepared)
    doc = _doc_text(parts)
    changed = []

    for p in (parts or []):
        if not isinstance(p, dict) or not _qty_missing(p):
            continue
        nm = str(p.get("name") or "")
        bn, n = _block_match(p, counts)
        basis = ""
        evidence = ""
        if bn and n >= 2:
            basis, evidence = "insert_count", "CAD SelectSimilar：同名块「%s」×%d" % (bn, n)
        else:
            sym = _symmetry_qty(p, doc)
            if sym:
                n, basis = sym, "paired_inference"
                evidence = "图纸只标一处，原文写左右/2-M → 左右各 1"
            elif any(k in nm for k in ("板", "门", "背", "层")):
                sig, cn = _match_contour(p, cc)
                if sig and cn >= 2:
                    n, basis = cn, "contour_similar"
                    evidence = "CAD SelectSimilar：同视图同形轮廓 %g×%g ×%d" % (sig[0], sig[1], cn)
        if not n or n < 2:
            continue
        p["qty"] = float(n)
        p["usage"] = float(n)
        p["qty_pending"] = False
        p["qty_unmarked"] = False
        p["need_review"] = True
        # 同步清掉 extra_json 里的旧“数量待确认”信号，避免页面一边显示 qty=2
        # 一边仍报“数量缺失”（历史行会保留原始 extra_json）。
        extra = p.get("extra_json") if isinstance(p.get("extra_json"), dict) else {}
        extra["qty_pending"] = False
        extra["qty_unmarked"] = False
        p["extra_json"] = extra
        # 旧 review_reasons 里的“数量缺失/待确认”来自补数量之前，替换为本次依据；
        # 规格/材质等其它复核原因保留。
        reasons = [r for r in (p.get("review_reasons") or []) if "数量" not in str(r)]
        reason = {
            "insert_count": "数量按 CAD 同名块引用次数推断为 %g，需确认不是多视图重复",
            "contour_similar": "数量按 CAD 同视图同形轮廓推断为 %g，需复核三视图去重",
            "paired_inference": "数量按图纸左右/2-M 对称推断为 %g，需核对实物",
        }.get(basis, "数量按 CAD 同类对象推断为 %g，需复核")
        reasons.append(reason % n)
        p["review_reasons"] = list(dict.fromkeys(reasons))
        p["quantity_basis"] = basis
        _cad = _cad_meta(p)
        _cad["quantity_basis"] = basis
        _cad["select_similar"] = {"count": n, "basis": basis, "evidence": evidence}
        changed.append("%s×%g(%s)" % (nm[:14] or "?", n, basis))

    if changed and isinstance(log, list):
        log.append("[cad·SelectSimilar] %d 行补数量：%s"
                   % (len(changed), "、".join(changed[:10])))
    return parts
