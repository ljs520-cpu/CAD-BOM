# -*- coding: utf-8 -*-
"""part_schema —— BOM 部件行（parts 行）数据契约（P0 地基）。

背景
----
parts 是贯穿「融合 → 对齐 → 派生 → 建树 → 用量 → 缺口」的同一份 dict 列表。
此前字段靠口头约定传递，公开业务键与编排临时键（下划线前缀）混在同一字典，
下游硬取键，缺字段到建树/落库处才抛 500。本模块把「一行 parts 长什么样、
哪些是对外公开键、哪些是内部临时键、如何归一与校验」收口到一处。

口径原则
--------
① **只归一，不删键**：``normalize_part`` 复制输入并做类型/空值归一，保留既有未知键，
   避免一次性硬切导致存量流程断裂；未知键在告警清单里标出，后续逐步登记。
② **内部键不越边界，但落库不剥离**：``is_internal_key`` 只回答「这个键是否属于
   编排阶段产物」，``public_part`` 仅用于**对人展示**（导出 / 日志 / 调试视图）。
   **落库 / 序列化 / 跨进程缓存一律保留全量键**——实测依据：取库内 7 份含
   ``_buy_placeholder`` / ``_parent_locked`` 的真实图纸，剥离这 3 个"纯编排态键"后
   ``build_tree`` 有 6 份输出不一致（占位行被当成真实子件 → 外购成品被误判自制并
   展开计价，见 ``backend/bom_tree.py:409``）。除非先给占位行 / 父级锁定找到
   替代持久信号，否则剥离一律视为回归。
③ **容错不抛 500**：缺必填/非法枚举只进告警列表，不中断链路；真正不可信的判定
   仍由既有缺口检测负责。
④ 数值归一复用 :mod:`common.num_parse`，不重复造数值解析。

字段来源：以 ``backend/dal/biz_parse_persist.py`` 落库回读段实际读出的列为准；
内存中可见但未落成真列的规格/几何键列入 ``EXTENDED_FIELDS``。
"""
from __future__ import annotations

from common.num_parse import to_float, to_number

# ---------------------------------------------------------------- 字段分组

#: 落库 / 跨边界对外公开字段（与 persist 回读列一一对应）
PUBLIC_FIELDS = (
    # 标识 / 层级
    "part_no", "name", "parent", "level", "node_type",
    "part_type", "product_prefix",
    # 备注右侧独立料别列（S料/R料），落 cad_parse_parts.material_tag；空=无标签
    "material_tag",
    # ★ 2026-11-14 来源图号：落真列（cad_parse_parts.drawing_no），只存图纸真图号，
    #   缺失为空串 + extra_json 标 _drawing_no_src，不再只活在内存里。
    "drawing_no",
    # 规格 / 材质
    "spec", "material",
    # 数量 / 用量 / 单位
    "qty", "usage", "usage_unit", "purchase_unit",
    # 分类 / 溯源
    "category", "make_type", "source",
    # 工序
    "processes", "proc_code",
    # ERP 映射
    "erp_material_code", "erp_match_status", "erp_type",
    "sort_code", "fid",
    # 净尺寸（可空，缺键下游现算）
    "net_l", "net_w", "net_h", "net_src",
    # 落库 JSON 扩展列（表面处理等派生判定要用，派生段会就地回填）
    "extra_json",
)

#: 内存中携带、未落成真列的扩展字段（进 extra_json / 下游几何计算）
EXTENDED_FIELDS = (
    # CAD 质量检查/人工复核；原文与问题明细在 extra_json.cad_bom 持久化。
    "need_review", "review_reasons", "remark", "unit", "view",
    # 2026-11-23：表头 BOM 的「编码」列若为图面批注、不是图号/装配前缀，
    #   解析层置 True；建树读它避免把批注当父件编号（backend/cad_text.py 写入）。
    "code_is_annotation",
    "shape", "thickness_mm", "raw", "profile",
    "outline_mm", "holes",
    # 漆面判定读的原始描叙（extra_json 之外的平铺别名）
    "texture", "thickness",
    # 2026-11-16：材质列被清空/改写前的图面原文（只读证据位，不再参与裁决）
    #   写入点 biz_analysis_materials.py:~682（清空 material 前留档）
    "material_raw",
    # 2026-11-17：材料行「按材质汇总」时合并了几个同名板件行（只做备注/审计，不落库列）
    #   写入点 biz_analysis_materials.py 派生末尾的合并段
    "_merged_hosts",
    # 2026-11-17：材料行的宿主来源标记（board_label=图面标注直读，件数全图聚合，权威）
    "_from_board_label",
    # 2026-11-20（P0/P3）：BOM 统一契约字段 —— 配置身份、版本、来源、PMI 引用、
    # 证据链、配置选项集。由 common.bom_contract / common.bom_config 写入，
    # 落 extra_json 跨进程保留；不参与计价。
    "config_id", "config_label", "option_set", "variant_attrs",
    "config_conflict", "revision", "bom_source", "bom_level",
    "pmi_ref", "provenance",
)

