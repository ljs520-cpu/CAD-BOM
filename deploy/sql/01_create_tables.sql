-- ===========================================================================
-- CAD->BOM 家具算价系统 · SQL Server 建库建表脚本
-- ---------------------------------------------------------------------------
-- 生成方式 : deploy/tools/export_schema_from_db.py（从运行库实际结构导出）
-- 数据库   : SQL Server（ODBC Driver 18 / mssql+pyodbc）
-- 表数量   : 24
-- 幂等     : 所有 CREATE TABLE 前带 IF OBJECT_ID(...) IS NULL 判存，可重复执行
-- 执行方式 : sqlcmd -S <host> -d <db> -E -i 01_create_tables.sql
--           或 SSMS 里整份粘贴执行
--
-- 维护方对照（每张表由哪段代码负责建表/补列）：
--   app_cache                backend/dal/biz_parse_persist.py (自建)
--   bom_tree                 business_logic/biz_bom_sheet_export.py (自建)
--   cad_parse_parts          common/db_seed.py + backend/engine_bom.py (自建补缺)
--   cad_parse_result         common/db_seed.py (schema_sql)
--   drawing_content_index    backend/dal/biz_parse_persist.py (自建)
--   drawing_frame_meta       backend/dal/biz_parse_persist.py (自建)
--   drawing_master           common/db_seed.py + backend/engine_bom.py (自建补缺)
--   drawing_spec             ⚠ 代码内无 CREATE TABLE（仅运行库存在，历史遗留）
--   drawing_status           business_logic/biz_drawing_status.py (自建)
--   erp_bom_link             （未登记）
--   erp_sync_batch           （未登记）
--   erp_sync_log             （未登记）
--   material_density         common/db_seed.py (schema_sql)
--   material_master          common/db_seed.py (schema_sql)
--   material_waste_rate      business_logic/biz_drawing_status.py (自建)
--   model3d_result           backend/dal/biz_parse_persist.py (自建)
--   overhead_rate            business_logic/biz_drawing_status.py (自建)
--   quote_result             business_logic/biz_cost_quote.py (自建)
--   quote_result_part        business_logic/biz_cost_quote.py (自建)
--   routing_detail           common/db_seed.py (schema_sql)
--   routing_master           common/db_seed.py (schema_sql)
--   unit_alias               common/db_seed.py (schema_sql)
--   unit_conversion          common/db_seed.py (schema_sql)
--   vlm_model_config         backend/web_api.py (自建)
-- ===========================================================================

SET XACT_ABORT ON;
GO

-- -------------------------------------------------------------------------
-- 表: app_cache   （维护方: backend/dal/biz_parse_persist.py (自建)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.app_cache', N'U') IS NULL
CREATE TABLE dbo.app_cache (
    ns VARCHAR(32) NOT NULL,
    cache_key VARCHAR(256) NOT NULL,
    payload_json NVARCHAR(MAX),
    bytes INT,
    created_at DATETIME,
    updated_at DATETIME,
    CONSTRAINT PK_app_cache PRIMARY KEY (ns, cache_key)
);
GO

-- -------------------------------------------------------------------------
-- 表: bom_tree   （维护方: business_logic/biz_bom_sheet_export.py (自建)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.bom_tree', N'U') IS NULL
CREATE TABLE dbo.bom_tree (
    pdf_name NVARCHAR(255) NOT NULL,
    seq INT NOT NULL,
    level INT,
    node_type NVARCHAR(16),
    parent NVARCHAR(255),
    part_no NVARCHAR(64),
    name NVARCHAR(255),
    spec NVARCHAR(255),
    material NVARCHAR(64),
    shape NVARCHAR(64),
    qty DECIMAL(18,4),
    net_kg DECIMAL(18,4),
    gross_kg DECIMAL(18,4),
    usage DECIMAL(18,6),
    usage_unit NVARCHAR(16),
    mat_cost DECIMAL(18,2),
    proc_name NVARCHAR(128),
    proc_times DECIMAL(18,2),
    proc_price DECIMAL(18,4),
    proc_hours DECIMAL(18,4),
    labor_cost DECIMAL(18,2),
    subtotal DECIMAL(18,2),
    formula NVARCHAR(500),
    confirmed BIT NOT NULL DEFAULT ((0)),
    confirmed_at DATETIME,
    confirmed_by NVARCHAR(64),
    updated_at DATETIME,
    make_type NVARCHAR(16),
    tech_requirement NVARCHAR(1000),
    process_requirement NVARCHAR(1000),
    part_type NVARCHAR(64),
    CONSTRAINT PK_bom_tree PRIMARY KEY (pdf_name, seq)
);
GO

