# -*- coding: utf-8 -*-
"""biz_gap_detect —— 数据缺口检测与补全决策（⑦ 业务逻辑区，多数据源决策）。

阶段二（2026-10-15）：**正文已从 backend/engine_bom.py 迁入本模块**。
引擎内保留同名「薄包装」入口（同签名/同行为），调用方无感。
本模块**不再**向引擎做属性转发（已无未迁入属性），故不会重复加载引擎副本。

业务逻辑链（四段）
------------------
[输入]     部件 + 主数据 + 换算表
[业务规则] 缺材料 / 缺工艺 / 缺轮廓 / 缺换算 → 分级（硬伤 / 隐患 / 建议）
[核心计算] _derive_conversion_factor 反推换算；_fastener_volume_mm3 标准件体积
[输出]     缺口清单 + _provision_to_config 建议值

依赖注入（引擎侧入口传入，避免按中文名 import 引擎得到第二份副本）
--------------------------------------------------------------------
· engine ：引擎「依赖门面」（types.SimpleNamespace），提供本模块用到的引擎内部件：
            CONFIG / material_db / unit_db / process_db / MaterialDB / _norm_mat / _norm_proc /
            norm_unit / dim_of / unit_label / _DIM_BASE / _UNIT_DIM / _erp_engine /
            _routing_code / reset_material_db / reset_unit_db / _geom_area_to_mass_factor。
            由引擎侧 12 个「薄包装」入口逐次注入（`biz_gap_detect.m = _gap_env()`）——
            web_gui.py 用 spec_from_file_location("cad_bom_core") 加载引擎，若本模块再
            `from backend import engine_bom` 会得到**第二份引擎副本**（CONFIG / 主数据缓存各存一份）；
            门面只在引擎实例内部构建，故任何加载方式下都指向同一份实例。
            惰性兜底 `_engine()`（同 biz_cost_quote）仅用于诊断脚本/独立运行。
    （注：MaterialDB / UnitDB / 换算表等强耦合组件仍留引擎，本模块只经门面调用。）
跨 biz 复用（直接 import 兄弟 biz 模块，不经引擎）
--------------------------------------------------------------------
· parse_spec / no_geom_measurement ← biz_spec_parse / biz_usage_calc
· part_usage_weight（需注入 config）← biz_usage_calc

源函数映射（现 backend/engine_bom.py 行号）
--------------------------------------
_bought_match_candidates L6927 · _bought_match_key L6950 · drawing_gap_context L6991 ·
detect_drawing_gaps L7119 · infer_material_units L7167 · _fastener_volume_mm3 L7191 ·
_derive_conversion_factor L7207 · _provision_to_config L7237 · provision_drawing_gaps L7282 ·
_bought_priced_ok L9524 · check_data_gaps L9551 · bom_completeness_check L9771
"""

import re

from functools import lru_cache
import itertools as _itertools   # 身份 token 自增计数（_rows_identity）
from common.spec_geom import first_dim_triple   # 三维尺寸段唯一实现（2026-10-30）
from business_logic.biz_spec_parse import parse_spec
from business_logic.biz_usage_calc import geom_participation
from business_logic.biz_process_routing import _proc_name_of
# ★ 2026-10-26 修复 NameError: name '_norm' is not defined：
#   「方案2·缺失即人工确认」新增代码照抄了 biz_part_type.split_part_fields 里的
#   `if not _norm(p.get("part_type")):`，但忘了把 _norm 带过来 → 解析期直接 NameError 中止。
#   _norm 单一来源在 biz_part_type（纯函数模块，只 import re，不依赖引擎，直引无循环依赖），
#   语义 = str(s or "").strip()。跨模块引私有名有先例（backend/cad_skill_expert 引 cad_frame_parts._norm）。
from business_logic.biz_part_type import _norm

# --- 依赖注入（2026-10-15）：引擎「依赖门面」由引擎侧入口注入，避免顶层 import 引擎生成第二份副本 ---
m = None


def _engine():
    """取引擎依赖门面：优先用注入的；未注入（诊断脚本直调）则现建一份同源门面。

    ★ 2026-11-13：兜底不再 `from backend import engine_bom` —— web_gui 以
      spec_from_file_location("cad_bom_core") 加载引擎，再 import backend.engine_bom
      会得到**第二份引擎副本**（CONFIG / 主数据缓存各存一份，符号也可能缺失 →
      AttributeError 直接打断解析）。改用 bom_gap._gap_env()：只复用
      backend.bom_master_data / bom_units / bom_process 这些**同一份**底层模块，
      状态与引擎实例一致，也不生成副本。
    """
    global m
    if m is None:
        from backend.bom_gap import _gap_env
        m = _gap_env()
    return m


# ---- 外购标准件物料码匹配（2026-10-14）------------------------------------------
#  背景（V4 实测 23 行材料费恒 0 的真根因）：外购件按【件】计价，而 part["material"] 存的是
#  **材质牌号**（316 / 316L / CF8M / 尼龙66）。拿它查 material_master 只能命中「元/kg」的
#  原材料行 → 按件计价永远缺「元/个」单价 → 报「缺件单价/换算」→ 费用记 0。
#  而标准件在库里是**按型号建码**的：LM6套筒 / DIN7991-M6X12螺钉 / HJTL08驳接爪件 /
#  GB/T15389-M8X50丝杆 / DIN1587-M8盖形螺母 / QN15.5尼龙垫圈 / FJKA24103扶手管。
#  所以外购件必须先按「型号码」匹配，取不到「元/个」价才退回材质牌号。
#  注意：**只给外购件用**。自制件按材质算料（体积×密度）才是对的，不能拿型号去算料。
_STD_CODE_SUFFIX_RE = re.compile(r"[-/]?(?:D|P|N)?\d+$")    # LM6-D2 → LM6；DIN7991-D3 → DIN7991

# ---- 物料库规格备注（spec_note）里的「可用尺寸段」提取（★ 2026-10-18）----
#  用途：① _bought_match_key 判断裸码桩行 vs 码+规格+名行（后者备注才带真尺寸）；
#       ② reconcile_part_with_library 给图纸无规格的外购件回填规格（库权威）。
#  只认两类形态，绝不在备注里猜尺寸：
#    三维尺寸段  155x50x3 / 2440×1220×18（数字×数字×数字）
#    重量段      约250g / 1.5kg（备注明确写的件重）
#  单价/行情数字（0.30 元/米、26 元/kg）不是尺寸 —— 假体积比缺数据更危险。
# 同件双行判定的名称归一：去空白与常见分隔符（见 _same_part_name）
_SAME_PART_NAME_CLEAN_RE = re.compile(r"[\s\-_./／·、，,()（）]+")
_LIB_DIM_WEIGHT_RE = re.compile(r"\d+(?:\.\d+)?\s*(?:kg|g)\b", re.IGNORECASE)


def _lib_dim_segment(note):
    """从物料库 spec_note 提取可用尺寸段：优先三维尺寸，其次重量；提取不出返回 ''。

    例：'FJKA24103扶手管 316L异型方管155x50x3 L≤3000 按根(3m定尺)采购' → '155x50x3'
        'HJTL08 驳接爪件（CF8M 铸件约 250g）12.00 元/个'               → '250g'
        'AI估算·待核价（外购件件单价，模型补充，需人工复核）'            → ''
    ★ 2026-10-30：三维尺寸段提取收拢到 spec_geom.first_dim_triple（唯一实现，
      与 bom_master_data._effective_spec 共用，不再两份正则）。"""
    s = str(note or "")
    _mt = first_dim_triple(s)
    if _mt:
        return _mt
    _mw = _LIB_DIM_WEIGHT_RE.search(s)
    if _mw:
        return _mw.group(0)
    return ""


def _same_part_name(row_a, row_b):
    """两行是否**同一物理件**（名称归一后相同）—— 挡「同件重复建档」静默换行用。

    归一：去空白与常见分隔符（空格/-/_/.//、，,()（）·），比较名称核心串。
      'HJTL08 驳接爪件' vs 'HJTL08驳接爪件'   → True（同件，AI 补价重复建档）
      'LM6 套筒'      vs 'LM6套筒'            → True（同件）
      'FJKA24103'     vs 'FJKA24103扶手管'    → False（真规格行，允许切换）
    名称缺失（空）时返回 False —— 不拦，交由原有维度规则裁决。
    """
    def _core(s):
        return _SAME_PART_NAME_CLEAN_RE.sub("", str(s or ""))
    na, nb = _core((row_a or {}).get("name")), _core((row_b or {}).get("name"))
    return bool(na) and na == nb


# ============ 输入 / 业务规则（图纸部件 → 材料清单 / 加工顺序 / 匹配键）============
# ★ 2026-06→2026-10-19（用户实报「316L材料行在基础数据里找不到对应外购件物料库数据」）：
#   「RAW-<材质>」是**原材料行的合成件号**（biz_cad_recognize 生成，材质键在 material 列），
#   绝不是物料码，绝不能拿去撞物料库。
#   实测事故链：AI 补价把 ref='RAW-316L' 当物料码建成 material_master 脏行
#   （五金 / 件单价 28 元）→ 之后每次读 BOM，_bought_match_key 用 part_no 精确命中这条脏行
#   → reconcile 把 material 从 316L（金属 26 元/kg）改写成 RAW-316L、单位被强制成 件/kg；
#   而基础数据页按「图纸用到的材料键」过滤，清单里只有 316L → 那条 RAW-316L 行**永远看不见**，
#   用户「补全数据」时根本找不到对应的外购件物料库数据。
# ⚠ 只认 RAW- 前缀，**不认 -D{n}**：normalize_bom_ids 的重号消歧 -D2 也会落在真实外购件上
#   （LM6-D2 / DIN7991-D3），那些件仍必须靠 part_no 撞库取「元/个」型号件单价。
_RAW_MATERIAL_NO_RE = re.compile(r"^RAW-")
# 仅用于**建档**侧的更严判据（建档比匹配保守，脏行一旦入库就是自锁污染）。
_ROW_ID_RE = re.compile(r"^(?:RAW-)|(?:-[DM]\d+$)")


def _is_synthetic_part_no(pn):
    """part_no 是否为原材料行的合成件号 RAW-<材质>（含去实例后缀后的 RAW-316L）。

    这类行标识绝不可作物料码候选（见上方 _RAW_MATERIAL_NO_RE 的事故链）。"""
    s = str(pn or "").strip()
    if not s:
        return False
    return bool(_RAW_MATERIAL_NO_RE.match(s)
                or _RAW_MATERIAL_NO_RE.match(_STD_CODE_SUFFIX_RE.sub("", s)))


def _looks_like_row_id(x):
    """这个字符串像「部件行标识」而不是物料码（RAW-316L / XXX-M1 / XXX-D2）——建档侧拒收。"""
    return bool(_ROW_ID_RE.search(str(x or "").strip()))


def _bought_match_candidates(part):
    """外购件的物料码候选（按可信度降序）：part_no 去实例后缀 → 名称 → 规格首段。

    ★ 2026-10-19：原材料行合成件号（RAW-316L 及其去后缀形态）不进候选 —— 它们是行标识，
      不是物料码；拿它们撞库会把 material 改写到同名脏行（见 _RAW_MATERIAL_NO_RE）。"""
    out = []

    def _push(x):
        x = str(x or "").strip()
        if x and x not in out and not _is_synthetic_part_no(x):
            out.append(x)

    # ★ 2026-11-30（test002 实报「填了单价又要处理缺口」）：
    #   外购行 material 为空、但 erp_material_code 已绑定物料库主键（004000163）时，
    #   旧候选只看 part_no/name/spec，永远命中不了物料行 → 价 30 读不到、缺口清不掉。
    #   ERP 物料编码就是物料库 match_key，放在最前；短占位号（<5 位，如 DB01）不认。
    code = str(part.get("erp_material_code") or "").strip()
    if code and len(code) >= 5 and code not in ("0", "0.0"):
        _push(code)
    pn = str(part.get("part_no") or "").strip()
    if pn:
        _push(pn)
        _push(_STD_CODE_SUFFIX_RE.sub("", pn))          # LM6-D2 → LM6（真实型号仍可命中）
    nm = str(part.get("name") or "").strip()
    if nm:
        _push(nm)                                        # 套筒 / 驳接爪件（有同名物料时命中）
    sp = str(part.get("spec") or "").strip()
    if sp:
        _push(sp.split()[0])                             # "LM6-16" / "M6X12"
        _push(_STD_CODE_SUFFIX_RE.sub("", sp.split()[0]))
    return out


