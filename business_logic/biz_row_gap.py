# -*- coding: utf-8 -*-
"""行级 BOM 缺口唯一判定入口。

为什么单独抽这一层：
  · 解析落库、树接口、缺口弹窗、订单 BOM 体检以前各自判断「缺什么」；
  · 同一条行在解析时没有 gap_fields，页面读时再算一遍，保存后又是另一份缓存，
    分类/编码/单价只要有一处漏判，就出现「页头缺口数 / 弹窗行数 / 推送拦截」三套口径；
  · 本模块只做**纯行级规则**：输入一行 parts（或树节点）+ 成本视图 + ERP 编码存在性
    上下文，输出统一的 gap_fields / gap_flags。解析落库时跑一次，把快照落库；
    读接口仍用同一入口按当前成本/编码复核（人工补价、绑码不一定触发重解析），
    但不再维护第二套规则；页面也不自己推断缺口。

规则边界：
  · 产品根只校验 ERP 分类（材料/单价/尺寸由子件汇总，不逐字段补）；
  · 材料行不校验分类（走 ERP 物料档分类），但编码/数量/用量/单位仍校验；
  · 单价只校验材料 / 外购叶子件；部件（part / asm）没有自己的采购价，
    材料费由下级材料行汇总，不报缺单价；
  · 外购件缺物料键且还没价格时补「物料」；自制件材质是可选信息，不报缺；
  · 规格/净尺寸/图号/BOM 模板只对自制部件校验；
  · 工序不在这里硬判：它有独立的工序价目与工序弹窗，避免把「没排工序」误报成
    全表缺口（用户实报过五金配件被反复列缺）。
"""
from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional, Tuple

GAP_RULES_VERSION = "2026-12-01.2"

# 解析器 / 旧流程写的分类占位值，一律按「缺分类」处理。
PSEUDO_SORT = {
    "sort", "fg sort", "pt sort", "mt sort", "rm sort", "all sort",
    "machine sort", "toolmld sort", "cut sort", "partlib sort",
    "部件 sort", "产品 sort",
}
# 行内默认半成品分类：是合法编号，但不是用户逐行确认过的业务分类。
GENERIC_SORT = {"bcp01"}


def _s(v: Any) -> str:
    if v is None:
        return ""
    return str(v).strip()


def _ex(row: Dict[str, Any]) -> Dict[str, Any]:
    ex = row.get("_ex")
    if isinstance(ex, dict):
        return ex
    raw = row.get("extra_json")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            val = json.loads(raw)
            return val if isinstance(val, dict) else {}
        except Exception:                                        # noqa: BLE001
            return {}
    return {}


def is_pseudo_sort(v: Any) -> bool:
    return _s(v).lower() in PSEUDO_SORT


def _drawing_value(row: Dict[str, Any]) -> str:
    """图号缺口只认「源值」，不认展示归一值。

    读接口为了单产品图框显示一致，会把子行的 drawing_no 临时补成产品图号
    (`unify_single_drawing_no`)；那是展示兜底，不是这一行真的画了图号。
    解析落库/树接口在跑缺口前把源值放 `drawing_no_db`，这里优先用它。
    2026-11-28 B 口径：标题栏没图号时，DWG 文件名作为来源图纸号
    （`_drawing_no_src=source_file`），属于合法源值，不再报 missing。
    """
    if "drawing_no_db" in row:
        return _s(row.get("drawing_no_db"))
    ex = _ex(row)
    if _s(ex.get("_drawing_no_src")).lower() == "missing":
        return ""
    if row.get("drawing_no_generated"):
        return ""
    return _s(row.get("drawing_no"))


def _sort_value(row: Dict[str, Any]) -> str:
    """分类只认库内真值：读接口把库值放到 _db_sort，解析期没有就用 sort_code。"""
    if "_db_sort" in row:
        return _s(row.get("_db_sort"))
    return _s(row.get("sort_code"))


