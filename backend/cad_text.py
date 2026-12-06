# -*- coding: utf-8 -*-
"""标题栏 / 明细表 / 文本 BOM 抽取（块属性、列角色推断、图号识别）

★ 2026-10-20 单体拆分（阶段三）：本模块自 backend/cad_parser.py 按职责拆出，
  正文原样搬迁（含注释），行为零变更；cad_parser.py 现为门面，按名 re-export。
"""

import os
import re

from common.cad_text_codec import decode_mif_escapes


# ==========================================================================
# ②c 图纸元数据（标题栏 / 技术说明）+ 视图聚类  —— 2026-10-09 新增
# ==========================================================================
# 为什么必须有 extract_titleblock：
#   家具厂 DWG 的「产品身份」几乎全写在图纸空间(Layout)的图框标题栏里 ——
#   图号、W*D*H 规格、材质、封边工艺、五金。这些信息不在 modelspace 的几何里，
#   靠轮廓/面积永远推不出来。旧版只读 modelspace → 上层拿不到产品身份，
#   只能退而求其次去读旁边的工件清单 xlsx（一旦没有配套清单就彻底失效）。
def extract_titleblock(raw):
    """从图纸空间布局抽出产品身份：图号 / 规格 / 材质 / 工艺 / 五金。

    纯图纸可得，不依赖任何外部清单。取不到的字段不出 key 或为 None ——
    刻意不用空串，因为空串会让上层误判成"已识别出但为空"，从而停止重试链路。
    """
    tb = []
    model_items = []          # ★ 2026-11-30：模型空间标题栏回退证据
    for t in raw.get("texts") or []:
        # 图纸空间是标题栏主路径；Model 里的文字大多是尺寸引线/工序标记。
        # 但 BTT1174 这类从其他 CAD 导入的图，整个标题栏就画在 Model：
        # 图号 BTT1174、产品名 TT床、組立尺寸:2118x985x1586mm 全是 MTEXT。
        # 旧逻辑一律跳过 Model → 标题栏永远 {}，产品图号/规格无处可取。
        for ln in (t.get("lines") or [str(t.get("text") or "")]):
            ln = str(ln or "").strip()
            if len(ln) < 2:
                continue
            if t.get("layout") == "Model":
                _pos = t.get("pos") or (None, None)
                try:
                    if _pos[0] is not None and _pos[1] is not None:
                        model_items.append((float(_pos[0]), float(_pos[1]), ln))
                except (TypeError, ValueError):
                    pass
                continue
            tb.append(ln)
    # 模型空间回退：只在能证明是“标题栏”时补字段，不把普通尺寸文字当标题栏。
    # 证据：文件名主体命中无后缀总装图号，或出现明确的組立尺寸声明。
    _model_dims = overall_dims_from_texts(
        [{"text": _x[2], "pos": [_x[0], _x[1]]} for _x in model_items])
    _model_code, _model_name = _find_root_title(model_items)
    _model_is_title = bool(_model_dims or _model_code)
    if not tb and not _model_is_title:
        return {}
    blob = "\n".join(tb) if tb else ""
    out = {"text_count": len(tb), "preview": tb[:40]}
    if _model_dims:
        out["spec"] = _model_dims["raw"]
        out["width_mm"] = _model_dims["width"]
        out["depth_mm"] = _model_dims["depth"]
        out["height_mm"] = _model_dims["height"]
        out["dimension_source"] = "model_text_overall"
    if _model_code and not out.get("drawing_no"):
        _stem = os.path.basename(str(raw.get("source") or "")).rsplit(".", 1)[0]
        # 仅当文件名能证明这个号，或没有其他图号证据时采用，避免把视图标题当总装图号
        if _model_code in _stem or not tb:
            out["drawing_no"] = _model_code
            if _model_name and not out.get("name"):
                out["name"] = _model_name
            out["drawing_no_source"] = "model_text_title"
    if not blob:
        return out

    # ① 成品规格（家具行业写法：1500W*250D*828H）
    m = re.search(r"(\d+(?:\.\d+)?)\s*[Ww宽]\s*\*\s*(\d+(?:\.\d+)?)\s*[Dd深]\s*\*\s*"
                  r"(\d+(?:\.\d+)?)\s*[Hh高]", blob)
    if m:
        out["width_mm"] = float(m.group(1))
        out["depth_mm"] = float(m.group(2))
        out["height_mm"] = float(m.group(3))
        out["spec"] = "%gx%gx%g" % (out["width_mm"], out["depth_mm"], out["height_mm"])

    # ② 图号：B12217-CP-15 / GF796-1520；排除纯页码 P13-1、图幅 A-1
    codes = re.findall(r"\b([A-Za-z]{1,4}\d{2,}(?:[-_][A-Za-z0-9]{1,6}){1,3})\b", blob)
    codes = [c for c in codes if not re.fullmatch(r"[PpAa]\d+[-\d]*", c)]
    if codes:
        # 选主图号：标题栏里往往有「本图号 + 关联件号/旧图号」多个候选。
        # 2026-10-09 实测坑：B12217-CP-15 图纸上 GF796-1520 出现 2 次、真图号只 1 次，
        # 单纯取"频次最高"会选出旧代号。故优先级改为：
        #   ① 与文件名主体匹配者（图纸文件名几乎总能对上图号）——最可靠
        #   ② 否则退回频次最高者
        _stem = os.path.basename(str(raw.get("source") or "")).rsplit(".", 1)[0]
        hit = [c for c in codes if c in _stem or _stem.startswith(c)]
        if hit:
            out["drawing_no"] = max(hit, key=len)          # 取更长、更完整的一个
        else:
            out["drawing_no"] = max(set(codes), key=codes.count)
        rest = sorted(set(codes) - {out["drawing_no"]})
        if rest:
            out["related_codes"] = rest[:8]

    # ③ 技术说明段落（紧随"技术说明："之后，直到下一个空行）
    notes = []
    ms = re.search(r"技术说明[:：]?(.*?)(?:\n\s*\n|$)", blob, re.S)
    if ms:
        for ln in ms.group(1).splitlines():
            ln = ln.strip(" 　,，;；.。")
            if len(ln) >= 2:
                notes.append(ln)
    if not notes:                                   # 兜底：捞含"材质/封边/工艺"的整行
        for ln in blob.splitlines():
            if any(k in ln for k in ("材质", "封边", "工艺", "扪", "三聚")):
                notes.append(ln.strip())
    # 甩掉混进来的纯代号行（技术说明段里常夹杂图号本身），它不是技术要求
    notes = [n for n in notes if not re.fullmatch(r"[A-Za-z0-9\-_]{4,}", n)]
    if notes:
        out["tech_notes"] = notes[:12]

    def _grep(kws, limit=8):
        res = []
        for ln in blob.splitlines():
            ln = ln.strip()
            if 2 <= len(ln) <= 60 and any(k in ln for k in kws) and ln not in res:
                res.append(ln)
        return res[:limit] or None

    _m = _grep(("材质", "MFC", "刨花", "三聚", "密度板", "多层", "暖白"))
    if _m:
        out["material_lines"] = _m
    _p = _grep(("工艺", "封边", "扪", "软包", "同色"))
    if _p:
        out["process_lines"] = _p
    _h = _grep(("拉手", "铰链", "滑轨", "五金", "螺丝", "脚钉", "翻转"))
    if _h:
        out["hardware_lines"] = _h

    for k in ("三视图", "组合图", "拆单图", "装配图", "包装图", "开料图"):
        if k in blob:
            out["drawing_type"] = k
            break
    return out


# ==========================================================================
# ②b 属性块（INSERT + ATTRIB）直读 —— 矢量解析的「主路径」
# ==========================================================================
# 为什么这一步必须排在 AI 前面：
#   规范图纸里，部件信息是**画在图块属性里的**（MODEL / QTY / MATERIAL / 品名 …），
#   这是 AutoCAD「数据提取 DATAEXTRACTION」读的那份数据 —— 结构化、零歧义、零幻觉。
#   让多模态模型去「看字猜名」属于拿概率换确定：模型会把标题栏署名（ZINUS / S.H.Jang）
#   当构件名，也会给家具板件套 Q235。所以口径定为：
#       **矢量解析为主（属性块 + 几何），AI 只补矢量够不到的地方。**
_ATTR_FIELD_MAP = (
    # ★ 2026-10-29 数夫分类编号 SortCode（ERP 自动取号的规则键）。
    #   必须排在 code 之前：_attr_field_of 的第二轮「包含匹配」里 "code" 会把
    #   SORTCODE 抢成图号，"代号" 会把「类别代号」抢成图号。
    ("sort_code", ("sortcode", "分类编号", "类别编号", "类别代号", "物料分类",
                   "分类码", "erp类别", "품분류")),
    ("name", ("name", "名称", "品名", "품명", "partname", "part", "item", "품목", "件名")),
    ("code", ("code", "partno", "part_no", "代号", "图号", "件号", "编码", "物料编码",
              "품번", "dwgno", "dwg", "drawingno", "no")),
    ("material", ("material", "matl", "mat", "材料", "材质", "재질", "材质名称")),
    ("spec", ("spec", "specification", "规格", "规格型号", "규격", "size", "dimension")),
    ("qty", ("qty", "quantity", "count", "ea", "数量", "件数", "수량", "单套数", "单套")),
    ("unit", ("unit", "单位", "단위", "uom")),
    ("remark", ("remark", "note", "memo", "备注", "비고", "说明")),
    # ⚠ edge_code 必须排在 edge 之前：_attr_field_of 先做"包含匹配"，
    # 若 edge 在前，"封边方式"/"封几边"会被 "封边" 抢走而落不到 edge_code。
    ("edge_code", ("edge_code", "封边方式", "封几边", "封边边", "edgecode", "edge_side", "封边码")),
    ("edge", ("edge", "封边", "edge_banding", "封边条", "封边材料")),
    ("grain", ("grain", "纹理", "纹理方向", "木纹", "纹路", "texture", "grain_dir")),
    ("hardware", ("hardware", "五金", "五金型号", "五金件", "硬件", "fitting")),
    ("thickness", ("thickness", "thk", "厚度", "厚", "t")),
    ("length", ("length", "len", "长", "成品长", "l")),
    ("width", ("width", "wid", "宽", "成品宽", "w")),
    ("weight", ("weight", "wt", "重量", "单重", "kg")),
    # ---- 2026-10-11 补齐（用户追问「标题栏字段定位不到」时实测出的缺口）----
    # 诊断 A项目图纸：17 个标签被 _attr_field_of 丢弃，其中「版次」最要命 ——
    # 坚朗标题栏写「版次」而 ZwmFrameMain 写「版本」，不归一就永远读不到版本。
    ("version", ("version", "rev", "revision", "版次", "版本", "制版", "图版本")),
    ("process_route", ("processroute", "routing", "工艺路线", "加工路线", "工艺流程")),
    ("surface_treatment", ("surfacetreatment", "surface treatment", "finish",
                           "表面处理", "表面处理要求", "表面要求")),
    ("scale", ("scale", "比例")),
    ("page", ("page", "页码", "页数", "第页", "共页")),
    # 序号是明细行的行号：模型序号 ↔ 图面球标绑定要靠它，缺了连线会串位
    ("seq", ("seq", "序号", "项次", "itemno", "no_")),
)


# 只有命中这些字段之一，才认为这块「带有效部件信息」；纯图形块没有属性，直接跳过
_ATTR_CORE_FIELDS = ("name", "code", "material", "spec")


def _attr_field_of(tag):
    """属性标签 → 标准字段名（中/英/韩、去分隔符、大小写无关）。"""
    t = re.sub(r"[\s_\-（）()【】\[\]：:．.]", "", str(tag or "").strip().lower())
    if not t:
        return ""
    # 先整体精确匹配，再做包含匹配 —— 否则 "NO" 会把 "PARTNO" 抢走
    def normalized(value):
        return re.sub(r"[\s_\-（）()【】\[\]：:．.]", "", value.lower())
    for field, kws in _ATTR_FIELD_MAP:
        if any(t == normalized(k) for k in kws):
            return field
    for field, kws in _ATTR_FIELD_MAP:
        for k in kws:
            # l/t/w/no 等短标签只允许精确命中，避免 TOTAL/COLOR 被错认成尺寸/图号。
            k = normalized(k)
            if (len(k) > 2 or not k.isascii()) and k in t:
                return field
    return ""


# —— 标题栏 / 图框 / 明细表 识别（2026-10-10 新增）——
# 规范图纸里「图块属性」不只有部件信息，还有：
#   · 标题栏块（图号/名称/材料/比例/版本/审核/批准…）—— 是产品身份，不是部件；
#   · 明细表行块（序号/图号/名称/材料/数量/备注…）—— 一行一个部件，且同一块定义被
#     INSERT 多次（每个部件一行），绝不能按块名聚合（否则 5 行并成 1 行、数量全乱）。
# 这三种要分别处理：标题栏→抽元数据并剔除；明细表行→逐实例成行；其余→原聚合逻辑。
# 注意：绝不能放 "frame" / "title" 这类英文泛匹配 —— 本 CAD 系统的图块名统一带
# "ZwmFrameMain_25_..." 前缀（FrameMain = 拆单软件框架块），一旦放 "frame" 会把所有块
# （含明细表行块）误判成标题栏，导致明细表被吞进元数据、部件 0 行。只保留精确的中文标题块信号。
_TITLEBLOCK_NAME_KW = ("标题栏", "图框", "分区图框", "工程类事业部")
_TITLEBLOCK_TAGS = ("比例", "版本", "审核", "批准", "设计", "校对", "工艺路线", "页码", "页数", "重量",
                    "图号", "图纸编号")
_MINGXI_NAME_KW = ("明细", "明细表", "bom", "parts", "工程类1", "物料表", "部件表")