# ---- 外购匹配索引（性能：一次排序 + bisect，替代「候选 × 全物料行」嵌套扫描）----
#   ★ 2026-10-18 性能优化：旧实现每个部件对每个候选都扫一遍 rows.keys()（O(候选×M)），
#     在「N 部件 × M 物料行」下退化为 O(N×M)，2000 件图纸单趟 data_gaps_view 即 700ms+。
#     改为：物料 key 排序一次（按 rows 身份缓存），前缀匹配走 bisect + 长度递减字典查；
#     并对 (rows 身份, 部件标识) 记忆化命中结果，消除 check_data_gaps 内 3× 重复调用。
import bisect as _bisect

# ★ 2026-11-23（用户实报：看 test 文件却出现不相干的物料）——**库键合法性闸**。
#   实测两条错配都出自这里：
#     ① `橡胶`（材质泛称）走「候选是库 key 前缀」层，命中
#        `橡胶垫片1(FBSA2A24005-3-D2)（外购）` —— 括号里是**另一张图的图号-位号段**，
#        行级 fid 还是 None、类别「其他五金」；它被并进 test 的材料清单，
#        基础数据页按 file=test 过滤时就把别图物料带出来了（用户看到的就是这行）。
#     ② `连接铁片`（材质 SUS304）命中 `不锈钢色` —— 饰面色名，不是件。
#   口径（用户 2026-11-23 原话）：**物料库里只会是外购材料，树形 BOM 里都有，
#   不存在非采购物料**。所以凡是「行标识 / 别图件号 / 材质泛称 / 颜色形状泛称」
#   的库键，既不该进过滤集合，也不该当匹配结果。
_LIB_DRAWING_KEY_RE = re.compile(r"\(\s*[A-Za-z]{2,}[A-Za-z0-9]*(?:-[A-Za-z0-9]+)+\s*\)")
# ★ 2026-11-27 性能：`_lib_key_ok` 建索引时对物料库 12.3 万行逐行调用，
#   旧版函数体内 `re.search(r'#\d+$', k)` 每行现编译（实测 12.3 万次 0.56s）。
#   提到模块级预编译 + 结果缓存（同键只判一次）。
_LIB_INSTANCE_NO_RE = re.compile(r"#\d+$")

# ★ 两套词表，**别合成一个**（2026-11-23 踩过：合成后把「玻璃/岩板/橡胶/主材」这类
#   图纸真实声明的材质当成泛称从过滤集合里剔掉 → 基础数据页看不到、也推不了 ERP）。
#
# ① _NON_MATERIAL_KEY_WORDS —— **绝不能当物料身份**的词：行属性 + 颜色/形状/饰面色。
#    它们不是任何物料的名称，出现在主档里就是脏行。
_NON_MATERIAL_KEY_WORDS = {
    # 行属性 / 类别词
    '外购', '外购件', '外购成品', '自制', '自制件', '标准件', '通用件', '五金件',
    '其他', '其它', '部件', '\u96f6\u4ef6', '组件', '结构件', '成品', '半成品', '散件', '配件',
    '五金', '材料', '原料', '辅材', '辅料', '板材', '板材类', '五金类',
    # 颜色 / 形状 / 饰面色（是规格描述，不是件）
    '不锈钢色', '白色', '黑色', '银色', '金色', '灰色', '圆形', '方形', '带胶圈',
    '暖白', '木纹', '效果图',
}

# ② _VAGUE_CAND_WORDS —— **材质大类**：图纸材质栏里会真实出现（所以不能从材料清单里剔），
#    但拿它当「件名候选」去做前缀/包含匹配会卷进半个库（实测 橡胶 → 橡胶垫片1(别图图号)）。
_VAGUE_CAND_WORDS = _NON_MATERIAL_KEY_WORDS | {
    '金属', '木', '木材', '木质', '塑料', '电子', '橡胶', '铝', '钢', '铁', '玻璃',
    '不锈钢', '亚克力', '岩板', '石材', '陶瓷', '皮革', '布', '棉', '纸', '主材',
}


@lru_cache(maxsize=131072)
def _lib_key_ok(key):
    """该物料库键能否进入「本图纸材料清单」（基础数据按图纸过滤 / 推送范围都过这道闸）。

    挡的三类（都不是物料身份）：行级实例键、别图图号-位号键、（外购）合并后缀键、
    行属性词与颜色形状词。**材质大类（玻璃/岩板/橡胶/金属…）一律放行** ——
    它们是图纸材质栏真实声明的外购材料，用户要给它们补类别、推 ERP。
    """
    k = str(key or '').strip()
    if not k:
        return False
    # 单字**中文**材质（木 / 铝 / 钢 / 铁 / 布 / 纸）是图纸真实声明，放行；
    # 单字 ASCII（1 / 2 / a）是流水号与噪声，挡掉。
    if len(k) == 1 and not ('\u4e00' <= k <= '\u9fff'):
        return False
    # ★ 2026-11-23 修：只挡「# 后紧跟纯数字到结尾」的行级实例键（001 (1)#13 /
    #   275G11C18#2 / A-1#2）。材质牌号里的 # 是规格分隔（201# 0.6漆板、
    #   304# 2mm不锈钢），此前 `if '#' in k` 一律挡掉，导致真实声明材质
    #   永远建不了档（test_material_placeholder_row 红线）。
    if _LIB_INSTANCE_NO_RE.search(k):
        return False
    if _LIB_DRAWING_KEY_RE.search(k):              # 括号里是别图「图号-位号」段
        return False
    if '(外购)' in k or '（外购）' in k:             # 解析器给外购行打的合并后缀键
        return False
    if k.lower() in _NON_MATERIAL_KEY_WORDS:
        return False
    return True


def _is_vague_cand(c):
    """候选本身就是材质/颜色泛称 → 只允许精确命中，不许做前缀/包含匹配。"""
    c = str(c or '').strip()
    return c.lower() in _VAGUE_CAND_WORDS


# ---- 匹配链路可观测性（2026-11-23）------------------------------------------
# 用户实报「看 test 却出现不相干物料」时，日志里**一条记录都没有** ——
# 外购件命中了哪条主档键、被剔除了哪些键，全是静默的，出了事无从追溯。
# 这里补两类低频日志（按 key 去重，不刷屏）：
#   [外购匹配] 前缀/包含推断出的命中（尤其跨度大的，最可能是错配）
#   [材料清单] strict 过滤剔除的键（为什么某行没显示，能在日志里看到原因）
_TRACE_SEEN = set()


def _trace(msg, tag):
    """匹配链路日志：有任务上下文时并入该图纸归集日志（logs/parse/<图纸名>.log），
    否则回落共享 logs/parse_match.log（stdout 被看门狗丢弃，print 进不了 web_backend.log）。"""
    if tag in _TRACE_SEEN:
        return
    _TRACE_SEEN.add(tag)
    _fn = ""
    try:
        from backend.task_manager import current_filename
        _fn = current_filename()
    except Exception:                                          # noqa: BLE001
        _fn = ""
    if _fn:
        try:
            from common import parse_log as _pl
            _pl.append_line(_fn, msg, tag="match")
        except Exception:                                      # noqa: BLE001
            pass
    else:
        try:
            import os, time
            from common.app_config import logs_dir
            p = os.path.join(logs_dir(), 'parse_match.log')
            with open(p, 'a', encoding='utf-8') as f:
                f.write("[%s] %s\n" % (time.strftime('%Y-%m-%d %H:%M:%S'), msg))
        except Exception:                                      # noqa: BLE001
            pass
    try:
        print(msg)
    except Exception:                                          # noqa: BLE001
        pass

_KEY_INDEX = {}     # token -> 排序后的 str(key) 列表；同一 rows 对象复用同一 token
_MATCH_CACHE = {}   # (token, part_no, name, spec) -> 命中 key 或 _MK_NONE
_ROWS_ALIVE = {}    # id(rows) -> (rows 本体, token)；仅作身份查找索引，不作缓存键
_MK_NONE = object()
_MAX_CACHED_ROWS = 64
_TOKEN_SEQ = _itertools.count(1)


def _rows_identity(rows):
    """rows 的稳定缓存身份：**不可复用的自增 token**（不再以 id(rows) 作缓存键）。

    ★ 2026-11-13（P0 T0.6）：旧实现直接把 ``id(rows)`` 当缓存键，靠持强引用
      （``_ROWS_ALIVE``）阻止 id 被回收复用。这在「同一进程内反复重建 rows」时
      只是**概率上**安全 —— 一旦保活表因限量淘汰漏掉某个对象、而新 rows 恰好
      复用同一 id，``_MATCH_CACHE`` 的旧 miss 会直接命中 → 外购件匹配静默失效
      （LM6 套筒取不到单价且无报错，2026-10-19 实报过一次）。
      现改为：id 只作 side-table 的**查找索引**，命中后仍用 ``is`` 校验对象同一性；
      真正的缓存键换成单调自增 token，永不复用 —— 无论 id 是否被回收，旧缓存
      都不可能被新 rows 命中。
    """
    k = id(rows)
    ent = _ROWS_ALIVE.get(k)
    if ent is not None and ent[0] is rows:
        return ent[1]
    token = next(_TOKEN_SEQ)
    _ROWS_ALIVE[k] = (rows, token)
    # 身份已变 → 旧 token 的排序索引与匹配结果一并作废，防止无限增长
    if ent is not None:
        _KEY_INDEX.pop(ent[1], None)
        for ck in [c for c in _MATCH_CACHE if c[0] == ent[1]]:
            _MATCH_CACHE.pop(ck, None)
    if len(_ROWS_ALIVE) > _MAX_CACHED_ROWS:
        for old in list(_ROWS_ALIVE.keys())[:len(_ROWS_ALIVE) - _MAX_CACHED_ROWS]:
            _r, _t = _ROWS_ALIVE.pop(old)
            _KEY_INDEX.pop(_t, None)
            for ck in [c for c in _MATCH_CACHE if c[0] == _t]:
                _MATCH_CACHE.pop(ck, None)
    return token


def _sorted_keys_index(rows):
    """物料 key 排序一次（按 rows 对象身份缓存）；rows 被重建（id 变 / 长度变）即重算。

    ★ 2026-11-23（test 图纸混入无关物料）：只在索引里保留**合法物料键**（见 _lib_key_ok）。
      不过滤的后果实测：test 的 seq=48『橡胶』在「候选是库 key 前缀」层命中
      `橡胶垫片1(FBSA2A24005-3-D2)（外购）` —— 那是**另一张图纸**的外购件行键，
      被并入 test 的材料清单，基础数据页按 file=test 过滤时就把别图物料带出来。
    """
    k = _rows_identity(rows)
    ent = _KEY_INDEX.get(k)
    # 缓存值必须是 (rows 行数, 排序键列表)，不能拿「合法键个数」直接和 len(rows) 比：
    # 合法键经过 _lib_key_ok 过滤后通常远少于全库行数，旧写法每次都不相等 →
    # 14 个外购件就把 12.3 万行重新排序 14 次（test001 BOM 页实测 9.8s 全耗在这里）。
    if ent is not None and ent[0] == len(rows):
        return ent[1]
    v = sorted(str(x or "") for x in rows.keys() if _lib_key_ok(x))
    _KEY_INDEX[k] = (len(rows), v)
    return v


