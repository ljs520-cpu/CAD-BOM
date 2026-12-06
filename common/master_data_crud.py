# -*- coding: utf-8 -*-
"""
master_data_crud（只做 查 / 增 / 改 / 删，不含任何建表代码）
========================================================
职责边界（刻意做窄，避免和别的脚本职责重叠）：
  · 本文件**只有** CRUD（SELECT / INSERT / UPDATE / DELETE），
    —— 建表/灌数请跑 `common/db_seed.py`（那是唯一带 CREATE TABLE 的脚本）；
    —— 计价逻辑在 `backend/engine_bom.py`；界面在 `防呆检查.py`。
  · 覆盖全部 11 张表：
      material_master / unit_conversion / routing_master / routing_detail
      material_density / material_waste_rate / unit_alias / drawing_master
      cad_parse_result / cad_parse_parts / app_user
    ★ 2026-10-21：fastener_keyword / material_alias / process_alias 三表已删除 ——
      紧固件关键词与材质别名由物料库承载，工序别名由 routing_detail 标准工序名承载。
  · 连接与其它 py 完全一致（本机 SQL Server 本机登录），见下方 CONN_TRUSTED。

用法（供 UI / 脚本调用）：
    import common.master_data_crud as crud
    rows = crud.read_table("material_master")
    crud.insert_row("unit_alias", {"alias": "方", "unit": "piece", "note": ""})
    crud.update_row("unit_alias", {"alias": "方"}, {"unit": "piece"})
    crud.delete_row("unit_alias", {"alias": "方"})
    crud.replace_rows("unit_conversion", rows)      # 全量覆盖（存在=改/新增=插/移除=删）

命令行自检（真库上跑一遍 增→查→改→删 往返，自动清理，不留痕迹）：
    python master_data_crud.py --smoke
    python master_data_crud.py               # 只打印各表行数
"""

# --- 七区归类（2026-10-15）：真实实现已迁至 common/master_data_crud.py；此处把项目根加入 sys.path，
#     使其中的 `from common.db_common import ...` / `from common.generic_decorator import ...` 等导入可解析。---
import os as _zone_os, sys as _zone_sys
_zone_root = _zone_os.path.dirname(_zone_os.path.dirname(_zone_os.path.abspath(__file__)))
if _zone_root not in _zone_sys.path:
    _zone_sys.path.insert(0, _zone_root)

from sqlalchemy import text

# 连接配置 + db_url() / engine() 统一从 common/db_common 导入（单一事实来源，2026-09-27 抽出）
# 所有连接常量/函数（CONN_TRUSTED / CONN_SA / DEFAULT_BACKEND / db_url / engine）
# 在这里共用 common/db_common，不重复定义。（SQLite 后端 2026-10-06 已移除，不再导出 CONN_SQLITE）
from common.db_common import db_url, engine
# generic_decorator：@db_session 自动开/关连接并注入 conn，替换重复的 with engine()...as c:
from common.generic_decorator import db_session


