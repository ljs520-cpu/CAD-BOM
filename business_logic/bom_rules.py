# -*- coding: utf-8 -*-
"""bom_rules —— BOM 搭建规则引擎（集中可配置版）。

设计目标：
  1. 把散落在各模块的硬编码规则（工序推断/材料生成/层级/数量/成本）集中到这里；
  2. 规则可在前端「专家·技能」页编辑，不用改代码重启；
  3. 规则分优先级匹配，命中即停；
  4. 持续检查规则缺陷，默认值就是"无缺陷"的基线。

规则类别（★ 全部经代码消费点审查，均为真实生效）：
  - craft_rules：部件类型 + 材料 + 工序的唯一内容源（2026-11-25 运行配置 40 条：
    含「全部部件 *」「全部产品 *」两条通配默认规则）
  - skill_match_rules：专家匹配规则（2026-11-26 恢复）——按文件名 / 图纸类型 /
    图纸内容选默认专家；唯一消费方 `business_logic/biz_skill_match.py`，
    解析前自动匹配，设置页「解析规则 → 专家匹配规则」可编辑。
  - erp_code_rules：产品 / 部件 / 材料统一 ERP 编号匹配的自定义规则（2026-11-30）；
    唯一消费方 `business_logic/biz_erp_code_match.py`，只读本地主数据，解析不调 ERP。
  - cad_geom_rules / cabinet_rules / dim_chain_rules / confirm_rules：
    图纸几何 / 柜体拆板几何 / 尺寸链 / 评分参数型
  - panel_face_rules：面芯材标注（真源在 biz_panel_face，不在本 JSON）
  ★ 2026-11-23 已删除 dimension_rules（与 dim_chain_rules 重复）：
    尺寸容差统一读 dim_chain_rules。
  ★ 2026-11-25 恢复 cabinet_rules：柜体拆板几何重新可配置（第 3 段起 20 项）；
    尺寸链板厚键改名 chain_thickness_mm，避免和柜体 thickness_mm 同名重复。
  ★ 2026-11-23 已删除 part_type_rules / process_rules：
    统一由 craft_rules 驱动（一条规则判分类 / 工序 / 模板）。
  ★ 2026-12-03 material_rules 重新独立成表（与 craft_rules 并列）：
    工序判定是「一条规则 → N 道工序」，材料派生是「一条配方 → N 条材料行」，
    结构不同，塞一条记录里会让两页改同一条、match 各一套。
  ★ 2026-11-16 已删除 6 个 0 引用 / 未定义的误导型类别声明：
    quantity_rules / filter_rules（匹配函数 0 引用）、cost_rules（从未定义）、
    global_settings / vlm_rules / product_group_rules（业务代码全仓 0 消费）。
    数量口径在 biz_process_routing；行过滤在 cad_text/_drop_non_component_rows；
    VLM 并发/重试在调用处硬编码；产品分组在识别链路。
  ★ skill_match_rules 当时也按 0 引用删除；2026-11-26 用户要求「按文件名/类型
    默认匹配专家」后恢复，并由 biz_skill_match 真实消费（不是空声明）。

数据结构：
  每条规则 = {
    "id": "唯一ID",
    "name": "规则名称",
    "enabled": True/False,
    "priority": 1,  # 数字越小优先级越高
    "condition": {"field": "match_keyword", "keywords": ["..."]},
    "action": {"type": "add_processes", "value": ["..."]},
    "description": "规则说明",
    "industry": "家具/门窗/钣金/通用"
  }
"""

from __future__ import annotations
import copy
import json
import os
import re
import threading

# 旧数据历史用词的唯一真源在 part_schema，本模块只做兼容别名，不复制字面量
from common.part_schema import _LEGACY_TERM

# 规则配置文件路径（存在项目根目录下，前端可编辑）
_RULES_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "config", "bom_rules.json")

_lock = threading.RLock()
_cache = None
_engine_cache = None

# 货品类型（统一工序规则 goods_type 的唯一口径；biz_type_rules 只做兼容转发）
GOODS_TYPE_LABELS = {1: "产品", 2: "材料", 3: "部件"}
_GOODS_TYPE_ALIASES = {
    "1": 1, "产品": 1, "成品": 1, "product": 1, "fg": 1,
    "2": 2, "材料": 2, "原材料": 2, "material": 2, "rm": 2,
    "3": 3, "部件": 3, _LEGACY_TERM: 3, "part": 3, "pt": 3,
}
# 规则匹配列：craft 和 type_match 共用同一套取文本逻辑
_TEXT_FIELDS = {
    "any": ("name", "material", "part_type", "part_no", "drawing_no"),
    "name": ("name",),
    "material": ("material",),
    "part_type": ("part_type",),
    "part_no": ("part_no",),
    "drawing_no": ("drawing_no",),
    "category_code": ("sort_code", "category_code"),
    "spec": ("spec",),
    "name_or_material": ("name", "material"),
    "name_or_material_or_spec": ("name", "material", "spec"),
}


class RuleSaveError(RuntimeError):
    """规则写盘失败：必须让调用方/接口层知道，不能当成保存成功。"""


# ============ 参数中文名（唯一真源，2026-11-13） ============
# ★ 用户口径：字段名与取值在前端**一律中文**。参数型规则的键是英文（接口契约不能改），
#   所以在这里给「中文名 + 一句话说明 + 单位 + 可选值」；前端只渲染中文，不露 key。
#   ⚠ 新增参数必须同步登记，否则前端会显示英文键名（tests/test_rule_param_labels.py 拦）。
PARAM_LABELS = {    # ---- CAD 几何解析参数 ----
    "min_contour_area_mm2": ("封闭轮廓最小面积", "小于此值视为辅助线/螺丝孔，不算部件", "mm²"),
    "min_line_length_mm": ("直线最小长度", "小于此值视为标注/装饰线", "mm"),
    "text_near_line_distance_mm": ("文字与轮廓最大距离", "超过此距离的文字不关联到该轮廓", "mm"),
    "large_area_threshold_mm2": ("超大面积阈值", "大于此值判为图框/大底图", "mm²"),
    "min_valid_area_mm2": ("有效部件最小面积", "小于此值不当作有效部件", "mm²"),
    "max_valid_area_mm2": ("有效部件最大面积", "大于此值不当作有效部件", "mm²"),
    "vertex_snap_distance_mm": ("顶点吸附距离", "小于此值认为是同一个点", "mm"),
    "freecad_timeout_sec": ("几何引擎超时", "单个图纸几何量测的超时时间", "秒"),
    "large_dxf_mb_threshold": ("大图判定阈值", "超过此大小跳过 OCCT 精确量测（改用近似）", "MB"),
    "min_panel_thickness_mm": ("最小板厚判定", "小于此值视为伪板厚", "mm"),
    "max_panel_thickness_mm": ("最大板厚判定", "大于此值视为伪板厚", "mm"),
    "title_value_min_len": ("标题栏值最小长度", "小于此字符数视为无效标题栏值", "字符"),

    # ---- BOM 确认评分参数 ----
    "score_exact_match": ("完全匹配得分", "名称/规格完全一致时的得分", "分"),
    "score_fuzzy_match": ("模糊匹配得分", "部分匹配时的得分", "分"),

    # ---- 尺寸链参数（dim_chain_rules）----
    # 消费方 business_logic/biz_dim_chain.py（尺寸链聚类/修补）与
    # biz_dimension_solver.py（尺寸等式求解）、biz_drawing_ir.py（尺寸对账容差）。
    # ★ 2026-11-23 合并：旧 dimension_rules 的 4 项已并入本表，代码只读这一份。
    "chain_thickness_mm": ("尺寸链板厚基准", "尺寸链里反复出现的板厚；只用于尺寸链识别，不是柜体板厚", "mm"),
    "thickness_tol": ("板厚容差", "板厚与标注值相差在此范围内视为同一板厚", "mm"),
    "seam_max_mm": ("最大接缝", "相邻件之间的接缝超过此值视为断开，不并成一段", "mm"),
    "trim_min_mm": ("收边最小值", "链两端收边量的下限", "mm"),
    "trim_max_mm": ("收边最大值", "链两端收边量的上限", "mm"),
    "body_min_mm": ("柜体最小尺寸", "求得柜体尺寸小于此值判为异常", "mm"),
    "body_max_mm": ("柜体最大尺寸", "求得柜体尺寸大于此值判为异常", "mm"),
    "base_tol_mm": ("尺寸链绝对容差", "两条尺寸/基准线相差不超过此值视为对齐", "mm"),
    "axis_min_ratio": ("轴向对齐最小比例", "投影落在同一轴向上的比例低于此值不算同一条链", "比例"),
    "min_segments": ("最少段数", "尺寸链少于这么多段不参与求解", "段"),
    "max_gap_mm": ("最大断链间隙", "两段之间空隙超过此值不再视为同一条链", "mm"),
    "max_repair_k": ("最大修补次数", "尺寸链闭合失败时最多尝试修补的次数", "次"),
    "tol_rel": ("尺寸链相对容差", "按尺寸比例判对齐（0.005 = 0.5%）", ""),
    "low_confidence_threshold": ("尺寸低置信度阈值", "无约束或来源不明时，低于此值标为待确认", ""),

    # ---- 柜体几何计算（cabinet_rules，2026-11-25 恢复为可编辑类别）----
    # 消费方 business_logic/biz_cabinet_expand.py 与 backend/cad_board_dims.py。
    # 这些是拆板/门/背板/层板的几何基准，直接决定板件规格与数量。
    "thickness_mm": ("柜体板厚", "旁板/顶底板/层板的默认板厚；图纸标注优先", "mm"),
    "drawer_face_thickness_mm": ("抽屉面板厚", "抽屉面板默认厚度；图纸未标注抽面板厚时用此值", "mm"),
    "back_thickness_mm": ("背板厚", "背板默认厚度；与柜体板厚分开算料", "mm"),
    "seam_mm": ("门缝", "门板之间/门与柜体之间的预留缝", "mm"),
    "toe_height_mm": ("踢脚高度", "地柜踢脚/踢脚板的高度", "mm"),
    "shelf_pitch_mm": ("层板间距", "高柜按此间距估算层板数；不参与地柜默认层板数", "mm"),
    "counter_overhang_mm": ("台面外扩", "台面比柜体前沿多伸出的量", "mm"),
    "counter_thickness_mm": ("台面厚度", "台面板厚（石材/岩板等）", "mm"),
    "tall_threshold_mm": ("高柜判定宽度", "柜宽达到此值按高柜/连柜处理", "mm"),
    "narrow_threshold_mm": ("窄柜判定宽度", "柜宽小于此值按窄柜处理（层板/门数会变）", "mm"),
    "max_panel_len_mm": ("大板最大长度", "单块板超过此长度必须拼接/分仓（行业大板 1220×2440）", "mm"),
    "tall_door_split_mm": ("高门分割线", "门高超过此值拆成上下两扇", "mm"),
    "top_mode": ("顶底板构造", "顶板/底板/层板是夹在旁板之间，还是通长压在旁板上", ""),
    "back_mode": ("背板构造", "背板是嵌在柜内，还是整板覆在柜体背面", ""),
    "base_shelf_n": ("地柜默认层板数", "图上没有层板标注时，地柜按此数量出层板", "块"),
    "wall_shelf_n": ("吊柜默认层板数", "图上没有层板标注时，吊柜按此数量出层板", "块"),
    "door_overlay_mm": ("门板盖边量", "单扇门盖住柜体的边量；0=门宽按柜宽/门数均分", "mm"),
    "top_front_recess_mm": ("顶板前缩", "顶板前沿相对柜体前沿缩进的量；门板厚+缝的示意值", "mm"),
    "shelf_depth_deduct_mm": ("层板进深扣减", "层板比柜体进深少做的量（背板内嵌+前缩）", "mm"),
    "default_door_thickness_mm": ("默认门板厚", "门款式表里没有对应款式时的门板厚", "mm"),
    # ---- 体检补录（manual_confirm_rules，前端「设置 → 解析规则」可改）----
    "fields": ("启用补录字段", "用竖线分隔；name|spec|material|qty|thickness，改完下次体检即生效", ""),
    "label_name": ("名称列名", "体检弹窗表头显示的名称", ""),
    "label_spec": ("规格列名", "体检弹窗表头显示的规格/尺寸", ""),
    "label_material": ("材质列名", "体检弹窗表头显示的材质", ""),
    "label_qty": ("数量列名", "体检弹窗表头显示的数量", ""),
    "label_thickness": ("厚度列名", "启用 thickness 时的列名", ""),
    "unknown_words": ("待确认词", "用竖线分隔；命中这些词按缺口处理，不静默当已知", ""),
    "preflight_statuses": ("体检候选状态", "用竖线分隔；只有这些状态的体检项进入补录弹窗", ""),
    # ★ 2026-11-16 已删 3 个 0 引用类别的专属标签（global_settings / vlm_rules /
    #   product_group_rules）：业务代码全仓不读这些参数，留标签只会误导。
    #   skill_match_rules 是列表型规则，不在这里登记参数标签。
}

