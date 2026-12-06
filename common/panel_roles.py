# -*- coding: utf-8 -*-
"""板式柜部件角色 → 轴系 → 三视图取值规则（唯一实现处）。

## 为什么存在

《柜体部件结构说明》（2026-11）把拆单口径写死成两条：

  ① 部件按名称分 7 类：01 左侧板 / 02 右侧板 / 03 顶板 / 04 底板 /
     05 层板 / 06 背板 / 07 门板，另有中侧板、顶封板、踢脚板、收口板、
     竖隔板、台面、拉条等（客户叫法不同，功能逻辑相同）。
  ② 每类部件按空间轴系取**指定视图的封闭尺寸**：
     · Y 轴（侧板）：L=立面高、W=平面深、H=板厚
     · X 轴（背板/门板）：L=侧视高、W=平面宽、H=背板厚/门厚
     · 横向（顶/底/层板）：L=立面宽、W=侧视深、H=板厚

在此之前，全仓只有 `common/part_type_words.py::TYPE_WORDS` 的词表（能认名字），
没有任何地方把「角色」与「该取哪两个视图的哪条边」绑起来 —— 尺寸要么由 VLM
抄图上文字，要么由旧 `infer_panel_specs` 做跨视图共享分量配对（2026-11-19 已删除），
后者最终 `sorted(..., reverse=True)`，L/W 语义直接丢失（背板 1052>680 这种
长宽调转件必错）。

现在尺寸链的唯一来源是 `backend/cad_product_dims`：
按「标注值 + CAD 底层坐标」先算产品三视图尺寸，再调本模块按角色取 L/W/H。

本模块只提供**纯函数**：认角色、给规则、算 L/W/H。不读图、不写库、不抛异常，
方便被 `biz_cabinet_expand` / `cad_design_bom` / 体检报告共同引用。

## 口径来源

数值全部来自调用方给出的视图尺寸（`dims`）与构造参数，**本模块不内置任何
柜体数值**，避免又出现「两份默认值互相冲突」的老问题。
"""
from __future__ import annotations

from common.num_parse import to_float

# 01–07 是图纸/规范里的固定编号，其余角色没有编号（文档也只编了这 7 类）
ROLE_CODES = {
    "side_left": "01",
    "side_right": "02",
    "top": "03",
    "bottom": "04",
    "shelf": "05",
    "back": "06",
    "door": "07",
}

# 轴系：Y=竖向侧板 / X=背板·门板 / H=横向板件
ROLE_AXIS = {
    "side_left": "Y",
    "side_right": "Y",
    "side": "Y",
    "mid_side": "Y",
    "back": "X",
    "door": "X",
    "top": "H",
    "bottom": "H",
    "shelf": "H",
    "toe": "H",
    "top_cap": "H",
    "filler": "Y",
    "rail": "H",
    "counter": "H",
}

# 角色 → (L 取哪个视图的哪条边, W 取哪个视图的哪条边, H 取什么)
# 视图名固定为 front / side / plan；边固定为 w（水平）/ h（垂直）。
ROLE_VIEW_RULE = {
    "side_left":    {"L": ("front", "h"), "W": ("plan", "d"), "H": ("thickness", None)},
    "side_right":   {"L": ("front", "h"), "W": ("plan", "d"), "H": ("thickness", None)},
    "side":         {"L": ("front", "h"), "W": ("plan", "d"), "H": ("thickness", None)},
    "mid_side":     {"L": ("front", "h"), "W": ("plan", "d"), "H": ("thickness", None)},
    "back":         {"L": ("side", "h"),  "W": ("plan", "w"), "H": ("back_thickness", None)},
    "door":         {"L": ("front", "h"), "W": ("plan", "w"), "H": ("door_thickness", None)},
    "top":          {"L": ("front", "w"), "W": ("side", "d"), "H": ("thickness", None)},
    "bottom":       {"L": ("front", "w"), "W": ("side", "d"), "H": ("thickness", None)},
    "shelf":        {"L": ("front", "w"), "W": ("side", "d"), "H": ("thickness", None)},
    # 「第三段」写构造参数名时 edge 固定 None（不参与投影闸门）：踢脚的 W/H 来自
    # 脚高与踢脚板厚，不吃柜体深度 —— 闸门不许把它算进深度轴依赖。
    "toe":          {"L": ("front", "w"), "W": ("toe_height", None),
                     "H": ("toe_thickness", None)},
    "top_cap":      {"L": ("front", "w"), "W": ("side", "d"), "H": ("thickness", None)},
    "filler":       {"L": ("front", "h"), "W": ("plan", "d"), "H": ("thickness", None)},
    "rail":         {"L": ("front", "w"), "W": ("side", "d"), "H": ("thickness", None)},
    "counter":      {"L": ("front", "w"), "W": ("plan", "d"), "H": ("counter_thickness", None)},
}

