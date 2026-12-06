# -*- coding: utf-8 -*-
"""biz_erp_push_rows —— 「当前界面 ERP未对应行」用现号批量建档（GoodsInter）

为什么单独一个模块
------------------
复核页原来那两个入口都不对（2026-11-06 用户实报「点了没效果」）：

  · 「🚀 推数夫 ERP（当前文件）」走 /api/erp/push_all —— 它读的是导出目录里的
    `*_iso.json` 装配体 meta，跟**当前复核界面**毫无关系。meta 找不到就直接
    HTTP 400，前端 catch 里的 toast 又被复核弹窗盖住（toast z-index:60 < 弹窗
    10002）→ 看起来就是「点了没反应」。
  · 「➕ 批量新增到ERP」走 cad_parse_parts 全库扫 + FGData_Inter 批推 ——
    口径跟界面两档状态（fOthWhere 实时校验的 erp_pair）不一致，且 FGData_Inter
    会把材料/部件一律建成 fGoodsType=1 产品桶、丢弃 fSortCode（2026-11-05 实测）。
    该入口已按用户口径删除。

本模块的口径（用户 2026-11-06 原话）
------------------------------------
  「只把当前界面未对应 erp 的数据列出来然后批量新增，进度可查看，
    成功之后得回填状态 erp已对应」

  ① 入参 = 界面自己筛出来的行（erp_pair='no'，**有编号但 ERP 查不到**），
     编号直接用，不重新取号（重复取号 = 抢别人的号，ERP 无删除口）；
  ② 一个品号只建一次档，同号多行共用（BOM 可重复绑同一号）；
  ③ 货品类型按行的真实身份给（1产品 / 2材料 / 3部件）——
     不看 goods_sort.fgoodstype（实测反推准确率仅 45.8%）；
  ④ 建档走 GoodsInter（fGoodsType 必填 + fcflag=1 已审核 + fSortCode），
     分片 + 整批失败逐条隔离（一个坏号不连坐整批）；
  ⑤ 建完**回读** ERP 确认真的能查到，只有查到的才算「已对应」，
     然后把编号绑回解析行（cad_parse_parts + erp_bom_link）。
"""
from __future__ import annotations

from collections import OrderedDict
from typing import Callable, List, Optional

# 数夫 ERP 的货品类型（注意：与本项目 bom_tree.goods_type 的 0/1/2/3 完全不同）
ERP_TYPE_PRODUCT = "1"
ERP_TYPE_MATERIAL = "2"
ERP_TYPE_PART = "3"

_TYPE_CN = {ERP_TYPE_PRODUCT: "产品", ERP_TYPE_MATERIAL: "材料", ERP_TYPE_PART: "部件"}