def _is_titleblock(bname, attribs):
    """判定一个块是不是标题栏 / 图框（应抽成产品身份，不参与 BOM 行）。"""
    s = str(bname or "").lower()
    if any(k in s for k in _TITLEBLOCK_NAME_KW):
        return True
    if "表面处理" in s and "表面处理" in (attribs or {}):   # 表面处理标注块：元数据，非部件
        return True
    tags = {str(t).strip() for t in (attribs or {}).keys()}
    # 页码/页数是页签专用字段，部件属性不可能带页码 → 单命中即判定。
    # A12 实测：页签块 zw$FB37 只有「页码/图号」两个属性，旧逻辑要 >=2 个内置标签
    # 才认，结果被当成「同名块聚合」→ 凭空生成 A12 ×6 的假部件行。
    if "页码" in tags or "页数" in tags:
        return True
    if sum(1 for t in _TITLEBLOCK_TAGS if t in tags) >= 2:
        return True
    if "工艺路线" in tags or ("审核" in tags and "批准" in tags):
        return True
    return False


def _is_mingxi_row(bname, attribs):
    """判定一个块是不是「明细表行模板」：同一块被 INSERT 多次，每次是一行部件。

    强信号：块属性里含「序号」（明细表每行都有流水号）。弱信号：块名含 明细/物料表…。
    """
    tags = {str(t).strip().upper() for t in (attribs or {}).keys()}
    if "序号" in tags or "项次" in tags or "ITEM" in tags:
        return True
    s = str(bname or "").lower()
    if any(k in s for k in _MINGXI_NAME_KW):
        return True
    return False


def _map_attribs(attribs):
    """把一块的属性（tag→text）映射到标准字段（复用 _attr_field_of）。"""
    fields = {}
    for tag, val in (attribs or {}).items():
        f = _attr_field_of(tag)
        if not f:
            continue
        v = str(val or "").strip()
        if v and not fields.get(f):
            fields[f] = v
    if not fields.get("spec"):
        L = fields.get("length", "")
        W = fields.get("width", "")
        T = fields.get("thickness", "")
        if L and W:
            fields["spec"] = "×".join(x for x in (L, W, T) if x)
    return fields


def _build_attr_row(bname, fields, raw_attribs, count, src="attrib"):
    f = dict(fields)
    return {
        "block_name": str(bname or "").strip(),
        "count": count,
        "_src": src,
        "name": f.get("name", "") or f.get("code", "") or str(bname or "").strip(),
        "code": f.get("code", ""),
        "material": f.get("material", ""),
        # 备注右侧独立料别列（S料/R料）：只作为行标签，不混进备注/材质
        "material_tag": f.get("material_tag", ""),
        "spec": f.get("spec", ""),
        # ★ 2026-11-28：明细表「成品用料」的下料长度必须跟到部件行，
        #   否则 net_dims 只能拿到截面规格，净长永远是 0。
        "cut_length": f.get("cut_length"),
        "make_type": f.get("make_type", ""),
        "material_code": f.get("material_code", ""),
        "unit": f.get("unit", ""),
        "remark": f.get("remark", ""),
        # ★ 2026-10-29 数夫分类编号（属性块/明细表带这一列时才有值；下游取 ERP 新编码用）
        "sort_code": f.get("sort_code", ""),
        "edge": f.get("edge", ""),
        "edge_code": f.get("edge_code", ""),
        "grain": f.get("grain", ""),
        "hardware": f.get("hardware", ""),
        "weight": f.get("weight", ""),
        # 表格行未写数量不是一件；实体块才允许使用引用次数。
        "qty": f.get("qty") if f.get("qty") not in (None, "") else (count if src == "attrib" else None),
        "_qty_basis": ("explicit_multi_insert" if src == "attrib" and count > 1 else "explicit")
                      if f.get("qty") not in (None, "") else ("insert_count" if src == "attrib" else "unconfirmed"),
        "_seq": str((raw_attribs or {}).get("序号") or (raw_attribs or {}).get("项次") or "").strip(),
    }


_CUT_EXPR_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)(?:\s*\+\s*(\d+(?:\.\d+)?))?\s*$")
_MAKE_TYPE_WORDS = {
    "自製": "自制", "自制": "自制", "外購": "外购", "外购": "外购",
    "外购件": "外购", "外协": "外购",
}


def _classify_finished_material(row, val):
    """「成品用料」列值域拆分：下料长度 / 自制外购 / 料号 / 材料名。

    ★ 2026-11-28（BTT1174 根因）：该厂图纸这一列写的是**下料长度**
      （1581、265、336+3、919+4、2022…），不是 ERP 料号。旧版把纯数字
      当 material_code/material，1581 被当材料、336+3 被当材料名，
      于是 net_l 永远是 0。这里统一切成 `cut_length`（mm，N+N 求和）。
    """
    val = str(val or "").strip()
    if not val:
        return
    _mk = _MAKE_TYPE_WORDS.get(val)
    if _mk:
        row["make_type"] = _mk
        return
    m = _CUT_EXPR_RE.match(val)
    if m:
        try:
            row["cut_length"] = round(float(m.group(1)) +
                                      (float(m.group(2)) if m.group(2) else 0.0), 3)
            row["cut_length_raw"] = val
        except (TypeError, ValueError):
            pass
        return
    # R料 / S料 / 原材料：是取材属性，不是材料名；留给名称启发式判自制/外购
    if val.upper() in ("R料", "S料", "R", "S") or "原材料" in val:
        row["raw_flag"] = val
        return
    # 带点/斜杠/长数字的才是真物料编码；2~6 位纯数字在下料表里已按长度处理
    if re.fullmatch(r"[0-9][0-9A-Za-z._/-]{5,}", val):
        row["material_code"] = val
        return
    row["material"] = val


def _titleblock_meta_from(bname, attribs):
    m = {}
    # ⚠「版次」必须和「版本」并列 —— 实测 A项目图纸里两套图框各写一个：
    #   坚朗标题栏用「版次」、ZwmFrameMain_* 用「版本」。只认「版本」的那几年，
    #   坚朗那 13 张图纸的 version 一直是空的。
    tag_map = {"图号": "drawing_no", "代号": "drawing_no", "名称": "name",
              "材料": "material", "材质": "material", "规格": "spec",
              "比例": "scale", "版本": "version", "版次": "version",
              "rev": "version", "revision": "version",
              "工艺路线": "process_route", "表面处理": "surface_treatment",
              "客户": "client", "项目": "client", "重量": "weight",
              "页数": "page", "页码": "page",
              # 署名位（人名/日期）不是部件信息，但它是图纸身份的一部分，
              # 单独收进 sponsorship 类字段，避免被当成部件属性。
              "设计": "designed_by", "校对": "checked_by",
              "工艺": "process_by", "审核": "reviewed_by", "批准": "approved_by",
              "设计日期": "designed_date", "校对日期": "checked_date",
              "工艺日期": "process_date", "审核日期": "reviewed_date",
              "批准日期": "approved_date"}
    for tag, val in (attribs or {}).items():
        key = tag_map.get(str(tag).strip())
        if key and val:
            m[key] = str(val).strip()
    return m


def _looks_like_mingxi_by_content(insts):
    """弱信号：按**内容**判定是不是明细表行块（没有「序号」标签时的兜底）。

    dxf-mcp 项目的做法：只要块属性里有 PARTNO/QTY/MATERIAL 就算部件行，不要求序号。
    本函数的判定条件（全部满足）：
      1. 同一块被 INSERT ≥ 2 次（才可能是明细表）
      2. 各实例的核心字段（name/code/material/spec/qty）值**不一致**
         —— 一致 = 真·标准件块（如 5 个相同螺栓），应聚合；
            不一致 = 每次 INSERT 是不同部件行（如明细表里每行图号/名称都不同），应逐行展开。
      3. 至少有 2 个核心字段有值（排除只带空属性的装饰块）

    返回 True 表示应按明细行块处理（逐实例成行）。
    """
    if len(insts) < 2:
        return False
    core_fields = ("name", "code", "material", "spec", "qty")
    mapped = [_map_attribs(a) for a in insts]
    # 条件 3：至少 2 个核心字段有值
    first_filled = sum(1 for k in core_fields if mapped[0].get(k))
    if first_filled < 2:
        return False
    # 条件 2：核心字段值不一致
    for k in core_fields:
        vals = {str(m.get(k) or "").strip() for m in mapped}
        vals.discard("")
        if len(vals) >= 2:
            return True
    return False


def extract_block_attributes(prepared):
    """① 直读图块属性（INSERT + ATTRIB）→ 结构化部件清单 + 标题栏元数据。

    相当于 AutoCAD 的 DATAEXTRACTION：把图纸里**已经填好**的部件属性原样读出来，
    不调模型、不猜、不幻觉。

    ★ 与旧版的关键差异（2026-10-10）：
      旧版按「块名」聚合（同名块 N 次 = 数量 N），对普通部件块是对的，但对
      「明细表行块」（同一块定义被 INSERT 多次、每次是一行部件）会错误地把 N 行并成
      1 行、并把数量当作块引用次数。现改为：
        · 标题栏 / 图框 / 表面处理块 → 抽成 titleblock_meta，并从部件清单剔除；
        · 明细表行块（属性含「序号」，或按内容判定为多行部件）→
          **逐 INSERT 实例成一行**，数量取「数量」属性，按「序号」排序，绝不聚合；
        · 其余块 → 维持原「同名聚合」逻辑（count = 引用次数）。

    ★ 2026-11-08 新增（P0-2）：
      弱信号判定 `_looks_like_mingxi_by_content`：同一块多次 INSERT 且各实例核心字段
      值不一致时，即使没有「序号」标签，也按明细行块逐实例成行。参考 dxf-mcp
      （OmniZenRaj）的 BOM 提取逻辑：块属性带 PARTNO/QTY 即为部件行，不依赖序号标签。

    返回 (rows, titleblock_meta)。
    """
    groups = {}
    for ins in (prepared.get("blocks") or []):
        bname = str(ins.get("block_name") or "").strip()
        if not bname or bname.startswith("*"):      # 匿名块（*U / *D / *T）
            continue
        attribs = ins.get("attribs") or {}
        if not isinstance(attribs, dict) or not attribs:
            continue
        groups.setdefault(bname, []).append(attribs)

    rows, tb_meta = [], {}
    for bname, insts in groups.items():
        first = insts[0]
        # ★ 先判「明细表行」（强信号：属性含「序号/项次/ITEM」），必须排在标题栏之前。
        #   原因：明细表块名往往也带 "Frame/工程类" 字样，若先判标题栏会被误吞进元数据，
        #   导致明细表 0 行部件。有了 序号 强信号，任何带序号的块都优先按「一行一部件」处理。
        if _is_mingxi_row(bname, first) or _looks_like_mingxi_by_content(insts):
            # 逐实例成行（明细表每行 = 一个部件），按序号排序；无序号按 code/name 兜底排序
            seq_rows = []
            for idx, a in enumerate(insts):
                sv = str(a.get("序号") or a.get("项次") or "").strip()
                try:
                    sv_int = int(re.sub(r"\D", "", sv) or 9999)
                except Exception:
                    sv_int = 9999
                seq_rows.append((sv_int, idx, a))
            seq_rows.sort(key=lambda x: (x[0], x[1]))
            for _, _, a in seq_rows:
                fields = _map_attribs(a)
                if not any(fields.get(k) for k in _ATTR_CORE_FIELDS):
                    continue
                rows.append(_build_attr_row(bname, fields, a, count=1, src="mingxi"))
            continue
        if _is_titleblock(bname, first):
            tb_meta.update(_titleblock_meta_from(bname, first))
            # 表面处理块可能单独存在，标题栏块里也可能内嵌「表面处理」属性
            if "表面处理" in (first or {}):
                tb_meta.setdefault("surface_treatment", str(first["表面处理"]).strip())
            continue
        # 其余块：原聚合逻辑（同名块引用次数 = 数量）
        agg = {"count": len(insts), "fields": {}}
        for a in insts:
            f = _map_attribs(a)
            for k, v in f.items():
                agg["fields"].setdefault(k, v)
        if not any(agg["fields"].get(k) for k in _ATTR_CORE_FIELDS):
            continue
        rows.append(_build_attr_row(bname, agg["fields"], agg["fields"], agg["count"], src="attrib"))
    return rows, tb_meta


# BOM 表头块名模式（可扩展）
_BOM_HEADER_BLOCK_RE = re.compile(r"(?i)(bom_spec|bom_header|明细表头|parts_list|bom_table)")


# 列标签 → 标准字段名映射（中英文）
_BOM_COL_ALIAS = {
    "no": "code", "no.": "code", "序号": "code", "项次": "code", "item": "code",
    "name": "name", "名称": "name", "部件名": "name", "part": "name",
    "spec": "spec", "specifications": "spec", "规格": "spec", "规格型号": "spec",
    # ★ 2026-11-27：表头常写「材料規格」「材料规格」（BTT1174 实测即此写法）
    "材料规格": "spec", "材料規格": "spec",
    "qty": "qty", "q'ty": "qty", "数量": "qty", "单套数": "qty",
    "material": "material", "材料": "material", "材质": "material",
    # ★ 2026-11-27（BTT1174 实测）：「成品用料」填的是下料长度/料号/外購/自製，
    #   不能和「来源」混成同一个 material 字段 —— 两者语义不同，合并会把
    #   1581/336+3 这类**切割长度**当成材料编码，net_l 永远是 0。
    "成品用料": "finished_material", "来源": "make_type",
    "remarks": "remark", "remark": "remark", "备注": "remark",
    # ★ 2026-10-29 数夫分类编号 SortCode（ERP 自动取号规则键）。
    #   精确字典匹配，不会被「序号→code」那条误伤。
    "分类编号": "sort_code", "类别编号": "sort_code", "类别代号": "sort_code",
    "物料分类": "sort_code", "分类码": "sort_code", "sortcode": "sort_code",
}