# 别名 → 规范角色。**长词优先**（"左侧板" 必须早于 "侧板" 命中），
# 顺序在模块加载时按 len 降序重排，新增别名直接往列表里加即可。
_ALIASES_RAW = [
    # 左右侧板 / 旁板
    ("左侧板", "side_left"), ("左旁板", "side_left"), ("左立板", "side_left"),
    ("右侧板", "side_right"), ("右旁板", "side_right"), ("右立板", "side_right"),
    # 中侧板 / 竖隔板 / 中立板
    ("中侧板", "mid_side"), ("中立板", "mid_side"), ("竖隔板", "mid_side"),
    ("中竖板", "mid_side"), ("隔板", "mid_side"),
    # 顶 / 底 / 层
    ("顶封板", "top_cap"), ("顶板", "top"),
    ("台面底板", "counter"), ("台面基板", "counter"),   # 必须早于 "底板" 命中
    ("底板", "bottom"), ("底封板", "bottom"),
    ("层板", "shelf"), ("活动层板", "shelf"), ("固定层板", "shelf"),
    # 背 / 门
    ("背板", "back"), ("后背板", "back"),
    ("门板", "door"), ("柜门", "door"), ("抽面", "door"), ("抽屉面板", "door"),
    # 踢脚 / 收口 / 台面 / 拉条
    ("踢脚板", "toe"), ("踢脚线", "toe"),
    ("收口板", "filler"), ("见光板", "filler"),
    ("台面", "counter"), ("台面板", "counter"),
    ("拉条", "rail"), ("连接条", "rail"),
    # 通用侧板放最后（"侧板" 是 "左侧板/右侧板/中侧板" 的子串）
    ("侧板", "side"), ("旁板", "side"), ("立板", "side"),
]
ROLE_ALIASES = sorted(_ALIASES_RAW, key=lambda kv: len(kv[0]), reverse=True)

# 这些角色是「竖向通高件」：顶/底板内嵌时，它们的 L 必须等于柜体总高
FULL_HEIGHT_ROLES = ("side_left", "side_right", "side", "mid_side")
# 这些角色是「横向内嵌板件」：内嵌构造下 L 必须比柜体总宽少 2×板厚。
# 顶封板/拉条虽属横向件，但装在柜体外侧（L=柜宽是正确值），不能套内嵌判据。
CROSS_ROLES = ("top", "bottom", "shelf")
# 板件词后面紧跟这些字时，整条是五金/连接件，不是板件。
# classify_role 用子串匹配，"层板托 / 层板销 / 层板粒 / 隔板托" 会被 "层板/隔板"
# 先吃掉 → 认成 shelf → assign_specs_by_role 给五金补出一块 980×530×18 的假板件。
# 五金本名在 backend/cad_hardware_rules.py 有表，这里只否决「板件词+五金后缀」的组合。
_HARDWARE_SUFFIX_CHARS = ("托", "销", "钉", "粒", "架", "座", "钩", "轮", "吸", "堵")


def classify_role(name):
    """构件名 → 规范角色；认不出返回 "other"（绝不猜成某类板件）。"""
    t = str(name or "").strip()
    if not t:
        return "other"
    for alias, role in ROLE_ALIASES:
        i = t.find(alias)
        if i < 0:
            continue
        tail = t[i + len(alias):]
        if tail and tail[0] in _HARDWARE_SUFFIX_CHARS:
            return "other"          # 层板托 / 隔板粒 …… 是五金，不是板件
        return role
    return "other"


def role_code(role):
    """角色 → 01–07 编号；非 7 类返回空串。"""
    return ROLE_CODES.get(role, "")


def role_axis(role):
    """角色 → Y / X / H；未知返回空串。"""
    return ROLE_AXIS.get(role, "")


def _num(v):
    """数值解析统一走 common.num_parse，避免各模块自建 _num 语义漂移。"""
    return to_float(v, None)


