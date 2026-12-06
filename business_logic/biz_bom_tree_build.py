# -*- coding: utf-8 -*-
"""biz_bom_tree_build —— 层级推断 / 建树（⑦ 业务逻辑区）。

阶段二（2026-10-15）：**正文已从 backend/engine_bom.py 迁入本模块**。
引擎内保留同名「薄包装」入口（同签名/同行为），调用方无感。
本模块**不再**向引擎做属性转发（已无未迁入属性），故不会重复加载引擎副本。

业务逻辑链（四段）
------------------
[输入]     归一后的 parts + assemblies（可跨产品的 all_assemblies）
[业务规则] _dedup_assemblies 去脏去重；_parent_from_partno / _guess_parent 图号前缀推父子；
           _is_bare_material_owner 裸材质不当部件；_drop_product_body 去产品本体；
           _real_owner「未分类」兜底桶不当父件
[核心计算] group_parts_by_assembly → _compute_part_hierarchy → _enrich_parts_with_hierarchy
           → _assign_level_path；_cad_infer_hierarchy / _cad_rebuild_assembly_nodes 组件层重建
[输出]     部件分组 + level/parent/node_type + 点分层级号 + 补全后的 parts

依赖注入（引擎侧入口传入，避免按中文名 import 引擎得到第二份副本）
--------------------------------------------------------------------
· config ：CONFIG（product_no / product_name），由 group_parts_by_assembly /
            _dedup_assemblies / _compute_part_hierarchy / _enrich_parts_with_hierarchy
            的引擎入口注入。

源函数映射（现 backend/engine_bom.py 行号）
--------------------------------------
_drop_product_body L4221 · _dedup_assemblies L8611 · _guess_parent L8637 ·
_parent_from_partno L8656 · group_parts_by_assembly L8701 · _compute_part_hierarchy L8884 ·
_enrich_parts_with_hierarchy L8950 · _assign_level_path L8962 · _DUMMY_OWNERS L10357 ·
_real_owner L10360 · _is_bare_material_owner L10867 · _cad_partno_parent_candidates L10901 ·
_cad_rebuild_assembly_nodes L10940 · _cad_infer_hierarchy L11003
（build_tree L8976 / _build_product_tree L9170 因与 material_db/process_db/unit_db/cost_summary
  等计价链路强耦合，仍留引擎，待编排层批次；_split_material_chain / _material_segments_of /
  _composite_material_segs / _is_known_material 因依赖 material_db / DENSITY_TABLE，亦留引擎。）
"""

import re

from common.material_tags import normalize_material_tag as _mtag


# ============ 输入（去脏去重 · 按所属部件分组） ============
def _dedup_assemblies(assemblies, config=None):
    """总装图识别出的子部件去脏去重。

    模型逐页看图时会把同一部件重复识别，也会把产品图号/空图号当成部件行，
    直接落库会让 BOM 树多出一堆空节点。规则：
      ① 图号与名称都空 → 丢；② 图号 = 产品图号 → 丢（那是产品本身，不是子部件）；
      ③ (名称, 图号) 重复 → 只留首次出现。"""
    seen, out = set(), []
    prod_no = ((config or {}).get("product_no") or "").strip().upper()
    for a in (assemblies or []):
        if not isinstance(a, dict):
            continue
        nm = (a.get("name") or "").strip()
        no = (a.get("part_no") or "").strip()
        if not nm and not no:
            continue
        if no and prod_no and no.upper() == prod_no:
            continue
        key = (nm.upper(), no.upper())
        if key in seen:
            continue
        seen.add(key)
        out.append(a)
    return out


#: 内部「产出通道」键 → 树上显示的中文归类名（★ 2026-11-19）。
#: 这些键是数据来源标记（source），不该出现在界面；但五金补行 parent 为空，
#: canon 会回退成 source 本身 → 树上凭空多出一个名叫 `hardware_rule` 的部件。
#: 只在 **显示层** 换名，数据侧 source 保持原值（_NON_DET_SRC / 溯源统计照旧）。
_SRC_LABEL = {
    "hardware_rule": "组装拉手",       # 五金声明补行（cad_hardware_rules.ensure_hardware_rows）
}


def _hardware_group_label(parts):
    """hardware_rule 补行的树节点名。

    ★ 2026-11-25（用户实报「拉手数据重复」）：补行里如果**没有拉手**（本图只有
      铰链/门吸，拉手是图纸 09 行），再叫「组装拉手」就会和真实 09拉手 在树上
      并排出现两个拉手节点。没有拉手时统一归到「五金配件」；只有补行本身确实
      含拉手（如整装订单只声明「拉手；DTC」）时才保留旧名「组装拉手」。
    """
    for p in (parts or []):
        if str(p.get("source") or "").strip().lower() != "hardware_rule":
            continue
        nm = str(p.get("name") or "")
        if "拉手" in nm or "把手" in nm:
            return "组装拉手"
    return "五金配件"


