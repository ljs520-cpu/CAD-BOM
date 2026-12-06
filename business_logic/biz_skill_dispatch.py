# -*- coding: utf-8 -*-
"""biz_skill_dispatch —— 技能调度器（2026-10-18 · 用户口径：调度模式）。

旧模式：一次解析把「板件 + 钣金 + 玻璃 + 五金 + 软包」的规则全塞进**一条**提示词
（全家桶）。三个后果：① prompt 长 → 预填充慢、输出容易互相打架；
② 五金专家的「禁止开料/封边」会把板件的正常工序误判成错误（规则互斥）；
③ 出问题只能整表重问， token 白烧。

调度模式（本模块）：**先分类、再分派、后校验**，全程确定性规则零模型成本——
  ① classify_items：按 spec 形态 + 名称 + 材质 + make_type 把候选部件分桶；
  ② dispatch_prompt：合成提示词时**只装配实际出现的品类**的专属规则段
     （没有玻璃件就不把玻璃规则写进 prompt —— 更短、更快、不互斥）；
  ③ validate_buckets：模型返回后逐行按桶路由到对应机检（复用 biz_skills 的
     checks 单一事实来源），五金规则再也不会误伤板件行；
  ④ plan_repair：error 级问题按桶聚合 → 只对该桶发起定点复问，不整表重跑。
  ⑤ classify_product：产品级**域归类**（五金 / 软体 / 办公家具…，2026-10-20 新增）。
     件级分桶回答「这件归谁」，产品级归类回答「这产品是什么」——办公家具的
     结构件（桌体板件 / 支架）长得像通用板件与钣金，件级关键词照不出来，必须
     先靠产品名 / 兄弟件把域点亮，再把通用件改路由到办公专家（domain_hint）。
  ⑥ category_from_buckets：自动检测无信号时的确定性兜底（2026-10-22 新增）。
     真实图纸的产品名常是图号/英文（「双板立柱」「A项目图纸」），7 个整装品类
     一个都不命中 → 旧实现硬兜板式家居，纯金属图吃开料/封边口径。现在按件级
     主体反推（metal+hardware 合计 94.7% → 五金；玻璃+框架配套 → 玻璃镜面），
     多主体（沙发=软体+板式+五金）才回落到调用方的默认品类。

★ 2026-10-20（用户口径：「类型不需要这么精准，而是能调度到准确那个专家判断
  处理；这个产品属于五金/软体/办公家具，做归类」）两处硬修复：
  · **exp_office（办公桌屏专家）此前在调度层不可达** —— 13 个品类专家里 7 个
    没有对应桶，办公产品的件散落进 panel/metal/hardware/other，屏风/理线槽/
    电机这些「最易漏的成本」永远吃不到办公专家规则。新增 office 桶补上。
  · **不锈钢牌号材质此前无信号** —— A项目夹具实证：316L 连接板 spec=120x60x3
    被 panel 规格形态扫进板式桶，吃「开料/封边」口径还被「禁焊接」机检误伤。
    材质字段的牌号（316L/304/6061…）是最可靠的金属信号，必须先于规格形态判定。

与 biz_skills 的关系：品类规则**优先复用**已登录技能的方法论（get_skill →
method），未登录品类（玻璃/管材等机械 CAD 高频件）用本模块 _KIND_RULES 兜底。
绝不另建一套重复规则（避免两处漂移）。

线程安全：纯函数 + 只读 biz_skills，无共享可变状态，可并发调用。
"""

import re


# ============ 1. 分类桶（用户口径：不同类型板件 → 不同技能）============

# ---------- 1a. 专家目录（13 个品类专家的唯一可达性清单）----------
# ★ 2026-10-20（用户口径：「板式家居、五金、软体、沙发、床垫、功能椅、卫浴、
#   门窗、玻璃镜面、岩板石材、办公桌屏、户外藤编、灯饰灯带都得代码可达」）：
#   13 个品类专家**每一个**都必须有代码路径能到达，不能有死专家。
#   旧实现只有 8 个件级桶 → 6 个专家可达，沙发/床垫/功能椅/卫浴/门窗/户外藤编
#   6 个是死专家（技能库里能选能看，但调度永远选不中）。
#   本表 = 「专家 ↔ 代码可达路径」的显式契约，改动时由 tests/test_skill_dispatch.py
#   的防呆用例守住（新增专家忘了接 → 测试红）。
#
# 两级结构（**这是本模块的核心设计**）：
#   · 件级桶（_KIND_KEYWORDS）：按**材质/工艺**分派 —— 一张板是刨花板还是不锈钢，
#     决定它吃哪套单位口径与工序口径（开料封边 vs 激光切割折弯）。
#   · 产品级品类轴（_CATEGORY_AXIS）：按**产品是什么**分派 —— 这张图纸是沙发还是
#     卫浴，决定用哪套专家的**整机拆解口径**（require_layers / forbid_single_row
#     这类整表级检查只有产品级专家才有，件级桶装不下）。
#   两者正交：一个卫浴产品里的柜体板件走 panel 桶（开料封边口径），
#   同时整表走卫浴专家（主体件+五金两层必须都在）。
_EXPERT_CATEGORY = {
    "exp_panel": "板式家居", "exp_hardware": "五金", "exp_upholstery": "软体",
    "exp_sofa": "沙发", "exp_mattress": "床垫", "exp_functional_chair": "功能椅",
    "exp_sanitary": "卫浴", "exp_doorwin": "门窗", "exp_glass": "玻璃镜面",
    "exp_stone": "岩板石材", "exp_office": "办公桌屏", "exp_outdoor": "户外藤编",
    "exp_lighting": "灯饰灯带",
}

# 品类轴：产品级品类 → 对应专家。**只放整装口径专家**（有机检整表级检查、
# 有整机拆解方法的那些）；件级材质专家（板式/五金/软体/玻璃/岩板/灯饰/办公）
# 由件级桶负责，不占品类轴。
#   · 沙发/床垫/功能椅：require_layers（沙发拆木架+海绵+面料；床垫拆面料+填充+支撑）
#   · 卫浴/门窗：require_layers（主体件+五金；框扇+五金）+ forbid_single_row
#   · 户外藤编：require_surface（户外金属必须热镀锌+户外粉末喷涂）
# ★ 本表只管**自动检测**（哪些品类的产品名/件名词可靠到能自动点亮）。
#   品类 → 专家的**解析**走 expert_of_category（13 个全覆盖）—— 勾选/兜底/件级
#   主体反推出的品类不在这张表里，也必须能渲染规则、跑机检。
_CATEGORY_AXIS = {
    "沙发":     "exp_sofa",
    "床垫":     "exp_mattress",
    "功能椅":   "exp_functional_chair",
    "卫浴":     "exp_sanitary",
    "门窗":     "exp_doorwin",
    "户外藤编": "exp_outdoor",
    # 办公桌屏：既是品类（整表口径：桌体/屏风/传动/线缆/柜体五段），
    # 也是件级桶（理线槽/电机/升降架这类办公专有件）—— 两条路径都留着，
    # 品类轴保证「产品名就叫办公桌」的图纸也吃得到办公专家口径。
    "办公桌屏": "exp_office",
}

# 品类 → 专家（**13 个全覆盖**，不区分它是检测轴还是件级路径）。
# ★ 2026-10-22（实测缺陷）：`_CATEGORY_AXIS` 只是**自动检测**轴（7 个整装品类），
#   此前却被当成「品类 → 专家」的唯一解析表 —— `_category_block` / `category_experts`
#   / `validate_buckets` 都查它，于是板式家居 / 五金 / 软体 / 玻璃镜面 / 岩板石材 /
#   灯饰灯带 **6 个专家的品类段永远渲染成空串、机检永远不跑**：
#   用户勾了「玻璃镜面专家」，日志里写了「品类专家 玻璃镜面」，提示词里一个字都没有
#   （静默失效，比报错更难发现）。检测与解析是两件事：
#     · 检测（classify_product）：只让产品级词可靠的 7 个整装品类参与，避免
#       「面板/台面」这类泛构件词把无关产品拖进品类口径（有回归用例守着）；
#     · 解析（本函数）：任何合法品类名都要能落到它的专家上，用户显式选择 / 兜底
#       默认 / 件级主体反推都能生效。
_EXPERT_BY_CATEGORY = {_cat: _sid for _sid, _cat in _EXPERT_CATEGORY.items()}


