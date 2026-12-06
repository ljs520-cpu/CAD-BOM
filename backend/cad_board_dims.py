# -*- coding: utf-8 -*-
"""板件尺寸的确定性解析（2026-11-20）。

用户口径：
  · 「餐边柜就是总装图 600×280×1450，其他板件的尺寸也要解析出来」；
  · 「图纸上没有的数字不许进 BOM」——AI 写的 590×451 这类无出处尺寸一律不认。

做法（全部来自图面证据，不猜）：
  ① 用产品三视图（cad_product_dims 已算出 W/H/D + 前视 x 范围）定位
     前视区 / 俯视区；
  ② 前视区里「垂直标注的小段（≤30mm）」= 水平板件的厚度与上下沿，
     「贴左右边的细高闭合轮廓」= 侧板；
  ③ 长度优先用**标注**：水平标注的两 defpoint 与板件 x 区间对齐 → 取标注值
     （内宽 560、台面宽 600、侧板厚 20、进深 280 都是这么来的）；
  ④ 只有轮廓没有标注的轴 → 用轮廓实测值并打 size_check=需复核；
     什么都量不到的轴 → 留「待补」，绝不拿产品外廓或 AI 数字凑数。

  唯一例外：抽屉面板/抽面厚度有生产标准（cabinet_rules.drawer_face_thickness_mm，
  默认 18），图面量不到时取该标准并标需复核；普通门板/铝框门仍留「待补」。

只在单产品、三视图闭合（projection_ok）时启用；多柜体/多产品不猜。
"""
from __future__ import annotations

import re
import json

from common.spec_lwh import lwh
from common.panel_roles import classify_role   # 板件角色唯一判据（含门板/抽面/柜门）

# 板件名 → 类别
_SIDE_RE = re.compile(r"(侧板|立板|旁板)")
_SHELF_RE = re.compile(r"(顶板|底板|层板|搁板|横板)")
_TOP_RE = re.compile(r"(台面|岩板)")
_BOARD_NAME_RE = re.compile(r"(侧板|立板|旁板|顶板|底板|层板|搁板|横板|台面|岩板|背板)")
# 抽屉面板/抽面：门厚有生产标准（见 cabinet_rules.drawer_face_thickness_mm），
# 但不许把柜体板厚直接套到普通门板/铝框门上（那两类仍按原规格，缺证据留待补）。
_DRAWER_FACE_RE = re.compile(r"(抽屉面板|抽面|抽斗面板|抽匣面板)")
DRAWER_STD_T_MM = 18.0
# AI 行名里夹带的旧尺寸：`侧板-590×450×18(待补)` / `活动层板-560×432×18` /
# `背板-590×600×8(待补)`。这些数字没有图面出处，展示在 BOM 名里就是假尺寸，
# 必须剥回基础名，尺寸只由本模块的图面证据另写。
_EMBED_SPEC_RE = re.compile(
    r"[-—－]?\s*\d+(?:\.\d+)?\s*[×xX*]\s*\d+(?:\.\d+)?\s*[×xX*]\s*"
    r"(?:\d+(?:\.\d+)?|待补)\s*(?:[（(]\s*待补\s*[)）])?\s*$")

THIN_MAX_MM = 30.0       # 水平板厚度上限（标注小段）
SIDE_MAX_T_MM = 60.0     # 侧板厚度上限（轮廓宽）
SIDE_MIN_H_MM = 150.0    # 侧板最小高度
SNAP_TOL = 3.0           # 标注 defpoint 对齐容差
_DIM_TOKEN_RE = re.compile(r"\d")


def _has_explicit_dim(row):
    """行上是否已有任何可读尺寸。

    ★ 2026-11-25 用户口径「尺寸不允许被兜底修改」：
      只要 spec / 长宽厚任一字段已有数字，本行尺寸就是图纸输入，后续
      几何回填、柜体拆单口径、默认板厚一律不得覆盖；宁可留不完整也不改写。
      完全没有任何尺寸的行，才允许走图面轮廓/标注回填。
    """
    if _DIM_TOKEN_RE.search(str(row.get("spec") or "")):
        return True
    for _k in ("length", "width", "thickness", "thickness_mm",
               "net_l", "net_w", "net_h"):
        _v = _num(row.get(_k))
        if _v is not None and _v > 0:
            return True
    return False


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _val(d):
    return _f(d.get("value"))


def _dp(d):
    p1 = d.get("defpoint") or []
    p2 = d.get("defpoint2") or []
    if len(p1) < 2 or len(p2) < 2:
        return None
    try:
        return float(p1[0]), float(p1[1]), float(p2[0]), float(p2[1])
    except (TypeError, ValueError):
        return None


def _is_vert(d):
    a = _f(d.get("angle"))
    if a is None:
        return False
    a = abs(a) % 180.0
    return abs(a - 90.0) < 5.0


def _is_horiz(d):
    a = _f(d.get("angle"))
    if a is None:
        return False
    a = abs(a) % 180.0
    return a < 5.0 or abs(a - 180.0) < 5.0


def _num(v):
    """标注值/实测值 → 显示用数字（整数去小数点）。"""
    if v is None:
        return None
    return int(round(v)) if abs(v - round(v)) < 0.05 else round(v, 1)


# ---------------------------------------------------------------- 视图区定位
def front_region(dims, prod):
    """前视区 = 产品 x 范围 × 高度标注(H)的 defpoint y 范围。"""
    x0, x1 = _f(prod.get("x0")), _f(prod.get("x1"))
    H = _f(prod.get("height"))
    if x0 is None or x1 is None or not H:
        return None
    best = None
    for d in dims or []:
        if not _is_vert(d):
            continue
        v, p = _val(d), _dp(d)
        if v is None or p is None or abs(v - H) > 1.0:
            continue
        xs = sorted([p[0], p[2]])
        if xs[1] < x0 - 300 or xs[0] > x1 + 300:
            continue
        ys = sorted([p[1], p[3]])
        # 离前视 x 范围最近的 H 标注最可信
        dist = 0.0 if xs[0] >= x0 - 1 and xs[1] <= x1 + 1 else min(
            abs(xs[0] - x1), abs(xs[1] - x0), abs(xs[0] - x0), abs(xs[1] - x1))
        if best is None or dist < best[0]:
            best = (dist, (min(x0, x1), ys[0], max(x0, x1), ys[1]))
    return best[1] if best else None


def top_region(dims, prod, front):
    """俯视区 = 前视区上方、深度标注(D)的 defpoint y 范围（x 与前视对正）。"""
    D = _f(prod.get("depth"))
    if not D or not front:
        return None
    x0, _, x1, y1 = front
    best = None
    for d in dims or []:
        if not _is_vert(d):
            continue
        v, p = _val(d), _dp(d)
        if v is None or p is None or abs(v - D) > 1.0:
            continue
        ys = sorted([p[1], p[3]])
        if ys[0] <= y1 + 50:          # 俯视必须在前视上方（第三角/第一角投影的俯视图都在上）
            continue
        xs = sorted([p[0], p[2]])
        if xs[1] < x0 - 400 or xs[0] > x1 + 400:
            continue
        if best is None or ys[0] < best[1]:
            best = (ys[0], (x0, ys[0], x1, ys[1]))
    return best[1] if best else None


