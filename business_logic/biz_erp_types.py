# -*- coding: utf-8 -*-
"""BOM 行 → ERP 类别（goods_sort）类型落值（2026-11-20 用户实报）。

用户口径
--------
「类型得按我erp传过来的数据，按规则来分，目前类型都没取到」
「图号应该都是一个，因为只有一个图片文件，类型不能为空」

口径
----
1. 类型只从本地 `goods_sort`（ERP 同步的类别树）里取编号，绝不编造；
2. 先按行身份限定货品类型（0项目/1产品/2材料/3部件），只在该类型下匹配，
   避免「层板」被材料类的「其它基材」抢走；
3. 匹配**唯一入口**是 `craft_rules` 里带 `goods_type` + `category_code` 的规则
   （`biz_type_rules.category_hit` → `bom_rules.match_type_rule`）；
4. 规则没点名类别时留空（页面进「处理全部缺口」），不再按行名/材质/关键词猜，
   也不拿该类型根类别冒充；
5. 判不出的货品类型（项目行）不硬发 ERP 类别，界面按「项目」显示。

图号
----
单产品图框时，所有行共用标题栏图号（`drawing_no`）；不改 `part_no`（它还是
树/父子关系的行键）。2026-11-28 用户确认 B 口径：标题栏/图框没有图号时，
允许用 DWG 文件名（去目录/扩展名）作为**来源图纸号**，并在行上标
`_drawing_no_src=source_file`；产品名、part_no 仍不能顶图号。
"""
import os
import re

from common.bom_type_dict import GT_PART, GT_PRODUCT, GT_PROJECT
from business_logic import biz_type_rules
from business_logic.biz_goods_sort import is_type_root


def _norm(s):
    return re.sub(r"[\s\u3000]+", "", str(s or "")).lower()


# 图号占位值（不是真图号）：识别层给产品行编的「未编号 / 未编号-2 / 未命名 / 产品3」。
# 唯一判据出口 —— 解析打标（biz_cad_recognize）与图号统一（unify_single_drawing_no）
# 必须同一套正则，否则「未编号-2」在一处算占位、在另一处算真图号，图号就永远对不上帧。
_PLACEHOLDER_NO_RE = re.compile(r"^(未编号|未命名|未识别|未知产品|产品\d+)(-\d+)?$")


def is_placeholder_drawing_no(v):
    """空值或占位假图号 → True（不可作为来源图号落库/参与帧匹配）。"""
    s = str(v or "").strip()
    if not s:
        return True
    return bool(_PLACEHOLDER_NO_RE.match(s))


def _by_type(index):
    out = {}
    for r in (index or {}).get("rows") or []:
        if not isinstance(r, dict):
            continue
        code = str(r.get("fsortcode") or "").strip()
        if not code:
            continue
        out.setdefault(str(r.get("fgoodstype") or "").strip(), []).append(r)
    return out


def classify_goods_type(row, product_name="", is_assembly=False):
    """行身份 → 1产品 / 2材料 / 3部件 / 0项目（不猜 4~9）。

    ★ 2026-11-30（用户口径「旧兼容代码删掉，判定规则是唯一入口」）：
      已删除「part_no 等于标题栏图号按产品」的历史兜底。产品身份只认显式
      `_is_product_row` / 产品名命中；其余一律按行身份匹配判定规则，不再借图号猜。
    """
    row = row or {}
    nt = str(row.get("node_type") or "").strip().lower()
    if nt == "project":
        return GT_PROJECT
    _ty = str(row.get("type") or "").strip().lower()
    _kd = str(row.get("kind") or "").strip().lower()
    if row.get("_is_product_row") or nt == "product" or _ty == "product" or _kd == "product":
        return GT_PRODUCT
    nm = str(row.get("name") or "").strip()
    pn = str(product_name or "").strip()
    # ★ 2026-11-30：装配行即使名字与产品同名，也不能借名字当产品；
    #   否则产品根下同名的总装部件会被判成 CP001/产品规则。产品身份只认显式证据。
    if pn and nm and _norm(nm) == _norm(pn) and not is_assembly \
            and _ty not in ("assembly", "asm") and _kd not in ("asm", "assembly"):
        return GT_PRODUCT

    base = _base_goods_type(row, is_assembly)
    # ★ 2026-11-23 用户口径：前端「类型分类匹配」规则关键词命中就直接定类型。
    #   放在项目/产品身份判断之后、基础身份判断之前 —— 规则是用户明确配置的
    #   业务口径，优先级高于内置词表和几何推断；项目/产品根行不让规则改身份，
    #   否则会把 BOM 树根拆坏。
    # ★ 2026-11-25：具体关键词规则仍可改类型；`*` 通配只能落在同基础类型的
    #   规则上，避免「产品通用 *」把材料/部件全部改判成产品。
    _custom = biz_type_rules.match_for_base(row, base)
    if _custom:
        return int(_custom["goods_type"])
    return base


