# -*- coding: utf-8 -*-
"""biz_erp_sort_save —— 往数夫「新增类别」（SortData_Inter 写型 action）发类别资料。

为什么要这个模块
----------------
ERP 复核页此前只能「读」类别（goods_sort 由 COPM_GoodsAllSortMst 单向同步），
BOM 行判不出类别时没有出口：新类别得人去 ERP 里手工建。数夫提供了类别资料保存
action `SortData_Inter`，本模块把「建类别」这一步接进程序 —— 分析 BOM → 生成
待建类别 → 发 ERP → 回读同步 → 把类别编号绑回 BOM 行。

2026-11-04 实测契约（Postman 直连客户数夫，不是文档抄的）
---------------------------------------------------------
    POST {base_url}/sfapi/action?code=SortData_Inter
    请求体 {"DataId":"<32位hex>", "Datas":{"TbMst":[{7 个 f* 字段}, ...]},
            "SyncDate":"2026-11-04 10:00:00"}

    ① 地址/账号与取号、取数**同一台同一套**（erp_api.base_url + Basic Auth），
       只有路径不同 → 本模块只覆盖 path，不新增任何凭证配置；
    ② HTTP **恒 200**，成败看 body 的 Succeed / Status / ErrorMessage；
    ③ 实测成功返回 {"Succeed": true, "Status": 200, "ErrorMessage": ""}
       —— Succeed 是**布尔**、Status 是**数字**，与文档写的 "1"/"404" 字符串不同，
       所以判定必须三种写法都认（布尔 / 数字 / "1"/"true" 字符串）；
    ④ 必填只有三项：fGoodsType（1 产品 / 2 材料 / 3 部件）、fSortCode、fSortName；
       fSortEName / fPSortCode / fQuickQuery / fIfOrdPoolCtr 可空。
       报文仍**七个键全给**（缺值填空串）—— 与 biz_erp_autocode 的教训一致：
       数夫按列名取值，少一个键可能报「列名 xxx 无效」。
    ⑤ 父级 fPSortCode **不能填大类根**：填 "Rm Sort" 会被整批打回
       「数据验证异常,父级分类代号无效(Rm Sort,…)」；留空则由接口按 fGoodsType
       自动挂到该类型的根上（实测 024 方管 回读父级就是 Rm Sort）。见 norm_item。

★「不猜类别」红线在这里同样生效（用户口径，见 biz_erp_autocode.resolve_sort_code）：
  判不出的行宁可列出来让人挑，也绝不编一个类别编号发过去。本模块新增类别时
  只做两件有出处的事：类别名取自行自身声明的材质/构件类型/品名，父级挂在
  该货品类型的大类根（材料→Rm Sort、部件→Pt Sort、产品→Fg Sort）下，
  代号按客户既有写法「沿用父级前缀 + 流水」生成，且**已在 goods_sort 里的代号绝不重发**。

用法
----
    from business_logic import biz_erp_sort_save as ss

    plan = ss.plan_categories(rows)              # 分析：哪些能绑、哪些要建、哪些判不出
    r = ss.post_save(plan["create"], dry_run=True)   # 只组包看报文，不打 ERP
    r = ss.post_save(plan["create"])                  # 真发
"""
from __future__ import annotations

import datetime as dt
import re
import uuid

# 写型 action 路径（只有路径，不含任何地址/凭证；配置里没写 path 时用它兜底）
_DEFAULT_PATH = "/sfapi/action?code=SortData_Inter"

# TbMst 报文键：顺序严格对齐接口文档，缺值一律填空串（七个键必须全部出现）
TBMS_KEYS = ("fGoodsType", "fSortCode", "fSortName", "fSortEName",
             "fPSortCode", "fQuickQuery", "fIfOrdPoolCtr")

# 货品类型：接口文档只承认 1/2/3 三类（本地 goods_sort 实测还有 4/5/6/A/D/空，
# 那些是 ERP 自己的树，本模块不往那些类型上新建 —— 宁可不发）
GOODS_TYPES = {"1": "产品", "2": "材料", "3": "部件"}

# 大类根代号（2026-11-04 直连客户库实测的树顶）：新建类别找不到父级时挂这里
TYPE_ROOTS = {"1": "Fg Sort", "2": "Rm Sort", "3": "Pt Sort"}

# 上面这三个根**不能当 fPSortCode 发**（数夫只认「留空 = 挂该货品类型的根」），
# 出报文时按小写比对这些值 → 见 norm_item
_ROOT_CODES = {v.lower() for v in TYPE_ROOTS.values()}

# 代号流水扫描上限（防止宽度用尽后无限找）
_MAX_SCAN = 999


def _s(v):
    return "" if v is None else str(v).strip()


def _is_auto_material(row):
    """这行是不是「程序自动派生」的材料行（封边条/基材/油漆）—— 这种行存不住编号。

    判据与落库时剥离派生行用的是同一条（biz_selfmat_clean._is_auto_row），
    两边口径必须一致，否则「分析说能绑、存库时被剥掉」就会静默丢绑定。
    """
    r = row or {}
    try:
        from business_logic.biz_selfmat_clean import _is_auto_row
        return bool(_is_auto_row(r))
    except Exception:                                             # noqa: BLE001
        pass
    return (_s(r.get("category")) == "材料" and bool(r.get("_selfmat"))
            and not r.get("_manually_hosted") and not r.get("_from_template"))


# ---------------------------------------------------------------- 配置
def sort_save_cfg():
    """类别保存 action 接口配置（erp_api_sort_save）；同机同账号时继承 erp_api。

    地址/账号只在 config_app.json（或 CAD_BOM_ERP_API_* 环境变量）里配，代码不硬编码。
    erp_api_sort_save 里**留空的字段一律不覆盖** erp_api（同一台数夫、同一套账号），
    只有真填了值才生效 —— 配置表单里那三个空字段不能把继承来的地址冲掉。
    但 path 反过来：**永远不继承** erp_api 的 path（那是取号/读数用的 action），
    没填就用本模块的 SortData_Inter，否则报文会发到别的 action 上去。
    读取失败返回 {}，由调用方翻译成人话，不抛。
    """
    try:
        from common.app_config import (erp_api_settings_dict,
                                       erp_api_sort_save_settings_dict)
        base = erp_api_settings_dict() or {}
        own = erp_api_sort_save_settings_dict() or {}
    except Exception:                                             # noqa: BLE001
        try:
            from common.app_config import erp_api_settings_dict
            base = erp_api_settings_dict() or {}
        except Exception:                                         # noqa: BLE001
            return {}
        own = {}
    cfg = dict(base)
    for k, v in own.items():
        if k == "path":
            continue                     # 路径**绝不继承**：erp_api 的 path 指向取号/读数那个 action
        if v in (None, "") and k in cfg:
            continue                     # 留空 = 继承
        cfg[k] = v
    cfg["path"] = _s(own.get("path")) or _DEFAULT_PATH
    try:
        from common import app_config as _ac2
        if not _ac2.api_section_enabled("erp_api_sort_save"):
            cfg["base_url"] = ""
            cfg["__api_disabled__"] = "接口已禁用：erp_api_sort_save"
    except Exception:                                             # noqa: BLE001
        pass
    return cfg


