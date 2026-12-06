# -*- coding: utf-8 -*-
"""bom_process —— 工艺库（ProcessDB）+ 工序推断/规则/词表。

2026-10-20 自 engine_bom.py 拆出：ProcessDB 类（主辅表路由取价 + infer）、
_ai_proc_* 词表、_apply_process_rules、backfill_process_from_children。

2026-10-20 monolith split（阶段三）：正文自 backend/engine_bom.py 按职责迁出，
门面保留同名薄包装/兼容入口，调用方无感。
"""
# 自举：按路径 spec_from_file_location 加载或直接运行时，项目根可能不在 sys.path
import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

from business_logic.biz_process_routing import _NOT_A_PROCESS
from business_logic.biz_process_routing import _PROC_PARAM_RE
from business_logic.biz_process_routing import _proc_name_of, _proc_times_of, _proc_list
from common.units import DIM_BASE, base_unit_of
import re

from backend.bom_cache import (
    _PDB_CACHE,
)

from backend.bom_config import (
    CONFIG,
)

from backend.bom_master_data import (
    material_db,
    part_usage_weight,
)

from backend.bom_text import (
    _norm_name,
)


def _ai_proc_vocab():
    """允许 AI 写的工序名全集（工序库 + 模板词表 + 通用动作词），结果缓存。
    ★ 阶段二：正文见 business_logic.biz_process_routing（本函数为兼容入口）；CONFIG 以依赖注入传入。"""
    from business_logic.biz_process_routing import _ai_proc_vocab as _impl
    return _impl(CONFIG)
def _proc_base_name(s):
    """工序名去工艺参数：「表面处理短纹320#」→「表面处理短纹」（与 ProcessDB._lookup 同口径）。
    ★ 阶段二：正文见 business_logic.biz_process_routing（本函数为兼容入口）。"""
    from business_logic.biz_process_routing import _proc_base_name as _impl
    return _impl(s)
def _ai_proc_known(s):
    """该工序名是否已知：白名单里有，或白名单某词是它的前缀（≥2 字，容「卷圆/折弯」这类带分隔符的）。
    ★ 阶段二：正文见 business_logic.biz_process_routing（本函数为兼容入口）。"""
    from business_logic.biz_process_routing import _ai_proc_known as _impl
    return _impl(s)
def _ai_proc_filter(procs, bad=None, log=None, tag="", name=""):
    """剔除伪工序 + 白名单外的编造词 + 平面毛坯图上的折弯/焊接；返回 (保留, 被剔除)。
    ★ 阶段二：正文见 business_logic.biz_process_routing（本函数为兼容入口）；
    伪工序黑名单以依赖注入传入（调用方显式给出时从调用方取，否则用引擎 _NOT_A_PROCESS）。"""
    from business_logic.biz_process_routing import _ai_proc_filter as _impl
    # 2026-10-16：先以 CONFIG 播种工序白名单再过滤 —— img/vlm 路径没有
    #   _ai_read_frames（cad 逐帧读图）做预热，未播种时 _ai_proc_known 读 None 崩溃。
    _ai_proc_vocab()
    return _impl(procs, bad if bad is not None else _NOT_A_PROCESS, log, tag, name)
def _proc_template(row):
    """按「件类 + 材料 + 图面特征」生成标准工艺路线（确定性，不依赖模型）。
    ★ 阶段二：正文见 business_logic.biz_process_routing（本函数为兼容入口）；CONFIG 以依赖注入传入。"""
    from business_logic.biz_process_routing import _proc_template as _impl
    return _impl(row, CONFIG)
def _proc_stage(p):
    """工序归类：cut=下料 / fin=后处理精饰 / None=拿不准（一律不动）。
    ★ 阶段二：正文见 business_logic.biz_process_routing（本函数为兼容入口）。"""
    from business_logic.biz_process_routing import _proc_stage as _impl
    return _impl(p)
def _rebalance_stage_processes(parts, assemblies, log=None):
    """父子「下料对」之间的工序归位：下料类工序归下料件、后处理类归成品件。
    ★ 阶段二：正文见 business_logic.biz_process_routing（本函数为兼容入口）；
    名称归一 _norm_name 以依赖注入传入（被引擎多处使用，留在引擎）。"""
    from business_logic.biz_process_routing import _rebalance_stage_processes as _impl
    return _impl(parts, assemblies, log, _norm_name)