def expert_of_category(cat):
    """品类名 → 品类专家 id（13 个全覆盖）；未知品类返回空串。

    优先查检测轴（顺序稳定、语义清楚），再查专家反查表（覆盖件级 6 个）。"""
    _c = str(cat or "").strip()
    if not _c:
        return ""
    return _CATEGORY_AXIS.get(_c) or _EXPERT_BY_CATEGORY.get(_c) or ""

# 品类判定关键词 → 品类（产品级）。命中产品名/文件名/件名即点亮该品类轴。
# ★ 词源用各专家自己的 triggers（biz_skills._METHODS[*]["triggers"]，单一事实
#   来源），不在这里另抄一份 —— 抄了必然漂移（改技能词表忘了改这里 = 死专家复现）。
#   下方 _category_axis_words() 运行时从 biz_skills 取，保持同源。
#   ★ 2026-10-30：删除第二份兜底词表 _CATEGORY_FALLBACK_WORDS —— 取不到即告警，
#     不再静默用另一份词表（兜底词与专家词不一致 = 兜底触发时口径漂移）。

# 桶 → 优先复用的技能 id（biz_skills._METHODS 里已登录的）；
# 空串 = 用本模块 _KIND_RULES 的内置规则段（玻璃/管材暂无独立技能）。
_KIND_SKILL = {
    "panel":       "exp_panel",        # 板式家居专家（开料/封边/排钻）
    "metal":       "exp_hardware",     # 五金金属专家（钣金/型材/焊接）
    "hardware":    "exp_hardware",     # 五金标准件（外购不编工序）
    "upholstery":  "exp_upholstery",   # 软体软包专家（海绵/面料）
    "office":      "exp_office",       # 办公桌屏专家（桌体/屏风/传动/线缆，2026-10-20 新增桶）
    "glass":       "exp_glass",        # 玻璃镜面专家（2026-10-18 由内置规则段升级为正式技能）
    "stone":       "exp_stone",        # 岩板石材专家（2026-10-18 新增）
    "lighting":    "exp_lighting",     # 灯饰灯带专家（2026-10-18 新增）
    "other":       "",                 # 兜底：不加专属规则段
}

# 桶 → 专属规则段（仅在**没复用技能方法论**时用；复用了技能的由 _render_method 出）。
# ★ 2026-10-18：glass 桶已升级为正式技能 exp_glass，此处保留其规则段作为
#   「方法论渲染失败时的兜底」—— _kind_skill_text 取技能失败时不会让该桶变成空规则。
_KIND_RULES = {
    "glass": (
        "【玻璃品类规则】\n"
        "- 单位口径：用量按「m2」（长×宽）或「张」；配置写法 5+5 PVB / 6+6 / 8+8（钢化夹胶）、"
        "单玻 8mm/10mm/12mm；**厚度配置必须写进 spec**（程序靠它算重量与单价）。\n"
        "- 工序口径：钢化 / 夹胶 / 磨边 / 打孔是**工艺属性**，写进 spec 或 features；"
        "不要输出 processes（工序由系统规则库统一生成；玻璃是外购加工品，make_type 一律「外购」）。\n"
        "- 硬规则：玻璃名称里的尺寸（如 1200×800）是外形规格，填 spec 不要填 name；"
        "「银镜 / 镜面」按玻璃同口径；缺厚度配置的标「待补」，绝不臆造 5+5。\n"
        "- 配套必查：玻璃门的地弹簧/门夹/合页是外购件，漏列即成本整段消失。"
    ),
    "stone": (
        "【岩板石材品类规则】\n"
        "- 单位口径：台面/板件按「m2」或「张」（整板计价）；挡水/侧封按「m」。\n"
        "- 工序口径：开孔/磨边/倒角/拼角是**加工特征**，写进 spec 或 features；"
        "不要输出 processes（工序由系统规则库统一生成，规则没配会留缺口）。\n"
        "- 硬规则：厚度必须进 spec（岩板 12mm 主流，15mm 单价差 40%）；"
        "台下盆/水槽/灶具是外购件常被漏；挡水条/下翻边要单列。"
    ),
    "lighting": (
        "【灯饰灯带品类规则】\n"
        "- 单位口径：灯带按「m」（实际下料长度，不按「条」）；灯体/光源/开关插座按「个」。\n"
        "- 工序口径：光源/驱动/变压器/开关插座/线盒**一律外购**，不要编工序。\n"
        "- 硬规则：★ **强弱电必须分离** —— 灯带本体与电源/变压器**分行**（单价与寿命都不同）；"
        "灯带必给「灯珠型号+每米功率+色温+电压」，电压（12V/24V）决定能否共用电源。"
    ),
    "other": "",
}

# 关键词 → 桶（按序匹配，先具体后通用；命中 name/material/spec 任一处即入桶）。
# ★ 2026-10-18 新增 stone / lighting 两个桶（岩板石材、灯饰灯带），
#   插入位置遵循「越具体越靠前」：石材词必须在 panel 之前（岩板台面别落进板式桶）。
# ★ 2026-10-20 新增 office 桶（办公家具域）。插在 upholstery 之后、hardware 之前：
#   · 办公产品词（办公桌/工位/屏风…）必须先于 panel 的通用板件词（层板/抽屉…）——
#     办公桌的「桌面板」若先命中 panel 就照不到办公专家了；
#   · 办公系统件（理线槽/电机/控制器/脚杯…）必须先于 hardware 的通用标准件口径，
#     它们的规则在 exp_office（「最易漏的成本」专项），不在 exp_hardware。
_OFFICE_KWS = [
    # 产品级词：整个产品是办公家具（点亮域 + 直接入桶）
    "办公桌", "工位", "升降桌", "屏风", "文件柜", "会议桌", "洽谈桌",
    "培训桌", "前台", "班台", "职员桌", "更衣柜", "保密柜", "茶水柜",
    # 办公系统专有件：exp_office 方法论里点名「最易漏/核心贵」的件
    "理线槽", "走线槽", "穿线孔盖", "理线扣", "键盘托",
    "电机", "控制器", "升降架", "升降柱", "脚杯",
]
_KIND_KEYWORDS = [
    ("glass", ["玻璃", "钢化", "夹胶", "PVB", "银镜", "镜面", "磨砂玻璃", "长虹玻璃"]),
    ("stone", ["岩板", "石英石", "大理石", "花岗岩", "人造石", "微晶石", "UV板",
               "门槛石", "窗台石", "洗手台", "台盆", "背景墙",
               # ★ 2026-10-20 补：挡水/侧封/下翻——岩板台面配套，stone 方法论里本就
               #   「挡水条/下翻边要单列」，但关键词漏了 → 无材无规格时落进 other 桶，
               #   既不吃 stone 的 m²/开孔磨边规则，也可能整段漏计价。
               "挡水", "侧封", "下翻"]),
    ("lighting", ["灯带", "LED", "筒灯", "射灯", "灯轨", "光源", "灯罩", "吊灯",
                  "吸顶灯", "镜前灯", "调光器", "变压器", "开关面板", "插座面板", "线盒"]),
    ("upholstery", ["软包", "海绵", "面料", "皮革", "真皮", "PU革", "科技布", "绒布",
                    "靠垫", "座垫", "靠背棉", "扪皮", "塞棉", "公仔棉", "喷胶棉",
                    # ★ 2026-10-20 补：EVA/XPE 泡棉是软体填充，此前因材质词缺失被
                    #   make_type=外购 兜底误扫进 hardware（五金不外购标准件口径，错）。
                    "EVA", "泡棉", "XPE", "IXPE"]),
    ("office", _OFFICE_KWS),
    ("hardware", ["铰链", "滑轨", "拉手", "三合一", "连接件", "偏心轮", "木榫", "层板托",
                  "脚轮", "万向轮", "气压杆", "气撑", "底盘", "五星脚", "角码", "固定套",
                  "管塞", "管套", "脚套", "螺丝", "螺母", "垫圈", "膨胀螺栓", "轴承",
                  "销轴", "铆钉", "卡簧", "拉铆", "磁吸", "门吸", "导轨",
                  # ★ 2026-10-18 补：玻璃门/淋浴房核心五金（单件 200~600 元，最易整段漏）
                  "地弹簧", "门夹", "玻璃夹", "门铰", "闭门器", "门吸器",
                  # ★ 2026-10-20 补：橡胶/硅胶密封垫圈——外购、无本厂工序。此前名称无关键词
                  #   命中、材质空时，被 generic 三维规格（如 56x20x2）扫进 panel，
                  #   白白吃一套「开料/封边」板件规则（橡胶垫片2 实踩）。密封件归 hardware
                  #   （外购不编工序）口径正确，且 hardware 在 panel 之前匹配，先行拦下。
                  "橡胶", "硅胶", "垫片", "胶垫", "胶圈", "密封", "密封圈", "防水圈"]),
    ("metal", ["不锈钢", "冷轧", "镀锌", "Q235", "SPCC", "SUS", "铝合金", "铝型材",
               "角钢", "槽钢", "方钢", "扁钢", "工字钢", "方管", "圆管", "钢管",
               "钣金", "机架", "柜架", "支架", "龙骨", "托架", "焊接", "立柱",
               "扶手管", "圆棒", "螺杆", "丝杆", "销轴", "下料"]),
    # ★ 「岩板」「台面」已上移到 stone 桶（岩板不是板式板材，是烧结板外购件）；
    #   「亚克力」仍留 panel（亚克力板在家具里常当饰面板，按板材开料）。
    ("panel", ["刨花板", "颗粒板", "中纤板", "密度板", "多层板", "胶合板", "生态板",
               "欧松板", "OSB", "指接板", "实木", "饰面", "亚克力", "烤漆板",
               "层板", "侧板", "顶板", "底板", "背板", "门板", "抽屉", "柜体",
               "隔板", "见光板", "楣板", "踢脚板", "芯板", "围板"]),
]