# 参数型枚举的中文下拉项（前端只渲染后端给的 options，不在 JS 里硬编码英文值）
PARAM_SELECT_OPTIONS = {
    "top_mode": [
        {"value": "inset", "label": "嵌在旁板之间"},
        {"value": "overlay", "label": "通长压旁板"},
    ],
    "back_mode": [
        {"value": "inset", "label": "背板嵌在柜内"},
        {"value": "overlay", "label": "整板覆背"},
    ],
}

# 参数值里出现英文枚举时给中文（前端直接显示中文，不露 y / vertical 这类词）
# ★ 2026-11-14 已删除 PARAM_VALUE_LABELS：全仓 0 引用（param_items 只读 PARAM_LABELS），
#   属死常量。中文枚举值改由 PARAM_LABELS 的说明列承载（见上）。


def param_label(key):
    """参数键 → (中文名, 说明, 单位)。未登记返回 (键本身, "", "") —— 便于排查漏登记。"""
    v = PARAM_LABELS.get(str(key))
    if not v:
        return str(key), "", ""
    return v[0], v[1], (v[2] if len(v) > 2 else "")


def param_items(category):
    """把一个参数型分类拆成**扁平中文表单项**，前端照此渲染（不碰英文键）。

    返回: {"items": [{key, label, desc, unit, control, value}], "missing": [未登记键]}
      control: "num"（数字）| "bool"（开关）| "text"（文本/枚举）
      missing: 有值但没登记中文名的键 —— 前端标红提示「该参数尚未登记中文名」，
              绝不把英文键直接怼到界面上当标签。
    """
    rules = load_rules().get(category) or {}
    items, missing = [], []
    for k, v in rules.items():
        if str(k).startswith("_"):
            continue
        # 柜体门款式厚度表是「款式→厚度」字典，不是单值参数；
        # 单值走 default_door_thickness_mm，避免前端把 dict 画成 [object Object]。
        if isinstance(v, dict):
            continue
        label, desc, unit = param_label(k)
        if label == str(k):
            missing.append(k)
        if isinstance(v, bool):
            ctrl = "bool"
        elif isinstance(v, (int, float)):
            ctrl = "num"
        elif str(k) in PARAM_SELECT_OPTIONS:
            ctrl = "select"
        else:
            ctrl = "text"
        items.append({"key": k, "label": label, "desc": desc, "unit": unit,
                      "control": ctrl, "value": v,
                      "options": PARAM_SELECT_OPTIONS.get(str(k))})
    return {"items": items, "missing": missing}


# ============ 唯一真源：craft_rules（判定）+ material_rules（派生材料） ============
# 2026-11-23 曾把 part_type/material/process 合并成一张 craft_rules；
# 2026-12-03 按用户口径把**材料那半**拆回独立表（一条规则只属于一个语义）。
# 旧 part_type_rules / process_rules 已删除，不要再写回。
# 代码不再保留第二份默认规则：出厂基线只存在于 config/bom_rules.default.json，
# 运行配置只读 config/bom_rules.json。重置 = 从默认种子整体恢复。
_DEFAULT_RULES_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "config", "bom_rules.default.json")

# ⚠ material_rules 绝不能进这张表：load_rules 会把它 pop 掉，再被默认种子覆盖成出厂 12 条
#   （表现：界面上自己改的材料规则全没了，还多出一条 default_leaf）。
_LEGACY_CATS = ("part_type_rules", "process_rules", "type_match_rules",
                # 2026-11-26 用户口径：层级规则由判定规则覆盖，整套退役；
                # 外部工具若把旧键写回，运行时也不消费。
                "hierarchy_rules")
_CRAFT_SCOPES = ("part_type", "material", "process", "type")

# 材料规则首行 = 基材行；名称写这个占位符（或留空）表示「取图纸声明的材质」。
# 2026-12-03 用户口径：基材不再是隐藏的特殊行，它和附加材料行同在一张子表里。
_MAT_BASE_TPL = "{material}"

# ★ 2026-12-01（用户口径「在判定规则里统一设置用量计算方式」）：
#   同一条 craft_rules 规则除了判分类/工序/模板，再加一个「用量计算」口径。
#   ""（空）保持旧行为：按类型/几何自动判（板材 m²、线性 m、型材 kg、计数件）。
#   显式值只影响命中这条规则的行；没有配的行继续走原逻辑，零回归。
USAGE_MODES = (
    {"value": "", "label": "自动（按类型/几何）",
     "desc": "旧口径：板材算面积、线性算长度、管棒型材算重量、五金算件数。"},
    {"value": "part_qty", "label": "按部件用量",
     "desc": "取宿主部件/装配件数；派生材料行按 _host_qty 放大，单位=件。"},
    {"value": "detail_qty", "label": "明细栏本身",
     "desc": "明细表数量就是用量，保留原单位；适合拉帽、管塞等采购叶子。"},
    {"value": "area", "label": "面积",
     "desc": "强制按长×宽算 m²；规格/轮廓无长宽则报缺口，不猜。"},
    {"value": "length", "label": "长度",
     "desc": "强制按长度算 m；优先轮廓/规格第一维，无长度则报缺口。"},
    {"value": "weight", "label": "重量",
     "desc": "强制按体积/截面×密度算 kg；缺密度或尺寸则报缺口。"},
)
_USAGE_MODE_VALUES = {m["value"] for m in USAGE_MODES}

# ★ 2026-11-25（用户口径「这三个字段的入口只能从这个规则出来」）：
#   旧 type_match_rules 已并入 craft_rules，分类/工序/BOM模板只读这一份规则；
#   历史只读兜底表（config/bom_rules.type_match_legacy.json）已删除，
#   `_RuleEngine` 不再挂 legacy 匹配器 —— 规则没命中就留空，交给缺口弹窗人工选。

# 工序名 →（制程代号 mr_code，工序代号 proc_code）的同义兜底。
# routing_detail 里没有「下料 / 排钻」这两个名字（实测 105 条主档只有开料/钻孔/打孔），
# 但家具板件的下料=开料、排钻=钻孔，先按同义工序给 ERP 复核兜底；规则里配了
# process_codes 时永远以规则值为准（见 _craft_input），不会锁死。
_ALIAS_PROCESS_CODES = {
    "下料": ("BLN20", "BLN1150"),
    "排钻": ("BLN21", "BLN1153"),
    # 板式家具最常用两道：routing_detail 里同码多套，默认取板式线这一套；
    # 单条规则里 process_codes 可覆盖，不会被全局默认锁死。
    "开料": ("BLN20", "BLN1150"),
    "封边": ("BLN19", "BLN1127"),
}


