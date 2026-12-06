# -*- coding: utf-8 -*-
"""通用表 CRUD + 分页（仅做数据访问逻辑，不含 FastAPI / 路由）。

设计目标：
  · 所有 `master_data_crud.TABLE_META` 里的表都走同一套逻辑，前端用下拉选表即可，
    无需为每个表单独写一套页面（替代旧的 `web_gui.py` 里 3 个硬编码 section）。
  · 安全：表名 / 列名 / 排序列全部从 `TABLE_META` 白名单取，杜绝 SQL 注入与越权写库；
    写库前按数据库真实列类型强转（避免 contenteditable 字符串写坏 NUMERIC / DECIMAL 列）。
  · 方言自适应：分页语法固定 MSSQL（OFFSET...FETCH NEXT）。
    ★ 2026-10-20：SQLite（LIMIT...OFFSET）分支已随 sqlite 后端彻底删除。

本模块只依赖 `master_data_crud`（进而依赖 `数据库公共` / `generic_decorator` / `sqlalchemy`），
不引入 FastAPI，因此可脱离 web 服务单独做单元测试。
"""
# --- 七区归类（2026-10-15）：真实实现已迁至 common/generic_table_api.py；此处把项目根加入 sys.path，
#     使其中的 `import master_data_crud` / `from common.generic_decorator import db_session` 等导入可解析。---
import os as _zone_os, sys as _zone_sys
_zone_root = _zone_os.path.dirname(_zone_os.path.dirname(_zone_os.path.abspath(__file__)))
if _zone_root not in _zone_sys.path:
    _zone_sys.path.insert(0, _zone_root)

import threading as _threading
import time as _time
from datetime import datetime as _dt

from sqlalchemy import text as _sqltext, bindparam

from common import master_data_crud as crud
from common.generic_decorator import db_session

# ★ 2026-11-13 性能：老库补列检查原本**每次读表**都跑一遍，material_master 一次要发
#   5 个 INFORMATION_SCHEMA 查询、外加一次独立连接，实测 215~341ms —— 翻一次页就付一次。
#   列清单来自 TABLE_META（只在改代码时变），进程内查一次就够。
_MIGRATED_TABLES = set()
_MIGRATE_LOCK = _threading.Lock()

# ★ 2026-11-13 性能：单位字典（别名表 / 编号集 / ERP 对应）冷建实测 462ms、热读 3.7ms。
#   单位数据只在 ERP 同步时变 → 进程内 TTL 缓存，写库后由 reset_unit_ctx_cache() 立即失效。
_UNIT_CTX_CACHE = {"data": None, "ts": 0.0}
_UNIT_CTX_TTL = 120.0

# ★ 2026-11-13 性能：material_master 的类别下拉只要「编号→名称」。
#   原来调 biz_erp_autocode.sort_index()：冷建实测 542ms，还要顺带扫 app_material 7.5 万行。
#   这里只读 goods_sort（221 行，约 6ms）并缓存 300s。
_SORT_MAP_CACHE = {"data": None, "ts": 0.0}
_SORT_MAP_TTL = 300.0


# 表中文标签（前端下拉 + 页面标题）
TABLE_LABELS = {
    "material_master":  "物料库 material_master",
    "unit_conversion":  "单位换算 unit_conversion",
    "routing_master":   "工艺路线·主表 routing_master",
    "routing_detail":   "工艺路线·明细 routing_detail",
    "material_density": "材料密度 material_density",
    "material_waste_rate": "综合损耗率 material_waste_rate",
    "unit_alias":       "单位别名 unit_alias",
    "erp_dict_color":   "颜色库 erp_dict_color",
    "drawing_master":   "图纸索引 drawing_master",
    "cad_parse_result": "解析结果缓存 cad_parse_result",
    "cad_parse_parts":  "部件明细 cad_parse_parts",
    "app_user":         "用户表 app_user",
    "goods_sort":       "产品类别树 goods_sort",
    "bom_template":     "BOM模板 bom_template",
    "purchased_item_dict": "外购件词典 purchased_item_dict",
    # ★ 2026-11-25 ERP 货品主档本地副本（产品 / 部件 / 其他含部件分类库）
    "erp_goods_product": "产品资料 erp_goods_product",
    "erp_goods_part":    "部件资料 erp_goods_part",
    "erp_goods_other":   "其他货品 / 部件分类库 erp_goods_other",
}
# 系统自动维护的表：仍可查 / 改，但提示「解析时会被覆盖」，避免误以为手工改永久生效
TABLE_SYSTEM = {"drawing_master", "cad_parse_result", "cad_parse_parts",
                "erp_goods_product", "erp_goods_part", "erp_goods_other"}

