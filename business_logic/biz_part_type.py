# -*- coding: utf-8 -*-
"""「类型」vs「材质」拆分 —— 单一事实来源。

★ 用户口径（2026-10-21）
------------------------------------------------------------------
「BOM 树形表数据得加个类型，而不是把材质覆盖，图纸提取的，
 然后材质还是得走最后一层自制部件下挂材质的逻辑」

背景（实测）：图纸里 material 字段混装了两类完全不同的东西 ——
  · 真材质（可计价）：316L / Q235 / 多层板 / TPR / 尼龙66
  · 构件/板件类型（不可直接按材质计价）：方管 / PLY18 / 银镜 / 木饰面 / A4

后者被塞进 material 会把真材质**覆盖掉**：
  · 部件 A0 的 material 被写成「方管」→ 材质列显示「方管」，
    「这部件用什么钢/什么板」这个信息彻底丢失；
  · 计价链按 material 查物料库 → 「方管」查不到单价/密度 →
    材料费静默记 0，或命中同名物料行误用别人的价。

★★ 为什么必须是两个字段，不能靠「同一列里混着写」
------------------------------------------------------------------
  · material 是**计价键**：要查物料库单价、查密度、算用量（m²/kg）。
    只有「能被物料库/密度表识别」的值才配当 material。
  · part_type 是**构件属性**：方管/圆管/板/银镜/封边条…，回答「这是什么构件」，
    用于界面展示、工艺模板匹配，本身不参与查价。

★★★ 判定优先级（宁可留空，绝不猜）
------------------------------------------------------------------
⚠ 反直觉的事实：**物料主档 material_master 里本身就混装类型** —— 方管 / 银镜 /
  PLY18 / 板 / 陶瓷 / 玻璃 / 外购件 都是有单价的「物料行」（它们确实能按根/张/件采购）。
  所以「能在物料库查到」**绝不能**拿来判材质，否则方管永远判成材质、本模块失效。
  材质只能按**材料语义**认：化学牌号 + 材料品种中文名。

★ 2026-10-30（用户实报「PU皮、PUV皮 是材料，判成构件有问题」→ 口径复核）：
  词表搬到 common/part_type_words.py 单一事实源，并按「能不能就地算出钱」重划；
  同时**拆串**，不再「整串归一类、另一类清零」。

0. 是表面工艺（喷塑 / 烤漆 / 电镀 / 木纹转印…）→ surface 桶
   既不是材质也不是构件：以前只能二选一 → 挂一行查不到价的「喷塑」假材料、
   刷「缺物料单价」假缺口。现在 material 留空（走末级部件补真材质），
   工艺值记到 surface，钱在**工序链**（工艺别名 喷塑→表面处理）算。
1. 是材料牌号 / 材料品种名 / 物料档里的**真价计价键** → 材质（part_type 留空）
   例：316L / Q235 / TPR / 尼龙66 / CF8M / SUS304 / 不锈钢 / 陶瓷 / 多层板 /
       PU皮 / 仿皮 / 面料 / 网布 / 冷板 / 银镜 / MDF18 / MDF25 / PLY18。
2. 是构件类型词（形态、构件、标准件）→ 类型（material 只在该值本身不是材质时才清）
   例：方管 / 圆管 / 门板 / 铰链 / 膨胀螺栓(无价时) / 外购件 / 三节滑轨。
2b.「材质 + 构件」混装串 → **两边都留**（本次新增）
   例：不锈钢方管 → 类型=方管、材质=不锈钢；钢化玻璃门板 → 类型=门板、材质=钢化玻璃。
   只对 管棒型材 / 板件构件 / 门窗套 三组开放；外购成品（铰链/拉手…）不拆，
   否则五金钱之外又挂一行钢材料 = **双算**。
3. 两者都不命中 → **原值仍归 material**（保持历史行为，不静默丢数据）。
   宁可让它在计价时报「缺物料」缺口，也不假装它是个能识别的材质。
3b. ★ 2026-10-31（用户口径「这几步应该在解析层就提取处理了」）：走到第 3 步
   「什么都没认出来」时，先看它是不是**一整句材质声明**（带 材质：/颜色：/工艺：
   标签、`·` 连写、`X（说明）` 括号、E0级 前缀、字母数字型号）→ 是就拆成
   材质/颜色/工艺/型号/等级 各归各字段，**只有材质段留作计价键**
   （正文见 common/material_decl.py）。拆出来的材质段还会再走一次 0~3：
   「材质：吸塑门板」→ 工艺=吸塑 + 类型=门板，而不是把「门板」当材料
   挂一行查不到价的假物料。

⚠ 与末级自制部件下挂材质的关系（用户强调的「材质还是走最后一层自制
  部件下挂材质」）：
  · 本模块**只做字段拆分**，不新建/不删任何 BOM 行，不改用量与计价口径。
  · 拆分后 material 为空的自制部件，由 derive_analysis_materials 部件级段按
    「末级自制部件下挂材质」处理；未命中材质时不写「待补材质」占位行，
    只在宿主行记缺口、如实上报。
  · 也就是说：类型占用 material 造成的「材质静默为空」从此变成**显式缺口**，
    而不是一个看着有值、实际查不到价的假材质。
"""

import re
import threading

