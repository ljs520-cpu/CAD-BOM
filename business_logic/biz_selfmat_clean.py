# -*- coding: utf-8 -*-
"""自动派生材料行的「替换式重派生」清理（纯函数、无 IO、异常可回退）。

背景（2026-10-31 用户实报：BOM 树同一产品同一层出现重复材料行）：
  `derive_analysis_materials` 的幂等判据是 `_host_key`，但它在 `normalize_bom_ids`
  之前生成 —— 那时宿主还叫「门板」，唯一化之后宿主行键变成「门板#2/#3…」，
  下一次派生认不出旧材料行，于是又追加一套基材/封边/占位行（收口条、门板实测重复）。

做法：
  派生是确定性的 —— 每次派生先把**上一轮自动派生**的材料行剥离，让派生变成
  「替换」而不是「追加」。剥离时把材料行上的工序退回宿主（与派生时的移挂对称），
  宿主 `_selfmat_decomposed` 复位；随后重派生会按当前宿主行键重新产出一套。
  已落库的重复行因此在下一次保存 / 建树时自愈，不需要手洗数据。

保守边界（绝不动用户数据）：
  · `_manually_hosted`：界面人工改挂过的材料行 → 保留；
  · `_from_template`：部件结构模板下阶行 → 保留（模板自带幂等）；
  · 无 `_selfmat` 标记的材料行（人工新增 / 声明材质行）→ 保留。

宿主定位顺序（尽量准，定不准宁可不退工序）：
  `_host_key` 命中宿主 node_key / part_no → `_mat_of` 命中唯一件名 →
  parent 命中唯一件名 → 最近一个非材料行（派生时材料行紧跟宿主）→
  部件表按名字（部件级材质行）。同名多宿主时取「本行之前最近的那个」。
"""


def _procs_of(row):
    """行上的工序 → [{name, times}]（procs 优先，兼容 processes 纯名字格式）。

    ★ 2026-10-31：**不能两个字段都读** —— 材料行同时带 `procs=[{name,times}]` 和
      `processes=[name]`，两份都收会得到「封边×2 / 开料×2」，退回宿主后工序翻倍。
      有结构化 procs 就只认它；procs 为空才退回 processes。
    """
    srcs = [row.get("procs")] if row.get("procs") else [row.get("processes")]
    out, seen = [], set()
    for src in srcs:
        for it in (src or []):
            nm = it.get("name") if isinstance(it, dict) else it
            tm = it.get("times", 1) if isinstance(it, dict) else 1
            nm = str(nm or "").strip()
            if not nm:
                continue
            try:
                tm = max(int(float(tm or 1)), 1)
            except (TypeError, ValueError):
                tm = 1
            if (nm, tm) not in seen:
                seen.add((nm, tm))
                out.append({"name": nm, "times": tm})
    return out


def _merge_procs(host, procs):
    """把工序并回宿主（按名字去重，保留宿主原有顺序与次数）。返回新增条数。"""
    if not procs:
        return 0
    cur = _procs_of(host)
    names = {p["name"] for p in cur}
    added = []
    for p in procs:
        if p["name"] in names:
            continue
        names.add(p["name"])
        added.append(p)
    if not added:
        return 0
    host["procs"] = cur + added
    host["processes"] = [p["name"] for p in host["procs"]]
    return len(added)


def _is_auto_row(row):
    """是否是「上一轮自动派生」的材料行（可剥离）。"""
    if str(row.get("category") or "") != "材料":
        return False
    # ★ 2026-11-28（用户实报「手工新增的材料保存后看不到」）：
    #   界面点「+ 新增材料」建出来的行同样是 category=材料 + _selfmat，但它是**人建的**，
    #   不是派生出来的。以前这里只认 _selfmat → 保存时被当自动行整行剥离，
    #   重派生又造不出它（没有宿主几何），结果「新增了、保存后没了」。
    #   人工新增行（_manual_added）与人工改挂行（_manually_hosted）同等保留。
    if row.get("_manual_added"):
        return False
    if not row.get("_selfmat"):
        return False
    if row.get("_manually_hosted") or row.get("_from_template"):
        return False
    return True


def _host_name_of(row):
    return (str(row.get("_mat_of") or "").strip()
            or str(row.get("parent") or "").strip())


