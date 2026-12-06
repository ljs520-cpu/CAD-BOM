# -*- coding: utf-8 -*-
"""业务规则库：把「工艺/报价规则」从代码常量变成**可落库、可前端调整**的配置。

为什么要这张表：
  旧实现里孔位、铰链数量、见光边、板材毛板、备损率、词表全是代码里的字面量。
  改一条规则要改代码发版；不同车间口径不同（有的封四边、有的封三边），
  只能靠"改哪算哪"——曾经同一张图两处封边长度差 2~3 倍（见审计报告 B1）。

设计：
  · 一张表 `biz_rule_config(rule_key, value_json, note, updated_at)`，按规则键存 JSON；
  · **深合并**：库里只覆盖它关心的字段，其余回落 `DEFAULT_RULES`。
    这样加新字段不会因为库里旧 JSON 缺失而变成 None；
  · **世代号 `rules_gen()`**：每次保存 +1，派生缓存（`backend/derive_cache.py`）
    把它并进 epoch —— 规则一改，旧派生结果自动失效，不会拿旧孔径/旧封边算新账；
  · 库不可用 → 全部回落默认值，**不阻塞**解析与计价（本机常年连不上库）。

规则键（前端「工艺规则」页一一对应）：
  hole_rules      孔位参数（系统孔 / 铰链杯孔 / 层板销孔 / 背板槽）
  hinge_rules     铰链数量规则 [[门高上限mm, 每扇个数], …]
  edge_sides      见光边判定词表 + 兜底边集合
  panel_words     板件识别词表（命中才算板材/封边）
  nesting         套裁参数（锯路 / 毛板规格 / 锁纹理词）
  purchase_loss   外购五金备损率
"""

import copy
import json
import logging

from sqlalchemy import text as _sqltext

from common.db_common import engine
from common.generic_decorator import db_session

# ★ 2026-10-30：板件识别词默认值 = spec_geom.PANEL_WORDS（唯一事实源）。
#   此前规则库默认 16 词 / spec_geom 内置 39 词（并集），调用方只用规则库词表时
#   「抽面/柜体/线条…」不再判板件 → 材料层与用量层口径又分叉。
#   spec_geom 是纯函数模块（无引擎依赖），直引无循环依赖。
from common.spec_geom import PANEL_WORDS as _PANEL_WORDS_DEFAULT

_log = logging.getLogger("cad_bom.rule_store")

# ★ 2026-10-30（用户报「PU皮/PUV皮 是材料却判成构件」→ 复核报告 P7）：
#   构件类型词 / 材料品种词 / 表面工艺词 原来**代码内置、界面只读**，
#   现场第一个发现判错的人（用户）只能等发版。词表默认值取自零依赖模块
#   common/part_type_words.py（与 biz_part_type 同源，无循环依赖），
#   界面「基础数据 → 工艺规则 → 词表」可直接增删；**清空 = 恢复内置**。
from common.part_type_words import (                      # noqa: E402
    TYPE_WORDS as _TYPE_WORDS_DEFAULT,
    MATERIAL_WORDS as _MATERIAL_WORDS_DEFAULT,
    SURFACE_WORDS as _SURFACE_WORDS_DEFAULT,
    FORM_WORDS as _FORM_WORDS_DEFAULT,
    PANEL_PART_WORDS as _PANEL_PART_WORDS_DEFAULT,
    DOOR_PART_WORDS as _DOOR_PART_WORDS_DEFAULT,
)

# ★ 2026-12-03：派生材料门禁的默认词 = biz_material_gate 的内置默认（唯一真源）。
#   该模块只依赖 threading，不反向顶层导入本模块（读库在函数内惰性 import），无循环风险。
from business_logic.biz_material_gate import (            # noqa: E402
    DEFAULT_PURCHASED_WORDS as _GATE_PURCHASED_DEFAULT,
    DEFAULT_SELFMADE_WORDS as _GATE_SELFMADE_DEFAULT,
)

# ★ 2026-11-12：面芯材标注规则默认值 = biz_panel_face.DEFAULT_PANEL_FACE_RULES
#   （唯一真源）。该模块只依赖 re、不反向顶层导入本模块，顶层引用无循环风险。
from business_logic.biz_panel_face import (               # noqa: E402
    DEFAULT_PANEL_FACE_RULES as _PANEL_FACE_DEFAULT,
)

_TABLE = "biz_rule_config"

