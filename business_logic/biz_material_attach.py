# -*- coding: utf-8 -*-
"""部件 ↔ 物料库：材质挂部件下 / 外购材料分离 / 部件用量取整 / 本体提升。

★ 2026-10-16e：把原本只活在 backend.engine_bom._attach_materials_to_parts 的
「材质归组」后处理抽成共用模块，让 cad 与 vlm/img（以及 genbom）走**同一份**
逻辑 —— 用户口径「所有模式漏了这一步」：vlm/img 以前从不做材质分离，导致
「自制部件下挂材质的外购材料」在 img 模式里不会出现。

设计：本模块只放**编排逻辑**（组合材质串拆分 → 基材/封边条 → 外购材料行挂部件下
→ 复合材质拆独立行 → 产出部件清单），它依赖的**引擎基元**
（_split_material_chain / _composite_material_segs / _material_segments_of /
_is_known_material / _ceil_int / _is_owner_body / _owner_name）仍留 backend.engine_bom
（biz_bom_tree_build 注释已说明：它们依赖 material_db / DENSITY_TABLE，属引擎层），
这里只 import 复用；_DUMMY_OWNERS / _real_owner / _is_bare_material_owner 取
business_logic.biz_bom_tree_build 的权威实现。

★ 2026-10-16e 新增规则（用户原话「外购件和自制产品级都不需要下挂材质」）：
  · 外购件：本就不参与 ①（make_type != 自制 直接跳），且 ② 只把它归并到已有
    基材宿主下，本身不新建材料行 —— 已经满足「外购件不需要下挂材质」。
  · 自制产品级（顶层、parent 为空/兜底桶名）：其 material 作为**产品节点自身材料**
    保留，不应被拆成挂在它下面的外购材料行（否则与 build_tree 的产品根重名、
    重复计价、出现两个一模一样的名字）。故 ① 与 ②b 对顶层自制件直接跳过拆挂。
"""
import math
import re

# ★ 2026-11-11 代码审查：改为从**真实定义处**导入，不再走 engine_bom 的 re-export。
#   引擎精简 import 段时曾把 _split_material_chain 等一起删掉 → 本模块 import 期
#   ImportError，24 个测试无法收集。基元的真源是 bom_master_data / bom_tree，
#   引擎自己也只是 re-export；直接连真源既少一层跳转，又不会因引擎门面调整而断链。
from backend.bom_master_data import (  # noqa: F401
    _split_material_chain,
    _split_base_finish,
    _composite_material_segs,
    _material_segments_of,
    _is_known_material,
)
from backend.bom_tree import (  # noqa: F401
    _ceil_int,
    _is_owner_body,
    _owner_name,
)
# 建树层权威实现
from business_logic.biz_bom_tree_build import (  # noqa: F401
    _DUMMY_OWNERS,
    _real_owner,
    _is_bare_material_owner,
)


def _is_product_level(p):
    """判定这一行是不是「产品级（顶层）」自制件。

    产品级 = parent 为空或兜底桶名（经 _DUMMY_OWNERS 清洗后）。产品级自制件**不**
    需要下挂材质：它的 material 就是产品节点自身材料，拆成挂其下的外购材料行会与
    build_tree 的产品根重名、重复计价。

    注意：cad 模式里部件（柜体/左门…）的 parent 由 _cad_infer_hierarchy 在材质归组
    **之前**填好，所以真实的部件不会被判成产品级；只有真正顶层的产品本体（parent=''）
    才会命中 —— 与 _drop_product_body 的口径一致。
    """
    pw = str(p.get("parent") or "").strip()
    return pw in _DUMMY_OWNERS


def _spec_identity(row):
    """Rotation is equivalent only when no grain/texture direction is declared."""
    raw = re.sub(r"\s+", "", str(row.get("spec") or "")).replace("×", "x").replace("*", "x").lower()
    if not raw:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?(?:x\d+(?:\.\d+)?){2}", raw):
        values = tuple(float(value) for value in raw.split("x"))
        if all(math.isfinite(value) and value > 0 for value in values):
            return values if any(row.get(field) for field in (
                "texture", "grain", "grain_dir", "grain_direction")) else tuple(sorted(values))
    return raw