def group_parts_by_assembly(parts, assemblies=None, all_assemblies=None, config=None):
    """把部件按「所属部件(source)」分组，供 build_tree 与分层BOM 共用，**单一事实来源**。
    返回 (asm_specs, parts_by_asm, children_of, top_asms, canon, all_asm_names)：
    - asm_specs：来自 assemblies 列表的显式部件（名→规格）
    - parts_by_asm：部件按 canon(source) 分组（含「未分类」与仅出现在部件里的隐式部件名）
    - children_of / top_asms：子部件嵌套关系
    - canon：source → 规范部件名的映射（去尾随数字/短横、忽略大小写）
    - all_asm_names：最终会出现在树里的**全部**部件名（显式 ∪ 隐式），按确定顺序
      分层BOM 据此生成 A 行，保证与树形结构完全一致。

    all_assemblies —— 可选，全局装配件清单（跨产品）。rec_map（图号→中文名 反查）用它构建，
        这样「借图/共享部件」跨产品指父（如 双边设计的 连接板 用在 左 的 夹具主体 下）
        也能正确解析，不会因 per-product 分组而漏注册父件图号。结构(asm_specs)仍只取
        本组 assemblies，不受影响。缺省回退 assemblies（单产品老数据行为不变）。"""
    if all_assemblies is None:
        all_assemblies = assemblies
    def _int(v, d=1):
        try:
            return int(float(v or d))
        except (ValueError, TypeError):
            return d
    asm_specs = {}
    # ★★ 2026-11-06 修复（用户口径「不是用图号，而是它本身就有层级」的真因）：
    #   旧实现 `asm_specs[nm] = {...}` 以**部件中文名**为键 —— 同名不同图号的部件
    #   （实测：木饰面单 有两个「二层次卧床背景」，图号 26040272-02 / -03；
    #    A项目图纸 有 3 个「夹具主体」，图号 FBSA2A24001-3 / -05-1 / -06-1；
    #    实测全库 16 组）会被**后写覆盖前写**，只剩最后一条：
    #     · 另一个部件节点整个消失（树里少一件，BOM 里也少一个父阶）；
    #     · 数字段被折叠后，两个部件的部件全挂到同一个父节点下（层级串了）。
    #   修法：名字仍作主键（所有既有调用方零改动），但**同名且图号不同**时给后出现
    #   的那些生成可区分键 `名字#图号`，让每个部件各自成一节点。图号为空/相同的
    #   真重复行（同一件被解析两遍）仍按旧口径折叠成一条，不制造幽灵节点。
    _asm_name_pns = {}           # 名字 → 该名字下已出现过的图号集合
    for a in (assemblies or []):
        nm = (a.get("name") or "").strip()
        if not nm:
            continue
        _pn = (a.get("part_no") or "").strip()
        _key = nm
        if _key in asm_specs:
            _prev = _asm_name_pns.get(nm) or set()
            if _pn and _pn not in _prev:
                # 同名但图号不同 → **这是另一个部件**，必须分开建节点。
                # 键里带图号，`canon()`（靠 rec_map 按图号反查）仍能把它解析回来。
                _key = "%s#%s" % (nm, _pn)
                _n = 2
                while _key in asm_specs:
                    _key = "%s#%s#%d" % (nm, _pn, _n)
                    _n += 1
            # 图号为空 / 图号相同 → 同一件被解析两遍，沿用旧口径折叠（覆盖）
        if _pn:
            _asm_name_pns.setdefault(nm, set()).add(_pn)
        asm_specs[_key] = {"name": nm, "part_no": _pn,
                           # 部件树的 drawing_no = 来源图框图号；缺了就留空，
                           # 绝不拿 part_no 顶（两者语义不同，图号要能回跳图纸）。
                           "drawing_no": (a.get("drawing_no") or "").strip(),
                           "qty": _int(a.get("qty", 1)),
                           "parent": (a.get("parent") or "").strip(),
                           # ★ 2026-11-06：同名部件的可区分键 —— build_asm 拿 name 建节点
                           #   时显示中文名，但子件归组/子部件关系必须按这个键走。
                           "_spec_key": _key,
                         # 规格/材质/自制属性要带到部件节点上 —— 界面上部件行若显示空规格，
                         # 用户会以为「解析没识别出尺寸」（实测：球标已回填 40*37.9，
                         # 但部件节点上看不到，只有展开材料行才看得到）。
                         "spec": (a.get("spec") or "").strip(),
                         "material": (a.get("material") or "").strip(),
                         # ★ 2026-11-27：部件行的人工 ERP 编码/分类也要带进树节点；
                         #   否则保存后 assemblies_json 里有新号，页面重新建树又看不到。
                         "erp_material_code": (a.get("erp_material_code") or "").strip(),
                         "erp_match_status": (a.get("erp_match_status") or "").strip(),
                         "sort_code": (a.get("sort_code") or "").strip(),
                         # ★ 2026-10-21 用户口径：类型与材质分列。部件行同样要能显示
                         #   「方管 / PLY18 / 银镜」这类构件类型（见 biz_part_type.py）。
                         "part_type": (a.get("part_type") or "").strip(),
                         # 备注右侧独立料别列（S料/R料）：部件行也要带到树节点
                         "material_tag": _mtag(a.get("material_tag")),
                         # ★ 2026-12-04：本阶加工制程 / 投料制程随装配行带进树
                         "process_routes": [str(x).strip() for x in (a.get("process_routes") or [])
                                            if str(x).strip()],
                         "feed_route": str(a.get("feed_route") or "").strip(),
                         "make_type": (a.get("make_type") or "").strip(),
                         "processes": list(a.get("processes") or []),
                         # ★ 2026-10-19：部件自制的工序已被 attach_selfmade_material_layer
                         #   移挂到材质材料行 → build_asm 据此跳过「组装×直属部件数」兜底，
                         #   否则工序搬家后部件层再算一遍组装费 = 重复计价。
                         "_procs_on_material": (a.get("_procs_on_material") or ""),
                         # ★ 2026-10-29 部件名语义匹配留痕：这一行的下阶（物料/结构）是靠
                         #   「名字匹配《部件结构模板》」补出来的（精确/规则/AI 三种方式）。
                         #   带到节点上 → 界面上打「🔗模板」徽标，可一眼看出哪些下阶是补出来的。
                         "_tpl_match": (a.get("_tpl_match") or "")}
    # 名字/图号 → 真实 asm_specs 键（同名多件时，图号优先定位到它自己那一条）
    _spec_key_by_pn = {str((sp or {}).get("part_no") or "").strip().upper(): k
                       for k, sp in asm_specs.items()
                       if str((sp or {}).get("part_no") or "").strip()}
    _spec_key_by_name = {}
    for _k, _sp in asm_specs.items():
        _spec_key_by_name.setdefault(str((_sp or {}).get("name") or "").strip(), _k)

    def _spec_key(a):
        """这条 assemblies 行对应 asm_specs 里的哪一条（同名多件按图号区分）。"""
        _pn = (a.get("part_no") or "").strip().upper()
        if _pn and _pn in _spec_key_by_pn:
            return _spec_key_by_pn[_pn]
        return _spec_key_by_name.get((a.get("name") or "").strip(), "")

    # ★ 2026-10-13 用户口径：部件(装配件)的「用量(数量)」= 它在父件明细栏里出现的数量(qty)，
    #   不是 assemblies 列表里写死的 1。例：圆棒在 FBSA2A24006-1-1 明细栏写了 3，
    #   部件节点就必须显示 3（否则「用量」与「明细栏数量」对不上，用户一眼看出错）。
    #   匹配口径：装配件图号(part_no)相同 且 归属父件(parent/source)相同 → 取明细栏行的 qty；
    #   父件为空(顶层部件)不强行覆盖，保持 assemblies 原值，避免误套到别的明细栏行。
    for a in (assemblies or []):
        nm = (a.get("name") or "").strip()
        _sk = _spec_key(a) if nm else ""
        if not nm or not _sk:
            continue
        pn = (a.get("part_no") or "").strip().upper()
        par = (a.get("parent") or "").strip().upper()
        if not par:
            continue
        for p in parts:
            p_pn = (p.get("part_no") or p.get("drawing_no") or "").strip().upper()
            p_src = (p.get("source") or p.get("parent") or "").strip().upper()
            p_nm = str(p.get("name") or "").strip()
            # 图号或名称命中其一即可（图号常因归一化被加 -D2/-D3 后缀，部件名更稳定），
            # 但必须归属父件一致，避免套到别的明细栏行。
            if p_src != par:
                continue
            if (pn and p_pn == pn) or (p_nm == nm):
                _q = _int(p.get("qty", 1))
                if _q >= 1:
                    asm_specs[_sk]["qty"] = _q
                break
    rec_map = {}
    # ★ 2026-11-06：键可能是「名字#图号」（同名多件），**必须用 sp["name"] 建名字索引**，
    #   否则 rec_map 里会冒出「二层次卧床背景#A1」这种假名字，而真名字只剩一条 → canon()
    #   把部件全指向同一个父节点（层级串掉的第二个入口）。
    for _k, _sp in asm_specs.items():
        _nm = str((_sp or {}).get("name") or "").strip()
        if not _nm:
            continue
        rec_map.setdefault(_nm.upper(), _k)
        rec_map.setdefault(re.sub(r"[\d\-]+$", "", _nm).upper(), _k)
        # ★ 图号也要能匹配到部件（2026-10-10）：模型 BOM 的父子关系一律用**图号**指，
        #   而部件节点显示的是中文名。只按名字建索引的话，部件 parent="FBSA2A24006-1"
        #   匹配不到名为「夹具主体」的部件 → 部件被甩到根层，整棵树变平。
        # ⚠ 只注册**完整图号**，绝不注册去掉尾号的图号：
        #   "FBSA2A24006-1" 去尾 → "FBSA2A24006"，正好是父件（双板立柱-左）的图号，
        #   结果子件的 parent 全被映射到父件上（实测「夹具组件」被挂成了「双板立柱-左」的子件）。
        # ★ 2026-11-06：同名多件时**图号必须指向它自己那条**（覆盖写，后写即各自那条）。
        _pn = str((_sp or {}).get("part_no") or "").strip()
        if _pn:
            rec_map[_pn.upper()] = _k
    # ★ 2026-10-12 修复「跨产品同名部件 → 幽灵裸图号装配行」：
    #   asm_specs 以「中文名」为键，同名部件（夹具主体 / 前夹板 / 立柱板下料图…）在
    #   左·右·双边 等多个产品里各出现一次 → 折叠成一条，于是只有最后一个 part_no 进了
    #   rec_map；其余同名部件的 part_no（FBSA2A24006-1 / FBSA2A24005-1 …）查不到映射，
    #   canon() 回退成裸图号 → 凭空造出 夹具主体(FBSA2A24006-1) 这类裸名隐式节点
    #   （实测 7 行：FBSA2A24006-1 / -1-1 / -1-1-1-ZK / -1-1-1 / FBSA2A24005-2-Q / -2 /
    #   FBSA2A24001-1-Q）。部件节点本就按图号建树，故必须把**每一个**装配件的
    #   part_no 都注册成 图号→中文名，不能因中文名相同而漏注册。
    #   （只注册完整图号，绝不去尾号，沿用上方「只注册完整图号」铁律，不引入父件误挂。）
    #   用 all_assemblies（全局）构建，覆盖跨产品借图件的父件图号。
    #   ★ 2026-11-06：本图 asm_specs 里已有的图号**不能**被覆盖成裸名字 ——
    #     否则同名多件的 disambiguate 键（名字#图号）会被冲掉，部件又全归到一处。
    for a in (all_assemblies or []):
        _apn = (a.get("part_no") or "").strip()
        _anm = (a.get("name") or "").strip()
        if _apn and _anm:
            _k2 = _spec_key_by_pn.get(_apn.upper())
            rec_map[_apn.upper()] = _k2 or _anm

    def canon(src):
        s = (src or "").strip()
        if not s or s == "未分类":
            return "未分类"   # 空 source 统一视作「未分类」→ 直接挂在产品下，避免出现空名部件节点
        # ★ 2026-11-19（用户口径「hardware_rule 得改成组装拉手」）：
        #   五金补行（backend/cad_hardware_rules._base_row）的 source 是内部通道键
        #   `hardware_rule`，parent 为空，于是 canon 回退成 source 本身 → 树上凭空出现一个
        #   名叫 `hardware_rule` 的隐式部件（界面就显示成 hardware_rule）。
        #   内部键不外露：这里给通道键一个中文归类名，数据侧 source 不变（_NON_DET_SRC 等
        #   判定照旧），只改树上的显示名。
        _label = _SRC_LABEL.get(s.lower())
        if _label:
            if s.lower() == "hardware_rule":
                _label = _hardware_group_label(parts)
            return _label
        u = s.upper()
        if u in rec_map:
            return rec_map[u]
        base = re.sub(r"[\d\-]+$", "", u)
        return rec_map.get(base, s)

    parts_by_asm = {}
    # ★ 2026-10-12 去重（用户口径：有装配结构就不再有同图号的子件行——它就是自制部件）：
    #   模型 BOM 里同一张下料图/展开图既建了装配节点（挂原材料子行），又被矢量解析/明细栏
    #   当部件行再出一次（借图复制还会被 normalize 加 -D3/-D4 后缀），界面上同一件出现
    #   两三遍（实测 前夹板下料图 / 立柱板下料图 / 后夹板展开图 各配 1~2 条部件行）。
    #   判重口径（双条件同时满足才剔，宁留勿删）：
    #     ① 部件图号去掉 -D/-M 数字后缀 == 某装配件的图号（同一张图）；
    #     ② 该部件的归属父件（canon 归一）与该装配件的 parent 相同（同一个父件之下）。
    #   ② 必须有：立柱板2 借用 立柱板1 的下料图（parent=FBSA2A24001-2 ≠ 部件 parent），
    #     那是立柱板2 自己的用量行，不能误删——否则立柱板2 下空无一物，
    #     违背「明细表写在谁下面就归谁」的借图铁律。
    def _base_pno(no):
        return re.sub(r"-(?:D|M)\d+$", "", str(no or "").strip(), flags=re.I).upper()
    _asm_dup_keys = set()
    for a in (assemblies or []):
        _ap = str(a.get("part_no") or "").strip().upper()
        if _ap:
            _asm_dup_keys.add((canon(a.get("parent")), _ap))
    # ★ 2026-11-11 清理：原过滤表达式含一段恒为 False 的死代码
    #   `(str(...) 或 "未分类",) and False` —— 非空元组 truthy，`truthy and False` 恒 False，
    #   纯属编辑残留，掩盖了真实判据。移除后语义不变：仅剔除「归属父件 + 去后缀图号」
    #   同时命中某装配件图号的子件行（与装配结构同图号去重）。
    parts = [p for p in parts if not (
        (canon(p.get("parent") or p.get("source")), _base_pno(p.get("part_no"))) in _asm_dup_keys
    )]
    for p in parts:
        # 图号推导层级（图号优先，覆盖现有 parent）：部件图号形如『A1-4』时，前缀『A1』
        # 命中某部件图号 → 归到该部件下。用户确认：图号优先于已写 parent。
        # ⚠ 例外：模型 BOM 的 parent 是**明细表归属算出来的**，必须锁死（_parent_locked）。
        #   借图件（立柱板2 借用「FBSA2A24001-1-Q」下料图）图号前缀指向 FBSA2A24001-1，
        #   但明细表白纸黑字写在立柱板2 下面 —— 让前缀推导覆盖，就会把立柱板2 的下料图
        #   挂到立柱板1 头上（实测立柱板1 下出现 2 张下料图、立柱板2 下一张没有）。
        #
        # ★★ 2026-11-06（用户口径「不是用图号，而是它本身就有层级」）：
        #   这里有第二个「同名部件被折叠」的入口 —— `_parent_from_partno` 只返回
        #   **部件名**，同名多件时（二层次卧床背景 A1/A2）图号信息在这一步就丢了，
        #   后面的 canon(名字) 只能落到第一条 → 左右两个部件的部件全挂到同一个父节点。
        #   修法：解析顺序改成 ① 部件自带 parent 就是某个**真实部件图号** → 直接用它定位
        #   （最精确，能区分同名件）；② 才退回图号前缀推导。
        _p_par = str(p.get("parent") or p.get("source") or "").strip()
        if not _p_par or _p_par == "未分类":
            _p_par = ""
        _derived_key = ""
        if not p.get("_parent_locked"):
            # ① parent 字段本身就是部件图号（明细表归属最常见的写法）
            _k_par = _spec_key_by_pn.get(_p_par.upper()) if _p_par else ""
            if _k_par and _k_par != "未分类":
                _derived_key = _k_par
            else:
                # ② 图号前缀推导（A1-4 → 部件 A1）；再按图号定位到它自己那条
                _dp = _parent_from_partno(p.get("part_no"), assemblies)
                if _dp:
                    _k_d = _spec_key_by_name.get(_dp, "")
                    _dp_pn = str((asm_specs.get(_k_d) or {}).get("part_no") or "").strip().upper()
                    _derived_key = _k_d or ""
                    # 前缀命中的部件同名多件时，用部件图号前缀再确认一次归属
                    if _dp_pn:
                        _pre = re.split(r"[-_\s]", str(p.get("part_no") or "").strip())[0].upper()
                        _hit = _spec_key_by_pn.get(_pre)
                        if _hit:
                            _derived_key = _hit
        if _derived_key:
            name = _derived_key
        else:
            # 归组口径：parent 为空才回退 source（老数据/VLM 直出口径），保证历史结果不变。
            name = canon(_p_par or "未分类")
        parts_by_asm.setdefault(name, []).append(p)
    children_of = {}
    top_asms = []
    for nm, sp in asm_specs.items():
        par = sp.get("parent") or ""
        if not par:
            # 子部件图号形如『A1-4』时，前缀『A1』命中父部件图号 → 自动套层级
            par = _parent_from_partno(sp.get("part_no"), assemblies)
            sp["parent"] = par
        par_c = canon(par) if par else ""
        if par_c and par_c in asm_specs and par_c != nm:
            children_of.setdefault(par_c, []).append(nm)
        else:
            top_asms.append(nm)
    all_asm_names = list(asm_specs.keys())
    _seen = set(all_asm_names)
    for nm in parts_by_asm:
        if nm != "未分类" and nm not in _seen:
            all_asm_names.append(nm)
            _seen.add(nm)
    # —— 自动清理「无图号的占位部件」：
    #   · 显式部件（在 assemblies 里）但图号为空 → 删除，其部件改挂产品（未分类）；
    #   · 隐式部件里，名为 manual 的占位（用户确认要清空）同样删除。
    #   其余隐式部件（如部件 parent 指向的真实组件 UPPER 1）一律保留，避免误删真实层级。
    _del = set()
    for nm, sp in asm_specs.items():
        if not (sp.get("part_no") or "").strip():
            _del.add(nm)
    if "manual" in all_asm_names and "manual" not in _del:
        _del.add("manual")
    for nm in _del:
        orph = parts_by_asm.pop(nm, [])
        if orph:
            parts_by_asm.setdefault("未分类", []).extend(orph)
        asm_specs.pop(nm, None)
        top_asms = [a for a in top_asms if a != nm]
        for k in list(children_of.keys()):
            children_of[k] = [c for c in children_of[k] if c != nm]
    all_asm_names = [n for n in all_asm_names if n not in _del]
    return asm_specs, parts_by_asm, children_of, top_asms, canon, all_asm_names