# ============ 表元数据（列名 + 业务主键）—— 只描述结构，不建结构 ============
TABLE_META = {
    "material_master": {
        # ★ 2026-11-05：ERP 推送/匹配状态列已在 ensure_columns 里自动补；
        #   cols 里要声明出来，update_row 才会放它们过（否则 _pick 过滤掉）
        "cols": ["match_key", "material_code", "name", "sort_code", "category",
                 "density", "price", "usage_unit", "purchase_unit", "price_unit",
                 "currency", "spec_note",
                 # ★ 2026-11-23 用户口径「材料只能取物料库尺寸，物料库得把长宽高取过来」：
                 #   物料库自己的长/宽/高，由 ERP 主档 fnl/fnw/fnh 回填；
                 #   BOM 材料行净尺寸只读这三列，不再读 spec_note 里的图纸尺寸。
                 "length_mm", "width_mm", "height_mm",
                 "brand", "std_thickness", "finish",
                 # ★ 2026-11-25 颜色（ERP COPM_ClrMst：clr_code=代号 / clr_name=名称）
                 "clr_code", "clr_name",
                 "supplier", "price_basis",
                 "erp_pushed", "erp_goods_code", "erp_match_status",
                 "fid"],
        "pk": ["match_key"],
    },
    "unit_conversion": {
        "cols": ["material_key", "from_unit", "to_unit", "factor", "dimension", "round_up", "note"],
        "pk": ["material_key", "from_unit", "to_unit"],
    },
    "routing_master": {
        "cols": ["routing_code", "owner_code", "owner_type", "name", "version"],
        "pk": ["routing_code"],
    },
    "routing_detail": {
        # id 是 IDENTITY 自增列，不参与增删改
        # std_hours = 加工 1 次的标准工时（小时/次），与 unit_price（元/次）同基数
        # ★ 2026-11-04 用户口径：加两列 ERP工序代号(proc_code) / ERP制程代号(mr_code)，
        #   process_category 的列头由「工序类别」改为「制程名称」（值由 ERP fMRName 回填）。
        #   proc_code 紧挨在序号与工序名之间，mr_code 放在制程名称之后 —— 与页面标注一致。
        "cols": ["routing_code", "seq", "proc_code", "proc_name", "unit_price", "std_hours",
                 "price_unit", "currency", "process_category", "mr_code",
                 # ★ 2026-11-06 用户口径：移转方式(1-流程移转/2-入库) / 仓库代号
                 #   由 BOM009_FrmMRouting 按工序代号回填，也可在基础数据页手工改
                 "move_type", "stk_code"],
        "pk": ["routing_code", "seq", "proc_name"],
    },
    "material_density": {"cols": ["match_key", "density", "note"], "pk": ["match_key"]},
    # 分项综合损耗率（2026-10-06）：按材料键单独设损耗，覆盖全局 waste_rate；
    # 留空/删除即回落全局值。基础数据页可直接 CRUD。
    "material_waste_rate": {"cols": ["match_key", "waste_rate", "note"], "pk": ["match_key"]},
    "unit_alias":       {"cols": ["alias", "unit", "note"],           "pk": ["alias"]},
    # ★ 2026-11-25 ERP 颜色字典（COP011_FrmClr / COPM_ClrMst）本地副本：
    #   只由「同步颜色库」upsert，基础数据页可查；主键 fclrcode。
    "erp_dict_color": {
        "cols": ["fclrcode", "fclrname", "synced_at"],
        "pk": ["fclrcode"],
    },
    # 图纸索引主表：文件名 = 全局唯一索引键，cad_parse_* / quote 都以 pdf_name 引用它；
    # 核心在解析保存时自动 upsert（界面一般不直接编辑，仅供查询/纠偏）。
    "drawing_master": {
        "cols": ["pdf_name", "product_name", "product_no", "page_count", "source",
                 "img_dir", "part_count", "asm_count", "first_seen_at", "last_parsed_at",
                 "last_estimate_at", "last_total", "note"],
        "pk": ["pdf_name"],
    },
    # 图纸解析结果缓存：parts_json / assemblies_json 存 JSON 字符串，界面按文件名整体读写
    "cad_parse_result": {
        "cols": ["pdf_name", "pdf_path", "product_name", "product_no",
                 "img_dir", "page_count", "parts_json", "assemblies_json", "source"],
        "pk": ["pdf_name"],
    },
    # 部件明细规范化表：一行一部件，**用量 usage 与用量单位 usage_unit 是真列**，
    # 可直接 SQL 统计 / UPDATE 修订；件数 qty 另存一列（BOM 展开与工序次数的乘数）。
    # 本表由核心 db_write_parse_parts() 整批覆盖写入，CRUD 脚本只做查与纠偏。
    "cad_parse_parts": {
        "cols": ["pdf_name", "seq", "part_no", "name", "spec", "material", "part_type",
                 "material_tag",
                 "qty", "usage", "usage_unit", "purchase_unit", "source", "make_type",
                 "level", "parent", "node_type",
                 # ★ 2026-10-21 ERP 映射（match_key=设计图纸编码，material_code=ERP 编码）
                 "erp_material_code", "erp_match_status", "erp_type",
                 # ★ 2026-10-29 数夫分类编号（ERP 自动取号规则键）
                 "sort_code",
                 # ★ 2026-11-14 来源图号（只存图纸真图号，缺失留空；不拿 part_no 顶替）
                 "drawing_no",
                 # ★ 2026-11-07 净长/净宽/净高（推 ERP 的 fnl/fnw/fnh）——
                 #   解析落库即写；外购材料取 ERP 物料主档，自制件解析规格串
                 #   （唯一入口 common/net_dims.net_dims）。net_src = 取值来源。
                 "net_l", "net_w", "net_h", "net_src",
                 "fid",
                 # ★ 2026-11-06：上级部件 ERP 编号 + 上级名称（read_response 自动注入）
                 "parent_erp_code", "parent_name"],
        "pk": ["pdf_name", "seq"],
    },
    # 应用用户表（2026-10-23）：登录下拉的用户代码 + 用户名。
    # 数据由 ERP 指定查询同步（business_logic/biz_user.py），基础数据页可直接查看/纠偏。
    "app_user": {
        "cols": ["user_code", "user_name", "enabled", "source", "synced_at", "updated_at"],
        "pk": ["user_code"],
    },
    # 产品类别树形表（2026-10-26）：ERP 产品类别代号 / 名称 / 上级代号 / 货品类型。
    # 数据由 ERP 表单接口同步（business_logic/biz_goods_sort.py），前端按 fpsortcode 递归成树；
    # fgoodstype（1产品/2材料/3部件…）2026-10-29 加，基础数据页据此拆三个类别标签页。
    "goods_sort": {
        "cols": ["fsortcode", "fsortname", "fpsortcode", "fgoodstype",
                 "source", "synced_at", "updated_at"],
        "pk": ["fsortcode"],
    },
    # 外购件词典（2026-11-25 用户口径：59 类必须可在界面改）
    #   代码里 _PURCHASED_SEED 只做首次建表种子；表非空后以本表 enabled=1 行为真源。
    #   可在基础数据「词典 › 外购件词典」直接增删改：同义词竖线分隔，停用=0。
    "purchased_item_dict": {
        "cols": ["canon_name", "synonym_csv", "part_type", "category",
                 "usage_unit", "qty_rule_id", "enabled"],
        "pk": ["canon_name"],
    },
    # BOM 模板（2026-11-23）：ERP BOM091_FrmBOMTemplateMng / Mst 只读同步到本地，
    # 基础数据页「数据表 › BOM模板」可查可改（审核状态存 0/1 原始代码）。
    "bom_template": {
        "cols": ["fbomtempcode", "fbomtempname", "fcflag", "fcdate", "fapprover",
                 "source", "synced_at", "updated_at"],
        "pk": ["fbomtempcode"],
    },
    # ★ 2026-11-25 用户口径「基础数据还少了产品资料、部件资料、部件分类库资料」：
    #   这三份是 ERP 货品主档在本地的副本（erp_goods_* 由「同步货品资料」整表覆盖），
    #   页面按 fGoodsCode 分页浏览、可手工纠偏；不在 cols 里的列（fGoodsID / fQuickQuery /
    #   fActive）不展示也不写 —— 写库时 _pick 只取 cols，避免把 ERP 内部 ID 或启用位改坏。
    #   fGoodsType：产品表全 1、部件表全 3，故只在「其他」（含部件分类库 A）里保留这一列。
    "erp_goods_product": {
        "cols": ["fGoodsCode", "fGoodsName", "fSizeDesc", "fStdUnit",
                 "fClrCode", "fClrName", "fIfCategory", "fnl", "fnw", "fnh", "synced_at"],
        "pk": ["fGoodsCode"],
    },
    "erp_goods_part": {
        "cols": ["fGoodsCode", "fGoodsName", "fSizeDesc", "fStdUnit",
                 "fClrCode", "fClrName", "fIfCategory", "fnl", "fnw", "fnh", "synced_at"],
        "pk": ["fGoodsCode"],
    },
    "erp_goods_other": {
        "cols": ["fGoodsCode", "fGoodsName", "fGoodsType", "fSizeDesc", "fStdUnit",
                 "fClrCode", "fClrName", "fIfCategory", "fnl", "fnw", "fnh", "synced_at"],
        "pk": ["fGoodsCode"],
    },
    # ★ 2026-11-16 删除 part_structure_template（部件结构模板）表定义。
    #   用户口径「页面 + 解析补下阶一起删」：模板表、biz_part_template、
    #   解析期 expand_by_template_safe 与前端模板页全部下线。
}


