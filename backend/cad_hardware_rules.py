# -*- coding: utf-8 -*-
"""★ 2026-10-29 外购件确定性补齐（用户口径：很多外购材料没出来）。

P0 改造版（2026-10-29 晚）：由「11 类五金硬编码」升级为「外购件词典 + 数量规则表」，
并修掉三处让外购件整块蒸发的确定性缺陷（详见 docs / outputs 的检查报告）。

背景（4 份真实图纸的专家审核结论）：
  · WPDZ 整装订单：图上文字明确声明「合页；DTC」「拉手；客户自备」「滑轨；DTC阻尼滑轨」
    「衣通；豪华衣通」（多行 MTEXT，键值分隔符是全角分号/冒号混用）。这些文字 100% 在
    DXF 文字层，可确定性抽取 —— 旧链路把它们整块塞给 VLM 碰运气：GEN-01 读到了
    合页/拉手，GEN-03~06 整组没五金。**文字层能确定性拿到的，绝不过模型。**
  · 柜单 26040277：立面图「按弹」标注 ×3（2 门 + 1 抽屉），BOM 按弹器 qty=1；
    抽屉三件套（面板/侧板/底板）齐全却无滑轨（图纸未写滑轨二字，纯领域知识可推）。
  · 门单 26040271：VLM 校验连续报「未找到五金层：门窗缺结构层 → 八成是漏拆」。
  · K03 拼版图册（2026-10-29 实测）：五金/辅材行读出来了，但 qty 全空 → 下游静默按 1
    计价；「玻    璃」「岩    板」「洞 洞 板」因键名跨字空格而整条识别失败；「气压杆」「插座」
    「三角铁」「床尾挡边」无词条；灯带被 cad_album 显式跳过。

四条规则（只补缺不重复、来源必标注、绝不静默估价）：
  R1 声明补行 —— 图框文字「键；值」外购件声明（合页；DTC / 灯带；暖白）→ BOM 缺则补外购行。
     值含「自备」也要出（detail 标「客户自备」，金额 0）——BOM 完整性要求露脸。
  R2 数量校准 —— 有声明时按标准校准（只调低不合理的，绝不覆盖合理值）。
  R2b 空数量回填 —— 行在但 qty 空（K03 编码表图纸的通病）→ 按数量规则表回填 + 标待核对。
  R3 标准兜底 —— 有抽屉件而全图无滑轨声明、无滑轨行 → 补「滑轨」×抽屉数×2。
  R4 守恒校验（默认关闭，P1 预留）—— 有门必有铰链×2+门吸、有抽屉必有滑轨×2、
     上翻门必有气撑×2、玻璃移门必有滑轮、灯带必有电源。开启后只补标「待核对」的行。

P0-1 文本归一化：CAD 制表按字对齐会把中文标签写成「玻    璃」「洞 洞 板」，子串匹配全失效；
DXF 还夹带代理位乱码（WPDZ 实测 "滑\\udce8\\udcbd\\udca8"）。所有词典匹配统一先过
normalize_text()（NFKC + 折叠空白 + 全半角标点 + 乱码清理）。

P0-2 外购件词典：模块内种子词典 _PURCHASED_SEED（家具/整装行业 60+ 类）。若部署库存在
表 purchased_item_dict（DDL 见 deploy/sql/03_purchased_item_dict.sql），首次调用时懒加载
覆盖种子词条 —— 运营改表即生效，新厂家图纸不必改代码。加载失败静默降级。

P0-3 数量规则表：_std_qty / _std_qty_for_row 由 qty_rule 驱动。板件数量（门/抽/活层/
上翻门/移门）由 count_* 系列从**本产品已读出的部件行**推导，qty 空的行按「一行=一件（套）」
计并标 qty_pending，绝不瞎编。

挂接点（business_logic.biz_cad_recognize）：
  ① 逐帧 VLM：每帧 pf_parts 打完产品标之后（有图框文字 → 声明按框归属）；
  ② 整图 VLM：ai_parts 产出后（不再限制 _attr_useful==0 —— 有明细表也查缺，
     明细表已读到的行由 _existing_by_canon 查重，不会重复补）；
  ③ 多产品/图册/方案总图：cad_multi_product_parts 每个产品 parts 归一化之后
     （K03 图册路径正是这条 —— 旧版没挂，导致五金 qty 全空）。
"""

import os
import re
import unicodedata

# =============================================================================
# P0-1 文本归一化
# =============================================================================
# NFKC 已把全角字母数字折成半角，这里只兜底 NFKC 不处理的排版标点。
_PUNCT_MAP = (
    ("\uff1a", ":"), ("\uff1b", ";"), ("\uff0c", ","), ("\uff08", "("),
    ("\uff09", ")"), ("\uff0f", "/"), ("\uff0d", "-"), ("\u00b7", "."),
    ("\u3001", ","), ("\u3002", "."),
)
_SURROGATE_RE = re.compile(r"[\ud800-\udfff\ufffd]")
_WS_RE = re.compile(r"[\s\u3000]+")


def normalize_text(text):
    """CAD 文字 → 归一化可比串（NFKC + 去空白 + 全半角标点 + 乱码清理）。

    只用于**匹配**，写回 BOM 的 spec/name 仍由调用方决定（保持原文语义）。
    """
    if not text:
        return ""
    s = _SURROGATE_RE.sub("", str(text))
    s = unicodedata.normalize("NFKC", s)
    s = _WS_RE.sub("", s)
    for a, b in _PUNCT_MAP:
        s = s.replace(a, b)
    return s


