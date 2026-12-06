# -*- coding: utf-8 -*-
"""家居制造业物料分类与量算判定（PRD《几何量算规则重构 V2》P0 实现）。

解决的问题：现有量算引擎假设「父部件规格串能解析出截面」（金属型材语境），
家居件的规格是自然语言（「含内部搁挡结构」「位于柜体内部」），整条前置判定链断裂。

设计原则：
  · 类型决定公式，公式决定单位 —— 先分类，再算。
  · 只在材质命中家居词表时激活，金属件判定路径一行不动（零回归）。
  · 判不出几何的家居件 → 按件计（装配级节点的正确口径），绝不冒充 m²/kg。
"""
import re

from common.spec_geom import plate_dims as _plate_dims     # 规格串几何口径唯一实现

# ---------------------------------------------------------------------------
# 材质分类表：alias(子串匹配) → (class, 量算单位, 说明)
#   panel  板材   → m²   = 长×宽，不乘密度（家居板材采购口径是面积/张，不是重量）
#   linear 线性材 → m    = 长度（灯带/封边条/密封条）
#   count  计数件 → 件   = 数量（铰链/滑轨/拉手/调节脚）
#   finish 饰面   → m²   = 长×宽（混油/清油等涂饰工艺按面积计价，2026-10-26 门柜口径）
#   profile型材   → 交给现有金属截面公式（不在本模块算）
# ---------------------------------------------------------------------------
MATERIAL_CLASS = [
    # ---- 板材类 ----
    ("颗粒板", "panel"), ("刨花板", "panel"), ("三聚氰胺", "panel"),
    ("中纤板", "panel"), ("MDF", "panel"), ("密度板", "panel"),
    ("多层实木", "panel"), ("胶合板", "panel"), ("夹板", "panel"),
    ("OSB", "panel"), ("欧松板", "panel"), ("实木指接", "panel"),
    ("防火板", "panel"), ("石膏板", "panel"), ("硅酸钙板", "panel"),
    ("PET", "panel"), ("亚克力", "panel"), ("吸塑", "panel"),
    ("UV板", "panel"), ("烤漆板", "panel"),
    ("板材", "panel"), ("层板板材", "panel"), ("柜体板材", "panel"), ("门板板材", "panel"),
    # ---- 玻璃/镜面（自制加工时按面积；外购成品走外购分支按件）----
    ("玻璃", "panel"), ("银镜", "panel"), ("镜面", "panel"), ("镜子", "panel"),
    # ---- 线性类 ----
    ("灯带", "linear"), ("灯条", "linear"), ("LED", "linear"),
    ("封边条", "linear"), ("密封条", "linear"), ("踢脚线", "linear"),
    ("收口条", "linear"), ("装饰条", "linear"), ("拉手条", "linear"),
    # ---- 计数类（五金功能件）----
    ("铰链", "count"), ("合页", "count"), ("滑轨", "count"), ("导轨", "count"),
    ("拉手", "count"), ("把手", "count"), ("调节脚", "count"), ("地脚", "count"),
    ("层板销", "count"), ("三合一", "count"), ("偏心轮", "count"),
    ("反弹器", "count"), ("气撑", "count"), ("衣通", "count"), ("法兰", "count"),
    ("卡扣", "count"), ("滑轮", "count"), ("吊码", "count"), ("挂码", "count"),
    # ---- 饰面类（2026-10-26 门柜木饰面口径）：按涂饰面积 m² 计价 ----
    #   混油/清油等是**饰面工艺材料**，不是板材也不是液体油漆桶 —— 门厂报价按 ㎡。
    #   注意顺序：「烤漆板」在本表更早处已命中 panel，此处「烤漆」只兜裸词。
    ("混油", "finish"), ("清油", "finish"), ("开放漆", "finish"), ("白漆", "finish"),
    ("水性漆", "finish"), ("UV漆", "finish"), ("聚酯漆", "finish"), ("硝基漆", "finish"),
    ("烤漆", "finish"), ("油漆", "finish"), ("涂装", "finish"), ("饰面", "finish"),
]

# 物料名/部件名命中这些词 → 装配级节点（用量=1件，几何由子件承担）
_ASSEMBLY_HINT = ("柜体", "柜身", "柜组件", "组件", "套装", "单元柜", "总装", "主体")
# 板件名命中 → 即使材质没写，也按板材处理（家居图纸常把材质写在别处）
_PANEL_NAME_HINT = ("侧板", "层板", "顶板", "底板", "背板", "门板", "面板",
                    "踢脚板", "搁板", "搁挡", "隔板", "衬板", "台面板")
# 线性件名命中
_LINEAR_NAME_HINT = ("灯带", "灯条", "封边", "密封条", "踢脚线", "装饰条")

# spec 内嵌尺寸解析：2000×600×18 / 2000x600x18 / 2000*600*18 / 2000-600-18
_SPEC_DIMS_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*[×xX*\-]\s*(\d+(?:\.\d+)?)\s*[×xX*\-]\s*(\d+(?:\.\d+)?)")