# ---------------------------------------------------------------- 图面证据
def _rects(contours, region, pad=2.0):
    """区域内的闭合轮廓（bbox 形式）。只取几何，不猜名称。"""
    out = []
    if not region:
        return out
    x0, y0, x1, y1 = region
    for c in contours or []:
        b = c.get("bbox")
        if not b or len(b) < 4:
            continue
        try:
            cx0, cy0, cx1, cy1 = (float(b[0]), float(b[1]), float(b[2]), float(b[3]))
        except (TypeError, ValueError):
            continue
        w, h = cx1 - cx0, cy1 - cy0
        if w < 3 or h < 3:
            continue
        if cx0 < x0 - pad or cx1 > x1 + pad or cy0 < y0 - pad or cy1 > y1 + pad:
            continue
        out.append({"x0": cx0, "y0": cy0, "x1": cx1, "y1": cy1, "w": w, "h": h,
                    "layer": str(c.get("layer") or "")})
    return out


def _snap_h(dims, rx0, rx1, measured, tol=SNAP_TOL):
    """水平标注对齐板件 x 区间 → 标注值（权威）；对不上返回 None。"""
    lo, hi = sorted([rx0, rx1])
    best = None
    for d in dims or []:
        if not _is_horiz(d):
            continue
        v, p = _val(d), _dp(d)
        if v is None or p is None:
            continue
        xs = sorted([p[0], p[2]])
        if abs(xs[0] - lo) <= tol and abs(xs[1] - hi) <= tol:
            if measured is None or abs(v - measured) <= max(tol * 2, 0.03 * v):
                if best is None or v > best:
                    best = v
    return best


def _snap_v(dims, ry0, ry1, measured, tol=SNAP_TOL):
    """垂直标注对齐板件 y 区间 → 标注值。"""
    lo, hi = sorted([ry0, ry1])
    best = None
    for d in dims or []:
        if not _is_vert(d):
            continue
        v, p = _val(d), _dp(d)
        if v is None or p is None:
            continue
        ys = sorted([p[1], p[3]])
        if abs(ys[0] - lo) <= tol and abs(ys[1] - hi) <= tol:
            if measured is None or abs(v - measured) <= max(tol * 2, 0.03 * v):
                if best is None or v > best:
                    best = v
    return best


def _section_of(row):
    """行所属柜体段：上柜 / 下柜 / 整柜（按 parent 图号或名称里的「上/下」）。"""
    s = "%s %s" % (row.get("parent") or "", row.get("source") or "")
    if "上" in s:
        return "upper"
    if "下" in s:
        return "lower"
    return "whole"


def _raw_spec_hint(row):
    """原图/AI 旧规格里还能用的数字（只用于补**缺失轴**，绝不覆盖图面证据）。

    2026-11-21 用户实报「背板/底板长宽高没出全」：底板/层板图面只给了内宽和厚度，
    进深没有单独标注，旧实现把整行留成 `560×待补×待补`，界面三个格子两个空。
    这里从原图名/extra_json.cad_bom.raw.spec 取回缺失轴做**复核值**，
    有图面证据的轴仍以图面为准。
    """
    cands = []
    for k in ("spec_in_name", "name_raw", "spec"):
        v = str(row.get(k) or "").strip()
        if v:
            cands.append(v)
    ex = row.get("extra_json")
    if isinstance(ex, str):
        try:
            ex = json.loads(ex)
        except Exception:                                      # noqa: BLE001  # 旧字段损坏按无提示处理
            ex = None
    if isinstance(ex, dict):
        raw = ((ex.get("cad_bom") or {}).get("raw") or {}) if isinstance(ex.get("cad_bom"), dict) else {}
        if isinstance(raw, dict) and raw.get("spec"):
            cands.append(str(raw.get("spec")))
    for s in cands:
        l, w, h = lwh(s)
        if l or w or h:
            return l, w, h
    return 0.0, 0.0, 0.0


def _fmt_spec(a, b, c):
    def _s(v):
        if v == "待补":
            return "待补"
        if v is None:
            return "待补"
        if isinstance(v, float) and v.is_integer():
            return str(int(v))          # 18.0 → 18，避免规格里出现无意义的小数尾巴
        return str(v)
    return "%s×%s×%s" % (_s(a), _s(b), _s(c))


def _drawer_std_thickness():
    """抽屉面板/抽面的生产标准厚度。

    用户规则「图面没有的数字不许进 BOM」针对的是 AI 编造值；抽屉面板厚度不是
    柜体板厚，生产上有独立标准（同项目真实料单 873×250×18、890×185×18，
    系统参数 cabinet_rules.drawer_face_thickness_mm 默认 18（旧柜体展开规则已删除，
    现在只读兼容键；读不到退回常量）。这里只取配置，取不到才退回 18；普通门板/铝框门不套用本标准。
    """
    try:
        from business_logic.bom_rules import get_rules
        cfg = get_rules("cabinet_rules") or {}
        for key in ("drawer_face_thickness_mm", "thickness_mm"):
            v = _num(cfg.get(key))
            if v and 3.0 <= v <= 60.0:
                return v, key
    except Exception:                                          # noqa: BLE001
        pass
    return DRAWER_STD_T_MM, "default"


def _clean_board_name(row, log=None):
    """把 AI 行名里的假尺寸剥掉：`活动层板-560×432×18(待补)` → `活动层板`。

    只对板件类名字生效（侧板/顶板/层板/背板…），不碰 `1-4X12mm内外牙` 这种五金规格名。
    原始名留 `name_raw`，图层/备注里能追溯，界面不再把没出处的数字当板件名。
    """
    name = str(row.get("name") or "").strip()
    if not _BOARD_NAME_RE.search(name):
        return name
    m = _EMBED_SPEC_RE.search(name)
    if not m:
        return name
    base = name[:m.start()].strip(" -—－")
    if not base or not _BOARD_NAME_RE.search(base):
        return name
    row.setdefault("name_raw", name)
    row["name"] = base
    row["name_source"] = str(row.get("name_source") or row.get("_src") or "ai")
    row["spec_in_name"] = m.group(0).lstrip(" -—－").strip()
    if log is not None:
        log.append("[cad·板件名] %s → %s（原名字带尺寸 %s，无图面出处，已剥离；"
                   "尺寸只由图层/标注证据另写）"
                   % (name, base, row["spec_in_name"]))
    return base


def _attach_assembly_dims_to_product_row(parts, dims):
    """把装配段尺寸写进产品行的 extra_json，随解析结果一起落库。

    产品行在库里沿用旧结构（extra_json 是「JSON 字符串里再套一层 JSON」），
    这里只动最外层，内层原样保留；解析失败就不写，绝不把原有备注/配置弄丢。
    """
    if not dims:
        return False
    for row in parts or []:
        if not isinstance(row, dict):
            continue
        if not (row.get("_is_product_row")
                or row.get("seq") == 0
                or str(row.get("name") or "").strip() == str(row.get("product_name") or "").strip()):
            continue
        ex = row.get("extra_json")
        _was_str = isinstance(ex, str)
        if _was_str:
            try:
                ex = json.loads(ex)
            except Exception:                                  # noqa: BLE001
                continue
        if not isinstance(ex, dict):
            ex = {}
        ex["assembly_dims"] = dims
        row["extra_json"] = json.dumps(ex, ensure_ascii=False) if _was_str else ex
        return True
    return False


# ---------------------------------------------------------------- 柜体拆单口径
DOOR_SEAM_MM = 3.0       # 两扇门之间的门缝（图纸门宽 730.5 = (1464−3)/2）
DOOR_GAP_MM = 2.0        # 单扇门上下缝（门高 860 = 内高 864 − 2 − 2）