# =============================================================================
# P0-2 外购件词典（种子；可由 DB 表 purchased_item_dict 覆盖/扩充）
#   结构：canon, part_type, category, unit, synonyms, qty_rule
#   · canon 是 BOM 里的规范名（同一物不同叫法收敛到一个 canon）
#   · part_type 供 part_type 字段；category 供下游「是否板件」判定（五金/辅材）
#   · qty_rule 指向 _std_qty 的推导规则；None = 不做数量推导（按图纸/待核对）
#   ★ 铰链与合页**分开**：柜类「铰链」默认是杯状暗铰链（35杯/105°），
#     「合页」是明装传统合页 —— 规格体系与 ERP 编码都不同，合并会让物料匹配全错。
# =============================================================================
_PURCHASED_SEED = (
    # —— 柜体五金（结构 / 开合）——
    ("铰链", "五金", "五金", "个",
     ("铰链", "杯状铰链", "暗铰链", "烟斗铰", "液压铰链", "快装铰链"), "door_hinge"),
    ("合页", "五金", "五金", "个", ("合页",), "door_hinge"),
    ("滑轨", "五金", "五金", "支",
     ("滑轨", "路轨", "阻尼滑轨", "托底滑轨", "侧装滑轨", "三节轨", "隐藏轨", "抽屉轨"),
     "drawer_slide"),
    ("拉手", "五金", "五金", "个", ("拉手", "把手"), "front_handle"),
    ("按弹器", "五金", "五金", "个", ("按弹器", "按弹", "反弹器", "碰珠按弹"), "front_handle"),
    ("气撑", "五金", "五金", "支",
     ("气撑", "气压杆", "液压杆", "气弹簧", "支撑杆", "上翻支撑"), "gas_strut"),
    ("门吸", "五金", "五金", "个", ("门吸", "碰珠", "磁碰", "门碰"), "door_stop"),
    ("吊码", "五金", "五金", "个", ("吊码", "吊挂件"), "hang_code"),
    ("地脚", "五金", "五金", "个", ("地脚", "调整脚", "脚钉", "脚垫", "可调脚"), None),
    ("三合一连接件", "五金", "五金", "套",
     ("三合一连接件", "三合一", "偏心轮", "连接件"), None),
    ("螺钉", "五金", "五金", "套",
     ("螺钉", "螺丝", "自攻钉", "自攻螺丝", "机丝", "螺丝包"), None),
    ("防尘塞", "五金", "五金", "个", ("防尘塞", "孔塞", "防尘盖", "堵头"), None),
    ("盖帽", "五金", "五金", "个", ("盖帽", "装饰盖", "封盖"), None),
    # —— 做法说明派生的标准小件 ——
    #   图面常只写「用 8mm 主材质圆木棒堵孔」这类**做法**，VLM 抽成部件行后
    #   category="其他"，旧判定（只有 category 以五金/外购开头才算外购）会把它
    #   落成自制 → 不进采购清单、还被拆原材料。补进外购词典后按词表统一判定。
    ("堵孔件", "辅材", "辅材", "个",
     ("堵孔件", "圆木棒堵孔件", "圆木棒", "圆棒", "木栓", "木塞", "堵孔棒"), None),
    ("层板托", "五金", "五金", "个", ("层板托", "层板销", "层板钉", "层板粒"), "shelf_pin"),
    ("衣通", "五金", "五金", "根", ("衣通", "挂衣杆", "豪华衣通", "衣杆"), None),
    ("衣通座", "五金", "五金", "个", ("衣通座", "衣杆座", "法兰座", "衣通托"), "yitong_seat"),
    ("拉直器", "五金", "五金", "个", ("拉直器", "拉直条"), "door_straightener"),
    ("移门滑轮", "五金", "五金", "个",
     ("移门滑轮", "滑轮", "导轮", "吊轮", "趟门轮"), "slider_roller"),
    ("月牙锁", "五金", "五金", "个", ("月牙锁", "移门锁"), None),
    ("插销", "五金", "五金", "个", ("插销", "门插"), None),
    ("门锁", "五金", "五金", "把", ("门锁", "锁具", "执手锁"), None),
    ("抽屉锁", "五金", "五金", "把", ("抽屉锁",), None),
    ("拉篮", "五金", "五金", "个", ("拉篮", "碗篮", "调味篮"), None),
    ("酒架", "五金", "五金", "个", ("酒架", "杯架"), None),
    ("电视挂架", "五金", "五金", "个", ("电视挂架", "电视支架"), None),
    ("磁吸", "五金", "五金", "个", ("磁吸", "磁碰吸"), None),
    ("阻尼器", "五金", "五金", "个", ("阻尼器", "缓冲器"), None),
    ("三角铁", "五金", "五金", "个", ("三角铁", "角码", "角铁", "L型连接件"), None),
    ("床尾挡边", "五金", "五金", "个", ("床尾挡边", "床尾板挡边"), None),
    # —— 电工 / 灯饰（柜内照明是整装报价最常见的漏项）——
    ("灯带", "电工", "五金", "米",
     ("灯带信息", "灯带", "LED灯带", "灯条", "LED"), "light_power"),
    ("电源适配器", "电工", "五金", "个",
     ("电源适配器", "变压器", "驱动电源", "LED驱动", "灯带电源"), "light_power"),
    ("感应开关", "电工", "五金", "个", ("感应开关", "人体感应", "门触开关"), None),
    ("触摸开关", "电工", "五金", "个", ("触摸开关", "触控开关"), None),
    ("电力轨道", "电工", "五金", "米",
     ("电力轨道", "轨道插座", "公牛电力轨道"), None),
    ("插座", "电工", "五金", "个", ("插座", "五孔", "USB插座"), None),
    ("线槽", "电工", "五金", "米", ("线槽", "走线槽"), None),
    # —— 玻璃 / 石材 / 板材类外购材料 ——
    ("玻璃", "玻璃石材", "辅材", "m²",
     ("玻璃", "钢化玻璃", "浅灰玻璃", "长虹玻璃", "灰玻"), None),
    ("镜子", "玻璃石材", "辅材", "m²", ("镜子", "镜片", "银镜", "穿衣镜"), None),
    ("岩板", "玻璃石材", "辅材", "m²", ("岩板", "洞石岩板", "岩板台面"), None),
    ("大理石", "玻璃石材", "辅材", "m²", ("大理石", "天然石", "人造石"), None),
    ("洞洞板", "玻璃石材", "辅材", "m²", ("洞洞板", "穿孔板"), None),
    ("亚克力", "玻璃石材", "辅材", "m²", ("亚克力", "有机玻璃"), None),
    ("铝框", "玻璃石材", "辅材", "米", ("铝框", "铝边框", "铝合金框"), None),
    ("金属门", "玻璃石材", "辅材", "扇", ("金属门", "铝框门", "窄边门"), None),
    ("玻璃移门", "玻璃石材", "辅材", "扇", ("玻璃移门",), "slider_roller"),
    # —— 软体 / 面料（沙发、床类图纸）——
    ("皮革", "软体", "辅材", "m²", ("皮革", "真皮", "仿皮", "PU皮", "超纤皮"), None),
    ("布艺", "软体", "辅材", "m²", ("布艺", "面料", "绒布", "棉麻"), None),
    ("海绵", "软体", "辅材", "m³", ("海绵", "高回弹海绵", "定型棉"), None),
    ("乳胶", "软体", "辅材", "m³", ("乳胶", "天然乳胶"), None),
    ("无纺布", "软体", "辅材", "m²", ("无纺布", "毛毡", "衬布"), None),
    ("拉链", "软体", "辅材", "条", ("拉链", "拉锁"), None),
    ("缝纫线", "软体", "辅材", "卷", ("缝纫线", "线材"), None),
    # —— 胶 / 漆 ——
    ("热熔胶", "胶漆", "辅材", "kg", ("热熔胶", "封边胶"), None),
    ("白乳胶", "胶漆", "辅材", "kg", ("白乳胶", "木工胶", "拼板胶"), None),
    ("木蜡油", "胶漆", "辅材", "L", ("木蜡油", "油漆", "清漆", "水性漆"), None),
    # —— 包装材料（整装出货清单常见）——
    ("珍珠棉", "包材", "辅材", "卷", ("珍珠棉", "EPE"), None),
    ("纸箱", "包材", "辅材", "个", ("纸箱", "外箱", "包装箱"), None),
    ("护角", "包材", "辅材", "个", ("护角", "纸护角", "泡沫护角"), None),
)

_PURCHASED_SEED_BASE = _PURCHASED_SEED

# canon → 元信息（part_type / category / unit / synonyms / qty_rule）
_DICT = {}
# [(归一化后的同义词, canon)]，按词长降序 → 最长匹配优先
# （「玻璃移门」必须先于「玻璃」，「三合一连接件」必须先于「连接件」）
_ALIAS_INDEX = []


def _rebuild_index():
    global _ALIAS_INDEX
    idx = []
    for canon, part_type, category, unit, syns, rule in _PURCHASED_SEED:
        _DICT[canon] = {
            "part_type": part_type, "category": category, "unit": unit,
            "synonyms": tuple(syns), "qty_rule": rule,
        }
        for tk in set(syns) | {canon}:
            tk_n = normalize_text(tk)
            if tk_n:
                idx.append((tk_n, canon))
    # 词长降序；同长时按种子顺序（稳定）
    idx.sort(key=lambda v: -len(v[0]))
    _ALIAS_INDEX = idx


_rebuild_index()

# 兼容旧名（外部若引用 _HW_CANON，仍能拿到 (canon, synonyms) 视图）
_HW_CANON = tuple((c, _DICT[c]["synonyms"]) for (c, *_r) in _PURCHASED_SEED
                  if _r[0] == "五金")

# 值侧品牌词（行内没键时也提示「这是一行五金」）
_VALUE_HINTS = ("DTC", "阻尼", "豪华衣通", "客户自备", "自备", "象维", "公牛")

_SEP_RE = re.compile(r"[：:；;]")
# 「XX编码 / XX型号 / XX品牌 / XX规格」标签 → 剥掉后缀再认词（K03 转置表口径）
_LABEL_SUFFIX_RE = re.compile(r"(编码|型号|品牌|规格|名称)$")

# ---- 板件识别（数量推导的输入）----
# ★ 结构件护栏：这些词出现就是「板件」，绝不能被外购词典抢占
#   （「玻璃门板」是玻璃柜门=板件，不是外购玻璃；「层板托/层板销」是五金，
#     所以护栏只收 门/抽面/板体 类，不收裸「层板」）
_STRUCT_GUARD_RE = re.compile(
    r"门板|门扇|柜门|抽屉面板|抽面|侧板|底板|顶板|后板|背板|隔板|挡板|台面板")
_DOOR_RE = re.compile(r"门板|门扇|柜门")
# 排除抽屉与「整扇移门/金属门」（玻璃门板 = 玻璃柜门，必须计入）
_DOOR_EXCLUDE_RE = re.compile(r"抽屉|移门|趟门|推拉门|金属门|铝框门")
_DRAWER_FRONT_RE = re.compile(r"抽屉面板|抽面|抽屉拉面|抽屉门板")
_DRAWER_PART_EXCLUDE_RE = re.compile(r"(面板|侧板|底板|后板|堵板|滑轨|拉手|五金)")
_SHELF_RE = re.compile(r"层板|活动层板")
_UPLIFT_RE = re.compile(r"上翻门|翻门|上翻")
_SLIDING_RE = re.compile(r"移门|推拉门|趟门")
_WALL_CAB_RE = re.compile(r"吊柜|上柜|壁柜")
_SELF_DRAWER_RE = re.compile(r"抽屉[（(]?(拉手|把手)?自备")