# ---- 词表：唯一事实源在 common/part_type_words.py ------------------------
# ★ 2026-10-30 家具制造口径复核（用户实报「PU皮、PUV皮 是材料，判成构件有问题」）：
#   原 95 词里 24 词方向反了 —— 把公司**真在按 米/张/kg 采购的材料**当成「构件类型」，
#   材质被清空 = 这一行不再算材料费：
#     PU皮→PULEA 22 元/m、仿皮→PULEA、皮革/真皮→LEATHER 18 元、面料→FABRIC 28 元/m、
#     网布→MESH3D 35 元/m、冷板=冷轧板、热板=热轧板、银镜=镀银浮法玻璃、
#     HPL/PB/PLY/MDF 是板材品种、MDF25/PLY25 是「材料+厚度」的板件代号。
#   而 PU革/超纤皮/科技布 恰好不在词表里 → 反而正常算钱：同一张软体图，
#   材质列写「PU革」有钱、写「PU皮」没钱。已全部搬到 MATERIAL_WORDS。
#   管/棒/型材（方管/圆棒/角钢…）**仍留类型**：材质列只写「方管」时缺牌号和截面，
#   本来就算不出重量与钱，判类型 + 报「材质待补」比挂个查不到价的假材质诚实。
#   表面工艺（喷塑/烤漆/镜面…）另立第三桶，不再硬塞进「材质 or 构件」二选一。
from common.material_decl import parse_decl                       # noqa: E402
from common.part_type_words import (                              # noqa: E402
    TYPE_WORDS as _TYPE_WORDS_DEFAULT,
    MATERIAL_WORDS as _MATERIAL_WORDS_DEFAULT,
    SURFACE_WORDS as _SURFACE_WORDS_DEFAULT,
    FORM_WORDS as _FORM_WORDS_DEFAULT,
    PANEL_PART_WORDS as _PANEL_PART_WORDS_DEFAULT,
    DOOR_PART_WORDS as _DOOR_PART_WORDS_DEFAULT,
    DECL_PROCESS_WORDS as _DECL_PROCESS_WORDS,
)

# 兼容旧引用（tests / backend.biz_rule_store 直接读这三个名字）= 内置默认值。
_TYPE_WORDS = set(_TYPE_WORDS_DEFAULT)
_MATERIAL_WORDS = set(_MATERIAL_WORDS_DEFAULT)
_SURFACE_WORDS = set(_SURFACE_WORDS_DEFAULT)

# ---- 前端可覆盖（落 biz_rule_config；库不可用/没配 → 回落内置）-----------
# 为什么要可改：现场最先发现「某个词判错了」的是用户（本次的 PU皮），
# 词表原来是代码内置只读，只能等发版 —— 现在「基础数据 → 工艺规则 → 词表」直接调。
_OVR = {"gen": None, "type": None, "material": None, "surface": None}
# ★ 2026-11-30（SJ酒店1 逐帧 VLM 缓存回放 TypeError 实测）：
#   旧实现先写 _OVR["gen"]=g，再逐个填 type/material/surface；4 个帧任务并发
#   首次调用 surface_words() 时，后到的线程看到 gen 已更新 → 直接返回**半成品**
#   _OVR（surface=None）→ `s in None` → TypeError → 该帧整帧失败（缓存回放时
#   4 帧同时命中，必现；实时调模型因网络错开而偶发）。
#   改为「本地构建完整快照 + 锁内一次引用替换」：读者永远看到完整词表。
_OVR_LOCK = threading.RLock()


def _defaults():
    return {"type": _TYPE_WORDS_DEFAULT, "material": _MATERIAL_WORDS_DEFAULT,
            "surface": _SURFACE_WORDS_DEFAULT,
            "form": _FORM_WORDS_DEFAULT, "panel_part": _PANEL_PART_WORDS_DEFAULT,
            "door": _DOOR_PART_WORDS_DEFAULT}


def _finish(d):
    """补出「可拆分类型词」= 门类 ∪ 型材 ∪ 板件（派生量，不单独落库）。"""
    d["splittable"] = frozenset(d["form"] | d["panel_part"] | d["door"])
    return d


def _overrides():
    """读规则库覆盖（按 rules_gen 缓存：保存一次即失效重读）。任何异常回落内置。"""
    try:
        from backend import biz_rule_store as _rs
        g = _rs.rules_gen()
    except Exception:                                             # noqa: BLE001
        return _finish(_defaults())
    global _OVR
    with _OVR_LOCK:
        # ★ 2026-12-03：原只做 type/material/surface 三张；用户要求把
        #   门类/型材/板件三张也做成可改（拆串与"外购成品不算计价键"都靠它们），
        #   这里一并纳入同一份快照，避免三套缓存各自失效。
        if (_OVR.get("gen") != g
                or any(_OVR.get(k) is None
                       for k in ("type", "material", "surface", "form", "panel_part", "door"))):
            _new = {"gen": g}
            for k, key, dft in (("type", "type_words", _TYPE_WORDS_DEFAULT),
                                ("material", "material_words", _MATERIAL_WORDS_DEFAULT),
                                ("surface", "surface_words", _SURFACE_WORDS_DEFAULT),
                                ("form", "form_words", _FORM_WORDS_DEFAULT),
                                ("panel_part", "panel_part_words", _PANEL_PART_WORDS_DEFAULT),
                                ("door", "door_part_words", _DOOR_PART_WORDS_DEFAULT)):
                try:
                    v = _rs.get(key) or []
                    ws = frozenset(str(x).strip() for x in v if str(x).strip())
                    _new[k] = ws or dft
                except Exception:                                 # noqa: BLE001
                    _new[k] = dft
            _OVR = _finish(_new)  # 完整快照一次性替换（读者不可能看到半成品）
        return _OVR