-- -------------------------------------------------------------------------
-- 表: cad_parse_parts   （维护方: common/db_seed.py + backend/engine_bom.py (自建补缺)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.cad_parse_parts', N'U') IS NULL
CREATE TABLE dbo.cad_parse_parts (
    pdf_name VARCHAR(128) NOT NULL,
    seq INT NOT NULL,
    part_no VARCHAR(64),
    product_prefix VARCHAR(64),
    name NVARCHAR(MAX),
    spec NVARCHAR(MAX),
    material NVARCHAR(MAX),
    qty DECIMAL(18,4),
    usage DECIMAL(18,4),
    usage_unit VARCHAR(16),
    purchase_unit VARCHAR(16),
    source VARCHAR(64),
    make_type VARCHAR(16),
    processes_json NVARCHAR(MAX),
    extra_json NVARCHAR(MAX),
    source_flag VARCHAR(16),
    updated_at DATETIME,
    level VARCHAR(8),
    parent VARCHAR(64),
    node_type VARCHAR(8),
    part_type VARCHAR(64),
    material_tag NVARCHAR(32),
    erp_material_code VARCHAR(64),
    erp_match_status VARCHAR(32),
    erp_type VARCHAR(16),
    CONSTRAINT PK_cad_parse_parts PRIMARY KEY (pdf_name, seq)
);
GO

-- -------------------------------------------------------------------------
-- 表: cad_parse_result   （维护方: common/db_seed.py (schema_sql)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.cad_parse_result', N'U') IS NULL
CREATE TABLE dbo.cad_parse_result (
    pdf_name NVARCHAR(128) NOT NULL,
    pdf_path NVARCHAR(512),
    product_name NVARCHAR(64),
    product_no NVARCHAR(64),
    img_dir NVARCHAR(512),
    page_count INT,
    parts_json NVARCHAR(MAX) NOT NULL,
    assemblies_json NVARCHAR(MAX),
    source NVARCHAR(16),
    updated_at DATETIME DEFAULT (getdate()),
    requirements_json NVARCHAR(MAX),
    CONSTRAINT PK_cad_parse_result PRIMARY KEY (pdf_name)
);
GO

-- -------------------------------------------------------------------------
-- 表: drawing_content_index   （维护方: backend/dal/biz_parse_persist.py (自建)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.drawing_content_index', N'U') IS NULL
CREATE TABLE dbo.drawing_content_index (
    digest VARCHAR(64) NOT NULL,
    pdf_name VARCHAR(128) NOT NULL,
    n_parts INT,
    registered_at DATETIME,
    CONSTRAINT PK_drawing_content_index PRIMARY KEY (digest)
);
GO

-- -------------------------------------------------------------------------
-- 表: drawing_frame_meta   （维护方: backend/dal/biz_parse_persist.py (自建)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.drawing_frame_meta', N'U') IS NULL
CREATE TABLE dbo.drawing_frame_meta (
    pdf_name VARCHAR(128) NOT NULL,
    kind VARCHAR(16) NOT NULL,
    payload_json NVARCHAR(MAX),
    updated_at DATETIME,
    CONSTRAINT PK_drawing_frame_meta PRIMARY KEY (pdf_name, kind)
);
GO

