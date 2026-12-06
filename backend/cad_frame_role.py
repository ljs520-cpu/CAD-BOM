# -*- coding: utf-8 -*-
"""图框角色判定 —— **没有明细栏时，判断这张图框是不是「产品总装图」**。

★ 为什么需要这一层（2026-10-29 实测立论：无锡26040271 建发青江悦府 2-2-102 混油门单）
------------------------------------------------
「一张图框 = 一个产品」这条硬约束，过去只在**有明细栏**时才站得住：明细栏（子件清单）
本身就是「这张图在描述一个可装配的产品」的权威证据。

但门单/柜单这类**深化图纸根本没有明细栏** —— 实测这份 4 张图框的门单：
    图框块 = 最新图框4.19（图森标准框），标题栏只有 订单号/工程名称/产品名称/图号(空)，
    rows = 0（一张明细表都没有），部件信息全靠图面（立面图 + 横剖图 + 竖剖图 + 散标注）。

于是出现两类错误，都在这份图上真实发生过：
  ① **产品名全丢**：标题栏「产品名称：」的值写在标签**正下方**（竖排），旧版标题栏配对
     只认「标签在左、值在右、同行」→ 4 个 name 全空 → 上层只能退化成「第1套 / 第4套」，
     用户看到的就是「实际是 4 个总装产品图，解析出来的名字是错的」。
  ② **产品身份全靠猜**：没有明细栏就没有「这张图是总装图还是节点大样」的判据，
     代码把每个图框一律当产品 → 大样图/下料图也会凭空长出一个产品。

本模块给出**确定性**（不调模型）的角色判定：用「标题栏身份 + 图面视图构成」两族证据
判断图框是 产品总装图 / 部件图 / 工艺图 / 节点大样图，并给出**证据串**供日志与
人工复核。有明细栏时直接返回 assembly（明细栏优先，本模块不越权）。

★ 判据为什么用「视图构成」而不是「图框尺寸/实体数」
------------------------------------------------
实测这 4 张门单图框尺寸完全相同（7217×4921）、轮廓数 43~66、标注数 33~49 ——
尺寸与密度在这个品类上**没有区分度**。而视图名是图纸自己写明的身份：
    立面图 + 横剖图 + 竖剖图   → 一个完整产品的正视图与两个剖切 = 总装图
    大样图 / 节点图 / 详图      → 局部构造，属于某个产品，不是独立产品
    下料图 / 展开图 / 部件图    → 工艺图，是产品的下级
所以「产品级视图 ≥1 且 有标题栏身份」是最强组合；只有大样/部件视图且没有产品级视图
才是非产品。**注意共存情形**：F3（二层书房双面垭口）同时有「外立面图/内立面图/
横剖图/竖剖图」和「a大样图」—— 产品级视图胜出，大样只是附带（不能因为出现「大样」
二字就把总装图判成大样图）。

★ 保守口径（防回归）
------------------------------------------------
判不出任何证据 → role='unknown' 且 **is_product=True**：与旧行为一致（每个图框都当产品）。
本模块只负责**有证据时**把明显不是产品的图框（部件图/下料图/纯大样图）摘出去，
绝不因为「没把握」就把真实产品丢掉 —— 丢件比多一个待复核产品严重得多。
"""
import re

# —— 视图词表（图面上写明的视图名，是图纸自报的身份）——
# 产品级视图：描述**整个产品**的视图（正/侧/剖面、平面、总装、效果）
_PRODUCT_VIEWS = (
    "总装图", "装配图", "总成图", "整体图", "总图",
    "立面图", "正立面", "侧立面", "后立面", "内立面", "外立面", "立面",
    "剖面图", "横剖图", "竖剖图", "纵剖图", "剖视图", "横剖", "竖剖", "纵剖",
    "平面图", "顶平面", "地平面", "平面布置",
    "轴测图", "立体图", "效果图", "三维图", "透视图",
)
# 下级视图：属于产品的某个部件/工艺环节，不是独立产品
_PART_VIEWS = (
    "部件图", "下料图", "开料图", "展开图", "加工图", "折弯图", "钻孔图",
    "排版图", "套裁图", "机加图", "数控图", "铣槽图", "榫头图", "单品图",
)
# 部件级视图：产品的一个子装配（门套图/柜体图…），本身不是可交付产品
_COMPONENT_VIEWS = ("部件图", "组件图", "子装配", "分装图")
# 节点级视图：局部构造放大，必须挂在某个产品下
_DETAIL_VIEWS = ("大样", "节点图", "详图", "局部放大", "构造图", "安装图节点")
# 图例/材料说明栏：只有文字与填充示意，不是产品图纸（SJ酒店1 实测 4 个
# 46.7×83 的「剖面及填充说明」被当成产品，产品名读成「纹理走向 / 实木」）。
_LEGEND_WORDS = ("图例", "填充说明", "材料说明", "材料表", "剖面及填充说明",
                 "五金配件说明", "工艺说明")