# 声明里 key 归一化后的长度上限（防整句误判；归一化已去掉字间空格）
_MAX_KEY_LEN = 12


def _canon_of(text):
    """一段文字 → 规范外购件名；认不出返回 None。最长词优先。

    ★ 结构件护栏：「玻璃门板」「抽屉面板」「门扇」这类是板件，即使含「玻璃/抽屉」
      也不能被外购词典抢占（否则门数/抽数推导全部失效）。
    """
    t = normalize_text(text)
    if not t:
        return None
    if _STRUCT_GUARD_RE.search(t):
        return None
    for tk, canon in _ALIAS_INDEX:
        if tk in t:
            return canon
    return None


def is_purchased_by_name(text):
    """文本能否按外购词典认成外购件（含 DB 表覆盖词）。

    给「图面文字派生行」判自制/外购用：词表驱动，新增标准件只补词典，
    不再按单个件名写死分支。结构件（门板/抽面/侧板…）有护栏，不会被误认。
    """
    return _canon_of(text) is not None


def _part_type_of(canon):
    return (_DICT.get(canon) or {}).get("part_type") or "五金"


def _category_of(canon):
    return (_DICT.get(canon) or {}).get("category") or "五金"


def _unit_of(canon):
    return (_DICT.get(canon) or {}).get("unit") or "个"


_DICT_TABLE_READY = False


def ensure_dict_table():
    """确保 dbo.purchased_item_dict 存在且已种入内置 59 类（幂等）。

    用户口径（2026-11-25）：外购件词典必须能在界面改，而不是只读代码常量。
    表不存在时按 deploy/sql/03_purchased_item_dict.sql 建表；表为空时把
    _PURCHASED_SEED_BASE 全量种进去，之后词典以表为真源（停用/删除即失效）。
    """
    global _DICT_TABLE_READY
    if _DICT_TABLE_READY:
        return True
    try:
        import sqlalchemy as sa
        from common.db_common import engine
        with engine().begin() as c:
            exists = c.execute(sa.text(
                "SELECT OBJECT_ID(N'dbo.purchased_item_dict', N'U')")).scalar()
            if not exists:
                c.execute(sa.text("""
                    CREATE TABLE dbo.purchased_item_dict (
                        canon_name   NVARCHAR(32)  NOT NULL
                            CONSTRAINT PK_purchased_item_dict PRIMARY KEY,
                        synonym_csv  NVARCHAR(256) NOT NULL,
                        part_type    NVARCHAR(16)  NOT NULL
                            CONSTRAINT DF_pid_part_type DEFAULT N'五金',
                        category     NVARCHAR(16)  NOT NULL
                            CONSTRAINT DF_pid_category  DEFAULT N'五金',
                        usage_unit   NVARCHAR(8)   NOT NULL
                            CONSTRAINT DF_pid_unit      DEFAULT N'个',
                        qty_rule_id  NVARCHAR(32)  NULL,
                        enabled      BIT           NOT NULL
                            CONSTRAINT DF_pid_enabled   DEFAULT 1,
                        updated_at   DATETIME2     NOT NULL
                            CONSTRAINT DF_pid_updated   DEFAULT SYSDATETIME()
                    )
                """))
            n = c.execute(sa.text(
                "SELECT COUNT(*) FROM dbo.purchased_item_dict")).scalar() or 0
            if int(n) == 0:
                for canon, ptype, cat, unit, syns, rule in _PURCHASED_SEED_BASE:
                    c.execute(sa.text(
                        "INSERT INTO dbo.purchased_item_dict "
                        "(canon_name, synonym_csv, part_type, category, usage_unit, "
                        " qty_rule_id, enabled) "
                        "VALUES (:canon, :syns, :ptype, :cat, :unit, :rule, 1)"),
                        {"canon": canon, "syns": "|".join(syns), "ptype": ptype,
                         "cat": cat, "unit": unit, "rule": rule})
        _DICT_TABLE_READY = True
        return True
    except Exception:                                       # noqa: BLE001
        return False


def load_dict_from_db(log=None):
    """从 purchased_item_dict 加载词条。

    2026-11-25 起表是**可编辑真源**：表非空时词典只认表中的 enabled=1 行，
    这样界面「停用/删除」才是真的停用；表为空/不可用时才回退内置种子。
    """
    ensure_dict_table()
    rows = None
    try:
        import sqlalchemy as sa
        import common.db_common as D
        _url = D.db_url()
        if "Connection Timeout" not in _url and "Connect Timeout" not in _url:
            _url = _url + "%3BConnection+Timeout%3D5"
        eng = sa.create_engine(_url)
        with eng.connect() as c:
            rows = c.execute(sa.text(
                "SELECT canon_name, synonym_csv, part_type, category, usage_unit, "
                "qty_rule_id FROM dbo.purchased_item_dict WHERE enabled=1"
            )).fetchall()
        global _PURCHASED_SEED
        seed = []
        for r in rows or []:
            canon = str(r[0] or "").strip()
            if not canon:
                continue
            syns = tuple(x.strip() for x in str(r[1] or "").split("|") if x.strip())
            seed.append((canon, str(r[2] or "五金"), str(r[3] or "五金"),
                         str(r[4] or "个"), syns or (canon,),
                         (str(r[5] or "") or None)))
        # 表里有数据 → 以表为准（不再叠加代码种子，删/停用才会真正生效）
        _PURCHASED_SEED = tuple(seed) if seed else _PURCHASED_SEED_BASE
        _DICT.clear()
        _rebuild_index()
        if log is not None:
            log.append("[五金词典] 已从 purchased_item_dict 加载 %d 条（当前 %d 类）"
                       % (len(seed), len(_DICT)))
    except Exception:                                       # noqa: BLE001
        pass
    return len(rows or [])


def reload_dict_from_db(log=None):
    """表改动后重载：先恢复内置种子，再按表覆盖；解析进程内立即生效。"""
    global _PURCHASED_SEED, _DICT_LOADED
    _PURCHASED_SEED = _PURCHASED_SEED_BASE
    _DICT.clear()
    _rebuild_index()
    _DICT_LOADED = False
    try:
        load_dict_from_db(log)
    except Exception:                                       # noqa: BLE001
        pass
    return len(_DICT)


_DICT_LOADED = False


def ensure_dict_loaded():
    """首次使用时从 purchased_item_dict 懒加载一次（失败静默，种子词典兜底）。

    运营在库里加/改词条后，下一个解析进程首次调用即生效，无需改代码、无需重启服务。
    """
    global _DICT_LOADED
    if _DICT_LOADED:
        return
    _DICT_LOADED = True          # 先置位，避免连库异常时反复重试拖慢每个图框
    if os.environ.get("CAD_BOM_NO_DB_DICT"):
        return                   # 单测/离线环境显式关闭（不连库，纯种子词典）
    try:
        load_dict_from_db()
    except Exception:            # noqa: BLE001
        pass


# =============================================================================
# 声明解析（R1）
# =============================================================================
def extract_declared_hardware(texts):
    """图框文字 → {规范名: {"spec","note","raw"}}。

    只认「带分隔符的声明行」（合页；DTC）与「抽屉(拉手自备)」标注 ——
    「按弹」「活层」这类无值标注不算声明（数量校准走 R2）。

    ★ 2026-10-29：先 normalize_text（折叠字间空格 / 全半角 / 乱码），
      并剥掉「编码/型号/品牌/规格」标签后缀 → K03 的「气压杆编码：xxx」
      「玻    璃：浅灰玻璃」都能命中。
    """
    out = {}

    def _put(canon, spec, note, raw):
        cur = out.setdefault(canon, {"spec": "", "note": "", "raw": []})
        if raw not in cur["raw"]:
            cur["raw"].append(raw)
        if spec and not cur["spec"]:
            cur["spec"] = spec
        if note and not cur["note"]:
            cur["note"] = note

    for t in (texts or []):
        raw_s = str(t or "").strip()
        if not raw_s:
            continue
        # ★ 2026-11-03：调用方误把文字**字典**（layer/layout/type/text…）当字符串传进来时，
        #   str(dict) 里到处是「：」，会被当成「键：值」声明 → spec 变成 dict repr 的尾巴
        #   （A12 实测：灯带/玻璃/磁吸三行 spec = `'DIM-D-IMP','layout':'Layout1'…`）。
        #   这里直接拒收 dict repr（正常图纸文字不会以 { 开头）。
        if raw_s.startswith("{"):
            continue
        # 抽屉(拉手自备）标注 → 弱声明：拉手（客户自备）
        if _SELF_DRAWER_RE.search(normalize_text(raw_s)):
            _put("拉手", "", "客户自备（抽屉标注）", raw_s[:40])
            continue
        # 逐行解析（多行 MTEXT 一行可能是一条声明）；先归一化再切
        for line_raw in raw_s.splitlines():
            line = normalize_text(line_raw)
            if not line or not _SEP_RE.search(line):
                continue
            key, val = _SEP_RE.split(line, 1)
            key, val = key.strip(), val.strip()
            if not val:
                continue
            key_probe = _LABEL_SUFFIX_RE.sub("", key) or key
            if len(key_probe) > _MAX_KEY_LEN:
                continue
            canon = _canon_of(key_probe) or _canon_of(val)
            if not canon:
                continue
            note = "客户自备" if "自备" in val else ""
            spec = "" if note == "客户自备" else val
            _put(canon, spec, note, ("%s：%s" % (key, val))[:40])
    return out


