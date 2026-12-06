# -*- coding: utf-8 -*-
"""biz_erp_autocode —— 给「ERP 复核」里匹配不上的 BOM 行，向数夫取一个新的 ERP 编号。

为什么要这个模块
----------------
复核页原先只能告诉用户「这行没对应上 ERP」，但没给出口：编号得人去 ERP 里建。
数夫提供了自动编号 action 接口 `GetAutoCodeValue`：按「分类编号 SortCode」返回该
分类编码规则的下一个货品号。本模块把这一步接进复核页 —— 匹配不上的行点一下就能取号。

2026-10-29 实测契约（不是猜的，逐条探过；改代码前请先复跑本文件末尾的 --probe）
------------------------------------------------------------------------------
    POST {base_url}/sfapi/action?code=GetAutoCodeValue
    请求体 {"Datas":[{"SortCode","brandcode","stylecode","grpcode","kitcode",
                      "clrcode","rmqltcode","NL","NW","NH","fID"}, ...]}

    ① HTTP **恒 200**，业务成败看 body 的 Succeed / Status / ErrorMessage；
    ② Datas 里 11 个键**必须全部出现**：少一个（例如不传 brandcode）服务端存储过程
       SP_ADM_GetAutoCodeValue 直接报「列名 'brandcode' 无效」；
    ③ fID 不能缺，否则报「参数未提供Datas.fID字段.」；fID 会在响应里**原样回显**
       （注意回显键名是小写 `fid`），所以能按行对上号 —— 本仓库直接取 bom_tree 的
       fid（建表注释就写着「fid 用于后端定位/审计/ERP 关联」），不另造 id；
    ④ 成功：{"Succeed":1,"Status":200,"ErrorMessage":null,
             "Datas":[{"AutoName":"","fid":"回显的fID","AutoCode":"889019125"}]}
    ⑤ 失败：{"Datas":[],"Succeed":0,"Status":404,"ErrorMessage":"[00101]不存在编码规则"}
       —— 「分类没有配编码规则」是业务错误，不是网络错误，必须原样回显给用户；
    ⑥ ★★ 同一个分类**重复调用返回同一个号**（实测 3 次都是 889019125）。数夫的流水号
       要等货品在 ERP 真正建档后才前进。所以同分类多行批量取号，拿回来的必然是**同一个
       号**：本模块不掩盖这一点 —— 取到基准号后**本地顺延**并**回读 ERP 校验占用**，
       被占/重复就顺延到空闲号；实在凑不出唯一号的行标 `dup`，上层拒绝写库。
    ⑦ 派发方式（用户口径，2026-11-05）：同分类多行 → **一个对象一条报文**
       （fID 各不相同，`mode="loop"`），多条报文**并发**发送（`workers`，默认 8），
       并发结果用 ex.map 保序 → 失败仍能逐行归因。

NL / NW / NH 从哪来
-------------------
用户给的报文里 NL/NW/NH 空着，实测该分类规则并不看这三个值（0 也能出号），但
板材/五金类规则可能按尺寸分段。所以这里按「能从规格解析出来就填上，解析不出填 0」
处理：复用 biz_spec_parse._spec_dims（认 Φ/Ø、壁厚、L 前缀、材质牌号 316L/Q235B 不误判），
长→NL、宽→NW、厚/高→NH。
"""
from __future__ import annotations

import json
import logging
import re
import time
import uuid

from common.spec_lwh import grade_nums as _grade_nums
from common.net_dims import net_dims as _net_dims

# 报文键顺序（严格对齐用户给的模板；服务端按列名取值，少一个键就报「列名无效」）
DATA_KEYS = ("SortCode", "brandcode", "stylecode", "grpcode", "kitcode",
             "clrcode", "rmqltcode", "NL", "NW", "NH", "fID")

# 配置里没写 path 时的兜底（只有路径，不含任何地址/凭证）
_DEFAULT_PATH = "/sfapi/action?code=GetAutoCodeValue"
_log = logging.getLogger("cad_bom.erp_autocode")


# ---------------------------------------------------------------- 配置
def autocode_cfg():
    """自动编号 action 接口配置（erp_api_autocode）；同机同账号时继承 erp_api。

    地址/账号只在 config_app.json（或 CAD_BOM_ERP_API_* 环境变量）里配，代码不硬编码。
    读取失败返回 {}，由调用方翻译成人话，不抛。
    """
    try:
        from common.app_config import (erp_api_autocode_settings_dict,
                                       erp_api_settings_dict)
        ac = erp_api_autocode_settings_dict() or {}
        base = erp_api_settings_dict() or {}
    except Exception:                                             # noqa: BLE001
        return {}
    cfg = dict(base)
    cfg.update(ac)
    if not cfg.get("base_url"):
        cfg["base_url"] = base.get("base_url") or ""
    if not cfg.get("username"):
        cfg["username"] = base.get("username") or ""
    if not cfg.get("password"):
        cfg["password"] = base.get("password") or ""
    if not cfg.get("path"):
        cfg["path"] = _DEFAULT_PATH
    try:
        from common import app_config as _ac2
        if not _ac2.api_section_enabled("erp_api_autocode"):
            cfg["base_url"] = ""
            cfg["__api_disabled__"] = "接口已禁用：erp_api_autocode"
    except Exception:                                             # noqa: BLE001
        pass
    return cfg


def _lazy(mod_names, attr):
    """按顺序尝试导入模块属性。

    为什么要试多个名字：本仓库既能 `import business_logic.biz_spec_parse`（包路径），
    也可能被 tests/conftest.py 把 business_logic 目录直接加进 sys.path 后按
    `import biz_spec_parse` 用；只写一种会在另一种下静默退化成功能更弱的兜底分支。
    """
    for name in ([mod_names] if isinstance(mod_names, str) else list(mod_names)):
        try:
            mod = __import__(name, fromlist=[attr])
            fn = getattr(mod, attr, None)
            if fn is not None:
                return fn
        except Exception:                                         # noqa: BLE001
            continue
    return None


# ---------------------------------------------------------------- 规格 → 长/宽/高
# 材质牌号清单已收口到 common.spec_lwh.grade_nums（下方 spec_lwh 共用同一份口径）。

def spec_lwh(spec):
    """规格串 → (NL, NW, NH)，单位 mm，解析不出的维度填 0。

      · 『1200x450x18』  → (1200, 450, 18)     三板材维度：长/宽/厚
      · 『2440*1220*18』 → (2440, 1220, 18)
      · 『Ø325.3×壁2.618×L984.999』 → (984.999, 325.3, 2.618)   长/直径/壁厚
      · 『Ø50*1.5』      → (0, 50, 1.5)
      · 『400*440』      → (440, 400, 0)       两维度只给长宽，高留空
      · 『M12』/空串      → (0, 0, 0)           不是尺寸串就不瞎填

    维度大小排序按「长 ≥ 宽」，与 biz_analysis_materials._dims 同口径，
    防止把 18x1200 这种倒写当成 18 是长度。
    """
    s = str(spec or "").strip()
    if not s:
        return 0, 0, 0
    dia = thick = length = None
    dims = []
    _sd = _lazy(("business_logic.biz_spec_parse", "biz_spec_parse"), "_spec_dims")
    if _sd is not None:
        try:
            dia, thick, length, dims = _sd(s)
        except Exception:                                         # noqa: BLE001
            dia = thick = length = None
            dims = []
    if not dims and dia is None and length is None:
        # 解析层不可用（例如单独拷本文件出来跑）→ 退回朴素乘号分隔拆法
        toks = [t for t in re.split(r"[xX×*\/\s]+", s) if t]
        nums = []
        for t in toks:
            m = re.match(r"^(?:Φ|Ø|⌀|φ|D|DIA|d)?(\d+(?:\.\d+)?)t?$", t, re.I)
            if m:
                nums.append(float(m.group(1)))
        nums.sort(reverse=True)
        dims, dia, thick, length = nums, None, None, None

    # ★ 牌号护栏：『316L 1622×157.5×14mm』里 _spec_dims 会把 316L 当成「数字+l = 长度」
    #   （它自己的注释里就承认过这个坑）。牌号数字一旦当长度，长宽厚全体错位，
    #   所以在送进 ERP 前把「命中牌号清单 + 后面还有 ≥2 个真尺寸」的长度值退回 0。
    if length is not None and len([v for v in (dims or []) if v]) >= 2:
        for g in _grade_nums(s):
            if abs(float(length) - g) < 1e-9:
                length = None
                break
    # ★ 圆料护栏：『Ø50*1.5』这种没写 L/长 的，_spec_dims 会把第二个数当长度；
    #   但它比直径小且 ≤20mm 时，行业写法是「外径×壁厚」。判成壁厚更贴近实物。
    if (length is not None and thick is None and dia is not None
            and float(length) < float(dia) and float(length) <= 20
            and not re.search(r"(?i)(l\s*\d|\dl\b|长|米|mm\s*$)", s)):
        thick, length = float(length), None

    vals = [float(v) for v in (dims or []) if v is not None and float(v) > 0]
    vals.sort(reverse=True)
    if dia is not None:
        vals = [v for v in vals if abs(float(v) - float(dia)) > 1e-9]
    # 有 L 才算长；直径算宽、壁厚算高；剩下的纯数字按「从大到小」填空位，
    # 所以『1200x450x18』→(1200,450,18)、『Ø50*1.5』→(0,50,1.5)、『400*440』→(440,400,0)
    nl = float(length) if length else 0.0
    nw = float(dia) if dia is not None else 0.0
    nh = float(thick) if thick is not None else 0.0
    for v in vals:
        if not nl:
            nl = v
        elif not nw:
            nw = v
        elif not nh:
            nh = v
    out = []
    for v in (nl, nw, nh):
        try:
            f = round(float(v or 0), 3)
        except (TypeError, ValueError):
            f = 0.0
        out.append(int(f) if abs(f - round(f)) < 1e-9 else f)
    return out[0], out[1], out[2]


