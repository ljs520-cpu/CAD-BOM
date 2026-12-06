"""判定规则（craft_rules）制程拆分迁移 —— 2026-12-03

口径（用户要求）：
  1. 一条判定规则 = 1 个「投料制程」 + N 个「加工制程」，每个加工制程下挂 n 道工序；
  2. BOM 结构只显示投料制程（加工制程归 BOR）；
  3. 材料判定（goods_type=2）全部改为部件（3）—— 材料只做投料制程，没有加工制程与工序。

做法：
  - process.routes / feed_route 是本轮唯一真源；standard_processes / times /
    route_categories 保留为派生字段（后端 _craft_input 每次写会重算，这里顺手写一致）。
  - routes 的制程名靠 backend.bom_process.proc_code_map() 的 process_category 归组，
    拿不到类别（工序没进工艺路线）就落规则原有 route_categories[0]，再兜底「机加工制程」，
    全程按工序出现顺序保序，不做猜测性改名。
  - 幂等：已有 routes 且已拆分过的规则只补缺，不覆盖人工改过的制程名。

用法： python scripts/split_craft_routes_20261203.py [--dry]
"""
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FILES = [ROOT / "config" / "bom_rules.json", ROOT / "config" / "bom_rules.default.json"]
DIRECTORS = 4  # 材料 2 → 部件 3


def _names(seq):
    out = []
    for x in seq or []:
        n = str((x.get("name") if isinstance(x, dict) else x) or "").strip()
        if n and n not in out:
            out.append(n)
    return out


def _groups(rule, cmap):
    """工序 → [{name: 制程, processes:[{name,times}]}]（保序、同名合并）"""
    proc = rule.get("process") or {}
    procs = _names(proc.get("standard_processes"))
    times = proc.get("times") or {}
    fallback = (_names(proc.get("route_categories")) or ["机加工制程"])[0]
    out, idx = [], {}
    for n in procs:
        cat = str((cmap.get(n) or {}).get("process_category") or "").strip() or fallback
        if cat not in idx:
            idx[cat] = len(out)
            out.append({"name": cat, "processes": []})
        try:
            t = int(float(times.get(n) or 1))
        except (TypeError, ValueError):
            t = 1
        out[idx[cat]]["processes"].append({"name": n, "times": t if 1 < t <= 99 else 1})
    return out


def main():
    dry = "--dry" in sys.argv
    from backend.bom_process import proc_code_map
    cmap = proc_code_map()

    stamp = datetime.now().strftime("%Y%m%d")
    stats = {"gt": 0, "routes": 0, "feed": 0}
    for path in FILES:
        if not path.exists():
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        rules = data.get("craft_rules") or []
        for r in rules:
            if str(r.get("goods_type")) in ("2", "2.0"):
                r["goods_type"] = 3
                stats["gt"] += 1
            proc = dict(r.get("process") or {})
            groups = proc.get("routes") if isinstance(proc.get("routes"), list) and proc.get("routes") else None
            if not groups:
                groups = _groups(r, cmap)
                proc["routes"] = groups
                stats["routes"] += 1
            feed = str(proc.get("feed_route") or "").strip()
            if not feed:
                feed = (_names(proc.get("route_categories")) or [""])[0]
                if not feed and groups:
                    feed = groups[0]["name"]
                proc["feed_route"] = feed
                stats["feed"] += 1
            # 派生字段与真源对齐（BOM 树读 route_categories、工艺读 standard_processes）
            proc["standard_processes"] = [p["name"] for g in proc["routes"] for p in g["processes"]]
            proc["times"] = {p["name"]: p["times"] for g in proc["routes"]
                             for p in g["processes"] if p["times"] > 1}
            proc["route_categories"] = [feed] if feed else []
            proc.setdefault("process_codes", {})
            r["process"] = proc
        if dry:
            print("[dry] %s craft=%d  %s" % (path.name, len(rules), stats))
            continue
        bak = path.with_name(path.stem + ".backup_" + stamp + "c.json")
        if not bak.exists():
            shutil.copy2(path, bak)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print("[ok] %s craft=%d  %s  backup=%s" % (path.name, len(rules), stats, bak.name))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
