# -*- coding: utf-8 -*-
"""2026-12-03 一次性迁移：把 material 从 craft_rules 拆成独立 material_rules。

背景（用户口径「判定规则和派生材料规则分清楚」）：
    craft_rules 里一条规则同时挂着「工序」和「材料子对象」，界面就出现两页改同一条、
    match 各一套（profile 的材料不吃铝合金、工序吃）、material 只能塞子对象。
    现在一条规则只属于一个语义：
      craft_rules    —— 判定（这是什么件 / 走哪些工序 / ERP 类别 / BOM 模板）
      material_rules —— 派生（这条配方产几行料、每行叫什么规格什么单位）

迁移规则：
    · 有 material 子对象的 craft_rule → 生成一条扁平材料规则（match 取 material 范围自己的条件）
    · craft_rule 去掉 material 键与 material scope
    · 去掉 material 后没有任何 scope：
        - 还带 goods_type + category_code（如 purchased=020 外购件）→ 补 part_type，留在判定规则里
        - 否则是纯材料规则 → 从 craft_rules 移除（材料页继续维护）

可重复执行：已有非空 material_rules 时直接跳过；写盘前自动备份。

用法：.venv\\Scripts\\python.exe scripts\\migrate_material_rules_20261203.py
"""
import json
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from business_logic.bom_rules import _material_rule_from_craft  # noqa: E402

TARGETS = [
    os.path.join(ROOT, "config", "bom_rules.json"),
    os.path.join(ROOT, "config", "bom_rules.default.json"),
]


def split(data):
    """返回 (新 data, 迁移条数, 移除条数)。不修改入参。"""
    data = json.loads(json.dumps(data))
    if data.get("material_rules"):
        return data, 0, 0
    craft = data.get("craft_rules") or []
    mats, kept, dropped = [], [], 0
    for r in craft:
        if not isinstance(r, dict):
            kept.append(r)
            continue
        mat = r.get("material") if isinstance(r.get("material"), dict) else None
        if not mat:
            kept.append(r)
            continue
        mats.append(_material_rule_from_craft(r))
        r.pop("material", None)
        scopes = [s for s in (r.get("scopes") or []) if s != "material"]
        # 只有 material 一个范围的规则：能当分类规则就留下，否则整个搬到材料页
        if not scopes:
            if r.get("category_code") and r.get("goods_type"):
                scopes = ["part_type"]
            else:
                dropped += 1
                continue
        r["scopes"] = scopes
        for key in ("match_by_scope", "priority_by_scope"):
            if isinstance(r.get(key), dict):
                r[key] = {k: v for k, v in r[key].items() if k in scopes}
        kept.append(r)
    data["craft_rules"] = kept
    data["material_rules"] = mats
    return data, len(mats), dropped


def main():
    total = 0
    for path in TARGETS:
        if not os.path.exists(path):
            print("跳过（不存在）：%s" % path)
            continue
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        new, n, dropped = split(data)
        if not n:
            print("已迁移，跳过：%s" % os.path.basename(path))
            continue
        bak = path.replace(".json", ".backup_20261203.json")
        if not os.path.exists(bak):
            shutil.copy2(path, bak)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(new, f, ensure_ascii=False, indent=2)
        total += n
        print("%s：material_rules %d 条，craft_rules 移除 %d 条（剩 %d）"
              % (os.path.basename(path), n, dropped, len(new.get("craft_rules") or [])))
    print("完成，共迁移 %d 条" % total)


if __name__ == "__main__":
    main()
