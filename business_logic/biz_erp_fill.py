# -*- coding: utf-8 -*-
"""biz_erp_fill —— ERP 编码映射 / BOM 补齐 / 主数据全量同步 / BOM 复核（2026-10-21）。

口径（用户 2026-10-21 明确）
---------------------------
    material_master.match_key     = 设计图纸上的物料编码（BOM 的 material 用它匹配）
    material_master.material_code = ERP 物料编码（一一对应的目标字段）

全量同步（2026-10-21 扩展）
--------------------------
    ERP → 本地六类主数据：物料库、单位换算、工艺路线主表、工艺路线明细、
    材料密度、单位别名。每类独立批次、独立 upsert；只读 ERP，不回写。
    本地有、ERP 没有的行不删除。

BOM 复核（2026-10-21）
----------------------
    review_all() / check_bom() 逐行重新匹配，列出「无法对应 ERP 编号」的缺口：
    未找到 / 名称重名 / 锁定编码失效 / 物料缺 ERP 编码。

匹配优先级（高 → 低）
---------------------
    0. 人工锁定（erp_bom_link.locked=1）
    1. BOM 行 material 精确等于 match_key（主路径）
    2. BOM 行 part_type / part_no 精确等于 match_key（外购标准件常把型号写在图号）
    3. BOM 行已带 erp_material_code 且能在物料库命中
    4. 名称唯一命中
    5. 名称 + 规格命中
    未命中 → erp_match_status = not_found / ambiguous，不改任何字段

补齐策略（铁律）
----------------
    · 只补空：erp_material_code / erp_match_status / erp_type 与主数据空缺字段；
    · 绝不覆盖图纸数量、用量、规格、材质（ERP 不能反过来改设计 BOM）；
    · erp_type 只作参考列，不覆盖 make_type（自制/外购仍以图纸判定为准）；
    · 人工锁定行永远跳过。

落库
----
    写入走引擎唯一漏斗 db_save_parse()（parts_json + cad_parse_parts 一起更新），
    不在这里另写一套 INSERT，避免两条链路口径漂移。
"""

import datetime as dt
import os as _os
import re
import sys as _sys
import uuid
from collections import Counter
from decimal import Decimal as _Decimal

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT, _os.path.join(_ROOT, "business_logic"), _os.path.join(_ROOT, "common")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

from sqlalchemy import text

# 写进 BOM 行的 ERP 字段（与 engine_bom.PARSE_PART_COLS / web_api._PART_FIELDS 三处同名）
ERP_PART_FIELDS = ("erp_material_code", "erp_match_status", "erp_type")

LINK_SQL = """
CREATE TABLE erp_bom_link (
    pdf_name      NVARCHAR(255) NOT NULL,
    row_key       NVARCHAR(255) NOT NULL,
    seq           INT               NULL,
    part_no       NVARCHAR(64)      NULL,
    name          NVARCHAR(255)     NULL,
    match_key     NVARCHAR(128)     NULL,
    material_code NVARCHAR(64)      NULL,
    match_status  NVARCHAR(32)      NULL,
    locked        BIT           NOT NULL DEFAULT 0,
    source        NVARCHAR(32)      NULL,
    note          NVARCHAR(500)     NULL,
    created_at    DATETIME          NULL,
    updated_at    DATETIME          NULL,
    CONSTRAINT PK_erp_bom_link PRIMARY KEY (pdf_name, row_key)
)"""

BATCH_SQL = """
CREATE TABLE erp_sync_batch (
    batch_id    NVARCHAR(64)  NOT NULL,
    biz_type    NVARCHAR(32)  NOT NULL,
    source      NVARCHAR(255)     NULL,
    started_at  DATETIME          NULL,
    finished_at DATETIME          NULL,
    total       INT               NULL,
    inserted    INT               NULL,
    updated     INT               NULL,
    skipped     INT               NULL,
    failed      INT               NULL,
    status      NVARCHAR(16)      NULL,
    message     NVARCHAR(1000)    NULL,
    CONSTRAINT PK_erp_sync_batch PRIMARY KEY (batch_id)
)"""

LOG_SQL = """
CREATE TABLE erp_sync_log (
    id         INT IDENTITY(1,1) NOT NULL,
    batch_id   NVARCHAR(64)      NULL,
    level      NVARCHAR(16)      NULL,
    item       NVARCHAR(128)     NULL,
    message    NVARCHAR(1000)    NULL,
    created_at DATETIME          NULL,
    CONSTRAINT PK_erp_sync_log PRIMARY KEY (id)
)"""

_READY = set()


# ================================================================
# 全量同步数据集（2026-10-21）
# ----------------------------------------------------------------
# 口径：ERP 只读；本地表是计价唯一事实来源。六类数据各自一个批次，
# 一张表失败不阻断其它表。key = 本地 upsert 键；view = ERP 默认视图名。
# 字段长度/枚举约束见 docs/ERP对接需求_表结构与数据要求_20261021.md。
# ================================================================
DATASETS = {
    "material": {
        "label": "物料库",
        "table": "material_master",
        "view": "v_erp_item",
        "key": ("match_key",),
        "cols": ("material_code", "match_key", "name", "category", "density", "price",
                 "price_unit", "usage_unit", "purchase_unit", "spec_note", "currency",
                 "brand", "std_thickness", "finish", "supplier", "price_basis",
                 "spec_shape",
                 # ★ 2026-11-23 用户口径「物料库得把长宽高取过来」：ERP fnl/fnw/fnh
                 #   落到物料库长/宽/高，BOM 材料行只读这三列。
                 "length_mm", "width_mm", "height_mm"),
    },
    "unit_conversion": {
        "label": "单位换算",
        "table": "unit_conversion",
        "view": "v_erp_unit_conversion",
        "key": ("material_key", "from_unit", "to_unit"),
        "cols": ("material_key", "from_unit", "to_unit", "factor", "dimension",
                 "round_up", "note"),
    },
    "routing_master": {
        "label": "工艺路线主表",
        "table": "routing_master",
        "view": "v_erp_routing_master",
        "key": ("routing_code",),
        "cols": ("routing_code", "owner_code", "owner_type", "name", "version"),
    },
    "routing_detail": {
        "label": "工艺路线明细",
        "table": "routing_detail",
        "view": "v_erp_routing_detail",
        # 本地历史数据存在同一 (routing_code, seq) 多条工序（脏数据），
        # 故用「路线+工序号+工序名」做 upsert 键，避免把不同工序互相覆盖。
        # ERP 侧仍要求 (routing_code, seq) 唯一（见给 ERP 的数据要求文档）。
        "key": ("routing_code", "seq", "proc_name"),
        "cols": ("routing_code", "seq", "proc_name", "unit_price", "price_unit",
                 "currency", "std_hours", "process_category"),
    },
    "material_density": {
        "label": "材料密度",
        "table": "material_density",
        "view": "v_erp_item_density",
        "key": ("match_key",),
        "cols": ("match_key", "density", "note"),
    },
    "unit_alias": {
        "label": "单位别名",
        "table": "unit_alias",
        "view": "v_erp_unit_alias",
        "key": ("alias",),
        "cols": ("alias", "unit", "note"),
    },
}
DATASET_ORDER = tuple(DATASETS)