# 桶的展示/装配顺序（**语义顺序**，不是关键词声明顺序）。
#   ★ 为什么单独声明：关键词表的顺序表达的是「匹配优先级」（越具体越靠前，
#     先命中先入桶），而这里的顺序表达的是**提示词装配顺序**——决定读者/模型
#     先看到哪条规则。早先误以为两者可以派生（把 _KIND_KEYWORDS 顺序直接拿来用），
#     结果 hardware 排到了 panel 前面，装配顺序被悄悄改掉 —— 属静默的行为回归。
#     两者语义不同，就该分开声明。
#   顺序含义：先大类后细类（先说"这是金属件"再给具体品类细则），
#     other 恒在最后兜底。
#   ★ 2026-10-20：office 插在 metal 之前——办公家具是「系统级」品类（桌体/屏风/
#     传动/线缆一把抓），它的规则段要盖在通用 metal/panel 细则之前读；
#     panel 仍早于 hardware（既有防呆约束，见 tests/test_skill_v2.py）。
_KIND_ORDER = ["glass", "stone", "lighting", "upholstery", "office",
               "metal", "panel", "hardware", "other"]

# ★ 2026-10-22：桶 → 中文名（低置信复核弹窗等用户界面用；内部判定/JSONL 标注仍用英文桶名）。
#   用户口径：「英文让用户无法选择」。命名与 _KIND_SKILL 注释保持一致。
_KIND_CN = {
    "glass":      "玻璃镜面",
    "stone":      "岩板石材",
    "lighting":   "灯饰灯带",
    "upholstery": "软体软包",
    "office":     "办公桌屏",
    "metal":      "金属钣金",
    "panel":      "板式",
    "hardware":   "五金标准件",
    "other":      "其他",
}

# 防呆：顺序表必须覆盖关键词表里的每个桶（漏一个 = 该桶分类出来但永不出现在摘要/装配里）
assert set(_KIND_ORDER) == {k for k, _ in _KIND_KEYWORDS} | {"other"}, \
    "_KIND_ORDER 与 _KIND_KEYWORDS 不同步（新增桶后忘记更新顺序表？）"
assert set(_KIND_CN) == set(_KIND_ORDER), \
    "_KIND_CN 与 _KIND_ORDER 不同步（新增桶后漏中文名？）"

# 双轴消解用的「桶角色」划分（2026-10-20，修复 docs/技能部件分配算法分析.html §3 缺陷5：
#   80% 件数阈值对真实场景过严 —— 真实玻璃隔断必有铝合金框 + 地弹簧，glass 只占 1/3，
#   消解永不触发，产品名里的「屏风」仍把整图拖进办公家具口径）。
#   · 强材质桶（主体信号）：玻璃 / 岩板石材 / 灯饰 —— 出现即说明「这产品是什么面」；
#   · 框架配套桶（从属信号）：金属 / 五金 —— 玻璃隔断必配铝框 + 地弹簧，它们是玻璃的
#     配套件，不构成另一个品类，不能因为它们件数多就说「这张图不是玻璃」；
#   · 其余桶（panel / upholstery / office …）视为「另一个主体」—— 办公桌上放一块玻璃面
#     属于 panel/office 桶，此时绝不能把办公桌屏撤掉。
_STRONG_MATERIAL = ("glass", "stone", "lighting")
_FRAME_ONLY = {"metal", "hardware"}

# spec 形态 → 桶（名称/材质没命中时的第二判据；机械 CAD 家具/栏杆图纸的高频形态）。
# ★ 2026-10-18：新增 stone（岩板规格：12mm 板 + 尺寸）、lighting（灯带/光源规格）。
_SPEC_RULES = [
    # 玻璃配置：5+5 / 6+6 / 5+0.76+5 / 8mm 单玻
    ("glass", re.compile(r"\d\s*\+\s*\d+(?:\.\d+)?\s*\+?\s*\d*(?:\.\d+)?\s*(?:PVB|pvb)?"
                         r"|\b\d{1,2}\s*mm\s*(?:单玻|钢化|透明)", re.I)),
    # 岩板/石材：12mm / 20mm 板厚 + 尺寸（800*2200 之类，且材质已判为石材）
    ("stone", re.compile(r"\b(?:6|9|12|15|18|20)\s*mm\s*(?:岩板|石英石|大理石|花岗岩|人造石)"
                         r"|\b\d{1,3}\s*(?:×|x|X|\*)\s*\d{3,4}\s*(?:×|x|X|\*)?\s*\d{1,3}\s*mm\s*(?:岩板|石材|石英石)",
                         re.I)),
    # 灯带/光源：5050 / 3528 / 14W/m / 12V / 色温
    ("lighting", re.compile(r"\b(?:5050|3528|2835|COB)\b|\b\d{1,2}\s*W\s*/\s*m\b"
                            r"|\b\d{4}\s*K\b|\b(?:12|24|48)\s*V\b", re.I)),
    # 钣金条料：25*12.5*0.9t*2709L（带 t 板厚 + L 长度）
    ("metal", re.compile(r"\d+(?:\.\d+)?\s*[xX*×]\s*\d+(?:\.\d+)?\s*[xX*×]\s*"
                         r"\d+(?:\.\d+)?\s*[tT]\s*[xX*×]\s*\d+(?:\.\d+)?\s*[Ll]\b")),
    # 管材：Ø50*1.5 / D25*2 / Φ32*1.5*1200
    ("metal", re.compile(r"[Ø∅ΦD]\s*\d+(?:\.\d+)?\s*[xX*×]\s*\d+(?:\.\d+)?"
                         r"(?:\s*[xX*×]\s*\d+(?:\.\d+)?\s*[LlMm]?)?", re.I)),
    # 标准件号：M6 / M12*50 / DIN7991 / GB5781 / 6003-2RS
    ("hardware", re.compile(r"\bM\d{1,2}(?:[xX*×]\d+(?:\.\d+)?)?\b"
                            r"|\b(?:DIN|GB|ISO|ANSI|JIS|BS)\s*\d+", re.I)),
    # 板件三维：600*8.0 / 18mm 板 / 长×宽×厚
    ("panel", re.compile(r"\d+(?:\.\d+)?\s*(?:mm)?\s*[xX*×]\s*\d+(?:\.\d+)?\s*(?:mm)?\s*"
                         r"[xX*×]\s*\d+(?:\.\d+)?\s*(?:mm)?\b")),
]


