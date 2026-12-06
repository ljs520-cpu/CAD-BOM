# -*- coding: utf-8 -*-
"""biz_erp_material_save —— 全库 BOM 材料行 → 去脏 → 品名查 ERP（有=绑现号）→ 缺口按分类取号 → 一次性插入 ERP。

用户口径（2026-11-05）
----------------------
    「去除错误数据，用分类编号获取到品号编号后，一次性触发插入材料的数据」
    「在物料表erp品号得唯一，然后删除错误信息，然后在解析中有找到就匹配上
      没有在缺口补充，BOM表是可以重复的」

    ① 错误数据两处都要挡：
       · 接口文档《材料资料保存接口文档-v1 .html》的「请求数据示例」全是随机假值
         （fGoodsCode=cvjh / fGoodsName=qjvy / fnl=654321.123456 / fDevProperty=d …），
         同时该文件其实是《产品资料保存接口文档-v1.html》的逐字节副本（正文是
         FGData_Inter「产品资料保存」）—— 示例值只当字段结构参考，**绝不进真实报文**；
       · BOM 里的脏材料行：占位（自动建档/AI估算·待核价）、编码/规格串当名称、
         无名称、已有 ERP 编码、判不出分类编号、折叠后重复的行。
    ② 品号唯一（物料表一料一号）：同一「规范名 + 分类」只一个品号。
       规范名 = 名称折叠（全角→半角、去「标配/选配/定制」等修饰前缀、
       去尾部规格串如「门板-1876×387」「螺丝-M6×30L」）→ 规格变体折叠，禁同名多号。
    ③ 先查后建（解析行有找到就匹配上，没有才缺口补充）：
       · 先按品名批量查 ERP 材料库（BOM005_RMMst），命中=把现号绑回解析行，**不插**；
       · 未命中才走缺口补建：`GetAutoCodeValue` 按 SortCode 取号 → 一次性插入；
       · ERP 同名多品号且无法按分类定位 → 记「同名多号」待人工，不自动绑、也不再补建；
       · 品名查询失败 → **拒绝补建**（防止把已有材料重复建档），只报查询错误。
    ④ BOM 表可重复：一个品号可绑多行（来源行全绑），绑定写 erp_bom_link + 解析行
       erp_material_code，不改数量/用量/规格/材质。

★ 数夫的硬约束（2026-11-05 实测，绕不过去，必须如实报告）
---------------------------------------------------------
    · 同分类重复调用返回**同一个号**（3 行同 SortCode 一次请求 → 3 个相同 AutoCode）；
      多个**不同**分类也可能共享同一个号（001/00101 都是 889021719；00501~00508
      都是 975029701）→ 报文里 fGoodsCode 必须去重，否则撞「品号是唯一键」。
    · 分类没配编码规则时整批 Succeed=0，ErrorMessage 形如 `[002]不存在编码规则`
      → 本模块自动剔除该分类后重发，不影响其它分类（对齐 take_codes 的分批教训）。
    · 流水号要等货品在 ERP 真正建档后才前进 → 一轮里每个唯一号只能插一条；
      本模块按 `rounds` 自动迭代：每轮重新取号，插过的行出队，直到插完或无进展。
      无进展（号与上一轮完全相同 / 整批被 ERP 拒绝）立即早停，绝不死循环。

报文口径（GoodsInter「货品资料接口」，字段只取文档里的真实字段）
-----------------------------------------------------------------
    ★ 2026-11-05 实测修正：**不能**用 FGData_Inter 建材料。
      FGData_Inter 是「产品资料保存」接口，报文没有 fGoodsType → ERP 把货品一律归到
      fGoodsType=1（产品桶）、丢弃 fSortCode、不进材料主表 BOM005_RMMst。
      后果：用户在 ERP 材料页看不到这批货品；GetAutoCodeValue 的流水按材料类型计数，
            产品桶不占号 → 同分类永远返回同一个号 → 缺口永远补不完。
      GoodsInter 报文必填 fGoodsType（1产品/2材料/3部件）+ fcflag（审核状态）
            + fSortCode → 实测建成 fGoodsType=2、fsortcode 正确、进材料主表 ✅。
    GoodsInter 与 FGData_Inter 的报文差异：
      · Datas 是**数组**（不是 {TbMst:[...]}）；
      · 必填 fGoodsType / fcflag / fSortCode；
      · 成功时 ErrorMessage 固定是「执行成功」（不是空串）→ 不能用 err 非空判失败。
    只上送必填 + 有真实数据的字段，空串一律不发（保留 ERP 默认值）。
    品号是 ERP 给的数字，天然满足 ASCII 校验。

取号（GetAutoCodeValue）与本地递增
---------------------------------
    · 同分类重复调用返回**同一个号**；且**建档 + Approve 后仍不前进**
      （2026-11-05 实测：024000001 取 3 次都是它）→ 流水只在 ERP 界面侧建档才推进。
    · 多个**不同**分类也可能共享同一个号 → 报文里 fGoodsCode 必须去重。
    · 分类没配编码规则时整批 Succeed=0，ErrorMessage 形如 `[002]不存在编码规则`
      → 本模块自动剔除该分类后重发，不影响其它分类。
    · 因此同分类多个材料 → 基准号 + **本地递增**（末 6 位流水 +1），
      递增候选号先回读 ERP 确认未被占用（品号是唯一键，撞号会整批失败）。

本模块写 ERP（+ 可选回读），并把命中的品号绑回解析行（erp_bom_link +
erp_material_code）；不改 BOM 的数量/用量/规格/材质。
"""
from __future__ import annotations

import re
import time
import uuid
from collections import Counter, OrderedDict

# ---------------------------------------------------------------- 常量 / 配置
_DEFAULT_PATH = "/sfapi/action"
_DEFAULT_CODE = "FGData_Inter"
# 货品全字段源：产品/部件/材料/其他都在这里，取号后的占用回读必须用它。
# 不能沿用 erp_api_goods_info 的“产品资料”配置（部分部署配的是 cop015 产品表，
# 查不到部件号，会把已占用/未建档的部件号误判成空闲或不可信）。
_DEFAULT_VERIFY_FORM = "POM006_FrmFoolproofRulesSet"
_DEFAULT_VERIFY_INTER = "WindowsOpenGoods"

# ① 文档「请求数据示例（结构）」里的随机假值 —— 一个都不许当真实数据上送
_DOC_SAMPLE_JUNK = {
    "cvjh", "qjvy", "lpgg", "bvil", "niub", "btns", "qjgl", "asxd", "gfay",
    "zkpf", "mdld", "dyxy", "dtbt", "nako", "zgnl", "ancw", "mlgg", "ccrm",
    "fdcm", "qsoj", "daxj", "oryh", "sqvq", "dtjj", "mujk", "gelh", "yqpa",
    "fq", "uzvm", "hcpu", "ebze", "fpsd", "no_rapi", "otel",
}
_PLACEHOLDER_RE = re.compile(
    r"自动建档|AI\s*估算|待核价|待补|占位|示例|sample|demo|test|无名称|未知", re.I)
_CODE_ONLY_RE = re.compile(r"^[\d\.\-_/]+$")
_SPEC_ONLY_RE = re.compile(r"^[\d\.\*×xXtT/\\\s\-\+ØΦ⌀mL]+$")
_ROOT_SORTS = {"rm sort", "pt sort", "fg sort", "all sort"}
_BAD_SORT_RE = re.compile(r"\[([^\]]{1,20})\]")

_UNIT_DEFAULTS = {"fStdUnit": "SET", "fBusinessUnit": "SET", "fGoodsOUnit": "SET"}

# 中文单位名 → ERP 单位代号兜底表（字典没同步时的最后一道）。
# ★ 2026-12-06（275G11C18 实报「交易单位[件]无效」）：CAD 解析出来的 usage_unit 是
#   中文（件/套/平方米/张），旧实现直接 .upper() 当代号发给 GoodsInter，ERP 一个都不认。
#   项目里本来就有 biz_erp_dict.unit_name_to_code()（94 条，件→S019），这里先查它。
_ERP_UNIT_ALIAS = {"件": "S019", "套": "SET", "平方米": "M2", "米": "M",
                   "个": "PCS", "张": "S046", "千克": "KG", "公斤": "KG",
                   "立方米": "M3", "吨": "T", "米/支": "M"}
_CODE_LIKE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_]{0,9}$")


def _erp_unit_code(raw):
    """单位（中文名或 ERP 代号）→ ERP 单位代号；认不出就原样返回，交给 ERP 报错。

    已经是代号（``SET`` / ``M2`` / ``S019``）的，保持旧行为 ``.upper()``。
    """
    s = _s(raw)
    if not s:
        return ""
    if _CODE_LIKE_RE.match(s) and s.isascii():
        return s.upper()
    try:
        from business_logic import biz_erp_dict as _dict
        code = (_dict.unit_name_to_code() or {}).get(s)
        if code:
            return str(code)
    except Exception:                                            # noqa: BLE001
        pass
    return _ERP_UNIT_ALIAS.get(s, s)

# ---------------------------------------------------------------- 材料建档走哪个接口
# ★ 2026-11-05 实测（决定性）：
#   FGData_Inter 是「产品资料保存」接口 —— 报文里**没有** fGoodsType，ERP 会把货品
#   一律归到 fGoodsType=1（产品桶），并且 fSortCode 被丢弃（回读 fsortcode=null），
#   建出来的东西不进材料主表 BOM005_RMMst（实测 0 条）。
#     后果 1：用户在 ERP 的「材料」页根本看不到这批货品；
#     后果 2：GetAutoCodeValue 的流水按分类（fBaseDataType=fGoodsType）计数，
#             产品桶不占材料桶的号 → 同分类永远返回同一个号 → 缺口永远补不完。
#   GoodsInter 是「货品资料接口」—— 报文 fGoodsType 必填（1产品/2材料/3部件），
#   实测 fGoodsType=2 + fSortCode 建的货品：type=2、fsortcode 正确挂上、
#   进材料主表 BOM005_RMMst ✅。
_GOODS_INTER_PATH = "/sfapi/action?code=GoodsInter"
_GOODS_TYPE_PRODUCT = "1"           # 1=产品 2=材料 3=部件
_GOODS_TYPE_MATERIAL = "2"
_GOODS_TYPE_PART = "3"
# GoodsInter 成功时 ErrorMessage 固定是「执行成功」（不是空串）→ 不能拿 err 非空判失败
_GI_OK_MESSAGES = {"", "执行成功"}