def tables():
    return list(TABLE_META)


def cols_of(table):
    """该表可增删改的列名（自增 id 除外）。"""
    return list(TABLE_META[table]["cols"])


def pk_of(table):
    return list(TABLE_META[table]["pk"])


def _pick(d, names, allow_none=True):
    """只保留该表存在的列，缺失列按需补 None。"""
    return {c: d.get(c) for c in names if (c in d or allow_none)}


_DIM_COLS = {"length_mm", "width_mm", "height_mm", "material_code",
             "erp_goods_code", "name", "match_key"}


def _invalidate_dim_cache(table, values=None):
    """物料库长宽高/编码/名称被改写后，BOM 净尺寸索引必须立刻失效。

    ★ 2026-11-23：`common.net_dims.material_lib_index()` 有进程内缓存；
      基础数据页「编辑物料库长/宽/高」走 generic_table_api → 本模块。
      若这里不失效，用户改完物料库再打开 BOM，仍会看到旧缓存（尤其从空白改成有值）。

    ★ 2026-11-25（用户实报「一次保存后端处理这么久，就这点数据」）：
      之前**任何**写 material_master 都失效净尺寸索引 —— 改单价/用量单位（保存链路
      每次都会写）也算，下一次复核/建树就得重建 12.3 万行索引（实测 2.4~3.5s，
      gap/process_all 的 ⑥ 段慢几乎全在这里）。现在只有改到「尺寸/编码/名称」
      这些真进索引的列才失效；values=None（删除/批量未知）保守失效。
      price / usage_unit / spec_note 不进索引 → 不再白重建。
    """
    if table != "material_master":
        return
    if values is not None and not any(k in _DIM_COLS for k in (values or {})):
        return
    try:
        from common.net_dims import invalidate_material_lib_index
        invalidate_material_lib_index()
    except Exception as e:                                    # noqa: BLE001
        print("[物料库] 长宽高索引失效失败（下次 TTL/重启会自愈）：%s: %s"
              % (type(e).__name__, e))