-- -------------------------------------------------------------------------
-- 表: drawing_master   （维护方: common/db_seed.py + backend/engine_bom.py (自建补缺)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.drawing_master', N'U') IS NULL
CREATE TABLE dbo.drawing_master (
    pdf_name NVARCHAR(128) NOT NULL,
    product_name NVARCHAR(64),
    product_no NVARCHAR(64),
    page_count INT,
    source NVARCHAR(16),
    img_dir NVARCHAR(512),
    part_count INT,
    asm_count INT,
    first_seen_at DATETIME,
    last_parsed_at DATETIME,
    last_estimate_at DATETIME,
    last_total DECIMAL(12,2),
    note NVARCHAR(500),
    revision INT NOT NULL DEFAULT ((0)),
    order_no VARCHAR(128),
    order_no_src VARCHAR(256),
    order_no_at DATETIME,
    CONSTRAINT PK_drawing_master PRIMARY KEY (pdf_name)
);
GO

-- -------------------------------------------------------------------------
-- 表: drawing_spec   （维护方: ⚠ 代码内无 CREATE TABLE（仅运行库存在，历史遗留））
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.drawing_spec', N'U') IS NULL
CREATE TABLE dbo.drawing_spec (
    drawing_no NVARCHAR(64) NOT NULL,
    name NVARCHAR(128),
    spec NVARCHAR(128),
    material NVARCHAR(64),
    erp_type NVARCHAR(32),
    source NVARCHAR(32),
    updated_at DATETIME,
    CONSTRAINT PK_drawing_spec PRIMARY KEY (drawing_no)
);
GO

-- -------------------------------------------------------------------------
-- 表: drawing_status   （维护方: business_logic/biz_drawing_status.py (自建)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.drawing_status', N'U') IS NULL
CREATE TABLE dbo.drawing_status (
    pdf_name NVARCHAR(255) NOT NULL,
    status NVARCHAR(32) NOT NULL,
    note NVARCHAR(500),
    updated_at DATETIME,
    CONSTRAINT PK_drawing_status PRIMARY KEY (pdf_name)
);
GO

-- -------------------------------------------------------------------------
-- 表: erp_bom_link   （维护方: 未登记）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.erp_bom_link', N'U') IS NULL
CREATE TABLE dbo.erp_bom_link (
    pdf_name NVARCHAR(255) NOT NULL,
    row_key NVARCHAR(255) NOT NULL,
    seq INT,
    part_no NVARCHAR(64),
    name NVARCHAR(255),
    match_key NVARCHAR(128),
    material_code NVARCHAR(64),
    match_status NVARCHAR(32),
    locked BIT NOT NULL DEFAULT ((0)),
    source NVARCHAR(32),
    note NVARCHAR(500),
    created_at DATETIME,
    updated_at DATETIME,
    CONSTRAINT PK_erp_bom_link PRIMARY KEY (pdf_name, row_key)
);
GO

-- -------------------------------------------------------------------------
-- 表: erp_sync_batch   （维护方: 未登记）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.erp_sync_batch', N'U') IS NULL
CREATE TABLE dbo.erp_sync_batch (
    batch_id NVARCHAR(64) NOT NULL,
    biz_type NVARCHAR(32) NOT NULL,
    source NVARCHAR(255),
    started_at DATETIME,
    finished_at DATETIME,
    total INT,
    inserted INT,
    updated INT,
    skipped INT,
    failed INT,
    status NVARCHAR(16),
    message NVARCHAR(1000),
    CONSTRAINT PK_erp_sync_batch PRIMARY KEY (batch_id)
);
GO

-- -------------------------------------------------------------------------
-- 表: erp_sync_log   （维护方: 未登记）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.erp_sync_log', N'U') IS NULL
CREATE TABLE dbo.erp_sync_log (
    id INT IDENTITY(1,1) NOT NULL,
    batch_id NVARCHAR(64),
    level NVARCHAR(16),
    item NVARCHAR(128),
    message NVARCHAR(1000),
    created_at DATETIME,
    CONSTRAINT PK_erp_sync_log PRIMARY KEY (id)
);
GO

