# -*- coding: utf-8 -*-
"""无明细栏结构图：技能专家驱动的 AI 拆解（2026-10-22）。

用户口径
--------
图纸里没有明细栏、只画了结构时，AI 必须能判断并提取 **名称 / 规格 / 数量 / 工序**，
数据要准，并且让项目里已有的技能（部件图精拆 + 品类专家）真正发挥作用。

两步走（专家思维 → 算法优化）
---------------------------
1) **专家思维拆数据**：提示词不是一份万能模板，而是
   · 基础策略：技能库 `parse_part_detail`（部件图精拆）的领域规则；
   · 品类/件级专家：`biz_skill_dispatch` 先给待补的行分桶（板件/金属/玻璃/五金…），
     再按实际命中的品类只装配相关专家规则（没有玻璃件就不写玻璃规则）。
2) **算法优化技能操作**：
   · 缺口优先：按「缺哪些字段」给图框打分，预算内先问信息量最大的；
   · 证据门控：evidence 为空不采纳；规格必须含数字；数量 1~99 整数；
     单位/工序走白名单；外购件一律不许编工序；
   · 只填空值：①②（属性块/标题栏/几何规则）已定的值绝不覆盖，冲突只记日志；
   · 按桶机检：复用技能 checks（`validate_buckets`）逐桶复核；
   · 定点修复：只把 error 级问题回喂一轮，且只允许改「③ 自己填的值」。

三条红线
--------
· 不造数：图面读不到就留空；名称必须能在图框文字里找到原文。
· 不覆盖：只补空字段；修复轮也只改 `_*_src == "vlm"` 的字段。
· 不阻塞：所有入口都可被调用方 try/except 包住，异常不影响确定性结果。
"""

import contextvars
import json
import re

from backend.cad_frame_parts import _norm

# ★ 2026-10-22（用户口径）：专家×技能页选中的技能必须在 CAD 模式真正生效。
#   CAD 不走「一条 VLM 提示词整体覆盖」，所以不能在 fit_mode 里塞技能；
#   改用 ContextVar 把选择带到解析 worker 线程（及其中子线程），
#   由本模块按「策略 / 品类」装配，选择不串任务、不改任何调用签名。
_ACTIVE_SKILLS = contextvars.ContextVar("cad_active_skills", default=())
_BASE_STRATEGY = "parse_part_detail"      # 未选策略时的兜底（部件图精拆）
# 三维侧的「三视图 AI 副驾驶校对」：口径就是「矢量实测尺寸不动、只补语义」，
# 与 CAD 的 ①② 不覆盖原则同源。2026-10-22 用户口径：装配三段（策略/副驾驶/品类）
# 每次解析都必须触发 → 未显式选择时也补上。
_BASE_COPILOT = "m3d_ai_copilot"
# 品类专家兜底板式口径：分类器与用户选择都没信号时，至少按最通用的板式口径拆
# （本项目主行业；比「没有品类专家」更接近用户口径「一定要触发」）。
_BASE_CATEGORY = "板式家居"
_EXTRA_APPLIES = ("model3d",)

# 用量单位白名单（与技能 checks 的单位口径同源，略宽：含 m²/kg/吨 这类计价单位）
_UNIT_OK = {
    "个", "件", "套", "只", "支", "张", "片", "块", "条", "根", "樘", "扇",
    "卷", "码", "盒", "组", "对", "米", "m", "m2", "m²", "kg", "吨", "t",
}
_UNIT_CANON = {"m2": "m²", "㎡": "m²", "米": "m", "t": "吨", "pcs": "个", "pc": "个"}
_MAKE_OK = {"自制", "外购"}
# 拉不到工序库时的兜底词表（只用于提示词展示，白名单过滤仍走工序库）
_PROC_FALLBACK = [
    "开料", "封边", "排钻", "钻孔", "铣型", "开槽", "贴面", "激光切割",
    "折弯", "焊接", "打磨", "喷涂", "表面处理", "组装", "包装",
]
_WEIGHT = {"name": 5, "processes": 3, "qty": 3, "spec": 2, "unit": 1, "make_type": 1}


def _s(v):
    return str(v if v is not None else "").strip()


def _qty(v):
    """数量：1~99 的整数；'2PC/套' 这类串取第一个数字；其余返回 None。"""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, str):
        m = re.search(r"\d+", v)
        if not m:
            return None
        v = int(m.group(0))
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if 1 <= n <= 99 else None


def _clean_spec(v):
    """规格只接受含数字的外形尺寸串；保留图上原样数字与单位。"""
    s = _s(v)
    if not s or len(s) > 80 or not re.search(r"\d", s):
        return ""
    # 模型偶尔会把图号/数量混进规格；明显是「序号. xxx」的去掉前缀
    s = re.sub(r"^\s*\d{1,3}[.、]\s*", "", s)
    return s.strip()