def _find_material_row(parts, owner, material, body, spec=None):
    target = {**body, "spec": body.get("spec") if spec is None else spec}
    identity = _spec_identity(target)
    if identity is None:
        return None  # Missing geometry is not proof of duplicate material use.
    try:
        qty = float(body.get("qty", 1))
    except (TypeError, ValueError):
        return None
    host_key = str(body.get("node_key") or body.get("part_no") or owner)
    for row in parts:
        if row is body or row.get("make_type") != "外购" or _real_owner(row) != owner:
            continue
        if row.get("_host_key") and str(row["_host_key"]) != host_key:
            continue
        if str(row.get("material") or row.get("name") or "").strip() != material:
            continue
        # A grain constraint on either row makes orientation significant.
        constrained = any(target.get(field) or row.get(field)
                          for field in ("texture", "grain", "grain_dir", "grain_direction"))
        if constrained:
            other, wanted = _spec_identity({**row, "grain": "declared"}), _spec_identity({**target, "grain": "declared"})
        else:
            other, wanted = _spec_identity(row), identity
        if other != wanted:
            continue
        try:
            other_qty = float(row.get("qty", 1))
        except (TypeError, ValueError):
            continue
        if math.isfinite(qty) and qty > 0 and other_qty == qty:
            return row
    return None