def _sort_missing(row: Dict[str, Any]) -> bool:
    val = _sort_value(row)
    picked = bool(_ex(row).get("sort_pick") or row.get("sort_pick"))
    if not val or val.lower() in PSEUDO_SORT:
        return True
    return val.lower() in GENERIC_SORT and not picked


def _is_buy(row: Dict[str, Any]) -> bool:
    mt = _s(row.get("make_type"))
    if "外购" in mt or "buy" in mt.lower():
        return True
    if row.get("_selfmat") is True or row.get("_is_standard") is True:
        return True
    return _s(row.get("category")) in ("材料", "五金")


def _is_product(row: Dict[str, Any]) -> bool:
    kind = _s(row.get("kind")).lower()
    bom_level = _s(row.get("bom_level")).lower()
    row_type = _s(row.get("type")).lower()
    if kind in ("product", "project") or bom_level == "product" or row_type == "product":
        return True
    if row.get("_is_product_row"):
        return True
    # 旧解析行没有 kind/bom_level 时才用「level=1 且无 parent」兜底；
    # 已经明确是 part / material / assembly 的行不能被 level 数字误判成产品。
    if not kind and not bom_level and not row_type:
        return _s(row.get("level")) in ("1", "1.0") and not _s(row.get("parent"))
    return False


def _is_material(row: Dict[str, Any]) -> bool:
    kind = _s(row.get("kind"))
    if kind in ("mat", "material"):
        return True
    if kind in ("product", "project", "asm"):
        return False
    if row.get("is_material") is True or row.get("_selfmat") is True:
        return True
    if _s(row.get("type")).lower() == "material":
        return True
    return _s(row.get("category")) == "材料"


def _is_material_placeholder(row: Dict[str, Any]) -> bool:
    """缺材质占位行（名称是占位文本，不是真实物料）。

    它要补的是「物料/材质」，不是 ERP 编码：ERP 建档必须用真实物料名，
    拿“待补充物料”取号只会建出脏档。这里统一判一次，读接口/解析/弹窗共用。
    """
    if row.get("_mat_placeholder") is True:
        return True
    return _s(row.get("name")).startswith(("待补充物料", "待补材质"))


def _kind_of(row: Dict[str, Any]) -> str:
    """兼容解析行（无 kind）与树节点（有 kind）。

    解析行没有 kind 时按图面身份推：材料 / 产品 / 部件。外购叶子件即使没有
    _selfmat，也按材料行处理，避免再报规格/净尺寸/图号这些图纸件字段。
    """
    kind = _s(row.get("kind"))
    if kind in ("product", "project", "mat", "material", "asm", "part"):
        return "mat" if kind == "material" else kind
    if _is_product(row):
        return "product"
    if _is_material(row):
        return "mat"
    if _is_buy(row) and not (row.get("children") or []):
        return "mat"
    if _s(row.get("type")) in ("assembly", "asm") or row.get("children"):
        return "asm"
    return "part"


def needs_unit_price(row: Dict[str, Any]) -> bool:
    """只有材料 / 外购叶子件按采购单价计价。

    部件（part / asm）与产品行没有自己的采购价：它们的材料费由下级材料行汇总，
    不能因为 mat_detail.ok=False 就在缺口弹窗里让用户补单价。
    """
    return _kind_of(row) == "mat"


# ---- 本地物料库现价（2026-12-02）----------------------------------------
# ★ 用户实报「有现价了还需要一直补缺口」：弹窗徽标查 material_master 显示
#   「已有价」，缺口判定却只看 mat_detail.price / mat_detail.ok —— 有价也报缺，
#   补了价也不消失。判价统一以本地物料库现价为准：
#   · 新增材料接口（RmData_Inter）不传价格，本地价不会被 ERP 回写覆盖；
#   · 只读本地 material_master（一次 IN），不请求 ERP，符合「别重复拉数据」。
_PRICE_TTL = 120.0
_PRICE_CACHE: Dict[str, Tuple[float, float]] = {}


def _now_ts() -> float:
    import time
    return time.time()