# ============ 业务规则（图号前缀推父子 · 兜底桶 · 裸材质 · 产品本体） ============
def _guess_parent(p, assemblies):
    """模型漏填 parent 时，靠「部件图号前缀」把部件挂回正确的部件。

    真实图纸的部件图号往往是「部件代号-序号」（A1-4 / L2-3 / B1-2），
    而总装图明细栏给出了 部件代号 → 部件名 的对应关系，
    所以即使模型没填 parent，也能用图号前缀反查出所属部件名。
    查不到返回 ""（保持「未分类」，由数据缺口暴露，不猜）。"""
    no = str(p.get("part_no") or "").strip()
    if not no or not assemblies:
        return ""
    pre = re.split(r"[-_\s]", no)[0].strip().upper()
    if not pre or pre == no.upper():
        return ""
    for a in assemblies:
        if str(a.get("part_no") or "").strip().upper() == pre:
            return (a.get("name") or "").strip() or pre
    return ""


def _parent_from_partno(part_no, assemblies):
    """按图号前缀把部件/子部件归到正确的部件下（图号推导层级）。

    图号形如『A1-4』『L2-3』时，前缀『A1』『L2』若命中某部件的图号(part_no)，
    则归属该部件（返回其 name）。递归：A1-4-2 → 先试 A1-4，再试 A1。
    无命中返回 ''（不猜，交由 parent/source 口径决定）。用于 group_parts_by_assembly /
    _compute_part_hierarchy 的图号优先归层（用户确认：图号优先，覆盖现有 parent）。"""
    no = str(part_no or "").strip()
    if not no or not assemblies:
        return ""
    pno2name = {}
    for a in assemblies:
        ap = str(a.get("part_no") or "").strip().upper()
        if ap:
            pno2name.setdefault(ap, a.get("name") or "")
    segs = re.split(r"[-_/\\s]", no)
    if len(segs) < 2:
        return ""
    for i in range(len(segs) - 1, 0, -1):
        cand = "-".join(segs[:i]).upper()
        if cand in pno2name and pno2name[cand]:
            return pno2name[cand]
    return ""


