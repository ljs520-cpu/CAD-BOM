-- =====================================================================
-- CAD → BOM 智能体 · 物料/工艺主数据表结构
-- 设计目标：让「大模型(VLM)识别出的字段」与「ERP 计价字段」一一对齐
--   大模型输出 material(归一后)  ──JOIN──▶  material_master.match_key
--   大模型输出 processes(归一后) ──JOIN──▶  process_master.proc_name
-- 双单位口径：材料按「采购单位」买、BOM 按「用量单位」用，两者靠 unit_conversion 换算
--   采购单位(吨/盒/包/根)  ──unit_conversion──▶  用量单位(kg/个/米)
-- 缺换算时不猜、不按 1:1 计价 —— 材料费记 0 并进「数据缺口」表报警
-- =====================================================================

-- =====================================================================
-- ★ 2026-11-07 DDL 重建说明（改结构前务必先读）
--   本文件原为 MySQL 写法的设计稿（KEY / 行内 COMMENT / AUTO_INCREMENT /
--   ON UPDATE CURRENT_TIMESTAMP），在 SQL Server 上**无法执行**；且实测 8/34 张表
--   与真实库结构不一致（material_master 声明缺 13 列、unit_conversion 声明的自增
--   主键库里根本没有、name 声明 VARCHAR 而库是 NVARCHAR）。
--   现已改为「由真实库反推」：
--     · 语法全部 SQL Server，可整文件在空库直接执行（已验证 34/34 表建成）
--     · 列/类型/长度/可空/默认值/主键/唯一/索引 与 FurnitureCADDB 逐项一致
--     · 表级与列级设计说明按名称回填 —— 业务知识不丢（列顺序改为库中顺序）
--   已知待整改项（float 列 / 缺审计列 / seq 同名不同义 / 无外键 / NULL 混空串）
--   **不在此处修**，见 docs/数据库结构审计报告-20261107.md 的分级整改计划；
--   改结构一律走迁移脚本，不要手改本文件。
-- =====================================================================

-- =====================================================================
-- 1) 物料主数据：material_master
--    code 负责和大模型输出对齐的键 = 大模型经 material_alias 归一后的值
--                      例：Q235 / SUS304 / M6螺丝 / PA6 / AL
-- =====================================================================
CREATE TABLE material_master (
    -- ERP 物料编码（主键）
    material_code      NVARCHAR(32) NOT NULL,
    -- 对齐键：须等于大模型归一后的 material（代码 part["material"] 直接查它）
    -- 历史数据含长名称（组合图号/带括号外购名，实测最长 57），列宽与真实库对齐 500
    match_key          NVARCHAR(500) NOT NULL,
    -- 物料名称
    name               NVARCHAR(64) NOT NULL,
    -- 类别：钢材/不锈钢/铝/塑料/紧固件（规则兜底用）
    category           NVARCHAR(32) NULL,
    -- 密度 g/cm³（=kg/dm³，或按 CONFIG.density_unit 切 kg/m³）；用量单位=重量类时把体积(mm³)换算成 kg
    density            DECIMAL(8,4) NULL,
    -- 单价（口径 = 元 / 采购单位，不是元/kg！）
    price              DECIMAL(12,4) NOT NULL,
    -- 用量单位：BOM 计量口径 kg / piece / m / m²
    usage_unit         NVARCHAR(8) NOT NULL,
    -- 采购单位：供应商计价口径 t / 盒 / 包 / 根 / 张 …
    purchase_unit      NVARCHAR(8) NOT NULL,
    -- 【兼容旧库】老字段；usage_unit/purchase_unit 为空时退回它
    price_unit         NVARCHAR(8) NULL,
    -- 币种
    currency           NVARCHAR(8) NULL DEFAULT ('CNY'),
    -- 规格备注，如 M6*15（只做文字备注，禁止再当净尺寸用）
    spec_note          NVARCHAR(64) NULL,
    -- ★ 2026-11-23：物料库长/宽/高（mm），唯一来源 = ERP 主档 fnl/fnw/fnh；
    --   BOM 材料行净尺寸只读这三列，不再取 spec_note / 宿主板件存档尺寸。
    length_mm          DECIMAL(18,2) NULL,
    width_mm           DECIMAL(18,2) NULL,
    height_mm          DECIMAL(18,2) NULL,
    updated_at         DATETIME NULL DEFAULT (getdate()),
    brand              NVARCHAR(64) NULL,
    std_thickness      DECIMAL(6,2) NULL,
    finish             NVARCHAR(64) NULL,
    supplier           NVARCHAR(64) NULL,
    price_basis        NVARCHAR(128) NULL,
    spec_shape         NVARCHAR(32) NULL,
    erp_match_status   NVARCHAR(16) NULL,
    erp_goods_code     NVARCHAR(64) NULL,
    erp_id             BIGINT NULL,
    erp_synced_at      DATETIME NULL,
    erp_pushed         BIT NULL DEFAULT ((0)),
    sort_code          NVARCHAR(32) NULL,
    fid                NVARCHAR(40) NULL,
    -- 标准宽 / 标准长（mm）；颜色名称 / 颜色代号（运行时补列，2026-11-09 同步进 schema）
    std_width          DECIMAL(18,4) NULL,
    std_length         DECIMAL(18,4) NULL,
    clr_name           NVARCHAR(128) NULL,
    clr_code           NVARCHAR(64) NULL,
    created_at         DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_material_master PRIMARY KEY (match_key)
);
CREATE INDEX ix_mm_erp_code ON material_master(erp_goods_code) WHERE ([erp_goods_code] IS NOT NULL);
CREATE INDEX ix_mm_material_code ON material_master(material_code) WHERE ([material_code] IS NOT NULL AND [material_code]<>'');
CREATE INDEX ix_mm_sort_code ON material_master(sort_code);

-- =====================================================================
-- 1.5) 单位换算表：unit_conversion
--      factor 方向固定：**1 个 to_unit(采购单位) = factor 个 from_unit(用量单位)**
--      例：1 吨 = 1000 kg；1 盒螺丝 = 100 个 → 15 元/盒 ÷ 100 = 0.15 元/个
--      material_key='*' 为通用行（同量纲换算，如 1 吨=1000 kg）；具体物料行覆盖通用行。
--      盒/包/根/张 这类「形态单位」不属于任何量纲，必须配物料级规则，代码无法自动推导。
--      round_up=1：必须整单位采购（用 50 个铆钉也得买 1 盒），报价按实际花的钱计。
-- =====================================================================
CREATE TABLE unit_conversion (
    -- 物料对齐键(match_key)；* = 通用规则（同量纲）
    material_key   NVARCHAR(32) NOT NULL DEFAULT ('*'),
    -- 用量单位（BOM 口径）：kg / piece / m / m²
    from_unit      NVARCHAR(16) NOT NULL,
    -- 采购单位（供应商口径）：t / 盒 / 包 / 根 / 张
    to_unit        NVARCHAR(16) NOT NULL,
    -- 1 个 to_unit = factor 个 from_unit
    factor         DECIMAL(18,6) NOT NULL,
    -- 量纲：mass/length/area/count（形态单位留空）
    dimension      NVARCHAR(16) NULL,
    -- 整单位采购进位：1=采购量向上取整（整盒/整根买）
    round_up       TINYINT NOT NULL DEFAULT ((0)),
    -- 换算依据说明，如「100 个/盒」「定尺 6 米/根」
    note           NVARCHAR(128) NULL,
    updated_at     DATETIME NULL DEFAULT (getdate()),
    created_at     DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_unit_conversion PRIMARY KEY (material_key, from_unit, to_unit)
);