def _dedupe_raw_material_rows(parts, assemblies, log=None):
    """同父下「同名同规格」的外购原材料行合并为一行（qty 取最大）。

    根因（实测 A项目图纸-V4）：AI 逐帧读图会把同一明细行转录多次 ——
    立柱板下料图（FBSA2A24001-1-Q）下挂了 6 行一模一样的「316L板 985x91x10」
    （RAW-316L / D2 / D7 / D8 / D13 / D14，qty 各 1），连接板下 3 行、夹具组件下 3 行。
    用户看到的就是「316L板多出来了」。重复是同一用量被抄了多遍，所以 qty 取最大
    而不是求和；规格不同的是真实不同需求（858.5x40x5 vs 858.5x60x5），不合并。
    孤儿外购行（parent 为空，如 RAW-316L-D19）：能按 名称+规格 对上已归属行的
    → 直接丢弃（并入那行）；对不上的保留原状（宁多勿删）。"""
    rows = [r for r in (parts or []) if isinstance(r, dict)]
    groups, order = {}, []
    for r in rows:
        if str(r.get("make_type") or "").strip() != "外购":
            continue
        _par = str(r.get("parent") or "").strip()
        if not _par:
            continue
        k = (_par, _norm_name(r.get("name")),
             re.sub(r"\s+", "", str(r.get("spec") or "")).lower())
        if k not in groups:
            groups[k] = []
            order.append(k)
        groups[k].append(r)
    _drop = set()
    _n = 0
    for k in order:
        g = groups[k]
        if len(g) < 2:
            continue
        keep = max(g, key=lambda r: float(r.get("qty") or 0))
        for r in g:
            if r is not keep:
                _drop.add(id(r))
        # ★ 2026-11-19：只有「AI 抄多遍的同族行」（part_no 全为 RAW-*/D* 序号）才取 max。
        #   同一父节点下两块真实同规格板（各自 qty=1、各有独立图号）必须求和 ——
        #   取 max 会把 2 件并成 1 件，材料费直接减半（该函数在 CAD 链路同样执行）。
        _q_all = [float(r.get("qty") or 0) for r in g]
        _same_family = all(re.match(r"^(RAW-|D\d+(?:$|[-_]))",
                                    str(r.get("part_no") or "").strip().upper())
                           for r in g)
        keep["qty"] = max(_q_all) if _same_family else sum(_q_all)
        _n += len(g) - 1
        if log is not None:
            log.append("[原材料去重] '%s' @%s：%d 行同名同规格 → 合并为 1 行（qty=%s）"
                       % (keep.get("name"), str(k[0])[:20], len(g), keep.get("qty")))
    # 孤儿外购行：能按 名称+规格 对上已归属行 → 丢弃
    for r in rows:
        if id(r) in _drop or str(r.get("make_type") or "").strip() != "外购":
            continue
        if str(r.get("parent") or "").strip():
            continue
        k = ("", _norm_name(r.get("name")),
             re.sub(r"\s+", "", str(r.get("spec") or "")).lower())
        for k2, g in groups.items():
            # ★ 2026-11-19：同名同规格还要「同来源图号」才算并入 —— 多产品图纸里
            #   B 产品的游离材料行与 A 产品同规格时，旧逻辑会直接删掉 B 那一行（材料费少一块）。
            if (k2[1] == k[1] and k2[2] == k[2] and g
                    and str(r.get("drawing_no") or "") == str(g[0].get("drawing_no") or "")):
                _drop.add(id(r))
                _n += 1
                if log is not None:
                    log.append("[原材料去重] 孤儿行 '%s'（无父节点）与已归属行同名同规格 → 移除"
                               % r.get("name"))
                break
    if _n and parts is not None:
        parts[:] = [r for r in parts if not (isinstance(r, dict) and id(r) in _drop)]
    if log is not None and _n:
        log.append(f"[原材料去重] 共移除重复外购行 {_n} 行")
    return _n
