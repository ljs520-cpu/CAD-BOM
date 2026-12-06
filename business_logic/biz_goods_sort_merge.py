# -*- coding: utf-8 -*-
"""类别去重合并（2026-11-05）——「归类 / 清除 / 修改合并」一次性做完。

背景
----
全库一次性把 45 个类别写进 ERP 后，界面上还留着历史同名类别。用户口径：
「重复的你直接归类，清除数据，修改合并就行了」。

先甄别再动手（这是本模块最重要的判断）
--------------------------------------
「同名」不等于「重复」。实测 11 组同名里：
  · **真重复**：多层板 038 / 043 / 047 —— 都是 fgoodstype=2 材料、父级都是 Rm Sort，
    是 2026-11-04 按文件逐个分析时把同一个类别建了三遍。这组才清。
  · **跨树同名**：540xxx（父=540 外协通用 / 型 2）与 RWDxx（父空 / 型 D 外协工艺）、
    00101（父=001 板材类）与 RWD23、099 与 RWD06（RWD06 还有子级 RWD0601）……
    这些是客户有意在「标准材料树」和「外协/研发树」各放一个，删掉就断了外协分类。
    → 只做「归类」：判定/取号时按类型与父级优先级选一个主号，数据一行不删。

三件事
------
  归类  sort_index() 同名多候选 → 唯一主号（见 biz_erp_autocode.sort_index）
  清除  goods_sort 里真重复的行删掉，并写 goods_sort_merge 防止下次同步拉回来
  合并  cad_parse_parts.sort_code / goods_sort.fpsortcode 里指向废弃代号的，改指主号

数夫没有删除类别的 action（实测只有 SortData_Inter 写型新增），所以 ERP 端原行仍在；
本模块让**本系统**读到的类别树永远只有一个主号，界面、取号、算价都不会再撞重复。
"""
from __future__ import annotations

import datetime as dt

_TABLE = "goods_sort_merge"


def _s(v):
    return "" if v is None else str(v).strip()


def _eng():
    from business_logic import biz_goods_sort as g
    return g._engine()


def ensure_table():
    """幂等建映射表。DDL 基线在 schema.sql，这里给老库兜底。"""
    from sqlalchemy import text
    eng = _eng()
    with eng.begin() as c:
        c.execute(text(
            "IF OBJECT_ID('goods_sort_merge','U') IS NULL "
            "CREATE TABLE goods_sort_merge ("
            " old_code NVARCHAR(64) NOT NULL, "
            " canonical_code NVARCHAR(64) NOT NULL, "
            " sort_name NVARCHAR(128) NULL, "
            " reason NVARCHAR(256) NULL, "
            " created_at DATETIME NULL, "
            " CONSTRAINT PK_goods_sort_merge PRIMARY KEY (old_code))"))
    return True


def merge_map():
    """已合并映射：{废弃代号(小写): 主代号}。表不存在/连不上返回 {}（不抛）。"""
    try:
        from sqlalchemy import text
        with _eng().connect() as c:
            rows = c.execute(text(
                "SELECT old_code, canonical_code FROM goods_sort_merge")).mappings().all()
        return {_s(r["old_code"]).lower(): _s(r["canonical_code"])
                for r in rows if _s(r["old_code"]) and _s(r["canonical_code"])}
    except Exception:                                             # noqa: BLE001
        return {}