# ============ 查 ============
@db_session(begin=False)
def read_table(table, where=None, order=None, conn=None):
    """查询，返回 list[dict]。where 为等值条件 dict（可选）；order 为排序列（可选）。"""
    cols = cols_of(table)
    sql = f"SELECT {', '.join(cols)} FROM {table}"
    params = {}
    if where:
        sql += " WHERE " + " AND ".join(f"{k} = :w_{k}" for k in where)
        params.update({f"w_{k}": v for k, v in where.items()})
    if order:
        sql += f" ORDER BY {order}"
    rows = conn.execute(text(sql), params).mappings().all()
    return [dict(r) for r in rows]


@db_session(begin=False)
def count(table, conn=None):
    return conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar()


def counts():
    return {t: count(t) for t in tables()}


# ============ 增 ============
@db_session(begin=True)
def insert_row(table, data, conn=None):
    """插入一行；主键已存在会报错（要「存在即改」请用 upsert_row）。返回影响行数。"""
    cols = cols_of(table)
    payload = _pick(data, cols)
    sql = (f"INSERT INTO {table} ({', '.join(payload)}) "
           f"VALUES ({', '.join(':' + c for c in payload)})")
    n = conn.execute(text(sql), payload).rowcount
    _invalidate_dim_cache(table, payload)
    return n


@db_session(begin=True)
def upsert_row(table, data, conn=None):
    """存在则改、不存在则插（按业务主键判断）。返回 'insert' / 'update'。

    ★ 2026-11-07 架构审计（P1，真实链路 `POST /api/table/{table}` →
      `generic_table_api.upsert` → 本函数）：
      旧实现是 `read_table()`（**独立只读连接**）判断存在 → `update_row()` /
      `insert_row()`（**各自再开一个独立事务**）。两个问题：
        ① check-then-act 竞态：并发下两个请求都读到「不存在」→ 都 INSERT
           → 唯一键冲突或重复主数据（ERP 无删除口，重复建档永久残留）；
        ② 读与写不在同一事务，判断之后到写入之间状态可被别人改。
      现在**判断 + 写入全在同一个事务连接内**，且改为 UPDATE-first：
      先按主键 UPDATE，rowcount>0 即「已存在」；未命中才在同一事务里 SELECT
      确认（兼容「行存在但无列可更新」的旧语义）后 INSERT。
      并发冲突时由数据库唯一约束明确报错，不再静默产生重复行。
    """
    pk = pk_of(table)
    key = {k: data.get(k) for k in pk}
    if any(v is None for v in key.values()):
        raise ValueError(f"{table} 主键不完整：{key}")
    cols = [c for c in cols_of(table) if c not in pk]
    where_sql = " AND ".join(f"{k} = :w_{k}" for k in key)
    w_params = {f"w_{k}": v for k, v in key.items()}

    payload = {k: v for k, v in data.items() if k in cols}
    if payload:
        set_sql = ", ".join(f"{k} = :s_{k}" for k in payload)
        params = {f"s_{k}": v for k, v in payload.items()}
        params.update(w_params)
        n = conn.execute(text(f"UPDATE {table} SET {set_sql} WHERE {where_sql}"),
                         params).rowcount
        # SET NOCOUNT ON 时 SQL Server 会返回 -1（不是命中行数），必须排除，
        # 否则「行不存在」也会被当成 update → 该插的没插、静默丢数据。
        if n and n > 0:
            _invalidate_dim_cache(table, payload)
            return "update"

    # 行已存在但没有可更新列时，旧实现也返回 'update'；这里保持契约一致。
    if conn.execute(text(f"SELECT 1 FROM {table} WHERE {where_sql}"), w_params).first():
        _invalidate_dim_cache(table)
        return "update"

    to_insert = _pick(data, cols_of(table))
    to_insert.update(key)
    sql = (f"INSERT INTO {table} ({', '.join(to_insert)}) "
           f"VALUES ({', '.join(':' + c for c in to_insert)})")
    conn.execute(text(sql), to_insert)
    _invalidate_dim_cache(table, to_insert)
    return "insert"