# 金属牌号（命中则绝不走家居分支，交给现有金属公式）
_METAL_HINT = ("Q235", "Q345", "304", "316", "201", "Q195", "45#", "40Cr",
               "AL60", "AL70", "6061", "6063", "LY12", "SPCC", "DC01",
               "SUS", "不锈钢", "碳钢", "合金钢", "H62", "H59", "黄铜", "紫铜")


def classify_material(material):
    """材质串 → (class, 命中的词)。判不出返回 (None, "")。金属牌号优先排除。

    ★ 2026-11-03：工艺标签统一走 `common.process_tag.extract_process_tags`。
      本函数只负责**材质大类**判定（panel/linear/count/finish），
      调用方需要具体工艺名（混油/烤漆/氧化/拉丝）时，
      用 `tags_from_classified_material(material, (cls, hit))` 补抽。
    """
    s = str(material or "").strip()
    if not s:
        return None, ""
    for k in _METAL_HINT:
        if k.lower() in s.lower():
            return None, ""
    for word, cls in MATERIAL_CLASS:
        if word.lower() in s.lower():
            return cls, word
    return None, ""


def parse_spec_dims(spec, qty=None):
    """从规格串解析 (长, 宽, 厚) mm。解析不出返回 (0,0,0)。

    ★ 2026-10-30 口径收敛：委托 `common.spec_geom.plate_dims`（全项目唯一实现）。
      旧版本自带 `_SPEC_DIMS_RE`，把 `446x390x3`（第三维是件数）当 3mm 板，
      与材料层「缺厚度」、用量层「18mm」三处打架。
    `qty` 用于识别「第三维其实是件数」；不传则按厚度处理（无法判断时不做猜测性剔除，
    但调用方拿到 qty 就应该传）。
    """
    try:
        L, W, T, _known = _plate_dims(spec, qty)
        return L, W, T
    except Exception:                                      # noqa: BLE001
        return 0.0, 0.0, 0.0


def _outline_dims(p):
    """部件自身矢量轮廓（最准的几何来源）。返回 (L, W) 或 (0,0)。"""
    ol = p.get("outline_mm") or {}
    L = float(ol.get("L") or 0) if isinstance(ol, dict) else 0.0
    W = float(ol.get("W") or 0) if isinstance(ol, dict) else 0.0
    if L and W:
        return max(L, W), min(L, W)
    bb = p.get("bbox") or (p.get("geom") or {}).get("bbox")
    try:
        if bb and len(bb) >= 4:
            x0, y0, x1, y1 = (float(v) for v in bb[:4])
            if x1 - x0 > 0 and y1 - y0 > 0:
                return max(x1 - x0, y1 - y0), min(x1 - x0, y1 - y0)
    except Exception:                                      # noqa: BLE001
        pass
    return 0.0, 0.0


def home_material_usage(p):
    """家居物料量算判定。返回 (usage, unit) 或 None（None=交给现有金属逻辑）。

    判定顺序（几何来源优先级，见 PRD Step 4）：
      ① 部件自身轮廓 outline_mm / bbox
      ② 部件 spec 内嵌尺寸
      ③ 都没有 → 装配/无尺寸家居件按「件」计（绝不冒充 m²/kg）
    """
    name = str(p.get("name") or "")
    spec = str(p.get("spec") or "")
    mat = str(p.get("material") or "")
    hay = "%s %s %s" % (name, spec, mat)

    # 金属牌号直接放行（零回归红线）
    cls, hit = classify_material(mat)

    # —— 无材质分类时，用部件名兜底判板件/线性（家居图纸材质常缺标）——
    if cls is None:
        if any(k in name for k in _PANEL_NAME_HINT) and "金属" not in hay \
                and "铝" not in hay and "钢" not in hay:
            cls = "panel"
        elif any(k in name for k in _LINEAR_NAME_HINT):
            cls = "linear"
        else:
            return None                                   # 非家居件，交回原逻辑

    if cls == "count":
        return float(p.get("qty") or 1), "piece"

    # 几何来源①：自身轮廓；②：spec 内嵌尺寸
    L, W = _outline_dims(p)
    if not (L and W):
        sL, sW, _th = parse_spec_dims(spec, p.get("qty"))
        L, W = sL, sW
    if L and W:
        if cls in ("panel", "finish"):                     # 饰面与板材同按涂饰/覆盖面积
            return round(L * W / 1e6, 4), "m2"
        if cls == "linear":
            return round(L / 1000.0, 3), "m"

    # —— 无几何 ——
    # 装配级节点（柜体/组件/套装）：用量就是 1 件，几何由子件承担。
    # 板件名但没尺寸：显式缺口比乱算强 —— 由上层标 size_gap_reason。
    if any(k in hay for k in _ASSEMBLY_HINT):
        return float(p.get("qty") or 1), "piece"
    if cls == "panel" and any(k in name for k in _PANEL_NAME_HINT):
        return None                                        # 有板件名但无尺寸 → 走原缺口提示
    return float(p.get("qty") or 1), "piece"