# =============================================================================
# 板件计数（数量推导的输入）
# =============================================================================
def _qty_of(p):
    try:
        return int(float(p.get("qty") or 0))
    except (TypeError, ValueError):
        return 0


def _is_part_row(p):
    """排除外购件行本身（滑轨/拉手等），只留可计数的部件行。"""
    if p.get("_hardware_rule"):
        return False
    c = _canon_of(str(p.get("name") or ""))
    return not c


def _drop_stale_why(text):
    """去掉旧的门/抽数量依据句 —— R0/R0b 改过门扇数或门板尺寸后，旧依据必须失效，
    否则同一行 detail 里会同时挂着「1 扇」「2 扇」、「490×864 → 723×864」和
    「723×1464 → 723×864」几条互相打脸的修正记录（幂等重跑会越叠越长）。"""
    s = str(text or "")
    for pat in (r"有柜门\s*\d+\s*扇[^；]*[；]?", r"有抽屉\s*\d+\s*只[^；]*[；]?",
                r"有上翻门\s*\d+\s*扇[^；]*[；]?", r"有移门\s*\d+\s*扇[^；]*[；]?",
                r"门板数量按图纸\s*\d+\s*扇对齐[^；]*[；]?",
                r"门板尺寸按柜体闭合修正[^；]*[（][^）]*[）][^；]*[；]?"):
        s = re.sub(pat, "", s)
    return s.strip("； ").strip()


def _spec_dims(spec):
    """规格串 → ([数维...], 板厚)。复用 common.spec_geom.parse，不自己写正则。"""
    try:
        from common.spec_geom import parse as _sp
        s = _sp(str(spec or ""))
        dims = [float(x) for x in (s.get("dims") or [])]
        th = s.get("thick")
        if th is None and dims:
            th = min(dims)                       # 三维板件：最小维就是板厚
        return dims, (float(th) if th else None)
    except Exception:                            # noqa: BLE001
        return [], None


def door_leaf_width(parts, n=1):
    """单扇门板宽 —— 由「柜体闭合」推，绝不采信剖面那块板的宽度。

    ★ 2026-11-25（用户实报「尺寸还是错误的…左右俩块加在一起才能把柜子合上」）：
      左视图（纵向剖视）画的是门板在**深度**方向的投影，「490」是柜深（D），
      拿它当门宽 → 两扇 490 加不满柜内空，柜子合不上、开料也全错。
    ★ 同日二次订正（对着主视图两条尺寸链核）：宽度真相只有一条——
      外宽 1500 = 18 | 730.5 | 3 | 730.5 | 18（门板链），
      门洞宽 = 1500 − 2×侧板 18 = 1464，两扇各 730.5、中间 3mm 竖缝；
      723 | 18 | 723 是**柜内分仓**（中侧板把内空分成两仓装层板），
      中侧板在门后、不占门位，所以第一版「内空扣掉中隔板得 723」是错的
      （那样两扇门中间会露出 18mm 中侧板，与图纸 3mm 门缝不符）。
      口径与 biz_cabinet_expand 的门板拆分同一套（门洞 + 盖边 − 缝，按扇均分）。
    返回 (w, why) 或 (None, why)。
    """
    n = max(int(n or 1), 1)
    W, t_side = 0.0, 0.0
    for p in (parts or []):
        if not _is_part_row(p):
            continue
        nm = str(p.get("name") or "")
        span = "%s %s" % (nm, p.get("spec") or "")
        if _DOOR_RE.search(span) and not _DOOR_EXCLUDE_RE.search(span):
            continue                       # 门板自己不是柜体，不能拿它当宽度基准
        dims, th = _spec_dims(p.get("spec"))
        if len(dims) < 3:
            continue
        t = min(th or min(dims), min(dims))
        if re.search(r"中侧板|中立板|竖隔板|中竖板", nm):
            continue                       # 中隔板在门后，不参与门洞宽度
        if re.search(r"侧板|旁板", nm):
            t_side = t_side or t
        # 柜外宽只从「跨全宽的板」取第一维：顶板/底板/台面/产品行
        if re.search(r"顶板|底板|台面|柜体|产品|面板", nm):
            W = max(W, dims[0])
    if W <= 0:                             # 退化：取所有板件第一维最大值
        for p in (parts or []):
            dims, _th = _spec_dims(p.get("spec"))
            if len(dims) >= 3:
                W = max(W, dims[0])
    if W <= 0:
        return None, "找不到柜体宽度（板件 spec 里没有三维尺寸）"
    inner = W - 2 * (t_side or 18.0)       # 门洞宽（两侧板内侧之间）
    seam = 3.0 * (n - 1)                   # 两扇之间固定 3mm 竖缝（图纸 730.5 | 3 | 730.5）
    w = (inner - seam) / n
    if w <= 0:
        return None, "闭合算出的门宽 ≤ 0（柜宽 %.1f 门洞 %.1f）" % (W, inner)
    why = ("柜外宽 %.1f − 2×侧板 %.1f = 门洞 %.1f，留 %.0f 条 3mm 竖缝，%d 扇均分 = %.1f"
           % (W, t_side or 18.0, inner, n - 1, n, w))
    return w, why


def cabinet_inner_height(parts):
    """柜体内空高 = 柜总高 − 顶板厚 − 底板厚（唯一口径，不看任何单块板的「高」）。

    ★ 2026-11-25（第二次打回）：上一版拿「背板最大维」当内空高 —— 背板 spec 的
      维度顺序在两次解析之间会翻转（`864×454` ↔ `1464×864`，1464 是宽不是高），
      于是门板高被写成 1464。背板宽、门板宽都可能是最大维，单看一块板必然串轴。
      改为从**柜体闭合**倒推，和 `door_leaf_width` 同一套思路：
        侧板高（cabinet_height）→ 若顶板第一维等于柜外宽（通长压顶，本图 1500），
        柜总高 = 侧板高 + 顶板厚（882 + 18 = 900）；否则侧板通高、总高即侧板高。
        内空高 = 总高 − 顶板厚 − 底板厚（900 − 18 − 18 = 864）。
    """
    H = cabinet_height(parts)
    if H <= 0:
        return 0.0
    t_top = t_bot = 0.0
    span_top = 0.0
    W = 0.0
    for p in (parts or []):
        if not _is_part_row(p):
            continue
        nm = str(p.get("name") or "")
        dims, th = _spec_dims(p.get("spec"))
        if len(dims) < 3:
            continue
        t = float(th or min(dims))
        if re.search(r"顶板|顶封板|台面", nm):
            t_top = t_top or t
            span_top = span_top or dims[0]
        elif re.search(r"底板|底封板", nm):
            t_bot = t_bot or t
        if re.search(r"顶板|底板|台面|柜体|产品|面板", nm):
            W = max(W, dims[0])
    total = H
    if t_top > 0 and W > 0 and span_top > 0 and abs(span_top - W) <= 2:
        total = H + t_top          # 顶板通长压顶：侧板从总高里扣了一层板厚
    return total - (t_top or 18.0) - (t_bot or 18.0)


