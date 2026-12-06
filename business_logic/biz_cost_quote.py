# -*- coding: utf-8 -*-
"""报价落库（quote）——把「算出来的价」真正写进数据库，形成闭环。

背景（为什么要这个模块）
------------------------
改造前，报价是**读时算**：`/api/valuation/{key}` 每次请求都跑一遍 build_tree，
结果用完即弃，库里一张金额表都没有。后果是：
  · 历史报价不可追溯（上周报了多少？不知道）；
  · 改价前后无法对比（单价调完，总价差多少？不知道）；
  · 没有版本留痕，也没法和「图纸状态」联动。

现在补上这一环：
  · 两张表 quote_result（总价）+ quote_result_part（明细快照）；
  · 一个动作 `save_quote(key)`：算一次价 → 覆盖写当前价 → 明细快照整体替换；
  · 与状态机联动：已确认后金额冻结；状态回退时把金额标记为「待重算」。

**触发点（必须接在四个动作后面，否则闭环是假的）**：
  1. BOM 保存成功（部件/工序/数量变了）
  2. 主数据改价成功（单价/换算/工时变了）
  3. 费用比例变更（费率变了）
  4. 缺口确认通过（状态推进到已确认）
  另：界面提供「💰 重新算价并落库」按钮，随时手动触发。

用法：
    from business_logic.biz_cost_quote import save_quote, load_quote
    save_quote("001-1 (1)", actor="张三")     # → 返回落库后的报价 dict
"""
# --- 七区归类（2026-10-15）：真实实现已迁至 business_logic/biz_cost_quote.py ---
import os as _zone_os, sys as _zone_sys
_zone_root = _zone_os.path.dirname(_zone_os.path.dirname(_zone_os.path.abspath(__file__)))
if _zone_root not in _zone_sys.path:
    _zone_sys.path.insert(0, _zone_root)

import datetime as dt
import io
import os
import time
from common.num_parse import money2 as _money2

from sqlalchemy import text as _sqltext

from common.db_common import engine
from business_logic import biz_drawing_status as ds

# --- 依赖注入（2026-10-15）：引擎实例由调用方注入，避免顶层 import 生成第二份副本 ---
# ① web_gui.py 用 `qt.m = m`（qt 即本模块）注入统一引擎实例，复用其主数据缓存 / 费率配置；
# ② 未被注入时（诊断脚本 / 本模块 __main__ 演示路径）按老方式惰性加载一次，行为不变。
m = None


def _money(v):
    """金额出口统一口径：Decimal 四舍五入到分（ROUND_HALF_UP）。

    2026-11-19：金额禁止用二进制 float 直接 round —— float 的 round 是「银行家舍入 + 二进制误差」，
    0.005 会舍掉、0.1+0.2≠0.3，800 行明细累加后与财务/ERP 对不平。
    2026-11-23：实现搬到 common/num_parse.money2，口径在那里写死 —— 报价明细、
    BOM 落库行（biz_bom_sheet_export / web_api 的 mat_cost 等）、成本工作簿都调
    同一个函数，避免「两份复制粘贴的实现开始分叉」（本模块原注释）。
    """
    return _money2(v)


def _engine():
    """取引擎实例：优先用注入的，未注入则惰性加载一次（兜底，零行为变更）。"""
    global m
    if m is None:
        from backend import engine_bom as _fallback
        m = _fallback
    return m

# ============================================================
# 建表（幂等：已存在则跳过）
# ============================================================
_DDL = {
    "quote_result": """
        CREATE TABLE quote_result (
            pdf_name     NVARCHAR(255) NOT NULL PRIMARY KEY,
            product_name NVARCHAR(255) NULL,
            mat          DECIMAL(18,2) NOT NULL DEFAULT 0,
            labor        DECIMAL(18,2) NOT NULL DEFAULT 0,
            base         DECIMAL(18,2) NOT NULL DEFAULT 0,
            waste        DECIMAL(18,2) NOT NULL DEFAULT 0,
            sales        DECIMAL(18,2) NOT NULL DEFAULT 0,
            admin        DECIMAL(18,2) NOT NULL DEFAULT 0,
            finance      DECIMAL(18,2) NOT NULL DEFAULT 0,
            period       DECIMAL(18,2) NOT NULL DEFAULT 0,
            total        DECIMAL(18,2) NOT NULL DEFAULT 0,
            waste_rate   DECIMAL(9,6)  NOT NULL DEFAULT 0,
            sales_rate   DECIMAL(9,6)  NOT NULL DEFAULT 0,
            admin_rate   DECIMAL(9,6)  NOT NULL DEFAULT 0,
            finance_rate DECIMAL(9,6)  NOT NULL DEFAULT 0,
            part_count   INT           NOT NULL DEFAULT 0,
            gap_count    INT           NOT NULL DEFAULT 0,
            draw_status  NVARCHAR(32)  NULL,
            stale        NVARCHAR(16)  NOT NULL DEFAULT '否',
            actor        NVARCHAR(64)  NULL,
            note         NVARCHAR(500) NULL,
            priced_at    DATETIME      NULL
        )
    """,
    "quote_result_part": """
        CREATE TABLE quote_result_part (
            id            INT IDENTITY(1,1) NOT NULL PRIMARY KEY,
            pdf_name      NVARCHAR(255) NOT NULL,
            part_no       NVARCHAR(255) NULL,
            part_name     NVARCHAR(255) NULL,
            spec          NVARCHAR(255) NULL,
            material      NVARCHAR(255) NULL,
            qty           INT           NULL,
            usage_unit    NVARCHAR(32)  NULL,
            purchase_unit NVARCHAR(32)  NULL,
            price         DECIMAL(18,4) NULL,
            mat           DECIMAL(18,2) NULL,
            labor         DECIMAL(18,2) NULL,
            hours         DECIMAL(18,3) NULL,
            subtotal      DECIMAL(18,2) NULL,
            gap           INT           NULL,
            reason        NVARCHAR(500) NULL
        )
    """,
}


