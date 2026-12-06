# -*- coding: utf-8 -*-
r"""
主数据种子（建表 + 幂等插入，直连数据库）
========================================
2026-10-09 由「演示数据表和插入.py」更名而来。

**更名原因**：原文件名里的「演示」是历史包袱 —— 它同时承担两件事，导致语义混乱：
  1. 建表 + 灌入**主数据**（物料/换算/工艺路线/引用配置）—— 这是系统运行必需的；
  2. 「演示模式」的样例数据源 —— 该模式已整体下线。
去掉演示模式后，第 1 件事才是它真正的职责，故更名为「主数据种子」。
注意：**本文件依然要保留**，因为未连数据库时 engine_bom.load_seed()
靠这里的 SEED_* 常量做主数据兜底；它不是演示数据，删了会导致离线无法启动。

用途：一次性把 CAD→BOM 智能体需要的「主数据种子 + 引用配置」建表并灌入数据库。

  · 多个建表逻辑（9 张表）：
      material_master / unit_conversion / routing_master / routing_detail
      material_density / unit_alias
      cad_parse_result（图纸解析缓存：整份 parts_json）
      cad_parse_parts （部件明细规范化：一行一部件，usage / usage_unit 为真列）
    ★ 2026-10-21 用户口径删除 fastener_keyword / material_alias / process_alias：
      紧固件关键词与材质别名本就对应物料库（名称即别名来源），工序别名就是
      routing_detail 的标准工序名，三张表属重复维护。归一词典改为「主数据派生 +
      REF_* 内置映射」，不再单独建表。
  · 数据主键 = 物料 key（match_key / material_key）
      - material_master  : PRIMARY KEY(match_key)             ← 物料 key 即主键
      - unit_conversion  : PRIMARY KEY(material_key, from_unit, to_unit)
      - routing_master   : PRIMARY KEY(routing_code)
      - routing_detail   : UNIQUE(routing_code, seq, proc_name) 防工序重复
  · 保证「不能重复插入」：所有写入走幂等 upsert（先按业务主键查，只插缺失行），
    SQLite / MySQL / SQL Server 通用；表上 PRIMARY KEY / UNIQUE 是第二道保险。

连接（默认，与 backend/engine_bom.py / master_data_crud.py / UI 界面 同源）：
  ★ 2026-10-20 起连接串不再写死，改读项目根 **config_app.json**（见 common/app_config.py）：
    { "db": { "server": ".\\SQLEXPRESS", "database": "FurnitureCADDB", ... } }
    优先级：环境变量（CAD_BOM_DB_* / CAD_BOM_SA_PWD） > config_app.json > 代码内置默认。
    默认值即原先的写死内容（.\SQLEXPRESS / FurnitureCADDB / Windows 集成登录），行为不变。
  完整字段说明见 docs/配置说明.md。

运行：
  python common/db_seed.py
数据来源：内嵌在本文件的 SEED_* / REF_* 常量（不依赖任何外部 json）；
改数据就改这里的常量，重跑本脚本即同步进库（已存在的主键会跳过，不会重复插入）。
"""

import json
import os
import re
from sqlalchemy import create_engine, text

# ==========================================================================
#  统一连接配置 —— 所有 py 都从这里取连接，保证数据同源
# ==========================================================================
HERE = os.path.dirname(os.path.abspath(__file__))       # common/（本文件所在目录）
_ROOT = os.path.dirname(HERE)                            # 项目根（2026-10-16 迁入 common/）

# ★ 2026-10-20：连接串改为读 **config_app.json**（common/app_config.py 统一提供）。
#   本文件此前**自己抄了一份**连接串，且 UID 与 db_common.py 不一致
#   （本文件 sa / db_common ljs）—— 同一套代码两个账号，属真实事故隐患。
#   现两处同源于 app_config，账号/服务器/库名改一处即可。
from common.app_config import db_odbc_trusted, db_odbc_sa   # noqa: E402

# ① 本机登录（Windows 集成身份验证）—— 默认
#   Encrypt=yes + TrustServerCertificate=yes：Driver 18 默认加密，不加后者会握手失败
CONN_TRUSTED = db_odbc_trusted()

# ② SQL 账号登录（备用）
CONN_SA = db_odbc_sa()

# ③ 后端选择：mssql（默认，本机登录）| raw（直接用环境变量里的 SQLAlchemy URL）
# ★ 2026-10-20 用户决策：**彻底删除 SQLite 相关逻辑** —— 不再有 sqlite 离线后端、
#   不再有 sqlite:/// 连接串兜底。本系统主数据全在 SQL Server，离线库拿不到单价，
#   算出来的价不可信（属误导性能力）。若仍设 CAD_BOM_BACKEND=sqlite → 直接抛错。
#   同时删除了原 CONN_SQLITE 常量与 detect_dialect 的 sqlite 分支。
#
# ★ 2026-10-20 去重（审计报告 §4-1）：本文件原先**自建一套** db_url()，与
#   common/db_common.py 的同名函数语义漂移（本文件返回 URL 对象/字符串混用，
#   db_common 统一返回字符串）。现改为**薄委托** db_common.db_url —— 连接串单一事实来源。
from common.db_common import db_url as _db_url_common  # noqa: E402

DEFAULT_BACKEND = os.environ.get("CAD_BOM_BACKEND", "mssql").strip().lower()

SQLITE_REMOVED_MSG = (
    "SQLite 已从本项目彻底移除：主数据全在 SQL Server，离线库拿不到单价、算出来的价不可信。\n"
    "请改用：\n"
    "  1) 直接连本机 SQL Server（默认）：不要设置 CAD_BOM_BACKEND；\n"
    "  2) 指定其它实例：set CAD_BOM_ODBC=DRIVER={ODBC Driver 18 for SQL Server};SERVER=...;DATABASE=...\n"
    "  3) 运维注入完整连接串：set CAD_BOM_BACKEND=raw 且 set CAD_BOM_DB_URL=mssql+pyodbc://..."
)


def db_url():
    """连接串（→ 委托 common.db_common.db_url，单一事实来源，2026-10-20 去重）。"""
    return _db_url_common()


DB_URL = db_url()


def detect_dialect(url):
    """识别连接串方言。sqlite 已于 2026-10-20 彻底移除 → 直接抛错，不再静默降级。"""
    s = str(url)
    if s.startswith("sqlite"):
        raise RuntimeError(SQLITE_REMOVED_MSG)
    if s.startswith("mysql"):
        return "mysql"
    return "mssql"