def _row_value(row, key):
    """从板件行的 dim_evidence / provenance.evidence 里取确定性实测值。"""
    if not isinstance(row, dict):
        return None
    for src in (row.get("dim_evidence"), (row.get("provenance") or {}).get("evidence")):
        if not isinstance(src, dict):
            continue
        vals = src.get("values") or {}
        if key in vals:
            try:
                v = float(vals[key])
            except (TypeError, ValueError):
                continue
            if v > 0:
                return v
    return None


def door_leaf_height(parts, dims, row=None):
    """门板高：优先用确定性实测的门洞净高（已扣上下门缝）；
    没有实测值时，才按「原 spec 对得上内空高 → 内嵌门 / 对得上柜总高 → 外盖门」兜底。"""
    # ★ 2026-11-25（第三次打回）：`dim_evidence.values.clear_h` 是标注+闭合轮廓算出的
    #   门洞净高（本图 900 − 18×2 − 2×2 = 860）。旧实现只算到内空高 864，门板上下
    #   没有 2mm 门缝，3D 里门顶死顶板。门板高必须优先采信这个实测值。
    clear_h = _row_value(row, "clear_h")
    if clear_h and 100 < clear_h:
        return clear_h, "内嵌门：门洞净高（上下门缝已扣）%.0f" % clear_h
    inner = cabinet_inner_height(parts)
    H = cabinet_height(parts)
    for v in (dims or []):
        if inner > 0 and abs(v - inner) <= 10:
            return inner, "内嵌门：内空高 %.0f" % inner
    for v in (dims or []):
        if H > 0 and abs(v - H) <= 10:
            return H, "外盖门：柜总高 %.0f" % H
    return (inner or H), "原 spec 高度不可信，按内嵌门取内空高 %.0f" % (inner or H)


def _fmt_dim(v):
    """尺寸去尾零：723.0 → 723、730.5 → 730.5。"""
    if v is None:
        return ""
    f = float(v)
    return ("%.3f" % f).rstrip("0").rstrip(".")


def cabinet_height(parts):
    """柜体总高：取侧板（550×900×18 这类）里除板厚外最大的一维。

    ★ 用于门板**高**的判定：VLM 输出 spec 的维度顺序不稳定（本图有 `490×864`、
    也有 `864×454` 两种写法），不能拿「第二维」当高 —— 必须拿与柜高最接近的一维。
    """
    H = 0.0
    for p in (parts or []):
        nm = str(p.get("name") or "")
        if not re.search(r"侧板|旁板|立板", nm):
            continue
        dims, _th = _spec_dims(p.get("spec"))
        if len(dims) >= 3:
            H = max(H, max(dims))
    if H <= 0:                       # 退化：所有板件的最大维
        for p in (parts or []):
            dims, _th = _spec_dims(p.get("spec"))
            if len(dims) >= 3:
                H = max(H, max(dims))
    return H


def _product_groups(parts):
    """按产品归属把部件行分组 —— 与 `backend/bom_tree.py` 的 groups 同口径
    （`product_prefix` 优先，缺则读 `product`，都没有就是「无前缀整图」一组）。

    ★ 2026-11-25（用户口径「多个产品也要这种规则来」）：门扇数与门板尺寸必须**逐柜**算。
      一张图几个柜体时，整图最大柜宽会把 900 宽的柜门写成 1500 柜的宽度；扇数整图相加
      也会把 4 扇写进本该 2 扇的柜。分组后每组各自闭合；单产品图仍只有一组，
      行为与不分组完全一致。
    """
    groups, order = {}, []
    for p in (parts or []):
        if not isinstance(p, dict):
            continue
        key = str(p.get("product_prefix") or p.get("product") or "").strip() or "__SINGLE__"
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(p)
    return [(k, groups[k]) for k in order]


def _door_rows(parts):
    """门板类行（与 count_doors 同一套正则口径）。"""
    out = []
    for p in (parts or []):
        if not _is_part_row(p):
            continue
        nm = "%s %s" % (p.get("name") or "", p.get("spec") or "")
        if _DOOR_RE.search(nm) and not _DOOR_EXCLUDE_RE.search(nm):
            out.append(p)
    return out


def door_leaf_count(parts):
    """门扇数唯一推导 —— 门板数量 / 铰链 / 门吸 / 3D 摆放都只从这里取。

    ★ 2026-11-25 根治（用户实报「俩个门板没识别出来问题又出现了」）：
      旧口径 `count_doors` 只把 parts 里门板行的 qty 相加。VLM 从**左视图剖面**
      读出一块门板（qty=1），主视图明明画着两扇（中间 3mm 缝 + 「09拉手*2」），
      BOM 就永远只有 1 扇：铰链/门吸跟着少一半、备料少一扇。单点补哪一处都会
      再漏 —— 「合并左右门板」只管模型按左右两行输出的形状，「明细表数量」只管
      图纸有数量列的形状，本图两者都没命中，于是退回 1。

      这里把已有证据按优先级收敛成一个数（图纸优先，其次图面标注，最后行数）：
        ① 任一门板行 qty>1（明细表/属性块/合并结果明写）→ 采信最大值，绝不下调；
        ② 拉手数量（无抽屉时，每扇平开门 1 只）→ 图纸常写「09拉手*2」；
        ③ 左右镜像门板成对出现 → 两扇；
        ④ 门板行数（每行至少 1 扇）；
        ⑤ 兜底 1。
    返回 (n, why)；why 写进 detail/log，绝不静默改数。
    """
    rows = _door_rows(parts)
    if not rows:
        return 0, "无门板行"
    # ① 图纸明写（含左右合并后的 qty=2）
    _max = max(_qty_of(p) for p in rows) if rows else 0
    if _max > 1:
        return _max, "图纸/明细表门板数量 %d 扇" % _max
    # ② 拉手数量（抽屉也装拉手，有抽屉时这条信号不可靠）
    _drawers = count_drawers(parts)
    _handles = 0
    for p in (parts or []):
        if _canon_of(str(p.get("name") or "")) == "拉手":
            _handles += _qty_of(p) or 1
    if _drawers <= 0 and 1 < _handles <= 4:
        return _handles, "拉手 %d 只（每扇平开门 1 只）" % _handles
    # ③ 左右镜像门板（未合并时是两行，名字里带 左/右）
    _sides = set()
    for p in rows:
        nm = str(p.get("name") or "").strip()
        if nm.startswith("左"):
            _sides.add("左")
        elif nm.startswith("右"):
            _sides.add("右")
    if _sides == {"左", "右"}:
        return 2, "左右两扇门板成对出现"
    # ④ 门板行数
    if len(rows) > 1:
        return len(rows), "门板分 %d 行" % len(rows)
    return 1, "只有一块门板（图纸未给更多扇数证据）"


def count_doors(parts):
    """柜门扇数：名称含 门板/门扇/柜门，排除 抽屉/移门/玻璃/金属门。

    ★ 2026-11-25 起改用 door_leaf_count 的唯一口径（见该函数注释）——
      旧实现只按行 qty 相加，遇到「剖面一块门板 + 主视图两扇」会永远算 1。
    """
    return door_leaf_count(parts)[0]


# ---- 铰链数量：按「每扇门高度」落规则（2026-10-30）---------------------------
# 旧口径恒定「每门 2 只」。实测问题：2000mm 高门板按厂家技术页必须 4 只
# （长门只装 2 只会在中部外翘、门缝处张口），BOM 少算 50%，采购不足 → 现场缺件。
# 规则与 home-furnishing-bom 的 config.json「门.铰链数量规则」同源，默认值取自行业通行值；
# 企业可在 CONFIG.furnishing_usage.hinge_rules = [[上限mm, 个数], …] 覆盖。
_HINGE_RULES_DEFAULT = ((1200, 2), (1800, 3), (2200, 4), (10 ** 9, 5))


def _spec_span(spec):
    """spec → 长边(mm)。口径唯一实现：`common.spec_geom.span_mm`。

    旧版本自己 `finditer` 抓所有数字取最大值 —— 图号/批号里的数字会被当成
    尺寸（`FB2024-01 2000x600x18` 的 2024 直接盖过 2000）。spec_geom 先剔牌号/
    中文/限位注释再取，且与门高判定、铰链档位共用同一份几何。
    """
    try:
        from common.spec_geom import span_mm
        return span_mm(spec)
    except Exception:                                    # noqa: BLE001
        return 0.0