# 列头中文名（前端直接用，不用再翻译一遍）
COLUMN_LABELS = {
    # —— 物料 / 通用 ——
    # ★ 2026-10-21 用户口径：match_key = 设计图纸上的物料编码（BOM 用它匹配）；
    #   material_code = ERP 物料编码（一一对应的目标字段）。两者分工不同，别混用。
    "match_key": "图纸编码 match_key", "material_code": "ERP编码 material_code",
    "material_key": "物料键",
    "name": "名称", "spec": "规格", "category": "类别", "note": "备注",
    "density": "密度", "price": "单价", "currency": "币种",
    # ★ 2026-11-23：物料库的 spec_note 只做文字规格备注（如 2440*1220*18 / 约250g），
    #   不是净长/净宽/净高真值列；列头写清楚，避免再把备注尺寸当净尺寸。
    "spec_note": "规格备注（非净尺寸）",
    "price_unit": "计价单位", "usage_unit": "用量单位", "purchase_unit": "采购单位",
    "brand": "品牌", "std_thickness": "标准厚度(mm)", "std_width": "标准宽(mm)",
    "std_length": "标准长(mm)", "finish": "饰面花色",
    "clr_name": "颜色名称", "clr_code": "颜色代号",
    "fclrname": "颜色名称 fclrname", "fclrcode": "颜色代号 fclrcode",
    "supplier": "供应商", "price_basis": "计价基准",
    # —— 单位换算 ——
    "from_unit": "源单位", "to_unit": "目标单位", "factor": "换算系数",
    "dimension": "维度", "round_up": "向上取整",
    # —— 工艺路线 ——
    "routing_code": "工艺路线编码", "owner_code": "归属编码", "owner_type": "归属类型",
    "version": "版本", "seq": "序号", "proc_name": "工序名",
    "unit_price": "工序单价", "std_hours": "标准工时", "process_category": "制程名称",
    # ★ 2026-11-04：ERP 工序/制程代号（routing_detail 新列，由 BOM009_FrmMRouting 回填）
    "proc_code": "ERP工序代号", "mr_code": "ERP制程代号",
    # ★ 2026-11-06 用户口径：制程表加两列（同样由 BOM009_FrmMRouting 回填）
    "move_type": "移转方式", "stk_code": "仓库代号",
    # —— 别名 / 单位 ——
    "alias": "别名", "unit": "单位",
    "waste_rate": "综合损耗率",
    # —— 图纸 / 解析 ——
    "pdf_name": "图纸文件名", "pdf_path": "图纸路径", "product_name": "产品名称",
    "product_no": "产品图号", "page_count": "页数", "source": "来源",
    "img_dir": "图片目录", "part_count": "材料数", "asm_count": "部件数（自制）",
    "first_seen_at": "首次识别时间", "last_parsed_at": "最后解析时间",
    "last_estimate_at": "最后估价时间", "last_total": "最后总价",
    "parts_json": "明细行 JSON", "assemblies_json": "装配结构 JSON",
    # —— 部件明细 ——
    "part_no": "部件号", "material": "材料", "qty": "件数", "usage": "用量",
    "make_type": "自制/外购", "level": "层级", "parent": "父级", "node_type": "节点类型",
    "part_type": "构件/板件类型",
    # ★ 2026-10-21 ERP 映射
    # ★ 2026-11-13：列名以本文件为唯一真源。原前端在 renderTable 里又把
    #   erp_match_status 覆盖成「ERP状态」、unit_alias 的 alias/unit 覆盖成
    #   「单位名称 / ERP单位代号」——两套文案会各自漂移，现统一收在这里。
    "erp_material_code": "ERP编码", "erp_match_status": "ERP状态", "erp_type": "ERP类型",
    # ★ 2026-11-06：上级部件 ERP 编号 + 上级名称（cad_parse_parts）
    "parent_erp_code": "上级ERP编号", "parent_name": "上级名称",
    # ★ 2026-10-29 数夫分类编号（ERP 自动取号规则键）
    # ★ 2026-11-05 用户口径：改名「ERP类别编号」，紧跟在 name 后面显示
    "sort_code": "ERP类别编号",
    # ★ 2026-11-14 来源图号（cad_parse_parts.drawing_no）：这一行部件从哪张图纸读出来的
    "drawing_no": "来源图号",
    # —— 用户表 app_user（2026-10-23） ——
    "user_code": "用户代码", "user_name": "用户名", "enabled": "启用",
    "synced_at": "同步时间", "updated_at": "更新时间",
    # —— 产品类别树 goods_sort（2026-10-26） ——
    "fsortcode": "ERP类别代号", "fsortname": "类别名称", "fpsortcode": "上级类别代号",
    # ★ 2026-11-06 用户口径 1-9 完整字典（见 common/bom_type_dict.py）
    "fgoodstype": "货品类型(1产品/2材料/3部件/…/9门板自定义/10工序)",
    # —— 外购件词典 purchased_item_dict（2026-11-25） ——
    "canon_name": "规范名（BOM 显示名）", "synonym_csv": "同义词（竖线分隔）",
    "qty_rule_id": "数量规则 id",
    # —— BOM 模板 bom_template（2026-11-23，ERP BOM091_FrmBOMTemplateMng / Mst） ——
    #   审核状态原样存 ERP 代码 0/1，列头写明含义，避免改写数据后与 ERP 对不上。
    "fbomtempcode": "模板代号", "fbomtempname": "模板名称",
    "fcflag": "审核状态(0未审核/1已审核)", "fcdate": "建立日期",
    "fapprover": "审核人",
    # —— ERP 货品主档 erp_goods_product / erp_goods_part / erp_goods_other（2026-11-25） ——
    #   列名沿用 ERP 字段（fGoodsCode 等），列头写中文 + 原字段，改的时候能对上 ERP 表单。
    "fGoodsCode": "货品编码 fGoodsCode", "fGoodsName": "货品名称 fGoodsName",
    "fGoodsType": "货品类型 fGoodsType(1产品/3部件/A部件分类库/…)",
    "fSizeDesc": "规格描述 fSizeDesc", "fStdUnit": "基本单位 fStdUnit",
    "fClrCode": "颜色代号 fClrCode", "fClrName": "颜色名称 fClrName",
    "fIfCategory": "是否类货品(是/否)",
    "fnl": "净长 fnl(mm)", "fnw": "净宽 fnw(mm)", "fnh": "净高 fnh(mm)",
    # ★ 2026-11-16：部件结构模板表（part_structure_template）已下线，模板专有列头一并移除。
    #   保留 part_name / item_code / unit_name / usage_qty / length_mm / width_mm /
    #   thickness_mm / process 等通用列名（其它表仍在用）。
    "node_key": "节点键", "part_name": "部件名",
    "item_code": "ERP品号", "unit_name": "单位名称", "usage_qty": "单位净用量",
    "length_mm": "净长(mm)", "width_mm": "净宽(mm)", "thickness_mm": "净厚(mm)",
    "process": "加工制程", "src_file": "来源文件",
}