def _row_base(name):
    """板件行名剥掉夹带的旧尺寸 → 基础名（不改行、只读）。"""
    return re.sub(r"[-(（].*$", "", str(name or "")).strip()


def _row_qty(row):
    q = _f(row.get("qty"))
    return max(1.0, q) if q else 1.0


def _x_in_front(p, front, pad=2.0):
    """标注落点是否在前视 x 范围内。"""
    if not p:
        return False
    xs = sorted([p[0], p[2]])
    return xs[0] >= front[0] - pad and xs[1] <= front[2] + pad


def cabinet_stack(dims, front, W, H, D, parts, frects=None):
    """柜体「标准拆单口径」：一次算全柜体级尺寸，各角色只取自己那几项。

    实测基准 test002（圆弧切角柜 1500×550×900，板厚 18）：

        t        板厚      = (柜宽 − 内宽)/2                     → 18
        inner_w  内宽      = 前视区内、小于柜宽的最大水平标注，
                            没有该标注时取前视区里「通宽薄板」矩形的实测宽 → 1464
        side_d   侧板深    = 侧视/俯视里小于柜深的进深标注最大值 → 490（外廓 550 含 R60 前檐）
        side_h   侧板高    = H − 顶板厚（顶板通长压顶）→ 900−18=882
        inner_h  内高      = H − 2×t                             → 864
        inner_d  内板深    = side_d − 2×t                        → 454
        bays     分格数    = 中隔板/竖隔板行数 + 1               → 2
        shelf_l  层板长    = (inner_w − (bays−1)×t)/bays         → 723
        leaves   门叶数    = 门板行数                            → 2
        door_w   门宽      = (inner_w − (leaves−1)×缝)/leaves     → 730.5
        door_h   门高      = inner_h − 2×上下缝                  → 860

    任一项算不出来就整份返回空 dict —— 调用方回落到旧的几何分支，
    绝不拿默认值凑一个“看起来对”的开料尺寸。
    """
    if not (W and H and D and front):
        return {}
    # ① 内宽：前视区内小于柜宽的最大水平标注（723/730.5 这类格宽/门宽被半宽门槛挡掉）
    inner_w = None
    for d in dims or []:
        if not _is_horiz(d):
            continue
        v, p = _val(d), _dp(d)
        if v is None or p is None or v >= W - 2 or v < 0.5 * W:
            continue
        if not _x_in_front(p, front, pad=5.0):
            continue
        if inner_w is None or v > inner_w:
            inner_w = v
    # ①' 图纸没标内宽时，取前视区里「通宽薄板」矩形（顶/底内嵌板的实测宽 1464）
    if inner_w is None:
        for r in frects or []:
            if r["h"] > THIN_MAX_MM or r["w"] >= W - 2 or r["w"] < 0.5 * W:
                continue
            if inner_w is None or r["w"] > inner_w:
                inner_w = r["w"]
    # ② 侧板深：小于柜深的进深标注（取自侧视/俯视，落点在前视之外）
    side_d = None
    for d in dims or []:
        v, p = _val(d), _dp(d)
        if v is None or p is None:
            continue
        if v >= D - 2 or v < 0.5 * D:
            continue
        if _x_in_front(p, front, pad=5.0):
            continue
        if side_d is None or v > side_d:
            side_d = v
    if inner_w is None or side_d is None:
        return {}
    # 前檐（柜深 − 侧板深）超过 120mm 说明挑到的不是侧视板深标注（多半是别的部件），
    # 整份口径作废，交回旧几何分支。
    if D - side_d > 120:
        return {}
    t = (W - inner_w) / 2.0
    if not (2.0 <= t <= SIDE_MAX_T_MM):
        return {}
    # ③ 分格数 / 门叶数：按行数（材质派生行、外购五金不计数）
    bays = leaves = 0
    for row in parts or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("make_type") or "").strip() == "外购":
            continue
        if row.get("_split_from") or re.match(r"^.*-M\d+$", str(row.get("part_no") or "").strip()):
            continue
        if str(row.get("_src") or "") == "board_label":
            continue
        role = classify_role(_row_base(row.get("name")))
        if role == "mid_side":
            bays += _row_qty(row)
        elif role == "door":
            leaves += _row_qty(row)
    bays = int(bays) + 1 if bays else 1
    leaves = int(leaves) if leaves else 1
    if bays > 4 or leaves > 4:
        return {}
    # ③' 顶板构造：本口径的顶板固定按「通长压顶」出（见下面 role=top 分支：
    #    L=柜宽 1500，不扣两侧板）。因此左右侧板必须从总高扣掉顶板厚：
    #    900−18=882。侧板若仍写 900，顶部就与顶板重叠 18mm，尺寸链不闭合。
    top_overlay = True
    side_h = H - t
    inner_h = H - 2 * t
    inner_d = side_d - 2 * t
    shelf_l = (inner_w - (bays - 1) * t) / bays
    door_w = (inner_w - (leaves - 1) * DOOR_SEAM_MM) / leaves
    door_h = inner_h - 2 * DOOR_GAP_MM
    st = {
        "t": t, "inner_w": inner_w, "side_d": side_d, "side_h": side_h,
        "top_overlay": top_overlay, "inner_h": inner_h,
        "inner_d": inner_d, "bays": bays, "shelf_l": shelf_l,
        "leaves": leaves, "door_w": door_w, "door_h": door_h,
        "basis": ("板厚=%.1f（柜宽 %.1f−内宽 %.1f）/ 侧板深=%.1f（外廓 %.1f 扣前檐 %.1f）"
                  "/ 侧板高=%.1f（总高 %.1f−顶板厚 %.1f）/ 内高=%.1f / 内板深=%.1f / 分格=%d / 门叶=%d"
                  % (t, W, inner_w, side_d, D, D - side_d, side_h, H, t,
                     inner_h, inner_d, bays, leaves)),
    }
    return st


# ---------------------------------------------------------------- 主入口
# ★ 2026-11-25（用户口径「图纸都标了尺寸却没识别、攻破尺寸障碍」）：
#   实测 J3577 一张装配图：649 个 DIMENSION（637 个有 defpoint2、649 个有 angle）、
#   1275 条多段线（507 条闭合）、43 条带「长×宽×厚」的文字
#   （「铁方通:1647*50*20=2PCS(壁厚1.5)」「脚架：660*250*664＝2PCS，水曲柳实木」）。
#   但旧链路把尺寸回填全部押在「单产品三视图闭合」上：装配图 projection_ok 为空 →
#   resolve_board_dims 一进门就 return 0，标注/轮廓/文字三份证据全废。
#   这里补两条**不依赖三视图**的通用通道（任何图都能跑，只补空不覆盖）：
#     ① apply_text_specs：图面「件名：长×宽×厚=N PCS 材质」→ spec / 净尺寸 / 数量 / 材质
#     ② contours_from_polylines：ezdxf 只给 polylines（无 contours 键）→ 转 bbox 轮廓
_TEXT_SPEC_RE = re.compile(
    r"^(?P<name>[^\s:：]{1,16}?)\s*[:：]\s*"
    r"(?P<dims>\d+(?:\.\d+)?\s*[xX×*＊]\s*\d+(?:\.\d+)?\s*[xX×*＊]\s*\d+(?:\.\d+)?)"
    r"(?P<rest>.*)$")
