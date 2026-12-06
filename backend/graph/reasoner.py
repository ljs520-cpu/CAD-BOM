# -*- coding: utf-8 -*-
"""M6 GNN 推理层：结构补全建议（节点分类 / 链接预测 / 边分类）。

★ 最高优先级铁律（2026-11-13）：**未训练权重绝不产生神经输出落库**。
    torch/dgl/pyg 在本机全部缺失；即使将来装了 torch，只要 config.model_path
    为空或权重文件不存在，就一律走确定性后端。随机初始化的网络输出若写回
    parent/level，会把 BOM 树搞乱——这是不可接受的数据事故。

★ 「不会比现在差」的保证：确定性后端**直接委托既有**
    business_logic.biz_bom_tree_build._compute_part_hierarchy（懒加载），
    产出的 parent/level 与现网落库口径逐字一致 → 写回是幂等 no-op。
    图证据只用于：① 既有层级算不出的行补候选；② 产出审计建议(is_assembly /
    connections) 写进 structure_graph_json，不改结构列。

★ 数据闭环整改（2026-11-13 审计后）：
  · 预测字典键全部改为 row_key_of(pdf_name, seq)，绝不用 fid（fid 真实库大量重复，
    WPDZ 图纸 125 行仅 73 唯一 fid，'E-1' ×44 → 以 fid 为键会覆盖 43 行正确父级）。
  · parent **保留既有原文**，不再 .upper()：以前「before 原文 vs after 大写」会造出
    伪 diff，把库里好好的值改成大写，产生无意义 UPDATE。
  · 删除恒 'P' 的 node_type 占位预测（冗余噪声，且与库中值相同无任何信息量）。

★ 冲突调和：已确认 parent（图号前缀推导 / VLM 高置信）优先级最高，
    GNN/图证据只在 parent 为空、未分类、或父键无法解析时补缺，且必须过
    confidence_threshold，并做环检测（绝不产生自环/互相为父）。
"""
from __future__ import annotations

import os
from typing import Any

from backend.graph.contracts import (
    FusedGraph, GraphTensor, KEY_SCHEMA, StructurePrediction, row_key_of,
)

_DUMMY = {"", "未分类", "UNCATEGORIZED", "其它", "其他", "NONE"}


def _norm(s: Any) -> str:
    return str(s or "").strip().upper()


def _legacy_hierarchy(parts: list[dict[str, Any]],
                      assemblies: list[dict[str, Any]] | None) -> dict[int, dict[str, str]]:
    """委托既有单一真源。失败返回 {}（编排层据此整体降级，绝不臆造层级）。"""
    try:
        from business_logic import biz_bom_tree_build as _bt
        out = _bt._compute_part_hierarchy(parts or [], assemblies or [])
        return out if isinstance(out, dict) else {}
    except Exception as e:                        # noqa: BLE001
        # 层级基线算不出 = 无权写结构列，比写错安全；但这是结构推理失效，必须发声
        print(f"[GNN][warn] 层级基线不可用，结构推理降级: "
              f"{type(e).__name__}: {str(e)[:120]}")
        return {}


def _row_of(row: dict[str, Any], i: int, pdf_name: str) -> str:
    """唯一行键：与 structure_writer / train 完全同口径（seq 先归一成字符串）。"""
    seq = str(row.get("seq") or "").strip() or str(i)
    return row_key_of(pdf_name, seq)


