# -*- coding: utf-8 -*-
"""biz_erp_goods_sync —— 从数夫 ERP 拉取产品基础资料，存本地 erp_goods_info 表。

接口
----
POST http://<ERP_SERVER>:1203/sfapi/BaseFormInter/GetData
form_code = POM006_FrmFoolproofRulesSet
inter_code = WindowsOpenGoods

返回字段（按 Soonfor 规范）
----------------------------
  fGoodsCode    产品代号
  fGoodsID      货品 ID
  fGoodsName    产品名称
  fGoodsType    货品类型：1产品 2材料 3部件 4设备 5工模具 6刀具 7板件
                8自定义 9门板自定义（遗留字母 A=部件分类库 D=外协/工艺；
                早期版本的 C 是材料，落库时统一归一为 '2'）
  fnh / fnl / fnw   净高 / 净长 / 净宽
  fQuickQuery   速查码
  fSizeDesc     规格描述
  fStdUnit      标准单位

和 biz_erp_match 同源 —— 那个模块用这套接口查 match 时只取 fGoodsCode；
本模块取全字段落库，给基础数据页和后续匹配复用。

同步策略
--------
  · Upsert：以 fGoodsCode 为主键，本地已存就更新、没存就插入；
  · 软删：ERP 端下架/删除的货品（返回 status=0 或 fGoodsID 为空时）→ 本地 fActive=0，
    不硬删保留历史 BOM 引用；
  · 时间戳：每次同步更新 synced_at，前端可展示"同步于 xx:xx:xx"。
"""

import datetime as _dt
import os as _os
import sys as _sys
import threading as _threading
import time as _time

from common.num_parse import to_number

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT, _os.path.join(_ROOT, "business_logic"),
           _os.path.join(_ROOT, "common"),
           _os.path.join(_ROOT, "backend")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)


# ---------------------------------------------------------------- 表结构
# ★ 2026-11-16（用户口径：默认只拉 1/2/3，按货品类型分表入库，测试环境可重建）
#   分表：1→erp_goods_product  2→erp_goods_material  3→erp_goods_part
#        4~9 及遗留 A/B/D → erp_goods_other（按需显式拉取，不进默认同步）
#   视图 erp_goods_info = 四表 UNION ALL —— 保持既有 20+ 处 SELECT 调用零改动。
GOODS_TYPE_LABEL = {
    "1": "产品", "2": "材料", "3": "部件", "4": "设备", "5": "工模具",
    "6": "刀具", "7": "板件", "8": "自定义", "9": "门板自定义",
    "10": "工序", "A": "部件分类库", "B": "部件", "C": "材料", "D": "外协/工艺",
}

# 旧字母口径 → 数字口径（只归一语义明确的：C=材料）
#   B/A/D 不猜（本地各 1~3 行），原样落 erp_goods_other，避免把部件分类库误当部件。
_TYPE_ALIAS = {"C": "2"}

_TYPE_TABLE = {"1": "erp_goods_product", "2": "erp_goods_material", "3": "erp_goods_part"}
_OTHER_TABLE = "erp_goods_other"
_TYPE_TABLES = ("erp_goods_product", "erp_goods_material", "erp_goods_part", _OTHER_TABLE)
VIEW_NAME = "erp_goods_info"
# ★ 2026-11-23 用户口径「同步材料要进我的物料库，ERP 货品资料只存产品和部件」：
#   拉取范围仍含材料(2)，但材料行**不再落 erp_goods_material 分表**，
#   而是 upsert 进本地物料库 material_master（见 _store_rows 的 t=='2' 分支）；
#   「ERP货品资料」页只查产品(1)/部件(3)。
DEFAULT_TYPES = ("1", "2", "3")          # 拉取范围：产品 / 材料 / 部件（材料落物料库）
MATERIAL_TABLE = "material_master"        # 材料落库目标（本地物料库）
GOODS_TYPES = ("1", "3")                  # 货品资料页可见类型（产品 / 部件）
_COLS = ("fGoodsCode, fGoodsID, fGoodsName, fGoodsType, fnh, fnl, fnw, "
         "fQuickQuery, fSizeDesc, fStdUnit, fClrCode, fClrName, fIfCategory, "
         "fActive, synced_at")

# ★ 2026-11-25 用户口径「拉取物料库/产品库/部件库时多这俩个字段」：
#   颜色代号 + 颜色名称随货品一起落库，前端不再二次查 ERP。
_LEGACY_COLS = ("fGoodsCode, fGoodsID, fGoodsName, fGoodsType, fnh, fnl, fnw, "
                "fQuickQuery, fSizeDesc, fStdUnit, fActive, synced_at")

_COLS_DEF = """fGoodsCode   NVARCHAR(64)   NOT NULL,
    fGoodsID     INT                NULL,
    fGoodsName   NVARCHAR(512)      NULL,
    fGoodsType   NVARCHAR(8)        NULL,
    fnh          FLOAT              NULL,
    fnl          FLOAT              NULL,
    fnw          FLOAT              NULL,
    fQuickQuery  NVARCHAR(64)       NULL,
    fSizeDesc    NVARCHAR(512)      NULL,
    fStdUnit     NVARCHAR(16)       NULL,
    fClrCode     NVARCHAR(64)       NULL,
    fClrName     NVARCHAR(128)      NULL,
    fIfCategory  NVARCHAR(8)        NULL,
    fActive      BIT            NOT NULL DEFAULT 1,
    synced_at    DATETIME           NULL,"""

_TABLE_SQL = """CREATE TABLE {t} (
    {cols}
    CONSTRAINT PK_{t} PRIMARY KEY (fGoodsCode)
)"""

_VIEW_SQL = """CREATE VIEW erp_goods_info AS
SELECT {c} FROM erp_goods_product
UNION ALL SELECT {c} FROM erp_goods_material
UNION ALL SELECT {c} FROM erp_goods_part
UNION ALL SELECT {c} FROM erp_goods_other""".replace("{c}", _COLS)


def norm_type(v):
    """货品类型归一：'c'→'2'，其余大写原样（空 → ''）。"""
    s = str(v or "").strip().upper()
    return _TYPE_ALIAS.get(s, s)


def table_of(v):
    """货品类型 → 分表名。1/2/3 各自一表，其余全部进 other。"""
    return _TYPE_TABLE.get(norm_type(v), _OTHER_TABLE)


def resolve_types(types=None):
    """归一调用方传入的类型参数。

    None / '' / 'default' → DEFAULT_TYPES（产品 1 / 部件 3；材料 2 走物料库）
    'all'                 → 1~9（其余字母类型仍只随 other 表出现）
    '1' / ['1','2'] / 1   → 统一成字符串列表
    """
    if types is None:
        return list(DEFAULT_TYPES)
    if isinstance(types, (list, tuple, set)):
        items = [norm_type(x) for x in types]
    else:
        raw = str(types).strip().lower()
        if raw in ("", "default", "1,2,3"):
            items = list(DEFAULT_TYPES)
        elif raw == "all":
            items = [str(i) for i in range(1, 10)]
        else:
            items = [norm_type(x) for x in raw.replace("，", ",").split(",")]
    return [x for x in items if x]


def _mssql_kind(c, name):
    """返回 SQL Server 对象类型：'U' 表 / 'V' 视图 / '' 不存在。

    注意 sys.objects.type 是 CHAR(2)，会带尾空格（'U '），必须 strip 再比较。
    """
    from sqlalchemy import text as _t
    return str(c.execute(_t("SELECT type FROM sys.objects WHERE name=:n"),
                         {"n": name}).scalar() or "").strip()


_ENSURED = set()          # 每 engine 只做一次结构自愈（并发下重复执行也只是幂等 DDL）

# ★ 2026-11-26：fIfCategory（是否类货品 0非类/1类）跟着老库一起自愈补列，
#   与 2026-11-25 颜色两列同一套机制（缺列 → 补列 + 重建视图）。
_EXTRA_COLS = (("fClrCode", "fClrCode NVARCHAR(64) NULL"),
               ("fClrName", "fClrName NVARCHAR(128) NULL"),
               ("fIfCategory", "fIfCategory NVARCHAR(8) NULL"))


def _has_col(c, table, col):
    from sqlalchemy import text as _t
    return c.execute(_t(
        "SELECT 1 FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME=:t AND COLUMN_NAME=:c"),
        {"t": table, "c": col}).first() is not None


def _missing_extra_cols(c, table):
    """该分表是否缺补列（颜色 / 是否类货品；缺 → 需补列 + 重建视图）。"""
    return any(not _has_col(c, table, col) for col, _ddl in _EXTRA_COLS)


def _add_extra_cols(c, table):
    """幂等补 fClrCode / fClrName / fIfCategory（老客户库先建表后加列）。"""
    from sqlalchemy import text as _t
    for col, ddl in _EXTRA_COLS:
        if not _has_col(c, table, col):
            c.execute(_t("ALTER TABLE %s ADD %s" % (table, ddl)))
            print("[ERP货品] %s 缺 %s 列 → 已自动补列" % (table, col))


