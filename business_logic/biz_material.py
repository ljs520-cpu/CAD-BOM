# -*- coding: utf-8 -*-
"""biz_material —— 应用物料库表 / ERP 物料主数据同步（2026-10-23）。

口径（与 business_logic/biz_user 对称）
--------------------------------------
    app_material.goods_code = 物料代号（主键，ERP fgoodscode / 物料编码）
    app_material.goods_name = 材料名称（ERP fgoodsname）

    · 物料数据优先从 ERP「表单接口」拉取（config_app.json 的 erp_api_material，
      数夫 sfapi BaseFormInter/GetData，form=BOM005_FrmRM / inter=BOM005_RMMst），
      只读；
    · erp_api_material.base_url 为空时，回落到 erp.material_sql 指定的 SQL 查询
      （旧行为不变，默认指向 material_master）；
    · 同步只 upsert：ERP 有、本地没有 → 新增；两边都有 → 更新；本地多出来的不删除；
    · ★ 2026-11-28 统一：material_master 是页面「物料库」/ BOM 选料的唯一主档；
      本模块一次 ERP 拉取同时补 app_material（兼容副本）和 material_master（只补缺），
      不再让接口在两张表之间分叉取数。

字段映射（ERP → 本表）
----------------------
    fGoodsCode  → goods_code   (PK, ERP 物料代号/编码)
    fGoodsName  → goods_name   (材料名称)
    fGoodsId    → erp_id       (ERP 内部ID)
    fSortName   → sort_name    (类别名称)
    fBusinessUnitName → price_unit  (计价单位，如 张)
    fStdUnitName     → qty_unit    (用量单位，如 平方米)
    fStkUnitName     → stock_unit  (采购单位，如 张)
    (币种)           → currency     (默认 RMB)
    fBrandName  → brand        (品牌名称)
    fClrName    → color        (颜色名称)
    fClrCode    → clr_code     (颜色代号；2026-11-25 与名称成对落库，便于按代号回查/推送)
    fSizeDesc   → spec         (规格描述)
    fnl         → length_mm    (净长 mm；对接物料库时一并获取)
    fnw         → width_mm     (净宽 mm；对接物料库时一并获取)
    fnh         → height_mm    (净高 mm；同厚度语义，对外暴露为「高」)
    fToQty2     → conv_qty     (换算数量：标准单位→库存单位)
    fLastPchUp  → price        (采购价 / 单价)

    ★ 实测：数夫返回字段全小写（fgoodscode / fgoodsname / ftoqty2 / flastpchup …）；
      用户给的映射文本写的是 fToQty3，但接口实际返回的换算字段是 fToQty2，
      故别名同时兼容 ftoqty2 / ftoqty3，优先取有值的那个。
"""

import datetime as dt

import os as _os
import sys as _sys

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT, _os.path.join(_ROOT, "business_logic"), _os.path.join(_ROOT, "common")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

from sqlalchemy import text

from common.num_parse import to_float

MATERIAL_TABLE_SQL = """
CREATE TABLE app_material (
    goods_code  NVARCHAR(64)  NOT NULL,
    goods_name  NVARCHAR(256) NOT NULL,
    erp_id      BIGINT            NULL,
    sort_name   NVARCHAR(128)     NULL,
    price_unit  NVARCHAR(32)      NULL,
    qty_unit    NVARCHAR(32)      NULL,
    stock_unit  NVARCHAR(32)      NULL,
    currency    NVARCHAR(8)       NULL DEFAULT 'RMB',
    brand       NVARCHAR(128)     NULL,
    color       NVARCHAR(128)     NULL,
    clr_code    NVARCHAR(64)      NULL,
    spec        NVARCHAR(512)     NULL,
    thickness   NVARCHAR(64)      NULL,
    length_mm   DECIMAL(18,4)     NULL,
    width_mm    DECIMAL(18,4)     NULL,
    height_mm   DECIMAL(18,4)     NULL,
    -- ★ 2026-11-08 与 schema.sql / 真实库对齐（原 FLOAT 会让新库精度漂移）
    conv_qty    DECIMAL(18,6)     NULL,
    price       DECIMAL(12,4)     NULL,
    source      NVARCHAR(32)       NULL,
    synced_at   DATETIME           NULL,
    updated_at  DATETIME           NULL,
    CONSTRAINT PK_app_material PRIMARY KEY (goods_code)
)"""

# ERP 字段 → 本表列 的别名（键统一小写去空白后匹配，兼容大小写/中英文）
_MAT_ALIASES = {
    "goods_code": ("fgoodscode", "fgoods_code", "fmaterialcode", "material_code",
                   "code", "物料代号", "物料编码", "材料代号", "材料编码", "编码"),
    "goods_name": ("fgoodsname", "fgoods_name", "fmaterialname", "material_name",
                   "name", "物料名称", "材料名称", "名称"),
    "erp_id":     ("fgoodsid", "fgoods_id", "ferpid", "erp_id", "fitemid"),
    "sort_name":  ("fsortname", "fsort_name", "fcatname", "category", "sort_name",
                   "类别名称", "类别", "分类"),
    "price_unit": ("fbusinessunitname", "fbusiness_unit_name", "price_unit",
                   "交易单位名称", "计价单位"),
    "qty_unit":   ("fstdunitname", "fstd_unit_name", "std_unit", "usage_unit",
                   "标准单位名称", "用量单位"),
    "stock_unit": ("fstkunitname", "fstk_unit_name", "stock_unit",
                   "库存单位名称", "采购单位"),
    "brand":      ("fbrandname", "fbrand_name", "brand", "品牌名称", "品牌"),
    "color":      ("fclrname", "fclr_name", "color", "颜色名称", "颜色"),
    "clr_code":   ("fclrcode", "fclr_code", "clr_code", "颜色代号", "色号"),
    "spec":       ("fsizedesc", "fsize_desc", "spec", "规格描述", "规格"),
    "thickness":  ("fnh", "f_nh", "thickness", "厚度"),
    # ★ 2026-11-08：去掉「长/宽/高」单字别名（过泛，会误命中中文描述列）；
    #   只保留 ERP 真字段名 + 明确的「净长/净宽/净高」中文别名。
    "length_mm":  ("fnl", "f_nl", "net_l", "length_mm", "length", "净长"),
    "width_mm":   ("fnw", "f_nw", "net_w", "width_mm", "width", "净宽"),
    "height_mm":  ("fnh", "f_nh", "net_h", "height_mm", "height", "净高"),
    "conv_qty":   ("ftoqty2", "ftoqty3", "fto_qty2", "fto_qty3", "conv_qty",
                   "换算数量", "换算"),
    "price":      ("flastpchup", "flast_pch_up", "last_pch_up", "price",
                   "采购价", "单价"),
}