def attach_materials_to_parts(parts, log=None):
    """vlmlist / cad / vlm / img 共用的后处理：把「材质」转换成挂在部件下的外购材料，
    并产出部件清单。

    用户口径（2026-10-08 确认）：
      「18mm刨花双面/M11暖白/4*8」→ 材料是「18mm刨花双面」，封边条是「M11暖白/4*8」，
      两者都是**外购材料**，要挂在部件下；板件自身 material 只留基材。
      且**复用物料清单里已有的行**（2.01.01.0502 / 0.8*21暖白），不新增行 —— 避免重复计价。
      「软包床靠」是**部件名称**（不是材料也不是子件），要建成树上的部件节点。
      部件用量必须是**整数**。

    返回 (parts, assemblies)。assemblies 不能省 —— 前端 index.html 的 buildBomTree()
    只认部件清单，返回 None 会让所有 parent 失效、材质平铺到根（2026-10-08 修）。

    做法：
      ① 板件 material → 基材，原串留 material_raw，parent → 所属部件
         （部件名 = 组合串里的成品/部件段去厚度前缀，没有则退到基材名）；
         顶层产品级自制件跳过（其 material 留作产品节点材料，不下挂）。
      ② 物料清单的板材行同样归一到基材，挂到同一个部件下；
      ③ 封边条靠板件的 edge 文本反查归属；
      ④ 按 parent 去重产出 assemblies，qty 向上取整（部件用量整数），携带部件主材料。
    """
    log = log if log is not None else []
    # 先把「未分类」这类兜底桶名清掉 —— 它不是部件，留着会让材料行挂进假节点、
    #   部件同时在假节点下和根层各出现一次（实测重复两行）。
    for p in parts or []:
        for k in ("parent", "source"):
            if str(p.get(k) or "").strip() in _DUMMY_OWNERS and p.get(k) not in (None, ""):
                p[k] = ""
    chains = [_split_material_chain(str(p.get("material") or p.get("name") or ""))
              for p in parts]
    # ① 板件：material 归一到基材，parent 指向「所属部件」
    #    部件名优先级：组合串里认出的成品/部件段（软包床靠） > 基材名（18mm刨花双面）
    base_owner, owner_mat, body_of = {}, {}, {}
    base_owners = {}
    self_owned = set()      # 自身提升为部件节点的行（不参与 base_owner 归组，避免抢挂别人的材料行）
    for i, p in enumerate(parts):
        if p.get("make_type") != "自制" or not p.get("material"):
            continue
        sp = chains[i]
        # 部件名优先用模型/界面已填的 parent（VLM/pdf·cad 模式由拆单层级决定，如 柜体/左门）；
        # 仅当 parent 为空，才回退由材质串推导（vlmlist 习惯：成品/部件段写在材质串里）。
        # —— 修复：以前无条件 p["parent"]=owner 会把模型填好的父件清空；
        #    钢件(Q235 等)材质串无成品/部件段 → _owner_name 退化为材质名 → parent 被设成「Q235」，
        #    结果挂到假的「Q235」部件下，落不到真实部件层。保留模型父件即落对位置。
        model_parent = _real_owner(p)          # 「未分类」不算父件
        # ★ 2026-10-16e：自制产品级（顶层、无 parent）不需要下挂材质 —— 其 material 留作
        #   产品节点自身材料，不拆成挂在它下面的外购材料行（否则与 build_tree 产品根重名、重复计价）。
        if not model_parent and _is_product_level(p):
            p["material_raw"] = sp["raw"]
            # ★ 2026-11-16（用户口径：解析不依赖 ERP 库，图面读到的都要出来）：
            #   拆不出基材时（sp["base"] 为空）旧版把 material 直接覆盖成空 →
            #   图面明明写了材质，输出却一片空白。回落原文，信息不丢。
            p["material"] = sp["base"] or sp["raw"]
            if sp["edge"]:
                p["edge_material"] = sp["edge"]
            if sp["asm"]:
                p["asm_name"] = sp["asm"]
            p["source"] = ""
            continue
        owner = model_parent or _owner_name(sp)
        # 裸材质名（316L / Q235 / PA6）不是部件 —— 拿它当 parent 会造出假部件节点，
        # 部件就落不到真实部件层了。仅在**模型没给父件**时才需要这条判断
        # （模型给了就以模型为准，那是拆单层级，比材质名可信）。
        if owner and not model_parent and _is_bare_material_owner(sp, owner):
            owner = ""
        # 2026-10-10 用户口径：「即使没算出来也要挂到部件下」——
        #   自制件（如阳角夹具/阳角支撑板）在图上就是最末一级，没有上层部件可挂，
        #   以前 owner 为空 → 材料只作为部件行的一列显示，树上**看不到归宿**。
        #   现在把它自身提升为部件节点（走 body_of 既有机制），材料行挂在它下面：
        #   「阳角夹具 → 316L」。算不出用量时那行就是 0 量 0 价 + 缺口报警，但不许不挂。
        if not owner and not model_parent and str(p.get("name") or "").strip():
            owner = str(p.get("name")).strip()
            self_owned.add(id(p))
        # 这行子件**本身就是该部件的本体行**（开料清单里子件名与部件名同名，如「软包床靠」）
        # → 记下来，后面把它提升成部件节点并从子件清单里移除，避免
        #   「部件 软包床靠 → 子件 软包床靠」的同名两层 + 板件与外购材质行重复计价。
        if owner and _is_owner_body(p, owner):
            body_of.setdefault(owner, p)
        p["material_raw"] = sp["raw"]
        p["material"] = sp["base"] or sp["raw"]    # 同口径：拆不出基材就回落原文
        if sp["edge"]:
            p["edge_material"] = sp["edge"]
        if sp["asm"]:
            p["asm_name"] = sp["asm"]
        if not model_parent:
            # 仅在模型未提供父件时，才用材质派生 owner 覆盖（保留 vlmlist 旧语义）
            p["parent"] = owner
        p["source"] = owner
        # 自身提升出来的节点不参与「基材 → 部件」归组：
        #   否则 base_owner["316L"]="阳角夹具" 会把别处的 316L 材料行也抢挂到它下面
        #   （材质名与部件名本就不同名，不能按材质反查宿主）。
        if id(p) not in self_owned:
            base_owner.setdefault(sp["base"], owner)
            base_owners.setdefault(sp["base"], set()).add(owner)
        owner_mat.setdefault(owner, sp["base"])

    # ---- ①b 本体行识别（结构性，与材质无关）----
    # 一行子件若**没有任何子件特征**（无几何/无规格/无材质）、名字又**被别人当 parent 用**
    # （即它下面确实还挂着子件），它就是那个部件的「本体行」→ 提升为部件节点、从部件表移除。
    #
    # ★ 为什么要独立于材质：① 只在「自制且有材质」时才记 body_of，而很多图纸
    #   （实测混油柜 TS24-C-牛仔蓝：**整张图没有任何材质标注**）→ body_of 全空 →
    #   ①「柜体/门板组件/抽屉组件/五金配件」既是子件行、名字又是部件名 →
    #      树上出现「柜体(柜体)」这种同名重复行；
    #   ② 部件用量退到「子件最大 qty」（柜体=3、抽屉组件=2），正确值应为 1；
    #   ③ 部件 parent 丢失 → 子部件平铺在产品层，而不是嵌在总装之下。
    # 判据只用**结构性**信号，绝不猜：容器行 = 无几何 + 无规格 + 无材质；
    # 同名多行时一律不提升（分不清谁是本体，宁可留重复行也不误删真部件）。
    _parent_names = set()
    for p in parts or []:
        _pw = str(p.get("parent") or "").strip()
        if _pw and _pw not in _DUMMY_OWNERS:
            _parent_names.add(_pw)
    if _parent_names:
        _rows_by_name = {}
        for p in parts or []:
            _nm = str(p.get("name") or "").strip()
            if _nm:
                _rows_by_name.setdefault(_nm, []).append(p)
        for _nm, _rows in _rows_by_name.items():
            if not _nm or _nm in body_of or _nm not in _parent_names:
                continue
            _cands = [r for r in _rows
                      if str(r.get("parent") or "").strip()
                      and str(r.get("parent") or "").strip() != _nm
                      and not (r.get("geom") or r.get("bbox") or r.get("shape")
                               or r.get("geom_volume_mm3"))
                      and not str(r.get("spec") or "").strip()
                      and not str(r.get("material") or "").strip()]
            if len(_cands) != 1:
                continue
            body_of.setdefault(_nm, _cands[0])

    n_mat = n_edge = 0
    # ② 外购材料行归组
    #    必须 enumerate 取自己的 chain —— 写成 `for p in parts: ... chains[i]`
    #    会漏出上一次循环的 i，所有外购行都复用同一个拆分结果（板材行因此挂不上部件）。
    for i, p in enumerate(parts):
        if p.get("make_type") == "自制":
            continue
        # 图纸/人工已给归属时不能按材质抢挂到第一块同材质板件下。
        # 多块板都用 M11 暖白是正常的，材料名不是宿主身份。
        if _real_owner(p) or p.get("_host_key"):
            continue
        sp = chains[i]
        if (len(base_owners.get(sp["base"], ())) == 1
                and sp["base"] in base_owner and sp["base"] != str(p.get("name") or "")):
            # 板材行：归一到基材，挂到该基材所属的部件下（复用原行，不新增）
            owner = base_owner[sp["base"]]
            p["material_raw"] = sp["raw"]
            p["material"] = sp["base"]
            p["parent"] = owner
            p["source"] = owner
            owner_mat.setdefault(owner, sp["base"])
            n_mat += 1
            continue
        # ③ 封边/辅料：看哪组板件的 edge 提到了它
        #    两档匹配：先试全名（0.8*21暖白），再退到规格段（0.8*21）——
        #    开料清单上常写成「两短封0.8*18呆滞边」，名字里的色号对不上，只有规格对得上。
        key = str(p.get("name") or "").strip() or str(p.get("spec") or "").strip()
        if not key:
            continue
        _m = re.search(r"\d+(?:\.\d+)?\s*\*\s*\d+(?:\.\d+)?", key)
        cands = [key] + ([_m.group(0)] if _m else [])
        for b in parts:
            if b.get("make_type") != "自制":
                continue
            if any(c in str(b.get("edge") or "") for c in cands):
                if b.get("parent") and b["parent"] != str(p.get("name") or ""):
                    p["parent"] = b["parent"]
                    p["source"] = b["parent"]
                    n_edge += 1
                break

    # ②b 非板材的复合材质串（如 PA6/Q235）→ 拆成多条独立外购材料行
    #    用户口径（2026-10-10）：复合串必须拆成独立材料行，不能整串当一个材质。
    #    放置位置必须在 ④ 之前：新行要参与后面的 parent 收集与部件清单产出，
    #    否则它们会因为 parent 不在 assemblies 里而被界面平铺到根。
    n_comp, comp_rows = 0, []
    for _p in parts:
        # ★ 2026-10-16e：顶层产品级自制件不拆复合材质为外挂材料行（同 ① 口径，
        #   否则材料行 parent='' 平铺到产品根、与产品节点重名/重复计价）。
        if _is_product_level(_p) and _p.get("make_type") == "自制":
            continue
        _mat = str(_p.get("material") or "").strip()
        # ★ 2026-11-20（用户实报「南洋金檀木胡桃色没看到怎么来的」）：
        #   `水曲柳/南洋金檀木胡桃色`、`实木(水曲柳/南洋金檀木胡桃色)` 不是两种基材，
        #   后段是色号/饰面。旧逻辑按 `/` 拆成第二条外购材料行（还会截断括号成
        #   `南洋金檀木胡桃色)`），造成重复计价。这里改为：基材留 material，
        #   色号进 texture，并在 remark 写明来源，不建第二材料行。
        _bf = _split_base_finish(_mat)
        if _bf:
            _base, _finish = _bf
            _p["material_raw"] = _mat
            _p["material"] = _base
            _old_tex = str(_p.get("texture") or "").strip()
            _p["texture"] = (_old_tex + "/" + _finish) if _old_tex and _finish not in _old_tex else (_old_tex or _finish)
            _note = "材质来源：图面写「%s」→ 基材 %s，饰面/色号 %s（不单列材料行）" % (_mat, _base, _finish)
            _p["material_note"] = _note
            _rm = str(_p.get("remark") or "").strip()
            if _note not in _rm:
                _p["remark"] = (_rm + "；" + _note) if _rm else _note
            continue
        _segs = _composite_material_segs(_mat)
        if not _segs:
            continue
        _p["material_raw"] = _mat
        _p["material"] = _segs[0]            # 部件自身保留第一段为主材料
        # 其余各段各自成为一条独立外购材料行，挂在**同一个上层部件**下。
        # 不挂到子件自身名下：挂子件名需要把它提升成 assembly，会与子件行重名、重复计价。
        _owner = _real_owner(_p)
        # 没上层部件可挂时，把该子件自身提升为部件节点（与 ① 同一套机制），
        #   材料行挂在它下面 —— 否则拆分出来的材料行会平铺到产品根上，
        #   又变成「材质没挂到部件下」。材质名与子件名本就不同名，各占一行。
        if not _owner and str(_p.get("name") or "").strip():
            _owner = str(_p.get("name")).strip()
            body_of.setdefault(_owner, _p)
        _p["_comp_segs_built"] = list(_segs[1:])   # 已建过行的段，②c 不再重复建
        # 多材料复合（316L+Q235B / 316L/Q235B）时各段是**同一件本体的不同材料层**，
        #   共用同一个外形规格，几何量算才量得出来；封边/辅料类的段不共享（按长度计价）。
        _share_spec = all(_is_known_material(s) for s in _segs)
        for _s in _segs[1:]:
            if _find_material_row(parts + comp_rows, _owner, _s, _p,
                                  spec=str(_p.get("spec") or "") if _share_spec else "") is not None:
                continue
            comp_rows.append({
                "part_no": _s,
                "name": _s,
                "spec": str(_p.get("spec") or "") if _share_spec else "",
                "material": _s,
                "qty": _p.get("qty", 1),
                "unit": _p.get("unit", "") or "",
                "make_type": "外购",
                "category": "材料",
                "parent": _owner,
                "source": _owner,
                "processes": [],
                "procs": [],
                "features": [],
                "remark": "",
                "edge": "",
                "texture": "",
                "_split_from": str(_p.get("part_no") or _p.get("name") or ""),
            })
        n_comp += 1
    if comp_rows:
        parts = parts + comp_rows
        log.append(f"[归组] {n_comp} 行的复合材质串按 / 拆成独立外购材料行，"
                   f"新增 {len(comp_rows)} 条："
                   f"{'、'.join(dict.fromkeys(r['name'] for r in comp_rows))}"
                   f"（原串留 material_raw，未再整串参与计价）")

    # ②c 自制件的材料行挂到「自己提升出来的部件节点」下
    #    用户口径（2026-10-10）：即使用量算不出来，材料也必须挂在部件下、树上能看到归宿。
    #    ★ 材质名与部件名本就不同名（316L ≠ 阳角夹具），各占一行、各留自己的编码：
    #      材料行 name/part_no = 材质名，parent = 部件名；部件节点仍保留自己的图号。
    #    材料行继承部件的规格 —— 几何量算要用它算体积（算不出就 0 量 0 价 + 缺口报警）。
    self_mat_rows = []
    for _owner, _body in (body_of or {}).items():
        _built = set(_body.get("_comp_segs_built") or [])   # ②b 已建的段，防重复计价
        for _m in _material_segments_of(_body):
            if _m in _built:
                continue
            # 已有下挂材料时复用原行；只认同宿主、同材质、同规格和同数量。
            # 不删除图纸原行，也不合并不同板件或不同规格的同名材料。
            _existing = _find_material_row(parts + self_mat_rows, _owner, _m, _body)
            if _existing is not None:
                _existing["category"] = "材料"
                if not _existing.get("_mat_of"):
                    _existing["_mat_of"] = str(_body.get("part_no") or _owner)
                if not _existing.get("_host_key"):
                    _existing["_host_key"] = str(_body.get("node_key") or _body.get("part_no") or _owner)
                if _body.get("_ai_image_bom"):
                    _existing["_ai_image_bom"] = True
                    _existing.setdefault("ai_dims", _body.get("ai_dims"))
                continue
            _new_mat = {
                "part_no": _m,                       # 材料行编码 = 材质名（与部件图号互不混淆）
                "name": _m,
                "spec": str(_body.get("spec") or ""),
                "material": _m,
                "qty": _body.get("qty", 1),
                "unit": _body.get("unit", "") or "kg",
                "make_type": "外购",
                "category": "材料",
                "parent": _owner,
                "source": _owner,
                "processes": [],
                "procs": [],
                "features": [],
                "remark": "材料行（挂所属部件下）",
                "edge": "",
                "texture": "",
                "_mat_of": str(_body.get("part_no") or _body.get("name") or ""),
            }
            if _body.get("_ai_image_bom"):
                _new_mat["_ai_image_bom"] = True
                _new_mat["ai_dims"] = _body.get("ai_dims")
            self_mat_rows.append(_new_mat)
    if self_mat_rows:
        parts = parts + self_mat_rows
        log.append(f"[归组] {len(self_mat_rows)} 条材料行挂到自制件节点下："
                   + "；".join(f"{r['parent']} → {r['name']}" for r in self_mat_rows)
                   + "（材质名与部件名各占一行，用量算不出时该行为 0 量 0 价并报警）")

    # ★ 2026-11-20（用户口径「同块板下面不能有重复派生材料，上级得挂对」）：
    #   ① 色号/饰面行并回宿主 texture（`南洋金檀木胡桃色` 这类本来就不是外购材料）；
    #   ② 同一宿主同一材质的重复材料行合并（保留带 _mat_of 的那条，spec/数量以宿主为准）；
    #   ③ 所有材料行的 parent 改写成**宿主的正式件号**（旧名带「-590×450×18(待补)」会让
    #      前端按名字找不到上级，材料就平铺到产品根或错挂到图号下）。
    parts = _merge_finish_rows(parts, log)
    parts = _dedupe_material_rows(parts, log)

    # ④ 产出部件清单 —— 这一步是界面能不能看到层级的关键。
    #    前端 index.html 的 buildBomTree() 只把 curAsms(部件清单) 放进 byName，
    #    部件的 parent 必须在里面找得到同名宿主，否则一律平铺到根。
    #    以前这里返回 None → curAsms 为空 → 「材质挂不到部件下」。
    order, seen = [], set()
    for p in parts:
        ow = str(p.get("parent") or "").strip()
        if ow and ow not in seen:
            seen.add(ow)
            order.append(ow)
    qty_of = {}
    for p in parts:
        if p.get("make_type") != "自制" or not p.get("parent"):
            continue
        try:
            q = float(p.get("qty") or 1)
        except (TypeError, ValueError):
            q = 1.0
        if p["parent"] not in qty_of or q > qty_of[p["parent"]]:
            qty_of[p["parent"]] = q
    assemblies = []
    for ow in order:
        body = body_of.get(ow)
        # ★ 2026-10-23 部件继承本体行的父件（柜体 → 二层次卧床头柜）：
        #   部件的层级来自拆单层级（本体行挂在谁下面），不是自己编的。
        #   以前这里恒写死 "" → 部件全部平铺在产品层，子部件与总装脱节。
        #   只在父件确实是个真实部件（出现在 order 里）时才继承，避免造出孤儿层级。
        _bp = str((body or {}).get("parent") or "").strip()
        _asm_parent = _bp if (_bp and _bp != ow and _bp in seen) else ""
        a = {
            "name": ow,
            # part_no **绝不能留空**：group_parts_by_assembly 会把「在 assemblies 里但
            # part_no 为空」的装配结构当成无图号占位符直接删掉，其子件随之被并入「未分类」
            # （4259-4261 行）——表现就是材质挂不到部件下。这里用部件名自身撑住。
            "part_no": ow,
            # 部件用量必须是整数（用户口径）：装配件没有 1.2 个的说法，向上取整保底 1。
            # 材料/部件行仍保留小数用量（1.2 张板材、33.65 米封边条是真用量）。
            # ★ 本体行有 qty 时取**本体行自己的用量**（柜体=1），不再退到「子件最大 qty」
            #   （活层 ×3 → 柜体 3、抽屉侧板 ×2 → 抽屉组件 2，那不是部件用量）。
            "qty": _ceil_int((body or {}).get("qty") or qty_of.get(ow, 1.0)),
            "parent": _asm_parent,
            "processes": [],
            "material": owner_mat.get(ow, ""),   # 部件材质 = 主材料（外购原材料）
            # 备注右侧独立料别列（S料/R料）：本体行提升为部件节点时随行保留
            "material_tag": str((body or {}).get("material_tag") or "").strip(),
        }
        # ⑤ 本体行提升为部件：把这一行自带的规格/工序/备注并到部件节点上，
        #    它不再作为子件出现（否则「部件 软包床靠 → 子件 软包床靠」重复两层）。
        if body is not None:
            for k in ("spec", "unit", "remark", "edge", "material_raw", "edge_material"):
                if body.get(k):
                    a[k] = body[k]
            # 工序**并入**而不是覆盖：部件节点上可能已有工序（AI 逐帧补全 / 工艺模板），
            #   覆盖掉会把那些工序抹掉。
            for _k in ("processes", "procs"):
                _cur = list(a.get(_k) or [])
                for _x in (body.get(_k) or []):
                    if _x not in _cur:
                        _cur.append(_x)
                a[_k] = _cur
            a["make_type"] = body.get("make_type") or "自制"
            # 部件节点必须保留**自己的图号**（如 FHLBS17A260414027A-2）：
            #   材质名与部件名本就不同名，部件不是材料，不能拿材质名/节点名当它的编码。
            if body.get("part_no"):
                a["part_no"] = str(body["part_no"]).strip()
        assemblies.append(a)
    # 移除本体行（放在归组与封边反查之后 —— 封边反查要用它的 edge 文本）
    if body_of:
        _ids = {id(p) for p in body_of.values()}
        parts = [p for p in parts if id(p) not in _ids]
        log.append(f"[归组] {len(body_of)} 行部件本体提升为部件节点并移出部件表："
                   f"{'、'.join(body_of.keys())}（避免同名两层 + 与外购材质行重复计价）")
    if n_mat:
        log.append(f"[归组] {n_mat} 个板材行按基材归一并挂到所属部件下"
                   f"（复用物料清单原行，不新增）")
    if n_edge:
        log.append(f"[归组] {n_edge} 个封边/辅料行按板件封边描述反查，挂到对应部件下")
    if assemblies:
        log.append(f"[归组] 生成 {len(assemblies)} 个部件节点："
                   f"{'、'.join(a['name'] for a in assemblies)}"
                   f"（部件用量已取整）")
    return parts, assemblies