def type_words():
    """当前生效的「构件类型词」（内置 ∪ 前端覆盖）。"""
    return _overrides()["type"]


def material_words():
    """当前生效的「材料品种词」。"""
    return _overrides()["material"]


def surface_words():
    """当前生效的「表面工艺词」。"""
    return _overrides()["surface"]


def form_words():
    """当前生效的「型材 / 棒料词」。"""
    return _overrides()["form"]


def panel_part_words():
    """当前生效的「板件构件词」。"""
    return _overrides()["panel_part"]


def door_part_words():
    """当前生效的「门类构件词」。"""
    return _overrides()["door"]


def splittable_type_words():
    """允许「从整串里摘出来」的类型词 = 门类 ∪ 型材 ∪ 板件。"""
    return _overrides()["splittable"]


def surface_word(raw):
    """整串是不是表面工艺（喷塑/烤漆/镜面…）→ 返回该词，否则 ""。"""
    s = _norm(raw)
    if not s:
        return ""
    ws = surface_words()
    if s in ws:
        return s
    up = s.upper()
    for w in ws:
        if up == str(w).upper():
            return w
    return ""

# 「材料品种中文名」同也在 common/part_type_words.py 的 MATERIAL_WORDS 里，
# 由上面的 _MATERIAL_WORDS 别名提供；**不要在这里再写字面量** —— 早期两处各存一份，
# 加词只加了一边，导致「同一材料在两份表里判得不一样」。

_TYPE_RE_HINTS = (
    # PLY18 / MDF25 / PB18 / HPL3 这类板件代号（前面词表已覆盖常见值，这里兜住数字变体）
    re.compile(r"^(PLY|MDF|PB|HPL|SW)\s*\d{1,3}$", re.I),
)

# 「18mm刨花双面/M11暖白/4*8」这类带厚度的板材**材质**串（不是类型）
_PANEL_THICK_RE = re.compile(r"\d+(?:\.\d+)?\s*mm", re.I)
_PANEL_KW = ("刨花", "颗粒", "密度", "中纤", "多层", "实木", "夹板", "欧松",
             "osb", "pvc", "亚克力", "生态板", "大芯板", "指接板", "板")

# ★ 2026-10-31：**图纸描述句**的形状特征（带括号补充说明 / 标签冒号 / 逗号顿号分隔）。
#   命中它就说明这一格是「一整句采购描述」，不是计价键 —— 必须放行给声明串拆解，
#   不能让「含 mm + 板」这种宽口径把它认成材质。实测事故：
#     E0级雅灰(美卓系列无钢印 9mm背板）  ← 等级+花色+（品牌系列+工艺说明+厚度+构件）
#   被整串当材质自动建档（price=0、20 字）→ 一行材料费静默 0，还占着主数据。
_DECL_SENTENCE_RE = re.compile(r"[（(].{2,}[)）]|[：:]|[，,;；、]")


def _norm(s):
    return str(s or "").strip()


# ---- 管/棒/型材（线性构件）词表 ------------------------------------------
# ★ 2026-10-21（用户实报「圆棒(316) 被挂了 316板 按面积计量」）：
#   线性构件的用量只能按 截面公式×长度（kg/m）计，**绝不能**被「几何兜底判板」
#   按面积 m² 量算 —— 圆柱的包围盒同样是 L×W(×th)，几何分不出棒和板，
#   必须由构件类型显式锁死口径。
LINEAR_TYPE_WORDS = (
    "方管", "矩形管", "圆管", "方通", "矩管", "焊管", "无缝管", "钢管", "铝管",
    "圆棒", "方棒", "六角棒", "型材", "角钢", "槽钢", "工字钢", "扁钢", "方钢",
    "铝型材",
)


def linear_type_word(text):
    """文本 → 命中的线性构件类型词（棒/管/型材）；没有返回 ""。

    除整词命中外，兼容「扶手管/保护管」这类 前缀+管/棒 组合：
    以 管/棒/型材 结尾同样算线性（管夹/弯头 不以其结尾，不会误伤）。
    返回命中的词本身，调用方可直接用作 part_type 展示。
    """
    s = _norm(text)
    if not s:
        return ""
    for w in LINEAR_TYPE_WORDS:
        if w in s:
            return w
    if s.endswith("型材"):
        return "型材"
    if s.endswith(("棒", "管")):
        return s[-1]
    return ""


# ---- 从「名称」反推 part_type（2026-11-05 扩展覆盖通用构件）-------------
# 规则真源：bom_rules.craft_rules 的 part_type 范围（规则页可编辑）。
# 旧的硬编码 _NAME_TYPE_MAP 已删除，避免解析代码与规则数据各维护一套关键词。


def infer_part_type_from_name(name):
    """从部件名称反推构件类型（门扇/套板/套线/方管/钢板/五金…）。

    ★ 2026-11-08 规则引擎：优先调用 bom_rules.match_part_type_rules
      旧的硬编码 _NAME_TYPE_MAP 已删除，全部走规则引擎，前端可编辑。
    """
    if not name:
        return ""
    try:
        from business_logic.bom_rules import match_part_type_rules
        return match_part_type_rules({"name": name})
    except Exception:
        return ""