def hinge_rules(cfg=None):
    """铰链数量规则：[[门高上限mm, 每扇个数], …]，按上限升序。

    优先级：CONFIG.furnishing_usage.hinge_rules（旧配置）→ 业务规则库（前端可调）
    → 代码默认值。三条路径最终口径一致，不存在"两套规则打架"。
    """
    raw = ((cfg or {}).get("furnishing_usage") or {}).get("hinge_rules")
    out = []
    if isinstance(raw, (list, tuple)):
        for it in raw:
            try:
                if isinstance(it, (list, tuple)) and len(it) >= 2:
                    out.append((float(it[0]), int(it[1])))
                elif isinstance(it, dict):
                    out.append((float(it.get("门高上限_mm", 0)),
                                int(it.get("个数", 2))))
            except (TypeError, ValueError):
                continue
    if not out:
        try:
            from backend.cad_process_rules import hinge_rules_list
            out = hinge_rules_list()
        except Exception:                                # noqa: BLE001
            out = list(_HINGE_RULES_DEFAULT)
    return sorted(out, key=lambda x: x[0])


def hinge_need(parts, cfg=None):
    """本产品铰链需求数（按每扇门高落规则）；返回 (总个数, 明细文案)。

    只用**平开门**行（同 count_doors 口径）；移门/趟门用滑轮，玻璃门另计。
    门高取 spec 的长边；读不到尺寸 → 回落 2 只/扇（旧口径，并在明细里标注）。
    """
    rules = hinge_rules(cfg)
    total, unk, rows = 0, 0, []
    for p in (parts or []):
        if not _is_part_row(p):
            continue
        nm = "%s %s" % (p.get("name") or "", p.get("spec") or "")
        if not _DOOR_RE.search(nm) or _DOOR_EXCLUDE_RE.search(nm):
            continue
        q = _qty_of(p) or 1
        h = _spec_span(p.get("spec"))
        # 档位查表只有一处实现（cad_process_rules.count_for_height）。
        # 旧版这里自带一份 for/break，与 cad_process_rules 各算一遍 ——
        # 改一处忘另一处就是「门高 2000 装 3 只」这种现场缺件。
        try:
            from backend.cad_process_rules import count_for_height
            per = count_for_height(h, rules)
        except Exception:                                # noqa: BLE001
            per = rules[-1][1] if rules else 2
        if not h:
            per = 2
            unk += q
        total += per * q
        rows.append("%s %s×%d→%d只%s" % (str(p.get("name") or "门板"),
                                          ("H%.0f" % h) if h else "H?", q, per * q,
                                          "" if h else "(缺尺寸按2只)"))
    detail = "；".join(rows[:6]) + ("…" if len(rows) > 6 else "")
    return total, detail


def count_drawers(parts):
    """抽屉数：优先 抽屉面板/抽面 行（一面板=一抽屉），无则按「抽屉」部件名分组。

    · 面板行：qty 空按 1 计；
    · 部件名行：侧板/底板/后板不重复累加（一组抽屉多块板只算一套），
      不同抽屉名（抽屉 / 大抽屉 / 小抽屉）各算一套。
    """
    n = 0
    for p in (parts or []):
        if not _is_part_row(p):
            continue
        nm = "%s %s" % (p.get("name") or "", p.get("spec") or "")
        if _DRAWER_FRONT_RE.search(nm):
            q = _qty_of(p)
            n += q if q > 0 else 1
    if n:
        return n
    seen = set()
    for p in (parts or []):
        if not _is_part_row(p):
            continue
        nm = str(p.get("name") or "")
        if "抽屉" not in nm or "面板" in nm:
            continue
        if _DRAWER_PART_EXCLUDE_RE.search(nm):
            continue
        key = _DRAWER_PART_EXCLUDE_RE.sub("", nm).strip() or nm
        if key in seen:
            continue
        seen.add(key)
        q = _qty_of(p)
        n += q if q > 0 else 1
    return n


def _count_drawer_rows(parts, token=None, exclude=None):
    """按名称细分抽屉行（「大抽屉滑轨」只数大抽屉），用于滑轨数量推导。"""
    n = 0
    for p in (parts or []):
        if not _is_part_row(p):
            continue
        nm = str(p.get("name") or "")
        if "抽屉" not in nm or "面板" in nm:
            continue
        if _DRAWER_PART_EXCLUDE_RE.search(nm):
            continue
        if token and token not in nm:
            continue
        if exclude and exclude in nm:
            continue
        q = _qty_of(p)
        n += q if q > 0 else 1
    return n


def count_shelves(parts):
    """活动层板数（层板托 = 4/块）。"""
    n = 0
    for p in (parts or []):
        if not _is_part_row(p):
            continue
        if _SHELF_RE.search(str(p.get("name") or "")):
            q = _qty_of(p)
            n += q if q > 0 else 1
    return n


def count_uplift_doors(parts):
    """上翻门数（气撑 = 2/扇）。"""
    n = 0
    for p in (parts or []):
        if not _is_part_row(p):
            continue
        nm = "%s %s" % (p.get("name") or "", p.get("spec") or "")
        if _UPLIFT_RE.search(nm):
            q = _qty_of(p)
            n += q if q > 0 else 1
    return n


def count_sliding_doors(parts):
    """移门数（滑轮 = 2/扇）。"""
    n = 0
    for p in (parts or []):
        if not _is_part_row(p):
            continue
        nm = "%s %s" % (p.get("name") or "", p.get("spec") or "")
        if _SLIDING_RE.search(nm):
            q = _qty_of(p)
            n += q if q > 0 else 1
    return n


def _build_ctx(parts):
    """本产品数量推导上下文。"""
    has_light = any(_canon_of(str(p.get("name") or "")) == "灯带"
                    for p in (parts or []))
    has_yitong = any(_canon_of(str(p.get("name") or "")) == "衣通"
                     for p in (parts or []))
    return {
        "doors": count_doors(parts),
        "drawers": count_drawers(parts),
        "shelves": count_shelves(parts),
        "uplift_doors": count_uplift_doors(parts),
        "sliding_doors": count_sliding_doors(parts),
        "wall_cabinets": sum(1 for p in (parts or [])
                             if _WALL_CAB_RE.search(str(p.get("name") or ""))),
        "has_light": has_light,
        "has_yitong": has_yitong,
    }


# =============================================================================
# P0-3 数量规则
# =============================================================================
def _std_qty(canon, ctx):
    """按数量规则表从本产品板件行推导数量；推不出返回 None（不瞎编）。"""
    rule = (_DICT.get(canon) or {}).get("qty_rule")
    if not rule:
        return None
    ctx = ctx or {}
    doors = int(ctx.get("doors") or 0)
    drawers = int(ctx.get("drawers") or 0)
    if rule == "door_hinge":
        return doors * 2 if doors else None          # 每扇门 2 只
    if rule == "drawer_slide":
        return drawers * 2 if drawers else None      # 每个抽屉 2 支
    if rule == "front_handle":
        n = doors + drawers                          # 每门/每抽 1 只
        return n if n else None
    if rule == "door_stop":
        return doors if doors else None              # 每扇门 1 只
    if rule == "gas_strut":
        n = int(ctx.get("uplift_doors") or 0)
        return n * 2 if n else None                  # 每扇上翻门 2 支
    if rule == "hang_code":
        n = int(ctx.get("wall_cabinets") or 0)
        return n * 2 if n else None                  # 每个吊柜 2 只
    if rule == "shelf_pin":
        n = int(ctx.get("shelves") or 0)
        return n * 4 if n else None                  # 每块活层 4 个
    if rule == "yitong_seat":
        return 2 if ctx.get("has_yitong") else None  # 每根衣通 2 座
    if rule == "door_straightener":
        return doors if doors else None              # 每扇高门 1 根
    if rule == "slider_roller":
        n = int(ctx.get("sliding_doors") or 0)
        return n * 2 if n else None                  # 每扇移门 2 个
    if rule == "light_power":
        return 1 if ctx.get("has_light") else None   # 每套灯带 1 个电源
    return None


def _std_qty_for_row(canon, row, parts, ctx):
    """已有行的数量推导：滑轨按「大抽屉/小抽屉」细分到对应抽屉行。"""
    rule = (_DICT.get(canon) or {}).get("qty_rule")
    if rule == "drawer_slide":
        nm = str(row.get("name") or "")
        if "大抽屉" in nm:
            n = _count_drawer_rows(parts, token="大抽屉")
            return n * 2 if n else None
        if "小抽屉" in nm:
            n = _count_drawer_rows(parts, exclude="大抽屉")
            return n * 2 if n else None
    return _std_qty(canon, ctx)