# 「未分类」是前端/建树用的兜底桶名，**不是真实部件**。
#   实测事故：外购件的 source 被写成 '未分类'，于是 ①/②b 把它当成真实父件 →
#   材料行挂进假节点「未分类」，部件既出现在该节点下又在根层平铺一次（重复两行）。
_DUMMY_OWNERS = {"", "未分类", "uncategorized", "其它", "其他"}


def _real_owner(p):
    """部件真正挂靠的部件名（「未分类」等兜底桶名一律视为无宿主）。"""
    for k in ("parent", "source"):
        v = str(p.get(k) or "").strip()
        if v and v not in _DUMMY_OWNERS:
            return v
    return ""


def _is_bare_material_owner(sp, owner):
    """这个「部件名」其实只是个裸材质名，不能拿来当部件（2026-10-10）。

    _owner_name 在材质串没有「成品/部件段」时会退到基材名（见其 docstring）：
      · 对板材是对的 ——「18mm刨花双面」是开料清单的**材料分组**名，用户确认过要按材料分组；
      · 对钢/塑裸材质就是错的 —— 会凭空造出一个叫「316L」/「Q235」的假部件节点，
        部件被挂到它底下，**落不到真实部件层**（用户 2026-10-10 实测：阳角夹具/阳角支撑板的
        parent 都变成了 '316L'）。
        这个假节点还会让外购材料行也跟着挂到材质名下，材料费结构全乱。

    判据（三条全中才算裸材质）：
      ① 没有 asm 段（材质串里没写成品/部件名）；
      ② base == raw（没被板材语义拆过 —— 拆过说明是「基材/封边/规格」链条）；
      ③ 不含厚度 mm（「18mm刨花双面」这类带厚度的是材料分组，要保留）。
    """
    owner = str(owner or "").strip()
    if not owner:
        return False
    if str(sp.get("asm") or "").strip():
        return False
    raw = str(sp.get("raw") or "").strip()
    base = str(sp.get("base") or "").strip()
    if not raw or base != raw:
        return False
    if re.search(r"\d+(?:\.\d+)?\s*mm", raw.lower()):
        return False
    return owner == base