_FINISH_ROW_RE = re.compile(
    r"(色$|色号|木纹|饰面|贴面|油漆|喷漆|喷塑|烤漆|电镀|拉丝|阳极|"
    r"哑光|亚光|亮光|开放漆|封闭漆|三聚氰胺|防火板|耐磨层)")


def _material_host_of(row, parts):
    """材料行的宿主：优先 _mat_of / _split_from，其次 parent；返回宿主 part_no。"""
    host_ref = str(row.get("_mat_of") or row.get("_split_from") or "").strip()
    cands = [host_ref, str(row.get("parent") or "").strip()] if host_ref else [str(row.get("parent") or "").strip()]
    for ref in cands:
        if not ref:
            continue
        for p in parts:
            if p is row:
                continue
            no = str(p.get("part_no") or "").strip()
            nm = str(p.get("name") or "").strip()
            if ref in (no, nm) or ref == str(p.get("node_key") or ""):
                return p
        # 也用「去掉 -M1 后缀」的引用匹配（旧数据里 parent 可能写成宿主旧名）
        base = re.sub(r"-M\d+#?\d*$", "", ref).strip()
        for p in parts:
            if p is row:
                continue
            no = str(p.get("part_no") or "").strip()
            nm = str(p.get("name") or "").strip()
            if base and base in (no, nm):
                return p
        # 旧数据里 parent 常写成「宿主名-590×450×18(待补)」这种带旧尺寸的长名：
        # 只要 ref 以某个宿主的正式名开头、后面紧跟 - ( × 等分隔符，就认它。
        for p in parts:
            if p is row:
                continue
            nm = str(p.get("name") or "").strip()
            if len(nm) >= 2 and ref.startswith(nm) and ref[len(nm):len(nm) + 1] in ("-", "(", "（", "—"):
                return p
    return None


