# -*- coding: utf-8 -*-
"""家居用量（板材张数 / 封边长度）几何量算 —— 全部由规则库驱动。

口径（2026-11-09 重构，用户明确「改成用几何量算的规则」）：
  · **不再依赖外部技能脚本**（~/.workbuddy/skills/home-furnishing-bom），
    计算全部内化到本项目，技能目录缺失也能正常出量；
  · **板材张数**：按「材质+厚度」分组，用规则库 `nesting`（锯路/毛板规格/
    锁纹理词）做 2D 真实套裁（MaxRects-BSSF），张数是真实排样结果而非面积估算；
  · **封边长度**：基于部件真实几何 —— 矩形件按见光边逐边求和，异形件
    （L/U/弧形/custom，真实轮廓 shape_kind 非 rect）用**真实轮廓周长 × 见光边
    占比**，斜边/弧线长度都按真实几何，不再用矩形 L/W 硬套；
  · **采购长度 / 热熔胶**：读规则库 `edge_band`（损耗率/异形附加/热熔胶 g/m）。

所有参数在前端「工艺规则」页可编辑，经 /api/biz-rules 落库，本模块只做
「几何/件名 → 数量」的确定性换算，不读图纸、不调模型。

非阻塞：任何异常都返回 {} 并打日志，绝不拖垮估价主流程。
单位口径：部件尺寸 mm，面积 m²，封边 m，采购 张/个。
"""
from common.spec_geom import plate_dims as _plate_dims        # noqa: E402
from common.num_parse import to_positive                      # noqa: E402


# 尺寸/厚度/数量都必须 > 0，<= 0 与「没维护」等价 → 统一用 to_positive
# （2026-11-11 代码审查：原本地 _num 会把负数静默夹成 0，与 biz_process 的同名
#   函数对 '-3' 分别给出 0.0 与 -3.0；语义收口到 common/num_parse）
_num = to_positive


def _profile_of(part):
    """部件真实轮廓 dict（含 perimeter_mm/shape_kind/area_mm2/points）；无则 None。

    优先取顶层 profile（CAD 轮廓链路挂的），其次 geom.profile。
    """
    pf = part.get("profile")
    if isinstance(pf, dict) and (pf.get("points") or pf.get("perimeter_mm")):
        return pf
    g = part.get("geom")
    if isinstance(g, dict) and isinstance(g.get("profile"), dict):
        return g["profile"]
    return None


def _dims_of(part):
    """部件 → ``(L, W, T, known)`` mm。T 未标注时 T=0 且 known=False。

    取值优先级：**spec 标注 → 显式字段 → geom/raw 轮廓**。
    · spec 优先 —— 图纸标注的**下料尺寸**才是板材张数/封边长度的口径；
      geom 只是某个视图的轮廓，可能与标注冲突（实测床头柜上翻门板
      geom 851×496 vs spec 976×185，用 geom 会把门板当 0.42m² 大板算）。
    · geom/raw 只接受 dict —— 部分链路里 raw 是**工序字符串**（'开料|封边'），
      当 dict 用会 AttributeError，整个家居用量计算被跳过。

    绝不「缺厚度就当 18mm」：厚度缺失是真实数据缺口，由调用方如实上报，
    否则会拿一个编出来的板厚去排板，张数与报价双错。
    """
    L, W, T, known = _plate_dims(part.get("spec"), part.get("qty"))
    if L and W:
        # spec 已给下料长×宽（口径优先，_plate_dims 已做「第三维==qty 判数量」消歧）。
        # 若厚度未随 spec 解析出来，回退查部件**显式**厚度字段（CAD 几何量测 / 属性块直读的
        # thickness_mm / thickness）—— 不重解 spec（避免把数量维当厚度），避免板件被误判
        # 「缺厚度」踢出套裁；仍缺才如实记缺口（T=0, known=False）。
        if not known:
            _t_ex = _num(part.get("thickness") or part.get("thickness_mm"))
            if _t_ex:
                return L, W, _t_ex, True
        return L, W, (T if known else 0.0), bool(known)
    L = _num(part.get("length") or part.get("length_mm"))
    W = _num(part.get("width") or part.get("width_mm"))
    T = _num(part.get("thickness") or part.get("thickness_mm"))
    if L and W:
        return L, W, T, bool(T)
    for _k in ("geom", "raw"):
        src = part.get(_k)
        if not isinstance(src, dict):
            continue
        L = _num(src.get("length") or src.get("length_mm"))
        W = _num(src.get("width") or src.get("width_mm"))
        T = _num(src.get("thickness") or src.get("thickness_mm"))
        if L and W:
            return L, W, T, bool(T)
    return 0.0, 0.0, 0.0, False