def _base_goods_type(row, is_assembly=False):
    """不含自定义规则的行身份判断（供 `*` 通配做类型护栏）。"""
    row = row or {}
    # ★ 2026-11-25：材料身份优先于「是否装配行」——派生材料行有时也被塞进
    #   assemblies，若先按 is_assembly 判部件，`* 全部部件` 会把封边条等材料
    #   改判成 TY01（实测 sort_source=*）。kind=mat 是材料的最硬证据。
    kind = str(row.get("kind") or "").strip().lower()
    if kind == "mat":
        return 2
    if is_assembly:
        return GT_PART
    # `/api/cad_parse_parts/tree` 的 kind 是「材料/部件」的权威分流（category
    # 在旧库/响应里可能已被清空）。自制部件是部件；外购件/材料行才是材料。
    make = str(row.get("make_type") or "").strip()
    if kind == "part":
        if make == "自制":
            return GT_PART
        if make == "外购":
            return 2
    cat = str(row.get("category") or "").strip()
    if cat == "材料":
        return 2
    if cat in ("板件", "部件"):
        return GT_PART
    if cat == "五金" or cat.startswith("五金") or cat.startswith("外购"):
        return 2
    # ★ 2026-11-20 审查补修（口径来源：common/bom_type_dict.infer_goods_type
    #   「make_type 明确是自制 → 3=部件」排在材质字段之前；用户红线
    #   「自制板件/门板归部件 3」）：识别链路（biz_cad_recognize.py:4573）传的
    #   是解析 parts，**没有 kind**（kind 只在 backend/web_api.py 的
    #   /api/cad_parse_parts/tree 里派生），category 又多为空串/「部件」
    #   （cad_design_bom 词表只写「部件」「五金/外购」，切板/开料行直接写空
    #   biz_cad_recognize.py:937/1045/1149）→ 自制板件带材质时掉到下面
    #   「有材质→材料」，自制件被推成 ERP 材料（RmData_Inter）。
    #   不会误伤材料行：派生材料行一律 make_type=外购
    #   （biz_analysis_materials.py:531/1223/1338/1370、
    #   biz_cad_recognize.py:6631 原材料行）。
    if make in ("自制", "自制件"):
        return GT_PART
    if make == "外购":
        return 2
    # ★ 2026-11-20 审查补修（口径来源：common/part_schema.CATEGORY_VALUES
    #   只有 部件/材料/工序/空，常规取值就是「部件」；外购部件/标准件
    #   在 bom_type_dict 里也归 3=部件）：category 明确是「部件」的行不能
    #   因为带材质就变成材料（旧库行 make_type 为空时的唯一逃生口）。
    if cat in ("部件",):
        return GT_PART
    if str(row.get("material") or "").strip():
        return 2
    return GT_PART


def _pick_category(row, gt, index, product_name=""):
    """在指定货品类型下选一个真实类别；返回 (code, name, source)。"""
    typed = _by_type(index).get(str(gt), [])
    # ★ 2026-11-25 用户口径（「分类不能用最顶层的 Fg Sort / Pt Sort / Rm Sort」）：
    #   类型根不是可选类别，候选池里剔除，也不再用它兜底。
    typed = [r for r in typed if not is_type_root(r.get("fsortcode"))]
    if not typed:
        return "", "", ""

    def _display(r):
        return (str(r.get("fsortcode") or "").strip(),
                str(r.get("fsortname") or "").strip())

    # ★ 2026-11-25：规则只存 ERP 类别编号（category_code）→ 直接按编号命中；
    #   旧规则只有类别名时仍按名称兼容，存量配置迁移前不会掉分类。
    _custom = biz_type_rules.category_hit(row, gt)
    if _custom:
        cc = str(_custom.get("category_code") or "").strip()
        cn = _norm(_custom.get("category_name"))
        hit = [r for r in typed if cc and str(r.get("fsortcode") or "").strip() == cc]
        if not hit and cn:
            hit = [r for r in typed if _norm(r.get("fsortname")) == cn]
        if hit:
            r = sorted(hit, key=lambda x: (len(str(x.get("fsortcode") or "")),
                                           str(x.get("fsortcode") or "")))[0]
            return _display(r)[0], _display(r)[1], "自定义:" + _custom["keyword"]

    # ★ 2026-11-25（用户口径「这三个字段的入口只能从这个规则出来，其他入口代码都得删除」）：
    #   ERP 类别不再是兜底来源 —— 不再按行名/材质精确同名、也不再走
    #   `_ERP_CATEGORY_HINTS`（该表已从 bom_rules 删除）。规则没点名类别就返回空，
    #   交给「处理全部缺口」让用户选；不猜、不拿根类别冒充。
    return "", "", ""


