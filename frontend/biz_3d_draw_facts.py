# -*- coding: utf-8 -*-
"""图纸事实（没有文字层也能算）+ 小字区域高清局部图 —— 喂给 VLM 的「第二双眼睛」。

背景（2026-10-31 M25x25 框架图实报「为啥 VLM 没识别出来」）：
这份 PDF 的标注文字在绘图时被打散成曲线，`get_text()` 返回 0 字，矢量链路读不到
规格；语义链路虽然能看图，但只送了一张 110dpi 的整页图 —— 25m 的构件与 120mm 的
截面差 200 倍，图纸一角的「截面表」（承重柱 120×250、檐檩 100×80、侧柱 120×150）
在缩略图上只有十几个像素，模型只能凭常见规格猜（实测就猜成了 120×120 / 60×60）。

本模块补两样**代码本来就算得出来**的东西，不改任何既有链路：
  ① `analyze()`：线条方向 / 长度分布、竖向构件等距组数 —— 不需要文字层，
     给模型一个「有几跨、重复构件的长度是哪几档」的锚点，别靠肉眼数；
  ② `detail_crops()`：把图面底部（明细栏 / 截面表 / 型材表通常在此）切成
     2 张高清局部图，让模型看清小字。

设计约束：纯增量模块；依赖缺失 / PDF 打不开 / 任何异常一律返回空（{} / []），
调用方按「没有就没有」处理，主链路行为不变。
"""
import math
import os
import statistics
import sys

try:
    import pymupdf
except Exception:  # noqa: BLE001
    try:
        import fitz as pymupdf
    except Exception:  # noqa: BLE001
        pymupdf = None

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

_PT2MM = 25.4 / 72.0

# 方向判定的容差（pt）：斜线画得再准也不会严格等于 0/90°，但轴对齐线通常 <1pt 抖动
_AXIS_TOL = 1.5
# 参与统计的最短线段（pt）：太短的线段是文字笔画/剖面线/箭头，不参与
_MIN_SEG = 5.0


def _fmt(v, nd=0):
    try:
        return ("%%.%df" % nd) % float(v)
    except (TypeError, ValueError):
        return "?"


def _clusters(values, tol):
    """一维聚类（升序输入）。返回 [(中心, 成员数)]。"""
    out = []
    for v in sorted(values):
        if out and v - out[-1][0][-1] <= tol:
            out[-1][0].append(v)
        else:
            out.append(([v],))
    return [((sum(g) / len(g)), len(g)) for (g,) in out]


def _segments(pg, min_len=_MIN_SEG):
    """把页面里的直线段取出来：(x1, y1, x2, y2, 长度)。只认 'l' 项（与矢量链路同口径）。"""
    segs = []
    for d in pg.get_drawings():
        for it in d["items"]:
            if it[0] != "l":
                continue
            p, q = it[1], it[2]
            dx, dy = q.x - p.x, q.y - p.y
            L = math.hypot(dx, dy)
            if L >= min_len:
                segs.append((p.x, p.y, q.x, q.y, L))
    return segs