def _existing_by_canon(parts):
    """本产品已有行 → {规范名: row}（只认名称命中外购词典的行）。"""
    out = {}
    for p in (parts or []):
        c = _canon_of(str(p.get("name") or ""))
        if c and c not in out:
            out[c] = p
    return out


def _base_row(canon, info, qty, note, product_tags, qty_pending=False):
    spec = normalize_text(str(info.get("spec") or ""))
    note = "；".join(x for x in (info.get("note") or "", note) if x)
    pt = _part_type_of(canon)
    cat = _category_of(canon)
    unit = _unit_of(canon)
    row = {
        "part_no": canon, "name": canon, "spec": spec, "material": "",
        "part_type": pt, "category": cat, "qty": qty, "unit": unit,
        "usage_unit": unit, "make_type": "外购", "level": 1, "parent": "",
        "node_type": "P", "source": "hardware_rule",
        "detail": note or "图纸外购件声明补行",
        "processes": [], "procs": [], "features": [], "remark": "",
        "_hardware_rule": True,
        "qty_pending": bool(qty_pending),
    }
    row.update(product_tags or {})
    return row


def ensure_hardware_rows(parts, texts, log=None, product_tags=None,
                         conservation=False):
    """★ 主入口：给本产品部件行补齐外购件。返回新增行列表（parts 就地校准数量）。

    parts        —— 本产品已读出的部件行（用于数门/数抽 + 查重 + 数量校准）
    texts        —— 本图框（或整图）的文字串列表
    product_tags —— 逐帧路径传 {"product_prefix":…, "product":…, "product_name":…}
    conservation —— R4 守恒校验开关（默认关闭，P1 预留；开启后只补「待核对」行）
    """
    log = log if log is not None else []
    parts = list(parts or [])
    ensure_dict_loaded()                     # P0-2：运营改表即生效（一次性懒加载）

    # ---- R0 门扇数对齐 + R0b 门板尺寸闭合（2026-11-25，**逐产品**）----
    #   用户口径「多个产品也要这种规则来」：一张图几个柜体时，整图取最大柜宽会把
    #   900 宽的柜门写成 1500 柜的宽度、把整图门扇数（4）写进单柜（应 2）。
    #   所以按产品归属分组（product_prefix → product，与 backend/bom_tree.py 分组
    #   同口径），每组各自数扇、各自闭合；单产品图只有一组，行为与不分组一致。
    for _gkey, _grows in _product_groups(parts):
        _dr = _door_rows(_grows)
        if not _dr:
            continue
        _dn, _dwhy = door_leaf_count(_grows)
        # R0 只做**上调**：单行门板且 qty<=1 才改，qty>1（图纸明写/已合并）一律不动。
        if _dn > 1 and len(_dr) == 1 and (_qty_of(_dr[0]) or 0) <= 1:
            _p0 = _dr[0]
            _p0["qty"] = _dn
            _p0["door_leaf_qty"] = _dn
            _p0["door_leaf_why"] = _dwhy
            _dd = _drop_stale_why(_p0.get("detail"))
            _p0["detail"] = ("%s；" % _dd if _dd else "") + \
                "门板数量按图纸 %d 扇对齐（%s）· 待核对" % (_dn, _dwhy)
            log.append("[cad·门板] %s 数量 1 → %d（%s）"
                       % (str(_p0.get("name") or "门板"), _dn, _dwhy))

        # R0b：剖视图那块板的宽度是柜深（490），宽度必须由本柜正视图闭合算出；
        #      与数量无关（qty 原本就是 2 也要修 spec）；上翻门/移门宽高另算，跳过。
        _dw, _dwwhy = door_leaf_width(_grows, _dn)
        if not _dw:
            continue
        for _pr in _dr:
            if _UPLIFT_RE.search(str(_pr.get("name") or "")):
                continue
            _dims, _th = _spec_dims(_pr.get("spec"))
            if len(_dims) < 3:
                continue
            # 门板「宽」= 闭环算出的 _dw；「高」= 门洞净高 / 内空高 / 外盖门柜总高
            # （VLM 的 spec 维度顺序不稳定：本图既出现过 490×864，也出现过 864×454，
            #   不能靠位置取高度，必须用柜体几何对照）
            _H, _Hwhy = door_leaf_height(_grows, _dims, row=_pr)
            _T = float(_th or min(_dims))
            if _H <= 0 or _T <= 0:
                continue
            _old_spec = str(_pr.get("spec") or "")
            _old_raw = _pr.get("raw")
            _new_spec = "%s×%s×%s" % (_fmt_dim(_dw), _fmt_dim(_H), _fmt_dim(_T))
            # raw 必须始终是单扇物理口径：即使 spec 已经是对的，也不能留着整宽 raw。
            if isinstance(_old_raw, (list, tuple)) and len(_old_raw) >= 3:
                _pr["door_full_raw"] = list(_old_raw)[:3]
            _pr["door_full_spec"] = _old_spec
            _pr["raw"] = sorted([_H, _dw, _T], reverse=True)[:3]
            _pr["raw_src"] = "derived_door_leaf"
            if _new_spec == _old_spec:
                continue
            _pr["spec"] = _new_spec
            _pr["door_leaf_width"] = _dw
            _pr["door_leaf_width_why"] = _dwwhy
            _dd = _drop_stale_why(_pr.get("detail"))
            _pr["detail"] = ("%s；" % _dd if _dd else "") + \
                "门板尺寸按柜体闭合修正 %s → %s（%s；%s）· 待核对" % (
                    _old_spec, _new_spec, _dwwhy, _Hwhy)
            log.append("[cad·门板] %s 规格 %s → %s（%s）"
                       % (str(_pr.get("name") or "门板"), _old_spec,
                          _new_spec, _dwwhy))

    decl = extract_declared_hardware(texts)
    ctx = _build_ctx(parts)
    doors, drawers = ctx["doors"], ctx["drawers"]
    existing = _existing_by_canon(parts)
    new_rows = []

    # ---- R1 声明补行 + R2 数量校准 ----
    for canon, info in decl.items():
        row = existing.get(canon)
        if row is None:
            qty = _std_qty(canon, ctx)
            note = "图纸外购件声明「%s」→ 补外购行（R1）" % ((info.get("raw") or [""])[0])
            _pending = qty is None
            if qty is None:
                qty = 1
                note += "；数量待核对（未读到门板/抽屉行，按 1 记）"
            new_rows.append(_base_row(canon, info, qty, note, product_tags,
                                      qty_pending=_pending))
            log.append("[五金声明] 「%s」BOM 缺行 → 补 %s ×%d（外购%s%s）"
                       % (canon, canon, qty, "·客户自备" if info.get("note") else "",
                          "·数量待核对" if _pending else ""))
            continue
        # 已有行：数量按标准校准（只调低不合理的，绝不覆盖合理值）
        want = _std_qty(canon, ctx)
        if want and _qty_of(row) < want:
            _old = _qty_of(row)
            log.append("[五金声明] %s 数量 %d → %d（图纸声明 %s；门 %d 扇/抽 %d 只按标准推导）"
                       % (canon, _old, want, info.get("spec") or info.get("note") or "有声明",
                          doors, drawers))
            row["qty"] = want
            row["qty_pending"] = False
            row["detail"] = "数量已按「门板×2/抽屉×2」标准校准（原 %d，图纸有五金声明）" % _old
            if info.get("spec") and not str(row.get("spec") or "").strip():
                row["spec"] = info["spec"]

    # ---- R2b 空数量回填（K03 编码表图纸：行在、qty 空）----
    for p in parts:
        c = _canon_of(str(p.get("name") or ""))
        if not c or _qty_of(p) > 0:
            continue
        if c in decl:
            continue                      # R1/R2 已处理
        want = _std_qty_for_row(c, p, parts, ctx)
        if not want:
            continue
        p["qty"] = want
        p["qty_pending"] = True
        _d = str(p.get("detail") or "").strip()
        p["detail"] = ("%s；" % _d if _d else "") + \
            "数量图纸未写，按标准推导（门 %d / 抽 %d）· 待核对" % (doors, drawers)
        log.append("[五金回填] %s qty 空 → %d（按门 %d 扇/抽 %d 只标准推导·待核对）"
                   % (str(p.get("name") or c), want, doors, drawers))

    # ---- R2 图面标注数量校准（按弹 N 处 / 活层 N 处）----
    _texts = [normalize_text(t) for t in (texts or [])]
    n_bd = sum(1 for t in _texts if "按弹" in t)
    if n_bd and "按弹器" not in decl:
        row = existing.get("按弹器")
        if row is not None and _qty_of(row) < n_bd:
            log.append("[五金标注] 图面「按弹」标注 %d 处，BOM 按弹器 qty %d → %d"
                       % (n_bd, _qty_of(row), n_bd))
            row["qty"] = n_bd
            row["qty_pending"] = False
            row["detail"] = "数量按图面「按弹」标注数校准"
        elif row is None and n_bd:
            new_rows.append(_base_row(
                "按弹器", {"spec": "", "note": ""}, n_bd,
                "图面「按弹」标注 %d 处 → 补外购行（R2）" % n_bd, product_tags))
    n_hc = sum(1 for t in _texts if "活层" in t)
    if n_hc >= 2:
        for p in parts:
            nm = str(p.get("name") or "")
            if "层板" in nm and "活" not in nm and _qty_of(p) < n_hc:
                log.append("[五金标注] 图面「活层」标注 %d 处，%s qty %d → %d"
                           % (n_hc, nm, _qty_of(p), n_hc))
                p["qty"] = n_hc
                p["detail"] = "数量按图面「活层」标注数校准"
                break

    # ---- R3 标准兜底：有抽屉无滑轨 → 滑轨×2/抽屉 ----
    if drawers > 0 and "滑轨" not in decl and "滑轨" not in existing:
        new_rows.append(_base_row(
            "滑轨", {"spec": "", "note": ""}, drawers * 2,
            "标准五金兜底（图纸未声明）：每个抽屉配滑轨 2 支 · 待核对", product_tags,
            qty_pending=True))
        log.append("[五金兜底] 产品有抽屉 %d 只而全图无滑轨 → 补滑轨 ×%d（外购·待核对）"
                   % (drawers, drawers * 2))

    # ---- R4 守恒校验（P1-3 体系化：6 条不变式）----
    #   与 R1/R2 的区别：R1/R2 只处理「图纸声明了」的件；R4 检查产品结构蕴含的必然件，
    #   补的是图纸**没写但在物理上不可能缺席**的件（有门必有铰链/门吸…）。
    #   ★ 铁律：图纸明确给出的数量优先 —— 若已有行数量来自图纸（非 qty_pending）且小于
    #     推算值，**绝不改数**，只写告警让复核（诚实上报，不把算法猜测盖到图纸上）。
    if conservation:
        _light = bool(ctx.get("has_light") or decl.get("灯带") or existing.get("灯带"))
        # ★ 2026-10-30：铰链从「每门 2 只」升级为「按每扇门高落规则」——
        #   2000mm 高门板按厂家技术页要 4 只，旧口径只补 2 只 → 采购不足。
        #   读不到门高时回落旧口径（2 只/扇），并在依据里标明，绝不静默。
        _hg, _hg_why = hinge_need(parts)
        if _hg <= 0:
            _hg, _hg_why = doors * 2, "有柜门 %d 扇 → 铰链 ≥ %d（每门 2 只·缺门高）" % (
                doors, doors * 2)
        else:
            _hg_why = "按门高规则 → 铰链 ≥ %d（%s）" % (_hg, _hg_why)
        _rules = (
            ("铰链", _hg, _hg_why),
            ("门吸", doors, "有柜门 %d 扇 → 门吸 ≥ %d（每门 1 只）" % (doors, doors)),
            ("滑轨", drawers * 2, "有抽屉 %d 只 → 滑轨 ≥ %d（每抽 2 支）" % (drawers, drawers * 2)),
            ("气撑", ctx["uplift_doors"] * 2,
             "有上翻门 %d 扇 → 气撑 ≥ %d" % (ctx["uplift_doors"], ctx["uplift_doors"] * 2)),
            ("移门滑轮", ctx["sliding_doors"] * 2,
             "有移门 %d 扇 → 滑轮 ≥ %d" % (ctx["sliding_doors"], ctx["sliding_doors"] * 2)),
            ("电源适配器", 1 if _light else 0, "有灯带 → 灯带电源 ≥ 1"),
        )
        for canon, need, why in _rules:
            if not need:
                continue
            cur = existing.get(canon)
            _cur_q = _qty_of(cur) if cur is not None else 0
            _new_q = sum(_qty_of(r) for r in new_rows if _canon_of(str(r.get("name") or "")) == canon)
            if _cur_q + _new_q >= need:
                continue
            if cur is not None:
                if _cur_q > 0 and not cur.get("qty_pending"):
                    _d = _drop_stale_why(cur.get("detail"))
                    cur["detail"] = ("%s；%s" % (
                        _d, "%s；图纸 %d < 推算 %d，请复核" % (why, _cur_q, need))).strip("；")
                    log.append("[守恒告警] %s 图纸数量 %d < 推算 %d（%s）→ 保留图纸值，标待复核"
                               % (canon, _cur_q, need, why))
                    continue
                cur["qty"] = need
                cur["qty_pending"] = True
                _d = _drop_stale_why(cur.get("detail"))
                cur["detail"] = ("%s；%s" % (
                    _d, "%s；守恒校验回填 · 待核对" % why)).strip("；")
                log.append("[守恒校验] %s %d → %d（%s）" % (canon, _cur_q, need, why))
            else:
                new_rows.append(_base_row(
                    canon, {"spec": "", "note": ""}, need,
                    "%s · 守恒校验兜底 · 待核对" % why, product_tags, qty_pending=True))
                log.append("[守恒校验] 缺 %s → 补 ×%d（%s·待核对）" % (canon, need, why))

    # ---- R6 外购备损（2026-10-30）----
    # 采购量 = 净需求 ×(1+备损率)，按件向上取整。旧口径按净需求下单，零头必缺件：
    # 一张整装单 30 只铰链，现场断一只就停线。备损率/贵重词表在「工艺规则」页可调。
    try:
        from backend.cad_process_rules import apply_purchase_loss
        _n_loss = apply_purchase_loss(new_rows) + apply_purchase_loss(parts)
        if _n_loss:
            log.append("[备损] %d 行外购件已按备损率上调采购量（含备损 x%%，见 remark）" % _n_loss)
    except Exception as _le:                             # noqa: BLE001
        log.append("[备损] 跳过（%s: %s）" % (type(_le).__name__, _le))
    return new_rows