def _clean_unit(v):
    s = _s(v).lower()
    if not s:
        return ""
    s = _UNIT_CANON.get(s, s)
    return s if s in _UNIT_OK else ""


def _clean_make(v):
    s = _s(v)
    return s if s in _MAKE_OK else ""


def _filter_procs(procs, name, log):
    """工序白名单过滤（复用项目既有 _ai_proc_filter：伪工序/编造词/下料图折弯都剔）。"""
    try:
        from backend.bom_process import _ai_proc_filter
        keep, _drop = _ai_proc_filter(procs, log=log, tag="[cad·专家]", name=name)
        return keep
    except Exception:                                        # noqa: BLE001
        return []


def proc_vocab(limit=80):
    try:
        from backend.bom_process import _ai_proc_vocab
        v = list(_ai_proc_vocab() or [])
        return v[:limit] if v else list(_PROC_FALLBACK)
    except Exception:                                        # noqa: BLE001
        return list(_PROC_FALLBACK)


def unit_vocab():
    return "、".join(sorted(_UNIT_OK))


def set_active_skills(ids):
    """把前端所选技能挂到当前解析上下文（worker 线程）；返回 token 供 finally 复位。"""
    return _ACTIVE_SKILLS.set(tuple(str(x).strip() for x in (ids or [])
                                    if str(x or "").strip()))


def reset_active_skills(token):
    try:
        _ACTIVE_SKILLS.reset(token)
    except Exception:                                        # noqa: BLE001
        pass


def active_skills():
    try:
        return list(_ACTIVE_SKILLS.get() or ())
    except Exception:                                        # noqa: BLE001
        return []


def skill_plan(selected=None):
    """所选技能 → (策略 id 列表, 附加 applies, 选中品类名, 展示名)。

    算法口径（2026-10-22 用户口径：三部分必须都触发）：
      · 策略 = 选中的 parse 策略（部件图精拆/工程图抽取…）；一个都没有 → 兜底部件图精拆；
      · 附加 = 三视图 AI 副驾驶校对**恒定参与**（front 没选也补），前端另选的三维专家一并生效；
      · 品类 = 选中的品类专家 → 转成品类名（与 classify_product 同轴），
        与「本图实际出现的品类」取并集 —— 用户显式选的就是要生效；
        两边都没信号时由 expert_block 兜底板式口径，保证品类专家不缺席。
    """
    ids = list(selected if selected is not None else active_skills())
    strat, extra, cats, names = [], [], [], []
    try:
        from business_logic import biz_skills as _SK
    except Exception:                                        # noqa: BLE001
        return [_BASE_STRATEGY], [_BASE_COPILOT], [], []
    for i in ids:
        s = _SK.get_skill(i)
        if not s:
            continue
        ap = s.get("applies")
        if ap == "parse" and s.get("role") == "strategy":
            if i not in strat:
                strat.append(i)
                names.append(s.get("name") or i)
        elif ap == "parse" and s.get("role") == "category":
            c = _s(s.get("category"))
            if c and c not in cats:
                cats.append(c)
            if (s.get("name") or i) not in names:
                names.append(s.get("name") or i)
        elif ap in _EXTRA_APPLIES and s.get("composable"):
            if i not in extra:
                extra.append(i)
                names.append(s.get("name") or i)
    if not strat:
        try:
            names.append(_SK.get_skill(_BASE_STRATEGY).get("name") or _BASE_STRATEGY)
        except Exception:                                    # noqa: BLE001
            names.append(_BASE_STRATEGY)
        strat = [_BASE_STRATEGY]
    if _BASE_COPILOT not in extra:
        extra.append(_BASE_COPILOT)
        try:
            _nm = _SK.get_skill(_BASE_COPILOT).get("name") or _BASE_COPILOT
        except Exception:                                    # noqa: BLE001
            _nm = _BASE_COPILOT
        if _nm not in names:
            names.append(_nm)
    return strat, extra, cats, names


def _row_missing(row):
    miss = []
    if not _s(row.get("spec")):
        miss.append("spec")
    if not _s(row.get("qty")):
        miss.append("qty")
    if not _s(row.get("unit")):
        miss.append("unit")
    if not _s(row.get("make_type")):
        miss.append("make_type")
    if not (row.get("processes") or row.get("procs")):
        miss.append("processes")
    return miss


def score(item):
    """缺口打分：数量/工序缺失最影响成本 → 权重最高。"""
    return sum(_WEIGHT.get(f, 1) for f in (item.get("missing") or []))