# ---------------------------------------------------------------- 代号生成
def _norm_code(c):
    return _s(c).lower()


def _digit_children_width(codes, prefix):
    """看父级现有子代号的实际写法：都带父级前缀且长度一致 → 返回那个长度（继承宽度）。

    客户库里 020/540 用的是「父级+3 位」（020001…），011 用的是「父级+1 位」（0111…），
    只按 +2 会造出同父不同宽的混排。这里跟着现有子级走，一代号规则以父级为准。
    """
    kids = [c for c in codes if prefix and c.startswith(prefix)]
    if not kids:
        return 0
    widths = {len(c) for c in kids}
    if len(widths) != 1:
        return 0
    w = widths.pop()
    if w <= len(prefix):
        return 0
    return w


def next_sort_code(parent_code, existing_rows, used=None):
    """给 parent_code 生成下一个子类别代号，返回 (code, note)。

    规则（用户 2026-11-04 选定：沿用父级前缀 + 流水，根级按现有子级宽度）：
      · 父级代号本身是纯数字（如 001 板材类）→ 前缀沿用，宽度 = 父级 + 2 位，
        父级下现有子级若是别的宽度（020→020001 是 +3）则跟着现有写法走；
      · 父级是字母根（Rm Sort / Pt Sort / Fg Sort）→ 不带前缀，宽度取该父级下
        子代号的众数（材料根实测 3 位），没有子级时默认 3 位；
      · 取号用「最小空号」而不是「最大 +1」：材料根最大是 540（外协通用），
        按 +1 会得到 541 混进外协号段，而 024 才是真空着的那格。
    宽度用尽/找不到空号 → ("", note)，调用方据此不发包（绝不硬凑一个号）。
    """
    parent = _s(parent_code)
    rows = existing_rows or []
    codes_all = {_norm_code(r.get("fsortcode")) for r in rows if _s(r.get("fsortcode"))}
    if used:
        codes_all |= {_norm_code(c) for c in used if _s(c)}
    # ★ 2026-11-05：被合并掉的旧代号（043/047）在本地类别表里已经删了，但 **ERP 端还在**。
    #   取号只看本地就会算出 043，发过去直接覆盖掉那边的「停用」标记 → 旧号也必须占坑。
    try:
        from business_logic.biz_goods_sort_merge import merge_map as _merge_map
        codes_all |= {_norm_code(c) for c in _merge_map().keys() if _s(c)}
    except Exception:                                             # noqa: BLE001
        pass
    kids = [_s(r.get("fsortcode")) for r in rows
            if _norm_code(r.get("fpsortcode")) == parent.lower() and _s(r.get("fsortcode"))]

    prefix = parent if parent.isdigit() else ""
    if prefix:
        width = _digit_children_width(kids, prefix) or (len(prefix) + 2)
    elif kids:
        lens = [len(k) for k in kids]
        width = max(set(lens), key=lens.count)
    else:
        width = 3
    seq_len = width - len(prefix)
    if seq_len <= 0:
        return "", "父级 %s 的子代号宽度(%d)不比父级长，无法再加流水" % (parent, width)

    taken = {c for c in codes_all if len(c) == width}
    for i in range(1, min(_MAX_SCAN, 10 ** seq_len - 1) + 1):
        cand = "%s%0*d" % (prefix, seq_len, i)
        if cand.lower() not in taken:
            return cand, ""
    return "", "父级 %s 下 %d 位流水已用满，请先在 ERP 清理或换父级" % (parent, width)


# ---------------------------------------------------------------- 组报文
def norm_item(item):
    """任意来源的类别行 → TbMst 行（七键齐全 + 类型规范化）。纯函数，不碰网络。

    ★ 2026-11-04 实测：父级填大类根（Rm Sort/Pt Sort/Fg Sort）会被数夫打回
      「数据验证异常,父级分类代号无效(Rm Sort,…)」，整批一条都不建（全或无）；
      父级**留空**则接口按 fGoodsType 自己挂到该类型的根上（回读 024 方管
      的父级就是 Rm Sort）。所以本地清单里父级照旧显示 Rm Sort（给人看挂哪儿），
      出报文时把这三个根擦成空串。数字父级（001 板材类）原样传。
    """
    d = {str(k).strip().lower(): v for k, v in (item or {}).items()}
    gtype = _s(d.get("fgoodstype") or d.get("goods_type") or d.get("type")).upper()
    if gtype.endswith(".0"):
        gtype = gtype[:-2]
    parent = _s(d.get("fpsortcode") or d.get("p_sort_code") or d.get("parent"))
    if parent.lower() in _ROOT_CODES:
        parent = ""
    return {
        "fGoodsType": gtype,
        "fSortCode": _s(d.get("fsortcode") or d.get("sort_code") or d.get("code")),
        "fSortName": _s(d.get("fsortname") or d.get("sort_name") or d.get("name")),
        "fSortEName": _s(d.get("fsortenname") or d.get("sort_ename") or d.get("ename")),
        "fPSortCode": parent,
        "fQuickQuery": _s(d.get("fquickquery") or d.get("quick_query")),
        "fIfOrdPoolCtr": _s(d.get("fifordpoolctr") or d.get("if_ord_pool_ctr")),
    }


def validate_items(items, index=None):
    """发之前的保守闸门：必填齐全 / 类型合法 / 代号不重发 / 父级存在。

    返回 (send, skip)：send 是可发的 TbMst 行，skip 是 [{item, reason}]（不发包）。
    「已存在于 goods_sort」算 skip —— 类别已经建过就不要再发一次（数夫按代号判重，
    重发要么覆盖别人的名字、要么报错，两种都不是用户想要的）。
    """
    idx = index if index is not None else _read_sort_index()
    known = idx.get("code2name") or {}
    send, skip, seen = [], [], set()
    for it in (items or []):
        row = norm_item(it)
        if not row["fSortCode"]:
            skip.append({"item": row, "reason": "缺类别代号 fSortCode"}); continue
        if not row["fSortName"]:
            skip.append({"item": row, "reason": "缺类别名称 fSortName"}); continue
        if row["fGoodsType"] not in GOODS_TYPES:
            skip.append({"item": row,
                         "reason": "货品类型 %r 不是 1 产品/2 材料/3 部件，不敢发"
                                   % row["fGoodsType"]}); continue
        k = row["fSortCode"].lower()
        if k in seen:
            skip.append({"item": row, "reason": "本批内代号重复，已按第一条发"}); continue
        if k in known:
            skip.append({"item": row,
                         "reason": "类别代号 %s（%s）ERP 已存在，无需新建"
                                   % (row["fSortCode"], known.get(row["fSortCode"], ""))})
            continue
        seen.add(k)
        send.append(row)
    return send, skip


