# -*- coding: utf-8 -*-
"""bor_structure —— BOR 结构台账（2026-12-03）。

业务口径（用户 2026-12-03，2026-12-04 修正）：
  一个父阶货品的工艺路线 = **N 个加工制程**，制程的唯一口径是 ERP 制程码：
    · 同一个 fMRCode 只允许一道制程（本地几段工段并进同一道，工序按规则顺序排）；
    · 「投料」不是另一道制程 —— 投料点的工序就排进它所属那道加工制程的第一道，
      只体现在 BOM 的 MrItem 上（由 `biz_erp_push._split_feed` 判定，不查本表）；
    · BOR 页面统一叫「加工制程」，状态列只说 ERP 码齐不齐（`可推ERP` / `ERP无码`）。
  所以本表一行 = 一个父阶货品 × 一道制程 × 一道工序：
    · `kind`   = 'process'（加工制程）/ 'material'（材料占位，无制程）
    · `mr_seq` = 制程在父阶内的序号
    · `seq`    = 该制程内的工序序号
    · `times` / `unit_price` / `enabled` 是**制程级**字段，落在该制程 `seq=1` 那行。

与 BOM 结构的关系：
  - `sync()` 按候选对齐：新制程/工序补行、自动行跟随 BOM/工艺路线刷新名称与顺序、
    人工行（source='manual'）保留人工排的序/次数/单价、BOM 里已消失的标 stale=1；
  - `push_rows()` 给 BOR 推送：每个加工制程的**全部已启用工序**逐行返回，
    由 `_bor_rows_from_ledger` 在货品内连续编号 fWorkSNo；
  - BOM 的 MrItem 只取投料制程（由 `biz_erp_push._split_feed` 判定，不查本表）。
"""
from sqlalchemy import bindparam, inspect, text

from common import file_key
from common.db_common import engine

TABLE = "bor_structure"
_ENSURED = False

_DDL = """
CREATE TABLE bor_structure (
    id BIGINT IDENTITY(1,1) NOT NULL,
    pdf_name NVARCHAR(255) NOT NULL,
    file_id BIGINT NULL,
    goods_key NVARCHAR(128) NOT NULL DEFAULT '',
    goods_code NVARCHAR(64) NOT NULL,
    goods_name NVARCHAR(128) NULL,
    part_no NVARCHAR(64) NULL,
    drawing_no NVARCHAR(64) NULL,
    kind NVARCHAR(8) NOT NULL DEFAULT 'process',
    mr_seq INT NOT NULL DEFAULT 1,
    seq INT NOT NULL DEFAULT 1,
    mr_code NVARCHAR(64) NULL,
    -- ★ 2026-12-06（用户口径「BOM 的加工制程和 BOR 加工制程不一样，两边得一致，
    --   BOM 的加工制程是对的」）：制程的**维度**是本地规则里的制程名（包装 / 焊接 /
    --   五金落料+加工 / 管材落料 / 管材加工），mr_code 只是它映射到的 ERP 工段码。
    --   焊接与管材加工在 ERP 同属 BLN06，按码归组会把四道制程塌成一道「深加工工段」，
    --   与 BOM 页「加工制程」列的 chip 永远对不上。行键改用 mr_name。
    mr_name NVARCHAR(64) NULL,
    proc_code NVARCHAR(64) NOT NULL DEFAULT '',
    proc_name NVARCHAR(64) NULL,
    move_type INT NOT NULL DEFAULT 1,
    work_no INT NOT NULL DEFAULT 1,
    unit_price DECIMAL(18,4) NOT NULL DEFAULT 0,
    times INT NOT NULL DEFAULT 1,
    qty DECIMAL(18,4) NOT NULL DEFAULT 1,
    note NVARCHAR(400) NULL,
    enabled BIT NOT NULL DEFAULT 1,
    source NVARCHAR(16) NOT NULL DEFAULT 'sync',
    stale BIT NOT NULL DEFAULT 0,
    updated_at DATETIME2 NOT NULL DEFAULT SYSDATETIME(),
    created_at DATETIME2 NOT NULL DEFAULT SYSDATETIME(),
    -- ★ 2026-12-04（用户口径「BOR 得入到数据库，解析的时候所有字段都落库」）：
    --   结构（node_key/parent_key/lvl）、物料口径（spec/material/part_type/make_type）、
    --   编码状态（erp_match）、工艺追溯（craft_rule）—— 都在解析阶段写死，
    --   之后看 BOR、推 ERP 只读本表，不再回头查 cad_parse_parts。
    node_key NVARCHAR(128) NULL,
    parent_key NVARCHAR(128) NULL,
    lvl INT NULL,
    spec NVARCHAR(200) NULL,
    material NVARCHAR(200) NULL,
    part_type NVARCHAR(40) NULL,
    make_type NVARCHAR(40) NULL,
    erp_match NVARCHAR(40) NULL,
    craft_rule NVARCHAR(120) NULL,
    CONSTRAINT pk_bor_structure PRIMARY KEY (id)
)
"""