# ERP 侧字段名允许的别名（左=本地列，右=ERP 视图里可能出现的列名）
_FIELD_ALIASES = {
    "material": {
        "material_code": ("material_code", "item_code", "erp_material_code", "inventory_code"),
        "match_key": ("match_key", "drawing_code", "design_code", "drawing_no"),
        "name": ("name", "item_name", "material_name"),
        "category": ("category", "category_name", "category_code"),
        "density": ("density",),
        "price": ("price", "latest_price", "std_cost", "unit_price"),
        "price_unit": ("price_unit", "base_unit", "purchase_unit"),
        "usage_unit": ("usage_unit", "inventory_unit", "base_unit"),
        "purchase_unit": ("purchase_unit", "base_unit", "inventory_unit"),
        "spec_note": ("spec_note", "spec_model", "spec"),
        "currency": ("currency",),
        "brand": ("brand",),
        "std_thickness": ("std_thickness", "thickness"),
        # ★ 2026-11-23：物料库长宽高 —— 源字段即 ERP 主档 fnl/fnw/fnh
        "length_mm": ("length_mm", "fnl", "net_length", "length"),
        "width_mm": ("width_mm", "fnw", "net_width", "width"),
        "height_mm": ("height_mm", "fnh", "net_height", "height", "thickness"),
        "finish": ("finish", "surface_finish"),
        "supplier": ("supplier", "supplier_name"),
        "price_basis": ("price_basis",),
        "spec_shape": ("spec_shape", "shape"),
    },
    "unit_conversion": {
        "material_key": ("material_key", "item_code", "material_code"),
        "from_unit": ("from_unit", "source_unit"),
        "to_unit": ("to_unit", "target_unit"),
        "factor": ("factor", "rate", "conversion_factor"),
        "dimension": ("dimension", "unit_group"),
        "round_up": ("round_up", "must_round"),
        "note": ("note", "remark"),
    },
    "routing_master": {
        "routing_code": ("routing_code", "route_code"),
        "owner_code": ("owner_code", "owner_item_code", "item_code"),
        "owner_type": ("owner_type",),
        "name": ("name", "routing_name"),
        "version": ("version",),
    },
    "routing_detail": {
        "routing_code": ("routing_code", "route_code"),
        "seq": ("seq", "op_seq", "operation_seq"),
        "proc_name": ("proc_name", "process_name", "operation_name"),
        "unit_price": ("unit_price", "price", "process_price"),
        "price_unit": ("price_unit", "base_unit"),
        "currency": ("currency",),
        "std_hours": ("std_hours", "standard_hours"),
        "process_category": ("process_category", "process_type"),
    },
    "material_density": {
        "match_key": ("match_key", "item_code", "material_code"),
        "density": ("density",),
        "note": ("note", "remark"),
    },
    "unit_alias": {
        "alias": ("alias", "unit_alias", "unit_name"),
        "unit": ("unit", "unit_code"),
        "note": ("note", "remark"),
    },
}

_OWNER_TYPES = {
    "product": "product", "产品": "product", "成品": "product",
    "component": "component", "部件": "component", "组件": "component",
    "assembly": "component", "drawing": "drawing", "图纸": "drawing",
}

_PROC_DICT_RE = re.compile(r"""['"]name['"]\s*:\s*['"]([^'"]+)""")


def _s(v):
    return "" if v is None else str(v).strip()


def _pick(d, names, default=None):
    for n in names:
        if n in d:
            v = d[n]
            if v is not None and (not isinstance(v, str) or v.strip()):
                return v
    return default


def _fit(v, n, label):
    s = _s(v)
    if len(s) > n:
        raise ValueError("%s 超长（%d > %d）：%s" % (label, len(s), n, s[:40]))
    return s


def _dec(v):
    if v is None:
        return None
    s = str(v).strip().replace(",", "")
    if not s:
        return None
    try:
        return _Decimal(s)
    except Exception:                                            # noqa: BLE001
        raise ValueError("数值格式非法：%r" % (v,))


def _int(v):
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    try:
        return int(v)
    except Exception:                                            # noqa: BLE001
        raise ValueError("整数格式非法：%r" % (v,))


def _flag(v):
    return 1 if str(v or "").strip().lower() in ("1", "true", "yes", "y", "是") else 0


def _norm_proc(v):
    s = _s(v)
    m = _PROC_DICT_RE.search(s) if s.startswith("{") else None
    return (m.group(1).strip() if m else s)[:32]


# ---- 源行 → 本地行（每种数据集一个纯函数，返回 (row, warnings)） ----
def _norm_material(d):
    a = _FIELD_ALIASES["material"]
    warns = []
    code = _fit(_pick(d, a["material_code"]), 32, "material_code")
    mk = _fit(_pick(d, a["match_key"]) or code, 32, "match_key")
    name = _fit(_pick(d, a["name"]) or mk, 64, "name")
    if not mk:
        raise ValueError("缺 match_key / material_code")
    price = _dec(_pick(d, a["price"]))
    if price is None:
        price = _Decimal("0")
        warns.append("单价为空，按 0 落库（计价前必须补价）")
    # ★ 2026-11-07（用户口径「前端显示名称，数据库存编号，把 erp 同步下来的单位
    #   全部都替换」）：ERP 回填的中文单位写法（公斤/米/套…）在落库前统一换成
    #   unit_alias 编号（kg/m/set…）。识别不了（—、元/m³ 复合写法）保留原值，
    #   界面按「ERP未对应」提示人工处理。别名表读失败时退回原值，不阻断回填。
    def _unit_code(raw, label):
        v = _s(raw)
        if not v:
            return v
        try:
            from business_logic import biz_unit as _bu
            c = _bu.to_code(v)
            if c is None:
                warns.append("%s「%s」未识别为单位别名，按原样落库（ERP未对应）" % (label, v))
                return v[:8]
            return c[:8]
        except Exception:                                        # noqa: BLE001
            return v[:8]
    usage = _unit_code(_pick(d, a["usage_unit"]) or _pick(d, a["price_unit"]) or "piece",
                       "usage_unit")
    purchase = _unit_code(_pick(d, a["purchase_unit"]) or usage, "purchase_unit")
    return ({
        "material_code": code or mk,
        "match_key": mk,
        "name": name,
        "category": _fit(_pick(d, a["category"]), 32, "category"),
        "density": _dec(_pick(d, a["density"])),
        "price": price,
        "price_unit": _unit_code(_pick(d, a["price_unit"]) or usage, "price_unit"),
        "usage_unit": usage,
        "purchase_unit": purchase,
        "spec_note": _fit(_pick(d, a["spec_note"]), 64, "spec_note"),
        "currency": _fit(_pick(d, a["currency"]) or "RMB", 8, "currency"),
        "brand": _fit(_pick(d, a["brand"]), 64, "brand"),
        "std_thickness": _dec(_pick(d, a["std_thickness"])),
        # ★ 2026-11-23：长宽高（mm）—— 只认 ERP 主档 fnl/fnw/fnh，不解析 spec_note
        "length_mm": _dec(_pick(d, a["length_mm"])),
        "width_mm": _dec(_pick(d, a["width_mm"])),
        "height_mm": _dec(_pick(d, a["height_mm"])),
        "finish": _fit(_pick(d, a["finish"]), 64, "finish"),
        "supplier": _fit(_pick(d, a["supplier"]), 64, "supplier"),
        "price_basis": _fit(_pick(d, a["price_basis"]), 20, "price_basis"),
        "spec_shape": _fit(_pick(d, a["spec_shape"]), 32, "spec_shape"),
    }, warns)


def _norm_unit_conversion(d):
    a = _FIELD_ALIASES["unit_conversion"]
    fu = _fit(_pick(d, a["from_unit"]), 16, "from_unit")
    tu = _fit(_pick(d, a["to_unit"]), 16, "to_unit")
    factor = _dec(_pick(d, a["factor"]))
    if not fu or not tu:
        raise ValueError("缺 from_unit / to_unit")
    if factor is None or factor <= 0:
        raise ValueError("factor 必须大于 0（口径：1 to_unit = factor from_unit）")
    return ({
        "material_key": _fit(_pick(d, a["material_key"]) or "*", 32, "material_key"),
        "from_unit": fu,
        "to_unit": tu,
        "factor": factor,
        "dimension": _fit(_pick(d, a["dimension"]), 16, "dimension"),
        "round_up": _flag(_pick(d, a["round_up"])),
        "note": _fit(_pick(d, a["note"]), 128, "note"),
    }, [])


