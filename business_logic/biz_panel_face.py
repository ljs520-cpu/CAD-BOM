# -*- coding: utf-8 -*-
"""面芯材标注（SS面/PS面）的**可编辑识别规则 + 结果归一**。

为什么单独一个模块
------------------
这类图纸不是常规明细表：部件名靠 **PT/PF 编号**（不是中文件名），尺寸靠
**颜色**（绿色=左高/右高、蓝色=角度-厚度），角度厚度还是 `1:5-17` 这种
「角度:分母-厚度」的复合写法。它有三套「不成文的现场约定」，任何一条在换图册
时都可能变（编号前缀、颜色、分隔符）。把约定写死在解析代码里 = 换图就废。

所以这里只做两件事：
  1. `panel_face_rules()` —— 规则（落 `biz_rule_store` 的 `panel_face_rules` 键，
     前端可改，库里覆盖、代码保底）；
  2. `extract_panel_face()` —— 按**规则**把 VLM 的原始转录归一成部件明细，
     以及把规则拼成给 VLM 的提示词块（`build_prompt_block`）。

三者同源保证「前端规则 ↔ 识别结果」一一对应：前端改 `code_prefixes`，
解析就只认那几个前缀；改 `angle_thickness_sep`，`1:5-17` 就按新分隔符切。

铁律
----
· **绝不猜**：颜色/编号/复合数字里任何一项不合规则，就记进 `issues` 并保留原文，
  而不是补一个看着合理的值（图纸数字错了会直接变成报价错的根）。
· **左右高必须成对**：一张图里绿字是「一左一右」的两列，按 **y 坐标接近**配对；
  配不上就整条留空并报 issue，不许拿单个数字当两边高。
"""
from __future__ import annotations

import copy
import json
import re

__all__ = [
    "RULE_KEY", "DEFAULT_PANEL_FACE_RULES", "UNRECOGNIZED", "OUTPUT_FIELDS",
    "PARAM_SPECS",
    "panel_face_rules", "build_prompt_block", "build_grouped_schema_hint",
    "extract_panel_face", "parse_angle_thickness", "apply_form_values",
    "face_label", "param_specs", "panel_face_param_items", "set_param_path",
    "to_chinese_parts", "task_spec",
]

RULE_KEY = "panel_face_rules"

# ============================================================ 规则默认值
# 全部口径来自真实图册（2026-11-12 用户提供的 SS/PS 面芯材图两张），
# 现场可改的每一项都在 `meta` 里说明「改了会怎样」。
DEFAULT_PANEL_FACE_RULES = {
    "enabled": True,

    # ---- ① 图面分区：一张图上半 SS、下半 PS（或左右分栏） ----
    "face_sections": [
        {"key": "SS", "title_words": ["SS面芯材", "SS 面芯材", "SS面"]},
        {"key": "PS", "title_words": ["PS面芯材", "PS 面芯材", "PS面"]},
    ],
    # 分区判据：标题文字 → 按 y 坐标把整张图上下切两段（标题在段首）
    "section_split": "vertical",          # vertical | horizontal

    # ---- ② 部件名 = 编号：以这些前缀开头的 token 都是部件 ----
    # 实测 PT33-2..PT40-2、PF24-1..PF31-3；前缀大小写不敏感。
    "code_prefixes": ["PT", "PF"],
    "code_pattern": r"^(PT|PF)[-_]?(\d+)(?:[-_](\d+))?$",
    "code_case_sensitive": False,
    # 编号自带分段时，用哪一段当「部件序号」、哪一段当「面序号」
    "code_parts": {"series": 2, "face": 3},

    # ---- ③ 绿色数字 = 左右高 ----
    "height_color": "green",
    # 判定为「绿」的像素阈值（0-255）。由图册实测均值 (46,123,51)/(39,145,42) 取
    "height_color_rule": {
        "g_min": 90,
        "g_over_r": 50,
        "g_over_b": 50,
    },
    # 同一部件的两个绿字按 y 差 ≤ 该值视为一对（同一行标注）
    "pair_y_tolerance": 40,
    # 左右高配对口径（这是「一行两部件」还是「一部件两数字」的判断依据，换图册会变）：
    #   auto            = 先按 y 聚类，成对不足一半就退回顺序（实测最稳，默认）
    #   y               = 只按像素 y 聚类（图册排版严格按行时最准）
    #   order-by-side   = 只按「先左后右」出现顺序（y 完全不可信/模型不报 y 时用）
    "height_pair_strategy": "auto",
    # 是否要求转录必须带坐标（x/y）。实测：模型**不报坐标时**，左右高只能靠顺序
    # 猜，而图册是多部件分块排列（每行 4 个）→ 顺序配对会整体错位。
    # True 时缺坐标直接报 warn，让用户知道这批左右高不可作为报价依据。
    "require_coordinates": True,
    # 左/右判定：数字中心 x 小于所在分区中线即「左」
    "side_by": "x_midline",

    # ---- ④ 蓝色数字 = 角度 + 厚度 ----
    "angle_color": "blue",
    "angle_color_rule": {
        "b_min": 90,
        "b_over_r": 50,
        "b_over_g": 40,
    },
    # `1:5-17` = 角度 1:5、厚度 17。厚度段**可缺省**（实测同图还有纯 `9:1`
    # ——只标角度不标厚度），缺省时 thickness=None 并记 info，不当非法丢弃。
    "angle_thickness_pattern": r"(\d+)\s*[:：]\s*(\d+)(?:\s*[-－—]\s*(\d+(?:\.\d+)?))?",
    "angle_format": "slope",              # slope = 1:5 斜坡比；degree = 直接角度值
    "thickness_unit": "mm",
    # 只有角度、没有厚度时：treat-as-angle（保留角度、厚度留空）| reject（当非法丢弃）
    "missing_thickness": "treat-as-angle",

    # ---- ⑥ 输出与校验 ----
    "require_both_heights": True,         # 缺一侧就报 issue（不拿单值充当两边）
    "require_angle_thickness": False,     # 缺角度厚度只告警，不拦
    "max_diff_height_ratio": 0.0,         # >0 时左右高差超该比例记 issue（0=不校验）
    # ★ 2026-11-17：删除「任务说明 / 提示词」人工覆盖键（task_spec_text / prompt_block_text）。
    #   用户口径「面芯材提示词得删除，没法人工编辑」—— 这两块一律按下面的参数**自动生成**，
    #   不再接受任何人工整段覆盖（历史上人工存的文本会造成「改了界面但模型读到的还是旧的」
    #   与「参数改了但提示词不跟着变」两种口径分裂）。存量规则里若还残留这两个键，读取侧
    #   已不再引用（见 build_prompt_block / task_spec），保存时也会被丢弃。
}