def _is_grade(name):
    """是不是材料**牌号**（316L / Q235 / TPR / 尼龙66 / CF8M…）。

    判据取密度表 DENSITY_TABLE 的键（纯材料牌号表，不含构件类型），
    这是唯一权威且不混装的来源。
    """
    s = _norm(name)
    if not s:
        return False
    try:
        from backend.bom_master_data import DENSITY_TABLE
    except Exception:                                             # noqa: BLE001
        return False
    keys = {str(k).upper() for k in DENSITY_TABLE}
    if s.upper() in keys:
        return True
    head = re.match(r"[A-Za-z]+[0-9]{0,3}[A-Za-z]?", s)
    if head and head.group(0).upper() in keys:
        return True
    return False


# 「物料档里挂着真价」的键集合（进程内缓存，随 material_db() 单例 / 词表版本失效自动重算）
_PRICED_CACHE = {"rows": None, "gen": object(), "keys": frozenset()}


def _is_priced_material(name):
    """这个值在物料主档里是不是一行**真有钱**的键（price > 0）。

    ★ 为什么必须有这条（2026-10-21 实测「26款大配饰屋(1)」）
      本厂物料档里 PLY18=175 元/张、MDF18=110 元/张、SW18=600 元/张、
      木纹饰面板=150 元/张、LED灯带=8 元/m、M6螺丝=30 元/个、人造石=800 元/米
      —— 这些字面上像「构件代号/标准件名」，实际就是公司的**采购计价键**。
      若无条件把它们摘成 part_type，本来算得对的价会全部变成缺口（用户一眼看出回归）。
      而 方管/银镜/板/冷板/木饰面/外购件/石英石/岩板 在档里 price 全是 0.0
      （自动建档遗留的占位行）—— 留着当材质只会让材料费**静默记 0**，
      正是用户报的 bug。故以「有没有真价」分流：

        · 有真价 → 材质（计价键，留在 material 列照常查价）
        · 无真价 → 走类型词表判定（方管/银镜 → part_type，材质清空转显式缺口）

    ⚠ 与模块 docstring 的「反直觉的事实」不矛盾：那里禁的是**用「档里有没有这行」**
      判材质（方管/银镜/PLY18 全都查得到，判据失效）；这里用的是「这行有没有真价」——
      是强得多的信号，只有公司真正按这个键采购的值才命中。

    ★ 2026-10-23：**模型估算出来的价不算「真价」**（spec_note 带「AI估算·待核价」）。
      解析期的自动补缺口会给外购件建档并写一个模型估的件单价（铰链 12 元/个、
      大抽屉滑轨 65 元/副…），这些行一旦 price>0 就会被本函数当成「计价键」，
      把**构件类型**（铰链/门吸/滑轨…都在 _TYPE_WORDS 里）翻成材质 → 类型被材质覆盖，
      正是用户 2026-10-21 口径「类型与材质分离、不得用材质覆盖」要防的回归
      （实测：物料档多了 铰链 12 元/个 后，split_type_material('铰链') 从 ('铰链','')
      变成 ('','铰链')）。模型猜的价不等于公司采购价，不能据此改判类型。
      ⚠ 只排「AI估算·待核价」，**不排「自动建档」**：自动建档行的价来自种子数据
      （膨胀螺栓 2.3 元/个、LED灯带 8 元/m 等公司真在采购的键），仍算真价。
      ⚠ 本函数只管**类型/材质判定**，不改计价：计价仍走 material_db().price_of()，
      模型价照常参与计算，但带「AI估算·待核价」标记（项目铁律：估算必须显式标注）。
    """
    s = _norm(name)
    if not s:
        return False
    try:
        from backend.bom_master_data import material_db
        rows = material_db().rows
    except Exception:                                             # noqa: BLE001
        return False
    if not isinstance(rows, dict):
        return False
    _tw = type_words()
    if _PRICED_CACHE["rows"] is not rows or _PRICED_CACHE["gen"] is not _tw:
        # 单例被重置（reset_material_db）或前端改了类型词表 → 重算
        # ★ 2026-11-09：**外购成品件名不算「计价键」**。
        #   物料档里 铰链 12 元/个、拉手 2 元/个、膨胀螺栓 2.3 元/个、三合一 0.45 元/个…
        #   都是**按件采购的成品五金**，价是真的，但它不是"材料"——
        #   留在类型表才对（计价走 bom_tree 的 _bought_match_key / count_key_by_name 五金链）。
        #   一旦按「有价即材质」把 铰链 翻成 material：类型列空 + 五金行再挂一条钢材料 = 双算
        #   （见 docs/构件判定规则复核-20261030.md §6.5 ②「外购成品按个/套走五金链，
        #   别用材质覆盖类型」）。
        #   判据 = 在 TYPE_WORDS 里但**不在拆串白名单**（管棒型材/板件构件/门窗套）→ 外购成品。
        #   M6螺丝(30/盒) / 多层实木板 18mm_18t(175/张) / LED灯带(8/m) / 装饰盖(0.15/kg)
        #   都不在 TYPE_WORDS，不受影响，仍按「有价」判材质。
        _bought = frozenset(str(w) for w in (_tw - splittable_type_words()))
        _PRICED_CACHE["keys"] = frozenset(
            str(k) for k, v in rows.items()
            if isinstance(v, dict) and float(v.get("price") or 0.0) > 0
            and "AI估算" not in str(v.get("spec_note") or "")
            and str(k).strip() not in _bought)
        _PRICED_CACHE["rows"] = rows
        _PRICED_CACHE["gen"] = _tw
    if s in _PRICED_CACHE["keys"]:
        return True
    # 复合串（银镜+铝框 / 304+316L）：任一段是有真价的键 → 整体按材质
    segs = [x.strip() for x in re.split(r"[/+]", s) if x.strip()]
    return len(segs) >= 2 and any(x in _PRICED_CACHE["keys"] for x in segs)