def ensure_tables(conn=None):
    """幂等建表（SQL Server 写法）。"""
    def _run(conn=None):
        for t, ddl in _DDL.items():
            exists = conn.execute(
                _sqltext("SELECT OBJECT_ID(N'%s', N'U')" % t)).scalar()
            if exists is None:
                conn.execute(_sqltext(ddl))
                print(f"[报价落库] 已建表 {t}")
        # 轻量迁移：qty 原是 INT，装不下小数用量（1.2 件板材 / 0.5 件 / 0.4 块海绵）。
        # 老库建完表不会自动升级，这里把已存在的 INT 列改成 DECIMAL(18,4)。
        # 失败不影响主流程（最多仍按整数落库）。
        try:
            dt = conn.execute(_sqltext(
                "SELECT DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_NAME = N'quote_result_part' AND COLUMN_NAME = N'qty'")).scalar()
            if dt and str(dt).lower() in ("int", "bigint", "smallint", "tinyint"):
                conn.execute(_sqltext(
                    "ALTER TABLE quote_result_part ALTER COLUMN qty DECIMAL(18,4) NULL"))
                print("[报价落库] 已升级 quote_result_part.qty → DECIMAL(18,4)（支持小数用量）")
        except Exception as e:                       # noqa: BLE001
            print(f"[报价落库] qty 列类型升级跳过：{e}")
    if conn is not None:
        _run(conn)
        return
    with engine().begin() as c:
        _run(c)


# ============================================================
# 算价内核（单一事实来源：界面看板与落库共用同一份计算）
# ============================================================
def _sync_overhead():
    """算价前把费率对齐到「库里的最新值」。

    为什么要这一步：build_tree → cost_summary 读的是引擎进程内的 CONFIG['overhead']，
    而费用比例可能被写到 ①overlay.json（引擎实例 A）或 ②overhead_rate 表（DB）。
    多入口各写各的，算价实例若不刷新就会算成旧费率（曾出现「费率改了总价不变」）。
    """
    try:
        _engine()._load_overhead_overlay()  # 先合并 overlay.json
    except Exception:                       # noqa: BLE001
        pass
    try:
        r = ds.get_rate("*")                # 再以库为准（界面保存的费率在库里）
        if r:
            oh = _engine().CONFIG.setdefault("overhead", {})
            oh.update({"sales": float(r["sales_rate"]), "admin": float(r["admin_rate"]),
                       "finance": float(r["finance_rate"]),
                       "waste_rate": float(r["waste_rate"])})
    except Exception:                       # noqa: BLE001
        pass
    return dict(_engine().get_overhead() or {})


# ============================================================
# 报价明细摊平（compute_quote 与 valuation_for 共用 · 2026-11-20 合并）
# ============================================================
# 口径来源：
#   · 叶子判据 = bom_tree.make_leaf 的 "part" **加上** backend/bom_tree.py:559 / :621 的
#     "外购成品"（外购成品单件采购、无子件，但 2026-11-14 起就要计价：节点自带
#     mat / labor / mat_detail，cost_summary 也把它的材料费计进 product["mat"]）。
#     旧实现只认 "part" → 采购件整行不进报价明细，三处后果：
#       ① 报价明细与落库快照 quote_result_part 少掉采购件（界面看不到、采购拿不到）；
#       ② part_count / gap_count 少计（外购成品「缺单价」是最常见的缺口）；
#       ③ validate_quote_arithmetic 第 1 条「明细材料费合计 = 报价材料费」必然报错：
#          头 mat 含它、明细不含它 → 含采购件的报价每次都被误判「漏算或重复计价」。
#     产品级节点的 type 也可能是 "外购成品"（bom_tree.py:621）→ 旧实现把这张图的
#     明细摊成空表（part_count=0，校验还会「无明细→跳过」）。
#   · 金额一律走本模块 _money（Decimal ROUND_HALF_UP）。valuation_for 原先用 float
#     round()，与本模块 2026-11-19 定的「金额禁用二进制 float round」口径冲突，
#     两份复制粘贴的实现已经开始分叉 —— 现在合并成一份。
def _flatten_quote_parts(tree):
    """摊平报价明细：只取叶子（part / 外购成品），产品·装配·项目行只穿透、不重复计价。"""
    flat = []

    def _walk(node):
        for ch in (node.get("children") or []):
            if isinstance(ch, dict) and ch.get("type") in ("part", "\u5916\u8d2d\u6210\u54c1"):
                md = ch.get("mat_detail") or {}
                _mat = _money(ch.get("mat", 0))
                _lab = _money(ch.get("labor", 0))
                flat.append({
                    "part_no": ch.get("part_no", ""),
                    "name": ch.get("name", ""),
                    "spec": ch.get("spec", ""),
                    "material": ch.get("material", ""),
                    "qty": ch.get("qty", 1),
                    "usage_unit": md.get("usage_unit", ""),
                    "purchase_unit": md.get("purchase_unit", ""),
                    "price": md.get("price", 0),
                    "mat": _mat,
                    "labor": _lab,
                    "hours": round(float(ch.get("hours", 0) or 0), 3),
                    "subtotal": _money(_mat + _lab),
                    "gap": bool(md.get("reason")),
                    "reason": md.get("reason", "") or "",
                })
                # ★ 2026-12-02：父 part 的 mat=0、成本拆在子级材料行
                #   （reason「已拆为分析材料行（成本见下属材料行）」），旧实现遇到 part
                #   就停 → 明细只收顶层 29 行、材料费合计 0，与 tree.cost.mat 197.60
                #   永远对不上，算术校验天天报「明细材料费 ≠ 报价材料费」。
                #   实测该图下钻后 mat=197.60（与表头一致）、labor=36.90（≤ 头部 64.90，
                #   装配层差值合理），父子均>0 的节点 0 个 → 无重复计价。
                _walk(ch)
            elif isinstance(ch, dict):
                _walk(ch)

    if isinstance(tree, dict):
        _walk(tree)
    return flat