def assign_erp_types(parts, assemblies=None, product_name="", product_tree=None,
                     index=None, log=None):
    """给 parts/assemblies 每行补 ERP 类别编号 + 中文类型名。

    已带 `sort_code` 且能映射到本行货品类型的行保留原值；否则按规则重选。
    返回落值行数。
    """
    rows = []
    for r in (parts or []):
        if isinstance(r, dict):
            rows.append((r, False))
    for a in (assemblies or []):
        if isinstance(a, dict):
            rows.append((a, True))
    if not rows:
        return 0
    try:
        if index is None:
            from business_logic.biz_erp_autocode import sort_index
            index = sort_index()
    except Exception as e:                                        # noqa: BLE001
        if log is not None:
            log.append("[cad·类型] 读 ERP 类别库失败（不阻断）：%s: %s"
                       % (type(e).__name__, str(e)[:100]))
        return 0
    if not (index or {}).get("rows"):
        if log is not None:
            log.append("[cad·类型] ERP 类别库为空（未同步 goods_sort），类型保持原值")
        return 0
    filled = 0
    for row, is_asm in rows:
        gt = classify_goods_type(row, product_name=product_name, is_assembly=is_asm)
        row["goods_type"] = gt
        if gt == GT_PROJECT:
            row.setdefault("sort_name", "项目")
            continue
        # ★ 2026-11-25（用户口径「分类只能从规则出来，统一唯一入口」）：
        #   删掉「行内已有 sort_code 保留」和二次自定义分支 —— 分类只有一个入口：
        #   _pick_category（内部只调 biz_type_rules.category_hit → craft_rules）。
        #   规则没点名类别就清空，交给缺口弹窗；不再拿旧落库值/根类别冒充。
        code, name, src = _pick_category(row, gt, index, product_name=product_name)
        if code:
            row["sort_code"] = code
            row["sort_name"] = name
            row["sort_source"] = "ERP规则·" + src
            filled += 1
        else:
            row["sort_code"] = ""
            row["sort_name"] = ""
            row.pop("sort_source", None)
    if log is not None:
        log.append("[cad·类型] 按 goods_sort 落类型 %d/%d 行" % (filled, len(rows)))
    return filled


def _source_file_stem(source_file):
    """DWG/DXF 文件名 → 来源图纸号（去目录、去扩展名，其余原样保留）。"""
    s = str(source_file or "").strip()
    if not s:
        return ""
    return os.path.splitext(os.path.basename(s))[0].strip()