def _load_default():
    """加载唯一的出厂规则种子（深拷贝，避免污染原数据）。"""
    if not os.path.exists(_DEFAULT_RULES_FILE):
        raise RuleSaveError("默认规则种子不存在：%s" % _DEFAULT_RULES_FILE)
    with open(_DEFAULT_RULES_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def load_rules():
    """加载运行规则：只读 config/bom_rules.json，缺失时回落默认种子。"""
    global _cache
    with _lock:
        if _cache is not None:
            return _cache
        if os.path.exists(_RULES_FILE):
            try:
                with open(_RULES_FILE, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if not isinstance(loaded.get("craft_rules"), list):
                    raise ValueError("规则文件缺少 craft_rules")
                # 旧三类已退役：即使外部工具把旧键写回来，运行时也不消费。
                for legacy in _LEGACY_CATS:
                    loaded.pop(legacy, None)
                # 根级默认模板已并入 craft_rules 的通配规则；旧键不再作为模板来源。
                loaded.pop("default_bom_template_code", None)
                # 2026-11-26：老配置文件没有新增类别时，按默认种子补齐；
                # 只补缺失类别，不覆盖用户已改的列表内容。
                loaded = _merge_missing_categories(loaded)
                _cache = loaded
                return _cache
            except Exception as e:                            # noqa: BLE001
                print("[bom_rules] 规则文件不可用，回落默认种子：%s" % e)
        _cache = _load_default()
        try:
            save_rules(_cache)
        except RuleSaveError as e:
            print("[bom_rules] 警告：默认规则未能落盘，本次改动重启后会丢失。%s" % e)
        return _cache


def _merge_missing_categories(rules):
    """把传入规则里**缺失的部分**从默认种子补齐（深合并，只补缺不覆盖）。

    调用方给的是“补丁”，不是“全量快照”：
      · 缺失的类别（整块没有）→ 按默认种子补齐；
      · dict 型类别里缺失的子键 → 按默认种子补齐；
      · 调用方明确给了的键/值 → 保留其语义，不覆盖；
      · 列表型类别整体替换是既有行为，不动。
    """
    if not isinstance(rules, dict):
        return rules
    defaults = _load_default()
    merged = dict(rules)
    for k, v in defaults.items():
        if k not in merged:
            merged[k] = v
            continue
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            sub = dict(merged[k])
            for sk, sv in v.items():
                if sk not in sub:
                    sub[sk] = sv
            merged[k] = sub
    return merged


def save_rules(rules):
    """保存规则配置到文件。失败必须发声，且不许污染内存缓存。"""
    global _cache, _engine_cache
    with _lock:
        rules = _merge_missing_categories(rules)
        d = os.path.dirname(_RULES_FILE)
        tmp = _RULES_FILE + ".tmp"
        try:
            if not os.path.isdir(d):
                os.makedirs(d, exist_ok=True)
            # 先写临时文件再原子替换：写一半断电不会留下半份 JSON
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(rules, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, _RULES_FILE)
        except Exception as e:                               # noqa: BLE001
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            raise RuleSaveError(
                "规则写盘失败（%s）：%s —— 界面上的修改**没有保存**，"
                "请检查目录是否可写。文件=%s"
                % (type(e).__name__, e, _RULES_FILE)) from e
        _cache = rules
        _engine_cache = None


def _norm(value):
    return re.sub(r"[\s\u3000]+", "", str(value or "")).lower()


def _target_goods_type(raw):
    """把 1/2/3、产品/材料/部件 统一成货品类型数值。"""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = int(raw)
        return val if val in GOODS_TYPE_LABELS else None
    s = _norm(raw)
    if not s:
        return None
    if s in _GOODS_TYPE_ALIASES:
        return _GOODS_TYPE_ALIASES[s]
    s2 = re.sub(r"^(?:类型|goods_type|gt)[=:：]?", "", s)
    if s2 in ("1", "2", "3"):
        return int(s2)
    m = re.search(r"[123]", s)
    if m and ("材料" in s or "产品" in s or "部件" in s or _LEGACY_TERM in s):
        return int(m.group(0))
    return None


def _type_keywords(rule):
    """统一规则里的分类关键词。

    2026-11-25：类型匹配并入 craft_rules 后，关键词既可能在旧类型表顶层
    `keywords`，也可能在统一规则的 `match.keywords`；两处都认。
    """
    if not isinstance(rule, dict):
        return []
    raw = rule.get("keywords")
    if not isinstance(raw, (list, tuple)) or not [x for x in raw if str(x).strip()]:
        cond = rule.get("match") if isinstance(rule.get("match"), dict) else {}
        raw = cond.get("keywords")
    if isinstance(raw, (list, tuple)):
        out = [str(x).strip() for x in raw if str(x).strip()]
        if out:
            return out
    raw = str((rule or {}).get("keyword") or "").strip()
    if not raw:
        return []
    return [x.strip() for x in re.split(r"[,，、;；\n]+", raw) if x.strip()]


def _rule_text(part, field):
    """craft/type_match 共用的匹配文本；所有关键词匹配都从这一处取。"""
    field = str(field or "").strip().lower()
    keys = _TEXT_FIELDS.get(field)
    if not keys:
        # craft 的默认/兼容字段名按名称+材质+规格；type_match 显式写 any 才取五列。
        keys = _TEXT_FIELDS["name_or_material_or_spec"]
    return _norm("".join(str((part or {}).get(k) or "") for k in keys))


def _is_wildcard_keyword(kw):
    """`*` 是「匹配全部」的通配符，不是普通关键词。"""
    return str(kw or "").strip() == "*"


def _keyword_hit(kw, text):
    return _is_wildcard_keyword(kw) or _norm(kw) in text


def _condition_match(field, keywords, part, is_leaf=None, category_code=None):
    """同一条关键词匹配规则；craft 的 scope 条件和 type_match 的字段条件共用。"""
    field = str(field or "").strip().lower()
    keywords = [str(k).strip() for k in (keywords or []) if str(k).strip()]
    if field == "always":
        return True
    if field == "always_leaf":
        return bool(is_leaf)
    if not keywords:
        return False
    if any(_is_wildcard_keyword(k) for k in keywords):
        return True
    # ★ 2026-11-25（用户口径「关键字得是刨花板、密度板」）：分类兜底规则既要
    #   保住「sort_code 精确等于分类编号」的兜底，又要让关键词显示/命中真实材料名。
    #   先比分类编号，再按名称/材质/规格关键词命中。
    if field == "category_code_or_name":
        _row_code = _norm(str(part.get("sort_code") or part.get("category_code") or ""))
        _rule_code = _norm(category_code)
        if _rule_code and _row_code and _row_code == _rule_code:
            return True
        text = _rule_text(part, "name_or_material_or_spec")
        return any(_keyword_hit(k, text) for k in keywords)
    # ★ 2026-11-25（材料分类工序兜底）：分类编号必须**精确**命中，不能走子串，
    #   否则 011 会误吃 0111/0112/0113。行上优先取 sort_code，兼容 category_code。
    if field == "category_code":
        _code = _norm(str(part.get("sort_code") or part.get("category_code") or ""))
        if not _code:
            return False
        return any(_norm(k) == _code for k in keywords)
    text = _rule_text(part, field)
    return any(_norm(k) in text for k in keywords)


def _scope_condition(rule, scope=None):
    by_scope = rule.get("match_by_scope") if isinstance(rule.get("match_by_scope"), dict) else {}
    cond = by_scope.get(scope) if scope and isinstance(by_scope.get(scope), dict) else None
    if cond is None:
        cond = rule.get("match") if isinstance(rule.get("match"), dict) else {}
    return cond


# ★ 2026-11-25（用户口径「这三个字段的入口只能从这个规则出来，其他入口代码都得删除」）：
#   这里原来有两张硬编码兜底表 —— ERP 类别名关键词表（_ERP_CATEGORY_HINTS）、
#   旧件类工序模板（_LEGACY_PROC_RULES / LEGACY_PROC_DEFAULT）—— 都已删除。
#   分类 / 工序 / BOM模板 现在只从 craft_rules 取；规则没命中就留空，由缺口弹窗补。


class _TypeMatcher:
    """货品类型 / ERP 类别的唯一匹配实现。

    2026-11-25 起同时支持两种规则来源：
      · 统一工序规则：`goods_type` + `category_code` + `match.keywords`；
      · 历史类型规则：`goods_type` + `keywords`。
    解析链路只吃同一个 `_RuleEngine` 快照，不再另写关键词循环。
    """

    def __init__(self, rules):
        self._indexed = []
        for i, rule in enumerate(rules or []):
            if not isinstance(rule, dict) or rule.get("enabled", True) is False:
                continue
            # ★ 2026-11-25 用户口径「分类不能用最顶层的 Fg Sort / Pt Sort / Rm Sort」：
            #   指向类型根的规则不是分类规则（写进行内只会被判成缺分类），直接不参与匹配。
            _rc = str(rule.get("category_code") or "").strip().lower()
            if _rc in ("fg sort", "pt sort", "rm sort", "partlib sort"):
                continue
            gt = _target_goods_type(rule.get("goods_type") if "goods_type" in rule
                                    else rule.get("target_type"))
            kws = _type_keywords(rule)
            if not gt or not kws:
                continue
            cond = rule.get("match") if isinstance(rule.get("match"), dict) else {}
            field = str(rule.get("match_field") or cond.get("field")
                        or rule.get("field") or "any").strip().lower()
            try:
                prio = int(rule.get("priority_by_scope", {}).get(
                    "type", rule.get("priority", 0))) if isinstance(
                        rule.get("priority_by_scope"), dict) else int(rule.get("priority") or 0)
            except (TypeError, ValueError):
                prio = 0
            self._indexed.append((prio, i, rule, gt, kws, field))
        self._indexed.sort(key=lambda x: (x[0], x[1]))

    def _payload(self, rule, gt, kws, field, prio, row):
        _text = _rule_text(row, field)
        _hit_kw = next((kw for kw in kws if _keyword_hit(kw, _text)), "")
        return {
            "id": str(rule.get("id") or ""),
            "keyword": _hit_kw,
            "is_wildcard": _is_wildcard_keyword(_hit_kw) if _hit_kw
            else any(_is_wildcard_keyword(kw) for kw in kws),
            "goods_type": gt,
            "type_label": GOODS_TYPE_LABELS[gt],
            # 规则只存 ERP 类别编号（fsortcode），中文名由接口/解析现场查 goods_sort 补。
            "category_code": str(rule.get("category_code") or "").strip(),
            "category_name": str(rule.get("category_name") or "").strip(),
            "bom_template_code": str(rule.get("bom_template_code") or "").strip(),
            "priority": prio,
            "rule": rule,
        }

    def match(self, row, goods_type=None):
        """首条命中；传 goods_type 时只在该货品类型下找（跳过其它类型的规则）。"""
        row = row or {}
        for _prio, _i, rule, gt, kws, field in self._indexed:
            # ★ 2026-11-25（用户口径「* 表示所有部件/产品」）：
            #   通配必须带目标货品类型；没有目标类型时不能拿一条 * 去套所有行，
            #   否则产品 * 会落到部件/材料上（重复判定 + 错分类）。只有行身份
            #   本身明确（_is_product_row / kind=mat / kind=part）时才按身份放行。
            if goods_type is None and any(_is_wildcard_keyword(kw) for kw in kws):
                hint = 1 if _looks_like_product_row(row) else (
                    2 if _looks_like_material_row(row) else (
                        3 if str(row.get("kind") or "").strip() == "part" else None))
                if hint is None or int(gt) != hint:
                    continue
            if goods_type is not None and int(gt) != int(goods_type):
                continue
            if not _condition_match(field, kws, row):
                continue
            return self._payload(rule, gt, kws, field, _prio, row)
        return None

    def match_for_base(self, row, base_type):
        """按行身份的基础类型取规则。

        具体关键词规则仍然可以改类型（既有口径）；`*` 通配只能落在与基础类型
        相同的规则上，避免「产品通用 *」把材料/部件全部改判。
        """
        row = row or {}
        for _prio, _i, rule, gt, kws, field in self._indexed:
            if not _condition_match(field, kws, row):
                continue
            _wild = any(_is_wildcard_keyword(kw) for kw in kws)
            if _wild and int(gt) != int(base_type):
                continue
            # ★ 2026-11-25（分类唯一入口收口）：只有显式的类型规则（type /
            #   part_type 范围）才能改行身份；material/process 范围的分类规则
            #   只在该行本来就是材料时补分类，不能把“自制部件 + 刨花板”改判成材料。
            _identity_scope = {"type", "part_type"} & set(rule.get("scopes") or [])
            if int(gt) != int(base_type) and not _identity_scope:
                continue
            return self._payload(rule, gt, kws, field, _prio, row)
        return None

    def category_hit(self, row, goods_type):
        hit = self.match(row, goods_type=goods_type)
        if not hit:
            return None
        if not (hit.get("category_code") or hit.get("category_name")):
            return None
        return hit


class _RuleEngine:
    """一次加载、所有解析消费点共用同一份规则快照。

    craft 的 part_type/material/process、类型/ERP 类别
    全部从这里取；不再各模块自己读 JSON、自己写关键词循环。
    """

    def __init__(self, rules):
        self.rules = rules if isinstance(rules, dict) else {}
        craft = [r for r in (self.rules.get("craft_rules") or [])
                 if isinstance(r, dict) and r.get("enabled", True) is not False]
        # ★ 2026-12-03 晚（融合）：material_rules 一条规则同时是「件的判定」和「材料的派生」。
        #   它带 process 段时，要和 craft_rules 的工序判定**等价生效** —— 否则删掉 craft 里
        #   那份同名重复条目后，这批件就丢了工序。这里把它投成 craft 形状并入 process 域，
        #   工序判定链路一行不改（同一个 _craft_by_scope 出口）。
        for _mr in (self.rules.get("material_rules") or []):
            if not isinstance(_mr, dict) or _mr.get("enabled", True) is False:
                continue
            if not isinstance(_mr.get("process"), dict):
                continue
            _as_craft = _craft_input(dict(_mr, scopes=["process"]))
            if _as_craft.get("process"):
                craft.append(_as_craft)
        self._craft_all = craft
        self._craft_by_scope = {
            scope: sorted([r for r in craft if scope in (r.get("scopes") or [])],
                          key=lambda r: _scope_prio(r, scope))
            for scope in _CRAFT_SCOPES if scope != "material"
        }
        # ★ 2026-12-03（用户口径「判定规则和派生材料规则分清楚」）：
        #   工序判定是「一条规则 → N 道工序」，材料派生是「一条配方 → N 条材料行」，
        #   两种结构塞进一条记录，才会出现「两页改同一条、match 各一套、material 只能挂子对象」。
        #   现在 material_rules 独立成表：一条规则只属于一个语义，两页互不覆盖。
        #   ⚠ 别再把 material 并回 craft_rules（scripts/migrate_craft_rules_20261123.py 是旧口径，
        #     它把三类合并成一张表；本模块 2026-12-03 已把材料那半拆回独立表）。
        self._material = sorted(
            [_material_rule_input(r) for r in (self.rules.get("material_rules") or [])
             if isinstance(r, dict) and r.get("enabled", True) is not False],
            key=lambda r: _safe_int(r.get("priority"), 999))
        # 统一规则里带 goods_type + category_code 的才是类型/分类规则。
        # ★ 2026-11-25：只挂 process 范围的「材料分类工序兜底」规则不参与分类判定，
        #   否则分类编号会反向当类型关键词，和真正的分类规则重复判定。
        _typed = [r for r in craft if _target_goods_type(r.get("goods_type"))
                  and str(r.get("category_code") or "").strip()
                  and (set(r.get("scopes") or []) - {"process"})]
        # ★ 2026-12-03 晚（材料行分类全是空 —— 实测 J3577 60 条材料行 sort_code 全空）：
        #   材料行的 ERP 分类编号只能由 material_rules 给：craft_rules 已不收材料规则，
        #   而 _pick_category 只认 type_matcher，两边都不通 → 规则里配的 001/004/012/020
        #   一条也落不下来。这里把带 category_code 的材料规则投一份进 type_matcher：
        #   goods_type 固定 2、scopes 保留 material —— match_for_base 里只有「本来就是
        #   材料」的行能命中（部件行 gt=3 会被 identity_scope 判据挡掉），不会把
        #   「自制部件 + 刨花板」改判成材料。
        for _mr in (self.rules.get("material_rules") or []):
            if not isinstance(_mr, dict) or _mr.get("enabled", True) is False:
                continue
            if str(_mr.get("category_code") or "").strip():
                _typed.append(dict(_mr, goods_type=2, scopes=["material"]))
        self.type_matcher = _TypeMatcher(_typed)

    def craft_rows(self, scope=None):
        if scope == "material":
            return list(self._material)
        if scope:
            return list(self._craft_by_scope.get(scope, []))
        return list(self._craft_all)

    def match_type(self, row, goods_type=None):
        return self.type_matcher.match(row, goods_type=goods_type)

    def match_type_for_base(self, row, base_type):
        return self.type_matcher.match_for_base(row, base_type)


def _rule_engine():
    global _engine_cache
    with _lock:
        if _engine_cache is None:
            _engine_cache = _RuleEngine(load_rules())
        return _engine_cache


def _category_process_template(row):
    """同一份 craft_rules 里按分类编号取 BOM 模板。

    材料分类默认规则只挂 process 范围（避免反向改行身份），但模板仍是
    同一条规则里的字段；这里只读规则数据，不引入任何代码兜底。
    """
    _code = str((row or {}).get("sort_code") or (row or {}).get("category_code") or "").strip()
    if not _code:
        return ""
    for rule in _craft_rows("process"):
        if str(rule.get("category_code") or "").strip() != _code:
            continue
        _tpl = str(rule.get("bom_template_code") or "").strip()
        if _tpl:
            return _tpl
    return ""


def match_bom_template(row):
    """BOM模板唯一入口：只读 craft_rules（类型规则优先，其次部件类型规则）。

    2026-11-25 用户口径「三个字段只能从规则出来」：删掉根级默认模板兜底，
    规则没配就返回空串（页面留空 / 缺口提示），不再统一挂 tymb。
    """
    if not isinstance(row, dict):
        return ""
    _gt = row.get("goods_type")
    try:
        _hit = match_type_rule(row, goods_type=_gt if _gt not in (None, "") else None)
    except Exception:                                          # noqa: BLE001
        _hit = None
    _code = str((_hit or {}).get("bom_template_code") or "").strip()
    if _code:
        return _code
    try:
        _craft = match_part_type_rule(row) or {}
    except Exception:                                          # noqa: BLE001
        _craft = {}
    _code = str(_craft.get("bom_template_code") or "").strip()
    if _code:
        return _code
    return _category_process_template(row)


def apply_rule_fields(row, goods_type=None, clear=True,
                      fields=("process", "template")):
    """工序 / BOM模板的唯一落值入口，全部只读 craft_rules。

    ★ 分类不在这里写：分类唯一入口是 biz_erp_types._pick_category（校验 ERP 类别、
      剔除类型根后写 sort_code），避免两个函数都能改分类编号。
    clear=True（解析落库）：规则没命中的字段一律清空，不保留任何启发式旧值；
    clear=False（读接口补空）：只填空字段，不覆盖人工改过的值。
    返回实际写入的字段字典（供日志）。
    """
    if not isinstance(row, dict):
        return {}
    out = {}
    if "template" in fields:
        # 模板唯一实现：match_bom_template（内部再做类型规则 → 部件类型规则）。
        _tpl = match_bom_template(row)
        _has_tpl = str(row.get("bom_template_code") or "").strip()
        if _tpl and (clear or not _has_tpl):
            row["bom_template_code"] = _tpl
            out["bom_template_code"] = _tpl
        elif clear:
            row["bom_template_code"] = ""
            out["bom_template_code"] = ""

    if "process" in fields:
        _names = []
        # 外购件同样先查规则：外购材料可命中「封边」等具体规则；外购五金不会吃
        # 「部件 * → 组装」通配（match_process_rules 内部已按 make_type 拦截）。
        try:
            _ps = match_process_rules(row) or []
        except Exception:                                        # noqa: BLE001
            _ps = []
        _names = [str((p or {}).get("name") or "").strip() for p in _ps
                  if isinstance(p, dict) and str(p.get("name") or "").strip()]
        _routes = []
        for _p in _ps:
            for _c in ((_p or {}).get("route_categories") or []):
                _c = str(_c).strip()
                if _c and _c not in _routes:
                    _routes.append(_c)
        _has_proc = bool(row.get("procs") or row.get("processes"))
        # ★ 2026-11-28（用户实报「树形表格补了工序，保存还是缺工序」）：
        #   clear=False 的语义是「只补空」，旧实现命中规则就无条件覆盖 ——
        #   人工在 BOM 表补的「包装」保存时被 craft_rules 改回「开料/封边/排钻」。
        #   这里只有空行才让规则补，已有工序（人工或上次规则）一律保留。
        if _names and (clear or not _has_proc):
            row["processes"] = list(_names)
            row["procs"] = [{"name": _n, "times": 1} for _n in _names]
            row["process_basis"] = "规则引擎（craft_rules）"
            # ★ 2026-12-03（用户口径「树形表要有判定规则名称，解析时登记命中的规则」）：
            #   命中即登记，多个规则按命中顺序去重拼接；前端只读展示，不参与匹配。
            row["craft_rule_name"] = " / ".join(
                dict.fromkeys(str((p or {}).get("name") or "").strip()
                              for p in _ps if str((p or {}).get("name") or "").strip()))
            # ★ 2026-12-04：本阶只写加工制程；投料制程是子件对父阶的引用，
            #   由 BOM 树按父阶 process_routes 校验，规则命中不写 feed_route。
            if _routes:
                row["process_routes"] = list(_routes)
                row["process_categories"] = list(_routes)
            elif clear:
                row["process_routes"] = []
                row["process_categories"] = []
            out["processes"] = list(_names)
        elif clear:
            row["processes"] = []
            row["procs"] = []
            row["process_routes"] = []
            row["process_categories"] = []
            row["feed_route"] = ""
            row["craft_rule_name"] = ""
            out["processes"] = []
    return out



def _craft_text(part, field):
    """按 craft_rules.match.field 取匹配文本（与 type_match 共用 _rule_text）。"""
    return _rule_text(part, field)


def _craft_matches(rule, part, is_leaf=None, scope=None):
    """一条 canonical 规则对部件是否命中；scope 优先读 match_by_scope。"""
    cond = _scope_condition(rule, scope)
    return _condition_match(cond.get("field"), cond.get("keywords"), part,
                            is_leaf=is_leaf, category_code=rule.get("category_code"))


def _craft_procs(rule):
    p = rule.get("process") if isinstance(rule.get("process"), dict) else {}
    return [str(x).strip() for x in (p.get("standard_processes") or []) if str(x).strip()]


def _routes_for_processes(process_names, fallback=None):
    """工序名 → 主制程名称：只认 `bom_process.proc_code_map` 这张唯一映射。

    2026-11-30（用户口径「一般制程就一个」）：默认取第一道有实际制程的工序；
    规则页允许在实际库选项里人工修正，因此这里只负责“无显式配置时”的派生。
    """
    try:
        from backend.bom_process import route_categories_for as _rcf
        _derived = _rcf(process_names)
    except Exception:                                                    # noqa: BLE001
        _derived = []
    return _derived[:1] or _uniq(fallback or [])[:1]


def _craft_route_groups(rule):
    """「加工制程 → N 道工序」的唯一读口。

    ★ 2026-12-03（用户口径「制程拆成投料制程 + 多个加工制程，加工制程挂 n 道工序」）：
      process.routes = [{name: 制程, processes: [{name, times}]}] 是唯一真源；
      旧的「工序数组 + 单个 route_categories」在这里按工序归组成同一种形状，
      上层（工序判定 / BOM 树 / 弹窗）只认这一种结构。
    """
    p = rule.get("process") if isinstance(rule.get("process"), dict) else {}
    groups, seen = [], {}
    for rr in (p.get("routes") or []):
        if not isinstance(rr, dict):
            continue
        nm = str(rr.get("name") or "").strip()
        if not nm:
            continue
        g = seen.get(nm)
        if g is None:
            g = seen[nm] = {"name": nm, "processes": []}
            groups.append(g)
        for it in (rr.get("processes") or []):
            pn = str((it.get("name") if isinstance(it, dict) else it) or "").strip()
            if not pn:
                continue
            times = _safe_int((it or {}).get("times") if isinstance(it, dict) else 1, 1)
            _item = {"name": pn, "times": times if 1 < times <= 99 else 1}
            # ★ 2026-12-03：工序项允许自带 ERP 工序码与流程單價（Excel 制程线拆出来的
            #   真数据），原样带下去，避免上层只能靠工序名反查映射表。
            if isinstance(it, dict):
                for _k in ("mr_code", "proc_code", "unit_price"):
                    if it.get(_k) not in (None, ""):
                        _item[_k] = it.get(_k)
            g["processes"].append(_item)
    groups = [g for g in groups if g["processes"]]
    if groups:
        return groups
    # 旧结构：所有工序都挂那一个制程（route_categories 或按工序→制程映射兜底）
    procs = _craft_procs(rule)
    if not procs:
        return []
    times = _craft_proc_times(rule)
    nm = (_uniq(p.get("route_categories") or [])[:1]
          or _routes_for_processes(procs, []))[:1]
    # ★ 2026-12-06（用户口径「解析没有把逻辑考虑全，思考数据闭环，俩边加工制程得一致」）：
    #   规则没配制程、工序也归不到制程时，旧代码造字面量「默认制程」——
    #   这不是 ERP 制程主档（BOM009_FrmMRouting 13 条工段 BLN01…BNL13）里的任何一道，
    #   BOM 页显示「默认制程」、BOR 页也显示「默认制程」、推送落 M: 假码必被拒单。
    #   没有制程就是没有：返回空，上层按「本阶无加工制程」处理，绝不造假名。
    if not nm:
        return []
    return [{"name": nm[0],
             "processes": [{"name": x, "times": times.get(x, 1)} for x in procs]}]


def _craft_routes(rule):
    """规则命中的**本阶加工制程**（可多道）。

    ★ 2026-12-04：加工制程属于本阶，投料制程是子件对父阶制程的引用，两者彻底分开。
      `feed_route` 不再冒充本阶制程；这里只返回 routes 里的制程名。
    """
    groups = _craft_route_groups(rule)
    if groups:
        return _uniq([g["name"] for g in groups])
    return _routes_for_processes(_craft_procs(rule), [])


# ★ 2026-11-26（用户口径「判定规则要能配工序次数」）：
#   process.times = {工序名: 次数}，只记 >1 的；没有该键 = 1 次。
#   standard_processes 仍是字符串数组（保持旧规则/旧接口可读），次数单独一张小表。
def _craft_proc_times(rule):
    p = rule.get("process") if isinstance(rule.get("process"), dict) else {}
    raw = p.get("times") if isinstance(p.get("times"), dict) else {}
    out = {}
    for name in _craft_procs(rule):
        try:
            times = int(raw.get(name, 1))
        except (TypeError, ValueError):
            times = 1
        out[name] = times if 1 < times <= 99 else 1
    return out


def craft_process_items(rule):
    """规则 → [{'name','times','route_categories'}]：工序判定的唯一出口。

    ★ 2026-12-03：每道工序带**自己所属的加工制程**（`_craft_route_groups` 的行），
      不再一律套「投料制程」；BOR 树靠这个把工序挂回对应制程。
      旧调用方只读 name/times，额外键不影响兼容。
    """
    _out = []
    for g in _craft_route_groups(rule):
        for it in g["processes"]:
            _it = {"name": it["name"], "times": it["times"],
                   "route_categories": [g["name"]]}
            # ★ 2026-12-04（用户实报「工序单价和 excel 对不上」）：规则里配的
            #   `unit_price` 必须透出，否则 BOR 只能按全局价目表猜 —— 价目表缺项的
            #   工序一律落 0，`沖單邊孔` 还会被全局价 0.6 盖掉 excel 的 0.05。
            _up = it.get("unit_price")
            if _up not in (None, ""):
                _it["unit_price"] = _up
            _out.append(_it)
    if _out:
        return _out
    _routes = _craft_routes(rule)
    _times = _craft_proc_times(rule)
    for name in _craft_procs(rule):
        _it = {"name": name, "times": _times.get(name, 1)}
        if _routes:
            _it["route_categories"] = list(_routes)
        _out.append(_it)
    return _out


def default_process_code_map():
    """全局工序代号兜底（同义工序 + 板式线最常用的工序码）。"""
    return {k: {"mr_code": v[0], "proc_code": v[1]} for k, v in _ALIAS_PROCESS_CODES.items()}


def _scope_prio(rule, scope):
    pb = rule.get("priority_by_scope") if isinstance(rule.get("priority_by_scope"), dict) else {}
    try:
        return int(pb.get(scope, rule.get("priority", 999)))
    except (TypeError, ValueError):
        return 999


def _craft_rows(scope=None):
    # 匹配热路径不 deepcopy：规则快照只读，37 条 × 75,236 条物料时深拷贝会成瓶颈。
    return _rule_engine().craft_rows(scope)


def _craft_input(rule):
    """canonical 规则进 API 的归一化：只留一份关键词/工序/优先级。"""
    out = copy.deepcopy(rule) if isinstance(rule, dict) else {}
    out["id"] = str(out.get("id") or "").strip()
    out["name"] = str(out.get("name") or out["id"]).strip()
    out["enabled"] = bool(out.get("enabled", True))

    scopes = [s for s in (out.get("scopes") or [])
              if s in _CRAFT_SCOPES and s != "material"]
    out["scopes"] = _uniq(scopes)
    # ★ 2026-12-03：material 已独立成表（material_rules），craft_rules 不再承载材料派生。
    out.pop("material", None)
    cond = out.get("match") if isinstance(out.get("match"), dict) else {}
    out["match"] = {
        "field": str(cond.get("field") or "name").strip() or "name",
        "keywords": _uniq(cond.get("keywords") or []),
    }
    by_scope = out.get("match_by_scope") if isinstance(out.get("match_by_scope"), dict) else {}
    out["match_by_scope"] = {}
    for s in out["scopes"]:
        c = by_scope.get(s) if isinstance(by_scope.get(s), dict) else out["match"]
        out["match_by_scope"][s] = {
            "field": str(c.get("field") or "name").strip() or "name",
            "keywords": _uniq(c.get("keywords") or []),
        }

    pb = out.get("priority_by_scope") if isinstance(out.get("priority_by_scope"), dict) else {}
    out["priority"] = _safe_int(out.get("priority", min(
        [_safe_int(v, 999) for v in pb.values()] or [999])), 999)
    out["priority_by_scope"] = {
        s: _safe_int(pb.get(s, out["priority"]), 999)
        for s in out["scopes"]
    }

    ptype = out.get("part_type")
    out["part_type"] = str(ptype).strip() if ptype not in (None, "") else None
    # 统一规则：货品类型 + ERP 分类编号（只存编号，名称接口回填）
    gt = _target_goods_type(out.get("goods_type"))
    if gt:
        out["goods_type"] = gt
    else:
        out.pop("goods_type", None)
    out["category_code"] = str(out.get("category_code") or "").strip()
    # ★ 2026-11-25（用户实报「关键字没对好」）：category_code 是精确比对，
    #   关键词必须落分类编号本身；历史批量规则若写成名称/空值，保存时统一回正。
    _cat_code = out["category_code"]
    if _cat_code:
        for _cond in [out["match"]] + list(out["match_by_scope"].values()):
            if str(_cond.get("field") or "").strip() == "category_code":
                _cond["keywords"] = [_cat_code]
    # BOM 模板：类型规则 / 统一规则共用同一口径；统一规则填了就挂到树形 BOM。
    out["bom_template_code"] = str(out.get("bom_template_code") or "").strip()
    # ★ 2026-12-01：用量计算口径只接受白名单；空=沿用类型/几何自动判。
    _um = str(out.get("usage_mode") or "").strip()
    out["usage_mode"] = _um if _um in _USAGE_MODE_VALUES else ""

    proc = out.get("process") if isinstance(out.get("process"), dict) else None
    if proc:
        _codes = {}
        _raw_codes = proc.get("process_codes")
        if isinstance(_raw_codes, dict):
            for _pn, _cv in _raw_codes.items():
                _pn = str(_pn or "").strip()
                if not _pn:
                    continue
                if isinstance(_cv, dict):
                    _mr = str(_cv.get("mr_code") or "").strip()
                    _op = str(_cv.get("proc_code") or "").strip()
                elif isinstance(_cv, (list, tuple)) and _cv:
                    # 兼容 [制程代号, 工序代号] 简写
                    _mr = str(_cv[0] or "").strip()
                    _op = str(_cv[1] or "").strip() if len(_cv) > 1 else ""
                else:
                    _mr, _op = "", ""
                if _mr or _op:
                    _codes[_pn] = {"mr_code": _mr, "proc_code": _op}
        # ★ 2026-11-26：standard_processes 仍是字符串数组，次数单独存 process.times；
        #   只保留实际选中且 >1 次的工序，避免脏键残留。
        # ★ 2026-12-03（用户口径「一条规则 = 1 个投料制程 + N 个加工制程，每个制程挂
        #   n 道工序」）：process.routes 是唯一真源；standard_processes / times /
        #   route_categories 全部由它派生，前端只提交 routes + feed_route，不再各写一份。
        _groups = _craft_route_groups({"process": {
            "routes": proc.get("routes"),
            "standard_processes": proc.get("standard_processes"),
            "times": proc.get("times"),
            "route_categories": proc.get("route_categories"),
        }})
        _groups = [{"name": g["name"], "processes": g["processes"]} for g in _groups]
        _sp, _times = [], {}
        # ★ 2026-12-03：routes 里带工序码时补进 process_codes（显式配置优先，不覆盖）
        for _g in _groups:
            for _it in _g["processes"]:
                _pn = _it["name"]
                if _pn in _codes:
                    continue
                _pc = str(_it.get("proc_code") or "").strip()
                if _pc:
                    _codes[_pn] = {"mr_code": str(_it.get("mr_code") or "").strip(),
                                   "proc_code": _pc}
        for _g in _groups:
            for _it in _g["processes"]:
                if _it["name"] not in _sp:
                    _sp.append(_it["name"])
                if _it["times"] > 1:
                    _times[_it["name"]] = _it["times"]
        _feed = str(proc.get("feed_route") or "").strip()
        _names = [g["name"] for g in _groups]
        # ★ 2026-12-04：feed_route 只是「默认投料制程」偏好，属于父阶的加工制程，
        #   不再强塞进本阶 routes / 改成第一道。BOM 树解析时按父阶 process_routes 校验，
        #   不命中就取父阶第一道；规则保存本身不伪造制程。
        out["process"] = {
            "standard_processes": _sp,
            "process_codes": _codes,
            "times": _times,
            "feed_route": _feed,
            "routes": _groups,
            # 兼容旧读取方：本阶加工制程全集（投料制程不再混进来）
            "route_categories": _names,
        }
    else:
        out["process"] = None
    out["purchase"] = bool(out.get("purchase"))
    out.pop("legacy_ids", None)
    out["description"] = str(out.get("description") or "").strip()
    out["industry"] = str(out.get("industry") or "").strip()
    if out.get("group"):
        out["group"] = str(out["group"]).strip()
    else:
        out.pop("group", None)
    return out


def _clean_mat_rows(rows):
    """材料行清洗（1..N）：名称/规格/单位 + 派生落点三列，空行丢弃。

    ★ 2026-12-03（用户口径「基材取材质派生，本来就是一条派生规则」）：
      不再有「基材行 + 附加行」两套机制——**第一行就是基材行**，名称留空或写
      `{material}` 表示取图纸声明的材质；第 2 行起是面料/海绵/木架这类附加材料。
      基材行的 spec/unit 由板件尺寸与物料库决定，这里存了也不消费。
    ★ 2026-12-03 晚（用户口径「少了材料、部件标识、ERP编号、用量计算」）：
      一行不只回答「叫什么料」，还要回答「落成什么」：
        part_flag   material=材料行（默认）/ part=部件行 / purchase=外购件行
        erp_code    写死 ERP 编号（空 = 按本地主数据自动匹配）
        usage_mode  用量口径 m2 / m / kg / 件（空 = 沿用物料库单位）
      三列都是覆盖语义：不填 = 完全沿用原逻辑。
    """
    out = []
    for r in (rows or []):
        if not isinstance(r, dict):
            continue
        it = {"name": str(r.get("name") or "").strip(),
              "spec": str(r.get("spec") or "").strip(),
              "unit": str(r.get("unit") or "").strip(),
              "part_flag": str(r.get("part_flag") or "").strip(),
              "erp_code": str(r.get("erp_code") or "").strip(),
              "usage_mode": str(r.get("usage_mode") or "").strip()}
        if it["name"] or it["spec"] or it["unit"]:
            out.append(it)
    return out


def _material_rule_input(rule):
    """一条材料派生规则的唯一归一化口（扁平结构，不再套 material 子对象）。

    字段就这些：命中条件 → 派生哪些材料行。工序/分类不在这里，改去「判定规则」。
    `name_tpl` 只作旧配置兼容读入（早于「首行=基材」的那版），归一化后写进 rows[0]。
    """
    out = {}
    out["id"] = str((rule or {}).get("id") or "").strip()
    out["name"] = str((rule or {}).get("name") or out["id"]).strip()
    out["enabled"] = bool((rule or {}).get("enabled", True))
    cond = (rule or {}).get("match") if isinstance((rule or {}).get("match"), dict) else {}
    out["match"] = {
        "field": str(cond.get("field") or "name").strip() or "name",
        "keywords": _uniq(cond.get("keywords") or []),
    }
    out["priority"] = _safe_int((rule or {}).get("priority"), 100)
    out["generate"] = bool((rule or {}).get("generate", True))
    out["material_type"] = str((rule or {}).get("material_type") or "").strip()
    # ★ 2026-12-03 晚（用户口径「判定规则里材料的判定得跟派生融合」）：
    #   同一条规则同时回答「这是什么件 + 走哪些制程工序 + 派生成哪些材料行」。
    #   判定的那半原样从本表读，craft_rules 里那批同名重复条目迁完即删 ——
    #   否则两页各存一份，改一处另一处不动（用户实报「还是不直观」的真因之一）。
    out["goods_type"] = _target_goods_type((rule or {}).get("goods_type")) or ""
    out["category_code"] = str((rule or {}).get("category_code") or "").strip()
    out["bom_template_code"] = str((rule or {}).get("bom_template_code") or "").strip()
    _um = str((rule or {}).get("usage_mode") or "").strip()
    out["usage_mode"] = _um if _um in _USAGE_MODE_VALUES else ""
    out["process"] = _craft_input({"process": (rule or {}).get("process")})["process"] \
        if isinstance((rule or {}).get("process"), dict) else None
    rows = _clean_mat_rows((rule or {}).get("rows"))
    _tpl = str((rule or {}).get("name_tpl") or "").strip()
    if _tpl:
        # 旧配置：顶层 name_tpl 指定基材名，rows 全是附加料 → 折成首行基材
        rows.insert(0, {"name": _tpl, "spec": "", "unit": ""})
    elif not rows:
        rows = [{"name": _MAT_BASE_TPL, "spec": "", "unit": ""}]
    # ★ 2026-12-03（用户口径「派生规则里写死的材料就是它下阶的料」）：
    #   首行本身就是基材行 —— name 留空/`{material}` = 取图纸声明材质（默认，零回归）；
    #   写死文字 = 固定基材名（如 HR鐵板 3.0*1250*2500MM），同一行的
    #   unit / erp_code / usage_mode 一起保留，材料库建档后直接落料号与用量口径。
    #   旧逻辑把「首行写了具体名」当成附加料、前面硬插一条 {material} 基材行，
    #   导致写死的材料只能当附加料、基材那行永远取不到图纸材质 → 照样缺基材。
    out["rows"] = rows
    out["needs_leaf_only"] = bool((rule or {}).get("needs_leaf_only"))
    return out


def _material_rule_from_craft(rule):
    """旧配置迁移：craft_rules 里带 material 子对象的规则 → 一条扁平材料规则。

    只给迁移脚本/旧配置兼容用；运行期不再读 craft_rules 的 material。
    """
    rule = rule or {}
    mat = rule.get("material") if isinstance(rule.get("material"), dict) else {}
    cond = (rule.get("match_by_scope") or {}).get("material") or rule.get("match") or {}
    prio = (rule.get("priority_by_scope") or {}).get("material", rule.get("priority"))
    return _material_rule_input({
        "id": rule.get("id"),
        "name": rule.get("name"),
        "enabled": rule.get("enabled", True),
        "match": cond,
        "priority": prio,
        "generate": mat.get("generate", True),
        "material_type": mat.get("material_type"),
        "name_tpl": mat.get("name_tpl"),
        "rows": mat.get("rows"),
        "needs_leaf_only": mat.get("needs_leaf_only"),
        "description": rule.get("description"),
    })


def _uniq(items):
    out = []
    for x in items or []:
        s = str(x or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def _safe_int(value, default=999):
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(default)


def _rule_input(rule):
    """非 craft 的列表规则原样落库（当前无此类；保留给参数型之外的扩展）。"""
    return copy.deepcopy(rule) if isinstance(rule, dict) else {}


def get_rules(category=None):
    """获取规则：列表型类别返回规则 list，参数型类别返回参数 dict。

    craft_rules 是唯一三合一列表；参数型类别仍按 dict 原样返回。
    """
    rules = load_rules()
    if category:
        val = rules.get(category)
        if isinstance(val, dict):
            return copy.deepcopy(val)
        return copy.deepcopy(val or [])
    return rules


def _reject_material_in_craft(category, rule):
    """★ 2026-12-03（用户口径「判定规则不能设置材料的规则」）：材料只有一个家。

    材料分类编号是纯数字（001/002/…/540），部件/产品分类是字母开头（TY01/BCP01/CP001）。
    判定规则若挂数字分类，等于在第二处又判一遍材料 —— 直接拒，指回派生材料规则页。
    """
    if category != "craft_rules":
        return
    code = str((rule or {}).get("category_code") or "").strip()
    if code.isdigit():
        raise ValueError(
            "分类 %s 是材料分类：材料的判定统一在「派生材料规则」里配（命中条件 + "
            "派生成哪些行 + 制程工序同一条），判定规则页只管部件和产品。" % code)


def update_rule(category, rule_id, updates):
    """更新单条规则。canonical 类别在边界归一字段。"""
    rules = load_rules()
    for r in rules.get(category, []):
        if r.get("id") == rule_id:
            if category == "craft_rules":
                _reject_material_in_craft(category, {**r, **dict(updates or {})})
                upd = dict(updates or {})
                # 页面只给一个“关键词”输入框：只同步那些原本跟 rule.match 完全一致的
                # scope；像 profile 这种「材料不吃铝合金、工序吃」的差异 scope 必须保留。
                if "match" in upd and "match_by_scope" not in upd:
                    old_match = r.get("match") if isinstance(r.get("match"), dict) else {}
                    old_by = r.get("match_by_scope") if isinstance(r.get("match_by_scope"), dict) else {}
                    new_by = {}
                    for s, c in old_by.items():
                        if (isinstance(c, dict)
                                and list(c.get("keywords") or []) == list(old_match.get("keywords") or [])
                                and str(c.get("field") or "") == str(old_match.get("field") or "")):
                            new_by[s] = copy.deepcopy(upd["match"])
                        else:
                            new_by[s] = c
                    upd["match_by_scope"] = new_by
                if "priority" in upd and "priority_by_scope" not in upd:
                    upd["priority_by_scope"] = {
                        s: upd.get("priority") for s in (r.get("scopes") or [])}
                merged = {**copy.deepcopy(r), **upd}
                r.clear()
                r.update(_craft_input(merged))
            elif category == "material_rules":
                # 材料规则是扁平结构，浅合并后整条归一（前端只提交改动的那几键）
                merged = {**copy.deepcopy(r), **dict(updates or {})}
                r.clear()
                r.update(_material_rule_input(merged))
            else:
                r.update(_rule_input(updates))
            save_rules(rules)
            return True
    return False


def update_param(category, key, value):
    """更新参数型规则的键值对（按原值类型转换，别把数字存成字符串）。"""
    rules = load_rules()
    if category not in rules:
        return False
    if key not in rules[category]:
        return False
    old = rules[category][key]
    if isinstance(old, bool):
        value = bool(value)
    elif isinstance(old, int):
        try:
            value = int(float(value))
        except (TypeError, ValueError):
            pass
    elif isinstance(old, float):
        try:
            value = float(value)
        except (TypeError, ValueError):
            pass
    rules[category][key] = value
    save_rules(rules)
    return True


def _next_rule_id(category, rules):
    """新增规则自动发号：{前缀}_{三位序号}，跳过已占用的号。

    ★ 2026-11-25（用户口径「id 得自动生成」）：旧流程要求前端手填 ID，
      填重了就保存失败、填乱了列表排序也就乱了。编号只由后端发一次，
      前端弹窗把 ID 留空即可；已有规则同一前缀的序号继续往上加。
    """
    prefix = {"craft_rules": "craft",
              "material_rules": "mat",
              "type_match_rules": "type",
              "erp_code_rules": "erp",
              "skill_match_rules": "sm"}.get(category, "rule")
    used = {str(r.get("id") or "") for r in (rules.get(category) or []) if isinstance(r, dict)}
    n = 0
    for rid in used:
        if rid.startswith(prefix + "_") and rid[len(prefix) + 1:].isdigit():
            n = max(n, int(rid[len(prefix) + 1:]))
    while True:
        n += 1
        cand = "%s_%03d" % (prefix, n)
        if cand not in used:
            return cand


def add_rule(category, rule):
    """新增一条规则。id 缺省时自动发号；已给出则必须唯一（防前端重复提交写两条）。"""
    _reject_material_in_craft(category, rule)
    rules = load_rules()
    rid = str((rule or {}).get("id") or "").strip()
    if not rid:
        rid = _next_rule_id(category, rules)
        rule = dict(rule or {})
        rule["id"] = rid
    if any(str(r.get("id") or "") == rid for r in rules.get(category, [])):
        raise ValueError("规则 id 已存在：%s" % rid)
    rules.setdefault(category, []).append(
        _craft_input(rule) if category == "craft_rules"
        else (_material_rule_input(rule) if category == "material_rules"
              else _rule_input(rule)))
    save_rules(rules)
    return rid


def delete_rule(category, rule_id):
    """删除一条规则。"""
    rules = load_rules()
    rules[category] = [r for r in rules.get(category, []) if r.get("id") != rule_id]
    save_rules(rules)


def reset_rules():
    """重置为唯一默认种子。"""
    global _cache
    with _lock:
        _cache = _load_default()
        save_rules(_cache)
        return _cache


# ============ 规则匹配引擎（全部读 craft_rules） ============
def _row_goods_type(row):
    """行身份 → 货品类型（1 产品 / 2 材料 / 3 部件）。规则按这个身份命中。

    ★ 2026-11-25d（用户实报「配了五金规则、点匹配规则没回填工序」）：
      外购件在 ERP 里是「材料类货品」（五金/封边条/板材都归材料），但解析行的
      kind 是 part，旧实现一律判成 3（部件）→ 货品类型=材料的规则永远命中不了
      外购五金，工序栏一直空。这里把 make_type=外购 的行归到 2（材料）。
      自制部件仍是 3、产品仍是 1，`*` 规则各管各的类型不变。
    """
    if _looks_like_product_row(row):
        return 1
    if _looks_like_material_row(row):
        return 2
    if str(row.get("make_type") or "").strip() == "外购":
        return 2
    return 3


def _match_type_rule(part):
    """命中「部件类型」范围，返回兼容旧调用方的 action 字典。

    ★ 2026-11-25b（实报「部件/外购行工序全是包装」）：旧实现按优先级取第一条命中的
    part_type 规则，`产品统一规则 * → 包装`（goods_type=1）和
    `部件通用规则 * → 组装`（goods_type=3）优先级都是 1，产品那条排在前面，
    于是部件和外购五金全被判成「产品→包装」。改为按**行身份**的货品类型去匹配
    （engine.match_type 是同一份规则快照，也是前端「匹配规则」用的实现）。
    """
    name = str((part or {}).get("name") or "").lower()
    if not name:
        return None
    _gt = _row_goods_type(part)
    try:
        hit = _rule_engine().match_type(part, goods_type=_gt)
    except Exception:                                        # noqa: BLE001
        hit = None
    if not hit:
        return None
    _rule = hit.get("rule") if isinstance(hit.get("rule"), dict) else {}
    _proc = _rule.get("process") if isinstance(_rule.get("process"), dict) else {}
    return {
        "type": "set_part_type",
        "value": str(_rule.get("part_type") or hit.get("type_label") or ""),
        "standard_processes": [str(x).strip() for x in (_proc.get("standard_processes") or [])
                               if str(x).strip()],
        "process_times": _craft_proc_times(_rule),
        "purchase": bool(_rule.get("purchase")),
        "bom_template_code": str(hit.get("bom_template_code")
                                 or _rule.get("bom_template_code") or "").strip(),
        "description": _rule.get("description") or "",
        "is_wildcard": bool(hit.get("is_wildcard")),
        # ★ 2026-12-04（用户实报「产品加工制程应该是包装，判定成工具包装」）：
        #   原样带上规则本体，`_craft_items_from_action` 才能取到规则里显式配的
        #   `process.routes[].name`；不带就只能按工序名反查 ERP 工序主档 ——
        #   主档里「包装」的 mr_code 被填成「工具包裝」，界面就露错名。
        "rule": _rule,
    }


def match_part_type_rule(part):
    """部件类型规则 - 类型 + 工序归属（同一处配置）。"""
    return _match_type_rule(part)


def match_part_type_rules(part):
    """根据部件名称匹配类型，返回类型名；没命中返回空串。"""
    action = _match_type_rule(part)
    if action is None:
        return ""
    return action.get("value", "")


def match_type_rule(row, rules=None, goods_type=None):
    """货品类型 / ERP 类别匹配的唯一实现。

    rules 只用于测试/兼容注入；解析链路不传，直接吃同一个规则快照。
    统一规则先命中；统一规则没有覆盖到的历史材料名，再走只读兜底表。
    """
    if rules is None:
        return _rule_engine().match_type(row, goods_type=goods_type)
    return _TypeMatcher(rules).match(row, goods_type=goods_type)


def match_usage_mode(row):
    """命中规则上的「用量计算」口径；没配返回空串（走原来的类型/几何自动判）。

    与分类/工序共用同一份 craft_rules：一条规则命中后，`usage_mode` 一起带出。
    按行身份优先对应范围（材料先 material、部件先 part_type），再按规则优先级；
    只认显式配了 usage_mode 的规则，没配的规则不会截断后面的匹配。
    """
    row = row or {}
    try:
        gt = _row_goods_type(row)
    except Exception:                                        # noqa: BLE001
        gt = None
    scopes = (("material", "part_type", "process", "type") if gt == 2
              else ("part_type", "material", "process", "type"))
    for scope in scopes:
        for rule in _rule_engine().craft_rows(scope):
            mode = str(rule.get("usage_mode") or "").strip()
            if mode not in _USAGE_MODE_VALUES or not mode:
                continue
            _gt = _target_goods_type(rule.get("goods_type"))
            if _gt and gt and int(_gt) != int(gt):
                continue
            if _craft_matches(rule, row, scope=scope):
                return mode
    return ""


def match_type_rule_for_base(row, base_type, rules=None):
    """按行基础类型取规则：具体关键词可改类型，`*` 只匹配同类型。"""
    if rules is None:
        return _rule_engine().match_type_for_base(row, base_type)
    return _TypeMatcher(rules).match_for_base(row, base_type)


def category_hit_type_rule(row, goods_type, rules=None):
    """命中目标类型且填了 ERP 类别编号时返回命中信息。

    2026-11-25 用户口径：类型匹配里 `*` 表示「该货品类型全命中」，
    允许把配置的 ERP 类别 / BOM 模板落到该类型的行上。
    """
    hit = match_type_rule(row, rules=rules, goods_type=goods_type)
    if not hit or int(hit["goods_type"]) != int(goods_type):
        return None
    if not (hit.get("category_code") or hit.get("category_name")):
        return None
    return hit


def _proc_rule_applies(rule, row_goods_type):
    """process 范围规则是否适用于该行身份。

    ★ 2026-11-25c（用户口径「得认这个 * 就是全部的意思，部件就是部件的，产品就是产品的」）：
      `*` 不是要跳过的脏数据，它表示「该货品类型全命中」。规则声明了 goods_type
      就只作用于那一类行（1 产品 / 2 材料 / 3 部件）；没声明的（如材质/关键词规则）
      视为通用，仍由关键词本身决定命中范围。禁止再用「跳过 *」来兜错。
    """
    _gt = _target_goods_type((rule or {}).get("goods_type"))
    return (not _gt) or int(_gt) == int(row_goods_type)


def match_process_rules(part):
    """工序推断：材质范围 → 部件类型 → 名称/材质 → 该类型通配默认。

    全部从 craft_rules 的 process 范围取；旧 process_rules 已删除。
    ★ 2026-11-25c（用户口径「身份短路删除该逻辑」）：不再有产品/材料/部件的
      身份短路分支。所有行走同一条链路，靠规则的 goods_type 决定「`*` 在谁身上
      等于全部」：产品行命中产品 `*`、部件行命中部件 `*`、材料行走关键词规则。
    """
    rows = _craft_rows("process")
    _gt = _row_goods_type(part)

    # ★ 2026-12-04（用户口径「派生材料规则里面都不应该有工序，只能投料制程」）：
    #   material_rules 的 process 已整体迁到 craft_rules（`mt_*` 规则），材料规则
    #   只负责「派生哪几行料」。所以这里不再用 `should_generate/has_process` 短路
    #   工序判定 —— 工序一律按 craft_rules 判，外购无命中由末尾「外购不吃通配」兜住。
    #   旧代码在本处 return []，会让封边带/自制B类拉手这类「不派生料但要加工」的件丢工序。

    # ★ 2026-12-04（用户实报「加工制程下的工序和 excel 对不上」）：
    #   装配体名**精确等于**某条规则的关键词时，这条规则优先于材料粗分类。
    #   「床板小方管」是装配体（下挂管材子件），但 category 被解析成材料，
    #   旧顺序下先走材料分支的关键词包含匹配，被通用「方管→切管」抢走，
    #   excel 里的 3 道焊接永远落不下来。
    #   只对 `_is_assembly` 行生效 —— 材料行（管材/铁线本体）保持原判定，
    #   否则 `立管/橫管` 这类子件会按包含关系套上部件工序。
    _nm_exact = str(part.get("name") or "").strip()
    if _nm_exact and part.get("_is_assembly"):
        for rule in sorted(rows, key=lambda r: _scope_prio(r, "process")):
            _cond = (rule.get("match_by_scope") or {}).get("process") or rule.get("match") or {}
            if str(_cond.get("field") or "") != "name":
                continue
            _kw = [str(x).strip() for x in (_cond.get("keywords") or []) if str(x).strip()]
            if _nm_exact in _kw and _craft_procs(rule):
                return craft_process_items(rule)

    # ★ 2026-11-25b（用户口径「材料行也要参与判定，封边条要匹配到封边」）：
    #   材料行不再短路成空 —— 按关键词规则判定工序（`*` 仅对「货品类型=材料」的
    #   规则有效，产品/部件 `*` 不会落到材料上）。命不中才当「无加工工序」。
    if _looks_like_material_row(part):
        # ① 先按 ERP 分类编号精确兜底：行上有 sort_code 时，同分类规则优先，
        #    避免「011 拉手」按名称抢走「0112 B类拉手（自制）」的工序。
        _row_code = _norm(str(part.get("sort_code") or part.get("category_code") or ""))
        if _row_code:
            for rule in sorted(rows, key=lambda r: _scope_prio(r, "process")):
                if not _proc_rule_applies(rule, _gt):
                    continue
                if _norm(str(rule.get("category_code") or "")) != _row_code:
                    continue
                procs = _craft_procs(rule)
                if procs:
                    return craft_process_items(rule)
        # ② 行上没有分类编号（或该分类无规则）时，再按真实材料名/材质关键词命中。
        for rule in sorted(rows, key=lambda r: _scope_prio(r, "process")):
            if not _proc_rule_applies(rule, _gt):
                continue
            if _craft_matches(rule, part, scope="process"):
                procs = _craft_procs(rule)
                if procs:
                    return craft_process_items(rule)
        return []

    # ① 材质规则（field=material）—— 材质决定路线，最硬
    for rule in rows:
        scope_cond = (rule.get("match_by_scope") or {}).get("process") or rule.get("match") or {}
        if str(scope_cond.get("field") or "") != "material":
            continue
        if _craft_matches(rule, part, scope="process"):
            return craft_process_items(rule)

    # ② 部件类型自带工序归属；外购件明确免加工
    #   ★ 2026-12-03（材料判定全并入 material_rules）：「全部部件 *」这类通配兜底
    #     不能提前短路 —— 它会给所有部件拍一道「组装」，把 wood_panel 这种按关键词
    #     判出来的真实制程（开料/封边/排钻）吃掉。通配留到最后再兜。
    action = _match_type_rule(part)
    _wild = None
    if action is not None:
        if action.get("is_wildcard"):
            _wild = action
        elif action.get("purchase"):
            return []
        else:
            items = _craft_items_from_action(action)
            if items:
                return items

    # ③ 规格形状预判已删除：管/型材/板件也由 craft_rules 的关键词/材质规则判定，
    #    代码不再按 spec 形状或 legacy 规则 id 兜底选工序。规则没命中就留空进缺口。

    # ④ 其余名称/材质规则：`*` 合法（在该货品类型内 = 全部），按优先级让关键词规则
    #    先于通配兜底；规则的 goods_type 声明了类型时只作用于那一类行。
    for rule in sorted(rows, key=lambda r: _scope_prio(r, "process")):
        if not _proc_rule_applies(rule, _gt):
            continue
        if _craft_matches(rule, part, scope="process"):
            procs = _craft_procs(rule)
            if procs:
                return craft_process_items(rule)

    # ⑤ 通用部件兜底（「全部部件 *」= 组装）：具体工艺规则都没命中才用。
    #   外购件不吃通配默认工序（外购五金不加工），保持既有口径。
    if _wild is not None:
        if str(part.get("make_type") or "").strip() == "外购":
            return []
        return _craft_items_from_action(_wild) or []
    return []


def _looks_like_product_row(row):
    """产品身份判定：只用于默认工序短路，不参与类型/分类判定。"""
    row = row or {}
    if row.get("_is_product_row") or row.get("is_product"):
        return True
    for key in ("type", "kind", "node_type", "bom_level"):
        if str(row.get(key) or "").strip().lower() in ("product", "产品"):
            return True
    return str(row.get("category") or "").strip() == "产品"


def _looks_like_material_row(row):
    """材料身份判定（工序/分类/缺口共用一套口径）。

    ★ 2026-11-25b（用户实报「材料行为啥没匹配到工序」）：解析行不带 category 列，
    kind 有 mat / material 两种写法，还有 is_material/_selfmat 标记。旧实现只认
    kind=="mat"，material 写法的材料行掉进通配规则，被套成「包装」。
    """
    row = row or {}
    return (str(row.get("kind") or "").strip() in ("mat", "material")
            or str(row.get("category") or "").strip() == "材料"
            or bool(row.get("is_material"))
            or bool(row.get("_selfmat")))


def is_product_row(row):
    """公开身份判定，工序清洗/产品默认工序共用，避免各写一套。"""
    return _looks_like_product_row(row)


def is_material_row(row):
    """公开身份判定，工序清洗/材料默认工序共用，避免各写一套。"""
    return _looks_like_material_row(row)


def default_product_process_name():
    """产品默认工序只从 craft_rules 读，不在解析/树/导出各写一份。

    ★ 2026-11-25c：产品工序以 process 范围的「全部产品 *」为准（用户当前配置=包装）；
      process 范围没配时才回退 type 范围同一条通配规则的 standard_processes。
    """
    _probe = {"_is_product_row": True, "name": "产品"}
    for rule in sorted(_craft_rows("process"), key=lambda r: _scope_prio(r, "process")):
        if not _proc_rule_applies(rule, 1):
            continue
        if _craft_matches(rule, _probe, scope="process"):
            procs = _craft_procs(rule)
            if procs:
                return procs[0]
    for rule in _craft_rows("type"):
        if _target_goods_type(rule.get("goods_type")) != 1:
            continue
        cond = (rule.get("match_by_scope") or {}).get("type") or rule.get("match") or {}
        if not any(_is_wildcard_keyword(k) for k in (cond.get("keywords") or [])):
            continue
        procs = _craft_procs(rule)
        if procs:
            return procs[0]
    # ★ 2026-11-25（用户口径「工序只能从规则出来」）：规则没配产品默认工序 → 留空。
    return ""


def _craft_procs_from_action(action):
    """类型规则命中的工序：先是 action 直给的，再回退 action.rule.process。

    ★ 2026-11-25b（实报「材料/部件行没工序、全被套成包装」）：match_type_rule 返回的
    action 只带 rule 引用，不带 standard_processes，这里取不到就继续往下走，
    结果被通配兜底规则命中成了「包装」。
    """
    if not isinstance(action, dict):
        return []
    for key in ("standard_processes", "value"):
        value = action.get(key)
        if isinstance(value, (list, tuple)):
            return [str(x).strip() for x in value if str(x).strip()]
    _rule = action.get("rule") if isinstance(action.get("rule"), dict) else {}
    _proc = _rule.get("process") if isinstance(_rule.get("process"), dict) else {}
    for key in ("standard_processes", "value"):
        value = _proc.get(key)
        if isinstance(value, (list, tuple)):
            return [str(x).strip() for x in value if str(x).strip()]
    return []


def _craft_items_from_action(action):
    """类型规则命中后的 [{name,times}]：次数优先取 action.process_times，再回退规则本身。"""
    if not isinstance(action, dict):
        return []
    names = _craft_procs_from_action(action)
    _rule = action.get("rule") if isinstance(action.get("rule"), dict) else {}
    _times = action.get("process_times")
    if not isinstance(_times, dict):
        _times = _craft_proc_times(_rule) if _rule else {}
    out = []
    _routes = (_craft_routes(_rule) if _rule else []) or _routes_for_processes(names, [])
    for name in names:
        try:
            times = int(_times.get(name, 1))
        except (TypeError, ValueError):
            times = 1
        _it = {"name": name, "times": times if 1 < times <= 99 else 1}
        if _routes:
            _it["route_categories"] = list(_routes)
        out.append(_it)
    return out


def _mat_rule_has_code(rule):
    """这条材料规则的首行基材是否写死了 ERP 料号。"""
    rows = _clean_mat_rows(rule.get("rows"))
    return bool(rows and rows[0].get("erp_code"))


def match_material_rules(part, is_leaf=True):
    """材料生成：只读 material_rules（一条规则 = 一条派生配方）。"""
    rows = _craft_rows("material")

    # ★ 2026-12-04（bom.xlsx 立管实测）：写死料号的细则规则先跑。
    #   旧顺序里管件被 is_tube_or_profile 短路到 tube 的 `{material}` 模板 —— 图纸明细栏
    #   没写材质时（立管只有规格 Ø45x1.0）派生出来的材料名是空的，最后回落到部件名，
    #   于是「立管」下面又挂一条叫「立管」的材料（BTT1174-01-M3）。细则规则命中就用它的
    #   真料号（RP圓管 45*1.0*6450MM / 10RP060450106450），tube 只作兜底。
    for rule in rows:
        if not _mat_rule_has_code(rule):
            continue
        if not _craft_matches(rule, part, is_leaf=is_leaf, scope="material"):
            continue
        if rule.get("needs_leaf_only") and not is_leaf:
            continue
        return _material_result(rule)

    # 规格预判管材优先（即使名称没写关键词）
    if is_tube_or_profile(part):
        rule = next((r for r in rows if str(r.get("id") or "") == "tube"), None)
        if rule:
            return _material_result(rule)

    for rule in rows:
        if not _craft_matches(rule, part, is_leaf=is_leaf, scope="material"):
            continue
        if rule.get("needs_leaf_only") and not is_leaf:
            continue
        return _material_result(rule)

    return {
        "should_generate": False,
        "material_type": "",
        "name_tpl": "",
        "rows": [],
        "rule_id": "",
    }


def _material_rows(rule):
    """附加材料行（第 2 行起）：[{name, spec, unit}]；首行基材行不在这里。

    一条规则 = 一条配方 = 1 行基材 + N 条附加料：
      · rows[0] 名称留空 / `{material}` → 取图纸声明材质（默认，零回归）
      · rows[0] 写死文字 → 固定材料名（如「外购件」）
      · rows[1..] → 面料 / 海绵 / 木架…，名称可写 {material}{name}，规格可写
        {thickness}{width}{length}
    """
    return _clean_mat_rows(rule.get("rows"))[1:]


def _material_result(rule):
    rows = _clean_mat_rows(rule.get("rows"))
    base = rows[0] if rows else {}
    name = str(base.get("name") or "").strip()
    return {
        "should_generate": bool(rule.get("generate", True)),
        # 材料行的分类标签（ERP 材料类目名），不影响材料名与单价
        "material_type": str(rule.get("material_type") or ""),
        # 基材行名模板：空 = 用图纸声明材质（默认）
        "name_tpl": "" if name in ("", _MAT_BASE_TPL) else name,
        # ★ 基材行的落点三列（部件标识 / ERP编号 / 用量计算），派生端按行覆盖
        "base_row": base,
        "rows": rows[1:],
        # 这条规则自带制程（外购件是空的）——工序判定用它区分「外购免加工」和
        # 「不派生料但要走制程」（封边带、自制B类拉手）
        "has_process": bool((rule.get("process") or {}).get("routes")),
        "rule_id": rule.get("id") or "",
    }


def is_sheet_metal(part):
    """判断部件是不是板件（需要去毛刺）。"""
    name = str(part.get("name") or "").lower()
    material = str(part.get("material") or "").lower()
    spec = str(part.get("spec") or "").lower()
    # 板件特征：规格带 ×t，或材质是钢板/铝板，或名称带板
    if "×t" in spec or "板" in name or "钢板" in material or "铝板" in material:
        return True
    return False


def is_tube_or_profile(part):
    """判断部件是不是钢管/型材类（没有去毛刺工序）。

    判断依据：
    1. 名称/材质带管/型材关键词
    2. 规格形状：末尾数字带 L（如 5000L）→ 型材/管材（长度单位）
    3. 规格是 宽×高×壁厚×长 的格式（4 段数字，壁厚很薄，长度很长）→ 方管/矩形管
    """
    import re
    name = str(part.get("name") or "").lower()
    material = str(part.get("material") or "").lower()
    spec = str(part.get("spec") or "").lower().replace(" ", "")  # 去空格
    text = f"{name} {material} {spec}"
    # 关键词匹配
    tube_keywords = ["管", "圆管", "方管", "扁管", "型材", "角钢", "槽钢", "工字钢"]
    if any(k in text for k in tube_keywords):
        return True
    # 规格形状判断：末尾数字带 L（如 5000L）→ 型材/管材（长度单位 L=米）
    # 支持 × 和 x 两种乘号
    if re.search(r"[×x]\d+L$", spec):
        return True
    # 规格是 4 段数字（宽×高×壁厚×长）→ 方管/矩形管
    # 特征：前两段是截面尺寸（几十到几百），第三段是壁厚（很薄，<10mm），第四段是长度（很长，>1000mm）
    # 支持 × 和 x 两种分隔符，忽略 t（厚度标记）
    spec_clean = spec.replace("t", "")  # 去掉厚度标记
    parts = re.split(r"[×x*]", spec_clean)
    if len(parts) >= 4:
        try:
            nums = [float(p.strip().rstrip("Ll")) for p in parts]
            # 前两段尺寸接近（宽和高），第三段很小（壁厚），第四段很大（长度）
            if (nums[0] < 500 and nums[1] < 500
                and nums[2] < 10  # 壁厚通常 < 10mm
                and nums[3] > 1000):  # 长度通常 > 1米
                return True
        except (ValueError, IndexError):
            pass
    return False


def _form_float(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return float(default)


def _form_int(v, default=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return int(default)


def _form_words(v):
    if isinstance(v, (list, tuple)):
        return [str(x).strip() for x in v if str(x).strip()]
    import re
    return [x.strip() for x in re.split(r"[,，;；、\s]+", str(v or "")) if x.strip()]


def _form_sheets(txt):
    """把「宽×高 名称」多行文本归一成 [{w,h,name}]。"""
    import re
    out = []
    for line in str(txt or "").splitlines():
        m = re.match(r"^(\d+(?:\.\d+)?)\s*[xX*×]\s*(\d+(?:\.\d+)?)\s*(.*)$", line.strip())
        if m:
            out.append({"w": float(m.group(1)), "h": float(m.group(2)),
                        "name": (m.group(3) or "").strip()})
    return out


def compose_process_rule_jobs(base, form):
    """把工艺规则页的**原始表单值**编成可落库的规则项。

    前端只收集控件原始值（字符串/布尔）；数字转换、百分比转小数、
    词表切分、毛板规格文本解析、三张判定词表互斥校验都在后端做。
    返回 (jobs, errors, rules)：jobs 是 [(rule_key, value)]，rules 是归一后的整份规则。
    """
    base = copy.deepcopy(base if isinstance(base, dict) else {})
    form = form if isinstance(form, dict) else {}
    errors = []

    h = copy.deepcopy(base.get("hole_rules") or {})
    h.setdefault("system_hole", {})
    h.setdefault("hinge_cup", {})
    h["system_hole"]["pitch"] = _form_float(form.get("hole_pitch"), 32)
    h["system_hole"]["margin"] = _form_float(form.get("hole_margin"), 0)
    h["system_hole"]["rows"] = _form_int(form.get("hole_rows"), 2)
    h["hinge_cup"]["per_hinge"] = _form_int(form.get("cup_per_hinge"), 1)

    pl = copy.deepcopy(base.get("purchase_loss") or {})
    pl["enabled"] = bool(form.get("loss_enabled"))
    pl["general"] = _form_float(form.get("loss_general_pct"), 0) / 100.0
    pl["precious"] = _form_float(form.get("loss_precious_pct"), 0) / 100.0
    pl["precious_words"] = _form_words(form.get("precious_words"))

    es = copy.deepcopy(base.get("edge_sides") or {})
    _edges = form.get("edge_default")
    if not isinstance(_edges, (list, tuple)):
        _edges = [False, True, True, True]
    es["default"] = [1 if bool(x) else 0 for x in _edges][:4]
    while len(es["default"]) < 4:
        es["default"].append(0)
    es["none_words"] = _form_words(form.get("ed_none_words"))
    es["four_words"] = _form_words(form.get("ed_four_words"))
    es["three_words"] = _form_words(form.get("ed_three_words"))

    ne = copy.deepcopy(base.get("nesting") or {})
    ne["kerf"] = _form_float(form.get("kerf"), 0)
    ne["sheets"] = _form_sheets(form.get("sheets_text"))
    ne["grain_locked_words"] = _form_words(form.get("grain_words"))

    ebr = copy.deepcopy(base.get("edge_band") or {})
    ebr["loss_rate"] = _form_float(form.get("edge_loss_pct"), 0) / 100.0
    ebr["irregular_extra_loss"] = _form_float(form.get("edge_extra_pct"), 0) / 100.0
    ebr["glue_g_per_m"] = _form_float(form.get("glue_g_per_m"), 0)

    _tw = _form_words(form.get("type_words"))
    _mw = _form_words(form.get("material_words"))
    _sw = _form_words(form.get("surface_words"))
    _dup = sorted({w for w in _tw if w in _mw or w in _sw} |
                  {w for w in _mw if w in _sw})
    if _dup:
        errors.append("这些词同时进了两张表：" + " / ".join(_dup[:8])
                      + " —— 一个词只能属于一类（构件 / 材料 / 工艺）")

    _hinge_rows = []
    for row in (form.get("hinge_rows") or []):
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        _hinge_rows.append([_form_float(row[0], 0), _form_int(row[1], 2)])

    jobs = [
        ("hole_rules", h), ("hinge_rules", _hinge_rows),
        ("edge_sides", es), ("panel_words", _form_words(form.get("panel_words"))),
        ("nesting", ne), ("edge_band", ebr), ("purchase_loss", pl),
        ("type_words", _tw), ("material_words", _mw), ("surface_words", _sw),
    ]
    rules = dict(base)
    for k, v in jobs:
        rules[k] = copy.deepcopy(v)
    return jobs, errors, rules


if __name__ == "__main__":
    # 自测
    rules = load_rules()
    print(f"加载规则：{sum(len(v) for k, v in rules.items() if isinstance(v, list))} 条")
    # 测试匹配
    test_parts = [
        {"name": "柱间支撑", "material": "Q235", "spec": "100×80×3×5000L"},
        {"name": "侧板", "material": "刨花板", "spec": "600×18×2500"},
        {"name": "沙发座垫", "material": "海绵+皮革", "spec": "600×400×100"},
    ]
    for p in test_parts:
        procs = match_process_rules(p)
        print(f"  {p['name']}: {[x['name'] for x in procs]}")
        print(f"    板件？{is_sheet_metal(p)}  钢管/型材？{is_tube_or_profile(p)}")
