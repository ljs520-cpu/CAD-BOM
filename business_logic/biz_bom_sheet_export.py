# -*- coding: utf-8 -*-
"""BOM 树状表落库 + 导出（2026-10-06 新增）。

为什么单独一张表
----------------
之前解析结果只落在 `cad_parse_parts`（**扁平**部件明细），树状结构是每次打开页面时
由 `build_tree()` 临时算出来的：
  · 人工在界面上确认过的层级 / 金额 **没有存档**，换台机器打开就回到解析原始状态；
  · 「确认后的 BOM」拿不到一个可审计的快照，导出 Excel 也只能是「当前内存里的树」；
  · 报价虽然落了库（quote_result），但它只有总数，看不到是哪棵树算出来的。

现在新增 **bom_tree**：把「确认下来」的那棵树整棵拍平存库 ——
  产品 / 部件 / **工序独立成行**，带 层级 L1~L6、parent、材料费、加工费、小计、
  确认人与确认时间。文件名(pdf_name) 仍是全局唯一键，与 quote / cad_parse_* 对齐。

★ 2026-11-05 新增两列（用户口径）：
  · `level_path` NVARCHAR(32) —— 结构层级号，存图面看到的 **"1" / "1.1" / "1.1.1"**
    （与前端层级徽标、Excel 分层 BOM 同源，统一由 _assign_level_path 打号）。
    与老列 `level`(INT) 分工：level = 视觉缩进深度；level_path = 结构编号。
  · `goods_type` INT —— 货品类型。★★ 2026-11-06 用户改口径：
    **0=项目 / 1=产品 / 2=材料 / 3=部件 / 4=设备 / 5=工模具 / 6=刀具 /
    7=板件 / 8=自定义 / 9=门板自定义 / 10=工序**（唯一事实源 common/bom_type_dict.py）。
    旧版（2026-11-05）是 0项目/1产品/2部件/3材料 —— **2 与 3 正好相反**，
    历史数据已按 migrate_legacy_code() 全量重算；工序行另按 node_type 统一置 10。
    ⚠️ 0项目 / 10工序 / 4~9 是本项目扩展，发数夫 ERP 前必须去掉；1~3 现已与
       ERP fGoodsType（1产品/2材料/3部件）对齐。
    自制板件 / 自制门板按用户口径一律归 **3=部件**，不自动判 7/9（不猜）。
    ★ 工序行固定 **10=工序**，不再沿用宿主码；ERP 推送侧另有拦截（工序不建档）。
    映射见 goods_type_of()。

用法（单一事实来源，别在别处再拼一遍行）：
    rows = build_rows(product)          # 树 → 行为列表
    save_tree(key, rows, actor="张三")   # 覆盖写（同文件名先删后插，幂等）
    load_tree(key)                      # 读回（含确认状态）
"""
# --- 七区归类（2026-10-15）：真实实现已迁至 business_logic/biz_bom_sheet_export.py ---
import os as _zone_os, sys as _zone_sys
_zone_root = _zone_os.path.dirname(_zone_os.path.dirname(_zone_os.path.abspath(__file__)))
if _zone_root not in _zone_sys.path:
    _zone_sys.path.insert(0, _zone_root)

import datetime as dt
import os
import re
import uuid

from sqlalchemy import text as _sqltext

from common.db_common import engine
from common.generic_decorator import db_session
from backend.bom_master_data import clean_material_name  # ★ 材质字段清洗：本地存纯中文
# ★ 2026-11-06 货品类型唯一事实源（1产品/2材料/3部件/…/9门板自定义，0项目）
from common.num_parse import money2 as _money2
from common.bom_type_dict import (
    GOODS_TYPE_LABEL as _BTD_LABEL,
    GT_PROJECT, GT_PRODUCT, GT_MATERIAL, GT_PART, GT_PROCESS, infer_goods_type,
)

TABLE = "bom_tree"

# 一张图最多存多少行（防异常数据把表撑爆）
MAX_ROWS = 5000

_DDL = (
    "CREATE TABLE bom_tree ("
    # ★ 2026-11-28 补全全新库 DDL：id 是 parent_id 的父指针锚点，
    #   历史库靠手工加列；DDL 不建会导致全新库 parent_id 永远无法回填。
    " id BIGINT IDENTITY(1,1) NOT NULL,"
    " pdf_name NVARCHAR(255) NOT NULL,"
    " seq INT NOT NULL,"
    " level INT NULL,"
    # ★ 2026-11-05 结构层级号（用户口径「层级存图片里面的 1.1」）：
    #   "1" / "1.1" / "1.1.1" 点分层级，与前端徽标、Excel 分层 BOM 完全同源
    #   （由 biz_bom_tree_build._assign_level_path 统一打号）。
    #   与 level(INT) 的区别：level 是**视觉缩进深度**，level_path 是**结构编号**；
    #   ★ 工序行**留空**（工序不是结构节点，给它编同一个号会让同号在表里出现两行、
    #     层级统计失真）；工序行的 goods_type 固定 10=工序。
    " level_path NVARCHAR(32) NULL,"
    # ★ 2026-11-06 货品类型数值码（用户口径）：
    #   0项目 1产品 2材料 3部件 4设备 5工模具 6刀具 7板件 8自定义 9门板自定义 10工序
    #   见 common/bom_type_dict.py（唯一事实源）。0项目/10工序 本项目特有，发 ERP 前去掉。
    " goods_type INT NULL,"
    " node_type NVARCHAR(16) NULL,"
    " parent NVARCHAR(255) NULL,"
    " part_no NVARCHAR(64) NULL,"
    # ★ 2026-11-14 来源图号（图纸图号；缺号留空，绝不拿 part_no 顶）
    " drawing_no NVARCHAR(128) NULL,"
    " name NVARCHAR(255) NULL,"
    " spec NVARCHAR(255) NULL,"
    " part_type NVARCHAR(64) NULL,"
    " material NVARCHAR(64) NULL,"
    " shape NVARCHAR(64) NULL,"
    # ★ 2026-11-05 补漏：make_type 一直在 COLS 里（自制/外购），但 _DDL 从来没建过这一列 ——
    #   老库是靠历史手工加列才有的；全新库建表后 save_tree 直接报「列名无效」。
    " make_type NVARCHAR(16) NULL,"
    " qty DECIMAL(18,4) NULL,"
    " net_kg DECIMAL(18,4) NULL,"
    " gross_kg DECIMAL(18,4) NULL,"
    " usage DECIMAL(18,6) NULL,"
    " usage_unit NVARCHAR(16) NULL,"
    " mat_cost DECIMAL(18,2) NULL,"
    " proc_name NVARCHAR(128) NULL,"
    # ★ 2026-11-28（用户口径「字段直接存库、后端读取返回」）：
    #   工序行把 ERP 工序代号/制程代号/制程类别落库，供统计投影/导出/查询直接读取；
    #   完整的工序汇总另见 backend/bom_proc_summary（按签名持久化）。
    " proc_code NVARCHAR(64) NULL,"
    " mr_code NVARCHAR(64) NULL,"
    " process_category NVARCHAR(64) NULL,"
    " proc_times DECIMAL(18,2) NULL,"
    # ★ 2026-11-28：工序行是否参与页面「工序汇总」。
    #   树表保留原始工序行，同时把展示口径落成标志；当前汇总首次仍按
    #   display_procs 计算（口径更细），随后写 bom_proc_summary。
    " is_display_proc BIT NULL,"
    " proc_price DECIMAL(18,4) NULL,"
    " proc_hours DECIMAL(18,4) NULL,"
    " labor_cost DECIMAL(18,2) NULL,"
    " subtotal DECIMAL(18,2) NULL,"
    " formula NVARCHAR(500) NULL,"
    " tech_requirement NVARCHAR(1000) NULL,"
    " process_requirement NVARCHAR(1000) NULL,"
    " confirmed BIT NOT NULL DEFAULT 0,"
    " confirmed_at DATETIME NULL,"
    " confirmed_by NVARCHAR(64) NULL,"
    " updated_at DATETIME NULL,"
    " fid NVARCHAR(64) NULL,"
    # ★ 2026-11-28 补全全新库 DDL：WRITE_COLS 一直写这两列，但 DDL 没建，
    #   老库靠手工加列；全新库 save_tree 会报「erp_code 列名无效」。
    " erp_code NVARCHAR(64) NULL,"
    " parent_erp_code NVARCHAR(64) NULL,"
    # ★ 2026-11-28：与运行库对齐（历史库已有，DDL 原先漏建）
    " created_at DATETIME NULL DEFAULT GETDATE(),"
    # ★ 2026-11-06 父阶行 id（用户口径「我加了 id 本身 id，fid 为父阶 id 来搭建上下级」）：
    #   新增独立列存**父行的 id**，父子关系显式化，不必每次靠 level_path 现推。
    #   ★ 不复用 fid：fid 是物料主档对齐键（唯一索引 uq_bom_tree_fid(pdf_name,fid)），
    #     同一父阶下多个子件会让 fid 相等 → 直接撞唯一约束，语义也完全不同。
    #   ★ 为什么用 id 而不是 self-reference 到 seq：id 是 IDENTITY，行删除重建后
    #     seq 会重排而 id 不会，父指针更稳；但 bom_tree **整图重存**（DELETE+INSERT），
    #     所以 parent_id 每次落库时按「本图内 level_path → 本图新 id」现场回填，
    #     不跨次引用（跨次引用会悬空）。读取端优先 level_path、parent_id 作交叉校验。
    #   NULL = 顶层（project 行 / 工序行没有父阶指针）。
    " parent_id BIGINT NULL,"
    # ★ 2026-11-05 补漏：sort_code（ERP 分类编号 goods_sort.fsortcode）在 COLS 里，
    #   但 _DDL 从没建过 —— 老库靠历史手工加列，全新库建表后 INSERT 必报「列名无效」。
    " sort_code NVARCHAR(16) NULL,"
    " CONSTRAINT PK_bom_tree PRIMARY KEY (pdf_name, seq))"
)