def _bought_match_key(part, rows=None):
    """外购标准件 → 物料库 match_key；命中不了返回 ""（调用方退回材质牌号）。

    匹配顺序：① 候选精确等于库 match_key → ② 库 key 以候选开头（LM6 → "LM6套筒"）
    → ③ 候选以库 key 开头。②③ 取**最长**命中（型号越长越具体，
    如 DIN7991-M6X12螺钉 优于 DIN7991）。

    ★ 2026-10-18（用户：外购件的尺寸得取物料库的，没有对应上）：物料库里同一物料
    常有**两行**——①「裸码桩行」（自动建档/AI 补价遗留：备注写「按件计价」「AI估算·待核价」，
    无尺寸段，单价还是估的，如 FJKA24103 60元/bar）②「码+规格+名真身行」（人工维护：
    备注带真尺寸 155x50x3、采购单位「根」、价格可信）。①精确匹配会把①短栈命中、
    ②被短路错过 → 界面尺寸/用量单位「没有对应上」。
    故：**图纸本身无规格**的外购件，若①命中行备注提不出尺寸段、而②③最长命中行提得出，
    以②③行为准。只限无规格件 —— 已有图纸规格的件不许换行，否则 M6X16 的件会被
    切到 M6X12 行（尺寸串不同、价格随之错），这正是「取最长」本要防的反面。
    """
    if rows is None:
        try:
            rows = _engine().MaterialDB().rows
        except Exception:                                # noqa: BLE001
            return ""
    if not rows:
        return ""
    _ck = (_rows_identity(rows), part.get("part_no"), part.get("name"),
           part.get("spec"), part.get("erp_material_code"))
    _cached = _MATCH_CACHE.get(_ck)
    if _cached is not None:
        return "" if _cached is _MK_NONE else _cached
    cands = _bought_match_candidates(part)
    res = ""
    for c in cands:                                      # ① 精确（O(1) 字典查）
        if c in rows and _lib_key_ok(c):
            res = c
            break
    keys = _sorted_keys_index(rows)
    best = ""
    for c in cands:                                      # ②③ 前缀层：取最长命中
        if len(c) < 2:
            continue
        # ★ 材质/颜色泛称（橡胶 / 金属 / 不锈钢色…）不做前缀层：
        #   它们的「前缀」会把半个库卷进来（实测 橡胶 → 橡胶垫片1(别图图号)）。
        if _is_vague_cand(c):
            continue
        # ③ 库 key 是候选的前缀 → 取最长：从长到短试候选的各长度前缀，首中即最长
        for _L in range(len(c), 1, -1):
            _pre = c[:_L]
            if _pre in rows and _lib_key_ok(_pre) and len(_pre) > len(best):
                best = _pre
                break
        # ② 候选是库 key 的前缀 → 取最长 key：bisect 锁定「以 c 开头」的连续区间
        _lo = _bisect.bisect_left(keys, c)
        _hi = _bisect.bisect_right(keys, c + "\uffff")
        for _idx in range(_lo, _hi):
            _key = keys[_idx]
            if len(_key) > len(best):
                best = _key
    if not res:
        if best:
            res = best
        else:
            # ④ 包含匹配：候选是库物料码的**中段**时前缀层盖不住 —— 如 name="扶手管"
            #   对上库里的 "FJKA24103扶手管"（700 元/根）。要求候选 ≥3 字，
            #   避免「板 / 管 / 件」这类泛称把半个库都命中。
            #   ★ 2026-10-21（001 (1).dwg 实测 74 行 69 行材料列被污染）：库 key
            #     同样必须 ≥3 字符。1~2 字符的物料码（AI 补价按流水号建的 '1'/'2'、
            #     材质牌号 'PE'/'A3'）塞进部件名里就会被包含匹配误命中 ——
            #     'Bridge 2' 命中 '2'、'UPPER 1' 命中 'PE'（"UPPER"里真有 "PE"
            #     子串），material 被改写成流水号/他牌号，图纸声明的 Q235 全丢。
            #     候选 ≥3 字只挡了一半，库键短同样会误伤。
            #   仅 ①②③ 全失败才进此兜底（极少数部件），O(M) 不主导耗时。
            for c in cands:
                if len(c) < 3 or _is_vague_cand(c):
                    continue
                for _key in keys:
                    if (len(_key) >= 3 and len(_key) > len(best)
                            and (c in _key or _key in c)):
                        best = _key
            if best:
                res = best
    elif (best and len(best) > len(res)
            and not str(part.get("spec") or "").strip()
            and not _same_part_name(rows.get(res), rows.get(best))):
        # ①命中裸码桩行 / ②③命中带尺寸真身行 → 图纸无规格件取后者（见文档串）
        # ★ 2026-10-20（HJTL08 双行误伤）：加第三道闸 _same_part_name ——
        #   若长键行与短键行名称归一后**相同**（HJTL08『HJTL08 驳接爪件』vs
        #   『HJTL08驳接爪件』、LM6『LM6 套筒』vs『LM6套筒』），那是**同一物理件
        #   被重复建档**（AI 补价又建了一条「码+名」长键行，单价还是估的），
        #   不是规格变体。不挡的后果：HJTL08 的件被静默切到 12 元估价款行，
        #   85 元/件的工程师录入价被绕过（340 元 → 48 元，无任何提示）。
        #   名称不同才允许切换 —— FJKA24103『FJKA24103』→『FJKA24103扶手管』
        #   （10-18 原设计场景）不受影响。
        _d0 = _lib_dim_segment(str((rows.get(res) or {}).get("spec_note") or ""))
        _d1 = _lib_dim_segment(str((rows.get(best) or {}).get("spec_note") or ""))
        if (not _d0) and _d1:
            res = best
    _MATCH_CACHE[_ck] = _MK_NONE if not res else res
    if res and res not in cands:
        _cn = max([len(str(c)) for c in cands] or [0])
        if len(res) - _cn > 6:
            _trace("[外购匹配] %s「%s」规格=%s → 库键 %r（前缀/包含推断，跨度 %d 字）"
                   % (part.get("part_no") or part.get("name"), part.get("name"),
                      part.get("spec") or "-", res, len(res) - _cn), "bk:" + res)
    return res


def _is_placeholder_mat_row(row):
    """这一行是不是「占位行」——自动建档 / AI 估算补价留下的**待核价**行。

    判定只看备注里的系统生成标记（两处单一来源）：
      · bom_master_data.ensure_material_master → 「自动建档：…单价待采购补录」
      · biz_bom_pipeline._ai_upsert_*_price     → 「AI估算·待核价（…需人工复核）」
    这类行的单价/计量单位是**猜的**（螺母按 kg 卖、垫圈 40 元/件、流水号当物料码），
    备注明写「待采购补录 / 需人工复核」—— 它们不是权威计价键。

    ★ 2026-10-21（001 (1).dwg 实测：74 行部件 69 行材料列被污染）：
      reconcile_part_with_library 拿部件**名称**（Washer/防滑螺母/脚套/塑料垫/
      Bridge 2…）撞中这类按名称/流水号 auto-建档的占位行 → material 被写成部件名，
      图纸声明的 Q235/EVA/PE/TPU/PA6 全丢 → 计价改按占位行的猜价。
      故：图纸已声明材质且库有行时，占位行的名称派生命中不得覆盖它（见
      biz_part_reconcile.reconcile_part_with_library 的护栏）。
    """
    note = str((row or {}).get("spec_note") or "")
    return note.startswith("自动建档") or "AI估算" in note


def _is_raw_material_part(part):
    """这一行是不是「原材料行」（部件自制由材料加工而成 → 挂在工序件/部件下的 RAW-* 行）。

    判据取三处冗余字段任一命中，外加 part_no 的 RAW- 前缀兜底：
    db_load_parse 会把 node_type 归一成 'P'/'A' 内部码，故不能只信 node_type。
    原材料行的物料键就是**材质牌号**（如 316L），行号 RAW-316L 只是合成标识 ——
    它们按材质买、不按型号买，故不做 _bought_match_key 的型号匹配。
    """
    if any(str(part.get(k) or "").strip() == "原材料"
           for k in ("node_type", "category", "make_type_detail")):
        return True
    return _is_synthetic_part_no(part.get("part_no"))


def _raw_procs_of(part):
    """部件的「图纸/AI 原始工序名」列表：procs=[{name,times}] 优先，旧格式 processes 兜底。

    ★ 2026-10-20（need/own 循环重复致差集为空 bug）：
      缺口收集必须用**原始**工序名，不能只收 ProcessDB.infer() 的返回值 ——
      infer 内部已用 has_proc（库里已有）过滤过一遍「只保留库里有的」（计价口径：
      没价的工序不计人工费），调用方再减一次 has_proc，差集恒为空：
      模型从图上读到的工序（如「研磨抛光」）库里没有时永远不进缺口表 →
      provision 不补 → 加工费静默记 0（漏成本，项目铁律）。
      drawing_gap_context 与 check_data_gaps 共用本函数，保证两处口径一致。
    """
    raw = []
    for it in (part.get("procs") or []):
        nm = _proc_name_of(it)          # str 或 {"name","times"} 都取到真工序名
        if nm:
            raw.append(nm)
    if not raw:
        # ★ 2026-11-23：processes 不只是「旧格式字符串列表」——
        #   backfill_process_from_children 会写 [{"name":动词,"times":usage}] 并随
        #   normalize_record 回写 cad_parse_parts.processes_json。旧写法 raw.extend(...)
        #   把 dict 原样塞进返回列表，调用方 _norm_proc(dict) →
        #   "{'name': '下料', 'times': 2}" 成了「工序名」：缺口表列着垃圾、
        #   has_proc 判缺 → provision 往 routing_detail 插一条垃圾工序名。
        for it in (part.get("processes") or []):
            nm = _proc_name_of(it)
            if nm:
                raw.append(nm)
    return raw


def drawing_gap_context(parts, owner_code="*", owner_type="product", strict=False):
    """从图纸部件抽取：① 归一材料清单(保序去重) ② 加工顺序(工序,保序去重) ③ 所需单位换算对。

    加工顺序 = 按部件在图纸里的先后，依次把各部件工序摊平、首次出现优先，得全局工序序列；
    这是「工艺路线缺口按加工顺序插入」的依据。

    strict=True（2026-11-23）：只收**可采购外购材料的键**，剔除
      · 行级键（含 #seq）与「（外购）」后缀键
      · 括号里带**别图图号-位号**的键（`橡胶垫片1(FBSA2A24005-3-D2)（外购）`）
      · 材质/颜色/形状泛称（金属 / 木 / 塑料 / 电子 / 不锈钢色…）
    用户口径：物料库里只会有外购材料（树形 BOM 里都能对上），不存在非采购物料；
    基础数据页「按图纸过滤」必须按同一口径，否则会把别图物料带出来。
    缺口检测（check_data_gaps / record_gaps）仍用 strict=False，口径不变。
    """
    _e = _engine()
    CONFIG = _e.CONFIG
    _norm_mat = _e._norm_mat
    _norm_proc = _e._norm_proc
    process_db = _e.process_db
    materials, seen_m = [], set()
    procs, seen_p = [], set()
    # ★ 2026-10-19：外购标准件是「按型号」买料计价（LM6 / DIN7991-M6X12 / HJTL08驳接爪件），
    #   其库键与材质牌号是两回事（材质列常写 316/碳钢）。基础数据页按「图纸用到的材料键」
    #   过滤 material_master，若这里只收材质牌号，这些**外购件的物料库行永远不显示** ——
    #   用户要补「元/个」单价时在基础数据里找不到（用户 2026-10-19 实报）。
    #   故：外购件按 _bought_match_key 命中的**型号库键**一并纳入清单。
    try:
        _mrows = _e.material_db().rows
    except Exception:                                            # noqa: BLE001
        _mrows = None
    for p in parts or []:
        m = _norm_mat(p.get("material", ""))
        if m and m not in seen_m:
            if strict and not _lib_key_ok(m):
                _trace("[材料清单] %s 剔除材质键 %r（行级键/别图件号/泛属性词）" % (owner_code, m),
                       "dm:%s:%s" % (owner_code, m))
            else:
                seen_m.add(m); materials.append(m)
        if _mrows and str(p.get("make_type") or "") == "外购" and not _is_raw_material_part(p):
            try:
                _mk = _bought_match_key(p, _mrows)
            except Exception:                                    # noqa: BLE001
                _mk = ""
            if _mk and _mk not in seen_m:
                if strict and not _lib_key_ok(_mk):
                    _trace("[材料清单] %s 剔除外购键 %r（来自 seq=%s %s）"
                           % (owner_code, _mk, p.get("seq"), p.get("name")),
                           "dm:%s:%s" % (owner_code, _mk))
                else:
                    seen_m.add(_mk); materials.append(_mk)
        for nm in _raw_procs_of(p):
            std = _norm_proc(nm)
            if std and std not in seen_p:
                seen_p.add(std); procs.append(std)
    # infer 规则兜底（steel/plastic 等规则推断出的工序也纳入加工顺序）
    try:
        ocs = {owner_code} if owner_code and owner_code != "*" else None
        pdb = process_db(product_code=CONFIG.get("product_name"), owner_codes=ocs)
        for p in parts or []:
            for proc, _ in pdb.infer(p):
                if proc and proc not in seen_p:
                    seen_p.add(proc); procs.append(proc)
    except Exception:
        pass
    return {"materials": materials, "processes": procs}


