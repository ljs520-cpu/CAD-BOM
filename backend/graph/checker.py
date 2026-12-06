# -*- coding: utf-8 -*-
"""结构校验器（StructChecker）：把已落库的 BOM 结构**对账**成一份可读诊断报告。

★ 存在理由（2026-11-14 价值实测后）：
  全库 28 张图纸 / 887 行 dry_run 证明——GNN 的写回路径 `changed=0`、补父 `0`：
  · 326 行空父 **100% 是 level=1**（设计上的根，不是缺口）；
  · 「层级基线能算出父且父键可解析」的真缺口 = **0**；
  · 143 行悬空父，图证据能给可解析候选 = **0**。
  也就是说，拿 GNN 当「结构补全器」目前无事可做。但它已经产出的证据
  （174 条 VLM 父级边、4 条 3D 共现边、380 行外部对齐）**可以用来验错**。
  于是本模块把角色从「补全器」改为「校验器」：**只读、只报告、绝不写库**。

★ 与 GNN 写回路径的根本区别（务必不要合并）：
  · `structure_writer.apply` 会 UPDATE `cad_parse_parts` 的 parent/level；
  · 本模块**只有 SELECT**，产出的 issues 只进报告，供人复核。
    实测全库 887 行本来就没有可补的真缺口 —— 写回只会是纯风险，没有收益。

★ 五类问题（每类都对应真实库里可观测的坏数据形状）：

  P1 `dangling_parent`  父键在本表/部件表都解析不到（143 行）。子件挂在一个不存在的父上，
                        建树时只能被当成根 → 分层 BOM 少一层。
  P2 `missing_parent`   空父但**不是** level=1（真缺口：行本身声明了不是根，却没父）。
                        实测当前为 0，但要留探测，因为一旦出现就是严重结构缺陷。
  P3 `level_mismatch`   有父但 level 与父链深度不符（例如父是 lv=2、子却写 lv=1）。
  P4 `evidence_conflict` VLM 载荷声明的父级与库内 parent **不一致**且两侧都可解析。
                        这是最有价值的一类：它不臆造，只指出「VLM 说是 A，库里是 B」。
  P5 `identity_ambiguous` 同 (part_no, name) 多行且既有父级不一致（跨部件同名归并的根源）。

★ 三条硬约束：
  1. **绝不写库**：只有 SELECT + 只读文件，报告里 `writes=0` 是硬断言（有红线测试）。
  2. **绝不臆造**：证据对不上就不报；每条 issue 必须带 `evidence` 说明依据。
  3. **可复核**：每条 issue 带 row_key/seq/part_no/name/当前值/建议值/依据/严重度，
     前端可逐条展开，人能一眼判断真假。
"""
from __future__ import annotations

import logging
from typing import Any

_log = logging.getLogger("cad_bom.graph.checker")

#: 严重度：hard=一定影响建树/显示；soft=可能影响；info=仅供参考
SEV_HARD = "hard"
SEV_SOFT = "soft"
SEV_INFO = "info"

#: 问题类型 → 中文标签（前端直接展示，避免前端再维护一份映射）
ISSUE_LABELS = {
    "dangling_parent": "父键悬空（子件挂在不存在的父上）",
    "missing_parent": "缺父（非根行却没有父）",
    "level_mismatch": "层级与父链深度不符",
    "evidence_conflict": "VLM 父级与库内不一致",
    "identity_ambiguous": "同名同号多行、父级不一致",
}


def _s(v: Any) -> str:
    """宽松转字符串。★ 必须先把 0 当有效值（2026-11-14 修 bug）。

    旧写法 `str(v or "")` 会把 `seq=0` 变成空串 —— 而 seq=0 恰恰是一张图纸的**第一行**，
    结果行键变成 `图纸|` 而不是 `图纸|0`，该行的 issue 定位全错（红线测试抓到的）。
    """
    if v is None:
        return ""
    return str(v).strip()


def _key(v: Any) -> str:
    return _s(v).upper()


def _rk(pdf_name: str, seq: Any) -> str:
    return f"{pdf_name}|{_s(seq)}"


def build_resolvable(parts: list[dict[str, Any]],
                     assemblies: list[dict[str, Any]] | None) -> set[str]:
    """父键可解析集合 = 本表 part_no/name ∪ 部件表 part_no/name（大写）。

    ★ 必须并入 assemblies_json：项目铁律「装配行从不入 cad_parse_parts」，
      只扫 parts 会把真实部件（如 FBSA2A24001-2）误判悬空。
      2026-11-14 实测：漏了这一步曾把 24 行正确父级当成悬空。本函数是
      structure_writer / 本校验器的**唯一**判据实现，不允许各自维护一份。
    """
    out: set[str] = set()
    for src in (parts or [], assemblies or []):
        for r in src:
            for k in ("part_no", "name"):
                v = _key(r.get(k))
                if v:
                    out.add(v)
    return out