-- =====================================================================
-- 2) 工艺路线（主辅表）：工序单价挂在「产品/部件」路由下，而非全局扁平表
--    主表 routing_master 按 产品(product)/部件(component) 归属；
--    辅表 routing_detail 列出该路线下的工序明细（工序名/单价/计价单位）。
--    解析顺序：部件(component)级路由优先，缺则回退 产品(product)级路由（主辅表继承）。
--    proc_name 负责和大模型输出对齐的工序名 = 大模型经 process_alias 归一后的值
--                      例：激光切割 / 折弯 / 钻孔 / 焊接 / 表面处理 / 机加工 / 组装 / 总装
-- =====================================================================
CREATE TABLE routing_master (
    -- 工艺路线编码（主键）
    routing_code   NVARCHAR(32) NOT NULL,
    -- 归属对象编码：产品code 或 部件code（主辅关系的外键）
    owner_code     NVARCHAR(32) NOT NULL,
    -- 归属类型：product=产品级 / component=部件级
    owner_type     NVARCHAR(8) NOT NULL,
    -- 路线名称
    name           NVARCHAR(64) NULL,
    -- 版本
    version        NVARCHAR(16) NULL,
    updated_at     DATETIME NULL DEFAULT (getdate()),
    created_at     DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_routing_master PRIMARY KEY (routing_code)
);

-- =====================================================================
-- routing_detail（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE routing_detail (
    id                 BIGINT IDENTITY(1,1) NOT NULL,
    -- FK → routing_master.routing_code（辅表关联主表）
    routing_code       NVARCHAR(32) NOT NULL,
    -- 工序序号
    seq                INT NOT NULL,
    -- 标准工序名（须与 process_alias 输出一致）
    proc_name          NVARCHAR(32) NOT NULL,
    -- 单价
    unit_price         DECIMAL(12,4) NOT NULL,
    -- 计价单位：piece=按件(×数量×次数) / kg=按重量(×零件重量×次数) / time=按次(×次数)
    price_unit         NVARCHAR(8) NOT NULL,
    -- 币种
    currency           NVARCHAR(8) NULL DEFAULT ('CNY'),
    updated_at         DATETIME NULL DEFAULT (getdate()),
    std_hours          DECIMAL(10,4) NULL,
    process_category   NVARCHAR(16) NULL,
    proc_code          NVARCHAR(64) NULL,
    mr_code            NVARCHAR(64) NULL,
    move_type          INT NULL,
    stk_code           NVARCHAR(32) NULL,
    created_at         DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_routing_detail PRIMARY KEY (id)
);
ALTER TABLE routing_detail ADD CONSTRAINT uk_route_proc UNIQUE (routing_code, proc_name, process_category);

-- =====================================================================
-- 图纸解析结果缓存 + 零件明细规范化表
--   cad_parse_result : 按 PDF 文件名缓存整份解析结果（parts_json 为 JSON 数组）
--   cad_parse_parts  : 把 parts_json 摊平成「一行一零件」的真表，
--                      用量(usage) / 用量单位(usage_unit) 独立成列，
--                      material(真材质·计价键) 与 part_type(构件类型) 分列存放
--                      （2026-10-21 用户口径：图纸提取的 material 混装两类值，
--                       类型值占住材质列会让计价查不到密度/单价 → 拆成两列）；
--                      可直接 SQL 统计、可直接 UPDATE 修订；
--                      老库由 演示数据表和插入.py 的 migrate_parse_parts() 迁移，
--                      新表读不到时代码自动回退 parts_json（向后兼容）。
-- =====================================================================
CREATE TABLE cad_parse_result (
    -- 识别键 = PDF 文件名（不含扩展名）
    pdf_name            NVARCHAR(128) NOT NULL,
    -- 原始 PDF 全路径
    pdf_path            NVARCHAR(512) NULL,
    -- 总装图识别出的产品名
    product_name        NVARCHAR(64) NULL,
    -- 产品图号
    product_no          NVARCHAR(64) NULL,
    -- 页面图片目录（界面按此目录展示图纸）
    img_dir             NVARCHAR(512) NULL,
    -- PDF 页数
    page_count          INT NULL,
    -- 零件明细（模型解析 + 人工修订后的权威数据）
    parts_json          NVARCHAR(MAX) NOT NULL,
    -- 总装图识别出的子部件 / 外购件
    assemblies_json     NVARCHAR(MAX) NULL,
    -- vlm=模型解析 / manual=人工修订
    source              NVARCHAR(16) NULL,
    updated_at          DATETIME NULL DEFAULT (getdate()),
    requirements_json   NVARCHAR(MAX) NULL,
    -- 解析人·用户代码（工号 / ERP fusrid）。2026-10-24：多人共用一套系统，解析历史要记是谁点的解析
    parsed_by_code      NVARCHAR(64) NULL,
    -- 解析人·用户名（ERP fusrname，列表页直显）。空 = 该列上线前解析的老记录，不回填
    parsed_by_name      NVARCHAR(128) NULL,
    -- GNN 结构推理器审计载荷（run_id / 时间戳 / 每行 before→after / 告警）。
    -- 2026-11-13 新增：独立于 parts_json / assemblies_json 的可追溯产物，支持回滚。
    -- 老库无此列时由 backend/graph/structure_writer.py::_ensure_graph_col 幂等 ALTER 补齐。
    structure_graph_json NVARCHAR(MAX) NULL,
    -- BOM 页面视图预计算载荷（零件成本 / 产品汇总 / 项目汇总）。2026-11-21 新增：
    -- 用户口径「页面数据在解析落库时就算好」，见 backend/bom_tree.py::precompute_bom_view；
    -- 写入与幂等 ALTER 见 backend/dal/biz_parse_persist.py::_ensure_parse_result_view_col。
    bom_view_json       NVARCHAR(MAX) NULL,
    created_at          DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_cad_parse_result PRIMARY KEY (pdf_name)
);