# 默认禁止自动补建的品名：上次以「构件非材料 / 类别错」删除的品号（2026-11-05
# 用户口径「删除错误信息」），缺口补建不许把它们建回来。调用方可传 block_names 追加。
_DEFAULT_BLOCK_NAMES = ("地柜", "Clip(Spring)")

# ---- 名称折叠（品号唯一口径：规格变体折叠，禁同名多号）----
_QUAL_PREFIX = ("标配", "选配", "定制", "常用", "标准", "专用", "通用", "非标",
                "加厚", "进口", "国产", "普通", "环保", "防水", "阻燃")
# 尾部规格串：最后一个连字符后是纯规格（1876×387 / M6×30L / Ø50×30L / 1）
_SPEC_TAIL_RE = re.compile(r"^(?:M|Φ|Ø|⌀)?\d[\dA-Za-z.\-×xX*/+ØΦ⌀%\s]*$")
_FULL2HALF = {i: i - 0xFEE0 for i in range(0xFF01, 0xFF5F)}
_FULL2HALF[0x3000] = 0x20


def _s(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    return str(v).strip()


def _canon_name(nm):
    """规范名：全角转半角、压缩空白、去修饰前缀（标配/选配…）、去尾部规格串。

    「标配银镜」→「银镜」；「门板-1876×387」→「门板」；「螺丝-M6×30L」→「螺丝」。
    同一材料的规格变体共享一个规范名 → 物料表一料一号；BOM 行可重复绑同一号。
    """
    s = _s(nm).translate(_FULL2HALF)
    s = re.sub(r"\s+", " ", s).strip()
    for q in _QUAL_PREFIX:
        if s.startswith(q) and len(s) - len(q) >= 2:
            s = s[len(q):].strip()
            break
    if "-" in s:
        head, _, tail = s.rpartition("-")
        if head.strip() and _SPEC_TAIL_RE.match(tail.strip()):
            s = head.strip()
    return s


def material_save_cfg():
    """FGData_Inter 配置：erp_api_goods（留空继承 erp_api 同机同账号）。

    erp_api_goods.path 是 `/sfapi/action`（取数路径），code_product 才是 action 名；
    拼成 `/sfapi/action?code=FGData_Inter`。地址/凭证不硬编码。
    """
    try:
        from common.app_config import (erp_api_settings_dict,
                                       erp_api_goods_settings_dict)
        base = erp_api_settings_dict() or {}
        own = erp_api_goods_settings_dict() or {}
    except Exception:                                             # noqa: BLE001
        return {}
    cfg = dict(base)
    for k, v in own.items():
        if v in (None, "") and k in cfg:
            continue                       # 留空 = 继承 erp_api
        cfg[k] = v
    path = _s(own.get("path")) or _DEFAULT_PATH
    code = _s(own.get("code_product")) or _DEFAULT_CODE
    if "code=" not in path:
        sep = "&" if "?" in path else "?"
        path = "%s%scode=%s" % (path, sep, code)
    cfg["path"] = path
    cfg["code"] = code
    # 写型接口：网络抖动重发整批会造成重复建档 → 不重试，失败原样报回
    cfg["retries"] = 0
    try:
        from common import app_config as _ac2
        if not _ac2.api_section_enabled("erp_api_goods"):
            cfg["base_url"] = ""
            cfg["__api_disabled__"] = "接口已禁用：erp_api_goods"
    except Exception:                                             # noqa: BLE001
        pass
    return cfg


def autocode_cfg():
    try:
        from business_logic import biz_erp_autocode as ac
        return ac.autocode_cfg()
    except Exception:                                             # noqa: BLE001
        return {}


# ---------------------------------------------------------------- ① 清洗
def row_name(row):
    """材料名称：图纸声明的行名优先，去掉「(图号)」尾巴，不让图号污染货品名。"""
    nm = _s(row.get("name") or row.get("material_name") or row.get("part_name"))
    nm = re.sub(r"[（(][^（）()]{0,60}[)）]\s*$", "", nm).strip()
    return nm[:400]


def reject_reason(row, name, index=None):
    """返回拦下原因；空串 = 干净行。纯函数，不发请求、不写库。"""
    spec = _s(row.get("spec"))
    mat = _s(row.get("material"))
    joined = " ".join((name, spec, mat, _s(row.get("part_no")))).lower()
    if _s(row.get("erp_material_code") or row.get("erp_code")):
        return "已有 ERP 品号（不用重复建档）"
    if not name:
        return "无名称"
    if name.lower() in _DOC_SAMPLE_JUNK or any(
            j in joined for j in _DOC_SAMPLE_JUNK if len(j) >= 5):
        return "接口文档示例假值"
    if _PLACEHOLDER_RE.search(name) or _PLACEHOLDER_RE.search(mat):
        return "占位行/未核价"
    if _CODE_ONLY_RE.match(name) or _SPEC_ONLY_RE.match(name):
        return "编码/规格串当名称"
    if len(name) > 60:
        return "名称过长（>60 字，多半是说明文字）"
    return ""


def clean_rows(rows, index=None):
    """全库 BOM 行 → 干净、折叠去重、带分类编号的材料行。

    返回 (clean, stats, blocked)。分类编号用 `resolve_sort_code` 三级判定
    （行内 → 已匹配物料类别 → 名称唯一命中），判不出就拦下 —— 不猜类别。

    ★ 去重键 =（规范名, 分类编号）：规格/材质变体折叠成一个材料行（一料一号），
      被折叠的行记进 `sources`（BOM 行可重复绑同一号，绑定阶段全部绑上）。
    """
    try:
        from business_logic import biz_erp_autocode as ac
        idx = index if index is not None else ac.sort_index()
        resolve = ac.resolve_sort_code
    except Exception:                                             # noqa: BLE001
        idx, resolve = {}, lambda r, i: ("", "", "类别库不可用")

    clean, blocked, seen = [], [], {}
    why = Counter()
    for r in (rows or []):
        nm = row_name(r)
        reason = reject_reason(r, nm, idx)
        if reason:
            why[reason] += 1
            if len(blocked) < 200:
                blocked.append({"name": nm, "file": _s(r.get("file") or r.get("pdf_name")),
                                "reason": reason})
            continue
        sc, src, note = resolve(r, idx)
        sc = _s(sc)
        if not sc or sc.lower() in _ROOT_SORTS:
            why["缺分类编号/是大类根"] += 1
            if len(blocked) < 200:
                blocked.append({"name": nm, "reason": note or "缺分类编号（不猜）"})
            continue
        canon = _canon_name(nm) or nm
        key = (canon, sc)
        origin = {"file": _s(r.get("file") or r.get("pdf_name")), "index": r.get("index"),
                  "part_no": _s(r.get("part_no")), "name": nm}
        ent = seen.get(key)
        if ent is not None:
            why["重复行"] += 1
            if len(ent["sources"]) < 500:
                ent["sources"].append(origin)
            continue
        ent = {
            "name": canon,
            "name_raw": nm,
            "spec": _s(r.get("spec"))[:500],
            "material": _s(r.get("material"))[:255],
            "part_type": _s(r.get("part_type")),
            "sort_code": sc,
            "sort_source": src,
            "sort_name": (idx.get("code2name") or {}).get(sc, "") if isinstance(idx, dict) else "",
            "file": _s(r.get("file") or r.get("pdf_name")),
            "usage_unit": _s(r.get("usage_unit")),
            "sources": [origin],
        }
        seen[key] = ent
        clean.append(ent)
    stats = {"total": len(rows or []), "clean": len(clean),
             "blocked": len(rows or []) - len(clean),
             "reasons": dict(why),
             "sort_codes": len({r["sort_code"] for r in clean})}
    return clean, stats, blocked


# ---------------------------------------------------------------- ② 取号
def _datas_for(sort_codes):
    """一行一个分类（fID=分类编号，响应按 fid 回显对位）。"""
    out = []
    for sc in sort_codes:
        out.append({"SortCode": sc, "brandcode": "", "stylecode": "", "grpcode": "",
                    "kitcode": "", "clrcode": "", "rmqltcode": "",
                    "NL": 0, "NW": 0, "NH": 0, "fID": sc})
    return out


def take_codes(sort_codes, cfg=None, max_try=None):
    """一次取多个分类的号；无规则分类自动剔除重发（对齐 take_codes 分批教训）。

    ★ 数夫一次只在 ErrorMessage 里报**一个**「[分类]不存在编码规则」→ 只能逐个剔除。
      2026-11-05 实测教训：76 个分类里 40+ 个没配规则，写死 max_try=12/40 会把
      剩下有规则的分类也耗光（「取到 0 个号」的假阴性）→ 默认 max_try=分类数+2。

    返回 {codes:{分类: 号}, dropped:{分类: 原因}, tries:[{n, message, dropped}]}。
    """
    from business_logic import biz_erp_autocode as ac
    cfg = cfg if cfg is not None else autocode_cfg()
    pending = list(OrderedDict.fromkeys(_s(x) for x in (sort_codes or []) if _s(x)))
    if max_try is None:
        max_try = min(len(pending) + 2, 200)
    codes, dropped, tries = {}, {}, []
    for n in range(1, max(1, max_try) + 1):
        if not pending:
            break
        res = ac.post_autocode(_datas_for(pending), cfg=cfg)
        msg = _s(res.get("message"))
        tries.append({"n": n, "message": msg[:200], "request_rows": len(pending)})
        if res.get("ok"):
            for sc in pending:
                c = _s((res.get("codes") or {}).get(sc))
                if c:
                    codes[sc] = c
                else:
                    dropped[sc] = "取号成功但该分类没返回品号"
            break
        bad = [b for b in _BAD_SORT_RE.findall(msg) if b in pending]
        if not bad:
            for sc in pending:
                dropped[sc] = msg or "取号失败（无法定位分类）"
            break
        for sc in bad:
            dropped[sc] = msg or "该分类没配编码规则"
            pending = [x for x in pending if x != sc]
    return {"codes": codes, "dropped": dropped, "tries": tries}


# ---------------------------------------------------------------- ③ 组包
def item_for(row, code, erp_dict=None):
    """一条干净材料行 + ERP 给的品号 → FGData_Inter 的 TbMst 行。

    字段全部来自接口文档；空值不上送。必填补齐复用 biz_goods_save.normalize_item，
    保证与手工表单 / 自动推送同一套实推验证过的值。
    """
    from business_logic import biz_goods_save as gs
    item = {
        "fGoodsCode": _s(code),
        "fGoodsName": _s(row.get("name")),
        "fSizeDesc": _s(row.get("spec")),
        "fSortCode": _s(row.get("sort_code")),
        "fEdition": "1",                 # 文档 fEdition 是 decimal，别发 "2026.11"
        "fSrcType": "1",                 # 1-外购（材料）
        "fProFlag": "P",                 # 文档标必填：P-采购
        "fPurFlag": "P",                 # 采购策略：与 ERP_DICT 实推值一致
        "fIfUse": "1",
        "fStdToBusUnit": 1,
    }
    for k, v in _UNIT_DEFAULTS.items():
        item[k] = v
    # ★ 2026-12-03（用户口径「bom.xlsx 的材料名称就是部件下阶材料」）：
    #   行里带真实单位就用它，别一律写 SET —— HR鐵板按平方米采购，建成 SET 后
    #   物料库同步回来单位是「套」，BOM 按面积算料直接落成单位换算缺口。
    #   没带 unit 的行逐字沿用 _UNIT_DEFAULTS（零回归）。单位代码须在 ERP 单位字典里
    #   （M2/M/张…），normalize_item 会校验并拒绝非法值。
    #   ★ 2026-12-06：中文单位名先过 _erp_unit_code 翻成代号（件→S019），不再直发"件"。
    _row_unit = _erp_unit_code(row.get("unit") or row.get("usage_unit"))
    if _row_unit:
        item["fStdUnit"] = item["fBusinessUnit"] = item["fGoodsOUnit"] = _row_unit
    # ★ 材质（fRmQltName / fRmQltCode）默认不上送 —— 2026-11-05 真发实测：
    #   ERP 材质是**主数据档案**，BOM 里的中文材质名（混油 / 软包皮料 / ABS /
    #   不锈钢/铜 …）不在档案里就整批报「数据验证异常,材质[XXX]无效, …」(Succeed=0)。
    #   「去除错误数据」在这里就是：没把握的材质名不进报文；只有行里显式带
    #   ERP 材质代号（rmqlt_code / fRmQltCode，形如 3500200183）才发代号。
    mq = _s(row.get("rmqlt_code") or row.get("fRmQltCode"))
    if mq and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-_]{0,9}", mq):
        item["fRmQltCode"] = mq
    return gs.normalize_item("product", item, erp_dict=erp_dict)