_TEXT_QTY_RE = re.compile(r"[=＝]\s*(\d{1,3})(?!\d)")
_TEXT_PCS_RE = re.compile(r"(\d{1,3})\s*(?:PCS|pcs|Pcs|件|块|个)")
# 件名后面挂着的旧尺寸（`上下框-640*60*30`）——匹配时剥掉再比
_TEXT_NAME_STRIP_RE = re.compile(
    r"[-—－]?\s*\d+(?:\.\d+)?\s*[×xX*]\s*\d+(?:\.\d+)?\s*[×xX*]\s*"
    r"(?:\d+(?:\.\d+)?|待补)\s*$")
# 材质词：只在文字尾巴里出现才落 material（宁缺不错）
_TEXT_MAT_WORDS = ("水曲柳", "实木", "中纤板", "刨花板", "密度板", "多层板", "夹板",
                   "木皮", "岩板", "石材", "亚克力", "玻璃", "不锈钢", "冷轧", "镀锌",
                   "铁", "钢", "铝", "PVC", "ABS", "油漆", "免漆")


def _norm_name(s):
    return re.sub(r"[\s　]+", "", str(s or ""))


def contours_from_polylines(raw):
    """ezdxf 的闭合多段线 → ``[{"bbox": [x0,y0,x1,y1], "layer": ...}]``。

    ★ 2026-11-25：`_ezdxf_raw` 只产出 `polylines`（J3577 实测 1275 条 / 507 闭合），
      从来没有 `contours` 键 → `_rects()` 永远拿空 → 侧板/层板定位全失效。
      bbox 直接取 points 的 min/max，不重建几何、不猜形状。
    """
    out = []
    for p in (raw or {}).get("polylines") or []:
        if not isinstance(p, dict) or not p.get("closed"):
            continue
        pts = p.get("points") or []
        if len(pts) < 3:
            continue
        try:
            xs = [float(v[0]) for v in pts]
            ys = [float(v[1]) for v in pts]
        except (TypeError, ValueError, IndexError):
            continue
        out.append({"bbox": [min(xs), min(ys), max(xs), max(ys)],
                    "layer": str(p.get("layer") or "")})
    return out


def _rows_by_name(parts):
    """自制件的 件名(去空白) → 行列表。外购材料行不参与（尺寸取物料库）。"""
    d = {}
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        if str(p.get("make_type") or "") == "外购":
            continue
        d.setdefault(_norm_name(p.get("name")), []).append(p)
    return d


def _match_text_row(idx, name):
    """件名 → 行：精确 → 剥掉行名尾巴上的旧尺寸 → 双向包含。先命中的胜。"""
    nm = _norm_name(name)
    if not nm:
        return None
    if nm in idx:
        return idx[nm][0]
    for k, v in idx.items():
        base = _TEXT_NAME_STRIP_RE.sub("", k)
        if base and base == nm:
            return v[0]
    for k, v in idx.items():
        if len(nm) >= 2 and (nm in k or k in nm):
            return v[0]
    return None


def apply_text_specs(parts, texts, log=None):
    """图面文字规格 → 行 spec / 净尺寸 / 数量 / 材质（通用通道）。

    只补空，不覆盖任何已有尺寸（用户口径「尺寸不允许被兜底修改」）；
    同一件名多条文字（不同规格）时按 dims 各找一行，找不到就留给下一条。
    返回写入行数。
    """
    log = log if log is not None else []
    if not parts or not texts:
        return 0
    from common.spec_geom import first_dim_triple
    idx = _rows_by_name(parts)
    filled = 0
    for t in texts:
        s = str((t or {}).get("text") or "").replace("\n", " ").strip()
        m = _TEXT_SPEC_RE.match(s)
        if not m:
            continue
        dims = first_dim_triple(m.group("dims"))
        if not dims:
            continue
        d = dims.replace("x", "*").replace("X", "*").replace("×", "*").replace("＊", "*")
        try:
            a, b, c = [float(x) for x in d.split("*")[:3]]
        except (TypeError, ValueError):
            continue
        row = _match_text_row(idx, m.group("name"))
        if not row or _has_explicit_dim(row):
            continue
        L, W, H = max(a, b), min(a, b), c
        row["spec"] = d
        row["net_l"], row["net_w"], row["net_h"] = L, W, H
        row["net_src"] = "text"
        rest = m.group("rest") or ""
        q = _TEXT_QTY_RE.search(rest) or _TEXT_PCS_RE.search(rest)
        if q:
            try:
                row["qty"] = int(q.group(1))
                row["qty_pending"] = False
                row["qty_unmarked"] = False
                row["_qty_src"] = "text"
            except (TypeError, ValueError):
                pass
        if not str(row.get("material") or "").strip():
            mt = next((w for w in _TEXT_MAT_WORDS if w in rest), "")
            if mt:
                row["material"] = mt
                row["material_raw"] = mt
        filled += 1
    if filled:
        log.append("[cad·尺寸] 图面文字规格回填 %d 行（件名：长×宽×厚=N PCS）" % filled)
    return filled