-- =====================================================================
-- cad_parse_parts（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE cad_parse_parts (
    -- 识别键 = PDF 文件名（FK → cad_parse_result.pdf_name）
    pdf_name            VARCHAR(128) NOT NULL,
    -- 零件行序号（同一图纸内从 0 递增，决定显示顺序）
    seq                 INT NOT NULL,
    -- 零件图号
    part_no             VARCHAR(64) NULL,
    -- 零件名称
    name                NVARCHAR(MAX) NULL,
    -- 规格（含工程师原始标注，如 25*12.5*0.9t*2709L）
    spec                NVARCHAR(MAX) NULL,
    -- 材质·计价键（= material_master.match_key；只放真材质，如 316L / 多层板）
    material            NVARCHAR(MAX) NULL,
    -- 件数（BOM 装配数量，计价乘数）
    qty                 DECIMAL(18,4) NULL,
    -- 【用量】该行总耗量 = 单件量 × 件数；口径见 usage_unit
    usage               DECIMAL(18,4) NULL,
    -- 【用量单位】BOM 口径：kg / piece / m / m²
    usage_unit          VARCHAR(16) NULL,
    -- 采购单位：t / 盒 / 包 / 根 / 张（冗余一份便于核对）
    purchase_unit       VARCHAR(16) NULL,
    -- 所属部件代号（BOM 归属，如 A1）
    source              VARCHAR(64) NULL,
    -- 自制 / 外购
    make_type           VARCHAR(16) NULL,
    -- 工序明细 [{name,times}]（一对多，仍以 JSON 存）
    processes_json      NVARCHAR(MAX) NULL,
    -- 其余字段（weight_kg / length_m / geom 等）保底不丢数据
    extra_json          NVARCHAR(MAX) NULL,
    -- vlm=模型解析 / manual=人工修订
    source_flag         VARCHAR(16) NULL,
    updated_at          DATETIME NULL,
    -- 分层BOM层级（产品=0；顶层部件=1；子部件零件=2…）
    level               VARCHAR(8) NULL,
    -- 父节点代号（所属部件，如 UPPER1；产品层为空）
    parent              VARCHAR(64) NULL,
    -- 节点类型：P=零件 / A=部件 / ROOT=产品
    node_type           VARCHAR(8) NULL,
    -- 构件/板件类型（方管 / 圆管 / PLY18 / MDF25 / 银镜 / 木饰面 / 铰链…），与 material 互斥；只展示与工艺用，不参与查价
    part_type           VARCHAR(64) NULL,
    -- 备注右侧独立料别列（S料 / R料）；空 = 该行没有标签，界面不显示
    material_tag        NVARCHAR(32) NULL,
    erp_material_code   VARCHAR(64) NULL,
    erp_match_status    VARCHAR(32) NULL,
    erp_type            VARCHAR(16) NULL,
    -- 产品前缀（多产品归属：门单/柜单多图框时 F0/F1/F2…，单产品为空；逐帧 VLM 按图框打标，下游据此类分 N 张独立示意图）
    product_prefix      VARCHAR(64) NULL,
    sort_code           VARCHAR(64) NULL,
    proc_code           NVARCHAR(64) NULL,
    parent_erp_code     NVARCHAR(35) NULL,
    parent_name         NVARCHAR(128) NULL,
    fid                 NVARCHAR(40) NULL,
    created_at          DATETIME NOT NULL DEFAULT (getdate()),
    net_l               DECIMAL(18,3) NULL,
    net_w               DECIMAL(18,3) NULL,
    net_h               DECIMAL(18,3) NULL,
    net_src             VARCHAR(16) NULL,
    drawing_no          VARCHAR(128) NULL,
    CONSTRAINT PK_cad_parse_parts PRIMARY KEY (pdf_name, seq)
);

-- =====================================================================
-- 文件名索引主表（第 13 张表，2026-09-28 新增）
--   drawing_master : 图纸不跨层传递，一切以「文件名」为索引。
--                    cad_parse_result / cad_parse_parts / quote.json
--                    都以 pdf_name 引用它；缺表由核心自动补建，
--                    解析保存时 upsert，估价时刷新 last_estimate_*。
-- =====================================================================
CREATE TABLE drawing_master (
    -- 文件名（不含扩展名）= 全局唯一索引键
    pdf_name           NVARCHAR(128) NOT NULL,
    -- 产品名
    product_name       NVARCHAR(64) NULL,
    -- 产品图号
    product_no         NVARCHAR(64) NULL,
    -- PDF 页数
    page_count         INT NULL,
    -- vlm=模型解析 / local=本地几何 / manual=人工修订
    source             NVARCHAR(16) NULL,
    -- 页面图片目录
    img_dir            NVARCHAR(512) NULL,
    -- 零件数（解析保存时快照）
    part_count         INT NULL,
    -- 子部件数
    asm_count          INT NULL,
    -- 首次登记时间
    first_seen_at      DATETIME NULL,
    -- 最近解析/修订时间
    last_parsed_at     DATETIME NULL,
    -- 最近估价时间
    last_estimate_at   DATETIME NULL,
    -- 最近估价总成本（元）
    last_total         DECIMAL(12,2) NULL,
    -- 备注（最近一次设计变更摘要）
    note               NVARCHAR(500) NULL,
    -- 修订版本号（每次设计修改保存+1，登记设计变更记录）
    revision           INT NOT NULL DEFAULT ((0)),
    -- 订单号（原 order_no.json 本地文件，2026-10-20 起入库）
    order_no           VARCHAR(128) NULL,
    -- 订单号来源（录入方/文件名）
    order_no_src       VARCHAR(256) NULL,
    -- 订单号最近更新时间
    order_no_at        DATETIME NULL,
    created_at         DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_drawing_master PRIMARY KEY (pdf_name)
);

-- =====================================================================
-- 图纸内容索引（2026-10-20 新增，第 14 张表）
--   drawing_content_index : 「文件内容 SHA1 → 已解析图纸文件名」的反查索引。
--     原为 <result_root>/_content_index.json 本地文件，属**业务状态**（决定复不复用、
--     复用谁），不是可再生缓存 —— 按用户决策「本地状态一律入库」改为本表。
--     用途：同一份图纸改了文件名（另存为 / 复制）时，按字节指纹命中已有结果，
--     直接克隆、零模型调用。源结果被删时由调用方回验 cad_parse_result 兜底
--     （库是唯一事实来源，宁可重跑也不给空结果）。
-- =====================================================================
CREATE TABLE drawing_content_index (
    -- 文件内容 SHA1（只看字节，与文件名/时间无关）
    digest          VARCHAR(64) NOT NULL,
    -- 命中该内容的已解析图纸文件名
    pdf_name        VARCHAR(128) NOT NULL,
    -- 登记时零件数快照
    n_parts         INT NULL,
    -- 登记时间
    registered_at   DATETIME NULL,
    CONSTRAINT PK_drawing_content_index PRIMARY KEY (digest)
);

-- =====================================================================
-- 图纸帧（图框）元数据（2026-10-20 新增，第 15 张表）
--   drawing_frame_meta : 按 (pdf_name, kind) 存两类别名数据，原先是两个本地 JSON：
--     kind='frames'   ← <结果目录>/frames/_frames.json（图框清单 + 渲染指纹 sig/src_sig/auto）
--     kind='frame_nos'← <结果目录>/frames/_frame_nos.json（图框→图号识别缓存）
--   为什么入库：这两者是**业务状态**而非可再生缓存 ——
--     · frames 的 sig/src_sig 决定「这批图能不能直接复用」，命中即跳过检测+渲染（省 100s+）；
--     · frame_nos 决定出图文件名与前端按图号过滤。
--     两者一旦丢失，代价是每次重新检测/识别，而不是像像素缓存那样重算即可。
--   注意：帧图（PNG/JPG）本身仍落磁盘 —— 二进制图像不能成行，且必须能被前端按路径直读；
--     本表只存「清单与指纹」这类状态。
-- =====================================================================
CREATE TABLE drawing_frame_meta (
    -- 图纸文件名（不含扩展名）
    pdf_name       VARCHAR(128) NOT NULL,
    -- frames=图框清单 / frame_nos=图号缓存
    kind           VARCHAR(16) NOT NULL,
    -- JSON 载荷（原 _frames.json / _frame_nos.json 内容）
    payload_json   NVARCHAR(MAX) NULL,
    -- 最近写入时间
    updated_at     DATETIME NULL,
    created_at     DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_drawing_frame_meta PRIMARY KEY (pdf_name, kind)
);

