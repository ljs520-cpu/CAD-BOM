# -*- coding: utf-8 -*-
"""本地制程名 vs ERP 制程基础资料（BOM009_FrmMRouting）对账。

用法：
    .venv\\Scripts\\python.exe -u scripts\\erp_mr_reconcile.py
    .venv\\Scripts\\python.exe -u scripts\\erp_mr_reconcile.py --out mr_reconcile.md

为什么需要它（2026-11-16 实测）：
  ERP fMRCode 只有一种权威来源 —— `business_logic.biz_erp_push._erp_mr_master()`
  返回的「制程名 → fMRCode」。本机实测该表 24 条，代号形如 Z01/Z02…；
  而本地 `routing_detail.process_category` 是另一套通用工艺名（开料/封边/孔位…），
  `mr_code` 是 BLN15/BLN18/…/xz001 —— **两套完全对不上**。

  按制程名硬推就会报「投料制程[BLNxx]无效」；按本地名硬映射又会错配
  （ERP 把开料拆成 板式备料/木工备料/实木备料/软体开料/五金备料 五个制程，
   取决于产品线，静态表推不出来）。所以这里只做**对账**，不做猜测，
  输出「本地制程名 → ERP 里有无同名 / 相似候选」清单，交给业务确认映射后
  再写进映射表。

退出码：0=全部对得上；2=存在对不上的（可 CI 用）。
"""
import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _local_rows():
    """本地 routing_detail 的制程名 / 制程码分布。"""
    from sqlalchemy import text

    from common.db_common import engine
    with engine().connect() as c:
        return c.execute(text(
            "SELECT process_category, mr_code, COUNT(*) AS n FROM routing_detail "
            "GROUP BY process_category, mr_code ORDER BY n DESC")).all()


def _fuzzy(local_name, erp_names):
    """相似候选：共享任意 2 字以上的子串（只做提示，不据此自动映射）。"""
    out = []
    for n in erp_names:
        common = {local_name[i:i + 2] for i in range(max(0, len(local_name) - 1))} & \
                 {n[i:i + 2] for i in range(max(0, len(n) - 1))}
        if common:
            out.append((n, sorted(common)))
    return out[:4]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", help="把对账表写成 markdown 文件")
    a = ap.parse_args()

    from business_logic import biz_erp_push as ep
    mr_map = ep._erp_mr_master()
    if not mr_map:
        print("ERP 不可达（_erp_mr_master 返回空），无法对账。")
        return 2

    erp_names = sorted(mr_map)
    erp_codes = set(mr_map.values())
    rows = _local_rows()

    lines = ["# 制程码对账（本地 routing_detail vs ERP BOM009_FrmMRouting）", "",
             "ERP 制程 %d 条：%s" % (len(erp_names), "、".join(
                 "%s=%s" % (n, mr_map[n]) for n in erp_names)), "",
             "| 本地制程名 | 本地 mr_code | 行数 | ERP 有无同名 | ERP 同码 | 相似候选 |",
             "|---|---|---|---|---|---|"]
    bad = 0
    for cat, mr, n in rows:
        name = str(cat or "").strip()
        code = str(mr or "").strip()
        has_name = name in mr_map
        same_code = code in erp_codes
        cand = _fuzzy(name, erp_names) if name else []
        if not has_name or not same_code:
            bad += 1
        lines.append("| %s | %s | %s | %s | %s | %s |" % (
            name or "（空）", code or "（空）", n,
            "✓" if has_name else "✗",
            "✓" if same_code else "✗",
            "；".join("%s(共性:%s)" % (c[0], "/".join(c[1])) for c in cand) or "—"))

    text = "\n".join(lines)
    print(text)
    print("\n对不上的制程行：%d / %d" % (bad, len(rows)))
    if a.out:
        p = a.out if os.path.isabs(a.out) else os.path.join(ROOT, a.out)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        print("已写入：%s" % p)
    return 0 if bad == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
