# -*- coding: utf-8 -*-
"""biz_goods_sort —— 产品类别树形表 / ERP 类别库同步（2026-10-26）。

口径
----
    goods_sort.fsortcode   = ERP 类别代号（主键）
    goods_sort.fsortname   = 类别名称
    goods_sort.fpsortcode  = 上级类别代号（前端按它递归成树；空/根 = 顶级类别）
    goods_sort.fgoodstype  = ERP 货品类型（★ 2026-10-29 新增，用来把一棵树拆成
                             产品 / 材料 / 部件 三张表；数夫实测取值见
                             GOODS_TYPE_LABELS，接口不返回时留空，由上层按父级继承）

    · 类别数据只从 ERP「表单接口」拉取（config_app.json 的 erp_api_goods_sort，
      数夫 sfapi BaseFormInter/GetData，form=Formcommon / inter=COPM_GoodsAllSortMst），
      只读；
    · erp_api_goods_sort.base_url 为空时，回落 erp_api（同一台数夫服务，账号共享），
      仍取不到 → 报错提示「未配置 ERP 接口地址」；
    · 同步只 upsert：ERP 有、本地没有 → 新增；两边都有 → 更新；本地多出来的不删除；
    · 类别库没有 SQL 回落的旧通道（旧库本就没有这张表），因此必须走接口。

字段别名
--------
    ERP 返回字段实测为小写：fSortCode → fsortcode / fSortName → fsortname /
    fPSortCode → fpsortcode / fGoodsType → fgoodstype；别名表同时兼容大小写与中文键。

货品类型实测（2026-10-29 直连数夫 COPM_GoodsAllSortMst 抓的 146 条全量）
--------------------------------------------------------------------
    1=产品(Fg Sort)  2=材料(Rm Sort，106 条)  3=部件(Pt Sort)  4=设备(Machine Sort)
    5=工模具(ToolMld Sort)  6=刀具(Cut Sort)  A=部件分类库(PartLib Sort)
    D=外协/工艺分类(RWD01 样板线…RWD29，29 条，父级为空)  空=All Sort「全部」根节点
    → 界面上「产品类别 / 部件类别 / 材料类别」三个标签页按 1 / 3 / 2 切，
      其余（4/5/6/A/D/空）统一进「其他类别」，不藏数据。

★ 2026-11-06 用户口径补充：完整字典是
    0项目 1产品 2材料 3部件 4设备 5工模具 6刀具 7板件 8自定义 9门板自定义 10工序
  见 common/bom_type_dict.py（唯一事实源）。A/D 是 ERP 实测真实存在的遗留代号
  （D 有 29 行），**保留不删**，否则界面会显示裸代号；7/8/9/10 作为新增成员并进字典。
  注意：bom_tree.goods_type 自 2026-11-06 起也按 2=材料 / 3=部件 存储，
  与本表 1~3 已对齐；0项目 / 10工序 是 bom_tree 专用，类别库里不会出现。
"""

import datetime as dt
import time

from sqlalchemy import text

from common.bom_type_dict import ERP_SORT_TYPE_LABELS

GOODS_SORT_TABLE_SQL = """
CREATE TABLE goods_sort (
    fsortcode  NVARCHAR(64)  NOT NULL,
    fsortname  NVARCHAR(128) NOT NULL,
    fpsortcode NVARCHAR(64)      NULL,
    fgoodstype NVARCHAR(8)       NULL,
    source     NVARCHAR(32)      NULL,
    synced_at  DATETIME          NULL,
    updated_at DATETIME          NULL,
    CONSTRAINT PK_goods_sort PRIMARY KEY (fsortcode)
)"""

# 类别表 2026-10-26 就建好了，当时没有 fgoodstype 列 → ensure_table 里补 ALTER
GOODS_TYPE_COL_SQL = "ALTER TABLE goods_sort ADD fgoodstype NVARCHAR(8) NULL"

# 货品类型 → 中文名（只作展示，判不了的原样显示代号，绝不替用户猜类别）
# ★ 2026-11-06 唯一事实源 common/bom_type_dict.py：1-9 用户字典 + A/D 实测遗留项
GOODS_TYPE_LABELS = dict(ERP_SORT_TYPE_LABELS)
# 界面标签页固定顺序：拆出来的三类 + 兜底的一类
GOODS_TYPE_TABS = (("1", "产品类别"), ("3", "部件类别"), ("2", "材料类别"))
GOODS_TYPE_OTHER = ""          # 「其他类别」用空串当代号（4/5/6/A/D/空 都归它）

