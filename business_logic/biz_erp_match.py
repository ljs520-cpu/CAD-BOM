# -*- coding: utf-8 -*-
"""biz_erp_match —— 用数夫通用接口(BaseFormInter/GetData)校验 BOM 的 ERP 编号是否真实存在。

为什么存在
----------
ERP 复核页（web/index.html 的「ERP复核（当前文件）」）现在只拿 BOM 的 erp_material_code
去**本地物料库**比对。但「本地库有这号 ≠ ERP 真有这号」——本地库可能脏、可能滞后。
本模块补一层**对真实 ERP 的编号存在性校验**：把 BOM 里真实的 ERP 编号塞进通用接口的
fOthWhere IN(...)，调用后取回「ERP 里确实存在的编号集合」，BOM 里不在集合中的 → 未匹配。

三类资料的接口配置（严格对齐用户给的《通用接口查询》docx）
-------------------------------------------------------
  产品资料 / 部件资料：form=POM006_FrmFoolproofRulesSet, inter=WindowsOpenGoods, 返回 fgoodscode
  工序资料          ：form=Formcommon,                inter=BOMM_PrcMst,    返回 fPrccode

编号来源（从当前 BOM 抽取，绝不凭空编）
---------------------------------------
  · 部件资料 → 各 part 的 erp_material_code（= 物料/货品编码 fgoodscode）
  · 产品资料 → 产品根装配(parent 为空)的 erp_material_code，兜底 product_prefix（总装图号）
  · 工序资料 → 各 part 的 procs/processes 名称 → 本地 app_process(process_name→process_code=fPrccode) 映射
"""
from __future__ import annotations

import re

from common import sfapi_client as sf

# 三类资料的接口配置（form_code / inter_code / 返回字段，严格对齐通用接口查询 docx）
# ★ 2026-11-06：产品与部件**共用同一套**（同 form/同 inter/同字段）→ 一次 fOthWhere 查完两边共用。
_PRODUCT_FORM, _PRODUCT_INTER, _PRODUCT_FIELD = "POM006_FrmFoolproofRulesSet", "WindowsOpenGoods", "fgoodscode"
_PART_FORM, _PART_INTER, _PART_FIELD = "POM006_FrmFoolproofRulesSet", "WindowsOpenGoods", "fgoodscode"
_PROC_FORM, _PROC_INTER, _PROC_FIELD = "Formcommon", "BOMM_PrcMst", "fPrccode"

# 通用接口固定操作人（与 docx 示例一致；sfapi_client 也会从配置兜底）
_F_USER_CODE, _F_USER_NAME = "Administrator", "System Manager"