def gap_items(products, band=None, max_items=80):
    """收集「还有空缺」的部件行（同名去重），给读图规划用。"""
    out, seen = [], set()
    for p in products or []:
        if band is not None:
            try:
                if p.get("_album_band") is None or \
                        round(float(p["_album_band"]), 1) != round(float(band), 1):
                    continue
            except (TypeError, ValueError):
                continue
        for r in p.get("rows") or []:
            nm = _s(r.get("name"))
            if not nm:
                continue
            k = _norm(nm)
            if k in seen:
                continue
            miss = _row_missing(r)
            if not miss:
                continue
            seen.add(k)
            out.append({
                "ref": nm, "name": nm,
                "spec": _s(r.get("spec")), "material": _s(r.get("material")),
                "qty": _s(r.get("qty")), "unit": _s(r.get("unit")),
                "make_type": _s(r.get("make_type")), "category": _s(r.get("category")),
                "processes": list(r.get("processes") or r.get("procs") or []),
                "missing": miss,
            })
            if len(out) >= max_items:
                return out
    return out


def _selected_cats(ids=None):
    """勾选的品类专家 → 品类名列表（与 classify_product 同轴）。"""
    out = []
    try:
        from business_logic import biz_skills as _SK
        ids = list(ids if ids is not None else active_skills())
        for i in ids:
            s = _SK.get_skill(i) or {}
            c = _s(s.get("category"))
            if s.get("role") == "category" and c and c not in out:
                out.append(c)
    except Exception:                                        # noqa: BLE001
        return []
    return out


def _resolve_cats(buckets, rows, pname, sel_cats=None):
    """品类轴：检测 ∪ 勾选 → 件级主体反推 → 兜底板式口径。

    2026-10-22 用户口径：装配三段（策略/副驾驶/品类）每次解析都必须触发，
    所以这里保证返回非空品类。返回 (cats, detail, note)。
    兜底顺序（2026-10-22 实测修正）：
      ① 产品级检测（classify_product，只认可靠的产品级词）；
      ② 用户显式勾选的品类（选了就必须生效）；
      ③ **件级主体反推**（金属件占 94.7% → 五金；玻璃隔断 → 玻璃镜面）——
         真实图纸的产品名常是图号/英文，7 个整装品类一个都不命中，旧实现直接
         硬兜板式家居，把「双板立柱」这类纯金属图塞进开料/封边口径（实测）；
      ④ 真无信号（0 行 / 多主体）才兜底板式家居 —— 本项目主行业。
    """
    try:
        from business_logic import biz_skill_dispatch as _SD
        cats, detail = _SD.classify_product(rows or [], pname or "", buckets or {})
    except Exception:                                        # noqa: BLE001
        cats, detail = [], ""
    cats = list(dict.fromkeys(list(cats or []) + list(sel_cats or [])))
    note = ""
    if not cats:
        _bcat = ""
        try:
            from business_logic import biz_skill_dispatch as _SD
            _bcat = _SD.category_from_buckets(buckets or {})
        except Exception:                                    # noqa: BLE001
            _bcat = ""
        if _bcat:
            cats, note = [_bcat], "件级主体→%s" % _bcat
        else:
            cats, note = [_BASE_CATEGORY], "未命中→默认"
    return cats, detail, note