# 字段别名（ERP 列名 / 中文键 都可能返回）
_SORT_CODE_KEYS = ("fsortcode", "fsort_code", "sortcode", "sort_code",
                   "类别代号", "类别代码", "类别编码")
_SORT_NAME_KEYS = ("fsortname", "fsort_name", "sortname", "sort_name",
                   "类别名称", "类别名", "名称")
_SORT_PARENT_KEYS = ("fpsortcode", "fpsort_code", "psortcode", "psort_code",
                     "上级类别代号", "上级类别代码", "上级类别", "父级代号", "父级")
_SORT_TYPE_KEYS = ("fgoodstype", "fgoods_type", "goodstype", "goods_type",
                   "货品类型", "类别类型", "类型")

_READY = set()
_ENGINES = {}


# ---------------------------------------------------------------- 基础
def _s(v):
    if v is None:
        return ""
    return str(v).strip()


def _fit(v, n):
    return _s(v)[:n]


def _pick(d, keys):
    """按别名顺序取第一个有值的字段（d 的键已小写去空白）。"""
    for k in keys:
        if k in d and d[k] is not None and _s(d[k]) != "":
            return d[k]
    return None


def _norm_sort(d):
    """ERP 单行 → (本地行, 警告列表)。纯函数，不碰数据库。"""
    raw = {str(k).strip().lower(): v for k, v in (d or {}).items()}
    code = _fit(_pick(raw, _SORT_CODE_KEYS), 64)
    if not code:
        raise ValueError("缺 fsortcode（ERP 类别代号）")
    name = _fit(_pick(raw, _SORT_NAME_KEYS), 128)
    parent = _fit(_pick(raw, _SORT_PARENT_KEYS), 64)
    # 货品类型：字母值（A/D）要留大写，数字值统一成不带小数的字符串（接口可能回 2 / 2.0）
    gtype = _fit(_pick(raw, _SORT_TYPE_KEYS), 8).upper()
    if gtype.endswith(".0"):
        gtype = gtype[:-2]
    warns = []
    if not name:
        name = code
        warns.append("类别名称为空，暂用类别代号代替")
    return {
        "fsortcode": code,
        "fsortname": name,
        "fpsortcode": parent,
        "fgoodstype": gtype,
    }, warns


def _row_dict(r):
    d = dict(r or {})
    for k in ("synced_at", "updated_at"):
        v = d.get(k)
        if isinstance(v, (dt.datetime, dt.date)):
            d[k] = v.strftime("%Y-%m-%d %H:%M:%S")
    d["fsortcode"] = _s(d.get("fsortcode"))
    d["fsortname"] = _s(d.get("fsortname"))
    d["fpsortcode"] = _s(d.get("fpsortcode"))
    d["fgoodstype"] = _s(d.get("fgoodstype")).upper()
    return d


# ---------------------------------------------------------------- 连接 / 配置
def _local_url():
    """本地库连接串（★ 2026-10-30 收拢：common.master_crud.local_url）。"""
    from common import master_crud as _mc
    return _mc.local_url()


def _api_cfg():
    """sfapi 产品类别库接口配置（erp_api_goods_sort + 继承 erp_api 的 base_url/账号）。
    ★ 2026-10-30 收拢：common.master_crud.api_cfg("goods_sort", extra_inherit=("username",))。"""
    from common import master_crud as _mc
    return _mc.api_cfg("goods_sort", extra_inherit=("username",))


def _fetch_from_api(cfg):
    """从数夫 sfapi 取产品类别（★ 2026-10-30 收拢：common.master_crud.fetch_from_api）。"""
    from common import master_crud as _mc
    return _mc.fetch_from_api(cfg)


def _engine(url=None):
    """按连接串缓存 engine（★ 2026-10-30 收拢：common.master_crud.engine）。"""
    from common import master_crud as _mc
    return _mc.engine(url, _ENGINES, _local_url)


# ---------------------------------------------------------------- 建表
def _has_col(conn, col):
    return conn.execute(text(
        "SELECT 1 FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_NAME='goods_sort' AND COLUMN_NAME=:col"),
        {"col": col}).first() is not None