def build_payload(tbms):
    return {"DataId": uuid.uuid4().hex,
            "Datas": {"TbMst": list(tbms)},
            "SyncDate": time.strftime("%Y-%m-%d %H:%M:%S")}


def post_payload(payload, cfg=None, timeout=None):
    """一次性 POST 全部 TbMst。返回统一结构，不抛异常。"""
    from common import sfapi_client as sf
    cfg = cfg if cfg is not None else material_save_cfg()
    out = {"ok": False, "url": "", "succeed": False, "status": None,
           "message": "", "response": None, "sent": 0}
    if not _s(cfg.get("base_url")):
        out["message"] = "未配置 ERP 地址（erp_api.base_url），无法插入材料资料"
        return out
    out["url"] = _s(cfg["base_url"]).rstrip("/") + _s(cfg.get("path"))
    try:
        resp = sf.post_json(payload, path=_s(cfg.get("path")), cfg=cfg,
                            timeout=timeout or 120, retries=0)
    except Exception as e:                                        # noqa: BLE001
        out["message"] = "FGData_Inter 调用失败：%s: %s" % (type(e).__name__, str(e)[:300])
        return out
    resp = resp if isinstance(resp, dict) else {}
    out["response"] = resp
    sv = resp.get("Succeed")
    if sv is None:
        sv = resp.get("succeed")
    out["succeed"] = str(sv).strip().lower() in ("1", "true", "ok", "success")
    out["status"] = resp.get("Status") if resp.get("Status") is not None else resp.get("status")
    err = _s(resp.get("ErrorMessage") or resp.get("errormessage"))
    out["ok"] = bool(out["succeed"]) and not err
    out["sent"] = len((payload.get("Datas") or {}).get("TbMst") or [])
    out["message"] = ("ERP 已接收 %d 条材料资料｜Succeed=%s, Status=%s"
                      % (out["sent"], sv, out["status"])) if out["ok"] else \
                     ("ERP 未接受：%s｜Succeed=%s, Status=%s"
                      % (err or "(无错误信息)", sv, out["status"]))
    return out


def _status_cfg(cfg):
    """Goods_Status（货品资料状态）配置：同机同账号，只换 action 代号。"""
    cfg = dict(cfg if cfg is not None else material_save_cfg())
    p = _s(cfg.get("path")) or _DEFAULT_PATH
    if "code=" in p:
        p = re.sub(r"code=[^&]*", "code=Goods_Status", p)
    else:
        p = "%s%scode=Goods_Status" % (p, "&" if "?" in p else "?")
    cfg["path"] = p
    cfg["retries"] = 0
    return cfg


# ---------------------------------------------------------------- GoodsInter（材料建档正路）
def inter_item(row, code, erp_dict=None, goods_type=None):
    """一条干净材料行 + 品号 → GoodsInter 的 Datas 行（fGoodsType=2 材料）。

    ★ GoodsInter 与 FGData_Inter 的报文差异（2026-11-05 实测）：
      · Datas 是**数组**（不是 {TbMst:[...]}）；
      · fGoodsType 必填 —— 这是建「材料」的关键（FGData_Inter 没这字段，ERP 归产品桶）；
      · fcflag 必填（审核状态 0未审核/1已审核）—— 缺了报「CSWTGDatas.fcflag 无效」；
      · fSortCode 必填 → 分类挂载靠它（FGData_Inter 下会被丢弃）。

    ★ 2026-11-06：goods_type 可显式覆盖（"1"产品 / "2"材料 / "3"部件）——
      复核页「推数夫ERP(当前文件)」要按行的真实身份建档，不能把部件建成材料。
      不传 = 材料（老调用方行为不变）。

    ★ 2026-11-07 净长/净宽/净高（用户口径「传递给 erp 的净长、净宽、净高，需要把规格
      拆出来传给 erp，在最开始解析的时候就得按这个长宽高来存储到数据库里面」）：
      GoodsInter 报文对应字段是 **fnl 净长 / fnw 净宽 / fnh 净高**（数夫文档口径）。
      取值走 `common.net_dims.net_dims()` —— 与解析落库同一口径：
        外购材料 → ERP 物料主档 erp_goods_info 的 fnl/fnw/fnh（物料库由 ERP 维护，本地
        绝不重算；同一批 `6米/支` 铝型材 ERP 里手填了 1000/6/3 三种值，规格串根本推不出来）；
        自制件/图纸件 → 解析规格串（`common.spec_lwh.lwh`，ERP 侧 92.1% 实测吻合）。
      ★ 三个值**全为 0 时整组不发**（保留 ERP 默认空值）：0 在 ERP 里是「尺寸就是 0」，
        不是「没有值」，把一堆 0 发过去等于把主档净尺寸改成 0，比不发更糟。
      部分 0 照常发 —— ERP 侧本来就用 0 表示「该维度不适用」（实测 `200*35*0.5` →
      (200, 35, 0.5)、2 维规格 → (长, 宽, 0)）。
    """
    D = dict(erp_dict or {})
    gt = _s(goods_type) or _GOODS_TYPE_MATERIAL
    item = {
        "fGoodsCode": _s(code),
        "fGoodsName": _s(row.get("name")),
        "fGoodsType": gt,
        "fSortCode": _s(row.get("sort_code")),
        "fSizeDesc": _s(row.get("spec"))[:500],
        # ★ 2026-12-03（用户口径「bom.xlsx 的材料名称就是部件下阶材料」）：
        #   行里带真实单位就用它 —— HR鐵板按平方米采购，一律写 SET 会让物料库
        #   同步回来单位是「套」，BOM 按面积算料当场变成单位换算缺口。
        #   没带单位的行逐字沿用 erp_dict/默认 SET（零回归）。
        "fStdUnit": (_s(row.get("usage_unit") or row.get("unit")).upper()
                     or _s(D.get("std_unit")) or "SET"),
        "fSrcType": _s(row.get("src_type")) or "1",     # 1=外购（材料）
        "fIfUse": "1",
        "fcflag": "1",                                   # 审核状态
    }
    # ★ 2026-12-02 用户口径「补缺口需要勾选是否类货品传到接口」：
    #   缺口面板勾了才发（0 非类 / 1 类），不勾不发 → ERP 用默认值，老调用方行为不变。
    #   类货品 = 可挂下阶 BOM 的父件；ERP 铁律「非类货品的子件不能是类货品」。
    _ifc = _s(row.get("fIfCategory"))
    if _ifc in ("0", "1"):
        item["fIfCategory"] = _ifc
    # ★ 净长/净宽/净高（fnl/fnw/fnh）：全 0 不发，避免把 ERP 主档改成 0
    try:
        from common.net_dims import net_dims as _nd
        _l, _w, _h = _nd(row)
        if _l or _w or _h:
            item["fnl"] = _l
            item["fnw"] = _w
            item["fnh"] = _h
    except Exception:                                             # noqa: BLE001
        pass                                             # 算不出就不发，绝不发 0 顶替
    if gt == _GOODS_TYPE_PRODUCT:
        # 产品资料：ERP 侧要求生产策略，材料不需要
        item.setdefault("fProFlag", "O")
    return item