# ★ 2026-10-26：fid = 每行唯一不可重复主键（前端不可见）。
#   fid 仅用于后端定位/审计/ERP 关联，绝不进入 COLS（= 读回前端展示的列），
#   故前端永远拿不到 fid。WRITE_COLS 在 COLS 基础上加 fid，仅用于落库写入。
# ★ 2026-11-06 口径统一（用户实报「外购材料的 fid 得取物料库的 fid 和 ERP 编号，
#   补全和产生数据时保持一致」）：fid **不再**在这里 uuid4 乱生成 —— 唯一发源地是
#   common/material_fid.py（fid = LEFT(material_master.match_key,40)，匹配不到就新建
#   主档行）。本表因有唯一索引 uq_bom_tree_fid，同物料多行由 fid_for_tree_row()
#   追加 #seq 后缀（首行仍是纯物料 fid，可与主档直接对齐）。_new_fid() 只留作
#   「物料根本判不出」时的最后兜底，不给正常行用。
COLS = ("pdf_name", "seq", "level", "level_path", "goods_type", "node_type",
        "parent", "part_no", "drawing_no", "name", "spec",
        "part_type", "material", "shape", "make_type", "qty", "net_kg", "gross_kg", "usage", "usage_unit",
        "mat_cost", "proc_name", "proc_code", "mr_code", "process_category",
        "proc_times", "proc_price", "proc_hours", "is_display_proc",
        "labor_cost", "subtotal", "formula", "tech_requirement", "process_requirement",
        "confirmed", "confirmed_at",
        "confirmed_by", "updated_at",
        "sort_code")                                    # ERP 分类编号（goods_sort.fsortcode）

# 落库写入列（含 fid/erp_code/parent_erp_code；前端不可见）
WRITE_COLS = COLS + ("fid", "erp_code", "parent_erp_code")


def _new_fid():
    """最后兜底用的随机 fid（uuid4 32 位十六进制）。

    ★ 2026-11-06：正常行**不该**走到这里 —— fid 的唯一发源地是
      common/material_fid.py（物料主档发号）。这里只服务「物料完全判不出、
      又必须给 bom_tree 一个非空唯一值」的极端行，避免唯一索引写入失败。
    """
    return uuid.uuid4().hex


def _fid_for(row, used, seq):
    """bom_tree 行 fid：走物料主档（同图重复物料自动加 #seq 后缀）。

    used：本图已用 fid 集合；seq：该行在本图的序号（做后缀区分用）。
    物料判不出 → 返回空串，由调用方决定是否兜底随机值。
    """
    try:
        from common.material_fid import fid_index
        return fid_index().fid_for_tree_row(row, seq=seq, used=used)
    except Exception:                                            # noqa: BLE001
        return ""


def _ensure_proc_stat_index():
    """工序统计覆盖索引：按 pdf + 节点类型 + 工序名聚合，避免回表。

    ★ 2026-11-28：统计页改为直接读 bom_tree 的工序行后，这条查询是热路径。
      INCLUDE 带上聚合/展示字段（宿主部件 parent、次数、金额、工序元数据），
      SQL Server 可只走索引完成 GROUP BY。
    """
    try:
        @db_session(begin=True)
        def _run(conn=None):
            _old = conn.execute(_sqltext(
                "SELECT 1 FROM sys.indexes "
                "WHERE name='ix_bom_tree_proc_stat' "
                "AND object_id=OBJECT_ID('" + TABLE + "')")).first()
            if _old:
                conn.execute(_sqltext(
                    "DROP INDEX ix_bom_tree_proc_stat ON " + TABLE))
            _exists = conn.execute(_sqltext(
                "SELECT 1 FROM sys.indexes "
                "WHERE name='ix_bom_tree_proc_display' "
                "AND object_id=OBJECT_ID('" + TABLE + "')")).first()
            if _exists:
                return
            conn.execute(_sqltext(
                "CREATE INDEX ix_bom_tree_proc_display ON " + TABLE +
                "(pdf_name, node_type, is_display_proc, proc_name) "
                "INCLUDE (parent, proc_times, labor_cost, "
                "proc_code, mr_code, process_category)"))
        _run()
        return True
    except Exception:                                            # noqa: BLE001
        return False


def _ensure_erp_code_index():
    """ERP 编码查询索引（历史库已有，全新库 DDL 需要补建）。"""
    try:
        @db_session(begin=True)
        def _run(conn=None):
            if conn.execute(_sqltext(
                "SELECT 1 FROM sys.indexes "
                "WHERE name='ix_bom_erp_code' "
                "AND object_id=OBJECT_ID('" + TABLE + "')")).first():
                return
            conn.execute(_sqltext(
                "CREATE INDEX ix_bom_erp_code ON " + TABLE + "(erp_code)"))
        _run()
        return True
    except Exception:                                            # noqa: BLE001
        return False