def _norm_routing_master(d):
    a = _FIELD_ALIASES["routing_master"]
    code = _fit(_pick(d, a["routing_code"]), 32, "routing_code")
    owner = _fit(_pick(d, a["owner_code"]), 32, "owner_code")
    raw_type = _s(_pick(d, a["owner_type"])).lower()
    owner_type = _OWNER_TYPES.get(raw_type, raw_type)
    if not code or not owner:
        raise ValueError("缺 routing_code / owner_code")
    if not owner_type:
        raise ValueError("缺 owner_type（product / component / drawing）")
    return ({
        "routing_code": code,
        "owner_code": owner,
        "owner_type": _fit(owner_type, 8, "owner_type"),
        "name": _fit(_pick(d, a["name"]), 64, "name"),
        "version": _fit(_pick(d, a["version"]), 16, "version"),
    }, [])


def _norm_routing_detail(d):
    a = _FIELD_ALIASES["routing_detail"]
    warns = []
    code = _fit(_pick(d, a["routing_code"]), 32, "routing_code")
    seq = _int(_pick(d, a["seq"]))
    proc = _norm_proc(_pick(d, a["proc_name"]))
    if not code:
        raise ValueError("缺 routing_code")
    if seq is None or seq <= 0:
        raise ValueError("seq 必须为正整数")
    if not proc:
        raise ValueError("缺 proc_name")
    price = _dec(_pick(d, a["unit_price"]))
    if price is None:
        price = _Decimal("0")
        warns.append("工序单价为空，按 0 落库（计价前必须补价）")
    return ({
        "routing_code": code,
        "seq": seq,
        "proc_name": proc,
        "unit_price": price,
        "price_unit": _fit(_pick(d, a["price_unit"]) or "piece", 8, "price_unit"),
        "currency": _fit(_pick(d, a["currency"]) or "RMB", 8, "currency"),
        "std_hours": _dec(_pick(d, a["std_hours"])),
        "process_category": _fit(_pick(d, a["process_category"]), 16, "process_category"),
    }, warns)


def _norm_material_density(d):
    a = _FIELD_ALIASES["material_density"]
    mk = _fit(_pick(d, a["match_key"]), 32, "match_key")
    density = _dec(_pick(d, a["density"]))
    if not mk:
        raise ValueError("缺 match_key")
    if density is None or density <= 0:
        raise ValueError("density 必须大于 0")
    return ({
        "match_key": mk,
        "density": density,
        "note": _fit(_pick(d, a["note"]), 128, "note"),
    }, [])


def _norm_unit_alias(d):
    a = _FIELD_ALIASES["unit_alias"]
    alias = _fit(_pick(d, a["alias"]), 32, "alias")
    unit = _fit(_pick(d, a["unit"]), 16, "unit")
    if not alias or not unit:
        raise ValueError("缺 alias / unit")
    return ({
        "alias": alias,
        "unit": unit,
        "note": _fit(_pick(d, a["note"]), 128, "note"),
    }, [])


_NORMALIZERS = {
    "material": _norm_material,
    "unit_conversion": _norm_unit_conversion,
    "routing_master": _norm_routing_master,
    "routing_detail": _norm_routing_detail,
    "material_density": _norm_material_density,
    "unit_alias": _norm_unit_alias,
}


# ---------------------------------------------------------------- 连接
def _local_url():
    from common.db_common import db_url
    return db_url()


def _erp_cfg():
    try:
        from common.app_config import erp_settings_dict
        return erp_settings_dict()
    except Exception:                                            # noqa: BLE001
        return {}


def _source_url():
    return str(_erp_cfg().get("source_connection") or "").strip()


_ENGINES = {}


def _engine(url=None):
    """按连接串缓存 engine（本模块只读/同步用，与引擎主连接池互不影响）。"""
    url = str(url or _local_url())
    if url not in _ENGINES:
        from sqlalchemy import create_engine
        _ENGINES[url] = create_engine(url, pool_pre_ping=True)
    return _ENGINES[url]


def _is_local_source():
    """未配置外部 ERP 源 = 本地 material_master 即 ERP 主数据。"""
    return not _source_url()


# ---------------------------------------------------------------- 建表
def _table_exists(conn, name):
    return bool(conn.execute(text(
        "SELECT 1 FROM INFORMATION_SCHEMA.TABLES "
        "WHERE TABLE_TYPE='BASE TABLE' AND TABLE_NAME=:n"), {"n": name}).first())


def ensure_tables():
    """幂等建表：erp_bom_link / erp_sync_batch / erp_sync_log。失败抛异常由 API 翻译。"""
    eng = _engine()
    key = str(eng.url)
    if key in _READY:
        return True
    with eng.begin() as c:
        for name, ddl in (("erp_bom_link", LINK_SQL),
                          ("erp_sync_batch", BATCH_SQL),
                          ("erp_sync_log", LOG_SQL)):
            if not _table_exists(c, name):
                c.execute(text(ddl))
                print(f"[补表] 库内缺少 {name} → 已自动建表（ERP 映射/同步审计）")
    _READY.add(key)
    return True


# ---------------------------------------------------------------- 主数据索引
_MATERIAL_IDX_CACHE = {"sig": None, "idx": None}


def _material_index_sig():
    """物料主档签名（行数 + 最大 updated_at + 内存世代）。查不到返回 None（=不缓存）。

    ★ 2026-11-25：加 mdb_gen() —— 就地 patch（补价/改单位）只动内存、不写库，
      库签名不会变；世代号一变即视为「物料行有过更新」，索引缓存要重建。
    """
    try:
        from backend.bom_master_data import material_db_sig, mdb_gen
        return (material_db_sig(), mdb_gen())
    except Exception:                                            # noqa: BLE001
        return None


def _rows_from_material_db():
    """复用 backend.bom_master_data 的内存物料库（字段面完全覆盖本索引所需）。

    返回 [dict]（含 match_key），不可用时返回 None。

    ★ 2026-11-25（用户口径「物料库应该有索引和唯一值匹配，不应该这么慢」）：
      12.3 万行 × 10 列全表读 ≈1.5~2s，MaterialDB 已把 match_key/material_code/
      name/category/density/price/price_unit/usage_unit/purchase_unit/spec_note
      全部装进内存 → 直接取它的 rows，零 SQL。未装载/异常回退原 SQL。
    """
    try:
        from backend.bom_master_data import material_db
        db = material_db()
        return [dict(v, match_key=k) for k, v in db.rows.items()]
    except Exception:                                            # noqa: BLE001
        return None