# 列名按表覆盖（同一个物理列在不同表里的叫法不同）
TABLE_COLUMN_LABELS = {
    "unit_alias": {"alias": "单位名称", "unit": "ERP单位代号"},
    # ★ 2026-11-25：外购件词典列头写清口径，避免和 cad_parse_parts 的 part_type 混淆
    "purchased_item_dict": {"canon_name": "规范名（BOM 显示名）",
                            "synonym_csv": "同义词（竖线分隔）",
                            "part_type": "类型（五金/电工/玻璃石材/软体/胶漆/包材）",
                            "category": "分类（五金/辅材）",
                            "usage_unit": "单位",
                            "qty_rule_id": "数量规则 id"},
    # ★ 2026-11-23 用户口径「物料库得把长宽高取过来」：物料库列头直接叫长/宽/高；
    #   这三个值只能来自 ERP 主档，不再拿规格备注当尺寸。
    "material_master": {"length_mm": "长(mm)", "width_mm": "宽(mm)",
                        "height_mm": "高(mm)"},
}

# 界面不展示的内部列（后端自用 / 用户不该看见）—— 由 meta 下发，前端不再自己维护一份清单
#   fid：autocode_preview 批量取号用；match_key：系统内部匹配键；
#   erp_goods_code / erp_pushed：ERP 推送内部状态（用户看 material_code 与「ERP状态」列）；
ALWAYS_HIDDEN_COLS = ("fid",)
# 时间列：库里是 datetime，直出 JSON 会变成 2026-11-05T15:09:56.820000，统一格式化成秒级字符串
TIME_COLS = ("synced_at", "updated_at", "first_seen_at", "last_parsed_at", "last_estimate_at")
TABLE_HIDDEN_COLS = {
    "material_master": ("erp_goods_code", "erp_pushed", "match_key"),
}


def hidden_cols(table):
    """该表在界面要隐藏的列（顺序按 cols_of，前端直接拿来过滤）。"""
    hide = set(ALWAYS_HIDDEN_COLS) | set(TABLE_HIDDEN_COLS.get(table, ()))
    return [c for c in crud.cols_of(table) if c in hide]

# 「待补」判定规则：这些表的关键列为空 / 为 0 时，说明该行是「缺口自动补入、还没补全」，
# 界面需标红提醒用户去补全（与引擎 detect_drawing_gaps 的口径一致：price=0 即缺价）。
PENDING_RULES = {
    "material_master": ["price", "usage_unit", "purchase_unit"],
    "unit_conversion": ["factor"],
    "routing_master":   ["name"],
    "routing_detail":   ["unit_price", "std_hours"],
    "material_density": ["density"],
    "material_waste_rate": ["waste_rate"],
}

_NUM_TYPES = ("INT", "BIGINT", "SMALLINT", "TINYINT", "DECIMAL", "NUMERIC",
              "FLOAT", "REAL", "DOUBLE", "MONEY", "SMALLMONEY")
_BOOL_TYPES = ("BIT", "BOOLEAN", "BOOL")
# 表列类型反射缓存（表名 → {列: (类型串, 可空)}}）—— 见 col_type_map() 注释
_COL_TYPE_CACHE = {}
_COL_TYPE_LOCK = _threading.RLock()


# ============ 校验 / 反射 ============
def table_or_404(table):
    """表名白名单校验；不在 TABLE_META 里直接抛 KeyError 风格的异常由调用方转 HTTP。"""
    if table not in crud.TABLE_META:
        raise KeyError(f"未知表：{table}（可用：{', '.join(crud.tables())}）")
    return crud.TABLE_META[table]


def col_type_map(table):
    """反射表真实列类型 + 是否可空，写库前强转用。

    失败（如离线库连不上）时返回空 dict，调用方退化为「不强制转换」，
    不阻断读 / 写，只是失去类型保护。

    ★ 2026-11-25 性能：旧实现每次写库都 inspect().get_columns() —— 实测 0.185s/次
      （SQL Server 上要 switch db 读 INFORMATION_SCHEMA）。表结构运行期不变
      （改动走启动期 ensure_runtime_schema），这里按表名缓存；反射失败（空 dict）
      不缓存，下次仍会重试。保存链路每次回填单价都走 upsert → coerce_payload
      → 这里，实测占 gap/process_all 约 0.19s/次，多条单价时线性放大。
    """
    _hit = _COL_TYPE_CACHE.get(table)
    if _hit is not None:
        return _hit
    try:
        with _COL_TYPE_LOCK:
            _hit = _COL_TYPE_CACHE.get(table)
            if _hit is not None:
                return _hit
            from sqlalchemy import inspect as _sa_inspect
            insp = _sa_inspect(crud.engine())
            out = {}
            for c in insp.get_columns(table):
                out[c["name"]] = (str(c["type"]).upper(), bool(c.get("nullable", True)))
            if out:
                _COL_TYPE_CACHE[table] = out
            return out
    except Exception:                                        # noqa: BLE001
        return {}


# ============ 类型强转（写库前） ============
def coerce(col_type, value, nullable):
    """界面 / 接口回传值 → 库列类型；空串回落 None（可空）或 0（不可空）。

    非数字却命中数值列 → 抛 ValueError（由调用方转 400），避免数据库侧 500。
    """
    text = "" if value is None else str(value).strip()
    if text == "":
        return None if nullable else 0
    ct = (col_type or "").upper()
    if any(t in ct for t in _BOOL_TYPES):
        return text.lower() in ("1", "true", "yes", "y", "是")
    if any(t in ct for t in _NUM_TYPES):
        try:
            if any(t in ct for t in ("INT", "BIGINT", "SMALLINT", "TINYINT", "BIT")):
                return int(float(text))
            return float(text)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"值 “{text}” 不是合法数字") from exc
    return text