# 品类词：出现在「产品名称」里说明这是一个可交付成品（门/柜/窗/垭口…）
_PRODUCT_NOUNS = (
    "门", "柜", "窗", "垭口", "哑口", "隔断", "屏风", "台面", "楼梯", "护栏",
    "榻榻米", "护墙", "木饰面", "吊顶", "背景墙", "鞋柜", "衣柜", "橱柜",
    "书柜", "电视柜", "床头柜", "玄关", "洗手台", "镜柜", "浴室柜", "酒柜",
    "飘窗", "门套", "门扇", "移门", "开门", "折叠门", "格栅", "线条",
    "床架", "床", "床头", "床尾", "沙发", "椅", "桌", "几", "茶几", "边几",
    "书桌", "餐桌", "餐边柜",
)

# 工艺图/子级图号后缀（-Q 下料、-ZK 展开、-1/-2 部件级）—— 有图号时才用
_SUB_DWG_SUFFIX = re.compile(r"[-_](Q|ZK|BK|LDR|JG|ZK\d*)\d*$", re.I)
# 冒号结尾 = 栏目标签（不是值）
_LABEL_TAIL = ("：", ":")

ROLES = ("assembly", "component", "part", "detail", "unknown")

# 角色 → 界面/日志可读名
ROLE_CN = {
    "assembly": "产品总装图",
    "component": "部件图",
    "part": "部件/工艺图",
    "detail": "节点大样图",
    "unknown": "未判定",
}


def text_xy(t):
    """取一条 layer2/raw 文字的坐标。

    ★ 口径（2026-10-29 实测踩坑）：preprocess 之后的 texts 只有 `pos=[x,y]`，
      **没有** x/y/cx/bbox_x 这些键。旧版 `_frame_product_label` 按 x/cx/bbox_x 取值
      → 全部落到 0 → 框内过滤恒空 → 4 张图框的产品名全退化成「第N套」。
      这里统一兼容三种写法，pos 优先。
    """
    if not isinstance(t, dict):
        return None
    p = t.get("pos")
    if isinstance(p, (list, tuple)) and len(p) >= 2 and p[0] is not None:
        try:
            return float(p[0]), float(p[1])
        except (TypeError, ValueError):
            pass
    for kx, ky in (("x", "y"), ("cx", "cy"), ("bbox_x", "bbox_y")):
        if t.get(kx) is not None and t.get(ky) is not None:
            try:
                return float(t.get(kx)), float(t.get(ky))
            except (TypeError, ValueError):
                pass
    return None


def frame_texts(texts, frame, tol=2.0):
    """落在图框内的文字 [(x, y, 文本), ...]（含 tol 容差，口径同 cad_frames._tb_rect_texts）。"""
    if not frame:
        return []
    x0 = float(frame.get("x0", 0)) - tol
    y0 = float(frame.get("y0", 0)) - tol
    x1 = float(frame.get("x1", 0)) + tol
    y1 = float(frame.get("y1", 0)) + tol
    out = []
    for t in texts or []:
        xy = text_xy(t)
        if not xy:
            continue
        s = str(t.get("text") or t.get("content") or "").strip()
        if not s:
            continue
        if x0 <= xy[0] <= x1 and y0 <= xy[1] <= y1:
            out.append((xy[0], xy[1], s))
    return out


def _frame_strings(texts, frame=None, tol=2.0):
    """取「本框文字」串列表，兼容两种入参：

      · layer2/raw 的 text dict（有 pos）→ 给了 frame 就按框过滤，没给就全收；
      · 已经是本框裁好的纯字符串列表（②d products["texts"]）→ 原样收下。
    无坐标的 dict 也收下（保守：不因坐标字段缺失而丢判据）。
    """
    out = []
    for t in texts or []:
        if isinstance(t, str):
            if t.strip():
                out.append(t.strip())
            continue
        if not isinstance(t, dict):
            continue
        s = str(t.get("text") or t.get("content") or "").strip()
        if not s:
            continue
        xy = text_xy(t)
        if frame and xy:
            if (float(frame.get("x0", 0)) - tol <= xy[0] <= float(frame.get("x1", 0)) + tol
                    and float(frame.get("y0", 0)) - tol <= xy[1] <= float(frame.get("y1", 0)) + tol):
                out.append(s)
        else:
            out.append(s)
    return out