def pricing_keys(row: Dict[str, Any],
                 md: Optional[Dict[str, Any]] = None) -> List[str]:
    """该行的全部计价候选键：材质/物料名 + ERP 物料编码（≥5 位）。

    ★ 2026-12-02（用户口径「统一口径，新增到 ERP 一样会修改我的物料库」）：
      material_master 里同一物料可能有两行——业务名一行（人工补价）、
      ERP 品号一行（单价表/同步按品号写价）。只认单键会把有价判成缺价；
      判价取全部候选键，任一键有价即算有价。
    """
    md = md if isinstance(md, dict) else {}
    buy = _is_buy(row)
    code = _s(row.get("erp_material_code"))
    out: List[str] = []
    for k in (_s(md.get("material")), _s(row.get("material")), code):
        if not k or k in ("0", "0.0") or k in out:
            continue
        if k == code and (not buy or len(k) < 5):
            continue                      # 短占位号（DB01 等）不当计价键
        out.append(k)
    return out


def _fill_prices(keys: Iterable[str]) -> int:
    """把缺失/过期的键批量取进缓存，返回本次查询的键数。"""
    ts = _now_ts()
    key_list = list(keys)
    miss = [k for k in key_list
            if k not in _PRICE_CACHE or ts - _PRICE_CACHE[k][1] > _PRICE_TTL]
    if not miss:
        return 0
    try:
        from business_logic.biz_material import price_map as _pm
        got = _pm(miss) or {}
    except Exception:                                        # noqa: BLE001
        return 0                      # 取价失败不写缓存，下次重试；判定仍走旧口径
    for k in miss:
        _PRICE_CACHE[k] = (float(got.get(k) or 0), ts)
    return len(miss)


def warm_prices(rows: Iterable[Dict[str, Any]],
                costs: Optional[Dict[str, Dict[str, Any]]] = None) -> int:
    """把本批计价键一次性取价进缓存（幂等，命中缓存不查库）。"""
    costs = costs or {}
    keys = set()
    for row in rows or []:
        if not isinstance(row, dict) or not needs_unit_price(row):
            continue
        node_key = _s(row.get("node_key"))
        part_no = _s(row.get("part_no"))
        cost = (costs.get(node_key) if node_key else None) \
            or (costs.get(part_no) if part_no else None) or {}
        keys.update(pricing_keys(row, _mat_detail(row, cost)))
    return _fill_prices(keys)


