# -*- coding: utf-8 -*-
"""biz_parse_persist —— 解析结果持久化（② 后端区 · dal）。

阶段二（2026-10-15 · 3.K-β）：**正文已从 backend/engine_bom.py 迁入本模块**。
引擎内保留同名「薄包装」入口（同签名/同行为），调用方无感 ——
· backend/web_api.py 经引擎模块 m 调用 db_save_parse / db_load_parse / db_list_parse /
  db_delete_parse / db_purge_by_stem / db_upsert_drawing / current_data / dump_ddl / dump_inserts 等；
· 引擎内部（biz_bom_pipeline / biz_content_reuse 门面）按名引用 db_save_parse /
  db_load_parse / db_purge_by_stem。
本模块**不再**向引擎做属性转发（阶段一 __getattr__ 转发壳已下线），故不会重复加载引擎副本。

背景（原引擎注释原意逐字保留）
------------------------------
部件明细规范化表 cad_parse_parts：一行一部件，usage_unit 独立成列
  关键约定：
    · 写：整批覆盖（先 DELETE 该 pdf_name 全部旧行，再 INSERT）—— 人工在界面删行后不留残影
    · 读：本表有数据就以本表为准；本表无数据（老库 / 表还没建）回退 parts_json
    · 容错：表不存在、连不上库，一律静默降级，绝不拖垮估价主流程
  落真列的字段；其余字段（weight_kg / length_m / level / raw / procs / features …）
  一律塞进 extra_json，保证「摊平成表」不丢任何数据。

  cad_parse_parts 缺表自动补建：老库是「先有 cad_parse_result、后加第 12 张表」演进来的，
  迁移脚本没跑过就直接写会报 42S02，这里在写入前检测一次，缺则按当前方言自动建表。

  drawing_master（第 13 张表）：**图纸不跨层传递，一切以「文件名」为索引**；
  cad_parse_result / cad_parse_parts / quote.json 都以 pdf_name 引用它；表缺自动补建。

  requirements（技术要求/工艺要求，2026-10-15 起）：取消本地双读后随
  cad_parse_result.requirements_json 列落库（缺列自动补建，见 _ensure_parse_result_req_col）。

业务逻辑链（四段）
------------------
[输入]     解析结果 dict / 图纸 key / 表名 + 行数据
[业务规则] DB 单一读序（2026-10-15 取消本地 JSON 双读，库为唯一事实来源）；键冲突覆盖策略；幂等 upsert；缺表/缺列自动补建；
           表不可用一律静默降级（返回 None/0/False，绝不抛）
[核心计算] 13 张表 ensure / db_* 读写 → 引用数据应用与 DDL/inserts 导出
[输出]     持久化副作用 + 读回的解析记录 / 参考数据 / 建表与灌数 SQL

依赖注入（引擎侧 _pp_bset() 门面传入，避免按中文名 import 引擎得到第二份副本）
----------------------------------------------------------------------------
· engine ：引擎「依赖门面」（types.SimpleNamespace），提供本模块仍需引擎的部件（21 项，AST 实测）：
            CONFIG / _erp_engine / key_variants /
            _compute_part_hierarchy / normalize_bom_ids /
            _part_row / _routing_code / _q / dim_of / _better_record / _find_schema_sql /
            _upsert_material / _upsert_conversion / PARSE_PART_COLS / PARSE_PART_PROC_KEY /
            _PARSE_PARTS_DDL / _PARSE_PARTS_READY / _DRAWING_DDL / _DRAWING_READY /
            _DRAWING_REV_READY。
  惰性兜底 `_engine()`（同其余 biz 模块）仅用于诊断脚本 / 独立运行。

单一事实来源
------------
· 引擎侧仍持有模块级常量与「已建表/已补列」标记集（PARSE_PART_COLS / _PARSE_PARTS_DDL /
  _PARSE_PARTS_READY / _DRAWING_DDL / _DRAWING_READY / _DRAWING_REV_READY）——本模块经门面
  **按引用读写同一对象**（.add() 直接作用于引擎那份 set），不另存副本。

仍留引擎（本轮未迁，非持久化职责或强耦合）
------------------------------------------
· reload_ref_data / db_read_ref（主数据·引用配置表读取，且在模块导入期被调用）
· clear_all_caches（跨模块缓存登记中心：7 份缓存分属 4 个模块 + 懒加载 CAD图层解析）

源函数映射（迁移前 backend/engine_bom.py 行号）
------------------------------------------
_ensure_parse_parts_table L2063 · _ensure_drawing_master L2163 · _ensure_drawing_revision_col L2195 ·
db_upsert_drawing L2225 · db_write_parse_parts L2404 · db_read_parse_parts L2436 · db_save_parse L2509 ·
db_load_parse L2589 · db_delete_parse L2665 · db_purge_by_stem L2707 · db_list_parse L2887 ·
db_read_materials L2939 · db_read_conversions L2958 · db_read_routing L2969 ·
db_apply_materials L3062 · db_apply_conversions L3091 · db_apply_routing L3106 ·
current_data L3188 · dump_ddl L3237 · dump_inserts L3246
"""


import json
import os
import time
import datetime as dt

# --- 依赖注入（2026-10-15 3.K-β）：引擎「依赖门面」由引擎侧入口注入，避免顶层 import 引擎生成第二份副本 ---
m = None


def _engine():
    """取引擎依赖门面：优先用注入的，未注入则惰性加载一次（兜底，零行为变更）。"""
    global m
    if m is None:
        from backend import engine_bom as _fallback
        m = _fallback
    return m


_PARSE_RESULT_REQ_READY = set()   # 已确认带 requirements_json 列的库（按 engine.url 记）
# ★ 2026-11-21（用户口径「页面数据在解析时就算好」）：已确认带 bom_view_json 列的库。
_PARSE_RESULT_VIEW_READY = set()
# ★ 2026-10-24：已确认补齐「解析人」列的库（cad_parse_result.parsed_by_code/name）。
#   用户口径：解析历史要记录是谁解析的，多人共用一套系统时不能互相看不见。
_PARSED_BY_COLS_READY = set()


__all__ = [
    "_ensure_parse_parts_table", "_ensure_drawing_master", "_ensure_drawing_revision_col",
    "_ensure_parse_result_req_col", "_ensure_parsed_by_cols",
    "_ensure_parse_result_view_col", "db_save_bom_view",
    "_ensure_order_no_cols",
    "_ensure_content_index_table",
    "_ensure_frame_meta_table", "db_save_frame_meta", "db_load_frame_meta",
    "_ensure_model3d_table", "db_save_model3d", "db_load_model3d", "db_list_model3d",
    "db_delete_model3d",
    "_ensure_app_cache_table", "db_cache_get", "db_cache_put", "db_cache_del", "db_cache_gc",
    "set_cache_ns_prefix",
    "db_upsert_drawing", "db_write_parse_parts", "db_read_parse_parts", "db_save_parse",
    "db_load_parse", "db_delete_parse", "db_purge_by_stem", "db_list_parse",
    "db_read_materials", "db_read_conversions", "db_read_routing",
    "db_apply_materials", "db_apply_conversions", "db_apply_routing",
    "db_save_order_no", "db_load_order_no",
    "db_register_content_digest", "db_lookup_content_digest",
    "current_data", "dump_ddl", "dump_inserts", "normalize_record",
]


def normalize_record(key, rec):
    """读记录时的标识唯一化（幂等）：部件重名 / 材料行件号重复会直接搞塌树。

    幂等 —— 唯一的东西不会被改第二次。只有真出现重复时才回写落库，
    让「库里存的」=「界面看到的」=「导出的」，避免同一份 BOM 三处三个样。

    返回 (parts, assemblies, changes)。
    """
    parts = rec.get("parts") or []
    asms = rec.get("assemblies")
    try:
        parts, asms, changes = _engine().normalize_bom_ids(parts, asms)
    except Exception:                                        # noqa: BLE001
        return parts, (asms or []), []                       # 唯一化失败不阻断读
    # ★ 工序默认显示：从 _is_process 工序件行推导父部件的 processes（下料/展开），
    #   让工序列不再全是「—」，不必点开＋才看到。幂等，写入后下次读跳过。
    try:
        added = _engine().backfill_process_from_children(parts, asms)
        if added:
            changes.append("工序推导：从 %d 个工序件补全父部件工序列" % added)
    except Exception:                                        # noqa: BLE001
        pass
    if changes:
        try:
            db_save_parse(key,
                          pdf_path=rec.get("pdf_path", ""),
                          product_name=rec.get("product_name", ""),
                          product_no=rec.get("product_no", ""),
                          img_dir=rec.get("img_dir", ""),
                          page_count=rec.get("page_count") or 0,
                          parts=parts, assemblies=asms,
                          source=rec.get("source", ""),
                          register_drawing=False)
        except Exception as e:                               # noqa: BLE001
            print(f"[唯一化回写失败] {key}: {type(e).__name__}: {e}")
    return parts, (asms or []), changes



# ============ 1 输入（requirements 列补建）============
# 2026-10-15（用户决策：取消解析双读）：本地 parse.json 读写层
# （parse_json_path / _local_save_parse / _local_load_parse / _local_list_parse）整体删除 ——
# 「解析历史只读取数据库」，库是唯一事实来源。requirements（技术要求/工艺要求）
# 随本次改版迁入 cad_parse_result.requirements_json 列；本地遗留 parse.json
# 不再读取，由用户自行清理解析结果目录下各 *解析结果/parse.json。