# 材质牌号 → 桶（材质字段专用判据）。
# ★ 2026-10-20：A项目夹具实证 —— 316L 连接板 spec=120x60x3 此前被 panel 的
#   generic 三维规格形态扫进板式桶，吃「开料/封边」口径还被「禁焊接」机检误伤。
#   根因：金属牌号在材质字段里（316L/304/SUS304/6063…），名称与现有关键词表
#   都照不到（表里有「不锈钢」但图纸写的是「316L」），而 spec 形态对金属板和
#   板式板**完全一样**（都是 长×宽×厚）→ 只能靠材质字段区分。
#   判据放在**关键词之后、spec 形态之前**：材质是比规格形态更硬的证据。
_MATERIAL_RULES = [
    # 不锈钢牌号（304/316/… 可带 L 后缀与 SUS 前缀）
    ("metal", re.compile(r"^(?:SUS)?\s*(?:201|202|304|304L|316|316L|317|410|420|430)"
                         r"(?:\s*[/＋+]?\s*\d+\s*)?$", re.I)),
    # 铝合金牌号
    ("metal", re.compile(r"^(?:6061|6063|6082|7075|5052|5083)(?:\s*[-–]?\s*\w+)?$", re.I)),
    # 碳钢/低合金牌号（Q235/Q345/SPCC/SGCC…）
    ("metal", re.compile(r"^(?:Q\d{3}|SPCC|SGCC|SAE\s*\d+|A3|Q235B|Q345B)"
                         r"(?:\s*[/＋+]\s*\d+)?$", re.I)),
]


def _field(item, *keys):
    """从候选件 dict 里按优先级取第一个非空字段（兼容中英文键名）。"""
    if not isinstance(item, dict):
        return ""
    for k in keys:
        v = item.get(k)
        if v:
            return str(v)
    return ""


# ============ 1b. 产品级品类轴（13 专家可达性的第二条路径）============

def _category_axis_words():
    """品类 → 判定关键词。**词源 = 各专家自己的 triggers**（biz_skills 单一事实来源）。

    为什么运行时取而不是抄一份常量：抄的必然漂移 —— 改了专家词表忘了改这里，
    那个专家就又变成死专家（能选能看、调度永远选不中），且不报错。
    ★ 2026-10-30：技能库导入失败/取不到时**返回空 + 告警日志**，不静默回落到
    第二份词表（曾删掉的 _CATEGORY_FALLBACK_WORDS —— 其词与专家词不一致，
    兜底触发时品类判定口径就漂了，且无日志可查）。
    """
    words = {}
    try:
        from business_logic import biz_skills as _SK
        for _cat, _sid in _CATEGORY_AXIS.items():
            _m = (_SK._METHODS or {}).get(_sid) or {}
            _w = [str(x) for x in (_m.get("triggers") or []) if str(x).strip()]
            if _w:
                words[_cat] = _w
    except Exception as _e:                                        # noqa: BLE001
        try:
            print("[技能调度] 品类词表读取失败（%s: %s）→ 品类轴暂空，按件级规则判定"
                  % (type(_e).__name__, str(_e)[:120]))
        except Exception:                                          # noqa: BLE001
            pass
        return {}
    missing = [c for c in _CATEGORY_AXIS if not words.get(c)]
    if missing:
        try:
            print("[技能调度] 品类轴缺少关键词（%s 未取到 triggers）→ 这些品类按件级规则判定"
                  % ", ".join(missing))
        except Exception:                                          # noqa: BLE001
            pass
    return words


def _is_generic_code(word):
    """该材料词是否是**无品类语义的通用牌号/代码**（不能作品类判定信号）。

    典型：316 / 316L / 304 / 7075 / 6063（金属牌号）、UPVC / CPL（可出现在
    多种构件上）、纯数字。它们指向「什么材料」不指向「什么品类」——
    A项目的 316L 不锈钢夹具件若因「316」被判成户外藤编，就是这个坑。
    判据：词形本身是牌号样式（纯数字 / 数字+可选L / 字母数字代码），
    且不含品类语义（品类语义靠汉字/多音节词承载）。"""
    w = str(word or "").strip()
    if not w:
        return True
    if w.isdigit():                                   # 纯数字（304/316/7075…）
        return True
    if re.match(r"^\d{3}[A-Z]?$", w, re.I):           # 316L / 304L
        return True
    if re.match(r"^[A-Z]{2,6}$", w):                  # UPVC / CPL / PE 一类代码
        return True
    if re.match(r"^(?:SUS)?\d{3}[A-Z]?$", w, re.I):  # SUS304
        return True
    # 中文+牌号组合（不锈钢304 / 铝合金6063 / 碳钢Q235）—— 前缀是通用材料名，
    # 后缀是牌号，整体仍无品类语义。
    if re.match(r"^(?:不锈钢|铝合金|碳钢|钛合金|锌合金|球铁|铸铁)"
                r"\s*[-–]?\s*(?:SUS)?\d{2,4}[A-Z]?$", w, re.I):
        return True
    if re.match(r"^Q\d{3}[A-Z]?$", w, re.I):            # Q235 / Q345B
        return True
    # 通用构件词：家具里到处都有的部件名，不指向任何品类。
    # 「台面」是典型 —— 卫浴材料表有它、石材材料表没写它，于是「专属」算法
    # 把它判成卫浴专属，结果「岩板台面」被判成卫浴（实测误召）。
    # 但岩板/石英石/人造石/大理石这些台面材质词在石材表里也有 → 真专属。
    if w in ("台面", "面板", "底板", "侧板", "背板", "顶板", "门板", "层板",
             "抽屉", "隔板", "围板", "踢脚板", "楣板", "芯板", "饰面",
             "框架", "支架", "配件", "组件", "部件", "总成", "底座", "立柱",
             "横梁", "加强筋", "加强板", "连接件", "安装件"):
        return True
    return False


def _category_exclusive_materials():
    """品类 → **该品类专属**的材料词（别的专家材料表里没有的）。

    为什么要有这一层：兄弟件识别只靠 triggers 不够 —— 「沙发脚」是沙发专家的
    材料词但不在 triggers 里（triggers 收的是成品名）。而「海绵/多层板/五金」
    这类材料是**多专家共用**的，光看材料会把沙发/床垫/功能椅互相误召
    （三者的填充层都是海绵）。
    专属词 = 本专家材料词 − 其他所有专家材料词，天然无歧义：
      沙发脚（沙发）· 袋装弹簧/椰棕（床垫）· 气压杆/托盘（功能椅）
      · 陶瓷/马桶（卫浴）· 断桥/执手/毛条（门窗）· 防腐木/PE仿藤（户外）
    但「专属」不等于「有品类语义」：户外材料表里的裸牌号 316 / 7075 /
    不锈钢304 是**通用金属牌号**（316L 夹具件、7075 铝件照样命中）——它们在别的
    专家表里没出现只是因为别人写得全，不是因为它们指向户外。拿它们当品类
    信号会把任何不锈钢件都判成户外（实测 A项目 316L 立柱板被误召户外）。
    故再过滤一层：**纯牌号/无品类语义的词**不参与品类判定。
    运行时算，不抄常量（抄的必然漂移，同上）。"""
    out = {}
    try:
        from business_logic import biz_skills as _SK
        _all = {}
        for _sid, _m in (_SK._METHODS or {}).items():
            _all[_sid] = set(str(x) for x in (_m.get("materials") or []) if str(x).strip())
        for _cat, _sid in _CATEGORY_AXIS.items():
            _own = set(_all.get(_sid) or ())
            if not _own:
                continue
            _others = set()
            for _osid, _oms in _all.items():
                if _osid != _sid:
                    _others |= _oms
            _excl = sorted(w for w in (_own - _others) if not _is_generic_code(w))
            if _excl:
                out[_cat] = _excl
    except Exception:                                         # noqa: BLE001
        out = {}
    return out


