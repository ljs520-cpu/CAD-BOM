# -*- coding: utf-8 -*-
"""M4 三源融合层：把 DWG 矢量 / PDF-VLM / 3D 特征归一化成初始异构图 G0。

★ 性能（避免瓶颈）：
  · 跨模态对齐绝不 O(N²) 两两比：先用 `part_no` / `name` 归一化建倒排索引，
    只对**同桶候选**算 IoU；未命中桶的实体不做几何比较。
  · GEOM_ADJACENT 用**均匀网格空间索引**（cell = 平均 bbox 尺度），只比较
    同格及相邻 8 格的实体，复杂度近似 O(N)。
  · 节点/边总数受 config.max_nodes / max_edges 硬上限，超限即拒绝并降级，
    绝不让一张异常大图拖垮服务。
  · 全程纯 Python + 标准库，不 import shapely/networkx/torch（保持零依赖）。

★ 数据闭环（不丢不重）：
  · 每个输入实体**必产一个节点**，对齐失败保留独立节点（绝不丢弃）。
  · 对齐合并只发生在 CROSS_MODAL_ALIGN 命中时，合并后 sources 保留全部源引用，
    可追溯到原图元/页/3D 件。
  · fid 沿用 `pdf_name#seq`；部件 node_key 用 part_no（同既有口径）。
"""
from __future__ import annotations

import math
import re
from typing import Any

from backend.graph.contracts import (
    FusedGraph, GraphEdge, GraphNode, RawCAD, SolidFeatureSet, VlmParseResult,
    row_key_of,
)

# ---------- 归一化工具（与既有 _norm_name / _base_pno 口径对齐，但不硬依赖它们，
#            避免融合层因业务模块重构而崩；这里只做「比较键」，不写库） ----------

_PNO_SUFFIX = re.compile(r"-(?:D|M)\d+$", re.I)


def _norm_key(s: Any) -> str:
    """比较键：去空白、大写、去尾 -D/-M 数字后缀。仅用于对齐，不改任何业务值。"""
    v = str(s or "").strip().upper()
    if not v:
        return ""
    return _PNO_SUFFIX.sub("", v)


def _norm_name(s: Any) -> str:
    return re.sub(r"[\s\u3000_\-()（）]+", "", str(s or "")).strip().upper()


def _extra_of(row: dict[str, Any]) -> dict[str, Any]:
    """读 cad_parse_parts.extra_json，取部件/材料身份判据（category / _selfmat）。

    ★ 只**读**不写：绝不往 parts 行塞 `_ex` 等内存下划线键
      （test_part_schema_internal_keys 禁止未登记标记；parts 行必须与 DB 列一致）。
    兼容三种输入：已解析 dict（测试桩）/ extra_json 是 dict / extra_json 是 JSON 字符串。
    """
    ex = row.get("_ex")
    if isinstance(ex, dict):
        return ex
    raw = row.get("extra_json")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            import json
            v = json.loads(raw)
            return v if isinstance(v, dict) else {}
        except (ValueError, TypeError):
            # 窄捕获：畸形 extra_json 按空处理，不拖垮建图；材料判据降级为假
            return {}
    return {}


def _bbox_of(attrs: dict[str, Any]) -> tuple[float, float, float, float] | None:
    """从多种异构 attrs 里安全取 2D bbox，返回 (x0,y0,x1,y1)；无有效值返回 None。"""
    for key in ("bbox_2d", "bbox", "bbox2"):
        b = attrs.get(key)
        if isinstance(b, (list, tuple)) and len(b) == 4:
            try:
                x0, y0, x1, y1 = (float(v) for v in b)
                if math.isfinite(x0) and math.isfinite(y0) and math.isfinite(x1) and math.isfinite(y1):
                    return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
            except (TypeError, ValueError):
                continue
    # INSERT 的 pos + bbox 组合（cad_dxf 输出）
    b = attrs.get("bbox")
    if isinstance(b, dict):
        try:
            return (float(b["x0"]), float(b["y0"]), float(b["x1"]), float(b["y1"]))
        except (KeyError, TypeError, ValueError):
            pass
    return None