def _is_known_material(name):
    """这个值能不能当「计价用的材质」。

    ⚠ 刻意**不查 material_master 的成员身份**：那张表混装了方管/银镜/PLY18 这类构件类型，
      用「查得到」判材质会让本模块整体失效（见模块 docstring「反直觉的事实」）。
    五路判据，任一命中即材质：
      ① 材料牌号（DENSITY_TABLE）；
      ② 材料品种中文名（material_words()，含 2026-10-30 搬回的 PU皮/冷板/银镜/MDF25…）；
      ③ 物料档里**有真价**的键（PLY18/MDF18/LED灯带/M6螺丝…= 公司真在买的计价键）；
      ④ 带板厚的板材材质串（18mm刨花双面/M11暖白/4*8）—— 可算 m²、可查密度；
      ⑤ ★ 2026-10-30 新增：**以材料品种名结尾**的更长串（科技木饰面板 / 国产密度板…）。
         原来这类值会被后面的「以类型词结尾」规则抢走（…饰面板 以「面板」结尾
         → 判成构件、真成本清零）。把材质侧提前：认不认得出密度不重要，
         **别让一行真钱被当成构件**才是重点。
    """
    s = _norm(name)
    if not s:
        return False
    tw, mw = type_words(), material_words()
    # ① 类型词表优先于「材料品种名」：两表有意的重叠项以类型为准 ——
    #    例：镜子/镜片 是买来的成品构件，它的材质是玻璃，材质列写「镜片」查不到密度。
    #    ⚠ 但若该类型词在物料档里**有真价**（PLY18/MDF18/LED灯带…），它是计价键 → 材质。
    if s in tw and not _is_priced_material(s):
        return False
    if _is_grade(s):
        return True
    if s in mw:
        return True
    if _is_priced_material(s):
        return True
    # 复合材料串：304/316L、316L+Q235B —— **每一段**都是牌号/材料名才算材质
    segs = [x.strip() for x in re.split(r"[/+]", s) if x.strip()]
    if len(segs) >= 2 and all(_is_grade(x) or x in mw for x in segs):
        return True
    # ★ 2026-10-31：带括号说明 / 标签冒号 / 逗号分隔的 = 图纸描述句，**不是计价键**。
    #   放在 ④⑤ 之前挡住：否则「…9mm背板）」这种句子会因为含 mm+板 被认成材质，
    #   整句原样建档（假物料 + 材料费 0）。这里返回 False 不等于丢数据 ——
    #   _split_plain 会因此落到「什么都没认出来」分支，交给声明串拆解归桶。
    if _DECL_SENTENCE_RE.search(s):
        return False
    # 带厚度的板材材质串（同时含 mm 与板材关键词）
    low = s.lower()
    if _PANEL_THICK_RE.search(s) and any(k in low for k in _PANEL_KW):
        return True
    # ⑤ 以材料品种名结尾（词长 ≥3，避免「板/布/铜」这类单字把构件抢成材质）
    if len(s) >= 4 and any(len(w) >= 3 and s.endswith(w) for w in mw):
        return True
    return False


def _is_type_word(name):
    """这个值是不是「构件/板件类型」（不是材质）。"""
    s = _norm(name)
    if not s:
        return False
    tw = type_words()
    if s in tw:
        return True
    up = s.upper()
    if any(up == str(w).upper() for w in tw):
        return True
    for rgx in _TYPE_RE_HINTS:
        if rgx.match(s):
            return True
    # 「银镜+铝框」「不锈钢铰链」这类：末段/任一段命中类型词 → 整体归类型
    segs = [x.strip() for x in re.split(r"[/+]", s) if x.strip()]
    if len(segs) >= 2 and any(x in tw for x in segs):
        return True
    # 「不锈钢铰链」「三节滑轨」「M6螺丝」这类：以类型词结尾，且整体不是材料牌号
    #  ⚠ 材质侧已在 _is_known_material 里先行（含 ⑤ 结尾材料名规则），能走到这里的
    #    都是「字面像构件、档里又没钱」的值；串里的材质由 _split_composite 摘回。
    for w in tw:
        if len(w) >= 2 and s.endswith(w) and s != w:
            return True
    return False


def _tidy(x):
    """摘串后清掉首尾分隔符/空格（「+不锈钢」「方管-」）。"""
    return re.sub(r"^[\s\-_+*/、,()（）\[\]]+|[\s\-_+*/、,()（）\[\]]+$", "", _norm(x))


