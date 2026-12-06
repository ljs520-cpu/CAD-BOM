# -*- coding: utf-8 -*-
"""把 drawing_master 的 part_count / asm_count 按新口径回填一次（2026-11-19）。

背景：列名沿用旧名（免迁移），但语义已改 ——
  asm_count  = 部件数（自制，含部件图纸行）
  part_count = 外购材料数
旧记录里还是「总行数 / 子部件数」，不重算的话「基础数据 → 图纸」列表会和
BOM 树形表里的「部件 / 外购材料」打架。

用法：
    python -m scripts.backfill_drawing_counts            # 只看差异（dry-run，默认）
    python -m scripts.backfill_drawing_counts --apply    # 真写库
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from backend.dal import biz_parse_persist as P  # noqa: E402


def main(apply=False):
    """按「表口径」重算并（可选）回填 drawing_master 的两个计数列。

    ★ 2026-11-19（第二轮）：算法整体换成 DAL 的 db_counts_from_parts_table ——
      它从 cad_parse_parts（BOM 结构确认表格读写的表）现算，不再读 cad_parse_result 快照。
      旧版只认快照，于是「明细表里有行、但 cad_parse_result 里没有解析记录」的图纸
      （实测 WPDZ-2022-12.28整装图纸订单(1) / YD108B-V01双瑞哈密）永远修不到，
      库里还留着旧语义的数字（存 外购材料 125 / 真值 61）。
    """
    from sqlalchemy import text
    eng = P._engine()._erp_engine()
    with eng.connect() as c:
        rows = c.execute(text(
            "SELECT pdf_name, part_count, asm_count FROM drawing_master")).all()
    print("drawing_master 行数：%d（%s）" % (len(rows), "写库" if apply else "dry-run"))

    counts = P.db_counts_from_parts_table([r[0] for r in rows], eng=eng)
    plan, nosrc = [], 0
    for name, old_pc, old_ac in rows:
        got = counts.get(name)
        if not got:
            nosrc += 1
            print("  %-38s 明细表(cad_parse_parts)里没有行 → 无法重算，跳过" % str(name)[:38])
            continue
        new_ac, new_pc = got
        if (old_pc or 0) == new_pc and (old_ac or 0) == new_ac:
            continue
        plan.append((name, old_pc, new_pc, old_ac, new_ac))
        print("  %-38s 外购材料 %s→%s · 部件 %s→%s"
              % (str(name)[:38], old_pc, new_pc, old_ac, new_ac))

    if apply and plan:
        done = P.db_refresh_drawing_counts([p[0] for p in plan], eng=eng)
        print("已写入 %d 行" % len(done))
    print("需要更新 %d 行 · 无明细可算 %d 行%s"
          % (len(plan), nosrc, "" if apply else "（未写入，加 --apply 生效）"))
    return 0


if __name__ == "__main__":
    sys.exit(main("--apply" in sys.argv))