-- =====================================================================
-- 三维重建结果（2026-10-20 新增，第 16 张表）
--   model3d_result : PDF 三视图 → 板件装配的**业务结果**（板件清单/网格/尺寸）。
--     原为 <导出目录>/三维模型/<key>.json 本地文件，每次「查看历史」靠扫目录读 JSON，
--     属业务数据而非可再生缓存 —— 按用户决策「本地状态一律入库」改为本表。
--     GLB / 预览 HTML 仍落磁盘：二进制与自包含页面必须能按 URL 直读，本表只存清单与元数据。
--     历史列表按 created_at 倒序（key 是内容哈希，按文件名排等于随机序）。
-- =====================================================================
CREATE TABLE model3d_result (
    -- 模型键（含源 PDF 内容的 md5 哈希）
    model_key      VARCHAR(64) NOT NULL,
    -- 模型名称（产品名）
    name           VARCHAR(256) NULL,
    -- 外形规格 W×D×H mm
    spec           VARCHAR(128) NULL,
    -- 板件数快照（历史列表直接用，免解析载荷）
    part_count     INT NULL,
    -- 融合结果结构合理性实算分
    confidence     DECIMAL(6,3) NULL,
    -- 源 PDF 路径
    source_pdf     VARCHAR(512) NULL,
    -- 完整结果 JSON（parts/notes/mesh_opt/url 等）
    payload_json   NVARCHAR(MAX) NULL,
    -- 生成时间（历史列表排序键）
    created_at     DATETIME NULL,
    -- 最近写入时间
    updated_at     DATETIME NULL,
    CONSTRAINT PK_model3d_result PRIMARY KEY (model_key)
);

-- =====================================================================
-- 通用业务缓存（2026-10-20 新增，第 17 张表）
--   app_cache : 按 (ns, cache_key) 存「决定复用的缓存」——原先散在磁盘各处：
--     ns='ai_semantic' ← _ai_cache/<md5>.json      （AI 语义层构件抽取结果）
--     ns='ai_read'     ← .cache/AI读图/<key>.json  （AI 逐框读图结果）
--     ns='frame_scan'  ← .cache/图框快扫/<hash>.json（图框快扫结果）
--     ns='genbom'      ← <out_dir>/.genbom_cache.json（ComfyUI 出图产物路径）
--     ns='frame_sig'   ← <frames>/<图名>.png.sig  （逐帧渲染指纹，决定成图能否复用）
--   为什么入库：这些缓存决定「要不要重跑一次昂贵计算」（AI 调模型 ~60s / 重渲 40s），
--     丢了就要重付成本，且跨机/多人共享时各算各的 —— 属业务状态而非纯像素缓存。
--   保留磁盘文件的部分：AI 读图与快扫的**像素/图元**产物本身仍落盘（前端要按路径直读）。
-- =====================================================================
CREATE TABLE app_cache (
    -- 缓存命名空间（ai_semantic / ai_read / frame_scan / genbom / frame_sig）
    ns             VARCHAR(32) NOT NULL,
    -- 缓存键（原磁盘文件名去扩展名 / 内容哈希）
    cache_key      VARCHAR(256) NOT NULL,
    -- 缓存载荷 JSON
    payload_json   NVARCHAR(MAX) NULL,
    -- 载荷字节数（GC 用）
    bytes          INT NULL,
    -- 写入时间（GC 淘汰最旧用）
    created_at     DATETIME NULL,
    -- 最近更新时间
    updated_at     DATETIME NULL,
    CONSTRAINT PK_app_cache PRIMARY KEY (ns, cache_key)
);
CREATE INDEX ix_cache_created ON app_cache(created_at);

-- =====================================================================
-- 应用用户表：app_user（2026-10-23）
--   用户数据由 ERP 同步而来（数夫 sfapi ADM001/ADM_USRMST，或 erp.user_sql），
--   本表是本地副本，只做 upsert、不删除；「登录」= 选择展示身份，免密、不做鉴权。
--   运行时由 business_logic/biz_user.ensure_table() 幂等建表；此处为结构基线。
-- =====================================================================
CREATE TABLE app_user (
    -- 用户代码（ERP fusrid / 工号）
    user_code    NVARCHAR(64) NOT NULL,
    -- 用户名（ERP fusrname）
    user_name    NVARCHAR(128) NOT NULL,
    enabled      BIT NOT NULL DEFAULT ((1)),
    -- erp / erp_api（记录来源，便于排障）
    source       NVARCHAR(32) NULL,
    -- 最近一次同步时间
    synced_at    DATETIME NULL,
    updated_at   DATETIME NULL,
    created_at   DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_app_user PRIMARY KEY (user_code)
);

-- =====================================================================
-- 应用物料库表：app_material（2026-10-23）
--   物料主数据由 ERP 同步而来（数夫 sfapi BOM005_FrmRM / BOM005_RMMst，
--   或 erp.material_sql），本表是本地副本，只做 upsert、不删除。
--   2026-11-28 统一：material_master 是页面「物料库」与 BOM 选料的唯一主档；
--   app_material 是兼容副本（ERP 全字段），由同一次物料同步双写，页面不再直接读它。
--   运行时由 business_logic/biz_material.ensure_table() 幂等建表；此处为结构基线。
--   字段映射：fGoodsCode→goods_code(PK)  fGoodsName→goods_name  fSortName→sort_name
--     fBusinessUnitName→price_unit  fStdUnitName→qty_unit  fStkUnitName→stock_unit
--     fBrandName→brand  fClrName→color  fSizeDesc→spec  fToQty2→conv_qty
--     fLastPchUp→price  fGoodsId→erp_id  fnh→thickness（本接口未返回，列预留）
-- =====================================================================
CREATE TABLE app_material (
    -- 物料代号（ERP fgoodscode，主键）
    goods_code   NVARCHAR(64) NOT NULL,
    -- 材料名称（ERP fgoodsname）
    goods_name   NVARCHAR(256) NOT NULL,
    -- ERP 内部ID（fgoodsid）
    erp_id       BIGINT NULL,
    -- 类别名称（fsortname）
    sort_name    NVARCHAR(128) NULL,
    -- 计价单位（fbusinessunitname，如 张）
    price_unit   NVARCHAR(32) NULL,
    -- 用量单位（fstdunitname，如 平方米）
    qty_unit     NVARCHAR(32) NULL,
    -- 采购单位（fstkunitname，如 张）
    stock_unit   NVARCHAR(32) NULL,
    -- 币种，默认 CNY
    currency     NVARCHAR(8) NULL DEFAULT ('CNY'),
    -- 品牌名称（fbrandname）
    brand        NVARCHAR(128) NULL,
    -- 颜色名称（fclrname）
    color        NVARCHAR(128) NULL,
    -- 规格描述（fsizedesc）
    spec         NVARCHAR(512) NULL,
    -- 厚度（fnh；本接口未返回，列预留）
    thickness    NVARCHAR(64) NULL,
    -- 净长 mm（ERP fnl；对接物料库时一并获取）
    length_mm    DECIMAL(18,4) NULL,
    -- 净宽 mm（ERP fnw；对接物料库时一并获取）
    width_mm     DECIMAL(18,4) NULL,
    -- 净高 mm（ERP fnh；与 thickness 同源，对外暴露为「高」）
    height_mm    DECIMAL(18,4) NULL,
    -- 换算数量（标准单位→库存单位，ftoqty2）
    conv_qty     DECIMAL(18,6) NULL,
    -- 采购价 / 单价（flastpchup）
    price        DECIMAL(12,4) NULL,
    -- erp_api / erp（记录来源，便于排障）
    source       NVARCHAR(32) NULL,
    -- 最近一次同步时间
    synced_at    DATETIME NULL,
    updated_at   DATETIME NULL,
    CONSTRAINT PK_app_material PRIMARY KEY (goods_code)
);
CREATE INDEX ix_app_mat_name ON app_material(goods_name);
CREATE INDEX ix_app_mat_sort ON app_material(sort_name) INCLUDE (goods_name, price_unit, qty_unit);