def ensure_table():
    """幂等建表：已有则跳过；已存在但缺列则增量 ALTER 补齐（不删数据、不重建）。
    ★ 2026-10-13：新增 技术要求/工艺要求 两列。老库（已建表但无这两列）必须能平滑加上，
      否则 save_tree 按新 COLS 插这两列会炸。这里用 INFORMATION_SCHEMA 探明已有列，
      只 ALTER 缺失的列（SQL Server 语法）。
    ★ 2026-10-21：新增 part_type（构件/板件类型）列 —— 用户口径「BOM 树形表要加个类型，
      而不是把材质覆盖」。老库同样走增量 ALTER。"""
    try:
        from sqlalchemy import inspect as _sa_inspect
        insp = _sa_inspect(engine())
        existing = set(insp.get_table_names())
        if TABLE not in existing:
            @db_session(begin=True)
            def _run(conn=None):
                conn.execute(_sqltext(_DDL))
            _run()
            _ensure_proc_stat_index()
            _ensure_erp_code_index()
            return True

        # ---- 增量迁移：补齐缺失列 ----
        _new_cols = {"tech_requirement": "NVARCHAR(1000)",
                     "process_requirement": "NVARCHAR(1000)",
                     # ★ 2026-10-21 类型列（方管/PLY18/银镜/木饰面…），与 material 分列
                     "part_type": "NVARCHAR(64)",
                     # ★ 2026-10-26 fid：每行唯一不可重复主键（前端不可见）
                     "fid": "NVARCHAR(64)",
                     # ★ 2026-11-05 结构层级号 "1"/"1.1"/"1.1.1"
                     "level_path": "NVARCHAR(32)",
                     # ★ 2026-11-06 货品类型 0项目/1产品/2材料/3部件/…/9门板自定义
                     "goods_type": "INT",
                     # ★ 2026-11-05 补漏：make_type（自制/外购）老库可能也有缺的
                     "make_type": "NVARCHAR(16)",
                     # ★ 2026-11-05 ERP 分类编号（goods_sort.fsortcode），COLS 里有但迁移漏了
                     "sort_code": "NVARCHAR(16)",
                     # ★ 2026-11-06 父阶行 id（显式父子关系，见 _DDL 注释）
                     "parent_id": "BIGINT",
                     # ★ 2026-11-14 来源图号：库里必须存真图号，否则重新打开记录（从
                     #   bom_tree 表读）时图号列永远是空 —— 节点带号只解决了当次渲染。
                     "drawing_no": "NVARCHAR(128)",
                     # ★ 2026-11-28：工序 ERP 元数据随行持久化，统计直接读表
                     "proc_code": "NVARCHAR(64)",
                     "mr_code": "NVARCHAR(64)",
                     "process_category": "NVARCHAR(64)",
                     "is_display_proc": "BIT",
                     # ★ 2026-11-28：WRITE_COLS 必写但 DDL 历史漏建
                     "erp_code": "NVARCHAR(64)",
                     "parent_erp_code": "NVARCHAR(64)",
                     "created_at": "DATETIME"}
        try:
            _cols = {c["name"] for c in insp.get_columns(TABLE)}
        except Exception:                                        # noqa: BLE001
            _cols = set()
        _missing = {c: t for c, t in _new_cols.items() if c not in _cols}
        if _missing:
            @db_session(begin=True)
            def _mig(conn=None):
                for c, t in _missing.items():
                    conn.execute(_sqltext(
                        f"ALTER TABLE {TABLE} ADD {c} {t} NULL"))
            _mig()
        # ★ 2026-10-26：老库已有行补 fid（服务端 NEWID 保证唯一），并建唯一索引防重复。
        #   放在迁移后同一事务外，失败不影响主流程（新写的数据 build_rows 自带 fid）。
        # ★★ 2026-11-06 索引口径修正（重要）：
        #   旧定义 `CREATE UNIQUE INDEX uq_bom_tree_fid ON bom_tree(fid)` 是 **fid 单列
        #   全表唯一** —— 而同一物料（如同一块 316L 板）出现在多张图里是常态（实测 10 张
        #   图里 5 组物料跨图重复），全表唯一就逼得除第一张图外所有图的行只能带 `#seq`
        #   后缀 → `bom_tree.fid` 永远不等于 `material_master.fid`，「共用一套 fid」失效。
        #   正确粒度是 **`(pdf_name, fid)`**：与主键 `(pdf_name, seq)` 同构 ——
        #   一张图内同一物料仍只能出现一次（防同图重复行），跨图则允许复用同一物料 fid。
        try:
            @db_session(begin=True)
            def _fid_backfill(conn=None):
                conn.execute(_sqltext(
                    f"UPDATE {TABLE} SET fid = CONVERT(NVARCHAR(64), NEWID()) "
                    f"WHERE fid IS NULL OR fid = ''"))
                # ★ 2026-11-27 性能：旧版每次 ensure 都无条件 DROP + CREATE 唯一索引，
                #   实测 bom_tree 上万行时单次 DROP INDEX = 3.43s，每次导出/结构树请求
                #   都白付一遍。改为先读 sys.index_columns 比对现有定义，只在缺失或
                #   列不符（老库单列 fid）时才重建 —— 稳态 0 次 DDL。
                _exist_cols = [r[0] for r in conn.execute(_sqltext(
                    "SELECT c.name FROM sys.index_columns ic "
                    "JOIN sys.columns c ON c.object_id = ic.object_id "
                    "     AND c.column_id = ic.column_id "
                    "WHERE ic.object_id = OBJECT_ID('" + TABLE + "') "
                    "  AND ic.index_id = (SELECT index_id FROM sys.indexes "
                    "      WHERE name='uq_bom_tree_fid' "
                    "        AND object_id = OBJECT_ID('" + TABLE + "')) "
                    "ORDER BY ic.key_ordinal")).fetchall()]
                if _exist_cols == ["pdf_name", "fid"]:
                    return
                # 旧索引（单列 fid）若存在必须先删，否则跨图同物料仍会被挡
                conn.execute(_sqltext(
                    "IF EXISTS (SELECT 1 FROM sys.indexes WHERE name='uq_bom_tree_fid' "
                    "AND object_id=OBJECT_ID('" + TABLE + "')) "
                    "DROP INDEX uq_bom_tree_fid ON " + TABLE))
                conn.execute(_sqltext(
                    f"IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name='uq_bom_tree_fid') "
                    f"CREATE UNIQUE INDEX uq_bom_tree_fid ON {TABLE}(pdf_name, fid)"))
            _fid_backfill()
        except Exception:                                        # noqa: BLE001
            pass
        # ★ 2026-11-06 存量回填 parent_id（用户口径「fid 为父阶 id 来搭建上下级」）。
        #   新存/重存的图在 save_tree 里已回填；这里补**历史存量**（那些从没重存过的图），
        #   否则推送端只有重存过的图才走得上 parent_id 这条更直接的父子链路。
        #   幂等：只更新 parent_id 仍为空、且 level_path 表明它确实有父阶的结构行。
        try:
            @db_session(begin=True)
            def _pid_backfill(conn=None):
                conn.execute(_sqltext(
                    "UPDATE c SET c.parent_id = p.id "
                    "FROM " + TABLE + " c "
                    "JOIN " + TABLE + " p "
                    "  ON p.pdf_name = c.pdf_name "
                    " AND p.level_path = LEFT(c.level_path, "
                    "      LEN(c.level_path) - CHARINDEX('.', REVERSE(c.level_path))) "
                    "WHERE c.parent_id IS NULL "
                    "  AND ISNULL(c.level_path, '') <> '' "
                    "  AND CHARINDEX('.', c.level_path) > 0"))
            _pid_backfill()
        except Exception:                                        # noqa: BLE001
            pass
        _ensure_proc_stat_index()
        _ensure_erp_code_index()
        return True
    except Exception:                                            # noqa: BLE001
        return False


# ============ 树 → 行 ============
def _s(v, n=255):
    return ("" if v is None else str(v))[:n]


def _f(v):
    if v in (None, ""):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ★ 2026-11-06 货品类型数值码（用户口径，落 bom_tree.goods_type）：
#   0=项目 1=产品 2=材料 3=部件 4=设备 5=工模具 6=刀具 7=板件 8=自定义
#   9=门板自定义 10=工序
#   ★ 唯一事实源在 common/bom_type_dict.py，这里 re-export（测试/调用方按 be.GOODS_TYPE_LABEL 读）。
#   ★ 相对 2026-11-05 旧版 2/3 互换（旧 2=部件 / 3=材料）——历史数据已全量重算。
#   ⚠️ 0项目 / 10工序 / 4~9 是本项目扩展，不能直传数夫 ERP；1~3 已与 fGoodsType 对齐。
GOODS_TYPE_LABEL = dict(_BTD_LABEL)


