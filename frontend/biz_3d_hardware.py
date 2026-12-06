# -*- coding: utf-8 -*-
"""三维结果的五金清单（名称 + 数量）。

背景（2026-11-02 用户实报「我的五金也需要出来」「我的五金数量也需要出来」）：
  语义链路装配时把五金按「1 件 = 1 处示意几何」摆，模型漏读的紧固件（如基座固定销）
  在三维清单里完全看不到；数量又只存在于 BOM 页。本模块把两路合并成一份清单：
    ① 语义识读：VLM 原始部件里 category=五金 / role=连接件的行（尺寸缺失也照样列）；
    ② 图纸规则：结构图的配件/紧固件行（pdf_bom_build 的确定性算量，如每个基座 2 根销）；
  数量以图纸规则为准（②优先①），几何不按数量重复生成 —— 清单如实写数量与已建模处数。

设计约束：纯标准库、无副作用、任何异常由调用方兜底；不导入任何重模块。
"""
import re
import unicodedata

# 五金/连接件的名称词（用于模型没标 category 时兜底；category=五金 优先）
_HW_WORDS = (
    "五金", "连接件", "紧固件", "螺栓", "螺母", "螺丝", "螺钉", "垫圈", "弹垫",
    "销", "锚", "膨胀", "自攻", "铆钉", "卡箍", "卡扣", "角码",
    "屋脊角", "基座", "铰链", "合页", "滑轨", "拉手", "门吸", "气撑", "吊码",
    "地脚", "脚垫", "脚钉", "层板托", "衣通", "拉直器", "滑轮", "三合一",
)
_HW_RE = re.compile("|".join(_HW_WORDS))
# 结构主材（即使名字里带「销/角」也不能算五金）
_STRUCT_RE = re.compile(r"(承重柱|斜梁|侧柱|方管|檩|十字撑|悬挂管|钢缆)")
# 外购材料/软装（不是五金，别把玻璃/灯带混进五金清单）
_NON_HW_RE = re.compile(r"(玻璃|石材|岩板|灯带|灯条|LED|软包|海绵|皮革|油漆|胶水)")
_BOLT_RE = re.compile(r"m(\d+(?:\.\d+)?)\s*[x×*]\s*(\d+(?:\.\d+)?)", re.I)
_PAREN_RE = re.compile(r"[（(][^）)]*[）)]")
_WS_RE = re.compile(r"[\s\-_·•,，。、/\\()（）\[\]【】:：]+")

# 同一件东西的常见叫法收敛到同一键（「地脚固定销」=「基座固定销」=「Pin for base plate」）
_CANON = {
    "固定销": "基座固定销",
    "屋脊角": "屋脊角",
    "边墙基座": "边墙基座",
    "山墙基座": "山墙基座",
}


def _norm(text):
    s = unicodedata.normalize("NFKC", str(text or "")).lower()
    return _WS_RE.sub("", s)


def _base_name(name):
    """去掉括号里的补充说明：「屋脊角（脊连接件）」与「屋脊角」算同一件。"""
    return _norm(_PAREN_RE.sub("", str(name or "")))


def _key(name, spec=""):
    """清单合并键：销/屋脊角/基座按规范名，螺栓按规格（M20X160），其它按去括号名称。

    先认件名再认规格：固定销的规格也常写成 M20×140，若先匹配螺栓就会
    把它拆成一行「螺栓」，跟图纸规则算出的 28 根销合不上。
    """
    raw = _norm(name)
    if "固定销" in raw or "地脚销" in raw or "基座销" in raw:
        return "固定销"
    if "屋脊角" in raw or ("脊" in raw and ("连接" in raw or "角" in raw)) \
            or ("ridge" in raw and "connector" in raw):
        return "屋脊角"
    if "基座" in raw:
        if "边墙" in raw or "wall" in raw:
            return "边墙基座"
        if "山墙" in raw or "gable" in raw:
            return "山墙基座"
    m = _BOLT_RE.search(raw + " " + _norm(spec))
    if m:
        return "bolt:M%sX%s" % (m.group(1), m.group(2))
    return _base_name(name) or raw


def _display_name(key, name):
    return _CANON.get(key) or (str(name or "").strip() or "五金")


def _qty(value):
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError):
        return 0


def is_hardware_part(part):
    """VLM 部件是否是五金：先看模型显式类别/角色，再看名称词。"""
    name = str(part.get("name") or "")
    if not name:
        return False
    cat = str(part.get("category") or "").strip()
    role = str(part.get("role") or "").strip()
    if cat == "五金" or "五金" in role or "连接件" in role or "紧固件" in role:
        return True
    if _STRUCT_RE.search(name) or _NON_HW_RE.search(name):
        return False
    return bool(_HW_RE.search(name))


def is_bom_hardware(row):
    """BOM 行是否是五金：配件/紧固件，排除结构主材与外购材料。"""
    name = str(row.get("name") or "")
    if not name or _STRUCT_RE.search(name) or _NON_HW_RE.search(name):
        return False
    cat = str(row.get("category") or "").strip()
    if cat in ("五金", "紧固件"):
        return True
    return bool(_HW_RE.search(name))