def compute_quote(key, refresh=True, tree=None):
    """对某张图纸算一次完整报价，返回 dict（不落库）。

    与旧 `_valuation_for` 口径一致：材料费 + 人工费 → + 期间费用 = 总成本。

    refresh=True 时先把主数据缓存整体换代（改价动作可能发生在别的入口/别的引擎实例）。
    ★ 2026-11-25 性能：保存链路（record_save）里刚落库、随后就要算价，再无条件
      重置三库 = 12 万行物料库 + 155 段换算 SQL 重载一遍（实测 4~5s），且把刚热起来
      的缓存全部打冷，紧接着的 build_tree 又要冷算。保存链路改传 refresh=False。

    tree：调用方已建好的树（record_save 树入库要用的那棵，带 product_name），
    传入则直接复用，不再第二次 build_tree。
    """
    rates = _sync_overhead()                # ★ 先对齐费率，再算价
    if refresh:
        # ★ 主数据缓存也刷新：改价动作可能发生在别的入口/别的引擎实例，缓存不刷就会算成旧单价
        try:
            _engine().reload_ref_data()
        except Exception:                   # noqa: BLE001
            pass
        try:
            _engine().reset_unit_db()
        except Exception:                   # noqa: BLE001
            pass
        # ★ 2026-11-25 性能：物料库改成「库签名变了才重置」—— 12.3 万行全量重载 ~2s，
        #   而「手动重新算价」绝大多数时候主档根本没变。真改了价 → 签名变 → 照旧重置。
        try:
            from backend.bom_master_data import refresh_material_db_if_changed as _rmdb
            _rmdb()
        except Exception:                   # noqa: BLE001
            try:
                _engine().reset_material_db()
            except Exception:               # noqa: BLE001
                pass
    rec = _engine().db_load_parse(key) or {}
    item = {"name": key, "ok": False, "error": ""}
    # 2026-11-19：无明细行必须拒绝出价 —— 识别失败/效果图误判时 build_tree 不报错，
    # 树是 0 元、算术校验还会「无明细→skip」，界面显示「算价成功 ¥0」，0 元报价会直接流向下游。
    if not (rec.get("parts") or []):
        item.update(ok=False, error="无明细行（解析结果为空），拒绝按 0 元出价")
        return item
    try:
        if tree is None:
            parts = _engine()._enrich_parts_with_hierarchy(
                rec.get("parts") or [], rec.get("assemblies"))
            tree = _engine().build_tree(parts, rec.get("assemblies"))
        c = (tree or {}).get("cost") or {}
        mat = float(c.get("mat", 0) or 0)
        waste_rate = float(c.get("waste_rate", 0) or 0)
        waste_fee = mat * waste_rate / (1.0 + waste_rate) if (1.0 + waste_rate) else 0.0
        flat = _flatten_quote_parts(tree)
        item.update({
            "ok": True,
            # 多产品图纸没有唯一产品名 → 回退文件名（= 项目名），不再显示空
            "product": rec.get("product_name") or key,
            "mat": _money(mat),
            "labor": _money(c.get("labor")),
            "base": _money(c.get("base")),
            "waste": _money(waste_fee),
            "sales": _money(c.get("sales")),
            "admin": _money(c.get("admin")),
            "finance": _money(c.get("finance")),
            "period": _money(c.get("period")),
            "total": _money(c.get("total")),
            "waste_rate": waste_rate,
            "sales_rate": float(rates.get("sales", 0) or 0),
            "admin_rate": float(rates.get("admin", 0) or 0),
            "finance_rate": float(rates.get("finance", 0) or 0),
            "part_count": len(flat),
            "gap_count": sum(1 for x in flat if x["gap"]),
            "parts": flat,
        })
    except Exception as e:                                     # noqa: BLE001
        item["error"] = f"{type(e).__name__}: {e}"
    try:
        item["arithmetic_check"] = validate_quote_arithmetic(item)
    except Exception:                                          # noqa: BLE001
        pass
    return item