def pick_lwh(role, dims, *, thickness=18.0, back_thickness=9.0,
             door_thickness=None, toe_height=100.0, counter_thickness=12.0,
             inset=True, back_inset=False, seam=0.0, door_overlay=0.0,
             top_front_recess=0.0, shelf_depth_deduct=0.0):
    """按角色规则从视图尺寸算出 (L, W, H, rule)。

    `dims` 由调用方从尺寸链/标注里取，键名固定：

        front_w / front_h   立面（正视图）总宽 / 总高
        side_d / side_h     侧视图总深 / 总高（背板 L 取 side_h）
        plan_w / plan_d     平面（俯视图）总宽 / 总深
        door_open_w         门洞净宽（缺省按 plan_w）
        top_depth           顶板进深（缺省 side_d - top_front_recess）
        shelf_depth         层板进深（缺省 side_d - shelf_depth_deduct）

    构造口径：
        inset=True         顶/底/层板（CROSS_ROLES）夹在两旁板之间 → L = front_w - 2×板厚
        inset=False        顶/底/层板通长压住旁板                → L = front_w
                           顶封板/拉条装在柜体外侧，与 inset 无关，恒 L = front_w
        back_inset=True    背板嵌在柜体内           → 宽高各扣 2×板厚
        back_inset=False   背板整板覆背             → 宽高等于外廓

    任一必需尺寸缺失 → 返回 None（调用方按缺口处理，不许回落默认值）。
    """
    d = dims or {}
    fw, fh = _num(d.get("front_w")), _num(d.get("front_h"))
    sd = _num(d.get("side_d"))
    pw, pd = _num(d.get("plan_w")), _num(d.get("plan_d"))
    t = _num(thickness) or 0.0
    bt = _num(back_thickness)
    dt = _num(door_thickness) or t

    if role in ("side_left", "side_right", "side", "mid_side", "filler"):
        if fh is None or pd is None:
            return None
        # 顶板通长压顶（inset=False）时，左右侧板从总高里扣顶板厚：900−18=882。
        # 中侧板/收口板不套这条（中侧板走内高、收口板是外露装饰件）。
        side_h = fh - t if (role in ("side_left", "side_right", "side") and not inset) else fh
        rule = "%s: L=立面%s高 %.1f / W=平面深 %.1f / H=板厚 %.1f" % (
            role, "扣顶板厚" if side_h != fh else "", side_h, pd, t)
        return (side_h, pd, t, rule)

    if role in ("top", "bottom", "shelf", "top_cap", "rail"):
        if fw is None or sd is None:
            return None
        if role == "shelf":
            depth = _num(d.get("shelf_depth")) or (sd - (_num(shelf_depth_deduct) or 0.0))
        elif role in ("top", "top_cap"):
            depth = _num(d.get("top_depth")) or (sd - (_num(top_front_recess) or 0.0))
        else:
            depth = sd
        # ★ 2026-11-20 修（两份判据互相矛盾）：内嵌扣减只对 CROSS_ROLES 生效。
        #   顶封板、拉条装在柜体外侧，L=柜宽才是正确值 —— 本模块注释、以及
        #   backend/cad_dim_chain.validate_panel_set 用的都是同一份 CROSS_ROLES；
        #   旧实现在这里另开一份角色列表，把 top_cap/rail 也扣了 2×板厚（18 板 →
        #   少 36mm），与 biz_cabinet_expand 的顶封板 _spec(W, 10, t) 直接打架。
        inset_applies = bool(inset) and role in CROSS_ROLES
        L = fw - 2 * t if inset_applies else fw
        rule = "%s: L=立面宽 %.1f%s / W=侧视深 %.1f / H=板厚 %.1f" % (
            role, L,
            "（内嵌 -2×%.1f）" % t if inset_applies
            else ("（外侧全长）" if role not in CROSS_ROLES else "（通长）"),
            depth, t)
        return (L, depth, t, rule)

    if role == "back":
        sh = _num(d.get("side_h"))
        if sh is None or pw is None or bt is None:
            return None
        L = sh - 2 * t if back_inset else sh
        W = pw - 2 * t if back_inset else pw
        rule = "back: L=侧视高 %.1f / W=平面宽 %.1f / H=背板厚 %.1f%s" % (
            L, W, bt, "（内嵌）" if back_inset else "（覆背）")
        return (L, W, bt, rule)

    if role == "door":
        if fh is None:
            return None
        opening = _num(d.get("door_open_w")) or pw
        if opening is None:
            return None
        L = fh - (_num(d.get("door_top_gap")) or 0.0) - (_num(d.get("door_bottom_gap")) or 0.0)
        W = opening + 2 * (_num(door_overlay) or 0.0) - (_num(seam) or 0.0)
        rule = "door: L=立面高 %.1f（扣上下缝）/ W=门洞 %.1f+2×盖边 %.1f-缝 %.1f / H=门厚 %.1f" % (
            L, opening, _num(door_overlay) or 0.0, _num(seam) or 0.0, dt)
        return (L, W, dt, rule)

    if role == "toe":
        if fw is None:
            return None
        th = _num(d.get("toe_height")) or _num(toe_height) or 0.0
        tk = _num(d.get("toe_thickness")) or t
        rule = "toe: L=立面宽 %.1f / W=脚高 %.1f / H=踢脚板厚 %.1f" % (fw, th, tk)
        return (fw, th, tk, rule)

    if role == "counter":
        if fw is None or pd is None:
            return None
        ct = _num(counter_thickness) or 0.0
        rule = "counter: L=立面宽 %.1f / W=平面深 %.1f / H=台面厚 %.1f" % (fw, pd, ct)
        return (fw, pd, ct, rule)

    return None


def spec_text(lwh):
    """(L, W, H) → 'L*W*H'；None 原样返回空串。"""
    if not lwh:
        return ""
    return "%g*%g*%g" % (float(lwh[0]), float(lwh[1]), float(lwh[2]))