def _drop_product_body(parts, product_name):
    """去掉「产品本体」那一行，避免界面上出现两个一模一样的名字。

    2026-10-09 实测：001 (1).dwg 解析出 46 行，其中有一行
    part_no='SBF-STR-1400QK' / name='双层金属床' / parent='' —— 它就是**总装件本体**。
    build_tree 拿它当产品根节点名，同时它又因为 parent 为空而作为「未分类部件」
    挂回产品根下面，于是界面上出现两个 SBF-STR-1400QK（根一个、明细行一个）。

    判定（宁可不删、不可错删）：
      · 先找出所有「顶层行」（parent 退到 source 后为空 或 '未分类'）
      · **只有顶层行恰好 1 条时才可能动刀** —— 产品本体是唯一的。
        若顶层有多条，说明它们多半是分页产物（如某三视图-P1…P60
        洗掉 -P 后缀后会全部等于产品名），此时一条都不删。
      · 且这唯一一条的 part_no 或 name 与产品名相同
    """
    def _norm(v):
        # 与 _cad_product_identity._clean_product_name 同一口径：只削分页后缀
        return re.sub(r"[-_]P\d+$", "", str(v or "").strip()).strip()

    pn = _norm(product_name)
    if not pn:
        return list(parts or [])

    def _is_top(p):
        par = str(p.get("parent") or p.get("source") or "").strip()
        return (not par) or (par == "未分类")

    tops = [p for p in (parts or []) if _is_top(p)]
    if len(tops) != 1:
        # 顶层不止一条 → 分不清哪个是本体（多半是分页命名），一律保留
        return list(parts or [])

    top = tops[0]
    if not (_norm(top.get("part_no")) == pn or _norm(top.get("name")) == pn):
        return list(parts or [])

    # ★ 2026-11-20（用户实报「餐边柜就是总装图，600×280×1450 没出来」）：
    #   三视图尺寸链已经把产品外廓写进这条产品行（spec_source=product_three_view）。
    #   这里若把行删掉，规格跟着一起丢 —— build_tree 的产品节点只从「根件行」
    #   搬 spec/part_no，行没了界面产品级规格就全空。
    #   带产品级证据的行**保留**：build_tree 的 _root_part 折叠会把它并入产品节点
    #   （不会出两个同名节点），规格/图号/制造类型一并搬上去。
    if (str(top.get("spec") or "").strip() or top.get("_is_product_row")
            or str(top.get("spec_source") or "").strip()):
        print(f"[cad] 「{pn}」产品行带规格/产品证据（{top.get('spec') or top.get('spec_source')}）"
              f"→ 保留该行，由建树折进产品节点，避免产品尺寸被一并删掉")
        return list(parts or [])

    print(f"[cad] 「{pn}」是总装件本体（已作为产品根节点）→ "
          f"明细里剔除该行，避免与产品名撞车")
    return [p for p in (parts or []) if p is not top]


# ============ 核心计算（层级计算 · 点分路径 · 组件层重建） ============
def _compute_part_hierarchy(parts, assemblies=None, config=None):
    """计算每张部件在分层BOM 中的层级信息，供 cad_parse_parts 落真列（level / parent / node_type）。

    返回 {part_index: {"level": "2", "parent": "UPPER1", "node_type": "P"}}。
    与 _bom_edit_df / build_tree 共用 group_parts_by_assembly，保证口径完全一致：
      · level  = 父部件深度 + 1（产品=0；顶层部件=1；子部件=2…）
      · parent = 子件所属部件的**图号(part_no)**（2026-10-11 修正：旧版写规范名 →
        前端 buildBomTree 按 node_key(=图号) 建树，中文名 parent 对不上 →
        工序件/部件整批浮到根层、树塌平；用户 2026-10-10 口径：parent 一律用图号，不用中文名）
      · node_type = 子件固定 "P"（部件/产品行若将来入表可拓为 A / ROOT）"""
    out = {}
    if not parts:
        return out
    try:
        (asm_specs, _pba, _co, _ta, canon, all_asm_names) = group_parts_by_assembly(
            parts, assemblies, config=config)
    except Exception:
        return out
    # ★ 名称→图号 反查：parent 列写「父节点图号」而非中文名。group_parts_by_assembly 的
    #   canon() 返回的是部件规范名，这里反查回 part_no，保证与前端 node_key(=图号) 建树一致。
    _name2pno = {}
    for a in (assemblies or []):
        nm = (a.get("name") or "").strip()
        pn = (a.get("part_no") or "").strip()
        if nm and pn:
            _name2pno.setdefault(nm, pn)
    # ★ 2026-11-28（用户实报「所属上级一直错 / 相同位置新增的部件保存后挂不到」）：
    #   人工新增行的 parent 是用户在界面上明确选的宿主（parent_key 是宿主行键），
    #   不是模型猜的层级。旧代码把所有 _manual_added 行一律写成 parent=""，
    #   落库后父列被抹空，刷新时只能平铺回产品层 —— 这就是「怎么加都挂不上」的根因。
    #   这里按 parent_key 精确定位宿主；找不到再用 parent 名称兜底，仍找不到才留空。
    _host_by_key = {}
    for _p in list(parts or []) + list(assemblies or []):
        for _k in (str(_p.get("node_key") or "").strip(),
                   str(_p.get("part_no") or "").strip(),
                   str(_p.get("name") or "").strip()):
            if _k:
                _host_by_key.setdefault(_k, _p)
    _dep = {}

    def _depth(name, seen=None):
        if name in _dep:
            return _dep[name]
        seen = seen or set()
        if name in seen:
            return 1
        seen.add(name)
        sp = asm_specs.get(name)
        if not sp:
            d = 1
        else:
            par = sp.get("parent", "")
            par_c = canon(par) if par else ""
            d = (_depth(par_c, seen) + 1) if (par_c and par_c in asm_specs and par_c != name) else 1
        _dep[name] = d
        return d

    for nm in all_asm_names:
        _depth(nm)
    for i, p in enumerate(parts):
        # 图号推导层级（图号优先，覆盖现有 parent）：与 group_parts_by_assembly 归组口径一致。
        # 模型 BOM 的 parent 由明细表归属算出，锁死不参与前缀推导（见上方注释）。
        derived = ("" if p.get("_parent_locked")
                   else _parent_from_partno(p.get("part_no"), assemblies))
        if derived:
            par = canon(derived)
        elif p.get("_manual_added"):
            # ★ 2026-11-28（用户实报「所属上级都会挂不到」）：
            #   人工新增行必须尊重界面选定的宿主（parent_key 优先，parent 名称兜底）。
            #   只有宿主是产品/未分类/确实为空时，才按产品一级子件落库。
            _host = None
            _pk = str(p.get("parent_key") or "").strip()
            if _pk:
                _host = _host_by_key.get(_pk)
            if _host is None:
                # 材料行的真实宿主是 _host_key（旧保存丢了 parent_key 时仍能按行键找）
                _hk = str(p.get("_host_key") or "").strip()
                if _hk:
                    _host = _host_by_key.get(_hk)
            _par = str(p.get("parent") or p.get("_parent_name")
                       or p.get("_mat_of") or "").strip()
            if _host is not None and str(_host.get("kind") or "") not in ("product", "mat"):
                _par = str(_host.get("name") or _par).strip()
            elif _host is not None and str(_host.get("kind") or "") == "product":
                _par = ""
            if not _par:
                out[i] = {"level": "1", "parent": "", "node_type": "P"}
                continue
            if _par == "未分类":
                out[i] = {"level": "1", "parent": "", "node_type": "P"}
                continue
            _host_level = None
            if _host is not None:
                try:
                    _host_level = int(float(_host.get("level")))
                except (TypeError, ValueError):
                    _host_level = None
            out[i] = {"level": str((_host_level + 1) if _host_level is not None
                                   else 2),
                      "parent": _par, "node_type": "P"}
            continue
        else:
            # parent 为空才回退 source（老数据 / VLM 直出）。与 build_tree 保持一致，
            # 否则界面改完层级一保存就被 source 覆盖回去（历史 bug）。
            par = canon(p.get("parent") or p.get("source") or "未分类")
        if par == "未分类":
            out[i] = {"level": "1", "parent": "", "node_type": "P"}
        else:
            # parent 写父节点图号（优先），中文名仅作兜底；前端按图号建树即能正确嵌套
            _pp = _name2pno.get(par, par)
            out[i] = {"level": str(_dep.get(par, 1) + 1), "parent": _pp, "node_type": "P"}
    return out


