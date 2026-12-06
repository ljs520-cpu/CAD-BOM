# -*- coding: utf-8 -*-
"""84 条解析规则 → 5 大类 / 28 条合并规则 的映射表（2026-11-23）。

设计口径（产品经理视角）：
  1. 不按审计报告的 2.1–2.8 细阶段展示，改按 5 个业务大类；
  2. 同一业务对象的碎片规则合并为一条，原 R 编号保留在 merged_from 里可追溯；
  3. 每条合并规则只回答「管什么、何时触发、产出什么、边界在哪」，
     编辑弹窗默认只露 3 个必填项，其余字段折叠；
  4. 合并后仍保留「保留 / 修正 / 新增」判定与「合理 / 需关注」体检结论。

该文件只提供映射，不改变底层算法函数；生成器会把 84 条原规则合并成
web/static/data/rule_catalog.json 的 28 条目录规则。
"""

# 5 个业务大类（顺序即执行顺序）
MERGE_CATEGORIES = [
    {
        "id": "S1", "order": 1, "no": "C1", "name": "图纸读取与识别", "type": "读取类",
        "action": "切图框、读标题栏、还原明细 BOM 行",
        "flow_in": "DWG/DXF 图纸 + 图框/标题栏",
        "flow_out": "文本 BOM 行 + 标题栏身份 + 图框角色",
        "range": "P01–P07（原 R01–R26）",
    },
    {
        "id": "S2", "order": 2, "no": "C2", "name": "部件归一与分类", "type": "分类类",
        "action": "归一构件、补五金、拆类型/材质/工艺",
        "flow_in": "文本 BOM 行 + 标题栏身份 + 图框角色",
        "flow_out": "三桶行（类型/材质/工艺）+ 外购五金行",
        "range": "P08–P14（原 R27–R47）",
    },
    {
        "id": "S3", "order": 3, "no": "C3", "name": "尺寸、用量与派生", "type": "计算类",
        "action": "算规格/净尺寸、派生材料、套裁用量",
        "flow_in": "三桶行（类型/材质/工艺）+ 外购五金行",
        "flow_out": "带尺寸/派生材料/用量的部件行",
        "range": "P15–P22（原 R48–R70）",
    },
    {
        "id": "S4", "order": 4, "no": "C4", "name": "BOM 结构与工序", "type": "构建类",
        "action": "搭父子层级、生成 BOM 树、挂工序",
        "flow_in": "带尺寸/派生材料/用量的部件行",
        "flow_out": "最终 parts + BOM 树/一维行",
        "range": "P23–P25（原 R71–R77）",
    },
    {
        "id": "S5", "order": 5, "no": "C5", "name": "落库与质量", "type": "质量类",
        "action": "落库、读回、缺口与单位校验",
        "flow_in": "最终 parts + BOM 树/一维行",
        "flow_out": "最终 BOM + 缺口报告",
        "range": "P26–P28（原 R80–R87）",
    },
]