def _apply_process_rules(parts, assemblies, log=None):
    """给「自制但没工序」的行按模板补工序。

    铁律：①外购/标准件不生成（它们不产生加工费）；②已有工序的行不覆盖
    （AI 读图/人工录入是权威数据）；③写入 process_basis 标明来源，便于审计。
    ★ 2026-10-13 补（核实发现）：**「有工序、但全是伪工序词」等于没工序** ——
      实跑圆棒那行被模型写成 ['入库']，按「已有工序不覆盖」会被跳过、垃圾永远留在那儿。
      这类行先清掉伪工序词再走模板；只有真·加工工序才算权威数据。
    ★ 阶段二：正文见 business_logic.biz_process_routing（本函数为兼容入口）；
    CONFIG 与伪工序黑名单以依赖注入传入。"""
    from business_logic.biz_process_routing import _apply_process_rules as _impl
    return _impl(parts, assemblies, log, CONFIG, _NOT_A_PROCESS)
def process_db(product_code: str | None = None, owner_codes: set[str] | None = None):
    """工艺库：连库时按 产品码+部件码集合 单例缓存；离线(未连库)时不缓存每次重读 CONFIG。"""
    if not CONFIG["erp"].get("connection"):
        return ProcessDB(product_code=product_code, owner_codes=owner_codes)
    # 缓存键必须是可哈希类型：把 product_code 统一归一成 str|None，避免 PyCharm/静态检查
    # 把 CONFIG.get(...) 推宽的 Any/dict 联合类型当成"不可哈希"报出来。
    _pc = product_code if product_code is not None else CONFIG.get("product_name")
    pc_key = str(_pc) if _pc is not None else None
    key = (pc_key, frozenset(owner_codes) if owner_codes else None)
    if key not in _PDB_CACHE:
        _PDB_CACHE[key] = ProcessDB(product_code=product_code, owner_codes=owner_codes)
    return _PDB_CACHE[key]
def reset_process_db():
    """丢弃工艺路线单例缓存，下次 process_db() 重新读库（界面改完工艺数据应用后调用）。"""
    _PDB_CACHE.clear()
def _routing_code(owner_type, owner_code):
    """routing_master 主键：由归属类型+归属码派生（稳定、可逆）。
    正常情况保持 'owner_type:owner_code' 可读（现实图纸名+时间戳约 120 字以内，
    而列已加宽到 256，绰绰有余）；仅当派生值极端超长（>250 字）时，用确定性短
    哈希兜底，杜绝任何方言/字段长度不足导致的截断（SQL Server 2628）。哈希基于
    owner_type+owner_code，因此可复现、可反向定位。"""
    raw = f"{owner_type}:{owner_code}"
    if len(raw) <= 250:
        return raw
    import hashlib
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]
    return f"{owner_type}:#{digest}"
def _norm_proc(p):
    """工序名经 process_alias 归一到标准工序名。"""
    if not p:
        return ""
    return str(CONFIG.get("process_alias", {}).get(str(p).strip(), str(p).strip())).strip()
def _price_base(punit, w_total, qty):
    """工序计价基数：计价单位是**质量类** → 部件重量折算到该单位；其余 → 部件件数。

    ★ 口径来源（2026-11-23 审查）：`routing_detail.price_unit` 写库侧经
      common/generic_table_api.py:392 UNIT_COLS + biz_unit.to_code 归一成 **unit_alias 编号**
      （kg 的 ERP 编号是 S052），库里同时还有历史中文「公斤」（biz_gap_detect.py /
      biz_routing_sync.py / biz_parse_persist.py 都不归一）。旧写法 `punit == "kg"`
      只认 ASCII "kg"，公斤/千克/吨/S052 全落到「按件」基数：
      种子工序「表面处理 1.5 元/kg」对 3.2kg 钢件按 1 件收 1.5 元，
      加工费与工时同时差一个量级。
      其余单位（piece/个/件/张…、未知单位）仍按件，与改版前口径一致 —— 不猜换算。
    """
    dim, bu = base_unit_of(punit)
    if dim == "mass":
        try:
            w = float(w_total or 0.0)
        except (TypeError, ValueError):
            w = 0.0
        if w <= 0:
            return 0.0
        # w_total 是 kg；DIM_BASE 是「1 基准单位 = ? 因子」，比值即 kg → 该单位的因子
        return w * (DIM_BASE["mass"]["kg"] / DIM_BASE["mass"][bu])
    return float(qty or 1)