#: 数值型字段：归一为 float；取不到保留 None（不静默顶 0）
NUMERIC_FIELDS = ("qty", "usage", "net_l", "net_w", "net_h", "thickness_mm")

#: 字符串型字段：去首尾空白；空串统一为 ""
STRING_FIELDS = (
    "part_no", "name", "parent", "level", "node_type", "part_type",
    "material_tag",
    "product_prefix", "spec", "material", "usage_unit", "purchase_unit",
    "category", "make_type", "source", "proc_code", "erp_material_code",
    "erp_match_status", "erp_type", "sort_code", "fid", "net_src", "shape",
    "drawing_no", "raw",
)

#: 方案 1.4 草案字段 → 本仓真实字段的别名（对外按草案命名，内部按真列读写）。
#: ``unit`` 在草案里是「用量单位」，本仓真列是 ``usage_unit``；不新建列、不改落库。
ALIAS_FIELDS = {"unit": "usage_unit"}

#: 方案 P3 判定输入、P0 仅占位（不参与任何裁决）：缺省 None，避免伪造置信度。
PLACEHOLDER_FIELDS = ("confidence",)

#: 语义上属于"本次编排产物"的键：只在本轮「融合 → 建树」链路里用。
#! **但落库不得剥离** —— 实测 7 份含这些键的真实图纸，剥离后 6 份 build_tree 结果改变
#: （``_buy_placeholder`` 是 bom_tree:409 判定「外购成品 vs 自制产品」的唯一信号）。
#: 仅当目标是"给人看的视图 / 日志裁剪"时才用 ``public_part``。
#: 读写点：
#:   - ``_parent_locked``：build_tree 锁死 parent（biz_bom_tree_build:277/523 读，
#:     biz_cad_recognize:4651 置位，pipeline:620 清空）；
#:   - ``_buy_placeholder``：bom_tree:409 过滤外购占位行（pipeline:696 置位）；
#:   - ``_rebuilt``：建树新建组件层标记（tree_build:633/668 读，:662 置位）。
PURE_INTERNAL_KEYS = frozenset({"_parent_locked", "_buy_placeholder", "_rebuilt"})

#: 持久化 / 跨边界保留键：虽以下划线或非公开列命名，但经 extra_json 落库、回读重建
#: 父子挂接 / 派生材料 / 来源判定时仍要用到，``public_part`` 不得剥离。
#:   - ``node_key`` / ``parent_key``：工序挂接与父子关联键（bom_process 读取）；
#:   - ``material_key``：用量反查父阶单位（biz_usage_calc）；
#:   - ``_mat_lib_key``：解析层声明的材质计价键，落库往返后重建派生材料行要用；
#:   - ``_spec_src``：规格来源标注（测试与回读断言读取）；
#:   - ``_src``：机器可读来源分类（ai/geo/detail…），建树确定性判定读取。
PERSISTED_MARKER_KEYS = frozenset({
    "node_key", "parent_key", "material_key",
    "_mat_lib_key", "_spec_src", "_src",
})