def ensure_table():
    """幂等建 goods_sort（并补齐后加的 fgoodstype 列）。失败抛异常，由 API 翻译成 500。
    ★ 2026-10-30 收拢：common.master_crud.ensure_table（老库补列走 alter_when_missing_col）。
      2026-10-29 起：goods_sort 老库只 CREATE 不 ALTER 会永远拿不到「货品类型」列，
      故对已存在的表补一次列。"""
    from common import master_crud as _mc
    return _mc.ensure_table(
        "goods_sort", GOODS_SORT_TABLE_SQL, engine_factory=_engine, ready=_READY,
        label="产品类别",
        alter_when_missing_col=("fgoodstype", GOODS_TYPE_COL_SQL))


# ---------------------------------------------------------------- 同步
def _existing(conn):
    """本地现有类别行 → {code: row}。
    ★ 2026-10-30 收拢：common.master_crud.existing。"""
    from common import master_crud as _mc
    return _mc.existing(conn, "goods_sort",
                        ("fsortcode", "fsortname", "fpsortcode", "fgoodstype", "source"),
                        "fsortcode")


def _insert(conn, row, source="erp"):
    conn.execute(text(
        "INSERT INTO goods_sort (fsortcode, fsortname, fpsortcode, fgoodstype, "
        "source, synced_at, updated_at) "
        "VALUES (:code, :name, :parent, :gtype, :src, GETDATE(), GETDATE())"),
        {"code": row["fsortcode"], "name": row["fsortname"],
         "parent": row["fpsortcode"] or None, "gtype": row["fgoodstype"] or None,
         "src": source})


def _update(conn, old, row, changes, source="erp"):
    params = {"code": old["fsortcode"], "src": source}
    sets = []
    if "fsortname" in changes:
        sets.append("fsortname=:name")
        params["name"] = row["fsortname"]
    if "fpsortcode" in changes:
        sets.append("fpsortcode=:parent")
        params["parent"] = row["fpsortcode"] or None
    if "fgoodstype" in changes:
        sets.append("fgoodstype=:gtype")
        params["gtype"] = row["fgoodstype"] or None
    sets += ["source=:src", "synced_at=GETDATE()", "updated_at=GETDATE()"]
    conn.execute(text("UPDATE goods_sort SET %s WHERE fsortcode=:code" % ", ".join(sets)), params)


def _empty_stats():
    """同步统计骨架（★ 2026-10-30 收拢：common.master_crud.empty_stats）。"""
    from common import master_crud as _mc
    return _mc.empty_stats()


# ★ 2026-11-06（用户「同步类别失效 + 那些数据得做成快照，不然太卡了」）：
#   旧口径「本地有数据默认跳过拉取」让同步按钮永远 0 条 —— 手工在 ERP 侧改的类别、
#   漏拉的行永远进不了本地 goods_sort，按钮等于失效。现改为**快照增量同步**：
#     · ERP 全量拉取结果缓存为进程内快照（_SNAPSHOT_TTL 秒内复用，不重复打 ERP，
#       实测全量 223 条只需 ~0.8s，快照只为连点/频繁同步时零等待）；
#     · 每次同步都拿快照与本地逐行比对 upsert（只写新增/有变化的行）；
#     · force=True（界面 Shift+点击）绕过快照强制重拉；
#     · 本程序写完 ERP（post_save / apply 流程）本就 force 回读，顺带刷新快照。
_SNAPSHOT_TTL = 300.0          # 快照有效期（秒）
_SNAPSHOT = {"at": 0.0, "rows": None}


def invalidate_sort_snapshot():
    """ERP 类别侧刚发生过写入/怀疑过期 → 快照作废，下次同步强制重拉。"""
    _SNAPSHOT["at"] = 0.0
    _SNAPSHOT["rows"] = None


def _snapshot_fetch(api, force=False):
    """ERP 类别全量拉取 + 进程内快照。返回 (rows, from_snapshot, age_seconds)。"""
    now = time.time()
    if ((not force) and _SNAPSHOT["rows"] is not None
            and (now - _SNAPSHOT["at"]) < _SNAPSHOT_TTL):
        return _SNAPSHOT["rows"], True, now - _SNAPSHOT["at"]
    rows, _res = _fetch_from_api(api)
    _SNAPSHOT["at"] = time.time()
    _SNAPSHOT["rows"] = rows or []
    return _SNAPSHOT["rows"], False, 0.0


