# -*- coding: utf-8 -*-
"""BOM 行身份：结构部件的**唯一**判定实现（2026-11-11 代码审查收口）。

两个「部件」不是同一个概念，别再混用
------------------------------------
1. **结构部件（本模块负责）**：树里被其它行的 `parent` 指向的行 → 它在树中
   是一个 `type='assembly'` 的中间节点。判据只有一条：**有没有子行指向它**。
   用于 `/api/cad_parse_parts/tree` 的 kind 推断、以及前端树分组。

2. **计价部件（`backend/bom_tree._build_product_tree._is_asm_row`）**：这行
   在估价时不参与几何量算（用量 1:1、材料费由下属累加）。它还要看
   「在不在 assemblies 表里」「规格/材质/几何是否全空且单位是套/组/总成」，
   因为判错会**直接改钱**。

审查时曾把二者当成「同一概念的两套实现」，建议合并 —— 那是错的：
`cad_parse_parts` 从不存装配行，`_is_asm_row` 的硬证据分支在真实库上恒为 0 命中，
但它服务的是计价而非树形；若强行让计价也认「父引用」，会把大量真板件判成
部件、材料费归零。正确做法是**概念分名 + 结构计算共用一份实现**。

铁律：`node_type` 全库 893/893 是 'P'，禁止用它推部件；
`make_type` / `sort_code` 前缀是另外两套口径，也不许用来推结构部件。
"""
from __future__ import annotations

__all__ = ["referenced_parent_keys", "mark_structural_assemblies", "KEY_FIELDS",
           "PRODUCT_BODY_NAMES", "is_product_body_name", "fold_product_body",
           "PRODUCT_DEFAULT_PROCESS", "normalize_product_processes",
           "product_process_names", "is_bought_row", "purchased_leaf_material_ids",
           "promote_bought_leaf_materials"]

# 一个父键可能落在哪一列上（与前端 buildBomTreeFromBackend 的匹配键一致）
KEY_FIELDS = ("part_no", "node_key", "name")

# ★ 2026-11-23（用户口径「其实柜体就是产品，取消这个隐式新增的柜体」）：
#   「柜体」不是产品下面的另一级部件，它就是产品本体。只在**装配行自己带
#   _is_product_body / _synthetic_body / bom_level=product** 时折叠；真实的
#   「上柜 / 下柜 / 吊柜」等分段部件不在此列，绝不按名字一刀切。
PRODUCT_BODY_NAMES = ("柜体", "柜身", "主柜")


def is_product_body_name(name):
    """是否是「产品本体」装配名（柜体/柜身/主柜）。"""
    return _clean(name) in PRODUCT_BODY_NAMES


def fold_product_body(parts, assemblies, log=None):
    """把隐式产品本体装配（柜体）折叠进产品，返回被改挂的子件行数。

    只处理同时满足以下条件的唯一装配行：
      · 名称是 PRODUCT_BODY_NAMES；
      · 自己带 `_is_product_body` / `_synthetic_body` / `bom_level=product` 证据；
      · 本图只有一个产品根行（多产品图不猜）。
    折叠后：删除该装配行，所有 parent 指向它的部件改为产品直属（parent 空），
    于是树里只剩「产品 → 板件」，不会再出现产品和柜体两行同尺寸。
    """
    if not isinstance(parts, list) or not isinstance(assemblies, list):
        return 0
    product_rows = [p for p in parts if isinstance(p, dict) and p.get("_is_product_row")]
    if len(product_rows) > 1:
        return 0
    body_rows = []
    for a in assemblies:
        if not isinstance(a, dict) or not is_product_body_name(a.get("name")):
            continue
        if (a.get("_is_product_body") or a.get("_synthetic_body")
                or str(a.get("bom_level") or "").strip() == "product"):
            body_rows.append(a)
    if len(body_rows) != 1:
        return 0
    body = body_rows[0]
    body_name = _clean(body.get("name"))
    kids = [p for p in parts
            if isinstance(p, dict) and _clean(p.get("parent")) == body_name]
    assemblies.remove(body)
    for p in kids:
        p["parent"] = ""
        if "source" in p:
            p["source"] = ""
        p["_product_body_folded"] = True
    if log is not None:
        log.append("[cad·结构] 柜体就是产品：删除隐式「%s」装配，%d 个直属件改挂产品"
                   % (body_name, len(kids)))
    return len(kids)