def build_save_payload(items):
    """TbMst 数组 → SortData_Inter 报文（DataId 每次新生成，SyncDate 取当前时间）。"""
    return {
        "DataId": uuid.uuid4().hex,
        "Datas": {"TbMst": [norm_item(i) for i in (items or [])]},
        "SyncDate": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


# ---------------------------------------------------------------- 分析 BOM 类别
def _looks_like_name(nm):
    """类别名质量闸门：只有「像一个中文类别名」才拿去 ERP 建类别。

    为什么要拦：BOM 的「材质」列里混着 ERP 物料编码与规格串（实测见过
    3500200010 / EDGE_3D / SW18 / 0.8*18暖白 / 3510100254）。这些拿去当类别名，
    等于往客户 ERP 的类别树里倒垃圾，删都比建麻烦。判据（全中才放行）：
      · 含中文（纯字母数字的一律当编码）；
      · 不含 6 位以上连续数字（物料编码形态）；
      · 不含 * / × / x 尺寸分隔与小数点（规格串形态，如 0.8*18暖白）；
      · 长度 2~20，且没有残留括号（括号里都是 (ROW20)/（外购） 这类行号与来源标记）。
    """
    nm = _s(nm)
    if not (2 <= len(nm) <= 20):
        return False
    if not any(0x4E00 <= ord(ch) <= 0x9FFF for ch in nm):
        return False
    if re.search(r"\d{6,}", nm):
        return False
    if any(ch in nm for ch in ("*", "×", ".", "(", "（", "[", "【")):
        return False
    if re.search(r"\d+x", nm, re.I):
        return False
    return True


def _clean_cat_name(v):
    """把「（外购）」「(ROW20)」这类尾巴去掉，只留类别本体名。"""
    s = _s(v)
    s = re.sub(r"[（(][^（）()]*[)）]", "", s)
    return s.strip(" -/、,，")


# ---------------------------------------------------------------- 类别名词表闸门
# 2026-11-04 用户口径：新建类别**只放行材质/工艺词**，其余一律进人工清单。
# 为什么光有 _looks_like_name 不够：全量 23 张图实测 114 个待建名字里，33 个是
# 图纸页名（前夹板下料图/立柱板下料图）、部件名（内六角沉头螺钉/套筒/丝杆）、
# 单件规格（双板立柱-阳角/双面双排A柱）、工程专名（配饰屋手镯盘/A8 展示组件）。
# 这些名字「有出处」但出处不等于「这是类别名」；数夫没有删除类别的接口，
# 发进去就永久留在客户类别树里 —— 宁可少建，等人来挑。
_NAME_MAX_LEN = 12

_NAME_JUNK = (
    (re.compile(r"下料图|展开图|大样图|装配图|安装图|明细表"), "图纸页名"),
    (re.compile(r"阳角|阴角|双面|单面|双排|见光"), "单件规格说法"),
    (re.compile(r"配饰屋|建发|展示组件|手镯盘|卡槽盘"), "工程或产品专名"),
    (re.compile(r"左右各一|各一|若干个"), "带数量说法"),
    (re.compile(r"同上|同左|同柜体|同柜身|参见|见附图"), "引用/同上说法"),
    (re.compile(r"[，,；;。]"), "一句话"),
    (re.compile(r"\d+\s*$"), "编号序号"),
)


def _vocab(kind):
    """取基础数据页「词表」里的词：material 材质 / surface 表面工艺 / type 构件类型。

    词表本身可编辑（基础数据页 → 工艺规则 → 词表），所以这里不另立一套词 ——
    加词 = 下一批自动放行，用户不用等改代码。取不到就返回空表（全部进人工）。
    """
    try:
        from business_logic import biz_part_type as pt
        fn = {"material": getattr(pt, "material_words", None),
              "surface": getattr(pt, "surface_words", None),
              "type": getattr(pt, "type_words", None)}.get(kind)
        words = list(fn() or []) if fn else []
    except Exception:                                             # noqa: BLE001
        return {}
    got = {}
    for w in words:
        n = re.sub(r"\s+", "", _s(w)).lower()
        if len(n) >= 2:                       # 单字词（布/板）太容易碰瓷整条名字，不收
            got.setdefault(n, _s(w))
    return got


# 近义类别名归一（2026-11-04 用户口径：同一个东西的不同写法，ERP 里只建一个类别）。
# 全是全量 23 张图实测出来的写法差异，归到的名字本身也是图纸上真实出现的词
# （不在图纸上出现的名字，一律不往这张表里加 —— 那等于替客户编类别名）。
_NAME_ALIASES = {
    "多层实木板/防潮板": "多层板",
    "防潮板/多层板": "多层板",
    "多层实木防潮板": "多层板",
    "边框多层板": "多层板",
    "海绵垫芯": "海绵垫",
}


def canonical_category_name(name):
    """把近义写法归一到同一个类别名（没在表里就原样返回）。"""
    nm = _s(name)
    return _NAME_ALIASES.get(nm, nm)



def looks_like_category_name(name, goods_type="2"):
    """名字像不像「ERP 类别名」。返回 (ok, note)，note 是给人看的原因。

    材料（2）：只在**材质词 + 表面工艺词**里找，找得到才放行；
    部件（3）：再加**构件类型词**（方管/门板/封边条这一类本来就是部件类别）；
    产品（1）：调用方 _cat_name 已只认「类型」列，这里同样按部件口径判。
    """
    nm = _s(name)
    if not nm:
        return False, "名字是空的"
    for pat, what in _NAME_JUNK:
        if pat.search(nm):
            return False, "「%s」像%s，不是类别名（这行留人工指定）" % (nm, what)
    flat = re.sub(r"\s+", "", nm).lower()
    if len(flat) > _NAME_MAX_LEN:
        return False, "「%s」有 %d 个字，太长，不像类别名" % (nm, len(flat))
    kinds = ("material", "surface", "type") if _s(goods_type) in ("1", "3") \
        else ("material", "surface")
    words = {}
    for kind in kinds:
        words.update(_vocab(kind))
    hit = [w for n, w in words.items() if n in flat]
    if hit:
        return True, "词表命中：%s" % "/".join(sorted(hit, key=len, reverse=True)[:3])
    return False, ("「%s」不在材质/工艺词表里，判不准就不建（基础数据页词表里补上这个词，"
                   "下一批自动放行）" % nm)


def _row_goods_type(row):
    """BOM 行 → 货品类型代号（1 产品 / 2 材料 / 3 部件）；不参与类别的行返回 ""。

    判据顺序：行上显式的 erp_type → tab/node_type。
    project（顶层项目行 = 文件名）与 process（工序行）**不参与类别**（2026-11-04
    用户口径：项目行不属于任何分类；工序在 ERP 走工序档案，不是货品类别）。
    """
    et = _s(row.get("erp_type")).upper()
    if et.endswith(".0"):
        et = et[:-2]
    if et in GOODS_TYPES:
        return et
    tab = _s(row.get("tab") or row.get("node_type")).lower()
    if tab == "product":
        return "1"
    if tab in ("project", "process"):
        return ""
    if tab in ("assembly", "part_group"):
        return "3"
    # 解析结果 parts 行没有 tab/node_type 也算不上「结构节点」——它们是真实带料行，按材料算
    return "2"


def _cat_name(row, gtype):
    """给「要新建的类别」挑一个**有出处**的名字，取不到合规名字返回 ""。

    顺序按「哪一列真的是类别」排，但**产品/部件行只认「类型」列**：
      · 材料行：类型（方管/底板/五金）→ 材质（原木/钢板）→ 品名；
      · 产品/部件行：只认类型 —— 图纸上的产品名（主卧L型衣柜）和部件名
        （承重框架/基座锚固）是**这一单自己起的**，拿去建 ERP 类别就是
        一单一污染，宁缺毋滥（客户口径的产品类别长这样：柜类）。
    过不了 _looks_like_name 就当取不到 —— 调用方据此把行拦下来人工指定，
    绝不拿编码当类别、也不替用户编一个名字（「不猜类别」红线，见
    biz_erp_autocode.resolve_sort_code）。
    """
    keys = ("part_type", "material", "name") if gtype == "2" else ("part_type",)
    for k in keys:
        nm = _clean_cat_name(row.get(k))
        if nm and _looks_like_name(nm):
            return nm
    return ""


def plan_categories(rows, index=None):
    """BOM 行 → 三份清单：能绑现有类别 / 需要新建类别 / 判不出（要人工选）。

    输入用「ERP 复核载荷的树行」或「解析结果 parts 行」都行：
    行上有 part_idx（= cad_parse_parts 的行号）就带着，绑完能按它写回 sort_code；
    没有（派生材料行/装配行）就只出现在清单里，不会假装写成功了。

    口径（与 biz_erp_autocode.resolve_sort_code 同一套「不猜类别」红线）：
      ① 三级判定能拿到唯一分类编号 → 进 bind（直接用现有类别，不新建）；
      ② 判出**多个**候选 → 进 blocked，把候选列出来让人挑（绝不自己挑一个，
         也不因为「挑不出来」就新建一个类别 —— 那是把已有类别重复建一遍）；
      ③ 一个候选都没有、且行上有合规的类别名 → 按「货品类型 + 类别名」聚成待建类别，
         代号走 next_sort_code（沿用父级前缀 + 流水），父级挂该类型的 ERP 大类根。
    同名同类别的多行只建一条（create[].rows 记录覆盖了哪些行）。
    """
    idx = index if index is not None else _read_sort_index()
    rows_ = idx.get("rows") or []
    code2name = idx.get("code2name") or {}
    have_code = {_s(x.get("fsortcode")).lower() for x in rows_}
    # 「同一个类别名」→ 现有代号：新建前先看 ERP 是不是已经有了这个名字。
    # 没有这一步，上一批建好的类别下一张图还会被当成「要新建」（代号不同 → 重复类别）。
    # ★ 名字这一层才是兜底：类别表（goods_sort）里**根本没有 fgoodstype 列**，
    #   只按「类型 + 名字」查等于永远查不到 —— 2026-11-04 全量推送实测就是这样
    #   把「多层板」建了三遍（038/043/047）。类型查不到就退回只按名字查。
    by_type_name, by_name = {}, {}
    for x in rows_:
        cd = _s(x.get("fsortcode"))
        nm = _s(x.get("fsortname")).lower()
        if not cd or not nm:
            continue
        lst = by_type_name.setdefault((_s(x.get("fgoodstype")).upper(), nm), [])
        if cd not in lst:
            lst.append(cd)
        lst2 = by_name.setdefault(nm, [])
        if cd not in lst2:
            lst2.append(cd)

    # 类别表带不带类型，决定「同名」怎么查：
    #   带类型 → 用户确实把同名类别分别挂在产品/部件/材料下，那就按类型各管各的；
    #   不带类型（生产库就是这样）→ 只剩名字可用，只能按名字查，否则同名类别建重。
    has_types = any(_s(x.get("fgoodstype")) for x in rows_)

    def _codes_named(gtype, nm):
        """这个类别名在 ERP 里已经有几个代号。"""
        if has_types:
            return by_type_name.get((_s(gtype).upper(), nm.lower())) or []
        return by_name.get(nm.lower()) or []
    try:
        from business_logic.biz_erp_autocode import resolve_sort_code
    except Exception:                                             # noqa: BLE001
        resolve_sort_code = None

    def _ref(r, **kw):
        d = {"seq": r.get("seq"), "fid": _s(r.get("fid")),
             "part_idx": (r.get("part_idx") if r.get("part_idx") is not None
                          else r.get("index")),
             "file": _s(r.get("file") or r.get("pdf_name")),
             "name": _s(r.get("name")), "spec": _s(r.get("spec")),
             "material": _s(r.get("material")), "part_type": _s(r.get("part_type"))}
        d.update(kw)
        return d

    bind, blocked, groups = [], [], {}
    skipped = 0
    for r in (rows or []):
        gtype = _row_goods_type(r)
        if not gtype:
            skipped += 1
            continue
        code, src, note = ("", "", "")
        if resolve_sort_code is not None:
            try:
                # ★ fallback=False：本函数要判断「这个类别在 ERP 里还不存在 → 需要新建」。
                #   未匹配上就进 blocked/create，不做任何猜类兜底。
                code, src, note = resolve_sort_code(r, idx, fallback=False)
            except Exception as e:                                # noqa: BLE001
                note = "类别判定异常：%s" % e
        if code:
            bind.append(_ref(r, goods_type=gtype, sort_code=code,
                             sort_name=code2name.get(code, ""),
                             source=src or "现有类别"))
            continue
        if note and ("请人工选" in note or "个分类" in note or "个编号" in note):
            blocked.append(_ref(r, goods_type=gtype, reason=note))
            continue
        nm = _cat_name(r, gtype)
        if not nm:
            blocked.append(_ref(r, goods_type=gtype,
                                reason="行上的类型/材质/品名都不像类别名（是编码或规格串），"
                                       "请人工指定类别"))
            continue
        # 近义写法归一：「多层实木板/防潮板」「边框多层板」都归到「多层板」，ERP 里只建一个。
        # 但归一前先看**原名**在客户库里是不是已经有类别了 —— 有就直接绑它，
        # 不能因为我们的归一把人家建过的类别绕过去、再建一个近似的。
        if canonical_category_name(nm) != nm:
            if not _codes_named(gtype, nm):
                nm = canonical_category_name(nm)
        name_ok, name_note = looks_like_category_name(nm, gtype)
        if not name_ok and _codes_named(gtype, nm):
            # ERP 里这一类型下已经有同名类别 → 下面走「同名现有类别」直接绑，不新建，
            # 这时名字像不像类别名已经不重要了（比如「方管」不在材质词表里，
            # 但客户 ERP 里本来就有 024 方管）
            name_ok = True
        if not name_ok:
            blocked.append(_ref(r, goods_type=gtype, reason=name_note))
            continue
        groups.setdefault((gtype, nm), []).append(r)

    used, create = [], []
    for (gtype, nm), grp in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        hit = _codes_named(gtype, nm)
        if hit:
            # ERP 里已经有同名类别 → 直接绑它，不再新建（新建就是重复类别）
            if len(hit) == 1:
                for r in grp:
                    bind.append(_ref(r, goods_type=gtype, sort_code=hit[0],
                                     sort_name=code2name.get(hit[0], ""),
                                     source="同名现有类别"))
            else:
                for r in grp:
                    blocked.append(_ref(
                        r, goods_type=gtype,
                        reason="类别名「%s」在 ERP 里有 %d 个代号（%s），请人工选一个"
                               % (nm, len(hit), "/".join(hit))))
            continue
        parent = TYPE_ROOTS.get(gtype, "")
        if not parent or parent.lower() not in have_code:
            # 本地类别表里没有这一类的 ERP 大类根 → 不编父级、不硬造代号，
            # 让人先去基础数据页同步类别树（离线/换库时最怕凭空的号）
            for r in grp:
                blocked.append(_ref(r, goods_type=gtype,
                                    reason="本地类别表里没有 %s 大类根（%s），"
                                          "请先在基础数据页同步「产品类别树」"
                                          % (GOODS_TYPES.get(gtype, gtype), parent or "未知")))
            continue
        code, cnote = next_sort_code(parent, rows_, used=used)
        if not code:
            for r in grp:
                blocked.append(_ref(r, goods_type=gtype,
                                    reason="类别「%s」%s" % (nm, cnote)))
            continue
        used.append(code)
        create.append({"fGoodsType": gtype, "fGoodsTypeName": GOODS_TYPES.get(gtype, gtype),
                       "fSortCode": code, "fSortName": nm, "fPSortCode": parent,
                       "fSortEName": "", "fQuickQuery": "", "fIfOrdPoolCtr": "",
                       "rows": [_ref(r) for r in grp],
                       "writable": sum(1 for r in grp
                                       if (r.get("part_idx") is not None
                                           or r.get("index") is not None))})
    stats = {"rows": len(rows or []), "bind": len(bind), "create": len(create),
             "create_rows": sum(len(c["rows"]) for c in create),
             "blocked": len(blocked), "skipped": skipped}
    return {"ok": True, "index_ok": bool(idx.get("ok")),
            "index_message": _s(idx.get("message")), "stats": stats,
            "bind": bind, "create": create, "blocked": blocked,
            "message": "可绑 %d 行 / 待新建 %d 个类别（覆盖 %d 行）/ 判不出 %d 行 / 不参与 %d 行"
                       % (stats["bind"], stats["create"], stats["create_rows"],
                          stats["blocked"], stats["skipped"])}


# ---------------------------------------------------------------- 全库汇总（2026-11-05）
def _candidate_name(row, gtype):
    """这一行**可能**能当类别名的证据词（不保证放行，只保证形态合规）。

    与 _cat_name 的区别：_cat_name 只认「词表里有的材质/工艺/类型词」（宁可少建）；
    这里是「全库汇总」用的**候选**：形态过关（含中文、不是编码/规格串/图纸页名）
    就先列出来，最终发不发由人在界面上勾。程序仍然不自动发候选，
    只是把「BOM 里反复出现的通用词」从 585 行噪音里捞出来给人看。
    """
    keys = ("part_type", "material", "name") if gtype == "2" else ("part_type", "name")
    for k in keys:
        nm = canonical_category_name(_clean_cat_name(row.get(k)))
        if not nm or not _looks_like_name(nm):
            continue
        if any(pat.search(nm) for pat, _w in _NAME_JUNK):
            continue
        if len(re.sub(r"\s+", "", nm)) > _NAME_MAX_LEN:
            continue
        return nm
    return ""


def _family_key(nm):
    """同族判定键：去掉「板 / 材料 / 材 / 皮 / 条 …」这些后缀后剩下的主体。

    304板 与 304材料 → 都是 304 → 同族；316L板 与 316L材料 → 都是 316L → 同族；
    316板 与 316L板 → 316 / 316L → 不同族（牌号确实不同，不替你合并）。
    """
    s = _s(nm)
    if not s:
        return ""
    base = re.sub(r"(板材|材料|板|材|管|棒|条|片|皮|膜|带|套|圈|镜|钉|母|栓|件)$", "", s)
    base = base.strip("-— _/、")
    return base if len(base) >= 2 else ""


def _ref_row(r):
    """行引用（与 plan_categories 内部 _ref 同一字段集，含 file）。"""
    return {"seq": r.get("seq"), "fid": _s(r.get("fid")),
            "part_idx": (r.get("part_idx") if r.get("part_idx") is not None
                         else r.get("index")),
            "file": _s(r.get("file") or r.get("pdf_name")),
            "name": _s(r.get("name")), "spec": _s(r.get("spec")),
            "material": _s(r.get("material")), "part_type": _s(r.get("part_type"))}


def plan_categories_global(rows, index=None, min_rows=2):
    """全库 BOM 行 → 三份清单 + 一份「候选」（跨文件聚合去重）。

    与 plan_categories 的差别只有一处：**输入是所有图纸的 parts 拼起来**，
    所以同名类别天然只出现一次（按「货品类型 + 归一后名称」聚合），
    这就是用户要的「去重分类」。三份清单口径完全复用 plan_categories（同一把尺子）：
      create     = 词表命中 → 可直接建（前端默认全发）
      candidates = 词表没命中但形态合规、且全库出现 ≥min_rows 行 → 列给人勾选
      bind       = 已有类别可绑
      blocked    = 名字是编码/规格串/图纸页名，怎么都不建
    """
    base = plan_categories(rows, index=index)
    idx = index if index is not None else _read_sort_index()
    rows_ = idx.get("rows") or []
    code2name = idx.get("code2name") or {}
    have_code = {_s(x.get("fsortcode")).lower() for x in rows_}

    # 同名（不分类型，因为生产库类别表没有 fgoodstype 列）→ 现有代号
    by_name = {}
    for x in rows_:
        cd, nm = _s(x.get("fsortcode")), _s(x.get("fsortname")).lower()
        if cd and nm:
            by_name.setdefault(nm, [])
            if cd not in by_name[nm]:
                by_name[nm].append(cd)

    taken = {_s(c.get("fSortCode")).lower() for c in (base.get("create") or [])}
    made = {(_s(c.get("fGoodsType")), _s(c.get("fSortName")).lower())
            for c in (base.get("create") or [])}
    groups = {}
    for r in (rows or []):
        gtype = _row_goods_type(r)
        if not gtype:
            continue
        nm = _candidate_name(r, gtype)
        if not nm:
            continue
        groups.setdefault((gtype, nm), []).append(r)

    candidates, used = [], []
    for (gtype, nm), grp in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0][1])):
        if len(grp) < max(1, int(min_rows or 1)):
            continue
        if (gtype, nm.lower()) in made:            # 已经在「要新建」里 → 不重复列
            continue
        hit = by_name.get(nm.lower()) or []
        if hit:
            # 已建过（哪怕叫一样、号不一样）→ 不重复建，直接标出来给人看
            candidates.append({
                "fGoodsType": gtype, "fGoodsTypeName": GOODS_TYPES.get(gtype, gtype),
                "fSortCode": hit[0], "fSortName": nm, "fPSortCode": "",
                "existing_codes": hit, "rows": [_ref_row(r) for r in grp],
                "row_count": len(grp), "sendable": False,
                "note": "ERP 已有同名类别 %s，直接绑它" % "/".join(hit)})
            continue
        if not have_code:
            continue
        parent = TYPE_ROOTS.get(gtype, "")
        if parent.lower() not in have_code:
            continue
        code, _n = next_sort_code(parent, rows_, used=list(taken) + used)
        if not code:
            continue
        used.append(code)
        candidates.append({
            "fGoodsType": gtype, "fGoodsTypeName": GOODS_TYPES.get(gtype, gtype),
            "fSortCode": code, "fSortName": nm, "fPSortCode": parent,
            "existing_codes": [], "rows": [_ref_row(r) for r in grp],
            "row_count": len(grp), "sendable": True,
            "note": "BOM 里 %d 行用到，词表里没这个词" % len(grp)})

    # 同族标注（2026-11-05 用户口径「去重分类」）：304板 / 304材料 / 316L板 / 316L材料
    # 这类只是同一材质的两种写法（后缀板/材料不同），全库实测一次就冒出 5 个。
    # 这里**不替你合并**（类别名是客户的，程序不编名字），只把同族的号标出来，
    # 让人在界面上看到「⚠ 与 069 304板 同族，建议只建一个」—— 建了再删要停用，代价高。
    fam = {}
    for x in rows_:
        nm, cd = _s(x.get("fsortname")), _s(x.get("fsortcode"))
        k = _family_key(nm)
        if k and cd and k not in fam:
            fam[k] = "%s %s" % (cd, nm)
    for c in candidates:
        if not c.get("sendable"):
            continue
        key = _family_key(c.get("fSortName"))
        if key and key in fam:
            c["family_of"] = fam[key]
            c["family_note"] = "与 %s 同族（同一材质的另一写法），建议只建一个" % fam[key]
        elif key:
            fam[key] = "%s %s" % (c.get("fSortCode"), c.get("fSortName"))
    st = dict(base.get("stats") or {})
    st["candidates"] = sum(1 for c in candidates if c.get("sendable"))
    st["candidate_rows"] = sum(c.get("row_count", 0) for c in candidates if c.get("sendable"))
    st["files"] = len({_s(r.get("file") or r.get("pdf_name")) for r in (rows or [])
                       if _s(r.get("file") or r.get("pdf_name"))})
    out = dict(base)
    out["stats"] = st
    out["candidates"] = candidates
    out["message"] = ("全库 %d 个文件 %d 行：可绑 %d 行 / 可直接建 %d 个类别（覆盖 %d 行）"
                      "/ 候选待勾选 %d 个（覆盖 %d 行）/ 判不出 %d 行"
                      % (st["files"], st["rows"], st["bind"], st["create"],
                         st["create_rows"], st["candidates"], st["candidate_rows"],
                         st["blocked"]))
    return out