def _row_depths(parts: list[dict[str, Any]],
                resolvable: set[str]) -> dict[int, int | None]:
    """算**每一行**的应然层级深度（根=1）；无法确定的行给 None（不猜）。

    ★ 为什么必须按行算、不能按 part_no 算（2026-11-14 修 bug）：
      同一 part_no 在表内常有多行（材料派生行与宿主件同名，实测 RAW-316L 有 5 行），
      若按业务键缓存深度，一行是根就会让同号的其他行全被算成根 →
      产出 110 条「层级不符」假阳性（实测其中绝大多数是这个原因）。

    ★ 只在该行的父**能唯一落到本表某一行**时才判定：
      · 父为空 / 父解析不到 → 该行是根，深度 1（与定根铁律一致）；
      · 父是部件（在部件表、不在本表）→ 深度**未知**（返回 None，不猜）；
      · 父在本表命中多行（同名同号）→ 深度未知（不猜）。
    宁可不报，绝不把「猜出来的层级」当缺陷报出去。
    """
    # 业务键 → 本表行下标（只在唯一时可用于父链上溯）
    by_key: dict[str, list[int]] = {}
    for i, p in enumerate(parts or []):
        for k in ("part_no", "name"):
            v = _key(p.get(k))
            if v:
                by_key.setdefault(v, []).append(i)

    cache: dict[int, int | None] = {}

    def _depth(i: int, seen: set[int]) -> int | None:
        if i in cache:
            return cache[i]
        if i in seen:                     # 环（含自指父）→ 深度不可判定，绝不报
            return None
        p = parts[i]
        pv = _key(p.get("parent"))
        pno = _key(p.get("part_no"))
        if not pv:
            cache[i] = 1
            return 1
        if pv == pno:                     # 自指父：父就是自己 → 不可判定
            cache[i] = None
            return None
        if pv not in resolvable:
            cache[i] = 1                  # 悬空父 → 建树时按根处理（P1 已单独报告）
            return 1
        cands = by_key.get(pv)
        if not cands or len(cands) != 1:
            cache[i] = None               # 部件/歧义 → 不猜
            return None
        d = _depth(cands[0], seen | {i})
        cache[i] = (d + 1) if d else None
        return cache[i]

    for i in range(len(parts or [])):
        _depth(i, set())
    return cache


def _parent_depths(parts: list[dict[str, Any]],
                   resolvable: set[str]) -> dict[str, int]:
    """保留旧接口：按业务键汇总一份深度（仅供向后兼容，请优先用 `_row_depths`）。"""
    rd = _row_depths(parts, resolvable)
    out: dict[str, int] = {}
    for i, d in rd.items():
        if d is None:
            continue
        out.setdefault(_key(parts[i].get("part_no")), d)
    return out