# 同步后要逐字段比对是否变化的列（决定 UPDATE 还是跳过）
_COMPARE_FIELDS = ("goods_name", "sort_name", "price_unit", "qty_unit",
                   "stock_unit", "brand", "color", "clr_code", "spec", "thickness",
                   "length_mm", "width_mm", "height_mm",
                   "conv_qty", "price")

# ★ 2026-11-08 幂等修复：数值列**绝不能**用 _s() 字符串比。
#   源侧 _num() 给 float(2440.0)，库里 DECIMAL 读回是 Decimal('2440.0000')，
#   _s() 分别是 '2440.0' / '2440.0000' → 判「变更」→ 7.5 万行每次同步全量
#   UPDATE、updated_at 恒被刷、永不收敛。数值列统一走 _field_eq 归一后比较。
_NUM_COMPARE_FIELDS = frozenset(("length_mm", "width_mm", "height_mm",
                                 "conv_qty", "price"))


def _field_eq(field, new, old):
    """单字段是否相等：数值列按数值比（含 None 语义），其余按字符串精确比。"""
    if field in _NUM_COMPARE_FIELDS:
        a, b = _num(new), _num(old)
        if a is None or b is None:
            return a is None and b is None
        return abs(a - b) < 1e-6
    return _s(new) == _s(old)

_READY = set()
_ENGINES = {}