#: 已登记的内部键全集（2026-11-13 两轮盘点：① AST 扫描主编排 / 建树 / 派生 /
#: 用量 / 落库五段代码的**消费点**；② 只读扫描库内 cad_parse_result.parts_json
#: 全部 25 份样本共 752 行，反推**生产侧**写入的键）。登记 ≠ 剥离：除
#: :data:`PURE_INTERNAL_KEYS` 外，这些键仍参与链路计算（父子派发、几何参与判定、
#: 模板归属、规则裁决、工艺标记等），一律保留，只做「谁在用」可审计化。
REGISTERED_INTERNAL_KEYS = frozenset({
    # 编排态（可剥离，见 PURE_INTERNAL_KEYS）
    "_parent_locked", "_buy_placeholder", "_rebuilt",
    # 派生 / 几何 / 规则裁决参与键（必须保留）
    "_from_template", "_geom_parent", "_geom_participate", "_host_key",
    "_is_asm_row", "_mat_disp", "_mat_gap", "_mat_lib_key", "_mat_of",
    "_root", "_rule_a_same_unit", "_rule_material", "_selfmat",
    # ★ 2026-11-28：界面「+ 新增材料 / + 新增部件」建的行标记。
    #   biz_selfmat_clean._is_auto_row 据此不再把人工新增的材料行当自动派生行剥离。
    "_manual_added",
    # ★ 2026-11-28：人工改过分类（ERP 分类编号 sort_code）的强制标记 ——
    #   落库前按行身份沿用旧分类时，只有带这个键才允许用本次值改写。
    "_sort_force",
    "_selfmat_decomposed", "_split_from", "_src", "_tpl_match", "_tpl_parent",
    "_under_product", "_spec_src",
    # —— 以下由「落库盘点」补入（每份 parts_json 都出现，来自识别/建树/ERP 段）——
    # 行级身份与分类标记
    "_key", "_seq", "_tier", "_is_process", "_is_standard", "_borrowed",
    "_has_drawing", "_comp_segs_built",
    # 物料与占位判定
    "_mat_placeholder", "_declared_material",
    # 规则 / 证据链（可回溯「为什么这么判」）
    "_rule_id", "_hardware_rule", "_buy_reason", "_spec_evidence",
    "_profile_src", "_inferred", "_manually_hosted",
    # 产品上下文（派生材料 / 产品归属用，落库往返后仍需）
    "_product_name", "_product_no",
    # —— 2026-11-20 补登（产品总装行 / 柜体结构行标记）——
    # _is_product_row / _product_self_row：产品总装行不派生材料（biz_cad_recognize
    #   与 biz_analysis_materials 共同读取）；_is_product_body / _synthetic_body：
    #   三视图产品尺寸落到柜体装配行 / 由部件 parent 补的虚拟柜体行（金额 0）。
    "_is_product_row", "_product_self_row", "_is_product_body", "_synthetic_body",
    # ★ 2026-11-24：产品改名/工序归一/柜体折叠的可回溯证据位
    #   _name_before：产品行由图号改中文名前的原名；
    #   _procs_before：产品行补「包装」前的原工序（板件工序被剔除时留证）；
    #   _product_body_folded：隐式柜体折叠后，原挂柜体的板件改挂产品的标记。
    "_name_before", "_procs_before", "_product_body_folded",
    # _frame_placeholder：VLM/图框判定补的产品占位行标记（assemblies 侧），
    # 材料派生据此判定它不是可派生材料的叶子件。
    "_frame_placeholder",
    # _identity_inherited：cad_frames 的块实例身份继承标记（并发工作区已写入，
    # 2026-11-20 补登记；仅审计用，不参与计价）。
    "_identity_inherited",
    # —— 以下由「写入侧 AST 扫描」补入：内存期裁决标记，落库样本未覆盖但确被写入 ——
    # 几何门 / 几何补全裁决链
    "_geom_gate_allow", "_geom_gate_code", "_geom_gate_name", "_geom_gate_reason",
    "_geo_fill", "_geo_fill_evidence", "_geo_index",
    # 自制 / 外购裁决依据
    "_make_rule", "_make_reason", "_mdb_key", "_no_is_drawing", "_part_type_src",
    # 证据链（材料 / 工序 / AI 复核）
    "_material_evidence", "_proc_evidence", "_ai_review", "_pdf_extra",
    # _spec_unverified：AI 规格复核发现「图上无此尺寸，已剔除」的标记（biz_cad_recognize 写入）
    "_spec_unverified",
    # 识别期跳过标记
    "_skip",
    # —— 以下由 2026-11-14 补登（CAD 识别新增业务标记）——
    # _name_demoted：材质串被从 name 改判到 material 的证据位（_cad_demote_materialish_name）
    "_name_demoted",
    # _frames：图面板件标注行来源图框序号列表（数量=同名标注个数时用来回溯是哪些框）
    "_frames",
    # _block_bbox：分小板切块行的块几何 bbox（[x0,y0,x1,y1]，绘图单位）—— 尺寸可回溯的原始证据
    "_block_bbox",
    # _alt_codes：一个块内落了多个不同编号时，除主编号外的备选编号（人工核对用）
    "_alt_codes",
    # —— 以下由 2026-11-16 补登 ——
    # _dup_frames：同尺寸重复图框的框序号归并结果（biz_cad_recognize 写入，
    #   用于把"同一块被多个图框重复标注"收敛成一行并提供数量依据）
    "_dup_frames",
    # —— 以下由 2026-11-19 补登 ——
    # _pending：设计 BOM 的「图纸没写、待人工核定」清单（backend/cad_design_bom.py 写入，
    #   只做提示，不参与计价；public_part 仍可剥离）
    "_pending",
    # _origin：行产出溯源（business_logic/biz_row_origin.py 写入，channel/source/rule/detail），
    #   只用于解析日志汇总与审计；剥离不影响业务字段
    "_origin",
    # —— 以下由 2026-11-17 补登（材料派生「按材质汇总」相关）——
    # _from_board_label：材料行的宿主是否来自图面标注直读（件数为全图聚合权威值，
    #   合并同材质材料行时用它定件数，避免与逐帧 VLM 同名行双计）
    "_from_board_label",
    # _merged_hosts：材料行由几个同名板件行合并而来（只做备注/审计，不落真列）
    "_merged_hosts",
    # —— 以下由 2026-11-19 补登（板材/封边料角色纠偏）——
    # _material_role_swap：material / edge 两个字段被按角色对调时的**原文证据**
    #   （business_logic/biz_material_role.py 写入），用于审计「为什么换了」；
    #   不登记就会被 public_part/落库剥离，人工复核拿不到原始填法。
    "_material_role_swap",
    # —— 2026-11-17 补登 ——
    # _low_conf：模型自评 confidence < LOW_CONF(0.6) 的标记（biz_cad_recognize 写入）。
    #   用途：前端/人工只筛出这些行复核，把「逐张读图录入」换成「审查机器输出」。
    #   只做筛选信号，不参与任何裁决，不落真列。
    "_low_conf",
    # —— 2026-11-20 补登（块引用孤立件下沉主装配组）——
    # _reparent_reason：DWG 块引用统计出来的整柜通用件没有图面归属证据，建树时
    #   被下沉到主装配组，这里记下「为什么换父件」的人话依据。
    #   口径来源：business_logic/biz_bom_tree_build.py:863-865（写 parent/source/
    #   本标记三件套），仅审计与人工复核可见，不参与计价、不参与结构裁决；
    #   不在 PURE_INTERNAL_KEYS 里 → 落库与回读都保留，可回溯改挂理由。
    "_reparent_reason",
    # —— 2026-11-24 补登（门板镜像合并 / 派生材料宿主件数）——
    # _merged_mirror_from / _merged_mirror_qty：左右门板合并成一行时的原始行名与
    #   合并总件数（biz_cad_recognize._merge_mirror_doors 写入），用于审计「门板×2
    #   是怎么来的」；不登记会在落库时被当成未知内部键告警/剥离，人工复核失去依据。
    # _host_qty：派生材料行记录的宿主件数（biz_analysis_materials 写入），
    #   bom_master_data.compute_part_usage 用它把单件几何用量放大到整件；
    #   不登记会导致二次落库丢键 → 门板材料只按 1 件算（本次实报问题）。
    # _drawing_no_src：图号来源证据位（cad 识别/图框身份写入），仅审计。
    "_merged_mirror_from", "_merged_mirror_qty", "_host_qty", "_drawing_no_src",
    # —— 2026-11-26 补登（图片 BOM 的 AI 轮廓/尺寸链路）——
    # _ai_image_bom：图片/渲染图 BOM 标记，net_dims 据此允许 spec/ai_dims 兜底，
    #   不登记会在落库/回读时被剥掉 → 材料行净尺寸又按 0。
    # _estimated：AI 估算值标记，界面据此显示“估”；_is_product_root：合成产品根行。
    "_ai_image_bom", "_estimated", "_is_product_root",
})