-- -------------------------------------------------------------------------
-- 表: material_density   （维护方: common/db_seed.py (schema_sql)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.material_density', N'U') IS NULL
CREATE TABLE dbo.material_density (
    match_key NVARCHAR(32) NOT NULL,
    density DECIMAL(10,4) NOT NULL,
    note NVARCHAR(128),
    updated_at DATETIME DEFAULT (getdate()),
    CONSTRAINT PK_material_density PRIMARY KEY (match_key)
);
GO

-- -------------------------------------------------------------------------
-- 表: material_master   （维护方: common/db_seed.py (schema_sql)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.material_master', N'U') IS NULL
CREATE TABLE dbo.material_master (
    material_code NVARCHAR(32) NOT NULL,
    match_key NVARCHAR(32) NOT NULL,
    name NVARCHAR(64) NOT NULL,
    category NVARCHAR(32),
    density DECIMAL(8,4),
    price DECIMAL(12,4) NOT NULL,
    usage_unit NVARCHAR(8) NOT NULL,
    purchase_unit NVARCHAR(8) NOT NULL,
    price_unit NVARCHAR(8),
    currency NVARCHAR(8) DEFAULT ('RMB'),
    spec_note NVARCHAR(64),
    updated_at DATETIME DEFAULT (getdate()),
    brand NVARCHAR(64),
    std_thickness DECIMAL(6,2),
    finish NVARCHAR(64),
    supplier NVARCHAR(64),
    price_basis NVARCHAR(20),
    spec_shape NVARCHAR(32),
    CONSTRAINT PK_material_master PRIMARY KEY (match_key)
);
GO

-- -------------------------------------------------------------------------
-- 表: material_waste_rate   （维护方: business_logic/biz_drawing_status.py (自建)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.material_waste_rate', N'U') IS NULL
CREATE TABLE dbo.material_waste_rate (
    match_key NVARCHAR(255) NOT NULL,
    waste_rate DECIMAL(9,6) NOT NULL,
    note NVARCHAR(500),
    updated_at DATETIME,
    CONSTRAINT PK_material_waste_rate PRIMARY KEY (match_key)
);
GO

-- -------------------------------------------------------------------------
-- 表: model3d_result   （维护方: backend/dal/biz_parse_persist.py (自建)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.model3d_result', N'U') IS NULL
CREATE TABLE dbo.model3d_result (
    model_key VARCHAR(64) NOT NULL,
    name VARCHAR(256),
    spec VARCHAR(128),
    part_count INT,
    confidence DECIMAL(6,3),
    source_pdf VARCHAR(512),
    payload_json NVARCHAR(MAX),
    created_at DATETIME,
    updated_at DATETIME,
    CONSTRAINT PK_model3d_result PRIMARY KEY (model_key)
);
GO

-- -------------------------------------------------------------------------
-- 表: overhead_rate   （维护方: business_logic/biz_drawing_status.py (自建)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.overhead_rate', N'U') IS NULL
CREATE TABLE dbo.overhead_rate (
    scope NVARCHAR(255) NOT NULL,
    sales_rate DECIMAL(9,6) NOT NULL,
    admin_rate DECIMAL(9,6) NOT NULL,
    finance_rate DECIMAL(9,6) NOT NULL,
    waste_rate DECIMAL(9,6) NOT NULL,
    updated_at DATETIME,
    CONSTRAINT PK_overhead_rate PRIMARY KEY (scope)
);
GO

-- -------------------------------------------------------------------------
-- 表: quote_result   （维护方: business_logic/biz_cost_quote.py (自建)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.quote_result', N'U') IS NULL
CREATE TABLE dbo.quote_result (
    pdf_name NVARCHAR(255) NOT NULL,
    product_name NVARCHAR(255),
    mat DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    labor DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    base DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    waste DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    sales DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    admin DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    finance DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    period DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    total DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    waste_rate DECIMAL(9,6) NOT NULL DEFAULT ((0)),
    sales_rate DECIMAL(9,6) NOT NULL DEFAULT ((0)),
    admin_rate DECIMAL(9,6) NOT NULL DEFAULT ((0)),
    finance_rate DECIMAL(9,6) NOT NULL DEFAULT ((0)),
    part_count INT NOT NULL DEFAULT ((0)),
    gap_count INT NOT NULL DEFAULT ((0)),
    draw_status NVARCHAR(32),
    stale NVARCHAR(16) NOT NULL DEFAULT ('否'),
    actor NVARCHAR(64),
    note NVARCHAR(500),
    priced_at DATETIME,
    CONSTRAINT PK_quote_result PRIMARY KEY (pdf_name)
);
GO

