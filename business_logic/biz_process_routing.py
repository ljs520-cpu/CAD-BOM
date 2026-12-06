# -*- coding: utf-8 -*-
"""biz_process_routing —— 工艺路线 / 工序推断（⑦ 业务逻辑区）。

阶段二（2026-10-15）：**正文已从 backend/engine_bom.py 迁入本模块**。
引擎内保留同名「薄包装」入口（同签名/同行为），调用方无感。
本模块**不再**向引擎做属性转发（已无未迁入属性），故不会重复加载引擎副本。

业务逻辑链（四段）
------------------
[输入]     产品/部件工序路线主辅表 + 部件特征
[业务规则] _ai_proc_filter 去伪工序（"外购/采购"非工序）、_proc_stage 阶段归位、
           _proc_base_name 基础名归并
[核心计算] 工序 × times × 单价 汇总；_rebalance_stage_processes 阶段再平衡
[输出]     processes 列表 + 人工费

依赖注入（引擎侧入口传入，避免按中文名 import 引擎得到第二份副本）
--------------------------------------------------------------------
· config    ：CONFIG（seed_routing / erp / process_templates / process_batch_thresholds）
· bad       ：引擎的 _NOT_A_PROCESS（伪工序黑名单；被引擎多处引用，故以本模块为准 + 引擎别名导入）
· norm_name ：引擎的 _norm_name（名称归一；被引擎多处使用，未迁入本模块，故注入）

源函数映射（现 backend/engine_bom.py 行号）
--------------------------------------
_row_qty L983 · _batch_threshold L995 · _is_die_family L1011 · _ai_proc_vocab L1026 ·
_proc_base_name L1054 · _ai_proc_known L1059 · _ai_proc_filter L1072 · _proc_template L1132 ·
_proc_stage L1194 · _rebalance_stage_processes L1206 · _apply_process_rules L1347 · _PROC_PARAM_RE L7976
（ProcessDB 类 L7979 / process_db L2723 / reset_process_db L2737 /
  backfill_process_from_children L10684 仍留引擎，因与 MaterialDB / 计价链路强耦合，
  留待后续批次。）
"""

import re

from business_logic import bom_rules as _bom_rules


# ============ 输入 / 业务规则（工序黑名单 · 模板词表 · 阶段归位）============
# 伪工序黑名单：模型常把「状态词」当工序写回来，写进去会污染加工费（按工序查工时）。
# 2026-10-13 补「物流/仓储」类——实跑出现过把「入库」当工序写进圆棒。
_NOT_A_PROCESS = {"外购", "采购", "外协", "成品", "标准件", "无", "无工序", "-", "--",
                  "n/a", "na", "none", "null",
                  "入库", "出库", "入仓", "出仓", "库存", "仓储", "存货",
                  "来料", "领料", "发料", "待入库", "入库检验"}


# ── 按「使用模式/件类」自动生成工序模板（2026-10-13 用户口径） ──
# 为什么要取代 VLM 猜工序：实跑证据 —— 圆棒 FBSA2A24001-3-2-2 明细栏备注写的是
# 「借图」，这张 DWG 根本没有它的部件图，也没有「工艺路线」栏（只有技术要求）。
#   模型没有依据，只能编出「入库」这种物流词。工业口径是：**件类 + 材料 + 特征 → 标准工艺路线**。
# ★ 2026-11-25（用户口径「这三个字段的入口只能从这个规则出来」）：
#   旧件类工序模板（LEGACY_PROC_RULES / LEGACY_PROC_DEFAULT）已从 bom_rules 删除，
#   本模块不再保留兼容别名；工序一律走 match_process_rules 的规则数据。
_PROC_FINISH = ("表面处理", "喷涂", "喷塑", "阳极氧化", "电镀", "抛光", "封边")
# ★ 用量 → 开不开模具（2026-10-13 用户口径「按用量/模具自动生成工序」）：
#   模具一次性投入大、摊销后单件便宜；激光不用模具但单件工时长 —— 这是加工费差异最大的一步。
#   低于阈值走激光/数控，达到阈值改走模具冲压。阈值按件类分档，CONFIG 里可覆盖（车间口径不同不改代码）。
_BATCH_THRESHOLDS = {"板件": 300, "型材": 500, "default": 300}
_DIE_KEYS = ("板", "片", "垫", "盖", "面板", "底板", "隔板", "挡板", "支架", "托架")