#: 非下划线命名的内部 / 关联键（落库 extra_json 往返或建树关联用），同样保留。
ASSOCIATION_KEYS = frozenset({
    "node_key", "parent_key", "material_key", "level_path", "procs",
    "features", "usage_locked", "shape_kind", "make_type_detail", "mat_detail",
    "spec_note", "qty_pending", "qty_unmarked", "w_basis", "geom_volume_mm3",
    "bbox", "geom",
    "candidate_id", "source_evidence", "field_evidence", "part_role",
    "supply_owner", "finish_approval",
    # —— 2026-11-20 补登（按部件角色从三视图取尺寸）——
    # spec_source：规格来源标记 verbatim（图上原串）/ derived（按角色规则组合）；
    # dim_evidence：derived 规格的取证串（L/W/H 各取哪个视图的哪条边），
    #   用于人工复核「这条规格凭什么」；不登记会被剥掉，等于证据丢失。
    "spec_source", "dim_evidence",
    # —— 2026-11-26 补登（图片 BOM 的整体外廓/行级 AI 尺寸）——
    # ai_dims：行级三轴估算（图片 BOM 的 net_dims 来源真值）；
    # outline_mm：产品根/总装外廓 {L,W,H}，3D 预览与产品行共用；
    # 不登记会在落库 extra_json 往返时被剥掉，产品行/材料行尺寸回读变 0。
    "ai_dims", "outline_mm",
    # —— 2026-11-20 补登（跨视图同件去重）——
    # merged_rows / merged_views：合并了几行、合并了哪些视图；
    # qty_basis：数量口径（如 cross_view_dedup_max），人工复核能看出「为何取 max」。
    # merged_into 只用于去重过程标记，落库前已摘除，不登记。
    "merged_rows", "merged_views", "qty_basis",
    # —— 2026-11-20 补登（BOM 行类别）——
    # kind：行类别 product / asm / part / mat。口径来源：backend/web_api.py 里的
    #   _kind(r)（web_api.py:10413 写入，判据 = extra_json.category=="材料" 或
    #   _selfmat，与 common/bom_identity._is_material_row 一致），并回给前端
    #   （web_api.py:11037）。读取方：common/bom_identity.py:38、
    #   business_logic/biz_erp_order_bom.py:361、biz_bom_tree_build.py:853 ——
    #   三处都用它判「这一行是材料行」。它不是真列（真列是 category），
    #   只在 HTTP/建树链路内存活，因此登记为关联键而不是公开字段。
    "kind",
})