_DDL = (
    "CREATE TABLE biz_rule_config ("
    " rule_key NVARCHAR(100) NOT NULL PRIMARY KEY,"
    " value_json NVARCHAR(MAX) NOT NULL,"
    " note NVARCHAR(500) NULL,"
    " updated_at DATETIME NULL)"
)


# ============ 默认规则（代码即文档；前端可改，库里覆盖） ============
DEFAULT_RULES = {
    # ---- 孔位：决定「钻孔」工序工时与钻头/杯刀耗材 ----
    # 依据家具行业通行工艺：系统孔 Ø5×12 深、32mm 排距、距边 37mm；
    # 铰链杯孔 Ø35×12 深（每只铰链 1 个杯孔 + 2 个底座孔，底座孔不占工时单独计）。
    "hole_rules": {
        "enabled": True,
        "system_hole": {"dia": 5, "depth": 12, "pitch": 32, "margin": 37,
                        "rows": 2,
                        "words": ["侧板", "立板", "竖板", "中隔", "柜身", "旁板"]},
        "hinge_cup": {"dia": 35, "depth": 12, "per_hinge": 1,
                      "words": ["门板", "柜门", "门扇", "门芯", "门页"]},
        "shelf_pin": {"dia": 5, "depth": 10, "per_side": 2,
                      "words": ["层板", "搁板", "活层"]},
        "back_groove": {"width": 9, "depth": 8,
                        "words": ["背板"]},
        # 排钻节拍：每孔 1.8 秒（含定位/换向），前端可调
        "seconds_per_hole": 1.8,
        # 工序 times 用「次数」，可设为每 N 孔算 1 次；默认按孔数计次
        "holes_per_time": 1,
    },

    # ---- 铰链：按每扇门高度落规则 ----
    "hinge_rules": [[1200, 2], [1800, 3], [2200, 4], [999999, 5]],

    # ---- 见光边：件类型 → 哪几条边要封 ----
    "edge_sides": {
        "none_words": ["背板", "踢脚", "垫条", "木条", "拉条", "龙骨", "衬条"],
        "four_words": ["门板", "门扇", "柜门", "抽面", "抽屉面板", "面板",
                       "封板", "盖板", "门芯", "门页"],
        "three_words": ["层板", "搁板", "活层", "隔板", "侧板", "立板", "竖板",
                        "横板", "顶板", "底板", "台面", "抽侧", "抽底", "抽后",
                        "中隔", "竖套", "横套"],
        "default": [1, 1, 0, 0],
    },

    # ---- 板件识别词 ----
    # ★ 2026-10-30 收敛：默认值与 common.spec_geom.PANEL_WORDS **单向同源**
    #   （规则库默认 = spec_geom 并集），避免「规则库 16 词 / 内置 39 词」
    #   两套口径 —— 曾实测同一部件材料层判板件、用量层不判（或反之）。
    "panel_words": list(_PANEL_WORDS_DEFAULT),

    # ---- 构件类型词 / 材料品种词 / 表面工艺词（BOM「类型 vs 材质」判定）----
    # ★ 三张表**互斥**：同一个词同时进两张表 = 判定看遍历顺序，报价会随机漂。
    #   界面上加词时先想清楚这词回答的是「这是什么件」（类型）还是「用什么做的、
    #   按 米/张/kg 买」（材料）还是「表面怎么处理」（工艺）。
    #   ⚠ 有采购价的词绝不能进类型表 —— 等于把一行真成本抹掉。
    "type_words": sorted(_TYPE_WORDS_DEFAULT),
    "material_words": sorted(_MATERIAL_WORDS_DEFAULT),
    "surface_words": sorted(_SURFACE_WORDS_DEFAULT),

    # ---- ★ 2026-12-03：「能不能派生材料」的两条门禁词 ----
    #   原先是 business_logic/biz_material_gate.py 里的硬编码正则 / 字面量（前端只读，
    #   现场发现判错只能等发版）。搬到规则库后前端「解析规则 → 派生材料规则」可直接改，
    #   判定仍只走 biz_material_gate（**这里只是数据，别在别处再写一份判定**）。
    #     purchased_words：make_type 子串命中即「买回来的」→ 不再往下拆料；
    #     selfmade_words ：make_type 精确等于其中之一才算自制。
    #   清空 = 恢复 biz_material_gate 的内置默认。
    "material_gate": {
        "purchased_words": list(_GATE_PURCHASED_DEFAULT),
        "selfmade_words": list(_GATE_SELFMADE_DEFAULT),
    },

    # ---- ★ 2026-12-03：拆串 / 计价键用的三张构件词（原只读，现可改）----
    #   biz_part_type 用它们算「哪些类型词允许从串里摘出来」「哪些类型词算外购成品不按材质计价」。
    #   默认值 = common/part_type_words.py（唯一真源），清空 = 恢复内置。
    "form_words": sorted(_FORM_WORDS_DEFAULT),
    "panel_part_words": sorted(_PANEL_PART_WORDS_DEFAULT),
    "door_part_words": sorted(_DOOR_PART_WORDS_DEFAULT),

    # ---- 板材套裁 ----
    "nesting": {
        "kerf": 3.6,
        "sheets": [{"w": 2440, "h": 1220, "name": "4x8尺"},
                   {"w": 2745, "h": 1220, "name": "9尺"}],
        "grain_locked_words": ["门板", "柜门", "门扇", "门芯", "面板", "台面", "见光"],
        "max_pieces": 3000,
        # 2026-11-19：板材「㎡→张」的计价利用率（含排版空隙/边角）。
        # BOM 材料费按 净面积÷(单张面积×该利用率) 折张，替代默认 100% 无空隙的假设。
        "utilization": 0.82,
    },

    # ---- 封边条用量（几何量算后的采购口径）----
    # 净封边长由部件真实几何（矩形边长 / 异形轮廓周长）算出；这里只决定
    # 「采购长度 = 净长 ÷ (1−损耗率)」与热熔胶用量。
    "edge_band": {
        "loss_rate": 0.04,             # 封边损耗率（采购长度 = 净长/(1−损耗)）
        "irregular_extra_loss": 0.10,  # 异形件（弧形/斜边）附加损耗率
        "glue_g_per_m": 12,           # 热熔胶用量 g/m
    },

    # ---- 外购五金备损率 ----
    # 采购量 = 净需求 ×(1+备损率)，按件向上取整（零头缺件是现场最常见的停线原因）
    # ★ 默认**关闭**：备损一开就改 BOM 上的数量（2 只铰链变 3 只），
    #   而 BOM 数量在用户口径里是"图纸要求量"，不能悄悄松。由用户在「工艺规则」页
    #   明确开启后再作用，开启时每行 remark 会写明"含备损x%（需求a→采购b）"。
    "purchase_loss": {
        "enabled": False,
        "general": 0.02,
        "precious": 0.01,
        "precious_words": ["进口", "百隆", "blum", "海蒂诗", "hettich",
                           "格拉斯", "grass", "阻尼", "缓冲", "液压"],
        "ceil_units": ["个", "只", "件", "套", "对", "pcs", "付", "副"],
        "skip_words": ["板材", "封边条", "油漆", "胶水", "五金件通用"],
    },

    # ---- 面芯材标注（SS面 / PS面）识别口径 ----
    # ★ 2026-11-12（用户口径）：这类图册「部件名=PT/PF 编号、绿字=左右高、
    #   蓝字=角度-厚度」，三套约定都不成文且换图册就会变，必须前端可改。
    #   默认值 = business_logic.biz_panel_face.DEFAULT_PANEL_FACE_RULES（唯一真源），
    #   解析入口同源读取，避免「规则库一套、解析器另一套」。
    "panel_face_rules": _PANEL_FACE_DEFAULT,

    # ---- ★ 2026-11-17：用户在「解析规则」页自己新增/维护的规则（管理台账 + 可并入提示词）----
    #   为什么放这里：这页原本是**只读**的审计目录（85 条由 scripts/gen_rule_catalog.py
    #   从审计报告生成，改一条要重新生成 JSON），用户提出「有些规则我要自己定义和添加」。
    #   自定义规则不走那份静态 JSON，而是落本表（rule_key=rule_catalog_custom），
    #   前端 CRUD 即时生效；每条由用户勾选 to_prompt 决定是否并入 VLM 解析提示词
    #   —— 不勾就只是台账（**绝不假装生效**）。
    "rule_catalog_custom": [],
}

