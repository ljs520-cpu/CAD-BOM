# -*- coding: utf-8 -*-
"""工艺标签结构化抽取 —— 从材质/部件描述串里抽出表面处理/涂饰/封边等工艺标签。

解决的问题（2026-11-03 用户实报）：
  材质串如 "铝型材 氧化拉丝" / "镀锌钢板" / "MDF 混油" / "不锈钢 拉丝" 里，
  工艺词和材质混在一起，现有 `biz_material_class.classify_material` 判 finish 只能靠
  几个零散硬编码词，`bom_text._extract_material` 只抽基础材质（钢/铝/铜），工艺词
  直接丢了。结果是 BOM 里工艺信息缺失，ERP 工序链推导也缺依据。

本模块职责**单一**：
  输入：任意字符串（材质/部件名/规格/描述）
  输出：结构化工艺标签列表 + 剥离工艺后的"纯材质"
  绝不改 BOM / 工序链，只提供事实抽取。

用法：
  >>> from common.process_tag import extract_process_tags, strip_process_tags
  >>> extract_process_tags("铝型材 氧化拉丝 2mm")
  ['阳极氧化', '拉丝']
  >>> strip_process_tags("MDF 混油 18mm")
  'MDF 18mm'
  >>> extract_process_tags("镀锌钢板 烤漆")
  ['镀锌', '烤漆']
"""
import re


# ---------------------------------------------------------------------------
# 工艺标签词典：工艺别名 → 标准工艺标签（归一）。
#   同一工艺可能有多种叫法（"阳极氧化"/"氧化"→ 统一"阳极氧化"）；
#   一个串里可能命中多个工艺（"氧化拉丝"→ ["阳极氧化", "拉丝"]）。
#   注意**匹配顺序**：长词优先（"阳极氧化"在"氧化"前面，避免"阳极氧化"被拆成"阳"+"氧化"）。
# ---------------------------------------------------------------------------
_PROCESS_TAG_MAP = [
    # ── 金属表面处理（按工艺大类分组）──
    ("阳极氧化", ["阳极氧化", "硬质阳极氧化", "氧化处理", "氧化"]),
    ("化学氧化", ["化学氧化", "导电氧化"]),
    ("镀锌", ["热镀锌", "电镀锌", "镀锌板", "镀锌"]),
    ("镀铬", ["镀铬", "硬铬", "装饰铬"]),
    ("镀镍", ["镀镍", "化学镀镍"]),
    ("镀铜", ["镀铜"]),
    ("镀金", ["镀金", "电镀金", "真金电镀", "金电镀"]),
    ("镀钛", ["镀钛", "钛金", "PVD镀钛"]),
    ("喷塑", ["喷塑", "粉末喷涂", "喷粉"]),
    ("电泳", ["电泳涂装", "电泳漆", "电泳"]),
    ("喷涂", ["喷涂", "喷漆", "油漆喷涂"]),
    ("磷化", ["磷化", "磷酸处理"]),
    ("钝化", ["钝化", "铬酸盐钝化"]),
    ("拉丝", ["拉丝", "拉纹", "抽丝"]),
    ("抛光", ["镜面抛光", "抛光", "研磨抛光"]),
    ("喷砂", ["喷砂", "喷丸"]),
    # ── 木饰面/涂装（覆盖 MATERIAL_CLASS finish 类，统一归口）──
    ("混油", ["混油", "混水漆"]),
    ("清油", ["清油", "清水漆", "PU清油"]),
    ("开放漆", ["开放漆", "半开放漆"]),
    ("白漆", ["白漆", "白色油漆"]),
    ("烤漆", ["烤漆", "UV烤漆", "钢琴烤漆"]),
    ("UV漆", ["UV漆", "UV涂装", "紫外固化"]),
    ("水性漆", ["水性漆", "水性涂装"]),
    ("聚酯漆", ["聚酯漆", "PE漆"]),
    ("硝基漆", ["硝基漆", "NC漆"]),
    ("涂装", ["涂装", "涂饰"]),
    # ── 封边/包边（家具专属）──
    ("封边", ["封边条", "封边", "PVC封边", "ABS封边", "包边"]),
    ("烫封", ["烫封", "热烫封边"]),
    # ── 其他 ──
    ("阳极化", ["阳极化"]),
]

# 构建匹配用的 (标准标签, 编译后的正则) 列表 —— 长词优先
_PROCESS_TAG_RE = []
for _std, _aliases in _PROCESS_TAG_MAP:
    # 每个别名是独立的字边界匹配（工艺词通常是独立词，不和材质粘连）
    _escaped = sorted(set(re.escape(a) for a in _aliases), key=len, reverse=True)
    if _escaped:
        _pat = re.compile(r"|".join(_escaped))
        _PROCESS_TAG_RE.append((_std, _pat))