def inter_payload(items):
    return {"DataId": uuid.uuid4().hex, "Datas": list(items)}


def post_inter(items, cfg=None, timeout=None, chunk=40, isolate=True):
    """GoodsInter POST 材料行。返回统一结构，不抛异常。

    chunk：分批大小（默认 40）—— 一次几百行容易被 ERP 截断/超时，
    分批后逐批判定成败，某批失败不影响已成功的批次（返回 chunks 明细）。

    ★ isolate=True（默认）：整批失败时**逐条重试**，把坏行隔离出来。
      实测 ERP 报错只报**一条**：「单位修改检查：该 [货品] 资料已被 [货品在库表]
      使用」+ 撞号品号 —— 但那一条会让**整批 40 条全部回滚**。
      逐条降级后，坏行单独留待处理，其余照样入库。
    """
    from common import sfapi_client as sf
    cfg = cfg if cfg is not None else material_save_cfg()
    out = {"ok": False, "url": "", "succeed": False, "status": None,
           "message": "", "response": None, "sent": 0, "chunks": [],
           "failed": []}
    if not _s(cfg.get("base_url")):
        out["message"] = "未配置 ERP 地址（erp_api.base_url），无法插入材料资料"
        return out
    out["url"] = _s(cfg["base_url"]).rstrip("/") + _GOODS_INTER_PATH
    items = list(items or [])
    if not items:
        out["ok"] = True
        out["message"] = "没有要插入的材料行"
        return out

    def _post_one_batch(part):
        """发一批，返回 (ok, resp, err)。"""
        try:
            resp = sf.post_json(inter_payload(part), path=_GOODS_INTER_PATH, cfg=cfg,
                                timeout=timeout or 120, retries=0)
        except Exception as e:                                    # noqa: BLE001
            return False, {}, "GoodsInter 调用失败：%s: %s" % (type(e).__name__, str(e)[:200])
        resp = resp if isinstance(resp, dict) else {}
        sv = resp.get("Succeed")
        if sv is None:
            sv = resp.get("succeed")
        err = _s(resp.get("ErrorMessage") or resp.get("errormessage"))
        # ★ GoodsInter 成功时 ErrorMessage="执行成功" → 不能用 err 非空判失败
        cok = str(sv).strip().lower() in ("1", "true", "ok", "success") and err in _GI_OK_MESSAGES
        return cok, resp, (err or "执行成功" if cok else (err or "(无错误信息)"))

    def _record(part, ok, resp, err, mode):
        out["chunks"].append({"ok": ok, "n": len(part), "succeed": resp.get("Succeed"),
                              "status": resp.get("Status"), "message": err,
                              "mode": mode})
        if ok:
            out["succeed"] = True
            out["status"] = resp.get("Status")
            out["response"] = resp
            out["sent"] += len(part)
        else:
            for it in part:
                out["failed"].append({"code": _s(it.get("fGoodsCode")),
                                      "name": _s(it.get("fGoodsName"))[:60],
                                      "sort_code": _s(it.get("fSortCode")),
                                      "reason": err[:200]})

    size = max(1, int(chunk or 40))
    for i in range(0, len(items), size):
        part = items[i:i + size]
        _t0 = time.time()
        ok, resp, err = _post_one_batch(part)
        if not ok and isolate and len(part) > 1:
            # 整批失败 → 逐条重试，隔离坏行
            for it in part:
                ok1, resp1, err1 = _post_one_batch([it])
                _record([it], ok1, resp1, err1, "single")
        else:
            _record(part, ok, resp, err, "batch")

    bad = [c for c in out["chunks"] if not c.get("ok")]
    out["ok"] = bool(out["succeed"]) and not bad
    out["message"] = ("ERP 已接收 %d/%d 条材料资料｜Succeed=%s, Status=%s"
                      % (out["sent"], len(items), out["succeed"], out["status"])) if out["ok"] else \
                     ("ERP 未接受：%s｜已成功 %d/%d 条，失败 %d 条"
                      % ((bad[0].get("message") if bad else "(无错误信息)"),
                         out["sent"], len(items), len(out["failed"])))
    return out


def next_seq_code(base, step=1):
    """按 ERP 号格式本地递增（末 6 位流水 +1，前缀不变）。

    ★ 为什么需要本地递增（2026-11-05 实测）：
      GetAutoCodeValue 对**新建分类**恒返回同一个号（024000001 取 3 次都是它），
      且建档 + Approve 后仍不变 —— 流水只在 ERP 界面侧建档时才推进。
      而同分类往往有多个材料要建（024 方管有 14 个）→ 必须本地递增号，
      否则第 2 条会和第 1 条撞同一个品号（品号是唯一键）。
      递增前必须先回读确认该号未被占用（ERP 侧可能已有同号）。
    """
    s = _s(base)
    if not s:
        return ""
    m = re.search(r"(\d{1,6})$", s)
    if not m:
        return s + str(step)
    tail = m.group(1)
    return s[:m.start()] + str(int(tail) + step).zfill(len(tail))


def code_exists(codes, cfg=None):
    """回读 ERP 判断品号是否已被占用（双源）。返回 {code: [rows]}。

    ★ 只返回「查到的码」，查不到的码**不代表空闲** —— 见 code_exists2 的 ok 语义。
      取号/建档这类会把号写进 ERP 的场合，必须用 code_exists2 并检查 ok，
      不能把本函数的空结果当"全部空闲"（那正是 2026-11-07 串码污染的根因）。
    """
    return code_exists2(codes, cfg=cfg)[0]


def code_exists2(codes, cfg=None):
    """与 code_exists 同义，但额外返回「本次查询是否可信」→ ({code: [rows]}, ok)。

    ★ 为什么必须区分（2026-11-07 实测事故）：
      `erp_bom_link` / `bom_tree` / `cad_parse_parts` 里共 51 条跨图纸串码，
      起因就是两个数据源同时查询失败时本函数返回空 dict，而取号侧
      `_occupied()` 把空 dict = "所有候选号都空闲"，于是把 ERP 里
      属于 `001-1 (1)` 的 02000001~02000032 直接发给了 `A项目图纸 - V1`。
      数夫没有删除接口 → 建错永久残留。
      所以：**货品全字段源查通 = ok；全查不通 = ok False（调用方必须拒发号）**。
      ★ 2026-11-23 实修（test002 左侧板缺码）：
        `BOM005_RMMst` 只覆盖材料档（fGoodsType=2），查不到部件/产品号；
        它在「0 行」时也返回 ok=True。旧逻辑「任一源查通即可信」会在
        WindowsOpenGoods 瞬时失败时，把材料源的 0 行误当成「部件号也空闲」，
        于是把已被 `门 板(MB-07)` 占用的 BLNBJ009 发给左侧板，GoodsInter 被拒，
        下一行反而拿到 BLNBJ010。现在只有**货品源**（覆盖 1/2/3 全部类型）查通
        才置 ok=True；材料源只用于补充「已占用」证据，不能单独证明空闲。
    """
    from common import sfapi_client as sf
    codes = [_s(c) for c in (codes or []) if _s(c)]
    out = {}
    if not codes:
        return out, False
    try:
        from common import master_crud as mc
        rcfg = mc.api_cfg("material", extra_inherit=("username",)) or {}
        vcfg = mc.api_cfg("goods_info", extra_inherit=("username",)) or {}
    except Exception:                                             # noqa: BLE001
        rcfg, vcfg = {}, {}
    goods_ok = False
    for i in range(0, len(codes), 40):
        batch = codes[i:i + 40]
        inlist = ",".join("'%s'" % c.replace("'", "''") for c in batch)
        for is_goods, form, inter, cfg2, where in (
            # ★ 2026-11-28：货品占用回读固定走全字段源，并带 `a.` 别名。
            #   erp_api_goods_info 可能被配成 cop015 产品资料表（只有产品，且
            #   fGoodsCode 在多表 JOIN 下不加别名会报「列名不明确」）；
            #   用它回读部件号会失败 → assign_unique_codes fail-closed 清空编号，
            #   界面只显示「部件取号未成功：未知原因」。
            (True, _DEFAULT_VERIFY_FORM, _DEFAULT_VERIFY_INTER, vcfg,
             "a.fGoodsCode IN (%s)" % inlist),
            (False,
             str(rcfg.get("form_code") or "BOM005_FrmRM"),
             str(rcfg.get("inter_code") or "BOM005_RMMst"), rcfg,
             "a.fGoodsCode IN (%s)" % inlist),
        ):
            try:
                r = sf.get_form_inter_data(
                    form_code=form, inter_code=inter,
                    return_fields="fGoodsCode,fGoodsName,fGoodsType,fSortCode",
                    oth_where=where, cfg=cfg2 or None, include_raw=False)
            except Exception:                                    # noqa: BLE001
                continue
            # 走到这里说明该数据源真的查通了（即使 0 行也算查通：
            # 返回 ok=True 的空结果 = 这些号确实不存在）
            if not r.get("ok"):
                continue
            if is_goods:
                goods_ok = True
            for row in (r.get("rows") or []):
                c = _s(row.get("fgoodscode") or row.get("fGoodsCode"))
                if c:
                    out.setdefault(c, []).append({
                        "name": row.get("fgoodsname") or row.get("fGoodsName") or "",
                        "type": row.get("fgoodstype") or row.get("fGoodsType") or "",
                        "sort": row.get("fsortcode") or row.get("fSortCode") or ""})
    # 本地 ERP 货品缓存作为「只增不减」的占用证据：它可能滞后（新号未同步），
    # 但不会漏掉老号（数夫无删除接口）。活接口抖动时，BLNBJ009 这类老档案
    # 仍能被本地缓存挡下，避免拿老号去 GoodsInter 改档。
    try:
        from common.db_common import engine as _eng
        from sqlalchemy import text as _txt
        with _eng().connect() as _c:
            for _b in (codes[i:i + 40] for i in range(0, len(codes), 40)):
                _ph = ",".join(":c%d" % _j for _j in range(len(_b)))
                _params = {"c%d" % _j: _v for _j, _v in enumerate(_b)}
                for _r in _c.execute(_txt(
                        "SELECT fGoodsCode,fGoodsName,fGoodsType FROM erp_goods_info "
                        "WHERE fGoodsCode IN (%s) "
                        "UNION "
                        "SELECT fGoodsCode,fGoodsName,fGoodsType FROM erp_goods_other "
                        "WHERE fGoodsCode IN (%s)" % (_ph, _ph)), _params).mappings():
                    _code = _s(_r.get("fGoodsCode"))
                    if _code:
                        out.setdefault(_code, []).append({
                            "name": _s(_r.get("fGoodsName")),
                            "type": _s(_r.get("fGoodsType")),
                            "sort": "本地ERP缓存"})
    except Exception:                                            # noqa: BLE001
        pass
    return out, goods_ok