def category_from_buckets(buckets):
    """件级主体 → 产品品类（自动检测无信号时的**确定性**兜底判据）。

    为什么需要：检测轴只认「产品级词」（沙发/卫浴/门窗…），而真实图纸的产品名
    经常是图号/英文/「双板立柱」这类词，7 个整装品类一个都不命中 → 调用方只能
    硬兜底板式家居。实测「双板立柱」（5 行全是 metal）被贴成板式家居，整段
    规则和机检口径都错。

    算法（与 classify_product 的双轴消解同一口径，只在**主体唯一**时才给结论）：
      ① 按**专家**聚合件数（metal 与 hardware 都 → exp_hardware，不能各算一半：
         001 图纸 metal 28 + hardware 8 = 36/38，按桶算 73.7% 不到阈值，按专家
         算 94.7% 就是五金主体）；
      ② 强材质桶（glass/stone/lighting）存在且其余桶全是框架配套（metal/hardware）
         → 该材质即主体（玻璃隔断 1/3 玻璃 + 铝框 + 地弹簧也算玻璃）；
      ③ 否则要求单一专家 ≥80% 件数；
      ④ 多主体（沙发=软体+板式+五金）→ 返回空串，绝不瞎贴标签。
    返回品类名（与 _EXPERT_CATEGORY 的值逐字相同）；无法判定返回空串。"""
    _doms = {}
    for _k, _v in (buckets or {}).items():
        if not _v or _k == "other":
            continue
        _sid = _KIND_SKILL.get(_k) or ""
        if not _sid:
            continue
        _doms[_k] = len(_v)
    if not _doms:
        return ""
    _others = set(_doms) - set(_STRONG_MATERIAL)
    _cands = [k for k in _doms if k in _STRONG_MATERIAL and _others <= _FRAME_ONLY]
    _kind = ""
    if _cands:
        _kind = max(_cands, key=lambda k: _doms[k])
    else:
        _by_exp = {}
        for _k, _n in _doms.items():
            _sid = _KIND_SKILL.get(_k) or ""
            _by_exp[_sid] = _by_exp.get(_sid, 0) + _n
        _tot = sum(_doms.values())
        _top_sid, _top_n = max(_by_exp.items(), key=lambda kv: kv[1])
        if _tot and _top_n >= _tot * 0.8:
            _kind = next((k for k in _doms if _KIND_SKILL.get(k) == _top_sid), "")
    if not _kind:
        return ""
    return _EXPERT_CATEGORY.get(_KIND_SKILL.get(_kind) or "", "")


def classify_product(items, product_name="", buckets=None):
    """产品级归类 → (categories, detail)。

    回答「这产品是什么」，与 classify_items 回答的「这件归谁」正交：
      · classify_items  → 件级材质桶（开料封边 / 激光切割 / 外购不编工序…）
      · classify_product → 产品级品类（沙发 / 卫浴 / 门窗…），这些品类专家带
        整表级机检（require_layers「必须拆成木架+海绵+面料」、forbid_single_row
        「不许只拆出一行成品」），件级桶装不下这些检查。

    判定信号（按权重从高到低）：
      ① 产品名/文件名命中品类词（产品名是最强信号 —— 用户上传的图就叫这个名）
      ② 候选件名/材质命中品类词（兄弟件暴露产品属性：出现「沙发脚」→ 沙发）
      ③ 品类专属材料词（跨品类无歧义的件：袋装弹簧→床垫、陶瓷台盆→卫浴）

    ★ buckets 参数（可选）：传入 classify_items 的结果做**双轴一致性消解**。
      两轴独立判定会打架：产品名「玻璃隔断 屏风」里的「屏风」命中办公品类，
      但件级桶已明确判成 glass（玻璃是**强材质证据**）→ 此时以件级为准，撤掉
      办公品类。同理「岩板台面」里的「台面」命中卫浴，而件级是 stone（岩板）
      → 撤掉卫浴。反过来件级是 other（无材质信号）时保留品类判定。
      不传 buckets 则只做单轴判定（纯产品名场景）。
    返回 (品类列表, 可读说明)。品类列表已去重且按轴内声明序稳定输出。
    """
    _words = _category_axis_words()
    _excl = _category_exclusive_materials()
    _cats, _why, _drop = [], {}, []
    _pn = str(product_name or "")
    # 英文品类词大小写不敏感：真实文件名/产品名常写 Title Case
    # （「Module Sofa-Seat module」「Sofa」），旧逻辑 "sofa" in "Sofa" 为 False →
    # 语料里唯一一个沙发图册被判成未命中、落板式家居默认。中文不受影响。
    _pn_ci = _pn.casefold()

    def _ci(_x):
        return str(_x or "").casefold()

    # ★ 2026-10-29 柜类关键词集：压制部件名里偶然命中的门窗品类。
    #   判定信号（优先级从高到低）：
    #     ① 产品名/文件名命中柜关键词 → 直接判柜（如"X柜单"/"XX衣柜"）
    #     ② 60%+ 的部件名都是柜板件词（门板/侧板/背板/层板/顶板/底板/见光板...）
    #        → 即使文件名没写"柜"也判柜（整装图纸订单/WPDZ-2022-12.28 实证）
    _CABINET_KW = {"柜", "衣柜", "书柜", "酒柜", "鞋柜", "橱柜", "餐边柜",
                   "电视柜", "床头柜", "斗柜", "榻榻米", "餐边柜", "阳台柜",
                   "门厅柜", "玄关柜", "浴室柜"}
    _CABINET_PARTS_KW = {"门板", "侧板", "顶板", "底板", "背板", "层板", "立板",
                         "见光板", "开放柜顶板", "开放柜底板", "开放柜侧板",
                         "开放柜背板", "踢脚立板"}
    _pn_has_cabinet = any(kw in _pn for kw in _CABINET_KW)
    # ② 部件级柜信号
    _all_parts = [(_field(x, "name", "名称") or "") for x in (items or []) if isinstance(x, dict)]
    _cabinet_part_hits = sum(1 for n in _all_parts if any(kw in n for kw in _CABINET_PARTS_KW))
    _total_parts = len(_all_parts)
    _parts_say_cabinet = (_total_parts >= 5
                          and _cabinet_part_hits >= _total_parts * 0.5)  # ≥50% 是柜板件
    for _cat in _CATEGORY_AXIS:
        _hit = ""
        for _w in _words.get(_cat) or []:
            if _w and (_ci(_w) in _pn_ci):
                _hit = "产品名命中「%s」" % _w
                break
        if not _hit:
            for _it in (items or []):
                if not isinstance(_it, dict):
                    continue
                _nm = _field(_it, "name", "名称")
                _blob = " ".join(x for x in (_nm,
                                            _field(_it, "material", "material_name",
                                                   "材质", "材料")) if x)
                _blob_ci = _ci(_blob)
                for _w in _words.get(_cat) or []:
                    if _w and (_ci(_w) in _blob_ci):
                        _hit = "件名/材质命中「%s」（%s）" % (_w, _nm or "?")
                        break
                if not _hit:
                    # 专属材料词：只在本品类成立，跨品类无歧义。
                    # ★ 2026-10-22（K03 语料实证）：只认**件名**里的词，不认材质字段。
                    #   专属词是「本专家材料表 − 其他专家材料表」算出来的，木种/饰面
                    #   这类词会靠「别人恰好没写」变成假专属 —— 门窗表里有胡桃木/橡木，
                    #   于是 K03 餐边柜的「小抽屉滑轨（材质=胡桃木）」把整张图判成门窗，
                    #   给柜体塞进门窗整机口径（静默错规则，比不装规则更糟）。
                    #   专属词要表达的是「这件是什么」（沙发脚/袋装弹簧/马桶/执手），
                    #   不是「这件用什么材料」→ 必须在**名称**里出现才算。
                    for _w in _excl.get(_cat) or []:
                        if _w and (_ci(_w) in _ci(_nm)):
                            _hit = "件名含本品类专属件「%s」（%s）" % (_w, _nm or "?")
                            break
                if _hit:
                    break
        if _hit:
            _cats.append(_cat)
            _why[_cat] = _hit
    # ---- 柜类 vs 门窗冲突消解 ----
    # 柜门面板 AI 推理时也常被叫「门扇」/「门套」，导致柜单被误判为门窗。
    # 压制条件：产品名命中柜关键词 **或** ≥50% 部件是柜板件词。
    _is_cabinet_like = _pn_has_cabinet or _parts_say_cabinet
    if _is_cabinet_like and "门窗" in _cats:
        _cats.remove("门窗")
        _why["门窗"] += "（冲突压制：产品名/部件命中柜类 → 归板式家居）"
    # ---- 双轴一致性消解：件级材质证据优先于产品名里的泛词 ----
    # 品类词表里混着「屏风」（办公）/「台面」（卫浴）这类**泛用构件词** ——
    # 它们在别的品类里也真实存在（玻璃隔断也是屏风、岩板台面也是台面）。
    # 而件级桶给出的 glass/stone 是**强材质证据**（图上确实写的是玻璃/岩板）。
    # 两者冲突时以材质为准：撤掉被推翻的品类，避免给玻璃隔断装一整套办公
    # 家具规则（桌体/升降系统/理线槽 —— 与这张图毫无关系，纯浪费 token 且
    # 会把模型带偏）。
    #
    # ★ 但「构成关系」不算冲突：卫浴柜的石质台面（件级 stone）不否定它是
    #   卫浴产品（卫浴专家自己就管台面/盆）；岩板茶几同理。真正冲突的是
    #   **整件主体**就是那个材质（整张图全是玻璃 → 不是屏风办公桌）。
    #   故只有当件级桶的**全部件**都落在同一材质桶时才算冲突。
    if buckets:
        _doms = {k: len(v) for k, v in buckets.items() if v and k != "other"}
        _tot = sum(_doms.values())
        # 冲突成立的条件：**主体材质唯一**。判定分两路（加权仲裁，修复缺陷5）：
        #   A. 强材质桶（glass/stone/lighting）存在，且其余非空桶**全是框架配套**
        #      （metal/hardware）→ 该材质即主体。玻璃隔断必配铝框+地弹簧，glass
        #      只占 1/3 件也能判定为主体，不再被产品名里的「屏风」泛词拖进办公口径。
        #      办公桌带玻璃面板时其余桶含 panel/office（另一个主体）→ 不触发，办公桌屏保留。
        #   B. 兼容老规则：整图单桶，或主材质桶绝对多数（≥80%）。
        _mono_kind = ""
        if _tot:
            _others = set(_doms) - set(_STRONG_MATERIAL)
            _cands = [k for k in _doms
                      if k in _STRONG_MATERIAL and _others <= _FRAME_ONLY]
            if _cands:
                _mono_kind = max(_cands, key=lambda k: _doms[k])
            elif len(_doms) == 1:
                _mono_kind = list(_doms)[0]
            else:
                _top = max(_doms.items(), key=lambda kv: kv[1])
                if _top[1] >= _tot * 0.8 and _top[0] in _STRONG_MATERIAL:
                    _mono_kind = _top[0]
        if _mono_kind in _STRONG_MATERIAL:
            _CONF = {"办公桌屏": {"glass", "stone", "lighting"},   # 整图是玻璃/岩板 → 不是屏风办公桌
                     "卫浴": {"glass"},                             # 整图是玻璃 → 不是陶瓷卫浴
                     "门窗": {"glass"},                             # 整图是玻璃 → 不是框扇门窗
                     "沙发": set(), "床垫": set(), "功能椅": set(),
                     "户外藤编": {"stone", "glass"}}
            _drop = []
            for _c in list(_cats):
                _bad = _CONF.get(_c, set())
                if _mono_kind in _bad:
                    _drop.append(_c)
            for _c in _drop:
                _cats.remove(_c)
                _why.pop(_c, None)
                _why.setdefault(_c, "与件级材质证据（%s）冲突 → 撤掉" % _mono_kind)
    _detail = "；".join("%s（%s）" % (c, _why.get(c) or "") for c in _cats) or "未命中品类"
    if _drop:
        _detail += "；已撤掉冲突品类：" + "、".join(_drop)
    return _cats, _detail