def _unique(values):
    seen, out = set(), []
    for v in values:
        s = str(v or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _in_where(field, codes):
    """构造 fOthWhere 的 IN 子句（单引号转义为 ''）。"""
    items = ", ".join("'%s'" % c.replace("'", "''") for c in codes)
    return "%s IN (%s)" % (field, items)


# fOthWhere 的 IN 一次塞太多码会被 ERP 拒（SQL 过长/超时），分片查；单条码里带
# SQL 符号（--、;、/*）会被数夫判「非法SQL符号」→ 整条 WHERE 失败、整批码全查不到
# → 所有行被误判「未对应」。这类脏码单独挑出来，只让它自己结论未知，不连坐他人。
_CHUNK = 400
_BAD_SQL = ("--", ";", "/*", "*/")


def _split_safe(codes):
    """把待查编号拆成（可查, 脏码）两组。脏码不参与 fOthWhere，结论记「未知」。"""
    safe, bad = [], []
    for c in codes:
        s = str(c or "").strip()
        if not s:
            continue
        if any(t in s for t in _BAD_SQL):
            bad.append(s)
        else:
            safe.append(s)
    return safe, bad


def _call(form_code, inter_code, field, codes):
    """调通用接口取「已存在的编号」集合，返回 (exist_set, meta)。

    meta 透传接口调用信息，方便前端在接口不可用时把原因原样回显（不吞错）。
    ★ 2026-11-06：改分片查询并隔离脏码/失败片 —— meta["failed_codes"] 里的码
      **结论未知**（既不算存在也不算不存在），调用方据此不给「未对应」的误判。
    """
    meta = {"form_code": form_code, "inter_code": inter_code, "field": field,
            "queried": len(codes), "returned": 0, "ok": True, "message": "", "url": "",
            "chunks": 0, "failed_codes": [], "bad_codes": []}
    if not codes:
        meta["message"] = "无编号可查"
        # ★ 2026-11-06 修：正常路径返回 (exist, meta, code_type) 三值，这里旧版只返
        #   两值 → 工序段无编号可查时 check_erp_match 直接 ValueError，整个复核校验崩。
        #   空结果也必须保持同一签名（第三个是 编码→fGoodsType 映射）。
        return set(), meta, {}
    safe, bad = _split_safe(_unique(codes))
    meta["bad_codes"] = bad
    exist, failed = set(), []
    # ★ 2026-11-06：同时查 fGoodsType，区分编码是材料(2)/部件(3)/产品(1)——
    #   部件行绑了材料编码要判未对应（用户实报：长边矩形管等部件行绑了 096 材料号）。
    code_type = {}
    last_msg, last_url, last_where = "", "", ""
    any_ok = False
    for i in range(0, len(safe), _CHUNK):
        part = safe[i:i + _CHUNK]
        where = _in_where(field, part)
        last_where = where
        meta["chunks"] += 1
        r = sf.get_multi(
            [{"fInterCode": inter_code, "fReturnFields": field + ",fGoodsType",
              "fOthWhere": where, "fOrder": "", "fIfOpenCustomFld": False}],
            form_code=form_code, f_user_code=_F_USER_CODE, f_user_name=_F_USER_NAME,
        )
        last_msg = str(r.get("message") or "")
        last_url = str(r.get("url") or "")
        got = set()
        for row in (r.get("rows") or []):
            v = row.get(field.lower()) if field.lower() in row else row.get(field)
            if v is not None:
                s = str(v).strip()
                if s:
                    got.add(s)
                    gt = row.get("fgoodstype") or row.get("fGoodsType") or ""
                    code_type[s] = str(gt).strip()
        if r.get("ok"):
            exist |= got
            any_ok = True
        else:
            # 这一片的码结论未知：不并进 exist，也**不能**当成「不存在」→ 记 failed
            failed.extend(part)
    meta.update(queried=len(codes), returned=len(exist),
                # ok 只表示「有没有查出结果」：全片失败才 ok=False；
                # 部分失败仍 ok=True，由 failed_codes 精确标注哪些码未知。
                ok=(any_ok or not safe), message=last_msg,
                url=last_url, where=last_where, failed_codes=failed)
    return exist, meta, code_type



# ----------------------------------------------------------------- 抽取三类编号
def _part_codes(parts):
    """部件 ERP 编号：仅取「非根装配」行的 erp_material_code。

    parent 为空的行是产品/总装根（归入 产品资料），不在这里重复计入，避免同一货品号
    在「产品」与「部件」两栏都被检查一次。
    """
    return _unique([p.get("erp_material_code") for p in (parts or [])
                    if str(p.get("parent") or "").strip() and p.get("erp_material_code")])


def _product_codes(parts):
    """产品 ERP 编号：产品根装配(parent 为空)的 erp_material_code；无则兜底总装图号。"""
    codes = _unique([p.get("erp_material_code") for p in (parts or [])
                     if not str(p.get("parent") or "").strip() and p.get("erp_material_code")])
    if codes:
        return codes
    return _unique([p.get("product_prefix") for p in (parts or []) if p.get("product_prefix")])


def _iter_proc_names(p):
    """从一行 part 里抽出全部工序名称（兼容 procs=[{name,times}] / processes=['开料'] / 字符串）。"""
    for key in ("procs", "processes"):
        val = p.get(key)
        if isinstance(val, list):
            for x in val:
                nm = x.get("name") if isinstance(x, dict) else x
                if nm and str(nm).strip():
                    yield str(nm).strip()
        elif isinstance(val, str) and val.strip():
            for s in re.split(r"[、,，/|;；·]+", val):
                if s.strip():
                    yield s.strip()


def _name_to_proc_code(names):
    """BOM 工序名 → ERP 工序代号(fPrccode)：查本地 app_process(process_name→process_code)。

    返回 {工序名: fPrccode}。BOM 名若带工艺参数(#180)做去参数前缀兜底匹配。
    库不可用时返回 {}，由调用方把「未映射」单独标出，不假匹配。
    """
    try:
        from business_logic.biz_process import _engine
        from sqlalchemy import text
    except Exception:                                                      # noqa: BLE001
        return {}
    try:
        with _engine().connect() as c:
            rows = c.execute(text(
                "SELECT process_code, process_name FROM app_process")).mappings().all()
    except Exception:                                                      # noqa: BLE001
        return {}
    norm = {}
    for r in rows:
        code = str(r.get("process_code") or "").strip()
        nm = str(r.get("process_name") or "").strip().lower()
        if code and nm:
            norm[nm] = code
    out = {}
    for n in names:
        nl = n.strip().lower()
        if nl in norm:
            out[n] = norm[nl]
            continue
        base = re.split(r"[#]", nl)[0].strip()                            # 去 # 参数
        hit = next((norm[k] for k in norm if k.startswith(base) and len(k) >= 2), None)
        if hit:
            out[n] = hit
    return out


def _process_codes(parts):
    """工序 ERP 编号：BOM 工序名 → fPrccode（经 app_process 映射）。

    返回 (proc_rows, meta_unmapped)：
      proc_rows = [{name, code, mapped}]  —— code 为空表示本地工序库没这号，无法查 ERP
    """
    names = _unique(list(_iter_proc_names(p) for p in (parts or [])) if False else
                    [n for p in (parts or []) for n in _iter_proc_names(p)])
    if not names:
        return [], []
    pairs = _name_to_proc_code(names)
    rows = []
    for n in names:
        code = pairs.get(n, "")
        rows.append({"name": n, "code": code, "mapped": bool(code)})
    return rows, [r for r in rows if not r["mapped"]]


# ----------------------------------------------------------------- 主入口
def _section(rows, exist, code_key="code", unknown=None):
    """把编号行与 ERP 返回集合比对，算 matched/unmatched/unknown。

    ★ 2026-11-06：新增 unknown —— 接口没查成功（分片失败/脏码）的编号，
      **不能**算「未对应」（那是把接口故障说成数据有问题）。unknown 单独计数，
      前端据此显示「未知」，不误导人去重新取号。
    """
    unknown = set(unknown or ())
    out, matched, unk = [], 0, 0
    for r in rows:
        code = str(r.get(code_key, "") or "").strip()
        is_unk = bool(code) and code in unknown
        ok = bool(code) and (not is_unk) and (code in exist)
        if is_unk:
            unk += 1
        elif ok:
            matched += 1
        item = dict(r)
        item["matched"] = ok
        item["unknown"] = is_unk
        out.append(item)
    return {"rows": out, "count": len(out), "matched": matched,
            "unknown": unk, "unmatched": len(out) - matched - unk}


_ERP_DONE_STATUS = {"matched", "matched_by_name", "manual", "approved",
                    "erp_pushed", "erp_synced"}


def _is_done_row(row):
    """该行是否「已经对过」——有 ERP 编码且本地状态已是已对应/已同步。

    ★ 2026-11-23 用户口径「物料数据已经对过了，就不需要对了，IN 只放没对应过的」：
      已对应的行不再进 fOthWhere 的 IN 名单，直接按已对应展示。
    """
    code = str((row or {}).get("erp_material_code") or "").strip()
    st = str((row or {}).get("erp_match_status") or "").strip().lower()
    return bool(code) and st in _ERP_DONE_STATUS


def check_erp_match(product, parts, extra_goods_codes=None):
    """当前 BOM 的 ERP 编号匹配检查（产品 / 部件 / 工序）。

    入参 product/parts 由调用方用 _build_tree_for 准备好（本模块不碰库/不碰树构建）。
    extra_goods_codes（2026-11-04）：复核树里产品/部件行的编码。这些行没有 parts
    记录（建树时合成），编码只存在于 erp_bom_link，必须一起拿去 ERP 查，否则刚取的
    号会被单方面判成「查无此号」。
    返回 {product:{...}, part:{...}, process:{...}}，每个含 rows/count/matched/unknown/unmatched/meta。
    """
    # ★ 2026-11-23：已对应的行不参与本次校验（IN 名单只装没对应过的）
    _done = {str(p.get("erp_material_code") or "").strip()
             for p in (parts or []) if _is_done_row(p)}
    parts = [p for p in (parts or []) if not _is_done_row(p)]
    # 复核树额外传进来的编码同口径过滤：已对应的不再进 IN 名单
    extra_goods_codes = [c for c in (extra_goods_codes or [])
                         if str(c).strip() and str(c).strip() not in _done]

    part_codes = _part_codes(parts)
    prod_codes = _unique(list(_product_codes(parts)) + list(extra_goods_codes or []))
    proc_rows, proc_unmapped = _process_codes(parts)
    proc_codes = _unique([r["code"] for r in proc_rows if r["code"]])

    # ★ 2026-11-06：产品资料与部件资料**用同一个接口、同一个字段**
    #   （POM006_FrmFoolproofRulesSet / WindowsOpenGoods / fgoodscode），查两次纯属重复。
    #   合并成一次查询、两边共用结果：既省一次 HTTP，也避免「部件资料栏显示无编号可查」
    #   这种误导（本例 parts 全是根装配行，部件号都从 extra_goods_codes 进来）。
    goods_codes = _unique(list(part_codes) + list(prod_codes))
    goods_exist, goods_meta, goods_type_map = _call(_PART_FORM, _PART_INTER, _PART_FIELD, goods_codes)
    proc_exist, proc_meta, _ = _call(_PROC_FORM, _PROC_INTER, _PROC_FIELD, proc_codes)

    def _unk(meta):
        return set(meta.get("failed_codes") or []) | set(meta.get("bad_codes") or [])

    product_sec = _section([{"code": c} for c in prod_codes], goods_exist, unknown=_unk(goods_meta))
    product_sec["meta"] = goods_meta
    part_sec = _section([{"code": c} for c in part_codes], goods_exist, unknown=_unk(goods_meta))
    if _done:                       # 已对应的行不再查，但要计入「已对应」统计
        _done_only = sorted(set(_done) - set(part_codes))
        for c in _done_only:
            part_sec["rows"].append({"code": c, "matched": True, "unknown": False})
        part_sec["count"] += len(_done_only)
        part_sec["matched"] += len(_done_only)
        part_sec["unmatched"] = part_sec["count"] - part_sec["matched"] - part_sec["unknown"]
    part_sec["meta"] = goods_meta
    # 工序：先把能映射到 fPrccode 的行拿出来比对，再把「未映射」单独挂上
    proc_sec = _section(proc_rows, proc_exist, code_key="code", unknown=_unk(proc_meta))
    proc_sec["unmapped_names"] = [r["name"] for r in proc_unmapped]
    proc_sec["meta"] = proc_meta

    # ★ 2026-11-06 结构校验（用户口径「校验ERP时候也要按fGoodsType来校验」）：
    #   遍历 BOM 树，找所有「有真实子件（非工序）= 作父阶」的节点，查它们在 ERP 的
    #   fGoodsType。如果是 2（材料档），ERP 不允许作 BOM 父阶 → 报出来，提示要重新建档
    #   为部件档（fGoodsType=3）。
    struct_issues = _check_parent_goods_type(product)

    # ★ 2026-11-06：把 ERP 的 fGoodsType 映射一起透出，供 build_erp_pair_check 使用
    #   （annotate_erp_pair 靠它判「部件行绑了材料编码」）。旧版没返回，构造
    #   时又直接引用了这个名字 → NameError → 复核页恒「ERP 校验失败，暂无结论」。
    return {"product": product_sec, "part": part_sec, "process": proc_sec,
            "structure": struct_issues, "goods_type_map": goods_type_map,
            "done_codes": sorted(c for c in _done if c)}


def _check_parent_goods_type(product):
    """★ 2026-11-06：遍历 BOM 树，找「作父阶但 ERP 里是材料档(fGoodsType=2)」的节点。

    ERP 硬规则：fGoodsType=2（材料）不能作 BOM 父阶（只能当叶子子件）。
    如果本地 BOM 里某个节点有真实子件（非工序），但它的 ERP 编码在 erp_goods_info
    里是 fGoodsType=2 → 推 BOM 时 ERP 会报错/子件被上提。需要重新建档为部件档(3)。

    返回 {count, rows:[{name, code, goods_type, child_count, suggestion}]}
    """
    issues = []
    if not product:
        return {"count": 0, "rows": [], "ok": True}

    # 先收集所有「有真实子件 + 有 erp_code」的节点
    parent_nodes = []

    def _walk(nd):
        if not isinstance(nd, dict):
            return
        children = nd.get("children") or []
        real_children = [c for c in children
                         if isinstance(c, dict) and str(c.get("type") or "") != "process"]
        code = str(nd.get("erp_material_code") or "").strip()
        if real_children and code:
            parent_nodes.append({
                "name": str(nd.get("name") or "")[:64],
                "code": code,
                "child_count": len(real_children),
            })
        for c in children:
            _walk(c)

    _walk(product)
    if not parent_nodes:
        return {"count": 0, "rows": [], "ok": True}

    # 批量查 fGoodsType
    codes = [n["code"] for n in parent_nodes]
    gt_map = {}
    try:
        from sqlalchemy import text as _sql
        from common.db_common import engine as _eng
        with _eng().connect() as conn:
            for i in range(0, len(codes), 500):
                chunk = codes[i:i + 500]
                ph = ",".join(":g%d" % j for j in range(len(chunk)))
                params = {"g%d" % j: v for j, v in enumerate(chunk)}
                for r in conn.execute(_sql(
                        "SELECT fGoodsCode, fGoodsType FROM erp_goods_info "
                        "WHERE fGoodsCode IN (%s)" % ph), params).mappings():
                    gt_map[str(r["fGoodsCode"] or "").strip()] = str(r["fGoodsType"] or "").strip()
    except Exception:                                                # noqa: BLE001
        pass

    for n in parent_nodes:
        gt = gt_map.get(n["code"], "")
        if gt == "2":  # 材料档作父阶 → 问题
            issues.append({
                "name": n["name"], "code": n["code"], "goods_type": gt,
                "child_count": n["child_count"],
                "suggestion": "该节点在 ERP 是材料档(fGoodsType=2)，不能作 BOM 父阶，"
                              "需重新建档为部件档(fGoodsType=3)",
            })

    return {"count": len(issues), "rows": issues, "ok": len(issues) == 0}


def _sec_summary(s):
    meta = s.get("meta") or {}
    return {"count": s.get("count", 0), "matched": s.get("matched", 0),
            "unmatched": s.get("unmatched", 0), "unknown": s.get("unknown", 0),
            "ok": bool(meta.get("ok")), "message": str(meta.get("message") or ""),
            "unmapped_names": s.get("unmapped_names") or [],
            # ★ 2026-11-06 把 fOthWhere 的查询过程透出来（界面要能核对「判据来自接口」）：
            #   queried = 塞进 IN(...) 的编号数、returned = ERP 回传的编号数、
            #   chunks = 分片次数、failed = 结论未知的编号。
            "queried": int(meta.get("queried") or 0),
            "returned": int(meta.get("returned") or 0),
            "chunks": int(meta.get("chunks") or 0),
            "failed": len(meta.get("failed_codes") or []) + len(meta.get("bad_codes") or []),
            "where": str(meta.get("where") or "")}


def _empty_sec():
    return {"count": 0, "matched": 0, "unmatched": 0, "unknown": 0, "ok": False,
            "message": "未执行", "unmapped_names": []}


#: 最近一次 ERP 实时校验的失败原因（供上层把真因回显到界面，不吞错）。
LAST_ERROR = ""


def build_erp_pair_check(product, parts, tree_rows):
    """★ 2026-11-06：跑一次 fOthWhere 校验，产出**可 JSON 序列化**的实时判定结果
    （供贴回复核树每一行；这是复核页「加载/校验」唯一打 ERP 的入口，不再有落库快照）。

    返回 (result, res)；result = {matched/unknown 集合的 list、工序名→编号映射、
    summary、checked_at}。异常时返回 (None, None)，调用方据此不注解、不误判。

    ★ 2026-11-06 修：旧版 try 只包住 check_erp_match，后面构造结果的任一异常都会
      冒泡，被复核接口 except 吞成一句笼统的「ERP 校验失败」，界面全表「结论未知」。
      现在整段纳入保护，并把真实异常写进 LAST_ERROR 供界面显示。
    """
    global LAST_ERROR
    LAST_ERROR = ""
    try:
        return _build_erp_pair_check_impl(product, parts, tree_rows)
    except Exception as _e:                                                # noqa: BLE001
        LAST_ERROR = "%s: %s" % (type(_e).__name__, _e)
        return None, None


def _build_erp_pair_check_impl(product, parts, tree_rows):
    import datetime as _dt
    # ★ 2026-11-23：树行里「已经对过」的不再送去 ERP 查，直接并进 matched
    _done_tree = {str(r.get("erp_material_code") or "").strip()
                  for r in (tree_rows or [])
                  if _is_done_row(r)}
    _extra = [str(r.get("erp_material_code") or "").strip()
              for r in (tree_rows or [])
              if str(r.get("erp_material_code") or "").strip()
              and not _is_done_row(r)]
    res = check_erp_match(product, parts, extra_goods_codes=_extra)
    _done = set(res.get("done_codes") or []) | _done_tree
    # ★ 2026-11-06 修：goods_type_map 由 check_erp_match 透出。旧版这里引用了一个
    #   从未定义的名字 → NameError → 「🔍 校验 ERP」永远失败、全表结论未知。
    goods_type_map = dict(res.get("goods_type_map") or {})

    def _codes(sec, flag):
        return sorted({str(r.get("code") or "") for r in (sec.get("rows") or [])
                       if r.get(flag) and r.get("code")})

    # ★ 2026-11-06：工序行的 erp_op_code 来自 routing_detail（工艺路线明细表带出来的），
    #   但 check_erp_match 里 _process_codes 只从 app_process 表映射工序代号 ——
    #   app_process 没同步到的号（如 BLN1147）就漏查，被误判「未对应」。
    #   这里把 tree_rows 工序行自带的 erp_op_code 全收集起来补查一次 ERP，合并进 matched/unknown。
    extra_prc = _unique([str(r.get("erp_op_code") or "").strip()
                         for r in (tree_rows or [])
                         if str(r.get("node_type") or "") == "process"
                         and str(r.get("erp_op_code") or "").strip()])
    already = {str(r.get("code") or "") for r in (res["process"].get("rows") or [])}
    extra_prc = [c for c in extra_prc if c not in already]
    if extra_prc:
        # ★ 2026-11-06 修：_call 现在返回 (exist, meta, code_type) 三值，旧版按两值
        #   解包 → 只要工序行带 erp_op_code 就 ValueError，校验必失败。
        extra_exist, extra_meta, _ = _call(_PROC_FORM, _PROC_INTER, _PROC_FIELD, extra_prc)
        _unk = set(extra_meta.get("failed_codes") or []) | set(extra_meta.get("bad_codes") or [])
        for c in extra_prc:
            res["process"]["rows"].append({
                "name": "", "code": c, "mapped": True,
                "matched": c in extra_exist,
                "unknown": c in _unk,
            })
        # ★ 同步刷新汇总计数（旧版只改 count，summary 里 matched/unknown 恒 0）。
        _sec = res["process"]
        _sec["count"] = len(_sec["rows"])
        _sec["matched"] = sum(1 for r in _sec["rows"] if r.get("matched"))
        _sec["unknown"] = sum(1 for r in _sec["rows"] if r.get("unknown"))
        _sec["unmatched"] = _sec["count"] - _sec["matched"] - _sec["unknown"]

    result = {
        "goods_matched": _codes(res["part"], "matched") + _codes(res["product"], "matched"),
        "goods_unknown": _codes(res["part"], "unknown") + _codes(res["product"], "unknown"),
        # ★ 编码 → ERP 里的 fGoodsType（1产品/2材料/3部件）；判「部件行绑材料号」用
        "goods_type_map": goods_type_map,
        "prc_code_by_name": {str(r.get("name") or ""): str(r.get("code") or "")
                             for r in (res["process"].get("rows") or [])},
        "prc_matched": _codes(res["process"], "matched"),
        "prc_unknown": _codes(res["process"], "unknown"),
        "summary": {"product": _sec_summary(res["product"]),
                    "part": _sec_summary(res["part"]),
                    "process": _sec_summary(res["process"]),
                    # ★ 2026-11-06 结构校验：材料档作父阶的问题清单
                    "structure": res.get("structure") or {"count": 0, "rows": [], "ok": True}},
        "checked_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    # 去重（产品栏与部件栏可能查同一个号）
    result["goods_matched"] = sorted(set(result["goods_matched"]) | _done)
    result["goods_unknown"] = sorted(set(result["goods_unknown"]))
    return result, res


def annotate_erp_pair(tree_rows, result):
    """★ 把实时 ERP 校验结果贴回层级树每一行（本地只读，不发起任何 ERP 请求）。

    result=None（还没校验过 / 校验失败）→ 全部 erp_live=None、erp_pair=''
    （两档都不显示，不误判为「未对应」）。返回 (annotated_rows, summary)。
    """
    empty_sum = {"product": _empty_sec(), "part": _empty_sec(), "process": _empty_sec()}
    if not result:
        return ([{**tr, "erp_live": None, "erp_pair": ""} for tr in (tree_rows or [])],
                empty_sum)
    goods_matched = set(result.get("goods_matched") or [])
    goods_unknown = set(result.get("goods_unknown") or [])
    goods_type_map = result.get("goods_type_map") or {}
    prc_code_by_name = result.get("prc_code_by_name") or {}
    prc_matched = set(result.get("prc_matched") or [])
    prc_unknown = set(result.get("prc_unknown") or [])

    out = []
    for tr in (tree_rows or []):
        row = dict(tr)
        nt = str(row.get("node_type") or "")
        tab = str(row.get("tab") or "")
        code = str(row.get("erp_material_code") or "").strip()
        if nt == "process":
            # ★ 2026-11-06 修 bug：工序行的 name 是宿主件名，真工序名在 proc_name 里。
            #   旧版用 name 查 prc_code_by_name 必然落空 → 工序卡页全是「—」不参与对应。
            #   优先用行上已带的 erp_op_code（routing_detail 工序代号），fallback 到映射。
            nm = str(row.get("proc_name") or row.get("name") or "").strip()
            pcode = str(row.get("erp_op_code") or "").strip() \
                or str(prc_code_by_name.get(nm, "") or "")
            row["erp_live"] = (pcode in prc_matched) if pcode else None
            row["erp_live_code"] = pcode
            row["erp_pair"] = ("yes" if pcode in prc_matched
                               else "no" if (pcode and pcode not in prc_unknown)
                               else "")
        elif code:
            _hit = code in goods_matched
            # ★ 2026-11-06：部件行（tab=assembly）绑了材料编码（fGoodsType=2）→ 判未对应。
            #   用户实报：长边矩形管等部件行绑了 096 材料号，ERP 里确实存在但类型不对。
            if _hit and tab == "assembly" and goods_type_map.get(code) == "2":
                _hit = False
                row["erp_type_mismatch"] = True
            row["erp_live"] = _hit
            row["erp_pair"] = "yes" if _hit else ("no" if code not in goods_unknown else "")
        else:
            row["erp_live"] = None
            row["erp_pair"] = ""
        out.append(row)
    return out, (result.get("summary") or empty_sum)


def annotate_tree(tree_rows, product, parts):
    """把实时 ERP 校验结果注解回层级树每一行：让匹配「紧密关联」ERP 编号。

    ★ 内部走 build_erp_pair_check + annotate_erp_pair 两步（等价于旧逻辑，
      但校验结果不再落库为快照，每次都是实时查 ERP）。复核页加载即走本函数。
    """
    result, _res = build_erp_pair_check(product, parts, tree_rows)
    if result is None:
        return ([{**tr, "erp_live": None, "erp_pair": ""} for tr in (tree_rows or [])],
                {"product": _empty_sec(), "part": _empty_sec(), "process": _empty_sec()})
    return annotate_erp_pair(tree_rows, result)


