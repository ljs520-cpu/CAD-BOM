# -*- coding: utf-8 -*-
"""GNN 结构推理器端点（可选旁路，默认关闭，零侵入既有解析链路）。

★ 设计约束（2026-11-13）：
  · 本模块**只在导入期依赖 fastapi/pydantic**（项目既有依赖），
    绝不 import backend.graph / torch / sqlalchemy —— 全部函数内懒加载，
    保证 web_api 注入本 router 时不会因为可选依赖缺失而启动失败。
  · 所有 handler 异常收敛成 `{ok:False, error}`，绝不抛 500 打断请求。
  · 端点 operationId 全局唯一（函数名带 gnn_ 前缀）、每个都带 tags（router 级）。
  · **不改既有函数**：读 parts 走独立实现（直查 cad_parse_parts 真列），
    不碰 db_load_parse / db_save_parse / build_tree 任何一行。

端点：
  GET  /api/gnn/status              配置与后端可用性（只读，无副作用）
  POST /api/gnn/structure/preview   演练（强制 dry_run，只算差异不写库）
  POST /api/gnn/structure/apply     执行结构补全（需 config.enabled=true）
  GET  /api/gnn/structure/audit     读回某图纸最近一次审计载荷
  POST /api/gnn/structure/check     结构校验（只读对账，永不写库；2026-11-14 新增）

★ 2026-11-14 角色调整（实测后）：
  全库 28 图 / 887 行 dry_run 证明「补全」路径 changed=0、fill=0 —— 326 行空父
  100% 是 level=1 的根，真缺口=0；143 行悬空父图证据也给不出可解析候选。
  因此新增 /structure/check：把同一批证据（VLM 父级声明等）用于**验错**而非改写。
  它是本 router 里唯一**不写库、不需要 enabled=true**的端点，可安全接入体检报告。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict

router = APIRouter(prefix="/api/gnn", tags=["GNN结构推理"])


class _StructureIn(BaseModel):
    """结构推理请求体。"""
    model_config = ConfigDict(extra="ignore")
    pdf_name: str = ""
    dry_run: bool = False
    # 允许界面传参覆盖（不改变 config_app.json），仅本次调用生效
    confidence_threshold: float | None = None
    write_level: bool | None = None
    write_node_type: bool | None = None
    # ★ 是否从真实数据源（DXF / parts_json / model3d_result）自动装配三源。
    #   默认 True：装配器只读、取不到就明确报原因，绝不臆造；
    #   设为 False 时退回「仅 DB 单源」旧行为（便于对照实验）。
    auto_sources: bool = True


def _cfg(override: dict[str, Any] | None = None) -> dict[str, Any]:
    """读配置 + 本次调用覆盖。永远返回 dict，配置异常回落默认（enabled=false）。"""
    try:
        from backend.graph.config import load_gnn_config
        c = load_gnn_config()
    except Exception:                            # noqa: BLE001
        # silent-by-design: 配置读不了 = 关闭，绝不误启用
        return {"enabled": False, "_config_error": True}
    for k, v in (override or {}).items():
        if v is not None and k in c:
            c[k] = v
    return c


def _read_parts(pdf_name: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """直查 cad_parse_parts 真列 + cad_parse_result.assemblies_json。

    返回 (parts, assemblies, error)。任何 DB 异常都收敛成 error，不抛。
    ★ 只 SELECT，不改任何既有读写函数；带列名探测兼容老库缺列。
    ★ 2026-11-14：额外带上 net_l/net_w/net_h（净尺寸）—— 三源对齐要用尺寸证据，
      缺了它跨模态只能按名称对齐（真实库名称对齐实测 0 命中）。
    """
    if not pdf_name or not pdf_name.strip():
        return [], [], "pdf_name 不能为空"
    try:
        from common.db_common import engine as _engine_factory
        from sqlalchemy import text
        eng = _engine_factory()
        with eng.connect() as c:
            cols = {str(r[0]).lower() for r in c.execute(text(
                "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_NAME='cad_parse_parts'")).all()}
            wanted = ["seq", "part_no", "name", "parent", "level", "node_type",
                      "fid", "source", "make_type", "material", "spec", "qty",
                      "extra_json", "net_l", "net_w", "net_h"]
            present = [w for w in wanted if w in cols]
            if "seq" not in present:
                return [], [], "cad_parse_parts 缺 seq 列，拒绝推理（防全表误更新）"
            sel = ", ".join(present)
            rows = c.execute(text(
                f"SELECT {sel} FROM cad_parse_parts WHERE pdf_name=:k ORDER BY seq"
            ), {"k": pdf_name}).mappings().all()
            parts = [dict(r) for r in rows]
            # ★ extra_json 只作为**原始列**传入，由 fusion 层自行解析。
            #   绝不往 parts 行写 `_ex` 之类的内存下划线键：
            #   test_part_schema_internal_keys 禁止未登记标记，且 parts 行必须与
            #   DB 列一致（数据闭环：不把非持久化字段混进落库行契约）。
            try:
                ar = c.execute(text(
                    "SELECT assemblies_json FROM cad_parse_result WHERE pdf_name=:k"
                ), {"k": pdf_name}).first()
            except Exception:                    # noqa: BLE001
                # silent-by-design: 老库无该表/列 → 无部件节点，仍可跑
                ar = None
        asms: list[dict[str, Any]] = []
        if ar and ar[0]:
            import json
            try:
                v = json.loads(ar[0])
                if isinstance(v, list):
                    asms = [x for x in v if isinstance(x, dict)]
            except (ValueError, TypeError):
                asms = []
        if not parts:
            return [], asms, f"「{pdf_name}」在 cad_parse_parts 无部件行"
        return parts, asms, ""
    except Exception as e:                        # noqa: BLE001
        return [], [], f"读取失败: {type(e).__name__}: {str(e)[:160]}"


def _run(payload: _StructureIn, force_dry: bool) -> dict[str, Any]:
    try:
        c = _cfg({
            "confidence_threshold": payload.confidence_threshold,
            "write_level": payload.write_level,
            "write_node_type": payload.write_node_type,
        })
        if force_dry:
            c["dry_run"] = True
        elif payload.dry_run:
            c["dry_run"] = True

        # 关闭态：status/preview 允许查看「如果启用会怎样」，apply 明确拒绝
        if not c.get("enabled") and not force_dry and not payload.dry_run:
            return {"ok": False, "error": "gnn.enabled=false（默认关闭）。"
                    "请先在 config_app.json 开启，或改用 /preview 演练。",
                    "skipped": True}

        parts, asms, err = _read_parts(payload.pdf_name)
        if err:
            return {"ok": False, "error": err}

        # preview 即使 enabled=false 也要能演示：临时打开总闸但不写库
        run_cfg = dict(c)
        if force_dry or payload.dry_run:
            run_cfg["enabled"] = True

        # ★ 三源真实装配（2026-11-14）：此前 raw_cad/vlm/solids 恒为 None，
        #   「三源融合」在真实链路里从没发生过（audit 永远 db_only）。
        #   装配器只读、取不到就写明原因（sources_info 原样进 audit），绝不臆造。
        raw_cad = vlm = solids = None
        sources_info: dict[str, Any] = {"available_count": 0, "note": "未装配（auto_sources=false）",
                                        "sources": {}}
        if payload.auto_sources:
            try:
                from backend.graph.sources import load_all
                raw_cad, vlm, solids, sources_info = load_all(payload.pdf_name)
            except Exception as e:                # noqa: BLE001
                sources_info = {"available_count": 0,
                                "note": f"三源装配失败（已降级为 DB 单源）: "
                                        f"{type(e).__name__}: {str(e)[:120]}",
                                "sources": {}}

        from backend.graph import run_structure_reasoning
        res = run_structure_reasoning(
            pdf_name=payload.pdf_name, parts=parts, assemblies=asms, cfg=run_cfg,
            raw_cad=raw_cad, vlm=vlm, solids=solids, sources_info=sources_info,
        )
        # ★ 输入完整性告警（不静默）：部件表缺失 / extra_json 列缺失都会削弱层级口径。
        #   放在最前面，避免被大量逐行置信度告警淹没。
        input_warns: list[str] = []
        if not asms:
            input_warns.append(
                "assemblies_json 为空：部件表缺失，层级基线只能按名称归一，结果仅供参考")
        if parts and "extra_json" not in parts[0]:
            input_warns.append("cad_parse_parts 缺 extra_json 列：部件/材料身份判据不可用")
        # ★ 三源不可用必须显式告知：缺哪一路、为什么缺，不许含糊成「多源融合」
        if sources_info.get("available_count", 0) == 0 and payload.auto_sources:
            input_warns.append(
                "三源全部不可用（DXF/解析载荷/三维模型均未取到）：本次结论仅基于 DB 单源，"
                "跨模态证据为零（详见 audit.sources_info 的逐源原因）")
        warnings = input_warns + list(res.warnings)
        return {
            "ok": bool(res.ok),
            "pdf_name": res.pdf_name,
            "run_id": res.run_id,
            "dry_run": bool(res.dry_run),
            "rows_scanned": res.rows_scanned,
            "rows_updated": res.rows_updated,
            "rows_skipped": res.rows_skipped,
            "changed": res.changed[:200],
            "warnings": warnings[:50],
            "error": res.error,
            "sources_info": sources_info,
            "audit": res.structure_graph_json,
        }
    except Exception as e:                        # noqa: BLE001
        return {"ok": False, "error": f"gnn 编排异常: {type(e).__name__}: {str(e)[:160]}"}


@router.get("/status")
def gnn_status():
    """配置快照 + 后端可用性（只读、无副作用）。"""
    try:
        c = _cfg()
        from backend.graph.reasoner import gnn_available
        ok, why = gnn_available(c)
        return {
            "ok": True,
            "enabled": bool(c.get("enabled")),
            "model_path": str(c.get("model_path") or ""),
            "confidence_threshold": c.get("confidence_threshold"),
            "max_nodes": c.get("max_nodes"),
            "write_node_type": bool(c.get("write_node_type")),
            "gnn_backend_ready": ok,
            "gnn_backend_reason": why,
            "fallback": "deterministic（委托既有 _compute_part_hierarchy 口径）",
        }
    except Exception as e:                        # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}


@router.post("/structure/preview")
def gnn_structure_preview(payload: _StructureIn):
    """演练：强制 dry_run，只算差异不写库（enabled=false 时也可安全调用）。"""
    return _run(payload, force_dry=True)


@router.post("/structure/apply")
def gnn_structure_apply(payload: _StructureIn):
    """执行结构补全（需 config.enabled=true；默认写 parent/level + 审计载荷）。"""
    return _run(payload, force_dry=False)


@router.post("/structure/check")
def gnn_structure_check(payload: _StructureIn):
    """结构校验：把已落库的 BOM 结构对账成一份诊断报告。**只读，绝不写库。**

    ★ 与 /structure/preview、/structure/apply 的根本区别：
      · preview/apply 走 GNN 写回路径（会 UPDATE parent/level，需 enabled=true）；
      · 本端点走 `backend.graph.checker`，**只有 SELECT**，不需要 enabled=true，
        `writes` 恒为 0（有红线测试断言）。

    ★ 为什么要有它（2026-11-14 实测结论）：
      全库 887 行里「能补而没补」的真缺口为 0，写回只会是纯风险。但同一批证据
      可以用来**验错**：143 行悬空父、15 组身份歧义、以及 VLM 父级与库内不一致。
      这些是不会自动修复、但必须让人看见的坏数据。

    ★ 绝不臆造：VLM 父级只在「两侧都可解析」时才报冲突；层级只在父能唯一落到
      某一行时才判定，否则一律不报（避免拿猜出来的层级当缺陷）。
    """
    try:
        parts, asms, err = _read_parts(payload.pdf_name)
        if err:
            return {"ok": False, "error": err}

        vlm, vlm_info = None, {"available": False, "reason": "未装配（auto_sources=false）"}
        if payload.auto_sources:
            try:
                from backend.graph.sources import load_vlm
                vlm, vlm_info = load_vlm(payload.pdf_name)
            except Exception as e:                # noqa: BLE001 —— silent-by-design: 原因随 vlm_info 回前端
                vlm_info = {"available": False,
                            "reason": f"VLM 载荷装配失败: {type(e).__name__}: {str(e)[:120]}"}

        from backend.graph.checker import check_structure, ISSUE_LABELS
        rep = check_structure(payload.pdf_name, parts, asms, vlm)
        rep["vlm_source"] = vlm_info
        rep["issue_labels"] = ISSUE_LABELS
        # 结构化摘要：前端直接拿去渲染「N 处硬伤 / M 处隐患」，不用自己数
        rep["summary"] = {
            "rows": rep["rows"],
            "hard": rep.get("hard_count", 0),
            "soft": rep.get("soft_count", 0),
            "by_type": rep.get("counts", {}),
            "verdict": ("结构干净" if not rep.get("counts")
                        else f"{rep.get('hard_count', 0)} 处硬伤 / "
                             f"{rep.get('soft_count', 0)} 处隐患需人工复核"),
        }
        return {"ok": True, "pdf_name": payload.pdf_name, "check": rep}
    except Exception as e:                        # noqa: BLE001 —— silent-by-design: error 字段回前端
        return {"ok": False, "error": f"结构校验异常: {type(e).__name__}: {str(e)[:160]}"}


@router.get("/structure/audit")
def gnn_structure_audit(pdf_name: str = ""):
    """读回最近一次审计载荷（可追溯/回滚依据）。"""
    if not pdf_name:
        return {"ok": False, "error": "pdf_name 不能为空"}
    try:
        from common.db_common import engine as _engine_factory
        from sqlalchemy import text
        eng = _engine_factory()
        with eng.connect() as c:
            try:
                row = c.execute(text(
                    "SELECT structure_graph_json FROM cad_parse_result WHERE pdf_name=:k"
                ), {"k": pdf_name}).first()
            except Exception:                    # noqa: BLE001
                # silent-by-design: 老库无该列 → 明确告知未落审计
                return {"ok": False, "error": "库无 structure_graph_json 列（尚未启用过结构推理）"}
        if not row or not row[0]:
            return {"ok": True, "pdf_name": pdf_name, "audit": None,
                    "msg": "尚无审计记录"}
        import json
        try:
            return {"ok": True, "pdf_name": pdf_name, "audit": json.loads(row[0])}
        except (ValueError, TypeError):
            return {"ok": False, "error": "审计载荷不是合法 JSON"}
    except Exception as e:                        # noqa: BLE001
        return {"ok": False, "error": f"读取失败: {type(e).__name__}: {str(e)[:160]}"}