def coerce_payload(table, raw):
    """只保留该表真实存在的列（cols），并按列类型强转；多余字段直接丢弃，防越权写入。"""
    tmap = col_type_map(table)
    cols = crud.cols_of(table)
    out = {}
    for c in cols:
        if c not in raw:
            continue
        ctype, nullable = tmap.get(c, ("", True))
        out[c] = coerce(ctype, raw.get(c), nullable)
    return out


# ============ 按图纸（文件名）过滤 ============
# 「以文件名贯穿」：选了某张图纸后，每张表只显示与这张图纸有关的行。
# 规则形如 {表名: (匹配列, 取值来源)}，取值来源由调用方传入的 ctx 决定。
FILE_FILTER = {
    "material_master":  ("match_key", "materials"),
    "material_density": ("match_key", "materials"),
    "unit_conversion":  ("material_key", "materials"),
    "unit_alias":       ("unit", "units"),
    "routing_master":   ("owner_code", "file"),
    "routing_detail":   ("routing_code", "routing"),
    "drawing_master":   ("pdf_name", "file"),
    "cad_parse_result": ("pdf_name", "file"),
    "cad_parse_parts":  ("pdf_name", "file"),
}


def file_filter(table, file, ctx=None):
    """返回 (列名, 允许取值集合)；无过滤需求返回 None。"""
    if not file:
        return None
    rule = FILE_FILTER.get(table)
    if not rule:
        return None
    col, kind = rule
    if kind == "file":
        return col, {file}
    if kind == "routing":
        # 图纸专属路线 + 产品级 + 全局兜底，三者都会参与该图纸计价
        return col, {f"drawing:{file}", f"product:{file}", "product:*"}
    c = (ctx or {})
    return col, set(c.get(kind) or [])


# ============ 列头中文 / 待补判定 ============
def column_labels(table):
    """该表每一列的中文列名（与 cols_of 顺序一致，前端直接渲染）。"""
    over = TABLE_COLUMN_LABELS.get(table, {})
    return [over.get(c) or COLUMN_LABELS.get(c, c) for c in crud.cols_of(table)]


def _blank(v):
    if v is None:
        return True
    if isinstance(v, str):
        return not v.strip()
    try:
        return float(v) == 0.0
    except (TypeError, ValueError):
        return False


def is_pending(table, row):
    """该行是否「待补全」——缺口自动补入但关键字段还是空/0，界面需标红。"""
    return any(_blank(row.get(c)) for c in PENDING_RULES.get(table, ()))


# ============ 老库补列（2026-11-04） ============
def _ensure_runtime_columns(table):
    """个别表新增字段后，启动迁移或写前自愈补列（幂等；失败只打警告）。

    为什么要在这里做：`TABLE_META` 列清单是**先于数据库**存在的事实来源 ——
    列头一加，SELECT 就会带上它；老库没这列会直接报「列名无效」，整页打不开。
    读请求不得触发 DDL：服务启动时调用 ensure_runtime_schema() 预迁移，
    写入路径仍保留写前保障。

    ★ 2026-11-13 性能：补列是「库结构自愈」，一次进程生命周期里只要成立一次就够了，
      原实现每次读表都查 5 遍 INFORMATION_SCHEMA（实测 215~341ms/次），所以改成
      进程内只跑一次；补列失败（连不上库等）不写缓存，下次还会重试。
    """
    if table in _MIGRATED_TABLES:
        return True
    with _MIGRATE_LOCK:
        if table in _MIGRATED_TABLES:          # 双检：并发首读只让一个线程真去补列
            return True
        if table == "routing_detail":
            try:
                from common.db_seed import ensure_routing_detail_erp_columns
                ensure_routing_detail_erp_columns(crud.engine())
            except Exception as e:                               # noqa: BLE001
                print("[迁移][警告] routing_detail 补列失败（继续读，失败原因见数据库错误）："
                      f"{type(e).__name__}: {str(e)[:160]}")
                return False
            _MIGRATED_TABLES.add(table)
            return True

        if table == "material_master":
            # ★ 2026-11-05：补 sort_code 列 —— ERP类别编号（goods_sort.fsortcode 关联）
            #   用户口径：ERP编号已有(material_code)，新加 ERP类别编号(sort_code)，
            #   去掉 erp_pushed/erp_goods_code（内部推送状态不暴露）。
            try:
                eng = crud.engine()
                with eng.connect() as c:
                    # ★ 2026-11-09：补 std_width / std_length / clr_name / clr_code
                    #   用户口径：物料库同步长宽厚（厚已有 std_thickness），前端显示长宽；
                    #   颜色从数夫 COPM_ClrMst 字典选（fClrName/fClrCode）。
                    for _col, _type in (("sort_code", "NVARCHAR(32) NULL"),
                                        ("std_width", "DECIMAL(18,4) NULL"),
                                        ("std_length", "DECIMAL(18,4) NULL"),
                                        ("clr_name", "NVARCHAR(128) NULL"),
                                        ("clr_code", "NVARCHAR(64) NULL"),
                                        # ★ 2026-11-23：物料库长/宽/高 —— BOM 材料行净尺寸唯一来源
                                        ("length_mm", "DECIMAL(18,2) NULL"),
                                        ("width_mm", "DECIMAL(18,2) NULL"),
                                        ("height_mm", "DECIMAL(18,2) NULL")):
                        exists = c.execute(_sqltext(
                            "SELECT COUNT(1) FROM INFORMATION_SCHEMA.COLUMNS "
                            "WHERE TABLE_NAME='material_master' AND COLUMN_NAME=:col"
                        ), {"col": _col}).scalar()
                        if not exists:
                            c.execute(_sqltext(
                                f"ALTER TABLE material_master ADD {_col} {_type}"
                            ))
                            c.commit()
                            print(f"[迁移][OK] material_master 补列 {_col} ✅")
            except Exception as e:                               # noqa: BLE001
                print("[迁移][警告] material_master 补列失败（继续读，失败原因见数据库错误）："
                      f"{type(e).__name__}: {str(e)[:160]}")
                return False
            _MIGRATED_TABLES.add(table)
            return True

        if table in ("erp_goods_product", "erp_goods_part", "erp_goods_other"):
            # ★ 2026-11-26：货品主档新增 fIfCategory（是否类货品）—— 老库补列与
            #   视图重建复用 biz_erp_goods_sync 的唯一实现，这里不另写一套 DDL。
            try:
                from business_logic import biz_erp_goods_sync as _gs
                _gs._ensure_table(crud.engine())
            except Exception as e:                               # noqa: BLE001
                print("[迁移][警告] erp_goods 补列失败（继续读，失败原因见数据库错误）："
                      f"{type(e).__name__}: {str(e)[:160]}")
                return False
            _MIGRATED_TABLES.add(table)
            return True

        # 其余表没有运行期补列需求，直接记下，后续读不再进这段
        _MIGRATED_TABLES.add(table)
        return True