def expert_block(items, product_name="", log=None, selected=None):
    """技能规则装配：策略（专家×技能页）+ 品类专家团（或按需调度）。

    ★ 2026-10-29 用户口径：专家 skill 不需要调度，直接形成专家团。
      · 默认（selected_ids 为空）：**13 个品类专家全上**，prompt 里把所有品类专家段都装进去
        （约 12K tokens），让 VLM 自行挑对应品类的规则套用 —— 比代码层 classify_items 更灵活，
        因为 VLM 能看上下文（图纸里既有门板又有玻璃件就同时套门窗+玻璃专家）。
      · 用户显式勾选（selected_ids 非空）：回到"按需调度"模式，尊重用户选择（override）。

    返回 (rules_text, buckets, categories)。任何技能模块异常都退化为空串，
    调用方仍能走基础提示词（绝不因技能库问题阻断解析）。
    selected 为 None 时取当前解析上下文里前端所选技能（见 set_active_skills）。
    """
    base, dyn, buckets, cats = "", "", {}, []
    detail = ""
    ids = list(selected if selected is not None else active_skills())
    strat, extra, sel_cats, pick_names = skill_plan(ids)
    # ★ 有没有用户显式勾选的专家？→ 决定是专家团全开还是按需调度
    _user_selected = bool(ids) and bool(strat or sel_cats)
    try:
        from business_logic import biz_skills as _SK
        base = _SK.expert_rules(strat + extra, applies=("parse",) + _EXTRA_APPLIES) or ""
    except Exception:                                        # noqa: BLE001
        base = ""
    cat_note = ""
    try:
        from business_logic import biz_skill_dispatch as _SD
        buckets = _SD.classify_items(items or [])
        cats, detail, cat_note = _resolve_cats(buckets, items, product_name, sel_cats)
        if _user_selected:
            # 用户显式勾了专家 → 按需调度（尊重用户选择）
            _cats_for_dispatch = cats
            _mode = "用户选中 · 按需调度"
        else:
            # ★ 自动匹配模式：按规则自动命中的品类才装（不再13个全上）
            _cats_for_dispatch = cats
            _mode = "自动匹配 · 按规则命中"
        dyn, _kinds = _SD.dispatch_prompt("", buckets, categories=_cats_for_dispatch)
    except Exception:                                        # noqa: BLE001
        dyn = ""
        _mode = "异常降级"
    txt = ""
    if base:
        txt += "【基础专家口径 · 技能「%s」】\n" % " + ".join(pick_names) + base
    if _s(dyn):
        if _user_selected:
            txt += "\n\n【品类/件级专家调度 · 只对本图真实出现的品类生效】" + dyn
        else:
            txt += "\n\n【专家团 · 13 品类专家全装配，模型自行挑用】" + dyn
    if log is not None:
        try:
            from business_logic import biz_skill_dispatch as _SD
            _sum = _SD.dispatch_summary(buckets)
        except Exception:                                    # noqa: BLE001
            _sum = "无"
        try:
            from business_logic import biz_skills as _SK
            _st = "、".join((_SK.get_skill(i) or {}).get("name") or i
                           for i in strat) or "无"
            _cop = "、".join((_SK.get_skill(i) or {}).get("name") or i
                            for i in extra) or "无"
        except Exception:                                    # noqa: BLE001
            _st = "、".join(strat) or "无"
            _cop = "、".join(extra) or "无"
        log.append("[cad] ③ 技能装配（%s）：策略 %s｜副驾驶 %s｜件级 %s"
                   "｜品类专家 %s（%s）%s"
                   % (_mode, _st, _cop, _sum,
                      "、".join(_cats_for_dispatch) or "未命中",
                      detail or "无信号",
                      ("〔%s〕" % cat_note) if cat_note else ""))
    return txt, buckets, cats


def gapfill_classify(items, product_name="", log=None):
    """gap fill 阶段的统一入口 —— 件级分桶 + 产品级品类判定 + 兜底。

    与 expert_block（CAD 结构图 VLM 阶段）职责相同，但 gap fill 阶段的候选件
    来自解析后的 parts（有 name/spec/processes 字段），而不是 cad_frame_parts
    （有 frame_index/harvest 字段）。本函数**复用同一套分桶/品类判定逻辑**
    （biz_skill_dispatch.classify_items / classify_product / category_from_buckets），
    确保 CAD 侧和 gap fill 侧口径一致。

    返回 (buckets, cats, cat_detail)。buckets 是空 dict 表示无桶信号；
    cats 是空 list 表示品类未命中；cat_detail 是可读说明（用于日志）。"""
    buckets, cats, cat_detail = {}, [], ""
    try:
        from business_logic import biz_skill_dispatch as _SD
        buckets = _SD.classify_items(items or [])
        cats, _detail, _ = _resolve_cats(buckets, items, product_name, sel_cats=None)
        cat_detail = _detail
        if not cats:
            _bcat = _SD.category_from_buckets(buckets)
            if _bcat:
                cats, cat_detail = [_bcat], "件级主体→%s" % _bcat
        if log is not None:
            try:
                _sum = _SD.dispatch_summary(buckets)
            except Exception:                                 # noqa: BLE001
                _sum = "无"
            log.append("[cad·gapfill] 专家团分桶 %s｜品类专家 %s（%s）"
                       % (_sum, "、".join(cats) or "未命中",
                          cat_detail or "无信号"))
    except Exception as _ce:                                # noqa: BLE001 —— 分桶异常不阻断
        if log is not None:
            log.append("[cad·gapfill] 专家团分桶异常（退回单提示词）：%s: %s"
                       % (type(_ce).__name__, str(_ce)[:120]))
        buckets, cats = {}, []
        cat_detail = "异常降级"
    return buckets, cats, cat_detail


def gapfill_validate(buckets, rows, categories=None):
    """gap fill 阶段回填后按桶机检 —— 统一入口。

    委托 biz_skill_dispatch.validate_buckets，确保与 CAD 侧 expert_block
    的机检口径一致。"""
    try:
        from business_logic import biz_skill_dispatch as _SD
        return _SD.validate_buckets(buckets, rows, categories=categories)
    except Exception:                                        # noqa: BLE001
        return {"ok": True, "issues": [], "by_kind": {}, "stats": {"errors": 0, "warns": 0}}


def gapfill_plan_repair(buckets, report, items=None, categories=None):
    """gap fill 阶段按桶复问计划 —— 统一入口。

    委托 biz_skill_dispatch.plan_repair，确保与 CAD 侧口径一致。"""
    try:
        from business_logic import biz_skill_dispatch as _SD
        return _SD.plan_repair(buckets, report, items=items, categories=categories)
    except Exception:                                        # noqa: BLE001
        return {}


