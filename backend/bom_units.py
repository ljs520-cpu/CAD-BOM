# -*- coding: utf-8 -*-
"""bom_units —— 单位归一 / 单位换算库（UnitDB）。

口径：_UNIT_ALIAS 由 reload_ref_data 从 unit_alias 表灌入；_UNIT_LABEL 用内置
REF_UNIT_LABEL 默认值 + unit_alias 反查补齐（unit_label 表已删除）。

2026-10-20 monolith split（阶段三）：正文自 backend/engine_bom.py 按职责迁出，
门面保留同名薄包装/兼容入口，调用方无感。
"""
# 自举：按路径 spec_from_file_location 加载或直接运行时，项目根可能不在 sys.path
import os as _os, sys as _sys, re as _re
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)


from backend.bom_cache import (
    _PDB_CACHE,
    _UDB,
)

from backend.bom_config import (
    CONFIG,
)

from common.units import (
    DIM_BASE as _DIM_BASE,          # ★ 2026-10-30 唯一事实源（含 form 形态维度）
    ALIAS as _ALIAS_BASE,
    get_code_dim as _get_code_dim,  # ★ 运行时「ERP 编号 → 量纲」
    base_unit_of as _base_unit_of,  # ★ 2026-11-07 编号/中文名 → (量纲, 有基准值的内部键)
)


def _to_num(tok: str):
    """从 token 抽合法数值（剔图号/超大数）。实现见 biz_spec_parse._to_num。"""
    from business_logic.biz_spec_parse import _to_num as _impl
    return _impl(tok)
def _dim_tokens(spec):
    """规格串 → 维度 token 列表（先剔牌号/中文/限位注释）。实现见 biz_spec_parse._dim_tokens。"""
    from business_logic.biz_spec_parse import _dim_tokens as _impl
    return _impl(spec)
_UNIT_DIM = {u: d for d, mp in _DIM_BASE.items() for u in mp}
_UNIT_ALIAS = {}
_UNIT_LABEL = {}
_KEYS_FILTER_RE = _re.compile(r"\s+WHERE\s+material_key\s+IN\s+:keys\b", _re.I)


def _strip_keys_filter(sql_txt):
    """把配置 SQL 里的 `WHERE material_key IN :keys` 去掉。

    ★ 2026-11-25：换算规则表只有几百行，按 12 万物料键分片 IN 纯属浪费（实测 18s）。
      全表取一次即可；返回的 SQL 列顺序与 unit_sql 完全一致，_take 不用改。
    """
    return _KEYS_FILTER_RE.sub("", str(sql_txt or ""))
def norm_unit(u):
    """单位归一：中文写法 → 内部键（吨→t、盒→box、个→piece …），并统一小写。

    ★ 2026-10-30：运行时 unit_alias 表数据优先（用户可覆盖），
    未命中回落 `common.units.ALIAS` 规范别名表 —— 与 GMAS（biz_geom_gate）同源。
    """
    if u is None:
        return ""
    s = str(u).strip()
    if not s:
        return ""
    if s in _UNIT_ALIAS:
        return _UNIT_ALIAS[s]
    return _ALIAS_BASE.get(s, s.lower())
def unit_label(u):
    """单位的中文显示名；未映射时显式标注 `⚠未映射(原值)`。

    ★ 2026-11-05：找不到映射不再静默返回原串（之前导致 PCS/S024/S99 等 ERP
    funitcode 直接显示成英文/代码），而是带标注意味着"请去 unit_alias 表补映射"。
    下游消费方（换算/dim_of）依赖 norm_unit 返回值，与本函数返回值无关，
    所以加标记不会污染业务计算。"""
    raw = str(u or "").strip()
    if not raw:
        return ""
    key = norm_unit(raw)
    if key in _UNIT_LABEL:
        return _UNIT_LABEL[key]
    # 没命中 → 显式标注，同时把原值也露出来方便补映射
    return f"⚠未映射({raw})"
def dim_of(u):
    """返回单位所属量纲（mass/length/area/volume/count/**form**）；未知返回 None。

    ★ 2026-10-30：形态单位（张/根/盒/箱/套…）归 form 维度，不再返回 None ——
    与 GMAS（biz_geom_gate）同一张 `common.units` 表，消除「同一单位两个量纲答案」。

    ★ 2026-11-07（审计第 10 项）：运行时 unit_alias 存的是**编号**（卷→S021），
    而量纲表键是中文/英文形态词 → norm_unit("卷")="S021" 查不到量纲 → 返回 None，
    与 common.units / biz_geom_gate 的 "form" **分叉**。
    修法：先查运行时「编号→量纲」表（由 reload_ref_data 从 erp_dict_unit 灌），
    再查静态表；两道都落空才返回 None（未知单位，如 ERP 专有量词 把/版/棵）。
    """
    s = str(u).strip() if u is not None else ""
    if not s:
        return None
    cd = _get_code_dim()
    # ① 输入本身就是 ERP 编号（如 "S021"）
    d = cd.get(s.lower())
    if d:
        return d
    # ② 运行时归一后得到的是编号（"卷" → "S021"）→ 再按编号查
    k = norm_unit(u)
    d = cd.get(str(k).lower())
    if d:
        return d
    # ③ 静态量纲表（中文形态词 / 英文内部键）
    return _UNIT_DIM.get(k)