# 28 条合并规则：from 必须逐条覆盖原 84 条，且不能重复
# ★ 2026-11-23 用户口径：R62（订单BOM / Excel 对账）是用户测试数据，不进程序规则目录。
MERGE_GROUPS = [
    # ---------- C1 图纸读取与识别 ----------
    {
        "id": "P01", "category": "C1", "name": "图框分区与图框判定",
        "from": ["R01", "R02", "R03", "R04", "R05", "R06", "R11"],
        "role": "统一完成分区剔除、图框块/几何框判定和标题栏文字索引，避免多套分支各判一次。",
        "trigger": "图纸进入识别链路，需要确定产品图边界和标题栏位置时。",
        "input": "DWG/DXF 图元、INSERT 块、标题栏文字。",
        "output": "图框分区、图框块清单、标题栏文字索引。",
        "boundary": "无图框、无栏位或纯视图块不当作产品图框；不跨产品边界。",
        "config": "图框/块判定硬编码在 cad_frames.py；改判定需改代码。",
        "edit_cats": ["cad_geom_rules"],
        "review": "合理",
        "merge_note": "把 R01 分区、R02–R06 图框判定、R11 标题栏索引合并为一条图框入口规则。",
    },
    {
        "id": "P02", "category": "C1", "name": "图号与标题栏身份",
        "from": ["R07", "R08", "R09", "R13"],
        "role": "从标题栏和图框文字中取图号、订单号、产品身份；无真号时才走产品名兜底。",
        "trigger": "识别标题栏、生成图号或整理产品身份字段时。",
        "input": "标题栏图号/订单号/工程编号、框内文字、产品名。",
        "output": "图号、订单号、产品身份（规格/材质/工艺/五金）。",
        "boundary": "有真图号时不造号；无图号兜底只能标记为弱身份，不能冒充真图号。",
        "config": "图号识别在 cad_drawing_no.py；身份抽取在 cad_text.py；兜底策略需改代码。",
        "edit_cats": ["confirm_rules"],
        "review": "需关注",
        "merge_note": "R08 用产品名造号是兜底，不是正常路径；合并后只保留一个身份入口，避免图号冲突。",
    },
    {
        "id": "P03", "category": "C1", "name": "图框角色与帧图命名",
        "from": ["R10", "R12"],
        "role": "判断产品图/明细图/装配图/非产品图，并统一帧图文件名。",
        "trigger": "图框抽取完成、需要决定是否进入产品解析和帧图落盘时。",
        "input": "图框内标题栏、图框类型、图号。",
        "output": "图框角色、帧图文件名。",
        "boundary": "非产品图只留存档，不参与 BOM；帧图名不得覆盖同图号其他帧。",
        "config": "角色判断在 cad_frame_role.py；文件名在 bom_text.py；需改代码。",
        "edit_cats": ["cad_geom_rules"],
        "review": "合理",
        "merge_note": "角色判定与帧图命名同属图框后处理，合并后只保留一个角色入口。",
    },
    {
        "id": "P04", "category": "C1", "name": "明细栏行块重建",
        "from": ["R14", "R15", "R16", "R17", "R18", "R19"],
        "role": "把明细栏/文本 BOM 的图元还原成稳定行块，支持有表头和无表头两种图。",
        "trigger": "图纸存在明细栏、文本 BOM 或 INSERT/ATTRIB 表格时。",
        "input": "表格图元、INSERT/ATTRIB、文字坐标。",
        "output": "按列对齐的文本 BOM 行块。",
        "boundary": "自由标注、视图说明和空行不进入明细；无表头时只做内容兜底，不硬凑列。",
        "config": "行块/聚类逻辑在 cad_text.py；需改代码。",
        "edit_cats": ["confirm_rules"],
        "review": "合理",
        "merge_note": "R14–R19 都在解同一件事：从图元还原行；合并后减少「先判行、再聚类、再还原」的重复开关。",
    },
    {
        "id": "P05", "category": "C1", "name": "列角色与并排表切分",
        "from": ["R20", "R22", "R23", "R24"],
        "role": "推断列角色、按表头切数据行、切并排多表，并把单元格归到最近表头列。",
        "trigger": "明细行块已还原，需要把文字分配到序号/图号/名称/规格/数量等列时。",
        "input": "行块文字、表头文字、单元格坐标。",
        "output": "带列角色的结构化明细行。",
        "boundary": "无表头或表头不可靠时降级为内容推断；并排表切不开时宁可少收，不能串列。",
        "config": "列角色/切表逻辑在 cad_text.py；需改代码。",
        "edit_cats": ["confirm_rules"],
        "review": "合理",
        "merge_note": "列角色、表头定位、并排切栏、最近列归属是一条链，合并为一条列结构规则。",
    },
    {
        "id": "P06", "category": "C1", "name": "视图词与标注剔除",
        "from": ["R25"],
        "role": "剔除视图名、标注词、说明文字，避免它们被当成明细行。",
        "trigger": "文本 BOM 行块初成、准备进入部件归一前。",
        "input": "行块文字、视图/标注词表。",
        "output": "清洗后的候选明细行。",
        "boundary": "只剔明确视图/标注词；拿不准的词保留并交人工复核，不能误删部件名。",
        "config": "词表在 cad_text.py；扩展词表需改代码。",
        "edit_cats": ["confirm_rules"],
        "review": "合理",
        "merge_note": "单独保留为清洗规则，避免和行块重建混在一起后误删部件。",
    },
    {
        "id": "P07", "category": "C1", "name": "BOM 代码与控制码",
        "from": ["R21", "R26"],
        "role": "识别 BOM 代码（strict/relaxed）并解码 DWG 控制码，统一成可读文本。",
        "trigger": "文字含 %%C/%%D 等控制码，或需要用 BOM 代码定位行时。",
        "input": "原始文字、BOM 代码正则。",
        "output": "解码后的文字、命中的 BOM 代码。",
        "boundary": "未知控制码原样保留；代码命中不能替代行块与列角色判断。",
        "config": "控制码/正则硬编码在 cad_text.py；需改代码。",
        "edit_cats": [],
        "review": "合理",
        "merge_note": "代码识别与控制码解码都是文字预处理，合并后避免两个入口重复扫全文。",
    },

    # ---------- C2 部件归一与分类 ----------
    {
        "id": "P08", "category": "C2", "name": "构件级部件归一",
        "from": ["R27", "R28", "R29"],
        "role": "把 AI 语义结果归成构件级部件，剔同名/别产品/空名残行，并按图框打产品标。",
        "trigger": "AI 已返回构件语义、需要按 min_valid_area_mm2 过滤低面积残行时。",
        "input": "AI 构件结果、图框产品标、部件名/规格。",
        "output": "带产品标的标准部件候选行。",
        "boundary": "低面积/空名/别产品名残行剔除；产品标只能来自图框真身份，不能猜。",
        "config": "归一逻辑在 biz_cad_recognize.py；面积阈值等需改代码。",
        "edit_cats": ["craft_rules"],
        "review": "合理",
        "merge_note": "R27/R28/R29 是同一条部件生成链，合并后只保留一个产品标入口。",
    },
    {
        "id": "P09", "category": "C2", "name": "数量校准与抽屉滑轨",
        "from": ["R33", "R34"],
        "role": "校准标注数量，并给抽屉必配滑轨，避免数量与五金漏行。",
        "trigger": "部件行含数量标注，或构件被判定为抽屉时（滑轨词表见 cad_hardware_rules）。",
        "input": "数量文字、构件类型、五金词表。",
        "output": "校准后的数量、滑轨外购行。",
        "boundary": "数量无法判定时保留原值并标缺口；非抽屉不强行加滑轨。",
        "config": "数量解析在 num_parse.py；滑轨规则在 biz_cad_recognize.py；需改代码。",
        "edit_cats": ["craft_rules"],
        "review": "合理",
        "merge_note": "数量校准和抽屉滑轨都发生在部件归一之后，合并为一条补齐规则。",
    },
    {
        "id": "P10", "category": "C2", "name": "外购五金确定性补齐",
        "from": ["R30", "R31", "R32"],
        "role": "按确定性规则补铰链/五金，按门高档位算铰链数量，并统一标点/全半角。",
        "trigger": "构件含门/抽屉/五金关键词，准备补外购五金时。",
        "input": "构件类型、门高、五金词表、原始文字。",
        "output": "外购五金行、归一化文字。",
        "boundary": "只补规则明确的五金；门高档位缺失时不猜数量，标缺口。",
        "config": "五金规则在 cad_hardware_rules.py；需改代码。",
        "edit_cats": [],
        "review": "合理",
        "merge_note": "五金补齐、铰链档位、文本归一化共用一套词表，合并为一条外购补齐规则。",
    },
    {
        "id": "P11", "category": "C2", "name": "类型/材质/工艺三桶拆分",
        "from": ["R35", "R36", "R37", "R38", "R39", "R40", "R41", "R43"],
        "role": "把混装串拆成类型/材质/表面工艺三桶，处理前缀、混装、计价材质与 _resolved 标记。",
        "trigger": "部件名/规格串同时含类型词、材质词、花色或表面工艺时。",
        "input": "原始名称、规格串、类型/材质/工艺词表、物料档。",
        "output": "类型、计价材质、表面工艺三桶值 + _resolved 标记。",
        "boundary": "拆不干净的串不丢原值，保留原串并标未解析；材质/工艺不得互相污染。",
        "config": "三桶逻辑在 biz_part_type.py；词表在 part_type_words.py；需改代码。",
        "edit_cats": ["craft_rules", "craft_rules", "craft_rules"],
        "review": "需关注",
        "merge_note": "R35–R41/R43 是同一套三桶拆分的连续步骤，合并后只保留一个入口；顺序仍按原实现，避免材质误判。",
    },
    {
        "id": "P12", "category": "C2", "name": "类型词表与名称反推",
        "from": ["R42", "R44"],
        "role": "用单一类型/材料品种/表面工艺词表反推构件类型，避免多处词表不一致。",
        "trigger": "类型桶为空、名称含类型词或需要补 part_type 时。",
        "input": "部件名、类型词表、材料品种词表、工艺词表。",
        "output": "补全后的 part_type。",
        "boundary": "词表未命中不猜类型；名称反推只能补类型，不改材质/工艺。",
        "config": "词表在 part_type_words.py；扩展词需改代码。",
        "edit_cats": ["craft_rules"],
        "review": "合理",
        "merge_note": "R42 名称反推依赖 R44 词表，合并为一条规则，杜绝两套词表各说各话。",
    },
    {
        "id": "P13", "category": "C2", "name": "异形板与几何特征",
        "from": ["R45", "R46"],
        "role": "识别异形板真实轮廓、面积、形状，并提取孔/窗等几何特征供分类与用量使用。",
        "trigger": "板件轮廓非矩形，或需要判断孔/窗/异形面积时。",
        "input": "板件轮廓、几何图元、面积阈值。",
        "output": "真实形状、面积、孔/窗特征。",
        "boundary": "轮廓不可闭合时退回矩形近似并标 coverage_note；不能把近似面积当真面积。",
        "config": "轮廓在 part_profile.py，特征在 part_features.py；需改代码。",
        "edit_cats": ["cad_geom_rules"],
        "review": "需关注",
        "merge_note": "R45/R46 都服务于异形板分类，合并后共享同一轮廓/面积口径；覆盖薄弱标记保留。",
    },
    {
        "id": "P14", "category": "C2", "name": "自制/外购判定",
        "from": ["R47"],
        "role": "按统一规则判断部件自制或外购，供后续材料派生、工序和 BOM 结构使用。",
        "trigger": "部件归一完成、需要决定是否派生材料和挂工序时。",
        "input": "类型、材质、名称、物料档、自制/外购规则。",
        "output": "自制/外购标记。",
        "boundary": "规则未覆盖时不擅自改判；外购件不派生自制材料。",
        "config": "判定规则在 biz_make_type_rules.py；需改代码。",
        "edit_cats": ["craft_rules"],
        "review": "合理",
        "merge_note": "保留为独立判定规则；它是材料派生、工序、BOM 三条链的共同前置条件。",
    },

    # ---------- C3 尺寸、用量与派生 ----------
    {
        "id": "P15", "category": "C3", "name": "规格串到三维尺寸",
        "from": ["R48", "R49", "R50", "R51", "R52"],
        "role": "从规格串抽合法数值和三维段，判定第三维是厚度还是数量，产出板件 L/W/T/known。",
        "trigger": "部件规格串需要转成尺寸元组或板件三维时。",
        "input": "规格串、数值 token、板件类型。",
        "output": "合法数值、三维段、板件 (L,W,T,known)。",
        "boundary": "数值不合法/维度不足时不硬猜；第三维歧义按板件/数量语义分流并留痕。",
        "config": "解析在 spec_geom.py / spec_lwh.py；需改代码。",
        "edit_cats": ["dim_chain_rules"],
        "review": "合理",
        "merge_note": "R48–R52 是同一条规格解析流水线，合并后只保留一个三维产出规则。",
    },
    {
        "id": "P16", "category": "C3", "name": "见光边与板件面积",
        "from": ["R53", "R54", "R55", "R56"],
        "role": "算见光边集合/总长/单件长度，并按毛用量算板件面积。",
        "trigger": "板件需要封边、面积或毛用量计算时。",
        "input": "板件 L/W/T、见光边集合、面积口径。",
        "output": "见光边长度、板件面积。",
        "boundary": "见光边只按唯一口径计一次；异形面积用真实轮廓，轮廓缺失时标 coverage_note。",
        "config": "见光边/面积在 spec_geom.py；需改代码。",
        "edit_cats": ["dim_chain_rules"],
        "review": "需关注",
        "merge_note": "R53–R56 共用板件尺寸，合并后杜绝「见光边算一遍、面积再算一遍」的口径漂移。",
    },
    {
        "id": "P17", "category": "C3", "name": "净尺寸取值",
        "from": ["R57", "R58"],
        "role": "把规格转成净长/宽/高，并优先使用已存净尺寸，避免重复扣减。",
        "trigger": "板件/行需要净尺寸，或已存在净尺寸字段时。",
        "input": "规格、已存净尺寸、扣减口径。",
        "output": "净长/宽/高三槽。",
        "boundary": "已有净尺寸不重复扣减；缺失才计算，计算不出标缺口。",
        "config": "净尺寸在 spec_lwh.py；需改代码。",
        "edit_cats": ["dim_chain_rules", "confirm_rules"],
        "review": "合理",
        "merge_note": "R57 计算、R58 优先读已存值，合并为一条「先读后算」规则。",
    },
    {
        "id": "P18", "category": "C3", "name": "ERP 主档与净尺寸优先级",
        "from": ["R59", "R60"],
        "location": "本轮落地：common/net_dims.py（material_lib_index/net_dims_with_source）+ business_logic/biz_material_dims.py；旧目录声称的 R59/R60 在源码中无对应实现。",
        "role": "给净尺寸一个唯一入口：外购材料只取本地物料库长/宽/高（物料库由 ERP 主档 fnl/fnw/fnh 回填）；自制件按图纸规格解析。",
        "trigger": "同一部件存在多处净尺寸来源，或外购材料需要净尺寸时。",
        "input": "行身份（自制/外购/材料）、本地物料库 material_master 长宽高、ERP 主档。",
        "output": "唯一净尺寸、来源标记（material / erp / spec / missing）。",
        "bom_fields": "`net_l`、`net_w`、`net_h`、`net_src`",
        "boundary": "外购材料不得取 spec、尺寸存档或宿主板件尺寸；物料库查不到就留空(0)并报缺口，禁止退回规格解析或继承宿主尺寸。",
        "config": "净尺寸入口 common/net_dims.py（material_lib_index）；物料库回填 business_logic/biz_material_dims.py；ERP 主档 erp_goods_info.fnl/fnw/fnh；需改代码。",
        "edit_cats": ["dim_chain_rules", "confirm_rules"],
        "review": "合理",
        "reason": "旧目录写「外购净尺寸一律取 ERP 主档」，但 common/net_dims.py 原逻辑先信任行上 net_l/net_w/net_h；材料行已被宿主 spec 填满，永远不会重算 → 规则实际不存在。",
        "merge_note": "R59 唯一入口与 R60 外购取数顺序合并；2026-11-23 用户口径收紧为「材料只取物料库」，不再回退存档/宿主尺寸；BOM 解析结果已按新口径重算。",
    },
    {
        "id": "P19", "category": "C3", "name": "数值语义解析",
        "from": ["R61"],
        "role": "统一解析数量、尺寸、厚度、金额四种数值语义，防止同一串数字被多种解释。",
        "trigger": "任意字段需要把文本转数值时。",
        "input": "原始文本、字段语义。",
        "output": "数值 + 语义类型。",
        "boundary": "语义不明时保留原文，不默认成数量或尺寸。",
        "config": "在 num_parse.py；需改代码。",
        "edit_cats": ["dim_chain_rules"],
        "review": "合理",
        "merge_note": "保留为独立数值语义规则，供所有尺寸/数量规则共用。",
    },
    {
        "id": "P20", "category": "C3", "name": "自制板件派生材料",
        "from": ["R63", "R64"],
        "role": "只对自制板件派生材料，并按类型决定是否出行及规格。",
        "trigger": "部件被判定为自制板件，需要生成材料行时。",
        "input": "自制标记、类型、材质、规格、材料生成规则。",
        "output": "派生材料行。",
        "boundary": "外购件不派生自制材料；类型不命中不强行出行。",
        "config": "派生在 biz_analysis_materials.py / bom_rules.py；需改代码。",
        "edit_cats": ["craft_rules"],
        "review": "合理",
        "merge_note": "R63 限定自制、R64 决定材料行，合并为一条派生规则，避免外购件误派生。",
    },
    {
        "id": "P21", "category": "C3", "name": "家居用量入选与总入口",
        "from": ["R65", "R70"],
        "role": "判定哪些行进入家居用量，并提供唯一总入口，避免多处各算一套。",
        "trigger": "BOM 行需要计算家居用量/套裁时。",
        "input": "BOM 行、材质/厚度、入选条件。",
        "output": "进入家居用量的行集合。",
        "boundary": "不满足入选条件的行不进入用量；总入口只算一次。",
        "config": "在 biz_furnishing_usage.py；需改代码。",
        "edit_cats": ["craft_rules"],
        "review": "合理",
        "merge_note": "R65 入选条件与 R70 总入口合并，保证「谁算用量」只有一个答案。",
    },
    {
        "id": "P22", "category": "C3", "name": "2D 套裁、毛板与锁纹理",
        "from": ["R66", "R67", "R68", "R69"],
        "role": "按材质+厚度分组做 2D 真实套裁，锁纹理不旋转，按毛板规格出用量。",
        "trigger": "家居用量需要套裁、毛板或锁纹理计算时（grain_locked_words 词表）。",
        "input": "部件 L/W/T、材质+厚度、毛板规格、锁纹理词表。",
        "output": "套裁结果、毛板用量。",
        "boundary": "锁纹理件不旋转；规格不可用时不套裁并标 coverage_note。",
        "config": "套裁在 biz_furnishing_usage.py；nesting 参数需改代码。",
        "edit_cats": ["craft_rules", "dim_chain_rules"],
        "review": "需关注",
        "merge_note": "R66–R69 是同一次套裁的四个参数/步骤，合并后只保留一个套裁入口；覆盖薄弱标记保留。",
    },

    # ---------- C4 BOM 结构与工序 ----------
    {
        "id": "P23", "category": "C4", "name": "父子层级与 BOM 树",
        "from": ["R71", "R72", "R73", "R74", "R75"],
        "role": "计算层级/父节点/节点类型，剥离纯编排键，构造外购成品行，并输出一维 BOM 行与父子归属。",
        "trigger": "部件行需要组成 BOM 树、生成外购成品行或导出 Excel/界面行时。",
        "input": "部件行、父节点、节点类型、BOM 树结构。",
        "output": "BOM 树、一维 BOM 行、父子归属。",
        "boundary": "纯编排键不进入业务行；父子匹配不上时保留根行并标缺口。",
        "config": "在 engine_bom.py / bom_tree.py / biz_bom_tree_build.py；需改代码。",
        "edit_cats": ["craft_rules", "craft_rules"],
        "review": "需关注",
        "merge_note": "R71–R75 是同一条建树/出树流水线，合并为一条结构规则；R73/R74 的修正判定保留。",
    },
    {
        "id": "P24", "category": "C4", "name": "工序推断",
        "from": ["R76"],
        "role": "按部件类型/材质/工艺推断工序清单。",
        "trigger": "部件需要生成工序或进入工序汇总时。",
        "input": "part_type、材质、表面工艺、工序规则。",
        "output": "工序清单。",
        "boundary": "规则未覆盖不硬加工序；外购件不套自制工序。",
        "config": "在 bom_rules.py 的 craft_rules；可在规则页编辑。",
        "edit_cats": ["craft_rules"],
        "review": "合理",
        "merge_note": "保留独立工序推断规则，供 BOM 树和工序汇总共用。",
    },
    {
        "id": "P25", "category": "C4", "name": "工序归属",
        "from": ["R77"],
        "role": "决定工序内容；挂载位置固定为材料行（2026-11-26 层级规则退役）。",
        "trigger": "同一部件既有材料行又有部件行，需要挂工序时。",
        "input": "材料行、部件行、工序清单。",
        "output": "带工序的 BOM 行。",
        "boundary": "显式工序全部挂材料行；部件行只保留身份与结构，不承载工序。",
        "config": "在 bom_rules.py + config/bom_rules.json；可在判定规则页编辑。",
        "edit_cats": ["craft_rules", "craft_rules"],
        "review": "合理",
        "merge_note": "工序推断与挂载拆开：内容由判定规则给，挂载位置固定，不再单设层级规则。",
    },

    # ---------- C5 落库与质量 ----------
    {
        "id": "P26", "category": "C5", "name": "落库、读回与 PDF 计数",
        "from": ["R80", "R81", "R82", "R83", "R84"],
        "role": "把最终 parts 写入 cad_parse_parts，规范读回，并给 PDF 已有部件计数统一口径。",
        "trigger": "解析完成需要落库、读回校验或判断「这张图已有多少部件」时。",
        "input": "最终 parts、数据库表、PDF 图纸标识。",
        "output": "落库行、读回结果、PDF 已有部件数。",
        "boundary": "整批覆盖写必须先 DELETE 再写入；读回缺列退化；部件行与派生材料行分开计数。",
        "config": "在 engine_bom.py / biz_parse_persist.py / biz_pdf_pipeline.py；需改代码。",
        "edit_cats": ["confirm_rules"],
        "review": "合理",
        "merge_note": "R80–R84 都是落库/读回/计数链路，合并为一条持久化规则，避免写入与计数口径打架。",
    },
    {
        "id": "P27", "category": "C5", "name": "来源图号与缺口检测",
        "from": ["R85", "R86"],
        "role": "行级来源图号只认真图号，并按类型/缺失项/涉及部件生成缺口。",
        "trigger": "BOM 行需要写来源图号，或解析结束需要输出缺口报告时。",
        "input": "行级图号、真图号标记、类型/缺失项/部件列表。",
        "output": "行级 drawing_no、缺口报告。",
        "boundary": "程序不编造/不回填图号；缺口如实上报，不生成待补占位行。",
        "config": "来源图号在 engine_bom.py，缺口在 bom_gap.py；需改代码。",
        "edit_cats": ["confirm_rules"],
        "review": "合理",
        "merge_note": "R85 来源图号与 R86 缺口检测同属质量出口，合并为一条质量规则；R85 原判「新增」保留。",
    },
    {
        "id": "P28", "category": "C5", "name": "单位归一",
        "from": ["R87"],
        "role": "统一 mm/m/㎡ 等单位，避免同一 BOM 行混用单位。",
        "trigger": "任意字段带单位或需要跨单位汇总时。",
        "input": "原始数值+单位、目标单位。",
        "output": "归一后的数值+单位。",
        "boundary": "单位不明时保留原文并标待确认，不默认成 mm。",
        "config": "在 bom_units.py；需改代码。",
        "edit_cats": [],
        "review": "合理",
        "merge_note": "保留为独立质量规则；所有尺寸/用量/材料行共用同一换算口径。",
    },
]