# ★ 2026-11-17：原来的 TEXT_OVERRIDE_KEYS / TEXT_OVERRIDE_MAX_LEN（人工覆盖整段文本）
#   已随「面芯材提示词得删除，没法人工编辑」一并移除 —— 见 DEFAULT_PANEL_FACE_RULES ⑥。

# ============================================================ 中文口径（唯一真源）
# ★ 2026-11-13（用户口径）：前端/结果/提示词里**所有字段名与取值一律中文**。
#   英文 key 只作为内部数据键（数据库、接口契约），凡是要给人看的地方都用下面这套。
#   集中在这里，前端不再硬编码文案，避免「后端叫左边高、前端叫左高、结果叫 left」。
UNRECOGNIZED = "未识别"

# 部件明细的六个输出字段（顺序即前端表格列序）
OUTPUT_FIELDS = [
    ("name", "部件名称"),
    ("face", "所属芯材图"),
    ("left_height", "左侧高度"),
    ("right_height", "右侧高度"),
    ("angle", "角度"),
    ("thickness", "厚度"),
]

# 分区键 → 中文名（SS面芯材图 / PS面芯材图）
FACE_LABELS = {"SS": "SS面芯材图", "PS": "PS面芯材图"}

# 前端「参数设置」用的中文规格表：键 → (中文名, 说明, 控件类型, 可选值)
#   控件类型：num=数字 | text=文本 | bool=开关 | list=逗号分隔文本 | select=下拉
#   ⚠ 只覆盖**给人看**的键；内部派生键（如 require_coordinates）也列全，避免露英文。
PARAM_SPECS = {
    "enabled": ("启用本规则", "关掉后不再给 VLM 注入这段识别口径，模型按通用理解读图", "bool"),
    "face_sections": ("芯材图分区", "标题里出现这些词就归到该分区（每行「分区 = 标题词…」）", "sections"),
    "section_split": ("分区划分方向", "标题在段首：vertical=上下切两段，horizontal=左右切两段", "select",
                      ["vertical", "horizontal"]),
    "code_prefixes": ("部件编号前缀", "以这些字母开头的编号就是部件名称（原样保留，如 PT33-2）", "list"),
    "code_pattern": ("编号校验正则", "不匹配的编号不当作部件（原样记入问题清单）", "regex"),
    "code_case_sensitive": ("编号区分大小写", "关=pt33-2 与 PT33-2 视为同一编号", "bool"),
    "code_parts": ("编号分段含义", "编号形如 PT33-2：第几段是部件序号、第几段是面序号", "kv"),
    "height_color": ("尺寸标注颜色", "哪种颜色的数字代表高度尺寸", "select",
                     ["green", "blue", "red"]),
    "height_color_rule": ("绿色判定阈值", "G 通道下限，以及 G 需比 R/B 高出多少才判为绿", "color_rule"),
    "pair_y_tolerance": ("左右高配对容差(像素)", "同一部件左右两个绿字的纵坐标差在这以内算一对", "num"),
    "height_pair_strategy": ("左右高配对方式", "auto=先按坐标分块、不足一半退回顺序", "select",
                             ["auto", "y", "order-by-side"]),
    "require_coordinates": ("必须带坐标", "模型不报坐标时左右高只能靠顺序猜，缺坐标直接告警", "bool"),
    "side_by": ("左右判定依据", "数字中心在分区中线左侧即为「左侧高度」", "select",
                ["x_midline"]),
    "angle_color": ("角度标注颜色", "哪种颜色的数字代表角度与厚度", "select",
                    ["blue", "green", "red"]),
    "angle_color_rule": ("蓝色判定阈值", "B 通道下限，以及 B 需比 R/G 高出多少才判为蓝", "color_rule"),
    "angle_thickness_pattern": ("角度厚度格式正则", "如 1:5-17 → 角度 1:5、厚度 17；第三段可缺省", "regex"),
    "angle_format": ("角度写法", "slope=斜坡比(1:5)；degree=直接角度值", "select",
                     ["slope", "degree"]),
    "thickness_unit": ("厚度单位", "厚度取值的单位，只用于显示", "select",
                       ["mm", "cm"]),
    "missing_thickness": ("未标厚度时", "treat-as-angle=保留角度、厚度记「未识别」；reject=整条丢弃", "select",
                          ["treat-as-angle", "reject"]),
    "require_both_heights": ("要求左右高成对", "缺一侧就记问题，不拿单值充当两边", "bool"),
    "require_angle_thickness": ("要求角度厚度", "缺角度/厚度时记问题（不丢弃该部件）", "bool"),
    "max_diff_height_ratio": ("左右高差告警比例", "0=不校验；>0 时左右高差超该比例记为问题", "num"),
}

# 下拉值 → 中文（前端一律显示中文，不露 y / order-by-side 这类英文枚举）
VALUE_LABELS = {
    "height_pair_strategy": {
        "auto": "自动（先按坐标，不足一半退回顺序）",
        "y": "只按像素坐标",
        "order-by-side": "只按先左后右顺序",
    },
    "missing_thickness": {
        "treat-as-angle": "保留角度、厚度记「未识别」",
        "reject": "视为非法丢弃",
    },
    "angle_format": {"slope": "斜坡比（1:5）", "degree": "角度值"},
    "section_split": {"vertical": "上下切两段", "horizontal": "左右切两段"},
    "height_color": {"green": "绿色", "blue": "蓝色", "red": "红色"},
    "angle_color": {"blue": "蓝色", "green": "绿色", "red": "红色"},
    "side_by": {"x_midline": "按分区中线（左半=左侧）"},
    # 单位是行业通用写法（mm/cm 车间都这么叫），保留原样不算「露英文」
    "thickness_unit": {"mm": "毫米（mm）", "cm": "厘米（cm）"},
}