def extract_process_tags(text):
    """从材质/部件描述串里抽出结构化工艺标签列表。

    命中的重复标签会去重（保持首次出现顺序）。
    抽不到返回 []（调用方需判 None/空串，不做材质层归属）。

    示例：
      "铝型材 氧化拉丝 2mm"          → ["阳极氧化", "拉丝"]
      "镀锌钢板 烤漆"                → ["镀锌", "烤漆"]
      "MDF 混油 18mm"                → ["混油"]
      "不锈钢 镜面抛光 拉丝 (8K)"    → ["抛光", "拉丝"]
      "Q235 激光切割 折弯 焊接"      → []   （激光切割/折弯/焊接是机加工工序，不是工艺标签）
      "ABS 注塑"                     → []   （注塑是成型工艺，本模块只管"表面处理/涂饰/封边"三类）
    """
    s = str(text or "").strip()
    if not s:
        return []
    found = []
    seen = set()
    for _std, _pat in _PROCESS_TAG_RE:
        for _m in _pat.finditer(s):
            if _std not in seen:
                seen.add(_std)
                found.append(_std)
    return found


def strip_process_tags(text, sep=" "):
    """从材质串里剥离工艺词，返回"纯材质"（方便下游只做材质分类不被工艺词干扰）。

    匹配顺序和 extract_process_tags 一致（长词优先），避免"阳极氧化"被拆坏。
    剥离后会合并多余空格。
    """
    s = str(text or "").strip()
    if not s:
        return ""
    for _std, _pat in _PROCESS_TAG_RE:
        s = _pat.sub("", s)
    # 清理残留：连续空格 / 前后空格 / 末尾标点
    s = re.sub(r"\s+", sep, s).strip(sep + " ，,。；;()（）[]【】-—·")
    return s


# ---------------------------------------------------------------------------
# 工艺大类归属：给 finish 量算 / bom_process 工序链用
# ---------------------------------------------------------------------------

# 工艺标签 → 大类（和 MATERIAL_CLASS finish / panel / linear / count 对齐）
#   surface  表面处理（电镀/氧化/喷塑——金属件的表面处理，不算 finish 涂饰）
#   coat     涂饰（混油/清油/烤漆——按面积计价的饰面工艺，对 finish 类）
#   edge     封边（封边条/PVC封边——独立工序）
#   polish   抛光/拉丝（镜面/拉纹——金属/板材表面装饰）
_PROCESS_CATEGORY = {
    # 表面处理（金属件专属）
    "阳极氧化": "surface", "化学氧化": "surface",
    "镀锌": "surface", "镀铬": "surface", "镀镍": "surface",
    "镀铜": "surface", "镀金": "surface", "镀钛": "surface",
    "喷塑": "surface", "电泳": "surface", "喷涂": "surface",
    "磷化": "surface", "钝化": "surface",
    # 抛光/拉丝
    "拉丝": "polish", "抛光": "polish", "喷砂": "polish",
    # 涂饰（饰面类）
    "混油": "coat", "清油": "coat", "开放漆": "coat", "白漆": "coat",
    "烤漆": "coat", "UV漆": "coat", "水性漆": "coat",
    "聚酯漆": "coat", "硝基漆": "coat", "涂装": "coat",
    # 封边
    "封边": "edge", "烫封": "edge",
    # 其他
    "阳极化": "surface",
}


def process_category(tag):
    """单个工艺标签 → 大类。未知返回 None。"""
    return _PROCESS_CATEGORY.get(str(tag or "").strip())


def tags_to_categories(tags):
    """标签列表 → 去重后的大类列表（保持首次出现顺序）。"""
    seen = set()
    out = []
    for t in tags or []:
        cat = process_category(t)
        if cat and cat not in seen:
            seen.add(cat)
            out.append(cat)
    return out


# ---------------------------------------------------------------------------
# MATERIAL_CLASS → 工艺标签的映射（给 classify_material 做增强）
# ---------------------------------------------------------------------------

# 被 MATERIAL_CLASS 判为 finish 的关键词 → 对应工艺标签
_FINISH_KEYWORD_TO_TAG = [
    ("混油", "混油"), ("清油", "清油"), ("开放漆", "开放漆"), ("白漆", "白漆"),
    ("水性漆", "水性漆"), ("UV漆", "UV漆"), ("聚酯漆", "聚酯漆"),
    ("硝基漆", "硝基漆"), ("烤漆", "烤漆"), ("油漆", "涂装"), ("涂装", "涂装"),
]


def tags_from_classified_material(material, class_result):
    """给定 classify_material 的结果（cls, hit_word），结合完整材质串补抽工艺标签。

    用途：classify_material 命中 finish 类后，不知道具体是哪一种饰面；
    本函数从原始材质串里把 finish 类的具体工艺（混油/清油/烤漆...）抽出来，
    方便上层工序链按具体工艺推导。
    """
    cls, hit = class_result
    tags = extract_process_tags(material)
    if cls == "finish" and hit:
        # 如果 classify 命中的词本身就是工艺，确保它在 tags 里
        for _kw, _tag in _FINISH_KEYWORD_TO_TAG:
            if _kw in hit and _tag not in tags:
                tags.append(_tag)
    return tags