def _ensure_tables(eng, migrate=True):
    """确保 4 张分表 + 兼容视图存在。

    migrate=True：发现旧的单表 erp_goods_info（USER_TABLE）时，把存量按货品类型
    分发进 4 张分表（字母 C 归一为 '2'），校验通过后再拆除旧表 —— 不丢数据，
    ERP 不可用也不会把界面清空。分表已有数据则只拆旧表、不重复迁移。

    返回 {"built": [新建表], "migrated": {表: 行数}, "dropped_old": bool}
    """
    from sqlalchemy import text as _t
    key = str(getattr(eng, "url", "") or id(eng))
    if key in _ENSURED:
        return {"built": [], "migrated": {}, "dropped_old": False}

    built, migrated, dropped_old = [], {}, False
    with eng.begin() as c:
        kind = _mssql_kind(c, VIEW_NAME)
        tables_ok = all(_mssql_kind(c, t) for t in _TYPE_TABLES)
        color_missing = [t for t in _TYPE_TABLES
                         if _mssql_kind(c, t) and _missing_extra_cols(c, t)]
        if kind == "V" and tables_ok and not color_missing:
            # 结构已就绪（视图 + 四张分表 + 补列都在）→ 不重建，避免起服务首查卡住
            _ENSURED.add(key)
            return {"built": [], "migrated": {}, "dropped_old": False, "ready": True}
        if kind == "V":
            c.execute(_t("DROP VIEW " + VIEW_NAME))

        for t in _TYPE_TABLES:
            if not _mssql_kind(c, t):
                c.execute(_t(_TABLE_SQL.format(t=t, cols=_COLS_DEF)))
                built.append(t)
            else:
                _add_extra_cols(c, t)      # 老表补列（补过则原样放行）

        # 物料库页（app_material）只补代号列：color 列本就是颜色名称（2026-11-25）
        if _mssql_kind(c, "app_material") == "U" and not _has_col(c, "app_material", "clr_code"):
            c.execute(_t("ALTER TABLE app_material ADD clr_code NVARCHAR(64) NULL"))
            print("[ERP货品] app_material 缺 clr_code 列 → 已自动补列")

        if kind == "U":
            # 旧单表 → 分表。只在分表全空时迁移，避免二次执行重复插入撞主键。
            empty = all(
                (c.execute(_t("SELECT COUNT(*) FROM " + t)).scalar() or 0) == 0
                for t in _TYPE_TABLES
            )
            if empty and migrate:
                old_n = c.execute(_t("SELECT COUNT(*) FROM " + VIEW_NAME)).scalar() or 0
                sel = ("fGoodsCode, fGoodsID, fGoodsName, {ty}, fnh, fnl, fnw, "
                       "fQuickQuery, fSizeDesc, fStdUnit, fActive, synced_at")
                plans = (
                    ("erp_goods_product", "'1'", "fGoodsType='1'"),
                    ("erp_goods_material", "'2'",
                     "(fGoodsType='2' OR UPPER(LTRIM(RTRIM(fGoodsType)))='C')"),
                    ("erp_goods_part", "'3'", "fGoodsType='3'"),
                    (_OTHER_TABLE, "fGoodsType",
                     "fGoodsType NOT IN ('1','2','3') "
                     "AND UPPER(LTRIM(RTRIM(fGoodsType)))<>'C'"),
                )
                for t, ty, cond in plans:
                    # other 表的类型列原样保留（可能是 A/B/D/NULL）
                    # 旧单表没有颜色列 → 用 _LEGACY_COLS 对齐，颜色列留空待同步补
                    sql = ("INSERT INTO %s (%s) SELECT %s FROM erp_goods_info WHERE %s"
                           % (t, _LEGACY_COLS, sel.format(ty=ty), cond))
                    c.execute(_t(sql))
                    migrated[t] = c.execute(
                        _t("SELECT COUNT(*) FROM " + t)).scalar() or 0
                got_n = sum(int(v) for v in migrated.values())
                if got_n != int(old_n):
                    # 迁移数对不上 → 抛错回滚（事务内建的 4 表一起撤销），旧表原样保留
                    raise RuntimeError(
                        "分表迁移行数不符：旧表 %d 行，分表合计 %d 行（%s）"
                        % (old_n, got_n, migrated))
            c.execute(_t("DROP TABLE " + VIEW_NAME))
            dropped_old = True

        c.execute(_t(_VIEW_SQL))
        # 索引：分表各自建（视图不支持普通索引；查询由 SQL Server 把谓词下发到各表）
        for t in _TYPE_TABLES:
            try:
                c.execute(_t(
                    "IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name=:n "
                    "AND object_id=OBJECT_ID(:t)) "
                    "CREATE INDEX ix_%s_active ON %s ([fActive]) "
                    "INCLUDE ([fGoodsName],[fnl],[fnw],[fnh])" % (t, t)
                ), {"n": "ix_%s_active" % t, "t": t})
                c.execute(_t(
                    "IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name=:n "
                    "AND object_id=OBJECT_ID(:t)) "
                    "CREATE INDEX ix_%s_type ON %s ([fGoodsType])" % (t, t)
                ), {"n": "ix_%s_type" % t, "t": t})
            except Exception:                                     # noqa: BLE001
                pass

    _ENSURED.add(key)
    return {"built": built, "migrated": migrated, "dropped_old": dropped_old}


def _ensure_table(eng):
    """兼容旧调用名（内部改走 _ensure_tables）。"""
    return _ensure_tables(eng)



# ---------------------------------------------------------------- ERP 拉取
_ERP_FORM_CODE = "POM006_FrmFoolproofRulesSet"
_ERP_INTER_CODE = "WindowsOpenGoods"
_ERP_RETURN_FIELDS = (
    "fGoodsCode,fGoodsID,fGoodsName,fGoodsType,"
    "fnh,fnl,fnw,fQuickQuery,fSizeDesc,fStdUnit,fClrCode,fClrName,fIfCategory"
)

# ★ 2026-11-27（用户口径「fCDate/fModiDate 建立/修改日期，五分钟前新增或修改的才同步」）：
#   ERP 的 fOthWhere 不接受带字段名的条件（实测直接报「列名 'fCDate' 不明确」——
#   GoodsMst_Fg 是多表 JOIN，日期列名有歧义），服务端过滤走不通。
#   所以改成：return_fields 里多要这两列，拉到本地后按时间窗裁一次再落库。
_ERP_TIME_FIELDS = "fCDate,fModiDate"
_SYNC_FIELDS = _ERP_RETURN_FIELDS + "," + _ERP_TIME_FIELDS
_WINDOW_MINUTES = 5          # 增量同步回看窗口：只同步这么久以内新增/修改过的货品
_WINDOW_MAX_MINUTES = 24 * 60  # 窗口上限：进程停了很久也不至于把整库重扫一遍


def _window_state_path():
    return _os.path.join(_ROOT, "data", "erp_goods_sync_window.json")


def _load_window_state():
    """上次成功同步的窗口信息（读不到返回空 dict，不影响主流程）。"""
    try:
        import json as _json
        with open(_window_state_path(), "r", encoding="utf-8") as f:
            data = _json.load(f) or {}
        return data if isinstance(data, dict) else {}
    except Exception:                                            # noqa: BLE001
        return {}


def _save_window_state(start, pulled, kept):
    """记住本次窗口，供页面/排障查看（下次窗口不依赖它，避免改口径后行为漂移）。"""
    try:
        import json as _json
        path = _window_state_path()
        _os.makedirs(_os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            _json.dump({"last_end": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "window_start": start.strftime("%Y-%m-%d %H:%M:%S"),
                        "window_minutes": _WINDOW_MINUTES,
                        "pulled": int(pulled), "kept": int(kept)}, f,
                       ensure_ascii=False, indent=2)
        _os.replace(tmp, path)
    except Exception:                                            # noqa: BLE001
        pass


def _parse_dt(value):
    """ERP 日期列 → datetime；解析不了给 None（'2026-11-25 14:22:22' / '...T...' / 纯日期）。"""
    s = str(value or "").strip()
    if not s or s.upper() == "NULL":
        return None
    s = s.replace("T", " ").replace("/", "-")
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16), ("%Y-%m-%d", 10)):
        try:
            return _dt.datetime.strptime(s[:n], fmt)
        except ValueError:
            continue
    return None


def _row_ts(r):
    """一行货品的「最后变动时间」= max(fCDate 建立, fModiDate 修改)；都没有 → None。"""
    ts = [t for t in (_parse_dt(r.get("fCDate")), _parse_dt(r.get("fModiDate"))) if t]
    return max(ts) if ts else None


def _in_window(r, start):
    """是否落在同步窗口内。判不出时间（ERP 没给日期）→ 保留，宁可多同步不丢货。"""
    ts = _row_ts(r)
    return True if ts is None else ts >= start


def _window_start(minutes=_WINDOW_MINUTES):
    minutes = max(1, min(int(minutes or _WINDOW_MINUTES), _WINDOW_MAX_MINUTES))
    return _dt.datetime.now() - _dt.timedelta(minutes=minutes)



def pull_from_erp(where="1=1", fields=None):
    """从数夫 ERP 拉产品资料。

    where: SQL 片段（如 "fGoodsType='A'" 或 "1=1" 全量）。
    fields: 只拉指定字段（如 "fGoodsCode,fIfCategory"）—— 存量回填用，比整行快；
            留空 = 按配置 `return_fields` / 模块常量整行拉。
    返回: {ok, rows, count, message} —— sfapi_client.get_form_inter_data() 同口径。

    ★ 2026-11-04（用户口径「ERP 配置要能维护对应按钮的 ip 和请求」）：
      表单号/接口号/返回字段从 config_app.json 的 `erp_api_goods_info` 段读，
      留空回落本模块常量（默认值与历史行为一致）；地址/账号由 master_crud.api_cfg
      继承 erp_api，配置缺了也照常跑。
    """
    try:
        from common import sfapi_client as sf
    except Exception as e:                                          # noqa: BLE001
        return {"ok": False, "rows": [], "count": 0,
                "message": "sfapi 客户端不可用：%s" % e}

    try:
        from common import master_crud as _mc
        cfg = _mc.api_cfg("goods_info", extra_inherit=("username",))
    except Exception:                                               # noqa: BLE001
        cfg = {}

    return sf.get_form_inter_data(
        form_code=str(cfg.get("form_code") or "") or _ERP_FORM_CODE,
        inter_code=str(cfg.get("inter_code") or "") or _ERP_INTER_CODE,
        return_fields=(str(fields or "").strip()
                       or str(cfg.get("return_fields") or "")
                       or _ERP_RETURN_FIELDS),
        oth_where=where,
        cfg=cfg or None,
        include_raw=False,
    )