# 内部枚举值的中文兜底（结果/回显里出现英文时用）
_PAIR_STRATEGY_CN = {
    "grouped-by-model": "模型按部件分组（无需配对）",
    "y": "按像素坐标分块",
    "order-by-side": "按先左后右出现顺序",
}

# 颜色阈值三个子字段的中文名（height_color_rule / angle_color_rule 共用一套后缀）
_COLOR_SUB = {
    "min": ("颜色下限", "该颜色通道的最小值，低于此值不算这个颜色"),
    "over_r": ("比红色至少高", "该通道需比 R 通道高出多少才判为该颜色"),
    "over_g": ("比绿色至少高", "该通道需比 G 通道高出多少才判为该颜色"),
    "over_b": ("比蓝色至少高", "该通道需比 B 通道高出多少才判为该颜色"),
}


def _color_rule_items(path, label, value, main_key):
    """把一个颜色阈值对象拆成三条中文数字项（不再让前端猜嵌套结构）。"""
    val = value if isinstance(value, dict) else {}
    suffix = {"g": ("over_r", "over_b"), "b": ("over_r", "over_g"),
              "r": ("over_g", "over_b")}[main_key]
    subs = [("min", "%s 底线（%s 通道最小值）" % (label, main_key.upper())),
            (suffix[0], "需比 %s 通道至少高（%s）" % (
                "R" if suffix[0] == "over_r" else "G", main_key.upper())),
            (suffix[1], "需比 %s 通道至少高（%s）" % (
                "B" if suffix[1] == "over_b" else "G", main_key.upper()))]
    out = []
    for sk, lab in subs:
        k = "%s_%s" % (main_key, sk)
        out.append({
            "path": "%s.%s" % (path, k),
            "label": lab,
            "desc": _COLOR_SUB[sk][1],
            "control": "num",
            "value": val.get(k),
        })
    return out


def panel_face_param_items(rules=None):
    """把整份面芯材规则拆成**扁平中文表单项**，前端照着渲染即可。

    每项: {path（点号路径，前端按它回填规则）, label（中文名）, desc（中文说明）,
            control（bool/num/text/regex/list/select/sections）, value, options}

    ★ 为什么在后端拆结构：嵌套的 height_color_rule 有三个子键、face_sections 是数组，
    让 JS 去猜结构 = 迟早漏项、露英文键。后端拆好，前端只负责画控件。
    """
    r = rules or panel_face_rules()
    items = []
    for key, spec in PARAM_SPECS.items():
        label, desc, control = spec[0], spec[1], spec[2]
        opts = None
        if len(spec) > 3:
            opts = [{"value": v, "label": VALUE_LABELS.get(key, {}).get(v, v)}
                    for v in spec[3]]
        val = r.get(key)
        if control == "color_rule":
            mkey = "g" if "height" in key else "b"
            items.extend(_color_rule_items(key, label, val, mkey))
            continue
        if control == "kv":
            # 分段含义这种「小字典」也拆成中文项，不给前端猜结构的机会
            val = val if isinstance(val, dict) else {}
            for sk, slab, sdesc in (("series", "部件序号取第几段", "编号里哪一段是部件序号"),
                                    ("face", "面序号取第几段", "编号里哪一段是面序号")):
                items.append({"path": "%s.%s" % (key, sk),
                              "label": slab, "desc": sdesc,
                              "control": "num", "value": val.get(sk), "options": None})
            continue
        items.append({"path": key, "label": label, "desc": desc,
                      "control": control, "value": val, "options": opts})
    return items


def set_param_path(rules, path, value):
    """按点号路径写回规则（`height_color_rule.g_min` 这类嵌套键用得上）。

    只允许写 PARAM_SPECS 已登记的一级键（或颜色阈值的子键），
    其它路径一律拒绝 —— 防止前端手滑把整份规则写坏。
    """
    p = str(path or "").strip()
    if not p:
        return False, "参数路径为空"
    segs = p.split(".")
    # ★ 2026-11-17：原「任务说明 / 提示词」人工覆盖分支已删除（用户口径：没法人工编辑，
    #   这块提示词要删掉）。现在只允许写 PARAM_SPECS 登记的参数，其它一律拒绝。
    if segs[0] not in PARAM_SPECS:
        return False, "未登记的参数：%s" % segs[0]
    if len(segs) == 2:
        parent = PARAM_SPECS[segs[0]]
        if parent[2] == "kv":
            if segs[1] not in ("series", "face"):
                return False, "未知子参数：%s" % segs[1]
            base = rules.get(segs[0])
            if not isinstance(base, dict):
                base = {}
            try:
                base[segs[1]] = int(value)
            except (TypeError, ValueError):
                return False, "分段序号必须是整数：%r" % (value,)
            rules[segs[0]] = base
            return True, ""
        if parent[2] != "color_rule" or segs[1] not in (
                "min", "over_r", "over_g", "over_b",
                "g_min", "b_min", "g_over_r", "g_over_b",
                "b_over_r", "b_over_g", "r_over_g", "r_over_b"):
            return False, "未知子参数：%s" % segs[1]
        base = rules.get(segs[0])
        if not isinstance(base, dict):
            base = {}
        base[segs[1]] = value
        rules[segs[0]] = base
        return True, ""
    if len(segs) > 2:
        return False, "路径层级过深：%s" % p
    rules[segs[0]] = value
    return True, ""


def _split_words(raw):
    """中文/英文分隔符统一切词：逗号、分号、顿号、空白。"""
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    s = str(raw or "")
    return [x.strip() for x in re.split(r"[,，;；、\s]+", s) if x.strip()]