# ============ 核心计算（图纸 vs 主数据 → 缺口清单）============

def _derive_for_gap_detect(parts, cfg, mdb):
    """缺口检测前先做材料派生（深拷贝、不污染入参），让 detect 能看见估价时才生成的
    基材/封边/油漆行 —— 否则只扫原始 parts.material（油漆码，已在库）→ 漏报真缺口
    （用户实报：缺物料但没缺口）。派生失败则降级回原始 parts。"""
    import copy
    try:
        from business_logic.biz_analysis_materials import derive_analysis_materials as _derive
        cp = copy.deepcopy(list(parts or []))
        derived, _ = _derive(cp, assemblies=None, cfg=cfg,
                             product_name=str(cfg.get("product_name") or ""), mdb=mdb)
        return derived
    except Exception:                                          # noqa: BLE001
        return list(parts or [])


def detect_drawing_gaps(parts, owner_code="*", owner_type="product", derive_first=False):
    """检测图纸相对基础数据的缺口（不写库），返回结构化结果。
    derive_first=True 时先做材料派生（深拷贝），使缺口检测覆盖估价阶段才生成的
    基材/封边/油漆行（避免「缺物料却无缺口」）。"""
    _e = _engine()
    CONFIG = _e.CONFIG
    material_db = _e.material_db
    mdb = material_db()
    if derive_first:
        parts = _derive_for_gap_detect(parts, CONFIG, mdb)
    unit_db = _e.unit_db
    _norm_mat = _e._norm_mat
    norm_unit = _e.norm_unit
    dim_of = _e.dim_of
    _geom_area_to_mass_factor = _e._geom_area_to_mass_factor
    process_db = _e.process_db
    ctx = drawing_gap_context(parts, owner_code, owner_type)
    udb = unit_db()
    # ★ 2026-10-16：标注每个部件是否参与几何量算（本级单位==父阶单位 / 外购挂产品下 / 外购无几何）。
    #   不参与者（按件/1:1 的汇总行与外购件）不进单位换算缺口——否则刷「缺换算」假缺口。
    geom_participation(parts)
    missing_materials = [m for m in ctx["materials"] if m not in mdb.rows]
    # 单位换算缺口：以「部件实际用量单位 → 物料采购单位」为准（与 material_cost_detail / check_data_gaps 同口径）。
    # 不能只查物料主数据的 usage_unit —— 部件常把 usage_unit 覆盖成「个」，单看物料主数据会漏掉 个→kg，
    # 结果「缺口补料」永远插不进这行，计价时静默按 1:1 → 1000 倍级事故。
    missing_units, seen = [], set()
    for p in parts:
        # ★ 2026-10-16d：先按共享模块把部件规格/单位对齐到物料库（库权威，覆盖 AI 锁定的"个"）
        #   —— 与 biz_bom_pipeline 收敛点、check_data_gaps 同一口径，杜绝「缺换算 个→张」假缺口；
        #   不命中库的件原样返回（交由缺口上报，绝不猜）。
        from business_logic.biz_part_reconcile import reconcile_part_with_library
        reconcile_part_with_library(p, mdb)
        # ★ 2026-10-16：不参与几何量算的件（本级单位==父阶单位 / 外购挂产品下 / 外购无几何）
        #   按件或 1:1 计，没有「用量单位→采购单位」的换算需求，不进换算缺口。
        if not p.get("_geom_participate", True):
            continue
        mat = _norm_mat(p.get("material", ""))
        if mat not in mdb.rows:
            continue
        # 用量/采购单位一律取【库口径】（reconcile 已把部件单位对齐到库；库里没有的单位不猜）
        u = norm_unit(p.get("usage_unit") or "") or "piece"
        pu = norm_unit(p.get("purchase_unit") or "") or "piece"
        if u and pu and u != pu:
            if udb.factor(mat, u, pu) is None and (mat, u, pu) not in seen:
                # ★ 2026-10-13：面积→质量可由部件几何推导（厚度×密度）时不报缺口，
                #   避免「能算出价的口径」和「真缺口」混在一起刷屏
                if not (dim_of(u) == "area" and dim_of(pu) == "mass"
                        and _geom_area_to_mass_factor(p, mat)[0]):
                    seen.add((mat, u, pu)); missing_units.append((mat, u, pu))
    # 工艺路线缺口：图纸用到的工序在路由库查不到
    try:
        ocs = {owner_code} if owner_code and owner_code != "*" else None
        pdb = process_db(product_code=CONFIG.get("product_name"), owner_codes=ocs)
        missing_processes = [pr for pr in ctx["processes"] if not pdb.has_proc(pr)]
    except Exception:
        missing_processes = []
    return {"materials": ctx["materials"], "processes": ctx["processes"],
            "missing_materials": missing_materials,
            "missing_units": missing_units,
            "missing_processes": missing_processes}


# ============ 业务规则 / 核心计算（单位推断 · 换算反推）============
# 物料单位智能推断：无单位→默认 PCS(1:1)；能识别材质→按材质给最合理单位。
# 这是「减少用户操作」的关键：自动补的单位如果正确，用户只需填价格。
_FASTENER_KW = ("螺丝", "螺栓", "螺钉", "螺母", "螺帽", "螺柱", "铆钉", "垫圈",
                "销", "开口销", "挡圈", "胀套", "卡簧")
_PROFILE_KW = ("型材", "铝型材", "钢管", "圆钢", "棒材", "棒料", "管材", "角钢",
               "槽钢", "工字钢", "h型钢", "方管", "方钢", "扁钢", "钢轨", "无缝管")
_SHEET_KW = ("板", "钢板", "不锈钢板", "铝板", "亚克力", "有机玻璃", "玻璃",
             "镀锌板", "花纹板", "彩钢板")
_MASS_KW = ("钢", "铁", "铝", "铜", "钛", "锌", "合金", "塑料", "亚克力", "pe",
            "pp", "pvc", "abs", "尼龙", "黄铜", "铸铁", "不锈钢", "sus")


def infer_material_units(name, category=None):
    """推断物料的用量/采购单位与换算系数（1 个 to_unit = factor 个 from_unit）。

    - 紧固件 → 按件(piece) 1:1
    - 型材/管材 → 按长度(米) 1:1（定尺换算如有再补）
    - 板材/金属/塑料 → 重量(kg) 采购按吨(1t=1000kg)
    - 完全识别不出 → 默认 piece/piece 1:1（PCS 兜底，绝不静默用错量纲）
    返回 (usage_unit, purchase_unit, factor, note)。"""
    n = str(name or "").lower()
    cat = str(category or "").lower()
    if any(k in n for k in _FASTENER_KW):
        return ("piece", "piece", 1.0, "紧固件→按件(PCS) 1:1")
    if any(k in n for k in _PROFILE_KW):
        return ("m", "m", 1.0, "型材/管材→按长度(米) 1:1（定尺换算如有再补）")
    if any(k in n for k in _SHEET_KW) or cat in ("钢材", "不锈钢", "铝", "塑料"):
        return ("kg", "t", 1000.0, "板材/金属→重量(kg)，采购按吨(1t=1000kg)")
    if any(k.lower() in n for k in _MASS_KW):
        return ("kg", "t", 1000.0, "金属/塑料→重量(kg)，采购按吨(1t=1000kg)")
    return ("piece", "piece", 1.0, "未识别物料→默认 PCS 1:1（换算比例 1:1）")


_FASTENER_RE = re.compile(r"[Mm]\s*(\d+(?:\.\d+)?)\s*[xX*×]\s*(\d+(?:\.\d+)?)")


def _fastener_volume_mm3(spec):
    """从紧固件规格串（M6×15、M6*15L、DIN7991-M6X10）抽取「直径×长度」体积(mm³)。

    仅用于换算推导的兜底：标准件规格常只写 M*d（无厚/无完整三维），
    parse_spec 算不出体积，但直径×长度足以估单件重。返回 None 表示不是该写法。"""
    if not spec:
        return None
    m = _FASTENER_RE.search(str(spec))
    if not m:
        return None
    d = float(m.group(1)); L = float(m.group(2))
    if d <= 0 or L <= 0:
        return None
    return 3.141592653589793 * (d / 2.0) ** 2 * L


def _derive_conversion_factor(mk, fu, tu, parts, mdb=None):
    """为「缺换算」推导真实换算系数，杜绝一律填 1:1（那是 1000 倍级报价事故）。

    返回 (factor|None, note, confidence)：
      · 同量纲（kg↔t / m↔mm / 个↔张）      → 基准值比，高置信；
      · 计数↔质量（个↔kg、个↔吨、kg↔张）   → ★ 2026-10-13 起一律返回 None：
        物料级系数会把单件重套到同料所有件上（316=49.86 事故），改由
        material_cost_detail 按部件自身规格推导（_part_count_to_mass_factor）；
      · 其它跨量纲（m²↔kg、个↔m…）         → 无法推导，返回 None（交调用方标红待核）。
    factor 方向固定：1 to_unit = factor from_unit（与 UnitDB.factor 完全一致）。
    """
    _e = _engine()
    norm_unit = _e.norm_unit
    dim_of = _e.dim_of
    _DIM_BASE = _e._DIM_BASE
    unit_label = _e.unit_label
    fu_n, tu_n = norm_unit(fu), norm_unit(tu)
    if not fu_n or not tu_n or fu_n == tu_n:
        return None, "", "n/a"
    df, dt = dim_of(fu_n), dim_of(tu_n)
    # ① 同量纲：直接基准值比（如 1吨=1000kg、1张=1个）
    if df and dt and df == dt:
        f = _DIM_BASE[df][tu_n] / _DIM_BASE[df][fu_n]
        return f, f"同量纲换算 {unit_label(fu_n)}→{unit_label(tu_n)}", "high"
    # ② 计数 ↔ 质量：★ 2026-10-13 起不再推导/插入物料级系数（整段禁用）。
    #   物料级「1kg=N 件」= 把某一件的单件重套到同料所有件上：316 的 49.86 来自丝杆
    #   20g，M6 螺钉/套筒照着算即数千倍错价（QN 垫圈更被 1.0 系数算成 66 元/3 个），
    #   且系数落库后跨图纸复用，污染面更大。部件自身规格能算的走 material_cost_detail
    #   的按件推导（_part_count_to_mass_factor）；这里只报缺口，由人工按件维护主数据。
    if (df, dt) in (("count", "mass"), ("mass", "count")):
        return None, "计数↔质量需按件维护单件重（同料多尺寸件不同重，不自动插物料级系数）", "low"
    # ③ 其它跨量纲（m²↔kg / 个↔m …）仅靠密度无法推导
    return None, "跨量纲无法自动推导，需人工核对", "low"


# ============ 输出（缺口 → CONFIG 种子 / DB 落库，幂等）============
# material_master 的 material_code/match_key 是 NVARCHAR(32)。
# 历史「待补材质(...)」占位名远超 32 字，写库触发 MSSQL 2628 截断 → 整笔事务回滚，
# 同批次真实缺口也一并不进去。占位名本身不是真实物料，一律不进主数据（只报跳过）。
_MAT_CODE_MAX = 32


def _provision_skip_reason(m):
    """返回「不写主数据」的原因；None 表示可入库。

    ★ 2026-11-23：加键合法性闸（复用本模块 `_lib_key_ok`，与基础数据页过滤同一口径）。
      旧实现只挡「待补材质」与超长，于是解析后的自动补缺口会把
      `001 (1)#13`（行级键）、`橡胶垫片1(FBSA2A24005-3-D2)（外购）`（别图件号）、
      `外购件`/`五金`（行属性词）当成材料插进物料主档 —— 用户看到的就是
      「物料库里一堆非采购物料、还跑到 test 的过滤结果里」。
    """
    k = str(m or "").strip()
    if not k:
        return "空键"
    if k.startswith(("待补材质", "待补充物料")):
        # ★ 2026-11-25：缺材质占位统一叫「待补充物料」；历史记录里的旧名
        #   「待补材质」继续按占位名拦截，不能因为改名让它混进主数据。
        #   派生层照样产占位材料行，这里只管"不写主数据"。
        return "占位名（占位行不进主数据）"
    if len(k) > _MAT_CODE_MAX:
        return "超长键 %d>%d" % (len(k), _MAT_CODE_MAX)
    if not _lib_key_ok(k):
        return "非物料键（行级键/别图件号/（外购）后缀/行属性词）"
    return None


