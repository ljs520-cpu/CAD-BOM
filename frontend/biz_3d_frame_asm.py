# -*- coding: utf-8 -*-
"""结构图（门式钢架 / 篷房）确定性装配桥：BOM 行 + 图面标注 → 三维重建那一份摆位。

为什么要有这个模块（2026-11-03，用户实报「产生示意图和三维重建不一样」）：
  三维重建读图后按图纸规则落柱/基座/坡屋顶；「装配示意图」另有一套按家具板件推的
  布局（腿 / 横档 / 面板 / 柜体骨架）。同一份 25 米框架图，两边长得不像。
  摆位逻辑不该写两遍 —— 这里把 BOM 行翻译成装配器认识的部件描述，直接调用同一个
  `assemble_vlm_model(export=False)`，示意图与三维重建从此共用一份落点口径。

只用确定性来源（①属性 → ②几何/规则），不让模型猜（③视觉只作缺件兜底）：
  · 外形（总长 / 总宽 / 脊高 / 檐口高 / 开间 / 榀数）取自图面尺寸标注；
  · 截面取自图面剖面表（BOM 行 spec，如 `120×250×4` = 截面宽×截面高×壁厚）；
  · 数量取自 BOM 行（已由 `pdf_bom_build._qty_plan` 按榀数推算）；
  · 长度按几何关系推：柱高 = 檐口、山墙侧柱 = 脊高−檐口、
    斜梁 = √((总宽/2)² + 升水²)、檩条 / 檐口梁 = 总长、悬挂管 = 总宽。
  图面**没标尺寸**的配件（屋脊角 / 基座 / 十字撑 / 悬挂管）按制图惯例给一个示意截面，
  件件标 `inferred=True` 并在 notes 里写明「尺寸待核」，数量仍按图纸。

判据不足（不是框架图族 / 图面尺寸不合理）→ 返回 None，调用方保持原布局。
"""
import math
import os
import re
import sys

# 2026-11-03：spec_geom 收口后，本文件依赖 common.spec_geom.parse（全项目唯一口径）
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common.spec_geom import parse as _parse_spec          # noqa: E402
from common.num_parse import to_float                       # noqa: E402

# 主材族：名称关键词 → (role, 长度口径, 底部标高口径, 类别)
# 长度口径 / 标高口径见 _LEN_OF、_Z_OF（都是图面标注推出来的确定量）
_FAMILY = (
    (("承重柱", "边柱", "side leg", "upright support"), "立柱", "eave", "z_ground", "框架"),
    (("侧柱", "山墙柱", "gable upright", "gable jamb"), "立柱", "rise", "z_eave", "框架"),
    (("斜梁", "屋面梁", "roof beam"), "梁", "slope", "z_eave", "框架"),
    (("屋檐方管", "檐口方管", "eave purlin"), "檩条", "span", "z_eave", "框架"),
    (("屋面方管", "檩条", "roof purlin"), "檩条", "span", "z_mid", "框架"),
    (("十字撑", "柱间支撑", "cross bar"), "斜撑", "brace", "z_ground", "框架"),
    # 屋面交叉支撑：屋面平面内的另一族 X 撑（用户红框标注），不是柱间 X 撑。
    # 摆位标高按屋面檩条高度（z_mid），长度取开间方向的斜杆示意值。
    (("屋面交叉支撑", "屋面X撑", "屋面交叉拉杆", "roof cross brace"), "屋面斜撑", "brace", "z_mid", "框架"),
    # 柱顶支撑管：图面红框指认、图注只有 cross bar assemble 节点，没有独立成品名。
    # 沿长边墙每开间 1 根、横跨相邻两榀柱顶（长度取开间 bay，不是通长 span）。
    (("柱顶支撑管", "支撑钢管", "支撑管", "support tube"), "支撑杆", "bayspan", "z_eave", "框架"),
    (("悬挂管", "hanging tube"), "其他", "depth", "z_eave", "框架"),
    (("屋脊角", "脊连接", "ridge connector"), "连接件", "section", "z_ridge", "五金"),
    (("边墙基座", "base plate", "baseplate"), "连接件", "plate", "z_ground", "五金"),
    (("山墙基座", "gable base"), "连接件", "plate", "z_ground", "五金"),
)

# 图面没标截面的配件才用这几个示意值（全部标 inferred，notes 里写明待核）
_PLATE_PROJ = 40.0        # 基座板每边外扩
_PLATE_T = 10.0           # 基座板厚
_RIDGE_H = 300.0          # 屋脊角示意高度

_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_THREAD_RE = re.compile(r"^\s*M\s*\d", re.I)          # M20X140 这类螺纹，不是方管截面
_STRUCT_HINT = re.compile(r"(檩|斜梁|屋面方管|屋檐方管|檐口|屋脊|ridge|purlin|truss)", re.I)