def _backfill_mr_name(conn):
    """存量行补齐制程名（幂等）：mr_code → ERP 制程名；查不到就退码（去 M: 前缀）。

    ★ 2026-12-06：mr_name 成了行键的一部分，NULL 在唯一索引里会被当成同一个值，
      同父阶同工序码的两道制程会撞键。先把能翻的都翻掉，翻不了的用码占位。
    """
    try:
        rows = conn.execute(text(
            "SELECT id, mr_code FROM " + TABLE +
            " WHERE (mr_name IS NULL OR mr_name='') AND ISNULL(mr_code,'')<>''")).all()
        if not rows:
            return
        names = {}
        try:
            from business_logic.biz_erp_push import _erp_mr_master
            names = {str(v): str(k) for k, v in (_erp_mr_master(nonblock=True) or {}).items()}
        except Exception:                                         # noqa: BLE001
            names = {}
        for rid, mc in rows:
            mc = str(mc or "").strip()
            nm = names.get(mc) or (mc[2:] if mc.startswith("M:") else mc)
            if nm:
                conn.execute(text("UPDATE " + TABLE + " SET mr_name=:n WHERE id=:id"),
                             {"n": nm, "id": rid})
    except Exception as e:                                       # noqa: BLE001
        print("[bor_structure] 制程名回填失败：%r" % (e,))


def ensure_table():
    """幂等建表 + 补列（旧库已有本表时只加缺的列）。"""
    global _ENSURED
    if _ENSURED:
        return True
    try:
        insp = inspect(engine())
        if TABLE not in set(insp.get_table_names()):
            with engine().begin() as c:
                c.execute(text(_DDL))
        else:
            have = {str(x.get("name") or "") for x in insp.get_columns(TABLE)}
            adds = {
                # ★ 2026-12-04（用户口径「所有文件名底层都得对应文件 id」）：
                #   pdf_name 只用于显示/兼容老 SQL，内部匹配一律走 file_id；
                #   改名时 file_id 不变，历史行不会被拆成两个文件。
                "file_id": "BIGINT NULL",
                "kind": "NVARCHAR(8) NOT NULL DEFAULT 'process'",
                "mr_seq": "INT NOT NULL DEFAULT 1",
                # ★ 2026-12-06：制程名（本地规则名）单列落库，BOR 页直接显示，与 BOM 同源。
                "mr_name": "NVARCHAR(64) NULL",
                # ★ 2026-12-03 晚：行键不再是 ERP 编码 —— 解析时产品/部件行大多还没有编码，
                #   但 BOR 表必须在解析阶段就产生。goods_key = 编码 or 件号 or 名称。
                "goods_key": "NVARCHAR(128) NOT NULL DEFAULT ''",
                # ★ 2026-12-03 晚：用量（件数）。BOR 父阶合计 × 它就是 BOM 行加工费，
                #   两边同一把 goods_key，数才可能完全相同。
                "qty": "DECIMAL(18,4) NOT NULL DEFAULT 1", "note": "NVARCHAR(400) NULL",
                # ★ 2026-12-03 晚（用户口径「表格加俩列『材料』『加工说明』」）：解析阶段
                #   就把材质/图上备注落进 BOR 台账，页面只读库、不再临时拼。
                "mat": "NVARCHAR(160) NULL",
                # ★ 2026-12-04（用户口径「BOR 得入到数据库，解析的时候所有字段」）：
                #   结构 + 物料口径 + 编码状态 + 工艺追溯，解析阶段一次落全，
                #   之后 BOR 页/推送链路只读本表。旧库按列补，幂等。
                "node_key": "NVARCHAR(128) NULL",
                "parent_key": "NVARCHAR(128) NULL",
                "lvl": "INT NULL",
                "spec": "NVARCHAR(200) NULL",
                "material": "NVARCHAR(200) NULL",
                "part_type": "NVARCHAR(40) NULL",
                "make_type": "NVARCHAR(40) NULL",
                "erp_match": "NVARCHAR(40) NULL",
                "craft_rule": "NVARCHAR(120) NULL",
            }
            with engine().begin() as c:
                for col, ddl in adds.items():
                    if col not in have:
                        c.execute(text("ALTER TABLE " + TABLE + " ADD " + col + " " + ddl))
                c.execute(text(
                    "UPDATE " + TABLE + " SET proc_code='' WHERE proc_code IS NULL"))
                c.execute(text(
                    "UPDATE " + TABLE + " SET goods_key=goods_code WHERE goods_key=''"))
        with engine().begin() as c:
            # ★ 2026-12-04（用户口径「一个投料制程就是一个加工制程，加工制程不允许重复」）：
            #   台账不再区分投料/加工 —— 一行就是「父阶 × 制程 × 工序」，投料只是 BOM 口径。
            #   存量把 feed 归一：先删掉与加工行完全同键的孪生行（旧 bor_feed 成对写的产物），
            #   再把剩下的 feed 改成 process。幂等，跑一次就不会再有。
            c.execute(text(
                "DELETE f FROM " + TABLE + " f WHERE f.kind='feed' AND EXISTS ("
                " SELECT 1 FROM " + TABLE + " p WHERE p.pdf_name=f.pdf_name"
                " AND p.goods_key=f.goods_key AND p.kind='process'"
                " AND p.mr_code=f.mr_code AND p.proc_code=f.proc_code)"))
            c.execute(text(
                "UPDATE " + TABLE + " SET kind='process' WHERE kind='feed'"))
            # ★ 2026-12-03 晚（用户口径「加投料制程同时插入到加工制程」）：同一个父阶可以
            #   有「投料 封边 / 加工 封边」两行同名工序，行键必须带制程，否则撞唯一键。
            # ★ 2026-12-06（用户口径「两边加工制程得一致」）：行键的制程维度改成
            #   **制程名**（mr_name = 本地规则名）。焊接 / 管材落料 / 管材加工 在 ERP
            #   同码 BLN06，按码唯一只会留一行，BOM 页的四道制程到 BOR 就塌成一道。
            #   先把存量行的 mr_name 用 ERP 制程名回填（唯一索引不吃 NULL），再换索引。
            _backfill_mr_name(c)
            want = ["pdf_name", "goods_key", "kind", "mr_name", "proc_code"]
            idx = c.execute(text(
                "SELECT i.name, c.name FROM sys.indexes i JOIN sys.index_columns ic "
                "ON ic.object_id=i.object_id AND ic.index_id=i.index_id JOIN sys.columns c "
                "ON c.object_id=ic.object_id AND c.column_id=ic.column_id "
                "WHERE i.object_id=OBJECT_ID('" + TABLE + "') AND i.is_unique=1 "
                "AND i.name IN ('uq_bor_structure_key','uq_bor_structure_row')")).fetchall()
            cur_name = str(idx[0][0]) if idx else ""
            cur_cols = [str(r[1]) for r in idx]
            if cur_name and cur_cols != want:
                c.execute(text("DROP INDEX " + cur_name + " ON " + TABLE))
                cur_name = ""
            if not cur_name:
                c.execute(text(
                    "CREATE UNIQUE INDEX uq_bor_structure_row ON " + TABLE +
                    "(" + ", ".join(want) + ")"))
            if not c.execute(text(
                "SELECT 1 FROM sys.indexes WHERE name='ix_bor_structure_pdf' "
                "AND object_id=OBJECT_ID('" + TABLE + "')")).first():
                c.execute(text(
                    "CREATE INDEX ix_bor_structure_pdf ON " + TABLE + "(pdf_name)"))
            # ★ 2026-12-04：内部匹配按 file_id（文件名只做显示），必须有索引。
            if not c.execute(text(
                "SELECT 1 FROM sys.indexes WHERE name='ix_bor_structure_fileid' "
                "AND object_id=OBJECT_ID('" + TABLE + "')")).first():
                c.execute(text(
                    "CREATE INDEX ix_bor_structure_fileid ON " + TABLE + "(file_id)"))
            # 存量行：按名字补 file_id（file_key 侧再兜一遍，两边都幂等）
            if c.execute(text("SELECT 1 FROM sys.tables WHERE name=:t"),
                         {"t": file_key.TABLE}).first():
                c.execute(text(
                    "UPDATE t SET t.file_id=m.file_id FROM " + TABLE + " t "
                    "JOIN " + file_key.TABLE + " m ON m.pdf_name=t.pdf_name "
                    "WHERE t.file_id IS NULL"))
        _ENSURED = True
        return True
    except Exception as e:                                       # noqa: BLE001
        print("[bor_structure] ensure_table 失败：%r" % (e,))
        return False