def goods_type_of(ntype, category=""):
    """行身份 → 货品类型数值码（只输出 0/1/2/3/10，4~9 交人工归类，绝不猜）。

    ★ 材料行在树里 **type 仍是 "part"**，只有 category=="材料" 能区分
      （派生基材 / 混油 / 封边条 / 油漆材料行都是这样来的，见 bom_tree 的
      「[分析材料] 派生 N 条基材」）。只看 node_type 会把材料误判成部件。
    ★ 2026-11-06 用户口径：自制板件 / 自制门板也是 **3=部件**（不是 7=板件 / 9=门板自定义）。
    ★ 2026-11-06：工序行（process）固定落 10=工序，不再沿用宿主节点的码。
    """
    nt = str(ntype or "").strip()
    if nt == "project":
        return GT_PROJECT      # 0 项目根
    if nt == "product":
        return GT_PRODUCT      # 1 产品
    if nt == "process":
        return GT_PROCESS      # 10 工序
    if str(category or "").strip() == "材料":
        return GT_MATERIAL     # 2 材料
    # assembly（组件）/ part（部件·板件·自制门板）/ 外购成品 一律算部件
    return GT_PART             # 3 部件


def _procs_of(node, ntype):
    """取节点自己的工序 → [(工序名, 次数)]。

    **只认 node['procs']**（build_tree 写好的 [{name,times}]）——
    绝不解析 node['detail']：部件/产品的 detail 是「所有子节点工序的拼接串」，
    拿它来分行会冒出一堆重复的「组装 / 外购 / 无加工」垃圾行（2026-10-06 踩过）。
    ★ 2026-11-28：人工保存的工序有时只写进 processes（名字数组），procs 为空；
      树快照只按 procs 取就会退回「外购·无加工」，页面看起来“保存后工序丢了”。
      这里在 procs 为空时用 processes 补，次数按 1 —— 不改规则行，只补人工行。"""
    raw = node.get("procs")
    out = []
    if isinstance(raw, list) and raw:
        for it in raw:
            if isinstance(it, dict):
                nm = str(it.get("name") or "").strip()
                try:
                    times = float(it.get("times") or 1)
                except (TypeError, ValueError):
                    times = 1.0
            else:
                nm, times = str(it or "").strip(), 1.0
            if nm:
                out.append((nm[:128], max(times, 1.0)))
        return out
    _names = node.get("processes")
    if isinstance(_names, list) and _names:
        for nm in _names:
            nm = str(nm or "").strip()
            if nm:
                out.append((nm[:128], 1.0))
        if out:
            return out
    if ntype == "project":
        return []                                # 项目根不挂工序（总装归各产品）
    if ntype == "product":
        return [("总装", 1.0)]                     # 与 Excel「产品行 工序=总装×1」同口径
    if ntype == "外购成品":
        return [("外购·无加工", 1.0)]              # 买来的成品，本厂不再加工
    if ntype == "part" and node.get("make_type") == "外购":
        return [("外购·无加工", 1.0)]
    return []