# ---------------------------------------------------------------- 增量拉取（NOT EXISTS 本地主键）
# ★ 2026-11-05（用户口径「接口太慢了而是在接口 fOthWhere 传 NOT EXISTS 的本地主键数据，
#   不能还是 1=1」）：
#   原来 sync() 每次都 fOthWhere="1=1" 全量拉 8 万行，再逐行 upsert —— 接口端巨慢。
#   改成：fOthWhere 里带上「本地已有主键」做排除，只取 ERP 有、本地没有的新货品。
#
#   ⚠ 为什么不是字面的 NOT EXISTS (SELECT ...)：
#   数夫 sfapi 会校验 fOthWhere 的关键字，实测 `NOT EXISTS (SELECT 1 FROM ...)` 直接被拒
#   ——「fOthWhere包含非法SQL关键字：select」。所以用**语义等价**的内联排除式：
#       fGoodsCode NOT IN ('本地码1','本地码2',...)
#   排除名单越大越慢（每片实测：≤1000 键 ~0.5s、3000 键 ~2s、8000 键直接 183s 超时
#   并把 ERP 服务拖垮），所以必须**分片**：按 fGoodsID 数值区间切分，每片只带该区间
#   的本地码做排除。fGoodsID 唯一且单调（本地 8 万行无重复），是安全切分轴；
#   ERP 端 fGoodsID/fGoodsCode 均有索引，区间谓词本身很快（~0.1~0.3s）。

_CHUNK_KEYS = 1000        # 每片排除名单上限（实测 ≤1000 稳定在秒级）
_STORE_BATCH = 500        # 落库事务批大小：每批提交，避免长事务锁住物料库/BOM 读请求
_SLICE_WORKERS = 5        # 分片并发度（81 片串行 ~7min；实测 10 并发 ≈ 39s）
# ★ 2026-11-24（用户实报「为啥超时了」）：10 并发 + 每片最多重试 2 次，在 ERP 已经变慢的
#   时段会把 ERP 拖成雪崩 —— 26 片同时在飞，单片 183s 级的查询叠着重试，接口整体远超
#   自动任务 300s 的超时，日志里「产品资料」判失败（服务端其实还在跑）。
#   降低并发到 5、重试降到 1 次：正常时段 26 片仍 ~6s，异常时段不再自我加压。
_SLICE_RETRY = 1          # 单片失败重试次数（ERP 偶发超时）


def _esc_literal(s):
    """SQL 字符串字面量转义（单引号翻倍）。"""
    return str(s).replace("'", "''")


# ★ sfapi 的 fOthWhere 会拦「非法 SQL 符号」：本地码里带 '--'（行注释符）的会被拒
#   ——「fOthWhere包含非法SQL符号：--」（实测码 'A-PART--1'）。这类码不能进字符串
#   字面量名单，改用 fGoodsID <> N（纯数值比较，不含任何符号）单点排除。
_BAD_CODE_CHARS = ("--", ";", "/*", "*/", "--")


def _is_bad_code(code):
    """码值含 sfapi 拦截的 SQL 符号 → 不能放进 NOT IN 字面量名单。"""
    s = str(code)
    return any(ch in s for ch in _BAD_CODE_CHARS)


def build_incremental_where(local_ids, local_codes, chunk_keys=_CHUNK_KEYS,
                            type_filter=None):
    """按 fGoodsID 区间切分，生成「排除本地主键」的 fOthWhere 片段列表。

    local_ids:  本地已存主键 fGoodsID 的有序列表（升序，唯一）。
    local_codes: 与 local_ids 一一对应的 fGoodsCode。
    type_filter: 货品类型（'1'/'2'/'3'/…），给了就每片都带 fGoodsType='X'。
    返回: [where_sql, ...]，每片形如
          fGoodsType='2' AND fGoodsID >= 100 AND fGoodsID < 200 AND fGoodsCode NOT IN (...)
    语义 = NOT EXISTS(本地主键) 且限定货品类型：只回该类型里 ERP 有、本地没有的货品。

    ★ 分片区间必须**无缝平铺**：片 i 的上界 = 片 i+1 的首 ID（不是 ids[-1]+1）。
      若本地 ID 有空洞（如 1,5,9），用 ids[-1]+1 会在片与片之间漏掉整段区间，
      落在漏区里的新货品永远拉不到。平铺后 ID 空间全覆盖，无遗漏。
    ★ 片 0 不设下界（覆盖最小 ID 之前的头部区间），末片不设上界（覆盖尾部）。
    ★ 排除名单要同时带**原始码**和**strip 后码**：ERP 侧存在首尾带空白的脏码
      （实测 'M-  '、'M-3500200038'），本地落库是 strip 后的值；只排除一种写法，
      另一种写法会每次都被当成"新货品"重复拉取。
    ★ 含 SQL 符号的码（'A-PART--1'）走 fGoodsID <> N 单点排除，避免被 sfapi 拒。
    ★ 2026-11-16：类型谓词用 `fGoodsType='N'`（单值，不用 IN/OR —— 实测 sfapi 对复杂
      组合比单值更易触发「非法 SQL 关键字」拦截，且单值能让 ERP 走类型索引）。
    """
    tf = norm_type(type_filter) if type_filter not in (None, "", "all") else ""
    n = len(local_ids)
    if n == 0:
        # 本地空表 → 无可排除，按类型全量取回（等价 NOT EXISTS 空集）
        if tf:
            return ["fGoodsType='%s'" % _esc_literal(tf)]
        return ["1=1"]

    out = []
    for i in range(0, n, chunk_keys):
        grp_ids = local_ids[i:i + chunk_keys]
        grp_codes = local_codes[i:i + chunk_keys]
        nxt = local_ids[i + chunk_keys] if i + chunk_keys < n else None
        if i == 0:
            # 首片：无下界（覆盖最小本地 ID 之前的新货品）
            if nxt is None:
                parts = ["1=1"]
            else:
                parts = ["fGoodsID < %d" % nxt]
        else:
            parts = ["fGoodsID >= %d" % grp_ids[0]]
            if nxt is not None:
                parts.append("fGoodsID < %d" % nxt)
        if tf:
            parts.insert(0, "fGoodsType='%s'" % _esc_literal(tf))

        excl, bad_ids = [], []
        for gid, c in zip(grp_ids, grp_codes):
            if _is_bad_code(c):
                bad_ids.append(gid)      # 含 SQL 符号 → 改用 ID 单点排除
                continue
            excl.append(c)
            s = str(c).strip()
            if s != c:
                excl.append(s)      # 脏码：原始带空白 + strip 后，两种都排除
        if excl:
            parts.append("fGoodsCode NOT IN (%s)"
                         % ",".join("'%s'" % _esc_literal(c) for c in excl))
        for gid in bad_ids:
            parts.append("fGoodsID <> %d" % gid)
        out.append(" AND ".join(parts))
    return out


def pull_incremental(local_ids=None, local_codes=None, chunk_keys=_CHUNK_KEYS,
                     workers=_SLICE_WORKERS, progress=None, type_filter=None):
    """增量拉取：只取 ERP 有、本地没有的货品（fOthWhere 带 NOT EXISTS 等价排除）。

    local_ids/local_codes: 本地已有主键；不给则按类型从对应分表读。
    type_filter: 货品类型（'1'/'2'/'3'/…）。给了就只拉该类型，且本地键取该类型分表。
    progress: 可选回调 progress(done, total, got)。
    返回: {ok, rows, count, message, slices, slices_ok, type}
    """
    from common import db_common as _D
    from sqlalchemy import text as _t

    tf = norm_type(type_filter) if type_filter not in (None, "", "all") else ""
    _mat_watermark = 0
    if local_ids is None or local_codes is None:
        eng = _D.engine()
        _ensure_tables(eng)
        # ★ 2026-11-23：材料（2）不再落 erp_goods_material（改入物料库 app_material）。
        #   口径「已经对过的不用再对」：材料增量改用 fGoodsID 水位线
        #   （只取 ERP 里比本地已同步最大 ID 更新的货品），不再拼 12 万条 NOT IN
        #   （名单式排除在这种体量下每片都要全表过滤，等于每次都全量重对一遍）。
        if tf == "2":
            with eng.connect() as c:
                _mat_watermark = int(c.execute(_t(
                    "SELECT ISNULL(MAX(erp_id), 0) FROM app_material "
                    "WHERE erp_id IS NOT NULL")).scalar() or 0)
            local_ids, local_codes = [], []
        else:
            src_tbl = table_of(tf) if tf else VIEW_NAME
            with eng.connect() as c:
                rows = c.execute(_t(
                    "SELECT fGoodsID, fGoodsCode FROM " + src_tbl +
                    " WHERE fGoodsID IS NOT NULL ORDER BY fGoodsID")).fetchall()
            pairs = sorted((int(r[0]), str(r[1])) for r in rows)
            local_ids = [p[0] for p in pairs]
            local_codes = [p[1] for p in pairs]

    if tf == "2" and _mat_watermark > 0:
        slices = ["fGoodsType='2' AND fGoodsID > %d" % _mat_watermark]
    else:
        slices = build_incremental_where(local_ids, local_codes, chunk_keys=chunk_keys,
                                         type_filter=tf or None)
    total = len(slices)
    got, ok_slices, failed = [], 0, 0
    done = 0

    # ★ 兜底过滤：ERP 侧存在首尾带空白的脏码（实测 'M-  '、'M-TS24-C-\n'），
    #   本地落库是 strip 后的值 → fOthWhere 名单（本地码）匹配不上 ERP 原始写法，
    #   这些行每次都会被当成"新货品"重复拉取。这里按 strip 后码再过滤一次。
    known = set(str(c).strip() for c in (local_codes or []))

    def _one(where):
        """拉一片；失败重试 _SLICE_RETRY 次（ERP 偶发超时）。返回 (ok, rows, 秒)。"""
        _t0 = _time.time()
        last = None
        for _ in range(_SLICE_RETRY + 1):
            r = pull_from_erp(where=where)
            if r.get("ok"):
                return True, (r.get("rows") or []), round(_time.time() - _t0, 2)
            last = r
        return False, (last.get("rows") or []) if last else [], round(_time.time() - _t0, 2)

    _secs = []
    if total == 1 or workers <= 1:
        for where in slices:
            ok, rows, secs = _one(where)
            _secs.append(secs)
            done += 1
            if ok:
                ok_slices += 1
                got.extend(rows)
            else:
                failed += 1
            if progress:
                progress(done, total, len(got))
    else:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(workers, total)) as ex:
            for ok, rows, secs in ex.map(_one, slices):
                _secs.append(secs)
                done += 1
                if ok:
                    ok_slices += 1
                    got.extend(rows)
                else:
                    failed += 1
                if progress:
                    progress(done, total, len(got))

    # 兜底过滤：strip 后已在本地的行丢弃（ERP 侧脏码带空白导致名单匹配不上）
    if known:
        before = len(got)
        got = [r for r in got
               if str(r.get("fgoodscode") or r.get("fGoodsCode") or "").strip() not in known]
        dropped = before - len(got)
    else:
        dropped = 0

    label = GOODS_TYPE_LABEL.get(tf, tf) if tf else ""
    msg = ("✅ 增量拉取%s：%d/%d 片成功，取回 %d 行新货品"
           % (("（类型 %s %s）" % (tf, label)) if tf else "",
              ok_slices, total, len(got)))
    if dropped:
        msg += "（过滤 %d 行本地已有的空白脏码）" % dropped
    if failed:
        msg += "（%d 片失败）" % failed
    # ★ 2026-11-24：把单片耗时带出来 —— 下次「超时」能一眼看出是 ERP 单次查询慢，
    #   还是本地落库/抢锁慢，不用再猜。
    avg = round(sum(_secs) / len(_secs), 2) if _secs else 0
    slow = max(_secs) if _secs else 0
    msg += "（单片平均 %.2fs，最慢 %.2fs）" % (avg, slow)
    return {"ok": failed == 0, "rows": got, "count": len(got),
            "message": msg, "slices": total, "slices_ok": ok_slices,
            "dropped_known": dropped, "type": tf,
            "slice_avg_sec": avg, "slice_slowest_sec": slow}


