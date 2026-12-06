# -*- coding: utf-8 -*-
"""biz_material_gate —— 「能不能派生材料」的唯一判定（2026-10-30）。

为什么单独一个模块：
  「部件自制是由材料加工而成」这条规则，原来在两个地方各写一遍 ——
  `biz_material_attach.attach_selfmade_material_layer`（部件级材质行）与
  `biz_analysis_materials.derive_analysis_materials`（板件级基材/封边/油漆行），
  条件写法还不一样：一个判 `make_type == 外购` 就跳，一个要求 `make_type == 自制`。
  结果同一条数据换个入口结论不同（外购件有时被补出「待补材质」行、材料行有时又被当宿主
  再拆一层）。这里把条件收成一处，两边都调它，**只判定、不产出行、不碰料库**。

两条硬条件（用户口径 2026-10-30）：
  ① **外购材料不能派生出材料**：买回来的东西（外购 / 外协 / 标准件 / 采购）以及任何
     category=材料 的行，都不再往下拆料 —— 拆出来的只能是 0 价「待补材质」假行。
  ② **符合「材料加工成上级」**：只有自制件才是「拿材料加工出来的」，才允许给它派材料行；
     派生出的材料行归属于它的宿主（材料 → 加工 → 上级），工序随材料行走。

调用约定：
  can_host_materials(o, require_selfmade=True)   —— 板件级派生用（必须是明确的自制）
  can_host_materials(o, require_selfmade=False)  —— 部件级补行用（只排除买来的，保持旧口径：
                                                    make_type 缺失时不动，避免凭空少料）

★ 2026-12-03（用户口径「门禁也收到派生材料这个入口」）：
  两条判据原来是本模块里的硬编码正则 / 字面量，现场改不了，只能等发版。
  现在**默认值仍是这里**（代码即文档），实际生效值读 `biz_rule_store` 的
  `material_gate`（前端「设置 → 解析规则 → 派生材料规则」页可改，清空 = 恢复这里的内置默认）。
  读法与 `biz_part_type._overrides` 完全一致：按 `rules_gen()` 快照，保存一次即失效重读，
  所以改完不用重启服务。别在别的模块再写第二份外购判定 —— 那正是本模块存在的理由。
"""
import threading

# 「买回来的」类型词（子串命中）：外购 / 外协 / 标准件 / 采购 / 买来（含「外购成品」这类写法）
DEFAULT_PURCHASED_WORDS = ("外购", "外协", "标准件", "采购", "买来", "成品购")
# 明确写了这些词才算自制（精确相等，写错/没写不猜）
DEFAULT_SELFMADE_WORDS = ("自制",)

_CFG = {"gen": None}
_CFG_LOCK = threading.RLock()


def _gate_cfg():
    """当前生效的门禁词（规则库覆盖，按世代号缓存）。库不可用 → 内置默认。"""
    try:
        from backend import biz_rule_store as _rs
        g = _rs.rules_gen()
    except Exception:                                     # noqa: BLE001
        return {"purchased": DEFAULT_PURCHASED_WORDS, "selfmade": DEFAULT_SELFMADE_WORDS}
    global _CFG
    with _CFG_LOCK:
        if _CFG.get("gen") != g or "purchased" not in _CFG:
            try:
                v = _rs.get("material_gate") or {}
            except Exception:                             # noqa: BLE001
                v = {}
            _new = {"gen": g}
            for k, dft in (("purchased", DEFAULT_PURCHASED_WORDS),
                           ("selfmade", DEFAULT_SELFMADE_WORDS)):
                ws = tuple(str(x).strip() for x in (v.get(k + "_words") or []) if str(x).strip())
                _new[k] = ws or dft
            _CFG = _new        # 完整快照一次替换（同 biz_part_type 的并发半成品教训）
        return _CFG


def purchased_words():
    """当前生效的外购判定词（前端可改）。"""
    return _gate_cfg()["purchased"]


def selfmade_words():
    """当前生效的自制判定词（前端可改）。"""
    return _gate_cfg()["selfmade"]



def _s(v):
    return str(v or "").strip()


def is_material_row(o):
    """是不是材料行本身（材料行永远不能再当宿主）。"""
    return _s(o.get("category")) == "材料"


def is_purchased(o):
    """是不是买回来的件（make_type 命中「外购判定词」任一）。"""
    s = _s(o.get("make_type"))
    return bool(s) and any(w in s for w in purchased_words())


def make_type_of(o):
    return _s(o.get("make_type"))


def self_made(o):
    """make_type 精确等于「自制判定词」之一才算自制（写错/没写不猜）。"""
    return make_type_of(o) in selfmade_words()


def can_host_materials(o, require_selfmade=True):
    """这个节点能不能往下派生材料行。返回 bool（判定细节见 why_not）。"""
    return why_not(o, require_selfmade) == ""


def why_not(o, require_selfmade=True):
    """不能派生的原因（中文短语），能派生返回 ""。给日志/缺口文案用。"""
    if not isinstance(o, dict):
        return "不是有效行"
    if is_material_row(o):
        return "材料行不能再派生材料"
    if is_purchased(o):
        return "外购件不派生材料"
    if require_selfmade and not self_made(o):
        return "非自制件（%s）不派生材料" % (make_type_of(o) or "未标注类型")
    return ""


def host_key(o):
    """宿主行键：node_key > part_no > name。

    图号可重复（2026-10-29 口径），中文名常重名（五块门板都叫「亚特兰特门板」）——
    材料行归属必须按**行键**认宿主，不能按名字（按名字会把所有门板的材料堆到第一块下面）。
    """
    if not isinstance(o, dict):
        return ""
    return _s(o.get("node_key")) or _s(o.get("part_no")) or _s(o.get("name"))
