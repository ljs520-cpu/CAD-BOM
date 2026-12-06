# -*- coding: utf-8 -*-
"""产品 / 模型树与帧候选（树构建、层级展开、候选帧枚举）

★ 2026-10-20 单体拆分（阶段三）：本模块自 backend/cad_parser.py 按职责拆出，
  正文原样搬迁（含注释），行为零变更；cad_parser.py 现为门面，按名 re-export。
"""

import os
import re

from backend.cad_dxf import (
    resolve_dxf,
)

from backend.cad_text import (
    _is_mingxi_row,
    _is_titleblock,
    _titleblock_meta_from,
)

from backend.cad_ai import (
    extract_text_sheets,
)

from common.material_tags import normalize_material_tag

from backend.cad_frames import (
    _FRAME_MIN_H,
    _FRAME_MIN_W,
    _FRAME_NAME_RE,
    _detect_frames_by_sheet_block,
    _frame_index_of,
    _is_frame_block_size,
    detect_zones,
)


_DRAW_SUFFIX_RE = re.compile(r"-(Q|QK|ZK|B|D)$", re.I)   # 下料/展开/备料等工艺后缀


# 标准件号前缀：DIN7991 / LM6-14 / GB/T15389 / ISO4014 / JIS / HJTL08 …
# ⚠ 不能用 \b —— "DIN7991" 里 N 与 7 都是单词字符，没有词边界。
_STD_NO_RE = re.compile(r"^(DIN|LM|GB|ISO|JIS|ANSI|BS|NF|UNI|HJTL|JB|QC|QC\/T)(?=\d|[^\w]|$)",
                        re.I)