class UnitDB:
    """单位换算库：查「1 采购单位 = ? 用量单位」。

    查找顺序（越靠前越优先）：
      ① 物料级规则  (material_key, from→to)   —— 如 M6螺丝 1盒=100个
      ② 通用规则    ('*',        from→to)     —— 如 1吨=1000kg
      ③ 同量纲兜底  _DIM_BASE                 —— 如 kg→g、m→mm
      都没有 → 返回 None，交由数据缺口上报，禁止按 1 兜底。
    """

    def __init__(self):
        self.rules = {}      # (material_key, from_u, to_u) -> {"factor","round_up","note"}
        self._load_seed()
        self._load_erp()

    def _add(self, key, fu, tu, factor, round_up=None, note=""):
        fu, tu = norm_unit(fu), norm_unit(tu)
        # ★ 2026-11-07 审计：换算因子必须是有限正数。
        #   unit_conversion 表可被人工/导入写入，旧代码 `if not factor` 只挡 0，
        #   负数与 inf 会一路算出**负采购量 / 负材料费 / 除零**，报价单还照常出数。
        #   NaN 的 `> 0` 为 False、inf 用 isfinite 拦，全部拒绝并让上层报「缺换算」。
        import math as _math
        try:
            fv = float(factor)
        except (TypeError, ValueError):
            return
        if not fu or not tu or not _math.isfinite(fv) or fv <= 0:
            return
        k0 = str(key) if key else "*"
        self.rules[(k0, fu, tu)] = {
            "factor": fv,
            "round_up": bool(CONFIG.get("purchase_round_up", False)) if round_up is None else bool(round_up),
            "note": note or "",
        }

    def _load_seed(self):
        for r in CONFIG.get("unit_conversion", []):
            self._add(r.get("material_key", "*"), r.get("from_unit"), r.get("to_unit"),
                      r.get("factor"), r.get("round_up"), r.get("note", ""))

    def _load_erp(self):
        """连库时读 unit_conversion；物料键从 material_master 实时取（不再依赖被清空的 seed_materials）。

        规则查表时按「物料级 > 通用 '*'」优先级命中，所以一次全量载入即可，无需按物料过滤。
        空 material_master 时用占位键，避免 IN 子句传空列表导致 SQL 非法。"""
        conn = CONFIG["erp"].get("connection")
        if not conn or not CONFIG["erp"].get("unit_sql"):
            return
        try:
            from sqlalchemy import create_engine, text, bindparam
            # ★ 2026-11-07 审计：走 db_common.engine() 进程级单例。
            #   旧写法每次 `new UnitDB()` 都 create_engine → 新连接池 → 每次
            #   .connect() 重登 SQL Server ~95ms；算价页反复实例化会被拖垮。
            #   CONFIG 指向**不同库**时才回退独立 engine，保持原有兼容。
            try:
                from common import db_common as _D
                _cfg = str(conn or "")
                _shared = str(_D.db_url() or "")
                same = (not _cfg) or _cfg[:60] == _shared[:60]
                eng = _D.engine() if same else create_engine(conn)
            except Exception:
                eng = create_engine(conn)
            with eng.connect() as c:
                sql_txt = CONFIG["erp"]["unit_sql"]
                stmt = text(sql_txt)
                params = {}

                def _take(rs):
                    for row in rs:
                        self._add(row[0], row[1], row[2], row[3],
                                  row[5] if len(row) > 5 else None,
                                  row[6] if len(row) > 6 else "")

                if ":keys" in sql_txt:
                    # ★ 2026-11-25 性能（用户实报「一次保存后端处理这么久」）：
                    #   旧实现把 material_master 12.3 万个 match_key 分片 155 次 IN 查这张
                    #   只有 199 行的换算表 —— 实测单次 UnitDB 装载 18s，每次重建都白花。
                    #   规则表本来就小，直接全表取一次即可（实测 0.003s）；
                    #   配置的 SQL 不认去掉 IN 的写法时才回退原分片逻辑（此时才去读物料键）。
                    _full_txt = _strip_keys_filter(sql_txt)
                    try:
                        _take(c.execute(text(_full_txt)))
                    except Exception as _full_e:               # noqa: BLE001
                        print(f"[警告] 换算表全表读取不可用，回退分片查询：{type(_full_e).__name__}: {_full_e}")
                        try:
                            keys = [row[0] for row in c.execute(
                                text("SELECT match_key FROM material_master"))]
                        except Exception:                       # noqa: BLE001
                            keys = []
                        stmt = stmt.bindparams(bindparam("keys", expanding=True))
                        _real = [k for k in keys if k]
                        _chunk = 800
                        for _i in range(0, len(_real), _chunk):
                            _take(c.execute(stmt, {"keys": _real[_i:_i + _chunk]}))
                        _take(c.execute(stmt, {"keys": ["*"]}))   # 通用行 '*' 一并取
                else:
                    _take(c.execute(stmt, params))
        except Exception as e:
            print(f"[警告] 读取 unit_conversion 失败({e})，仅用内置换算规则")

    # ---- 查询 ----
    def rule(self, material, from_u, to_u):
        fu, tu = norm_unit(from_u), norm_unit(to_u)
        if not fu or not tu:
            return None
        return self.rules.get((material, fu, tu)) or self.rules.get(("*", fu, tu))

    def factor(self, material, from_u, to_u):
        """1 to_u 等于多少个 from_u。同单位=1；查不到返回 None（= 缺换算，须报缺口）。"""
        fu, tu = norm_unit(from_u), norm_unit(to_u)
        if not fu or not tu:
            return None
        if fu == tu:
            return 1.0
        r = self.rule(material, fu, tu)
        if r:
            return r["factor"]
        # 同量纲兜底：1 to = base[to]/base[from] 个 from
        # ★ 2026-11-07：fu/tu 可能是 ERP 编号（「升」→B030、「毫升」→B031），
        #   直接查 _UNIT_DIM 会落空 → 体积类软体材料（海绵/乳胶/发泡料）
        #   **静默算不出料**（报价 0 元而非报缺换算）。
        #   改用 base_unit_of() 把编号/中文名统一解析成 DIM_BASE 里存在的内部键。
        df, bu = _base_unit_of(fu)
        d2, bu2 = _base_unit_of(tu)
        if df and d2 and df == d2 and bu and bu2:
            return _DIM_BASE[df][bu2] / _DIM_BASE[df][bu]
        return None

    def round_up(self, material, from_u, to_u):
        """该换算是否要求整单位采购（用了 0.05 盒也得买 1 盒）。"""
        r = self.rule(material, from_u, to_u)
        return bool(r["round_up"]) if r else bool(CONFIG.get("purchase_round_up", False))

    def note(self, material, from_u, to_u):
        r = self.rule(material, from_u, to_u)
        return r["note"] if r else ""

    def convert(self, value, from_u, to_u, material=""):
        """把 value（单位 from_u）换算成 to_u 的数量；缺换算返回 None。"""
        f = self.factor(material, from_u, to_u)
        if not f or value is None:
            return None
        # ★ 2026-11-07：L1 把 price/conv_qty 等列改成了 DECIMAL，SQLAlchemy
        #   读出来是 decimal.Decimal；`Decimal / float` 直接抛 TypeError（实测复现）。
        #   统一先转 float 再除，保证真实库数据进算价链路不炸。
        try:
            v = float(value)
        except (TypeError, ValueError):
            return None
        return v / f

    def describe(self, material, from_u, to_u):
        """换算说明文本，写进 Excel 供人工核对：『1吨=1000kg』『1盒=100个』"""
        fu, tu = norm_unit(from_u), norm_unit(to_u)
        f = self.factor(material, fu, tu)
        if f is None:
            return f"缺换算 {unit_label(fu)}→{unit_label(tu)}"
        s = f"1{unit_label(tu)}={f:g}{unit_label(fu)}"
        if self.round_up(material, fu, tu):
            s += "·整单位进位"
        return s
def unit_db():
    """UnitDB 单例：避免每个部件都重新解析一遍换算表。"""
    global _UDB
    if _UDB is None:
        _UDB = UnitDB()
    return _UDB
def reset_unit_db():
    """丢弃所有单例缓存（换算/物料/工艺/engine），下次取数全部重读 CONFIG/库。

    界面改完物料、工艺、单位或引用配置后都会调它做热刷新，
    一并清掉物料库/工艺库单例与 engine 缓存，避免估价用到改之前的旧快照。"""
    global _UDB, _MDB, _ENG
    _UDB = None
    _MDB = None
    _PDB_CACHE.clear()
    _ENG = None