# ---------------------------------------------------------------- 兜底类别（2026-11-05）
def ensure_other_category(goods_type="2", index=None, name="其它", dry_run=False):
    """兜底类别：判不出类别的行统一绑它（用户口径「判不出就触发新增一个其它类绑定即可」）。

    与 make_category 的差别只有两处，其余闸门照旧（代号不重发 / 父级必须真实存在）：
      · **不过词表闸门** ——「其它」本来就不在材质/工艺词表里，过了词表反而建不成；
      · 已有同名（含「其他/其它/其他类」写法）就直接复用，绝不重复建第二个兜底类。
    返回 (code, note)；code 为空时 note 就是失败原因。
    """
    idx = index if index is not None else _read_sort_index()
    rows_ = idx.get("rows") or []
    gt = _s(goods_type).upper()
    if gt.endswith(".0"):
        gt = gt[:-2]
    if gt not in GOODS_TYPES:
        gt = "2"
    want = _s(name) or "其它"
    parent = TYPE_ROOTS.get(gt, "")
    have_code = {_s(x.get("fsortcode")).lower() for x in rows_}
    # 已有兜底类 → 复用。**同名且同父级**才算同一个（2026-11-05 修正）：
    # 实测 ERP 里有 540099「其他类」但父级是 540 外协通用段，那是外协工艺的兜底，
    # 拿来绑普通材料行（合页/软包底板）语义不对；且按「同名≠重复」铁律，
    # 不同父级就是不同的类别，该新建就新建，不许把别人的树占了。
    for x in rows_:
        nm = _s(x.get("fsortname"))
        if nm == want or nm in ("其它", "其他", "其他类", "其它类"):
            if _s(x.get("fpsortcode")) == parent:
                return _s(x.get("fsortcode")), "复用现有类别 %s（%s，同父级）" % (
                    _s(x.get("fsortcode")), nm)
    if parent.lower() not in have_code:
        return "", "本地类别表里没有 %s 大类根（%s），请先同步「产品类别树」" % (
            GOODS_TYPES.get(gt, gt), parent or "未知")
    code, cnote = next_sort_code(parent, rows_)
    if not code:
        return "", "上级「%s」%s" % (parent, cnote)
    if dry_run:
        return code, "将新建兜底类别 %s（%s，挂在 %s）" % (code, want, parent or "该类型根")
    item = {"fGoodsType": gt, "fSortCode": code, "fSortName": want, "fPSortCode": parent,
            "fSortEName": "", "fQuickQuery": "", "fIfOrdPoolCtr": ""}
    res = post_save([item], dry_run=False, index=idx)
    if not res.get("ok"):
        return "", res.get("message") or "新增兜底类别失败"
    return code, "已新建兜底类别 %s（%s，挂在 %s）" % (code, want, parent or "该类型根")