def sync_goods_sort(dry_run=False, force=False):
    """从 ERP 拉取产品类别 → upsert 到 goods_sort（只读 ERP，不删除本地行）。

    数据源：erp_api_goods_sort（继承 erp_api 的 base_url / 账号）。
    类别库没有 SQL 回落的旧通道，base_url 取不到时直接报错提示。

    ★ 2026-11-06（用户「同步类别失效」）：默认**不再跳过** —— 每次点同步都真比对：
      ERP 有本地没有 → 新增；两边都有但名称/父级/货品类型变了 → 更新；本地多出的不删。
      速度靠进程内快照（_SNAPSHOT_TTL 内复用上次拉取结果）；force=True 绕过快照强制重拉。

    返回 {ok, mode, source, api, dry_run, snapshot?, stats, message, hint?, errors, warnings}。
    """
    ensure_table()
    api = _api_cfg()
    use_api = bool(_s(api.get("base_url")))
    base = {"mode": "erp_api" if use_api else "local",
            "source": ("ERP 接口 %s（%s / %s）" % (_s(api.get("base_url")),
                                                   _s(api.get("form_code")),
                                                   _s(api.get("inter_code")))
                       if use_api else "未配置 ERP 接口地址（无法同步产品类别）"),
            "sql": "",
            "api": ({"base_url": _s(api.get("base_url")),
                     "form_code": _s(api.get("form_code")),
                     "inter_code": _s(api.get("inter_code")),
                     "return_fields": _s(api.get("return_fields")),
                     "oth_where": _s(api.get("oth_where"))} if use_api else None),
            "dry_run": bool(dry_run)}

    if not use_api:
        hint = ("请检查 config_app.json 的 erp_api.base_url（产品类别接口默认继承它），"
                "以及本机能否访问该数夫服务地址；类别库只走接口、没有 SQL 回落通道")
        return {**base, "ok": False,
                "message": "未配置 ERP 接口地址（base_url 为空），无法同步产品类别",
                "hint": hint, "stats": _empty_stats(),
                "errors": [{"row": 0, "item": "", "message": "未配置 ERP 接口地址"}],
                "warnings": []}

    snap_warn = ""
    try:
        rows, from_snap, snap_age = _snapshot_fetch(api, force=force)
    except Exception as e:                                       # noqa: BLE001
        # ★ ERP 拉不动时降级用旧快照（同步总比直接报错强）；连快照都没有才报错
        if _SNAPSHOT.get("rows"):
            rows = _SNAPSHOT["rows"]
            from_snap = True
            snap_age = max(0.0, time.time() - _SNAPSHOT["at"])
            snap_warn = ("ERP 实时拉取失败（%s），已降级用 %d 秒前的快照"
                         % (str(e)[:120] or "未知异常", int(snap_age)))
        else:
            hint = ("请检查 config_app.json 的 erp_api（base_url / username / password / "
                    "form_code / inter_code），以及本机能否访问 %s"
                    % (_s(api.get("base_url")) or "ERP 接口"))
            msg = "读取 ERP 产品类别失败：%s" % (str(e)[:300] or "未知异常（ERP 接口未返回原因）")
            return {**base, "ok": False, "message": msg, "hint": hint,
                    "stats": _empty_stats(),
                    "errors": [{"row": 0, "item": "", "message": msg}], "warnings": []}

    if not rows:
        return {**base, "ok": True,
                "message": "拉取数据 0 条（源未返回任何产品类别）",
                "stats": _empty_stats(), "errors": [], "warnings": [],
                "error_count": 0, "warning_count": 0}

    cfg = _api_cfg()
    max_rows = int(cfg.get("max_rows") or 200000)
    truncated = bool(max_rows > 0 and len(rows) > max_rows)
    if truncated:
        rows = rows[:max_rows]

    src_rows, errors, warnings, seen = [], [], [], {}
    # ★ 2026-11-05：已合并掉的重复代号，ERP 里还在（数夫无删除 action）——
    #   同步时跳过，否则本地刚清掉的行会被下一次 force 同步原样拉回来。
    try:
        from business_logic.biz_goods_sort_merge import merge_map as _merge_map
        merge_skip = _merge_map()
    except Exception:                                            # noqa: BLE001
        merge_skip = {}
    for i, r in enumerate(rows):
        raw = {str(k).strip().lower(): v for k, v in dict(r).items()}
        try:
            row, warns = _norm_sort(raw)
            key = row["fsortcode"].lower()
            if key in merge_skip:
                warnings.append({"row": i + 2, "item": row["fsortcode"],
                                 "message": "已合并到 %s，跳过不同步" % merge_skip[key]})
                continue
            if key in seen:
                warnings.append({"row": i + 2, "item": row["fsortcode"],
                                 "message": "类别代号重复，已以后一条为准"})
                src_rows[seen[key]] = row
            else:
                seen[key] = len(src_rows)
                src_rows.append(row)
            for w in warns:
                warnings.append({"row": i + 2, "item": row["fsortcode"], "message": w})
        except Exception as e:                                   # noqa: BLE001
            errors.append({"row": i + 2, "item": "", "message": "%s: %s" % (type(e).__name__, e)})

    stats = _empty_stats()
    stats.update({"total": len(rows), "source_rows": len(rows), "failed": len(errors)})
    src_tag = "erp_api"

    try:
        with _engine().begin() as c:
            existing = _existing(c)
            for row in src_rows:
                key = row["fsortcode"].lower()
                old = existing.get(key)
                try:
                    if old is None:
                        stats["inserted"] += 1
                        if not dry_run:
                            _insert(c, row, src_tag)
                        existing[key] = row
                        continue
                    changes = []
                    if row["fsortname"] != _s(old.get("fsortname")):
                        changes.append("fsortname")
                    if (row["fpsortcode"] or "") != _s(old.get("fpsortcode")):
                        changes.append("fpsortcode")
                    if (row["fgoodstype"] or "") != _s(old.get("fgoodstype")).upper():
                        changes.append("fgoodstype")
                    if changes:
                        stats["updated"] += 1
                        if not dry_run:
                            _update(c, old, row, changes, src_tag)
                        existing[key] = {**old, **{k: row[k] for k in changes}}
                    else:
                        stats["unchanged"] += 1
                except Exception as e:                           # noqa: BLE001
                    stats["failed"] += 1
                    errors.append({"row": 0, "item": row["fsortcode"],
                                   "message": "%s: %s" % (type(e).__name__, e)})
            stats["skipped"] = stats["unchanged"]
    except Exception as e:                                       # noqa: BLE001
        stats["failed"] += 1
        errors.append({"row": 0, "item": "", "message": "写库失败：%s: %s" % (type(e).__name__, e)})

    if stats["inserted"] == 0 and stats["updated"] == 0 and stats["failed"] == 0:
        msg = "已拉取 %d 条，全部与本地一致（无新增/更新）" % stats["unchanged"]
    else:
        msg = ("预览：源 %d 条，新增 %d / 更新 %d / 不变 %d / 失败 %d"
               if dry_run else
               "源 %d 条：新增 %d / 更新 %d / 不变 %d / 失败 %d") % (
                   stats["source_rows"], stats["inserted"], stats["updated"],
                   stats["unchanged"], stats["failed"])
    if truncated:
        msg += "；已按 max_rows=%d 截断" % max_rows
    if from_snap:
        msg += "（快照 %d 秒前，Shift+点击强制重拉）" % int(snap_age)
    if snap_warn:
        warnings.insert(0, {"row": 0, "item": "", "message": snap_warn})
    # ★ 2026-12-02（用户实报「产品分类的强制拉取按钮，拉取不到产品的分类」）：
    #   分类行的成败不能用「新增 0 / 更新 0」判断 —— 拉到的源里有没有**产品类别**，
    #   只有按 fgoodstype 分桶才看得见（本机 ERP 源实测：产品 1 / 部件 3 / 材料 29 /
    #   外协 20 / 其他 5，产品下面只有根「产品」）。这里用已算好的 src_rows 顺手统计，
    #   前端只渲染，不再另查库。
    _by = {}
    for _r in src_rows:
        _k = _s(_r.get("fgoodstype")).upper()
        _by[_k] = _by.get(_k, 0) + 1
    by_type = [{"type": _k,
                "label": GOODS_TYPE_LABELS.get(_k) or "其他",
                "count": _v}
               for _k, _v in sorted(_by.items(), key=lambda kv: (-kv[1], kv[0]))]
    by_type_text = " · ".join("%s %d" % (x["label"], x["count"]) for x in by_type)
    return {**base, "ok": not errors, "message": msg, "snapshot": bool(from_snap),
            "truncated": truncated, "stats": stats, "by_type": by_type,
            "by_type_text": by_type_text,
            "errors": errors[:100], "warnings": warnings[:100],
            "error_count": len(errors), "warning_count": len(warnings)}