def material_index(rows=None):
    """读物料主数据 → {by_key, by_code, by_name}，键统一小写去空白。

    by_key  : match_key（设计图纸编码）→ row
    by_code : material_code（ERP 编码）→ row
    by_name : name → [row, ...]（判重名用）

    ★ 2026-11-25 性能（用户实报「一次保存后端处理这么久，就这点数据」）：
      旧实现每次调用都全表读 material_master（12.3 万行 × 10 列 ≈1.5~2s）再建索引，
      ERP 复核载荷 / 缺口处理每轮都跑一次。改为按「行数 + 最大 updated_at」签名缓存：
      主档没变直接复用；真改了（补价/取号/同步）签名变，自动重建。
      rows 显式传入时保持原语义（用调用方给的行，不缓存）。
    """
    if rows is None:
        _sig = _material_index_sig()
        _c = _MATERIAL_IDX_CACHE
        if _sig is not None and _c["idx"] is not None and _c["sig"] == _sig:
            return _c["idx"]
        rows = _rows_from_material_db()          # ★ 2026-11-25：优先复用内存物料库（零 SQL）
        if rows is None:
            with _engine().connect() as c:
                rows = [dict(r) for r in c.execute(text(
                    "SELECT match_key, material_code, name, category, density, price, "
                    "price_unit, usage_unit, purchase_unit, spec_note FROM material_master"
                )).mappings().all()]
        _build = True
    else:
        _sig = None
        _build = False
    idx = {"by_key": {}, "by_code": {}, "by_name": {}, "rows": list(rows or [])}
    for r in idx["rows"]:
        r = dict(r or {})
        k = _norm(r.get("match_key"))
        cd = _norm(r.get("material_code"))
        nm = _norm(r.get("name"))
        if k:
            idx["by_key"].setdefault(k, r)
        if cd:
            idx["by_code"].setdefault(cd, r)
        if nm:
            idx["by_name"].setdefault(nm, []).append(r)
    if _build and _sig is not None:
        _MATERIAL_IDX_CACHE["sig"] = _sig
        _MATERIAL_IDX_CACHE["idx"] = idx
    return idx


def _norm(v):
    return str(v or "").strip().lower()


def _row_key(i, p):
    return ("%d|%s|%s" % (int(i), p.get("part_no") or "", p.get("name") or ""))[:255]


# ---------------------------------------------------------------- 匹配
def _hit(row, status, how, matched_by):
    return {"row": row, "status": status, "how": how, "matched_by": matched_by}


def match_part(p, idx, link=None):
    """单行匹配（纯函数）。返回 result dict（不修改 p）。"""
    p = p or {}
    # 0) 人工锁定
    if link and link.get("locked") and link.get("material_code"):
        row = idx["by_code"].get(_norm(link.get("material_code")))
        if row:
            return _hit(row, "manual", "人工锁定", "locked")
        return {"row": None, "status": "manual_missing", "how": "人工锁定但物料库无该编码",
                "matched_by": "locked"}
    # 1) 图纸编码 = match_key（material 是主路径）
    for field in ("material", "part_type", "part_no"):
        k = _norm(p.get(field))
        if k and k in idx["by_key"]:
            return _hit(idx["by_key"][k], "matched", "%s = match_key" % field, field)
    # 2) 已带 ERP 编码
    cur = _norm(p.get("erp_material_code"))
    if cur and cur in idx["by_code"]:
        return _hit(idx["by_code"][cur], "matched", "已有 ERP 编码命中", "erp_material_code")
    # 3) 名称唯一
    nm = _norm(p.get("name"))
    if nm:
        hits = idx["by_name"].get(nm) or []
        if len(hits) == 1:
            return _hit(hits[0], "matched_by_name", "名称唯一命中", "name")
        if len(hits) > 1:
            return {"row": None, "status": "ambiguous", "how": "名称命中 %d 条，需人工绑定" % len(hits),
                    "matched_by": "name"}
    return {"row": None, "status": "not_found", "how": "图纸编码/名称均未命中物料库", "matched_by": ""}


def load_links(pdf_name):
    """读该图纸的人工绑定 → {row_key: link}。表不存在/连不上返回空。"""
    try:
        ensure_tables()
        with _engine().connect() as c:
            rows = c.execute(text(
                "SELECT row_key, seq, part_no, name, match_key, material_code, match_status, "
                "locked, source, note FROM erp_bom_link WHERE pdf_name=:k"),
                {"k": pdf_name}).mappings().all()
        return {str(r["row_key"]): dict(r) for r in rows}
    except Exception:                                            # noqa: BLE001
        return {}


def _drawing_types(part_nos):
    """按图号批量取 drawing_spec.erp_type → {drawing_no: erp_type}。失败返回空。"""
    nos = [str(x).strip() for x in (part_nos or []) if str(x or "").strip()]
    if not nos:
        return {}
    out = {}
    try:
        with _engine().connect() as c:
            # 分批 IN，避免参数过多
            for i in range(0, len(set(nos)), 500):
                chunk = list(dict.fromkeys(nos[i:i + 500]))
                ph = ",".join(":n%d" % j for j in range(len(chunk)))
                params = {"n%d" % j: v for j, v in enumerate(chunk)}
                for r in c.execute(text(
                        "SELECT drawing_no, erp_type FROM drawing_spec WHERE drawing_no IN (%s)" % ph),
                        params).mappings().all():
                    out[str(r["drawing_no"]).strip()] = str(r["erp_type"] or "").strip()
    except Exception:                                            # noqa: BLE001
        return {}
    return out


def _diff_item(i, p, res, dtypes):
    """一行 → 预览条目（含将写入的值）。"""
    row = res.get("row") or {}
    code = str(row.get("material_code") or "").strip()
    erp_type = dtypes.get(str(p.get("part_no") or "").strip(), "")
    fills = {}
    if code and str(p.get("erp_material_code") or "").strip() != code:
        fills["erp_material_code"] = code
    if str(p.get("erp_match_status") or "") != res["status"]:
        fills["erp_match_status"] = res["status"]
    if erp_type and str(p.get("erp_type") or "") != erp_type:
        fills["erp_type"] = erp_type
    # ★ 2026-11-06 fid 口径统一：命中了物料主档 → 行的 fid 必须就是主档 fid
    #   （已有 fid 的不动，只有空/与主档不一致时才改；主档没有 fid 时下面补全阶段会建）
    _mfid = str(row.get("fid") or "").strip()
    if _mfid and str(p.get("fid") or "").strip() != _mfid:
        fills["fid"] = _mfid
    # 主数据空缺字段（只补空，不改已有值）
    master_fill = {}
    for src, dst in (("usage_unit", "usage_unit"), ("purchase_unit", "purchase_unit"),
                     ("spec_note", "spec_note")):
        val = str(row.get(src) or "").strip()
        if val and not str(p.get(dst) or "").strip():
            master_fill[dst] = val
    return {
        "seq": int(i),
        "part_no": p.get("part_no") or "",
        "name": p.get("name") or "",
        "material": p.get("material") or "",
        "match_key": row.get("match_key") or "",
        "erp_material_code": code,
        "erp_material_name": row.get("name") or "",
        "erp_type": erp_type,
        "status": res["status"],
        "how": res["how"],
        "matched_by": res["matched_by"],
        "fills": fills,
        "master_fill": master_fill,
        "changed": bool(fills or master_fill),
    }