-- -------------------------------------------------------------------------
-- 表: quote_result_part   （维护方: business_logic/biz_cost_quote.py (自建)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.quote_result_part', N'U') IS NULL
CREATE TABLE dbo.quote_result_part (
    id INT IDENTITY(1,1) NOT NULL,
    pdf_name NVARCHAR(255) NOT NULL,
    part_no NVARCHAR(255),
    part_name NVARCHAR(255),
    spec NVARCHAR(255),
    material NVARCHAR(255),
    qty DECIMAL(18,4),
    usage_unit NVARCHAR(32),
    purchase_unit NVARCHAR(32),
    price DECIMAL(18,4),
    mat DECIMAL(18,2),
    labor DECIMAL(18,2),
    hours DECIMAL(18,3),
    subtotal DECIMAL(18,2),
    gap INT,
    reason NVARCHAR(500),
    CONSTRAINT PK_quote_result_part PRIMARY KEY (id)
);
GO

-- -------------------------------------------------------------------------
-- 表: bor_structure   （维护方: business_logic/biz_bor_store.py (ensure_table)）
--   BOR 结构台账：一行 = 一个 BOM 行货品 × 一道制程 × 一道工序。
--   父阶 = BOM 的每一行（产品行/部件行/材料行），行键 goods_key（编码 → 节点键 → 件号 → 名称）；
--   goods_code 只在实际有 ERP 编码时才有值，故唯一键不能建在 goods_code 上。
--   制程分两kind：feed（投料，只进 BOM 的 MrItem）/ process（加工，进 BOR 树）。
--   每行「1 投料制程 + N 加工制程」；材料行只有投料制程。加工制程下挂 n 道工序。
--   来源：BOM 行 × 该行工序（routing_* 映射到 ERP 工段），可人工调顺序/次数/单价/启停。
--   推送 SFStdBOR 读本表（enabled=1 且 stale=0 且 kind='process'）。
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.bor_structure', N'U') IS NULL
CREATE TABLE dbo.bor_structure (
    id BIGINT IDENTITY(1,1) NOT NULL,
    pdf_name NVARCHAR(255) NOT NULL,
    goods_key NVARCHAR(128) NOT NULL DEFAULT (''),
    goods_code NVARCHAR(64) NOT NULL,
    goods_name NVARCHAR(128),
    part_no NVARCHAR(64),
    drawing_no NVARCHAR(64),
    kind NVARCHAR(8) NOT NULL DEFAULT ('process'),
    mr_seq INT NOT NULL DEFAULT (1),
    seq INT NOT NULL DEFAULT (1),
    mr_code NVARCHAR(64),
    proc_code NVARCHAR(64) NOT NULL DEFAULT (''),
    proc_name NVARCHAR(64),
    move_type INT NOT NULL DEFAULT (1),
    work_no INT NOT NULL DEFAULT (1),
    unit_price DECIMAL(18,4) NOT NULL DEFAULT (0),
    times INT NOT NULL DEFAULT (1),
    qty DECIMAL(18,4) NOT NULL DEFAULT (1),
    note NVARCHAR(400) NULL,
    mat NVARCHAR(160) NULL,
    enabled BIT NOT NULL DEFAULT (1),
    source NVARCHAR(16) NOT NULL DEFAULT ('sync'),
    stale BIT NOT NULL DEFAULT (0),
    updated_at DATETIME2 NOT NULL DEFAULT (SYSDATETIME()),
    created_at DATETIME2 NOT NULL DEFAULT (SYSDATETIME()),
    CONSTRAINT PK_bor_structure PRIMARY KEY (id)
);
GO
-- 旧库补列（2026-12-03 制程分层）
IF COL_LENGTH('dbo.bor_structure','kind') IS NULL
    ALTER TABLE dbo.bor_structure ADD kind NVARCHAR(8) NOT NULL DEFAULT ('process');