def true_duplicates():
    """真重复组：同类别名 + 同货品类型 + 同父级 → 才算重复。

    返回 [{"name","goods_type","parent","keep","drop":[...],"refs":{code:引用行数}}]。
    主号选择：BOM 里被引用最多的（改动最少）；并列时取代号字典序最小的。
    """
    from sqlalchemy import text
    with _eng().connect() as c:
        rows = c.execute(text(
            "SELECT fsortcode, fsortname, fpsortcode, fgoodstype FROM goods_sort")
        ).mappings().all()
        refs = {}
        try:
            for r in c.execute(text(
                    "SELECT sort_code, COUNT(*) n FROM cad_parse_parts "
                    "WHERE sort_code IS NOT NULL AND LTRIM(RTRIM(sort_code))<>'' "
                    "GROUP BY sort_code")).mappings().all():
                refs[_s(r["sort_code"])] = int(r["n"] or 0)
        except Exception:                                         # noqa: BLE001
            pass
    groups = {}
    for r in rows:
        cd, nm = _s(r["fsortcode"]), _s(r["fsortname"])
        if not cd or not nm:
            continue
        key = (nm.lower(), _s(r["fgoodstype"]).upper(), _s(r["fpsortcode"]))
        groups.setdefault(key, []).append(cd)
    out = []
    for (nm, gt, parent), codes in sorted(groups.items()):
        if len(codes) < 2:
            continue
        codes = sorted(set(codes), key=lambda x: (-refs.get(x, 0), x))
        out.append({"name": nm, "goods_type": gt, "parent": parent,
                    "keep": codes[0], "drop": codes[1:],
                    "refs": {c: refs.get(c, 0) for c in codes}})
    return out


def cross_tree_aliases():
    """同名但分属不同树/类型 → 只归类不删：返回 {名字: [主号, 其它号...]}。

    主号优先级（越靠前越像客户日常要用的那个）：
      ① 货品类型 2 材料 > 3 部件 > 1 产品 > 其它(D/A/4/5/6...)
      ② 父级是标准根（Rm Sort / Pt Sort / Fg Sort）或标准子父类（001 板材类）优先，
         外协通用段 540 与研发段 RWD 靠后
      ③ 代号字典序最小
    """
    from sqlalchemy import text
    with _eng().connect() as c:
        rows = c.execute(text(
            "SELECT fsortcode, fsortname, fpsortcode, fgoodstype FROM goods_sort")
        ).mappings().all()
    by_name = {}
    for r in rows:
        cd, nm = _s(r["fsortcode"]), _s(r["fsortname"])
        if cd and nm:
            by_name.setdefault(nm.lower(), []).append(
                (cd, _s(r["fgoodstype"]).upper(), _s(r["fpsortcode"])))
    rank_type = {"2": 0, "3": 1, "1": 2}

    def _rank(t):
        gt, parent = t[1], t[2]
        p = parent.lower()
        pr = 0 if p in ("rm sort", "pt sort", "fg sort", "all sort") \
            else (1 if p.isdigit() else (2 if p == "540" else (3 if not p else 1)))
        return (rank_type.get(gt, 5), pr, t[0])

    out = {}
    for nm, items in by_name.items():
        if len(items) < 2:
            continue
        ordered = [x[0] for x in sorted(items, key=_rank)]
        # 真重复（同类型同父级）不在这里报，那是 clear 的对象
        out[nm] = ordered
    return out


def plan():
    """只读预览：会清哪些、会改哪些引用。"""
    ensure_table()
    mm = merge_map()
    groups = [g for g in true_duplicates()
              if g["keep"].lower() not in mm and any(
                  d.lower() not in mm for d in g["drop"])]
    return {"ok": True, "groups": groups,
            "clear_codes": [d for g in groups for d in g["drop"]],
            "existing_merges": mm,
            "cross_tree": cross_tree_aliases(),
            "message": "真重复 %d 组，待清除 %d 个代号；同名跨树 %d 组只归类不删"
                       % (len(groups), sum(len(g["drop"]) for g in groups),
                          len(cross_tree_aliases()))}