def _split_composite(s):
    """「不锈钢方管」→ ("方管", "不锈钢")；拆不出 → ("", "")。

    ★ 2026-10-30（用户实报「判定有问题」+ 复核报告 P5）：
      原来只要整串以类型词结尾就**全串归类型、材质清零**，于是
        · 不锈钢方管   → 类型=不锈钢方管、材质=空   （材料费没了）
        · 钢化玻璃门板 → 同上
      正确做法：类型词进 part_type，**剩下的那段再走一次材质判定**，
      认得出就留 material（能查密度/单价），认不出才留空报缺口。

    只拆 SPLITTABLE_TYPE_WORDS（管棒型材 / 板件构件 / 门窗套）：
      · 外购成品（铰链/拉手/门挡/灯带…）**不参与** —— 买的是成品，
        拆出「不锈钢」再挂一行钢材料 = 五金钱 + 材料钱**双算**；
      · 摘出来的另一半必须是**已知材质**（牌号 / 材料品种 / 有真价的键），
        纯数字规格（门板18）不硬猜，整串留类型。
    """
    tw = type_words()
    if s in tw:
        return "", ""          # 整串本身就是一个构件词（铝型材）→ 没得拆，别把「型材」摘出来
    _sp_words = splittable_type_words()
    cands = [w for w in _sp_words if w in tw and len(s) > len(w)]
    # ① 材质在前、构件在后（不锈钢方管 / 钢化玻璃门板 / 铝合金型材）
    for w in sorted([c for c in cands if s.endswith(c)], key=len, reverse=True):
        head = _tidy(s[:-len(w)])
        if head and _is_known_material(head):
            return w, head
    # ② 构件在前、材质在后（方管不锈钢 / 门板钢化玻璃）
    for w in sorted([c for c in cands if s.startswith(c)], key=len, reverse=True):
        tail = _tidy(s[len(w):])
        if tail and _is_known_material(tail):
            return w, tail
    # ③ 分隔串（方管/304、316+圆管）：一段是构件、另一段是材质
    segs = [x.strip() for x in re.split(r"[/+、,]", s) if x.strip()]
    if len(segs) >= 2:
        _sp = [x for x in segs if x in tw and x in _sp_words]
        _mt = [x for x in segs if x not in _sp and _is_known_material(x)]
        if _sp and _mt:
            return _sp[0], "+".join(_mt)
    # ④ 材质打头、形态收尾（不锈钢管 / 316棒）：① 里「钢管」摘出「不锈」认不出，
    #    这里换成「最长材质前缀」再试一次 —— 类型留**整串**（不锈钢管本身就是件名，
    #    界面看得懂），材质把 不锈钢 摘回来（能查密度/单价）。
    mw = material_words()
    for n in range(len(s) - 1, 1, -1):
        p = s[:n]
        if p in mw or _is_grade(p):
            tail = _tidy(s[n:])
            if tail and (tail in _sp_words or linear_type_word(tail)):
                return s, p
            break
    return "", ""


def _strip_surface(s, extra=()):
    """摘出表面工艺词 → (去掉工艺后的剩余, 工艺词)；没有工艺词 → (s, "")。

    ★ 2026-10-30 复核报告 P6：喷塑/烤漆/电镀 既不是材质也不是构件，
      原来只能二选一 → 挂一行 material=喷塑 的假材料、刷「缺物料单价」假缺口。
      现在另立一桶：钱在**工序链**算（工艺别名 喷塑→表面处理），
      材质列该空就空，让「末级自制部件下挂材质」补真材质。

    extra：拆**声明串**时额外当工艺认的词（DECL_PROCESS_WORDS = 混油/清油/开放漆）。
      这三个词在门单里是**材质列真值**（2026-10-26 饰面收口口径），整串判定绝不能
      把它们摘走，否则 `_part_row` 兜底一拆材质就空了；只在「一句声明里并列出现」
      时（亚特兰特·象牙白混油·北美樱桃）才按工艺摘走。
    """
    ws = set(surface_words()) | {str(x) for x in (extra or ()) if x}
    surf = surface_word(s)
    if surf:
        return "", surf
    low = s.lower()
    for w in sorted(ws, key=len, reverse=True):
        wl = str(w).lower()
        if len(w) < 2:
            continue
        if low == wl:
            return "", w
        if low.endswith(wl):
            rest = _tidy(s[:-len(w)])
            if rest:
                return rest, w
        elif low.startswith(wl):
            rest = _tidy(s[len(w):])
            if rest:
                return rest, w
    return s, ""



def _material_suffix(text):
    """串尾命中的「材料品种词」（暖白三聚氰胺板 → 三聚氰胺板）。

    ★ 2026-10-31：声明串拆出材质后还要把**花色前缀**再摘一次 ——
      实测 `MFC (暖白三聚氰胺板)` 拆出的基材是「暖白三聚氰胺板」，
      库里认的是「三聚氰胺板」（→ ECO18 生态板 200 元/张，真价）。
      花色（暖白/雅灰）不是材料，挂进材质键就是一条查不到价的假物料。
    """
    s = _norm(text)
    if len(s) < 4:
        return ""
    hits = [w for w in material_words() if len(w) >= 3 and s.endswith(w) and s != w]
    return max(hits, key=len) if hits else ""