class ProcessDB:
    def __init__(self, product_code: str | None = None, owner_codes: set[str] | None = None):
        self.conn = CONFIG["erp"]["connection"]
        # 统一归一成 str|None，保证下面 rt 的 tuple 键 (self.product_code, "product") 永远可哈希
        _pc = product_code if product_code is not None else CONFIG.get("product_name")
        self.product_code = str(_pc) if _pc is not None else None
        # rt[(owner_code, owner_type)] -> {proc_name: (price, unit, hours)}
        #   price = 加工 1 次的价格（元/次）      hours = 加工 1 次的标准工时（小时/次）
        # 主辅表关系：owner_type=product 为产品级路由，owner_type=component 为部件级路由
        self.rt = {}
        if not self.conn:
            for r in CONFIG["seed_routing"]:
                # owner_code='*' 表示挂到当前产品（未连库时用）
                oc = (CONFIG.get("product_name") or "*") if r["owner_code"] == "*" else str(r["owner_code"])
                key = (oc, r.get("owner_type", "product"))
                self.rt.setdefault(key, {})[r["proc_name"]] = (
                    r["price"], r.get("price_unit", "piece"), float(r.get("hours", 0.0) or 0.0))
        else:
            from sqlalchemy import create_engine
            eng = create_engine(self.conn)
            with eng.connect() as c:
                # 主表 routing_master JOIN 辅表 routing_detail（std_hours=标准工时 小时/次）
                sql = ("SELECT m.owner_code, m.owner_type, d.proc_name, d.unit_price, d.price_unit, d.std_hours "
                       "FROM routing_master m JOIN routing_detail d ON d.routing_code = m.routing_code")
                # 注：SQL 的绑定只在本方法内算出 sql / params，真正的 text()/bindparam() 归一化与执行
                #     统一由 _query() 负责；此处原先还构建了一份 stmt 但从不使用，已删（零行为变更）。
                params = {}
                if owner_codes:
                    # '*' 也要取：库里的通用产品级路由常以 owner_code='*' 存放
                    sql += (" WHERE (m.owner_code IN (:pc, '*') AND m.owner_type = 'product') "
                            "   OR (m.owner_code IN :ocs AND m.owner_type = 'component')")
                    params = {"pc": self.product_code, "ocs": list(owner_codes)}
                rows = self._query(c, sql, params, owner_codes)
                for row in rows:
                    # row: owner_code, owner_type, proc_name, unit_price, price_unit[, std_hours]
                    # owner_code='*' 表示挂到当前产品（与未连库路径同一语义，避免库里 '*' 行查不到）
                    oc = (self.product_code or "*") if row[0] == "*" else str(row[0])
                    key = (oc, row[1])
                    self.rt.setdefault(key, {})[row[2]] = (
                        float(row[3]),
                        row[4] if len(row) > 4 else "piece",
                        float(row[5]) if len(row) > 5 and row[5] is not None else 0.0)

    @staticmethod
    def _query(c, sql, params, owner_codes):
        """执行工序查询；老库没有 std_hours 列时自动降级为不带工时的 5 列查询（工时记 0，金额不受影响）。"""
        from sqlalchemy import text, bindparam
        stmt = text(sql).bindparams(bindparam("ocs", expanding=True)) if owner_codes else text(sql)
        try:
            return list(c.execute(stmt, params))
        except Exception:
            try:
                c.rollback()
            except Exception:
                pass
            sql2 = sql.replace(", d.std_hours", "")
            stmt2 = text(sql2).bindparams(bindparam("ocs", expanding=True)) if owner_codes else text(sql2)
            return list(c.execute(stmt2, params))

    def _lookup(self, proc, comp_code):
        """主辅表解析：先查 部件(component)级路由，再回退 产品(product)级路由，
        最后回退 通配('*','product')路由（owner_code='*' = 当前产品的全局默认，必须被识别）。

        ★ 2026-10-14b 三级降级匹配：图纸识出的工序常带工艺参数/纹理号
        （"表面处理短纹320#" / "拉丝#180"），而库里存的是标准名（"表面处理"），
        精确匹配必然落空 → 该道工序加工费记 0（实测 V4 连接板漏掉表面处理 1.5 元）。
        顺序：①精确 → ②去掉 # 及其后参数 → ③库标准名是它的前缀（取最长，要求 ≥2 字）。"""
        comp = self.rt.get((comp_code, "component"), {})
        prod = self.rt.get((self.product_code, "product"), {})
        star = self.rt.get(("*", "product"), {})
        p0 = str(proc or "").strip()
        if not p0:
            return None
        for d in (comp, prod, star):
            if p0 in d:
                return d[p0]
        _b = _PROC_PARAM_RE.split(p0)[0].strip()          # ② 去参数
        if _b and _b != p0:
            for d in (comp, prod, star):
                if _b in d:
                    return d[_b]
        best, hit = "", None                               # ③ 前缀（取最长）
        for d in (comp, prod, star):
            for k in d:
                k = str(k or "")
                if len(k) < 2:
                    continue
                if (p0.startswith(k) or (_b or "").startswith(k)) and len(k) > len(best):
                    best, hit = k, d[k]
        return hit

    def price_of(self, proc, comp_code=""):
        """取某工序单价：部件级优先，回退产品级。comp_code 为该部件所属上层部件(组件)代码。"""
        r = self._lookup(proc, comp_code)
        return r[0] if r else 0.0

    def unit_of(self, proc, comp_code=""):
        """取某工序计价单位，规则同 price_of。"""
        r = self._lookup(proc, comp_code)
        return r[1] if r else "piece"

    def hours_of(self, proc, comp_code=""):
        """取某工序「加工 1 次的标准工时」（小时/次），规则同 price_of。
        与 unit_price 同基数：两者相除 = 该工序的人工费率（元/小时）。"""
        r = self._lookup(proc, comp_code)
        return r[2] if r and len(r) > 2 else 0.0

    def has_proc(self, proc):
        """该工序是否在任何已加载路由中存在（用于数据缺口判断）。

        与 _lookup 同口径走降级匹配：否则 "表面处理短纹320#" 明明有价，
        缺口表却把它报成「缺工序」（假缺口，误导人工去补一条已有工序）。"""
        if any(proc in d for d in self.rt.values()):
            return True
        p0 = str(proc or "").strip()
        if not p0:
            return False
        _b = _PROC_PARAM_RE.split(p0)[0].strip()
        if _b and _b != p0 and any(_b in d for d in self.rt.values()):
            return True
        for d in self.rt.values():
            for k in d:
                k = str(k or "")
                if len(k) >= 2 and (p0.startswith(k) or (_b or "").startswith(k)):
                    return True
        return False

    def infer(self, part):
        """返回 [(工序, 次数), ...] —— 只消费行上的工序（现行唯一来源是 craft_rules）。

        ★ 2026-11-25（用户口径「工序只能从规则出来，其他入口代码都得删除」）：
          旧的「钢材→激光切割/钻孔/焊接/表面处理、塑料→机加工、其余→激光切割」
          兜底、以及紧固件默认「组装×1」全部删除。行上没有规则工序就返回 []，
          加工费按 0 并进入缺口提示；这里绝不凭材质/名称再造工序。
        """
        # 外购件：没挂工序就不推断加工（显式挂了「投料」等结构工序时照常计价）。
        if part.get("make_type") == "外购" and not (part.get("procs") or part.get("processes")):
            return []
        # 行上工序：经 process_alias 映射到成本库标准名，只保留库里有的。
        merged = {}
        alias_map = CONFIG.get("process_alias", {})

        def _collect(seq):
            """收工序：名称走 _proc_name_of（str / {"name","times"} 都吃），次数走 _proc_times_of。

            ★ 2026-11-23 修根因：旧写法 processes 分支只认「字符串列表」，用 str(p) 取名。
              但本文件 backfill_process_from_children 会把 {"name": 动词, "times": usage}
              写进 parent["processes"]，normalize_record 读库后又 json.dumps 回
              cad_parse_parts.processes_json → 下次读回来的 processes 就是 dict。
              str(dict) 得到 "{'name': '下料', 'times': 2}"：has_proc 落空 → merged 空
              → 掉进规则兜底（钢材给「激光切割/表面处理」），板件因此按不相干的工序计价，
              而界面上工序列显示的是 backfill 补出来的真工序 —— 显示与算价分家。
            """
            for it in (seq or []):
                nm = _proc_name_of(it)
                if not nm:
                    continue
                std = alias_map.get(nm, nm)
                if std and self.has_proc(std):
                    merged[std] = merged.get(std, 0) + _proc_times_of(it)

        # 优先 procs=[{name,times}]（带模型给的 times，如 ∅孔数=钻孔次数）；
        # 空了再看 processes（可能是旧字符串列表，也可能是 backfill 写的 dict 列表）。
        _collect(_proc_list(part, "procs"))
        if not merged:
            _collect(_proc_list(part, "processes"))
        if merged:
            return [(k, v) for k, v in merged.items()]
        # ★ 2026-11-25：没有规则工序 → 返回空（加工费 0，缺口可见），不再按材质/名称兜底。
        return []

    def part_cost(self, part, comp_code=""):
        """返回 (人工费元, 工序列, 用量基准kg, 工时h)。
        口径：unit_price=加工 1 次的价格，std_hours=加工 1 次的工时，两者同基数 ——
        金额 = 单价 × 次数 × 基数；工时 = 单次工时 × 次数 × 基数（基数：kg→重量，其余→件数）。
        与材料费同一口径：复用 build_tree 已算好的用量基准（算过就别再算一遍）

        ★ 2026-11-06 修 KeyError: 'qty'：合成部件行（`build_tree` 的「孤儿父」/模板注入的
          装配节点）只有 name/type/children，**没有 qty 字段** —— 它们不是从解析明细里读出来的
          部件行。旧写法 `part["qty"]` 直接下标 → 整个建树抛 KeyError，界面表现是
          「构建层级树失败：'qty'」（ERP 复核页整页打不开）。
          缺 qty 时按 1 件算（装配件默认 1 套），与 `bom_tree.build_rows` 里
          `qty or 1` 的兜底口径一致，绝不因为这个把整棵树打掉。
        """
        w_total = part_usage_weight(part)
        labor = 0.0; hours = 0.0; detail = []
        try:
            _qty = float(part.get("qty") or 1)
        except (TypeError, ValueError):
            _qty = 1.0
        if _qty <= 0:
            _qty = 1.0
        for proc, cnt in self.infer(part):
            unit_price = self.price_of(proc, comp_code)
            punit = self.unit_of(proc, comp_code)
            # 按工序计价单位决定基数：质量类→部件重量折算；其余→部件数量
            base = _price_base(punit, w_total, _qty)
            labor += unit_price * cnt * base
            hours += self.hours_of(proc, comp_code) * cnt * base
            detail.append(f"{proc}×{cnt}")
        return labor, " / ".join(detail), w_total, hours