# ---------------------------------------------------------------- sort_index 缓存
# ★ 2026-11-05 性能：/api/record、基础数据、BOM 复核页都调 sort_index()，每次扫
#   goods_sort + app_material（约 7.5 万行）≈1.1s。数据只在 ERP 同步时变 → 模块级 TTL 缓存；
#   同步后调 invalidate_sort_index() 立即失效（见下方）。
_SORT_INDEX_CACHE = {"data": None, "ts": 0.0}
_SORT_INDEX_TTL = 600.0  # 秒；ERP 同步会立即 invalidate，10 分钟兜底即可。
                        # ★ 2026-11-27：旧值 120s 太短 —— 索引含 7.5 万条物料映射，
                        #   过期后下一次刷 BOM 树要重算 1.5s；同步成功已显式失效，不必高频自愈。


def invalidate_sort_index():
    """ERP 同步（goods_sort / app_material）成功后调一次，立即使分类索引缓存失效。"""
    _SORT_INDEX_CACHE["data"] = None
    _SORT_INDEX_CACHE["ts"] = 0.0


# ---------------------------------------------------------------- 分类编号（goods_sort 表）
def sort_index(force=False):
    """读本地产品类别表 goods_sort + 物料库 app_material，构造分类编号索引（带 TTL 缓存）。

    force=True 跳过缓存（仅同步后强刷 / 测试用）。见 _sort_index_compute 实现。
    """
    if not force and _SORT_INDEX_CACHE["data"] is not None:
        if (time.time() - _SORT_INDEX_CACHE["ts"]) < _SORT_INDEX_TTL:
            return _SORT_INDEX_CACHE["data"]
    out = _sort_index_compute()
    _SORT_INDEX_CACHE["data"] = out
    _SORT_INDEX_CACHE["ts"] = time.time()
    return out


def _sort_index_compute():
    """读本地产品类别表 goods_sort + 物料库 app_material，构造分类编号索引。

    返回：
      {"ok":bool, "message":str,
       "rows":[{fsortcode, fsortname, fpsortcode}, ...],   # 扁平类别（前端下拉/树用）
       "code2name":{分类编号: 类别名},
       "name2codes":{归一类别名: [分类编号, ...]},           # 同名多分类时都留着
       "code2sortname":{物料代号: 类别名}}                   # 已匹配物料 → 它自己的类别
    表不存在/连不上 → ok=False + message（不抛，复核页照常出结果）。
    """
    out = {"ok": False, "message": "", "rows": [], "code2name": {},
           "name2codes": {}, "code2sortname": {}}
    _eng = _lazy(("business_logic.biz_goods_sort", "biz_goods_sort"), "_engine")
    if _eng is None:
        out["message"] = "产品类别库不可用（business_logic.biz_goods_sort 导入失败）"
        return out
    try:
        from sqlalchemy import text
    except Exception as e:                                        # noqa: BLE001
        out["message"] = "数据库驱动不可用：%s" % e
        return out
    try:
        with _eng().connect() as c:
            # ★ 2026-11-04（用户口径「下拉得按产品/部件/材料的类别过滤」）：带上货品类型。
            #   老库可能还没补出 fgoodstype 列（2026-10-29 才加）→ 先查列是否存在，
            #   缺列就退回旧查询、类型留空（前端据此不做过滤，功能不退化）。
            has_type = False
            try:
                has_type = bool(c.execute(text(
                    "SELECT 1 FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_NAME='goods_sort' AND COLUMN_NAME='fgoodstype'")).scalar())
            except Exception:                                     # noqa: BLE001
                has_type = False
            _sel = ("SELECT fsortcode, fsortname, fpsortcode, fgoodstype FROM goods_sort"
                    if has_type else
                    "SELECT fsortcode, fsortname, fpsortcode FROM goods_sort")
            srows = c.execute(text(_sel)).mappings().all()
            try:                                  # 物料库可能还没同步，缺表不影响类别索引
                mrows = c.execute(text(
                    "SELECT goods_code, sort_name FROM app_material "
                    "WHERE sort_name IS NOT NULL")).mappings().all()
            except Exception:                                     # noqa: BLE001
                mrows = []
    except Exception as e:                                        # noqa: BLE001
        out["message"] = "产品类别库读取失败（goods_sort 未同步？）：%s" % e
        return out
    # ★ 2026-11-05「重复类别归类 / 清除 / 合并」：已合并掉的废弃代号不进树、不进候选。
    #   ERP 端删不掉（数夫无删除 action），但本系统的界面、取号、算价只看得到主号。
    try:
        from business_logic.biz_goods_sort_merge import merge_map as _merge_map
        merged = _merge_map()
    except Exception:                                             # noqa: BLE001
        merged = {}
    out["merge_map"] = merged
    out["name2aliases"] = {}
    for r in srows:
        code = str(r.get("fsortcode") or "").strip()
        name = str(r.get("fsortname") or "").strip()
        if not code:
            continue
        out["code2name"][code] = name        # 旧引用仍能查到名字，不会报「号不存在」
        if code.lower() in merged:
            continue                          # 已合并的号：不进 rows / name2codes
        out["rows"].append({"fsortcode": code, "fsortname": name,
                            "fpsortcode": str(r.get("fpsortcode") or "").strip(),
                            "fgoodstype": str(r.get("fgoodstype") or "").strip().upper()})
        out["name2codes"].setdefault(name.strip().lower(), []).append(code)
    # 有效货品类型：数夫只在根节点和一部分明细行上打类型，子层常留空 → 沿上级链继承
    # （与基础数据页 annotate_goods_type 同口径）。整表都没类型时全部留空。
    _own = {r["fsortcode"]: r.get("fgoodstype") or "" for r in out["rows"]}
    _par = {r["fsortcode"]: r.get("fpsortcode") or "" for r in out["rows"]}

    def _eff_type(code):
        seen = set()
        cur = code
        while cur and cur not in seen and len(seen) < 32:
            seen.add(cur)
            t = _own.get(cur) or ""
            if t:
                return t
            cur = _par.get(cur) or ""
        return ""

    for r in out["rows"]:
        r["fgoodstype"] = _eff_type(r["fsortcode"]) or r.get("fgoodstype") or ""

    # ★ 2026-11-23：分类编号 → 货品类型（1产品/2材料/3部件）。取号/建档时必须校验
    #   「行身份」与「分类类型」一致：部件行拿材料类（007 结构五金）取号/建档会被 ERP 拒，
    #   或被建成错误类型（数夫没有删除口，建错永久残留）。
    out["code2type"] = {r["fsortcode"]: r["fgoodstype"] for r in out["rows"]
                        if r.get("fgoodstype")}

    # ★ 2026-11-25 用户口径：Fg Sort / Pt Sort / Rm Sort 是类型根，不是可用类别 ——
    #   候选池（树、分类下拉、取号、规则类别选项）一律不加载；子类升为一级。
    #   code2name / code2type 仍保留全量：旧数据里写死的根代号要能查到名字、
    #   也要能被上层判定成伪分类（_PSEUDO_SORT）。
    try:
        from business_logic.biz_goods_sort import strip_type_roots as _strip_roots
        out["rows"], out["dropped_roots"] = _strip_roots(out["rows"])
    except Exception:                                             # noqa: BLE001
        out["dropped_roots"] = 0
    # 名称索引同步剔掉根：「部件 / 材料 / 产品」这些根名不能再指向 Fg/Pt/Rm Sort，
    # 否则按名字选类别的地方还会落回伪分类。
    _root_lc = {"fg sort", "pt sort", "rm sort"}
    for _nm, _codes in list(out["name2codes"].items()):
        _left = [c for c in _codes if str(c).strip().lower() not in _root_lc]
        if _left:
            out["name2codes"][_nm] = _left
        else:
            out["name2codes"].pop(_nm, None)

    # 同名跨树归类（2026-11-05）：像「不锈钢 540009(材料/540 外协通用) vs RWD18(D 研发树)」
    # 这种同名不同树，不是重复、不能删，但判定不该报「请人工选」。按
    # 货品类型(2>3>1>其它) → 父级(标准根/标准子类 > 540 外协 > 空/RWD) → 代号
    # 选唯一主号，其余记进 name2aliases 供排障。
    _meta = {r["fsortcode"].lower(): r for r in out["rows"]}
    _rank_gt = {"2": 0, "3": 1, "1": 2}

    def _prio(cd):
        r = _meta.get(cd.lower()) or {}
        gt = str(r.get("fgoodstype") or "").upper()
        par = str(r.get("fpsortcode") or "").lower()
        p = (0 if par in ("rm sort", "pt sort", "fg sort", "all sort")
             else 1 if par.isdigit() else 2 if par == "540" else 1 if par else 3)
        return (_rank_gt.get(gt, 5), p, cd)

    for nm, codes in list(out["name2codes"].items()):
        if len(codes) < 2:
            continue
        ordered = sorted(codes, key=_prio)
        out["name2codes"][nm] = [ordered[0]]
        out["name2aliases"][nm] = ordered[1:]

    for r in mrows:
        gc = str(r.get("goods_code") or "").strip()
        sn = str(r.get("sort_name") or "").strip()
        if gc and sn:
            out["code2sortname"][gc] = sn
    out["ok"] = bool(out["rows"])
    if not out["ok"]:
        out["message"] = "产品类别表 goods_sort 是空的，先去基础数据页同步「产品类别树」"
    return out