GO
IF COL_LENGTH('dbo.bor_structure','mr_seq') IS NULL
    ALTER TABLE dbo.bor_structure ADD mr_seq INT NOT NULL DEFAULT (1);
GO
IF COL_LENGTH('dbo.bor_structure','goods_key') IS NULL
    ALTER TABLE dbo.bor_structure ADD goods_key NVARCHAR(128) NOT NULL DEFAULT ('');
GO
-- 2026-12-03 晚：BOR 父阶用量 + 规则真源名（缺列会让 biz_bor_store 的 SELECT/INSERT 报错）
IF COL_LENGTH('dbo.bor_structure','qty') IS NULL
    ALTER TABLE dbo.bor_structure ADD qty DECIMAL(18,4) NOT NULL DEFAULT (1);
GO
IF COL_LENGTH('dbo.bor_structure','note') IS NULL
    ALTER TABLE dbo.bor_structure ADD note NVARCHAR(400) NULL;
GO
IF COL_LENGTH('dbo.bor_structure','mat') IS NULL
    ALTER TABLE dbo.bor_structure ADD mat NVARCHAR(160) NULL;
GO
-- 回填：老行没有行键，用 goods_code 兜（与 biz_bor_store.ensure_table 一致）
UPDATE dbo.bor_structure SET goods_key = goods_code WHERE ISNULL(goods_key, N'') = N'';
GO
-- 唯一键演进：(pdf_name, goods_code, proc_code) → (pdf_name, goods_key, proc_code)
--            → (pdf_name, goods_key, kind, mr_code, proc_code)
-- 最后一次加 kind/mr_code：同一父阶可以同时有「投料 封边」和「加工 封边」两行。
-- 无编码行 goods_code 恒空，会互相撞掉
-- 旧索引列不齐时重建（索引名可能是 uq_bor_structure_key 或 uq_bor_structure_row，
-- 见 biz_bor_store.ensure_table）—— 按实际名字动态 DROP，避免删错名报错。
IF OBJECT_ID(N'dbo.bor_structure', N'U') IS NOT NULL
BEGIN
    DECLARE @drop_idx NVARCHAR(128), @drop_sql NVARCHAR(300);
    SELECT TOP 1 @drop_idx = i.name
      FROM sys.indexes i
     WHERE i.object_id = OBJECT_ID(N'dbo.bor_structure')
       AND i.name IN (N'uq_bor_structure_key', N'uq_bor_structure_row')
       AND i.is_unique = 1
       AND (SELECT COUNT(*) FROM sys.index_columns ic
             WHERE ic.object_id = i.object_id AND ic.index_id = i.index_id) <> 5;
    IF @drop_idx IS NOT NULL
    BEGIN
        SET @drop_sql = N'DROP INDEX ' + QUOTENAME(@drop_idx) + N' ON dbo.bor_structure';
        EXEC sp_executesql @drop_sql;
    END
END
GO
IF OBJECT_ID(N'dbo.bor_structure', N'U') IS NOT NULL
   AND NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name='uq_bor_structure_key'
                   AND object_id=OBJECT_ID(N'dbo.bor_structure'))
CREATE UNIQUE INDEX uq_bor_structure_key ON dbo.bor_structure (pdf_name, goods_key, kind, mr_code, proc_code);
GO
IF OBJECT_ID(N'dbo.bor_structure', N'U') IS NOT NULL
   AND NOT EXISTS (SELECT 1 FROM sys.indexes WHERE name='ix_bor_structure_pdf'
                   AND object_id=OBJECT_ID(N'dbo.bor_structure'))
CREATE INDEX ix_bor_structure_pdf ON dbo.bor_structure (pdf_name);
GO