# ---------------------------------------------------------------- 字段归一化
def _norm_row(raw):
    """ERP 原始行 → 本地表字段（ERP 返回字段名全小写）。"""
    if not isinstance(raw, dict):
        return None
    r = raw
    code = str(r.get("fgoodscode") or r.get("fGoodsCode") or "").strip()
    if not code:
        return None                                      # 没料号直接丢
    def _num(v):
        """ERP 数值列：'null'/'NULL' 字面量当空（★2026-11-11 收口到 to_number）。"""
        return to_number(v)
    def _int(v):
        try:
            if v in (None, "", "null", "NULL"):
                return None
            return int(float(v))
        except Exception:                               # noqa: BLE001
            return None
    return {
        "fGoodsCode": code,
        "fGoodsID": _int(r.get("fgoodsid") or r.get("fGoodsID")),
        "fGoodsName": str(r.get("fgoodsname") or r.get("fGoodsName") or "").strip() or None,
        "fGoodsType": str(r.get("fgoodstype") or r.get("fGoodsType") or "").strip() or None,
        "fnh": _num(r.get("fnh")),
        "fnl": _num(r.get("fnl")),
        "fnw": _num(r.get("fnw")),
        "fQuickQuery": str(r.get("fquickquery") or r.get("fQuickQuery") or "").strip() or None,
        "fSizeDesc": str(r.get("fsizedesc") or r.get("fSizeDesc") or "").strip() or None,
        "fStdUnit": str(r.get("fstdunit") or r.get("fStdUnit") or "").strip() or None,
        # ★ 2026-11-25 颜色：代号 + 名称一起落库（ERP 颜色接口 COP011_FrmClr）
        "fClrCode": str(r.get("fclrcode") or r.get("fClrCode") or "").strip() or None,
        "fClrName": str(r.get("fclrname") or r.get("fClrName") or "").strip() or None,
        # ★ 2026-11-26 是否类货品：0 非类货品 / 1 类货品（ERP 原值照存，不猜）
        "fIfCategory": str(r.get("fifcategory") or r.get("fIfCategory") or "").strip() or None,
        # ★ 2026-11-27：建立/修改日期原样带上（增量同步的时间窗过滤靠它们）
        "fCDate": _parse_dt(r.get("fcdate") or r.get("fCDate")),
        "fModiDate": _parse_dt(r.get("fmodidate") or r.get("fModiDate")),
    }


# ---------------------------------------------------------------- 落库
_INS_SQL = """INSERT INTO {t}
      (fGoodsCode, fGoodsID, fGoodsName, fGoodsType,
       fnh, fnl, fnw, fQuickQuery, fSizeDesc, fStdUnit,
       fClrCode, fClrName, fIfCategory, fActive, synced_at)
    SELECT :code, :fGoodsID, :fGoodsName, :fGoodsType,
           :fnh, :fnl, :fnw, :fQuickQuery, :fSizeDesc, :fStdUnit,
           :fClrCode, :fClrName, :fIfCategory, 1, :synced_at
    WHERE NOT EXISTS (SELECT 1 FROM {t} WHERE fGoodsCode = :code)"""

_MERGE_SQL = """MERGE {t} AS T
    USING (SELECT :code AS fGoodsCode) AS S
      ON T.fGoodsCode = S.fGoodsCode
    WHEN MATCHED THEN UPDATE SET
        fGoodsID = :fGoodsID, fGoodsName = :fGoodsName, fGoodsType = :fGoodsType,
        fnh = :fnh, fnl = :fnl, fnw = :fnw, fQuickQuery = :fQuickQuery,
        fSizeDesc = :fSizeDesc, fStdUnit = :fStdUnit,
        fClrCode = :fClrCode, fClrName = :fClrName, fIfCategory = :fIfCategory,
        fActive = 1, synced_at = :synced_at
    WHEN NOT MATCHED BY TARGET THEN INSERT
      (fGoodsCode, fGoodsID, fGoodsName, fGoodsType,
       fnh, fnl, fnw, fQuickQuery, fSizeDesc, fStdUnit,
       fClrCode, fClrName, fIfCategory, fActive, synced_at)
    VALUES (:code, :fGoodsID, :fGoodsName, :fGoodsType,
            :fnh, :fnl, :fnw, :fQuickQuery, :fSizeDesc, :fStdUnit,
            :fClrCode, :fClrName, :fIfCategory, 1, :synced_at)
    OUTPUT $action;"""


def _upsert_material_master(c, r, now):
    """材料（fGoodsType=2）→ 物料库两处落点（★2026-11-23 分流）。

    ① material_master：尺寸/价格主数据（BOM 材料行净尺寸来源），只补空值；
    ② app_material  ：用户界面「物料库」页的数据源，只补缺、不覆盖人工数据。

    ★ 2026-11-23 性能修复：旧 `MERGE ... ON (material_code=:code OR match_key=:code)`
    对 12.3 万行物料库只能全表扫（单行 2600+ 逻辑读），且整轮同步一个事务不提交，
    行锁不断累积 → BOM 树 / 订单 BOM 预览读物料库时被 LCK_M_S 卡住数十秒到十几分钟。
    现拆成两条单列 UPDATE（material_code 有 ix_mm_material_code，match_key 是主键），
    走索引 seek，不再做 OR 全扫；插入仍保留唯一键兜底。

    返回 'INSERT' / 'UPDATE' / ''（无变化）。
    """
    from sqlalchemy import text as _t
    code = r["fGoodsCode"]
    unit = (r.get("fStdUnit") or "").strip()[:16]
    _name = ((r.get("fGoodsName") or "").strip() or code)[:64]
    _spec = (r.get("fSizeDesc") or "").strip()[:64] or None
    # ② 物料库页（全名更长，单独放宽）
    try:
        c.execute(_t(_APP_MATERIAL_MERGE_SQL), {
            "code": code,
            "name": ((r.get("fGoodsName") or "").strip() or code)[:250],
            "spec": (r.get("fSizeDesc") or "").strip()[:500] or None,
            "u": (unit or "件")[:30],
            "l": r.get("fnl"), "w": r.get("fnw"), "h": r.get("fnh"),
            "clr_code": (r.get("fClrCode") or "")[:64] or None,
            "clr_name": (r.get("fClrName") or "")[:128] or None,
            "now": now,
        })
    except Exception as e:                                       # noqa: BLE001
        print("[goods-sync] app_material 落库失败 %s: %s" % (code, str(e)[:120]))
    params = {
        "code": code,
        "name": _name,
        "cat": "材料",
        "spec": _spec,
        "th": r.get("fnh"),
        "u": unit or "piece",
        "l": r.get("fnl"), "w": r.get("fnw"), "h": r.get("fnh"),
        "clr_code": (r.get("fClrCode") or "")[:64] or None,
        "clr_name": (r.get("fClrName") or "")[:128] or None,
        "now": now,
    }
    # 先按 ERP 物料编码命中（ix_mm_material_code），再按设计编码/match_key 命中（PK）。
    # 两条都只 seek 单列，避免 `OR` 把 12.3 万行全表扫进 MERGE。
    for _match in ("material_code = :code", "match_key = :code"):
        res = c.execute(_t(_MATERIAL_UPDATE_SQL.format(match=_match)), params)
        if res.rowcount:
            return "UPDATE"
    c.execute(_t(_MATERIAL_INSERT_SQL), params)
    return "INSERT"