def _enrich_parts_with_hierarchy(parts, assemblies=None, config=None):
    """给部件列表补上 level / parent / node_type（仅新增键，不改动原有字段）。返回新列表。"""
    hier = _compute_part_hierarchy(parts or [], assemblies, config=config)
    out = []
    for i, p in enumerate(parts or []):
        np_ = dict(p)
        if i in hier:
            np_.update(hier[i])
        out.append(np_)
    return out


def _assign_level_path(node, path):
    """给树的每个节点打上点分层级号（唯一事实来源，web 与 Excel 共用同一套）。

    规则（用户 2026-10-12 口径）：项目→'1'，产品(第 i 个子节点)→'1.i'，
    部件在其父路径后继续追加段。例：项目1 / 产品1.1 / 部件1.1.1 /
    子部件1.1.1.1 / 子件1.1.1.1.1。build_tree 建完树后调一次即可，
    flatten(Excel) 与 web buildBomTreeFromBackend 都直接读 node["level_path"]，
    杜绝「web 与 Excel 层级不一样」的老问题。"""
    node["level_path"] = path
    kids = node.get("children") or []
    for i, c in enumerate(kids):
        _assign_level_path(c, f"{path}.{i+1}" if path else str(i + 1))


# —— 图号前缀推导层级（用户口径：A1-4 / A1-5 自动嵌套到 A1 装配体下）——
# 命中形如「XXX-2」「XXX-3」的图号：以 '-' 前为父件图号，去已有部件里找同名宿主。
# ★ 2026-10-20 去重：本文件与 backend/bom_tree.py 曾各存一份 _PARTNO_CHILD_RE
#   （正则逐字相同）但全库零调用（_cad_partno_parent_candidates 用的是内联
#   re.match，不引用该常量）——死代码已两处一并删除，engine_bom 的按名
#   re-export 入口同步移除。


def _cad_partno_parent_candidates(no):
    """件号 → 可能的父件代号（长的排前面，越具体越优先）。

    只产出**字符串候选**，能不能成立由调用方查宿主索引决定 —— 父件必须真实存在，
    绝不硬造节点（硬造就会出现「Q235」那种假部件）。

    英文装配图不吃「-」这套，实测 001(1).dwg 有四种写法，全部要覆盖：
      A1-4      → A1          连字符（中文图主流：FBSA2A24001-1-1-1）
      A1_4      → A1          下划线
      LEG 1     → LEG         空格（英文图主流：LEG 1 / LINK 1 / Bridge 1）
      SC 3:1    → SC 3 → SC   比例写法
      LINK1     → LINK        无分隔（⚠ 只在 LINK 真实存在时才成立，否则不成立）
    """
    s = str(no or "").strip()
    if not s:
        return []
    out = []
    m = re.match(r"^(?P<p>.+?)[-_](?P<i>\d+)$", s)          # ① 连字符 / 下划线
    if m and m.group("p").strip():
        out.append(m.group("p").strip())
    if " " in s:                                            # ② 空格：'SC 3:1' → 'SC 3' → 'SC'
        head = s.rsplit(" ", 1)[0].strip()
        if head:
            out.append(head)
            if " " in head:
                out.append(head.rsplit(" ", 1)[0].strip())
    m2 = re.match(r"^(?P<a>[A-Za-z]{2,}?)(?P<i>\d+)$", s)   # ③ 字母紧邻数字：LINK1 → LINK
    if m2:
        out.append(m2.group("a"))
    if ":" in s:                                            # ④ 比例写法
        out.append(s.split(":")[0].strip())
    seen, res = set(), []
    for c in out:
        if c and c != s and c not in seen:
            seen.add(c)
            res.append(c)
    return sorted(res, key=len, reverse=True)               # 最长优先


def _cad_rebuild_assembly_nodes(parts, log=None):
    """② 中间组件层确定性重建：组件行被解析漏抓时，靠「≥2 个件号共享同一前缀代号」重建。

    不依赖 AI、不凭空猜测 —— 代号本身由子件图号证明存在（LEG 下有 LEG 1 / LEG 2 ⇒ LEG 是组件）。
    仅当该代号被 ≥2 个子件引用、且自身**没被提取成行**（真漏了）时才建，绝不硬造假节点。

    典型场景（001(1).dwg 实测）：LEG / LINK / Bridge 三个组件行没被提取，所有子件平铺在
    UPPER 1 下。本函数把 LEG 1+LEG 2 → 新建 LEG 节点（父=UPPER 1），其余同理，层级补满。

    建出的节点挂回 parts（assemblies 会在 _attach_materials_to_parts ④ 由 parent 重新产出），
    不修改已有行，幂等。
    """
    from collections import defaultdict
    # ★ 2026-11-03：只拿**确定性来源**的行证明组件存在。AI 视觉/几何候选的行是模型
    #   自由编的型号串（A12 实测 ST152 / ST120-751mm / PR121 / PR122 是灯槽型材型号），
    #   按「字母前缀+数字」反推会凭空造出 ST / PR 两个假组件层（states 0 部件却多两行）。
    _NON_DET_SRC = {"ai", "geo", "detail", "paper", "hardware_rule", "geo_candidate"}
    refs = defaultdict(list)
    for p in parts:
        no = str(p.get("part_no") or "").strip()
        if not no or p.get("_rebuilt"):
            continue
        if str(p.get("_src") or "").strip().lower() in _NON_DET_SRC:
            continue
        # 「编码」列是图面批注编号（MB-01..07 是平铺明细行），不按前缀造组件层
        if p.get("code_is_annotation"):
            continue
        for c in _cad_partno_parent_candidates(no):
            refs[c].append(p)
    existing = set()
    for p in parts:
        for k in (str(p.get("part_no") or ""), str(p.get("name") or "")):
            if k:
                existing.add(k.strip())
    # 代号 → 对应行的「名字」：这份数据里件号与名字常错位（part_no=A1 但 name=UPPER 1），
    # 层级靠 name 关联，所以子件必须挂到「代号对应行的名字」而不是 part_no。
    code_to_name = {}
    for p in parts:
        pn = str(p.get("part_no") or "").strip()
        if pn:
            code_to_name.setdefault(pn, str(p.get("name") or pn))
    added = []
    for c, kids in refs.items():
        pars = [str(k.get("parent") or "").strip() for k in kids]
        common = max(set(pars), key=pars.count) if pars else ""
        target = code_to_name.get(c, c)        # 已存在行 → 行名；新建 → 代号本身
        if c not in existing:                  # 该代号没被提取成行 → 仅当 ≥2 子件才新建（证明确是组件）
            if len(kids) < 2:
                continue
            node = {"part_no": c, "name": target, "parent": common, "source": common or "（重建）",
                    "make_type": "自制", "category": "", "material": "", "spec": "",
                    "qty": 1, "unit": "件", "processes": [], "procs": [], "features": [],
                    "_rebuilt": True}
            added.append(node)
            existing.add(c)
        # 归位：把「当前挂在共同父、且件号以 c 为前缀」的子件改挂 target。
        #   已存在行不限子件数（B1 下 1 颗 B1-2 也要归位）；新建节点也归位到自身。
        for p in parts:
            if p.get("_rebuilt"):
                continue
            if str(p.get("_src") or "").strip().lower() in _NON_DET_SRC:
                continue        # AI/几何行不参与前缀归位（同上：型号不是层级）
            if p.get("code_is_annotation"):
                continue        # 图面批注编号不是装配前缀，不参与归位
            if (str(p.get("parent") or "") == common
                    and c in _cad_partno_parent_candidates(str(p.get("part_no") or ""))):
                p["parent"] = target
                p["source"] = target
    kept = []
    for node in added:
        # 建出的组件必须真的有子件挂上来；本次明细栏 MB-xx 的 parent 被填成了材质名
        # （刨花板/密度板），前缀归位没有命中 → 留下一个零子件的幽灵组件层。
        if not any(str(p.get("parent") or "").strip() == str(node.get("name") or "").strip()
                   for p in parts if not p.get("_rebuilt")):
            log and log.append("[层级] 重建组件 %s 没有任何子件归位 → 丢弃（不造空壳层）"
                               % node.get("part_no"))
            continue
        parts.append(node)
        kept.append(node)
    if kept:
        log and log.append("[层级] 确定性重建 %d 个缺失组件层：%s（不依赖 AI，由子件图号前缀证明存在）"
                          % (len(kept), "、".join("%s(%d子件)" % (n["part_no"],
                              len(refs.get(n["part_no"], []))) for n in kept[:8])))


