# -*- coding: utf-8 -*-
"""biz_material_hostbind —— 材料行宿主键**落库前**对齐（2026-11-19）。

用户口径：「为啥要前端渲染，都是在派生材料提前插入表数据的」。
即：材料行的归属必须**在写表那一步就正确**，读表/渲染只按数据展示，不再纠正。

问题（实测亚振无锡 602# 厨房）：
  · 派生时材料行的 `_host_key` 取的是宿主的 node_key，本来是 `左旁板#7`；
  · 但落库链路里 `normalize_bom_ids` 会给**没有图号的行**补 `ROW{n}`，宿主节点键被
    改成 ROW 编号，材料行的 `_host_key` 却没跟着改 → 库里出现 `_host_key='ROW4'`
    而宿主 node_key 是 `左旁板#7` → 读表建树时断链，只能回落中文名，同名多块板
    就把一批料挂到同一块板上（界面上表现为同一块板出现两遍）。

本模块只做一件事：按**确定性证据**把材料行的 `_host_key` 重新指向宿主最终 node_key，
证据链（同 derive 口径，逐级收窄，收不唯一就不改）：

  ① 宿主候选 = 同图同批里 name / part_no / node_key 命中 `_mat_of`（或 `parent`）的非材料行；
  ② 规格一致（材料行 spec == 宿主 spec，派生时就是照抄宿主）；
  ③ 料名等于宿主声明的材质（基材行 name 就是材质名，同规格两块板靠材质区分）；
  ④ 产品段一致（product_prefix）；
  ⑤ 唯一才落键，否则原样保留（宁可留旧键，也不乱绑）。

幂等：已指向唯一有效宿主的行直接跳过；不写库、不改任何业务数值，只改 `_host_key` / `_mat_of`。
"""
from __future__ import annotations


def _s(v):
    return str(v or "").strip()


def _is_mat(p):
    return p.get("_selfmat") is True or _s(p.get("category")) == "材料"


def rebind_material_hosts(parts, log=None):
    """返回 (parts, stats)。stats = {bound, kept, unresolved}。"""
    parts = list(parts or [])
    stat = {"bound": 0, "kept": 0, "unresolved": 0}

    # 宿主索引：name / part_no / node_key 三种写法都可能被 _mat_of 用到
    idx = {}
    hosts = []
    for p in parts:
        if _is_mat(p):
            continue
        hosts.append(p)
        for k in (_s(p.get("name")), _s(p.get("part_no")), _s(p.get("node_key"))):
            if k:
                # 同一宿主可能 name/part_no/node_key 三个键同值 → 必须按对象去重，
                # 否则「单候选」会被误判成多候选而放弃绑定（实测 kept 全量）。
                _lst = idx.setdefault(k, [])
                if not any(x is p for x in _lst):
                    _lst.append(p)
    if not hosts:
        return parts, stat

    _host_keys = {_s(h.get("node_key")) or _s(h.get("part_no")) for h in hosts}

    for p in parts:
        if not _is_mat(p):
            continue
        hk = _s(p.get("_host_key"))
        _cand = list(idx.get(_s(p.get("_mat_of"))) or idx.get(_s(p.get("parent"))) or [])
        if not _cand:
            stat["unresolved"] += 1
            continue
        if len(_cand) > 1:
            # ① 规格一致
            _sp = _s(p.get("spec"))
            if _sp:
                _c2 = [h for h in _cand if _s(h.get("spec")) == _sp]
                _cand = _c2 or _cand
            if len(_cand) > 1:
                # ② 料名 == 宿主声明材质（基材行 name 就是材质名；同规格两块板靠材质区分）
                _mn = _s(p.get("name"))
                _c3 = [h for h in _cand if _s(h.get("material")) == _mn]
                _cand = _c3 or _cand
            if len(_cand) > 1:
                # ③ 产品段一致
                _pf = _s(p.get("product_prefix"))
                if _pf:
                    _c4 = [h for h in _cand if _s(h.get("product_prefix")) == _pf]
                    _cand = _c4 or _cand
        if len(_cand) != 1:
            # 收不唯一：保留原键（若原键本身无效，退成空，让宿主名兜底展示）
            if hk and hk not in _host_keys:
                p["_host_key"] = ""
                stat["unresolved"] += 1
            else:
                stat["kept"] += 1
            continue
        _h = _cand[0]
        p["_host_key"] = _s(_h.get("node_key")) or _s(_h.get("part_no"))
        p["_mat_of"] = _s(_h.get("name"))
        # 材料行跟随宿主：产品归属 / 产品名 / 图号一并跟上（派生层口径）
        for _f in ("product_prefix", "product_name", "drawing_no"):
            _v = _s(_h.get(_f))
            if _v:
                p[_f] = _v
        stat["bound"] += 1

    if log:
        log("[宿主对齐] 材料行 %d 条：重绑 %d · 原键有效 %d · 无唯一宿主 %d"
            % (sum(1 for x in parts if _is_mat(x)), stat["bound"],
               stat["kept"], stat["unresolved"]))
    return parts, stat