# ── AI 输出收口（2026-10-14）────────────────────────────────────────────────
# 白名单 = 【工序库 routing_detail】+【工艺模板词表】。为什么以工序库为准：
#   加工费是按工序名查 routing_detail 计价/工时的 —— 库里没有的工序名本来就
#   算不出钱，写进 BOM 只会污染「工序」列并让人工复核白跑一趟。
_AI_PROC_EXTRA = ("投料", "组装", "总装", "试装", "包装", "机加工", "激光打标", "涂装")
# 平面毛坯图（下料图=切割用毛坯，展开图=拆平后的料片）——这两类图上不可能有折弯/焊接
_AI_FLAT_KEYS = ("下料图", "展开图")
_AI_BEND_WORDS = ("折弯", "焊接")
_AI_PROC_VOCAB = None


# ---------- 2026-10-14：工序按加工阶段归位（父子「下料对」）----------
# 用户口径：316L板 --激光切割+钻孔--> 立柱板下料图 --去毛刺--> 立柱板1
#           --表面处理拉纹320#+激光打标--> 完工。
# 即下料工序挂下料件、后处理工序挂成品件，不能全堆在成品上（ERP 派工会错）。
_STAGE_CUT_PROC = {"激光切割", "钻孔", "开料", "下料", "落料", "冲压", "锯切", "剪切",
                   "等离子切割", "水刀切割", "冲孔", "裁板", "切割", "开槽"}
_STAGE_FIN_PROC_KEYS = ("去毛刺", "表面处理", "拉纹", "拉丝", "打标", "喷涂", "喷粉",
                        "阳极氧化", "氧化", "电镀", "抛光", "钝化", "磷化", "清洗",
                        "印刷", "丝印", "烤漆", "喷油")
_BLANK_SUFFIX_RE = re.compile(r"(下料图|下料件|下料|毛坯|落料图|落料件)$")

# 工序名里的工艺参数分隔符（"表面处理短纹320#" → "表面处理短纹"）
_PROC_PARAM_RE = re.compile(r"[#＃]")


# ============ 核心计算（工序模板生成 · 阶段归位 · 白名单过滤）============
def _row_qty(row):
    """用量（件）：qty → usage → quantity；取不到按 1 件（最保守 → 不开模）。"""
    for k in ("qty", "usage", "quantity"):
        try:
            v = float(str(row.get(k) or 0))
            if v > 0:
                return v
        except Exception:                                  # noqa: BLE001
            continue
    return 1.0


def _batch_threshold(row, config=None):
    """该件的开模阈值（CONFIG["process_batch_thresholds"] 可覆盖）。"""
    _cfg = (config or {}).get("process_batch_thresholds") or {}
    _nm = str(row.get("name") or "")
    for k, v in _BATCH_THRESHOLDS.items():
        if k != "default" and k in _nm:
            try:
                return float(_cfg.get(k, v))
            except Exception:                              # noqa: BLE001
                return float(v)
    try:
        return float(_cfg.get("default", _BATCH_THRESHOLDS["default"]))
    except Exception:                                      # noqa: BLE001
        return float(_BATCH_THRESHOLDS["default"])


def _is_die_family(s):
    return any(k in s for k in _DIE_KEYS)


def _ai_proc_vocab(config=None):
    """允许 AI 写的工序名全集（工序库 + 模板词表 + 通用动作词），结果缓存。"""
    global _AI_PROC_VOCAB
    if _AI_PROC_VOCAB is not None:
        return _AI_PROC_VOCAB
    _cfg = config or {}
    _v = set()
    # 工序词表也从规则取（规则里 process 范围的 standard_processes 是唯一真源）
    try:
        for _rule in _bom_rules._craft_rows("process"):
            _v.update(_bom_rules._craft_procs(_rule))
    except Exception:                       # noqa: BLE001
        pass
    _v.update(_PROC_FINISH)
    _v.update(_AI_PROC_EXTRA)
    for _r in (_cfg.get("seed_routing") or []):
        _n = str((_r or {}).get("proc_name") or "").strip()
        if _n:
            _v.add(_n)
    try:                                    # 工序库为准（DB 不可用时退回静态词表，不硬失败）
        from sqlalchemy import create_engine, text
        with create_engine((_cfg.get("erp") or {})["connection"]).connect() as _c:
            for _r in _c.execute(text("SELECT DISTINCT proc_name FROM routing_detail")):
                _n = str(_r[0] or "").strip()
                if _n:
                    _v.add(_n)
    except Exception:                       # noqa: BLE001
        pass
    _AI_PROC_VOCAB = sorted(x for x in _v if x)
    return _AI_PROC_VOCAB


