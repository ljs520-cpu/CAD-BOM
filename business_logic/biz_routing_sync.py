# -*- coding: utf-8 -*-
"""biz_routing_sync —— 工艺路线明细 routing_detail / ERP 制程工序同步（2026-11-04）。

口径（用户 2026-11-04 明确）
---------------------------
    · 基础数据页「工艺路线·明细」新增两列：
        proc_code = ERP工序代号（数夫 fPrcCode）
        mr_code   = ERP制程代号（数夫 fMRCode）
      process_category 的列头由「工序类别」改为「制程名称」，值 = 数夫 fMRName。
    · 拉取接口：POST /sfapi/BaseFormInter/GetData
        form = BOM009_FrmMRouting / inter = Query
        return_fields = fPrcName,fPrcCode,fMRName,fMRCode,
                        fMachiningTime,fMachiningTimes,fMachiningUp
    · **工艺路线编号固定 product:***：ERP 的 fMRCode 是「制程」代号，不是本地
      routing_code，所以落库时 routing_code 一律写 'product:*'
      （通配路线，对所有产品生效，与 unit_conversion.material_key='*' 同一思路）。
    · 只 upsert，不删除本地行；本地 unit_price / std_hours 永不改动
      （算价口径不拿 ERP 加工参数覆盖，避免静默改价）。

ERP 返回的两类行（2026-11-04 实测，17 条）
----------------------------------------
    ① 制程定义行：fMRCode/fMRName 有值，fPrcCode/fPrcName 为空（如 BLN01/开料工段）。
       —— 只进「制程名称字典」，**不落 routing_detail**：它不是一道可计价的工序。
    ② 制程工序行：fMRCode/fMRName 与 fPrcCode/fPrcName 都有
       （如 xz001/包装制程 + BLN01/开料）。
       —— 按 **工序名逐字匹配**（routing_detail.proc_name）落库：
           命中  → 补 ERP 两代号 + 按 ERP 刷新制程名称；
           未命中 → 新增一行（单价 0 / 工时 NULL → 页面自动标红「待补」）。

默认保守规则
------------
    · proc_code / mr_code：本地为空才填；本地已有值默认不覆盖，
      要按 ERP 覆盖得传 force=True（界面按住 Shift 点）。
    · process_category（制程名称）：ERP 给了值就刷新 —— 这一列的语义自 2026-11-04
      起就是「ERP 制程名称」，不再是本地自定的工序类别（旧值没有算法消费者，只做展示）。
    · 新增行：unit_price=0 / std_hours=NULL / price_unit='piece' / currency='RMB'；
      **不写** fMachiningTime / fMachiningTimes / fMachiningUp —— 那是 ERP 加工参数，
      不是本地计价口径（本地价格由基础数据维护）。

返回结构（与 biz_unit.sync_units 对齐）
--------------------------------------
    {ok, mode, source, api, dry_run, stats, message, hint?, items, errors, warnings}
    接口失败不抛异常，返回 ok=False，便于前端直接展示原因。
"""

import os as _os
import sys as _sys

_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
for _p in (_ROOT, _os.path.join(_ROOT, "business_logic"), _os.path.join(_ROOT, "common")):
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

from sqlalchemy import text

# 工艺路线编号固定为通配产品路线（用户口径）
ROUTING_CODE = "product:*"

# 工序名同义词（cad_parse_parts.processes_json 里可能的别名）
_PROC_SYNONYM = {
    "下料": "开料", "切割": "激光切割", "注塑成型": "注塑", "裁板": "开料",
}

# ERP 字段 → 本地字段 的别名（键统一小写去空白后匹配，兼容大小写/中英文）
_ROUTING_ALIASES = {
    "proc_code": ("fprccode", "fprc_code", "proc_code", "prc_code",
                  "工序代号", "ERP工序代号"),
    "proc_name": ("fprcname", "fprc_name", "proc_name", "prc_name",
                  "工序名", "工序名称"),
    "mr_code":   ("fmrcode", "fmr_code", "mr_code", "制程代号", "ERP制程代号"),
    "mr_name":   ("fmrname", "fmr_name", "mr_name", "制程名称"),
    # ★ 2026-11-06 用户口径：制程表加两列（BOM009_FrmMRouting 原生返回，实测可用）
    #    fMoveType = 移转方式（1-流程移转 / 2-入库）；fStkCode = 仓库代号
    "move_type": ("fmovetype", "fmove_type", "movetype", "移转方式"),
    "unit_price": ("ftimeprice", "funitprice", "funit_price", "fprice",
                   "fmachiningprice", "加工单价", "單價", "单价"),
    "stk_code":  ("fstkcode", "fstk_code", "stkcode", "仓库代号", "仓库"),
}

# 本地列宽（routing_detail）：proc_name(32) / 两代号(64) / 制程名称(16)
_MAX_PROC_NAME = 32
_MAX_CODE = 64
_MAX_CAT = 16
_MAX_STK = 32          # ★ 2026-11-06：仓库代号 NVARCHAR(32)

_ENGINES = {}
_READY = set()


