# -*- coding: utf-8 -*-
"""biz_master_upsert —— AI 识别结果回写主数据（材料价 / 外购价 / 规格归一 / 单位换算）。

2026-10-20 自 business_logic/biz_bom_pipeline.py 拆出：_norm_ai_spec、_ai_upsert_material_price、
_ai_upsert_bought_price、_conv_dimension_safe、_ai_upsert_conversion。
⚠️ 回写前用 biz_gap_detect 的合成件号判定拒收 RAW-*/-M1/-D2 脏行，不污染共用物料库。

2026-10-20 monolith split：正文自 business_logic/biz_bom_pipeline.py 按职责迁出，
门面 biz_bom_pipeline 保留全量同名 re-export，调用方无感。
"""
# 自举：直接 import 本模块（测试/工具）时项目根可能不在 sys.path
import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT, _os.path.join(_ROOT, "business_logic"), _os.path.join(_ROOT, "common")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)


from business_logic import biz_gap_detect as _gd
import re
def _engine():
    """引擎依赖门面：委托 business_logic.biz_bom_pipeline._engine()。

    注入状态（m）只存在于门面一份（backend.engine_bom._l_bset 注入）；
    子模块不 import 门面顶层，避免 spec_from_file_location 双载时状态分裂。
    """
    from business_logic import biz_bom_pipeline as _bp
    return _bp._engine()


def _norm_ai_spec(s):
    """AI 给的规格做「写法归一化」——只统一格式，绝不改数字（数字错了就是错，不能洗）。

    实测漂移（同一张图两次跑）：
      A "316L不锈钢板 1622mm×157.5mm×14mm" / "M8X50" / "316不锈钢圆棒 Ø25mm×10mm"
      B "1622x157.5x14"                  / "M8×50" / "25x10"
    内容一样、写法不同 → 界面看着像「又变了」，diff 也全是噪声。统一成
    「数字用半角 x 连接、不带单位、不带材质名前缀」：1622x157.5x14 / M8x50 / Ø25x10。
    """
    import unicodedata
    s = unicodedata.normalize("NFKC", str(s or "")).strip()
    if not s:
        return ""
    # ⚠ 顺序不能反：先去单位（此时分隔符还是 ×/＊，不会被当成字母），再换分隔符。
    #   反过来做的话 "1622mm×157.5mm×14mm" → "1622mmx157.5mmx14"，'mm' 后跟着字母 x
    #   被负向前瞻挡住，单位一个都去不掉（首版实测就是这个坑）。
    t = _engine()._AI_SPEC_UNIT_RE.sub("", s)
    t = re.sub(r"\s+", "", t)
    t = _engine()._AI_SPEC_SEP_RE.sub("x", t)
    t = _engine()._AI_SPEC_DIA_RE.sub("", t)                  # Ø25x10 → 25x10
    if re.search(r"[\u4e00-\u9fff]", t):           # 还带中文说明 → 只取尾部尺寸段
        m = _engine()._AI_SPEC_NUM_RE.search(t)
        if m:
            return m.group(1)
    return t


def _ai_upsert_material_price(material, unit_price, price_unit, log):
    """把 AI 估算的单价写回物料主档，并强制打「AI估算·待核价」标记。

    复用 ensure_material_master 的落库路径（连库走 master_data_crud.upsert_row，离线走 CONFIG.seed_materials），
    只在 payload 上多点 price + spec_note 标记。返回 True/False。铁律：绝不覆盖已有可信单价，
    只在 price<=0（缺口）时补；写完后 reset_material_db() 让后续计价立即生效。"""
    m = str(material or "").strip()
    if not m:
        return False
    try:
        up = float(unit_price)
    except (TypeError, ValueError):
        return False
    if up <= 0:
        return False
    db = _engine().material_db()
    row = db.rows.get(m) or {}
    if float(row.get("price") or 0.0) > 0:
        return False                       # 库里已有可信价 → 不覆盖
    payload = {
        "material_code": m, "match_key": m,
        "name": row.get("name") or m,
        "category": row.get("category") or "金属",
        "price": up,
        "usage_unit": str(row.get("usage_unit") or price_unit or "kg"),
        "purchase_unit": str(row.get("purchase_unit") or row.get("usage_unit") or price_unit or "kg"),
        "price_unit": str(price_unit or row.get("price_unit") or "kg"),
        # ★ 红线标记：AI 给的价只是估算，必须显式标注「待核价」，界面/缺口表要据此报警
        "spec_note": "AI估算·待核价（模型补充，需人工复核）",
    }
    if row.get("density") is not None:
        payload["density"] = row["density"]
    try:
        if _engine().CONFIG["erp"].get("connection"):
            import importlib.util, os as _os
            _p = _os.path.join(_ROOT, "common", "master_data_crud.py")
            _spec = importlib.util.spec_from_file_location("cad_bom_crud", _p)
            _mod = importlib.util.module_from_spec(_spec)
            _spec.loader.exec_module(_mod)
            _mod.upsert_row("material_master", payload)
        else:
            _found = False
            for s in _engine().CONFIG.get("seed_materials", []):
                if (s.get("key") or s.get("match_key")) == m:
                    s.update(payload)
                    _found = True
                    break
            if not _found:
                _engine().CONFIG.setdefault("seed_materials", []).append({"key": m, **payload})
        _engine().reset_material_db()
        return True
    except Exception as e:
        log.append(f"[AI补价] {m} 写库失败（保留缺口报警）：{type(e).__name__}: {str(e)[:80]}")
        return False