def backfill_process_from_children(parts, assemblies, log=None):
    """【已停用】旧入口：从工序件名（下料图/展开图…）推导父部件工序。

    ★ 2026-11-25（用户口径「工序只能从规则出来，统一唯一入口，其他入口代码都得删除」）：
      本函数不再写 processes，保留签名只为兼容旧调用；恒返回 0。
      部件/产品工序统一由 craft_rules.match_process_rules 落值；规则没命中留空。
    """
    return 0


# ★ 2026-11-27（用户实报「工序汇总没看到制程」）：
#   工序名 → ERP 工序代号 proc_code / 制程代号 mr_code / 制程类别 process_category。
#   原先 web_api 在两个接口里各建一遍同一张映射（routing_detail 直查 + craft_rules 覆盖 + 默认兜底），
#   这里收敛成**唯一入口**，树装饰与汇总统计都调它，禁止再在调用点重复写 SQL。
#   · routing_detail 是数夫工艺路线明细的本地副本；routing_code='product:*' 是全局模板行，
#     同名工序在图里常常查不到自己的行，这时必须靠全局模板补码（BTT1174 的 组装/切管 就靠它）；
#   · 同名工序可能有多套码（不同图各有自己的 routing_code）→ 全局模板优先，其余取首个非空；
#   · craft_rules.process_codes / default_process_code_map 后叠加并**覆盖**（人工确认过的口径最准）；
#   · 表不存在 / 查询失败静默空映射，绝不影响主流程（与旧行为一致）；
#   · 带 TTL 缓存：建树、分类汇总每个请求都要用，不能每次都查库。
_PROC_CODE_CACHE = {"ts": 0.0, "map": {}}