# ---------------------------------------------------------------- 基础
def _s(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    return str(v).strip()


def _fit(v, n):
    return _s(v)[:n]


def _int(v):
    """转整数（INT 列用，如移转方式）。空/非数 → None。"""
    if v is None or _s(v) == "":
        return None
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _pick(d, keys):
    """按别名顺序取第一个有值的字段（d 的键已小写去空白）。"""
    for k in keys:
        if k in d and d[k] is not None and _s(d[k]) != "":
            return d[k]
    return None


def _engine(url=None):
    """本地库 engine（与 biz_unit / biz_process 同一套）。"""
    from common import master_crud as _mc
    return _mc.engine(url=url or _mc.local_url(), cache=_ENGINES)


def _api_cfg():
    """sfapi 工艺路线明细接口配置（erp_api_routing + 继承 erp_api 的地址/账号）。"""
    from common import master_crud as _mc
    return _mc.api_cfg("routing")


def _api_cfg_process():
    """Return the canonical ERP process configuration for the PRCMST backfill."""
    from common import master_crud as _mc
    return _mc.api_cfg("process")


def _fetch_from_api(cfg):
    from common import master_crud as _mc
    return _mc.fetch_from_api(cfg)


def _ensure_columns():
    """老库自愈补列（proc_code / mr_code / move_type / stk_code）。失败只警告，不影响后续读表报错的原样反馈。"""
    try:
        from common.db_seed import ensure_routing_detail_erp_columns
        ensure_routing_detail_erp_columns(_engine())
    except Exception as e:                                       # noqa: BLE001
        print(f"[工艺路线同步][警告] 补列自检失败：{type(e).__name__}: {str(e)[:160]}")


def _move_meta_index(rows):
    """ERP 原始行 → {proc_code.upper(): (move_type, stk_code)}。

    ★★ 2026-11-06 为什么不能复用 `proc_rows`：
       BOM009_FrmMRouting 是「制程 × 工序」的**笛卡尔积**结构 —— 同一个工序名会挂在
       多个制程下，比如「封边」同时有 BLN1134(机加工制程) / BLN1108(成型) / BLN1127(封边)
       三个工序代号。而 `_norm_source()` 按工序名去重（落库语义要求），只保留最后一条，
       于是 BLN1134 / BLN1108 这类代号在 proc_rows 里根本不存在 → 它们的移转方式丢空。
       移转方式是「工序代号」级别的属性，与工序名无关，所以直接扫原始行建索引，
       覆盖率从 48/109 提到 56/109。
    """
    idx = {}
    for r in rows or []:
        raw = {str(k).strip().lower(): v for k, v in dict(r or {}).items()}
        code = _s(_pick(raw, _ROUTING_ALIASES["proc_code"])).upper()
        if not code:
            continue
        mt = _int(_pick(raw, _ROUTING_ALIASES["move_type"]))
        sc = _fit(_pick(raw, _ROUTING_ALIASES["stk_code"]), _MAX_STK)
        if mt is None and not sc:
            continue
        old = idx.get(code)
        # 同一代号多次出现时取「有值」的那条（先到先得，避免被空值覆盖）
        if old is None or (old[0] is None and mt is not None):
            idx[code] = (mt, sc or (old[1] if old else ""))
    return idx


def _empty_stats():
    return {"total": 0, "source_rows": 0, "mr_defs": 0, "inserted": 0,
            "updated": 0, "unchanged": 0, "conflicts": 0, "skipped": 0,
            "failed": 0}


# ---------------------------------------------------------------- 归一化
def _norm_source(rows):
    """ERP 原始行 → (制程名称字典, 工序行列表, 制程定义行数, errors, warnings)。

    纯函数，不碰数据库：
      · 第一遍扫所有行，建立 fMRCode → fMRName 字典（制程定义行 + 工序行都贡献）；
      · 第二遍只收「有工序名」的行；工序名重复时以后一条为准并给警告。
    """
    mr_names = {}
    mr_defs = 0
    errors, warnings = [], []

    normalized = []
    for i, r in enumerate(rows or []):
        raw = {str(k).strip().lower(): v for k, v in dict(r or {}).items()}
        item = {
            "row": i + 2,
            "proc_code": _fit(_pick(raw, _ROUTING_ALIASES["proc_code"]), _MAX_CODE),
            "proc_name": _fit(_pick(raw, _ROUTING_ALIASES["proc_name"]), _MAX_PROC_NAME),
            "mr_code": _fit(_pick(raw, _ROUTING_ALIASES["mr_code"]), _MAX_CODE),
            "mr_name": _fit(_pick(raw, _ROUTING_ALIASES["mr_name"]), _MAX_CAT),
        }
        # ★ 2026-11-06：移转方式 / 仓库代号（BOM009_FrmMRouting 直接返回这两个字段）。
        #   只在 ERP 真有值时才挂上去 —— 保持 item 的键集与原口径一致（没有就不加），
        #   避免老调用方/测试按固定键集比对时被多出来的空键打断。
        _mt = _int(_pick(raw, _ROUTING_ALIASES["move_type"]))
        _sc = _fit(_pick(raw, _ROUTING_ALIASES["stk_code"]), _MAX_STK)
        if _mt is not None:
            item["move_type"] = _mt
        if _sc:
            item["stk_code"] = _sc
        # ★ 2026-12-03（用户实报「同步工序和制程时没把加工单价拉下来」）：
        #   ERP 的 fTimePrice 就是加工单价，之前 return_fields 没请求、别也没别名 → 全丢。
        _up = _pick(raw, _ROUTING_ALIASES["unit_price"])
        try:
            if _up not in (None, "") and float(_up) > 0:
                item["unit_price"] = round(float(_up), 4)
        except (TypeError, ValueError):
            pass
        normalized.append(item)
        if item["mr_code"] and item["mr_name"]:
            old = mr_names.get(item["mr_code"])
            if old and old != item["mr_name"]:
                warnings.append({"row": item["row"], "item": item["mr_code"],
                                 "message": "制程代号 %s 对应多个名称（%s / %s），已以后者为准"
                                            % (item["mr_code"], old, item["mr_name"])})
            mr_names[item["mr_code"]] = item["mr_name"]

    proc_rows, seen = [], {}
    for item in normalized:
        name = item["proc_name"]
        if not name:
            if item["mr_code"]:
                mr_defs += 1
            elif item["proc_code"]:
                warnings.append({"row": item["row"], "item": item["proc_code"],
                                 "message": "只有工序代号、没有工序名，无法落库，已跳过"})
            else:
                warnings.append({"row": item["row"], "item": "",
                                 "message": "整行没有制程/工序字段，已跳过"})
            continue
        if not item["mr_name"] and item["mr_code"]:
            item["mr_name"] = mr_names.get(item["mr_code"], "")
        key = name.lower()
        if key in seen:
            pos = seen[key]
            old = proc_rows[pos]
            if (old["proc_code"], old["mr_code"]) != (item["proc_code"], item["mr_code"]):
                warnings.append({"row": item["row"], "item": name,
                                 "message": "工序名重复且 ERP 代号不同，已以后一条为准"})
            proc_rows[pos] = item
        else:
            seen[key] = len(proc_rows)
            proc_rows.append(item)
    return mr_names, proc_rows, mr_defs, errors, warnings


# ---------------------------------------------------------------- 本地读
def _existing(conn):
    """product:* 下的本地工序行 → {(工序名小写, 制程名称小写): [row, ...]}。

    ★ 2026-11-05 改键：从单一 proc_name → (proc_name, process_category) 二元组
       因为唯一约束已换成 (routing_code, proc_name, process_category) 三字段。
       同一工序名如果有不同制程名称（比如"折弯/成型" vs "折弯/组装"），
       应该是两条不同的工序，不能被同名字典误合并成一个 hit。
    """
    rows = conn.execute(text(
        "SELECT id, seq, proc_name, process_category, proc_code, mr_code, "
        "move_type, stk_code, "
        "unit_price, std_hours FROM routing_detail WHERE routing_code = :rc"),
        {"rc": ROUTING_CODE}).mappings().all()
    out = {}
    for r in rows:
        d = dict(r)
        k_name = _s(d.get("proc_name")).lower()
        k_cat = _s(d.get("process_category")).lower() or ""
        if k_name:
            out.setdefault((k_name, k_cat), []).append(d)
    return out


def _max_seq(conn):
    v = conn.execute(text(
        "SELECT MAX(seq) FROM routing_detail WHERE routing_code = :rc"),
        {"rc": ROUTING_CODE}).scalar()
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------- 同步
def sync_routing(dry_run=False, force=False):
    """从 ERP 拉制程/工序 → upsert 到 routing_detail（只读 ERP，不删本地行）。

    force=False（默认）：proc_code / mr_code 只补空，已有的不覆盖；
                         制程名称（process_category）按 ERP 刷新。
    force=True         ：已填的 ERP 代号也按 ERP 覆盖（界面按住 Shift 点）。

    返回 {ok, mode, source, api, dry_run, stats, message, hint?, items, errors, warnings}。
    """
    _ensure_columns()
    api = _api_cfg()
    use_api = bool(_s(api.get("base_url")))
    if not use_api:
        return {"ok": False, "mode": "none", "source": "未配置 sfapi 接口",
                "api": None, "dry_run": bool(dry_run), "stats": _empty_stats(),
                "items": [],
                "message": "没有可用的工艺路线数据源（未配置 erp_api.base_url）",
                "hint": "请检查 config_app.json 的 erp_api（base_url / username / password），"
                        "工艺路线接口段 erp_api_routing 会自动继承它的地址与账号",
                "errors": [], "warnings": [], "error_count": 0, "warning_count": 0}

    base = {"mode": "erp_api",
            "source": "ERP 接口 %s（%s / %s）" % (_s(api.get("base_url")),
                                                _s(api.get("form_code")),
                                                _s(api.get("inter_code"))),
            "api": {"base_url": _s(api.get("base_url")),
                    "path": _s(api.get("path")),
                    "form_code": _s(api.get("form_code")),
                    "inter_code": _s(api.get("inter_code")),
                    "return_fields": _s(api.get("return_fields")),
                    "oth_where": _s(api.get("oth_where"))},
            "dry_run": bool(dry_run)}

    try:
        rows, _res = _fetch_from_api(api)
    except Exception as e:                                       # noqa: BLE001
        msg = "读取 ERP 工艺路线失败：%s: %s" % (type(e).__name__, str(e)[:300])
        return {**base, "ok": False, "message": msg,
                "hint": "请检查 config_app.json 的 erp_api_routing（form_code / inter_code / "
                        "return_fields）以及本机能否访问 %s" % _s(api.get("base_url")),
                "stats": _empty_stats(), "items": [],
                "errors": [{"row": 0, "item": "", "message": msg}], "warnings": [],
                "error_count": 1, "warning_count": 0}

    if not rows:
        return {**base, "ok": True, "message": "拉取数据 0 条（接口未返回任何制程/工序）",
                "stats": _empty_stats(), "items": [], "errors": [], "warnings": [],
                "error_count": 0, "warning_count": 0}

    _mr_names, proc_rows, mr_defs, errors, warnings = _norm_source(rows)
    stats = _empty_stats()
    stats.update({"total": len(rows), "source_rows": len(proc_rows),
                  "mr_defs": mr_defs, "failed": len(errors),
                  "skipped": max(0, len(rows) - len(proc_rows))})

    items = []
    unmatched_local_names = []  # ★ 2026-11-05：本地有但 ERP 没有的工序名清单
    _touched_ids = set()        # ★ 2026-11-06：主循环写过的行 id，Step 2b 用它去重防重复计数
    try:
        with _engine().begin() as c:
            existing = _existing(c)
            max_seq = _max_seq(c)
            erp_proc_names = set(pr["proc_name"].lower() for pr in proc_rows)
            # ★ existing 新 key 是 (name, cat) 二元组 → 提取 name 部分用于 diff
            local_all_names = {k[0] for k in existing.keys()}
            # ★ 匹配：ERP 工序 → 本地行，先按 (proc_name, process_category) 二元组精确命中
            #   （和唯一约束 uk_route_proc 完全对齐），再退化到「只看工序名」。
            # ★★ 2026-11-06 为什么要退化：本地老行的 process_category 是 2026-11-04 才由
            #   ERP 回填的列，大量是 NULL/空串；而 ERP 给的是「封边工段」这类制程名 →
            #   二元组 ("封边","") / ("封边","封边") vs ("封边","封边工段") 永远不相等 →
            #   每同步一次就**多插一行重复**（生产上就是工序行越同步越多）。
            #   退化匹配带上同名的全部行（老语义），但 **只有第一行** 允许刷新 process_category：
            #   SQL Server 的唯一索引把 NULL 视作互不相等，多行同为空制程可以共存，
            #   一旦同时改成同一个制程名就会撞 uk_route_proc（2627）→ 所以其余行只补代号。
            for pr in proc_rows:
                name = pr["proc_name"]
                cat = pr["mr_name"] or ""
                hits = existing.get((name.lower(), cat.lower() or "")) or []
                loose = False
                if not hits:
                    hits = [r for k, rs2 in existing.items() if k[0] == name.lower()
                            for r in rs2]
                    if hits:
                        loose = True
                        # 制程为空的排前面：优先让「待回填」的行吃到 process_category
                        hits.sort(key=lambda r: 1 if _s(r.get("process_category")) else 0)
                if not hits:
                    max_seq += 1
                    stats["inserted"] += 1
                    items.append({"proc_name": name, "seq": max_seq, "action": "insert",
                                  "proc_code": pr["proc_code"], "mr_code": pr["mr_code"],
                                  "mr_name": pr["mr_name"]})
                    if not dry_run:
                        c.execute(text(
                            "INSERT INTO routing_detail "
                            "(routing_code, seq, proc_name, unit_price, std_hours, price_unit, "
                            " currency, process_category, proc_code, mr_code, "
                            " move_type, stk_code, updated_at) "
                            "VALUES (:rc, :seq, :name, :up, NULL, 'piece', 'RMB', "
                            " :cat, :pc, :mc, :mt, :sc, GETDATE())"),
                            {"rc": ROUTING_CODE, "seq": max_seq, "name": name,
                             "cat": pr["mr_name"] or None,
                             "pc": pr["proc_code"] or None,
                             "mc": pr["mr_code"] or None,
                             "mt": pr.get("move_type"),
                             "sc": pr.get("stk_code") or None,
                             "up": float(pr.get("unit_price") or 0)})
                    continue

                for _hi, old in enumerate(hits):
                    # ★ 2026-12-03：ERP 有价就同步单价（无价保留本地人工价，不清零）
                    if not dry_run and pr.get("unit_price"):
                        c.execute(text("UPDATE routing_detail SET unit_price=:up, "
                                      "updated_at=GETDATE() WHERE id=:id"),
                                  {"up": float(pr["unit_price"]), "id": old.get("id")})
                        stats["price_updated"] = int(stats.get("price_updated") or 0) + 1
                    changes = {}
                    for col in ("proc_code", "mr_code"):
                        new = pr[col]
                        if not new:
                            continue
                        cur = _s(old.get(col))
                        if cur == new:
                            continue
                        if cur and not force:
                            stats["conflicts"] += 1
                            warnings.append({
                                "row": pr["row"], "item": name,
                                "message": "本地已有 %s=%s，未覆盖（按住 Shift 点按钮才按 ERP 覆盖）"
                                           % (col, cur)})
                            continue
                        changes[col] = new
                    # ★ 2026-11-06：移转方式 / 仓库代号 —— ERP 有值才写，本地已填也按 ERP 刷新
                    #   （这两个字段是 ERP 主数据，不是本地计价参数，与 unit_price 不同）
                    for col in ("move_type", "stk_code"):
                        new = pr.get(col)
                        if new is None or not _s(new):
                            continue
                        if _s(old.get(col)) == _s(new):
                            continue
                        changes[col] = new
                    # 制程名称：语义已改为 ERP 字段 → 有值就刷新（旧工序类别没有算法消费者）
                    # ★ 退化匹配命中多行时只有第一行写制程名（见上方注释：否则撞唯一索引）
                    if (pr["mr_name"] and (not loose or _hi == 0)
                            and _s(old.get("process_category")) != pr["mr_name"]):
                        changes["process_category"] = pr["mr_name"]
                    if not changes:
                        stats["unchanged"] += 1
                        continue
                    stats["updated"] += 1
                    items.append({"proc_name": name, "seq": old.get("seq"), "action": "update",
                                  "changes": sorted(changes.keys()),
                                  "proc_code": pr["proc_code"], "mr_code": pr["mr_code"],
                                  "mr_name": pr["mr_name"]})
                    if not dry_run:
                        sets = ", ".join("%s=:%s" % (k, k) for k in changes)
                        params = dict(changes)
                        params["id"] = old.get("id")
                        _touched_ids.add(old.get("id"))
                        c.execute(text(
                            "UPDATE routing_detail SET %s, updated_at=GETDATE() WHERE id=:id"
                            % sets), params)

            # ★★★ 2026-11-05 Step 2：制程字典兜底，全 routing_code 范围补 mr_code ★★★
            #   ERP 接口返回的 49 条制程定义（BLN01~BLN49 + xz001 + ...）只有制程代号+名称，
            #   没有工序行 → 用这个字典给本地所有有 process_category 的行补 mr_code
            #   （不受 routing_code 限制，product:* 和 drawing:* 都覆盖）
            if _mr_names:
                # 建制程字典索引: mr_name_lower → [mr_code, ...]（多代号同名时取最后一个=最新）
                cat_idx = {}
                for _code, _name in _mr_names.items():
                    if _name:
                        cat_idx.setdefault(_name.lower(), []).append(_code)
                # 扫全表所有 routing_code
                all_local = c.execute(text(
                    "SELECT id, proc_name, ISNULL(process_category,'') as cat, "
                    "proc_code, mr_code FROM routing_detail"
                )).mappings().all()
                for _row in all_local:
                    _cat = _s(_row.get("cat")).lower()
                    _mrc = _s(_row.get("mr_code"))
                    if _mrc or not _cat or _cat not in cat_idx:
                        continue
                    _new_mr = cat_idx[_cat][-1]  # 多个代号取最后一个（ERP 最新）
                    stats["updated"] += 1
                    items.append({"proc_name": _row["proc_name"], "seq": None,
                                  "action": "update(制程字典补mr_code)",
                                  "changes": ["mr_code"],
                                  "mr_code": _new_mr, "mr_name": _cat})
                    if not dry_run:
                        c.execute(text(
                            "UPDATE routing_detail SET mr_code=:mc, updated_at=GETDATE() WHERE id=:id"),
                            {"mc": _new_mr, "id": _row["id"]})

            # ★★★ 2026-11-06 Step 2b：全 routing_code 回填 move_type / stk_code ★★★
            #   为什么不能在主循环里做：主循环只处理 **ERP 有工序名** 的 proc_rows，
            #   而用户截图里看到的是 drawing:001-1 (1) 这类**图纸路线**的行 —— 共 47 行，
            #   它们不在主循环范围内，若只改主循环，页面上依旧两列全空。
            #   这两列是 ERP 制程主数据（与本地计价无关），按工序代号全表对齐是安全的：
            #   有 proc_code 的行 → 查字典；字典里有值才写。
            #   ★ 索引用 `_move_meta_index(rows)` 而非 proc_rows（见该函数注释：BOM009 是
            #     制程×工序的笛卡尔积，proc_rows 按工序名去重会丢掉大半代号）。
            #   ★ 用 `_touched_ids` 排除主循环已写过的行：而不是靠
            #     `routing_code <> :rc` 排除整个 product:* —— 因为 product:* 里也可能有
            #     主循环管不到的行（例：包装 BLN01 在 BOM009 里 fprcname 为空 → 不进
            #     proc_rows → 主循环压根不碰它，按 routing_code 排除就永久漏空）。
            try:
                _mv_idx = _move_meta_index(rows)
                if _mv_idx:
                    # ★ 2026-11-06：手工新增的工序行（proc_code 空、proc_name 有值）也按工序名回填。
                    #   用户在基础数据页手工加了"冲孔"等行，routing_code 不是 product:*，
                    #   主循环扫不到；这里按工序名反查 ERP，把 proc_code/mr_code/move_type/stk_code 一起补上。
                    _name_idx = {}
                    for _raw in rows or []:
                        _rl = {str(k).strip().lower(): v for k, v in dict(_raw or {}).items()}
                        _nm = _s(_rl.get("fprcname") or _rl.get("fprc_nm")).strip()
                        _pc = _s(_rl.get("fprccode") or _rl.get("fprc_code")).strip()
                        if not _nm or not _pc:
                            continue
                        _mt = _int(_pick(_rl, _ROUTING_ALIASES["move_type"]))
                        _sc = _fit(_pick(_rl, _ROUTING_ALIASES["stk_code"]), _MAX_STK)
                        _mrc = _s(_rl.get("fmrcode") or _rl.get("fmr_code")).strip()
                        _mrn = _s(_rl.get("fmrname") or _rl.get("fmr_name")).strip()
                        if _nm not in _name_idx:
                            _name_idx[_nm.upper()] = (_pc, _mrc, _mrn, _mt, _sc)

                    _mv_rows = c.execute(text(
                        "SELECT id, proc_code, proc_name, mr_code, move_type, stk_code FROM routing_detail "
                        "WHERE proc_code IS NOT NULL AND LTRIM(RTRIM(proc_code)) <> ''"
                    )).mappings().all()
                    _mv_n = 0
                    for _r2 in _mv_rows:
                        if _r2["id"] in _touched_ids:      # 主循环已写过，跳过防重复计数
                            continue
                        _hit2 = _mv_idx.get(_s(_r2.get("proc_code")).upper())
                        if not _hit2:
                            continue
                        _mt2, _sc2 = _hit2
                        _sets2, _p2 = [], {}
                        if _mt2 is not None and _s(_r2.get("move_type")) != _s(_mt2):
                            _sets2.append("move_type=:mt"); _p2["mt"] = _mt2
                        if _sc2 and _s(_r2.get("stk_code")) != _sc2:
                            _sets2.append("stk_code=:sc"); _p2["sc"] = _sc2
                        if not _sets2:
                            continue
                        _p2["id"] = _r2["id"]
                        if not dry_run:
                            c.execute(text(
                                "UPDATE routing_detail SET %s, updated_at=GETDATE() "
                                "WHERE id=:id" % ", ".join(_sets2)), _p2)
                        _mv_n += 1

                    # ★ proc_code 为空但 proc_name 有值的行 → 按工序名回填全套
                    _empty_rows = c.execute(text(
                        "SELECT id, proc_name, proc_code, mr_code, mr_name, move_type, stk_code "
                        "FROM routing_detail "
                        "WHERE (proc_code IS NULL OR LTRIM(RTRIM(proc_code)) = '') "
                        "  AND proc_name IS NOT NULL AND LTRIM(RTRIM(proc_name)) <> ''"
                    )).mappings().all()
                    for _r3 in _empty_rows:
                        if _r3["id"] in _touched_ids:
                            continue
                        _hit3 = _name_idx.get(_s(_r3.get("proc_name")).upper())
                        if not _hit3:
                            continue
                        _pc3, _mrc3, _mrn3, _mt3, _sc3 = _hit3
                        _sets3, _p3 = [], {}
                        if _pc3 and not _s(_r3.get("proc_code")):
                            _sets3.append("proc_code=:pc"); _p3["pc"] = _pc3
                        if _mrc3 and not _s(_r3.get("mr_code")):
                            _sets3.append("mr_code=:mc"); _p3["mc"] = _mrc3
                        if _mrn3 and not _s(_r3.get("mr_name")):
                            _sets3.append("mr_name=:mn"); _p3["mn"] = _mrn3
                        if _mt3 is not None and _s(_r3.get("move_type")) != _s(_mt3):
                            _sets3.append("move_type=:mt"); _p3["mt"] = _mt3
                        if _sc3 and _s(_r3.get("stk_code")) != _sc3:
                            _sets3.append("stk_code=:sc"); _p3["sc"] = _sc3
                        if not _sets3:
                            continue
                        _p3["id"] = _r3["id"]
                        if not dry_run:
                            c.execute(text(
                                "UPDATE routing_detail SET %s, updated_at=GETDATE() "
                                "WHERE id=:id" % ", ".join(_sets3)), _p3)
                        _mv_n += 1
                    if _mv_n:
                        stats["updated"] += _mv_n
            except Exception as _e2:                             # noqa: BLE001
                warnings.append({"row": 0, "item": "",
                                 "message": "回填移转方式/仓库代号失败：%s: %s"
                                            % (type(_e2).__name__, str(_e2)[:160])})

            # ★★★ 2026-11-05 Step 3：拉 ERP 工序主数据 PRCMST → 回填 routing_detail.proc_code ★★★
            #   ERP routing 接口 fprcname 全是 None（只有 fprccode），工序主数据接口 Formcommon/PRCMST
            #   才返回完整的 {工序代号 + 工序名} 字典 → 按工序名匹配回填 proc_code
            try:
                _pcfg = _api_cfg_process()
                _proc_rows, _ = _fetch_from_api(_pcfg)
                _proc_dict = {}  # {name_lower: code}
                for _r in _proc_rows or []:
                    _pc = str(_r.get("fprccode") or "").strip()
                    _pn = str(_r.get("fprcname") or "").strip()
                    if _pc and _pn:
                        _proc_dict.setdefault(_pn.lower(), []).append(_pc)
                if _proc_dict:
                    _all_rd = c.execute(text(
                        "SELECT id, proc_name, proc_code FROM routing_detail")).mappings().all()
                    for _rd in _all_rd:
                        _pname = (_rd["proc_name"] or "").strip()
                        if not _pname or _rd["proc_code"]:
                            continue
                        _key = _pname.lower()
                        _codes = _proc_dict.get(_key)
                        if not _codes and "/" in _pname:
                            for _part in _pname.split("/"):
                                _codes = _proc_dict.get(_part.strip().lower())
                                if _codes: break
                        if _codes:
                            stats["updated"] += 1
                            items.append({"proc_name": _pname, "action": "update(PRCMST补proc_code)",
                                          "changes": ["proc_code"], "proc_code": _codes[-1]})
                            if not dry_run:
                                c.execute(text(
                                    "UPDATE routing_detail SET proc_code=:pc, updated_at=GETDATE() WHERE id=:id"),
                                    {"pc": _codes[-1], "id": _rd["id"]})
            except Exception as _e:                                       # noqa: BLE001
                errors.append({"row": 0, "item": "",
                               "message": "Step3 PRCMST 工序主数据拉取失败：%s: %s" % (type(_e).__name__, _e)})

            # ★★★ 2026-11-05 Step 4：cad_parse_parts.proc_code 回填 ★★★
            #   cad_parse_parts.processes_json = ["开料", "折弯", ...] 数组
            #   → 取第一个工序名匹配 routing_detail.proc_code → 回填
            #   (前提：Step1-3 已把 routing_detail.proc_code 全覆盖)
            try:
                # 先确保 cad_parse_parts 有 proc_code 列
                _has_col = c.execute(text(
                    "SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_NAME='cad_parse_parts' AND COLUMN_NAME='proc_code'"
                )).scalar()
                if not _has_col and not dry_run:
                    c.execute(text("ALTER TABLE cad_parse_parts ADD proc_code NVARCHAR(64) NULL"))
                if _has_col or dry_run:
                    # 建制程字典
                    _rdict = {}
                    for _rn, _rc in c.execute(text(
                        "SELECT proc_name, proc_code FROM routing_detail "
                        "WHERE proc_code IS NOT NULL AND LTRIM(RTRIM(proc_code))!=''")).fetchall():
                        if _rn and _rc:
                            _rdict[str(_rn).strip().lower()] = _rc
                    if _rdict:
                        try:
                            import json as _json
                        except ImportError:                                     # noqa: F401
                            _json = None
                        if _json is not None:
                            _bom_rows = c.execute(text(
                                "SELECT pdf_name, seq, processes_json, proc_code "
                                "FROM cad_parse_parts WHERE proc_code IS NULL OR LTRIM(RTRIM(proc_code))='' "
                            )).mappings().all()
                            for _bom in _bom_rows:
                                _pj = _bom["processes_json"]
                                if not _pj: continue
                                try:
                                    _procs = _json.loads(_pj) if isinstance(_pj, str) else _pj
                                except Exception:                                 # noqa: BLE001
                                    continue
                                if not isinstance(_procs, list) or not _procs:
                                    continue
                                _first = str(_procs[0]).strip().lower()
                                # 同义词兜底
                                _mapped = _PROC_SYNONYM.get(_first, _first)
                                _code = _rdict.get(_mapped) or _rdict.get(_first)
                                if _code and not dry_run:
                                    c.execute(text(
                                        "UPDATE cad_parse_parts SET proc_code=:pc "
                                        "WHERE pdf_name=:pdf AND seq=:seq"),
                                        {"pc": _code, "pdf": _bom["pdf_name"], "seq": _bom["seq"]})
                                    stats["updated"] += 1
                                    items.append({"proc_name": _bom["processes_json"][:30],
                                                  "action": "update(BOM补proc_code)",
                                                  "changes": ["proc_code"], "proc_code": _code})
            except Exception as _e:                                       # noqa: BLE001
                errors.append({"row": 0, "item": "",
                               "message": "Step4 cad_parse_parts 回填失败：%s: %s" % (type(_e).__name__, _e)})

            # ★ 2026-11-05：本地有但 ERP 没有 → 列清单让用户自己去 ERP 后台新增
            for ln in sorted(local_all_names):
                if ln not in erp_proc_names:
                    unmatched_local_names.append(ln)
                    stats["conflicts"] += 1
                    warnings.append({
                        "row": 0, "item": ln,
                        "message": "本地有工序「%s」但 ERP 工艺路线（BOM009_FrmMRouting）里找不到同名工序 —— "
                                   "请您到 ERP 后台新增该工序（MRoutingData_Inter / 数夫「制程资料」页面）。"
                                   "ERP 新增后重新跑本按钮即可自动补码" % ln})
    except Exception as e:                                       # noqa: BLE001
        stats["failed"] += 1
        errors.append({"row": 0, "item": "",
                       "message": "写库失败：%s: %s" % (type(e).__name__, e)})

    # ★ 2026-11-05：把「本地有但 ERP 没有」清单回传给前端，用于 UI 提示
    if stats["inserted"] == 0 and stats["updated"] == 0 and stats["failed"] == 0 and not warnings:
        msg = ("拉取数据 %d 条（制程 %d / 工序 %d）：本地已是最新，无新增" % (
                   stats["total"], stats["mr_defs"], stats["source_rows"]))
    else:
        msg = (
            ("预览：源 %d 条（制程 %d / 工序 %d），新增 %d / 更新 %d / 不变 %d / 失败 %d"
             if dry_run else
             "源 %d 条（制程 %d / 工序 %d）：新增 %d / 更新 %d / 不变 %d / 失败 %d") % (
                stats["total"], stats["mr_defs"], stats["source_rows"],
                stats["inserted"], stats["updated"], stats["unchanged"], stats["failed"])
        )
    if stats["conflicts"] and not force and not dry_run:
        msg += "（按住 Shift 重点本按钮才会按 ERP 覆盖已有代号）"
    if unmatched_local_names:
        msg += f" ⚠️ 本地有 {len(unmatched_local_names)} 条工序 ERP 里没有 —— 详见 unmatched_local 字段"

    result = {
        **base, "ok": not errors, "message": msg,
        "stats": stats, "items": items[:200], "errors": errors[:100], "warnings": warnings[:100],
        "error_count": len(errors), "warning_count": len(warnings),
        # ★ 新增字段
        "unmatched_local": unmatched_local_names,          # 本地有 ERP 没有（用户自己去 ERP 新增）
        "unmatched_local_count": len(unmatched_local_names),
        "erp_proc_names": sorted(erp_proc_names),          # ERP 已有工序名集合（前端可做下拉提示）
        "local_total_proc_names": len(local_all_names),
    }
    return result


# ---------------------------------------------------------------- 单工序改价
def proc_price_map():
    """工序名 → 单价（`product:*` 通配路线，BOM 建树计价读的同一张表）。

    ★ 2026-12-03：判定规则的加工制程子表要显示单价，BOR 台账也要同一口价 ——
      两处都从这里取，别各查一套（图内路线 routing_master.owner_type='drawing' 是
      另一套价，混用就会出现「BOM 一个价、BOR 另一个价」）。
    """
    try:
        with _engine().connect() as c:
            rows = c.execute(text(
                "SELECT proc_name, MAX(unit_price) FROM routing_detail "
                "WHERE routing_code = :rc AND ISNULL(proc_name,'') <> '' "
                "GROUP BY proc_name"), {"rc": ROUTING_CODE}).all()
    except Exception as e:                                        # noqa: BLE001
        print("[proc_price_map] 读取失败：%r" % (e,))
        return {}
    out = {}
    for nm, up in rows:
        try:
            out[str(nm)] = float(up or 0)
        except (TypeError, ValueError):
            continue
    return out


def set_proc_prices(items):
    """按工序名改 `product:*` 通配路线的单价/工时（BOM 页「工序」弹窗直接改价用）。

    ★ 2026-11-25（用户实报「工序那也没法修改价格」）：工序单价原本只存在基础数据
      › 工艺路线里，BOM 表的工序弹窗只有「名称 + 次数」，用户改不了价 → 加工费永远
      是旧价或 0。这里给弹窗一个直写入口：只改 `unit_price`（`std_hours` 传了才改），
      写的就是建树计价读的那张表（routing_detail @ product:*），改完清工艺路线缓存，
      下一次建树即按新价算加工费。

    items = [{"name": "开料", "price": 0.6, "unit": "piece", "hours": 0.0}, ...]
    返回 {ok, updated, inserted, items, errors, message}；单价按「工序名」全量刷新
    （同名工序在多个制程下的行一起改，避免同一道工序两个价）。
    """
    out = {"ok": True, "updated": 0, "inserted": 0, "items": [], "errors": [],
           "message": ""}
    clean = []
    for it in (items or []):
        it = it or {}
        nm = _s(it.get("name"))
        if not nm:
            continue
        # ★ 2026-11-25c：图上是原始工序名（排钻），价目表按标准名（打孔）存。写入前先归一，
        #   否则会在价目表里多出一条「排钻」，与「打孔」并存且互不覆盖（同一工序两个价）。
        try:
            from backend.bom_process import _norm_proc as _np
            _std = _np(nm) or nm
            if _std != nm:
                out.setdefault("renamed", []).append({"from": nm, "to": _std})
                nm = _std
        except Exception:                                    # noqa: BLE001
            pass
        try:
            price = float(it.get("price"))
        except (TypeError, ValueError):
            out["errors"].append({"item": nm, "message": "单价不是数字，已跳过"})
            continue
        if price < 0:
            out["errors"].append({"item": nm, "message": "单价不能为负，已跳过"})
            continue
        _h = it.get("hours")
        try:
            _h = float(_h) if _h not in (None, "", "null") else None
        except (TypeError, ValueError):
            _h = None
        clean.append({"name": nm, "price": round(price, 4),
                      "unit": _s(it.get("unit")) or "piece", "hours": _h})
    if not clean:
        out["ok"] = False
        out["message"] = "没有可写的工序单价"
        return out
    try:
        eng = _engine()
        with eng.begin() as c:
            max_seq = _max_seq(c)
            # ★ 2026-12-02（部署后跨机 DB，逐条 SELECT id 拖慢保存价目）：
            #   该路线下所有工序名一次取回（名字 → 行数），循环里只做内存判断。
            _has = {}
            for _nm, _n in c.execute(text(
                    "SELECT proc_name, COUNT(*) FROM routing_detail "
                    "WHERE routing_code = :rc GROUP BY proc_name"),
                    {"rc": ROUTING_CODE}).all():
                _has[str(_nm)] = int(_n or 0)
            for r in clean:
                _n = _has.get(r["name"], 0)
                if _n:
                    if r["hours"] is None:
                        c.execute(text(
                            "UPDATE routing_detail SET unit_price = :p, price_unit = :u, "
                            "updated_at = GETDATE() "
                            "WHERE routing_code = :rc AND proc_name = :nm"),
                            {"p": r["price"], "u": r["unit"],
                             "rc": ROUTING_CODE, "nm": r["name"]})
                    else:
                        c.execute(text(
                            "UPDATE routing_detail SET unit_price = :p, price_unit = :u, "
                            "std_hours = :h, updated_at = GETDATE() "
                            "WHERE routing_code = :rc AND proc_name = :nm"),
                            {"p": r["price"], "u": r["unit"], "h": r["hours"],
                             "rc": ROUTING_CODE, "nm": r["name"]})
                    out["updated"] += 1
                    out["items"].append({"proc_name": r["name"], "action": "update",
                                         "price": r["price"], "rows": _n})
                else:
                    max_seq += 1
                    c.execute(text(
                        "INSERT INTO routing_detail "
                        "(routing_code, seq, proc_name, unit_price, std_hours, price_unit, "
                        " currency, updated_at) "
                        "VALUES (:rc, :seq, :nm, :p, :h, :u, 'RMB', GETDATE())"),
                        {"rc": ROUTING_CODE, "seq": max_seq, "nm": r["name"],
                         "p": r["price"], "h": r["hours"], "u": r["unit"]})
                    out["inserted"] += 1
                    _has[r["name"]] = 1
                    out["items"].append({"proc_name": r["name"], "action": "insert",
                                         "price": r["price"]})
    except Exception as e:                                        # noqa: BLE001
        out["ok"] = False
        out["message"] = "写工序价目失败：%s: %s" % (type(e).__name__, e)
        return out
    # 写完必须让建树重新读库，否则同一进程里还是旧价目（单例缓存）
    try:
        from backend.bom_process import reset_process_db
        reset_process_db()
    except Exception:                                             # noqa: BLE001
        pass
    out["message"] = "工序单价已写入价目表：更新 %d / 新增 %d" % (out["updated"], out["inserted"])
    return out