def validate_quote_arithmetic(item):
    """阶段⑥ 算价校验（借 it-infra 仓库 generate_bom 的「数量×单价=合计，矛盾即拒」思路）。

    对照拆单/计价常识，检查报价金额是否自洽：
      1) 明细材料费合计 必须 = 报价材料费（树只累加叶子材料费，装配/总装只加人工不加材料，
         所以二者应相等；不等 ⇒ 漏算/重复计价，曾出过 +465 元双倍计价事故）。
      2) 报价人工费 应 ≥ 明细人工费合计（差值是装配/总装等部件级工序，合理）。
      3) 每行 小计 应 = 该行 材料费 + 人工费。
      4) 数量 × 单价 ×(1+损耗) ≈ 材料费（仅同单位、无缺口的部件做软校验，抓「静默错价」）。
      5) 报价合计为负 ⇒ 异常。
    返回 {"ok": bool, "errors": [...], "warnings": [...]}，errors 非空即「矛盾即拒」。
    容差按部件数自适应（避免四舍五入噪声误报）：tol = max(0.05, 0.005*N + 0.02)。
    """
    if not item.get("ok"):
        return {"ok": True, "errors": [], "warnings": [], "skipped": "算价失败，跳过算术校验"}
    parts = item.get("parts") or []
    if not parts:
        return {"ok": True, "errors": [], "warnings": [], "skipped": "无明细，跳过算术校验"}

    # 2026-11-19：容差不再随行数无限放大 —— 800 行部件曾把 tol 抬到 ¥4.02，
    # 整行漏算一颗 ¥3 的螺母会被「容差」吃掉。上限钉死 ¥0.50。
    tol = max(0.05, min(0.5, 0.005 * len(parts) + 0.02))
    errors, warnings = [], []

    # ★ 2026-10-17 性能修复：原实现对 parts 做了 3 趟扫描（两趟 sum + 一趟逐行小计校验）；
    #   合并为一趟：边累加边校验「小计=材料+人工」，省一趟 O(n)。行为零变更。
    sum_mat = 0.0
    sum_labor = 0.0
    for p in parts:
        m = _money(p.get("mat"))
        l = _money(p.get("labor"))
        sum_mat += m
        sum_labor += l
        s = _money(p.get("subtotal"))
        if abs(s - _money(m + l)) > 0.02:
            errors.append(f"部件 {p.get('name', '?')} 小计 ¥{s} ≠ 材料¥{round(m, 2)}+人工¥{round(l, 2)}")
    sum_mat = _money(sum_mat)
    sum_labor = _money(sum_labor)
    head_mat = _money(item.get("mat"))
    head_labor = _money(item.get("labor"))

    # 1) 明细材料费合计 vs 报价材料费
    if abs(sum_mat - head_mat) > tol:
        errors.append(f"明细材料费合计 ¥{sum_mat} 与 报价材料费 ¥{head_mat} 不一致"
                      f"（差额 ¥{round(sum_mat - head_mat, 2)}），可能漏算或重复计价")

    # 2) 报价人工费 ≥ 明细人工费合计（差值为部件级工序，合理）
    if head_labor + tol < sum_labor:
        errors.append(f"报价人工费 ¥{head_labor} 小于 明细人工费合计 ¥{sum_labor}，逻辑矛盾")

    # 4) 数量 × 单价 ×(1+损耗) ≈ 材料费（同单位、无缺口）
    # <br>2026-11-19：件数口径 usage_qty 直接返回 qty、**不加损耗**（bom_master_data:1287），
    # 校验却按 (1+损耗) 期望 → 每条按件采购的五金行都报「偏差较大」，真错价被淹没。
    wr = float(item.get("waste_rate", 0) or 0)
    for p in parts:
        if p.get("gap"):
            continue
        if (p.get("usage_unit") or "") != (p.get("purchase_unit") or ""):
            continue
        price = float(p.get("price") or 0)
        qty = float(p.get("qty") or 0)
        mat = float(p.get("mat") or 0)
        if price > 0 and qty > 0 and mat > 0:
            wr_eff = 0.0 if str(p.get("usage_unit") or "") in ("piece", "个", "pcs", "件") else wr
            exp = qty * price * (1.0 + wr_eff)
            if abs(exp - mat) > max(0.05, 0.02 * mat):
                warnings.append(f"部件 {p.get('name', '?')} 数量×单价×(1+损耗) ¥{round(exp, 2)}"
                                f" 与 材料费 ¥{mat} 偏差较大，请核对")

    # 5) 合计为负
    if (float(item.get("total", 0) or 0)) < 0:
        errors.append("报价合计为负，异常")

    return {"ok": not errors, "errors": errors, "warnings": warnings}

# ------------------------------------------------------------
# 算术校验结论的「消费出口」（2026-11-21 业务逻辑审查修复）
# ------------------------------------------------------------
# 口径来源：
#   · validate_quote_arithmetic 的 docstring 自己写明「errors 非空即「矛盾即拒」」；
#   · 但全仓库没有任何调用点读 item["arithmetic_check"]（backend/web_api.py、
#     backend/routers/bom_router.py、web/index.html 里都搜不到）—— 校验算完就丢：
#     报价带着「明细材料费 ≠ 报价材料费」「行小计 ≠ 材料+人工」「合计为负」这类
#     自相矛盾照样覆盖写进 quote_result，缺口确认还回一句「金额已定版入库」。
#     上面 docstring 提到的 +465 元双倍计价事故就是这类矛盾，当时没有任何出口能看见。
#   · 修复口径：不硬拦落库（否则定版流程被卡死、明细快照丢失），而是把矛盾同时
#     透出到 ①返回值 arithmetic_errors ②落库 note（审计留痕）③给前端的回执文案。
#     金额本身仍是同一份 compute_quote 结果，不重新四舍五入、不改算价口径。
def arithmetic_errors_of(q):
    """取报价 dict 的算术校验矛盾清单（errors）。没有校验结论时返回空表，不抛。"""
    chk = (q or {}).get("arithmetic_check")
    if not isinstance(chk, dict):
        return []
    return [str(e) for e in (chk.get("errors") or [])]


def arithmetic_warnings_of(q):
    """取报价 dict 的算术校验软告警清单（warnings）。同上，不抛。"""
    chk = (q or {}).get("arithmetic_check")
    if not isinstance(chk, dict):
        return []
    return [str(w) for w in (chk.get("warnings") or [])]