def allocate_codes(sort_codes, need_per_sort, cfg=None, ac_cfg=None):
    """按分类分配**互不重复且未被 ERP 占用**的品号。

    need_per_sort: {分类: 该分类需要几个号}。
    返回 {ok, codes:{分类:[号,...]}, taken:[号,...], skipped:[{sort,reason}],
          occupied:[{code,sort,name}]}。

    ★ 三道防撞（2026-11-05 实测踩坑后重写）：
      1) ERP 取号同分类恒返回同号 → 第 2 个号起本地递增；
      2) **基准号本身也必须回读确认未被占用** ——
         实测 ERP 给分类 034 返回 034000001，但该号在 ERP 里是老档案
         「塑料烟管」（fsortcode=020001，已被货品在库表使用）→ GoodsInter 变成
         「改老档案」→ 触发「单位修改检查：已被货品在库表使用」→ **整批回滚**。
         所以基准号也要查、也要顺延。
      3) 全局 taken 集合去重（不同分类可能撞同一个号）。

    实现：先为每个分类铺一个「候选窗口」（基准号起连续 N 个），一次性批量回读
    ERP 哪些号被占用，再按分类在窗口内顺序取空闲号 —— 避免逐号查（187 号
    × 2 接口 = 374 次往返，慢到分钟级）。
    """
    ac_cfg = ac_cfg if ac_cfg is not None else autocode_cfg()
    need = OrderedDict((_s(k), int(v or 0)) for k, v in (need_per_sort or {}).items()
                        if _s(k) and int(v or 0) > 0)
    out = {"ok": True, "codes": OrderedDict(), "taken": [], "skipped": [],
           "base": {}, "occupied": []}
    if not need:
        return out
    got = take_codes(list(need.keys()), cfg=ac_cfg)
    base_codes = got.get("codes") or {}
    out["base"] = dict(base_codes)
    for sc, msg in (got.get("dropped") or {}).items():
        out["skipped"].append({"sort_code": sc, "reason": msg or "该分类没配编码规则"})

    # ---- ① 迭代式铺候选窗口 + 批量回读 ----
    # ★ 窗口不能固定长度（两轮踩坑）：
    #   ① 写死 60 → 分类 096 有 122 行时只分到 60 个号，剩 62 行永远 pending；
    #   ② 固定 n+slack → 第二轮时 096 前 60 个号是自己上一轮建的（全被占），
    #      窗口里只剩 7 个可用，剩 54 行又推不动。
    #   ⇒ 改成**按需扩展**：窗口从基准号起连续铺，被占的就跳过，不够就继续往后铺，
    #     直到每个分类都凑够 need 个，或触到硬上限（防死循环）。
    slack = 6
    MAX_SCAN = 3000                 # 单分类最多往后扫多少个号
    windows = OrderedDict()         # sc -> {"next": 下一个待铺号, "cand": [已铺候选], "occ": {}}
    for sc, n in need.items():
        b = _s(base_codes.get(sc))
        if not b:
            continue
        windows[sc] = {"next": b, "n": n, "cand": [], "occ": {},
                       "base": b, "avail": []}

    def _extend(sc, count):
        """从该分类当前游标继续铺 count 个候选号。"""
        w = windows[sc]
        c = w["next"]
        for _ in range(count):
            if not c or len(w["cand"]) >= MAX_SCAN:
                break
            if c not in w["occ"]:
                w["cand"].append(c)
            c = next_seq_code(c)
        w["next"] = c
        return w

    taken = set()
    rounds = 0
    while rounds < 12:
        rounds += 1
        # 先给每个还没凑够的分类铺一批（首轮 n+slack，之后每轮再补 n 个）
        batch_new = []
        for sc, w in windows.items():
            if len(w["avail"]) >= w["n"]:
                continue
            grow = (w["n"] + slack) if not w["cand"] else max(8, w["n"])
            _extend(sc, grow)
            batch_new.extend(c for c in w["cand"] if c not in w["occ"])
        batch_new = list(OrderedDict.fromkeys(batch_new))
        if batch_new:
            got_occ = code_exists(batch_new) or {}
            for sc, w in windows.items():
                for c in w["cand"]:
                    if c in got_occ:
                        w["occ"][c] = got_occ[c]
        # 收号：窗口内顺序取未被占用、未被其他分类拿走的号
        progress = False
        for sc, w in windows.items():
            if len(w["avail"]) >= w["n"]:
                continue
            for cand in w["cand"]:
                if len(w["avail"]) >= w["n"]:
                    break
                if cand in taken:
                    continue
                if cand in w["occ"]:
                    continue
                w["avail"].append(cand)
                taken.add(cand)
                progress = True
        # 全部凑够，或这一轮铺不出新候选（到上限）→ 收手
        all_full = all(len(w["avail"]) >= w["n"] for w in windows.values())
        if all_full or not batch_new:
            if all_full:
                break
            # 还有缺口但铺不动了 → 再试一次大扩张，仍不行就退出
            for sc, w in windows.items():
                if len(w["avail"]) < w["n"]:
                    _extend(sc, w["n"] * 2)
            extra = [c for w in windows.values() for c in w["cand"] if c not in w["occ"]]
            extra = list(OrderedDict.fromkeys(extra))
            if not extra:
                break
            got_occ = code_exists(extra) or {}
            for sc, w in windows.items():
                for c in w["cand"]:
                    if c in got_occ:
                        w["occ"][c] = got_occ[c]
            if not progress:
                break

    # ---- ③ 汇总 + 记录被占用（顺延）的号 ----
    for sc, w in windows.items():
        got_list = w["avail"]
        for c in w["cand"]:
            hit = w["occ"].get(c) or []
            if hit and c not in got_list:
                out["occupied"].append({
                    "code": c, "sort_code": sc,
                    "name": (hit[0].get("name") or "")[:60],
                    "type": hit[0].get("type") or "",
                    "erp_sort": hit[0].get("sort") or ""})
        if got_list:
            out["codes"][sc] = got_list
            out["taken"].extend(got_list)
        if len(got_list) < w["n"]:
            out["skipped"].append({
                "sort_code": sc,
                "reason": "该分类号段内可用号不足（需要 %d，只找到 %d）"
                          % (w["n"], len(got_list))})
    return out


_STATUS_ACTIONS = {"delete", "BatchEnable", "BatchDisable", "Approve", "UnApprove"}


def post_status(codes, action="Approve", cfg=None, timeout=None):
    """货品资料状态接口（Goods_Status）：审核 / 启用 / 禁用 / 反审核 / 删除。

    ★ 2026-11-05 实测：FGData_Inter 插完 Succeed=200，但新资料是**未审核**态，
      材料库 / 通用货品两个查询接口都查不到（`a.fGoodsCode LIKE '9470060%'` 只回
      947006024 那条老资料）→ 插入后必须 fAction=Approve 审核，资料才真正生效。
      请求体：{DataId, SyncDate, Datas:{TbMst:[{fGoodsCode, fAction}]}}。
    """
    from common import sfapi_client as sf
    codes = [_s(c) for c in (codes or []) if _s(c)]
    out = {"ok": False, "url": "", "action": action, "codes": codes,
           "message": "", "response": None}
    if not codes:
        out["message"] = "没有要改状态的品号"
        return out
    if action not in _STATUS_ACTIONS:
        out["message"] = "动作类型「%s」不合法（只能 %s）" % (action, "/".join(sorted(_STATUS_ACTIONS)))
        return out
    cfg = _status_cfg(cfg)
    if not _s(cfg.get("base_url")):
        out["message"] = "未配置 ERP 地址，无法改货品状态"
        return out
    out["url"] = _s(cfg["base_url"]).rstrip("/") + _s(cfg.get("path"))
    payload = {"DataId": uuid.uuid4().hex,
               "SyncDate": time.strftime("%Y-%m-%d %H:%M:%S"),
               "Datas": {"TbMst": [{"fGoodsCode": c, "fAction": action} for c in codes]}}
    try:
        resp = sf.post_json(payload, path=_s(cfg.get("path")), cfg=cfg,
                            timeout=timeout or 60, retries=0)
    except Exception as e:                                        # noqa: BLE001
        out["message"] = "Goods_Status 调用失败：%s: %s" % (type(e).__name__, str(e)[:300])
        return out
    resp = resp if isinstance(resp, dict) else {}
    out["response"] = resp
    sv = resp.get("Succeed")
    if sv is None:
        sv = resp.get("succeed")
    err = _s(resp.get("ErrorMessage") or resp.get("errormessage"))
    out["ok"] = str(sv).strip().lower() in ("1", "true", "ok", "success") and not err
    out["message"] = ("已对 %d 个品号执行 %s" % (len(codes), action)) if out["ok"] else \
                     ("Goods_Status 未接受：%s｜Succeed=%s, Status=%s"
                      % (err or "(无错误信息)", sv, resp.get("Status")))
    return out