#: 历史别名：早期实现把「可剥离内部键」叫 KNOWN_INTERNAL_KEYS，保留名字兼容。
KNOWN_INTERNAL_KEYS = PURE_INTERNAL_KEYS

#: 分类 / 自制外购合法枚举（仅作告警参考，不阻断）
_LEGACY_TERM = "\u96f6\u4ef6"  # 旧数据历史用词，仅兼容校验，不对外输出
CATEGORY_VALUES = frozenset({"部件", "材料", "工序", ""})
MAKE_TYPE_VALUES = frozenset({"自制", "外购", ""})

#: 必填语义字段：缺失进告警清单，不抛异常
REQUIRED_FIELDS = ("name",)


def is_internal_key(key: str) -> bool:
    """是否为"编排阶段产物"键（可用于裁剪人类可读视图）。

    **不代表可以落库剥离**：见模块 docstring 口径②的实测结论——剥离会改变建树
    结果。落库路径请原样保留，只在导出 / 日志 / 调试视图里用它做裁剪。
    """
    return key in PURE_INTERNAL_KEYS


def normalize_part(raw):
    """归一一行 parts。

    参数
    ----
    raw: dict | None
        原始部件行；None 视为空行。

    返回
    ----
    (part, warnings): (dict, list[str])
        ``part`` 为浅拷贝后的归一结果（保留未知键）；``warnings`` 为人类可读告警列表。
    """
    warnings: list[str] = []
    if raw is None:
        return {}, ["空部件行"]
    if not isinstance(raw, dict):
        return {}, [f"部件行类型异常：{type(raw).__name__}"]

    part = dict(raw)

    for k in STRING_FIELDS:
        if k in part and part[k] is not None:
            part[k] = str(part[k]).strip()

    for k in NUMERIC_FIELDS:
        if k in part and part[k] is not None:
            # qty 用宽松解析（认千分位）；尺寸/净尺寸用严格解析
            parser = to_number if k == "qty" else to_float
            part[k] = parser(part[k], None)

    # processes / procs 应为 list（procs 是建树/派生读的另一份工序名清单）
    for k in ("processes", "procs"):
        if k in part:
            v = part.get(k)
            if v is None:
                part[k] = []
            elif not isinstance(v, list):
                part[k] = [str(v)]
                warnings.append(f"{k} 非列表，已包成单元素列表")

    if str(part.get("category") or "").strip() == _LEGACY_TERM:
        part["category"] = "部件"

    for w in validate_part(part):
        warnings.append(w)
    return part, warnings


