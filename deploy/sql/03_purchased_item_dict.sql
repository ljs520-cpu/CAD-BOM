-- =============================================================================
-- 03_purchased_item_dict.sql
-- 外购件词典表（P0-2）—— 运营可维护，新厂家图纸不必改代码
--
-- 背景：backend/cad_hardware_rules.py 内置 60+ 类种子词典（_PURCHASED_SEED），
--       部署库存在本表时，首次调用 ensure_hardware_rows 会懒加载本表并覆盖/扩充种子。
--       表不存在或连不上库 → 静默降级为种子词典，不影响解析。
--
-- 用法：
--   1) 执行本脚本建表（幂等）；
--   2) 按需 INSERT/MERGE 客户专有词条（例：某厂把「气压杆」叫「撑杆」）；
--   3) 下次解析自动生效（无需重启；进程内首次调用时加载一次）。
--
-- 字段口径：
--   canon_name   规范名（BOM 显示的件名，同一物不同叫法收敛到这里）
--   synonym_csv  同义词，竖线分隔（图纸键/值里出现的写法，越多越不容易漏）
--   part_type    五金 / 电工 / 外购材料 / 玻璃石材 / 软体 / 胶漆 / 包材
--   category     下游「是否板件」判定用：五金（非板件）/ 辅材（非板件）
--   usage_unit   个 / 支 / 套 / 米 / m² / 扇 / 根 / 卷 / kg / L
--   qty_rule_id  数量推导规则：door_hinge / drawer_slide / front_handle /
--                door_stop / gas_strut / hang_code / shelf_pin / yitong_seat /
--                door_straightener / slider_roller / light_power（NULL=不推导）
--   enabled      0=停用（保留历史，不再参与识别）
-- =============================================================================

IF NOT EXISTS (SELECT 1 FROM sys.tables WHERE name = 'purchased_item_dict')
BEGIN
    CREATE TABLE dbo.purchased_item_dict (
        canon_name   NVARCHAR(32)  NOT NULL CONSTRAINT PK_purchased_item_dict PRIMARY KEY,
        synonym_csv  NVARCHAR(256) NOT NULL,
        part_type    NVARCHAR(16)  NOT NULL CONSTRAINT DF_pid_part_type DEFAULT N'五金',
        category     NVARCHAR(16)  NOT NULL CONSTRAINT DF_pid_category  DEFAULT N'五金',
        usage_unit   NVARCHAR(8)   NOT NULL CONSTRAINT DF_pid_unit      DEFAULT N'个',
        qty_rule_id  NVARCHAR(32)  NULL,
        enabled      BIT           NOT NULL CONSTRAINT DF_pid_enabled   DEFAULT 1,
        updated_at   DATETIME2     NOT NULL CONSTRAINT DF_pid_updated   DEFAULT SYSDATETIME()
    );
END
GO

-- ---------------------------------------------------------------------------
-- 运维示例：客户专有叫法（按需 MERGE，示例先注释掉，避免误入库）
-- ---------------------------------------------------------------------------
-- MERGE dbo.purchased_item_dict AS t
-- USING (VALUES
--     (N'气撑', N'气撑|气压杆|撑杆|支撑杆', N'五金', N'五金', N'支', N'gas_strut'),
--     (N'灯带', N'灯带|灯带信息|LED灯带|灯条', N'电工', N'五金', N'米', N'light_power')
-- ) AS s(canon_name, synonym_csv, part_type, category, usage_unit, qty_rule_id)
-- ON t.canon_name = s.canon_name
-- WHEN MATCHED THEN UPDATE SET
--     t.synonym_csv = s.synonym_csv, t.part_type = s.part_type,
--     t.category = s.category, t.usage_unit = s.usage_unit,
--     t.qty_rule_id = s.qty_rule_id, t.enabled = 1, t.updated_at = SYSDATETIME()
-- WHEN NOT MATCHED THEN INSERT
--     (canon_name, synonym_csv, part_type, category, usage_unit, qty_rule_id)
--     VALUES (s.canon_name, s.synonym_csv, s.part_type, s.category, s.usage_unit, s.qty_rule_id);
-- GO