def arithmetic_note_fragment(q, limit=3, width=420):
    """给 quote_result.note 用的矛盾摘要。

    note 列是 NVARCHAR(500)（schema.sql）——写超会触发「String or binary data would
    be truncated」整笔报价落库失败，所以这里先把矛盾摘要自身压到 width，调用方再对
    整条 note 做 500 截断。
    """
    errs = arithmetic_errors_of(q)
    if not errs:
        return ""
    txt = "算术校验矛盾%d项：%s" % (len(errs), "；".join(errs[:limit]))
    if len(errs) > limit:
        txt += "（其余%d项未展开）" % (len(errs) - limit)
    return txt if len(txt) <= width else txt[:width - 1] + "…"


def quote_note_with_arith(note, q, width=500):
    """把算术矛盾摘要并入要落库的 note（quote_result.note 列 NVARCHAR(500)）。

    口径来源：矛盾照写进 note 而不是拒绝落库 —— 缺口确认/解析自动快照都靠这张表
    留当前价，硬拦会丢快照；note 里留「算术校验矛盾N项」，报价历史与审计能看出
    「这笔金额是带矛盾定版的」。width 按列宽截断，超长会触发截断报错。
    """
    base = (note or "").strip()
    frag = arithmetic_note_fragment(q)
    if frag:
        base = (base + " | " + frag) if base else frag
    return base[:width]

def quote_receipt_message(q, prefix="金额已定版入库", warn_limit=3):
    """报价落库后给前端的回执文案：金额 + 算术校验矛盾（此前只回金额，矛盾被静默吞掉）。"""
    if not q or not q.get("ok"):
        return "重算失败：%s" % ((q or {}).get("error") or "未知原因")
    msg = "%s：合计 ¥%s" % (prefix, q.get("total"))
    errs = arithmetic_errors_of(q)
    if errs:
        shown = "；".join(errs[:warn_limit])
        more = "（其余%d项见报价明细）" % (len(errs) - warn_limit) if len(errs) > warn_limit else ""
        msg += " —— ⚠算术校验矛盾%d项：%s%s" % (len(errs), shown, more)
    return msg


# ============================================================
# 落库 / 读取
# ============================================================
def _num_eq(a, b, nd=4):
    """金额/用量等价比较：DB 读回 Decimal 与本轮 float 不能直接 ==。"""
    try:
        return round(float(a or 0), nd) == round(float(b or 0), nd)
    except (TypeError, ValueError):
        return str(a or "") == str(b or "")


# 报价落库时要逐项比对的口径列（顺序无关）
_QUOTE_CMP_COLS = ("product_name", "mat", "labor", "base", "waste", "sales", "admin",
                   "finance", "period", "total", "waste_rate", "sales_rate",
                   "admin_rate", "finance_rate", "part_count", "gap_count")
_QUOTE_PART_CMP = ("part_no", "part_name", "spec", "material", "qty", "usage_unit",
                   "purchase_unit", "price", "mat", "labor", "hours", "subtotal",
                   "gap", "reason")
_QUOTE_NUM_COLS = frozenset(("mat", "labor", "base", "waste", "sales", "admin", "finance",
                            "period", "total", "waste_rate", "sales_rate", "admin_rate",
                            "finance_rate"))


def _quote_unchanged(existing, q, st):
    """本轮算价结果与库里当前价是否逐项等价（等价 = 不需要重写报价表）。

    ★ 2026-11-28（用户口径「算价回写要幂等」）：旧实现每次保存都 DELETE+INSERT
      quote_result / quote_result_part（8 行明细每次换 id、priced_at 每次跳），
      金额一分没变却像「重新定了一次价」。这里全部列比对，完全一致就不写库。
    """
    if not existing:
        return False
    # 库里标了 stale=是（BOM 变过、价待重算）→ 即使数字巧合相同也要重写，把 stale 落成否。
    if str(existing.get("stale") or "") not in ("否", "0", ""):
        return False
    # draw_status 列也参与比对（写库时取的是当前图纸状态）
    if str(existing.get("draw_status") or "") != str(st or ""):
        return False
    for c in _QUOTE_CMP_COLS:
        # compute_quote 的产品名键是 product（落库列叫 product_name）；
        # 老实现直接比 product_name 会因 q 侧没有这个键而跳过 —— 改名后报价表永远留旧名。
        _qv = (q.get("product_name") or q.get("product")) if c == "product_name" else q.get(c)
        # compute_quote 不回带 product_name 且记录也没有产品名时，库里有值不算「变了」
        if c == "product_name" and _qv in (None, ""):
            continue
        if c in _QUOTE_NUM_COLS:
            if not _num_eq(existing.get(c), _qv):
                return False
        elif c in ("part_count", "gap_count"):
            try:
                if int(existing.get(c) or 0) != int(_qv or 0):
                    return False
            except (TypeError, ValueError):
                return False
        elif str(existing.get(c) or "") != str(_qv or ""):
            return False
    _ep = existing.get("parts") or []
    _np = q.get("parts") or []
    if len(_ep) != len(_np):
        return False
    for _a, _b in zip(_ep, _np):
        for c in _QUOTE_PART_CMP:
            # 算价明细里名称字段叫 name，落库列叫 part_name（同一件事，两个口径）
            _bv = _b.get("name") if c == "part_name" else _b.get(c)
            if c in ("qty", "price", "mat", "labor", "hours", "subtotal"):
                if not _num_eq(_a.get(c), _bv):
                    return False
            elif c == "gap":
                if bool(_a.get(c)) != bool(_bv):
                    return False
            elif str(_a.get(c) or "") != str(_bv or ""):
                return False
    return True