def check_structure(pdf_name: str,
                    parts: list[dict[str, Any]],
                    assemblies: list[dict[str, Any]] | None = None,
                    vlm: Any | None = None) -> dict[str, Any]:
    """对账一份图纸的已落库结构。返回可直接 json 化的诊断报告，绝不抛、绝不写。

    参数里 `vlm` 是 `backend.graph.contracts.VlmParseResult`（可空）：
    给了才会做 P4「VLM 父级 vs 库内父级」对账，不给则跳过并记 reason。
    """
    issues: list[dict[str, Any]] = []
    notes: list[str] = []
    parts = parts or []
    resolvable = build_resolvable(parts, assemblies)

    if not parts:
        return {"ok": True, "pdf_name": pdf_name, "rows": 0, "issues": [],
                "counts": {}, "notes": ["无部件行，跳过结构校验"], "writes": 0,
                "resolvable_keys": 0}

    # ---- P5 身份歧义组（先算，P1 分类时要排除这些行，避免重复报告）----
    id_group: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for p in parts:
        gp = (_key(p.get("part_no")), _key(p.get("name")))
        id_group.setdefault(gp, []).append(p)
    ambiguous_seqs: set[str] = set()
    for gp, rows in id_group.items():
        if len(rows) < 2 or not any(gp):
            continue
        parents = {_key(r.get("parent")) for r in rows}
        if len(parents) > 1:
            for r in rows:
                ambiguous_seqs.add(_s(r.get("seq")))
            issues.append({
                "type": "identity_ambiguous", "severity": SEV_SOFT,
                "row_keys": [_rk(pdf_name, r.get("seq")) for r in rows],
                "seqs": [_s(r.get("seq")) for r in rows],
                "part_no": _s(rows[0].get("part_no")),
                "name": _s(rows[0].get("name")),
                "current": sorted(parents - {""}),
                "suggest": "",
                "evidence": (f"同 (part_no,name) 共 {len(rows)} 行，父级有 "
                             f"{len(parents)} 种；按名称归并会把其中一行判错"),
                "message": "同号同名多行但父级不一致：自动归并必然改坏一行，需人工确认归属",
            })

    # ---- P1 悬空父 ----
    for p in parts:
        pv = _s(p.get("parent"))
        if not pv:
            continue
        if _key(pv) in resolvable:
            continue
        issues.append({
            "type": "dangling_parent", "severity": SEV_HARD,
            "row_keys": [_rk(pdf_name, p.get("seq"))],
            "seqs": [_s(p.get("seq"))],
            "part_no": _s(p.get("part_no")), "name": _s(p.get("name")),
            "current": pv, "suggest": "",
            "evidence": ("父键「%s」在本表 part_no/name 与 assemblies_json 中都解析不到"
                         "（本表可解析键共 %d 个）" % (pv, len(resolvable))),
            "message": "子件挂在解析不到的父上，建树时只能当根 → 分层 BOM 少一层",
        })

    # ---- P2 缺父（非根行没父）----
    for p in parts:
        pv = _s(p.get("parent"))
        if pv:
            continue
        lv = _s(p.get("level"))
        if lv in ("", "0", "1"):
            continue
        issues.append({
            "type": "missing_parent", "severity": SEV_HARD,
            "row_keys": [_rk(pdf_name, p.get("seq"))],
            "seqs": [_s(p.get("seq"))],
            "part_no": _s(p.get("part_no")), "name": _s(p.get("name")),
            "current": "", "suggest": "",
            "evidence": f"行自身 level={lv}（非根），但 parent 为空",
            "message": "该行声明了自己不是根，却没有父级 → 层级口径自相矛盾",
        })

    # ---- P3 层级与父链深度不符（按**行**算，父不唯一/是部件时一律不报）----
    row_depth = _row_depths(parts, resolvable)
    for i, p in enumerate(parts):
        pv = _s(p.get("parent"))
        if not pv:
            continue
        if _key(pv) not in resolvable:
            continue          # 悬空已由 P1 报告，不重复
        lv_raw = _s(p.get("level"))
        if not lv_raw.isdigit():
            continue
        lv = int(lv_raw)
        if lv <= 0:
            continue
        exp = row_depth.get(i)
        if exp is None or exp <= 0:
            continue          # 深度不可判定 → 绝不猜着报缺陷
        if lv != exp:
            issues.append({
                "type": "level_mismatch", "severity": SEV_SOFT,
                "row_keys": [_rk(pdf_name, p.get("seq"))],
                "seqs": [_s(p.get("seq"))],
                "part_no": _s(p.get("part_no")), "name": _s(p.get("name")),
                "current": lv, "suggest": exp,
                "evidence": (f"按父链上溯深度应为 {exp}（父={pv}），库内 level={lv}"),
                "message": "层级与父链深度不一致：缩进/合计会与实际结构对不上",
            })

    # ---- P4 VLM 证据对账（不臆造：只报两侧都可解析且不相等的情况）----
    if vlm is None:
        notes.append("未提供 VLM 载荷：跳过「VLM 父级 vs 库内父级」对账")
    else:
        vlm_pairs = _vlm_parent_pairs(pdf_name, parts, vlm, assemblies)
        if not vlm_pairs:
            notes.append("VLM 载荷里没有可对账（可解析）的父级声明")
        n_conf = 0
        for rk, pno_name, vlm_parent in vlm_pairs:
            cur = _row_parent(parts, rk, pdf_name)
            if not cur:
                continue                     # 库内空父 → 属补空场景，不在校验器职责内
            if _key(cur) == _key(vlm_parent):
                continue
            n_conf += 1
            row = _row_by_key(parts, rk, pdf_name) or {}
            issues.append({
                "type": "evidence_conflict", "severity": SEV_SOFT,
                "row_keys": [rk], "seqs": [_s(row.get("seq"))],
                "part_no": _s(row.get("part_no")), "name": _s(row.get("name")),
                "current": cur, "suggest": vlm_parent,
                "evidence": (f"PDF-VLM 载荷声明父级「{vlm_parent}」，"
                             f"库内 parent=「{cur}」，两侧均可解析"),
                "message": "两个可解析父级互斥：需人工确认哪个对（校验器不改数据）",
            })
        notes.append(f"VLM 父级对账：可对账 {len(vlm_pairs)} 条，冲突 {n_conf} 条")

    counts: dict[str, int] = {}
    for it in issues:
        counts[it["type"]] = counts.get(it["type"], 0) + 1
    hard = sum(1 for it in issues if it["severity"] == SEV_HARD)

    return {
        "ok": hard == 0,
        "pdf_name": pdf_name,
        "rows": len(parts),
        "issues": issues,
        "counts": counts,
        "hard_count": hard,
        "soft_count": sum(1 for it in issues if it["severity"] == SEV_SOFT),
        "empty_parent": sum(1 for p in parts if not _s(p.get("parent"))),
        "dangling_parent": counts.get("dangling_parent", 0),
        "notes": notes,
        "resolvable_keys": len(resolvable),
        # ★ 硬断言：本模块绝不写库。留这个字段是为了让红线测试能直接断言。
        "writes": 0,
        "policy": "read_only（只报告不写库）",
    }