def _graph_candidates(g: FusedGraph) -> dict[str, list[tuple[str, float, str]]]:
    """从 G0 抽取「DB 行 → 候选父(part_no/行键, 分数, 证据)」。

    ★ 键必须是 **DB 行的 row_key**（`pdf|seq`），因为只有它和写回定位同口径。
    ★ 2026-11-14 修（结构性断点）：此前只按 `node.row_key` 出候选，而外部模态
      （VLM/矢量/3D）节点的键是 `vlm|pdf|seq`、`solid:N`，与 DB 行键永不相等 →
      三源即便对齐也零贡献。现在 fusion 已把外部证据**翻译成 DB 行之间的边**，
      因此这里看到的是行 → 行；额外打通「子节点是外部节点、用 part_no 反查行」的兜底。
    """
    out: dict[str, list[tuple[str, float, str]]] = {}

    def _db_rk(node) -> str:
        """取该节点对应的 DB 行键：本身是 DB 行直接用；外部节点按 part_no/名称反查。"""
        if node is None:
            return ""
        if "db" in node.modalities and node.row_key:
            return node.row_key
        # 外部节点兜底：用图注册表里按 part_no 登记的行节点（唯一才命中）
        k = _norm(node.part_no or node.attrs.get("part_no"))
        if not k:
            return ""
        cand = g.registry.get(k) or g.registry.get(k.lower())
        if not cand:
            return ""
        tgt = g.nodes.get(cand)
        if tgt is not None and "db" in tgt.modalities and tgt.row_key:
            return tgt.row_key
        return ""

    def _parent_key(node) -> str:
        """父的**业务键**（part_no）；没有 part_no 时退化为父行的 row_key。"""
        if node is None:
            return ""
        pno = _norm(node.part_no or node.attrs.get("part_no"))
        if pno and pno not in _DUMMY:
            return pno
        return node.row_key if ("db" in node.modalities and node.row_key) else ""

    nodes = g.nodes
    for e in g.edges:
        if e.type == "ASSEMBLY_PARENT" and e.attrs.get("evidence") == "vlm_parent":
            p, c = nodes.get(e.src), nodes.get(e.dst)
            rk = _db_rk(c)
            key = _parent_key(p)
            if rk and key:
                out.setdefault(rk, []).append((key, 0.90, "vlm_parent"))
        elif e.type == "GEOM_ADJACENT":
            a, b = nodes.get(e.src), nodes.get(e.dst)
            if not a or not b:
                continue
            iou = float(e.attrs.get("iou_2d") or 0)
            score = 0.30 + 0.25 * min(max(iou, 0.0), 1.0)
            # 双向候选（邻接是对称的），但分数低于显式 parent
            for x, y in ((a, b), (b, a)):
                rk = _db_rk(x)
                key = _parent_key(y)
                if rk and key:
                    out.setdefault(rk, []).append((key, score, "geom_adjacent"))
    return out


def _detect_cycle(parent_map: dict[str, str], fid: str, cand: str) -> bool:
    """把 cand 设为 fid 的父后是否会成环（沿 parent 链上溯，带步数上限）。"""
    seen = {fid}
    cur = cand
    for _ in range(64):
        if cur in seen:
            return True
        seen.add(cur)
        nxt = parent_map.get(cur)
        if not nxt or nxt in _DUMMY:
            return False
        cur = nxt
    return True


def _deterministic(g: FusedGraph, tensor: GraphTensor,
                   parts: list[dict[str, Any]],
                   assemblies: list[dict[str, Any]] | None,
                   cfg: dict[str, Any]) -> StructurePrediction:
    """确定性后端：基线口径 + 保守补缺 + 图证据审计建议。"""
    pred = StructurePrediction(backend="deterministic", key_schema=KEY_SCHEMA)
    thr = float(cfg.get("confidence_threshold", 0.65))
    hier = _legacy_hierarchy(parts, assemblies)
    cands = _graph_candidates(g)

    # 已有 parent 集合（用于补缺时做环检测）。同时登记 row_key 与 part_no 两种查法，
    # 保证沿「父键」链上溯时能命中，而不是只认行键。
    parent_map: dict[str, str] = {}
    for i, row in enumerate(parts or []):
        rk = _row_of(row, i, g.pdf_name)
        pv = _norm(row.get("parent") or "")
        parent_map[rk] = pv
        pno = _norm(row.get("part_no"))
        if pno:
            parent_map.setdefault(pno, pv)

    # 1) 基线：逐行沿用既有层级口径（幂等，绝不改变已确认结构）
    #    ★ parent 用**原文**，绝不 upper；一行一个唯一键，杜绝同 fid 覆盖。
    for i, row in enumerate(parts or []):
        rk = _row_of(row, i, g.pdf_name)
        h = hier.get(i)
        if not h:
            pred.warnings.append(f"seq={i} 层级基线缺失，保持原值不动")
            continue
        p = str(h.get("parent") or "").strip()
        pred.parent[rk] = (p, 1.0 if p else 0.0)
        try:
            pred.level[rk] = int(float(h.get("level") or 0))
        except (TypeError, ValueError):
            pred.level[rk] = 0
        # node_type 恒 'P' 的占位预测已删除：与库中值相同，纯冗余。

    # 2) 保守补缺：只对「基线 parent 为空」的行，采纳高置信图候选
    for i, row in enumerate(parts or []):
        rk = _row_of(row, i, g.pdf_name)
        cur = pred.parent.get(rk, ("", 0.0))[0]
        if _norm(cur) and _norm(cur) not in _DUMMY:
            continue
        opts = sorted(cands.get(rk, []), key=lambda t: -t[1])
        for key, score, evidence in opts:
            if score < thr:
                break
            if key == _norm(row.get("part_no")):
                continue                        # 自环
            if _detect_cycle(parent_map, rk, key):
                continue
            pred.parent[rk] = (key, score)
            pred.level[rk] = 1
            pred.warnings.append(f"seq={i} 图证据补父 {key}({evidence},{score:.2f})")
            break

    # 3) 审计建议（不写回结构列）：装配体倾向 / 连接关系
    for nid, n in g.nodes.items():
        if n.type in ("PdfAssembly", "VecBlock"):
            pred.is_assembly[nid] = 0.9
        elif n.type == "Solid3D" and n.attrs.get("role"):
            pred.is_assembly[nid] = 0.6
    for e in g.edges:
        if e.type != "GEOM_ADJACENT":
            continue
        a, b = g.nodes.get(e.src), g.nodes.get(e.dst)
        if not a or not b:
            continue
        iou = float(e.attrs.get("iou_2d") or 0)
        typ = "insert" if iou > 0.75 else ("screw" if iou > 0.35 else "none")
        pred.connections.append((e.src, e.dst, typ, round(iou, 4)))

    scores = [v[1] for v in pred.parent.values()]
    pred.confidence = round(sum(scores) / len(scores), 4) if scores else 0.0
    return pred