def _merge_finish_rows(parts, log=None):
    """色号/饰面材料行并回宿主 texture，不单独占材料行（幂等）。"""
    keep, removed = [], 0
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        nm = str(p.get("name") or "").strip().rstrip(")")
        mt = str(p.get("material") or "").strip().rstrip(")")
        is_mat_row = (str(p.get("category") or "") == "材料"
                      or str(p.get("make_type") or "") == "外购" and p.get("_split_from"))
        if is_mat_row and (_FINISH_ROW_RE.search(nm) or _FINISH_ROW_RE.search(mt)) \
                and "金属" not in nm and len(nm) <= 24:
            host = _material_host_of(p, parts)
            if host is not None:
                tex = nm or mt
                old = str(host.get("texture") or "").strip().strip("↑→←↓/ ")
                if tex and tex not in old:
                    host["texture"] = (old + "/" + tex) if old else tex
                note = ("图面材质说明中的色号「%s」已并入宿主饰面，不再单列材料行"
                        "（来源：%s）" % (tex, str(p.get("_split_from") or p.get("parent") or "")[:30]))
                rm = str(host.get("remark") or "").strip()
                if note not in rm:
                    host["remark"] = (rm + "；" + note) if rm else note
                removed += 1
                if log is not None:
                    log.append("[归组] 饰面/色号行并回宿主：%s → %s.texture=%s"
                               % (p.get("part_no"), host.get("part_no"), tex))
                continue
        keep.append(p)
    if removed and log is not None:
        log.append(f"[归组] {removed} 条色号/饰面材料行并入宿主 texture（不计外购材料）")
    return keep