def build_product_tree(products):
    """用图号前缀把平铺的 products 装成树：FBSA2A24001-3-2 ⊂ FBSA2A24001-3 ⊂ FBSA2A24001。

    ★ 两个必须处理的坑（都在 A项目图纸.dwg 上实测踩到）：
      ① 同一产品在 DWG 里可能有多张图纸（总装图带明细表 + 分图不带的），
         图号相同 → 必须**按图号合并**，否则根节点出现两个 FBSA2A24006，
         一个 rows=0 一个 rows=10，BOM 直接被劈成两半。
      ② 工艺图（-Q 下料 / -ZK 展开）必须挂在**它去掉工艺后缀后的父级**下：
         FBSA2A24001-1-Q ⊂ FBSA2A24001-1，不能因为 base 也是 FBSA2A24001-1
         就跳一级挂到 FBSA2A24001 下（那样 -1 和 -1-Q 变成兄弟，工序链断了）。

    合并键：工艺图用完整图号（不合并，工序单独成行——MBOM 口径）；
            普通图用图号（同号多图纸合并成一张）。
    返回根节点列表（每个节点带 children / level / sheets）。

    ★ 2026-10-29（用户口径：没明细栏就得判断图纸是不是产品总装图）：
      `extract_multi_products` 会给「判成非产品」的图框（部件图/下料图/纯节点大样图）
      打 `_not_product=True`。这类框**必然没有明细行**（只有全批无明细栏时才可能被打标，
      见 cad_frames 里的闸门），所以从产品树里跳过它们不会丢任何 rows，只是不再
      凭空多出一个假产品根。它们的图面信息仍留在 res["products"] 里，逐帧 VLM 那侧
      会按「就近并入最近的总装图产品」处理，件不丢。
    """
    # 全部被判非产品（判定模块失灵/图纸确实都是部件图）→ 不裁，保持旧行为
    _kept = [p for p in (products or []) if not p.get("_not_product")]
    if not _kept and products:
        print("[产品树] 所有图纸都被判为非产品 → 回退旧口径（每张图框各自成节点）")
        _kept = list(products)
    merged, order = {}, []
    for p in _kept:
        no = (p.get("drawing_no") or "").strip()
        base = _DRAW_SUFFIX_RE.sub("", no)
        is_proc = bool(no) and bool(_DRAW_SUFFIX_RE.search(no))
        key = no if (is_proc or not no) else base
        if not key:                       # 无图号（纯图形框）→ 用帧坐标兜底唯一键
            fr = p.get("frame") or {}
            key = "__no_no_%s_%s__" % (round(fr.get("x0", 0), 1), round(fr.get("y0", 0), 1))
        node = merged.get(key)
        # ★ 2026-10-29（同族风险，实测门单标题栏）：无明细栏时「同号多图纸合并」会把
        #   两个**名字不同**的图框误合成一个产品 —— 外单图纸常把订单号/共用编号印在每张
        #   图框的同一栏里（如 订单号：TS2026010312 被文字投票取成 drawing_no），于是
        #   主卧/主卫/次卧 4 个产品被并成 1 个，另 3 个直接消失。
        #   只在「两侧都没有明细行」时才按名称拆分：有明细行的图纸仍走原来的图号合并
        #   （总装图带明细 + 同号分图不带的场景必须合，不能拆）。
        if node is not None and not (node.get("rows") or []) and not (p.get("rows") or []):
            _n0 = str(node.get("name") or "").strip()
            _n1 = str(p.get("name") or "").strip()
            if _n0 and _n1 and _n0 != _n1:
                fr = p.get("frame") or {}
                key = "%s@%s_%s" % (key, round(fr.get("x0", 0), 1),
                                    round(fr.get("y0", 0), 1))
                node = None
        if node is None:
            node = dict(p)
            node["base_no"] = base
            node["is_process_drawing"] = is_proc
            node["children"] = []
            node["sheets"] = []
            merged[key] = node
            order.append(key)
        else:
            # 合并同号多图纸：身份字段取先出现的非空值，rows/dims/texts 累加
            # ★ 2026-11-19：角色也一起继承 —— 餐边柜实测「总装图」图框与 8 张无标题栏
            #   视图合并后，根节点按首个图框（未判定）显示，界面上就看不到「产品总装图」。
            for _f in ("name", "material", "scale", "version",
                       "process_route", "surface_treatment",
                       "frame_role", "role_cn"):
                if not node.get(_f) and p.get(_f):
                    node[_f] = p.get(_f)
            # 任一图纸判为产品总装图 → 合并后的根节点就是总装图
            if (p.get("frame_role") == "assembly"
                    or (p.get("role_cn") or "") == "产品总装图"):
                node["frame_role"], node["role_cn"] = "assembly", "产品总装图"
                node["is_product"] = True
            node["rows"] = list(node.get("rows") or []) + list(p.get("rows") or [])
            node["dims"] = list(node.get("dims") or []) + list(p.get("dims") or [])
            node["texts"] = list(node.get("texts") or []) + list(p.get("texts") or [])
        node["sheets"].append({"drawing_no": no, "frame": p.get("frame_block") or "",
                               "rows": p.get("row_count") or 0})
    for _k in order:
        _n = merged[_k]
        _n["row_count"] = len(_n.get("rows") or [])

    # ---- 父级匹配：先找「去掉工艺后缀的同名成品图」，再逐级向上 ----
    roots = []
    for key in order:
        node = merged[key]
        base = str(node.get("base_no") or "").strip()
        parent = ""
        if node.get("is_process_drawing"):
            # FBSA2A24001-1-Q → 先找 FBSA2A24001-1（成品图节点）
            if base in merged and merged[base] is not node:
                parent = base
        if not parent and "-" in base:
            head = base.rsplit("-", 1)[0]
            while head:
                if head in merged and merged[head] is not node:
                    parent = head
                    break
                if "-" not in head:
                    break
                head = head.rsplit("-", 1)[0]
        node["_parent"] = parent
        if parent and parent in merged:
            merged[parent]["children"].append(node)
        else:
            roots.append(node)

    def _mark(node, lv):
        node["level"] = lv
        for c in node.get("children") or []:
            _mark(c, lv + 1)
    for r in roots:
        _mark(r, 0)
    return roots