def save_quote(key, actor="", note="", conn=None, refresh=True, tree=None):
    """算一次价并覆盖写入库（当前价）+ 整体替换明细快照。返回落库后的报价 dict。

    refresh 透传给 compute_quote：保存链路（BOM 刚落库）传 False，省掉三库整体重载。
    tree 透传：调用方已建好的树直接复用，不再第二次 build_tree。
    ★ 2026-11-28：金额与明细都没变 → **不写库**（priced_at / 明细 id 保持不变），
      一键保存连点几次不会把报价表当「重新定版」反复洗一遍。
    """
    ensure_tables(conn=conn)
    q = compute_quote(key, refresh=refresh, tree=tree)
    if not q.get("ok"):
        return {"ok": False, "error": q.get("error") or "算价失败", "name": key}

    # ★ 2026-11-21 缺陷修复：算术校验此前「算了没人用」（见上面「消费出口」段）。
    #   矛盾不静默吞掉：返回值带 arithmetic_errors，落库 note 里留痕，让「带矛盾定版」
    #   的报价在报价历史/审计里可追；金额与明细快照照写，不丢数据。
    _errs = arithmetic_errors_of(q)
    if _errs:
        q["arithmetic_errors"] = _errs
    note = quote_note_with_arith(note, q)

    def _run(conn=None):
        now = dt.datetime.now()
        st = ""
        try:
            st = ds.get_status(key) or ""
        except Exception:                                      # noqa: BLE001
            st = ""
        # ★ 2026-11-28 幂等：先读库里的当前价，逐项等价就不重写（金额没变，
        #   priced_at 也不该变 —— 否则「保存一次算一次价」在审计里全是噪声）。
        try:
            _cur = load_quote(key, conn=conn)
        except Exception:                                      # noqa: BLE001
            _cur = None
        if _quote_unchanged(_cur, q, st):
            q["unchanged"] = True
            return
        # —— 主表：同一文件名覆盖写（幂等）——
        conn.execute(_sqltext("DELETE FROM quote_result WHERE pdf_name = :k"), {"k": key})
        conn.execute(_sqltext("""
            INSERT INTO quote_result
              (pdf_name, product_name, mat, labor, base, waste, sales, admin, finance,
               period, total, waste_rate, sales_rate, admin_rate, finance_rate,
               part_count, gap_count, draw_status, stale, actor, note, priced_at)
            VALUES
              (:k, :pn, :mat, :labor, :base, :waste, :sales, :admin, :finance,
               :period, :total, :wr, :sr, :ar, :fr, :pc, :gc, :st, '否', :actor, :note, :at)
        """), {"k": key, "pn": q.get("product", ""),
               "mat": q["mat"], "labor": q["labor"], "base": q["base"],
               "waste": q["waste"], "sales": q["sales"], "admin": q["admin"],
               "finance": q["finance"], "period": q["period"], "total": q["total"],
               "wr": q["waste_rate"], "sr": q["sales_rate"], "ar": q["admin_rate"],
               "fr": q["finance_rate"], "pc": q["part_count"], "gc": q["gap_count"],
               "st": st, "actor": actor or "", "note": note or "", "at": now})
        # —— 明细快照：整体替换 ——
        conn.execute(_sqltext("DELETE FROM quote_result_part WHERE pdf_name = :k"), {"k": key})
        for p in q.get("parts") or []:
            conn.execute(_sqltext("""
                INSERT INTO quote_result_part
                  (pdf_name, part_no, part_name, spec, material, qty,
                   usage_unit, purchase_unit, price, mat, labor, hours, subtotal, gap, reason)
                VALUES
                  (:k, :no, :nm, :sp, :mt, :q, :uu, :pu, :pr, :m, :l, :h, :sb, :g, :rs)
            """), {"k": key, "no": str(p.get("part_no") or "")[:255],
                   "nm": str(p.get("name") or "")[:255],
                   "sp": str(p.get("spec") or "")[:255],
                   "mt": str(p.get("material") or "")[:255],
                   # qty 保留小数（1.2 件 / 0.4 块），别 int() —— 曾把 0.5 件截成 0 件
                   "q": float(p.get("qty") or 0),
                   "uu": str(p.get("usage_unit") or "")[:32],
                   "pu": str(p.get("purchase_unit") or "")[:32],
                   "pr": float(p.get("price") or 0),
                   "m": p["mat"], "l": p["labor"], "h": p["hours"],
                   "sb": p["subtotal"], "g": 1 if p.get("gap") else 0,
                   "rs": str(p.get("reason") or "")[:500]})

    if conn is not None:
        _run(conn)
    else:
        with engine().begin() as c:
            _run(c)
    return {"ok": True, **q}


def load_quote(key, conn=None):
    """读已落库的报价（含明细快照）；没有返回 None。"""
    ensure_tables(conn=conn)

    def _run(conn=None):
        row = conn.execute(
            _sqltext("SELECT * FROM quote_result WHERE pdf_name = :k"), {"k": key}
        ).mappings().first()
        if not row:
            return None
        out = dict(row)
        for k in ("priced_at",):
            if out.get(k):
                out[k] = str(out[k])[:19]
        parts = conn.execute(
            _sqltext("SELECT * FROM quote_result_part WHERE pdf_name = :k "
                     "ORDER BY id"), {"k": key}).mappings().all()
        out["parts"] = [dict(p) for p in parts]
        return out
    if conn is not None:
        return _run(conn)
    with engine().connect() as c:
        return _run(c)