def _ensure_parse_result_req_col(eng):
    """确保 cad_parse_result 带 requirements_json 列（2026-10-15 取消双读时新增）。

    背景：requirements 原先只落本地 parse.json，取消本地读后会全丢 → 先补列、
    db_save_parse 落库、一次性回填旧数据，再删本地层。缺列 ALTER 补齐；
    失败返回 False（保存/读取跳过该列，不拖垮主流程）。"""
    key = str(getattr(eng, "url", ""))
    if key in _PARSE_RESULT_REQ_READY:
        return True
    try:
        from sqlalchemy import text
        with eng.connect() as c:
            cols = {str(r[0]).lower() for r in c.execute(
                text("SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                     "WHERE TABLE_NAME='cad_parse_result'")).all()}
            has = "requirements_json" in cols
        if not has:
            with eng.begin() as c:
                c.execute(text("ALTER TABLE cad_parse_result ADD requirements_json NVARCHAR(MAX) NULL"))
        _PARSE_RESULT_REQ_READY.add(key)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[提示] cad_parse_result.requirements_json 列迁移失败（不影响主流程）："
              f"{type(e).__name__}: {e}")
        return False


def _ensure_parse_result_view_col(eng):
    """确保 cad_parse_result 带 bom_view_json 列（2026-11-21 新增）。

    用户口径：BOM 页加载的数据必须在解析落库时就算好，不能每次打开页面再跑
    build_tree 重算。视图（部件成本 / 产品汇总 / 项目汇总）随本次落库写进这一列；
    缺列 ALTER 补齐，失败返回 False（保存/读取跳过该列，不拖垮主流程）。"""
    key = str(getattr(eng, "url", ""))
    if key in _PARSE_RESULT_VIEW_READY:
        return True
    try:
        from sqlalchemy import text
        with eng.connect() as c:
            cols = {str(r[0]).lower() for r in c.execute(
                text("SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                     "WHERE TABLE_NAME='cad_parse_result'")).all()}
            has = "bom_view_json" in cols
        if not has:
            with eng.begin() as c:
                c.execute(text("ALTER TABLE cad_parse_result ADD bom_view_json NVARCHAR(MAX) NULL"))
        _PARSE_RESULT_VIEW_READY.add(key)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[提示] cad_parse_result.bom_view_json 列迁移失败（不影响主流程）："
              f"{type(e).__name__}: {e}")
        return False


def db_save_bom_view(key, view):
    """只更新 cad_parse_result.bom_view_json（老数据一次性回填用）。"""
    if not _engine().CONFIG["erp"].get("connection") or not key:
        return False
    try:
        eng = _engine()._erp_engine()
        if not _ensure_parse_result_view_col(eng):
            return False
        from sqlalchemy import text
        with eng.begin() as c:
            c.execute(text("UPDATE cad_parse_result SET bom_view_json=:v WHERE pdf_name=:k"),
                      {"v": json.dumps(view or {}, ensure_ascii=False), "k": key})
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[提示] BOM 视图回填失败（{type(e).__name__}: {e}）")
        return False


def _ensure_parsed_by_cols(eng):
    """确保「解析人」两列存在（2026-10-24 用户口径：解析历史要记录是谁解析的）。

      · `cad_parse_result.parsed_by_code` —— 用户代码（工号 / ERP fusrid），稳定不动；
      · `cad_parse_result.parsed_by_name` —— 用户名（ERP fusrname），界面直显这一个。

    与 requirements 列同一套路：**增强信息，不是硬依赖** —— 补列失败只打日志并返回 False，
    调用方据此跳过解析人写入，绝不能因为多两列而让整份解析结果落库失败
    （落库失败 = 白跑一遍模型 + 界面「没有解析记录」，那是事故级）。"""
    key = str(getattr(eng, "url", ""))
    if key in _PARSED_BY_COLS_READY:
        return True
    from sqlalchemy import text
    _spec = [("cad_parse_result", "parsed_by_code", "NVARCHAR(64)"),
             ("cad_parse_result", "parsed_by_name", "NVARCHAR(128)")]
    try:
        ok = True
        for _tbl, _col, _typ in _spec:
            try:
                with eng.connect() as c:
                    _has_tbl = c.execute(text(
                        "SELECT 1 FROM INFORMATION_SCHEMA.TABLES "
                        "WHERE TABLE_TYPE='BASE TABLE' AND TABLE_NAME=:t"),
                        {"t": _tbl}).first()
                    if not _has_tbl:
                        ok = False
                        continue
                    cols = {str(r[0]).lower() for r in c.execute(text(
                        "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                        "WHERE TABLE_NAME=:t"), {"t": _tbl}).all()}
                if _col.lower() not in cols:
                    with eng.begin() as c:
                        c.execute(text("ALTER TABLE %s ADD %s %s NULL"
                                       % (_tbl, _col, _typ)))
                    print("[迁移] %s 已补解析人列 %s" % (_tbl, _col))
            except Exception as _ce:                            # noqa: BLE001
                print("[提示] %s.%s 补列失败（解析人本次不记）：%s: %s"
                      % (_tbl, _col, type(_ce).__name__, _ce))
                ok = False
        if ok:
            _PARSED_BY_COLS_READY.add(key)
        return ok
    except Exception as e:  # noqa: BLE001
        print(f"[提示] 解析人列迁移失败（不影响主流程）：{type(e).__name__}: {e}")
        return False


def _ensure_parse_parts_table(eng):
    """确保规范化部件表 cad_parse_parts 存在且含 level / parent / node_type 三列。

    - 表不存在 → 按当前方言自动建表（DDL 已含三列）；
    - 表存在但缺列（老库未跑迁移）→ ALTER 补齐三列；
    - 建不了（没权限/只读库）也要保持主流程可用：上层会回退 parts_json。
    返回 True 表示「表可用」，False 表示不可用（回退）。"""
    try:
        key = str(eng.url)
    except Exception:
        key = ""
    if key in _engine()._PARSE_PARTS_READY:
        return True
    dialect = getattr(eng.dialect, "name", "")
    # ★ 2026-10-20：sqlite 方言已从项目移除（无 sqlite DDL）。非 mssql 方言
    #   （如测试用的内存库）统一按 mssql DDL 兜底，不再有 sqlite 分支。
    ddl = _engine()._PARSE_PARTS_DDL.get(dialect) or _engine()._PARSE_PARTS_DDL["mssql"]
    try:
        from sqlalchemy import text
        with eng.connect() as c:
            hit = c.execute(text("SELECT 1 FROM INFORMATION_SCHEMA.TABLES "
                                 "WHERE TABLE_TYPE='BASE TABLE' AND TABLE_NAME='cad_parse_parts'")).first()
        if not hit:
            # 整表缺失 → 建表（DDL 已含 level / parent / node_type 三列）
            with eng.begin() as c:
                c.execute(text(ddl))
            _engine()._PARSE_PARTS_READY.add(key)
            print("[补表] 库内缺少 cad_parse_parts → 已自动建表（含 层级/父节点/节点类型 三列）")
            return True
        # 表已存在 → 检查并补齐缺列（老库迁移；SQL Server 无 IF NOT EXISTS，先查列再 ALTER）
        with eng.connect() as c:
            existing = {str(r[0]).lower() for r in
                        c.execute(text("SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                                       "WHERE TABLE_NAME='cad_parse_parts'")).fetchall()}
        needed = [("level", "VARCHAR(8)"), ("parent", "VARCHAR(64)"), ("node_type", "VARCHAR(8)"),
                  # ★ 2026-10-21 用户口径：BOM 树形表要「加个类型，而不是把材质覆盖」。
                  #   part_type = 构件/板件类型（方管/PLY18/银镜/木饰面…），material 只留
                  #   真材质（计价键）。老库补列时同步 ALTER，读侧缺列会退化成空串。
                  ("part_type", "VARCHAR(64)"),
                  # 备注右侧独立料别列（S料/R料）：解析落库；空值表示该行没有标签
                  ("material_tag", "VARCHAR(32)"),
                  # ★ 2026-10-21 ERP 映射（match_key=设计图纸编码，material_code=ERP 编码）
                  ("erp_material_code", "VARCHAR(64)"),
                  ("erp_match_status", "VARCHAR(32)"),
                  ("erp_type", "VARCHAR(16)"),
                  # ★ 2026-10-28 门单/柜单多产品归属：product_prefix = 该产品隶属的
                  #   总装图号/图框身份（一图框=一产品）。此前只在内存里、未落库 →
                  #   读回归不到组，多产品被合并成 1 个。老库补列时同步 ALTER。
                  ("product_prefix", "VARCHAR(64)"),
                  # ★ 2026-11-14 来源图号：这一行部件从哪张图纸读出来的（只落真图号，
                  #   「产品名兜底号」带 drawing_no_generated 标，不许落库）。老库补列，
                  #   历史行为空 → 由缺口面板列出待补，绝不回填编造值。
                  ("drawing_no", "VARCHAR(128)"),
                  # ★ 2026-10-29 数夫分类编号 SortCode（ERP 自动取号规则键）。
                  #   解析时从图纸表头读出来就落这一列；取号成功也回写这里。
                  ("sort_code", "VARCHAR(64)"),
                  # ★ 2026-11-05 ERP 工序代号：树形表「ERP编号」列显示。
                  ("proc_code", "VARCHAR(64)"),
                  # ★ 2026-11-06 fid：物料主档发放的行标识（= LEFT(material_master.match_key,40)）。
                  #   用户口径「共用一套生成 fid，补全的时候把 fid 新增过去」——解析落库就写，
                  #   不再靠事后 _fill_empty_fids 用 pdf_name-seq 的错误规则补。
                  ("fid", "NVARCHAR(40)"),
                  # ★ 2026-11-07 净长/净宽/净高（推 ERP 的 fnl/fnw/fnh）——
                  #   用户口径「最开始解析的时候就得按这个长宽高来存储到数据库里面」：
                  #   解析落库即写，不再等推送时现算。老库补列后历史行为空，
                  #   复核/推送时 net_dims 见到空值会现算（不阻断）。
                  ("net_l", "DECIMAL(18,3)"),
                  ("net_w", "DECIMAL(18,3)"),
                  ("net_h", "DECIMAL(18,3)"),
                  # 净尺寸来源：erp=ERP 物料主档 / spec=规格串解析 / manual=人工填
                  ("net_src", "VARCHAR(16)")]
        missing = [(col, typ) for col, typ in needed if col.lower() not in existing]
        if missing:
            with eng.begin() as c:
                for col, typ in missing:
                    c.execute(text(f"ALTER TABLE cad_parse_parts ADD {col} {typ} NULL"))
            print(f"[迁移] cad_parse_parts 已自动补齐缺列：{', '.join(col for col, _ in missing)}")
        _engine()._PARSE_PARTS_READY.add(key)
        return True
    except Exception as e:
        # 建不了（没权限/只读库）也要保持主流程可用：上层会回退 parts_json
        print(f"[提示] cad_parse_parts 不可用（回退 parts_json）：{type(e).__name__}: {e}")
        return False

def _ensure_drawing_master(eng):
    """确保图纸索引主表 drawing_master 存在（缺则补建，失败返回 False 不拖垮主流程）。"""
    try:
        key = str(eng.url)
    except Exception:
        key = ""
    if key in _engine()._DRAWING_READY:
        return True
    dialect = getattr(eng.dialect, "name", "")
    ddl = _engine()._DRAWING_DDL.get(dialect) or _engine()._DRAWING_DDL["mssql"]
    try:
        from sqlalchemy import text
        with eng.connect() as c:
            hit = c.execute(text("SELECT 1 FROM INFORMATION_SCHEMA.TABLES "
                                 "WHERE TABLE_TYPE='BASE TABLE' AND TABLE_NAME='drawing_master'")).first()
            if hit:
                _engine()._DRAWING_READY.add(key)
                return True
        with eng.begin() as c:
            c.execute(text(ddl))
        _engine()._DRAWING_READY.add(key)
        print("[补表] 库内缺少 drawing_master → 已自动建表（文件名索引主表）")
        return True
    except Exception as e:
        print(f"[提示] drawing_master 不可用（索引登记跳过）：{type(e).__name__}: {e}")
        return False

def _ensure_drawing_revision_col(eng):
    """确保 drawing_master 带 revision 列（老库迁移；缺则 ALTER 补列，失败返回 False 不拖垮主流程）。"""
    key = str(getattr(eng, "url", ""))
    if key in _engine()._DRAWING_REV_READY:
        return True
    try:
        from sqlalchemy import text
        with eng.connect() as c:
            cols = {str(r[0]).lower() for r in c.execute(
                text("SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                     "WHERE TABLE_NAME='drawing_master'")).all()}
            has = "revision" in cols
        if not has:
            with eng.begin() as c:
                c.execute(text("ALTER TABLE drawing_master ADD revision INT NOT NULL DEFAULT 0"))
        _engine()._DRAWING_REV_READY.add(key)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[提示] drawing_master.revision 列迁移失败（不影响主流程）：{type(e).__name__}: {e}")
        return False


# ============ 图纸业务状态落库（2026-10-20 · 本地文件改表）============
# 用户决策：「本地状态一律建表存数据库」。以下两块原先是本地 JSON 文件，属**业务状态**
# （决定复不复用、复用的是谁），不是可再生缓存，故改为真表：
#   ① 订单号：原 <结果目录>/order_no.json                       → drawing_master.order_no 三列
#   ② 内容索引：原 <result_root>/_content_index.json            → drawing_content_index 表

_ORDER_NO_COLS_READY = set()   # 已确认 drawing_master 带 order_no 三列的库（按 engine.url 记）
_CONTENT_IDX_READY = set()     # 已确认 drawing_content_index 表存在的库


def _ensure_order_no_cols(eng):
    """确保 drawing_master 带 order_no / order_no_src / order_no_at 三列（老库自动补列）。

    2026-10-20：订单号原以 order_no.json 落本地结果目录，属业务状态 → 迁入本表。
    缺列 ALTER 补齐（幂等）；失败返回 False（进出口跳过订单号，不拖垮主流程）。"""
    key = str(getattr(eng, "url", ""))
    if key in _ORDER_NO_COLS_READY:
        return True
    try:
        from sqlalchemy import text
        with eng.connect() as c:
            cols = {str(r[0]).lower() for r in c.execute(
                text("SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                     "WHERE TABLE_NAME='drawing_master'")).all()}
        needed = [("order_no", "VARCHAR(128)"),
                  ("order_no_src", "VARCHAR(256)"),
                  ("order_no_at", "DATETIME")]
        missing = [(c_, t_) for c_, t_ in needed if c_.lower() not in cols]
        if missing:
            with eng.begin() as c:
                for c_, t_ in missing:
                    c.execute(text(f"ALTER TABLE drawing_master ADD {c_} {t_} NULL"))
            print(f"[迁移] drawing_master 已补齐订单号列：{', '.join(c for c, _ in missing)}")
        _ORDER_NO_COLS_READY.add(key)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[提示] drawing_master 订单号列迁移失败（不影响主流程）：{type(e).__name__}: {e}")
        return False


_CONTENT_IDX_DDL = """CREATE TABLE drawing_content_index (
    digest        VARCHAR(64)   NOT NULL PRIMARY KEY,
    pdf_name      VARCHAR(128)  NOT NULL,
    n_parts       INT               NULL,
    registered_at DATETIME          NULL
)"""


def _ensure_content_index_table(eng):
    """确保 drawing_content_index 表存在（缺则建表；失败返回 False → 复用功能静默降级）。

    2026-10-20：原 _content_index.json 本地文件（业务状态）改为本表。"""
    key = str(getattr(eng, "url", ""))
    if key in _CONTENT_IDX_READY:
        return True
    try:
        from sqlalchemy import text
        with eng.connect() as c:
            hit = c.execute(text("SELECT 1 FROM INFORMATION_SCHEMA.TABLES "
                                 "WHERE TABLE_TYPE='BASE TABLE' "
                                 "AND TABLE_NAME='drawing_content_index'")).first()
        if not hit:
            with eng.begin() as c:
                c.execute(text(_CONTENT_IDX_DDL))
            print("[补表] 库内缺少 drawing_content_index → 已自动建表（内容指纹反查索引）")
        _CONTENT_IDX_READY.add(key)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[提示] drawing_content_index 不可用（内容复用降级）：{type(e).__name__}: {e}")
        return False


def db_save_order_no(key, order_no, src=""):
    """落库订单号（空字符串也要写，用来清掉上一次解析留下的旧值）。

    2026-10-20：原写 <结果目录>/order_no.json（业务状态），改为写
    drawing_master.order_no / order_no_src / order_no_at。返回 True/False。"""
    if not key:
        return False
    try:
        eng = _engine()._erp_engine()
        if not _ensure_drawing_master(eng) or not _ensure_order_no_cols(eng):
            return False
        from sqlalchemy import text
        now = dt.datetime.now()
        _on = str(order_no or "")
        with eng.begin() as c:
            hit = c.execute(text("SELECT order_no, order_no_src FROM drawing_master WHERE pdf_name=:k"),
                            {"k": key}).mappings().first()
            # 重新解析可能带空订单号；但用户在界面上手工录入过的订单号不能被解析流程清掉。
            # ★ 2026-11-25（用户实报「界面上把订单号删掉删不掉」）：
            #   本函数同时被「解析流程写空」和「界面手工清空」调用，必须靠 src 区分——
            #   src=界面手工录入 的空值代表用户主动删除，要真写空；只有解析流程的空值才保护。
            if hit and not _on and str(hit.get("order_no_src") or "") == "界面手工录入" \
                    and str(hit.get("order_no") or "").strip() \
                    and str(src or "") != "界面手工录入":
                return True
            if hit:
                c.execute(text("UPDATE drawing_master SET order_no=:o, order_no_src=:s, "
                               "order_no_at=:t WHERE pdf_name=:k"),
                          {"o": _on, "s": str(src or ""), "t": now, "k": key})
            else:
                c.execute(text("INSERT INTO drawing_master (pdf_name, order_no, order_no_src, "
                               "order_no_at, first_seen_at) VALUES (:k, :o, :s, :t, :t)"),
                          {"k": key, "o": _on, "s": str(src or ""), "t": now})
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[提示] 订单号落库失败（不影响主流程）：{type(e).__name__}: {e}")
        return False


_PRODUCT_DIM_COLS_READY = set()


def _ensure_product_dim_cols(eng):
    """确保 drawing_master 带 fw / fd / fh 三列（老库自动补列，幂等）。

    ★ 2026-12-02（用户实报订单 BOM 报错 FgItem.fW/fD/fH 为空）：
      产品成品外廓（宽/深/高）此前**没有任何存储与入口** —— 树产品节点只有
      重量 w_net，ERP 产品主档 fnl/fnw/fnh 也全是 0，于是订单 BOM 必填体检
      永远拦、用户也没有地方可填。尺寸属于图纸级事实（一份图纸一个成品），
      落在 drawing_master，随图纸走，不会被重解析重建 bom_tree 冲掉。
    """
    key = str(getattr(eng, "url", ""))
    if key in _PRODUCT_DIM_COLS_READY:
        return True
    try:
        from sqlalchemy import text
        with eng.connect() as c:
            cols = {str(r[0]).lower() for r in c.execute(
                text("SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                     "WHERE TABLE_NAME='drawing_master'")).all()}
        needed = [("fw", "DECIMAL(12,2)"),
                  ("fd", "DECIMAL(12,2)"),
                  ("fh", "DECIMAL(12,2)")]
        missing = [(c_, t_) for c_, t_ in needed if c_.lower() not in cols]
        if missing:
            with eng.begin() as c:
                for c_, t_ in missing:
                    c.execute(text(f"ALTER TABLE drawing_master ADD {c_} {t_} NULL"))
            print(f"[迁移] drawing_master 已补齐产品尺寸列：{', '.join(c for c, _ in missing)}")
        _PRODUCT_DIM_COLS_READY.add(key)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[提示] drawing_master 产品尺寸列迁移失败（不影响主流程）：{type(e).__name__}: {e}")
        return False


def db_save_product_dims(key, fw=None, fd=None, fh=None):
    """落库产品成品外廓（宽/深/高，mm）。0 或空 = 清空该值。返回 True/False。"""
    if not key:
        return False
    try:
        eng = _engine()._erp_engine()
        if not _ensure_drawing_master(eng) or not _ensure_product_dim_cols(eng):
            return False
        from sqlalchemy import text

        def _v(x):
            try:
                f = float(x)
            except (TypeError, ValueError):
                return None
            return f if f > 0 else None

        _fw, _fd, _fh = _v(fw), _v(fd), _v(fh)
        with eng.begin() as c:
            hit = c.execute(text("SELECT 1 FROM drawing_master WHERE pdf_name=:k"),
                            {"k": key}).first()
            if hit:
                c.execute(text("UPDATE drawing_master SET fw=:w, fd=:d, fh=:h "
                               "WHERE pdf_name=:k"),
                          {"w": _fw, "d": _fd, "h": _fh, "k": key})
            else:
                c.execute(text("INSERT INTO drawing_master (pdf_name, fw, fd, fh, "
                               "first_seen_at) VALUES (:k, :w, :d, :h, :t)"),
                          {"k": key, "w": _fw, "d": _fd, "h": _fh,
                           "t": dt.datetime.now()})
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[提示] 产品尺寸落库失败：{type(e).__name__}: {e}")
        return False


def db_load_product_dims(key):
    """读产品成品外廓 (fw, fd, fh)；无记录/缺列/异常返回 (None, None, None)。"""
    if not key:
        return None, None, None
    try:
        eng = _engine()._erp_engine()
        if not _ensure_drawing_master(eng) or not _ensure_product_dim_cols(eng):
            return None, None, None
        from sqlalchemy import text
        with eng.connect() as c:
            r = c.execute(text("SELECT fw, fd, fh FROM drawing_master WHERE pdf_name=:k"),
                          {"k": key}).mappings().first()
        if not r:
            return None, None, None
        out = []
        for col in ("fw", "fd", "fh"):
            try:
                v = float(r.get(col))
            except (TypeError, ValueError):
                v = 0.0
            out.append(v if v > 0 else None)
        return tuple(out)
    except Exception as e:  # noqa: BLE001
        print(f"[提示] 产品尺寸读取失败（按空处理）：{type(e).__name__}: {e}")
        return None, None, None


def db_load_order_no(key):
    """读库里的订单号；无记录/无表/异常一律返回 ""（界面就不追加项目名后缀）。"""
    if not key:
        return ""
    try:
        eng = _engine()._erp_engine()
        if not _ensure_drawing_master(eng) or not _ensure_order_no_cols(eng):
            return ""
        from sqlalchemy import text
        with eng.connect() as c:
            v = c.execute(text("SELECT order_no FROM drawing_master WHERE pdf_name=:k"),
                          {"k": key}).scalar()
        return str(v or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def db_register_content_digest(digest, key, n_parts=0):
    """登记「内容 SHA1 → 结果键」（原 _content_index.json 写文件 → 改本表 upsert）。"""
    if not (digest and key):
        return False
    try:
        eng = _engine()._erp_engine()
        if not _ensure_content_index_table(eng):
            return False
        from sqlalchemy import text
        _p = {"d": str(digest), "k": str(key),
              "n": int(n_parts or 0), "t": dt.datetime.now()}
        with eng.begin() as c:
            hit = c.execute(text("SELECT 1 FROM drawing_content_index WHERE digest=:d"),
                            {"d": _p["d"]}).first()
            if hit:
                c.execute(text("UPDATE drawing_content_index SET pdf_name=:k, n_parts=:n, "
                               "registered_at=:t WHERE digest=:d"), _p)
            else:
                c.execute(text("INSERT INTO drawing_content_index "
                               "(digest, pdf_name, n_parts, registered_at) "
                               "VALUES (:d, :k, :n, :t)"), _p)
        return True
    except Exception as e:  # noqa: BLE001
        print("[内容索引] 落库失败（%s: %s）" % (type(e).__name__, e))
        return False


def db_lookup_content_digest(digest):
    """查内容指纹命中的结果键；无命中/无表/异常返回 ""。"""
    if not digest:
        return ""
    try:
        eng = _engine()._erp_engine()
        if not _ensure_content_index_table(eng):
            return ""
        from sqlalchemy import text
        with eng.connect() as c:
            v = c.execute(text("SELECT pdf_name FROM drawing_content_index WHERE digest=:d"),
                          {"d": str(digest)}).scalar()
        return str(v or "").strip()
    except Exception:  # noqa: BLE001
        return ""


# ---- 图纸帧（图框）元数据：_frames.json / _frame_nos.json → drawing_frame_meta ----

_FRAME_META_READY = set()

_FRAME_META_DDL = """CREATE TABLE drawing_frame_meta (
    pdf_name      VARCHAR(128)  NOT NULL,
    kind          VARCHAR(16)   NOT NULL,
    payload_json  NVARCHAR(MAX)     NULL,
    updated_at    DATETIME          NULL,
    PRIMARY KEY (pdf_name, kind)
)"""


def _frame_meta_short_lock(c, eng):
    """SQL Server：把会话锁等待压到 2s。图框元数据只是缓存，绝不能为拿缓存
    卡住上传/出图主流程（2026-12-01 A12 实测被 ERP 元数据锁卡 5 分钟）。"""
    try:
        if str(getattr(getattr(eng, "dialect", None), "name", "") or "").lower() == "mssql":
            from sqlalchemy import text
            c.execute(text("SET LOCK_TIMEOUT 2000"))
    except Exception:  # noqa: BLE001
        pass


def _ensure_frame_meta_table(eng):
    """确保 drawing_frame_meta 表存在（缺则建表；失败返回 False → 图框状态退化重算）。"""
    key = str(getattr(eng, "url", ""))
    if key in _FRAME_META_READY:
        return True
    try:
        from sqlalchemy import text
        with eng.connect() as c:
            _frame_meta_short_lock(c, eng)
            try:
                # 直接探表：比 INFORMATION_SCHEMA.TABLES 轻得多，不会被整库元数据锁拖住。
                c.execute(text("SELECT 1 FROM drawing_frame_meta")).first()
            except Exception:
                c.execute(text(_FRAME_META_DDL))
                print("[补表] 库内缺少 drawing_frame_meta → 已自动建表（图框清单/图号缓存）")
        _FRAME_META_READY.add(key)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[提示] drawing_frame_meta 不可用（图框复用降级为重算）：{type(e).__name__}: {e}")
        return False


def db_save_frame_meta(pdf_name, kind, payload):
    """保存图框元数据（kind='frames' / 'frame_nos'）。payload 为原 JSON dict。

    2026-10-20：原写 <结果目录>/frames/_frames.json、_frame_nos.json（业务状态）→ 本表。
    写入失败只打日志返回 False —— 丢这份状态只是下次重算，绝不能拖垮出图主流程。"""
    if not pdf_name or not kind or not isinstance(payload, dict):
        return False
    try:
        eng = _engine()._erp_engine()
        if not _ensure_frame_meta_table(eng):
            return False
        from sqlalchemy import text
        _p = {"k": str(pdf_name), "kd": str(kind),
              "v": json.dumps(payload, ensure_ascii=False), "t": dt.datetime.now()}
        with eng.begin() as c:
            _frame_meta_short_lock(c, eng)
            hit = c.execute(text("SELECT 1 FROM drawing_frame_meta "
                                 "WHERE pdf_name=:k AND kind=:kd"), _p).first()
            if hit:
                c.execute(text("UPDATE drawing_frame_meta SET payload_json=:v, updated_at=:t "
                               "WHERE pdf_name=:k AND kind=:kd"), _p)
            else:
                c.execute(text("INSERT INTO drawing_frame_meta "
                               "(pdf_name, kind, payload_json, updated_at) "
                               "VALUES (:k, :kd, :v, :t)"), _p)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[提示] 图框元数据落库失败（下次重算）：{type(e).__name__}: {e}")
        return False


def db_load_frame_meta(pdf_name, kind):
    """读取图框元数据；无记录/无表/异常一律返回 None（调用方按「无缓存」处理）。"""
    if not pdf_name or not kind:
        return None
    try:
        eng = _engine()._erp_engine()
        if not _ensure_frame_meta_table(eng):
            return None
        from sqlalchemy import text
        with eng.connect() as c:
            _frame_meta_short_lock(c, eng)
            v = c.execute(text("SELECT payload_json FROM drawing_frame_meta "
                               "WHERE pdf_name=:k AND kind=:kd"),
                          {"k": str(pdf_name), "kd": str(kind)}).scalar()
        if not v:
            return None
        d = json.loads(v)
        return d if isinstance(d, dict) else None
    except Exception:  # noqa: BLE001
        return None

# ---- 三维重建结果：<导出目录>/三维模型/<key>.json → model3d_result ----
#   GLB / 预览 HTML 是二进制/自包含页面，仍落磁盘（前端按 URL 直读）；
#   本表存板件清单与元数据 —— 「历史列表 / 板件清单接口」都改从这里读。

_MODEL3D_READY = set()

_MODEL3D_DDL = """CREATE TABLE model3d_result (
    model_key     VARCHAR(64)   NOT NULL,
    name          VARCHAR(256)      NULL,
    spec          VARCHAR(128)      NULL,
    part_count    INT               NULL,
    confidence    DECIMAL(6,3)      NULL,
    source_pdf    VARCHAR(512)      NULL,
    payload_json  NVARCHAR(MAX)     NULL,
    created_at    DATETIME          NULL,
    updated_at    DATETIME          NULL,
    PRIMARY KEY (model_key)
)"""


def _ensure_model3d_table(eng):
    """确保 model3d_result 表存在（缺则建表；失败返回 False → 三维历史退化读磁盘）。"""
    key = str(getattr(eng, "url", ""))
    if key in _MODEL3D_READY:
        return True
    try:
        from sqlalchemy import text
        with eng.connect() as c:
            hit = c.execute(text("SELECT 1 FROM INFORMATION_SCHEMA.TABLES "
                                 "WHERE TABLE_TYPE='BASE TABLE' "
                                 "AND TABLE_NAME='model3d_result'")).first()
        if not hit:
            with eng.begin() as c:
                c.execute(text(_MODEL3D_DDL))
            print("[补表] 库内缺少 model3d_result → 已自动建表（三维重建结果）")
        _MODEL3D_READY.add(key)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[提示] model3d_result 不可用（三维历史降级读磁盘）：{type(e).__name__}: {e}")
        return False


def db_save_model3d(key, payload):
    """保存一次三维重建结果（payload = 原 <key>.json 的完整 dict）。

    写入失败只打日志返回 False —— 三维结果丢了只是要重跑，不能拖垮主流程。
    """
    if not key or not isinstance(payload, dict):
        return False
    try:
        eng = _engine()._erp_engine()
        if not _ensure_model3d_table(eng):
            return False
        from sqlalchemy import text
        _c = payload.get("created") or ""
        try:
            _created = dt.datetime.strptime(str(_c), "%Y-%m-%d %H:%M:%S") if _c else dt.datetime.now()
        except Exception:  # noqa: BLE001
            _created = dt.datetime.now()
        _p = {"k": str(key),
              "n": str(payload.get("name") or "")[:256],
              "sp": str(payload.get("spec") or "")[:128],
              "pc": len(payload.get("parts") or []),
              "cf": payload.get("confidence"),
              "src": str(payload.get("source_pdf") or "")[:512],
              "v": json.dumps(payload, ensure_ascii=False),
              "c": _created, "t": dt.datetime.now()}
        with eng.begin() as c:
            hit = c.execute(text("SELECT 1 FROM model3d_result WHERE model_key=:k"),
                            {"k": _p["k"]}).first()
            if hit:
                c.execute(text("UPDATE model3d_result SET name=:n, spec=:sp, part_count=:pc, "
                               "confidence=:cf, source_pdf=:src, payload_json=:v, "
                               "created_at=:c, updated_at=:t WHERE model_key=:k"), _p)
            else:
                c.execute(text("INSERT INTO model3d_result (model_key, name, spec, part_count, "
                               "confidence, source_pdf, payload_json, created_at, updated_at) "
                               "VALUES (:k, :n, :sp, :pc, :cf, :src, :v, :c, :t)"), _p)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[提示] 三维结果落库失败（下次重跑）：{type(e).__name__}: {e}")
        return False


def db_load_model3d(key):
    """读一次三维重建的完整结果；无记录/无表/异常返回 None。"""
    if not key:
        return None
    try:
        eng = _engine()._erp_engine()
        if not _ensure_model3d_table(eng):
            return None
        from sqlalchemy import text
        with eng.connect() as c:
            v = c.execute(text("SELECT payload_json FROM model3d_result WHERE model_key=:k"),
                          {"k": str(key)}).scalar()
        if not v:
            return None
        d = json.loads(v)
        return d if isinstance(d, dict) else None
    except Exception:  # noqa: BLE001
        return None


def db_delete_model3d(keys):
    """按 model_key 批量删除三维重建记录；返回删除行数（失败返回 0，不抛异常）。

    ★ 2026-11-04（用户口径「无法打开文件得删除掉数据」）：历史列表会清掉
      「预览页已不在磁盘」与「VLM 候选链残留」的行，删除动作统一走这里。
    """
    ks = [str(k) for k in (keys or []) if k]
    if not ks:
        return 0
    try:
        eng = _engine()._erp_engine()
        if not _ensure_model3d_table(eng):
            return 0
        from sqlalchemy import text
        n = 0
        with eng.begin() as c:
            for k in ks:
                n += int(c.execute(text("DELETE FROM model3d_result WHERE model_key=:k"),
                                  {"k": k}).rowcount or 0)
        return n
    except Exception as e:  # noqa: BLE001
        print(f"[提示] 三维记录删除失败：{type(e).__name__}: {e}")
        return 0


def db_list_model3d(limit=50):
    """三维重建历史（按 created_at 倒序取前 limit 条）；无表/异常返回 []。"""
    try:
        eng = _engine()._erp_engine()
        if not _ensure_model3d_table(eng):
            return []
        from sqlalchemy import text
        with eng.connect() as c:
            rows = c.execute(text("SELECT model_key, name, spec, part_count, confidence, "
                                  "source_pdf, created_at FROM model3d_result "
                                  "ORDER BY created_at DESC"),).all()
        out = [{"key": r[0], "name": r[1], "spec": r[2], "parts_n": int(r[3] or 0),
                "confidence": float(r[4]) if r[4] is not None else None,
                "source_pdf": r[5],
                "created": r[6].strftime("%Y-%m-%d %H:%M:%S") if r[6] else None}
               for r in rows]
        return out[:int(limit or 50)]
    except Exception:  # noqa: BLE001
        return []


# ---- 通用业务缓存：app_cache（承接原先散在磁盘的各类「决定复用的缓存」）----

_APP_CACHE_READY = set()

# 缓存命名空间前缀（测试隔离用；生产恒为空串）。
#   缓存键多为**内容哈希**（AI 读图结果 / 图框快扫 / 出图指纹），无法像业务键
#   那样靠「键带 __test_ 前缀」识别测试行 —— 哈希键一旦混进真实库，既查不出
#   来源也删不干净。改用「命名空间级隔离」：测试期把前缀设成 __test_，
#   所有缓存写到独立 ns（__test_ai_read / __test_frame_scan …），
#   收尾按 ns 精确整段删，真实业务 ns 一行不碰。
_CACHE_NS_PREFIX = ""


def set_cache_ns_prefix(prefix):
    """设置缓存命名空间前缀（返回旧值；生产恒为空串，测试设 '__test_'）。"""
    global _CACHE_NS_PREFIX
    old = _CACHE_NS_PREFIX
    _CACHE_NS_PREFIX = str(prefix or "")
    return old


def _ns(ns):
    """实际落库的命名空间 = 前缀 + 业务 ns。"""
    return f"{_CACHE_NS_PREFIX}{ns}" if _CACHE_NS_PREFIX else str(ns)


_APP_CACHE_DDL = """CREATE TABLE app_cache (
    ns           VARCHAR(32)   NOT NULL,
    cache_key    VARCHAR(256)  NOT NULL,
    payload_json NVARCHAR(MAX)     NULL,
    bytes        INT               NULL,
    created_at   DATETIME          NULL,
    updated_at   DATETIME          NULL,
    PRIMARY KEY (ns, cache_key)
)"""


def _ensure_app_cache_table(eng):
    """确保 app_cache 表存在（缺则建表；失败返回 False → 缓存退化为不命中，重算即可）。"""
    key = str(getattr(eng, "url", ""))
    if key in _APP_CACHE_READY:
        return True
    try:
        from sqlalchemy import text
        with eng.connect() as c:
            hit = c.execute(text("SELECT 1 FROM INFORMATION_SCHEMA.TABLES "
                                 "WHERE TABLE_TYPE='BASE TABLE' "
                                 "AND TABLE_NAME='app_cache'")).first()
        if not hit:
            with eng.begin() as c:
                c.execute(text(_APP_CACHE_DDL))
            print("[补表] 库内缺少 app_cache → 已自动建表（通用业务缓存）")
        _APP_CACHE_READY.add(key)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[提示] app_cache 不可用（缓存退化为重算）：{type(e).__name__}: {e}")
        return False


def db_cache_get(ns, key):
    """读一条缓存；无记录/无表/异常 → None。

    ★ 命名空间隔离：ns 统一经 _ns() 处理（测试期可加前缀，见 _CACHE_NS_PREFIX）。
      缓存键多为内容哈希（如 AI 读图结果、图框快扫），**无法像业务键那样靠
      「键带 __test_ 前缀」识别测试行** —— 哈希键混进真实库后既查不出也删不掉。
      故改为「命名空间级隔离」：测试期所有缓存写到独立 ns（如 __test_ai_read），
      收尾时按 ns 精确删，真实业务 ns 一行不碰。"""
    if not ns or not key:
        return None
    try:
        eng = _engine()._erp_engine()
        if not _ensure_app_cache_table(eng):
            return None
        from sqlalchemy import text
        with eng.connect() as c:
            v = c.execute(text("SELECT payload_json FROM app_cache "
                               "WHERE ns=:ns AND cache_key=:k"),
                          {"ns": _ns(ns), "k": str(key)}).scalar()
        if v is None:
            return None
        return json.loads(v)
    except Exception:  # noqa: BLE001
        return None


def db_cache_put(ns, key, payload, keep_max=0):
    """写一条缓存；失败只打日志返回 False（缓存写不进去只导致下次重算）。

    ★ ns 经 _ns() 处理（测试期加前缀做命名空间隔离，见 db_cache_get 注释）。"""
    if not ns or not key:
        return False
    try:
        eng = _engine()._erp_engine()
        if not _ensure_app_cache_table(eng):
            return False
        from sqlalchemy import text
        # ★ 2026-11-20：缓存内容来自 DXF 文本，可能含孤立代理字符；ensure_ascii=False
        #   在编码/入库时会触发 UnicodeEncodeError，缓存写不进去。统一走 ASCII 转义，
        #   db_cache_get 的 json.loads 仍能还原原文。
        _s = json.dumps(payload, ensure_ascii=True)
        _p = {"ns": _ns(ns), "k": str(key), "v": _s,
              "b": len(_s.encode("utf-8")), "t": dt.datetime.now()}
        # ★ 2026-11-20：并发解析会同时写同一个缓存键，旧「先 SELECT 再 INSERT」
        #   在两条连接同时判断“不存在”时必撞主键（实测 frame_scan/4242b449...）。
        #   改为单条 MERGE：存在就更新、不存在才插入，SQL Server 侧原子执行。
        with eng.begin() as c:
            c.execute(text(
                "MERGE app_cache AS t "
                "USING (SELECT :ns AS ns, :k AS cache_key) AS s "
                "ON (t.ns = s.ns AND t.cache_key = s.cache_key) "
                "WHEN MATCHED THEN UPDATE SET payload_json=:v, bytes=:b, updated_at=:t "
                "WHEN NOT MATCHED THEN INSERT (ns, cache_key, payload_json, bytes, "
                "created_at, updated_at) VALUES (:ns, :k, :v, :b, :t, :t);"), _p)
        if keep_max and int(keep_max) > 0:
            db_cache_gc(ns, keep_max)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[提示] 缓存写入失败（{ns}/{key}）：{type(e).__name__}: {e}")
        return False


def db_cache_del(ns, key):
    """删一条缓存；无记录/无表/异常 → False（不影响主流程）。"""
    if not ns or not key:
        return False
    try:
        eng = _engine()._erp_engine()
        if not _ensure_app_cache_table(eng):
            return False
        from sqlalchemy import text
        with eng.begin() as c:
            r = c.execute(text("DELETE FROM app_cache WHERE ns=:ns AND cache_key=:k"),
                          {"ns": _ns(ns), "k": str(key)})
            return bool(r.rowcount)
    except Exception:  # noqa: BLE001
        return False


def db_cache_gc(ns, keep_max):
    """FIFO 淘汰：同名空间内只保留最近 keep_max 条（按 updated_at 倒序留新、删旧）。"""
    try:
        eng = _engine()._erp_engine()
        if not _ensure_app_cache_table(eng):
            return 0
        from sqlalchemy import text
        with eng.begin() as c:
            r = c.execute(text(
                "DELETE FROM app_cache WHERE ns=:ns AND cache_key NOT IN ("
                "SELECT TOP (:n) cache_key FROM app_cache WHERE ns=:ns "
                "ORDER BY updated_at DESC, cache_key ASC)"),
                {"ns": _ns(ns), "n": int(keep_max)})
            return int(r.rowcount or 0)
    except Exception:  # noqa: BLE001
        return 0


def db_upsert_drawing(key, product_name="", product_no="", page_count=0,
                      source="", img_dir="", part_count=None, asm_count=None,
                      estimate=None):
    """按文件名 upsert 图纸索引记录（drawing_master）。

    · 解析保存（db_save_parse 自动调用）刷新 product_name / page_count / part_count 等；
    · estimate=(总价 float) 非空时只刷新最近估价（last_estimate_at / last_total），
      记录不存在时顺手建一条最小索引行。
    索引表是**旁路登记**：任何失败只打日志，绝不影响解析 / 估价主流程。"""
    if not _engine().CONFIG["erp"].get("connection") or not key:
        return False
    try:
        eng = _engine()._erp_engine()
        if not _ensure_drawing_master(eng):
            return False
        _ensure_drawing_revision_col(eng)   # 老库补 revision 列；失败仅打日志
        from sqlalchemy import text
        now = dt.datetime.now()
        with eng.begin() as c:
            hit = c.execute(text("SELECT 1 FROM drawing_master WHERE pdf_name = :k"),
                            {"k": key}).first()
            if estimate is not None:
                if hit:
                    c.execute(text("UPDATE drawing_master SET last_estimate_at = :t, "
                                   "last_total = :v WHERE pdf_name = :k"),
                              {"t": now, "v": float(estimate), "k": key})
                else:
                    c.execute(text("INSERT INTO drawing_master (pdf_name, first_seen_at, "
                                   "last_estimate_at, last_total) VALUES (:k, :t, :t, :v)"),
                              {"k": key, "t": now, "v": float(estimate)})
                return True
            # 修订版本号 +1，并登记本次设计变更摘要（note 覆盖为最新一条，避免超长）
            cur_rev = 0
            try:
                cur_rev = int(c.execute(text("SELECT revision FROM drawing_master WHERE pdf_name=:k"),
                                       {"k": key}).scalar() or 0)
            except Exception:  # noqa: BLE001
                cur_rev = 0
            new_rev = cur_rev + 1
            change_note = (f"[{now:%Y-%m-%d %H:%M}] R{new_rev} 来源={source or 'manual'} "
                          f"部件={part_count if part_count is not None else '?'} "
                          f"部件={asm_count if asm_count is not None else '?'}")
            vals = {
                "pdf_name": key, "product_name": product_name or "",
                "product_no": product_no or "", "page_count": int(page_count or 0),
                "source": source or "", "img_dir": str(img_dir or ""),
                "part_count": None if part_count is None else int(part_count),
                "asm_count": None if asm_count is None else int(asm_count),
                "last_parsed_at": now, "revision": new_rev, "note": change_note,
            }
            if hit:
                _set = ("product_name=:product_name, "
                        "product_no=:product_no, page_count=:page_count, source=:source, "
                        "img_dir=:img_dir, part_count=:part_count, asm_count=:asm_count, "
                        "last_parsed_at=:last_parsed_at, revision=:revision, note=:note")
                c.execute(text("UPDATE drawing_master SET " + _set +
                               " WHERE pdf_name=:pdf_name"), vals)
            else:
                c.execute(text("INSERT INTO drawing_master (pdf_name, product_name, product_no, "
                               "page_count, source, img_dir, part_count, asm_count, "
                               "first_seen_at, last_parsed_at, revision, note) VALUES "
                               "(:pdf_name, :product_name, :product_no, :page_count, :source, "
                               ":img_dir, :part_count, :asm_count, :last_parsed_at, :last_parsed_at, "
                               ":revision, :note)"), vals)
        return True
    except Exception as e:
        print(f"[提示] drawing_master 索引更新失败（不影响主流程）：{type(e).__name__}: {e}")
        return False

# ---- 图纸两个计数（部件 / 外购材料）的**现算口径**：以 cad_parse_parts 为准 ----
# 为什么以明细表为准，而不是 cad_parse_result.parts_json：
#   cad_parse_parts 是「BOM 结构确认表格」直接读写的表（api_cad_parse_parts_*），
#   用户在界面改 make_type / 增删行只动这张表；parts_json 是解析那一刻的快照、不回填，
#   拿快照算出来的计数改完不动（实测首页列表与 BOM 表两套数字打架）。
# 判据仍只有 common/bom_row_count.is_buy_row 一处，这里只决定「输入从哪张表取」。
_CPP_COUNT_SQL = ("SELECT pdf_name, make_type, "
                  "JSON_VALUE(extra_json, '$.category'), "
                  "JSON_VALUE(extra_json, '$._is_standard') "
                  "FROM cad_parse_parts WHERE node_type IS NULL OR node_type = 'P'")
_CPP_COUNT_SQL_NOJSON = ("SELECT pdf_name, make_type, extra_json FROM cad_parse_parts "
                         "WHERE node_type IS NULL OR node_type = 'P'")


def db_counts_from_parts_table(pdf_names=None, eng=None):
    """按 cad_parse_parts 现算 {pdf_name: (部件数, 外购材料数)}。

    部件数 = 表里自制部件行 + cad_parse_result.assemblies_json 的部件图纸行数；
    外购材料数 = 外购 / 标准件 / 材料·五金行。
    表里没有该图行时，该 pdf_name 不出现在结果里（调用方自行回落快照口径）。
    """
    if eng is None:
        eng = _engine()._erp_engine()
    from sqlalchemy import text
    from common.bom_row_count import split_counts_from_flat

    where, prm = "", {}
    if pdf_names:
        _names = [str(x) for x in pdf_names]
        prm = {"n%d" % i: v for i, v in enumerate(_names)}
        where = " AND pdf_name IN (%s)" % ",".join(":n%d" % i for i in range(len(_names)))

    grouped, asm_n = {}, {}
    with eng.connect() as c:
        try:
            _rows = c.execute(text(_CPP_COUNT_SQL + where), prm).all()
            _wide = True
        except Exception:  # silent-by-design: 老库/兼容级别低于 130 没有 JSON_VALUE → 退回读 extra_json 整列，Python 里解析
            _rows = c.execute(text(_CPP_COUNT_SQL_NOJSON + where), prm).all()
            _wide = False
        for r in _rows:
            if _wide:
                grouped.setdefault(r[0], []).append(
                    {"make_type": r[1], "category": r[2], "_is_standard": r[3]})
            else:
                grouped.setdefault(r[0], []).append({"make_type": r[1], "extra_json": r[2]})
        try:
            # 绑定参数各查各的：把上一段用的 n0..nN 混进来，SQLAlchemy/pyodbc 会因
            # 「多余参数未出现在 SQL 里」直接报错（实测：整段被 except 吞掉，
            # 结果部件数少了全部 assemblies 行数 —— 降级必须可见，不能靠吞）。
            _a_sql, _prm2 = "SELECT pdf_name, assemblies_json FROM cad_parse_result", {}
            if pdf_names:
                _a_names = [str(x) for x in pdf_names]
                _a_sql += " WHERE pdf_name IN (%s)" % ",".join(
                    ":a%d" % i for i in range(len(_a_names)))
                _prm2 = {"a%d" % i: v for i, v in enumerate(_a_names)}
            for _pdf, _aj in c.execute(text(_a_sql), _prm2).all():
                try:
                    _l = json.loads(_aj) if _aj else []
                except (TypeError, ValueError):  # silent-by-design: 快照坏了只影响「部件图纸行」补多少，明细行照常计入
                    _l = []
                asm_n[_pdf] = len(_l) if isinstance(_l, list) else 0
        except Exception as _ae:  # silent-by-design: 读不到解析记录时部件图纸行按 0 计，不因此丢掉整图计数（但必须打出来，别静默少算）
            print("[提示] 部件图纸行数(assemblies_json)读取跳过：%s: %s" % (type(_ae).__name__, _ae))
    out = {}
    for _pdf, items in grouped.items():
        _self, _buy = split_counts_from_flat(items)
        out[_pdf] = (_self + asm_n.get(_pdf, 0), _buy)
    return out


def db_refresh_drawing_counts(pdf_names, eng=None):
    """把 drawing_master.asm_count / part_count 刷成 cad_parse_parts 现算口径。

    这两列是「解析保存」那一刻写的快照，明细改完从来没人刷 → 「基础数据 → 图纸」里的
    部件/外购材料与 BOM 表对不上（实测 亚振无锡项目图纸 外购材料 存 100 / 真值 89，
    WPDZ-2022-12.28整装图纸订单(1) 存 125 / 真值 61）。只动这两个计数列。
    返回 {pdf_name: (部件数, 外购材料数)}，只含库里确有 drawing_master 行、已更新的。
    """
    counts = db_counts_from_parts_table(pdf_names, eng=eng)
    if not counts:
        return {}
    if eng is None:
        eng = _engine()._erp_engine()
    from sqlalchemy import text
    done = {}
    with eng.begin() as c:
        for name, (_ac, _pc) in counts.items():
            res = c.execute(text(
                "UPDATE drawing_master SET asm_count=:ac, part_count=:pc WHERE pdf_name=:k"),
                {"ac": _ac, "pc": _pc, "k": name})
            if getattr(res, "rowcount", 1):
                done[name] = (_ac, _pc)
    return done


def _carry_prev_row_cols(key, parts):
    """把 cad_parse_parts 里已存的「分类 / ERP 编码 / fid」按**行身份**带回本次 parts。

    ★ 2026-11-28（用户实报「一键保存有逻辑bug」：分类、fid 每次保存来回跳）：
      旧实现按 **seq** 对位（见 db_write_parse_parts 历史注释）。seq 是「本表第几行」，
      派生材料行一插入，后面所有行顺移 → 左侧板拿到 底板的 TY01、fid 从 #6 变物料键，
      parts_json 与部件表各写各的，连存两次两边互相追着变。
      行身份改为 node_key（extra_json 里）→ 件号 → 名称+规格：
        · 分类（sort_code）：旧值非空就沿用，人工改分类由合并层打 `_sort_force` 才让改；
        · ERP 编码：只补空，`erp_match_status=manual_clear`（用户主动清空）不补；
        · fid：一律沿用旧值，没旧值才让落库现算 —— fid 是 ERP 绑定键，不能随行序变。

    返回带上旧值的行数（纯读，不写库；失败返回 0）。"""
    if not key or not parts:
        return 0
    try:
        eng = _engine()._erp_engine()
        from sqlalchemy import text
        with eng.connect() as c:
            olds = c.execute(text(
                "SELECT seq, part_no, name, spec, erp_material_code, sort_code, "
                "erp_match_status, erp_type, fid, extra_json "
                "FROM cad_parse_parts WHERE pdf_name=:k"), {"k": key}).mappings().all()
    except Exception:                                            # noqa: BLE001
        return 0

    def _node_key_of(raw):
        try:
            d = json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
            return str((d or {}).get("node_key") or "").strip()
        except Exception:                                        # noqa: BLE001
            return ""

    def _rk(node_key, part_no, name, spec):
        return ("NK|%s" % node_key) if node_key else (
            ("PN|%s" % part_no) if part_no else
            "NS|%s|%s" % (name or "", spec or ""))

    idx = {}
    for o in olds:
        _k = _rk(_node_key_of(o.get("extra_json")), str(o.get("part_no") or "").strip(),
                 str(o.get("name") or "").strip(), str(o.get("spec") or "").strip())
        idx.setdefault(_k, []).append(dict(o))
    for v in idx.values():
        v.sort(key=lambda x: int(x.get("seq") or 0))

    matched = 0
    for p in parts:
        if not isinstance(p, dict):
            continue
        _k = _rk(str(p.get("node_key") or "").strip(), str(p.get("part_no") or "").strip(),
                 str(p.get("name") or "").strip(), str(p.get("spec") or "").strip())
        q = idx.get(_k) or []
        if not q:
            continue
        o = q.pop(0)
        matched += 1
        # ★ 2026-11-28（用户实报「我换了材料，ERP编号没有变化」）：材料一换，旧 ERP 号
        #   就属于上一个材料。按行身份沿用旧列时必须把「材料是否变了」作为前提，
        #   否则这里会把旧号又补回空值行，merge 层刚清掉的旧号复活。
        _mat_diff = (str(p.get("material") or "").strip()
                     != str(o.get("material") or "").strip())
        _clr = str(p.get("erp_match_status") or "").strip() == "manual_clear"
        if not _mat_diff and not str(p.get("erp_material_code") or "").strip() and not _clr \
                and str(o.get("erp_material_code") or "").strip():
            p["erp_material_code"] = str(o["erp_material_code"])
        if not _mat_diff and not str(p.get("erp_match_status") or "").strip() \
                and str(o.get("erp_match_status") or "").strip():
            p["erp_match_status"] = str(o["erp_match_status"])
        if not _mat_diff and not str(p.get("erp_type") or "").strip() \
                and str(o.get("erp_type") or "").strip():
            p["erp_type"] = str(o["erp_type"])
        if str(o.get("sort_code") or "").strip() and not p.get("_sort_force"):
            p["sort_code"] = str(o["sort_code"])
        if str(o.get("fid") or "").strip():
            p["fid"] = str(o["fid"])
    # 强制标记只在本轮有效，不落库（否则下次保存会一直压过库里的分类）
    for p in parts:
        if isinstance(p, dict):
            p.pop("_sort_force", None)
    return matched


def db_write_parse_parts(key, parts=None, source="vlm", assemblies=None, bom_view=None):
    """把部件明细整批写入 cad_parse_parts（覆盖式，幂等）。返回写入行数；失败返回 0。

    level / parent / node_type 三列在落库时由 group_parts_by_assembly 算出，
    保证「分层BOM 表里一定有层级」，且与树形结构、分层BOM 显示口径完全一致。"""
    if not _engine().CONFIG["erp"].get("connection") or not key:
        return 0
    # ★ 2026-11-19（用户口径「都在派生材料提前插入表数据」）：
    #   材料行的归属必须**写表这一步就正确**，不能留给读表端去纠正。
    #   derive 里已经按宿主 node_key 建行，但 normalize_bom_ids 之后宿主可能被补成
    #   ROW{n}，料行的 _host_key 就与宿主对不上了（实测库里出现 _host_key='ROW4'
    #   而宿主 node_key='左旁板#7' → 同名多块板把料混到一起）。
    #   这里落库前统一重绑：证据链（规格 → 材质 → 产品段）唯一才改，边界只动 _host_key。
    try:
        from business_logic.biz_material_hostbind import rebind_material_hosts as _rebind
        parts, _st = _rebind(parts or [], log=print)
    except Exception as _rb_e:                               # noqa: BLE001
        print(f"[宿主对齐] 跳过（{type(_rb_e).__name__}: {_rb_e}）")
    # ★ 2026-11-19（用户口径「实木多层贴艳阳花木皮就是封边材料，免漆AZ08 才是板材」）：
    #   识图会把 material（板芯）与 edge（封边/见光面）填反 → 落库前按角色对调。
    try:
        from business_logic.biz_material_role import apply_material_role_fix as _mrole
        _mrole(parts or [], log=print)
    except Exception as _mr_e:                               # noqa: BLE001
        print(f"[材质角色] 跳过（{type(_mr_e).__name__}: {_mr_e}）")
    # ★ 2026-11-21：非 db_save_parse 入口（脚本/兼容调用）也要把成本一次算好，
    #   否则这些行落库后页面又得重新建树。db_save_parse 已算好时直接传入 bom_view。
    if bom_view is None:
        try:
            from backend.bom_tree import precompute_bom_view as _pcv
            bom_view = _pcv(parts or [], assemblies or [],
                            product_name=_engine().CONFIG.get("product_name", ""))
            db_save_bom_view(key, bom_view)
        except Exception as _pce:                              # noqa: BLE001
            print(f"[提示] BOM 视图预计算失败（页面将回落为 0/缺口）：{type(_pce).__name__}: {_pce}")
    _hier = _engine()._compute_part_hierarchy(parts or [], assemblies)
    cols = ",".join(["pdf_name", "seq"] + list(_engine().PARSE_PART_COLS)
                    + ["processes_json", "extra_json", "source_flag", "updated_at"])
    ph = ",".join(":" + c for c in
                  ["pdf_name", "seq"] + list(_engine().PARSE_PART_COLS)
                  + ["processes_json", "extra_json", "source_flag", "updated_at"])
    try:
        eng = _engine()._erp_engine()
        # 老库没跑过迁移 → 表不存在会直接 42S02；写前确认一次，缺则自动补建
        if not _ensure_parse_parts_table(eng):
            return 0
        from sqlalchemy import text
        # ★ 2026-11-28：分类 / ERP 号 / fid 的「沿用旧值」统一由 _carry_prev_row_cols
        #   在写库前按**行身份**带到 parts（db_save_parse 也走同一条），这里不再按
        #   seq 二次覆盖 —— 两处口径各写各的正是「保存一次变一次」的来源。
        _carry_prev_row_cols(key, parts or [])
        rows = [_engine()._part_row(key, i, p, source, _hier.get(i))
                for i, p in enumerate(parts or [])]
        with eng.begin() as c:
            c.execute(text("DELETE FROM cad_parse_parts WHERE pdf_name = :k"), {"k": key})
            # 批次写入：一条 executemany 替代 N 条逐行 INSERT（N+1 → 1）
            if rows:
                c.execute(text(f"INSERT INTO cad_parse_parts ({cols}) VALUES ({ph})"), rows)
        return len(rows)
    except Exception as e:      # 连不上：不影响主流程，回退用 parts_json
        print(f"[提示] 规范化部件表 cad_parse_parts 写入失败（回退用 parts_json）："
              f"{type(e).__name__}: {e}")
        return 0

def db_read_parse_parts(key):
    """按文件名读回规范化部件明细：返回 list[dict]（含 usage_unit）；无数据/表不存在返回 None。

    返回 None 与 [] 含义不同：None = 该表不可用（要让上层回退 parts_json）；
    [] = 表可用但这份图纸确实没有部件行。"""
    if not _engine().CONFIG["erp"].get("connection") or not key:
        return None
    try:
        eng = _engine()._erp_engine()
        from sqlalchemy import text
        # ★ 2026-10-21：part_type 列可能不存在（老库没有 → 空串，界面类型列留空但不报错）。
        _has_part_type = True
        _has_mtag = True
        _has_erp = True
        _has_pp = True
        _has_sc = True
        _has_fid = True
        with eng.connect() as c:
            try:
                _cols = {str(r[0]).lower() for r in c.execute(text(
                    "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_NAME='cad_parse_parts'")).all()}
                _has_part_type = "part_type" in _cols
                _has_mtag = "material_tag" in _cols
                _has_erp = "erp_material_code" in _cols
                _has_pp = "product_prefix" in _cols
                _has_sc = "sort_code" in _cols
                _has_pc = "proc_code" in _cols
                _has_fid = "fid" in _cols
                _has_net = all(k in _cols for k in ("net_l", "net_w", "net_h"))
                _has_dno = "drawing_no" in _cols
            except Exception:                                # noqa: BLE001
                _has_part_type = False
                _has_mtag = False
                _has_erp = False
                _has_pp = False
                _has_sc = False
                _has_pc = False
                _has_fid = False
                _has_net = False
                _has_dno = False
            _sel = ("seq, part_no, name, spec, material, qty, usage, usage_unit, "
                    "purchase_unit, source, make_type, processes_json, extra_json, "
                    "level, parent, node_type"
                    + (", part_type" if _has_part_type else "")
                    + (", material_tag" if _has_mtag else "")
                    + (", product_prefix" if _has_pp else "")
                    + (", drawing_no" if _has_dno else "")
                    + (", sort_code" if _has_sc else "")
                    + (", proc_code" if _has_pc else "")
                    + (", fid" if _has_fid else "")
                    + (", net_l, net_w, net_h, net_src" if _has_net else "")
                    + (", erp_material_code, erp_match_status, erp_type" if _has_erp else ""))
            rows = c.execute(text("SELECT " + _sel + " "
                                  "FROM cad_parse_parts WHERE pdf_name = :k ORDER BY seq"),
                             {"k": key}).mappings().all()
    except Exception:
        return None             # 表还没建 / 连不上库
    out = []

    def _j(s, d):
        try:
            return json.loads(s) if s else d
        except (TypeError, ValueError):
            return d

    for r in rows:
        d = {"part_no": r["part_no"] or "", "name": r["name"] or "",
             "spec": r["spec"] or "", "material": r["material"] or "",
             "qty": r["qty"], "usage": r["usage"], "usage_unit": r["usage_unit"] or "",
             "purchase_unit": r["purchase_unit"] or "",
             "source": r["source"] or "", "make_type": r["make_type"] or "",
             _engine().PARSE_PART_PROC_KEY: _j(r["processes_json"], [])}
        # ★ 2026-11-30：把规范化表的稳定标识带回来。此前 db_read_parse_parts 丢掉
        #   seq/node_key，界面保存只能按名称回查，同名多行会错位；订单 BOM 也只能
        #   靠名称猜 bom_tree 行。seq 是 cad_parse_parts 的真实主键之一，读回必须保留。
        try:
            d["seq"] = int(r["seq"]) if r.get("seq") not in (None, "") else None
        except (TypeError, ValueError):
            d["seq"] = None
        d["level"] = r.get("level") or ""
        d["parent"] = r.get("parent") or ""
        d["node_type"] = r.get("node_type") or ""
        # ★ 2026-10-21 构件/板件类型（方管/PLY18/银镜/木饰面…）。老库缺列 → 空串。
        d["part_type"] = (r.get("part_type") or "") if _has_part_type else ""
        # 备注右侧独立料别列（S料/R料）；老库缺列/历史行 → 空串，界面不显示
        d["material_tag"] = (r.get("material_tag") or "") if _has_mtag else ""
        # ★ 2026-10-28 产品归属（图框身份）：老库缺列 → 空串；前端按它分组多产品示意图。
        d["product_prefix"] = (r.get("product_prefix") or "") if _has_pp else ""
        # ★ 2026-11-14 来源图号（这一行部件从哪张图纸读出来的）。老库缺列 → 空串，
        #   下游报缺口（不拿 part_no/product_prefix 顶替，否则 BOM 图号跟图纸对不上）。
        d["drawing_no"] = (r.get("drawing_no") or "") if _has_dno else ""
        # ★ 2026-10-21 ERP 映射（老库缺列 → 空串；补列迁移见 _ensure_parse_parts_table）
        d["erp_material_code"] = (r.get("erp_material_code") or "") if _has_erp else ""
        d["erp_match_status"] = (r.get("erp_match_status") or "") if _has_erp else ""
        d["erp_type"] = (r.get("erp_type") or "") if _has_erp else ""
        # ★ 2026-10-29 数夫分类编号（老库缺列 → 空串；取号时由后端现场兜底判一次）
        d["sort_code"] = (r.get("sort_code") or "") if _has_sc else ""
        # ★ 2026-11-05 ERP 工序代号（树形表「ERP编号」列显示；老库缺列 → 空串）
        d["proc_code"] = (r.get("proc_code") or "") if _has_pc else ""
        # ★ 2026-11-06 行 fid（物料主档发放；老库缺列 → 空串，由 material_fid 现场补）
        d["fid"] = (r.get("fid") or "") if _has_fid else ""
        # ★ 2026-11-07 净长/净宽/净高（推 ERP 的 fnl/fnw/fnh；老库缺列 → 不注入键，
        #   下游 net_dims 见到「行上没有键」会现算，不吃空值当「人工清空」）
        if _has_net:
            for _k in ("net_l", "net_w", "net_h"):
                _v = r.get(_k)
                d[_k] = None if _v is None else float(_v)
            d["net_src"] = r.get("net_src") or ""
        ex = _j(r["extra_json"], {})
        if isinstance(ex, dict):
            _nk = str(ex.get("node_key") or "").strip()
            if _nk:
                d["node_key"] = _nk
            # 已落真列的字段，避免 extra_json 里的旧值覆盖（part_type 同此理：
            # 迁移前的行把类型塞在 material 里，extra_json 里可能还留着旧 material 副本）
            d.update({k: v for k, v in ex.items()
                      if k not in ("level", "parent", "node_type", "part_type",
                                   "material_tag",
                                   "erp_material_code", "erp_match_status", "erp_type",
                                   "sort_code", "proc_code", "fid", "drawing_no",
                                   "net_l", "net_w", "net_h", "net_src", "seq")})
        if d["qty"] is not None:
            try:
                d["qty"] = int(d["qty"]) if float(d["qty"]).is_integer() else float(d["qty"])
            except (ValueError, TypeError):
                d["qty"] = 1
        if d["usage"] is not None:
            try:
                f = float(d["usage"])
                d["usage"] = int(f) if f.is_integer() else f
            except (ValueError, TypeError):
                d["usage"] = None
        out.append(d)
    # 老库 / 迁移前写入的行 level 为空 → 用 cad_parse_result.assemblies_json 反算，
    # 保证「只读取数据库数据」也能拿到层级，无需重新解析。
    if any(str(d.get("level", "")).strip() == "" for d in out):
        try:
            eng2 = _engine()._erp_engine()
            with eng2.connect() as c2:
                aj = c2.execute(text("SELECT assemblies_json FROM cad_parse_result "
                                     "WHERE pdf_name = :k"), {"k": key}).scalar()
            _asms = json.loads(aj) if aj else []
            _hier = _engine()._compute_part_hierarchy(out, _asms)
            for i, d in enumerate(out):
                if i in _hier and str(d.get("level", "")).strip() == "":
                    d["level"] = _hier[i]["level"]
                    d["parent"] = _hier[i]["parent"]
                    d["node_type"] = _hier[i]["node_type"]
        except Exception:
            pass
    # ★ 2026-11-19：读回的行也按「板材/封边料角色」纠偏一次 —— 存量库里 material 与 edge
    #   填反的行（识图期错误），读出来即按用户口径归位，与写库侧同一条规则，双向一致。
    try:
        from business_logic.biz_material_role import apply_material_role_fix as _mrole_r
        _mrole_r(out)
    except Exception as _mr_e:                               # noqa: BLE001
        # 读侧纠偏失败不影响返回（数据仍在），但必须可见：否则「板材/封边料填反」
        # 的存量行会静默保持填反，界面表现为「材料匹配又错了」且无从追查。
        print(f"[提示] 材质角色纠偏跳过（读回行未纠偏）：{type(_mr_e).__name__}: {_mr_e}")
    return out

def sync_parse_snapshot_from_parts(key, fields=None, sync_tree=True):
    """把 cad_parse_parts 的权威字段回写 parts_json / bom_tree，收口「直接 UPDATE」入口。

    ★ 2026-11-30（用户实报「材料部件编号都保存了，订单 BOM 还是空」后的系统排查）：
    `cad_parse_parts` 是读接口主源，但历史上有多个入口（缺口处理、材料回写、
    绑定表 reconcile、明细表批量 PUT）只 UPDATE 这张表，不更新 `parts_json`，
    也不更新 `bom_tree.erp_code`。实测 12 张图里 7 张出现
    「parts 表 48 行有码 / parts_json 0 行有码」「bom_tree 272 行 / 0 行有码」。
    本函数是这些直接写库路径的统一收口：只合并指定字段，不重算 BOM、不覆盖
    其它 JSON 字段；bom_tree 只按 part_no/name 补编码，不重建树。

    返回 {"ok","parts","tree","skipped"}；表不可用/无记录时 ok=False 但不抛。
    """
    _key = str(key or "").strip()
    if not _key:
        return {"ok": False, "parts": 0, "tree": 0, "msg": "缺少 key"}
    _fields = tuple(fields or (
        "erp_material_code", "erp_match_status", "erp_type",
        "sort_code", "proc_code", "fid",
    ))
    try:
        from sqlalchemy import text
        eng = _engine()._erp_engine()
        rows = db_read_parse_parts(_key)
        if rows is None:
            return {"ok": False, "parts": 0, "tree": 0, "msg": "cad_parse_parts 不可用"}
        with eng.connect() as c:
            raw = c.execute(text(
                "SELECT TOP 1 parts_json FROM cad_parse_result WHERE pdf_name=:k"
            ), {"k": _key}).scalar()
        try:
            jparts = json.loads(raw or "[]")
        except (TypeError, ValueError):
            jparts = []
        if not isinstance(jparts, list) or not jparts or not rows:
            return {"ok": True, "parts": 0, "tree": 0, "msg": "无可合并行"}

        # 规范化表按 seq / node_key / (part_no,name) 建索引；同名多行用队列，避免错位。
        by_seq, by_nk, by_name = {}, {}, {}
        for r in rows:
            if not isinstance(r, dict):
                continue
            _seq = r.get("seq")
            if _seq is not None:
                try:
                    by_seq[int(_seq)] = r
                except (TypeError, ValueError):
                    pass
            _nk = str(r.get("node_key") or "").strip()
            if _nk:
                by_nk[_nk] = r
            _nm = (str(r.get("part_no") or "").strip(), str(r.get("name") or "").strip())
            by_name.setdefault(_nm, []).append(r)

        changed = 0
        for p in jparts:
            if not isinstance(p, dict):
                continue
            r = None
            # ★ 2026-11-30：node_key 比 seq 稳。老 parts_json 里的 seq 是 extra_json.seq
            #   或阶段编号，不是 cad_parse_parts.seq；先按 seq 会把「立柱板下料图#1」
            #   错配到「#1-M1」，把别的行的码复制过来（五金图实测 67 行全串码）。
            _nk = str(p.get("node_key") or "").strip()
            if _nk:
                r = by_nk.get(_nk)
            if r is None:
                _seq = p.get("seq")
                try:
                    if _seq is not None:
                        r = by_seq.get(int(_seq))
                except (TypeError, ValueError):
                    r = None
            if r is None:
                _nm = (str(p.get("part_no") or "").strip(), str(p.get("name") or "").strip())
                _q = by_name.get(_nm) or []
                if _q:
                    r = _q.pop(0)
            if r is None:
                continue
            for f in _fields:
                if f in r:
                    _before = p.get(f)
                    _after = r.get(f)
                    if _after is None:
                        _after = ""
                    if _before != _after:
                        p[f] = _after
                        changed += 1
        if changed:
            with eng.begin() as c:
                c.execute(text(
                    "UPDATE cad_parse_result SET parts_json=:j, updated_at=GETDATE() "
                    "WHERE pdf_name=:k"
                ), {"j": json.dumps(jparts, ensure_ascii=False), "k": _key})
        synced_tree = 0
        if sync_tree and rows:
            try:
                by_part, by_name = {}, {}
                for r in rows:
                    _c = str(r.get("erp_material_code") or "").strip()
                    if not _c:
                        continue
                    _pn = str(r.get("part_no") or "").strip()
                    _nm = str(r.get("name") or "").strip()
                    if _pn:
                        by_part.setdefault(_pn, _c)
                    if _nm:
                        by_name.setdefault(_nm, _c)
                with eng.begin() as c:
                    for _v, _c in by_part.items():
                        synced_tree += int(c.execute(text(
                            "UPDATE bom_tree SET erp_code=:c "
                            "WHERE pdf_name=:k AND part_no=:v"
                        ), {"c": _c, "k": _key, "v": _v}).rowcount or 0)
                    for _v, _c in by_name.items():
                        synced_tree += int(c.execute(text(
                            "UPDATE bom_tree SET erp_code=:c "
                            "WHERE pdf_name=:k AND name=:v"
                        ), {"c": _c, "k": _key, "v": _v}).rowcount or 0)
            except Exception as _te:                              # noqa: BLE001
                print("[快照同步] bom_tree 编码同步跳过：%s: %s"
                      % (type(_te).__name__, _te))
        return {"ok": True, "parts": changed, "tree": synced_tree}
    except Exception as e:                                      # noqa: BLE001
        print("[快照同步] 跳过：%s: %s" % (type(e).__name__, e))
        return {"ok": False, "parts": 0, "tree": 0, "msg": str(e)}


def _safe_text(s):
    """落库前清洗孤立代理位（\\ud800-\\udfff）。

    ★ 2026-10-29 实测：DWG 文本解码残留的代理位一旦进 parts_json，pyodbc 按 utf-16
      编码直接抛 UnicodeEncodeError → 整张图纸解析结果落不了库（白跑几分钟）。
      这类字符本来就无法入库，这里统一换成 '?'，其余字符原样保留。
    """
    _s = str(s or "")
    if not _s:
        return _s
    try:
        _s.encode("utf-16-le")
        return _s
    except UnicodeEncodeError:
        return _s.encode("utf-8", "replace").decode("utf-8", "replace")


def _safe_obj(o):
    """递归清洗 dict/list 里所有字符串（键与值），供 parts/assemblies/requirements 落库前使用。"""
    if isinstance(o, str):
        return _safe_text(o)
    if isinstance(o, dict):
        return {(_safe_text(k) if isinstance(k, str) else k): _safe_obj(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_safe_obj(x) for x in o]
    return o


_GENERIC_PART_NAMES = {
    "层板", "背板", "侧板", "柜体", "门板", "抽屉", "滑轨",
    "拉手", "螺丝", "预埋件", "底板", "顶板",
}


def _is_generic_placeholder(parts):
    """整批行是不是「无规格/无材质/无上级/带待补」的通用词占位。

    ★ 2026-11-20 实解析事故：VLM 超时返回 0 行 → cad_design_bom 注入 30 条
      「层板/背板/侧板/柜体/门板/抽屉/滑轨/拉手/螺丝/预埋件」，再派生 23 条
      「待补材质」材料行，凑成 53 行覆盖了 48 行正确的餐边柜 BOM。
      判据只看**原始解析行**（不含派生材料），命中即拒绝落库：
        · 有效名称行 ≥ 12；
        · 通用词占比 ≥ 80%；
        · 这些行 spec 为空或含「待补」、material 为空或「待补材质」、parent 为空；
        · 没有任何一行带产品级 spec（600×280×1450 这类三段数字）。
    """
    rows = [p for p in (parts or []) if isinstance(p, dict) and str(p.get("name") or "").strip()]
    if len(rows) < 12:
        return False
    _generic = 0
    _has_product_spec = False
    for p in rows:
        nm = str(p.get("name") or "").strip()
        base = nm.split("-")[0].strip()
        spec = str(p.get("spec") or "").strip()
        mat = str(p.get("material") or "").strip()
        parent = str(p.get("parent") or "").strip()
        if ("待补" not in spec and spec.count("×") >= 2
                and any(ch.isdigit() for ch in spec)):
            # 产品级/真实板件尺寸行（三段数字）出现，说明这不是纯占位批
            _has_product_spec = True
        if (base in _GENERIC_PART_NAMES
                and (not spec or "待补" in spec)
                and (not mat or "待补" in mat)
                and not parent):
            _generic += 1
    return (not _has_product_spec) and _generic >= 12 and _generic >= len(rows) * 0.8


def _existing_parse_product_spec(key):
    """取库里已有解析记录的产品级 spec（用于判断「上次是不是好数据」）。"""
    try:
        from sqlalchemy import text
        eng = _engine()._erp_engine()
        with eng.connect() as c:
            row = c.execute(text(
                "SELECT TOP 1 parts_json FROM cad_parse_result WHERE pdf_name=:k"),
                {"k": str(key)[:128]}).first()
        if not row or not row[0]:
            return ""
        _ps = json.loads(row[0])
        for p in (_ps or []):
            if isinstance(p, dict) and str(p.get("name") or "").strip():
                _sp = str(p.get("spec") or "").strip()
                if _sp and "待补" not in _sp and _sp.count("×") >= 2:
                    return _sp
    except Exception:                                     # noqa: BLE001
        return ""
    return ""


def db_save_parse(key, pdf_path="", product_name="", product_no="", img_dir="",
                  page_count=0, parts=None, assemblies=None, source="vlm",
                  register_drawing=True, requirements=None, derive=True,
                  fill_codes=True, product_meta=None):
    """把解析结果（模型解析 / 人工修订后）按文件名落库：已存在则覆盖。返回 True/False。

    只做「存」，不参与计价判断；存的是已归一化的 parts，二次读取无需再跑归一化。
    register_drawing=False 时只落解析结果与部件表、不登记 drawing_master 索引
    （非图纸来源 / 手工录入用，避免污染「图纸索引主表」）。

    2026-10-10：落库前统一跑 normalize_bom_ids()（幂等）——
    一库多图时同名部件 / 同材质多材料行会造成件号重复，界面上就是树塌 + 保存 400。"""
    # ★ 2026-11-30（用户实报「快检结论 / 人工确认跟后面的解析不匹配」）：
    #   人工确认必须在**唯一落库漏斗**入口就覆盖，而不是只在 BOM 保存时覆盖。
    #   这样 cad / vlm / img / genbom 四种解析模式、以及后续 ERP 回填/重算，
    #   落库拿到的都是同一份人工值；产线不再出现「弹窗说 A、解析出 B」。
    try:
        from backend import biz_manual_confirm as _manual
        product_name = _manual.apply_identity_to_parts(
            key, parts or [], product_name or "", assemblies or [])
        parts = _manual.apply_to_parts(key, parts or [])
    except Exception as _mce:                                # noqa: BLE001
        print("[人工确认] 落库前覆盖跳过（%s: %s）"
              % (type(_mce).__name__, _mce))
    # ★ 2026-11-19：落库是本系统唯一持久化漏斗 —— 这里记「派生材料 + 编号唯一化」的
    #   真实数据变化（变更前 / 变更后 / 字段 / 值），供人工核对「入库前到底改了什么」。
    try:
        from common import run_log as _rl
    except Exception:                                     # noqa: BLE001
        _rl = None
    _rl_before = [dict(p) for p in (parts or []) if isinstance(p, dict)] if _rl else []
    # ★ 2026-11-27 保存耗时归因：一次保存只打一条分段汇总，便于区分
    #   远端 ERP / 材料派生 / 建树预计算 / SQL 写入，避免再靠猜加补丁。
    _prof_t0 = time.perf_counter()
    _prof_last = [_prof_t0]
    _prof_steps = []

    def _prof_mark(name):
        _now = time.perf_counter()
        _prof_steps.append((name, _now - _prof_last[0]))
        _prof_last[0] = _now

    # ★ 2026-11-20 落库质量闸门：通用词占位批一律不覆盖已有 BOM。
    #   这是「VLM 超时 → design_bom 30 条通用词 → 53 行垃圾覆盖 48 行正确数据」
    #   事故的最后一道防线；只拦原始解析行，不拦人工修订（人工修订通常会带产品/真实尺寸）。
    try:
        if _is_generic_placeholder(parts):
            _old_spec = _existing_parse_product_spec(key)
            print("[落库] 拒绝写入：本次只有通用词占位行（层板/背板/侧板…无规格无材质无上级）"
                  "；库内已有产品 spec=%s，保留上次结果" % (_old_spec or "（无）"))
            if _rl:
                _rl.event("db.save", status="error",
                          outs={"saved": False, "parts": len(parts or [])},
                          error="拒绝覆盖：通用词占位行（无规格/材质/上级）",
                          extra={"key": str(key)[:128], "source": source})
            return False
    except Exception as _qg_e:                            # noqa: BLE001
        print(f"[落库] 质量闸门检查跳过（{type(_qg_e).__name__}: {_qg_e}）")
    _prof_mark("质量闸门")
    # ★ 2026-11-28（用户口径「前端显示单位名称，入库存单位编码」）：
    #   单位字段在**唯一落库漏斗**统一归一为编号（piece/m2/kg…），中文名/别名只做显示。
    #   放在质量闸门之后、材料派生之前：派生拿到的就是编号口径；识别不了的值保留原值，
    #   不猜、不阻断保存。
    try:
        from business_logic.biz_unit import normalize_unit_fields as _norm_units
        for _p in (parts or []):
            if isinstance(_p, dict):
                _norm_units(_p)
        for _a in (assemblies or []):
            if isinstance(_a, dict):
                _norm_units(_a)
    except Exception as _ue:                                 # noqa: BLE001
        print("[落库] 单位归一跳过（%s: %s）" % (type(_ue).__name__, _ue))

    # ★ 2026-10-19 部件自制材质分层落库（BOM 原理：部件自制由材料加工而成）。
    #   db_save_parse 是解析结果持久化的**唯一漏斗**：cad / vlm / img / genbom 四种解析模式
    #   与界面人工修订保存都从这里落库，此处调一次即全模式 / 全入口生效，与
    #   _build_product_tree 建树层改造完全对称。
    #   ★ 2026-10-30c：产行器收敛为 derive_analysis_materials（板件级 + 部件级一段跑完，
    #     原 attach_selfmade_material_layer 已并入其部件级段，不再单独调）。
    #   放在 normalize_bom_ids 之前：新补的材质材料行(_mat_of=宿主件号)能被唯一化顺手编成
    #   「宿主-Mn」，与 attach_materials_to_parts 既有材料行口径一致，不重复不冲突。
    #   幂等：已派生(_host_key 材料行在输入中)的部件自动跳过，不重复补行 / 搬工序；
    #   工序移挂到材质材料行后随 parts_json / assemblies_json / cad_parse_parts 一起入库，
    #   二次读取(db_load_parse)拿到的就是已是派生态的数据，前端树与分层BOM导出口径一致。
    # ★ 2026-11-11（用户实报「解析 275G11C18 没有触发派生材料」）：派生前强制刷新物料库单例。
    #   material_db() 是**进程级单例**（backend/bom_master_data.py:114），只在
    #   reset_material_db() 时丢弃；ensure_material_master 仅在「本次真建了新档」时
    #   才 reset（同文件 :398）。长驻服务若早于某物料建档时刻启动，声明材质永远
    #   _decl_hit=False → bkey 落空 → 按「不写占位行」口径 0 材料行落库；而
    #   api_cad_parse_parts_tree 纯直查 cad_parse_parts，界面就永远显示 0 条派生材料。
    #   db_save_parse 是 cad / vlm / img / genbom / 人工保存 的**唯一落库漏斗**，
    #   这里刷一次即全入口生效；reset 还会递增 mdb_gen 让 derive_cache 旧派生结果失效。
    #   ★ 用户口径 2026-11-11「材料费为 0 也要补」：物料库里 price=0 的自动建档占位行
    #     **照旧派生材料行**（材料费按 0 计、备注标红待补、缺口如实上报），
    #     绝不因为缺单价静默丢行。
    try:
        # ★ 2026-11-25 性能：改成「库签名变了才重置」——旧实现无条件 reset_material_db()，
        #   每次保存都要重载 12.3 万行（~2s）并把派生缓存整份打掉重派生。库没变时直接复用。
        # ★ 2026-11-27：既不派生也不回填编码时，物料库快照根本用不到，直接跳过。
        if derive or fill_codes:
            from backend.bom_master_data import refresh_material_db_if_changed as _refresh_mdb
            if _refresh_mdb():
                print("[物料库] 检测到主档变化，派生用新快照", flush=True)
    except Exception as _rm_e:                                # noqa: BLE001
        print(f"[物料库] 派生前刷新跳过（{type(_rm_e).__name__}: {_rm_e}）")
    _prof_mark("刷新物料库")
    # ★ 2026-11-24（用户口径「门板数量要是 2，不能只留左右两行」）：
    #   左右门板合并必须放在**唯一落库漏斗**里，而不是只在 CAD 识别入口做一次 ——
    #   vlm/img/genbom/人工修订同样会带「左侧门板 + 右侧门板」两行，绕过 CAD 入口
    #   就会重新出现两行各 1、材料/封边各算一份的旧口径。合并发生在材料派生之前，
    #   后续 derive_analysis_materials_safe 会按合并后的宿主 qty=2 统一重算材料/封边。
    try:
        from business_logic.biz_cad_recognize import _merge_mirror_doors as _mmd
        parts = _mmd(parts or [], None)
    except Exception as _mm_e:                            # noqa: BLE001
        print(f"[门板合并] 跳过（{type(_mm_e).__name__}: {_mm_e}）")
    _prof_mark("门板合并")
    # ★ 2026-11-26（用户口径「外购材料得改成叫材料，不是选部件而是选材料，
    #   在解析的时候就一次性改好」）：落库是解析/人工保存的唯一漏斗，在派生材料之前
    #   把「无子行的采购叶子行」一次性定为 category=材料。有子行的外购件仍是结构部件，
    #   不自制件、已派生的 _selfmat 行也都不动。统一实现见 common/bom_identity。
    try:
        from common.bom_identity import promote_bought_leaf_materials as _promote_buy_mat
        _n_buy_mat = _promote_buy_mat(parts or [])
        if _n_buy_mat:
            print("[BOM身份] 采购叶子行统一为材料：%d 行" % _n_buy_mat, flush=True)
    except Exception as _pbm_e:                            # noqa: BLE001
        print(f"[BOM身份] 采购叶子行材料化跳过（{type(_pbm_e).__name__}: {_pbm_e}）")
    _prof_mark("采购材料化")
    try:
        if derive:
            from business_logic.biz_analysis_materials import derive_analysis_materials_safe
            # 传拷贝：派生会就地清部件端工序/移挂材料行。若直接用调用方的 parts/assemblies，
            # 会污染同一份数据后续的建树展示（pipeline 的 build_tree 复用同一份 recognized）。
            # 拷贝后调用方数据保持原样，展示路径 _build_product_tree 自行再跑一遍派生
            # （幂等），落库与展示两边各自单次派生、结果一致、不重不漏。
            _mdb = getattr(_engine(), "material_db", None)
            parts, assemblies = derive_analysis_materials_safe(
                list(parts or []), [dict(a) for a in (assemblies or [])],
                _engine().CONFIG, product_name=(product_name or ""),
                mdb=(_mdb() if callable(_mdb) else None), log=None)
    except Exception as _l_e:                                # noqa: BLE001
        print(f"[分析材料派生] 跳过（{type(_l_e).__name__}: {_l_e}）")
    _prof_mark("派生材料")
    # 唯一化兜底：任何来源（解析 / 界面人工修订）进库前都先保证标识唯一
    try:
        parts, assemblies, _chg = _engine().normalize_bom_ids(parts or [], assemblies or [])
    except Exception as _e:                                  # noqa: BLE501
        print(f"[唯一化] 跳过（{type(_e).__name__}: {_e}）")
    _prof_mark("编号唯一化")
    # ★ 2026-12-03（用户口径「解析时登记命中的规则名称，树形表要看得到」）：
    #   只登记、不改任何派生结果 —— 直接复用 match_process_rules 的命中结果写名字，
    #   不调 apply_rule_fields（那会顺手补工序，等于在落库前改 BOM）。
    try:
        from business_logic import bom_rules as _br
        _n_stamp = 0

        def _rname(_x):
            """规则名：不同规则表用的键不一样（name / rule_name / rule / rule_id），统一兜底。"""
            if not isinstance(_x, dict):
                return ""
            for _k in ("rule_name", "name", "rule", "rule_id", "id", "code"):
                _v = str(_x.get(_k) or "").strip()
                if _v:
                    return _v
            return ""

        for _p in (parts or []):
            if not isinstance(_p, dict):
                continue
            try:
                _ps = _br.match_process_rules(_p) or []
            except Exception:                                  # noqa: BLE001
                _ps = []
            _nm = " / ".join(dict.fromkeys(
                _rname(_x) for _x in _ps if _rname(_x)))
            if _nm:
                _p["craft_rule_name"] = _nm
                _n_stamp += 1
            # 派生规则：同一个 match_material_rules 判定这行会按哪条材料规则派生，
            # 不复制派生逻辑、也不改派生结果（派生仍由 biz_analysis_materials 做）。
            try:
                _mr = _br.match_material_rules(_p) or []
            except Exception:                                  # noqa: BLE001
                _mr = []
            if isinstance(_mr, dict):
                _mr = [_mr]
            _mnm = " / ".join(dict.fromkeys(
                _rname(_x) for _x in _mr if _rname(_x)))
            if _mnm:
                _p["material_rule_name"] = _mnm
                _n_stamp += 1
        if _n_stamp:
            print("[规则登记] 判定规则命中 %d 行" % _n_stamp, flush=True)
    except Exception as _rs_e:                                     # noqa: BLE001
        print(f"[规则登记] 判定规则名跳过（{type(_rs_e).__name__}: {_rs_e}）")
    # ★ 2026-11-24（用户口径「解析过程中就要按名称+长宽高匹配产品/部件/物料库，
    #   没有的话空着」）：放在唯一落库漏斗、材料派生之后、任何写库之前。
    #   产品→erp_goods_product，部件→erp_goods_part，材料→material_master；
    #   只有名称归一一致且长宽高唯一命中才写编码，否则清空（人工/ERP 已确认号保留）。
    try:
        if fill_codes:
            from business_logic.biz_erp_code_match import fill_erp_codes_before_save as _fill_erp_codes
            _code_stats, _code_msg = _fill_erp_codes(
                parts or [], assemblies or [], product_name=product_name or "")
            if _code_stats.get("ok"):
                print("[ERP编码] %s" % _code_msg, flush=True)
        else:
            _code_stats, _code_msg = {}, "本次保存无空编码，跳过 ERP 编码回填"
    except Exception as _code_e:                              # noqa: BLE001
        # 匹配失败不能阻断落库；库不可用时 fill 内部也不会清任何行
        print(f"[ERP编码] 跳过（{type(_code_e).__name__}: {_code_e}）", flush=True)
    _prof_mark("ERP编码")
    if _rl:
        try:
            _rl.diff("db.derive_materials", _rl_before, parts,
                     note="落库前：派生分析材料（板件级+部件级） + normalize_bom_ids 编号唯一化")
            _rl.event("db.prepare", outs={"parts": len(parts or []),
                                          "assemblies": len(assemblies or []),
                                          "renamed": len(_chg or [])},
                      extra={"key": str(key)[:128], "source": source,
                             "note": "入库前的最终数据形态"})
        except Exception:                                 # noqa: BLE001
            pass
    saved_db = False
    if _engine().CONFIG["erp"].get("connection") and key:
        # 列宽安全网（2026-10-12 实测踩坑：勾选解析的后缀键把 product_name 撑爆，
        # 整份解析结果落库失败白跑）：pdf_name VARCHAR(128) / product_name VARCHAR(64)。
        # 键本身不截（截了 db_load_parse 就对不上）；产品名/产品号超长只截显示字段。
        _key_db = str(key)[:128]
        # ★ 2026-10-29 落库前清洗孤立代理位（\udce6 这类 DWG 文本解码残渣）：
        #   pyodbc 按 utf-16 编码，代理位直接 UnicodeEncodeError → 整张图纸解析结果
        #   落不了库（白跑几分钟）。这里递归清洗部件/装配/要求的全部字符串，
        #   保证 parts_json 与摊平部件表(cad_parse_parts)都能入库。
        parts = _safe_obj(parts or [])
        assemblies = _safe_obj(assemblies if assemblies is not None else [])
        requirements = _safe_obj(requirements or {})
        # ★ 2026-11-13（P0 T0.3 边界收口）：落库是 parts 的**唯一漏斗**，也是内部键
        #   越界的唯一出口。此处只做「键白名单校验」，**不剥离任何键**：
        #   实测（库内 7 份含 _buy_placeholder/_parent_locked 的真实样本，剥离后
        #   6 份 build_tree 结果不一致 —— 占位行被当成真实子件，外购成品被误判为
        #   自制并展开计价）。故落库保留全量内部键，仅对未登记新键告警，
        #   让「谁往 parts 里塞了什么」始终可审计。
        try:
            from common.part_schema import REGISTERED_INTERNAL_KEYS as _REG_KEYS
            _unknown_keys = set()
            for _p in parts:
                if isinstance(_p, dict):
                    for _k in _p:
                        _ks = str(_k)
                        if _ks.startswith("_") and _ks not in _REG_KEYS:
                            _unknown_keys.add(_ks)
            if _unknown_keys:
                print("[契约边界] 落库出现未登记内部键 %d 个：%s（请登记到 part_schema）"
                      % (len(_unknown_keys), ", ".join(sorted(_unknown_keys))))
        except Exception as _pk_e:                        # noqa: BLE001
            # silent-by-design: 键校验只是审计告警，绝不能阻断落库主流程
            print(f"[契约边界] 键校验跳过（{type(_pk_e).__name__}: {_pk_e}）")
        # ★ 2026-11-28（用户实报「一键保存有逻辑bug」：分类 / fid 每次来回跳）：
        #   写 parts_json 之前先把库里的分类 / ERP 号 / fid 按行身份带回来 ——
        #   parts_json 与 cad_parse_parts 必须写同一份值，读接口才不会「两边追着变」。
        #   必须在 _pcv（预计算 BOM 视图）之前：它按分类算费用。
        _carry_prev_row_cols(_key_db, parts or [])
        # ★ 2026-12-01（用户口径「缺口检查要做到落地之后」）：
        #   解析保存前仅对**没有分类**的行按同一 craft_rules 补一次，随后
        #   precompute_bom_view 的缺口判定读到的就是最终分类；人工已填的分类
        #   不在 _need 里，不会被规则覆盖。这样树上有分类、缺口还报「分类缺」
        #   的两套口径不会再出现。
        try:
            _need_sort = [p for p in (parts or []) if isinstance(p, dict)
                          and not str(p.get("sort_code") or "").strip()
                          and str(p.get("category") or "") != "材料"]
            _need_asm = [a for a in (assemblies or []) if isinstance(a, dict)
                         and not str(a.get("sort_code") or "").strip()]
            if _need_sort or _need_asm:
                from business_logic.biz_erp_types import assign_erp_types as _assign_erp_types
                _n_sort_fill = _assign_erp_types(
                    _need_sort, _need_asm,
                    product_name=product_name or _engine().CONFIG.get("product_name", ""))
                print("[解析落库] 分类补空 %d 行（按 craft_rules，缺口在补后判定）"
                      % int(_n_sort_fill or 0))
        except Exception as _ns_e:                              # noqa: BLE001
            print("[解析落库] 分类补空跳过（不阻断）：%s: %s"
                  % (type(_ns_e).__name__, _ns_e))
        # ★ 2026-11-21（用户口径「页面加载的数据，应该在解析 BOM 时就一起算好」）：
        #   唯一落库漏斗里跑一次 build_tree，把成本/缺价/产品汇总写回 parts 与
        #   cad_parse_result.bom_view_json；页面接口只读，不再每次打开重算。
        _bom_view = {}
        # ★ 2026-11-30（BTT1174 复发防线）：界面保存 / ERP 回填等入口不会再带
        #   product_meta，若直接重算 bom_view，产品行会退回树节点的 frame_* 前缀、
        #   spec 也变空。这里从库内上一版 bom_view 继承产品身份/外廓，保证「唯一
        #   落库漏斗」任何入口保存都不会把产品规格冲掉；解析入口有新值优先用新值。
        _pm_use = dict(product_meta) if isinstance(product_meta, dict) else {}
        if not _pm_use.get("spec") or not _pm_use.get("part_no"):
            try:
                _old_rec_pm = db_load_parse(_key_db) or {}
                _old_bv_pm = _old_rec_pm.get("bom_view") or {}
                _old_ps = list((_old_bv_pm.get("products") or {}).values())
                _old_pm = _old_ps[0] if _old_ps else {}
                if isinstance(_old_pm, dict):
                    for _k in ("part_no", "drawing_no", "name", "spec",
                               "spec_source", "net_l", "net_w", "net_h", "net_src",
                               "sort_code", "sort_name",
                               "bom_template_code", "bom_template_name", "procs"):
                        if _pm_use.get(_k) in (None, "", []) and _old_pm.get(_k) not in (None, "", []):
                            _pm_use[_k] = _old_pm.get(_k)
            except Exception as _pm_e:                           # noqa: BLE001
                print("[提示] 产品元数据继承跳过（%s: %s）" % (type(_pm_e).__name__, _pm_e))
        try:
            from backend.bom_tree import precompute_bom_view as _pcv
            _bom_view = _pcv(parts or [], assemblies or [],
                             product_name=product_name or _engine().CONFIG.get("product_name", ""),
                             product_meta=_pm_use)
        except Exception as _pce:                              # noqa: BLE001
            print(f"[提示] BOM 视图预计算失败（页面将回落为 0/缺口）：{type(_pce).__name__}: {_pce}")
        _prof_mark("BOM视图")
        payload = {
            "pdf_name": _key_db,
            "pdf_path": _safe_text(pdf_path),
            "product_name": _safe_text(product_name or _engine().CONFIG.get("product_name", ""))[:64],
            "product_no": _safe_text(product_no or _engine().CONFIG.get("product_no", ""))[:64],
            "img_dir": _safe_text(img_dir),
            "page_count": int(page_count or 0),
            "parts_json": json.dumps(parts, ensure_ascii=False),
            "assemblies_json": json.dumps(assemblies, ensure_ascii=False),
            "source": source,
            # 覆盖写时必须显式带上：很多库（含 SQL Server）的 updated_at 只在 INSERT 时给默认值，
            # 不写就会导致「数据已更新但时间戳还是旧的」，界面上分不清新旧
            "updated_at": dt.datetime.now(),
            # 2026-10-15 取消本地双读：requirements 随库落（列缺自动补建）
            "requirements_json": json.dumps(requirements, ensure_ascii=False),
        }
        try:
            eng = _engine()._erp_engine()
            _ensure_parse_result_req_col(eng)   # 老库补 requirements_json 列；失败仅打日志
            _pb_ok = _ensure_parsed_by_cols(eng)   # 老库补解析人列；False=本次不写这两列
            _view_ok = ((_ensure_parse_result_view_col(eng)
                         if (_bom_view.get("parts") or _bom_view.get("products")
                             or _bom_view.get("products_by_name")) else False))
            if _view_ok:
                payload["bom_view_json"] = json.dumps(_bom_view, ensure_ascii=False)
            # ★ 2026-11-24（用户口径「BOM 要有版本管理」）：在覆盖 cad_parse_result /
            #   cad_parse_parts 之前，先把库内现状记成 V1 基线。之后写完当前结果再记一版，
            #   这样第一次启用版本功能也能对比「原来 → 新解析」的差异。
            try:
                from business_logic.biz_bom_version import ensure_baseline_version as _ensure_baseline
                _ensure_baseline(_key_db, eng=eng)
            except Exception as _bve:                      # noqa: BLE001
                print(f"[BOM版本] 基线快照跳过（{type(_bve).__name__}: {_bve}）")
            _prof_mark("版本基线")
            from sqlalchemy import text
            # ★ 2026-10-24 解析人（用户口径：解析历史要记录是谁解析的）。
            #   值来自 common/user_ctx（入口绑定的 ContextVar），不是函数参数 ——
            #   db_save_parse 有十余个调用点（四种解析模式 + 界面保存 + 迁移脚本），
            #   逐层加参数会把全部落库路径改一遍，而解析人只是归属信息。
            #   **没带用户时沿用库里旧值**：人工修订保存不该把「谁解析的」抹成空。
            _pb_upd = _pb_ins = _pb_val = ""
            if _pb_ok:
                _pb_upd = ", parsed_by_code=:parsed_by_code, parsed_by_name=:parsed_by_name"
                _pb_ins = ", parsed_by_code, parsed_by_name"
                _pb_val = ", :parsed_by_code, :parsed_by_name"
            with eng.begin() as c:
                # 同一事务里「查在不在 + 写」，与改造前一致（拆成两个事务会让并发
                # 落库双双走 INSERT → 主键冲突）。要写解析人时顺带把旧值读出来兜底。
                _sel = "parsed_by_code, parsed_by_name" if _pb_ok else "1"
                _v_upd = ", bom_view_json=:bom_view_json" if _view_ok else ""
                _v_ins = ", bom_view_json" if _view_ok else ""
                _v_val = ", :bom_view_json" if _view_ok else ""
                hit = c.execute(text("SELECT %s FROM cad_parse_result WHERE pdf_name = :k" % _sel),
                                {"k": _key_db}).first()
                if _pb_ok:
                    _uc, _un = "", ""
                    try:
                        from common import user_ctx as _U
                        _uc, _un = _U.current_user()
                    except Exception:                           # noqa: BLE001
                        pass
                    payload["parsed_by_code"] = (str(_uc or "").strip()
                                                 or str(hit[0] if hit and hit[0] else ""))[:64]
                    payload["parsed_by_name"] = (str(_un or "").strip()
                                                 or str(hit[1] if hit and hit[1] else ""))[:128]
                if hit:
                    c.execute(text("UPDATE cad_parse_result SET pdf_path=:pdf_path, product_name=:product_name, "
                                   "product_no=:product_no, img_dir=:img_dir, page_count=:page_count, "
                                   "parts_json=:parts_json, assemblies_json=:assemblies_json, source=:source, "
                                   "updated_at=:updated_at, requirements_json=:requirements_json"
                                   + _v_upd + _pb_upd +
                                   " WHERE pdf_name=:pdf_name"), payload)
                else:
                    c.execute(text("INSERT INTO cad_parse_result "
                                   "(pdf_name, pdf_path, product_name, product_no, img_dir, page_count, "
                                   " parts_json, assemblies_json, source, updated_at, requirements_json"
                                   + _v_ins + _pb_ins + ") VALUES "
                                   "(:pdf_name, :pdf_path, :product_name, :product_no, :img_dir, :page_count, "
                                   " :parts_json, :assemblies_json, :source, :updated_at, :requirements_json"
                                   + _v_val + _pb_val + ")"), payload)
            _prof_mark("写解析结果")
            # 同步摊平写规范化部件表（一行一部件，usage / usage_unit 独立成真列）
            db_write_parse_parts(_key_db, parts or [], source=source, assemblies=assemblies,
                                 bom_view=_bom_view or None)
            _prof_mark("写部件表")
            # 同步登记文件名索引主表（图纸不跨层传递，一切以文件名为索引）
            if register_drawing:
                # ★ 2026-11-19（用户口径）：drawing_master 两个快照列同步改口径 ——
                #   asm_count = 部件数（自制；含部件图纸行），part_count = 外购材料数。
                #   旧语义（part_count=总行数 / asm_count=子部件数）会让「基础数据」里的
                #   图纸列表和 BOM 树形表两处数字打架。列名不改（免迁移），语义见 db_seed 注释。
                from common.bom_row_count import split_counts as _split_counts
                _n_self, _n_buy = _split_counts(parts or [],
                                               assemblies if assemblies is not None else [])
                db_upsert_drawing(_key_db, product_name=payload["product_name"],
                                  product_no=payload["product_no"],
                                  page_count=payload["page_count"], source=source,
                                  img_dir=payload["img_dir"],
                                  part_count=_n_buy,
                                  asm_count=_n_self)
            _prof_mark("写图纸索引")
            saved_db = True
        except Exception as e:      # 落库失败不能拖垮估价，但必须留完整痕迹，不能再静默
            import traceback as _tb
            print(f"[警告] 解析结果落库失败（不影响本次估价）：{type(e).__name__}: {e}")
            print("[警告] 落库失败堆栈（误诊关键）：\n" + _tb.format_exc())
        # ★ 2026-10-20 落库自检闭环：写成功 ≠ 真进库。
        #   实测事故：26款大配饰屋(1) 解析跑完 25 帧、部件齐全，worker 报 done_key 成功，
        #   库里却 0 行 → 前端「估价信息加载失败：没有解析记录」。
        #   根因是 INSERT 静默失败（被上方 except 吞）却仍算成功。这里写后立刻回读确认，
        #   不一致就判失败并大声打日志，绝不让上层无条件打印「已落库」。
        if saved_db:
            try:
                eng = _engine()._erp_engine()
                from sqlalchemy import text
                with eng.connect() as c:
                    # 用 first() 判「行是否存在」，不用 COUNT/scalar：假引擎 / 精简驱动没有
                    # scalar() 也能跑，且我们只关心有无，不关心行数。
                    _canary = c.execute(text(
                        "SELECT 1 FROM cad_parse_result WHERE pdf_name = :k"),
                        {"k": _key_db}).first()
                if not _canary:
                    saved_db = False
                    print(f"[错误] 落库自检失败：cad_parse_result 无「{_key_db}」行 "
                          f"（写入未真正提交）→ 本次解析结果未入库")
            except Exception as e:                             # noqa: BLE001
                # 回读本身失败（连不上库 / 驱动不支持）无法确认 → 判失败并记录，绝不谎报
                saved_db = False
                print(f"[错误] 落库自检回读失败：{type(e).__name__}: {e} → 无法确认已入库")
        _prof_mark("落库自检")
        # ★ 2026-11-24：落库成功后再按 cad_parse_parts 记一版 BOM 快照。
        #   放在自检之后，避免「写失败却留下一个假版本」；版本记录失败不回滚解析结果。
        if saved_db:
            try:
                from business_logic.biz_bom_version import record_bom_version as _record_version
                _vr = _record_version(_key_db, source=source,
                                       note=("BOM 表格保存（人工修订）"
                                             if str(source or "").lower() == "manual"
                                             else "解析保存（%s）" % (source or "unknown")),
                                       eng=_engine()._erp_engine())
                if _vr.get("created"):
                    print("[BOM版本] V%s：%s" % (_vr.get("version_no"), _vr.get("msg")))
            except Exception as _bve:                      # noqa: BLE001
                print(f"[BOM版本] 记录跳过（{type(_bve).__name__}: {_bve}）")
            # ★ 2026-11-25（用户口径「步骤不能跳着点、状态存后台和数据库」）：
            #   解析落库 + 自检通过 = 第②步「AI解析」完成，进度落库；
            #   人工修订保存（source=manual）不算解析，不点第②步。
            if str(source or "").lower() != "manual":
                try:
                    from business_logic import biz_workbench_flow as _wf
                    _wf.mark(_key_db, 2)
                except Exception as _wf_e:                 # noqa: BLE001
                    print(f"[提示] 第②步进度写入跳过：{type(_wf_e).__name__}: {_wf_e}")
        _prof_mark("BOM版本")
    # 2026-10-15（用户决策：取消解析双读）：本地 parse.json 兜底写已删除 ——
    # 库是唯一事实来源；本地目录只剩图片缓存（dwg_img / pdf_img），不再写解析数据。
    try:
        print("[保存计时] db_save_parse 分段: "
              + " · ".join("%s %.2fs" % (_n, _s) for _n, _s in _prof_steps)
              + " · 合计 %.2fs" % (time.perf_counter() - _prof_t0), flush=True)
    except Exception:                                         # noqa: BLE001
        pass
    if _rl:
        try:
            _rl.event("db.save", status=("ok" if saved_db else "error"),
                      outs={"saved": bool(saved_db), "parts": len(parts or []),
                            "assemblies": len(assemblies or [])},
                      error=(None if saved_db else "落库失败或自检未通过（详见服务端 stdout）"),
                      extra={"key": str(key)[:128], "source": source})
        except Exception:                                     # noqa: BLE001
            pass
    return saved_db

def db_load_parse(key):
    """按文件名读回解析结果：命中返回 dict，未命中 / 未连库 / 表不存在 返回 None。

    2026-10-15（用户决策：取消解析双读）：只读企业库，本地 parse.json 兜底已移除 ——
    「解析历史只读取数据库」，库是唯一事实来源。requirements 随本次改版改从
    cad_parse_result.requirements_json 列读取（见 _ensure_parse_result_req_col）。

    键归一：上传名「A项目图纸.dwg」与落库键「A项目图纸」（parse_key_of 去扩展名）本应指向同一份图纸，
    这里把带/不带扩展名的变体都试一遍，避免「带扩展名存、去扩展名取」对不上。"""
    if _engine().CONFIG["erp"].get("connection") and key:
        try:
            _ensure_parse_result_req_col(_engine()._erp_engine())   # 老库补 requirements_json 列；失败仅打日志
        except Exception:
            pass
        _has_view = False
        try:
            _has_view = _ensure_parse_result_view_col(_engine()._erp_engine())
        except Exception:
            _has_view = False
        _sel_view = ", bom_view_json" if _has_view else ""
        # ★ 2026-10-12 修正：同图「带/不带扩展名」的几条记录按 updated_at **最新优先**。
        #   旧逻辑按 key_variants 顺序取第一条命中 → 早年落库的「A项目图纸.dwg」会
        #   永久遮蔽新解析落库的「A项目图纸」，界面表现为「强制解析了还是老数据」。
        _ks = _engine().key_variants(key)
        _rank = {}
        try:
            eng = _engine()._erp_engine()
            from sqlalchemy import text
            with eng.connect() as c:
                for _k in _ks:
                    try:
                        _r = c.execute(text("SELECT updated_at FROM cad_parse_result "
                                            "WHERE pdf_name = :k"), {"k": _k}).first()
                        _rank[_k] = str(_r[0] or "") if _r else ""
                    except Exception:
                        _rank[_k] = ""
        except Exception:
            pass
        for k in sorted(_ks, key=lambda x: _rank.get(x, ""), reverse=True):
            try:
                eng = _engine()._erp_engine()
                from sqlalchemy import text
                with eng.connect() as c:
                    row = c.execute(text("SELECT pdf_path, product_name, product_no, img_dir, page_count, "
                                         "parts_json, assemblies_json, source, requirements_json"
                                         + _sel_view +
                                         " FROM cad_parse_result WHERE pdf_name = :k"),
                                    {"k": k}).mappings().first()
                if not row:
                    continue
                def _j(s, d):
                    try:
                        return json.loads(s) if s else d
                    except (TypeError, ValueError):
                        return d

                # 部件明细：规范化表 cad_parse_parts 优先（真列，usage / usage_unit 可直接 SQL 查改）；
                # 回退条件用 `not parts` 而不是 `is None` —— 新表建了但这份图纸还没迁移时是 []，
                # 只判 None 会读成「0 个部件」，等于把老数据吞掉（人工存过的数据凭空消失最要命）。
                # 「用户主动删光」不会误伤：保存时 parts_json 同步写成了 []，回退读出来也是 []。
                # 注意：db_read_parse_parts 必须传「实际命中的键 k」，而非请求键 key，
                # 否则（当 key 去扩展名、记录带扩展名时）规范化表查不到 → 误回退 parts_json。
                parts = db_read_parse_parts(k)
                if not parts:
                    parts = _j(row["parts_json"], [])
                # ★ 部件用量铁律（2026-10-11）：部件一定是整数（件数口径），
                #   库里历史浮点也在读取时矫直，界面上不再出现 1.0/2.5 个部件
                _asms = _j(row["assemblies_json"], [])
                for _a in _asms:
                    if isinstance(_a, dict):
                        for _f in ("usage", "qty"):
                            try:
                                _a[_f] = int(float(_a.get(_f) or 1))
                            except (TypeError, ValueError):
                                _a[_f] = 1
                return {"pdf_name": k, "pdf_path": row["pdf_path"] or "",
                        "product_name": row["product_name"] or "", "product_no": row["product_no"] or "",
                        "img_dir": row["img_dir"] or "", "page_count": row["page_count"] or 0,
                        "parts": parts, "assemblies": _asms,
                        "source": row["source"] or "vlm",
                        "requirements": _j(row["requirements_json"], {}),
                        "bom_view": _j(row["bom_view_json"], {}) if _has_view else {}}
            except Exception:
                continue             # 该变体无记录 / 表还没建：试下一个变体
    return None

def db_delete_parse(key):
    """按文件名删除解析结果 —— ★ 2026-10-20 全闭环：7 表一并清。

    背景（实测事故）：A项目图纸 - V3 用界面删除后仍残留 —— 旧版只清解析 3 表，
    漏掉估价 2 表（quote_result / quote_result_part）+ BOM 树快照（bom_tree）
    + 状态标记（drawing_status），界面删完 /api/history 仍出条目。

    表清单（凡按 pdf_name 落数据的表全在内）：
        cad_parse_parts / cad_parse_result / drawing_master   —— 解析三件套
        quote_result / quote_result_part                      —— 估价快照
        bom_tree                                              —— BOM 树导出快照
        drawing_status                                        —— 图纸状态标记

    键变体（与 db_purge_by_stem 同口径，防「带扩展名存、去扩展名取」对不上）：
        = key / = stem（去扩展名）/ LIKE 'stem.%' / LIKE 'stem#%'（勾选子集）
    变体用精确前缀拼接，绝不误伤同前缀其它图纸（「A项目图纸」不碰「A项目图纸 - V3」）。

    返回 (db_ok, local_ok, msg)；msg 携带逐表行数便于核对。local_ok 恒 False
    （本地目录只剩图片缓存，重解析自行覆盖，保留三元组签名兼容调用方）。"""
    db_ok, local_ok = False, False
    msgs = []
    if _engine().CONFIG["erp"].get("connection") and key:
        # 键归一：入参可能带 .dwg/.dxf/.pdf 也可能不带，两种都认
        stem = os.path.splitext(str(key))[0]
        tables = ["cad_parse_parts", "cad_parse_result", "drawing_master",
                  "quote_result", "quote_result_part", "bom_tree", "drawing_status"]
        try:
            eng = _engine()._erp_engine()
            from sqlalchemy import text
            params = {"k0": key, "k1": stem, "k2": stem,
                      "sdot": stem + ".%", "shash": stem + "#%"}
            named = ":k0, :k1, :k2"
            with eng.begin() as c:
                # 先捞出命中的真实键（7 表 UNION，防变体键只在个别表存在的漏报），再逐表删
                _unions = " UNION ".join(
                    f"SELECT DISTINCT pdf_name FROM {t} "
                    f"WHERE pdf_name IN ({named}) "
                    f"   OR pdf_name LIKE :sdot OR pdf_name LIKE :shash" % ()
                    for t in tables)
                hit = c.execute(text(_unions), params).all()
                hit_keys = [r[0] for r in hit] or [key]
                detail = []
                for t in tables:
                    n = c.execute(text(
                        f"DELETE FROM {t} WHERE pdf_name IN ({named}) "
                        f"   OR pdf_name LIKE :sdot OR pdf_name LIKE :shash"),
                        params).rowcount
                    if n:
                        detail.append(f"{t}={n}")
                db_ok = True
            msgs.append("已清 %d 个键（%s）" % (len(hit_keys), "、".join(hit_keys[:4])
                                              + ("…" if len(hit_keys) > 4 else "")))
            msgs.append(" ".join(detail) if detail else "各表 0 行（可能已删过）")
        except Exception as e:
            msgs.append(f"库删除失败：{type(e).__name__}: {e}")
    msg = "删除成功" if db_ok else "未删除任何数据"
    if msgs:
        msg += "（" + "；".join(msgs) + "）"
    return db_ok, local_ok, msg

def db_purge_by_stem(stem):
    """★ 2026-10-12 用户口径：重新解析（无论是否强制/是否勾选图框）→ 先清掉该文件名
    下所有旧解析记录，再落库本次结果 ——「重解析即刷新」，旧数据绝不残留遮蔽。

    ★ 精确匹配（2026-10-13 修正）：只删**本文件**的三种键变体，绝不误伤同名前缀的
    其它图纸 ——
        · 全量 stem「A项目图纸」
        · 带扩展名「A项目图纸.dwg」/「A项目图纸.dxf」/「A项目图纸.pdf」
        · 上次勾选子集「A项目图纸#sel:z2_f13-44」
    用 `= stem OR LIKE 'stem.%' OR LIKE 'stem#%'` 而非 `LIKE 'stem%'`，
    否则「A项目图纸」会把「A项目图纸2」「001(1)」等同前缀不同文件的数据一起删光。
    库（cad_parse_result / cad_parse_parts / drawing_master）三表清。
    2026-10-15（用户决策：取消解析双读）：本地结果目录清理已移除，只清库。
    返回删掉的键列表（仅日志用）。

    ⚠ 调用方必须先确认本次解析**有部件**（识别失败 0 件不调这里），
      否则一次失败解析会把旧的好数据清光。"""
    keys = []
    if _engine().CONFIG["erp"].get("connection") and stem:
        try:
            eng = _engine()._erp_engine()
            from sqlalchemy import text
            with eng.begin() as c:
                rows = c.execute(text(
                    "SELECT pdf_name FROM cad_parse_result "
                    "WHERE pdf_name = :s OR pdf_name LIKE :sdot OR pdf_name LIKE :shash"),
                    {"s": stem, "sdot": stem + ".%", "shash": stem + "#%"}).all()
                for (k,) in rows:
                    c.execute(text("DELETE FROM cad_parse_parts WHERE pdf_name = :k"), {"k": k})
                    c.execute(text("DELETE FROM cad_parse_result WHERE pdf_name = :k"), {"k": k})
                    c.execute(text("DELETE FROM drawing_master WHERE pdf_name = :k"), {"k": k})
                    keys.append(k)
        except Exception as e:                               # noqa: BLE001
            print(f"[warn] 清旧解析记录（库）失败：{type(e).__name__}: {e}")
    if keys:
        print(f"[cad] 已清 {len(keys)} 条旧解析记录：{', '.join(keys[:6])}"
              + ("…" if len(keys) > 6 else ""))
    return keys


# ============ 2 业务规则（13 张表读写 · 幂等 / 缺表补建 / 静默降级）============
# 2026-10-15（用户决策：取消解析双读）：本节只剩数据库读写，本地 JSON 层已删。

def db_list_parse():
    """列出库里已缓存的图纸（供界面下拉选择）：
    [(pdf_name, 部件数, 来源, 更新时间, 版本, 解析人, 图纸路径, 部件数, 外购材料数), ...]

    ★ 2026-11-19：第 8/9 元素 = 部件数（自制，含部件图纸行）/ 外购材料数，
      口径 = common/bom_row_count.split_counts（与 BOM 树形表同一判据）。
      解析行读不出来时为 None，调用方退回用第 2 元素（总件数）。

    2026-10-15（用户决策：取消解析双读）：只读企业库，本地 parse.json 补充已移除 ——
    「解析历史只读取数据库」，库是唯一事实来源。
    2026-10-24（解析人）：第 6 元素 = 用户名（工号兜底），老库无列时为空串。

    键归一：同一图纸「A项目图纸」与「A项目图纸.dwg」只列一条，取部件数较多者（带扩展名优先），
    保证 UI 始终落到已打补丁 / 部件更全的那份记录，且不出现两条重复项。"""
    out = []
    if _engine().CONFIG["erp"].get("connection"):
        try:
            eng = _engine()._erp_engine()
            from sqlalchemy import text
            with eng.connect() as c:
                # ★ 2026-11-19（第二轮审查·P1）：总件数与「部件/外购材料」两个拆分数必须同源。
                #   旧写法总件数走 cad_parse_parts 的 COUNT(*)，两个拆分数却去解析
                #   cad_parse_result.parts_json 快照 —— 而 BOM 结构确认表格改 make_type
                #   只写 cad_parse_parts（不回填 parts_json）。结果：用户在表里把一行
                #   从「自制」改成「外购」，同一行「总件数」跟着变、「部件/外购材料」永远不动。
                #   现在一条 SQL 把判据要用的 3 个字段带回来（JSON_VALUE 在库里取值，
                #   不把 55 万字符的 extra_json 拖回 Python —— 首页列表本来就慢），
                #   行数与拆分同源同批。
                split_tbl = {}
                try:
                    for _pdf, _mt, _cat, _std in c.execute(text(
                            "SELECT pdf_name, make_type, "
                            "JSON_VALUE(extra_json, '$.category'), "
                            "JSON_VALUE(extra_json, '$._is_standard') "
                            "FROM cad_parse_parts "
                            "WHERE node_type IS NULL OR node_type = 'P'")).all():
                        split_tbl.setdefault(_pdf, []).append(
                            {"make_type": _mt, "category": _cat, "_is_standard": _std})
                except Exception:  # silent-by-design: 表缺失/老库无 JSON_VALUE → 行数与两个拆分数退回 parts_json 快照口径，列表照常出
                    split_tbl = {}
                cnt = {k: len(v) for k, v in split_tbl.items()}
                # ★ 2026-10-24 解析人：第 6 元素 = 用户名（工号兜底），老库无列时为空串。
                try:
                    rows = c.execute(text(
                        "SELECT r.pdf_name, r.parts_json, r.source, r.updated_at, "
                        "COALESCE(d.revision, 0), "
                        "COALESCE(NULLIF(r.parsed_by_name, ''), NULLIF(r.parsed_by_code, '')), "
                        "r.pdf_path, r.assemblies_json "
                        "FROM cad_parse_result r LEFT JOIN drawing_master d "
                        "ON d.pdf_name = r.pdf_name ORDER BY r.updated_at DESC")).all()
                except Exception:
                    try:
                        rows = [(r[0], r[1], r[2], r[3], r[4], "",
                                 r[5] if len(r) > 5 else "",
                                 (r[6] if len(r) > 6 else None))
                                for r in c.execute(text(
                            "SELECT r.pdf_name, r.parts_json, r.source, r.updated_at, "
                            "COALESCE(d.revision, 0), "
                            "r.pdf_path, r.assemblies_json "
                            "FROM cad_parse_result r LEFT JOIN drawing_master d "
                            "ON d.pdf_name = r.pdf_name ORDER BY r.updated_at DESC")).all()]
                    except Exception:
                        rows = []
            # 按 stem 归并去重：同图带/不带扩展名只留一条（部件多者优先）
            grouped = {}
            for r in rows:
                n = cnt.get(r[0])
                if n is None:
                    try:
                        n = len(json.loads(r[1])) if r[1] else 0
                    except (TypeError, ValueError):
                        n = 0
                _ppath_v = r[6] if len(r) > 6 else None
                # ★ 2026-11-19（用户口径）：列表也按「部件 / 外购材料」拆。
                #   判据唯一实现 common/bom_row_count.split_counts（与前端 isBuyRow、
                #   落库快照、解析收尾日志同源）；解析失败则留 None，界面退回显示总件数。
                _n_self = _n_buy = None
                try:
                    _aj = json.loads(r[7]) if len(r) > 7 and r[7] else []
                    if not isinstance(_aj, list):
                        _aj = []
                    _st = split_tbl.get(r[0])
                    if _st:
                        # 表口径优先（用户在确认表格里看到并改的那份）。部件图纸行不入
                        # cad_parse_parts，只存在 assemblies_json 里，所以单独补进部件数。
                        from common.bom_row_count import split_counts_from_flat as _scf
                        _flat_self, _n_buy = _scf(_st)
                        _n_self = _flat_self + len(_aj)
                    else:
                        _pj = json.loads(r[1]) if r[1] else []
                        if isinstance(_pj, list):
                            from common.bom_row_count import split_counts as _split_counts
                            _n_self, _n_buy = _split_counts(_pj, _aj)
                except (TypeError, ValueError):   # silent-by-design: 明细读坏了只是列表少两个数字，退回显示总件数
                    _n_self = _n_buy = None
                cand = (r[0], n, r[2] or "vlm", str(r[3] or ""), int(r[4] or 0),
                        (str(r[5]) if len(r) > 5 else ""),
                        ("" if _ppath_v is None else str(_ppath_v)),
                        _n_self, _n_buy)
                stem = os.path.splitext(str(r[0]))[0]
                cur = grouped.get(stem)
                if cur is None or _engine()._better_record(cand, cur):
                    grouped[stem] = cand
            out = list(grouped.values())
        except Exception:                                    # silent-by-design: 记录归并失败按空结果返回，列表仍可展示
            pass
    return out

def db_read_materials():
    eng = _engine()._erp_engine()
    with eng.connect() as c:
        from sqlalchemy import text
        return [dict(match_key=r[0], name=r[1],
                    density=(float(r[2]) if r[2] is not None else None),
                    price=float(r[3]), price_unit=r[4], category=r[5],
                    usage_unit=r[6], purchase_unit=r[7],
                    conv_factor=(float(r[8]) if r[8] is not None else ""))
                for r in c.execute(text(
                    "SELECT mm.match_key, mm.name, mm.density, mm.price, mm.price_unit, mm.category, "
                    "mm.usage_unit, mm.purchase_unit, uc.factor "
                    "FROM material_master mm "
                    "LEFT JOIN unit_conversion uc "
                    "  ON uc.material_key = mm.match_key "
                    " AND uc.from_unit = mm.usage_unit "
                    " AND uc.to_unit = mm.purchase_unit"))]

def db_read_conversions():
    eng = _engine()._erp_engine()
    with eng.connect() as c:
        from sqlalchemy import text
        return [dict(material_key=r[0], from_unit=r[1], to_unit=r[2], factor=float(r[3]),
                    dimension=r[4], round_up=int(r[5] or 0), note=r[6])
                for r in c.execute(text(
                    "SELECT material_key, from_unit, to_unit, factor, dimension, round_up, note "
                    "FROM unit_conversion"))]

def db_read_routing():
    eng = _engine()._erp_engine()
    with eng.connect() as c:
        from sqlalchemy import text
        return [dict(owner_code=r[0], owner_type=r[1], proc_name=r[2],
                    price=float(r[3]), price_unit=r[4],
                    hours=float(r[5]) if len(r) > 5 and r[5] is not None else 0.0)
                for r in c.execute(text(
                    "SELECT m.owner_code, m.owner_type, d.proc_name, d.unit_price, d.price_unit, d.std_hours "
                    "FROM routing_master m JOIN routing_detail d ON d.routing_code = m.routing_code"))]


# ============ 3 核心计算（引用数据全量应用）============

def db_apply_materials(rows):
    # ★ 2026-11-07 架构审计（P0 数据丢失）：本函数是「全量覆盖」，末尾
    #   `DELETE ... WHERE match_key IN (old - cur)`；空 rows 时 cur=∅ → 删光
    #   material_master。即便端点层已拦，引擎层也必须自带防线（兼容入口 /
    #   脚本 / 将来新调用方都能绕过端点）。
    if not rows:
        raise ValueError("拒绝空提交：db_apply_materials 是全量覆盖，空 rows 会清空 material_master")
    eng = _engine()._erp_engine()
    cur = {(r.get("match_key") or r.get("key")) for r in rows}
    with eng.begin() as c:
        from sqlalchemy import text
        # ★ 2026-11-23：ERP 同步进来的材料（material_code == match_key）不计入「可删除」集合，
        #   否则物料库页保存一次就把 12 万条 ERP 材料全删（全量覆盖语义只该管人工维护的行）。
        old = set()
        for _mk, _mc in c.execute(text("SELECT match_key, material_code FROM material_master")):
            if _mk and (_mc or "").strip() and str(_mc).strip() == str(_mk).strip():
                continue
            old.add(_mk)
        old_units = {(row[0], row[1], row[2])
                     for row in c.execute(text("SELECT material_key, from_unit, to_unit FROM unit_conversion"))}
        for r in rows:
            mk = r.get("match_key") or r.get("key")
            _engine()._upsert_material(c, r, mk in old)
            # 物料库「换算系数」列 → 自动同步到 unit_conversion（前端无需单独维护换算表）
            fac = r.get("conv_factor")
            try:
                fac = float(fac) if fac not in (None, "", 0) else None
            except (TypeError, ValueError):                  # silent-by-design: 换算系数非数字按缺省处理
                fac = None
            if fac and fac > 0:
                uu = str(r.get("usage_unit") or "").strip() or "kg"
                pu = str(r.get("purchase_unit") or "").strip() or uu
                if uu and pu and uu != pu:
                    _engine()._upsert_conversion(c, {"material_key": mk, "from_unit": uu, "to_unit": pu,
                                           "factor": fac, "dimension": _engine().dim_of(pu) or _engine().dim_of(uu) or None,
                                           "round_up": 0, "note": "物料库换算系数自动同步"},
                                      (mk, uu, pu) in old_units)
        for mk in (old - cur):
            c.execute(text("DELETE FROM material_master WHERE match_key=:k"), {"k": mk})
            # ★ 2026-11-19（第二轮审查）：unit_conversion 只有主键、没有外键，旧写法只删主档
            #   → 换算行留在库里变成读不到也没人清的孤儿（实测 196 行里 31 行的 material_key
            #   在 material_master.match_key 里找不到）。删主档时按 match_key 同批删换算行；
            #   按 material_code/fid 建的键不在这里动（那是另一套键口径的历史数据，
            #   删它会丢真实换算系数，需要单独判断清洗）。
            c.execute(text("DELETE FROM unit_conversion WHERE material_key=:k"), {"k": mk})

def db_apply_conversions(rows):
    if not rows:
        raise ValueError("拒绝空提交：db_apply_conversions 是全量覆盖，空 rows 会清空 unit_conversion")
    eng = _engine()._erp_engine()
    cur = {(r["material_key"], r["from_unit"], r["to_unit"]) for r in rows}
    with eng.begin() as c:
        from sqlalchemy import text
        old = {(row[0], row[1], row[2])
               for row in c.execute(text("SELECT material_key, from_unit, to_unit FROM unit_conversion"))}
        for r in rows:
            _engine()._upsert_conversion(c, r, (r["material_key"], r["from_unit"], r["to_unit"]) in old)
        for key in (old - cur):
            c.execute(text("DELETE FROM unit_conversion "
                           "WHERE material_key=:mk AND from_unit=:fu AND to_unit=:tu"),
                      {"mk": key[0], "fu": key[1], "tu": key[2]})

def db_apply_routing(rows):
    if not rows:
        raise ValueError("拒绝空提交：db_apply_routing 是全量覆盖，空 rows 会清空 routing_master/detail")
    eng = _engine()._erp_engine()
    new_groups = {}
    for r in rows:
        new_groups.setdefault((r["owner_code"], r["owner_type"]), []).append(r)
    # 运行期自愈：首次写入前把 routing 三列自检加宽到 256（见 db_seed.ensure_routing_wide_columns）。
    # 放在事务外单独执行，避免被后续 INSERT/DELETE 的回滚连带撤掉。
    try:
        from common import db_seed as _seed
        _seed.ensure_routing_wide_columns(eng)
    except Exception as _e:           # noqa: BLE001
        print(f"[迁移][警告] routing 列加宽自检失败（已跳过）：{type(_e).__name__}: {str(_e)[:160]}")
    with eng.begin() as c:
        from sqlalchemy import text
        old_groups = [(row[0], row[1])
                      for row in c.execute(text("SELECT owner_code, owner_type FROM routing_master"))]
        for (oc, ot) in old_groups:
            if (oc, ot) not in new_groups:           # 整组被删
                rc = _engine()._routing_code(ot, oc)
                c.execute(text("DELETE FROM routing_detail WHERE routing_code=:rc"), {"rc": rc})
                c.execute(text("DELETE FROM routing_master WHERE routing_code=:rc"), {"rc": rc})
        for (oc, ot), procs in new_groups.items():
            rc = _engine()._routing_code(ot, oc)
            if c.execute(text("SELECT 1 FROM routing_master WHERE routing_code=:rc"), {"rc": rc}).first():
                c.execute(text("UPDATE routing_master SET owner_code=:oc, owner_type=:ot WHERE routing_code=:rc"),
                          {"oc": oc, "ot": ot, "rc": rc})
            else:
                c.execute(text("INSERT INTO routing_master (routing_code, owner_code, owner_type) "
                               "VALUES (:rc, :oc, :ot)"), {"rc": rc, "oc": oc, "ot": ot})
            c.execute(text("DELETE FROM routing_detail WHERE routing_code=:rc"), {"rc": rc})
            # 一个路由组下的多道工序一次性批次写入（替代逐条 INSERT 的 N+1）
            if procs:
                c.execute(
                    text("INSERT INTO routing_detail "
                         "(routing_code, seq, proc_name, unit_price, std_hours, price_unit) "
                         "VALUES (:rc, :seq, :pn, :up, :sh, :pu)"),
                    [{"rc": rc, "seq": i, "pn": p["proc_name"],
                      "up": float(p["price"]), "pu": p["price_unit"],
                      "sh": float(p.get("hours", 0.0) or 0.0)}
                     for i, p in enumerate(procs, 1)])


# ============ 4 输出（DDL / 灌数 SQL 导出）============

def current_data():
    """归一化当前主数据，统一键名（match_key / material_key / owner_code…）。"""
    if _engine().CONFIG["erp"].get("connection"):
        mats = db_read_materials(); units = db_read_conversions(); routes = db_read_routing()
    else:
        mats = _engine().CONFIG.get("seed_materials", []); units = _engine().CONFIG.get("unit_conversion", []); routes = _engine().CONFIG.get("seed_routing", [])
    nmats = []
    for r in mats:
        mk = r.get("match_key") or r.get("key")
        if not mk:
            continue
        nmats.append(dict(match_key=mk, name=r.get("name", mk),
                          density=r.get("density"), price=float(r.get("price", 0.0)),
                          usage_unit=r.get("usage_unit", "kg"),
                          purchase_unit=r.get("purchase_unit") or r.get("usage_unit", "kg"),
                          category=r.get("category", "")))
    nunits = [dict(material_key=r.get("material_key", "*"),
                  from_unit=r.get("from_unit"), to_unit=r.get("to_unit"),
                  factor=float(r.get("factor", 0.0)),
                  round_up=int(r.get("round_up", 0) or 0), note=r.get("note", "")) for r in units]
    nroutes = [dict(owner_code=r.get("owner_code", "*"), owner_type=r.get("owner_type", "product"),
                    proc_name=r.get("proc_name"), price=float(r.get("price", 0.0)),
                    hours=float(r.get("hours", 0.0) or 0.0),
                    price_unit=r.get("price_unit", "piece")) for r in routes]
    return nmats, nunits, nroutes

def dump_ddl():
    """返回建表 DDL（读同目录 schema.sql，MySQL 语法，可直接在真实库执行）。"""
    p = _engine()._find_schema_sql()
    if not p:
        return "-- schema.sql 未找到：建表语句请以 schema.sql 为准\n"
    with open(p, "r", encoding="utf-8") as f:
        return f.read()

def dump_inserts():
    """返回当前主数据的 INSERT 语句（连库读库 / 否则读种子），可直接执行。"""
    mats, units, routes = current_data()
    L = ["-- ===== 物料主数据 material_master ====="]
    for m in mats:
        d = "NULL" if m["density"] is None else str(m["density"])
        L.append("INSERT INTO material_master "
                 "(material_code, match_key, name, density, price, price_unit, category, usage_unit, purchase_unit) VALUES ("
                 f"{_engine()._q('')}, {_engine()._q(m['match_key'])}, {_engine()._q(m['name'])}, {d}, {m['price']}, "
                 f"{_engine()._q(m['purchase_unit'])}, {_engine()._q(m['category'])}, {_engine()._q(m['usage_unit'])}, {_engine()._q(m['purchase_unit'])});")
    L.append("")
    L.append("-- ===== 单位换算 unit_conversion =====")
    for u in units:
        dim = u.get("dimension") or _engine().dim_of(u["to_unit"]) or _engine().dim_of(u["from_unit"]) or None
        dim_sql = "NULL" if dim is None else _engine()._q(dim)
        L.append("INSERT INTO unit_conversion "
                 "(material_key, from_unit, to_unit, factor, dimension, round_up, note) VALUES ("
                 f"{_engine()._q(u['material_key'])}, {_engine()._q(u['from_unit'])}, {_engine()._q(u['to_unit'])}, {u['factor']}, "
                 f"{dim_sql}, {u['round_up']}, {_engine()._q(u['note'])});")
    L.append("")
    L.append("-- ===== 工艺路线 routing_master + routing_detail（主辅表）=====")
    groups = {}
    for r in routes:
        groups.setdefault((r["owner_code"], r["owner_type"]), []).append(r)
    for (oc, ot), procs in groups.items():
        rc = _engine()._routing_code(ot, oc)
        L.append(f"INSERT INTO routing_master (routing_code, owner_code, owner_type) VALUES ({_engine()._q(rc)}, {_engine()._q(oc)}, {_engine()._q(ot)});")
        for i, p in enumerate(procs, 1):
            L.append(f"INSERT INTO routing_detail "
                     f"(routing_code, seq, proc_name, unit_price, std_hours, price_unit) VALUES ("
                     f"{_engine()._q(rc)}, {i}, {_engine()._q(p['proc_name'])}, {p['price']}, {p.get('hours', 0.0)}, "
                     f"{_engine()._q(p['price_unit'])});")
    return "\n".join(L)