def _split_plain(s):
    """三桶拆分的**基础**逻辑（不做声明串拆解）。

    返回里带 `_resolved`：**False = 这一串什么都没认出来**（只是按历史行为把原串
    退回当材质，或把整句当成一个构件类型）—— 只有这种情况才允许进声明串拆解，
    避免 `免漆板` / `混油多层板` 这种**整串本身就是材料名**的值被剥掉前缀。
    """
    # 优先级 0a：整串就是一个表面工艺词（喷塑 / 烤漆 / 电镀…）
    surf0 = surface_word(s)
    if surf0:
        return {"part_type": "", "material": "", "surface": surf0, "_resolved": True}
    # 优先级 0b：整串本身就是材料名 —— **必须先认整串，再考虑摘工艺词**。
    #   否则「镀锌板」会被摘成 工艺=镀锌 + 剩下「板」（构件）→ 一行镀锌板材料费清零；
    #   同类：镀锌钢板 / 镀锌铁皮 / 烤漆玻璃板。工艺词长在材料名里时它就是个材料名。
    if _is_known_material(s):
        return {"part_type": "", "material": s, "surface": "", "_resolved": True}
    head, surf = _strip_surface(s)
    cand = head or s
    # 优先级 1：能就地算出钱的（牌号 / 材料品种 / 有真价的计价键）→ 材质
    if _is_known_material(cand):
        return {"part_type": "", "material": cand, "surface": surf, "_resolved": True}
    # 优先级 2：构件类型词 → 类型；串里带着材质就把材质摘回来
    if _is_type_word(cand):
        _tw, _mw = _split_composite(cand)
        # 拆不出具体类型词、只能把**整串**当类型（例：「…材质：吸塑门板」因为
        # 结尾有「门板」被整句判成构件）→ 等于没认出来，交给声明串拆解
        return {"part_type": _tw or cand, "material": _mw, "surface": surf,
                "_resolved": bool(_tw)}
    # 优先级 3：都不认识 → **原串**仍当材质（不猜、不丢，让计价层报「缺物料」缺口）。
    #   用 s 不用 cand：摘掉工艺词的残串若自己也认不出，写回残串等于把图纸原文改掉
    #   （「镀锌板件」→「板件」），缺口文案会显示成一个图上没有的值。
    return {"part_type": "", "material": s, "surface": surf, "_resolved": False}



def _join(*parts):
    """工艺/说明这类「可能重复」的桶合并：去重保序，别再拼出「吸塑、吸塑、吸塑」。"""
    out = []
    for p in parts:
        for x in str(p or "").split("、"):
            x = x.strip()
            if x and x not in out:
                out.append(x)
    return "、".join(out)


def strip_surface_word(text, decl=False):
    """公开口：从值里摘出表面工艺词 → (剩余, 工艺词)。给设计说明栏等上层用。

    decl=True：连「混油/清油/开放漆」这类**只在声明串里当工艺**的词一起摘
    （用于颜色/型号这类附属字段；材质列本身必须走默认口径，别把门单饰面真值摘空）。
    """
    return _strip_surface(_norm(text),
                          _DECL_PROCESS_WORDS if decl else ())


def split_value(raw):
    """三桶拆分（2026-10-30 新口径 + 2026-10-31 声明串拆解）。

    返回 {"part_type":…, "material":…, "surface":…}，三者互斥不重叠；
    认出「材质声明串」时**追加** color/model/grade/materials 四个键（老调用方
    只读前三个，契约不变）。给界面/新链路用；老调用方继续走
    split_type_material（两元组契约不变）。

    ★ 2026-10-31（用户口径「这几步应该在解析层就提取处理了」）：
      基础三桶**什么都没认出来**时（`_resolved=False`：整串原样退回当材质，
      或因为结尾有个「门板」把一整句话判成构件），才交给
      common/material_decl 按结构证据拆桶：
        亚特兰特·象牙白（调色）混油·北美樱桃 → 材质=北美樱桃 颜色=象牙白 工艺=混油 型号=亚特兰特
        亚特兰特，颜色：象牙白，材质：北美樱桃 → 同上
        亚特兰特，颜色：FT-1705，材质：吸塑门板 → 类型=门板 工艺=吸塑 色号=FT-1705（材质如实报缺）
        MFC (暖白三聚氰胺板)                 → 材质=三聚氰胺板（库里 ECO18 有价）花色=暖白
        GF796面料+高密度海绵                  → 材质=面料 型号=GF796（海绵记为第二候选）
        E0级雅灰                             → 等级=E0级 颜色=雅灰 材质=空（不建假物料）
      拆出来的每个材质段**再走一次基础三桶**（「材质：吸塑门板」里的 吸塑→工艺、
      门板→类型，绝不当材料计价）。认不出结构的一律不动（304/316L 等复合牌号）。
    """
    s = _norm(raw)
    if not s:
        return {"part_type": "", "material": "", "surface": ""}
    v = _split_plain(s)
    if v.get("_resolved"):
        return v                          # 已经认出真材质/类型/工艺：不折腾
    d = parse_decl(s, known_material=_is_known_material,
                   strip_surface=lambda x: _strip_surface(x, _DECL_PROCESS_WORDS),
                   material_suffix=_material_suffix)
    if not d:
        return v
    # 「…材质：吸塑门板」这种整句被判成一个构件名的，以声明拆解为准
    _mats, _pt = [], "" if v["part_type"] == s else v["part_type"]
    _sf = _join(v["surface"], d["surface"])
    for c in d["materials"]:
        cv = _split_plain(c)
        _sf = _join(_sf, cv["surface"])
        if cv["part_type"] and not cv["material"]:
            _pt = _pt or cv["part_type"]
            continue
        if cv.get("_resolved") and cv["material"]:
            m = cv["material"]
        elif not cv.get("_resolved"):
            m = c                       # 这段本身仍是图纸原文（库里没建档也照实留名）
        else:
            m = ""
        if m and m not in _mats:
            _mats.append(m)
        if cv["part_type"] and not _pt:
            _pt = cv["part_type"]
    return {"part_type": _pt,
            "material": _mats[0] if _mats else "",
            "surface": _sf,
            "color": d["color"],
            "model": d["model"],
            "grade": d["grade"],
            "materials": _mats}