# 规则键 → 中文名/说明（前端直接渲染，不用在前端硬编码文案）
RULE_META = {
    "hole_rules": ("孔位与钻孔工时", "系统孔/铰链杯孔/层板销孔/背板槽参数，决定钻孔工序 times"),
    "hinge_rules": ("铰链数量规则", "按每扇门高度给铰链个数，影响五金采购量"),
    "edge_sides": ("见光边判定", "按件类型决定封哪几条边，决定封边条用量(m)"),
    "panel_words": ("板件识别词", "命中这些词的部件才算板材/封边（不命中按五金处理）"),
    "type_words": ("构件类型词", "材质列写这些词 = 「这是什么件」（方管/门板/铰链），不当材料计价"),
    "material_words": ("材料品种词", "材质列写这些词 = 「用什么做的」（PU皮/冷板/MDF25），按米/张/kg 计价"),
    "surface_words": ("表面工艺词", "喷塑/烤漆/电镀…既不是材质也不是构件，钱在工序链（表面处理）算"),
    "nesting": ("板材套裁参数", "锯路/毛板规格/锁纹理词，决定板材张数"),
    "edge_band": ("封边条用量参数", "损耗率/异形附加损耗/热熔胶，决定封边条采购长度与热熔胶"),
    "purchase_loss": ("五金备损率", "采购量=净需求×(1+备损)，按件向上取整"),
    "panel_face_rules": ("面芯材标注规则", "SS/PS 面芯材图的识别口径：编号=部件名(PT/PF)、"
                                         "绿字=左/右高、蓝字=角度-厚度。前端改这里，"
                                         "解析与提示词同步生效。输出须「一条一个部件」"
                                         "（配对由模型完成，散装数字会被判为需复核）"),
}