_SELECT = (
    "SELECT id, pdf_name, goods_key, goods_code, goods_name, part_no, drawing_no, kind,"
    " mr_seq, seq, mr_code, mr_name, proc_code, proc_name, move_type, work_no, unit_price, times, qty, note,"
    " mat, enabled, source, stale,"
    " node_key, parent_key, lvl, spec, material, part_type, make_type, erp_match, craft_rule"
    " FROM " + TABLE
)


def _key_cond(pdf_name):
    """名字 → (file_id, WHERE 片段, 参数)。内部一律按 file_id 匹配。

    ★ 2026-12-04（用户口径「文件名对底层 id，内部按 id 匹配，前端不显示 id」）：
      入参仍是文件名（前端/老调用方不变），这里翻成 id；只有 file_master 不可用时
      才退回按名字查，避免登记表故障把整张 BOR 打空。
    """
    k = str(pdf_name or "").strip()
    fid = file_key.ensure(k) if k else 0
    if fid:
        return fid, "file_id=:fid", {"fid": fid}
    return 0, "pdf_name=:k", {"k": k}


def load(pdf_name):
    """读某张图的全部 BOR 行（含失效行；按父阶 → 制程序号 → 工序序号排）。"""
    if not str(pdf_name or "").strip() or not ensure_table():
        return []
    _, cond, params = _key_cond(pdf_name)
    try:
        with engine().connect() as c:
            rows = c.execute(text(
                _SELECT + " WHERE " + cond + " ORDER BY goods_key, mr_seq, seq, id"),
                params).mappings().all()
    except Exception as e:                                       # noqa: BLE001
        print("[bor_structure] load 失败：%r" % (e,))
        return []
    return [dict(r) for r in rows]