def _hit_words(strings, words):
    """命中词表 → 命中的词（去重、保持词表顺序）。文本先去掉空白，容忍「立 面 图」。"""
    joined = "".join(re.sub(r"\s+", "", s) for s in strings if s)
    if not joined:
        return []
    return [w for w in words if w in joined]


def view_evidence(strings):
    """图面视图词命中情况：{"product":[...], "part":[...], "component":[...], "detail":[...]}"""
    return {
        "product": _hit_words(strings, _PRODUCT_VIEWS),
        "part": _hit_words(strings, _PART_VIEWS),
        "component": _hit_words(strings, _COMPONENT_VIEWS),
        "detail": _hit_words(strings, _DETAIL_VIEWS),
    }


def looks_like_product_name(name):
    """名称像不像「一个可交付成品」：含品类词，且不是栏目标签/纯数字。"""
    s = str(name or "").strip()
    if not s or s.endswith(_LABEL_TAIL) or len(s) > 40:
        return False
    if re.fullmatch(r"[\d.\-*/×x\s]+", s):
        return False
    return any(w in s for w in _PRODUCT_NOUNS)


def classify(frame=None, texts=None, meta=None, row_count=0,
             drawing_no="", name="", sheet_count=0):
    """判定单个图框角色（无明细栏时判断是不是产品总装图）。

    入参：
      frame      图框 dict（x0/y0/x1/y1）
      texts      全图文字（layer2 texts，元素含 text + pos）；已框好的也行
      meta       cad_frames._frame_meta 的结果（标题栏身份），可省
      row_count  本框明细栏行数（>0 = 有明细栏 → 直接 assembly，不猜）
      drawing_no / name  已抽好的标题栏身份（省得重复抽；meta 缺省时用这两个）
      sheet_count 本框所属图纸页数/同族图框数（预留，当前不参与判定）

    返回 {"role", "role_cn", "is_product", "name", "drawing_no", "evidence": [...]}
    """
    meta = meta or {}
    strs = _frame_strings(texts, frame)
    name = str(name or meta.get("name") or "").strip()
    drawing_no = str(drawing_no or meta.get("drawing_no") or "").strip()
    ev = view_evidence(strs)
    evidence = []

    # 图种/域与 role 分开：role 仍按旧口径（下游可能依赖 assembly/part），
    # drawing_family 才是「该走哪套取数算法」的权威字段。A12 这种建筑立面
    # role 仍会被旧逻辑判 assembly，但 family=architecture_multiview，
    # 下游据此拒绝家具 BOM，不再把立面硬拆成底板/层板/踢脚线。
    try:
        from backend.cad_drawing_family import classify_texts as _classify_family
        _fam = _classify_family(strs, meta={"name": name, "drawing_no": drawing_no},
                               row_count=row_count)
    except Exception:                                      # noqa: BLE001
        _fam = {"family": "unknown", "family_cn": "未判定图种",
                "domain": "unknown", "domain_cn": "未判定",
                "bom_policy": "hold", "data_route": None,
                "is_product_drawing": False, "evidence": []}

    def _with_family(result):
        result["drawing_family"] = _fam.get("family")
        result["drawing_family_cn"] = _fam.get("family_cn")
        result["drawing_domain"] = _fam.get("domain")
        result["data_route"] = _fam.get("data_route")
        result["bom_policy"] = _fam.get("bom_policy")
        return result

    # —— ①b 图例/材料说明栏：只有说明文字 + 填充示意，不是产品总装图 ——
    #   必须在产品级视图判定之前拦截：这些框常被标题栏兜底当成一张「图纸」，
    #   文本里又有「剖面」，若不拦会被后续 unknown 保守口径当产品。
    _joined = "".join(re.sub(r"\s+", "", s) for s in strs if s)
    if (not drawing_no and not ev["product"]
            and any(w in _joined for w in _LEGEND_WORDS)):
        return _with_family({"role": "detail", "role_cn": "图例/材料说明栏（非产品）",
                "is_product": False, "name": name, "drawing_no": drawing_no,
                "evidence": ["框内为图例/材料说明（%s），无产品级视图 → 非产品图纸"
                             % "、".join(w for w in _LEGEND_WORDS if w in _joined)]})
    role = "unknown"

    # —— ① 有明细栏：明细栏就是「本图描述一个可装配产品」的权威证据，不越权去猜 ——
    if int(row_count or 0) > 0:
        return _with_family({"role": "assembly", "role_cn": ROLE_CN["assembly"], "is_product": True,
                "name": name, "drawing_no": drawing_no,
                "evidence": ["明细栏 %d 行（权威：本图有子件清单）" % int(row_count)]})

    # —— ② 无明细栏：靠「标题栏身份 + 视图构成」判 ——
    has_identity = bool(name or drawing_no)
    if has_identity:
        evidence.append("标题栏身份：%s%s" % (
            ("产品名称=%s" % name) if name else "",
            (" 图号=%s" % drawing_no) if drawing_no else ""))
    if ev["product"]:
        evidence.append("产品级视图：" + "/".join(ev["product"]))
    if ev["detail"]:
        evidence.append("节点级视图：" + "/".join(ev["detail"]))
    if ev["part"]:
        evidence.append("部件/工艺视图：" + "/".join(ev["part"]))
    if ev["component"]:
        evidence.append("部件级视图：" + "/".join(ev["component"]))

    # 图号后缀是工艺图（-Q 下料 / -ZK 展开）→ 下级图，不是产品
    sub_dwg = bool(drawing_no and _SUB_DWG_SUFFIX.search(drawing_no))
    if sub_dwg:
        evidence.append("图号 %s 带工艺后缀 → 下级工艺图" % drawing_no)

    prod_n = len(ev["product"])
    if sub_dwg or (ev["part"] and not ev["product"]):
        role = "part"
    elif ev["component"] and not ev["product"]:
        role = "component"
    elif ev["detail"] and not ev["product"]:
        # 只有大样/节点视图，但标题栏明确写了一个成品名（如「床架 Bed base」）
        # → 这是该产品的图纸页（大样是页内细部），不能当无主大样剔掉。
        # 没有标题栏身份时仍按纯节点大样处理（下面的测试与门单口径不变）。
        if has_identity and looks_like_product_name(name):
            role = "assembly"
            evidence.append("仅有节点视图，但标题栏成品名「%s」→ 按产品图纸页" % name)
        else:
            role = "detail"
    elif has_identity and (prod_n >= 1 or looks_like_product_name(name)):
        role = "assembly"
    elif prod_n >= 2:
        # 没有标题栏身份，但图面同时给了两类及以上产品级视图（立面 + 剖面/平面）
        # → 画的是整产品，判总装图（弱证据，日志里注明靠视图）
        role = "assembly"
        evidence.append("无标题栏身份，按视图构成判总装（弱证据，建议复核）")
    else:
        role = "unknown"
        # 证据文字要**如实反映缺什么**：有名称时说清「名称不像成品名」，
        # 别让日志出现「标题栏身份：产品名称=X」＋「无标题栏身份」自相矛盾的两行。
        _miss = []
        if not name and not drawing_no:
            _miss.append("无标题栏身份")
        elif name and not looks_like_product_name(name):
            _miss.append("名称「%s」不含成品品类词" % name)
        if not prod_n:
            _miss.append("无产品级视图")
        elif prod_n < 2 and not has_identity:
            _miss.append("仅 1 类产品级视图、又无标题栏身份")
        evidence.append("%s → 证据不足，保守当产品（与旧行为一致，建议复核）"
                        % "、".join(_miss or ["证据不足"]))

    return _with_family({"role": role, "role_cn": ROLE_CN[role],
            "is_product": role in ("assembly", "unknown"),
            "name": name, "drawing_no": drawing_no, "evidence": evidence})


