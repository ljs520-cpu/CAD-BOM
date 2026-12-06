# -*- coding: utf-8 -*-
"""⚠ 已作废（2026-12-03）：不要执行本脚本。

2026-11-23 的口径是把「部件类型/材料/工序」三表合并成 craft_rules 唯一真源；
2026-12-03 用户口径改为「判定规则和派生材料规则分清楚」，材料那半已拆回独立表
material_rules（一条配方 → N 条材料行），判定那半留在 craft_rules（一条规则 →
N 道工序）。再用本脚本会把两表合回一张、并删掉 material_rules，材料派生直接失效。

现行迁移：scripts/migrate_material_rules_20261203.py
迁移前快照：config/bom_rules.backup_20261203.json（可回滚/对比）
"""

raise SystemExit(__doc__)