def gapfill_dispatch_prompt(base_prompt, buckets, categories=None):
    """gap fill 阶段在已有 prompt 上装配专家团规则段 —— 统一入口。

    委托 biz_skill_dispatch.dispatch_prompt，确保与 CAD 侧 expert_block
    的 prompt 装配口径一致（底层实现相同，日志命名空间统一到 cad_skill_expert）。
    返回 (prompt, [装配的桶/品类])。"""
    try:
        from business_logic import biz_skill_dispatch as _SD
        return _SD.dispatch_prompt(base_prompt, buckets, categories=categories)
    except Exception:                                        # noqa: BLE001
        return base_prompt, []


def _hint_of(entry):
    h = entry.get("harvest") or {}
    it = entry.get("item") or {}
    known = {
        "部件名称": _s(entry.get("name")),
        "标题栏规格": _s(h.get("spec")),
        "材质": _s(h.get("material")),
        "颜色": _s(h.get("color")),
        "图面数量标注": h.get("qty"),
        "图面文字": _s(entry.get("hint")),
        "待补字段": list(it.get("missing") or []),
    }
    have = {k: it.get(k) for k in ("spec", "qty", "unit", "make_type", "processes")
            if it.get(k)}
    if have:
        known["已有值（不得修改）"] = have
    return known


def build_prompt(product, entries, rules, max_vocab=80):
    """一批部件图框 → 专家读图提示词。entries 顺序 = 送图顺序。"""
    frames = []
    for i, e in enumerate(entries or []):
        frames.append({"第几张": i + 1, "图框号": e.get("frame_index"), **_hint_of(e)})
    vocab = "、".join(proc_vocab(max_vocab))
    return (
        "你是资深家具/机械拆图工程师（技能：部件图精拆 + 品类专家）。"
        f"下面 {len(frames)} 张图都是「{product or '该产品'}」的**部件图框**。"
        "这份图纸**没有明细栏**，部件身份来自标题栏，规格/数量/工序必须从图面判断。\n\n"
        "【本批图框已知信息（已有值一律不得修改）】\n"
        + json.dumps(frames, ensure_ascii=False)
        + "\n\n【补全铁律 — 逐条核对】\n"
        "1) 只补「待补字段」里的字段；已有值一个都不许改。\n"
        "2) spec：图上标注的外形/下料尺寸串（如 985x420x18、Ø50x1.5、5+5PVB），"
        "**必须保留图上数字与单位**；不得混入图号/材质/数量；读不到填 null。\n"
        "   门扇/门框类：厚度取**门扇总厚**（整扇装配后厚度，如 50mm），"
        "**不可用面板层厚（如 40mm）代替总厚**——二者差一个芯材/封边层。\n"
        "3) qty：该部件在**整套产品**里的用量，1~99 的整数；图上写明 nPC/套 以图面为准；"
        "数不出来填 null，绝不猜。\n"
        "4) unit：用量单位，只能从这份白名单里选：" + unit_vocab() + "\n"
        "5) processes：只能从下面【工序白名单】里挑词，按加工顺序排；"
        "外购件/整件采购件必须给 []。板件标准路线是 开料/封边/钻孔/表面处理，"
        "只有图上明确画了折弯线/焊接符号才加 折弯/焊接。\n"
        "   工序白名单：" + vocab + "\n"
        "6) make_type：只能取「自制」或「外购」，**大小写/英文都不行**（self/purchase 一律打回）。\n"
        "判定原则：有部件图、需要本厂下料加工的 = 自制；整件买来直接装的标准件/成品 = 外购。\n"
        "★ 具体白名单由品类专家 rules 里给（板式专家管板件=自制、门窗专家管套板=自制、五金专家管标准件=外购），\n"
        "你只需要严格按各专家 rules 判，不要自己编别的词。\n"
        "6.5) material：图面/标题栏标明的材质（如实木复合 / 混油 / 铝合金牌号 / 镀锌钢板），"
        "读到什么写什么，读不到就 null，绝不编；混油 / 烤漆 / 贴皮等饰面工艺也要进 material。"
        "payload.file_clue（文件名）是合法材质线索：门柜木饰面订单把饰面写进文件名"
        "（如「…混油门单」），图面无材质标注时 material 可据此填「混油」；"
        "但基材（多层板/颗粒板等牌号）文件名给不出就留 null，绝不猜牌号。\n"
        "6.6) drawing_no：标题栏或明细栏的图号 / 单位代号（如 027=扇），读不到就 null；"
        "不要把洞口编号 / 标准图集号当图号。\n"
        "7) 名称：本批图框标题栏都有部件名，不要改名；只有当「部件名称」为空时才填，"
        "且必须能在图面文字里找到原文，找不到就 null。\n"
        "8) evidence：每条都要写你据以判断的图面依据（原文片段/尺寸标注/视图特征），"
        "必须是你真看到的；evidence 为空的行整行不采纳。\n"
        "9) 反幻觉：图名/页号/比例/版本/公司名/装订线/技术要求标题都不是部件；"
        "看不清就不填，绝不臆造。\n\n"
        + (("【专家规则（技能系统自动装配）】\n" + rules + "\n\n") if _s(rules) else "")
        + "只输出一个 JSON 对象，不要解释、不要围栏：\n"
        '{"frames":[{"第几张":1,"rows":[{"ref":"部件名称原样","spec":"","qty":1,'
        '"unit":"","make_type":"自制","material":"","drawing_no":"","processes":["开料"],'
        '"evidence":"","confidence":"high"}]}]}\n'
        "rows 里 ref 必须原样回传「部件名称」；该图没有可补信息就给空数组。"
    )