# ============ 改 ============
@db_session(begin=True)
def update_row(table, key, values, conn=None):
    """按业务主键改一行。values 只更新该表真实存在的非主键列。"""
    pk = pk_of(table)
    cols = [c for c in cols_of(table) if c not in pk]
    payload = {k: v for k, v in values.items() if k in cols}
    if not payload:
        return 0
    set_sql = ", ".join(f"{k} = :s_{k}" for k in payload)
    where_sql = " AND ".join(f"{k} = :w_{k}" for k in key)
    params = {f"s_{k}": v for k, v in payload.items()}
    params.update({f"w_{k}": v for k, v in key.items()})
    n = conn.execute(text(f"UPDATE {table} SET {set_sql} WHERE {where_sql}"), params).rowcount
    _invalidate_dim_cache(table, payload)
    return n


# ============ 删 ============
@db_session(begin=True)
def delete_row(table, key, conn=None):
    """按业务主键删一行。"""
    where_sql = " AND ".join(f"{k} = :w_{k}" for k in key)
    params = {f"w_{k}": v for k, v in key.items()}
    n = conn.execute(text(f"DELETE FROM {table} WHERE {where_sql}"), params).rowcount
    _invalidate_dim_cache(table)
    return n


def _same(a, b):
    """宽松比对：Decimal(7.85) 与 7.85、None 与 '' 都算相同 —— 避免每次应用都误判成『修改』。

    ★ 2026-11-07 架构审计（P1，静默数据错漏）：旧实现无条件先试
      `float(a) - float(b)`，于是 `_same("037000002", "37000002")` 返回 True ——
      **物料编码 / ERP 品号常是纯数字字符串**，前导零或位数不同会被判成「没改」，
      全量覆盖时静默跳过本该更新的编码 → 主数据错绑且无任何报错。
      修法：**两侧都是字符串时一律精确比对**；只有至少一侧是真正的数值类型
      （int / float / Decimal，即库里读出的 DECIMAL 列）才做浮点容差比较。
    """
    if a in (None, "") and b in (None, ""):
        return True
    if isinstance(a, str) and isinstance(b, str):
        return a == b
    try:
        return abs(float(a) - float(b)) < 1e-9
    except (TypeError, ValueError):
        return str(a) == str(b)