# =============================================================================
# P1-2 外购件清单式封闭点名（VLM 提示词用）
#   实测：开放式「不要漏五金」提示词下，模型整组漏读（GEN-03~06 齐漏）。
#   把清单逐项摆到模型面前并要求三态回答，能把「想不起来」变成「必须逐项否证」。
# =============================================================================
_DOMAIN_ORDER = ("五金", "电工", "玻璃石材", "软体", "胶漆", "包材")


def purchased_checklist_prompt(domains=None, limit=0):
    """生成「外购件闭口清单」提示词段（确定性、纯函数、可单测）。

    domains — 限定品类子集（五金/电工/玻璃石材/软体/胶漆/包材），None=全部
    limit   — 最多列出多少项，0 = 不截断
    返回空串表示词典不可用（调用方原样跳过，零影响）。
    """
    try:
        ensure_dict_loaded()
    except Exception:                                  # noqa: BLE001
        pass
    doms = tuple(domains) if domains else None
    groups = {}
    for canon, info in (_DICT or {}).items():
        if not isinstance(info, dict):
            continue
        dom = str(info.get("part_type") or "其他")
        if doms and dom not in doms:
            continue
        groups.setdefault(dom, []).append(canon)
    if not groups:
        return ""
    order = [d for d in _DOMAIN_ORDER if d in groups]
    order += [d for d in groups if d not in order]
    lines, n, truncated = [], 0, False
    for dom in order:
        for nm in sorted(groups[dom]):
            if limit and n >= limit:
                truncated = True
                break
            n += 1
            lines.append("  - [%s] %s" % (dom, nm))
        if truncated:
            break
    if not lines:
        return ""
    return (
        "\n\n【外购件闭口清单（逐项必答，禁止整组跳过）】\n"
        "下面 %d 项是本图可能涉及的外购件。请对**每一项**给出三态结论：\n"
        "  A) 图上有明确数量 → 输出一行，qty 用图上数字；\n"
        "  B) 图上有痕迹但未标数量 → 输出一行，qty 留空（程序标「待核对」）；\n"
        "  C) 图上确实没有 → 不输出该行。\n"
        "查找顺序：五金表/编码表 → 图注/技术要求 → 标题栏。\n"
        "外购行一律 category=其他、make_type=外购、processes=[]。\n"
        "清单：\n%s\n" % (n, "\n".join(lines))
    )