# ==========================================================================
#  建表逻辑（9 张表，物料 key / 文件名为键）
# ==========================================================================
def schema_sql(dialect):
    """返回建表 DDL（多条 CREATE TABLE）。已按方言处理：
    mssql(T-SQL) / mysql 两套：自增、注释、唯一约束写法各不相同。
    ★ 2026-10-20：sqlite 方言分支已彻底删除（用户决策）。传入 sqlite 直接抛错。"""
    if dialect == "sqlite":
        raise RuntimeError(SQLITE_REMOVED_MSG)
    if dialect == "mssql":                                  # SQL Server / T-SQL
        auto = "BIGINT IDENTITY(1,1) PRIMARY KEY"           # 无 AUTO_INCREMENT，用 IDENTITY
        ts = "DATETIME DEFAULT CURRENT_TIMESTAMP"           # 无 ON UPDATE CURRENT_TIMESTAMP
        int_type = "TINYINT"
        varchar = "NVARCHAR"                                # 中文 / m² 等用 NVARCHAR 最稳
        jtype = "NVARCHAR(MAX)"                             # T-SQL 无 JSON 类型，用 NVARCHAR(MAX)
        cmt = lambda s: ""                                  # T-SQL 不支持内联 COMMENT
        uniq = lambda name, cols: f"CONSTRAINT {name} UNIQUE ({cols})"
        ifne = ""                                           # T-SQL 不支持 CREATE TABLE IF NOT EXISTS
    else:  # mysql
        auto = "BIGINT AUTO_INCREMENT PRIMARY KEY"
        ts = "DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"
        int_type = "TINYINT"
        varchar = "VARCHAR"
        jtype = "JSON"
        cmt = lambda s: f" COMMENT '{s}'"
        uniq = lambda name, cols: f"UNIQUE KEY {name} ({cols})"
        ifne = "IF NOT EXISTS "

    return f"""
CREATE TABLE {ifne}material_master (
    material_code   {varchar}(32)    NOT NULL,
    match_key       {varchar}(32)    NOT NULL PRIMARY KEY{cmt('物料 key（对齐大模型归一后的 material）')},
    name            {varchar}(64)    NOT NULL,
    category        {varchar}(32)        NULL,
    density         DECIMAL(8,4)       NULL,
    price           DECIMAL(12,4)  NOT NULL{cmt('元 / 采购单位')},
    usage_unit      {varchar}(8)     NOT NULL,
    purchase_unit   {varchar}(8)     NOT NULL,
    price_unit      {varchar}(8)         NULL,
    currency        {varchar}(8)     DEFAULT 'RMB',
    spec_note       {varchar}(64)        NULL,
    brand           {varchar}(64)        NULL{cmt('品牌（百隆Blum/海蒂诗Hettich/东泰DTC/酷家乐…）')},
    std_thickness   DECIMAL(6,2)         NULL{cmt('标准厚度 mm（板材/封边条）')},
    finish          {varchar}(64)        NULL{cmt('饰面花色（M11暖白/胡桃木纹/肤感…）')},
    supplier        {varchar}(64)        NULL{cmt('主供应商（家具厂/经销商）')},
    price_basis     {varchar}(20)        NULL{cmt('计价基准说明（张/㎡/m/个/支/盒）')},
    erp_pushed      BIT              DEFAULT 0{cmt('是否已推 ERP RmData_Inter（0未推 1已推）')},
    erp_goods_code  {varchar}(35)        NULL{cmt('ERP 生成的 fGoodsCode（推完写回）')},
    updated_at      {ts}
){cmt('物料主数据（材料库，主键=物料key）')};

CREATE TABLE {ifne}unit_conversion (
    material_key    {varchar}(32)    NOT NULL DEFAULT '*'{cmt('物料 key；* = 通用规则')},
    from_unit       {varchar}(16)    NOT NULL{cmt('用量单位（BOM 口径）')},
    to_unit         {varchar}(16)    NOT NULL{cmt('采购单位（供应商口径）')},
    factor          DECIMAL(18,6)  NOT NULL{cmt('1 个 to_unit = factor 个 from_unit')},
    dimension       {varchar}(16)        NULL,
    round_up        {int_type}     NOT NULL DEFAULT 0,
    note            {varchar}(128)       NULL,
    updated_at      {ts},
    PRIMARY KEY (material_key, from_unit, to_unit){cmt('物料 key + 单位对 = 唯一，防重复')}
);

CREATE TABLE {ifne}routing_master (
    routing_code    {varchar}(256)   NOT NULL PRIMARY KEY{cmt('工艺路线编码 = owner_type:owner_code；原 32 过短，owner_type=drawing 时长图纸名会截断')},
    owner_code      {varchar}(256)   NOT NULL,
    owner_type      {varchar}(8)     NOT NULL{cmt('product / component')},
    name            {varchar}(64)        NULL,
    version         {varchar}(16)        NULL,
    updated_at      {ts}
){cmt('工艺路线主表（按 产品/部件 归属）')};

CREATE TABLE {ifne}routing_detail (
    id              {auto},
    routing_code    {varchar}(256)   NOT NULL,
    seq             INT            NOT NULL,
    proc_name       {varchar}(32)    NOT NULL,
    unit_price      DECIMAL(12,4)  NOT NULL{cmt('加工 1 次的价格（元/次）')},
    std_hours       DECIMAL(10,4)      NULL{cmt('加工 1 次的标准工时（小时/次）；对应 unit_price 的计价单位')},
    price_unit      {varchar}(8)     NOT NULL{cmt('计价单位：piece=每件 / kg=每公斤')},
    currency        {varchar}(8)     DEFAULT 'RMB',
    process_category {varchar}(16)   NULL{cmt('制程名称：由 ERP 制程（fMRName）回填；原「工序类别」语义已于 2026-11-04 改口径')},
    proc_code       {varchar}(64)    NULL{cmt('ERP 工序代号（数夫 fPrcCode），按工序名逐字匹配回填')},
    mr_code         {varchar}(64)    NULL{cmt('ERP 制程代号（数夫 fMRCode）')},
    move_type       INT               NULL{cmt('移转方式：1=流程移转 / 2=入库（数夫 fMoveType，经 BOM009_FrmMRouting 按工序代号回填）')},
    stk_code        {varchar}(32)    NULL{cmt('仓库代号（数夫 fStkCode，经 BOM009_FrmMRouting 按工序代号回填）')},
    updated_at      {ts},
    {uniq('uk_route_proc', 'routing_code, seq, proc_name')}{cmt('同一路线下工序不重复')}
);

-- ---- 引用/配置表（密度 / 单位别名；其余归一词典并入代码默认，不再单独建表） ----
CREATE TABLE {ifne}material_density (
    match_key       {varchar}(32)    NOT NULL PRIMARY KEY{cmt('物料 key；_default=缺省密度')},
    density         DECIMAL(10,4)  NOT NULL{cmt('g/cm³')},
    note            {varchar}(128)       NULL,
    updated_at      {ts}
){cmt('材料密度表（替代代码里的 CONFIG.density 字典）')};

CREATE TABLE {ifne}unit_alias (
    alias           {varchar}(32)    NOT NULL PRIMARY KEY{cmt('中文/包装写法，如 吨/盒/个')},
    unit            {varchar}(16)    NOT NULL{cmt('归一后的内部单位键，如 t/box/piece')},
    note            {varchar}(128)       NULL,
    updated_at      {ts}
){cmt('单位别名表（替代 _UNIT_ALIAS）')};

-- ---- 图纸解析结果（大模型识图结果落库，第二次按文件名直接读，不再调 API） ----
CREATE TABLE {ifne}cad_parse_result (
    pdf_name        {varchar}(128)   NOT NULL PRIMARY KEY{cmt('识别键 = PDF 文件名（不含扩展名）')},
    pdf_path        {varchar}(512)       NULL{cmt('原始 PDF 全路径')},
    product_name    {varchar}(64)        NULL{cmt('总装图识别出的产品名')},
    product_no      {varchar}(64)        NULL{cmt('产品图号')},
    img_dir         {varchar}(512)       NULL{cmt('页面图片目录（界面按此目录展示图纸）')},
    page_count      INT                  NULL{cmt('PDF 页数')},
    parts_json      {jtype}          NOT NULL{cmt('部件明细（模型解析 + 人工修订后的权威数据）')},
    assemblies_json {jtype}              NULL{cmt('总装图识别出的子部件 / 外购件')},
    source          {varchar}(16)        NULL{cmt('vlm=模型解析 / manual=人工修订')},
    updated_at      {ts}
){cmt('CAD 图纸解析结果缓存（按文件名复用，避免重复调大模型）')};

-- ---- 部件明细规范化表：把 parts_json 摊平成「一行一部件」----
-- 用量(usage) 与用量单位(usage_unit) 独立成**真列**，可直接 SQL 统计 / UPDATE 修订，
-- 不再埋在 JSON 里靠程序解析；老库靠 migrate_parse_parts() 迁移，读不到就回退 parts_json。
CREATE TABLE {ifne}cad_parse_parts (
    pdf_name        {varchar}(128)   NOT NULL{cmt('识别键 = PDF 文件名（FK → cad_parse_result.pdf_name）')},
    seq             INT              NOT NULL{cmt('部件行序号（同一图纸内从 0 递增）')},
    part_no         {varchar}(64)        NULL{cmt('部件图号')},
    name            {varchar}(128)       NULL{cmt('部件名称')},
    spec            {varchar}(256)       NULL{cmt('规格（含工程师原始标注）')},
    material        {varchar}(64)        NULL{cmt('材质·计价键（只放真材质，如 316L / 多层板）')},
    part_type       {varchar}(64)        NULL{cmt('构件/板件类型（方管/圆管/PLY18/MDF25/银镜/木饰面/铰链…），与 material 互斥，只展示与工艺用')},
    material_tag    {varchar}(32)        NULL{cmt('备注右侧独立料别列（S料/R料）；空=该行没有标签')},
    qty             DECIMAL(18,4)        NULL{cmt('件数（BOM 装配数量，计价乘数）')},
    usage           DECIMAL(18,4)        NULL{cmt('【用量】该行总耗量 = 单件量 × 件数')},
    usage_unit      {varchar}(16)        NULL{cmt('【用量单位】kg / piece / m / m²')},
    purchase_unit   {varchar}(16)        NULL{cmt('采购单位（冗余存一份，便于核对）')},
    source          {varchar}(64)        NULL{cmt('所属部件代号')},
    make_type       {varchar}(16)        NULL{cmt('自制 / 外购')},
    level           {varchar}(8)         NULL{cmt('分层BOM层级（产品=0；顶层部件=1；子部件=2…）')},
    parent          {varchar}(64)        NULL{cmt('父节点代号（所属部件，如 UPPER1；产品层为空）')},
    node_type       {varchar}(8)         NULL{cmt('节点类型：P=部件 / A=装配结构 / ROOT=产品')},
    erp_material_code {varchar}(64)      NULL{cmt('ERP 物料编码（按 match_key=设计图纸编码 匹配得到）')},
    erp_match_status  {varchar}(32)      NULL{cmt('ERP 匹配状态：matched/matched_by_name/manual/approved(已审核)/autocode/ambiguous/not_found')},
    erp_type          {varchar}(16)      NULL{cmt('drawing_spec.erp_type（自制/外购参考，不覆盖 make_type）')},
    sort_code         {varchar}(64)      NULL{cmt('数夫分类编号 SortCode（解析读出或 ERP 取号回写，GetAutoCodeValue 规则键）')},
    drawing_no        {varchar}(128)     NULL{cmt('【来源图号】这一行部件从哪张图纸读出来的（只存图纸真图号；产品名兜底号不落此列，缺失为空）')},
    net_l             DECIMAL(18,3)      NULL{cmt('【净长 mm】推 ERP 的 fnl：外购材料取 ERP 物料主档，自制件解析规格串（解析落库即写）')},
    net_w             DECIMAL(18,3)      NULL{cmt('【净宽 mm】推 ERP 的 fnw：外购材料取 ERP 物料主档，自制件解析规格串')},
    net_h             DECIMAL(18,3)      NULL{cmt('【净高 mm】推 ERP 的 fnh：外购材料取 ERP 物料主档，自制件解析规格串（板件=厚度）')},
    net_src           {varchar}(16)      NULL{cmt('净尺寸来源：erp=ERP 物料主档 / spec=规格串解析 / manual=人工填')},
    processes_json  {jtype}              NULL{cmt('工序明细 [{name,times}]')},
    extra_json      {jtype}              NULL{cmt('其余字段（weight_kg / geom 等）保底不丢数据')},
    source_flag     {varchar}(16)        NULL{cmt('vlm=模型解析 / manual=人工修订')},
    updated_at      {ts},
    PRIMARY KEY (pdf_name, seq)
){cmt('CAD 部件明细（一行一部件，用量与用量单位独立成列）')};

-- ---- BOM 版本快照：同一文件每次保存一版，支持版本间差异对比 ----
-- 版本事实来源是 cad_parse_parts（人工保存也写这张表），
-- parts_json 存规范化后的快照行，content_hash 用于「内容未变不新增版本」去重。
CREATE TABLE {ifne}cad_bom_version (
    pdf_name        {varchar}(128)   NOT NULL{cmt('文件名（不含扩展名）= 全局唯一索引键')},
    version_no      INT              NOT NULL{cmt('版本号（同一文件从 1 递增）')},
    content_hash    {varchar}(40)     NOT NULL{cmt('规范化 BOM 内容 SHA1（去重/判断当前版本）')},
    product_name    {varchar}(128)        NULL{cmt('版本对应的产品名')},
    source          {varchar}(32)         NULL{cmt('baseline/cad/vlm/img/genbom/manual')},
    note            {varchar}(500)        NULL{cmt('版本说明（解析保存 / 人工修订 / 基线）')},
    row_count       INT                   NULL{cmt('BOM 行数快照')},
    summary_json    {jtype}               NULL{cmt('版本汇总（材料/部件/产品行数）')},
    parts_json      {jtype}           NOT NULL{cmt('规范化 BOM 快照行（版本对比事实来源）')},
    created_at      {ts},
    created_by_code {varchar}(64)         NULL,
    created_by_name {varchar}(128)        NULL,
    PRIMARY KEY (pdf_name, version_no)
){cmt('BOM 版本快照（按 pdf_name + version_no 唯一）')};

-- ---- 文件名索引主表：图纸不跨层传递，一切以文件名为索引 ----
-- cad_parse_result / cad_parse_parts 都以 pdf_name 引用它；
-- 核心在解析保存时 upsert、估价时刷新 last_estimate_*（缺表自动补建，零迁移）。
CREATE TABLE {ifne}drawing_master (
    pdf_name         {varchar}(128)  NOT NULL PRIMARY KEY{cmt('文件名（不含扩展名）= 全局唯一索引键')},
    product_name     {varchar}(64)        NULL,
    product_no       {varchar}(64)        NULL,
    page_count       INT                  NULL{cmt('PDF 页数')},
    source           {varchar}(16)        NULL{cmt('vlm / local / manual')},
    img_dir          {varchar}(512)       NULL,
    part_count       INT                  NULL{cmt('外购材料数（解析保存时快照；2026-11-19 口径：自制行不计，列名沿用旧名免迁移）')},
    asm_count        INT                  NULL{cmt('部件数（自制；含部件图纸行。2026-11-19 口径）')},
    first_seen_at    {ts},
    last_parsed_at   DATETIME             NULL,
    last_estimate_at DATETIME             NULL{cmt('最近估价时间')},
    last_total       DECIMAL(12,2)        NULL{cmt('最近估价总成本（元）')},
    note             {varchar}(500)       NULL
){cmt('图纸索引主表（按文件名登记每份图纸的解析与估价记录）')};

-- ---- 人工确认样本库（2026-10-23）：确认过的 BOM 行沉淀成「口径」，供后续同类图纸沿用 ----
-- 行级确认态（confirm_state/confirm_by/confirm_at）随部件行走 parts_json 与
-- cad_parse_parts.extra_json，不占真列；本表只存**跨图纸**复用的口径样本。
CREATE TABLE {ifne}parse_confirm_sample (
    id             {auto},
    sample_key     {varchar}(256)   NOT NULL{cmt('样本键 = 归一产品名|归一部件名')},
    pdf_name       {varchar}(128)       NULL{cmt('来源图纸（文件名）')},
    product_name   {varchar}(128)       NULL{cmt('产品名（图纸/文件名）')},
    category       {varchar}(32)        NULL{cmt('品类关键词（床头柜/鞋柜/书柜…）')},
    part_name      {varchar}(128)   NOT NULL{cmt('部件名称')},
    part_no        {varchar}(64)        NULL,
    spec           {varchar}(256)       NULL{cmt('人工确认后的规格原值')},
    spec_pattern   {varchar}(64)        NULL{cmt('规格写法模板（数字占位，如 ###x###x##）')},
    material       {varchar}(64)        NULL{cmt('材质键（计价键）')},
    part_type      {varchar}(64)        NULL,
    qty            DECIMAL(18,4)        NULL,
    usage          DECIMAL(18,4)        NULL,
    usage_unit     {varchar}(16)        NULL,
    make_type      {varchar}(16)        NULL,
    parent         {varchar}(64)        NULL,
    confirm_state  {varchar}(16)        NULL{cmt('confirmed=已确认 / edited=人工修正')},
    confirm_by     {varchar}(64)        NULL,
    confirm_at     DATETIME             NULL,
    note           {varchar}(500)       NULL,
    hit_count      INT                  NULL{cmt('命中次数（被检索引用到的次数）')},
    created_at     {ts},
    updated_at     {ts},
    {uniq('uk_parse_confirm_sample', 'sample_key')}
){cmt('人工确认样本库（AI 反馈闭环：确认过的行 → 下次同类图纸的提示词口径）')};
"""