_GEN = 0
_CACHE = {}


# ============ 基建 ============
def _deep_merge(base, over):
    """深合并：over 覆盖 base 的同名字段，缺失字段保留 base（保证新增字段有默认值）。"""
    if not isinstance(base, dict) or not isinstance(over, dict):
        return copy.deepcopy(over if over is not None else base)
    out = copy.deepcopy(base)
    for k, v in over.items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def ensure_table():
    """幂等建表；失败静默（规则回落代码默认值，不影响解析）。"""
    try:
        from sqlalchemy import inspect as _sa_inspect
        insp = _sa_inspect(engine())
        if _TABLE in set(insp.get_table_names()):
            return True

        @db_session(begin=True)
        def _run(conn=None):
            conn.execute(_sqltext(_DDL))

        _run()
        return True
    except Exception:                                    # noqa: BLE001
        _log.warning("规则表建表检查失败，规则将回落代码默认值", exc_info=True)
        return False


def rules_gen():
    """规则世代号：保存一次 +1。派生缓存把它并进 epoch，实现「改规则即失效」。"""
    return _GEN


def _bump():
    global _GEN
    _GEN += 1
    _CACHE.clear()


def reset_cache():
    """清进程内缓存（测试/多进程一致性用）。"""
    _CACHE.clear()


def _read_db_raw():
    """读全表 → {rule_key: (obj, note, updated_at)}；失败返回空。"""
    out = {}
    try:
        @db_session(begin=False)
        def _run(conn=None):
            return conn.execute(_sqltext(
                "SELECT rule_key, value_json, note, updated_at FROM %s" % _TABLE)).all()

        for row in (_run() or []):
            try:
                out[str(row[0])] = (json.loads(row[1] or "{}"), row[2], row[3])
            except Exception:                            # noqa: BLE001
                _log.warning("规则 JSON 解析失败，按空覆盖处理 rule_key=%r", row[0],
                             exc_info=True)
                out[str(row[0])] = ({}, row[2], row[3])
    except Exception:                                    # noqa: BLE001
        _log.warning("规则表读取失败，本次回落代码默认值", exc_info=True)
        return {}
    return out


def get(rule_key, default=None):
    """取一条规则（DB 覆盖默认值，深合并）。库不可用 → 默认值。"""
    key = str(rule_key)
    if key in _CACHE:
        return copy.deepcopy(_CACHE[key])
    base = DEFAULT_RULES.get(key, {})
    if default is not None:
        base = _deep_merge(base, default) if isinstance(default, dict) else default
    over = _read_db_raw().get(key, ({}, "", None))[0]
    val = _deep_merge(base, over) if over else copy.deepcopy(base)
    _CACHE[key] = val
    return copy.deepcopy(val)