def split_type_material(raw):
    """把一个混装的原始值拆成 (part_type, material)。

    返回 (类型, 材质)，两者**互斥**：
      · 是类型 → ("方管", "")
      · 是材质 → ("", "316L")
      · 是「材质+构件」串 → ("方管", "不锈钢")   ← 2026-10-30 新增，两边都不丢
      · 是表面工艺（喷塑/烤漆…）→ ("", "")        ← 两桶都不占，值看 split_value
      · 都不确定 → ("", 原值)   ← 保持历史行为，让计价层报「缺物料」缺口，
                                    而不是静默丢成一个查不到价的假材质。

    幂等：拆出来的**材质**再拆一次仍是它自己；**类型词**同理（材质已被摘走）。
    """
    _v = split_value(raw)
    return _v["part_type"], _v["material"]


def split_part_fields(p):
    """就地给部件行补 part_type，并把类型值从 material 里摘出来。

    幂等可重入（已经拆过的行不动）：
      · 已有 part_type 且 material 已被清空/换成真材质 → 不改；
      · material 为空但有 part_type → 不改。

    只在 material 里确实装着「类型」时才动手，避免反复解析把数据改坏。
    ★ 2026-10-23（方案2·AI更精准）：material 为空且 part_type 也空时，
      用名称反推构件类型（门扇/套板/套线/五金…），让类型显式可见、
      标记 _part_type_src='ai' 待人工确认，而不是静默留空。
    """
    if not isinstance(p, dict):
        return p
    raw = _norm(p.get("material"))
    if not raw:
        # ★ 方案2：material 空 → 尝试从名称反推构件类型（门扇/套板/套线…）
        if not _norm(p.get("part_type")):
            _it = infer_part_type_from_name(p.get("name"))
            if _it:
                p["part_type"] = _it
                p["_part_type_src"] = "ai"      # 反推值，待人工确认
        return p
    v = split_value(raw)
    _pt, _mat, _sf = v["part_type"], v["material"], v["surface"]
    _dec = [k for k in ("color", "model", "grade") if v.get(k)]
    if not _pt and not _sf and not _dec:
        # 纯材质 / 未知：不改 material（未知的也保留原值，交给缺口检测）
        return p
    # 是类型（或表面工艺、或材质声明串）：把值从 material 里摘出来
    #   · 保留原串到 material_raw，信息不丢（下游要做缺口文案时能显示原文）
    #   · 「不锈钢方管」这类串：类型=方管 同时 材质=不锈钢 一起写回，两边都不清零
    #   · 「亚特兰特·象牙白（调色）混油·北美樱桃」这类声明串：材质=北美樱桃，
    #     颜色/型号/等级各归各字段（2026-10-31，解析层就不再拿整句去当计价键）
    if _pt and not _norm(p.get("part_type")):
        p["part_type"] = _pt
        p["_part_type_src"] = "ai"      # 拆分值，待人工确认
    if not _norm(p.get("material_raw")):
        p["material_raw"] = raw
    if _sf and not _norm(p.get("surface_treatment") or p.get("surface")):
        # ★ 2026-10-30 P6：图纸材质列写的是工艺（喷塑/烤漆…）→ 记到 surface，
        #   钱由工序链（表面处理）算；不再挂一行查不到价的「喷塑」假材料。
        p["surface"] = _sf
    for _k in _dec:
        # 声明串拆出来的花色/型号/环保等级：只填**已有字段之外**的空位，
        # 已经人工/上游写过的不覆盖（与 part_type「只在空时填」同一口径）
        if not _norm(p.get(_k)):
            p[_k] = v[_k]
    if _dec and not _norm(p.get("decl_note")):
        p["decl_note"] = "、".join(["%s=%s" % (_k, v[_k]) for _k in _dec])
    # ★ 2026-11-16 口径收敛：拆出「类型 / 表面工艺 / 花色」后 material 只保留**真材质**，
    #   拆不出真材质就留空（等末级自制部件下挂材质时补），原文一律进 material_raw。
    #   —— 不回落原文：否则「方管 / 喷塑 / 三合一」这类类型词、工艺词、外购成品名会被
    #      当成材质挂着，下游按材质查单价必然查不到 → 假材料行 + 假「缺物料单价」缺口，
    #      而且外购五金行会被再算一次材料费（测试 test_part_type_split 的三条红线）。
    #      信息不丢由 material_raw（第 721 行）承担，UI/缺口文案直接读它。
    p["material"] = _mat          # 空串 = 待「末级自制部件下挂材质」补真材质
    return p