def build_rows(product, max_rows=MAX_ROWS):
    """把 build_tree 出来的树拍平成「树状表行」——工序独立成行。

    行类型 node_type：project / product / assembly / part / process（process = 工序独立行）。
    level 从 1 开始（项目=1 → 产品=2 → 部件=3 …），与界面徽标 L1~L6 一致。

    工序行的金额 = 工序单价 × 次数 × 基数（基数按工序计价单位：kg 用重量、其余用件数），
    与引擎「工序汇总」同口径，不另起一套算法。"""
    from backend import engine_bom as m

    # 先收集节点，再一次建工序库（避免每个节点查一次库）
    nodes = []

    def collect(node, level, parent, parent_erp_code, path):
        if len(nodes) >= max_rows:
            return
        _t = node.get("type")
        ntype = ("project" if _t == "project" else
                 "product" if _t == "product" else
                 "外购成品" if _t == "外购成品" else
                 "assembly" if _t == "assembly" else "part")
        lp = str(node.get("level_path") or "").strip()
        nodes.append((node, level, parent, parent_erp_code, ntype, lp or path))
        my_erp = str(node.get("erp_material_code") or "").strip()
        for i, c in enumerate(node.get("children") or []):
            _cp = str((c or {}).get("level_path") or "").strip()
            collect(c, level + 1, node.get("name") or "", my_erp,
                    _cp or (f"{path}.{i + 1}" if path else str(i + 1)))

    collect(product, 1, "", "", "1")
    try:
        pdb = m.process_db(owner_codes={str(n.get("name") or "") for n, _, _, _, _, _ in nodes})
    except Exception:                                            # noqa: BLE001
        pdb = None
    # ★ 2026-11-28（用户口径「字段直接存库」）：工序代号/制程代号/制程类别
    #   在建树时随行落 bom_tree，统计读取不再每次按工序名回查 routing_detail。
    try:
        from backend.bom_process import proc_code_map as _pcm_fn
        _PMETA = _pcm_fn() or {}
    except Exception:                                            # noqa: BLE001
        _PMETA = {}

    rows = []
    # ★ 2026-11-06：唯一索引已改为 `(pdf_name, fid)`（见 ensure_table），所以 used
    #   只需按**本图**维护 —— 同一物料在别的图里出现不受影响，可以共用同一物料 fid。
    #   本图内同一物料出现多次时，第 2 次起由 fid_for_tree_row 加 `#seq` 后缀。
    _used_fids = set()
    for node, level, parent, parent_erp, ntype, lpath in nodes:
        # ★ 2026-10-13 修正：树状表列只放「该节点自身」requirements（VLM 逐件抽取时若有则填，
        #   否则留空）；图纸级通用要求只在 #bom-req 面板展示，不写入列（避免合并/编造）。
        _tech = "；".join(str(x).strip() for x in (node.get("tech_requirements") or []) if str(x).strip())
        _proc = "；".join(str(x).strip() for x in (node.get("process_requirements") or []) if str(x).strip())
        nm = str(node.get("name") or "")
        md = node.get("mat_detail") or {}
        _mat_raw = node.get("material") or ""
        # ★ 2026-11-05：ERP 分类编号 sort_code（part/外购成品 行才有分类；
        #   project/product/assembly 留空，process 工序行也留空）
        # ★★ 2026-11-06 性能修复（用户实报「加载都不要触发外部全表」的同类问题）：
        #   旧实现**无条件**调 `_sort_code()` 现算分类，而这个函数首次会走
        #   `_get_sort_index()` 读 goods_sort + app_material 全表建索引（实测 1.1~6s）。
        #   ERP 复核页建树后要落库（bt.build_rows），于是「打开复核页」就白读一次全表；
        #   实测 86 行 × 全表索引起步 1.1s，是本页最大的无谓开销。
        #   现在：**行里已经带 sort_code 就直接用**（树节点从 parts 继承/人工改过的值
        #   本来就更权威），只有真空缺才现算 —— 与复核页 `_need` 惰性兜底同一口径。
        _sort = str(node.get("sort_code") or "").strip()
        if not _sort and ntype in ("part", "外购成品"):
            try:
                from frontend.biz_erp_push import _sort_code as _sc
                _sort = _sc(nm, material=_mat_raw) or ""
            except Exception:                             # noqa: BLE001
                _sort = ""
        _cat = str(node.get("category") or "").strip()
        _gtype = goods_type_of(ntype, _cat)
        # ★ 2026-11-06：fid 走物料主档（项目/产品/派生装配节点判不出物料 → 留空，
        #   save_tree 会兜底 uuid4；真实部件/外购成品行一定拿得到主档 fid）
        _fid = _fid_for({
            "name": nm, "part_no": node.get("part_no"),
            "material": _mat_raw, "part_type": node.get("part_type"),
            "category": _cat, "usage_unit": node.get("usage_unit") or md.get("usage_unit"),
            # 同名多规格（多层板 *3/*5/*9、封边条 30 种）必须靠 spec 破歧义
            "spec": node.get("spec") or node.get("spec_note"),
            "make_type": node.get("make_type") or md.get("make_type"),
            # goods_type 是 BOM 树的语义类型（0项目/1产品/2材料/3部件），准入闸最权威依据
            "goods_type": _gtype,
            "erp_material_code": node.get("erp_material_code"),
        }, _used_fids, len(rows))
        _raw_unit = _s(node.get("usage_unit") or md.get("usage_unit"), 16)
        _mc = _money2(float(node.get("mat") or 0))
        _lc = _money2(float(node.get("labor") or 0))
        rows.append({
            "level": level, "node_type": ntype, "parent": _s(parent, 255),
            # ★ 2026-11-05 两列：结构层级号 + 货品类型码
            "level_path": _s(lpath, 32), "goods_type": _gtype,
            "part_no": _s(node.get("part_no"), 64), "name": _s(nm, 255),
            # ★ 2026-11-14 来源图号：只取节点真图号（缺号留空，由缺口面板列出，
            #   绝不拿 part_no 顶替 —— 两者语义不同，顶替会让图号列说谎）。
            "drawing_no": _s(node.get("drawing_no"), 128),
            "spec": _s(node.get("spec"), 255),
            "part_type": _s(node.get("part_type"), 64),
            "material": _s(clean_material_name(_mat_raw), 64),
            "shape": _s(node.get("shape"), 64), "make_type": _s(node.get("make_type"), 16),
            "qty": _f(node.get("qty")),
            "net_kg": _f(node.get("w_net")), "gross_kg": _f(node.get("w_gross")),
            # ★ 2026-11-06 用户口径：部件行（非材料）用量=数量、单位=个。
            #   之前部件行 node.usage/md.usage 都是 0（不是 None），导致落库 usage=0、
            #   usage_unit 空/"—" → BOM 确认页显示"-"。现在非材料行兜底 usage=qty、unit="个"。
            "usage": _f(node.get("usage") if node.get("usage") is not None else md.get("usage"))
                     if _gtype == GT_MATERIAL else
                     (_f(node.get("usage")) or _f(node.get("qty")) or 1.0),
            "usage_unit": (_raw_unit if _gtype == GT_MATERIAL else
                           (_raw_unit if _raw_unit not in ("—", "-", "") else "个")),
            # ★ 2026-11-23 金额口径收口：这三列直接进 DECIMAL(18,2)，原先用
            #   float round(x,2)（银行家舍入）与报价明细的 Decimal HALF_UP 分叉，
            #   同一个部件在报价单与 BOM 成本表能差 1 分（口径来源：biz_cost_quote._money）。
            "mat_cost": _mc,
            "labor_cost": _lc,
            "subtotal": _money2(_mc + _lc),
            "formula": _s(node.get("formula"), 500),
            "tech_requirement": _s(_tech, 1000), "process_requirement": _s(_proc, 1000),
            "proc_name": "", "proc_times": None, "proc_price": None, "proc_hours": None,
            # ★ 2026-11-06：fid 来自物料主档（判不出则空，save_tree 兜底）
            "fid": _fid,
            "sort_code": _sort,                          # ERP 分类编号（part/外购成品 有值）
            # ★ 2026-11-06：erp_code = 本节点 ERP 编码；parent_erp_code = 父节点 ERP 编码
            "erp_code": _s(node.get("erp_material_code"), 64),
            "parent_erp_code": _s(parent_erp, 64),
        })
        # 工序独立成行：挂在所属节点下面（level+1），单价/工时/金额记在工序行上
        for pname, times in _procs_of(node, ntype):
            price = hours = amt = None
            if pdb is not None and pname not in ("外购·无加工",):
                try:
                    price = float(pdb.price_of(pname, comp_code=nm) or 0)
                    hours = float(pdb.hours_of(pname, comp_code=nm) or 0)
                    punit = pdb.unit_of(pname, comp_code=nm)
                    base = float(node.get("w_basis") or 0) if punit == "kg" else \
                        float(node.get("qty") or 1)
                    # 金额走统一口径（同上），工时仍按 4 位（非金额）
                    amt = _money2(price * times * base)
                    hours = round(hours * times * base, 4)
                except Exception:                                # noqa: BLE001
                    price = hours = amt = None
            rows.append({
                "level": level + 1, "node_type": "process", "parent": _s(nm, 255),
                # ★ 2026-11-05：工序行**不占结构层级号**（level_path 留空 ——
                #   工序不是结构节点，给它编 "1.1.1" 会让同号在表里出现两行、层级统计失真）
                # ★ 2026-11-06：goods_type 固定 10=工序，不再沿用宿主码
                "level_path": "", "goods_type": GT_PROCESS,
                "part_no": _s(node.get("part_no"), 64), "name": _s(nm, 255),
                # ★ 2026-11-14 工序行也带来源图号（属于哪个图纸的哪一行）
                "drawing_no": _s(node.get("drawing_no"), 128),
                "spec": "", "part_type": "", "material": "", "shape": "", "qty": None,
                "net_kg": None, "gross_kg": None, "usage": None, "usage_unit": "",
                "mat_cost": None,
                "proc_name": pname[:128], "proc_times": times,
                "proc_code": _s((_PMETA.get(pname) or {}).get("proc_code"), 64),
                "mr_code": _s((_PMETA.get(pname) or {}).get("mr_code"), 64),
                "process_category": _s((_PMETA.get(pname) or {}).get("process_category"), 64),
                "is_display_proc": 0 if (
                    pname == "外购·无加工"
                    or ntype == "product"
                    or ((str(node.get("make_type") or "") == "外购"
                         or bool(node.get("_is_standard"))
                         or _cat in ("材料", "五金"))
                        and pname in ("投料", "组装"))
                ) else 1,
                "proc_price": price, "proc_hours": hours,
                "labor_cost": amt, "subtotal": amt, "formula": "",
                "tech_requirement": "", "process_requirement": "",
                # ★ 2026-11-06：工序行是宿主的行级派生 —— fid 沿用宿主物料 fid 并加
                #   #seq 后缀（_used_fids 里已有纯 fid → 自动加后缀），能顺着前缀
                #   找回宿主，且不撞 uq_bom_tree_fid。判不出宿主才留空。
                "fid": _fid_for({
                    "name": nm, "part_no": node.get("part_no"),
                    "material": _mat_raw, "part_type": node.get("part_type"),
                    "category": _cat,
                    "spec": node.get("spec") or node.get("spec_note"),
                    "make_type": node.get("make_type") or md.get("make_type"),
                    "goods_type": _gtype,        # 工序行 = 宿主类型
                }, _used_fids, len(rows)),
                "sort_code": "",                              # 工序行无分类编号
            })
    return rows[:max_rows]


# ============ 写 / 读 / 确认 ============
# ★ 2026-11-28 性能（用户口径「复用同一次建树结果、按差异 upsert」）：
#   保存链路 197 行树快照原来每次 DELETE+INSERT，实测 1.88s；内容其实只有
#   几行到几十行变化。这里按业务键（level_path / 工序父+名+工序名）做行身份，
#   先读旧树，只 UPDATE 内容变化的行、INSERT 新增行、DELETE 消失行；仅当结构
#   重排（同键 seq 变了）才删旧行再插，避免 PRIMARY KEY(pdf_name,seq) /
#   uq_bom_tree_fid 冲突。fid 只沿用，不作为配对依据。
_DIFF_NUM_COLS = frozenset((
    "qty", "net_kg", "gross_kg", "usage", "mat_cost", "proc_times",
    "proc_price", "proc_hours", "labor_cost", "subtotal",
))
# ★ 2026-11-28：数值必须按**库列精度**比较。DB 是 DECIMAL(18,4)/DECIMAL(18,2)，
#   回读值已被截断（1.8177），payload 是未截断 float（1.817700837…），
#   统一 round 6 会永远不相等 → 每次保存都把这批行判成“内容变了”再 UPDATE。
_DIFF_NUM_SCALE = {
    "qty": 4, "net_kg": 4, "gross_kg": 4, "usage": 6,
    "mat_cost": 2, "proc_times": 2, "proc_price": 4, "proc_hours": 4,
    "labor_cost": 2, "subtotal": 2,
}
_DIFF_SKIP_COLS = frozenset((
    "pdf_name", "seq", "confirmed", "confirmed_at", "confirmed_by",
    "updated_at", "parent_id",
))