# 建表顺序（含外键语义上的先后；本 schema 未建外键，仅保证可读性）
ALL_TABLES = [
    "material_master", "unit_conversion", "routing_master", "routing_detail",
    "material_density", "unit_alias",
    "drawing_master", "cad_parse_result", "cad_parse_parts",
    "parse_confirm_sample",
]

# 各表的业务主键：用于「已存在就不插」的幂等判断
TABLE_KEYS = {
    "material_master":  ["match_key"],
    "unit_conversion":  ["material_key", "from_unit", "to_unit"],
    "routing_master":   ["routing_code"],
    "routing_detail":   ["routing_code", "seq", "proc_name"],
    "material_density": ["match_key"],
    "unit_alias":       ["alias"],
    "drawing_master":   ["pdf_name"],
    "cad_parse_result": ["pdf_name"],
    "cad_parse_parts":  ["pdf_name", "seq"],
    "parse_confirm_sample": ["sample_key"],
}

_CORE = None


def core():
    """载入同目录的核心 backend/engine_bom.py（迁移时复用它的行构造逻辑，避免两套口径漂移）。"""
    global _CORE
    if _CORE is None:
        import importlib.util
        p = os.path.join(_ROOT, "backend", "engine_bom.py")
        spec = importlib.util.spec_from_file_location("cad_core", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _CORE = mod
    return _CORE


def migrate_parse_parts(conn):
    """老库升级：把 cad_parse_result.parts_json 里的部件数组拆成行写入 cad_parse_parts。

    幂等：某 pdf_name 在新表里已有行就整份跳过（人工修订过的数据不覆盖）。
    用量单位缺失时兜底 purchase_unit；两者都缺就留 NULL——绝不静默填 kg 造出假数据。
    返回迁入的行数。"""
    try:
        rows = conn.execute(text(
            "SELECT pdf_name, parts_json, source FROM cad_parse_result")).fetchall()
    except Exception as e:
        print(f"[迁移] 读 cad_parse_result 失败（跳过部件表迁移）：{e}")
        return 0
    if not rows:
        return 0
    try:
        mk = core()._part_row
    except Exception as e:
        print(f"[迁移] 载入核心失败（跳过部件表迁移）：{e}")
        return 0
    n = 0
    for pdf, pj, src in rows:
        if not pdf:
            continue
        try:
            have = conn.execute(text("SELECT COUNT(*) FROM cad_parse_parts WHERE pdf_name = :k"),
                                {"k": pdf}).scalar()
        except Exception as e:
            print(f"[迁移] 查 cad_parse_parts 失败（跳过）：{e}")
            break
        if have:                       # 已有（多半是人工修订过的）→ 不动
            continue
        try:
            parts = json.loads(pj) if pj else []
        except (TypeError, ValueError):
            parts = []
        for i, p in enumerate(parts or []):
            if not isinstance(p, dict):
                continue
            r = mk(pdf, i, p, src or "vlm")
            cols = ",".join(r.keys())
            ph = ",".join(":" + c for c in r.keys())
            conn.execute(text(f"INSERT INTO cad_parse_parts ({cols}) VALUES ({ph})"), r)
            n += 1
    return n


def split_ddl(sql):
    """按 ';' 拆成单条语句（本 DDL 内部无分号，安全）。"""
    return [s.strip() for s in sql.split(";") if s.strip()]


def ddl_table_names(sql):
    """从 DDL 里抽出表名，用于 SQL Server 侧的「已存在则跳过」判断。"""
    return re.findall(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_]\w*)", sql, flags=re.I)


def existing_tables(conn, dialect):
    """取库内已有表名。★ 2026-10-20：sqlite 分支已删除（sqlite_master 查询一并移除）。"""
    if dialect == "mssql":
        try:
            return {r[0] for r in conn.execute(text(
                "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_TYPE='BASE TABLE'"))}
        except Exception:
            return set()
    try:
        return {r[0] for r in conn.execute(text("SHOW TABLES"))}
    except Exception:
        return set()


def upsert_rows(conn, table, columns, rows):
    """幂等插入：业务主键已存在则跳过 —— **先查后插**，各库通用。

    不用 INSERT IGNORE / ON DUPLICATE 这类方言语法（SQL Server 根本没有 INSERT IGNORE），
    改为按业务主键比对，只插真正缺失的行。返回 (实际新增, 因重复跳过)。
    """
    if not rows:
        return 0, 0
    keys = TABLE_KEYS.get(table, [columns[0]])
    existing = set()
    try:
        for r in conn.execute(text(f"SELECT {', '.join(keys)} FROM {table}")):
            existing.add(tuple(r))
    except Exception:
        existing = set()                       # 取不到（表不存在等）→ 交给 PK 约束兜底
    idx = [columns.index(k) for k in keys]
    fresh = [r for r in rows if tuple(r[i] for i in idx) not in existing]
    if fresh:
        sql = (f"INSERT INTO {table} ({', '.join(columns)}) "
               f"VALUES ({', '.join(':' + c for c in columns)})")
        conn.execute(text(sql), [dict(zip(columns, r)) for r in fresh])
    return len(fresh), len(rows) - len(fresh)


def _dim_of(unit):
    """单位 → 量纲（★ 2026-10-30：收敛到 common.units，不再自建第 4 份映射）。

    原本地手写表 {kg:mass, 张:count, …} 与引擎 bom_units / GMAS biz_geom_gate
    各有一套 —— 同单位多答案。现在统一走 common.units.dim_of（form 独立维度）。"""
    from common.units import dim_of
    return dim_of(unit)