def _parse_sections(raw):
    """把「分区 = 标题词…」多行文本解析成 [{key,title_words}]。"""
    out = []
    for line in str(raw or "").splitlines():
        m = re.match(r"^([^\s=]+)\s*=\s*(.+)$", line.strip())
        if m:
            out.append({"key": m.group(1).strip(),
                        "title_words": _split_words(m.group(2))})
    return out


def apply_form_values(rules, form):
    """把前端表单的原始值（全是字符串/布尔）归一成合法规则对象。

    返回 (rules, errors)。类型转换、词表切分、分区文本解析都在后端做；
    前端只负责把 `[data-pfpath]` 的原始值收集成 map。
    `face_sections` 清空时保留原分区，避免用户误删整块规则。
    """
    r = copy.deepcopy(rules if isinstance(rules, dict) else {})
    if not isinstance(form, dict):
        return r, ["表单必须是对象"]
    errors = []
    for path, raw in form.items():
        p = str(path or "").strip()
        segs = p.split(".")
        spec = PARAM_SPECS.get(segs[0]) if segs else None
        if not spec:
            errors.append("未登记的参数：%s" % p)
            continue
        control = spec[2]
        if control == "sections":
            sections = _parse_sections(raw)
            if not sections:
                continue
            value = sections
        elif control == "list":
            value = _split_words(raw)
        elif control == "num":
            try:
                value = float(raw)
            except (TypeError, ValueError):
                value = 0
        elif control == "bool":
            if isinstance(raw, bool):
                value = raw
            else:
                value = str(raw or "").strip().lower() in ("1", "true", "on", "yes", "是")
        elif control == "kv" or (control == "color_rule" and len(segs) == 2):
            try:
                value = float(raw)
            except (TypeError, ValueError):
                value = 0
        else:
            value = "" if raw is None else str(raw)
        ok, err = set_param_path(r, p, value)
        if not ok:
            errors.append(err)
    return r, errors


def face_label(key):
    """分区键 → 中文（SS → SS面芯材图）。

    ★ 未知键一律返回「未识别」，**不编**（曾把编号里的面序号段 "2" 编成
    「2面芯材图」—— 那是 PT33-2 的第 3 段，不是分区）。
    """
    k = str(key or "").strip().upper()
    if not k:
        return UNRECOGNIZED
    return FACE_LABELS.get(k, UNRECOGNIZED)


def param_specs():
    """前端参数面板用：中文名 / 说明 / 控件 / 可选值（含中文枚举）。"""
    out = {}
    for k, spec in PARAM_SPECS.items():
        d = {"label": spec[0], "desc": spec[1], "control": spec[2]}
        if len(spec) > 3:
            vals = spec[3]
            d["options"] = [{"value": v, "label": VALUE_LABELS.get(k, {}).get(v, v)}
                            for v in vals]
        out[k] = d
    return out


def panel_face_rules():
    """取当前生效的面芯材规则（库覆盖 + 代码默认）。库不可用 → 默认值。

    ★ 2026-11-13：返回**深拷贝**。旧写法 `dict(DEFAULT_PANEL_FACE_RULES)` 只拷顶层，
      嵌套子字典（`height_color_rule` 等）仍与模块级常量共享同一对象 ——
      调用方（前端保存路径 / 测试 `set_param_path`）按点号写回子键时，
      会**改掉 DEFAULT_PANEL_FACE_RULES 本身**，本进程后续所有解析都按错阈值算。
      实测：`set_param_path(r,"height_color_rule.g_min",100)` 之后
      `DEFAULT_PANEL_FACE_RULES["height_color_rule"]["g_min"]` 从 90 变 100。
    """
    try:
        from backend import biz_rule_store as _brs
        r = _brs.get(RULE_KEY)
        if isinstance(r, dict) and r:
            r = json.loads(json.dumps(r))
            # ★ 2026-11-17：剔除已废弃的「人工覆盖整段文本」键。
            #   老库（biz_rule_store）里可能还存着 task_spec_text / prompt_block_text，
            #   留着会让「面芯材每个顶层键都要有中文名」的护栏一直红，也会诱导调用方
            #   以为还能靠它改提示词 —— 这里统一在读取侧丢弃，不做数据迁移也能自愈。
            for _dead in ("task_spec_text", "prompt_block_text"):
                r.pop(_dead, None)
            return r
    except Exception:                                        # noqa: BLE001
        pass
    return json.loads(json.dumps(DEFAULT_PANEL_FACE_RULES))


# ============================================================ 解析：角度厚度
def parse_angle_thickness(text, rules=None):
    """把 `1:5-17` 这类蓝字解析成 (angle, thickness)。

    · `1:5-17` → ("1:5", 17.0)
    · `9:1`    → ("9:1", None)   ← 只标角度不标厚度（实测同图并存）
    · 完全不合格式 → (None, None)，调用方据此记 issue，**不猜**。

    第三段缺失时是否放行由 `missing_thickness` 决定（treat-as-angle | reject）。
    """
    r = rules or panel_face_rules()
    pat = r.get("angle_thickness_pattern") or DEFAULT_PANEL_FACE_RULES["angle_thickness_pattern"]
    s = str(text or "").strip()
    if not s:
        return None, None
    m = re.search(pat, s)
    if not m:
        return None, None
    a1, a2 = m.group(1), m.group(2)
    t = m.group(3) if m.lastindex and m.lastindex >= 3 else None
    if (r.get("angle_format") or "slope") == "degree":
        angle = a1 if a2 is None else "%s:%s" % (a1, a2)
    else:
        angle = "%s:%s" % (a1, a2) if a2 is not None else str(a1)
    if t is None:
        # 缺厚度：默认按「只有角度」保留，别把合法标注判成垃圾
        if (r.get("missing_thickness") or "treat-as-angle") == "reject":
            return None, None
        return angle, None
    try:
        return angle, float(t)
    except (TypeError, ValueError):
        return angle, None