# ---------------------------------------------------------------- 内部辅助

def _row_by_key(parts: list[dict[str, Any]], rk: str,
                pdf_name: str) -> dict[str, Any] | None:
    for p in parts:
        if _rk(pdf_name, p.get("seq")) == rk:
            return p
    return None


def _row_parent(parts: list[dict[str, Any]], rk: str, pdf_name: str) -> str:
    r = _row_by_key(parts, rk, pdf_name)
    return _s(r.get("parent")) if r else ""


def _vlm_parent_pairs(pdf_name: str, parts: list[dict[str, Any]],
                      vlm: Any,
                      assemblies: list[dict[str, Any]] | None = None
                      ) -> list[tuple[str, str, str]]:
    """从 VLM 载荷抽 (DB 行键, 子件键, VLM 声明的父) —— 只保留能唯一对上行的那几条。

    ★ 唯一性要求：同一 part_no/name 在表内命中多行 → 放弃（宁可不报，绝不猜）。
      这与 fusion._row_index 的口径一致，避免把 A 行的证据挂到 B 行。

    ★ 父键的可解析集合必须**并入 assemblies**（2026-11-14 修 bug）：
      项目铁律「装配行从不入 cad_parse_parts」，B12217-CP-15 的 17 行父级全是
      `B12217-A1`..`A4` 这类**只存在于 assemblies_json** 的部件。此前只扫 parts，
      这些父键全被当成「解析不到」而丢弃 → 全库证据冲突恒为 0（假阴性：
      明明有 174 条 VLM 父级边，却一条都没对上账）。
      注意：子件侧仍需落在**本表某一行**（只有本表行才有 parent 可对账）。
    """
    by_pno: dict[str, list[dict[str, Any]]] = {}
    by_name: dict[str, list[dict[str, Any]]] = {}
    for p in parts or []:
        k = _key(p.get("part_no"))
        if k:
            by_pno.setdefault(k, []).append(p)
        nm = _key(p.get("name"))
        if nm:
            by_name.setdefault(nm, []).append(p)

    def _uniq_pno(k: str) -> dict[str, Any] | None:
        v = by_pno.get(_key(k)) or []
        return v[0] if len(v) == 1 else None

    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    resolvable = build_resolvable(parts, assemblies)   # ★ 含部件表，父可以是部件
    try:
        pages = list(getattr(vlm, "page_results", None) or [])
    except Exception:                            # noqa: BLE001
        _log.warning("读取 VLM 载荷失败 pdf_name=%r", pdf_name, exc_info=True)
        return out

    for page in pages:
        data = (page or {}).get("data") if isinstance(page, dict) else None
        if not isinstance(data, dict):
            continue
        for x in (data.get("parts") or []):
            if not isinstance(x, dict):
                continue
            child = _s(x.get("part_no") or x.get("name"))
            praw = _s(x.get("parent"))
            if not child or not praw:
                continue
            if _key(praw) not in resolvable:
                continue                          # 父键解析不到 → 该证据不可用，丢弃
            row = _uniq_pno(x.get("part_no")) or (
                (by_name.get(_key(x.get("name"))) or [None])[0]
                if len(by_name.get(_key(x.get("name")) or "") or []) == 1 else None)
            if not row:
                continue
            rk = _rk(pdf_name, row.get("seq"))
            if rk in seen:
                continue
            seen.add(rk)
            out.append((rk, child, praw))
    return out