def fill_bom(pdf_name, dry_run=True):
    """按 match_key → material_code 补齐当前图纸的 BOM 行。

    dry_run=True 只算差异不写库；False 时整份重新走 db_save_parse() 落库。
    返回 {ok, dry_run, stats:{total,matched,ambiguous,not_found,changed}, items:[...]}。
    """
    from backend import engine_bom as m
    key = str(pdf_name or "").strip()
    if not key:
        raise ValueError("文件名不能为空")
    rec = m.db_load_parse(key) or {}
    parts = list(rec.get("parts") or [])
    if not parts:
        raise ValueError("该图纸没有 BOM 行，无法补齐")

    ensure_tables()
    idx = material_index()
    links = load_links(key)
    dtypes = _drawing_types([p.get("part_no") for p in parts])

    items, stats = [], {"total": len(parts), "matched": 0, "ambiguous": 0,
                        "not_found": 0, "changed": 0, "manual": 0}
    for i, p in enumerate(parts):
        res = match_part(p, idx, links.get(_row_key(i, p)))
        it = _diff_item(i, p, res, dtypes)
        items.append(it)
        st = it["status"]
        if st in ("matched", "matched_by_name"):
            stats["matched"] += 1
        elif st == "manual":
            stats["manual"] += 1
            stats["matched"] += 1
        elif st == "ambiguous":
            stats["ambiguous"] += 1
        else:
            stats["not_found"] += 1
        if it["changed"]:
            stats["changed"] += 1

    if dry_run:
        return {"ok": True, "dry_run": True, "stats": stats, "items": items,
                "note": "预览：未写库。确认后传 dry_run=false 应用。"}

    # ---- 写库 ----
    # ★ 2026-11-06（用户口径「补全的时候把 fid 新增过去」）：补全前先让每一行都有
    #   物料主档 fid —— 命中就用主档的，判不出就**当场新增主档行**并把 fid 建出来。
    #   这样「补全」和「产生数据」两条路用的 fid 完全一致，取号回显才对得上账。
    #   created>0 时打印：主档新增是可见的副作用，不能静默。
    fid_created = 0
    try:
        from common.material_fid import fid_index
        _fidx = fid_index()
        for it in items:
            p = parts[it["seq"]]
            # 已有 fid 且与主档一致 → 什么都不做（省一次查询后的写入）
            _cur = str(p.get("fid") or "").strip()
            _f, _src = _fidx.fid_of_or_new(p, create=True)
            if _src == "created":
                fid_created += 1
            if _f and _cur != _f:
                it.setdefault("fills", {})["fid"] = _f
        if fid_created:
            print(f"[补全] 物料主档新增 {fid_created} 行（fid 由此发放）")
            _fidx.reset()
    except Exception as e:                                        # noqa: BLE001
        print(f"[提示] 补全时 fid 对齐失败（不阻断补全）：{type(e).__name__}: {e}")

    for it in items:
        p = parts[it["seq"]]
        for f, v in it["fills"].items():
            p[f] = v
        for f, v in it["master_fill"].items():
            p[f] = v
    rec["parts"] = parts
    # 唯一漏斗：与界面保存完全同一条路径（parts_json + cad_parse_parts）
    save_kwargs = {
        "key": key,
        "parts": parts,
        "assemblies": rec.get("assemblies") or [],
        "product_name": rec.get("product_name", ""),
        "source": rec.get("source") or "manual",
    }
    m.db_save_parse(**save_kwargs)

    # 落库后重新读一遍：db_save_parse 会做材质分层与标识唯一化，行数/件号可能微调；
    # 绑定表必须按「最终落库的行」写，否则下次补齐全部错位。
    try:
        parts_saved = list((m.db_load_parse(key) or {}).get("parts") or [])
    except Exception:                                            # noqa: BLE001
        parts_saved = []
    if len(parts_saved) != len(parts):
        parts_saved = parts

    # 审计：已确认映射落 erp_bom_link（人工锁定行永不覆盖）
    batch = _new_batch("fill", "local", stats["total"])
    now = dt.datetime.now()
    with _engine().begin() as c:
        for it in items:
            if not it["erp_material_code"]:
                continue
            p_saved = parts_saved[it["seq"]] if it["seq"] < len(parts_saved) else parts[it["seq"]]
            rk = _row_key(it["seq"], p_saved)
            old = links.get(rk) or {}
            params = {
                "pdf_name": key, "row_key": rk, "seq": it["seq"],
                "part_no": str(p_saved.get("part_no") or "")[:64],
                "name": str(p_saved.get("name") or "")[:255],
                "match_key": it["match_key"][:128], "material_code": it["erp_material_code"][:64],
                "match_status": it["status"][:32], "source": "auto",
                "note": it["how"][:500], "updated_at": now,
            }
            if old:
                if old.get("locked"):
                    continue
                c.execute(text(
                    "UPDATE erp_bom_link SET seq=:seq, part_no=:part_no, name=:name, "
                    "match_key=:match_key, material_code=:material_code, "
                    "match_status=:match_status, source=:source, note=:note, updated_at=:updated_at "
                    "WHERE pdf_name=:pdf_name AND row_key=:row_key"), params)
            else:
                params["created_at"] = now
                c.execute(text(
                    "INSERT INTO erp_bom_link (pdf_name, row_key, seq, part_no, name, match_key, "
                    "material_code, match_status, locked, source, note, created_at, updated_at) "
                    "VALUES (:pdf_name, :row_key, :seq, :part_no, :name, :match_key, "
                    ":material_code, :match_status, 0, :source, :note, :created_at, :updated_at)"),
                    params)
        _finish_batch(c, batch, stats, "success",
                      "补齐 %d 行，变更 %d 行" % (stats["total"], stats["changed"]))
    return {"ok": True, "dry_run": False, "stats": stats, "items": items,
            "batch_id": batch["batch_id"], "note": "已写库"} 


# ---------------------------------------------------------------- 人工绑定
def search_materials(q="", limit=20):
    """人工绑定时按 ERP 编码 / 图纸编码 / 名称模糊查物料（SQL LIKE，最多 200 条）。"""
    kw = str(q or "").strip()
    n = max(1, min(int(limit or 20), 200))
    with _engine().connect() as c:
        if kw:
            like = "%" + kw + "%"
            # ★ 2026-11-28（用户实报「选材料了，尺寸和价格没带回树表」）：
            #   选择器要把「尺寸/板厚」一起给前端（spec_note 形如 2440*1220*16），
            #   选中后回填到树表规格列；价格本来就是这里返回的 price/price_unit。
            rows = c.execute(text(
                "SELECT TOP %d match_key, material_code, name, category, price, price_unit, "
                "usage_unit, purchase_unit, spec_note, std_thickness, length_mm, width_mm, height_mm "
                "FROM material_master "
                "WHERE material_code LIKE :q OR match_key LIKE :q OR name LIKE :q "
                "ORDER BY material_code" % n), {"q": like}).mappings().all()
        else:
            rows = c.execute(text(
                "SELECT TOP %d match_key, material_code, name, category, price, price_unit, "
                "usage_unit, purchase_unit, spec_note, std_thickness, length_mm, width_mm, height_mm "
                "FROM material_master ORDER BY material_code" % n)
            ).mappings().all()
    # price 是 DECIMAL 列 → 转 float，避免接口序列化 500
    out = []
    for r in rows:
        d = dict(r)
        for k, v in d.items():
            if isinstance(v, _Decimal):
                d[k] = float(v)
        out.append(d)
    return out


def manual_link(pdf_name, seq, material_code, note=""):
    """人工把某一行绑定到 ERP 物料编码（locked=1，后续自动补齐跳过）。传空编码 = 解除绑定。"""
    from backend import engine_bom as m
    key = str(pdf_name or "").strip()
    rec = m.db_load_parse(key) or {}
    parts = list(rec.get("parts") or [])
    try:
        i = int(seq)
    except (TypeError, ValueError):
        raise ValueError("seq 必须是行号")
    if i < 0 or i >= len(parts):
        raise ValueError("行号越界：%s（共 %d 行）" % (i, len(parts)))
    code = str(material_code or "").strip()
    idx = material_index()
    row = idx["by_code"].get(_norm(code)) if code else None
    if code and not row:
        raise ValueError("ERP 物料编码「%s」在物料库中不存在，请先在主数据里维护" % code)
    p = parts[i]
    if code:
        p["erp_material_code"] = code
        p["erp_match_status"] = "manual"
    else:
        p["erp_material_code"] = ""
        p["erp_match_status"] = ""
    rec["parts"] = parts
    m.db_save_parse(key=key, parts=parts, assemblies=rec.get("assemblies") or [],
                    product_name=rec.get("product_name", ""),
                    source=rec.get("source") or "manual")

    ensure_tables()
    rk = _row_key(i, p)
    now = dt.datetime.now()
    with _engine().begin() as c:
        exists = c.execute(text("SELECT 1 FROM erp_bom_link WHERE pdf_name=:k AND row_key=:r"),
                           {"k": key, "r": rk}).first()
        params = {"k": key, "r": rk, "seq": i, "part_no": str(p.get("part_no") or "")[:64],
                  "name": str(p.get("name") or "")[:255],
                  "match_key": str(row.get("match_key") or "")[:128] if row else "",
                  "code": code[:64], "st": "manual" if code else "",
                  "locked": 1 if code else 0, "note": str(note or "")[:500], "t": now}
        if exists:
            c.execute(text(
                "UPDATE erp_bom_link SET seq=:seq, part_no=:part_no, name=:name, match_key=:match_key, "
                "material_code=:code, match_status=:st, locked=:locked, source='manual', "
                "note=:note, updated_at=:t WHERE pdf_name=:k AND row_key=:r"), params)
        else:
            c.execute(text(
                "INSERT INTO erp_bom_link (pdf_name, row_key, seq, part_no, name, match_key, "
                "material_code, match_status, locked, source, note, created_at, updated_at) "
                "VALUES (:k, :r, :seq, :part_no, :name, :match_key, :code, :st, :locked, "
                "'manual', :note, :t, :t)"), params)
    return {"ok": True, "seq": i, "part_no": p.get("part_no") or "",
            "erp_material_code": code, "locked": bool(code)}