def _clean(v):
    return str(v or "").strip()


# ★ 2026-11-25（用户口径「工序只能从规则出来」）：
#   产品默认工序只认 craft_rules 的 all_product_type 规则；规则没配就留空。
#   `PRODUCT_DEFAULT_PROCESS` 仅保留常量名做兼容，不再当兜底值使用。
#   ★ 2026-11-26 用户口径「判定规则里把入库工序批量换成包装」：常量同步为「包装」。
PRODUCT_DEFAULT_PROCESS = "包装"
_PART_ONLY_PROCESSES = frozenset({
    "开料", "下料", "裁板", "切割", "激光切割", "封边", "排钻", "钻孔",
    "打孔", "铣孔", "落料", "冲压", "锯切", "剪切",
})


def normalize_product_processes(processes=None):
    """产品行工序唯一入口：只返回 craft_rules 命中的产品工序（可多道）。

    ★ 2026-11-25（用户口径「三个字段只能从规则出来，其他入口代码都得删除」）：
      入参 processes 只保留签名兼容，不再参与计算 —— 板件继承工序、
      解析器硬塞的「入库」、人工旧值都不再作为产品工序来源。
    """
    try:
        from business_logic.bom_rules import match_process_rules, default_product_process_name
        # ★ 2026-11-25c：_match_type_rule 需要名称才能走通配匹配；
        #   之前只传 _is_product_row 会返回空，产品行被误判成无工序。
        _ps = match_process_rules({"_is_product_row": True, "name": "产品"}) or []
        if not _ps:
            _name = default_product_process_name()
            _ps = [{"name": _name, "times": 1}] if _name else []
        return [{"name": str((p or {}).get("name") or "").strip(),
                 "times": max(1, int((p or {}).get("times") or 1))}
                for p in _ps if str((p or {}).get("name") or "").strip()]
    except Exception:                                        # noqa: BLE001
        return []


def product_process_names(processes):
    """产品行工序的 DB 写法：只要名称，默认带「入库」（规则可改）。"""
    return [e["name"] for e in normalize_product_processes(processes)]


def _is_material_row(r):
    """材料行的唯一口径（与 `_count_rows` / `_kind` 一致）：extra_json.category=='材料'
    或 `_selfmat` / `_mat_placeholder` 标记。**不看** node_type / make_type。"""
    if str(r.get("kind") or "").strip() == "mat":
        return True
    ex = r.get("_ex")
    if not isinstance(ex, dict):
        raw = r.get("extra_json")
        if raw:
            try:
                import json as _json
                ex = _json.loads(raw) if isinstance(raw, str) else raw
            except Exception:                                # noqa: BLE001
                ex = {}
        else:
            ex = {}
    if isinstance(ex, dict):
        if str(ex.get("category") or "").strip() == "材料":
            return True
        if ex.get("_selfmat") or ex.get("_mat_placeholder"):
            return True
    return False


BOUGHT_MAKE_TYPES = ("外购", "外购件", "客户提供", "客户提供件", "外协")


def is_bought_row(r):
    """是否是采购回来的行（外购 / 客户提供 / 标准件）。

    ★ 2026-11-26（用户口径「外购材料得改成叫材料，不是选部件而是选材料」）：
      采购件的业务身份是「材料」，不是「部件」。这里只判采购属性，不判
      树结构；是否有子行由 `purchased_leaf_material_ids()` 统一排除。
    """
    if not isinstance(r, dict):
        return False
    return (_clean(r.get("make_type")) in BOUGHT_MAKE_TYPES
            or r.get("_is_standard") is True)