def _proc_base_name(s):
    """工序名去工艺参数：「表面处理短纹320#」→「表面处理短纹」（与 ProcessDB._lookup 同口径）。"""
    return _PROC_PARAM_RE.split(str(s or "").strip())[0].strip()


def _ai_proc_known(s):
    """该工序名是否已知：白名单里有，或白名单某词是它的前缀（≥2 字，容「卷圆/折弯」这类带分隔符的）。"""
    _b = _proc_base_name(s)
    if not _b:
        return False
    # 2026-10-16 修（HLBT15 img 解析复盘实锤）：原实现直读模块全局 _AI_PROC_VOCAB，
    #   初值 None → `in None` 抛 TypeError。img/vlm 路径没有 _ai_read_frames 预热白名单
    #   （cad 路径有），_ai_supplement_bom → _ai_proc_filter → 本函数必崩，
    #   阶段③ 170s 的补缺成果全废（异常被外层吞成一行摘要）。改为走懒加载器。
    _vocab = _ai_proc_vocab()
    if _b in _vocab:
        return True
    for _w in _vocab:
        if len(_w) >= 2 and _b.startswith(_w):
            return True
    return False


def _ai_proc_filter(procs, bad=None, log=None, tag="", name=""):
    """剔除伪工序 + 白名单外的编造词 + 平面毛坯图上的折弯/焊接；返回 (保留, 被剔除)。

    name：该件的名称。含「下料图/展开图」时额外剔除 折弯/焊接 ——
    这两类图在制图语义上就是平面毛坯，折弯是它的下一道工序，挂在这儿会把加工费算重。"""
    _bad = bad or _NOT_A_PROCESS
    _flat = any(k in str(name or "") for k in _AI_FLAT_KEYS)
    _keep, _drop = [], []
    for _x in procs or []:
        _s = str(_x or "").strip()
        if not _s or _s in _bad or _s.lower() in _bad:
            continue
        if _flat and any(b in _s for b in _AI_BEND_WORDS):
            _drop.append(_s + "（下料图/展开图不折弯不焊接）")
            continue
        if _ai_proc_known(_s):
            if _s not in _keep:
                _keep.append(_s)
        else:
            _drop.append(_s)
    if _drop and log is not None:
        log.append("[AI读图%s] 工序白名单外已剔除：%s（库里没有该工序，写了也算不出加工费）"
                   % (tag, "、".join(_drop[:8])))
    return _keep, _drop


def _type_rule_route(row):
    """部件类型规则里的工序归属（与「部件类型」同表配置，规则页可编辑）。

    ★ 2026-11-21（用户口径「工序归属规则一样的，应该做在一起」）：
      原来工序路线在这里又硬编码了一张 _PROC_RULES 表（件类关键词 → 工序），
      与规则页的「部件类型规则」是同一类东西却分三处维护。现在先查类型规则：
      命中就用它配的工序；外购件（purchase）返回 [] 表示不加工；
      没命中才回落到下面的内置表（保留给规则里没覆盖的件类）。
    """
    try:
        from business_logic.bom_rules import match_part_type_rule
        _a = match_part_type_rule(row)
    except Exception:                                   # noqa: BLE001
        return None
    if _a is None:
        return None
    if _a.get("purchase"):
        return []
    _p = _a.get("standard_processes") or []
    return [str(x).strip() for x in _p if str(x).strip()] or None


def _proc_template(row, config=None):
    """工序模板唯一入口：只读 craft_rules 的 match_process_rules。

    ★ 2026-11-25（用户口径「这三个字段的入口只能从这个规则出来」）：
      旧实现里的 `_PROC_DEFAULT`、`match_legacy_process_template`、模具/特征插值
      全是规则之外的入口，已全部删除。规则没命中就返回 []（页面留空 / 缺口提示），
      不再按件类关键词兜底、也不再凭图面特征补「折弯/钻孔」等工序。
    """
    try:
        _ps = _bom_rules.match_process_rules(row)
    except Exception:                                          # noqa: BLE001
        return []
    return [str((p or {}).get("name") or "").strip() for p in (_ps or [])
            if isinstance(p, dict) and str(p.get("name") or "").strip()]