def apply():
    """执行：备份 → 写映射 → 改引用 → 删重复行。单事务，失败整体回滚。

    备份写到 `_scratch/goods_sort_merge_backup_<时间戳>.sql`（可直接执行的回滚脚本）。
    """
    from sqlalchemy import text
    import os
    ensure_table()
    groups = plan()["groups"]
    if not groups:
        return {"ok": True, "cleared": [], "message": "没有真重复类别要清（已合并过）"}

    drops, pairs = [], []
    for g in groups:
        for d in g["drop"]:
            drops.append(d)
            pairs.append((d, g["keep"], g["name"]))

    eng = _eng()
    # ---- 备份（回滚脚本）----
    bak_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "_scratch")
    os.makedirs(bak_dir, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = os.path.join(bak_dir, "goods_sort_merge_backup_%s.sql" % stamp)
    with eng.connect() as c:
        snap = c.execute(text(
            "SELECT fsortcode,fsortname,fpsortcode,fgoodstype,source FROM goods_sort "
            "WHERE fsortcode IN (%s)" % ",".join("'%s'" % d.replace("'", "''") for d in drops))
        ).mappings().all()
        part_rows = c.execute(text(
            "SELECT pdf_name,seq,sort_code FROM cad_parse_parts "
            "WHERE sort_code IN (%s)" % ",".join("'%s'" % d.replace("'", "''") for d in drops))
        ).mappings().all()
        child_rows = c.execute(text(
            "SELECT fsortcode,fpsortcode FROM goods_sort "
            "WHERE fpsortcode IN (%s)" % ",".join("'%s'" % d.replace("'", "''") for d in drops))
        ).mappings().all()
    lines = ["-- 回滚：恢复被合并的类别行 / BOM 引用 / 子类别父级",
             "-- 生成时间 %s" % stamp, ""]
    for r in snap:
        lines.append("INSERT INTO goods_sort(fsortcode,fsortname,fpsortcode,fgoodstype,source) "
                     "VALUES(N'%s',N'%s',N'%s',N'%s',N'%s');"
                     % tuple(_s(r[k]).replace("'", "''") for k in
                             ("fsortcode", "fsortname", "fpsortcode", "fgoodstype", "source")))
    for r in child_rows:
        lines.append("UPDATE goods_sort SET fpsortcode=N'%s' WHERE fsortcode=N'%s';"
                     % (_s(r["fpsortcode"]).replace("'", "''"),
                        _s(r["fsortcode"]).replace("'", "''")))
    for r in part_rows:
        lines.append("UPDATE cad_parse_parts SET sort_code=N'%s' "
                     "WHERE pdf_name=N'%s' AND seq=%d;"
                     % (_s(r["sort_code"]).replace("'", "''"),
                        _s(r["pdf_name"]).replace("'", "''"), int(r["seq"])))
    lines.append("-- 清映射表：DELETE FROM goods_sort_merge;")
    with open(bak, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    stats = {"mapped": 0, "parts": 0, "children": 0, "deleted": 0}
    with eng.begin() as c:
        for old, keep, nm in pairs:
            c.execute(text(
                "IF NOT EXISTS (SELECT 1 FROM goods_sort_merge WHERE old_code=:o) "
                "INSERT INTO goods_sort_merge(old_code,canonical_code,sort_name,reason,created_at) "
                "VALUES(:o,:k,:n,:r,:t)"),
                {"o": old, "k": keep, "n": nm,
                 "r": "同名同类型同父级，合并到 %s" % keep, "t": dt.datetime.now()})
            stats["mapped"] += 1
            r = c.execute(text(
                "UPDATE cad_parse_parts SET sort_code=:k WHERE sort_code=:o"),
                {"k": keep, "o": old})
            stats["parts"] += int(r.rowcount or 0)
            r = c.execute(text(
                "UPDATE goods_sort SET fpsortcode=:k WHERE fpsortcode=:o"),
                {"k": keep, "o": old})
            stats["children"] += int(r.rowcount or 0)
            r = c.execute(text("DELETE FROM goods_sort WHERE fsortcode=:o"), {"o": old})
            stats["deleted"] += int(r.rowcount or 0)
    return {"ok": True, "cleared": drops, "pairs":
            [{"from": o, "to": k, "name": n} for o, k, n in pairs],
            "stats": stats, "backup": bak,
            "message": "已清除 %d 个重复代号，改 BOM 引用 %d 行 / 子类别父级 %d 行；"
                       "回滚脚本 %s" % (stats["deleted"], stats["parts"],
                                     stats["children"], os.path.basename(bak))}