def _cad_infer_hierarchy(parts, assemblies=None, product_no="", product_name="", log=None):
    """按图号前缀自动推导父子层级。

    只在**部件自己没写 parent**时才推（模型/属性块给过父件的以它们为准 —— 那是拆单层级，
    比图号猜的可靠）。找不到宿主就不动，绝不硬造父件（避免又出现「316L」那种假节点）。
    """
    log = log if log is not None else []
    # 候选宿主：已有子件（用其 part_no 或 name）+ 已有部件 + 产品本身
    host_by_key = {}
    for p in parts or []:
        for k in (str(p.get("part_no") or "").strip(), str(p.get("name") or "").strip()):
            if k:
                host_by_key.setdefault(k, str(p.get("name") or "").strip())
    for a in assemblies or []:
        for k in (str(a.get("part_no") or "").strip(), str(a.get("name") or "").strip()):
            if k:
                host_by_key.setdefault(k, str(a.get("name") or "").strip())
    if product_no:
        host_by_key.setdefault(str(product_no).strip(),
                               str(product_name or product_no).strip())
    n, hit = 0, []
    for p in parts or []:
        # ★ 必须用 _real_owner：「未分类」是兜底桶名不是父件。
        #   实测 001(1).dwg 解析出的行 source 全是 '未分类'，旧写法 `parent or source`
        #   直接判成「已有父件」→ 整段层级推断被跳过 → 45 行全平铺到假部件下。
        if _real_owner(p):
            continue        # 已有真父件，不动
        no = str(p.get("part_no") or "").strip()
        if not no:
            continue
        me = str(p.get("name") or "").strip()
        # ★ 2026-11-20（产品行 600×280×1450 取不出来 → 界面把它挂到「下柜」下面的根因）：
        #   产品本体行自己**就是根**，绝不能按图号前缀再认父。
        #   实测 test.dwg：产品行 part_no='K03QQ3818下 K03QQ3819上' 含子部件图号前缀
        #   「K03QQ3818下」→ 前缀命中 host=下柜 → 产品行 parent=下柜，界面变成
        #   总装图 → 下柜 → 餐边柜（产品名跑到第二层），且下游只把「顶层行」当产品，
        #   三视图算出的 600×280×1450 因此落不到行上。
        _pn_no = str(product_no or "").strip()
        _pn_nm = str(product_name or "").strip()
        if (_pn_no and no == _pn_no) or (_pn_nm and me == _pn_nm):
            continue
        host = ""
        for cand in _cad_partno_parent_candidates(no):
            h = host_by_key.get(cand)
            if not h or h == me:        # 宿主不能是自己（A1-2 的宿主是 A1，不是 A1-2）
                continue
            # 产品本身就是根：挂产品下直接留空 parent（build_tree 会把它们挂在根节点下）
            if product_name and h == str(product_name).strip():
                continue
            host = h
            break                        # 候选已按长度降序 → 取最长命中
        if not host:
            continue
        p["parent"] = host
        p["source"] = host
        n += 1
        if len(hit) < 8:
            hit.append("%s → %s" % (no, host))
    if n:
        log.append(f"[层级] 按图号前缀推导父件 {n} 行：{'、'.join(hit)}"
                   f"（未改动已有父件，未硬造节点）")
    # ② 组件行漏抓 → 确定性重建中间层（仅当组件代号被 ≥2 子件引用且自身缺失时）
    _cad_rebuild_assembly_nodes(parts, log)
    # ★ 2026-10-30 幽灵 parent 清洗：AI 推理时可能把同名字段（见光板/立板见光/踢脚立板）
    #   当成 parent，但并没有真实的部件节点叫这个名字 —— 部件挂自己、层级树断裂。
    #   判据：parent 值不是任何真实部件（assemblies）的 name，也不是任何其他部件的 parent
    #   引用目标（说明是孤魂） → 清空 parent 让部件挂顶层产品。
    _clean_ghost_parents(parts, assemblies, log)
    # ★ 2026-11-20（用户实报「层级标注错误，应该 1.1、1.2…都在下柜下面」）：
    #   块引用统计出来的整柜通用件没有归属证据，识别层只能挂产品级 → 界面与「下柜」平级。
    _sink_orphan_block_stats_to_main_asm(parts, assemblies, product_name, log)
    return parts