def purchased_leaf_material_ids(rows, include_material=False):
    """返回「采购叶子行」的 id 集合；这些行在解析/读树时应按材料处理。

    只改身份，不猜结构：
      · 外购 / 客户提供 / 标准件；
      · 本文件里没有其它行 parent 指向它（有子行 = 结构部件，保持部件）；
      · 已经是材料（category=材料/原材料、_selfmat、_mat_placeholder）的默认不重复标；
      · 产品行 / 装配行不标。

    include_material=True 时**也返回已经是 category=材料 的采购叶子**。
    ★ 2026-12-01（BTT1174 存量行）：改身份是幂等的，但「按明细数量锁用量」必须
      对存量材料行同样生效，否则二次保存时 promote 跳过它们，piece 用量又被面积覆盖。
    """
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    parents = referenced_parent_keys(rows, ignore_parent_of_material=False)
    out = set()
    for r in rows:
        if not is_bought_row(r):
            continue
        if r.get("_is_product_row") or _clean(r.get("kind")) in ("product", "asm"):
            continue
        if r.get("_selfmat") is True or r.get("_mat_placeholder") is True:
            continue
        ex = r.get("_ex")
        if not isinstance(ex, dict):
            raw = r.get("extra_json")
            ex = raw if isinstance(raw, dict) else {}
        cat = _clean(r.get("category")) or _clean((ex or {}).get("category"))
        if cat in ("材料", "原材料") and not include_material:
            continue
        if any(_clean(r.get(k)) in parents for k in KEY_FIELDS):
            continue
        out.add(id(r))
    return out


def promote_bought_leaf_materials(rows):
    """把采购叶子行原地标成 `category=材料`，返回改写行数（幂等）。

    ★ 解析落库、读树、建树三处共用这一份判定；禁止在各调用点再写一套
      make_type/category 判断。已改过的行 category=材料，重复调用不会增加。
    """
    ids = purchased_leaf_material_ids(rows, include_material=True)
    changed = 0
    # ★ 2026-12-01（BTT1174 实报「0.0001 平方」）：落库前单位已归一成编号
    #   （个 → piece），旧逻辑只给中文「件/个」锁用量，漏掉 piece；随后
    #   compute_part_usage 把 1/4"x9.7x15 当板面积算成 0.0001 m²，数量/用量全被覆盖。
    #   采购叶子（无子行的外购/标准件）的明细表数量就是用量，与单位无关：
    #   有数量就原样锁住；几何量算只服务 _selfmat 派生材料行（本函数已排除）。
    for r in (rows or []):
        if not isinstance(r, dict) or id(r) not in ids:
            continue
        # ★ 2026-11-27（BTT1174 实测）：拉帽/管塞在明细表是「8 件、2 件」，
        #   身份改成材料后 compute_part_usage 会把 1/4"x9.7x15 当板面积算成
        #   0.0001 m²，树里显示数量 0。采购叶子的明细表数量就是用量，保留原数量/
        #   原单位并锁住；几何量算只服务 _selfmat 派生材料行（不在本函数范围内）。
        _u = _clean(r.get("unit") or r.get("usage_unit") or r.get("purchase_unit") or "")
        _q = r.get("qty") if r.get("qty") not in (None, "") else r.get("usage")
        # ★ 2026-12-01（用户实报「方管用量 0.0008 平方」）：明细表「成品用料」里的
        #   2022 是下料长度（mm），不是截面积。管/棒/型材类采购叶子行必须按
        #   下料长度折成米作为用量；仍保留明细表件数作为数量，不再拿包围盒面积
        #   冒充平方。没有下料长度的普通采购叶子照旧按件数锁定。
        _cut = 0.0
        try:
            from common.net_dims import _cut_length_of as _cl
            _cut = float(_cl(r) or 0.0)
        except Exception:                                      # noqa: BLE001
            _cut = 0.0
        _linear = False
        try:
            from business_logic.biz_part_type import linear_type_word as _ltw
            _linear = bool(_ltw(r.get("name")) or _ltw(r.get("part_type")))
        except Exception:                                      # noqa: BLE001
            _linear = any(w in str(r.get("name") or "") for w in ("管", "棒", "型材", "角钢", "钢缆"))
        if _cut > 0 and _linear:
            _mul = 1.0
            try:
                _mul = float(_q) if _q not in (None, "") else 1.0
            except (TypeError, ValueError):
                _mul = 1.0
            r["usage"] = round(_cut / 1000.0 * max(_mul, 0.0), 4)
            r["usage_unit"] = "m"
            r["usage_locked"] = 1
            if not r.get("cut_length"):
                r["cut_length"] = _cut
            if not r.get("cut_length_raw"):
                r["cut_length_raw"] = ("%g" % _cut)
        elif _u and _q not in (None, ""):
            r["usage"] = _q
            r["usage_unit"] = _u
            r["usage_locked"] = 1
            # 标记为「明细数量自动锁」，不是人工锁：判定规则显式选了口径时可以覆盖。
            r["_qty_src"] = "detail"
        ex = r.get("_ex")
        if not isinstance(ex, dict):
            ex = {}
        raw = r.get("extra_json")
        if not isinstance(raw, dict):
            raw = {}
        _was_material = (_clean(r.get("category")) in ("材料", "原材料")
                         or _clean(ex.get("category")) in ("材料", "原材料")
                         or _clean(raw.get("category")) in ("材料", "原材料"))
        r["category"] = "材料"
        if isinstance(r.get("_ex"), dict):
            r["_ex"]["category"] = "材料"
        if isinstance(r.get("extra_json"), dict):
            r["extra_json"]["category"] = "材料"
        if not _was_material:
            changed += 1
    return changed