def _edge_sides_of(p, cfg=None):
    """见光边集合。唯一入口：cad_process_rules.edge_sides_of（读规则库）。"""
    try:
        from backend.cad_process_rules import edge_sides_of
        return list(edge_sides_of(str(p.get("name") or ""), cfg))
    except Exception:                                        # noqa: BLE001
        return [1, 1, 0, 0]


def parts_to_usage_input(parts, cfg=None, default_drawing_no=None):
    """本项目 part[] → 用量计算输入。只算叶子部件、且尺寸可解析的件。

    入选条件：**不靠部件名命中板件词表**——扁平 parts 每行都是叶子部件（装配件走
    assemblies 单独表达）。只要排除派生材料行（``category=="材料"``，避免把拆出的
    基材再套裁一次）且 ``_dims_of`` 能解析出 L/W 即纳入。五金/圆管没有 L/W，由
    ``_dims_of`` 自然排除，不需要再用名字词表筛。

    图号来源：只读部件自己的 ``drawing_no``（图纸图框/明细栏读的）；部件自身没标
    图号时，用本图号 ``default_drawing_no`` 补（该部件本就属于这张图纸）。**不用
    ``code`` 兜底**——code 是部件号/代号，不是图纸图号，会跟图纸对不上。

    `thickness_mm` 为 0 表示**图纸没标厚度**（不是 0mm 板）：这类件仍要算封边，
    但不能进套裁（板种未知，张数算不准），由 compute_furnishing_usage 汇总报缺口。
    真实轮廓 profile 一并带上，供异形件封边按真实周长计算。
    """
    out = []
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        if p.get("category") == "材料" or p.get("_selfmat"):
            continue
        L, W, T, known = _dims_of(p)
        if not (L and W):
            continue
        qty = int(_num(p.get("qty"), 1) or 1)
        mat = str(p.get("material") or p.get("材质") or "") or "默认"
        out.append({
            "name": str(p.get("name") or p.get("part_no") or ""),
            "length_mm": L, "width_mm": W, "thickness_mm": T,
            "thickness_known": bool(known),
            "qty": qty,
            "edges": _edge_sides_of(p, cfg),
            # 纹理方向锁：长边带纹理的板件（门板/面板/见光侧板）不允许 90° 旋转，
            # 否则套裁会把木纹排横。
            "grain_locked": _grain_locked(p, cfg),
            "material": ("%s-%.0fmm" % (mat, T)) if known else ("%s-缺厚度" % mat),
            "group": _group_of(p),
            "profile": _profile_of(p),
            "drawing_no": str(p.get("drawing_no") or default_drawing_no or "").strip(),
        })
    return out


def _grain_locked(p, cfg=None):
    """是否锁纹理方向（不允许套裁时旋转）。词表唯一来源是规则库
    `nesting.grain_locked_words`（前端「工艺规则」页可改）；
    CONFIG.furnishing_usage.grain_locked 可追加覆盖。"""
    fu = ((cfg or {}).get("furnishing_usage") or {})
    words = fu.get("grain_locked")
    if not words:
        try:
            from backend.biz_rule_store import get as _rules_get
            words = (_rules_get("nesting") or {}).get("grain_locked_words") or []
        except Exception:                                        # noqa: BLE001
            words = []
    name = str(p.get("name") or "")
    return any(str(w) in name for w in words)


def _group_of(p):
    """套裁分组标签 → 影响展示与异形判定。"""
    name = str(p.get("name") or "")
    if any(k in name for k in ("异形", "弧形", "圆弧", "斜边")):
        return "异形件"
    if any(k in name for k in ("台面", "线条", "套线", "饰条", "收口")):
        return "非标柜"
    return "标准柜"


def _is_irregular(it):
    """该件是否异形（真实轮廓非矩形）。"""
    prof = it.get("profile")
    if not isinstance(prof, dict):
        return False
    return str(prof.get("shape_kind") or "") not in ("rect", "")


# ---------------------------------------------------------------- 板材张数（套裁）
def _nesting_cfg():
    """规则库 nesting 段（锯路/毛板规格/锁纹理词）。"""
    from backend.biz_rule_store import get as _get
    return _get("nesting") or {}


def _sheet_specs(nr):
    """规则库毛板规格 → [SheetSpec]；空则回落 4x8 尺。"""
    from backend.board_nesting import SheetSpec
    out = []
    for s in nr.get("sheets") or []:
        try:
            w = float(s.get("w"))
            h = float(s.get("h"))
        except (TypeError, ValueError):
            continue
        if w > 0 and h > 0:
            out.append(SheetSpec(w, h, str(s.get("name") or "")))
    if not out:
        out = [SheetSpec(2440, 1220, "4x8尺")]
    return out