def ensure_runtime_schema(tables=None):
    """显式执行运行期补列；供服务启动阶段调用，读请求不承担 DDL。"""
    selected = [tables] if isinstance(tables, str) else list(tables or crud.tables())
    failures = []
    for table in selected:
        try:
            ok = _ensure_runtime_columns(table)
            if ok is False:
                failures.append((table, RuntimeError(
                    "runtime schema migration failed; see warning above")))
        except Exception as exc:                                 # noqa: BLE001
            failures.append((table, exc))
            print("[迁移][警告] %s 运行期结构检查异常：%s: %s" %
                  (table, type(exc).__name__, str(exc)[:160]))
    return failures


def reset_runtime_columns_cache():
    """清掉「已补列」记忆（仅测试 / 手工排障用；正常启动迁移不需要）。"""
    with _MIGRATE_LOCK:
        _MIGRATED_TABLES.clear()


# ---------- 单位列（前端显示名称 / 数据库存编号，2026-11-07）----------
# 用户口径：「得转换为单位别名的单位，前端显示名称，数据库存编号，把 erp 同步下来的
# 单位全部都替换，别名就是编号，然后多个状态，erp对应，erp未对应」。
#   · 库里一律存 unit_alias.unit（编号：piece/kg/m/set/S052…）；
#   · 前端显示 unit_alias.alias（名称：个/公斤/米/套…）；
#   · 每个单位值带状态 erp对应 / erp未对应（编号能否在 erp_dict_unit 找到对应）。
# 只对 material_master 生效；unit_alias 是字典表（unit 列本身就是编号），
# unit_conversion 的 from_unit/to_unit 是**主键的一部分**，改编号会让旧规则查不到、
# 插出重复行 —— 那张表由 UnitDB.norm_unit 自行归一，绝不在写入侧改它。
UNIT_COLS = {
    "material_master": ("usage_unit", "purchase_unit", "price_unit"),
    # ★ 2026-11-19：工艺路线明细的「计价单位」也是业务单位列 —— 前端改下拉选择，
    #   写库侧同样过 to_code 归一（原来这一列没人归一，库里已混进 "0" 这种脏值）。
    "routing_detail":  ("price_unit",),
    "unit_alias":      ("unit",),
}

# 币种字典（前端下拉数据源；值与 ERP / 库内 currency 列一致）。
# ★ 2026-11-25 用户口径「币种也是下拉，不能手打」：字典放后端下发，前端只渲染。
CURRENCY_OPTIONS = (
    {"code": "RMB", "name": "人民币"},
    {"code": "USD", "name": "美元"},
    {"code": "EUR", "name": "欧元"},
    {"code": "HKD", "name": "港币"},
    {"code": "JPY", "name": "日元"},
    {"code": "GBP", "name": "英镑"},
    {"code": "TWD", "name": "新台币"},
)


def _unit_ctx():
    """一次拿到所有单位字典，避免逐行逐列查库。失败返回 None（前端退回原值显示）。

    ★ 2026-11-13 性能：整组字典冷建实测 462ms（多次查库），热读 3.7ms ——
      单位只在 ERP 同步时变，这里进程内缓存 120s，写库后由 reset_unit_ctx_cache() 立即失效。
    """
    _now = _time.time()
    if (_UNIT_CTX_CACHE["data"] is not None
            and (_now - _UNIT_CTX_CACHE["ts"]) < _UNIT_CTX_TTL):
        return _UNIT_CTX_CACHE["data"]
    try:
        from business_logic import biz_unit as _bu
        data = {
            "amap": _bu.alias_map(),
            "codes": _bu._code_set(),
            "cmap": _bu.code_alias_map(),
            "erp_names": _bu.erp_index()[0],
            "name_codes": _bu.erp_index()[1],
            "status": _bu.unit_status,
            "to_code": _bu.to_code,
            "options": _bu.unit_options(),
        }
    except Exception:                                            # noqa: BLE001
        return None
    _UNIT_CTX_CACHE["data"] = data
    _UNIT_CTX_CACHE["ts"] = _time.time()
    return data


def reset_unit_ctx_cache():
    """单位字典变了（ERP 同步 / 别名表写入）→ 立即失效，下次读重建。"""
    _UNIT_CTX_CACHE["data"] = None
    _UNIT_CTX_CACHE["ts"] = 0.0