def _merge_source(cur, new):
    a = [x.strip() for x in str(cur or "").split(" + ") if x.strip()]
    b = [x.strip() for x in str(new or "").split(" + ") if x.strip()]
    for x in b:
        if x not in a:
            a.append(x)
    return " + ".join(a)


def collect(raw_parts, bom_rows=None, placed_parts=None):
    """合并出五金清单。

    返回 [{name, spec, material, qty, unit, source, basis, placed, in_model}]；
    数量口径：图纸规则的确定性算量优先于语义识读；同一条目取最大（防重复行灌水）。
    placed_parts 用于统计「已建模几处」，并在「1 处几何代表多件」时回写 hw_qty。
    """
    rows, order = {}, []

    def _touch(name, spec, material, qty, unit, source, basis="", det=False):
        key = _key(name, spec)
        if not key:
            return None
        r = rows.get(key)
        if r is None:
            r = rows[key] = {
                "name": _display_name(key, name),
                "spec": str(spec or "").strip(),
                "material": str(material or "").strip(),
                "qty": 0, "unit": str(unit or "件").strip() or "件",
                "source": source, "basis": str(basis or "").strip(),
                "placed": 0, "in_model": False,
            }
            order.append(key)
        else:
            if spec and not r["spec"]:
                r["spec"] = str(spec).strip()
            if material and not r["material"]:
                r["material"] = str(material).strip()
            r["source"] = _merge_source(r["source"], source)
        q = _qty(qty)
        if q:
            if det:
                # 图纸规则是确定性口径：单位与数量都单独记，最终覆盖语义识读数
                if str(unit or "").strip():
                    r["unit"] = str(unit).strip()
                r["_det"] = _qty(r.get("_det")) + q
            else:
                r["qty"] = max(r["qty"], q)
        if basis and str(basis) not in r["basis"]:
            r["basis"] = (r["basis"] + "；" + str(basis)) if r["basis"] else str(basis)
        return r

    # ① 语义识读：尺寸缺失（模型没给 size）的五金也要进清单
    for p in raw_parts or []:
        if not is_hardware_part(p):
            continue
        _touch(p.get("name"), p.get("spec"), p.get("material"),
               max(1, _qty(p.get("qty")) or 1), p.get("unit") or "件",
               "语义识读")

    # ② 图纸规则：配件/紧固件行（数量多为结构推算，确定性口径）
    for row in bom_rows or []:
        if not is_bom_hardware(row):
            continue
        basis = str(row.get("detail") or row.get("remark") or "").strip()
        det = bool(row.get("_qty_basis")) or not bool(row.get("qty_pending", True))
        _touch(row.get("name"), row.get("spec"), row.get("material"),
               max(1, _qty(row.get("qty")) or 1), row.get("unit") or "件",
               "图纸规则推算" if det else "图纸清单", basis, det=det)

    if not order:
        return []

    # 已建模处数：按部件名/规格匹配（同一件摆了几处）
    placed = placed_parts or []
    per_key = {}
    for p in placed:
        k = _key(p.get("name"), p.get("spec"))
        if k in rows:
            per_key[k] = per_key.get(k, 0) + 1
    for k in order:
        r = rows[k]
        if r.get("_det"):
            r["qty"] = r.pop("_det")
        else:
            r.pop("_det", None)
        r["placed"] = per_key.get(k, 0)
        r["in_model"] = r["placed"] > 0
    # 「1 处几何代表多件」（如一组螺栓只画一根）：把清单数量挂到预览行上
    if per_key:
        for p in placed:
            k = _key(p.get("name"), p.get("spec"))
            r = rows.get(k)
            if r and r["placed"] <= 1 and r["qty"] > 1:
                p["hw_qty"] = r["qty"]
                p["hw_unit"] = r["unit"]
    return [rows[k] for k in order]


def merge(*lists):
    """两条链路的五金清单取并集（数量取大，规格/材质/依据取更全的一条）。"""
    rows, order = {}, []
    for lst in lists:
        for r in lst or []:
            if not isinstance(r, dict):
                continue
            key = _key(r.get("name"), r.get("spec"))
            if not key:
                continue
            cur = rows.get(key)
            if cur is None:
                rows[key] = dict(r)
                order.append(key)
                continue
            for f in ("qty", "placed"):
                cur[f] = max(_qty(cur.get(f)), _qty(r.get(f)))
            cur["in_model"] = bool(cur.get("placed"))
            for f in ("spec", "material", "unit"):
                if r.get(f) and not cur.get(f):
                    cur[f] = r[f]
            cur["source"] = _merge_source(cur.get("source"), r.get("source"))
            if len(str(r.get("basis") or "")) > len(str(cur.get("basis") or "")):
                cur["basis"] = r["basis"]
    return [rows[k] for k in order]


def total_qty(rows):
    return sum(_qty(r.get("qty")) for r in rows or [])