_APP_MATERIAL_MERGE_SQL = """MERGE app_material AS T
    USING (SELECT :code AS c) AS S
      ON T.goods_code = S.c
    WHEN MATCHED THEN UPDATE SET
        goods_name = COALESCE(NULLIF(LTRIM(RTRIM(T.goods_name)), ''), :name),
        spec       = COALESCE(NULLIF(LTRIM(RTRIM(ISNULL(T.spec, ''))), ''), :spec),
        length_mm  = COALESCE(T.length_mm, :l),
        width_mm   = COALESCE(T.width_mm, :w),
        height_mm  = COALESCE(T.height_mm, :h),
        color      = COALESCE(NULLIF(LTRIM(RTRIM(ISNULL(T.color, ''))), ''), :clr_name),
        clr_code   = COALESCE(NULLIF(LTRIM(RTRIM(ISNULL(T.clr_code, ''))), ''), :clr_code),
        synced_at  = :now, updated_at = :now
    WHEN NOT MATCHED BY TARGET THEN INSERT
        (goods_code, goods_name, sort_name, price_unit, qty_unit, stock_unit,
         currency, price, source, synced_at, updated_at, spec,
         length_mm, width_mm, height_mm, color, clr_code)
    VALUES (:code, :name, NULL, :u, :u, :u, 'RMB', 0, 'erp_goods',
            :now, :now, :spec, :l, :w, :h, :clr_name, :clr_code);"""


_MATERIAL_UPDATE_SQL = """UPDATE material_master SET
        name          = COALESCE(NULLIF(LTRIM(RTRIM(name)), ''), :name),
        category      = COALESCE(NULLIF(LTRIM(RTRIM(category)), ''), :cat),
        spec_note     = COALESCE(NULLIF(LTRIM(RTRIM(spec_note)), ''), :spec),
        std_thickness = COALESCE(std_thickness, :th),
        usage_unit    = COALESCE(NULLIF(LTRIM(RTRIM(usage_unit)), ''), :u),
        purchase_unit = COALESCE(NULLIF(LTRIM(RTRIM(purchase_unit)), ''), :u),
        material_code = COALESCE(NULLIF(LTRIM(RTRIM(ISNULL(material_code, ''))), ''), :code),
        length_mm     = COALESCE(length_mm, :l),
        width_mm      = COALESCE(width_mm, :w),
        height_mm     = COALESCE(height_mm, :h),
        clr_code      = COALESCE(NULLIF(LTRIM(RTRIM(ISNULL(clr_code, ''))), ''), :clr_code),
        clr_name      = COALESCE(NULLIF(LTRIM(RTRIM(ISNULL(clr_name, ''))), ''), :clr_name),
        updated_at    = :now
    WHERE {match};"""

_MATERIAL_INSERT_SQL = """INSERT INTO material_master
        (material_code, match_key, name, category, price,
         usage_unit, purchase_unit, spec_note, std_thickness,
         length_mm, width_mm, height_mm, clr_code, clr_name, updated_at)
    VALUES (:code, :code, :name, :cat, 0, :u, :u, :spec, :th,
            :l, :w, :h, :clr_code, :clr_name, :now);"""


# ★ 2026-11-23 批量落库：材料一次一批进临时表，再用集合 UPDATE/JOIN 落库。
#   旧逐行 UPDATE 实测 20 行 material_code 命中要 2.86s（约 143ms/行），
#   34,356 条材料光 material_master 就要 80 分钟；集合更新 1000 行约 1s。
_MAT_STAGE_DDL = """CREATE TABLE #mat_stage (
        code        NVARCHAR(64)  NOT NULL PRIMARY KEY,
        name        NVARCHAR(250) NULL,
        short_name  NVARCHAR(64)  NULL,
        spec        NVARCHAR(500) NULL,
        short_spec  NVARCHAR(64)  NULL,
        unit        NVARCHAR(30)  NULL,
        th          FLOAT         NULL,
        l           FLOAT         NULL,
        w           FLOAT         NULL,
        h           FLOAT         NULL,
        clr_code    NVARCHAR(64)  NULL,
        clr_name    NVARCHAR(128) NULL
    )"""

# ★ 2026-11-27 删除两条集合 UPDATE（BY_CODE / BY_KEY）：
#   用户口径「ERP 同步只同步没有的数据」——已存在的物料行一律不覆盖。
#   旧两条 UPDATE 每轮把 3.5 万行（含 updated_at）写一遍，是 39s 同步与
#   后续物料索引重建的直接来源。

_MAT_BULK_INSERT_SQL = """INSERT INTO material_master
        (material_code, match_key, name, category, price,
         usage_unit, purchase_unit, spec_note, std_thickness,
         length_mm, width_mm, height_mm, clr_code, clr_name, updated_at)
    SELECT s.code, s.code,
           COALESCE(NULLIF(LTRIM(RTRIM(s.short_name)), ''), s.code),
           '材料', 0,
           COALESCE(NULLIF(LTRIM(RTRIM(s.unit)), ''), 'piece'),
           COALESCE(NULLIF(LTRIM(RTRIM(s.unit)), ''), 'piece'),
           s.short_spec, s.th, s.l, s.w, s.h, s.clr_code, s.clr_name, :now
      FROM #mat_stage s
     WHERE NOT EXISTS (SELECT 1 FROM material_master mm WHERE mm.material_code = s.code)
       AND NOT EXISTS (SELECT 1 FROM material_master mm WHERE mm.match_key = s.code)"""

# ★ 2026-11-27 删除 app_material 的集合 UPDATE：同样只补缺，保留人工维护字段。

_APP_BULK_INSERT_SQL = """INSERT INTO app_material
        (goods_code, goods_name, sort_name, price_unit, qty_unit, stock_unit,
         currency, price, source, synced_at, updated_at, spec,
         length_mm, width_mm, height_mm, color, clr_code)
    SELECT s.code, s.name, NULL,
           COALESCE(NULLIF(LTRIM(RTRIM(s.unit)), ''), '件'),
           COALESCE(NULLIF(LTRIM(RTRIM(s.unit)), ''), '件'),
           COALESCE(NULLIF(LTRIM(RTRIM(s.unit)), ''), '件'),
           'RMB', 0, 'erp_goods', :now, :now, s.spec,
           s.l, s.w, s.h, s.clr_name, s.clr_code
      FROM #mat_stage s
     WHERE NOT EXISTS (SELECT 1 FROM app_material am WHERE am.goods_code = s.code)"""


def _bulk_upsert_materials(c, rows, now):
    """一批材料（≤_STORE_BATCH）集合写 material_master + app_material。

    ★ 2026-11-27（用户口径「ERP 同步只同步没有的数据」）：
      本地已有的行一律不再 UPDATE。旧实现每次全量把 #mat_stage JOIN 回
      material_master 逐行 SET updated_at=:now（实测「更新 35303 条（39.09s）」，
      一行没变也写 3.5 万行），把物料库签名推高 → material_db 重载 +
      净尺寸索引失效 → 下一次打开图纸要多等 10~18s。
      现在只保留「清掉挂错分表的同码行」+「只 INSERT 本地没有的码」两步。
    返回 (新增行数, 更新行数)；更新恒为 0（只补缺）。
    """
    from sqlalchemy import text as _t

    seen = {}
    for r in rows:
        code = str(r.get("fGoodsCode") or "").strip()
        if code:
            seen[code] = r
    if not seen:
        return 0, 0

    params = []
    for code, r in seen.items():
        name = ((r.get("fGoodsName") or "").strip() or code)
        spec = ((r.get("fSizeDesc") or "").strip() or None)
        unit = ((r.get("fStdUnit") or "").strip()[:30] or "件")
        params.append({
            "code": code,
            "name": name[:250],
            "short_name": name[:64],
            "spec": spec[:500] if spec else None,
            "short_spec": spec[:64] if spec else None,
            "unit": unit,
            "th": r.get("fnh"), "l": r.get("fnl"),
            "w": r.get("fnw"), "h": r.get("fnh"),
            "clr_code": (r.get("fClrCode") or "")[:64] or None,
            "clr_name": (r.get("fClrName") or "")[:128] or None,
        })

    c.execute(_t("DELETE FROM #mat_stage"))
    c.execute(_t(
        "INSERT INTO #mat_stage (code,name,short_name,spec,short_spec,unit,th,l,w,h,"
        "clr_code,clr_name) "
        "VALUES (:code,:name,:short_name,:spec,:short_spec,:unit,:th,:l,:w,:h,"
        ":clr_code,:clr_name)"
    ), params)

    # 类型改判：清掉误存在产品/部件/其它分表里的同码行
    for other in _TYPE_TABLES:
        c.execute(_t("DELETE FROM " + other +
                     " WHERE fGoodsCode IN (SELECT code FROM #mat_stage)"))

    # 只补缺：本地没有的码才 INSERT（原有行不覆盖、不写 updated_at）
    ins = c.execute(_t(_MAT_BULK_INSERT_SQL), {"now": now}).rowcount or 0

    try:
        # app_material 同样只补缺，保留人工维护的字段
        c.execute(_t(_APP_BULK_INSERT_SQL), {"now": now})
    except Exception as e:                                       # noqa: BLE001
        print("[goods-sync] app_material 批量落库失败：%s" % str(e)[:120])

    return max(0, int(ins)), 0