def _plate_family(name):
    """数字牌号的类别名主体：316L板 / 316L材料 → 316L；多层板 → ""（不参与折叠）。"""
    s = str(name or "").strip()
    base = re.sub(r"(板材|材料|板|材)$", "", s)
    if base != s and re.fullmatch(r"[0-9]+[A-Za-z]*", base or ""):
        return base.lower()
    return ""


def _guess_row_type(row):
    """根据行字段推断货品类型：'material' / 'part' / 'product' / 'unknown'。

    优先级（越靠前越可信；没明确字段时用名称关键词兜底）：
      category / make_type / node_type / tab → 明确字段判定；
      名称关键词 → 材料候选词 → material，部件候选词 → part；
      都判不出 → unknown（resolve_sort_code 不兜底）。
    """
    cat = str(row.get("category") or "").strip()
    make = str(row.get("make_type") or "").strip()
    node = str(row.get("node_type") or "").strip()
    tab = str(row.get("tab") or "").strip()

    # ① 明确字段优先
    if cat == "材料":
        return "material"
    if cat == "工序" or node == "process":
        return "part"
    # ★ 2026-11-23：产品判定必须排在 make_type 之前 —— 产品行也是 make_type=自制，
    #   旧顺序让 CJ-002（tab=product/自制）被判成 part，于是产品号去按部件分类取号。
    if node == "product" or tab == "product":
        return "product"
    if make == "外购":
        return "material"
    if make == "自制":
        return "part"
    if node in ("assembly", "part"):
        return "part"
    if tab == "material":
        return "material"
    if tab in ("assembly", "part"):
        return "part"

    # ② 名称关键词兜底（判不出时才用；避免和上面的明确字段冲突）
    nm = str(row.get("name") or row.get("part_no") or "").strip().lower()
    mat_kw = ("板", "木", "铁", "钢", "铝", "铜", "纸", "塑", "玻璃",
              "油漆", "涂料", "粘", "胶", "封边", "芯", "板材", "材料", "钢材",
              "螺丝", "螺栓", "螺母", "钉", "铰链", "滑轨", "拉手", "合页", "五金",
              "316", "304", "235", "215")
    part_kw = ("门板", "侧板", "顶板", "底板", "背板", "面板",
               "门", "柜", "框", "组装", "加工", "喷涂", "装配")
    if any(k in nm for k in mat_kw):
        return "material"
    if any(k in nm for k in part_kw):
        return "part"
    # 有 part_type 字段说明是部件行（外购标准件也是部件）→ part
    if str(row.get("part_type") or "").strip():
        return "part"

    return "unknown"


# 行身份（_guess_row_type）→ 数夫 fGoodsType
_TYPE_CODE = {"product": "1", "material": "2", "part": "3"}
_TYPE_CN_BY_CODE = {"1": "产品", "2": "材料", "3": "部件"}

# 数夫的「类型根」类别：只表达货品大类，本身没有编码规则。
# ★ 实测 GetAutoCodeValue 对 "Pt Sort" 直接返回 404「[Pt Sort]不存在编码规则」
#   → 类型根绝不能当明细分类发号/建档（旧逻辑行内有值就直取，7 块板件就是这么全灭的）。
_TYPE_ROOT_CODES = {"all sort", "fg sort", "rm sort", "pt sort",
                    "machine sort", "toolmld sort", "cut sort", "partlib sort"}


def _is_type_root(code):
    return str(code or "").strip().lower() in _TYPE_ROOT_CODES


def _strong_row_type(row):
    """行身份是否来自**明确字段**（而不是按 name / make_type 猜出来的）。

    ★ 2026-11-23 修复「产品 CJ-002 被绑到部件通用类 TY01」：解析落库的 parts 行里
      产品/板件一律 node_type="P"、make_type="自制"，只靠这两个字段根本分不出产品与
      部件 —— _guess_row_type 只能判成 part，于是行内正确的 CP001（产品类）被判成
      「与行身份不符」清掉、再兜底到 TY01。只有当身份来自 category=材料 / tab /
      node_type=product|assembly|material / make_type=外购 这类明确字段时，才允许
      用「类型不符」去否决行内分类编号；否则信任图纸自己写的分类号。
    """
    cat = str(row.get("category") or "").strip()
    tab = str(row.get("tab") or "").strip()
    node = str(row.get("node_type") or "").strip()
    make = str(row.get("make_type") or "").strip()
    return bool(cat == "材料" or tab in ("product", "assembly", "material")
                or node in ("product", "assembly", "material")
                or make == "外购")


def resolve_sort_code(row, index, fallback=True):
    """给一行决定「分类编号 SortCode」，返回 (code, source, note)。

    只走判定规则 + ERP 匹配规则，三级全空就返回空串交人工，不做任何猜类兜底：
      ① 行里已有 sort_code —— 图纸解析出来的分类编号，或人工在弹窗里选的；
      ② 该行已匹配的 ERP 物料，在物料库里自己的类别（app_material.sort_name）
         → 回 goods_sort 表按类别名换成分类编号；
      ③ 用行名/类型/材质去 goods_sort 类别名里模糊找，**只有唯一命中**才用
         （多个候选一律不猜，note 里列出候选让人去选）。

    ★ 2026-12-01 口径：关键词其它类、唯一「其它」类、通用类（TY01/CP001）等兜底一律
      删除 —— 分类必须取自 goods_sort 里真实匹配到的编号，匹配不上就 blocked 交人工，
      避免数夫无删除口的错归类脏档。
    fallback=False：③ 命中多个候选时返回「请人工选」（plan_categories 判断要不要建类
      别用）；fallback=True：歧义视为未命中，同样返回空。
    """
    idx = index or sort_index()
    own = str(row.get("sort_code") or "").strip()
    # ★ 2026-12-01（BTT1174 实报「一次性保存后仍有缺口」）：
    #   复核行已经有判定规则算出的 goods_type（方管=3 部件），但
    #   _guess_row_type 先看 category=材料 / make_type=外购，会把
    #   行内 TY01 判成「类型不符」清掉，push_rows 又跳 5 行。
    #   goods_type 是分类判定出口，比文本字段更可信，优先用它。
    _gt = str(row.get("goods_type") or "").strip()
    want = _gt if _gt in ("1", "2", "3") else _TYPE_CODE.get(_guess_row_type(row), "")
    c2t = idx.get("code2type") or {}
    prefix = ""
    # ★ 2026-11-23：行内值有两类「不可用」，必须当没有继续往下解析，不能直取：
    #   ① 类型根（Pt Sort / Rm Sort / Fg Sort…）—— 没有编码规则，取号 404；
    #   ② 类型不符（部件行带材料类 007，旧解析把五金分类写给了装配行）—— 建档类型与
    #      分类互斥，ERP 拒绝或建错类型（数夫无删除口）。
    if own and _is_type_root(own):
        prefix = "行内分类编号「%s」是类型根（无编码规则），" % own
        own = ""
    elif (own and want and c2t.get(own) and c2t[own] != want
          and _strong_row_type(row)):
        prefix = "行内分类编号「%s」属%s类、与行身份（%s）不符，" % (
            own, _TYPE_CN_BY_CODE.get(c2t[own], c2t[own]), _TYPE_CN_BY_CODE.get(want, want))
        own = ""
    if own:
        known = idx.get("code2name") or {}
        note = "" if own in known else "分类编号 %s 不在本地类别表里（ERP 可能报无规则）" % own
        return own, "行内", note

    code = str(row.get("erp_material_code") or "").strip()
    sn = (idx.get("code2sortname") or {}).get(code, "")
    if sn:
        hit = (idx.get("name2codes") or {}).get(sn.strip().lower()) or []
        if len(hit) == 1:
            return hit[0], "物料库类别", ""
        if len(hit) > 1:
            return "", "物料库类别", "类别「%s」在类别表里有 %d 个编号（%s），请人工选" % (
                sn, len(hit), "/".join(hit))
        return "", "物料库类别", "物料类别「%s」在 goods_sort 表里找不到对应分类编号" % sn

    # ③ 名称匹配：拿行名 + 类型 + 材质当关键词
    # ★ 2026-11-05 修复「一次性新增类别后反而多出一堆歧义」：
    #   全库把 316L板 / 316L材料 / 304板 / 304材料 都建进类别树后，
    #   旧的双向子串匹配（kl in nm or nm in kl）会让一行同时命中 2~7 个类别，
    #   实测 112 行从「唯一命中」退化成「请人工选」。两条收敛规则：
    #     ① **精确同名优先** —— 行上真写了「316L板」就只认 052，不再被同族名字搅乱；
    #     ② 模糊匹配只收 ≥3 字的类别名 —— 「电工」「混油」这类 2 字词禁止子串碰瓷
    #        （长规格串里带这两个字就被误命中，实测 5 行「068 电工、054 混油」）。
    #     ③ **过滤无效分类**（2026-11-05 兜底配套）：type=D 外协工艺 / 空 fpsortcode 根节点
    #        不准进候选 —— 之前 name="门板" 会误命中 RWD02（根节点、type=D、名字正好叫门板），
    #        取号时根节点未必配编码规则，白白报错。只收 type in (1,2,3) 且有父级的明细分类。
    keys = [str(row.get(k) or "").strip() for k in ("name", "part_type", "material")]
    keys = [k for k in keys if k]
    n2c = idx.get("name2codes") or {}
    rows = idx.get("rows") or []
    # 有效候选分类集合：type ∈ {1产品, 2材料, 3部件} AND 有父级（非根节点）
    # ★ 2026-11-05 向下兼容：老库 goods_sort 没有 fgoodstype 列（sort_index 里 has_type=False
    #   时整个索引都不带类型）→ 若这时仍硬要求 type∈{1,2,3}，_valid_codes 会全空，
    #   于是**所有名称匹配集体失效**、全库无差别落到 096 兜底（静默劣化，比报错更难发现）。
    #   所以按索引是否真的带类型分两档：带类型才按类型过滤，不带类型只排除根节点。
    _has_any_type = any(str(_r.get("fgoodstype") or "").strip() for _r in rows)
    _valid_codes = set()
    for _r in rows:
        _cd = str(_r.get("fsortcode") or "").strip()
        if not _cd:
            continue
        _par = str(_r.get("fpsortcode") or "").strip()
        if not _par:                      # 根节点两种口径都排除（取号规则未必配）
            continue
        if _has_any_type:
            _gt = str(_r.get("fgoodstype") or "").strip().upper()
            if _gt not in ("1", "2", "3"):
                continue
            # ★ 2026-11-23：行身份类型明确时只收同类型类别 —— 否则「柜体」这种部件名
            #   会命中材料类「0114 柜体免拉手型材」，拿材料分类去建部件（类型互斥）。
            if want and _gt != want:
                continue
        _valid_codes.add(_cd.lower())

    cand = []
    for kn in keys:
        for cd in (n2c.get(kn.lower()) or []):
            if cd.lower() in _valid_codes and cd not in cand:
                cand.append(cd)
    if not cand:
        for kn in keys:
            kl = kn.lower()
            for nm, codes in n2c.items():
                if not nm or len(nm) < 3:
                    continue
                if kl in nm or nm in kl:
                    for cd in codes:
                        if cd.lower() in _valid_codes and cd not in cand:
                            cand.append(cd)
    if len(cand) > 1:
        # 牌号同族折叠：316L板 / 316L材料、304板 / 304材料 是同一材质两种写法，
        # 全库一次性建类后这类号会成对出现。它们不是「两个类别要人挑」，
        # 而是同一个类别的两个代号 → 收敛到代号最小的那个，别把唯一命中搅成歧义。
        # 只对数字牌号族生效；纯中文同名重复（多层板 038/043/047）不代选，仍交人工。
        fams = {}
        for c in cand:
            f = _plate_family((idx.get("code2name") or {}).get(c, ""))
            if f:
                fams.setdefault(f, []).append(c)
        if len(fams) == 1:
            grp = next(iter(fams.values()))
            if len(grp) == len(cand) and len(grp) > 1:
                cand = [min(grp)]
        if len(cand) > 1:
            # 歧义：命中多个候选。
            # ★ 两种调用场景口径相反，必须分开处理：
            #   ① 取号发物料（fallback=True）：用户口径「歧义也算没对应上，直接兜底 096/02，
            #      不要让人逐行挑」→ 清空 cand 继续走 ④；
            #   ② 判「要不要新建类别」（fallback=False）：绝不能兜底！ERP 类别没有删除接口，
            #      建错了永久躺在类别树里。这里必须把候选如实抛出交人工（plan_categories
            #      靠 note 里的「请人工选」把它放进 blocked 清单）。
            #   旧代码在 ① ② 共用一个出口，导致类别计划把「歧义行」当成兜底绑 096／
            #   或者一路滑到「同名现有类别」去误绑，两种都是静默错绑。
            if not fallback:
                return "", "名称匹配", prefix + "类别名「%s」含糊命中 %d 个候选（%s），请人工选一个" % (
                    " / ".join(keys), len(cand), "/".join(cand))
            cand = []
    if len(cand) == 1:
        return cand[0], "名称匹配", prefix

    # ★ 2026-12-04（用户口径：「加个外购判定规则，没有取到号就挂个其他五金 020」）：
    #   外购 / 材料行三级都没匹配上时不再交人工 blocked，直接兜底 020「其他五金」取号。
    #   只对外购/材料生效 —— 自制部件与产品仍然 blocked：把部件挂成材料分类取号会建成
    #   错误类型档（数夫没有删除口），那是不可逆脏数据。
    #   fallback=False（判「要不要新建类别」）不兜底，否则类别计划会把兜底当结论。
    if fallback:
        _mt = str(row.get("make_type") or "")
        _cat = str(row.get("category") or "")
        _is_buy = ("外购" in _mt) or ("外购" in _cat) or (_cat == "材料") \
            or bool(row.get("is_material")) or (want == "2" and _mt not in ("自制", "客户提供"))
        if _is_buy:
            return "020", "外购兜底", prefix + "外购件未命中分类，按口径兜底 020（其他五金）"

    # 三级（行内 / 物料库类别 / 名称唯一命中）都没匹配上 → 空串交人工，不做猜类兜底。
    return "", "", prefix + "缺分类编号：图纸没解析出分类编号，名称也没命中 goods_sort 类别"