def _proc_name_of(x):
    """工序条目取**名称**：兼容 "下料" 与 {"name":"下料","times":2} 两种写法。

    ★ 口径来源（2026-11-23 审查）：工序序列有两种真实形状 ——
      · cad_parse_parts.processes_json 旧数据是纯字符串数组（debug 备份实测 ["开料","激光切割"]）；
      · backend/bom_process.py:backfill_process_from_children 写 [{"name": 动词, "times": usage}]，
        而 normalize_record 读库时会调它、有变化就 db_save_parse 回写
        （biz_parse_persist.py:135 → engine_bom.py:1612 json.dumps(p["processes"])）
        → 库里确实存着 dict 形状的工序。
      前端 procsOf / web_api._procs_of_json 两种都吃。旧写法一律 str(x) 把 dict 变成
      "{'name': '下料', 'times': 2}" 这种 repr：名称匹配、ProcessDB.has_proc、_proc_stage
      全落空；而 _rebalance_stage_processes 还会把这个 repr **回写**进 processes/procs 再落库
      —— 工序名永久污染，之后连 ERP 工序同步都会拿到垃圾名。
    """
    if isinstance(x, dict):
        return str(x.get("name") or x.get("proc_name") or "").strip()
    return str(x or "").strip()


def _proc_times_of(x, default: int = 1) -> int:
    """工序条目取**次数**：dict 取 times，其余按 1；异常/非正一律 1（不猜）。"""
    d = default or 1
    if isinstance(x, dict):
        try:
            return max(int(x.get("times", d) or d), 1)
        except (TypeError, ValueError):
            return 1
    return max(int(d), 1)


def _proc_list(row, *keys):
    """取行上的工序序列，**保持原形状**（str 仍是 str、dict 仍是 dict），只丢空项。

    与旧写法 `row.get("processes") or row.get("procs") or []` 同优先级
    （processes 优先、空了才看 procs），差别只在不再把 dict 摊成 repr 字符串。
    """
    for k in (keys or ("processes", "procs")):
        v = row.get(k) if isinstance(row, dict) else None
        if isinstance(v, str):
            if v.strip():
                return [v.strip()]
            continue
        if isinstance(v, (list, tuple)):
            out = []
            for x in v:
                if isinstance(x, str):
                    if x.strip():
                        out.append(x.strip())
                elif _proc_name_of(x):
                    out.append(x)
            if out:
                return out
    return []


def _proc_stage(p):
    """工序归类：cut=下料 / fin=后处理精饰 / None=拿不准（一律不动）。"""
    s = str(p or "").strip()
    if not s:
        return None
    if s in _STAGE_CUT_PROC:
        return "cut"
    if any(k in s for k in _STAGE_FIN_PROC_KEYS):
        return "fin"
    return None


def _fallback_norm_name(s):
    """直接调用 biz（未经引擎入口）时 _norm_name 的兜底实现：与引擎 _norm_name 同口径。"""
    import unicodedata
    t = unicodedata.normalize("NFKC", str(s or "")).strip().lower()
    return re.sub(r"[\s_\-－—·、,，.。:：;；/\\()（）\[\]【】<>《》\"'‘’“”]+", "", t)