def _iou(a: tuple[float, float, float, float] | None,
         b: tuple[float, float, float, float] | None) -> float:
    if not a or not b:
        return 0.0
    ix = min(a[2], b[2]) - max(a[0], b[0])
    iy = min(a[3], b[3]) - max(a[1], b[1])
    if ix <= 0 or iy <= 0:
        return 0.0
    inter = ix * iy
    ua = (a[2] - a[0]) * (a[3] - a[1])
    ub = (b[2] - b[0]) * (b[3] - b[1])
    union = ua + ub - inter
    return inter / union if union > 0 else 0.0


def _dims_of(attrs: dict[str, Any]) -> tuple[float, float, float]:
    """3D size:[W,D,H] → 归一化排序后的三元组（用于尺寸一致性比较，不换算单位）。"""
    sz = attrs.get("size")
    if isinstance(sz, (list, tuple)) and len(sz) >= 3:
        try:
            v = sorted(float(x) for x in sz[:3])
            if all(math.isfinite(x) for x in v):
                return (v[0], v[1], v[2])
        except (TypeError, ValueError):
            pass
    return (0.0, 0.0, 0.0)


# ---------- 图构建助手 ----------

class _Builder:
    """内部累加器：保证「输入实体数 == 节点数」可核对。"""

    def __init__(self, pdf_name: str, max_nodes: int, max_edges: int):
        self.g = FusedGraph(pdf_name=pdf_name)
        self.max_nodes = max_nodes
        self.max_edges = max_edges
        self._truncated = False

    def add_node(self, node: GraphNode) -> bool:
        if node.id in self.g.nodes:
            return False
        if len(self.g.nodes) >= self.max_nodes:
            self._truncated = True
            return False
        self.g.nodes[node.id] = node
        self.g.adj.setdefault(node.id, [])
        # ★ registry 主键用唯一行键；fid 只作兼容回落（真实库 fid 可重复，禁作主键）
        if node.row_key:
            self.g.registry.setdefault(node.row_key, node.id)
        elif node.fid:
            self.g.registry.setdefault(node.fid, node.id)
        if node.part_no:
            self.g.registry.setdefault(_norm_key(node.part_no), node.id)
        return True

    def add_edge(self, edge: GraphEdge) -> bool:
        if edge.src not in self.g.nodes or edge.dst not in self.g.nodes:
            return False
        if len(self.g.edges) >= self.max_edges:
            self._truncated = True
            return False
        idx = len(self.g.edges)
        self.g.edges.append(edge)
        self.g.adj.setdefault(edge.src, []).append(idx)
        return True


def _edge(src: str, dst: str, typ: str, **attrs: Any) -> GraphEdge:
    return GraphEdge(src=src, dst=dst, type=typ, attrs=attrs)


# ---------- 三源实体抽取（容错：任何一路缺失/畸形都跳过，不抛） ----------

_ITER_LIMIT = 100000   # 单类别图元硬上限，防畸形输入内存爆炸


def _extract_vec(raw: dict[str, Any]) -> tuple[list[GraphNode], list[GraphNode]]:
    """返回 (VecEntity 列表, VecBlock 列表)。raw 直接取 cad_dxf 的 out.raw。"""
    ents: list[GraphNode] = []
    blocks: list[GraphNode] = []
    ent_key = {
        "lines": "LINE", "circles": "CIRCLE", "arcs": "ARC", "polylines": "POLYLINE",
        "texts": "TEXT", "dims": "DIMENSION", "leaders": "LEADER",
    }
    for key, etype in ent_key.items():
        seq = raw.get(key) or []
        if not isinstance(seq, list):
            continue
        for i, e in enumerate(seq[:_ITER_LIMIT]):
            if not isinstance(e, dict):
                continue
            b = _bbox_of(e)
            attrs = {
                "entity_type": etype,
                "layer": str(e.get("layer") or ""),
                "layout": str(e.get("layout") or ""),
                "bbox_2d": list(b) if b else None,
                "length": float(e.get("length") or 0) if isinstance(e.get("length"), (int, float)) else 0.0,
                "area": float(e.get("area") or 0) if isinstance(e.get("area"), (int, float)) else 0.0,
                "closed": bool(e.get("closed")),
                "text": str(e.get("text") or "")[:128] if etype == "TEXT" else "",
            }
            ents.append(GraphNode(
                id=f"vec:{key}:{i}", type="VecEntity", attrs=attrs,
                modalities=["dwg"], sources=[f"raw.{key}[{i}]"],
            ))
    inserts = raw.get("inserts") or []
    if isinstance(inserts, list):
        for i, e in enumerate(inserts[:_ITER_LIMIT]):
            if not isinstance(e, dict):
                continue
            attribs = e.get("attribs") if isinstance(e.get("attribs"), dict) else {}
            pno = str(attribs.get("part_no") or attribs.get("图号") or "").strip()
            b = _bbox_of(e)
            attrs = {
                "block_name": str(e.get("name") or ""),
                "pos_2d": list(e.get("pos") or []) if isinstance(e.get("pos"), (list, tuple)) else [],
                "rotation": float(e.get("rotation") or 0) if isinstance(e.get("rotation"), (int, float)) else 0.0,
                "attribs": attribs,
                "bbox_2d": list(b) if b else None,
                "block_depth": 0,
            }
            blocks.append(GraphNode(
                id=f"blk:{i}", type="VecBlock", attrs=attrs,
                part_no=pno, modalities=["dwg"], sources=[f"raw.inserts[{i}]"],
            ))
    return ents, blocks