-- =====================================================================
-- 应用工序（工艺路线）表：app_process（2026-10-23）
--   工序主数据由 ERP 同步而来（数夫 sfapi Formcommon / PRCMST，
--   或 erp.routing_master_sql），本表是本地副本，只做 upsert、不删除。
--   与 BOM 算价的 routing_master/routing_detail 区分：routing_master 是
--   产品/部件级路由（主辅表，承载工序明细与计价）；app_process 是「工序库」
--   全量副本（工序代号/名称/标准工价），供检索、绑定与算价引用。
--   运行时由 business_logic/biz_process.ensure_table() 幂等建表；此处为结构基线。
--   字段映射：fPrcCode→process_code(PK)  fPrcName→process_name
--     fStdHUp→price（工序标准工价(小时) = 工序单价）
--     routing_code 默认 'product:*'（工艺路线编号通配，类比 unit_conversion.material_key='*'）
--     currency 默认 CNY；price_unit 取材料的计价单位（本接口不返回，列预留 NULL，
--     按物料绑定/算价时从 app_material.price_unit 解析）
-- =====================================================================
CREATE TABLE app_process (
    -- 工序代号（ERP fprccode，主键）
    process_code   NVARCHAR(64) NOT NULL,
    -- 工序名称（ERP fprcname）
    process_name   NVARCHAR(256) NOT NULL,
    -- 工艺路线编号（默认通配 product:*）
    routing_code   NVARCHAR(64) NULL DEFAULT ('product:*'),
    -- 工序标准工价(小时) / 工序单价（fstdhup）
    price          DECIMAL(12,4) NULL,
    -- 币种，默认 CNY
    currency       NVARCHAR(8) NULL DEFAULT ('CNY'),
    -- 计价单位（取材料的计价单位；本接口不返回，列预留）
    price_unit     NVARCHAR(32) NULL,
    -- erp_api / erp（记录来源，便于排障）
    source         NVARCHAR(32) NULL,
    -- 最近一次同步时间
    synced_at      DATETIME NULL,
    updated_at     DATETIME NULL,
    move_type      INT NULL,
    stk_code       NVARCHAR(32) NULL,
    created_at     DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_app_process PRIMARY KEY (process_code)
);
CREATE INDEX IX_app_process_process_code ON app_process(process_code);

-- =====================================================================
-- 人工确认样本库：parse_confirm_sample（2026-10-23 新增）
--   用途：AI 反馈闭环 —— 人工在 BOM 表里确认/修正过的行，沉淀成「口径」，
--   下次解析**同类**图纸时注入 AI 提示词（命名写法 / 规格格式 / 材质键 / 单位），
--   让 AI 推断「越来越符合预期」。
--   · 行级确认态（confirm_state/confirm_by/confirm_at）随零件行走 parts_json 与
--     cad_parse_parts.extra_json，**不占真列**（免改既有表结构）；
--   · 本表只存**跨图纸**复用的口径样本，键 = 归一产品名|归一零件名；
--   · 只存**已确认/已修正**的行 —— 未经确认的 AI 猜测不能反过来教 AI；
--   · 注入时只给「写法与口径」，尺寸与数量仍要求模型按本图实测重算。
--   运行时由 business_logic/biz_confirm.ensure_table() 幂等建表；此处为结构基线。
-- =====================================================================
CREATE TABLE parse_confirm_sample (
    -- 自增主键
    id              BIGINT IDENTITY(1,1) NOT NULL,
    -- 样本键 = 归一产品名|归一零件名（唯一）
    sample_key      NVARCHAR(256) NOT NULL,
    -- 来源图纸（文件名）
    pdf_name        NVARCHAR(128) NULL,
    -- 产品名（图纸/文件名）
    product_name    NVARCHAR(128) NULL,
    -- 品类关键词（床头柜/鞋柜/书柜…）
    category        NVARCHAR(32) NULL,
    -- 零件名称
    part_name       NVARCHAR(128) NOT NULL,
    -- 零件图号
    part_no         NVARCHAR(64) NULL,
    -- 人工确认后的规格原值
    spec            NVARCHAR(256) NULL,
    -- 规格写法模板（数字占位，如 ###x###x##）
    spec_pattern    NVARCHAR(64) NULL,
    -- 材质键（计价键）
    material        NVARCHAR(64) NULL,
    -- 构件/板件类型
    part_type       NVARCHAR(64) NULL,
    -- 件数
    qty             DECIMAL(18,4) NULL,
    -- 用量
    usage           DECIMAL(18,4) NULL,
    -- 用量单位
    usage_unit      NVARCHAR(16) NULL,
    -- 自制 / 外购
    make_type       NVARCHAR(16) NULL,
    -- 所属部件
    parent          NVARCHAR(64) NULL,
    -- confirmed=已确认 / edited=人工修正
    confirm_state   NVARCHAR(16) NULL,
    -- 确认人
    confirm_by      NVARCHAR(64) NULL,
    -- 确认时间
    confirm_at      DATETIME NULL,
    -- 备注（人工口径说明）
    note            NVARCHAR(500) NULL,
    -- 命中次数（被检索引用到的次数）
    hit_count       INT NULL,
    created_at      DATETIME NULL,
    updated_at      DATETIME NULL,
    CONSTRAINT PK_parse_confirm_sample PRIMARY KEY (id)
);
ALTER TABLE parse_confirm_sample ADD CONSTRAINT uk_parse_confirm_sample UNIQUE (sample_key);

-- =====================================================================
-- 产品类别树形表：goods_sort（2026-10-26 新增）
--   用途：从 ERP（数夫 sfapi，form=Formcommon / inter=COPM_GoodsAllSortMst）同步
--   产品类别树，前端按 fpsortcode 递归成树展示。
--   · fsortcode  = ERP 类别代号（主键）
--   · fsortname  = 类别名称
--   · fpsortcode = 上级类别代号（前端树形递归用；空 / 根 = 顶级类别）
--   · fgoodstype = 货品类型（2026-10-29 加；★2026-11-06 用户口径完整字典：
--                  1产品 / 2材料 / 3部件 / 4设备 / 5工模具 / 6刀具 /
--                  7板件 / 8自定义 / 9门板自定义 / 10工序（bom_tree 专用）；
--                  0项目 同样是 bom_tree 专用；
--                  A部件分类库 / D外协工艺 = ERP 实测遗留代号，保留显示不删。
--                  唯一事实源 common/bom_type_dict.py；基础数据页按它拆类别标签页。
--                  老库由 biz_goods_sort.ensure_table() 自动 ALTER 补列）
--   · 类别库只走接口同步（无 SQL 回落通道），运行时由
--     business_logic/biz_goods_sort.ensure_table() 幂等建表；此处为结构基线。
-- =====================================================================
CREATE TABLE goods_sort (
    -- ERP 类别代号（主键）
    fsortcode    NVARCHAR(64) NOT NULL,
    -- 类别名称
    fsortname    NVARCHAR(128) NOT NULL,
    -- 上级类别代号（树形递归用）
    fpsortcode   NVARCHAR(64) NULL,
    -- erp_api（记录来源，便于排障）
    source       NVARCHAR(32) NULL,
    -- 最近一次同步时间
    synced_at    DATETIME NULL,
    updated_at   DATETIME NULL,
    -- 货品类型（1产品/2材料/3部件…9门板自定义/10工序）
    fgoodstype   NVARCHAR(8) NULL,
    CONSTRAINT PK_goods_sort PRIMARY KEY (fsortcode)
);