def resolve_product_sort_code(name, index=None, dry_run=False):
    """产品行的「产品类别 fSortCode」—— 用户口径「得把产品类别传过去」，产品必带类别。

    判定顺序（只在**产品类别树**里找，材料/部件类不许绑到产品头上）：
      ① 类别名精确同名（sort_index 已把同名跨树折成唯一主号，再按 fgoodstype=1 过滤）；
      ② 模糊子串命中，但只收 ≥3 字的类别名（与 resolve_sort_code 同一把尺子，
         「柜类/钢制」这类 2 字名禁止碰瓷）；
      ③ 都判不出 → 兜底「其它」产品类别（ensure_other_category(goods_type="1")，
         与 225 行判不出绑其它 的既定口径一致；dry_run 时只算号不建类）。
    任何异常都吞掉返回空串 —— 不能让类别解析把整个推送拖死。
    """
    nm = _s(name)
    if not nm:
        return ""
    try:
        idx = index if index is not None else _read_sort_index()
        n2c = idx.get("name2codes") or {}
        meta = {(_s(r.get("fsortcode")).lower()): r for r in (idx.get("rows") or [])}

        def _t1(codes):
            out = []
            for c in codes or []:
                t = _s((meta.get(_s(c).lower()) or {}).get("fgoodstype"))
                if t == "1":
                    out.append(_s(c))
            return out

        # ① 精确同名（name2codes 已收敛为唯一主号）
        hit = _t1(n2c.get(nm.lower()) or [])
        if hit:
            return hit[0]
        # ② 模糊子串：类别名 ≥3 字才允许（短名子串碰瓷是已修过的实测事故）
        cands = []
        for cn, codes in n2c.items():
            if not cn or len(cn) < 3:
                continue
            if nm.lower() in cn or cn in nm.lower():
                for c in _t1(codes):
                    if c not in cands:
                        cands.append(c)
        if len(cands) == 1:
            return cands[0]
        if len(cands) > 1:
            return ""          # 多命中不猜 —— 走「其它」兜底，绝不代选
    except Exception:                                             # noqa: BLE001
        pass
    # ③ 兜底「其它」产品类别（同进程缓存：批量推送时只建/查一次，不重复发 SortData_Inter）
    try:
        key = "1"
        if not dry_run and _OTHER_PROD_CODE.get(key):
            return _OTHER_PROD_CODE[key]
        code, _note = ensure_other_category(goods_type="1", index=index, dry_run=dry_run)
        if _s(code) and not dry_run:
            _OTHER_PROD_CODE[key] = _s(code)
        return _s(code)
    except Exception:                                             # noqa: BLE001
        return ""