def save(rule_key, value, note=""):
    """写一条规则（整体覆盖该键）。返回 (ok, error)。"""
    import datetime as _dt
    key = str(rule_key or "").strip()
    if not key:
        return False, "规则键为空"
    if key not in DEFAULT_RULES:
        return False, "未知规则键：%s（可用：%s）" % (key, " / ".join(DEFAULT_RULES))
    try:
        payload = json.dumps(value, ensure_ascii=False)
    except Exception as e:                               # noqa: BLE001
        return False, "值不是合法 JSON：%s" % e
    now = _dt.datetime.now()
    try:
        ensure_table()

        @db_session(begin=True)
        def _run(conn=None):
            exists = conn.execute(_sqltext(
                "SELECT COUNT(1) FROM %s WHERE rule_key=:k" % _TABLE), {"k": key}).scalar()
            if exists:
                conn.execute(_sqltext(
                    "UPDATE %s SET value_json=:v, note=:n, updated_at=:t "
                    "WHERE rule_key=:k" % _TABLE),
                    {"v": payload, "n": note, "t": now, "k": key})
            else:
                conn.execute(_sqltext(
                    "INSERT INTO %s (rule_key, value_json, note, updated_at) "
                    "VALUES (:k, :v, :n, :t)" % _TABLE),
                    {"k": key, "v": payload, "n": note, "t": now})

        _run()
    except Exception as e:                               # noqa: BLE001
        _log.warning("规则保存失败 rule_key=%r", key, exc_info=True)
        return False, "%s: %s" % (type(e).__name__, e)
    _bump()
    return True, ""


def clear_rule(rule_key):
    """删除某规则的库内覆盖 → 回落代码默认值。返回 (ok, error)。"""
    key = str(rule_key or "").strip()
    if key not in DEFAULT_RULES:
        return False, "未知规则键：%s" % key
    try:
        @db_session(begin=True)
        def _run(conn=None):
            conn.execute(_sqltext("DELETE FROM %s WHERE rule_key=:k" % _TABLE), {"k": key})

        _run()
    except Exception as e:                               # noqa: BLE001
        _log.warning("规则清除失败 rule_key=%r", key, exc_info=True)
        return False, "%s: %s" % (type(e).__name__, e)
    _bump()
    return True, ""


def dump_all():
    """全部规则的合并结果 + 来源（db 覆盖 / 代码默认）+ 更新时间。前端「工艺规则」页用。"""
    dbmap = _read_db_raw()
    out = {}
    meta = {}
    for key, (title, desc) in RULE_META.items():
        out[key] = get(key)
        raw = dbmap.get(key)
        meta[key] = {
            "title": title,
            "desc": desc,
            "source": "db" if raw else "code",
            "updated_at": (str(raw[2]) if raw and raw[2] else ""),
            "note": (raw[1] or "") if raw else "",
        }
    return {"rules": out, "meta": meta, "gen": _GEN}