def _num(v, d=0.0):
    """严格转 float，失败回 d（★2026-11-11 收口到 common/num_parse.to_float）。"""
    return to_float(v, d)


def _int(v, d=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return d


def _is_thread(spec):
    """`M20X140` 这类螺纹写法：两个数字是「直径×长度」，当截面用会把主材画成细杆。"""
    return bool(_THREAD_RE.match(str(spec or "").strip()))


def section_of(spec):
    """剖面表规格 → 截面 (宽, 高, 壁厚)。`120×250×4` / `100*80*3` / `60×60` 都认。

    只认「两个截面 + 可选壁厚」这种方管写法；认不出返回 None（该件不硬编尺寸）。
    螺纹规格（M20×140）原样返回两个数字，由调用方用 `_is_thread` 挡掉。

    ★ 2026-11-03 口径收敛：委托 `common.spec_geom.parse`（唯一实现）+ 两处 fallback。
    ① spec_geom 要求显式 t 标记才算壁厚，但剖面表常写 `×4` 不带 t → thick=None 时
      dims[2] 当壁厚（旧版行为）。
    ② spec_geom 会把 M20（数字+短字母）当牌号丢，但 `_is_thread` 需要看到 20 →
      解析结果 dims<2 时用 `_NUM_RE.findall` 抽所有数字兜底。
    """
    try:
        g = _parse_spec(spec or "")
    except Exception:                                      # noqa: BLE001
        g = {}
    dims = g.get("dims") or []
    thick = g.get("thick")
    # fallback ②：M20×140 这类螺纹规格被 spec_geom 当牌号丢 → 直接抽所有数字
    if len(dims) < 2:
        try:
            raw_ns = [float(x) for x in _NUM_RE.findall(str(spec or ""))]
            raw_ns = [x for x in raw_ns if x > 0]
            if len(raw_ns) >= 2:
                dims = raw_ns
                thick = thick if thick is not None else None
        except Exception:                                  # noqa: BLE001
            pass
    if len(dims) >= 2:
        w, h = dims[0], dims[1]
        # fallback ①：无显式 t 标记且有第 3 个数字 → 当壁厚（剖面表制图习惯）
        if thick is None and len(dims) >= 3:
            thick = dims[2]
        t = thick if thick is not None else 0.0
        return float(w), float(h), float(t)
    if len(dims) == 1:
        return float(dims[0]), 0.0, (float(thick) if thick is not None else 0.0)
    return None


def envelope_of(dims):
    """图面尺寸标注 → 装配用外形。过合理性闸门，判不准返回 None。"""
    d = dims or {}
    W = _num(d.get("total_length"))
    D = _num(d.get("width"))
    H = _num(d.get("ridge_height")) or _num(d.get("eave_height"))
    eave = _num(d.get("eave_height"))
    if not (1000.0 <= W <= 200000.0 and 300.0 <= D <= 100000.0
            and 300.0 <= H <= 50000.0 and W >= D):
        return None
    if not (0.05 * H <= eave <= 0.95 * H):
        eave = 0.0
    rise = max(0.0, H - eave)
    bay = _num(d.get("bay")) or (W / max(_int(d.get("bay_count"), 0) or 1, 1))
    frames = _int(d.get("frame_count"))
    if frames < 3 and bay > 0:
        frames = int(round(W / bay)) + 1
    return {"W": W, "D": D, "H": H, "eave": eave or 0.0, "rise": rise,
            "slope": math.hypot(D / 2.0, rise),
            "bay": bay, "frames": frames, "bays": max(frames - 1, 0),
            "brace": math.hypot(bay / 2.0, eave or rise)}


def _family(name):
    low = str(name or "").lower()
    for keys, role, lenkey, zkey, cat in _FAMILY:
        if any(k.lower() in low for k in keys):
            return role, lenkey, zkey, cat
    return None


def is_frame_rows(rows):
    """BOM 行像不像一张门式钢架 / 篷房总装图（有柱 + 有屋面系构件）。

    家具图也有「立柱」，但没有檩条/斜梁/屋脊这类屋面专属件 —— 靠这个区分，
    判不准就返回 False（示意图继续走它原来的家具布局）。
    """
    names = [str(r.get("name") or "") for r in (rows or [])]
    if not names:
        return False
    has_col = any(("柱" in n and "撑" not in n) for n in names)
    has_roof = any(_STRUCT_HINT.search(n) for n in names)
    return bool(has_col and has_roof)


def _z_of(zkey, env):
    return {"z_ground": 0.0, "z_eave": env["eave"], "z_mid": (env["eave"] + env["H"]) / 2.0,
            "z_ridge": env["H"]}.get(zkey, 0.0)


def _len_of(lenkey, env, sect):
    """长度口径：主材全是图面标注推出来的确定量；配件按几何关系推。"""
    if lenkey == "eave":
        return env["eave"] or env["H"]
    if lenkey == "rise":
        return env["rise"] or (env["H"] - env["eave"]) or env["H"]
    if lenkey == "slope":
        return env["slope"]
    if lenkey == "span":
        return env["W"]
    if lenkey == "bayspan":
        return env["bay"]
    if lenkey == "depth":
        return env["D"]
    if lenkey == "brace":
        return env["brace"]
    if lenkey == "section":
        return max(sect[0], sect[1]) if sect else 0.0
    if lenkey == "plate":
        return 0.0
    return 0.0


def _family_section(name, env, rows_by_name):
    """该族的截面：优先图面剖面表；配件没标 → 借同图最小**结构件**截面示意（标 inferred）。

    donor 只认结构件族自己的规格：螺丝行（M20X140）也在 rows_by_name 里，
    `20×140` 面积比 60×60 还小，以前会被当成「最小方管」借给悬挂管，渲染出 20×20 的细杆。
    """
    for r in rows_by_name.get(str(name), []):
        s = section_of(r.get("spec"))
        if s:
            return s[0], s[1], False
    tubes = [section_of(r.get("spec")) for rr in rows_by_name.values() for r in rr
             if _family(r.get("name")) and section_of(r.get("spec"))
             and not _is_thread(r.get("spec"))]
    if not tubes:
        return 0.0, 0.0, True
    t = min(tubes, key=lambda s: s[0] * s[1])
    return t[0], t[1], True


def refs_from_pdf(pdf_path):
    """图纸 → (frame_ref, purlin_ref)：与三维重建语义链路**同一份**代码算出的榀位/檩条参考。

    失败或判不准返回两个空 dict（装配层自然退回「不钉榀位」的原摆法）。
    """
    try:
        from frontend.biz_3d_draw_facts import analyze, structure_ref
        f = analyze(pdf_path) or {}
        fr = (structure_ref(f) or {}) if f.get("structural") else {}
        pf = (f.get("page_facts") or [{}])[0] if f else {}
        pr = dict(pf.get("purlins") or {})
        return fr, pr
    except Exception:                                          # noqa: BLE001
        return {}, {}


def dims_from_pdf(pdf_path):
    """图纸 → 图面尺寸标注（总长/总宽/脊高/檐口高/开间…）。取不到返回 {}。

    与三维语义链路的 `_envelope_from_pdf_facts` 同一个来源（backend.pdf_vector_facts），
    所以「示意图的外形」和「三维的外形」天然一致 —— 不再各读各的。
    OCR/矢量任一环节失败都只回 {}，由调用方退回自己的既有布局。
    """
    try:
        from backend.pdf_vector_facts import extract_facts
        return dict((extract_facts(str(pdf_path)) or {}).get("dimensions") or {})
    except Exception:                                          # noqa: BLE001
        return {}


def build_from_drawing(rows, pdf_path, explode=False):
    """BOM 行 + 源图 → 与三维重建同一份装配的示意图布局。判不准返回 None。

    「示意图 / 三维 / 结构图解析」三个入口都从这里拿同一组确定量：
    外形取自图面尺寸标注，榀位与檩条根数取自矢量统计，数量取自 BOM 行。
    """
    dims = dims_from_pdf(pdf_path)
    if not dims:
        return None
    frame_ref, purlin_ref = refs_from_pdf(pdf_path)
    return build_layout(rows, dims, frame_ref=frame_ref, purlin_ref=purlin_ref,
                        explode=explode)


def rows_to_data(rows, dims, frame_ref=None, purlin_ref=None):
    """BOM 行 + 图面标注 → `assemble_vlm_model` 的入参 data。判不准返回 None。"""
    env = envelope_of(dims)
    if not env or not is_frame_rows(rows):
        return None
    by_name = {}
    for r in rows or []:
        nm = str(r.get("name") or "").strip()
        if nm:
            by_name.setdefault(nm, []).append(r)

    parts, inferred, seen = [], [], set()
    for nm, rows_ in by_name.items():
        fam = _family(nm)
        if not fam:
            continue
        role, lenkey, zkey, cat = fam
        if nm in seen:
            continue
        seen.add(nm)
        qty = sum(max(1, _int(r.get("qty"), 1)) for r in rows_)
        sw, sh, guess = _family_section(nm, env, by_name)
        if not (sw and sh):
            continue
        if lenkey == "plate":
            w, d, h = sw + 2 * _PLATE_PROJ, sh + 2 * _PLATE_PROJ, _PLATE_T
            guess = True
        else:
            w, d = sw, sh
            h = _len_of(lenkey, env, (sw, sh)) or (sw if lenkey == "section" else 0.0)
            if lenkey == "section":
                h = _RIDGE_H
                guess = True
        if not h:
            continue
        p = {"name": nm, "category": cat, "role": role,
             "size": [round(w, 1), round(d, 1), round(h, 1)],
             "qty": qty, "z0": round(_z_of(zkey, env), 1),
             "spec": str(rows_[0].get("spec") or "").strip(),
             "material": str(rows_[0].get("material") or "").strip()}
        if guess:
            p["inferred"] = True
            inferred.append(nm)
        parts.append(p)

    # 基座固定销这类「只有数量」的紧固件也进五金清单（靠 bom_rows 走同一条确定性口径）
    data = {"envelope": {"W": env["W"], "D": env["D"], "H": env["H"]},
            "structure": True, "parts": parts, "bom_rows": list(rows or []),
            "object_type": "框架", "use": "结构图"}
    # ★ 2026-11-03：檐口高 / 开间数是图面标注里的确定量，直接放进 envelope ——
    #   装配层（`_struct_eave_z`）优先采用它，不再从模型读数反推。
    #   以前这里只给 W/D/H，坡屋顶能不能立起来全看模型报的柱顶对不对（实测会翻车）。
    if env.get("eave"):
        data["envelope"]["eave_height"] = env["eave"]
    if env.get("bays"):
        data["envelope"]["bay_count"] = env["bays"]
    if frame_ref:
        data["frame_ref"] = dict(frame_ref)
    if purlin_ref:
        data["purlin_ref"] = dict(purlin_ref)
    if inferred:
        data.setdefault("_notes", []).append(
            "示意尺寸（图面未标，按同图最小方管截面/制图惯例借用，数量按图纸）：%s"
            % "、".join(sorted(set(inferred))))
    return data if parts else None


def _box(p, idx):
    """装配结果部件 → 示意图 boxes（字段与 _box_of 同构，prism 直接带过去）。"""
    size = [float(v) for v in p["size"]]
    # 图例第二行要有规格可看：装配结果不带 BOM 原串时回写建模尺寸。斜构件的包围盒
    # 是「120×5620×4146」这种看不出坡长的数，改用装配器自己算的 dim_text（截面+斜长）。
    spec = str(p.get("spec") or "").strip()
    if not spec:
        dt = str(p.get("dim_text") or "").strip()
        spec = dt or "×".join("%g" % round(v, 1) for v in size)
    b = {"id": "F%03d" % (idx + 1), "name": p.get("name") or "构件",
         "spec": spec, "material": p.get("material") or "",
         "group": p.get("group") or ("五金" if p.get("category") == "五金" else "框架"),
         "color": p.get("color") or "#9AA0A6", "qty": 1,
         "size": size,
         "pos": [float(v) for v in p["pos"]],
         "depth": 0, "ai": bool(p.get("inferred")), "product": "",
         "product_name": ""}
    if p.get("inferred"):
        # 图纸没标这一行、按榀数/族规则补出来的件：标「按图」而不是「AI补」，
        # 这条链路一次模型都没调，别让读图的人以为是猜的。
        b["ai_src"] = "draw"
    if p.get("dim_text"):
        b["dim_text"] = p["dim_text"]
    if isinstance(p.get("prism"), dict):
        b["prism"] = p["prism"]
    return b


def build_layout(rows, dims, frame_ref=None, purlin_ref=None, explode=False,
                 pdf_path=None):
    """走三维重建同一份装配，回示意图能直接用的 {"boxes","spec","products","hardware","notes"}。

    `pdf_path` 给了就用它现算榀位/檩条参考（与三维重建同一算法），不必先跑三维。
    任何一步不成立 → None（调用方回退自己的既有布局）。
    """
    if pdf_path and not (frame_ref or purlin_ref):
        frame_ref, purlin_ref = refs_from_pdf(pdf_path)
    data = rows_to_data(rows, dims, frame_ref=frame_ref, purlin_ref=purlin_ref)
    if not data:
        return None
    from frontend.biz_3d_vlm_extract import assemble_vlm_model
    r = assemble_vlm_model(data, key="frame_asm", export=False)
    if not (r and r.get("ok") and r.get("parts")):
        return None
    boxes = [_box(p, i) for i, p in enumerate(r["parts"])]
    if explode:
        for b in boxes:
            b["pos"][0] *= 1.08
            b["pos"][1] *= 1.08
            b["pos"][2] *= 1.12
    spec = {"W": round(r["spec"]["W"], 1), "D": round(r["spec"]["D"], 1),
            "H": round(r["spec"]["H"], 1)}
    notes = list(data.get("_notes") or []) + list(r.get("notes") or [])
    return {"boxes": boxes, "spec": spec, "products": [{"name": "整体框架",
                                                       "parts": len(boxes),
                                                       "spec": spec}],
            "hardware": r.get("hardware") or [], "notes": notes,
            "roof": r.get("roof") or {}, "frame": r.get("frame") or {},
            "source": "图纸规则 + 三维重建同一装配（export=False）"}