def sync(pdf_name, candidates):
    """按候选对齐落库，返回 {"added","updated","kept","staled","total"}。

    候选字段：goods_code/goods_name/part_no/drawing_no/kind/mr_seq/seq/mr_code/
              proc_code/proc_name/move_type/unit_price
    命中（父阶+工序）时：名称/制程代号/kind 跟随候选；自动行跟随候选的 mr_seq/seq；
    人工行保留自己排的序与制程级字段（times/unit_price/enabled）。
    候选里没有的旧行标 stale=1（sync 行随后直接删掉），人工行永不标失效。
    """
    k = str(pdf_name or "").strip()
    if not k or not ensure_table():
        return {"ok": False, "msg": "缺少图纸名或建表失败", "added": 0, "updated": 0,
                "kept": 0, "staled": 0, "total": 0}
    fid, cond, cond_params = _key_cond(k)

    # ★ 2026-12-04（用户口径「一个投料制程就是一个加工制程」）：行键只有
    #   「父阶 × 制程码 × 工序码」，投料不是行类型（kind 只剩 process/material）。
    def _kd(v):
        return "material" if str(v or "") == "material" else "process"

    # ★ 2026-12-06（用户口径「两边加工制程得一致」）：行键的「制程」维度是**制程名**
    #   （mr_name = 本地规则名），不是 ERP 制程码。焊接 / 管材落料 / 管材加工 在 ERP
    #   同码 BLN06，按码落库只会留一行，BOM 页那四道制程在 BOR 永远只剩一道。
    #   旧行没有 mr_name，退回用码当维度，sync 会按 proc_name 迁移、不重复建行。
    def _mk(rec):
        r0 = rec or {}
        return str(r0.get("mr_name") or r0.get("mr_code") or "").strip()

    exist = {(str(r.get("goods_key") or r.get("goods_code") or ""),
              _kd(r.get("kind")),
              _mk(r),
              str(r.get("proc_code") or "")): r for r in load(k)}
    # ★ 2026-12-04（用户口径「BOR 的产品层级和部件层级没了」）：
    #   旧台账的 goods_key 是 ERP 货品码，同名零件跨父件被并成一行；现在候选按结构节点
    #   （node_key）唯一。这里按「件号 + 名称 + 制程 + 工序」把旧行迁到新键，
    #   id / source / 人工改过的次数单价全部保留，不用重录。
    by_old = {}
    for _ek, _er in exist.items():
        by_old[(str(_er.get("part_no") or ""), str(_er.get("goods_name") or ""),
                _ek[1], _ek[2], _ek[3])] = (_ek, _er)
    added = updated = 0
    seen = set()
    # ★ 2026-12-06：同父阶 + 同 kind + 同工序名 → 旧行（唯一命中时继承它的 ERP 真码）。
    #   制程维度换成制程名后，旧行（码/NULL）与新候选（本地名）键对不上，
    #   若整批当新行插入就会把已有的真码工序号挤掉、页面重复一行。这里留一把软键。
    by_pn = {}
    for _ek, _er in exist.items():
        _pn0 = str(_er.get("proc_name") or "").strip()
        if _pn0:
            by_pn.setdefault((_ek[0], _ek[1], _pn0), []).append(_er)
    # ★ 2026-12-06（用户口径「解析没把逻辑考虑全，思考数据闭环」）：旧实现在 ERP 主档
    #   拉不到时**整块拦下**候选（`_skip_goods`），台账里旧的假制程行（「默认制程」）
    #   和外购件的脏制程就永远清不掉 —— 页面一边是规则新算的制程、一边是历史残留，
    #   两边永远对不上。现在改成**行级**止血：占位候选与旧行同工序名时继承旧行真码
    #   （见上面的 by_pn 软键 + `_keep_pc`），不再整父阶跳过。

    try:
        with engine().begin() as c:
            # ★ 2026-12-04（用户口径「工序我也在 ERP 加了」）：人工补的本地码行
            #   （L:工序名）与自动行撞名时，人工行让位 —— ERP 建好码后自动行才是真码，
            #   留着那条占位就在页面上多排一行 0 元的同名工序。
            #   只处理「同父阶 + 同 kind + 同制程 + 同工序名」的，人工自己加的别的工序不动。
            _cand_names, _cand_by_name = {}, {}
            for cand in (candidates or []):
                _cg = str(cand.get("goods_key") or cand.get("goods_code") or "").strip()
                _ck = _kd(cand.get("kind"))
                _cn = str(cand.get("proc_name") or "").strip()
                _cand_names[(_cg, _ck, _mk(cand), _cn)] = cand
                _cand_by_name.setdefault((_cg, _ck, _cn), []).append(cand)
            for _ek, _er in list(exist.items()):
                if str(_er.get("source") or "") != "manual":
                    continue
                _cn = str(_er.get("proc_name") or "").strip()
                _cand = _cand_names.get((_ek[0], _ek[1], _ek[2], _cn))
                # ★ 2026-12-06：制程键从码换成制程名后，人工行的旧键（码/旧名）对不上
                #   候选（本地名），会让同父阶同工序名在页面上出现两行。这里按
                #   「同父阶 + 同工序名」唯一命中再认一次，并把人工作业行的制程键
                #   迁到候选上（次数/单价原样保留，不删人工行）。
                if not _cand:
                    _hits = _cand_by_name.get((_ek[0], _ek[1], _cn)) or []
                    if len(_hits) == 1:
                        _cand = _hits[0]
                        _nm2, _mc2 = _mk(_cand), str(_cand.get("mr_code") or "").strip()
                        _pk2 = str(_cand.get("proc_code") or "").strip() or _ek[3]
                        if (_nm2, _mc2, _pk2) != (str(_er.get("mr_name") or ""),
                                                  str(_er.get("mr_code") or ""), _ek[3]):
                            c.execute(text(
                                "UPDATE " + TABLE + " SET mr_name=:n, mr_code=:mc,"
                                " proc_code=:pc, source='sync' WHERE id=:id"),
                                {"n": _nm2, "mc": _mc2, "pc": _pk2, "id": _er["id"]})
                            exist.pop(_ek, None)
                            _er = dict(_er, mr_name=_nm2, mr_code=_mc2,
                                       proc_code=_pk2, source="sync")
                            exist[(_ek[0], _ek[1], _nm2, _pk2)] = _er
                        continue
                if not _cand or str(_cand.get("proc_code") or "") == _ek[3]:
                    continue
                c.execute(text("UPDATE " + TABLE + " SET source='sync' WHERE id=:id"),
                          {"id": _er["id"]})
                _er["source"] = "sync"
            for cand in (candidates or []):
                gk = str(cand.get("goods_key") or cand.get("goods_code") or "").strip()
                pk = str(cand.get("proc_code") or "").strip()
                mk = _mk(cand)
                mrc = str(cand.get("mr_code") or "").strip()
                # 材料行只是显示占位：没有制程/工序码，也要落一行（下面不挂节点）
                kd = _kd(cand.get("kind"))
                # 空壳父阶：BOM 里没有规则工序的部件，先落一行（mr/工序码全空），
                # 到 BOR 页人工补制程；否则 BOM 新加的部件在 BOR 查无此行。
                _placeholder = (kd == "process" and not pk and not mk)
                if not gk or (not pk and kd != "material" and not _placeholder):
                    continue
                seen.add((gk, kd, mk, pk))
                cur = exist.get((gk, kd, mk, pk))
                if not cur:
                    # 旧键（ERP 货品码）迁到结构节点键
                    _hit = by_old.pop((str(cand.get("part_no") or ""),
                                       str(cand.get("goods_name") or ""), kd, mk, pk), None)
                    if _hit:
                        _ek, _er = _hit
                        if str(_er.get("goods_key") or "") != gk:
                            c.execute(text(
                                "UPDATE " + TABLE + " SET goods_key=:gk WHERE id=:id"),
                                {"gk": gk, "id": _er["id"]})
                        exist.pop(_ek, None)
                        cur = dict(_er, goods_key=gk)
                        exist[(gk, kd, mk, pk)] = cur
                if not cur:
                    # ★ 2026-12-06：软键兜底 —— 同父阶同 kind 同工序名唯一命中旧行时复用它，
                    #   并把候选是占位码（M:/L:）的位置留给旧行真码，不让 ERP 抖动把码擦掉。
                    _pn1 = str(cand.get("proc_name") or "").strip()
                    _soft = by_pn.get((gk, kd, _pn1)) if _pn1 else None
                    if _soft and len(_soft) == 1:
                        _er = _soft[0]
                        cur = dict(_er)
                        if (pk.startswith("L:") and str(_er.get("proc_code") or "").strip()
                                and not str(_er.get("proc_code") or "").startswith("L:")):
                            cur["_keep_pc"] = str(_er["proc_code"])
                        if (mrc.startswith("M:") and str(_er.get("mr_code") or "").strip()
                                and not str(_er.get("mr_code") or "").startswith("M:")):
                            cur["_keep_mr"] = str(_er["mr_code"])
                        _old_ek = next((x for x in exist if exist.get(x) is _er), None)
                        if _old_ek:
                            exist.pop(_old_ek, None)
                        exist[(gk, kd, mk, pk)] = cur
                vals = {
                    "k": k, "fid": fid or None, "gk": gk,
                    "g": str(cand.get("goods_code") or "").strip(),
                    "gn": cand.get("goods_name") or "",
                    "pn": cand.get("part_no") or "",
                    "dn": cand.get("drawing_no") or "",
                    "kind": kd,
                    "mrs": int(cand.get("mr_seq") or 0),
                    "seq": int(cand.get("seq") or 1),
                    "mr": (cur or {}).get("_keep_mr") or mrc,
                    "mrn": mk,
                    "pc": (cur or {}).get("_keep_pc") or pk,
                    "pr": cand.get("proc_name") or "",
                    "mt": int(cand.get("move_type") or 1),
                    "up": float(cand.get("unit_price") or 0),
                    # ★ 2026-12-04：规则给的加工次数必须落库；INSERT 旧值写死 1、
                    #   UPDATE 也强制回 1，导致 BOR 页/ERP 推送与 BOM 加工费口径分叉。
                    "times": max(1, min(int(cand.get("times") or 1), 99)),
                    "qty": float(cand.get("qty") or 1),
                    "note": str(cand.get("note") or ""),
                    "mat": str(cand.get("mat") or ""),
                    # ★ 2026-12-04（用户口径「解析的时候所有字段」）：结构/物料/编码/规则
                    #   全部随候选落库。ERP 编号（fGoodsCode）落 goods_code，匹配状态落 erp_match。
                    "nk": gk,
                    "pkey": str(cand.get("parent_key") or ""),
                    "lvl": int(cand.get("lvl") or 0),
                    "spec": str(cand.get("spec") or ""),
                    "matl": str(cand.get("material") or ""),
                    "pt": str(cand.get("part_type") or ""),
                    "mkt": str(cand.get("make_type") or ""),
                    "em": str(cand.get("erp_match") or ""),
                    "cr": str(cand.get("craft_rule") or ""),
                }
                if not cur:
                    c.execute(text(
                        "INSERT INTO " + TABLE +
                        " (pdf_name, file_id, goods_key, goods_code, goods_name, part_no, drawing_no,"
                        "  kind, mr_seq, seq, mr_code, mr_name, proc_code, proc_name, move_type, work_no,"
                        "  unit_price, times, qty, note, mat, enabled, source, stale, updated_at, created_at,"
                        "  node_key, parent_key, lvl, spec, material, part_type, make_type, erp_match, craft_rule)"
                        " VALUES (:k,:fid,:gk,:g,:gn,:pn,:dn,:kind,:mrs,:seq,:mr,:mrn,:pc,:pr,:mt,1,"
                        "         :up,:times,:qty,:note,:mat,1,'sync',0,SYSDATETIME(),SYSDATETIME(),"
                        "         :nk,:pkey,:lvl,:spec,:matl,:pt,:mkt,:em,:cr)"), vals)
                    added += 1
                    continue
                c.execute(text(
                    "UPDATE " + TABLE + " SET goods_code=:g, goods_name=:gn, part_no=:pn,"
                    " drawing_no=:dn, kind=:kind, mr_code=:mr, mr_name=:mrn, proc_name=:pr, move_type=:mt,"
                    " mat=CASE WHEN source='manual' AND mat IS NOT NULL AND mat<>''"
                    " THEN mat ELSE :mat END,"
                    " mr_seq=CASE WHEN source='manual' THEN mr_seq ELSE :mrs END,"
                    " seq=CASE WHEN source='manual' THEN seq ELSE :seq END,"
                    # ★ 2026-12-03（用户口径「加工价俩边都计算，数据得一致」）：自动行的
                    #   次数/单价跟着候选（= 工艺路线价目表）走，人工行保留人工值。
                    " times=CASE WHEN source='manual' THEN times ELSE :times END,"
                    " unit_price=CASE WHEN source='manual' THEN unit_price ELSE :up END,"
                    " qty=CASE WHEN source='manual' THEN qty ELSE :qty END,"
                    # ★ 2026-12-03 晚（用户口径「目前部件还是没看到加工说明」）：人工行
                    #   早期落库时 note/mat 是 NULL，人工没填过的空值用图纸備註/材质补齐，
                    #   人工填过的不覆盖 —— 一处 SQL 自愈，前端不用做兜底。
                    " note=CASE WHEN source='manual' AND note IS NOT NULL AND note<>''"
                    " THEN note ELSE :note END,"
                    # ★ 2026-12-04：结构与编码事实每轮跟随解析结果（人工只改制程/价钱）；
                    #   规格/材质图纸没声明时保留表里已有值，不拿空串冲掉。
                    " node_key=:nk, parent_key=:pkey, lvl=:lvl,"
                    " spec=ISNULL(NULLIF(:spec,''), spec),"
                    " material=ISNULL(NULLIF(:matl,''), material),"
                    " part_type=:pt, make_type=:mkt, erp_match=:em, craft_rule=:cr,"
                    " stale=0, updated_at=SYSDATETIME() WHERE id=:id"),
                    dict(vals, id=cur["id"]))
                updated += 1
            staled = 0
            for key, cur in exist.items():
                if key in seen or cur.get("stale"):
                    continue
                # ★ 2026-12-03 晚（用户口径「与BOM同步删除，我点保存BOR就同步了」）：
                #   人工在 BOR 上加的制程/工序（source=manual）不在 BOM 候选里，
                #   不能因为「BOM 没有」就标失效 —— 否则刚加完一保存就变「已失效」。
                if str(cur.get("source") or "") == "manual":
                    continue
                c.execute(text(
                    "UPDATE " + TABLE + " SET stale=1, updated_at=SYSDATETIME()"
                    " WHERE id=:id"), {"id": cur["id"]})
                staled += 1
            # ★ 2026-12-03：自动行失效后直接清掉（BOR 是 BOM 的派生物，没有审计价值）；
            #   人工行保留（source='manual'），BOM 改回来还能接着用。
            #   不清的话每次 BOM 变动都在表里堆一批「失效」，页面数字越滚越大。
            c.execute(text(
                "DELETE FROM " + TABLE + " WHERE " + cond + " AND stale=1"
                " AND ISNULL(source,'sync')='sync'"), cond_params)
            # ★ 2026-12-04：存量人工行（早期没带结构事实的）也一次补齐 —— 它们不在候选里，
            #   靠上面两条分支永远补不到，页面/推送读到的结构字段就会是 NULL。
            for _gk in [x[0] for x in c.execute(text(
                    "SELECT DISTINCT goods_key FROM " + TABLE + " WHERE " + cond +
                    " AND (ISNULL(node_key,'')='' OR lvl IS NULL"
                    "      OR (lvl>0 AND ISNULL(parent_key,'')=''))"), cond_params).all()]:
                _fill_facts(c, fid, _gk)
        return {"ok": True, "added": added, "updated": updated,
                "kept": len(exist) - staled, "staled": staled, "total": len(seen)}
    except Exception as e:                                       # noqa: BLE001
        print("[bor_structure] sync 失败：%r" % (e,))
        return {"ok": False, "msg": str(e), "added": 0, "updated": 0, "kept": 0,
                "staled": 0, "total": 0}