def _extract_vlm(res: VlmParseResult, pdf_name: str) -> tuple[list[GraphNode], list[GraphNode]]:
    """返回 (PdfPart 列表, PdfAssembly 列表)。逐页展开 VLM JSON。"""
    parts: list[GraphNode] = []
    asms: list[GraphNode] = []
    seq = 0
    pages = res.page_results or []
    if not isinstance(pages, list):
        return parts, asms
    for pi, page in enumerate(pages):
        if not isinstance(page, dict):
            continue
        data = page.get("data")
        if not isinstance(data, dict):
            continue
        for bucket in ("parts", "purchased"):
            lst = data.get(bucket) or []
            if not isinstance(lst, list):
                continue
            for j, p in enumerate(lst[:_ITER_LIMIT]):
                if not isinstance(p, dict):
                    continue
                pno = str(p.get("part_no") or "").strip()
                fid = f"{pdf_name}#{seq}" if pdf_name else ""
                attrs = {
                    "part_no": pno,
                    "name": str(p.get("name") or ""),
                    "spec": str(p.get("spec") or ""),
                    "material": str(p.get("material") or ""),
                    "parent_raw": str(p.get("parent") or "").strip(),
                    "level_raw": p.get("level"),
                    "make_type": str(p.get("make_type") or ""),
                    "qty": p.get("qty"),
                    "page_no": pi,
                    "bucket": bucket,
                    "evidence": str(p.get("evidence") or ""),
                }
                parts.append(GraphNode(
                    id=f"vlm:part:{seq}", type="PdfPart", attrs=attrs,
                    fid=fid, row_key=f"vlm|{pdf_name}|{seq}",
                    part_no=pno, modalities=["pdf"],
                    sources=[f"page_results[{pi}].data.{bucket}[{j}]"],
                ))
                seq += 1
        alist = data.get("assemblies") or []
        if isinstance(alist, list):
            for j, a in enumerate(alist[:_ITER_LIMIT]):
                if not isinstance(a, dict):
                    continue
                pno = str(a.get("part_no") or "").strip()
                attrs = {
                    "part_no": pno, "name": str(a.get("name") or ""),
                    "qty": a.get("qty"), "parent_raw": str(a.get("parent") or "").strip(),
                    "page_no": pi,
                }
                asms.append(GraphNode(
                    id=f"vlm:asm:{pi}:{j}", type="PdfAssembly", attrs=attrs,
                    part_no=pno, modalities=["pdf"],
                    sources=[f"page_results[{pi}].data.assemblies[{j}]"],
                ))
    return parts, asms