# ---------------- 可选 GNN 后端 ----------------

def gnn_available(cfg: dict[str, Any] | None = None) -> tuple[bool, str]:
    """探测神经后端是否**真正可用**（torch + 权重文件），不 import 也不抛。"""
    try:
        import importlib.util
        if importlib.util.find_spec("torch") is None:
            return False, "torch 未安装"
    except Exception:                            # noqa: BLE001
        return False, "torch 探测失败"
    from backend.graph.config import load_gnn_config
    c = cfg or load_gnn_config()
    mp = str(c.get("model_path") or "").strip()
    if not mp:
        return False, "未配置 model_path（禁止未训练权重落库）"
    if not os.path.isfile(mp):
        return False, f"权重文件不存在: {mp}"
    return True, "ok"


def _gnn_refine(g: FusedGraph, tensor: GraphTensor,
                base: StructurePrediction,
                cfg: dict[str, Any]) -> StructurePrediction:
    """可选神经后端：2 层消息传递产出节点嵌入，只用于**校准置信度**，
    不直接覆盖 parent（结构仍由确定性基线 + 图证据决定）。

    ★ 这样即使权重质量一般，最坏情况也只是「补缺建议的排序变化」，
      绝不会把已确认的 parent 改坏。真正端到端神经推理留给 train.py 产出
      经验证的权重后再放开（届时由 config 显式开启）。
    """
    try:
        import torch                              # 可选依赖，函数内懒加载
    except Exception as e:                        # noqa: BLE001
        base.warnings.append(f"gnn 后端加载失败，保持确定性结果: {type(e).__name__}")
        return base

    ok, why = gnn_available(cfg)
    if not ok:
        base.warnings.append(f"gnn 后端不可用: {why}")
        return base

    n = len(tensor.node_ids)
    if n == 0 or not tensor.features:
        return base
    try:
        x = torch.tensor(tensor.features, dtype=torch.float32)
        # 邻接（无向化，含自环）——纯 torch，不依赖 dgl/pyg
        adj = torch.eye(n)
        for (s, d) in tensor.edge_index:
            if 0 <= s < n and 0 <= d < n:
                adj[s, d] = 1.0
                adj[d, s] = 1.0
        deg = adj.sum(dim=1, keepdim=True).clamp(min=1.0)
        adj = adj / deg
        # 两层消息传递（固定平滑，无随机参数 → 输出确定）
        for _ in range(2):
            x = adj @ x
        # 结构嵌入的「邻居一致性」当作补缺建议的校准分
        norm = torch.norm(x, dim=1, keepdim=True).clamp(min=1e-6)
        xn = x / norm
        sim = (xn @ xn.t()).mean(dim=1)
        coherence = float(sim.mean().item())
        coherence = max(0.0, min(1.0, coherence))
        base.backend = "gnn+deterministic"
        base.confidence = round(0.5 * base.confidence + 0.5 * coherence, 4)
        base.warnings.append(f"gnn 消息传递完成，结构一致性={coherence:.3f}（未改 parent）")
    except Exception as e:                        # noqa: BLE001
        base.warnings.append(f"gnn 推理异常，保持确定性结果: {type(e).__name__}")
    return base


def predict(g: FusedGraph, tensor: GraphTensor,
            parts: list[dict[str, Any]],
            assemblies: list[dict[str, Any]] | None = None,
            cfg: dict[str, Any] | None = None) -> StructurePrediction:
    """M6 主入口。永远返回 StructurePrediction，绝不抛（编排层要能降级）。"""
    from backend.graph.config import load_gnn_config
    c = cfg or load_gnn_config()
    try:
        base = _deterministic(g, tensor, parts or [], assemblies, c)
    except Exception as e:                        # noqa: BLE001
        base = StructurePrediction(backend="deterministic", key_schema=KEY_SCHEMA,
                                   warnings=[f"确定性推理异常: {type(e).__name__}"])
    # 只有「装了 torch + 有验证权重 + 显式启用」才走神经校准
    if bool(c.get("model_path")):
        base = _gnn_refine(g, tensor, base, c)
    return base