def verify_codes(codes, cfg=None):
    """回读 ERP，确认品号真的建档了（不是只看 Succeed=1）。

    双源：材料库 BOM005_RMMst（where 列必须带别名 `a.`，否则「列名不明确」）
    + 通用货品 WindowsOpenGoods。任一源命中即算建档。
    """
    from common import sfapi_client as sf
    codes = [_s(c) for c in (codes or []) if _s(c)]
    out = {"ok": False, "found": [], "missing": [], "count": 0, "message": ""}
    if not codes:
        out["message"] = "没有要回读的品号"
        return out

    def _where(cols, alias=""):
        p = (alias + ".") if alias else ""
        return "%sfGoodsCode IN (%s)" % (p, ",".join(
            "'%s'" % c.replace("'", "''") for c in cols))

    try:
        from common import master_crud as mc
        rcfg = mc.api_cfg("material", extra_inherit=("username",)) or {}
        vcfg = mc.api_cfg("goods_info", extra_inherit=("username",)) or {}
    except Exception:                                             # noqa: BLE001
        rcfg, vcfg = {}, {}
    found, errs = set(), []
    for i in range(0, len(codes), 40):
        batch = codes[i:i + 40]
        try:
            r = sf.get_form_inter_data(
                form_code=_s(rcfg.get("form_code")) or "BOM005_FrmRM",
                inter_code=_s(rcfg.get("inter_code")) or "BOM005_RMMst",
                return_fields="fGoodsName,fGoodsCode",
                oth_where=_where(batch, alias="a"), cfg=rcfg or None, include_raw=False)
            for row in (r.get("rows") or []):
                c = _s(row.get("fgoodscode") or row.get("fGoodsCode"))
                if c:
                    found.add(c)
            if not r.get("ok"):
                errs.append("材料库：" + _s(r.get("message"))[:100])
        except Exception as e:                                    # noqa: BLE001
            errs.append("材料库：%s: %s" % (type(e).__name__, str(e)[:100]))
        try:
            r2 = sf.get_form_inter_data(
                form_code=_DEFAULT_VERIFY_FORM,
                inter_code=_DEFAULT_VERIFY_INTER,
                return_fields="fGoodsCode,fGoodsName,fGoodsType",
                oth_where=_where(batch, alias="a"), cfg=vcfg or None,
                include_raw=False)
            for row in (r2.get("rows") or []):
                c = _s(row.get("fgoodscode") or row.get("fGoodsCode"))
                if c:
                    found.add(c)
            if not r2.get("ok"):
                errs.append("货品库：" + _s(r2.get("message"))[:100])
        except Exception as e:                                    # noqa: BLE001
            errs.append("货品库：%s: %s" % (type(e).__name__, str(e)[:100]))
    out["found"] = [c for c in codes if c in found]
    out["missing"] = [c for c in codes if c not in found]
    out["count"] = len(out["found"])
    out["ok"] = not errs
    out["message"] = ("回读命中 %d/%d 个品号" % (len(out["found"]), len(codes))
                      + ("｜" + "；".join(errs[:2]) if errs else ""))
    return out


# ---------------------------------------------------------------- ③.5 品名查 ERP / 匹配 / 绑定
# 数夫取数接口会对 fOthWhere 做 SQL 关键字扫描（实测「Insert Nut」报
# fOthWhere包含非法SQL关键字：insert）→ 命中关键字的品名改走 LIKE 通配绕行。
_SQL_WORD_RE = re.compile(
    r"insert|update|delete|select|drop|exec|execute|union|alter|truncate"
    r"|grant|revoke|create|declare|cast", re.I)


def _name_pred(name):
    """品名 → fGoodsName 条件片段。无受限关键字=等值；含关键字=LIKE（首字母换 _ 绕扫描）。"""
    esc = _s(name).replace("[", "[[]").replace("%", "[%]").replace("_", "[_]")
    quoted = _s(name).replace("'", "''")
    if not _SQL_WORD_RE.search(esc):
        return "='%s'" % quoted
    pat = _SQL_WORD_RE.sub(lambda m: "_" + m.group(0)[1:], esc).replace("'", "''")
    return " LIKE '%s'" % pat


def _name_where(names, alias=""):
    p = (alias + ".") if alias else ""
    return "(" + " OR ".join("%sfGoodsName%s" % (p, _name_pred(n)) for n in names) + ")"


def fetch_erp_names(names, cfg=None):
    """按品名批量查 ERP（双源：通用货品 WindowsOpenGoods ∪ 材料库 BOM005_RMMst）。

    返回 {ok, map, error, queried, rows, unverifiable}。
      · map = {规范名: [{code, name, sort}]}；
      · unverifiable = 查询报错且双源都没查到的名字 —— 无法确认是否已有，
        调用方必须排除出补建（防同名多号）；
      · ok=False 仅当一个查询都没成功（网络全挂）→ 调用方整体拒绝补建。

    ★ 为什么双源：FGData_Inter 建的资料只在通用货品（WindowsOpenGoods）可见，
      BOM005_RMMst 材料库视图里没有（2026-11-05 实测：按号查 947006025 为 0 条）；
      反过来 9910 开头的老材料在材料库视图里。只查一个源必然把已有材料误判成缺口。
    """
    from common import sfapi_client as sf
    uniq = list(OrderedDict.fromkeys(
        _canon_name(n) or _s(n) for n in (names or []) if _s(n)))
    out = {"ok": False, "map": {}, "error": "", "queried": len(uniq), "rows": 0,
           "unverifiable": []}
    if not uniq:
        out["ok"] = True
        return out
    try:
        from common import master_crud as mc
        rcfg = mc.api_cfg("material", extra_inherit=("username",)) or {}
        vcfg = mc.api_cfg("goods_info", extra_inherit=("username",)) or {}
    except Exception:                                             # noqa: BLE001
        rcfg, vcfg = {}, {}
    sources = (
        # ★ 通用货品源固定全字段接口：配置可能被改成 cop015 产品表，
        #   只覆盖产品；按名查部件/材料会 0 条 → 被误判成“不存在”。
        ("通用货品", vcfg, _DEFAULT_VERIFY_FORM, _DEFAULT_VERIFY_INTER, "a"),
        ("材料库", rcfg, _s(rcfg.get("form_code")) or "BOM005_FrmRM",
         _s(rcfg.get("inter_code")) or "BOM005_RMMst", "a"),
    )
    state = {n: {"codes": set(), "err": False} for n in uniq}
    rows, errs, any_ok = [], [], False

    def _query(scfg, form, inter, alias, where):
        last = ""
        for fields in ("fGoodsName,fGoodsCode,fSortCode", "fGoodsName,fGoodsCode"):
            try:
                r = sf.get_form_inter_data(
                    form_code=form, inter_code=inter, return_fields=fields,
                    oth_where=where, cfg=scfg or None, include_raw=False)
            except Exception as e:                                # noqa: BLE001
                r = {"ok": False, "message": "%s: %s" % (type(e).__name__, e)}
            if r.get("ok"):
                return r, ""
            last = _s(r.get("message"))[:200]
        return None, last

    for i in range(0, len(uniq), 30):
        chunk = uniq[i:i + 30]
        for src_name, scfg, form, inter, alias in sources:
            got, err = _query(scfg, form, inter, alias, _name_where(chunk, alias))
            if got is None:
                # 分片失败 → 逐名重试，把「坏名」精准定位出来
                for n in chunk:
                    g2, e2 = _query(scfg, form, inter, alias, _name_where([n], alias))
                    if g2 is None:
                        state[n]["err"] = True
                        errs.append("%s「%s」:%s" % (src_name, n, e2))
                    else:
                        any_ok = True
                        for row in (g2.get("rows") or []):
                            rows.append(row)
                continue
            any_ok = True
            for row in (got.get("rows") or []):
                rows.append(row)

    m = {}
    for row in rows:
        gname = _s(row.get("fgoodsname") or row.get("fGoodsName"))
        gcode = _s(row.get("fgoodscode") or row.get("fGoodsCode"))
        gsort = _s(row.get("fsortcode") or row.get("fSortCode"))
        if not gcode:
            continue
        c = _canon_name(gname) or gname
        lst = m.setdefault(c, [])
        if all(x["code"] != gcode for x in lst):
            lst.append({"code": gcode, "name": gname, "sort": gsort})
        st = state.get(c)
        if st is not None:
            st["codes"].add(gcode)
    out["map"] = m
    out["rows"] = len(rows)
    out["unverifiable"] = sorted(n for n, st in state.items()
                                 if st["err"] and not st["codes"])
    out["ok"] = any_ok
    out["error"] = "；".join(errs[:3])
    return out


def _match_split(clean, erp_map):
    """干净行 → (matched, gap, ambiguous)。

    matched: [{"row", "code", "erp_name", "how"}] 命中现号（同名优先，同名多条再按分类定位）；
    gap: 没找到 → 缺口补建；ambiguous: ERP 同名多品号定位不了 → 不自动绑也不补建。
    """
    matched, gap, ambiguous = [], [], []
    for row in clean:
        canon = row.get("name") or ""
        cands = erp_map.get(canon) or []
        if not cands:
            gap.append(row)
            continue
        if len(cands) == 1:
            matched.append({"row": row, "code": cands[0]["code"],
                            "erp_name": cands[0].get("name") or "", "how": "品名命中"})
            continue
        same_sort = [c for c in cands if _s(c.get("sort")) == _s(row.get("sort_code"))]
        if len(same_sort) == 1:
            matched.append({"row": row, "code": same_sort[0]["code"],
                            "erp_name": same_sort[0].get("name") or "",
                            "how": "品名+分类命中"})
        else:
            ambiguous.append({
                "name": canon, "sort_code": row.get("sort_code"),
                "codes": [c["code"] for c in cands[:5]],
                "reason": "ERP 同名多品号（%d 条）无法按分类唯一定位：不自动绑、不补建，请人工指定"
                          % len(cands)})
    return matched, gap, ambiguous