# 同列判定的 x 容差（图纸单位）。实测：并排两表同名列间距 ≥380（框0/框1），
# 单表相邻列间距最小 24.6（框8 的 품번→품명）→ 取 40：认得「同列重复」
# （框8 的 02/01 同在 품번 列，x 相差 0），又不把相邻列误判成同列。
_COL_X_TOL = 40.0


def _dup_col(row, it, y_tol):
    """行内已有「同列且竖向明显分层」的格子 → it 是下一行行首，禁止并入本行。

    同列 = x 相差 ≤ _COL_X_TOL；竖向明显分层 = y 相差 > y_tol。
    y 差 ≤ tol 的是同行叠加实体（实测框0 脚套行两个 '8' 完全同位重复），
    是合并单元格语义，不算分层 —— 这一条 y 子条件不能省。
    """
    for x, y, _t in row:
        if abs(x - it[0]) <= _COL_X_TOL and abs(y - it[1]) > y_tol:
            return True
    return False


class _RowCells(list):
    """一行单元格列表（兼容旧调用方按 list 使用），额外挂 bbox 供表格归属。"""
    __slots__ = ("bbox",)

    def __init__(self, cells, bbox=None):
        super().__init__(cells)
        self.bbox = bbox


# 备注右侧独立料别列：S料 / R料（含空格/全角写法）。它是这一行的属性，不是备注内容，
# 也不能当视图标注丢掉；解析后挂到 material_tag，空值不落标签。
# ★ 2026-12-04：词表收敛到 common/material_tags.py，新增写法只改那一处。
def _material_tag_text(text):
    from common.material_tags import normalize_material_tag
    return normalize_material_tag(text)


def _material_tag_items(items, left_x, right_x):
    """框内/表段内取「表右侧独立料别列」候选，限制在表格右侧一列附近。"""
    try:
        _w = max(1.0, float(right_x) - float(left_x))
    except (TypeError, ValueError):
        _w = 0.0
    _max_dx = max(600.0, _w * 0.8)
    out = []
    for _x, _y, _t in items or []:
        _s = _material_tag_text(_t)
        if not _s:
            continue
        try:
            _xf = float(_x)
            _yf = float(_y)
        except (TypeError, ValueError):
            continue
        if _xf <= float(right_x) or _xf - float(right_x) > _max_dx:
            continue
        out.append((_xf, _yf, _s))
    return out