def _as_frames(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("frames", "items", "results", "data", "rows"):
            v = data.get(k)
            if isinstance(v, list):
                return v
    return []


def parse_batch(data, n):
    """模型返回 → 与 entries 对齐的 [{rows, ...}]；按「第几张」优先，其次按顺序。"""
    got = _as_frames(data)
    out = [None] * max(0, int(n or 0))
    for pos, f in enumerate(got):
        if not isinstance(f, dict):
            continue
        idx = None
        for k in ("第几张", "frame", "index", "页"):
            v = f.get(k)
            if v is None:
                continue
            try:
                idx = int(re.search(r"\d+", str(v)).group(0)) - 1
                break
            except Exception:                                # noqa: BLE001
                continue
        if idx is None or not (0 <= idx < len(out)) or out[idx] is not None:
            idx = pos if pos < len(out) and out[pos] is None else None
        if idx is None:
            continue
        rows = f.get("rows")
        if not isinstance(rows, list):
            rows = []
        out[idx] = {"rows": rows, "frame_part": f.get("frame_part") or {}}
    return out


def _match_ref(ref, items):
    k = _norm(ref)
    if not k:
        return None
    exact = [it for it in items if _norm(it.get("ref")) == k]
    if len(exact) == 1:
        return exact[0]
    loose = [it for it in items if _norm(it.get("ref")).replace("-", "") == k.replace("-", "")]
    if len(loose) == 1:
        return loose[0]
    cands = [it for it in items
             if len(k) >= 2 and (k in _norm(it.get("ref")) or _norm(it.get("ref")) in k)]
    return cands[0] if len(cands) == 1 else None


def _target_rows(products, band, ref):
    out = []
    k = _norm(ref)
    for p in products or []:
        if p.get("_album_band") is None:
            continue
        try:
            if round(float(p["_album_band"]), 1) != round(float(band), 1):
                continue
        except (TypeError, ValueError):
            continue
        for r in p.get("rows") or []:
            if _norm(r.get("name")) == k:
                out.append(r)
    return out


def _same_text(a, b):
    return _norm(a) == _norm(b)


def _put(row, field, val, src_key, log, repair):
    """只填空值；修复轮允许覆盖「③ 自己填过的值」。返回 (filled, conflict)。"""
    cur = row.get(field)
    if field == "processes":
        cur = list(cur or row.get("procs") or [])
    has = bool(cur) if field == "processes" else bool(_s(cur))
    if has and _s(row.get(src_key)) == "vlm" and repair:
        row[field] = val
        if field == "processes":
            row["procs"] = list(val)
        return 1, 0
    if has:
        if field == "processes":
            if list(cur) != list(val):
                return 0, 1
            return 0, 0
        if _same_text(cur, val):
            return 0, 0
        return 0, 1
    row[field] = val
    if field == "processes":
        row["procs"] = list(val)
    row[src_key] = "vlm"
    return 1, 0


def apply_batch(products, band, entries, parsed, log=None, repair=False):
    """把模型结果按「只填空值」落回该产品带的所有 SKU。

    返回 (stats, applied_json)。applied_json 供定点修复轮回喂。
    """
    log = log if log is not None else []
    st = {"spec": 0, "qty": 0, "unit": 0, "make_type": 0, "proc": 0,
          "material": 0, "drawing_no": 0,
          "checked": 0, "conflict": 0, "rejected": 0}
    applied = []
    items = [e.get("item") or {} for e in entries or []]
    for ent, got in zip(entries or [], parsed or []):
        if not got:
            continue
        targets = _target_rows(products, band, ent.get("name") or "")
        if not targets:
            continue
        st["checked"] += len(targets)
        for r in got.get("rows") or []:
            if not isinstance(r, dict):
                continue
            ref = _s(r.get("ref")) or _s(r.get("name"))
            it = _match_ref(ref, items)
            if it is None or _norm(it.get("ref")) != _norm(ent.get("name")):
                st["rejected"] += 1
                continue
            ev = _s(r.get("evidence"))
            if not ev:
                st["rejected"] += 1
                continue
            low = _s(r.get("confidence")).lower() in ("low", "低", "0")
            nm = _s(targets[0].get("name"))
            patch = {}
            spec = _clean_spec(r.get("spec"))
            if spec and not low:
                patch["spec"] = spec
            q = _qty(r.get("qty"))
            if q and not low:
                patch["qty"] = q
            u = _clean_unit(r.get("unit"))
            if u:
                patch["unit"] = u
            mk = _clean_make(r.get("make_type"))
            if mk:
                patch["make_type"] = mk
            # ★ 2026-10-23（方案2·AI更精准）：补齐材质与图号，读不到就 null 不编；
            #   只填空值、不覆盖①②已有值；低置信同样跳过。
            mat = _s(r.get("material"))
            if mat and not low:
                patch["material"] = mat
            dn = _s(r.get("drawing_no"))
            if dn and not low:
                patch["drawing_no"] = dn
            # ★ 2026-11-25（用户口径「工序只能从规则出来」）：
            #   视觉校验不再回填 processes；工序统一由 craft_rules 落值。
            if not patch:
                continue
            hit = {"ref": it["ref"], "evidence": ev[:120]}
            filled_any = False
            for row in targets:
                for f, v in patch.items():
                    # ★ 2026-11-20：规格若已由三视图/标注链/轮廓确定性落值
                    #   （product_three_view / board_geometry），AI 校验只读不写 ——
                    #   实测 AI 把标注算出的 560×待补×20 改成图上不存在的 560x260x20。
                    if f == "spec" and (row.get("_is_product_row") or row.get("dim_evidence")
                            or str(row.get("spec_source") or "").strip().lower()
                            not in ("", "ai", "vlm", "model")):
                        continue
                    src_key = {"spec": "_spec_src", "qty": "_qty_src",
                               "unit": "_unit_src", "make_type": "_make_src",
                               "processes": "_proc_src",
                               "material": "_material_src",
                               "drawing_no": "_drawing_no_src"}[f]
                    _f, _c = _put(row, f, v, src_key, log, repair)
                    st["conflict"] += _c
                    if _f:
                        filled_any = True
                        st["proc" if f == "processes" else f] += 1
                    if f == "processes" and _f:
                        row["_proc_evidence"] = ev[:120]
                    elif f == "spec" and _f:
                        row["_spec_evidence"] = ev[:120]
                    elif f == "material" and _f:
                        row["_material_evidence"] = ev[:120]
            if filled_any:
                hit.update({k: v for k, v in patch.items() if k != "processes"})
                if patch.get("processes"):
                    hit["processes"] = patch["processes"]
                applied.append(hit)
            elif st["conflict"]:
                log.append("[cad] ③ 视觉校验不一致（带 y=%s）：%s 保留①②值"
                           % (band, it["ref"]))
    return st, applied


def _flat_row(r):
    d = {k: r.get(k) for k in ("name", "spec", "material", "unit", "make_type",
                               "category", "qty")}
    d["process"] = "、".join(str(x) for x in (r.get("processes") or r.get("procs") or []))
    return d


def audit_band(products, band=None, product_name="", log=None):
    """技能机检：把该带的行按品类分桶，跑 validate_buckets（含产品级整表检查）。"""
    rows, names = [], []
    for p in products or []:
        if band is not None:
            try:
                if p.get("_album_band") is None or \
                        round(float(p["_album_band"]), 1) != round(float(band), 1):
                    continue
            except (TypeError, ValueError):
                continue
        pname = product_name or _s(p.get("name"))
        for r in p.get("rows") or []:
            rows.append(_flat_row(r))
            names.append(_s(r.get("name")))
    if not rows:
        return {"ok": True, "issues": [], "stats": {"rows": 0}}
    try:
        from business_logic import biz_skill_dispatch as _SD
        buckets = _SD.classify_items(rows)
        # 与 expert_block 同一套品类解析：检测 ∪ 勾选，无信号兜底板式 —— 机检与读图口径一致
        cats, _detail, _note = _resolve_cats(buckets, rows, pname, _selected_cats())
        rep = _SD.validate_buckets(buckets, rows, categories=cats)
    except Exception as e:                                   # noqa: BLE001
        if log is not None:
            log.append("[cad] ③ 技能机检异常（不阻断）：%s: %s"
                       % (type(e).__name__, str(e)[:120]))
        return {"ok": True, "issues": [], "stats": {"rows": len(rows)}}
    # 用户显式选中的品类专家也要参与机检（否则「选了却没检查」= 白选）
    try:
        from business_logic import biz_skills as _SK
        _sel_ids = [i for i in active_skills()
                    if (_SK.get_skill(i) or {}).get("role") == "category"]
        if _sel_ids:
            _extra = (_SK.validate_output(_sel_ids, rows) or {}).get("issues") or []
            _seen = {(i.get("row"), i.get("field"), i.get("msg"))
                     for i in (rep.get("issues") or [])}
            _add = [i for i in _extra
                    if (i.get("row"), i.get("field"), i.get("msg")) not in _seen]
            if _add:
                rep["issues"] = list(rep.get("issues") or []) + _add
                rep["ok"] = False
    except Exception:                                        # noqa: BLE001
        pass
    if log is not None:
        issues = list(rep.get("issues") or [])
        errs = [i for i in issues if i.get("level") == "error"]
        warns = [i for i in issues if i.get("level") != "error"]
        head = "；".join(i.get("msg") or "" for i in (errs or warns)[:3])
        log.append("[cad] ③ 技能机检（%d 行）：%d 错 / %d 警%s"
                   % (len(rows), len(errs), len(warns),
                      ("（示例：%s）" % head[:180]) if head else ""))
    return rep


def build_repair_prompt(base_prompt, report, applied):
    """定点修复：只把机检 issue 回喂一轮，要求按原结构输出。"""
    issues = list((report or {}).get("issues") or [])
    if not issues:
        return ""
    try:
        from business_logic import biz_skills as _SK
        rp = _SK.repair_prompt([], issues, json.dumps(applied or [],
                                                      ensure_ascii=False)[:2000])
    except Exception:                                        # noqa: BLE001
        return ""
    return (base_prompt or "") + "\n\n" + rp


def cad_skill_prompt(products, texts=None, log=None, max_items=60, fallback_name=""):
    """非图册（通用 CAD）路径的技能规则块；无信号时返回空串（走原提示词）。

    fallback_name：产品名缺失时用的**文件名**（不含扩展名）。真实图纸的图块
    产品名经常是空的，但文件名往往就是产品名（「Module Sofa-Seat module」
    「浴室柜」）—— classify_product 的文档口径里文件名本就是最强信号之一。
    只用于品类判定/提示词称呼，不写进任何 BOM 行。

    ★ 2026-10-29：技能块尾部追加**一阶部件名词汇表**（DB part_structure_template
    level=1 distinct part_name，当前 33 条）。强制 VLM 从工厂登记的一阶部件名里挑
    最合适的填 name，禁止编造。DB 空时返回空串 → 零影响。
    """
    items, pname = [], ""
    for p in products or []:
        pname = pname or _s(p.get("name"))
        for r in p.get("rows") or []:
            nm = _s(r.get("name"))
            if not nm:
                continue
            items.append({"name": nm, "material": _s(r.get("material")),
                          "spec": _s(r.get("spec")),
                          "make_type": _s(r.get("make_type")),
                          "category": _s(r.get("category"))})
            if len(items) >= max_items:
                break
        if len(items) >= max_items:
            break
    pname = pname or _s(fallback_name)
    if not items and texts:
        # 没有行时只把图纸文字当「品类信号」用，不造部件
        pname = pname or " ".join(_s(t)[:30] for t in list(texts)[:60])
    if not items and not pname:
        return ""                       # 既无行也无图面文字 → 无信号，不拼规则
    rules, buckets, cats = expert_block(items, pname, log)
    if not rules:
        return ""
    if log is not None:
        log.append("[cad] ★ 技能系统已介入：%d 个候选件 → %d 个件级桶 / %d 个产品品类"
                   "（规则只装配命中品类，已有字段不改）"
                   % (len(items), len(buckets), len(cats)))
    # ★ 2026-11-16 删除：一阶部件名词汇表（原 biz_part_template.build_name_vocab_prompt()）。
    #   模板功能整体下线，提示里不再注入模板部件名清单。
    # ★ 2026-10-29（P1-2）：外购件闭口清单 —— 开放式「别漏五金」实测整组漏读，
    #   改为把词典逐项摆到模型面前，要求三态回答（有数/有痕未标量/未见）。
    _purchased = ""
    try:
        from backend.cad_hardware_rules import purchased_checklist_prompt as _pcp
        _purchased = _pcp()
    except Exception:                                     # noqa: BLE001 — 词典不可用 → 零影响
        _purchased = ""
    return (
        "\n\n【专家拆分口径（技能系统按图纸内容自动装配；本图无明细栏，"
        "名称/规格/数量/工序必须从图面读出）】\n"
        "· 已有字段（标题栏/属性块/几何量测）一律不得修改，只补空缺；\n"
        "· 名称必须能在图面文字里找到原文，读不到就留空；\n"
        "· 规格只写外形尺寸串并保留图上数字与单位；外购件不编工序；\n"
        "· 数量必须是整数；不确定就留空，绝不猜。\n"
        + rules
        + _purchased
    )