# ==========================================================================
#  内置主数据种子（数据内嵌本文件 —— 不依赖任何外部 json）
#  改数据直接改下面这些常量，重跑本脚本即同步进库（已存在的主键会跳过）。
# ==========================================================================
SEED_MATERIALS = [
    # ───────────── 基础结构料（保留：钢/铝/塑料，家具框架与机械件仍用） ─────────────
    {"key": "Q235",   "name": "Q235 冷轧钢",   "category": "钢材",   "density": 7.85, "price": 4200.0, "usage_unit": "kg", "purchase_unit": "t"},
    {"key": "Q345",   "name": "Q345 低合金钢", "category": "钢材",   "density": 7.85, "price": 4600.0, "usage_unit": "kg", "purchase_unit": "t"},
    {"key": "SUS304", "name": "SUS304 不锈钢", "category": "不锈钢", "density": 7.93, "price": 16000.0, "usage_unit": "kg", "purchase_unit": "t"},
    {"key": "AL",     "name": "铝合金",        "category": "铝",     "density": 2.70, "price": 20000.0, "usage_unit": "kg", "purchase_unit": "t"},
    {"key": "PA6",    "name": "PA6 尼龙",      "category": "塑料",   "density": 1.14, "price": 18000.0, "usage_unit": "kg", "purchase_unit": "t"},
    {"key": "TPU",    "name": "TPU",           "category": "塑料",   "density": 1.20, "price": 25000.0, "usage_unit": "kg", "purchase_unit": "t"},
    {"key": "EVA",    "name": "EVA",           "category": "塑料",   "density": 0.95, "price": 12000.0, "usage_unit": "kg", "purchase_unit": "t"},
    {"key": "M6螺丝", "name": "内六角 M6 螺丝", "category": "紧固件", "density": None, "price": 15.0,  "usage_unit": "piece", "purchase_unit": "盒"},
    {"key": "M6铆钉", "name": "M6 铆钉",       "category": "紧固件", "density": None, "price": 80.0,  "usage_unit": "piece", "purchase_unit": "盒"},
    {"key": "M6螺母", "name": "M6 螺母",       "category": "紧固件", "density": None, "price": 60.0,  "usage_unit": "piece", "purchase_unit": "盒"},
    {"key": "塑料垫", "name": "塑料垫",         "category": "紧固件", "density": None, "price": 30.0,  "usage_unit": "piece", "purchase_unit": "包"},

    # ───────────── 板材（用量按㎡、采购按「张」，计价基准与花色/厚度见扩展列） ─────────────
    # 参考价均为「元/张（1220×2440）」行业参考价，落地请以贵厂采购价校准；密度单位 g/cm³
    {"key": "PB18",   "name": "刨花板 18mm 三胺双贴面", "category": "板材", "density": 0.65, "price": 120.0,
     "usage_unit": "m2", "purchase_unit": "张", "std_thickness": 18, "finish": "三胺双贴面(花色可选)", "price_basis": "张(≈2.98㎡)", "spec_note": "颗粒板/蔗渣板"},
    {"key": "MDF18",  "name": "中纤板 18mm",           "category": "板材", "density": 0.75, "price": 110.0,
     "usage_unit": "m2", "purchase_unit": "张", "std_thickness": 18, "finish": "单/双贴面可选", "price_basis": "张(≈2.98㎡)", "spec_note": "密度板/MDF"},
    {"key": "PLY18",  "name": "多层实木板 18mm",        "category": "板材", "density": 0.62, "price": 175.0,
     "usage_unit": "m2", "purchase_unit": "张", "std_thickness": 18, "finish": "可选花色", "price_basis": "张(≈2.98㎡)", "spec_note": "胶合板"},
    {"key": "ECO18",  "name": "生态板 18mm 免漆",       "category": "板材", "density": 0.55, "price": 200.0,
     "usage_unit": "m2", "purchase_unit": "张", "std_thickness": 18, "finish": "三胺免漆(花色可选)", "price_basis": "张(≈2.98㎡)", "spec_note": "细木工板/马六甲"},
    {"key": "OSB18",  "name": "欧松板 18mm",            "category": "板材", "density": 0.64, "price": 160.0,
     "usage_unit": "m2", "purchase_unit": "张", "std_thickness": 18, "finish": "素板/可贴面", "price_basis": "张(≈2.98㎡)", "spec_note": "定向刨花板 OSB"},
    {"key": "FJW18",  "name": "指接板 18mm 橡胶木",     "category": "板材", "density": 0.60, "price": 240.0,
     "usage_unit": "m2", "purchase_unit": "张", "std_thickness": 18, "finish": "实木指接", "price_basis": "张(≈2.98㎡)", "spec_note": "集成材"},
    {"key": "SW18",   "name": "实木板 18mm 橡木",       "category": "板材", "density": 0.75, "price": 600.0,
     "usage_unit": "m2", "purchase_unit": "张", "std_thickness": 18, "finish": "原木/木皮", "price_basis": "张(≈2.98㎡)", "spec_note": "原木板材"},
    {"key": "AC5",    "name": "亚克力板 5mm",           "category": "板材", "density": 1.19, "price": 150.0,
     "usage_unit": "m2", "purchase_unit": "张", "std_thickness": 5,  "finish": "透明/色板", "price_basis": "张(≈2.98㎡)", "spec_note": "有机玻璃 PMMA"},
    {"key": "PVC18",  "name": "PVC 板 18mm",            "category": "板材", "density": 1.40, "price": 95.0,
     "usage_unit": "m2", "purchase_unit": "张", "std_thickness": 18, "finish": "素色", "price_basis": "张(≈2.98㎡)", "spec_note": "塑料板"},
    {"key": "FRB",    "name": "防火板 0.8mm 贴面",      "category": "板材", "density": 1.40, "price": 60.0,
     "usage_unit": "m2", "purchase_unit": "张", "std_thickness": 0.8, "finish": "花色可选", "price_basis": "张(≈2.98㎡)", "spec_note": "耐火板/威盛亚"},

    # ───────────── 封边条（用量按 m 长度，采购按 m 计价） ─────────────
    {"key": "EDGE_PVC", "name": "PVC 封边条 0.5mm",  "category": "封边条", "density": 1.40, "price": 0.50,
     "usage_unit": "m", "purchase_unit": "m", "std_thickness": 0.5, "brand": "国产", "price_basis": "元/m"},
    {"key": "EDGE_ABS", "name": "ABS 封边条 0.5mm",  "category": "封边条", "density": 1.05, "price": 1.20,
     "usage_unit": "m", "purchase_unit": "m", "std_thickness": 0.5, "brand": "国产/进口", "price_basis": "元/m"},
    {"key": "EDGE_AC",  "name": "亚克力封边条",       "category": "封边条", "density": 1.19, "price": 2.50,
     "usage_unit": "m", "purchase_unit": "m", "std_thickness": 1.0, "price_basis": "元/m"},
    {"key": "EDGE_3D",  "name": "3D 封边条",          "category": "封边条", "density": 1.20, "price": 3.50,
     "usage_unit": "m", "purchase_unit": "m", "std_thickness": 1.5, "price_basis": "元/m"},

    # ───────────── 软体 / 沙发 / 床垫（2026-10-16c 补） ─────────────
    # 原库只有 板材·五金·辅材 三类，软体品类一条都没有 → 抽出来也缺价缺密度（材料费静默 0）。
    # ⚠ 价格均为【参考价·待核】，必须用品类 ERP 主数据替换；density 单位 g/cm³（与板材同口径）。
    {"key": "SPONGE25", "name": "海绵 25#（普通）",   "category": "软体", "density": 0.025, "price": 260.0,
     "usage_unit": "m3", "purchase_unit": "m3", "price_basis": "元/m³（参考价·待核）", "spec_note": "密度25kg/m³ 背棉/扶手棉常用"},
    {"key": "SPONGE35", "name": "海绵 35#（高回弹）", "category": "软体", "density": 0.035, "price": 380.0,
     "usage_unit": "m3", "purchase_unit": "m3", "price_basis": "元/m³（参考价·待核）", "spec_note": "密度35kg/m³ 座棉常用"},
    {"key": "MEMFOAM",  "name": "记忆棉（慢回弹）",   "category": "软体", "density": 0.050, "price": 900.0,
     "usage_unit": "m3", "purchase_unit": "m3", "price_basis": "元/m³（参考价·待核）", "spec_note": "慢回弹/太空棉"},
    {"key": "LATEX",    "name": "乳胶（天然乳胶片）", "category": "软体", "density": 0.070, "price": 1600.0,
     "usage_unit": "m3", "purchase_unit": "m3", "price_basis": "元/m³（参考价·待核）", "spec_note": "床垫/枕芯乳胶层（白乳胶是辅材，非本物料）"},
    {"key": "COIR",     "name": "椰棕垫",             "category": "软体", "density": 0.20, "price": 45.0,
     "usage_unit": "m2", "purchase_unit": "张", "std_thickness": 30, "price_basis": "元/张（参考价·待核）", "spec_note": "棕垫/硬垫支撑层"},
    {"key": "FABRIC",   "name": "布艺面料",           "category": "软体", "density": None, "price": 28.0,
     "usage_unit": "m", "purchase_unit": "m", "price_basis": "元/m（幅宽1.4m·参考价·待核）", "spec_note": "绒布/麻布/科技布"},
    {"key": "LEATHER",  "name": "真皮（头层牛皮）",   "category": "软体", "density": None, "price": 18.0,
     "usage_unit": "m2", "purchase_unit": "SF", "price_basis": "元/SF 平方英尺（参考价·待核）", "spec_note": "头层牛皮按尺码计价"},
    {"key": "PULEA",    "name": "PU 革 / 超纤皮",     "category": "软体", "density": None, "price": 22.0,
     "usage_unit": "m", "purchase_unit": "m", "price_basis": "元/m（幅宽1.4m·参考价·待核）", "spec_note": "PU/PVC/超纤"},
    {"key": "SPRING",   "name": "独立袋装弹簧",       "category": "软体", "density": None, "price": 1.2,
     "usage_unit": "piece", "purchase_unit": "个", "price_basis": "元/个（参考价·待核）", "spec_note": "床垫床芯弹簧，数量按床网排布"},
    {"key": "MESH3D",   "name": "3D 网布",            "category": "软体", "density": None, "price": 35.0,
     "usage_unit": "m", "purchase_unit": "m", "price_basis": "元/m（参考价·待核）", "spec_note": "床垫透气层/椅面网布"},

    # ───────────── 功能椅机构件（外购总成，用量按 个/套） ─────────────
    {"key": "GASLIFT",  "name": "气压棒（气压杆）",   "category": "五金", "density": None, "price": 45.0,
     "usage_unit": "piece", "purchase_unit": "个", "price_basis": "元/个（参考价·待核）", "spec_note": "功能椅外购总成·行程/级数见规格"},
    {"key": "CHASSIS",  "name": "底盘（座椅机构）",   "category": "五金", "density": None, "price": 85.0,
     "usage_unit": "piece", "purchase_unit": "个", "price_basis": "元/个（参考价·待核）", "spec_note": "功能椅托盘机构"},
    {"key": "BASE5",    "name": "五星脚",             "category": "五金", "density": None, "price": 60.0,
     "usage_unit": "piece", "purchase_unit": "个", "price_basis": "元/个（参考价·待核）", "spec_note": "尼龙/铝合金/钢电镀"},
    {"key": "CASTER",   "name": "万向轮（PU 轮）",    "category": "五金", "density": None, "price": 6.0,
     "usage_unit": "piece", "purchase_unit": "个", "price_basis": "元/个（参考价·待核）", "spec_note": "通常 5 个/椅"},
    {"key": "ARMREST",  "name": "扶手总成",           "category": "五金", "density": None, "price": 35.0,
     "usage_unit": "piece", "purchase_unit": "个", "price_basis": "元/个（参考价·待核）", "spec_note": "PU 扶手/T 型/3D 扶手"},

    # ───────────── 五金（铰链/滑轨/拉手/连接件/脚/气撑… 用量按 个/套/支） ─────────────
    {"key": "HINGE",    "name": "阻尼铰链",      "category": "五金", "density": None, "price": 6.0,
     "usage_unit": "piece", "purchase_unit": "个", "brand": "DTC/百隆可选", "price_basis": "元/个"},
    {"key": "SLIDE",    "name": "三节阻尼滑轨",  "category": "五金", "density": None, "price": 12.0,
     "usage_unit": "piece", "purchase_unit": "付", "brand": "DTC/百隆可选", "price_basis": "元/付"},
    {"key": "HANDLE",   "name": "拉手",          "category": "五金", "density": None, "price": 2.0,
     "usage_unit": "piece", "purchase_unit": "个", "price_basis": "元/个"},
    {"key": "CAM",      "name": "三合一连接件",  "category": "五金", "density": None, "price": 0.80,
     "usage_unit": "piece", "purchase_unit": "套", "price_basis": "元/套"},
    {"key": "SHELFSUP", "name": "层板托",        "category": "五金", "density": None, "price": 0.30,
     "usage_unit": "piece", "purchase_unit": "个", "price_basis": "元/个"},
    {"key": "WOODSCR",  "name": "木牙螺丝",      "category": "五金", "density": None, "price": 0.05,
     "usage_unit": "piece", "purchase_unit": "盒", "price_basis": "元/个(盒装)"},
    {"key": "ADJFOOT",  "name": "调节脚",        "category": "五金", "density": None, "price": 1.50,
     "usage_unit": "piece", "purchase_unit": "个", "price_basis": "元/个"},
    {"key": "GAS",      "name": "气撑(气弹簧)",  "category": "五金", "density": None, "price": 25.0,
     "usage_unit": "piece", "purchase_unit": "支", "brand": "国产/进口", "price_basis": "元/支"},
    {"key": "MAGCATCH", "name": "门吸",          "category": "五金", "density": None, "price": 2.0,
     "usage_unit": "piece", "purchase_unit": "个", "price_basis": "元/个"},

    # ───────────── 辅材（胶/包装） ─────────────
    {"key": "HOTMELT",  "name": "封边热熔胶",    "category": "辅材", "density": 0.9, "price": 20.0,
     "usage_unit": "kg", "purchase_unit": "kg", "price_basis": "元/kg"},
    {"key": "WHITEGLUE", "name": "白乳胶",       "category": "辅材", "density": 1.0, "price": 15.0,
     "usage_unit": "kg", "purchase_unit": "kg", "price_basis": "元/kg"},
    {"key": "PACK",     "name": "包装(箱+护角)", "category": "辅材", "density": None, "price": 8.0,
     "usage_unit": "piece", "purchase_unit": "套", "price_basis": "元/套"},
]