def _row_tag_tol(data_rows):
    """按实际行距给标签 y 容差；标签基线常比数据行偏 1~8 个单位。"""
    _ys = []
    for _d in data_rows or []:
        _b = getattr(_d, "bbox", None)
        if _b and len(_b) >= 4:
            try:
                _ys.append((float(_b[1]) + float(_b[3])) / 2.0)
            except (TypeError, ValueError):
                pass
    _ys.sort()
    _gaps = [_b - _a for _a, _b in zip(_ys, _ys[1:]) if _b - _a > 1.0]
    if not _gaps:
        return 12.0
    _gaps.sort()
    return max(10.0, min(30.0, _gaps[len(_gaps) // 2] * 0.6))


def _row_material_tag(tag_items, bbox, tol):
    """按行的 y 中心找最近料别；同一行多个候选取最近、同距取更靠右的。"""
    if not tag_items or not bbox or len(bbox) < 4:
        return ""
    try:
        _cy = (float(bbox[1]) + float(bbox[3])) / 2.0
    except (TypeError, ValueError):
        return ""
    _best = None
    for _x, _y, _s in tag_items:
        _d = abs(_y - _cy)
        if _d > tol:
            continue
        if _best is None or _d < _best[0] - 1e-9 or (
                abs(_d - _best[0]) <= 1e-9 and _x > _best[1]):
            _best = (_d, _x, _s)
    return _best[2] if _best else ""


def _cluster_rows(items, y_tol):
    """按 y 坐标聚类成行。items: [(x, y, text)]，返回 [[(x,y,text),...],...]

    ★ 2026-10-21（001 (1).dwg 实测）：两个坑同时存在，**任何单锚点规则都无解**——
      ① 行内基线参差 > tol：框1 某行行首格 y=-10422.10、规格格 y=-10414.20
         （相差 7.9 > tol 6）。只跟行首格比 → 尾格被孤立成单格行簇 → 规格列
         整列丢失（M6 / M6*30L 实测丢失；孤立格又因「无 code/name」被
         extract_frame_text_bom 的有效性过滤丢弃 → spec 列凭空为空）。
      ② 行距 ≈ tol 的密排表：框8 两行相距 6.5（02 行 y≈-6065 / 01 行 y≈-6060），
         只跟运行均值比会把两行链成一行（实测 74 行 → 72 行，每框丢 1 行）。
      真正的判别信号是**同列重复**：框8 的 02/01 同在 품번 列（x 相同、
      y 差 6.5 > tol）= 两行；框1 的 M6 所在列行内没有同列格 = 同行参差。
      故定稿：**运行均值锚点**（吸收行内参差，与 business_logic/
      biz_vlm_parse._cluster_rows 同口径）+ **同列分层守卫**（挡住密排合并）。
    """
    if not items:
        return []
    sorted_items = sorted(items, key=lambda v: (v[1], v[0]))
    rows = [[sorted_items[0]]]
    mean_y = sorted_items[0][1]
    for it in sorted_items[1:]:
        cur = rows[-1]
        if abs(it[1] - mean_y) <= y_tol and not _dup_col(cur, it, y_tol):
            cur.append(it)
            _n = len(cur)
            mean_y = (mean_y * (_n - 1) + it[1]) / _n
        else:
            rows.append([it])
            mean_y = it[1]
    return rows


def _merge_frag_rows(rows, y_gap, is_hdr=None):
    """把同一逻辑行的碎片簇合回一行（y 近 + x 范围不重叠）。

    ★ 2026-11-27（BTT1174 实测）：明细表同一行内各列文字的 y 有 5~15 抖动
      （「1#」y=15869.2，同行的「立管/Ø45x1.0/2」y=15880~15884，差 11 已超
      `_cluster_rows` 的 y_tol=6）→ 一行被拆成「只有序号」+「只有内容」两个簇，
      序号簇 cells<2 被 `_trim_row` 丢弃 → 数据行残缺（实测整段只剩 data=1）。

    合并判据（两条同时成立，故意从严，避免把相邻行并掉）：
      ① 相邻簇 y 差 ≤ y_gap（由行距分位数推出，见调用处）；
      ② **两簇 x 范围不重叠**——同行的左右碎片（序号在最左、内容在中右）
         天然不重叠；而相邻两行的 x 都铺满整表宽，必然重叠。这条是主守卫，
         把「密集表格行距 6.5 < y_gap」的合并风险挡在外面（001 (1).dwg 实测）。
      ③ 任一侧已有表头特征时不合并（表头是锚点，不能被动过）。
    """
    if y_gap <= 0 or not rows:
        return rows
    merged, cur = [], list(rows[0])
    _cy = sum(v[1] for v in cur) / len(cur)
    _xr = (min(v[0] for v in cur), max(v[0] for v in cur))
    for r in rows[1:]:
        _ry = sum(v[1] for v in r) / len(r)
        _rx = (min(v[0] for v in r), max(v[0] for v in r))
        _overlap = not (_rx[1] < _xr[0] or _rx[0] > _xr[1])
        _hdr_guard = bool(is_hdr) and (is_hdr(cur) or is_hdr(r))
        if abs(_ry - _cy) <= y_gap and not _overlap and not _hdr_guard:
            cur.extend(r)
            _cy = _ry
            _xr = (min(_xr[0], _rx[0]), max(_xr[1], _rx[1]))
        else:
            merged.append(cur)
            cur = list(r)
            _cy = _ry
            _xr = _rx
    merged.append(cur)
    return merged


def _row_pitch_quantile(rows, q=0.75):
    """相邻行簇 y 间距的 q 分位（用高分位，避开同行碎片造成的小间距）。"""
    if len(rows) < 2:
        return 0.0
    ys = [sum(v[1] for v in r) / len(r) for r in rows]
    gaps = sorted(abs(ys[i + 1] - ys[i]) for i in range(len(ys) - 1))
    if not gaps:
        return 0.0
    idx = min(len(gaps) - 1, int(len(gaps) * q))
    return gaps[idx]


def _map_col_to_field(label):
    """列标签 → 标准字段名。认不出返回 None。"""
    key = str(label or "").strip().lower().rstrip(".")
    return _BOM_COL_ALIAS.get(key)


# 备注词表：只有这些词才算 remark。旧逻辑「含中文且 ≤8 字 → remark」会把
# 「TT床」「床板橫管」这种真名称判成备注，又把编号兜底成 name，正好对调（2026-11-27）。
_REMARK_WORDS = ("外购", "外購", "借用", "自制", "见", "見", "同", "备注", "客户",
                 "條", "条", "套", "配", "选", "選")


def _detect_field(text, relaxed=False):
    """单值内容检测 → 字段名。返回 code/name/spec/qty/material/remark/None。

    ★ 2026-11-27 修正顺序：**先判 code**。旧版明确「不返回 code」，结果所有
      编号类 token（BTT1174-04 / S070.301）走完全部规则都不匹配，最后落到
      `return "name"` —— 名称列被编号塞满的直接原因。
    """
    t = str(text or "").strip()
    if not t:
        return None
    # code: 编号优先。调用方 _split_rows_by_code 已有 `role != "code"` 过滤，安全。
    if _is_bom_code(t, relaxed=relaxed):
        return "code"
    # qty: 纯数字
    if re.match(r"^\d+(\.\d+)?$", t):
        return "qty"
    # material: 材质牌号（补 10#/20#/35# 这类碳钢牌号）
    if re.match(r"^(Q\d{3}|PE|PP|PVC|ABS|3\d{2}L?|45#|\d{1,2}#|A3|T\d|SPCC|SECC|SGCC|竹胶木)",
                t, re.I):
        return "material"
    # remark: 含中文、短、且命中备注词表（不再「短中文一律 remark」）
    if (re.search(r"[\u4e00-\u9fff]", t) and len(t) <= 8
            and any(k in t for k in _REMARK_WORDS)):
        return "remark"
    # spec: 含尺寸符号
    if re.search(r"[\u00d7*xX]\s*\d", t) or re.match(r"^[\u25a1\u03c6]?\d", t):
        return "spec"
    # name: 剩余（此时编号已被上面接走）
    return "name"


# BOM 代码模式（按优先级排列，strict 模式用前 3 个，relaxed 模式全用）
_BOM_CODE_PATTERNS_STRICT = [
    re.compile(r"^[A-Za-z]\d{1,2}$"),            # N4, L3, A1, B2, A10 (1字母+1-2数字)
    re.compile(r"^[A-Za-z]{1,4}[-.]\d{1,4}$"),   # JG-1, BR-01, QDT-1901, A-1 (1-4字母+分隔符+1-4数字)
    re.compile(r"^[A-Za-z]{2}\d{1,2}$"),          # AB1, CD2 (2字母+1-2数字)
    re.compile(r"^[A-Za-z]\d{1,2}[-.]\d{1,2}$"), # L1-2, A1-3 (1字母+1-2数字+分隔符+1-2数字)
    # ★ 2026-11-27（BTT1174 实测）：长图号 BTT1174-04 / BTT1174-A1 / S070.301。
    #   旧 4 条要求字母段 ≤4 且数字段 ≤4，BTT1174-xx 全部落空 → 行首认不出 code
    #   → 整行退化到猜值 → 名称列被编号占满。
    re.compile(r"^[A-Za-z]{1,6}\d{2,8}[-_.][A-Za-z0-9]{1,4}$"),
]
_BOM_CODE_PATTERN_RELAXED = re.compile(r"^\d{1,3}$")  # 1, 2, 3, 01, 02


def _is_bom_code(text, relaxed=False):
    """判断是否是 BOM 代码（NO 列值）。

    strict 模式（默认）：字母前缀代码
      - N4, L3, A1, B2, A10     （1字母+1-2数字）
      - JG-1, QDT-1901, BR-01   （1-4字母+可选分隔符+1-4数字）
      - L1-2, A1-3              （1字母+1-2数字+分隔符+1-2数字）

    relaxed 模式：额外接受纯数字代码
      - 1, 2, 3, 01, 02         （1-3位纯数字，排除日期）
    """
    t = str(text or "").strip()
    if not t:
        return False
    # 排除日期格式
    if re.match(r"^\d{4}[./]", t):
        return False
    for pat in _BOM_CODE_PATTERNS_STRICT:
        if pat.match(t):
            return True
    if relaxed and _BOM_CODE_PATTERN_RELAXED.match(t):
        return True
    return False


def _profile_dims(spec):
    """规格串里的板面两维（降序）：`1500×550×18` → [1500, 550]。"""
    nums = []
    for x in re.findall(r"\d+(?:\.\d+)?", str(spec or "")):
        try:
            nums.append(float(x))
        except ValueError:
            continue
    if len(nums) < 2:
        return None
    return sorted(nums, reverse=True)[:2]


def attach_contour_profiles(rows, prepared, log=None):
    """文本明细表行 → 挂上图纸闭合轮廓（仅异形/带弧轮廓）。

    ★ 2026-11-25（用户实报「轮廓加载有问题」）：文字明细表只带规格串，异形板
      （圆弧切角顶板、L 形/U 形板）的真实轮廓一直留在 prepared["contours"] 里，
      没写进 BOM 行 → 3D 只能按规则给顶/底板倒 R60，其它异形件一律长方体。
      这里按「板面两维 ≈ 轮廓 bbox」做确定性匹配（容差 2mm），只挂可信且
      非矩形的轮廓；匹配不上就保持 None，绝不用 bbox 冒充轮廓。
    """
    log = log if log is not None else []
    contours = [c for c in (prepared.get("contours") or [])
                if isinstance(c, dict) and isinstance(c.get("profile"), dict)]
    if not rows or not contours:
        return rows
    try:
        from common.part_profile import is_irregular
    except Exception:                                        # noqa: BLE001
        return rows
    used = set()
    for row in rows:
        if not isinstance(row, dict) or isinstance(row.get("profile"), dict):
            continue
        pd = _profile_dims(row.get("spec"))
        if not pd:
            continue
        for ci, c in enumerate(contours):
            if ci in used:
                continue
            prof = c["profile"]
            try:
                pw, ph = float(prof.get("w") or 0), float(prof.get("h") or 0)
            except (TypeError, ValueError):
                continue
            if not pw or not ph:
                continue
            lo, hi = sorted((pw, ph))
            if abs(lo - pd[1]) > 2.0 or abs(hi - pd[0]) > 2.0:
                continue
            if not is_irregular(prof):
                continue
            used.add(ci)
            row["profile"] = prof
            row["shape_kind"] = str(prof.get("shape_kind") or "")
            try:
                row["outline_area_m2"] = round(float(prof.get("area_mm2") or 0) / 1e6, 6)
            except (TypeError, ValueError):
                pass
            if log is not None:
                log.append("[cad] 明细表「%s」挂上图纸轮廓 %s/%s（%s）"
                           % (row.get("name") or row.get("code") or "?",
                              prof.get("w"), prof.get("h"), row["shape_kind"]))
            break
    return rows


def _attach_table_titles(rows, mtexts):
    """给每张明细表补父件（图号 + 名称）。

    ★ 2026-11-27（BTT1174 实测根因）：这张床架图是「30 张 5 列小表 + 每张表
      下方一个标题栏」的排版，`extract_text_bom` 旧版只按 x 分段读出行，
      没把表与下方图号（BTT1174-01…A5）关联 → 117/130 行全是平铺部件，
      下游只能按图号前缀瞎猜父子，树必然串层。

      做法：取每张表的 bbox，向下找最近的一张图纸编号（BTT1174-xx / A1…），
      再在编号附近取标题名。找不到就留空（不硬编父件，避免造出假装配）。
    """
    if not rows:
        return rows
    _code_re = re.compile(r"^[A-Za-z]{2,}\d{2,}(?:-[A-Za-z0-9]{1,6})?$")
    _labels = {w for w in _TITLEBLOCK_WORDS}
    _labels.update(("備注", "備註", "备注", "序號", "序号", "名稱", "名称",
                   "材料規格", "成品用料", "數量", "数量", "簽字", "日期",
                   "更改文件號", "處數", "處數", "圖樣標記", "重量", "比例"))
    _view_words = ("平面圖", "平面图", "立面圖", "立面图", "剖面圖", "剖面图",
                   "立體圖", "立体图", "詳圖", "详图", "側視圖", "侧视图",
                   "正視圖", "正视图")
    _cands = []
    for x, y, txt in mtexts:
        s = str(txt or "").strip()
        if _code_re.match(s):
            _cands.append((float(x), float(y), s))
    if not _cands:
        return rows

    _groups = {}
    for r in rows:
        _t = str(r.get("_table") or "").strip()
        if not _t:
            continue
        _groups.setdefault(_t, []).append(r)

    for _t, _rs in _groups.items():
        _x0 = min(float(r.get("_tx0") or 0) for r in _rs)
        _x1 = max(float(r.get("_tx1") or 0) for r in _rs)
        _y0 = min(float(r.get("_ty0") or 0) for r in _rs)
        _cx = (_x0 + _x1) / 2.0
        _best = None
        for _tx, _ty, _code in _cands:
            _dy = _y0 - _ty
            if _dy < 20 or _dy > 4000:
                continue
            if abs(_tx - _cx) > 1800:
                continue
            _score = abs(_tx - _cx) + min(_dy, 900) * 0.25
            if _best is None or _score < _best[0]:
                _best = (_score, _tx, _ty, _code)
        if not _best:
            continue
        _score, _tx, _ty, _code = _best
        _nm = ""
        _nm_score = None
        for _nx, _ny, _nt in mtexts:
            _ns = re.sub(r"[\s\r\n\t]+", "", str(_nt or "").strip())
            if not _ns or _ns == _code:
                continue
            if abs(float(_nx) - _tx) > 1000:
                continue
            if not (_ty - 80 <= float(_ny) <= _ty + 80):
                continue
            if _ns in _labels:
                continue
            # 视图名（床板橫管平面圖）保留主名，去掉尾部「平面圖/立體圖」
            for _vw in _view_words:
                if _ns.endswith(_vw) and len(_ns) > len(_vw):
                    _ns = _ns[:-len(_vw)]
            if not _ns or _ns in _view_words:
                continue
            if not re.search(r"[\u4e00-\u9fff]", _ns):
                continue
            if len(_ns) > 20:
                continue
            # 取「离图号最近」的名称，而不是最长：标题栏里的人名（餘馮濤）
            # 往往也在图号附近，但它不是部件名。
            _score = abs(float(_nx) - _tx) + 4.0 * abs(float(_ny) - _ty)
            if _nm_score is None or _score < _nm_score or (
                    _score == _nm_score and len(_ns) > len(_nm)):
                _nm = _ns
                _nm_score = _score
        for r in _rs:
            r["_parent_code"] = _code
            r["_parent_name"] = _nm or _code
            r["_parent_src"] = "table_title"
    return rows


_OVERALL_DIM_RE = re.compile(
    r"(?:組立尺寸|组立尺寸|组装尺寸|外型尺寸|外形尺寸|成品尺寸)\s*[:：]?\s*"
    r"(\d+(?:\.\d+)?)\s*[xX×*]\s*(\d+(?:\.\d+)?)\s*[xX×*]\s*(\d+(?:\.\d+)?)"
    r"\s*(?:mm|MM|毫米)?"
)


def overall_dims_from_texts(texts):
    """图面文字里的产品整体尺寸 → {width, depth, height, raw} 或 None。

    只认带明确标签的声明，不拿零散标注/部件规格凑产品外廓。
    中文家具图的「組立/外型/成品尺寸」按 宽×深×高 原序；BTT1174 的
    `組立尺寸:2118x985x1586mm` 与三维包络 2118×985×1586 完全一致。
    """
    for t in (texts or []):
        s = str((t or {}).get("text") or "").strip() if isinstance(t, dict) else str(t or "").strip()
        if not s:
            continue
        s = decode_mif_escapes(s)
        m = _OVERALL_DIM_RE.search(s)
        if not m:
            continue
        try:
            a, b, c = (float(m.group(i)) for i in (1, 2, 3))
        except (TypeError, ValueError):
            continue
        if min(a, b, c) <= 0:
            continue
        return {"width": a, "depth": b, "height": c,
                "raw": "%gx%gx%g" % (a, b, c)}
    return None


def _find_root_title(mtexts):
    """找总装图号（无后缀的 BTT1174 / CJ-002 根）与名称。

    明细表标题都是 BTT1174-01…A5；总装图号在图框标题栏里写作 BTT1174（无后缀）。
    取最短的无后缀大写图号，再取它附近最近的中文名（TT床）。
    """
    _exact = []
    for x, y, txt in mtexts:
        s = str(txt or "").strip()
        if re.fullmatch(r"[A-Za-z]{2,}\d{2,}", s):
            _exact.append((len(s), float(x), float(y), s))
    if not _exact:
        return "", ""
    _exact.sort()
    _len, _x, _y, _code = _exact[0]
    _name, _score = "", None
    for _nx, _ny, _nt in mtexts:
        _ns = re.sub(r"[\s\r\n\t]+", "", str(_nt or "").strip())
        if not _ns or _ns == _code or not re.search(r"[\u4e00-\u9fff]", _ns):
            continue
        if abs(float(_nx) - _x) > 1500 or not (_y - 100 <= float(_ny) <= _y + 100):
            continue
        _s = abs(float(_nx) - _x) + 4.0 * abs(float(_ny) - _y)
        if _score is None or _s < _score:
            _name, _score = _ns, _s
    return _code, _name


def extract_text_bom(prepared):
    """②b-2 文本 BOM 提取：从模型空间 TEXT 实体还原 BOM 表格。

    返回 (rows, tb_meta)。rows 为 BOM 行 dict 列表，字段与 ATTRIB 路径一致：
    code/name/spec/qty/material/remark + _seq/_src。

    策略（2026-10-19 重写 v4）：
    - 不锚定 INSERT 位置（KAI Bed 实测：BOM 数据 TEXT 与 bom_spec_01
      INSERT 位置完全不重合，数据独立放置在模型空间）
    - 全图 TEXT 按 y 聚类成行 → 按 x 间隙（>150mm）拆成列
    - 按 code 列分割：遇到新的 BOM 代码就开始一条新 BOM 行
      （解决并排 BOM 表问题：一行可能含多个表的数据）
    - 逐列内容检测字段角色（code/name/spec/qty/material/remark）
    - BOM 行过滤：至少有 code + 一个其他字段
    """
    texts = prepared.get("texts") or []
    if not texts:
        return [], {}

    # 收集模型空间 TEXT（pos 非空）
    mtexts = []
    for t in texts:
        pos = t.get("pos")
        if not pos or len(pos) != 2:
            continue
        txt = decode_mif_escapes(str(t.get("text") or "").strip())
        if txt:
            mtexts.append((float(pos[0]), float(pos[1]), txt))
    if not mtexts:
        return [], {}

    # ① 先按表头定列读表（确定性路径，优先）
    #    ★ 2026-11-23（圆弧切角柜_三视图_1比1 实测）：图纸明细栏有完整表头
    #    「编码 | 部件名称 | 规格(mm) | 数量 | 单位 | 材质 | 备注」，但整张图
    #    没有图框（frames=0），extract_frame_text_bom 永远不会运行；旧
    #    extract_text_bom 只按 x 间隙 >150 拆列，而该表 编码→名称 仅 115、
    #    名称→规格 仅 145，三列被并成一列且只取首格 → 名称/规格/材质/单位
    #    全丢，只剩 code+qty。表头文字和列 x 就在图里，属于确定性信息，
    #    必须在全图文本上先按表头归列，不能退化成按间距猜。
    #    图面批注编号（非图号），不能拿它的前缀去重建组件层。
    #    标题栏里即使另有「图号」字段，也不影响明细表「编码」列的语义。
    _code_labels = {_norm_header(t[2]) for t in mtexts}
    _code_is_annotation = "编码" in _code_labels
    header_rows = _extract_text_bom_by_header(
        mtexts, code_is_annotation=_code_is_annotation)

    # ② 按 y 聚类成行（容差 5mm）
    y_tol = 5.0
    row_clusters = _cluster_rows(mtexts, y_tol)

    # ③ 自适应降级：先 strict 模式，行数太少则 relaxed 重试
    rows = _split_rows_by_code(row_clusters, relaxed=False)
    # 裸数字可能是标尺/工艺条款序号。必须先有明细表表头证据才允许放宽编码。
    header_roles = {_map_col_to_field(t[2]) for t in mtexts}
    has_table_header = ("name" in header_roles and "qty" in header_roles
                        and bool(header_roles & {"code", "spec", "material"}))
    has_header_block = any(_BOM_HEADER_BLOCK_RE.search(str(b.get("block_name") or ""))
                           for b in prepared.get("blocks") or [])
    if len(rows) < 3 and (has_table_header or has_header_block):
        rows_relaxed = _split_rows_by_code(row_clusters, relaxed=True)
        if len(rows_relaxed) > len(rows):
            rows = rows_relaxed

    # ④ 表头路径命中时以表头行为准；按 code 合并旧路径的剩余行
    #    （标题栏里的 CJ-002 等根节点仍由旧路径保留，表格内 MB-01..07 以
    #     表头列读出的 name/spec/unit/material 为准，绝不再让残缺行覆盖）。
    if header_rows:
        # ★ 2026-11-27（BTT1174 实测根因）：只返回**表头锚定出来的表格行**。
        #   旧版把 `_split_rows_by_code` 的剩余行也并进来（BTT1174-03 / S070.301 / A4
        #   这类视图标题、标题栏字段），再靠一堆黑名单挡；挡不干净就把真表行淹没。
        #   表头路径已经能给出 130 行完整 5 列表格，剩余行一律只作 root 候选留档，
        #   绝不进 BOM。没有表头时才退回旧路径（见函数末尾）。
        _hdr_ok = [r for r in header_rows if not _is_titleblock_row(r)
                   and str(r.get("_table") or "").strip()]
        _attach_table_titles(_hdr_ok, mtexts)
        # 去掉「只有 code/seq、没有名称/规格」的空壳行；只剩 qty/remark 的
        # 包装说明行（分三箱包…）也不是物料。
        _hdr_ok = [r for r in _hdr_ok
                   if str(r.get("name") or "").strip()
                   or str(r.get("spec") or "").strip()]
        for i, r in enumerate(_hdr_ok, 1):
            r["_seq"] = str(i)
        attach_contour_profiles(_hdr_ok, prepared)
        _tables = sorted({str(r.get("_table") or "") for r in _hdr_ok})
        _root_code, _root_name = _find_root_title(mtexts)
        return _hdr_ok, {
            "source": "text_bom_header",
            "table_count": len(_tables),
            "tables": _tables,
            "root_code": _root_code,
            "root_name": _root_name,
            "root_candidates": [r.get("code") for r in rows
                                if not _is_titleblock_row(r)][:8],
        }

    attach_contour_profiles(rows, prepared)
    return rows, {}


def _split_text_by_x(mtexts, gap=600.0):
    """按 x 大间隙把全图文字切成「表带」，每带单独找表头。

    ★ 2026-11-27（BTT1174 实测）：这张床架图有 10+ 张 5 列小表并排/错位分布
      （x 从 6289 到 42473）。全图只找「一个表头 + 全图数据行」必然张冠李戴：
      识别到的表头在 x≈30008，真正的数据行在 x≈33518，归列时距最近列 2938 >
      阈值被整批丢弃 → 一行都出不来。表格之间最小间隔 2278、表内最大列间距
      220，取 600 能分开且不会切碎单表。
    """
    if not mtexts:
        return []
    items = sorted(mtexts, key=lambda v: v[0])
    segs, cur, prev = [], [items[0]], items[0][0]
    for it in items[1:]:
        if it[0] - prev > gap:
            segs.append(cur)
            cur = [it]
        else:
            cur.append(it)
        prev = it[0]
    segs.append(cur)
    return segs


def _extract_text_bom_by_header(mtexts, code_is_annotation=False):
    """全图文本按真实表头定列 → BOM 行（无图框也生效的确定性路径）。

    只在能认出「行首(code 或 seq) + qty/name、不同 role≥3」的完整表头时启用；
    数据行按最近表头列归位，title/视图标注因行首位无效被自然丢弃。
    「编码」列是图面批注编号时，行上带 code_is_annotation，禁止下游按
    前缀重建组件层（MB-01..07 是同一张平铺明细表，不存在 MB 子装配）。

    ★ 2026-11-27：改为**按 x 分段逐表处理**，不再全图共用一个表头。
    """
    if not mtexts:
        return []

    def _mask_boxes(items, boxes, margin=30.0):
        """读完一张表后把它的区域从待扫文字里去掉，继续找同 x 带的堆叠表。"""
        clean = []
        for b in boxes or []:
            if isinstance(b, (list, tuple)) and len(b) >= 4:
                try:
                    clean.append((float(b[0]) - margin, float(b[1]) - margin,
                                  float(b[2]) + margin, float(b[3]) + margin))
                except (TypeError, ValueError):
                    continue
        if not clean:
            return list(items)
        out = []
        for it in items:
            x, y = float(it[0]), float(it[1])
            if any(b[0] <= x <= b[2] and b[1] <= y <= b[3] for b in clean):
                continue
            out.append(it)
        return out

    def _near_header(items, header_bbox):
        if not header_bbox:
            return []
        x0, y0, x1, y1 = header_bbox
        out = []
        for x, y, tx in items:
            if not (x0 - 20 <= x <= x1 + 20 and y0 - 20 <= y <= y1 + 20):
                continue
            if _header_role(tx):
                out.append(str(tx).strip())
        return out

    def _title_near(items, header_bbox):
        if not header_bbox:
            return []
        x0, y0, x1, y1 = header_bbox
        cand = []
        for x, y, tx in items:
            s = str(tx or "").strip()
            if not s or len(s) > 80 or _header_role(s):
                continue
            if not (x0 - 400 <= x <= x1 + 400):
                continue
            if not (y1 + 20 <= y <= y1 + 650):
                continue
            cand.append((abs(y - y1), s))
        cand.sort(key=lambda v: v[0])
        return [s for _d, s in cand[:3]]

    def _one_segment(seg, seg_no=0):
        remaining = list(seg)
        out = []
        # 同一 x 带上下堆叠多张表：每次读一张，mask 后继续；上限 12 与 OpenTakeoff 一致，
        # 防止异常图纸把整页文字反复识别成同一张表。
        for table_idx in range(12):
            header_roles, data_rows, header_bbox = _frame_rows_by_header(
                remaining, return_detail=True)
            if not header_roles or not data_rows:
                break
            groups = _split_header_groups(header_roles)
            _hx = sorted(float(h[0]) for h in header_roles
                         if h and h[0] is not None)
            _tag_items = (_material_tag_items(
                remaining, _hx[0], _hx[-1]) if len(_hx) >= 2 else [])
            _tag_tol = _row_tag_tol(data_rows)
            htexts = _near_header(remaining, header_bbox)
            ttexts = _title_near(remaining, header_bbox)
            try:
                from backend.cad_table_kind import classify_table_kind, is_bom_table
                kind = classify_table_kind(
                    header_roles=header_roles, header_texts=htexts,
                    title_texts=ttexts, row_count=len(data_rows))
            except Exception:                            # noqa: BLE001
                kind = {"kind": "unknown", "kind_cn": "未判定表", "reason": ""}
                is_bom_table = lambda _k: True
            table_kind = str(kind.get("kind") or "unknown")
            # 明确不是 BOM 的表（五金/图例/标题栏/说明）直接跳过；unknown 保留旧行为。
            if not is_bom_table(table_kind):
                boxes = [header_bbox]
                boxes.extend([getattr(c, "bbox", None) for c in data_rows])
                remaining = _mask_boxes(remaining, boxes)
                continue
            for cells in data_rows:
                _bbox = getattr(cells, "bbox", None)
                _row_tag = _row_material_tag(_tag_items, _bbox, _tag_tol)
                _gx = []
                for _g in groups:
                    _gx.append([float(h[0]) for h in _g if h and h[0] is not None])
                _gb = {}
                for _c in cells:
                    _x = float(_c[0])
                    _gi = min(range(len(groups)),
                              key=lambda j: min((abs(_x - hx) for hx in _gx[j]),
                                                default=1e18))
                    _y0b = float(_bbox[1]) if _bbox else 0.0
                    _y1b = float(_bbox[3]) if _bbox else 0.0
                    _b = _gb.setdefault(_gi, [_x, _y0b, _x, _y1b])
                    _b[0] = min(_b[0], _x); _b[1] = min(_b[1], _y0b)
                    _b[2] = max(_b[2], _x); _b[3] = max(_b[3], _y1b)
                for gi, bucket in enumerate(_assign_to_cols_groups(cells, groups)):
                    # ★ 2026-11-27（BTT1174 实测）：行首可能是「序號」列（纯数字 1..n），
                    #   整张表没有任何图号列。旧代码只认 bucket["code"] 且 strict 校验，
                    #   于是「序號/名稱/材料規格/數量」齐全的表也被全否掉。这里 seq 兜底成
                    #   行号，并放宽到 relaxed（允许 1~3 位纯数字）；用 code_from_seq 标记，
                    #   下游不得把它当图号去建组件前缀。
                    if not bucket:
                        continue
                    _has_seq = "seq" in bucket
                    code = str(bucket.get("code") or bucket.get("seq") or "").strip()
                    # 并排表/合并单元格可能带来多值，code 只取首值
                    if " / " in code:
                        code = code.split(" / ", 1)[0].strip()
                    # ★ 2026-11-27（BTT1174 实测）：序號列常写成「1#/2#/3#」，# 是序号标记
                    #   不是编号的一部分，剥掉后才过 _is_bom_code 的纯数字判定。
                    if _has_seq and "code" not in bucket:
                        code = re.sub(r"\s*[#＃]$", "", code).strip()
                    if not _is_bom_code(code, relaxed=_has_seq):
                        continue
                    row = {"code": code, "_src": "text_bom",
                           "_table_kind": table_kind,
                           "_table_kind_cn": str(kind.get("kind_cn") or ""),
                           "_table_title": " / ".join(ttexts[:2])}
                    if _row_tag:
                        row["material_tag"] = _row_tag
                    # ★ 2026-11-27（BTT1174 实测根因）：文本明细表表头把「图号/代号/件号」
                    #   统一映射成 code，code 又同时当行键 part_no；旧代码只落 code，
                    #   图号列因此全空，被误判成「解析缺图号」。明细表里的 code 本身就是
                    #   图上印的图号，必须同时绑到 drawing_no，不能再让用户手填。
                    #   但序號兜底（code_from_seq）和「编码」批注列不是图号，不能回填。
                    if "code" in bucket and not code_is_annotation and not code.isdigit():
                        row["drawing_no"] = code
                    # ★ 2026-11-27：保留表格 bbox，供「表 → 图纸标题」归属用。
                    #   旧路径只留 _table 段号，30 张表全是平铺部件，没有父装配。
                    _row_bbox = _gb.get(gi) or _bbox
                    if _row_bbox:
                        row["_tx0"], row["_ty0"], row["_tx1"], row["_ty1"] = (
                            round(_row_bbox[0], 3), round(_row_bbox[1], 3),
                            round(_row_bbox[2], 3), round(_row_bbox[3], 3))
                        row["field_evidence"] = {
                            "code": [{"bbox": [round(float(v), 3) for v in _row_bbox],
                                      "text": code, "source": "text_bom",
                                      "table": "%d-%d-%d" % (seg_no, table_idx, gi)}]
                        }
                    row["_table"] = "%d-%d-%d" % (seg_no, table_idx, gi)
                    if _has_seq and "code" not in bucket:
                        row["code_from_seq"] = True
                    if code_is_annotation:
                        row["code_is_annotation"] = True
                    for k, v in bucket.items():
                        if k in ("code", "seq"):
                            continue
                        v = str(v or "").strip()
                        if v:
                            row[k] = v
                            _fb = _gb.get(gi)
                            if _fb:
                                row.setdefault("field_evidence", {})[k] = [{
                                    "bbox": [round(float(x), 3) for x in _fb],
                                    "text": v, "source": "text_bom",
                                    "table": row["_table"],
                                }]
                    # ★ 2026-11-28（BTT1174 根因）：表头拆成「成品用料 / 来源」两列后，
                    #   成品用料 = 下料长度（1581/336+3/2022…）或 自製/外購；
                    #   来源 = 自制/外购。旧版把纯数字当下料料号 → net_l 永远 0。
                    _mkt = str(row.get("make_type") or "").strip()
                    if _mkt in _MAKE_TYPE_WORDS:
                        row["make_type"] = _MAKE_TYPE_WORDS[_mkt]
                    _classify_finished_material(row, row.get("finished_material"))
                    row.pop("finished_material", None)
                    # 兼容旧表头：如果「成品用料」仍被映射到 material（第三方模板），
                    # 只把纯数字/数字相加认成下料长度，不吞真正材料名。
                    _mv = str(row.get("material") or "").strip()
                    if _mv and _CUT_EXPR_RE.match(_mv) and "spec" in row:
                        _classify_finished_material(row, _mv)
                        row["material"] = ""
                    _vals = [k for k in row if k not in (
                        "code", "_src", "_table", "_table_kind", "_table_kind_cn",
                        "_table_title", "_tx0", "_ty0", "_tx1", "_ty1",
                        "field_evidence")]
                    if not _vals:
                        continue
                    out.append(row)
            # mask 已读表区域；没有这一步，同一 x 带上下堆叠的第二张表永远读不到。
            boxes = [header_bbox]
            boxes.extend([getattr(c, "bbox", None) for c in data_rows])
            remaining = _mask_boxes(remaining, boxes)
            if not remaining:
                break
        return out

    rows = []
    for _si, seg in enumerate(_split_text_by_x(mtexts)):
        rows.extend(_one_segment(seg, _si))
    return rows


def _split_rows_by_code(row_clusters, relaxed=False):
    """按 code 列分割行 → BOM 行列表。

    relaxed=True 时额外接受纯数字代码（1/2/3）。
    """
    rows = []
    seq = 0
    for row in row_clusters:
        row.sort(key=lambda v: v[0])
        # 按 x 间隙（>150mm）拆成列
        cols = []
        cur = [row[0]]
        for item in row[1:]:
            if item[0] - cur[-1][0] > 150.0:
                cols.append(cur)
                cur = [item]
            else:
                cur.append(item)
        cols.append(cur)
        cells = [(c[0][0], c[0][2]) for c in cols]  # (x, text)

        # 按 code 列分割成多条 BOM 行
        bom_rows_in_line = []
        current = None
        for x, txt in cells:
            if _is_bom_code(txt, relaxed=relaxed):
                # 新 BOM 行开始
                if current:
                    bom_rows_in_line.append(current)
                current = {"code": txt, "_x": x}
            elif current is not None:
                # 添加到当前 BOM 行
                role = _detect_field(txt)
                if role and role != "code" and role not in current:
                    current[role] = txt
        if current:
            bom_rows_in_line.append(current)

        # 过滤有效 BOM 行（至少有 code + 一个其他字段）
        for br in bom_rows_in_line:
            other_fields = [k for k in br if k not in ("code", "_x")]
            if not other_fields:
                continue
            # ★ 洞口编号过滤（2026-10-26 实测无锡26040271混油门单）：strict 行数
            #   <3 → relaxed 重试把立面图下的洞口序号 1/2/3/4 当 BOM 代码，同行
            #   y 聚类又把开向标注（内左/内右）并进来 → 「code=2 + remark=内右」
            #   过闸 → 产品树多出一个名为「2」的外购部件（用户截图圈红的异常行）。
            #   真明细行必有 name/spec/qty/material 至少其一；纯数字 code + 只有
            #   remark = 序号 + 注释，不是明细行。
            if (re.match(r"^\d{1,3}$", str(br.get("code") or ""))
                    and set(other_fields) == {"remark"}):
                continue
            # ★ 2026-11-19（餐边柜实测：标题栏右侧「REV.2 … REV.6 / 日期」修订表被当成
            #   明细行，产出 5 条垃圾部件：code=REV.6、qty=20251224）。修订表/版次表
            #   不是 BOM 行，必须整行剔除。
            if re.match(r"^(REV|REVISION|版次|版本|REV\s*#)\s*[-.:]?\s*\d*$",
                        str(br.get("code") or ""), re.I):
                continue
            seq += 1
            row_dict = {"_seq": str(seq), "_src": "text_bom"}
            for k, v in br.items():
                if k != "_x":
                    row_dict[k] = v
            rows.append(row_dict)

    return rows


def _infer_col_roles(rows, n_cols):
    """推断每列的角色（code/name/spec/qty/material/remark）。

    策略：
    - qty 列：所有非空值都是纯数字 → qty
    - material 列：值匹配材质牌号模式（Q195/Q235/PE/316L等）→ material
    - remark 列：值含中文关键词（有图纸/外购/借用/R2等）→ remark
    - code 列：值短（≤10字符）且含字母数字混合 → code
    - name 列：剩余列中最可能有名称的 → name
    - spec 列：值含尺寸符号（×/*/x）→ spec
    """
    roles = {}
    col_texts = {ci: [str(r[ci] or "").strip() for r in rows if ci < len(r) and str(r[ci] or "").strip()]
                 for ci in range(n_cols)}

    for ci, texts in col_texts.items():
        if not texts:
            continue
        # qty: 全部纯数字
        if all(re.match(r"^\d+(\.\d+)?$", t) for t in texts):
            roles[ci] = "qty"
            continue
        # material: 材质牌号模式
        if all(re.match(r"^(Q\d{3}|PE|PP|PVC|ABS|3\d{2}L?|45#|\d{1,2}#|A3|T\d|SPCC|SECC|SGCC)",
                       t, re.I) for t in texts):
            roles[ci] = "material"
            continue
        # remark: 含中文（备注通常是中文关键词）
        if any(re.search(r"[\u4e00-\u9fff]", t) for t in texts):
            # 排除 name 列（name 也可能是中文）
            # remark 列的值通常很短（≤6字）且是关键词
            if all(len(t) <= 8 for t in texts):
                roles[ci] = "remark"
                continue
        # spec: 含尺寸符号
        if any(re.search(r"[×*xX]\s*\d", t) for t in texts):
            roles[ci] = "spec"
            continue
        # code: 短字符串
        if all(len(t) <= 12 for t in texts):
            roles[ci] = "code"
            continue

    # 补 name：找还没分配角色的列中，文本最长的
    assigned = set(roles.values())
    if "name" not in assigned:
        best_ci, best_len = None, 0
        for ci, texts in col_texts.items():
            if ci in roles:
                continue
            avg_len = sum(len(t) for t in texts) / max(len(texts), 1)
            if avg_len > best_len:
                best_len = avg_len
                best_ci = ci
        if best_ci is not None:
            roles[best_ci] = "name"

    # 补 remark：如果没认出 remark 列，找含中文的未分配列
    if "remark" not in [roles.get(ci) for ci in range(n_cols)]:
        for ci, texts in col_texts.items():
            if ci in roles:
                continue
            if any(re.search(r"[\u4e00-\u9fff]", t) for t in texts):
                roles[ci] = "remark"
                break

    return roles


# ==========================================================================
# ②b-3 按图框逐框的文本明细表提取（2026-10-20 新增）
# ==========================================================================
# 为什么必须有它（实测「26款大配饰屋(1)」）：
#   该 DWG 是**方案总图**：25 个图框各画一款（26 款大配饰屋），框内是
#   视图标注（主视图/俯视图/侧视图）+ 构件名（顶椽子/侧梁/地柜/立柱连杆）
#   + 技术要求（30*30*1.0方管 / 1.0冷板折弯 / 5mm银镜860*115），
#   **没有 AutoCAD 属性块承载的明细表** → 属性块直读拿到 3 行残缺数据。
#
#   旧 extract_text_bom 对这类图纸失效，三个原因（全部实测）：
#     ① 全图平铺按 y 聚类 → 25 个框的文字混行，行被跨框污染；
#     ② 按 x 间隙 >150mm 切列 → 配件表列间距只有 30~70mm，多列被并成一列；
#     ③ 只认「字母+数字」代码列 → 配件表里是「图号 A27/0」这种写法，认不出。
#
# 新口径：**先按图框切分 → 框内再找表头 → 表头定列 → 数据行按列读**。
#   表头识别（图框内出现的列标题词）→ 由此确定列数与列角色，
#   比「猜 x 间隙」稳得多，也天然适配小尺寸配件表。
# ==========================================================================

# 图框内可能出现的表头词 → 标准字段名
_TB_HEADER_ALIAS = {
    "图号": "code", "序号": "seq", "no": "code", "no.": "code", "编号": "code",
    "件号": "code", "代号": "code", "物料编码": "code", "编码": "code",
    "名称": "name", "品名": "name", "部件名称": "name", "物料名称": "name",
    "部件名称": "name", "产品名称": "name",
    "规格": "spec", "规格型号": "spec", "材料规格": "spec", "型号": "spec", "尺寸": "spec",
    # 表头常带单位后缀；_norm_header 会去掉括号但保留 mm/cm，需显式收口
    "规格mm": "spec", "规格cm": "spec", "尺寸mm": "spec", "尺寸cm": "spec",
    "厚度": "spec", "板件规格": "spec", "成品规格": "spec",
    "材质": "material", "材料": "material", "用料": "material", "原料": "material",
    # ★ 2026-11-27（BTT1174 实测）：这张图的「成 品 用 料」列填的是
    #   **下料长度**（1581/265/336+3）或 外購/自製，不是材料名。
    #   旧映射到 material → 1581 被当料号、material 为空，net_l 永远 0。
    "成品用料": "finished_material", "来源": "make_type", "自制外购": "make_type",
    "数量": "qty", "件数": "qty", "用量": "qty", "单位用量": "qty",
    "单位": "unit", "计量单位": "unit",
    "备注": "remark", "说明": "remark", "工艺": "remark", "工艺要求": "remark",
    "技术要求": "remark", "要求": "remark",
    "配件图号": "code", "配件数量": "qty", "配件名称": "name",
    # ★ 2026-10-21（001 (1).dwg 实测）：韩文表头。这套 ZINUS 外单图纸的明细表
    #   表头全写韩文（품번/품명/규격/수량/재질/비고），旧表只认中英 → _header_role
    #   全返回 None → extract_frame_text_bom 判「此框无表头」→ 14 个框全 0 行，
    #   最终 3 个产品全部 0 件。表头词的判断直接决定「这框有没有明细表」，
    #   漏一种语言等于整份图纸白解析，故与 extract_text_bom 的 _HDR 别名表保持同步。
    "품번": "code", "품명": "name", "규격": "spec", "수량": "qty",
    "재질": "material", "비고": "remark", "품목": "name", "단위": "unit",
}

# 表头列去重的 x 容忍（图纸单位）。同一列的表头文字因字宽/对齐会有几单位抖动，
# 而并排两栏的同名列间距实测 ≥380（001 (1).dwg：左栏 품명 x=23438 / 右栏 x=25618），
# 取 120 既能吃掉抖动又绝不把两栏合并。
_HDR_COL_X_TOL = 120.0

# ★ 2026-10-21（001 (1).dwg 实测）：LibreDWG 导出的 TEXT 把特殊符号写成 %% 转义，
#   明细表规格串里最常见的是管件直径（实测 `%%C3*887L` / `%%C19*1.0t*325L`）。
#   AI 路径靠提示词示例让模型自行理解；**确定性文本路径必须在此解码**，
#   否则 %%C 原样漏进 BOM 的规格列（界面显示、ERP 匹配全废）。
_DWG_CODE_MAP = {"C": "\u2300", "D": "\u00b0", "P": "\u00b1"}


def _decode_dwg_codes(s):
    """DWG 文本控制码 → 真字符。不含 %% 时原样返回（零开销快路）。"""
    t = str(s or "")
    if "%%" not in t:
        return t
    t = re.sub(r"%%([CDP])",
               lambda m: _DWG_CODE_MAP.get(m.group(1), m.group(0)), t)
    return t.replace("%%%", "%")


# 繁→简常用字表（表头/字段名专用，不引第三方依赖）。
# 客户图纸简繁混用：BTT1174 的整行繁体表头「序號/名稱/材料規格/數量」在别名表里
# 一个都命中不了（2026-11-27 实测 header_roles=[] / data_rows=0），补一个漏一个，
# 必须在规范化阶段做繁简归一。
_T2S = {"號": "号", "稱": "称", "質": "质", "數": "数", "備": "备", "規": "规",
        "圖": "图", "項": "项", "單": "单", "編": "编", "碼": "码", "長": "长",
        "寬": "宽", "廠": "厂", "顏": "颜", "術": "术", "標": "标", "準": "准",
        "類": "类", "總": "总", "裝": "装", "檔": "档", "戶": "户", "購": "购",
        "價": "价", "產": "产", "開": "开", "關": "关", "運": "运", "輸": "输",
        "鐵": "铁", "鋼": "钢", "銅": "铜", "鋁": "铝", "註": "注", "紙": "纸",
        "張": "张", "線": "线", "點": "点", "圓": "圆", "徑": "径", "說": "说",
        "聯": "联", "貨": "货", "樣": "样"}


# 规范化表头文字：去空白/换行/常见分隔符 + 繁转简
def _norm_header(s):
    t = re.sub(r"[\s\r\n\t]+", "", str(s or ""))
    t = "".join(_T2S.get(ch, ch) for ch in t)
    # 分隔符归一：规格/型号、规格|型号 → 规格型号
    t = re.sub(r"[/|｜·]+", "", t)
    t = t.replace("：", "").replace(":", "").replace("。", "").replace(".", "")
    t = t.replace("（", "").replace("）", "").replace("(", "").replace(")", "")
    return t.strip().lower()


def _header_role(text):
    """表头文字 → 字段名；认不出返回 None。"""
    t = _norm_header(text)
    if not t:
        return None
    if t in _TB_HEADER_ALIAS:
        return _TB_HEADER_ALIAS[t]
    # 「XX图号」「XX数量」这类带前缀的（配件图号 / 配件数量）→ 去掉前缀再认
    for _pre in ("配件", "部件", "\u96f6\u4ef6", "产品", "物料", "项目"):
        if t.startswith(_pre) and t[len(_pre):] in _TB_HEADER_ALIAS:
            return _TB_HEADER_ALIAS[t[len(_pre):]]
    return None


def _in_rect(x, y, rect, tol=2.0):
    return (rect["x0"] - tol <= x <= rect["x1"] + tol) and (rect["y0"] - tol <= y <= rect["y1"] + tol)


def _texts_in_frame(texts, rect, tol=2.0):
    """落在图框矩形内的文字 → [(x, y, text)]。"""
    out = []
    for t in texts or []:
        pos = t.get("pos")
        if not pos or len(pos) != 2:
            continue
        s = str(t.get("text") or "").strip()
        if not s:
            continue
        x, y = float(pos[0]), float(pos[1])
        if _in_rect(x, y, rect, tol):
            out.append((x, y, s))
    return out


def _frame_rows_by_header(items, y_tol=6.0, return_detail=False):
    """框内按「表头定位」切数据行。

    返回 (header_roles, data_rows)：
      header_roles = [(x, role)] 表头列（x 为该列的代表横坐标）
      data_rows   = [[(x, text), ...], ...] 数据行（每行按 x 升序）

    return_detail=True 时额外返回表头 bbox `(x0, y0, x1, y1)`，供
    `_extract_text_bom_by_header` 读完一张表后 mask 该区域、继续找同 x 带的
    第二/第三张堆叠表（OpenTakeoff `extractTables` 的迭代思路）。

    找不到表头 → 返回 ([], [])（`return_detail=True` 时为 ([], [], None)），
    调用方据此放弃该框，不瞎猜。

    ★ 2026-10-20 修正（实测「26款大配饰屋(1)」框20 配件表），三点：
      ① 表头文字是**多行文本**（"配件\n图号" / "配件\n数量"），y 坐标与别列不同
         → 允许相邻 1~3 个行簇合并当表头。
      ② **表头可能在数据行的下方**（该图把表头画在表格底部）→ 上下两个方向都找。
      ③ 数据行要**按 x 归位列**，不能按出现顺序（该图数据行是
         「名称 | 图号 | 数量」，与表头列序相反）。
    """
    if not items:
        return ([], [], None) if return_detail else ([], [])
    rows = _cluster_rows(items, y_tol)
    n = len(rows)

    def _ret(roles, data, header_cells):
        if not return_detail:
            return roles, data
        box = None
        if header_cells:
            box = (min(c[0] for c in header_cells), min(c[1] for c in header_cells),
                   max(c[0] for c in header_cells), max(c[1] for c in header_cells))
        return roles, data, box

    def _roles_of(row_list):
        """表头行 → [(x, role)]，保留**并排多表的全部列**（不按 role 去重）。

        ★ 2026-10-21（001 (1).dwg 实测）：旧版用 `seen` 按 **role** 去重，只留第一个
          `code/name/spec/qty/material/remark`。而这套 ZINUS 外购图纸的明细区是
          **左右两张表并排**：左栏外购件（품명/규격/수량/재질，无图号）、右栏自制件
          （품번/품명/수량/재질/비고「有圖紙」）。两栏表头逐字相同 → 右栏 6 列被整批
          丢弃 → 数据行右半截（图号 A1/L1/B2 与「有圖紙」）全被 nearest 归进左栏的
          remark → 15 行正常部件被拼成 10 行错乱数据、图号列恒空。

        去重口径（两种重复要分开处理，实测踩过）：
          · **同一 role 相邻重复**（多行表头/合并单元格，如 품번 在 y 差 1 的相邻行簇
            各出现一次）→ 同一列，只留一个（x 取首次出现者）；
          · **不同 role 紧邻**（품번 x=29364 与 품명 x=29463 仅差 99）→ **是两列**。
            曾用「±120 内即同列」一刀切，把这两列并成一列 → 表头从 6 列掉到 4 列，
            数据行 material/qty 被挤到同一格（实测 `qty='3 / Q235'`）。
          故判据只看 role 是否相同，不看绝对距离。
        """
        roles = []
        for x, _y, txt in row_list:
            r = _header_role(txt)
            if r:
                roles.append((x, r))
        roles.sort(key=lambda v: v[0])
        uniq = []
        for x, r in roles:
            # 仅「同 role 且 x 接近」才算同一列的重复出现
            if uniq and uniq[-1][1] == r and abs(x - uniq[-1][0]) <= _HDR_COL_X_TOL:
                continue
            uniq.append((x, r))
        return uniq

    def _has_header(row_list):
        return sum(1 for _x, _y, tx in row_list if _header_role(tx)) >= 2

    # ★ 2026-11-27（BTT1174 实测）：先把「同一行被 y_tol 拆碎的簇」合回一行，再找表头。
    #   两级处理，都靠**行距**自适应，密集表（001 (1).dwg 行距 6.5）自动跳过、行为不变：
    #   ① 重聚类：多表并排 + 大字号图里，同一逻辑行在不同栏的 y 可差 20~25
    #     （seg20 实测：序号行 y=16332、内容行 y=16357），y_tol=6 会把一行拆成 3 段。
    #     按行距 35%（上限 35）重聚一次。
    #   ② 碎片合并：重聚后仍有零星单格碎片（x 范围不重叠的左右碎片），按行距 60% 合并。
    _pitch = _row_pitch_quantile(rows, 0.75)
    if _pitch:
        _tol2 = min(_pitch * 0.35, 35.0)
        if _tol2 > y_tol * 1.5:
            rows = _cluster_rows(items, _tol2)
            n = len(rows)
            _pitch = _row_pitch_quantile(rows, 0.75)
        _frag_gap = min(_pitch * 0.6, 40.0) if _pitch else 0.0
        if _frag_gap > y_tol:
            rows = _merge_frag_rows(rows, _frag_gap, _has_header)
            n = len(rows)

    # ★ 2026-10-21（001 (1).dwg 实测）：表头必须**同时含 code 与 qty**，且**不同
    #   role ≥3**。旧口径只看「≥2 个表头词」，而标题栏里 `No:` / `No` 命中 no→code
    #   两个格子就凑够 2 个角色 → 假表头；接着「取行数更多的一方」必然选向上
    #   （上方还有 38 行标题栏文字）→ 把 S.H.Jang / DRAWING BY / REV. / 1 / 2 / 3
    #   整批当成部件行。明细表的最小判别特征是「图号列 + 数量列」，
    #   标题栏永远只有标签词、没有成对的数量列，一刀就能分开。
    def _is_real_header(roles):
        if len(roles) < 3:
            return False
        _rs = {r for _x, r in roles}
        # ★ 2026-11-27（BTT1174 实测）：行首不一定是图号列。这张床架明细表的表头是
        #   「序號/名稱/材料規格/數量/備注」——序號映射成 seq，没有 code 列，旧判据
        #   `"code" not in _rs → False` 直接把整张表否掉（header_roles=[] / data_rows=0），
        #   退回按 x 间隙猜列。序号列同样是行首标识，必须一并接受。
        if "code" not in _rs and "seq" not in _rs:
            return False
        return ("qty" in _rs) or ("name" in _rs)

    for ri in range(n):
        for span in (1, 2, 3):
            if ri + span > n:
                break
            merged = []
            for rj in range(ri, ri + span):
                merged.extend(rows[rj])
            merged.sort(key=lambda v: v[0])
            uniq = _roles_of(merged)
            if not _is_real_header(uniq):
                continue
            # ★ 2026-10-21（001 (1).dwg 实测）：span>1 的合并**不能吞数据行**。
            #   该图真表头在 i=40（품번/품명/규격/수량/재질/비고 ×2 栏 = 12 列），
            #   而循环先试 ri=38 span=3 → 把 i=38「蝶形螺栓|M6*45L|2|Q235|L1|LEG 1|4|…」
            #   与 i=39「内六角半圆头螺丝|M6*50L|8|Q235|A1|UPPER 1|4|…」当表头吞掉
            #   → data_dn 只剩 8 行，头两行明细永久丢失（且表头列反而变 12 列，判定照样通过）。
            #   判据：合并区里任一行**单元格数 ≥ 该组合并出的表头列数**，说明这一行是
            #   排得和表头一样宽的数据行 → 该 span 作废，退回更小的 span。
            if span > 1:
                _ncol = len(uniq)
                _bad = False
                for rj in range(ri, ri + span):
                    # ★ 2026-11-27（BTT1174 实测）：旧判据「cell 数 ≥ 列数就作废」把
                    #   **表头自身**也杀掉——该图「序號/名稱/材料規格/成品用料/備注」在
                    #   y=18524 一行（5 格），而「數 量」单独在 y=18544 一行；5 格 ≥
                    #   识别出的 4 列 → span=2 被作废 → qty 列永久丢失，数量被 nearest
                    #   塞进「成品用料」/「備注」。表头行本身必然「格数接近列数」，
                    #   真正的数据行特征是**整行不含表头词**，用 _has_header 排掉即可。
                    if len(rows[rj]) >= _ncol and not _has_header(rows[rj]):
                        _bad = True
                        break
                if _bad:
                    continue
            # ★ 2026-11-27（BTT1174 实测）：同一 y 高度上，别处的视图标题、图框标题栏
            #   会和明细表首尾相连（该图 4 张表 + 1 个标题栏在同一水平带），只按行距
            #   截断仍会把「工藝/審核/設計/共 張/第 張」当数据行。补两道过滤：
            #   ① 只保留落在表头 x 范围 ±1.5 倍列间距内的格子（隔离并排的其它表）；
            #   ② 表头是「序號」型（没有 code 列）时，序号列必须是纯数字 ——
            #      标题栏在序号位上写的是「工藝/審核」，靠这条整行剔除。
            _hx = sorted(x for x, _ in uniq)
            _med_gap = 0.0
            if len(_hx) >= 2:
                _gaps = sorted(_hx[i + 1] - _hx[i] for i in range(len(_hx) - 1))
                _med_gap = _gaps[len(_gaps) // 2]
            _margin = max(_med_gap * 1.5, 80.0)
            _seq_x = [x for x, r in uniq if r == "seq"]
            _has_code_col = any(r == "code" for _x, r in uniq)
            _strict_seq = bool(_seq_x) and not _has_code_col and len(uniq) >= 3

            def _trim_row(drow):
                _raw_cells = [(x, y, tx) for x, y, tx in drow
                              if _hx[0] - _margin <= x <= _hx[-1] + _margin]
                cells = [(x, tx) for x, _y, tx in _raw_cells]
                _bbox = None
                if _raw_cells:
                    _bbox = (min(c[0] for c in _raw_cells),
                             min(c[1] for c in _raw_cells),
                             max(c[0] for c in _raw_cells),
                             max(c[1] for c in _raw_cells))
                if len(cells) < 2:
                    return [], _bbox
                if _strict_seq:
                    # 只看「序号位上有值」的情况：有值却不是纯数字 → 是标题栏
                    # （工藝/審核/設計）。序号位为空的行要保留——很多表格的序号
                    # 是图形或块属性，不落 TEXT，不能因此把整行判死。
                    _seq_tol = max(_med_gap * 0.6, 30.0)
                    _seq_cells = [c for c in cells
                                  if abs(c[0] - _seq_x[0]) <= _seq_tol]
                    # ★ 2026-11-27（BTT1174 实测）：这张床架图的序號是「1#/2#/3#/4#/5#」
                    #   （带 # 的部件序号），旧正则 ^\d{1,3}$ 不认 → 4 行真数据全被
                    #   当成标题栏剔除，整段 data=1。放开尾缀 #/＃，并在取 code 时剥掉。
                    if _seq_cells and not re.match(
                            r"^\d{1,3}\s*[#＃]?$", str(_seq_cells[0][1]).strip()):
                        return [], _bbox
                return cells, _bbox

            # 方向①：表头在上 → 数据行在表头之后（y 增大方向）
            # ★ 2026-11-27（BTT1174 实测）：旧版这里**没有行距截断**，会把表头上方
            #   整片图框标题栏（工藝/+2A4E9/26.08.12/共 張/第 張/審核/設計）全收进来；
            #   而方向②有截断，于是末尾「行数更多者胜」永远选到方向① →
            #   明细表真正的行被标题栏顶掉，一行都出不来。这里补上同样的
            #   行距连续性截断（基准 = 表头末行到下一行的间距，>2.2 倍即离开表格区）。
            data_up = []
            _y_gap_up = None
            if ri + span < n:
                _y_hdr_last = max(r[1] for r in rows[ri + span - 1])
                _y_next = min(r[1] for r in rows[ri + span])
                _y_gap_up = abs(_y_next - _y_hdr_last)
            for rj in range(ri + span, n):
                drow = sorted(rows[rj], key=lambda v: v[0])
                if _has_header(drow):
                    break
                if _y_gap_up:
                    _y_cur = min(r[1] for r in rows[rj])
                    _y_prev = (min(r[1] for r in rows[rj - 1])
                               if rj - 1 >= 0 else _y_hdr_last)
                    if abs(_y_cur - _y_prev) > 2.2 * _y_gap_up:
                        break               # 行距突变 → 已离开表格区
                if drow:
                    _cells, _bbox = _trim_row(drow)
                    if _cells:
                        data_up.append(_RowCells(_cells, _bbox))
            # 方向②：表头在下 → 数据行在表头之前（自下往上找）
            # ★ 2026-10-21（001 (1).dwg 实测）：必须按**表格行距连续性**截断。
            #   该图明细表画在框内最底部（表头 y=-2337 以下无内容），向上 39 行
            #   全是标题栏 + 图面文字（S.H.Jang / DRAWING BY / REV. / 1 / 2 / 3 /
            #   L1 / L2）。旧逻辑无条件全收 → 每框凭空多出 6~7 行假部件。
            #   截断规则：以表头行与相邻数据行的行距为基准，往上走时
            #   行距 > 2.2× 基准即认为离开表格区（表格行距均匀，标题栏/图面不等距）。
            #   基准行距取「表头行到下一行」的差；取不到则不截断（退回旧行为）。
            data_dn = []
            _y_gap = None
            if ri > 0:
                _y_hdr = min(r[1] for r in rows[ri])
                _y_prev = min(r[1] for r in rows[ri - 1])
                _y_gap = abs(_y_hdr - _y_prev)
            for rj in range(ri - 1, -1, -1):
                drow = sorted(rows[rj], key=lambda v: v[0])
                if _has_header(drow):
                    break
                if _y_gap:
                    _y_cur = min(r[1] for r in rows[rj])
                    _y_nxt = min(r[1] for r in rows[rj + 1]) if rj + 1 < n else _y_hdr
                    if abs(_y_cur - _y_nxt) > 2.2 * _y_gap:
                        break               # 行距突变 → 已离开表格区
                if drow:
                    _cells, _bbox = _trim_row(drow)
                    if _cells:
                        data_dn.append(_RowCells(_cells, _bbox))
            data_dn.reverse()          # 恢复自上而下的顺序
            # ★ 两个方向都要比：取「行数更多」的那个方向。
            #   旧版方向①一旦有数据就返回 → 表头在下方时（该图实测）会捞到
            #   表头下方的技术要求行（主视图/冷板/剖面图），而真正的配件行在表头上方。
            if len(data_up) >= len(data_dn) and data_up:
                return _ret(uniq, data_up, merged)
            if data_dn:
                return _ret(uniq, data_dn, merged)
    return ([], [], None) if return_detail else ([], [])


# 视图/标注类词汇 —— **不是部件**，出现在数据行里要剔除。
# 实测「26款大配饰屋(1)」框20：表头下方的第一行其实是「主视图 / A-A剖面图 / A / A」
# 这类视图标注，若当部件行入库就是**凭空造数据**（比没有更糟）。
_NOT_PART_WORDS = (
    "主视图", "俯视图", "侧视图", "左视图", "右视图", "后视图", "轴测图", "立体图",
    "剖面图", "剖视图", "详图", "局部放大", "放大图", "示意图", "透视图",
    "安装脚", "两侧都有", "LOGO", "logo",
    # ★ 2026-11-27（BTT1174 实测）：繁体外单图纸的视图标题写作「上床板後方管平面圖」
    #   「下床板前方管平面圖」，旧词表只有简体三视图 → 这两条被旧路径当部件名入库。
    "平面圖", "平面图", "立面圖", "立面图", "側視圖", "正視圖", "剖視圖",
    "詳圖", "局部放大圖", "軸測圖",
)

# 图框标题栏 / 表头 / 技术要求词汇 —— 出现即为残行，不是部件。
# ★ 2026-11-27（BTT1174 实测）：这张图 frames=0（无图框实体），旧路径
#   `_split_rows_by_code` 按 x 间隙猜列，把标题栏的
#   「標記/處數/更改文件號/簽字/制圖/標准化/校對/批准/審核/設計/工藝/共 張/第 張」
#   连同图号 BTT1174-14 拼成 14 条假部件（name=審核、qty 全空），
#   而真明细表 152 行已在表头路径里读出 → 必须挡掉这些残行。
_TITLEBLOCK_WORDS = (
    "標記", "标记", "處數", "处数", "更改文件號", "更改文件号", "簽字", "签字",
    "制圖", "制图", "標准化", "标准化", "校對", "校对", "批准",
    "審核", "审核", "設計", "设计", "工藝", "工艺", "圖樣標記", "图样标记",
    "重量", "比例", "日期", "共張", "第張", "聯鴻", "联鸿",
    "未注公差", "技術要求", "技术要求", "注意事項", "注意事项",
)


def _is_titleblock_row(row):
    """标题栏/表头/技术要求残行 → True（不能进 BOM）。"""
    _name = str(row.get("name") or "")
    if _name and _is_view_label(_name):
        return True
    # 名称是 AutoCAD 的 \U+XXXX 转义残串（"+2A954+2A977..."），不是部件名
    if re.fullmatch(r"(?:\+[0-9A-Fa-f]{3,5}){2,}", re.sub(r"[\s]+", "", _name)):
        return True
    # 数量位写成「4#/2#/3#」（本图的部件序号）→ 这一行是视图标注，不是部件行
    if re.match(r"^\d{1,3}\s*[#＃]$", str(row.get("qty") or "").strip()):
        return True
    for _f in ("name", "code"):
        t = re.sub(r"[\s\r\n\t]+", "", str(row.get(_f) or ""))
        if not t:
            continue
        for w in _TITLEBLOCK_WORDS:
            if w in t:
                return True
        # 表头词本身（序號/名稱/材料規格/成品用料/備註/數量）也是残行
        if _header_role(t):
            return True
    # 空壳：只有图号，名称/规格/数量/材质/备注全空
    if not any(str(row.get(k) or "").strip()
               for k in ("name", "spec", "qty", "material", "remark")):
        return True
    return False


def _is_view_label(text):
    """判断是不是视图/标注类词汇（不是部件行）。"""
    t = re.sub(r"[\s\r\n\t]+", "", str(text or ""))
    if not t:
        return True
    for w in _NOT_PART_WORDS:
        if w in t:
            return True
    # 纯日期 / 纯图幅号（2026.10.07 / A0 / A11）不是部件
    if re.match(r"^\d{4}[.\-/]\d{1,2}[.\-/]\d{1,2}$", t):
        return True
    if re.match(r"^[A-Z]\d{0,2}$", t):        # A0 / A11 / A
        return True
    return False


def _split_header_groups(header_roles):
    """表头列 → 按「栏」分组（并排多表拆分）。

    ★ 2026-10-21（001 (1).dwg 实测）：明细区是**左右两张并排表**，两栏表头逐字相同
    （左栏外购件 품명/규격/수량/재질，右栏自制件 품번/품명/수량/재질/비고）。
    旧版把 12 列压成一个 dict、按 role 归并 → 一行数据被拼成
    `remark='B2 / Bridge 2 / 1 / Q235 / 有圖紙'` 这种四段串，图号列恒空。
    切栏规则：**同一 role 第二次出现 = 新栏开始**（按 x 升序遍历）。
    单栏表格 → 只有一组，行为与旧版完全一致。
    """
    cols = sorted(header_roles, key=lambda h: h[0])
    groups, seen = [], set()
    for x, r in cols:
        if r in seen:                       # 该 role 已在本组出现过 → 开新栏
            groups.append([(x, r)])
            seen = {r}
        else:
            if not groups:
                groups.append([(x, r)])
            else:
                groups[-1].append((x, r))
            seen.add(r)
    return groups or [[]]


def _assign_to_cols(cells, header_roles, _groups=None):
    """把一行单元格按最近表头列归位 → {role: text}。

    归位规则：每个单元格归给「x 距离最近」的表头列（表头列按 x 升序）。
    同一列多个单元格用 ' / ' 连接（合并单元格常见）。

    ★ 2026-10-21：多栏并排表（001 (1).dwg 左右两栏表头逐字相同）时，返回
      **第一个栏**的归位结果 —— 兼容旧调用方语义；多栏由
      `extract_frame_text_bom` 改调 `_assign_to_cols_groups` 逐栏产出多行。
    """
    if _groups is None:
        _groups = _split_header_groups(header_roles)
    return _assign_to_cols_groups(cells, _groups)[0] if _groups else {}


def _assign_to_cols_groups(cells, groups):
    """按栏分组归位 → 每栏一个 {role: text}。

    每个单元格归给「全表所有列里 x 最近」的那一列，再由该列所属栏收下。
    栏内同一 role 多个单元格用 ' / ' 连接。
    """
    if not groups or not any(groups):
        return [{}]
    flat = [h for g in groups for h in g]
    hdr_x = sorted([h[0] for h in flat])
    role_by_x = {h[0]: h[1] for h in flat}
    group_of_x = {}
    for gi, g in enumerate(groups):
        for x, _r in g:
            group_of_x[x] = gi
    # ★ 2026-10-21（001 (1).dwg 实测）：单元格距最近表头列**太远就丢弃**，不硬归位。
    #   实测框2 有一行 `A1 | 4 Set`（x=28188/28279），离表格列区（29364 起）差 1080，
    #   是表格上方的独立标注，却因 nearest 被塞进 code 列 → 整列混入非纯数字值，
    #   表级序号列判定被带偏（`all()` 失败），序号 1~6 也降级不了。
    #   阈值取「表头列间距中位数 ×2」：正常单元格必落在某列的邻近范围内，
    #   而跨表格的游离标注通常在数倍列间距之外。
    if len(hdr_x) >= 2:
        _gaps = [hdr_x[i + 1] - hdr_x[i] for i in range(len(hdr_x) - 1)]
        _gaps.sort()
        _med = _gaps[len(_gaps) // 2]
        _maxd = max(_med * 2.0, 200.0)
    else:
        _maxd = 0.0

    buckets = [dict() for _ in groups]

    def _dump(bs):
        out = []
        for b in bs:
            d = {}
            for role, items in b.items():
                items.sort(key=lambda v: v[0])
                d[role] = " / ".join(t for _x, t in items)
            out.append(d)
        return out

    # ★ 2026-11-27（BTT1174 实测）：归位前先按**表格 x 范围**剔一次游离格。
    #   该图每行末尾还挂着一个 x=-1305 的「R料」（材质代号，属视图标注），
    #   距末列表头 322 < _maxd(388) → nearest 会把它塞进备注列，把备注撑成
    #   「激光切割… / R料」。表格右边界 = 末列表头 + 半个末列距。
    _cells = sorted(cells, key=lambda v: v[0])
    if len(hdr_x) >= 2:
        _hi_lim = hdr_x[-1] + (hdr_x[-1] - hdr_x[-2]) * 0.5
        _lo_lim = hdr_x[0] - (hdr_x[1] - hdr_x[0]) * 0.9
        _in = [(x, t) for x, t in _cells if _lo_lim <= x <= _hi_lim]
        if len(_in) >= 2:
            _cells = _in

    # ★ 2026-11-27（BTT1174 实测）：**格数 == 列数时从左到右一一配对**，优先于最近归位。
    #   该图明细表每行 6 格正对 6 列（序號/名稱/材料規格/成品用料/數量/備注），但
    #   「備         注」是带拉伸空格的两字表头，插入点比列左边缘右移 354，而备注
    #   数据左对齐起笔 → 最近表头是「數量」(距 38)，nearest 必然把备注塞进數量、
    #   把數量撑成「2 / 激光切割…」。格数与列数相等且每对水平偏差 ≤ 1.05 倍最大
    #   列距时，顺序配对是零歧义解。
    if len(hdr_x) >= 2 and len(_cells) == len(hdr_x):
        _cw = max(hdr_x[i + 1] - hdr_x[i] for i in range(len(hdr_x) - 1))
        if all(abs(_cells[i][0] - hdr_x[i]) <= _cw * 1.05
               for i in range(len(hdr_x))):
            for i, (x, txt) in enumerate(_cells):
                gi = group_of_x.get(hdr_x[i], 0)
                buckets[gi].setdefault(role_by_x[hdr_x[i]], []).append((x, txt))
            return _dump(buckets)

    # ★ 2026-11-27（BTT1174 实测）：兜底最近归位要加两条约束，否则「表头居中、
    #   数据左对齐」的列会把相邻列的值吸过来，实测出现
    #   `qty='2 / 內套牙圓形實心.1/4"*17.8*6L(中心台寬4.5MM).'`（数量和备注挤一列）。
    #   ① 单调推进：格子的目标列只能往右走，不允许回头（表格行是按 x 从左到右的）；
    #   ② 每列单值：目标列已被本行上一个格子占用时，顺延到下一个未用列。
    #   表格语义是一行一列一个值，' / ' 连接只应是真合并单元格的少数情况。
    _used = set()
    _last = -1
    for x, txt in _cells:
        cand = [i for i in range(_last + 1, len(hdr_x))]
        if not cand:
            continue
        best = min(cand, key=lambda i: abs(x - hdr_x[i]))
        if _maxd and abs(x - hdr_x[best]) > _maxd:
            continue                   # 游离标注，不属于这张表
        while best in _used and best + 1 < len(hdr_x):
            best += 1                  # 本列已用 → 顺延到右侧未用列
        if best in _used:
            continue
        _used.add(best)
        _last = best
        gi = group_of_x.get(hdr_x[best], 0)
        role = role_by_x[hdr_x[best]]
        buckets[gi].setdefault(role, []).append((x, txt))
    return _dump(buckets)


def extract_frame_text_bom(prepared, frames=None, log=None):
    """按图框逐框提取文本明细表（无属性块的方案总图专用路径）。

    返回 (rows, meta)：
      rows  = [{"code","name","spec","qty","material","remark","_seq","_src","_frame"}...]
      meta  = {"frames_with_table": n, "frame_names": [...], "headers": {...}}

    只在**框内能认出表头**时才算数（≥2 个列名）——认不出就返回空，
    绝不拿技术要求文字硬凑成部件行（那是编数据，比没有更糟）。
    """
    log = log if log is not None else []
    texts = prepared.get("texts") or []
    frames = frames or []
    rows = []
    meta = {"frames_with_table": 0, "frame_names": [], "headers": {}}
    seq = 0
    for fi, fr in enumerate(frames):
        items = _texts_in_frame(texts, fr)
        if not items:
            continue
        hdr, data = _frame_rows_by_header(items)
        if not hdr or not data:
            continue
        # ★ 2026-10-21：并排多表拆栏（001 (1).dwg 左右两栏表头逐字相同）。
        #   单栏表格 _split_header_groups 只回一组，逐栏循环等价于旧行为。
        groups = _split_header_groups(hdr)
        multi_col = len(groups) > 1
        # ★ 2026-12-01：表种门禁同样作用于按框路径。五金/图例/标题栏/
        #   技术要求表即使有“名称+数量”也绝不能进家具 BOM。
        try:
            from backend.cad_table_kind import classify_table_kind, is_bom_table
            _hx = [h[0] for h in hdr if h and h[0] is not None]
            _htexts = []
            for x, _y, tx in items:
                if not _header_role(tx):
                    continue
                if any(abs(float(x) - float(hx)) <= _HDR_COL_X_TOL for hx in _hx):
                    _htexts.append(str(tx).strip())
            _kind = classify_table_kind(header_roles=hdr, header_texts=_htexts,
                                        row_count=len(data))
            if not is_bom_table(_kind.get("kind")):
                continue
            _table_kind = str(_kind.get("kind") or "unknown")
        except Exception:                                  # noqa: BLE001
            _table_kind = "unknown"
        meta["frames_with_table"] += 1
        fname = str(fr.get("name") or ("框%d" % fi))
        meta["frame_names"].append(fname)
        meta["headers"][fname] = [h[1] for h in hdr]
        _tag_hx = sorted(float(h[0]) for h in hdr if h and h[0] is not None)
        _tag_items = (_material_tag_items(items, _tag_hx[0], _tag_hx[-1])
                      if len(_tag_hx) >= 2 else [])
        _tag_tol = _row_tag_tol(data)
        # ★ 2026-10-21（001 (1).dwg 单栏表实测）：**表级**序号列判定。
        #   该图的单栏明细表第一列表头写 `품번`（图号/品号），但整列填的是
        #   1/2/3…N 的纯数字序号（框4~7 还带 name='Pipe'，逐行判据看不出来）。
        #   逐行判据（只看本行无 name）会漏掉带名称的行 → 下游拿 `2` 当 part_no。
        #   表级判据：某栏 code 列的**全部**取值都是 ≤3 位纯数字，且与行序递增一致
        #   → 整列是序号列，统一降级为 _seq_no，code 置空。
        #   注意只在**单栏**表上启用：多栏表（框0/1）的 code 列是 A1/L1/B2 真图号。
        if not multi_col:
            _codes = []
            for drow in data:
                for cells in _assign_to_cols_groups(drow, groups):
                    _c = str(cells.get("code") or "").strip()
                    if _c:
                        _codes.append(_c)
            _is_seq_col = bool(_codes) and all(
                re.fullmatch(r"\d{1,3}", c) for c in _codes)
        else:
            _is_seq_col = False
        for drow in data:
            _row_tag = _row_material_tag(
                _tag_items, getattr(drow, "bbox", None), _tag_tol)
            for _ci, cells in enumerate(_assign_to_cols_groups(drow, groups)):
                # 有效行判定：至少 code 或 name 有一个非空
                if not (cells.get("code") or cells.get("name")):
                    continue
                # ★ 2026-10-20：剔除视图/标注类行（主视图 / 剖面图 / 日期 / 图幅号）——
                #   它们不是部件，入库就是凭空造数据。
                _probe = " ".join(str(v) for v in cells.values() if v)
                if _is_view_label(_probe):
                    continue
                # 只有 code、但 code 看起来像视图标注 → 也剔
                if cells.get("code") and not cells.get("name") and _is_view_label(cells.get("code")):
                    continue
                # 表级序号列降级（见上方判据）
                if _is_seq_col and cells.get("code"):
                    cells = dict(cells)
                    cells["_seq_no"] = str(cells["code"]).strip()
                    cells["code"] = ""
                # 全空行剔除：单元格全被「距表头列太远」滤掉后会留下空 dict
                # （实测框5 出现过一行 7 个字段全 None 的幽灵行）。
                if not any(cells.get(k) for k in
                           ("code", "name", "spec", "qty", "material", "unit", "remark")):
                    continue
                seq += 1
                r = {"_seq": str(seq), "_src": "frame_text_bom", "_frame": fname,
                     "_frame_index": fi, "_table_kind": _table_kind}
                if multi_col:
                    r["_col"] = _ci        # 0=左栏/1=右栏，便于回溯拆分来源
                if _row_tag:
                    r["material_tag"] = _row_tag
                for k in ("code", "name", "spec", "qty", "material", "unit", "remark",
                          "sort_code", "finished_material", "make_type", "cut_length"):
                    if cells.get(k):
                        # ★ 2026-10-21：DWG 控制码解码（%%C→⌀ 等），见 _decode_dwg_codes
                        r[k] = _decode_dwg_codes(cells[k])
                _mkt = str(r.get("make_type") or "").strip()
                if _mkt in _MAKE_TYPE_WORDS:
                    r["make_type"] = _MAKE_TYPE_WORDS[_mkt]
                _classify_finished_material(r, r.get("finished_material"))
                r.pop("finished_material", None)
                if cells.get("_seq_no"):
                    r["_seq_no"] = cells["_seq_no"]
                if "qty" not in r:
                    r["qty"] = None
                    r["qty_pending"] = True
                    r["qty_unmarked"] = True
                rows.append(r)
    if rows:
        attach_contour_profiles(rows, prepared, log=log)
    if rows:
        _nf = meta["frames_with_table"]
        log.append(f"[cad] 按图框文本明细表：{_nf} 个图框"
                   f"识别出表头，提取 {len(rows)} 行（无属性块图纸的路径）")
    return rows, meta