def _sort_options():
    """material_master 类别下拉的数据源：{"code2name": {...}, "options": [...]}。

    ★ 2026-11-13 性能：原来走 biz_erp_autocode.sort_index()，它要读 goods_sort
      **加 app_material 全表（7.5 万行）**，冷建实测 542ms —— 而基础数据页只用到
      「类别编号 → 类别名」。这里只读 goods_sort（221 行，约 6ms），并按 goods_sort_merge
      剔掉已合并的废弃代号（与 sort_index 同口径，下拉里不会再出现废弃号）。
      结果进程内缓存 300s；ERP 同步后由 reset_sort_options_cache() 失效。
    """
    _now = _time.time()
    if (_SORT_MAP_CACHE["data"] is not None
            and (_now - _SORT_MAP_CACHE["ts"]) < _SORT_MAP_TTL):
        return _SORT_MAP_CACHE["data"]
    code2name = {}
    try:
        merged = {}
        try:
            from business_logic.biz_goods_sort_merge import merge_map as _merge
            merged = _merge() or {}
        except Exception:                                        # noqa: BLE001
            merged = {}
        with crud.engine().connect() as c:
            for _code, _name in c.execute(_sqltext(
                    "SELECT fsortcode, fsortname FROM goods_sort "
                    "WHERE LOWER(fsortcode) NOT IN ('fg sort', 'pt sort', 'rm sort')"
            )).fetchall():
                _cd = str(_code or "").strip()
                if _cd:
                    code2name[_cd] = str(_name or "").strip()
        for _old in merged:
            code2name.pop(_old, None)
            code2name.pop(str(_old).upper(), None)
    except Exception:                                            # noqa: BLE001
        code2name = {}                      # 类别库不可用：下拉退回空，不拖垮读表
    options = sorted([{"code": k, "name": v} for k, v in code2name.items()],
                     key=lambda x: (x["code"].startswith("RWD"), x["code"]))
    data = {"code2name": code2name, "options": options}
    _SORT_MAP_CACHE["data"] = data
    _SORT_MAP_CACHE["ts"] = _time.time()
    return data


def reset_sort_options_cache():
    """goods_sort / 合并表变了 → 类别下拉下次重新读。"""
    _SORT_MAP_CACHE["data"] = None
    _SORT_MAP_CACHE["ts"] = 0.0


# ============ 读：分页 + 跨列关键字搜索 ============
@db_session(begin=False)
def table_page(table, page=1, limit=50, order="", q="", file=None, ctx=None, conn=None, filters=None):
    """分页 + 跨列关键字搜索 + 按图纸过滤 + 字段筛选；返回 (rows, total)。

    方言：MSSQL 用 OFFSET...FETCH NEXT（须带 ORDER BY，未指定时默认首个业务主键）。
    ★ 2026-10-20：SQLite 分页（LIMIT...OFFSET）分支已随 sqlite 后端一并删除。
    ★ 2026-11-25（用户实报「物料库筛选字段都没了」）：filters = [{"col": 列名, "val": 值}]，
      列名必须在真实列清单里（白名单，防 ORDER BY/WHERE 注入），值按 LIKE 包含匹配，
      多条 AND 串联；与 q/图纸过滤共用同一份 where_sql，total 与分页不会错位。
    """
    cols = crud.cols_of(table)
    base = f"SELECT {', '.join(cols)} FROM {table}"
    params: dict = {}
    conds = []
    cast_t = "CAST({c} AS NVARCHAR(MAX))"
    # ① 按图纸（文件名）过滤 —— 走 SQL 层 IN，保证 total / 分页数与筛选一致
    ff = file_filter(table, file, ctx)
    if ff:
        fcol, fvals = ff
        if not fvals:                       # 该图纸不涉及此表任何数据 → 直接空结果
            return [], 0
        conds.append(f"{fcol} IN :flt")
        params["flt"] = sorted(fvals)
    # ①' 字段筛选（前端「＋筛选」/ 已筛条件）—— 列名白名单校验后才拼 SQL
    for i, f in enumerate(filters or []):
        if not isinstance(f, dict):
            continue
        col = str(f.get("col") or "").strip()
        val = str(f.get("val") or "").strip()
        if not col or not val or col not in cols:
            continue
        params[f"f{i}"] = f"%{val}%"
        conds.append(cast_t.format(c=col) + f" LIKE :f{i}")
    # ② 跨列关键字搜索
    if q:
        ors = []
        for i, c in enumerate(cols):
            params[f"q{i}"] = f"%{q}%"
            ors.append(cast_t.format(c=c) + f" LIKE :q{i}")
        conds.append("(" + " OR ".join(ors) + ")")
    # ③ ★ 2026-11-25 用户口径「分类不能用最顶层的 Fg Sort / Pt Sort / Rm Sort，
    #   不能加载这三条数据在树形表格」：goods_sort 读接口整体不返回类型根行，
    #   基础数据的类别表 / 树都看不到这三条（新增、保存仍可写）。
    if table == "goods_sort":
        conds.append("LOWER(fsortcode) NOT IN ('fg sort', 'pt sort', 'rm sort')")
    where_sql = (" WHERE " + " AND ".join(conds)) if conds else ""

    def _mk(sql):
        st = _sqltext(sql)
        if ff:
            st = st.bindparams(bindparam("flt", expanding=True))
        return st

    total = conn.execute(_mk(f"SELECT COUNT(*) FROM {table}{where_sql}"), params).scalar()
    # 校验 order 必须是真实列（防 ORDER BY 注入）；无效时回落首个业务主键
    eff_order = order if order in cols else crud.pk_of(table)[0]
    order_sql = f" ORDER BY {eff_order}"
    # SQL Server 分页语法（SQLite 后端已于 2026-10-06 移除，方言分支 2026-10-20 彻底删除）
    page_sql = f"{base}{where_sql}{order_sql} OFFSET :off ROWS FETCH NEXT :lim ROWS ONLY"
    params["off"] = (max(page, 1) - 1) * limit
    params["lim"] = limit
    rows = conn.execute(_mk(page_sql), params).mappings().all()
    out = [dict(r) for r in rows]
    # 类型根被去掉后，子类的「上级类别代号」不该再显示 Rm Sort 这类幽灵父级：
    # 显示层置空（不改库，ERP 同步会按原值回读）。
    if table == "goods_sort":
        for r in out:
            if str(r.get("fpsortcode") or "").strip().lower() in ("fg sort", "pt sort", "rm sort"):
                r["fpsortcode"] = ""
    return out, total