def _store_rows(eng, rows, is_incremental, now, stats=None):
    """按货品类型把行路由到分表落库。

    ★ 材料（type=2）不落分表，直接进本地物料库 material_master；
      产品(1)/部件(3)/其它 照旧进对应分表。

    ★ 2026-11-27（用户口径「ERP 同步只同步没有的数据」）：
      两个入口都改为「只补缺」——本地已有的 fGoodsCode 一律不覆盖，
      只把本地没有的行 INSERT 进来。`is_incremental` 保留为兼容参数。
      stats（可选 dict）回填 `material_inserted`，供调用方判断是否需要失效物料索引。
    返回 (inserted, updated, by_type)
    """
    from sqlalchemy import text as _t
    inserted = updated = 0
    mat_inserted = 0
    by_type = {}
    if not rows:
        if stats is not None:
            stats["material_inserted"] = 0
        return inserted, updated, by_type

    with eng.connect() as c:
        tx = c.begin()
        material_rows = []
        stage_ready = False

        def _flush_materials():
            """一批材料进临时表后集合落库，锁窗口从 130ms/行 降到约 1s/500 行。"""
            nonlocal inserted, updated, stage_ready, mat_inserted
            if not material_rows:
                return
            if not stage_ready:
                # ★ 2026-11-27（用户实报「我同步产品数据咋又报错了」）：
                #   `#mat_stage` 是**会话级**临时表，而 SQLAlchemy 连接池会把同一个
                #   物理连接借给下一轮同步 —— 上一轮的表还挂在这个 session 上，
                #   再 `CREATE TABLE #mat_stage` 就撞 2714「对象已存在」，
                #   整个 sync_goods 直接 500。建表前先幂等 drop，避免脏连接状态。
                c.execute(_t("IF OBJECT_ID('tempdb..#mat_stage') IS NOT NULL "
                             "DROP TABLE #mat_stage"))
                c.execute(_t(_MAT_STAGE_DDL))
                stage_ready = True
            try:
                _ins, _upd = _bulk_upsert_materials(c, material_rows, now)
                inserted += _ins
                updated += _upd
                mat_inserted += _ins
            except Exception as e:          # noqa: BLE001
                by_type["material_master_err"] = (
                    by_type.get("material_master_err", 0) + len(material_rows)
                )
                print("[goods-sync] 材料批量入库失败 %d 行：%s"
                      % (len(material_rows), str(e)[:120]))
            material_rows.clear()

        def _flush(_i):
            """每 _STORE_BATCH 行提交一次：材料库行锁不累积，BOM 读请求可穿插执行。"""
            nonlocal tx
            if _i % _STORE_BATCH == 0:
                _flush_materials()
                tx.commit()
                tx = c.begin()

        for _i, r in enumerate(rows, 1):
            t = norm_type(r.get("fGoodsType"))
            r = dict(r, fGoodsType=t or None)
            if t == "2":                       # 材料 → 物料库，不进货品资料
                by_type[MATERIAL_TABLE] = by_type.get(MATERIAL_TABLE, 0) + 1
                material_rows.append(r)
                _flush(_i)
                continue
            tbl = table_of(t)
            by_type[tbl] = by_type.get(tbl, 0) + 1
            params = {
                "code": r["fGoodsCode"],
                "fGoodsID": r["fGoodsID"],
                "fGoodsName": r["fGoodsName"],
                "fGoodsType": r["fGoodsType"],
                "fnh": r["fnh"], "fnl": r["fnl"], "fnw": r["fnw"],
                "fQuickQuery": r["fQuickQuery"],
                "fSizeDesc": r["fSizeDesc"],
                "fStdUnit": r["fStdUnit"],
                "fClrCode": r.get("fClrCode"),
                "fClrName": r.get("fClrName"),
                "fIfCategory": r.get("fIfCategory"),
                "synced_at": now,
            }
            # ★ 2026-11-27：两条入口都只补缺 —— 先清掉挂错分表的同码行，
            #   再 INSERT 本地没有的码；已存在的行不 UPDATE、不动 synced_at。
            for other in _TYPE_TABLES:
                if other != tbl:
                    c.execute(_t("DELETE FROM " + other + " WHERE fGoodsCode=:code"),
                              {"code": r["fGoodsCode"]})
            res = c.execute(_t(_INS_SQL.format(t=tbl)), params)
            if res.rowcount > 0:
                inserted += 1
            _flush(_i)
        _flush_materials()
        tx.commit()
    if stats is not None:
        stats["material_inserted"] = mat_inserted
    return inserted, updated, by_type


_SYNC_LOCK = _threading.Lock()


def _serialized_sync(fn):
    """同一进程内商品/材料同步串行：自动拉取和手工同步撞车会互相死锁。"""
    def wrapper(*args, **kwargs):
        if not _SYNC_LOCK.acquire(timeout=120):
            return {"ok": False, "msg": "⏳ 已有 ERP 同步任务在运行，请稍后再试",
                    "pulled": 0, "inserted": 0, "updated": 0,
                    "types": [], "by_table": {}, "schema": []}
        try:
            return fn(*args, **kwargs)
        finally:
            _SYNC_LOCK.release()
    wrapper.__name__ = getattr(fn, "__name__", "sync")
    wrapper.__doc__ = getattr(fn, "__doc__", None)
    return wrapper


@_serialized_sync
def sync(where=None, incremental=True, types=None, chunk_keys=_CHUNK_KEYS,
         progress=None, full=False, window_minutes=_WINDOW_MINUTES):
    """拉 + 落库 + 返回统计。

    ★ 2026-11-16（用户口径「拉 1/2/3，按不同类型入库，可以分表」）：
        默认按 types=DEFAULT_TYPES('1','2','3') 分成三轮增量：
        fOthWhere 每片带 `fGoodsType='N'`，本地排除名单从**该类型分表**读，
        落库按返回值再路由一次（类型变更也不会写错表）。
    types: '1' / ['1','3'] / 'all'(1~9) / None(默认 1,2,3)
    where: 显式 SQL 片段（手工兜底）。给了就忽略 types，按该条件拉。
    full:  True = 全量（拉回来的行全落库，只补缺）。**只允许本机手工触发**；
           False（默认）= 增量：只处理 window_minutes 分钟内新建/修改过的货品。
    ★ 2026-11-27：所有入口都「只同步没有的数据」——已有行不 UPDATE、不覆盖。
    ★ 2026-11-27（用户口径「五分钟前新增或修改的才同步，这样同步数据就少了」）：
       增量按 fCDate/fModiDate 过滤（ERP 端 fOthWhere 不支持这两个列名，
       只能在拉到本地后裁），窗口默认 5 分钟；全量只在手工触发时跑。
    """
    from common import db_common as _D

    eng = _D.engine()
    schema = _ensure_tables(eng)

    # 快速连通性探测：ERP 不可达时数秒内失败，避免几十片各自等满超时（会挂数十分钟）。
    from common import sfapi_client as _sf
    _sf.ensure_reachable()

    # ★ HTTP 层探针：TCP 通但 sfapi 拒连（实测 ConnectionResetError 10054）时，
    #   ensure_reachable 不会报错，若直接进分片会跑满 82 片 × 重试。用一次最小查询探到底。
    # ★ 2026-11-27（用户改了 ERP 取产品接口后实测）：GoodsMst_Fg 的 fOthWhere 不支持
    #   带字段名的条件（fGoodsID / fGoodsType 在多表 JOIN 里列名歧义，ERP 报「列名不明确」），
    #   所以探针与数据拉取都改用 1=1 全量（实测 41263 条 ~2s，比 32 片增量还快）。
    if not where:
        probe = pull_from_erp(where="1=1", fields="fGoodsCode")
        if not probe.get("ok"):
            return {"ok": False,
                    "msg": "❌ ERP 接口不可用，未开始分片：%s" % str(probe.get("message"))[:200],
                    "pulled": 0, "inserted": 0, "updated": 0,
                    "types": resolve_types(types), "by_table": {}, "schema": schema}

    now = _dt.datetime.now()
    pulled = inserted = updated = 0
    by_type, msgs, failed_types = {}, [], []
    _stats = {}                     # _store_rows 回填：新插入的物料行数

    # 增量窗口：只有「非全量、且没有手工 where」时才按时间裁
    _win_start = None
    if not where and not full:
        _win_start = _window_start(window_minutes)
    _kept = 0                       # 通过时间窗的行数（用于回报口径）

    if where:
        # 手工兜底：按显式条件拉；同样只补缺，不覆盖本地已有行
        pull = pull_from_erp(where=str(where), fields=_SYNC_FIELDS)
        if not pull.get("ok") and not pull.get("rows"):
            return {"ok": False, "msg": pull.get("message") or "拉 ERP 失败",
                    "pulled": 0, "inserted": 0, "updated": 0,
                    "types": [], "by_table": {}, "schema": schema}
        rows = [r for r in (_norm_row(x) for x in (pull.get("rows") or [])) if r]
        ins, upd, bt = _store_rows(eng, rows, False, now, _stats)
        inserted, updated, pulled = ins, upd, len(rows)
        for k, v in bt.items():
            by_type[k] = by_type.get(k, 0) + v
        msgs.append(pull.get("message") or "")
    else:
        # ★ 2026-11-27：全量一次拉（1=1），本地按 fGoodsType 过滤后分表落库。
        #   不再逐类型分片（fGoodsType='N' 的 fOthWhere 会被 ERP 以「列名不明确」拒绝）。
        # ★ 2026-12-03（用户口径「产品拉产品、部件拉部件、材料拉材料，不要用 IN 一起做」）：
        #   逐类型各发一次请求，where 精确到 fGoodsType='N'，三类不再混在一次 IN 里。
        #   实测单类型 18 行 0.10s、材料 34360 行、部件 950 行 —— 分开拉各自落各的表，
        #   慢的那一类不会拖住另外两类，也不会把 3.4 万材料行塞进同一次响应。
        want = [str(t) for t in resolve_types(types)]
        for _t in want:
            _w = "fGoodsType='%s'" % _t
            if _win_start is not None:
                _w += " AND fModiDate>='%s'" % _win_start.strftime("%Y-%m-%d %H:%M:%S")
            msgs.append("[%s] 下推条件：%s" % (_t, _w))
            pull = pull_from_erp(where=_w, fields=_SYNC_FIELDS)
            if not pull.get("ok") and not pull.get("rows"):
                failed_types.append(_t)
                msgs.append(pull.get("message") or "拉 ERP 失败")
                continue
            normed = [r for r in (_norm_row(x) for x in (pull.get("rows") or [])) if r]
            if _win_start is not None:
                _raw_n = len(normed)
                normed = [r for r in normed if _in_window(r, _win_start)]
                _kept += len(normed)
                msgs.append("[%s] 时间窗 %s 起：ERP %d 行 → 命中 %d 行"
                            % (_t, _win_start.strftime("%Y-%m-%d %H:%M:%S"), _raw_n, len(normed)))
            rows = [r for r in normed
                    if str(r.get("fGoodsType") or "").strip() == _t]
            pulled += len(rows)
            if rows:
                ins, upd, bt = _store_rows(eng, rows, True, now, _stats)
                inserted += ins
                updated += upd
                for k, v in bt.items():
                    by_type[k] = by_type.get(k, 0) + v
            msgs.append(pull.get("message") or "")

    label = "、".join("%s %s" % (t, GOODS_TYPE_LABEL.get(t, "")) for t in
                     ([] if where else resolve_types(types)))
    msg = "✅ 同步完成%s：拉 %d 行 → 新增 %d 条（分表 %s）" % (
        ("（" + label + "）") if label else "", pulled, inserted,
        "、".join("%s=%d" % (k.replace("erp_goods_", ""), v) for k, v in by_type.items()) or "-")
    _skipped = max(0, int(pulled) - int(inserted))
    if updated:
        msg += "，更新 %d 条" % updated
    if _skipped:
        msg += "，已存在跳过 %d 条（只补缺）" % _skipped
    if _win_start is not None:
        msg += "，时间窗 %d 分钟内命中 %d 行" % (int(window_minutes), _kept)
    if full:
        msg += "（全量模式）"
    if failed_types:
        msg += "；⚠ 失败类型：%s" % "、".join(failed_types)
    # ★ 2026-12-01：ERP 返回列不带 fIfCategory（字段白名单固定），上面 _norm_row 只能得到空；
    #   每次同步产品后按 fOthWhere 过滤回填 1/0，避免刚拉下来的产品又显示「未标注」。
    if not where and "1" in set(resolve_types(types)):
        try:
            _bf = backfill_fif_category(types=("1",))
            msg += "；类货品标记已对齐（更新 %d 行）" % int(_bf.get("updated") or 0)
            if _bf.get("details"):
                msgs.append("类货品标记：" + "；".join(str(x) for x in _bf["details"][:3]))
        except Exception as _e:                                    # noqa: BLE001
            msgs.append("类货品标记回填失败：%s: %s" % (type(_e).__name__, str(_e)[:120]))
    if _win_start is not None:
        # 只有成功拉到数据才记窗口；失败/异常时不更新，避免下次误以为已覆盖
        if not failed_types:
            _save_window_state(_win_start, pulled, _kept)
    if _stats.get("material_inserted"):
        # ★ 2026-11-27：只有真的插入了新物料才作废索引/单例。
        #   旧口径「本批含材料就作废」会让 0 新增的全量同步也触发
        #   material_db 重载 + 净尺寸索引重建（下一次开图纸多等 10~18s）。
        try:
            from backend.bom_master_data import reset_material_db as _reset_mdb
            _reset_mdb()
        except Exception:                                        # noqa: BLE001
            pass
        try:
            from common import net_dims as _nd
            _nd.invalidate_material_lib_index()
            _nd.invalidate_erp_index()
        except Exception:                                        # noqa: BLE001
            pass
    return {
        "ok": not failed_types,
        "msg": msg, "pulled": pulled, "inserted": inserted, "updated": updated,
        "types": [] if where else resolve_types(types),
        "by_table": by_type,
        "schema": schema,
        "full": bool(full),
        "window_start": (_win_start.strftime("%Y-%m-%d %H:%M:%S") if _win_start else ""),
        "window_kept": _kept,
        "details": [m for m in msgs if m],
    }