def replace_rows(table, rows):
    """全量覆盖（『应用修改』用）：存在=改、新增=插、被移除=删。

    返回 (新增, 更新, 删除)。

    ★ 2026-11-07 架构审计（P1，主数据半更新）：旧实现里 `read_table()` 与
      每一条 `update_row/insert_row/delete_row` **各自开一个独立事务**。批量应用
      中若第 N 条失败（唯一键冲突、类型错、连接断），前 N-1 条已提交、后面没执行
      → 物料单价表一半新一半旧、无回滚、无痕迹，算出来的报价不可信。
      现把「读 diff + 全部写」放进**同一个 `engine().begin()` 事务**，失败整批回滚。
      另：空提交按语义会删光整表，直接拒绝（与 /api/basic 端点同一防线）。
    """
    if not rows:
        raise ValueError("拒绝空提交：replace_rows 是全量覆盖，空 rows 会清空整张主数据表")
    pk = pk_of(table)
    cols = cols_of(table)
    added = updated = deleted = 0
    with engine().begin() as c:
        old = {tuple(r[k] for k in pk): r for r in read_table(table, conn=c)}
        new = {}
        for r in rows:
            k = tuple(r.get(c_) for c_ in pk)
            if any(v in (None, "") for v in k):
                continue                  # 主键不全的行直接跳过（界面空行）
            new[k] = _pick(r, cols)
        for k, r in new.items():
            if k in old:
                diff = {c_: r.get(c_) for c_ in cols
                        if c_ not in pk and not _same(r.get(c_), old[k].get(c_))}
                if diff:
                    update_row(table, dict(zip(pk, k)), diff, conn=c)
                    updated += 1
            else:
                insert_row(table, r, conn=c)
                added += 1
        for k in old:
            if k not in new:
                delete_row(table, dict(zip(pk, k)), conn=c)
                deleted += 1
    _invalidate_dim_cache(table)
    return added, updated, deleted


# ============ 2026-11-05：迁移函数（旧库自动补列，幂等） ============
_COLUMNS_READY = False

# ★ 2026-11-27 冷启动优化：补列清单提到模块级，供「结构指纹」比对。
#   病灶实测：本模块 import 期自动跑 ensure_columns()，每次进程启动都要查
#   INFORMATION_SCHEMA 12 次 + 对 12.3 万行 material_master 补 fid，
#   单次 **2.18s**（`import backend.web_api` 7.3s 里最大单点）。
#   结构没变就不该查 —— 清单 + 连接串算 sha1 存本地，命中直接跳过（稳态 ~0）。
#   代码新增列 → 桶指纹变 → 自动回到完整检查；手工改库后要强制自愈时
#   设环境变量 CAD_BOM_SCHEMA_CHECK=1 跑一次。
_ENSURE_COLS_ADD = {
    "cad_parse_parts": [
        # ★ 2026-11-06：部件的上级 ERP 编号 / 上级名称 —— 从同表 parent 字段关联
        ("parent_erp_code", "NVARCHAR(35) NULL"),   # 上级部件的 ERP 编码（自动回填，DB 也持久化方便查询）
        ("parent_name",     "NVARCHAR(128) NULL"),
        ("fid", "NVARCHAR(40) NULL"),   # 上级部件名称（自动回填）
    ],
    "material_master": [
        ("erp_pushed",      "BIT           DEFAULT 0"),
        ("erp_goods_code",  "NVARCHAR(35)  NULL"),
        ("erp_match_status", "NVARCHAR(32)  NULL"),
        ("fid", "NVARCHAR(40) NULL"),   # ★ 2026-11-05：ERP 推送/匹配状态（空→missing→matched→erp_pushed）
        # ★ 2026-11-23：物料库长/宽/高（mm）—— ERP 主档 fnl/fnw/fnh 唯一来源；
        #   物料行净尺寸从这三列取，spec_note 只做文字备注，不再当尺寸用。
        ("length_mm", "DECIMAL(18,2) NULL"),
        ("width_mm",  "DECIMAL(18,2) NULL"),
        ("height_mm", "DECIMAL(18,2) NULL"),
    ],
}
_COLS_FP_FILE = _zone_os.path.join(_zone_root, ".cache", "schema_columns_fp.json")


def _cols_fingerprint():
    """补列清单 + 目标库连接串 → sha1。任何一侧变了（新增列/换库）都算新指纹。"""
    import hashlib as _hashlib
    import json as _json
    try:
        _dbid = str(db_url())
    except Exception:                                        # noqa: BLE001
        _dbid = ""
    raw = _json.dumps({"db": _dbid, "add": _ENSURE_COLS_ADD},
                      sort_keys=True, ensure_ascii=False)
    return _hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _cols_fp_hit(_fp):
    import json as _json
    try:
        with open(_COLS_FP_FILE, "r", encoding="utf-8") as _f:
            return (_json.load(_f) or {}).get("fp") == _fp
    except Exception:                                        # noqa: BLE001
        return False


def _cols_fp_save(_fp):
    import json as _json
    try:
        _zone_os.makedirs(_zone_os.path.dirname(_COLS_FP_FILE), exist_ok=True)
        _tmp = _COLS_FP_FILE + ".tmp"
        with open(_tmp, "w", encoding="utf-8") as _f:
            _json.dump({"fp": _fp}, _f)
        _zone_os.replace(_tmp, _COLS_FP_FILE)
    except Exception:                                        # noqa: BLE001
        pass


