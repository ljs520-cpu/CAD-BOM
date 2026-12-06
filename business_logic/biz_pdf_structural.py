# -*- coding: utf-8 -*-
"""biz_pdf_structural —— PDF 走「开始解析 · vlm」时，结构图的确定性捷径。

用户实报（2026-11-02）：「我用的是 pdf 的开始解析，调用 vlm 模型，还是没有解析
出来想要的数据，检查是代码哪里漏了和优化同一口径」。

根因：界面把 PDF 自动路由到 **vlm 模式**，而「PDF 图面事实（标题栏 / 截面表 /
图注 / 尺寸）+ 结构规则建 BOM + 局部高清图复核」这条**矢量链路只接在 cad 模式**。
于是 M25 这类**无文字层框架图**在 vlm 模式下只送一张整页图：
模型看不清截面表小字 → 截面靠猜、数量全 1、型材全标成「外购」。

本模块只做一件事：在 vlm 分支里**保守地**认出这类图，转交给已有的矢量链路
（backend.pdf_bom_build.recognize_pdf_bom）拿回与 DWG 同构的部件行；
任何闸门不满足 / 任何异常 → 返回 None，调用方原样走通用 VLM，行为不变。

接管闸门（**全部满足才接管**）：
  ① 单页 PDF；
  ② 文本层没有明细清单（有清单的图，通用 VLM + 文本层原文更准，不抢）；
  ③ 矢量线判定为结构图（>=4 组竖向构件 且 斜线占比 >=15%）；
  ④ 矢量链路能建出 >=3 行、且至少 1 行「自制 + 有截面规格」的骨架。

不做的事：不写库、不改产品名/订单号；这些仍由 _finalize_vlm_parse 统一收口。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (_ROOT, os.path.join(_ROOT, "business_logic"), os.path.join(_ROOT, "common")):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _has_bom_text(page_facts):
    """文本层是否已抽到明细清单（有 → 让通用 VLM 走它，矢量链不抢）。"""
    for f in page_facts or []:
        if isinstance(f, dict) and str(f.get("bom") or "").strip():
            return True
    return False


def _norm_name(s):
    return "".join(str(s or "").split()).lower()


# 规则链「算不出数量」时的占位措辞（见 pdf_bom_build：数量留 1 待核对）
_QTY_PLACEHOLDER_KEYS = ("未标数量", "数量留 1")


def _stale_placeholder_qty(path, parts):
    """旧结果里有「数量=1 + 图纸没标数量」的占位行，但按现规则能算出真实数量 → 判旧。

    用户实报场景（2026-11-03）：M25 库里存的 14 行里，三条螺栓全是「1 套」，
    而图纸事实缓存升级后（抽出标注引线）同一张图现在能算出 24/8/48 套。
    内容哈希复用会一直秒回这份旧数据 → 用户反复重解析「数量还是不对」。

    只在**磁盘上已有图面事实**时判定（`cached_facts` 不触发 OCR，几毫秒）；
    没缓存 / 现规则也只算出 1 / 判定异常 → False，保持原来的复用行为不变。
    """
    old = [r for r in (parts or []) if isinstance(r, dict)
           and int(r.get("qty") or 0) <= 1
           and any(k in str(r.get("remark") or r.get("detail") or "")
                   for k in _QTY_PLACEHOLDER_KEYS)]
    if not old:
        return False
    try:
        from backend.pdf_bom_build import build_bom
        from backend.pdf_vector_facts import cached_facts
    except Exception:                                          # noqa: BLE001
        return False
    facts = cached_facts(path)
    if not isinstance(facts, dict) or not facts:
        return False
    try:
        fresh = build_bom(facts, log=[]) or []
    except Exception:                                          # noqa: BLE001
        return False
    bump = {}
    for r in fresh:
        if isinstance(r, dict) and int(r.get("qty") or 0) > 1:
            bump[_norm_name(r.get("name"))] = int(r["qty"])
    for r in old:
        nm = _norm_name(r.get("name"))
        if nm and bump.get(nm):
            print("[复用] 旧结果「%s」数量是占位 1，现规则按图算出 %d → 放弃复用"
                  % (r.get("name"), bump[nm]))
            return True
    return False


def reused_parts_conflict(path, parts):
    """命中「内容指纹复用」的旧结果，但它明显是猜出来/过期的 → 建议放弃复用。

    用户实报场景（2026-11-02）：同一份 M25 先用旧逻辑跑过一次（7 行全「外购」、
    数量全 1、截面全错），之后无论怎么点「开始解析」，内容哈希都会秒回这份旧结果，
    界面看起来「还是没解析出想要的数据」。

    判据**只对单页无文字层结构图**生效：
      · ① 旧结果里没有任何「自制 + 有截面规格」的行（正常结构骨架至少有 1 行）；
      · ② 有占位数量行、而现规则能算出真实数量（见 _stale_placeholder_qty）。
    非结构图 / 判定失败 / 旧结果本来就合格 → False（保持复用，行为不变）。
    """
    try:
        from frontend.biz_3d_draw_facts import analyze as _draw_analyze
        dfacts = _draw_analyze(path) or {}
    except Exception:                                          # noqa: BLE001
        return False
    if not (dfacts.get("ok") and int(dfacts.get("pages") or 0) == 1
            and dfacts.get("no_text") and dfacts.get("structural")):
        return False
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        if p.get("make_type") == "自制" and str(p.get("spec") or "").strip():
            return _stale_placeholder_qty(path, parts)
    return bool(parts)


def try_structural_pdf(path, n_pages, page_facts=None, cfg=None,
                       cancel_event=None, log=None, progress_cb=None):
    """单页结构图 → 矢量链结果 dict；不满足闸门 / 出错 → None。

    返回 {"rows", "assemblies", "tb_meta", "log"}：
      · rows       —— 与 DWG 明细表行同构的部件行（可空，但闸门保证非空才返回）
      · assemblies —— 结构部件行（承重框架/山墙框架…，pdf_bom_structure 归组产出；
                      无可归组行时为 []。落库后「所属部件」下拉即可选）
      · tb_meta    —— recognize_pdf_bom 的标题栏元数据（产品名 / 图纸要求 / 事实摘要）
    progress_cb(stage, frac∈[0,1], text)：可选，阶段进度透传给界面。
    """
    log = log if log is not None else []
    path = str(path or "")
    if int(n_pages or 0) != 1:
        return None
    if _has_bom_text(page_facts):
        log.append("[pdf] 文本层已有明细清单 → 不接管，继续通用 VLM（清单原文更准）")
        return None

    # ③ 结构图判定（矢量线统计，无文字层也能判；判不准 → 不接管）
    try:
        from frontend.biz_3d_draw_facts import analyze as _draw_analyze
        dfacts = _draw_analyze(path) or {}
    except Exception as e:                                     # noqa: BLE001
        log.append("[pdf] 结构图判定跳过（%s）→ 继续通用 VLM" % type(e).__name__)
        return None
    if not (dfacts.get("ok") and int(dfacts.get("pages") or 0) == 1
            and dfacts.get("structural")):
        return None

    try:
        from backend.pdf_bom_build import recognize_pdf_bom
        from backend.pdf_vector_facts import PdfFactsUnavailable
    except Exception as e:                                     # noqa: BLE001
        log.append("[pdf] 矢量链路模块加载失败（%s）→ 继续通用 VLM"
                   % type(e).__name__)
        return None

    def _pg(stage, frac=0.0, extra=""):
        if callable(progress_cb):
            try:
                progress_cb(stage, max(0.0, min(1.0, float(frac or 0.0))),
                            str(extra or ""))
            except Exception:                                  # noqa: BLE001
                pass

    try:
        rows, _asms, _log, tb_meta = recognize_pdf_bom(
            path, use_ai=True, cfg=cfg, cancel_event=cancel_event,
            progress_cb=_pg, log=log)
    except InterruptedError:
        raise
    except PdfFactsUnavailable as e:
        log.append("[pdf] 矢量事实不可用（%s）→ 继续通用 VLM" % str(e)[:120])
        return None
    except Exception as e:                                     # noqa: BLE001
        log.append("[pdf] 矢量链路失败（%s: %s）→ 继续通用 VLM"
                   % (type(e).__name__, str(e)[:120]))
        return None

    # ④ 骨架质量闸门：没建出「自制 + 截面规格」的件就不接管，
    #    避免把「普通部件图 / 无剖面表的示意图」也带进结构规则链。
    rows = rows or []
    good = [r for r in rows
            if str(r.get("spec") or "").strip() and r.get("make_type") == "自制"]
    if len(rows) < 3 or not good:
        log.append("[pdf] 矢量链路只建出 %d 行（自制带规格 %d 行）→ 不接管，继续通用 VLM"
                   % (len(rows), len(good)))
        return None
    return {"rows": rows, "assemblies": list(_asms or []),
            "tb_meta": tb_meta or {}, "log": log}


__all__ = ["try_structural_pdf", "reused_parts_conflict"]