def _ai_upsert_bought_price(ref, unit_price, price_unit, log):
    """把 AI 补的【外购件件单价】写回共用物料库（material_master）+ 换算表（unit_conversion）。

    与 _ai_upsert_material_price 的区别：那是「元/kg」原材料口径（usage_unit 沿用库里的 kg/t），
    这条是**标准件/成品口径**——物料按「个/件/根/套」采购，BOM 也按件用，
    所以 usage_unit 固定 "piece"、purchase_unit = price_unit，并补一条 件→采购单位 换算
    （不同单位时 factor=1，如 1 根 = 1 件；同单位时 factor 天然=1，无需落表）。

    铁律：库里已有可信价（price>0）**绝不覆盖**；只补缺口；一律打「AI估算·待核价」。
    返回 True/False。"""
    m = str(ref or "").strip()
    if not m:
        return False
    # ★ 2026-10-19（用户实报「316L材料在基础数据里找不到外购件物料库数据」）：
    #   模型给的 ref 可能是**行标识**而非物料码（RAW-316L / XXX-M1 / XXX-D2），
    #   拿它建档就等于往共用物料库塞一条同名脏行（五金/件单价），
    #   之后 _bought_match_key 用 part_no 精确命中它 → material 被改写成 RAW-316L、
    #   单位被强制成 件/kg，而基础数据页按「图纸材料键」过滤又永远看不到这行（自锁）。
    #   合成键一律拒收：原材料类的正确口径是「按材质牌号补价」（price_fixes 那条路）。
    if _gd._looks_like_row_id(m):
        log.append(f"[AI补价] 拒收合成键 ref「{m}」：那是部件行标识不是物料码，"
                   f"建档会污染共用物料库（请按材质牌号补价）")
        return False
    try:
        up = float(unit_price)
    except (TypeError, ValueError):
        return False
    if up <= 0:
        return False
    pu = _engine().norm_unit(price_unit or "piece") or "piece"
    db = _engine().material_db()
    row = db.rows.get(m) or {}
    if float(row.get("price") or 0.0) > 0:
        return False                       # 库里已有可信价 → 不覆盖
    payload = {
        "material_code": m, "match_key": m,
        "name": row.get("name") or m,
        "category": row.get("category") or "五金",
        "price": up,
        "usage_unit": "piece",             # 外购件按件用
        "purchase_unit": pu,               # 供应商按个/根/套卖
        "price_unit": pu,
        "spec_note": "AI估算·待核价（外购件件单价，模型补充，需人工复核）",
    }
    try:
        if _engine().CONFIG["erp"].get("connection"):
            import importlib.util, os as _os
            _p = _os.path.join(_ROOT, "common", "master_data_crud.py")
            _spec = importlib.util.spec_from_file_location("cad_bom_crud", _p)
            _mod = importlib.util.module_from_spec(_spec)
            _spec.loader.exec_module(_mod)
            _mod.upsert_row("material_master", payload)
            # 采购单位 ≠ 件 → 补一条换算（1 根 = 1 件 / 1 套 = 1 件 …）
            if pu != "piece":
                try:
                    _mod.upsert_row("unit_conversion", {
                        "material_key": m, "from_unit": "piece", "to_unit": pu,
                        "factor": 1.0, "dimension": "count", "round_up": 0,
                        "note": "AI补：1%s=1件" % (price_unit or pu)})
                except Exception as _e:                              # noqa: BLE001
                    log.append(f"[AI补价] {m} 换算行写入失败：{type(_e).__name__}: {str(_e)[:60]}")
        else:
            _found = False
            for sd in _engine().CONFIG.get("seed_materials", []):
                if (sd.get("key") or sd.get("match_key")) == m:
                    sd.update(payload); _found = True; break
            if not _found:
                _engine().CONFIG.setdefault("seed_materials", []).append({"key": m, **payload})
        _engine().reset_material_db()
        return True
    except Exception as e:                                          # noqa: BLE001
        log.append(f"[AI补价] {m} 写库失败（保留缺口报警）：{type(e).__name__}: {str(e)[:80]}")
        return False


# ── AI 补换算的「安全量纲」判定（★ 2026-10-16，防 316=49.86 同类事故）─────────────
# 形态单位归一后的内部键（_UNIT_DIM 里没有 → dim_of 返回 None，必须靠物料级规则换算）
_FORM_UNITS = {"sheet", "bar", "box", "pack", "carton", "set", "roll", "bag",
               "张", "根", "支", "条", "盒", "包", "箱", "套", "卷", "扎", "片", "块", "桶", "捆"}