# ---------------------------------------------------------------- 加工价（唯一口径）
def unit_amount_map(pdf_name):
    """父阶货品 → 单位加工价（Σ 工序 次数 × 单价）。

    ★ 2026-12-03（用户口径「得完全相同，BOM 数据和 BOR 数据有共用关系和唯一键对应」）：
      这就是 BOM 与 BOR 的唯一接口：BOR 父阶合计 = 本值 × 用量，BOM 节点加工费
      = 本值 × 用量。两边只认 goods_key 这一把键，不再各自按规则/工序推一遍。
    ★ 2026-12-04（用户实报「加工价两边不一样」）：只算**页面看得见的那几行** ——
      停用 / 失效 / 缺 ERP 码（`L:` 本地占位）/ 材料行都不进 BOR 视图，也不该进这个
      合计。旧实现全表求和，人工补过的 `L:激光切割` 0 元占位把 BOM 加工费多算了 1.65，
      BOR 页面却只显示 1.61。判定与 `_bor_view._push_state` 同一条：有码才计。
    """
    k = str(pdf_name or "").strip()
    if not k:
        return {}
    try:
        from business_logic.biz_routing_sync import proc_price_map as _ppm
        _pmap = _ppm()
    except Exception:                                            # noqa: BLE001
        _pmap = {}
    out = {}
    for r in load(k):
        if r.get("stale") or not r.get("enabled"):
            continue
        if str(r.get("kind") or "") == "material":
            continue
        # ★ 2026-12-05（用户实报「BOR 工序成片空白」）：`L:` 只是「ERP 还没建码」的
        #   本地占位，工序本身是真做的、价也是规则给的价。BOR 视图已经照实显示这些行，
        #   这里就不能再把它们从加工价里剔掉 —— 否则页面看得见工序、BOM 加工费却是 0，
        #   两边又对不上（`_bor_view` 是同一套口径）。
        gk = str(r.get("goods_key") or r.get("goods_code") or "").strip()
        if not gk:
            continue
        try:
            t = max(1, int(r.get("times") or 1))
        except (TypeError, ValueError):
            t = 1
        nm = str(r.get("proc_name") or "").strip()
        # 与 `_bor_view._eff_price` 同一口径：台账价优先；只有 NULL（从没定过价）
        # 才落全局价目表 —— 明确写 0 的工序不能又被全局价顶起来（06 父阶 2.80→3.00）。
        _raw = r.get("unit_price")
        try:
            p = float(_raw or 0) if _raw not in (None, "") else float((_pmap or {}).get(nm) or 0)
        except (TypeError, ValueError):
            p = 0.0
        out[gk] = round(float(out.get(gk) or 0) + t * p, 4)
    return out