def _nest_by_group(items, nr):
    """按「材质+厚度」分组做 2D 真实套裁（同组才可共板）。

    参数全部来自规则库 nesting（锯路/毛板规格），不再读外部技能 config。
    `thickness_mm<=0` 的件（图纸未标厚度）不参与套裁 —— 板种未知，强行排板
    只会得到假张数；它们由调用方单独报缺口。返回 (rows, total, detail)。
    """
    from backend.board_nesting import pack
    kerf = float(nr.get("kerf") or 0) or 0.0
    max_pieces = nr.get("max_pieces")
    specs = _sheet_specs(nr)
    groups = {}
    for it in items or []:
        if float(it.get("thickness_mm") or 0) <= 0:
            continue
        key = "%s|%.0f" % (it.get("material") or "默认", it.get("thickness_mm") or 0)
        groups.setdefault(key, []).append(it)
    rows, total, detail = [], 0, {}
    for key in sorted(groups):
        g = groups[key]
        pieces = [{"w": it["length_mm"], "h": it["width_mm"], "qty": it.get("qty", 1),
                   "key": it.get("name", ""), "grain_locked": bool(it.get("grain_locked"))}
                  for it in g]
        # utilization：件数超上限走面积法兜底时用规则库同一个利用率，
        # 与 BOM 材料费「平米→张」折算同源（backend/bom_master_data.py）。
        r = pack(pieces, specs, kerf=kerf, max_pieces=max_pieces,
                 utilization=nr.get("utilization"))
        total += int(r.get("sheets") or 0)
        detail[key] = r
        rows.append({
            "材质组": key,
            "图号": sorted({str(it.get("drawing_no") or "") for it in g if it.get("drawing_no")}),
            "板件数": sum(int(it.get("qty") or 1) for it in g),
            "净面积_m2": r.get("net_area_m2"),
            # 排入 / 未排入分开列：超出毛板尺寸的件（如 2m 长门板锁纹理不能转）
            # 根本不进板，必须看得见，否则「净面积 4.5 平米 / 毛板 3.0 平米」对不上。
            "排入净面积_m2": r.get("placed_net_area_m2", r.get("net_area_m2")),
            "未排入件数": len(r.get("unplaced") or []),
            "毛板_m2": r.get("sheet_area_m2"),
            "利用率": r.get("utilization"),
            "需用张数": r.get("sheets"),
            "规格": r.get("by_spec"),
            "余料说明": r.get("note") or "",
        })
    return rows, total, detail


# ---------------------------------------------------------------- 封边长度（几何量算）
def _edge_net_m_one(it):
    """单件（含 qty）净封边长度，单位 m。

    唯一实现 `common.spec_geom.edge_len_for_part`：矩形件按见光边 L/W 逐条求和；
    异形件（真实轮廓 shape_kind 非 rect）按真实轮廓周长 × 见光边占比。
    与 S28 派生封边条材料行共用同一函数，两边数字严格一致。
    """
    sides = (list(it.get("edges") or ()) + [0, 0, 0, 0])[:4]
    L = float(it.get("length_mm") or 0)
    W = float(it.get("width_mm") or 0)
    q = int(it.get("qty") or 1)
    from common.spec_geom import edge_len_for_part
    return edge_len_for_part(it, L, W, sides, qty=q)


def _edge_band_summary(items, cfg=None):
    """汇总净封边长，按规则库 edge_band 算采购长度/损耗/热熔胶。"""
    from backend.biz_rule_store import get as _get
    eb = _get("edge_band") or {}
    net_m, irregular = 0.0, False
    for it in items:
        net_m += _edge_net_m_one(it)
        if _is_irregular(it):
            irregular = True
    # CONFIG 手动强制「含异形封边」也走附加损耗
    if ((cfg or {}).get("furnishing_usage") or {}).get("profile"):
        irregular = True
    loss = float(eb.get("loss_rate") or 0)
    if irregular:
        loss += float(eb.get("irregular_extra_loss") or 0)
    loss = max(0.0, min(loss, 0.95))
    glue = float(eb.get("glue_g_per_m") or 0)
    buy = net_m / (1 - loss) if loss < 1 else net_m
    return {
        "净封边长_m": round(net_m, 2),
        "损耗率": round(loss, 3),
        "采购长度_m": round(buy, 2),
        "热熔胶_g": round(net_m * glue, 1),
    }