# ---------------------------------------------------------------- 组报文
def build_datas(rows, index=None, overrides=None):
    """把复核行 → GetAutoCodeValue 的 Datas 数组。

    rows 每行需要：fid（fID）、sort_code 或可解析出分类编号的字段、spec（算 NL/NW/NH）。
    overrides：{fid: 分类编号} —— 人工在弹窗里改了分类时用。
    返回 (datas, meta)：meta 里带每行的分类编号来源与「取不了」的原因，供前端展示。
    """
    idx = index or sort_index()
    overrides = overrides or {}
    datas, meta, blocked = [], {}, []
    for r in (rows or []):
        fid = str(r.get("fid") or "").strip() or uuid.uuid4().hex
        sort_code, src, note = resolve_sort_code(r, idx)
        ov = str(overrides.get(fid) or "").strip()
        if ov:
            sort_code, src, note = ov, "人工选择", ""
        m = {"fid": fid, "name": str(r.get("name") or r.get("part_no") or ""),
             "sort_code": sort_code, "sort_source": src, "note": note,
             "fids": fid}
        if not sort_code:
            m["blocked"] = note or "缺分类编号"
            blocked.append(m)
            meta[fid] = m
            continue
        # ★ 2026-12-04（用户实报「新增的部件 ERP 接口漏传了尺寸」的同源问题）：
        #   取号报文里的 NL/NW/NH 原来只按 spec 解 —— spec_lwh("Ø45x1.0") 得到 1/45/1，
        #   立管 1596mm 长在 ERP 建档就成了 1mm。净尺寸必须走 common/net_dims 同一口径
        #   （有图面下料长度就用「下料长度 + 截面」），spec 解析只作兜底。
        nl, nw, nh = _net_dims(r)
        if not any((nl, nw, nh)):
            nl, nw, nh = spec_lwh(r.get("spec"))
        for k in ("brandcode", "stylecode", "grpcode", "kitcode", "clrcode", "rmqltcode"):
            v = str(r.get(k) or "").strip()
            if v:
                m[k] = v
        m["NL"], m["NW"], m["NH"] = nl, nw, nh
        meta[fid] = m
        datas.append({
            "SortCode": sort_code,
            "brandcode": m.get("brandcode", ""), "stylecode": m.get("stylecode", ""),
            "grpcode": m.get("grpcode", ""), "kitcode": m.get("kitcode", ""),
            "clrcode": m.get("clrcode", ""), "rmqltcode": m.get("rmqltcode", ""),
            "NL": nl, "NW": nw, "NH": nh, "fID": fid,
        })
    return datas, {"index": idx, "meta": meta, "blocked": blocked}


# ---------------------------------------------------------------- 调用
def _norm_keys(r):
    return {str(k).strip().lower(): v for k, v in (r or {}).items()}


def _pick_code(row):
    """从响应行里挑出编号：优先 AutoCode，其次任何名字带 code/value 且值像编号的键。

    不写死单一键名（实测是 AutoCode），是因为数夫不同版本/自定义规则可能回
    AutoValue/fCode；挑不到就返回空，让上层报「没拿到号」，绝不把别的字段当编号。
    """
    d = _norm_keys(row)
    for k in ("autocode", "autocodevalue", "fautocode", "code", "value"):
        v = d.get(k)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def post_autocode(datas, cfg=None, timeout=None):
    """一次 HTTP 批量取号。返回统一结构（不抛异常，失败原因放 message）。

      {"ok":bool, "url":str, "codes":{fID: 编号}, "rows":[原始响应行],
       "message":str, "request":{...}, "status":int|None, "succeed":bool}
    """
    cfg = cfg if cfg is not None else autocode_cfg()
    out = {"ok": False, "url": "", "codes": {}, "rows": [], "message": "",
           "request": {"Datas": list(datas or [])}, "status": None, "succeed": False}
    if not datas:
        out["message"] = "没有要取号的行"
        return out
    if not str(cfg.get("base_url") or "").strip():
        out["message"] = ("未配置 ERP 地址：config_app.json 的 erp_api.base_url"
                          "（或环境变量 CAD_BOM_ERP_API_URL）为空，无法取号")
        return out
    try:
        from common import sfapi_client as sf
    except Exception as e:                                        # noqa: BLE001
        out["message"] = "sfapi 客户端不可用：%s" % e
        return out
    path = str(cfg.get("path") or _DEFAULT_PATH)
    out["url"] = str(cfg.get("base_url")).rstrip("/") + path
    try:
        resp = sf.post_json(out["request"], path=path, cfg=cfg,
                            timeout=timeout if timeout is not None else cfg.get("timeout") or 20,
                            retries=int(cfg.get("retries") or 1))
    except Exception as e:                                        # noqa: BLE001
        out["message"] = "取号接口调用失败：%s" % e
        return out
    resp = resp if isinstance(resp, dict) else {}
    out["rows"] = resp.get("Datas") or resp.get("datas") or []
    if not isinstance(out["rows"], list):
        out["rows"] = []
    err = str(resp.get("ErrorMessage") or resp.get("errormessage") or "").strip()
    succeed = resp.get("Succeed") if resp.get("Succeed") is not None else resp.get("succeed")
    status = resp.get("Status") if resp.get("Status") is not None else resp.get("status")
    out["status"] = status
    out["succeed"] = str(succeed).strip().lower() in ("1", "true", "ok", "success")
    ok = out["succeed"] and not err
    if not ok:
        out["message"] = err or ("接口返回失败（Succeed=%s, Status=%s）" % (succeed, status))
        return out
    req_fids = [str(d.get("fID") or "") for d in (datas or [])]
    got = {}
    for i, r in enumerate(out["rows"]):
        d = _norm_keys(r)
        fid = str(d.get("fid") or "").strip()
        code = _pick_code(r)
        if not code:
            continue
        if not fid:
            fid = req_fids[i] if i < len(req_fids) else ""      # 没回显 fID → 按顺序对位
        if fid:
            got[fid] = code
    out["codes"] = got
    out["ok"] = True
    out["message"] = "取到 %d 个编号" % len(got) if got else "接口成功但没返回编号"
    return out