def _sink_orphan_block_stats_to_main_asm(parts, assemblies=None, product_name="", log=None):
    """把「块引用统计」的孤立件下沉到本产品的**主装配组**（第一个出现的柜体）。

    ★ 2026-11-20（用户实报，截图红字 1.1/1.2）：
      实测 test.dwg：单尖尾双头牙5-16X51MM(322) / 1-4X12mm内外牙(321) / 08x30木栓(4) /
      圆木棒堵孔件 —— 四行的证据都是 `block_name:…, count:N`（图面块引用计数），
      `provenance.frame_idx=null`，**图面没有任何"属于下柜还是上柜"的归属证据**，
      于是识别层按"无父"挂在产品级 → 前端按出现顺序编号成 1/2/3/4，与「下柜」「上柜」平级。
      口径：这类无归属证据的整柜通用件（牙/栓/堵孔件这种）下沉到主柜体（第一个装配组），
      编号自然变成 1.1/1.2…；不拆成多份、不按五金类别再猜柜、不编新节点。

    严守三条边界：
      · 只动**块引用统计**行（spec_note/remark 里带 block_name / 块引用）—— 普通解析行不动，
        否则「门套横板」这类独立部件也会被误下沉；
      · 只动 part 行，材料行必须跟着宿主（挂错宿主是另一件事，不能靠下沉掩盖）；
      · 自己就是装配组 / 有子件的行不动（它们是结构节点）。
    """
    log = log if log is not None else []
    pn = str(product_name or "").strip()
    if not pn:                            # 建树入口可能不给产品名 → 回退到本产品的装配根行
        for _p0 in (parts or []):
            if (str(_p0.get("kind") or "").lower() in ("asm", "product")
                    or str(_p0.get("node_type") or "").upper() == "A"):
                pn = str(_p0.get("name") or "").strip()
                if pn:
                    break
    pnames = set()
    for p in (parts or []):
        nm = str(p.get("name") or "").strip()
        if nm:
            pnames.add(nm)
    asm_names = set()
    for a in (assemblies or []):
        nm = str(a.get("name") or "").strip()
        if nm:
            asm_names.add(nm)

    # ① 装配组 = parent 值（非空、≠产品名、且不是某个部件的 name）→ 按出现顺序登记
    order, counts = [], {}
    for p in (parts or []):
        par = str(p.get("parent") or "").strip()
        if not par or (pn and par == pn) or par in pnames:
            continue
        if par not in counts:
            counts[par] = 0
            order.append(par)
        counts[par] += 1
    if not order:
        return 0
    main = order[0]                      # 图纸里第一个柜体（下柜在前）

    def _is_block_stat(p):
        _ex = p.get("extra_json") if isinstance(p.get("extra_json"), dict) else {}
        _t = " ".join([str(p.get("spec_note") or _ex.get("spec_note") or ""),
                       str(p.get("remark") or _ex.get("remark") or "")])
        if "block_name" in _t or "块引用" in _t:
            return True
        _raw = ((_ex.get("cad_bom") or {}).get("raw") or {})
        return "block_name" in str((_raw or {}).get("evidence") or "")

    moved = []
    for p in (parts or []):
        nm = str(p.get("name") or "").strip()
        par = str(p.get("parent") or "").strip()
        if not nm or (pn and nm == pn):
            continue
        if p.get("kind") == "mat" or str(p.get("category") or "") == "材料":
            continue
        if par and not (pn and par == pn):
            continue                      # 已有明确父件 → 不动
        if nm in counts or nm in asm_names:  # 自己就是装配组 → 不动
            continue
        if any(str(x.get("parent") or "").strip() == nm for x in (parts or [])):
            continue                      # 有子件 → 结构节点
        if not _is_block_stat(p):
            continue
        p["parent"] = main
        p["source"] = main
        p["_reparent_reason"] = "块引用统计的整柜通用件（无图面归属证据）→ 下沉主装配组 %s" % main
        moved.append(nm[:16])
    if moved:
        log.append("[层级] 块引用孤立件 %d 行 → 下沉到主装配组「%s」：%s"
                   % (len(moved), main, "、".join(moved[:8])))
    return len(moved)


def _clean_ghost_parents(parts, assemblies, log=None):
    """AI 推 parent 时常见的三类幽灵：
    1) 自己挂自己：parent == name
    2) parent 指向子件名而非部件名：parent 值同时是某个子件的 name（子件不能是父）
       （见光板/立板见光/踢脚立板 —— 这些都是子件名，不是部件名，但 AI 把它们当 parent）
    3) parent 完全没人引用（孤魂，且不是 assembly）
    清洗后部件挂顶层产品（build_tree 再按 product_prefix 分组）。"""
    log = log if log is not None else []
    assembly_names = set()
    for a in assemblies or []:
        nm = str(a.get("name") or "").strip()
        if nm:
            assembly_names.add(nm)
    # ★ 2026-11-28：人工新增行是用户明确指定的层级，不参与「AI 幽灵父」清洗。
    #   旧逻辑会把「新增部件32」当成部件名/孤魂，把它的材料行 parent 清空，
    #   保存后材料只能挂回产品根 —— 用户看到的就是「加在同一个位置，又不见了」。
    manual_hosts = {str(a.get("name") or "").strip()
                    for a in (assemblies or [])
                    if a.get("_manual_added") and str(a.get("name") or "").strip()}
    # 子件名集合：任何 parent 同时也是子件名 → 幽灵（子件不能当其他子件的父）
    part_names = set()
    for p in parts or []:
        nm = str(p.get("name") or "").strip()
        if nm:
            part_names.add(nm)
    # ★ 2026-11-10：AI 三级层级契约的父名索引。
    #   bom_schema.md 规定 level=1 的 parent 填产品名、level=2 的 parent 填部件名，
    #   而这些「产品/部件行」本身也在 components 数组里 → 旧判据
    #   「parent 值同时是某个部件的 name 且不是 assembly → 幽灵」会把它们全清空
    #   （275G11C18 实测 5 行 parent 全被清，部件归零）。
    #   显式层级是比名字更强的证据：parent 指向的行 level 更小 → 它是真的上级，保留。
    def _lvl(v):
        try:
            _i = int(v)
        except (TypeError, ValueError):
            return None
        return _i if 0 <= _i <= 2 else None

    level_by_name = {}
    for p in parts or []:
        nm = str(p.get("name") or "").strip()
        _lv = _lvl(p.get("level"))
        if nm and _lv is not None:
            level_by_name.setdefault(nm, _lv)
    # parent 引用计数
    parent_refs = {}
    for p in parts or []:
        pa = str(p.get("parent") or "").strip()
        if pa:
            parent_refs[pa] = parent_refs.get(pa, 0) + 1
    n_clean, hits = 0, []
    for p in parts or []:
        pa = str(p.get("parent") or "").strip()
        if not pa:
            continue
        if p.get("_manual_added") or pa in manual_hosts:
            continue                      # 人工新增层级是用户意图，不清洗
        me = str(p.get("name") or "").strip()
        _lv_me, _lv_pa = _lvl(p.get("level")), level_by_name.get(pa)
        if _lv_pa is not None and _lv_me is not None and _lv_pa < _lv_me:
            continue                      # 模型显式声明的上级构件，不是幽灵
        ghost = False
        reason = ""
        if pa == me:
            ghost = True; reason = "自己挂自己"
        elif pa in part_names and pa not in assembly_names:
            # parent 同时是某个子件的 name 且不是 assembly → 子件不能当父部件
            ghost = True; reason = f"parent=子件名「{pa}」（不是部件）"
        elif pa not in assembly_names and parent_refs.get(pa, 0) < 2:
            # parent 完全没人引用（孤魂）且不是 assembly
            ghost = True; reason = f"parent=孤魂「{pa}」（仅 {parent_refs.get(pa, 0)} 引用）"
        if ghost:
            p["parent"] = ""
            if "source" in p:
                p["source"] = ""
            n_clean += 1
            if len(hits) < 8:
                hits.append(f"{me} ← {pa}({reason})")
    if n_clean:
        log.append(f"[层级] 幽灵 parent 清洗 {n_clean} 行：{'、'.join(hits)}"
                   f"（部件挂顶层产品，build_tree 再分组）")