# ---------------------------------------------------------------- 查询 / 树形
def list_goods_sort(q="", limit=2000):
    """产品类别检索：按代号 / 名称模糊查（含上级代号），返回扁平行（前端可自递归成树）。"""
    ensure_table()
    limit = max(1, min(int(limit or 2000), 10000))
    conds = []
    params = {"lim": limit}
    q = _s(q)
    if q:
        esc = q.replace("[", "[[]").replace("%", "[%]").replace("_", "[_]")
        conds.append("((CAST(fsortcode AS NVARCHAR(MAX)) LIKE :q) "
                     "OR (CAST(fsortname AS NVARCHAR(MAX)) LIKE :q) "
                     "OR (CAST(fpsortcode AS NVARCHAR(MAX)) LIKE :q))")
        params["q"] = "%" + esc + "%"
    where_sql = (" WHERE " + " AND ".join(conds)) if conds else ""
    with _engine().connect() as c:
        rows = c.execute(text(
            "SELECT TOP (:lim) fsortcode, fsortname, fpsortcode, fgoodstype, source, "
            "synced_at, updated_at FROM goods_sort%s "
            "ORDER BY fsortcode" % where_sql), params).mappings().all()
    return {"ok": True, "rows": [_row_dict(r) for r in rows], "total": len(rows)}