@db_session(begin=True)
def ensure_columns(conn=None) -> list:
    """SQL Server ALTER TABLE ADD COLUMN —— 只补缺失的列。

    已有的列不动；幂等（多次调用 = 只补一次）。
    返回本次实际补的列（空列表 = 已到位）。

    ★ conn=None 时 @db_session(begin=True) 会自动注入 —— 模块 import 时
      会自动调 ensure_columns() 执行补列。
    ★ 2026-11-23：进程内只完整跑一次。旧实现每次调用都查 10 次
      INFORMATION_SCHEMA + 对 12.3 万行 material_master 补 fid，建树/审计
      每补一条材料就触发一次，直接拖到几十秒。
    """
    global _COLUMNS_READY
    if _COLUMNS_READY:
        return []
    # ★ 2026-11-27：结构指纹命中 → 清单里的列早在库里，且 fid 已补过，
    #   直接判就绪，不进 INFORMATION_SCHEMA / 全表 UPDATE（稳态 0 成本）。
    _fp = None
    if _zone_os.environ.get("CAD_BOM_SCHEMA_CHECK", "") != "1":
        _fp = _cols_fingerprint()
        if _cols_fp_hit(_fp):
            _COLUMNS_READY = True
            return []
    from sqlalchemy import text as _t
    ADD = _ENSURE_COLS_ADD
    added = []
    for table, pairs in ADD.items():
        for col, ddl in pairs:
            row = conn.execute(
                _t("SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS "
                   "WHERE TABLE_NAME=:t AND COLUMN_NAME=:c"),
                {"t": table, "c": col},
            ).scalar()
            if not row:
                conn.execute(_t(f"ALTER TABLE [{table}] ADD [{col}] {ddl}"))
                added.append(f"{table}.{col}")
    if added:
        print(f"[master_data] ensure_columns 自动补列: {', '.join(added)}")
    # ★ 2026-11-06：顺手补空 fid（cad_parse_parts / material_master）
    try:
        _fill_empty_fids(conn)
    except Exception as _e2:                                        # noqa: BLE001
        print(f"[master_data] fill_empty_fids 失败（非致命）: {type(_e2).__name__}: {_e2}")
    else:
        _COLUMNS_READY = True
        if _fp:                       # 完整检查通过 → 记下结构指纹，下次启动直接跳过
            _cols_fp_save(_fp)
    return added