def _diff_norm(col, value):
    """把 DB 行 / 待写行统一成可比较值（数值按库列精度、空串与 None 等价）。"""
    if col in _DIFF_NUM_COLS:
        v = _f(value)
        return None if v is None else round(v, _DIFF_NUM_SCALE[col])
    if col == "goods_type":
        try:
            return None if value in (None, "") else int(value)
        except (TypeError, ValueError):
            return None
    if col == "is_display_proc":
        # DB BIT 回读是 True/False，payload 是 1/0 —— 必须归一，
        # 否则每次保存都把全部工序行判成变化（2026-11-28）。
        return 1 if value in (1, True, "1", "true", "True") else 0
    if value is None:
        return ""
    return str(value)


def _diff_sig(row):
    """行内容签名：确认态/时间戳不参与，避免每次保存都把整棵树判成变化。"""
    return tuple(_diff_norm(c, (row or {}).get(c))
                 for c in WRITE_COLS if c not in _DIFF_SKIP_COLS)


def _row_biz_key(row):
    """树行业务身份（不是 fid：实测 build_rows 对判不出主档的行每次发随机 uuid，
    直接按 fid diff 会退化成整树 DELETE+INSERT）。

    结构行用 level_path（树里唯一且稳定）；工序行 level_path 为空，用
    parent + 名称 + 工序名；同键多行再按 seq 顺序做 occurrence 配对。
    """
    row = row or {}
    lp = str(row.get("level_path") or "").strip()
    ntype = str(row.get("node_type") or "").strip()
    if lp:
        return "L|%s|%s" % (lp, ntype)
    if ntype == "process":
        return "P|%s|%s|%s" % (row.get("parent") or "", row.get("name") or "",
                              row.get("proc_name") or "")
    return "F|%s|%s" % (row.get("part_no") or row.get("name") or "", ntype)


def _plan_tree_diff(existing, payload):
    """旧树 vs 新树 → {deletes, updates, moves, inserts, changed}（纯计算，不碰库）。

    ★ 2026-11-28 二次修（用户实报「一键保存有逻辑bug」：每次「删 69 / 插 68」）：
      同键但 seq 变了的行**不再删旧插新** —— seq 是本图内的连续序号，中间插一行
      后面全顺移，旧逻辑会把整棵树判成「结构重排」；fid 也随之由物料主档重发
      #seq 后缀（#4 → #6），ERP 绑定错位。现在这类行进 `moves`：
      save_tree 先把它们挪到负 seq 占位，再落到最终 seq，行本身与 fid 都不动。
      配对仍按业务键（level_path / 工序父+名+工序名），不按 fid。
    """
    def _groups(rows):
        out = {}
        for r in rows or []:
            out.setdefault(_row_biz_key(r), []).append(r)
        for v in out.values():
            v.sort(key=lambda x: int(x.get("seq") or 0))
        return out

    old_groups = _groups(existing)
    inc_groups = _groups(payload)
    deletes, updates, moves, inserts = [], [], [], []
    for key, incs in inc_groups.items():
        olds = old_groups.pop(key, [])
        for i, inc in enumerate(incs):
            if i >= len(olds):
                inserts.append(inc)
                continue
            old = olds[i]
            row = dict(inc)
            old_fid = str(old.get("fid") or "").strip()
            if old_fid:
                row["fid"] = old_fid       # 沿用旧行身份，避免整树换 fid
            try:
                old_seq = int(old.get("seq"))
            except (TypeError, ValueError):
                old_seq = None
            same_seq = old_seq is not None and old_seq == int(row.get("seq") or 0)
            if same_seq:
                if _diff_sig(old) != _diff_sig(row):
                    updates.append(row)
            else:
                row["_old_seq"] = old_seq
                row["_content_dirty"] = _diff_sig(old) != _diff_sig(row)
                moves.append(row)
        for old in olds[len(incs):]:
            deletes.append(old)
    for olds in old_groups.values():
        deletes.extend(olds)
    return {"deletes": deletes, "updates": updates, "moves": moves,
            "inserts": inserts,
            "changed": bool(deletes or updates or moves or inserts)}