def build_goods_sort_tree(rows):
    """扁平类别行 → 嵌套树（按 fpsortcode 递归）。

    · 根节点 = fpsortcode 为空，或 fpsortcode 在集合里找不到对应 fsortcode（孤儿归到根）。
    · 含环检测：若某节点的父链出现环（父指向后代），该子节点直接丢弃，避免无限递归。
    · 返回 [{fsortcode, fsortname, fpsortcode, fgoodstype, children:[...]}, ...]。
    """
    nodes = {}
    for r in (rows or []):
        code = _s(r.get("fsortcode"))
        if not code:
            continue
        if code in nodes:
            # 同代号多行：后一条覆盖名称/上级（与同步口径一致）
            nodes[code]["fsortname"] = _s(r.get("fsortname")) or nodes[code]["fsortname"]
            nodes[code]["fpsortcode"] = _s(r.get("fpsortcode"))
            nodes[code]["fgoodstype"] = _s(r.get("fgoodstype")).upper() or nodes[code]["fgoodstype"]
            continue
        nodes[code] = {
            "fsortcode": code,
            "fsortname": _s(r.get("fsortname")),
            "fpsortcode": _s(r.get("fpsortcode")),
            "fgoodstype": _s(r.get("fgoodstype")).upper(),
            "children": [],
        }
    roots = []
    for code, node in nodes.items():
        parent = node["fpsortcode"]
        if parent and parent in nodes and parent != code:
            nodes[parent]["children"].append(node)
        else:
            roots.append(node)

    def _prune(node, seen):
        out = []
        for ch in node["children"]:
            if ch["fsortcode"] in seen:        # 环：丢弃，避免无限递归
                continue
            out.append(_prune(ch, seen | {ch["fsortcode"]}))
        node["children"] = out
        return node

    for r in roots:
        _prune(r, {r["fsortcode"]})
    return roots


# ---------------------------------------------------------------- 按货品类型拆表
def annotate_goods_type(nodes, inherited=""):
    """就地给树上每个节点补 goods_type（有效货品类型）：自身为空时**继承最近的上级**。

    数夫只在「库根」和一部分明细行上打 fGoodsType，子层可能留空；不继承的话，材料库
    下没打类型的子类会在「材料类别」页里凭空消失。纯函数，不碰数据库。
    """
    for n in (nodes or []):
        own = _s(n.get("fgoodstype")).upper()
        eff = own or _s(inherited).upper()
        n["goods_type"] = eff
        n["goods_type_name"] = GOODS_TYPE_LABELS.get(eff, "")
        annotate_goods_type(n.get("children"), eff)
    return nodes