# ---------------------------------------------------------------- BOM 复核 / 缺口检验
GAP_REASON_LABELS = {
    "not_found": "未找到",
    "ambiguous": "名称重名",
    "manual_missing": "锁定编码失效",
    "no_erp_code": "物料缺ERP编码",
}


def check_bom(pdf_name, idx=None):
    """复核单份 BOM：逐行重新匹配 ERP，返回汇总 + 无法对应 ERP 编号的缺口行。

    不复用 erp_match_status 旧值，避免「补过又改主数据」后状态失真。
    """
    from backend import engine_bom as m
    key = _s(pdf_name)
    rec = m.db_load_parse(key) or {}
    parts = list(rec.get("parts") or [])
    idx = idx or material_index()
    links = load_links(key)

    stats = {"rows": len(parts), "matched": 0, "manual": 0, "ambiguous": 0,
             "not_found": 0, "no_erp_code": 0, "pending_fill": 0,
             "locked": sum(1 for x in links.values() if x.get("locked")), "gaps": 0}
    gaps = []
    for i, p in enumerate(parts):
        link = links.get(_row_key(i, p))
        res = match_part(p, idx, link)
        row = res.get("row") or {}
        status = res["status"]
        code = _s(row.get("material_code"))
        cur = _s(p.get("erp_material_code"))
        reason = ""
        reason_code = ""

        if status == "manual_missing":
            reason, reason_code = "人工锁定的 ERP 编码在物料库中不存在", "manual_missing"
        elif status == "ambiguous":
            reason, reason_code = "名称在物料库命中多条，需人工绑定", "ambiguous"
        elif status == "not_found":
            reason, reason_code = "图纸编码与名称均未命中物料库", "not_found"
        elif status in ("matched", "matched_by_name", "manual") and not code:
            reason, reason_code = "已匹配到物料行，但该行缺 ERP 编码", "no_erp_code"

        if status == "manual":
            stats["manual"] += 1
        if status in ("matched", "matched_by_name", "manual") and code:
            stats["matched"] += 1
        elif status == "ambiguous":
            stats["ambiguous"] += 1
        elif status in ("not_found", "manual_missing"):
            stats["not_found"] += 1
        elif status in ("matched", "matched_by_name", "manual"):
            stats["no_erp_code"] += 1

        if code and cur.lower() != code.lower() and not (link and link.get("locked")):
            stats["pending_fill"] += 1

        if reason:
            candidates = []
            if status == "ambiguous":
                for c in (idx["by_name"].get(_norm(p.get("name"))) or [])[:5]:
                    candidates.append({"match_key": c.get("match_key") or "",
                                       "material_code": c.get("material_code") or "",
                                       "name": c.get("name") or ""})
            gaps.append({
                "key": key, "seq": i, "part_no": _s(p.get("part_no")),
                "name": _s(p.get("name")), "material": _s(p.get("material")),
                "spec": _s(p.get("spec")), "part_type": _s(p.get("part_type")),
                "make_type": _s(p.get("make_type")),
                "status": status, "reason_code": reason_code, "reason": reason,
                "match_key": _s(row.get("match_key")),
                "erp_material_code": cur or code,
                "suggested_code": code,
                "locked": bool(link and link.get("locked")),
                "candidates": candidates,
            })

    stats["gaps"] = len(gaps)
    stats["coverage"] = round(stats["matched"] / len(parts) * 100, 1) if parts else 0.0
    return {"key": key, "product": _s(rec.get("product_name")),
            "rows": len(parts), "stats": stats, "gaps": gaps}