# 同分类多行「逐条取号」的并发上限（可用 erp_api_autocode.workers 覆盖）。
# 为什么要有上限：数夫 sfapi 是同一台服务，几十个线程同时 action 调用会把
# SQL Server 侧连接池打满（与 goods_sync 拉全量一个道理）——8 是实测比较稳的档位。
_DEFAULT_LOOP_WORKERS = 8


def _merge_cfg(cfg):
    """把「调用方只想改一两个键」的局部 cfg 合并到完整配置上。

    ★ 2026-11-05 踩坑：take_codes(cfg={"workers": 1}) 以前是把整个 cfg 直接传给
      post_autocode，那条报文就只剩 workers 一个键、base_url 变空 →
      全部行报「未配置 ERP 地址」，看着像 ERP 挂了。局部覆盖必须叠加，不能替换。
    """
    base = autocode_cfg() or {}
    if not cfg:
        return base
    merged = dict(base)
    merged.update({k: v for k, v in (cfg or {}).items() if v is not None})
    return merged


def _loop_workers(cfg, n):
    """本条分类要发 n 条报文时的并发度（1 ≤ 结果 ≤ n）。"""
    w = 0
    try:
        w = int((cfg or {}).get("workers") or 0)
    except (TypeError, ValueError):
        w = 0
    if w <= 0:
        w = _DEFAULT_LOOP_WORKERS
    return max(1, min(w, int(n or 1)))


def post_units(units, cfg=None):
    """按「发送单元」取号 → [(unit, 调用结果)]，**结果顺序与 units 严格一致**。

    ★ 2026-11-05 用户口径「并发调用」：
      同分类多行必须一个对象一条报文（塞一起 ERP 只算一次号 → 全同一个号），
      但串行发时 32 行要等 32 个 RTT，复核页点一下要卡十几秒。
      所以这里**并发投递**，每个线程仍是「一条报文只带 1 个对象」。

    用 `ex.map` 而不是 `as_completed`：map 按提交顺序返回，pairs 的顺序 ==
    units 的顺序 —— 下游「逐条失败归因到那一行」和「按行序填 code」都依赖这个顺序，
    任务顺序错乱会把 A 行的错挂到 B 行上。
    """
    units = list(units or [])
    if not units:
        return []
    # 快速探活：ERP 不可达时数秒内失败，避免逐条并发取号各自等满超时。
    from common import sfapi_client as _sf
    _sf.ensure_reachable()

    def _one(u):
        """单条取号；线程里抛异常也要变成「这一条失败」，不能整组炸掉。"""
        try:
            return post_autocode(u, cfg=cfg)
        except Exception as e:                                    # noqa: BLE001
            meta = u[0] if isinstance(u, (list, tuple)) and u else u
            fid = meta.get("fID") if isinstance(meta, dict) else None
            sort_code = meta.get("SortCode") if isinstance(meta, dict) else None
            _log.warning("ERP 取号单条调用异常 fid=%r sort_code=%r",
                         fid, sort_code, exc_info=True)
            return {"ok": False, "url": "", "codes": {}, "rows": [],
                    "message": "取号调用异常：%s" % e, "succeed": False}

    workers = _loop_workers(cfg, len(units))
    if workers <= 1:
        return [(u, _one(u)) for u in units]
    try:
        from concurrent.futures import ThreadPoolExecutor
    except Exception:                                             # noqa: BLE001
        return [(u, _one(u)) for u in units]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        calls = list(ex.map(_one, units))
    return list(zip(units, calls))


def _seq_next(code, step=1):
    """ERP 号本地顺延（末段数字 +1）。优先复用 material_save 的同一实现，避免两处漂移。"""
    try:
        from business_logic import biz_erp_material_save as _ms
        return _ms.next_seq_code(code, step)
    except Exception:                                             # noqa: BLE001
        pass
    s = str(code or "").strip()
    if not s:
        return ""
    m = re.search(r"(\d{1,6})$", s)
    if not m:
        return s + str(step)
    tail = m.group(1)
    return s[:m.start()] + str(int(tail) + step).zfill(len(tail))


def _occupied(codes):
    """回读 ERP：这些品号是否已被占用 → ({code: 已占用名称}, 查询是否可信)。

    不能省这一步：实测 ERP 对分类 02 返回 02000001，而该号在 ERP 里已经是
    「榻榻米翻转门板」的老档案 —— 直接写上去等于把别人的品号抢过来当自己的。

    ★ 2026-11-07 fail-closed（串码事故根因）：
      以前这里 `except → return {}, False`，调用方把空 dict 当"全部空闲"，
      于是把 ERP 里属于 `001-1 (1)` 的 02000001~02000032 发给了 `A项目图纸 - V1`
      （三表共 51 条跨图纸串码）。现在：
        · 用 code_exists2 拿真实可信度（任一数据源查通 = 可信）；
        · **不可信时返回空集但 verified=False，调用方必须拒发号**（见 assign_unique_codes）。
    """
    codes = [str(c or "").strip() for c in (codes or []) if str(c or "").strip()]
    if not codes:
        return {}, False
    try:
        from business_logic import biz_erp_material_save as _ms
        # 保序去重（不用 OrderedDict：本模块只 import 了 json/re/uuid，
        #  引了未导入的名字会被本函数的 except 吞成「回读失败」，静默丢失占用校验）
        uniq = list(dict.fromkeys(codes))
        try:
            got, ok = _ms.code_exists2(uniq)
        except AttributeError:                    # 兼容旧版模块（只有 code_exists）
            got, ok = (_ms.code_exists(uniq) or {}), True
    except Exception:                                             # noqa: BLE001
        _log.warning("ERP 占用回读失败，按不可信处理并拒绝发号", exc_info=True)
        return {}, False
    out = {}
    for c, rows in (got or {}).items():
        if rows:
            out[str(c)] = str((rows[0] or {}).get("name") or "").strip()
    return out, bool(ok)