-- =====================================================================
-- 类别合并映射（2026-11-05）：已经合并掉的「重复代号」→ 保留的主代号。
--   用途：① sync_goods_sort 拉到这些代号时跳过，防止删掉的重复行被同步拉回来；
--         ② sort_index 把废弃代号归一到主号，界面/取号/算价只看得到一个类别。
--   数夫没有删除类别的 action，ERP 端原行仍在，本表是「本系统层面的合并」凭证。
-- =====================================================================
CREATE TABLE goods_sort_merge (
    -- 被合并掉的 ERP 类别代号
    old_code         NVARCHAR(64) NOT NULL,
    -- 保留的主代号
    canonical_code   NVARCHAR(64) NOT NULL,
    -- 类别名（排障用）
    sort_name        NVARCHAR(128) NULL,
    reason           NVARCHAR(256) NULL,
    created_at       DATETIME NULL,
    CONSTRAINT PK_goods_sort_merge PRIMARY KEY (old_code)
);

-- =====================================================================
-- biz_rule_config（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE biz_rule_config (
    rule_key     NVARCHAR(100) NOT NULL,
    value_json   NVARCHAR(MAX) NOT NULL,
    note         NVARCHAR(500) NULL,
    updated_at   DATETIME NULL,
    created_at   DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_biz_rule_config PRIMARY KEY (rule_key)
);

-- =====================================================================
-- bom_tree（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE bom_tree (
    pdf_name              NVARCHAR(255) NOT NULL,
    seq                   INT NOT NULL,
    level                 INT NULL,
    node_type             NVARCHAR(16) NULL,
    parent                NVARCHAR(255) NULL,
    part_no               NVARCHAR(64) NULL,
    drawing_no            NVARCHAR(128) NULL,
    name                  NVARCHAR(255) NULL,
    spec                  NVARCHAR(255) NULL,
    material              NVARCHAR(64) NULL,
    shape                 NVARCHAR(64) NULL,
    qty                   DECIMAL(18,4) NULL,
    net_kg                DECIMAL(18,4) NULL,
    gross_kg              DECIMAL(18,4) NULL,
    usage                 DECIMAL(18,6) NULL,
    usage_unit            NVARCHAR(16) NULL,
    mat_cost              DECIMAL(18,2) NULL,
    proc_name             NVARCHAR(128) NULL,
    proc_times            DECIMAL(18,2) NULL,
    proc_price            DECIMAL(18,4) NULL,
    proc_hours            DECIMAL(18,4) NULL,
    labor_cost            DECIMAL(18,2) NULL,
    subtotal              DECIMAL(18,2) NULL,
    formula               NVARCHAR(500) NULL,
    confirmed             BIT NOT NULL DEFAULT ((0)),
    confirmed_at          DATETIME NULL,
    confirmed_by          NVARCHAR(64) NULL,
    updated_at            DATETIME NULL,
    make_type             NVARCHAR(16) NULL,
    tech_requirement      NVARCHAR(1000) NULL,
    process_requirement   NVARCHAR(1000) NULL,
    part_type             NVARCHAR(64) NULL,
    fid                   NVARCHAR(64) NULL,
    sort_code             NVARCHAR(16) NULL,
    level_path            NVARCHAR(32) NULL,
    goods_type            INT NULL,
    erp_code              NVARCHAR(64) NULL,
    parent_erp_code       NVARCHAR(64) NULL,
    id                    INT IDENTITY(1,1) NOT NULL,
    parent_id             BIGINT NULL,
    created_at            DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_bom_tree PRIMARY KEY (id)
);
CREATE INDEX ix_bom_erp_code ON bom_tree(erp_code) WHERE ([erp_code] IS NOT NULL);
CREATE INDEX ix_bom_pdf_parent ON bom_tree(pdf_name, parent_id);
CREATE INDEX ix_bom_pdf_seq ON bom_tree(pdf_name, seq);
CREATE UNIQUE INDEX uq_bom_tree_fid ON bom_tree(pdf_name, fid);

-- =====================================================================
-- drawing_spec（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE drawing_spec (
    drawing_no   NVARCHAR(64) NOT NULL,
    name         NVARCHAR(128) NULL,
    spec         NVARCHAR(128) NULL,
    material     NVARCHAR(64) NULL,
    erp_type     NVARCHAR(32) NULL,
    source       NVARCHAR(32) NULL,
    updated_at   DATETIME NULL,
    created_at   DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_drawing_spec PRIMARY KEY (drawing_no)
);

-- =====================================================================
-- drawing_status（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE drawing_status (
    pdf_name     NVARCHAR(255) NOT NULL,
    status       NVARCHAR(32) NOT NULL,
    note         NVARCHAR(500) NULL,
    updated_at   DATETIME NULL,
    created_at   DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_drawing_status PRIMARY KEY (pdf_name)
);

-- =====================================================================
-- erp_bom_link（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE erp_bom_link (
    pdf_name        NVARCHAR(255) NOT NULL,
    row_key         NVARCHAR(255) NOT NULL,
    seq             INT NULL,
    part_no         NVARCHAR(64) NULL,
    name            NVARCHAR(255) NULL,
    match_key       NVARCHAR(128) NULL,
    material_code   NVARCHAR(64) NULL,
    match_status    NVARCHAR(32) NULL,
    locked          BIT NOT NULL DEFAULT ((0)),
    source          NVARCHAR(32) NULL,
    note            NVARCHAR(500) NULL,
    created_at      DATETIME NULL,
    updated_at      DATETIME NULL,
    CONSTRAINT PK_erp_bom_link PRIMARY KEY (pdf_name, row_key)
);
CREATE INDEX ix_link_seq ON erp_bom_link(pdf_name, seq);

-- =====================================================================
-- erp_dict_unit（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE erp_dict_unit (
    funitcode    NVARCHAR(32) NOT NULL,
    funitname    NVARCHAR(64) NOT NULL,
    synced_at    DATETIME NOT NULL,
    created_at   DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_erp_dict_unit PRIMARY KEY (funitcode)
);