def _dedupe_material_rows(parts, log=None):
    """同一宿主 + 同一材质的重复材料行合并；parent 统一改写为宿主正式件号。"""
    hosts = {}
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        no = str(p.get("part_no") or "").strip()
        nm = str(p.get("name") or "").strip()
        if no:
            hosts[no] = p
        if nm and nm not in hosts:
            hosts[nm] = p
    keep, merged = [], 0
    seen = {}
    used_no = set()
    for p in parts or []:
        if isinstance(p, dict) and not (str(p.get("category") or "") == "材料" or p.get("_mat_of") or p.get("_split_from")):
            _n = str(p.get("part_no") or "").strip()
            if _n:
                used_no.add(_n)
    seq_by_host = {}
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        if not (str(p.get("category") or "") == "材料" or p.get("_mat_of") or p.get("_split_from")):
            keep.append(p)
            continue
        host = _material_host_of(p, parts)
        mat = str(p.get("material") or p.get("name") or "").strip().rstrip(")")
        if host is not None:
            key = (str(host.get("part_no") or host.get("name") or ""), mat)
            p["parent"] = str(host.get("part_no") or host.get("name") or "")
            p["_mat_of"] = p["parent"]
            p["_host_key"] = str(host.get("node_key") or host.get("part_no") or host.get("name") or "")
            # 材料行规格必须跟宿主一致（宿主已由图层/标注确定性回填时），
            # 否则界面出现「底板 560×待补×待补 / 材料 560×待补×20」两套数字。
            _hs = str(host.get("spec") or "").strip()
            if _hs and str(host.get("spec_source") or "") in ("board_geometry", "product_three_view"):
                p["spec"] = _hs
            if key in seen:
                keep_row = seen[key]
                # 数量/规格以宿主为准；重复行不累加（同一块板同一材质只有一份用料）
                if str(keep_row.get("spec") or "").strip() and not str(p.get("spec") or "").strip():
                    p["spec"] = keep_row["spec"]
                merged += 1
                if log is not None:
                    log.append("[归组] 合并同宿主同材质重复行：%s + %s（宿主 %s / %s）"
                               % (keep_row.get("part_no"), p.get("part_no"),
                                  host.get("part_no"), mat))
                continue
            seen[key] = p
            # 材料行件号重编成「宿主正式件号-Mn」：旧件号里夹着 AI 假尺寸
            # （底板-600×450×18(待补)-M1），界面图号列会一直显示错数字。
            _base = str(host.get("part_no") or host.get("name") or "").strip()
            if _base:
                _n = seq_by_host.get(_base, 0) + 1
                _cand = "%s-M%d" % (_base, _n)
                while _cand in used_no:
                    _n += 1
                    _cand = "%s-M%d" % (_base, _n)
                seq_by_host[_base] = _n
                p["part_no"] = _cand
                used_no.add(_cand)
        keep.append(p)
    if merged and log is not None:
        log.append(f"[归组] {merged} 条同宿主同材质重复材料行已合并（上级=宿主正式件号）")
    return keep