def _provision_to_config(gaps, parts=None):
    """未连库（种子）模式：把缺口追加进 CONFIG 种子列表（下次计价直接复用），幂等。
    返回被跳过的物料清单（占位/超长名，不进种子）。"""
    _e = _engine()
    CONFIG = _e.CONFIG
    dim_of = _e.dim_of
    material_db = _e.material_db
    reset_material_db = _e.reset_material_db
    reset_unit_db = _e.reset_unit_db
    mats = CONFIG.setdefault("seed_materials", [])
    units = CONFIG.setdefault("unit_conversion", [])
    routes = CONFIG.setdefault("seed_routing", [])
    mk_index = {(r.get("key") or r.get("match_key")) for r in mats}
    u_index = {(r.get("material_key"), r.get("from_unit"), r.get("to_unit")) for r in units}
    skipped = []
    for m in gaps["missing_materials"]:
        _why = _provision_skip_reason(m)
        if _why:
            skipped.append({"key": str(m), "reason": _why})
            continue
        if m in mk_index:
            continue
        uu, pu, fac, _note = infer_material_units(m)
        mats.append({"key": m, "name": m, "category": "", "density": None,
                     "price": 0.0, "usage_unit": uu, "purchase_unit": pu})
        mk_index.add(m)
        # 单位换算：uu!=pu 时补一条「正确系数」行，避免落到「默认 1:1」缺口
        if uu != pu and (m, uu, pu) not in u_index:
            units.append({"material_key": m, "from_unit": uu, "to_unit": pu,
                          "factor": fac, "dimension": dim_of(pu) or dim_of(uu) or None,
                          "round_up": 0, "note": "图纸联动推断"})
            u_index.add((m, uu, pu))
    for (mk, fu, tu) in gaps["missing_units"]:
        if (mk, fu, tu) in u_index:
            continue
        f, note, _conf = _derive_conversion_factor(mk, fu, tu, parts, material_db())
        if f is None:
            # ★ 2026-10-13：跨量纲且推不出（如 m²→kg 无厚度信息）→ 不插系数行。
            #   历史上这里回填 factor=1.0「待人工核对」，结果假系数直接参与计价
            #   （1m²=1kg 把 10mm 不锈钢板少算几十倍）。保持缺口上报，人工维护主数据。
            print(f"[换算缺口] {mk} {fu}→{tu}：{note}（不插假系数，待人工维护）")
            continue
        units.append({"material_key": mk, "from_unit": fu, "to_unit": tu,
                      "factor": f, "dimension": dim_of(tu) or dim_of(fu) or None,
                      "round_up": 0, "note": note})
        u_index.add((mk, fu, tu))
    r_index = {(r.get("proc_name"), r.get("owner_code"), r.get("owner_type")) for r in routes}
    for pr in gaps["missing_processes"]:
        if (pr, "*", "product") in r_index:
            continue
        routes.append({"owner_code": "*", "owner_type": "product", "proc_name": pr,
                       "price": 0.0, "hours": 0.0, "price_unit": "piece"})
        r_index.add((pr, "*", "product"))
    reset_material_db(); reset_unit_db()
    if skipped:
        print(f"[缺口补录] 跳过 {len(skipped)} 个不可入库物料名（占位/超长），"
              f"示例：{skipped[0]['key'][:40]}（{skipped[0]['reason']}）")
    return skipped


def provision_drawing_gaps(parts, owner_code="*", owner_type="product", derive_first=False):
    """把图纸数据缺口物化成 INSERT：材料价=0、单位换算能推才插(推不出保持缺口上报)、
    工艺路线按加工顺序插入且单价/工时=0。
    幂等（先查后插，重复运行不重复插入）。连库走真实 DB；未连库追加进 CONFIG 种子。
    返回插入计数 dict。
    derive_first=True 时先做材料派生（深拷贝），使缺口检测覆盖估价阶段才生成的
    基材/封边/油漆行 —— 这样「缺口补充」按钮能真正把缺的板材/封边/油漆插进物料库，
    而不是只扫原始 material（油漆码已在库→报「无缺口」却计价报缺物料）。"""
    _e = _engine()
    CONFIG = _e.CONFIG
    _erp_engine = _e._erp_engine
    _routing_code = _e._routing_code
    material_db = _e.material_db
    dim_of = _e.dim_of
    reset_unit_db = _e.reset_unit_db
    gaps = detect_drawing_gaps(parts, owner_code, owner_type, derive_first=derive_first)
    report = {"materials": 0, "units": 0, "processes": 0, "skipped_materials": []}
    if not CONFIG["erp"].get("connection"):
        skipped = _provision_to_config(gaps, parts) or []
        report = {"materials": len(gaps["missing_materials"]) - len(skipped),
                  "units": len(gaps["missing_units"]),
                  "processes": len(gaps["missing_processes"]),
                  "skipped_materials": skipped}
        return report
    from sqlalchemy import text
    eng = _erp_engine()
    # 运行期自愈：首次写入前把 routing 三列自检加宽到 256，彻底杜绝 owner_type='drawing'
    # 时长图纸名触发的 2628 截断（写库失败整笔回滚、工序也写不进）。ALTER 单独执行、
    # 放在事务外，避免被后续 INSERT 的回滚连带撤掉。
    try:
        from common import db_seed as _seed
        _seed.ensure_routing_wide_columns(eng)
    except Exception as _e:           # noqa: BLE001
        print(f"[迁移][警告] routing 列加宽自检失败（已跳过）：{type(_e).__name__}: {str(_e)[:160]}")
    with eng.begin() as c:
        # 1) 材料缺口 → 插入（price=0 标红待填；单位走智能推断，识别不出默认 PCS 1:1）
        for m in gaps["missing_materials"]:
            # ★ 2026-10-31：占位/超长名先过滤 —— 否则一条 2628 截断会让整笔事务回滚，
            #   连真实缺口也补不进去（用户实报：自动补数据缺口失败）。
            _why = _provision_skip_reason(m)
            if _why:
                report["skipped_materials"].append({"key": str(m), "reason": _why})
                continue
            if c.execute(text("SELECT 1 FROM material_master WHERE match_key=:k"), {"k": m}).first():
                continue
            uu, pu, fac, _note = infer_material_units(m)
            c.execute(text(
                "INSERT INTO material_master "
                "(material_code, match_key, name, category, density, price, usage_unit, purchase_unit, price_unit, currency) "
                "VALUES (:mc, :mk, :nm, '', NULL, 0.0, :uu, :pu, :puu, 'RMB')"),
                {"mc": "", "mk": m, "nm": m, "uu": uu, "pu": pu,
                 "puu": uu if uu == pu else "kg"})
            report["materials"] += 1
            # 单位换算：uu!=pu 时补一条「正确系数」行，避免落到「默认 1:1」缺口
            if uu != pu and not c.execute(text(
                    "SELECT 1 FROM unit_conversion "
                    "WHERE material_key=:mk AND from_unit=:fu AND to_unit=:tu"),
                    {"mk": m, "fu": uu, "tu": pu}).first():
                dim = dim_of(pu) or dim_of(uu) or None
                c.execute(text(
                    "INSERT INTO unit_conversion "
                    "(material_key, from_unit, to_unit, factor, dimension, round_up, note) "
                    "VALUES (:mk, :fu, :tu, :f, :dim, 0, '图纸联动推断')"),
                    {"mk": m, "fu": uu, "tu": pu, "f": fac, "dim": dim})
                report["units"] += 1
        # 2) 单位换算缺口（材料已存在但缺换算规则）→ 推导真实系数后一次性插入
        #    （个→kg / 个→吨 / kg→张 等计数↔质量按「单件重=规格体积×密度」算；其余标红待人工核对）
        mdb = material_db()
        for (mk, fu, tu) in gaps["missing_units"]:
            if c.execute(text("SELECT 1 FROM unit_conversion "
                              "WHERE material_key=:mk AND from_unit=:fu AND to_unit=:tu"),
                         {"mk": mk, "fu": fu, "tu": tu}).first():
                continue
            f, note, _conf = _derive_conversion_factor(mk, fu, tu, parts, mdb)
            if f is None:
                # ★ 2026-10-13：推不出就不插（同 _provision_to_config）——
                #   绝不回填 1:1 假系数让缺口「看起来被补上」实则静默错价。
                print(f"[换算缺口] {mk} {fu}→{tu}：{note}（不插假系数，待人工维护）")
                continue
            dim = dim_of(tu) or dim_of(fu) or None
            c.execute(text(
                "INSERT INTO unit_conversion "
                "(material_key, from_unit, to_unit, factor, dimension, round_up, note) "
                "VALUES (:mk, :fu, :tu, :f, :dim, 0, :note)"),
                {"mk": mk, "fu": fu, "tu": tu, "f": f, "dim": dim, "note": note})
            report["units"] += 1
        # 3) 工艺路线缺口 → 按加工顺序插入（单价/工时=0 标红待填）
        if gaps["missing_processes"]:
            rc = _routing_code(owner_type, owner_code)
            if not c.execute(text("SELECT 1 FROM routing_master WHERE routing_code=:rc"), {"rc": rc}).first():
                c.execute(text("INSERT INTO routing_master (routing_code, owner_code, owner_type) "
                               "VALUES (:rc, :oc, :ot)"), {"rc": rc, "oc": owner_code, "ot": owner_type})
            # ★ 2026-10-14：按工序名去重后再插 —— 路线里已有同名工序就不再追加。
            #   旧逻辑每次解析都 MAX(seq)+1 盲插「库里缺的工序」，同一工序被滚成 4~5 行
            #   （A项目图纸 实测：机加×4、激光下料×5、研磨抛光+投料，共 11 行），
            #   且单价各自不同（2.8/0/2.8/0）→ 页面重复 + 价格不一致。
            #   配合 process_alias（图纸原始名→库标准名 机加→机加工 等），
            #   库里有的工序本就不会进 missing_processes，这里再兜一次同名去重。
            _have = {r[0] for r in c.execute(
                text("SELECT proc_name FROM routing_detail WHERE routing_code=:rc"), {"rc": rc})}
            _todo = [pr for pr in gaps["missing_processes"] if pr not in _have]
            if _todo:
                # ★ 2026-10-14b：新插入的工序行**继承 product:* 主表的标准价/工时**，不再硬插 0。
                #   旧逻辑每解析一张图就给该图纸插一批 0 价行（实测 30+ 行 unit_price=0），
                #   页面「基础数据→工序」一片红，还得人工一条条填 —— 等于把主数据工作甩给用户。
                #   主表没有的工序仍插 0 并保持标红（宁可待填，也不臆造价格）。
                _std = {}
                for r in c.execute(text(
                        "SELECT proc_name, unit_price, std_hours, price_unit, process_category "
                        "FROM routing_detail WHERE routing_code='product:*'")):
                    _pn = str(r[0] or "").strip()
                    if _pn and _pn not in _std:
                        _std[_pn] = (float(r[1] or 0.0), float(r[2] or 0.0),
                                     str(r[3] or "piece"),
                                     (str(r[4]) if len(r) > 4 and r[4] else None))
                mx = c.execute(text("SELECT MAX(seq) FROM routing_detail WHERE routing_code=:rc"), {"rc": rc}).scalar()
                start = (int(mx) if mx else 0) + 1
                for i, pr in enumerate(_todo, start=start):
                    _p, _h, _pu, _ct = _std.get(pr, (0.0, 0.0, "piece", None))
                    c.execute(text(
                        "INSERT INTO routing_detail "
                        "(routing_code, seq, proc_name, unit_price, std_hours, price_unit, process_category) "
                        "VALUES (:rc, :s, :pn, :p, :h, :pu, :ct)"),
                        {"rc": rc, "s": i, "pn": pr, "p": _p, "h": _h, "pu": _pu, "ct": _ct})
                    report["processes"] += 1
    # ★ 2026-11-25 性能：只有真的往库里插了物料/换算才需要热刷新。
    #   旧实现无条件 reset —— 每次 BOM 保存都把 12 万行物料库 + 155 段换算 SQL
    #   全部重载一遍（实测 unit_db 重建 2.7s × 2 次），而绝大多数保存一条也没插。
    if report["materials"] or report["units"]:
        reset_unit_db()       # 换算可能新增，热刷新
    if report["skipped_materials"]:
        _sk = report["skipped_materials"]
        print(f"[缺口补录] 跳过 {len(_sk)} 个不可入库物料名（占位/超长），"
              f"示例：{_sk[0]['key'][:40]}（{_sk[0]['reason']}）")
    return report