-- =====================================================================
-- erp_goods_*（2026-11-16 按 fGoodsType 分表；erp_goods_info 改为 UNION ALL 视图）
--   1=产品 2=部件 3=材料 其余落 other。四张表同构，由
--   business_logic/biz_erp_goods_sync._ensure_tables() 保证与 DDL 一致。
-- =====================================================================
CREATE TABLE erp_goods_product (
    fGoodsCode    NVARCHAR(64) NOT NULL,
    fGoodsID      INT NULL,
    fGoodsName    NVARCHAR(512) NULL,
    fGoodsType    NVARCHAR(8) NULL,
    fnh           FLOAT NULL,
    fnl           FLOAT NULL,
    fnw           FLOAT NULL,
    fQuickQuery   NVARCHAR(64) NULL,
    fSizeDesc     NVARCHAR(512) NULL,
    fStdUnit      NVARCHAR(16) NULL,
    fActive       BIT NOT NULL DEFAULT ((1)),
    synced_at     DATETIME NULL,
    CONSTRAINT PK_erp_goods_product PRIMARY KEY (fGoodsCode)
);
CREATE TABLE erp_goods_part (
    fGoodsCode    NVARCHAR(64) NOT NULL,
    fGoodsID      INT NULL,
    fGoodsName    NVARCHAR(512) NULL,
    fGoodsType    NVARCHAR(8) NULL,
    fnh           FLOAT NULL,
    fnl           FLOAT NULL,
    fnw           FLOAT NULL,
    fQuickQuery   NVARCHAR(64) NULL,
    fSizeDesc     NVARCHAR(512) NULL,
    fStdUnit      NVARCHAR(16) NULL,
    fActive       BIT NOT NULL DEFAULT ((1)),
    synced_at     DATETIME NULL,
    CONSTRAINT PK_erp_goods_part PRIMARY KEY (fGoodsCode)
);
CREATE TABLE erp_goods_material (
    fGoodsCode    NVARCHAR(64) NOT NULL,
    fGoodsID      INT NULL,
    fGoodsName    NVARCHAR(512) NULL,
    fGoodsType    NVARCHAR(8) NULL,
    fnh           FLOAT NULL,
    fnl           FLOAT NULL,
    fnw           FLOAT NULL,
    fQuickQuery   NVARCHAR(64) NULL,
    fSizeDesc     NVARCHAR(512) NULL,
    fStdUnit      NVARCHAR(16) NULL,
    fActive       BIT NOT NULL DEFAULT ((1)),
    synced_at     DATETIME NULL,
    CONSTRAINT PK_erp_goods_material PRIMARY KEY (fGoodsCode)
);
CREATE TABLE erp_goods_other (
    fGoodsCode    NVARCHAR(64) NOT NULL,
    fGoodsID      INT NULL,
    fGoodsName    NVARCHAR(512) NULL,
    fGoodsType    NVARCHAR(8) NULL,
    fnh           FLOAT NULL,
    fnl           FLOAT NULL,
    fnw           FLOAT NULL,
    fQuickQuery   NVARCHAR(64) NULL,
    fSizeDesc     NVARCHAR(512) NULL,
    fStdUnit      NVARCHAR(16) NULL,
    fActive       BIT NOT NULL DEFAULT ((1)),
    synced_at     DATETIME NULL,
    CONSTRAINT PK_erp_goods_other PRIMARY KEY (fGoodsCode)
);
CREATE INDEX ix_egm_name ON erp_goods_material(fGoodsName);
CREATE INDEX ix_egm_quick ON erp_goods_material(fQuickQuery);
CREATE INDEX ix_egm_type ON erp_goods_material(fGoodsType);
CREATE INDEX ix_egp_name ON erp_goods_part(fGoodsName);
CREATE INDEX ix_egp_quick ON erp_goods_part(fQuickQuery);
CREATE INDEX ix_egp_type ON erp_goods_part(fGoodsType);
CREATE INDEX ix_egpr_name ON erp_goods_product(fGoodsName);
CREATE INDEX ix_egpr_quick ON erp_goods_product(fQuickQuery);
CREATE INDEX ix_egpr_type ON erp_goods_product(fGoodsType);
CREATE INDEX ix_ego_name ON erp_goods_other(fGoodsName);
CREATE INDEX ix_ego_quick ON erp_goods_other(fQuickQuery);
CREATE INDEX ix_ego_type ON erp_goods_other(fGoodsType);

-- 兼容视图：老代码/报表仍读 erp_goods_info，四表并集对外保持原表形态。
CREATE VIEW erp_goods_info AS
    SELECT fGoodsCode, fGoodsID, fGoodsName, fGoodsType, fnh, fnl, fnw,
           fQuickQuery, fSizeDesc, fStdUnit, fActive, synced_at FROM erp_goods_product
UNION ALL
    SELECT fGoodsCode, fGoodsID, fGoodsName, fGoodsType, fnh, fnl, fnw,
           fQuickQuery, fSizeDesc, fStdUnit, fActive, synced_at FROM erp_goods_part
UNION ALL
    SELECT fGoodsCode, fGoodsID, fGoodsName, fGoodsType, fnh, fnl, fnw,
           fQuickQuery, fSizeDesc, fStdUnit, fActive, synced_at FROM erp_goods_material
UNION ALL
    SELECT fGoodsCode, fGoodsID, fGoodsName, fGoodsType, fnh, fnl, fnw,
           fQuickQuery, fSizeDesc, fStdUnit, fActive, synced_at FROM erp_goods_other;


-- =====================================================================
-- erp_sync_batch（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE erp_sync_batch (
    batch_id      NVARCHAR(64) NOT NULL,
    biz_type      NVARCHAR(32) NOT NULL,
    source        NVARCHAR(255) NULL,
    started_at    DATETIME NULL,
    finished_at   DATETIME NULL,
    total         INT NULL,
    inserted      INT NULL,
    updated       INT NULL,
    skipped       INT NULL,
    failed        INT NULL,
    status        NVARCHAR(16) NULL,
    message       NVARCHAR(1000) NULL,
    created_at    DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_erp_sync_batch PRIMARY KEY (batch_id)
);

-- =====================================================================
-- erp_sync_log（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE erp_sync_log (
    id           INT IDENTITY(1,1) NOT NULL,
    batch_id     NVARCHAR(64) NULL,
    level        NVARCHAR(16) NULL,
    item         NVARCHAR(128) NULL,
    message      NVARCHAR(1000) NULL,
    created_at   DATETIME NULL,
    CONSTRAINT PK_erp_sync_log PRIMARY KEY (id)
);

-- =====================================================================
-- material_density（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE material_density (
    match_key    NVARCHAR(32) NOT NULL,
    density      DECIMAL(10,4) NOT NULL,
    note         NVARCHAR(128) NULL,
    updated_at   DATETIME NULL DEFAULT (getdate()),
    created_at   DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_material_density PRIMARY KEY (match_key)
);

-- =====================================================================
-- material_waste_rate（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE material_waste_rate (
    match_key    NVARCHAR(255) NOT NULL,
    waste_rate   DECIMAL(9,6) NOT NULL,
    note         NVARCHAR(500) NULL,
    updated_at   DATETIME NULL,
    created_at   DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_material_waste_rate PRIMARY KEY (match_key)
);

-- =====================================================================
-- overhead_rate（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE overhead_rate (
    scope          NVARCHAR(255) NOT NULL,
    sales_rate     DECIMAL(9,6) NOT NULL,
    admin_rate     DECIMAL(9,6) NOT NULL,
    finance_rate   DECIMAL(9,6) NOT NULL,
    waste_rate     DECIMAL(9,6) NOT NULL,
    updated_at     DATETIME NULL,
    created_at     DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_overhead_rate PRIMARY KEY (scope)
);