def read_response(table, page=1, limit=50, order="", q="", file=None, ctx=None, filters=None):
    """对外（路由层）的统一读响应：rows + total + 表元信息。

    file= 图纸文件名时按该图纸过滤（「以文件名贯穿」），total 也已过滤，分页不会错位。
    filters= [{"col": 列名, "val": 值}] 字段筛选，与分页/关键字/图纸过滤同一份 where。
    """
    if limit <= 0 or limit > 500:
        limit = 50
    rows, total = table_page(table, page, limit, order, q, file=file, ctx=ctx, filters=filters)
    # 给每行打「待补」标记（关键列空/0 → 缺口补入后还没补全，前端标红）
    cols = crud.cols_of(table)
    labels = column_labels(table)
    pend_cols = PENDING_RULES.get(table, ())
    for r in rows:
        miss = [COLUMN_LABELS.get(c, c) for c in pend_cols if _blank(r.get(c))]
        if miss:
            r["_pending"] = True
            r["_pending_cols"] = miss
        # ★ 2026-11-25 用户口径「基础数据还少了产品/部件分类库资料」：新接的
        #   erp_goods_* 表 synced_at 直出 datetime → JSON 里是 2026-11-05T15:09:56.820000，
        #   列宽被撑爆还看不清。时间列统一成「YYYY-MM-DD HH:MM:SS」（只改展示值，不改库）。
        for _c in TIME_COLS:
            _v = r.get(_c)
            if isinstance(_v, _dt):
                r[_c] = _v.strftime("%Y-%m-%d %H:%M:%S")

    # ★ 2026-11-07：单位列「前端显示名称 / 库存编号 / ERP对应状态」注入
    #   给每行加 _unit_info[col] = {code,name,state,label,erp_code,erp_name,color}；
    #   界面直接用 name 显示、state 画状态徽标，改值时只写 code。
    ucols = UNIT_COLS.get(table, ())
    uctx = _unit_ctx() if ucols else None
    if uctx:
        for r in rows:
            info = {}
            for c in ucols:
                v = r.get(c)
                if v is None or str(v).strip() == "":
                    continue
                info[c] = uctx["status"](v, amap=uctx["amap"], codes=uctx["codes"],
                                         erp_names=uctx["erp_names"],
                                         name_codes=uctx["name_codes"])
            r["_unit_info"] = info

    # ★ 2026-11-05：material_master 时注入 sort_options（goods_sort 字典）+ 每行 sort_name
    #   让前端基础数据页的 sort_code 列能渲染可搜索下拉（同 BOM 确认页口径）。
    sort_options = []
    code2name = {}
    if table == "material_master":
        try:
            _sm = _sort_options()
            code2name = _sm["code2name"]
            sort_options = _sm["options"]
        except Exception:                                          # noqa: BLE001
            sort_options = []
            code2name = {}

        # ★ 每行补 sort_name + erp_status_label（中文状态）
        #   erp_match_status 枚举：parsed_missing(解析补全数据)/erp_synced(ERP同步数据)
        #   /erp_pushed(已推送ERP成功)/erp_failed(ERP推送失败)
        STATUS_CN = {
            "parsed_missing": "解析补全数据",
            "erp_synced":     "ERP同步数据",
            "erp_pushed":     "已推送ERP成功",
            "erp_failed":     "ERP推送失败",
            # ★ 2026-11-23：图纸件/纯件号/自制件被误建进材料主档时用这个状态——
            #   它们不是采购物料，清掉假码后绝不能落回 parsed_missing 被批量推去 ERP 建档
            #   （ERP 货品没有删除接口，建错永久残留）。
            "erp_not_material": "非采购物料（不推送）",
        }
        STATUS_COLOR = {
            "parsed_missing": "#e67e22",   # 橙：待处理
            "erp_synced":     "#10b981",   # 绿：已同步
            "erp_pushed":     "#2563eb",   # 蓝：已推
            "erp_failed":     "#dc2626",   # 红：失败
            "erp_not_material": "#94a3b8", # 灰：非采购物料
        }
        for r in rows:
            sc = str(r.get("sort_code") or "").strip()
            r["sort_name"] = code2name.get(sc, "") if sc else ""
            # 状态推断：DB 里可能空 → 按现有字段推断
            ec = str(r.get("erp_goods_code") or "").strip()
            mc = str(r.get("material_code") or "").strip()
            ps = r.get("erp_pushed")
            ps_bool = ps in (True, 1, "1", "true", "True")
            raw_status = str(r.get("erp_match_status") or "").strip()
            # material_code 是 ERP 真实编码的判断：纯 ASCII（不含中文/*×/空格）且 ≥5 字符
            def _is_erp_code(s):
                if not s or len(s) < 5: return False
                # 含中文/×/空格/特殊符号 → 不是 ERP 编码
                import re
                if re.search(r'[^\x00-\x7F×\s*/\\*]', s): return False
                return True
            if ps_bool:
                s = "erp_pushed"
            elif raw_status and raw_status in STATUS_CN:
                s = raw_status
            elif ec or _is_erp_code(mc):
                s = "erp_synced"
            else:
                s = "parsed_missing"
            r["_erp_status"] = s
            r["erp_status_label"] = STATUS_CN.get(s, STATUS_CN["parsed_missing"])
            r["_erp_status_color"] = STATUS_COLOR.get(s, STATUS_COLOR["parsed_missing"])
            # ★ 2026-11-13：行内操作按钮由后端判定（原前端自己解释状态枚举：
            #   canPush = parsed_missing/erp_failed；needCode = canPush 且 material_code 为空）。
            #   状态语义只有一处真源，前端只负责按标志画按钮。
            r["can_push"] = s in ("parsed_missing", "erp_failed")
            r["can_autocode"] = r["can_push"] and not str(r.get("material_code") or "").strip()

    # ★ 2026-11-06：cad_parse_parts 注入上级 ERP 编号 + 上级名称
    #   parent 字段是上一级部件的 part_no —— 同一 pdf 里肯定能找到那条行
    #   用本地 dict lookup 即可，不用跨表 join
    if table == "cad_parse_parts" and rows:
        # 1) 先全表读取当前 pdf 所有 part 行（确保 parent 关联完整）
        _all_parts = crud.read_table("cad_parse_parts", {"pdf_name": file}) if file else rows
        # part_no → 行的映射（同一 pdf 里 part_no 基本唯一）
        _by_pno = {}
        for _p in _all_parts:
            _pno = str(_p.get("part_no") or "").strip()
            if _pno:
                _by_pno[_pno] = _p
        # 2) 逐行填 parent_erp_code + parent_name
        for r in rows:
            _parent = str(r.get("parent") or "").strip()
            if _parent and _parent in _by_pno:
                _sup = _by_pno[_parent]
                r["parent_name"] = str(_sup.get("name") or "").strip()
                # 上级 ERP 编号：优先 erp_material_code（ERP 匹配回填），否则 part_no
                _erp = str(_sup.get("erp_material_code") or "").strip()
                r["parent_erp_code"] = _erp or str(_sup.get("part_no") or "").strip()
            else:
                r["parent_name"] = ""
                r["parent_erp_code"] = ""

    # ★ 2026-11-27 用户口径「后端返回 1：是，0：否」：给货品行补人话字段，
    #   原值 fIfCategory 保留（单元格编辑与一键推送分流都仍按 1/0 判定）。
    if rows and any("fIfCategory" in r for r in rows):
        for r in rows:
            if "fIfCategory" in r:
                _v = str(r.get("fIfCategory") or "").strip()
                r["fIfCategoryText"] = "是" if _v == "1" else ("否" if _v == "0" else "")

    return {
        "rows": rows, "total": total,
        "meta": {
            "name": table,
            "label": TABLE_LABELS.get(table, table),
            "cols": cols,
            "labels": labels,
            "hidden": hidden_cols(table),
            "pk": crud.pk_of(table),
            "system": table in TABLE_SYSTEM,
            "file": file or "",
            # 该表支持「按当前图纸过滤」—— 前端据此决定要不要显示那个勾选（能力声明，不是业务规则）
            "file_filter": table in FILE_FILTER,
        },
        # ★ material_master 专属：goods_sort 下拉数据源（非 material_master 返回空数组）
        "sort_options": sort_options,
        # ★ 2026-11-07：单位下拉数据源 [{code,name,state,label,erp_code,color}]
        "unit_options": uctx["options"] if uctx else [],
        # ★ 2026-11-25：币种下拉数据源（所有表统一下发，前端只渲染）
        "currency_options": list(CURRENCY_OPTIONS),
    }