# ============ 核心计算 / 输出（缺口汇总 · BOM 复核清单）============
def _bought_priced_ok(part, mat_db=None):
    """外购件是否已被 make_leaf 外购分支成功计价（型号码命中「元/个·根·盒…」且有换算）。

    ★ 2026-10-14d：与 make_leaf 外购分支（~9969）**同一判定**：先型号码、后材质牌号；
    price>0 且 factor(piece→pu) 存在且采购单位是计数类/形态类（_UNIT_DIM 为 count 或 None）。
    用途：数据缺口判定必须与真实计价同口径 —— 否则「计价成功了、缺口表还报缺」的假缺口
    （实测 V3：DIN1587 已按 0.8 元/个算出 6.4 元、FJKA24103扶手管按 60 元/根算出 60 元，
    缺口表却分别报「缺换算 个→kg」「材质缺失(材料费已计0)」——用户看到假缺口）。"""
    _e = _engine()
    material_db = _e.material_db
    unit_db = _e.unit_db
    _norm_mat = _e._norm_mat
    norm_unit = _e.norm_unit
    _UNIT_DIM = _e._UNIT_DIM
    try:
        if str(part.get("make_type") or "") != "外购":
            return False
        mdb = mat_db if mat_db is not None else material_db()
        udb = unit_db()
        for _k in (_bought_match_key(part, mdb.rows), _norm_mat(part.get("material", ""))):
            if not _k:
                continue
            r = mdb.rows.get(_k) or {}
            _pu = norm_unit(r.get("purchase_unit") or "") or "piece"
            _f = udb.factor(_k, "piece", _pu)
            if (float(r.get("price") or 0.0) > 0 and _f
                    and (_UNIT_DIM.get(_pu) == "count" or _UNIT_DIM.get(_pu) is None)):
                return True
    except Exception:                                          # noqa: BLE001
        return False
    return False


# ---- ERP 货品档案索引（2026-11-09 新增：支撑「未与 ERP 对应」检测）-----------------
#  数据源：本地库表 erp_goods_info（从数夫 ERP 同步下来的货品档案镜像，8 万+ 行，
#  列：fGoodsCode 编码 / fGoodsName 名称 / fGoodsType 分类 / fnh 单价 / fStdUnit 单位）。
#  用途：判断「这条要采购的行，它的物料在 ERP 里有没有对应档案」——
#        没有 → 推 ERP 会被打回，属于必须提前暴露的缺口，不能等推的时候才炸。
#  不可用时（表不存在 / 库连不上 / 还没同步）返回 codes=None → 上层**跳过该检测**，
#  绝不因为环境问题把正常件全报成「未与 ERP 对应」。
_ERP_GOODS_CACHE = {"stamp": None, "codes": None, "names": None}


def _erp_goods_index():
    """ERP 货品档案索引：{'stamp':…, 'codes': set(编码), 'names': set(名称)}（带缓存）。

    缓存键 = (行数, 最后同步时间) —— ERP 同步过就自动重建，不会读到旧档案。
    """
    try:
        from sqlalchemy import text as _t
        from common import db_common as _D
        eng = _D.engine()
        with eng.connect() as c:
            row = c.execute(_t("SELECT COUNT(*), MAX(synced_at) FROM erp_goods_info")).first()
        stamp = (int(row[0] or 0), str(row[1] or ""))
        if _ERP_GOODS_CACHE.get("stamp") == stamp:
            return _ERP_GOODS_CACHE
        with eng.connect() as c:
            rows = c.execute(_t("SELECT fGoodsCode, fGoodsName FROM erp_goods_info")).all()
        _ERP_GOODS_CACHE.update({
            "stamp": stamp,
            "codes": {str(r[0]).strip() for r in rows if r[0]},
            "names": {str(r[1]).strip() for r in rows if r[1]},
        })
        return _ERP_GOODS_CACHE
    except Exception:                                          # noqa: BLE001
        return {"stamp": None, "codes": None, "names": None}


# ---- 采购行口径（2026-11-09 新增）-------------------------------------------------
#  「要花钱买的行」= 派生材料行(category=材料 / _selfmat) + 外购件(make_type=外购)。
#  自制部件行本身不是采购对象（买板材/钢管的是它下面的材料行），若也纳入报
#  「采购单位缺失」会刷屏（实测本图 76 部件行里自制 64 行全空）。
_PURCHASE_CATEGORY = "材料"


def _is_purchase_row(p):
    """该行是否属于「要采购」的行（材料行 + 外购件）。"""
    if str(p.get("make_type") or "") in ("部件", "产品"):
        return False
    return (str(p.get("make_type") or "") == "外购"
            or str(p.get("category") or "") == _PURCHASE_CATEGORY
            or bool(p.get("_selfmat")))