def classify_frames(products, texts=None):
    """批量判定 ②d products（就地打 frame_role / role_cn / is_product / role_evidence）。

    products：cad_frames.extract_multi_products 的产出（每项含 frame/row_count/name/
    drawing_no/texts）。texts 缺省时用 product 自带的框内 texts（已是本框的）。
    返回 products（同一批对象，便于链式调用）。
    """
    for p in products or []:
        fr = p.get("frame") or {}
        # texts=None → 用本框已裁好的文字（字符串，无需再按框过滤）；
        # 给了全图 texts（layer2 dict）→ classify 内部按 frame 过滤。
        _txt = texts if texts is not None else (p.get("texts") or [])
        r = classify(frame=fr, texts=_txt,
                     row_count=p.get("row_count") or 0,
                     drawing_no=p.get("drawing_no") or "",
                     name=p.get("name") or "")
        p["frame_role"] = r["role"]
        p["role_cn"] = r["role_cn"]
        p["is_product"] = r["is_product"]
        p["role_evidence"] = r["evidence"]
        # 图种路由随图框一起下发，后续解析/体检/人工确认按 family 分流。
        p["drawing_family"] = r.get("drawing_family")
        p["drawing_family_cn"] = r.get("drawing_family_cn")
        p["drawing_domain"] = r.get("drawing_domain")
        p["data_route"] = r.get("data_route")
        p["bom_policy"] = r.get("bom_policy")
    return products or []