def filter_goods_tree(nodes, types):
    """按有效货品类型过滤出一棵子树（types=None 表示不过滤）。

    父节点不属于这一类时，**子节点顶上来当根**，不丢数据 —— 否则「某个没打类型的中间
    层下面挂着本类明细」这种结构会整支消失。
    """
    if types is None:
        return [dict(n, children=filter_goods_tree(n.get("children"), None))
                for n in (nodes or [])]
    keep = {_s(t).upper() for t in types}
    out = []
    for n in (nodes or []):
        kids = filter_goods_tree(n.get("children"), types)
        if _s(n.get("goods_type")).upper() in keep:
            out.append(dict(n, children=kids))
        else:
            out.extend(kids)
    return out


def goods_type_stats(nodes, depth=0, counts=None, names=None):
    """统计各货品类型的行数，并给每种类型挑一个「最浅的那级」名字当标签（1→产品…）。"""
    counts = {} if counts is None else counts
    names = {} if names is None else names
    for n in (nodes or []):
        t = _s(n.get("goods_type")).upper()
        counts[t] = counts.get(t, 0) + 1
        cur = names.get(t)
        if cur is None or (cur[0] > depth):
            names[t] = (depth, _s(n.get("fsortname")))
        goods_type_stats(n.get("children"), depth + 1, counts, names)
    return counts, {t: v[1] for t, v in names.items()}


def goods_sort_tabs(tree, counts):
    """标签页定义：产品类别 / 部件类别 / 材料类别 + 其他类别（兜住 4/5/6/A/D/空）。"""
    named = [t for t, _ in GOODS_TYPE_TABS]
    tabs = [{"key": t, "label": label, "types": [t],
             "count": int(counts.get(t) or 0),
             "name": GOODS_TYPE_LABELS.get(t, "")}
            for t, label in GOODS_TYPE_TABS]
    other = sorted(k for k in counts if k not in named)
    tabs.append({"key": "other", "label": "其他类别", "types": other,
                 "count": sum(int(counts.get(k) or 0) for k in other),
                 "name": "、".join(GOODS_TYPE_LABELS.get(k, k) for k in other if k)})
    return tabs


# ★ 2026-11-25 用户口径：「分类不能用最顶层的 Fg Sort / Pt Sort / Rm Sort，这三个都得
#   去掉，不能加载这三条数据在树形表格和解析过程中」。
#   这三点是 ERP 的**类型根**（挂 All Sort 下、再往下才是真实类别），不是可选分类：
#   以前解析兜底把它们写进行内 sort_code，界面「分类」显示 Pt Sort、推 ERP 又被判缺。
#   口径：树/下拉/解析一律不加载；子类直接升到一级（父级字段清空，不再留幽灵父级）。
TYPE_ROOT_CODES = ("Fg Sort", "Pt Sort", "Rm Sort")


def is_type_root(code):
    """这个类别代号是不是类型根（Fg/Pt/Rm Sort）？大小写不敏感。"""
    return str(code or "").strip().lower() in {c.lower() for c in TYPE_ROOT_CODES}


def strip_type_roots(rows):
    """剔除类型根行，并把它们直接下级升为一级（fpsortcode 清空）。

    返回 (过滤后的行, 剔除条数)。纯函数，不改入参。
    """
    drop = {c.lower() for c in TYPE_ROOT_CODES}
    dropped = 0
    out = []
    for r in (rows or []):
        code = _s(r.get("fsortcode")).lower()
        if code in drop:
            dropped += 1
            continue
        item = dict(r)
        if _s(item.get("fpsortcode")).lower() in drop:
            item["fpsortcode"] = ""
        out.append(item)
    return out, dropped


def goods_root_names(tree):
    """各货品类型的**根类别代号**（新建类别默认挂的上级）。

    ERP 数据里有一个「超级根」（fpsortcode 为空、自身没有货品类型，如 All Sort/全部），
    它的下一级才是 rightful 的类型根：Fg Sort(1产品) / Rm Sort(2材料) / Pt Sort(3部件) …
    前端原来硬编码 GS_ROOTS={'1':'Fg Sort','2':'Rm Sort','3':'Pt Sort'}，这里从数据推。
    """
    hits = []
    for n in (tree or []):
        if (not _s(n.get("goods_type")) and not _s(n.get("fpsortcode"))
                and (n.get("children") or [])):
            hits.extend(n["children"])
    names = {}
    for n in hits:
        t = _s(n.get("goods_type")).upper()
        if t and t not in names:
            names[t] = _s(n.get("fsortcode"))
    if not names:                                   # 没有超级根时：按「顶级且有下阶」回落
        for n in (tree or []):
            t = _s(n.get("goods_type")).upper()
            if t and (n.get("children") or []) and not _s(n.get("fpsortcode")):
                names.setdefault(t, _s(n.get("fsortcode")))
    return names