def _rebalance_stage_processes(parts, assemblies, log=None, norm_name=None):
    """父子「下料对」之间的工序归位：下料类工序归下料件、后处理类归成品件。

    只在能明确配成对时才动（子名 = 父名去尾部序号 + 下料后缀），
    且只搬「归类明确」的工序（cut/fin），折弯、焊接这类拿不准的原地不动。"""
    _norm_name_fn = norm_name or _fallback_norm_name
    rows = [r for r in (list(parts or []) + list(assemblies or []))
            if isinstance(r, dict)]
    _asms = [a for a in (assemblies or []) if isinstance(a, dict)]
    if not _asms:
        return 0
    # 子件索引：parent part_no → [子件]
    _kids = {}
    for r in rows:
        _pid = str(r.get("parent") or "").strip()
        if _pid:
            _kids.setdefault(_pid, []).append(r)
    _n_moves = 0
    for P in _asms:
        _p_no = str(P.get("part_no") or "").strip()
        if not _p_no:
            continue
        _p_name = str(P.get("name") or "")
        for C in _kids.get(_p_no, []):
            if C is P:
                continue
            # 下料对判定：子名去掉「下料图/下料件/毛坯…」后缀，
            # 应是父名（去掉尾部序号如“立柱板1”→“立柱板”）的前缀
            _cbase = _BLANK_SUFFIX_RE.sub("", str(C.get("name") or "")).strip()
            if not _cbase:
                continue
            _pn = _norm_name_fn(re.sub(r"[\s\-]*\d+$", "", _p_name).strip())
            _cn = _norm_name_fn(_cbase)
            if not _pn or not _cn or not _pn.startswith(_cn):
                continue
            _pp = _proc_list(P)          # 保持原形状（str 或 {"name","times"}），别摊成 repr
            _cp = _proc_list(C)
            # 父件上的下料类 → 全部搬走（落到下料件）；实测教训：不能用
            # 「目标没有才搬」——重复转录时父和子都挂着同名工序（父有去毛刺、
            # 子也有去毛刺），那条件会让它既不删源也不加目标 → 永远不动。
            # 正确语义是「从源删除归类明确的工序，目标没有才追加」。
            _to_c = [x for x in _pp if _proc_stage(_proc_name_of(x)) == "cut"]
            _to_p = [x for x in _cp if _proc_stage(_proc_name_of(x)) == "fin"]
            if not _to_c and not _to_p:
                continue
            if _to_c:
                P["processes"] = [x for x in _pp if x not in _to_c]
                P["procs"] = list(P["processes"])
                _have_c = {_proc_name_of(y) for y in _cp}
                _add = [x for x in _to_c if _proc_name_of(x) not in _have_c]
                if _add:
                    C["processes"] = _cp + _add
                    C["procs"] = list(C["processes"])
                    _cp = list(C["processes"])
                _n_moves += len(_to_c)
                if log is not None:
                    log.append("[工序归位] 下料类工序 %s：'%s' → '%s'（下料件）"
                               % ("、".join(_proc_name_of(x) for x in _to_c),
                                  _p_name, C.get("name")))
            # 重新取（上面可能已改）
            _pp2 = _proc_list(P)
            _cp2 = _proc_list(C)
            if _to_p:
                C["processes"] = [x for x in _cp2 if x not in _to_p]
                C["procs"] = list(C["processes"])
                _have_p = {_proc_name_of(y) for y in _pp2}
                _add2 = [x for x in _to_p if _proc_name_of(x) not in _have_p]
                if _add2:
                    P["processes"] = _pp2 + _add2
                    P["procs"] = list(P["processes"])
                _n_moves += len(_to_p)
                if log is not None:
                    log.append("[工序归位] 后处理工序 %s：'%s' → '%s'（成品件）"
                               % ("、".join(_proc_name_of(x) for x in _to_p),
                                  C.get("name"), _p_name))
    if log is not None and _n_moves:
        log.append(f"[工序归位] 共迁移 {_n_moves} 道工序（下料类归下料件、后处理类归成品件）")
    return _n_moves


