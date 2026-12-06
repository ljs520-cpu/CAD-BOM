# -*- coding: utf-8 -*-
"""2026-12-03 材料规则瘦身：基材行并入子表 + 去掉判定规则的字段。

用户口径：
  1) 派生材料里的「说明」是判定规则的东西 → 删（material_rules 不再有 description）；
  2) 分类应该是 ERP 分类、下拉选 → 旧自由文本（实木/板式板材/石材…）都不是 ERP
     材料类目，全部清空，由界面按 ERP 类目重选（不猜映射）；
  3) 「基材取材质派生」不是特殊机制，就是子表第一行 → 删 name_tpl，
     rows[0] = {"name": "{material}"}（留空同义）；
  4) 字段能省就省：最终只留 id/name/enabled/match/priority/generate/
     material_type/needs_leaf_only/rows。

幂等：可重复执行。落地前备份 config/bom_rules.json → bom_rules.backup_20261203b.json
"""
from __future__ import annotations

import json
import os
import shutil

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIVE = os.path.join(ROOT, "config", "bom_rules.json")
SEED = os.path.join(ROOT, "config", "bom_rules.default.json")
BACKUP = os.path.join(ROOT, "config", "bom_rules.backup_20261203b.json")
BASE = "{material}"


def _slim(rule, erp_material_names):
    rule.pop("name_tpl", None)
    rule.pop("description", None)
    if str(rule.get("material_type") or "").strip() not in erp_material_names:
        rule["material_type"] = ""
    rows = [r for r in (rule.get("rows") or []) if isinstance(r, dict)]
    rows = [{"name": str(r.get("name") or "").strip(),
             "spec": str(r.get("spec") or "").strip(),
             "unit": str(r.get("unit") or "").strip()} for r in rows]
    if not rows or str(rows[0].get("name") or "").strip() not in ("", BASE):
        rows.insert(0, {"name": BASE, "spec": "", "unit": ""})
    rule["rows"] = rows
    return rule


def _erp_material_names():
    """ERP 材料类目名（goods_type=2）——和 /api/type-match/categories 同一个数据源。"""
    from business_logic.biz_erp_autocode import sort_index
    return {str(r.get("fsortname") or "").strip()
            for r in (sort_index() or {}).get("rows") or []
            if str(r.get("fgoodstype") or "").strip() == "2"}


def main():
    try:
        erp_names = _erp_material_names()
    except Exception:                                             # noqa: BLE001
        erp_names = set()   # 拿不到分类就当作全清空（这本来只是个标签）
    if os.path.exists(LIVE) and not os.path.exists(BACKUP):
        shutil.copy2(LIVE, BACKUP)
    for path in (LIVE, SEED):
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        rules = data.get("material_rules") or []
        for rule in rules:
            _slim(rule, erp_names)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        print("%-28s material_rules=%d 已瘦身（ERP 类目 %d 个）"
              % (os.path.basename(path), len(rules), len(erp_names)))
    print("备份：", BACKUP if os.path.exists(BACKUP) else "（已存在，未覆盖）")


if __name__ == "__main__":
    main()