def assign_unique_codes(results, by_sort, cfg=None, max_scan=200):
    """同分类多行 → 把「ERP 给的同一个号」换成互不重复、且 ERP 没被占用的号。

    ★ 为什么必须本地顺延（2026-11-05 实测，别再怀疑 fID）：
      · 同一分类 2 个对象，**fID 各不相同** → ERP 仍返回同一个号（02000001 / 02000001）；
      · fID 全空 → 也返回同一个号（fID 只决定回显对位，不驱动流水）；
      · fID 完全相同 → 同一个号（且 codes 只剩 1 条）；
      · 改 NL/NW/NH、改 brandcode → 还是同一个号。
      ⇒ 重复号的根因是**数夫流水号按分类前进，且要等 ERP 界面侧建档才跳号**，
        报文里传什么都改不了它；只能在拿到基准号后本地顺延（与
        biz_erp_material_save.allocate_codes 同一套做法）。
    ★ 基准号也要回读占用校验：实测 02000001 在 ERP 已是「榻榻米翻转门板」，
      096000001~096000040 全是之前建的老档案 —— 直接落库=抢别人的品号。
      **单行也要校验**（只勾 1 行时同样会拿到被占用的老号），所以本函数不再
      「不足 2 行就跳过」，而是每类都过一遍占用校验、被占就顺延。

    results：take_codes 的结果行（就地改 code/dup/note/error）；
    by_sort：{SortCode: [Datas 行]}（拿 fID 顺序 = 用户看到的行序）。
    返回 {"changed":n, "occupied":[{code,by}], "verified":bool}。
    """
    if not results or not by_sort:
        return {"changed": 0, "occupied": [], "verified": False}
    by_fid = {str(r.get("fid") or ""): r for r in results}
    groups = []
    for sc, datas in by_sort.items():
        fids = [str(d.get("fID") or "") for d in datas]
        rows = [by_fid[f] for f in fids if f in by_fid]
        if not rows:
            continue
        # ★ 只对「真取到号」的行做唯一性分配。
        #   取号失败的行（error 已挂原因）没有 code，绝不能给它凭空补一个号 ——
        #   那会把「这类没配编码规则」的失败洗成"已分配"，用户以为取到了号。
        rows = [r for r in rows if str(r.get("code") or "").strip()]
        if not rows:
            continue
        base = str(rows[0].get("code") or "").strip()
        if not base:
            continue
        groups.append((sc, rows, base))
    if not groups:
        return {"changed": 0, "occupied": [], "verified": False}

    # ★ 窗口必须**按需扩展**，不能固定长度（同一类踩过两次）：
    #   实测分类 096 的基准号 096000001 起连续 9 个号在 ERP 都已被占用
    #   （方腿/长横档/短横档/Bridge/LEG…全是我们之前建的）——固定 +6 的窗口
    #   会整组凑不出号，最后退回「同号重复」。
    #   所以先铺一轮批量回读，凑不够就继续往后铺，直到每类都凑够或触 MAX_SCAN。
    windows, all_cand = {}, []
    need_n = {}
    for sc, rows, base in groups:
        need_n[sc] = len(rows)
        windows[sc] = {"next": base, "cand": [], "base": base}
        c, cand = base, []
        for _ in range(min(len(rows) + 6, max_scan)):
            if not c:
                break
            cand.append(c)
            c = _seq_next(c)
        windows[sc]["cand"], windows[sc]["next"] = cand, c
        all_cand.extend(cand)

    occ, verified = _occupied(all_cand)
    # 每类还要几个未成年号 → 继续往后铺，直到凑够或触 max_scan。
    # ★ 2026-11-05 修：原来固定「最多 8 轮、每轮加 need+6」，实测分类 096 的
    #   096000001~097 连续 97 个号全被占用（都是我们之前建的）→ 8 轮铺到 97 个
    #   就停了，而 max_scan=200 根本没用完 → 整组凑不出号、退回「重复号」。
    #   现在按 max_scan 算轮数上限，并且每轮至少加 20 个（收敛快、回读批次少）。
    _step = 20
    _max_round = max(1, (max_scan + _step - 1) // _step + 2)
    for _round in range(_max_round):
        _ext = []
        for sc, w in windows.items():
            free = len([c for c in w["cand"] if c not in occ])
            if free >= need_n[sc] or len(w["cand"]) >= max_scan:
                continue
            c = w["next"]
            _want = max(need_n[sc] - free + 6, _step)
            for _ in range(min(_want, max_scan - len(w["cand"]))):
                if not c:
                    break
                w["cand"].append(c)
                _ext.append(c)
                c = _seq_next(c)
            w["next"] = c
        _ext = [c for c in _ext if c]
        if not _ext:
            break
        occ2, v2 = _occupied(_ext)
        occ.update(occ2)
        verified = verified or v2

    # ★ 2026-11-07 fail-closed 闸门：
    #   占用回读**完全失败**（两个数据源都没查通）时，我们根本不知道哪些号已被
    #   ERP 占用 → 绝不能把候选号当空闲发出去。实测这条 fail-open 路径把
    #   属于 `001-1 (1)` 的 02000001~02000032 发给了 `A项目图纸 - V1`，
    #   造成三表 51 条跨图纸串码（数夫无删除口，建错永久残留）。
    #   宁可整批挂错让用户重试，也不能静默抢号。
    if not verified:
        for sc, rows, base in groups:
            for r in rows:
                r["code"] = ""
                r["dup"] = False
                r["error"] = ((r.get("error") or "") + "｜" if r.get("error") else "") + \
                    "ERP 占用校验未能回读（%s 这类候选号是否已被占用无法确认），已拒绝发号；请稍后重试" % sc
        return {"changed": 0, "occupied": [], "verified": False, "refused": True}

    changed = 0
    taken = set()
    for sc, rows, base in groups:
        # 窗口内按序取「ERP 没占用、本批没被别人拿走」的号 ——
        # 基准号被占时它会自动被跳过，第一行顺延到下一个空闲号。
        cand = [c for c in windows[sc]["cand"] if c not in occ and c not in taken]
        for i, r in enumerate(rows):
            if i >= len(cand):
                r["error"] = (r.get("error") or "") + \
                    "｜分类 %s 起 %d 个候选号全被占用，凑不出唯一号" % (
                        sc, len(windows[sc]["cand"]))
                continue
            code = cand[i]
            taken.add(code)
            prev = str(r.get("code") or "").strip()
            r["code"] = code
            r["dup"] = False
            r["dup_with"] = []
            r["code_source"] = "本地顺延"
            note = "ERP 给分类 %s 的号 %s 已被占用（%s）→ 顺延到未被占用的 %s" % (
                sc, prev or base, occ.get(prev or base) or "ERP 已有档案", code)
            if verified:
                note += "；已回读确认该号未被 ERP 占用"
            if prev != code:
                r["note"] = (r.get("note") or "") + ("｜" if r.get("note") else "") + note
                changed += 1
            r["error"] = ""
    occupied_report = [{"code": c, "by": n} for c, n in (occ or {}).items()]
    return {"changed": changed, "occupied": occupied_report, "verified": verified}


def take_codes_unique(items, cfg=None):
    """按「分类」取号并保证**互不重复且未被 ERP 占用** → {fid: code}。

    ★ 为什么需要这个入口（2026-11-05）：「批量新增货品到 ERP」这类链路
      （biz_erp_batch_add / web_api 的批量推送）也是自己拼 datas 一次发多条 ——
      同样会拿到同一个号，然后多行用同一个品号去 ERP 建档（唯一键冲突 / 抢老档案）。
      take_codes 是给「复核页」用的（要 index/overrides/part_idx），这里给
      只关心「fid + SortCode」的调用方一个轻量版，内部复用同一套
      逐条并发派发 + 本地顺延 + 占用回读。

    items: [{"fid": "...", "SortCode": "02", "name": "侧板"}]（name 可空）。
    返回 {"codes": {fid: code}, "call_modes": {sc: "loop"|"batch"},
          "dups": [{"fid","code"}], "assign": {...}, "message": str,
          "sort_code_results": {...}}
    """
    from collections import defaultdict
    cfg = _merge_cfg(cfg)
    out = {"codes": {}, "call_modes": {}, "dups": [], "assign": {},
           "sort_code_results": {}, "message": ""}
    rows = [it for it in (items or []) if str(it.get("fid") or "").strip()]
    if not rows:
        out["message"] = "没有要取号的行"
        return out

    # 组 Datas（缺键会让 ERP 报「列名无效」，所以用 build 的同一套键）
    by_sort = defaultdict(list)
    for it in rows:
        sc = str(it.get("SortCode") or "").strip()
        if not sc:
            continue
        d = {k: "" for k in DATA_KEYS}
        d.update({"SortCode": sc, "NL": 0, "NW": 0, "NH": 0,
                  "fID": str(it["fid"])})
        by_sort[sc].append(d)
    if not by_sort:
        out["message"] = "所有行都缺分类编号（SortCode），无法取号"
        return out

    all_codes, modes, results = {}, {}, []
    for sc, group in by_sort.items():
        single = len(group) > 1
        units = [[d] for d in group] if single else [group]
        pairs = post_units(units, cfg=cfg)
        ok_calls = 0
        for unit, c in pairs:
            if c.get("ok"):
                ok_calls += 1
            for fid, code in (c.get("codes") or {}).items():
                all_codes[fid] = code
            if not c.get("ok"):
                for d in unit:
                    results.append({"fid": d.get("fID"), "name": "",
                                    "code": "", "error": c.get("message") or "取号失败"})
        modes[sc] = "loop" if single else "batch"
        out["sort_code_results"][sc] = {"ok": bool(ok_calls), "mode": modes[sc],
                                        "calls": len(pairs), "count": len(group)}

    name_of = {str(it["fid"]): str(it.get("name") or "") for it in rows}
    for it in rows:
        fid = str(it["fid"])
        results.append({"fid": fid, "name": name_of.get(fid, ""),
                        "code": str(all_codes.get(fid) or ""), "error": "",
                        "sort_code": str(it.get("SortCode") or "").strip()})
    # 同一 fid 可能出现两次（失败占位 + 正常行）→ 只留「有号或有错」的那条
    merged = {}
    for r in results:
        k = r["fid"]
        if k not in merged or (not merged[k].get("code") and r.get("code")):
            merged[k] = r
    results = list(merged.values())

    adj = assign_unique_codes(results, by_sort, cfg=cfg)
    out["assign"] = {"changed": adj.get("changed", 0),
                     "verified": bool(adj.get("verified")),
                     "occupied": adj.get("occupied") or []}
    for r in results:
        if r.get("code"):
            out["codes"][r["fid"]] = r["code"]
        if r.get("dup"):
            out["dups"].append({"fid": r["fid"], "code": r.get("code")})
    out["call_modes"] = modes
    got = len(out["codes"])
    out["message"] = "取到 %d 个编号" % got if got else "没取到编号"
    if adj.get("changed"):
        out["message"] += "｜已按唯一性重新分配 %d 个号" % adj["changed"]
        if adj.get("verified"):
            out["message"] += "（已回读 ERP 确认未被占用）"
    if out["dups"]:
        out["message"] += "｜⚠ %d 行号仍重复，已拒绝写库" % len(out["dups"])
    return out


def take_codes(rows, index=None, overrides=None, cfg=None):
    """复核页「批量取 ERP 编号」总入口。

    rows：要取号的复核行（含 fid / sort_code / spec / erp_material_code …）。
    返回：
      {"ok":bool, "message":str, "url":str,
       "results":[{"fid","name","sort_code","sort_source","note","nl","nw","nh",
                   "code","dup":bool,"dup_with":[名字...],"error"}],
       "blocked":[{...}],                        # 缺分类编号、压根没发的行
       "dup_sort_codes":[分类编号, ...],          # 同分类多行 → 必然拿到同一个号
       "sort_code_results":{SortCode: {ok, message, count, mode, calls, workers, codes:[...]}},
       "request","raw"}

    ★ 2026-11-05 修复：按 SortCode **分批发** GetAutoCodeValue。
      数夫这个接口「任何一个 SortCode 没配编码规则就整批 Succeed=0」，
      所以以前「16 行含 1 行 C（没规则）」会导致全部 15 行同分类的行也被挡住。
      现在逐 SortCode 发请求：有规则的正常取号，没规则的只影响那一类，
      错误也精准挂到那一类的行上。
    ★ 2026-11-05 再修（用户口径「fID 不一样，只能一次次循环调用」+「并发调用」）：
      同分类多行 → 一个对象一条报文（mode="loop"），多条**并发**投递
      （并发度 = erp_api_autocode.workers，默认 8）；单行仍只发一条（mode="batch"）。
    """
    idx = index or sort_index()
    # ★ 局部 cfg 必须叠加到完整配置上（否则 {"workers":1} 会把 base_url 冲成空）
    cfg = _merge_cfg(cfg)
    datas, bmeta = build_datas(rows, idx, overrides)
    res = {"ok": False, "message": "", "url": "", "results": [],
           "blocked": bmeta["blocked"], "dup_sort_codes": [], "dup": [],
           "adj_sort_codes": [], "assign": {}, "occupied_note": "",
           "sort_code_results": {},
           "request": {"Datas": datas}, "raw": None}
    for m in bmeta["meta"].values():
        res["results"].append({"fid": m["fid"], "name": m["name"],
                               "sort_code": m["sort_code"], "sort_source": m["sort_source"],
                               "note": m["note"], "nl": m.get("NL"), "nw": m.get("NW"),
                               "nh": m.get("NH"), "code": "", "dup": False,
                               "dup_with": [], "error": m.get("blocked") or ""})
    if not datas:
        res["message"] = ("没有可取号的行" + ("（%d 行缺分类编号）" % len(res["blocked"])
                                             if res["blocked"] else ""))
        return res

    # ★ 按 SortCode 分组，逐组调 ERP（一组炸不波及他组）
    from collections import defaultdict
    by_sort = defaultdict(list)
    for d in datas:
        sc = str(d.get("SortCode") or "").strip()
        if sc:
            by_sort[sc].append(d)
    overall_url = ""
    all_codes = {}                    # fid → code（全部分组合并）
    failed_groups = []                # [{sort_code, message, count}]
    row_err = {}                      # fid → 该行单独的失败原因（循环单发时逐行不同）
    modes = {}                        # SortCode → "loop" 逐条发 / "batch" 一条报文发多条

    for sc, group_datas in by_sort.items():
        # ★ 2026-11-05 用户口径：「fID 不一样，只能一次次循环调用来获取编号」
        #   → 同分类多行改成**一个对象一次调用**（fID 各不相同，逐次循环），
        #   不再把多条不同 fID 塞进同一条报文。
        #   为什么这样做：一次报文里塞 N 条，ERP 只按分类算一次号（N 条全同一个），
        #   回显也只会把同一个号回给每一行的 fid，前端看起来就是「重复编号」；
        #   逐条调用让每次都是一次独立的取号事务，fID 各自独立、失败也能逐行归因。
        #   （实测提示：数夫流水要等 ERP 建档才真正前进，所以逐条调用**仍可能**给同一个号，
        #     那是 ERP 主数据侧的行为，程序侧不能假装号不重复 → 交给下面的唯一性分配兜底。）
        single = len(group_datas) > 1
        # 发送单元 = 一次调用实际带的 Datas（逐条发时每单元 1 条）——
        # 失败归因直接用这个，不依赖响应里回带的 request（ERP/桩都可能不带）。
        units = ([[d] for d in group_datas] if single else [group_datas])
        # ★ 2026-11-05 用户口径「并发调用」：单元之间并发投递（每个单元仍只带 1 个对象），
        #   32 行串行要 32 个 RTT（复核页卡十几秒）→ 并发后 ≈ ceil(32/workers) 个 RTT。
        #   post_units 用 ex.map 保证返回顺序 == units 顺序，逐条失败归因不会错位。
        pairs = post_units(units, cfg=cfg)
        calls = [c for _u, c in pairs]
        modes[sc] = "loop" if single else "batch"
        ok_calls = [c for c in calls if c.get("ok")]
        group_codes = []
        for unit, c in pairs:
            if c.get("url"):
                overall_url = c["url"]
            for fid, code in (c.get("codes") or {}).items():
                all_codes[fid] = code
                group_codes.append(code)
            if c.get("rows"):
                res["raw"] = c["rows"]
            if not c.get("ok"):
                # 逐条发时把失败精准挂到那一条对应的行上
                msg = c.get("message") or "取号失败"
                for d in unit:
                    f = str((d or {}).get("fID") or "")
                    if f:
                        row_err[f] = msg
        res["sort_code_results"][sc] = {
            "ok": bool(ok_calls),
            "message": ("逐条取号 %d 次（并发 %d）：成功 %d、失败 %d"
                        % (len(calls), _loop_workers(cfg, len(calls)) if single else 1,
                           len(ok_calls), len(calls) - len(ok_calls))
                        if single else (calls[0].get("message") or
                                        ("OK" if calls[0].get("ok") else "失败"))),
            "count": len(group_datas),
            "mode": modes[sc],
            "calls": len(calls),
            "workers": _loop_workers(cfg, len(calls)) if single else 1,
            "codes": group_codes,
        }
        if not ok_calls:
            # 这一类全部失败（没规则）→ 挂到该类所有行
            msg = calls[0].get("message") if calls else "取号失败"
            failed_groups.append({
                "sort_code": sc,
                "message": msg or "取号失败",
                "count": len(group_datas),
            })
            for r in res["results"]:
                if r["sort_code"] == sc and not r.get("error"):
                    r["error"] = msg or "取号失败（分类 %s 在 ERP 没配编码规则）" % sc

    res["url"] = overall_url
    res["call_modes"] = modes

    # 先把 ERP 回显的号填回每行（按 fid 对位）
    for r in res["results"]:
        r["code"] = str(all_codes.get(r["fid"], "") or "")
        if not r["code"] and row_err.get(r["fid"]) and not r.get("error"):
            r["error"] = row_err[r["fid"]]

    # ★ 2026-11-05（用户实报「没有传 fid，导致出现了重复 erp 编号」）：
    #   实测澄清：**fID 不是原因** —— 同分类 2 个对象无论 fID 不同/全空/相同，
    #   ERP 都返回同一个号（02000001），改 NL/NW/NH / brandcode 也一样。
    #   根因是数夫流水号按分类前进、且只有 ERP 界面侧建档才跳号；target 不能靠报文改。
    #   所以这里拿到基准号后**本地顺延**，并回读 ERP 确认候选号没被占用
    #   （实测 02000001 在 ERP 已是「榻榻米翻转门板」—— 直接落库=抢别人品号）。
    adj = assign_unique_codes(res["results"], by_sort, cfg=cfg)
    res["code_fix"] = adj
    # ★ 无条件透出 assign（以前只在 changed 时才赋值 → 拒绝发号/全部被占的场景
    #   前端拿不到 verified/refused，只能看到"没取到号"，无法区分原因）
    res["assign"] = {"changed": adj.get("changed", 0),
                     "verified": bool(adj.get("verified")),
                     "refused": bool(adj.get("refused")),
                     "occupied": adj.get("occupied") or []}
    if adj.get("changed"):
        if adj.get("occupied"):
            parts0 = "；".join("%s 已被「%s」占用" % (o["code"], o["by"] or "ERP 老档案")
                              for o in adj["occupied"][:5])
            res["occupied_note"] = "取到的号在 ERP 已有档案：" + parts0
        for r in res["results"]:
            if r.get("code_source") == "本地顺延" and r.get("sort_code"):
                if r["sort_code"] not in res["adj_sort_codes"]:
                    res["adj_sort_codes"].append(r["sort_code"])

    # 仍重复的行（顺延失败/候选不够）才标 dup，让上层拒绝写库
    code_owner = defaultdict(list)
    for r in res["results"]:
        code = str(r.get("code") or "").strip()
        if code:
            code_owner[code].append(r["name"] or r["fid"])

    for r in res["results"]:
        if r.get("code") and len(code_owner[r["code"]]) > 1:
            r["dup"] = True
            r["dup_with"] = [n for n in code_owner[r["code"]]
                             if n != (r["name"] or r["fid"])]
            if not r.get("error"):
                r["error"] = "同分类返回同一个号且无法本地顺延（数夫流水要等 ERP 建档才前进）"
    res["dup"] = [{"fid": r["fid"], "code": r["code"]} for r in res["results"]
                  if r.get("dup")]

    # 汇总 message
    got = sum(1 for r in res["results"] if r["code"])
    blocked_count = len(res["blocked"])
    res["ok"] = got > 0
    parts = []
    if got:
        parts.append("取到 %d 个编号" % got)
    if failed_groups:
        parts.append("ERP 无编码规则：" + "；".join(
            "[%s] 影响 %d 行" % (f["sort_code"], f["count"]) for f in failed_groups))
    if blocked_count:
        parts.append("%d 行缺分类编号未发" % blocked_count)
    if not parts:
        parts.append("没取到编号")
    res["message"] = "｜".join(parts)
    if res.get("assign", {}).get("changed"):
        res["message"] += "｜已按唯一性重新分配 %d 个号（基准号被占/同分类重号）" % \
            res["assign"]["changed"]
        if res["assign"].get("verified"):
            res["message"] += "（已回读 ERP 确认未被占用）"
        else:
            res["message"] += "（⚠ 未能回读 ERP，候选号未校验占用）"
    if res.get("occupied_note"):
        res["message"] += "｜" + res["occupied_note"]
    if res["dup"]:
        res["message"] += "｜⚠ %d 行号仍重复，已拒绝写库" % len(res["dup"])
    return res


# ---------------------------------------------------------------- 写回
def persist_codes(pdf_name, writes, note="ERP 复核自动取号", link_writes=None,
                  match_status="autocode", source="autocode", locked=1, rec=None):
    """把取到的编号 + 分类编号写回解析结果，并记进绑定表，刷新复核页还在。

    writes：[{"index": 部件行号, "code": ERP 编号, "sort_code": 分类编号}]
      定位用 parts 下标 index，不用 fid —— fid 每次重建树都会重新生成，只适合当
      「本次取号请求」的事务号，不适合当写库定位键。
      每行可带 status/source/locked 覆盖调用级默认值（2026-11-05：材料资料保存的
      「品名命中」绑定记 status='matched', source='auto'，建档绑定记 'autocode'）。
    link_writes（2026-11-04 用户口径「产品和部件都需要参与」）：产品/部件行是建树时
      合成的节点，parts 里没有下标。这类行用「树路径」当稳定身份
      {"tree_key": "tree|tab|路径", "code", "sort_code", "name", "part_no", "seq"}，
      只写 erp_bom_link（复核页按同一个键读回来），不碰 cad_parse_parts。

    为什么不复用 biz_erp_fill.manual_link：它入库前会校验「编码在物料库里存在」，
    而刚取的号 ERP 还没建档、本地物料库必然查不到 → 会被它挡回来。所以这里走同
    一套写库动作但跳过存在性校验，并把 source 记成 'autocode' 便于区分与回滚。
    """
    key = str(pdf_name or "").strip()
    if not key:
        return {"ok": False, "msg": "缺少文件名", "written": 0, "link_written": 0}
    todo = []
    for w in (writes or []):
        code = str(w.get("code") or "").strip()
        if not code:
            continue
        try:
            i = int(w.get("index"))
        except (TypeError, ValueError):
            continue
        todo.append((i, code, str(w.get("sort_code") or "").strip(),
                     str(w.get("status") or "").strip() or match_status,
                     str(w.get("source") or "").strip() or source,
                     1 if w.get("locked", locked) else 0))
    link_todo = []
    for w in (link_writes or []):
        tkey = str(w.get("tree_key") or "").strip()
        code = str(w.get("code") or "").strip()
        if not tkey or not code:
            continue
        link_todo.append({
            "tree_key": tkey[:255], "code": code[:64],
            "sort_code": str(w.get("sort_code") or "").strip()[:32],
            "name": str(w.get("name") or "")[:255],
            "part_no": str(w.get("part_no") or "")[:64],
            "seq": w.get("seq"),
            # ★ 2026-11-23：树行（产品/部件）此前把 match_status 写成 'autocode'，
            #   导致建档成功并回读命中的行在复核页仍是「待建档」→ 再点一次重复取号。
            "status": str(w.get("status") or "").strip() or match_status,
            "source": str(w.get("source") or "").strip() or source,
        })
    if not todo and not link_todo:
        return {"ok": True, "written": 0, "link_written": 0, "msg": "没有可写入的编号"}
    changed = 0
    plist, want = [], {}
    if todo:
        try:
            from backend import engine_bom as m
        except Exception as e:                                        # noqa: BLE001
            return {"ok": False, "msg": "引擎不可用：%s" % e,
                    "written": 0, "link_written": 0}
        # ★ 2026-12-02（部署后跨机 DB，一次绑定读两遍大 JSON）：调用方已经读过
        #   解析记录（找行号必须读）时直接传进来复用，省掉一次 db_load_parse。
        _rec = rec if isinstance(rec, dict) and rec.get("parts") is not None else None
        rec = dict(_rec) if _rec else (m.db_load_parse(key) or {})
        plist = list(rec.get("parts") or [])
        if not plist:
            return {"ok": False, "msg": "「%s」没有解析结果，无法写入" % key,
                    "written": 0, "link_written": 0}
        for i, code, sc, st, src, lk in todo:
            if 0 <= i < len(plist):
                want[i] = (code, sc, st, src, lk)
        for i, (code, sc, st, src, lk) in want.items():
            p = plist[i]
            if (str(p.get("erp_material_code") or "") == code
                    and str(p.get("sort_code") or "") == sc):
                continue
            p["erp_material_code"] = code
            if sc:
                p["sort_code"] = sc
            p["erp_match_status"] = st
            changed += 1
        if changed:
            rec["parts"] = plist
            try:
                m.db_save_parse(key=key, parts=plist, assemblies=rec.get("assemblies") or [],
                                product_name=rec.get("product_name", ""),
                                source=rec.get("source") or "autocode")
            except Exception as e:                                    # noqa: BLE001
                return {"ok": False, "msg": "写回解析结果失败：%s" % e,
                        "written": 0, "link_written": 0}
    # 绑定表：部件行按行号定位；产品/部件行按树路径键定位（tree|…）
    linked = 0
    try:
        from business_logic import biz_erp_fill as _erp
        _erp.ensure_tables()
        from sqlalchemy import text
        import datetime as _dt
        now = _dt.datetime.now()
        with _erp._engine().begin() as c:
            # ★ 2026-12-02（部署后跨机 DB，逐行 SELECT 1 判存在把写入链路拖成超时）：
            #   该图纸的 row_key 一次取回做集合，循环里只做内存判断。
            #   原写法每行一次 SELECT，BOM 几十行就是几十次跨机往返。
            _have = {str(r[0]) for r in c.execute(text(
                "SELECT row_key FROM erp_bom_link WHERE pdf_name=:k"),
                {"k": key}).all()}
            for i in sorted(want):
                p = plist[i]
                code = str(p.get("erp_material_code") or "")
                if not code:
                    continue
                sc = str(p.get("sort_code") or "")
                st = str(want[i][2] or "autocode")[:32]
                src = str(want[i][3] or "autocode")[:32]
                lk = int(want[i][4] or 0)
                rk = _erp._row_key(i, p)
                params = {"k": key, "r": rk, "seq": i,
                          "part_no": str(p.get("part_no") or "")[:64],
                          "name": str(p.get("name") or "")[:255],
                          "code": code[:64], "st": st, "src": src, "lk": lk,
                          "note": ("%s｜分类编号 %s" % (note, sc))[:500], "t": now}
                if str(rk) in _have:
                    c.execute(text("UPDATE erp_bom_link SET seq=:seq, part_no=:part_no, "
                                   "name=:name, material_code=:code, match_status=:st, "
                                   "locked=:lk, source=:src, note=:note, updated_at=:t "
                                   "WHERE pdf_name=:k AND row_key=:r"), params)
                else:
                    c.execute(text("INSERT INTO erp_bom_link (pdf_name, row_key, seq, part_no, "
                                   "name, match_key, material_code, match_status, locked, source, "
                                   "note, created_at, updated_at) VALUES (:k, :r, :seq, :part_no, "
                                   ":name, '', :code, :st, :lk, :src, :note, :t, :t)"),
                              params)
                    _have.add(str(rk))
                linked += 1
            for lw in link_todo:
                _seq = lw.get("seq")
                try:
                    _seq = int(_seq) if _seq is not None else 0
                except (TypeError, ValueError):
                    _seq = 0
                params = {"k": key, "r": lw["tree_key"], "seq": _seq,
                          "part_no": lw["part_no"], "name": lw["name"],
                          "code": lw["code"], "st": lw.get("status") or "autocode",
                          "src": lw.get("source") or "autocode",
                          "note": ("%s｜分类编号 %s｜树行（产品/部件）"
                                   % (note, lw["sort_code"]))[:500], "t": now}
                if str(lw["tree_key"]) in _have:
                    c.execute(text("UPDATE erp_bom_link SET seq=:seq, part_no=:part_no, "
                                   "name=:name, material_code=:code, match_status=:st, "
                                   "locked=1, source=:src, note=:note, updated_at=:t "
                                   "WHERE pdf_name=:k AND row_key=:r"), params)
                else:
                    c.execute(text("INSERT INTO erp_bom_link (pdf_name, row_key, seq, part_no, "
                                   "name, match_key, material_code, match_status, locked, source, "
                                   "note, created_at, updated_at) VALUES (:k, :r, :seq, :part_no, "
                                   ":name, '', :code, :st, 1, :src, :note, :t, :t)"),
                              params)
                    _have.add(str(lw["tree_key"]))
                linked += 1
    except Exception as e:                                        # noqa: BLE001
        return {"ok": True, "written": changed, "link_written": 0,
                "msg": "编号已写入解析结果 %d 行；绑定表写入失败（%s）" % (changed, e)}
    skip = len(todo) - len(want)
    return {"ok": True, "written": changed, "link_written": len(link_todo), "linked": linked,
            "msg": "已写入 %d 行 ERP 编号" % changed
                   + ("；产品/部件树行绑定 %d 行" % len(link_todo) if link_todo else "")
                   + ("（%d 条行号越界已跳过）" % skip if skip > 0 else "")}


__all__ = ["DATA_KEYS", "autocode_cfg", "spec_lwh", "sort_index", "resolve_sort_code",
           "build_datas", "post_autocode", "take_codes", "persist_codes"]


if __name__ == "__main__":
    import os
    import sys
    # 允许 `python business_logic/biz_erp_autocode.py` 直接跑（把项目根塞进 sys.path，
    # 否则 import business_logic / common 会找不到，规格解析与类别库都会退化）
    _ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _ROOT not in sys.path:
        sys.path.insert(0, _ROOT)
    print("配置：", json.dumps({k: autocode_cfg().get(k) for k in
                               ("base_url", "path", "timeout")}, ensure_ascii=False))
    print("规格解析：")
    for s in ("1200x450x18", "2440*1220*18", "Ø325.3×壁2.618×L984.999", "Ø50*1.5",
              "400*440", "316L 1622×157.5×14mm", "M12", ""):
        print("   %-28s → %s" % (s or "(空)", spec_lwh(s)))
    if "--probe" in sys.argv:
        # 真实接口连通性探针：用一个不存在的分类，只验证报文与错误回显，不占号
        idx = sort_index()
        print("类别表：%s（%d 条）" % (idx["message"] or "ok", len(idx["rows"])))
        one = [{"SortCode": "ZZZ_PROBE_NO_SUCH_RULE", "brandcode": "", "stylecode": "",
                "grpcode": "", "kitcode": "", "clrcode": "", "rmqltcode": "",
                "NL": 1, "NW": 1, "NH": 1, "fID": "QODER_PROBE"}]
        print("探针：", json.dumps(post_autocode(one), ensure_ascii=False)[:400])