def _extract_solid(sol: SolidFeatureSet) -> list[GraphNode]:
    out: list[GraphNode] = []
    seq = sol.solids or []
    if not isinstance(seq, list):
        return out
    for i, s in enumerate(seq[:_ITER_LIMIT]):
        if not isinstance(s, dict):
            continue
        attrs = {
            "name": str(s.get("name") or ""),
            "category": str(s.get("category") or ""),
            # group = 3D 建模时的结构分组（如「底框柜体（下段）」）。★ 只作边缘证据，
            # 绝不拿它当 BOM 父级：分组名不是部件，直接写入 parent 必然悬空。
            "group": str(s.get("group") or s.get("category") or ""),
            "material": str(s.get("material") or ""),
            "role": str(s.get("role") or ""),
            "size": list(s.get("size") or []) if isinstance(s.get("size"), (list, tuple)) else [],
            "z0": float(s.get("z0") or 0) if isinstance(s.get("z0"), (int, float)) else 0.0,
            "volume": float(s.get("volume") or 0) if isinstance(s.get("volume"), (int, float)) else 0.0,
            "contour_type": str(s.get("contour_type") or ""),
            "from_views": list(s.get("from_views") or []) if isinstance(s.get("from_views"), (list, tuple)) else [],
            "bbox_3d": list(s.get("bbox_3d") or []) if isinstance(s.get("bbox_3d"), (list, tuple)) else [],
        }
        out.append(GraphNode(
            id=f"solid:{i}", type="Solid3D", attrs=attrs,
            modalities=["3d"], sources=[f"solids[{i}]"],
        ))
    return out


# ---------- 跨模态对齐（倒排索引，避免 O(N²)） ----------

def _align(cands: list[GraphNode], iou_thr: float) -> tuple[dict[str, str], int]:
    """返回 (node_id → 规范组代表 id, 合并次数)。

    三级优先级：图号精确 > 名称+尺寸一致 > bbox IoU≥阈值。
    用倒排索引把候选限定在同桶内，再算几何，避免全量两两比较。
    只把「不同模态」的节点合并（同模态重复件是真实多行，绝不合并 → 不丢行）。
    """
    groups: dict[str, str] = {}   # node_id → rep_id

    def _find(nid: str) -> str:
        while groups.get(nid, nid) != nid:
            nid = groups[nid]
        return nid

    def _union(a: str, b: str) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            groups[max(ra, rb)] = min(ra, rb)   # 确定性：字典序小的作代表

    # 桶 1：图号（跨模态最强信号）
    by_pno: dict[str, list[GraphNode]] = {}
    for n in cands:
        k = _norm_key(n.attrs.get("part_no") or n.part_no)
        if k:
            by_pno.setdefault(k, []).append(n)
    for bucket in by_pno.values():
        if len(bucket) < 2:
            continue
        for n in bucket[1:]:
            if n.modalities and bucket[0].modalities and n.modalities != bucket[0].modalities:
                _union(bucket[0].id, n.id)

    # 桶 2：归一化名称 + 尺寸一致
    by_name: dict[str, list[GraphNode]] = {}
    for n in cands:
        k = _norm_name(n.attrs.get("name") or n.attrs.get("block_name"))
        if k:
            by_name.setdefault(k, []).append(n)
    for bucket in by_name.values():
        if len(bucket) < 2:
            continue
        for i, a in enumerate(bucket):
            for b in bucket[i + 1:]:
                if _norm_key(a.attrs.get("part_no") or a.part_no) and \
                   _norm_key(a.attrs.get("part_no") or a.part_no) == \
                   _norm_key(b.attrs.get("part_no") or b.part_no):
                    continue    # 已在桶 1 处理
                if a.modalities == b.modalities:
                    continue    # 同模态不合并（真实多行）
                da, db = _dims_of(a.attrs), _dims_of(b.attrs)
                if da != (0.0, 0.0, 0.0) and da == db:
                    _union(a.id, b.id)
                elif _iou(_bbox_of(a.attrs), _bbox_of(b.attrs)) >= iou_thr:
                    _union(a.id, b.id)

    merged = sum(1 for nid in groups if _find(nid) != nid)
    return {nid: _find(nid) for nid in groups}, merged


# ---------- GEOM_ADJACENT 网格空间索引 ----------