def flatten_goods_sort_tree(tree):
    """把后端已经搭好的类别树压成前序表格行（带层级/父级/根类别/路径）。

    2026-11-23 用户口径「数据没有显示上下级，后端代码直接搭建成上下级，
    支持按类别筛选，树形表展示」：
      · 层级与父级由后端算，前端不再按 fpsortcode 自己猜；
      · depth 从 0 开始，parent_name / root_code / root_name / path_codes
        一并下发，前端只负责缩进和折叠；
      · children 不下发（避免前端又递归一遍），只下发 has_children / child_count。
    """
    out = []

    def walk(nodes, depth, ancestors, root_code, root_name):
        for n in (nodes or []):
            kids = n.get("children") or []
            item = {k: v for k, v in n.items() if k != "children"}
            item.update({
                "depth": depth,
                "level": depth + 1,
                "parent_name": (ancestors[-1].get("fsortname") if ancestors else ""),
                "root_code": root_code or _s(n.get("fsortcode")),
                "root_name": root_name or _s(n.get("fsortname")),
                "has_children": bool(kids),
                "child_count": len(kids),
                "path_codes": [a.get("fsortcode") for a in ancestors] + [_s(n.get("fsortcode"))],
                "path_names": [a.get("fsortname") for a in ancestors] + [_s(n.get("fsortname"))],
            })
            out.append(item)
            walk(kids, depth + 1, ancestors + [n],
                 item["root_code"], item["root_name"])

    walk(tree or [], 0, [], "", "")
    return out


def tree_goods_sort(q="", limit=5000, types=None):
    """产品类别树（按上级代号递归）+ 按货品类型拆好的标签页。

    返回 {ok, tree, roots, total, rows, type_counts, type_names, tabs, trees, type_labels}。

    ★ 2026-11-13：切分改由**后端**做。原来 tree 返回全量树、前端另写一份
      gsFilterTree 复制本模块 filter_goods_tree 的逻辑（两处同口径，改一处就漂）。
      现在一次响应里把每个标签页的树都切好（trees[标签页key]），切页仍然不用再打接口，
      前端只渲染。`types` 参数给外部调用方按类型直接取一棵切好的树。
    """
    res = list_goods_sort(q=q, limit=limit)
    raw_rows = res.get("rows") or []
    # 类型根（Fg/Pt/Rm Sort）先算进 root_names（新建类别仍要挂在 ERP 的真实类型根下，
    # 只是不在界面出现），再从树/表格里剔除 —— 子类直接升一级。
    root_names = goods_root_names(annotate_goods_type(build_goods_sort_tree(raw_rows)))
    flat_rows, _dropped = strip_type_roots(raw_rows)
    full = annotate_goods_type(build_goods_sort_tree(flat_rows))
    counts, names = goods_type_stats(full)
    tabs = goods_sort_tabs(full, counts)
    trees = {t["key"]: filter_goods_tree(full, t["types"]) for t in tabs}
    tree = filter_goods_tree(full, types) if types else full
    flat = flatten_goods_sort_tree(tree)
    # 树节点只保留结构字段；把原始行的来源/同步时间补回 flat，树形表要显示这几列。
    raw_by_code = {_s(x.get("fsortcode")): x for x in flat_rows}
    for item in flat:
        src = raw_by_code.get(_s(item.get("fsortcode"))) or {}
        for k in ("source", "synced_at", "updated_at"):
            if k in src:
                item[k] = src.get(k)
    return {"ok": True, "tree": tree,
            "flat": flat, "flat_total": len(flat),
            "roots": len(tree), "total": len(flat_rows),
            "rows": flat_rows,  # 兼容旧调用：扁平行（已剔除 Fg/Pt/Rm Sort 类型根）
            "type_counts": counts, "type_names": names,
            # 货品类型代号 → 中文名（唯一真源 common/bom_type_dict.py）
            "type_labels": dict(GOODS_TYPE_LABELS),
            # 各类型的根类别代号（新建类别默认上级：1→Fg Sort / 2→Rm Sort / 3→Pt Sort；
            # 界面不展示这三条，仅供新建时拼上级）
            "root_names": root_names,
            "dropped_roots": _dropped,
            "tabs": tabs, "trees": trees}