def _page_facts(pg):
    """单页事实：方向分布 / 重复长度 / 竖向构件组数。无图元返回 None。"""
    try:
        segs = _segments(pg)
    except Exception:  # noqa: BLE001
        return None
    if not segs:
        return None
    xs, ys = [], []
    for x1, y1, x2, y2, _L in segs:
        xs.append(x1)
        xs.append(x2)
        ys.append(y1)
        ys.append(y2)
    bbox = (min(xs), min(ys), max(xs), max(ys))
    bw, bh = bbox[2] - bbox[0], bbox[3] - bbox[1]

    ang = {}
    n_v = n_h = n_d = 0
    vert = []          # (x, 长度)
    for x1, y1, x2, y2, L in segs:
        dx, dy = x2 - x1, y2 - y1
        if abs(dy) <= _AXIS_TOL:
            n_h += 1
        elif abs(dx) <= _AXIS_TOL:
            n_v += 1
            vert.append((x1, L))
        else:
            n_d += 1
        # 方向直方（3° 一档，只统计 >=30pt 的长线：避开文字笔画/剖面线）
        if L >= 30:
            a = int(round((math.degrees(math.atan2(dy, dx)) % 180.0) / 3.0)) * 3
            ang[a] = ang.get(a, 0) + 1

    # 竖向构件：取「长于图高 8%」的竖线按 x 聚簇（轴测图里柱子仍是竖直的）。
    # ★ 阈值不能取 25%：绘图的轴测图柱子只占图高 10~17%，取高了会整张图只剩 1 组。
    v_groups = []
    bay = None          # 出现最多的等距档距（开间）
    bay_runs = 0        # 该档距连续出现的次数
    if vert and bh > 0:
        tall = sorted(x for x, L in vert if L >= 0.08 * bh)
        if tall:
            v_groups = [c for c, _n in _clusters(tall, max(4.0, 0.004 * bw))]
        if len(v_groups) >= 3:
            gaps = [b - a for a, b in zip(sorted(v_groups), sorted(v_groups)[1:])
                    if b - a >= 20.0]
            if gaps:
                # 找「等距档距」：3% 容差内计数最多的那一档（柱子之间/开间之间都等距）
                best = None
                for g in gaps:
                    near = [x for x in gaps if abs(x - g) <= max(0.03 * g, 1.5)]
                    if best is None or len(near) > len(best):
                        best = near
                if best and len(best) >= 3:
                    bay = sum(best) / len(best)
                    bay_runs = len(best)

    top_ang = sorted(ang.items(), key=lambda kv: -kv[1])[:4]
    total = max(1, n_h + n_v + n_d)
    return {"bbox": bbox, "lines": {"h": n_h, "v": n_v, "d": n_d},
            "dirs": [{"deg": k, "n": v} for k, v in top_ang],
            "v_groups_n": len(v_groups), "bay": bay, "bay_runs": bay_runs,
            "diag_frac": n_d / float(total),
            "purlins": _count_purlins(segs, bbox, pg.rect.width)}


# ===================== 檩条线计数（2026-11-02） =====================
# ★ 用户实报：屋面方管「6 根还是 10 根」跨次波动 —— 小字在整页里太小，模型只能猜。
#   檩条在图上是一组**平行于屋脊/檐口的长线**，代码本来就能数，不需要文字层。
#   做法（保守判定，宁可不给也不瞎给）：
#     ① 按方向聚出「平行长线家族」（每 2° 一档，取候选方向）；
#     ② 沿法向把线聚成一条条（同一根型材常被描 2~3 道边线，按 2.5pt 合并）；
#     ③ 只留「够长且总长 ≥ 最强线一半」的强线；两端檐口与中间屋脊通常描得更重；
#     ④ 一个双坡屋面应呈「两端檐口 + 屋脊 + 两侧各 n 根檩条」= 2n+3 条（奇数）：
#        中间那条明显更强（屋脊）、两端也明显更强（檐口）才认；
#     ⑤ 不满足就返回 {} —— 调用方按「没有参考值」处理，模型仍按图自己数。
_PURLIN_ANG_TOL = 1.5      # 同家族角度容差（度）
_PURLIN_MIN_SEG = 40.0     # 参与统计的最短线段（pt）
_PURLIN_MIN_LINES = 7      # 至少有 2n+3 条，n≥2 才值得参考
_PURLIN_EDGE_RATIO = 1.20  # 檐口/屋脊比普通檩条强多少（描边次数多）
_PURLIN_MID_RATIO = 1.25   # 屋脊比普通檩条强多少


def _line_key(x1, y1, x2, y2):
    """把一条线段归一成（方向角, 单位方向, 单位法向）。

    轴测图里同一条直线的端点顺序不固定（可能画成 30°，也可能画成 150°），
    必须把方向/法向统一到同一个半平面，否则同一条檩条会被拆成两组。
    """
    ang = math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180.0
    ux, uy = math.cos(math.radians(ang)), math.sin(math.radians(ang))
    if uy < -1e-9 or (abs(uy) <= 1e-9 and ux < 0):
        ux, uy = -ux, -uy
    nx, ny = -uy, ux
    if nx < -1e-9 or (abs(nx) <= 1e-9 and ny < 0):
        nx, ny = -nx, -ny
    return ang, ux, uy, nx, ny