def proc_code_map(ttl=300.0):
    """返回 {工序名: {"proc_code": 工序代号, "mr_code": 制程代号, "process_category": 制程类别}}。

    键除原名外，还按 `_norm_proc` 补一份别名键（图上「排钻」→ 库里「打孔」也能命中）。
    """
    import time as _time
    _now = _time.time()
    if _PROC_CODE_CACHE["map"] and (_now - _PROC_CODE_CACHE["ts"]) < ttl:
        return _PROC_CODE_CACHE["map"]

    _map = {}
    try:
        from common.master_crud import engine as _eng
        from sqlalchemy import text as _txt
        with _eng().connect() as _c:
            _rows = _c.execute(_txt(
                "SELECT proc_name, proc_code, mr_code, process_category, routing_code "
                "FROM routing_detail")).mappings().all()
        for _r in _rows:
            _nm = str(_r.get("proc_name") or "").strip()
            if not _nm:
                continue
            _is_global = str(_r.get("routing_code") or "").strip() == "product:*"
            _rec = {
                "proc_code": str(_r.get("proc_code") or "").strip(),
                "mr_code": str(_r.get("mr_code") or "").strip(),
                "process_category": str(_r.get("process_category") or "").strip(),
            }
            _hit = _map.get(_nm)
            if _hit is None or _is_global:
                _map[_nm] = _rec
            else:
                # 非全局行只补空，不覆盖模板值
                for _k, _v in _rec.items():
                    if _v and not _hit.get(_k):
                        _hit[_k] = _v
    except Exception:                                                    # noqa: BLE001
        _map = {}

    # 规则层覆盖：统一规则里配过的工序代号/制程代号优先（表里排钻、下料这类缺码）
    try:
        from business_logic import bom_rules as _br
        for _cr in (_br.load_rules().get("craft_rules") or []):
            for _pn, _cv in ((_cr.get("process") or {}).get("process_codes") or {}).items():
                _pn = str(_pn or "").strip()
                if not _pn or not isinstance(_cv, dict):
                    continue
                _rec = _map.setdefault(_pn, {"proc_code": "", "mr_code": "", "process_category": ""})
                if str(_cv.get("proc_code") or "").strip():
                    _rec["proc_code"] = str(_cv.get("proc_code")).strip()
                if str(_cv.get("mr_code") or "").strip():
                    _rec["mr_code"] = str(_cv.get("mr_code")).strip()
        for _pn, _cv in _br.default_process_code_map().items():
            _rec = _map.setdefault(str(_pn), {"proc_code": "", "mr_code": "", "process_category": ""})
            _rec["proc_code"] = _rec["proc_code"] or str(_cv.get("proc_code") or "")
            _rec["mr_code"] = _rec["mr_code"] or str(_cv.get("mr_code") or "")
    except Exception:                                                    # noqa: BLE001
        pass

    # 别名归一：图上原始工序名与工序库标准名不同（排钻/打孔），归一后的键也指向同一份码。
    # ★ 2026-11-30（制程列去重）：别名条目自己可能只有工序代号、process_category 为空
    #   （routing_detail 里“排钻”没有制程类别），必须从标准名条目补空，不能因为
    #   原名键已存在就跳过，否则 BOM「制程」列会漏掉「孔位」。
    try:
        for _nm in list(_map.keys()):
            _n2 = _norm_proc(_nm)
            if not _n2 or _n2 == _nm:
                continue
            _rec = _map.get(_nm) or {}
            _alias = _map.get(_n2)
            if isinstance(_alias, dict):
                for _k, _v in _alias.items():
                    if _v and not _rec.get(_k):
                        _rec[_k] = _v
                _map[_nm] = _rec
            elif _n2 not in _map:
                _map[_n2] = dict(_rec)
    except Exception:                                                    # noqa: BLE001
        pass

    _PROC_CODE_CACHE["ts"] = _now
    _PROC_CODE_CACHE["map"] = _map
    return _map


def route_categories_for(process_names):
    """工序名列表 → 主制程名称（工艺路线明细 process_category，取第一道有效工序）。

    2026-11-30（用户口径「一般制程就一个」）：BOM 行、工序弹窗、订单 BOM
    共用这一张「工序名 → 制程」映射；一行只落一个主制程，避免把
    开料/封边/孔位堆成多选 chip。判定规则允许在实际库选项里人工修正。
    """
    out = []
    try:
        _map = proc_code_map() or {}
    except Exception:                                                    # noqa: BLE001
        _map = {}
    for _nm in process_names or []:
        _nm = str(_nm or "").strip()
        if not _nm:
            continue
        _cat = str(((_map.get(_nm) or {}).get("process_category") or "")).strip()
        if _cat and _cat not in out:
            out.append(_cat)
        if out:
            break
    return out