def _s(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    return str(v).strip()


def goods_type_of(row: dict):
    """行 → 数夫 fGoodsType（1产品 / 2材料 / 3部件）。

    ★ 只认复核载荷的 tab（product / assembly / material），**不认**
      goods_sort.fgoodstype：ERP 的「类型」是物料所属分类，不是构件身份
      （实测拿它反推部件/材料准确率仅 45.8%，024 钢构件/096 五金在 ERP 都算
      fGoodsType=2 材料）。

    ★★ 2026-11-06（字典定稿 0项目/1产品/2材料/3部件，**10=工序**）：
      工序行返回 **None**，不是货品、绝不能建档。旧实现走兜底返回 "3"，
      于是工序名（组装/外购/无加工）会被当成部件推到 ERP 建出一堆脏号
      —— 数夫**没有删除口**，建错就永久残留。
      调用方（_stage_rows）见到 None 直接跳过并给出明确原因。
    """
    tab = _s(row.get("tab"))
    # ★ 2026-12-01：复核行已由分类规则算出 goods_type（方管=3 部件），
    #   优先采用；否则 make_type=外购 会把方管误判成材料 2，被 3.2 的
    #   「材料走 RmData」过滤掉，BTT1174 的 5 根方管永远进不了取号。
    _gt = _s(row.get("goods_type"))
    if _gt in ("1", "2", "3"):
        return _gt
    if tab == "process":
        return None                          # 工序不是货品，不建档
    if tab == "product":
        return ERP_TYPE_PRODUCT
    # ★ 2026-11-23「外购件 = 采购物料」：外购的标准件/五金（三合一、铰链、拉手…）
    #   在 BOM 树里挂在装配节点下（tab=assembly），但 ERP 里它们是买进来的材料，
    #   分类编号也是材料类（007 结构五金 / 008 铰链 / 011 拉手）。
    #   旧逻辑只认 tab → 把它们建成 fGoodsType=3 部件 + fSortCode=材料类，
    #   类型与分类互斥，ERP 直接拒（截图里的 007/008/011 三条就是这么来的）。
    #   这与取号链路 _guess_row_type 的「make_type=外购 → material」是同一口径。
    if _s(row.get("make_type")) == "外购":
        return ERP_TYPE_MATERIAL
    if tab == "material":
        return ERP_TYPE_MATERIAL
    return ERP_TYPE_PART                      # assembly / 其它结构节点按部件建


def src_type_of(row: dict) -> str:
    """来源类型：0-自制 1-外购 2-客户提供（数夫字典）。

    外购件建「外购」，其余一律自制 —— 材料默认外购（板材/五金基本都是买来的），
    这是沿用 material_save 的既有口径，不算新猜。
    """
    mt = _s(row.get("make_type"))
    if mt == "外购":
        return "1"
    if mt == "客户提供":
        return "2"
    if mt:
        return "0"                            # 自制/自产
    # make_type 缺失：材料按外购、产品/部件按自制
    return "1" if _s(row.get("tab")) == "material" else "0"


def _item_code(row):
    return _s(row.get("code") or row.get("erp_material_code"))


# ★ 2026-11-23 用户口径「物料数据已经对过了，就不需要再对了」：
#   本地状态落在这些值的行 = 已在 ERP 对应/建档过，不再回读占用、不再重复新增。
_DONE_STATUS = {"matched", "matched_by_name", "manual", "approved",
                "erp_pushed", "erp_synced"}


def needs_create(row):
    """该行是否属于「新增产品/部件」的目标行（前后端共用同一口径）。

    只收 product / assembly：
      · 无编码 → 交给后端按分类编号自动取号；
      · 有编码 → 只补建本地判定「还没在 ERP 建档」的
        erp_pair='no' / autocode / not_found / manual_missing；
      · matched / matched_by_name / manual 已在 ERP → 不重复建；
      · ambiguous 同名多号必须人工绑定 → 不拿猜的号建档。
    """
    if _s(row.get("tab")) not in ("product", "assembly"):
        return False
    status = _s(row.get("erp_status"))
    if status in ("na", "ambiguous"):
        return False
    if _item_code(row):
        return (_s(row.get("erp_pair")) == "no"
                or status in ("autocode", "not_found", "manual_missing"))
    return True


def _net_of(row):
    """复核行 → (净长, 净宽, 净高)，mm。走唯一入口 common/net_dims.net_dims。

    复核载荷行上已带 nl/nw/nh（web_api 现算，含 ERP 主档/规格解析两条来源），
    net_dims 见到这些键就直接返回，不会再拿 spec 重算。
    """
    try:
        from common.net_dims import net_dims as _nd
        return tuple(_nd(row))
    except Exception:                                            # noqa: BLE001
        return (0, 0, 0)


def _stage_rows(rows, dry_run, auto_code=False, allow_no_code=False):
    """① 校验 + ② 按品号去重 → (groups, skipped)。

    allow_no_code=True：品号还空着也照样分组（auto_code 的「逐条取号→占号」要用，
    取号在建档前一步才发生）。此时无号行按「物料身份」分组，同物料多实例仍只建一个。

    groups: OrderedDict{code: {"code","name","spec","sort_code","goods_type",
                               "src_type","uids":[...]}} / 无号时 key 为 "@身份"
    skipped: [{"uid","name","code","reason"}]
    """
    groups: "OrderedDict[str, dict]" = OrderedDict()
    skipped: List[dict] = []
    for r in (rows or []):
        uid = _s(r.get("uid") or r.get("fid") or r.get("seq"))
        nm = _s(r.get("name"))
        code = _item_code(r)
        sc = _s(r.get("sort_code"))
        # ★★ 2026-11-06（字典 10=工序）：工序行不是货品，一个都不能建档。
        #   必须在「无名称/无编码/缺分类」之前拦 —— 否则工序行会先被别的分支
        #   以更含糊的理由拒掉，或者有编码时被当部件建成脏号（ERP 无删除口）。
        _gt = goods_type_of(r)
        if _gt is None:
            skipped.append({"uid": uid, "name": nm, "code": code,
                            "reason": "工序行（goods_type=10），不是货品，不建档"})
            continue
        if not nm:
            skipped.append({"uid": uid, "name": "", "code": code, "reason": "无名称，不建档"})
            continue
        if not code and not allow_no_code:
            reason = ("缺分类编号，无法自动取号" if auto_code and not sc
                      else "自动取号失败（分类未配编码规则或 ERP 未返回编号）"
                      if auto_code else
                      "没有 ERP 编码（先在复核页取号）")
            skipped.append({"uid": uid, "name": nm, "code": "",
                            "reason": reason})
            continue
        # ★ 2026-11-23：已有品号的行（上次已建成）缺分类编号也照样成组 —— 它不需要
        #   取号，只需在推之前问 ERP「这号还在不在」；旧逻辑一律按缺分类拒掉，
        #   页面上就多出「跳过：柜体/门板组件」这种假失败（号其实早就建好了）。
        if not sc and not code:
            skipped.append({"uid": uid, "name": nm, "code": code,
                            "reason": "缺分类编号（fSortCode 必填），不猜"})
            continue
        _gkey = code or ("@" + _row_identity(r))
        g = groups.get(_gkey)
        if g is None:
            # ★ 2026-11-07 净尺寸随组带上（推 ERP 报文 fnl/fnw/fnh）：
            #   复核载荷每行已带 nl/nw/nh（web_api._erp_review_payload 现算），
            #   这里原样传下去 —— 组报文时不再靠 spec 重算，人工改过的值不会被冲掉。
            _d = _net_of(r)
            g = {"code": code, "name": nm, "spec": _s(r.get("spec")),
                 "sort_code": sc, "goods_type": _gt,
                 "src_type": src_type_of(r), "uids": [],
                 # tab / make_type 也带上：net_dims 判「外购材料 vs 自制件」要靠它们
                 "tab": _s(r.get("tab")), "make_type": _s(r.get("make_type")),
                 "erp_material_code": _s(r.get("erp_material_code")),
                 # ★ 2026-12-02 补缺口勾选的「是否类货品」随组带给建档报文
                 "fIfCategory": _s(r.get("fIfCategory")),
                 "net_l": _d[0], "net_w": _d[1], "net_h": _d[2]}
            groups[_gkey] = g
        else:
            # 同号多行：名称取第一个（品号唯一，名称以先到为准），行全部记上
            # —— BOM 行可重复绑同一号，不能因为名字写法不同就漏绑。
            if g["spec"] == "" and _s(r.get("spec")):
                g["spec"] = _s(r.get("spec"))
            # 净尺寸同理：先到的行全 0 时用后面有值的行补（不给 ERP 发空尺寸）
            if not any(g.get(k) for k in ("net_l", "net_w", "net_h")):
                _d = _net_of(r)
                if any(_d):
                    g["net_l"], g["net_w"], g["net_h"] = _d[0], _d[1], _d[2]
            if not _s(g.get("fIfCategory")) and _s(r.get("fIfCategory")):
                g["fIfCategory"] = _s(r.get("fIfCategory"))
        if uid:
            g["uids"].append(uid)
    return groups, skipped


def _row_identity(row):
    """同物料多实例的身份键：一个货品只取一个号（数量由 BOM 表达）。"""
    pn = _s(row.get("part_no"))
    nm = _s(row.get("name"))
    if pn:
        return "p|" + pn.upper() + "|" + nm.upper()
    if nm:
        return "n|" + nm.upper() + "|" + _s(row.get("spec")).upper()
    return "u|" + _s(row.get("uid") or row.get("fid") or row.get("seq"))


def _take_one_code(sort_code, used=None):
    """取 **1 个未被占用**的品号（按分类编号）。返回 (code, message)。

    ★ 逐条取号是硬要求（用户 2026-11-23 口径）：数夫 GetAutoCodeValue 只是「报该分类
      下一个可用号」，号要等 GoodsInter 建档成功才真正被占。批量先取 N 个号再统一建档，
      同分类的 N 个货品会拿到同一个号、或者拿到 ERP 里并不存在的号（回读查不到）。
      所以顺序必须是：取一个号 → 立刻建档占号 → 再取下一个号。

    ★★ 2026-11-23 实测补充（不改上面的口径，只是把数夫的实际行为补齐）：
      GetAutoCodeValue 对**同一分类恒返回同一个号** —— TY01 连取 5 次都是 BLNBJ003，
      流水并不会因为「取号」而推进（只在 ERP 界面手工建档时才推进）。
      因此照搬「取号即用」会让 12 个同分类部件全撞同一个号（本次实测 7 块板件
      全部拿到 BLNBJ003）。正确做法是：取到的号若**本次已用过**或**ERP 里已被占用**，
      就在本地按号段 +1 顺延，直到回读确认空闲；回读不可信（两源都查不到真值）时
      **拒绝发号**，宁可这行失败也不去抢别人的号（见 2026-11-07 串码事故注释）。
    """
    from business_logic import biz_erp_autocode as _ac
    from business_logic import biz_erp_material_save as _ms
    used = used if used is not None else set()
    d = {k: "" for k in getattr(_ac, "DATA_KEYS", ())}
    d.update({"SortCode": _s(sort_code), "NL": 0, "NW": 0, "NH": 0, "fID": "one"})
    try:
        r = _ac.post_autocode([d])
    except Exception as e:                                        # noqa: BLE001
        return "", "%s: %s" % (type(e).__name__, e)
    code, msg = _s((r.get("codes") or {}).get("one")), _s(r.get("message"))
    if not code:
        return "", (msg or "ERP 未返回编号")

    for _ in range(60):
        if code not in used:
            try:
                ex, trust = _ms.code_exists2([code])
            except Exception as e:                                # noqa: BLE001
                return "", ("回读 ERP 占用状态失败（%s: %s），不敢发号"
                            % (type(e).__name__, str(e)[:80]))
            # 已知被占用（活接口或本地缓存任一命中）→ 不论 trust 都顺延，
            # 这类号绝不能拿去改老档案。
            if code in (ex or {}):
                pass
            elif not trust:
                return "", "回读 ERP 占用状态不可信，不敢发号（避免抢号）"
            else:
                return code, msg
        nxt = _s(_ms.next_seq_code(code))
        if not nxt or nxt == code:
            return "", "号段无法顺延（%s），该分类编码规则末段不是数字" % code
        code = nxt
    return "", "号段顺延 60 次仍被占用，停止发号"


def _resolve_sort_codes(rows, log=None):
    """给缺编码的产品/部件/外购件逐行定「分类编号」（只解析，不调 ERP、不占号）。

    ★ 2026-11-23 实报「1 个产品 12 个部件，只建了 3 个」的真因：
      图纸解析写进 cad_parse_parts.sort_code 的常是**类型根**（Pt Sort）或空，
      旧代码直接拿它发号 → GetAutoCodeValue 返回 404「[Pt Sort]不存在编码规则」
      → 7 块板件全灭，只剩 3 个带真分类号（007/008/011）的五金建了档。
      这里统一走 resolve_sort_code：类型根 / 与行身份类型不符的分类视为无效，
      只按名称匹配 ERP 现有类别；真解析不到的行**带着原因**进 skipped，
      界面能看到「为什么这行没建」，不再静默掉一半。

    返回 (rows_with_sort_code, meta)；meta={"resolved","unresolved","sources"}。
    """
    from business_logic import biz_erp_autocode as _ac
    try:
        idx = _ac.sort_index()
    except Exception as e:                                        # noqa: BLE001
        if log:
            log("⚠ 类别表不可用，无法解析分类编号：%s" % e)
        return rows, {"resolved": 0, "unresolved": 0, "sources": {},
                      "message": "类别表不可用：%s" % e}
    meta = {"resolved": 0, "unresolved": 0, "sources": {}, "message": ""}
    out = []
    for r in (rows or []):
        row = r
        if (goods_type_of(r) is not None and not _item_code(r)
                and _s(r.get("tab")) in ("product", "assembly")):
            code, src, note = _ac.resolve_sort_code(r, idx, fallback=True)
            if code:
                row = dict(r)
                row["sort_code"] = code
                meta["resolved"] += 1
                meta["sources"][src or "?"] = meta["sources"].get(src or "?", 0) + 1
                if log and src != "行内":
                    log("🧭 %s → 分类 %s（%s）%s" % (_s(r.get("name")), code, src,
                                                  ("｜" + note) if note else ""))
            else:
                meta["unresolved"] += 1
                if log:
                    log("⚠ %s：解析不到分类编号 —— %s" % (_s(r.get("name")), note or "无分类编号"))
        out.append(row)
    meta["message"] = ("解析出分类编号 %d 行（%s）"
                       % (meta["resolved"],
                          "、".join("%s %d" % (k, v) for k, v in meta["sources"].items()) or "-"))
    return out, meta


def push_rows(rows, dry_run=False, key="", cfg=None,
              progress: Optional[Callable] = None,
              log: Optional[Callable] = None,
              bind=True, verify=True, auto_code=False, only_product_part=False,
              only_needs_create=False):
    """把「ERP未对应」的行用现号批量建档到 ERP（GoodsInter）。

    Args:
        rows:  复核载荷里筛出来的行（至少带 name / code / sort_code / tab）。
        dry_run: True 只组报文、不真发 ERP、不写库。
        key:   当前文件 key（用来把品号绑回解析行；空则不绑）。
        progress / log: 进度回调（pct, stage）与日志回调（str）。
        bind:  建成的行是否把编号绑回本地（cad_parse_parts + erp_bom_link）。
        verify: 是否回读 ERP 确认（关掉就只认 ERP 的 Succeed）。
        auto_code: True = 缺编码的产品/部件按分类编号自动取号后再建档。
        only_product_part: True = 只新增产品/部件，材料行显式跳过。
        only_needs_create: True = 后端再按 needs_create 过滤（前端只负责渲染候选）。

    Returns:
        {ok, dry_run, stats, items, row_codes, yes_uids, fail_uids, skip_uids, message}
    """
    def _p(pct, stage):
        if progress:
            try:
                progress(int(pct), str(stage))
            except Exception:                                     # noqa: BLE001
                pass

    def _log(msg):
        if log:
            try:
                log(str(msg))
            except Exception:                                     # noqa: BLE001
                pass

    from business_logic import biz_erp_material_save as msave

    cfg = cfg if cfg is not None else msave.material_save_cfg()
    original_rows = list(rows or [])
    work_rows, pre_skipped = original_rows, []
    if only_product_part:
        work_rows = []
        for r in original_rows:
            if _s(r.get("tab")) not in ("product", "assembly"):
                pre_skipped.append({
                    "uid": _s(r.get("uid") or r.get("fid") or r.get("seq")),
                    "name": _s(r.get("name")), "code": _item_code(r),
                    "reason": "只新增产品/部件，材料/工序行不建档"})
            else:
                work_rows.append(r)
    if only_needs_create:
        _need, _keep = [], []
        for r in work_rows:
            if needs_create(r):
                _keep.append(r)
            else:
                _need.append({
                    "uid": _s(r.get("uid") or r.get("fid") or r.get("seq")),
                    "name": _s(r.get("name")), "code": _item_code(r),
                    "reason": "已在 ERP 对应或不需补建（%s）"
                              % (_s(r.get("erp_status")) or "无状态")})
        pre_skipped.extend(_need)
        work_rows = _keep
    auto_meta = {"requested": 0, "coded": 0, "unique": 0, "failed": 0,
                 "resolved": 0, "unresolved": 0, "sources": {},
                 "message": "未启用自动取号"}
    if auto_code:
        # ① 先把每行的「分类编号」解析出来（本地规则，不调 ERP、不占号）。
        work_rows, auto_meta = _resolve_sort_codes(work_rows, log=_log)
        _log("🧾 %s" % (auto_meta.get("message") or ""))
    # auto_code 时品号到「逐条取号」那一步才产生 → 分组允许暂时没有品号
    groups, skipped = _stage_rows(work_rows, dry_run, auto_code=auto_code,
                                  allow_no_code=auto_code)
    skipped = pre_skipped + skipped
    # row_codes 在串行取号之后再建（那时 groups 才有 code）

    row_codes = {}   # 串行取号后按 groups 的最终 code 回填（dict 引用，后面 fill 就不用重建 out）
    out = {"ok": True, "dry_run": bool(dry_run), "auto": auto_meta,
           "stats": {"rows": len(original_rows), "unique": len(groups),
                     "pushed": 0, "failed": 0, "verified": 0, "skipped": len(skipped),
                     "yes_rows": 0, "fail_rows": 0,
                     "resolved": int(auto_meta.get("resolved") or 0),
                     "unresolved": int(auto_meta.get("unresolved") or 0),
                     "autocoded": int(auto_meta.get("coded") or 0),
                     "autofailed": int(auto_meta.get("failed") or 0)},
           "items": [], "row_codes": row_codes,
           "yes_uids": [], "fail_uids": [], "skip_uids": [s["uid"] for s in skipped],
           "retry_rows": [],
           "skipped": skipped[:200], "bind": None, "message": ""}

    if not groups:
        out["ok"] = False
        out["message"] = ("没有可建档的行（%d 行被跳过：缺名称/缺编码/缺分类编号）"
                          % len(skipped)) if skipped else "没有待建档的行"
        return out

    _p(5, "校验 %d 行 → 按品号归并成 %d 个货品" % (len(original_rows), len(groups)))

    # ---- ③ 组报文 + ④ 建档 ----
    def _build(g):
        """按组组一条 GoodsInter 报文（品号取自 g["code"]）。"""
        _args = {"name": g["name"], "spec": g["spec"], "sort_code": g["sort_code"],
                 "src_type": g["src_type"],
                 # tab / make_type / 品号：net_dims 判「外购材料 vs 自制件」要用
                 "tab": g.get("tab"), "make_type": g.get("make_type"),
                 "erp_material_code": g.get("erp_material_code"),
                 # 补缺口勾的「是否类货品」（空=不发，ERP 用默认）
                 "fIfCategory": g.get("fIfCategory")}
        # ★ 净尺寸随行传：有值就直接用，不再拿 spec 重算（人工改过的值不会被冲掉）。
        #   全 0 时**不塞键**（而不是塞 0）：塞 0 等于告诉 net_dims「已有真值 0」，
        #   会挡掉它按 make_type/品号去查 ERP 主档的兜底路径。
        _gl, _gw, _gh = g.get("net_l"), g.get("net_w"), g.get("net_h")
        if any((_gl, _gw, _gh)):
            _args.update({"net_l": _gl, "net_w": _gw, "net_h": _gh})
        return msave.inter_item(_args, g["code"], goods_type=g["goods_type"])

    items, order, bad_build = [], [], []
    post = {"failed": [], "message": ""}

    if dry_run:
        out["items"] = [{"code": g["code"] or "", "name": g["name"],
                         "goods_type": g["goods_type"],
                         "type_cn": _TYPE_CN.get(g["goods_type"], "?"),
                         "sort_code": g["sort_code"], "rows": len(g["uids"]),
                         "status": "dry_run"} for g in groups.values()]
        out["stats"]["pushed"] = 0
        out["message"] = ("预览：%d 个货品待建档（%d 行）%s，未调用 ERP、未写库"
                          % (len(groups), len(rows or []),
                             "，品号逐条取号并立刻建档占号" if auto_code else "，用现号"))
        _p(100, "dry-run 预览完成")
        return out

    # 推 ERP 前快速探活：外部不可达时数秒内失败，避免逐条/分片逐个等满超时。
    from common import sfapi_client as _sf
    try:
        _sf.ensure_reachable()
    except Exception as e:                                        # noqa: BLE001
        out["ok"] = False
        out["message"] = "ERP 不可达，未建档：%s" % e
        _p(100, "ERP 不可达")
        return out

    if auto_code:
        # ---- ④ 逐条：取号 → 立刻建档占号 → 再取下一个号 ----
        # ★ 用户口径（2026-11-23）：「先获取编号，新增到 ERP 进行占号，再重新获取编号再新增。
        #   数夫 GetAutoCodeValue 只报「该分类下一个号」，号在建档成功后才被占 → 同分类的
        #   N 个货品必须先逐个占号，否则会拿同一个号 / 拿到 ERP 里不存在的号。
        total = len(groups)
        abort = ""
        used_codes = set()          # 本次运行已发出的号（含建档失败的）→ 同分类不再重复取
        pre_exist = 0               # 行上已有品号且 ERP 里确实存在的组（不重复新增）
        _p(15, "逐条取号 → 建档占号（%d 个货品）…" % total)
        _log("🔁 逐条取号：取 1 个号 → 建档占号 → 再取下一个（同分类不会拿同一个号）")
        for i, g in enumerate(groups.values(), 1):
            if abort:
                g["_fail"] = abort
                continue
            # ★ 2026-11-23：行上已有品号（上次已建成并绑回）→ 先问 ERP 是否真的存在，
            #   存在就不再取号、不再新增，否则每点一次「新增产品/部件」都会给同一行
            #   再建一个货品（复核页状态是 autocode、物料库还没同步，needs_create 认不出）。
            #   回读不可信时不跳过（宁可多建一次，也不要漏建把号白占）。
            _pre = _s(g.get("code"))
            if _pre and _pre not in used_codes:
                # ★ 2026-11-23 用户口径「已经对过的不用再对」：本地状态已是已对应/已同步
                #   的行直接判「已在 ERP 建档」，不再调 code_exists2 回读一遍。
                if _s(g.get("erp_match_status") or g.get("status")).lower() in _DONE_STATUS:
                    pre_exist += 1
                    used_codes.add(_pre)
                    _log("⏭ %s 品号 %s 已对应 → 跳过新增（不再回读）" % (g["name"], _pre))
                    continue
                try:
                    _had, _trust = msave.code_exists2([_pre], cfg=cfg)
                except Exception:                                 # noqa: BLE001
                    _had, _trust = {}, False
                if (_had or {}).get(_pre):
                    pre_exist += 1
                    used_codes.add(_pre)
                    _log("⏭ %s 品号 %s 已在 ERP 建档 → 跳过新增" % (g["name"], _pre))
                    continue
                if not _trust:
                    g["_fail"] = ("已有品号 %s 但 ERP 占用回读不可信，无法确认是否已建档"
                                  "（本次不重取号，避免建重码）" % _pre)
                    _log("❌ %s %s" % (g["name"], g["_fail"]))
                    continue
                if not g.get("sort_code"):
                    g["_fail"] = ("已有品号 %s 但 ERP 回读不到，且缺分类编号，无法补建"
                                  "（先在复核页补类别）" % _pre)
                    _log("❌ %s %s" % (g["name"], g["_fail"]))
                    continue
            # ★ 2026-11-23：占号防线补强（test002 左侧板缺码的兜底）。
            #   即使取号前的占用回读漏掉了老号（活接口抖动 / 单源误信），
            #   GoodsInter 若以「已存在/已被使用」拒绝，就把该号记入 used_codes，
            #   立刻顺延取下一个号重试，不让整行永久缺码。最多重试 3 个号。
            _attempt = 0
            while True:
                _attempt += 1
                code, msg = _take_one_code(g["sort_code"], used_codes)
                if not code:
                    g["_fail"] = ("取号失败（分类 %s）：%s"
                                  % (g["sort_code"] or "-", msg or "ERP 未返回编号"))
                    _log("❌ %s：%s" % (g["name"], g["_fail"]))
                    break
                g["code"] = code
                used_codes.add(code)     # 建档失败也留着占位：同分类下一条要顺延到新号，不能重撞
                auto_meta["coded"] = int(auto_meta.get("coded") or 0) + 1
                try:
                    it = _build(g)
                except Exception as e:                            # noqa: BLE001
                    g["_fail"] = "组报文失败：%s" % e
                    _log("❌ %s %s：%s" % (code, g["name"], g["_fail"]))
                    break
                _log("🔢 %s → 取号 %s（分类 %s）→ 推 GoodsInter：%s  type=%s(%s)"
                     % (g["name"], code, g["sort_code"], it["fGoodsName"],
                        it["fGoodsType"], _TYPE_CN.get(it["fGoodsType"], "?")))
                _p(15 + int(60 * i / total), "取号→建档 %d/%d：%s" % (i, total, g["name"]))
                one = msave.post_inter([it], cfg=cfg)
                if not one.get("failed"):
                    items.append(it)
                    order.append(g)
                    _log("✅ 已建档占号 %s %s" % (code, g["name"]))
                    break
                reason = (_s((one.get("failed") or [{}])[0].get("reason"))
                          or _s(one.get("message")))
                # 这个号是否其实已存在（旧回读漏判）？是则顺延重试，不是则按业务失败处理。
                _conflict = any(k in reason for k in
                                ("已存在", "已被", "重复", "占用", "在库表使用"))
                if not _conflict:
                    try:
                        _ex2, _tr2 = msave.code_exists2([code], cfg=cfg)
                        _conflict = bool(_tr2 and (_ex2 or {}).get(code))
                    except Exception:                             # noqa: BLE001
                        _conflict = False
                if _conflict and _attempt < 3:
                    _log("↻ %s 的 %s 已被占用（%s）→ 顺延重取下一个号"
                         % (g["name"], code, reason[:80]))
                    continue
                g["_fail"] = reason
                _log("❌ %s %s 被 ERP 拒绝：%s" % (code, g["name"], reason[:160]))
                if ("401" in reason) or ("认证" in reason):
                    abort = "ERP 认证失败（401），剩余 %d 个货品未处理" % (total - i)
                    _log("⛔ " + abort)
                break
        auto_meta["requested"] = total
        auto_meta["unique"] = len(items)
        auto_meta["failed"] = total - len(items)
        # ★ 2026-11-23：逐条取号路径累计值要回写 stats。旧实现 stats["autocoded"]
        #   在 out 初始化时快照为 0，循环里只加 auto_meta["coded"] → 界面永远显示
        #   「自动取号 0」，即使实际建了十几个（本次 test002 即如此）。
        out["stats"]["autocoded"] = int(auto_meta.get("coded") or 0)
        out["stats"]["autofailed"] = int(auto_meta.get("failed") or 0)
        out["stats"]["resolved"] = int(auto_meta.get("resolved") or 0)
        out["stats"]["unresolved"] = int(auto_meta.get("unresolved") or 0)
        if pre_exist:
            auto_meta["pre_exist"] = pre_exist
            _log("⏭ %d 个货品在 ERP 已存在，本次未重复新增" % pre_exist)
    else:
        # ---- 现号批量建档（原有路径，行为不变）----
        for g in groups.values():
            try:
                it = _build(g)
            except Exception as e:                                # noqa: BLE001
                bad_build.append({"uid": (g["uids"] or [""])[0], "name": g["name"],
                                  "code": g["code"], "reason": "组报文失败：%s" % e})
                continue
            items.append(it)
            order.append(g)
            _log("📦 待建档 %s  %s  type=%s(%s)  sort=%s"
                 % (it["fGoodsCode"], it["fGoodsName"],
                    it["fGoodsType"], _TYPE_CN.get(it["fGoodsType"], "?"),
                    it["fSortCode"]))

        out["skipped"].extend(bad_build)
        out["skip_uids"].extend([b["uid"] for b in bad_build])
        out["stats"]["skipped"] += len(bad_build)

        if not items:
            out["ok"] = False
            out["message"] = "组报文全部失败：%s" % (bad_build[0]["reason"] if bad_build else "?")
            return out

        _p(20, "推 GoodsInter 建档（%d 个货品）…" % len(items))
        post = msave.post_inter(items, cfg=cfg)
        for f in (post.get("failed") or []):
            _log("❌ %s %s 被 ERP 拒绝：%s"
                 % (_s(f.get("code")), _s(f.get("name")), _s(f.get("reason"))[:160]))
        _log("📨 ERP 返回：%s" % _s(post.get("message"))[:200])

    failed_codes = {_s(f.get("code")) for f in (post.get("failed") or []) if _s(f.get("code"))}
    ok_groups = [g for g in groups.values()
                 if g.get("code") and not g.get("_fail") and g["code"] not in failed_codes]
    out["stats"]["pushed"] = len(ok_groups)
    out["stats"]["failed"] = len([g for g in groups.values()
                                  if g.get("_fail") or not g.get("code")
                                  or g["code"] in failed_codes])

    # ---- ⑤ 回读确认（只有 ERP 真能查到才算「已对应」）----
    verified = set()
    if verify and ok_groups:
        _p(60, "回读 ERP 确认这 %d 个品号…" % len(ok_groups))
        v = msave.verify_codes([g["code"] for g in ok_groups], cfg=cfg)
        verified = set(v.get("found") or [])
        _log("🔎 回读：%s" % _s(v.get("message"))[:200])
    elif ok_groups:
        verified = {g["code"] for g in ok_groups}

    items_out, yes_uids, fail_uids = [], [], []
    _by_uid = {_s(r.get("uid") or r.get("fid") or r.get("seq")): r
               for r in (work_rows or [])}
    _retry_seen = set()
    for g in groups.values():
        _f = _s(g.get("_fail"))
        fail = bool(_f) or (g["code"] in failed_codes) or not g.get("code")
        ok = (not fail) and (g["code"] in verified)
        st = "failed" if fail else ("verified" if ok else "unverified")
        reason = _f[:200]
        if fail and not _f:
            for f in (post.get("failed") or []):
                if _s(f.get("code")) == g["code"]:
                    reason = _s(f.get("reason"))[:200]
                    break
            if not reason:
                reason = "未取得品号（分类 %s）" % (g["sort_code"] or "-")
        elif not ok:
            reason = "ERP 已接收但回读查不到（可能未审核/未生效），刷新复核页再确认"
        items_out.append({"code": g.get("code") or "", "name": g["name"],
                          "goods_type": g["goods_type"],
                          "type_cn": _TYPE_CN.get(g["goods_type"], "?"),
                          "sort_code": g["sort_code"], "rows": len(g["uids"]),
                          "status": st, "reason": reason})
        if st == "failed":
            # ★ 2026-12-01：一次点击内的失败重试只重发**明确失败**的行；
            #   unverified 是 ERP 已接收但回读未生效，不能当失败重复取号。
            for u in (g["uids"] or []):
                u = _s(u)
                if u and u not in _retry_seen and u in _by_uid:
                    _retry_seen.add(u)
                    out["retry_rows"].append(_by_uid[u])
        (yes_uids if ok else fail_uids).extend(g["uids"])

    out["items"] = items_out
    out["yes_uids"] = yes_uids
    out["fail_uids"] = fail_uids
    # 品号是串行阶段才产生的 → 现在按 groups 的最终 code 建 row_codes（uid → 品号）
    row_codes.clear()
    for g in groups.values():
        if not g.get("code"):
            continue
        for u in g["uids"]:
            row_codes[u] = g["code"]
    # 回填给前端的逐行结果：哪些树行已经拿到 ERP 品号、变成「已对应」。
    # 前端只按 seq 贴回，不再自己用 okCodes.has(code) 判状态。
    _yes = {_s(u) for u in yes_uids}
    _upd = []
    for r in (work_rows or []):
        _u = _s(r.get("uid") or r.get("fid") or r.get("seq"))
        if _u not in _yes:
            continue
        _code = _s(row_codes.get(_u) or _item_code(r))
        if not _code:
            continue
        _upd.append({"seq": r.get("seq"), "uid": _u,
                     "erp_material_code": _code, "erp_live": True,
                     "erp_pair": "yes", "was_pair": _s(r.get("erp_pair"))})
    out["row_updates"] = _upd
    out["stats"]["verified"] = len(verified & {g["code"] for g in order})
    out["stats"]["yes_rows"] = len(yes_uids)
    out["stats"]["fail_rows"] = len(fail_uids)

    # ---- ⑥ 绑回本地（品号绑到解析行，刷新后仍在）----
    if bind and ok_groups and key:
        _p(85, "把品号绑回解析行…")
        # ★ 2026-11-23 修复（「建档成功但回填 0 条」）：旧实现按行上**已有的**品号
        #   去反查组（by_code.get(_item_code(r))），而要回填的正是这些行为空的品号 →
        #   永远匹配不上，persist_codes 收到空 writes，报「没有可写入的编号」，
        #   于是页面上刚建好的 6 个货品仍显示「待建档」，再点一次就会重复建档。
        #   改为按组走：g["uids"] 是 _stage_rows 分组时的行标识（uid/fid/seq），
        #   用同一套算法建 uid→行 的索引，把 g["code"] 绑到组内每一行。
        by_uid = {}
        for r in (work_rows or []):
            by_uid[_s(r.get("uid") or r.get("fid") or r.get("seq"))] = r
        writes, link_writes = [], []
        seen_idx, seen_tk = set(), set()
        for g in ok_groups:
            code, sc = g["code"], g["sort_code"]
            if code not in verified:
                continue
            for u in (g["uids"] or []):
                r = by_uid.get(_s(u))
                if not r:
                    continue
                pi = r.get("part_idx")
                if pi is not None:
                    try:
                        pi = int(pi)
                    except (TypeError, ValueError):
                        pi = None
                    if pi is not None and pi not in seen_idx:
                        seen_idx.add(pi)
                        writes.append({"index": pi, "code": code, "sort_code": sc})
                tk = _s(r.get("tree_key"))
                if tk and tk not in seen_tk:
                    seen_tk.add(tk)
                    link_writes.append({"tree_key": tk, "code": code, "sort_code": sc,
                                        "name": _s(r.get("name")),
                                        "part_no": _s(r.get("part_no")),
                                        "seq": r.get("seq")})
        try:
            from business_logic import biz_erp_autocode as _ac
            # ★ 2026-11-23：这里必须写 approved，而不是 autocode。
            #   本分支只在 ERP 回读确认后才进来，而 GoodsInter 建档统一 fcflag=1（已审核）；
            #   旧代码继续写 autocode → 复核页永远显示「已取号·待建档」，用户实报
            #   「状态应该是已审核」。approved 仍属于本系统锁定号，不会按名称重新匹配，
            #   但复核载荷会把它渲染成「✓ 已审核」并停止再当补建候选。
            pr = (_ac.persist_codes(key, writes, link_writes=link_writes,
                                    note="复核页推数夫ERP建档（GoodsInter）",
                                    match_status="approved")
                  if link_writes else _ac.persist_codes(
                      key, writes, note="复核页推数夫ERP建档（GoodsInter）",
                      match_status="approved"))
            out["bind"] = {"ok": bool((pr or {}).get("ok", True)),
                           "written": int((pr or {}).get("written") or 0),
                           "link_written": int((pr or {}).get("link_written") or 0),
                           "msg": _s((pr or {}).get("msg"))[:200]}
            _log("🔗 绑定：%s" % (out["bind"]["msg"] or "已写入"))
        except Exception as e:                                    # noqa: BLE001
            out["bind"] = {"ok": False, "written": 0, "link_written": 0,
                           "msg": "%s: %s" % (type(e).__name__, e)}
            _log("⚠ 绑定失败（不影响 ERP 侧建档）：%s" % out["bind"]["msg"])

    s = out["stats"]
    # ★ 2026-12-01：部分失败不能报 ok=true。旧口径只要有一个建成就算成功，
     #   调用方 gap_process_all 因此 errors=[]，用户看到「已处理」但仍留缺口。
    out["ok"] = bool(s["verified"] or s["pushed"]) and not s["failed"]
    _pe = int(auto_meta.get("pre_exist") or 0)
    if auto_code and _pe and not s["pushed"] - _pe:
        # 全是「已在 ERP」→ 说明没有新建任何货品，别报「建档 11/11」让人以为又建了一遍
        out["message"] = ("无需新增：%d 个货品在 ERP 已有品号并回读命中（本次新建 0 个）"
                          "· 行数 %d · 跳过 %d" % (_pe, s["rows"], s["skipped"]))
    else:
        out["message"] = ("建档 %d/%d 个货品（%d 行）· 回读确认 %d · 失败 %d · 跳过 %d%s%s"
                          % (s["pushed"] - _pe if auto_code else s["pushed"],
                             s["unique"], s["rows"], s["verified"],
                             s["failed"], s["skipped"],
                             (" · 已在 ERP 跳过新增 %d" % _pe) if _pe else "",
                             (" · 自动取号 %d" % s["autocoded"]) if auto_code else ""))
    _p(100, "完成")
    return out


__all__ = ["push_rows", "goods_type_of", "src_type_of", "needs_create"]