def has_unit_price(row: Dict[str, Any],
                   md: Optional[Dict[str, Any]] = None) -> bool:
    """该行是否已有价：mat_detail.price > 0，或任一计价键在本地物料库有价。"""
    md = md if isinstance(md, dict) and md else _mat_detail(row, None)
    try:
        if float(md.get("price") or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    keys = pricing_keys(row, md)
    if not keys:
        return False
    _fill_prices(keys)                      # 幂等：键都在缓存时不查库
    return any(float((_PRICE_CACHE.get(k) or (0.0, 0.0))[0] or 0) > 0 for k in keys)


def is_price_gap(row: Dict[str, Any], cost: Optional[Dict[str, Any]] = None,
                 md: Optional[Dict[str, Any]] = None) -> bool:
    """统一缺价判定：该算价、且没有任何现价。

    这是「要不要报物料单价缺口」的唯一入口——行级缺口、树节点、汇总都调它，
    避免再出现「页面显示已有价、后端还报缺」两套口径。
    """
    if not needs_unit_price(row):
        return False
    md = md if isinstance(md, dict) and md else _mat_detail(row, cost)
    if has_unit_price(row, md):
        return False
    gf = _cost_flags(row, cost)
    return bool(gf.get("missing_price") or md.get("ok") is False)


def _cost_flags(row: Dict[str, Any], cost: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cost = cost or {}
    gf = cost.get("gap_flags") if isinstance(cost.get("gap_flags"), dict) else {}
    if not gf:
        gf = row.get("gap_flags") if isinstance(row.get("gap_flags"), dict) else {}
    return gf


def _mat_detail(row: Dict[str, Any], cost: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cost = cost or {}
    md = cost.get("mat_detail")
    if isinstance(md, dict) and md:
        return md
    md = row.get("mat_detail")
    return md if isinstance(md, dict) else {}


def _pricing_key(row: Dict[str, Any], md: Dict[str, Any]) -> str:
    """BOM 行的计价物料键：材质/物料键优先，空时回退 ERP 物料编码。

    ★ 2026-11-30（test002 实报「填了单价又要处理缺口」）：
      09拉手 是外购件，material 列为空但 erp_material_code=004000163 已绑定，
      物料库该码有价 30；旧逻辑只认 material → 判缺价、单价框 key 也为空，
      用户填 30 后仍清不掉缺口。ERP 物料编码本就是物料库主键，外购行可直接作为
      计价键；短占位号（<5 位，如 DB01）仍不认。
    ★ 2026-12-02：候选键规则收敛到 pricing_keys，本函数只取首个键（补价框用）。
    """
    keys = pricing_keys(row, md)
    return keys[0] if keys else ""


def erp_code_context(rows: Iterable[Dict[str, Any]],
                     code_key: str = "erp_material_code",
                     checker=None) -> Dict[str, Any]:
    """批量回查 ERP 主档，返回「已查 / 查不到集合 / 错误」。

    ERP 不通时 checked=False：此时只能按空值判缺口，不能把全图非空号误报成缺口。
    checker 可注入（订单 BOM 体检/测试复用），默认走 biz_erp_material_save.code_exists2。
    """
    codes: List[str] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        code = _s(row.get(code_key))
        if code in ("0", "0.0"):
            code = ""
        if code and code.upper() not in codes:
            codes.append(code.upper())
    ctx = {"checked": False, "bad": set(), "codes": len(codes), "error": ""}
    if not codes:
        return ctx
    try:
        if checker is None:
            from business_logic.biz_erp_material_save import code_exists2 as checker
        found, checked = checker(codes)
        if checked:
            up = {_s(k).upper() for k in (found or {}).keys()}
            ctx["checked"] = True
            ctx["bad"] = {x for x in codes if x not in up}
    except Exception as e:                                       # noqa: BLE001
        ctx["error"] = "%s: %s" % (type(e).__name__, e)
    return ctx


def erp_code_state(row: Dict[str, Any], ctx: Optional[Dict[str, Any]] = None,
                   code_key: str = "erp_material_code") -> Tuple[bool, str, str]:
    """返回 (是否算缺口, 状态, 当前号)：空值 / ERP 主档查不到。"""
    ctx = ctx or {}
    code = _s(row.get(code_key))
    if code in ("0", "0.0"):
        code = ""
    if not code:
        return True, "empty", ""
    if ctx.get("checked") and code.upper() in (ctx.get("bad") or set()):
        return True, "not_found", code
    return False, "ok", code


def row_gap_items(row: Dict[str, Any], cost: Optional[Dict[str, Any]] = None,
                  erp_ctx: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """单行缺口清单（纯函数，不查库、不建树）。"""
    row = row if isinstance(row, dict) else {}
    cost = cost if isinstance(cost, dict) else {}
    gf = _cost_flags(row, cost)
    md = _mat_detail(row, cost)
    kind = _kind_of(row)
    buy = _is_buy(row)
    prod = kind in ("product", "project") or _is_product(row)
    out: List[Dict[str, Any]] = []

    def add(field: str, label: str, item_kind: str, src: str, **kw):
        item = {"field": field, "label": label, "kind": item_kind, "src": src}
        item.update(kw)
        out.append(item)

    # 产品行：补分类 + 校验 ERP 编号（★ 2026-12-01 用户口径「产品缺编号也要提示出来」）；
    # 材料/单价/规格/数量仍由子件汇总，不在产品行逐字段补。
    if prod:
        if _sort_missing(row):
            add("sort_code", "ERP 分类", "select", "erp")
        code_gap, code_state, cur_code = erp_code_state(row, erp_ctx)
        if code_gap:
            add("erp_material_code", "ERP 编码", "erp_code", "erp",
                code_state=code_state, cur_code=cur_code,
                ph=("填 ERP 编码" if code_state == "empty"
                    else "ERP 主档查不到，需选历史"))
        return out

    # 部件 / 材料行校验编码：空值 = 未取号；有号但 ERP 查不到 = 待建档/失效。
    # 缺材质占位行例外：没有真实物料名，ERP 编码不是它能补的字段。
    _ph = _is_material_placeholder(row)
    code_gap, code_state, cur_code = erp_code_state(row, erp_ctx)
    if not _ph and code_gap:
        add("erp_material_code", "ERP 编码", "erp_code", "erp",
            code_state=code_state, cur_code=cur_code,
            ph=("填 ERP 编码" if code_state == "empty"
                else "ERP 主档查不到，需选历史"))

    if _ph:
        # ★ 2026-12-01（BTT1174 实报「待补充物料仍显示待确认 erp_material_code」）：
        #   占位行缺的是材质/物料，必须作为「缺物料」进缺口面板，用户才能选真实物料；
        #   旧逻辑把它整个排除后，行上仍挂着 ERP withheld，变成“统计 0 行但表格有缺口”。
        # ★ 用户已确认「待补充物料也是一个材料」并已完成 ERP 建档（编码非空）：
        #   此时它不再是缺材质行，不再显示物料缺口。
        _ph_code = _s(row.get("erp_material_code") or row.get("material_code"))
        if not _ph_code:
            add("material", "物料", "material", "bom", short="物料",
                ph="点此选择物料库（外购件按件计价）")

    # 部件 / 自制部件 / 外购件要分类；材料行走 ERP 物料档编码，不逐行填。
    if _sort_missing(row) and kind not in ("mat", "material") and not row.get("is_material"):
        add("sort_code", "ERP 分类", "select", "erp")

    # ★ 2026-12-02（用户实报「有现价了还需要一直补缺口」）：
    #   有本价（mat_detail.price 或本地物料库现价）就不是单价缺口——
    #   不弹单价框、不计入缺口数；真实缺失（单位换算/物料匹配）仍走下面的分流。
    if is_price_gap(row, cost, md):
        _reason = _s(md.get("reason"))
        _mat_key = _pricing_key(row, md)
        # ★ 2026-11-30（test002 实报「补了单价还报缺」）：10五金底脚物料库
        #   30 元/套，但 BOM 行按「个」用；真实缺口是采购单位/换算，不是单价。
        #   旧逻辑一律塞「物料单价」，用户补 30 也永远清不掉。这里换成
        #   「采购单位」下拉，让用户把本行口径落到物料库的计价单位上。
        if ("用量" in _reason or "换算" in _reason):
            add("__conversion__", "单位换算", "factor", "bom",
                key=_mat_key,
                mat_name=_s(row.get("_mat_disp") or md.get("material")
                            or row.get("material") or _mat_key),
                from_unit=_s(md.get("from_unit") or md.get("usage_unit")
                             or row.get("usage_unit")),
                to_unit=_s(md.get("to_unit") or md.get("purchase_unit")
                           or row.get("purchase_unit")),
                factor=md.get("factor"))
        else:
            mat_name = _s(row.get("_mat_disp") or row.get("material")
                          or md.get("material") or _mat_key)
            add("__price__", "物料单价", "price", "price", short="单价",
                key=_mat_key,
                cur=md.get("price"), mat_name=mat_name,
                unit=_s(md.get("purchase_unit") or md.get("usage_unit")))

    if kind and kind != "product":
        no_cost = bool(gf.get("missing_price") or gf.get("cost_missing"))
        # ★ 2026-12-01（用户口径「部件缺材质不算缺口，不需要填」）：
        #   自制部件的「材质」是可选的图面信息，不能因为空着就挡 BOM 保存/推送；
        #   只有外购件缺采购物料键时才提示选物料。
        _mat_key = _pricing_key(row, md)
        if buy and not _mat_key and no_cost:
            add("material", "物料", "material", "bom", short="物料",
                ph="点此选择物料库（外购件按件计价）")

        # 图纸件字段：外购件不需要规格/净尺寸/图号/模板。
        if (not buy) and (not prod) and kind in ("part", "asm"):
            if not _s(row.get("spec")):
                add("spec", "规格", "text", "bom", ph="如 900×490×18")
            for fld, label in (("net_l", "净长"), ("net_w", "净宽"), ("net_h", "净高")):
                if row.get(fld) in (None, "", 0, 0.0):
                    add(fld, label, "num", "bom", short=label, ph="mm")
            if not _drawing_value(row):
                add("drawing_no", "图号", "text", "bom", short="图号",
                    ph="图纸标题栏图号")

        if row.get("qty") in (None, "", 0, 0.0):
            add("qty", "数量", "num", "bom", ph="件数")
        if row.get("usage") in (None, "", 0, 0.0):
            add("usage", "用量", "num", "bom", ph="用量")
        if not _s(row.get("usage_unit")):
            add("usage_unit", "用量单位", "text", "bom", short="单位",
                ph="piece / m2 / kg")

        if kind in ("asm", "part") and not buy:
            if not _s(row.get("bom_template_code")):
                add("bom_template_code", "BOM 模板", "text", "bom",
                    short="模板", ph="模板编号（如 tymb）")
    return out


def apply_row_gaps(rows: Iterable[Dict[str, Any]],
                   costs: Optional[Dict[str, Dict[str, Any]]] = None,
                   erp_ctx: Optional[Dict[str, Any]] = None,
                   code_key: str = "erp_material_code",
                   force_erp: bool = False) -> Dict[str, Any]:
    """把统一缺口写回每一行，返回同口径统计（解析落库 / 树接口共用）。

    ★ 2026-11-27（用户实报「一次性保存 146 秒」）：
      **默认 force_erp=False，缺口判定不请求 ERP 主档**。需要远端校验的调用方
      （订单 BOM 复核）应显式传 force_erp=True，或直接调 erp_code_context。
      保存/树读取是本地命令/查询路径，不能把 20s×重试的远端 I/O 塞进来。
    """
    costs = costs or {}
    row_list = [r for r in (rows or []) if isinstance(r, dict)]
    if erp_ctx is None and force_erp:
        erp_ctx = erp_code_context(row_list, code_key=code_key)
    erp_ctx = erp_ctx or {}
    warm_prices(row_list, costs)          # 一次批量取本地价，避免逐行查库

    summary = {"version": GAP_RULES_VERSION, "rows": len(row_list),
               "gap_rows": 0, "gap_fields": 0, "missing_price": 0,
               "missing_erp": 0, "erp_checked": bool(erp_ctx.get("checked")),
               "erp_error": _s(erp_ctx.get("error"))}
    for row in row_list:
        node_key = _s(row.get("node_key"))
        part_no = _s(row.get("part_no"))
        cost = (costs.get(node_key) if node_key else None) \
            or (costs.get(part_no) if part_no else None) or {}
        gf = _cost_flags(row, cost)
        code_gap, _, _ = erp_code_state(row, erp_ctx, code_key=code_key)
        if _is_material_placeholder(row):
            code_gap = False          # 占位行缺材质，不制造 ERP 编码缺口
        flags = {
            "missing_price": is_price_gap(row, cost),
            # ★ 2026-12-01：产品行缺编号也计入缺口统计。
            "missing_erp": bool(code_gap),
            "cost_missing": bool(not cost or gf.get("cost_missing")),
        }
        gaps = row_gap_items(row, cost, erp_ctx)
        row["gap_flags"] = flags
        row["gap_fields"] = gaps
        row["gap_reason"] = (_s((cost.get("mat_detail") or {}).get("reason")
                                or row.get("gap_reason") or "缺物料单价")
                             if flags["missing_price"] else
                             ("缺材质（图纸未声明）"
                              if _is_material_placeholder(row) else ""))
        row["gap_rules"] = GAP_RULES_VERSION
        summary["gap_rows"] += 1 if gaps else 0
        summary["gap_fields"] += len(gaps)
        summary["missing_price"] += 1 if flags["missing_price"] else 0
        summary["missing_erp"] += 1 if flags["missing_erp"] else 0
    return summary