@db_session(begin=True)
def save_tree(pdf_name, rows, actor="", conn=None):
    """按差异 upsert 整棵 BOM 树（幂等）。返回本图树行数。"""
    key = str(pdf_name or "").strip()
    if not key:
        raise ValueError("文件名不能为空")
    rows = list(rows or [])[:MAX_ROWS]
    now = dt.datetime.now()
    # ★ 2026-11-28：先读旧树做差异计划（SELECT * 兼容老库是否已补过 erp_code 列）。
    #   空 payload 走同一条路：DELETE 全图后直接返回。
    existing = conn.execute(_sqltext(
        "SELECT * FROM bom_tree WHERE pdf_name=:k ORDER BY seq"),
        {"k": key}).mappings().all()
    payload = []
    # ★ 2026-11-06：唯一索引是 `(pdf_name, fid)`，本函数已先 DELETE 本图旧行，
    #   所以去重只需按**本图本批**做（跨图同物料可共用同一物料 fid）。
    _seen = set()
    for i, r in enumerate(rows):
        # ★★ 2026-11-06 修：这里必须按 **WRITE_COLS** 取值，不能只按 COLS。
        #   WRITE_COLS = COLS + (fid, erp_code, parent_erp_code)，而 INSERT 语句用的是
        #   WRITE_COLS（见本函数末）→ 只按 COLS 取值时这三个参数根本不在 payload 里，
        #   执行必然抛 `A value is required for bind parameter 'erp_code'`，
        #   整棵 BOM 树**一行都落不了库**（界面表现：复核页建树后「落库失败」告警，
        #   且下次打开读不到树 → 被误判成「层级/编码丢了」）。
        d = {c: r.get(c) for c in WRITE_COLS}
        d["pdf_name"] = key
        d["seq"] = i
        d["level"] = int(r.get("level") or 1)
        # ★ 2026-11-05：goods_type 是 INT 列，必须给整数/None（避免 0/"" 混进 INT 报错）
        # ★ 2026-11-06：缺值**不再落 NULL** —— 按行身份兜底推断
        #   （用户实报「BOM树形表里面还有很多空值」）。build_rows 正常路径都带码，
        #   这里只兜「手工构造 / 老快照回存」的漏网行。
        _gt = r.get("goods_type")
        try:
            _gtv = None if _gt in (None, "") else int(_gt)
        except (TypeError, ValueError):
            _gtv = None
        _is_proc = str(d.get("node_type") or "").strip().lower() == "process"
        if _is_proc:
            # ★ 2026-11-06 用户口径：工序行 goods_type 固定落 10=工序，
            #   不再沿用宿主类型（之前工序行跟着宿主变 1/2/3，查工序全靠 node_type 兜底）。
            _gtv = GT_PROCESS
        elif _gtv is None:
            _gtv = infer_goods_type(d)
        d["goods_type"] = _gtv
        d["level_path"] = _s(d.get("level_path"), 32)
        for c in ("qty", "net_kg", "gross_kg", "usage", "mat_cost", "proc_times",
                  "proc_price", "proc_hours", "labor_cost", "subtotal"):
            d[c] = _f(d.get(c))
        # ★ 2026-11-06 用户口径：qty/usage 不该落 NULL。
        #   非工序行（项目/产品/部件/外购件）默认 1 件；工序行是派生行，不需要数量。
        if not _is_proc:
            if d["qty"] is None:
                d["qty"] = 1.0
            if d["usage"] is None:
                d["usage"] = 1.0
        d["confirmed"] = 1 if r.get("confirmed") else 0
        d["confirmed_at"] = now if d["confirmed"] else None
        d["confirmed_by"] = _s(actor or "", 64) if d["confirmed"] else ""
        d["updated_at"] = now
        # ★ 2026-11-06：fid 已由 build_rows 从物料主档发（同图重复物料带 #seq 后缀）。
        #   这里**不能**老实「空就 uuid」—— 当调用方传进来的行没 fid（人手构造的树、
        #   老快照回存）时会出现多行 fid=NULL，而 uq_bom_tree_fid 把 NULL 也当重复值
        #   → 整批 INSERT 2601 失败。所以兜底随机值，并在本批内再去一次重。
        _fidv = str(r.get("fid") or "").strip()
        if not _fidv or _fidv in _seen:
            _fidv = _new_fid()
            while _fidv in _seen:
                _fidv = _new_fid()
        _seen.add(_fidv)
        d["fid"] = _fidv
        payload.append(d)
    if not payload:
        # 用户主动删光：整图清空（原语义）
        conn.execute(_sqltext("DELETE FROM bom_tree WHERE pdf_name=:k"), {"k": key})
        print("[bom_tree] 整图清空（旧树 %d 行）" % len(existing), flush=True)
        return 0
    plan = _plan_tree_diff(existing, payload)
    # ★ 2026-11-28：新增行可能与「沿用旧 fid 的老行」撞号（build_rows 的 #seq 后缀
    #   是按本次行序现发的，同一物料在老树里可能已占着同一号）。uq_bom_tree_fid 是
    #   (pdf_name, fid) 唯一 → 只给**新增行**重发号，老行的 fid 保持不动（身份不变，
     #   ERP 绑定不错位）。
    #   ★ 2026-11-28 补漏：只把 updates/moves 放进 _keep_fids 不够 —— 老树里
    #   **内容没变、既没 update 也没 move** 的行仍占着 fid，新增行沿用同 fid 会撞
    #   uq_bom_tree_fid（实测「新增材料29(MAT-M5)」重复键）。这里把未被删除的
    #   全部旧 fid 都算作保留。
    _deleted_fids = {str((d or {}).get("fid") or "").strip()
                     for d in (plan.get("deletes") or [])}
    _keep_fids = {str((r or {}).get("fid") or "").strip()
                  for r in existing
                  if str((r or {}).get("fid") or "").strip()
                  and str((r or {}).get("fid") or "").strip() not in _deleted_fids}
    _keep_fids |= {str(r.get("fid") or "").strip()
                   for r in (plan["updates"] + plan["moves"]) if str(r.get("fid") or "").strip()}
    for ins in plan["inserts"]:
        _ifid = str(ins.get("fid") or "").strip()
        if not _ifid or _ifid in _keep_fids:
            _nf = _new_fid()
            while _nf in _keep_fids:
                _nf = _new_fid()
            ins["fid"] = _nf
        _keep_fids.add(ins["fid"])
    print("[bom_tree] 差异落库 %d 行：更新 %d · 移动 %d · 插入 %d · 删除 %d（旧树 %d 行）"
          % (len(payload), len(plan["updates"]), len(plan["moves"]),
             len(plan["inserts"]), len(plan["deletes"]), len(existing)), flush=True)
    # 1) 删除消失行。按 fid 删（uq_bom_tree_fid 保证本图唯一）；老库 fid 为空按 seq 删。
    for old in plan["deletes"]:
        fid = str(old.get("fid") or "").strip()
        if fid:
            conn.execute(_sqltext(
                "DELETE FROM bom_tree WHERE pdf_name=:k AND fid=:f"),
                {"k": key, "f": fid})
        else:
            conn.execute(_sqltext(
                "DELETE FROM bom_tree WHERE pdf_name=:k AND seq=:s"),
                {"k": key, "s": old.get("seq")})
    # 2) 内容变化的行：只 UPDATE 非 seq 列（seq 不变或稍后由 moves 挪）。
    _upd_cols = [c for c in WRITE_COLS if c not in ("pdf_name", "seq")]
    _content_rows = plan["updates"] + [m for m in plan["moves"] if m.get("_content_dirty")]
    for row in _content_rows:
        fid = str(row.get("fid") or "").strip()
        where = "fid=:wv" if fid else "seq=:wv"
        wv = fid or row.get("_old_seq")
        p = {c: row.get(c) for c in _upd_cols}
        p.update(k=key, wv=wv)
        conn.execute(_sqltext(
            "UPDATE bom_tree SET " + ",".join(c + "=:" + c for c in _upd_cols)
            + " WHERE pdf_name=:k AND " + where), p)
    # 3) 结构顺移：同键配对成功但 seq 变了的行。直接用目标 seq 会撞主键
    #    （(pdf_name, seq)），所以先挪到负 seq 占位，插完新行再落最终 seq。
    #    这样「中间插一行」只动被挤开的那几行，不整树删了重插。
    _parked = []
    for row in plan["moves"]:
        _os = row.get("_old_seq")
        if _os is None:
            continue
        _park = -int(_os) - 1                       # 负数区间不与正式 seq 冲突
        fid = str(row.get("fid") or "").strip()
        where = "fid=:wv" if fid else "seq=:wv"
        wv = fid or _os
        conn.execute(_sqltext(
            "UPDATE bom_tree SET seq=:park WHERE pdf_name=:k AND " + where),
            {"park": _park, "k": key, "wv": wv})
        _parked.append({"seq": int(row["seq"]), "park": _park})
    # 4) 插入新增行。用 WRITE_COLS（= COLS + fid/erp_code/parent_erp_code）。
    if plan["inserts"]:
        cols = ",".join(WRITE_COLS)
        ph = ",".join(":" + c for c in WRITE_COLS)
        conn.execute(_sqltext(f"INSERT INTO bom_tree ({cols}) VALUES ({ph})"),
                     plan["inserts"])
    # 5) 占位行落最终 seq（此时目标号已被空出来）。
    for p in _parked:
        conn.execute(_sqltext(
            "UPDATE bom_tree SET seq=:s WHERE pdf_name=:k AND seq=:park"),
            {"s": p["seq"], "k": key, "park": p["park"]})
    # ★ 2026-11-06 回填 parent_id（用户口径「fid 为父阶 id 来搭建上下级」的落地方式）：
    #   只有内容/结构真的变了才回填；纯无变化保存不白跑一条全图 UPDATE。
    if plan["changed"]:
        _backfill_parent_id(conn, key)
    return len(payload)


def _backfill_parent_id(conn, key):
    """按 level_path 回填 parent_id = 父行的 id（本图内）。返回更新行数。

    · 父路径 = LEFT(level_path, LEN - CHARINDEX('.', REVERSE(level_path)))
      "1.1.1" → "1.1"；"1.1" → "1"。
    · 必须过滤 CHARINDEX('.') > 0：否则 "1" 会算出父路径 = 自己 → 自引用成环。
    · 顶层（project/product）parent_id 保持 NULL = 没有父阶。
    · 失败不抛（老库没这列等）—— 父子关系仍可随时由 level_path 现推，回填只是加速。
    """
    try:
        r = conn.execute(_sqltext(
            "UPDATE c SET c.parent_id = p.id "
            "FROM bom_tree c "
            "JOIN bom_tree p "
            "  ON p.pdf_name = c.pdf_name "
            " AND p.level_path = LEFT(c.level_path, "
            "      LEN(c.level_path) - CHARINDEX('.', REVERSE(c.level_path))) "
            "WHERE c.pdf_name = :k "
            "  AND ISNULL(c.level_path, '') <> '' "
            "  AND CHARINDEX('.', c.level_path) > 0"),
            {"k": key})
        return int(getattr(r, "rowcount", 0) or 0)
    except Exception:                                            # noqa: BLE001
        return 0