def groups_by_category():
    return {c["no"]: [g for g in MERGE_GROUPS if g["category"] == c["no"]]
            for c in MERGE_CATEGORIES}


def validate():
    """生成前自检：84 条必须逐条覆盖、无重复、无越界。"""
    ids = []
    for g in MERGE_GROUPS:
        ids.extend(g["from"])
    expect = ["R%02d" % i for i in range(1, 88)]
    # 目录只覆盖 R01–R87 中未剔除的 84 条：
    #   R78/R79 代码已删；R62（订单BOM / Excel 对账）按用户口径删出程序目录
    expect = [x for x in expect if x not in ("R78", "R79", "R62")]
    if len(ids) != len(set(ids)):
        dup = sorted({x for x in ids if ids.count(x) > 1})
        raise ValueError("合并映射重复：%s" % dup)
    if set(ids) != set(expect):
        raise ValueError("合并映射未覆盖/越界：缺 %s / 多 %s" %
                         (sorted(set(expect) - set(ids)), sorted(set(ids) - set(expect))))
    for g in MERGE_GROUPS:
        if g["category"] not in {c["no"] for c in MERGE_CATEGORIES}:
            raise ValueError("未知分类：%s" % g["category"])
    return True


if __name__ == "__main__":
    validate()
    print("categories:", len(MERGE_CATEGORIES), "merged rules:", len(MERGE_GROUPS),
          "source rules:", sum(len(g["from"]) for g in MERGE_GROUPS))