# ---------------------------------------------------------------- 基础
def _s(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    return str(v).strip()


def _fit(v, n):
    return _s(v)[:n]


def _num(v):
    """转数值（数值列用）。空/非数 → None。

    ★ 2026-11-11 收口到 common/num_parse.to_float（同名 11 处 _num 语义分裂的整改）。
    本处语义与 to_float 一致：只做空值短路 + float()，不认千分位、不夹正负。
    """
    return to_float(v)


def _dim(v):
    """净尺寸专用：ERP 主档里 0 / 负数 = 没维护 → None（与 common/net_dims 口径一致，
    避免把「全 0 占位」当真值落库，进而让 _field_eq 反复判变更、复核页显示 0）。"""
    f = _num(v)
    return f if (f is not None and f > 0) else None


def _pick(d, keys):
    """按别名顺序取第一个有值的字段（d 的键已小写去空白）。"""
    for k in keys:
        if k in d and d[k] is not None and _s(d[k]) != "":
            return d[k]
    return None


def _fill_dims_from_erp(raw):
    """源行没带 fnl/fnw/fnh（SQL 回落 / 老接口）→ 从 ERP 物料主档回填。

    ★ 2026-11-08 缺陷修复：`_material_sql()` 默认从 material_master 取数，
      该表根本没有净尺寸列，SQL 回落路径下 app_material 长宽高恒 NULL。
      唯一口径 common.net_dims.erp_index()（读 erp_goods_info 81936 行主档，
      带进程内缓存），按物料代号 → 名称两级匹配；全 0 / 匹配不到 → 不填，
      绝不猜。只补源行缺的槽位，源值优先。
    """
    if any(_dim(_pick(raw, _MAT_ALIASES[k])) is not None
           for k in ("length_mm", "width_mm", "height_mm")):
        return False
    try:
        from common.net_dims import erp_index
        idx = erp_index()
    except Exception:                                            # noqa: BLE001
        return False                     # 主档读不到 → 不阻断同步，如实留空
    code = _s(_pick(raw, _MAT_ALIASES["goods_code"]))
    name = "".join(_s(_pick(raw, _MAT_ALIASES["goods_name"])).split()).upper()
    dims = (idx.get("by_code", {}).get(code) if code else None) or \
           (idx.get("by_name", {}).get(name) if name else None)
    if not dims or not any(_dim(v) is not None for v in dims):
        return False
    for k, v in zip(("fnl", "fnw", "fnh"), dims):
        if _dim(v) is not None:
            raw[k] = v
    return True


def _enabled(v):
    """物料无启用字段概念，这里恒为 True（保持与用户模块同形）。"""
    return True


def _norm_material(d):
    """ERP 单行 → (本地行, 警告列表)。纯函数，不碰数据库。"""
    raw = {str(k).strip().lower(): v for k, v in (d or {}).items()}
    code = _fit(_pick(raw, _MAT_ALIASES["goods_code"]), 64)
    if not code:
        raise ValueError("缺 goods_code（物料代号/ERP 编码）")
    name = _fit(_pick(raw, _MAT_ALIASES["goods_name"]), 256)
    warns = []
    if not name:
        name = code
        warns.append("材料名称为空，暂用物料代号代替")
    erp_id = _pick(raw, _MAT_ALIASES["erp_id"])
    try:
        erp_id = int(erp_id) if erp_id is not None and _s(erp_id) != "" else None
    except (TypeError, ValueError):
        erp_id = None
    row = {
        "goods_code": code,
        "goods_name": name,
        "erp_id": erp_id,
        "sort_name": _fit(_pick(raw, _MAT_ALIASES["sort_name"]), 128),
        "price_unit": _fit(_pick(raw, _MAT_ALIASES["price_unit"]), 32),
        "qty_unit": _fit(_pick(raw, _MAT_ALIASES["qty_unit"]), 32),
        "stock_unit": _fit(_pick(raw, _MAT_ALIASES["stock_unit"]), 32),
        "currency": "RMB",
        "brand": _fit(_pick(raw, _MAT_ALIASES["brand"]), 128),
        "color": _fit(_pick(raw, _MAT_ALIASES["color"]), 128),
        "clr_code": _fit(_pick(raw, _MAT_ALIASES["clr_code"]), 64),
        "spec": _fit(_pick(raw, _MAT_ALIASES["spec"]), 512),
        "thickness": _fit(_pick(raw, _MAT_ALIASES["thickness"]), 64),
        "length_mm": _dim(_pick(raw, _MAT_ALIASES["length_mm"])),
        "width_mm": _dim(_pick(raw, _MAT_ALIASES["width_mm"])),
        "height_mm": _dim(_pick(raw, _MAT_ALIASES["height_mm"])),
        "conv_qty": _num(_pick(raw, _MAT_ALIASES["conv_qty"])),
        "price": _num(_pick(raw, _MAT_ALIASES["price"])),
    }
    return row, warns


def _row_dict(r):
    d = dict(r or {})
    for k in ("synced_at", "updated_at"):
        v = d.get(k)
        if isinstance(v, (dt.datetime, dt.date)):
            d[k] = v.strftime("%Y-%m-%d %H:%M:%S")
    d["goods_code"] = _s(d.get("goods_code"))
    d["goods_name"] = _s(d.get("goods_name"))
    d["sort_name"] = _s(d.get("sort_name"))
    d["price_unit"] = _s(d.get("price_unit"))
    d["qty_unit"] = _s(d.get("qty_unit"))
    d["stock_unit"] = _s(d.get("stock_unit"))
    d["currency"] = _s(d.get("currency")) or "RMB"
    d["brand"] = _s(d.get("brand"))
    d["color"] = _s(d.get("color"))
    d["clr_code"] = _s(d.get("clr_code"))
    d["spec"] = _s(d.get("spec"))
    d["thickness"] = _s(d.get("thickness"))
    d["length_mm"] = d.get("length_mm")
    d["width_mm"] = d.get("width_mm")
    d["height_mm"] = d.get("height_mm")
    d["conv_qty"] = d.get("conv_qty")
    d["price"] = d.get("price")
    d["erp_id"] = d.get("erp_id")
    d["source"] = _s(d.get("source"))
    return d


def _mm_row_dict(r):
    """material_master 行 → 旧 /api/material/list 的 app_material 字段名（兼容前端）。

    ★ 2026-11-28：物料库唯一读源改为 material_master，但旧页面仍按 goods_code /
      goods_name / price_unit 取值，这里只做字段别名，不再让调用方分两套表。
    """
    d = dict(r or {})
    d.update({
        "goods_code": d.get("material_code"),
        "goods_name": d.get("name"),
        "sort_name": d.get("category"),
        "price_unit": d.get("purchase_unit") or d.get("price_unit"),
        "qty_unit": d.get("usage_unit"),
        "stock_unit": d.get("purchase_unit"),
        "color": d.get("clr_name"),
        "spec": d.get("spec_note"),
        "thickness": d.get("std_thickness"),
        "source": "material_master",
        "synced_at": d.get("updated_at"),
    })
    return _row_dict(d)


# ---------------------------------------------------------------- 连接 / 配置
def _local_url():
    """本地库连接串（★ 2026-10-30 收拢：实现见 common.master_crud.local_url）。"""
    from common import master_crud as _mc
    return _mc.local_url()


def _erp_cfg():
    """ERP 连接配置（★ 2026-10-30 收拢：common.master_crud.erp_cfg）。"""
    from common import master_crud as _mc
    return _mc.erp_cfg()


def _api_cfg():
    """sfapi 物料库接口配置（erp_api_material + 继承 erp_api）。
    ★ 2026-10-30 收拢：common.master_crud.api_cfg("material")，与工序/类别同源。"""
    from common import master_crud as _mc
    return _mc.api_cfg("material")


def _material_sql(cfg=None):
    """ERP 物料查询（SQL 回落）：配置覆盖 > 默认 material_master 全量。"""
    cfg = _erp_cfg() if cfg is None else (cfg or {})
    return _s(cfg.get("material_sql")) or (
        "SELECT material_code, match_key, name, category, price, "
        "price_unit, usage_unit, purchase_unit FROM material_master")


def _fetch_from_api(cfg):
    """从数夫 sfapi 取物料（★ 2026-10-30 收拢：common.master_crud.fetch_from_api）。"""
    from common import master_crud as _mc
    return _mc.fetch_from_api(cfg)


def _engine(url=None):
    """按连接串缓存 engine（★ 2026-10-30 收拢：common.master_crud.engine）。"""
    from common import master_crud as _mc
    return _mc.engine(url, _ENGINES, _local_url)


# ---------------------------------------------------------------- 建表
# ★ 长宽高（2026-11-08）：老库 app_material 可能缺 length_mm/width_mm/height_mm
#   三列。ensure_table 只做 CREATE IF NOT EXISTS，不会给旧表补列，故这里显式补列。
_EXTRA_COLS = (
    ("length_mm", "DECIMAL(18,4) NULL"),
    ("width_mm", "DECIMAL(18,4) NULL"),
    ("height_mm", "DECIMAL(18,4) NULL"),
    # 2026-11-25 颜色代号（颜色名称沿用既有 color 列）
    ("clr_code", "NVARCHAR(64) NULL"),
)
# ★ 2026-11-08 反思修复：补列结果按 engine url 缓存，避免每次 list_materials /
#   sync_materials 都查一遍 INFORMATION_SCHEMA（旧实现每次多一次元数据往返）。
_EXTRA_COLS_READY = set()


def _ensure_extra_columns():
    """给已存在的 app_material 旧表补长宽高三列（幂等，DDL autocommit）。

    ★ 失败必须抛：若 ALTER 失败还静默继续，后续 _existing()/INSERT 引用这三列
      会报「列名无效」，错误现场被完全带偏、极难排查（旧实现只 print 警告）。
    ★ DDL 走 autocommit（SQL Server 铁律），不与业务事务混在一起。
    """
    eng = _engine()
    key = str(eng.url)
    if key in _EXTRA_COLS_READY:
        return
    try:
        with eng.connect() as c:
            cur = {str(r[0]).lower() for r in
                   c.execute(text(
                       "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                       "WHERE TABLE_NAME='app_material'")).all()}
        missing = [(col, decl) for col, decl in _EXTRA_COLS
                   if col.lower() not in cur]
        if missing:
            with eng.connect().execution_options(
                    isolation_level="AUTOCOMMIT") as c:
                for col, decl in missing:
                    c.execute(text("ALTER TABLE app_material ADD %s %s"
                                   % (col, decl)))
                print("[迁移][OK] app_material 补列：%s"
                      % ", ".join(col for col, _ in missing))
    except Exception as e:                                       # noqa: BLE001
        raise RuntimeError(
            "app_material 补列失败（后续读写会引用这些列，不能静默继续）："
            "%s: %s" % (type(e).__name__, e)) from e
    _EXTRA_COLS_READY.add(key)


def ensure_table(allow_ddl=True):
    """幂等建 app_material。失败抛异常，由 API 翻译成 500。
    ★ 2026-10-30 收拢：common.master_crud.ensure_table（表名/DDL 参数化）。
    ★ 2026-11-08：建表后补长宽高三列；allow_ddl=False 用于 dry_run（只预览，
      绝不执行 DDL / 补列，符合「dry_run 不写库」口径）。"""
    from common import master_crud as _mc
    r = _mc.ensure_table("app_material", MATERIAL_TABLE_SQL,
                         engine_factory=_engine, ready=_READY, label="物料")
    if allow_ddl:
        _ensure_extra_columns()
    return r


# ---------------------------------------------------------------- 同步
def _existing(conn):
    """本地现有物料行 → {code: row}。
    ★ 2026-10-30 收拢：common.master_crud.existing。"""
    from common import master_crud as _mc
    return _mc.existing(conn, "app_material",
                        ("goods_code", "goods_name", "sort_name", "price_unit",
                         "qty_unit", "stock_unit", "brand", "color", "clr_code", "spec",
                         "thickness", "length_mm", "width_mm", "height_mm",
                         "conv_qty", "price", "source"),
                        "goods_code")


def _local_count():
    """本地 app_material 现有行数（决定是否值得真的去打 ERP）。
    ★ 2026-10-30 收拢：common.master_crud.local_count。"""
    from common import master_crud as _mc
    return _mc.local_count("app_material", _engine)


def _material_master_count():
    """页面物料库 material_master 现有行数（判断是否只同步了 app_material 副本）。"""
    from common import master_crud as _mc
    return _mc.local_count("material_master", _engine)


# ★ 2026-11-28：物料同步只拉一次 ERP，同时补 material_master。
#   旧实现只写 app_material，导致页面/选料读 material_master 时永远空，
#   接口被迫维护两套读源。这里按 material_master 真实主键只补缺，不覆盖人工维护行。
_MM_INSERT_SQL = """
INSERT INTO material_master
    (material_code, match_key, name, category, price, usage_unit, purchase_unit,
     price_unit, currency, brand, spec_note, std_thickness,
     length_mm, width_mm, height_mm, clr_name, clr_code,
     erp_id, erp_goods_code, updated_at)
VALUES
    (:code, :key, :name, :category, :price, :usage, :purchase,
     :price_unit, 'CNY', :brand, :spec, :thickness,
     :len, :wid, :hei, :clr_name, :clr_code,
     :erp_id, :code, :now)
"""


def _insert_material_master_missing(conn, rows, now=None):
    """把 app_material 的 ERP 行批量补进 material_master（只补缺，不 UPDATE）。

    以 material_code / match_key 两列判断存在性，避免 12 万行 MERGE ... OR
    全表扫；批量 executemany 每 500 行一提交，和 app_material 同一事务。
    """
    if not rows:
        return 0
    now = now or dt.datetime.now()
    existing_codes, existing_keys = set(), set()
    for r in conn.execute(text(
            "SELECT material_code, match_key FROM material_master")).mappings():
        code = _s(r.get("material_code")).lower()
        key = _s(r.get("match_key")).lower()
        if code:
            existing_codes.add(code)
        if key:
            existing_keys.add(key)
    batch = []
    for row in rows:
        raw_code = _s(row.get("goods_code"))
        if not raw_code:
            continue
        code = raw_code[:32]
        key = raw_code[:500]
        if code.lower() in existing_codes or key.lower() in existing_keys:
            continue
        purchase = _fit(row.get("stock_unit") or row.get("price_unit")
                        or row.get("qty_unit") or "piece", 8)
        usage = _fit(row.get("qty_unit") or row.get("price_unit")
                     or row.get("stock_unit") or "piece", 8)
        batch.append({
            "code": code,
            "key": key,
            "name": _fit(row.get("goods_name") or raw_code, 64),
            "category": _fit(row.get("sort_name") or "材料", 32),
            "price": _num(row.get("price")) or 0,
            "usage": usage or "piece",
            "purchase": purchase or "piece",
            "price_unit": purchase or "piece",
            "brand": _fit(row.get("brand"), 64) or None,
            "spec": _fit(row.get("spec"), 64) or None,
            "thickness": _num(row.get("thickness")),
            "len": _num(row.get("length_mm")),
            "wid": _num(row.get("width_mm")),
            "hei": _num(row.get("height_mm")),
            "clr_name": _fit(row.get("color"), 128) or None,
            "clr_code": _fit(row.get("clr_code"), 64) or None,
            "erp_id": row.get("erp_id"),
            "now": now,
        })
        existing_codes.add(code.lower())
        existing_keys.add(key.lower())
    inserted = 0
    for i in range(0, len(batch), 500):
        chunk = batch[i:i + 500]
        conn.execute(text(_MM_INSERT_SQL), chunk)
        inserted += len(chunk)
    return inserted


def _insert_many(conn, rows, source="erp_api"):
    """批量新增（executemany）：物料库约 7.5 万行，逐条插入太慢。"""
    if not rows:
        return
    params = [{
        "code": r["goods_code"], "name": r["goods_name"],
        "erp_id": r.get("erp_id"), "sort": r.get("sort_name"),
        "pu": r.get("price_unit"), "qu": r.get("qty_unit"),
        "su": r.get("stock_unit"), "cur": r.get("currency") or "RMB",
        "brand": r.get("brand"), "color": r.get("color"),
        "clr_code": r.get("clr_code"),
        "spec": r.get("spec"), "thick": r.get("thickness"),
        "len": r.get("length_mm"), "wid": r.get("width_mm"), "hei": r.get("height_mm"),
        "conv": r.get("conv_qty"), "price": r.get("price"),
        "src": source,
    } for r in rows]
    conn.execute(text(
        "INSERT INTO app_material (goods_code, goods_name, erp_id, sort_name, "
        "price_unit, qty_unit, stock_unit, currency, brand, color, clr_code, spec, thickness, "
        "length_mm, width_mm, height_mm, conv_qty, price, source, synced_at, updated_at) "
        "VALUES (:code, :name, :erp_id, :sort, :pu, :qu, :su, :cur, :brand, "
        ":color, :clr_code, :spec, :thick, :len, :wid, :hei, :conv, :price, :src, "
        "GETDATE(), GETDATE())"),
        params)


def _update(conn, old, row, changes, source="erp_api"):
    params = {"code": old["goods_code"], "src": source}
    sets = []
    if "goods_name" in changes:
        sets.append("goods_name=:name"); params["name"] = row["goods_name"]
    if "sort_name" in changes:
        sets.append("sort_name=:sort"); params["sort"] = row["sort_name"]
    if "price_unit" in changes:
        sets.append("price_unit=:pu"); params["pu"] = row["price_unit"]
    if "qty_unit" in changes:
        sets.append("qty_unit=:qu"); params["qu"] = row["qty_unit"]
    if "stock_unit" in changes:
        sets.append("stock_unit=:su"); params["su"] = row["stock_unit"]
    if "brand" in changes:
        sets.append("brand=:brand"); params["brand"] = row["brand"]
    if "color" in changes:
        sets.append("color=:color"); params["color"] = row["color"]
    if "clr_code" in changes:
        sets.append("clr_code=:clr_code"); params["clr_code"] = row["clr_code"]
    if "spec" in changes:
        sets.append("spec=:spec"); params["spec"] = row["spec"]
    if "thickness" in changes:
        sets.append("thickness=:thick"); params["thick"] = row["thickness"]
    if "length_mm" in changes:
        sets.append("length_mm=:len"); params["len"] = row["length_mm"]
    if "width_mm" in changes:
        sets.append("width_mm=:wid"); params["wid"] = row["width_mm"]
    if "height_mm" in changes:
        sets.append("height_mm=:hei"); params["hei"] = row["height_mm"]
    if "conv_qty" in changes:
        sets.append("conv_qty=:conv"); params["conv"] = row["conv_qty"]
    if "price" in changes:
        sets.append("price=:price"); params["price"] = row["price"]
    sets += ["source=:src", "synced_at=GETDATE()", "updated_at=GETDATE()"]
    conn.execute(text(
        "UPDATE app_material SET %s WHERE goods_code=:code" % ", ".join(sets)), params)


def _empty_stats():
    """同步统计骨架（★ 2026-10-30 收拢：common.master_crud.empty_stats）。"""
    from common import master_crud as _mc
    return _mc.empty_stats()


def sync_materials(dry_run=False, force=False):
    """从 ERP 拉取物料主数据 → 一次拉取同时补 app_material / material_master。

    数据源优先级：
      ① erp_api_material.base_url 非空 → 走数夫 sfapi 接口（BOM005_FrmRM / BOM005_RMMst）；
      ② 否则 → 走 erp.material_sql 指定的 SQL 查询（向后兼容）。

    ★ 2026-11-28 统一口径：页面「物料库」和 BOM 选料都读 material_master；
      物料同步不能再只写 app_material。这里同一次 ERP 拉取、同一事务里：
        · app_material：完整副本（保留原全字段更新逻辑）；
        · material_master：只补缺（不覆盖人工维护的价格/类别），保证页面与选料有数据。
      本地 app_material 与 material_master 都已齐（material_master ≥ 90% app 行数）才跳过；
      只有 app_material 有数据、material_master 空/明显落后时仍会拉一次补齐。

    返回 {ok, mode, source, sql, api, dry_run, skipped?, stats, message, hint?, errors, warnings}。
    源查询失败不抛异常，返回 ok=False，便于前端直接展示原因。
    """
    # ★ 2026-11-08：dry_run 只预览，绝不执行 DDL（建表/补列）
    ensure_table(allow_ddl=not dry_run)
    if not force:
        local_n = _local_count()
        try:
            mm_n = _material_master_count() if local_n > 0 else 0
        except Exception:                                        # noqa: BLE001
            mm_n = 0
        # ★ 2026-11-28：不能只看 app_material。旧库只清了 material_master 时，
        #   app_material 仍 >0 → 旧逻辑直接 skip，页面永远没有数据。
        if local_n > 0 and mm_n >= local_n * 0.9:
            stats = _empty_stats()
            stats["total"] = local_n
            stats["material_master_total"] = mm_n
            # ★ 2026-11-08 闭环提示：老库升级后历史行长宽高全空，普通「同步」按
            #   既有口径跳过拉取 → 用户不点强制同步就永远拿不到长宽高。这里如实
            #   统计缺口并提示，不擅自改变 skip 语义（7.5 万行强制拉取很重）。
            dims_missing = 0
            try:
                with _engine().connect() as _dc:
                    dims_missing = int(_dc.execute(text(
                        "SELECT COUNT(*) FROM app_material "
                        "WHERE length_mm IS NULL AND width_mm IS NULL "
                        "AND height_mm IS NULL")).scalar() or 0)
            except Exception:                                    # noqa: BLE001
                dims_missing = -1        # 老库还没补列 → 不猜，交强制同步处理
            _msg = ("拉取数据 0 条（app_material %d 条 / material_master %d 条，已齐，跳过重复同步）"
                    % (local_n, mm_n))
            dims_filled = 0
            dims_msg = ""
            # ★ 2026-11-23 用户口径「物料库得把长宽高取过来」：
            #   默认同步跳过 ERP 拉取，但**不能跳过本地尺寸回填** —— 否则 7.5 万行
            #   永远缺长宽高。这里用本地 erp_goods_info 主档补 app_material +
            #   material_master + BOM 材料行；不打 ERP 接口，不改变 skip 语义。
            if dims_missing != 0 and not dry_run:
                try:
                    from business_logic import biz_material_dims as _md
                    _fill = _md.refresh_all(dry_run=False)
                    _a, _m = _fill.get("app_material") or {}, _fill.get("material_master") or {}
                    _b = _fill.get("bom") or {}
                    dims_filled = int(_a.get("filled") or 0)
                    dims_msg = ("；ERP 主档回填：app_material %d 条、物料库 %d 条；"
                                "BOM 材料行重算 %d 条") % (
                        dims_filled, int(_m.get("filled") or 0),
                        int(_b.get("updated") or 0))
                except Exception as _e:                          # noqa: BLE001
                    dims_msg = "；长宽高回填失败（%s: %s）" % (type(_e).__name__, str(_e)[:120])
            if dims_missing > 0 and not dims_msg:
                _msg += "；其中 %d 条缺长宽高，请 Shift+点「同步」强制刷新 ERP 主档" \
                        % dims_missing
            elif dims_msg:
                _msg += dims_msg
            return {
                "ok": True, "mode": "skip", "skipped": True,
                "source": "本地已有物料（已跳过拉取）",
                "sql": "", "api": None, "dry_run": bool(dry_run),
                "local_total": local_n, "stats": stats,
                "dims_missing": dims_missing, "dims_filled": dims_filled,
                "message": _msg,
                "errors": [], "warnings": [],
                "error_count": 0, "warning_count": 0,
            }
    api = _api_cfg()
    use_api = bool(_s(api.get("base_url")))
    src = "" if use_api else _source_url_material()
    sql = "" if use_api else _material_sql()
    mode = "erp_api" if use_api else ("erp" if src else "local")
    source_label = (
        "ERP 接口 %s（%s / %s）" % (_s(api.get("base_url")),
                                  _s(api.get("form_code")), _s(api.get("inter_code")))
        if use_api else
        ("ERP 独立源" if src else "本地 FurnitureCADDB（未配置外部 ERP 源）"))
    base = {"mode": mode, "source": source_label, "sql": sql,
            "api": ({"base_url": _s(api.get("base_url")),
                     "form_code": _s(api.get("form_code")),
                     "inter_code": _s(api.get("inter_code")),
                     "return_fields": _s(api.get("return_fields")),
                     "oth_where": _s(api.get("oth_where"))} if use_api else None),
            "dry_run": bool(dry_run)}

    try:
        if use_api:
            rows, _api_res = _fetch_from_api(api)
        else:
            with _engine(src or None).connect() as sc:
                rows = sc.execute(text(sql)).mappings().all()
    except Exception as e:                                       # noqa: BLE001
        hint = ("请检查 config_app.json 的 erp_api_material（base_url / username / "
                "password / form_code / inter_code），以及本机能否访问 %s"
                % (_s(api.get("base_url")) or "ERP 接口")
                if use_api else
                "请检查 config_app.json 的 erp.material_sql（及 erp.source_connection）；"
                "查询结果至少要有 material_code、name 两列")
        msg = "读取 ERP 物料失败：%s: %s" % (type(e).__name__, str(e)[:300])
        return {**base, "ok": False, "message": msg, "hint": hint,
                "stats": _empty_stats(),
                "errors": [{"row": 0, "item": "", "message": msg}], "warnings": []}

    # 源正常返回但没有行：这是「0 条」，不是错误
    if not rows:
        return {**base, "ok": True,
                "message": "拉取数据 0 条（源未返回任何物料）",
                "stats": _empty_stats(), "errors": [], "warnings": [],
                "error_count": 0, "warning_count": 0}

    cfg = _erp_cfg()
    max_rows = int(cfg.get("max_rows") or api.get("max_rows") or 200000)
    truncated = bool(max_rows > 0 and len(rows) > max_rows)
    if truncated:
        rows = rows[:max_rows]

    src_rows, errors, warnings, seen = [], [], [], {}
    dims_filled = 0
    for i, r in enumerate(rows):
        raw = {str(k).strip().lower(): v for k, v in dict(r).items()}
        try:
            # ★ 2026-11-08：源没带长宽高（SQL 回落 / 老接口表单）→ 从 ERP 主档补
            if _fill_dims_from_erp(raw):
                dims_filled += 1
            row, warns = _norm_material(raw)
            key = row["goods_code"].lower()
            if key in seen:
                warnings.append({"row": i + 2, "item": row["goods_code"],
                                 "message": "物料代号重复，已以后一条为准"})
                src_rows[seen[key]] = row
            else:
                seen[key] = len(src_rows)
                src_rows.append(row)
            for w in warns:
                warnings.append({"row": i + 2, "item": row["goods_code"], "message": w})
        except Exception as e:                                   # noqa: BLE001
            errors.append({"row": i + 2, "item": "", "message": "%s: %s" % (type(e).__name__, e)})

    stats = _empty_stats()
    stats.update({"total": len(rows), "source_rows": len(src_rows), "failed": len(errors),
                  "dims_filled": dims_filled})
    src_tag = "erp_api" if use_api else "erp"

    try:
        with _engine().begin() as c:
            existing = _existing(c)
            insert_batch = []
            for row in src_rows:
                key = row["goods_code"].lower()
                old = existing.get(key)
                try:
                    if old is None:
                        stats["inserted"] += 1
                        if not dry_run:
                            insert_batch.append(row)
                        existing[key] = row
                        continue
                    changes = [f for f in _COMPARE_FIELDS
                               if not _field_eq(f, row.get(f), old.get(f))]
                    if changes:
                        stats["updated"] += 1
                        if not dry_run:
                            _update(c, old, row, changes, src_tag)
                        existing[key] = {**old, **{k: row[k] for k in changes}}
                    else:
                        stats["unchanged"] += 1
                except Exception as e:                           # noqa: BLE001
                    stats["failed"] += 1
                    errors.append({"row": 0, "item": row["goods_code"],
                                   "message": "%s: %s" % (type(e).__name__, e)})
            # 批量落库：新增行一次性 executemany（避免 7.5 万次单条往返）
            if insert_batch and not dry_run:
                _insert_many(c, insert_batch, src_tag)
            # ★ 2026-11-28：同一批 ERP 行补 material_master（页面/选料唯一读源）。
            #   只补缺；app_material 已存在不影响。
            if not dry_run:
                try:
                    stats["material_master_inserted"] = _insert_material_master_missing(
                        c, src_rows)
                except Exception as _e:                       # noqa: BLE001
                    stats["material_master_inserted"] = 0
                    warnings.append({"row": 0, "item": "", "message":
                                     "material_master 补齐失败：%s: %s"
                                     % (type(_e).__name__, str(_e)[:120])})
            stats["skipped"] = stats["unchanged"]
    except Exception as e:                                       # noqa: BLE001
        stats["failed"] += 1
        errors.append({"row": 0, "item": "", "message": "写库失败：%s: %s" % (type(e).__name__, e)})

    if stats["inserted"] == 0 and stats["updated"] == 0 and stats["failed"] == 0:
        msg = "拉取数据 0 条（%d 条已是最新）" % stats["unchanged"]
    else:
        msg = ("预览：源 %d 条，新增 %d / 更新 %d / 不变 %d / 失败 %d"
               if dry_run else
               "源 %d 条：新增 %d / 更新 %d / 不变 %d / 失败 %d") % (
                   stats["source_rows"], stats["inserted"], stats["updated"],
                   stats["unchanged"], stats["failed"])
    if truncated:
        msg += "；已按 max_rows=%d 截断" % max_rows
    _mm_ins = int(stats.get("material_master_inserted") or 0)
    if _mm_ins:
        msg += "；material_master 新增 %d 条" % _mm_ins
    # ★ 2026-11-23：强制拉取完也要把尺寸灌到物料库/BOM 材料行（同一口径，不另算）
    dims_filled = 0
    if not dry_run:
        try:
            from business_logic import biz_material_dims as _md
            _fill = _md.refresh_all(dry_run=False, force=True)
            _a, _m = _fill.get("app_material") or {}, _fill.get("material_master") or {}
            _b = _fill.get("bom") or {}
            dims_filled = int(_a.get("filled") or 0)
            if dims_filled or int(_m.get("filled") or 0) or int(_b.get("updated") or 0):
                msg += ("；长宽高回填 app_material %d / 物料库 %d，BOM 材料行 %d"
                        % (dims_filled, int(_m.get("filled") or 0),
                           int(_b.get("updated") or 0)))
        except Exception as _e:                                  # noqa: BLE001
            warnings.append({"row": 0, "item": "", "message":
                             "长宽高回填失败：%s: %s" % (type(_e).__name__, str(_e)[:120])})
    return {**base, "ok": not errors, "message": msg,
            "truncated": truncated, "stats": stats,
            "dims_filled": dims_filled,
            "errors": errors[:100], "warnings": warnings[:100],
            "error_count": len(errors), "warning_count": len(warnings)}


def _source_url_material():
    return _s(_erp_cfg().get("source_connection"))


# ---------------------------------------------------------------- 查询
def list_materials(q="", limit=500):
    """物料检索：统一读 material_master（页面物料库 / BOM 选料的唯一主档）。

    ★ 2026-11-28：旧实现读 app_material，导致与 material_master 形成两套读源；
      物料同步补齐 material_master 后，这里只保留一个来源。返回字段名仍兼容
      旧 /api/material/list（goods_code/goods_name/price_unit…），前端无需分支。
    """
    ensure_table()
    limit = max(1, min(int(limit or 500), 5000))
    conds = []
    params = {"lim": limit}
    q = _s(q)
    _sel = ("SELECT TOP (:lim) material_code, name, category, price, usage_unit, "
            "purchase_unit, price_unit, currency, brand, spec_note, std_thickness, "
            "length_mm, width_mm, height_mm, clr_name, clr_code, erp_id, updated_at "
            "FROM material_master ")
    if q:
        import re as _re
        if _re.fullmatch(r"[A-Za-z0-9._\-*/]{4,}", q):
            with _engine().connect() as c:
                hit = c.execute(text(_sel + "WHERE material_code = :qc"), {"qc": q, "lim": limit}) \
                    .mappings().all()
            if hit:
                return {"ok": True, "rows": [_mm_row_dict(r) for r in hit], "total": len(hit)}
        esc = q.replace("[", "[[]").replace("%", "[%]").replace("_", "[_]")
        conds.append("(material_code LIKE :q OR name LIKE :q OR category LIKE :q "
                     "OR brand LIKE :q OR clr_name LIKE :q OR clr_code LIKE :q "
                     "OR spec_note LIKE :q)")
        params["q"] = "%" + esc + "%"
    where = ("WHERE %s" % " AND ".join(conds)) if conds else ""
    with _engine().connect() as c:
        rows = c.execute(text(_sel + "%s ORDER BY name, material_code" % where),
                         params).mappings().all()
    return {"ok": True, "rows": [_mm_row_dict(r) for r in rows], "total": len(rows)}


# ============================================================
# 2026-11-25：缺口单价批量精确查询
# 旧前端逐个调 /api/table/material_master?q=... —— 该接口是六列 LIKE 模糊扫，
# 12.3 万行时单次要 4~8 秒；31 行缺口串行查 → 弹窗卡住一两分钟。
# 这里按 material_master 的业务主键 match_key 精确查（PK 命中，实测毫秒级），
# 一次请求批量返回；前端只拿结果渲染，不在浏览器算价。
# ============================================================
def price_map(keys=None):
    """按 match_key / material_code 批量取本地单价 → {请求键: price}。

    ★ 2026-12-02（用户实报「有现价了还需要一直补缺口」）：
      弹窗徽标按 material_master 查价显示「已有价」，缺口判定却只看
      mat_detail.price / mat_detail.ok —— 两套取数把用户夹在中间，补了价也不消失。
      同一物料可能占两行（业务名 / ERP 品号），两个键都认；一次 IN 查询，不请求 ERP。
    未登记的键不出现在结果里；TTL 缓存由调用方 biz_row_gap 负责。
    """
    uniq = []
    for k in (keys if isinstance(keys, (list, tuple)) else []):
        k = _s(k)
        if k and k not in uniq:
            uniq.append(k)
    out = {}
    if not uniq:
        return out
    with _engine().connect() as c:
        for i in range(0, len(uniq), 900):          # SQL Server 单语句参数上限 2100
            chunk = uniq[i:i + 900]
            ph = ",".join(":k%d" % j for j in range(len(chunk)))
            params = {"k%d" % j: v for j, v in enumerate(chunk)}
            for col in ("match_key", "material_code"):
                for r in c.execute(text(
                        "SELECT %s AS k, price FROM material_master WHERE %s IN (%s)"
                        % (col, col, ph)), params).mappings():
                    k = _s(r.get("k"))
                    if k in chunk and k not in out:
                        out[k] = float(r.get("price") or 0)
    return out


def price_lookup(keys=None):
    """按 material_master.match_key 精确批量取单价。

    返回 {"ok": True, "rows": [{match_key, material_code, name, price,
    price_unit, usage_unit, purchase_unit, erp_match_status}]}；
    不存在的键不编造行，前端照旧显示「物料库无此物料」。

    ★ 2026-12-02（用户实报部署到服务器后「单价读取失败：请求超时」）：
      旧实现是 `for key in uniq: SELECT ... WHERE match_key = :k` —— 200 个键就是
      200 次数据库往返。本机库往返亚毫秒、实测无感；部署到服务器后库在另一台机器，
      单次往返几十毫秒，200 次直接十几秒，撞穿前端 30s 超时。
      这里改成与 price_map 同口径的分块 IN 查询（一次 ≤900 键，SQL Server 参数
      上限 2100），1 次往返拿全。语义不变：同键多行只取第一行、输入顺序输出。
    """
    keys_in = keys if isinstance(keys, (list, tuple)) else []
    uniq = []
    for k in keys_in:
        k = _s(k)
        if k and k not in uniq:
            uniq.append(k)
    uniq = uniq[:200]
    if not uniq:
        return {"ok": True, "rows": []}
    found = {}
    with _engine().connect() as c:
        for i in range(0, len(uniq), 900):
            chunk = uniq[i:i + 900]
            ph = ",".join(":k%d" % j for j in range(len(chunk)))
            params = {"k%d" % j: v for j, v in enumerate(chunk)}
            for r in c.execute(text(
                    "SELECT material_code, match_key, name, price, price_unit, "
                    "usage_unit, purchase_unit, erp_match_status "
                    "FROM material_master WHERE match_key IN (%s)" % ph
            ), params).mappings():
                key = _s(r.get("match_key"))
                if not key or key in found:
                    continue
                d = dict(r)
                d["match_key"] = key
                d["material_code"] = _s(d.get("material_code"))
                d["name"] = _s(d.get("name"))
                d["price"] = float(d.get("price") or 0)
                for f in ("price_unit", "usage_unit", "purchase_unit", "erp_match_status"):
                    d[f] = _s(d.get(f))
                found[key] = d
    return {"ok": True, "rows": [found[k] for k in uniq if k in found]}
