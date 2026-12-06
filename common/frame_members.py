# -*- coding: utf-8 -*-
"""结构图（门式钢架 / 篷房）构件族的统一口径：名称判据 + 图纸规则数量 + 部件分组。

为什么要单独成模块（2026-11-03，用户口径「左右悬挂管得渲染出来，示意图、三维、
结构图解析三个入口都得能解析出来」）：
  同一根「左右悬挂管」此前在四处各写了一遍关键词与数量 ——
  · 结构图解析（backend/pdf_bom_build）按图注给 2 件；
  · 三维装配（frontend/biz_3d_vlm_extract）只摆「模型正好报了这一行」的管子，
    模型漏报 → 整根消失（实测同一份图，11-02 那次有 2 根、11-03 这次 0 根）；
  · 装配示意图（frontend/biz_3d_frame_asm）另有一份族表；
  · 五金过滤（frontend/biz_3d_hardware）又一条正则。
  写四遍 = 四处口径必然漂移，结果就是 BOM 有 2 根、三维 0 根、示意图压根没这个概念。
  这里收口成一份，三个出口单向引用（本模块零依赖、纯字符串，不引任何业务模块）。

2026-11-03 收口扩展：pdf_bom_structure.py 里的 5 组硬编码表（_FAMILY_GROUPS、
_ASM_ABBR、_PART_ABBR、_TYPE_BY_NAME、_ROLE_TO_TYPE_HINT）平移到这里，
pdf_bom_structure.py 改成 import + re-export —— PDF 和 CAD 路径共用同一份映射。
"""
import re

from common.spec_geom import parse as parse_spec

# 左右悬挂管：挂在两端山墙檐口下、沿进深方向横通的挂管。
# 图注写「左 / 右悬挂管各 1 件」→ 与榀数无关，恒为 2 根（两端山墙各 1）。
HANGER_NAME = "左右悬挂管"
HANGER_QTY = 2

# 「悬挂」二字在图注/模型输出里的写法很杂：悬挂管 / 悬挂梁 / Gable Hanging Tube
# (Left) / hanging tube。收一条正则，别在各文件再抄一遍。
_HANGER_RE = re.compile(r"悬挂|hanging\s*tube|gable\s*hanging|hang\s*tube", re.I)


def is_hanger(name, role=""):
    """这行是不是「左右悬挂管」（山墙檐口下沿进深横挂的挂管）。"""
    return bool(_HANGER_RE.search("%s %s" % (name or "", role or "")))


def hanger_section(spec):
    """剖面表规格 → 管截面边长（方管取两个截面数里更小者，圆管取直径）。

    尺寸解析走 common.spec_geom（全项目唯一口径）。只有一个数又不是直径时**不猜**
    （`M20X160` 这类螺栓串返回 0.0），调用方按「图面未标截面」处理。
    """
    g = parse_spec(spec)
    dims = [x for x in (g.get("dims") or []) if x and x > 0]
    if len(dims) >= 2:
        return min(dims[:2])
    dia = g.get("diameter")
    if dia and dia > 0:
        return float(dia)
    return 0.0


# =====================================================================
# 2026-11-03 从 backend/pdf_bom_structure.py 平移过来的统一映射表
# PDF / CAD 路径共用，不再各持一份
# =====================================================================

# ---- A3：构件形态 → 声明材质 推断（part_type→material）-----------------------------
# ★ 2026-11-03 补强：part_type 推断出具体值（钢板/角钢/方管）后，
#   把 part_type 值本身当"声明材质键"挂上去。物料库（material_master）里
#   必须存在同名档才能计价（钢板/角钢/方管三档默认有），如果物料库没建这三档
#   → 派生材料程序会如实记"缺物料[钢板]单价"（真实缺口，不是假的）。
_TYPE_TO_MATERIAL_HINT = (
    # (part_type 值, name 关键词补全, material 推断键)
    ("底板", (), "钢板"),              # 基座板：part_type=底板 → 推断 material=钢板
    ("钢板", ("底板", "板"), "钢板"),  # 显式 part_type=钢板 → 推断 material=钢板
    ("角钢", ("角",), "角钢"),         # 屋脊角：形态是角钢 → 挂角钢
    ("方管", ("管", "撑", "支撑"), "方管"),  # 悬挂管/十字撑：形态是方管 → 挂方管
    ("标准件", (), None),              # 外购标准件按件买，不挂
    ("螺丝", (), None),                # 外购螺丝按件买
)
# 名字里含"X"但 part_type 为空 → 补 part_type（先补 part_type 再走 TYPE→MATERIAL）
_ROLE_TO_TYPE_HINT = (
    (("基座", "边墙基座", "山墙基座", "底板"), "钢板"),
    (("角", "屋脊角"), "角钢"),
    (("悬挂管", "支撑管", "横管", "斜管", "檩条", "交叉支撑", "屋面支撑", "X撑", "X 撑", "屋面连杆", "悬挂杆", "钢缆", "侧柱"), "方管"),
    (("十字撑",), "方管"),
)