def _geom_adjacent_edges(nodes: list[GraphNode], max_edges: int) -> list[GraphEdge]:
    """只比较同格 + 相邻 8 格，近似 O(N)；超 max_edges 提前停。"""
    boxes = {n.id: _bbox_of(n.attrs) for n in nodes}
    boxed = [(n, boxes[n.id]) for n in nodes if boxes[n.id]]
    if len(boxed) < 2:
        return []
    sizes = [max(b[2] - b[0], b[3] - b[1]) for _, b in boxed]
    sizes = [s for s in sizes if s > 0]
    cell = (sum(sizes) / len(sizes)) if sizes else 100.0
    cell = max(cell, 1e-6)
    grid: dict[tuple[int, int], list[int]] = {}
    for idx, (_, b) in enumerate(boxed):
        cx, cy = int(b[0] // cell), int(b[1] // cell)
        grid.setdefault((cx, cy), []).append(idx)
    out: list[GraphEdge] = []
    seen: set[tuple[str, str]] = set()
    for (cx, cy), idxs in grid.items():
        neigh: list[int] = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                neigh.extend(grid.get((cx + dx, cy + dy), []))
        for i in idxs:
            ni, bi = boxed[i]
            for j in neigh:
                if j <= i:
                    continue
                nj, bj = boxed[j]
                key = (ni.id, nj.id)
                if key in seen:
                    continue
                v = _iou(bi, bj)
                if v <= 0:
                    continue
                seen.add(key)
                out.append(_edge(ni.id, nj.id, "GEOM_ADJACENT", iou_2d=round(v, 4)))
                if len(out) >= max_edges:
                    return out
    return out


# ---------- 外部模态 → DB 行：证据落地（跨模态数据闭环核心） ----------

def _row_index(nodes: dict[str, GraphNode]) -> tuple[dict[str, str], dict[str, str]]:
    """从**已落库**部件节点建 (part_no索引, name索引)，值必须是**唯一**的 row_key。

    为什么要「唯一」：如果同一 part_no / name 在表内对应多行（真实库很常见，
    例如材料派生行与宿主件同名），按它反查就会把 A 行的证据写到 B 行。
    宁可查不到（unlinked，记账）也绝不猜（数据闭环：不重）。
    """
    by_pno: dict[str, list[str]] = {}
    by_name: dict[str, list[str]] = {}
    for n in nodes.values():
        if "db" not in n.modalities or not n.row_key:
            continue
        k = _norm_key(n.part_no or n.attrs.get("part_no"))
        if k:
            by_pno.setdefault(k, []).append(n.row_key)
        nm = _norm_name(n.attrs.get("name"))
        if nm:
            by_name.setdefault(nm, []).append(n.row_key)
    pno = {k: v[0] for k, v in by_pno.items() if len(v) == 1}
    name = {k: v[0] for k, v in by_name.items() if len(v) == 1}
    return pno, name


def _link_cross_modal(b: "_Builder") -> dict[str, Any]:
    """把外部模态（VLM / 矢量 / 3D）的结构证据**翻译成 DB 行之间的边**。

    ★ 2026-11-14 修（结构性断点）：此前 reasoner `_graph_candidates` 只认
      `node.row_key`，而外部模态节点的键是 `vlm|pdf|seq` / `solid:N`，
      与待写回的 DB 行键 `pdf|seq` **永不相等** → 三源即便对齐成功，
      证据也永远落不到行上，写回永远是 0 变更。
      修法：在图内完成「外部节点 → DB 行」的翻译，产出 DB 行之间的
      `ASSEMBLY_PARENT` / `CO_OCCURS` 边；reasoner 无需感知外部节点。

    ★ 父侧可以是**部件节点**（PdfAssembly）而不是 DB 行：项目铁律「装配行
      从不入 cad_parse_parts」，而库内 parent 恰恰常写成部件 part_no
      （例：B12217-CP-15 的 17 行 parent 全是 'B12217-A1'..'A4'）。
      因此父节点只要求「在图上存在且能给出 part_no」，不要求它有 row_key。

    ★ 只搬**显式声明**的父级（VLM payload 的 parent 字段），不臆造：
      父键在「本表 ∪ 部件表」解析不到 → 该证据丢弃并计数，绝不凭空造部件。
    """
    pno_idx, name_idx = _row_index(b.g.nodes)

    def _row_of_node(n: GraphNode) -> str:
        return (pno_idx.get(_norm_key(n.part_no or n.attrs.get("part_no")))
                or name_idx.get(_norm_name(n.attrs.get("name")))
                or (n.row_key if ("db" in n.modalities and n.row_key) else ""))

    def _node_of_key(key: str) -> str:
        """父键 → 图节点 id。先按 DB 行（唯一），再按 part_no 注册表（可为部件节点）。"""
        rk = pno_idx.get(_norm_key(key)) or name_idx.get(_norm_name(key))
        if rk:
            nid = b.g.registry.get(rk)
            if nid:
                return nid
        nid = b.g.registry.get(_norm_key(key))
        return nid or ""

    vlm_parent_edges = 0
    unlinked: list[str] = []
    linked_rows: set[str] = set()

    for n in list(b.g.nodes.values()):
        if "db" in n.modalities:
            continue
        # 只对「部件型」外部节点推父级（VecBlock/Solid3D 没有 parent 语义）
        if n.type != "PdfPart":
            continue
        child_rk = _row_of_node(n)
        if not child_rk:
            unlinked.append(f"{n.id}(未对齐到任何 DB 行)")
            continue
        linked_rows.add(child_rk)
        praw = str(n.attrs.get("parent_raw") or "").strip()
        if not praw:
            continue
        pid = _node_of_key(praw)
        cid = b.g.registry.get(child_rk)
        if not cid:
            unlinked.append(f"{n.id}(子行节点缺失)")
            continue
        if not pid or pid == cid:
            # 父键解析不到 = 该外部证据不可用；绝不拿外部名字当中文父级写库
            unlinked.append(f"{n.id}(父键「{praw[:16]}」在本表/部件表解析不到)")
            continue
        if b.add_edge(_edge(pid, cid, "ASSEMBLY_PARENT",
                            evidence="vlm_parent", confidence=0.9,
                            cross_modal="vlm")):
            vlm_parent_edges += 1

    # 3D 分组：同 group 的 3D 件若都落到 DB 行，加 CO_OCCURS 边缘证据（只进审计，
    # 绝不产父级 —— group 名是建模分组，不是 BOM 部件，拿它当父级必然悬空）
    solid_group_edges = 0
    groups: dict[str, list[str]] = {}
    for n in b.g.nodes.values():
        if n.type != "Solid3D":
            continue
        gname = str(n.attrs.get("group") or n.attrs.get("category") or "").strip()
        rk = (pno_idx.get(_norm_key(n.part_no))
              or name_idx.get(_norm_name(n.attrs.get("name"))))
        if gname and rk:
            groups.setdefault(gname, []).append(rk)
    for gname, rks in groups.items():
        uniq = sorted(set(rks))
        for i in range(len(uniq)):
            for j in range(i + 1, len(uniq)):
                a, c = b.g.registry.get(uniq[i]), b.g.registry.get(uniq[j])
                if a and c and b.add_edge(_edge(a, c, "CO_OCCURS",
                                                evidence="solid_group",
                                                group=gname[:32], confidence=0.5)):
                    solid_group_edges += 1

    return {
        "vlm_parent_edges": vlm_parent_edges,
        "solid_group_edges": solid_group_edges,
        "external_linked_rows": len(linked_rows),
        "external_unlinked": unlinked[:20],
        "external_unlinked_count": len(unlinked),
    }


# ---------- 主入口 ----------

def build_graph(raw_cad: RawCAD | None = None,
                vlm: VlmParseResult | None = None,
                solids: SolidFeatureSet | None = None,
                *, pdf_name: str = "",
                parts: list[dict[str, Any]] | None = None,
                assemblies: list[dict[str, Any]] | None = None,
                cfg: dict[str, Any] | None = None) -> FusedGraph:
    """三源融合主入口：产出 FusedGraph(G0, registry)。

    `parts` / `assemblies` 是**已落库的权威部件明细**（可选）。传入时用于给
    PdfPart/PdfAssembly 节点补 fid 与结构弱标签；不传时纯走三源解析产物。
    任何一路为 None / 畸形都安全跳过，绝不抛异常（编排层还要能降级）。
    """
    from backend.graph.config import load_gnn_config
    c = cfg or load_gnn_config()
    max_nodes = int(c.get("max_nodes", 5000))
    max_edges = int(c.get("max_edges", 50000))
    iou_thr = float(c.get("align_iou_threshold", 0.60))

    b = _Builder(pdf_name, max_nodes, max_edges)
    drawing_id = "drawing:root"
    meta0 = dict((raw_cad.drawing_meta if raw_cad else {}) or {})
    b.add_node(GraphNode(
        id=drawing_id, type="Drawing", attrs=meta0,
        modalities=[], sources=["drawing_master"],
    ))

    vec_ents: list[GraphNode] = []
    vec_blk: list[GraphNode] = []
    vlm_parts: list[GraphNode] = []
    vlm_asms: list[GraphNode] = []
    solid_nodes: list[GraphNode] = []

    if raw_cad and isinstance(raw_cad.raw, dict):
        try:
            vec_ents, vec_blk = _extract_vec(raw_cad.raw)
        except Exception as e:                      # noqa: BLE001
            b.g.meta.setdefault("warnings", []).append(f"vec 抽取降级: {type(e).__name__}")
    if vlm:
        try:
            vlm_parts, vlm_asms = _extract_vlm(vlm, pdf_name)
        except Exception as e:                      # noqa: BLE001
            b.g.meta.setdefault("warnings", []).append(f"vlm 抽取降级: {type(e).__name__}")
    if solids:
        try:
            solid_nodes = _extract_solid(solids)
        except Exception as e:                      # noqa: BLE001
            b.g.meta.setdefault("warnings", []).append(f"solid 抽取降级: {type(e).__name__}")

    # 用已落库 parts 建 DB 节点。★ 每个 DB 行一个唯一 row_key；
    # DB 回读节点**不再混入 vlm_parts 计数**（审计里把 125 行 DB 行显示成
    # "VLM 识别 125 件" 是误导性表述，且掩盖了三源未接入的事实）。
    n_db_parts = 0
    if parts:
        for i, row in enumerate(parts[:_ITER_LIMIT]):
            if not isinstance(row, dict):
                continue
            fid = str(row.get("fid") or (f"{pdf_name}#{i}" if pdf_name else ""))
            seq = str(row.get("seq") or "").strip() or str(i)
            rk = row_key_of(pdf_name, seq)
            pno = str(row.get("part_no") or "").strip()
            ex = _extra_of(row)
            n = GraphNode(
                id=f"dbpart:{i}", type="PdfPart",
                attrs={
                    "part_no": pno, "name": str(row.get("name") or ""),
                    "spec": str(row.get("spec") or ""),
                    "material": str(row.get("material") or ""),
                    "parent_raw": str(row.get("parent") or "").strip(),
                    "level_raw": row.get("level"),
                    "make_type": str(row.get("make_type") or ""),
                    "qty": row.get("qty"),
                    "seq": row.get("seq", i),
                    "source": str(row.get("source") or ""),
                    "category": str(ex.get("category") or ""),
                    "is_material": bool(ex.get("category") == "材料" or ex.get("_selfmat")),
                },
                fid=fid, row_key=rk, part_no=pno,
                modalities=["db"], sources=[f"parts[{i}]"],
            )
            b.add_node(n)
            n_db_parts += 1
    if assemblies:
        for i, a in enumerate(assemblies[:_ITER_LIMIT]):
            if not isinstance(a, dict):
                continue
            pno = str(a.get("part_no") or "").strip()
            n = GraphNode(
                id=f"dbasm:{i}", type="PdfAssembly",
                attrs={"part_no": pno, "name": str(a.get("name") or ""),
                       "parent_raw": str(a.get("parent") or "").strip(),
                       "qty": a.get("qty")},
                part_no=pno, modalities=["db"], sources=[f"assemblies[{i}]"],
            )
            b.add_node(n)
            vlm_asms.append(n)

    # 其余节点按「VecEntity 最后」的顺序加：保证组件优先占满节点配额，
    # 大图降级时先丢底层图元（可重建），绝不丢部件行（不丢行铁律）。
    comp_nodes = vec_blk + vlm_parts + vlm_asms + solid_nodes
    # 跨模态对齐（只针对组件，排除已入图的 db 节点，避免重复 id）
    fresh = [n for n in comp_nodes if n.id not in b.g.nodes]
    groups, merged = _align(fresh, iou_thr)

    for n in fresh:
        b.add_node(n)
    for n in vec_ents:
        b.add_node(n)

    # 对齐边 + 合并标记（不做物理合并：保留全部节点，只打 rep_id 属性 → 绝不丢行）
    for nid, rep in groups.items():
        if nid != rep and nid in b.g.nodes and rep in b.g.nodes:
            b.add_edge(_edge(nid, rep, "CROSS_MODAL_ALIGN", rep_id=rep))
            b.g.nodes[nid].attrs["_align_rep"] = rep

    # 组件 → Drawing 的 ASSEMBLY_PARENT 弱边（来自 VLM parent / 前缀推导的候选）
    pno_ids: dict[str, str] = {}
    for n in b.g.nodes.values():
        k = _norm_key(n.attrs.get("part_no") or n.part_no)
        if k and n.type in ("PdfAssembly", "VecBlock"):
            pno_ids.setdefault(k, n.id)
    for n in list(b.g.nodes.values()):
        if n.type not in ("PdfPart", "PdfAssembly", "VecBlock", "Solid3D"):
            continue
        praw = _norm_key(n.attrs.get("parent_raw"))
        if praw and praw in pno_ids and pno_ids[praw] != n.id:
            b.add_edge(_edge(pno_ids[praw], n.id, "ASSEMBLY_PARENT",
                             evidence="vlm_parent", confidence=0.9))
        elif not praw:
            b.add_edge(_edge(drawing_id, n.id, "ASSEMBLY_PARENT",
                             evidence="root_candidate", confidence=0.3))

    # GEOM_ADJACENT（网格索引，只做组件之间）
    comp_ids = [n.id for n in b.g.nodes.values()
                if n.type in ("VecBlock", "PdfPart", "PdfAssembly", "Solid3D")]
    comp_objs = [b.g.nodes[i] for i in comp_ids]
    for e in _geom_adjacent_edges(comp_objs, max_edges=max(1, max_edges // 4)):
        b.add_edge(e)

    # ROLE_LINK：3D 角色约束（结构性提示，不参与落库结构列）
    for n in b.g.nodes.values():
        if n.type == "Solid3D" and n.attrs.get("role"):
            b.add_edge(_edge(n.id, drawing_id, "ROLE_LINK",
                             role=str(n.attrs["role"])))

    # 跨模态证据落地（外部节点 → DB 行之间的边）。必须在对齐之后、统计之前。
    link = _link_cross_modal(b)

    has_dwg = bool(raw_cad and isinstance(raw_cad.raw, dict) and raw_cad.raw)
    has_vlm = bool(vlm and (vlm.page_results or vlm.page_facts))
    has_3d = bool(solids and solids.solids)
    sources_available = {
        "dwg_vector": has_dwg, "pdf_vlm": has_vlm, "3d_solid": has_3d,
        "db_parts": bool(parts),
    }
    b.g.meta.update({
        "pdf_name": pdf_name,
        "counts": {
            "vec_entity": len(vec_ents), "vec_block": len(vec_blk),
            "vlm_part": len(vlm_parts), "vlm_assembly": len(vlm_asms),
            "solid": len(solid_nodes),
            # ★ DB 回读单独计数，绝不冒充 VLM 识别结果
            "db_part": n_db_parts,
            "nodes": len(b.g.nodes), "edges": len(b.g.edges),
        },
        "sources_available": sources_available,
        "fusion_mode": "db_only" if not (has_dwg or has_vlm or has_3d) else "multi_source",
        "aligned_pairs": merged,
        # ★ 证据落地情况：外部源有数据 ≠ 能补结构。这两个数必须一起看。
        "external_linked_rows": link["external_linked_rows"],
        "external_unlinked_count": link["external_unlinked_count"],
        "vlm_parent_edges": link["vlm_parent_edges"],
        "solid_group_edges": link["solid_group_edges"],
        "external_unlinked": link["external_unlinked"],
        "align_skipped_reason": (
            "" if merged else
            ("三源未接入：仅 DB 单源，无跨模态候选" if not (has_dwg or has_vlm or has_3d)
             else "无同桶跨模态候选（图号/名称+尺寸/IoU 均未命中）")
        ),
        "truncated": b._truncated,
        "iou_threshold": iou_thr,
    })
    return b.g
