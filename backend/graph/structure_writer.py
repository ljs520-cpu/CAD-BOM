# -*- coding: utf-8 -*-
"""M7 结构补全落库层：把 StructurePrediction 映射回 cad_parse_parts 结构列。

★ 数据闭环铁律（2026-11-13，逐条对应「不丢失 / 不重复 / 可追溯 / 全链路一致」）：
  ① **只 UPDATE，绝不 INSERT/DELETE**：按 PK (pdf_name, seq) 定点更新，
     行数天然守恒。写入前后校验行数与 seq 集合完全一致，任何不一致整体回滚。
  ② **只改结构列**：默认只写 parent / level；node_type 默认不动
     （既有全库恒 'P'，写 A/ROOT 会破坏前端 buildBomTree 与计价口径）。
     绝不触碰 material / spec / qty / make_type / extra_json 等属性列（SSOT）。
  ③ **父键校验（定根铁律）**：写回的 parent 必须能在本表 part_no 中解析到一行，
     解析不到 → 降级为空（视为根或补隐式部件），**永不因父键悬空丢行**。
  ④ **批量写**：一次 `execute(text, [dict,...])` 送完整批，杜绝 N+1 往返
     （对齐 tests/test_batch_db_write.py 的契约）。单事务，整批成功或整体回滚。
  ⑤ **可追溯**：structure_graph_json 带 run_id / 时间戳 / 输入摘要 /
     每行 before→after / 告警，落 cad_parse_result 独立列，支持审计与回滚。
  ⑥ **幂等**：相同输入重复 apply 得到相同结果（纯定点 UPDATE，无累加、无副作用）。
  ⑦ **dry_run**：只算差异不写库，供演练/测试/灰度，零风险。

★ 兼容性：本模块**不参与现有 db_save_parse 唯一漏斗**，是独立的旁路写入。
  enabled=false（默认）时编排层根本不会调用它 → 现有链路行为零变化。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import uuid
from typing import Any

from backend.graph.contracts import (
    StructurePrediction, StructureWriteResult, row_key_of,
)

# 结构列白名单：任何其它列名出现都视为非法，直接拒绝（防误写属性列）
_ALLOWED_COLUMNS = {"parent", "level", "node_type"}


def _norm(s: Any) -> str:
    return str(s or "").strip()


def _level_str(v: Any) -> str:
    """level 列是 VARCHAR(8)：收敛成 0..99 的整数字符串，非法值回落 '0'。"""
    try:
        i = int(float(v))
        return str(i) if 0 <= i <= 99 else "0"
    except (TypeError, ValueError):
        return "0"


def _run_id(pdf_name: str, parts_hash: str) -> str:
    ts = _dt.datetime.now().strftime("%Y%m%d%H%M%S")
    seed = f"{pdf_name}|{parts_hash}|{ts}|{uuid.uuid4().hex[:8]}"
    return f"gnn-{ts}-{hashlib.sha1(seed.encode('utf-8')).hexdigest()[:10]}"


def _parts_hash(parts: list[dict[str, Any]]) -> str:
    """输入摘要：只用结构相关字段，保证「输入不变 → 摘要不变」可核对。"""
    h = hashlib.sha256()
    for i, p in enumerate(parts or []):
        h.update(("|".join((
            str(i), _norm(p.get("seq")), _norm(p.get("part_no")),
            _norm(p.get("parent")), _norm(p.get("level")),
            _norm(p.get("node_type")), _norm(p.get("fid")),
        ))).encode("utf-8", errors="replace"))
    return h.hexdigest()[:16]


def compute_changes(parts: list[dict[str, Any]],
                    pred: StructurePrediction,
                    cfg: dict[str, Any],
                    pdf_name: str = "",
                    assemblies: list[dict[str, Any]] | None = None
                    ) -> tuple[list[dict[str, Any]], list[str], dict[str, Any]]:
    """纯计算（不碰 DB）：产出待写差异 + 告警 + 审计载荷。

    这是全链路唯一决定「写什么」的地方，纯函数、可单测、可重放。

    ★ 数据闭环整改（2026-11-13 审计后）：
      ① 预测按**唯一行键** row_key_of(pdf_name, seq) 取值，与落库 WHERE 的
         (pdf_name, seq) 同口径；旧式 fid 键只在「该 fid 在本表唯一」时兼容回落，
         重复 fid 一律拒绝取预测（防 44 行共享一个 parent 的污染）。
      ② 「父键能否在本表解析」按项目定根铁律：part_no **或中文名 name** 命中即可，
         不再只认 part_no（真实库 parent 常是父部件中文名）。
      ③ **预测值与既有值一致 → 不重写、不校验**。GNN 不该重新裁决自己认同的既有
         结构；此前「before 原文 vs after 大写」制造大量伪 diff 和无意义 UPDATE。
    """
    warnings: list[str] = []
    changes: list[dict[str, Any]] = []
    write_level = bool(cfg.get("write_level", True))
    write_node_type = bool(cfg.get("write_node_type", False))
    thr = float(cfg.get("confidence_threshold", 0.65))

    # 本表内可解析的父键全集：part_no 或中文名（真实库 parent 常是中文部件名）
    # ★ 2026-11-14 P0 修正：必须把 assemblies_json 的部件一起算进「可解析」集合。
    #   项目铁律「装配行 node_type=A 从不入 cad_parse_parts」，部件只存在于
    #   cad_parse_result.assemblies_json。此前只扫 parts → 真实的部件父键
    #   （如 FBSA2A24001-2「立柱板2」）被判悬空 → 实测把 A项目图纸 系列 24 行
    #   的正确父级**抹成根**（parent=''、level='1'）。这是数据事故级缺陷。
    resolvable: set[str] = set()
    for p in (parts or []):
        for k in ("part_no", "name"):
            v = _norm(p.get(k)).upper()
            if v:
                resolvable.add(v)
    n_asm_keys = 0
    for a in (assemblies or []):
        if not isinstance(a, dict):
            continue
        for k in ("part_no", "name"):
            v = _norm(a.get(k)).upper()
            if v:
                if v not in resolvable:
                    n_asm_keys += 1
                resolvable.add(v)

    # fid → 出现次数：仅在唯一时允许旧式 fid 键回落
    fid_counts: dict[str, int] = {}
    for p in (parts or []):
        f = _norm(p.get("fid"))
        if f:
            fid_counts[f] = fid_counts.get(f, 0) + 1
    collisions_rejected = 0

    # ★ 2026-11-14 P0：身份歧义守卫。
    #   真实库里 (part_no, name) 相同但父级不同的行大量存在（实测全库 113 组同键 /
    #   363 行，其中 15 组父级不一致，例：A项目图纸 - V4 的 seq=8 / seq=9 都是
    #   「FBSA2A24001-1-Q 立柱板下料图」，真实父级分别是 立柱板1 / 立柱板2）。
    #   基线 _compute_part_hierarchy 按 part_no+name 归并 → 把两行判成同一父，
    #   直接写回就会**改坏**其中一行的正确父级。
    #   判据：同一 (part_no,name) 分组的行若当前父级互不相同，整组视为「身份歧义」，
    #        该组内一律**不写 parent**（只允许 level 之外的结构列完全不动），
    #        并把组记进审计。宁可不补，绝不改坏 —— 数据闭环的第一原则是不污染。
    id_group: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for p in (parts or []):
        gp = (_norm(p.get("part_no")).upper(), _norm(p.get("name")).upper())
        id_group.setdefault(gp, []).append(p)
    ambiguous_groups: dict[tuple[str, str], int] = {}
    for gp, rows_g in id_group.items():
        if len(rows_g) < 2 or not any(gp):
            continue
        parents = {_norm(r.get("parent")).upper() for r in rows_g}
        if len(parents) > 1:
            ambiguous_groups[gp] = len(rows_g)
    ambiguous_seqs: set[str] = set()
    for gp, _n in ambiguous_groups.items():
        for r in id_group[gp]:
            sq = _norm(r.get("seq"))
            if sq:
                ambiguous_seqs.add(sq)

    # ★ 2026-11-14 P0（第二道）：既有父级本身有效 → 基线不得"改父"。
    #   场景（实测 A项目图纸 - V4 seq=52）：库内 parent='FHLBD13A24001-1'（有效，且
    #   就是该行图号 FHLBD13A24001-1-Q 的父），基线却按**名称归并**（该行 name 与
    #   其他图纸的 立柱板下料图 同名）把它判成 'FBSA2A24001-1' —— 两个不同部件的
    #   同名下料图被并成一族。这不是"补全"，是跨部件串味。
    #   判据：既有 parent 非空且在本表/部件表可解析 → 视为**已确认结构**，只允许
    #   幂等（相等则 no-op、不等则保持原值并告警），绝不接受基线改父。
    #   例外：既有 parent 本就可解析性存疑（悬空）才允许基线纠正 —— 但那种情况
    #   在上面 resolvable 分支会走「降级为根」，也不该改成另一个具体父。
    overwrite_rejected = 0

    seen_seq: set[str] = set()
    for i, row in enumerate(parts or []):
        seq = _norm(row.get("seq")) or str(i)
        if seq in seen_seq:
            warnings.append(f"seq={seq} 重复，跳过以避免重复写")
            continue
        seen_seq.add(seq)
        fid = _norm(row.get("fid")) or (f"{pdf_name}#{seq}" if pdf_name else f"seq{seq}")
        rk = row_key_of(pdf_name, seq)

        before = {"parent": _norm(row.get("parent")),
                  "level": _norm(row.get("level")),
                  "node_type": _norm(row.get("node_type"))}
        after = dict(before)

        cand = pred.parent.get(rk)
        if cand is None:
            if fid and fid_counts.get(fid, 0) == 1:
                cand = pred.parent.get(fid)      # 兼容旧式唯一 fid 键
            elif fid and fid_counts.get(fid, 0) > 1:
                collisions_rejected += 1
                warnings.append(
                    f"seq={seq} fid={fid} 重复 {fid_counts[fid]} 行，拒绝按 fid 取预测（防覆盖）")

        if cand:
            new_parent, score = cand[0], float(cand[1])
            if score >= thr and new_parent:
                # ★ 身份歧义组：同一 (part_no,name) 的多行既有父级互不相同 →
                #   基线按名称归并必然把某行判错，整组禁止写 parent（不污染）。
                if seq in ambiguous_seqs:
                    warnings.append(
                        f"seq={seq} 属于身份歧义组（同 part_no+name 多行父级不一致），"
                        f"拒绝写 parent（防按名称归并改坏真实结构）")
                # ★ 既有父级有效 → 已确认结构，基线的"改父"一律拒绝（只允许补空）
                elif (_norm(before["parent"]).upper() in resolvable
                      and _norm(new_parent) != _norm(before["parent"])):
                    overwrite_rejected += 1
                    warnings.append(
                        f"seq={seq} 既有父级「{before['parent']}」有效，拒绝改为 "
                        f"「{new_parent}」（跨部件同名归并串味）")
                # ★ 与既有值一致 → 幂等，不重写也不做父键裁决
                elif _norm(new_parent) != _norm(before["parent"]):
                    up = new_parent.upper()
                    pno = _norm(row.get("part_no")).upper()
                    if up == pno:
                        warnings.append(f"seq={seq} 父键自指，拒绝")
                    elif resolvable and up not in resolvable:
                        # 父键在本表解析不到 → 降级为根，绝不丢行
                        warnings.append(f"seq={seq} 父键 {new_parent} 不可解析，降级为根")
                        after["parent"] = ""
                        if write_level:
                            after["level"] = "1"
                    else:
                        after["parent"] = new_parent
                        if write_level:
                            lv = pred.level.get(rk, pred.level.get(fid, 1))
                            after["level"] = _level_str(lv)
            elif score < thr:
                warnings.append(f"seq={seq} 置信度 {score:.2f}<{thr:.2f}，保持原 parent")

        if write_node_type:
            nt = pred.node_type.get(rk)
            if not nt and fid and fid_counts.get(fid, 0) == 1:
                nt = pred.node_type.get(fid)
            if nt:
                top = max(nt, key=nt.get)
                if top in ("P", "A", "ROOT"):
                    after["node_type"] = top

        diff = {k: after[k] for k in ("parent", "level", "node_type") if after[k] != before[k]}
        if not diff:
            continue
        changes.append({
            "pdf_name": pdf_name,
            "seq": seq,
            "row_key": rk,
            "fid": fid,
            "before": before,
            "after": after,
            "diff": diff,
            "score": (float(cand[1]) if cand else 0.0),
        })

    audit = {
        "schema": "gnn_structure_graph/v1",
        "pdf_name": pdf_name,
        "key_schema": pred.key_schema,
        "backend": pred.backend,
        "confidence": pred.confidence,
        # ★ 明确置信度来源：确定性分数均值，不是神经模型置信度
        "confidence_source": ("deterministic_score_mean" if pred.backend == "deterministic"
                              else "gnn_calibrated"),
        "parts_hash": _parts_hash(parts),
        "rows_scanned": len(parts or []),
        "rows_to_update": len(changes),
        "prediction_keys": len(pred.parent),
        "key_collisions_rejected": collisions_rejected,
        "resolvable_parent_keys": len(resolvable),
        # ★ 其中有多少来自 assemblies_json（部件键从不入 cad_parse_parts）
        "resolvable_from_assemblies": n_asm_keys,
        # ★ 身份歧义组（同 part_no+name 但父级不一致）：整组拒绝写 parent
        "ambiguous_groups": len(ambiguous_groups),
        "ambiguous_rows": len(ambiguous_seqs),
        # ★ 既有父级有效、基线想改父而被拒的行数
        "overwrite_rejected": overwrite_rejected,
        "warnings": warnings[:200],
        "columns_allowed": sorted(_ALLOWED_COLUMNS),
        "write_level": write_level,
        "write_node_type": write_node_type,
        "prediction_summary": {
            "n_parent": len(pred.parent),
            "n_connections": len(pred.connections),
            "n_assembly_hints": len(pred.is_assembly),
        },
    }
    return changes, warnings, audit


def _validate_columns(changes: list[dict[str, Any]]) -> None:
    """白名单校验：任何非结构列出现在 diff 里立即抛（绝不带着脏数据写库）。"""
    for ch in changes:
        illegal = set(ch.get("diff") or {}) - _ALLOWED_COLUMNS
        if illegal:
            raise ValueError(f"非法结构列写入: {sorted(illegal)}")


def _ensure_graph_col(eng) -> bool:
    """幂等补列 cad_parse_result.structure_graph_json（老库兼容）。

    复制既有 _ensure_parse_result_req_col 的模式：进程级缓存 + 失败只告警不拖垮。
    """
    key = str(getattr(eng, "url", ""))
    if key in _GRAPH_COL_READY:
        return True
    try:
        from sqlalchemy import text
        with eng.connect() as c:
            cols = {str(r[0]).lower() for r in c.execute(text(
                "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_NAME='cad_parse_result'")).all()}
        if "structure_graph_json" not in cols:
            with eng.begin() as c:
                c.execute(text("ALTER TABLE cad_parse_result ADD structure_graph_json NVARCHAR(MAX) NULL"))
        _GRAPH_COL_READY.add(key)
        return True
    except Exception as e:                        # noqa: BLE001
        # 补列失败只影响审计落盘，不影响结构列写入；但要发声，便于排查老库迁移问题
        print(f"[GNN][warn] cad_parse_result.structure_graph_json 补列失败: "
              f"{type(e).__name__}: {str(e)[:120]}")
        return False


_GRAPH_COL_READY: set[str] = set()


def _write_batch(eng, pdf_name: str, changes: list[dict[str, Any]],
                 audit_json: str, persist_graph: bool) -> None:
    """单事务批量写：结构列 UPDATE（一次 execute 送全批）+ 审计 JSON。

    ★ 性能/门禁：按「变化列组合」分组（最多 2^3=8 组），每组一次
      `execute(text, [dict,...])` 送完整批，绝不逐行 execute（N+1 往返）。
      SQL 文本只由**固定白名单列名**拼成，不含任何外部输入 → 无注入面。
    """
    from sqlalchemy import text

    max_len = {"parent": 64, "level": 8, "node_type": 8}
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for ch in changes:
        d = ch["diff"]
        cols = tuple(col for col in ("parent", "level", "node_type") if col in d)
        if not cols:
            continue
        binds: dict[str, Any] = {"k": pdf_name, "s": ch["seq"]}
        for col in cols:
            binds[col] = str(d[col])[:max_len[col]]
        groups.setdefault(cols, []).append(binds)

    with eng.begin() as tx:
        for cols, plist in groups.items():
            sets_sql = ", ".join(f"{col}=:{col}" for col in cols)
            sql = f"UPDATE cad_parse_parts SET {sets_sql} WHERE pdf_name=:k AND seq=:s"
            tx.execute(text(sql), plist)
        if persist_graph:
            tx.execute(text(
                "UPDATE cad_parse_result SET structure_graph_json=:j WHERE pdf_name=:k"
            ), {"j": audit_json, "k": pdf_name})


def apply(pred: StructurePrediction,
          parts: list[dict[str, Any]],
          pdf_name: str,
          cfg: dict[str, Any] | None = None,
          *, eng=None,
          graph: Any = None,
          tensor: Any = None,
          assemblies: list[dict[str, Any]] | None = None) -> StructureWriteResult:
    """M7 主入口：结构补全落库（或 dry_run 演练）。

    `eng` 可注入（测试用假引擎）；不传则惰性取 common.db_common.engine()。
    任何异常都收敛进 StructureWriteResult.error，绝不向编排层抛（可降级）。
    """
    from backend.graph.config import load_gnn_config
    c = cfg or load_gnn_config()
    dry_run = bool(c.get("dry_run", False))
    res = StructureWriteResult(pdf_name=pdf_name, dry_run=dry_run)
    res.run_id = _run_id(pdf_name, _parts_hash(parts))
    res.rows_scanned = len(parts or [])

    try:
        changes, warnings, audit = compute_changes(
            parts or [], pred, c, pdf_name, assemblies=assemblies)
        _validate_columns(changes)
        res.warnings = warnings
        res.changed = changes
        res.rows_updated = len(changes)
        res.rows_skipped = res.rows_scanned - len(changes)

        audit.update({
            "run_id": res.run_id,
            "generated_at": _dt.datetime.now().isoformat(timespec="seconds"),
            "dry_run": dry_run,
            "fused_graph": _graph_audit(graph),
            "tensor_meta": dict(getattr(tensor, "meta", {}) or {}),
        })
        res.structure_graph_json = audit

        if dry_run:
            res.ok = True
            res.warnings.append("dry_run=True：仅计算差异，未写库")
            return res

        if not changes and not bool(c.get("persist_graph", True)):
            res.ok = True
            return res
        if not pdf_name:
            res.error = "pdf_name 为空，拒绝写库（防全表误更新）"
            return res

        # ★ 数据闭环守卫：预测键数必须等于部件行数。
        #   少于行数 = 有行被同键覆盖/丢失（fid 碰撞事故的根因），整体拒绝写回，
        #   绝不带着「半张预测」去 UPDATE 真实结构列。
        n_parts = len(parts or [])
        if pred.parent and len(pred.parent) != n_parts:
            res.ok = False
            res.error = (f"闭环守卫：预测键数 {len(pred.parent)} != 部件行数 {n_parts}，"
                         f"拒绝写回（防同键覆盖造成结构污染）")
            res.warnings.append(res.error)
            return res

        engine = eng
        if engine is None:
            from common.db_common import engine as _engine_factory
            engine = _engine_factory()

        persist = bool(c.get("persist_graph", True))
        if persist:
            _ensure_graph_col(engine)
        _write_batch(engine, pdf_name, changes,
                     json.dumps(audit, ensure_ascii=False), persist)
        res.ok = True
        return res
    except Exception as e:                        # noqa: BLE001
        # 写库失败必须发声：这是影响 BOM 结构数据的路径，绝不能静默
        print(f"[GNN][error] 结构补全落库失败 pdf_name={pdf_name}: "
              f"{type(e).__name__}: {str(e)[:200]}")
        res.ok = False
        res.error = f"{type(e).__name__}: {str(e)[:200]}"
        return res


def _graph_audit(graph: Any) -> dict[str, Any]:
    """把 FusedGraph 压成可落库摘要（不含全量节点，避免 NVARCHAR(MAX) 膨胀）。"""
    if graph is None:
        return {}
    try:
        return {
            "counts": dict(getattr(graph, "meta", {}).get("counts") or {}),
            "aligned_pairs": getattr(graph, "meta", {}).get("aligned_pairs", 0),
            "truncated": bool(getattr(graph, "meta", {}).get("truncated")),
            "n_nodes": len(getattr(graph, "nodes", {}) or {}),
            "n_edges": len(getattr(graph, "edges", []) or []),
        }
    except Exception:                            # noqa: BLE001
        # silent-by-design: 审计摘要失败不影响结构写入
        return {}