def category_experts(categories):
    """品类列表 → 专家 id 列表（含**强制搭档**，保持轴内声明序，去重）。

    ★ 为什么展开强制搭档：用户口径是「能调度到准确那个专家判断处理」——
      判沙发不是"派给沙发专家一个人"，而是"按沙发专家的方法论 + 它必带的
      搭档专家"一起判。技能库早已把这条关系写进 _REQUIRED：
        沙发 → 软体(海绵/面料) + 板式(木架) + 五金(沙发脚)
        卫浴/门窗/功能椅/办公桌屏 → 五金
        床垫 → 软体
      搭档的机检（标准件不得编工序等）不展开就等于没生效。
    展开逻辑复用 biz_skills.expand_required（传递闭包，单一事实来源）。"""
    out = []
    for _cat in (categories or []):
        _sid = expert_of_category(_cat)
        if not _sid:
            continue
        try:
            from business_logic import biz_skills as _SK
            _ids, _added = _SK.expand_required([_sid])
        except Exception:                                     # noqa: BLE001
            _ids = [_sid]
        for _x in _ids:
            if _x not in out:
                out.append(_x)
    return out


def _category_block(cat):
    """品类 → 整机拆解规则段（渲染该品类专家**及其强制搭档**的方法论）。

    渲染顺序：主专家在前（它定义「这个产品该拆成哪几层」），搭档在后
    （各自定义「这类件按什么单位/工序算」）—— 与 biz_skills.compose_prompt
    的 _domain_parts 顺序一致（显式 domain_block → method → 其余）。"""
    _sid = expert_of_category(cat)
    if not _sid:
        return ""
    try:
        from business_logic import biz_skills as _SK
        _ids = category_experts([cat])
        _txts = []
        for _x in _ids:
            _s = _SK.get_skill(_x) or {}
            _m = _s.get("method") or {}
            if not (_m.get("goal") or _m.get("steps")):
                continue
            _t = _SK._render_method(_m)
            if not _t:
                continue
            _tag = "品类专家「%s」" % (_s.get("name") or _x)
            if _x != _sid:
                _tag = "强制搭档「%s」" % (_s.get("name") or _x)
            _txts.append("── %s ──\n%s" % (_tag, _t))
        if _txts:
            return "【%s整机拆解口径】\n%s" % (cat, "\n\n".join(_txts))
    except Exception:                                         # noqa: BLE001
        pass
    return ""


def assert_experts_reachable():
    """防呆：13 个品类专家必须**每一个**都有代码路径可达。

    可达路径有二：① 件级桶（_KIND_SKILL 有映射）② 产品级品类轴（_CATEGORY_AXIS）。
    两个加起来必须覆盖全部 13 个 —— 漏一个 = 那个专家是死专家（卡页能选、调度
    永远选不中，用户会以为「选了就生效」）。这属于静默失效，只能靠断言守。"""
    _reach = set(v for v in _KIND_SKILL.values() if v)
    _reach |= set(_CATEGORY_AXIS.values())
    _miss = sorted(set(_EXPERT_CATEGORY) - _reach)
    assert not _miss, "有品类专家在调度层不可达（死专家）：%s" % _miss
    # 品类 → 专家解析必须覆盖 13 个（品类段渲染 / 整表机检 / 用户选择都走这一层）
    _noexp = sorted(_cat for _cat in _EXPERT_BY_CATEGORY if not expert_of_category(_cat))
    assert not _noexp, "有品类解析不到专家（品类段会渲染成空串）：%s" % _noexp
    return True