def review_one(pdf_name):
    """单份 BOM 复核（复核页点击某一行时用）。"""
    r = check_bom(pdf_name)
    r["ok"] = True
    r["generated_at"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return r


def review_all(limit=5000):
    """复核全部 BOM：返回逐图汇总 + 全局缺口清单（最多 limit 条）。"""
    from backend import engine_bom as m
    rows = m.db_list_parse() or []
    idx = material_index()
    drawings, gaps, reason_counts = [], [], Counter()
    total_rows = total_gaps = total_matched = 0

    for row in rows:
        name = _s(row[0] if len(row) > 0 else "")
        if not name:
            continue
        try:
            r = check_bom(name, idx=idx)
        except Exception as e:                                   # noqa: BLE001
            drawings.append({"key": name, "product": "", "rows": 0, "gaps": 0,
                             "error": "%s: %s" % (type(e).__name__, e)})
            continue
        st = r["stats"]
        total_rows += st["rows"]
        total_gaps += st["gaps"]
        total_matched += st["matched"]
        for g in r["gaps"]:
            reason_counts[g["reason_code"]] += 1
        if len(gaps) < limit:
            gaps.extend(r["gaps"][:limit - len(gaps)])
        drawings.append({
            "key": name, "product": r["product"], "rows": st["rows"],
            "matched": st["matched"], "manual": st["manual"],
            "ambiguous": st["ambiguous"], "not_found": st["not_found"],
            "no_erp_code": st["no_erp_code"], "pending_fill": st["pending_fill"],
            "locked": st["locked"], "gaps": st["gaps"], "coverage": st["coverage"],
            "source": _s(row[2] if len(row) > 2 else ""),
            "time": str(row[3] or "")[:19] if len(row) > 3 else "",
        })

    drawings.sort(key=lambda x: (-int(x.get("gaps") or 0), str(x.get("key") or "")))
    return {
        "ok": True,
        "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "drawings": drawings,
        "gaps": gaps,
        "summary": {
            "drawings": len(drawings), "rows": total_rows,
            "matched": total_matched, "gaps": total_gaps,
            "coverage": round(total_matched / total_rows * 100, 1) if total_rows else 0.0,
        },
        "total_gaps": total_gaps,
        "returned_gaps": len(gaps),
        "truncated": len(gaps) < total_gaps,
        "reason_counts": dict(reason_counts),
    }
# ---------------------------------------------------------------- 全量同步
def _dataset_sql(name):
    """取某类数据的源查询：配置覆盖 > 默认视图。"""
    cfg = _erp_cfg()
    sql = _s(cfg.get(name + "_sql"))
    if not sql and name == "routing_master":
        sql = _s(cfg.get("routing_sql"))          # 兼容旧配置
    return sql or ("SELECT * FROM %s" % DATASETS[name]["view"])


def _key_of(name, row):
    vals = []
    for col in DATASETS[name]["key"]:
        v = _int(row.get(col)) if col == "seq" else _s(row.get(col))
        if v is None or v == "":
            return None
        vals.append(v)
    return tuple(vals)


def _same(a, b):
    if a is None and b is None:
        return True
    if isinstance(a, (_Decimal, int, float)) or isinstance(b, (_Decimal, int, float)):
        try:
            return _Decimal(str(a if a is not None else 0)) == _Decimal(str(b if b is not None else 0))
        except Exception:                                        # noqa: BLE001
            return False
    return _s(a) == _s(b)


def _empty(v):
    return v is None or (isinstance(v, str) and not v.strip())


def _existing_rows(conn, name):
    """读本地表现有行 → {key: row}。重复键只保留第一行（后续行只更新不新增）。"""
    d = DATASETS[name]
    rows = conn.execute(text("SELECT %s FROM %s" % (", ".join(d["cols"]), d["table"]))
                        ).mappings().all()
    out = {}
    for r in rows:
        k = _key_of(name, r)
        if k is not None:
            out.setdefault(k, dict(r))
    return out


def _insert_row(conn, name, row):
    d = DATASETS[name]
    cols = list(d["cols"])
    conn.execute(text(
        "INSERT INTO %s (%s, updated_at) VALUES (%s, GETDATE())"
        % (d["table"], ", ".join(cols), ", ".join(":" + c for c in cols))),
        {c: row.get(c) for c in cols})


def _update_row(conn, name, row, changes, key):
    d = DATASETS[name]
    params = {c: row.get(c) for c in changes}
    conds = []
    for col, val in zip(d["key"], key):
        conds.append("%s=:k_%s" % (col, col))
        params["k_" + col] = val
    conn.execute(text(
        "UPDATE %s SET %s, updated_at=GETDATE() WHERE %s"
        % (d["table"], ", ".join("%s=:%s" % (c, c) for c in changes), " AND ".join(conds))),
        params)


def _write_logs(batch_id, items):
    """把逐行错误/警告落审计表（items=[(level,item,message)]）。失败不阻断同步。"""
    if not items:
        return
    try:
        with _engine().begin() as c:
            for level, item, msg in items:
                c.execute(text(
                    "INSERT INTO erp_sync_log (batch_id, level, item, message, created_at) "
                    "VALUES (:b, :l, :i, :m, :t)"),
                    {"b": batch_id, "l": level[:16], "i": _s(item)[:128],
                     "m": _s(msg)[:1000], "t": dt.datetime.now()})
    except Exception:                                            # noqa: BLE001
        pass


def _local_stats(name):
    """本地即 ERP 源：只统计，不改数据。"""
    with _engine().connect() as c:
        total = int(c.execute(text("SELECT COUNT(*) FROM %s" % DATASETS[name]["table"])).scalar() or 0)
        with_code = None
        if name == "material":
            with_code = int(c.execute(text(
                "SELECT COUNT(*) FROM material_master WHERE material_code IS NOT NULL "
                "AND LTRIM(RTRIM(material_code)) <> ''")).scalar() or 0)
    stats = {"total": total, "source_rows": total, "inserted": 0, "updated": 0,
             "skipped": 0, "unchanged": total, "failed": 0}
    if with_code is not None:
        stats["with_code"] = with_code
    return stats


def _sync_dataset(name, dry_run=False):
    """同步一类数据。返回 {ok, dataset, label, table, mode, stats, errors, warnings}。"""
    d = DATASETS[name]
    src = _source_url()
    batch = _new_batch(name, src or "local", 0)
    base = {"dataset": name, "label": d["label"], "table": d["table"],
            "batch_id": batch["batch_id"]}

    if not src:
        stats = _local_stats(name)
        with _engine().begin() as c:
            _finish_batch(c, batch, stats, "success",
                          "本地即 ERP 源：%s 共 %d 条（未改数据）" % (d["table"], stats["total"]))
        return {**base, "ok": True, "mode": "local", "stats": stats,
                "message": "本地即 ERP 源，仅统计 %d 条" % stats["total"],
                "errors": [], "warnings": []}

    sql = _dataset_sql(name)
    max_rows = int(_erp_cfg().get("max_rows") or 200000)
    try:
        with _engine(src).connect() as sc:
            rows = sc.execute(text(sql)).mappings().all()
    except Exception as e:                                       # noqa: BLE001
        msg = "读取 ERP 失败：%s: %s" % (type(e).__name__, str(e)[:300])
        with _engine().begin() as c:
            _finish_batch(c, batch, {}, "failed", msg)
        return {**base, "ok": False, "mode": "erp", "error": msg,
                "stats": {"total": 0, "inserted": 0, "updated": 0,
                          "skipped": 0, "failed": 0},
                "errors": [{"row": 0, "message": msg}], "warnings": []}

    truncated = bool(max_rows > 0 and len(rows) > max_rows)
    if truncated:
        rows = rows[:max_rows]

    normalize = _NORMALIZERS[name]
    src_rows, errors, warnings = [], [], []
    for i, r in enumerate(rows):
        raw = {str(k).lower(): v for k, v in dict(r).items()}
        try:
            row, warns = normalize(raw)
            src_rows.append(row)
            for w in warns:
                warnings.append({"row": i + 2, "item": _s(row.get("match_key") or row.get("routing_code") or row.get("alias")),
                                 "message": w})
        except Exception as e:                                   # noqa: BLE001
            errors.append({"row": i + 2, "item": "",
                           "message": "%s: %s" % (type(e).__name__, e)})

    stats = {"total": len(rows), "source_rows": len(rows), "inserted": 0, "updated": 0,
             "skipped": 0, "unchanged": 0, "failed": len(errors)}
    msg = ""
    try:
        with _engine().begin() as c:
            existing = _existing_rows(c, name)
            for idx, row in enumerate(src_rows):
                key = _key_of(name, row)
                try:
                    if key is None:
                        raise ValueError("主键为空：%s" % (DATASETS[name]["key"],))
                    if key in existing:
                        old = existing[key]
                        changes = [col for col in d["cols"]
                                   if not _empty(row.get(col)) and not _same(row.get(col), old.get(col))]
                        if changes:
                            stats["updated"] += 1
                            if not dry_run:
                                _update_row(c, name, row, changes, key)
                        else:
                            stats["unchanged"] += 1
                        if dry_run:
                            existing[key] = row
                        else:
                            existing[key] = {**old, **{col: row.get(col) for col in changes}}
                    else:
                        stats["inserted"] += 1
                        if not dry_run:
                            _insert_row(c, name, row)
                        existing[key] = row
                except Exception as e:                           # noqa: BLE001
                    stats["failed"] += 1
                    errors.append({"row": idx + 2, "item": _s(key),
                                   "message": "%s: %s" % (type(e).__name__, e)})
        stats["skipped"] = stats["unchanged"]
        status = "dry_run" if dry_run else ("success" if not errors else "partial")
        msg = ("预览：源 %d 条，新增 %d / 更新 %d / 不变 %d / 失败 %d"
               if dry_run else
               "源 %d 条：新增 %d / 更新 %d / 不变 %d / 失败 %d") % (
                   stats["source_rows"], stats["inserted"], stats["updated"],
                   stats["unchanged"], stats["failed"])
        if truncated:
            msg += "；已按 max_rows=%d 截断" % max_rows
        with _engine().begin() as c:
            _finish_batch(c, batch, stats, status, msg)
    except Exception as e:                                       # noqa: BLE001
        stats["failed"] += 1
        errors.append({"row": 0, "item": "", "message": "写库失败：%s: %s" % (type(e).__name__, e)})
        try:
            with _engine().begin() as c:
                _finish_batch(c, batch, stats, "failed", str(e)[:1000])
        except Exception:                                        # noqa: BLE001
            pass

    log_items = [("error", e.get("item") or "", "第 %s 行：%s" % (e.get("row"), e.get("message")))
                 for e in errors]
    log_items += [("warn", w.get("item") or "", "第 %s 行：%s" % (w.get("row"), w.get("message")))
                  for w in warnings]
    _write_logs(batch["batch_id"], log_items)

    return {**base, "ok": not errors,
            "mode": "erp", "dry_run": dry_run, "stats": stats,
            "truncated": truncated, "message": msg,
            "errors": errors[:100], "warnings": warnings[:100],
            "error_count": len(errors), "warning_count": len(warnings)}


def sync_all(dry_run=False, datasets=None):
    """全量同步六类主数据（默认全部）。一类失败不阻断其它类。"""
    if datasets is None:
        names = list(DATASET_ORDER)
    else:
        wanted = [str(x).strip() for x in (datasets or [])]
        names = [n for n in DATASET_ORDER if n in wanted]
        unknown = [x for x in wanted if x and x not in DATASETS]
        if unknown:
            raise ValueError("未知数据集：%s（可选：%s）" % (", ".join(unknown), ", ".join(DATASET_ORDER)))
        if not names:
            raise ValueError("datasets 不能为空")
    ensure_tables()
    results = []
    for name in names:
        try:
            results.append(_sync_dataset(name, dry_run=dry_run))
        except Exception as e:                                   # noqa: BLE001
            results.append({"dataset": name, "label": DATASETS[name]["label"],
                            "ok": False, "error": "%s: %s" % (type(e).__name__, e),
                            "stats": {}})
    agg = {}
    for key in ("total", "source_rows", "inserted", "updated", "unchanged", "skipped", "failed"):
        agg[key] = sum(int((r.get("stats") or {}).get(key) or 0) for r in results)
    return {"ok": all(r.get("ok") for r in results),
            "mode": "local" if not _source_url() else "erp",
            "dry_run": bool(dry_run),
            "source": (_source_url() or "本地 FurnitureCADDB（未配置外部 ERP 源）"),
            "datasets": results, "stats": agg}


def sync_master(dry_run=False):
    """兼容旧调用：只同步物料库，返回旧版扁平结构。"""
    r = sync_all(dry_run=dry_run, datasets=["material"])
    d = (r.get("datasets") or [{}])[0]
    return {"ok": r["ok"], "mode": r["mode"], "dry_run": dry_run, "source": r["source"],
            "stats": d.get("stats") or {}, "batch_id": d.get("batch_id"),
            "message": d.get("message") or d.get("error") or "",
            "datasets": r["datasets"]}


def test_source():
    """连接测试 + 六类数据源查询探活（不写库）。"""
    src = _source_url()
    out = {"ok": True, "source_configured": bool(src),
           "mode": "erp" if src else "local", "datasets": []}
    if not src:
        out["message"] = "未配置外部 ERP 源：本地 FurnitureCADDB 即主数据源"
        return out
    try:
        with _engine(src).connect() as sc:
            sc.execute(text("SELECT 1"))
            for name in DATASET_ORDER:
                sql = _dataset_sql(name).strip().rstrip(";")
                try:
                    try:
                        sc.execute(text("SELECT TOP 1 * FROM (%s) AS q" % sql)).first()
                    except Exception:                            # noqa: BLE001
                        sc.execute(text(sql)).first()            # 带 ORDER BY 等无法包一层时直查
                    out["datasets"].append({"dataset": name, "label": DATASETS[name]["label"],
                                            "ok": True, "sql": sql})
                except Exception as e:                           # noqa: BLE001
                    out["datasets"].append({"dataset": name, "label": DATASETS[name]["label"],
                                            "ok": False, "sql": sql,
                                            "error": "%s: %s" % (type(e).__name__, e)})
    except Exception as e:                                       # noqa: BLE001
        out.update({"ok": False, "error": "%s: %s" % (type(e).__name__, e)})
        return out
    out["ok"] = all(x["ok"] for x in out["datasets"])
    return out


# ---------------------------------------------------------------- 状态 / 审计
def _new_batch(biz_type, source, total):
    ensure_tables()
    batch = {"batch_id": uuid.uuid4().hex[:16], "biz_type": biz_type,
             "source": str(source or "")[:255], "total": int(total or 0)}
    with _engine().begin() as c:
        c.execute(text(
            "INSERT INTO erp_sync_batch (batch_id, biz_type, source, started_at, total, status) "
            "VALUES (:batch_id, :biz_type, :source, :t, :total, 'running')"),
            {**batch, "t": dt.datetime.now()})
    return batch


def _finish_batch(conn, batch, stats, status, message):
    conn.execute(text(
        "UPDATE erp_sync_batch SET finished_at=:t, total=:total, inserted=:ins, updated=:upd, "
        "skipped=:skip, failed=:fail, status=:st, message=:msg WHERE batch_id=:b"),
        {"t": dt.datetime.now(), "total": int(stats.get("total") or batch.get("total") or 0),
         "ins": int(stats.get("inserted") or 0), "upd": int(stats.get("updated") or 0),
         "skip": int(stats.get("skipped") or 0), "fail": int(stats.get("failed") or 0),
         "st": status, "msg": str(message or "")[:1000], "b": batch["batch_id"]})


def status():
    """ERP 页 / 自检用：连接、主数据编码覆盖、绑定数、最近同步批次。"""
    ensure_tables()
    out = {"source": "本地 FurnitureCADDB（未配置外部 ERP 源）",
           "source_url_configured": False, "material": {}, "links": {},
           "tables": {}, "datasets": list(DATASET_ORDER), "last_batches": []}
    src = _source_url()
    if src:
        out["source"] = "外部 ERP 源（已配置，只读）"
        out["source_url_configured"] = True
    with _engine().connect() as c:
        total = int(c.execute(text("SELECT COUNT(*) FROM material_master")).scalar() or 0)
        with_code = int(c.execute(text(
            "SELECT COUNT(*) FROM material_master WHERE material_code IS NOT NULL "
            "AND LTRIM(RTRIM(material_code)) <> ''")).scalar() or 0)
        same = int(c.execute(text(
            "SELECT COUNT(*) FROM material_master WHERE material_code = match_key")).scalar() or 0)
        links = int(c.execute(text("SELECT COUNT(*) FROM erp_bom_link")).scalar() or 0)
        locked = int(c.execute(text("SELECT COUNT(*) FROM erp_bom_link WHERE locked=1")).scalar() or 0)
        batches = c.execute(text(
            "SELECT TOP 10 batch_id, biz_type, source, started_at, finished_at, total, "
            "inserted, updated, skipped, failed, status, message FROM erp_sync_batch "
            "ORDER BY started_at DESC")).mappings().all()
        for name in DATASET_ORDER:
            d = DATASETS[name]
            try:
                n = int(c.execute(text("SELECT COUNT(*) FROM %s" % d["table"])).scalar() or 0)
            except Exception:                                    # noqa: BLE001
                n = None
            out["tables"][name] = {"table": d["table"], "label": d["label"], "total": n}
    out["material"] = {"total": total, "with_erp_code": with_code,
                       "code_equals_match_key": same,
                       "missing_erp_code": total - with_code}
    out["links"] = {"total": links, "locked": locked}
    out["last_batches"] = [dict(b) for b in batches]
    return out


def recent_logs(limit=100):
    ensure_tables()
    n = max(1, min(int(limit or 100), 1000))
    with _engine().connect() as c:
        rows = c.execute(text(
            "SELECT TOP %d batch_id, level, item, message, created_at FROM erp_sync_log "
            "ORDER BY id DESC" % n)).mappings().all()
    return [dict(r) for r in rows]