# ---- A5：结构图无明细栏时的建议图号 ------------------------------------------------
_ASM_ABBR = {
    "承重框架": "CH",
    "山墙框架": "SH",
    "屋面连杆": "WM",
    "基座锚固": "JZ",
    "柱间支撑": "ZJ",
    "连接紧固件": "LJ",
}
# 部件名缩写（先中先得 → 更具体的排前面：固定销 必须排在 基座 前面；十字撑 排在 撑 前面）
_PART_ABBR = (
    ("基座固定销", "DX"), ("固定销", "DX"),
    ("边墙基座", "BQ"), ("山墙基座", "SQ"), ("基座", "BJ"),
    ("屋脊角", "WJ"), ("角钢", "WJ"),
    ("十字撑", "SZ"), ("支撑管", "ZD"), ("悬挂管", "XG"), ("横管", "HG"),
    ("柱顶支撑管", "ZD"), ("屋檐方管", "YW"), ("屋面方管", "WM"),
    ("抗风钢缆", "GL"), ("钢缆", "GL"),
    ("承重柱", "CZ"), ("斜梁", "XL"), ("侧柱", "CZ"),
    ("螺丝", "M2"), ("螺栓", "M2"), ("紧固", "M2"),
)

# ---- 部件分组（图注部件名 → 结构部件）-------------------------------------------
_FAMILY_GROUPS = (
    (("承重柱", "斜梁", "屋脊角"), "承重框架", "每榀门式框架：承重柱+斜梁+屋脊角"),
    (("侧柱", "悬挂管", "钢缆"), "山墙框架", "两端山墙：侧柱+左右悬挂管+抗风钢缆"),
    (("屋面方管", "屋檐方管", "屋面交叉支撑"), "屋面连杆", "屋面纵向系杆+屋面交叉支撑：屋面方管+屋檐方管+屋面交叉 X 撑"),
    (("十字撑", "柱顶支撑管", "支撑钢管"), "柱间支撑", "长边墙柱间 X 撑 + 柱顶支撑管"),
    (("基座", "固定销"), "基座锚固", "柱脚基座板与固定销"),
    (("螺丝", "螺栓", "紧固"), "连接紧固件", "节点连接螺栓/螺母"),
)

# ---- 构件形态（part_type）词表映射 -----------------------------------------------
_TYPE_BY_NAME = (
    (("固定销",), "标准件"),
    (("屋脊角",), "角钢"),
    (("基座",), "底板"),
    (("螺丝", "螺栓"), "螺丝"),
)


def group_of(name):
    """部件名 → (部件名, 出处说明)；认不出返回 None。"""
    low = str(name or "").lower()
    if not low:
        return None
    for keys, fname, why in _FAMILY_GROUPS:
        if any(k.lower() in low for k in keys):
            return fname, why
    return None


def type_by_name(name):
    """部件名 → part_type；认不出返回 ""。"""
    low = str(name or "").lower()
    if not low:
        return ""
    for keys, val in _TYPE_BY_NAME:
        if any(k.lower() in low for k in keys):
            return val
    # role hint：名字里含"管/撑" → 推断方管
    for keys, val in _ROLE_TO_TYPE_HINT:
        if any(k.lower() in low for k in keys):
            return val
    return ""


__all__ = [
    "HANGER_NAME", "HANGER_QTY", "is_hanger", "hanger_section",
    "_TYPE_TO_MATERIAL_HINT", "_ROLE_TO_TYPE_HINT",
    "_ASM_ABBR", "_PART_ABBR", "_FAMILY_GROUPS", "_TYPE_BY_NAME",
    "group_of", "type_by_name",
]
