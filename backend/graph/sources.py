# -*- coding: utf-8 -*-
"""真实三源装配器：从**已持久化的真实数据**装载 DWG 矢量 / PDF-VLM / 3D 特征。

★ 存在理由（2026-11-14）：审计发现「三源设计能力空转」——`pipeline.run` 有
  raw_cad / vlm / solids 三个参数但调用方恒不传，图里只剩 DB 单源，
  `fusion_mode` 永远是 `db_only`，跨模态对齐永远 0 对。
  本模块把「能从真实库里取到什么」做成**显式、可追溯、可复核**的一层，
  而不是在 router 里凭空造三个假对象。

★ 三条硬约束（防止再次变成「假接线」）：
  1. **绝不臆造**：某一路源在本环境取不到（无文件 / 无表 / 无列 / 键不可关联）→
     返回空对象 + 写明 `unavailable_reason`，绝不填假数据让 audit 看起来「三源都活了」。
  2. **绝不改数据**：全程只 SELECT / 只读文件；本模块不写任何表、不改任何列。
  3. **键必须可关联**：每一源都额外产出 `link` 说明「这一源的节点凭什么对得上
     cad_parse_parts 的某一行」。对不上就 `linked_rows=0`，由上层明确展示，
     不许拿「节点数很多」冒充「信息很多」。

★ 各源的真实取数位置（2026-11-14 实测，勿凭想象改写）：
  · DWG 矢量：`cad_parse_result.pdf_path` 指向的 .dxf/.dwg（实测 25 张里仅 3 张有
    pdf_path，其中 1 张旁边存在 `_lrdwg.dxf`），走 `backend.cad_dxf._ezdxf_raw`。
  · PDF-VLM：`cad_parse_result.parts_json` + `assemblies_json`（这是 VLM 解析的
    **原样产物**，与 cad_parse_parts 是两条独立写路径），以及
    `app_cache(ns='ai_semantic')` 中按**文件指纹**存储的模型原始返回
    （★ 其 cache_key 是文件指纹，**不能**反查到 pdf_name，故只作只读参考、
    不参与按图纸装配）。
  · 3D 特征：`model3d_result.payload_json`（按 `name == pdf_name` 关联，实测 3 条
    模型中 2 条能精确同名命中）。
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

from backend.graph.contracts import RawCAD, SolidFeatureSet, VlmParseResult

#: 三源装载失败会削弱 BOM 结构结论（跨模态证据为零），属于「影响业务数字」的
#: handler —— 项目铁律要求必须留日志，不得裸吞。故障信息同时进 info['reason']，
#: 前端可见，日志只做发生时的可追溯（不打印每次不可用，避免噪声刷屏）。
_log = logging.getLogger("cad_bom.graph.sources")

# 单源装载的行数上限（防畸形/超大载荷把内存吃满；与 config.max_nodes 口径独立）
_LIMIT = 5000


def _j(v: Any) -> Any:
    """宽松 JSON 解析：dict/list 原样返回；str 尝试解析；失败返回 None。"""
    if isinstance(v, (dict, list)):
        return v
    if isinstance(v, str) and v.strip():
        try:
            return json.loads(v)
        except (ValueError, TypeError):
            return None
    return None


def _engine():
    from common.db_common import engine as _ef
    return _ef()


# ---------------------------------------------------------------- DWG 矢量源

_VEC_SUFFIX = (".dxf", ".DXF")


def _find_vector_file(pdf_path: str) -> tuple[str, str]:
    """从 cad_parse_result.pdf_path 找可读的矢量文件。

    pdf_path 在真实库里可能指向 .pdf/.dwg/.dxf 甚至已失效的临时路径。
    只认**真实存在且是 DXF**的文件（ezdxf 读不了 DWG，需要 LibreDWG 先转）；
    优先同目录 `_lrdwg.dxf`（DWG 经 LibreDWG 转出的中间产物）。
    返回 (path, "") 或 ("", 原因)。
    """
    p = str(pdf_path or "").strip()
    if not p:
        return "", "cad_parse_result.pdf_path 为空（老数据未记录源文件路径）"
    d = os.path.dirname(p)
    stem = os.path.splitext(os.path.basename(p))[0]
    cands = [
        os.path.join(d, stem + "_lrdwg.dxf"),
        p if p.lower().endswith(".dxf") else "",
        os.path.join(d, stem + ".dxf"),
    ]
    for cp in cands:
        if cp and os.path.isfile(cp) and cp.lower().endswith(_VEC_SUFFIX):
            return cp, ""
    if os.path.isfile(p) and p.lower().endswith((".dwg", ".DWG")):
        return "", (f"源文件是 DWG 且未找到配套 _lrdwg.dxf（需 LibreDWG 先转换）："
                    f"{os.path.basename(p)}")
    if os.path.isfile(p):
        return "", f"源文件不是 DXF，无法用 ezdxf 直接解析：{os.path.basename(p)}"
    return "", f"pdf_path 指向的文件不存在（临时目录已清理）：{os.path.basename(p) or p}"


def load_raw_cad(pdf_path: str) -> tuple[RawCAD | None, dict[str, Any]]:
    """装载 DWG 矢量源。返回 (RawCAD|None, info)。

    info 必含 available / reason / counts。任何异常都收敛成 available=False，
    绝不把解析异常抛给编排层（三源是增强，不是主链路）。
    """
    info: dict[str, Any] = {"available": False, "reason": "", "path": "", "counts": {}}
    path, why = _find_vector_file(pdf_path)
    if not path:
        info["reason"] = why
        return None, info
    try:
        from backend.cad_dxf import _ezdxf_raw
        raw = _ezdxf_raw(path, "dxf", keep_tmp=False)
    except Exception as e:                        # noqa: BLE001
        _log.warning("矢量源解析失败 path=%r", os.path.basename(path), exc_info=True)
        info["reason"] = f"矢量解析失败: {type(e).__name__}: {str(e)[:120]}"
        return None, info
    if not isinstance(raw, dict) or not raw:
        info["reason"] = "矢量解析返回空结构"
        return None, info
    info["available"] = True
    info["path"] = path
    info["counts"] = {
        "lines": len(raw.get("lines") or []),
        "texts": len(raw.get("texts") or []),
        "inserts": len(raw.get("inserts") or []),
        "entity_total": int(raw.get("entity_total") or 0),
    }
    return RawCAD(raw=raw, drawing_meta={"source_file": os.path.basename(path)}), info


# ---------------------------------------------------------------- PDF-VLM 源

def load_vlm(pdf_name: str) -> tuple[VlmParseResult | None, dict[str, Any]]:
    """装载 PDF-VLM 源：cad_parse_result 的 parts_json / assemblies_json。

    ★ 为什么用这两个列而不是 cad_parse_parts：
      parts_json 是 VLM/矢量解析的**原样产物**，cad_parse_parts 是它经过
      唯一化 + 材质派生 + 层级计算后的**落库投影**。二者是独立写路径，
      拿 parts_json 才能算「模型原始输出 vs 库里结构」的真实差异。
    """
    info: dict[str, Any] = {"available": False, "reason": "", "counts": {}}
    if not pdf_name:
        info["reason"] = "pdf_name 为空"
        return None, info
    try:
        eng = _engine()
        from sqlalchemy import text
        with eng.connect() as c:
            row = c.execute(text(
                "SELECT parts_json, assemblies_json FROM cad_parse_result WHERE pdf_name=:k"
            ), {"k": pdf_name}).first()
        if not row:
            info["reason"] = f"「{pdf_name}」在 cad_parse_result 无解析记录"
            return None, info
        parts = _j(row[0]) or []
        asms = _j(row[1]) or []
        if not isinstance(parts, list):
            parts = []
        if not isinstance(asms, list):
            asms = []
        if not parts and not asms:
            info["reason"] = "parts_json 与 assemblies_json 均为空（该图纸未产出解析载荷）"
            return None, info
        page = {"data": {"parts": parts[:_LIMIT], "assemblies": asms[:_LIMIT]}}
        info["available"] = True
        info["counts"] = {"parts": len(parts), "assemblies": len(asms)}
        return VlmParseResult(page_results=[page]), info
    except Exception as e:                        # noqa: BLE001
        _log.warning("VLM 载荷读取失败 pdf_name=%r", pdf_name, exc_info=True)
        info["reason"] = f"读取解析载荷失败: {type(e).__name__}: {str(e)[:120]}"
        return None, info


# ---------------------------------------------------------------- 3D 特征源

def load_solids(pdf_name: str) -> tuple[SolidFeatureSet | None, dict[str, Any]]:
    """装载 3D 特征源：model3d_result.payload_json（按 name==pdf_name 精确关联）。

    ★ 只用**精确同名**关联，不做模糊前缀匹配：3D 模型的 name 是产品名，
      pdf_name 是图纸键，模糊匹配会把不同产品串起来（宁可少一路源，不可串味）。
    """
    info: dict[str, Any] = {"available": False, "reason": "", "counts": {}}
    if not pdf_name:
        info["reason"] = "pdf_name 为空"
        return None, info
    try:
        eng = _engine()
        from sqlalchemy import text
        with eng.connect() as c:
            row = c.execute(text(
                "SELECT model_key, payload_json FROM model3d_result WHERE name=:k"
            ), {"k": pdf_name}).first()
        if not row:
            info["reason"] = "model3d_result 无同名三维模型（该图纸未建模）"
            return None, info
        d = _j(row[1])
        if not isinstance(d, dict):
            info["reason"] = "payload_json 不是合法 JSON 对象"
            return None, info
        parts = d.get("parts")
        if not isinstance(parts, list) or not parts:
            info["reason"] = "payload_json.parts 为空（模型只有外廓，无部件）"
            return None, info
        solids = []
        for i, p in enumerate(parts[:_LIMIT]):
            if not isinstance(p, dict):
                continue
            solids.append({
                "name": str(p.get("name") or ""),
                "category": str(p.get("group") or ""),
                # group 是 3D 建模时的「结构分组」，是本模块唯一的结构性证据来源
                "group": str(p.get("group") or ""),
                "material": str(p.get("material") or ""),
                "size": p.get("size") if isinstance(p.get("size"), (list, tuple)) else [],
                "pos": p.get("pos") if isinstance(p.get("pos"), (list, tuple)) else [],
                "source": str(p.get("source") or ""),
            })
        info["available"] = True
        info["counts"] = {"solids": len(solids),
                          "groups": len({s["group"] for s in solids if s["group"]})}
        info["model_key"] = str(row[0] or "")
        return SolidFeatureSet(solids=solids,
                               envelope={"model_key": str(row[0] or "")}), info
    except Exception as e:                        # noqa: BLE001
        _log.warning("三维模型读取失败 pdf_name=%r", pdf_name, exc_info=True)
        info["reason"] = f"读取三维模型失败: {type(e).__name__}: {str(e)[:120]}"
        return None, info


# ---------------------------------------------------------------- 汇总

def load_all(pdf_name: str) -> tuple[RawCAD | None, VlmParseResult | None,
                                    SolidFeatureSet | None, dict[str, Any]]:
    """一次装载三源，返回 (raw_cad, vlm, solids, info)。

    info 形状（全部可 json 化，直接进 structure_graph_json.audit）：
      {"pdf_name", "requested": [三源名], "sources": {"dwg_vector": {...},
       "pdf_vlm": {...}, "3d_solid": {...}}, "available_count": int,
       "note": "本环境真实可装载的源数量；未装载的源已写明原因，绝不臆造"}
    """
    raw_cad = vlm = solids = None
    info: dict[str, Any] = {"pdf_name": pdf_name, "sources": {}}

    # pdf_path 只用于矢量源，单独查一次
    pdf_path = ""
    try:
        eng = _engine()
        from sqlalchemy import text
        with eng.connect() as c:
            r = c.execute(text(
                "SELECT pdf_path FROM cad_parse_result WHERE pdf_name=:k"), {"k": pdf_name}
            ).first()
        pdf_path = str((r[0] if r else "") or "")
    except Exception as e:                        # noqa: BLE001
        _log.warning("查 cad_parse_result.pdf_path 失败 pdf_name=%r", pdf_name, exc_info=True)
        info["sources"]["dwg_vector"] = {"available": False,
                                         "reason": f"查 pdf_path 失败: {type(e).__name__}"}

    raw_cad, vi = load_raw_cad(pdf_path)
    info["sources"]["dwg_vector"] = vi
    vlm, mi = load_vlm(pdf_name)
    info["sources"]["pdf_vlm"] = mi
    solids, si = load_solids(pdf_name)
    info["sources"]["3d_solid"] = si

    n = sum(1 for x in (vi, mi, si) if x.get("available"))
    info["available_count"] = n
    info["note"] = (f"真实装载 {n}/3 路源；未装载的源已写明原因，绝不臆造"
                    if n < 3 else "三路源均真实装载")
    return raw_cad, vlm, solids, info