# 允许 AI 落【物料级】的非质量跨界对：个↔盒/根/套（纯计数）、米↔根（定尺）、㎡↔张（板材单张面积）
_SAFE_CROSS = {("count", "form"), ("length", "form"), ("area", "form")}


def _conv_dimension_safe(usage_unit, purchase_unit):
    """判定「用量单位 → 采购单位」换算能否安全落到【物料级】unit_conversion。返回 (safe, dimension)。

    允许：① 同量纲（mass/length/area/count 各自内部，如 kg↔t、m↔mm）；
          ② 「非质量 ↔ 形态单位」——个↔盒/根（纯计数）、米↔根（定尺）、㎡↔张（板材单张面积）。
    禁止：任何含「质量(kg/t)」的跨界（个↔kg、张↔kg…）——那需要**单件重量**，
          属部件级信息，落物料级就是 316=49.86 事故的翻版。形态单位须能识别，未知单位不落表。"""
    fu = _engine().norm_unit(usage_unit or "")
    pu = _engine().norm_unit(purchase_unit or "")
    du = _engine().dim_of(fu) or ("form" if fu in _FORM_UNITS else None)
    dp = _engine().dim_of(pu) or ("form" if pu in _FORM_UNITS else None)
    if not du or not dp:
        return False, ""
    if du == dp:
        return True, (du if du != "form" else "count")
    if (du, dp) in _SAFE_CROSS or (dp, du) in _SAFE_CROSS:
        return True, (dp if du == "form" else du)
    return False, ""


# 本轮进程内已写入的换算键，防同轮多部件对同一材料重复覆盖
_AI_CONV_WRITTEN = set()


def _ai_upsert_conversion(material, usage_unit, purchase_unit, factor, log):
    """把 AI 补的【用量单位 → 采购单位】换算关系沉淀进共用库 unit_conversion。

    与部件级 p["conv_unit"]/p["conv_factor"] 的分工：部件级永远作保底（unit_fixes 应用处已写），
    本函数只把【安全量纲】的关系落成物料级规则，下次同材料免再问 AI。

    铁律：只落安全量纲（见 _conv_dimension_safe）——含质量的跨界一律拒绝（需单件重量，属部件级）；
    库内已有可信规则（物料级或通用 '*'）不覆盖；同轮重复键不覆盖；一律打「AI补换算·待核」。返回 True/False。"""
    mk = str(material or "").strip()
    if not mk:
        return False
    fu = _engine().norm_unit(usage_unit or "")
    pu = _engine().norm_unit(purchase_unit or "")
    if not fu or not pu or fu == pu:
        return False
    try:
        f = float(factor)
    except (TypeError, ValueError):
        return False
    if not (f > 0 and f == f and f < 1e12):        # >0、非 NaN、量级合理
        return False
    safe, dim = _conv_dimension_safe(fu, pu)
    if not safe:
        log.append(f"[AI补换算] {mk} {fu}→{pu} 含质量跨界，拒绝落物料级"
                   f"（需单件重量，仅本图部件级生效）")
        return False
    _key = (mk, fu, pu)
    if _key in _AI_CONV_WRITTEN:                    # 同轮已写（多部件同材料）→ 不重复
        return False
    try:                                            # 已有可信规则（物料级或通用 '*'）→ 不覆盖
        if _engine().unit_db().rule(mk, fu, pu):
            return False
    except Exception:                               # noqa: BLE001
        pass
    _lbl_f = _engine().unit_label(fu) or fu
    _lbl_t = _engine().unit_label(pu) or pu
    _row = {"material_key": mk, "from_unit": fu, "to_unit": pu,
            "factor": f, "dimension": dim, "round_up": 0,
            "note": f"AI补换算·待核：1{_lbl_t}={f:g}{_lbl_f}"}
    try:
        if _engine().CONFIG["erp"].get("connection"):
            import importlib.util, os as _os
            _p = _os.path.join(_ROOT, "common", "master_data_crud.py")
            _spec = importlib.util.spec_from_file_location("cad_bom_crud", _p)
            _mod = importlib.util.module_from_spec(_spec)
            _spec.loader.exec_module(_mod)
            _mod.upsert_row("unit_conversion", _row)
        else:
            _seeds = _engine().CONFIG.get("unit_conversion")
            if not isinstance(_seeds, list):
                log.append(f"[AI补换算] {mk} 离线无换算种子表，仅本图部件级生效")
                return False
            for _r0 in _seeds:                      # 种子表已有同键 → 不覆盖
                if (str(_r0.get("material_key")) == mk
                        and _engine().norm_unit(_r0.get("from_unit")) == fu
                        and _engine().norm_unit(_r0.get("to_unit")) == pu):
                    return False
            _seeds.append(_row)
        _AI_CONV_WRITTEN.add(_key)
        log.append(f"[AI补换算] {mk} 1{_lbl_t}={f:g}{_lbl_f}（待核）")
        return True
    except Exception as e:                          # noqa: BLE001
        log.append(f"[AI补换算] {mk} 写库失败（保留缺口报警）：{type(e).__name__}: {str(e)[:80]}")
        return False