def referenced_parent_keys(rows, key_fields=KEY_FIELDS, ignore_parent_of_material=True):
    """返回「被其它行 parent 指向、且本表内确实有一行能解析到」的键集合。

    · 只收集 parent 的非空值，不猜、不补、不按前缀推断；
    · 同时返回键集合，调用方可自行决定如何用它（判 kind / 建隐式节点 / 统计）。

    ★ 2026-11-12 实测回归（275G11C18 `{part:4}` → `{mat:4, asm:4}`）：
      **派生材料行的 parent 是「所属部件」,不是树上的父子从属**。它的 parent 一旦
      参与收集，宿主部件就被「有子行指向」判成结构部件(asm) → 4 个真板件全被标
      asm、计价材料费归零。所以默认**排除材料行发出的 parent**（`ignore_parent_of_material`）。
      注意只排除「材料行 → parent」这一个方向：别人指向材料行时该材料行也不会被升级
      （`mark_structural_assemblies` 的 skip_kinds 兜住），两者互补。
    """
    parents = set()
    own_keys = set()
    for r in (rows or []):
        if ignore_parent_of_material and _is_material_row(r):
            pass                      # 材料行不作为「子」提供父子关系
        else:
            v = _clean(r.get("parent"))
            if v:
                parents.add(v)
        for k in key_fields:
            v = _clean(r.get(k))
            if v:
                own_keys.add(v)
    return parents & own_keys


def mark_structural_assemblies(rows, kind_key="kind", mat_kind="mat",
                               asm_kind="asm", skip_kinds=("mat", "product")):
    """把「有子行指向」的非材料行标成结构部件（原地改写 rows，返回被改的行数）。

    · 材料行（派生材料）不升级 —— 它们是叶子；
    · 产品行不升级 —— 产品由上层按前缀分组产出；
    · 其余行只要自身 part_no / node_key / name 任一命中父键集合就升级。
    """
    referenced = referenced_parent_keys(rows)
    if not referenced:
        return 0
    changed = 0
    for r in (rows or []):
        if r.get(kind_key) in skip_kinds:
            continue
        for k in KEY_FIELDS:
            if _clean(r.get(k)) in referenced:
                r[kind_key] = asm_kind
                changed += 1
                break
    return changed