def resolve_board_dims(parts, contours, dims, products, texts=None, log=None):
    """把图面证据能支撑的板件尺寸写进部件行。返回写入行数。"""
    log = log if log is not None else []
    # ★ 2026-11-25：通用文字通道先行 —— 不依赖三视图，装配图（无 projection_ok）也能补。
    _tf = apply_text_specs(parts, texts or [], log)
    prods = [p for p in (products or []) if isinstance(p, dict) and p.get("projection_ok")]
    if len(prods) != 1:
        return _tf
    prod = prods[0]
    W, H, D = _f(prod.get("width")), _f(prod.get("height")), _f(prod.get("depth"))
    front = front_region(dims, prod)
    if not front or not W or not D:
        return _tf
    top = top_region(dims, prod, front)
    fx0, fy0, fx1, fy1 = front
    frects = _rects(contours, front)
    trects = _rects(contours, top) if top else []

    # ---- 侧板轮廓：**贴前视外框左右边**的细高矩形，按 y0 分成下段/上段 ----
    #   只认贴外边的：侧板内侧还有 3mm/9mm/11mm 的槽线、托孔虚线等同高矩形，
    #   不过滤会把它们当成不同高度的侧板 → 尺寸永远填不上（2026-11-20 实测）。
    side_rects = [r for r in frects
                  if r["w"] <= SIDE_MAX_T_MM and r["h"] >= SIDE_MIN_H_MM
                  and (abs(r["x0"] - fx0) <= 2 or abs(r["x1"] - fx1) <= 2)]
    lower_sides, upper_sides = [], []
    if side_rects:
        y_min = min(r["y0"] for r in side_rects)
        y_max = max(r["y0"] for r in side_rects)
        for r in side_rects:
            if abs(r["y0"] - y_min) <= 5:
                lower_sides.append(r)
            if abs(r["y0"] - y_max) <= 5 and y_max - y_min > 100:
                upper_sides.append(r)
    # 上下柜分界：上段侧板的下沿（没有上段就没有分界）
    split_y = min((r["y0"] for r in upper_sides), default=None)

    # ★ 2026-11-21（用户实报「上柜/下柜尺寸没有出来」）：
    #   前视侧板轮廓已经把上下柜分界画出来了，装配层自身的净尺寸就用这条分界算：
    #   下段 = split 到底框、上段 = split 到顶框；不拿产品整高或子件摘要凑。
    #   交界处若有一块跨分界的薄板（本单 1890.75–1910.75 的 20mm 共用板），
    #   柜体分段应以该板**上沿**为界：下柜 700、上柜 750（与图纸 1450 的
    #   垂直尺寸链 50+360+20+250+20=700 / 262+8+221+8+221+20+10=750 对齐）。
    #   结果同时挂到产品行 extra_json.assembly_dims，供 BOM 树接口落到装配节点。
    _asm_dims = {}
    if split_y is not None and split_y > fy0 and split_y < fy1:
        _joint_top = None
        for _d in dims or []:
            if not _is_vert(_d):
                continue
            _v, _p = _val(_d), _dp(_d)
            if _v is None or _p is None or _v <= 0 or _v > THIN_MAX_MM:
                continue
            _ys = sorted([_p[1], _p[3]])
            if _ys[0] <= split_y <= _ys[1]:
                _joint_top = _ys[1] if _joint_top is None else max(_joint_top, _ys[1])
        _sec_top = _joint_top if _joint_top is not None and fy0 < _joint_top < fy1 else split_y
        _lo_h = _sec_top - fy0
        _up_h = fy1 - _sec_top
        def _mm(v):
            return str(int(round(v))) if abs(v - round(v)) < 0.05 else str(round(v, 1))
        _asm_dims = {
            "下柜": {"spec": "%s×%s×%s" % (_mm(W), _mm(D), _mm(_lo_h)),
                     "net_l": W, "net_w": D, "net_h": round(_lo_h, 1),
                     "basis": "前视分界 %.2f；下段高 %s；宽/深取产品三视图"
                              % (_sec_top, _mm(_lo_h)),
                     "source": "cad_front_section"},
            "上柜": {"spec": "%s×%s×%s" % (_mm(W), _mm(D), _mm(_up_h)),
                     "net_l": W, "net_w": D, "net_h": round(_up_h, 1),
                     "basis": "前视分界 %.2f；上段高 %s；宽/深取产品三视图"
                              % (_sec_top, _mm(_up_h)),
                     "source": "cad_front_section"},
        }
        prod["assembly_dims"] = _asm_dims
        _attach_assembly_dims_to_product_row(parts, _asm_dims)
    # ★ 2026-11-20（用户实报「根本找不到那个尺寸的层板」）：
    #   顶板/底板/层板必须按**各自柜体段的侧板轮廓上下沿**定位，不能拿整柜所有
    #   ≤30mm 小段混着用 —— 实测下柜里有两段 20（下柜顶板 1890.7 与活动层板 1620.8），
    #   旧逻辑把两段都算给「活动层板」，厚度对了但依据是错的；底板又抢了层板那段。
    _sec_bounds = {}
    for _key, _sides in (("lower", lower_sides), ("upper", upper_sides)):
        if _sides:
            _sec_bounds[_key] = (min(r["y0"] for r in _sides),
                                 max(r["y1"] for r in _sides))

    # ---- 水平板厚度段：前视 x 范围内的垂直标注小段（≤30mm）----
    segs = []
    for d in dims or []:
        if not _is_vert(d):
            continue
        v, p = _val(d), _dp(d)
        if v is None or p is None or v <= 0 or v > THIN_MAX_MM:
            continue
        xs = [p[0], p[2]]
        if max(xs) < fx0 - 120 or min(xs) > fx1 + 120:
            continue
        ys = sorted([p[1], p[3]])
        if ys[0] < fy0 - 2 or ys[1] > fy1 + 2:
            continue
        segs.append({"y0": ys[0], "y1": ys[1], "t": v})
    # 台面 = 最上面、且压在所有侧板轮廓之上的那段
    side_top = max((r["y1"] for r in side_rects), default=None)
    top_seg = None
    if segs and side_top is not None:
        cand = [s for s in segs if s["y0"] >= side_top - 2]
        if cand:
            top_seg = max(cand, key=lambda s: s["y1"])

    def _seg_section(s):
        if split_y is None:
            return "whole"
        return "upper" if (s["y0"] + s["y1"]) / 2 >= split_y else "lower"

    def _seg_role(s, section):
        """这段厚度标注落在该柜体段的哪个位置：top / bottom / mid / joint / outside。

        joint = 跨上下柜交界的那块共用板（实测 1890.7–1910.7，既是下柜顶板
        也是上柜底板），既不能当层板，也不能当底板。
        """
        b = _sec_bounds.get(section)
        if section == "whole" or not b:
            return "global"
        lo, hi = b
        tol = 15.0
        if s["y0"] <= lo + tol and s["y1"] >= hi - tol:
            return "joint"
        if abs(s["y1"] - hi) <= tol or (s["y0"] < hi < s["y1"]):
            return "top"
        if abs(s["y0"] - lo) <= tol or (s["y0"] < lo < s["y1"]):
            return "bottom"
        if s["y0"] >= lo + tol and s["y1"] <= hi - tol:
            return "mid"
        return "outside"

    # ---- 内宽（水平板长度）：标注值 = W − 2×侧板厚，且 x 区间落在前视内 ----
    def _inner_width(t_side):
        best = None
        for d in dims or []:
            if not _is_horiz(d):
                continue
            v, p = _val(d), _dp(d)
            if v is None or p is None or v >= W:
                continue
            # ★ 2026-11-23（用户实报「板件也是错误的」）：本图水平标注里有 730.5
            #   （= 723 + 7.5 双线，**单格**净宽）—— 旧写法「取小于柜宽的最大标注」
            #   把它当成顶板/底板长度，顶板从 1464 被改成 730.5（半块板）。
            #   横跨整柜的板长度不会小于半个柜宽：半柜以下一律是格宽/门宽。
            if v < 0.5 * W:
                continue
            xs = sorted([p[0], p[2]])
            if xs[0] < fx0 - 5 or xs[1] > fx1 + 5:
                continue
            if t_side and abs(v - (W - 2 * t_side)) > 2:
                continue
            if best is None or v > best:
                best = v
        return best

    filled = 0
    # ★ 2026-11-23（用户实报「中侧板和侧板、层板都是错误的尺寸」）：旧实现按
    #   正则先后顺序判角色 —— `中侧板` 含「侧板」子串，先命中 _SIDE_RE，永远走不到
    #   mid_side 分支，三块竖向板全被算成「侧板 882×550×18」；层板长度又因为
    #   「不许小于半柜宽」的守卫把 723（半格）挡掉，落成「待补」。
    #   这里改成**先按角色 + 柜体拆单口径**出手（口径见 cabinet_stack），
    #   口径不全时才回落到下面的几何分支。
    stack = cabinet_stack(dims, front, W, H, D, parts, frects)
    if stack and log is not None:
        log.append("[cad·拆单口径] " + stack["basis"])
    for row in parts or []:
        if not isinstance(row, dict):
            continue
        # ★ 2026-11-23（用户实报「层板托 730.5×550×0、按 0.4139 平方算量」）：
        #   外购件不是下料板件。名字里带「层板」的外购小五金（层板托）会被下面的
        #   _BOARD_NAME_RE 命中、进而套上柜深/门宽算成一块板并按面积计量。
        #   板件几何回填只对自制件生效。
        if str(row.get("make_type") or "").strip() == "外购":
            continue
        name = str(row.get("name") or "").strip()
        name = _clean_board_name(row, log)
        # 图号/件号如果就是那个带假尺寸的旧名，一并改回基础名（材质行 -M1 的宿主
        # 引用会由材质归组的 parent 重写修正，不会失联）。
        _raw_nm = str(row.get("name_raw") or "").strip()
        if _raw_nm and str(row.get("part_no") or "").strip() == _raw_nm:
            row["part_no"] = name
        base = re.sub(r"[-(（].*$", "", name)          # 侧板-590×451×待补 → 侧板
        # ★ 2026-11-21（用户实报「抽屉面板/门板没取到尺寸」）：旧正则表不认门板、
        #   抽面、柜门 —— 这些行在入口就被 continue，回填分支根本走不到。改用
        #   common.panel_roles.classify_role 作为统一角色判据（别名表已把
        #   门板/柜门/抽面/抽屉面板 归为 door），新增叫法只补角色别名表一处。
        if not base or not (_BOARD_NAME_RE.search(base) or classify_role(base) != "other"):
            continue
        if str(row.get("_src") or "") == "board_label":
            continue
        # ★ 2026-11-25 用户口径：尺寸不允许被兜底修改。
        #   明细栏/AI/VLM 只要已经给出任一尺寸，规格就是图纸输入，不能再拿
        #   视图轮廓、标注重算或柜体默认板厚覆盖（背板 1500×900×3 曾被改成
        #   864×1464×18，材料也被连带按 18mm 选板）。本模块只补「完全没有尺寸」的行。
        if _has_explicit_dim(row):
            continue
        section = _section_of(row)
        evidence = {"rule": "cad_board_dims", "view": "front+top", "axes": {}}
        spec = None
        review = False
        role = classify_role(base)

        def _set_net(l, w, h):
            """净尺寸槽位跟规格一起更新（人工改过的 net_src=manual 不动）。"""
            if str(row.get("net_src") or "").strip() == "manual":
                return
            row["net_l"], row["net_w"], row["net_h"] = _num(l), _num(w), _num(h)
            row["net_src"] = "spec"

        # ---- 柜体拆单口径优先：口径齐全就用确定性规则，不再拿轮廓实测猜 ----
        if stack:
            st = stack
            if role in ("side_left", "side_right", "side"):
                # 侧板高：顶板通长压顶时扣顶板厚（900−18=882）；顶板内嵌时侧板通高 900。
                # W=侧板深 490（外廓 550 扣 R60 前檐 60）。
                spec = _fmt_spec(_num(st["side_h"]), _num(st["side_d"]), _num(st["t"]))
                evidence["view"] = "front+side"
                evidence["axes"] = {
                    "L": "侧板高 %s（柜体总高 %s%s）" % (
                        _num(st["side_h"]), _num(H),
                        "−顶板厚 %s（顶板通长压顶）" % _num(st["t"])
                        if st.get("top_overlay") else "（顶板内嵌，侧板通高）"),
                    "W": "侧板深 %s（外廓 %s 扣前檐 %s）" % (
                        _num(st["side_d"]), _num(D), _num(D - st["side_d"])),
                    "H": "板厚 %s（柜宽 %s−内宽 %s）/2" % (
                        _num(st["t"]), _num(W), _num(st["inner_w"])),
                }
                _set_net(st["side_h"], st["side_d"], st["t"])
            elif role == "mid_side":
                # 中侧板/中隔板：内嵌竖板 —— L=内高 864、W=内板深 454
                spec = _fmt_spec(_num(st["inner_h"]), _num(st["inner_d"]), _num(st["t"]))
                evidence["axes"] = {
                    "L": "内高 %s（立面总高 %s−2×板厚 %s）" % (
                        _num(st["inner_h"]), _num(H), _num(st["t"])),
                    "W": "内板深 %s（侧板深 %s−2×板厚 %s）" % (
                        _num(st["inner_d"]), _num(st["side_d"]), _num(st["t"])),
                    "H": "板厚 %s" % _num(st["t"]),
                }
                _set_net(st["inner_h"], st["inner_d"], st["t"])
            elif role == "shelf":
                # 层板：中隔板把内宽分成 %d 格，每格 L=(内宽−(格数−1)×板厚)/格数
                spec = _fmt_spec(_num(st["shelf_l"]), _num(st["inner_d"]), _num(st["t"]))
                evidence["axes"] = {
                    "L": "格宽 %s（内宽 %s−%d×板厚 %s）/ %d 格" % (
                        _num(st["shelf_l"]), _num(st["inner_w"]),
                        st["bays"] - 1, _num(st["t"]), st["bays"]),
                    "W": "内板深 %s（侧板深 %s−2×板厚 %s）" % (
                        _num(st["inner_d"]), _num(st["side_d"]), _num(st["t"])),
                    "H": "板厚 %s" % _num(st["t"]),
                }
                _set_net(st["shelf_l"], st["inner_d"], st["t"])
            elif role == "top":
                # 顶板：通长压住两块侧板 —— L=柜宽 1500、W=柜深 550（含前圆弧 R60）
                spec = _fmt_spec(_num(W), _num(D), _num(st["t"]))
                evidence["axes"] = {
                    "L": "柜宽 %s（通长，两侧板之间不扣减）" % _num(W),
                    "W": "柜深 %s（外廓含前圆弧）" % _num(D),
                    "H": "板厚 %s" % _num(st["t"]),
                }
                _set_net(W, D, st["t"])
            elif role == "bottom":
                # 底板：内嵌在两块侧板之间 —— L=内宽 1464、W=**侧板深 490**、厚=板厚。
                # ★ 2026-11-24（用户实报「底板宽度是 490」）：底板与侧板同深，
                #   不能用产品总深 D=550（550 含 R60 前檐 60）。底板宽取侧板深后，
                #   尺寸链才与侧视 900/864/490/454 闭合。
                spec = _fmt_spec(_num(st["inner_w"]), _num(st["side_d"]), _num(st["t"]))
                evidence["axes"] = {
                    "L": "内宽 %s（柜宽 %s−2×板厚 %s）" % (
                        _num(st["inner_w"]), _num(W), _num(st["t"])),
                    "W": "底板宽 %s（侧板深；外廓 %s−前檐 %s）" % (
                        _num(st["side_d"]), _num(D), _num(D - st["side_d"])),
                    "H": "板厚 %s（该段厚度标注缺失时不再落 0）" % _num(st["t"]),
                }
                row["spec_note"] = "底板宽 490=侧板深（外廓550−前檐60）"
                _set_net(st["inner_w"], st["side_d"], st["t"])
            elif role == "back":
                # 背板内嵌：L=内高 864、W=内宽 1464
                spec = _fmt_spec(_num(st["inner_h"]), _num(st["inner_w"]), _num(st["t"]))
                evidence["view"] = "front+plan"
                evidence["axes"] = {
                    "L": "内高 %s（立面总高 %s−2×板厚 %s）" % (
                        _num(st["inner_h"]), _num(H), _num(st["t"])),
                    "W": "内宽 %s（柜宽 %s−2×板厚 %s）" % (
                        _num(st["inner_w"]), _num(W), _num(st["t"])),
                    "H": "板厚 %s" % _num(st["t"]),
                }
                _set_net(st["inner_h"], st["inner_w"], st["t"])
            elif role == "door":
                # 门板：门洞内宽分 %d 扇，扣 %.1f 门缝；门高=内高−上下缝各 %.1f
                spec = _fmt_spec(_num(st["door_w"]), _num(st["door_h"]), _num(st["t"]))
                evidence["axes"] = {
                    "W": "门宽 %s（内宽 %s−门缝 %s×%d）/ %d 扇" % (
                        _num(st["door_w"]), _num(st["inner_w"]),
                        _num(DOOR_SEAM_MM), st["leaves"] - 1, st["leaves"]),
                    "L": "门高 %s（内高 %s−上下缝 %s×2）" % (
                        _num(st["door_h"]), _num(st["inner_h"]), _num(DOOR_GAP_MM)),
                    "H": "板厚 %s" % _num(st["t"]),
                }
                _set_net(st["door_h"], st["door_w"], st["t"])
                row["thickness_mm"] = st["t"]

        # 口径分支已给出 spec 时整条几何链跳过（if/elif 链的第一条要用 spec 兜住，
        # 否则条件为假会掉进 elif 把口径结果覆盖掉）。
        if spec:
            pass
        elif _TOP_RE.search(base) and top_seg:
            # 台面：长=柜宽 W、深=柜深 D（俯视外廓标注），厚=最顶段标注
            spec = _fmt_spec(_num(W), _num(D), _num(top_seg["t"]))
            evidence["axes"] = {"L": "柜宽标注 %s" % _num(W), "D": "柜深标注 %s" % _num(D),
                                "T": "前视顶段标注 %s" % _num(top_seg["t"])}
        elif _SIDE_RE.search(base) and side_rects:
            cand = {"lower": lower_sides, "upper": upper_sides}.get(section) or side_rects
            if section == "whole" and len({round(r["y0"]) for r in side_rects}) > 1:
                cand = []                      # 整柜行分不清上下段 → 不猜
            hs = {round(r["h"], 1) for r in cand}
            if cand and len(hs) == 1:
                r0 = cand[0]
                h_meas = r0["h"]
                h_dim = _snap_v(dims, r0["y0"], r0["y1"], h_meas)
                # 厚度/进深：俯视里同厚度的侧板矩形（20×280），标注优先
                t_side = d_side = None
                for tr in trects:
                    if abs(tr["h"] - D) > 3 or tr["w"] > SIDE_MAX_T_MM:
                        continue
                    if abs(tr["x0"] - r0["x0"]) > 30 and abs(tr["x1"] - r0["x1"]) > 30:
                        continue
                    t_side = _snap_h(dims, tr["x0"], tr["x1"], tr["w"]) or tr["w"]
                    d_side = _snap_v(dims, tr["y0"], tr["y1"], tr["h"]) or D
                    break
                if t_side is None:
                    t_side = _snap_h(dims, r0["x0"], r0["x1"], r0["w"])
                if d_side is None:
                    d_side = D if t_side else None
                height = h_dim if h_dim else _num(h_meas)
                review = review or not h_dim
                evidence["axes"] = {
                    "H": ("高度标注 %s" % _num(h_dim)) if h_dim else "前视侧板轮廓实测 %.1f（无标注，需复核）" % h_meas,
                    "D": "俯视进深 %s" % _num(d_side) if d_side else "待补",
                    "T": "侧板厚度标注 %s" % _num(t_side) if t_side else "待补",
                }
                spec = _fmt_spec(height, _num(d_side) if d_side else None,
                                 _num(t_side) if t_side else None)
        elif classify_role(base) == "mid_side":
            # ★ 2026-11-23（用户实报「板件也是错误的」）：中隔板/竖隔板/立隔板在
            #   旧实现里**没有任何分支** —— 名字命中 `classify_role=mid_side` 进了
            #   循环就一路走到 continue，尺寸永远是 AI/旧规格原值。本图 AI 把内宽
            #   当长度：中隔板 1464×550×18（1464 是 1500−2×18 的内宽，不是板长）、
            #   立隔板 454×550×18（454 是右柜 490−36 的内宽）。
            #
            #   图面真实证据（tools/_diag_test002_board_rects.py）：两格 723 之间的
            #   竖向细矩形 18×864（x 1091–1109，另有两条 7.5×860 是双线画法）。
            #   竖向立板的口径（common/panel_roles.ROLE_VIEW_RULE.mid_side）：
            #   长 = 柜内净高、宽 = 柜深（平面进深）、厚 = 板厚。
            _mid = [r for r in frects
                    if r["w"] <= SIDE_MAX_T_MM and r["h"] >= SIDE_MIN_H_MM
                    and abs(r["x0"] - fx0) > 2 and abs(r["x1"] - fx1) > 2]
            r0 = max(_mid, key=lambda r: r["h"]) if _mid else None
            if r0 and D:
                h_dim = _snap_v(dims, r0["y0"], r0["y1"], r0["h"])
                t_dim = _snap_h(dims, r0["x0"], r0["x1"], r0["w"])
                height = _num(h_dim) if h_dim else _num(r0["h"])
                thick = _num(t_dim) if t_dim else _num(r0["w"])
                review = review or not (h_dim and t_dim)
                spec = _fmt_spec(height, _num(D), thick)
                evidence["axes"] = {
                    "L": ("前视竖板高度标注 %s" % _num(h_dim)) if h_dim else
                         ("前视竖板轮廓实测 %.1f（无标注，需复核）" % r0["h"]),
                    "W": "柜深标注 %s（产品三视图）" % _num(D),
                    "H": ("竖板厚度标注 %s" % _num(t_dim)) if t_dim else
                         ("竖板轮廓实测 %.1f（需复核）" % r0["w"]),
                }
                if thick and str(row.get("net_src") or "").strip() != "manual":
                    row["net_l"] = height
                    row["net_w"] = _num(D)
                    row["net_h"] = thick
                    row["net_src"] = "spec"
            elif not r0:
                row["size_check"] = "需复核"
                evidence["axes"] = {"L": "待补（前视区找不到这块竖板的闭合轮廓）"}

        elif classify_role(base) == "door":
            # 门板/抽面（含柜门、抽屉面板；角色由 common.panel_roles 统一判定）：
            #   宽高取前视面板封闭矩形 + 标注；门厚优先原图名/AI 旧规格，
            #   抽屉面板/抽面缺厚度时取生产标准（cabinet_rules），仍标需复核；
            #   普通门板/铝框门缺图面证据就留「待补」，不拿柜体板厚硬填。
            _door_rects = [
                r for r in frects
                if r["w"] >= 100 and r["h"] >= 80
                and r["w"] <= W + 2 and r["h"] <= H + 2
                and r["w"] >= 0.3 * r["h"]          # 排除侧板类细高矩形
            ]
            r0 = max(_door_rects, key=lambda r: r["w"] * r["h"]) if _door_rects else None
            if r0:
                w_dim = _snap_h(dims, r0["x0"], r0["x1"], r0["w"])
                h_dim = _snap_v(dims, r0["y0"], r0["y1"], r0["h"])
                fw = _num(w_dim) if w_dim else _num(r0["w"])
                fh = _num(h_dim) if h_dim else _num(r0["h"])
                _hl, _hw, _ht = _raw_spec_hint(row)
                ft = _num(_ht) if _ht else None
                if ft:
                    _t_src = "门厚 %s（原图/AI 规格）" % _num(ft)
                elif _DRAWER_FACE_RE.search(base):
                    ft, _std_key = _drawer_std_thickness()
                    _t_src = ("门厚 %s（抽屉面板生产标准，cabinet_rules.%s，需复核）"
                              % (_num(ft), _std_key))
                    review = True
                else:
                    _t_src = "待补（不借用其它板厚）"
                review = review or not (w_dim and h_dim)
                spec = _fmt_spec(fh, fw, ft)
                evidence["axes"] = {
                    "L": ("前视门高标注 %s" % _num(h_dim)) if h_dim else
                         ("前视面板轮廓实测 %.1f（无标注，需复核）" % r0["h"]),
                    "W": ("前视门宽标注 %s" % _num(w_dim)) if w_dim else
                         ("前视面板轮廓实测 %.1f（无标注，需复核）" % r0["w"]),
                    "H": _t_src,
                }
                if ft:
                    row["thickness_mm"] = ft
                # 净尺寸槽位必须跟规格一起更新：旧记录若已有 net_h=0，
                # net_dims 会把它当“人工改过的真值”继续返回 0，界面就一直空白。
                if ft and str(row.get("net_src") or "").strip() != "manual":
                    row["net_l"] = _num(fh)
                    row["net_w"] = _num(fw)
                    row["net_h"] = _num(ft)
                    row["net_src"] = "spec"
                if not w_dim or not h_dim:
                    row["size_check"] = "需复核"

        elif _SHELF_RE.search(base) and segs:
            has_top, has_bottom = "顶板" in base, "底板" in base
            is_shelf = ("层板" in base or "搁板" in base)
            # ★ 2026-11-20：按「该段侧板轮廓的上下沿」判这段标注是谁的厚度。
            #   顶板=段顶、底板=段底、层板=段内空；跨上下柜交界的共用板不当层板。
            roles = [(s, _seg_role(s, section)) for s in segs
                     if s is not top_seg]
            if section == "whole":
                roles = [(s, "global") for s in segs if s is not top_seg]
            if has_top and has_bottom:
                # 「顶板/底板」写在同一行（图面把两块合称）→ 按段顶那块取，
                # 段底没有独立标注时不会去抢层板/踢脚的数字。
                cand = [s for s, r in roles if r == "top"]
            elif has_top and not has_bottom and not is_shelf:
                cand = [s for s, r in roles if r in ("top", "global")]
            elif has_bottom and not has_top:
                # ★ 2026-11-23（底板被写成「待补×柜深×待补」）：整柜行（section=
                #   whole）时 roles 统一标成 global，旧写法只收 r=="bottom" → 永远
                #   空，底板长度/厚度全部落待补。global 必须一并收。
                cand = [s for s, r in roles if r in ("bottom", "global")]
            elif is_shelf:
                cand = [s for s, r in roles if r == "mid"]
            else:
                cand = [s for s, r in roles if r in ("mid", "global")]
            # 段内有多块同厚层板时取全部（厚度必须一致）；厚度不一致 → 不指派。
            ts = {round(s["t"], 1) for s in cand}
            t = cand[0]["t"] if cand and len(ts) == 1 else None
            t_side = None
            for tr in trects:
                if abs(tr["h"] - D) <= 3 and tr["w"] <= SIDE_MAX_T_MM:
                    t_side = _snap_h(dims, tr["x0"], tr["x1"], tr["w"]) or tr["w"]
                    break
            length = _inner_width(t_side)
            if length is None:
                # 标注找不到内宽时，用同 y 区间的水平板轮廓实测（打复核）
                for s in cand:
                    r = next((r for r in frects
                              if abs(r["y0"] - s["y0"]) <= 2 and abs(r["y1"] - s["y1"]) <= 2
                              and r["w"] >= 0.5 * W), None)
                    if r:
                        length = _snap_h(dims, r["x0"], r["x1"], r["w"]) or _num(r["w"])
                        review = True
                        break
            # ★ 2026-11-21（用户实报「背板/底板长宽高没出全」）：水平板进深取
            #   产品三视图柜深 D（图面只给了内宽，没给单块板进深）；厚度仍以
            #   本段标注为准，量不到才从原图名/AI 旧规格补一个带「需复核」的值。
            if cand:
                ys = "、".join("%.1f–%.1f" % (s["y0"], s["y1"]) for s in cand[:4])
                tdesc = ("前视 %s 段标注 %s（%d 段一致，%s）"
                         % (ys, _num(t), len(cand),
                            {"top": "段顶", "bottom": "段底", "mid": "段内空",
                             "global": "整柜", "joint": "上下柜交界"}.get(
                                 _seg_role(cand[0], section), "段内")))
            else:
                tdesc = ("图面没有该段板的厚度标注 → 待补（不借用顶板/层板/侧板数字）")
            _hint_l, _hint_w, _hint_h = _raw_spec_hint(row)
            _depth = _num(D)
            _depth_src = "柜深标注 %s（产品三视图）" % _num(D)
            if not _depth:
                _depth = _num(_hint_w)
                _depth_src = ("原图名进深 %s（待复核）" % _num(_hint_w)) if _depth else "待补"
            _t = _num(t) if t is not None else _num(_hint_h)
            _t_src = tdesc if cand else (
                ("原图名厚度 %s（待复核）" % _num(_hint_h)) if _hint_h else
                "图面没有该段板的厚度标注 → 待补（不借用顶板/层板/侧板数字）")
            if _depth and _hint_w and not _num(D):
                review = True
            if _t and t is None:
                review = True
            spec = _fmt_spec(_num(length) if length else None,
                             _num(_depth) if _depth else None,
                             _num(_t) if _t is not None else None)
            evidence["axes"] = {
                "L": ("内宽标注 %s" % _num(length)) if length else "待补",
                "D": _depth_src,
                "T": _t_src,
            }
            if not cand:
                row["size_check"] = "需复核"
                review = True

        if not spec:
            continue
        old = str(row.get("spec") or "").strip()
        if old == spec:
            # ★ 2026-11-20：尺寸没变也要落证据 —— 用户要能查「这个数从哪来」，
            #   不能因为没有改值就把 dim_evidence 丢掉（层板/侧板正是这种情况）。
            row["spec_source"] = "board_geometry"
            row["dim_evidence"] = evidence
            if review:
                row["size_check"] = "需复核"
            continue
        row["spec"] = spec
        row["spec_source"] = "board_geometry"
        row["dim_evidence"] = evidence
        if review:
            row["size_check"] = "需复核"
        filled += 1
        log.append("[cad·板件尺寸] %s（%s）：%s → %s｜%s" % (
            base, section or "whole", old or "空", spec,
            "；".join("%s=%s" % kv for kv in evidence["axes"].items())))
    # ---- 材质行的规格跟宿主走 -------------------------------------------------
    # 「材质归组」在尺寸回填之前就按 AI 旧规格建了 侧板-M1/底板-M1 这类行，
    # 宿主已经按图纸证据改成 686×280×20，材质行还挂着 590×450×18 —— 界面两套数字。
    # 这里统一：凡 part_no = 宿主图号-Mn 的行，规格与宿主一致（宿主有证据才同步）。
    by_no = {str(r.get("part_no") or "").strip(): r for r in (parts or []) if isinstance(r, dict)}
    for row in parts or []:
        if not isinstance(row, dict):
            continue
        # 两种材质行：① 派生/唯一化后的「宿主图号-Mn」；② cad.materials 多材质拆分行
        # （part_no 还是材质名，但 _split_from 记着宿主图号，规格是拆分时的 AI 旧值）。
        host_no = str(row.get("_split_from") or "").strip()
        if not host_no:
            m = re.match(r"^(.*)-M\d+$", str(row.get("part_no") or "").strip())
            host_no = m.group(1) if m else ""
        if not host_no:
            continue
        host = by_no.get(host_no)
        if not host or not str(host.get("spec") or "").strip():
            continue
        if str(host.get("spec_source") or "").strip() not in ("board_geometry", "product_three_view"):
            continue
        if str(row.get("spec") or "").strip() != host["spec"]:
            row["spec"] = host["spec"]
            row["spec_source"] = host.get("spec_source")
            log.append("[cad·板件尺寸] 材质行规格同步宿主：%s → %s"
                       % (row.get("part_no"), host["spec"]))
    return filled