def _apply_process_rules(parts, assemblies, log=None, config=None, bad=None):
    """给自制行按 craft_rules 落工序（唯一入口）。

    铁律：①外购/标准件不生成加工工序（只挂结构性的「投料」点）；
    ②规则命中就覆盖，没命中就留空（不再保留 AI 读图/旧模板/人工旧值）；
    ③写入 process_basis 标明来源，便于审计。
    ★ 2026-11-25 用户口径「工序只能从规则出来」：删掉旧工艺模板与 CONFIG
      `process_templates` 兜底；伪工序词（入库/出库等）仍会剔除。"""
    rows = list(parts or []) + list(assemblies or [])
    # ★ 2026-12-04：装配体（下挂子件的组合件）单独打标 —— `match_process_rules`
    #   靠它区分「组合件按精确名规则」和「管材/铁线本体按材料兜底」，同名子件
    #   （立管/橫管）不会被套成部件工序。
    for _a0 in (assemblies or []):
        if isinstance(_a0, dict):
            _a0["_is_assembly"] = True
    # ★ 2026-11-25：`bad` 参数保留签名兼容；规则命中值不再按伪工序黑名单过滤
    #   （产品「入库」、外购「投料」都是规则/结构定义的有效值）。
    # ★ 2026-10-29（用户口径「BOM 树形表里的图号可以重复」）：图号不再被消歧改写，
    #   同一个图号可能对应多行（共用件/借图出现在多个产品里）。所以这里**按号建桶**，
    #   找父件时先在**同一产品**里挑，同号同产品都没有才退回首行。
    #   老数据每号一行 → 桶长恒为 1，行为与改版前逐字相同。
    _by_no = {}
    for _r0 in rows:
        if isinstance(_r0, dict):
            _by_no.setdefault(str(_r0.get("part_no") or "").strip(), []).append(_r0)

    def _prod_of(_x):
        return str(_x.get("product_prefix") or _x.get("product") or "").strip()

    def _find_parent(_pid, _child):
        _cands = _by_no.get(_pid) or []
        if not _cands:
            return None
        if len(_cands) == 1:
            return _cands[0]
        _pp = _prod_of(_child)
        if _pp:
            for _c in _cands:
                if _prod_of(_c) == _pp:
                    return _c
        return _cands[0]

    _n = _junk = 0
    for _r in rows:
        if not isinstance(_r, dict):
            continue
        # ★ 2026-12-04（用户口径「派生材料规则里面都不应该有工序，只能投料制程」）：
        #   `_selfmat`/`_mat_of` 是「从部件派生出来的材料行」（立管下面的 RP圓管、
        #   上封口鐵片下面的 HR鐵板）。这行是料，不是件 —— 工序只能是投料点，
        #   任何来路的加工工序（父件继承、规则命中、旧快照）都必须清掉。
        #   这条闸放在 make_type 判断之前：外购/自制都同样适用。
        if _r.get("_selfmat") or str(_r.get("_mat_of") or "").strip():
            _pid1 = str(_r.get("parent") or "").strip()
            _par1 = _find_parent(_pid1, _r)
            _old1 = [str(x) for x in (_r.get("processes") or [])]
            if _par1 and str(_par1.get("make_type") or "").strip() != "外购":
                _r["processes"] = ["投料"]
                _r["procs"] = []
                _r["process_basis"] = "投料工序（父件 %s）" % _pid1
            else:
                _r["processes"] = []
                _r["procs"] = []
                _r["process_basis"] = "派生材料不加工（无自制父件）"
            if _old1 != list(_r.get("processes") or []):
                _n += 1
            continue
        if str(_r.get("make_type") or "").strip() == "外购":
            # ★ 2026-12-04（用户口径「外购材料不允许套工序」）：
            #   材料行（管材/铁板/铁线/标准件本体）买回来就是切好的，不再套
            #   落料/切管/沖單邊孔；只保留结构性的「投料」点。组合件（_is_assembly，
            #   如「床板小方管」下面是外购管材、上面要焊）不受此限，仍按规则走。
            try:
                from business_logic.bom_rules import is_material_row as _imr
                _is_mat = bool(_imr(_r))
            except Exception:                                    # noqa: BLE001
                _is_mat = False
            if _is_mat and not _r.get("_is_assembly"):
                _pid0 = str(_r.get("parent") or "").strip()
                _par0 = _find_parent(_pid0, _r)
                _old0 = [str(x) for x in (_r.get("processes") or [])]
                if _par0 and str(_par0.get("make_type") or "").strip() != "外购":
                    _r["processes"] = ["投料"]
                    _r["procs"] = []
                    _r["process_basis"] = "外购材料不加工（投料点）"
                    if _old0 != ["投料"]:
                        _n += 1
                else:
                    _r["processes"] = []
                    _r["procs"] = []
                    _r["process_basis"] = "外购材料不加工（规则）"
                    if _old0:
                        _n += 1
                continue
            # ★ 2026-11-25b（用户口径「材料行也要匹配工序，封边条→封边」）：外购件先查
            #   工序规则，命中就按规则给加工工序（如封边条走封边）；没命中才退回
            #   「投料点」（挂在父件那道工序发料），避免外购材料永远只有投料/没有工序。
            _rp, _rule_items = [], []
            try:
                from business_logic.bom_rules import match_process_rules as _mpr
                _rule_items = _mpr(_r) or []
                _rp = [p["name"] for p in _rule_items]
            except Exception:                                    # noqa: BLE001
                _rp, _rule_items = [], []
            if _rp:
                # 规则命中：无论旧值是什么都覆盖（规则是唯一真源）。
                _old = [str(x) for x in (_r.get("processes") or [])]
                _r["processes"] = list(_rp)
                # ★ 2026-12-04：规则给的 times 不能在这里压成 1 —— 加工费按
                #   单价×次数×基数算，BOR 台账/ERP 推送也按同一次数；统一保留形状。
                _r["procs"] = [dict(p) for p in (_rule_items or [])]
                _r["process_basis"] = "规则引擎（craft_rules）· 外购件"
                if _old != _rp:
                    _n += 1
                continue
            _pid = str(_r.get("parent") or "").strip()
            _par = _find_parent(_pid, _r)
            _old = [str(x) for x in (_r.get("processes") or [])]
            if _par and str(_par.get("make_type") or "").strip() != "外购":
                _first = _proc_name_of(_proc_list(_par)[0]) if _proc_list(_par) else ""
                _r["processes"] = ["投料"]
                _r["process_basis"] = ("投料工序（父件 " + _pid
                                       + (f" 首道工序 {_first}" if _first else "") + "）")
                if _old != ["投料"]:
                    _n += 1
            elif _old:
                # 规则没命中、也没有可挂的父件 → 旧的外购工序清空。
                _r["processes"] = []
                _r["procs"] = []
                _r["process_basis"] = "外购不加工（规则）"
                _n += 1
            continue
        # ★ 2026-11-25（用户口径「工序只能从规则出来」）：
        #   自制行不再保留任何旧工序；规则命中就覆盖，没命中就清空（缺口可见）。
        _ps, _rule_items = [], []
        try:
            from business_logic.bom_rules import match_process_rules
            _rule_items = match_process_rules(_r) or []
            if _rule_items:
                _ps = [p["name"] for p in _rule_items]
        except Exception:                                    # noqa: BLE001
            pass
        _old = [str(x) for x in (_r.get("processes") or [])]
        _r["processes"] = list(_ps)
        # ★ 2026-12-04：保留规则条目原形状（name/times/route_categories），
        #   不在这里重新拼 times=1；BOR 候选与 BOM 加工费共用同一份次数。
        _r["procs"] = [dict(p) for p in _rule_items]
        _r["process_basis"] = ("规则引擎（craft_rules）" if _ps
                               else "规则未命中（留空）")
        if _old != _ps:
            if _old:
                _junk += 1
            _n += 1
    if log is not None and (_n or _junk):
        log.append(f"[工序规则] 按 craft_rules 落值/清空 {_n} 行"
                   f"（旧工序被规则覆盖 {_junk} 行；外购件仅规则命中或投料点）")
    return _n