SEED_UNITS = [
    {"material_key": "*",        "from_unit": "kg",    "to_unit": "t",  "factor": 1000,  "note": "1 吨 = 1000 kg"},
    {"material_key": "M6螺丝",    "from_unit": "piece", "to_unit": "盒", "factor": 100,   "round_up": 0, "note": "100 个/盒"},
    {"material_key": "M6铆钉",    "from_unit": "piece", "to_unit": "盒", "factor": 1000,  "round_up": 1, "note": "1000 个/盒(整盒采购)"},
    {"material_key": "M6螺母",    "from_unit": "piece", "to_unit": "盒", "factor": 1000,  "round_up": 0, "note": "1000 个/盒"},
    {"material_key": "塑料垫",    "from_unit": "piece", "to_unit": "包", "factor": 100,   "round_up": 0, "note": "100 片/包"},
    {"material_key": "WOODSCR",   "from_unit": "piece", "to_unit": "盒", "factor": 1000,  "round_up": 1, "note": "1000 个/盒(整盒采购)"},
    # 板材：用量㎡ → 采购张（1 张 1220×2440 ≈ 2.977 ㎡），价格均为「元/张」
    {"material_key": "PB18",   "from_unit": "m2", "to_unit": "张", "factor": 2.977, "note": "1 张=1220×2440≈2.977㎡"},
    {"material_key": "MDF18",  "from_unit": "m2", "to_unit": "张", "factor": 2.977, "note": "1 张=1220×2440≈2.977㎡"},
    {"material_key": "PLY18",  "from_unit": "m2", "to_unit": "张", "factor": 2.977, "note": "1 张=1220×2440≈2.977㎡"},
    {"material_key": "ECO18",  "from_unit": "m2", "to_unit": "张", "factor": 2.977, "note": "1 张=1220×2440≈2.977㎡"},
    {"material_key": "OSB18",  "from_unit": "m2", "to_unit": "张", "factor": 2.977, "note": "1 张=1220×2440≈2.977㎡"},
    {"material_key": "FJW18",  "from_unit": "m2", "to_unit": "张", "factor": 2.977, "note": "1 张=1220×2440≈2.977㎡"},
    {"material_key": "SW18",   "from_unit": "m2", "to_unit": "张", "factor": 2.977, "note": "1 张=1220×2440≈2.977㎡"},
    {"material_key": "AC5",    "from_unit": "m2", "to_unit": "张", "factor": 2.977, "note": "1 张=1220×2440≈2.977㎡"},
    {"material_key": "PVC18",  "from_unit": "m2", "to_unit": "张", "factor": 2.977, "note": "1 张=1220×2440≈2.977㎡"},
    {"material_key": "FRB",    "from_unit": "m2", "to_unit": "张", "factor": 2.977, "note": "1 张=1220×2440≈2.977㎡"},
]

# 工艺路线（含模拟工时）
#   price      = 加工 1 次的价格（元/次）      ← 按 price_unit 的计价单位
#   hours      = 加工 1 次的标准工时（小时/次） ← 与 price 同基数，两者相除即「人工费率 元/小时」
#   模拟口径：钣金/焊装人工费率取 25~33 元/小时；家具工序按件计、费率 30~55 元/小时
#   process_category = 工序类别（开料/封边/孔位/成型/组装/包装），供 BOM 模板与工序汇总分组
SEED_ROUTING = [
    # ── 家具工序（主体） ──
    {"owner_code": "*", "owner_type": "product", "proc_name": "开料", "price": 2.50, "hours": 0.050, "price_unit": "piece", "process_category": "开料"},
    {"owner_code": "*", "owner_type": "product", "proc_name": "封边", "price": 1.50, "hours": 0.030, "price_unit": "piece", "process_category": "封边"},
    {"owner_code": "*", "owner_type": "product", "proc_name": "打孔", "price": 0.80, "hours": 0.020, "price_unit": "piece", "process_category": "孔位"},
    {"owner_code": "*", "owner_type": "product", "proc_name": "铣型", "price": 3.00, "hours": 0.060, "price_unit": "piece", "process_category": "成型"},
    {"owner_code": "*", "owner_type": "product", "proc_name": "试装", "price": 1.00, "hours": 0.020, "price_unit": "piece", "process_category": "组装"},
    {"owner_code": "*", "owner_type": "product", "proc_name": "组装", "price": 2.00, "hours": 0.040, "price_unit": "piece", "process_category": "组装"},
    {"owner_code": "*", "owner_type": "product", "proc_name": "包装", "price": 1.50, "hours": 0.030, "price_unit": "piece", "process_category": "包装"},
    {"owner_code": "*", "owner_type": "product", "proc_name": "打磨", "price": 1.50, "hours": 0.040, "price_unit": "piece", "process_category": "成型"},
    {"owner_code": "*", "owner_type": "product", "proc_name": "涂装", "price": 8.00, "hours": 0.150, "price_unit": "piece", "process_category": "成型"},
    # ── 钣金/机械工序（保留：钢铝件仍走这套） ──
    {"owner_code": "*", "owner_type": "product", "proc_name": "激光切割", "price": 0.80, "hours": 0.030, "price_unit": "piece", "process_category": "开料"},
    {"owner_code": "*", "owner_type": "product", "proc_name": "折弯",     "price": 2.00, "hours": 0.070, "price_unit": "piece", "process_category": "成型"},
    {"owner_code": "*", "owner_type": "product", "proc_name": "钻孔",     "price": 0.50, "hours": 0.020, "price_unit": "piece", "process_category": "孔位"},
    {"owner_code": "*", "owner_type": "product", "proc_name": "焊接",     "price": 3.00, "hours": 0.100, "price_unit": "piece", "process_category": "组装"},
    {"owner_code": "*", "owner_type": "product", "proc_name": "表面处理", "price": 1.50, "hours": 0.050, "price_unit": "kg",    "process_category": "成型"},
    {"owner_code": "*", "owner_type": "product", "proc_name": "机加工",   "price": 1.20, "hours": 0.040, "price_unit": "piece", "process_category": "成型"},
    {"owner_code": "*", "owner_type": "product", "proc_name": "总装",     "price": 5.00, "hours": 0.150, "price_unit": "piece", "process_category": "组装"},
]