def meta_list():
    """所有表的元信息（前端下拉 + 列头 + 主键 + 是否系统表）。"""
    return {"tables": [
        {"name": t, "label": TABLE_LABELS.get(t, t),
         "pk": crud.pk_of(t), "cols": crud.cols_of(t),
         "labels": column_labels(t), "hidden": hidden_cols(t),
         "system": t in TABLE_SYSTEM, "file_filter": t in FILE_FILTER}
        for t in crud.tables()
    ]}


# ============ 写：upsert / delete ============
def upsert(table, body):
    """单行 upsert（存在即改、不存在即插），按业务主键判断。返回 'insert' / 'update'。"""
    _ensure_runtime_columns(table)
    body = dict(body or {})
    # ★ 2026-11-07：单位列写入一律归一成编号（前端可能把中文名/ERP代号传回来）。
    #   识别不了的值（—、元/m³ 等复合写法）保留原值，不猜、不静默改写。
    #   unit_alias 自身是字典表，跳过 —— 它的 unit 列就是用户手工维护的编号本身。
    if table in UNIT_COLS and table != "unit_alias":
        try:
            from business_logic import biz_unit as _bu
            for c in UNIT_COLS[table]:
                if c not in body or body[c] is None:
                    continue
                raw = str(body[c]).strip()
                if not raw:
                    continue
                code = _bu.to_code(raw)
                if code and code != raw:
                    body[c] = code
        except Exception:                                            # noqa: BLE001
            pass                    # 单位字典不可用时保持原值，不阻断写库
    payload = coerce_payload(table, body)

    # ★ 2026-11-13：material_master 的 category（类别列）按 sort_code 派生，真源放写库侧。
    #   原先前端在「选类别」onPick / 保存时手写 row.category = sort_name —— 同一口径两处实现，
    #   ERP 改了类别名后库里旧行不会跟着动，前端又把新名字算在 sort_name，两个字段互相矛盾。
    if table == "material_master" and "category" in crud.cols_of(table):
        _sc = str(payload.get("sort_code") or "").strip()
        if _sc:
            try:
                _nm = _sort_options()["code2name"].get(_sc)
            except Exception:                                    # noqa: BLE001
                _nm = None
            if _nm:
                payload["category"] = _nm

    pk = crud.pk_of(table)
    missing = [k for k in pk if str(payload.get(k) or "").strip() == ""]
    if missing:
        raise ValueError(f"缺少业务主键：{' / '.join(missing)}（{table} 的主键为 {pk}）")
    return crud.upsert_row(table, payload)


def delete(table, key):
    """按业务主键删除一行；key 为 {列名: 值}。返回影响行数。"""
    pk = crud.pk_of(table)
    if any(str(key.get(k) or "").strip() == "" for k in pk):
        raise ValueError(f"删除须提供完整业务主键：{', '.join(pk)}")
    return crud.delete_row(table, key)


if __name__ == "__main__":
    print("generic_table_api自检：")
    for t in crud.tables():
        print(f"  {t:<18} pk={crud.pk_of(t)} cols={len(crud.cols_of(t))} "
              f"{'（系统表）' if t in TABLE_SYSTEM else ''}")