_EDITABLE = ("kind", "mr_seq", "seq", "mr_code", "mr_name", "proc_code", "proc_name",
             "move_type", "work_no", "unit_price", "times", "qty", "note", "enabled")


def save(pdf_name, rows, deleted=None):
    """保存人工调整；id<=0 视为新增手动行；deleted=[id...] 直接删除。

    ★ 2026-12-03 晚（用户实报「工序能加不能删除」）：删除由前端把行 id 收进
      deleted 一起提交，这里一条 DELETE 落掉；新加未保存的行（id=0）前端直接
      从 DOM 摘掉即可，不会进这个列表。
    """
    k = str(pdf_name or "").strip()
    if not k or not ensure_table():
        return {"ok": False, "msg": "缺少图纸名或建表失败"}
    fid, cond, cond_params = _key_cond(k)
    saved = 0
    removed = 0
    # ★ 2026-12-04（用户口径「解析的所有字段都要入库」）：人工新增的工序行也要带
    #   结构/物料/编码事实 —— 一轮保存结束后按父阶从既有行复制一遍，不重算。
    _new_gks = set()
    # 保存前读一次现值：用于判断「是否真的改了业务字段」，避免整体保存把
    # 自动行全部误转 manual（旧逻辑按提交字段存在就转）。
    _store_row_by_id = {int(r.get("id") or 0): r for r in load(k)}
    try:
        with engine().begin() as c:
            _del = []
            for _x in (deleted or []):
                try:
                    _v = int(_x)
                except (TypeError, ValueError):
                    continue
                if _v > 0:
                    _del.append(_v)
            if _del:
                res = c.execute(text(
                    "DELETE FROM " + TABLE + " WHERE " + cond + " AND id IN :ids")
                    .bindparams(bindparam("ids", expanding=True)),
                    dict(cond_params, ids=_del))
                removed = int(getattr(res, "rowcount", 0) or 0)
            for r in (rows or []):
                try:
                    rid = int(r.get("id") or 0)
                except (TypeError, ValueError):
                    rid = 0
                if rid <= 0:
                    g = str(r.get("goods_key") or r.get("goods_code") or "").strip()
                    if not g:
                        continue
                    # ★ 2026-12-03（用户口径「加工制程和工序只能在 BOR 进行添加」）：
                    #   人工新增的工序可能没有 ERP 码，按本表既有约定写本地码 L:工序名
                    #   （push_rows 会跳过 L: 行，不会把假码推给 ERP）；
                    #   制程同理用 M:制程名，显示时去掉前缀。
                    _pc = str(r.get("proc_code") or "").strip()
                    _pr = str(r.get("proc_name") or "").strip()
                    if not _pc and _pr:
                        _pc = "L:%s" % _pr
                    # ★ 2026-12-05（用户实报「没办法添加加工制程」）：新增**制程行**
                    #   （只有 mr_name、没有 proc_name）不能再补 `L:人工工序` 假工序 ——
                    #   那样保存后每道新制程都自带一道名为「人工工序」的空工序，
                    #   页面上看着像没加成功。制程行 proc_code 保持空。
                    _mr = str(r.get("mr_code") or "").strip()
                    if not _mr and str(r.get("mr_name") or "").strip():
                        _mr = "M:%s" % str(r.get("mr_name")).strip()
                    c.execute(text(
                        "INSERT INTO " + TABLE +
                        " (pdf_name, file_id, goods_key, goods_code, goods_name, part_no, drawing_no,"
                        "  kind, mr_seq, seq,"
                        "  mr_code, mr_name, proc_code, proc_name, move_type, work_no, unit_price, times,"
                        "  qty, note, mat, enabled, source, stale, updated_at, created_at)"
                        " VALUES (:k,:fid,:gk,:g,:gn,:pn,:dn,:kind,:mrs,:seq,:mr,:mrn,:pc,:pr,:mt,1,:up,"
                        "         :times,:qty,:note,:mat,1,'manual',0,SYSDATETIME(),SYSDATETIME())"),
                        {"k": k, "fid": fid or None, "gk": g,
                         "g": str(r.get("goods_code") or "").strip(),
                         "gn": r.get("goods_name") or "",
                         "pn": r.get("part_no") or "",
                         "dn": r.get("drawing_no") or "",
                         "kind": "process",
                         "mrs": int(r.get("mr_seq") or 1), "seq": int(r.get("seq") or 1),
                         "mr": _mr, "mrn": str(r.get("mr_name") or "").strip() or _mr.replace("M:", "", 1),
                         "pc": _pc, "pr": _pr,
                         "mt": int(r.get("move_type") or 1),
                         "up": float(r.get("unit_price") or 0),
                         "times": max(1, int(r.get("times") or 1)),
                         "qty": float(r.get("qty") or 1), "note": str(r.get("note") or ""),
                         "mat": str(r.get("mat") or "")})
                    saved += 1
                    _new_gks.add(g)
                    continue
                sets, vals = [], dict(cond_params, id=rid)
                for f in _EDITABLE:
                    if f not in r:
                        continue
                    v = r.get(f)
                    if f in ("mr_seq", "seq", "work_no", "move_type", "times"):
                        v = int(v or 0)
                        if f == "times":
                            v = max(1, v)
                    elif f == "unit_price":
                        v = float(v or 0)
                    elif f == "qty":
                        v = float(v or 1)
                    elif f == "enabled":
                        v = 1 if v else 0
                    elif f == "kind":
                        # 投料不再是一种行类型（BOR 里只有加工制程）
                        v = "material" if v == "material" else "process"
                    else:
                        v = str(v or "")
                    # ★ 2026-12-04：老工序名在页面上是只读文本（没有输入框），整页保存
                    #   回传的是空串。空串当「没改」，不当「清空」—— 否则一次保存就把
                    #   工序名抹掉并把整行判成人工，之后 sync 再也刷不动。
                    if f == "proc_name" and not v:
                        if str((_store_row_by_id.get(rid) or {}).get(f) or ""):
                            continue
                    sets.append("%s=:%s" % (f, f))
                    vals[f] = v
                if not sets:
                    continue
                # ★ 2026-12-04：只有「真的改过业务字段」才转人工行。页面整体保存时
                #   前端会把 kind/mr_code/proc_code 等行键原样回传；旧写法按字段有无
                #   打标，等于每次保存都把全表刷成 manual —— sync 之后不再跟规则/价目
                #   表刷新，自动行越用越僵。这里对 load 的现值做一次比对，值相同不算人工。
                _cur0 = _store_row_by_id.get(rid) or {}
                def _same(_f, _a, _b):
                    if _f in ("mr_seq", "seq", "work_no", "move_type", "times",
                              "unit_price", "qty", "enabled"):
                        try:
                            return abs(float(_a or 0) - float(_b or 0)) < 1e-9
                        except (TypeError, ValueError):
                            return False
                    return str(_a or "") == str(_b or "")
                _changed = [f for f in vals if f not in ("id", "fid", "k")
                            and not _same(f, vals.get(f), _cur0.get(f))]
                if _changed:
                    sets.append("source='manual'")
                sets.append("updated_at=SYSDATETIME()")
                c.execute(text(
                    "UPDATE " + TABLE + " SET " + ", ".join(sets) +
                    " WHERE id=:id AND " + cond), vals)
                saved += 1
            for _gk in _new_gks:
                _fill_facts(c, fid, _gk)
        return {"ok": True, "saved": saved, "removed": removed}
    except Exception as e:                                       # noqa: BLE001
        return {"ok": False, "msg": "保存 BOR 失败：%s: %s" % (type(e).__name__, e)}