def validate_part(part: dict) -> list[str]:
    """对归一后的行做只读校验，返回告警列表（不修改 part）。"""
    warnings: list[str] = []
    name = str(part.get("name") or "").strip()
    if not name:
        warnings.append("缺 name（部件名称）")

    category = str(part.get("category") or "").strip()
    if category == _LEGACY_TERM:
        category = "部件"
    if category and category not in CATEGORY_VALUES:
        warnings.append(f"category 非常见取值：{category!r}")

    make_type = str(part.get("make_type") or "").strip()
    if make_type and make_type not in MAKE_TYPE_VALUES:
        warnings.append(f"make_type 非常见取值：{make_type!r}")

    qty = part.get("qty")
    if qty is not None and not isinstance(qty, (int, float)):
        warnings.append(f"qty 未归一为数值：{type(qty).__name__}")
    return warnings


def public_part(part: dict) -> dict:
    """剥离内部临时键，返回可落库 / 序列化 / 跨进程传递的公开行。

    深拷贝由调用方按需处理；本函数返回新 dict，值沿用原引用（与现有落库口径一致）。
    """
    if not isinstance(part, dict):
        return {}
    return {k: v for k, v in part.items() if not is_internal_key(k)}


def shadow_diff(parts, limit: int = 20):
    """影子比对：用 ``normalize_part`` **试算**归一结果，与原值逐字段比对。

    只读、不替换 —— 这是 T0.2「全部 parts 入链路口经 normalize_part」接线前的
    最后一步：先把「归一到底会改哪些值」量清楚。没有这组数据就强行接线，等于
    在无回归保护的情况下改业务数字口径。

    返回 ``{"rows": 行数, "changed": 差异条数, "items": [{seq, key, before, after}]}``。
    内部键 / 关联键不参与比对（它们本就不该被归一改写）。
    """
    items = []
    rows = 0
    changed = 0
    if not isinstance(parts, (list, tuple)):
        return {"rows": 0, "changed": 0, "items": []}
    for seq, p in enumerate(parts):
        if not isinstance(p, dict):
            continue
        rows += 1
        norm, _w = normalize_part(p)
        for k in norm:
            if is_internal_key(k) or k in ASSOCIATION_KEYS or str(k).startswith("_"):
                continue
            before, after = p.get(k), norm.get(k)
            if before == after:
                continue
            changed += 1
            if len(items) < limit:
                items.append({"seq": seq, "key": k, "before": before, "after": after})
    return {"rows": rows, "changed": changed, "items": items}


def public_fields() -> tuple[str, ...]:
    """对外公开字段清单（供 schema 评审 / 边界校验使用）。"""
    return PUBLIC_FIELDS + EXTENDED_FIELDS


def all_known_keys() -> frozenset:
    """契约登记的键全集：公开 + 扩展 + 别名 + 占位 + 内部 + 关联。

    供覆盖率护栏使用 —— 链路里对 parts 行的任何取值，都必须落在这个集合内，
    否则说明新增了未登记字段（评审不可见）。
    """
    return frozenset(PUBLIC_FIELDS) | frozenset(EXTENDED_FIELDS) \
        | frozenset(ALIAS_FIELDS) | frozenset(PLACEHOLDER_FIELDS) \
        | REGISTERED_INTERNAL_KEYS | ASSOCIATION_KEYS


def audit_parts(parts, sample_limit: int = 5) -> dict:
    """只读审计一批 parts 行：统计缺名、类型异常、内部键分布。

    刻意**不改任何值**（与 ``normalize_part`` 的归一动作区分）：本函数用于在
    主编排收尾处观测存量脏行面，先把口径量出来，再决定是否收紧必填。
    返回结构固定，便于上层打日志 / 落指标。
    """
    stats = {
        "rows": 0,
        "missing_name": 0,
        "bad_qty": 0,
        "internal_key_rows": 0,
        "warn_samples": [],
    }
    if not isinstance(parts, (list, tuple)):
        return stats
    for p in parts:
        if not isinstance(p, dict):
            continue
        stats["rows"] += 1
        if not str(p.get("name") or "").strip():
            stats["missing_name"] += 1
        qty = p.get("qty")
        if qty is not None and not isinstance(qty, (int, float)):
            stats["bad_qty"] += 1
        if any(is_internal_key(k) for k in p):
            stats["internal_key_rows"] += 1
        if len(stats["warn_samples"]) < sample_limit:
            for w in validate_part(p):
                stats["warn_samples"].append(w)
                if len(stats["warn_samples"]) >= sample_limit:
                    break
    return stats