def detach_derived_rows(parts, assemblies=None):
    """剥离自动派生材料行，工序退回宿主。

    返回 ``(parts, assemblies, 剥离数, 退回工序数, 旧行业务字段快照)``。

    ★ 2026-11-04（用户口径「派生行也是入库的」）：新增第 5 个返回值 ——
    旧派生行的**业务字段快照** ``{_host_key+material: {sort_code, erp_material_code, ...}}``。
    派生行上的分类编号 / ERP 编码等是用户写的，不应随剥离丢。调用方重派生后按同键
    把这些字段继承回新行上。
    """
    parts = list(parts or [])
    asms = list(assemblies or [])
    # ★ 业务字段清单（用户口径：派生行也是入库的，这些字段随派生行走不应丢）
    _BUSINESS_FIELDS = (
        "sort_code", "erp_material_code", "erp_match_status", "erp_type",
        "erp_sort_code",          # 分类编号（和 sort_code 同义，兼容旧数据）
        "price", "density", "weight",
    )
    _legacy_kept = {}   # ← 新增：旧派生行业务字段快照
    if not any(_is_auto_row(p) for p in parts):
        return parts, asms, 0, 0, {}   # ← 改：加第 5 返回值

    idx_key, idx_no, idx_name = {}, {}, {}
    for p in parts:
        if str(p.get("category") or "") == "材料":
            continue
        for field, idx in (("node_key", idx_key), ("part_no", idx_no), ("name", idx_name)):
            v = str(p.get(field) or "").strip()
            if v:
                idx.setdefault(v, []).append(p)
    asm_by_name = {}
    for a in asms:
        nm = str(a.get("name") or "").strip()
        if nm:
            asm_by_name.setdefault(nm, []).append(a)

    def _pick(cands, before_row):
        """同名多宿主：取本行之前最近的那个（派生时材料行紧跟宿主）。"""
        if not cands:
            return None
        if len(cands) == 1:
            return cands[0]
        for cand in reversed(parts):
            if cand is before_row:
                break
            if any(cand is c for c in cands):
                return cand
        return cands[0]

    kept, lost_hosts, lost_asms = [], [], []
    restored = detached = 0
    last_host = None
    for row in parts:
        if not _is_auto_row(row):
            kept.append(row)
            if str(row.get("category") or "") != "材料":
                last_host = row
            continue
        detached += 1
        # ★ 收集旧派生行业务字段快照（派生行重造后按同键继承回来）
        _hk_snap = str(row.get("_host_key") or "").strip()
        _mat_snap = str(row.get("material") or "").strip()
        if not _mat_snap:
            _mat_snap = str(row.get("name") or row.get("part_no") or "").strip()
        _pfx_snap = str(row.get("parent") or "").strip()
        if _hk_snap or _pfx_snap:
            _key_snap = (_hk_snap + "|" + _mat_snap) if _hk_snap else (_pfx_snap + "|" + _mat_snap)
            _snap = {}
            for _bf in _BUSINESS_FIELDS:
                _v = row.get(_bf)
                if _v not in (None, ""):
                    _snap[_bf] = _v
            if _snap:
                _legacy_kept[_key_snap] = _snap
        procs = _procs_of(row)
        hk = str(row.get("_host_key") or "").strip()
        mf = _host_name_of(row)
        # 优先「本行之前最近的非材料行」：派生时材料行紧跟宿主，这是同名多宿主
        # （门板 / 门板#2…）下唯一能区分归属的证据。只按 idx_key 会全部命中第一块板，
        # 把第二块板的工序次数并到第一块上（工序串行放大）。
        host = None
        if last_host is not None:
            lh_key = str(last_host.get("node_key") or "").strip()
            lh_no = str(last_host.get("part_no") or "").strip()
            lh_nm = str(last_host.get("name") or "").strip()
            if (mf and mf == lh_nm) or (hk and hk in (lh_key, lh_no, lh_nm)):
                host = last_host
        if host is None and hk:
            host = _pick(idx_key.get(hk), row)
        if host is None and hk:
            host = _pick(idx_no.get(hk), row)
        if host is None and mf:
            host = _pick(idx_name.get(mf), row)
        if host is None and last_host is not None:
            lh = str(last_host.get("node_key") or last_host.get("part_no") or "").strip()
            ln = str(last_host.get("name") or "").strip()
            if (hk and hk in (lh, str(last_host.get("part_no") or "").strip())) \
                    or (mf and mf == ln) \
                    or (str(row.get("parent") or "").strip() in (ln, lh)):
                host = last_host
        if host is not None:
            restored += _merge_procs(host, procs)
            lost_hosts.append(host)
            continue
        # 部件级材质行：宿主是装配节点（parent=部件名）
        par = str(row.get("parent") or "").strip()
        asm = _pick(asm_by_name.get(par), None) if par else None
        if asm is not None:
            restored += _merge_procs(asm, procs)
            asm.pop("_procs_on_material", None)
            lost_asms.append(asm)
        # 两条宿主都找不到：行照删（幂等优先），工序随行丢弃（宿主已不在列表，无处可退）

    # 丢掉行的宿主复位「已拆材料」标记 —— 重派生会按是否真产出行重新置位。
    # 模板宿主不动（模板下阶材料行仍在，标记归模板管）。
    if lost_hosts or lost_asms:
        remain_keys, remain_names = set(), set()
        for r in kept:
            if str(r.get("category") or "") != "材料":
                continue
            _hk = str(r.get("_host_key") or "").strip()
            _mf = str(r.get("_mat_of") or "").strip()
            if _hk:
                remain_keys.add(_hk)
            if _mf:
                remain_names.add(_mf)
        for host in lost_hosts:
            if host.get("_from_template"):
                continue
            _hk = str(host.get("node_key") or host.get("part_no") or "").strip()
            _nm = str(host.get("name") or "").strip()
            if _hk in remain_keys or _nm in remain_names:
                continue
            host.pop("_selfmat_decomposed", None)
    return kept, asms, detached, restored, _legacy_kept   # ← 加第 5 返回值