def classify_item(item):
    """单件分类 → (kind, reason)。kind ∈ _KIND_ORDER（见 _KIND_KEYWORDS 声明序）。

    reason 写「凭什么进这个桶」（日志可解释、可回查），绝不静默。
    判定序（2026-10-20 修订，修复「泛构件词 + 金属牌号」错判，详见
    docs/技能部件分配算法分析.html §3 缺陷1 / §5 P0）：

    ① 先抽**材质牌号**证据（316L/304/Q235/6063…）。金属牌号是**最硬证据**，
       直接决定 metal 口径——金属板与板式板的规格语法完全一致（都 长×宽×厚），
       只能靠材质字段牌号区分，少了这步 316L 连接板会落进板式桶吃「开料/封边」
       还被「禁焊接」机检误伤（A项目夹具实证踩坑）。
    ② 再抽名称/材质**关键词**，但泛构件词（层板/侧板/门板/底板…）只作弱信号：
       当关键词命中 panel 桶、而材质牌号已指向 metal 时，以材质牌号为准
       （金属牌号 > 泛构件词），纠正「层板+304 → panel」这类错判。
       名称里的 office/glass/stone/lighting/upholstery 等**产品域词**命中时，
       即便材质是金属牌号也以产品域词为准（屏风铝合金框架仍是办公屏风，
       不是裸金属件）—— 金属牌号不得越界推翻非金属品类判定。
    ③ spec 形态（图上写着的规格语法）仅作补充判据。
    ④ make_type 兜底（外购且无任何加工特征 → hardware/other）。"""
    name = _field(item, "name", "名称")
    mat = _field(item, "material", "material_name", "材质", "材料")
    spec = _field(item, "spec", "spec_note", "规格", "尺寸")
    blob = " ".join(x for x in (name, mat) if x)

    # ① 材质牌号（最硬证据，先抽；命中即记 metal，但不立即短路——要与关键词协调）
    mat_kind = None
    if mat:
        for kind, rx in _MATERIAL_RULES:
            if rx.match(mat.strip()):
                mat_kind = kind          # 当前仅 metal，扩展时同理
                break

    # ② 名称/材质关键词（产品域词优先；泛构件词可被金属牌号推翻）
    kw_kind, kw_w = None, None
    for kind, kws in _KIND_KEYWORDS:
        for w in kws:
            if w in blob:
                kw_kind, kw_w = kind, w
                break
        if kw_kind:
            break

    # —— 协调：金属牌号 vs 泛构件词（核心修复）——
    # 仅当「材质牌号指向 metal」且「关键词命中 panel」时，金属牌号胜出；
    # 其余情形（产品域词办公/玻璃/岩板/灯饰/软体命中，或五金标准件命中）一律
    # 以关键词为准，金属牌号不越界。
    if mat_kind == "metal" and kw_kind == "panel":
        return "metal", "材质牌号「%s」优先于泛构件词「%s」→ 金属口径" % (mat.strip(), kw_w)
    if kw_kind:
        return kw_kind, "名称/材质命中「%s」" % kw_w
    if mat_kind:
        return mat_kind, "材质牌号「%s」→ %s 口径" % (mat.strip(), mat_kind)

    # ③ spec 形态
    if spec:
        for kind, rx in _SPEC_RULES:
            if rx.search(spec):
                return kind, "规格形态「%s」命中%s特征" % (spec[:24], kind)
    # ④ make_type 兜底
    mk = _field(item, "make_type", "自制/外购")
    if mk == "外购" and not _field(item, "processes", "procs", "工序"):
        return "hardware", "外购件且无工序 → 按五金标准件口径"
    return "other", "未命中任何品类特征 → 兜底桶"


def classify_items(items):
    """批量分类 → {kind: [items]}（只装非空桶；保持入序，确定性）。

    单件分类异常不影响整批（坏行进 other 桶并在 reason 里说明）。"""
    buckets = {}
    for it in (items or []):
        try:
            kind, _ = classify_item(it)
        except Exception:                                # noqa: BLE001
            kind = "other"
        if not isinstance(it, dict):
            continue
        buckets.setdefault(kind, []).append(it)
    return buckets


def dispatch_summary(buckets):
    """一行人类可读的调度摘要（日志/界面展示用）。"""
    if not buckets:
        return "无候选件"
    order = [k for k in _KIND_ORDER if k in buckets]
    order += [k for k in buckets if k not in order]
    return "、".join("%s %d 件" % (k, len(buckets[k])) for k in order)


# ============ 2. 提示词分派：只装配「实际出现的品类」============

def _kind_block(kind):
    """桶 → 专属规则段。优先复用 biz_skills 已登录技能的方法论（单一事实来源），
    没有对应技能才用 _KIND_RULES 内置段。"""
    sid = _KIND_SKILL.get(kind) or ""
    if sid:
        try:
            from business_logic import biz_skills as _SK
            s = _SK.get_skill(sid)
            m = (s or {}).get("method") or {}
            if m.get("goal") or m.get("steps"):
                txt = _SK._render_method(m)
                if txt:
                    return "【%s · 调度规则（来自技能「%s」）】\n%s" % (
                        kind, s.get("name") or sid, txt)
        except Exception:                                     # noqa: BLE001
            pass
    return _KIND_RULES.get(kind) or ""


def dispatch_prompt(base_prompt, buckets, only_kinds=None, categories=None):
    """把「实际出现的品类」专属规则段装配到基础提示词末尾 → 新 prompt。

    - base_prompt：调用方的基础提示词（含开头 / 匹配口径 / 输出格式）。
    - buckets：classify_items 的结果；空桶的品类绝不进 prompt（省 token、免互斥）。
    - only_kinds：只装配这些桶（调试/灰度用）；None = 全部非空桶。
    - categories：classify_product 返回的产品级品类（沙发/卫浴/门窗…）。
      这些品类专家带**整表级**机检（必须拆成木架+海绵+面料、不许只拆一行成品），
      其规则段是「怎么拆这个产品」的顶层口径，必须与件级材质口径同时在场。
    返回 (prompt, [装配的桶])。"""
    kinds = [k for k in _KIND_ORDER if k in (buckets or {})]
    if only_kinds is not None:
        _ok = {str(k) for k in only_kinds}
        kinds = [k for k in kinds if k in _ok]
    blocks_all = [(k, _kind_block(k)) for k in kinds]
    blocks_all = [(k, b) for k, b in blocks_all if b]
    cats = list(categories or [])
    if not buckets and not cats:
        return base_prompt, []
    if not blocks_all and not cats:
        return base_prompt, []
    # ★ 产品级品类段排在件级段**之前**：它是顶层口径（这个产品该怎么拆），
    #   件级段是细化口径（这块料按什么单位/工序算）。顺序反了模型会先按
    #   局部口径猜、把整表结构层漏掉（require_layers 正是防这个的）。
    #   去重：同一专家被两条轴同时命中（如办公桌屏既是品类又是件级桶）时，
    #   只保留品类段（口径更全），件级段跳过 —— 同一段规则装两遍会白烧
    #   token，还会给模型「这条规则特别重要」的错觉。
    _cat_sids = set()
    for _c in (categories or []):
        # 主专家 + 强制搭档都算「已被品类段覆盖」：同一专家的方法论不装两遍
        # （类别段本来就把搭档的方法渲染进去了 —— glass 品类段含 exp_hardware，
        #   metal/hardware 件级段再装一遍就是重复 token）。
        _cat_sids.update(category_experts([_c]))
    cat_blocks = []
    for _c in (categories or []):
        _b = _category_block(_c)
        if _b:
            cat_blocks.append((_c, _b))
    # ★ 同一专家被多个桶命中时只装配一次（metal 与 hardware 都映射
    #   exp_hardware → 同一套「钣金/型材/标准件」口径装两遍，纯白烧 token，
    #   还会让模型以为这条规则特别重要而过度套用）。保留首个桶作代表。
    blocks = []
    _seen_sid = set(_cat_sids)
    for _k, _b in blocks_all:
        _sid = _KIND_SKILL.get(_k)
        if _sid and _sid in _seen_sid:
            continue
        if _sid:
            _seen_sid.add(_sid)
        blocks.append((_k, _b))
    parts = []
    if cat_blocks:
        parts.append("【产品品类口径 · 以下品类专家负责本产品的整机拆解，"
                     "其结构层要求（必须拆到哪几层）优先于单件口径】\n"
                     + "\n\n".join(b for _c, b in cat_blocks))
    if blocks:
        parts.append("【专家团装配 · 只对下面真实出现的品类生效，各品类口径可能冲突，"
                     "以该行所属品类的规则为准】\n"
                     + "\n\n".join(b for _k, b in blocks))
    if not parts:
        return base_prompt, []
    head = "\n\n"
    tail = ("\n\n【专家团装配收尾】同一件产品里板件/钣金/玻璃/五金的单位与规格口径不同，"
            "按每行的品类对上号；**工序一律不输出**（由系统规则库统一生成），"
            "也不要把 A 品类的工艺特征写到 B 品类的行上。")
    return (base_prompt or "") + head + "\n\n".join(parts) + tail, \
        [_c for _c, _b in cat_blocks] + [_k for _k, _b in blocks]