def glossary():
    """词表汇总（前端「词表」页只读展示 + 部分可改）。

    返回结构：{表名: {"title":…, "kind": "editable|readonly", "rule_key":…, "words":[…]}}
    代码里散落的词表（外购词典、构件类型词）统一在这里收口，
    用户能看到"系统到底认识哪些词"，而不是靠猜为什么某个件没被识别。
    """
    out = {}

    # 可编辑（落 biz_rule_config）
    edge = get("edge_sides")
    out["edge_sides"] = {
        "title": "见光边判定词", "kind": "editable", "rule_key": "edge_sides",
        "desc": "按件类型决定封哪几条边；未命中走「兜底边集合」",
        "groups": [
            {"name": "不封边", "key": "none_words", "words": list(edge.get("none_words") or [])},
            {"name": "四边封", "key": "four_words", "words": list(edge.get("four_words") or [])},
            {"name": "三边封", "key": "three_words", "words": list(edge.get("three_words") or [])},
        ],
        "default": list(edge.get("default") or [1, 1, 0, 0]),
    }
    out["panel_words"] = {
        "title": "板件识别词", "kind": "editable", "rule_key": "panel_words",
        "desc": "命中才算板材（参与板材/封边/油漆派生）；漏词会让整类部件不派生材料",
        "words": list(get("panel_words") or []),
    }
    out["grain_locked_words"] = {
        "title": "锁纹理词", "kind": "editable", "rule_key": "nesting",
        "desc": "套裁时禁止 90° 旋转（木纹不排横）",
        "words": list((get("nesting") or {}).get("grain_locked_words") or []),
    }
    out["precious_words"] = {
        "title": "贵重五金词", "kind": "editable", "rule_key": "purchase_loss",
        "desc": "命中按贵重备损率（默认 1%），其余按普通备损率（默认 2%）",
        "words": list((get("purchase_loss") or {}).get("precious_words") or []),
    }

    # 只读（代码内置，改动风险高，先给"看得到"）
    try:
        from backend import cad_hardware_rules as HR
        try:
            HR.ensure_dict_loaded()
        except Exception:                                # noqa: BLE001
            _log.warning("外购件词典加载失败，只读词表可能为空", exc_info=True)
        _d = getattr(HR, "_DICT", {}) or {}
        # ★ 2026-11-25（用户实报「规则页面没法在上面进行编辑」）：卡片此前只有
        #   只读 chips，要改必须跳「数据表」页。这里把整表行一起下发，词典页就地
        #   增删改（保存仍走 /api/table/purchased_item_dict，不另开写库通道）。
        _rows = []
        try:
            with engine().connect() as _conn:
                _rows = [dict(r._mapping) for r in _conn.execute(_sqltext(
                    "SELECT canon_name, synonym_csv, part_type, category, usage_unit, "
                    "qty_rule_id, enabled FROM dbo.purchased_item_dict "
                    "ORDER BY canon_name")).fetchall()]
        except Exception:                                # noqa: BLE001
            _log.warning("外购件词典整表读取失败，词典页退回只读展示", exc_info=True)
            _rows = []
        for _r in _rows:
            _r["enabled"] = 1 if str(_r.get("enabled")) in ("1", "True", "true") else 0
        out["purchased_glossary"] = {
            "title": "外购件词典（%d 类）" % len(_d),
            "kind": "table",
            "table": "purchased_item_dict",
            "desc": "外购件识别词典：键=规范名，词=同义词。直接在本卡片改（同义词用竖线分隔），"
                    "停用取消勾选；改完点「保存全部」写库，下次解析即生效。",
            "editable": True,
            "rows": _rows,
            "groups": [{"name": c,
                        "words": list((v or {}).get("synonyms") or []),
                        "category": (v or {}).get("category") or "",
                        "unit": (v or {}).get("unit") or ""}
                       for c, v in sorted(_d.items())],
        }
    except Exception:                                    # noqa: BLE001
        _log.warning("外购件词典模块读取失败，只读词表不可用", exc_info=True)
    try:
        from business_logic import biz_part_type as PT
        # ★ 2026-10-30：三张词表全部改成 editable（原来是 readonly，用户发现判错
        #   只能等发版）。展示的是**当前生效值**（内置 ∪ 库覆盖），不是代码常量，
        #   免得界面说一套、判定用一套。清空 = 恢复内置默认。
        for _k, _key, _title, _desc in (
                ("type_words", "type_words", "构件类型词",
                 "「材质」列里出现这些词时判为构件类型（方管/门板/铰链），不当材料计价"),
                ("material_words", "material_words", "材料品种词",
                 "「材质」列里出现这些词时判为材料（PU皮/冷板/MDF25/银镜），按米/张/kg 查价"),
                ("surface_words", "surface_words", "表面工艺词",
                 "既不是材质也不是构件（喷塑/烤漆/电镀）：材质留空待补，钱走工序链「表面处理」")):
            _ws = sorted(PT.type_words() if _k == "type_words" else
                         PT.material_words() if _k == "material_words" else
                         PT.surface_words())
            out[_key] = {"title": "%s（%d）" % (_title, len(_ws)),
                         "kind": "editable", "rule_key": _k,
                         "desc": _desc, "words": _ws}
    except Exception:                                    # noqa: BLE001
        _log.warning("构件类型词表读取失败，可编辑词表不可用", exc_info=True)

    # ★ 2026-11-17（用户报「规则页显示不完整」）：上面只挂了 3 组词表，
    #   而 common/part_type_words.py 实际有 9 组。漏掉的 6 组直接决定 BOM 分类：
    #     门类词/型材词/板件词 决定这行算不算板件、要不要派生开料封边；
    #     可拼词 + 可拆前缀 决定超长板能不能拆成两行（拆错 = 数量和长度全错）；
    #     声明工艺词 决定「混油/清油/开放漆」算工艺还是算材质。
    #   这些原来一个都没上页面，用户只能靠猜为什么某个件没被识别成板件。
    # ★ 2026-12-03（用户口径「门禁和三张构件词一并收到派生材料入口」）：
    #   原来这四组是"只读"（代码内置），用户发现判错只能等发版。现在改词落本表，
    #   读的是**当前生效值**（内置 ∪ 库覆盖），清空 = 恢复内置默认。
    try:
        from business_logic import biz_material_gate as MG
        for _key, _title, _desc in (
                ("purchased_words", "外购判定词",
                 "make_type 子串命中这些词 = 买回来的件（外购/外协/标准件…），不再往下拆材料；"
                 "结构件（门板/侧板）不会被抢占"),
                ("selfmade_words", "自制判定词",
                 "make_type 精确等于其中之一才算自制；写错/没写不猜（宁可不派生，也不凭空造料）")):
            _ws = list(getattr(MG, _key)())
            out[_key] = {"title": "%s（%d）" % (_title, len(_ws)),
                         "kind": "editable", "rule_key": "material_gate",
                         "desc": _desc, "words": _ws}
    except Exception:                                    # noqa: BLE001
        _log.warning("派生材料门禁词读取失败，可编辑词表不可用", exc_info=True)

    try:
        from business_logic import biz_part_type as PT2
        for _key, _title, _desc in (
                ("door_part_words", "门类构件词",
                 "命中按门套/门扇/套线处理：走门类工序（不是普通板件开料）"),
                ("form_words", "型材/棒料词",
                 "命中当型材计价（按米/按支），不算板件，不派生封边"),
                ("panel_part_words", "板件构件词",
                 "拆串/计价用：命中才允许从「不锈钢方管」这类串里摘出来，"
                 "封边派生看「板件识别词」那张表")):
            _ws = sorted(getattr(PT2, _key)())
            out[_key] = {"title": "%s（%d）" % (_title, len(_ws)),
                         "kind": "editable", "rule_key": _key,
                         "desc": _desc, "words": _ws}
        # 派生量：上面三张表的并集，只读（改上面三张表即可，不单独存一份）
        _sp = sorted(PT2.splittable_type_words())
        out["splittable_type_words"] = {
            "title": "可拆分类型词（%d）" % len(_sp),
            "kind": "readonly", "rule_key": "SPLITTABLE_TYPE_WORDS",
            "desc": "= 门类 + 型材 + 板件 三张词表的并集（改上面三张表即可）；"
                    "这些类型的部件超长时可拆成多行，拆错会让数量与长度都不对",
            "words": _sp,
        }
    except Exception:                                    # noqa: BLE001
        _log.warning("构件词表读取失败，可编辑词表不可用", exc_info=True)

    try:
        from common import part_type_words as PTW

        out["splittable_prefix_groups"] = {
            "title": "可拆前缀分组（%d 组）" % len(getattr(PTW, "SPLITTABLE_PREFIX_GROUPS", [])),
            "kind": "readonly", "rule_key": "SPLITTABLE_PREFIX_GROUPS",
            "desc": "部件名前缀落在这些组里才允许拆分（如「左/右侧板」拆成两行）；不在组里的超长件宁可不拆也不猜",
            "groups": [{"name": str(i + 1), "words": list(g if isinstance(g, (list, tuple, set)) else [g])}
                       for i, g in enumerate(getattr(PTW, "SPLITTABLE_PREFIX_GROUPS", []))],
        }
        out["decl_process_words"] = {
            "title": "声明工艺词（%d）" % len(getattr(PTW, "DECL_PROCESS_WORDS", frozenset())),
            "kind": "readonly", "rule_key": "DECL_PROCESS_WORDS",
            "desc": "「混油/清油/开放漆」这类写在材质栏里的工艺声明：只当工艺，不当材质品种",
            "words": sorted(getattr(PTW, "DECL_PROCESS_WORDS", frozenset())),
        }
    except Exception:                                    # noqa: BLE001
        _log.warning("part_type_words 扩展词表读取失败", exc_info=True)

    # ★ 2026-11-25（用户口径）：这里原来还有一张「材质标注标签→归类桶」只读表。
    #   该表只是 common/material_decl 解析期的内部结构证据，且类型匹配规则上线后
    #   用户已能自己配「关键词→货品类型」，两套口径并存只会误导 —— 整条删除，
    #   material_decl 也不再对外暴露 {标签词: 桶} 映射。

    return out