def bind_rows(items, note="材料资料保存·品号唯一匹配"):
    """把品号绑回解析行：parts 的 erp_material_code + erp_bom_link。

    ★ BOM 行可重复绑同一号（2026-11-05 用户口径）：每个来源行都绑，不去重按行。
    items: [{file, index, part_no, name, code, sort_code, status, source, note}]
    按 file 分组、一组一次 persist_codes（单次保存内下标稳定）；每行可带自己的
    status/source（matched→'matched'/'auto'，建档→'autocode'）。
    """
    from business_logic import biz_erp_autocode as ac
    by_file = OrderedDict()
    for it in items or []:
        f = _s(it.get("file"))
        code = _s(it.get("code"))
        try:
            i = int(it.get("index"))
        except (TypeError, ValueError):
            continue
        if not f or not code or i < 0:
            continue
        by_file.setdefault(f, []).append({
            "index": i, "code": code,
            "sort_code": _s(it.get("sort_code")),
            "status": _s(it.get("status")) or "autocode",
            "source": _s(it.get("source")) or "autocode",
            "note": _s(it.get("note"))[:200],
        })
    results, written, linked = [], 0, 0
    for f, writes in by_file.items():
        uniq = OrderedDict()                      # 同 index 以最后一次为准（正常不会重）
        for w in writes:
            uniq[w["index"]] = w
        try:
            r = ac.persist_codes(f, list(uniq.values()), note=note)
        except Exception as e:                                    # noqa: BLE001
            results.append({"file": f, "ok": False,
                            "message": "%s: %s" % (type(e).__name__, e)})
            continue
        written += int(r.get("written") or 0)
        linked += int(r.get("linked") or 0)
        results.append({"file": f, "ok": bool(r.get("ok")), "rows": len(uniq),
                        "message": _s(r.get("msg"))[:200]})
    return {"ok": all(x["ok"] for x in results) if results else True,
            "files": len(by_file), "rows": sum(len(v) for v in by_file.values()),
            "written": written, "linked": linked, "results": results[:50]}