# ============ 3. 输出后按桶校验（复用 biz_skills 的 checks）============

def validate_buckets(buckets, rows, name_keys=None, categories=None):
    """逐桶校验模型输出的 BOM 行 → {"ok", "issues", "by_kind", "stats"}。

    rows：与 _ai_read_frames 回填同行结构的 dict 列表（name/spec/unit/process…）。
    做法：每个非空桶 → 取该桶对应技能（_KIND_SKILL）→ 调 biz_skills.validate_output，
    它内部按该技能的材料词表做 _scope_rows（只检查归本技能管的行），
    五金规则因此不会误伤板件行 —— 这正是「分技能处理」要解决的问题。
    未登录技能的桶（glass/other）只做内置轻检（玻璃必须有厚度配置）。

    ★ categories：产品级品类（classify_product 的结果）。这些专家的机检是
      **整表级**的（require_layers「必须拆成木架+海绵+面料」、forbid_single_row
      「不许只拆出一行沙发」、companion_require「屏风没列理线件」）—— 它们看的是
      整张 BOM 表的结构完整性，不是某一行的口径，所以必须对**全表**跑一次，
      不能按桶切碎（切碎就等于永远查不出「整表只拆了一行成品」）。"""
    from business_logic import biz_skills as _SK
    issues, by_kind = [], {}
    rows = list(rows or [])
    # 同一专家被多个桶命中（metal/hardware 都 → exp_hardware）时只跑一次机检，
    # 否则同一批行被重复校验 → 同一问题重复上报、error 数双算。
    #   ★ 2026-10-22：品类解析走 expert_of_category（13 个全覆盖）后，板式家居/
    #     玻璃镜面/五金等品类会与同名件级桶**同时**命中同一个专家（panel 桶 +
    #     板式家居品类都 → exp_panel）。validate_output 对同一批行结果完全相同，
    #     重复跑 = 同一问题上报两次、errors 双算 → 这里按 (skill,row,field,msg)
    #     全局去重，保留首次出现（桶级在前，报错定位更具体）。
    _issue_seen = set()
    # ★ 2026-11-25（用户口径「AI 不返回工序」）：AI 返回行不再带 processes，
    #   require_proc / bought_no_proc 这类工序机检只会制造假警告；
    #   整批行都没有工序时直接跳过 field=process 的检查项（工序由规则库回填）。
    _any_proc = any(bool(r.get("process") or r.get("processes") or r.get("procs"))
                    for r in rows if isinstance(r, dict))

    def _merge(kind, kind_issues):
        _keep = []
        for i in kind_issues:
            if not _any_proc and str(i.get("field") or "") == "process":
                continue
            _key = (i.get("skill"), i.get("row"), i.get("field"), i.get("msg"))
            if _key in _issue_seen:
                continue
            _issue_seen.add(_key)
            i["kind"] = kind
            _keep.append(i)
        if _keep:
            issues.extend(_keep)
            by_kind[kind] = _keep

    _done_sids = set()
    for kind, items in (buckets or {}).items():
        sid = _KIND_SKILL.get(kind) or ""
        kind_issues = []
        if sid and sid not in _done_sids:
            _done_sids.add(sid)
            try:
                r = _SK.validate_output([sid], rows)
                kind_issues = list(r.get("issues") or [])
            except Exception as _e:                            # noqa: BLE001
                kind_issues = [{"level": "warn", "row": -1, "field": "dispatch",
                                "skill": sid,
                                "msg": "桶 %s 校验异常（%s），已跳过" % (kind, type(_e).__name__)}]
        if kind == "glass":
            kind_issues += _check_glass(rows, name_keys=name_keys)
        _merge(kind, kind_issues)
    # ---- 产品级品类：整表级机检（require_layers / forbid_single_row 等）----
    #   跑**主专家 + 强制搭档**（沙发→软体/板式/五金）：搭档的机检不跑等于
    #   没生效 —— 沙发脚被编了工序这类问题只有 exp_hardware 的
    #   std_part_no_proc 能查出来。
    for cat in (categories or []):
        sid = expert_of_category(cat)
        if not sid:
            continue
        try:
            _ids = category_experts([cat])
            r = _SK.validate_output(_ids, rows)
            cat_issues = list(r.get("issues") or [])
        except Exception as _e:                                # noqa: BLE001
            cat_issues = [{"level": "warn", "row": -1, "field": "dispatch",
                           "skill": sid,
                           "msg": "品类 %s 校验异常（%s），已跳过" % (cat, type(_e).__name__)}]
        _merge("cat:" + cat, cat_issues)
    return {
        "ok": not any(i.get("level") == "error" for i in issues),
        "issues": issues,
        "by_kind": by_kind,
        "stats": {"rows": len(rows), "buckets": {k: len(v) for k, v in (buckets or {}).items()},
                  "categories": list(categories or []),
                  "errors": sum(1 for i in issues if i.get("level") == "error"),
                  "warns": sum(1 for i in issues if i.get("level") == "warn")},
    }


def _check_glass(rows, name_keys=None):
    """玻璃桶内置轻检：名称/规格像玻璃的行，spec 必须带厚度配置（5+5 / 6+6 / 单玻 Nmm）。"""
    nk = name_keys or ("name", "名称")
    out = []
    rx_cfg = re.compile(r"\d\s*\+\s*\d|\b\d{1,2}\s*mm\b")
    rx_glass = re.compile(r"玻璃|钢化|夹胶|PVB|银镜", re.I)
    for i, r in enumerate(rows):
        nm = _field(r, *nk)
        if not nm or not rx_glass.search(nm):
            continue
        sp = _field(r, "spec", "规格")
        if sp and not rx_cfg.search(sp):
            out.append({"level": "warn", "row": i, "field": "spec", "skill": "glass",
                        "msg": "「%s」缺厚度配置（如 5+5 PVB / 6+6 / 8mm）→ 算不出重量与单价"
                               % nm})
    return out


# ============ 4. 定点复问计划（按桶聚合，不整表重跑）============

def plan_repair(buckets, report, items=None, categories=None):
    """error 级 issue → {kind: {"items": [...], "skill": sid, "issues": [...]}}。

    只把「有 error 的桶」放进计划：复问时带该桶的候选件 + 该桶专属规则，
    一次修一类，互不污染。没有 error 级问题 → 空 dict（调用方据此跳过复问，
    省一次整表 VLM 调用）。

    ★ 品类级（kind 形如 "cat:沙发"）也要能进计划：品类机检是整表级的
      （「整表只拆出一行沙发」「缺木架/海绵/面料层」），复问时带的是**整表
      候选件** + 品类专家（含强制搭档），不是某一个桶的件。"""
    plan = {}
    _all_items = list(items or [])
    for kind, iss in ((report or {}).get("by_kind") or {}).items():
        errs = [i for i in iss if i.get("level") == "error"]
        if not errs:
            continue
        if str(kind).startswith("cat:"):
            _cat = str(kind)[4:]
            plan[kind] = {
                "items": _all_items,                 # 整表级问题 → 带全部候选件
                "skill": expert_of_category(_cat) or "",
                "skills": category_experts([_cat]),  # 主专家 + 强制搭档
                "issues": errs,
            }
            continue
        plan[kind] = {
            "items": list((buckets or {}).get(kind) or []),
            "skill": _KIND_SKILL.get(kind) or "",
            "issues": errs,
        }
    return plan