def unify_single_drawing_no(parts, assemblies=None, product_tree=None,
                            title_drawing_no="", source_file="",
                            product_name="", frame_nos=None):
    """单产品图框 → 所有行共用同一个来源图号（写入 drawing_no，不动 part_no）。

    优先级（2026-11-28 用户确认 B 口径，2026-12-02 补帧号权威）：
      ① **帧图号唯一**（frames/*.png 的文件名来源，`_frame_drawing_nos`）—— 图号
         必须与图纸图片对得上，帧号是唯一权威；多帧多号时不统一（每行各自成图）；
      ② 标题栏/图框真图号；
      ③ 产品树根的真实图号（排除“产品名当图号”的兜底值）；
      ④ 以上都没有 → DWG 文件名作为**来源图纸号**，标
         `_drawing_no_src=source_file`，用于无标题栏图纸的来源追溯。
    产品名、part_no、产品编号仍不得顶替图号。

    ★ 2026-12-02（用户实报「图号得跟图纸的图片对应上，现在解析出来对不上」）：
      行图号过去是「谁给都收」——明细表、产品名、文件名、未编号-N 各写一套，
      于是 275G11C18 全表 275G11C18、J3577 全表 未编号-2，前端按 no 匹配
      frames 的图号必然失败，点行只能弹「没有对应图框」。这里把判据收成一处：
      · 行值就是**源文件名**、或是**占位假号** → 允许用帧号覆盖（旧判据只认
        `_cur == dno`，帧号与文件名不同时判不出，正是 275G11C18 的病根）；
      · 帧号去重后 >1 → 不统一，绝不把多帧图串成同一个号（BTT1174 25 框）。
    """
    pt = [p for p in (product_tree or []) if isinstance(p, dict)]
    # 多产品图纸必须保留每个图框自己的号，单产品统一只在这里做。
    if len(pt) > 1:
        return 0
    # 帧图号（与 frames 同序，可重复）→ 去重只留真号；多帧多号 = 每行各自成图，不统一。
    _uniq_fnos = []
    for _x in (frame_nos or []):
        _v = str(_x or "").strip()
        if _v and not is_placeholder_drawing_no(_v) and _v not in _uniq_fnos:
            _uniq_fnos.append(_v)
    if len(_uniq_fnos) > 1:
        return 0
    _pname = str((pt[0] if pt else {}).get("name") or product_name or "").strip()
    _frame = str((pt[0] if pt else {}).get("drawing_no") or "").strip()
    _title = str(title_drawing_no or "").strip()
    _src_stem = _source_file_stem(source_file)

    def _pick(v):
        # 标题栏/图框值如果正好就是文件名，按 B 口径标 source_file，界面才能看出
        # 这是“文件名来源”，不是标题栏真图号。
        return (v, "source_file") if (_src_stem and v == _src_stem) else (v, "drawing")

    if _uniq_fnos:
        dno, _dno_src = _uniq_fnos[0], "drawing"
    elif _title:
        dno, _dno_src = _pick(_title)
    elif _frame and not (_pname and _frame == _pname):
        dno, _dno_src = _pick(_frame)
    else:
        dno, _dno_src = _src_stem, "source_file"
    if not dno:
        return 0
    n = 0
    for r in list(parts or []) + list(assemblies or []):
        if not isinstance(r, dict):
            continue
        if str(r.get("node_type") or "").strip().lower() == "project":
            continue
        _cur = str(r.get("drawing_no") or "").strip()
        _cur_src = str(r.get("_drawing_no_src") or "").strip().lower()
        # ★ 2026-11-27（BTT1174 实测）：明细表行已经从「所属子装配表标题」拿到
        #   来源图号（BTT1174-01/02…）。单产品兜底只能补空行，绝不能把
        #   子装配来源号统一覆盖成总装号 BTT1174 —— 那样又回到「来源不可追溯」。
        # 2026-11-28 B 口径：产品名兜底值（_cur == _pname）不算真图号，允许替换。
        _is_product_name_fallback = bool(_pname and _cur == _pname)
        # ★ 2026-12-02：行值就是**源文件名** → 来源兜底，不是真图号，允许被帧号替换。
        #   （旧判据是 `_cur == dno`，帧号≠文件名时判不出 —— 275G11C18 的病根。）
        _is_source_file_value = bool(_src_stem and _cur == _src_stem)
        # ★ 2026-12-02：「未编号-N」占位假号同样不是真图号，允许被帧号替换，
        #   否则点行永远找不到图框（J3577 实测 74 行）。
        _is_placeholder = bool(_cur) and is_placeholder_drawing_no(_cur)
        if _cur and not r.get("drawing_no_generated") and not _is_product_name_fallback \
                and not _is_source_file_value and not _is_placeholder:
            if _cur_src == "missing":
                # 历史行有真值但源标记残留 missing：这里清掉，落库/缺口不再两套口径。
                r["_drawing_no_src"] = "drawing"
            continue
        if _cur and _cur == dno:
            # 值已是目标图号（例如本就是文件名兜底）→ 只把来源标记扶正。
            r["_drawing_no_src"] = _dno_src
            r.pop("_drawing_no_pending", None)
            continue
        r["drawing_no"] = dno
        r["drawing_no_generated"] = False
        r["_drawing_no_src"] = _dno_src
        r.pop("_drawing_no_pending", None)
        _prov = r.get("provenance")
        if isinstance(_prov, dict):
            if not str(_prov.get("drawing_no") or "").strip():
                _prov["drawing_no"] = dno
            if _dno_src == "source_file":
                _prov["source_file"] = dno
        n += 1
    return n