def check_data_gaps(parts):
    """核对材料库、工艺库、单位换算与单价的缺失数据，返回缺失清单。
    返回 {"missing_processes": {...}, "missing_price": {...}, "missing_purchase_unit": [...],
          "missing_erp_code": {...}, ...}。
    缺失=部件用到了、但当前库里查不到 / 计不出用量单位 / 单价为 0 的数据。

    ★ 2026-11-09 口径调整（用户口径）：
      · 删除「缺物料」（材质在物料库 rows 里查不到）——语义模糊、不是可执行动作；
      · 删除「材质为空」（图纸没标材质且未按型号码计价成功）——与「材质缺失」重复；
      · 新增「采购单位为 0/缺失」——这行要采购却没有采购单位，采购单开不出来；
      · 新增「未与 ERP 对应」——物料在 ERP 货品档案里查不到，推 ERP 会被打回。
      新增两类只看「要采购的行」（派生材料行 + 外购件），自制部件行不参与。
    """
    _e = _engine()
    # CONFIG 未使用（pyflakes 警告），移除
    material_db = _e.material_db
    process_db = _e.process_db
    unit_db = _e.unit_db
    _norm_mat = _e._norm_mat
    _norm_proc = _e._norm_proc
    norm_unit = _e.norm_unit
    _UNIT_DIM = _e._UNIT_DIM
    mat_db = material_db()
    proc_db = process_db()
    mat_cache = mat_db.cache

    # ★ 2026-10-16d：进缺口检测前先按共享模块把部件规格/单位对齐到物料库（库权威），
    #   与 biz_bom_pipeline 收敛点、detect_drawing_gaps 同一口径 —— 消除「缺换算 个→张」
    #   假缺口；导出/重算等旁路入口（web_api.bom_export 走 _build_tree_for 重建 parts，
    #   未走收敛点）也能在此统一对齐，保证所有入口单位判定一致。
    from business_logic.biz_part_reconcile import reconcile_parts
    reconcile_parts(parts, mat_db)
    # ★ 2026-10-16：标注每个部件是否参与几何量算（本级单位==父阶单位 / 外购挂产品下 / 外购无几何），
    #   与 detect_drawing_gaps / make_leaf 同一口径（biz_usage_calc.geom_participation 单一事实来源）。
    geom_participation(parts)

    used_materials = {}
    # ★ 2026-10-14d：先算出「make_leaf 已按型号码计价成功」的件集合 ——
    #   这些件的计价不依赖材质行，材质行缺价/缺密度/缺换算对它们不构成缺口
    #   （实测 HLBT15：HLBD15-A3-1/2 已按 型号码 260 元算出钱，材质行「夹胶玻璃缺密度 /
    #   YM17 单价=0」却被报成缺口 —— 假缺口）。
    bought_ok_pn = set()
    for p in parts:
        if _bought_priced_ok(p, mat_db):
            bought_ok_pn.add(str(p.get("part_no") or p.get("name") or ""))
    for p in parts:
        # 经 material_alias 归一到物料库 match_key（与解析/计价同一口径）。
        # 否则像 "Q235B"/"不锈钢" 这类 VLM 常见写法永远对不上物料库 key，
        # 明明库里有却报成「材料缺口」——这就是「匹配的物料都对应不上」的根因。
        mkey = _norm_mat(p.get("material", ""))
        if not mkey:
            # ★ 2026-11-09（用户口径：删除「材质为空」检测）——
            #   原口径把「图纸没标材质」整类报成缺口，与「材质缺失」重复且不可执行。
            #   真正缺采购单位 / 未与 ERP 对应的行，由下面两类新检测收口。
            continue
        _pref = str(p.get("part_no") or p.get("name", "?"))
        if _pref in bought_ok_pn:
            continue          # 已按型号码计价成功 → 材质行的价/密度缺口与它无关
        used_materials.setdefault(mkey, []).append(_pref)
    # ★ 2026-11-09（用户口径：删除「缺物料」检测）——
    #   原 missing_materials = {材质键: [部件…]}（材质在物料库 rows 里查不到）。
    #   该类语义模糊（「查不到」不是可执行动作），且与新的「采购单位为 0」重叠：
    #   材质查不到 → 取不到采购单位 → 采购单开不出来，由新类统一收口。
    #   注意 used_materials 仍要保留：missing_price / missing_density 靠它判定。

    used_procs = {}
    for p in parts:
        for proc, _ in proc_db.infer(p):
            used_procs.setdefault(proc, []).append(p.get("part_no") or p.get("name", "?"))
        # ★ 2026-10-20（need/own 循环重复致差集为空 bug）：infer 的返回值已按
        #   has_proc（库里已有）过滤（计价口径），只收它 → missing_processes
        #   对「模型读到但库里没有的工序」恒为空（差集为空）→ 界面/Excel 缺口表
        #   看不见、provision 不补、加工费静默记 0。必须补收**原始**工序
        #   （经 _norm_proc 归一到库标准名，与 drawing_gap_context 同口径）。
        for nm in _raw_procs_of(p):
            std = _norm_proc(nm)
            if std:
                used_procs.setdefault(std, []).append(p.get("part_no") or p.get("name", "?"))
    # 主辅表：工序须在具体路由(产品/部件)里有定价才算齐全
    missing_processes = {pr: sorted(set(ps)) for pr, ps in used_procs.items() if not proc_db.has_proc(pr)}

    # 单位换算缺口：采购单位 ≠ 用量单位 却查不到 factor。
    # 这是最危险的一类——静默按 1:1 计价会让报价差 1000 倍，所以必须显式报出来。
    missing_conversion, missing_length, missing_unit = {}, [], []
    for p in parts:
        pn = p.get("part_no") or p.get("name", "?")
        # ★ 2026-10-16：不参与几何量算的件（本级单位==父阶单位 / 外购挂产品下 / 外购无几何）
        #   按件或 1:1 计，不报「缺用量单位 / 缺长度 / 缺换算」——它们本就不用几何量算。
        if not p.get("_geom_participate", True):
            continue
        # ★ 2026-10-14d：make_leaf 外购分支已按【型号码】「元/个(根/盒…)」计价成功的
        #   （DIN1587 0.8元/个×8=6.4、LM6 1.2×6=7.2…）根本不走「材质→kg」换算。
        #   旧判定经 material_cost_detail 只按材质匹配 → 命中 304 元/kg → 误报
        #   「缺换算 个→kg」——计价成功的件被报成缺口（用户看到的假缺口）。
        if _bought_priced_ok(p, mat_db):
            continue
        if _norm_mat(p.get("material", "")) not in mat_cache:
            # 物料库都没有 → 用量单位只能靠图纸标注，否则真·未知
            if not norm_unit(p.get("usage_unit") or ""):
                missing_unit.append(pn)
            continue
        md = mat_db.material_cost_detail(p, _engine().part_usage_weight(p))
        if not md.get("usage_unit"):
            missing_unit.append(pn)
        if md["usage_unit"] != md["purchase_unit"] and md["factor"] is None:
            missing_conversion.setdefault(md["conv"], []).append(pn)
        # ★ 2026-10-16 用户口径：参与几何量算的只有【材料】—— 外购件按件/按采购形态
        #   计价，其用量问题由「外购材料缺规格/用量」「外购件缺件单价」两类收口，
        #   不在本类重复报（旧版只排除「外购且在库」，外购不在库仍会误入）。
        _is_bought = str(p.get("make_type") or "") == "外购"
        if md.get("usage") is None:
            if not _is_bought:
                missing_length.append(pn)
        else:
            # 用量算出来是 0（多半是规格串无法解析、或图纸没给用量）→ 自制件须进缺口，
            # 否则会被「材料费记 0」静默放过（替代原「缺轮廓」校验，轮廓识别已移除）
            # ★ 2026-10-16：规格判定改走 _effective_spec（图纸规格 → 物料库规格备注），
            #   库里有可信规格的件不再误报「算不出用量」。
            # ★ 2026-10-16b：闸门从 part["usage"] 改为 md["usage"] —— BOM 解析给每行都带了
            #   qty 口径的 usage(=1)，它与「千克/米口径的材料用量」不同量纲；HLBT15-A1-1
            #   即 p.usage=1（1 件）而 md.usage=0（算不出重量），旧闸门把这种「材料费静默
            #   记 0」漏成零告警。密度缺失的件已由 missing_density 单独收口，此处不重复报。
            _r = mat_db.rows.get(_norm_mat(p.get("material", ""))) or {}
            _density_missing = (str(_r.get("usage_unit") or "").lower() in ("kg", "t", "g")
                                and not _r.get("density"))
            if (not md.get("usage")
                    and md["usage_unit"] in ("kg", "t", "g", "m", "mm")
                    and parse_spec(_engine()._effective_spec(p) or "") is None
                    and not p.get("usage_locked")
                    and not _density_missing
                    and not _is_bought):
                missing_length.append(pn)

    # ★ 2026-10-14：外购件「无几何量算」按件计，但物料库没有「元/采购单位」单价、
    #   或没有 件→采购单位 换算 → 材料费静默记 0。旧版这类行（如 316L材料
    #   858.5x40x10，4 个产品各一行）页面行内⚠但缺口表/stats 完全看不见，
    #   违反「缺数据必须可见」铁律——与 make_leaf 外购分支同口径判定。
    missing_bought_price = {}
    missing_bought_spec = {}
    spec_bucket_pn = set()
    for p in parts:
        # ★ 2026-10-16：进入「外购缺件单价/规格」桶的条件 = 外购件且【不参与几何量算】
        #   （规则②直接挂产品下 或 规则③无真实几何）。旧判定 not no_geom_measurement(p)
        #   漏掉「直接挂产品下、带尺寸的外购件」——它们现在也按件计、同样可能缺件单价。
        if str(p.get("make_type") or "") != "外购" or p.get("_geom_participate", True):
            continue
        mkey = _norm_mat(p.get("material", ""))
        # ★ 2026-10-14b：与 make_leaf 同口径 —— 先试【型号码】（LM6套筒 / DIN7991-M6X12螺钉…），
        #   再退回材质牌号。否则缺口表只记材质牌号（316），AI 补价时拿不到「补哪个件」的信息。
        _bkey = _bought_match_key(p, mat_db.rows)
        _tried = []
        for _k in (_bkey, mkey):
            if _k and _k not in _tried:
                _tried.append(_k)
        _hit = False
        for _mk in _tried:
            r = mat_db.rows.get(_mk) or {}
            if not r:
                continue
            _pu = norm_unit(r.get("purchase_unit") or "") or "piece"
            _f = unit_db().factor(_mk, "piece", _pu)
            if (float(r.get("price") or 0.0) > 0 and _f
                    and (_UNIT_DIM.get(_pu) == "count" or _UNIT_DIM.get(_pu) is None)):
                _hit = True
                break
        if _hit:
            continue
        # 都没命中 → 记缺口。**键带上名称/规格**，AI 补价时才知道补的是哪个件
        # （只记 "316" 会让 AI 无从下手：316 是材质，不是可采购的标准件）。
        # ★ 2026-10-14d：材质本身在库且是重量/长度计价（316L 26元/kg）→ 缺的不是
        #   「单价/换算」，是【规格/用量】（重量算不出，如 spec 为空的 RAW-316L-D3/D6/D8）。
        #   分开报，别让用户去基础数据补一个已经存在的单价。
        _mrow = mat_db.rows.get(mkey) or {}
        _pu2 = norm_unit(_mrow.get("purchase_unit") or "")
        _item = "%s|%s|%s" % (p.get("name") or "", p.get("spec") or "", p.get("part_no") or "")
        if (mkey in mat_db.rows and float(_mrow.get("price") or 0) > 0
                and _pu2 in ("kg", "t", "g", "m", "mm")):
            missing_bought_spec.setdefault(mkey, []).append(_item)
            # ★ 2026-10-14d：这些件的根因是【缺规格】——规格补上重量就能算，
            #   「缺换算 个→kg」会随之消失。从换算缺口里摘掉，同一件事别报两行。
            _spec_pn = str(p.get("part_no") or p.get("name") or "")
            if _spec_pn:
                spec_bucket_pn.add(_spec_pn)
        else:
            # ★ 2026-10-16b：兜底用【描述名】而非占位材质"外购件"。
            #   旧逻辑 _gk = _bkey or mkey or name：外购件 material 被强制成"外购件"(占位串)，
            #   无型号代码时 _bkey="" → _gk 塌成"外购件" → AI 拿不到件身份 → 补不到价 →
            #   标准件（如「内六角半圆头螺丝」）永远写不进 material_master、计价恒 0。
            #   改为 型号码 > 描述名 > 材质牌号：描述名是图上写着的真实身份，AI 能据此补件单价，
            #   写回的 match_key=描述名 又能被 _bought_match_candidates(name) 在计价时精确命中。
            _gk = _bkey or (p.get("name") or "").strip() or mkey or "?"
            missing_bought_price.setdefault(_gk, []).append(_item)

    # 价格/密度缺口：物料已在库，但单价=0 或（重量类）密度缺失 → 必须报警。
    # 否则会「静默按 0 计价」：报价被低估，且缺口表完全看不见（最隐蔽的一类事故）。
    missing_price, missing_density = {}, {}
    for m, ps in used_materials.items():
        if m not in mat_cache:
            continue
        r = mat_db.rows.get(m, {})
        if float(r.get("price") or 0.0) <= 0:
            missing_price[m] = sorted(set(ps))
        uu = str(r.get("usage_unit") or r.get("price_unit") or "").lower()
        if uu in ("kg", "t", "g") and not r.get("density"):
            missing_density[m] = sorted(set(ps))

    # ★ 2026-10-14d：根因是「缺规格」的件（已进 missing_bought_spec）不再重复
    #   出现在换算缺口里 —— 规格补上后这两类会同时消失，报两行只会让用户困惑。
    for _ck in list(missing_conversion.keys()):
        _rest = [x for x in missing_conversion[_ck] if str(x) not in spec_bucket_pn]
        if _rest:
            missing_conversion[_ck] = _rest
        else:
            del missing_conversion[_ck]

    # ★ 2026-10-23（方案2·缺失即人工确认）：构件类型 / 图号 缺失 → 上红行待人工确认。
    #   part_type 已由 biz_part_type.split_part_fields 从名称反推（门扇/套板/套线/五金…），
    #   此处只收「连名称都反推不出类型」的件；drawing_no 收「图号/件号空白」的件。
    #   装配件/产品行不是叶子部件，不参与；已在材质缺口里报过的件仍照常列出（两类口径不同）。
    missing_part_type, missing_drawing_no = [], []
    for p in parts:
        if str(p.get("make_type") or "") in ("部件", "产品"):
            continue
        nm = p.get("part_no") or p.get("name") or ""
        if not nm:
            continue
        if not _norm(p.get("part_type")):
            missing_part_type.append(str(nm))
        if not _norm(p.get("drawing_no")):
            missing_drawing_no.append(str(nm))
    missing_part_type = sorted(set(missing_part_type))
    missing_drawing_no = sorted(set(missing_drawing_no))

    # ★ 2026-11-02（放开明细清单铁律的配套闸门）：图纸没标数量、程序按 1 兜底的件 → 上红行。
    #   来源：无明细清单的框架图/装配示意图改从「球标 + 截面表」取部件行，模型按新口径
    #   「图上没写数量就省略 qty」（见 common/vlm_prompt_bits.SECOND_SOURCE_RULE），
    #   _normalize_vlm_part 仍兜 1 保持金额口径不变，但打上 qty_unmarked 标记。
    #   不标出来 = 静默按 1 件报价（25 根立柱按 1 根算），属「缺数据必须可见」红线。
    missing_qty_unmarked = sorted({str(p.get("part_no") or p.get("name") or "")
                                   for p in parts
                                   if p.get("qty_unmarked")
                                   and str(p.get("make_type") or "") not in ("部件", "产品")
                                   and (p.get("part_no") or p.get("name"))})

    # ★ 2026-11-09（用户口径：缺口检测换口径）——
    #   删除「缺物料」「材质为空」两类后，新增两类**可执行**检测：
    #   ① missing_purchase_unit：采购单位为 0/缺失 —— 这行要采购却没有采购单位，
    #      采购单开不出来（材料费恒 0），必须显式报出来。
    #   ② missing_erp_code：未与 ERP 对应 —— 物料在 ERP 货品档案里查不到，
    #      推 ERP 时会被打回，属于必须提前暴露的缺口。
    #   口径统一取「要采购的行」= 派生材料行 + 外购件（自制部件行不算，它不是采购对象）。
    _purchase_rows = [p for p in parts if _is_purchase_row(p)]

    missing_purchase_unit = []
    for p in _purchase_rows:
        _pn = str(p.get("part_no") or p.get("name") or "")
        if not _pn:
            continue
        _mkey = _norm_mat(p.get("material") or "")
        _mrow = (mat_db.rows.get(_mkey) or {}) if _mkey else {}
        # 采购单位取值：部件行自身优先（reconcile 后已对齐物料库），回落物料库行。
        _pu = str(p.get("purchase_unit") or _mrow.get("purchase_unit") or "").strip()
        if _pu in ("", "0", "0.0", "-", "None", "null"):
            missing_purchase_unit.append(_pn)
        elif not norm_unit(_pu):
            # 采购单位写了但单位表里认不出来 → 同样开不出采购单
            missing_purchase_unit.append(_pn)

    missing_erp_code = {}
    _eidx = _erp_goods_index()
    _ecodes = _eidx.get("codes") or set()
    _enames = _eidx.get("names") or set()
    # ERP 档案索引不可用（表不存在/未同步/连不上）→ 跳过该检测，绝不误报。
    erp_goods_available = bool(_ecodes or _enames)
    if erp_goods_available:
        for p in _purchase_rows:
            _pn = str(p.get("part_no") or p.get("name") or "")
            if not _pn:
                continue
            if str(p.get("erp_material_code") or "").strip():
                continue                      # 本行已回填 ERP 编号
            _mkey = _norm_mat(p.get("material") or "")
            _mrow = (mat_db.rows.get(_mkey) or {}) if _mkey else {}
            if str(_mrow.get("erp_goods_code") or "").strip():
                continue                      # 物料库行已回填 ERP 编码
            try:
                _bkey = _bought_match_key(p, mat_db.rows)
            except Exception:                                  # noqa: BLE001
                _bkey = ""
            # ★ 2026-11-09：ERP 对应只能按**物料键/型号码/库行名**判，
            #   不能拿部件名（"封边条""柜体"…）去撞 ERP 货品名 —— 那是两类东西，
            #   撞上了会掩盖「这行压根没有物料键」的真实缺口。
            _cands = []
            if _mkey:
                _cands.append(_mkey)
                _mn = str(_mrow.get("name") or "").strip()
                if _mn:
                    _cands.append(_mn)
            if _bkey:
                _cands.append(_bkey)
            _hit = False
            for _k in _cands:
                if _k and (_k in _ecodes or _k in _enames):
                    _hit = True
                    break
            if _hit:
                continue
            # 没有任何可用物料键（材质空 + 无型号码）→ 必然未与 ERP 对应
            missing_erp_code.setdefault(
                _mkey or _bkey or str(p.get("name") or "").strip() or _pn, []).append(_pn)

    # ★ 2026-11-25（用户实报「工序那也没法修改价格 / 没有缺口可以补」）：
    #   ① 工序未定价：工序在路由库里**存在**（has_proc 为真）但单价 ≤ 0 → 加工费静默记 0。
    #      旧口径只报「库里根本没有这道工序」(missing_processes)，于是「有工序、价是 0」
    #      这一类永远上不了缺口表 —— 界面显示「缺口 0」，表格里却大片 ¥0.00 加工费。
    missing_proc_price = {pr: sorted(set(ps)) for pr, ps in used_procs.items()
                          if proc_db.has_proc(pr) and float(proc_db.price_of(pr) or 0) <= 0}
    #   ② 行类型待确认：五金/其他类的外购件却挂着本厂「投料/组装」工序 —— 这类件买回来
    #      就是成品，带本厂工序说明行身份被当成了部件（加工费凭空冒出来）。
    mis_type_buy_proc = {}
    for p in parts:
        if str(p.get("make_type") or "") != "外购":
            continue
        if (str(p.get("category") or "").strip() not in ("其他", "五金")
                and str(p.get("part_type") or "").strip() != "五金"):
            continue
        _bad = sorted({str(x).strip() for x in (p.get("processes") or [])
                       if str(x).strip() in ("投料", "组装")})
        if _bad:
            mis_type_buy_proc.setdefault("、".join(_bad), []).append(
                str(p.get("part_no") or p.get("name") or ""))

    # ★ 2026-11-10：以下缺口类型用户要求不再检查（置空，保留 key 防下游 KeyError）：
    #   missing_price / missing_density / missing_conversion / missing_bought_price /
    #   missing_bought_spec / missing_unit / missing_purchase_unit
    return {"missing_processes": missing_processes,
            "missing_bought_price": {},
            "missing_bought_spec": {},
            "missing_unit": [],
            "missing_conversion": {},
            "missing_length": sorted(set(missing_length)),
            "missing_price": {}, "missing_density": {},
            "missing_purchase_unit": [],
            # ★ 2026-11-09：未与 ERP 对应（ERP 货品档案里查不到，推 ERP 会被打回）
            "missing_erp_code": {k: sorted(set(v)) for k, v in missing_erp_code.items()},
            # ★ 2026-11-25：工序在库但单价为 0（加工费记 0）/ 外购件被当部件（带本厂工序）
            "missing_proc_price": {k: sorted(set(v)) for k, v in missing_proc_price.items()},
            "mis_type_buy_proc": {k: sorted(set(v)) for k, v in mis_type_buy_proc.items()},
            "erp_goods_available": erp_goods_available,
            # ★ 2026-10-23（方案2·缺失即人工确认）：构件类型 / 图号 缺失 → 上红行待人工确认。
            #   part_type 已由 biz_part_type.split_part_fields 从名称反推（门扇/套板/套线…），
            #   此处只收「连名称都反推不出类型」的件；drawing_no 收「图号/件号空白」的件。
            "missing_part_type": missing_part_type,
            "missing_drawing_no": missing_drawing_no,
            # ★ 2026-11-02：图纸未标数量、暂按 1 件计的件清单（界面/Excel 同口径上红行）
            "missing_qty_unmarked": missing_qty_unmarked,
            "completeness": bom_completeness_check(parts)}