def _count_purlins(segs, bbox, page_w):
    """从矢量线段里估计「每坡几根檩条」。返回 dict 或 {}（判不准就不给）。

    只在**平行长线呈双坡对称分布**时给值：两端檐口 + 中间屋脊 + 两侧各 n 根。
    单坡/不对称/描线不全 → {}，避免拿错数把模型带偏。
    """
    if not segs or not bbox:
        return {}
    bw, bh = bbox[2] - bbox[0], bbox[3] - bbox[1]
    diag = math.hypot(bw, bh)
    if diag <= 0:
        return {}
    # ① 候选方向：长线（≥60pt）的方向直方，每 2° 一档
    hist = {}
    for x1, y1, x2, y2, L in segs:
        if L < 60.0:
            continue
        ang, _ux, _uy, _nx, _ny = _line_key(x1, y1, x2, y2)
        k = int(round(ang / 2.0)) * 2
        hist[k] = hist.get(k, 0) + 1
    # 柱子是竖直的（90°），不是檩条方向；跳过，其余取前 8 个候选方向
    cand = [a for a, _n in sorted(hist.items(), key=lambda kv: -kv[1])[:8]
            if abs(a - 90) > 4]
    best = {}
    for a in cand:
        fam = []
        for x1, y1, x2, y2, L in segs:
            if L < _PURLIN_MIN_SEG:
                continue
            ang, ux, uy, nx, ny = _line_key(x1, y1, x2, y2)
            if min(abs(ang - a), 180.0 - abs(ang - a)) > _PURLIN_ANG_TOL:
                continue
            mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
            # 沿自身方向记录两端投影：span 用「这段线实际覆盖多长」，不是中点散布
            #（单道通长描边没有重复边线，旧口径会得到 span=0 而把整族误杀）。
            a1 = x1 * ux + y1 * uy
            a2 = x2 * ux + y2 * uy
            fam.append((mx * nx + my * ny, min(a1, a2), max(a1, a2), L))
        if len(fam) < _PURLIN_MIN_LINES:
            continue
        # ② 沿法向聚成「一根型材」：同根型材的多道边线间距约 1~2pt
        tol = max(2.0, 0.0015 * float(page_w or 0.0))
        fam.sort()
        groups = []
        for off, a1, a2, L in fam:
            if groups and off - groups[-1][-1][0] <= tol:
                groups[-1].append((off, a1, a2, L))
            else:
                groups.append([(off, a1, a2, L)])
        stats = []
        for g in groups:
            stats.append({"off": sum(v[0] for v in g) / len(g),
                          "tot": sum(v[3] for v in g),
                          "span": max(v[2] for v in g) - min(v[1] for v in g)})
        # ③ 强线：总长与跨度都要够 —— 滤掉图例、文字下划线、局部短线
        max_tot = max(s["tot"] for s in stats)
        max_span = max(s["span"] for s in stats)
        strong = [s for s in stats
                  if s["tot"] >= 0.5 * max_tot and s["span"] >= 0.45 * max_span]
        n = len(strong)
        # ④ 双坡对称：2n+3 条（奇数），两端檐口 + 中间屋脊，且屋脊在正中
        if n < _PURLIN_MIN_LINES or n % 2 == 0:
            continue
        if max_span < 0.18 * diag:
            continue
        inner = [s["tot"] for s in strong[1:-1]]
        if not inner:
            continue
        edge_ratio = ((strong[0]["tot"] + strong[-1]["tot"]) / 2.0
                      / max(1e-9, statistics.median(inner)))
        mid = strong[n // 2]
        mid_ratio = mid["tot"] / max(1e-9, statistics.median(inner))
        if edge_ratio < _PURLIN_EDGE_RATIO or mid_ratio < _PURLIN_MID_RATIO:
            continue
        per = (n - 3) // 2
        if per < 1:
            continue
        gaps = [b["off"] - a["off"] for a, b in zip(strong, strong[1:])]
        best = {"angle": int(a), "lines": n, "per_slope": per,
                "count": per * 2, "ridge": True,
                "edge_ratio": round(edge_ratio, 2),
                "mid_ratio": round(mid_ratio, 2),
                "span_pt": round(max_span, 1),
                "spacing_pt": round(statistics.median(gaps), 2)}
        break
    return best


def analyze(path, max_pages=2):
    """整份图纸的事实摘要。

    返回 {"ok": True, "pages": 页数, "no_text": 无文字层, "structural": 结构/框架图,
          "need_detail": 建议附局部放大图, "page_facts": [ _page_facts, ... ]}
    任何异常 → {}（调用方按「没有事实」退化）。
    """
    if pymupdf is None or not path or not os.path.isfile(path):
        return {}
    try:
        doc = pymupdf.open(path)
    except Exception:  # noqa: BLE001
        return {}
    try:
        page_facts, text_chars = [], 0
        for i, pg in enumerate(doc):
            if i >= max_pages:
                break
            try:
                text_chars += len((pg.get_text("text") or "").strip())
            except Exception:  # noqa: BLE001
                pass
            pf = _page_facts(pg)
            if pf:
                pf["page"] = i + 1
                pf["size_mm"] = [pg.rect.width * _PT2MM, pg.rect.height * _PT2MM]
                page_facts.append(pf)
        if not page_facts:
            return {}
        no_text = text_chars == 0
        structural = any(pf["v_groups_n"] >= 4 and pf["diag_frac"] >= 0.15
                         for pf in page_facts)
        return {"ok": True, "pages": doc.page_count, "no_text": no_text,
                "structural": structural,
                "need_detail": bool(no_text or structural),
                "page_facts": page_facts}
    except Exception:  # noqa: BLE001
        return {}
    finally:
        try:
            doc.close()
        except Exception:  # noqa: BLE001
            pass


def structure_ref(facts):
    """从图纸事实给出「榀数 → 柱 / 基座」的确定性参考（与 BOM 结构推算同一口径）。

    ★ 2026-11-02（对照结构图逐榀核对）：
      轴测图里柱子仍是竖直的，等距档距连续出现 N 段 → 沿长度方向有 N+1 个柱列。
      结构规则（与 backend.pdf_bom_build._qty_plan 完全一致）：
        每一榀两根长边承重柱（含两端山墙的角柱）→ 共 6×2 = 12 根；
        侧柱只有两端山墙正中各 1 根（立在檐口梁上、檐口→屋脊）→ 共 2 根；
        柱脚基座 = 边墙 12 + 山墙 2（山墙基座垫在檐口标高）。
      只在**单页 + 判定为结构图 + 档距连续 >=3 段**时给值；判不准返回 {}，
      调用方保持原摆法（绝不凭猜测把柱子挪错）。
    返回 {"frames": 6, "bays": 5, "bay_pt": 113.4,
          "columns_interior": 12, "columns_gable": 2,
          "bases_interior": 12, "bases_gable": 2, ...}
    """
    if not facts or not facts.get("structural"):
        return {}
    pfs = facts.get("page_facts") or []
    if len(pfs) != 1:
        return {}
    pf = pfs[0] or {}
    try:
        runs = int(pf.get("bay_runs") or 0)
    except (TypeError, ValueError):
        return {}
    if runs < 3:
        return {}
    frames = runs + 1
    if frames < 4 or frames > 20:
        return {}
    return {"frames": frames, "bays": frames - 1,
            "bay_pt": round(float(pf.get("bay") or 0), 1),
            "interior_frames": frames, "gable_frames": 2,
            "columns": frames * 2,
            "columns_interior": frames * 2, "columns_gable": 2,
            "bases_interior": frames * 2, "bases_gable": 2,
            "source": "等距档距连续 %d 段 → %d 个柱列" % (runs, frames)}


def facts_text(facts):
    """把 analyze() 的结果写成给模型看的中文事实块。空 → ""。"""
    if not facts or not facts.get("page_facts"):
        return ""
    out = ["【代码侧图纸事实（矢量线段统计，**不需要文字层**；供你数数量/对长度用，"
           "与图上标注冲突时以标注为准）】"]
    if facts.get("no_text"):
        out.append("· 本图无文字层（标注是曲线/线条，取不到文字）→ 尺寸请直接读图上的数字；"
                   "小字请对照随附的局部放大图。")
    for pf in facts.get("page_facts") or []:
        sz = pf.get("size_mm") or [0, 0]
        ln = pf.get("lines") or {}
        out.append("· 第 %s 页 图幅 %.0f×%.0f mm：长直线 水平 %d / 竖直 %d / 斜向 %d 条"
                   % (pf.get("page"), sz[0], sz[1], ln.get("h", 0), ln.get("v", 0), ln.get("d", 0)))
        dirs = pf.get("dirs") or []
        if dirs:
            out.append("  主要走向：" + "，".join(
                "%d°×%d" % (d.get("deg", 0), d.get("n", 0)) for d in dirs[:3]))
        if pf.get("v_groups_n"):
            s = "  竖向构件线（竖线，按横向位置聚簇）共 %d 组" % pf["v_groups_n"]
            if pf.get("bay"):
                s += "；其中出现最多的等距档距 ≈%.1f pt（连续 %d 段，约 %d 个节点）" % (
                    pf["bay"], pf["bay_runs"], pf["bay_runs"] + 1)
                s += " → 可作「柱列 / 开间数」的参考"
            out.append(s + "；数量仍以你数图和图上标注为准")
            # ★ 2026-11-02：把「榀数 → 柱/基座」的代码口径明写给模型，避免它把
            #   12 根承重柱 + 2 根侧柱当两排独立柱子（三维支撑点因此对不上）。
        _fr = structure_ref(dict(facts, page_facts=[pf])) if facts.get("structural") else {}
        if _fr:
            out.append(
                "  结构参考（代码按等距档距）：共 %d 榀；承重柱 %d 根 = %d 榀 × 2 根长边柱"
                "（两端山墙角柱同口径）；侧柱 %d 根 = 两端山墙正中各 1 根（立在檐口梁上、"
                "檐口→屋脊）；柱脚基座 %d 块（边墙 %d + 山墙 %d，山墙基座垫在檐口标高）。"
                "数量以此为准；若图注不同，在 qty_basis 写明差异。"
                % (_fr["frames"], _fr["columns"], _fr["frames"],
                   _fr["columns_gable"],
                   _fr["bases_interior"] + _fr["bases_gable"],
                   _fr["bases_interior"], _fr["bases_gable"]))
        pl = pf.get("purlins") or {}
        if pl.get("count"):
            out.append(
                "  屋面檩条平行线（代码直接数图）：%d° 方向共 %d 条长线 —— "
                "两端檐口 + 中间屋脊 + 两侧檩条，估计**每坡 %d 根、合计 %d 根**屋面檩条。"
                % (pl.get("angle", 0), pl.get("lines", 0),
                   pl.get("per_slope", 0), pl.get("count", 0)))
            out.append("  ↑ 代码已按「平行长线」逐条数过并去重，**qty 以此为准**；"
                       "若你数图确认不同，在 qty_basis 写明差异（三维仍按代码值摆）。")
    if facts.get("structural"):
        out.append("· 判定：结构/框架类图纸（斜向长线占比高，竖向构件成组），"
                   "按结构件（柱/梁/檩条/斜撑）理解，不要套家具经验。")
    return "\n".join(out)


def _downscale(png, max_px):
    """超过像素上限 → 等比缩到 max_px 并转 JPEG（内存里做，不落盘）。"""
    try:
        from PIL import Image
        import io as _io
        im = Image.open(_io.BytesIO(png))
        im.load()
        if im.size[0] * im.size[1] <= max_px:
            return png
        k = math.sqrt(max_px / float(im.size[0] * im.size[1]))
        im = im.convert("RGB").resize((max(1, int(im.size[0] * k)),
                                      max(1, int(im.size[1] * k))), Image.LANCZOS)
        buf = _io.BytesIO()
        im.save(buf, "JPEG", quality=90, optimize=True)
        return buf.getvalue()
    except Exception:  # noqa: BLE001
        return png


def _band_crops(path, rects_of, facts=None, dpi=260, max_px=2_600_000, max_crops=2):
    """局部放大图的公共骨架（打开 / 取首图 bbox / 关闭 / 异常回退只写一处）。

    rects_of(pg, x0, y0, x1, y1, w, h) -> [(rect, 标签), ...]
    返回 [(标签, png/jpeg bytes), ...]；任何异常 → []。
    """
    if pymupdf is None or not path or not os.path.isfile(path):
        return []
    try:
        facts = facts if facts and facts.get("ok") else analyze(path)
        pfs = (facts or {}).get("page_facts") or []
        doc = pymupdf.open(path)
    except Exception:  # noqa: BLE001
        return []
    out = []
    try:
        for pf in pfs[:1]:                      # 多页时只看首图，避免图片数量爆炸
            pg = doc[pf.get("page", 1) - 1]
            x0, y0, x1, y1 = pf["bbox"]
            w, h = x1 - x0, y1 - y0
            if w <= 0 or h <= 0:
                continue
            for rect, nm in (rects_of(pg, x0, y0, x1, y1, w, h) or [])[:max_crops]:
                try:
                    pix = pg.get_pixmap(dpi=dpi, clip=pymupdf.Rect(*rect))
                    out.append((nm, _downscale(pix.tobytes("png"), max_px)))
                except Exception:  # noqa: BLE001
                    continue
    except Exception:  # noqa: BLE001
        return out
    finally:
        try:
            doc.close()
        except Exception:  # noqa: BLE001
            pass
    return out


def detail_crops(path, facts=None, dpi=260, max_px=2_600_000, max_crops=2):
    """图面底部的 2 张高清局部图（明细栏 / 截面表 / 型材表通常在这里）。

    为什么切底部：这类小字表格几乎总在图面下缘，而整页缩略图里它只有十几像素。
    返回 [(标签, png/jpeg bytes), ...]；任何异常 → []。
    """
    def rects_of(pg, x0, y0, x1, y1, w, h):
        by0 = y0 + h * 0.62                 # 底部 38% 一条带
        by1 = min(pg.rect.height, y1 + h * 0.02)
        mid = x0 + w / 2.0
        ov = w * 0.06                       # 两半之间留 6% 重叠，防止表跨在中缝上被切
        return [
            ((x0, by0, mid + ov, by1),
             "局部放大图 1：图面底部左半（明细栏 / 截面表 / 型材表常在此）"),
            ((mid - ov, by0, x1, by1),
             "局部放大图 2：图面底部右半（标题栏 / 明细栏常在此）"),
        ]
    return _band_crops(path, rects_of, facts=facts, dpi=dpi,
                       max_px=max_px, max_crops=max_crops)


def side_crops(path, facts=None, dpi=240, max_px=4_200_000, max_crops=2):
    """结构图的左右「竖向尺寸带」——檐口高 / 总高 / 总长通常标在图幅两侧。

    为什么补这一路（2026-10-31 M25 实报）：底部放大图让模型读对了截面表，
    但柱高仍把屋面方向的 5435 当成「檐口高」——真正的竖直尺寸线 3977 / 8123
    标在图面右侧，整页缩略图里只有十几像素，模型根本没看到。
    这里把左右两侧各切一条窄带（保留竖向原始比例），小字比整页清晰约 2 倍。

    返回 [(标签, png/jpeg bytes), ...]；任何异常 → []。
    """
    def rects_of(pg, x0, y0, x1, y1, w, h):
        ty0, ty1 = y0 + h * 0.05, y1 - h * 0.05     # 上下各留 5%，避开图框线
        return [
            ((x0 + 0.72 * w, ty0, min(pg.rect.width, x1 + 0.03 * w), ty1),
             "局部放大图 3：图面右侧竖向带（檐口高 / 总高 / 深度尺寸常在此）"),
            ((max(0.0, x0 - 0.03 * w), ty0, x0 + 0.28 * w, ty1),
             "局部放大图 4：图面左侧竖向带（总长 / 开间 / 标高常在此）"),
        ]
    return _band_crops(path, rects_of, facts=facts, dpi=dpi,
                       max_px=max_px, max_crops=max_crops)