# ---- 归一词典（紧固件关键词 / 材质别名 / 工序别名） ----
# ★ 2026-10-21：三者不再单独建表（用户口径：就是物料库 / 工艺路线明细）。
#   运行时由 reload_ref_data() 以「物料库名称、routing_detail 标准工序名」为底，
#   再用这里的内置映射覆盖 —— Q235B / 45# / CNC 这类图纸写法无法从主数据名反推，
#   必须保留内置映射，否则删表即行为回归。
REF_DENSITY = {"Q235": 7.85, "Q345": 7.85, "PA6": 1.14, "TPU": 1.20,
               "EVA": 0.95, "SUS304": 7.93, "AL": 2.70, "_default": 7.85,
               # 家具板材/封边（g/cm³）：板件重量仅用于运输与结构校核，计价走㎡
               "PB18": 0.65, "MDF18": 0.75, "PLY18": 0.62, "ECO18": 0.55,
               "OSB18": 0.64, "FJW18": 0.60, "SW18": 0.75, "AC5": 1.19,
               "PVC18": 1.40, "FRB": 1.40, "EDGE_PVC": 1.40, "EDGE_ABS": 1.05,
               "EDGE_AC": 1.19, "EDGE_3D": 1.20, "HOTMELT": 0.90, "WHITEGLUE": 1.00}

REF_FASTENER = ["螺丝", "铆钉", "螺母", "垫", "Rivet", "Screw", "Nut"]

REF_MATERIAL_ALIAS = {
    "Q235A": "Q235", "Q235B": "Q235", "Q235C": "Q235", "Q345B": "Q345",
    "SUS304L": "SUS304", "SUS301": "SUS304", "不锈钢": "SUS304",
    "AL6061": "AL", "AL6063": "AL", "铝合金": "AL", "铝": "AL",
    "45#": "45钢", "45号钢": "45钢",
    "尼龙": "PA6", "PA66": "PA6",
    # ── 板材别名（CAD/大模型原文 → 物料 key） ──
    "刨花板": "PB18", "颗粒板": "PB18", "微粒板": "PB18", "蔗渣板": "PB18",
    "中纤板": "MDF18", "密度板": "MDF18", "中密度纤维板": "MDF18", "MDF": "MDF18",
    "多层板": "PLY18", "多层实木板": "PLY18", "胶合板": "PLY18",
    "生态板": "ECO18", "免漆板": "ECO18", "三聚氰胺板": "ECO18", "双饰面板": "ECO18",
    "欧松板": "OSB18", "OSB": "OSB18", "定向刨花板": "OSB18",
    "指接板": "FJW18", "集成材": "FJW18",
    "实木板": "SW18", "原木": "SW18", "橡木": "SW18", "实木": "SW18",
    "亚克力": "AC5", "有机玻璃": "AC5", "PMMA": "AC5",
    "PVC板": "PVC18", "塑料板": "PVC18",
    "防火板": "FRB", "耐火板": "FRB", "威盛亚": "FRB",
    # ── 封边条别名 ──
    "PVC封边": "EDGE_PVC", "封边条": "EDGE_PVC", "abs封边": "EDGE_ABS", "亚克力封边": "EDGE_AC",
    # ── 五金别名 ──
    "铰链": "HINGE", "合页": "HINGE", "阻尼铰链": "HINGE",
    "滑轨": "SLIDE", "三节轨": "SLIDE", "阻尼滑轨": "SLIDE", "导轨": "SLIDE",
    "拉手": "HANDLE", "把手": "HANDLE",
    "三合一": "CAM", "偏心轮": "CAM", "连接件": "CAM",
    "层板托": "SHELFSUP", "层板销": "SHELFSUP",
    "木螺丝": "WOODSCR", "自攻螺丝": "WOODSCR", "螺钉": "WOODSCR",
    "调节脚": "ADJFOOT", "可调脚": "ADJFOOT", "脚垫": "ADJFOOT",
    "气撑": "GAS", "气弹簧": "GAS", "支撑杆": "GAS",
    "门吸": "MAGCATCH", "磁吸": "MAGCATCH",
    # ── 辅材别名 ──
    "热熔胶": "HOTMELT", "封边胶": "HOTMELT", "白乳胶": "WHITEGLUE", "白胶": "WHITEGLUE",
    "包装": "PACK", "纸箱": "PACK", "护角": "PACK",
    # ── 软体 / 床垫别名（2026-10-16c 补）──
    # ⚠ 精确匹配：「白乳胶」走辅材 WHITEGLUE，「乳胶」走软体 LATEX，两者互不干扰。
    "海绵": "SPONGE25", "普通海绵": "SPONGE25", "25#海绵": "SPONGE25",
    "高回弹海绵": "SPONGE35", "35#海绵": "SPONGE35", "座棉": "SPONGE35",
    "记忆棉": "MEMFOAM", "慢回弹": "MEMFOAM", "太空棉": "MEMFOAM",
    "乳胶": "LATEX", "天然乳胶": "LATEX", "乳胶片": "LATEX",
    "椰棕": "COIR", "棕垫": "COIR", "椰棕垫": "COIR", "山棕": "COIR",
    "面料": "FABRIC", "布料": "FABRIC", "绒布": "FABRIC", "麻布": "FABRIC", "科技布": "FABRIC",
    "布艺": "FABRIC", "帆布": "FABRIC", "网纱": "FABRIC",
    "真皮": "LEATHER", "头层牛皮": "LEATHER", "牛皮": "LEATHER", "皮革": "LEATHER",
    "二层皮": "LEATHER",
    "PU革": "PULEA", "PU皮": "PULEA", "超纤": "PULEA", "超纤皮": "PULEA", "仿皮": "PULEA",
    # ★ 2026-10-30（用户报「PU皮/PUV皮 判成构件」→ 复核）：这几款是人造革的**厂内叫法**，
    #   料性同为「按米买的人造革」，归到 PULEA 计价（该物料备注本就写 PU/PVC/超纤）。
    #   ⚠ 只归到既有人造革行，**不新建物料、不造价**；西皮/油蜡皮价差大时由核价人改挂。
    "PVC皮": "PULEA", "西皮": "PULEA", "油蜡皮": "PULEA", "科技皮": "PULEA",
    #   ⚠ PUV皮 **故意不给别名**：到底是 PVC皮 笔误还是另一款复合膜待用户确认，
    #     先保证它判成材质（不再清零），报价时出「PUV皮：缺物料单价」显式缺口。
    "弹簧": "SPRING", "袋装弹簧": "SPRING", "独立袋装弹簧": "SPRING", "邦尼尔弹簧": "SPRING",
    "3D网布": "MESH3D", "网布": "MESH3D", "3D棉": "MESH3D",
    # ── 功能椅机构件别名 ──
    "气压杆": "GASLIFT", "气压棒": "GASLIFT", "升降杆": "GASLIFT",
    "底盘": "CHASSIS", "座椅机构": "CHASSIS", "托盘": "CHASSIS",
    "五星脚": "BASE5", "椅脚": "BASE5", "五星爪": "BASE5",
    "万向轮": "CASTER", "脚轮": "CASTER", "PU轮": "CASTER", "轮子": "CASTER",
    "扶手": "ARMREST", "扶手总成": "ARMREST", "PU扶手": "ARMREST",
}

REF_PROCESS_ALIAS = {
    # 注：`下料` / `钻孔` / `打孔` 三个键由下方「家具工序别名」组统一归口
    #（下料→激光切割、钻孔/打孔→钻孔）；此处不再重复定义，避免字典键静默覆盖（原 D2 缺陷）。
    "激光切割": "激光切割", "切割": "激光切割", "剪板": "激光切割", "激光下料": "激光切割",
    "折弯": "折弯", "弯形": "折弯", "压弯": "折弯", "折边": "折弯", "滚圆": "折弯",
    "冲孔": "钻孔", "铰孔": "钻孔",
    "焊接": "焊接", "点焊": "焊接", "氩弧焊": "焊接", "拼焊": "焊接", "二氧化碳保护焊": "焊接",
    "表面处理": "表面处理", "喷塑": "表面处理", "喷粉": "表面处理", "喷涂": "表面处理",
    "电泳": "表面处理", "氧化": "表面处理", "阳极氧化": "表面处理",
    "镀锌": "表面处理", "镀铬": "表面处理", "磷化": "表面处理",
    "表面处理短纹320#": "表面处理",
    "机加工": "机加工", "机加": "机加工", "CNC": "机加工", "数控": "机加工",
    "铣": "机加工", "车": "机加工", "车削": "机加工", "镗": "机加工",
    "研磨抛光": "打磨", "激光标": "激光打标",
    "组装": "组装", "装配": "组装", "部装": "组装",
    "总装": "总装",
    # ── 家具工序别名 ──
    "开料": "开料", "裁板": "开料", "推台锯": "开料", "电子锯": "开料", "下料": "激光切割",
    "封边": "封边", "封边机": "封边", "封边条": "封边", "包边": "封边",
    "打孔": "钻孔", "排钻": "打孔", "CNC钻孔": "打孔", "钻孔": "钻孔", "打眼": "打孔",
    "铣型": "铣型", "铣形": "铣型", "雕刻": "铣型", "拉槽": "铣型", "修边": "铣型",
    "试装": "试装", "试装配": "试装", "白茬试装": "试装", "试组": "试装",
    "包装": "包装", "打包": "包装", "装箱": "包装", "护角包装": "包装",
    "打磨": "打磨", "砂光": "打磨", "抛光": "打磨",
    "涂装": "涂装", "喷漆": "涂装", "油漆": "涂装", "涂饰": "涂装", "刷漆": "涂装",
}