_OTHER_PROD_CODE = {}     # goods_type → 已建/已复用的兜底「其它」类别代号（进程内）


# ---------------------------------------------------------------- 类别编号回写
def persist_sort_codes(pdf_name, writes, source="sort_bind"):
    """把「分类编号 SortCode」写回解析结果（只动 sort_code，不碰 ERP 货品编号）。

    writes：[{"index": 部件行号, "sort_code": 分类编号, "expect_name": 行名}] —— 定位用
    parts 下标，与 biz_erp_autocode.persist_codes 同一口径（fid 每次重建树都会重新生成，
    不能当写库键）。
    为什么不复用 persist_codes：它必写 erp_material_code 并把状态标成 autocode，
    而这里只是「绑定类别」，号还没取、也不该假装取过。

    ★ 2026-11-04 护栏（实测口径）：
      ① **派生行也写** —— 旧代码（574-579）不写，理由是 db_save_parse 剥离→重造会丢。
         现已在 detach_derived_rows 里收集旧派生行业务字段快照（sort_code /
         erp_material_code / erp_match_status…），重派生后统一继承回新行。所以绑得住。
      ② **行名对不上就跳过**。派生行会增删，下标会漂（实测同一张图 46 行 ↔ 40 行），
         只按位置写就可能把 A 部件的编号绑到 B 部件上；宁可少写也要写明为什么没写。
    """
    key = _s(pdf_name)
    if not key:
        return {"ok": False, "msg": "缺少文件名", "written": 0}
    want = {}
    for w in (writes or []):
        try:
            i = int(w.get("index"))
        except (TypeError, ValueError):
            continue
        sc = _s(w.get("sort_code"))
        if sc:
            want[i] = (sc, _s(w.get("expect_name")))
    if not want:
        return {"ok": True, "written": 0, "msg": "没有要绑定的分类编号"}
    try:
        from backend import engine_bom as m
    except Exception as e:                                        # noqa: BLE001
        return {"ok": False, "msg": "引擎不可用：%s" % e, "written": 0}
    rec = m.db_load_parse(key) or {}
    plist = list(rec.get("parts") or [])
    if not plist:
        return {"ok": False, "msg": "「%s」没有解析结果，无法绑定类别" % key, "written": 0}
    changed, problems = 0, []
    for i, (sc, exp) in want.items():
        if not (0 <= i < len(plist)):
            problems.append("第 %d 行：图纸行号越界（现在这份只有 %d 行，请重新分析）"
                            % (i + 1, len(plist)))
            continue
        row = plist[i]
        nm = _s(row.get("part_name") or row.get("name"))
        # ★ 2026-11-04：不再跳过自动派生行 —— 字段剥离→重造后有继承机制保护
        if exp and nm and exp != nm:
            problems.append("第 %d 行名字对不上（要绑「%s」，这里是「%s」）—— 跳过，避免绑错行"
                            % (i + 1, exp, nm))
            continue
        if _s(row.get("sort_code")) == sc:
            continue
        row["sort_code"] = sc
        changed += 1
    if changed:
        rec["parts"] = plist
        try:
            m.db_save_parse(key=key, parts=plist, assemblies=rec.get("assemblies") or [],
                            product_name=rec.get("product_name", ""),
                            source=rec.get("source") or source)
        except Exception as e:                                    # noqa: BLE001
            return {"ok": False, "msg": "写回分类编号失败：%s" % e, "written": 0}
    return {"ok": True, "written": changed, "skipped": problems,
            "msg": "已绑定 %d 行的分类编号" % changed
                   + ("；拦下 %d 条：%s" % (len(problems), "、".join(problems[:3]))
                      if problems else "")}