def _fill_facts(conn, file_id, goods_key):
    """人工新增行补解析事实：从同一父阶的既有行复制，不重算、不查解析表。

    人工能改的只有制程/工序/次数/单价/启停；结构（node_key/parent_key/lvl）、
    物料（spec/material）、编码状态（erp_match）、命中规则（craft_rule）都是解析产出，
    新增行照抄父阶已有值即可，否则这些列在人工行上永远为 NULL，出库时口径分叉。
    ★ 2026-12-04：入参是 **file_id**（不是文件名）—— 内部匹配只认 id。
    """
    fid = int(file_id or 0)
    if not fid:
        return
    cols = ("parent_key", "lvl", "spec", "material",
            "part_type", "make_type", "erp_match", "craft_rule")
    pick = ", ".join(
        "%s=ISNULL(%s,(SELECT TOP 1 x.%s FROM %s x WHERE x.file_id=:fid"
        " AND x.goods_key=:gk AND x.id<>t.id AND x.%s IS NOT NULL ORDER BY x.id))"
        % (c0, c0, c0, TABLE, c0) for c0 in cols)
    conn.execute(text(
        "UPDATE t SET node_key=ISNULL(node_key,:gk), " + pick +
        " FROM " + TABLE + " t WHERE t.file_id=:fid AND t.goods_key=:gk"
        " AND (ISNULL(t.node_key,'')='' OR t.lvl IS NULL"
        "      OR (t.lvl>0 AND ISNULL(t.parent_key,'')=''))"),
        {"fid": fid, "gk": goods_key})