-- =====================================================================
-- part_structure_template（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE part_structure_template (
    node_key        NVARCHAR(400) NOT NULL,
    template_key    NVARCHAR(200) NOT NULL,
    part_name       NVARCHAR(128) NOT NULL,
    template_name   NVARCHAR(128) NULL,
    parent_key      NVARCHAR(400) NULL,
    level           INT NOT NULL,
    seq             INT NOT NULL,
    node_type       NVARCHAR(16) NULL,
    item_code       NVARCHAR(64) NULL,
    name            NVARCHAR(128) NULL,
    spec            NVARCHAR(256) NULL,
    make_type       NVARCHAR(16) NULL,
    material        NVARCHAR(64) NULL,
    unit_name       NVARCHAR(16) NULL,
    usage_unit      NVARCHAR(16) NULL,
    usage_qty       DECIMAL(18,6) NULL,
    length_mm       DECIMAL(18,4) NULL,
    width_mm        DECIMAL(18,4) NULL,
    thickness_mm    DECIMAL(18,4) NULL,
    process         NVARCHAR(512) NULL,
    occ_count       INT NOT NULL DEFAULT ((1)),
    variant         INT NOT NULL DEFAULT ((1)),
    sig             NVARCHAR(64) NULL,
    source          NVARCHAR(32) NULL,
    src_file        NVARCHAR(260) NULL,
    updated_at      DATETIME NULL,
    created_at      DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_part_structure_template PRIMARY KEY (node_key)
);

-- =====================================================================
-- quote_result（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE quote_result (
    pdf_name       NVARCHAR(255) NOT NULL,
    product_name   NVARCHAR(255) NULL,
    mat            DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    labor          DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    base           DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    waste          DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    sales          DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    admin          DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    finance        DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    period         DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    total          DECIMAL(18,2) NOT NULL DEFAULT ((0)),
    waste_rate     DECIMAL(9,6) NOT NULL DEFAULT ((0)),
    sales_rate     DECIMAL(9,6) NOT NULL DEFAULT ((0)),
    admin_rate     DECIMAL(9,6) NOT NULL DEFAULT ((0)),
    finance_rate   DECIMAL(9,6) NOT NULL DEFAULT ((0)),
    part_count     INT NOT NULL DEFAULT ((0)),
    gap_count      INT NOT NULL DEFAULT ((0)),
    draw_status    NVARCHAR(32) NULL,
    stale          NVARCHAR(16) NOT NULL DEFAULT ('否'),
    actor          NVARCHAR(64) NULL,
    note           NVARCHAR(500) NULL,
    priced_at      DATETIME NULL,
    created_at     DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_quote_result PRIMARY KEY (pdf_name)
);
CREATE INDEX ix_quote_priced ON quote_result(priced_at);

-- =====================================================================
-- quote_result_part（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE quote_result_part (
    id              INT IDENTITY(1,1) NOT NULL,
    pdf_name        NVARCHAR(255) NOT NULL,
    part_no         NVARCHAR(255) NULL,
    part_name       NVARCHAR(255) NULL,
    spec            NVARCHAR(255) NULL,
    material        NVARCHAR(255) NULL,
    qty             DECIMAL(18,4) NULL,
    usage_unit      NVARCHAR(32) NULL,
    purchase_unit   NVARCHAR(32) NULL,
    price           DECIMAL(18,4) NULL,
    mat             DECIMAL(18,2) NULL,
    labor           DECIMAL(18,2) NULL,
    hours           DECIMAL(18,3) NULL,
    subtotal        DECIMAL(18,2) NULL,
    gap             INT NULL,
    reason          NVARCHAR(500) NULL,
    created_at      DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_quote_result_part PRIMARY KEY (id)
);

-- =====================================================================
-- unit_alias（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE unit_alias (
    alias        NVARCHAR(32) NOT NULL,
    unit         NVARCHAR(16) NOT NULL,
    note         NVARCHAR(128) NULL,
    updated_at   DATETIME NULL DEFAULT (getdate()),
    created_at   DATETIME NOT NULL DEFAULT (getdate()),
    CONSTRAINT PK_unit_alias PRIMARY KEY (alias)
);

-- =====================================================================
-- vlm_model_config（原 schema.sql 未描述此表，由真实库结构补齐）
-- =====================================================================
CREATE TABLE vlm_model_config (
    id                INT IDENTITY(1,1) NOT NULL,
    name              NVARCHAR(100) NOT NULL,
    base_url          NVARCHAR(500) NOT NULL DEFAULT (''),
    model             NVARCHAR(200) NOT NULL DEFAULT (''),
    api_key           NVARCHAR(500) NOT NULL DEFAULT (''),
    api_key_env       NVARCHAR(100) NOT NULL DEFAULT (''),
    note              NVARCHAR(500) NOT NULL DEFAULT (''),
    is_default        BIT NOT NULL DEFAULT ((0)),
    created_at        DATETIME2 NOT NULL DEFAULT (sysdatetime()),
    updated_at        DATETIME2 NOT NULL DEFAULT (sysdatetime()),
    enable_thinking   BIT NOT NULL DEFAULT ((0)),
    CONSTRAINT PK_vlm_model_config PRIMARY KEY (id)
);

-- =====================================================================
-- operation_log（原 schema.sql 未声明，2026-11-08 按真实库结构补齐）
--   审计日志表：记录用户在界面的关键操作。此前只由 common/audit_log.py
--   的 ensure_table() 运行时建表，静态 DDL 漏了 → test_schema_ddl_truth
--   的「表集合/列一致」恒红。DDL 单一来源必须声明它。
-- =====================================================================
CREATE TABLE operation_log (
    id            BIGINT IDENTITY(1,1) NOT NULL,
    op_time       DATETIME NULL DEFAULT (getdate()),
    user_name     NVARCHAR(64) NULL,
    action        NVARCHAR(32) NOT NULL,
    target_type   NVARCHAR(32) NULL,
    target_key    NVARCHAR(256) NULL,
    description   NVARCHAR(512) NULL,
    success       BIT NULL DEFAULT ((1)),
    error_msg     NVARCHAR(512) NULL,
    ip            NVARCHAR(64) NULL,
    CONSTRAINT PK_operation_log PRIMARY KEY (id)
);


-- =====================================================================
-- bom_template（原 schema.sql 未声明，2026-11-23 按真实库结构补齐）
--   ERP BOM 模板的本地只读副本（模板代号/名称/审核状态/建立日期/审核人）。
--   口径来源：business_logic/biz_bom_template.py::BOM_TEMPLATE_TABLE_SQL 是建表
--   唯一来源（web_api 启动即 ensure_table），静态 DDL 漏声明会让
--   tests/test_schema_ddl_truth.py 的「表集合/列一致」恒红 → 这里必须跟着补。
--   列宽/类型与该模块逐一对齐，改那边要同步改这里。
-- =====================================================================
CREATE TABLE bom_template (
    fbomtempcode   NVARCHAR(64)  NOT NULL,
    fbomtempname   NVARCHAR(128)     NULL,
    fcflag         NVARCHAR(8)       NULL,
    fcdate         NVARCHAR(32)      NULL,
    fapprover      NVARCHAR(64)      NULL,
    source         NVARCHAR(32)      NULL,
    synced_at      DATETIME          NULL,
    updated_at     DATETIME          NULL,
    CONSTRAINT PK_bom_template PRIMARY KEY (fbomtempcode)
);