# ---------------------------------------------------------------- 人工新增一条类别
def make_category(goods_type, sort_name, parent_code="", sort_code="", index=None):
    """人工「新增类别」→ 一条待发行，返回 (item, note)；item=None 时 note 就是拒绝原因。

    跟分析器共用同一把尺子：名字要像类别名、父级必须在本地类别表里真实存在、
    代号留空时按「父级前缀 + 流水」生成（判不出就不发，绝不硬凑一个号）。
    """
    idx = index if index is not None else _read_sort_index()
    rows_ = idx.get("rows") or []
    have_code = {_s(x.get("fsortcode")).lower() for x in rows_}
    gt = _s(goods_type).upper()
    if gt.endswith(".0"):
        gt = gt[:-2]
    if gt not in GOODS_TYPES:
        return None, "货品类型要选 1 产品 / 2 材料 / 3 部件（现在是 %r）" % goods_type
    nm = _clean_cat_name(sort_name)
    if not nm:
        return None, "类别名称不能为空"
    if not _looks_like_name(nm):
        return None, "「%s」不像类别名（像编码/规格串）——ERP 是公共主数据，这个名字发过去要全厂用，请换个叫法" % nm
    parent = _s(parent_code) or TYPE_ROOTS.get(gt, "")
    if not parent:
        return None, "没给上级类别，且 %s 没有配置大类根" % GOODS_TYPES[gt]
    if parent.lower() not in have_code:
        return None, ("上级类别「%s」不在本地类别表里 —— 请先在基础数据页同步「产品类别树」，"
                      "或从树里挑一个真实存在的父级" % parent)
    code = _s(sort_code)
    if not code:
        code, cnote = next_sort_code(parent, rows_)
        if not code:
            return None, "上级「%s」%s" % (parent, cnote)
    if code.lower() in have_code:
        known = (idx.get("code2name") or {}).get(code.lower(), "")
        return None, "类别代号 %s 在 ERP 已存在（%s），请改号或直接绑现有类别" % (
            code, known or "同名未知")
    return {"fGoodsType": gt, "fGoodsTypeName": GOODS_TYPES[gt],
            "fSortCode": code, "fSortName": nm, "fPSortCode": parent,
            "fSortEName": "", "fQuickQuery": "", "fIfOrdPoolCtr": ""}, ""