def build_model_tree(products, project_name="", max_depth=16):
    """★ 模型计算层级（2026-10-10）：父子关系直接取图纸明细表，不猜图号前缀。

    与 build_product_tree 的本质区别 —— 后者是**启发式**：
      「图号前缀相同就往一起挂」，图号命名一不规范就全错（实测把 316L 材质值
      挂成了「夹具主体」的子件，还造出 part_no=316L 的假部件行）。
    本函数是**图纸证据**：装配关系本来就写在明细表里 ——
      N 号图的明细表列了 M，那 M 就是 N 的子件，与图号怎么命名无关。

    算法（四步，全部来自图纸数据，零启发式）：
      ① 一张图框 = 一张图纸 = 一个节点（同图号多张图纸合并，rows/dims/texts 累加）；
      ② 节点 N 的 children = N 的明细表行（code + spec 作为子件标识）；
      ③ 根节点 = 没有出现在任何他人明细表里的节点；
      ④ 从根递归展开成树 —— **按出现次数展开**：借图件（FBSA2A24001-1 同时被
         FBSA2A24001 / -05 / -06 借用）在 3 个父下各出一棵，这是一张 BOM 该有的样子，
         不是去重合并。展开同时做环保护（seen），绝不死循环。

    层级与分类：
      level —— 从 0 开始按真实嵌套深度算（不是按图号里 '-' 的个数）；
      category —— 客观分类：工序件 / 标准件 / 部件（含装配结构）。
      ⚠ 与旧版的差别：**不标「产品」身份**。第一层可能是项目也可能是产品，
        身份由调用方决定，这里只给层级数字 + 分类。

    返回 {"roots": [树节点...], "flat": [扁平出现行...], "node_count": n}
    """
    # ★ 2026-10-29（补图号带来的连带风险，必须先堵）：**全批都没有明细行 → 本树不适用**。
    #   模型层级的定义是「父子关系取自明细表」；一张明细行都没有的图（门单/柜单只有三视图），
    #   即使每个产品都被补了图号（cad_drawing_no），这里也只能长出 4 个**光杆根节点**。
    #   而 biz_pdf_pipeline 的闸门只看 `model_tree.node_count` 是否为真（:519）——
    #   非 0 就走 cad_model_bom 主路径、**不进** ②d 多产品兜底 → 那 4 个光杆根产出 0 部件
    #   → 整张图部件全丢、装配示意图直接消失（2026-10-27 实测踩过的同一个坑）。
    #   旧行为下这些产品图号是空的，`if not no: continue` 恰好让 node_count=0；
    #   补图号后那层"意外保护"没了，就在这里显式声明：**无明细行 = 无模型层级**。
    if products and not any(int(p.get("row_count") or 0) > 0 for p in products):
        return {"roots": [], "flat": [], "node_count": 0}
    # ---------- ① 图号 → 节点模板 ----------
    tpl, order = {}, []
    for p in products or []:
        # ★ 2026-10-29：与 build_product_tree 同口径 —— 被判「非产品」的图框（部件图/
        #   下料图/纯大样图，只在**全批无明细栏**时才被打标）不参与模型层级。
        #   否则它一个空 rows 的节点就能让 node_count 变非 0，把下游整批产品
        #   吸进 cad_model_bom 路径 → 真实产品全消失（biz_pdf_pipeline 的闸门看 node_count）。
        if p.get("_not_product"):
            continue
        no = str(p.get("drawing_no") or "").strip()
        if not no:
            continue
        n = tpl.get(no)
        if n is None:
            n = {"drawing_no": no,
                 "name": str(p.get("name") or ""),
                 "material": str(p.get("material") or ""),
                 "scale": str(p.get("scale") or ""),
                 "version": str(p.get("version") or ""),
                 "process_route": str(p.get("process_route") or ""),
                 "surface_treatment": str(p.get("surface_treatment") or ""),
                 "rows": [], "dims": [], "texts": [], "sheets": 0,
                 "outline": None, "thickness_mm": None}
            tpl[no] = n
            order.append(no)
        n["rows"].extend(p.get("rows") or [])
        n["dims"].extend(p.get("dims") or [])
        n["texts"].extend(p.get("texts") or [])
        n["sheets"] += 1
        if n.get("outline") is None and p.get("outline"):
            n["outline"] = p["outline"]
        if n.get("thickness_mm") is None and p.get("thickness_mm") is not None:
            n["thickness_mm"] = p["thickness_mm"]
    if not tpl:
        return {"roots": [], "flat": [], "node_count": 0}

    def _row_key(r):
        code = str(r.get("code") or r.get("drawing_no") or r.get("name") or "").strip()
        spec = str(r.get("spec") or r.get("规格") or "").strip()
        return code, spec

    def _qty_of(r):
        v = r.get("qty") if r.get("qty") not in (None, "") else r.get("count")
        try:
            return int(float(str(v).strip() or 1))
        except Exception:
            return 1

    # ---------- ② ③ 被引用集合 → 根 ----------
    referenced = set()
    for no in order:
        for r in tpl[no]["rows"]:
            c, _s = _row_key(r)
            if c:
                referenced.add(c)
    roots = [no for no in order if no not in referenced]

    # ---------- ④ 递归展开 ----------
    flat = []

    def _expand(no, spec, qty, remark, seq, parent_key, parent_no, depth, seen, row=None):
        t = tpl.get(no)
        row = row or {}
        is_proc = bool(_DRAW_SUFFIX_RE.search(no or ""))
        is_std = bool(_STD_NO_RE.match(no or "")) if no else False
        borrowed = ("借" in str(remark or ""))
        key = (no or "?") + ("@" + spec if spec else "")
        if parent_key:
            key = parent_key + "/" + key
        node = {
            "key": key,
            "drawing_no": no or "",
            "parent_key": parent_key or "",
            "parent_no": parent_no or "",
            # 名称/材质：优先取该图号自己图框的标题栏；没有独立图框的子件（标准件、
            # 借图件、只出现在明细表里的件）退到**明细行**上填的值 —— 不补的话
            # 名称会退化成图号（实测「圆棒」「橡胶垫片1」「内六角沉头螺钉」全变成图号）。
            "name": str((t or {}).get("name") or row.get("name") or ""),
            "material": str((t or {}).get("material") or row.get("material") or ""),
            "spec": spec or str(row.get("spec") or ""),
            "qty": qty or 1,
            "remark": str(remark or ""),
            "seq": str(seq or ""),
            # ★ 2026-11-27（BTT1174 实测）：明细表「成品用料」列已写自製/外購，
            #   旧模型树只带 material/qty，把上封口鐵片(自製)也按 has_drawing 判成外购。
            "make_type": str(row.get("make_type") or ""),
            "material_code": str(row.get("material_code") or ""),
            # ★ 2026-12-04（用户实报「料别标签没显示到 BOM 树名称后」）：
            #   标签在明细行上，旧模型树只搬 material/qty → cad_model_bom 的
            #   n.get("material_tag") 恒空。这里原样带走，统一归一到 R料/S料。
            "material_tag": normalize_material_tag(
                (t or {}).get("material_tag") or row.get("material_tag")),
            # ★ 2026-12-01（用户实报「材料用量没有取到明细栏」）：型号树节点必须把
            #   明细行「成品用料」解析出的下料长度带下去；否则 cad_model_bom 只能
            #   拿到 20x40 截面，材料行被算成 0.0008 m²，明细栏 2022 mm 直接丢。
            "cut_length": row.get("cut_length"),
            "cut_length_raw": row.get("cut_length_raw"),
            "level": depth,
            "has_drawing": t is not None,
            "is_process": is_proc,
            "is_standard": is_std,
            "borrowed": borrowed,
            "outline": (t or {}).get("outline"),
            "thickness_mm": (t or {}).get("thickness_mm"),
            "dims": list((t or {}).get("dims") or []),
            "texts": list((t or {}).get("texts") or []),
            "surface_treatment": str((t or {}).get("surface_treatment") or ""),
            "process_route": str((t or {}).get("process_route") or ""),
            "children": [],
        }
        flat.append(node)
        if t and depth < max_depth and no not in seen:
            for r in t["rows"]:
                c, s = _row_key(r)
                if not c or c == no:            # 自引用 → 跳过（防死循环）
                    continue
                # ★ 2026-11-27（BTT1174 实测）：明细表「序號」列是 1/2/3…，
                #   不是图号。旧版直接拿它当子节点 drawing_no → 每个子装配下都有
                #   1/2/3，cad_model_bom 再写成 part_no=3，跨表撞号、材料挂错宿主，
                #   树里出现「拉帽(3)」和 `床板橫管#1` 这类幽灵节点。
                #   序号只在本父件内有意义 → 合成「父图号-序号」，仍保留原序号 _seq。
                if re.match(r"^\d{1,3}$", c):
                    c = "%s-%s" % (no, c)
                node["children"].append(
                    _expand(c, s, _qty_of(r), r.get("remark"), r.get("_seq"),
                            key, no, depth + 1, seen | {no}, row=r))
        return node

    tree = [_expand(no, "", 1, "", "", "", "", 0, frozenset()) for no in roots]

    # ---------- 分类（客观规则，不标「产品」身份）----------
    def _cat(n):
        if n["is_process"]:
            return "工序件"
        if n["is_standard"]:
            return "标准件"
        if [c for c in n["children"] if not c["is_process"]]:
            return "部件"          # 有非工序子件 → 装配件
        return "部件"

    def _mark(n):
        n["category"] = _cat(n)
        for c in n["children"]:
            _mark(c)
    for r in tree:
        _mark(r)
    return {"roots": tree, "flat": flat, "node_count": len(flat),
            "template_count": len(tpl), "project_name": project_name or ""}