# ============================================================ 提示词：规则 → VLM
def build_prompt_block(rules=None):
    """把规则拼成给 VLM 的「本次必须按这套口径读图」提示块。

    这是「前端规则 → 大模型」的唯一边界：规则变了，提示词跟着变，
    模型不会再按自己的通用理解去猜颜色含义。
    """
    r = rules or panel_face_rules()
    if not r.get("enabled", True):
        return ""
    prefixes = "、".join(r.get("code_prefixes") or [])
    secs = "；".join(
        "%s = 标题含「%s」" % (s.get("key"), "/".join(s.get("title_words") or []))
        for s in (r.get("face_sections") or [])
    ) or "（未配置分区）"
    return "\n".join([
        "【本图册专用识别口径（必须严格执行，不得按通用理解改写）】",
        "1. 分区：%s。" % secs,
        "2. 部件名口径：**所有以 %s 开头的编号就是部件名称**（原样保留连字符与数字，"
        "例如 PT33-2、PF24-1），不要改写成中文名、不要合并、不要编造。" % (prefixes or "（未配置）"),
        "3. 尺寸口径：**绿色数字** = 该部件的「左边高」与「右边高」，同一部件左右成对出现；"
        "位于分区左半的绿字是左边高，右半是右边高。",
        "4. 角度厚度口径：**蓝色数字** = 「角度-厚度」，写法形如 `%s`，"
        "冒号前为角度、横杠后为厚度(%s)。"
        % (r.get("angle_thickness_pattern") and "1:5-17" or "角度-厚度",
           r.get("thickness_unit") or "mm"),
        "5. 输出必须**一个部件一条记录**：把该编号对应的左边高、右边高、角度、厚度"
        "全部写在同一条里（你直接看得见哪个数字属于哪个部件，不要拆成散装数字清单）。"
        "**禁止估算或补齐**：读不到的字段留空并在 note 里说明原因。",
    ])


def build_grouped_schema_hint(rules=None):
    """给 VLM 的 JSON 结构样例（一条一个部件）。

    ★ 这是「配对正确率」的根：把「哪个绿字属于哪个部件」的判断交给**看得见图的
    模型**，而不是让模型吐散装数字、由我们事后按 xy/顺序猜。实测散装清单模式下
    55 个绿字对 32 个编号，怎么配都有错位（PF26-1 右高被配成 129）。
    """
    r = rules or panel_face_rules()
    return (
        '{"parts": [{"code": "<PT/PF编号原样>", "section": "SS|PS",\n'
        '            "left_height": <绿色左边高数字,读不到填 null>,\n'
        '            "right_height": <绿色右边高数字,读不到填 null>,\n'
        '            "angle_thickness": "<蓝色原文，如 1:5-17 或 9:1，读不到填 null>",\n'
        '            "y": <该部件所在行的像素纵坐标,可选>}]}'
    )


def task_spec(rules=None):
    """把识别规则整理成**可直接执行**的中文任务说明（四步 + 输出格式 + 铁律）。

    前端「任务说明」区直接展示它，用户能一眼看清「这条规则到底要模型干什么」，
    并且和提示词、参数面板同源（都从同一份 rules 派生）。
    """
    r = rules or panel_face_rules()
    pf = "、".join(r.get("code_prefixes") or []) or "（未配置）"
    secs = "；".join(
        "%s = 标题含「%s」" % (face_label(s.get("key")), "/".join(s.get("title_words") or []))
        for s in (r.get("face_sections") or [])
    ) or "（未配置分区）"
    unit = r.get("thickness_unit") or "mm"
    g_min = (r.get("height_color_rule") or {}).get("g_min", 90)
    b_min = (r.get("angle_color_rule") or {}).get("b_min", 90)
    both = "必须成对，缺一侧记「%s」" % UNRECOGNIZED if r.get(
        "require_both_heights", True) else "允许缺一侧"
    miss_t = r.get("missing_thickness") or "treat-as-angle"
    miss_t_cn = VALUE_LABELS["missing_thickness"].get(miss_t, miss_t)
    return "\n".join([
        "【任务说明】按下列四条规则读取 SS面/PS面芯材图，逐条输出部件明细。",
        "① 定位分区：在图纸中定位并识别「SS面芯材图」与「PS面芯材图」，"
        "明确标注各自位置及对应区域（%s）。" % secs,
        "② 读部件名：读取图中所有以 %s 开头的编号，作为**部件名称**，"
        "汇总为部件明细清单（原样保留连字符与数字，如 PT33-2、PF24-1，"
        "不改成中文名、不合并、不编造）。" % pf,
        "③ 读高度：读取标注的**绿色数字**（G≥%s 判定为绿）作为部件尺寸，"
        "分别对应「左侧高度」与「右侧高度」；%s。" % (g_min, both),
        "④ 读角度厚度：读取标注的**蓝色数字**（B≥%s 判定为蓝）作为部件角度与厚度，"
        "格式为「角度：数值-厚度」，例如 1:5-17 表示角度 1:5、厚度 17（单位 %s）；"
        "只有角度没标厚度时，%s。" % (b_min, unit, miss_t_cn),
        "",
        "【输出格式】按部件逐条列出，每条固定六列（顺序不可改）：",
        "  " + " | ".join(label for _k, label in OUTPUT_FIELDS),
        "  · 「所属芯材图」一列只能写「SS面芯材图」或「PS面芯材图」；",
        "  · 「厚度」单位为 %s，只写数值。" % unit,
        "",
        "【铁律】**无法识别的项一律写「%s」**，不得推测、不得补全、不得留空；"
        "同一编号只出现一行，不重复、不遗漏。" % UNRECOGNIZED,
    ])