-- -------------------------------------------------------------------------
-- 表: routing_detail   （维护方: common/db_seed.py (schema_sql)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.routing_detail', N'U') IS NULL
CREATE TABLE dbo.routing_detail (
    id BIGINT IDENTITY(1,1) NOT NULL,
    routing_code NVARCHAR(32) NOT NULL,
    seq INT NOT NULL,
    proc_name NVARCHAR(32) NOT NULL,
    unit_price DECIMAL(12,4) NOT NULL,
    price_unit NVARCHAR(8) NOT NULL,
    currency NVARCHAR(8) DEFAULT ('RMB'),
    updated_at DATETIME DEFAULT (getdate()),
    std_hours DECIMAL(10,4),
    process_category NVARCHAR(16),
    CONSTRAINT PK_routing_detail PRIMARY KEY (id),
    CONSTRAINT UQ_routing_detail_uk_route_proc UNIQUE (routing_code, seq, proc_name)
);
GO

-- -------------------------------------------------------------------------
-- 表: routing_master   （维护方: common/db_seed.py (schema_sql)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.routing_master', N'U') IS NULL
CREATE TABLE dbo.routing_master (
    routing_code NVARCHAR(32) NOT NULL,
    owner_code NVARCHAR(32) NOT NULL,
    owner_type NVARCHAR(8) NOT NULL,
    name NVARCHAR(64),
    version NVARCHAR(16),
    updated_at DATETIME DEFAULT (getdate()),
    CONSTRAINT PK_routing_master PRIMARY KEY (routing_code)
);
GO

-- -------------------------------------------------------------------------
-- 表: unit_alias   （维护方: common/db_seed.py (schema_sql)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.unit_alias', N'U') IS NULL
CREATE TABLE dbo.unit_alias (
    alias NVARCHAR(32) NOT NULL,
    unit NVARCHAR(16) NOT NULL,
    note NVARCHAR(128),
    updated_at DATETIME DEFAULT (getdate()),
    CONSTRAINT PK_unit_alias PRIMARY KEY (alias)
);
GO

-- -------------------------------------------------------------------------
-- 表: unit_conversion   （维护方: common/db_seed.py (schema_sql)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.unit_conversion', N'U') IS NULL
CREATE TABLE dbo.unit_conversion (
    material_key NVARCHAR(32) NOT NULL DEFAULT ('*'),
    from_unit NVARCHAR(16) NOT NULL,
    to_unit NVARCHAR(16) NOT NULL,
    factor DECIMAL(18,6) NOT NULL,
    dimension NVARCHAR(16),
    round_up TINYINT NOT NULL DEFAULT ((0)),
    note NVARCHAR(128),
    updated_at DATETIME DEFAULT (getdate()),
    CONSTRAINT PK_unit_conversion PRIMARY KEY (material_key, from_unit, to_unit)
);
GO

-- -------------------------------------------------------------------------
-- 表: vlm_model_config   （维护方: backend/web_api.py (自建)）
-- -------------------------------------------------------------------------
IF OBJECT_ID(N'dbo.vlm_model_config', N'U') IS NULL
CREATE TABLE dbo.vlm_model_config (
    id INT IDENTITY(1,1) NOT NULL,
    name NVARCHAR(100) NOT NULL,
    base_url NVARCHAR(500) NOT NULL DEFAULT (''),
    model NVARCHAR(200) NOT NULL DEFAULT (''),
    api_key NVARCHAR(500) NOT NULL DEFAULT (''),
    api_key_env NVARCHAR(100) NOT NULL DEFAULT (''),
    note NVARCHAR(500) NOT NULL DEFAULT (''),
    is_default BIT NOT NULL DEFAULT ((0)),
    created_at DATETIME2(7) NOT NULL DEFAULT (sysdatetime()),
    updated_at DATETIME2(7) NOT NULL DEFAULT (sysdatetime()),
    enable_thinking BIT NOT NULL DEFAULT ((0)),
    CONSTRAINT PK_vlm_model_config PRIMARY KEY (id)
);
GO

-- ===========================================================================
-- 全部建表完成。基础数据（物料/换算/工艺/单位别名等）请另跑：
--     python -m common.db_seed      （幂等 upsert，见 deploy/README.md）
-- ===========================================================================