REF_UNIT_ALIAS = {
    "吨": "t", "千克": "kg", "公斤": "kg", "克": "g",
    "米": "m", "毫米": "mm", "厘米": "cm",
    "平方米": "m2", "平米": "m2", "平方": "m2",
    "张": "sheet", "根": "bar", "支": "bar", "条": "bar",
    "盒": "box", "包": "pack", "箱": "carton",
    "套": "set", "个": "piece", "只": "piece", "件": "piece",
}

# 单位显示名默认值：内部键 → 中文（给 unit_label() 用）。
# ★ 2026-11-05 修：原硬编码把内部键原样当显示名（kg→"kg"、m→"m"），
# 导致基础数据表单位列显示英文。unit_alias 表才是权威（alias=中文、unit=内部键/ERP funitcode），
# reload_ref_data() 会从 unit_alias 反查覆盖这里的默认值；这里仅作离线兜底。
REF_UNIT_LABEL = {
    "t": "吨", "kg": "公斤", "g": "克",
    "m": "米", "mm": "毫米", "cm": "厘米",
    "m2": "平方米", "m3": "立方米",
    "piece": "个", "pcs": "个", "pc": "个",
    "sheet": "张", "bar": "根", "box": "盒", "pack": "包",
    "carton": "箱", "set": "套",
}


def load_seed():
    """返回内置主数据种子：(物料, 换算, 工艺路线, 引用配置)。数据内嵌本文件。"""
    refs = {
        "density": REF_DENSITY,
        "fastener_keywords": REF_FASTENER,
        "material_alias": REF_MATERIAL_ALIAS,
        "process_alias": REF_PROCESS_ALIAS,
        "unit_alias": REF_UNIT_ALIAS,
    }
    return SEED_MATERIALS, SEED_UNITS, SEED_ROUTING, refs


def build_rows(mats, units, routes):
    """把种子数据映射成各表的行（list[dict] → list[tuple]，按列顺序）。"""
    mat_rows = []
    for r in mats:
        key = r.get("key") or r.get("match_key")
        if not key:
            continue
        pu = r.get("purchase_unit") or r.get("usage_unit") or "kg"
        mat_rows.append((
            key,                                  # material_code
            key,                                  # match_key (PK)
            r.get("name", key),
            r.get("category", ""),
            r.get("density"),
            float(r.get("price", 0.0)),
            r.get("usage_unit", "kg"),
            pu,
            pu,                                   # price_unit 兼容列
            "RMB",
            r.get("spec_note", "") or "",
            r.get("brand", "") or "",
            r.get("std_thickness"),
            r.get("finish", "") or "",
            r.get("supplier", "") or "",
            r.get("price_basis", "") or "",
        ))

    unit_rows = []
    for r in units:
        mk = r.get("material_key", "*") or "*"
        fu, tu = r.get("from_unit"), r.get("to_unit")
        if not fu or not tu:
            continue
        try:
            factor = float(r.get("factor", 0.0))
        except (TypeError, ValueError):
            continue
        if factor <= 0:
            continue
        dim = r.get("dimension") or _dim_of(tu) or _dim_of(fu)
        ru = int(r.get("round_up", 0) or 0)
        unit_rows.append((mk, fu, tu, factor, dim, ru, r.get("note", "")))

    # routing：按 (owner_code, owner_type) 分组 → master；detail 为工序明细
    groups = {}
    for r in routes:
        oc = r.get("owner_code", "*") or "*"
        ot = r.get("owner_type", "product") or "product"
        groups.setdefault((oc, ot), []).append(r)

    route_master_rows, route_detail_rows = [], []
    for (oc, ot), procs in groups.items():
        rc = f"{ot}:{oc}"
        route_master_rows.append((rc, oc, ot, None, None))
        for i, p in enumerate(procs, 1):
            route_detail_rows.append((
                rc, i, p.get("proc_name", ""),
                float(p.get("price", 0.0)),
                float(p.get("hours", 0.0)),      # 加工 1 次的标准工时（小时/次）
                p.get("price_unit", "piece"),
                "RMB",
                p.get("process_category", "") or "",
                None,                            # proc_code：内置种子不带 ERP 代号
                None,                            # mr_code
            ))
    return mat_rows, unit_rows, route_master_rows, route_detail_rows


# 引用/配置表：表名 → 列顺序（材质别名 / 工序别名 / 紧固件关键词已并入代码默认）
REF_TABLES = {
    "material_density": ["match_key", "density", "note"],
    "unit_alias":       ["alias", "unit", "note"],
}


def build_ref_rows(refs):
    """引用表行：dict/list → 按列顺序的 tuple 列表。"""
    return {
        "material_density": [(k, float(v), "") for k, v in (refs.get("density") or {}).items()],
        "unit_alias":       [(a, u, "") for a, u in (refs.get("unit_alias") or {}).items()],
    }


# 主数据表：表名 → 列顺序
MAIN_TABLE_COLS = {
    "material_master": ["material_code", "match_key", "name", "category", "density",
                        "price", "usage_unit", "purchase_unit", "price_unit", "currency", "spec_note",
                        "brand", "std_thickness", "finish", "supplier", "price_basis"],
    "unit_conversion": ["material_key", "from_unit", "to_unit", "factor", "dimension", "round_up", "note"],
    "routing_master":  ["routing_code", "owner_code", "owner_type", "name", "version"],
    "routing_detail":  ["routing_code", "seq", "proc_name", "unit_price", "std_hours",
                        "price_unit", "currency", "process_category", "proc_code", "mr_code"],
}


def table_columns(conn, table, dialect):
    """取表已有列名：SQL Server / MySQL 均走 INFORMATION_SCHEMA。
    ★ 2026-10-20：sqlite 的 PRAGMA 分支已删除。"""
    return [r[0] for r in conn.execute(text(
        "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = :t"), {"t": table})]


def ensure_column(conn, table, col, decl, dialect):
    """老库升级：表已存在但缺列时 ALTER 补上（幂等，已有则什么都不做）。
    新增列一律建为 NULL，这样老行是 NULL 而非 0，回填工时不会覆盖人工改过的值。"""
    if col.lower() in {c.lower() for c in table_columns(conn, table, dialect)}:
        return False
    conn.execute(text(f"ALTER TABLE {table} ADD {col} {decl}"))
    return True


# ---- routing 列加宽（2026-10-17）：运行期自愈 ----
# 原 routing_master.routing_code/owner_code 与 routing_detail.routing_code 都是 (32)，
# 但 owner_type='drawing' 时归属码=图纸文件名+时间戳（常 >32 字），写入会触发
# SQL Server 2628 截断，导致「自动补数据缺口」崩溃、工序行也跟着回滚写不进库。
# 这里把它们统一加宽到 256，并做超长哈希兜底（见 engine_bom._routing_code），
# 彻底杜绝该截断崩溃。每进程只跑一次。
_ROUTING_WIDE_DONE = False
_ROUTING_WIDE_TARGET = 256


def ensure_routing_wide_columns(eng):
    """运行期自愈：把 routing 三列加宽到 256（幂等、每进程一次）。
    mssql 用 ALTER COLUMN，mysql 用 MODIFY COLUMN。
    ★ 2026-10-20：sqlite 跳过分支已删除（sqlite 不强制 varchar 长度那套逻辑随方言下线）。"""
    global _ROUTING_WIDE_DONE
    if _ROUTING_WIDE_DONE:
        return
    _ROUTING_WIDE_DONE = True
    try:
        dname = (getattr(eng, "dialect", None) and eng.dialect.name) or ""
        vt = "NVARCHAR" if dname == "mssql" else "VARCHAR"
        alter_kw = "ALTER COLUMN" if dname == "mssql" else "MODIFY COLUMN"
        cols = [("routing_master", "routing_code", True),
                ("routing_master", "owner_code", True),
                ("routing_detail", "routing_code", True)]
        with eng.connect() as c:
            for tbl, col, nn in cols:
                try:
                    cur = c.execute(text(
                        "SELECT CHARACTER_MAXIMUM_LENGTH FROM INFORMATION_SCHEMA.COLUMNS "
                        "WHERE TABLE_NAME=:t AND COLUMN_NAME=:cn"),
                        {"t": tbl, "cn": col}).scalar()
                    if cur is None or int(cur) >= _ROUTING_WIDE_TARGET:
                        continue
                    c.execute(text(
                        f"ALTER TABLE {tbl} {alter_kw} {col} {vt}({_ROUTING_WIDE_TARGET})"
                        + (" NOT NULL" if nn else "")))
                except Exception as _e:       # noqa: BLE001
                    print(f"[迁移][警告] 加宽 {tbl}.{col} 失败：{type(_e).__name__}: {str(_e)[:160]}")
        print("[迁移] routing 列已自检加宽至 256（如需）")
    except Exception as _e:                   # noqa: BLE001
        print(f"[迁移][警告] routing 列加宽自检失败：{type(_e).__name__}: {str(_e)[:160]}"
              f"（已跳过；若仍报 2628 请手动 ALTER {_ROUTING_WIDE_TARGET}）")


# ---- routing_detail ERP 代号列（2026-11-04）：运行期自愈 ----
# 基础数据页会把 proc_code / mr_code 当普通列 SELECT / INSERT，老库缺列会直接报
# 「列名无效」→ 页面打不开。这里在首次读表 / 首次同步前补列（幂等，每 engine 一次）。
_ROUTING_ERP_COLS_DONE = set()


# ---- 运行期索引自愈（2026-11-08）：高频查询缺索引导致全表扫 ----
# 实测（本机 SQL Server，2026-11-08）：
#   · erp_goods_info WHERE fActive=1           768 ms / 81936 行（net_dims.py 启动即拉）
#   · cad_parse_parts WHERE part_no=?          24 ms / 804 行（BOM 编辑/ERP 复核按图号回填）
# 这些表在 db_seed.schema_sql 里只建了 PK，二级索引是后期手动加的；新库/别人重装会丢。
# 这里仿照 ensure_routing_wide_columns 的幂等风格：查 sys.indexes 判断，没有才 CREATE。
_INDEXES_DONE = set()