def to_chinese_parts(parts):
    """把 `extract_panel_face` 的部件对象转成**纯中文键值行**（给界面/导出）。

    返回: [{"部件名称": "PT33-2", "所属芯材图": "SS面芯材图",
            "左侧高度": "223", "右侧高度": "未识别", "角度": "1:5", "厚度": "17"}]

    取值口径（用户口径，2026-11-13）：
      · 读到数值 → 用 `fmt_num` 去掉多余小数（223.0 → 223），不显示浮点尾巴；
      · 没读到 / None / 空串 → **一律「未识别」**，不显示 0、不显示「-」、不显示 null。
    """
    from common.num_parse import fmt_num, to_float

    def _cell_num(v):
        f = to_float(v, None)
        return fmt_num(f, UNRECOGNIZED) if f is not None else UNRECOGNIZED

    def _cell_txt(v):
        s = str(v if v is not None else "").strip()
        return s if s else UNRECOGNIZED

    rows = []
    for p in parts or []:
        rows.append({
            "部件名称": _cell_txt(p.get("name") or p.get("code")),
            "所属芯材图": face_label(p.get("face") or p.get("section")),
            "左侧高度": _cell_num(p.get("left_height")),
            "右侧高度": _cell_num(p.get("right_height")),
            "角度": _cell_txt(p.get("angle")),
            "厚度": _cell_num(p.get("thickness")),
            # 附注：仅当该行有校验问题时给出，界面可折叠显示
            "备注": "；".join(p.get("issues") or []) or "",
        })
    return rows



# ============================================================ 归一：转录 → 部件明细
def _ok_code(tok, rules):
    """token 是否命中编号规则；命中返回 (full_code, series, face)。"""
    pat = rules.get("code_pattern") or DEFAULT_PANEL_FACE_RULES["code_pattern"]
    s = str(tok or "").strip()
    if not s:
        return None
    flags = 0 if rules.get("code_case_sensitive") else re.IGNORECASE
    m = re.match(pat, s, flags)
    if not m:
        return None
    return s, m.group(2), (m.group(3) if m.lastindex and m.lastindex >= 3 else None)