def backfill_fif_category(types=("1", "3"), chunk=800, limit=None, full_fallback=True):
    """回填存量行的 fIfCategory（是否类货品 0/1）。

    ★ 2026-12-01 用户实报「同步产品资料的 fIfCategory 是字符串 1，是类货品，现在没拉取成功」：
      ERP 的 WindowsOpenGoods 返回列是固定白名单，**fReturnFields 里写 fIfCategory 也不返回**
      （实测只回 fGoodsID/fGoodsCode 等），但 fOthWhere 能用 fIfCategory 过滤。
      所以改成两次过滤查询：`fGoodsType='N' AND fIfCategory='1'` / `='0'` 各取一次编码，
      再按编码批量 UPDATE 本地表 —— 不再逐码反查、也不依赖返回列。

    types: 要回填的类型（默认产品 1 / 部件 3）；'all' → 1~9
    chunk: 每条 UPDATE IN 多少个码（本地 SQL Server，800 稳定）
    limit: 调试用，每个类型最多处理多少行（None = 全量）
    返回 {ok, total, updated, missing, failed, msg, details}
    """
    from sqlalchemy import text as _t
    from common import db_common as _D

    eng = _D.engine()
    _ensure_tables(eng)

    total = updated = missing = failed = 0
    details = []
    step = max(1, int(chunk or 800))
    for ty in resolve_types(types):
        tbl = table_of(ty)
        nt = norm_type(ty)
        try:
            with eng.connect() as c:
                local = [str(r[0]).strip() for r in c.execute(_t(
                    "SELECT fGoodsCode FROM %s" % tbl)).fetchall() if r[0]]
        except Exception as e:                                    # noqa: BLE001
            failed += 1
            details.append("%s 读本地失败：%s: %s" % (tbl, type(e).__name__, str(e)[:100]))
            continue
        if limit:
            local = local[:max(1, int(limit))]
        total += len(local)

        # 分别取「是类货品」「非类货品」的编码；两个集合都拿不到时不动本地值。
        by_val, got_any = {}, False
        for val in ("1", "0"):
            w = "fGoodsType='%s' AND fIfCategory='%s'" % (nt, val)
            res = pull_from_erp(where=w, fields="fGoodsCode")
            if not res.get("ok"):
                failed += 1
                details.append("%s fIfCategory=%s 查询失败：%s"
                               % (tbl, val, str(res.get("message"))[:120]))
                by_val[val] = set()
                continue
            got_any = True
            by_val[val] = {
                str(r.get("fGoodsCode") or r.get("fgoodscode") or "").strip()
                for r in (res.get("rows") or [])
            }
            by_val[val].discard("")
        if not got_any:
            continue

        for val in ("1", "0"):
            target = [x for x in local if x in by_val[val]]
            for i in range(0, len(target), step):
                part = target[i:i + step]
                inlist = ",".join("'" + str(x).replace("'", "''") + "'" for x in part)
                try:
                    with eng.begin() as c:
                        rc = c.execute(_t(
                            "UPDATE %s SET fIfCategory=:v WHERE fGoodsCode IN (%s) "
                            "AND (fIfCategory IS NULL OR fIfCategory<>:v)" % (tbl, inlist)),
                            {"v": val}).rowcount
                    updated += max(0, int(rc or 0))
                except Exception as e:                            # noqa: BLE001
                    failed += 1
                    details.append("%s 回写失败：%s: %s" % (tbl, type(e).__name__, str(e)[:100]))
        missing += sum(1 for x in local
                       if x not in by_val.get("1", set()) and x not in by_val.get("0", set()))

    msg = "✅ 是否类货品回填：扫描 %d 行 → 更新 %d 行" % (total, updated)
    if missing:
        msg += "，ERP 没有 0/1 标记 %d 行（保持原值）" % missing
    if failed:
        msg += "，%d 次查询/回写失败" % failed
    return {"ok": failed == 0, "total": total, "updated": updated,
            "missing": missing, "failed": failed, "msg": msg, "details": details}


def _backfill_fif_category_full(types=("1", "3")):
    """全量兜底：1=1 拉 fGoodsCode+fIfCategory，本地按码匹配回写（ERP 查不到的保持原值）。"""
    from sqlalchemy import text as _t
    from common import db_common as _D

    eng = _D.engine()
    _ensure_tables(eng)

    res = pull_from_erp(where="1=1", fields="fGoodsCode,fIfCategory")
    if not res.get("ok"):
        return {"ok": False, "total": 0, "updated": 0, "missing": 0, "failed": 1,
                "msg": "全量拉取失败：%s" % str(res.get("message"))[:180]}
    got = {}
    for r in res.get("rows") or []:
        code = str(r.get("fGoodsCode") or r.get("fgoodscode") or "").strip()
        if not code:
            continue
        v = r.get("fIfCategory") if "fIfCategory" in r else r.get("fifcategory")
        got[code] = "" if v is None else str(v).strip()

    total = updated = missing = 0
    details = []
    for ty in resolve_types(types):
        tbl = table_of(ty)
        try:
            with eng.connect() as c:
                rows = c.execute(_t(
                    "SELECT fGoodsCode, fIfCategory FROM %s" % tbl)).fetchall()
        except Exception as e:                                    # noqa: BLE001
            details.append("%s 读本地失败：%s: %s" % (tbl, type(e).__name__, str(e)[:80]))
            continue
        total += len(rows)
        payload = []
        for code, old in rows:
            code = str(code or "").strip()
            if not code:
                continue
            if code not in got:
                missing += 1
                continue
            new = got[code]
            if ("" if old is None else str(old).strip()) == new:
                continue
            payload.append({"v": new, "c": code})
        if payload:
            try:
                with eng.begin() as c:
                    c.execute(_t("UPDATE %s SET fIfCategory=:v WHERE fGoodsCode=:c" % tbl),
                              payload)
                updated += len(payload)
            except Exception as e:                                # noqa: BLE001
                details.append("%s 写本地失败：%s: %s" % (tbl, type(e).__name__, str(e)[:80]))
    msg = "✅ 全量兜底回填：ERP 返回 %d 条 → 本地扫描 %d 行 → 更新 %d 行" % (
        len(got), total, updated)
    if missing:
        msg += "，ERP 查不到 %d 行（保持原值）" % missing
    return {"ok": True, "total": total, "updated": updated, "missing": missing,
            "failed": 0, "msg": msg, "details": details, "erp_rows": len(got)}