def _product_key_of(drawing_no):
    """把图号归到所属「产品」分组键：去工艺后缀(-Q/-ZK/-B/-D)后取首段前缀。

    FBSA2A24001-3-2 / FBSA2A24001-3 / FBSA2A24001-1-Q 都归到 FBSA2A24001 这个产品。
    无图号 → 空串（前端回退成「未命名图框」分组）。
    """
    no = (drawing_no or "").strip()
    if not no:
        return ""
    base = _DRAW_SUFFIX_RE.sub("", no)
    head = base.split("-")[0].strip()
    return head or base


def list_frame_candidates(dxf_path, min_w=_FRAME_MIN_W, min_h=_FRAME_MIN_H, ai_cfg=None):
    """列出自动判定的图框候选（带标题栏身份 + 明细行数 + 产品分组），供前台勾选。

    一份 DWG = 一个**项目**，内含多张图纸（每个图框一张），图纸按图号前缀归到多个**产品**。
    这里给每张图框读出标题栏图号/名称（让人看得懂是哪张图、属于哪个产品），
    再按图号前缀把图框聚成「产品」分组，前台可整组勾选后再逐步解析里面的图纸。

    返回 dict：
      project  文件名（项目名）
      frames   [{i, name(块名), drawing_no, name_drawing(标题栏名称), material,
                 row_count(明细行数), product_key, product_name, x0..y1, width_mm, height_mm}]
      groups   [{product_key, product_name, count, frame_indices}]
    """
    empty = {"project": "", "frames": [], "groups": [], "zones": []}
    if not dxf_path or not os.path.exists(dxf_path):
        return empty
    # ★ 2026-10-12 修复（界面「检测图框」永远为空的真凶）：
    #   /api/cad/frames 把**用户上传的原始 .dwg** 原样传进来，而 ezdxf 只认 DXF，
    #   旧代码 `ezdxf.readfile(.dwg)` 抛异常 → 被吞 → 返回 empty →
    #   前台显示「未检出图框（文件可能不含标准图框块）」。实测同一份图：
    #     .dwg → 0 框 / 0 组；转出的 .dxf → 40 框 / 13 个产品。
    #   这里统一走 resolve_dxf()，DWG 自动转 DXF（带缓存），DXF 原样放行。
    _doc_path = resolve_dxf(dxf_path)
    if not _doc_path:
        return empty
    try:
        import ezdxf
        from ezdxf import bbox as _ezbbox
        doc = ezdxf.readfile(_doc_path)
    except Exception:
        return empty

    # 一次 modelspace 遍历同时收集：图框块 + 带属性的属性块（标题栏/明细行）。
    # 不递归块定义（与 extract_block_attributes 同口径：标题栏是顶层 INSERT），
    # 这样比先 detect_frames 再遍历快一倍，且不会漏掉嵌套外的标题栏。
    frames, inserts = [], []
    # ★ 2026-10-29 作废框（矩形 + 对角斜线）：框里的旧图框只打标（f["void"]=True），
    #   不从前台列表删除 —— 图框序号口径必须与快扫/解析两路保持一致，少一个就错位。
    _CVF, _void_on, _vsegs = None, False, []
    try:
        from backend import cad_void_frames as _CVF
        _void_on = bool(_CVF.enabled())
    except Exception:                                        # noqa: BLE001
        _CVF, _void_on = None, False
    try:
        for e in doc.modelspace():
            if _void_on:
                _vs = _CVF.entity_segments(e)
                if _vs:
                    _vsegs.extend(_vs)
            if e.dxftype() != "INSERT":
                continue
            nm = str(e.dxf.name or "")
            fx0 = fy0 = fx1 = fy1 = w = h = None
            try:
                bb = _ezbbox.extents([e])
                if bb.has_data:
                    fx0, fy0 = float(bb.extmin.x), float(bb.extmin.y)
                    fx1, fy1 = float(bb.extmax.x), float(bb.extmax.y)
                    w, h = fx1 - fx0, fy1 - fy0
            except Exception:
                pass
            if nm and _FRAME_NAME_RE.search(nm) and _is_frame_block_size(w, h, min_w, min_h):
                frames.append({"name": nm, "x0": fx0, "y0": fy0, "x1": fx1, "y1": fy1,
                               "drawing_no": "", "name_drawing": "", "material": "",
                               "row_count": 0})
            if nm and not nm.startswith("*"):
                attribs = {}
                try:
                    for att in e.attribs:
                        tg = getattr(att.dxf, "tag", None)
                        tx = getattr(att.dxf, "text", None)
                        if tg:
                            attribs[str(tg)] = tx or ""
                except Exception:
                    pass
                if attribs:
                    try:
                        ix, iy = float(e.dxf.insert.x), float(e.dxf.insert.y)
                    except Exception:
                        ix = iy = None
                    inserts.append((nm, ix, iy, attribs))
    except Exception:
        pass

    # ★ 图框块为 0 → 先试「整张图纸块」（2026-10-29）：无图框块的图纸里，
    #   图纸往往就是一整张同名 INSERT 块（实测 WPDZ-2022-12.28整装图纸订单.dwg：
    #   12 个 sdada 块 = 6 个产品的 12 张图）。切法与解析链完全同源
    #   （backend/cad_sheet_frames），下标才能和 ②d 出产品一一对上。
    if not frames:
        _sb = _detect_frames_by_sheet_block(doc)
        for f in _sb:
            f.setdefault("drawing_no", "")
            f["name_drawing"] = str(f.get("title") or "")
            f.setdefault("material", "")
            f.setdefault("row_count", 0)
        frames = _sb

    # ★ 图框块为 0（手写/外单那类「线+文字」画的标题栏）→ 退回 ②e 文字栅格，
    #   把抽出的每张标题栏合成一个伪图框，前台照样能按「图纸」勾选。
    #   无 frames 时旧版直接返回空 → 界面显示「未检出图框」，用户根本没法选。
    if not frames:
        for i, sh in enumerate(extract_text_sheets(_doc_path, ai_cfg=ai_cfg)):
            ax, ay = (sh.get("anchor") or [0.0, 0.0])[:2]
            _no = str(sh.get("drawing_no") or "").strip()
            _nm = str(sh.get("name") or "").strip()
            # 伪图框范围：以标题栏锚点为中心给一个能框住本标题栏的范围，
            # 用于「点落在哪张图里」的归属判定，不参与几何量算。
            _r = 900.0
            frames.append({
                "name": "文字标题栏", "x0": ax - _r, "y0": ay - _r * 1.4,
                "x1": ax + _r, "y1": ay + _r * 0.6,
                "drawing_no": _no, "name_drawing": _nm,
                "material": str(sh.get("material") or "").strip(),
                "scale": str(sh.get("scale") or "").strip(),
                "client": str(sh.get("client") or "").strip(),
                "date": str(sh.get("date") or "").strip(),
                "row_count": 0, "_text_sheet": True})
        if frames:
            frames.sort(key=lambda f: (-f["y0"], f["x0"]))

    # 作废框内的图框 → 打标（前台可见、解析不出产品；不删以保持下标口径）
    if _void_on and _vsegs and frames:
        try:
            _vrects = _CVF.find_void_rects(_vsegs)
        except Exception:                                    # noqa: BLE001
            _vrects = []
        if _vrects:
            for f in frames:
                cx = (f.get("x0", 0) + f.get("x1", 0)) / 2.0
                cy = (f.get("y0", 0) + f.get("y1", 0)) / 2.0
                if _CVF.point_in_any((cx, cy), _vrects):
                    f["void"] = True

    # 把属性块按坐标归入「最小包含的图框」——标题栏身份与明细行都归到所在图纸
    for nm, ix, iy, attribs in inserts:
        i = _frame_index_of(frames, ix, iy)
        if i is None:
            continue
        fr = frames[i]
        if _is_titleblock(nm, attribs):
            for k, v in _titleblock_meta_from(nm, attribs).items():
                if k == "name":
                    if v and not fr.get("name_drawing"):
                        fr["name_drawing"] = v
                elif v and not fr.get(k):
                    fr[k] = v
        elif _is_mingxi_row(nm, attribs):
            fr["row_count"] = fr.get("row_count", 0) + 1

    frames.sort(key=lambda f: (f["x0"], f["y0"]))
    for i, f in enumerate(frames):
        f["i"] = i
        f["width_mm"] = round(f["x1"] - f["x0"], 1)
        f["height_mm"] = round(f["y1"] - f["y0"], 1)
        # 伪图框（文字标题栏）多数没有标准图号，改用「名称」当分组键，
        # 否则全落进空 key 的「未命名」组，前台一堆同名分组没法选。
        pk = _product_key_of(f.get("drawing_no") or "")
        if not pk and f.get("name_drawing"):
            pk = str(f["name_drawing"]).strip()
        f["product_key"] = pk
        f["product_name"] = pk    # 占位，下面用根图框名称回填

    # 按产品分组
    groups = {}
    for f in frames:
        pk = f["product_key"] or "__none__"
        g = groups.setdefault(pk, {"product_key": f["product_key"],
                                   "product_name": f["product_name"],
                                   "count": 0, "frame_indices": []})
        g["count"] += 1
        g["frame_indices"].append(f["i"])
    groups = list(groups.values())
    # 产品名用「图号 == 产品键」那张根图纸的标题栏名称回填（更可读）
    for g in groups:
        pk = g["product_key"]
        nm2 = pk
        for fi in g["frame_indices"]:
            ff = frames[fi]
            if ff.get("drawing_no") == pk and ff.get("name_drawing"):
                nm2 = ff["name_drawing"]
                break
            # 伪图框：产品键本就取自名称，直接用名称更可读
            if ff.get("_text_sheet") and ff.get("name_drawing"):
                nm2 = ff["name_drawing"]
                break
        g["product_name"] = nm2
    groups.sort(key=lambda g: (g["product_key"] or "￣"))

    # 项目名取**用户给的原始文件名**，不要取转换后的中间件名 ——
    # 否则 A项目图纸.dwg 会显示成「A项目图纸_lrdwg」，前台项目名看着像垃圾。
    stem = os.path.splitext(os.path.basename(dxf_path))[0]
    stem = re.sub(r"_(lrdwg|oda|conv)$", "", stem, flags=re.I)
    # ★ 大分区（detect_zones）：前台按分区勾选 = 只解析分区内的图纸；
    #   每张图同时打上 zone_index，供前台「分区勾选 ⇄ 图框勾选」联动。
    #   分区内没有标准图框（客户方案区）→ frame_indices 为空，解析时由 analyze 造虚拟图框。
    try:
        zones = detect_zones(_doc_path, doc=doc, frames=frames)
    except Exception:
        zones = []
    for f in frames:
        f["zone_index"] = None
    for z in zones:
        for fi in z["frame_indices"]:
            if 0 <= fi < len(frames):
                frames[fi]["zone_index"] = z["i"]
    return {"project": stem, "frames": frames, "groups": groups, "zones": zones}