def bom_completeness_check(parts):
    """家具 CAD BOM 完整度 / 复核清单（解析七段法 ④）。

    对照拆单常识，检查解析结果是否：漏五金、层级偏平、板件缺封边/纹理、左右镜像未分、缺产品行。
    纯启发式、不查库、不改 parts；返回 {"ok": bool, "warnings": [...], "skipped": str|None}。

    ⚠ 只对**家具图纸**报警：检测到板件（make_type=自制 或 category 含『板』）或
    柜体/门/抽屉/衣通/床头柜/衣柜/餐桌 等部件关键词才检查；型钢/机械图自动跳过，避免噪音。
    """
    names = " ".join(str(p.get("name") or "") for p in parts)
    boards = [p for p in parts
              if (p.get("make_type") == "自制") or ("板" in (p.get("category") or ""))]
    hardwares = [p for p in parts if (p.get("category") or "") == "五金"]
    levels = {str(p.get("level")) for p in parts if p.get("level") is not None}

    furniture_kw = ("柜", "门", "抽屉", "衣通", "床头柜", "衣柜", "餐桌", "层板",
                    "侧板", "沙发", "床", "架", "椅", "桌", "脚架", "折叠", "屉")
    # 家具 BOM 通常同时含 自制件(板件/型钢框架) 与 外购五金；两者都有 ⇒ 视为家具
    # （如 001(1).dwg 折叠床架：16 自制型钢 + 13 外购五金，无板件但仍是家具图，不能当型钢/机械图跳过）。
    has_self = any(p.get("make_type") == "自制" for p in parts)
    has_buy = any(p.get("make_type") == "外购" for p in parts)
    is_furniture = bool(boards) or any(k in names for k in furniture_kw) or (has_self and has_buy)
    if not is_furniture:
        return {"ok": True, "warnings": [],
                "skipped": "非家具图纸（无板件/部件关键词/自制+外购组合），跳过完整度检查"}

    warnings = []

    # 1. 漏五金：有板件/柜体类却没有任何五金行
    if boards and not hardwares:
        warnings.append("缺少五金类部件：检测到板件/柜体但没有任何 五金 行"
                        "（铰链/滑轨/拉手/三合一/木榫/层板托 等），拆单可能漏五金。")

    # 2. 层级偏平：没有 level=1 部件行，也没部件关键词
    has_assembly_kw = any(k in names for k in ("柜体", "门", "抽屉", "衣通", "脚架",
                                               "层板", "侧板", "顶板", "底板", "背板"))
    if ("1" not in levels) and not has_assembly_kw:
        warnings.append("层级可能偏平：没有 level=1 部件行，也没有柜体/门/抽屉/衣通等部件关键词；"
                        "确认是否已按 产品→上层部件→子部件 拆开。")

    # 3. 缺产品行
    if "0" not in levels:
        warnings.append("缺少产品行（level=0）：建议补一行产品（如 两门衣柜）作为 BOM 根。")

    # 4. 板件缺封边
    boards_no_edge = [str(p.get("name") or p.get("part_no") or "?")
                     for p in boards
                     if not (p.get("edge") or ("封边" in (p.get("processes") or [])))]
    if boards_no_edge:
        warnings.append(f"板件缺封边信息（{len(boards_no_edge)} 块未标注封边/封边工序）："
                        "外露边需封边，确认是否已处理。")

    # 5. 板件缺纹理
    boards_no_tex = [str(p.get("name") or p.get("part_no") or "?")
                    for p in boards if not p.get("texture")]
    if boards_no_tex:
        warnings.append(f"板件缺纹理方向（{len(boards_no_tex)} 块）："
                        "纹理按可见面定（↑竖向/→横向），确认是否已标注。")

    # 6. 左右镜像未分
    mirror_hint = any(k in names for k in ("左", "右", "LEFT", "RIGHT", "左门", "右门", "左板", "右板"))
    if boards and not mirror_hint:
        warnings.append("未检测到左右镜像标记（左/右/LEFT/RIGHT）："
                        "侧板/门板/抽屉通常分左右且孔位镜像，确认是否已区分。")

    return {"ok": not warnings, "warnings": warnings, "skipped": None}


def drawing_ctx(key):
    """某张图纸实际用到的物料 / 工序 / 单位清单 —— 供「按文件名过滤」与 /api/drawing-context 复用。"""
    rec = _engine().db_load_parse(key) or {}
    parts = rec.get("parts") or []
    ctx = {"materials": [], "processes": [], "units": []}
    try:
        gap = _engine().drawing_gap_context(parts, owner_code=key, owner_type="drawing",
                                            strict=True)
        ctx["materials"] = list(gap.get("materials") or [])
        ctx["processes"] = list(gap.get("processes") or [])
    except Exception as e:                                        # noqa: BLE001
        ctx["error"] = f"{type(e).__name__}: {e}"
    units = {str(p.get("usage_unit") or "").strip() for p in parts}
    units |= {str(p.get("purchase_unit") or "").strip() for p in parts}
    ctx["units"] = sorted(u for u in units if u)
    return ctx


# ==========================================================================
# 记录页「缺口 / 订单号 / 价目表」展示数据装配
# （2026-10-15 阶段二 步21：自 backend/web_api._record_gaps 下沉；零行为变更）
# ==========================================================================
# 门面注入：工序价目表。web_api 侧壳调用时传入其 `_proc_price_map` 转发壳
# （该壳会先做 `biz_cost_quote.m = m`），故本模块不必自己去触引擎；
# 惰性兜底仅用于诊断脚本 / 独立运行。
proc_price_map = None


def _price_map():
    """取工序价目表：优先用注入的门面；未注入则直连兄弟 biz（诊断兜底）。"""
    global proc_price_map
    if proc_price_map is None:
        from business_logic.biz_cost_quote import proc_price_map as _p
        proc_price_map = _p
    return proc_price_map()


def record_gaps(key, parts):
    """记录页要展示的：缺口清单 / 订单号 / 工序价目表。

    返回 (gap_materials, gap_processes, gap_rows, n_gaps, order_no, proc_prices)。
    """
    # 数据缺口
    gap_m, gap_p = [], []
    try:
        ctx = drawing_gap_context(parts) if parts else {}
        gap_m = ctx.get("materials") or []
        gap_p = ctx.get("processes") or []
    except Exception:                                        # noqa: BLE001
        pass
    # ★ 2026-10-14b：只把「基础数据里真的查不到 / 没价」的列为缺口。
    #   旧口径把「图纸用到的全部物料 / 工序」一股脑标红成缺口 —— 物料库里已有单价的
    #   10 个物料、单价共用库(product:*)里已有价的 7 道工序全被误报成缺口，
    #   用户看到一片红以为「缺物料和没单价」没解决。
    #   判定：物料看 material_master（不在库或 price<=0）；工序看共用价目表（单价<=0）。
    #   全量清单仍由 drawing_gap_context 供「工艺路线缺口插入」使用，不受这里影响。
    try:
        _mdb = _engine().material_db()
        gap_m = [x for x in gap_m
                 if x not in _mdb.rows
                 or float((_mdb.rows.get(x) or {}).get("price") or 0) <= 0]
    except Exception:                                        # noqa: BLE001
        pass
    try:
        _pp = _price_map()
        gap_p = [x for x in gap_p
                 if float((_pp.get(_engine()._norm_proc(x)) or _pp.get(x) or {}).get("price") or 0) <= 0]
    except Exception:                                        # noqa: BLE001
        pass
    # ★ 2026-10-14：stats.gaps 改数 check_data_gaps 的【真实缺失项】，与 Excel「数据缺口」
    #   表同口径（导出用的就是它）。旧口径 len(gap_m)+len(gap_p) 数的是「图纸涉及的材料+
    #   工序数」(10+8=18)，页面显「缺口 18」而 Excel 缺口表只 1 行，两边对不上。
    # ★ 2026-10-14c：缺口条数改由 data_gaps_view 统一给 —— 与 Excel「数据缺口」表
    #   逐行同源（旧写法在这里另数一遍 9 类，界面卡片只显示 2 类 ⇒ 界面「无缺口」
    #   而 Excel「有缺口」，实测 A项目图纸-V3：界面 0 条、Excel 4 条）。
    gap_rows, n_gaps = [], 0
    try:
        if parts:
            _gv = _engine().data_gaps_view(parts) or {}
            gap_rows = _gv.get("rows") or []
            n_gaps = int(_gv.get("n") or len(gap_rows))
    except Exception:                                        # noqa: BLE001
        gap_rows, n_gaps = [], 0
    # 订单号（2026-10-14）：解析期从图纸标题栏提取一次，界面挂在项目顶阶名称后面
    try:
        order_no = _engine().load_drawing_order_no(key)
    except Exception:                                        # noqa: BLE001
        order_no = ""
    # 工序价目表（界面「工序独立成行」要显示每道工序的单价/工时）
    proc_prices = {}
    try:
        proc_prices = _price_map()
    except Exception:                                        # noqa: BLE001
        pass
    return gap_m, gap_p, gap_rows, n_gaps, order_no, proc_prices