@db_session(begin=False)
def load_fids(pdf_name, conn=None):
    """读回该图纸 bom_tree 里已存的 fid → {seq: {"fid","name","part_no","node_type"}}。

    为什么要单独读：fid 不在 COLS 里（前端展示的树行永远拿不到它），但 2026-10-29
    「ERP 自动取号」要用它当数夫接口里的 fID（用户口径：**fID 直接取表里信息**）。
    表里没有（从没导出/确认过这棵树）→ 返回空 dict，调用方退回本次 build_rows 现生成的
    fid，行为与以前一致。失败（表不存在/连不上）也返回空 dict，绝不抛。

    name/part_no/node_type 一起带回来是给调用方做**对位校验**的：树结构变了
    （重新解析、工序增减）行号 seq 会错位，身份不符就不能沿用旧 fid。"""
    key = str(pdf_name or "").strip()
    if not key:
        return {}
    try:
        rows = conn.execute(_sqltext(
            "SELECT seq, fid, name, part_no, node_type FROM bom_tree "
            "WHERE pdf_name=:k ORDER BY seq"), {"k": key}).mappings().all()
    except Exception:                                            # noqa: BLE001
        return {}
    out = {}
    for r in rows:
        f = str(r["fid"] or "").strip()
        if not f:
            continue
        try:
            out[int(r["seq"])] = {"fid": f,
                                  "name": str(r["name"] or ""),
                                  "part_no": str(r["part_no"] or ""),
                                  "node_type": str(r["node_type"] or "")}
        except (TypeError, ValueError):
            continue
    return out


@db_session(begin=False)
def load_tree(pdf_name, conn=None):
    """读回整棵树 → {"rows":[...], "confirmed":bool, "confirmed_at","confirmed_by"}；没有返回 None。"""
    key = str(pdf_name or "").strip()
    if not key:
        return None
    try:
        rows = conn.execute(_sqltext(
            "SELECT " + ",".join(COLS) + " FROM bom_tree WHERE pdf_name=:k ORDER BY seq"),
            {"k": key}).mappings().all()
    except Exception:                                            # noqa: BLE001
        return None
    if not rows:
        return None
    out, confirmed, cat, cby = [], True, "", ""
    for r in rows:
        d = {c: r[c] for c in COLS}
        for c in ("qty", "net_kg", "gross_kg", "usage", "mat_cost", "proc_times",
                  "proc_price", "proc_hours", "labor_cost", "subtotal"):
            if d.get(c) is not None:
                try:
                    d[c] = float(d[c])
                except (TypeError, ValueError):
                    d[c] = None
        d["confirmed"] = bool(d.get("confirmed"))
        if not d["confirmed"]:
            confirmed = False
        cat = cat or str(d.get("confirmed_at") or "")
        cby = cby or str(d.get("confirmed_by") or "")
        out.append(d)
    return {"rows": out, "confirmed": confirmed, "confirmed_at": cat,
            "confirmed_by": cby, "count": len(out)}


@db_session(begin=False)
def tree_status(pdf_name, conn=None):
    """只看「树状表入没入库 / 几行 / 确没确认」，不读整棵树。

    load_tree 会把全表行读回来再逐列转 float（实测 140 行 0.3s，大图纸更久），
    而界面左上角那个状态标签只要三个数 → 一条聚合 SQL 足够。
    确认口径与 load_tree 一致：**全部行**都确认才算已确认（MIN，不是 MAX）。
    """
    key = str(pdf_name or "").strip()
    if not key:
        return None
    # 注意：SQL Server 不允许对 bit 列做 MIN/MAX，必须先 CAST 成 INT。
    # 读库失败必须上抛（由路由记日志并回 ok=False）：原来返回 None 和「这张图纸
    # 确实没建树」撞在一起，界面会把「查不到」谎报成「树状表未入库」。
    row = conn.execute(_sqltext(
        "SELECT COUNT(*), MIN(CAST(confirmed AS INT)), MAX(confirmed_at), "
        "MAX(confirmed_by) FROM bom_tree WHERE pdf_name=:k"), {"k": key}).first()
    count = int((row[0] if row else 0) or 0)
    if not count:
        return None
    return {"count": count, "stored": True, "confirmed": bool(row[1]),
            "confirmed_at": str(row[2] or ""), "confirmed_by": str(row[3] or "")}


@db_session(begin=True)
def confirm(pdf_name, actor="", conn=None):
    """把已存的树标记为「已确认」（不改行内容）。返回影响行数。"""
    key = str(pdf_name or "").strip()
    if not key:
        return 0
    r = conn.execute(_sqltext(
        "UPDATE bom_tree SET confirmed=1, confirmed_at=:t, confirmed_by=:a "
        "WHERE pdf_name=:k"), {"t": dt.datetime.now(), "a": _s(actor or "", 64), "k": key})
    return int(getattr(r, "rowcount", 0) or 0)


@db_session(begin=True)
def delete_tree(pdf_name, conn=None):
    """删整棵树（重新解析/重算前清快照）。"""
    key = str(pdf_name or "").strip()
    if not key:
        return 0
    r = conn.execute(_sqltext("DELETE FROM bom_tree WHERE pdf_name=:k"), {"k": key})
    return int(getattr(r, "rowcount", 0) or 0)


@db_session(begin=False)
def list_trees(conn=None):
    """列出已入树的图纸（文件名 + 行数 + 是否确认 + 时间），给列表页用。"""
    try:
        # 注意：SQL Server 不允许对 bit 列做 MAX，必须先 CAST 成 INT
        rows = conn.execute(_sqltext(
            # confirmed 用 MIN：与 load_tree/tree_status 同口径（全部行确认才算已确认）。
            # 原来用 MAX，任意一行已确认就把整棵树报成「已确认」。
            "SELECT pdf_name, COUNT(*), MIN(CAST(confirmed AS INT)), MAX(confirmed_at), "
            "MAX(confirmed_by) FROM bom_tree GROUP BY pdf_name")).all()
    except Exception:                                            # noqa: BLE001
        return []
    return [{"pdf_name": r[0], "rows": int(r[1] or 0), "confirmed": bool(r[2]),
             "confirmed_at": str(r[3] or ""), "confirmed_by": str(r[4] or "")}
            for r in rows]


def export_path(pdf_name, out_dir=None):
    """导出文件的目标路径（命名规则的唯一出口）。

    ★ 2026-11-16：从 export_excel 里抽出来 —— 下载路由
      /api/bom/{key}/export-file 必须按**同一个**文件名规则找回刚导出的文件，
      规则写在两处必然对不上（改一处忘了另一处，任何截断/替换差异都会 404）。"""
    key = str(pdf_name or "").strip() or "BOM"
    # 七区归类后本文件位于 business_logic/，项目根 = 上两级目录
    # 导出目录读配置（common/app_config.py → config_app.json）；
    # 未配置时回落项目根下的「导出/」（与 app_config.export_dir() 默认一致）。
    d = out_dir
    if not d:
        try:
            from common.app_config import export_dir as _exp
            d = _exp()
        except Exception:                                        # noqa: BLE001
            d = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "导出")
    os.makedirs(d, exist_ok=True)
    safe = re.sub(r'[\\/:*?"<>|]+', "_", key)[:80]
    return os.path.join(d, f"{safe}_BOM.xlsx")


def export_excel(pdf_name, product, parts, missing, out_dir=None):
    """导出 Excel（分层BOM / 按部件汇总 / 工序汇总 / 数据缺口）。返回实际文件路径。

    复用引擎的 save_workbook（唯一 Excel 出口），不在这里另写一套，
    保证界面导出与「跑批导出」格式完全一致。"""
    from backend import engine_bom as m
    return m.save_workbook(product, parts, missing, export_path(pdf_name, out_dir))


if __name__ == "__main__":
    print("ensure_table:", ensure_table())
    print("list:", list_trees())