def migrate_materials_to_library(clear_source=True, batch_note=""):
    """把 erp_goods_material 的存量材料一次性并入本地物料库（★2026-11-23 口径切换）。

    映射口径：
        material_code / match_key ← fGoodsCode（图纸码为空时以货品码兜底，之后可人工改）
        name                      ← fGoodsName
        length_mm/width_mm/height_mm ← fnl/fnw/fnh（net_dims.material_lib_index 直接可用）
        usage_unit/purchase_unit  ← fStdUnit，spec_note ← fSizeDesc，std_thickness ← fnh
        price 缺省 0、密度/供应商不动 —— 只补空值，不覆盖人工维护的数据。

    clear_source=True 时迁移完清空 erp_goods_material（货品资料从此只剩产品/部件）。
    返回 {ok, inserted, linked, dims_filled, cleared, total_lib, msg}
    """
    from sqlalchemy import text as _t
    from common import db_common as _D
    eng = _D.engine()
    _ensure_tables(eng)
    now = _dt.datetime.now()
    ins = linked = dims = cleared = pushed = 0
    total_app = 0
    with eng.begin() as c:
        c.execute(_t("IF OBJECT_ID('tempdb..#mm_keys') IS NOT NULL DROP TABLE #mm_keys"))
        # 显式定宽：match_key 里存在超长脏值（如多条编码被空格拼接），继承列宽会截断报错
        c.execute(_t("CREATE TABLE #mm_keys (k NVARCHAR(512) NOT NULL)"))
        c.execute(_t("INSERT INTO #mm_keys (k) SELECT LTRIM(RTRIM(material_code)) FROM material_master "
                     "WHERE ISNULL(material_code,'')<>''"))
        c.execute(_t("INSERT INTO #mm_keys (k) SELECT LTRIM(RTRIM(match_key)) FROM material_master "
                     "WHERE ISNULL(match_key,'')<>''"))
        r = c.execute(_t(_MIGRATE_MATERIALS_INS), {"now": now})
        ins = int(r.rowcount or 0)
        r = c.execute(_t(_MIGRATE_MATERIALS_LINK), {"now": now})
        linked = int(r.rowcount or 0)
        r = c.execute(_t(_MIGRATE_MATERIALS_DIMS), {"now": now})
        dims = int(r.rowcount or 0)
        total_lib = int(c.execute(_t("SELECT COUNT(*) FROM material_master")).scalar() or 0)
        # ② 同步补进「物料库」页的数据源 app_material（只补缺）
        r = c.execute(_t(_MIGRATE_APP_MATERIAL_INS), {"now": now})
        pushed = int(r.rowcount or 0)
        total_app = int(c.execute(_t("SELECT COUNT(*) FROM app_material")).scalar() or 0)
        if clear_source:
            r = c.execute(_t("DELETE FROM erp_goods_material"))
            cleared = int(r.rowcount or 0)
    # 索引缓存作废：下次解析重新建物料库索引
    try:
        from common import net_dims as _nd
        _nd.invalidate_material_lib_index()
        _nd.invalidate_erp_index()
    except Exception:                                            # noqa: BLE001
        pass
    msg = ("✅ 材料并入物料库：物料库主数据新增 %d 条，补货品码 %d 条，补尺寸 %d 条；"
           "「物料库」页补 %d 条（共 %d 条）；清空货品资料材料表 %d 条；物料库主数据共 %d 条"
           % (ins, linked, dims, pushed, total_app, cleared, total_lib))
    return {"ok": True, "inserted": ins, "linked": linked, "dims_filled": dims,
            "app_pushed": pushed, "total_app": total_app,
            "cleared": cleared, "total_lib": total_lib, "msg": msg}


_MIGRATE_APP_MATERIAL_INS = """
INSERT INTO app_material
    (goods_code, goods_name, sort_name, price_unit, qty_unit, stock_unit, currency,
     price, source, synced_at, updated_at, spec, length_mm, width_mm, height_mm)
SELECT m.material_code, LEFT(m.name, 250), NULL,
       LEFT(ISNULL(NULLIF(m.usage_unit, ''), '件'), 30),
       LEFT(ISNULL(NULLIF(m.usage_unit, ''), '件'), 30),
       LEFT(ISNULL(NULLIF(m.purchase_unit, ''), '件'), 30),
       'RMB', 0, 'erp_goods', :now, :now,
       LEFT(m.spec_note, 500), m.length_mm, m.width_mm, m.height_mm
FROM material_master m
WHERE m.material_code = m.match_key
  AND ISNULL(m.material_code, '') <> ''
  AND NOT EXISTS (SELECT 1 FROM app_material a WHERE a.goods_code = m.material_code)"""


_MIGRATE_MATERIALS_INS = """
INSERT INTO material_master
    (material_code, match_key, name, category, price, usage_unit, purchase_unit,
     spec_note, std_thickness, length_mm, width_mm, height_mm, updated_at)
SELECT m.fGoodsCode, m.fGoodsCode,
       LEFT(ISNULL(NULLIF(LTRIM(RTRIM(m.fGoodsName)), ''), m.fGoodsCode), 64),
       '材料', 0,
       LEFT(ISNULL(NULLIF(LTRIM(RTRIM(m.fStdUnit)), ''), 'piece'), 16),
       LEFT(ISNULL(NULLIF(LTRIM(RTRIM(m.fStdUnit)), ''), 'piece'), 16),
       LEFT(NULLIF(LTRIM(RTRIM(m.fSizeDesc)), ''), 64), m.fnh,
       m.fnl, m.fnw, m.fnh, :now
FROM erp_goods_material m
WHERE m.fGoodsCode NOT IN (SELECT k FROM #mm_keys)"""

_MIGRATE_MATERIALS_LINK = """
UPDATE t SET material_code = m.fGoodsCode, updated_at = :now
FROM material_master t
JOIN erp_goods_material m ON t.match_key = m.fGoodsCode
WHERE ISNULL(t.material_code, '') = ''"""

_MIGRATE_MATERIALS_DIMS = """
UPDATE t SET length_mm = m.fnl, width_mm = m.fnw, height_mm = m.fnh, updated_at = :now
FROM material_master t
JOIN erp_goods_material m ON (t.material_code = m.fGoodsCode OR t.match_key = m.fGoodsCode)
WHERE ISNULL(t.length_mm, 0) = 0 AND ISNULL(t.width_mm, 0) = 0 AND ISNULL(t.height_mm, 0) = 0
  AND ISNULL(m.fnl, 0) > 0"""


def list_local(active_only=True, limit=5000, offset=0, keyword=None, goods_type=None):
    """读本地货品（基础数据页展示用）。

    ★ 2026-11-23：货品资料只含产品(1)/部件(3)。材料(2) 已并入物料库
      material_master，这里传 '2' 直接返回空（不再展示 12 万条材料）。

    goods_type 给了 → 直接查对应分表（不穿视图，无 UNION 开销）；
    没给 → 查兼容视图 erp_goods_info（四表 UNION ALL）。
    字母类型传入会先归一（'C'→'2'）。
    """
    from sqlalchemy import text as _t
    from common import db_common as _D

    gt = norm_type(goods_type) if goods_type not in (None, "", "all") else ""
    if gt == "2":
        return {"rows": [], "total": 0,
                "hint": "材料已并入本地物料库，不在此列表展示"}
    eng = _D.engine()
    _ensure_tables(eng)

    src = VIEW_NAME if not gt else table_of(gt)
    sql = ["SELECT fGoodsCode,fGoodsID,fGoodsName,fGoodsType,",
           "fnh,fnl,fnw,fQuickQuery,fSizeDesc,fStdUnit,fClrCode,fClrName,"
           "fIfCategory,fActive,synced_at",
           "FROM " + src + " WHERE 1=1"]
    params = {}
    if gt and src == _OTHER_TABLE:
        # other 表混装 4~9 与遗留字母，必须再按类型过滤
        sql.append("AND fGoodsType=:t")
        params["t"] = gt
    if active_only:
        sql.append("AND fActive=1")
    if keyword:
        sql.append("AND (fGoodsCode LIKE :k OR fGoodsName LIKE :k OR fQuickQuery LIKE :k)")
        params["k"] = "%%%s%%" % keyword
    sql.append("ORDER BY fGoodsCode")
    sql.append("OFFSET :off ROWS FETCH NEXT :lim ROWS ONLY")
    params["off"] = max(0, int(offset or 0))
    params["lim"] = max(1, min(int(limit or 5000), 20000))

    with eng.connect() as c:
        rows = [dict(r._mapping) for r in c.execute(_t(" ".join(sql)), params)]
        # 总数
        cnt_sql = ["SELECT COUNT(*) FROM " + src + " WHERE 1=1"]
        cnt_params = {}
        if gt and src == _OTHER_TABLE:
            cnt_sql.append("AND fGoodsType=:t")
            cnt_params["t"] = gt
        if active_only:
            cnt_sql.append("AND fActive=1")
        if keyword:
            cnt_sql.append("AND (fGoodsCode LIKE :k OR fGoodsName LIKE :k OR fQuickQuery LIKE :k)")
            cnt_params["k"] = params.get("k")
        total = c.execute(_t(" ".join(cnt_sql)), cnt_params).scalar()
    return {"rows": rows, "total": int(total or 0)}


def last_synced():
    """最近一次同步时间（给前端状态栏用）。"""
    from sqlalchemy import text as _t
    from common import db_common as _D
    eng = _D.engine()
    try:
        with eng.connect() as c:
            r = c.execute(_t(
                "SELECT MAX(synced_at) FROM erp_goods_info"
            )).scalar()
            return str(r) if r else ""
    except Exception:                                                # noqa: BLE001
        return ""