def compute_furnishing_usage(parts, cfg=None, log=None, default_drawing_no=None):
    """算家居用量表。返回 dict；功能关闭/无板件/异常一律返回 {}（非阻塞）。

    default_drawing_no：本图号（图纸标题栏 tb_meta.drawing_no）。部件自身没标
    drawing_no 时用它补，保证每条产出都有图纸来源。
    """
    def _lg(s):
        if callable(log):
            try:
                log(s)
            except Exception:                              # noqa: BLE001
                pass
        else:
            print(s)

    fu = (cfg or {}).get("furnishing_usage") or {}
    if not fu.get("enabled", True):
        return {}
    try:
        items = parts_to_usage_input(parts, cfg, default_drawing_no=default_drawing_no)
        if not items:
            return {}
        # ① 板材张数：规则库 nesting 参数做 2D 真实套裁
        nr = _nesting_cfg()
        nest_rows, sheets_nest, _detail = _nest_by_group(items, nr)
        # 超出毛板尺寸的件：张数里完全没有它们，必须显式报缺口 ——
        # 否则用户看到「板件 53 / 板材 12 张」会以为全部板件都算进去了。
        _unp = []
        for _nr_ in (_detail or {}).values():
            _unp.extend(_nr_.get("unplaced") or [])
        # ② 封边长度：几何量算（矩形边长 / 异形真实周长）+ 规则库采购口径
        edge = _edge_band_summary(items, cfg)
        # ★ 口径来源：板件"能不能被认出"靠部件名词表（VLM/CAD 都给名字，两边都认）；
        #   "能不能按真实形状精算"则取决于该件是否带 CAD 真实轮廓 profile——
        #   · CAD 矢量图：部件带真实 points/周长/形状 → 异形按真实周长精算；
        #   · VLM/图片识别：部件只有规格串（2000x600x18）、无真实轮廓 → 一律按矩形 L/W
        #     近似，名字带"弧形/异形"的件也只能按外接矩形，封边偏保守。
        #   这不是模式开关，而是数据里有没有 profile；下面如实标注，让报价端知道哪些是精算值。
        n_real = sum(1 for it in items if isinstance(it.get("profile"), dict)
                     and it.get("profile"))
        n_rect = len(items) - n_real
        n_irr = sum(1 for it in items if _is_irregular(it))
        if n_real == 0:
            src_note = ("无 CAD 真实轮廓（VLM/图片识别）：全部按规格尺寸矩形近似计算；"
                        "异形件按外接矩形，封边偏保守")
        elif n_rect == 0:
            src_note = "全部板件带 CAD 真实轮廓，异形按真实周长精算"
        else:
            src_note = ("%d 件带 CAD 真实轮廓（异形按真实周长精算），"
                        "%d 件仅规格尺寸（矩形近似）" % (n_real, n_rect))
        result = {
            "板件数": len(items),
            "图号列表": sorted({str(it.get("drawing_no") or "") for it in items if it.get("drawing_no")}),
            "板材": nest_rows,
            "板材合计张数": sheets_nest,
            "封边": edge,
            "轮廓口径": src_note,
            "口径声明": ("套裁 MaxRects-BSSF（锯路 %smm，规则库 nesting 可配）；"
                       "封边=几何量算：矩形按见光边长求和、异形按真实轮廓周长×见光占比；"
                       "采购长度/热熔胶取规则库 edge_band") % nr.get("kerf", 0),
        }
        # 图纸未标厚度的板件：封边照算，但不进套裁（板种未知，张数无从谈起）。
        # 必须显式报出来 —— 否则用户看到「板件数 53 / 张数 12」却不知道少算了哪几块。
        _no_t = [it for it in items if not it.get("thickness_known")]
        if _no_t:
            _names = "、".join(str(it.get("name") or "?") for it in _no_t[:6])
            _nos = sorted({str(it.get("drawing_no") or "") for it in _no_t if it.get("drawing_no")})
            result["数据缺口"] = ("%d 块板件图纸未标厚度，未计入套裁张数：%s%s"
                                % (len(_no_t), _names,
                                   "…" if len(_no_t) > 6 else ""))
            if _nos:
                result["数据缺口"] += "（来源图号：%s）" % "、".join(_nos)
            _lg("[家居用量] %d 块板件缺厚度，未计入套裁：%s" % (len(_no_t), _names))
        if _unp:
            _un_names = "、".join(sorted({str(u.get("key") or "?") for u in _unp})[:6])
            _gap = ("%d 块板件超出毛板尺寸，未计入张数（需拼接或换更大毛板规格）：%s%s"
                    % (len(_unp), _un_names, "…" if len(_unp) > 6 else ""))
            result["数据缺口"] = (_gap + ("；" + result["数据缺口"]
                                        if result.get("数据缺口") else ""))
            _lg("[家居用量] %d 块板件超出毛板尺寸，未计入张数" % len(_unp))
        _lg("[家居用量] %d 块板件 → 板材 %d 张 / 封边净长 %.1f m / 采购 %.1f m"
            % (len(items), sheets_nest, edge["净封边长_m"], edge["采购长度_m"]))
        return result
    except Exception as e:                                 # noqa: BLE001
        _lg("[家居用量] 计算失败（%s: %s）→ 跳过"
            % (type(e).__name__, str(e)[:100]))
        return {}