def ensure_indexes(eng):
    """运行期自愈：补齐高频查询的二级索引（幂等，每 engine 一次）。

    只在 mssql 下加；mysql/其他方言先跳过（本项目主库是 SQL Server）。
    失败只打警告，不阻断启动。
    """
    key = str(getattr(eng, "url", "") or id(eng))
    if key in _INDEXES_DONE:
        return
    dname = (getattr(eng, "dialect", None) and eng.dialect.name) or ""
    if dname != "mssql":
        _INDEXES_DONE.add(key)
        return
    # (索引名, 表, key 列, INCLUDE 列)
    #   ★ 2026-11-16：erp_goods_info 已改为「四张分表 + 兼容视图」，视图不支持普通索引，
    #     覆盖索引必须建到各分表上（net_dims 启动全表拉的就是这几张分表 UNION 的结果）。
    plans = [
        ("ix_%s_active" % t, t, "[fActive]", "[fGoodsName],[fnl],[fnw],[fnh]")
        for t in ("erp_goods_product", "erp_goods_material",
                  "erp_goods_part", "erp_goods_other")
    ] + [
        # BOM 编辑/ERP 复核按图号 part_no 反查部件行（24ms→<5ms）
        ("ix_cadparts_partno", "cad_parse_parts", "[part_no]", None),
        # ERP 编码回填按 erp_material_code 反查
        ("ix_cadparts_erpmcode", "cad_parse_parts", "[erp_material_code]", None),
        # erp_bom_link 单独按 row_key 查（PK 是 pdf_name+row_key，单独 row_key 走不到 PK seek）
        ("ix_bomlink_rowkey", "erp_bom_link", "[row_key]", None),
    ]
    try:
        with eng.begin() as c:
            for idx, tbl, key_cols, inc_cols in plans:
                try:
                    exists = c.execute(text(
                        "SELECT 1 FROM sys.indexes WHERE name=:n AND object_id=OBJECT_ID(:t)"),
                        {"n": idx, "t": "dbo." + tbl}).scalar()
                    if exists:
                        continue
                    inc = f" INCLUDE ({inc_cols})" if inc_cols else ""
                    c.execute(text(
                        f"CREATE NONCLUSTERED INDEX [{idx}] ON [dbo].[{tbl}] ({key_cols}){inc}"))
                    print(f"[迁移] 新建索引 {idx} on {tbl}({key_cols}){inc}")
                except Exception as e:       # noqa: BLE001
                    print(f"[迁移][警告] 建索引 {idx} 失败：{type(e).__name__}: {str(e)[:160]}")
        _INDEXES_DONE.add(key)
    except Exception as e:               # noqa: BLE001
        print(f"[迁移][警告] 索引自检失败：{type(e).__name__}: {str(e)[:160]}")


def ensure_routing_detail_erp_columns(eng):
    """老库补列：routing_detail 的 4 个 ERP 列。

        proc_code / mr_code    —— ERP工序代号 / 制程代号（2026-11-04）
        move_type / stk_code   —— 移转方式 / 仓库代号（2026-11-06）

    只加 NULL 列，不动旧行；失败只打警告（不能因为迁移失败把页面拖死）。
    """
    key = str(getattr(eng, "url", "") or id(eng))
    if key in _ROUTING_ERP_COLS_DONE:
        return
    dname = (getattr(eng, "dialect", None) and eng.dialect.name) or ""
    vt = "NVARCHAR" if dname == "mssql" else "VARCHAR"
    try:
        with eng.begin() as c:
            for col, col_type, label in (
                    ("proc_code", f"{vt}(64) NULL", "ERP工序代号"),
                    ("mr_code", f"{vt}(64) NULL", "ERP制程代号"),
                    # ★ 2026-11-06 用户口径：制程表加移转方式/仓库代号
                    ("move_type", "INT NULL", "移转方式"),
                    ("stk_code", f"{vt}(32) NULL", "仓库代号")):
                if ensure_column(c, "routing_detail", col, col_type, dname):
                    print(f"[迁移] routing_detail 新增列 {col}（{label}）")
        _ROUTING_ERP_COLS_DONE.add(key)
    except Exception as _e:                   # noqa: BLE001
        print(f"[迁移][警告] routing_detail ERP 列自检失败：{type(_e).__name__}: "
              f"{str(_e)[:160]}（已跳过）")


def backfill_std_hours(conn, rows):
    """给已存在的工序行回填模拟工时：只补 std_hours IS NULL 的行，人工填过的不动。
    rows 顺序 = MAIN_TABLE_COLS['routing_detail']：rc, seq, proc, price, hours, punit, currency"""
    n = 0
    for rc, seq, pn, _price, hours, _pu, _cur, *_ in rows:
        r = conn.execute(text("UPDATE routing_detail SET std_hours = :h "
                              "WHERE routing_code = :rc AND seq = :s AND proc_name = :pn "
                              "  AND std_hours IS NULL"),
                         {"h": hours, "rc": rc, "s": seq, "pn": pn})
        n += r.rowcount or 0
    return n


def main():
    dialect = detect_dialect(DB_URL)
    # varchar 类型名随方言（与 schema_sql 保持一致：mssql→NVARCHAR，mysql→VARCHAR）
    varchar = "NVARCHAR" if dialect == "mssql" else "VARCHAR"
    print(f"[连接] backend={DEFAULT_BACKEND}  dialect={dialect}")
    print(f"[连接] {str(DB_URL)[:160]}")
    eng = create_engine(DB_URL)

    # 1) 建表（幂等：mysql 用 IF NOT EXISTS；SQL Server 先查 INFORMATION_SCHEMA 再建）
    ddl = schema_sql(dialect)
    stmts = split_ddl(ddl)
    names = ddl_table_names(ddl)
    with eng.begin() as c:
        have = existing_tables(c, dialect)
        created, skipped = [], []
        for stmt, name in zip(stmts, names):
            if name.lower() in {h.lower() for h in have}:
                skipped.append(name)
                continue
            c.execute(text(stmt))
            created.append(name)
    print(f"[建表] 新建 {len(created)} 张：{', '.join(created) if created else '（无，已全部存在）'}")
    if skipped:
        print(f"[建表] 已存在跳过 {len(skipped)} 张：{', '.join(skipped)}")

    # 1.5) 老库升级：表已建好但缺 std_hours（工时）列的，ALTER 补上
    with eng.begin() as c:
        if ensure_column(c, "routing_detail", "std_hours", "DECIMAL(10,4) NULL", dialect):
            print("[迁移] routing_detail 新增列 std_hours（标准工时 小时/次）")

    # 1.5b) 老库升级：家具库扩展列（品牌/标准厚度/饰面花色/供应商/计价基准 + 工序类别）
    #   全部 NULL，不破坏旧行；已在种子里写新值就随 upsert 落库
    with eng.begin() as c:
        for col, decl in (
            ("brand", f"{varchar}(64) NULL"),
            ("std_thickness", "DECIMAL(6,2) NULL"),
            ("finish", f"{varchar}(64) NULL"),
            ("supplier", f"{varchar}(64) NULL"),
            ("price_basis", f"{varchar}(20) NULL"),
        ):
            if ensure_column(c, "material_master", col, decl, dialect):
                print(f"[迁移] material_master 新增列 {col}（家具库扩展属性）")
        if ensure_column(c, "routing_detail", "process_category", f"{varchar}(16) NULL", dialect):
            print("[迁移] routing_detail 新增列 process_category（制程名称）")

    # 1.5b-2) 老库升级：routing_detail 的 ERP 工序代号 / 制程代号（2026-11-04）
    ensure_routing_detail_erp_columns(eng)

    # 1.5c) 老库升级：把 routing 三列由 (32) 加宽到 (256)（见 ensure_routing_wide_columns）。
    #    运行期自愈：即便本脚本平时不跑，provision_drawing_gaps / db_apply_routing 也会在
    #    首次写入前自检加宽，彻底杜绝 owner_type='drawing' 时长图纸名触发的 2628 截断崩溃。
    ensure_routing_wide_columns(eng)

    # 1.5d) 老库升级：补齐高频查询的二级索引（实测 erp_goods_info WHERE fActive=1 768ms）
    ensure_indexes(eng)

    # 1.6) 老库升级：把已缓存的部件明细从 parts_json 摊平迁进规范化表 cad_parse_parts
    #     （用量 / 用量单位 落成真列；新表里已有行的图纸整份跳过，不覆盖人工修订）
    with eng.begin() as c:
        moved = migrate_parse_parts(c)
    if moved:
        print(f"[迁移] cad_parse_parts 迁入 {moved} 行部件明细"
              f"（用量单位独立成列，后续读取以新表为准）")

    # 2) 读内置数据
    mats, units, routes, refs = load_seed()
    m_r, u_r, rm_r, rd_r = build_rows(mats, units, routes)
    ref_rows = build_ref_rows(refs)

    # 3) 幂等插入（重复执行不会长出重复行）
    report = {}
    with eng.begin() as c:
        for table, rows in (("material_master", m_r), ("unit_conversion", u_r),
                            ("routing_master", rm_r), ("routing_detail", rd_r)):
            report[table] = upsert_rows(c, table, MAIN_TABLE_COLS[table], rows)
        for table, cols in REF_TABLES.items():
            report[table] = upsert_rows(c, table, cols, ref_rows[table])
        # 老行（本次没新插的）工时还是 NULL → 回填模拟工时，人工改过的不动
        filled = backfill_std_hours(c, rd_r)
    if filled:
        print(f"[工时] 回填 {filled} 行标准工时（std_hours 原为 NULL 的工序行）")

    # 4) 报告库内实际行数（验证未重复）
    with eng.connect() as c:
        cnt = {t: c.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar() for t in ALL_TABLES}

    print("-" * 68)
    print(f"{'表名':<20}{'本次新增':>8}{'重复跳过':>10}{'库内总数':>10}")
    print("-" * 68)
    for t in ALL_TABLES:
        add, skip = report.get(t, (0, 0))
        print(f"{t:<20}{add:>8}{skip:>10}{cnt.get(t, 0):>10}")
    print("-" * 68)
    print("[幂等] 主键/唯一约束已启用 + 先查后插，重复运行本脚本不会新增重复行。")
    print("✅ 建表 + 插入完成。")


if __name__ == "__main__":
    main()
