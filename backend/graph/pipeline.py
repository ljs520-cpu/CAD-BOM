# -*- coding: utf-8 -*-
"""全链路编排：多源输入 → 融合 → 图建模 → 推理 → 结构补全（M4→M5→M6→M7）。

★ 这是对外唯一入口（`run()`）。设计要点：
  · **总闸**：config.enabled=false（默认）→ 立即返回 no-op，不加载任何下游模块，
    不碰 DB、不算图，性能开销 = 一次配置读取。现有解析链路完全无感。
  · **降级**：任一模块异常都收敛成 StructureWriteResult.error 或 no-op，
    绝不向调用方抛（调用方是可选端点，不能把整个请求打挂）。
  · **数据闭环校验**：落库前后核对「行数 / seq 集合 / 只改结构列」，
    前置校验在 structure_writer.compute_changes 完成，此处再做一次汇总断言。
  · **可追溯**：每次运行带 run_id + 时间戳 + 各阶段耗时，写进审计载荷。
"""
from __future__ import annotations

import time
from typing import Any

from backend.graph.contracts import (
    RawCAD, SolidFeatureSet, StructureWriteResult, VlmParseResult,
)


def run(*, pdf_name: str = "",
        parts: list[dict[str, Any]] | None = None,
        assemblies: list[dict[str, Any]] | None = None,
        raw_cad: RawCAD | None = None,
        vlm: VlmParseResult | None = None,
        solids: SolidFeatureSet | None = None,
        cfg: dict[str, Any] | None = None,
        eng=None,
        sources_info: dict[str, Any] | None = None) -> StructureWriteResult:
    """执行（或跳过）结构推理。永远返回 StructureWriteResult，绝不抛。"""
    from backend.graph.config import load_gnn_config, is_enabled
    c = cfg or load_gnn_config()

    if not is_enabled(c):
        return StructureWriteResult(
            ok=True, pdf_name=pdf_name, dry_run=True,
            warnings=["gnn.enabled=false（默认）：跳过结构推理，现有链路零变化"],
            error="",
            structure_graph_json={"skipped": True, "reason": "disabled"},
        )

    t0 = time.perf_counter()
    timings: dict[str, float] = {}
    try:
        # 规模前置保护：一张异常大图直接拒绝，避免建图阶段吃满内存/CPU
        n_parts = len(parts or [])
        if n_parts > int(c.get("max_nodes", 5000)):
            return StructureWriteResult(
                ok=False, pdf_name=pdf_name,
                error=f"部件数 {n_parts} 超过 max_nodes={c['max_nodes']}，拒绝建图",
            )

        from backend.graph.fusion import build_graph
        from backend.graph.builder import to_tensor
        from backend.graph.reasoner import predict
        from backend.graph.structure_writer import apply

        t = time.perf_counter()
        g = build_graph(raw_cad, vlm, solids, pdf_name=pdf_name,
                        parts=parts, assemblies=assemblies, cfg=c)
        timings["fusion_s"] = round(time.perf_counter() - t, 4)

        if g.meta.get("truncated"):
            # 图被截断 → 结构结论不完整，绝不拿半张图去写库
            return StructureWriteResult(
                ok=False, pdf_name=pdf_name,
                error="图规模超限被截断，结构推理放弃（避免不完整结论落库）",
                structure_graph_json={"fused_graph": g.meta},
            )

        t = time.perf_counter()
        tensor = to_tensor(g, c)
        timings["builder_s"] = round(time.perf_counter() - t, 4)
        if tensor.meta.get("reason") in ("empty_graph", "build_failed"):
            return StructureWriteResult(
                ok=False, pdf_name=pdf_name,
                error=f"图建模失败: {tensor.meta.get('reason')}",
                structure_graph_json={"tensor": dict(tensor.meta)},
            )

        t = time.perf_counter()
        pred = predict(g, tensor, parts or [], assemblies, c)
        timings["reasoner_s"] = round(time.perf_counter() - t, 4)

        t = time.perf_counter()
        # ★ assemblies 必须传给 writer：部件键只在 assemblies_json 里，
        #   writer 的「父键可解析」判据缺了它就会把真实部件父级误判悬空并抹成根。
        res = apply(pred, parts or [], pdf_name, c, eng=eng, graph=g, tensor=tensor,
                    assemblies=assemblies)
        timings["writer_s"] = round(time.perf_counter() - t, 4)

        # 汇总可追溯信息（不覆盖 res 里已有的审计字段）
        res.structure_graph_json.setdefault("timings", timings)
        res.structure_graph_json["total_s"] = round(time.perf_counter() - t0, 4)
        res.structure_graph_json["backend"] = pred.backend
        res.structure_graph_json["key_schema"] = pred.key_schema
        res.structure_graph_json["confidence"] = pred.confidence
        # ★ 置信度不是神经模型输出，必须标明来源，避免被误读为「模型把握」
        res.structure_graph_json["confidence_source"] = (
            "deterministic_score_mean" if pred.backend == "deterministic"
            else "gnn_calibrated")
        res.structure_graph_json["prediction_warnings"] = pred.warnings[:50]
        res.structure_graph_json["fused_graph"] = {
            "counts": g.meta.get("counts", {}),
            "aligned_pairs": g.meta.get("aligned_pairs", 0),
            # ★ 显式标注哪几路源真正可用，杜绝「三源融合」的误导性表述
            "sources_available": g.meta.get("sources_available", {}),
            "fusion_mode": g.meta.get("fusion_mode", "unknown"),
            "align_skipped_reason": g.meta.get("align_skipped_reason", ""),
            # ★ 证据落地：外部源「有数据」≠「能补结构」。这三个数必须一起看：
            #   external_linked_rows = 真正对上了 DB 行的外部节点数
            #   vlm_parent_edges / solid_group_edges = 翻译成 DB 行之间边的条数
            "external_linked_rows": g.meta.get("external_linked_rows", 0),
            "external_unlinked_count": g.meta.get("external_unlinked_count", 0),
            "vlm_parent_edges": g.meta.get("vlm_parent_edges", 0),
            "solid_group_edges": g.meta.get("solid_group_edges", 0),
            "external_unlinked": g.meta.get("external_unlinked", []),
        }
        # 闭环可核验：预测键数 / 扫描行数 一起落审计
        res.structure_graph_json["prediction_keys"] = len(pred.parent)
        res.structure_graph_json["rows_scanned"] = len(parts or [])
        # ★ 三源装配的真实情况（每源可用性 + 不可用原因），由 router 装配器给出。
        #   不传则不写该键（保持旧载荷形状），传了必须原样落审计以便复核。
        if sources_info:
            res.structure_graph_json["sources_info"] = sources_info

        # 闭环一致性断言（纯计算，不写库）：行数守恒 + 键数守恒 + 只改结构列
        if res.ok and not c.get("dry_run"):
            if res.rows_scanned != len(parts or []):
                res.ok = False
                res.error = "闭环校验失败：扫描行数与输入行数不一致"
            if res.ok and pred.parent and len(pred.parent) != len(parts or []):
                res.ok = False
                res.error = "闭环校验失败：预测键数与部件行数不一致（疑似同键覆盖）"
            for ch in res.changed:
                if set(ch.get("diff") or {}) - {"parent", "level", "node_type"}:
                    res.ok = False
                    res.error = "闭环校验失败：出现非结构列写入"
                    break
        return res
    except Exception as e:                        # noqa: BLE001
        print(f"[GNN][warn] pipeline 异常，已降级不影响主链路: "
              f"{type(e).__name__}: {str(e)[:160]}")
        return StructureWriteResult(
            ok=False, pdf_name=pdf_name,
            error=f"pipeline 异常（已降级，不影响主链路）: {type(e).__name__}: {str(e)[:160]}",
            structure_graph_json={"timings": timings},
        )