# ---------------------------------------------------------------- 调用
def post_save(items, dry_run=False, cfg=None, index=None, timeout=None):
    """把类别资料发到数夫（SortData_Inter）。不抛异常，失败原因放 message。

      {"ok":bool, "dry_run":bool, "url":str, "sent":[TbMst 行], "skipped":[{item,reason}],
       "status":int|None, "succeed":bool, "message":str, "request":{...}}

    dry_run=True 只组包 + 过闸门，**不打接口**（弹窗预览用这个）。
    """
    cfg = cfg if cfg is not None else sort_save_cfg()
    out = {"ok": False, "dry_run": bool(dry_run), "url": "", "sent": [], "skipped": [],
           "status": None, "succeed": False, "message": "", "request": None}
    send, skip = validate_items(items, index)
    out["sent"], out["skipped"] = send, skip
    if not send:
        out["message"] = "没有可发送的类别（%d 条被拦下）" % len(skip) if skip else "没有要新增的类别"
        return out

    payload = build_save_payload(send)
    out["request"] = payload
    if dry_run:
        out["ok"] = True
        out["message"] = "预览：可发 %d 条 / 拦下 %d 条（未调用接口）" % (len(send), len(skip))
        return out

    if not _s(cfg.get("base_url")):
        out["message"] = ("未配置 ERP 地址：config_app.json 的 erp_api.base_url"
                          "（或环境变量 CAD_BOM_ERP_API_URL）为空，无法新增类别")
        return out
    try:
        from common import sfapi_client as sf
    except Exception as e:                                        # noqa: BLE001
        out["message"] = "sfapi 客户端不可用：%s" % e
        return out

    path = _s(cfg.get("path")) or _DEFAULT_PATH
    out["url"] = _s(cfg.get("base_url")).rstrip("/") + path
    chunk = max(1, int(cfg.get("page_size") or 50))
    results, errs = [], []
    for i in range(0, len(send), chunk):
        part = payload["Datas"]["TbMst"][i:i + chunk]
        body = {"DataId": payload["DataId"], "Datas": {"TbMst": part},
               "SyncDate": payload["SyncDate"]}
        try:
            resp = sf.post_json(body, path=path, cfg=cfg,
                                timeout=timeout if timeout is not None
                                else cfg.get("timeout") or 30,
                                retries=int(cfg.get("retries") or 1))
        except Exception as e:                                    # noqa: BLE001
            errs.append("第 %d-%d 条：%s" % (i + 1, i + len(part), str(e)[:200]))
            continue
        results.append(resp if isinstance(resp, dict) else {})
    out["results"] = results
    if errs:
        out["message"] = "接口调用失败：%s" % "；".join(errs[:5])
        return out

    ok_rows, err_rows = [], []
    for resp in results:
        err = _s(resp.get("ErrorMessage") or resp.get("errormessage"))
        sv = resp.get("Succeed")
        if sv is None:
            sv = resp.get("succeed")
        succeed = _truthy(sv)
        if succeed and not err:
            ok_rows.append(resp)
        else:
            err_rows.append(err or "接口返回失败（Succeed=%s, Status=%s）"
                            % (sv, resp.get("Status")))
    out["succeed"] = bool(ok_rows) and not err_rows
    out["status"] = (ok_rows[0].get("Status") if ok_rows
                     else (results[0].get("Status") if results else None))
    if err_rows:
        out["ok"] = False
        out["message"] = "；".join(err_rows[:5])
        return out
    out["ok"] = True
    out["message"] = "已新增 %d 条类别%s" % (
        len(send), ("（少发 %d 条：%s）" % (len(skip), "；".join(
            s["reason"] for s in skip[:3])) if skip else ""))
    return out


def _truthy(v):
    """Succeed 兼容布尔 / 数字 / 字符串三种写法（实测回 true，文档写 "1"）。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return int(v) == 1
    return _s(v).lower() in ("1", "true", "ok", "success", "yes")


def _read_sort_index():
    """本地类别索引（goods_sort）；读不到就返回空索引 —— 空索引下 validate 会放行，
    所以调用方在弹窗里必须先看「ERP 已存在」的 skip 列表，别让离线状态骗人。"""
    try:
        from business_logic.biz_erp_autocode import sort_index
        idx = sort_index()
        if idx.get("ok"):
            return idx
    except Exception:                                             # noqa: BLE001
        pass
    return {"ok": False, "message": "", "rows": [], "code2name": {},
            "name2codes": {}, "code2sortname": {}}