def _f(v):
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def extract_panel_face(items, rules=None, section=None):
    """把 VLM 转录的标注项归一成部件明细。

    items: [{"code": "PT33-2", "kind": "code|height|angle",
             "text": "1:5-17", "x": 120, "y": 300, "side": "left|right"}]
           —— x/y 缺省时退化为「按出现顺序配对」，此时 `side` 必填否则判不了左右。

    返回:
      {"parts": [{code, name, left_height, right_height, angle, thickness,
                  face, issues}], "issues": [...], "rules_echo": {...}}

    `rules_echo` 回传本次生效的关键规则（前端据此逐项对照，证明「规则 ↔ 结果」同源）。
    """
    r = rules or panel_face_rules()
    out_issues = []
    parts = []

    # ---------- 1. 编号：规则命中才收，未命中原样进 issues ----------
    codes = []
    for it in items or []:
        kind = str(it.get("kind") or "").strip().lower()
        if kind not in ("code", "part", "name"):
            continue
        hit = _ok_code(it.get("code") or it.get("text"), r)
        if not hit:
            out_issues.append({
                "level": "warn", "field": "code",
                "msg": "编号不匹配规则前缀 %s，已忽略" % (r.get("code_prefixes") or []),
                "raw": str(it.get("code") or it.get("text") or ""),
            })
            continue
        code, series, face = hit
        codes.append({"code": code, "series": series, "face": face,
                      "x": it.get("x"), "y": it.get("y"),
                      "section": it.get("section") or section})

    # ---------- 2a. 分组模式（主路径）：模型直接按部件给出完整一行 ----------
    # ★ 2026-11-12 实测得出的结论：让模型输出「扁平数字列表」再由我们配对，
    #   本身就是错的 —— 模型看得见图，它知道哪个绿字属于哪个部件；我们事后
    #   靠 xy/顺序猜，只会把 PF26-1 配到 129 这种串位错误固化下来（真实转录里
    #   55 个绿字对 32 个编号，本身就是数量不对等，怎么配都有错）。
    #   所以主路径改为：**要求模型一条一个部件**，把 left/right/angle/thickness
    #   直接写在同一个对象里；本函数只做规则校验（编号合法、绿蓝数字合法、
    #   缺字段报 issue），不再替模型做配对。
    grouped = []
    for it in items or []:
        if str(it.get("kind") or "").strip().lower() not in ("part", "row", "grouped"):
            continue
        hit = _ok_code(it.get("code") or it.get("name"), r)
        if not hit:
            out_issues.append({
                "level": "warn", "field": "code",
                "msg": "编号不匹配规则前缀 %s，已忽略" % (r.get("code_prefixes") or []),
                "raw": str(it.get("code") or it.get("name") or ""),
            })
            continue
        code, series, face = hit
        lh = _f(it.get("left_height") if it.get("left_height") is not None
                else it.get("left"))
        rh = _f(it.get("right_height") if it.get("right_height") is not None
                else it.get("right"))
        raw_a = it.get("angle_thickness") or it.get("angle_raw")
        if raw_a is None and (it.get("angle") or it.get("thickness") is not None):
            # 模型可能把角度/厚度拆成两列给出
            _a = str(it.get("angle") or "").strip()
            _t = it.get("thickness")
            raw_a = "%s-%s" % (_a, _t) if (_a and _t is not None) else _a
        ang, th = parse_angle_thickness(raw_a, r) if raw_a else (None, None)
        grouped.append({"code": code, "series": series, "face": face,
                        "section": it.get("section") or section,
                        "left_height": lh, "right_height": rh,
                        "angle": ang, "thickness": th,
                        "angle_raw": (str(raw_a).strip() if raw_a else None),
                        "y": it.get("y")})

    if grouped:
        # 分组模式：逐行校验（不配对、不补齐），有缺就如实报
        for g in grouped:
            iss = []
            if r.get("require_both_heights", True) and (g["left_height"] is None
                                                        or g["right_height"] is None):
                iss.append("左右高未成对（左=%s 右=%s）" % (g["left_height"], g["right_height"]))
                out_issues.append({"level": "warn", "field": "height", "code": g["code"],
                                   "msg": "左右高未成对", "left": g["left_height"],
                                   "right": g["right_height"]})
            ratio = _f(r.get("max_diff_height_ratio"))
            if (ratio and g["left_height"] is not None and g["right_height"] is not None
                    and max(g["left_height"], g["right_height"]) > 0):
                if abs(g["left_height"] - g["right_height"]) / max(g["left_height"], g["right_height"]) > ratio:
                    iss.append("左右高差超阈值 %.0f%%" % (ratio * 100))
            if g["angle"] is None and g["angle_raw"]:
                out_issues.append({"level": "warn", "field": "angle", "code": g["code"],
                                   "msg": "蓝色标注不符合「角度-厚度」格式，已忽略",
                                   "raw": g["angle_raw"]})
            elif g["angle"] is not None and g["thickness"] is None:
                iss.append("只标角度、未标厚度（%s）" % g["angle_raw"])
                out_issues.append({"level": "info", "field": "thickness", "code": g["code"],
                                   "msg": "该标注只有角度没有厚度", "raw": g["angle_raw"]})
            parts.append({
                "code": g["code"], "name": g["code"],
                "series": g["series"],
                # ★ `face` 必须是 SS/PS 分区（「所属芯材图」一列要用它）。
                #   编号第 3 段（PT33-2 的 "2"）是**编号内的面序号**，另存 `code_face`；
                #   两者混用曾把「所属芯材图」显示成「2面芯材图」。
                #   分区真拿不到就留 None → 前端显示「未识别」，**不拿序号冒充分区**。
                "face": g.get("section") or None,
                "code_face": g["face"],
                "section": g["section"],
                "left_height": g["left_height"], "right_height": g["right_height"],
                "angle": g["angle"], "thickness": g["thickness"],
                "angle_raw": g["angle_raw"], "issues": iss,
            })
        return {
            "parts": parts,
            "issues": out_issues,
            "rules_echo": {
                "code_prefixes": list(r.get("code_prefixes") or []),
                "code_pattern": r.get("code_pattern"),
                "height_color": r.get("height_color"),
                "angle_color": r.get("angle_color"),
                "angle_thickness_pattern": r.get("angle_thickness_pattern"),
                # 分组模式：配对由模型完成（它看得见图），所以没有「配对策略」问题
                "pair_strategy": "grouped-by-model",
                "pairs_complete": sum(1 for p in parts
                                      if p["left_height"] is not None
                                      and p["right_height"] is not None),
                "requirement": "编号=部件名；绿字=左/右高；蓝字=角度-厚度",
            },
        }

    # ---------- 2b. 扁平列表模式（兜底）：模型只吐了散装数字，需要排序配对 ----------
    # 这条路径**永远不可完全信任**：数量对不上时怎么配都有错。因此它一律报 warn
    # （见下方 `height_pair_strategy` 处理），并在 `rules_echo.pair_strategy` 里
    # 明确写出用了哪种近似，前端据此提示「本批左右高需人工复核」。
    left, right, angles = [], [], []
    for it in items or []:
        kind = str(it.get("kind") or "").strip().lower()
        if kind in ("height", "green"):
            v = _f(it.get("text") if it.get("text") is not None else it.get("value"))
            if v is None:
                out_issues.append({"level": "warn", "field": "height",
                                   "msg": "绿色数字不是数值，已忽略",
                                   "raw": str(it.get("text") or it.get("value") or "")})
                continue
            rec = {"v": v, "x": it.get("x"), "y": it.get("y"),
                   "section": it.get("section") or section,
                   "side": (str(it.get("side") or "").strip().lower() or None)}
            (right if rec["side"] == "right" else left).append(rec)
        elif kind in ("angle", "blue", "angle_thickness"):
            raw = str(it.get("text") if it.get("text") is not None else (it.get("value") or ""))
            ang, th = parse_angle_thickness(raw, r)
            if ang is None and th is None:
                out_issues.append({"level": "warn", "field": "angle",
                                   "msg": "蓝色标注不符合「角度-厚度」格式，已忽略",
                                   "raw": raw})
                continue
            angles.append({"angle": ang, "thickness": th, "raw": raw,
                           "x": it.get("x"), "y": it.get("y"),
                           "section": it.get("section") or section})

    # ---------- 3. 左右高配对：两种策略，先按 y，配不成再按出现顺序 ----------
    # ★ 2026-11-12 两次实测教训（两次跑同一张图，结果差异极大）：
    #   · 让 VLM 报像素 y，它并不稳定：第一次 32 组全成对，第二次只成 12 组，
    #     同一部件左右两个绿字的 y 差能被报成几十上百像素。
    #   · 更早的写法「每个左值找最近的右值」在整齐序列上整体串位
    #     （左第 10 个配右第 1 个 → PF26-1 右=129、PF28-2 右=1807）。
    #   结论：**像素坐标只能当辅助，不能当唯一依据**。因此：
    #     ① 先用 y 聚类配对（y 齐时最准，能正确处理「同一行两个部件」）；
    #     ② 成对数明显偏少（< 编号数的一半）或 y 缺失 → 判定 y 不可信，
    #        退回**按出现顺序左右交替**（这是图册的真实排布：每个部件先左后右）；
    #     ③ 用了哪种策略写进 `pair_strategy` 回报前端，让用户知道这批数据可信度。
    tol = _f(r.get("pair_y_tolerance")) or 40.0

    def _y(v):
        try:
            f = float(v)
            return f if f == f else None          # 排除 nan
        except (TypeError, ValueError):
            return None

    def _pair_by_y():
        rows = []                                  # [{"y":…, "left":…, "right":…}]
        for side_name, col in (("left", left), ("right", right)):
            for rec in col:
                yy = _y(rec.get("y"))
                if yy is None:
                    rows.append({"y": None,
                                 "left": rec if side_name == "left" else None,
                                 "right": rec if side_name == "right" else None})
                    continue
                host = None
                for rr in rows:
                    if rr["y"] is not None and abs(rr["y"] - yy) <= tol:
                        host = rr
                        break
                if host is None:
                    host = {"y": yy, "left": None, "right": None}
                    rows.append(host)
                if host[side_name] is None:
                    host[side_name] = rec
                else:
                    # 同一 y 有两个同侧绿字 = 同一行里两个不同部件，另起一行
                    rows.append({"y": yy,
                                 "left": rec if side_name == "left" else None,
                                 "right": rec if side_name == "right" else None})
        rows.sort(key=lambda x: (x["y"] is None, x["y"] if x["y"] is not None else 0))
        complete = sum(1 for x in rows if x["left"] and x["right"])
        return [(x["left"], x["right"]) for x in rows], complete

    def _pair_by_order():
        """按出现顺序左右交替配对：图册里每个部件都是「先左后右」两个绿字。

        实现上把左右两列各自按输入顺序排列，再逐位配对——左 i ↔ 右 i。
        少一侧时该位留空（不借用别的部件的值）。
        """
        n = max(len(left), len(right))
        out = []
        for i in range(n):
            out.append((left[i] if i < len(left) else None,
                        right[i] if i < len(right) else None))
        complete = sum(1 for a, b in out if a and b)
        return out, complete

    paired, n_y = _pair_by_y()
    mode = str(r.get("height_pair_strategy") or "auto").strip().lower()
    strategy = "y"
    n_used = n_y
    if mode == "order-by-side":
        paired, _n_o = _pair_by_order()
        strategy = "order-by-side"
        n_used = _n_o
    elif mode == "y":
        pass                                     # 强制 y，不做回退（用户明确要）
    else:
        # auto：y 配出来的完整对不足一半 → y 不可信，退回顺序配对
        if left and right and n_y < max(1, (len(codes) or 1) // 2):
            paired_o, n_o = _pair_by_order()
            if n_o > n_y:
                paired, strategy, n_used = paired_o, "order-by-side", n_o
    if not paired:
        # 全空（比如只有左没有右）：仍按顺序摆出，让每个编号都有位置可对齐
        paired = _pair_by_order()[0]
        strategy = "order-by-side"
        n_used = sum(1 for a, b in paired if a and b)
    # ★ 扁平兜底路径**一律** warn：不管这次是按 y 还是按顺序配的，只要模型给的是
    #   散装数字（没按部件分组），配对结果就不是模型判断的，而是我们事后猜的。
    #   实测散装清单 55 绿字 / 32 编号，y 就算「齐」也一样会串位（PF26-1 → 129）。
    out_issues.append({
        "level": "warn", "field": "height", "msg":
        "模型只给了散装绿字（未按部件分组），左右高按%s配对，结果需人工复核；"
        "建议重跑并要求模型**一条一个部件**输出" % (
            "像素 y 分块" if strategy == "y" else "出现顺序近似"),
    })

    # ---------- 4. 组装部件明细：编号 i 对第 i 组高度 ----------
    for i, c in enumerate(codes):
        p_l = paired[i] if i < len(paired) else (None, None)
        lh = p_l[0]["v"] if p_l[0] else None
        rh = p_l[1]["v"] if p_l[1] else None
        iss = []
        if r.get("require_both_heights", True):
            if lh is None or rh is None:
                iss.append("左右高未成对（左=%s 右=%s）" % (lh, rh))
                out_issues.append({"level": "warn", "field": "height", "code": c["code"],
                                   "msg": "左右高未成对", "left": lh, "right": rh})
        ratio = _f(r.get("max_diff_height_ratio"))
        if ratio and lh is not None and rh is not None and max(lh, rh) > 0:
            if abs(lh - rh) / max(lh, rh) > ratio:
                iss.append("左右高差超阈值 %.0f%%" % (ratio * 100))
        ang = angles[i] if i < len(angles) else None
        if ang is None and r.get("require_angle_thickness"):
            iss.append("缺角度/厚度")
            out_issues.append({"level": "warn", "field": "angle", "code": c["code"],
                               "msg": "缺角度/厚度"})
        elif ang is not None and ang.get("thickness") is None:
            iss.append("只标角度、未标厚度（%s）" % ang.get("raw"))
            out_issues.append({"level": "info", "field": "thickness", "code": c["code"],
                               "msg": "该标注只有角度没有厚度", "raw": ang.get("raw")})
        parts.append({
            "code": c["code"],
            "name": c["code"],            # 口径：编号即部件名（前端可改名不改键）
            "series": c["series"],
            # 同分组分支：`face` = SS/PS 分区；编号内的面序号另存 code_face
            "face": c.get("section") or None,
            "code_face": c["face"],
            "section": c["section"],
            "left_height": lh,
            "right_height": rh,
            "angle": ang["angle"] if ang else None,
            "thickness": ang["thickness"] if ang else None,
            "angle_raw": ang["raw"] if ang else None,
            "issues": iss,
        })

    # 数量不匹配不隐瞒：编号 32 个、角度 26 个 → 明写出来
    if len(codes) and len(angles) != len(codes):
        out_issues.append({"level": "info", "field": "angle",
                           "msg": "编号 %d 个 / 角度厚度 %d 条，按出现顺序对齐，多出的不补"
                                  % (len(codes), len(angles))})
    if len(codes) and len(paired) != len(codes):
        out_issues.append({"level": "info", "field": "height",
                           "msg": "编号 %d 个 / 高对 %d 组，按出现顺序对齐"
                                  % (len(codes), len(paired))})

    return {
        "parts": parts,
        "issues": out_issues,
        "rules_echo": {
            "code_prefixes": list(r.get("code_prefixes") or []),
            "code_pattern": r.get("code_pattern"),
            "height_color": r.get("height_color"),
            "angle_color": r.get("angle_color"),
            "angle_thickness_pattern": r.get("angle_thickness_pattern"),
            "pair_y_tolerance": tol,
            "height_pair_strategy": mode,
            # 本次实际用了哪种配对策略：前端据此判断这批左右高可信度
            #   y             = 按像素 y 聚类（最准，同一行多部件也能分）
            #   order-by-side = y 不可信，退回「先左后右」出现顺序
            "pair_strategy": strategy,
            "pairs_complete": n_used,
            "requirement": "编号=部件名；绿字=左/右高；蓝字=角度-厚度",
        },
    }