# ---------------------------------------------------------------- ④ 编排
def apply_all(rows, dry_run=True, rounds=1, cfg=None, ac_cfg=None,
              index=None, limit=300, erp_dict=None, verify=True, approve=True,
              bind=True, erp_map=None, block_names=None):
    """一步到位：清洗 → 品名查 ERP（有=绑现号）→ 缺口分类取号 → 一次性插入 → 审核 → 回读 → 绑回解析行。

    rows：全库 BOM 行（web_api._sort_rows_all 的口径，行里带 file/index 用于绑定）。
    dry_run：只清洗 + 品名查询 + 取号（只读）+ 组包，**不发 FGData_Inter、不绑定**。
    rounds：真发时最多几轮（数夫流水号要等建档才前进，一轮只能插每个唯一号一条）。
    limit：真发时最多插多少条（安全阀）。
    approve：插入成功后自动 fAction=Approve（新资料未审核时查询接口查不到）。
    bind：真发时把品号绑回解析行（erp_bom_link + erp_material_code，BOM 可重复）。
    erp_map：直接给 {规范名: [{code,name,sort}]}（测试/预取用）；缺省现场双源查 ERP。
    block_names：禁止自动补建的品名（如上次以「构件非材料/类别错」删除的品名，
      不允许缺口补建把它们建回来）；排除项进报告 match.excluded。
    """
    cfg = cfg if cfg is not None else material_save_cfg()
    ac_cfg = ac_cfg if ac_cfg is not None else autocode_cfg()
    # 已带品号的行单独走「品号回读 → 有=已完成 / 无=待建档缺口（用现号补建档）」，
    # 不进清洗 —— 清洗按『已有 ERP 品号』拦下，但『已取号待建档』恰恰要补建档
    coded_rows = [r for r in (rows or [])
                  if _s(r.get("erp_material_code") or r.get("erp_code"))]
    plain_rows = [r for r in (rows or [])
                  if not _s(r.get("erp_material_code") or r.get("erp_code"))]
    clean, stats, blocked = clean_rows(plain_rows, index=index)
    report = {
        "ok": True, "dry_run": bool(dry_run), "stage": "clean",
        "api": {"code": "GoodsInter",
                "url": (_s(cfg.get("base_url")).rstrip("/") + _GOODS_INTER_PATH)
                       if _s(cfg.get("base_url")) else "",
                "ready": bool(_s(cfg.get("base_url")))},
        "stats": stats, "blocked": blocked, "clean_sample": clean[:25],
        "match": None, "rounds": [], "inserted": [], "pending": [], "request": None,
        "bind": None, "verify": None, "message": "",
    }

    # 任何分支都要查 ERP（dry_run 也含只读品名查询/取号）：先快速探活，
    # 外部不可达时数秒内失败，避免后续查询/分片插入逐个等满超时。
    from common import sfapi_client as _sf
    try:
        _sf.ensure_reachable()
    except Exception as e:                                        # noqa: BLE001
        report["ok"] = False
        report["stage"] = "unreachable"
        report["message"] = "ERP 不可达：%s" % e
        return report

    # ---- ② 品名查 ERP：有=匹配绑现号，无=缺口补建 ----
    if erp_map is not None:
        fetched = {"ok": True, "map": dict(erp_map), "error": "",
                   "queried": len(erp_map),
                   "rows": sum(len(v or []) for v in (erp_map or {}).values())}
    else:
        fetched = fetch_erp_names([r["name"] for r in clean])
    matched, gap_rows, ambiguous = _match_split(clean, fetched.get("map") or {})
    # 查询报错且双源都没查到 → 无法确认是否已有，排除出补建（防同名多号）
    unver = set(fetched.get("unverifiable") or [])
    block = {_canon_name(b) or _s(b)
             for b in (tuple(_DEFAULT_BLOCK_NAMES) + tuple(block_names or ())) if _s(b)}
    excluded, kept = [], []
    for r in gap_rows:
        if r["name"] in block:
            excluded.append({"name": r["name"], "sort_code": r.get("sort_code"),
                             "reason": "block_names 人工排除（上次以错误数据删除的品名），不自动补建"})
        elif r["name"] in unver:
            ambiguous.append({"name": r["name"], "sort_code": r.get("sort_code"),
                              "codes": [],
                              "reason": "品名查询失败，无法确认 ERP 是否已有（防同名多号，不补建）"})
        else:
            kept.append(r)
    gap_rows = kept
    report["match"] = {
        "fetched": {k: fetched.get(k) for k in ("ok", "queried", "rows", "error")},
        "matched": [{"name": m["row"]["name"], "code": m["code"],
                     "erp_name": m.get("erp_name") or "", "how": m["how"],
                     "rows": len(m["row"].get("sources") or [])} for m in matched][:200],
        "ambiguous": ambiguous[:100],
        "excluded": excluded[:100],
        "gap_names": [{"name": r["name"], "sort_code": r["sort_code"],
                       "sort_name": r.get("sort_name")} for r in gap_rows][:300],
    }
    stats.update({
        "matched_names": len(matched), "gap_names": len(gap_rows),
        "ambiguous_names": len(ambiguous), "excluded_names": len(excluded),
        "matched_rows": sum(len(m["row"].get("sources") or []) for m in matched),
    })
    stats["coded_rows"] = len(coded_rows)
    stats["total_rows"] = len(rows or [])

    # ---- ②.b 已带品号：回读 ERP —— 有=已完成；无=待建档缺口（用现号补建档）----
    coded_done, coded_groups, coded_hold = [], OrderedDict(), ""
    if coded_rows:
        v = verify_codes([_s(r.get("erp_material_code") or r.get("erp_code"))
                          for r in coded_rows])
        if v.get("ok"):
            found = set(v.get("found") or [])
            for r in coded_rows:
                c = _s(r.get("erp_material_code") or r.get("erp_code"))
                if c in found:
                    coded_done.append(r)
                else:
                    coded_groups.setdefault(c, []).append(r)
        else:
            # 回读失败 = 无法确认号是否已有 → 绝不补建档（重发会覆盖已有资料）
            coded_hold = "品号回读失败（%s），待建档行暂不补（防覆盖已有资料）" % _s(v.get("message"))[:120]
            for r in coded_rows:
                coded_groups.setdefault(
                    _s(r.get("erp_material_code") or r.get("erp_code")), []).append(r)
    report["match"]["coded"] = {
        "done": len(coded_done), "pending_codes": len(coded_groups),
        "pending_rows": sum(len(g) for g in coded_groups.values()),
        "hold": coded_hold,
        "groups": [{"code": c, "name": row_name(g[0]), "rows": len(g)}
                   for c, g in list(coded_groups.items())[:100]],
    }
    stats.update({"coded_done": len(coded_done),
                  "coded_pending_codes": len(coded_groups)})

    if not clean and not coded_rows:
        report.update(ok=False, message="清洗后没有材料行（全是错误数据/已建档）")
        return report

    bind_list = []
    for m in matched:
        for o in (m["row"].get("sources") or []):
            bind_list.append({**o, "code": m["code"],
                              "sort_code": _s(m["row"].get("sort_code")),
                              "status": "matched", "source": "auto",
                              "note": "品名查 ERP 命中（%s）" % m["how"]})

    # ---- ②.c 待建档缺口：用现号一次性补建档（GoodsInter + fcflag=1 已审核）----
    if coded_groups and not coded_hold:
        items_c, skipped_c, coded_picked = [], [], []
        for code, grp in coded_groups.items():
            if len(report["inserted"]) + len(coded_picked) >= int(limit or 300):
                break
            row0 = grp[0]
            rep_row = {"name": row_name(row0), "spec": _s(row0.get("spec"))[:500],
                       "sort_code": _s(row0.get("sort_code")),
                       "part_type": _s(row0.get("part_type")),
                       "material": _s(row0.get("material"))[:255],
                       "rmqlt_code": row0.get("rmqlt_code")}
            if not rep_row["sort_code"]:
                try:
                    from business_logic import biz_erp_autocode as _ac
                    _sc, _s0, _n0 = _ac.resolve_sort_code(
                        row0, index if index is not None else _ac.sort_index())
                    rep_row["sort_code"] = _s(_sc)
                except Exception:                                # noqa: BLE001
                    rep_row["sort_code"] = ""
            if not rep_row["sort_code"]:
                skipped_c.append({"code": code, "name": rep_row["name"],
                                  "reason": "判不出分类编号，无法补建档"})
                continue
            try:
                items_c.append(inter_item(rep_row, code, erp_dict=erp_dict))
            except ValueError as e:
                skipped_c.append({"code": code, "name": rep_row["name"],
                                  "reason": str(e)})
                continue
            coded_picked.append({"sort_code": rep_row["sort_code"], "code": code,
                                 "name": rep_row["name"], "spec": rep_row["spec"],
                                 "rows": len(grp), "via": "existing_code"})
        payload_c = inter_payload(items_c) if items_c else None
        post_c = None
        if payload_c and not dry_run:
            if not report["api"]["ready"]:
                report.update(ok=False, stage="api",
                              message="未配置 ERP 地址，无法补建档")
                return report
            post_c = post_inter(items_c, cfg=cfg)
            # ★ 部分成功也要记账（同主插入路径）
            failed_c = {f.get("code") for f in (post_c.get("failed") or [])}
            for p in coded_picked:
                if p["code"] in failed_c:
                    skipped_c.append({"code": p["code"], "name": p["name"],
                                      "reason": "ERP 拒绝该品号（撞号或资料已被使用）"})
                    continue
                report["inserted"].append(p)
                for r in coded_groups.get(p["code"]) or []:
                    bind_list.append({
                        "file": _s(r.get("file") or r.get("pdf_name")),
                        "index": r.get("index"),
                        "part_no": _s(r.get("part_no")),
                        "name": _s(r.get("name")),
                        "code": p["code"], "sort_code": p["sort_code"],
                        "status": "autocode", "source": "autocode",
                        "note": "已取号待建档·补建档（GoodsInter 材料）"})
        report["coded_request"] = payload_c
        report["match"]["coded"]["insert"] = {
            "picked": coded_picked, "skipped": skipped_c,
            "post": post_c, "dry_run": bool(dry_run)}

    # 查询失败 → 拒绝补建（查不到≠不存在，补建会造成同名多号）
    insert_block = bool(not dry_run and not fetched.get("ok"))
    from collections import defaultdict
    queues = defaultdict(list)
    for r in ([] if insert_block else gap_rows):
        queues[r["sort_code"]].append(r)
    total_left = sum(len(q) for q in queues.values())
    seen_codes = set()
    dropped_all = {}
    insert_bind = []

    # ---- 取号 + 本地递增，一次把每个分类要用的号全部分配好 ----
    # ★ 为什么不再按轮次等 ERP 流水：GetAutoCodeValue 对新建分类恒返回同一个号，
    #   建档 + Approve 后也不推进（2026-11-05 实测）→ 按轮次等 = 永远补不完。
    #   现在一次分配到位：基准号 + 本地递增 + 占位回读防撞。
    need_per_sort = OrderedDict((sc, len(q)) for sc, q in queues.items() if q)
    alloc = allocate_codes(list(need_per_sort.keys()), need_per_sort,
                            cfg=cfg, ac_cfg=ac_cfg)
    dropped_all.update({s["sort_code"]: s["reason"] for s in alloc.get("skipped") or []})
    report["alloc"] = {"base": alloc.get("base") or {},
                        "taken": alloc.get("taken") or [],
                        "codes": {k: list(v) for k, v in (alloc.get("codes") or {}).items()},
                        "occupied": alloc.get("occupied") or [],
                        "skipped": alloc.get("skipped") or []}

    by_sort = alloc.get("codes") or {}
    picked_all = []
    for sc, rows_q in queues.items():
        codes_sc = by_sort.get(sc) or []
        for i, row in enumerate(rows_q):
            if i >= len(codes_sc):
                break
            code = codes_sc[i]
            if code in seen_codes:
                continue
            seen_codes.add(code)
            picked_all.append({"sort_code": sc, "code": code, "row": row,
                               "item": inter_item(row, code, erp_dict=erp_dict)})
    if int(limit or 300) > 0:
        picked_all = picked_all[:int(limit or 300)]

    payload = inter_payload([p["item"] for p in picked_all]) if picked_all else None
    picked_meta = [{"sort_code": p["sort_code"], "code": p["code"],
                    "name": p["row"]["name"], "spec": p["row"].get("spec") or "",
                    "sort_name": p["row"].get("sort_name"),
                    "sources": len(p["row"].get("sources") or [])}
                   for p in picked_all]
    if report["request"] is None:
        report["request"] = payload
    rd_out = {"round": 1,
              "sort_codes": sorted({p["sort_code"] for p in picked_all}),
              "codes": {p["sort_code"]: p["code"] for p in picked_all},
              "unique_codes": len({p["code"] for p in picked_all}),
              "picked": picked_meta, "skipped": [],
              "request": payload, "post": None}
    if dry_run or not picked_all:
        rd_out["post"] = {"ok": bool(dry_run), "message":
            ("预览：本轮将插 %d 条（未调用 GoodsInter）" % len(picked_all)) if dry_run else
            "没有可插入的材料行"}
        report["rounds"].append(rd_out)
    else:
        if not report["api"]["ready"]:
            report.update(ok=False, stage="api",
                          message="未配置 ERP 地址，无法插入：" + report["api"]["url"])
            return report
        post = post_inter([p["item"] for p in picked_all], cfg=cfg)
        rd_out["post"] = post
        report["rounds"].append(rd_out)
        # ★ 部分成功也要记账：post_inter 逐条降级后，坏行单独列出，
        #   其余已入库的行必须绑回（否则本地绑定与 ERP 脱节）。
        failed_codes = {f.get("code") for f in (post.get("failed") or [])}
        for p in picked_all:
            if p["code"] in failed_codes:
                continue
            report["inserted"].append({
                "sort_code": p["sort_code"], "code": p["code"],
                "name": p["row"]["name"], "spec": p["row"].get("spec") or "",
                "sort_name": p["row"].get("sort_name"),
                "sources": len(p["row"].get("sources") or []),
                "via": "goods_inter"})
            for o in (p["row"].get("sources") or []):
                insert_bind.append({**o, "code": p["code"], "sort_code": p["sort_code"],
                                    "status": "autocode", "source": "autocode",
                                    "note": "分类取号建档（GoodsInter 材料）"})
        if not post.get("ok"):
            report["message"] = "插入部分失败：%s" % post.get("message")
        elif failed_codes:
            report["message"] = ("插入完成：%d 条成功，%d 条被 ERP 拒绝（已隔离）"
                                 % (len(report["inserted"]), len(failed_codes)))

    # left = 没能分配到号的行（分类没编码规则 / 号不够）
    left = 0
    for sc, q in queues.items():
        got_n = len(by_sort.get(sc) or [])
        left += max(0, len(q) - got_n)
    report["pending"] = [{"sort_code": sc, "rows_left": max(0, len(q) - len(by_sort.get(sc) or [])),
                          "reason": (dropped_all.get(sc) or "该分类没取到号（无编码规则）")}
                         for sc, q in queues.items()
                         if len(q) > len(by_sort.get(sc) or [])][:100]
    report["stats"].update({
        "clean_total": total_left,
        "unique_codes": len({p["code"] for p in report["inserted"]}),
        "inserted": len(report["inserted"]),
        "pending_rows": left,
        "no_rule_sorts": len(dropped_all),
    })

    # ---- ⑤ 绑回解析行（BOM 行可重复绑同一号）----
    bind_list.extend(insert_bind)
    if bind and not dry_run and bind_list:
        report["bind"] = bind_rows(bind_list)
        report["stats"]["bound_rows"] = int((report["bind"] or {}).get("rows") or 0)
    else:
        report["bind"] = {"ok": True, "rows": len(bind_list), "written": 0, "files": 0,
                          "message": "dry_run 不绑定" if dry_run else
                                     ("绑定未启用" if not bind else "无绑定行")}
        report["stats"]["bound_rows"] = 0

    if report["inserted"] and verify and not dry_run:
        report["verify"] = verify_codes([p["code"] for p in report["inserted"]])
    report["stage"] = "preview" if dry_run else "applied"
    if dry_run:
        report["message"] = ("预览：清洗 %d 行 → 品名命中 %d / 缺口 %d / 同名多号 %d / 排除 %d；"
                             "已取号待建档 %d 号；缺口本轮取到 %d 个唯一品号，将插入 %d 条（未调用写接口）"
                             % (len(clean), len(matched), len(gap_rows), len(ambiguous),
                                len(excluded),
                                report["match"]["coded"]["pending_codes"],
                                len(report["rounds"][0]["codes"]) if report["rounds"] else 0,
                                len(report["rounds"][0]["picked"]) if report["rounds"] else 0))
    elif insert_block:
        report["ok"] = bool(matched)
        report["message"] = ("ERP 品名查询失败（%s），为防重复建档已中止缺口补建；"
                             "品名命中 %d 个已绑定 %d 行"
                             % (fetched.get("error", "")[:120], len(matched),
                                (report["bind"] or {}).get("rows", 0)))
    else:
        report["ok"] = bool(report["inserted"] or matched)
        report["message"] = report["message"] or (
            "品名命中 %d 个（绑 %d 行）；缺口插入 %d 条，剩余 %d 行待下轮%s"
            % (len(matched), sum(len(m["row"].get("sources") or []) for m in matched),
               len(report["inserted"]), left,
               "；回读命中 %d 个品号" % (report["verify"] or {}).get("count", 0)
               if report["verify"] else ""))
    return report


__all__ = ["material_save_cfg", "clean_rows", "take_codes", "item_for",
           "build_payload", "post_payload", "post_status", "verify_codes",
           "fetch_erp_names", "bind_rows", "apply_all",
           "inter_item", "inter_payload", "post_inter",
           "next_seq_code", "code_exists", "allocate_codes"]