def list_quotes(conn=None):
    """列出所有已落库的报价（按最近算价时间倒序）。

    ★ 2026-10-31：SELECT 补齐 base/waste/sales/admin/finance/period 六个金额列。
      原先只取 mat/labor/total，历史列表读快照拼行时这几列拿不到 → 界面
      「综合损耗/销售/管理/财务费」全显示 ¥0（数字明明在库里）。
    """
    ensure_tables(conn=conn)

    def _run(conn=None):
        rows = conn.execute(
            _sqltext("SELECT pdf_name, product_name, total, mat, labor, base, waste, "
                     "sales, admin, finance, period, part_count, "
                     "gap_count, draw_status, stale, actor, priced_at "
                     "FROM quote_result ORDER BY priced_at DESC")
        ).mappings().all()
        out = []
        for r in rows:
            d = dict(r)
            if d.get("priced_at"):
                d["priced_at"] = str(d["priced_at"])[:19]
            out.append(d)
        return out
    if conn is not None:
        return _run(conn)
    with engine().connect() as c:
        return _run(c)


def mark_stale(key=None, conn=None):
    """把报价标记为「待重算」（主数据被改动 / 状态回退时调用）。key 为空则全部标记。"""
    ensure_tables(conn=conn)

    def _run(conn=None):
        if key:
            conn.execute(_sqltext("UPDATE quote_result SET stale='待重算' "
                                  "WHERE pdf_name=:k"), {"k": key})
        else:
            conn.execute(_sqltext("UPDATE quote_result SET stale='待重算'"))
    if conn is not None:
        _run(conn)
        return
    with engine().begin() as c:
        _run(c)


def proc_price_map():
    """工序价目表 {工序名: {price, unit, hours}}，供界面「工序独立成行」显示单价/工时。

    口径与 ProcessDB 一致：单价 = 加工 1 次的元/次，hours = 加工 1 次的标准工时。
    同名工序在多套路由里都有时，优先取产品级(product)，其余按任意级兜底。

    ★ 2026-11-25（用户实报「工序那也没法修改价格 / 加工费看不到」）：原来取
      `_engine().ProcessDB()` —— 注入的引擎门面（backend.engine_bom）只导出
      `process_db` 工厂，没有 `ProcessDB` 类 → 这里恒抛 AttributeError、被 except
      吞成 `{}`。后果是整张图的工序价目表永远为空：界面每道工序单价显示 ¥0.00，
      缺口又拿这份空表判定「全部工序都没价」→ 假的「工序未定价」清单。
      改为先走引擎工厂 `process_db()`（带单例缓存，与建树计价同一份数据）。"""
    out = {}
    try:
        # ★ 2026-11-25b：直接走 backend.bom_process 的工艺路线单例工厂 —— 引擎门面
        #   （web_api 注入的 m）不一定暴露 process_db，而 BuildTree 计价用的正是这份缓存。
        from backend.bom_process import process_db as _pdb
        db = _pdb()
    except Exception:                                        # noqa: BLE001
        try:
            eng = _engine()
            _factory = getattr(eng, "process_db", None)
            db = _factory() if callable(_factory) else eng.ProcessDB()
        except Exception:                                    # noqa: BLE001
            return out
    prod, any_lv = {}, {}
    try:
        for (_oc, ot), items in (db.rt or {}).items():
            tgt = prod if ot == "product" else any_lv
            for pn, t in (items or {}).items():
                tgt.setdefault(pn, t)
    except Exception:                                        # noqa: BLE001
        return out
    merged = dict(any_lv)
    merged.update(prod)                                      # 产品级优先
    for pn, t in merged.items():
        try:
            out[str(pn)] = {"price": round(float(t[0]), 4),
                            "unit": str(t[1] if len(t) > 1 and t[1] else "piece"),
                            "hours": round(float(t[2]), 4) if len(t) > 2 and t[2] else 0.0}
        except (TypeError, ValueError):
            continue
    # ★ 2026-11-25c（用户实报「工序那也没法修改价格」其三）：价目表按**标准工序名**存
    #   （CONFIG.process_alias：排钻→打孔、锣圆→铣边…），图上写的却是原始名。界面工序
    #   弹窗拿原名查这份表 → 明明有价也显示「未定价」。这里把别名也映射到同一条价目
    #   （带 alias_of 标记，前端只渲染、不做归一）；写真价时由 set_proc_prices 归一回标准名。
    try:
        from backend.bom_process import CONFIG as _PCFG
        for _a, _t in (dict(_PCFG.get("process_alias") or {})).items():
            _a, _t = str(_a).strip(), str(_t).strip()
            if _a and _t and _a not in out and _t in out:
                out[_a] = dict(out[_t], alias_of=_t)
    except Exception:                                        # noqa: BLE001
        pass
    return out


if __name__ == "__main__":
    import sys
    k = sys.argv[1] if len(sys.argv) > 1 else "001-1 (1)"
    r = save_quote(k, actor="命令行")
    if r.get("ok"):
        print(f"✅ 已落库：{k} 材料 ¥{r['mat']} + 加工 ¥{r['labor']} = 合计 ¥{r['total']}"
              f"（{r['part_count']} 部件 / {r['gap_count']} 有缺口）")
    else:
        print("❌", r.get("error"))