def push_rows(pdf_name):
    """BOR 推送用：**每道工序一行**（用户口径「加工制程和工序整套都传 ERP」）。

    ★ 2026-12-03：旧实现每个制程只取一道工序 → ERP 里丢掉同制程的其余工序。
      现在全部返回，`_bor_rows_from_ledger` 在货品内按顺序编号 fWorkSNo 1..N。
    ★ 只取有 ERP 工序码的行：`L:` 开头是本地工序（ERP 主数据里没有），不能进 fPrcCode；
      材料行（kind='material'）不推。
    """
    k = str(pdf_name or "").strip()
    if not k or not ensure_table():
        return []
    _, cond, params = _key_cond(k)
    try:
        with engine().connect() as c:
            rows = c.execute(text(
                _SELECT + " WHERE " + cond + " AND enabled=1 AND stale=0"
                " AND kind <> 'material' AND ISNULL(proc_code,'') <> ''"
                " AND ISNULL(mr_code,'') <> ''"
                " AND proc_code NOT LIKE 'L:%'"
                # 排序必须按行键（goods_key）：无 ERP 编码的行 goods_code 恒空，
                # 按它排等于没排，fWorkSNo 会随 id 漂移。
                " ORDER BY goods_key, mr_seq, seq, id"), params).mappings().all()
    except Exception as e:                                       # noqa: BLE001
        print("[bor_structure] push_rows 失败：%r" % (e,))
        return []
    return [dict(r) for r in rows]