def _fill_empty_fids(conn):
    """给 cad_parse_parts / material_master 所有空 fid 的行补唯一值。幂等，每次模块加载跑一次。

    ★ 2026-11-06 口径统一（用户口径「共用一套生成 fid，材料得匹配 material_master，
      没有在触发新增 fid，补全的时候把 fid 新增过去」）：
      · material_master.fid = LEFT(match_key, 40)     —— 唯一发号处（common/material_fid.py）
      · cad_parse_parts.fid = 该行物料对应的主档 fid  —— **不再**用 pdf_name-seq-part_no
        （旧规则让同一张图 29 行共用一个 fid，既不能定位行、也和主档对不上）
    本函数只负责「历史空值自愈」；新数据的 fid 由 material_fid 在写入时直接发好。
    """
    import uuid as _uuid
    from sqlalchemy import text as _t
    # ① material_master：fid = LEFT(match_key, 40)
    r2 = conn.execute(_t(
        "UPDATE material_master SET fid=LEFT(ISNULL(match_key,''), 40) "
        "WHERE (fid IS NULL OR fid='') AND match_key IS NOT NULL AND match_key<>''"
    )).rowcount or 0
    r3 = conn.execute(_t(
        "SELECT COUNT(*) FROM material_master WHERE fid IS NULL OR fid=''"
    )).scalar() or 0
    # 剩余空 fid（match_key 也空的行，理论上主键不允许）→ uuid
    if r3:
        rows = conn.execute(_t("SELECT TOP 500 match_key FROM material_master "
                               "WHERE fid IS NULL OR fid=''")).fetchall()
        for _r in rows:
            conn.execute(_t("UPDATE material_master SET fid=:f WHERE match_key=:mk"),
                         {"f": _uuid.uuid4().hex[:16], "mk": _r[0]})
    # ② cad_parse_parts：按物料身份对齐主档 fid（多步 UPDATE，单条 SQL 太绕）
    r1 = 0
    try:
        from common.material_fid import FidIndex
        # ★ 必须用 conn（事务内连接）读主档，不能另开 engine 连接：
        #   本函数跑在 ensure_columns 的 begin() 里，另开连接读会等自己释放的锁。
        _idx = FidIndex(conn=conn, autoload=False).load_from(conn)
        _rows = conn.execute(_t(
            "SELECT pdf_name, seq, part_no, name, material, part_type, "
            "erp_material_code, usage_unit FROM cad_parse_parts "
            "WHERE fid IS NULL OR fid=''")).mappings().all()
        for _r in _rows:
            _f = _idx.fid_of(dict(_r))
            if not _f:
                continue
            conn.execute(_t("UPDATE cad_parse_parts SET fid=:f "
                            "WHERE pdf_name=:k AND seq=:s"),
                         {"f": _f, "k": _r["pdf_name"], "s": _r["seq"]})
            r1 += 1
        # 仍然空的（物料判不出）→ pdf_name-seq 兜底，至少保证非空可定位
        _left = conn.execute(_t(
            "UPDATE cad_parse_parts SET fid=LEFT(ISNULL(pdf_name,'')+'-'"
            "+ISNULL(CAST(seq AS NVARCHAR),''), 40) WHERE fid IS NULL OR fid=''"
        )).rowcount or 0
        r1 += _left
    except Exception as _e3:                                        # noqa: BLE001
        # 主档不可用（表还没建/连接异常）→ 退回旧规则，绝不留空
        try:
            r1 = conn.execute(_t(
                "UPDATE cad_parse_parts SET fid=LEFT(ISNULL(pdf_name,'')+'-'"
                "+ISNULL(CAST(seq AS NVARCHAR),'')+'-'+ISNULL(part_no,''), 40) "
                "WHERE fid IS NULL OR fid=''"
            )).rowcount or 0
        except Exception:                                           # noqa: BLE001
            pass
        print(f"[master_data] cad_parse_parts fid 按物料主档对齐失败，已退回旧规则："
              f"{type(_e3).__name__}: {_e3}")
    total = r1 + r2 + r3
    if total:
        print(f"[master_data] fill_empty_fids: cad_parse_parts={r1} material_master={r2 + r3}")


# 模块 import 时跑一次（幂等），保证 endpoint 首次执行时列已到位
try:
    ensure_columns()
except Exception as _e:  # noqa: BLE001
    print(f"[master_data] ensure_columns 失败（非致命）: {type(_e).__name__}: {_e}")


# ============ 命令行 ============
def _smoke():
    """真库上的 CRUD 往返演练：material_density 增→查→改→删，自动清理。"""
    t, probe = "material_density", {"match_key": "__CRUD_SMOKE__"}
    delete_row(t, probe)                                  # 先清可能的残留
    n0 = count(t)
    insert_row(t, {"match_key": probe["match_key"], "density": 1.234, "note": "CRUD自检"})
    got = read_table(t, probe)
    assert len(got) == 1 and abs(float(got[0]["density"]) - 1.234) < 1e-6, got
    print(f"[增] {t} 插入成功 -> {got[0]}")
    update_row(t, probe, {"density": 5.678})
    got = read_table(t, probe)
    assert abs(float(got[0]["density"]) - 5.678) < 1e-6, got
    print(f"[改] {t} 改成功  -> {got[0]}")
    upsert_row(t, {"match_key": probe["match_key"], "density": 9.999, "note": "upsert"})
    got = read_table(t, probe)
    assert abs(float(got[0]["density"]) - 9.999) < 1e-6, got
    print(f"[增/改] upsert_row 命中已存在 -> 走更新 -> {got[0]}")
    delete_row(t, probe)
    assert not read_table(t, probe) and count(t) == n0
    print(f"[删] {t} 删除成功 -> 行数回到 {n0}（无残留）")
    print("\n✅ 查/增/改/删 四项在真实库上全部验证通过（未执行任何建表语句）")


if __name__ == "__main__":
    import sys
    print(f"[连接] {str(db_url())[:110]}")
    if "--smoke" in sys.argv:
        _smoke()
    else:
        print(f"{'表名':<20}{'行数':>8}")
        print("-" * 28)
        for t, n in counts().items():
            print(f"{t:<20}{n:>8}")
        print("\n加 --smoke 可在真实库上跑一遍 增/改/删 往返自检。")