# ============ 输出（单产品估价明细 · 2026-10-15 自 web_gui.py 下沉）============
# 背景：/api/valuations、/api/valuation/{key}、/api/history 三处都要「对某张已解析图纸跑一遍
# build_tree 取成本分项」，原先把这段正文放在界面容器 web_gui.py 里 —— 属越层。
# 现下沉本模块（报价域），界面只留同名转发壳 `_valuation_for`。
def valuation_for(name, root=None):
    """对某张已解析图纸跑 build_tree（含 cost_summary 口径），返回成本分项 dict。

    口径：材料费 + 人工费 → + 销售/管理/财务费用（基数=材料费+人工费）= 总成本。
    综合损耗材料费：毛料费已含损耗，反推损耗部分 = 毛料 × 损耗率 / (1+损耗率)。

    依赖注入：经 _engine() 取引擎的 db_load_parse / _enrich_parts_with_hierarchy / build_tree
    （web_gui.py 已 `qt.m = m` 注入统一引擎实例；未注入时惰性兜底，零行为变更）。
    root —— 项目根目录（估价异常 traceback 的落盘位置）；不传则用当前工作目录。
    """
    _e = _engine()
    rec = _e.db_load_parse(name) or {}
    item = {"name": name, "ok": False, "error": ""}
    # ★ 2026-10-20：透出「识别失败」占位标记（0 部件的图纸）。
    #   前端据此显示「该图纸未识别出部件」而不是给一张 0 元估值让人误以为算过了。
    try:
        _req = rec.get("requirements") or {}
        if isinstance(_req, str):
            import json as _js
            try:
                _req = _js.loads(_req)
            except Exception:                                 # noqa: BLE001
                _req = {}
        if isinstance(_req, dict) and _req.get("parse_failed"):
            item["parse_failed"] = True
            item["parse_hint"] = _req.get("hint") or _req.get("reason") or ""
    except Exception:                                         # noqa: BLE001
        pass
    try:
        parts = _e._enrich_parts_with_hierarchy(
            rec.get("parts") or [], rec.get("assemblies"))
        tree = _e.build_tree(parts, rec.get("assemblies"))
        c = (tree or {}).get("cost") or {}
        mat = float(c.get("mat", 0) or 0)
        waste_rate = float(c.get("waste_rate", 0) or 0)
        waste_fee = mat * waste_rate / (1.0 + waste_rate) if (1.0 + waste_rate) else 0.0
        item.update({
            "ok": True,
            # 多产品图纸没有唯一产品名 → 回退文件名（= 项目名），不再显示空
            "product": rec.get("product_name") or name,
            "mat": _money(mat),
            "labor": _money(c.get("labor")),
            "base": _money(c.get("base")),
            "waste": _money(waste_fee),
            "sales": _money(c.get("sales")),
            "admin": _money(c.get("admin")),
            "finance": _money(c.get("finance")),
            "period": _money(c.get("period")),
            "total": _money(c.get("total")),
        })
        # —— 平铺展开：与 compute_quote 共用同一份摊平实现（含外购成品叶子）——
        item["parts"] = _flatten_quote_parts(tree)
    except Exception as e:                                   # noqa: BLE001
        item["error"] = f"{type(e).__name__}: {e}"
        # ★ 2026-10-15：估价异常只留「OSError: [Errno 22]」一句话，根本无从定位
        #   （实测 HLBT15 / R1 / Module Sofa-Seat module 三张图估价失败，界面只有这行）。
        #   把完整 traceback 落盘，下次同类问题一眼看到行号。
        try:
            import traceback as _tb
            _root = root or os.getcwd()
            # 2026-10-20：路径改读配置（common/app_config.py → config_app.json）。
            #   此前写死 os.path.join(_root, "_valuation_traceback.log")，root 为空时
            #   os.getcwd() 落在**项目根** → 根目录被运行时日志污染（与「运行时文件
            #   统一收 logs/」的目录规范冲突）。现落到 logs/ 下。
            try:
                from common.app_config import log_path as _lp
                _p = _lp("valuation_traceback")
            except Exception:                                    # noqa: BLE001
                _p = os.path.join(_root, "_valuation_traceback.log")
            with io.open(_p, "a", encoding="utf-8") as _f:
                _f.write("%s  %s\n%s\n" % (time.strftime("%H:%M:%S"), name,
                                           _tb.format_exc()))
        except Exception:                                    # noqa: BLE001
            pass
    return item


# ============ 报价闭环（改主数据 / 改费率后 · 2026-10-15 步22 自 backend/web_api 下沉）============
# 背景：basic_apply()、overhead_write()、waste_write() 三处「标待重算 + 顺手重算入库 + 拼提示」
# 原本内联在界面容器（后抽成 web_api 私有 helper），属**报价域业务** —— 下沉本模块；
# 界面只留同名转发壳 `_mark_stale_and_requote`，三处调用点逐字未改。
# 依赖注入：本模块 `m` 由界面文件头 `qt.m = m` 注入（_engine() 取到的即统一引擎实例）。
def requote_after_master_change(key, actor, note):
    """改价 / 改费率后的报价闭环。

    · 先把已有报价全局标「待重算」（主数据/费率变更影响所有图纸）；
    · 若前端带了当前文件名，就顺手把这张图重算入库（重算记录用 actor/note 署名）；
    · 返回给前端展示的 quote_msg。
    """
    quote_msg = ""
    try:
        mark_stale()             # 全局标记：已有报价可能已过期
        if key:
            q = save_quote(key, actor=actor, note=note)
            quote_msg = quote_receipt_message(q, prefix="已重新算价入库")
        else:
            quote_msg = "已将所有报价标记为「待重算」"
    except Exception as e:                                       # noqa: BLE001
        quote_msg = f"重算失败：{type(e).__name__}: {e}"
    return quote_msg