# ============ 输出（工序名归一 / 工序列表重建 · 2026-10-15 自 web_gui.py 下沉）============
def norm_procs(value):
    """工序单元格（'激光切割 · 钻孔'）→ 保序去重的名称列表。"""
    if isinstance(value, (list, tuple)):
        items = [str(x).strip() for x in value]
    else:
        items = [x.strip() for x in re.split(r"[·、,，/|;；]+", str(value or ""))]
    seen, out = set(), []
    for name in items:
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


def rebuild_procs(names, old_part):
    """工序名称列表 → procs=[{name,times}]；沿用原来的 times（如钻孔次数），新增工序默认 1 次。

    不重建的话，改了工序名字后计价还会按旧 procs 里的 times 算，出现「数据不一致」。
    """
    times = {}
    for item in ((old_part or {}).get("procs") or []):
        if isinstance(item, dict) and item.get("name"):
            times[str(item["name"])] = item.get("times", 1)
        elif isinstance(item, str):
            times.setdefault(item, 1)
    return [{"name": n, "times": times.get(n, 1)} for n in names]


__all__ = [
    "_NOT_A_PROCESS", "_PROC_FINISH", "_BATCH_THRESHOLDS",
    "_DIE_KEYS", "_AI_PROC_EXTRA", "_AI_FLAT_KEYS", "_AI_BEND_WORDS",
    "_STAGE_CUT_PROC", "_STAGE_FIN_PROC_KEYS", "_BLANK_SUFFIX_RE", "_PROC_PARAM_RE",
    "_row_qty", "_batch_threshold", "_is_die_family", "_ai_proc_vocab", "_proc_base_name",
    "_ai_proc_known", "_ai_proc_filter", "_proc_template", "_proc_stage",
    "_rebalance_stage_processes", "_apply_process_rules",
    "_proc_name_of", "_proc_times_of", "_proc_list",
    "norm_procs", "rebuild_procs",
]
